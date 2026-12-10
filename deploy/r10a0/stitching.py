"""Scheme A stitching: long-history baseline + Massive tail with full adj_close recompute."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

import numpy as np
import pandas as pd

from ohmydata.providers.massive import (
    MassiveDailyBar,
    MassiveDailyBarsResult,
    MassiveDividendEvent,
    compute_backward_adj_close,
)

from .delivery import SyncError


@dataclass(frozen=True)
class StitchReport:
    """Result and diagnostics from stitching baseline history with Massive tail."""

    bars: pd.DataFrame
    actions: pd.DataFrame
    baseline_end: date
    stitch_start: date
    overlap_rows: int
    overlap_max_close_rel_diff: float
    splits_applied_to_baseline: int


def _to_date(value: object) -> date:
    if isinstance(value, pd.Timestamp):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value))


def _normalize_baseline_frames(
    baseline_bars: pd.DataFrame,
    baseline_actions: pd.DataFrame,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    bars = baseline_bars.copy()
    if bars.empty:
        raise SyncError("Baseline daily_bars.parquet cannot be empty")
    req_bar_cols = ["symbol", "date", "open", "high", "low", "close", "adj_close", "volume"]
    missing_cols = set(req_bar_cols) - set(bars.columns)
    if missing_cols:
        raise SyncError(f"Baseline daily_bars missing columns: {sorted(missing_cols)}")
    bars = bars[req_bar_cols].copy()
    bars["symbol"] = bars["symbol"].astype(str).str.strip().str.upper()
    bars["date"] = bars["date"].map(_to_date)
    for col in ("open", "high", "low", "close", "adj_close"):
        bars[col] = pd.to_numeric(bars[col], errors="coerce").astype("float64")
    bars["volume"] = pd.to_numeric(bars["volume"], errors="coerce").astype("float64")

    if baseline_actions.empty:
        actions = pd.DataFrame(columns=["symbol", "date", "action", "value"])
    else:
        req_act_cols = ["symbol", "date", "action", "value"]
        missing_act = set(req_act_cols) - set(baseline_actions.columns)
        if missing_act:
            raise SyncError(f"Baseline corporate_actions missing columns: {sorted(missing_act)}")
        actions = baseline_actions[req_act_cols].copy()
        actions["symbol"] = actions["symbol"].astype(str).str.strip().str.upper()
        actions["date"] = actions["date"].map(_to_date)
        actions["action"] = actions["action"].astype(str).str.strip().str.lower()
        actions["value"] = pd.to_numeric(actions["value"], errors="coerce").astype("float64")

    return bars, actions


def _massive_actions_frame(massive_result: MassiveDailyBarsResult) -> pd.DataFrame:
    rows: list[dict[str, object]] = []
    div_sums: dict[tuple[str, date], float] = {}
    for d in massive_result.dividends:
        cash = (
            d.split_adjusted_cash_amount
            if d.split_adjusted_cash_amount is not None
            else d.cash_amount
        )
        key = (d.symbol, d.ex_dividend_date)
        div_sums[key] = div_sums.get(key, 0.0) + float(cash)
    for (sym, dt), amt in sorted(div_sums.items()):
        if amt != 0.0:
            rows.append({"symbol": sym, "date": dt, "action": "dividend", "value": float(amt)})

    split_ratios: dict[tuple[str, date], float] = {}
    for s in massive_result.splits:
        key = (s.symbol, s.execution_date)
        split_ratios[key] = split_ratios.get(key, 1.0) * float(s.ratio)
    for (sym, dt), ratio in sorted(split_ratios.items()):
        rows.append({"symbol": sym, "date": dt, "action": "split", "value": float(ratio)})
    if not rows:
        return pd.DataFrame(columns=["symbol", "date", "action", "value"])
    return pd.DataFrame(rows, columns=["symbol", "date", "action", "value"])


def stitch_baseline_with_massive(
    baseline_bars: pd.DataFrame,
    baseline_actions: pd.DataFrame,
    massive_result: MassiveDailyBarsResult,
    *,
    stitch_start: date,
    overlap_max_rel_diff: float = 0.005,
) -> StitchReport:
    """Splice long-history baseline bars/actions with a Massive tail and recompute ``adj_close``."""
    base_bars, base_actions = _normalize_baseline_frames(baseline_bars, baseline_actions)
    baseline_end = max(base_bars["date"])
    if stitch_start > baseline_end:
        raise SyncError(
            f"stitch_start ({stitch_start}) is after baseline_end ({baseline_end}); no overlap possible"
        )

    # 1. Retro-scale baseline if any Massive split occurred strictly after the baseline's last date
    sym_max_dates = base_bars.groupby("symbol")["date"].max().to_dict()
    splits_applied = 0
    for sp in massive_result.splits:
        sym_end = sym_max_dates.get(sp.symbol)
        if sym_end is not None and sp.execution_date > sym_end and sp.ratio != 1.0:
            bar_mask = (base_bars["symbol"] == sp.symbol) & (base_bars["date"] < sp.execution_date)
            for col in ("open", "high", "low", "close"):
                base_bars.loc[bar_mask, col] = base_bars.loc[bar_mask, col] / sp.ratio
            base_bars.loc[bar_mask, "volume"] = base_bars.loc[bar_mask, "volume"] * sp.ratio
            if not base_actions.empty:
                act_mask = (
                    (base_actions["symbol"] == sp.symbol)
                    & (base_actions["date"] < sp.execution_date)
                    & (base_actions["action"].isin(("dividend", "capital_gain")))
                )
                base_actions.loc[act_mask, "value"] = base_actions.loc[act_mask, "value"] / sp.ratio
            splits_applied += 1

    # 2. Prepare Massive bars in [stitch_start, end_date]
    m_bars = massive_result.to_pandas()
    if m_bars.empty:
        raise SyncError("Massive tail returned 0 daily bars")
    m_bars["date"] = m_bars["date"].map(_to_date)
    m_bars = m_bars[m_bars["date"] >= stitch_start].copy()
    if m_bars.empty:
        raise SyncError(f"Massive tail returned 0 bars on/after stitch_start {stitch_start}")

    # 3. Validate overlap parity against baseline
    base_overlap = base_bars[base_bars["date"] >= stitch_start][["symbol", "date", "close"]].rename(
        columns={"close": "base_close"}
    )
    m_overlap = m_bars[["symbol", "date", "close"]].rename(columns={"close": "massive_close"})
    joined = base_overlap.merge(m_overlap, on=["symbol", "date"], how="inner")
    if joined.empty:
        raise SyncError(
            f"No overlapping (symbol, date) rows between baseline (end={baseline_end}) "
            f"and Massive (stitch_start={stitch_start})"
        )
    rel_diffs = (joined["massive_close"] - joined["base_close"]).abs() / joined["base_close"].abs()
    if not np.isfinite(rel_diffs).all():
        raise SyncError("Non-finite close prices in Massive vs baseline overlap")
    max_rel = float(rel_diffs.max())
    if max_rel > overlap_max_rel_diff:
        worst_idx = int(rel_diffs.idxmax())
        worst = joined.loc[worst_idx]
        raise SyncError(
            f"Massive overlap close divergence {max_rel:.4%} exceeds {overlap_max_rel_diff:.4%} "
            f"at {worst['symbol']} {worst['date']} "
            f"(baseline={worst['base_close']}, massive={worst['massive_close']})"
        )

    # 4. Splice bars (keep baseline < stitch_start + Massive >= stitch_start)
    old_bars = base_bars[base_bars["date"] < stitch_start].copy()
    stitched_bars = pd.concat([old_bars, m_bars], ignore_index=True)
    stitched_bars.sort_values(["symbol", "date"], inplace=True)
    stitched_bars.drop_duplicates(["symbol", "date"], keep="last", inplace=True)
    stitched_bars.reset_index(drop=True, inplace=True)

    # 5. Splice corporate actions (baseline < stitch_start + Massive >= stitch_start)
    old_actions = (
        base_actions[base_actions["date"] < stitch_start].copy()
        if not base_actions.empty
        else pd.DataFrame(columns=["symbol", "date", "action", "value"])
    )
    m_actions = _massive_actions_frame(massive_result)
    if not m_actions.empty:
        m_actions = m_actions[m_actions["date"] >= stitch_start].copy()
    stitched_actions = pd.concat([old_actions, m_actions], ignore_index=True)
    if not stitched_actions.empty:
        stitched_actions.sort_values(["symbol", "date", "action"], inplace=True)
        stitched_actions.drop_duplicates(["symbol", "date", "action"], keep="last", inplace=True)
        stitched_actions.reset_index(drop=True, inplace=True)

    # 6. Validate OHLCV finiteness before casting & recomputing backward dividend adj_close
    for col in ("open", "high", "low", "close", "volume"):
        numeric_col = pd.to_numeric(stitched_bars[col], errors="coerce")
        bad_mask = numeric_col.isna() | ~np.isfinite(numeric_col)
        if bad_mask.any():
            bad_row = stitched_bars.loc[bad_mask, ["symbol", "date"]].iloc[0]
            raise SyncError(f"Non-finite or missing {col} at {bad_row.iloc[0]} {bad_row.iloc[1]}")
        stitched_bars[col] = numeric_col.astype("float64")

    bar_objs = [
        MassiveDailyBar(
            symbol=str(sym),
            date=_to_date(dt),
            open=float(o),
            high=float(h),
            low=float(lo),
            close=float(c),
            adj_close=None,
            volume=float(v),
        )
        for sym, dt, o, h, lo, c, v in zip(
            stitched_bars["symbol"].tolist(),
            stitched_bars["date"].tolist(),
            stitched_bars["open"].tolist(),
            stitched_bars["high"].tolist(),
            stitched_bars["low"].tolist(),
            stitched_bars["close"].tolist(),
            stitched_bars["volume"].tolist(),
            strict=True,
        )
    ]
    div_objs = [
        MassiveDividendEvent(
            symbol=str(sym),
            ex_dividend_date=_to_date(dt),
            cash_amount=float(val),
            split_adjusted_cash_amount=float(val),
        )
        for sym, dt, act, val in zip(
            stitched_actions["symbol"].tolist(),
            stitched_actions["date"].tolist(),
            stitched_actions["action"].tolist(),
            stitched_actions["value"].tolist(),
            strict=True,
        )
        if act == "dividend"
    ]
    adjusted_objs = compute_backward_adj_close(bar_objs, div_objs)
    stitched_bars = pd.DataFrame(
        [
            {
                "symbol": b.symbol,
                "date": b.date,
                "open": b.open,
                "high": b.high,
                "low": b.low,
                "close": b.close,
                "adj_close": b.adj_close,
                "volume": b.volume,
            }
            for b in adjusted_objs
        ]
    )
    # Explicit int64 rounding to match OMD R10A0/US_DUAL BAR_SCHEMA
    stitched_bars["volume"] = (
        pd.to_numeric(stitched_bars["volume"], errors="coerce").round().astype("int64")
    )

    return StitchReport(
        bars=stitched_bars,
        actions=stitched_actions,
        baseline_end=baseline_end,
        stitch_start=stitch_start,
        overlap_rows=len(joined),
        overlap_max_close_rel_diff=max_rel,
        splits_applied_to_baseline=splits_applied,
    )


__all__ = ["StitchReport", "stitch_baseline_with_massive"]

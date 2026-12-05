"""Quality, numeric validation, batch completeness, and coverage validation for yfinance data."""

from __future__ import annotations

import datetime
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

import numpy as np
import pandas as pd

from .endpoints import (
    STANDARD_COLUMNS,
    YFinanceAdjustmentMode,
    YFinanceCoveragePolicy,
    YFinanceSymbolOutcome,
)
from .errors import CoverageError, SchemaMismatchError

_OHLC_ULP_REL_TOL: float = 1e-9


def validate_daily_bars_dataframe(
    df: pd.DataFrame,
    adjustment_mode: YFinanceAdjustmentMode = YFinanceAdjustmentMode.RAW_WITH_ADJ_CLOSE,
) -> None:
    """Perform structural and numeric validation on normalized daily bars DataFrame."""
    if df is None:
        raise SchemaMismatchError("DataFrame cannot be None")
    if df.empty:
        return

    missing_cols = set(STANDARD_COLUMNS) - set(df.columns)
    if missing_cols:
        raise SchemaMismatchError(f"DataFrame is missing standard columns: {missing_cols}")

    # Check date column
    if df["date"].isna().any():
        raise SchemaMismatchError("date column contains null or NaN values")

    # Numeric checks on core price fields
    for col in ("open", "high", "low", "close"):
        vals = df[col]
        if vals.isna().any():
            raise SchemaMismatchError(f"Price column {col!r} contains NaN/null values")
        if not pd.api.types.is_numeric_dtype(vals.dtype):
            raise SchemaMismatchError(f"Price column {col!r} is not numeric")
        if (vals <= 0).any() or np.isinf(vals).any():
            raise SchemaMismatchError(
                f"Price column {col!r} contains non-positive or infinite values"
            )

    # High / Low relationship checks (allow 1e-9 relative tolerance for float ULP rounding)
    tol = np.abs(df["close"]) * _OHLC_ULP_REL_TOL
    if (df["high"] < df["low"]).any():
        raise SchemaMismatchError("Found rows where high < low")
    if (df["high"] < np.maximum(df["open"], df["close"]) - tol).any():
        raise SchemaMismatchError("Found rows where high is less than open or close")
    if (df["low"] > np.minimum(df["open"], df["close"]) + tol).any():
        raise SchemaMismatchError("Found rows where low is greater than open or close")

    # Volume check
    if not pd.api.types.is_numeric_dtype(df["volume"].dtype):
        raise SchemaMismatchError("volume column is not numeric")
    if (df["volume"] < 0).any() or np.isinf(df["volume"]).any():
        raise SchemaMismatchError("volume contains negative or infinite values")

    # Check adj_close if present
    if adjustment_mode == YFinanceAdjustmentMode.AUTO_ADJUSTED:
        if df["adj_close"].isna().any():
            raise SchemaMismatchError("adj_close contains NaN in AUTO_ADJUSTED mode")
        if (df["adj_close"] <= 0).any() or np.isinf(df["adj_close"]).any():
            raise SchemaMismatchError("adj_close contains non-positive or infinite values")
    elif adjustment_mode == YFinanceAdjustmentMode.RAW_WITH_ADJ_CLOSE:
        non_null_adj = df["adj_close"].dropna()
        if not non_null_adj.empty and ((non_null_adj <= 0).any() or np.isinf(non_null_adj).any()):
            raise SchemaMismatchError("adj_close contains non-positive or infinite values")

    # Key uniqueness: (symbol, date) must be distinct
    duplicates = df.duplicated(subset=["symbol", "date"])
    if duplicates.any():
        raise SchemaMismatchError("Duplicate (symbol, date) keys found in DataFrame")


def evaluate_symbol_outcomes(
    df: pd.DataFrame,
    requested_symbols: tuple[str, ...],
    adjustment_mode: YFinanceAdjustmentMode,
) -> dict[str, YFinanceSymbolOutcome]:
    """Evaluate individual outcome for each requested symbol in the batch."""
    outcomes: dict[str, YFinanceSymbolOutcome] = {}
    if df is None or df.empty:
        return {sym: YFinanceSymbolOutcome.EMPTY for sym in requested_symbols}

    grouped = dict(tuple(df.groupby("symbol")))

    for sym in requested_symbols:
        if sym not in grouped:
            outcomes[sym] = YFinanceSymbolOutcome.EMPTY
            continue

        sym_df = grouped[sym]
        if sym_df.empty:
            outcomes[sym] = YFinanceSymbolOutcome.EMPTY
            continue

        # Check dates and duplicate keys for this symbol
        if sym_df["date"].isna().any() or sym_df["date"].duplicated().any():
            outcomes[sym] = YFinanceSymbolOutcome.INVALID_VALUES
            continue

        # Check core prices
        has_invalid_prices = False
        for col in ("open", "high", "low", "close"):
            v = sym_df[col]
            if (
                v.isna().any()
                or not pd.api.types.is_numeric_dtype(v.dtype)
                or (v <= 0).any()
                or np.isinf(v).any()
            ):
                has_invalid_prices = True
                break

        sym_tol = np.abs(sym_df["close"]) * _OHLC_ULP_REL_TOL
        if (
            has_invalid_prices
            or (sym_df["high"] < sym_df["low"]).any()
            or (sym_df["high"] < np.maximum(sym_df["open"], sym_df["close"]) - sym_tol).any()
            or (sym_df["low"] > np.minimum(sym_df["open"], sym_df["close"]) + sym_tol).any()
            or not pd.api.types.is_numeric_dtype(sym_df["volume"].dtype)
            or (sym_df["volume"] < 0).any()
            or np.isinf(sym_df["volume"]).any()
        ):
            outcomes[sym] = YFinanceSymbolOutcome.INVALID_VALUES
            continue

        # Check adj_close under RAW_WITH_ADJ_CLOSE and AUTO_ADJUSTED
        if adjustment_mode in (
            YFinanceAdjustmentMode.RAW_WITH_ADJ_CLOSE,
            YFinanceAdjustmentMode.AUTO_ADJUSTED,
        ):
            adj = sym_df["adj_close"]
            if (
                adj.isna().any()
                or not pd.api.types.is_numeric_dtype(adj.dtype)
                or (adj <= 0).any()
                or np.isinf(adj).any()
            ):
                outcomes[sym] = YFinanceSymbolOutcome.INVALID_VALUES
                continue

        outcomes[sym] = YFinanceSymbolOutcome.COMPLETE

    return outcomes


@dataclass(frozen=True)
class YFinanceCoverageReport:
    """Coverage audit report for caller-supplied expected sessions."""

    is_covered: bool
    policy: YFinanceCoveragePolicy
    missing_symbols: tuple[str, ...]
    missing_sessions: MappingProxyType[str, tuple[datetime.date, ...]]
    invalid_sessions: MappingProxyType[str, tuple[datetime.date, ...]]
    unverified_prefix_sessions: MappingProxyType[str, tuple[datetime.date, ...]]
    unexpected_sessions: MappingProxyType[str, tuple[datetime.date, ...]] = field(
        default_factory=lambda: MappingProxyType({})
    )


def _parse_iso_date(value: datetime.date | str) -> datetime.date:
    if isinstance(value, datetime.datetime):
        return value.date()
    if isinstance(value, datetime.date):
        return value
    return datetime.date.fromisoformat(str(value).strip())


def validate_yfinance_daily_bar_coverage(
    df: pd.DataFrame,
    symbols: tuple[str, ...],
    expected_sessions: tuple[datetime.date | str, ...],
    policy: YFinanceCoveragePolicy = YFinanceCoveragePolicy.STRICT_EXPECTED_SESSIONS,
    coverage_starts: dict[str, datetime.date | str] | None = None,
    fail_fast: bool = True,
    reject_unexpected_sessions: bool = False,
) -> YFinanceCoverageReport:
    """Audit coverage of valid daily bars against caller-supplied expected sessions."""
    coverage_starts = coverage_starts or {}
    unknown_starts = set(coverage_starts) - set(symbols)
    if unknown_starts:
        raise ValueError(
            f"coverage_starts contains symbols outside requested symbols: {sorted(unknown_starts)}"
        )

    expected_dates = sorted({_parse_iso_date(s) for s in expected_sessions})
    if not expected_dates:
        raise ValueError("expected_sessions cannot be empty")
    expected_set = set(expected_dates)

    parsed_starts: dict[str, datetime.date] = {}
    if policy == YFinanceCoveragePolicy.EXPLICIT_COVERAGE_START:
        for sym, start_raw in coverage_starts.items():
            parsed = _parse_iso_date(start_raw)
            if parsed > expected_dates[-1]:
                raise ValueError(
                    f"coverage_starts[{sym!r}] ({parsed}) is after last expected session ({expected_dates[-1]})"
                )
            parsed_starts[sym] = parsed

    missing_symbols: list[str] = []
    missing_sessions_map: dict[str, tuple[datetime.date, ...]] = {}
    invalid_sessions_map: dict[str, tuple[datetime.date, ...]] = {}
    unverified_prefix_map: dict[str, tuple[datetime.date, ...]] = {}
    unexpected_sessions_map: dict[str, tuple[datetime.date, ...]] = {}

    grouped = dict(tuple(df.groupby("symbol"))) if (df is not None and not df.empty) else {}

    for sym in symbols:
        eff_start = parsed_starts.get(sym)
        if sym not in grouped:
            missing_symbols.append(sym)
            sym_expected = (
                tuple(d for d in expected_dates if d >= eff_start)
                if eff_start is not None
                else tuple(expected_dates)
            )
            missing_sessions_map[sym] = sym_expected
            continue

        sym_df = grouped[sym].set_index("date")
        sym_missing: list[datetime.date] = []
        sym_invalid: list[datetime.date] = []
        sym_unverified_prefix: list[datetime.date] = []

        if reject_unexpected_sessions:
            unexpected = sorted(
                {
                    dt
                    for dt in sym_df.index
                    if dt not in expected_set or (eff_start is not None and dt < eff_start)
                }
            )
            if unexpected:
                unexpected_sessions_map[sym] = tuple(unexpected)

        first_valid_bar_date = None
        if policy == YFinanceCoveragePolicy.FROM_FIRST_VALID_BAR:
            # Find earliest date where price is valid
            for d in sorted(sym_df.index):
                row = sym_df.loc[d]
                c = row["close"] if not isinstance(row, pd.DataFrame) else row["close"].iloc[0]
                if pd.notna(c) and c > 0:
                    first_valid_bar_date = d
                    break

        for expected_dt in expected_dates:
            if eff_start is not None and expected_dt < eff_start:
                continue

            if policy == YFinanceCoveragePolicy.FROM_FIRST_VALID_BAR and (
                first_valid_bar_date is None or expected_dt < first_valid_bar_date
            ):
                sym_unverified_prefix.append(expected_dt)
                continue

            if expected_dt not in sym_df.index:
                sym_missing.append(expected_dt)
                continue

            row = sym_df.loc[expected_dt]
            close_val = row["close"] if not isinstance(row, pd.DataFrame) else row["close"].iloc[0]
            adj_val = (
                row["adj_close"] if not isinstance(row, pd.DataFrame) else row["adj_close"].iloc[0]
            )
            if pd.isna(close_val) or close_val <= 0 or (pd.notna(adj_val) and adj_val <= 0):
                sym_invalid.append(expected_dt)

        if sym_missing:
            missing_sessions_map[sym] = tuple(sym_missing)
        if sym_invalid:
            invalid_sessions_map[sym] = tuple(sym_invalid)
        if sym_unverified_prefix:
            unverified_prefix_map[sym] = tuple(sym_unverified_prefix)

    is_covered = (
        len(missing_symbols) == 0
        and len(missing_sessions_map) == 0
        and len(invalid_sessions_map) == 0
        and len(unexpected_sessions_map) == 0
    )

    report = YFinanceCoverageReport(
        is_covered=is_covered,
        policy=policy,
        missing_symbols=tuple(missing_symbols),
        missing_sessions=MappingProxyType(missing_sessions_map),
        invalid_sessions=MappingProxyType(invalid_sessions_map),
        unverified_prefix_sessions=MappingProxyType(unverified_prefix_map),
        unexpected_sessions=MappingProxyType(unexpected_sessions_map),
    )

    if fail_fast and not is_covered:
        raise CoverageError(
            f"Coverage validation failed under {policy.value}: "
            f"missing_symbols={len(missing_symbols)} missing_sessions={len(missing_sessions_map)} "
            f"invalid_sessions={len(invalid_sessions_map)} "
            f"unexpected_sessions={len(unexpected_sessions_map)}"
        )

    return report


def check_ohlc_anomalies(df: pd.DataFrame) -> list[dict[str, Any]]:
    """Detect OHLC geometric violations (Low <= Open, Close <= High)."""
    if df is None or df.empty:
        return []
    anomalies: list[dict[str, Any]] = []
    for idx, row in df.iterrows():
        o, h, l, c = row.get("open"), row.get("high"), row.get("low"), row.get("close")
        if o is None or h is None or l is None or c is None:
            continue
        if any(pd.isna(x) for x in (o, h, l, c)):
            continue
        of, hf, lf, cf = float(o), float(h), float(l), float(c)
        if hf < lf or hf < of or hf < cf or lf > of or lf > cf:
            anomalies.append(
                {
                    "index": idx,
                    "symbol": row.get("symbol"),
                    "date": row.get("date"),
                    "reason": "ohlc_geometry_violation",
                    "open": o,
                    "high": h,
                    "low": l,
                    "close": c,
                }
            )
    return anomalies


def check_price_jump_anomalies(df: pd.DataFrame, threshold: float = 0.4) -> list[dict[str, Any]]:
    """Detect suspicious daily price return jumps (> threshold) that may indicate 100x or unadjusted splits."""
    if df is None or df.empty or "close" not in df.columns or "date" not in df.columns:
        return []
    anomalies: list[dict[str, Any]] = []
    sorted_df = df.sort_values("date").reset_index(drop=True)
    closes = pd.to_numeric(sorted_df["close"], errors="coerce")
    pct_changes = closes.pct_change()
    for idx in range(1, len(sorted_df)):
        ret = pct_changes.iloc[idx]
        if pd.notna(ret) and abs(ret) >= threshold:
            anomalies.append(
                {
                    "index": idx,
                    "symbol": sorted_df.at[idx, "symbol"]
                    if "symbol" in sorted_df.columns
                    else None,
                    "date": sorted_df.at[idx, "date"],
                    "reason": "suspicious_price_jump",
                    "return": float(ret),
                    "prev_close": float(closes.iloc[idx - 1]),
                    "curr_close": float(closes.iloc[idx]),
                }
            )
    return anomalies


def check_volume_anomalies(df: pd.DataFrame) -> list[dict[str, Any]]:
    """Detect zero or negative volume anomalies."""
    if df is None or df.empty or "volume" not in df.columns:
        return []
    anomalies: list[dict[str, Any]] = []
    for idx, row in df.iterrows():
        vol = row.get("volume")
        if pd.isna(vol) or vol <= 0:
            anomalies.append(
                {
                    "index": idx,
                    "symbol": row.get("symbol"),
                    "date": row.get("date"),
                    "reason": "zero_or_null_volume",
                    "volume": vol,
                }
            )
    return anomalies

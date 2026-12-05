"""Cross-period scale-jump detector for fundamental data quality control."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from ._eod_qc_prep import QualitySeverity, make_finding, opt_float, require_polars
from ._fundamental_qc_prep import (
    CORE_SCALE_STABLE_METRICS,
    DEFAULT_SCALE_JUMP_METRICS,
    FUNDAMENTAL_METRIC_ALIASES,
    KNOWN_FUNDAMENTAL_COLUMNS,
    FundamentalQualityCategory,
)


def validate_requested_jump_columns(columns: Iterable[str] | None) -> tuple[str, ...] | None:
    """Validate caller-supplied scale-jump columns fail-fast."""
    if columns is None:
        return None
    normalized: list[str] = []
    for raw in columns:
        if type(raw) is not str:
            raise TypeError(f"columns entries must be strings, got {type(raw).__name__}")
        name = raw.strip()
        if name not in KNOWN_FUNDAMENTAL_COLUMNS:
            raise ValueError(f"Unknown fundamental scale-jump column: {raw!r}")
        normalized.append(name)
    return tuple(normalized)


def _resolve_jump_metrics(cols: set[str], columns: tuple[str, ...] | None) -> list[str]:
    if columns is None:
        return [m for m in DEFAULT_SCALE_JUMP_METRICS if f"_m_{m}" in cols]
    resolved: list[str] = []
    seen: set[str] = set()
    for name in columns:
        logical = (
            name
            if name in FUNDAMENTAL_METRIC_ALIASES
            else next(m for m, aliases in FUNDAMENTAL_METRIC_ALIASES.items() if name in aliases)
        )
        if f"_m_{logical}" in cols and logical not in seen:
            resolved.append(logical)
            seen.add(logical)
    return resolved


def detect_cross_period_scale_jumps_work(
    work: Any,
    columns: tuple[str, ...] | None,
    jump_ratio_threshold: float,
    min_base_value: float,
    finding_cls: Any,
) -> list[Any]:
    if work.is_empty():
        return []
    pl_mod = require_polars()
    metrics = _resolve_jump_metrics(set(work.columns), columns)
    if not metrics:
        return []

    dedup = work.unique(
        subset=["_entity", "_period_bucket", "_currency", "_dt"],
        keep="last",
        maintain_order=True,
    )
    grp = ["_entity", "_period_bucket", "_currency"]
    findings: list[Any] = []
    for metric in metrics:
        m_col = f"_m_{metric}"
        c = pl_mod.col(m_col)
        non_null = dedup.filter((c.is_not_null() & c.is_finite()).fill_null(False)).sort(
            [*grp, "_dt"], maintain_order=True
        )
        if non_null.height < 2:
            continue

        cur = pl_mod.col(m_col)
        prv = cur.shift(1).over(grp)
        nxt = cur.shift(-1).over(grp)
        same_sign = (cur * prv) > 0.0
        base_ok = pl_mod.min_horizontal(cur.abs(), prv.abs()) >= min_base_value
        step_ratio = pl_mod.max_horizontal((cur / prv).abs(), (prv / cur).abs())
        prev_jump = (
            prv.is_not_null() & same_sign & base_ok & (step_ratio >= jump_ratio_threshold)
        ).fill_null(False)

        rev_ratio = pl_mod.max_horizontal((cur / nxt).abs(), (nxt / cur).abs())
        pn_ratio = pl_mod.max_horizontal((prv / nxt).abs(), (nxt / prv).abs())
        is_isolated_spike = (
            prev_jump
            & nxt.is_not_null()
            & ((cur * nxt) > 0.0)
            & (pl_mod.min_horizontal(cur.abs(), nxt.abs()) >= min_base_value)
            & (rev_ratio >= jump_ratio_threshold)
            & (pn_ratio < jump_ratio_threshold)
        ).fill_null(False)
        was_preceded_by_spike = is_isolated_spike.shift(1).over(grp).fill_null(False)

        flagged = non_null.with_columns(
            prv.alias("_prev_val"),
            nxt.alias("_next_val"),
            step_ratio.alias("_step_ratio"),
            is_isolated_spike.alias("_is_spike"),
        ).filter(prev_jump & (~was_preceded_by_spike))
        if flagged.is_empty():
            continue

        for entity, d_str, p_bucket, ccy, cur_v, prv_v, nxt_v, s_ratio, spike in flagged.select(
            [
                "_entity",
                "_date_str",
                "_period_bucket",
                "_currency",
                m_col,
                "_prev_val",
                "_next_val",
                "_step_ratio",
                "_is_spike",
            ]
        ).iter_rows():
            c_num = opt_float(cur_v)
            p_num = opt_float(prv_v)
            r_num = opt_float(s_ratio)
            if c_num is None or p_num is None or r_num is None:
                continue
            is_error = bool(spike) or metric in CORE_SCALE_STABLE_METRICS or r_num >= 1000.0
            severity = QualitySeverity.ERROR if is_error else QualitySeverity.WARNING
            findings.append(
                make_finding(
                    finding_cls,
                    str(entity),
                    str(d_str),
                    FundamentalQualityCategory.CROSS_PERIOD_SCALE_JUMP,
                    severity,
                    f"{metric} jumped {r_num:.1f}x across periods ({p_num:g} -> {c_num:g})",
                    {
                        "metric": metric,
                        "period_bucket": str(p_bucket),
                        "currency": str(ccy),
                        "previous_value": p_num,
                        "current_value": c_num,
                        "next_value": opt_float(nxt_v),
                        "ratio": r_num,
                        "is_isolated_spike": bool(spike),
                    },
                )
            )
    return findings

"""Offline, single-core Polars fundamental financial-statement quality control."""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from ._eod_qc_prep import QualitySeverity
from ._fundamental_qc_detectors import (
    detect_gross_profit_identity_violations_work,
    detect_shares_eps_mismatch_work,
)
from ._fundamental_qc_jumps import (
    detect_cross_period_scale_jumps_work,
    validate_requested_jump_columns,
)
from ._fundamental_qc_prep import FundamentalQualityCategory, prepare_fundamentals
from .eod_qc import QualityFinding

if TYPE_CHECKING:
    import pandas as pd
    import polars as pl

    DataFrameInput = pd.DataFrame | pl.DataFrame
else:
    DataFrameInput = Any


@dataclass(frozen=True)
class FundamentalQcReport:
    """Aggregated fundamental financial-statement quality control report."""

    dataset: str
    status: str
    total_rows: int
    entity_count: int
    findings: tuple[QualityFinding, ...]
    summary_counts: MappingProxyType[str, int]

    def __post_init__(self) -> None:
        object.__setattr__(self, "findings", tuple(self.findings))
        if not isinstance(self.summary_counts, MappingProxyType):
            object.__setattr__(self, "summary_counts", MappingProxyType(dict(self.summary_counts)))

    def to_dict(self) -> dict[str, Any]:
        return {
            "dataset": self.dataset,
            "status": self.status,
            "total_rows": self.total_rows,
            "entity_count": self.entity_count,
            "summary_counts": dict(self.summary_counts),
            "findings": [f.to_dict() for f in self.findings],
        }

    def to_markdown(self) -> str:
        err_c = self.summary_counts.get("ERROR", 0)
        warn_c = self.summary_counts.get("WARNING", 0)
        info_c = self.summary_counts.get("INFO", 0)
        lines = [
            f"# Fundamental Quality Control Report ({self.dataset})",
            "",
            f"- **Status**: **{self.status}**",
            f"- **Total Rows**: {self.total_rows} | **Entities**: {self.entity_count}",
            f"- **Findings**: {len(self.findings)} (ERROR={err_c}, WARNING={warn_c}, INFO={info_c})",
            "",
            "| Category | Count |",
            "| :--- | :---: |",
            *(
                f"| `{cat.value}` | {self.summary_counts.get(cat.value, 0)} |"
                for cat in FundamentalQualityCategory
            ),
        ]
        if self.findings:
            lines.extend(
                [
                    "",
                    "| Entity | Date | Severity | Category | Message |",
                    "| :--- | :---: | :---: | :--- | :--- |",
                ]
            )
            for f in self.findings[:50]:
                lines.append(
                    f"| `{f.symbol}` | `{f.date}` | **{f.severity.value}** | "
                    f"`{f.category.value}` | {f.message} |"
                )
        return "\n".join(lines)


def _validate_threshold(name: str, val: float, *, min_val: float, strict_gt: bool) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise TypeError(f"{name} must be a real number, got {type(val).__name__}")
    num = float(val)
    if not math.isfinite(num):
        raise ValueError(f"{name} must be finite")
    if (strict_gt and num <= min_val) or (not strict_gt and num < min_val):
        op = ">" if strict_gt else ">="
        raise ValueError(f"{name} must be {op} {min_val}")
    return num


def detect_gross_profit_identity_violations(
    fundamentals_df: DataFrameInput,
    *,
    rel_tol: float = 0.02,
    scale_ratio_threshold: float = 100.0,
    entity_col: str | None = None,
    date_col: str | None = None,
) -> list[QualityFinding]:
    """Flag rows violating ``gross_profit = revenue - cost_of_revenue`` or ``revenue << gross_profit``."""
    rel_tol_v = _validate_threshold("rel_tol", rel_tol, min_val=0.0, strict_gt=False)
    scale_v = _validate_threshold(
        "scale_ratio_threshold", scale_ratio_threshold, min_val=1.0, strict_gt=True
    )
    work, _ = prepare_fundamentals(fundamentals_df, entity_col=entity_col, date_col=date_col)
    return detect_gross_profit_identity_violations_work(work, rel_tol_v, scale_v, QualityFinding)


def detect_shares_eps_mismatch(
    fundamentals_df: DataFrameInput,
    *,
    ratio_threshold: float = 100.0,
    dei_implied_ratio_threshold: float = 1000.0,
    max_plausible_shares: float = 1e12,
    uncorroborated_shares_threshold: float = 2e11,
    min_abs_eps: float = 0.05,
    min_abs_net_income: float = 1e5,
    entity_col: str | None = None,
    date_col: str | None = None,
) -> list[QualityFinding]:
    """Flag implausible share counts and ``net_income / diluted_shares vs eps_diluted`` conflicts."""
    ratio_v = _validate_threshold("ratio_threshold", ratio_threshold, min_val=1.0, strict_gt=True)
    dei_v = _validate_threshold(
        "dei_implied_ratio_threshold",
        dei_implied_ratio_threshold,
        min_val=1.0,
        strict_gt=True,
    )
    max_s_v = _validate_threshold(
        "max_plausible_shares", max_plausible_shares, min_val=0.0, strict_gt=True
    )
    tier_s_v = _validate_threshold(
        "uncorroborated_shares_threshold",
        uncorroborated_shares_threshold,
        min_val=0.0,
        strict_gt=True,
    )
    eps_v = _validate_threshold("min_abs_eps", min_abs_eps, min_val=0.0, strict_gt=True)
    ni_v = _validate_threshold(
        "min_abs_net_income", min_abs_net_income, min_val=0.0, strict_gt=False
    )
    work, _ = prepare_fundamentals(fundamentals_df, entity_col=entity_col, date_col=date_col)
    return detect_shares_eps_mismatch_work(
        work,
        ratio_v,
        dei_v,
        max_s_v,
        min(tier_s_v, max_s_v),
        eps_v,
        ni_v,
        QualityFinding,
    )


def detect_cross_period_scale_jumps(
    fundamentals_df: DataFrameInput,
    *,
    columns: Iterable[str] | None = None,
    jump_ratio_threshold: float = 500.0,
    min_base_value: float = 1e5,
    entity_col: str | None = None,
    date_col: str | None = None,
) -> list[QualityFinding]:
    """Flag >= jump_ratio_threshold consecutive scale jumps within same entity/period_kind/currency."""
    req_cols = validate_requested_jump_columns(columns)
    jump_v = _validate_threshold(
        "jump_ratio_threshold", jump_ratio_threshold, min_val=1.0, strict_gt=True
    )
    base_v = _validate_threshold("min_base_value", min_base_value, min_val=0.0, strict_gt=True)
    work, _ = prepare_fundamentals(fundamentals_df, entity_col=entity_col, date_col=date_col)
    return detect_cross_period_scale_jumps_work(work, req_cols, jump_v, base_v, QualityFinding)


def run_fundamental_qc(
    fundamentals_df: DataFrameInput,
    *,
    dataset: str = "unknown",
    entity_col: str | None = None,
    date_col: str | None = None,
    gross_profit_rel_tol: float = 0.02,
    gross_profit_scale_ratio: float = 100.0,
    shares_ratio_threshold: float = 100.0,
    dei_implied_ratio_threshold: float = 1000.0,
    max_plausible_shares: float = 1e12,
    uncorroborated_shares_threshold: float = 2e11,
    min_abs_eps: float = 0.05,
    min_abs_net_income: float = 1e5,
    jump_columns: Iterable[str] | None = None,
    jump_ratio_threshold: float = 500.0,
    jump_min_base_value: float = 1e5,
) -> FundamentalQcReport:
    """Run all vectorized Polars fundamental quality control detectors and assemble a report."""
    gp_tol_v = _validate_threshold(
        "gross_profit_rel_tol", gross_profit_rel_tol, min_val=0.0, strict_gt=False
    )
    gp_scale_v = _validate_threshold(
        "gross_profit_scale_ratio", gross_profit_scale_ratio, min_val=1.0, strict_gt=True
    )
    s_ratio_v = _validate_threshold(
        "shares_ratio_threshold", shares_ratio_threshold, min_val=1.0, strict_gt=True
    )
    dei_v = _validate_threshold(
        "dei_implied_ratio_threshold",
        dei_implied_ratio_threshold,
        min_val=1.0,
        strict_gt=True,
    )
    max_s_v = _validate_threshold(
        "max_plausible_shares", max_plausible_shares, min_val=0.0, strict_gt=True
    )
    tier_s_v = _validate_threshold(
        "uncorroborated_shares_threshold",
        uncorroborated_shares_threshold,
        min_val=0.0,
        strict_gt=True,
    )
    eps_v = _validate_threshold("min_abs_eps", min_abs_eps, min_val=0.0, strict_gt=True)
    ni_v = _validate_threshold(
        "min_abs_net_income", min_abs_net_income, min_val=0.0, strict_gt=False
    )
    req_cols = validate_requested_jump_columns(jump_columns)
    jump_v = _validate_threshold(
        "jump_ratio_threshold", jump_ratio_threshold, min_val=1.0, strict_gt=True
    )
    jump_base_v = _validate_threshold(
        "jump_min_base_value", jump_min_base_value, min_val=0.0, strict_gt=True
    )
    work, _ = prepare_fundamentals(fundamentals_df, entity_col=entity_col, date_col=date_col)
    findings: list[QualityFinding] = [
        *detect_gross_profit_identity_violations_work(work, gp_tol_v, gp_scale_v, QualityFinding),
        *detect_shares_eps_mismatch_work(
            work,
            s_ratio_v,
            dei_v,
            max_s_v,
            min(tier_s_v, max_s_v),
            eps_v,
            ni_v,
            QualityFinding,
        ),
        *detect_cross_period_scale_jumps_work(work, req_cols, jump_v, jump_base_v, QualityFinding),
    ]
    counts: dict[str, int] = {sev.value: 0 for sev in QualitySeverity}
    counts.update({cat.value: 0 for cat in FundamentalQualityCategory})
    for f in findings:
        counts[f.severity.value] += 1
        counts[f.category.value] += 1
    status = (
        "BLOCKED_DATA" if counts["ERROR"] > 0 else ("WARN" if counts["WARNING"] > 0 else "PASSED")
    )
    return FundamentalQcReport(
        dataset=dataset,
        status=status,
        total_rows=0 if fundamentals_df is None else len(fundamentals_df),
        entity_count=int(work["_entity"].n_unique()) if not work.is_empty() else 0,
        findings=tuple(findings),
        summary_counts=MappingProxyType(counts),
    )


__all__ = [
    "FundamentalQcReport",
    "FundamentalQualityCategory",
    "detect_cross_period_scale_jumps",
    "detect_gross_profit_identity_violations",
    "detect_shares_eps_mismatch",
    "run_fundamental_qc",
]

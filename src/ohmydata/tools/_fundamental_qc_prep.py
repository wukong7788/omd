"""Internal normalization, enums, and Polars column preparation for fundamental QC."""

from __future__ import annotations

from collections.abc import Sequence
from enum import StrEnum
from typing import Any

from ._eod_qc_prep import (
    date_expr_from_dtype,
    require_polars,
    to_polars_frame,
)

# Logical metric -> ordered candidate column names (native first, then USD-translated).
FUNDAMENTAL_METRIC_ALIASES: dict[str, tuple[str, ...]] = {
    "revenue": ("revenue", "revenue_usd"),
    "cost_of_revenue": ("cost_of_revenue", "cost_of_revenue_usd"),
    "gross_profit": ("gross_profit", "gross_profit_usd"),
    "operating_income": ("operating_income", "operating_income_usd"),
    "net_income": ("net_income", "net_income_usd"),
    "ocf": ("ocf", "ocf_usd"),
    "capex": ("capex", "capex_usd"),
    "rnd": ("rnd", "rnd_usd"),
    "sbc": ("sbc", "sbc_usd"),
    "amortization_of_intangibles": (
        "amortization_of_intangibles",
        "amortization_of_intangibles_usd",
    ),
    "total_assets": ("total_assets", "total_assets_usd"),
    "total_debt": ("total_debt", "total_debt_usd"),
    "cash_and_equivalents": ("cash_and_equivalents", "cash_and_equivalents_usd"),
    "diluted_shares": ("diluted_shares",),
    "eps_diluted": ("eps_diluted", "eps_diluted_usd"),
    "dei_shares_outstanding": ("dei_shares_outstanding",),
}

DEFAULT_SCALE_JUMP_METRICS: tuple[str, ...] = (
    "revenue",
    "cost_of_revenue",
    "gross_profit",
    "operating_income",
    "net_income",
    "ocf",
    "total_assets",
    "diluted_shares",
    "dei_shares_outstanding",
)

KNOWN_FUNDAMENTAL_COLUMNS: frozenset[str] = frozenset(
    {
        *FUNDAMENTAL_METRIC_ALIASES.keys(),
        *(alias for aliases in FUNDAMENTAL_METRIC_ALIASES.values() for alias in aliases),
    }
)

CORE_SCALE_STABLE_METRICS: frozenset[str] = frozenset(
    {"revenue", "total_assets", "diluted_shares", "dei_shares_outstanding"}
)


class FundamentalQualityCategory(StrEnum):
    """Taxonomy of fundamental accounting and scale quality findings."""

    GROSS_PROFIT_IDENTITY = "GROSS_PROFIT_IDENTITY"
    IMPLAUSIBLE_SHARE_COUNT = "IMPLAUSIBLE_SHARE_COUNT"
    SHARES_EPS_NET_INCOME_MISMATCH = "SHARES_EPS_NET_INCOME_MISMATCH"
    SHARES_DEI_DIVERGENCE = "SHARES_DEI_DIVERGENCE"
    CROSS_PERIOD_SCALE_JUMP = "CROSS_PERIOD_SCALE_JUMP"


def resolve_entity_col(cols: Sequence[str], entity_col: str | None) -> str:
    """Resolve the entity identifier column ('symbol', 'canonical_symbol', or 'cik')."""
    if entity_col is not None:
        if entity_col not in cols:
            raise ValueError(f"fundamentals_df missing requested entity_col: {entity_col!r}")
        return entity_col
    for candidate in ("symbol", "canonical_symbol", "cik"):
        if candidate in cols:
            return candidate
    raise ValueError("fundamentals_df must contain a 'symbol', 'canonical_symbol', or 'cik' column")


def resolve_date_col(cols: Sequence[str], date_col: str | None) -> str:
    """Resolve the observation period-end date column."""
    if date_col is not None:
        if date_col not in cols:
            raise ValueError(f"fundamentals_df missing requested date_col: {date_col!r}")
        return date_col
    for candidate in ("period_end", "report_date", "date", "filing_date"):
        if candidate in cols:
            return candidate
    raise ValueError(
        "fundamentals_df must contain a 'period_end', 'report_date', 'date', or 'filing_date' column"
    )


def prepare_fundamentals(
    fundamentals_df: Any,
    *,
    entity_col: str | None = None,
    date_col: str | None = None,
) -> tuple[Any, dict[str, str]]:
    """Normalize entity/date/metric columns into a sorted Polars DataFrame without mutation."""
    pl_mod = require_polars()
    if fundamentals_df is None:
        return pl_mod.DataFrame(), {}
    frame = to_polars_frame(fundamentals_df)
    if frame.is_empty():
        return pl_mod.DataFrame(), {}

    e_col = resolve_entity_col(frame.columns, entity_col)
    d_col = resolve_date_col(frame.columns, date_col)
    dt_expr = date_expr_from_dtype(d_col, frame.schema[d_col], pl_mod)

    resolved_cols: dict[str, str] = {}
    for metric, aliases in FUNDAMENTAL_METRIC_ALIASES.items():
        for col_name in aliases:
            if col_name in frame.columns:
                resolved_cols[metric] = col_name
                break

    base_exprs: list[Any] = [
        pl_mod.col(e_col).cast(pl_mod.String).alias("_entity"),
        dt_expr.alias("_dt"),
    ]
    if "period_kind" in frame.columns:
        pk_norm = (
            pl_mod.col("period_kind")
            .cast(pl_mod.String)
            .str.strip_chars()
            .str.to_uppercase()
            .fill_null("ALL")
        )
        base_exprs.append(
            pl_mod.when(pk_norm == "Q4_DERIVED")
            .then(pl_mod.lit("Q"))
            .otherwise(pk_norm)
            .alias("_period_bucket")
        )
    else:
        base_exprs.append(pl_mod.lit("ALL").alias("_period_bucket"))

    ccy_source = (
        "reporting_currency"
        if "reporting_currency" in frame.columns
        else ("original_currency" if "original_currency" in frame.columns else None)
    )
    if ccy_source is not None:
        base_exprs.append(
            pl_mod.col(ccy_source)
            .cast(pl_mod.String)
            .str.strip_chars()
            .str.to_uppercase()
            .fill_null("UNKNOWN")
            .alias("_currency")
        )
    else:
        base_exprs.append(pl_mod.lit("ALL").alias("_currency"))

    if "accepted_at" in frame.columns:
        base_exprs.append(pl_mod.col("accepted_at").cast(pl_mod.String).alias("_accepted_sort"))
    elif "filing_date" in frame.columns:
        base_exprs.append(pl_mod.col("filing_date").cast(pl_mod.String).alias("_accepted_sort"))
    else:
        base_exprs.append(pl_mod.lit("").alias("_accepted_sort"))

    for metric, source_col in resolved_cols.items():
        base_exprs.append(
            pl_mod.col(source_col).cast(pl_mod.Float64, strict=False).alias(f"_m_{metric}")
        )

    work = (
        frame.with_columns(base_exprs)
        .filter(pl_mod.col("_entity").is_not_null() & pl_mod.col("_dt").is_not_null())
        .with_columns(pl_mod.col("_dt").dt.strftime("%Y-%m-%d").alias("_date_str"))
        .sort(
            ["_entity", "_period_bucket", "_currency", "_dt", "_accepted_sort"], maintain_order=True
        )
    )
    return work, resolved_cols

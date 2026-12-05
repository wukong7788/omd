"""Same-filing accounting-identity corroboration and quality flags for SEC bulk ZIP."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from ._bulk_zip_concepts import _SUPPORTED_NAMESPACES, SEC_FUNDAMENTAL_CONCEPTS
from ._bulk_zip_models import (
    _currency_from_unit,
    _is_valid_fundamental_unit,
    _select_by_precedence,
)
from ._metric_arithmetic import exact_sum

_REV_IDENTITY_REL_TOL = Decimal("0.01")
_REV_SCALE_RATIO_HIGH = Decimal(100)
_REV_SCALE_RATIO_LOW = Decimal("0.01")
_REV_BELOW_GP_FACTOR = Decimal("0.5")


@dataclass(frozen=True)
class RevenueSelectionResult:
    """Selected revenue fact with optional bypass provenance."""

    selected: Any | None
    selection_reason: str | None = None
    bypassed_candidates: tuple[Any, ...] = ()


def _fact_summary(fact: Any) -> dict[str, str]:
    return {
        "namespace": fact.namespace,
        "tag": fact.tag,
        "unit": fact.unit,
        "value": str(fact.value),
    }


def select_revenue_fact_with_evidence(
    candidates: list[Any],
    *,
    currency: str | None = None,
    cor_fact: Any | None = None,
    gp_fact: Any | None = None,
) -> RevenueSelectionResult:
    """Select revenue, preferring aliases matching ``COR + GP`` and avoiding false zeros."""
    target_currency = currency.upper() if currency is not None else None
    eligible = [
        fact
        for fact in candidates
        if fact.tag in SEC_FUNDAMENTAL_CONCEPTS["revenue"].get(fact.namespace, ())
        and _is_valid_fundamental_unit("revenue", fact.unit)
        and (target_currency is None or _currency_from_unit(fact.unit) == target_currency)
    ]
    if not eligible:
        return RevenueSelectionResult(None)

    ordered_candidates: list[Any] = []
    saw_ambiguous_before_first = False
    for namespace in _SUPPORTED_NAMESPACES:
        for tag in SEC_FUNDAMENTAL_CONCEPTS["revenue"].get(namespace, ()):
            matched = [f for f in eligible if f.namespace == namespace and f.tag == tag]
            if not matched:
                continue
            unique_vals = {(f.value, f.unit, f.start, f.end) for f in matched}
            if len(unique_vals) == 1:
                ordered_candidates.append(matched[0])
            elif not ordered_candidates:
                saw_ambiguous_before_first = True

    if not ordered_candidates:
        return RevenueSelectionResult(None)

    resolved_cor = (
        cor_fact
        if cor_fact is not None
        else _select_by_precedence("cost_of_revenue", candidates, currency=currency)
    )
    resolved_gp = (
        gp_fact
        if gp_fact is not None
        else _select_by_precedence("gross_profit", candidates, currency=currency)
    )

    expected_rev: Decimal | None = None
    expected_rev_ccy: str | None = None
    if resolved_cor is not None and resolved_gp is not None:
        cor_ccy = _currency_from_unit(resolved_cor.unit)
        gp_ccy = _currency_from_unit(resolved_gp.unit)
        if cor_ccy is not None and cor_ccy == gp_ccy:
            expected_rev = exact_sum((resolved_cor.value, resolved_gp.value))
            expected_rev_ccy = cor_ccy

    if expected_rev is not None and expected_rev > 0:
        for idx, cand in enumerate(ordered_candidates):
            if expected_rev_ccy is not None and _currency_from_unit(cand.unit) != expected_rev_ccy:
                continue
            rel_err = abs(cand.value - expected_rev) / expected_rev
            if rel_err <= _REV_IDENTITY_REL_TOL:
                if idx > 0 or saw_ambiguous_before_first:
                    return RevenueSelectionResult(
                        selected=cand,
                        selection_reason="accounting_identity_corroborated",
                        bypassed_candidates=tuple(ordered_candidates[:idx]),
                    )
                return RevenueSelectionResult(selected=cand)

    if saw_ambiguous_before_first:
        return RevenueSelectionResult(None)

    first = ordered_candidates[0]
    if first.value == 0:
        for idx, cand in enumerate(ordered_candidates[1:], start=1):
            if cand.value > 0:
                return RevenueSelectionResult(
                    selected=cand,
                    selection_reason="nonzero_alias_over_zero",
                    bypassed_candidates=tuple(ordered_candidates[:idx]),
                )
    return RevenueSelectionResult(selected=first)


def append_quality_flag(provenance: dict[str, Any], flag: dict[str, Any]) -> None:
    """Append a structured quality flag to ``provenance['quality_flags']`` without duplication."""
    flags = provenance.setdefault("quality_flags", [])
    if not isinstance(flags, list):
        flags = []
        provenance["quality_flags"] = flags
    if flag not in flags:
        flags.append(flag)


def record_revenue_selection_provenance(
    provenance: dict[str, Any],
    result: RevenueSelectionResult,
) -> None:
    """Attach bypass metadata and flag to ``provenance`` when revenue tag precedence was overridden."""
    if result.selected is None or result.selection_reason is None:
        return
    rev_meta = provenance.get("revenue")
    bypassed = [_fact_summary(f) for f in result.bypassed_candidates]
    if isinstance(rev_meta, dict):
        rev_meta["selection_reason"] = result.selection_reason
        if bypassed:
            rev_meta["bypassed_candidates"] = bypassed
    append_quality_flag(
        provenance,
        {
            "code": "REVENUE_TAG_OVERRIDDEN",
            "severity": "INFO",
            "metric": "revenue",
            "reason": result.selection_reason,
            "selected_tag": f"{result.selected.namespace}:{result.selected.tag}",
            "selected_value": str(result.selected.value),
            "bypassed_candidates": bypassed,
        },
    )


def check_revenue_identity(
    values: dict[str, Decimal | None],
    provenance: dict[str, Any],
) -> None:
    """Flag severe ``revenue`` vs ``cost_of_revenue + gross_profit`` conflicts in ``provenance``."""
    existing_flags = provenance.get("quality_flags")
    if isinstance(existing_flags, list):
        filtered = [
            item
            for item in existing_flags
            if not (isinstance(item, dict) and item.get("code") == "REVENUE_IDENTITY_CONFLICT")
        ]
        if filtered:
            provenance["quality_flags"] = filtered
        else:
            provenance.pop("quality_flags", None)
    rev = values.get("revenue")
    cor = values.get("cost_of_revenue")
    gp = values.get("gross_profit")
    if rev is None or gp is None:
        return
    gp_meta = provenance.get("gross_profit")
    if isinstance(gp_meta, dict) and gp_meta.get("derived_from") == "revenue_minus_cost_of_revenue":
        return

    if cor is not None:
        expected_rev = exact_sum((cor, gp))
        if expected_rev > 0:
            if rev <= 0:
                append_quality_flag(
                    provenance,
                    {
                        "code": "REVENUE_IDENTITY_CONFLICT",
                        "severity": "ERROR",
                        "metric": "revenue",
                        "reason": "non_positive_revenue_vs_cor_plus_gp",
                        "revenue": str(rev),
                        "cost_of_revenue": str(cor),
                        "gross_profit": str(gp),
                        "expected_revenue": str(expected_rev),
                    },
                )
                return
            rel_err = abs(rev - expected_rev) / expected_rev
            if rel_err > _REV_IDENTITY_REL_TOL:
                ratio = rev / expected_rev
                if ratio >= _REV_SCALE_RATIO_HIGH or ratio <= _REV_SCALE_RATIO_LOW:
                    severity, reason = "ERROR", "scale_mismatch_vs_cor_plus_gp"
                elif gp > 0 and rev < gp * _REV_BELOW_GP_FACTOR:
                    severity, reason = "ERROR", "revenue_below_gross_profit"
                else:
                    severity, reason = "WARNING", "accounting_identity_mismatch"
                append_quality_flag(
                    provenance,
                    {
                        "code": "REVENUE_IDENTITY_CONFLICT",
                        "severity": severity,
                        "metric": "revenue",
                        "reason": reason,
                        "revenue": str(rev),
                        "cost_of_revenue": str(cor),
                        "gross_profit": str(gp),
                        "expected_revenue": str(expected_rev),
                        "ratio": f"{round(ratio, 6):f}".rstrip("0").rstrip(".") or "0",
                    },
                )
            return

    if gp > 0 and (rev <= 0 or rev < gp * _REV_BELOW_GP_FACTOR):
        append_quality_flag(
            provenance,
            {
                "code": "REVENUE_IDENTITY_CONFLICT",
                "severity": "ERROR",
                "metric": "revenue",
                "reason": "revenue_below_gross_profit",
                "revenue": str(rev),
                "gross_profit": str(gp),
            },
        )


__all__ = [
    "RevenueSelectionResult",
    "append_quality_flag",
    "check_revenue_identity",
    "record_revenue_selection_provenance",
    "select_revenue_fact_with_evidence",
]

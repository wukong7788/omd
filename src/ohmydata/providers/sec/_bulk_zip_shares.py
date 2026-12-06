"""Share-count and DEI shares outstanding cross-validation guardrails for SEC bulk ZIP."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from ._bulk_zip_quality import append_quality_flag
from ._bulk_zip_shares_rules import (
    _DEI_IMPLIED_CONFLICT_RATIO,
    _MAX_PLAUSIBLE_SHARES,
    _MILLION_SHARE_THRESHOLD,
    _SHARE_CONFLICT_RATIO,
    _SHARE_CORROBORATION_RATIO,
    _TINY_SHARE_THRESHOLD,
    _check_single_share_metric,
    _check_uncorroborated_bounds,
    _implied_shares_from_ni_eps,
    _ratio,
    _reject_dei_shares,
    _reject_diluted_shares,
    compute_pit_share_baseline,
    has_share_error_flags,
)


def _adjudicate_share_pair(
    values: dict[str, Decimal | None],
    provenance: dict[str, Any],
    d: Decimal,
    s: Decimal,
    dei_end: date | None,
    dei_meta: dict[str, str] | None,
    valid_imp: Decimal | None,
    raw_imp: Decimal | None,
    pit_usable: Decimal | None,
) -> tuple[Decimal | None, date | None]:
    """Adjudicate when both ``diluted_shares`` and ``dei_shares_outstanding`` are present."""
    if _ratio(d, s) < _SHARE_CONFLICT_RATIO:
        if raw_imp is not None and _ratio(d, s) <= _SHARE_CORROBORATION_RATIO:
            if (
                _ratio(d, raw_imp) >= _SHARE_CONFLICT_RATIO
                and _ratio(s, raw_imp) >= _SHARE_CONFLICT_RATIO
            ):
                append_quality_flag(
                    provenance,
                    {
                        "code": "SHARES_NI_EPS_CONFLICT",
                        "severity": "WARNING",
                        "metric": "diluted_shares",
                        "reason": "corroborated_shares_conflict_with_ni_eps",
                        "diluted_shares": str(d),
                        "dei_shares_outstanding": str(s),
                        "implied_shares_ni_eps": str(round(raw_imp, 2)),
                    },
                )
            return s, dei_end
        if valid_imp is not None:
            if (
                _ratio(d, valid_imp) >= _SHARE_CONFLICT_RATIO
                and _ratio(s, valid_imp) <= _SHARE_CORROBORATION_RATIO
            ):
                _reject_diluted_shares(
                    values,
                    provenance,
                    reason="contradicts_ni_eps_while_dei_corroborated",
                    raw_value=d,
                    dei_val=s,
                    implied_shares=valid_imp,
                )
            elif (
                _ratio(s, valid_imp) >= _DEI_IMPLIED_CONFLICT_RATIO
                and _ratio(d, valid_imp) <= _SHARE_CORROBORATION_RATIO
            ):
                return _reject_dei_shares(
                    provenance,
                    dei_meta,
                    reason="contradicts_ni_eps_while_diluted_corroborated",
                    raw_value=s,
                    diluted_val=d,
                    implied_shares=valid_imp,
                )
        return s, dei_end

    d_bad_imp = valid_imp is not None and _ratio(d, valid_imp) >= _SHARE_CONFLICT_RATIO
    s_bad_imp = valid_imp is not None and _ratio(s, valid_imp) >= _SHARE_CONFLICT_RATIO
    d_ok_pit = pit_usable is not None and _ratio(d, pit_usable) <= _SHARE_CORROBORATION_RATIO
    s_ok_pit = pit_usable is not None and _ratio(s, pit_usable) <= _SHARE_CORROBORATION_RATIO
    d_bad_pit = pit_usable is not None and _ratio(d, pit_usable) >= _SHARE_CONFLICT_RATIO
    s_bad_pit = pit_usable is not None and _ratio(s, pit_usable) >= _SHARE_CONFLICT_RATIO

    reject_d_reason: str | None = None
    reject_s_reason: str | None = None
    if d_bad_imp and not s_bad_imp:
        reject_d_reason = "contradicts_dei_and_ni_eps"
    elif s_bad_imp and not d_bad_imp:
        reject_s_reason = "contradicts_diluted_and_ni_eps"
    elif d_bad_imp and s_bad_imp:
        if d_ok_pit and not s_ok_pit:
            reject_s_reason = "contradicts_diluted_and_pit_baseline"
        elif s_ok_pit and not d_ok_pit:
            reject_d_reason = "contradicts_dei_and_pit_baseline"
        else:
            reject_d_reason = reject_s_reason = "contradicts_ni_eps_and_peer"
    elif d_bad_pit and not s_bad_pit:
        reject_d_reason = "contradicts_dei_and_pit_baseline"
    elif s_bad_pit and not d_bad_pit:
        reject_s_reason = "contradicts_diluted_and_pit_baseline"
    elif d < _TINY_SHARE_THRESHOLD and s >= _MILLION_SHARE_THRESHOLD:
        reject_d_reason = "tiny_diluted_shares_vs_dei"
    elif s < _TINY_SHARE_THRESHOLD and d >= _MILLION_SHARE_THRESHOLD:
        reject_s_reason = "tiny_dei_shares_vs_diluted"
    else:
        reject_d_reason = reject_s_reason = "ambiguous_shares_dei_scale_conflict"

    if reject_d_reason is not None:
        _reject_diluted_shares(
            values,
            provenance,
            reason=reject_d_reason,
            raw_value=d,
            dei_val=s,
            implied_shares=valid_imp or raw_imp,
        )
    dei_out: Decimal | None = s
    end_out: date | None = dei_end
    if reject_s_reason is not None:
        dei_out, end_out = _reject_dei_shares(
            provenance,
            dei_meta,
            reason=reject_s_reason,
            raw_value=s,
            diluted_val=d,
            implied_shares=valid_imp or raw_imp,
        )
    return dei_out, end_out


def _enforce_metric_check(
    values: dict[str, Decimal | None],
    provenance: dict[str, Any],
    *,
    dei_val: Decimal | None,
    dei_end: date | None,
    dei_meta: dict[str, str] | None,
    valid_imp: Decimal | None,
    pit_usable: Decimal | None,
    single_mode: bool,
) -> tuple[Decimal | None, date | None]:
    d = values.get("diluted_shares")
    if d is not None and (not single_mode or dei_val is None):
        out = (
            _check_single_share_metric(
                metric_name="diluted_shares",
                val=d,
                conflict_ratio=_SHARE_CONFLICT_RATIO,
                valid_imp=valid_imp,
                pit_usable=pit_usable,
                provenance=provenance,
            )
            if single_mode
            else _check_uncorroborated_bounds(
                metric_name="diluted_shares",
                val=d,
                valid_imp=valid_imp,
                pit_usable=pit_usable,
                provenance=provenance,
            )
        )
        if out is not None:
            _reject_diluted_shares(
                values,
                provenance,
                reason=out[0],
                raw_value=d,
                dei_val=dei_val,
                implied_shares=valid_imp,
                severity=out[1],
                extra=out[2],
            )
    if dei_val is not None and (not single_mode or values.get("diluted_shares") is None):
        out = (
            _check_single_share_metric(
                metric_name="dei_shares_outstanding",
                val=dei_val,
                conflict_ratio=_DEI_IMPLIED_CONFLICT_RATIO,
                valid_imp=valid_imp,
                pit_usable=pit_usable,
                provenance=provenance,
            )
            if single_mode
            else _check_uncorroborated_bounds(
                metric_name="dei_shares_outstanding",
                val=dei_val,
                valid_imp=valid_imp,
                pit_usable=pit_usable,
                provenance=provenance,
            )
        )
        if out is not None:
            dei_val, dei_end = _reject_dei_shares(
                provenance,
                dei_meta,
                reason=out[0],
                raw_value=dei_val,
                diluted_val=values.get("diluted_shares"),
                implied_shares=valid_imp,
                severity=out[1],
                extra=out[2],
            )
    return dei_val, dei_end


def adjudicate_row_shares(
    values: dict[str, Decimal | None],
    provenance: dict[str, Any],
    dei_val: Decimal | None,
    dei_end: date | None,
    dei_meta: dict[str, str] | None,
    *,
    pit_baseline_shares: Decimal | None = None,
    pre_rejected_dei_reason: str | None = None,
) -> tuple[Decimal | None, date | None]:
    """Cross-validate ``diluted_shares`` and ``dei_shares_outstanding`` within PIT bounds."""
    d_raw = values.get("diluted_shares")
    s_raw = dei_val
    valid_imp, raw_imp = _implied_shares_from_ni_eps(
        values.get("net_income"),
        values.get("eps_diluted"),
    )
    pit_usable = (
        pit_baseline_shares
        if pit_baseline_shares is not None and pit_baseline_shares >= _TINY_SHARE_THRESHOLD
        else None
    )

    if d_raw is not None and (d_raw <= 0 or d_raw > _MAX_PLAUSIBLE_SHARES):
        _reject_diluted_shares(
            values,
            provenance,
            reason="non_positive" if d_raw <= 0 else "exceeds_1e13",
            raw_value=d_raw,
            dei_val=s_raw,
            implied_shares=raw_imp,
            severity="ERROR",
        )
    if s_raw is not None and pre_rejected_dei_reason is not None:
        dei_val, dei_end = _reject_dei_shares(
            provenance,
            dei_meta,
            reason=pre_rejected_dei_reason,
            raw_value=s_raw,
            diluted_val=values.get("diluted_shares"),
            implied_shares=raw_imp,
        )
    elif s_raw is not None and (s_raw <= 0 or s_raw > _MAX_PLAUSIBLE_SHARES):
        dei_val, dei_end = _reject_dei_shares(
            provenance,
            dei_meta,
            reason="non_positive" if s_raw <= 0 else "exceeds_1e13",
            raw_value=s_raw,
            diluted_val=values.get("diluted_shares"),
            implied_shares=raw_imp,
            severity="ERROR",
        )

    d = values.get("diluted_shares")
    s = dei_val
    if d is not None and s is not None:
        dei_val, dei_end = _adjudicate_share_pair(
            values,
            provenance,
            d,
            s,
            dei_end,
            dei_meta,
            valid_imp,
            raw_imp,
            pit_usable,
        )

    both_present = values.get("diluted_shares") is not None and dei_val is not None
    return _enforce_metric_check(
        values,
        provenance,
        dei_val=dei_val,
        dei_end=dei_end,
        dei_meta=dei_meta,
        valid_imp=valid_imp,
        pit_usable=pit_usable,
        single_mode=not both_present,
    )


__all__ = ["adjudicate_row_shares", "compute_pit_share_baseline", "has_share_error_flags"]

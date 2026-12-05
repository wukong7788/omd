"""Share-count and DEI shares outstanding cross-validation guardrails for SEC bulk ZIP."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from statistics import median
from typing import Any

from ._bulk_zip_quality import append_quality_flag

_MAX_PLAUSIBLE_SHARES = Decimal(10_000_000_000_000)  # 1e13 shares
_TINY_SHARE_THRESHOLD = Decimal(10_000)  # 1e4 shares
_MILLION_SHARE_THRESHOLD = Decimal(1_000_000)  # 1e6 shares
_SHARE_CONFLICT_RATIO = Decimal(100)
_DEI_IMPLIED_CONFLICT_RATIO = Decimal(1000)
_SHARE_CORROBORATION_RATIO = Decimal(10)
_SHARE_PIT_EXTREME_RATIO = Decimal(10_000)
_MIN_ABS_EPS_FOR_IMPLIED = Decimal("0.05")
_MIN_ABS_NI_FOR_IMPLIED = Decimal(100_000)


def _ratio(a: Decimal, b: Decimal) -> Decimal:
    return a / b if a >= b else b / a


def compute_pit_share_baseline(history: Sequence[Decimal]) -> Decimal | None:
    """Return a deterministic median share-count baseline from strictly prior PIT observations."""
    valid = [v for v in history if Decimal(0) < v <= _MAX_PLAUSIBLE_SHARES]
    if not valid:
        return None
    return Decimal(str(median(valid[-8:])))


def _reject_diluted_shares(
    values: dict[str, Decimal | None],
    provenance: dict[str, Any],
    *,
    reason: str,
    raw_value: Decimal,
    dei_val: Decimal | None,
    implied_shares: Decimal | None,
) -> None:
    values["diluted_shares"] = None
    raw_meta = provenance.pop("diluted_shares", None)
    if raw_meta is not None:
        provenance["rejected_diluted_shares"] = raw_meta
    flag: dict[str, Any] = {
        "code": "DILUTED_SHARES_REJECTED",
        "severity": "WARNING",
        "metric": "diluted_shares",
        "reason": reason,
        "raw_value": str(raw_value),
    }
    if isinstance(raw_meta, dict) and raw_meta.get("tag"):
        flag["tag"] = f"{raw_meta.get('namespace', '')}:{raw_meta['tag']}".lstrip(":")
    if dei_val is not None:
        flag["dei_shares_outstanding"] = str(dei_val)
    if implied_shares is not None:
        flag["implied_shares_ni_eps"] = str(round(implied_shares, 2))
    append_quality_flag(provenance, flag)


def _reject_dei_shares(
    provenance: dict[str, Any],
    dei_meta: dict[str, str] | None,
    *,
    reason: str,
    raw_value: Decimal,
    diluted_val: Decimal | None,
    implied_shares: Decimal | None,
) -> tuple[None, None]:
    removed = provenance.pop("dei_common_shares_outstanding", None) or dei_meta
    if removed is not None:
        provenance["rejected_dei_common_shares_outstanding"] = removed
    flag: dict[str, Any] = {
        "code": "DEI_SHARES_REJECTED",
        "severity": "WARNING",
        "metric": "dei_shares_outstanding",
        "reason": reason,
        "raw_value": str(raw_value),
    }
    if diluted_val is not None:
        flag["diluted_shares"] = str(diluted_val)
    if implied_shares is not None:
        flag["implied_shares_ni_eps"] = str(round(implied_shares, 2))
    append_quality_flag(provenance, flag)
    return None, None


def _implied_shares_from_ni_eps(
    net_income: Decimal | None,
    eps_diluted: Decimal | None,
) -> tuple[Decimal | None, Decimal | None]:
    if (
        net_income is None
        or eps_diluted is None
        or abs(eps_diluted) < _MIN_ABS_EPS_FOR_IMPLIED
        or abs(net_income) < _MIN_ABS_NI_FOR_IMPLIED
    ):
        return None, None
    raw_imp = net_income / eps_diluted
    if raw_imp <= 0:
        return None, None
    valid_imp = raw_imp if raw_imp <= _MAX_PLAUSIBLE_SHARES else None
    return valid_imp, raw_imp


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
) -> tuple[Decimal | None, date | None, bool]:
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
            return s, dei_end, True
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
                s_new, end_new = _reject_dei_shares(
                    provenance,
                    dei_meta,
                    reason="contradicts_ni_eps_while_diluted_corroborated",
                    raw_value=s,
                    diluted_val=d,
                    implied_shares=valid_imp,
                )
                return s_new, end_new, False
        return s, dei_end, False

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
    return dei_out, end_out, False


def _check_single_share_metric(
    *,
    metric_name: str,
    val: Decimal,
    conflict_ratio: Decimal,
    valid_imp: Decimal | None,
    pit_usable: Decimal | None,
    provenance: dict[str, Any],
) -> str | None:
    """Validate one surviving share metric against ``NI / EPS`` and PIT baseline."""
    if valid_imp is not None and _ratio(val, valid_imp) >= conflict_ratio:
        if (
            pit_usable is not None
            and _ratio(val, pit_usable) <= _SHARE_CORROBORATION_RATIO
            and _ratio(valid_imp, pit_usable) >= conflict_ratio
        ):
            append_quality_flag(
                provenance,
                {
                    "code": "SHARES_NI_EPS_CONFLICT",
                    "severity": "WARNING",
                    "metric": metric_name,
                    "reason": f"pit_corroborated_{metric_name}_conflict_with_ni_eps",
                    metric_name: str(val),
                    "implied_shares_ni_eps": str(round(valid_imp, 2)),
                },
            )
            return None
        return "contradicts_ni_eps"
    if valid_imp is None and pit_usable is not None:
        pit_r = _ratio(val, pit_usable)
        if pit_r >= _SHARE_PIT_EXTREME_RATIO:
            return "extreme_scale_jump_vs_pit_baseline"
        if pit_r >= conflict_ratio:
            code = (
                "SHARES_PIT_JUMP_WARNING"
                if metric_name == "diluted_shares"
                else "DEI_SHARES_PIT_JUMP_WARNING"
            )
            append_quality_flag(
                provenance,
                {
                    "code": code,
                    "severity": "WARNING",
                    "metric": metric_name,
                    "reason": "large_jump_vs_pit_baseline_without_eps",
                    metric_name: str(val),
                    "pit_baseline_shares": str(pit_usable),
                },
            )
    return None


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
        )

    d = values.get("diluted_shares")
    s = dei_val
    if d is not None and s is not None:
        dei_val, dei_end, done = _adjudicate_share_pair(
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
        if done:
            return dei_val, dei_end

    d = values.get("diluted_shares")
    if d is not None and dei_val is None:
        reason = _check_single_share_metric(
            metric_name="diluted_shares",
            val=d,
            conflict_ratio=_SHARE_CONFLICT_RATIO,
            valid_imp=valid_imp,
            pit_usable=pit_usable,
            provenance=provenance,
        )
        if reason is not None:
            _reject_diluted_shares(
                values,
                provenance,
                reason=reason,
                raw_value=d,
                dei_val=None,
                implied_shares=valid_imp,
            )

    if dei_val is not None and values.get("diluted_shares") is None:
        reason = _check_single_share_metric(
            metric_name="dei_shares_outstanding",
            val=dei_val,
            conflict_ratio=_DEI_IMPLIED_CONFLICT_RATIO,
            valid_imp=valid_imp,
            pit_usable=pit_usable,
            provenance=provenance,
        )
        if reason is not None:
            dei_val, dei_end = _reject_dei_shares(
                provenance,
                dei_meta,
                reason=reason,
                raw_value=dei_val,
                diluted_val=None,
                implied_shares=valid_imp,
            )

    return dei_val, dei_end


__all__ = ["adjudicate_row_shares", "compute_pit_share_baseline"]

"""Shared constants, PIT baselines, and single-metric guardrails for SEC bulk ZIP shares."""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal
from statistics import median
from typing import Any

from ._bulk_zip_quality import append_quality_flag

_MAX_PLAUSIBLE_SHARES = Decimal(10_000_000_000_000)  # 1e13 shares
_UNCORROBORATED_HARD_CAP = Decimal(1_000_000_000_000)  # 1e12 shares
_PIT_JUMP_REJECT_MIN_SHARES = Decimal(200_000_000_000)  # 2e11 shares
_PIT_JUMP_REJECT_RATIO = Decimal(500)
_TINY_SHARE_THRESHOLD = Decimal(10_000)  # 1e4 shares
_MILLION_SHARE_THRESHOLD = Decimal(1_000_000)  # 1e6 shares
_SHARE_CONFLICT_RATIO = Decimal(100)
_DEI_IMPLIED_CONFLICT_RATIO = Decimal(1000)
_SHARE_CORROBORATION_RATIO = Decimal(10)
_SHARE_PIT_EXTREME_RATIO = Decimal(10_000)
_MIN_ABS_EPS_FOR_IMPLIED = Decimal("0.05")
_MIN_ABS_NI_FOR_IMPLIED = Decimal(100_000)
_SHARE_ERROR_FLAG_CODES = frozenset(
    {
        "DILUTED_SHARES_REJECTED",
        "DEI_SHARES_REJECTED",
        "SHARE_COUNT_ABOVE_2E11_UNVERIFIED",
        "DEI_SHARES_ABOVE_2E11_UNVERIFIED",
    }
)


def _ratio(a: Decimal, b: Decimal) -> Decimal:
    return a / b if a >= b else b / a


def compute_pit_share_baseline(history: Sequence[Decimal]) -> Decimal | None:
    """Return a deterministic median share-count baseline from strictly prior PIT observations."""
    valid = [v for v in history if Decimal(0) < v <= _MAX_PLAUSIBLE_SHARES]
    if not valid:
        return None
    return Decimal(str(median(valid[-8:])))


def has_share_error_flags(provenance: dict[str, Any]) -> bool:
    """Return True if provenance records an ERROR-severity share-count quality flag."""
    flags = provenance.get("quality_flags")
    if not isinstance(flags, list):
        return False
    return any(
        isinstance(f, dict)
        and f.get("code") in _SHARE_ERROR_FLAG_CODES
        and f.get("severity") == "ERROR"
        for f in flags
    )


def _reject_diluted_shares(
    values: dict[str, Decimal | None],
    provenance: dict[str, Any],
    *,
    reason: str,
    raw_value: Decimal,
    dei_val: Decimal | None,
    implied_shares: Decimal | None,
    severity: str = "WARNING",
    extra: dict[str, Any] | None = None,
) -> None:
    values["diluted_shares"] = None
    raw_meta = provenance.pop("diluted_shares", None)
    if raw_meta is not None:
        provenance["rejected_diluted_shares"] = raw_meta
    flag: dict[str, Any] = {
        "code": "DILUTED_SHARES_REJECTED",
        "severity": severity,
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
    if extra:
        flag.update(extra)
    append_quality_flag(provenance, flag)


def _reject_dei_shares(
    provenance: dict[str, Any],
    dei_meta: dict[str, str] | None,
    *,
    reason: str,
    raw_value: Decimal,
    diluted_val: Decimal | None,
    implied_shares: Decimal | None,
    severity: str = "WARNING",
    extra: dict[str, Any] | None = None,
) -> tuple[None, None]:
    removed = provenance.pop("dei_common_shares_outstanding", None) or dei_meta
    if removed is not None:
        provenance["rejected_dei_common_shares_outstanding"] = removed
    flag: dict[str, Any] = {
        "code": "DEI_SHARES_REJECTED",
        "severity": severity,
        "metric": "dei_shares_outstanding",
        "reason": reason,
        "raw_value": str(raw_value),
    }
    if diluted_val is not None:
        flag["diluted_shares"] = str(diluted_val)
    if implied_shares is not None:
        flag["implied_shares_ni_eps"] = str(round(implied_shares, 2))
    if extra:
        flag.update(extra)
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


def _check_uncorroborated_bounds(
    *,
    metric_name: str,
    val: Decimal,
    valid_imp: Decimal | None,
    pit_usable: Decimal | None,
    provenance: dict[str, Any],
) -> tuple[str, str, dict[str, Any]] | None:
    """Enforce >2e11 / >1e12 and >=500x PIT jump checks when not corroborated by NI/EPS."""
    eps_corroborated = (
        valid_imp is not None and _ratio(val, valid_imp) <= _SHARE_CORROBORATION_RATIO
    )
    if eps_corroborated:
        return None
    if valid_imp is None and pit_usable is not None and val > _PIT_JUMP_REJECT_MIN_SHARES:
        pit_r = _ratio(val, pit_usable)
        if pit_r >= _PIT_JUMP_REJECT_RATIO:
            return (
                "implausible_pit_scale_jump",
                "ERROR",
                {
                    "pit_baseline_shares": str(pit_usable),
                    "pit_ratio": str(round(pit_r, 2)),
                },
            )
    if val > _UNCORROBORATED_HARD_CAP:
        return ("uncorroborated_exceeds_1e12", "ERROR", {})
    if val > _PIT_JUMP_REJECT_MIN_SHARES:
        code = (
            "SHARE_COUNT_ABOVE_2E11_UNVERIFIED"
            if metric_name == "diluted_shares"
            else "DEI_SHARES_ABOVE_2E11_UNVERIFIED"
        )
        append_quality_flag(
            provenance,
            {
                "code": code,
                "severity": "ERROR",
                "metric": metric_name,
                "reason": "above_2e11_without_eps_or_dei_corroboration",
                metric_name: str(val),
            },
        )
    return None


def _check_single_share_metric(
    *,
    metric_name: str,
    val: Decimal,
    conflict_ratio: Decimal,
    valid_imp: Decimal | None,
    pit_usable: Decimal | None,
    provenance: dict[str, Any],
) -> tuple[str, str, dict[str, Any]] | None:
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
        return ("contradicts_ni_eps", "WARNING", {})
    if valid_imp is None and pit_usable is not None:
        pit_r = _ratio(val, pit_usable)
        if pit_r >= _SHARE_PIT_EXTREME_RATIO:
            return (
                "extreme_scale_jump_vs_pit_baseline",
                "ERROR",
                {"pit_baseline_shares": str(pit_usable)},
            )
        if pit_r >= _PIT_JUMP_REJECT_RATIO and val > _PIT_JUMP_REJECT_MIN_SHARES:
            return (
                "implausible_pit_scale_jump",
                "ERROR",
                {
                    "pit_baseline_shares": str(pit_usable),
                    "pit_ratio": str(round(pit_r, 2)),
                },
            )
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
    return _check_uncorroborated_bounds(
        metric_name=metric_name,
        val=val,
        valid_imp=valid_imp,
        pit_usable=pit_usable,
        provenance=provenance,
    )

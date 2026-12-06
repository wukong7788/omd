"""Internal vectorized Polars detectors for fundamental data quality control."""

from __future__ import annotations

from typing import Any

from ._eod_qc_prep import QualitySeverity, make_finding, opt_float, require_polars
from ._fundamental_qc_prep import FundamentalQualityCategory


def _finite_expr(col_name: str, pl_mod: Any) -> Any:
    c = pl_mod.col(col_name)
    return (c.is_not_null() & c.is_finite()).fill_null(False)


def detect_gross_profit_identity_violations_work(
    work: Any,
    rel_tol: float,
    scale_ratio_threshold: float,
    finding_cls: Any,
) -> list[Any]:
    if work.is_empty():
        return []
    has_rev = "_m_revenue" in work.columns
    has_gp = "_m_gross_profit" in work.columns
    if not (has_rev and has_gp):
        return []
    has_cor = "_m_cost_of_revenue" in work.columns
    pl_mod = require_polars()

    rev = pl_mod.col("_m_revenue")
    gp = pl_mod.col("_m_gross_profit")
    rev_ok = _finite_expr("_m_revenue", pl_mod)
    gp_ok = _finite_expr("_m_gross_profit", pl_mod)

    findings: list[Any] = []
    if has_cor:
        cor = pl_mod.col("_m_cost_of_revenue")
        cor_ok = _finite_expr("_m_cost_of_revenue", pl_mod)
        expected = cor + gp
        both_ok = rev_ok & gp_ok & cor_ok & (expected > 0.0)
        rel_err = (rev - expected).abs() / expected
        bad_full = (both_ok & ((rev <= 0.0) | (rel_err > rel_tol))).fill_null(False)
        bad_no_cor = (
            rev_ok & gp_ok & (~cor_ok) & (gp > 0.0) & ((rev <= 0.0) | (rev < gp * 0.5))
        ).fill_null(False)
        bad_rows = work.filter(bad_full | bad_no_cor)
        select_cols = [
            "_entity",
            "_date_str",
            "_m_revenue",
            "_m_cost_of_revenue",
            "_m_gross_profit",
        ]
    else:
        bad_no_cor = (rev_ok & gp_ok & (gp > 0.0) & ((rev <= 0.0) | (rev < gp * 0.5))).fill_null(
            False
        )
        bad_rows = work.filter(bad_no_cor)
        select_cols = ["_entity", "_date_str", "_m_revenue", "_m_gross_profit"]

    if bad_rows.is_empty():
        return []

    for row in bad_rows.select(select_cols).iter_rows():
        entity, d_str = str(row[0]), str(row[1])
        rev_v = opt_float(row[2])
        if has_cor:
            cor_v = opt_float(row[3])
            gp_v = opt_float(row[4])
        else:
            cor_v = None
            gp_v = opt_float(row[3])
        if rev_v is None or gp_v is None:
            continue

        if cor_v is not None:
            expected_v = cor_v + gp_v
            if expected_v <= 0.0:
                continue
            if rev_v <= 0.0:
                severity = QualitySeverity.ERROR
                reason = "non_positive_revenue_vs_cor_plus_gp"
                ratio_v = None
            else:
                ratio_v = rev_v / expected_v
                if ratio_v >= scale_ratio_threshold or ratio_v <= 1.0 / scale_ratio_threshold:
                    severity = QualitySeverity.ERROR
                    reason = "scale_mismatch_vs_cor_plus_gp"
                elif gp_v > 0.0 and rev_v < gp_v * 0.5:
                    severity = QualitySeverity.ERROR
                    reason = "revenue_below_gross_profit"
                else:
                    severity = QualitySeverity.WARNING
                    reason = "accounting_identity_mismatch"
            findings.append(
                make_finding(
                    finding_cls,
                    entity,
                    d_str,
                    FundamentalQualityCategory.GROSS_PROFIT_IDENTITY,
                    severity,
                    f"Revenue ({rev_v:g}) conflicts with cost_of_revenue + gross_profit ({expected_v:g})",
                    {
                        "reason": reason,
                        "revenue": rev_v,
                        "cost_of_revenue": cor_v,
                        "gross_profit": gp_v,
                        "expected_revenue": expected_v,
                        "ratio": ratio_v,
                    },
                )
            )
        else:
            findings.append(
                make_finding(
                    finding_cls,
                    entity,
                    d_str,
                    FundamentalQualityCategory.GROSS_PROFIT_IDENTITY,
                    QualitySeverity.ERROR,
                    f"Revenue ({rev_v:g}) is severely below reported gross_profit ({gp_v:g})",
                    {
                        "reason": "revenue_below_gross_profit",
                        "revenue": rev_v,
                        "gross_profit": gp_v,
                    },
                )
            )
    return findings


def _pair_ratio(a: float, b: float) -> float:
    return a / b if a >= b else b / a


def _share_count_finding(
    finding_cls: Any,
    *,
    entity: str,
    d_str: str,
    metric: str,
    raw_val: Any,
    num_val: float | None,
    plausible: bool,
    tiered_threshold: float,
    imp_val: float | None,
) -> Any | None:
    if raw_val is None:
        return None
    if not plausible:
        reason = (
            "non_positive_or_non_finite"
            if num_val is None or num_val <= 0.0
            else "exceeds_max_plausible_shares"
        )
        return make_finding(
            finding_cls,
            entity,
            d_str,
            FundamentalQualityCategory.IMPLAUSIBLE_SHARE_COUNT,
            QualitySeverity.ERROR,
            f"Implausible {metric} value: {raw_val!r}",
            {"metric": metric, "value": num_val, "reason": reason},
        )
    if num_val is not None and num_val > tiered_threshold:
        corroborated = imp_val is not None and _pair_ratio(num_val, imp_val) <= 10.0
        severity = QualitySeverity.WARNING if corroborated else QualitySeverity.ERROR
        reason = (
            "exceeds_tiered_threshold_corroborated"
            if corroborated
            else "exceeds_tiered_threshold_uncorroborated"
        )
        metrics: dict[str, Any] = {
            "metric": metric,
            "value": num_val,
            "threshold": tiered_threshold,
            "reason": reason,
        }
        if imp_val is not None:
            metrics["implied_shares_ni_eps"] = imp_val
        return make_finding(
            finding_cls,
            entity,
            d_str,
            FundamentalQualityCategory.IMPLAUSIBLE_SHARE_COUNT,
            severity,
            f"Large unverified {metric} value ({num_val:g} > {tiered_threshold:g})",
            metrics,
        )
    return None


def detect_shares_eps_mismatch_work(
    work: Any,
    ratio_threshold: float,
    dei_implied_ratio_threshold: float,
    max_plausible_shares: float,
    uncorroborated_shares_threshold: float,
    min_abs_eps: float,
    min_abs_net_income: float,
    finding_cls: Any,
) -> list[Any]:
    if work.is_empty():
        return []
    cols = set(work.columns)
    has_d = "_m_diluted_shares" in cols
    has_s = "_m_dei_shares_outstanding" in cols
    has_ni = "_m_net_income" in cols
    has_eps = "_m_eps_diluted" in cols
    if not (has_d or has_s):
        return []

    pl_mod = require_polars()
    checks: list[Any] = []
    if has_d:
        d = pl_mod.col("_m_diluted_shares")
        checks.append(
            d.is_not_null()
            & ((~d.is_finite()) | (d <= 0.0) | (d > uncorroborated_shares_threshold))
        )
        if has_ni and has_eps:
            ni = pl_mod.col("_m_net_income")
            eps = pl_mod.col("_m_eps_diluted")
            imp_ok = (
                _finite_expr("_m_net_income", pl_mod)
                & _finite_expr("_m_eps_diluted", pl_mod)
                & (eps.abs() >= min_abs_eps)
                & (ni.abs() >= min_abs_net_income)
                & ((ni / eps) > 0.0)
            )
            imp = ni / eps
            checks.append(
                imp_ok
                & _finite_expr("_m_diluted_shares", pl_mod)
                & (d > 0.0)
                & (((d / imp) >= ratio_threshold) | ((imp / d) >= ratio_threshold))
            )
    if has_s:
        s = pl_mod.col("_m_dei_shares_outstanding")
        checks.append(
            s.is_not_null()
            & ((~s.is_finite()) | (s <= 0.0) | (s > uncorroborated_shares_threshold))
        )
        if has_ni and has_eps:
            ni = pl_mod.col("_m_net_income")
            eps = pl_mod.col("_m_eps_diluted")
            imp = ni / eps
            imp_ok = (
                _finite_expr("_m_net_income", pl_mod)
                & _finite_expr("_m_eps_diluted", pl_mod)
                & (eps.abs() >= min_abs_eps)
                & (ni.abs() >= min_abs_net_income)
                & (imp > 0.0)
            )
            checks.append(
                imp_ok
                & _finite_expr("_m_dei_shares_outstanding", pl_mod)
                & (s > 0.0)
                & (
                    ((s / imp) >= dei_implied_ratio_threshold)
                    | ((imp / s) >= dei_implied_ratio_threshold)
                )
            )
    if has_d and has_s:
        d = pl_mod.col("_m_diluted_shares")
        s = pl_mod.col("_m_dei_shares_outstanding")
        checks.append(
            _finite_expr("_m_diluted_shares", pl_mod)
            & _finite_expr("_m_dei_shares_outstanding", pl_mod)
            & (d > 0.0)
            & (s > 0.0)
            & (((d / s) >= ratio_threshold) | ((s / d) >= ratio_threshold))
        )

    suspect = work.filter(pl_mod.any_horizontal([c.fill_null(False) for c in checks]))
    if suspect.is_empty():
        return []

    metric_cols = [
        c
        for c in (
            "_m_diluted_shares",
            "_m_dei_shares_outstanding",
            "_m_net_income",
            "_m_eps_diluted",
        )
        if c in cols
    ]
    findings: list[Any] = []
    for row in suspect.select(["_entity", "_date_str", *metric_cols]).iter_rows():
        entity, d_str = str(row[0]), str(row[1])
        vals = dict(zip(metric_cols, row[2:], strict=True))
        raw_d = vals.get("_m_diluted_shares")
        raw_s = vals.get("_m_dei_shares_outstanding")
        d_val = opt_float(raw_d)
        s_val = opt_float(raw_s)
        ni_val = opt_float(vals.get("_m_net_income"))
        eps_val = opt_float(vals.get("_m_eps_diluted"))

        d_plausible = d_val is not None and 0.0 < d_val <= max_plausible_shares
        s_plausible = s_val is not None and 0.0 < s_val <= max_plausible_shares

        imp_val: float | None = None
        if (
            ni_val is not None
            and eps_val is not None
            and eps_val != 0.0
            and abs(eps_val) >= min_abs_eps
            and abs(ni_val) >= min_abs_net_income
        ):
            cand_imp = ni_val / eps_val
            if cand_imp > 0.0:
                imp_val = cand_imp

        for metric, raw_v, num_v, plausible in (
            ("diluted_shares", raw_d, d_val, d_plausible),
            ("dei_shares_outstanding", raw_s, s_val, s_plausible),
        ):
            f_item = _share_count_finding(
                finding_cls,
                entity=entity,
                d_str=d_str,
                metric=metric,
                raw_val=raw_v,
                num_val=num_v,
                plausible=plausible,
                tiered_threshold=uncorroborated_shares_threshold,
                imp_val=imp_val,
            )
            if f_item is not None:
                findings.append(f_item)

        if d_plausible and s_plausible and d_val is not None and s_val is not None:
            ds_ratio = _pair_ratio(d_val, s_val)
            if ds_ratio >= ratio_threshold:
                sev = QualitySeverity.WARNING
                if imp_val is not None and imp_val <= max_plausible_shares:
                    d_bad = _pair_ratio(d_val, imp_val) >= ratio_threshold
                    s_bad = _pair_ratio(s_val, imp_val) >= ratio_threshold
                    if d_bad != s_bad:
                        sev = QualitySeverity.ERROR
                findings.append(
                    make_finding(
                        finding_cls,
                        entity,
                        d_str,
                        FundamentalQualityCategory.SHARES_DEI_DIVERGENCE,
                        sev,
                        f"diluted_shares ({d_val:g}) diverges {ds_ratio:.1f}x from dei_shares_outstanding ({s_val:g})",
                        {
                            "diluted_shares": d_val,
                            "dei_shares_outstanding": s_val,
                            "ratio": ds_ratio,
                            "implied_shares_ni_eps": imp_val,
                        },
                    )
                )

        if imp_val is not None:
            if d_plausible and d_val is not None:
                d_imp_ratio = _pair_ratio(d_val, imp_val)
                if d_imp_ratio >= ratio_threshold:
                    corroborated_by_dei = (
                        s_plausible and s_val is not None and _pair_ratio(d_val, s_val) <= 10.0
                    )
                    findings.append(
                        make_finding(
                            finding_cls,
                            entity,
                            d_str,
                            FundamentalQualityCategory.SHARES_EPS_NET_INCOME_MISMATCH,
                            QualitySeverity.WARNING
                            if corroborated_by_dei
                            else QualitySeverity.ERROR,
                            f"diluted_shares ({d_val:g}) diverges {d_imp_ratio:.1f}x from net_income/eps_diluted ({imp_val:g})",
                            {
                                "metric": "diluted_shares",
                                "diluted_shares": d_val,
                                "implied_shares_ni_eps": imp_val,
                                "ratio": d_imp_ratio,
                                "corroborated_by_dei": corroborated_by_dei,
                            },
                        )
                    )
            if (
                s_plausible
                and s_val is not None
                and (not d_plausible or d_val is None or _pair_ratio(d_val, s_val) > 10.0)
            ):
                s_imp_ratio = _pair_ratio(s_val, imp_val)
                if s_imp_ratio >= dei_implied_ratio_threshold:
                    corroborated_by_diluted = (
                        d_plausible and d_val is not None and _pair_ratio(d_val, s_val) <= 10.0
                    )
                    findings.append(
                        make_finding(
                            finding_cls,
                            entity,
                            d_str,
                            FundamentalQualityCategory.SHARES_EPS_NET_INCOME_MISMATCH,
                            QualitySeverity.WARNING
                            if corroborated_by_diluted
                            else QualitySeverity.ERROR,
                            f"dei_shares_outstanding ({s_val:g}) diverges {s_imp_ratio:.1f}x from net_income/eps_diluted ({imp_val:g})",
                            {
                                "metric": "dei_shares_outstanding",
                                "dei_shares_outstanding": s_val,
                                "implied_shares_ni_eps": imp_val,
                                "ratio": s_imp_ratio,
                                "corroborated_by_diluted": corroborated_by_diluted,
                            },
                        )
                    )
    return findings

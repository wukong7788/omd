"""Quarter YTD subtraction, Q4 derivation, and gross-profit derivation helpers."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from ._bulk_zip_io import SecBulkSubmissionMeta
from ._bulk_zip_models import (
    SecBulkFundamentalRow,
    SecPrimaryCurrencySelection,
    _currency_from_unit,
    select_dei_shares,
    select_metric_fact,
    summarize_currency,
    summarize_taxonomy,
)
from ._companyfacts_models import (
    SecCompanyFactsFact,
    SecCompanyFactsFiling,
    _is_annual_form,
    _is_quarterly_form,
)
from ._metric_arithmetic import exact_sum

_ADDITIVE_FLOW_METRICS = (
    "revenue",
    "gross_profit",
    "cost_of_revenue",
    "operating_income",
    "net_income",
    "ocf",
    "capex",
    "rnd",
    "sbc",
    "amortization_of_intangibles",
)
_DURATION_FUNDAMENTAL_METRICS = (*_ADDITIVE_FLOW_METRICS, "diluted_shares", "eps_diluted")
_INSTANT_BS_METRICS = ("total_assets", "total_debt", "cash_and_equivalents")


def duration_days(fact: SecCompanyFactsFact) -> int | None:
    return None if fact.start is None else (fact.end - fact.start).days + 1


def duration_window(
    facts: list[SecCompanyFactsFact],
    fps: set[str],
    min_days: int,
    max_days: int,
) -> list[SecCompanyFactsFact]:
    return [
        f
        for f in facts
        if f.fp in fps and (days := duration_days(f)) is not None and min_days <= days <= max_days
    ]


def year_in_range(year: int, start_year: int | None, end_year: int | None) -> bool:
    if start_year is not None and year < start_year:
        return False
    return not (end_year is not None and year > end_year)


def fact_provenance(fact: SecCompanyFactsFact) -> dict[str, str]:
    return {
        "namespace": fact.namespace,
        "tag": fact.tag,
        "unit": fact.unit,
        "value": str(fact.value),
    }


def resolve_quarterly_fy_fp(
    facts: list[SecCompanyFactsFact],
    accn_period: tuple[int, int] | None,
) -> tuple[int, str] | None:
    if accn_period is not None:
        fy, fq = accn_period
        return (fy, f"Q{fq}") if fq in {1, 2, 3} else None
    q_facts = duration_window(facts, {"Q1", "Q2", "Q3"}, 60, 120)
    sample = q_facts or facts
    if not sample:
        return None
    fps = {f.fp for f in sample if f.fp is not None}
    fys = {f.fy for f in sample if f.fy is not None}
    if len(fps) != 1 or len(fys) != 1:
        return None
    fp = next(iter(fps))
    if fp not in {"Q1", "Q2", "Q3"}:
        return None
    return next(iter(fys)), fp


def maybe_derive_gross_profit(
    values: dict[str, Decimal | None],
    provenance: dict[str, dict[str, Any]],
) -> bool:
    """Derive ``gross_profit = revenue - cost_of_revenue`` when missing and same-currency."""
    if values.get("gross_profit") is not None:
        return False
    rev = values.get("revenue")
    cor = values.get("cost_of_revenue")
    if rev is None or cor is None:
        return False
    rev_meta = provenance.get("revenue")
    cor_meta = provenance.get("cost_of_revenue")
    if not isinstance(rev_meta, dict) or not isinstance(cor_meta, dict):
        return False
    rev_unit = rev_meta.get("unit")
    cor_unit = cor_meta.get("unit")
    rev_ccy = _currency_from_unit(rev_unit) if isinstance(rev_unit, str) else None
    cor_ccy = _currency_from_unit(cor_unit) if isinstance(cor_unit, str) else None
    if rev_ccy is None or rev_ccy != cor_ccy:
        return False

    gp = exact_sum((rev, cor.copy_negate()))
    values["gross_profit"] = gp
    rev_ns = str(rev_meta.get("namespace", ""))
    cor_ns = str(cor_meta.get("namespace", ""))
    rev_tag = str(rev_meta.get("tag", ""))
    cor_tag = str(cor_meta.get("tag", ""))
    provenance["gross_profit"] = {
        "namespace": rev_ns if rev_ns and rev_ns == cor_ns else "derived",
        "tag": f"{rev_tag}-{cor_tag}",
        "unit": str(rev_unit),
        "value": str(gp),
        "derived_from": "revenue_minus_cost_of_revenue",
        "revenue_tag": f"{rev_ns}:{rev_tag}" if rev_ns else rev_tag,
        "cost_of_revenue_tag": f"{cor_ns}:{cor_tag}" if cor_ns else cor_tag,
    }
    return True


def _ytd_subtraction_match(
    metric: str,
    curr_facts: list[SecCompanyFactsFact],
    prev_facts: list[SecCompanyFactsFact],
    target_ccy: str,
) -> tuple[SecCompanyFactsFact, SecCompanyFactsFact, Decimal] | None:
    curr_sel = select_metric_fact(metric, curr_facts, currency=target_ccy)
    prev_sel = select_metric_fact(metric, prev_facts, currency=target_ccy)
    if (
        curr_sel is None
        or prev_sel is None
        or curr_sel.start is None
        or prev_sel.start is None
        or curr_sel.namespace != prev_sel.namespace
        or curr_sel.tag != prev_sel.tag
        or curr_sel.unit != prev_sel.unit
        or _currency_from_unit(curr_sel.unit) != target_ccy
        or curr_sel.start != prev_sel.start
        or curr_sel.end <= prev_sel.end
        or not 60 <= (curr_sel.end - prev_sel.end).days <= 120
    ):
        return None
    diff = exact_sum((curr_sel.value, prev_sel.value.copy_negate()))
    return curr_sel, prev_sel, diff


def enrich_quarterly_ytd_rows(
    *,
    cik: str,
    submissions: SecBulkSubmissionMeta,
    resolved: dict[str, tuple[int, int]],
    by_accn_non_dei: dict[str, list[SecCompanyFactsFact]],
    primary_currencies: Mapping[str, SecPrimaryCurrencySelection],
    existing_rows: list[SecBulkFundamentalRow],
    start_year: int | None,
    end_year: int | None,
) -> list[SecBulkFundamentalRow]:
    """Derive missing Q2/Q3 additive flow fields from non-amendment YTD minus prior cohort."""
    q1_3m: dict[int, list[tuple[SecCompanyFactsFiling, list[SecCompanyFactsFact]]]] = {}
    q2_6m: dict[int, list[tuple[SecCompanyFactsFiling, list[SecCompanyFactsFact]]]] = {}
    q3_9m: dict[int, list[tuple[SecCompanyFactsFiling, list[SecCompanyFactsFact]]]] = {}

    for accn, facts in by_accn_non_dei.items():
        filing = submissions.filings[accn]
        if filing.form.endswith("/A") or not _is_quarterly_form(filing.form):
            continue
        fy_fp = resolve_quarterly_fy_fp(facts, resolved.get(accn))
        if fy_fp is None:
            continue
        fy, fp = fy_fp
        if fp == "Q1":
            w = duration_window(facts, {"Q1"}, 60, 120)
            if w:
                q1_3m.setdefault(fy, []).append((filing, w))
        elif fp == "Q2":
            w = duration_window(facts, {"Q2"}, 150, 210)
            if w:
                q2_6m.setdefault(fy, []).append((filing, w))
        elif fp == "Q3":
            w = duration_window(facts, {"Q3"}, 240, 310)
            if w:
                q3_9m.setdefault(fy, []).append((filing, w))

    result_rows = list(existing_rows)
    row_index = {(r.accession_number, r.period_kind): idx for idx, r in enumerate(result_rows)}

    for curr_fp, prev_fp, curr_map, prev_map in (
        ("Q2", "Q1", q2_6m, q1_3m),
        ("Q3", "Q2", q3_9m, q2_6m),
    ):
        for year in sorted(curr_map):
            if not year_in_range(year, start_year, end_year):
                continue
            curr_entries = curr_map[year]
            prev_entries = prev_map.get(year, [])
            if len(curr_entries) != 1 or len(prev_entries) != 1:
                continue
            curr_filing, curr_facts = curr_entries[0]
            prev_filing, prev_facts = prev_entries[0]
            if curr_filing.accepted_at < prev_filing.accepted_at:
                continue
            curr_ccy = primary_currencies.get(curr_filing.accession_number)
            prev_ccy = primary_currencies.get(prev_filing.accession_number)
            if not (
                curr_ccy
                and prev_ccy
                and curr_ccy.selected
                and curr_ccy.selected == prev_ccy.selected
            ):
                continue
            target_ccy = curr_ccy.selected

            existing_idx = row_index.get((curr_filing.accession_number, "Q"))
            if existing_idx is not None:
                existing_row = result_rows[existing_idx]
                if (
                    existing_row.reporting_currency is not None
                    and existing_row.reporting_currency != target_ccy
                ):
                    continue
                provenance: dict[str, dict[str, Any]] = json.loads(existing_row.source_tags_json)
                values: dict[str, Decimal | None] = {
                    m: getattr(existing_row, m) for m in _ADDITIVE_FLOW_METRICS
                }
            else:
                existing_row = None
                provenance = {}
                values = {m: None for m in _ADDITIVE_FLOW_METRICS}

            derived_starts: set[date] = set()
            used_facts: list[SecCompanyFactsFact] = []
            for metric in _ADDITIVE_FLOW_METRICS:
                if values[metric] is not None:
                    continue
                matched = _ytd_subtraction_match(metric, curr_facts, prev_facts, target_ccy)
                if matched is None:
                    continue
                curr_sel, prev_sel, diff = matched
                values[metric] = diff
                used_facts.append(curr_sel)
                derived_starts.add(prev_sel.end + timedelta(days=1))
                provenance[metric] = {
                    "namespace": curr_sel.namespace,
                    "tag": f"{curr_sel.tag}-{prev_sel.tag}",
                    "unit": curr_sel.unit,
                    "value": str(diff),
                    "derived_from": "ytd_subtraction",
                    "curr_accn": curr_filing.accession_number,
                    "prev_accn": prev_filing.accession_number,
                    "curr_fp": curr_fp,
                    "prev_fp": prev_fp,
                }

            gp_derived = maybe_derive_gross_profit(values, provenance)
            if not used_facts and not gp_derived:
                continue

            if "currency_selection" not in provenance and (
                curr_ccy.alternate_currencies or prev_ccy.alternate_currencies
            ):
                alts = sorted(
                    set(curr_ccy.alternate_currencies) | set(prev_ccy.alternate_currencies)
                )
                provenance["currency_selection"] = {
                    "selected": target_ccy,
                    "alternate_currencies": alts,
                    "basis": curr_ccy.basis if curr_ccy.alternate_currencies else prev_ccy.basis,
                }
            tags_json = json.dumps(provenance, sort_keys=True, separators=(",", ":"))
            if existing_idx is not None and existing_row is not None:
                new_start = (
                    min(derived_starts)
                    if existing_row.period_start is None and len(derived_starts) == 1
                    else existing_row.period_start
                )
                new_ccy = existing_row.reporting_currency or target_ccy
                new_tax = (
                    summarize_taxonomy(used_facts)
                    if existing_row.taxonomy == "unknown" and used_facts
                    else existing_row.taxonomy
                )
                result_rows[existing_idx] = replace(
                    existing_row,
                    period_start=new_start,
                    taxonomy=new_tax,
                    reporting_currency=new_ccy,
                    source_tags_json=tags_json,
                    revenue=values["revenue"],
                    gross_profit=values["gross_profit"],
                    cost_of_revenue=values["cost_of_revenue"],
                    operating_income=values["operating_income"],
                    net_income=values["net_income"],
                    ocf=values["ocf"],
                    capex=values["capex"],
                    rnd=values["rnd"],
                    sbc=values["sbc"],
                    amortization_of_intangibles=values["amortization_of_intangibles"],
                )
            else:
                new_row = SecBulkFundamentalRow(
                    cik=cik,
                    entity_name=submissions.entity_name,
                    symbols=submissions.symbols,
                    accession_number=curr_filing.accession_number,
                    form=curr_filing.form,
                    is_amendment=False,
                    filing_date=curr_filing.filing_date or curr_filing.accepted_at.date(),
                    report_date=curr_filing.report_date,
                    accepted_at=curr_filing.accepted_at,
                    fiscal_year=year,
                    fiscal_period=curr_fp,
                    period_kind="Q",
                    period_start=min(derived_starts) if len(derived_starts) == 1 else None,
                    period_end=curr_filing.report_date,
                    taxonomy=summarize_taxonomy(used_facts),
                    reporting_currency=target_ccy,
                    source_tags_json=tags_json,
                    revenue=values["revenue"],
                    gross_profit=values["gross_profit"],
                    cost_of_revenue=values["cost_of_revenue"],
                    operating_income=values["operating_income"],
                    net_income=values["net_income"],
                    ocf=values["ocf"],
                    capex=values["capex"],
                    rnd=values["rnd"],
                    sbc=values["sbc"],
                    amortization_of_intangibles=values["amortization_of_intangibles"],
                )
                row_index[(curr_filing.accession_number, "Q")] = len(result_rows)
                result_rows.append(new_row)
    return result_rows


def derive_q4_rows(
    *,
    cik: str,
    submissions: SecBulkSubmissionMeta,
    resolved: dict[str, tuple[int, int]],
    by_accn_non_dei: dict[str, list[SecCompanyFactsFact]],
    by_accn_dei: dict[str, list[SecCompanyFactsFact]],
    primary_currencies: Mapping[str, SecPrimaryCurrencySelection],
    start_year: int | None,
    end_year: int | None,
) -> list[SecBulkFundamentalRow]:
    """Derive exact Q4 additive flow rows from non-amendment FY minus Q3 YTD cohorts."""
    fy_by_year: dict[int, list[tuple[SecCompanyFactsFiling, list[SecCompanyFactsFact]]]] = {}
    q3_by_year: dict[int, list[tuple[SecCompanyFactsFiling, list[SecCompanyFactsFact]]]] = {}
    for accn, facts in by_accn_non_dei.items():
        filing = submissions.filings[accn]
        if filing.form.endswith("/A"):
            continue
        period = resolved.get(accn)
        if _is_annual_form(filing.form):
            fy_facts = duration_window(facts, {"FY"}, 300, 430)
            if not fy_facts:
                continue
            year = period[0] if period is not None else fy_facts[0].fy
            if year is not None:
                fy_by_year.setdefault(year, []).append((filing, fy_facts))
        elif _is_quarterly_form(filing.form):
            ytd_facts = duration_window(facts, {"Q3"}, 240, 310)
            if not ytd_facts:
                continue
            year = period[0] if period is not None else ytd_facts[0].fy
            if year is not None:
                q3_by_year.setdefault(year, []).append((filing, ytd_facts))

    derived_rows: list[SecBulkFundamentalRow] = []
    for year in sorted(fy_by_year):
        if not year_in_range(year, start_year, end_year):
            continue
        fy_entries = fy_by_year[year]
        q3_entries = q3_by_year.get(year, [])
        if len(fy_entries) != 1 or len(q3_entries) != 1:
            continue
        fy_filing, fy_facts = fy_entries[0]
        q3_filing, q3_facts = q3_entries[0]
        if fy_filing.accepted_at < q3_filing.accepted_at:
            continue
        fy_ccy = primary_currencies.get(fy_filing.accession_number)
        q3_ccy = primary_currencies.get(q3_filing.accession_number)
        if not (fy_ccy and q3_ccy and fy_ccy.selected and fy_ccy.selected == q3_ccy.selected):
            continue
        target_ccy = fy_ccy.selected
        values: dict[str, Decimal | None] = {}
        provenance: dict[str, dict[str, Any]] = {}
        starts: set[date] = set()
        used_facts: list[SecCompanyFactsFact] = []
        for metric in _ADDITIVE_FLOW_METRICS:
            matched = _ytd_subtraction_match(metric, fy_facts, q3_facts, target_ccy)
            if matched is None:
                values[metric] = None
                continue
            fy_sel, q3_sel, diff = matched
            values[metric] = diff
            used_facts.append(fy_sel)
            starts.add(q3_sel.end + timedelta(days=1))
            provenance[metric] = {
                "namespace": fy_sel.namespace,
                "tag": f"{fy_sel.tag}-{q3_sel.tag}",
                "unit": fy_sel.unit,
                "value": str(diff),
                "derived_from": "ytd_subtraction",
                "fy_accn": fy_filing.accession_number,
                "q3_accn": q3_filing.accession_number,
            }
        maybe_derive_gross_profit(values, provenance)
        if not any(v is not None for v in values.values()):
            continue
        instant_facts = [f for f in by_accn_non_dei[fy_filing.accession_number] if f.start is None]
        bs_values: dict[str, Decimal | None] = {}
        for metric in _INSTANT_BS_METRICS:
            chosen = select_metric_fact(metric, instant_facts, currency=target_ccy)
            bs_values[metric] = chosen.value if chosen is not None else None
            if chosen is not None:
                provenance[metric] = fact_provenance(chosen)
        dei_val, dei_end, dei_meta = select_dei_shares(
            by_accn_dei.get(fy_filing.accession_number, [])
        )
        if dei_meta is not None:
            provenance["dei_common_shares_outstanding"] = dei_meta
        if fy_ccy.alternate_currencies or q3_ccy.alternate_currencies:
            alts = sorted(set(fy_ccy.alternate_currencies) | set(q3_ccy.alternate_currencies))
            provenance["currency_selection"] = {
                "selected": target_ccy,
                "alternate_currencies": alts,
                "basis": fy_ccy.basis if fy_ccy.alternate_currencies else q3_ccy.basis,
            }
        derived_rows.append(
            SecBulkFundamentalRow(
                cik=cik,
                entity_name=submissions.entity_name,
                symbols=submissions.symbols,
                accession_number=fy_filing.accession_number,
                form=fy_filing.form,
                is_amendment=False,
                filing_date=fy_filing.filing_date or fy_filing.accepted_at.date(),
                report_date=fy_filing.report_date,
                accepted_at=max(fy_filing.accepted_at, q3_filing.accepted_at),
                fiscal_year=year,
                fiscal_period="Q4",
                period_kind="Q4_DERIVED",
                period_start=min(starts) if len(starts) == 1 else None,
                period_end=fy_filing.report_date,
                taxonomy=summarize_taxonomy(used_facts),
                reporting_currency=summarize_currency(used_facts),
                dei_shares_outstanding=dei_val,
                dei_shares_outstanding_end=dei_end,
                source_tags_json=json.dumps(provenance, sort_keys=True, separators=(",", ":")),
                revenue=values["revenue"],
                gross_profit=values["gross_profit"],
                cost_of_revenue=values["cost_of_revenue"],
                operating_income=values["operating_income"],
                net_income=values["net_income"],
                ocf=values["ocf"],
                capex=values["capex"],
                rnd=values["rnd"],
                sbc=values["sbc"],
                amortization_of_intangibles=values["amortization_of_intangibles"],
                total_assets=bs_values["total_assets"],
                total_debt=bs_values["total_debt"],
                cash_and_equivalents=bs_values["cash_and_equivalents"],
            )
        )
    return derived_rows


__all__ = [
    "_ADDITIVE_FLOW_METRICS",
    "_DURATION_FUNDAMENTAL_METRICS",
    "_INSTANT_BS_METRICS",
    "derive_q4_rows",
    "duration_days",
    "duration_window",
    "enrich_quarterly_ytd_rows",
    "fact_provenance",
    "maybe_derive_gross_profit",
    "resolve_quarterly_fy_fp",
    "year_in_range",
]

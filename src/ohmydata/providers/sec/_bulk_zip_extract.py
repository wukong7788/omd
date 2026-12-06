"""Pure PIT joining and fundamental extraction from SEC bulk companyfacts + submissions."""

from __future__ import annotations

import json
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from ._bulk_zip_derive import (
    _DURATION_FUNDAMENTAL_METRICS,
    _INSTANT_BS_METRICS,
    derive_q4_rows,
    duration_window,
    enrich_quarterly_ytd_rows,
    fact_provenance,
    maybe_derive_gross_profit,
    resolve_quarterly_fy_fp,
    year_in_range,
)
from ._bulk_zip_io import SecBulkSubmissionMeta
from ._bulk_zip_models import (
    SecBulkCikOutcome,
    SecBulkCikOutcomeStatus,
    SecBulkFundamentalRow,
    SecBulkJoinedFact,
    SecBulkProjectionResult,
    SecPrimaryCurrencySelection,
    _currency_from_unit,
    select_dei_shares,
    select_metric_fact,
    select_primary_currency,
    summarize_currency,
    summarize_taxonomy,
)
from ._bulk_zip_quality import (
    RevenueSelectionResult,
    check_revenue_identity,
    record_revenue_selection_provenance,
    select_revenue_fact_with_evidence,
)
from ._bulk_zip_shares import (
    adjudicate_row_shares,
    compute_pit_share_baseline,
    has_share_error_flags,
)
from ._companyfacts_models import (
    SecCompanyFactsFact,
    SecCompanyFactsFiling,
    _is_annual_form,
    _is_quarterly_form,
)
from ._companyfacts_periods import _resolve_filing_periods


def _build_fundamental_row(
    *,
    cik: str,
    submissions: SecBulkSubmissionMeta,
    filing: SecCompanyFactsFiling,
    fiscal_year: int,
    fiscal_period: str,
    period_kind: str,
    duration_facts: list[SecCompanyFactsFact],
    instant_facts: list[SecCompanyFactsFact],
    dei_facts: list[SecCompanyFactsFact],
    currency_selection: SecPrimaryCurrencySelection | None = None,
    pit_baseline_shares: Decimal | None = None,
) -> SecBulkFundamentalRow | None:
    resolved_ccy = currency_selection or select_primary_currency(
        duration_facts + instant_facts,
        form=filing.form,
    )
    allow_ccy = resolved_ccy.basis != "ambiguous_tie"
    values: dict[str, Decimal | None] = {}
    provenance: dict[str, Any] = {}
    selected_starts: set[date] = set()
    used_facts: list[SecCompanyFactsFact] = []
    rev_result: RevenueSelectionResult | None = None
    for metrics, pool, track_start in (
        (_DURATION_FUNDAMENTAL_METRICS, duration_facts, True),
        (_INSTANT_BS_METRICS, instant_facts, False),
    ):
        for metric in metrics:
            if not allow_ccy and metric != "diluted_shares":
                values[metric] = None
                continue
            if metric == "revenue":
                rev_result = select_revenue_fact_with_evidence(
                    pool,
                    currency=resolved_ccy.selected,
                )
                chosen = rev_result.selected
            else:
                chosen = select_metric_fact(metric, pool, currency=resolved_ccy.selected)
            values[metric] = chosen.value if chosen is not None else None
            if chosen is not None:
                used_facts.append(chosen)
                if track_start and chosen.start is not None:
                    selected_starts.add(chosen.start)
                provenance[metric] = fact_provenance(chosen)
    if rev_result is not None:
        record_revenue_selection_provenance(provenance, rev_result)
    check_revenue_identity(values, provenance)
    maybe_derive_gross_profit(values, provenance)
    dei_val, dei_end, dei_meta = select_dei_shares(dei_facts)
    if dei_meta is not None:
        provenance["dei_common_shares_outstanding"] = dei_meta
    dei_val, dei_end = adjudicate_row_shares(
        values,
        provenance,
        dei_val,
        dei_end,
        dei_meta,
        pit_baseline_shares=pit_baseline_shares,
    )
    if not any(v is not None for v in values.values()) and dei_val is None:
        return None
    if resolved_ccy.alternate_currencies:
        provenance["currency_selection"] = resolved_ccy.to_provenance_dict()
    period_start = min(selected_starts) if len(selected_starts) == 1 else None
    all_scope_facts = used_facts or (duration_facts + instant_facts)
    row_currency = summarize_currency(used_facts) if used_facts else resolved_ccy.selected
    return SecBulkFundamentalRow(
        cik=cik,
        entity_name=submissions.entity_name,
        symbols=submissions.symbols,
        accession_number=filing.accession_number,
        form=filing.form,
        is_amendment=filing.form.endswith("/A"),
        filing_date=filing.filing_date or filing.accepted_at.date(),
        report_date=filing.report_date,
        accepted_at=filing.accepted_at,
        fiscal_year=fiscal_year,
        fiscal_period=fiscal_period,
        period_kind=period_kind,
        period_start=period_start,
        period_end=filing.report_date,
        taxonomy=summarize_taxonomy(all_scope_facts),
        reporting_currency=row_currency,
        dei_shares_outstanding=dei_val,
        dei_shares_outstanding_end=dei_end,
        source_tags_json=json.dumps(provenance, sort_keys=True, separators=(",", ":")),
        **values,
    )


def extract_cik_bulk_records(
    cik: str,
    raw_facts: tuple[SecCompanyFactsFact, ...],
    submissions: SecBulkSubmissionMeta,
    *,
    start_year: int | None = None,
    end_year: int | None = None,
    acceptance_upper: datetime | None = None,
) -> tuple[list[SecBulkJoinedFact], list[SecBulkFundamentalRow], str | None, str | None]:
    """Join one company's parsed facts strictly to its submissions.zip PIT metadata."""
    by_accn_non_dei: dict[str, list[SecCompanyFactsFact]] = {}
    by_accn_all_non_dei: dict[str, list[SecCompanyFactsFact]] = {}
    by_accn_dei: dict[str, list[SecCompanyFactsFact]] = {}
    eligible_facts: list[SecCompanyFactsFact] = []
    for fact in raw_facts:
        filing = submissions.filings.get(fact.accn)
        if filing is None or fact.form != filing.form:
            continue
        if acceptance_upper is not None and filing.accepted_at > acceptance_upper:
            continue
        filed_by = filing.filing_date or filing.accepted_at.date()
        if fact.filed > filed_by:
            continue
        if fact.namespace == "dei":
            by_accn_dei.setdefault(fact.accn, []).append(fact)
            eligible_facts.append(fact)
        else:
            by_accn_all_non_dei.setdefault(fact.accn, []).append(fact)
            if fact.end == filing.report_date:
                by_accn_non_dei.setdefault(fact.accn, []).append(fact)
                eligible_facts.append(fact)

    resolved = _resolve_filing_periods(tuple(eligible_facts), submissions.filings, acceptance_upper)
    overall_taxonomy = summarize_taxonomy(eligible_facts) if eligible_facts else None
    if overall_taxonomy == "unknown":
        overall_taxonomy = None

    joined_facts: list[SecBulkJoinedFact] = []
    for fact in eligible_facts:
        filing = submissions.filings[fact.accn]
        accn_period = resolved.get(fact.accn)
        eff_fy = accn_period[0] if accn_period is not None else fact.fy
        filter_year = eff_fy if eff_fy is not None else filing.report_date.year
        if not year_in_range(filter_year, start_year, end_year):
            continue
        joined_facts.append(
            SecBulkJoinedFact(
                cik=cik,
                entity_name=submissions.entity_name,
                symbols=submissions.symbols,
                accession_number=filing.accession_number,
                form=filing.form,
                is_amendment=filing.form.endswith("/A"),
                filing_date=filing.filing_date or filing.accepted_at.date(),
                report_date=filing.report_date,
                accepted_at=filing.accepted_at,
                namespace=fact.namespace,
                tag=fact.tag,
                unit=fact.unit,
                currency=_currency_from_unit(fact.unit),
                value=fact.value,
                period_start=fact.start,
                period_end=fact.end,
                fiscal_year=eff_fy,
                fiscal_period=fact.fp,
                frame=fact.frame,
                taxonomy=overall_taxonomy,
            )
        )

    fundamental_rows: list[SecBulkFundamentalRow] = []
    all_accns = sorted(
        set(by_accn_non_dei) | set(by_accn_dei),
        key=lambda a: (submissions.filings[a].accepted_at, a),
    )
    primary_currencies: dict[str, SecPrimaryCurrencySelection] = {}
    prior_share_records: list[tuple[datetime, Decimal]] = []
    pit_share_by_accn: dict[str, Decimal | None] = {}
    fy_dei_decisions: dict[
        str, tuple[Decimal | None, date | None, dict[str, Any], list[dict[str, Any]]]
    ] = {}
    for accn in all_accns:
        filing = submissions.filings[accn]
        facts = by_accn_non_dei.get(accn, [])
        issuer_pit_facts = (
            [
                f
                for a, flist in by_accn_all_non_dei.items()
                if submissions.filings[a].accepted_at <= filing.accepted_at
                for f in flist
            ]
            if len({c for f in facts if (c := _currency_from_unit(f.unit)) is not None}) > 1
            else None
        )
        ccy_sel = select_primary_currency(
            facts,
            form=filing.form,
            filing_facts=by_accn_all_non_dei.get(accn, facts),
            issuer_facts=issuer_pit_facts,
        )
        primary_currencies[accn] = ccy_sel
        dei_facts = by_accn_dei.get(accn, [])
        instant_facts = [f for f in facts if f.start is None]
        accn_period = resolved.get(accn)
        pit_shares = compute_pit_share_baseline(
            [val for ts, val in prior_share_records if ts < filing.accepted_at]
        )
        pit_share_by_accn[accn] = pit_shares
        if _is_quarterly_form(filing.form):
            q_facts = duration_window(facts, {"Q1", "Q2", "Q3"}, 60, 120)
            fy_fp = resolve_quarterly_fy_fp(facts, accn_period)
            if fy_fp is None:
                continue
            fy, fp = fy_fp
            if not year_in_range(fy, start_year, end_year):
                continue
            row = _build_fundamental_row(
                cik=cik,
                submissions=submissions,
                filing=filing,
                fiscal_year=fy,
                fiscal_period=fp,
                period_kind="Q",
                duration_facts=q_facts,
                instant_facts=instant_facts,
                dei_facts=dei_facts,
                currency_selection=ccy_sel,
                pit_baseline_shares=pit_shares,
            )
            if row is not None:
                fundamental_rows.append(row)
                accepted_share = (
                    row.diluted_shares
                    if row.diluted_shares is not None
                    else row.dei_shares_outstanding
                )
                if accepted_share is not None and not has_share_error_flags(
                    json.loads(row.source_tags_json)
                ):
                    prior_share_records.append((filing.accepted_at, accepted_share))
        elif _is_annual_form(filing.form):
            fy_facts = duration_window(facts, {"FY"}, 300, 430)
            q4_direct_facts = duration_window(facts, {"FY"}, 60, 120)
            if accn_period is not None:
                fy = accn_period[0]
            else:
                sample = fy_facts or q4_direct_facts or facts
                if not sample or sample[0].fy is None:
                    continue
                fy = sample[0].fy
            if not year_in_range(fy, start_year, end_year):
                continue
            fy_row = _build_fundamental_row(
                cik=cik,
                submissions=submissions,
                filing=filing,
                fiscal_year=fy,
                fiscal_period="FY",
                period_kind="FY",
                duration_facts=fy_facts,
                instant_facts=instant_facts,
                dei_facts=dei_facts,
                currency_selection=ccy_sel,
                pit_baseline_shares=pit_shares,
            )
            if fy_row is not None:
                fundamental_rows.append(fy_row)
                fy_prov = json.loads(fy_row.source_tags_json)
                dei_prov: dict[str, Any] = {}
                if "dei_common_shares_outstanding" in fy_prov:
                    dei_prov["dei_common_shares_outstanding"] = fy_prov[
                        "dei_common_shares_outstanding"
                    ]
                if "rejected_dei_common_shares_outstanding" in fy_prov:
                    dei_prov["rejected_dei_common_shares_outstanding"] = fy_prov[
                        "rejected_dei_common_shares_outstanding"
                    ]
                dei_flags = [
                    qf
                    for qf in fy_prov.get("quality_flags", ())
                    if isinstance(qf, dict)
                    and qf.get("code")
                    in {
                        "DEI_SHARES_REJECTED",
                        "DEI_SHARES_PIT_JUMP_WARNING",
                        "DEI_SHARES_ABOVE_2E11_UNVERIFIED",
                    }
                ]
                fy_dei_decisions[accn] = (
                    fy_row.dei_shares_outstanding,
                    fy_row.dei_shares_outstanding_end,
                    dei_prov,
                    dei_flags,
                )
                accepted_share = (
                    fy_row.diluted_shares
                    if fy_row.diluted_shares is not None
                    else fy_row.dei_shares_outstanding
                )
                if accepted_share is not None and not has_share_error_flags(fy_prov):
                    prior_share_records.append((filing.accepted_at, accepted_share))
            if q4_direct_facts:
                q4_row = _build_fundamental_row(
                    cik=cik,
                    submissions=submissions,
                    filing=filing,
                    fiscal_year=fy,
                    fiscal_period="Q4",
                    period_kind="Q",
                    duration_facts=q4_direct_facts,
                    instant_facts=[],
                    dei_facts=[],
                    currency_selection=ccy_sel,
                    pit_baseline_shares=pit_shares,
                )
                if q4_row is not None:
                    fundamental_rows.append(q4_row)

    fundamental_rows = enrich_quarterly_ytd_rows(
        cik=cik,
        submissions=submissions,
        resolved=resolved,
        by_accn_non_dei=by_accn_non_dei,
        primary_currencies=primary_currencies,
        existing_rows=fundamental_rows,
        start_year=start_year,
        end_year=end_year,
    )
    fundamental_rows.extend(
        derive_q4_rows(
            cik=cik,
            submissions=submissions,
            resolved=resolved,
            by_accn_non_dei=by_accn_non_dei,
            by_accn_dei=by_accn_dei,
            primary_currencies=primary_currencies,
            start_year=start_year,
            end_year=end_year,
            pit_share_by_accn=pit_share_by_accn,
            fy_dei_decisions=fy_dei_decisions,
        )
    )
    row_currencies = {
        r.reporting_currency for r in fundamental_rows if r.reporting_currency is not None
    }
    overall_currency = (
        (next(iter(row_currencies)) if len(row_currencies) == 1 else "MULTI")
        if row_currencies
        else summarize_currency(eligible_facts)
    )
    return joined_facts, fundamental_rows, overall_taxonomy, overall_currency


__all__ = [
    "SecBulkCikOutcome",
    "SecBulkCikOutcomeStatus",
    "SecBulkFundamentalRow",
    "SecBulkJoinedFact",
    "SecBulkProjectionResult",
    "extract_cik_bulk_records",
]

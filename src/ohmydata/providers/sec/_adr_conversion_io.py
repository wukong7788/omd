"""Row dict serialization and USD Parquet loader for ADR conversion."""

from __future__ import annotations

import importlib
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from ._bulk_zip_models import SecBulkFundamentalRow
from ._fx_translation_models import SecFxTranslationStatus, SecUsdTranslatedFundamentalRow


def _dec_str(val: Decimal | None) -> str | None:
    return str(val) if val is not None else None


def clean_decimal_str(val: Decimal | None) -> str | None:
    if val is None:
        return None
    text = format(val, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _opt_dec(value: str | None) -> Decimal | None:
    return Decimal(value) if value is not None else None


def base_bulk_dict(row: SecBulkFundamentalRow) -> dict[str, Any]:
    return {
        "cik": row.cik,
        "entity_name": row.entity_name,
        "symbols": list(row.symbols),
        "accession_number": row.accession_number,
        "form": row.form,
        "is_amendment": row.is_amendment,
        "filing_date": row.filing_date,
        "report_date": row.report_date,
        "accepted_at": row.accepted_at,
        "fiscal_year": row.fiscal_year,
        "fiscal_period": row.fiscal_period,
        "period_kind": row.period_kind,
        "period_start": row.period_start,
        "period_end": row.period_end,
        "taxonomy": row.taxonomy,
        "reporting_currency": row.reporting_currency,
        "revenue": _dec_str(row.revenue),
        "gross_profit": _dec_str(row.gross_profit),
        "operating_income": _dec_str(row.operating_income),
        "net_income": _dec_str(row.net_income),
        "ocf": _dec_str(row.ocf),
        "capex": _dec_str(row.capex),
        "total_assets": _dec_str(row.total_assets),
        "total_debt": _dec_str(row.total_debt),
        "diluted_shares": _dec_str(row.diluted_shares),
        "eps_diluted": _dec_str(row.eps_diluted),
        "dei_shares_outstanding": _dec_str(row.dei_shares_outstanding),
        "dei_shares_outstanding_end": row.dei_shares_outstanding_end,
        "source_tags_json": row.source_tags_json,
        "cost_of_revenue": _dec_str(row.cost_of_revenue),
        "rnd": _dec_str(row.rnd),
        "sbc": _dec_str(row.sbc),
        "amortization_of_intangibles": _dec_str(row.amortization_of_intangibles),
        "cash_and_equivalents": _dec_str(row.cash_and_equivalents),
    }


def base_usd_dict(row: SecUsdTranslatedFundamentalRow) -> dict[str, Any]:
    return {
        "cik": row.cik,
        "entity_name": row.entity_name,
        "symbols": list(row.symbols),
        "accession_number": row.accession_number,
        "form": row.form,
        "is_amendment": row.is_amendment,
        "filing_date": row.filing_date,
        "report_date": row.report_date,
        "accepted_at": row.accepted_at,
        "fiscal_year": row.fiscal_year,
        "fiscal_period": row.fiscal_period,
        "period_kind": row.period_kind,
        "period_start": row.period_start,
        "period_end": row.period_end,
        "taxonomy": row.taxonomy,
        "original_currency": row.original_currency,
        "fx_status": row.fx_status.value,
        "fx_flow_rate_to_usd": _dec_str(row.fx_flow_rate_to_usd),
        "fx_flow_source": row.fx_flow_source,
        "fx_flow_date": row.fx_flow_date,
        "fx_bs_rate_to_usd": _dec_str(row.fx_bs_rate_to_usd),
        "fx_bs_source": row.fx_bs_source,
        "fx_bs_date": row.fx_bs_date,
        "fx_provenance_json": row.fx_provenance_json,
        "revenue_usd": _dec_str(row.revenue_usd),
        "gross_profit_usd": _dec_str(row.gross_profit_usd),
        "operating_income_usd": _dec_str(row.operating_income_usd),
        "net_income_usd": _dec_str(row.net_income_usd),
        "ocf_usd": _dec_str(row.ocf_usd),
        "capex_usd": _dec_str(row.capex_usd),
        "total_assets_usd": _dec_str(row.total_assets_usd),
        "total_debt_usd": _dec_str(row.total_debt_usd),
        "eps_diluted_usd": _dec_str(row.eps_diluted_usd),
        "diluted_shares": _dec_str(row.diluted_shares),
        "dei_shares_outstanding": _dec_str(row.dei_shares_outstanding),
        "dei_shares_outstanding_end": row.dei_shares_outstanding_end,
        "cost_of_revenue_usd": _dec_str(row.cost_of_revenue_usd),
        "rnd_usd": _dec_str(row.rnd_usd),
        "sbc_usd": _dec_str(row.sbc_usd),
        "amortization_of_intangibles_usd": _dec_str(row.amortization_of_intangibles_usd),
        "cash_and_equivalents_usd": _dec_str(row.cash_and_equivalents_usd),
    }


def load_usd_translated_rows(usd_table_path: Path) -> list[SecUsdTranslatedFundamentalRow]:
    """Read ``fundamentals_usd.parquet`` from a validated USD dataset into typed rows."""
    pq: Any = importlib.import_module("pyarrow.parquet")
    table = pq.read_table(usd_table_path, partitioning=None)
    rows: list[SecUsdTranslatedFundamentalRow] = []
    for rec in table.to_pylist():
        acc = rec["accepted_at"]
        acc_utc = acc.astimezone(UTC) if isinstance(acc, datetime) else acc
        rows.append(
            SecUsdTranslatedFundamentalRow(
                cik=rec["cik"],
                entity_name=rec["entity_name"],
                symbols=tuple(rec["symbols"]),
                accession_number=rec["accession_number"],
                form=rec["form"],
                is_amendment=rec["is_amendment"],
                filing_date=rec["filing_date"],
                report_date=rec["report_date"],
                accepted_at=acc_utc,
                fiscal_year=rec["fiscal_year"],
                fiscal_period=rec["fiscal_period"],
                period_kind=rec["period_kind"],
                period_start=rec["period_start"],
                period_end=rec["period_end"],
                taxonomy=rec["taxonomy"],
                original_currency=rec["original_currency"],
                fx_status=SecFxTranslationStatus(rec["fx_status"]),
                fx_flow_rate_to_usd=_opt_dec(rec.get("fx_flow_rate_to_usd")),
                fx_flow_source=rec.get("fx_flow_source"),
                fx_flow_date=rec.get("fx_flow_date"),
                fx_bs_rate_to_usd=_opt_dec(rec.get("fx_bs_rate_to_usd")),
                fx_bs_source=rec.get("fx_bs_source"),
                fx_bs_date=rec.get("fx_bs_date"),
                fx_provenance_json=rec["fx_provenance_json"],
                revenue_usd=_opt_dec(rec.get("revenue_usd")),
                gross_profit_usd=_opt_dec(rec.get("gross_profit_usd")),
                operating_income_usd=_opt_dec(rec.get("operating_income_usd")),
                net_income_usd=_opt_dec(rec.get("net_income_usd")),
                ocf_usd=_opt_dec(rec.get("ocf_usd")),
                capex_usd=_opt_dec(rec.get("capex_usd")),
                total_assets_usd=_opt_dec(rec.get("total_assets_usd")),
                total_debt_usd=_opt_dec(rec.get("total_debt_usd")),
                eps_diluted_usd=_opt_dec(rec.get("eps_diluted_usd")),
                diluted_shares=_opt_dec(rec.get("diluted_shares")),
                dei_shares_outstanding=_opt_dec(rec.get("dei_shares_outstanding")),
                dei_shares_outstanding_end=rec.get("dei_shares_outstanding_end"),
                cost_of_revenue_usd=_opt_dec(rec.get("cost_of_revenue_usd")),
                rnd_usd=_opt_dec(rec.get("rnd_usd")),
                sbc_usd=_opt_dec(rec.get("sbc_usd")),
                amortization_of_intangibles_usd=_opt_dec(
                    rec.get("amortization_of_intangibles_usd")
                ),
                cash_and_equivalents_usd=_opt_dec(rec.get("cash_and_equivalents_usd")),
            )
        )
    return rows


__all__ = [
    "base_bulk_dict",
    "base_usd_dict",
    "clean_decimal_str",
    "load_usd_translated_rows",
]

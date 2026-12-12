"""Normalized Parquet schema, writer, and validator for SEC Form 4 insider datasets."""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path
from typing import Any

from ._dera_catalog import validate_dera_catalog
from ._dera_parquet import (
    DeraColumnSpec,
    DeraTableSpec,
    validate_dera_tables,
    write_dera_partition,
)
from ._form4_models import FORM4_PARSER_VERSION, SecForm4QuarterResult

FORM4_DATASET_SCHEMA = "sec-form4-insider-v1"

SUBMISSION_TABLE_SPEC = DeraTableSpec(
    name="submissions",
    primary_key=("accession_number",),
    columns=(
        DeraColumnSpec("accession_number", "string", nullable=False),
        DeraColumnSpec("issuer_cik", "string", nullable=False),
        DeraColumnSpec("issuer_name", "string", nullable=True),
        DeraColumnSpec("issuer_trading_symbol", "string", nullable=True),
        DeraColumnSpec("document_type", "string", nullable=False),
        DeraColumnSpec("is_amendment", "bool", nullable=False),
        DeraColumnSpec("filing_date", "date", nullable=False),
        DeraColumnSpec("period_of_report", "date", nullable=False),
        DeraColumnSpec("date_of_orig_sub", "date", nullable=True),
        DeraColumnSpec("accepted_at", "timestamp", nullable=True),
        DeraColumnSpec("observed_at", "timestamp", nullable=False),
        DeraColumnSpec("availability_anchor", "timestamp", nullable=True),
        DeraColumnSpec("availability_date", "date", nullable=True),
        DeraColumnSpec("availability_basis", "string", nullable=False),
        DeraColumnSpec("availability_precision", "string", nullable=False),
        DeraColumnSpec("availability_policy", "string", nullable=False),
        DeraColumnSpec("availability_lag_days", "int16", nullable=False),
        DeraColumnSpec("no_securities_owned", "bool", nullable=True),
        DeraColumnSpec("not_subject_sec16", "bool", nullable=True),
        DeraColumnSpec("form3_holdings_reported", "bool", nullable=True),
        DeraColumnSpec("form4_trans_reported", "bool", nullable=True),
        DeraColumnSpec("aff10b5one", "bool", nullable=True),
        DeraColumnSpec("remarks", "string", nullable=True),
        DeraColumnSpec("artifact_sha256", "string", nullable=False),
        DeraColumnSpec("quality_flags", "list_string", nullable=False),
    ),
)

REPORTING_OWNER_TABLE_SPEC = DeraTableSpec(
    name="reporting_owners",
    primary_key=("accession_number", "rptowner_cik"),
    columns=(
        DeraColumnSpec("accession_number", "string", nullable=False),
        DeraColumnSpec("rptowner_cik", "string", nullable=False),
        DeraColumnSpec("issuer_cik", "string", nullable=False),
        DeraColumnSpec("filing_date", "date", nullable=False),
        DeraColumnSpec("document_type", "string", nullable=False),
        DeraColumnSpec("is_amendment", "bool", nullable=False),
        DeraColumnSpec("rptowner_name", "string", nullable=True),
        DeraColumnSpec("rptowner_relationship", "string", nullable=True),
        DeraColumnSpec("is_director", "bool", nullable=True),
        DeraColumnSpec("is_officer", "bool", nullable=True),
        DeraColumnSpec("is_ten_percent_owner", "bool", nullable=True),
        DeraColumnSpec("is_other", "bool", nullable=True),
        DeraColumnSpec("rptowner_title", "string", nullable=True),
        DeraColumnSpec("rptowner_txt", "string", nullable=True),
        DeraColumnSpec("rptowner_city", "string", nullable=True),
        DeraColumnSpec("rptowner_state", "string", nullable=True),
        DeraColumnSpec("rptowner_zipcode", "string", nullable=True),
        DeraColumnSpec("file_number", "string", nullable=True),
        DeraColumnSpec("artifact_sha256", "string", nullable=False),
    ),
)

NONDERIV_TRANS_TABLE_SPEC = DeraTableSpec(
    name="nonderiv_transactions",
    primary_key=("accession_number", "nonderiv_trans_sk"),
    columns=(
        DeraColumnSpec("accession_number", "string", nullable=False),
        DeraColumnSpec("nonderiv_trans_sk", "int64", nullable=False),
        DeraColumnSpec("issuer_cik", "string", nullable=False),
        DeraColumnSpec("filing_date", "date", nullable=False),
        DeraColumnSpec("period_of_report", "date", nullable=False),
        DeraColumnSpec("document_type", "string", nullable=False),
        DeraColumnSpec("is_amendment", "bool", nullable=False),
        DeraColumnSpec("security_title", "string", nullable=True),
        DeraColumnSpec("trans_date", "date", nullable=True),
        DeraColumnSpec("deemed_execution_date", "date", nullable=True),
        DeraColumnSpec("trans_form_type", "string", nullable=True),
        DeraColumnSpec("trans_code", "string", nullable=True),
        DeraColumnSpec("equity_swap_involved", "bool", nullable=True),
        DeraColumnSpec("trans_timeliness", "string", nullable=True),
        DeraColumnSpec("trans_shares", "decimal", nullable=True),
        DeraColumnSpec("trans_shares_native", "string", nullable=True),
        DeraColumnSpec("trans_pricepershare", "decimal", nullable=True),
        DeraColumnSpec("trans_pricepershare_native", "string", nullable=True),
        DeraColumnSpec("trans_acquired_disp_cd", "string", nullable=True),
        DeraColumnSpec("shrs_ownd_folwng_trans", "decimal", nullable=True),
        DeraColumnSpec("shrs_ownd_folwng_trans_native", "string", nullable=True),
        DeraColumnSpec("valu_ownd_folwng_trans", "decimal", nullable=True),
        DeraColumnSpec("valu_ownd_folwng_trans_native", "string", nullable=True),
        DeraColumnSpec("direct_indirect_ownership", "string", nullable=True),
        DeraColumnSpec("nature_of_ownership", "string", nullable=True),
        DeraColumnSpec("artifact_sha256", "string", nullable=False),
    ),
)

NONDERIV_HOLDING_TABLE_SPEC = DeraTableSpec(
    name="nonderiv_holdings",
    primary_key=("accession_number", "nonderiv_holding_sk"),
    columns=(
        DeraColumnSpec("accession_number", "string", nullable=False),
        DeraColumnSpec("nonderiv_holding_sk", "int64", nullable=False),
        DeraColumnSpec("issuer_cik", "string", nullable=False),
        DeraColumnSpec("filing_date", "date", nullable=False),
        DeraColumnSpec("period_of_report", "date", nullable=False),
        DeraColumnSpec("document_type", "string", nullable=False),
        DeraColumnSpec("is_amendment", "bool", nullable=False),
        DeraColumnSpec("security_title", "string", nullable=True),
        DeraColumnSpec("trans_form_type", "string", nullable=True),
        DeraColumnSpec("shrs_ownd_folwng_trans", "decimal", nullable=True),
        DeraColumnSpec("shrs_ownd_folwng_trans_native", "string", nullable=True),
        DeraColumnSpec("valu_ownd_folwng_trans", "decimal", nullable=True),
        DeraColumnSpec("valu_ownd_folwng_trans_native", "string", nullable=True),
        DeraColumnSpec("direct_indirect_ownership", "string", nullable=True),
        DeraColumnSpec("nature_of_ownership", "string", nullable=True),
        DeraColumnSpec("artifact_sha256", "string", nullable=False),
    ),
)

DERIV_TRANS_TABLE_SPEC = DeraTableSpec(
    name="deriv_transactions",
    primary_key=("accession_number", "deriv_trans_sk"),
    columns=(
        DeraColumnSpec("accession_number", "string", nullable=False),
        DeraColumnSpec("deriv_trans_sk", "int64", nullable=False),
        DeraColumnSpec("issuer_cik", "string", nullable=False),
        DeraColumnSpec("filing_date", "date", nullable=False),
        DeraColumnSpec("period_of_report", "date", nullable=False),
        DeraColumnSpec("document_type", "string", nullable=False),
        DeraColumnSpec("is_amendment", "bool", nullable=False),
        DeraColumnSpec("security_title", "string", nullable=True),
        DeraColumnSpec("conv_exercise_price", "decimal", nullable=True),
        DeraColumnSpec("conv_exercise_price_native", "string", nullable=True),
        DeraColumnSpec("trans_date", "date", nullable=True),
        DeraColumnSpec("deemed_execution_date", "date", nullable=True),
        DeraColumnSpec("trans_form_type", "string", nullable=True),
        DeraColumnSpec("trans_code", "string", nullable=True),
        DeraColumnSpec("equity_swap_involved", "bool", nullable=True),
        DeraColumnSpec("trans_timeliness", "string", nullable=True),
        DeraColumnSpec("trans_shares", "decimal", nullable=True),
        DeraColumnSpec("trans_shares_native", "string", nullable=True),
        DeraColumnSpec("trans_total_value", "decimal", nullable=True),
        DeraColumnSpec("trans_total_value_native", "string", nullable=True),
        DeraColumnSpec("trans_pricepershare", "decimal", nullable=True),
        DeraColumnSpec("trans_pricepershare_native", "string", nullable=True),
        DeraColumnSpec("trans_acquired_disp_cd", "string", nullable=True),
        DeraColumnSpec("exercise_date", "date", nullable=True),
        DeraColumnSpec("expiration_date", "date", nullable=True),
        DeraColumnSpec("undlyng_sec_title", "string", nullable=True),
        DeraColumnSpec("undlyng_sec_shares", "decimal", nullable=True),
        DeraColumnSpec("undlyng_sec_shares_native", "string", nullable=True),
        DeraColumnSpec("undlyng_sec_value", "decimal", nullable=True),
        DeraColumnSpec("undlyng_sec_value_native", "string", nullable=True),
        DeraColumnSpec("shrs_ownd_folwng_trans", "decimal", nullable=True),
        DeraColumnSpec("shrs_ownd_folwng_trans_native", "string", nullable=True),
        DeraColumnSpec("valu_ownd_folwng_trans", "decimal", nullable=True),
        DeraColumnSpec("valu_ownd_folwng_trans_native", "string", nullable=True),
        DeraColumnSpec("direct_indirect_ownership", "string", nullable=True),
        DeraColumnSpec("nature_of_ownership", "string", nullable=True),
        DeraColumnSpec("artifact_sha256", "string", nullable=False),
    ),
)

DERIV_HOLDING_TABLE_SPEC = DeraTableSpec(
    name="deriv_holdings",
    primary_key=("accession_number", "deriv_holding_sk"),
    columns=(
        DeraColumnSpec("accession_number", "string", nullable=False),
        DeraColumnSpec("deriv_holding_sk", "int64", nullable=False),
        DeraColumnSpec("issuer_cik", "string", nullable=False),
        DeraColumnSpec("filing_date", "date", nullable=False),
        DeraColumnSpec("period_of_report", "date", nullable=False),
        DeraColumnSpec("document_type", "string", nullable=False),
        DeraColumnSpec("is_amendment", "bool", nullable=False),
        DeraColumnSpec("security_title", "string", nullable=True),
        DeraColumnSpec("conv_exercise_price", "decimal", nullable=True),
        DeraColumnSpec("conv_exercise_price_native", "string", nullable=True),
        DeraColumnSpec("trans_form_type", "string", nullable=True),
        DeraColumnSpec("exercise_date", "date", nullable=True),
        DeraColumnSpec("expiration_date", "date", nullable=True),
        DeraColumnSpec("undlyng_sec_title", "string", nullable=True),
        DeraColumnSpec("undlyng_sec_shares", "decimal", nullable=True),
        DeraColumnSpec("undlyng_sec_shares_native", "string", nullable=True),
        DeraColumnSpec("undlyng_sec_value", "decimal", nullable=True),
        DeraColumnSpec("undlyng_sec_value_native", "string", nullable=True),
        DeraColumnSpec("shrs_ownd_folwng_trans", "decimal", nullable=True),
        DeraColumnSpec("shrs_ownd_folwng_trans_native", "string", nullable=True),
        DeraColumnSpec("valu_ownd_folwng_trans", "decimal", nullable=True),
        DeraColumnSpec("valu_ownd_folwng_trans_native", "string", nullable=True),
        DeraColumnSpec("direct_indirect_ownership", "string", nullable=True),
        DeraColumnSpec("nature_of_ownership", "string", nullable=True),
        DeraColumnSpec("artifact_sha256", "string", nullable=False),
    ),
)

FORM4_TABLE_SPECS: tuple[DeraTableSpec, ...] = (
    SUBMISSION_TABLE_SPEC,
    REPORTING_OWNER_TABLE_SPEC,
    NONDERIV_TRANS_TABLE_SPEC,
    NONDERIV_HOLDING_TABLE_SPEC,
    DERIV_TRANS_TABLE_SPEC,
    DERIV_HOLDING_TABLE_SPEC,
)


def rows_from_form4_result(result: SecForm4QuarterResult) -> tuple[list[dict[str, Any]], ...]:
    subs: list[dict[str, Any]] = []
    for row in result.submissions:
        d = asdict(row)
        d["quality_flags"] = sorted(set(row.quality_flags))
        subs.append(d)
    owners = [asdict(r) for r in result.reporting_owners]
    nd_trans = [asdict(r) for r in result.nonderiv_transactions]
    nd_hold = [asdict(r) for r in result.nonderiv_holdings]
    d_trans = [asdict(r) for r in result.deriv_transactions]
    d_hold = [asdict(r) for r in result.deriv_holdings]
    return subs, owners, nd_trans, nd_hold, d_trans, d_hold


def write_form4_partition(
    root: str | Path,
    result: SecForm4QuarterResult,
    *,
    artifact_sha256: str,
    artifact_manifest_sha256: str,
    filter_hash: str,
    availability_policy: str,
    lag_days: int | None,
    max_selected_rows: int,
    max_output_bytes: int,
) -> dict[str, Any]:
    tables = rows_from_form4_result(result)
    quality = {
        "member_rows": dict(result.member_row_counts),
        "retained_rows": {
            spec.name: len(rows) for spec, rows in zip(FORM4_TABLE_SPECS, tables, strict=True)
        },
        "quality_flags": sorted(set(result.quality_flags)),
        "has_aff10b5one_column": result.has_aff10b5one_column,
    }
    return write_dera_partition(
        root,
        dataset_schema=FORM4_DATASET_SCHEMA,
        table_specs=FORM4_TABLE_SPECS,
        source_period=result.period_key,
        artifact_sha256=artifact_sha256,
        artifact_manifest_sha256=artifact_manifest_sha256,
        filter_hash=filter_hash,
        parser_version=FORM4_PARSER_VERSION,
        availability_policy=availability_policy,
        lag_days=lag_days,
        tables=tables,
        quality=quality,
        extra_manifest={
            "has_aff10b5one_column": result.has_aff10b5one_column,
            "pit_semantics": "DATE_ONLY_FILING_DATE_NO_ACCEPTANCE_DATETIME",
        },
        max_selected_rows=max_selected_rows,
        max_output_bytes=max_output_bytes,
    )


def validate_form4_partition(directory: str | Path) -> dict[str, Any]:
    return validate_dera_tables(
        directory,
        FORM4_TABLE_SPECS,
        dataset_schema=FORM4_DATASET_SCHEMA,
    )


def validate_form4_catalog(root: str | Path, periods: tuple[str, ...]) -> int:
    return validate_dera_catalog(
        root,
        dataset_schema=FORM4_DATASET_SCHEMA,
        table_specs=FORM4_TABLE_SPECS,
        periods=periods,
    )


__all__ = [
    "DERIV_HOLDING_TABLE_SPEC",
    "DERIV_TRANS_TABLE_SPEC",
    "FORM4_DATASET_SCHEMA",
    "FORM4_TABLE_SPECS",
    "NONDERIV_HOLDING_TABLE_SPEC",
    "NONDERIV_TRANS_TABLE_SPEC",
    "REPORTING_OWNER_TABLE_SPEC",
    "SUBMISSION_TABLE_SPEC",
    "rows_from_form4_result",
    "validate_form4_catalog",
    "validate_form4_partition",
    "write_form4_partition",
]

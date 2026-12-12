"""Normalized Parquet schema, writer, and validator for SEC Form 13F datasets."""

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
from ._form13f_models import (
    FORM13F_PARSER_VERSION,
    FORM13F_VALUE_DOLLARS_FILING_DATE,
    SecForm13fPeriodResult,
)

FORM13F_DATASET_SCHEMA = "sec-form13f-holdings-v1"

SUBMISSION_TABLE_SPEC = DeraTableSpec(
    name="submissions",
    primary_key=("accession_number",),
    columns=(
        DeraColumnSpec("accession_number", "string", nullable=False),
        DeraColumnSpec("cik", "string", nullable=False),
        DeraColumnSpec("filingmanager_name", "string", nullable=True),
        DeraColumnSpec("submission_type", "string", nullable=False),
        DeraColumnSpec("cover_is_amendment", "string", nullable=True),
        DeraColumnSpec("is_amendment", "bool", nullable=False),
        DeraColumnSpec("amendment_no", "int32", nullable=True),
        DeraColumnSpec("amendment_type", "string", nullable=True),
        DeraColumnSpec("report_type", "string", nullable=True),
        DeraColumnSpec("period_of_report", "date", nullable=False),
        DeraColumnSpec("report_calendar_or_quarter", "date", nullable=False),
        DeraColumnSpec("filing_date", "date", nullable=False),
        DeraColumnSpec("accepted_at", "timestamp", nullable=True),
        DeraColumnSpec("observed_at", "timestamp", nullable=False),
        DeraColumnSpec("availability_anchor", "timestamp", nullable=True),
        DeraColumnSpec("availability_date", "date", nullable=True),
        DeraColumnSpec("availability_basis", "string", nullable=False),
        DeraColumnSpec("availability_precision", "string", nullable=False),
        DeraColumnSpec("availability_policy", "string", nullable=False),
        DeraColumnSpec("availability_lag_days", "int16", nullable=False),
        DeraColumnSpec("other_included_managers_count", "int32", nullable=True),
        DeraColumnSpec("table_entry_total", "int64", nullable=True),
        DeraColumnSpec("table_value_total", "decimal", nullable=True),
        DeraColumnSpec("table_value_total_native", "string", nullable=True),
        DeraColumnSpec("value_unit", "string", nullable=False),
        DeraColumnSpec("value_scale_to_usd", "int64", nullable=False),
        DeraColumnSpec("is_confidential_omitted", "bool", nullable=True),
        DeraColumnSpec("conf_denied_expired", "string", nullable=True),
        DeraColumnSpec("date_denied_expired", "date", nullable=True),
        DeraColumnSpec("date_reported", "date", nullable=True),
        DeraColumnSpec("crd_number", "string", nullable=True),
        DeraColumnSpec("sec_file_number", "string", nullable=True),
        DeraColumnSpec("form13f_file_number", "string", nullable=True),
        DeraColumnSpec("artifact_sha256", "string", nullable=False),
        DeraColumnSpec("quality_flags", "list_string", nullable=False),
    ),
)

HOLDINGS_TABLE_SPEC = DeraTableSpec(
    name="holdings",
    primary_key=("accession_number", "infotable_sk"),
    columns=(
        DeraColumnSpec("accession_number", "string", nullable=False),
        DeraColumnSpec("infotable_sk", "int64", nullable=False),
        DeraColumnSpec("cik", "string", nullable=False),
        DeraColumnSpec("period_of_report", "date", nullable=False),
        DeraColumnSpec("filing_date", "date", nullable=False),
        DeraColumnSpec("submission_type", "string", nullable=False),
        DeraColumnSpec("is_amendment", "bool", nullable=False),
        DeraColumnSpec("amendment_type", "string", nullable=True),
        DeraColumnSpec("nameofissuer", "string", nullable=True),
        DeraColumnSpec("titleofclass", "string", nullable=True),
        DeraColumnSpec("cusip", "string", nullable=True),
        DeraColumnSpec("figi", "string", nullable=True),
        DeraColumnSpec("value", "decimal", nullable=False),
        DeraColumnSpec("value_native", "string", nullable=False),
        DeraColumnSpec("value_unit", "string", nullable=False),
        DeraColumnSpec("value_scale_to_usd", "int64", nullable=False),
        DeraColumnSpec("sshprnamt", "decimal", nullable=False),
        DeraColumnSpec("sshprnamt_native", "string", nullable=False),
        DeraColumnSpec("sshprnamttype", "string", nullable=True),
        DeraColumnSpec("putcall", "string", nullable=True),
        DeraColumnSpec("investment_discretion", "string", nullable=True),
        DeraColumnSpec("other_manager", "string", nullable=True),
        DeraColumnSpec("voting_auth_sole", "int64", nullable=True),
        DeraColumnSpec("voting_auth_shared", "int64", nullable=True),
        DeraColumnSpec("voting_auth_none", "int64", nullable=True),
        DeraColumnSpec("artifact_sha256", "string", nullable=False),
    ),
)

OTHER_MANAGERS_TABLE_SPEC = DeraTableSpec(
    name="other_managers",
    primary_key=("accession_number", "other_manager_sk"),
    columns=(
        DeraColumnSpec("accession_number", "string", nullable=False),
        DeraColumnSpec("other_manager_sk", "int64", nullable=False),
        DeraColumnSpec("manager_cik", "string", nullable=True),
        DeraColumnSpec("name", "string", nullable=True),
        DeraColumnSpec("form13f_file_number", "string", nullable=True),
        DeraColumnSpec("crd_number", "string", nullable=True),
        DeraColumnSpec("sec_file_number", "string", nullable=True),
        DeraColumnSpec("artifact_sha256", "string", nullable=False),
    ),
)

FORM13F_TABLE_SPECS: tuple[DeraTableSpec, ...] = (
    SUBMISSION_TABLE_SPEC,
    HOLDINGS_TABLE_SPEC,
    OTHER_MANAGERS_TABLE_SPEC,
)


def rows_from_form13f_result(result: SecForm13fPeriodResult) -> tuple[list[dict[str, Any]], ...]:
    subs: list[dict[str, Any]] = []
    for row in result.submissions:
        d = asdict(row)
        d["quality_flags"] = sorted(set(row.quality_flags))
        subs.append(d)
    holdings = [asdict(r) for r in result.holdings]
    other_managers = [asdict(r) for r in result.other_managers]
    return subs, holdings, other_managers


def write_form13f_partition(
    root: str | Path,
    result: SecForm13fPeriodResult,
    *,
    artifact_sha256: str,
    artifact_manifest_sha256: str,
    filter_hash: str,
    availability_policy: str,
    lag_days: int | None,
    max_selected_rows: int,
    max_output_bytes: int,
) -> dict[str, Any]:
    tables = rows_from_form13f_result(result)
    quality = {
        "member_rows": dict(result.member_row_counts),
        "retained_rows": {
            spec.name: len(rows) for spec, rows in zip(FORM13F_TABLE_SPECS, tables, strict=True)
        },
        "value_units_present": list(result.value_units_present),
        "value_unit_cutoff_filing_date": FORM13F_VALUE_DOLLARS_FILING_DATE.isoformat(),
        "quality_flags": sorted(set(result.quality_flags)),
    }
    return write_dera_partition(
        root,
        dataset_schema=FORM13F_DATASET_SCHEMA,
        table_specs=FORM13F_TABLE_SPECS,
        source_period=result.period_key,
        artifact_sha256=artifact_sha256,
        artifact_manifest_sha256=artifact_manifest_sha256,
        filter_hash=filter_hash,
        parser_version=FORM13F_PARSER_VERSION,
        availability_policy=availability_policy,
        lag_days=lag_days,
        tables=tables,
        quality=quality,
        extra_manifest={
            "value_units_present": list(result.value_units_present),
            "value_unit_cutoff_filing_date": FORM13F_VALUE_DOLLARS_FILING_DATE.isoformat(),
            "pit_semantics": "DATE_ONLY_FILING_DATE_NO_ACCEPTANCE_DATETIME",
        },
        max_selected_rows=max_selected_rows,
        max_output_bytes=max_output_bytes,
    )


def validate_form13f_partition(directory: str | Path) -> dict[str, Any]:
    return validate_dera_tables(
        directory,
        FORM13F_TABLE_SPECS,
        dataset_schema=FORM13F_DATASET_SCHEMA,
    )


def validate_form13f_catalog(root: str | Path, periods: tuple[str, ...]) -> int:
    return validate_dera_catalog(
        root,
        dataset_schema=FORM13F_DATASET_SCHEMA,
        table_specs=FORM13F_TABLE_SPECS,
        periods=periods,
    )


__all__ = [
    "FORM13F_DATASET_SCHEMA",
    "FORM13F_TABLE_SPECS",
    "HOLDINGS_TABLE_SPEC",
    "OTHER_MANAGERS_TABLE_SPEC",
    "SUBMISSION_TABLE_SPEC",
    "rows_from_form13f_result",
    "validate_form13f_catalog",
    "validate_form13f_partition",
    "write_form13f_partition",
]

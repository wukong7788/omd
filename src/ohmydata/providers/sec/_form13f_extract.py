"""Streaming extractor for SEC DERA Form 13F bulk ZIP archives."""

from __future__ import annotations

import io
import zipfile
from datetime import UTC, datetime

from ...core import EmptyDisposition, FetchProvenance
from ...core.snapshot import SnapshotRef
from ._dera_common import (
    DEFAULT_DERA_MAX_SELECTED_ROWS,
    SecDeraZipLimits,
    validate_dera_zip_bytes,
)
from ._dera_parse import (
    compute_dera_availability,
    iter_dera_tsv_member,
    optional_str,
    parse_sec_accession,
    parse_sec_bool_optional,
    parse_sec_cik_optional,
    parse_sec_cik_required,
    parse_sec_date_optional,
    parse_sec_date_required,
    parse_sec_decimal_optional,
    parse_sec_int_optional,
    parse_sec_int_required,
    validate_dera_availability_policy,
)
from ._form13f_models import (
    SecForm13fHoldingRow,
    SecForm13fOtherManagerRow,
    SecForm13fPeriodRequest,
    SecForm13fPeriodResult,
    SecForm13fSubmissionRow,
    classify_form13f_value_unit,
)
from .endpoints import SecEmptyPolicy
from .errors import CoverageError, EmptyResponseError, SchemaMismatchError

REQUIRED_FORM13F_MEMBERS: tuple[str, ...] = (
    "SUBMISSION",
    "COVERPAGE",
    "SUMMARYPAGE",
    "OTHERMANAGER",
    "INFOTABLE",
)

REQUIRED_FORM13F_COLUMNS: dict[str, tuple[str, ...]] = {
    "SUBMISSION": (
        "ACCESSION_NUMBER",
        "FILING_DATE",
        "SUBMISSIONTYPE",
        "CIK",
        "PERIODOFREPORT",
    ),
    "COVERPAGE": (
        "ACCESSION_NUMBER",
        "REPORTCALENDARORQUARTER",
        "ISAMENDMENT",
        "AMENDMENTNO",
        "AMENDMENTTYPE",
        "CONFDENIEDEXPIRED",
        "DATEDENIEDEXPIRED",
        "DATEREPORTED",
        "FILINGMANAGER_NAME",
        "REPORTTYPE",
        "FORM13FFILENUMBER",
        "CRDNUMBER",
        "SECFILENUMBER",
    ),
    "SUMMARYPAGE": (
        "ACCESSION_NUMBER",
        "OTHERINCLUDEDMANAGERSCOUNT",
        "TABLEENTRYTOTAL",
        "TABLEVALUETOTAL",
        "ISCONFIDENTIALOMITTED",
    ),
    "OTHERMANAGER": (
        "ACCESSION_NUMBER",
        "OTHERMANAGER_SK",
        "CIK",
        "FORM13FFILENUMBER",
        "CRDNUMBER",
        "SECFILENUMBER",
        "NAME",
    ),
    "INFOTABLE": (
        "ACCESSION_NUMBER",
        "INFOTABLE_SK",
        "NAMEOFISSUER",
        "TITLEOFCLASS",
        "CUSIP",
        "FIGI",
        "VALUE",
        "SSHPRNAMT",
        "SSHPRNAMTTYPE",
        "PUTCALL",
        "INVESTMENTDISCRETION",
        "OTHERMANAGER",
        "VOTING_AUTH_SOLE",
        "VOTING_AUTH_SHARED",
        "VOTING_AUTH_NONE",
    ),
}


def _check_row_cap(count: int, max_rows: int) -> None:
    if count > max_rows:
        raise CoverageError("Form 13F selected output row limit exceeded")


def extract_form13f_from_zip_bytes(
    payload: bytes,
    request: SecForm13fPeriodRequest,
    *,
    observed_at: datetime,
    artifact_sha256: str = "",
    snapshot_ref: SnapshotRef | None = None,
    availability_policy: str = "observation-only",
    lag_days: int | None = None,
    limits: SecDeraZipLimits | None = None,
    max_selected_rows: int = DEFAULT_DERA_MAX_SELECTED_ROWS,
) -> SecForm13fPeriodResult:
    """Parse one SEC DERA Form 13F ZIP payload preserving native values and explicit units."""
    if max_selected_rows <= 0:
        raise ValueError("max_selected_rows must be positive")
    validate_dera_availability_policy(availability_policy, lag_days)
    active_limits = limits or SecDeraZipLimits()
    members = validate_dera_zip_bytes(
        payload, required_members=REQUIRED_FORM13F_MEMBERS, limits=active_limits
    )
    allowed_forms = set(request.forms)
    target_ciks = set(request.ciks) if request.ciks is not None else None

    scan_counts: dict[str, int] = {m: 0 for m in REQUIRED_FORM13F_MEMBERS}
    decomp_state: dict[str, int] = {"total_bytes": 0}
    total_selected = 0

    raw_subs: dict[str, dict[str, str]] = {}

    with zipfile.ZipFile(io.BytesIO(payload), "r") as zf:
        for row in iter_dera_tsv_member(
            zf,
            members["SUBMISSION"],
            required_columns=REQUIRED_FORM13F_COLUMNS["SUBMISSION"],
            limits=active_limits,
            decomp_state=decomp_state,
            scan_counts=scan_counts,
            table_key="SUBMISSION",
        ):
            sub_type = row["SUBMISSIONTYPE"].strip().upper()
            if sub_type not in allowed_forms:
                continue
            cik = parse_sec_cik_required(row["CIK"], "CIK")
            if target_ciks is not None and cik not in target_ciks:
                continue
            acc = parse_sec_accession(row["ACCESSION_NUMBER"])
            if acc in raw_subs:
                raise SchemaMismatchError(f"duplicate SUBMISSION accession: {acc}")
            total_selected += 1
            _check_row_cap(total_selected, max_selected_rows)
            raw_subs[acc] = {**row, "_CIK": cik, "_SUBMISSIONTYPE": sub_type}

        if not raw_subs and request.empty_policy is SecEmptyPolicy.REQUIRE_ROWS:
            raise EmptyResponseError("no matching Form 13F submissions in period")

        selected_accs = set(raw_subs)
        covers: dict[str, dict[str, str]] = {}
        for row in iter_dera_tsv_member(
            zf,
            members["COVERPAGE"],
            required_columns=REQUIRED_FORM13F_COLUMNS["COVERPAGE"],
            limits=active_limits,
            decomp_state=decomp_state,
            scan_counts=scan_counts,
            table_key="COVERPAGE",
            predicate=lambda r: r["ACCESSION_NUMBER"] in selected_accs,
        ):
            acc = parse_sec_accession(row["ACCESSION_NUMBER"])
            if acc in covers:
                raise SchemaMismatchError(f"duplicate COVERPAGE accession: {acc}")
            covers[acc] = row

        summaries: dict[str, dict[str, str]] = {}
        for row in iter_dera_tsv_member(
            zf,
            members["SUMMARYPAGE"],
            required_columns=REQUIRED_FORM13F_COLUMNS["SUMMARYPAGE"],
            limits=active_limits,
            decomp_state=decomp_state,
            scan_counts=scan_counts,
            table_key="SUMMARYPAGE",
            predicate=lambda r: r["ACCESSION_NUMBER"] in selected_accs,
        ):
            acc = parse_sec_accession(row["ACCESSION_NUMBER"])
            if acc in summaries:
                raise SchemaMismatchError(f"duplicate SUMMARYPAGE accession: {acc}")
            summaries[acc] = row

        sub_by_acc: dict[str, SecForm13fSubmissionRow] = {}
        for acc, srow in raw_subs.items():
            crow = covers.get(acc)
            if crow is None:
                raise SchemaMismatchError(f"missing COVERPAGE row for accession: {acc}")
            sum_row = summaries.get(acc)
            filing_date = parse_sec_date_required(srow["FILING_DATE"], "FILING_DATE")
            period_of_report = parse_sec_date_required(srow["PERIODOFREPORT"], "PERIODOFREPORT")
            report_cal = parse_sec_date_required(
                crow["REPORTCALENDARORQUARTER"], "REPORTCALENDARORQUARTER"
            )
            value_unit, value_scale = classify_form13f_value_unit(filing_date)
            avail = compute_dera_availability(
                filing_date, observed_at, policy=availability_policy, lag_days=lag_days
            )
            sub_type = srow["_SUBMISSIONTYPE"]
            cover_is_am = optional_str(crow["ISAMENDMENT"])
            cover_am_bool = cover_is_am is not None and cover_is_am.strip().upper() == "Y"
            header_am_bool = sub_type.endswith("/A")
            is_amendment = header_am_bool or cover_am_bool
            raw_am_type = optional_str(crow["AMENDMENTTYPE"])
            am_type = raw_am_type.strip().upper() if raw_am_type is not None else None
            flags = ["ACCEPTANCE_TIME_MISSING", f"VALUE_UNIT_{value_unit}"]
            if availability_policy == "filing-date-plus-lag":
                flags.extend(("DATE_ONLY_DISCLOSURE", "PIT_INFERRED"))
            if is_amendment:
                flags.append("AMENDMENT")
            if header_am_bool != cover_am_bool:
                flags.append("AMENDMENT_HEADER_COVER_MISMATCH")

            table_val_raw = (
                optional_str(sum_row["TABLEVALUETOTAL"]) if sum_row is not None else None
            )
            table_val_dec = parse_sec_decimal_optional(table_val_raw, "TABLEVALUETOTAL")
            sub_by_acc[acc] = SecForm13fSubmissionRow(
                accession_number=acc,
                cik=srow["_CIK"],
                filingmanager_name=optional_str(crow["FILINGMANAGER_NAME"]),
                submission_type=sub_type,
                cover_is_amendment=cover_is_am,
                is_amendment=is_amendment,
                amendment_no=parse_sec_int_optional(crow["AMENDMENTNO"], "AMENDMENTNO"),
                amendment_type=am_type,
                report_type=optional_str(crow["REPORTTYPE"]),
                period_of_report=period_of_report,
                report_calendar_or_quarter=report_cal,
                filing_date=filing_date,
                accepted_at=None,
                observed_at=observed_at.astimezone(UTC),
                availability_anchor=avail["availability_anchor"],
                availability_date=avail["availability_date"],
                availability_basis=avail["availability_basis"],
                availability_precision=avail["availability_precision"],
                availability_policy=avail["availability_policy"],
                availability_lag_days=avail["availability_lag_days"],
                other_included_managers_count=(
                    parse_sec_int_optional(
                        sum_row["OTHERINCLUDEDMANAGERSCOUNT"], "OTHERINCLUDEDMANAGERSCOUNT"
                    )
                    if sum_row is not None
                    else None
                ),
                table_entry_total=(
                    parse_sec_int_optional(sum_row["TABLEENTRYTOTAL"], "TABLEENTRYTOTAL")
                    if sum_row is not None
                    else None
                ),
                table_value_total=table_val_dec,
                table_value_total_native=table_val_raw,
                value_unit=value_unit,
                value_scale_to_usd=value_scale,
                is_confidential_omitted=(
                    parse_sec_bool_optional(
                        sum_row["ISCONFIDENTIALOMITTED"], "ISCONFIDENTIALOMITTED"
                    )
                    if sum_row is not None
                    else None
                ),
                conf_denied_expired=optional_str(crow["CONFDENIEDEXPIRED"]),
                date_denied_expired=parse_sec_date_optional(crow["DATEDENIEDEXPIRED"]),
                date_reported=parse_sec_date_optional(crow["DATEREPORTED"]),
                crd_number=optional_str(crow["CRDNUMBER"]),
                sec_file_number=optional_str(crow["SECFILENUMBER"]),
                form13f_file_number=optional_str(crow["FORM13FFILENUMBER"]),
                artifact_sha256=artifact_sha256,
                quality_flags=tuple(sorted(set(flags))),
            )

        other_managers: list[SecForm13fOtherManagerRow] = []
        seen_om: set[tuple[str, int]] = set()
        for row in iter_dera_tsv_member(
            zf,
            members["OTHERMANAGER"],
            required_columns=REQUIRED_FORM13F_COLUMNS["OTHERMANAGER"],
            limits=active_limits,
            decomp_state=decomp_state,
            scan_counts=scan_counts,
            table_key="OTHERMANAGER",
            predicate=lambda r: r["ACCESSION_NUMBER"] in selected_accs,
        ):
            acc = parse_sec_accession(row["ACCESSION_NUMBER"])
            sk = parse_sec_int_required(row["OTHERMANAGER_SK"], "OTHERMANAGER_SK")
            if (acc, sk) in seen_om:
                raise SchemaMismatchError(f"duplicate OTHERMANAGER key: {(acc, sk)}")
            seen_om.add((acc, sk))
            total_selected += 1
            _check_row_cap(total_selected, max_selected_rows)
            other_managers.append(
                SecForm13fOtherManagerRow(
                    accession_number=acc,
                    other_manager_sk=sk,
                    manager_cik=parse_sec_cik_optional(row["CIK"], "OTHERMANAGER.CIK"),
                    name=optional_str(row["NAME"]),
                    form13f_file_number=optional_str(row["FORM13FFILENUMBER"]),
                    crd_number=optional_str(row["CRDNUMBER"]),
                    sec_file_number=optional_str(row["SECFILENUMBER"]),
                    artifact_sha256=artifact_sha256,
                )
            )

        holdings: list[SecForm13fHoldingRow] = []
        seen_holdings: set[tuple[str, int]] = set()
        for row in iter_dera_tsv_member(
            zf,
            members["INFOTABLE"],
            required_columns=REQUIRED_FORM13F_COLUMNS["INFOTABLE"],
            limits=active_limits,
            decomp_state=decomp_state,
            scan_counts=scan_counts,
            table_key="INFOTABLE",
            predicate=lambda r: r["ACCESSION_NUMBER"] in selected_accs,
        ):
            acc = parse_sec_accession(row["ACCESSION_NUMBER"])
            sk = parse_sec_int_required(row["INFOTABLE_SK"], "INFOTABLE_SK")
            if (acc, sk) in seen_holdings:
                raise SchemaMismatchError(f"duplicate INFOTABLE key: {(acc, sk)}")
            seen_holdings.add((acc, sk))
            total_selected += 1
            _check_row_cap(total_selected, max_selected_rows)
            parent = sub_by_acc[acc]
            raw_value = optional_str(row["VALUE"])
            val_dec = parse_sec_decimal_optional(raw_value, "INFOTABLE.VALUE")
            if raw_value is None or val_dec is None:
                raise SchemaMismatchError(f"missing INFOTABLE.VALUE for {(acc, sk)}")
            raw_shares = optional_str(row["SSHPRNAMT"])
            shares_dec = parse_sec_decimal_optional(raw_shares, "INFOTABLE.SSHPRNAMT")
            if raw_shares is None or shares_dec is None:
                raise SchemaMismatchError(f"missing INFOTABLE.SSHPRNAMT for {(acc, sk)}")
            holdings.append(
                SecForm13fHoldingRow(
                    accession_number=acc,
                    infotable_sk=sk,
                    cik=parent.cik,
                    period_of_report=parent.period_of_report,
                    filing_date=parent.filing_date,
                    submission_type=parent.submission_type,
                    is_amendment=parent.is_amendment,
                    amendment_type=parent.amendment_type,
                    nameofissuer=optional_str(row["NAMEOFISSUER"]),
                    titleofclass=optional_str(row["TITLEOFCLASS"]),
                    cusip=optional_str(row["CUSIP"]),
                    figi=optional_str(row["FIGI"]),
                    value=val_dec,
                    value_native=raw_value,
                    value_unit=parent.value_unit,
                    value_scale_to_usd=parent.value_scale_to_usd,
                    sshprnamt=shares_dec,
                    sshprnamt_native=raw_shares,
                    sshprnamttype=optional_str(row["SSHPRNAMTTYPE"]),
                    putcall=optional_str(row["PUTCALL"]),
                    investment_discretion=optional_str(row["INVESTMENTDISCRETION"]),
                    other_manager=optional_str(row["OTHERMANAGER"]),
                    voting_auth_sole=parse_sec_int_optional(
                        row["VOTING_AUTH_SOLE"], "VOTING_AUTH_SOLE"
                    ),
                    voting_auth_shared=parse_sec_int_optional(
                        row["VOTING_AUTH_SHARED"], "VOTING_AUTH_SHARED"
                    ),
                    voting_auth_none=parse_sec_int_optional(
                        row["VOTING_AUTH_NONE"], "VOTING_AUTH_NONE"
                    ),
                    artifact_sha256=artifact_sha256,
                )
            )

    subs_sorted = tuple(sorted(sub_by_acc.values(), key=lambda r: r.accession_number))
    units_present = tuple(sorted({s.value_unit for s in subs_sorted}))
    qflags = sorted({f for s in subs_sorted for f in s.quality_flags})
    if len(units_present) > 1:
        qflags.append("MIXED_VALUE_UNITS_IN_ARCHIVE")
    if not subs_sorted:
        qflags.append("EMPTY_PERIOD")

    provenance = FetchProvenance.from_request(
        request.spec,
        retrieved_at=observed_at.astimezone(UTC),
        attempts=(),
        row_count=total_selected,
        columns=(),
        warnings=(),
        snapshot_identities=(artifact_sha256,) if artifact_sha256 else (),
        empty_disposition=(
            EmptyDisposition.ALLOWED_EMPTY if total_selected == 0 else EmptyDisposition.NOT_EMPTY
        ),
    )
    return SecForm13fPeriodResult(
        period_key=request.period_key,
        snapshot_ref=snapshot_ref,
        submissions=subs_sorted,
        holdings=tuple(sorted(holdings, key=lambda r: (r.accession_number, r.infotable_sk))),
        other_managers=tuple(
            sorted(other_managers, key=lambda r: (r.accession_number, r.other_manager_sk))
        ),
        member_row_counts=scan_counts,
        value_units_present=units_present,
        quality_flags=tuple(sorted(set(qflags))),
        provenance=provenance,
    )


__all__ = [
    "REQUIRED_FORM13F_COLUMNS",
    "REQUIRED_FORM13F_MEMBERS",
    "extract_form13f_from_zip_bytes",
]

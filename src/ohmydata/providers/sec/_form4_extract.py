"""Streaming extractor for SEC DERA Form 3/4/5 (Insider Transactions) bulk ZIPs."""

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
    parse_sec_cik_required,
    parse_sec_date_optional,
    parse_sec_date_required,
    validate_dera_availability_policy,
)
from ._form4_extract_tables import (
    check_form4_row_cap,
    extract_deriv_holdings,
    extract_deriv_transactions,
    extract_nonderiv_holdings,
    extract_nonderiv_transactions,
)
from ._form4_models import (
    SecForm4QuarterRequest,
    SecForm4QuarterResult,
    SecForm4ReportingOwnerRow,
    SecForm4SubmissionRow,
    parse_rptowner_relationship,
)
from .endpoints import SecEmptyPolicy
from .errors import EmptyResponseError, SchemaMismatchError

REQUIRED_FORM4_MEMBERS: tuple[str, ...] = (
    "SUBMISSION",
    "REPORTINGOWNER",
    "NONDERIV_TRANS",
    "NONDERIV_HOLDING",
    "DERIV_TRANS",
    "DERIV_HOLDING",
)

REQUIRED_FORM4_COLUMNS: dict[str, tuple[str, ...]] = {
    "SUBMISSION": (
        "ACCESSION_NUMBER",
        "FILING_DATE",
        "PERIOD_OF_REPORT",
        "DATE_OF_ORIG_SUB",
        "NO_SECURITIES_OWNED",
        "NOT_SUBJECT_SEC16",
        "FORM3_HOLDINGS_REPORTED",
        "FORM4_TRANS_REPORTED",
        "DOCUMENT_TYPE",
        "ISSUERCIK",
        "ISSUERNAME",
        "ISSUERTRADINGSYMBOL",
        "REMARKS",
    ),
    "REPORTINGOWNER": (
        "ACCESSION_NUMBER",
        "RPTOWNERCIK",
        "RPTOWNERNAME",
        "RPTOWNER_RELATIONSHIP",
        "RPTOWNER_TITLE",
        "RPTOWNER_TXT",
        "RPTOWNER_CITY",
        "RPTOWNER_STATE",
        "RPTOWNER_ZIPCODE",
        "FILE_NUMBER",
    ),
    "NONDERIV_TRANS": (
        "ACCESSION_NUMBER",
        "NONDERIV_TRANS_SK",
        "SECURITY_TITLE",
        "TRANS_DATE",
        "DEEMED_EXECUTION_DATE",
        "TRANS_FORM_TYPE",
        "TRANS_CODE",
        "EQUITY_SWAP_INVOLVED",
        "TRANS_TIMELINESS",
        "TRANS_SHARES",
        "TRANS_PRICEPERSHARE",
        "TRANS_ACQUIRED_DISP_CD",
        "SHRS_OWND_FOLWNG_TRANS",
        "VALU_OWND_FOLWNG_TRANS",
        "DIRECT_INDIRECT_OWNERSHIP",
        "NATURE_OF_OWNERSHIP",
    ),
    "NONDERIV_HOLDING": (
        "ACCESSION_NUMBER",
        "NONDERIV_HOLDING_SK",
        "SECURITY_TITLE",
        "TRANS_FORM_TYPE",
        "SHRS_OWND_FOLWNG_TRANS",
        "VALU_OWND_FOLWNG_TRANS",
        "DIRECT_INDIRECT_OWNERSHIP",
        "NATURE_OF_OWNERSHIP",
    ),
    "DERIV_TRANS": (
        "ACCESSION_NUMBER",
        "DERIV_TRANS_SK",
        "SECURITY_TITLE",
        "CONV_EXERCISE_PRICE",
        "TRANS_DATE",
        "DEEMED_EXECUTION_DATE",
        "TRANS_FORM_TYPE",
        "TRANS_CODE",
        "EQUITY_SWAP_INVOLVED",
        "TRANS_TIMELINESS",
        "TRANS_SHARES",
        "TRANS_TOTAL_VALUE",
        "TRANS_PRICEPERSHARE",
        "TRANS_ACQUIRED_DISP_CD",
        "EXPIRATION_DATE",
        "UNDLYNG_SEC_TITLE",
        "UNDLYNG_SEC_SHARES",
        "UNDLYNG_SEC_VALUE",
        "SHRS_OWND_FOLWNG_TRANS",
        "VALU_OWND_FOLWNG_TRANS",
        "DIRECT_INDIRECT_OWNERSHIP",
        "NATURE_OF_OWNERSHIP",
    ),
    "DERIV_HOLDING": (
        "ACCESSION_NUMBER",
        "DERIV_HOLDING_SK",
        "SECURITY_TITLE",
        "CONV_EXERCISE_PRICE",
        "TRANS_FORM_TYPE",
        "EXERCISE_DATE",
        "EXPIRATION_DATE",
        "UNDLYNG_SEC_TITLE",
        "UNDLYNG_SEC_SHARES",
        "UNDLYNG_SEC_VALUE",
        "SHRS_OWND_FOLWNG_TRANS",
        "VALU_OWND_FOLWNG_TRANS",
        "DIRECT_INDIRECT_OWNERSHIP",
        "NATURE_OF_OWNERSHIP",
    ),
}


def extract_form4_from_zip_bytes(
    payload: bytes,
    request: SecForm4QuarterRequest,
    *,
    observed_at: datetime,
    artifact_sha256: str = "",
    snapshot_ref: SnapshotRef | None = None,
    availability_policy: str = "observation-only",
    lag_days: int | None = None,
    limits: SecDeraZipLimits | None = None,
    max_selected_rows: int = DEFAULT_DERA_MAX_SELECTED_ROWS,
) -> SecForm4QuarterResult:
    """Parse one SEC DERA Form 3/4/5 ZIP payload into typed insider rows."""
    if max_selected_rows <= 0:
        raise ValueError("max_selected_rows must be positive")
    validate_dera_availability_policy(availability_policy, lag_days)
    active_limits = limits or SecDeraZipLimits()
    members = validate_dera_zip_bytes(
        payload, required_members=REQUIRED_FORM4_MEMBERS, limits=active_limits
    )
    allowed_forms = set(request.forms)
    target_ciks = set(request.ciks) if request.ciks is not None else None

    scan_counts: dict[str, int] = {m: 0 for m in REQUIRED_FORM4_MEMBERS}
    decomp_state: dict[str, int] = {"total_bytes": 0}
    counter = [0]

    sub_by_acc: dict[str, SecForm4SubmissionRow] = {}
    has_aff10b5one = False

    def _on_sub_header(cols: tuple[str, ...]) -> None:
        nonlocal has_aff10b5one
        has_aff10b5one = "AFF10B5ONE" in cols

    with zipfile.ZipFile(io.BytesIO(payload), "r") as zf:
        for row in iter_dera_tsv_member(
            zf,
            members["SUBMISSION"],
            required_columns=REQUIRED_FORM4_COLUMNS["SUBMISSION"],
            limits=active_limits,
            decomp_state=decomp_state,
            scan_counts=scan_counts,
            table_key="SUBMISSION",
            header_validator=_on_sub_header,
        ):
            doc_type = row["DOCUMENT_TYPE"].strip().upper()
            if doc_type not in allowed_forms:
                continue
            issuer_cik = parse_sec_cik_required(row["ISSUERCIK"], "ISSUERCIK")
            if target_ciks is not None and issuer_cik not in target_ciks:
                continue
            acc = parse_sec_accession(row["ACCESSION_NUMBER"])
            if acc in sub_by_acc:
                raise SchemaMismatchError(f"duplicate SUBMISSION accession: {acc}")
            counter[0] += 1
            check_form4_row_cap(counter[0], max_selected_rows)
            filing_date = parse_sec_date_required(row["FILING_DATE"], "FILING_DATE")
            period_of_report = parse_sec_date_required(row["PERIOD_OF_REPORT"], "PERIOD_OF_REPORT")
            avail = compute_dera_availability(
                filing_date, observed_at, policy=availability_policy, lag_days=lag_days
            )
            is_amendment = doc_type.endswith("/A")
            flags = ["ACCEPTANCE_TIME_MISSING"]
            if availability_policy == "filing-date-plus-lag":
                flags.extend(("DATE_ONLY_DISCLOSURE", "PIT_INFERRED"))
            if is_amendment:
                flags.append("AMENDMENT")
            sub_by_acc[acc] = SecForm4SubmissionRow(
                accession_number=acc,
                issuer_cik=issuer_cik,
                issuer_name=optional_str(row["ISSUERNAME"]),
                issuer_trading_symbol=optional_str(row["ISSUERTRADINGSYMBOL"]),
                document_type=doc_type,
                is_amendment=is_amendment,
                filing_date=filing_date,
                period_of_report=period_of_report,
                date_of_orig_sub=parse_sec_date_optional(row["DATE_OF_ORIG_SUB"]),
                accepted_at=None,
                observed_at=observed_at.astimezone(UTC),
                availability_anchor=avail["availability_anchor"],
                availability_date=avail["availability_date"],
                availability_basis=avail["availability_basis"],
                availability_precision=avail["availability_precision"],
                availability_policy=avail["availability_policy"],
                availability_lag_days=avail["availability_lag_days"],
                no_securities_owned=parse_sec_bool_optional(
                    row["NO_SECURITIES_OWNED"], "NO_SECURITIES_OWNED"
                ),
                not_subject_sec16=parse_sec_bool_optional(
                    row["NOT_SUBJECT_SEC16"], "NOT_SUBJECT_SEC16"
                ),
                form3_holdings_reported=parse_sec_bool_optional(
                    row["FORM3_HOLDINGS_REPORTED"], "FORM3_HOLDINGS_REPORTED"
                ),
                form4_trans_reported=parse_sec_bool_optional(
                    row["FORM4_TRANS_REPORTED"], "FORM4_TRANS_REPORTED"
                ),
                aff10b5one=(
                    parse_sec_bool_optional(row["AFF10B5ONE"], "AFF10B5ONE")
                    if "AFF10B5ONE" in row
                    else None
                ),
                remarks=optional_str(row["REMARKS"]),
                artifact_sha256=artifact_sha256,
                quality_flags=tuple(sorted(set(flags))),
            )

        if not sub_by_acc and request.empty_policy is SecEmptyPolicy.REQUIRE_ROWS:
            raise EmptyResponseError("no matching Form 4 submissions in quarter")

        selected_accs = set(sub_by_acc)
        owners: list[SecForm4ReportingOwnerRow] = []
        seen_owners: set[tuple[str, str]] = set()
        for row in iter_dera_tsv_member(
            zf,
            members["REPORTINGOWNER"],
            required_columns=REQUIRED_FORM4_COLUMNS["REPORTINGOWNER"],
            limits=active_limits,
            decomp_state=decomp_state,
            scan_counts=scan_counts,
            table_key="REPORTINGOWNER",
            predicate=lambda r: r["ACCESSION_NUMBER"] in selected_accs,
        ):
            acc = parse_sec_accession(row["ACCESSION_NUMBER"])
            owner_cik = parse_sec_cik_required(row["RPTOWNERCIK"], "RPTOWNERCIK")
            if (acc, owner_cik) in seen_owners:
                raise SchemaMismatchError(f"duplicate REPORTINGOWNER key: {(acc, owner_cik)}")
            seen_owners.add((acc, owner_cik))
            counter[0] += 1
            check_form4_row_cap(counter[0], max_selected_rows)
            parent = sub_by_acc[acc]
            raw_rel = optional_str(row["RPTOWNER_RELATIONSHIP"])
            is_dir, is_off, is_ten, is_oth = parse_rptowner_relationship(raw_rel)
            owners.append(
                SecForm4ReportingOwnerRow(
                    accession_number=acc,
                    rptowner_cik=owner_cik,
                    issuer_cik=parent.issuer_cik,
                    filing_date=parent.filing_date,
                    document_type=parent.document_type,
                    is_amendment=parent.is_amendment,
                    rptowner_name=optional_str(row["RPTOWNERNAME"]),
                    rptowner_relationship=raw_rel,
                    is_director=is_dir,
                    is_officer=is_off,
                    is_ten_percent_owner=is_ten,
                    is_other=is_oth,
                    rptowner_title=optional_str(row["RPTOWNER_TITLE"]),
                    rptowner_txt=optional_str(row["RPTOWNER_TXT"]),
                    rptowner_city=optional_str(row["RPTOWNER_CITY"]),
                    rptowner_state=optional_str(row["RPTOWNER_STATE"]),
                    rptowner_zipcode=optional_str(row["RPTOWNER_ZIPCODE"]),
                    file_number=optional_str(row["FILE_NUMBER"]),
                    artifact_sha256=artifact_sha256,
                )
            )

        common_kw = {
            "sub_by_acc": sub_by_acc,
            "artifact_sha256": artifact_sha256,
            "limits": active_limits,
            "decomp_state": decomp_state,
            "scan_counts": scan_counts,
            "counter": counter,
            "max_selected_rows": max_selected_rows,
        }
        nd_trans = extract_nonderiv_transactions(
            zf,
            members["NONDERIV_TRANS"],
            required_columns=REQUIRED_FORM4_COLUMNS["NONDERIV_TRANS"],
            **common_kw,
        )
        nd_hold = extract_nonderiv_holdings(
            zf,
            members["NONDERIV_HOLDING"],
            required_columns=REQUIRED_FORM4_COLUMNS["NONDERIV_HOLDING"],
            **common_kw,
        )
        d_trans = extract_deriv_transactions(
            zf,
            members["DERIV_TRANS"],
            required_columns=REQUIRED_FORM4_COLUMNS["DERIV_TRANS"],
            **common_kw,
        )
        d_hold = extract_deriv_holdings(
            zf,
            members["DERIV_HOLDING"],
            required_columns=REQUIRED_FORM4_COLUMNS["DERIV_HOLDING"],
            **common_kw,
        )

    subs_sorted = tuple(sorted(sub_by_acc.values(), key=lambda r: r.accession_number))
    qflags = sorted({f for s in subs_sorted for f in s.quality_flags})
    if not subs_sorted:
        qflags.append("EMPTY_PERIOD")
    provenance = FetchProvenance.from_request(
        request.spec,
        retrieved_at=observed_at.astimezone(UTC),
        attempts=(),
        row_count=counter[0],
        columns=(),
        warnings=(),
        snapshot_identities=(artifact_sha256,) if artifact_sha256 else (),
        empty_disposition=(
            EmptyDisposition.ALLOWED_EMPTY if counter[0] == 0 else EmptyDisposition.NOT_EMPTY
        ),
    )
    return SecForm4QuarterResult(
        period_key=request.period_key,
        snapshot_ref=snapshot_ref,
        submissions=subs_sorted,
        reporting_owners=tuple(sorted(owners, key=lambda r: (r.accession_number, r.rptowner_cik))),
        nonderiv_transactions=nd_trans,
        nonderiv_holdings=nd_hold,
        deriv_transactions=d_trans,
        deriv_holdings=d_hold,
        member_row_counts=scan_counts,
        quality_flags=tuple(sorted(set(qflags))),
        provenance=provenance,
        has_aff10b5one_column=has_aff10b5one,
    )


__all__ = [
    "REQUIRED_FORM4_COLUMNS",
    "REQUIRED_FORM4_MEMBERS",
    "extract_form4_from_zip_bytes",
]

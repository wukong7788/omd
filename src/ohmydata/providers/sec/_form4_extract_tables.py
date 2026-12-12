"""Child transaction and holding table extractors for SEC DERA Form 3/4/5 ZIPs."""

from __future__ import annotations

import zipfile
from collections.abc import Callable, Iterator
from typing import Any

from ._dera_common import SecDeraZipLimits
from ._dera_parse import (
    iter_dera_tsv_member,
    optional_str,
    parse_sec_accession,
    parse_sec_bool_optional,
    parse_sec_date_optional,
    parse_sec_decimal_optional,
    parse_sec_int_required,
)
from ._form4_models import (
    SecForm4DerivHoldingRow,
    SecForm4DerivTransRow,
    SecForm4NonDerivHoldingRow,
    SecForm4NonDerivTransRow,
    SecForm4SubmissionRow,
)
from .errors import CoverageError, SchemaMismatchError


def check_form4_row_cap(count: int, max_rows: int) -> None:
    if count > max_rows:
        raise CoverageError("Form 4 selected output row limit exceeded")


def _iter_child_rows(
    zf: zipfile.ZipFile,
    member_path: str,
    *,
    required_columns: tuple[str, ...],
    sk_column: str,
    table_key: str,
    sub_by_acc: dict[str, SecForm4SubmissionRow],
    limits: SecDeraZipLimits,
    decomp_state: dict[str, int],
    scan_counts: dict[str, int],
    counter: list[int],
    max_selected_rows: int,
    header_validator: Callable[[tuple[str, ...]], None] | None = None,
) -> Iterator[tuple[str, int, SecForm4SubmissionRow, dict[str, str]]]:
    selected_accs = set(sub_by_acc)
    seen: set[tuple[str, int]] = set()
    for row in iter_dera_tsv_member(
        zf,
        member_path,
        required_columns=required_columns,
        limits=limits,
        decomp_state=decomp_state,
        scan_counts=scan_counts,
        table_key=table_key,
        predicate=lambda r: r["ACCESSION_NUMBER"] in selected_accs,
        header_validator=header_validator,
    ):
        acc = parse_sec_accession(row["ACCESSION_NUMBER"])
        sk = parse_sec_int_required(row[sk_column], sk_column)
        if (acc, sk) in seen:
            raise SchemaMismatchError(f"duplicate {table_key} key: {(acc, sk)}")
        seen.add((acc, sk))
        counter[0] += 1
        check_form4_row_cap(counter[0], max_selected_rows)
        yield acc, sk, sub_by_acc[acc], row


def extract_nonderiv_transactions(
    zf: zipfile.ZipFile,
    member_path: str,
    *,
    required_columns: tuple[str, ...],
    sub_by_acc: dict[str, SecForm4SubmissionRow],
    artifact_sha256: str,
    limits: SecDeraZipLimits,
    decomp_state: dict[str, int],
    scan_counts: dict[str, int],
    counter: list[int],
    max_selected_rows: int,
) -> tuple[SecForm4NonDerivTransRow, ...]:
    rows: list[SecForm4NonDerivTransRow] = []
    for acc, sk, parent, row in _iter_child_rows(
        zf,
        member_path,
        required_columns=required_columns,
        sk_column="NONDERIV_TRANS_SK",
        table_key="NONDERIV_TRANS",
        sub_by_acc=sub_by_acc,
        limits=limits,
        decomp_state=decomp_state,
        scan_counts=scan_counts,
        counter=counter,
        max_selected_rows=max_selected_rows,
    ):
        rows.append(
            SecForm4NonDerivTransRow(
                accession_number=acc,
                nonderiv_trans_sk=sk,
                issuer_cik=parent.issuer_cik,
                filing_date=parent.filing_date,
                period_of_report=parent.period_of_report,
                document_type=parent.document_type,
                is_amendment=parent.is_amendment,
                security_title=optional_str(row["SECURITY_TITLE"]),
                trans_date=parse_sec_date_optional(row["TRANS_DATE"]),
                deemed_execution_date=parse_sec_date_optional(row["DEEMED_EXECUTION_DATE"]),
                trans_form_type=optional_str(row["TRANS_FORM_TYPE"]),
                trans_code=optional_str(row["TRANS_CODE"]),
                equity_swap_involved=parse_sec_bool_optional(
                    row["EQUITY_SWAP_INVOLVED"], "EQUITY_SWAP_INVOLVED"
                ),
                trans_timeliness=optional_str(row["TRANS_TIMELINESS"]),
                trans_shares=parse_sec_decimal_optional(row["TRANS_SHARES"], "TRANS_SHARES"),
                trans_shares_native=optional_str(row["TRANS_SHARES"]),
                trans_pricepershare=parse_sec_decimal_optional(
                    row["TRANS_PRICEPERSHARE"], "TRANS_PRICEPERSHARE"
                ),
                trans_pricepershare_native=optional_str(row["TRANS_PRICEPERSHARE"]),
                trans_acquired_disp_cd=optional_str(row["TRANS_ACQUIRED_DISP_CD"]),
                shrs_ownd_folwng_trans=parse_sec_decimal_optional(
                    row["SHRS_OWND_FOLWNG_TRANS"], "SHRS_OWND_FOLWNG_TRANS"
                ),
                shrs_ownd_folwng_trans_native=optional_str(row["SHRS_OWND_FOLWNG_TRANS"]),
                valu_ownd_folwng_trans=parse_sec_decimal_optional(
                    row["VALU_OWND_FOLWNG_TRANS"], "VALU_OWND_FOLWNG_TRANS"
                ),
                valu_ownd_folwng_trans_native=optional_str(row["VALU_OWND_FOLWNG_TRANS"]),
                direct_indirect_ownership=optional_str(row["DIRECT_INDIRECT_OWNERSHIP"]),
                nature_of_ownership=optional_str(row["NATURE_OF_OWNERSHIP"]),
                artifact_sha256=artifact_sha256,
            )
        )
    return tuple(sorted(rows, key=lambda r: (r.accession_number, r.nonderiv_trans_sk)))


def extract_nonderiv_holdings(
    zf: zipfile.ZipFile,
    member_path: str,
    *,
    required_columns: tuple[str, ...],
    sub_by_acc: dict[str, SecForm4SubmissionRow],
    artifact_sha256: str,
    limits: SecDeraZipLimits,
    decomp_state: dict[str, int],
    scan_counts: dict[str, int],
    counter: list[int],
    max_selected_rows: int,
) -> tuple[SecForm4NonDerivHoldingRow, ...]:
    rows: list[SecForm4NonDerivHoldingRow] = []
    for acc, sk, parent, row in _iter_child_rows(
        zf,
        member_path,
        required_columns=required_columns,
        sk_column="NONDERIV_HOLDING_SK",
        table_key="NONDERIV_HOLDING",
        sub_by_acc=sub_by_acc,
        limits=limits,
        decomp_state=decomp_state,
        scan_counts=scan_counts,
        counter=counter,
        max_selected_rows=max_selected_rows,
    ):
        rows.append(
            SecForm4NonDerivHoldingRow(
                accession_number=acc,
                nonderiv_holding_sk=sk,
                issuer_cik=parent.issuer_cik,
                filing_date=parent.filing_date,
                period_of_report=parent.period_of_report,
                document_type=parent.document_type,
                is_amendment=parent.is_amendment,
                security_title=optional_str(row["SECURITY_TITLE"]),
                trans_form_type=optional_str(row["TRANS_FORM_TYPE"]),
                shrs_ownd_folwng_trans=parse_sec_decimal_optional(
                    row["SHRS_OWND_FOLWNG_TRANS"], "SHRS_OWND_FOLWNG_TRANS"
                ),
                shrs_ownd_folwng_trans_native=optional_str(row["SHRS_OWND_FOLWNG_TRANS"]),
                valu_ownd_folwng_trans=parse_sec_decimal_optional(
                    row["VALU_OWND_FOLWNG_TRANS"], "VALU_OWND_FOLWNG_TRANS"
                ),
                valu_ownd_folwng_trans_native=optional_str(row["VALU_OWND_FOLWNG_TRANS"]),
                direct_indirect_ownership=optional_str(row["DIRECT_INDIRECT_OWNERSHIP"]),
                nature_of_ownership=optional_str(row["NATURE_OF_OWNERSHIP"]),
                artifact_sha256=artifact_sha256,
            )
        )
    return tuple(sorted(rows, key=lambda r: (r.accession_number, r.nonderiv_holding_sk)))


def _common_deriv_fields(row: dict[str, str], *, is_trans: bool) -> dict[str, Any]:
    ex_col = "EXCERCISE_DATE" if is_trans and "EXCERCISE_DATE" in row else "EXERCISE_DATE"
    return {
        "security_title": optional_str(row["SECURITY_TITLE"]),
        "conv_exercise_price": parse_sec_decimal_optional(
            row["CONV_EXERCISE_PRICE"], "CONV_EXERCISE_PRICE"
        ),
        "conv_exercise_price_native": optional_str(row["CONV_EXERCISE_PRICE"]),
        "trans_form_type": optional_str(row["TRANS_FORM_TYPE"]),
        "exercise_date": parse_sec_date_optional(row.get(ex_col)),
        "expiration_date": parse_sec_date_optional(row["EXPIRATION_DATE"]),
        "undlyng_sec_title": optional_str(row["UNDLYNG_SEC_TITLE"]),
        "undlyng_sec_shares": parse_sec_decimal_optional(
            row["UNDLYNG_SEC_SHARES"], "UNDLYNG_SEC_SHARES"
        ),
        "undlyng_sec_shares_native": optional_str(row["UNDLYNG_SEC_SHARES"]),
        "undlyng_sec_value": parse_sec_decimal_optional(
            row["UNDLYNG_SEC_VALUE"], "UNDLYNG_SEC_VALUE"
        ),
        "undlyng_sec_value_native": optional_str(row["UNDLYNG_SEC_VALUE"]),
        "shrs_ownd_folwng_trans": parse_sec_decimal_optional(
            row["SHRS_OWND_FOLWNG_TRANS"], "SHRS_OWND_FOLWNG_TRANS"
        ),
        "shrs_ownd_folwng_trans_native": optional_str(row["SHRS_OWND_FOLWNG_TRANS"]),
        "valu_ownd_folwng_trans": parse_sec_decimal_optional(
            row["VALU_OWND_FOLWNG_TRANS"], "VALU_OWND_FOLWNG_TRANS"
        ),
        "valu_ownd_folwng_trans_native": optional_str(row["VALU_OWND_FOLWNG_TRANS"]),
        "direct_indirect_ownership": optional_str(row["DIRECT_INDIRECT_OWNERSHIP"]),
        "nature_of_ownership": optional_str(row["NATURE_OF_OWNERSHIP"]),
    }


def extract_deriv_transactions(
    zf: zipfile.ZipFile,
    member_path: str,
    *,
    required_columns: tuple[str, ...],
    sub_by_acc: dict[str, SecForm4SubmissionRow],
    artifact_sha256: str,
    limits: SecDeraZipLimits,
    decomp_state: dict[str, int],
    scan_counts: dict[str, int],
    counter: list[int],
    max_selected_rows: int,
) -> tuple[SecForm4DerivTransRow, ...]:
    rows: list[SecForm4DerivTransRow] = []

    def _validate_deriv_trans_header(cols: tuple[str, ...]) -> None:
        if "EXCERCISE_DATE" not in cols and "EXERCISE_DATE" not in cols:
            raise SchemaMismatchError("missing EXCERCISE_DATE/EXERCISE_DATE in DERIV_TRANS")

    for acc, sk, parent, row in _iter_child_rows(
        zf,
        member_path,
        required_columns=required_columns,
        sk_column="DERIV_TRANS_SK",
        table_key="DERIV_TRANS",
        sub_by_acc=sub_by_acc,
        limits=limits,
        decomp_state=decomp_state,
        scan_counts=scan_counts,
        counter=counter,
        max_selected_rows=max_selected_rows,
        header_validator=_validate_deriv_trans_header,
    ):
        rows.append(
            SecForm4DerivTransRow(
                accession_number=acc,
                deriv_trans_sk=sk,
                issuer_cik=parent.issuer_cik,
                filing_date=parent.filing_date,
                period_of_report=parent.period_of_report,
                document_type=parent.document_type,
                is_amendment=parent.is_amendment,
                trans_date=parse_sec_date_optional(row["TRANS_DATE"]),
                deemed_execution_date=parse_sec_date_optional(row["DEEMED_EXECUTION_DATE"]),
                trans_code=optional_str(row["TRANS_CODE"]),
                equity_swap_involved=parse_sec_bool_optional(
                    row["EQUITY_SWAP_INVOLVED"], "EQUITY_SWAP_INVOLVED"
                ),
                trans_timeliness=optional_str(row["TRANS_TIMELINESS"]),
                trans_shares=parse_sec_decimal_optional(row["TRANS_SHARES"], "TRANS_SHARES"),
                trans_shares_native=optional_str(row["TRANS_SHARES"]),
                trans_total_value=parse_sec_decimal_optional(
                    row["TRANS_TOTAL_VALUE"], "TRANS_TOTAL_VALUE"
                ),
                trans_total_value_native=optional_str(row["TRANS_TOTAL_VALUE"]),
                trans_pricepershare=parse_sec_decimal_optional(
                    row["TRANS_PRICEPERSHARE"], "TRANS_PRICEPERSHARE"
                ),
                trans_pricepershare_native=optional_str(row["TRANS_PRICEPERSHARE"]),
                trans_acquired_disp_cd=optional_str(row["TRANS_ACQUIRED_DISP_CD"]),
                artifact_sha256=artifact_sha256,
                **_common_deriv_fields(row, is_trans=True),
            )
        )
    return tuple(sorted(rows, key=lambda r: (r.accession_number, r.deriv_trans_sk)))


def extract_deriv_holdings(
    zf: zipfile.ZipFile,
    member_path: str,
    *,
    required_columns: tuple[str, ...],
    sub_by_acc: dict[str, SecForm4SubmissionRow],
    artifact_sha256: str,
    limits: SecDeraZipLimits,
    decomp_state: dict[str, int],
    scan_counts: dict[str, int],
    counter: list[int],
    max_selected_rows: int,
) -> tuple[SecForm4DerivHoldingRow, ...]:
    rows: list[SecForm4DerivHoldingRow] = []
    for acc, sk, parent, row in _iter_child_rows(
        zf,
        member_path,
        required_columns=required_columns,
        sk_column="DERIV_HOLDING_SK",
        table_key="DERIV_HOLDING",
        sub_by_acc=sub_by_acc,
        limits=limits,
        decomp_state=decomp_state,
        scan_counts=scan_counts,
        counter=counter,
        max_selected_rows=max_selected_rows,
    ):
        rows.append(
            SecForm4DerivHoldingRow(
                accession_number=acc,
                deriv_holding_sk=sk,
                issuer_cik=parent.issuer_cik,
                filing_date=parent.filing_date,
                period_of_report=parent.period_of_report,
                document_type=parent.document_type,
                is_amendment=parent.is_amendment,
                artifact_sha256=artifact_sha256,
                **_common_deriv_fields(row, is_trans=False),
            )
        )
    return tuple(sorted(rows, key=lambda r: (r.accession_number, r.deriv_holding_sk)))


__all__ = [
    "check_form4_row_cap",
    "extract_deriv_holdings",
    "extract_deriv_transactions",
    "extract_nonderiv_holdings",
    "extract_nonderiv_transactions",
]

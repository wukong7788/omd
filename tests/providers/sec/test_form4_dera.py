"""Offline synthetic tests for SEC DERA Form 4 bulk ZIP ingestion and CLI."""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.request
import zipfile
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq
import pytest

from ohmydata.cli import main as omd_main
from ohmydata.core import EmptyDisposition, SnapshotIntegrityError, SnapshotStore
from ohmydata.providers.sec import (
    DEFAULT_FORM4_FORMS,
    FORM4_DATASET_SCHEMA,
    BulkZipBombError,
    BulkZipSecurityError,
    Form4Quarter,
    SecDeraOutcomeStatus,
    SecDeraZipLimits,
    SecEmptyPolicy,
    SecForm4Batch,
    SecForm4QuarterRequest,
    SecHttpClient,
    extract_form4_from_zip_bytes,
    form4_quarter_range,
    latest_completed_form4_quarter,
    parse_rptowner_relationship,
    validate_form4_catalog,
    validate_form4_partition,
    write_form4_partition,
)
from ohmydata.providers.sec import cli as sec_cli
from ohmydata.providers.sec.errors import CoverageError, EmptyResponseError, SchemaMismatchError

_FAKE_UA = "SyntheticResearch/1.0 (contact@example.com)"
_OBS_TIME = datetime(2026, 10, 5, 12, 0, tzinfo=UTC)

_SUB_COLS = (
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
)
_OWN_COLS = (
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
)
_ND_TRANS_COLS = (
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
)
_ND_HOLD_COLS = (
    "ACCESSION_NUMBER",
    "NONDERIV_HOLDING_SK",
    "SECURITY_TITLE",
    "TRANS_FORM_TYPE",
    "SHRS_OWND_FOLWNG_TRANS",
    "VALU_OWND_FOLWNG_TRANS",
    "DIRECT_INDIRECT_OWNERSHIP",
    "NATURE_OF_OWNERSHIP",
)
_D_TRANS_COLS = (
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
    "EXCERCISE_DATE",
    "EXPIRATION_DATE",
    "UNDLYNG_SEC_TITLE",
    "UNDLYNG_SEC_SHARES",
    "UNDLYNG_SEC_VALUE",
    "SHRS_OWND_FOLWNG_TRANS",
    "VALU_OWND_FOLWNG_TRANS",
    "DIRECT_INDIRECT_OWNERSHIP",
    "NATURE_OF_OWNERSHIP",
)
_D_HOLD_COLS = (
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
)


def _tsv(cols: tuple[str, ...], rows: list[tuple[str, ...]]) -> str:
    lines = ["\t".join(cols)]
    lines.extend("\t".join(r) for r in rows)
    return "\n".join(lines) + "\n"


def _build_zip(members: dict[str, bytes | str], *, compress: int = zipfile.ZIP_DEFLATED) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=compress) as zf:
        for name, data in members.items():
            raw = data.encode("utf-8") if isinstance(data, str) else data
            zf.writestr(name, raw)
    return buf.getvalue()


def _synthetic_form4_zip(
    *,
    include_aff10b5one: bool = True,
    use_deriv_trans_typo: bool = True,
) -> bytes:
    sub_cols = _SUB_COLS + (("AFF10B5ONE",) if include_aff10b5one else ())
    sub_rows = [
        (
            "0000123456-26-000001",
            "02-JUL-2026",
            "30-JUN-2026",
            "",
            "0",
            "0",
            "",
            "",
            "4",
            "123456",
            "Synthetic Holdings Corp",
            "SYNH",
            "Regular insider sale under plan",
        )
        + (("1",) if include_aff10b5one else ()),
        (
            "0000123456-26-000002",
            "05-JUL-2026",
            "30-JUN-2026",
            "02-JUL-2026",
            "false",
            "",
            "",
            "1",
            "4/A",
            "0000123456",
            "Synthetic Holdings Corp",
            "SYNH",
            "Amended price footnote",
        )
        + (("",) if include_aff10b5one else ()),
        (
            "0000999999-26-000003",
            "06-JUL-2026",
            "01-JUL-2026",
            "",
            "0",
            "0",
            "1",
            "",
            "3",
            "999999",
            "Other Synthetic Co",
            "OTHR",
            "Initial filing",
        )
        + (("0",) if include_aff10b5one else ()),
    ]
    own_rows = [
        (
            "0000123456-26-000001",
            "777001",
            "Alpha Insider",
            "OfficerOther",
            "Chief Financial Officer",
            "Executive",
            "New York",
            "NY",
            "10001",
            "001-00001",
        ),
        (
            "0000123456-26-000001",
            "0000777002",
            "Beta Fund LP",
            "Director,TenPercentOwner",
            "",
            "",
            "Boston",
            "MA",
            "02110",
            "001-00001",
        ),
        (
            "0000123456-26-000002",
            "777001",
            "Alpha Insider",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
        ),
        (
            "0000999999-26-000003",
            "888001",
            "Gamma Holder",
            "Director",
            "",
            "",
            "",
            "",
            "",
            "",
        ),
    ]
    nd_trans_rows = [
        (
            "0000123456-26-000001",
            "1",
            "Common Stock",
            "30-JUN-2026",
            "",
            "4",
            "P",
            "0",
            "",
            "1500",
            "",
            "A",
            "",
            "",
            "D",
            "",
        ),
        (
            "0000123456-26-000002",
            "1",
            "Common Stock",
            "30-JUN-2026",
            "01-JUL-2026",
            "4",
            "S",
            "false",
            "L",
            "0",
            "0",
            "D",
            "1000",
            "50000",
            "I",
            "By Trust",
        ),
    ]
    nd_hold_rows = [
        (
            "0000123456-26-000001",
            "1",
            "Common Stock",
            "4",
            "4250.5",
            "212525.00",
            "I",
            "Spouse",
        ),
    ]
    d_cols = (
        _D_TRANS_COLS
        if use_deriv_trans_typo
        else tuple("EXERCISE_DATE" if c == "EXCERCISE_DATE" else c for c in _D_TRANS_COLS)
    )
    d_trans_rows = [
        (
            "0000123456-26-000001",
            "1",
            "Employee Stock Option",
            "25.50",
            "30-JUN-2026",
            "",
            "4",
            "M",
            "0",
            "",
            "500",
            "0",
            "0",
            "D",
            "01-JAN-2026",
            "01-JAN-2031",
            "Common Stock",
            "500",
            "25000",
            "1500",
            "",
            "D",
            "",
        )
    ]
    d_hold_rows = [
        (
            "0000123456-26-000001",
            "1",
            "Restricted Stock Unit",
            "",
            "4",
            "",
            "31-DEC-2028",
            "Common Stock",
            "1000",
            "",
            "1000",
            "",
            "D",
            "",
        )
    ]
    return _build_zip(
        {
            "SUBMISSION.tsv": _tsv(sub_cols, sub_rows),
            "REPORTINGOWNER.tsv": _tsv(_OWN_COLS, own_rows),
            "NONDERIV_TRANS.tsv": _tsv(_ND_TRANS_COLS, nd_trans_rows),
            "NONDERIV_HOLDING.tsv": _tsv(_ND_HOLD_COLS, nd_hold_rows),
            "DERIV_TRANS.tsv": _tsv(d_cols, d_trans_rows),
            "DERIV_HOLDING.tsv": _tsv(_D_HOLD_COLS, d_hold_rows),
        }
    )


class _FakeHttpResp:
    def __init__(self, payload: bytes, *, status: int = 200) -> None:
        self.status = status
        self.headers = {
            "Content-Type": "application/zip",
            "Content-Length": str(len(payload)),
        }
        self._buf = io.BytesIO(payload)

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def close(self) -> None:
        self._buf.close()


def _http_error(url: str, code: int, body: bytes = b"err") -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, code, f"HTTP {code}", {}, io.BytesIO(body))  # type: ignore[arg-type]


class _RoutingOpener:
    def __init__(self, mapping: dict[str, bytes | Exception]) -> None:
        self.mapping = {k.replace(":443/", "/"): v for k, v in mapping.items()}
        self.calls: list[str] = []

    def open(self, req: urllib.request.Request, timeout: float | None = None) -> _FakeHttpResp:
        _ = timeout
        url = req.full_url.replace(":443/", "/")
        self.calls.append(url)
        target = self.mapping.get(url)
        if target is None:
            raise _http_error(url, 404)
        if isinstance(target, Exception):
            raise target
        return _FakeHttpResp(target)


def test_form4_quarter_urls_ranges_and_request_identity() -> None:
    assert Form4Quarter.parse("2006q1").source_urls == (
        "https://www.sec.gov/files/structureddata/data/insider-transactions-data-sets/2006q1_form345.zip",
        "https://www.sec.gov/files/datastandardsinnovation/data/insider-transactions-data-sets/2006q1_form345.zip",
    )
    assert Form4Quarter.parse("2026q2").source_urls == (
        "https://www.sec.gov/files/datastandardsinnovation/data/insider-transactions-data-sets/2026q2_form345.zip",
        "https://www.sec.gov/files/structureddata/data/insider-transactions-data-sets/2026q2_form345.zip",
    )
    with pytest.raises(ValueError, match="2006q1"):
        Form4Quarter.parse("2005q4")
    with pytest.raises(ValueError, match="YYYYq"):
        Form4Quarter.parse("2020q5")

    def now() -> datetime:
        return datetime(2026, 7, 15, tzinfo=UTC)

    assert latest_completed_form4_quarter(now=now) == Form4Quarter(2026, 2)
    assert form4_quarter_range("2025q4", "2026q2", now=now) == (
        Form4Quarter(2025, 4),
        Form4Quarter(2026, 1),
        Form4Quarter(2026, 2),
    )
    with pytest.raises(ValueError, match="not yet current"):
        form4_quarter_range("2026q2", "2026q4", now=now)

    req_all = SecForm4QuarterRequest(2026, 2, utc_now=now)
    req_filtered = SecForm4QuarterRequest(2026, 2, forms=("4",), ciks=("123456",), utc_now=now)
    assert req_filtered.ciks == ("0000123456",)
    assert req_all.spec == req_filtered.spec
    assert "user-agent" not in json.dumps(dict(req_all.spec.effective_parameters)).lower()


def test_parse_rptowner_relationship_handles_legacy_missing_comma_and_empty() -> None:
    assert parse_rptowner_relationship("") == (None, None, None, None)
    assert parse_rptowner_relationship("OfficerOther") == (False, True, False, True)
    assert parse_rptowner_relationship("Director,Officer,TenPercentOwner,Other") == (
        True,
        True,
        True,
        True,
    )
    with pytest.raises(SchemaMismatchError, match="unknown"):
        parse_rptowner_relationship("UnknownRole")


def test_extract_form4_full_tables_missing_nulls_and_availability() -> None:
    payload = _synthetic_form4_zip(include_aff10b5one=True, use_deriv_trans_typo=True)
    req = SecForm4QuarterRequest(2026, 3, utc_now=lambda: _OBS_TIME)
    res = extract_form4_from_zip_bytes(
        payload,
        req,
        observed_at=_OBS_TIME,
        artifact_sha256="abc123",
    )
    assert DEFAULT_FORM4_FORMS == ("4", "4/A")
    assert res.has_aff10b5one_column is True
    # Only Form 4 and 4/A (Form 3 filtered out by default)
    assert [s.accession_number for s in res.submissions] == [
        "0000123456-26-000001",
        "0000123456-26-000002",
    ]
    sub1, sub2 = res.submissions
    assert sub1.issuer_cik == "0000123456"
    assert sub1.accepted_at is None
    assert sub1.availability_anchor == _OBS_TIME
    assert sub1.availability_date is None
    assert sub1.availability_basis == "PROVIDER_FIRST_OBSERVED"
    assert sub1.aff10b5one is True
    assert "ACCEPTANCE_TIME_MISSING" in sub1.quality_flags
    assert sub2.is_amendment is True
    assert sub2.document_type == "4/A"
    assert sub2.date_of_orig_sub == date(2026, 7, 2)
    assert sub2.aff10b5one is None
    assert "AMENDMENT" in sub2.quality_flags

    # Missing price/shares stay None; explicit '0' stays Decimal('0')
    t1, t2 = res.nonderiv_transactions
    assert t1.trans_pricepershare is None
    assert t1.trans_pricepershare_native is None
    assert t1.shrs_ownd_folwng_trans is None
    assert t2.trans_shares == Decimal(0)
    assert t2.trans_pricepershare == Decimal(0)
    assert t2.direct_indirect_ownership == "I"
    assert t2.nature_of_ownership == "By Trust"

    # Reporting owners: multiple owners preserved, empty relationship -> None roles
    assert len(res.reporting_owners) == 3
    o1, o2, o3 = res.reporting_owners
    assert (o1.rptowner_cik, o1.is_officer, o1.is_other) == ("0000777001", True, True)
    assert (o2.rptowner_cik, o2.is_director, o2.is_ten_percent_owner) == (
        "0000777002",
        True,
        True,
    )
    assert (o3.rptowner_cik, o3.is_officer, o3.is_director) == ("0000777001", None, None)

    assert len(res.nonderiv_holdings) == 1
    assert res.nonderiv_holdings[0].shrs_ownd_folwng_trans == Decimal("4250.5")
    assert len(res.deriv_transactions) == 1
    assert res.deriv_transactions[0].exercise_date == date(2026, 1, 1)
    assert res.deriv_transactions[0].conv_exercise_price == Decimal("25.50")
    assert len(res.deriv_holdings) == 1
    assert res.deriv_holdings[0].conv_exercise_price is None

    # Filing-date-plus-lag date-only PIT availability + pre-2023 without AFF10B5ONE + Form 3 included
    legacy_zip = _synthetic_form4_zip(include_aff10b5one=False, use_deriv_trans_typo=False)
    req_all = SecForm4QuarterRequest(2026, 3, forms=("3", "4", "4/A"), utc_now=lambda: _OBS_TIME)
    res_lag = extract_form4_from_zip_bytes(
        legacy_zip,
        req_all,
        observed_at=_OBS_TIME,
        availability_policy="filing-date-plus-lag",
        lag_days=1,
    )
    assert res_lag.has_aff10b5one_column is False
    assert len(res_lag.submissions) == 3
    assert res_lag.submissions[0].accepted_at is None
    assert res_lag.submissions[0].availability_anchor is None
    assert res_lag.submissions[0].availability_date == date(2026, 7, 3)
    assert res_lag.submissions[0].availability_precision == "DATE"
    assert "PIT_INFERRED" in res_lag.submissions[0].quality_flags

    with pytest.raises(ValueError, match="accepted-at-plus-lag"):
        extract_form4_from_zip_bytes(
            payload,
            req,
            observed_at=_OBS_TIME,
            availability_policy="accepted-at-plus-lag",
        )


def test_extract_form4_empty_quarter_and_security_schema_errors() -> None:
    empty_zip = _build_zip(
        {
            "SUBMISSION.tsv": _tsv(_SUB_COLS, []),
            "REPORTINGOWNER.tsv": _tsv(_OWN_COLS, []),
            "NONDERIV_TRANS.tsv": _tsv(_ND_TRANS_COLS, []),
            "NONDERIV_HOLDING.tsv": _tsv(_ND_HOLD_COLS, []),
            "DERIV_TRANS.tsv": _tsv(_D_TRANS_COLS, []),
            "DERIV_HOLDING.tsv": _tsv(_D_HOLD_COLS, []),
        }
    )
    req_allow = SecForm4QuarterRequest(2026, 3, utc_now=lambda: _OBS_TIME)
    empty_res = extract_form4_from_zip_bytes(empty_zip, req_allow, observed_at=_OBS_TIME)
    assert empty_res.provenance.empty_disposition is EmptyDisposition.ALLOWED_EMPTY
    assert "EMPTY_PERIOD" in empty_res.quality_flags

    req_req = SecForm4QuarterRequest(
        2026, 3, empty_policy=SecEmptyPolicy.REQUIRE_ROWS, utc_now=lambda: _OBS_TIME
    )
    with pytest.raises(EmptyResponseError):
        extract_form4_from_zip_bytes(empty_zip, req_req, observed_at=_OBS_TIME)

    # Missing required TSV member
    missing_member_zip = _build_zip({"SUBMISSION.tsv": _tsv(_SUB_COLS, [])})
    with pytest.raises(SchemaMismatchError, match="missing"):
        extract_form4_from_zip_bytes(missing_member_zip, req_allow, observed_at=_OBS_TIME)

    # Missing required column
    bad_sub_cols = tuple(c for c in _SUB_COLS if c != "ISSUERCIK")
    bad_col_zip = _build_zip(
        {
            "SUBMISSION.tsv": _tsv(bad_sub_cols, []),
            "REPORTINGOWNER.tsv": _tsv(_OWN_COLS, []),
            "NONDERIV_TRANS.tsv": _tsv(_ND_TRANS_COLS, []),
            "NONDERIV_HOLDING.tsv": _tsv(_ND_HOLD_COLS, []),
            "DERIV_TRANS.tsv": _tsv(_D_TRANS_COLS, []),
            "DERIV_HOLDING.tsv": _tsv(_D_HOLD_COLS, []),
        }
    )
    with pytest.raises(SchemaMismatchError, match="ISSUERCIK"):
        extract_form4_from_zip_bytes(bad_col_zip, req_allow, observed_at=_OBS_TIME)

    # Ragged TSV row
    ragged_zip = _build_zip(
        {
            "SUBMISSION.tsv": "\t".join(_SUB_COLS) + "\n0000123456-26-000001\tonly_two_cols\n",
            "REPORTINGOWNER.tsv": _tsv(_OWN_COLS, []),
            "NONDERIV_TRANS.tsv": _tsv(_ND_TRANS_COLS, []),
            "NONDERIV_HOLDING.tsv": _tsv(_ND_HOLD_COLS, []),
            "DERIV_TRANS.tsv": _tsv(_D_TRANS_COLS, []),
            "DERIV_HOLDING.tsv": _tsv(_D_HOLD_COLS, []),
        }
    )
    with pytest.raises(SchemaMismatchError, match="malformed TSV row"):
        extract_form4_from_zip_bytes(ragged_zip, req_allow, observed_at=_OBS_TIME)

    # Path traversal and zip bomb limits
    evil_zip = _build_zip({"../SUBMISSION.tsv": "x"})
    with pytest.raises(BulkZipSecurityError):
        extract_form4_from_zip_bytes(evil_zip, req_allow, observed_at=_OBS_TIME)

    # Invalid UTF-8 & duplicate accession & duplicate header & bad numeric/date values
    bad_utf8_zip = _build_zip(
        {
            "SUBMISSION.tsv": b"ACCESSION_NUMBER\tFILING_DATE\n\xff\xfe\t01-JAN-2026\n",
            "REPORTINGOWNER.tsv": _tsv(_OWN_COLS, []),
            "NONDERIV_TRANS.tsv": _tsv(_ND_TRANS_COLS, []),
            "NONDERIV_HOLDING.tsv": _tsv(_ND_HOLD_COLS, []),
            "DERIV_TRANS.tsv": _tsv(_D_TRANS_COLS, []),
            "DERIV_HOLDING.tsv": _tsv(_D_HOLD_COLS, []),
        }
    )
    with pytest.raises(SchemaMismatchError):
        extract_form4_from_zip_bytes(bad_utf8_zip, req_allow, observed_at=_OBS_TIME)

    dup_header_zip = _build_zip(
        {
            "SUBMISSION.tsv": "\t".join(_SUB_COLS) + "\tACCESSION_NUMBER\n",
            "REPORTINGOWNER.tsv": _tsv(_OWN_COLS, []),
            "NONDERIV_TRANS.tsv": _tsv(_ND_TRANS_COLS, []),
            "NONDERIV_HOLDING.tsv": _tsv(_ND_HOLD_COLS, []),
            "DERIV_TRANS.tsv": _tsv(_D_TRANS_COLS, []),
            "DERIV_HOLDING.tsv": _tsv(_D_HOLD_COLS, []),
        }
    )
    with pytest.raises(SchemaMismatchError, match="duplicate TSV header"):
        extract_form4_from_zip_bytes(dup_header_zip, req_allow, observed_at=_OBS_TIME)

    # Compression ratio bomb
    huge_text = "A\t" * 5000 + "\n"
    bomb_zip = _build_zip(
        {
            "SUBMISSION.tsv": huge_text,
            "REPORTINGOWNER.tsv": _tsv(_OWN_COLS, []),
            "NONDERIV_TRANS.tsv": _tsv(_ND_TRANS_COLS, []),
            "NONDERIV_HOLDING.tsv": _tsv(_ND_HOLD_COLS, []),
            "DERIV_TRANS.tsv": _tsv(_D_TRANS_COLS, []),
            "DERIV_HOLDING.tsv": _tsv(_D_HOLD_COLS, []),
        }
    )
    with pytest.raises(BulkZipBombError):
        extract_form4_from_zip_bytes(
            bomb_zip,
            req_allow,
            observed_at=_OBS_TIME,
            limits=SecDeraZipLimits(max_ratio=2),
        )

    # Max member count exceeded
    with pytest.raises(BulkZipBombError):
        extract_form4_from_zip_bytes(
            _synthetic_form4_zip(),
            req_allow,
            observed_at=_OBS_TIME,
            limits=SecDeraZipLimits(max_members=2),
        )

    # Symlink UNIX external_attr inside ZIP must be rejected
    sym_buf = io.BytesIO()
    with zipfile.ZipFile(sym_buf, "w") as zf:
        zinfo = zipfile.ZipInfo("SUBMISSION.tsv")
        zinfo.external_attr = 0o120777 << 16
        zf.writestr(zinfo, b"x")
    with pytest.raises(BulkZipSecurityError):
        extract_form4_from_zip_bytes(sym_buf.getvalue(), req_allow, observed_at=_OBS_TIME)


def test_form4_batch_fallback_transient_offline_tamper_and_parquet(tmp_path: Path) -> None:
    q_old = Form4Quarter(2026, 1)
    q_new = Form4Quarter(2026, 2)
    q_fail = Form4Quarter(2026, 3)
    payload = _synthetic_form4_zip()

    mapping: dict[str, bytes | Exception] = {
        # Primary 2026q1 404 -> falls back to secondary DSI URL cleanly
        q_old.source_urls[1]: payload,
        # 2026q2 primary succeeds
        q_new.source_urls[0]: payload,
        # 2026q3 transient 503 then timeout
        q_fail.source_urls[0]: _http_error(q_fail.source_urls[0], 503),
    }
    opener = _RoutingOpener(mapping)
    client = SecHttpClient(_FAKE_UA, opener=opener, max_attempts=1)
    batch = SecForm4Batch(tmp_path / "f4", client, utc_now=lambda: _OBS_TIME)

    plan = batch.plan([q_old, q_fail], ciks=["123456"])
    assert plan["ciks"] == ["0000123456"]

    outcomes = batch.fetch([q_old, q_new, q_fail])
    assert outcomes[0].status is SecDeraOutcomeStatus.SYNCED
    assert outcomes[0].source_url == q_old.source_urls[1]
    assert outcomes[1].status is SecDeraOutcomeStatus.SYNCED
    assert outcomes[2].status is SecDeraOutcomeStatus.TRANSIENT_FAILURE
    assert _FAKE_UA not in json.dumps([o.to_dict() for o in outcomes])

    # Offline batch without network client works for fetched quarters and returns MISSING for unfetched
    later = datetime(2026, 11, 1, tzinfo=UTC)
    offline_batch = SecForm4Batch(tmp_path / "f4", None, utc_now=lambda: later)
    sync_off = offline_batch.sync([q_new, q_fail], offline=True, ciks=["123456"])
    assert sync_off[0].status is SecDeraOutcomeStatus.SYNCED
    assert sync_off[1].status is SecDeraOutcomeStatus.MISSING

    # Verify Parquet schema, nulls preserved, and observation timestamp anchored to first fetch
    part_dir = (
        tmp_path
        / "f4"
        / "core"
        / FORM4_DATASET_SCHEMA
        / "source_period=2026q2"
        / f"artifact={sync_off[0].response_sha256}"
        / f"partition={sync_off[0].partition_identity}"
    )
    sub_tbl = pq.read_table(part_dir / "submissions.parquet").to_pylist()
    assert len(sub_tbl) == 2
    assert sub_tbl[0]["observed_at"].astimezone(UTC) == _OBS_TIME
    assert sub_tbl[0]["accepted_at"] is None
    assert sub_tbl[1]["aff10b5one"] is None
    nd_tbl = pq.read_table(part_dir / "nonderiv_transactions.parquet").to_pylist()
    assert nd_tbl[0]["trans_pricepershare"] is None
    assert validate_form4_catalog(tmp_path / "f4", ("2026q2",)) == 1

    # Tampering snapshot raises SnapshotIntegrityError (never silently ignored)
    store = SnapshotStore(tmp_path / "f4" / "snapshots")
    req = SecForm4QuarterRequest(2026, 2, utc_now=lambda: later)
    ref = store.latest_snapshot(req.spec)
    assert ref is not None
    payload_file = ref.path / "response.bin"
    payload_file.write_bytes(b"tampered")
    with pytest.raises(SnapshotIntegrityError):
        offline_batch.build_quarter(q_new)

    # Row limit fails explicitly
    small_batch = SecForm4Batch(
        tmp_path / "f4_cap", client, max_selected_rows=1, utc_now=lambda: _OBS_TIME
    )
    cap_out = small_batch.sync([q_new])
    assert cap_out[0].status is SecDeraOutcomeStatus.MISSING
    assert cap_out[0].error_type == "CoverageError"

    # Security bomb error must re-raise rather than downgrade
    bomb_bytes = _build_zip(
        {
            "SUBMISSION.tsv": "A\t" * 5000 + "\n",
            "REPORTINGOWNER.tsv": _tsv(_OWN_COLS, []),
            "NONDERIV_TRANS.tsv": _tsv(_ND_TRANS_COLS, []),
            "NONDERIV_HOLDING.tsv": _tsv(_ND_HOLD_COLS, []),
            "DERIV_TRANS.tsv": _tsv(_D_TRANS_COLS, []),
            "DERIV_HOLDING.tsv": _tsv(_D_HOLD_COLS, []),
        }
    )
    bomb_q = Form4Quarter(2025, 1)
    bomb_client = SecHttpClient(
        _FAKE_UA, opener=_RoutingOpener({bomb_q.source_urls[0]: bomb_bytes}), max_attempts=1
    )
    bomb_batch = SecForm4Batch(
        tmp_path / "f4_bomb", bomb_client, limits=SecDeraZipLimits(max_ratio=2)
    )
    with pytest.raises(BulkZipBombError):
        bomb_batch.fetch_quarter(bomb_q)


def test_form4_cli_plan_fetch_build_sync_validate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    q = Form4Quarter(2026, 2)
    payload = _synthetic_form4_zip()
    opener = _RoutingOpener({q.source_urls[0]: payload})
    monkeypatch.setattr(sec_cli, "SecHttpClient", lambda ua: SecHttpClient(ua, opener=opener))

    root = tmp_path / "cli_f4"
    ciks_file = tmp_path / "ciks.txt"
    ciks_file.write_text("123456\n", encoding="utf-8")
    cfg = tmp_path / "cfg.yaml"
    cfg.write_text(
        f"root: {root}\nquarters: 2026q2\nuniverse_ciks: {ciks_file}\n",
        encoding="utf-8",
    )

    # plan
    assert omd_main(["sec", "form4", "plan", "--config", str(cfg), "--json"]) == 0
    plan_out = json.loads(capsys.readouterr().out)
    assert plan_out["command"] == "sec form4 plan"
    assert plan_out["ciks"] == ["0000123456"]

    # fetch via --user-agent-stdin + redaction verification
    monkeypatch.setattr("sys.stdin", io.StringIO(_FAKE_UA + "\n"))
    assert (
        omd_main(["sec", "form4", "fetch", "--config", str(cfg), "--user-agent-stdin", "--json"])
        == 0
    )
    fetch_out = json.loads(capsys.readouterr().out)
    assert fetch_out["counts"]["synced"] == 1
    assert _FAKE_UA not in json.dumps(fetch_out)

    # build offline + validate
    assert omd_main(["sec", "form4", "build", "--config", str(cfg), "--json"]) == 0
    build_out = json.loads(capsys.readouterr().out)
    assert build_out["counts"]["synced"] == 1
    assert omd_main(["sec", "form4", "validate", "--config", str(cfg), "--json"]) == 0
    val_out = json.loads(capsys.readouterr().out)
    assert val_out["partitions_checked"] == 1

    # sync --offline on missing quarter -> exit code 1
    assert (
        omd_main(
            [
                "sec",
                "form4",
                "sync",
                "--root",
                str(root),
                "--quarters",
                "2026q3",
                "--offline",
                "--json",
            ]
        )
        == 1
    )
    miss_out = json.loads(capsys.readouterr().out)
    assert miss_out["counts"]["missing"] == 1
    assert CoverageError.__name__ == "CoverageError"


def _corrupt_deflate_member(zip_bytes: bytes, member_name: str) -> bytes:
    buf = bytearray(zip_bytes)
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        info = zf.getinfo(member_name)
    # Local file header fixed 30 bytes; parse filename_len & extra_len at offsets 26..30
    off = info.header_offset
    fname_len = int.from_bytes(buf[off + 26 : off + 28], "little")
    extra_len = int.from_bytes(buf[off + 28 : off + 30], "little")
    stream_start = off + 30 + fname_len + extra_len
    # BTYPE=11 (0x06) triggers zlib.error immediately during inflate
    buf[stream_start : stream_start + 4] = b"\x06\xff\xff\xff"
    return bytes(buf)


def test_form4_corrupt_deflate_empty_header_guards_and_decimal_sk_edges(tmp_path: Path) -> None:
    req = SecForm4QuarterRequest(2026, 3, utc_now=lambda: _OBS_TIME)

    # 1. Corrupt DEFLATE stream inside intact ZIP -> SchemaMismatchError (not raw zlib.error)
    bad_deflate = _corrupt_deflate_member(_synthetic_form4_zip(), "SUBMISSION.tsv")
    with pytest.raises(SchemaMismatchError, match="corrupt ZIP member"):
        extract_form4_from_zip_bytes(bad_deflate, req, observed_at=_OBS_TIME)

    # Batch also classifies it as PERMANENT_FAILURE rather than crashing
    q = Form4Quarter(2026, 3)
    bad_client = SecHttpClient(
        _FAKE_UA, opener=_RoutingOpener({q.source_urls[0]: bad_deflate}), max_attempts=1
    )
    bad_batch = SecForm4Batch(tmp_path / "bad_deflate", bad_client, utc_now=lambda: _OBS_TIME)
    assert bad_batch.fetch_quarter(q).status is SecDeraOutcomeStatus.SYNCED
    bad_build = bad_batch.build_quarter(q)
    assert bad_build.status is SecDeraOutcomeStatus.PERMANENT_FAILURE
    assert bad_build.error_type == "SchemaMismatchError"

    # 2. Empty quarter checks AFF10B5ONE & DERIV_TRANS EXERCISE_DATE headers even with 0 rows
    empty_aff_zip = _build_zip(
        {
            "SUBMISSION.tsv": _tsv((*_SUB_COLS, "AFF10B5ONE"), []),
            "REPORTINGOWNER.tsv": _tsv(_OWN_COLS, []),
            "NONDERIV_TRANS.tsv": _tsv(_ND_TRANS_COLS, []),
            "NONDERIV_HOLDING.tsv": _tsv(_ND_HOLD_COLS, []),
            "DERIV_TRANS.tsv": _tsv(_D_TRANS_COLS, []),
            "DERIV_HOLDING.tsv": _tsv(_D_HOLD_COLS, []),
        }
    )
    empty_res = extract_form4_from_zip_bytes(empty_aff_zip, req, observed_at=_OBS_TIME)
    assert empty_res.has_aff10b5one_column is True

    no_ex_cols = tuple(c for c in _D_TRANS_COLS if c != "EXCERCISE_DATE")
    bad_deriv_zip = _build_zip(
        {
            "SUBMISSION.tsv": _tsv(_SUB_COLS, []),
            "REPORTINGOWNER.tsv": _tsv(_OWN_COLS, []),
            "NONDERIV_TRANS.tsv": _tsv(_ND_TRANS_COLS, []),
            "NONDERIV_HOLDING.tsv": _tsv(_ND_HOLD_COLS, []),
            "DERIV_TRANS.tsv": _tsv(no_ex_cols, []),
            "DERIV_HOLDING.tsv": _tsv(_D_HOLD_COLS, []),
        }
    )
    with pytest.raises(SchemaMismatchError, match="EXCERCISE_DATE"):
        extract_form4_from_zip_bytes(bad_deriv_zip, req, observed_at=_OBS_TIME)

    # 3. 21-digit integer Decimal overflows decimal128(38,18) explicitly before PyArrow
    base_res = extract_form4_from_zip_bytes(
        _synthetic_form4_zip().replace(b"", b""), req, observed_at=_OBS_TIME
    )
    # Build >10 rows in NONDERIV_TRANS to verify numeric SK sort order 1..12 in Parquet
    sk_rows = [
        (
            "0000123456-26-000001",
            str(sk),
            "Common Stock",
            "30-JUN-2026",
            "",
            "4",
            "P",
            "0",
            "",
            "1",
            "10.0",
            "A",
            "1",
            "10.0",
            "D",
            "",
        )
        for sk in (10, 2, 1, 12, 3)
    ]
    sk_zip = _build_zip(
        {
            "SUBMISSION.tsv": _tsv(
                _SUB_COLS,
                [
                    (
                        "0000123456-26-000001",
                        "02-JUL-2026",
                        "30-JUN-2026",
                        "",
                        "0",
                        "0",
                        "",
                        "",
                        "4",
                        "123456",
                        "Co",
                        "SYNH",
                        "",
                    )
                ],
            ),
            "REPORTINGOWNER.tsv": _tsv(_OWN_COLS, []),
            "NONDERIV_TRANS.tsv": _tsv(_ND_TRANS_COLS, sk_rows),
            "NONDERIV_HOLDING.tsv": _tsv(_ND_HOLD_COLS, []),
            "DERIV_TRANS.tsv": _tsv(_D_TRANS_COLS, []),
            "DERIV_HOLDING.tsv": _tsv(_D_HOLD_COLS, []),
        }
    )
    sk_res = extract_form4_from_zip_bytes(
        sk_zip, req, observed_at=_OBS_TIME, artifact_sha256="a" * 64
    )
    part_manifest = write_form4_partition(
        tmp_path / "sk_order",
        sk_res,
        artifact_sha256="a" * 64,
        artifact_manifest_sha256="b" * 64,
        filter_hash="c" * 64,
        availability_policy="observation-only",
        lag_days=None,
        max_selected_rows=1000,
        max_output_bytes=10_000_000,
    )
    part_dir = (
        tmp_path
        / "sk_order"
        / "core"
        / FORM4_DATASET_SCHEMA
        / "source_period=2026q3"
        / f"artifact={'a' * 64}"
        / f"partition={part_manifest['partition_identity']}"
    )
    sk_vals = [
        r["nonderiv_trans_sk"]
        for r in pq.read_table(part_dir / "nonderiv_transactions.parquet").to_pylist()
    ]
    assert sk_vals == [1, 2, 3, 10, 12]

    # Overflow integer decimal (21 integer digits > 20 max for decimal128(38,18))
    overflow_zip = _build_zip(
        {
            "SUBMISSION.tsv": _tsv(
                _SUB_COLS,
                [
                    (
                        "0000123456-26-000001",
                        "02-JUL-2026",
                        "30-JUN-2026",
                        "",
                        "0",
                        "0",
                        "",
                        "",
                        "4",
                        "123456",
                        "Co",
                        "SYNH",
                        "",
                    )
                ],
            ),
            "REPORTINGOWNER.tsv": _tsv(_OWN_COLS, []),
            "NONDERIV_TRANS.tsv": _tsv(
                _ND_TRANS_COLS,
                [
                    (
                        "0000123456-26-000001",
                        "1",
                        "Common Stock",
                        "30-JUN-2026",
                        "",
                        "4",
                        "P",
                        "0",
                        "",
                        "1" + "0" * 20,
                        "",
                        "A",
                        "",
                        "",
                        "D",
                        "",
                    )
                ],
            ),
            "NONDERIV_HOLDING.tsv": _tsv(_ND_HOLD_COLS, []),
            "DERIV_TRANS.tsv": _tsv(_D_TRANS_COLS, []),
            "DERIV_HOLDING.tsv": _tsv(_D_HOLD_COLS, []),
        }
    )
    ov_res = extract_form4_from_zip_bytes(
        overflow_zip, req, observed_at=_OBS_TIME, artifact_sha256="d" * 64
    )
    with pytest.raises(ValueError, match=r"decimal128\(38,18\)"):
        write_form4_partition(
            tmp_path / "ov",
            ov_res,
            artifact_sha256="d" * 64,
            artifact_manifest_sha256="b" * 64,
            filter_hash="c" * 64,
            availability_policy="observation-only",
            lag_days=None,
            max_selected_rows=1000,
            max_output_bytes=10_000_000,
        )
    _ = base_res


def test_form4_snapshot_refresh_different_payload_non404_and_cli_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    q = Form4Quarter(2026, 2)
    payload_v1 = _synthetic_form4_zip(include_aff10b5one=True)
    payload_v2 = _synthetic_form4_zip(include_aff10b5one=False)

    # Non-404 (403) MUST NOT fall back to source_urls[1]
    opener_403 = _RoutingOpener(
        {
            q.source_urls[0]: _http_error(q.source_urls[0], 403),
            q.source_urls[1]: payload_v1,
        }
    )
    b403 = SecForm4Batch(
        tmp_path / "f403", SecHttpClient(_FAKE_UA, opener=opener_403, max_attempts=1)
    )
    res403 = b403.fetch_quarter(q)
    assert res403.status is SecDeraOutcomeStatus.PERMANENT_FAILURE
    assert opener_403.calls == [q.source_urls[0]]

    # Snapshot idempotency (refresh=True same payload) & same-request/different-response (v2)
    t1 = datetime(2026, 7, 1, tzinfo=UTC)
    t2 = datetime(2026, 7, 10, tzinfo=UTC)
    clock = [t1]
    current_payload = [payload_v1]

    class _DynamicOpener:
        def open(self, req: urllib.request.Request, timeout: float | None = None) -> _FakeHttpResp:
            _ = req, timeout
            return _FakeHttpResp(current_payload[0])

    batch = SecForm4Batch(
        tmp_path / "snap",
        SecHttpClient(_FAKE_UA, opener=_DynamicOpener(), max_attempts=1),
        utc_now=lambda: clock[0],
    )
    s1 = batch.sync([q])[0]
    assert s1.status is SecDeraOutcomeStatus.SYNCED

    # Refresh with identical bytes at t2 preserves provider_first_observed_at == t1
    clock[0] = t2
    s1_repeat = batch.sync([q], refresh=True)[0]
    assert s1_repeat.snapshot_identity == s1.snapshot_identity
    part1 = (
        tmp_path
        / "snap"
        / "core"
        / FORM4_DATASET_SCHEMA
        / "source_period=2026q2"
        / f"artifact={s1_repeat.response_sha256}"
        / f"partition={s1_repeat.partition_identity}"
    )
    assert (
        pq.read_table(part1 / "submissions.parquet").to_pylist()[0]["observed_at"].astimezone(UTC)
        == t1
    )

    # Refresh with mutated bytes creates second artifact partition without clobbering first
    current_payload[0] = payload_v2
    s2 = batch.sync([q], refresh=True)[0]
    assert s2.response_sha256 != s1.response_sha256
    assert validate_form4_partition(part1)["row_counts"]["submissions"] == 2
    assert validate_form4_catalog(tmp_path / "snap", ("2026q2",)) == 2

    # Missing manifest.json and missing catalog.json fail explicitly
    part2 = (
        tmp_path
        / "snap"
        / "core"
        / FORM4_DATASET_SCHEMA
        / "source_period=2026q2"
        / f"artifact={s2.response_sha256}"
        / f"partition={s2.partition_identity}"
    )
    (part2 / "manifest.json").unlink()
    with pytest.raises(SnapshotIntegrityError, match="manifest.json"):
        validate_form4_partition(part2)
    with pytest.raises(SnapshotIntegrityError, match="manifest.json"):
        validate_form4_catalog(tmp_path / "snap", ("2026q2",))

    (tmp_path / "snap" / "core" / FORM4_DATASET_SCHEMA / "catalog.json").unlink()
    with pytest.raises(CoverageError, match="catalog missing"):
        validate_form4_catalog(tmp_path / "snap", ("2026q2",))

    # Upfront filter validation before network fetch
    with pytest.raises(ValueError, match="ciks"):
        b403.plan([q], ciks=())
    with pytest.raises(ValueError, match="unsupported Section 16 form"):
        b403.sync([q], forms=("INVALID",))

    # Empty quarter -> EMPTY status, while require-rows CLI exits 1
    empty_q = Form4Quarter(2026, 1)
    empty_zip = _build_zip(
        {
            "SUBMISSION.tsv": _tsv(_SUB_COLS, []),
            "REPORTINGOWNER.tsv": _tsv(_OWN_COLS, []),
            "NONDERIV_TRANS.tsv": _tsv(_ND_TRANS_COLS, []),
            "NONDERIV_HOLDING.tsv": _tsv(_ND_HOLD_COLS, []),
            "DERIV_TRANS.tsv": _tsv(_D_TRANS_COLS, []),
            "DERIV_HOLDING.tsv": _tsv(_D_HOLD_COLS, []),
        }
    )
    cli_root = tmp_path / "cli_edges"
    captured_limiters: list[Any] = []

    def _make_client(ua: str, *, limiter: Any = None) -> SecHttpClient:
        captured_limiters.append(limiter)
        return SecHttpClient(
            ua,
            opener=_RoutingOpener(
                {empty_q.source_urls[0]: empty_zip, q.source_urls[0]: payload_v1}
            ),
            limiter=limiter,
            max_attempts=1,
        )

    monkeypatch.setattr(sec_cli, "SecHttpClient", _make_client)
    monkeypatch.setattr("sys.stdin", io.StringIO(_FAKE_UA + "\n"))
    assert (
        omd_main(
            [
                "sec",
                "form4",
                "sync",
                "--root",
                str(cli_root),
                "--quarters",
                "2026q1",
                "--max-rps",
                "8",
                "--user-agent-stdin",
                "--json",
            ]
        )
        == 0
    )
    empty_out = json.loads(capsys.readouterr().out)
    assert empty_out["counts"]["empty"] == 1
    assert captured_limiters and captured_limiters[0] is not None

    assert (
        omd_main(
            [
                "sec",
                "form4",
                "build",
                "--root",
                str(cli_root),
                "--quarters",
                "2026q1",
                "--empty-policy",
                "require-rows",
                "--json",
            ]
        )
        == 1
    )
    capsys.readouterr()

    # --config max_output_bytes is honored and fails cleanly when tiny
    cfg = tmp_path / "small.yaml"
    cfg.write_text(
        f"root: {tmp_path / 'cli_small'}\nquarters: 2026q2\nmax_selected_rows: 50\nmax_output_bytes: 10\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("sys.stdin", io.StringIO(_FAKE_UA + "\n"))
    assert (
        omd_main(["sec", "form4", "sync", "--config", str(cfg), "--user-agent-stdin", "--json"])
        == 1
    )
    small_out = json.loads(capsys.readouterr().out)
    assert small_out["counts"]["permanent_failure"] == 1

    # Explicit empty CLI flags & --offline --refresh fail fast with exit code 2
    for bad_argv, expected_err in (
        (
            [
                "sec",
                "form4",
                "plan",
                "--root",
                str(cli_root),
                "--quarters",
                "2026q2",
                "--forms",
                "",
            ],
            "--forms cannot be empty",
        ),
        (
            ["sec", "form4", "plan", "--root", str(cli_root), "--quarters", "2026q2", "--ciks", ""],
            "empty CIK",
        ),
        (
            [
                "sec",
                "form4",
                "build",
                "--root",
                str(cli_root),
                "--quarters",
                "2026q2",
                "--availability-policy",
                "",
            ],
            "invalid availability policy",
        ),
        (
            [
                "sec",
                "form4",
                "fetch",
                "--root",
                str(cli_root),
                "--quarters",
                "2026q2",
                "--offline",
                "--refresh",
            ],
            "cannot be combined",
        ),
    ):
        assert omd_main(bad_argv) == 2
        assert expected_err in capsys.readouterr().err

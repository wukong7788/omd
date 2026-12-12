"""Offline synthetic tests for SEC DERA Form 13F bulk ZIP ingestion and CLI."""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.request
import zipfile
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pyarrow.parquet as pq
import pytest

from ohmydata.cli import main as omd_main
from ohmydata.core import EmptyDisposition, SnapshotIntegrityError, SnapshotStore
from ohmydata.providers.sec import (
    DEFAULT_FORM13F_FORMS,
    FORM13F_DATASET_SCHEMA,
    BulkZipBombError,
    BulkZipSecurityError,
    Form13fPeriod,
    Form13fValueUnit,
    SecDeraOutcomeStatus,
    SecDeraZipLimits,
    SecEmptyPolicy,
    SecForm13fBatch,
    SecForm13fPeriodRequest,
    SecHttpClient,
    classify_form13f_value_unit,
    extract_form13f_from_zip_bytes,
    form13f_period_range,
    latest_completed_form13f_period,
    validate_form13f_catalog,
    validate_form13f_partition,
)
from ohmydata.providers.sec import cli as sec_cli
from ohmydata.providers.sec.errors import CoverageError, EmptyResponseError, SchemaMismatchError

_FAKE_UA = "SyntheticInstitutionalResearch/1.0 (contact@example.com)"
_OBS_TIME = datetime(2026, 9, 5, 10, 0, tzinfo=UTC)

_SUB_COLS = (
    "ACCESSION_NUMBER",
    "FILING_DATE",
    "SUBMISSIONTYPE",
    "CIK",
    "PERIODOFREPORT",
)
_COVER_COLS = (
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
)
_SUM_COLS = (
    "ACCESSION_NUMBER",
    "OTHERINCLUDEDMANAGERSCOUNT",
    "TABLEENTRYTOTAL",
    "TABLEVALUETOTAL",
    "ISCONFIDENTIALOMITTED",
)
_OM_COLS = (
    "ACCESSION_NUMBER",
    "OTHERMANAGER_SK",
    "CIK",
    "FORM13FFILENUMBER",
    "CRDNUMBER",
    "SECFILENUMBER",
    "NAME",
)
_INFO_COLS = (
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
)


def _tsv(cols: tuple[str, ...], rows: list[tuple[str, ...]]) -> str:
    lines = ["\t".join(cols)]
    lines.extend("\t".join(r) for r in rows)
    return "\n".join(lines) + "\n"


def _build_zip(members: dict[str, bytes | str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in members.items():
            raw = data.encode("utf-8") if isinstance(data, str) else data
            zf.writestr(name, raw)
    return buf.getvalue()


def _synthetic_13f_mixed_and_amendment_zip() -> bytes:
    sub_rows = [
        ("0000100001-23-000001", "02-JAN-2023", "13F-HR", "100001", "31-DEC-2022"),
        ("0000100001-23-000002", "03-JAN-2023", "13F-HR/A", "0000100001", "31-DEC-2022"),
        ("0000100001-26-000003", "31-AUG-2026", "13F-HR", "100001", "30-SEP-2001"),
        ("0000200002-23-000004", "14-FEB-2023", "13F-NT", "200002", "31-DEC-2022"),
        ("0000300003-23-000005", "15-FEB-2023", "13F-HR", "300003", "31-DEC-2022"),
    ]
    cover_rows = [
        (
            "0000100001-23-000001",
            "31-DEC-2022",
            "N",
            "",
            "",
            "",
            "",
            "",
            "Alpha Asset Mgmt",
            "13F HOLDINGS REPORT",
            "028-00001",
            "000100001",
            "801-00001",
        ),
        (
            "0000100001-23-000002",
            "31-DEC-2022",
            "Y",
            "1",
            "RESTATEMENT",
            "",
            "",
            "",
            "Alpha Asset Mgmt",
            "13F HOLDINGS REPORT",
            "028-00001",
            "",
            "",
        ),
        (
            "0000100001-26-000003",
            "30-SEP-2001",
            "Y",
            "2",
            "NEW HOLDINGS",
            "N",
            "",
            "",
            "Alpha Asset Mgmt",
            "13F COMBINATION REPORT",
            "028-00001",
            "",
            "",
        ),
        (
            "0000200002-23-000004",
            "31-DEC-2022",
            "N",
            "",
            "",
            "",
            "",
            "",
            "Notice Only Advisor",
            "13F NOTICE",
            "028-00002",
            "",
            "",
        ),
        (
            # Intentional header vs COVERPAGE mismatch: SUBMISSIONTYPE=13F-HR but ISAMENDMENT=Y
            "0000300003-23-000005",
            "31-DEC-2022",
            "Y",
            "1",
            "NEW HOLDINGS",
            "",
            "",
            "",
            "Beta Capital",
            "13F HOLDINGS REPORT",
            "028-00003",
            "",
            "",
        ),
    ]
    # 13F-NT intentionally omitted from SUMMARYPAGE & INFOTABLE (real SEC semantics)
    sum_rows = [
        ("0000100001-23-000001", "1", "2", "1500", "N"),
        ("0000100001-23-000002", "1", "1", "1500000", "0"),
        ("0000100001-26-000003", "0", "1", "2500000", "Y"),
        ("0000300003-23-000005", "0", "1", "750000", ""),
    ]
    om_rows = [
        ("0000100001-23-000001", "1", "820313", "028-99999", "", "", "Sub Advisor LLC"),
        ("0000100001-23-000002", "1", "", "028-99999", "", "", "Sub Advisor LLC"),
    ]
    info_rows = [
        (
            "0000100001-23-000001",
            "1",
            "SYNTHETIC CORP",
            "COM",
            "000000101",
            "BBG000000001",
            "1000",
            "5000",
            "SH",
            "",
            "SOLE",
            "1",
            "5000",
            "0",
            "0",
        ),
        (
            "0000100001-23-000001",
            "2",
            "SYNTHETIC CALLS",
            "COM",
            "000000101",
            "",
            "500",
            "10000",
            "SH",
            "Call",
            "DFND",
            "1",
            "10000",
            "",
            "",
        ),
        (
            "0000100001-23-000002",
            "1",
            "SYNTHETIC NOTE",
            "NOTE 5%",
            "000000202",
            "",
            "1500000",
            "1500000",
            "PRN",
            "Put",
            "OTR",
            "",
            "0",
            "1000",
            "500",
        ),
        (
            "0000100001-26-000003",
            "1",
            "LATE BACKFILE CO",
            "COM",
            "000000303",
            "",
            "2500000",
            "100000",
            "SH",
            "",
            "SOLE",
            "",
            "100000",
            "0",
            "0",
        ),
        (
            "0000300003-23-000005",
            "1",
            "GAMMA INC",
            "COM",
            "000000404",
            "",
            "750000",
            "25000",
            "SH",
            "",
            "SOLE",
            "",
            "25000",
            "0",
            "0",
        ),
    ]
    return _build_zip(
        {
            "SUBMISSION.tsv": _tsv(_SUB_COLS, sub_rows),
            "COVERPAGE.tsv": _tsv(_COVER_COLS, cover_rows),
            "SUMMARYPAGE.tsv": _tsv(_SUM_COLS, sum_rows),
            "OTHERMANAGER.tsv": _tsv(_OM_COLS, om_rows),
            "INFOTABLE.tsv": _tsv(_INFO_COLS, info_rows),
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


def _http_error(url: str, code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, code, f"HTTP {code}", {}, io.BytesIO(b"err"))  # type: ignore[arg-type]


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


def test_form13f_periods_2024_windows_and_url_routing() -> None:
    p_2018 = Form13fPeriod.parse("2018q4")
    assert p_2018.window_start == date(2018, 10, 1)
    assert p_2018.window_end == date(2018, 12, 31)
    assert p_2018.source_urls == (
        "https://www.sec.gov/files/structureddata/data/form-13f-data-sets/2018q4_form13f.zip",
        "https://www.sec.gov/files/datastandardsinnovation/data/form-13f-data-sets/2018q4_form13f.zip",
    )

    p_mar26 = Form13fPeriod.parse("01mar2026-31may2026")
    assert p_mar26.source_urls[0].startswith("https://www.sec.gov/files/structureddata/")
    p_jun26 = Form13fPeriod.parse("01jun2026-31aug2026")
    assert p_jun26.source_urls[0].startswith("https://www.sec.gov/files/datastandardsinnovation/")

    with pytest.raises(ValueError, match="2013q2"):
        Form13fPeriod.parse("2013q1")
    with pytest.raises(ValueError, match="2023q4"):
        Form13fPeriod.parse("2024q1")

    span = form13f_period_range(
        "2023q4",
        "2024q4",
        now=lambda: datetime(2025, 3, 15, tzinfo=UTC),
    )
    assert [p.period_key for p in span] == [
        "2023q4",
        "01jan2024-29feb2024",
        "01mar2024-31may2024",
        "01jun2024-31aug2024",
        "01sep2024-30nov2024",
        "01dec2024-28feb2025",
    ]
    assert latest_completed_form13f_period(now=lambda: datetime(2026, 9, 1, tzinfo=UTC)) == p_jun26


def test_form13f_value_unit_switch_amendments_13f_nt_and_late_backfile() -> None:
    assert classify_form13f_value_unit(date(2023, 1, 2)) == (Form13fValueUnit.USD_THOUSANDS, 1000)
    assert classify_form13f_value_unit(date(2023, 1, 3)) == (Form13fValueUnit.USD_DOLLARS, 1)

    payload = _synthetic_13f_mixed_and_amendment_zip()
    req = SecForm13fPeriodRequest(Form13fPeriod.parse("2023q1"), utc_now=lambda: _OBS_TIME)
    res = extract_form13f_from_zip_bytes(payload, req, observed_at=_OBS_TIME, artifact_sha256="f13")

    assert DEFAULT_FORM13F_FORMS == ("13F-HR", "13F-HR/A", "13F-NT", "13F-NT/A")
    assert res.value_units_present == ("USD_DOLLARS", "USD_THOUSANDS")
    assert "MIXED_VALUE_UNITS_IN_ARCHIVE" in res.quality_flags
    assert len(res.submissions) == 5

    by_acc = {s.accession_number: s for s in res.submissions}
    # 02-JAN-2023 stays USD_THOUSANDS (scale 1000) without rescaling native value
    s_jan2 = by_acc["0000100001-23-000001"]
    assert (s_jan2.cik, s_jan2.value_unit, s_jan2.value_scale_to_usd) == (
        "0000100001",
        "USD_THOUSANDS",
        1000,
    )
    assert s_jan2.table_value_total == Decimal(1500)
    assert s_jan2.table_value_total_native == "1500"
    assert s_jan2.accepted_at is None
    assert s_jan2.availability_anchor == _OBS_TIME

    # 03-JAN-2023 RESTATEMENT is USD_DOLLARS (scale 1)
    s_jan3 = by_acc["0000100001-23-000002"]
    assert (s_jan3.is_amendment, s_jan3.amendment_type, s_jan3.amendment_no) == (
        True,
        "RESTATEMENT",
        1,
    )
    assert (s_jan3.value_unit, s_jan3.value_scale_to_usd) == ("USD_DOLLARS", 1)

    # Late backfile: PERIODOFREPORT=2001-09-30, FILING_DATE=2026-08-31 -> USD_DOLLARS by FILING_DATE
    s_late = by_acc["0000100001-26-000003"]
    assert s_late.period_of_report == date(2001, 9, 30)
    assert s_late.filing_date == date(2026, 8, 31)
    assert (s_late.value_unit, s_late.value_scale_to_usd) == ("USD_DOLLARS", 1)
    assert s_late.amendment_type == "NEW HOLDINGS"
    assert s_late.is_confidential_omitted is True
    assert "AMENDMENT_HEADER_COVER_MISMATCH" in s_late.quality_flags

    # 13F-NT without SUMMARYPAGE or INFOTABLE
    s_nt = by_acc["0000200002-23-000004"]
    assert s_nt.submission_type == "13F-NT"
    assert s_nt.table_entry_total is None
    assert s_nt.table_value_total is None

    # Header/Cover mismatch flagged while preserving both fields
    s_mis = by_acc["0000300003-23-000005"]
    assert (s_mis.submission_type, s_mis.cover_is_amendment, s_mis.is_amendment) == (
        "13F-HR",
        "Y",
        True,
    )
    assert "AMENDMENT_HEADER_COVER_MISMATCH" in s_mis.quality_flags

    # Holdings & OtherManagers
    assert len(res.holdings) == 5
    h_jan2_sh, h_jan2_call = res.holdings[0], res.holdings[1]
    assert (h_jan2_sh.cusip, h_jan2_sh.figi, h_jan2_sh.value_unit, h_jan2_sh.value) == (
        "000000101",
        "BBG000000001",
        "USD_THOUSANDS",
        Decimal(1000),
    )
    assert (h_jan2_call.putcall, h_jan2_call.voting_auth_shared) == ("Call", None)
    h_prn = res.holdings[2]
    assert (h_prn.sshprnamttype, h_prn.putcall, h_prn.value_unit) == ("PRN", "Put", "USD_DOLLARS")

    assert len(res.other_managers) == 2
    assert res.other_managers[0].manager_cik == "0000820313"
    assert res.other_managers[1].manager_cik is None

    with pytest.raises(ValueError, match="accepted-at-plus-lag"):
        extract_form13f_from_zip_bytes(
            payload,
            req,
            observed_at=_OBS_TIME,
            availability_policy="accepted-at-plus-lag",
        )


def test_form13f_empty_and_schema_security_errors() -> None:
    empty_zip = _build_zip(
        {
            "SUBMISSION.tsv": _tsv(_SUB_COLS, []),
            "COVERPAGE.tsv": _tsv(_COVER_COLS, []),
            "SUMMARYPAGE.tsv": _tsv(_SUM_COLS, []),
            "OTHERMANAGER.tsv": _tsv(_OM_COLS, []),
            "INFOTABLE.tsv": _tsv(_INFO_COLS, []),
        }
    )
    req_allow = SecForm13fPeriodRequest(Form13fPeriod.parse("2018q4"), utc_now=lambda: _OBS_TIME)
    res_empty = extract_form13f_from_zip_bytes(empty_zip, req_allow, observed_at=_OBS_TIME)
    assert res_empty.provenance.empty_disposition is EmptyDisposition.ALLOWED_EMPTY
    assert "EMPTY_PERIOD" in res_empty.quality_flags

    req_req = SecForm13fPeriodRequest(
        Form13fPeriod.parse("2018q4"),
        empty_policy=SecEmptyPolicy.REQUIRE_ROWS,
        utc_now=lambda: _OBS_TIME,
    )
    with pytest.raises(EmptyResponseError):
        extract_form13f_from_zip_bytes(empty_zip, req_req, observed_at=_OBS_TIME)

    # Missing VALUE inside INFOTABLE fails explicitly instead of zero-filling
    bad_val_zip = _build_zip(
        {
            "SUBMISSION.tsv": _tsv(
                _SUB_COLS,
                [("0000100001-18-000001", "14-NOV-2018", "13F-HR", "100001", "30-SEP-2018")],
            ),
            "COVERPAGE.tsv": _tsv(
                _COVER_COLS,
                [
                    (
                        "0000100001-18-000001",
                        "30-SEP-2018",
                        "N",
                        "",
                        "",
                        "",
                        "",
                        "",
                        "X",
                        "13F",
                        "",
                        "",
                        "",
                    )
                ],
            ),
            "SUMMARYPAGE.tsv": _tsv(_SUM_COLS, []),
            "OTHERMANAGER.tsv": _tsv(_OM_COLS, []),
            "INFOTABLE.tsv": _tsv(
                _INFO_COLS,
                [
                    (
                        "0000100001-18-000001",
                        "1",
                        "X",
                        "COM",
                        "000000101",
                        "",
                        "",
                        "10",
                        "SH",
                        "",
                        "SOLE",
                        "",
                        "",
                        "",
                        "",
                    )
                ],
            ),
        }
    )
    with pytest.raises(SchemaMismatchError, match="VALUE"):
        extract_form13f_from_zip_bytes(bad_val_zip, req_allow, observed_at=_OBS_TIME)

    with pytest.raises(BulkZipSecurityError):
        extract_form13f_from_zip_bytes(
            _build_zip({"../evil.tsv": "x"}), req_allow, observed_at=_OBS_TIME
        )

    with pytest.raises(BulkZipBombError):
        extract_form13f_from_zip_bytes(
            _synthetic_13f_mixed_and_amendment_zip(),
            req_allow,
            observed_at=_OBS_TIME,
            limits=SecDeraZipLimits(max_entry_bytes=100, max_total_bytes=100),
        )


def test_form13f_batch_offline_tamper_parquet_and_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    p_2018 = Form13fPeriod.parse("2018q4")
    p_2023 = Form13fPeriod.parse("2023q1")
    p_403 = Form13fPeriod.parse("01jun2026-31aug2026")
    payload = _synthetic_13f_mixed_and_amendment_zip()

    opener = _RoutingOpener(
        {
            p_2018.source_urls[1]: payload,  # primary 404 -> fallback succeeds
            p_2023.source_urls[0]: payload,
            p_403.source_urls[0]: _http_error(p_403.source_urls[0], 403),
        }
    )
    client = SecHttpClient(_FAKE_UA, opener=opener, max_attempts=1)
    batch = SecForm13fBatch(tmp_path / "f13", client, utc_now=lambda: _OBS_TIME)

    plan = batch.plan([p_2018, p_2023, p_403])
    units = [item["expected_value_unit"] for item in plan["periods"]]
    assert units == ["USD_THOUSANDS", "BY_FILING_DATE", "USD_DOLLARS"]

    outcomes = batch.sync([p_2018, p_2023, p_403])
    assert [o.status for o in outcomes] == [
        SecDeraOutcomeStatus.SYNCED,
        SecDeraOutcomeStatus.SYNCED,
        SecDeraOutcomeStatus.PERMANENT_FAILURE,
    ]
    assert _FAKE_UA not in json.dumps([o.to_dict() for o in outcomes])

    # Parquet unit columns and filing-date availability check
    part_2023 = (
        tmp_path
        / "f13"
        / "core"
        / FORM13F_DATASET_SCHEMA
        / "source_period=2023q1"
        / f"artifact={outcomes[1].response_sha256}"
        / f"partition={outcomes[1].partition_identity}"
    )
    hold_path = part_2023 / "holdings.parquet"
    hold_rows = pq.read_table(hold_path).to_pylist()
    assert len(hold_rows) == 5
    by_cusip = {(r["cusip"], r["filing_date"]): r for r in hold_rows}
    assert by_cusip[("000000101", date(2023, 1, 2))]["value_unit"] == "USD_THOUSANDS"
    assert by_cusip[("000000101", date(2023, 1, 2))]["value_scale_to_usd"] == 1000
    assert by_cusip[("000000202", date(2023, 1, 3))]["value_unit"] == "USD_DOLLARS"
    assert by_cusip[("000000202", date(2023, 1, 3))]["value_scale_to_usd"] == 1
    assert validate_form13f_catalog(tmp_path / "f13", ("2018q4", "2023q1")) == 2

    # Tampered Parquet rejected explicitly
    hold_path.write_bytes(b"corrupt")
    with pytest.raises((SnapshotIntegrityError, ValueError)):
        validate_form13f_catalog(tmp_path / "f13", ("2023q1",))

    # Tampered snapshot rejected on offline build
    store = SnapshotStore(tmp_path / "f13" / "snapshots")
    req = SecForm13fPeriodRequest(p_2018, utc_now=lambda: _OBS_TIME)
    ref = store.latest_snapshot(req.spec)
    assert ref is not None
    (ref.path / "response.bin").write_bytes(b"corrupt")
    with pytest.raises(SnapshotIntegrityError):
        batch.build_period(p_2018)

    # CLI end-to-end (plan, fetch, build, sync, validate) on fresh root
    cli_root = tmp_path / "cli_13f"
    cli_opener = _RoutingOpener({p_2018.source_urls[0]: payload})
    monkeypatch.setattr(sec_cli, "SecHttpClient", lambda ua: SecHttpClient(ua, opener=cli_opener))
    assert (
        omd_main(
            [
                "sec",
                "form13f",
                "plan",
                "--root",
                str(cli_root),
                "--quarters",
                "2018q4",
                "--ciks",
                "100001",
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["command"] == "sec form13f plan"

    monkeypatch.setattr("sys.stdin", io.StringIO(_FAKE_UA + "\n"))
    assert (
        omd_main(
            [
                "sec",
                "form13f",
                "fetch",
                "--root",
                str(cli_root),
                "--quarters",
                "2018q4",
                "--user-agent-stdin",
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["counts"]["synced"] == 1

    assert (
        omd_main(
            [
                "sec",
                "form13f",
                "build",
                "--root",
                str(cli_root),
                "--quarters",
                "2018q4",
                "--ciks",
                "100001",
                "--availability-policy",
                "filing-date-plus-lag",
                "--lag-days",
                "1",
                "--json",
            ]
        )
        == 0
    )
    build_out = json.loads(capsys.readouterr().out)
    assert build_out["counts"]["synced"] == 1
    assert build_out["outcomes"][0]["row_counts"]["submissions"] == 3

    monkeypatch.setattr("sys.stdin", io.StringIO(_FAKE_UA + "\n"))
    assert (
        omd_main(
            [
                "sec",
                "form13f",
                "sync",
                "--root",
                str(cli_root),
                "--quarters",
                "2018q4",
                "--ciks",
                "100001",
                "--availability-policy",
                "filing-date-plus-lag",
                "--lag-days",
                "1",
                "--user-agent-stdin",
                "--json",
            ]
        )
        == 0
    )
    out = json.loads(capsys.readouterr().out)
    assert out["counts"]["synced"] == 1
    assert out["outcomes"][0]["row_counts"]["submissions"] == 3
    assert (
        omd_main(
            [
                "sec",
                "form13f",
                "validate",
                "--root",
                str(cli_root),
                "--quarters",
                "2018q4",
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["partitions_checked"] == 1


def test_form13f_missing_coverpage_non404_empty_and_catalog_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    p = Form13fPeriod.parse("2018q4")
    req = SecForm13fPeriodRequest(p, utc_now=lambda: _OBS_TIME)

    # Missing COVERPAGE for matching submission raises SchemaMismatchError
    missing_cover_zip = _build_zip(
        {
            "SUBMISSION.tsv": _tsv(
                _SUB_COLS,
                [("0000100001-18-000001", "14-NOV-2018", "13F-HR", "100001", "30-SEP-2018")],
            ),
            "COVERPAGE.tsv": _tsv(_COVER_COLS, []),
            "SUMMARYPAGE.tsv": _tsv(_SUM_COLS, []),
            "OTHERMANAGER.tsv": _tsv(_OM_COLS, []),
            "INFOTABLE.tsv": _tsv(_INFO_COLS, []),
        }
    )
    with pytest.raises(SchemaMismatchError, match="COVERPAGE"):
        extract_form13f_from_zip_bytes(missing_cover_zip, req, observed_at=_OBS_TIME)

    # Non-404 HTTP error does not try secondary URL; sync validates forms before HTTP
    payload = _synthetic_13f_mixed_and_amendment_zip()
    opener_503 = _RoutingOpener(
        {
            p.source_urls[0]: _http_error(p.source_urls[0], 503),
            p.source_urls[1]: payload,
        }
    )
    batch = SecForm13fBatch(
        tmp_path / "b503", SecHttpClient(_FAKE_UA, opener=opener_503, max_attempts=1)
    )
    with pytest.raises(ValueError, match="unsupported Form 13F"):
        batch.sync([p], forms=("BAD_FORM",))
    assert opener_503.calls == []
    out_503 = batch.fetch_period(p)
    assert out_503.status is SecDeraOutcomeStatus.TRANSIENT_FAILURE
    assert opener_503.calls == [p.source_urls[0]]

    # Partition validation rejects deleted manifest.json and CLI handles EMPTY + full
    root = tmp_path / "ok13f"
    cli_opener = _RoutingOpener(
        {
            p.source_urls[0]: _build_zip(
                {
                    "SUBMISSION.tsv": _tsv(_SUB_COLS, []),
                    "COVERPAGE.tsv": _tsv(_COVER_COLS, []),
                    "SUMMARYPAGE.tsv": _tsv(_SUM_COLS, []),
                    "OTHERMANAGER.tsv": _tsv(_OM_COLS, []),
                    "INFOTABLE.tsv": _tsv(_INFO_COLS, []),
                }
            )
        }
    )
    monkeypatch.setattr(sec_cli, "SecHttpClient", lambda ua: SecHttpClient(ua, opener=cli_opener))
    monkeypatch.setattr("sys.stdin", io.StringIO(_FAKE_UA + "\n"))
    assert (
        omd_main(
            [
                "sec",
                "form13f",
                "sync",
                "--root",
                str(root),
                "--quarters",
                "2018q4",
                "--user-agent-stdin",
                "--json",
            ]
        )
        == 0
    )
    sync_out = json.loads(capsys.readouterr().out)
    assert sync_out["counts"]["empty"] == 1
    part_dir = (
        root
        / "core"
        / FORM13F_DATASET_SCHEMA
        / "source_period=2018q4"
        / f"artifact={sync_out['outcomes'][0]['response_sha256']}"
        / f"partition={sync_out['outcomes'][0]['partition_identity']}"
    )
    assert validate_form13f_partition(part_dir)["row_counts"]["submissions"] == 0
    (part_dir / "manifest.json").unlink()
    with pytest.raises(SnapshotIntegrityError, match="manifest.json"):
        validate_form13f_partition(part_dir)
    (root / "core" / FORM13F_DATASET_SCHEMA / "catalog.json").unlink()
    with pytest.raises(CoverageError, match="catalog missing"):
        validate_form13f_catalog(root, ("2018q4",))

    assert (
        omd_main(["sec", "form13f", "plan", "--root", str(root), "--quarters", "full", "--json"])
        == 0
    )
    plan_full = json.loads(capsys.readouterr().out)
    assert plan_full["periods"][0]["period_key"] == "2013q2"
    assert plan_full["count"] >= 40

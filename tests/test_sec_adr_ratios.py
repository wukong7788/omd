"""Offline unit and integration tests for SEC 20-F ADR ratio extraction and conversion."""

from __future__ import annotations

import hashlib
import http.client
import json
import zipfile
from datetime import UTC, date, datetime
from decimal import Decimal
from email.message import Message
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.error import HTTPError

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from ohmydata.cli import main as cli_main
from ohmydata.core.errors import SnapshotIntegrityError
from ohmydata.core.snapshot import SnapshotMode, SnapshotStore
from ohmydata.core.specs import RequestSpec
from ohmydata.providers.sec import (
    ADR_ADJUSTED_FUNDAMENTALS_DATASET_SCHEMA,
    ADR_ADJUSTED_USD_DATASET_SCHEMA,
    ADR_RATIOS_DATASET_SCHEMA,
    SecAdrRatioBuildResult,
    SecAdrRatioRecord,
    SecAdrRatioStatus,
    SecAdrRatioTable,
    SecBulkFundamentalRow,
    SecHttpClient,
    SecRateLimiter,
    SecShareBasis,
    apply_adr_ratios_to_bulk_rows,
    apply_adr_ratios_to_usd_rows,
    build_adr_adjusted_fundamentals_dataset,
    build_adr_ratios_dataset,
    build_bulk_companyfacts_dataset,
    cross_verify_dataset_with_yfinance,
    cross_verify_shares_with_yfinance,
    fetch_sec_adr_ratios_from_submissions_zip,
    load_adr_ratio_table,
    parse_sec_adr_ratio_from_document,
    translate_bulk_fundamentals_to_usd,
    validate_adr_adjusted_fundamentals_dataset,
    validate_adr_ratios_dataset,
    write_adr_ratios_dataset,
)
from ohmydata.providers.sec._adr_ratio_fetch import fetch_filing_document
from ohmydata.providers.sec._adr_ratio_parser import ADR_RATIO_PARSER_VERSION
from ohmydata.providers.sec.errors import ResourceLimitError
from ohmydata.providers.yfinance.fundamentals import (
    YFinanceSymbolFundamentals,
    YFinanceValuationSnapshot,
)


class _FakeHttpResp:
    def __init__(self, status: int, body: bytes, ctype: str = "text/html") -> None:
        self.status = status
        self._buf = BytesIO(body)
        self.headers = Message()
        self.headers["Content-Type"] = ctype
        self.headers["Content-Length"] = str(len(body))

    def read(self, size: int | None = None) -> bytes:
        return self._buf.read() if size is None or size < 0 else self._buf.read(size)

    def close(self) -> None:
        self._buf.close()


class _FakeOpener:
    def __init__(self, routes: dict[str, list[Any]]) -> None:
        self.routes = {k.replace(":443/", "/"): list(v) for k, v in routes.items()}
        self.calls: list[str] = []

    def open(self, req: Any, timeout: float = 0) -> Any:
        url = req.full_url.replace(":443/", "/")
        self.calls.append(url)
        entries = self.routes.get(url)
        if not entries:
            raise HTTPError(url, 404, "Not Found", Message(), None)
        item = entries.pop(0) if len(entries) > 1 else entries[0]
        if isinstance(item, Exception):
            raise item
        return item


def _make_20f_html(body: str) -> bytes:
    return (
        "<html><head><title>Form 20-F</title></head><body>"
        "<ix:header><ix:hidden>Each ADS represents 999 ordinary shares</ix:hidden></ix:header>"
        f"{body}</body></html>"
    ).encode()


def _sub_payload(
    cik: str,
    name: str,
    tickers: list[str],
    filings: list[tuple[str, str, str, str, str, str]],
) -> dict[str, Any]:
    return {
        "cik": cik,
        "entityType": "operating",
        "name": name,
        "tickers": tickers,
        "filings": {
            "recent": {
                "accessionNumber": [f[0] for f in filings],
                "form": [f[1] for f in filings],
                "filingDate": [f[2] for f in filings],
                "reportDate": [f[3] for f in filings],
                "primaryDocument": [f[4] for f in filings],
                "acceptanceDateTime": [f[5] for f in filings],
            },
            "files": [],
        },
    }


def _d(val: Any, accn: str, form: str, fy: int, fp: str, start: str, end: str, filed: str) -> dict:
    return {
        "val": float(val) if isinstance(val, Decimal) else val,
        "accn": accn,
        "form": form,
        "fy": fy,
        "fp": fp,
        "start": start,
        "end": end,
        "filed": filed,
    }


def _i(val: Any, accn: str, form: str, fy: int, fp: str, end: str, filed: str) -> dict:
    return {
        "val": float(val) if isinstance(val, Decimal) else val,
        "accn": accn,
        "form": form,
        "fy": fy,
        "fp": fp,
        "end": end,
        "filed": filed,
    }


# ---------------------------------------------------------------------------
# 1. Pure 20-F Ratio Parser Tests (Real ADR patterns & adversarial traps)
# ---------------------------------------------------------------------------


def test_parse_sec_adr_ratio_covers_tsm_baba_ceo_snpty_lu_bak_pags_and_traps() -> None:
    # TSM: Section 12(b) table "five Common Shares"
    tsm_html = _make_20f_html(
        "<p>Securities registered pursuant to Section 12(b) of the Act:</p>"
        "<table><tr><td>American Depositary Shares, each representing five Common Shares</td>"
        "<td>TSM</td><td>New York Stock Exchange</td></tr></table>"
    )
    tsm_res = parse_sec_adr_ratio_from_document(tsm_html, form="20-F")
    assert tsm_res.status is SecAdrRatioStatus.RESOLVED
    assert tsm_res.ordinary_shares_per_adr == Decimal(5)
    assert tsm_res.share_basis is SecShareBasis.ORDINARY_SHARES
    assert tsm_res.ratio_source == "sec_20f_cover_12b"

    # BABA: iXBRL spans + historical pre-split 1-to-8 transition in same sentence
    baba_html = _make_20f_html(
        "<p>Securities registered pursuant to Section 12(b) of the Act:</p>"
        "<p><ix:nonNumeric>American Depositary Shares</ix:nonNumeric>, each representing "
        "<span>eight</span> (<span>8</span>) Ordinary Shares</p>"
        "<p>Prior to July 30, 2019, each ADS represented one Ordinary Share, and following "
        "July 30, 2019, each ADS represents eight Ordinary Shares.</p>"
    )
    baba_res = parse_sec_adr_ratio_from_document(baba_html, form="20-F")
    assert baba_res.status is SecAdrRatioStatus.RESOLVED
    assert baba_res.ordinary_shares_per_adr == Decimal(8)

    # CEO: 100 ordinary shares
    ceo_html = _make_20f_html(
        "<p>Item 12.D. American Depositary Shares</p>"
        "<p>Each ADS represents 100 ordinary shares of par value HK$0.02 each.</p>"
    )
    ceo_res = parse_sec_adr_ratio_from_document(ceo_html, form="20-F")
    assert ceo_res.status is SecAdrRatioStatus.RESOLVED
    assert ceo_res.ordinary_shares_per_adr == Decimal(100)
    assert ceo_res.ratio_source == "sec_20f_cover"

    # SNPTY: one hundred (100) H shares
    snpty_html = _make_20f_html(
        "<p>American Depositary Shares, each representing one hundred (100) H shares.</p>"
    )
    snpty_res = parse_sec_adr_ratio_from_document(snpty_html, form="20-F")
    assert snpty_res.status is SecAdrRatioStatus.RESOLVED
    assert snpty_res.ordinary_shares_per_adr == Decimal(100)

    # LU: 2 ordinary shares initially, and 0.5 ("two ADSs represent one Class A ordinary share") later
    lu_early = _make_20f_html(
        "<p>American Depositary Shares, each representing two Class A ordinary shares.</p>"
    )
    lu_res1 = parse_sec_adr_ratio_from_document(lu_early, form="20-F")
    assert lu_res1.status is SecAdrRatioStatus.RESOLVED
    assert lu_res1.ordinary_shares_per_adr == Decimal(2)

    lu_post = _make_20f_html(
        "<p>Prior to December 15, 2023, each ADS represented two Class A ordinary shares, and "
        "following the ADS ratio change, two ADSs represent one Class A ordinary share.</p>"
    )
    lu_res2 = parse_sec_adr_ratio_from_document(lu_post, form="20-F")
    assert lu_res2.status is SecAdrRatioStatus.RESOLVED
    assert lu_res2.ordinary_shares_per_adr == Decimal("0.5")

    # BAK: Brazilian Class A preferred shares underlying ADS
    bak_html = _make_20f_html(
        "<p>Securities registered pursuant to Section 12(b) of the Act:</p>"
        "<p>American Depositary Shares, each representing two Class A preferred shares.</p>"
    )
    bak_res = parse_sec_adr_ratio_from_document(bak_html, form="20-F")
    assert bak_res.status is SecAdrRatioStatus.RESOLVED
    assert bak_res.ordinary_shares_per_adr == Decimal(2)

    # PAGS: Direct Class A common share listing on NYSE (no ADS)
    pags_html = _make_20f_html(
        "<p>Securities registered pursuant to Section 12(b) of the Act:</p>"
        "<table><tr><td>Class A common shares, par value US$0.000025 per share</td>"
        "<td>PAGS</td><td>New York Stock Exchange</td></tr></table>"
    )
    pags_res = parse_sec_adr_ratio_from_document(pags_html, form="20-F")
    assert pags_res.status is SecAdrRatioStatus.DIRECT_ORDINARY
    assert pags_res.ordinary_shares_per_adr == Decimal(1)
    assert pags_res.ratio_source == "sec_20f_direct_ordinary_listing"

    # Traps: US preferred depositary share, percentage match, mismatched word/digit, and conflict
    reit_trap = _make_20f_html(
        "<p>Depositary Shares, each representing a 1/1,000th interest in a share of Series A Preferred Stock</p>"
    )
    assert parse_sec_adr_ratio_from_document(reit_trap).status is SecAdrRatioStatus.UNKNOWN

    pct_trap = _make_20f_html("<p>Each ADS represents 0.01% of our ordinary shares.</p>")
    assert parse_sec_adr_ratio_from_document(pct_trap).status is SecAdrRatioStatus.UNKNOWN

    mismatch_trap = _make_20f_html("<p>Each ADS represents five (8) ordinary shares.</p>")
    assert parse_sec_adr_ratio_from_document(mismatch_trap).status is SecAdrRatioStatus.UNKNOWN

    conflict_html = _make_20f_html(
        "<p>Each ADS represents five ordinary shares.</p>"
        "<p>Each ADS represents eight ordinary shares.</p>"
    )
    conflict_res = parse_sec_adr_ratio_from_document(conflict_html)
    assert conflict_res.status is SecAdrRatioStatus.AMBIGUOUS
    assert conflict_res.ordinary_shares_per_adr is None
    assert conflict_res.candidate_ratios == (Decimal(5), Decimal(8))


# ---------------------------------------------------------------------------
# 2. PIT Table, Submissions ZIP Batch Fetcher, Resume Cache & Dataset Safety
# ---------------------------------------------------------------------------


def test_adr_ratio_table_pit_bounds_and_amendment_inheritance() -> None:
    cik = "0001816007"
    r21 = SecAdrRatioRecord(
        cik=cik,
        symbols=("LU",),
        form="20-F",
        accession_number=f"{cik}-21-000001",
        filing_date=date(2021, 3, 11),
        period_end=date(2020, 12, 31),
        accepted_at=datetime(2021, 3, 11, 12, 0, tzinfo=UTC),
        primary_document="lu20.htm",
        document_url="https://www.sec.gov/Archives/edgar/data/1816007/000181600721000001/lu20.htm",
        status=SecAdrRatioStatus.RESOLVED,
        ordinary_shares_per_adr=Decimal(2),
        share_basis=SecShareBasis.ORDINARY_SHARES,
        ratio_source="sec_20f_cover_12b",
    )
    # Explanatory 20-F/A with no ratio repeated (UNKNOWN) -> inherits same-period base 20-F
    r21_amend = SecAdrRatioRecord(
        cik=cik,
        symbols=("LU",),
        form="20-F/A",
        accession_number=f"{cik}-21-000002",
        filing_date=date(2021, 4, 1),
        period_end=date(2020, 12, 31),
        accepted_at=datetime(2021, 4, 1, 12, 0, tzinfo=UTC),
        primary_document="lu20a.htm",
        document_url="https://www.sec.gov/Archives/edgar/data/1816007/000181600721000002/lu20a.htm",
        status=SecAdrRatioStatus.UNKNOWN,
        ordinary_shares_per_adr=None,
        share_basis=SecShareBasis.UNKNOWN,
        ratio_source=None,
    )
    r24 = SecAdrRatioRecord(
        cik=cik,
        symbols=("LU",),
        form="20-F",
        accession_number=f"{cik}-24-000001",
        filing_date=date(2024, 4, 20),
        period_end=date(2023, 12, 31),
        accepted_at=datetime(2024, 4, 20, 12, 0, tzinfo=UTC),
        primary_document="lu23.htm",
        document_url="https://www.sec.gov/Archives/edgar/data/1816007/000181600724000001/lu23.htm",
        status=SecAdrRatioStatus.RESOLVED,
        ordinary_shares_per_adr=Decimal("0.5"),
        share_basis=SecShareBasis.ORDINARY_SHARES,
        ratio_source="sec_20f_cover_12b",
    )
    table = SecAdrRatioTable.from_records([r24, r21, r21_amend])

    # Strictly causal lookup at 2021-03-20 (before 20-F/A) -> prior_pit_filing
    q_2021 = table.lookup_for_filing(
        cik,
        accession_number=f"{cik}-21-999999",
        accepted_at=datetime(2021, 3, 20, 12, 0, tzinfo=UTC),
        form="6-K",
        report_date=date(2021, 3, 15),
    )
    assert q_2021.status == "RESOLVED"
    assert q_2021.ordinary_shares_per_adr == Decimal(2)
    assert q_2021.lookup_mode == "prior_pit_filing"

    # Strictly causal lookup in 2022 NEVER sees 2024's 0.5 ratio (resolves via r21_amend -> r21)
    q_2022 = table.lookup_for_filing(
        cik,
        accession_number=f"{cik}-22-000001",
        accepted_at=datetime(2022, 5, 2, 12, 0, tzinfo=UTC),
        form="20-F",
        report_date=date(2021, 12, 31),
    )
    assert q_2022.status == "RESOLVED"
    assert q_2022.ordinary_shares_per_adr == Decimal(2)
    assert q_2022.lookup_mode == "amendment_same_period"

    # 20-F/A inherits same-period base 20-F
    q_amend = table.lookup_for_filing(
        cik,
        accession_number=f"{cik}-21-000002",
        accepted_at=datetime(2021, 4, 1, 12, 0, tzinfo=UTC),
        form="20-F/A",
        report_date=date(2020, 12, 31),
    )
    assert q_amend.status == "RESOLVED"
    assert q_amend.ordinary_shares_per_adr == Decimal(2)
    assert q_amend.lookup_mode == "amendment_same_period"

    # Querying BEFORE 2021-03-11 cannot look ahead
    q_2020 = table.lookup_for_filing(
        cik,
        accession_number=f"{cik}-21-000001",
        accepted_at=datetime(2020, 12, 31, 12, 0, tzinfo=UTC),
        form="20-F",
        report_date=date(2019, 12, 31),
    )
    assert q_2020.status == "UNKNOWN"
    assert q_2020.ordinary_shares_per_adr is None


def test_fetch_adr_ratios_submissions_zip_resume_retry_snapshot_and_tamper(tmp_path: Path) -> None:
    tsm_cik = "0001046179"
    pags_cik = "0001712807"
    empty_cik = "0000320193"
    miss_cik = "0009999999"

    tsm_acc = f"{tsm_cik}-25-000001"
    pags_acc = f"{pags_cik}-25-000001"
    aapl_acc = f"{empty_cik}-25-000001"

    sub_zip = tmp_path / "submissions.zip"
    with zipfile.ZipFile(sub_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            f"CIK{tsm_cik}.json",
            json.dumps(
                _sub_payload(
                    tsm_cik,
                    "TSMC",
                    ["TSM"],
                    [
                        (
                            tsm_acc,
                            "20-F",
                            "2025-04-17",
                            "2024-12-31",
                            "tsm20f.htm",
                            "2025-04-17T12:00:00.000Z",
                        )
                    ],
                )
            ),
        )
        zf.writestr(
            f"CIK{pags_cik}.json",
            json.dumps(
                _sub_payload(
                    pags_cik,
                    "PagSeguro",
                    ["PAGS"],
                    [
                        (
                            pags_acc,
                            "20-F",
                            "2025-04-20",
                            "2024-12-31",
                            "pags20f.htm",
                            "2025-04-20T12:00:00.000Z",
                        )
                    ],
                )
            ),
        )
        zf.writestr(
            f"CIK{empty_cik}.json",
            json.dumps(
                _sub_payload(
                    empty_cik,
                    "Apple",
                    ["AAPL"],
                    [
                        (
                            aapl_acc,
                            "10-K",
                            "2025-11-01",
                            "2025-09-30",
                            "aapl10k.htm",
                            "2025-11-01T12:00:00.000Z",
                        )
                    ],
                )
            ),
        )

    tsm_url = "https://www.sec.gov/Archives/edgar/data/1046179/000104617925000001/tsm20f.htm"
    pags_url = "https://www.sec.gov/Archives/edgar/data/1712807/000171280725000001/pags20f.htm"

    # Run 1: PAGS fails persistently (HTTP 404), TSM succeeds after 1 transient 503 retry!
    opener1 = _FakeOpener(
        {
            tsm_url: [
                HTTPError(tsm_url, 503, "Busy", Message(), None),
                _FakeHttpResp(
                    200,
                    _make_20f_html(
                        "<p>Securities registered pursuant to Section 12(b) of the Act:</p>"
                        "<p>American Depositary Shares, each representing five Common Shares</p>"
                    ),
                ),
            ]
        }
    )
    ua = "OMDTest/1.0 (secret@example.invalid)"
    ticks = [0.0]
    limiter = SecRateLimiter(
        5.0, clock=lambda: ticks[0], sleep=lambda dt: ticks.__setitem__(0, ticks[0] + dt)
    )
    client1 = SecHttpClient(ua, opener=opener1, limiter=limiter, sleep=lambda _: None)
    cache_dir = tmp_path / "cache"
    snap_dir = tmp_path / "snaps"
    res1 = fetch_sec_adr_ratios_from_submissions_zip(
        sub_zip,
        client1,
        ciks=[tsm_cik, pags_cik, empty_cik, miss_cik],
        cache_dir=cache_dir,
        snapshot_store=SnapshotStore(snap_dir),
        rate_limiter=limiter,
    )
    assert isinstance(res1, SecAdrRatioBuildResult)
    outcomes1 = {o.cik: o for o in res1.outcomes}
    assert outcomes1[tsm_cik].status == "RESOLVED"
    assert outcomes1[tsm_cik].latest_ratio == Decimal(5)
    assert outcomes1[pags_cik].status == "FAILED"
    assert ua not in (outcomes1[pags_cik].error_message or "")
    assert outcomes1[empty_cik].status == "EMPTY"
    assert outcomes1[miss_cik].status == "MISSING_SUBMISSIONS"
    assert limiter.acquired_count == 3  # 2 attempts for TSM + 1 for PAGS (no double-acquire!)

    # Run 2 with same cache_dir and fixed PAGS route: TSM is served from cache (0 HTTP calls)!
    opener2 = _FakeOpener(
        {
            pags_url: [
                _FakeHttpResp(
                    200,
                    _make_20f_html(
                        "<p>Securities registered pursuant to Section 12(b) of the Act:</p>"
                        "<p>Class A common shares, par value US$0.000025 per share</p>"
                    ),
                )
            ]
        }
    )
    client2 = SecHttpClient(ua, opener=opener2, sleep=lambda _: None)
    out_dir = tmp_path / "adr-ratios-ds"
    manifest = build_adr_ratios_dataset(
        sub_zip,
        out_dir,
        client2,
        ciks=[tsm_cik, pags_cik],
        cache_dir=cache_dir,
    )
    assert opener2.calls == [pags_url]
    assert manifest["dataset_schema"] == ADR_RATIOS_DATASET_SCHEMA
    assert manifest["counts"]["resolved"] == 1
    assert manifest["counts"]["direct_ordinary"] == 1
    assert manifest["counts"]["fetch_failed"] == 0
    assert validate_adr_ratios_dataset(out_dir) == manifest

    reloaded = load_adr_ratio_table(out_dir)
    assert reloaded.record_count == 2

    # Tampering fails hash check
    pq_path = out_dir / "adr_ratios.parquet"
    pq_path.write_bytes(pq_path.read_bytes() + b"x")
    with pytest.raises(ValueError, match="hash or size mismatch"):
        validate_adr_ratios_dataset(out_dir)


# ---------------------------------------------------------------------------
# 3. ADR Conversion, Preserving Dollar Totals, EPS Double-Scale Guard & Cross-Check
# ---------------------------------------------------------------------------


def _adr_record(
    cik: str, sym: str, accn: str, ratio: Decimal | None, status: SecAdrRatioStatus
) -> SecAdrRatioRecord:
    return SecAdrRatioRecord(
        cik=cik,
        symbols=(sym,),
        form="20-F",
        accession_number=accn,
        filing_date=date(2025, 4, 15),
        period_end=date(2024, 12, 31),
        accepted_at=datetime(2025, 4, 15, 12, 0, tzinfo=UTC),
        primary_document="f20.htm",
        document_url=f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accn.replace('-', '')}/f20.htm",
        status=status,
        ordinary_shares_per_adr=ratio,
        share_basis=(
            SecShareBasis.ORDINARY_SHARES
            if status in {SecAdrRatioStatus.RESOLVED, SecAdrRatioStatus.DIRECT_ORDINARY}
            else SecShareBasis.UNKNOWN
        ),
        ratio_source="sec_20f_cover_12b" if ratio is not None else None,
    )


def _bulk_row(
    cik: str,
    sym: str,
    accn: str,
    *,
    form: str = "20-F",
    ccy: str = "USD",
    rev: Decimal = Decimal(10_000_000_000),
    ni: Decimal = Decimal(2_000_000_000),
    assets: Decimal = Decimal(30_000_000_000),
    shares: Decimal = Decimal(1_000_000_000),
    dei: Decimal | None = Decimal(1_000_000_000),
    eps: Decimal | None = Decimal("2.00"),
) -> SecBulkFundamentalRow:
    return SecBulkFundamentalRow(
        cik=cik,
        entity_name=f"Synthetic {sym}",
        symbols=(sym,),
        accession_number=accn,
        form=form,
        is_amendment=False,
        filing_date=date(2025, 4, 15),
        report_date=date(2024, 12, 31),
        accepted_at=datetime(2025, 4, 15, 12, 0, tzinfo=UTC),
        fiscal_year=2024,
        fiscal_period="FY",
        period_kind="FY",
        period_start=date(2024, 1, 1),
        period_end=date(2024, 12, 31),
        taxonomy="ifrs-full" if form == "20-F" else "us-gaap",
        reporting_currency=ccy,
        revenue=rev,
        net_income=ni,
        total_assets=assets,
        diluted_shares=shares,
        eps_diluted=eps,
        dei_shares_outstanding=dei,
        dei_shares_outstanding_end=date(2024, 12, 31) if dei is not None else None,
    )


def test_adr_conversion_preserves_dollar_totals_scales_shares_eps_and_avoids_double_eps() -> None:
    tsm_cik, baba_cik, ceo_cik, snpty_cik, unk_cik, aapl_cik = (
        "0001046179",
        "0001577552",
        "0001095595",
        "0001123658",
        "0001888888",
        "0000320193",
    )
    adr_table = SecAdrRatioTable.from_records(
        [
            _adr_record(
                tsm_cik, "TSM", f"{tsm_cik}-25-000001", Decimal(5), SecAdrRatioStatus.RESOLVED
            ),
            _adr_record(
                baba_cik, "BABA", f"{baba_cik}-25-000001", Decimal(8), SecAdrRatioStatus.RESOLVED
            ),
            _adr_record(
                ceo_cik, "CEO", f"{ceo_cik}-25-000001", Decimal(100), SecAdrRatioStatus.RESOLVED
            ),
            _adr_record(
                snpty_cik,
                "SNPTY",
                f"{snpty_cik}-25-000001",
                Decimal(100),
                SecAdrRatioStatus.RESOLVED,
            ),
            _adr_record(unk_cik, "UNK", f"{unk_cik}-25-000001", None, SecAdrRatioStatus.UNKNOWN),
        ]
    )

    rows = [
        # TSM: 25,929,400,000 / 5 = 5,185,880,000; EPS per ordinary 38.57 * 5 = 192.85
        _bulk_row(
            tsm_cik,
            "TSM",
            f"{tsm_cik}-25-000001",
            ccy="TWD",
            rev=Decimal(2_894_308_000_000),
            ni=Decimal(1_000_000_000_000),
            assets=Decimal(6_000_000_000_000),
            shares=Decimal(25_929_400_000),
            dei=Decimal(25_932_071_000),
            eps=Decimal("38.57"),
        ),
        # BABA: 21,114,000,000 / 8 = 2,639,250,000; EPS ALREADY reported per-ADS (NI=100B / 2.64B = 37.89)
        _bulk_row(
            baba_cik,
            "BABA",
            f"{baba_cik}-25-000001",
            ccy="CNY",
            rev=Decimal(941_168_000_000),
            ni=Decimal(100_000_000_000),
            assets=Decimal(1_764_829_000_000),
            shares=Decimal(21_114_000_000),
            dei=Decimal(21_114_000_000),
            eps=Decimal("37.89"),
        ),
        # CEO: 44,656,022,966 / 100 = 446,560,229.66
        _bulk_row(
            ceo_cik,
            "CEO",
            f"{ceo_cik}-25-000001",
            ccy="CNY",
            shares=Decimal(44_656_022_966),
            dei=None,
            eps=None,
        ),
        # SNPTY: 121,071,209,646 / 100 = 1,210,712,096.46
        _bulk_row(
            snpty_cik,
            "SNPTY",
            f"{snpty_cik}-25-000001",
            ccy="CNY",
            shares=Decimal(121_071_209_646),
            dei=None,
            eps=None,
        ),
        # UNK: unresolved ADR -> _adr columns stay None, native ordinary preserved!
        _bulk_row(unk_cik, "UNK", f"{unk_cik}-25-000001", ccy="EUR", shares=Decimal(500_000_000)),
        # AAPL: US 10-K -> NOT_APPLICABLE, passes straight through
        _bulk_row(
            aapl_cik,
            "AAPL",
            f"{aapl_cik}-25-000001",
            form="10-K",
            ccy="USD",
            shares=Decimal(15_408_095_000),
            dei=Decimal(15_115_823_000),
            eps=Decimal("6.08"),
        ),
    ]

    conv = apply_adr_ratios_to_bulk_rows(rows, adr_table, replace_primary_share_columns=False)
    by_sym = {r["symbols"][0]: r for r in conv.records}

    # TSM: total dollar figures strictly unchanged!
    tsm = by_sym["TSM"]
    assert tsm["revenue"] == "2894308000000"
    assert tsm["net_income"] == "1000000000000"
    assert tsm["total_assets"] == "6000000000000"
    assert tsm["diluted_shares"] == "25929400000"
    assert tsm["diluted_shares_ordinary"] == "25929400000"
    assert tsm["diluted_shares_adr"] == "5185880000"
    assert tsm["dei_shares_outstanding_adr"] == "5186414200"
    assert tsm["eps_diluted_adr"] == "192.85"
    assert tsm["share_basis"] == SecShareBasis.ADR_EQUIVALENT_SHARES.value
    assert tsm["ordinary_shares_per_adr"] == "5"
    assert tsm["adr_ratio_status"] == "RESOLVED"

    # BABA: EPS already per-ADS -> NOT multiplied by 8 again!
    baba = by_sym["BABA"]
    assert baba["diluted_shares_adr"] == "2639250000"
    assert baba["eps_diluted_adr"] == "37.89"
    assert json.loads(baba["adr_provenance_json"])["eps_basis"] == "already_adr_equivalent"

    # CEO & SNPTY: 100x reduction
    assert by_sym["CEO"]["diluted_shares_adr"] == "446560229.66"
    assert by_sym["SNPTY"]["diluted_shares_adr"] == "1210712096.46"

    # UNK: fail-closed None for _adr columns, ordinary preserved
    assert by_sym["UNK"]["diluted_shares_adr"] is None
    assert by_sym["UNK"]["diluted_shares_ordinary"] == "500000000"
    assert by_sym["UNK"]["share_basis"] == SecShareBasis.UNKNOWN.value

    # AAPL: NOT_APPLICABLE passes through cleanly
    assert by_sym["AAPL"]["adr_ratio_status"] == "NOT_APPLICABLE"
    assert by_sym["AAPL"]["diluted_shares_adr"] == "15408095000"

    # replace_primary_share_columns=True overwrites primary share/eps columns & keeps *_ordinary
    conv_rep = apply_adr_ratios_to_bulk_rows(rows, adr_table, replace_primary_share_columns=True)
    rep_sym = {r["symbols"][0]: r for r in conv_rep.records}
    assert rep_sym["TSM"]["diluted_shares"] == "5185880000"
    assert rep_sym["TSM"]["diluted_shares_ordinary"] == "25929400000"
    assert rep_sym["TSM"]["eps_diluted"] == "192.85"
    assert rep_sym["TSM"]["revenue"] == "2894308000000"
    assert rep_sym["UNK"]["diluted_shares"] is None

    # USD-translated conversion also translates eps_diluted_usd cleanly without touching revenue_usd
    usd_res = translate_bulk_fundamentals_to_usd(
        [rows[5]]  # AAPL native USD
    )
    usd_conv = apply_adr_ratios_to_usd_rows(usd_res.rows, adr_table)
    assert usd_conv.is_usd is True
    assert usd_conv.records[0]["eps_diluted_usd_adr"] == "6.08"

    # Cross-verification against yfinance catches PAGS 1000x error and corroborates TSM/BABA
    pags_chk = cross_verify_shares_with_yfinance(
        cik="0001712807",
        symbol="PAGS",
        sec_ordinary_shares=Decimal(332_174_824_000),
        ordinary_shares_per_adr=Decimal(1),
        adr_ratio_status="DIRECT_ORDINARY",
        yf_shares_outstanding=YFinanceSymbolFundamentals(
            symbol="PAGS",
            valuation=YFinanceValuationSnapshot(shares_outstanding=320_000_000.0),
        ),
    )
    assert pags_chk.status == "SCALE_MISMATCH_VS_YFINANCE"
    assert pags_chk.is_1000x_scale_suspect is True

    ds_checks = cross_verify_dataset_with_yfinance(
        [rows[0], rows[1], rows[4]],
        adr_table,
        {
            "TSM": YFinanceSymbolFundamentals(
                symbol="TSM",
                valuation=YFinanceValuationSnapshot(shares_outstanding=5_186_000_000.0),
            ),
            "BABA": YFinanceSymbolFundamentals(
                symbol="BABA",
                valuation=YFinanceValuationSnapshot(shares_outstanding=2_380_000_000.0),
            ),
            "UNK": YFinanceSymbolFundamentals(
                symbol="UNK",
                valuation=YFinanceValuationSnapshot(shares_outstanding=50_000_000.0),
            ),
        },
    )
    chk_by_sym = {c.symbol: c for c in ds_checks}
    assert chk_by_sym["TSM"].status == "CORROBORATED"
    assert chk_by_sym["BABA"].status == "CORROBORATED"
    assert chk_by_sym["UNK"].status == "UNRESOLVED_ADR_RATIO_VS_YFINANCE"
    assert chk_by_sym["UNK"].implied_shares_per_yf == Decimal(10)
    assert chk_by_sym["UNK"].ordinary_shares_per_adr is None


# ---------------------------------------------------------------------------
# 4. End-to-End Bulk Dataset + USD + ADR Conversion & CLI Subcommands
# ---------------------------------------------------------------------------


def test_bulk_project_and_cli_adr_pipeline_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tsm_cik = "0001046179"
    tsm_acc = f"{tsm_cik}-25-000001"
    cf_zip = tmp_path / "companyfacts.zip"
    sub_zip = tmp_path / "submissions.zip"

    cf_payload = {
        "cik": int(tsm_cik),
        "entityName": "TSMC",
        "facts": {
            "ifrs-full": {
                "Revenue": {
                    "units": {
                        "TWD": [
                            _d(
                                2_894_308_000_000,
                                tsm_acc,
                                "20-F",
                                2024,
                                "FY",
                                "2024-01-01",
                                "2024-12-31",
                                "2025-04-17",
                            )
                        ],
                        "USD": [
                            _d(
                                90_000_000_000,
                                tsm_acc,
                                "20-F",
                                2024,
                                "FY",
                                "2024-01-01",
                                "2024-12-31",
                                "2025-04-17",
                            )
                        ],
                    }
                },
                "ProfitLoss": {
                    "units": {
                        "TWD": [
                            _d(
                                1_000_000_000_000,
                                tsm_acc,
                                "20-F",
                                2024,
                                "FY",
                                "2024-01-01",
                                "2024-12-31",
                                "2025-04-17",
                            )
                        ],
                        "USD": [
                            _d(
                                31_000_000_000,
                                tsm_acc,
                                "20-F",
                                2024,
                                "FY",
                                "2024-01-01",
                                "2024-12-31",
                                "2025-04-17",
                            )
                        ],
                    }
                },
                "AdjustedWeightedAverageShares": {
                    "units": {
                        "shares": [
                            _d(
                                25_929_400_000,
                                tsm_acc,
                                "20-F",
                                2024,
                                "FY",
                                "2024-01-01",
                                "2024-12-31",
                                "2025-04-17",
                            )
                        ]
                    }
                },
                "DilutedEarningsLossPerShare": {
                    "units": {
                        "TWD/shares": [
                            _d(
                                Decimal("38.57"),
                                tsm_acc,
                                "20-F",
                                2024,
                                "FY",
                                "2024-01-01",
                                "2024-12-31",
                                "2025-04-17",
                            )
                        ]
                    }
                },
            }
        },
    }
    sub_payload = _sub_payload(
        tsm_cik,
        "TSMC",
        ["TSM"],
        [(tsm_acc, "20-F", "2025-04-17", "2024-12-31", "tsm20f.htm", "2025-04-17T12:00:00.000Z")],
    )
    with zipfile.ZipFile(cf_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"CIK{tsm_cik}.json", json.dumps(cf_payload))
    with zipfile.ZipFile(sub_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"CIK{tsm_cik}.json", json.dumps(sub_payload))

    tsm_url = "https://www.sec.gov/Archives/edgar/data/1046179/000104617925000001/tsm20f.htm"
    opener = _FakeOpener(
        {
            tsm_url: [
                _FakeHttpResp(
                    200,
                    _make_20f_html(
                        "<p>Securities registered pursuant to Section 12(b) of the Act:</p>"
                        "<p>American Depositary Shares, each representing five Common Shares</p>"
                    ),
                )
            ]
        }
    )

    def _http_factory(
        user_agent: str, *, limiter: Any = None, max_attempts: int = 3
    ) -> SecHttpClient:
        return SecHttpClient(
            user_agent,
            opener=opener,
            limiter=limiter,
            max_attempts=max_attempts,
            sleep=lambda _: None,
        )

    monkeypatch.setattr("ohmydata.providers.sec.cli.SecHttpClient", _http_factory)

    ciks_file = tmp_path / "adr_ciks.txt"
    ciks_file.write_text(f"{tsm_cik}\n", encoding="utf-8")
    adr_ds = tmp_path / "adr-ratios"
    rc = cli_main(
        [
            "sec",
            "financials",
            "fetch-adr-ratios",
            "--submissions-zip",
            str(sub_zip),
            "--universe-ciks",
            str(ciks_file),
            "--output",
            str(adr_ds),
            "--user-agent",
            "OMDTest/1.0 (test@example.invalid)",
            "--strict-resolved",
            "--json",
        ]
    )
    assert rc == 0

    # One-shot build_bulk_companyfacts_dataset with USD + ADR adjustment
    nat_dir = tmp_path / "bulk-nat"
    usd_dir = tmp_path / "bulk-usd"
    adr_out = tmp_path / "bulk-usd-adr"
    manifest = build_bulk_companyfacts_dataset(
        cf_zip,
        sub_zip,
        nat_dir,
        usd_output_dir=usd_dir,
        adr_output_dir=adr_out,
        adr_ratios=adr_ds,
        replace_primary_share_columns=True,
        auto_fetch_fx=False,
    )
    assert manifest["adr_dataset"]["dataset_schema"] == ADR_ADJUSTED_USD_DATASET_SCHEMA
    assert validate_adr_adjusted_fundamentals_dataset(adr_out) == manifest["adr_dataset"]

    usd_rows = pq.read_table(usd_dir / "fundamentals_usd.parquet").to_pylist()
    rows = pq.read_table(adr_out / "fundamentals_usd_adr.parquet").to_pylist()
    assert len(rows) == 1
    assert len(usd_rows) == 1
    row = rows[0]
    usd_row = usd_rows[0]
    assert row["revenue_usd"] == usd_row["revenue_usd"]
    assert row["net_income_usd"] == usd_row["net_income_usd"]
    assert row["diluted_shares"] == "5185880000"
    assert row["diluted_shares_ordinary"] == "25929400000"
    assert row["ordinary_shares_per_adr"] == "5"
    assert row["share_basis"] == "adr_equivalent_shares"
    # TWD 38.57 * implied FX (~0.0310477...) * 5 = ~5.98756 USD/ADS (34-digit Decimal precision)
    from decimal import localcontext

    with localcontext() as ctx:
        ctx.prec = 34
        expected_eps = Decimal(usd_row["eps_diluted_usd"]) * Decimal(5)
    assert Decimal(row["eps_diluted_usd"]) == expected_eps

    nat_adr_sdk = tmp_path / "sdk-nat-adr"
    sdk_manifest = build_adr_adjusted_fundamentals_dataset(
        nat_dir, nat_adr_sdk, adr_ratios=adr_ds, replace_primary_share_columns=False
    )
    assert sdk_manifest["dataset_schema"] == ADR_ADJUSTED_FUNDAMENTALS_DATASET_SCHEMA
    sdk_rows = pq.read_table(nat_adr_sdk / "fundamentals_adr.parquet").to_pylist()
    assert sdk_rows[0]["diluted_shares"] == "25929400000"
    assert sdk_rows[0]["diluted_shares_adr"] == "5185880000"

    # Standalone CLI apply-adr-ratios on native bulk dataset
    nat_adr_out = tmp_path / "bulk-nat-adr"
    rc2 = cli_main(
        [
            "sec",
            "financials",
            "apply-adr-ratios",
            "--bulk-dataset",
            str(nat_dir),
            "--adr-ratios",
            str(adr_ds),
            "--output",
            str(nat_adr_out),
            "--json",
        ]
    )
    assert rc2 == 0
    assert (
        validate_adr_adjusted_fundamentals_dataset(nat_adr_out)["dataset_schema"]
        == ADR_ADJUSTED_FUNDAMENTALS_DATASET_SCHEMA
    )

    # Tampering fails validation
    pq_file = nat_adr_out / "fundamentals_adr.parquet"
    pq_file.write_bytes(pq_file.read_bytes() + b"x")
    with pytest.raises(ValueError, match="hash or size mismatch"):
        validate_adr_adjusted_fundamentals_dataset(nat_adr_out)

    # CLI bulk-project --adr-ratios --adr-output and translate-usd --adr-ratios --adr-output
    cli_nat = tmp_path / "cli-nat"
    cli_usd = tmp_path / "cli-usd"
    cli_adr = tmp_path / "cli-adr"
    rc3 = cli_main(
        [
            "sec",
            "financials",
            "bulk-project",
            "--companyfacts-zip",
            str(cf_zip),
            "--submissions-zip",
            str(sub_zip),
            "--output",
            str(cli_nat),
            "--usd-output",
            str(cli_usd),
            "--adr-output",
            str(cli_adr),
            "--adr-ratios",
            str(adr_ds),
            "--no-auto-fx",
            "--json",
        ]
    )
    assert rc3 == 0
    assert (
        validate_adr_adjusted_fundamentals_dataset(cli_adr)["dataset_schema"]
        == ADR_ADJUSTED_USD_DATASET_SCHEMA
    )

    cli_t_usd = tmp_path / "cli-t-usd"
    cli_t_adr = tmp_path / "cli-t-adr"
    rc4 = cli_main(
        [
            "sec",
            "financials",
            "translate-usd",
            "--bulk-dataset",
            str(cli_nat),
            "--output",
            str(cli_t_usd),
            "--adr-output",
            str(cli_t_adr),
            "--adr-ratios",
            str(adr_ds),
            "--replace-primary-share-columns",
            "--no-auto-fx",
            "--json",
        ]
    )
    assert rc4 == 0
    t_rows = pq.read_table(cli_t_adr / "fundamentals_usd_adr.parquet").to_pylist()
    assert t_rows[0]["diluted_shares"] == "5185880000"

    # Fail-fast when --adr-ratios is omitted with --adr-output
    rc_bad = cli_main(
        [
            "sec",
            "financials",
            "bulk-project",
            "--companyfacts-zip",
            str(cf_zip),
            "--submissions-zip",
            str(sub_zip),
            "--output",
            str(tmp_path / "bad-nat"),
            "--adr-output",
            str(tmp_path / "bad-adr"),
            "--json",
        ]
    )
    assert rc_bad == 2

    # fetch-adr-ratios returns exit code 1 when HTTP fails (C-SILENT-FAIL)
    def _failing_factory(
        user_agent: str, *, limiter: Any = None, max_attempts: int = 3
    ) -> SecHttpClient:
        return SecHttpClient(
            user_agent,
            opener=_FakeOpener({}),
            limiter=limiter,
            max_attempts=max_attempts,
            sleep=lambda _: None,
        )

    monkeypatch.setattr("ohmydata.providers.sec.cli.SecHttpClient", _failing_factory)
    rc_fail = cli_main(
        [
            "sec",
            "financials",
            "fetch-adr-ratios",
            "--submissions-zip",
            str(sub_zip),
            "--universe-ciks",
            str(ciks_file),
            "--output",
            str(tmp_path / "adr-fail"),
            "--user-agent",
            "OMDTest/1.0 (test@example.invalid)",
            "--json",
        ]
    )
    assert rc_fail == 1


def test_adr_parser_historical_abbrev_and_compound_hundred() -> None:
    """Sentence splitting must survive abbreviations and 'hundred <class> ordinary shares'."""
    p1 = parse_sec_adr_ratio_from_document(
        _make_20f_html(
            "<p>Effective Dec. 19, 2022, the ratio was changed from one ordinary share per ADS "
            "to eight ordinary shares per ADS.</p>"
            "<p>Each ADS represents eight ordinary shares.</p>"
        ),
        form="20-F",
    )
    assert p1.status == SecAdrRatioStatus.RESOLVED
    assert p1.ordinary_shares_per_adr == Decimal(8)

    p2 = parse_sec_adr_ratio_from_document(
        _make_20f_html("<p>Each ADS represents one hundred non-voting ordinary shares.</p>"),
        form="20-F",
    )
    assert p2.status == SecAdrRatioStatus.RESOLVED
    assert p2.ordinary_shares_per_adr == Decimal(100)


def test_adr_table_domestic_fpi_switch_and_double_amendment() -> None:
    """Domestic 10-K/10-Q stay NOT_APPLICABLE; double 20-F/A inherits base 20-F ratio."""
    cik = "0001999999"
    rec_20f = SecAdrRatioRecord(
        cik=cik,
        symbols=("SWCH",),
        form="20-F",
        accession_number="0001999999-23-000001",
        filing_date=date(2023, 4, 1),
        period_end=date(2022, 12, 31),
        accepted_at=datetime(2023, 4, 1, 12, 0, tzinfo=UTC),
        primary_document="f20.htm",
        document_url="https://www.sec.gov/Archives/edgar/data/1999999/000199999923000001/f20.htm",
        status=SecAdrRatioStatus.RESOLVED,
        ordinary_shares_per_adr=Decimal(5),
        share_basis=SecShareBasis.ORDINARY_SHARES,
        ratio_source="sec_20f_text",
    )
    rec_a1 = SecAdrRatioRecord(
        cik=cik,
        symbols=("SWCH",),
        form="20-F/A",
        accession_number="0001999999-23-000002",
        filing_date=date(2023, 5, 1),
        period_end=date(2022, 12, 31),
        accepted_at=datetime(2023, 5, 1, 12, 0, tzinfo=UTC),
        primary_document="f20a1.htm",
        document_url="https://www.sec.gov/Archives/edgar/data/1999999/000199999923000002/f20a1.htm",
        status=SecAdrRatioStatus.UNKNOWN,
        ordinary_shares_per_adr=None,
        share_basis=SecShareBasis.UNKNOWN,
        ratio_source=None,
    )
    rec_a2 = SecAdrRatioRecord(
        cik=cik,
        symbols=("SWCH",),
        form="20-F/A",
        accession_number="0001999999-23-000003",
        filing_date=date(2023, 6, 1),
        period_end=date(2022, 12, 31),
        accepted_at=datetime(2023, 6, 1, 12, 0, tzinfo=UTC),
        primary_document="f20a2.htm",
        document_url="https://www.sec.gov/Archives/edgar/data/1999999/000199999923000003/f20a2.htm",
        status=SecAdrRatioStatus.UNKNOWN,
        ordinary_shares_per_adr=None,
        share_basis=SecShareBasis.UNKNOWN,
        ratio_source=None,
    )
    table = SecAdrRatioTable.from_records([rec_20f, rec_a1, rec_a2])

    # Pre-20-F and post-20-F domestic forms stay NOT_APPLICABLE.
    pre_dom = table.lookup_for_filing(
        cik,
        accession_number="0001999999-22-000001",
        accepted_at=datetime(2022, 3, 1, 12, 0, tzinfo=UTC),
        form="10-K",
        report_date=date(2021, 12, 31),
    )
    post_dom = table.lookup_for_filing(
        cik,
        accession_number="0001999999-24-000001",
        accepted_at=datetime(2024, 3, 1, 12, 0, tzinfo=UTC),
        form="10-Q",
        report_date=date(2024, 3, 31),
    )
    assert pre_dom.status == "NOT_APPLICABLE"
    assert post_dom.status == "NOT_APPLICABLE"

    # Double 20-F/A inherits the verified base 20-F ratio across two UNKNOWN amendments.
    res_a2 = table.lookup_for_filing(
        cik,
        accession_number="0001999999-23-000003",
        accepted_at=datetime(2023, 6, 1, 12, 0, tzinfo=UTC),
        form="20-F/A",
        report_date=date(2022, 12, 31),
    )
    assert res_a2.status == "RESOLVED"
    assert res_a2.ordinary_shares_per_adr == Decimal(5)
    assert res_a2.source_accession == "0001999999-23-000001"


def test_adr_dataset_cache_snapshot_and_cli_fail_fast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cache validates form/accepted_at, snapshot failures propagate, and CLI fails fast."""
    cik = "0001046179"
    acc = "0001046179-24-000010"
    doc = "tsm20f.htm"
    url1 = "https://www.sec.gov/Archives/edgar/data/1046179/000104617924000010/tsm20f.htm"
    sub_zip = tmp_path / "submissions.zip"
    with zipfile.ZipFile(sub_zip, "w") as zf:
        zf.writestr(
            f"CIK{cik}.json",
            json.dumps(
                _sub_payload(
                    cik,
                    "TSMC",
                    ["TSM"],
                    [(acc, "20-F", "2024-04-18", "2023-12-31", doc, "2024-04-18T12:00:00.000Z")],
                )
            ),
        )

    cache_dir = tmp_path / "cache"
    opener1 = _FakeOpener(
        {url1: [_FakeHttpResp(200, _make_20f_html("<p>Each ADS represents 5 common shares.</p>"))]}
    )
    client1 = SecHttpClient(
        "OMDTest/1.0 (test@example.invalid)",
        opener=opener1,
        limiter=SecRateLimiter(10.0, sleep=lambda _: None),
        max_attempts=1,
        sleep=lambda _: None,
    )
    res1 = fetch_sec_adr_ratios_from_submissions_zip(
        sub_zip,
        http_client=client1,
        ciks=[cik],
        cache_dir=cache_dir,
        utc_now=lambda: datetime(2026, 4, 1, tzinfo=UTC),
    )
    assert len(opener1.calls) == 1
    assert res1.table.iter_records()[0].ordinary_shares_per_adr == Decimal(5)

    # Update accepted_at in submissions.zip with same accession -> must invalidate cache and refetch.
    with zipfile.ZipFile(sub_zip, "w") as zf:
        zf.writestr(
            f"CIK{cik}.json",
            json.dumps(
                _sub_payload(
                    cik,
                    "TSMC",
                    ["TSM"],
                    [(acc, "20-F", "2024-04-19", "2023-12-31", doc, "2024-04-19T12:00:00.000Z")],
                )
            ),
        )
    opener2 = _FakeOpener(
        {url1: [_FakeHttpResp(200, _make_20f_html("<p>Each ADS represents 8 common shares.</p>"))]}
    )
    client2 = SecHttpClient(
        "OMDTest/1.0 (test@example.invalid)",
        opener=opener2,
        limiter=SecRateLimiter(10.0, sleep=lambda _: None),
        max_attempts=1,
        sleep=lambda _: None,
    )
    res2 = fetch_sec_adr_ratios_from_submissions_zip(
        sub_zip,
        http_client=client2,
        ciks=[cik],
        cache_dir=cache_dir,
        utc_now=lambda: datetime(2026, 4, 1, tzinfo=UTC),
    )
    assert len(opener2.calls) == 1
    assert res2.table.iter_records()[0].ordinary_shares_per_adr == Decimal(8)

    # SnapshotStore OSError must propagate rather than turning into FETCH_FAILED.
    snap = SnapshotStore(tmp_path / "snaps")
    monkeypatch.setattr(
        snap, "observe", lambda *args, **kwargs: (_ for _ in ()).throw(OSError("disk full"))
    )
    opener3 = _FakeOpener(
        {url1: [_FakeHttpResp(200, _make_20f_html("<p>Each ADS represents 8 common shares.</p>"))]}
    )
    client3 = SecHttpClient(
        "OMDTest/1.0 (test@example.invalid)",
        opener=opener3,
        limiter=SecRateLimiter(10.0, sleep=lambda _: None),
        max_attempts=1,
        sleep=lambda _: None,
    )
    with pytest.raises(OSError, match="disk full"):
        fetch_sec_adr_ratios_from_submissions_zip(
            sub_zip,
            http_client=client3,
            ciks=[cik],
            snapshot_store=snap,
            utc_now=lambda: datetime(2026, 4, 1, tzinfo=UTC),
        )

    # Dataset validation rejects corrupted RESOLVED non-positive / NaN / invalid ratios.
    ds_dir = tmp_path / "adr-ds"
    manifest = write_adr_ratios_dataset(ds_dir, res1)
    pq_path = ds_dir / "adr_ratios.parquet"
    m_path = ds_dir / "manifest.json"
    tbl = pq.read_table(pq_path)
    data = tbl.to_pydict()
    for bad_ratio in ("0", "NaN", "bad"):
        bad_data = {**data, "ordinary_shares_per_adr": [bad_ratio]}
        pq.write_table(pa.Table.from_pydict(bad_data, schema=tbl.schema), pq_path)
        bad_manifest = json.loads(json.dumps(manifest))
        bad_manifest["files"]["adr_ratios.parquet"]["sha256"] = hashlib.sha256(
            pq_path.read_bytes()
        ).hexdigest()
        bad_manifest["files"]["adr_ratios.parquet"]["bytes"] = pq_path.stat().st_size
        m_path.write_text(json.dumps(bad_manifest), encoding="utf-8")
        with pytest.raises(ValueError, match="ordinary_shares_per_adr"):
            validate_adr_ratios_dataset(ds_dir)

    # CLI translate-usd fails fast (code 2) on missing --adr-ratios before any FX call.
    cf_zip = tmp_path / "cf.zip"
    with zipfile.ZipFile(cf_zip, "w") as zf:
        zf.writestr(
            f"CIK{cik}.json",
            json.dumps(
                {
                    "cik": cik,
                    "entityName": "TSMC",
                    "facts": {
                        "us-gaap": {
                            "Revenues": {
                                "units": {
                                    "USD": [
                                        _d(
                                            100_000_000,
                                            acc,
                                            "20-F",
                                            2023,
                                            "FY",
                                            "2023-01-01",
                                            "2023-12-31",
                                            "2024-04-18",
                                        )
                                    ]
                                }
                            }
                        }
                    },
                }
            ),
        )
    nat_ds = tmp_path / "nat-ds"
    build_bulk_companyfacts_dataset(cf_zip, sub_zip, nat_ds)
    rc_bad_t = cli_main(
        [
            "sec",
            "financials",
            "translate-usd",
            "--bulk-dataset",
            str(nat_ds),
            "--output",
            str(tmp_path / "usd-out"),
            "--adr-output",
            str(tmp_path / "adr-out"),
            "--adr-ratios",
            str(tmp_path / "does-not-exist"),
            "--json",
        ]
    )
    assert rc_bad_t == 2


def test_adr_parser_direct_ordinary_and_new_real_adr_patterns() -> None:
    """Verify 20-F 12(b) direct ordinary detection and real FPI ADR cover/historical phrasings."""
    # Direct ordinary (1:1): ASML / SPOT / STM / ICLR / PHG / PAGS real shapes
    asml = parse_sec_adr_ratio_from_document(
        _make_20f_html(
            "<p>Securities registered or to be registered pursuant to Section 12(b) of the Act:</p>"
            "<p>Ordinary Shares ASML The Nasdaq Stock Market LLC</p>"
            "<p>Securities registered or to be registered pursuant to Section 12(g) of the Act: None</p>"
            "<p>Our New York Shares are listed on Nasdaq.</p>"
        ),
        form="20-F",
    )
    assert asml.status == SecAdrRatioStatus.DIRECT_ORDINARY
    assert asml.ordinary_shares_per_adr == Decimal(1)

    spot = parse_sec_adr_ratio_from_document(
        _make_20f_html(
            "<p>Securities registered or to be registered, pursuant to Section 12(b) of the Act</p>"
            "<p>Ordinary Shares (par value EUR 0.000625) SPOT New York Stock Exchange</p>"
            "<p>Securities registered or to be registered pursuant to Section 12(g) of the Act: None</p>"
            "<p>Item 12D. American Depositary Shares Not applicable.</p>"
        ),
        form="20-F",
    )
    assert spot.status == SecAdrRatioStatus.DIRECT_ORDINARY
    assert spot.ordinary_shares_per_adr == Decimal(1)

    iclr = parse_sec_adr_ratio_from_document(
        _make_20f_html(
            "<p>Securities registered or to be registered pursuant to Section 12(b) of the Act:</p>"
            "<p>ORDINARY SHARES, PAR VALUE EUR 0.06 EACH ICLR NASDAQ Global Select Market</p>"
            "<p>Indicate the number of outstanding shares of each of the issuer's classes of capital stock: 76,567,325</p>"
            "<p>ICON plc's ADR program was terminated on January 31, 2013.</p>"
        ),
        form="20-F",
    )
    assert iclr.status == SecAdrRatioStatus.DIRECT_ORDINARY
    assert iclr.ordinary_shares_per_adr == Decimal(1)

    phg_pags = parse_sec_adr_ratio_from_document(
        _make_20f_html(
            "<p>Securities registered or to be registered pursuant to Section 12 (b) of the Act.</p>"
            "<p>Class A common shares, par value US$0.000025 PAGS New York Stock Exchange</p>"
            "<p>Securities for which there is a reporting obligation pursuant to Section 15 (d) of the Act: None</p>"
        ),
        form="20-F/A",
    )
    assert phg_pags.status == SecAdrRatioStatus.DIRECT_ORDINARY
    assert phg_pags.ordinary_shares_per_adr == Decimal(1)

    ny_reg = parse_sec_adr_ratio_from_document(
        _make_20f_html(
            "<p>Securities registered or to be registered pursuant to Section 12(b) of the Act:</p>"
            "<p>New York Registry Shares PHG New York Stock Exchange</p>"
            "<p>Securities registered or to be registered pursuant to Section 12(g) of the Act: None</p>"
        ),
        form="20-F",
    )
    assert ny_reg.status == SecAdrRatioStatus.DIRECT_ORDINARY
    assert ny_reg.ordinary_shares_per_adr == Decimal(1)

    # Negative: Debt-only Section 12(b) must NOT match trailing checkbox "capital or common stock".
    debt_only = parse_sec_adr_ratio_from_document(
        _make_20f_html(
            "<p>Securities registered or to be registered pursuant to Section 12(b) of the Act:</p>"
            "<p>5.50% Senior Notes due 2030 DEBT New York Stock Exchange</p>"
            "<p>Indicate the number of outstanding shares of each of the issuer's classes of capital or common stock: 100,000,000</p>"
        ),
        form="20-F",
    )
    assert debt_only.status == SecAdrRatioStatus.UNKNOWN

    # TM, DEO, PBR, TS real ADR patterns
    tm = parse_sec_adr_ratio_from_document(
        _make_20f_html(
            "<p>Securities registered or to be registered pursuant to Section 12(b) of the Act:</p>"
            "<p>American Depositary Shares * TM New York Stock Exchange</p>"
            "<p>* Each American Depositary Share representing ten shares of the registrant\u2019s Common Stock.</p>"
        ),
        form="20-F",
    )
    assert tm.status == SecAdrRatioStatus.RESOLVED
    assert tm.ordinary_shares_per_adr == Decimal(10)

    deo = parse_sec_adr_ratio_from_document(
        _make_20f_html(
            "<p>Diageo ADSs, representing four Diageo ordinary shares each, are listed on the NYSE.</p>"
        ),
        form="20-F",
    )
    assert deo.status == SecAdrRatioStatus.RESOLVED
    assert deo.ordinary_shares_per_adr == Decimal(4)

    pbr = parse_sec_adr_ratio_from_document(
        _make_20f_html(
            "<p>Petrobras American Depositary Shares, or ADSs (evidenced by American Depositary Receipts, "
            "or ADRs), each representing two Common Shares PBR New York Stock Exchange</p>"
            "<p>Petrobras American Depositary Shares (as evidenced by American Depositary Receipts), "
            "each representing two Preferred Shares PBRA New York Stock Exchange</p>"
        ),
        form="20-F",
    )
    assert pbr.status == SecAdrRatioStatus.RESOLVED
    assert pbr.ordinary_shares_per_adr == Decimal(2)

    ts = parse_sec_adr_ratio_from_document(
        _make_20f_html(
            "<p>\u201cADSs\u201d refers to the American Depositary Shares, which are evidenced by "
            "American Depositary Receipts, and represent two shares each.</p>"
        ),
        form="20-F",
    )
    assert ts.status == SecAdrRatioStatus.RESOLVED
    assert ts.ordinary_shares_per_adr == Decimal(2)

    # HSBC 2024 "Depository" spelling variant (must resolve 5 and never fall through to DIRECT_ORDINARY)
    hsbc_2024 = parse_sec_adr_ratio_from_document(
        _make_20f_html(
            "<p>Securities registered or to be registered pursuant to Section 12(b) of the Act:</p>"
            "<p>Ordinary Shares HSBA London Stock Exchange * American Depository Shares, "
            "each representing 5 Ordinary Shares HSBC New York Stock Exchange</p>"
            "<p>Securities registered or to be registered pursuant to Section 12(g) of the Act: None</p>"
        ),
        form="20-F",
    )
    assert hsbc_2024.status == SecAdrRatioStatus.RESOLVED
    assert hsbc_2024.ordinary_shares_per_adr == Decimal(5)

    hsbc_depository_unknown = parse_sec_adr_ratio_from_document(
        _make_20f_html(
            "<p>Securities registered or to be registered pursuant to Section 12(b) of the Act:</p>"
            "<p>Ordinary Shares XYZ LSE American Depository Shares XYZ NYSE</p>"
            "<p>Securities registered or to be registered pursuant to Section 12(g) of the Act: None</p>"
        ),
        form="20-F",
    )
    assert hsbc_depository_unknown.status == SecAdrRatioStatus.UNKNOWN

    # CX (Cemex CPOs): must NOT conflate 10 CPOs with 10 underlying Series A/B ordinary shares.
    cx = parse_sec_adr_ratio_from_document(
        _make_20f_html(
            "<p>Ordinary Participation Certificates (CPOs), each CPO representing two Series A shares "
            "and one Series B share, traded in the form of American Depositary Shares, or ADSs, "
            "each ADS representing ten CPOs. CX New York Stock Exchange</p>"
        ),
        form="20-F",
    )
    assert cx.status == SecAdrRatioStatus.UNKNOWN

    # Historical ratio-change clauses (TCOM, EDU, HIMX, TAL)
    tcom = parse_sec_adr_ratio_from_document(
        _make_20f_html(
            "<p>American depositary shares (each representing one ordinary share) TCOM Nasdaq</p>"
            "<p>Concurrently, we effected a proportionate change in our ADS to ordinary share ratio "
            "from eight ADSs representing one ordinary share to one ADS representing one ordinary share.</p>"
        ),
        form="20-F",
    )
    assert tcom.status == SecAdrRatioStatus.RESOLVED
    assert tcom.ordinary_shares_per_adr == Decimal(1)

    edu = parse_sec_adr_ratio_from_document(
        _make_20f_html(
            "<p>Effective on April 8, 2022, the ratio of ADSs to our common shares was changed "
            "from one ADS representing one common share to one ADS representing ten common shares.</p>"
        ),
        form="20-F",
    )
    assert edu.status == SecAdrRatioStatus.RESOLVED
    assert edu.ordinary_shares_per_adr == Decimal(10)

    himx = parse_sec_adr_ratio_from_document(
        _make_20f_html(
            "<p>ADSs refers to our American depositary shares, each of which represents two ordinary shares.</p>"
            "<p>And (iii) a change in our ADS ratio from one ADS representing one ordinary share "
            "to one ADS representing two ordinary shares.</p>"
        ),
        form="20-F",
    )
    assert himx.status == SecAdrRatioStatus.RESOLVED
    assert himx.ordinary_shares_per_adr == Decimal(2)

    tal = parse_sec_adr_ratio_from_document(
        _make_20f_html(
            "<p>Effective on August 16, 2017, we adjusted the ratio of our ADSs to Class A common shares "
            "from one ADS representing two Class A common shares to three ADSs representing one Class A common share.</p>"
        ),
        form="20-F",
    )
    assert tal.status == SecAdrRatioStatus.RESOLVED
    assert tal.ordinary_shares_per_adr == Decimal("0.333333333333333333")


def test_adr_fetch_incomplete_read_oversize_cover_and_cache_version(tmp_path: Path) -> None:
    """IncompleteRead retries cleanly, stale cache version invalidates, and oversized covers stream."""

    class _StreamTruncResp:
        def __init__(self, first_chunk: bytes) -> None:
            self.status = 200
            self.headers = Message()
            self.headers["Content-Type"] = "text/html"
            self._sent = False
            self._first = first_chunk

        def read(self, size: int | None = None) -> bytes:
            if not self._sent:
                self._sent = True
                return self._first
            raise http.client.IncompleteRead(b"truncated")

        def close(self) -> None:
            return None

    class _RangeAwareOpener(_FakeOpener):
        def open(self, req: Any, timeout: float = 0) -> Any:
            if req.headers.get("Range") and self.routes.get("range"):
                item = self.routes["range"].pop(0)
                self.calls.append(req.full_url + "#range")
                return item
            return super().open(req, timeout=timeout)

    cik1 = "0001089113"
    acc1 = "0001089113-25-000040"
    doc1 = "hsbc.htm"
    url1 = "https://www.sec.gov/Archives/edgar/data/1089113/000108911325000040/hsbc.htm"
    cik2 = "0000937966"
    acc2 = "0000937966-25-000001"
    doc2 = "asml.htm"
    url2 = "https://www.sec.gov/Archives/edgar/data/937966/000093796625000001/asml.htm"

    sub_zip = tmp_path / "submissions.zip"
    with zipfile.ZipFile(sub_zip, "w") as zf:
        zf.writestr(
            f"CIK{cik1}.json",
            json.dumps(
                _sub_payload(
                    cik1,
                    "HSBC",
                    ["HSBC"],
                    [(acc1, "20-F", "2025-02-20", "2024-12-31", doc1, "2025-02-20T12:00:00.000Z")],
                )
            ),
        )
        zf.writestr(
            f"CIK{cik2}.json",
            json.dumps(
                _sub_payload(
                    cik2,
                    "ASML",
                    ["ASML"],
                    [(acc2, "20-F", "2025-02-20", "2024-12-31", doc2, "2025-02-20T12:00:00.000Z")],
                )
            ),
        )

    # Seed legacy cache without parser_version -> must invalidate & refetch as DIRECT_ORDINARY.
    cache_dir = tmp_path / "cache"
    legacy_path = cache_dir / f"cik={cik2}" / f"{acc2}.json"
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_path.write_text(
        json.dumps(
            {
                "cik": cik2,
                "symbols": ["ASML"],
                "form": "20-F",
                "accession_number": acc2,
                "filing_date": "2025-02-20",
                "period_end": "2024-12-31",
                "accepted_at": "2025-02-20T12:00:00+00:00",
                "primary_document": doc2,
                "document_url": url2,
                "status": "UNKNOWN",
                "ordinary_shares_per_adr": None,
                "share_basis": "UNKNOWN",
                "ratio_source": None,
                "candidate_ratios": [],
            }
        ),
        encoding="utf-8",
    )

    good_hsbc = _make_20f_html(
        "<p>American Depositary Shares, each representing 5 Ordinary Shares</p>" + ("x" * 70_000)
    )
    good_asml = _make_20f_html(
        "<p>Securities registered or to be registered pursuant to Section 12(b) of the Act:</p>"
        "<p>Ordinary Shares ASML Nasdaq</p>"
        "<p>Securities registered or to be registered pursuant to Section 12(g) of the Act: None</p>"
    )
    # Force oversize on HSBC: chunked > 96 KiB -> cover prefix resolves cleanly; Content-Length > 96 KiB + Range 206.
    oversize_body = _make_20f_html(
        "<p>American Depositary Shares, each representing 5 Ordinary Shares</p>" + (" " * 140_000)
    )
    clen_big_resp = _FakeHttpResp(200, b"", "text/html")
    del clen_big_resp.headers["Content-Length"]
    clen_big_resp.headers["Content-Length"] = "200000"
    range_206 = _FakeHttpResp(206, oversize_body[: 96 * 1024], "text/html")
    range_206.status = 206
    chunked_big = _FakeHttpResp(200, oversize_body, "text/html")
    del chunked_big.headers["Content-Length"]

    snap = SnapshotStore(tmp_path / "snaps")
    opener = _RangeAwareOpener(
        {
            url1: [_StreamTruncResp(good_hsbc[:200]), clen_big_resp],
            "range": [range_206],
            url2: [_FakeHttpResp(200, good_asml)],
        }
    )
    client = SecHttpClient(
        "OMDTest/1.0 (test@example.invalid)",
        opener=opener,
        limiter=SecRateLimiter(10.0, sleep=lambda _: None),
        max_attempts=2,
        sleep=lambda _: None,
    )
    res = fetch_sec_adr_ratios_from_submissions_zip(
        sub_zip,
        http_client=client,
        ciks=[cik1, cik2],
        cache_dir=cache_dir,
        snapshot_store=snap,
        max_document_bytes=96 * 1024,
        utc_now=lambda: datetime(2026, 5, 1, tzinfo=UTC),
    )
    by_cik = {r.cik: r for r in res.table.iter_records()}
    assert by_cik[cik1].status == SecAdrRatioStatus.RESOLVED
    assert by_cik[cik1].ordinary_shares_per_adr == Decimal(5)
    assert by_cik[cik2].status == SecAdrRatioStatus.DIRECT_ORDINARY
    assert by_cik[cik2].ordinary_shares_per_adr == Decimal(1)
    assert json.loads(legacy_path.read_text(encoding="utf-8"))["parser_version"]
    snap_jsons = [p.read_text(encoding="utf-8") for p in (tmp_path / "snaps").rglob("*.json")]
    assert any("sec-filing-cover-prefix-bytes-v1" in txt for txt in snap_jsons)
    assert any("sec-filing-document-bytes-v1" in txt for txt in snap_jsons)

    # Non-dict JSON in cache_dir must safely invalidate rather than raising AttributeError.
    (cache_dir / f"cik={cik2}" / f"{acc2}.json").write_text('["not-a-dict"]', encoding="utf-8")
    res_nondict = fetch_sec_adr_ratios_from_submissions_zip(
        sub_zip,
        http_client=SecHttpClient(
            "OMDTest/1.0 (test@example.invalid)",
            opener=_FakeOpener({url2: [_FakeHttpResp(200, good_asml)]}),
            limiter=SecRateLimiter(10.0, sleep=lambda _: None),
            max_attempts=1,
            sleep=lambda _: None,
        ),
        ciks=[cik2],
        cache_dir=cache_dir,
        utc_now=lambda: datetime(2026, 5, 1, tzinfo=UTC),
    )
    assert res_nondict.table.iter_records()[0].status == SecAdrRatioStatus.DIRECT_ORDINARY

    # Chunked oversized stream (no Content-Length) also resolves from cover prefix.
    res_chunked = fetch_sec_adr_ratios_from_submissions_zip(
        sub_zip,
        http_client=SecHttpClient(
            "OMDTest/1.0 (test@example.invalid)",
            opener=_FakeOpener({url1: [chunked_big]}),
            limiter=SecRateLimiter(10.0, sleep=lambda _: None),
            max_attempts=1,
            sleep=lambda _: None,
        ),
        ciks=[cik1],
        max_document_bytes=96 * 1024,
        utc_now=lambda: datetime(2026, 5, 1, tzinfo=UTC),
    )
    assert res_chunked.table.iter_records()[0].status == SecAdrRatioStatus.RESOLVED
    assert res_chunked.table.iter_records()[0].ordinary_shares_per_adr == Decimal(5)

    # Oversized Range-206 WITHOUT cover ratio must fail closed as FETCH_FAILED (no cache/snapshot).
    no_cover_clen = _FakeHttpResp(200, b"", "text/html")
    del no_cover_clen.headers["Content-Length"]
    no_cover_clen.headers["Content-Length"] = "200000"
    no_cover_206 = _FakeHttpResp(
        206,
        _make_20f_html("<p>No ratio disclosed in cover</p>" + ("z" * 100_000))[: 96 * 1024],
        "text/html",
    )
    no_cover_206.status = 206
    neg_cache = tmp_path / "neg-cache"
    neg_snap_dir = tmp_path / "neg-snaps"
    opener_206_fail = _RangeAwareOpener({url1: [no_cover_clen], "range": [no_cover_206]})
    res_206_fail = fetch_sec_adr_ratios_from_submissions_zip(
        sub_zip,
        http_client=SecHttpClient(
            "OMDTest/1.0 (test@example.invalid)",
            opener=opener_206_fail,
            limiter=SecRateLimiter(10.0, sleep=lambda _: None),
            max_attempts=1,
            sleep=lambda _: None,
        ),
        ciks=[cik1],
        cache_dir=neg_cache,
        snapshot_store=SnapshotStore(neg_snap_dir),
        max_document_bytes=96 * 1024,
        utc_now=lambda: datetime(2026, 5, 1, tzinfo=UTC),
    )
    assert res_206_fail.table.iter_records()[0].status == SecAdrRatioStatus.FETCH_FAILED
    assert not any(neg_cache.rglob("*.json"))
    assert not any(neg_snap_dir.rglob("edgar_adr_filing*"))

    # Direct fetch_filing_document must also reject 206 prefix with ResourceLimitError.
    no_cover_clen2 = _FakeHttpResp(200, b"", "text/html")
    del no_cover_clen2.headers["Content-Length"]
    no_cover_clen2.headers["Content-Length"] = "200000"
    range_206_b = _FakeHttpResp(206, oversize_body[: 96 * 1024], "text/html")
    range_206_b.status = 206
    client_direct_206 = SecHttpClient(
        "OMDTest/1.0 (test@example.invalid)",
        opener=_RangeAwareOpener({url1: [no_cover_clen2], "range": [range_206_b]}),
        limiter=SecRateLimiter(10.0, sleep=lambda _: None),
        max_attempts=1,
        sleep=lambda _: None,
    )
    with pytest.raises(ResourceLimitError, match="byte limit"):
        fetch_filing_document(client_direct_206, url1, doc1, 96 * 1024)

    # Oversized document WITHOUT cover ratio must still fail closed as FETCH_FAILED.
    no_cover_big = _FakeHttpResp(
        200,
        _make_20f_html("<p>No ratio disclosed in cover</p>" + ("y" * 150_000)),
    )
    opener_fail = _FakeOpener({url1: [no_cover_big]})
    client_fail = SecHttpClient(
        "OMDTest/1.0 (test@example.invalid)",
        opener=opener_fail,
        limiter=SecRateLimiter(10.0, sleep=lambda _: None),
        max_attempts=1,
        sleep=lambda _: None,
    )
    res_fail = fetch_sec_adr_ratios_from_submissions_zip(
        sub_zip,
        http_client=client_fail,
        ciks=[cik1],
        max_document_bytes=96 * 1024,
        utc_now=lambda: datetime(2026, 5, 1, tzinfo=UTC),
    )
    assert res_fail.table.iter_records()[0].status == SecAdrRatioStatus.FETCH_FAILED


def test_adr_snapshot_replay_upgrade_cover_semantics_offline_and_integrity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Snapshot replay avoids HTTP/rate-limit/duplicate-observations, restores cover_only, and fails closed."""
    tsm_cik = "0001046179"
    hsbc_cik = "0001089113"
    asml_cik = "0000937966"
    tsm_acc = "0001046179-25-000010"
    hsbc_acc = "0001089113-25-000040"
    asml_acc = "0000937966-25-000010"
    tsm_doc = "tsm20f.htm"
    hsbc_doc = "hsbc20f.htm"
    asml_doc = "asml20f.htm"
    tsm_url = f"https://www.sec.gov/Archives/edgar/data/{int(tsm_cik)}/{tsm_acc.replace('-', '')}/{tsm_doc}"
    hsbc_url = f"https://www.sec.gov/Archives/edgar/data/{int(hsbc_cik)}/{hsbc_acc.replace('-', '')}/{hsbc_doc}"
    asml_url = f"https://www.sec.gov/Archives/edgar/data/{int(asml_cik)}/{asml_acc.replace('-', '')}/{asml_doc}"

    sub_zip = tmp_path / "submissions.zip"
    with zipfile.ZipFile(sub_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            f"CIK{tsm_cik}.json",
            json.dumps(
                _sub_payload(
                    tsm_cik,
                    "TSMC",
                    ["TSM"],
                    [
                        (
                            tsm_acc,
                            "20-F",
                            "2025-04-17",
                            "2024-12-31",
                            tsm_doc,
                            "2025-04-17T12:00:00.000Z",
                        )
                    ],
                )
            ),
        )
        zf.writestr(
            f"CIK{hsbc_cik}.json",
            json.dumps(
                _sub_payload(
                    hsbc_cik,
                    "HSBC",
                    ["HSBC"],
                    [
                        (
                            hsbc_acc,
                            "20-F",
                            "2025-02-20",
                            "2024-12-31",
                            hsbc_doc,
                            "2025-02-20T12:00:00.000Z",
                        )
                    ],
                )
            ),
        )
        zf.writestr(
            f"CIK{asml_cik}.json",
            json.dumps(
                _sub_payload(
                    asml_cik,
                    "ASML",
                    ["ASML"],
                    [
                        (
                            asml_acc,
                            "20-F",
                            "2025-03-05",
                            "2024-12-31",
                            asml_doc,
                            "2025-03-05T12:00:00.000Z",
                        )
                    ],
                )
            ),
        )

    snap_dir = tmp_path / "snaps"
    cache_dir = tmp_path / "cache"
    store = SnapshotStore(snap_dir)

    # Full-document snapshot with ratio in body past the 60k cover window -> requires cover_only=False.
    tsm_body = _make_20f_html(
        "<p>Cover page without ratio.</p>"
        + ("a " * 35_000)
        + "<p>Each ADS represents five Common Shares.</p>"
    )
    # Seed initial run via HTTP for TSM only; verify cache + snapshot written.
    opener_seed = _FakeOpener({tsm_url: [_FakeHttpResp(200, tsm_body)]})
    limiter_seed = SecRateLimiter(10.0, sleep=lambda _: None)
    res_seed = fetch_sec_adr_ratios_from_submissions_zip(
        sub_zip,
        http_client=SecHttpClient(
            "OMDTest/1.0 (test@example.invalid)",
            opener=opener_seed,
            limiter=limiter_seed,
            max_attempts=1,
            sleep=lambda _: None,
        ),
        ciks=[tsm_cik],
        cache_dir=cache_dir,
        snapshot_store=store,
        rate_limiter=limiter_seed,
        utc_now=lambda: datetime(2026, 5, 1, tzinfo=UTC),
    )
    assert res_seed.table.iter_records()[0].ordinary_shares_per_adr == Decimal(5)
    assert len(opener_seed.calls) == 1
    assert limiter_seed.acquired_count == 1
    obs_before = sorted(snap_dir.rglob("observation.json"))
    assert len(obs_before) == 1

    # Simulate parser upgrade invalidating cache_dir (stale v1 parser_version).
    tsm_cache_file = cache_dir / f"cik={tsm_cik}" / f"{tsm_acc}.json"
    stale_payload = json.loads(tsm_cache_file.read_text(encoding="utf-8"))
    stale_payload["parser_version"] = "sec-adr-ratio-parser-v1"
    stale_payload["ordinary_shares_per_adr"] = "99"
    tsm_cache_file.write_text(json.dumps(stale_payload), encoding="utf-8")

    # Online run with zero-route opener: TSM must replay from snapshot_store with 0 HTTP,
    # 0 rate-limiter acquires, 0 duplicate observations, and refresh cache_dir to current version.
    opener_zero = _FakeOpener({})
    limiter_zero = SecRateLimiter(10.0, sleep=lambda _: None)
    res_replay = fetch_sec_adr_ratios_from_submissions_zip(
        sub_zip,
        http_client=SecHttpClient(
            "OMDTest/1.0 (test@example.invalid)",
            opener=opener_zero,
            limiter=limiter_zero,
            max_attempts=1,
            sleep=lambda _: None,
        ),
        ciks=[tsm_cik],
        cache_dir=cache_dir,
        snapshot_store=store,
        rate_limiter=limiter_zero,
        utc_now=lambda: datetime(2026, 5, 2, tzinfo=UTC),
    )
    assert opener_zero.calls == []
    assert limiter_zero.acquired_count == 0
    assert sorted(snap_dir.rglob("observation.json")) == obs_before
    rec_tsm = res_replay.table.iter_records()[0]
    assert rec_tsm.status == SecAdrRatioStatus.RESOLVED
    assert rec_tsm.ordinary_shares_per_adr == Decimal(5)
    assert rec_tsm.ratio_source == "sec_20f_body_text"
    refreshed_cache = json.loads(tsm_cache_file.read_text(encoding="utf-8"))
    assert refreshed_cache["parser_version"] == ADR_RATIO_PARSER_VERSION
    assert refreshed_cache["ordinary_shares_per_adr"] == "5"

    # Seed cover-prefix snapshot for HSBC (resolved in cover) and ASML (unresolved cover-only -> fail closed).
    hsbc_cover = _make_20f_html(
        "<p>American Depositary Shares, each representing 5 Ordinary Shares</p>"
    )
    asml_body_only = _make_20f_html(
        "<p>Cover without ratio.</p>"
        + ("b " * 35_000)
        + "<p>Each ADS represents 2 ordinary shares.</p>"
    )
    store.observe(
        RequestSpec(
            "sec",
            "edgar_adr_filing",
            {"cik": hsbc_cik, "accession": hsbc_acc, "document": hsbc_doc},
        ),
        hsbc_cover,
        datetime(2026, 5, 1, tzinfo=UTC),
        "sec-filing-cover-prefix-bytes-v1",
        SnapshotMode.APPEND,
    )
    store.observe(
        RequestSpec(
            "sec",
            "edgar_adr_filing",
            {"cik": asml_cik, "accession": asml_acc, "document": asml_doc},
        ),
        asml_body_only,
        datetime(2026, 5, 1, tzinfo=UTC),
        "sec-filing-cover-prefix-bytes-v1",
        SnapshotMode.APPEND,
    )

    # Pure offline SDK run (http_client=None): HSBC resolves from cover prefix, ASML fails closed as FETCH_FAILED.
    res_cover = fetch_sec_adr_ratios_from_submissions_zip(
        sub_zip,
        ciks=[hsbc_cik, asml_cik],
        cache_dir=cache_dir,
        snapshot_store=store,
        offline=True,
        utc_now=lambda: datetime(2026, 5, 3, tzinfo=UTC),
    )
    by_cik = {r.cik: r for r in res_cover.table.iter_records()}
    assert by_cik[hsbc_cik].status == SecAdrRatioStatus.RESOLVED
    assert by_cik[hsbc_cik].ordinary_shares_per_adr == Decimal(5)
    assert (cache_dir / f"cik={hsbc_cik}" / f"{hsbc_acc}.json").is_file()
    assert by_cik[asml_cik].status == SecAdrRatioStatus.FETCH_FAILED
    assert by_cik[asml_cik].error_type == "ResourceLimitError"
    assert not (cache_dir / f"cik={asml_cik}" / f"{asml_acc}.json").exists()

    # Later full-document snapshot for ASML supersedes older cover-prefix snapshot deterministically.
    store.observe(
        RequestSpec(
            "sec",
            "edgar_adr_filing",
            {"cik": asml_cik, "accession": asml_acc, "document": asml_doc},
        ),
        asml_body_only,
        datetime(2026, 5, 4, tzinfo=UTC),
        "sec-filing-document-bytes-v1",
        SnapshotMode.APPEND,
    )
    res_asml_full = fetch_sec_adr_ratios_from_submissions_zip(
        sub_zip,
        ciks=[asml_cik],
        cache_dir=cache_dir,
        snapshot_store=store,
        offline=True,
        utc_now=lambda: datetime(2026, 5, 5, tzinfo=UTC),
    )
    assert res_asml_full.table.iter_records()[0].status == SecAdrRatioStatus.RESOLVED
    assert res_asml_full.table.iter_records()[0].ordinary_shares_per_adr == Decimal(2)

    # replay_snapshots=False bypasses snapshot_store and fetches over HTTP.
    opener_bypass = _FakeOpener(
        {
            asml_url: [
                _FakeHttpResp(
                    200,
                    _make_20f_html(
                        "<p>Securities registered pursuant to Section 12(b) of the Act:</p>"
                        "<p>Ordinary Shares ASML Nasdaq</p>"
                    ),
                )
            ]
        }
    )
    res_bypass = fetch_sec_adr_ratios_from_submissions_zip(
        sub_zip,
        http_client=SecHttpClient(
            "OMDTest/1.0 (test@example.invalid)",
            opener=opener_bypass,
            max_attempts=1,
            sleep=lambda _: None,
        ),
        ciks=[asml_cik],
        snapshot_store=store,
        replay_snapshots=False,
        utc_now=lambda: datetime(2026, 5, 6, tzinfo=UTC),
    )
    assert opener_bypass.calls == [asml_url]
    assert res_bypass.table.iter_records()[0].status == SecAdrRatioStatus.DIRECT_ORDINARY

    # CLI --offline works without --user-agent: missing snapshot returns FETCH_FAILED (exit 1),
    # then online hybrid mode fetches ONLY the missing snapshot (exit 0).
    cli_snap = tmp_path / "cli-snaps"
    cli_cache = tmp_path / "cli-cache"
    SnapshotStore(cli_snap).observe(
        RequestSpec(
            "sec", "edgar_adr_filing", {"cik": tsm_cik, "accession": tsm_acc, "document": tsm_doc}
        ),
        tsm_body,
        datetime(2026, 5, 1, tzinfo=UTC),
        "sec-filing-document-bytes-v1",
        SnapshotMode.APPEND,
    )
    ciks_file = tmp_path / "ciks.txt"
    ciks_file.write_text(f"{tsm_cik}\n{hsbc_cik}\n", encoding="utf-8")
    out_offline = tmp_path / "out-offline"
    rc_off = cli_main(
        [
            "sec",
            "financials",
            "fetch-adr-ratios",
            "--submissions-zip",
            str(sub_zip),
            "--universe-ciks",
            str(ciks_file),
            "--snapshot-dir",
            str(cli_snap),
            "--cache-dir",
            str(cli_cache),
            "--output",
            str(out_offline),
            "--offline",
            "--json",
        ]
    )
    assert rc_off == 1
    off_table = load_adr_ratio_table(out_offline)
    off_by_cik = {r.cik: r for r in off_table.iter_records()}
    assert off_by_cik[tsm_cik].ordinary_shares_per_adr == Decimal(5)
    assert off_by_cik[hsbc_cik].status == SecAdrRatioStatus.FETCH_FAILED
    assert off_by_cik[hsbc_cik].error_type == "MissingSnapshot"

    opener_hybrid = _FakeOpener({hsbc_url: [_FakeHttpResp(200, hsbc_cover)]})

    def _hybrid_factory(
        user_agent: str, *, limiter: Any = None, max_attempts: int = 3
    ) -> SecHttpClient:
        return SecHttpClient(
            user_agent,
            opener=opener_hybrid,
            limiter=limiter,
            max_attempts=max_attempts,
            sleep=lambda _: None,
        )

    monkeypatch.setattr("ohmydata.providers.sec.cli.SecHttpClient", _hybrid_factory)
    out_hybrid = tmp_path / "out-hybrid"
    rc_hyb = cli_main(
        [
            "sec",
            "financials",
            "fetch-adr-ratios",
            "--submissions-zip",
            str(sub_zip),
            "--universe-ciks",
            str(ciks_file),
            "--snapshot-dir",
            str(cli_snap),
            "--cache-dir",
            str(cli_cache),
            "--output",
            str(out_hybrid),
            "--user-agent",
            "OMDTest/1.0 (test@example.invalid)",
            "--json",
        ]
    )
    assert rc_hyb == 0
    assert opener_hybrid.calls == [hsbc_url]
    hyb_table = load_adr_ratio_table(out_hybrid)
    assert {r.cik: r.ordinary_shares_per_adr for r in hyb_table.iter_records()} == {
        tsm_cik: Decimal(5),
        hsbc_cik: Decimal(5),
    }

    # Corrupted snapshot, unsupported serialization, and exceeding max_document_bytes fail closed (SnapshotIntegrityError).
    tamper_store = SnapshotStore(tmp_path / "tamper-snaps")
    tsm_spec = RequestSpec(
        "sec", "edgar_adr_filing", {"cik": tsm_cik, "accession": tsm_acc, "document": tsm_doc}
    )
    tamper_store.observe(
        tsm_spec,
        tsm_body,
        datetime(2026, 5, 1, tzinfo=UTC),
        "sec-filing-document-bytes-v1",
        SnapshotMode.APPEND,
    )
    tamper_ref = tamper_store.latest_snapshot(tsm_spec)
    assert tamper_ref is not None
    with pytest.raises(SnapshotIntegrityError, match="exceeds limit"):
        fetch_sec_adr_ratios_from_submissions_zip(
            sub_zip,
            ciks=[tsm_cik],
            snapshot_store=tamper_store,
            offline=True,
            max_document_bytes=1024,
        )

    (tamper_ref.path / "response.bin").write_bytes(b"tampered!")
    with pytest.raises(SnapshotIntegrityError):
        fetch_sec_adr_ratios_from_submissions_zip(
            sub_zip,
            http_client=SecHttpClient(
                "OMDTest/1.0 (test@example.invalid)",
                opener=_FakeOpener({}),
                sleep=lambda _: None,
            ),
            ciks=[tsm_cik],
            snapshot_store=tamper_store,
        )
    assert (
        cli_main(
            [
                "sec",
                "financials",
                "fetch-adr-ratios",
                "--submissions-zip",
                str(sub_zip),
                "--ciks",
                tsm_cik,
                "--snapshot-dir",
                str(tmp_path / "tamper-snaps"),
                "--output",
                str(tmp_path / "tamper-out"),
                "--offline",
            ]
        )
        == 2
    )

    bad_ser_store = SnapshotStore(tmp_path / "bad-ser-snaps")
    bad_ser_store.observe(
        RequestSpec(
            "sec", "edgar_adr_filing", {"cik": tsm_cik, "accession": tsm_acc, "document": tsm_doc}
        ),
        tsm_body,
        datetime(2026, 5, 1, tzinfo=UTC),
        "unknown-serialization-v99",
        SnapshotMode.APPEND,
    )
    with pytest.raises(SnapshotIntegrityError, match="unsupported SEC ADR snapshot serialization"):
        fetch_sec_adr_ratios_from_submissions_zip(
            sub_zip,
            ciks=[tsm_cik],
            snapshot_store=bad_ser_store,
            offline=True,
        )

    # Fail-fast CLI validation for --offline without store/cache or combined with --no-replay-snapshots.
    assert (
        cli_main(
            [
                "sec",
                "financials",
                "fetch-adr-ratios",
                "--submissions-zip",
                str(sub_zip),
                "--universe-ciks",
                str(ciks_file),
                "--output",
                str(tmp_path / "bad-off-1"),
                "--offline",
            ]
        )
        == 2
    )
    assert (
        cli_main(
            [
                "sec",
                "financials",
                "fetch-adr-ratios",
                "--submissions-zip",
                str(sub_zip),
                "--universe-ciks",
                str(ciks_file),
                "--snapshot-dir",
                str(cli_snap),
                "--output",
                str(tmp_path / "bad-off-2"),
                "--offline",
                "--no-replay-snapshots",
            ]
        )
        == 2
    )

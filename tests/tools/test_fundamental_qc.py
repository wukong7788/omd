"""Unit tests for offline fundamental financial-statement quality control."""

from __future__ import annotations

import json
import zipfile
from datetime import date
from pathlib import Path
from types import MappingProxyType

import pandas as pd
import polars as pl
import pyarrow.parquet as pq
import pytest

from ohmydata.providers.sec import build_bulk_companyfacts_dataset
from ohmydata.tools import (
    FundamentalQcReport,
    FundamentalQualityCategory,
    QualityFinding,
    QualitySeverity,
    detect_cross_period_scale_jumps,
    detect_gross_profit_identity_violations,
    detect_shares_eps_mismatch,
    run_fundamental_qc,
)


def test_detect_gross_profit_identity_violations_catches_scale_and_partial_revenue() -> None:
    df = pd.DataFrame(
        [
            # MKSI-style 1000x revenue scale conflict
            {
                "symbol": "MKSI",
                "period_end": "2018-03-31",
                "revenue": 554_275_000_000.0,
                "cost_of_revenue": 291_420_000.0,
                "gross_profit": 262_855_000.0,
            },
            # Partial sub-item revenue << gross_profit without cost_of_revenue
            {
                "symbol": "TDC",
                "period_end": "2018-09-30",
                "revenue": 11_000_000.0,
                "cost_of_revenue": None,
                "gross_profit": 264_000_000.0,
            },
            # Moderate discrepancy (5% off) -> WARNING
            {
                "symbol": "WARNCO",
                "period_end": "2020-12-31",
                "revenue": 1_050_000_000.0,
                "cost_of_revenue": 600_000_000.0,
                "gross_profit": 400_000_000.0,
            },
            # Clean exact identity
            {
                "symbol": "FLS",
                "period_end": "2020-12-31",
                "revenue": 3_728_134_000.0,
                "cost_of_revenue": 2_611_365_000.0,
                "gross_profit": 1_116_769_000.0,
            },
        ]
    )
    findings = detect_gross_profit_identity_violations(df)
    assert len(findings) == 3
    assert all(isinstance(f, QualityFinding) for f in findings)
    assert all(isinstance(f.metrics, MappingProxyType) for f in findings)

    by_sym = {f.symbol: f for f in findings}
    assert by_sym["MKSI"].severity is QualitySeverity.ERROR
    assert by_sym["MKSI"].category is FundamentalQualityCategory.GROSS_PROFIT_IDENTITY
    assert by_sym["MKSI"].metrics["reason"] == "scale_mismatch_vs_cor_plus_gp"
    assert by_sym["TDC"].severity is QualitySeverity.ERROR
    assert by_sym["TDC"].metrics["reason"] == "revenue_below_gross_profit"
    assert by_sym["WARNCO"].severity is QualitySeverity.WARNING
    assert by_sym["WARNCO"].metrics["reason"] == "accounting_identity_mismatch"
    assert "FLS" not in by_sym

    # Also supports _usd column aliases in Polars
    usd_pl = pl.DataFrame(
        {
            "cik": ["0001049502"],
            "report_date": [date(2018, 3, 31)],
            "revenue_usd": ["554275000000"],
            "cost_of_revenue_usd": ["291420000"],
            "gross_profit_usd": ["262855000"],
        }
    )
    usd_findings = detect_gross_profit_identity_violations(usd_pl)
    assert len(usd_findings) == 1
    assert usd_findings[0].symbol == "0001049502"
    assert usd_findings[0].date == "2018-03-31"


def test_detect_shares_eps_mismatch_covers_axp_bti_nav_and_preserves_fox() -> None:
    df = pl.DataFrame(
        {
            "symbol": ["AXP", "BTI", "NAV", "FOX", "CORR"],
            "period_end": ["2019-03-31", "2019-12-31", "2015-10-31", "2018-12-31", "2020-03-31"],
            "net_income": [1.55e9, 5.704e9, -1.84e8, 5.0e8, 8.35e11],
            "eps_diluted": [1.80, 2.49, -2.25, None, 1.00],
            "diluted_shares": [843.0, None, 11.21, 100.0, 8.35e8],
            "dei_shares_outstanding": [835_080_540.0, 2.456520738e15, None, 100.0, 8.35e8],
        }
    )
    findings = detect_shares_eps_mismatch(df)
    by_sym: dict[str, list[QualityFinding]] = {}
    for f in findings:
        by_sym.setdefault(f.symbol, []).append(f)

    # AXP: divergence + NI/EPS mismatch both ERROR
    axp_cats = {(f.category, f.severity) for f in by_sym["AXP"]}
    assert (
        FundamentalQualityCategory.SHARES_DEI_DIVERGENCE,
        QualitySeverity.ERROR,
    ) in axp_cats
    assert (
        FundamentalQualityCategory.SHARES_EPS_NET_INCOME_MISMATCH,
        QualitySeverity.ERROR,
    ) in axp_cats

    # BTI: implausible DEI > 1e13 -> ERROR
    assert any(
        f.category is FundamentalQualityCategory.IMPLAUSIBLE_SHARE_COUNT
        and f.severity is QualitySeverity.ERROR
        and f.metrics["metric"] == "dei_shares_outstanding"
        for f in by_sym["BTI"]
    )

    # NAV: negative NI / negative EPS still catches 11.21 diluted_shares -> ERROR
    assert any(
        f.category is FundamentalQualityCategory.SHARES_EPS_NET_INCOME_MISMATCH
        and f.severity is QualitySeverity.ERROR
        for f in by_sym["NAV"]
    )

    # FOX: pre-spinoff 100 shares with eps_diluted=None is NOT flagged
    assert "FOX" not in by_sym

    # CORR: corroborated (diluted=dei=835M) vs outlier NI/EPS emits WARNING only
    assert len(by_sym["CORR"]) == 1
    assert by_sym["CORR"][0].severity is QualitySeverity.WARNING
    assert by_sym["CORR"][0].metrics["corroborated_by_dei"] is True


def test_detect_cross_period_scale_jumps_isolated_spike_period_kinds_and_currencies() -> None:
    df = pd.DataFrame(
        [
            # MKSI Q1->Q2(1000x spike)->Q3->Q4_DERIVED: flags ONLY Q2 as isolated spike!
            {
                "symbol": "MKSI",
                "period_end": "2018-03-31",
                "period_kind": "Q",
                "reporting_currency": "USD",
                "accepted_at": "2018-05-08T00:00:00Z",
                "revenue": 554e6,
            },
            {
                "symbol": "MKSI",
                "period_end": "2018-06-30",
                "period_kind": "Q",
                "reporting_currency": "USD",
                "accepted_at": "2018-08-08T00:00:00Z",
                "revenue": 554e9,
            },
            {
                "symbol": "MKSI",
                "period_end": "2018-09-30",
                "period_kind": "Q",
                "reporting_currency": "USD",
                "accepted_at": "2018-11-08T00:00:00Z",
                "revenue": 560e6,
            },
            {
                "symbol": "MKSI",
                "period_end": "2018-12-31",
                "period_kind": "Q4_DERIVED",
                "reporting_currency": "USD",
                "accepted_at": "2019-02-28T00:00:00Z",
                "revenue": 570e6,
            },
            # FY row has 4x quarterly (~2.2B) -> never falsely compared to Q
            {
                "symbol": "MKSI",
                "period_end": "2018-12-31",
                "period_kind": "FY",
                "reporting_currency": "USD",
                "accepted_at": "2019-02-28T00:00:00Z",
                "revenue": 2_238e6,
            },
            # Duplicate same period_end amendment with normal value overrides original
            {
                "symbol": "AMENDCO",
                "period_end": "2020-03-31",
                "period_kind": "Q",
                "reporting_currency": "USD",
                "accepted_at": "2020-05-01T00:00:00Z",
                "revenue": 100e6,
            },
            {
                "symbol": "AMENDCO",
                "period_end": "2020-06-30",
                "period_kind": "Q",
                "reporting_currency": "USD",
                "accepted_at": "2020-08-01T00:00:00Z",
                "revenue": 100e9,
            },
            {
                "symbol": "AMENDCO",
                "period_end": "2020-06-30",
                "period_kind": "Q",
                "reporting_currency": "USD",
                "accepted_at": "2020-08-15T00:00:00Z",
                "revenue": 105e6,
            },
            # Currency change (USD vs TWD) is grouped separately, not flagged
            {
                "symbol": "ADRCO",
                "period_end": "2020-12-31",
                "period_kind": "FY",
                "reporting_currency": "USD",
                "accepted_at": "2021-03-01T00:00:00Z",
                "revenue": 10e6,
            },
            {
                "symbol": "ADRCO",
                "period_end": "2021-12-31",
                "period_kind": "FY",
                "reporting_currency": "TWD",
                "accepted_at": "2022-03-01T00:00:00Z",
                "revenue": 10e9,
            },
        ]
    )
    findings = detect_cross_period_scale_jumps(df, columns=("revenue",))
    assert len(findings) == 1
    f = findings[0]
    assert f.symbol == "MKSI"
    assert f.date == "2018-06-30"
    assert f.severity is QualitySeverity.ERROR
    assert f.category is FundamentalQualityCategory.CROSS_PERIOD_SCALE_JUMP
    assert f.metrics["is_isolated_spike"] is True
    assert f.metrics["metric"] == "revenue"


def test_run_fundamental_qc_report_and_bulk_parquet_roundtrip(tmp_path: Path) -> None:
    # Empty / None input -> PASSED
    empty_rep = run_fundamental_qc(None, dataset="empty")
    assert isinstance(empty_rep, FundamentalQcReport)
    assert empty_rep.status == "PASSED"
    assert empty_rep.total_rows == 0
    assert empty_rep.entity_count == 0
    assert empty_rep.findings == ()

    # Missing required columns fail explicitly
    with pytest.raises(ValueError, match="entity_col|symbol|cik"):
        run_fundamental_qc(pd.DataFrame({"period_end": ["2020-12-31"], "revenue": [100.0]}))
    with pytest.raises(ValueError, match="period_end|date"):
        run_fundamental_qc(pd.DataFrame({"symbol": ["AAPL"], "revenue": [100.0]}))

    # Build a real bulk dataset parquet with MKSI-style conflict and run QC on it
    cik = "0001049502"
    accn = "0001049502-18-000012"
    cf_zip = tmp_path / "cf.zip"
    sub_zip = tmp_path / "sub.zip"
    cf_payload = {
        "cik": int(cik),
        "entityName": "MKS Instruments Inc",
        "facts": {
            "us-gaap": {
                "RevenueFromContractWithCustomerExcludingAssessedTax": {
                    "units": {
                        "USD": [
                            {
                                "val": 554_275_000_000,
                                "accn": accn,
                                "form": "10-Q",
                                "fy": 2018,
                                "fp": "Q1",
                                "start": "2018-01-01",
                                "end": "2018-03-31",
                                "filed": "2018-05-08",
                            }
                        ]
                    }
                },
                "CostOfGoodsAndServicesSold": {
                    "units": {
                        "USD": [
                            {
                                "val": 291_420_000,
                                "accn": accn,
                                "form": "10-Q",
                                "fy": 2018,
                                "fp": "Q1",
                                "start": "2018-01-01",
                                "end": "2018-03-31",
                                "filed": "2018-05-08",
                            }
                        ]
                    }
                },
                "GrossProfit": {
                    "units": {
                        "USD": [
                            {
                                "val": 262_855_000,
                                "accn": accn,
                                "form": "10-Q",
                                "fy": 2018,
                                "fp": "Q1",
                                "start": "2018-01-01",
                                "end": "2018-03-31",
                                "filed": "2018-05-08",
                            }
                        ]
                    }
                },
            }
        },
    }
    sub_payload = {
        "cik": cik,
        "entityType": "operating",
        "name": "MKS Instruments Inc",
        "tickers": ["MKSI"],
        "filings": {
            "recent": {
                "accessionNumber": [accn],
                "form": ["10-Q"],
                "filingDate": ["2018-05-08"],
                "reportDate": ["2018-03-31"],
                "primaryDocument": ["mksi.htm"],
                "acceptanceDateTime": ["2018-05-08T16:00:00.000Z"],
            },
            "files": [],
        },
    }
    with zipfile.ZipFile(cf_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"CIK{cik}.json", json.dumps(cf_payload))
    with zipfile.ZipFile(sub_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"CIK{cik}.json", json.dumps(sub_payload))

    out_dir = tmp_path / "bulk"
    build_bulk_companyfacts_dataset(cf_zip, sub_zip, out_dir)
    fund_df = pl.from_arrow(pq.read_table(out_dir / "fundamentals.parquet"))
    report = run_fundamental_qc(fund_df, dataset="sec-bulk")
    assert report.status == "BLOCKED_DATA"
    assert report.entity_count == 1
    assert report.summary_counts["ERROR"] == 1
    assert report.findings[0].category is FundamentalQualityCategory.GROSS_PROFIT_IDENTITY
    assert report.to_dict()["status"] == "BLOCKED_DATA"
    assert "# Fundamental Quality Control Report (sec-bulk)" in report.to_markdown()


def test_fundamental_qc_validates_thresholds_and_supports_new_tech_metrics() -> None:
    df = pd.DataFrame(
        [
            {"symbol": "TECH", "period_end": "2024-03-31", "period_kind": "Q", "rnd": 10e6},
            {"symbol": "TECH", "period_end": "2024-06-30", "period_kind": "Q", "rnd": 10e9},
            {"symbol": "TECH", "period_end": "2024-09-30", "period_kind": "Q", "rnd": 11e6},
        ]
    )
    rnd_findings = detect_cross_period_scale_jumps(df, columns=("rnd",))
    assert len(rnd_findings) == 1
    assert rnd_findings[0].metrics["metric"] == "rnd"
    assert rnd_findings[0].severity is QualitySeverity.ERROR

    with pytest.raises(ValueError, match="min_abs_eps"):
        detect_shares_eps_mismatch(df, min_abs_eps=0.0)
    with pytest.raises(ValueError, match="scale_ratio_threshold"):
        detect_gross_profit_identity_violations(df, scale_ratio_threshold=1.0)
    with pytest.raises(ValueError, match="ratio_threshold"):
        detect_shares_eps_mismatch(df, ratio_threshold=1.0)
    with pytest.raises(ValueError, match="jump_ratio_threshold"):
        detect_cross_period_scale_jumps(df, jump_ratio_threshold=0.5)
    with pytest.raises(ValueError, match="uncorroborated_shares_threshold"):
        detect_shares_eps_mismatch(df, uncorroborated_shares_threshold=0.0)
    with pytest.raises(ValueError, match="Unknown fundamental scale-jump column"):
        detect_cross_period_scale_jumps(df, columns=("nonexistent_col",))
    with pytest.raises(ValueError, match="Unknown fundamental scale-jump column"):
        run_fundamental_qc(df, jump_columns=("nonexistent_col",))


def test_fundamental_qc_catches_lu_pags_bak_while_preserving_valid_adrs_and_tiered_warning() -> (
    None
):
    df = pl.DataFrame(
        {
            "symbol": ["LU", "PAGS", "BAK", "SNPTY", "CEO", "CORR250B"],
            "period_end": [
                "2021-12-31",
                "2022-12-31",
                "2018-12-31",
                "2024-12-31",
                "2020-12-31",
                "2024-12-31",
            ],
            "net_income": [None, None, None, None, None, 2.5e10],
            "eps_diluted": [None, None, None, None, None, 0.10],
            "diluted_shares": [
                1_359_751_776_000.0,  # LU 1.36T (> 1e12 hard cap) -> ERROR
                332_174_824_000.0,  # PAGS 332B (> 2e11 uncorroborated) -> ERROR
                796_022_846_000.0,  # BAK 796B (> 2e11 uncorroborated) -> ERROR
                121_071_209_646.0,  # SNPTY 121B ordinary shares (< 2e11) -> clean
                44_656_022_966.0,  # CEO 44.6B ordinary shares (< 2e11) -> clean
                2.5e11,  # 250B corroborated by NI/EPS (2.5e10 / 0.10 = 2.5e11) -> WARNING
            ],
        }
    )
    findings = detect_shares_eps_mismatch(df)
    by_sym = {f.symbol: f for f in findings}

    for bad_sym in ("LU", "PAGS", "BAK"):
        assert bad_sym in by_sym
        assert by_sym[bad_sym].category is FundamentalQualityCategory.IMPLAUSIBLE_SHARE_COUNT
        assert by_sym[bad_sym].severity is QualitySeverity.ERROR

    assert "SNPTY" not in by_sym
    assert "CEO" not in by_sym

    assert by_sym["CORR250B"].category is FundamentalQualityCategory.IMPLAUSIBLE_SHARE_COUNT
    assert by_sym["CORR250B"].severity is QualitySeverity.WARNING
    assert by_sym["CORR250B"].metrics["reason"] == "exceeds_tiered_threshold_corroborated"

    report = run_fundamental_qc(df, dataset="adr-1000x-check")
    assert report.status == "BLOCKED_DATA"
    assert report.summary_counts["ERROR"] == 3
    assert report.summary_counts["WARNING"] == 1

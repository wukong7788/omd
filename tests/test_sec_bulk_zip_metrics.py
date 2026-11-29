from __future__ import annotations

import json
import zipfile
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from ohmydata.providers.sec import (
    BULK_COMPANYFACTS_DATASET_SCHEMA,
    BULK_FUNDAMENTALS_USD_DATASET_SCHEMA,
    SecBulkFundamentalRow,
    SecFxDatePolicy,
    SecFxFlowMethod,
    SecFxRateObservation,
    SecFxRateTable,
    SecFxTranslationStatus,
    build_bulk_companyfacts_dataset,
    build_usd_translated_fundamentals_dataset,
    project_bulk_companyfacts_zips,
    translate_bulk_dataset_to_usd,
    translate_bulk_fundamentals_to_usd,
    validate_bulk_companyfacts_dataset,
    validate_usd_translated_fundamentals_dataset,
)
from ohmydata.providers.sec._bulk_zip_dataset import _fundamentals_schema
from ohmydata.providers.sec._fx_translation_dataset import _usd_fundamentals_schema


def _sub_row(accn: str, form: str, report_date: str, accepted: str) -> dict[str, str]:
    return {
        "accessionNumber": accn,
        "form": form,
        "filingDate": accepted[:10],
        "reportDate": report_date,
        "primaryDocument": "filing.htm",
        "acceptanceDateTime": accepted,
    }


def _cols(rows: list[dict[str, str]]) -> dict[str, list[str]]:
    keys = (
        "accessionNumber",
        "form",
        "filingDate",
        "reportDate",
        "primaryDocument",
        "acceptanceDateTime",
    )
    return {k: [r[k] for r in rows] for k in keys}


def _write_single_cik_zips(
    tmp_path: Path,
    *,
    cik: str,
    entity_name: str,
    tickers: list[str],
    facts: dict[str, object],
    filings: list[dict[str, str]],
    prefix: str,
) -> tuple[Path, Path]:
    cf_zip = tmp_path / f"{prefix}_cf.zip"
    sub_zip = tmp_path / f"{prefix}_sub.zip"
    cf_payload = {"cik": int(cik), "entityName": entity_name, "facts": facts}
    sub_payload = {
        "cik": cik,
        "entityType": "operating",
        "name": entity_name,
        "tickers": tickers,
        "filings": {"recent": _cols(filings), "files": []},
    }
    with zipfile.ZipFile(cf_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"CIK{cik}.json", json.dumps(cf_payload))
    with zipfile.ZipFile(sub_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"CIK{cik}.json", json.dumps(sub_payload))
    return cf_zip, sub_zip


def test_ytd_q2_q3_derivation_gross_profit_and_new_tech_metrics(tmp_path: Path) -> None:
    cik = "0001652044"
    q1 = f"{cik}-25-000001"
    q2 = f"{cik}-25-000002"
    q3 = f"{cik}-25-000003"
    fy = f"{cik}-26-000001"

    def _d(val: int, accn: str, form: str, fp: str, start: str, end: str, filed: str) -> dict:
        return {
            "val": val,
            "accn": accn,
            "form": form,
            "fy": 2025,
            "fp": fp,
            "start": start,
            "end": end,
            "filed": filed,
        }

    def _i(val: int, accn: str, form: str, fp: str, end: str, filed: str) -> dict:
        return {
            "val": val,
            "accn": accn,
            "form": form,
            "fy": 2025,
            "fp": fp,
            "end": end,
            "filed": filed,
        }

    facts = {
        "us-gaap": {
            "Revenues": {
                "units": {
                    "USD": [
                        _d(100, q1, "10-Q", "Q1", "2025-01-01", "2025-03-31", "2025-05-01"),
                        # Direct 3M Q2 (120) must take priority over 6M-Q1 (225-100=125 if tested)
                        _d(120, q2, "10-Q", "Q2", "2025-04-01", "2025-06-30", "2025-08-01"),
                        _d(225, q2, "10-Q", "Q2", "2025-01-01", "2025-06-30", "2025-08-01"),
                        _d(130, q3, "10-Q", "Q3", "2025-07-01", "2025-09-30", "2025-11-01"),
                        _d(350, q3, "10-Q", "Q3", "2025-01-01", "2025-09-30", "2025-11-01"),
                        _d(500, fy, "10-K", "FY", "2025-01-01", "2025-12-31", "2026-02-05"),
                    ]
                }
            },
            # CostOfRevenue only reported YTD in Q2/Q3 so gross_profit derives after YTD split!
            "CostOfRevenue": {
                "units": {
                    "USD": [
                        _d(40, q1, "10-Q", "Q1", "2025-01-01", "2025-03-31", "2025-05-01"),
                        _d(85, q2, "10-Q", "Q2", "2025-01-01", "2025-06-30", "2025-08-01"),
                        _d(135, q3, "10-Q", "Q3", "2025-01-01", "2025-09-30", "2025-11-01"),
                        _d(195, fy, "10-K", "FY", "2025-01-01", "2025-12-31", "2026-02-05"),
                    ]
                }
            },
            "ResearchAndDevelopmentExpense": {
                "units": {
                    "USD": [
                        _d(15, q1, "10-Q", "Q1", "2025-01-01", "2025-03-31", "2025-05-01"),
                        _d(33, q2, "10-Q", "Q2", "2025-01-01", "2025-06-30", "2025-08-01"),
                        _d(53, q3, "10-Q", "Q3", "2025-01-01", "2025-09-30", "2025-11-01"),
                        _d(75, fy, "10-K", "FY", "2025-01-01", "2025-12-31", "2026-02-05"),
                    ]
                }
            },
            # ShareBasedCompensation must beat AllocatedShareBasedCompensationExpense
            "ShareBasedCompensation": {
                "units": {
                    "USD": [
                        _d(10, q1, "10-Q", "Q1", "2025-01-01", "2025-03-31", "2025-05-01"),
                        _d(22, q2, "10-Q", "Q2", "2025-01-01", "2025-06-30", "2025-08-01"),
                        _d(35, q3, "10-Q", "Q3", "2025-01-01", "2025-09-30", "2025-11-01"),
                        _d(50, fy, "10-K", "FY", "2025-01-01", "2025-12-31", "2026-02-05"),
                    ]
                }
            },
            "AllocatedShareBasedCompensationExpense": {
                "units": {
                    "USD": [
                        _d(999, q1, "10-Q", "Q1", "2025-01-01", "2025-03-31", "2025-05-01"),
                        _d(9999, fy, "10-K", "FY", "2025-01-01", "2025-12-31", "2026-02-05"),
                    ]
                }
            },
            "AmortizationOfIntangibleAssets": {
                "units": {
                    "USD": [
                        _d(3, q1, "10-Q", "Q1", "2025-01-01", "2025-03-31", "2025-05-01"),
                        _d(7, q2, "10-Q", "Q2", "2025-01-01", "2025-06-30", "2025-08-01"),
                        _d(12, q3, "10-Q", "Q3", "2025-01-01", "2025-09-30", "2025-11-01"),
                        _d(18, fy, "10-K", "FY", "2025-01-01", "2025-12-31", "2026-02-05"),
                    ]
                }
            },
            # Future amortization schedule tag MUST NOT be parsed
            "FiniteLivedIntangibleAssetsAmortizationExpenseNextTwelveMonths": {
                "units": {
                    "USD": [
                        _d(888, fy, "10-K", "FY", "2025-01-01", "2025-12-31", "2026-02-05"),
                    ]
                }
            },
            "NetCashProvidedByUsedInOperatingActivities": {
                "units": {
                    "USD": [
                        _d(50, q1, "10-Q", "Q1", "2025-01-01", "2025-03-31", "2025-05-01"),
                        _d(115, q2, "10-Q", "Q2", "2025-01-01", "2025-06-30", "2025-08-01"),
                        _d(185, q3, "10-Q", "Q3", "2025-01-01", "2025-09-30", "2025-11-01"),
                        _d(260, fy, "10-K", "FY", "2025-01-01", "2025-12-31", "2026-02-05"),
                    ]
                }
            },
            "PaymentsToAcquirePropertyPlantAndEquipment": {
                "units": {
                    "USD": [
                        _d(8, q1, "10-Q", "Q1", "2025-01-01", "2025-03-31", "2025-05-01"),
                        _d(18, q2, "10-Q", "Q2", "2025-01-01", "2025-06-30", "2025-08-01"),
                        _d(30, q3, "10-Q", "Q3", "2025-01-01", "2025-09-30", "2025-11-01"),
                        _d(45, fy, "10-K", "FY", "2025-01-01", "2025-12-31", "2026-02-05"),
                    ]
                }
            },
            # CashCashEquivalentsAndShortTermInvestments beats CashAndCashEquivalentsAtCarryingValue
            "CashCashEquivalentsAndShortTermInvestments": {
                "units": {
                    "USD": [
                        _i(1000, q1, "10-Q", "Q1", "2025-03-31", "2025-05-01"),
                        _i(1100, q2, "10-Q", "Q2", "2025-06-30", "2025-08-01"),
                        _i(1200, q3, "10-Q", "Q3", "2025-09-30", "2025-11-01"),
                        _i(1300, fy, "10-K", "FY", "2025-12-31", "2026-02-05"),
                    ]
                }
            },
            "CashAndCashEquivalentsAtCarryingValue": {
                "units": {
                    "USD": [
                        _i(400, q1, "10-Q", "Q1", "2025-03-31", "2025-05-01"),
                        _i(450, fy, "10-K", "FY", "2025-12-31", "2026-02-05"),
                    ]
                }
            },
        }
    }
    filings = [
        _sub_row(fy, "10-K", "2025-12-31", "2026-02-05T21:00:00.000Z"),
        _sub_row(q3, "10-Q", "2025-09-30", "2025-11-01T21:00:00.000Z"),
        _sub_row(q2, "10-Q", "2025-06-30", "2025-08-01T21:00:00.000Z"),
        _sub_row(q1, "10-Q", "2025-03-31", "2025-05-01T21:00:00.000Z"),
    ]
    cf_zip, sub_zip = _write_single_cik_zips(
        tmp_path,
        cik=cik,
        entity_name="Synthetic Tech Corp",
        tickers=["GOOG"],
        facts=facts,
        filings=filings,
        prefix="tech",
    )

    out_dir = tmp_path / "bulk"
    build_bulk_companyfacts_dataset(cf_zip, sub_zip, out_dir)
    proj = project_bulk_companyfacts_zips(cf_zip, sub_zip)

    # Future amortization schedule tag must NOT appear in facts.parquet
    assert not any(
        f.tag == "FiniteLivedIntangibleAssetsAmortizationExpenseNextTwelveMonths"
        for f in proj.joined_facts
    )

    by_key = {(r.fiscal_period, r.period_kind): r for r in proj.fundamental_rows}
    r_q1 = by_key[("Q1", "Q")]
    r_q2 = by_key[("Q2", "Q")]
    r_q3 = by_key[("Q3", "Q")]
    r_q4 = by_key[("Q4", "Q4_DERIVED")]
    r_fy = by_key[("FY", "FY")]

    # Q1: direct + gross_profit derived + cash preference
    assert r_q1.revenue == Decimal(100)
    assert r_q1.cost_of_revenue == Decimal(40)
    assert r_q1.gross_profit == Decimal(60)
    assert r_q1.sbc == Decimal(10)
    assert r_q1.cash_and_equivalents == Decimal(1000)

    # Q2: direct revenue=120 kept (not 125), derived cost_of_revenue=85-40=45, gp=120-45=75
    assert r_q2.revenue == Decimal(120)
    assert r_q2.cost_of_revenue == Decimal(45)
    assert r_q2.gross_profit == Decimal(75)
    assert r_q2.rnd == Decimal(18)
    assert r_q2.sbc == Decimal(12)
    assert r_q2.amortization_of_intangibles == Decimal(4)
    assert r_q2.ocf == Decimal(65)
    assert r_q2.capex == Decimal(10)
    assert r_q2.cash_and_equivalents == Decimal(1100)
    q2_prov = json.loads(r_q2.source_tags_json)
    assert q2_prov["ocf"]["derived_from"] == "ytd_subtraction"
    assert q2_prov["ocf"]["curr_accn"] == q2
    assert q2_prov["ocf"]["prev_accn"] == q1
    assert q2_prov["gross_profit"]["derived_from"] == "revenue_minus_cost_of_revenue"

    # Q3: direct revenue=130 kept, derived cost_of_revenue=135-85=50, gp=130-50=80
    assert r_q3.revenue == Decimal(130)
    assert r_q3.cost_of_revenue == Decimal(50)
    assert r_q3.gross_profit == Decimal(80)
    assert r_q3.rnd == Decimal(20)
    assert r_q3.sbc == Decimal(13)
    assert r_q3.amortization_of_intangibles == Decimal(5)
    assert r_q3.ocf == Decimal(70)
    assert r_q3.capex == Decimal(12)
    assert r_q3.cash_and_equivalents == Decimal(1200)
    q3_prov = json.loads(r_q3.source_tags_json)
    assert q3_prov["ocf"]["curr_accn"] == q3
    assert q3_prov["ocf"]["prev_accn"] == q2

    # Q4_DERIVED: FY - Q3_YTD + gross_profit derived + instant cash_and_equivalents
    assert r_q4.revenue == Decimal(150)  # 500 - 350
    assert r_q4.cost_of_revenue == Decimal(60)  # 195 - 135
    assert r_q4.gross_profit == Decimal(90)  # 150 - 60
    assert r_q4.rnd == Decimal(22)  # 75 - 53
    assert r_q4.sbc == Decimal(15)  # 50 - 35
    assert r_q4.amortization_of_intangibles == Decimal(6)  # 18 - 12
    assert r_q4.ocf == Decimal(75)  # 260 - 185
    assert r_q4.capex == Decimal(15)  # 45 - 30
    assert r_q4.cash_and_equivalents == Decimal(1300)

    # FY: gross_profit derived = 500 - 195 = 305
    assert r_fy.gross_profit == Decimal(305)
    assert r_fy.cash_and_equivalents == Decimal(1300)


def test_ytd_subtraction_rejects_accepted_at_inversion_tag_mismatch_unit_and_amendment(
    tmp_path: Path,
) -> None:
    # 1. accepted_at inversion: Q2 accepted BEFORE Q1 -> must NOT derive Q2
    cik1 = "0000111111"
    q1_1 = f"{cik1}-25-000001"
    q2_1 = f"{cik1}-25-000002"
    inv_facts = {
        "us-gaap": {
            "NetCashProvidedByUsedInOperatingActivities": {
                "units": {
                    "USD": [
                        {
                            "val": 100,
                            "accn": q1_1,
                            "form": "10-Q",
                            "fy": 2025,
                            "fp": "Q1",
                            "start": "2025-01-01",
                            "end": "2025-03-31",
                            "filed": "2025-08-10",
                        },
                        {
                            "val": 250,
                            "accn": q2_1,
                            "form": "10-Q",
                            "fy": 2025,
                            "fp": "Q2",
                            "start": "2025-01-01",
                            "end": "2025-06-30",
                            "filed": "2025-08-01",
                        },
                    ]
                }
            }
        }
    }
    cf1, sub1 = _write_single_cik_zips(
        tmp_path,
        cik=cik1,
        entity_name="Inverted Acceptance Corp",
        tickers=["INVT"],
        facts=inv_facts,
        filings=[
            _sub_row(q1_1, "10-Q", "2025-03-31", "2025-08-10T12:00:00.000Z"),
            _sub_row(q2_1, "10-Q", "2025-06-30", "2025-08-01T12:00:00.000Z"),
        ],
        prefix="inv",
    )
    proj1 = project_bulk_companyfacts_zips(cf1, sub1)
    assert all(r.fiscal_period != "Q2" for r in proj1.fundamental_rows)

    # 2. Cross-tag mismatch (CostOfRevenue vs CostOfGoodsSold) and 10-Q/A isolation
    cik2 = "0000222222"
    q1_2 = f"{cik2}-25-000001"
    q2_2 = f"{cik2}-25-000002"
    q2_2a = f"{cik2}-25-000003"
    mismatch_facts = {
        "us-gaap": {
            "Revenues": {
                "units": {
                    "USD": [
                        {
                            "val": 100,
                            "accn": q1_2,
                            "form": "10-Q",
                            "fy": 2025,
                            "fp": "Q1",
                            "start": "2025-01-01",
                            "end": "2025-03-31",
                            "filed": "2025-05-01",
                        },
                        {
                            "val": 120,
                            "accn": q2_2,
                            "form": "10-Q",
                            "fy": 2025,
                            "fp": "Q2",
                            "start": "2025-04-01",
                            "end": "2025-06-30",
                            "filed": "2025-08-01",
                        },
                    ]
                }
            },
            "CostOfGoodsSold": {
                "units": {
                    "USD": [
                        {
                            "val": 40,
                            "accn": q1_2,
                            "form": "10-Q",
                            "fy": 2025,
                            "fp": "Q1",
                            "start": "2025-01-01",
                            "end": "2025-03-31",
                            "filed": "2025-05-01",
                        },
                    ]
                }
            },
            "CostOfRevenue": {
                "units": {
                    "USD": [
                        {
                            "val": 90,
                            "accn": q2_2,
                            "form": "10-Q",
                            "fy": 2025,
                            "fp": "Q2",
                            "start": "2025-01-01",
                            "end": "2025-06-30",
                            "filed": "2025-08-01",
                        },
                    ]
                }
            },
            "NetCashProvidedByUsedInOperatingActivities": {
                "units": {
                    "USD": [
                        {
                            "val": 50,
                            "accn": q1_2,
                            "form": "10-Q",
                            "fy": 2025,
                            "fp": "Q1",
                            "start": "2025-01-01",
                            "end": "2025-03-31",
                            "filed": "2025-05-01",
                        },
                        # Only reported in 10-Q/A: must NOT subtract from non-/A Q1!
                        {
                            "val": 110,
                            "accn": q2_2a,
                            "form": "10-Q/A",
                            "fy": 2025,
                            "fp": "Q2",
                            "start": "2025-01-01",
                            "end": "2025-06-30",
                            "filed": "2025-08-15",
                        },
                    ]
                }
            },
        }
    }
    cf2, sub2 = _write_single_cik_zips(
        tmp_path,
        cik=cik2,
        entity_name="Mismatch Corp",
        tickers=["MISM"],
        facts=mismatch_facts,
        filings=[
            _sub_row(q1_2, "10-Q", "2025-03-31", "2025-05-01T12:00:00.000Z"),
            _sub_row(q2_2, "10-Q", "2025-06-30", "2025-08-01T12:00:00.000Z"),
            _sub_row(q2_2a, "10-Q/A", "2025-06-30", "2025-08-15T12:00:00.000Z"),
        ],
        prefix="mis",
    )
    proj2 = project_bulk_companyfacts_zips(cf2, sub2)
    q2_orig = next(r for r in proj2.fundamental_rows if r.accession_number == q2_2)
    assert q2_orig.cost_of_revenue is None  # cross-tag rejected
    assert q2_orig.gross_profit is None
    assert not any(r.accession_number == q2_2a for r in proj2.fundamental_rows)

    # 3. YTD-only Q2 (no 60-120d or instant facts) emits period_kind="Q" with derived period_start,
    #    while cross-currency (USD vs EUR) and period_start mismatch are rejected.
    cik3 = "0000333333"
    q1_3 = f"{cik3}-25-000001"
    q2_3 = f"{cik3}-25-000002"
    ytd_only_facts = {
        "us-gaap": {
            "NetCashProvidedByUsedInOperatingActivities": {
                "units": {
                    "USD": [
                        {
                            "val": 40,
                            "accn": q1_3,
                            "form": "10-Q",
                            "fy": 2025,
                            "fp": "Q1",
                            "start": "2025-01-01",
                            "end": "2025-03-31",
                            "filed": "2025-05-01",
                        },
                        {
                            "val": 100,
                            "accn": q2_3,
                            "form": "10-Q",
                            "fy": 2025,
                            "fp": "Q2",
                            "start": "2025-01-01",
                            "end": "2025-06-30",
                            "filed": "2025-08-01",
                        },
                    ]
                }
            },
            # period_start mismatch: Q1 starts 2025-01-02 vs Q2 starts 2025-01-01 -> rejected
            "ShareBasedCompensation": {
                "units": {
                    "USD": [
                        {
                            "val": 10,
                            "accn": q1_3,
                            "form": "10-Q",
                            "fy": 2025,
                            "fp": "Q1",
                            "start": "2025-01-02",
                            "end": "2025-03-31",
                            "filed": "2025-05-01",
                        },
                        {
                            "val": 25,
                            "accn": q2_3,
                            "form": "10-Q",
                            "fy": 2025,
                            "fp": "Q2",
                            "start": "2025-01-01",
                            "end": "2025-06-30",
                            "filed": "2025-08-01",
                        },
                    ]
                }
            },
            # Cross-unit mismatch: Q1 in EUR vs Q2 in USD -> rejected
            "ResearchAndDevelopmentExpense": {
                "units": {
                    "EUR": [
                        {
                            "val": 5,
                            "accn": q1_3,
                            "form": "10-Q",
                            "fy": 2025,
                            "fp": "Q1",
                            "start": "2025-01-01",
                            "end": "2025-03-31",
                            "filed": "2025-05-01",
                        },
                    ],
                    "USD": [
                        {
                            "val": 12,
                            "accn": q2_3,
                            "form": "10-Q",
                            "fy": 2025,
                            "fp": "Q2",
                            "start": "2025-01-01",
                            "end": "2025-06-30",
                            "filed": "2025-08-01",
                        },
                    ],
                }
            },
        }
    }
    cf3, sub3 = _write_single_cik_zips(
        tmp_path,
        cik=cik3,
        entity_name="YTD Only Corp",
        tickers=["YTDO"],
        facts=ytd_only_facts,
        filings=[
            _sub_row(q1_3, "10-Q", "2025-03-31", "2025-05-01T12:00:00.000Z"),
            _sub_row(q2_3, "10-Q", "2025-06-30", "2025-08-01T12:00:00.000Z"),
        ],
        prefix="ytdo",
    )
    proj3 = project_bulk_companyfacts_zips(cf3, sub3)
    q2_ytdo = next(r for r in proj3.fundamental_rows if r.accession_number == q2_3)
    assert q2_ytdo.period_kind == "Q"
    assert q2_ytdo.period_start == date(2025, 4, 1)
    assert q2_ytdo.ocf == Decimal(60)
    assert q2_ytdo.sbc is None
    assert q2_ytdo.rnd is None

    # 4. IFRS SBC priority: ExpenseFromSharebasedPaymentTransactionsWithEmployees beats AdjustmentsForSharebasedPayments
    cik4 = "0001639920"
    fy4 = f"{cik4}-26-000001"
    ifrs_facts = {
        "ifrs-full": {
            "Revenue": {
                "units": {
                    "EUR": [
                        {
                            "val": 1000,
                            "accn": fy4,
                            "form": "20-F",
                            "fy": 2025,
                            "fp": "FY",
                            "start": "2025-01-01",
                            "end": "2025-12-31",
                            "filed": "2026-02-15",
                        }
                    ]
                }
            },
            "CostOfSales": {
                "units": {
                    "EUR": [
                        {
                            "val": 600,
                            "accn": fy4,
                            "form": "20-F",
                            "fy": 2025,
                            "fp": "FY",
                            "start": "2025-01-01",
                            "end": "2025-12-31",
                            "filed": "2026-02-15",
                        }
                    ]
                }
            },
            "ExpenseFromSharebasedPaymentTransactionsWithEmployees": {
                "units": {
                    "EUR": [
                        {
                            "val": 50,
                            "accn": fy4,
                            "form": "20-F",
                            "fy": 2025,
                            "fp": "FY",
                            "start": "2025-01-01",
                            "end": "2025-12-31",
                            "filed": "2026-02-15",
                        }
                    ]
                }
            },
            "AdjustmentsForSharebasedPayments": {
                "units": {
                    "EUR": [
                        {
                            "val": 999,
                            "accn": fy4,
                            "form": "20-F",
                            "fy": 2025,
                            "fp": "FY",
                            "start": "2025-01-01",
                            "end": "2025-12-31",
                            "filed": "2026-02-15",
                        }
                    ]
                }
            },
            "AmortisationExpense": {
                "units": {
                    "EUR": [
                        {
                            "val": 20,
                            "accn": fy4,
                            "form": "20-F",
                            "fy": 2025,
                            "fp": "FY",
                            "start": "2025-01-01",
                            "end": "2025-12-31",
                            "filed": "2026-02-15",
                        }
                    ]
                }
            },
            "CashAndCashEquivalents": {
                "units": {
                    "EUR": [
                        {
                            "val": 400,
                            "accn": fy4,
                            "form": "20-F",
                            "fy": 2025,
                            "fp": "FY",
                            "end": "2025-12-31",
                            "filed": "2026-02-15",
                        }
                    ]
                }
            },
        }
    }
    cf4, sub4 = _write_single_cik_zips(
        tmp_path,
        cik=cik4,
        entity_name="Synthetic IFRS Corp",
        tickers=["SPOT"],
        facts=ifrs_facts,
        filings=[_sub_row(fy4, "20-F", "2025-12-31", "2026-02-15T12:00:00.000Z")],
        prefix="ifrs",
    )
    proj4 = project_bulk_companyfacts_zips(cf4, sub4)
    ifrs_row = proj4.fundamental_rows[0]
    assert ifrs_row.gross_profit == Decimal(400)
    assert ifrs_row.sbc == Decimal(50)
    assert ifrs_row.amortization_of_intangibles == Decimal(20)
    assert ifrs_row.cash_and_equivalents == Decimal(400)


def test_resolve_quarterly_fy_fp_fails_closed_on_conflicting_tags(tmp_path: Path) -> None:
    from ohmydata.providers.sec._bulk_zip_derive import resolve_quarterly_fy_fp
    from ohmydata.providers.sec._companyfacts_models import SecCompanyFactsFact

    # Conflicting fp ("Q1" vs "Q2") or conflicting fy (2024 vs 2025) when accn_period is None
    f_q1 = SecCompanyFactsFact(
        tag="AmortizationOfIntangibleAssets",
        unit="USD",
        value=Decimal(10),
        start=date(2025, 1, 1),
        end=date(2025, 6, 30),
        fy=2025,
        fp="Q1",
        form="10-Q",
        filed=date(2025, 8, 1),
        accn="0000123456-25-000002",
        frame=None,
    )
    f_q2 = SecCompanyFactsFact(
        tag="Revenues",
        unit="USD",
        value=Decimal(100),
        start=date(2025, 1, 1),
        end=date(2025, 6, 30),
        fy=2025,
        fp="Q2",
        form="10-Q",
        filed=date(2025, 8, 1),
        accn="0000123456-25-000002",
        frame=None,
    )
    f_q2_2024 = SecCompanyFactsFact(
        tag="ResearchAndDevelopmentExpense",
        unit="USD",
        value=Decimal(20),
        start=date(2025, 1, 1),
        end=date(2025, 6, 30),
        fy=2024,
        fp="Q2",
        form="10-Q",
        filed=date(2025, 8, 1),
        accn="0000123456-25-000002",
        frame=None,
    )
    assert resolve_quarterly_fy_fp([f_q1, f_q2], None) is None
    assert resolve_quarterly_fy_fp([f_q2, f_q2_2024], None) is None
    assert resolve_quarterly_fy_fp([f_q2], None) == (2025, "Q2")

    # End-to-end: 10-Q with conflicting fp ("Q1" and "Q2") must fail closed (not pick alphabetical first)
    cik = "0000444444"
    accn = f"{cik}-25-000002"
    cf_zip, sub_zip = _write_single_cik_zips(
        tmp_path,
        cik=cik,
        entity_name="Conflicting Focus Corp",
        tickers=["CONF"],
        facts={
            "us-gaap": {
                "Revenues": {
                    "units": {
                        "USD": [
                            {
                                "val": 100,
                                "accn": accn,
                                "form": "10-Q",
                                "fy": 2025,
                                "fp": "Q2",
                                "start": "2025-04-01",
                                "end": "2025-06-30",
                                "filed": "2025-08-01",
                            }
                        ]
                    }
                },
                "AmortizationOfIntangibleAssets": {
                    "units": {
                        "USD": [
                            {
                                "val": 5,
                                "accn": accn,
                                "form": "10-Q",
                                "fy": 2025,
                                "fp": "Q1",
                                "start": "2025-04-01",
                                "end": "2025-06-30",
                                "filed": "2025-08-01",
                            }
                        ]
                    }
                },
            }
        },
        filings=[_sub_row(accn, "10-Q", "2025-06-30", "2025-08-01T12:00:00.000Z")],
        prefix="conf",
    )
    proj = project_bulk_companyfacts_zips(cf_zip, sub_zip)
    assert proj.fundamental_rows == ()


def test_fx_translation_flow_vs_spot_for_new_metrics_and_legacy_v1_compat(tmp_path: Path) -> None:
    fx_table = SecFxRateTable.from_observations(
        [
            SecFxRateObservation("EUR", date(2025, 1, 15), Decimal("1.10"), "ecb"),
            SecFxRateObservation("EUR", date(2025, 12, 31), Decimal("1.04"), "ecb"),
        ]
    )
    row_eur = SecBulkFundamentalRow(
        cik="0001639920",
        entity_name="Synthetic Spotify SA",
        symbols=("SPOT",),
        accession_number="0001639920-26-000001",
        form="20-F",
        is_amendment=False,
        filing_date=date(2026, 2, 10),
        report_date=date(2025, 12, 31),
        accepted_at=datetime(2026, 2, 10, 12, 0, tzinfo=UTC),
        fiscal_year=2025,
        fiscal_period="FY",
        period_kind="FY",
        period_start=date(2025, 1, 1),
        period_end=date(2025, 12, 31),
        taxonomy="ifrs-full",
        reporting_currency="EUR",
        revenue=Decimal(10000),
        cost_of_revenue=Decimal(7000),
        gross_profit=Decimal(3000),
        rnd=Decimal(1000),
        sbc=Decimal(200),
        amortization_of_intangibles=Decimal(50),
        cash_and_equivalents=Decimal(5000),
    )
    row_usd = SecBulkFundamentalRow(
        cik="0000320193",
        entity_name="Synthetic US",
        symbols=("AAPL",),
        accession_number="0000320193-26-000001",
        form="10-K",
        is_amendment=False,
        filing_date=date(2026, 2, 1),
        report_date=date(2025, 12, 31),
        accepted_at=datetime(2026, 2, 1, 12, 0, tzinfo=UTC),
        fiscal_year=2025,
        fiscal_period="FY",
        period_kind="FY",
        period_start=date(2025, 1, 1),
        period_end=date(2025, 12, 31),
        taxonomy="us-gaap",
        reporting_currency="USD",
        cost_of_revenue=Decimal(500),
        rnd=Decimal(100),
        sbc=Decimal(20),
        amortization_of_intangibles=Decimal(5),
        cash_and_equivalents=Decimal(800),
    )

    res = translate_bulk_fundamentals_to_usd(
        [row_eur, row_usd],
        fx_table=fx_table,
        date_policy=SecFxDatePolicy.PERIOD_END_SPOT,
        flow_method=SecFxFlowMethod.PERIOD_AVERAGE,
    )
    eur_out, usd_out = res.rows
    # EUR flow uses PERIOD_AVERAGE = (1.10 + 1.04) / 2 = 1.07; cash uses PERIOD_END_SPOT = 1.04!
    assert eur_out.fx_status is SecFxTranslationStatus.TRANSLATED_EXTERNAL_FX
    assert eur_out.fx_flow_rate_to_usd == Decimal("1.07")
    assert eur_out.fx_bs_rate_to_usd == Decimal("1.04")
    assert eur_out.cost_of_revenue_usd == Decimal("7490.00")
    assert eur_out.rnd_usd == Decimal("1070.00")
    assert eur_out.sbc_usd == Decimal("214.00")
    assert eur_out.amortization_of_intangibles_usd == Decimal("53.50")
    assert eur_out.cash_and_equivalents_usd == Decimal("5200.00")

    # USD passthrough preserves all 5 new fields exactly
    assert usd_out.fx_status is SecFxTranslationStatus.NATIVE_USD
    assert usd_out.cost_of_revenue_usd == Decimal(500)
    assert usd_out.rnd_usd == Decimal(100)
    assert usd_out.sbc_usd == Decimal(20)
    assert usd_out.amortization_of_intangibles_usd == Decimal(5)
    assert usd_out.cash_and_equivalents_usd == Decimal(800)

    # Legacy 0.7.0 29-col fundamentals.parquet and legacy fundamentals_usd.parquet remain valid under v1!
    legacy_bulk_dir = tmp_path / "legacy-bulk"
    legacy_bulk_dir.mkdir()
    legacy_fund_schema = _fundamentals_schema(pa, include_v2_fields=False)
    legacy_fund_table = pa.Table.from_pylist(
        [
            {
                "cik": "0000320193",
                "entity_name": "Legacy Corp",
                "symbols": ["AAPL"],
                "accession_number": "0000320193-25-000001",
                "form": "10-K",
                "is_amendment": False,
                "filing_date": date(2025, 2, 1),
                "report_date": date(2024, 12, 31),
                "accepted_at": datetime(2025, 2, 1, 12, 0, tzinfo=UTC),
                "fiscal_year": 2024,
                "fiscal_period": "FY",
                "period_kind": "FY",
                "period_start": date(2024, 1, 1),
                "period_end": date(2024, 12, 31),
                "taxonomy": "us-gaap",
                "reporting_currency": "USD",
                "revenue": "1000",
                "gross_profit": None,
                "operating_income": "200",
                "net_income": "150",
                "ocf": "180",
                "capex": "30",
                "total_assets": "2000",
                "total_debt": "400",
                "diluted_shares": "100",
                "eps_diluted": "1.5",
                "dei_shares_outstanding": "100",
                "dei_shares_outstanding_end": date(2025, 1, 15),
                "source_tags_json": "{}",
            }
        ],
        schema=legacy_fund_schema,
    )
    f_path = legacy_bulk_dir / "fundamentals.parquet"
    pq.write_table(legacy_fund_table, f_path)
    from ohmydata.providers.sec._bulk_zip_dataset import _facts_schema, _sha256_bytes

    j_path = legacy_bulk_dir / "facts.parquet"
    pq.write_table(pa.Table.from_pylist([], schema=_facts_schema(pa)), j_path)
    legacy_manifest = {
        "dataset_schema": BULK_COMPANYFACTS_DATASET_SCHEMA,
        "writer_profile": "sec-bulk-companyfacts-parquet-v1",
        "concept_mapping_version": "sec-multi-taxonomy-fundamentals-v1",
        "source_archives": {
            "companyfacts_zip": {"filename": "cf.zip", "sha256": "a" * 64, "bytes": 1},
            "submissions_zip": {"filename": "sub.zip", "sha256": "b" * 64, "bytes": 1},
        },
        "filters": {"acceptance_upper": None},
        "counts": {
            "total_ciks": 1,
            "ok": 1,
            "empty": 0,
            "missing_submissions": 0,
            "parse_failed": 0,
            "fundamental_row_count": 1,
            "fact_row_count": 0,
        },
        "cik_outcomes": {"0000320193": {"status": "OK"}},
        "files": {
            "fundamentals.parquet": {
                "sha256": _sha256_bytes(f_path),
                "bytes": f_path.stat().st_size,
                "rows": 1,
            },
            "facts.parquet": {
                "sha256": _sha256_bytes(j_path),
                "bytes": j_path.stat().st_size,
                "rows": 0,
            },
        },
    }
    (legacy_bulk_dir / "manifest.json").write_text(json.dumps(legacy_manifest), encoding="utf-8")
    assert validate_bulk_companyfacts_dataset(legacy_bulk_dir)["dataset_schema"] == (
        BULK_COMPANYFACTS_DATASET_SCHEMA
    )
    translated_legacy = translate_bulk_dataset_to_usd(legacy_bulk_dir, auto_fetch_fx=False)
    assert translated_legacy.rows[0].cost_of_revenue_usd is None
    assert translated_legacy.rows[0].cash_and_equivalents_usd is None

    # Writing new USD dataset produces all 5 new *_usd columns, while validator also accepts legacy USD schema
    usd_out_dir = tmp_path / "usd-new"
    build_usd_translated_fundamentals_dataset(legacy_bulk_dir, usd_out_dir, auto_fetch_fx=False)
    usd_cols = set(pq.read_table(usd_out_dir / "fundamentals_usd.parquet").column_names)
    assert {
        "cost_of_revenue_usd",
        "rnd_usd",
        "sbc_usd",
        "amortization_of_intangibles_usd",
        "cash_and_equivalents_usd",
    }.issubset(usd_cols)

    legacy_usd_dir = tmp_path / "usd-legacy"
    legacy_usd_dir.mkdir()
    legacy_usd_tbl = pa.Table.from_pylist(
        [
            {
                "cik": "0000320193",
                "entity_name": "Legacy Corp",
                "symbols": ["AAPL"],
                "accession_number": "0000320193-25-000001",
                "form": "10-K",
                "is_amendment": False,
                "filing_date": date(2025, 2, 1),
                "report_date": date(2024, 12, 31),
                "accepted_at": datetime(2025, 2, 1, 12, 0, tzinfo=UTC),
                "fiscal_year": 2024,
                "fiscal_period": "FY",
                "period_kind": "FY",
                "period_start": date(2024, 1, 1),
                "period_end": date(2024, 12, 31),
                "taxonomy": "us-gaap",
                "original_currency": "USD",
                "fx_status": "NATIVE_USD",
                "fx_flow_rate_to_usd": "1",
                "fx_flow_source": "NATIVE_USD",
                "fx_flow_date": None,
                "fx_bs_rate_to_usd": "1",
                "fx_bs_source": "NATIVE_USD",
                "fx_bs_date": None,
                "fx_provenance_json": '{"status":"NATIVE_USD"}',
                "revenue_usd": "1000",
                "gross_profit_usd": None,
                "operating_income_usd": "200",
                "net_income_usd": "150",
                "ocf_usd": "180",
                "capex_usd": "30",
                "total_assets_usd": "2000",
                "total_debt_usd": "400",
                "eps_diluted_usd": "1.5",
                "diluted_shares": "100",
                "dei_shares_outstanding": "100",
                "dei_shares_outstanding_end": date(2025, 1, 15),
            }
        ],
        schema=_usd_fundamentals_schema(pa, include_v2_fields=False),
    )
    u_path = legacy_usd_dir / "fundamentals_usd.parquet"
    pq.write_table(legacy_usd_tbl, u_path)
    legacy_usd_manifest = {
        "dataset_schema": BULK_FUNDAMENTALS_USD_DATASET_SCHEMA,
        "writer_profile": "sec-bulk-fundamentals-usd-parquet-v1",
        "policy": {},
        "counts": {
            "total_rows": 1,
            "native_usd": 1,
            "translated_filing_implied": 0,
            "translated_external_fx": 0,
            "missing_fx_rate": 0,
            "ambiguous_fx_rate": 0,
            "missing_currency": 0,
        },
        "status_counts": {
            "NATIVE_USD": 1,
            "TRANSLATED_FILING_IMPLIED": 0,
            "TRANSLATED_EXTERNAL_FX": 0,
            "MISSING_FX_RATE": 0,
            "AMBIGUOUS_FX_RATE": 0,
            "MISSING_CURRENCY": 0,
        },
        "files": {
            "fundamentals_usd.parquet": {
                "sha256": _sha256_bytes(u_path),
                "bytes": u_path.stat().st_size,
                "rows": 1,
            }
        },
    }
    (legacy_usd_dir / "manifest.json").write_text(json.dumps(legacy_usd_manifest), encoding="utf-8")
    assert validate_usd_translated_fundamentals_dataset(legacy_usd_dir)["counts"]["total_rows"] == 1
    with pytest.raises(ValueError, match="incompatible parquet schema"):
        pq.write_table(pa.Table.from_pylist([{"cik": "1"}]), u_path)
        (legacy_usd_dir / "manifest.json").write_text(
            json.dumps(
                {
                    **legacy_usd_manifest,
                    "files": {
                        "fundamentals_usd.parquet": {
                            "sha256": _sha256_bytes(u_path),
                            "bytes": u_path.stat().st_size,
                            "rows": 1,
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        validate_usd_translated_fundamentals_dataset(legacy_usd_dir)

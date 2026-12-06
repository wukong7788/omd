"""Offline regression tests for SEC bulk-zip revenue tag corroboration and share-count guardrails."""

from __future__ import annotations

import json
import zipfile
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

from ohmydata.providers.sec import (
    build_bulk_companyfacts_dataset,
    project_bulk_companyfacts_zips,
    validate_bulk_companyfacts_dataset,
)
from ohmydata.providers.sec._bulk_zip_shares import adjudicate_row_shares


def _sub_row(
    accn: str,
    form: str,
    report_date: str,
    accepted: str,
    filing_date: str | None = None,
) -> dict[str, str]:
    return {
        "accessionNumber": accn,
        "form": form,
        "filingDate": filing_date or accepted[:10],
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


def _d(
    val: int | str | Decimal,
    accn: str,
    form: str,
    fy: int,
    fp: str,
    start: str,
    end: str,
    filed: str,
) -> dict[str, object]:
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


def _i(
    val: int | str | Decimal,
    accn: str,
    form: str,
    fy: int,
    fp: str,
    end: str,
    filed: str,
) -> dict[str, object]:
    return {
        "val": float(val) if isinstance(val, Decimal) else val,
        "accn": accn,
        "form": form,
        "fy": fy,
        "fp": fp,
        "end": end,
        "filed": filed,
    }


def test_fls_zero_revenue_tag_bypassed_via_accounting_identity_and_nonzero_fallback(
    tmp_path: Path,
) -> None:
    # Case 1: FLS (CIK 0000030625, 10-K FY) with Revenues=0 and COR + GP = 3,728,134,000
    cik = "0000030625"
    accn = "0000030625-21-000034"
    facts = {
        "us-gaap": {
            "Revenues": {
                "units": {
                    "USD": [
                        _d(0, accn, "10-K", 2020, "FY", "2020-01-01", "2020-12-31", "2021-02-25")
                    ]
                }
            },
            "RevenueFromContractWithCustomerExcludingAssessedTax": {
                "units": {
                    "USD": [
                        _d(
                            3_728_134_000,
                            accn,
                            "10-K",
                            2020,
                            "FY",
                            "2020-01-01",
                            "2020-12-31",
                            "2021-02-25",
                        )
                    ]
                }
            },
            "CostOfGoodsAndServicesSold": {
                "units": {
                    "USD": [
                        _d(
                            2_611_365_000,
                            accn,
                            "10-K",
                            2020,
                            "FY",
                            "2020-01-01",
                            "2020-12-31",
                            "2021-02-25",
                        )
                    ]
                }
            },
            "GrossProfit": {
                "units": {
                    "USD": [
                        _d(
                            1_116_769_000,
                            accn,
                            "10-K",
                            2020,
                            "FY",
                            "2020-01-01",
                            "2020-12-31",
                            "2021-02-25",
                        )
                    ]
                }
            },
        }
    }
    cf_zip, sub_zip = _write_single_cik_zips(
        tmp_path,
        cik=cik,
        entity_name="Flowserve Corp",
        tickers=["FLS"],
        facts=facts,
        filings=[_sub_row(accn, "10-K", "2020-12-31", "2021-02-25T21:00:00.000Z")],
        prefix="fls",
    )
    proj = project_bulk_companyfacts_zips(cf_zip, sub_zip)
    assert len(proj.fundamental_rows) == 1
    row = proj.fundamental_rows[0]
    assert row.revenue == Decimal(3_728_134_000)
    assert row.cost_of_revenue == Decimal(2_611_365_000)
    assert row.gross_profit == Decimal(1_116_769_000)
    prov = json.loads(row.source_tags_json)
    assert prov["revenue"]["tag"] == "RevenueFromContractWithCustomerExcludingAssessedTax"
    assert prov["revenue"]["selection_reason"] == "accounting_identity_corroborated"
    assert prov["revenue"]["bypassed_candidates"][0]["tag"] == "Revenues"
    assert prov["revenue"]["bypassed_candidates"][0]["value"] == "0"
    assert any(
        f["code"] == "REVENUE_TAG_OVERRIDDEN" and f["reason"] == "accounting_identity_corroborated"
        for f in prov["quality_flags"]
    )

    # Case 2: Same Revenues=0 vs positive alias WITHOUT COR/GP -> nonzero_alias_over_zero
    facts_no_gp = {
        "us-gaap": {
            "Revenues": facts["us-gaap"]["Revenues"],
            "RevenueFromContractWithCustomerExcludingAssessedTax": facts["us-gaap"][
                "RevenueFromContractWithCustomerExcludingAssessedTax"
            ],
        }
    }
    cf2, sub2 = _write_single_cik_zips(
        tmp_path,
        cik=cik,
        entity_name="Flowserve Corp",
        tickers=["FLS"],
        facts=facts_no_gp,
        filings=[_sub_row(accn, "10-K", "2020-12-31", "2021-02-25T21:00:00.000Z")],
        prefix="fls_nogp",
    )
    proj2 = project_bulk_companyfacts_zips(cf2, sub2)
    row2 = proj2.fundamental_rows[0]
    assert row2.revenue == Decimal(3_728_134_000)
    prov2 = json.loads(row2.source_tags_json)
    assert prov2["revenue"]["selection_reason"] == "nonzero_alias_over_zero"

    # Case 3: Genuine pre-revenue company where all revenue tags are 0 stays 0 without flags
    facts_true_zero = {
        "us-gaap": {
            "Revenues": facts["us-gaap"]["Revenues"],
            "RevenueFromContractWithCustomerExcludingAssessedTax": {
                "units": {
                    "USD": [
                        _d(0, accn, "10-K", 2020, "FY", "2020-01-01", "2020-12-31", "2021-02-25")
                    ]
                }
            },
        }
    }
    cf3, sub3 = _write_single_cik_zips(
        tmp_path,
        cik=cik,
        entity_name="True Zero Rev Corp",
        tickers=["TZRO"],
        facts=facts_true_zero,
        filings=[_sub_row(accn, "10-K", "2020-12-31", "2021-02-25T21:00:00.000Z")],
        prefix="true_zero",
    )
    row3 = project_bulk_companyfacts_zips(cf3, sub3).fundamental_rows[0]
    assert row3.revenue == Decimal(0)
    assert "quality_flags" not in json.loads(row3.source_tags_json)


def test_tdc_partial_revenue_tag_bypassed_via_accounting_identity_and_ytd(tmp_path: Path) -> None:
    # TDC (CIK 0000816761, 10-Q Q3): Revenues=11M vs RevenueFromContract=526M == COR 262M + GP 264M
    cik = "0000816761"
    q3 = "0000816761-18-000036"
    fy = "0000816761-19-000010"
    facts = {
        "us-gaap": {
            "Revenues": {
                "units": {
                    "USD": [
                        _d(
                            11_000_000,
                            q3,
                            "10-Q",
                            2018,
                            "Q3",
                            "2018-07-01",
                            "2018-09-30",
                            "2018-11-05",
                        ),
                        # 9M YTD also contaminated by sub-item Revenues=33M
                        _d(
                            33_000_000,
                            q3,
                            "10-Q",
                            2018,
                            "Q3",
                            "2018-01-01",
                            "2018-09-30",
                            "2018-11-05",
                        ),
                        _d(
                            45_000_000,
                            fy,
                            "10-K",
                            2018,
                            "FY",
                            "2018-01-01",
                            "2018-12-31",
                            "2019-02-28",
                        ),
                    ]
                }
            },
            "RevenueFromContractWithCustomerExcludingAssessedTax": {
                "units": {
                    "USD": [
                        _d(
                            526_000_000,
                            q3,
                            "10-Q",
                            2018,
                            "Q3",
                            "2018-07-01",
                            "2018-09-30",
                            "2018-11-05",
                        ),
                        _d(
                            1_570_000_000,
                            q3,
                            "10-Q",
                            2018,
                            "Q3",
                            "2018-01-01",
                            "2018-09-30",
                            "2018-11-05",
                        ),
                        _d(
                            2_160_000_000,
                            fy,
                            "10-K",
                            2018,
                            "FY",
                            "2018-01-01",
                            "2018-12-31",
                            "2019-02-28",
                        ),
                    ]
                }
            },
            "CostOfGoodsAndServicesSold": {
                "units": {
                    "USD": [
                        _d(
                            262_000_000,
                            q3,
                            "10-Q",
                            2018,
                            "Q3",
                            "2018-07-01",
                            "2018-09-30",
                            "2018-11-05",
                        ),
                        _d(
                            785_000_000,
                            q3,
                            "10-Q",
                            2018,
                            "Q3",
                            "2018-01-01",
                            "2018-09-30",
                            "2018-11-05",
                        ),
                        _d(
                            1_080_000_000,
                            fy,
                            "10-K",
                            2018,
                            "FY",
                            "2018-01-01",
                            "2018-12-31",
                            "2019-02-28",
                        ),
                    ]
                }
            },
            "GrossProfit": {
                "units": {
                    "USD": [
                        _d(
                            264_000_000,
                            q3,
                            "10-Q",
                            2018,
                            "Q3",
                            "2018-07-01",
                            "2018-09-30",
                            "2018-11-05",
                        ),
                        _d(
                            785_000_000,
                            q3,
                            "10-Q",
                            2018,
                            "Q3",
                            "2018-01-01",
                            "2018-09-30",
                            "2018-11-05",
                        ),
                        _d(
                            1_080_000_000,
                            fy,
                            "10-K",
                            2018,
                            "FY",
                            "2018-01-01",
                            "2018-12-31",
                            "2019-02-28",
                        ),
                    ]
                }
            },
        }
    }
    cf_zip, sub_zip = _write_single_cik_zips(
        tmp_path,
        cik=cik,
        entity_name="Teradata Corp",
        tickers=["TDC"],
        facts=facts,
        filings=[
            _sub_row(fy, "10-K", "2018-12-31", "2019-02-28T21:00:00.000Z"),
            _sub_row(q3, "10-Q", "2018-09-30", "2018-11-05T21:00:00.000Z"),
        ],
        prefix="tdc",
    )
    proj = project_bulk_companyfacts_zips(cf_zip, sub_zip)
    by_key = {(r.fiscal_period, r.period_kind): r for r in proj.fundamental_rows}
    r_q3 = by_key[("Q3", "Q")]
    assert r_q3.revenue == Decimal(526_000_000)
    q3_prov = json.loads(r_q3.source_tags_json)
    assert q3_prov["revenue"]["tag"] == "RevenueFromContractWithCustomerExcludingAssessedTax"
    assert q3_prov["revenue"]["selection_reason"] == "accounting_identity_corroborated"
    assert q3_prov["revenue"]["bypassed_candidates"][0]["value"] == "11000000"

    # Q4_DERIVED also selects RevenueFromContract... in both FY and Q3_YTD (2160M - 1570M = 590M)
    r_q4 = by_key[("Q4", "Q4_DERIVED")]
    assert r_q4.revenue == Decimal(590_000_000)


def test_mksi_1000x_revenue_conflict_and_below_gp_emit_quality_flags(tmp_path: Path) -> None:
    # MKSI (CIK 0001049502, 2018-05-08, 10-Q): 554.275B (1000x scaled) vs COR 291.42M + GP 262.855M
    cik = "0001049502"
    accn = "0001049502-18-000012"
    facts = {
        "us-gaap": {
            "RevenueFromContractWithCustomerExcludingAssessedTax": {
                "units": {
                    "USD": [
                        _d(
                            554_275_000_000,
                            accn,
                            "10-Q",
                            2018,
                            "Q1",
                            "2018-01-01",
                            "2018-03-31",
                            "2018-05-08",
                        )
                    ]
                }
            },
            "CostOfGoodsAndServicesSold": {
                "units": {
                    "USD": [
                        _d(
                            291_420_000,
                            accn,
                            "10-Q",
                            2018,
                            "Q1",
                            "2018-01-01",
                            "2018-03-31",
                            "2018-05-08",
                        )
                    ]
                }
            },
            "GrossProfit": {
                "units": {
                    "USD": [
                        _d(
                            262_855_000,
                            accn,
                            "10-Q",
                            2018,
                            "Q1",
                            "2018-01-01",
                            "2018-03-31",
                            "2018-05-08",
                        )
                    ]
                }
            },
        }
    }
    cf_zip, sub_zip = _write_single_cik_zips(
        tmp_path,
        cik=cik,
        entity_name="MKS Instruments Inc",
        tickers=["MKSI"],
        facts=facts,
        filings=[_sub_row(accn, "10-Q", "2018-03-31", "2018-05-08T16:00:00.000Z")],
        prefix="mksi",
    )
    row = project_bulk_companyfacts_zips(cf_zip, sub_zip).fundamental_rows[0]
    # Native value is preserved (not silently altered), with explicit ERROR flag
    assert row.revenue == Decimal(554_275_000_000)
    prov = json.loads(row.source_tags_json)
    conflict = next(f for f in prov["quality_flags"] if f["code"] == "REVENUE_IDENTITY_CONFLICT")
    assert conflict["severity"] == "ERROR"
    assert conflict["reason"] == "scale_mismatch_vs_cor_plus_gp"
    assert conflict["expected_revenue"] == "554275000"
    assert conflict["ratio"] == "1000"

    # Also test revenue << gross_profit without cost_of_revenue
    accn2 = "0001049502-18-000020"
    facts2 = {
        "us-gaap": {
            "Revenues": {
                "units": {
                    "USD": [
                        _d(
                            11_000_000,
                            accn2,
                            "10-Q",
                            2018,
                            "Q2",
                            "2018-04-01",
                            "2018-06-30",
                            "2018-08-08",
                        )
                    ]
                }
            },
            "GrossProfit": {
                "units": {
                    "USD": [
                        _d(
                            264_000_000,
                            accn2,
                            "10-Q",
                            2018,
                            "Q2",
                            "2018-04-01",
                            "2018-06-30",
                            "2018-08-08",
                        )
                    ]
                }
            },
        }
    }
    cf2, sub2 = _write_single_cik_zips(
        tmp_path,
        cik=cik,
        entity_name="MKS Instruments Inc",
        tickers=["MKSI"],
        facts=facts2,
        filings=[_sub_row(accn2, "10-Q", "2018-06-30", "2018-08-08T16:00:00.000Z")],
        prefix="mksi_low",
    )
    row2 = project_bulk_companyfacts_zips(cf2, sub2).fundamental_rows[0]
    prov2 = json.loads(row2.source_tags_json)
    assert any(
        f["code"] == "REVENUE_IDENTITY_CONFLICT"
        and f["severity"] == "ERROR"
        and f["reason"] == "revenue_below_gross_profit"
        for f in prov2["quality_flags"]
    )


def test_axp_and_nav_unscaled_diluted_shares_rejected_with_provenance(tmp_path: Path) -> None:
    # AXP (CIK 0000004962, 2019-04-23, 10-Q): diluted_shares=843 vs DEI=835,080,540 and NI/EPS=861M
    axp_cik = "0000004962"
    axp_accn = "0000004962-19-000025"
    axp_facts = {
        "us-gaap": {
            "NetIncomeLoss": {
                "units": {
                    "USD": [
                        _d(
                            1_550_000_000,
                            axp_accn,
                            "10-Q",
                            2019,
                            "Q1",
                            "2019-01-01",
                            "2019-03-31",
                            "2019-04-23",
                        )
                    ]
                }
            },
            "EarningsPerShareDiluted": {
                "units": {
                    "USD/shares": [
                        _d(
                            Decimal("1.80"),
                            axp_accn,
                            "10-Q",
                            2019,
                            "Q1",
                            "2019-01-01",
                            "2019-03-31",
                            "2019-04-23",
                        )
                    ]
                }
            },
            "WeightedAverageNumberOfDilutedSharesOutstanding": {
                "units": {
                    "shares": [
                        _d(
                            843,
                            axp_accn,
                            "10-Q",
                            2019,
                            "Q1",
                            "2019-01-01",
                            "2019-03-31",
                            "2019-04-23",
                        )
                    ]
                }
            },
        },
        "dei": {
            "EntityCommonStockSharesOutstanding": {
                "units": {
                    "shares": [
                        _i(835_080_540, axp_accn, "10-Q", 2019, "Q1", "2019-04-17", "2019-04-23")
                    ]
                }
            }
        },
    }
    cf_zip, sub_zip = _write_single_cik_zips(
        tmp_path,
        cik=axp_cik,
        entity_name="American Express Co",
        tickers=["AXP"],
        facts=axp_facts,
        filings=[_sub_row(axp_accn, "10-Q", "2019-03-31", "2019-04-23T16:00:00.000Z")],
        prefix="axp",
    )
    axp_row = project_bulk_companyfacts_zips(cf_zip, sub_zip).fundamental_rows[0]
    assert axp_row.diluted_shares is None
    assert axp_row.dei_shares_outstanding == Decimal(835_080_540)
    axp_prov = json.loads(axp_row.source_tags_json)
    assert "diluted_shares" not in axp_prov
    assert axp_prov["rejected_diluted_shares"]["value"] == "843"
    assert any(
        f["code"] == "DILUTED_SHARES_REJECTED" and f["reason"] == "contradicts_dei_and_ni_eps"
        for f in axp_prov["quality_flags"]
    )

    # NAV (CIK 0000808450, 2015-12-17, 10-K): diluted_shares=11.21, negative NI/EPS (same sign -> +81.78M)
    nav_cik = "0000808450"
    nav_accn = "0000808450-15-000050"
    nav_facts = {
        "us-gaap": {
            "NetIncomeLoss": {
                "units": {
                    "USD": [
                        _d(
                            -184_000_000,
                            nav_accn,
                            "10-K",
                            2015,
                            "FY",
                            "2014-11-01",
                            "2015-10-31",
                            "2015-12-17",
                        )
                    ]
                }
            },
            "EarningsPerShareDiluted": {
                "units": {
                    "USD/shares": [
                        _d(
                            Decimal("-2.25"),
                            nav_accn,
                            "10-K",
                            2015,
                            "FY",
                            "2014-11-01",
                            "2015-10-31",
                            "2015-12-17",
                        )
                    ]
                }
            },
            "WeightedAverageNumberOfDilutedSharesOutstanding": {
                "units": {
                    "shares": [
                        _d(
                            Decimal("11.21"),
                            nav_accn,
                            "10-K",
                            2015,
                            "FY",
                            "2014-11-01",
                            "2015-10-31",
                            "2015-12-17",
                        )
                    ]
                }
            },
        }
    }
    cf_nav, sub_nav = _write_single_cik_zips(
        tmp_path,
        cik=nav_cik,
        entity_name="Navistar International Corp",
        tickers=["NAV"],
        facts=nav_facts,
        filings=[_sub_row(nav_accn, "10-K", "2015-10-31", "2015-12-17T16:00:00.000Z")],
        prefix="nav",
    )
    nav_row = project_bulk_companyfacts_zips(cf_nav, sub_nav).fundamental_rows[0]
    assert nav_row.diluted_shares is None
    nav_prov = json.loads(nav_row.source_tags_json)
    assert nav_prov["rejected_diluted_shares"]["value"] == "11.21"
    assert any(
        f["code"] == "DILUTED_SHARES_REJECTED" and f["reason"] == "contradicts_ni_eps"
        for f in nav_prov["quality_flags"]
    )


def test_bti_ajg_eix_implausible_dei_shares_rejected_including_q4_derived(tmp_path: Path) -> None:
    # BTI (CIK 0001303523, 2020-03-26, 20-F): diluted_shares=None, dei=2.456520738e15 (> 1e13)
    bti_cik = "0001303523"
    bti_q3 = f"{bti_cik}-19-000010"
    bti_fy = f"{bti_cik}-20-000005"
    bti_facts = {
        "ifrs-full": {
            "Revenue": {
                "units": {
                    "GBP": [
                        _d(
                            18_000_000_000,
                            bti_q3,
                            "10-Q",
                            2019,
                            "Q3",
                            "2019-01-01",
                            "2019-09-30",
                            "2019-11-01",
                        ),
                        _d(
                            25_877_000_000,
                            bti_fy,
                            "20-F",
                            2019,
                            "FY",
                            "2019-01-01",
                            "2019-12-31",
                            "2020-03-26",
                        ),
                    ]
                }
            },
            "ProfitLoss": {
                "units": {
                    "GBP": [
                        _d(
                            5_704_000_000,
                            bti_fy,
                            "20-F",
                            2019,
                            "FY",
                            "2019-01-01",
                            "2019-12-31",
                            "2020-03-26",
                        )
                    ]
                }
            },
            "DilutedEarningsLossPerShare": {
                "units": {
                    "GBP/shares": [
                        _d(
                            Decimal("2.49"),
                            bti_fy,
                            "20-F",
                            2019,
                            "FY",
                            "2019-01-01",
                            "2019-12-31",
                            "2020-03-26",
                        )
                    ]
                }
            },
        },
        "dei": {
            "EntityCommonStockSharesOutstanding": {
                "units": {
                    "shares": [
                        _i(
                            2_456_520_738_000_000,
                            bti_fy,
                            "20-F",
                            2019,
                            "FY",
                            "2020-02-28",
                            "2020-03-26",
                        )
                    ]
                }
            }
        },
    }
    cf_bti, sub_bti = _write_single_cik_zips(
        tmp_path,
        cik=bti_cik,
        entity_name="British American Tobacco plc",
        tickers=["BTI"],
        facts=bti_facts,
        filings=[
            _sub_row(bti_fy, "20-F", "2019-12-31", "2020-03-26T12:00:00.000Z"),
            _sub_row(bti_q3, "10-Q", "2019-09-30", "2019-11-01T12:00:00.000Z"),
        ],
        prefix="bti",
    )
    bti_proj = project_bulk_companyfacts_zips(cf_bti, sub_bti)
    by_pk = {r.period_kind: r for r in bti_proj.fundamental_rows}
    for pk in ("FY", "Q4_DERIVED"):
        row = by_pk[pk]
        assert row.dei_shares_outstanding is None
        assert row.dei_shares_outstanding_end is None
        prov = json.loads(row.source_tags_json)
        assert "dei_common_shares_outstanding" not in prov
        assert prov["rejected_dei_common_shares_outstanding"]["value"] == "2456520738000000"
        assert any(
            f["code"] == "DEI_SHARES_REJECTED" and f["reason"] == "exceeds_1e13"
            for f in prov["quality_flags"]
        )

    # AJG / EIX style: dei > 1e13 while diluted_shares is valid -> only dei rejected, diluted kept
    ajg_cik = "0000354190"
    ajg_accn = f"{ajg_cik}-20-000020"
    ajg_facts = {
        "us-gaap": {
            "WeightedAverageNumberOfDilutedSharesOutstanding": {
                "units": {
                    "shares": [
                        _d(
                            191_000_000,
                            ajg_accn,
                            "10-Q",
                            2020,
                            "Q2",
                            "2020-04-01",
                            "2020-06-30",
                            "2020-07-31",
                        )
                    ]
                }
            }
        },
        "dei": {
            "EntityCommonStockSharesOutstanding": {
                "units": {
                    "shares": [
                        _i(
                            191_000_000_000_000,
                            ajg_accn,
                            "10-Q",
                            2020,
                            "Q2",
                            "2020-07-24",
                            "2020-07-31",
                        )
                    ]
                }
            }
        },
    }
    cf_ajg, sub_ajg = _write_single_cik_zips(
        tmp_path,
        cik=ajg_cik,
        entity_name="Arthur J Gallagher & Co",
        tickers=["AJG"],
        facts=ajg_facts,
        filings=[_sub_row(ajg_accn, "10-Q", "2020-06-30", "2020-07-31T16:00:00.000Z")],
        prefix="ajg",
    )
    ajg_row = project_bulk_companyfacts_zips(cf_ajg, sub_ajg).fundamental_rows[0]
    assert ajg_row.diluted_shares == Decimal(191_000_000)
    assert ajg_row.dei_shares_outstanding is None

    # DEI <= 1e13 (e.g. 2.456e12) contradicting NI/EPS (2.456e9) by >= 1000x also rejected on FY & Q4_DERIVED
    sub13_cik = "0000827052"
    sub13_q3 = f"{sub13_cik}-19-000010"
    sub13_fy = f"{sub13_cik}-20-000001"
    sub13_facts = {
        "us-gaap": {
            "Revenues": {
                "units": {
                    "USD": [
                        _d(
                            9_000_000_000,
                            sub13_q3,
                            "10-Q",
                            2019,
                            "Q3",
                            "2019-01-01",
                            "2019-09-30",
                            "2019-11-01",
                        ),
                        _d(
                            12_347_000_000,
                            sub13_fy,
                            "10-K",
                            2019,
                            "FY",
                            "2019-01-01",
                            "2019-12-31",
                            "2020-02-28",
                        ),
                    ]
                }
            },
            "NetIncomeLoss": {
                "units": {
                    "USD": [
                        _d(
                            1_284_000_000,
                            sub13_fy,
                            "10-K",
                            2019,
                            "FY",
                            "2019-01-01",
                            "2019-12-31",
                            "2020-02-28",
                        )
                    ]
                }
            },
            "EarningsPerShareDiluted": {
                "units": {
                    "USD/shares": [
                        _d(
                            Decimal("3.55"),
                            sub13_fy,
                            "10-K",
                            2019,
                            "FY",
                            "2019-01-01",
                            "2019-12-31",
                            "2020-02-28",
                        )
                    ]
                }
            },
        },
        "dei": {
            "EntityCommonStockSharesOutstanding": {
                "units": {
                    "shares": [
                        _i(
                            362_000_000_000,
                            sub13_fy,
                            "10-K",
                            2019,
                            "FY",
                            "2020-02-20",
                            "2020-02-28",
                        )
                    ]
                }
            }
        },
    }
    cf_eix, sub_eix = _write_single_cik_zips(
        tmp_path,
        cik=sub13_cik,
        entity_name="Edison International",
        tickers=["EIX"],
        facts=sub13_facts,
        filings=[
            _sub_row(sub13_fy, "10-K", "2019-12-31", "2020-02-28T16:00:00.000Z"),
            _sub_row(sub13_q3, "10-Q", "2019-09-30", "2019-11-01T16:00:00.000Z"),
        ],
        prefix="eix",
    )
    eix_proj = project_bulk_companyfacts_zips(cf_eix, sub_eix)
    eix_pk = {r.period_kind: r for r in eix_proj.fundamental_rows}
    assert eix_pk["FY"].dei_shares_outstanding is None
    assert eix_pk["Q4_DERIVED"].dei_shares_outstanding is None
    assert any(
        f["code"] == "DEI_SHARES_REJECTED" and f["reason"] == "contradicts_ni_eps"
        for f in json.loads(eix_pk["FY"].source_tags_json)["quality_flags"]
    )


def test_fox_prespinoff_100_shares_preserved_and_pit_invariance_verified(tmp_path: Path) -> None:
    cik = "0001754301"
    pre_accn = f"{cik}-19-000001"
    post_accn = f"{cik}-19-000010"
    bad_fut_accn = f"{cik}-20-000099"
    facts = {
        "us-gaap": {
            "Revenues": {
                "units": {
                    "USD": [
                        _d(
                            2_500_000_000,
                            pre_accn,
                            "10-Q",
                            2019,
                            "Q2",
                            "2018-10-01",
                            "2018-12-31",
                            "2019-02-10",
                        ),
                        _d(
                            2_700_000_000,
                            post_accn,
                            "10-Q",
                            2019,
                            "Q3",
                            "2019-01-01",
                            "2019-03-31",
                            "2019-05-10",
                        ),
                        _d(
                            3_000_000_000,
                            bad_fut_accn,
                            "10-Q",
                            2020,
                            "Q1",
                            "2019-07-01",
                            "2019-09-30",
                            "2019-11-10",
                        ),
                    ]
                }
            },
            "NetIncomeLoss": {
                "units": {
                    "USD": [
                        _d(
                            500_000_000,
                            pre_accn,
                            "10-Q",
                            2019,
                            "Q2",
                            "2018-10-01",
                            "2018-12-31",
                            "2019-02-10",
                        ),
                        _d(
                            480_000_000,
                            post_accn,
                            "10-Q",
                            2019,
                            "Q3",
                            "2019-01-01",
                            "2019-03-31",
                            "2019-05-10",
                        ),
                        # Corroborated shares vs 1000x inflated NI (warning only, shares preserved)
                        _d(
                            500_000_000_000,
                            bad_fut_accn,
                            "10-Q",
                            2020,
                            "Q1",
                            "2019-07-01",
                            "2019-09-30",
                            "2019-11-10",
                        ),
                    ]
                }
            },
            "EarningsPerShareDiluted": {
                "units": {
                    "USD/shares": [
                        # pre_accn intentionally omits EPS (100% parent-owned pre-spinoff)
                        _d(
                            Decimal("0.80"),
                            post_accn,
                            "10-Q",
                            2019,
                            "Q3",
                            "2019-01-01",
                            "2019-03-31",
                            "2019-05-10",
                        ),
                        _d(
                            Decimal("0.83"),
                            bad_fut_accn,
                            "10-Q",
                            2020,
                            "Q1",
                            "2019-07-01",
                            "2019-09-30",
                            "2019-11-10",
                        ),
                    ]
                }
            },
            "WeightedAverageNumberOfDilutedSharesOutstanding": {
                "units": {
                    "shares": [
                        _d(
                            100,
                            pre_accn,
                            "10-Q",
                            2019,
                            "Q2",
                            "2018-10-01",
                            "2018-12-31",
                            "2019-02-10",
                        ),
                        _d(
                            600_000_000,
                            post_accn,
                            "10-Q",
                            2019,
                            "Q3",
                            "2019-01-01",
                            "2019-03-31",
                            "2019-05-10",
                        ),
                        _d(
                            600_000_000,
                            bad_fut_accn,
                            "10-Q",
                            2020,
                            "Q1",
                            "2019-07-01",
                            "2019-09-30",
                            "2019-11-10",
                        ),
                    ]
                }
            },
        },
        "dei": {
            "EntityCommonStockSharesOutstanding": {
                "units": {
                    "shares": [
                        _i(100, pre_accn, "10-Q", 2019, "Q2", "2018-12-31", "2019-02-10"),
                        _i(600_000_000, post_accn, "10-Q", 2019, "Q3", "2019-05-01", "2019-05-10"),
                        _i(
                            600_000_000,
                            bad_fut_accn,
                            "10-Q",
                            2020,
                            "Q1",
                            "2019-11-01",
                            "2019-11-10",
                        ),
                    ]
                }
            }
        },
    }
    filings_all = [
        _sub_row(pre_accn, "10-Q", "2018-12-31", "2019-02-10T16:00:00.000Z"),
        _sub_row(post_accn, "10-Q", "2019-03-31", "2019-05-10T16:00:00.000Z"),
        _sub_row(bad_fut_accn, "10-Q", "2019-09-30", "2019-11-10T16:00:00.000Z"),
    ]
    cf_zip, sub_zip = _write_single_cik_zips(
        tmp_path,
        cik=cik,
        entity_name="Fox Corp",
        tickers=["FOX"],
        facts=facts,
        filings=filings_all,
        prefix="fox",
    )
    proj_full = project_bulk_companyfacts_zips(cf_zip, sub_zip)
    by_accn = {r.accession_number: r for r in proj_full.fundamental_rows}

    # Pre-spinoff 100 shares preserved with zero quality flags
    assert by_accn[pre_accn].diluted_shares == Decimal(100)
    assert by_accn[pre_accn].dei_shares_outstanding == Decimal(100)
    assert "quality_flags" not in json.loads(by_accn[pre_accn].source_tags_json)

    # Post-spinoff 600M shares preserved cleanly despite prior 100-share baseline
    assert by_accn[post_accn].diluted_shares == Decimal(600_000_000)
    assert by_accn[post_accn].dei_shares_outstanding == Decimal(600_000_000)
    assert "quality_flags" not in json.loads(by_accn[post_accn].source_tags_json)

    # Corroborated (diluted=600M, dei=600M) vs outlier NI/EPS preserves shares & emits warning
    assert by_accn[bad_fut_accn].diluted_shares == Decimal(600_000_000)
    assert by_accn[bad_fut_accn].dei_shares_outstanding == Decimal(600_000_000)
    assert any(
        f["code"] == "SHARES_NI_EPS_CONFLICT" and f["severity"] == "WARNING"
        for f in json.loads(by_accn[bad_fut_accn].source_tags_json)["quality_flags"]
    )

    # PIT invariance: cutoff before bad_fut_accn yields identical earlier rows & valid dataset
    cutoff = datetime(2019, 6, 1, tzinfo=UTC)
    proj_cut = project_bulk_companyfacts_zips(cf_zip, sub_zip, acceptance_upper=cutoff)
    assert [r for r in proj_cut.fundamental_rows] == [
        r for r in proj_full.fundamental_rows if r.accepted_at <= cutoff
    ]
    out_dir = tmp_path / "fox-dataset"
    build_bulk_companyfacts_dataset(cf_zip, sub_zip, out_dir, acceptance_upper=cutoff)
    manifest = validate_bulk_companyfacts_dataset(out_dir)
    assert manifest["counts"]["fundamental_row_count"] == 2


def test_q4_derived_inherits_fy_corroborated_dei_shares_after_reverse_split(tmp_path: Path) -> None:
    # P2 regression: prior FY has 100B shares; current FY has diluted=10M and dei=10M (10,000x
    # reverse-split drop, no EPS). Both FY and Q4_DERIVED must keep dei=10M cleanly without flags.
    cik = "0000123456"
    fy18 = f"{cik}-19-000001"
    q3_19 = f"{cik}-19-000010"
    fy19 = f"{cik}-20-000001"
    facts = {
        "us-gaap": {
            "Revenues": {
                "units": {
                    "USD": [
                        _d(
                            1_000_000_000,
                            fy18,
                            "10-K",
                            2018,
                            "FY",
                            "2018-01-01",
                            "2018-12-31",
                            "2019-02-20",
                        ),
                        _d(
                            800_000_000,
                            q3_19,
                            "10-Q",
                            2019,
                            "Q3",
                            "2019-01-01",
                            "2019-09-30",
                            "2019-11-05",
                        ),
                        _d(
                            1_100_000_000,
                            fy19,
                            "10-K",
                            2019,
                            "FY",
                            "2019-01-01",
                            "2019-12-31",
                            "2020-02-20",
                        ),
                    ]
                }
            },
            "WeightedAverageNumberOfDilutedSharesOutstanding": {
                "units": {
                    "shares": [
                        _d(
                            100_000_000_000,
                            fy18,
                            "10-K",
                            2018,
                            "FY",
                            "2018-01-01",
                            "2018-12-31",
                            "2019-02-20",
                        ),
                        _d(
                            10_000_000,
                            fy19,
                            "10-K",
                            2019,
                            "FY",
                            "2019-01-01",
                            "2019-12-31",
                            "2020-02-20",
                        ),
                    ]
                }
            },
        },
        "dei": {
            "EntityCommonStockSharesOutstanding": {
                "units": {
                    "shares": [
                        _i(100_000_000_000, fy18, "10-K", 2018, "FY", "2019-02-10", "2019-02-20"),
                        _i(10_000_000, fy19, "10-K", 2019, "FY", "2020-02-10", "2020-02-20"),
                    ]
                }
            }
        },
    }
    cf_zip, sub_zip = _write_single_cik_zips(
        tmp_path,
        cik=cik,
        entity_name="Reverse Split Corp",
        tickers=["RSPL"],
        facts=facts,
        filings=[
            _sub_row(fy18, "10-K", "2018-12-31", "2019-02-20T16:00:00.000Z"),
            _sub_row(q3_19, "10-Q", "2019-09-30", "2019-11-05T16:00:00.000Z"),
            _sub_row(fy19, "10-K", "2019-12-31", "2020-02-20T16:00:00.000Z"),
        ],
        prefix="rspl",
    )
    proj = project_bulk_companyfacts_zips(cf_zip, sub_zip)
    fy19_rows = {r.period_kind: r for r in proj.fundamental_rows if r.fiscal_year == 2019}
    assert fy19_rows["FY"].dei_shares_outstanding == Decimal(10_000_000)
    assert fy19_rows["Q4_DERIVED"].dei_shares_outstanding == Decimal(10_000_000)
    assert "quality_flags" not in json.loads(fy19_rows["FY"].source_tags_json)
    assert "quality_flags" not in json.loads(fy19_rows["Q4_DERIVED"].source_tags_json)


def test_revenue_currency_parity_and_ytd_recheck_deduplicates_conflict(tmp_path: Path) -> None:
    from datetime import date

    from ohmydata.providers.sec._bulk_zip_models import select_metric_fact
    from ohmydata.providers.sec._companyfacts_models import SecCompanyFactsFact

    def _f(ns: str, tag: str, unit: str, val: int) -> SecCompanyFactsFact:
        return SecCompanyFactsFact(
            namespace=ns,
            tag=tag,
            unit=unit,
            value=Decimal(val),
            accn="0000000001-20-000001",
            form="10-K",
            fy=2020,
            fp="FY",
            start=date(2020, 1, 1),
            end=date(2020, 12, 31),
            filed=date(2021, 2, 1),
            frame=None,
        )

    # P3: Mixed-currency direct call with currency=None must NOT corroborate USD rev via EUR COR+GP
    mixed = [
        _f("us-gaap", "Revenues", "EUR", 200),
        _f("us-gaap", "RevenueFromContractWithCustomerExcludingAssessedTax", "USD", 500),
        _f("us-gaap", "CostOfRevenue", "EUR", 300),
        _f("us-gaap", "GrossProfit", "EUR", 200),
    ]
    chosen = select_metric_fact("revenue", mixed)
    assert chosen is not None
    assert chosen.unit == "EUR"
    assert chosen.value == Decimal(200)

    # P3: Q2 direct revenue=11M + GP=264M (initial flag revenue_below_gross_profit), then YTD
    # derives COR=262M -> check_revenue_identity replaces stale flag with single COR+GP conflict
    cik = "0000777888"
    q1 = f"{cik}-20-000001"
    q2 = f"{cik}-20-000002"
    facts = {
        "us-gaap": {
            "Revenues": {
                "units": {
                    "USD": [
                        _d(
                            500_000_000,
                            q1,
                            "10-Q",
                            2020,
                            "Q1",
                            "2020-01-01",
                            "2020-03-31",
                            "2020-05-01",
                        ),
                        _d(
                            11_000_000,
                            q2,
                            "10-Q",
                            2020,
                            "Q2",
                            "2020-04-01",
                            "2020-06-30",
                            "2020-08-01",
                        ),
                    ]
                }
            },
            "GrossProfit": {
                "units": {
                    "USD": [
                        _d(
                            250_000_000,
                            q1,
                            "10-Q",
                            2020,
                            "Q1",
                            "2020-01-01",
                            "2020-03-31",
                            "2020-05-01",
                        ),
                        _d(
                            264_000_000,
                            q2,
                            "10-Q",
                            2020,
                            "Q2",
                            "2020-04-01",
                            "2020-06-30",
                            "2020-08-01",
                        ),
                    ]
                }
            },
            "CostOfGoodsAndServicesSold": {
                "units": {
                    "USD": [
                        _d(
                            250_000_000,
                            q1,
                            "10-Q",
                            2020,
                            "Q1",
                            "2020-01-01",
                            "2020-03-31",
                            "2020-05-01",
                        ),
                        # Q2 only reported 6M YTD (512M - 250M = 262M)
                        _d(
                            512_000_000,
                            q2,
                            "10-Q",
                            2020,
                            "Q2",
                            "2020-01-01",
                            "2020-06-30",
                            "2020-08-01",
                        ),
                    ]
                }
            },
        }
    }
    cf_zip, sub_zip = _write_single_cik_zips(
        tmp_path,
        cik=cik,
        entity_name="YTD Recheck Corp",
        tickers=["YRCH"],
        facts=facts,
        filings=[
            _sub_row(q1, "10-Q", "2020-03-31", "2020-05-01T16:00:00.000Z"),
            _sub_row(q2, "10-Q", "2020-06-30", "2020-08-01T16:00:00.000Z"),
        ],
        prefix="yrch",
    )
    rows = {
        r.fiscal_period: r for r in project_bulk_companyfacts_zips(cf_zip, sub_zip).fundamental_rows
    }
    q2_prov = json.loads(rows["Q2"].source_tags_json)
    rev_conflicts = [
        f for f in q2_prov["quality_flags"] if f["code"] == "REVENUE_IDENTITY_CONFLICT"
    ]
    assert len(rev_conflicts) == 1
    assert rev_conflicts[0]["expected_revenue"] == "526000000"


def test_lu_1000x_pit_share_jump_above_2e11_rejected_and_isolated_from_future(
    tmp_path: Path,
) -> None:
    # Real LU (CIK 0001816007, 20-F) pattern:
    # 2021-03-11: dei = 1,231,150,560 (~1.23B)
    # 2022-05-02: diluted = 1,359,751,776,000 (~1.36T, eps=None, dei=None) -> 1104x jump > 2e11
    # 2023-04-07: diluted = 1,147,368,000, dei = 1,145,993,969 (~1.15B)
    cik = "0001816007"
    acc20 = f"{cik}-21-000001"
    acc21 = f"{cik}-22-000001"
    acc22 = f"{cik}-23-000001"
    facts = {
        "ifrs-full": {
            "Revenue": {
                "units": {
                    "CNY": [
                        _d(
                            52_046_000_000,
                            acc20,
                            "20-F",
                            2020,
                            "FY",
                            "2020-01-01",
                            "2020-12-31",
                            "2021-03-11",
                        ),
                        _d(
                            61_835_000_000,
                            acc21,
                            "20-F",
                            2021,
                            "FY",
                            "2021-01-01",
                            "2021-12-31",
                            "2022-05-02",
                        ),
                        _d(
                            52_605_000_000,
                            acc22,
                            "20-F",
                            2022,
                            "FY",
                            "2022-01-01",
                            "2022-12-31",
                            "2023-04-07",
                        ),
                    ]
                }
            },
            "AdjustedWeightedAverageShares": {
                "units": {
                    "shares": [
                        _d(
                            1_359_751_776_000,
                            acc21,
                            "20-F",
                            2021,
                            "FY",
                            "2021-01-01",
                            "2021-12-31",
                            "2022-05-02",
                        ),
                        _d(
                            1_147_368_000,
                            acc22,
                            "20-F",
                            2022,
                            "FY",
                            "2022-01-01",
                            "2022-12-31",
                            "2023-04-07",
                        ),
                    ]
                }
            },
        },
        "dei": {
            "EntityCommonStockSharesOutstanding": {
                "units": {
                    "shares": [
                        _i(1_231_150_560, acc20, "20-F", 2020, "FY", "2020-12-31", "2021-03-11"),
                        _i(1_145_993_969, acc22, "20-F", 2022, "FY", "2022-12-31", "2023-04-07"),
                    ]
                }
            }
        },
    }
    cf_zip, sub_zip = _write_single_cik_zips(
        tmp_path,
        cik=cik,
        entity_name="Lufax Holding Ltd",
        tickers=["LU"],
        facts=facts,
        filings=[
            _sub_row(acc20, "20-F", "2020-12-31", "2021-03-11T12:00:00.000Z"),
            _sub_row(acc21, "20-F", "2021-12-31", "2022-05-02T12:00:00.000Z"),
            _sub_row(acc22, "20-F", "2022-12-31", "2023-04-07T12:00:00.000Z"),
        ],
        prefix="lu",
    )
    proj = project_bulk_companyfacts_zips(cf_zip, sub_zip)
    by_accn = {r.accession_number: r for r in proj.fundamental_rows}

    assert by_accn[acc20].dei_shares_outstanding == Decimal(1_231_150_560)
    assert by_accn[acc21].diluted_shares is None
    prov21 = json.loads(by_accn[acc21].source_tags_json)
    assert prov21["rejected_diluted_shares"]["value"] == "1359751776000"
    assert any(
        f["code"] == "DILUTED_SHARES_REJECTED"
        and f["severity"] == "ERROR"
        and f["reason"] == "implausible_pit_scale_jump"
        and f["pit_baseline_shares"] == "1231150560"
        for f in prov21["quality_flags"]
    )

    # 2023-04-07 recovers cleanly without baseline pollution from 1.36T
    assert by_accn[acc22].diluted_shares == Decimal(1_147_368_000)
    assert by_accn[acc22].dei_shares_outstanding == Decimal(1_145_993_969)
    assert "quality_flags" not in json.loads(by_accn[acc22].source_tags_json)

    # Even if start_year=2021 omits 2020, 1.36T > 1e12 is still rejected without EPS/DEI
    proj_cut = project_bulk_companyfacts_zips(cf_zip, sub_zip, start_year=2021)
    by_cut = {r.accession_number: r for r in proj_cut.fundamental_rows}
    assert by_cut[acc21].diluted_shares is None
    assert any(
        f["code"] == "DILUTED_SHARES_REJECTED"
        and f["severity"] == "ERROR"
        and f["reason"] == "uncorroborated_exceeds_1e12"
        for f in json.loads(by_cut[acc21].source_tags_json)["quality_flags"]
    )


def test_pags_and_bak_uncorroborated_1000x_shares_flagged_and_isolated(tmp_path: Path) -> None:
    # PAGS (CIK 0001712807, 20-F, BRL): 3 consecutive years ~3.3e11 (eps=None, dei=None)
    pags_cik = "0001712807"
    pags_accns = [f"{pags_cik}-21-000001", f"{pags_cik}-22-000001", f"{pags_cik}-23-000001"]
    pags_facts = {
        "ifrs-full": {
            "Revenue": {
                "units": {
                    "BRL": [
                        _d(
                            6_811_000_000,
                            pags_accns[0],
                            "20-F",
                            2020,
                            "FY",
                            "2020-01-01",
                            "2020-12-31",
                            "2021-04-27",
                        ),
                        _d(
                            10_426_000_000,
                            pags_accns[1],
                            "20-F",
                            2021,
                            "FY",
                            "2021-01-01",
                            "2021-12-31",
                            "2022-05-02",
                        ),
                        _d(
                            15_347_000_000,
                            pags_accns[2],
                            "20-F",
                            2022,
                            "FY",
                            "2022-01-01",
                            "2022-12-31",
                            "2023-04-28",
                        ),
                    ]
                }
            },
            "AdjustedWeightedAverageShares": {
                "units": {
                    "shares": [
                        _d(
                            329_814_177_000,
                            pags_accns[0],
                            "20-F",
                            2020,
                            "FY",
                            "2020-01-01",
                            "2020-12-31",
                            "2021-04-27",
                        ),
                        _d(
                            332_174_824_000,
                            pags_accns[1],
                            "20-F",
                            2021,
                            "FY",
                            "2021-01-01",
                            "2021-12-31",
                            "2022-05-02",
                        ),
                        _d(
                            329_234_693_000,
                            pags_accns[2],
                            "20-F",
                            2022,
                            "FY",
                            "2022-01-01",
                            "2022-12-31",
                            "2023-04-28",
                        ),
                    ]
                }
            },
        }
    }
    cf_pags, sub_pags = _write_single_cik_zips(
        tmp_path,
        cik=pags_cik,
        entity_name="PagSeguro Digital Ltd",
        tickers=["PAGS"],
        facts=pags_facts,
        filings=[
            _sub_row(pags_accns[0], "20-F", "2020-12-31", "2021-04-27T12:00:00.000Z"),
            _sub_row(pags_accns[1], "20-F", "2021-12-31", "2022-05-02T12:00:00.000Z"),
            _sub_row(pags_accns[2], "20-F", "2022-12-31", "2023-04-28T12:00:00.000Z"),
        ],
        prefix="pags",
    )
    pags_proj = project_bulk_companyfacts_zips(cf_pags, sub_pags)
    for r in pags_proj.fundamental_rows:
        prov = json.loads(r.source_tags_json)
        assert any(
            f["code"] == "SHARE_COUNT_ABOVE_2E11_UNVERIFIED" and f["severity"] == "ERROR"
            for f in prov["quality_flags"]
        )

    # BAK (CIK 0001071438, 20-F, BRL):
    # 2019-10-08: 796,022,846,000 -> flagged ERROR & excluded from prior baseline;
    # 2021-05-14: 795,992,693 -> clean without spurious PIT jump warning!
    bak_cik = "0001071438"
    bak_acc1 = f"{bak_cik}-19-000001"
    bak_acc2 = f"{bak_cik}-21-000001"
    bak_facts = {
        "ifrs-full": {
            "Revenue": {
                "units": {
                    "BRL": [
                        _d(
                            52_000_000_000,
                            bak_acc1,
                            "20-F",
                            2018,
                            "FY",
                            "2018-01-01",
                            "2018-12-31",
                            "2019-10-08",
                        ),
                        _d(
                            58_543_000_000,
                            bak_acc2,
                            "20-F",
                            2020,
                            "FY",
                            "2020-01-01",
                            "2020-12-31",
                            "2021-05-14",
                        ),
                    ]
                }
            },
            "AdjustedWeightedAverageShares": {
                "units": {
                    "shares": [
                        _d(
                            796_022_846_000,
                            bak_acc1,
                            "20-F",
                            2018,
                            "FY",
                            "2018-01-01",
                            "2018-12-31",
                            "2019-10-08",
                        ),
                        _d(
                            795_992_693,
                            bak_acc2,
                            "20-F",
                            2020,
                            "FY",
                            "2020-01-01",
                            "2020-12-31",
                            "2021-05-14",
                        ),
                    ]
                }
            },
        }
    }
    cf_bak, sub_bak = _write_single_cik_zips(
        tmp_path,
        cik=bak_cik,
        entity_name="Braskem S.A.",
        tickers=["BAK"],
        facts=bak_facts,
        filings=[
            _sub_row(bak_acc1, "20-F", "2018-12-31", "2019-10-08T12:00:00.000Z"),
            _sub_row(bak_acc2, "20-F", "2020-12-31", "2021-05-14T12:00:00.000Z"),
        ],
        prefix="bak",
    )
    bak_rows = {
        r.accession_number: r
        for r in project_bulk_companyfacts_zips(cf_bak, sub_bak).fundamental_rows
    }
    assert any(
        f["code"] == "SHARE_COUNT_ABOVE_2E11_UNVERIFIED" and f["severity"] == "ERROR"
        for f in json.loads(bak_rows[bak_acc1].source_tags_json)["quality_flags"]
    )
    assert bak_rows[bak_acc2].diluted_shares == Decimal(795_992_693)
    assert "quality_flags" not in json.loads(bak_rows[bak_acc2].source_tags_json)


def test_paired_uncorroborated_shares_above_bounds_rejected_and_flagged() -> None:
    """Paired diluted & DEI shares without NI/EPS must still enforce >2e11 / PIT / >1e12 gates."""
    values_jump: dict[str, Decimal | None] = {
        "net_income": Decimal(50_000_000),
        "eps_diluted": None,
        "diluted_shares": Decimal(1_500_000_000_000),
    }
    prov_jump: dict[str, object] = {"diluted_shares": {"namespace": "us-gaap", "tag": "S"}}
    dei_val, dei_end = adjudicate_row_shares(
        values_jump,
        prov_jump,
        Decimal(1_400_000_000_000),
        date(2022, 12, 31),
        {"tag": "dei:EntityCommonStockSharesOutstanding"},
        pit_baseline_shares=Decimal(1_000_000_000),
    )
    assert values_jump["diluted_shares"] is None
    assert dei_val is None
    assert dei_end is None
    assert "rejected_diluted_shares" in prov_jump
    assert "rejected_dei_common_shares_outstanding" in prov_jump
    jump_flags = {f["code"]: f["severity"] for f in prov_jump["quality_flags"]}  # type: ignore[index]
    assert jump_flags["DILUTED_SHARES_REJECTED"] == "ERROR"
    assert jump_flags["DEI_SHARES_REJECTED"] == "ERROR"

    values_330b: dict[str, Decimal | None] = {
        "net_income": Decimal(50_000_000),
        "eps_diluted": None,
        "diluted_shares": Decimal(330_000_000_000),
    }
    prov_330b: dict[str, object] = {}
    dei_ok, _ = adjudicate_row_shares(
        values_330b,
        prov_330b,
        Decimal(330_000_000_000),
        date(2022, 12, 31),
        None,
        pit_baseline_shares=None,
    )
    assert values_330b["diluted_shares"] == Decimal(330_000_000_000)
    assert dei_ok == Decimal(330_000_000_000)
    codes_330b = {f["code"]: f["severity"] for f in prov_330b["quality_flags"]}  # type: ignore[index]
    assert codes_330b == {
        "SHARE_COUNT_ABOVE_2E11_UNVERIFIED": "ERROR",
        "DEI_SHARES_ABOVE_2E11_UNVERIFIED": "ERROR",
    }

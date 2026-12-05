"""Unit tests for yfinance snapshot dataset specs and manifest v1/v2 contracts."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime

import pandas as pd
import pytest

from ohmydata.providers.yfinance import (
    R10A0_SNAPSHOT_DATASET,
    US_DUAL_SNAPSHOT_DATASET,
    CoverageError,
    SchemaMismatchError,
    YFinanceAdjustmentMode,
    YFinanceCoveragePolicy,
    YFinanceDailyBarsResult,
    YFinanceSymbolOutcome,
    get_yfinance_snapshot_dataset,
    parse_yfinance_snapshot_manifest,
    validate_yfinance_snapshot_coverage,
)


def _v2_manifest_payload() -> dict:
    symbols = list(US_DUAL_SNAPSHOT_DATASET.symbols)
    sessions = ("2018-01-03", "2019-05-08", "2019-05-09")
    symbol_start_dates = {sym: ("2019-05-08" if sym == "DBMF" else "2018-01-03") for sym in symbols}
    symbol_rows = {sym: (2 if sym == "DBMF" else 3) for sym in symbols}
    bar_rows = sum(symbol_rows.values())
    return {
        "schema_version": 2,
        "dataset": "us_dual",
        "release_id": "2019-05-09-" + "a" * 32,
        "release_path": "releases/2019-05-09-" + "a" * 32,
        "provider": "yfinance",
        "endpoint": "daily_bars",
        "request_identity": "yfinance:daily_bars:us_dual:2018-01-03:2019-05-10",
        "omd_version": "0.8.2",
        "yfinance_version": "1.8.0",
        "effective_parameters": {
            "adjustment_mode": "RAW_WITH_ADJ_CLOSE",
            "batch_policy": "STRICT",
            "end_date_exclusive": "2019-05-10",
            "include_actions": True,
            "interval": "1d",
            "keepna": True,
            "repair": False,
            "repair_policy": "PER_SYMBOL",
            "start_date": "2018-01-03",
            "symbols": symbols,
        },
        "retrieved_at": datetime(2019, 5, 9, 23, 0, tzinfo=UTC).isoformat(),
        "warnings": [],
        "start_date": "2018-01-03",
        "through_session": "2019-05-09",
        "coverage_policy": "EXPLICIT_COVERAGE_START",
        "volume_policy": "NON_NEGATIVE",
        "symbols": symbols,
        "symbol_start_dates": symbol_start_dates,
        "symbol_rows": symbol_rows,
        "bar_rows": bar_rows,
        "files": {
            "daily_bars.parquet": {
                "bytes": 1024,
                "sha256": "b" * 64,
                "rows": bar_rows,
            },
            "corporate_actions.parquet": {
                "bytes": 128,
                "sha256": "c" * 64,
                "rows": len(sessions) - 2,
            },
        },
    }


def test_snapshot_dataset_specs():
    r10a0 = get_yfinance_snapshot_dataset("r10a0")
    us_dual = get_yfinance_snapshot_dataset("US_DUAL")
    assert r10a0 == R10A0_SNAPSHOT_DATASET
    assert us_dual == US_DUAL_SNAPSHOT_DATASET
    assert len(r10a0.symbols) == 13
    assert len(us_dual.symbols) == 16
    assert set(us_dual.symbols) == set(r10a0.symbols) | {"DBMF", "PDBC", "BIL"}
    assert us_dual.symbol_start_dates["DBMF"] == date(2019, 5, 8)
    assert us_dual.symbol_start_dates["PDBC"] == date(2018, 1, 3)
    assert us_dual.symbol_start_dates["BIL"] == date(2018, 1, 3)
    assert us_dual.require_positive_volume is False
    with pytest.raises(ValueError, match="Unknown yfinance snapshot dataset"):
        get_yfinance_snapshot_dataset("unknown")
    with pytest.raises(ValueError, match="symbol_start_dates keys"):
        type(us_dual)(
            dataset="custom",
            schema_version=2,
            symbols=("SPY",),
            start_date=date(2018, 1, 3),
            symbol_start_dates={},
            coverage_policy=YFinanceCoveragePolicy.EXPLICIT_COVERAGE_START,
        )


def test_parse_and_validate_v2_manifest():
    payload = _v2_manifest_payload()
    manifest = parse_yfinance_snapshot_manifest(
        json.dumps(payload),
        expected_dataset="us_dual",
        expected_schema_version=2,
        expected_yfinance_version="1.8.0",
    )
    assert manifest.schema_version == 2
    assert manifest.dataset == "us_dual"
    assert manifest.coverage_policy == YFinanceCoveragePolicy.EXPLICIT_COVERAGE_START
    assert manifest.volume_policy == "NON_NEGATIVE"
    assert manifest.symbol_start_dates["DBMF"] == date(2019, 5, 8)
    assert manifest.symbol_rows is not None
    assert manifest.symbol_rows["DBMF"] == 2
    assert manifest.bar_rows == 47
    validate_yfinance_snapshot_coverage(
        manifest, (datetime(2018, 1, 3, tzinfo=UTC), date(2019, 5, 8), "2019-05-09")
    )
    with pytest.raises(CoverageError, match="do not match manifest"):
        validate_yfinance_snapshot_coverage(manifest, (date(2019, 5, 8), date(2019, 5, 9)))


def test_parse_v1_manifest_defaults():
    symbols = list(R10A0_SNAPSHOT_DATASET.symbols)
    payload = {
        "schema_version": 1,
        "dataset": "r10a0",
        "release_id": "2025-07-08-" + "d" * 32,
        "release_path": "releases/2025-07-08-" + "d" * 32,
        "provider": "yfinance",
        "endpoint": "daily_bars",
        "request_identity": "req-1",
        "omd_version": "0.8.2",
        "yfinance_version": "1.8.0",
        "effective_parameters": {"interval": "1d"},
        "retrieved_at": datetime(2025, 7, 8, 23, 0, tzinfo=UTC).isoformat(),
        "warnings": [],
        "start_date": "2025-07-07",
        "through_session": "2025-07-08",
        "symbols": symbols,
        "bar_rows": 26,
        "files": {
            "daily_bars.parquet": {"bytes": 500, "sha256": "e" * 64, "rows": 26},
            "corporate_actions.parquet": {"bytes": 100, "sha256": "f" * 64, "rows": 0},
        },
    }
    manifest = parse_yfinance_snapshot_manifest(
        payload, expected_dataset="r10a0", expected_schema_version=1
    )
    assert manifest.symbol_rows is None
    assert manifest.coverage_policy == YFinanceCoveragePolicy.STRICT_EXPECTED_SESSIONS
    assert manifest.symbol_start_dates["SPY"] == date(2025, 7, 7)
    validate_yfinance_snapshot_coverage(manifest, (date(2025, 7, 7), date(2025, 7, 8)))


@pytest.mark.parametrize(
    ("mutator", "match"),
    [
        (lambda p: p.update({"bar_rows": 99}), "daily_bars.parquet rows"),
        (
            lambda p: (
                p["symbol_rows"].update({"DBMF": 1})
                or p.update({"bar_rows": 46})
                or p["files"]["daily_bars.parquet"].update({"rows": 46})
            ),
            None,
        ),
        (lambda p: p["effective_parameters"].update({"repair": 0}), "effective_parameters"),
        (lambda p: p["symbol_start_dates"].pop("DBMF"), "symbol_start_dates"),
        (lambda p: p["files"]["daily_bars.parquet"].update({"sha256": "bad"}), "sha256"),
        (lambda p: p.update({"volume_policy": "INVALID"}), "volume_policy"),
    ],
)
def test_v2_manifest_rejects_tampering_and_inconsistencies(mutator, match):
    payload = _v2_manifest_payload()
    mutator(payload)
    if match is None:
        manifest = parse_yfinance_snapshot_manifest(payload)
        with pytest.raises(CoverageError, match="DBMF"):
            validate_yfinance_snapshot_coverage(
                manifest, (date(2018, 1, 3), date(2019, 5, 8), date(2019, 5, 9))
            )
    else:
        with pytest.raises(SchemaMismatchError, match=match):
            parse_yfinance_snapshot_manifest(payload)


def test_result_symbol_row_counts_and_date_ranges():
    df = pd.DataFrame(
        [
            {
                "symbol": "SPY",
                "date": date(2018, 1, 3),
                "open": 1,
                "high": 1,
                "low": 1,
                "close": 1,
                "adj_close": 1,
                "volume": 10,
            },
            {
                "symbol": "SPY",
                "date": date(2019, 5, 8),
                "open": 1,
                "high": 1,
                "low": 1,
                "close": 1,
                "adj_close": 1,
                "volume": 10,
            },
            {
                "symbol": "DBMF",
                "date": date(2019, 5, 8),
                "open": 1,
                "high": 1,
                "low": 1,
                "close": 1,
                "adj_close": 1,
                "volume": 0,
            },
        ]
    )
    result = YFinanceDailyBarsResult(
        data=df,
        requested_symbols=("SPY", "DBMF"),
        returned_symbols=("DBMF", "SPY"),
        start_date="2018-01-03",
        end_date_exclusive="2019-05-09",
        yfinance_version="1.8.0",
        adjustment_mode=YFinanceAdjustmentMode.RAW_WITH_ADJ_CLOSE,
        symbol_outcomes={
            "SPY": YFinanceSymbolOutcome.COMPLETE,
            "DBMF": YFinanceSymbolOutcome.COMPLETE,
        },
    )
    assert result.symbol_row_counts() == {"SPY": 2, "DBMF": 1}
    assert result.symbol_date_ranges() == {
        "SPY": (date(2018, 1, 3), date(2019, 5, 8)),
        "DBMF": (date(2019, 5, 8), date(2019, 5, 8)),
    }

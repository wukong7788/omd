"""Offline tests for parallel Massive Scheme-A OpenWrt Docker deployment."""

from __future__ import annotations

import json
import sys
import urllib.request
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Self

import pandas as pd
import pyarrow.parquet as pq
import pytest

from ohmydata.providers.massive import (
    FREE_TIER_RATE_LIMIT,
    MassiveAdjustmentMode,
    MassiveClient,
    MassiveDailyBar,
    MassiveDailyBarsResult,
    MassiveDividendEvent,
    MassiveSplitEvent,
    MassiveSymbolOutcome,
)
from ohmydata.providers.yfinance import R10A0_SYMBOLS

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
try:
    from deploy.r10a0 import local_delivery, stitching, sync, sync_massive
finally:
    sys.path.pop(0)


def _epoch_ms(dt_str: str) -> int:
    return int(datetime.fromisoformat(dt_str).timestamp() * 1000)


class _FakeResp:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def test_stitch_recomputes_adj_close_and_retro_scales_future_split() -> None:
    baseline_bars = pd.DataFrame(
        [
            {
                "symbol": "SPY",
                "date": date(2025, 7, 1),
                "open": 100.0,
                "high": 102.0,
                "low": 99.0,
                "close": 100.0,
                "adj_close": 95.0,
                "volume": 1000,
            },
            {
                "symbol": "SPY",
                "date": date(2025, 7, 2),
                "open": 100.0,
                "high": 103.0,
                "low": 100.0,
                "close": 102.0,
                "adj_close": 96.9,
                "volume": 1100,
            },
            {
                "symbol": "SPY",
                "date": date(2025, 7, 3),
                "open": 102.0,
                "high": 105.0,
                "low": 101.0,
                "close": 104.0,
                "adj_close": 98.8,
                "volume": 1200,
            },
        ]
    )
    baseline_actions = pd.DataFrame(
        [
            {"symbol": "SPY", "date": date(2025, 7, 2), "action": "dividend", "value": 2.0},
            {"symbol": "SPY", "date": date(2025, 7, 1), "action": "capital_gain", "value": 1.0},
        ]
    )
    # 2:1 split on 2025-07-07 (strictly after baseline_end=2025-07-03) + dividend on 2025-07-08
    massive_res = MassiveDailyBarsResult(
        bars=(
            MassiveDailyBar("SPY", date(2025, 7, 2), 50.0, 51.5, 50.0, 51.0, None, 2200.4),
            MassiveDailyBar("SPY", date(2025, 7, 3), 51.0, 52.5, 50.5, 52.0, None, 2400.6),
            MassiveDailyBar("SPY", date(2025, 7, 7), 52.0, 53.0, 51.5, 52.5, None, 2600.0),
            MassiveDailyBar("SPY", date(2025, 7, 8), 52.0, 52.5, 51.0, 52.0, None, 2800.0),
        ),
        requested_symbols=("SPY",),
        returned_symbols=("SPY",),
        start_date=date(2025, 7, 2),
        end_date=date(2025, 7, 8),
        adjustment_mode=MassiveAdjustmentMode.SPLIT_ADJUSTED,
        symbol_outcomes={"SPY": MassiveSymbolOutcome.COMPLETE},
        dividends=(
            MassiveDividendEvent(
                symbol="SPY",
                ex_dividend_date=date(2025, 7, 2),
                cash_amount=1.0,
                split_adjusted_cash_amount=1.0,
            ),
            MassiveDividendEvent(
                symbol="SPY",
                ex_dividend_date=date(2025, 7, 8),
                cash_amount=0.5,
                split_adjusted_cash_amount=0.5,
            ),
        ),
        splits=(
            MassiveSplitEvent(
                symbol="SPY",
                execution_date=date(2025, 7, 7),
                split_from=1.0,
                split_to=2.0,
                ratio=2.0,
            ),
        ),
    )

    report = stitching.stitch_baseline_with_massive(
        baseline_bars,
        baseline_actions,
        massive_res,
        stitch_start=date(2025, 7, 2),
        overlap_max_rel_diff=0.005,
    )
    assert report.splits_applied_to_baseline == 1
    assert report.overlap_rows == 2
    assert report.overlap_max_close_rel_diff == pytest.approx(0.0)
    assert pd.api.types.is_integer_dtype(report.bars["volume"].dtype)

    # Baseline 2025-07-01 was scaled /2 -> close=50.0, vol*2 -> 2000; and backward-adjusted for 2025-07-02 ($1.0) and 2025-07-08 ($0.5)
    f_0702 = 1.0 - (1.0 / 50.0)
    f_0708 = 1.0 - (0.5 / 52.5)
    row_0701 = report.bars.loc[report.bars["date"] == date(2025, 7, 1)].iloc[0]
    assert row_0701["close"] == pytest.approx(50.0)
    assert row_0701["volume"] == 2000
    assert row_0701["adj_close"] == pytest.approx(50.0 * f_0702 * f_0708)

    row_0708 = report.bars.loc[report.bars["date"] == date(2025, 7, 8)].iloc[0]
    assert row_0708["adj_close"] == pytest.approx(52.0)

    cg_row = report.actions.loc[report.actions["action"] == "capital_gain"].iloc[0]
    assert cg_row["value"] == pytest.approx(0.5)


def test_stitch_rejects_null_ohlcv_with_sync_error() -> None:
    baseline_bars = pd.DataFrame(
        [
            {
                "symbol": "SPY",
                "date": date(2025, 7, 7),
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.0,
                "adj_close": 100.0,
                "volume": 100,
            }
        ]
    )
    massive_res = MassiveDailyBarsResult(
        bars=(MassiveDailyBar("SPY", date(2025, 7, 7), 100.0, 101.0, 99.0, 100.0, None, None),),
        requested_symbols=("SPY",),
        returned_symbols=("SPY",),
        start_date=date(2025, 7, 7),
        end_date=date(2025, 7, 7),
        adjustment_mode=MassiveAdjustmentMode.SPLIT_ADJUSTED,
        symbol_outcomes={"SPY": MassiveSymbolOutcome.COMPLETE},
    )
    with pytest.raises(local_delivery.SyncError, match="Non-finite or missing volume"):
        stitching.stitch_baseline_with_massive(
            baseline_bars,
            pd.DataFrame(columns=["symbol", "date", "action", "value"]),
            massive_res,
            stitch_start=date(2025, 7, 7),
        )


def test_stitch_rejects_overlap_divergence(tmp_path: Path) -> None:
    baseline_bars = pd.DataFrame(
        [
            {
                "symbol": "SPY",
                "date": date(2025, 7, 7),
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.0,
                "adj_close": 100.0,
                "volume": 100,
            }
        ]
    )
    massive_res = MassiveDailyBarsResult(
        bars=(MassiveDailyBar("SPY", date(2025, 7, 7), 100.0, 102.0, 99.0, 102.0, None, 100.0),),
        requested_symbols=("SPY",),
        returned_symbols=("SPY",),
        start_date=date(2025, 7, 7),
        end_date=date(2025, 7, 7),
        adjustment_mode=MassiveAdjustmentMode.SPLIT_ADJUSTED,
        symbol_outcomes={"SPY": MassiveSymbolOutcome.COMPLETE},
    )
    with pytest.raises(local_delivery.SyncError, match="overlap close divergence"):
        stitching.stitch_baseline_with_massive(
            baseline_bars,
            pd.DataFrame(columns=["symbol", "date", "action", "value"]),
            massive_res,
            stitch_start=date(2025, 7, 7),
            overlap_max_rel_diff=0.005,
        )


def test_local_publisher_and_massive_feishu(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out_dir = tmp_path / "output"
    pub = local_delivery.LocalPublisher(out_dir, dataset="us_dual", schema_version=2)
    assert pub.latest() is None

    staged = tmp_path / "staged"
    staged.mkdir()
    bars_file = staged / "daily_bars.parquet"
    bars_file.write_bytes(b"parquet-bars")
    actions_file = staged / "corporate_actions.parquet"
    actions_file.write_bytes(b"parquet-actions")
    manifest = {
        "schema_version": 2,
        "dataset": "us_dual",
        "release_id": "2025-07-08-abc",
        "release_path": "releases/2025-07-08-abc",
        "provider": "massive",
        "start_date": "2018-01-03",
        "through_session": "2025-07-08",
        "symbols": ["SPY"],
        "bar_rows": 1,
        "files": {
            "daily_bars.parquet": {
                "bytes": bars_file.stat().st_size,
                "sha256": local_delivery.digest(bars_file),
                "rows": 1,
            },
            "corporate_actions.parquet": {
                "bytes": actions_file.stat().st_size,
                "sha256": local_delivery.digest(actions_file),
                "rows": 0,
            },
        },
        "massive_stitch": {
            "baseline_end": "2025-07-07",
            "overlap_rows": 16,
            "overlap_max_close_rel_diff": 0.0001,
        },
    }
    manifest_text = json.dumps(manifest)
    (staged / "manifest.json").write_text(manifest_text, encoding="utf-8")
    pointer = tmp_path / "latest.json"
    pointer.write_text(manifest_text, encoding="utf-8")

    pub.publish(staged, pointer, "releases/2025-07-08-abc")
    loaded = pub.latest()
    assert loaded is not None
    assert loaded["release_id"] == "2025-07-08-abc"
    assert (out_dir / "commits" / "2025-07-08-abc.json").is_file()
    assert (out_dir / "releases" / "2025-07-08-abc" / "daily_bars.parquet").is_file()
    assert (out_dir / "releases" / "2025-07-08-abc" / "corporate_actions.parquet").is_file()

    # Rejects incomplete staged release missing declared corporate_actions.parquet
    incomplete_staged = tmp_path / "incomplete"
    incomplete_staged.mkdir()
    (incomplete_staged / "daily_bars.parquet").write_bytes(b"parquet-bars")
    inc_manifest = {
        **manifest,
        "release_id": "2025-07-08-inc",
        "release_path": "releases/2025-07-08-inc",
    }
    inc_text = json.dumps(inc_manifest)
    (incomplete_staged / "manifest.json").write_text(inc_text, encoding="utf-8")
    inc_pointer = tmp_path / "inc_latest.json"
    inc_pointer.write_text(inc_text, encoding="utf-8")
    with pytest.raises(local_delivery.SyncError, match="Missing staged release file"):
        pub.publish(incomplete_staged, inc_pointer, "releases/2025-07-08-inc")

    # Refuses mutating existing immutable commit
    bad_pointer = tmp_path / "bad_latest.json"
    bad_manifest = {**manifest, "bar_rows": 999}
    bad_pointer.write_text(json.dumps(bad_manifest), encoding="utf-8")
    staged_dup = tmp_path / "staged2"
    staged_dup.mkdir()
    (staged_dup / "daily_bars.parquet").write_bytes(b"parquet-bars")
    (staged_dup / "corporate_actions.parquet").write_bytes(b"parquet-actions")
    (staged_dup / "manifest.json").write_text(json.dumps(bad_manifest), encoding="utf-8")
    # Remove release dir to test commit immutability guard directly
    (out_dir / "releases" / "2025-07-08-abc" / "daily_bars.parquet").unlink()
    (out_dir / "releases" / "2025-07-08-abc" / "corporate_actions.parquet").unlink()
    (out_dir / "releases" / "2025-07-08-abc" / "manifest.json").unlink()
    (out_dir / "releases" / "2025-07-08-abc").rmdir()
    with pytest.raises(local_delivery.SyncError, match="Immutable commit"):
        pub.publish(staged_dup, bad_pointer, "releases/2025-07-08-abc")

    # MassiveFeishu formatting check
    captured: list[dict[str, Any]] = []

    class _FakeConn:
        def __init__(self, *_a: object, **_kw: object) -> None:
            pass

        def request(self, _m: str, _p: str, *, body: bytes, headers: dict[str, str]) -> None:
            captured.append(json.loads(body.decode("utf-8")))

        def getresponse(self) -> Any:
            return type("Resp", (), {"status": 200, "read": lambda _s, _n=0: b'{"code":0}'})()

        def close(self) -> None:
            pass

    monkeypatch.setattr(local_delivery.http.client, "HTTPSConnection", _FakeConn)
    feishu = local_delivery.MassiveFeishu("https://open.feishu.cn/open-apis/bot/v2/hook/TEST", "")
    feishu.send(manifest, str(out_dir))
    assert "[Massive试验]" in captured[0]["card"]["header"]["title"]["content"]
    assert "1.00 bp" in captured[0]["card"]["body"]["elements"][0]["content"]


def test_run_massive_end_to_end_and_idempotency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sync, "START", date(2025, 7, 7))
    sessions = sync.expected_sessions(date(2025, 7, 7), date(2025, 7, 9))
    assert sessions == (date(2025, 7, 7), date(2025, 7, 8), date(2025, 7, 9))

    # Build baseline covering 2025-07-07..2025-07-08 for R10A0_SYMBOLS
    baseline_dir = tmp_path / "baseline"
    baseline_dir.mkdir()
    base_rows = [
        {
            "symbol": sym,
            "date": d,
            "open": 100.0,
            "high": 102.0,
            "low": 99.0,
            "close": 101.0,
            "adj_close": 101.0,
            "volume": 5000,
        }
        for sym in R10A0_SYMBOLS
        for d in (date(2025, 7, 7), date(2025, 7, 8))
    ]
    base_df = pd.DataFrame(base_rows)
    act_df = pd.DataFrame(columns=["symbol", "date", "action", "value"])
    import pyarrow as pa

    pq.write_table(
        pa.Table.from_pandas(base_df, schema=sync.BAR_SCHEMA, preserve_index=False),
        baseline_dir / "daily_bars.parquet",
    )
    pq.write_table(
        pa.Table.from_pandas(act_df, schema=sync.ACTION_SCHEMA, preserve_index=False),
        baseline_dir / "corporate_actions.parquet",
    )

    # Override dataset spec to start at 2025-07-07 for fast offline test
    base_spec = sync.get_yfinance_snapshot_dataset("r10a0")
    from types import MappingProxyType

    from ohmydata.providers.yfinance import YFinanceSnapshotDatasetSpec

    test_spec = YFinanceSnapshotDatasetSpec(
        dataset="r10a0",
        schema_version=1,
        symbols=R10A0_SYMBOLS,
        start_date=date(2025, 7, 7),
        symbol_start_dates=MappingProxyType(dict.fromkeys(R10A0_SYMBOLS, date(2025, 7, 7))),
        coverage_policy=base_spec.coverage_policy,
        adjustment_mode=base_spec.adjustment_mode,
        interval=base_spec.interval,
        repair=base_spec.repair,
        include_actions=base_spec.include_actions,
        require_positive_volume=True,
        default_r2_prefix=base_spec.default_r2_prefix,
    )
    monkeypatch.setattr(sync_massive, "get_yfinance_snapshot_dataset", lambda _name: test_spec)

    # Wire a REAL MassiveClient (tests RequestSpec MappingProxyType -> JSON serialization)
    fetch_calls = 0

    def fake_opener(req: urllib.request.Request, timeout: float = 30.0) -> _FakeResp:
        nonlocal fetch_calls
        if "/v2/aggs/ticker/" in req.full_url:
            fetch_calls += 1
            return _FakeResp(
                {
                    "status": "OK",
                    "results": [
                        {
                            "t": _epoch_ms("2025-07-07T04:00:00+00:00"),
                            "o": 100.0,
                            "h": 102.0,
                            "l": 99.0,
                            "c": 101.0,
                            "v": 5000.2,
                        },
                        {
                            "t": _epoch_ms("2025-07-08T04:00:00+00:00"),
                            "o": 100.0,
                            "h": 102.0,
                            "l": 99.0,
                            "c": 101.0,
                            "v": 5000.2,
                        },
                        {
                            "t": _epoch_ms("2025-07-09T04:00:00+00:00"),
                            "o": 100.0,
                            "h": 102.0,
                            "l": 99.0,
                            "c": 101.0,
                            "v": 5000.2,
                        },
                    ],
                }
            )
        return _FakeResp({"status": "OK", "results": []})

    real_client = MassiveClient(
        api_key="FAKE_KEY_FOR_TEST",
        opener=fake_opener,
        rate_limit=None,
        clock=lambda: datetime(2025, 7, 9, 23, 0, tzinfo=UTC),
    )

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    out_dir = tmp_path / "output"
    pub = local_delivery.LocalPublisher(out_dir, dataset="r10a0", schema_version=1)

    sent: list[dict[str, Any]] = []

    class _FakeNotifier:
        def send(self, release: dict[str, Any], _remote: str) -> None:
            sent.append(release)

    now = datetime(2025, 7, 9, 23, 0, tzinfo=UTC)  # 19:00 EDT -> 2025-07-09 ready
    sync_massive.run_massive(
        state_dir,
        baseline_dir,
        pub,
        _FakeNotifier(),  # type: ignore[arg-type]
        now,
        real_client,
        dataset="r10a0",
        overlap_days=5,
    )
    assert fetch_calls == len(R10A0_SYMBOLS)
    assert len(sent) == 1
    latest = pub.latest()
    assert latest is not None
    assert latest["through_session"] == "2025-07-09"
    assert (state_dir / "rolling" / "daily_bars.parquet").is_file()

    # Re-run on same ready session skips Massive fetch and skips duplicate Feishu card
    sync_massive.run_massive(
        state_dir,
        baseline_dir,
        pub,
        _FakeNotifier(),  # type: ignore[arg-type]
        now,
        real_client,
        dataset="r10a0",
        overlap_days=5,
    )
    assert fetch_calls == len(R10A0_SYMBOLS)
    assert len(sent) == 1


def test_env_helpers_and_rate_limit_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("MASSIVE_RPM", "5")
    assert sync_massive.configured_rate_limit() == FREE_TIER_RATE_LIMIT

    monkeypatch.setenv("MASSIVE_RPM", "none")
    assert sync_massive.configured_rate_limit() is None

    monkeypatch.setenv("MASSIVE_RPM", "0")
    assert sync_massive.configured_rate_limit() is None

    monkeypatch.setenv("MASSIVE_RPM", "-1")
    with pytest.raises(local_delivery.SyncError):
        sync_massive.configured_rate_limit()

    monkeypatch.setenv("PUBLISH_MODE", "local")
    monkeypatch.setenv("OUTPUT_DIR", str(tmp_path / "out"))
    monkeypatch.setenv("FEISHU_NOTIFY_ENABLED", "0")
    pub, notifier = sync_massive.configured_publisher("us_dual")
    assert isinstance(pub, local_delivery.LocalPublisher)
    assert notifier is None

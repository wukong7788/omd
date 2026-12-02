from __future__ import annotations

import base64
import hmac
import json
import subprocess
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pandas as pd
import pyarrow.parquet as pq
import pytest
import yfinance
from yfinance._http import HTTPError
from yfinance.scrapers.analysis import Analysis

from ohmydata.providers.yfinance import YFinanceClient

# The deployment runner is outside the installed SDK.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
try:
    from deploy.r10a0 import delivery, estimates, sync
finally:
    sys.path.pop(0)

NOW = datetime(2025, 7, 8, 23, tzinfo=UTC)
DAY = NOW.date()


@pytest.mark.parametrize(
    ("now", "session"),
    [
        (datetime(2025, 7, 3, 21, 59, tzinfo=UTC), date(2025, 7, 2)),
        (datetime(2025, 7, 3, 22, tzinfo=UTC), date(2025, 7, 3)),
        (datetime(2025, 7, 4, 23, tzinfo=UTC), date(2025, 7, 3)),
        (datetime(2025, 11, 28, 22, 59, tzinfo=UTC), date(2025, 11, 26)),
        (datetime(2025, 11, 28, 23, tzinfo=UTC), date(2025, 11, 28)),
    ],
)
def test_ready_session_uses_et_cutoff_including_early_closes(now, session):
    assert sync.latest_ready_session(now) == session


def synthetic_client(*, with_action=False, missing=False, missing_volume=False):
    def download(symbols, **kwargs):
        assert kwargs["auto_adjust"] is False
        assert kwargs["repair"] is False
        assert kwargs["keepna"] is True
        assert kwargs["actions"] is True
        assert kwargs["start"] == "2025-07-07"
        assert kwargs["end"] == "2025-07-09"
        frames = {}
        for symbol in symbols:
            frame = pd.DataFrame(
                {
                    "Open": 10.0,
                    "High": 12.0,
                    "Low": 9.0,
                    "Close": 11.0,
                    "Adj Close": 10.5,
                    "Volume": 200,
                    "Dividends": 0.0,
                    "Stock Splits": 0.0,
                },
                index=pd.DatetimeIndex(["2025-07-07", "2025-07-08"], name="Date"),
            )
            if symbol == "SPY" and with_action:
                frame.loc["2025-07-07", "Dividends"] = 0.50
            if symbol == "SPY" and missing:
                frame = frame.iloc[:1]
            if symbol == "SPY" and missing_volume:
                frame = frame.drop(columns="Volume")
            frames[symbol] = frame
        return pd.concat(frames, axis=1)

    return YFinanceClient(download_fn=download, clock=lambda: NOW)


@pytest.mark.parametrize("with_action", [True, False])
def test_snapshot_parquet_and_manifest(tmp_path, monkeypatch, with_action):
    monkeypatch.setattr(sync, "START", date(2025, 7, 7))
    payload = sync.write_snapshot(tmp_path, DAY, synthetic_client(with_action=with_action))

    assert payload["through_session"] == str(DAY)
    assert payload["symbols"] == list(sync.SYMBOLS)
    assert payload["retrieved_at"] == NOW.isoformat()
    assert payload["bar_rows"] == 26
    for name, schema in (
        ("daily_bars.parquet", sync.BAR_SCHEMA),
        ("corporate_actions.parquet", sync.ACTION_SCHEMA),
    ):
        path = tmp_path / name
        table = pq.read_table(path)
        assert table.schema.equals(schema)
        assert payload["files"][name] == {
            "sha256": delivery.digest(path),
            "bytes": path.stat().st_size,
            "rows": len(table),
        }

    action_rows = pq.read_table(tmp_path / "corporate_actions.parquet").to_pylist()
    assert action_rows == (
        [{"symbol": "SPY", "date": date(2025, 7, 7), "action": "dividend", "value": 0.50}]
        if with_action
        else []
    )


@pytest.mark.parametrize(
    ("fault", "expected"),
    [("missing", "SPY: 1 missing, first 2025-07-08"), ("missing_volume", "volume at SPY")],
)
def test_incomplete_or_imputed_bars_block_release(tmp_path, monkeypatch, fault, expected):
    monkeypatch.setattr(sync, "START", date(2025, 7, 7))
    with pytest.raises(sync.SyncError, match=expected):
        sync.write_snapshot(tmp_path, DAY, synthetic_client(**{fault: True}))
    assert list(tmp_path.iterdir()) == []


def test_publish_then_retry_failed_notification_without_uploading(tmp_path, monkeypatch):
    monkeypatch.setattr(sync, "START", date(2025, 7, 7))
    client = Mock(return_value=synthetic_client())
    monkeypatch.setattr(sync, "YFinanceClient", client)
    storage = Mock(spec=delivery.R2, remote="r2:example-bucket/r10a0")
    storage.latest.return_value = None
    notifier = Mock()

    def publish(staged, pointer, release_path):
        assert (staged / "manifest.json").read_bytes() == pointer.read_bytes()
        release = json.loads(pointer.read_bytes())
        assert release["release_path"] == release_path
        storage.latest.return_value = release

    storage.publish.side_effect = publish
    notifier.send.side_effect = [sync.SyncError("simulated Feishu error"), None]
    with pytest.raises(sync.SyncError, match="simulated Feishu error"):
        sync.run(tmp_path, storage, notifier, NOW)
    assert not (tmp_path / "notified-release").exists()

    sync.run(tmp_path, storage, notifier, NOW)
    sync.run(tmp_path, storage, notifier, NOW)
    assert client.call_count == storage.publish.call_count == 1
    assert notifier.send.call_count == 2
    assert (tmp_path / "notified-release").read_text().strip() == (
        notifier.send.call_args.args[0]["release_id"]
    )


def test_r2_verification_error_preserves_pointer_and_blocks_feishu(tmp_path, monkeypatch):
    monkeypatch.setattr(sync, "START", date(2025, 7, 7))
    monkeypatch.setattr(sync, "YFinanceClient", lambda **_: synthetic_client())
    storage = delivery.R2("r2:example-bucket/r10a0")
    notifier = Mock()
    rclone = Mock(side_effect=[b"", b"", delivery.SyncError("R2 check failed")])
    monkeypatch.setattr(storage, "_run", rclone)
    with pytest.raises(sync.SyncError, match="R2 check failed"):
        sync.run(tmp_path, storage, notifier, NOW)

    assert [call.args[0] for call in rclone.call_args_list] == ["lsf", "copy", "check"]
    notifier.send.assert_not_called()
    assert list(tmp_path.iterdir()) == []


def test_malformed_latest_blocks_publication(monkeypatch):
    storage = delivery.R2("r2:example-bucket/r10a0")
    monkeypatch.setattr(storage, "_run", Mock(side_effect=[b"latest.json\n", b"{}"]))
    with pytest.raises(delivery.SyncError, match="latest.json is invalid"):
        storage.latest()


def test_producer_can_publish_without_sending_feishu(tmp_path, monkeypatch):
    monkeypatch.setattr(sync, "START", date(2025, 7, 7))
    monkeypatch.setattr(sync, "YFinanceClient", lambda **_: synthetic_client())
    storage = Mock(spec=delivery.R2)
    storage.latest.return_value = None
    sync.run(tmp_path, storage, None, NOW)
    storage.publish.assert_called_once()
    assert not (tmp_path / "notified-release").exists()


def test_disabled_feishu_does_not_require_webhook(monkeypatch):
    monkeypatch.setenv("R2_BUCKET", "example-bucket")
    monkeypatch.setenv(
        "RCLONE_CONFIG_R2_ENDPOINT", "https://" + "0" * 32 + ".r2.cloudflarestorage.com"
    )
    monkeypatch.setenv("RCLONE_CONFIG_R2_ACCESS_KEY_ID", "FAKE_KEY")
    monkeypatch.setenv("RCLONE_CONFIG_R2_SECRET_ACCESS_KEY", "FAKE_SECRET")
    monkeypatch.setenv("FEISHU_NOTIFY_ENABLED", "0")
    monkeypatch.delenv("FEISHU_WEBHOOK", raising=False)
    storage, notifier = sync.configured_services()
    assert storage.remote.startswith("r2:example-bucket/")
    assert notifier is None


@pytest.mark.parametrize("code", [0, 19021])
@pytest.mark.parametrize("include_estimates", [False, True])
def test_feishu_validates_result_and_uses_signed_card(monkeypatch, code, include_estimates):
    response = Mock(status=200)
    response.read.return_value = json.dumps({"code": code}).encode()
    conn = Mock()
    conn.getresponse.return_value = response
    monkeypatch.setattr(delivery.http.client, "HTTPSConnection", Mock(return_value=conn))
    monkeypatch.setattr(delivery.time, "time", lambda: 1000)
    bot = delivery.Feishu(
        "https://open.feishu.cn/open-apis/bot/v2/hook/FAKE-WEBHOOK-ID", "FAKE_SIGNING_KEY"
    )
    release = {
        "through_session": DAY.isoformat(),
        "release_id": "test-release",
        "release_path": "releases/test-release",
        "bar_rows": 26,
        "symbols": ["SPY", "QQQ"],
        "files": {"corporate_actions.parquet": {"rows": 3}},
    }
    if include_estimates:
        release["analyst_estimates"] = {"symbols": ["AAPL", "MSFT"], "with_estimates": 1}
    if code:
        with pytest.raises(delivery.SyncError, match="code 19021"):
            bot.send(release, "r2:example-bucket/r10a0")
    else:
        bot.send(release, "r2:example-bucket/r10a0")
    payload = json.loads(conn.request.call_args.kwargs["body"])
    assert payload["timestamp"] == "1000"
    assert (
        payload["sign"]
        == base64.b64encode(hmac.digest(b"1000\nFAKE_SIGNING_KEY", b"", "sha256")).decode()
    )
    assert payload["msg_type"] == "interactive"
    card = payload["card"]
    assert card["schema"] == "2.0"
    assert "OMD R10A0" in card["header"]["title"]["content"]
    summary, divider, details = card["body"]["elements"]
    assert "2 只 ETF" in summary["content"]
    assert "26 条" in summary["content"]
    assert "3 条" in summary["content"]
    assert ("1/2 只股票有数据" in summary["content"]) is include_estimates
    assert divider["tag"] == "hr"
    assert release["release_id"] in details["content"]
    assert "r2:example-bucket/r10a0/releases/test-release" in details["content"]


def test_analyst_snapshot_preserves_method_currency_coverage_and_failures(tmp_path):
    trend = {
        "defaultMethodology": "nongaap",
        "trend": [
            {
                "period": "0q",
                "earningsEstimate": {"avg": {"raw": 2.0}, "earningsCurrency": "USD"},
                "revenueEstimate": {"avg": {"raw": 100.0}, "revenueCurrency": "USD"},
            },
            {
                "period": "+1q",
                "earningsEstimate": {"avg": {"raw": -1.0}, "earningsCurrency": "CAD"},
                "revenueEstimate": {},
            },
            {
                "period": "+1y",
                "earningsEstimate": {},
                "revenueEstimate": {"avg": {"raw": 123.0}, "revenueCurrency": "CAD"},
            },
        ],
    }
    quote_summary = {"quoteSummary": {"result": [{"earningsTrend": trend}]}}
    analysis = Analysis(SimpleNamespace(get_raw_json=Mock(return_value=quote_summary)), "AAPL")
    earnings = pd.DataFrame(
        {"avg": [2.0, -1.0], "currency": ["USD", "USD"], "methodology": ["normalized", "gaap"]},
        index=["0q", "+1q"],
    )
    revenue = pd.DataFrame({"avg": [123.0], "currency": ["CAD"]}, index=["+1y"])
    tickers = {
        "AAPL": SimpleNamespace(
            info={"quoteType": "EQUITY", "financialCurrency": "USD"},
            fast_info=None,
            get_earnings_estimate=analysis.get_earnings_estimate,
            get_revenue_estimate=lambda: analysis.revenue_estimate,
        ),
        "MSFT": SimpleNamespace(
            info={"quoteType": "EQUITY"},
            fast_info=None,
            get_earnings_estimate=lambda: pd.DataFrame({"low": [2.0]}, index=["0q"]),
            get_revenue_estimate=pd.DataFrame,
        ),
        "SPY": SimpleNamespace(
            info={"quoteType": "ETF"},
            fast_info=None,
            get_earnings_estimate=lambda: earnings,
            get_revenue_estimate=lambda: revenue,
        ),
    }
    path = tmp_path / estimates.ESTIMATES_FILE
    payload = estimates.write_estimates(path, tuple(tickers), ticker_factory=tickers.__getitem__)
    table = pq.read_table(path)
    assert table.schema.equals(estimates.ESTIMATES_SCHEMA)
    aapl, msft, spy = table.to_pylist()

    assert payload["with_estimates"] == 1
    assert aapl["observed_at"].isoformat() == payload["observed_at"]
    assert aapl["observed_at"].utcoffset().total_seconds() == 0
    assert aapl["eps_est_current_q"] == 2.0
    assert aapl["eps_est_next_q"] == -1.0
    assert aapl["eps_est_next_q_methodology"] == "normalized"
    assert aapl["eps_est_current_q_currency"] is None
    assert aapl["eps_est_next_q_currency"] is None
    assert aapl["eps_est_current_y"] is None
    assert aapl["revenue_est_next_y"] == 123.0
    assert aapl["revenue_est_next_y_currency"] is None
    assert aapl["provider_financial_currency"] == "USD"
    assert msft["earnings_source_status"] == "PERMANENT_FAILURE"
    assert msft["revenue_source_status"] == "EMPTY"
    assert msft["eps_est_current_q"] is None
    assert spy["coverage"] == "NOT_APPLICABLE"
    assert spy["revenue_est_next_y"] is None


@pytest.mark.parametrize("fault", ["omitted", "null", "zero"])
def test_publish_checks_raw_action_fields_per_ticker(tmp_path, monkeypatch, fault):
    monkeypatch.setattr(sync, "START", date(2025, 7, 7))

    def download(symbols, *, group_by, multi_level_index, **kwargs):
        assert group_by == "ticker"
        assert multi_level_index is True
        assert kwargs["actions"] is True
        frame = pd.DataFrame(
            {
                "Open": 10.0,
                "High": 12.0,
                "Low": 9.0,
                "Close": 11.0,
                "Adj Close": 10.5,
                "Volume": 200,
                "Dividends": 0.0,
                "Stock Splits": 0.0,
            },
            index=pd.DatetimeIndex(["2025-07-07", "2025-07-08"], name="Date"),
        )
        frames = {symbol: frame for symbol in symbols}
        if fault == "omitted":
            frames["SPY"] = frame.drop(columns="Stock Splits")
        elif fault == "null":
            frames["SPY"] = frame.assign(Dividends=float("nan"))
        return pd.concat(frames, axis=1)

    monkeypatch.setattr(yfinance, "download", download)
    storage = Mock(spec=delivery.R2)
    storage.latest.return_value = None
    if fault == "zero":

        def check_release(staged, pointer, release_path):
            table = pq.read_table(staged / "corporate_actions.parquet")
            assert table.schema.equals(sync.ACTION_SCHEMA)
            assert len(table) == 0

        storage.publish.side_effect = check_release
        sync.run(tmp_path, storage, None, NOW)
        storage.publish.assert_called_once()
    else:
        message = "omitted Stock Splits" if fault == "omitted" else "invalid Dividends"
        with pytest.raises(sync.SyncError, match=f"{message} for SPY"):
            sync.run(tmp_path, storage, None, NOW)
        storage.publish.assert_not_called()


def test_yahoo_503_reaches_estimate_retries_and_is_written_as_failure(tmp_path, monkeypatch):
    failure = HTTPError("synthetic failure", response=SimpleNamespace(status_code=503))
    request = Mock(side_effect=failure)
    analysis = Analysis(SimpleNamespace(get_raw_json=request), "AAPL")
    ticker = SimpleNamespace(
        info={"quoteType": "EQUITY"},
        fast_info=None,
        get_earnings_estimate=analysis.get_earnings_estimate,
        get_revenue_estimate=lambda: analysis.revenue_estimate,
    )
    sleep = Mock()
    monkeypatch.setattr(
        estimates, "YFinanceClient", lambda **kw: YFinanceClient(**kw, sleep_fn=sleep)
    )
    monkeypatch.setattr(yfinance.config.debug, "hide_exceptions", True)
    path = tmp_path / estimates.ESTIMATES_FILE
    estimates.write_estimates(path, ("AAPL",), ticker_factory=lambda _: ticker)

    row = pq.read_table(path).to_pylist()[0]
    assert row["earnings_source_status"] == "TRANSIENT_FAILURE"
    assert row["revenue_source_status"] == "TRANSIENT_FAILURE"
    assert request.call_count == 6
    assert sleep.call_count == 4
    assert yfinance.config.debug.hide_exceptions is True


def test_pit_commit_is_immutable_and_follows_object_verification(tmp_path, monkeypatch):
    storage = delivery.R2("r2:example-bucket/r10a0")
    rclone = Mock(return_value=b"")
    monkeypatch.setattr(storage, "_run", rclone)
    release_id = "2025-07-08-" + "a" * 32
    storage.publish(tmp_path, tmp_path / "latest.json", f"releases/{release_id}")
    upload, verify, commit, latest = (call.args for call in rclone.call_args_list)
    assert upload[0] == "copy" and "--immutable" in upload
    assert verify[0] == "check" and "--download" in verify
    assert commit[2:] == (f"{storage.remote}/commits/{release_id}.json", "--immutable")
    assert latest[2:] == (f"{storage.remote}/latest.json", "--ignore-times")


@pytest.mark.parametrize("raw", ["SPY", "AAPL,AAPL", "AAPL,,MSFT"])
def test_invalid_analyst_universe_fails_before_use(raw):
    with pytest.raises(sync.SyncError, match="R10A0_ANALYST_SYMBOLS"):
        sync.configured_analyst_symbols(raw)


def test_configured_analyst_stock_list():
    assert sync.configured_analyst_symbols(" aapl, msft ") == ("AAPL", "MSFT")
    assert sync.configured_analyst_symbols("") == ()


def test_validate_bars_rejects_nan_or_infinite_volume():
    sessions = (date(2025, 7, 7), date(2025, 7, 8))
    for bad_volume in (np.nan, np.inf):
        rows = [
            {"symbol": symbol, "date": session, "adj_close": 10.5, "volume": 200.0}
            for symbol in sync.SYMBOLS
            for session in sessions
        ]
        rows[0]["volume"] = bad_volume
        with pytest.raises(sync.SyncError, match="Unexpected session, adjusted close or volume"):
            sync.validate_bars(pd.DataFrame(rows), sessions)


RUN_OPENWRT_SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "r10a0" / "run-openwrt.sh"
FAKE_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/test-fake-hook-123"


def _write_stub(directory: Path, name: str, body: str) -> Path:
    path = directory / name
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(0o755)
    return path


def _setup_openwrt_harness(
    tmp_path: Path,
    *,
    env_text: str,
    create_state: bool = True,
    docker_exit: int = 0,
    docker_output: str = "",
) -> tuple[Path, Path, Path, dict[str, str]]:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    (job_dir / ".env").write_text(env_text, encoding="utf-8")
    if create_state:
        (job_dir / "state").mkdir()

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    capture_dir = tmp_path / "capture"
    capture_dir.mkdir()

    _write_stub(
        bin_dir,
        "docker",
        f"""
import json, pathlib, sys
pathlib.Path({str(capture_dir / "docker_args.json")!r}).write_text(json.dumps(sys.argv[1:]))
output = {docker_output!r}
if output:
    sys.stdout.write(output)
    if not output.endswith("\\n"):
        sys.stdout.write("\\n")
sys.exit({docker_exit})
""",
    )
    _write_stub(
        bin_dir,
        "ucode",
        """
import json, os, sys
payload = {
    "stage": os.environ["NOTIFY_STAGE"],
    "detail": os.environ["NOTIFY_DETAIL"],
    "exit": os.environ["NOTIFY_EXIT"],
    "at": os.environ["NOTIFY_AT"],
    "epoch": os.environ["NOTIFY_EPOCH"],
    "secret": os.environ.get("NOTIFY_SIGNING_SECRET", ""),
}
sys.stdout.write(json.dumps(payload, ensure_ascii=False))
""",
    )
    _write_stub(
        bin_dir,
        "curl",
        f"""
import pathlib, shutil, sys
args = sys.argv[1:]
capture = pathlib.Path({str(capture_dir)!r})
(capture / "curl_called").write_text("1")
(capture / "curl_stdin.txt").write_text(sys.stdin.read())
for idx, arg in enumerate(args):
    if arg == "--data-binary" and idx + 1 < len(args):
        src = args[idx + 1].lstrip("@")
        shutil.copyfile(src, capture / "curl_payload.json")
    elif arg == "--output" and idx + 1 < len(args):
        pathlib.Path(args[idx + 1]).write_text('{{"code": 0}}')
""",
    )
    _write_stub(
        bin_dir,
        "jsonfilter",
        """
import json, sys
args = sys.argv[1:]
data = json.loads(open(args[args.index("-i") + 1], encoding="utf-8").read())
expr = args[args.index("-e") + 1]
key = expr.removeprefix("@.")
if key in data:
    print(data[key])
""",
    )

    env = {"PATH": f"{bin_dir}:/usr/bin:/bin"}
    return job_dir, capture_dir, bin_dir, env


def test_run_openwrt_rejects_relative_dir_and_missing_env(tmp_path):
    rel = subprocess.run(
        ["sh", str(RUN_OPENWRT_SCRIPT), "relative/dir"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert rel.returncode == 2
    assert "absolute job directory" in rel.stderr

    missing_env_dir = tmp_path / "missing-env"
    missing_env_dir.mkdir()
    no_env = subprocess.run(
        ["sh", str(RUN_OPENWRT_SCRIPT), str(missing_env_dir)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert no_env.returncode == 2
    assert "Missing .env" in no_env.stderr


def test_run_openwrt_success_omits_fixed_container_name_and_cleans_workdir(tmp_path):
    job_dir, capture, _, env = _setup_openwrt_harness(
        tmp_path,
        env_text=f"FEISHU_NOTIFY_ENABLED=1\nFEISHU_WEBHOOK={FAKE_WEBHOOK}\n",
        docker_exit=0,
        docker_output="R2 data is ready for 2025-07-08",
    )
    res = subprocess.run(
        ["sh", str(RUN_OPENWRT_SCRIPT), str(job_dir)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0
    assert "R2 data is ready" in res.stdout
    docker_args = json.loads((capture / "docker_args.json").read_text())
    assert "--name" not in docker_args
    assert not (capture / "curl_called").exists()
    assert not list(job_dir.glob(".run.*"))


def test_run_openwrt_missing_state_dir_sends_config_failure_and_cleans_up(tmp_path):
    job_dir, capture, _, env = _setup_openwrt_harness(
        tmp_path,
        env_text=f"FEISHU_NOTIFY_ENABLED=1\nFEISHU_WEBHOOK={FAKE_WEBHOOK}\n",
        create_state=False,
    )
    res = subprocess.run(
        ["sh", str(RUN_OPENWRT_SCRIPT), str(job_dir)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 2
    assert "OpenWrt state directory is missing" in res.stdout
    payload = json.loads((capture / "curl_payload.json").read_text())
    assert payload["stage"] == "OpenWrt 本地配置"
    assert payload["exit"] == "2"
    assert not list(job_dir.glob(".run.*"))


@pytest.mark.parametrize("flag_value", ["0", "0   "])
def test_run_openwrt_disabled_feishu_suppresses_failure_notification(tmp_path, flag_value):
    job_dir, capture, _, env = _setup_openwrt_harness(
        tmp_path,
        env_text=f"FEISHU_NOTIFY_ENABLED={flag_value}\nFEISHU_WEBHOOK={FAKE_WEBHOOK}\n",
        docker_exit=7,
        docker_output="R2 copy failed",
    )
    res = subprocess.run(
        ["sh", str(RUN_OPENWRT_SCRIPT), str(job_dir)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 7
    assert not (capture / "curl_called").exists()
    assert not list(job_dir.glob(".run.*"))


def test_run_openwrt_invalid_webhook_preserves_exit_code(tmp_path):
    job_dir, capture, _, env = _setup_openwrt_harness(
        tmp_path,
        env_text="FEISHU_NOTIFY_ENABLED=1\nFEISHU_WEBHOOK=https://example.com/not-feishu\n",
        docker_exit=9,
        docker_output="R2 copy failed",
    )
    res = subprocess.run(
        ["sh", str(RUN_OPENWRT_SCRIPT), str(job_dir)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 9
    assert "invalid Feishu webhook configuration" in res.stderr
    assert not (capture / "curl_called").exists()


@pytest.mark.parametrize(
    ("docker_exit", "docker_output", "expected_stage"),
    [
        (1, "Price column 'close' contains NaN/null values", "Yahoo 日线校验"),
        (1, "OMD rejected R10A0 bars: missing SPY", "Yahoo 日线采集或校验"),
        (
            1,
            "R10A0 sync failed: R2 latest session is ahead of the local ready session; check the clock",
            "OpenWrt 系统时钟校验",
        ),
        (1, "R2 copy failed", "Cloudflare R2 读写或发布校验"),
        (1, "Feishu rejected delivery", "OpenWrt 飞书成功通知"),
        (125, "", "OpenWrt Docker 启动"),
    ],
)
def test_run_openwrt_classifies_failure_stage(tmp_path, docker_exit, docker_output, expected_stage):
    job_dir, capture, _, env = _setup_openwrt_harness(
        tmp_path,
        env_text=f"FEISHU_NOTIFY_ENABLED=1\nFEISHU_WEBHOOK={FAKE_WEBHOOK}\n",
        docker_exit=docker_exit,
        docker_output=docker_output,
    )
    res = subprocess.run(
        ["sh", str(RUN_OPENWRT_SCRIPT), str(job_dir)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == docker_exit
    payload = json.loads((capture / "curl_payload.json").read_text())
    assert payload["stage"] == expected_stage
    assert payload["exit"] == str(docker_exit)
    assert not list(job_dir.glob(".run.*"))

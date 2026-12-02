"""Publish checked R10A0 yfinance snapshots from a single OpenWrt producer."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import sys
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import yfinance

from ohmydata import __version__
from ohmydata.calendars import get_xnys_sessions
from ohmydata.providers.yfinance import (
    CoverageError,
    SchemaMismatchError,
    YFinanceAdjustmentMode,
    YFinanceBatchPolicy,
    YFinanceClient,
    YFinanceDailyBarsRequest,
    YFinanceEmptyBatchError,
    YFinanceRepairPolicy,
    validate_yfinance_daily_bar_coverage,
    validate_yfinance_symbol,
)

from .delivery import R2, SCHEMA_VERSION, Feishu, SyncError, digest
from .estimates import ESTIMATES_FILE, write_estimates

# FunMoney Backtest config/universe/us_r10.yaml and config/data/us.yaml.
SYMBOLS = (
    "SPY",
    "QQQ",
    "IWM",
    "XLK",
    "XLF",
    "XLE",
    "XLV",
    "SMH",
    "USMV",
    "TLT",
    "GLD",
    "SHY",
    "IEF",
)
START = date(2018, 1, 3)
READY_ET = time(18)
EASTERN = ZoneInfo("America/New_York")
BAR_SCHEMA = pa.schema(
    [
        ("symbol", pa.string()),
        ("date", pa.date32()),
        *((name, pa.float64()) for name in ("open", "high", "low", "close", "adj_close")),
        ("volume", pa.int64()),
    ]
)
ACTION_SCHEMA = pa.schema(
    [
        ("symbol", pa.string()),
        ("date", pa.date32()),
        ("action", pa.string()),
        ("value", pa.float64()),
    ]
)
REQUIRED_ACTION_FIELDS = ("Dividends", "Stock Splits")


class ActionFieldError(Exception):
    """A deterministic schema failure outside OMD's per-symbol recovery policy."""


def download_with_actions(symbols: str | list[str], **kwargs: Any) -> pd.DataFrame | None:
    """Check action fields before OMD removes zero-valued rows and source columns."""
    raw = yfinance.download(symbols, group_by="ticker", multi_level_index=True, **kwargs)
    if raw is None or raw.empty:
        return raw
    if not isinstance(raw.columns, pd.MultiIndex) or not raw.columns.is_unique:
        raise ActionFieldError("R10A0 Yahoo download requires unique ticker and field columns")

    for symbol in (symbols,) if isinstance(symbols, str) else symbols:
        if symbol not in raw.columns.get_level_values(0):
            continue  # OMD handles missing symbols through its coverage and recovery policies.
        frame = raw[symbol]
        if "Close" not in frame or not frame["Close"].notna().any():
            continue
        for field in REQUIRED_ACTION_FIELDS:
            if field not in frame:
                raise ActionFieldError(f"R10A0 Yahoo download omitted {field} for {symbol}")
        fields = list(REQUIRED_ACTION_FIELDS)
        if "Capital Gains" in frame:
            fields.append("Capital Gains")
        for field in fields:
            values = pd.to_numeric(frame.loc[frame["Close"].notna(), field], errors="coerce")
            if values.isna().any() or not np.isfinite(values).all():
                raise ActionFieldError(
                    f"R10A0 Yahoo download returned invalid {field} for {symbol}"
                )
    return raw


def latest_ready_session(now: datetime) -> date:
    eastern = now.astimezone(EASTERN)
    today = eastern.date()
    sessions = get_xnys_sessions(today - timedelta(days=14), today)
    ready = [
        session.session_date
        for session in sessions
        if eastern
        >= max(session.close_at, datetime.combine(session.session_date, READY_ET, EASTERN))
    ]
    if not ready:
        raise SyncError("No ready XNYS session in the preceding two weeks")
    return ready[-1]


def expected_sessions(start: date, end: date) -> tuple[date, ...]:
    sessions: list[date] = []
    while start <= end:
        through = min(end, start + timedelta(days=365 * 4))
        sessions.extend(session.session_date for session in get_xnys_sessions(start, through))
        start = through + timedelta(days=1)
    return tuple(sessions)


def validate_bars(bars: pd.DataFrame, sessions: tuple[date, ...]) -> None:
    if bars.duplicated(["symbol", "date"]).any():
        raise SyncError("Duplicate daily bars (symbol, date)")
    outside = ~bars["symbol"].isin(SYMBOLS) | ~bars["date"].isin(sessions)
    invalid = (
        bars["adj_close"].isna()
        | ~np.isfinite(bars["adj_close"])
        | (bars["adj_close"] <= 0)
        | bars["volume"].isna()
        | ~np.isfinite(bars["volume"])
        | (bars["volume"] <= 0)
    )
    if (outside | invalid).any():
        first = bars.loc[outside | invalid, ["symbol", "date"]].iloc[0]
        raise SyncError(
            f"Unexpected session, adjusted close or volume at {first.iloc[0]} {first.iloc[1]}"
        )

    coverage = validate_yfinance_daily_bar_coverage(bars, SYMBOLS, sessions, fail_fast=False)
    if not coverage.is_covered:
        issues = [
            f"{symbol}: {len(days)} {status}, first {days[0]}"
            for status, mapping in (
                ("missing", coverage.missing_sessions),
                ("invalid", coverage.invalid_sessions),
            )
            for symbol, days in mapping.items()
        ]
        raise SyncError("R10A0 session coverage failed: " + "; ".join(issues))


def write_snapshot(
    staged: Path, session: date, client: YFinanceClient, analyst_symbols: tuple[str, ...] = ()
) -> dict:
    sessions = expected_sessions(START, session)
    if not sessions or sessions[-1] != session:
        raise SyncError("Invalid XNYS snapshot date range")
    req = YFinanceDailyBarsRequest(
        symbols=SYMBOLS,
        start_date=START.isoformat(),
        end_date_exclusive=(session + timedelta(days=1)).isoformat(),
        adjustment_mode=YFinanceAdjustmentMode.RAW_WITH_ADJ_CLOSE,
        batch_policy=YFinanceBatchPolicy.STRICT,
        repair_policy=YFinanceRepairPolicy.PER_SYMBOL,
        include_actions=True,
    )
    try:
        result = client.fetch_daily_bars(req)
    except (ActionFieldError, CoverageError, SchemaMismatchError, YFinanceEmptyBatchError) as exc:
        raise SyncError(f"OMD rejected R10A0 bars: {exc}") from None
    validate_bars(result.data, sessions)
    actions = result.actions
    provenance = result.provenance
    if actions is None or provenance is None:
        raise SyncError("OMD response omitted actions or retrieval provenance")
    if (
        actions.duplicated(["symbol", "date", "action"]).any()
        or not actions["symbol"].isin(SYMBOLS).all()
        or not actions["date"].isin(sessions).all()
        or not actions["action"].isin(("dividend", "split", "capital_gain")).all()
        or (not actions.empty and not np.isfinite(actions["value"]).all())
    ):
        raise SyncError("Duplicate or out-of-scope corporate action")

    files = {}
    for filename, frame, schema in (
        ("daily_bars.parquet", result.data, BAR_SCHEMA),
        ("corporate_actions.parquet", actions, ACTION_SCHEMA),
    ):
        path = staged / filename
        table = pa.Table.from_pandas(frame, schema=schema, preserve_index=False)
        pq.write_table(table, path, compression="zstd")
        files[filename] = {"bytes": path.stat().st_size, "sha256": digest(path), "rows": len(frame)}

    release_id = f"{session.isoformat()}-{uuid4().hex}"
    release = {
        "schema_version": SCHEMA_VERSION,
        "dataset": "r10a0",
        "release_id": release_id,
        "release_path": f"releases/{release_id}",
        "provider": provenance.provider,
        "endpoint": provenance.endpoint,
        "request_identity": provenance.request_identity,
        "omd_version": __version__,
        "yfinance_version": result.yfinance_version,
        "effective_parameters": dict(provenance.effective_parameters),
        "retrieved_at": provenance.retrieved_at.isoformat(),
        "warnings": list(provenance.warnings),
        "start_date": START.isoformat(),
        "through_session": session.isoformat(),
        "symbols": list(SYMBOLS),
        "bar_rows": len(result.data),
        "files": files,
    }
    if analyst_symbols:
        path = staged / ESTIMATES_FILE
        release["analyst_estimates"] = write_estimates(path, analyst_symbols)
        files[ESTIMATES_FILE] = {
            "bytes": path.stat().st_size,
            "sha256": digest(path),
            "rows": len(analyst_symbols),
        }
    return release


def run(
    state: Path,
    storage: R2,
    notifier: Feishu | None,
    now: datetime,
    analyst_symbols: tuple[str, ...] = (),
) -> None:
    session = latest_ready_session(now)
    release = storage.latest()
    if release is None or date.fromisoformat(release["through_session"]) < session:
        with TemporaryDirectory(dir=state) as directory:
            workspace = Path(directory)
            staged = workspace / "release"
            staged.mkdir()
            client = YFinanceClient(yf_module=yfinance, download_fn=download_with_actions)
            release = write_snapshot(staged, session, client, analyst_symbols)
            manifest = json.dumps(release, indent=2, sort_keys=True) + "\n"
            (staged / "manifest.json").write_text(manifest, encoding="utf-8")
            pointer = workspace / "latest.json"
            pointer.write_text(manifest, encoding="utf-8")
            storage.publish(staged, pointer, release["release_path"])
            print(f"Published {release['release_id']} to R2", flush=True)
    elif date.fromisoformat(release["through_session"]) > session:
        raise SyncError("R2 latest session is ahead of the local ready session; check the clock")

    if notifier is None:
        print(f"R2 data is ready for {session}")
        return

    notified = state / "notified-release"
    if notified.exists() and notified.read_text(encoding="ascii").strip() == release["release_id"]:
        print(f"Already synchronized and notified for {session}")
        return
    notifier.send(release, storage.remote)
    pending = state / "notified-release.tmp"
    with pending.open("w", encoding="ascii") as handle:
        handle.write(release["release_id"] + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    pending.replace(notified)
    print(f"Feishu accepted success notification for {session}")


def configured_services() -> tuple[R2, Feishu | None]:
    bucket = os.environ.get("R2_BUCKET", "")
    prefix = os.environ.get("R2_PREFIX", "omd/yfinance/r10a0")
    endpoint = os.environ.get("RCLONE_CONFIG_R2_ENDPOINT", "")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", bucket):
        raise SyncError("R2_BUCKET must be the name of an existing private bucket")
    if not re.fullmatch(r"[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*", prefix):
        raise SyncError("R2_PREFIX must be a non-empty path without leading or trailing slashes")
    if not re.fullmatch(
        r"https://[a-f0-9]{32}(?:\.(?:eu|fedramp|us))?\.r2\.cloudflarestorage\.com", endpoint
    ):
        raise SyncError("RCLONE_CONFIG_R2_ENDPOINT must be an R2 HTTPS account endpoint")
    for field in ("ACCESS_KEY_ID", "SECRET_ACCESS_KEY"):
        if not os.environ.get(f"RCLONE_CONFIG_R2_{field}", "").strip():
            raise SyncError(f"RCLONE_CONFIG_R2_{field} is required")
    notify_enabled = os.environ.get("FEISHU_NOTIFY_ENABLED", "1")
    if notify_enabled not in ("0", "1"):
        raise SyncError("FEISHU_NOTIFY_ENABLED must be 0 or 1")
    storage = R2(f"r2:{bucket}/{prefix}")
    if notify_enabled == "0":
        return storage, None
    return storage, Feishu(
        os.environ.get("FEISHU_WEBHOOK", ""), os.environ.get("FEISHU_SECRET", "")
    )


def configured_analyst_symbols(raw: str) -> tuple[str, ...]:
    if not raw.strip():
        return ()
    try:
        symbols = tuple(validate_yfinance_symbol(item.upper()) for item in raw.split(","))
    except ValueError:
        raise SyncError("R10A0_ANALYST_SYMBOLS must be comma-separated Yahoo tickers") from None
    if len(symbols) != len(set(symbols)):
        raise SyncError("R10A0_ANALYST_SYMBOLS contains duplicate tickers")
    if set(SYMBOLS).intersection(symbols):
        raise SyncError("R10A0_ANALYST_SYMBOLS must use stocks, excluding the R10A0 ETFs")
    return symbols


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, default=Path("/state"))
    args = parser.parse_args()
    try:
        storage, notifier = configured_services()
        analyst_symbols = configured_analyst_symbols(os.environ.get("R10A0_ANALYST_SYMBOLS", ""))
        with (args.state_dir / "sync.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("Another R10A0 job holds the state lock")
                return 0
            run(args.state_dir, storage, notifier, datetime.now(UTC), analyst_symbols)
    except SyncError as exc:
        print(f"R10A0 sync failed: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - unexpected library errors may contain credentials.
        print(f"R10A0 sync failed ({type(exc).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

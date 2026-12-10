"""Parallel Massive Scheme-A daily snapshot publisher for OpenWrt Docker and servers."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from uuid import uuid4

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from ohmydata import __version__
from ohmydata.core.errors import OhMyDataError
from ohmydata.providers.massive import (
    FREE_TIER_RATE_LIMIT,
    MassiveAdjustmentMode,
    MassiveBatchPolicy,
    MassiveClient,
    MassiveDailyBarsRequest,
    MassiveRateLimitPolicy,
)
from ohmydata.providers.yfinance import get_yfinance_snapshot_dataset

from .delivery import Feishu, SyncError, digest
from .local_delivery import (
    LocalPublisher,
    MassiveFeishu,
    MassiveR2,
    sanitize_output_target,
)
from .stitching import stitch_baseline_with_massive
from .sync import (
    ACTION_SCHEMA,
    BAR_SCHEMA,
    configured_services,
    expected_sessions,
    latest_ready_session,
    validate_bars,
)

DEFAULT_OVERLAP_DAYS = 30
DEFAULT_OVERLAP_MAX_REL_DIFF = 0.005
_MAX_MASSIVE_FREE_WINDOW_DAYS = 720


def _parse_int_env(name: str, default: int, *, minimum: int = 0) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
    except ValueError:
        raise SyncError(f"{name} must be an integer >= {minimum}") from None
    if val < minimum:
        raise SyncError(f"{name} must be >= {minimum}")
    return val


def _parse_float_env(name: str, default: float, *, minimum: float = 0.0) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
    except ValueError:
        raise SyncError(f"{name} must be a finite number >= {minimum}") from None
    if not np.isfinite(val) or val < minimum:
        raise SyncError(f"{name} must be >= {minimum}")
    return val


def configured_rate_limit() -> MassiveRateLimitPolicy | None:
    raw = os.environ.get("MASSIVE_RPM", "5").strip().lower()
    if raw in ("0", "none", "unlimited"):
        return None
    try:
        rpm = int(raw)
    except ValueError:
        raise SyncError("MASSIVE_RPM must be a positive integer, '0', or 'none'") from None
    if rpm < 1:
        raise SyncError("MASSIVE_RPM must be >= 1 or '0'/'none'")
    if rpm == 5:
        return FREE_TIER_RATE_LIMIT
    return MassiveRateLimitPolicy(max_requests=rpm, window_seconds=61.0)


def configured_publisher(
    dataset: str | None = None,
) -> tuple[LocalPublisher | MassiveR2, Feishu | None]:
    mode = os.environ.get("PUBLISH_MODE", "local").strip().lower()
    spec = get_yfinance_snapshot_dataset(dataset or os.environ.get("OMD_DATASET", "us_dual"))
    notify_enabled = os.environ.get("FEISHU_NOTIFY_ENABLED", "1").strip()
    if notify_enabled not in ("0", "1"):
        raise SyncError("FEISHU_NOTIFY_ENABLED must be 0 or 1")

    if mode == "local":
        out_dir = sanitize_output_target(os.environ.get("OUTPUT_DIR", "/output"))
        publisher: LocalPublisher | MassiveR2 = LocalPublisher(
            out_dir, dataset=spec.dataset, schema_version=spec.schema_version
        )
        notifier: Feishu | None = (
            None
            if notify_enabled == "0"
            else MassiveFeishu(
                os.environ.get("FEISHU_WEBHOOK", ""),
                os.environ.get("FEISHU_SECRET", ""),
            )
        )
        return publisher, notifier

    if mode == "r2":
        r2_base, base_notifier = configured_services(spec.dataset)
        publisher = MassiveR2(
            r2_base.remote,
            dataset=r2_base.dataset,
            schema_version=r2_base.schema_version,
        )
        notifier = (
            None
            if base_notifier is None
            else MassiveFeishu(
                os.environ.get("FEISHU_WEBHOOK", ""),
                os.environ.get("FEISHU_SECRET", ""),
            )
        )
        return publisher, notifier

    raise SyncError(f"PUBLISH_MODE must be 'local' or 'r2', got {mode!r}")


def _ensure_rolling_baseline(state: Path, baseline_dir: Path) -> tuple[Path, Path]:
    rolling_dir = state / "rolling"
    rolling_bars = rolling_dir / "daily_bars.parquet"
    rolling_actions = rolling_dir / "corporate_actions.parquet"
    if rolling_bars.is_file() and rolling_actions.is_file():
        return rolling_bars, rolling_actions

    src_bars = baseline_dir / "daily_bars.parquet"
    src_actions = baseline_dir / "corporate_actions.parquet"
    if not src_bars.is_file() or not src_actions.is_file():
        raise SyncError(
            f"Missing baseline parquet files in {baseline_dir} "
            "(need daily_bars.parquet and corporate_actions.parquet)"
        )
    rolling_dir.mkdir(parents=True, exist_ok=True)
    for src, dst in ((src_bars, rolling_bars), (src_actions, rolling_actions)):
        tmp = dst.with_suffix(".parquet.tmp")
        tmp.write_bytes(src.read_bytes())
        os.replace(tmp, dst)
    return rolling_bars, rolling_actions


def _write_rolling_state(
    rolling_bars_path: Path,
    rolling_actions_path: Path,
    bars: pd.DataFrame,
    actions: pd.DataFrame,
) -> None:
    for frame, schema, dst in (
        (bars, BAR_SCHEMA, rolling_bars_path),
        (actions, ACTION_SCHEMA, rolling_actions_path),
    ):
        tmp = dst.with_name(f".{dst.name}.tmp.{os.getpid()}")
        table = pa.Table.from_pandas(frame, schema=schema, preserve_index=False)
        pq.write_table(table, tmp, compression="zstd")
        os.replace(tmp, dst)


def write_massive_snapshot(
    staged: Path,
    session: date,
    client: MassiveClient,
    *,
    baseline_bars: pd.DataFrame,
    baseline_actions: pd.DataFrame,
    dataset: str = "us_dual",
    overlap_days: int = DEFAULT_OVERLAP_DAYS,
    overlap_max_rel_diff: float = DEFAULT_OVERLAP_MAX_REL_DIFF,
) -> tuple[dict[str, Any], pd.DataFrame, pd.DataFrame]:
    spec = get_yfinance_snapshot_dataset(dataset)
    label = spec.dataset.upper()
    sessions = expected_sessions(spec.start_date, session)
    if not sessions or sessions[-1] != session:
        raise SyncError("Invalid XNYS snapshot date range")

    if baseline_bars.empty:
        raise SyncError("Baseline daily_bars.parquet cannot be empty")
    baseline_end = max(
        d.date() if isinstance(d, pd.Timestamp) else d for d in baseline_bars["date"]
    )
    stitch_start = max(spec.start_date, baseline_end - timedelta(days=overlap_days))
    if (session - stitch_start).days > _MAX_MASSIVE_FREE_WINDOW_DAYS:
        raise SyncError(
            f"Baseline end {baseline_end} is too old for Massive 2-year free window "
            f"(session={session}, stitch_start={stitch_start})"
        )

    req = MassiveDailyBarsRequest(
        symbols=spec.symbols,
        start_date=stitch_start,
        end_date=session,
        adjustment_mode=MassiveAdjustmentMode.SPLIT_ADJUSTED,
        batch_policy=MassiveBatchPolicy.STRICT,
        include_actions=True,
    )
    try:
        massive_res = client.fetch_daily_bars(req)
    except OhMyDataError as exc:
        raise SyncError(f"OMD rejected Massive {label} bars: {exc}") from None
    stitch = stitch_baseline_with_massive(
        baseline_bars,
        baseline_actions,
        massive_res,
        stitch_start=stitch_start,
        overlap_max_rel_diff=overlap_max_rel_diff,
    )

    if stitch.bars.isna().any().any():
        raise SyncError(f"{label} stitched daily bars contain null/NaN values")
    validate_bars(stitch.bars, sessions, dataset_spec=spec)

    actions = stitch.actions
    if not actions.empty:
        action_starts = actions["symbol"].map(dict(spec.symbol_start_dates))
        invalid_act = (
            actions.isna().any(axis=1)
            | actions.duplicated(["symbol", "date", "action"])
            | ~actions["symbol"].isin(spec.symbols)
            | ~actions["date"].isin(sessions)
            | (actions["date"] < action_starts)
            | ~actions["action"].isin(("dividend", "split", "capital_gain"))
            | ~np.isfinite(actions["value"])
        )
        if invalid_act.any():
            bad = actions.loc[invalid_act, ["symbol", "date", "action"]].iloc[0]
            raise SyncError(
                f"Duplicate or out-of-scope corporate action after Massive stitch: "
                f"{bad.iloc[0]} {bad.iloc[1]} {bad.iloc[2]}"
            )

    files: dict[str, dict[str, Any]] = {}
    for filename, frame, schema in (
        ("daily_bars.parquet", stitch.bars, BAR_SCHEMA),
        ("corporate_actions.parquet", actions, ACTION_SCHEMA),
    ):
        path = staged / filename
        table = pa.Table.from_pandas(frame, schema=schema, preserve_index=False)
        pq.write_table(table, path, compression="zstd")
        files[filename] = {
            "bytes": path.stat().st_size,
            "sha256": digest(path),
            "rows": len(frame),
        }

    provenance = massive_res.provenance
    if provenance is None:
        raise SyncError("Massive client omitted retrieval provenance")

    symbol_counts = stitch.bars.groupby("symbol", sort=False).size().to_dict()
    release_id = f"{session.isoformat()}-{uuid4().hex}"
    release: dict[str, Any] = {
        "schema_version": spec.schema_version,
        "dataset": spec.dataset,
        "release_id": release_id,
        "release_path": f"releases/{release_id}",
        "provider": "massive",
        "endpoint": provenance.endpoint,
        "request_identity": provenance.request_identity,
        "omd_version": __version__,
        "effective_parameters": provenance.to_dict()["effective_parameters"],
        "retrieved_at": provenance.retrieved_at.isoformat(),
        "warnings": list(provenance.warnings),
        "start_date": spec.start_date.isoformat(),
        "through_session": session.isoformat(),
        "symbols": list(spec.symbols),
        "bar_rows": len(stitch.bars),
        "files": files,
        "massive_stitch": {
            "baseline_end": stitch.baseline_end.isoformat(),
            "stitch_start": stitch.stitch_start.isoformat(),
            "overlap_rows": stitch.overlap_rows,
            "overlap_max_close_rel_diff": stitch.overlap_max_close_rel_diff,
            "splits_applied_to_baseline": stitch.splits_applied_to_baseline,
        },
    }
    if spec.schema_version >= 2:
        release["coverage_policy"] = spec.coverage_policy.value
        release["volume_policy"] = "POSITIVE" if spec.require_positive_volume else "NON_NEGATIVE"
        release["symbol_start_dates"] = {
            sym: start_dt.isoformat() for sym, start_dt in spec.symbol_start_dates.items()
        }
        release["symbol_rows"] = {sym: int(symbol_counts.get(sym, 0)) for sym in spec.symbols}

    return release, stitch.bars, actions


def run_massive(
    state: Path,
    baseline_dir: Path,
    publisher: LocalPublisher | MassiveR2,
    notifier: Feishu | None,
    now: datetime,
    client: MassiveClient,
    *,
    dataset: str | None = None,
    overlap_days: int = DEFAULT_OVERLAP_DAYS,
    overlap_max_rel_diff: float = DEFAULT_OVERLAP_MAX_REL_DIFF,
) -> None:
    dataset_name = dataset or getattr(publisher, "dataset", "us_dual")
    session = latest_ready_session(now)
    release = publisher.latest()
    if release is None or date.fromisoformat(release["through_session"]) < session:
        rolling_bars_path, rolling_actions_path = _ensure_rolling_baseline(state, baseline_dir)
        baseline_bars = pd.read_parquet(rolling_bars_path)
        baseline_actions = pd.read_parquet(rolling_actions_path)

        with TemporaryDirectory(dir=state) as directory:
            workspace = Path(directory)
            staged = workspace / "release"
            staged.mkdir()
            release, new_bars, new_actions = write_massive_snapshot(
                staged,
                session,
                client,
                baseline_bars=baseline_bars,
                baseline_actions=baseline_actions,
                dataset=dataset_name,
                overlap_days=overlap_days,
                overlap_max_rel_diff=overlap_max_rel_diff,
            )
            manifest = json.dumps(release, indent=2, sort_keys=True) + "\n"
            (staged / "manifest.json").write_text(manifest, encoding="utf-8")
            pointer = workspace / "latest.json"
            pointer.write_text(manifest, encoding="utf-8")
            publisher.publish(staged, pointer, release["release_path"])
            _write_rolling_state(rolling_bars_path, rolling_actions_path, new_bars, new_actions)
            print(
                f"Published Massive {release['release_id']} ({dataset_name}) to {publisher.remote}",
                flush=True,
            )
    elif date.fromisoformat(release["through_session"]) > session:
        raise SyncError("Massive latest session is ahead of the local ready session; check clock")

    if notifier is None:
        print(f"Massive data is ready for {session} ({dataset_name})")
        return

    notified = state / "notified-release"
    if notified.exists() and notified.read_text(encoding="ascii").strip() == release["release_id"]:
        print(f"Already synchronized and notified for {session} ({dataset_name})")
        return
    notifier.send(release, publisher.remote)
    pending = state / "notified-release.tmp"
    with pending.open("w", encoding="ascii") as handle:
        handle.write(release["release_id"] + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    pending.replace(notified)
    print(f"Feishu accepted Massive notification for {session} ({dataset_name})")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, default=Path("/state"))
    parser.add_argument("--baseline-dir", type=Path, default=None)
    parser.add_argument("--dataset", type=str, default=None)
    args = parser.parse_args()
    try:
        api_key = os.environ.get("MASSIVE_API_KEY", "").strip()
        if not api_key:
            raise SyncError("MASSIVE_API_KEY is required")
        publisher, notifier = configured_publisher(args.dataset)
        dataset_name = getattr(publisher, "dataset", "us_dual")
        baseline_dir = args.baseline_dir or Path(os.environ.get("BASELINE_DIR", "/baseline"))
        overlap_days = _parse_int_env("MASSIVE_OVERLAP_DAYS", DEFAULT_OVERLAP_DAYS, minimum=1)
        overlap_max_rel_diff = _parse_float_env(
            "MASSIVE_OVERLAP_MAX_REL_DIFF", DEFAULT_OVERLAP_MAX_REL_DIFF, minimum=0.0
        )
        rate_limit = configured_rate_limit()
        client = MassiveClient(api_key=api_key, rate_limit=rate_limit)

        with (args.state_dir / "sync.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print(f"Another Massive {dataset_name.upper()} job holds the state lock")
                return 0
            run_massive(
                args.state_dir,
                baseline_dir,
                publisher,
                notifier,
                datetime.now(UTC),
                client,
                dataset=dataset_name,
                overlap_days=overlap_days,
                overlap_max_rel_diff=overlap_max_rel_diff,
            )
    except SyncError as exc:
        print(f"OMD Massive sync failed: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - unexpected errors may contain credentials.
        print(f"OMD Massive sync failed ({type(exc).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

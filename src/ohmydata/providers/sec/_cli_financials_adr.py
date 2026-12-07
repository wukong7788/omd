"""CLI handlers for ``omd sec financials fetch-adr-ratios`` and ``apply-adr-ratios``."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from ...core.snapshot import SnapshotStore
from ._adr_ratio_parser import _MAX_ADR_DOCUMENT_BYTES
from ._cli_financials_args import parse_ciks, parse_str_list, parse_utc_iso, resolve_user_agent
from .adr_conversion import build_adr_adjusted_fundamentals_dataset
from .adr_ratios import DEFAULT_ADR_FORMS, build_adr_ratios_dataset
from .batch import ensure_safe_output_root
from .bulk_zip import (
    DEFAULT_MAX_HISTORY_PAGES_PER_CIK,
    DEFAULT_MAX_ZIP_ENTRY_BYTES,
    DEFAULT_MAX_ZIP_TOTAL_BYTES,
)
from .financials_sync import SecRateLimiter


def resolve_output_path(args: Any, command: str) -> str:
    out_arg, root_arg = getattr(args, "output", None), getattr(args, "root", None)
    if out_arg and root_arg and Path(out_arg).resolve() != Path(root_arg).resolve():
        raise ValueError("--output and --root must match when both are provided")
    output_path = out_arg or root_arg
    if not output_path:
        raise ValueError(f"--output or --root is required for {command}")
    return str(output_path)


def run_fetch_adr_ratios(
    args: Any,
    payload: dict[str, Any],
    http_client_cls: Any,
    log_progress: Callable[[str, bool], None],
) -> int:
    from .edgartools_adapter import _load_user_agent_from_config

    sub_zip = getattr(args, "submissions_zip", None)
    if not sub_zip:
        raise ValueError("--submissions-zip is required for fetch-adr-ratios")
    output_dir = resolve_output_path(args, "fetch-adr-ratios")
    ensure_safe_output_root(output_dir)

    raw_ciks, universe_ciks = getattr(args, "ciks", None), getattr(args, "universe_ciks", None)
    ciks = parse_ciks(raw_ciks, universe_ciks) if (raw_ciks or universe_ciks) else None
    all_fpi = bool(getattr(args, "all_fpi", False))
    if ciks is None and not all_fpi:
        raise ValueError("--universe-ciks, --ciks, or --all-fpi is required for fetch-adr-ratios")

    offline = bool(getattr(args, "offline", False))
    replay_snapshots = not bool(getattr(args, "no_replay_snapshots", False))
    if offline and not replay_snapshots:
        raise ValueError("--offline cannot be combined with --no-replay-snapshots")

    cache_dir = getattr(args, "cache_dir", None)
    if cache_dir is not None:
        ensure_safe_output_root(cache_dir)
    snapshot_dir = getattr(args, "snapshot_dir", None)
    snapshot_store: SnapshotStore | None = None
    if snapshot_dir is not None:
        ensure_safe_output_root(snapshot_dir)
        snapshot_store = SnapshotStore(Path(snapshot_dir))
    if offline and snapshot_store is None and cache_dir is None:
        raise ValueError("--snapshot-dir or --cache-dir is required with --offline")

    user_agent = resolve_user_agent(args)
    if offline:
        rate_limiter = None
        http_client = None
        max_rps = 0.0
    else:
        if not user_agent:
            if getattr(args, "config", None):
                user_agent = _load_user_agent_from_config(args.config)
            else:
                raise ValueError("--user-agent-file, --user-agent, or --config is required")

        max_rps_raw = getattr(args, "max_rps", None)
        max_rps = 6.0 if max_rps_raw is None else float(max_rps_raw)
        rate_limiter = SecRateLimiter(max_requests_per_second=max_rps)
        max_attempts_raw = getattr(args, "max_attempts", None)
        max_attempts = 3 if max_attempts_raw is None else int(max_attempts_raw)
        http_client = http_client_cls(user_agent, limiter=rate_limiter, max_attempts=max_attempts)

    forms_list = parse_str_list(getattr(args, "forms", None))
    acc_raw = getattr(args, "acceptance_upper", None)
    acc_upper = parse_utc_iso(str(acc_raw), "--acceptance-upper") if acc_raw is not None else None
    max_doc_raw = getattr(args, "max_document_bytes", None)
    max_entry = getattr(args, "max_entry_bytes", None)
    max_total = getattr(args, "max_total_bytes", None)
    max_hist = getattr(args, "max_history_pages", None)

    quiet = getattr(args, "quiet", False)
    scope_desc = f"{len(ciks)} CIK(s)" if ciks is not None else "all FPI CIKs in submissions.zip"
    if offline:
        log_progress(
            f"replaying SEC 20-F ADR ratios offline from snapshots/cache for {scope_desc}...",
            quiet,
        )
    elif snapshot_store is not None and replay_snapshots:
        log_progress(
            f"fetching SEC 20-F ADR ratios for {scope_desc} "
            f"(replaying local snapshots, HTTP <= {max_rps:g} rps)...",
            quiet,
        )
    else:
        log_progress(
            f"fetching SEC 20-F ADR ratios for {scope_desc} at <= {max_rps:g} rps...", quiet
        )
    manifest = build_adr_ratios_dataset(
        sub_zip,
        output_dir,
        http_client,
        ciks=ciks,
        all_fpi=all_fpi,
        forms=tuple(forms_list) if forms_list else DEFAULT_ADR_FORMS,
        include_amendments=not bool(getattr(args, "no_amendments", False)),
        start_year=getattr(args, "start_year", None),
        end_year=getattr(args, "end_year", None),
        acceptance_upper=acc_upper,
        cache_dir=cache_dir,
        snapshot_store=snapshot_store,
        replay_snapshots=replay_snapshots,
        offline=offline,
        rate_limiter=rate_limiter,
        max_document_bytes=_MAX_ADR_DOCUMENT_BYTES if max_doc_raw is None else int(max_doc_raw),
        max_entry_bytes=DEFAULT_MAX_ZIP_ENTRY_BYTES if max_entry is None else int(max_entry),
        max_total_bytes=DEFAULT_MAX_ZIP_TOTAL_BYTES if max_total is None else int(max_total),
        max_history_pages_per_cik=(
            DEFAULT_MAX_HISTORY_PAGES_PER_CIK if max_hist is None else int(max_hist)
        ),
    )

    counts = manifest.get("counts", {})
    has_failures = counts.get("fetch_failed", 0) > 0 or counts.get("ciks_failed", 0) > 0
    has_unresolved = (
        counts.get("ambiguous", 0) > 0
        or counts.get("unknown", 0) > 0
        or counts.get("ciks_unresolved", 0) > 0
    )
    strict_resolved = bool(getattr(args, "strict_resolved", False))
    status = "completed"
    exit_code = 0
    if has_failures:
        status = "completed_with_failures"
        exit_code = 1
    elif strict_resolved and has_unresolved:
        status = "completed_with_unresolved"
        exit_code = 1

    payload.update(manifest)
    payload.update({"root": str(output_dir), "output": str(output_dir), "status": status})
    log_progress(
        f"fetch-adr-ratios completed: total_ciks={counts.get('total_ciks', 0)}, "
        f"resolved={counts.get('resolved', 0)}, direct_ordinary={counts.get('direct_ordinary', 0)}, "
        f"ambiguous={counts.get('ambiguous', 0)}, unknown={counts.get('unknown', 0)}, "
        f"fetch_failed={counts.get('fetch_failed', 0)}",
        quiet,
    )
    return exit_code


def run_apply_adr_ratios(
    args: Any,
    payload: dict[str, Any],
    log_progress: Callable[[str, bool], None],
) -> None:
    dataset = getattr(args, "bulk_dataset", None) or getattr(args, "dataset", None)
    adr_ratios = getattr(args, "adr_ratios", None)
    if not dataset:
        raise ValueError("--bulk-dataset (or --dataset) is required for apply-adr-ratios")
    if not adr_ratios:
        raise ValueError("--adr-ratios is required for apply-adr-ratios")
    output_dir = resolve_output_path(args, "apply-adr-ratios")
    ensure_safe_output_root(output_dir)
    if Path(output_dir).expanduser().resolve() == Path(dataset).expanduser().resolve():
        raise ValueError("--output must differ from source dataset directory")
    replace_primary = bool(getattr(args, "replace_primary_share_columns", False))

    quiet = getattr(args, "quiet", False)
    log_progress("applying PIT SEC ADR share ratios to bulk fundamentals dataset...", quiet)
    manifest = build_adr_adjusted_fundamentals_dataset(
        dataset,
        output_dir,
        adr_ratios=adr_ratios,
        replace_primary_share_columns=replace_primary,
    )
    payload.update(manifest)
    payload.update({"root": str(output_dir), "output": str(output_dir), "status": "completed"})
    log_progress(
        f"apply-adr-ratios completed: total_rows={manifest.get('counts', {}).get('total_rows', 0)}",
        quiet,
    )


__all__ = ["resolve_output_path", "run_apply_adr_ratios", "run_fetch_adr_ratios"]

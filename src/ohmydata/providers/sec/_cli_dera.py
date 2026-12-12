"""CLI registration and handlers for ``omd sec form4`` and ``omd sec form13f``."""

from __future__ import annotations

import inspect
import json
import math
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ._cli_financials_args import parse_ciks, parse_str_list, resolve_user_agent
from ._dera_common import (
    DEFAULT_DERA_MAX_DOWNLOAD_BYTES,
    DEFAULT_DERA_MAX_ENTRY_BYTES,
    DEFAULT_DERA_MAX_OUTPUT_BYTES,
    DEFAULT_DERA_MAX_RATIO,
    DEFAULT_DERA_MAX_SELECTED_ROWS,
    DEFAULT_DERA_MAX_TOTAL_BYTES,
    DEFAULT_DERA_MAX_ZIP_MEMBERS,
    SecDeraOutcomeStatus,
    SecDeraPeriodOutcome,
    SecDeraZipLimits,
)
from ._dera_parse import validate_dera_availability_policy
from ._financials_sync_state import SecRateLimiter
from ._form4_batch import SecForm4Batch
from ._form4_models import (
    DEFAULT_FORM4_FORMS,
    form4_quarter_range,
    latest_completed_form4_quarter,
    normalize_form4_forms,
)
from ._form13f_batch import SecForm13fBatch
from ._form13f_models import (
    DEFAULT_FORM13F_FORMS,
    form13f_period_range,
    latest_completed_form13f_period,
    normalize_form13f_forms,
)
from .batch import ensure_safe_output_root
from .endpoints import SecEmptyPolicy

_DERA_BOOL_KEYS = frozenset({"json", "quiet", "refresh", "offline", "user_agent_stdin"})
_FAILED_OUTCOME_STATUSES = frozenset(
    {
        SecDeraOutcomeStatus.MISSING,
        SecDeraOutcomeStatus.TRANSIENT_FAILURE,
        SecDeraOutcomeStatus.PERMANENT_FAILURE,
    }
)


def _register_dataset_subcommands(parent: Any, *, name: str) -> None:
    sub = parent.add_parser(name).add_subparsers(dest="dera_command", required=True)
    for cmd in ("plan", "fetch", "build", "sync", "validate"):
        p = sub.add_parser(cmd)
        p.add_argument("--config")
        p.add_argument("--quarters")
        p.add_argument("--root")
        p.add_argument("--json", action="store_true")
        p.add_argument("--quiet", action="store_true")
        if cmd in ("plan", "build", "sync"):
            p.add_argument("--ciks")
            p.add_argument("--universe-ciks")
            p.add_argument("--forms")
        if cmd in ("fetch", "sync"):
            ua = p.add_mutually_exclusive_group()
            ua.add_argument("--user-agent-file")
            ua.add_argument("--user-agent-stdin", action="store_true")
            ua.add_argument("--user-agent")
            p.add_argument("--refresh", action="store_true")
            p.add_argument("--offline", action="store_true")
            p.add_argument("--max-rps", type=float)
        if cmd in ("build", "sync"):
            p.add_argument("--availability-policy")
            p.add_argument("--lag-days", type=int)
            p.add_argument("--empty-policy")
            p.add_argument("--max-selected-rows", type=int, default=None)
            p.add_argument("--max-output-bytes", type=int, default=None)
        if cmd in ("fetch", "build", "sync", "validate"):
            p.add_argument("--max-zip-members", type=int)
            p.add_argument("--max-entry-bytes", type=int)
            p.add_argument("--max-total-bytes", type=int)
            p.add_argument("--max-ratio", type=int)
            p.add_argument("--max-download-bytes", type=int)


def add_dera_commands(sec_subparsers: Any) -> None:
    """Register ``omd sec form4`` and ``omd sec form13f`` subcommands."""
    _register_dataset_subcommands(sec_subparsers, name="form4")
    _register_dataset_subcommands(sec_subparsers, name="form13f")


def _apply_dera_config(args: Any, load_config: Callable[[str | Path], dict[str, Any]]) -> None:
    if not getattr(args, "config", None):
        return
    for key, val in load_config(args.config).items():
        if key in _DERA_BOOL_KEYS:
            if not getattr(args, key, False) and bool(val):
                setattr(args, key, bool(val))
        elif getattr(args, key, None) is None:
            setattr(args, key, val)


def _resolve_dera_user_agent(args: Any) -> str:
    has_stdin = bool(getattr(args, "user_agent_stdin", False))
    has_file = bool(getattr(args, "user_agent_file", None))
    has_direct = bool(getattr(args, "user_agent", None))
    if int(has_stdin) + int(has_file) + int(has_direct) > 1:
        raise ValueError("cannot combine --user-agent, --user-agent-file, and --user-agent-stdin")
    if has_stdin:
        lines = sys.stdin.read().splitlines()
        if (
            len(lines) != 1
            or not lines[0].strip()
            or any(ord(c) < 32 or ord(c) > 126 for c in lines[0].strip())
        ):
            raise ValueError("invalid User-Agent from stdin")
        return lines[0].strip()
    ua = resolve_user_agent(args)
    if not ua:
        raise ValueError(
            "one of --user-agent-file, --user-agent-stdin, or --user-agent is required"
        )
    return ua


def _parse_quarters_arg(dataset: str, raw: Any) -> tuple[Any, ...]:
    if not raw or not isinstance(raw, str) or not raw.strip():
        raise ValueError("--quarters is required")
    token = raw.strip()
    if token.lower() == "full":
        if dataset == "form4":
            return form4_quarter_range("2006q1", str(latest_completed_form4_quarter()))
        return form13f_period_range("2013q2", str(latest_completed_form13f_period()))
    if ":" in token:
        start, end = token.split(":", 1)
    else:
        start = end = token
    if dataset == "form4":
        return form4_quarter_range(start, end)
    return form13f_period_range(start, end)


def _parse_empty_policy(raw: Any) -> SecEmptyPolicy:
    if raw is None:
        return SecEmptyPolicy.ALLOW_EMPTY
    if isinstance(raw, SecEmptyPolicy):
        return raw
    if not isinstance(raw, str):
        raise ValueError("invalid --empty-policy")  # noqa: TRY004
    token = raw.strip().upper().replace("-", "_")
    try:
        return SecEmptyPolicy[token]
    except KeyError as exc:
        raise ValueError("invalid --empty-policy (expected allow-empty or require-rows)") from exc


def _parse_zip_limits(args: Any) -> SecDeraZipLimits:
    def _opt_int(attr: str, default: int) -> int:
        val = getattr(args, attr, None)
        if val is None:
            return default
        if type(val) is not int or val <= 0:
            raise ValueError(f"{attr} must be a positive integer")
        return val

    return SecDeraZipLimits(
        max_members=_opt_int("max_zip_members", DEFAULT_DERA_MAX_ZIP_MEMBERS),
        max_entry_bytes=_opt_int("max_entry_bytes", DEFAULT_DERA_MAX_ENTRY_BYTES),
        max_total_bytes=_opt_int("max_total_bytes", DEFAULT_DERA_MAX_TOTAL_BYTES),
        max_ratio=_opt_int("max_ratio", DEFAULT_DERA_MAX_RATIO),
        max_download_bytes=_opt_int("max_download_bytes", DEFAULT_DERA_MAX_DOWNLOAD_BYTES),
    )


def _summarize_outcomes(outcomes: list[SecDeraPeriodOutcome]) -> tuple[dict[str, int], int]:
    counts: dict[str, int] = {s.value.lower(): 0 for s in SecDeraOutcomeStatus}
    for out in outcomes:
        counts[out.status.value.lower()] += 1
    has_fail = any(out.status in _FAILED_OUTCOME_STATUSES for out in outcomes)
    return counts, 1 if has_fail else 0


def run_dera(
    args: Any,
    *,
    load_config: Callable[[str | Path], dict[str, Any]],
    http_client_cls: Any,
    log_progress: Callable[[str, bool], None],
) -> int:
    """Execute ``omd sec form4`` or ``omd sec form13f`` subcommands."""
    _apply_dera_config(args, load_config)
    dataset = str(args.sec_command)
    cmd = str(args.dera_command)
    if not getattr(args, "root", None):
        raise ValueError("--root is required")
    ensure_safe_output_root(args.root)
    quiet = bool(getattr(args, "quiet", False))
    periods = _parse_quarters_arg(dataset, getattr(args, "quarters", None))

    raw_forms = getattr(args, "forms", None)
    if raw_forms is not None:
        forms_raw = parse_str_list(raw_forms)
        if not forms_raw:
            raise ValueError("--forms cannot be empty")
        forms: tuple[str, ...] = (
            normalize_form4_forms(forms_raw)
            if dataset == "form4"
            else normalize_form13f_forms(forms_raw)
        )
    else:
        forms = DEFAULT_FORM4_FORMS if dataset == "form4" else DEFAULT_FORM13F_FORMS

    raw_ciks, uni_ciks = getattr(args, "ciks", None), getattr(args, "universe_ciks", None)
    if uni_ciks is not None and isinstance(uni_ciks, str) and not uni_ciks.strip():
        raise ValueError("--universe-ciks cannot be empty")
    if raw_ciks is not None or uni_ciks is not None:
        ciks: tuple[str, ...] | None = parse_ciks(raw_ciks, uni_ciks)
        if not ciks:
            raise ValueError("--ciks / --universe-ciks cannot resolve to an empty CIK set")
    else:
        ciks = None

    raw_policy = getattr(args, "availability_policy", None)
    policy = "observation-only" if raw_policy is None else str(raw_policy)
    lag_days = getattr(args, "lag_days", None)
    if cmd in ("build", "sync"):
        validate_dera_availability_policy(policy, lag_days)
        raw_max_rows = getattr(args, "max_selected_rows", None)
        raw_max_bytes = getattr(args, "max_output_bytes", None)
        max_rows = DEFAULT_DERA_MAX_SELECTED_ROWS if raw_max_rows is None else raw_max_rows
        max_bytes = DEFAULT_DERA_MAX_OUTPUT_BYTES if raw_max_bytes is None else raw_max_bytes
        if type(max_rows) is not int or max_rows <= 0:
            raise ValueError("max-selected-rows must be a positive integer")
        if type(max_bytes) is not int or max_bytes <= 0:
            raise ValueError("max-output-bytes must be a positive integer")
    else:
        max_rows = DEFAULT_DERA_MAX_SELECTED_ROWS
        max_bytes = DEFAULT_DERA_MAX_OUTPUT_BYTES

    empty_policy = _parse_empty_policy(getattr(args, "empty_policy", None))
    limits = _parse_zip_limits(args)

    client: Any = None
    rate_limiter: SecRateLimiter | None = None
    offline = bool(getattr(args, "offline", False))
    refresh = bool(getattr(args, "refresh", False))
    if offline and refresh:
        raise ValueError("--offline cannot be combined with --refresh")
    if cmd in ("fetch", "sync") and not offline:
        ua = _resolve_dera_user_agent(args)
        max_rps_raw = getattr(args, "max_rps", None)
        if isinstance(max_rps_raw, bool):
            raise ValueError("max-rps must be a positive finite number")
        max_rps = 6.0 if max_rps_raw is None else float(max_rps_raw)
        if not math.isfinite(max_rps) or max_rps <= 0:
            raise ValueError("max-rps must be a positive finite number")
        rate_limiter = SecRateLimiter(max_requests_per_second=max_rps)
        try:
            sig = inspect.signature(http_client_cls)
            accepts_limiter = "limiter" in sig.parameters or any(
                param.kind is inspect.Parameter.VAR_KEYWORD for param in sig.parameters.values()
            )
        except (TypeError, ValueError):
            accepts_limiter = False
        client = (
            http_client_cls(ua, limiter=rate_limiter) if accepts_limiter else http_client_cls(ua)
        )

    batch: SecForm4Batch | SecForm13fBatch = (
        SecForm4Batch(
            args.root,
            client,
            rate_limiter=rate_limiter,
            limits=limits,
            max_selected_rows=max_rows,
            max_output_bytes=max_bytes,
        )
        if dataset == "form4"
        else SecForm13fBatch(
            args.root,
            client,
            rate_limiter=rate_limiter,
            limits=limits,
            max_selected_rows=max_rows,
            max_output_bytes=max_bytes,
        )
    )

    payload: dict[str, Any] = {
        "command": f"sec {dataset} {cmd}",
        "dataset": dataset,
        "root": str(args.root),
    }
    exit_code = 0
    if cmd == "plan":
        payload.update(batch.plan(periods, forms=forms, ciks=ciks))
        payload["status"] = "completed"
    elif cmd == "fetch":
        log_progress(
            f"{dataset}: {'replaying local snapshots' if offline else 'fetching'} {len(periods)} period(s)...",
            quiet,
        )
        outcomes = batch.fetch(periods, refresh=refresh, offline=offline)
        counts, exit_code = _summarize_outcomes(outcomes)
        payload.update(
            {
                "status": "completed" if exit_code == 0 else "completed_with_failures",
                "counts": counts,
                "outcomes": [o.to_dict() for o in outcomes],
            }
        )
    elif cmd == "build":
        log_progress(f"{dataset}: building {len(periods)} period(s) offline ({policy})...", quiet)
        outcomes = batch.build(
            periods,
            forms=forms,
            ciks=ciks,
            availability_policy=policy,
            lag_days=lag_days,
            empty_policy=empty_policy,
        )
        counts, exit_code = _summarize_outcomes(outcomes)
        payload.update(
            {
                "status": "completed" if exit_code == 0 else "completed_with_failures",
                "counts": counts,
                "outcomes": [o.to_dict() for o in outcomes],
            }
        )
    elif cmd == "sync":
        log_progress(
            f"{dataset}: syncing {len(periods)} period(s) ({'offline' if offline else 'live'}, {policy})...",
            quiet,
        )
        outcomes = batch.sync(
            periods,
            forms=forms,
            ciks=ciks,
            availability_policy=policy,
            lag_days=lag_days,
            empty_policy=empty_policy,
            refresh=refresh,
            offline=offline,
        )
        counts, exit_code = _summarize_outcomes(outcomes)
        payload.update(
            {
                "status": "completed" if exit_code == 0 else "completed_with_failures",
                "counts": counts,
                "outcomes": [o.to_dict() for o in outcomes],
            }
        )
    elif cmd == "validate":
        log_progress(f"{dataset}: validating {len(periods)} period(s)...", quiet)
        summary = batch.validate(periods)
        payload.update(summary)
        payload["status"] = "completed"
    else:
        raise ValueError(f"unsupported {dataset} command: {cmd}")

    print(
        json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":") if getattr(args, "json", False) else (", ", ": "),
        )
    )
    return exit_code


__all__ = ["add_dera_commands", "run_dera"]

"""Rate-limited, resumable SEC Form 20-F ADR ratio fetcher & PIT dataset builder."""

from __future__ import annotations

import zipfile
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ...core.snapshot import SnapshotStore
from ._adr_ratio_dataset import (
    load_adr_ratio_table,
    validate_adr_ratios_dataset,
    write_adr_ratios_dataset,
)
from ._adr_ratio_fetch import process_adr_filing, summarize_adr_cik_outcome
from ._adr_ratio_models import (
    ADR_RATIOS_DATASET_SCHEMA,
    ADR_RATIOS_WRITER_PROFILE,
    SecAdrRatioBuildResult,
    SecAdrRatioCikOutcome,
    SecAdrRatioRecord,
    SecAdrRatioResolution,
    SecAdrRatioTable,
)
from ._adr_ratio_parser import (
    _MAX_ADR_DOCUMENT_BYTES,
    SecAdrRatioParseResult,
    SecAdrRatioStatus,
    extract_clean_filing_text,
    parse_sec_adr_ratio_from_document,
)
from ._bulk_zip_io import (
    DEFAULT_MAX_HISTORY_PAGES_PER_CIK,
    DEFAULT_MAX_ZIP_ENTRY_BYTES,
    DEFAULT_MAX_ZIP_MEMBERS,
    DEFAULT_MAX_ZIP_TOTAL_BYTES,
    BoundedZipReader,
    BulkZipBombError,
    BulkZipSecurityError,
    index_cik_members,
    load_submissions_from_zip,
    sha256_file_streaming,
    validate_zip_archive_safety,
)
from ._companyfacts_models import normalize_sec_cik
from ._financials_sync_models import sanitize_error_message
from ._financials_sync_state import SecRateLimiter
from .errors import ResourceLimitError, SchemaMismatchError
from .http import SecHttpClient

DEFAULT_ADR_FORMS: tuple[str, ...] = ("20-F", "20-F/A")
_SUPPORTED_ADR_FORMS = frozenset({"20-F", "20-F/A", "40-F", "40-F/A"})


def _resolve_adr_forms(forms: Iterable[str], include_amendments: bool) -> frozenset[str]:
    if type(include_amendments) is not bool:
        raise TypeError("include_amendments must be a bool")
    resolved: set[str] = set()
    for raw in forms:
        if type(raw) is not str:
            raise TypeError("form entries must be strings")
        form = raw.strip().upper()
        if form not in _SUPPORTED_ADR_FORMS:
            raise ValueError(f"unsupported ADR ratio form: {raw!r}")
        base = form.removesuffix("/A")
        if form.endswith("/A"):
            if include_amendments:
                resolved.add(form)
        else:
            resolved.add(base)
            if include_amendments:
                resolved.add(f"{base}/A")
    if not resolved:
        raise ValueError("at least one ADR ratio form must be selected")
    return frozenset(resolved)


def _validate_year(val: int | None, name: str) -> None:
    if val is not None and (type(val) is not int or not 1 <= val <= 9999):
        raise ValueError(f"{name} must be an integer in 1..9999")


def _validate_utc(val: datetime | None, name: str) -> datetime | None:
    if val is None:
        return None
    if not isinstance(val, datetime) or val.tzinfo is None or val.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
    return val.astimezone(UTC)


def fetch_sec_adr_ratios_from_submissions_zip(
    submissions_zip: str | Path,
    http_client: SecHttpClient | None = None,
    *,
    ciks: Iterable[str | int] | None = None,
    all_fpi: bool = False,
    forms: Iterable[str] = DEFAULT_ADR_FORMS,
    include_amendments: bool = True,
    start_year: int | None = None,
    end_year: int | None = None,
    acceptance_upper: datetime | None = None,
    cache_dir: str | Path | None = None,
    snapshot_store: SnapshotStore | None = None,
    replay_snapshots: bool = True,
    offline: bool = False,
    rate_limiter: SecRateLimiter | None = None,
    max_document_bytes: int = _MAX_ADR_DOCUMENT_BYTES,
    max_entry_bytes: int = DEFAULT_MAX_ZIP_ENTRY_BYTES,
    max_total_bytes: int = DEFAULT_MAX_ZIP_TOTAL_BYTES,
    max_history_pages_per_cik: int = DEFAULT_MAX_HISTORY_PAGES_PER_CIK,
    max_zip_members: int = DEFAULT_MAX_ZIP_MEMBERS,
    utc_now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> SecAdrRatioBuildResult:
    """Discover FPI filings in ``submissions.zip`` and extract PIT ADR share ratios."""
    sub_path = Path(submissions_zip)
    if not sub_path.is_file():
        raise FileNotFoundError(f"submissions zip not found: {sub_path.name}")
    if type(replay_snapshots) is not bool:
        raise TypeError("replay_snapshots must be a bool")
    if type(offline) is not bool:
        raise TypeError("offline must be a bool")
    if offline and not replay_snapshots:
        raise ValueError("replay_snapshots cannot be False in offline mode")
    if http_client is not None and not isinstance(http_client, SecHttpClient):
        raise TypeError("http_client must be a SecHttpClient")
    if not offline and http_client is None:
        raise ValueError("http_client is required unless offline=True")
    if snapshot_store is not None and not isinstance(snapshot_store, SnapshotStore):
        raise TypeError("snapshot_store must be a SnapshotStore or None")
    if offline and snapshot_store is None and cache_dir is None:
        raise ValueError("offline mode requires snapshot_store or cache_dir")
    if rate_limiter is not None and not isinstance(rate_limiter, SecRateLimiter):
        raise TypeError("rate_limiter must be a SecRateLimiter or None")
    if type(all_fpi) is not bool:
        raise TypeError("all_fpi must be a bool")
    if ciks is None and not all_fpi:
        raise ValueError("either ciks or all_fpi=True must be supplied")
    if (
        type(max_document_bytes) is not int
        or not 1 <= max_document_bytes <= _MAX_ADR_DOCUMENT_BYTES
    ):
        raise ValueError(f"max_document_bytes must be in 1..{_MAX_ADR_DOCUMENT_BYTES}")
    if type(max_history_pages_per_cik) is not int or max_history_pages_per_cik < 1:
        raise ValueError("max_history_pages_per_cik must be a positive integer")
    if not callable(utc_now):
        raise TypeError("utc_now must be callable")
    _validate_year(start_year, "start_year")
    _validate_year(end_year, "end_year")
    if start_year is not None and end_year is not None and start_year > end_year:
        raise ValueError("start_year must be <= end_year")
    bound = _validate_utc(acceptance_upper, "acceptance_upper")
    allowed_forms = _resolve_adr_forms(forms, include_amendments)
    norm_ciks = tuple(sorted({normalize_sec_cik(c) for c in ciks})) if ciks is not None else None
    cache_root = Path(cache_dir) if cache_dir is not None else None
    if cache_root is not None:
        cache_root.mkdir(parents=True, exist_ok=True)

    sub_prov = sha256_file_streaming(sub_path)
    reader = BoundedZipReader(max_entry_bytes=max_entry_bytes, max_total_bytes=max_total_bytes)
    ua = getattr(http_client, "_ua", None)
    sensitive: tuple[str, ...] = (ua,) if isinstance(ua, str) and ua else ()
    http_shares_limiter = (
        http_client is not None
        and rate_limiter is not None
        and type(http_client) is SecHttpClient
        and getattr(http_client, "_limiter", None) is rate_limiter
    )

    records: list[SecAdrRatioRecord] = []
    outcomes: list[SecAdrRatioCikOutcome] = []
    try:
        with zipfile.ZipFile(sub_path, "r") as sub_zf:
            sub_index = validate_zip_archive_safety(sub_zf, max_members=max_zip_members)
            sub_by_cik = index_cik_members(sub_index)
            target_ciks = norm_ciks if norm_ciks is not None else tuple(sorted(sub_by_cik.keys()))
            for cik in target_ciks:
                if cik not in sub_by_cik:
                    outcomes.append(
                        SecAdrRatioCikOutcome(
                            cik=cik,
                            status="MISSING_SUBMISSIONS",
                            latest_status="MISSING_SUBMISSIONS",
                            error_type="MissingSubmissions",
                            error_message="CIK not present in submissions.zip",
                        )
                    )
                    continue
                try:
                    sub_meta = load_submissions_from_zip(
                        sub_zf,
                        sub_index,
                        reader,
                        cik,
                        allowed_forms=allowed_forms,
                        acceptance_upper=bound,
                        max_history_pages=max_history_pages_per_cik,
                    )
                except (BulkZipSecurityError, BulkZipBombError):
                    raise
                except (SchemaMismatchError, ResourceLimitError, ValueError) as exc:
                    outcomes.append(
                        SecAdrRatioCikOutcome(
                            cik=cik,
                            status="FAILED",
                            latest_status="FAILED",
                            error_type=type(exc).__name__,
                            error_message=sanitize_error_message(exc, sensitive_values=sensitive),
                        )
                    )
                    continue

                matching = [
                    f
                    for f in sub_meta.filings.values()
                    if (start_year is None or f.report_date.year >= start_year)
                    and (end_year is None or f.report_date.year <= end_year)
                ]
                matching.sort(key=lambda f: (f.accepted_at, f.accession_number))
                if not matching and norm_ciks is None:
                    continue
                cik_records: list[SecAdrRatioRecord] = []
                for filing in matching:
                    rec = process_adr_filing(
                        cik=cik,
                        symbols=sub_meta.symbols,
                        filing=filing,
                        http_client=http_client,
                        rate_limiter=rate_limiter,
                        http_shares_limiter=http_shares_limiter,
                        cache_root=cache_root,
                        snapshot_store=snapshot_store,
                        max_document_bytes=max_document_bytes,
                        sensitive_values=sensitive,
                        utc_now=utc_now,
                        replay_snapshots=replay_snapshots,
                        offline=offline,
                    )
                    cik_records.append(rec)
                    records.append(rec)
                outcomes.append(
                    summarize_adr_cik_outcome(
                        cik, sub_meta.entity_name, sub_meta.symbols, cik_records
                    )
                )
    except zipfile.BadZipFile as exc:
        raise SchemaMismatchError("invalid SEC submissions ZIP archive") from exc

    outcomes.sort(key=lambda o: o.cik)
    filters = {
        "ciks": list(norm_ciks) if norm_ciks is not None else None,
        "all_fpi": all_fpi,
        "forms": sorted(allowed_forms),
        "include_amendments": include_amendments,
        "start_year": start_year,
        "end_year": end_year,
        "acceptance_upper": bound.isoformat() if bound is not None else None,
    }
    return SecAdrRatioBuildResult(
        table=SecAdrRatioTable.from_records(records),
        outcomes=tuple(outcomes),
        submissions_archive=sub_prov,
        filters=filters,
    )


def build_adr_ratios_dataset(
    submissions_zip: str | Path,
    output_dir: str | Path,
    http_client: SecHttpClient | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """One-shot fetch, immutable Parquet write, and validation for SEC ADR ratios."""
    result = fetch_sec_adr_ratios_from_submissions_zip(submissions_zip, http_client, **kwargs)
    write_adr_ratios_dataset(output_dir, result)
    return validate_adr_ratios_dataset(output_dir)


__all__ = [
    "ADR_RATIOS_DATASET_SCHEMA",
    "ADR_RATIOS_WRITER_PROFILE",
    "DEFAULT_ADR_FORMS",
    "SecAdrRatioBuildResult",
    "SecAdrRatioCikOutcome",
    "SecAdrRatioParseResult",
    "SecAdrRatioRecord",
    "SecAdrRatioResolution",
    "SecAdrRatioStatus",
    "SecAdrRatioTable",
    "build_adr_ratios_dataset",
    "extract_clean_filing_text",
    "fetch_sec_adr_ratios_from_submissions_zip",
    "load_adr_ratio_table",
    "parse_sec_adr_ratio_from_document",
    "validate_adr_ratios_dataset",
    "write_adr_ratios_dataset",
]

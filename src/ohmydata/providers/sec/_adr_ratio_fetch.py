"""Per-filing SEC document fetch, resume caching, and CIK summary helpers for ADR ratios."""

from __future__ import annotations

import http.client
import json
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from ...core.errors import SnapshotIntegrityError
from ...core.snapshot import SnapshotMode, SnapshotStore
from ...core.specs import RequestSpec
from ._adr_ratio_http import _fetch_filing_bytes, fetch_filing_document
from ._adr_ratio_models import SecAdrRatioCikOutcome, SecAdrRatioRecord
from ._adr_ratio_parser import (
    ADR_RATIO_PARSER_VERSION,
    SecAdrRatioStatus,
    parse_sec_adr_ratio_from_document,
)
from ._companyfacts_models import SecCompanyFactsFiling
from ._financials_sync_models import sanitize_error_message
from ._financials_sync_state import SecRateLimiter
from .adr_metadata import SecShareBasis
from .batch import atomic_json
from .errors import (
    PermanentProviderError,
    ResourceLimitError,
    SchemaMismatchError,
    TransientProviderError,
)
from .http import SecHttpClient

_CACHEABLE_STATUSES = frozenset(
    {
        SecAdrRatioStatus.RESOLVED,
        SecAdrRatioStatus.DIRECT_ORDINARY,
        SecAdrRatioStatus.AMBIGUOUS,
        SecAdrRatioStatus.UNKNOWN,
    }
)


_ADR_DOCUMENT_SERIALIZATION = "sec-filing-document-bytes-v1"
_ADR_COVER_PREFIX_SERIALIZATION = "sec-filing-cover-prefix-bytes-v1"
_ADR_SERIALIZATION_COVER_ONLY: dict[str, bool] = {
    _ADR_DOCUMENT_SERIALIZATION: False,
    _ADR_COVER_PREFIX_SERIALIZATION: True,
}


def _cache_file(cache_dir: Path, cik: str, accession_number: str) -> Path:
    return cache_dir / f"cik={cik}" / f"{accession_number}.json"


def _load_cached_record(
    cache_dir: Path, cik: str, filing: SecCompanyFactsFiling
) -> SecAdrRatioRecord | None:
    path = _cache_file(cache_dir, cik, filing.accession_number)
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if type(payload) is not dict or payload.get("parser_version") != ADR_RATIO_PARSER_VERSION:
        return None
    try:
        rec = SecAdrRatioRecord.from_payload(payload)
    except (ValueError, KeyError, TypeError):
        return None
    if (
        rec.cik != cik
        or rec.accession_number != filing.accession_number
        or rec.form.strip().upper() != filing.form.strip().upper()
        or rec.accepted_at != filing.accepted_at
    ):
        return None
    if rec.status not in _CACHEABLE_STATUSES:
        return None
    return rec


def _save_cached_record(cache_dir: Path, record: SecAdrRatioRecord) -> None:
    if record.status not in _CACHEABLE_STATUSES:
        return
    path = _cache_file(cache_dir, record.cik, record.accession_number)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = record.to_payload()
    payload["parser_version"] = ADR_RATIO_PARSER_VERSION
    atomic_json(path, payload)


def _adr_snapshot_spec(cik: str, accession: str, document: str) -> RequestSpec:
    return RequestSpec(
        "sec",
        "edgar_adr_filing",
        {"cik": cik, "accession": accession, "document": document},
    )


def _fetch_failed_record(
    *,
    cik: str,
    symbols: tuple[str, ...],
    filing: SecCompanyFactsFiling,
    verified_at: datetime,
    error_type: str,
    error_message: str,
) -> SecAdrRatioRecord:
    filing_date = filing.filing_date or filing.accepted_at.date()
    return SecAdrRatioRecord(
        cik=cik,
        symbols=symbols,
        form=filing.form,
        accession_number=filing.accession_number,
        filing_date=filing_date,
        period_end=filing.report_date,
        accepted_at=filing.accepted_at,
        primary_document=filing.primary_document,
        document_url=filing.filing_url,
        status=SecAdrRatioStatus.FETCH_FAILED,
        ordinary_shares_per_adr=None,
        share_basis=SecShareBasis.UNKNOWN,
        ratio_source=None,
        verified_at=verified_at,
        error_type=error_type,
        error_message=error_message,
    )


def _replay_adr_snapshot(
    snapshot_store: SnapshotStore,
    *,
    cik: str,
    filing: SecCompanyFactsFiling,
    max_document_bytes: int,
) -> tuple[bytes, bool] | None:
    if filing.primary_document is None:
        return None
    spec = _adr_snapshot_spec(cik, filing.accession_number, filing.primary_document)
    refs = snapshot_store.list_snapshots(spec)
    if not refs:
        return None
    for ref in refs:
        if ref.serialization_identifier not in _ADR_SERIALIZATION_COVER_ONLY:
            raise SnapshotIntegrityError(
                f"unsupported SEC ADR snapshot serialization: {ref.serialization_identifier}"
            )
    winner = refs[-1]
    replayed = snapshot_store.replay(
        winner,
        expected=spec,
        max_payload_bytes=max_document_bytes,
    )
    return replayed.payload, _ADR_SERIALIZATION_COVER_ONLY[winner.serialization_identifier]


def process_adr_filing(
    *,
    cik: str,
    symbols: tuple[str, ...],
    filing: SecCompanyFactsFiling,
    http_client: SecHttpClient | None,
    rate_limiter: SecRateLimiter | None,
    http_shares_limiter: bool,
    cache_root: Path | None,
    snapshot_store: SnapshotStore | None,
    max_document_bytes: int,
    sensitive_values: tuple[str, ...],
    utc_now: Callable[[], datetime],
    replay_snapshots: bool = True,
    offline: bool = False,
) -> SecAdrRatioRecord:
    """Fetch (or replay from cache/snapshot) and parse one SEC FPI filing for its ADR ratio."""
    if type(replay_snapshots) is not bool:
        raise TypeError("replay_snapshots must be a bool")
    if type(offline) is not bool:
        raise TypeError("offline must be a bool")
    if offline and not replay_snapshots:
        raise ValueError("replay_snapshots cannot be False in offline mode")
    if not offline and http_client is None:
        raise ValueError("http_client is required unless offline=True")

    if cache_root is not None:
        cached = _load_cached_record(cache_root, cik, filing)
        if cached is not None:
            return cached

    filing_date = filing.filing_date or filing.accepted_at.date()
    if filing.filing_url is None or filing.primary_document is None:
        return _fetch_failed_record(
            cik=cik,
            symbols=symbols,
            filing=filing,
            verified_at=utc_now(),
            error_type="MissingPrimaryDocument",
            error_message="submissions entry missing primaryDocument",
        )

    replayed: tuple[bytes, bool] | None = None
    if snapshot_store is not None and replay_snapshots:
        replayed = _replay_adr_snapshot(
            snapshot_store,
            cik=cik,
            filing=filing,
            max_document_bytes=max_document_bytes,
        )

    if replayed is not None:
        body, is_cover_prefix = replayed
        from_snapshot = True
    elif offline:
        return _fetch_failed_record(
            cik=cik,
            symbols=symbols,
            filing=filing,
            verified_at=utc_now(),
            error_type="MissingSnapshot",
            error_message="local snapshot not found in offline mode",
        )
    else:
        assert http_client is not None
        try:
            if rate_limiter is not None and not http_shares_limiter:
                rate_limiter.acquire()
            body, is_cover_prefix = _fetch_filing_bytes(
                http_client,
                filing.filing_url,
                filing.primary_document,
                max_document_bytes,
                rate_limiter=rate_limiter,
                http_shares_limiter=http_shares_limiter,
            )
        except (
            TransientProviderError,
            PermanentProviderError,
            ResourceLimitError,
            SchemaMismatchError,
            ValueError,
            TimeoutError,
            ConnectionError,
            OSError,
            http.client.HTTPException,
        ) as exc:
            return _fetch_failed_record(
                cik=cik,
                symbols=symbols,
                filing=filing,
                verified_at=utc_now(),
                error_type=type(exc).__name__,
                error_message=sanitize_error_message(exc, sensitive_values=sensitive_values),
            )
        from_snapshot = False

    verified_at = utc_now()
    parsed = parse_sec_adr_ratio_from_document(body, form=filing.form, cover_only=is_cover_prefix)
    if is_cover_prefix and parsed.status not in {
        SecAdrRatioStatus.RESOLVED,
        SecAdrRatioStatus.DIRECT_ORDINARY,
    }:
        return _fetch_failed_record(
            cik=cik,
            symbols=symbols,
            filing=filing,
            verified_at=verified_at,
            error_type="ResourceLimitError",
            error_message="SEC ADR document exceeds byte limit before resolving cover ratio",
        )
    if snapshot_store is not None and not from_snapshot:
        snapshot_mode = (
            _ADR_COVER_PREFIX_SERIALIZATION if is_cover_prefix else _ADR_DOCUMENT_SERIALIZATION
        )
        snapshot_store.observe(
            _adr_snapshot_spec(cik, filing.accession_number, filing.primary_document),
            body,
            verified_at,
            snapshot_mode,
            SnapshotMode.APPEND,
        )
    record = SecAdrRatioRecord(
        cik=cik,
        symbols=symbols,
        form=filing.form,
        accession_number=filing.accession_number,
        filing_date=filing_date,
        period_end=filing.report_date,
        accepted_at=filing.accepted_at,
        primary_document=filing.primary_document,
        document_url=filing.filing_url,
        status=parsed.status,
        ordinary_shares_per_adr=parsed.ordinary_shares_per_adr,
        share_basis=parsed.share_basis,
        ratio_source=parsed.ratio_source,
        matched_snippet=parsed.matched_snippet,
        candidate_ratios=parsed.candidate_ratios,
        verified_at=verified_at,
    )
    if cache_root is not None:
        _save_cached_record(cache_root, record)
    return record


def summarize_adr_cik_outcome(
    cik: str,
    entity_name: str | None,
    symbols: tuple[str, ...],
    cik_records: list[SecAdrRatioRecord],
) -> SecAdrRatioCikOutcome:
    """Summarize per-CIK coverage and failure metrics across parsed filings."""
    if not cik_records:
        return SecAdrRatioCikOutcome(
            cik=cik,
            status="EMPTY",
            entity_name=entity_name,
            symbols=symbols,
        )
    res_c = sum(1 for r in cik_records if r.status is SecAdrRatioStatus.RESOLVED)
    dir_c = sum(1 for r in cik_records if r.status is SecAdrRatioStatus.DIRECT_ORDINARY)
    amb_c = sum(1 for r in cik_records if r.status is SecAdrRatioStatus.AMBIGUOUS)
    unk_c = sum(1 for r in cik_records if r.status is SecAdrRatioStatus.UNKNOWN)
    fail_c = sum(1 for r in cik_records if r.status is SecAdrRatioStatus.FETCH_FAILED)
    latest = cik_records[-1]
    if fail_c > 0 and (res_c + dir_c) == 0:
        outcome_status = "FAILED"
    elif (res_c + dir_c) > 0 and (amb_c + unk_c + fail_c) == 0:
        outcome_status = "RESOLVED"
    elif (res_c + dir_c) > 0:
        outcome_status = "PARTIAL"
    else:
        outcome_status = "UNRESOLVED"
    return SecAdrRatioCikOutcome(
        cik=cik,
        status=outcome_status,
        entity_name=entity_name,
        symbols=symbols,
        filings_discovered=len(cik_records),
        resolved_count=res_c,
        direct_ordinary_count=dir_c,
        ambiguous_count=amb_c,
        unknown_count=unk_c,
        failed_count=fail_c,
        latest_status=latest.status.value,
        latest_ratio=latest.ordinary_shares_per_adr,
        error_type=latest.error_type,
        error_message=latest.error_message,
    )


__all__ = ["fetch_filing_document", "process_adr_filing", "summarize_adr_cik_outcome"]

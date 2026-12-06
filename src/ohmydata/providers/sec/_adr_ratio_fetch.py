"""Per-filing SEC document fetch, resume caching, and CIK summary helpers for ADR ratios."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from ...core.snapshot import SnapshotMode, SnapshotStore
from ...core.specs import RequestSpec
from ._adr_ratio_models import SecAdrRatioCikOutcome, SecAdrRatioRecord
from ._adr_ratio_parser import SecAdrRatioStatus, parse_sec_adr_ratio_from_document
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
from .http import SecHttpClient, validate_sec_url

_CACHEABLE_STATUSES = frozenset(
    {
        SecAdrRatioStatus.RESOLVED,
        SecAdrRatioStatus.DIRECT_ORDINARY,
        SecAdrRatioStatus.AMBIGUOUS,
        SecAdrRatioStatus.UNKNOWN,
    }
)


def _exact_sec_url(expected: str, actual: str) -> str:
    if validate_sec_url(actual) != validate_sec_url(expected):
        raise PermanentProviderError("SEC filing redirect changed URL")
    return actual


def fetch_filing_document(
    client: SecHttpClient,
    url: str,
    primary_document: str,
    max_bytes: int,
) -> bytes:
    accept = "text/plain" if primary_document.lower().endswith(".txt") else "text/html"
    response = client.open(
        url,
        accept=accept,
        max_bytes=max_bytes,
        redirect_validator=lambda actual: _exact_sec_url(url, actual),
    )
    try:
        _exact_sec_url(url, response.url)
        try:
            body = response.body.read()
        except (TimeoutError, ConnectionError, OSError) as exc:
            raise TransientProviderError("SEC ADR document read failed") from exc
    finally:
        response.body.close()
    if type(body) is not bytes or not 0 < len(body) <= max_bytes:
        raise ResourceLimitError("SEC ADR document exceeds byte limit")
    return body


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
        rec = SecAdrRatioRecord.from_payload(payload)
    except (OSError, ValueError, KeyError, TypeError):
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
    atomic_json(path, record.to_payload())


def process_adr_filing(
    *,
    cik: str,
    symbols: tuple[str, ...],
    filing: SecCompanyFactsFiling,
    http_client: SecHttpClient,
    rate_limiter: SecRateLimiter | None,
    http_shares_limiter: bool,
    cache_root: Path | None,
    snapshot_store: SnapshotStore | None,
    max_document_bytes: int,
    sensitive_values: tuple[str, ...],
    utc_now: Callable[[], datetime],
) -> SecAdrRatioRecord:
    """Fetch (or replay from cache) and parse one SEC FPI filing for its ADR ratio."""
    if cache_root is not None:
        cached = _load_cached_record(cache_root, cik, filing)
        if cached is not None:
            return cached

    filing_date = filing.filing_date or filing.accepted_at.date()
    if filing.filing_url is None or filing.primary_document is None:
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
            verified_at=utc_now(),
            error_type="MissingPrimaryDocument",
            error_message="submissions entry missing primaryDocument",
        )

    try:
        if rate_limiter is not None and not http_shares_limiter:
            rate_limiter.acquire()
        body = fetch_filing_document(
            http_client, filing.filing_url, filing.primary_document, max_document_bytes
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
    ) as exc:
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
            verified_at=utc_now(),
            error_type=type(exc).__name__,
            error_message=sanitize_error_message(exc, sensitive_values=sensitive_values),
        )

    verified_at = utc_now()
    if snapshot_store is not None:
        snapshot_store.observe(
            RequestSpec(
                "sec",
                "edgar_adr_filing",
                {
                    "cik": cik,
                    "accession": filing.accession_number,
                    "document": filing.primary_document,
                },
            ),
            body,
            verified_at,
            "sec-filing-document-bytes-v1",
            SnapshotMode.APPEND,
        )
    parsed = parse_sec_adr_ratio_from_document(body, form=filing.form)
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

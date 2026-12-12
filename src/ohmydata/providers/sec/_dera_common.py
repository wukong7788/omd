"""Shared SEC DERA Bulk ZIP safety, SnapshotStore replay, HTTP, and outcome primitives."""

from __future__ import annotations

import http.client
import io
import zipfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from ...core.errors import SnapshotIntegrityError
from ...core.snapshot import SnapshotMode, SnapshotObservationRef, SnapshotRef, SnapshotStore
from ...core.specs import RequestSpec
from ._bulk_zip_io import (
    BulkZipBombError,
    BulkZipSecurityError,
    validate_zip_archive_safety,
)
from ._financials_sync_models import sanitize_error_message
from ._financials_sync_state import SecRateLimiter
from .errors import (
    CoverageError,
    EmptyResponseError,
    PermanentProviderError,
    SchemaMismatchError,
    TransientProviderError,
)
from .http import SecHttpClient

DEFAULT_DERA_MAX_ZIP_MEMBERS = 64
DEFAULT_DERA_MAX_ENTRY_BYTES = 1 * 1024**3
DEFAULT_DERA_MAX_TOTAL_BYTES = 2 * 1024**3
DEFAULT_DERA_MAX_RATIO = 250
DEFAULT_DERA_MAX_DOWNLOAD_BYTES = 512 * 1024**2
DEFAULT_DERA_MAX_SELECTED_ROWS = 10_000_000
DEFAULT_DERA_MAX_OUTPUT_BYTES = 4 * 1024**3

_CHUNK_BYTES = 65_536

_TRANSIENT_ERRORS: tuple[type[Exception], ...] = (
    TransientProviderError,
    TimeoutError,
    ConnectionError,
)

DERA_BATCH_HANDLED_ERRORS: tuple[type[Exception], ...] = (
    TransientProviderError,
    PermanentProviderError,
    CoverageError,
    EmptyResponseError,
    SchemaMismatchError,
    TimeoutError,
    ConnectionError,
    OSError,
    ValueError,
    TypeError,
)


class SecDeraOutcomeStatus(StrEnum):
    """Explicit per-period ingestion/build outcome classification."""

    SYNCED = "SYNCED"
    EMPTY = "EMPTY"
    MISSING = "MISSING"
    TRANSIENT_FAILURE = "TRANSIENT_FAILURE"
    PERMANENT_FAILURE = "PERMANENT_FAILURE"


@dataclass(frozen=True)
class SecDeraZipLimits:
    """Bounded ZIP and download resource limits."""

    max_members: int = DEFAULT_DERA_MAX_ZIP_MEMBERS
    max_entry_bytes: int = DEFAULT_DERA_MAX_ENTRY_BYTES
    max_total_bytes: int = DEFAULT_DERA_MAX_TOTAL_BYTES
    max_ratio: int = DEFAULT_DERA_MAX_RATIO
    max_download_bytes: int = DEFAULT_DERA_MAX_DOWNLOAD_BYTES

    def __post_init__(self) -> None:
        for name in (
            "max_members",
            "max_entry_bytes",
            "max_total_bytes",
            "max_ratio",
            "max_download_bytes",
        ):
            val = getattr(self, name)
            if type(val) is not int or val <= 0:
                raise ValueError(f"{name} must be a positive integer")
        if self.max_entry_bytes > self.max_total_bytes:
            raise ValueError("max_entry_bytes must be <= max_total_bytes")


@dataclass(frozen=True)
class SecDeraPeriodOutcome:
    """Outcome record for one SEC DERA bulk period."""

    period_key: str
    status: SecDeraOutcomeStatus
    source_url: str
    snapshot_identity: str | None = None
    response_sha256: str | None = None
    partition_identity: str | None = None
    row_counts: dict[str, int] = field(default_factory=dict)
    error_type: str | None = None
    error_message: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "period_key": self.period_key,
            "status": self.status.value,
            "source_url": self.source_url,
            "snapshot_identity": self.snapshot_identity,
            "response_sha256": self.response_sha256,
            "partition_identity": self.partition_identity,
            "row_counts": dict(self.row_counts),
            "error_type": self.error_type,
            "error_message": self.error_message,
        }


def classify_dera_failure(
    exc: BaseException,
    *,
    sensitive_values: tuple[str, ...] = (),
) -> tuple[SecDeraOutcomeStatus, str, str]:
    """Classify an exception into MISSING, TRANSIENT_FAILURE, or PERMANENT_FAILURE."""
    err_type = type(exc).__name__
    err_msg = sanitize_error_message(exc, sensitive_values=sensitive_values)
    if isinstance(exc, CoverageError):
        return SecDeraOutcomeStatus.MISSING, err_type, err_msg
    if isinstance(exc, _TRANSIENT_ERRORS):
        return SecDeraOutcomeStatus.TRANSIENT_FAILURE, err_type, err_msg
    return SecDeraOutcomeStatus.PERMANENT_FAILURE, err_type, err_msg


def validate_dera_zip_bytes(
    payload: bytes,
    *,
    required_members: tuple[str, ...],
    limits: SecDeraZipLimits,
) -> dict[str, str]:
    """Validate SEC DERA ZIP structural safety, bomb guards, and required members."""
    if type(payload) is not bytes:
        raise TypeError("payload must be bytes")
    if len(payload) > limits.max_download_bytes:
        raise BulkZipBombError("SEC DERA ZIP compressed payload exceeds download limit")
    try:
        with zipfile.ZipFile(io.BytesIO(payload), "r") as zf:
            infos = validate_zip_archive_safety(zf, max_members=limits.max_members)
            by_stem: dict[str, str] = {}
            total_declared = 0
            for name, info in infos.items():
                mode = (info.external_attr >> 16) & 0xFFFF
                if (
                    info.is_dir()
                    or (mode and (mode & 0o170000) not in {0, 0o100000})
                    or (info.flag_bits & 1)
                    or info.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}
                ):
                    raise BulkZipSecurityError(f"unsafe ZIP member attributes: {name!r}")
                if info.file_size > limits.max_entry_bytes:
                    raise BulkZipBombError(
                        f"ZIP member {name!r} declared size exceeds max_entry_bytes"
                    )
                if (
                    info.compress_size > 0
                    and (info.file_size / info.compress_size) > limits.max_ratio
                ):
                    raise BulkZipBombError(
                        f"ZIP member {name!r} compression ratio exceeds max_ratio"
                    )
                if info.compress_size == 0 and info.file_size > 0:
                    raise BulkZipBombError(
                        f"ZIP member {name!r} reports zero compressed size for non-empty payload"
                    )
                total_declared += info.file_size
                if total_declared > limits.max_total_bytes:
                    raise BulkZipBombError(
                        "ZIP archive total declared size exceeds max_total_bytes"
                    )
                base = name.rsplit("/", 1)[-1]
                stem = base.rsplit(".", 1)[0].upper()
                if stem in by_stem:
                    raise BulkZipSecurityError(f"duplicate ZIP member stem: {stem!r}")
                by_stem[stem] = name
    except zipfile.BadZipFile as exc:
        raise SchemaMismatchError("invalid SEC DERA ZIP archive") from exc

    missing = [m for m in required_members if m.upper() not in by_stem]
    if missing:
        raise SchemaMismatchError(f"required SEC DERA archive member(s) missing: {missing}")
    return by_stem


def store_dera_zip_snapshot(
    store: SnapshotStore,
    spec: RequestSpec,
    payload: bytes,
    observed_at: datetime,
    serialization: str,
    *,
    required_members: tuple[str, ...],
    limits: SecDeraZipLimits,
) -> SnapshotObservationRef:
    """Validate DERA ZIP bytes and persist an immutable APPEND snapshot + observation."""
    validate_dera_zip_bytes(payload, required_members=required_members, limits=limits)
    return store.observe(spec, payload, observed_at, serialization, SnapshotMode.APPEND)


def replay_dera_zip_snapshot(
    store: SnapshotStore,
    spec: RequestSpec,
    *,
    serialization: str,
    required_members: tuple[str, ...],
    limits: SecDeraZipLimits,
) -> tuple[bytes, dict[str, Any], SnapshotRef]:
    """Lookup and replay-verify the deterministic latest snapshot for a DERA period."""
    ref = store.latest_snapshot(spec, serialization=serialization, mode=SnapshotMode.APPEND)
    if ref is None:
        raise CoverageError(
            f"local snapshot missing for {spec.endpoint} ({spec.effective_parameters})"
        )
    replayed = store.replay(ref, expected=spec, max_payload_bytes=limits.max_download_bytes)
    validate_dera_zip_bytes(replayed.payload, required_members=required_members, limits=limits)
    return replayed.payload, replayed.manifest, ref


def fetch_dera_zip_bytes(
    client: SecHttpClient,
    source_urls: tuple[str, ...],
    *,
    limits: SecDeraZipLimits,
    rate_limiter: SecRateLimiter | None = None,
) -> tuple[bytes, str]:
    """Download bounded ZIP bytes from SEC DERA, trying fallback official URLs only on 404."""
    if not source_urls:
        raise ValueError("source_urls cannot be empty")
    http_shares_limiter = (
        rate_limiter is not None
        and type(client) is SecHttpClient
        and getattr(client, "_limiter", None) is rate_limiter
    )
    last_404: PermanentProviderError | None = None
    for idx, url in enumerate(source_urls):
        if rate_limiter is not None and not http_shares_limiter:
            rate_limiter.acquire()
        try:
            response = client.open(
                url,
                accept="application/zip",
                max_bytes=limits.max_download_bytes,
            )
            chunks: list[bytes] = []
            try:
                while True:
                    chunk = response.body.read(_CHUNK_BYTES)
                    if not chunk:
                        break
                    chunks.append(chunk)
            finally:
                response.body.close()
            return b"".join(chunks), url
        except PermanentProviderError as exc:
            if "HTTP status 404" in str(exc) and idx + 1 < len(source_urls):
                last_404 = exc
                continue
            raise
        except http.client.HTTPException as exc:
            raise TransientProviderError("SEC DERA ZIP stream error") from exc
    assert last_404 is not None
    raise last_404


def resolve_snapshot_observation_time(
    store: SnapshotStore,
    ref: SnapshotRef,
    manifest: dict[str, Any],
) -> datetime:
    """Return provider_first_observed_at (conservative earliest observation of exact bytes)."""
    _ = manifest
    obs_at = store.provider_first_observed_at(ref)
    if obs_at.tzinfo is None or obs_at.utcoffset() is None:
        raise SnapshotIntegrityError("snapshot retrieved_at must be timezone-aware")
    return obs_at.astimezone(UTC)


__all__ = [
    "DEFAULT_DERA_MAX_DOWNLOAD_BYTES",
    "DEFAULT_DERA_MAX_ENTRY_BYTES",
    "DEFAULT_DERA_MAX_OUTPUT_BYTES",
    "DEFAULT_DERA_MAX_RATIO",
    "DEFAULT_DERA_MAX_SELECTED_ROWS",
    "DEFAULT_DERA_MAX_TOTAL_BYTES",
    "DEFAULT_DERA_MAX_ZIP_MEMBERS",
    "DERA_BATCH_HANDLED_ERRORS",
    "SecDeraOutcomeStatus",
    "SecDeraPeriodOutcome",
    "SecDeraZipLimits",
    "classify_dera_failure",
    "fetch_dera_zip_bytes",
    "replay_dera_zip_snapshot",
    "resolve_snapshot_observation_time",
    "store_dera_zip_snapshot",
    "validate_dera_zip_bytes",
]

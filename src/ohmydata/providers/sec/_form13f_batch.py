"""Batch orchestrator for SEC DERA Form 13F quarterly/windowed bulk ingestion."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ...core.errors import SnapshotIntegrityError
from ...core.snapshot import SnapshotStore
from ._bulk_zip_io import BulkZipBombError, BulkZipSecurityError
from ._dera_common import (
    DEFAULT_DERA_MAX_OUTPUT_BYTES,
    DEFAULT_DERA_MAX_SELECTED_ROWS,
    DERA_BATCH_HANDLED_ERRORS,
    SecDeraOutcomeStatus,
    SecDeraPeriodOutcome,
    SecDeraZipLimits,
    classify_dera_failure,
    fetch_dera_zip_bytes,
    replay_dera_zip_snapshot,
    resolve_snapshot_observation_time,
    store_dera_zip_snapshot,
)
from ._dera_parse import (
    normalize_sec_cik_filter,
    validate_dera_availability_policy,
)
from ._financials_sync_state import SecRateLimiter
from ._form13f_dataset import (
    FORM13F_DATASET_SCHEMA,
    validate_form13f_catalog,
    write_form13f_partition,
)
from ._form13f_extract import REQUIRED_FORM13F_MEMBERS, extract_form13f_from_zip_bytes
from ._form13f_models import (
    DEFAULT_FORM13F_FORMS,
    FORM13F_SNAPSHOT_SERIALIZATION,
    FORM13F_VALUE_DOLLARS_FILING_DATE,
    Form13fPeriod,
    SecForm13fPeriodRequest,
    normalize_form13f_forms,
)
from .batch import canonical_hash, ensure_safe_output_root
from .endpoints import SecEmptyPolicy
from .http import SecHttpClient


class SecForm13fBatch:
    """Offline-capable SEC Form 13F DERA batch orchestrator."""

    def __init__(
        self,
        root: str | Path,
        client: SecHttpClient | None = None,
        *,
        rate_limiter: SecRateLimiter | None = None,
        limits: SecDeraZipLimits | None = None,
        max_selected_rows: int = DEFAULT_DERA_MAX_SELECTED_ROWS,
        max_output_bytes: int = DEFAULT_DERA_MAX_OUTPUT_BYTES,
        utc_now: Callable[[], datetime] | None = None,
    ) -> None:
        if type(max_selected_rows) is not int or max_selected_rows <= 0:
            raise ValueError("max_selected_rows must be a positive integer")
        if type(max_output_bytes) is not int or max_output_bytes <= 0:
            raise ValueError("max_output_bytes must be a positive integer")
        self.root = ensure_safe_output_root(root)
        self.store = SnapshotStore(self.root / "snapshots")
        self.client = client
        self.rate_limiter = rate_limiter
        self.limits = limits or SecDeraZipLimits()
        self.max_selected_rows = max_selected_rows
        self.max_output_bytes = max_output_bytes
        self.utc_now = utc_now or (lambda: datetime.now(UTC))

    def _sensitive(self) -> tuple[str, ...]:
        ua = getattr(self.client, "_ua", None) if self.client is not None else None
        return (ua,) if isinstance(ua, str) and ua else ()

    def plan(
        self,
        periods: Iterable[Form13fPeriod],
        *,
        forms: Iterable[str] = DEFAULT_FORM13F_FORMS,
        ciks: Iterable[str | int] | None = None,
    ) -> dict[str, Any]:
        norm_forms = normalize_form13f_forms(forms)
        p_list = tuple(periods)
        norm_ciks = normalize_sec_cik_filter(ciks)
        return {
            "dataset": "form13f",
            "dataset_schema": FORM13F_DATASET_SCHEMA,
            "value_unit_cutoff_filing_date": FORM13F_VALUE_DOLLARS_FILING_DATE.isoformat(),
            "periods": [
                {
                    "period_key": p.period_key,
                    "window_start": p.window_start.isoformat(),
                    "window_end": p.window_end.isoformat(),
                    "expected_value_unit": (
                        "USD_THOUSANDS"
                        if p.window_end < FORM13F_VALUE_DOLLARS_FILING_DATE
                        else "USD_DOLLARS"
                        if p.window_start >= FORM13F_VALUE_DOLLARS_FILING_DATE
                        else "BY_FILING_DATE"
                    ),
                    "source_url": p.source_url,
                    "fallback_source_urls": list(p.source_urls[1:]),
                }
                for p in p_list
            ],
            "count": len(p_list),
            "forms": list(norm_forms),
            "ciks": list(norm_ciks) if norm_ciks is not None else None,
        }

    def fetch_period(
        self, period: Form13fPeriod, *, refresh: bool = False, offline: bool = False
    ) -> SecDeraPeriodOutcome:
        if type(refresh) is not bool or type(offline) is not bool:
            raise TypeError("refresh and offline must be bool")
        if offline and refresh:
            raise ValueError("offline cannot be combined with refresh")
        req = SecForm13fPeriodRequest(period, utc_now=self.utc_now)
        if not refresh or offline:
            existing = self.store.latest_snapshot(
                req.spec, serialization=FORM13F_SNAPSHOT_SERIALIZATION
            )
            if existing is not None:
                _, _, ref = replay_dera_zip_snapshot(
                    self.store,
                    req.spec,
                    serialization=FORM13F_SNAPSHOT_SERIALIZATION,
                    required_members=REQUIRED_FORM13F_MEMBERS,
                    limits=self.limits,
                )
                return SecDeraPeriodOutcome(
                    period_key=period.period_key,
                    status=SecDeraOutcomeStatus.SYNCED,
                    source_url=req.source_url,
                    snapshot_identity=ref.snapshot_identity,
                    response_sha256=ref.response_sha256,
                )
            if offline:
                return SecDeraPeriodOutcome(
                    period_key=period.period_key,
                    status=SecDeraOutcomeStatus.MISSING,
                    source_url=req.source_url,
                    error_type="CoverageError",
                    error_message=f"local snapshot missing for {period.period_key}",
                )

        if self.client is None:
            raise ValueError("a SecHttpClient is required for live fetch")
        try:
            payload, used_url = fetch_dera_zip_bytes(
                self.client,
                req.source_urls,
                limits=self.limits,
                rate_limiter=self.rate_limiter,
            )
            obs = store_dera_zip_snapshot(
                self.store,
                req.spec,
                payload,
                self.utc_now(),
                FORM13F_SNAPSHOT_SERIALIZATION,
                required_members=REQUIRED_FORM13F_MEMBERS,
                limits=self.limits,
            )
            return SecDeraPeriodOutcome(
                period_key=period.period_key,
                status=SecDeraOutcomeStatus.SYNCED,
                source_url=used_url,
                snapshot_identity=obs.snapshot_identity,
                response_sha256=obs.response_sha256,
            )
        except (SnapshotIntegrityError, BulkZipSecurityError, BulkZipBombError):
            raise
        except DERA_BATCH_HANDLED_ERRORS as exc:
            status, err_type, err_msg = classify_dera_failure(
                exc, sensitive_values=self._sensitive()
            )
            return SecDeraPeriodOutcome(
                period_key=period.period_key,
                status=status,
                source_url=req.source_url,
                error_type=err_type,
                error_message=err_msg,
            )

    def build_period(
        self,
        period: Form13fPeriod,
        *,
        forms: Iterable[str] = DEFAULT_FORM13F_FORMS,
        ciks: Iterable[str | int] | None = None,
        availability_policy: str = "observation-only",
        lag_days: int | None = None,
        empty_policy: SecEmptyPolicy = SecEmptyPolicy.ALLOW_EMPTY,
    ) -> SecDeraPeriodOutcome:
        validate_dera_availability_policy(availability_policy, lag_days)
        req = SecForm13fPeriodRequest(
            period,
            forms=tuple(forms),
            ciks=tuple(str(c) for c in ciks) if ciks is not None else None,
            empty_policy=empty_policy,
            utc_now=self.utc_now,
        )
        try:
            payload, manifest, ref = replay_dera_zip_snapshot(
                self.store,
                req.spec,
                serialization=FORM13F_SNAPSHOT_SERIALIZATION,
                required_members=REQUIRED_FORM13F_MEMBERS,
                limits=self.limits,
            )
            observed_at = resolve_snapshot_observation_time(self.store, ref, manifest)
            result = extract_form13f_from_zip_bytes(
                payload,
                req,
                observed_at=observed_at,
                artifact_sha256=ref.response_sha256,
                snapshot_ref=ref,
                availability_policy=availability_policy,
                lag_days=lag_days,
                limits=self.limits,
                max_selected_rows=self.max_selected_rows,
            )
            filter_hash = canonical_hash(
                {
                    "forms": list(req.forms),
                    "ciks": list(req.ciks) if req.ciks is not None else None,
                }
            )
            part_manifest = write_form13f_partition(
                self.root,
                result,
                artifact_sha256=ref.response_sha256,
                artifact_manifest_sha256=ref.snapshot_identity,
                filter_hash=filter_hash,
                availability_policy=availability_policy,
                lag_days=lag_days,
                max_selected_rows=self.max_selected_rows,
                max_output_bytes=self.max_output_bytes,
            )
            row_counts = dict(part_manifest["row_counts"])
            status = (
                SecDeraOutcomeStatus.EMPTY
                if row_counts.get("submissions", 0) == 0
                else SecDeraOutcomeStatus.SYNCED
            )
            return SecDeraPeriodOutcome(
                period_key=period.period_key,
                status=status,
                source_url=req.source_url,
                snapshot_identity=ref.snapshot_identity,
                response_sha256=ref.response_sha256,
                partition_identity=str(part_manifest["partition_identity"]),
                row_counts=row_counts,
            )
        except (SnapshotIntegrityError, BulkZipSecurityError, BulkZipBombError):
            raise
        except DERA_BATCH_HANDLED_ERRORS as exc:
            status, err_type, err_msg = classify_dera_failure(
                exc, sensitive_values=self._sensitive()
            )
            return SecDeraPeriodOutcome(
                period_key=period.period_key,
                status=status,
                source_url=req.source_url,
                error_type=err_type,
                error_message=err_msg,
            )

    def fetch(
        self,
        periods: Iterable[Form13fPeriod],
        *,
        refresh: bool = False,
        offline: bool = False,
    ) -> list[SecDeraPeriodOutcome]:
        return [self.fetch_period(p, refresh=refresh, offline=offline) for p in periods]

    def build(
        self,
        periods: Iterable[Form13fPeriod],
        *,
        forms: Iterable[str] = DEFAULT_FORM13F_FORMS,
        ciks: Iterable[str | int] | None = None,
        availability_policy: str = "observation-only",
        lag_days: int | None = None,
        empty_policy: SecEmptyPolicy = SecEmptyPolicy.ALLOW_EMPTY,
    ) -> list[SecDeraPeriodOutcome]:
        validate_dera_availability_policy(availability_policy, lag_days)
        norm_forms = normalize_form13f_forms(forms)
        norm_ciks = normalize_sec_cik_filter(ciks)
        return [
            self.build_period(
                p,
                forms=norm_forms,
                ciks=norm_ciks,
                availability_policy=availability_policy,
                lag_days=lag_days,
                empty_policy=empty_policy,
            )
            for p in periods
        ]

    def sync(
        self,
        periods: Iterable[Form13fPeriod],
        *,
        forms: Iterable[str] = DEFAULT_FORM13F_FORMS,
        ciks: Iterable[str | int] | None = None,
        availability_policy: str = "observation-only",
        lag_days: int | None = None,
        empty_policy: SecEmptyPolicy = SecEmptyPolicy.ALLOW_EMPTY,
        refresh: bool = False,
        offline: bool = False,
    ) -> list[SecDeraPeriodOutcome]:
        validate_dera_availability_policy(availability_policy, lag_days)
        norm_forms = normalize_form13f_forms(forms)
        norm_ciks = normalize_sec_cik_filter(ciks)
        if offline and refresh:
            raise ValueError("offline cannot be combined with refresh")
        outcomes: list[SecDeraPeriodOutcome] = []
        for p in periods:
            fetch_out = self.fetch_period(p, refresh=refresh, offline=offline)
            if fetch_out.status is not SecDeraOutcomeStatus.SYNCED:
                outcomes.append(fetch_out)
                continue
            outcomes.append(
                self.build_period(
                    p,
                    forms=norm_forms,
                    ciks=norm_ciks,
                    availability_policy=availability_policy,
                    lag_days=lag_days,
                    empty_policy=empty_policy,
                )
            )
        return outcomes

    def validate(self, periods: Iterable[Form13fPeriod]) -> dict[str, Any]:
        p_list = tuple(periods)
        snapshots_checked = 0
        for p in p_list:
            req = SecForm13fPeriodRequest(p, utc_now=self.utc_now)
            replay_dera_zip_snapshot(
                self.store,
                req.spec,
                serialization=FORM13F_SNAPSHOT_SERIALIZATION,
                required_members=REQUIRED_FORM13F_MEMBERS,
                limits=self.limits,
            )
            snapshots_checked += 1
        partitions_checked = validate_form13f_catalog(
            self.root, tuple(p.period_key for p in p_list)
        )
        return {
            "periods": len(p_list),
            "snapshots_checked": snapshots_checked,
            "partitions_checked": partitions_checked,
        }


__all__ = ["SecForm13fBatch"]

import hashlib
import json
import os
import shutil
import tempfile
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path

from ._snapshot_models import (
    _HEX64,
    SnapshotMode,
    SnapshotObservationRef,
    SnapshotRef,
    SnapshotReplay,
    _ValidatedSnapshot,
    compute_observation_identity,
    compute_snapshot_identity,
    final_snapshot_path,
    observation_parent_path,
    safe_identifier,
)
from ._snapshot_validation import (
    discover_spec_snapshots,
    read_observation,
    read_observations_for_ref,
    read_validated_snapshot,
)
from .errors import SnapshotConflictError, SnapshotIntegrityError
from .specs import RequestSpec


class SnapshotStore:
    def __init__(self, root: Path):
        self.root = Path(os.path.abspath(root))

    def _final_path(
        self,
        provider: str,
        endpoint: str,
        request_identity: str,
        mode: SnapshotMode,
        serialization: str,
        response_sha256: str,
    ) -> Path:
        return final_snapshot_path(
            self.root, provider, endpoint, request_identity, mode, serialization, response_sha256
        )

    def _read_validated(
        self, path: Path, max_payload_bytes: int | None = None
    ) -> _ValidatedSnapshot:
        return read_validated_snapshot(self.root, path, max_payload_bytes)

    @staticmethod
    def _observation_identity(snapshot_identity: str, fetched_at: datetime) -> str:
        return compute_observation_identity(snapshot_identity, fetched_at)

    def _observation_parent(self, ref: SnapshotRef) -> Path:
        return observation_parent_path(self.root, ref)

    def _read_observation(
        self, path: Path, snapshot: SnapshotRef, *, first_observed_at: datetime | None = None
    ) -> SnapshotObservationRef:
        if first_observed_at is None:
            first_observed_at = self.provider_first_observed_at(snapshot)
        return read_observation(self.root, path, snapshot, first_observed_at=first_observed_at)

    def _resolve_existing(self, final: Path, desired: SnapshotRef) -> SnapshotRef:
        winner = self._read_validated(final).ref
        same_request = (winner.provider, winner.endpoint, winner.request_identity, winner.mode) == (
            desired.provider,
            desired.endpoint,
            desired.request_identity,
            desired.mode,
        )
        same_content = (
            winner.response_sha256 == desired.response_sha256
            and winner.serialization_identifier == desired.serialization_identifier
        )
        if same_request and same_content:
            return winner
        if desired.mode is SnapshotMode.FROZEN:
            raise SnapshotConflictError("frozen snapshot conflict")
        raise SnapshotIntegrityError("append snapshot collision")

    def write(
        self,
        spec: RequestSpec,
        payload: bytes,
        retrieved_at: datetime,
        serialization: str,
        mode: SnapshotMode = SnapshotMode.APPEND,
    ) -> SnapshotRef:
        if (
            type(payload) is not bytes
            or type(retrieved_at) is not datetime
            or retrieved_at.tzinfo is None
            or retrieved_at.utcoffset() is None
        ):
            raise TypeError("invalid snapshot input")
        if not safe_identifier(serialization):
            raise ValueError("invalid snapshot input")
        if type(mode) is not SnapshotMode:
            raise TypeError("invalid snapshot mode")
        response_sha = hashlib.sha256(payload).hexdigest()
        final = self._final_path(
            spec.provider, spec.endpoint, spec.request_identity, mode, serialization, response_sha
        )
        desired = SnapshotRef(
            final,
            compute_snapshot_identity(spec.request_identity, response_sha, serialization, mode),
            mode,
            spec.provider,
            spec.endpoint,
            spec.request_identity,
            response_sha,
            serialization,
        )
        if final.exists():
            return self._resolve_existing(final, desired)
        manifest = {
            "manifest_schema_version": 1,
            "provider": spec.provider,
            "endpoint": spec.endpoint,
            "canonical_request": spec.canonical_payload,
            "request_identity": spec.request_identity,
            "response_sha256": response_sha,
            "response_byte_size": len(payload),
            "serialization_identifier": serialization,
            "retrieved_at": retrieved_at.astimezone(UTC).isoformat().replace("+00:00", "Z"),
            "snapshot_identity": desired.snapshot_identity,
            "mode": mode.value,
        }
        final.parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix=".tmp-", dir=final.parent))
        try:
            (tmp / "response.bin").write_bytes(payload)
            (tmp / "manifest.json").write_text(
                json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                encoding="utf-8",
            )
            try:
                os.rename(tmp, final)
            except OSError:
                if final.exists():
                    return self._resolve_existing(final, desired)
                raise
            return self._read_validated(final).ref
        finally:
            if tmp.exists():
                shutil.rmtree(tmp, ignore_errors=True)

    def replay(
        self,
        ref: SnapshotRef,
        expected: RequestSpec | None = None,
        max_payload_bytes: int | None = None,
    ) -> SnapshotReplay:
        validated = self._read_validated(ref.path, max_payload_bytes)
        if validated.ref != ref:
            raise SnapshotIntegrityError("snapshot reference mismatch")
        if expected is not None and (
            validated.ref.request_identity != expected.request_identity
            or validated.replay.manifest["canonical_request"] != expected.canonical_payload
        ):
            raise SnapshotIntegrityError("request mismatch")
        return SnapshotReplay(validated.replay.payload, deepcopy(validated.replay.manifest))

    def list_snapshots(
        self,
        spec: RequestSpec,
        *,
        serialization: str | None = None,
        mode: SnapshotMode | None = None,
    ) -> tuple[SnapshotRef, ...]:
        """List validated snapshots for ``spec``, ordered deterministically oldest to newest."""
        return discover_spec_snapshots(self.root, spec, serialization=serialization, mode=mode)

    def latest_snapshot(
        self,
        spec: RequestSpec,
        *,
        serialization: str | None = None,
        mode: SnapshotMode | None = None,
    ) -> SnapshotRef | None:
        """Return the deterministic latest validated snapshot ref for ``spec``, if present."""
        refs = self.list_snapshots(spec, serialization=serialization, mode=mode)
        return refs[-1] if refs else None

    def replay_latest(
        self,
        spec: RequestSpec,
        *,
        serialization: str | None = None,
        mode: SnapshotMode | None = None,
        max_payload_bytes: int | None = None,
    ) -> SnapshotReplay | None:
        """Verify and replay the deterministic latest snapshot for ``spec``, if present."""
        if max_payload_bytes is not None and (
            type(max_payload_bytes) is not int or max_payload_bytes < 0
        ):
            raise ValueError("invalid payload limit")
        ref = self.latest_snapshot(spec, serialization=serialization, mode=mode)
        if ref is None:
            return None
        return self.replay(ref, expected=spec, max_payload_bytes=max_payload_bytes)

    def provider_first_observed_at(self, snapshot_ref: SnapshotRef) -> datetime:
        validated = self._read_validated(snapshot_ref.path)
        if validated.ref != snapshot_ref:
            raise SnapshotIntegrityError("snapshot reference mismatch")
        value = validated.replay.manifest["retrieved_at"]
        return datetime.fromisoformat(value).astimezone(UTC)

    def observe(
        self,
        spec: RequestSpec,
        payload: bytes,
        snapshot_fetched_at: datetime,
        serialization: str,
        mode: SnapshotMode = SnapshotMode.APPEND,
    ) -> SnapshotObservationRef:
        if (
            type(snapshot_fetched_at) is not datetime
            or snapshot_fetched_at.tzinfo is None
            or snapshot_fetched_at.utcoffset() is None
        ):
            raise TypeError("invalid observation input")
        fetched = snapshot_fetched_at.astimezone(UTC)
        snapshot = self.write(spec, payload, fetched, serialization, mode)
        first = self.provider_first_observed_at(snapshot)
        if fetched < first:
            raise SnapshotIntegrityError("observation timestamp predates first observation")
        identity = self._observation_identity(snapshot.snapshot_identity, fetched)
        final = self._observation_parent(snapshot) / identity / "observation.json"
        if final.exists():
            return self._read_observation(final, snapshot, first_observed_at=first)
        manifest = {
            "observation_schema_version": 1,
            "provider": snapshot.provider,
            "endpoint": snapshot.endpoint,
            "request_identity": snapshot.request_identity,
            "response_sha256": snapshot.response_sha256,
            "serialization_identifier": snapshot.serialization_identifier,
            "snapshot_identity": snapshot.snapshot_identity,
            "fact_version": snapshot.fact_version,
            "mode": snapshot.mode.value,
            "snapshot_fetched_at": fetched.isoformat().replace("+00:00", "Z"),
            "observation_identity": identity,
        }
        self._observation_parent(snapshot).mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix=".tmp-", dir=self._observation_parent(snapshot)))
        try:
            (tmp / "observation.json").write_text(
                json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                encoding="utf-8",
            )
            try:
                os.rename(tmp, final.parent)
            except OSError:
                if final.exists():
                    return self._read_observation(final, snapshot, first_observed_at=first)
                raise
            return self._read_observation(final, snapshot, first_observed_at=first)
        finally:
            if tmp.exists():
                shutil.rmtree(tmp, ignore_errors=True)

    def observations(self, snapshot_ref: SnapshotRef) -> tuple[SnapshotObservationRef, ...]:
        validated = self._read_validated(snapshot_ref.path)
        if validated.ref != snapshot_ref:
            raise SnapshotIntegrityError("snapshot reference mismatch")
        first = datetime.fromisoformat(validated.replay.manifest["retrieved_at"]).astimezone(UTC)
        return read_observations_for_ref(self.root, snapshot_ref, first_observed_at=first)

    def replay_observation(
        self,
        observation_ref: SnapshotObservationRef,
        expected: RequestSpec | None = None,
        max_payload_bytes: int | None = None,
    ) -> SnapshotReplay:
        if type(observation_ref.mode) is not SnapshotMode:
            raise SnapshotIntegrityError("observation reference mismatch")
        if any(
            not safe_identifier(value)
            for value in (
                observation_ref.provider,
                observation_ref.endpoint,
                observation_ref.serialization_identifier,
            )
        ) or any(
            _HEX64.fullmatch(value) is None
            for value in (
                observation_ref.request_identity,
                observation_ref.response_sha256,
                observation_ref.snapshot_identity,
                observation_ref.fact_version,
                observation_ref.observation_identity,
            )
        ):
            raise SnapshotIntegrityError("observation reference mismatch")
        if (
            type(observation_ref.snapshot_fetched_at) is not datetime
            or observation_ref.snapshot_fetched_at.tzinfo is None
            or observation_ref.snapshot_fetched_at.utcoffset() is None
        ):
            raise SnapshotIntegrityError("observation reference mismatch")
        expected_obs = (
            self.root
            / observation_ref.provider
            / observation_ref.endpoint
            / observation_ref.request_identity
            / "observations"
            / observation_ref.snapshot_identity
            / observation_ref.observation_identity
            / "observation.json"
        )
        if Path(os.path.abspath(observation_ref.path)) != expected_obs:
            raise SnapshotIntegrityError("observation path mismatch")
        snapshot_path = self._final_path(
            observation_ref.provider,
            observation_ref.endpoint,
            observation_ref.request_identity,
            observation_ref.mode,
            observation_ref.serialization_identifier,
            observation_ref.response_sha256,
        )
        if not snapshot_path.exists():
            raise SnapshotIntegrityError("linked snapshot missing")
        validated = self._read_validated(snapshot_path, max_payload_bytes)
        snapshot = validated.ref
        validated_obs = self._read_observation(
            observation_ref.path,
            snapshot,
            first_observed_at=datetime.fromisoformat(validated.replay.manifest["retrieved_at"]),
        )
        if validated_obs != observation_ref:
            raise SnapshotIntegrityError("observation reference mismatch")
        return self.replay(snapshot, expected, max_payload_bytes)


__all__ = [
    "SnapshotMode",
    "SnapshotObservationRef",
    "SnapshotRef",
    "SnapshotReplay",
    "SnapshotStore",
]

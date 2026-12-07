"""Validation, integrity checks, and RequestSpec discovery for SnapshotStore."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from ._snapshot_models import (
    _HEX64,
    _MANIFEST_KEYS,
    _OBSERVATION_KEYS,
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
from .errors import SnapshotIntegrityError
from .specs import RequestSpec


def _strict_json_load(raw_text: str) -> Any:
    return json.loads(
        raw_text,
        parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)),
    )


def _validate_manifest_dict(
    root: Path,
    path: Path,
    manifest_raw: Any,
) -> tuple[SnapshotRef, dict[str, Any], datetime]:
    if not isinstance(manifest_raw, dict):
        raise SnapshotIntegrityError("manifest fields mismatch")
    manifest = cast(dict[str, Any], manifest_raw)
    if frozenset(manifest) != _MANIFEST_KEYS:
        raise SnapshotIntegrityError("manifest fields mismatch")
    if (
        type(manifest["manifest_schema_version"]) is not int
        or manifest["manifest_schema_version"] != 1
    ):
        raise SnapshotIntegrityError("manifest schema mismatch")
    provider, endpoint, serialization = (
        manifest["provider"],
        manifest["endpoint"],
        manifest["serialization_identifier"],
    )
    if (
        not safe_identifier(provider)
        or not safe_identifier(endpoint)
        or not safe_identifier(serialization)
    ):
        raise SnapshotIntegrityError("unsafe identifier")
    mode_raw = manifest["mode"]
    if not isinstance(mode_raw, str) or mode_raw not in {m.value for m in SnapshotMode}:
        raise SnapshotIntegrityError("mode mismatch")
    mode = SnapshotMode(mode_raw)
    request_identity = manifest["request_identity"]
    response_sha = manifest["response_sha256"]
    snapshot_identity = manifest["snapshot_identity"]
    if not all(
        isinstance(x, str) and _HEX64.fullmatch(x)
        for x in (request_identity, response_sha, snapshot_identity)
    ):
        raise SnapshotIntegrityError("identity mismatch")
    canonical = manifest["canonical_request"]
    if not isinstance(canonical, dict):
        raise SnapshotIntegrityError("canonical request mismatch")
    canonical_dict = cast(dict[str, Any], canonical)
    if set(canonical_dict) != {"provider", "endpoint", "parameters", "fields"}:
        raise SnapshotIntegrityError("canonical request mismatch")
    if canonical_dict["provider"] != provider or canonical_dict["endpoint"] != endpoint:
        raise SnapshotIntegrityError("canonical request mismatch")
    if not isinstance(canonical_dict["parameters"], dict) or not isinstance(
        canonical_dict["fields"], list
    ):
        raise SnapshotIntegrityError("canonical request mismatch")
    try:
        canonical_bytes = json.dumps(
            canonical_dict, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
    except Exception as exc:
        raise SnapshotIntegrityError("canonical request mismatch") from exc
    if hashlib.sha256(canonical_bytes).hexdigest() != request_identity:
        raise SnapshotIntegrityError("canonical request mismatch")
    if type(manifest["response_byte_size"]) is not int or manifest["response_byte_size"] < 0:
        raise SnapshotIntegrityError("response size mismatch")
    if not isinstance(manifest["retrieved_at"], str):
        raise SnapshotIntegrityError("timestamp mismatch")
    try:
        timestamp = datetime.fromisoformat(manifest["retrieved_at"])
        if timestamp.tzinfo is None or timestamp.utcoffset() != UTC.utcoffset(None):
            raise ValueError
    except Exception as exc:
        raise SnapshotIntegrityError("timestamp mismatch") from exc
    if (
        compute_snapshot_identity(request_identity, response_sha, serialization, mode)
        != snapshot_identity
    ):
        raise SnapshotIntegrityError("snapshot identity mismatch")
    expected_path = final_snapshot_path(
        root, provider, endpoint, request_identity, mode, serialization, response_sha
    )
    if path != expected_path:
        raise SnapshotIntegrityError("snapshot path mismatch")
    ref = SnapshotRef(
        path,
        snapshot_identity,
        mode,
        provider,
        endpoint,
        request_identity,
        response_sha,
        serialization,
    )
    return ref, manifest, timestamp.astimezone(UTC)


def read_manifest_validated(root: Path, path: Path) -> tuple[SnapshotRef, dict[str, Any], datetime]:
    path = Path(os.path.abspath(path))
    try:
        manifest_raw = _strict_json_load((path / "manifest.json").read_text(encoding="utf-8"))
    except Exception as exc:
        raise SnapshotIntegrityError("invalid snapshot files") from exc
    ref, manifest, retrieved_at = _validate_manifest_dict(root, path, manifest_raw)
    response_path = path / "response.bin"
    try:
        if not response_path.is_file():
            raise SnapshotIntegrityError("invalid snapshot files")
        size = response_path.stat().st_size
    except SnapshotIntegrityError:
        raise
    except Exception as exc:
        raise SnapshotIntegrityError("invalid snapshot files") from exc
    if size != manifest["response_byte_size"]:
        raise SnapshotIntegrityError("response size mismatch")
    return ref, manifest, retrieved_at


def read_validated_snapshot(
    root: Path, path: Path, max_payload_bytes: int | None = None
) -> _ValidatedSnapshot:
    path = Path(os.path.abspath(path))
    if max_payload_bytes is not None and (
        type(max_payload_bytes) is not int or max_payload_bytes < 0
    ):
        raise ValueError("invalid payload limit")
    try:
        manifest_raw = _strict_json_load((path / "manifest.json").read_text(encoding="utf-8"))
        with (path / "response.bin").open("rb") as handle:
            payload = (
                handle.read() if max_payload_bytes is None else handle.read(max_payload_bytes + 1)
            )
        if max_payload_bytes is not None and len(payload) > max_payload_bytes:
            raise SnapshotIntegrityError("snapshot payload exceeds limit")
    except SnapshotIntegrityError:
        raise
    except Exception as exc:
        raise SnapshotIntegrityError("invalid snapshot files") from exc
    ref, manifest, _ = _validate_manifest_dict(root, path, manifest_raw)
    if manifest["response_byte_size"] != len(payload):
        raise SnapshotIntegrityError("response size mismatch")
    if hashlib.sha256(payload).hexdigest() != ref.response_sha256:
        raise SnapshotIntegrityError("response hash mismatch")
    return _ValidatedSnapshot(ref, SnapshotReplay(payload, dict(manifest)))


def read_observation(
    root: Path,
    path: Path,
    snapshot: SnapshotRef,
    *,
    first_observed_at: datetime,
) -> SnapshotObservationRef:
    path = Path(os.path.abspath(path))
    if path.is_dir():
        path = path / "observation.json"
    try:
        manifest_raw = _strict_json_load(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise SnapshotIntegrityError("invalid observation files") from exc
    if not isinstance(manifest_raw, dict):
        raise SnapshotIntegrityError("observation manifest fields mismatch")
    manifest = cast(dict[str, Any], manifest_raw)
    if frozenset(manifest) != _OBSERVATION_KEYS:
        raise SnapshotIntegrityError("observation manifest fields mismatch")
    if (
        type(manifest.get("observation_schema_version")) is not int
        or manifest["observation_schema_version"] != 1
    ):
        raise SnapshotIntegrityError("observation schema mismatch")
    if any(
        not isinstance(manifest.get(k), str)
        for k in _OBSERVATION_KEYS - {"observation_schema_version"}
    ):
        raise SnapshotIntegrityError("observation fields mismatch")
    if any(
        manifest[k] != value
        for k, value in {
            "provider": snapshot.provider,
            "endpoint": snapshot.endpoint,
            "request_identity": snapshot.request_identity,
            "response_sha256": snapshot.response_sha256,
            "serialization_identifier": snapshot.serialization_identifier,
            "snapshot_identity": snapshot.snapshot_identity,
            "fact_version": snapshot.fact_version,
            "mode": snapshot.mode.value,
        }.items()
    ):
        raise SnapshotIntegrityError("observation link mismatch")
    fetched_raw = manifest["snapshot_fetched_at"]
    if not fetched_raw.endswith("Z"):
        raise SnapshotIntegrityError("observation timestamp mismatch")
    try:
        fetched = datetime.fromisoformat(fetched_raw)
        if fetched.tzinfo is None or fetched.utcoffset() != UTC.utcoffset(None):
            raise ValueError
    except Exception as exc:
        raise SnapshotIntegrityError("observation timestamp mismatch") from exc
    if fetched < first_observed_at:
        raise SnapshotIntegrityError("observation timestamp predates first observation")
    identity = manifest["observation_identity"]
    if (
        not _HEX64.fullmatch(identity)
        or compute_observation_identity(snapshot.snapshot_identity, fetched) != identity
    ):
        raise SnapshotIntegrityError("observation identity mismatch")
    expected = observation_parent_path(root, snapshot) / identity / "observation.json"
    if path != expected:
        raise SnapshotIntegrityError("observation path mismatch")
    return SnapshotObservationRef(
        path,
        identity,
        snapshot.snapshot_identity,
        snapshot.fact_version,
        snapshot.mode,
        snapshot.provider,
        snapshot.endpoint,
        snapshot.request_identity,
        snapshot.response_sha256,
        snapshot.serialization_identifier,
        fetched,
    )


def read_observations_for_ref(
    root: Path,
    snapshot_ref: SnapshotRef,
    *,
    first_observed_at: datetime,
) -> tuple[SnapshotObservationRef, ...]:
    parent = observation_parent_path(root, snapshot_ref)
    if not parent.exists():
        return ()
    if not parent.is_dir():
        raise SnapshotIntegrityError("observation ledger mismatch")
    refs: list[SnapshotObservationRef] = []
    for child in parent.iterdir():
        if not child.is_dir() or {p.name for p in child.iterdir()} != {"observation.json"}:
            raise SnapshotIntegrityError("observation ledger mismatch")
        refs.append(
            read_observation(
                root, child / "observation.json", snapshot_ref, first_observed_at=first_observed_at
            )
        )
    return tuple(
        sorted(refs, key=lambda item: (item.snapshot_fetched_at, item.observation_identity))
    )


def discover_spec_snapshots(
    root: Path,
    spec: RequestSpec,
    *,
    serialization: str | None = None,
    mode: SnapshotMode | None = None,
) -> tuple[SnapshotRef, ...]:
    if not isinstance(spec, RequestSpec):
        raise TypeError("expected must be a RequestSpec")
    if serialization is not None and not safe_identifier(serialization):
        raise ValueError("invalid serialization filter")
    if mode is not None and type(mode) is not SnapshotMode:
        raise TypeError("invalid snapshot mode")

    req_dir = root / spec.provider / spec.endpoint / spec.request_identity
    if not req_dir.exists():
        return ()
    if not req_dir.is_dir():
        raise SnapshotIntegrityError("snapshot ledger mismatch")

    candidates: list[Path] = []
    for child in req_dir.iterdir():
        if child.is_dir() and child.name.startswith(".tmp-"):
            continue
        if child.name not in {"append", "frozen", "observations"} or not child.is_dir():
            raise SnapshotIntegrityError("snapshot ledger mismatch")

    frozen_dir = req_dir / "frozen"
    if frozen_dir.exists():
        candidates.append(frozen_dir)

    append_dir = req_dir / "append"
    if append_dir.exists():
        for ser_dir in append_dir.iterdir():
            if not ser_dir.is_dir() or _HEX64.fullmatch(ser_dir.name) is None:
                raise SnapshotIntegrityError("snapshot ledger mismatch")
            for resp_dir in ser_dir.iterdir():
                if resp_dir.is_dir() and resp_dir.name.startswith(".tmp-"):
                    continue
                if not resp_dir.is_dir() or _HEX64.fullmatch(resp_dir.name) is None:
                    raise SnapshotIntegrityError("snapshot ledger mismatch")
                candidates.append(resp_dir)

    entries: list[tuple[datetime, datetime, int, str, str, str, SnapshotRef]] = []
    all_identities: set[str] = set()
    for cand_path in candidates:
        ref, manifest, retrieved_at = read_manifest_validated(root, cand_path)
        if (
            ref.request_identity != spec.request_identity
            or manifest["canonical_request"] != spec.canonical_payload
        ):
            raise SnapshotIntegrityError("request mismatch")
        obs_refs = read_observations_for_ref(root, ref, first_observed_at=retrieved_at)
        latest_observed_at = obs_refs[-1].snapshot_fetched_at if obs_refs else retrieved_at
        all_identities.add(ref.snapshot_identity)
        if serialization is not None and ref.serialization_identifier != serialization:
            continue
        if mode is not None and ref.mode is not mode:
            continue
        mode_rank = 0 if ref.mode is SnapshotMode.APPEND else 1
        entries.append(
            (
                latest_observed_at,
                retrieved_at,
                mode_rank,
                ref.serialization_identifier,
                ref.response_sha256,
                ref.snapshot_identity,
                ref,
            )
        )

    obs_root = req_dir / "observations"
    if obs_root.exists():
        for snap_obs_dir in obs_root.iterdir():
            if not snap_obs_dir.is_dir() or _HEX64.fullmatch(snap_obs_dir.name) is None:
                raise SnapshotIntegrityError("observation ledger mismatch")
            if snap_obs_dir.name not in all_identities:
                raise SnapshotIntegrityError("linked snapshot missing")

    entries.sort(key=lambda item: item[:-1])
    return tuple(item[-1] for item in entries)

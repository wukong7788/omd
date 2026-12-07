"""Immutable models and deterministic path helpers for :mod:`ohmydata.core.snapshot`."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import Any

_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_MANIFEST_KEYS = frozenset(
    {
        "manifest_schema_version",
        "provider",
        "endpoint",
        "canonical_request",
        "request_identity",
        "response_sha256",
        "response_byte_size",
        "serialization_identifier",
        "retrieved_at",
        "snapshot_identity",
        "mode",
    }
)
_OBSERVATION_KEYS = frozenset(
    {
        "observation_schema_version",
        "provider",
        "endpoint",
        "request_identity",
        "response_sha256",
        "serialization_identifier",
        "snapshot_identity",
        "fact_version",
        "mode",
        "snapshot_fetched_at",
        "observation_identity",
    }
)


class SnapshotMode(str, Enum):
    APPEND = "append"
    FROZEN = "frozen"


@dataclass(frozen=True)
class SnapshotRef:
    path: Path
    snapshot_identity: str
    mode: SnapshotMode
    provider: str
    endpoint: str
    request_identity: str
    response_sha256: str
    serialization_identifier: str

    @property
    def fact_version(self) -> str:
        payload = {
            "request_identity": self.request_identity,
            "response_sha256": self.response_sha256,
            "serialization_identifier": self.serialization_identifier,
        }
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class SnapshotObservationRef:
    path: Path
    observation_identity: str
    snapshot_identity: str
    fact_version: str
    mode: SnapshotMode
    provider: str
    endpoint: str
    request_identity: str
    response_sha256: str
    serialization_identifier: str
    snapshot_fetched_at: datetime


@dataclass(frozen=True)
class SnapshotReplay:
    payload: bytes
    manifest: dict[str, Any]


@dataclass(frozen=True)
class _ValidatedSnapshot:
    ref: SnapshotRef
    replay: SnapshotReplay


def safe_identifier(value: Any) -> bool:
    return (
        isinstance(value, str)
        and value not in {".", ".."}
        and _IDENTIFIER.fullmatch(value) is not None
    )


def compute_snapshot_identity(
    request_identity: str, response_sha256: str, serialization: str, mode: SnapshotMode
) -> str:
    return hashlib.sha256(
        (request_identity + response_sha256 + serialization + mode.value).encode()
    ).hexdigest()


def compute_observation_identity(snapshot_identity: str, fetched_at: datetime) -> str:
    value = fetched_at.astimezone(UTC).isoformat().replace("+00:00", "Z")
    encoded = json.dumps(
        {"snapshot_fetched_at": value, "snapshot_identity": snapshot_identity},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def final_snapshot_path(
    root: Path,
    provider: str,
    endpoint: str,
    request_identity: str,
    mode: SnapshotMode,
    serialization: str,
    response_sha256: str,
) -> Path:
    base = root / provider / endpoint / request_identity / mode.value
    if mode is SnapshotMode.APPEND:
        return base / hashlib.sha256(serialization.encode("utf-8")).hexdigest() / response_sha256
    return base


def observation_parent_path(root: Path, ref: SnapshotRef) -> Path:
    return (
        root
        / ref.provider
        / ref.endpoint
        / ref.request_identity
        / "observations"
        / ref.snapshot_identity
    )

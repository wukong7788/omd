"""Catalog integrity validator for SEC DERA core Parquet partitions."""

from __future__ import annotations

import json
from pathlib import Path
from typing import cast

from ._dera_parquet import (
    _CATALOG_KEY_FIELDS,
    DERA_CATALOG_SCHEMA,
    DeraTableSpec,
    validate_dera_tables,
)
from .batch import AppendOnlyIndex, canonical_hash, partition_identity
from .errors import CoverageError, SchemaMismatchError, SnapshotIntegrityError


def validate_dera_catalog(
    root: str | Path,
    *,
    dataset_schema: str,
    table_specs: tuple[DeraTableSpec, ...],
    periods: tuple[str, ...],
) -> int:
    """Validate all cataloged and on-disk partitions for ``periods``."""
    root_path = Path(root)
    dataset_root = root_path / "core" / dataset_schema
    catalog_path = dataset_root / "catalog.json"
    requested = set(periods)
    if not catalog_path.exists():
        if any(
            (dataset_root / f"source_period={p}").glob("artifact=*/partition=*") for p in periods
        ):
            raise CoverageError(f"core catalog missing for {dataset_schema}")
        return 0

    entries = AppendOnlyIndex(catalog_path, DERA_CATALOG_SCHEMA).read()["entries"]
    allowed_keys = set(_CATALOG_KEY_FIELDS) | {
        "partition_identity",
        "partition_path",
        "manifest_hash",
        "file_hashes",
    }
    indexed: set[Path] = set()
    checked = 0
    for entry_obj in cast(list[object], entries):
        entry = cast(dict[str, object], entry_obj)
        if set(entry) != allowed_keys:
            raise SchemaMismatchError("invalid DERA core catalog entry keys")
        if str(entry.get("source_period")) not in requested:
            continue
        rel = Path(str(entry.get("partition_path", "")))
        if rel.is_absolute() or ".." in rel.parts:
            raise CoverageError("catalog partition path escapes root")
        target = (root_path / rel).resolve()
        if root_path.resolve() not in target.parents or not target.is_dir():
            raise CoverageError("catalog partition path escapes root")
        manifest_file = target / "manifest.json"
        if not manifest_file.is_file():
            raise SnapshotIntegrityError("missing partition manifest.json")
        try:
            manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SnapshotIntegrityError("corrupt partition manifest.json") from exc
        if not isinstance(manifest, dict):
            raise SnapshotIntegrityError("invalid partition manifest.json")
        expected_rel = Path(
            f"core/{dataset_schema}"
            f"/source_period={manifest.get('source_period')}"
            f"/artifact={manifest.get('artifact_sha256')}"
            f"/partition={manifest.get('partition_identity')}"
        )
        if rel != expected_rel:
            raise CoverageError("noncanonical catalog partition path")
        if canonical_hash(manifest) != entry.get("manifest_hash") or manifest.get(
            "partition_identity"
        ) != entry.get("partition_identity"):
            raise SnapshotIntegrityError("catalog manifest mismatch")
        for key, manifest_key in (
            ("dataset_schema_version", "dataset_schema"),
            ("writer_profile_version", "writer_profile"),
        ):
            if entry.get(key) != manifest.get(manifest_key):
                raise SnapshotIntegrityError("catalog dimension mismatch")
        for key in (
            "source_period",
            "artifact_sha256",
            "artifact_manifest_sha256",
            "filter_hash",
            "parser_version",
            "availability_policy",
            "lag_days",
            "pyarrow_version",
        ):
            if entry.get(key) != manifest.get(key):
                raise SnapshotIntegrityError("catalog dimension mismatch")
        recomputed_id = partition_identity(
            source_period=manifest.get("source_period"),
            artifact_sha256=manifest.get("artifact_sha256"),
            artifact_manifest_sha256=manifest.get("artifact_manifest_sha256"),
            filter_hash=manifest.get("filter_hash"),
            parser_version=manifest.get("parser_version"),
            dataset_schema_version=manifest.get("dataset_schema"),
            availability_policy=manifest.get("availability_policy"),
            lag_days=manifest.get("lag_days"),
            writer_profile_version=manifest.get("writer_profile"),
            pyarrow_version=manifest.get("pyarrow_version"),
        )
        if recomputed_id != manifest.get("partition_identity"):
            raise SnapshotIntegrityError("partition identity mismatch")
        reread = validate_dera_tables(target, table_specs, dataset_schema=dataset_schema)
        if reread["files"] != entry.get("file_hashes"):
            raise SnapshotIntegrityError("catalog file hash mismatch")
        indexed.add(target)
        checked += 1

    disk = {
        p.resolve()
        for period in periods
        for p in (dataset_root / f"source_period={period}").glob("artifact=*/partition=*")
        if p.is_dir()
    }
    if disk != indexed & disk:
        raise CoverageError("unindexed partition on disk")
    return checked


__all__ = ["validate_dera_catalog"]

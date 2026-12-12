"""Shared deterministic PyArrow Parquet writer, validator, and catalog for SEC DERA datasets."""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import shutil
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from itertools import islice
from pathlib import Path
from typing import Any

from .batch import (
    AppendOnlyIndex,
    atomic_json,
    canonical_hash,
    partition_identity,
    publish_directory,
)
from .errors import SchemaMismatchError, SnapshotIntegrityError

DERA_WRITER_PROFILE = "sec-core-parquet-v1"
DERA_CATALOG_SCHEMA = "sec-dera-catalog-v1"

_CATALOG_KEY_FIELDS = (
    "source_period",
    "artifact_sha256",
    "artifact_manifest_sha256",
    "filter_hash",
    "parser_version",
    "dataset_schema_version",
    "availability_policy",
    "lag_days",
    "writer_profile_version",
    "pyarrow_version",
)


@dataclass(frozen=True)
class DeraColumnSpec:
    name: str
    kind: str
    nullable: bool = True


@dataclass(frozen=True)
class DeraTableSpec:
    name: str
    columns: tuple[DeraColumnSpec, ...]
    primary_key: tuple[str, ...]

    @property
    def column_names(self) -> tuple[str, ...]:
        return tuple(c.name for c in self.columns)

    @property
    def decimal_columns(self) -> tuple[str, ...]:
        return tuple(c.name for c in self.columns if c.kind == "decimal")


def _pa() -> Any:
    try:
        return importlib.import_module("pyarrow")
    except ImportError as exc:
        raise RuntimeError("install the optional 'sec-cli' extra to write Parquet") from exc


def _arrow_type(pa: Any, kind: str) -> Any:
    if kind == "string":
        return pa.string()
    if kind == "decimal":
        return pa.decimal128(38, 18)
    if kind == "date":
        return pa.date32()
    if kind == "timestamp":
        return pa.timestamp("us", tz="UTC")
    if kind == "int16":
        return pa.int16()
    if kind == "int32":
        return pa.int32()
    if kind == "int64":
        return pa.int64()
    if kind == "bool":
        return pa.bool_()
    if kind == "list_string":
        return pa.list_(pa.field("element", pa.string()))
    raise ValueError(f"unsupported DERA column kind: {kind!r}")


def build_dera_arrow_schema(pa: Any, spec: DeraTableSpec, *, dataset_schema: str) -> Any:
    fields = [
        pa.field(col.name, _arrow_type(pa, col.kind), nullable=col.nullable) for col in spec.columns
    ]
    return pa.schema(
        fields,
        metadata={
            b"omd.dataset_schema": dataset_schema.encode(),
            b"omd.writer_profile": DERA_WRITER_PROFILE.encode(),
        },
    )


def _pk_key(row: Mapping[str, Any], columns: tuple[str, ...]) -> tuple[tuple[bool, Any], ...]:
    """Comparable primary-key tuple, with nulls ordered first and integers sorted numerically."""

    def scalar(value: Any) -> Any:
        if value is None:
            return ""
        if isinstance(value, bool):
            return 1 if value else 0
        if isinstance(value, (int, Decimal)):
            return value
        return str(value)

    return tuple((row.get(column) is not None, scalar(row.get(column))) for column in columns)


def logical_dera_table_hash(table_name: str, table_or_rows: Any) -> str:
    rows = table_or_rows.to_pylist() if hasattr(table_or_rows, "to_pylist") else list(table_or_rows)
    return canonical_hash({"table": table_name, "rows": rows})


def write_dera_tables(
    table_specs: tuple[DeraTableSpec, ...],
    tables: tuple[Iterable[dict[str, Any]], ...],
    output_dir: str | Path,
    *,
    dataset_schema: str,
    max_rows: int = 10_000_000,
) -> dict[str, str]:
    """Write normalized SEC DERA Parquet tables deterministically."""
    if max_rows <= 0:
        raise ValueError("max_rows must be positive")
    if len(table_specs) != len(tables):
        raise ValueError("table_specs and tables must have matching length")
    pa = _pa()
    pq = importlib.import_module("pyarrow.parquet")
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    hashes: dict[str, str] = {}
    total_rows = 0

    for spec, rows in zip(table_specs, tables, strict=True):
        remaining = max_rows - total_rows
        data = list(islice(iter(rows), remaining + 1))
        if len(data) > remaining:
            raise ValueError("selected output row limit exceeded")
        total_rows += len(data)
        for row in data:
            for field_name in spec.decimal_columns:
                value = row.get(field_name)
                if isinstance(value, Decimal):
                    tup = value.as_tuple()
                    exponent = tup.exponent
                    if not isinstance(exponent, int):
                        raise TypeError(f"invalid decimal exponent in {spec.name}.{field_name}")
                    int_digits = 0 if value.is_zero() else len(tup.digits) + exponent
                    if len(tup.digits) > 38 or -exponent > 18 or int_digits > 20:
                        raise ValueError(
                            f"decimal exceeds decimal128(38,18) in {spec.name}.{field_name}"
                        )
        data.sort(key=lambda row: _pk_key(row, spec.primary_key))
        schema = build_dera_arrow_schema(pa, spec, dataset_schema=dataset_schema)
        table = pa.Table.from_pylist(data, schema=schema)
        pyrows = table.to_pylist()
        pk_tuples = [tuple(row[k] for k in spec.primary_key) for row in pyrows]
        if len(pk_tuples) != len(set(map(repr, pk_tuples))):
            raise ValueError(f"duplicate primary key in {spec.name}")
        path = out / f"{spec.name}.parquet"
        fd, tmp_name = tempfile.mkstemp(prefix=f".{spec.name}-", dir=out)
        os.close(fd)
        tmp = Path(tmp_name)
        try:
            pq.write_table(
                table,
                tmp,
                version="2.6",
                data_page_version="2.0",
                compression="zstd",
                compression_level=9,
                use_dictionary=False,
                write_statistics=True,
                row_group_size=65536,
                coerce_timestamps="us",
                allow_truncated_timestamps=False,
            )
            tmp.replace(path)
        finally:
            if tmp.exists():
                tmp.unlink()
        hashes[spec.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashes


def validate_dera_tables(
    directory: str | Path,
    table_specs: tuple[DeraTableSpec, ...],
    *,
    dataset_schema: str,
    require_manifest: bool = True,
) -> dict[str, Any]:
    """Verify Parquet schemas, PK uniqueness/order, and manifest/file hashes."""
    pa = _pa()
    pq = importlib.import_module("pyarrow.parquet")
    directory = Path(directory)
    result: dict[str, Any] = {"files": {}, "logical_hashes": {}, "row_counts": {}}

    for spec in table_specs:
        path = directory / f"{spec.name}.parquet"
        if not path.is_file():
            raise SnapshotIntegrityError(f"missing parquet table: {spec.name}.parquet")
        table = pq.ParquetFile(path).read()
        if list(table.column_names) != list(spec.column_names):
            raise SchemaMismatchError(f"schema column order mismatch in {spec.name}")
        expected_schema = build_dera_arrow_schema(pa, spec, dataset_schema=dataset_schema)
        if not table.schema.equals(expected_schema, check_metadata=True):
            raise SchemaMismatchError(f"schema mismatch in {spec.name}")
        rows = table.to_pylist()
        key_values = [tuple(row.get(column) for column in spec.primary_key) for row in rows]
        if len(key_values) != len({repr(value) for value in key_values}):
            raise SnapshotIntegrityError(f"duplicate primary key in {spec.name}")
        if [_pk_key(row, spec.primary_key) for row in rows] != sorted(
            _pk_key(row, spec.primary_key) for row in rows
        ):
            raise SnapshotIntegrityError(f"primary key ordering mismatch in {spec.name}")
        result["files"][spec.name] = hashlib.sha256(path.read_bytes()).hexdigest()
        result["logical_hashes"][spec.name] = logical_dera_table_hash(spec.name, table)
        result["row_counts"][spec.name] = len(rows)

    manifest_path = directory / "manifest.json"
    if not manifest_path.is_file():
        if require_manifest:
            raise SnapshotIntegrityError("missing partition manifest.json")
        return result
    try:
        stored = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SnapshotIntegrityError("corrupt partition manifest.json") from exc
    if not isinstance(stored, dict):
        raise SnapshotIntegrityError("invalid partition manifest.json")
    if stored.get("dataset_schema") != dataset_schema:
        raise SnapshotIntegrityError("partition dataset_schema mismatch")
    if stored.get("writer_profile") != DERA_WRITER_PROFILE:
        raise SnapshotIntegrityError("partition writer_profile mismatch")
    if stored.get("file_hashes") != result["files"]:
        raise SnapshotIntegrityError("parquet file hash mismatch")
    if stored.get("logical_hashes") != result["logical_hashes"]:
        raise SnapshotIntegrityError("logical table hash mismatch")
    if stored.get("row_counts") != result["row_counts"]:
        raise SnapshotIntegrityError("row count mismatch")
    quality_path = directory / "quality.json"
    if (
        not quality_path.is_file()
        or stored.get("quality_hash") != hashlib.sha256(quality_path.read_bytes()).hexdigest()
    ):
        raise SnapshotIntegrityError("quality artifact hash mismatch")
    return result


def write_dera_partition(
    root: str | Path,
    *,
    dataset_schema: str,
    table_specs: tuple[DeraTableSpec, ...],
    source_period: str,
    artifact_sha256: str,
    artifact_manifest_sha256: str,
    filter_hash: str,
    parser_version: str,
    availability_policy: str,
    lag_days: int | None,
    tables: tuple[Iterable[dict[str, Any]], ...],
    quality: dict[str, Any],
    extra_manifest: dict[str, Any] | None = None,
    max_selected_rows: int = 10_000_000,
    max_output_bytes: int = 4 * 1024**3,
) -> dict[str, Any]:
    """Atomically write, verify, publish, and catalog one DERA Parquet partition."""
    if max_selected_rows <= 0 or max_output_bytes <= 0:
        raise ValueError("output limits must be positive")
    pa = _pa()
    version = pa.__version__
    identity = partition_identity(
        source_period=source_period,
        artifact_sha256=artifact_sha256,
        artifact_manifest_sha256=artifact_manifest_sha256,
        filter_hash=filter_hash,
        parser_version=parser_version,
        dataset_schema_version=dataset_schema,
        availability_policy=availability_policy,
        lag_days=lag_days,
        writer_profile_version=DERA_WRITER_PROFILE,
        pyarrow_version=version,
    )
    base = (
        Path(root)
        / "core"
        / dataset_schema
        / f"source_period={source_period}"
        / f"artifact={artifact_sha256}"
        / f"partition={identity}"
    )
    base.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(base.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)

    temp = Path(tempfile.mkdtemp(prefix=f".{identity}-", dir=base.parent))
    try:
        write_dera_tables(
            table_specs,
            tables,
            temp,
            dataset_schema=dataset_schema,
            max_rows=max_selected_rows,
        )
        reread = validate_dera_tables(
            temp, table_specs, dataset_schema=dataset_schema, require_manifest=False
        )
        quality_value = {"schema_version": "sec-quality-v1", **quality}
        atomic_json(temp / "quality.json", quality_value)
        manifest: dict[str, Any] = {
            "schema_version": "sec-dera-partition-manifest-v1",
            "partition_identity": identity,
            "dataset_schema": dataset_schema,
            "writer_profile": DERA_WRITER_PROFILE,
            "pyarrow_version": version,
            "source_period": source_period,
            "artifact_sha256": artifact_sha256,
            "artifact_manifest_sha256": artifact_manifest_sha256,
            "filter_hash": filter_hash,
            "parser_version": parser_version,
            "availability_policy": availability_policy,
            "lag_days": lag_days,
            "row_counts": reread["row_counts"],
            "logical_hashes": reread["logical_hashes"],
            "file_hashes": reread["files"],
            "quality_hash": hashlib.sha256((temp / "quality.json").read_bytes()).hexdigest(),
        }
        if extra_manifest:
            manifest.update(extra_manifest)
        atomic_json(temp / "manifest.json", manifest)
        validate_dera_tables(temp, table_specs, dataset_schema=dataset_schema)
        staged_bytes = sum(
            (temp / f"{spec.name}.parquet").stat().st_size for spec in table_specs
        ) + sum((temp / name).stat().st_size for name in ("quality.json", "manifest.json"))
        if staged_bytes > max_output_bytes:
            raise ValueError("staged partition exceeds max-output-bytes")
        publish_directory(temp, base)
        entry: dict[str, Any] = {
            "source_period": source_period,
            "artifact_sha256": artifact_sha256,
            "artifact_manifest_sha256": artifact_manifest_sha256,
            "filter_hash": filter_hash,
            "parser_version": parser_version,
            "dataset_schema_version": dataset_schema,
            "availability_policy": availability_policy,
            "lag_days": lag_days,
            "writer_profile_version": DERA_WRITER_PROFILE,
            "pyarrow_version": version,
            "partition_identity": identity,
            "partition_path": str(base.relative_to(Path(root))),
            "manifest_hash": canonical_hash(manifest),
            "file_hashes": manifest["file_hashes"],
        }
        AppendOnlyIndex(
            Path(root) / "core" / dataset_schema / "catalog.json",
            DERA_CATALOG_SCHEMA,
        ).append(entry, _CATALOG_KEY_FIELDS)
        return manifest
    finally:
        if temp.exists():
            shutil.rmtree(temp)


__all__ = [
    "DERA_CATALOG_SCHEMA",
    "DERA_WRITER_PROFILE",
    "DeraColumnSpec",
    "DeraTableSpec",
    "build_dera_arrow_schema",
    "logical_dera_table_hash",
    "validate_dera_tables",
    "write_dera_partition",
    "write_dera_tables",
]

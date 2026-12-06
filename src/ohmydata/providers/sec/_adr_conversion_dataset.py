"""Immutable Parquet writer and validator for ADR-adjusted SEC bulk fundamentals."""

from __future__ import annotations

import hashlib
import importlib
import json
import re
import tempfile
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from ._adr_ratio_parser import SecAdrRatioStatus
from .adr_metadata import SecShareBasis

ADR_ADJUSTED_FUNDAMENTALS_DATASET_SCHEMA = "sec-bulk-fundamentals-adr-v1"
ADR_ADJUSTED_FUNDAMENTALS_WRITER_PROFILE = "sec-bulk-fundamentals-adr-parquet-v1"
ADR_ADJUSTED_USD_DATASET_SCHEMA = "sec-bulk-fundamentals-usd-adr-v1"
ADR_ADJUSTED_USD_WRITER_PROFILE = "sec-bulk-fundamentals-usd-adr-parquet-v1"

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_NATIVE_TABLE = "fundamentals_adr.parquet"
_USD_TABLE = "fundamentals_usd_adr.parquet"
_VALID_ADR_STATUSES = frozenset(
    {
        *(s.value for s in SecAdrRatioStatus),
        "NOT_APPLICABLE",
    }
)
_VALID_SHARE_BASES = frozenset(s.value for s in SecShareBasis)


def _pa() -> Any:
    try:
        return importlib.import_module("pyarrow")
    except ImportError as exc:
        raise RuntimeError(
            "install an optional pyarrow extra (e.g. 'sec-cli') to write ADR-adjusted Parquet"
        ) from exc


def _adr_trailing_fields(pa: Any, *, is_usd: bool) -> list[Any]:
    eps_ord_name = "eps_diluted_usd_ordinary" if is_usd else "eps_diluted_ordinary"
    eps_adr_name = "eps_diluted_usd_adr" if is_usd else "eps_diluted_adr"
    return [
        pa.field("diluted_shares_ordinary", pa.string(), nullable=True),
        pa.field("dei_shares_outstanding_ordinary", pa.string(), nullable=True),
        pa.field(eps_ord_name, pa.string(), nullable=True),
        pa.field("diluted_shares_adr", pa.string(), nullable=True),
        pa.field("dei_shares_outstanding_adr", pa.string(), nullable=True),
        pa.field(eps_adr_name, pa.string(), nullable=True),
        pa.field("share_basis", pa.string(), nullable=False),
        pa.field("ordinary_shares_per_adr", pa.string(), nullable=True),
        pa.field("adr_ratio_status", pa.string(), nullable=False),
        pa.field("adr_ratio_source", pa.string(), nullable=True),
        pa.field("adr_source_accession", pa.string(), nullable=True),
        pa.field("adr_provenance_json", pa.string(), nullable=False),
    ]


def adr_adjusted_schema(pa: Any, *, is_usd: bool) -> Any:
    from ._bulk_zip_dataset import _fundamentals_schema
    from ._fx_translation_dataset import _usd_fundamentals_schema

    base_schema = (
        _usd_fundamentals_schema(pa, include_v2_fields=True)
        if is_usd
        else _fundamentals_schema(pa, include_v2_fields=True)
    )
    dataset_schema = (
        ADR_ADJUSTED_USD_DATASET_SCHEMA if is_usd else ADR_ADJUSTED_FUNDAMENTALS_DATASET_SCHEMA
    )
    writer_profile = (
        ADR_ADJUSTED_USD_WRITER_PROFILE if is_usd else ADR_ADJUSTED_FUNDAMENTALS_WRITER_PROFILE
    )
    return pa.schema(
        [*list(base_schema), *_adr_trailing_fields(pa, is_usd=is_usd)],
        metadata={
            b"omd.dataset_schema": dataset_schema.encode(),
            b"omd.writer_profile": writer_profile.encode(),
        },
    )


def _sha256_bytes(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def write_adr_adjusted_dataset(
    output_dir: str | Path,
    records: list[dict[str, Any]],
    *,
    is_usd: bool,
    policy: dict[str, Any],
    status_counts: dict[str, int],
) -> dict[str, Any]:
    """Atomically write immutable ADR-adjusted fundamentals Parquet + manifest.json."""
    pa = _pa()
    pq: Any = importlib.import_module("pyarrow.parquet")
    final_dest = Path(output_dir)
    final_dest.parent.mkdir(parents=True, exist_ok=True)
    table_name = _USD_TABLE if is_usd else _NATIVE_TABLE
    dataset_schema = (
        ADR_ADJUSTED_USD_DATASET_SCHEMA if is_usd else ADR_ADJUSTED_FUNDAMENTALS_DATASET_SCHEMA
    )
    writer_profile = (
        ADR_ADJUSTED_USD_WRITER_PROFILE if is_usd else ADR_ADJUSTED_FUNDAMENTALS_WRITER_PROFILE
    )

    with tempfile.TemporaryDirectory(prefix=".adr-fundamentals-", dir=final_dest.parent) as stage:
        dest = Path(stage)
        t_path = dest / table_name
        t_tmp = t_path.with_suffix(".tmp")
        pq.write_table(
            pa.Table.from_pylist(records, schema=adr_adjusted_schema(pa, is_usd=is_usd)),
            t_tmp,
            compression="zstd",
        )
        t_tmp.replace(t_path)

        manifest: dict[str, Any] = {
            "dataset_schema": dataset_schema,
            "writer_profile": writer_profile,
            "policy": policy,
            "counts": {
                "total_rows": len(records),
                **{k.lower(): v for k, v in status_counts.items()},
            },
            "status_counts": status_counts,
            "files": {
                table_name: {
                    "sha256": _sha256_bytes(t_path),
                    "bytes": t_path.stat().st_size,
                    "rows": len(records),
                }
            },
        }
        m_path = dest / "manifest.json"
        m_tmp = m_path.with_suffix(".tmp")
        m_tmp.write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")
        m_tmp.replace(m_path)

        if final_dest.exists():
            existing = validate_adr_adjusted_fundamentals_dataset(final_dest)
            if existing == manifest:
                return existing
            raise ValueError(
                "immutable ADR-adjusted fundamentals dataset differs; write to a new output directory"
            )
        dest.rename(final_dest)
    return manifest


def validate_adr_adjusted_fundamentals_dataset(dataset_dir: str | Path) -> dict[str, Any]:
    """Validate schema, SHA-256 digest, row counts, and ADR conversion invariants."""
    dest = Path(dataset_dir)
    manifest_path = dest / "manifest.json"
    if not manifest_path.is_file():
        raise ValueError("ADR-adjusted fundamentals manifest.json missing")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if type(manifest) is not dict:
        raise ValueError("ADR-adjusted fundamentals manifest.json must be an object")

    schema_id = manifest.get("dataset_schema")
    profile_id = manifest.get("writer_profile")
    if (
        schema_id == ADR_ADJUSTED_USD_DATASET_SCHEMA
        and profile_id == ADR_ADJUSTED_USD_WRITER_PROFILE
    ):
        is_usd = True
        table_name = _USD_TABLE
    elif (
        schema_id == ADR_ADJUSTED_FUNDAMENTALS_DATASET_SCHEMA
        and profile_id == ADR_ADJUSTED_FUNDAMENTALS_WRITER_PROFILE
    ):
        is_usd = False
        table_name = _NATIVE_TABLE
    else:
        raise ValueError("incompatible ADR-adjusted fundamentals dataset schema or writer profile")

    files_meta = manifest.get("files")
    if type(files_meta) is not dict or set(files_meta) != {table_name}:
        raise ValueError(f"ADR-adjusted manifest must list {table_name}")
    meta = files_meta[table_name]
    if (
        type(meta) is not dict
        or type(meta.get("sha256")) is not str
        or _SHA256_RE.fullmatch(meta["sha256"]) is None
        or type(meta.get("bytes")) is not int
        or type(meta.get("rows")) is not int
    ):
        raise ValueError("ADR-adjusted manifest file metadata invalid")

    t_path = dest / table_name
    if not t_path.is_file():
        raise ValueError(f"required ADR-adjusted table missing: {table_name}")
    if t_path.stat().st_size != meta["bytes"] or _sha256_bytes(t_path) != meta["sha256"]:
        raise ValueError(f"ADR-adjusted hash or size mismatch for {table_name}")

    pa = _pa()
    pq: Any = importlib.import_module("pyarrow.parquet")
    pf = pq.ParquetFile(t_path)
    expected_schema = adr_adjusted_schema(pa, is_usd=is_usd)
    if not pf.schema_arrow.equals(expected_schema, check_metadata=True):
        raise ValueError(f"incompatible parquet schema for {table_name}")

    counts = manifest.get("counts")
    status_counts = manifest.get("status_counts")
    if (
        type(counts) is not dict
        or type(status_counts) is not dict
        or pf.metadata.num_rows != meta["rows"]
        or pf.metadata.num_rows != counts.get("total_rows")
    ):
        raise ValueError(f"row count mismatch for {table_name}")

    tbl = pf.read(
        columns=["adr_ratio_status", "share_basis", "ordinary_shares_per_adr", "accepted_at"]
    )
    observed: dict[str, int] = {k: 0 for k in _VALID_ADR_STATUSES}
    for st_val, basis_val, ratio_val, acc_val in zip(
        tbl.column("adr_ratio_status").to_pylist(),
        tbl.column("share_basis").to_pylist(),
        tbl.column("ordinary_shares_per_adr").to_pylist(),
        tbl.column("accepted_at").to_pylist(),
        strict=True,
    ):
        if st_val not in _VALID_ADR_STATUSES:
            raise ValueError(f"invalid adr_ratio_status: {st_val!r}")
        if basis_val not in _VALID_SHARE_BASES:
            raise ValueError(f"invalid share_basis: {basis_val!r}")
        if acc_val is None:
            raise ValueError("accepted_at cannot be null in ADR-adjusted table")
        if st_val in {SecAdrRatioStatus.RESOLVED.value, SecAdrRatioStatus.DIRECT_ORDINARY.value}:
            if ratio_val is None:
                raise ValueError(f"{st_val} row missing ordinary_shares_per_adr")
            try:
                dec_ratio = Decimal(str(ratio_val))
            except InvalidOperation as exc:
                raise ValueError("invalid ordinary_shares_per_adr decimal") from exc
            if not dec_ratio.is_finite() or dec_ratio <= 0:
                raise ValueError(f"{st_val} row must have positive finite ordinary_shares_per_adr")
        observed[st_val] += 1
    filtered_observed = {k: v for k, v in observed.items() if v > 0 or k in status_counts}
    if status_counts != filtered_observed:
        raise ValueError("ADR-adjusted manifest status_counts mismatch")
    for status_key, expected_val in status_counts.items():
        if (
            type(counts.get(status_key.lower())) is not int
            or counts[status_key.lower()] != expected_val
        ):
            raise ValueError(f"ADR-adjusted manifest count mismatch for {status_key.lower()}")
    return manifest


__all__ = [
    "ADR_ADJUSTED_FUNDAMENTALS_DATASET_SCHEMA",
    "ADR_ADJUSTED_FUNDAMENTALS_WRITER_PROFILE",
    "ADR_ADJUSTED_USD_DATASET_SCHEMA",
    "ADR_ADJUSTED_USD_WRITER_PROFILE",
    "adr_adjusted_schema",
    "validate_adr_adjusted_fundamentals_dataset",
    "write_adr_adjusted_dataset",
]

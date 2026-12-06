"""Immutable Parquet writer, validator, and loader for SEC ADR ratio datasets."""

from __future__ import annotations

import hashlib
import importlib
import json
import re
import tempfile
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from ._adr_ratio_models import (
    ADR_RATIOS_DATASET_SCHEMA,
    ADR_RATIOS_WRITER_PROFILE,
    SecAdrRatioBuildResult,
    SecAdrRatioRecord,
    SecAdrRatioTable,
)
from ._adr_ratio_parser import SecAdrRatioStatus
from .adr_metadata import SecShareBasis

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_TABLE_FILENAME = "adr_ratios.parquet"


def _pa() -> Any:
    try:
        return importlib.import_module("pyarrow")
    except ImportError as exc:
        raise RuntimeError(
            "install an optional pyarrow extra (e.g. 'sec-cli') to read/write ADR ratios Parquet"
        ) from exc


def _adr_ratios_schema(pa: Any) -> Any:
    return pa.schema(
        [
            pa.field("cik", pa.string(), nullable=False),
            pa.field("symbols", pa.list_(pa.field("element", pa.string())), nullable=False),
            pa.field("form", pa.string(), nullable=False),
            pa.field("accession_number", pa.string(), nullable=False),
            pa.field("filing_date", pa.date32(), nullable=False),
            pa.field("period_end", pa.date32(), nullable=False),
            pa.field("accepted_at", pa.timestamp("us", tz="UTC"), nullable=False),
            pa.field("primary_document", pa.string(), nullable=True),
            pa.field("document_url", pa.string(), nullable=True),
            pa.field("status", pa.string(), nullable=False),
            pa.field("ordinary_shares_per_adr", pa.string(), nullable=True),
            pa.field("share_basis", pa.string(), nullable=False),
            pa.field("ratio_source", pa.string(), nullable=True),
            pa.field("matched_snippet", pa.string(), nullable=True),
            pa.field("candidate_ratios_json", pa.string(), nullable=False),
            pa.field("verified_at", pa.timestamp("us", tz="UTC"), nullable=True),
            pa.field("error_type", pa.string(), nullable=True),
            pa.field("error_message", pa.string(), nullable=True),
        ],
        metadata={
            b"omd.dataset_schema": ADR_RATIOS_DATASET_SCHEMA.encode(),
            b"omd.writer_profile": ADR_RATIOS_WRITER_PROFILE.encode(),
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


def write_adr_ratios_dataset(
    output_dir: str | Path,
    result: SecAdrRatioBuildResult,
) -> dict[str, Any]:
    """Atomically write immutable ``adr_ratios.parquet`` + ``manifest.json``."""
    if not isinstance(result, SecAdrRatioBuildResult):
        raise TypeError("result must be a SecAdrRatioBuildResult")
    pa = _pa()
    pq: Any = importlib.import_module("pyarrow.parquet")
    final_dest = Path(output_dir)
    final_dest.parent.mkdir(parents=True, exist_ok=True)

    records = result.table.iter_records()
    rows = [
        {
            "cik": r.cik,
            "symbols": list(r.symbols),
            "form": r.form,
            "accession_number": r.accession_number,
            "filing_date": r.filing_date,
            "period_end": r.period_end,
            "accepted_at": r.accepted_at,
            "primary_document": r.primary_document,
            "document_url": r.document_url,
            "status": r.status.value,
            "ordinary_shares_per_adr": (
                str(r.ordinary_shares_per_adr) if r.ordinary_shares_per_adr is not None else None
            ),
            "share_basis": r.share_basis.value,
            "ratio_source": r.ratio_source,
            "matched_snippet": r.matched_snippet,
            "candidate_ratios_json": json.dumps(
                [str(c) for c in r.candidate_ratios], separators=(",", ":")
            ),
            "verified_at": r.verified_at,
            "error_type": r.error_type,
            "error_message": r.error_message,
        }
        for r in records
    ]

    with tempfile.TemporaryDirectory(prefix=".adr-ratios-", dir=final_dest.parent) as stage:
        dest = Path(stage)
        table_path = dest / _TABLE_FILENAME
        table_tmp = table_path.with_suffix(".tmp")
        pq.write_table(
            pa.Table.from_pylist(rows, schema=_adr_ratios_schema(pa)),
            table_tmp,
            compression="zstd",
        )
        table_tmp.replace(table_path)

        status_counts = {s.value: 0 for s in SecAdrRatioStatus}
        for r in records:
            status_counts[r.status.value] += 1

        cik_outcomes = {
            o.cik: {
                "status": o.status,
                "entity_name": o.entity_name,
                "symbols": list(o.symbols),
                "filings_discovered": o.filings_discovered,
                "resolved_count": o.resolved_count,
                "direct_ordinary_count": o.direct_ordinary_count,
                "ambiguous_count": o.ambiguous_count,
                "unknown_count": o.unknown_count,
                "failed_count": o.failed_count,
                "latest_status": o.latest_status,
                "latest_ratio": str(o.latest_ratio) if o.latest_ratio is not None else None,
                "error_type": o.error_type,
                "error_message": o.error_message,
            }
            for o in result.outcomes
        }

        manifest: dict[str, Any] = {
            "dataset_schema": ADR_RATIOS_DATASET_SCHEMA,
            "writer_profile": ADR_RATIOS_WRITER_PROFILE,
            "source_archive": {
                "submissions_zip": {
                    "filename": result.submissions_archive.filename,
                    "sha256": result.submissions_archive.sha256,
                    "bytes": result.submissions_archive.bytes,
                }
            },
            "filters": result.filters,
            "counts": {
                "total_ciks": len(result.outcomes),
                "total_records": len(records),
                "ciks_resolved": sum(
                    1 for o in result.outcomes if o.status in {"RESOLVED", "PARTIAL"}
                ),
                "ciks_unresolved": sum(1 for o in result.outcomes if o.status == "UNRESOLVED"),
                "ciks_empty": sum(1 for o in result.outcomes if o.status == "EMPTY"),
                "ciks_missing_submissions": sum(
                    1 for o in result.outcomes if o.status == "MISSING_SUBMISSIONS"
                ),
                "ciks_failed": sum(1 for o in result.outcomes if o.status == "FAILED"),
                **{k.lower(): v for k, v in status_counts.items()},
            },
            "status_counts": status_counts,
            "cik_outcomes": cik_outcomes,
            "files": {
                _TABLE_FILENAME: {
                    "sha256": _sha256_bytes(table_path),
                    "bytes": table_path.stat().st_size,
                    "rows": len(records),
                }
            },
        }
        m_path = dest / "manifest.json"
        m_tmp = m_path.with_suffix(".tmp")
        m_tmp.write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")
        m_tmp.replace(m_path)

        if final_dest.exists():
            existing = validate_adr_ratios_dataset(final_dest)
            if existing == manifest:
                return existing
            raise ValueError(
                "immutable ADR ratios dataset differs; write to a new output directory"
            )
        dest.rename(final_dest)
    return manifest


def validate_adr_ratios_dataset(dataset_dir: str | Path) -> dict[str, Any]:
    """Validate schema, SHA-256 digest, row counts, and ADR ratio invariants."""
    dest = Path(dataset_dir)
    manifest_path = dest / "manifest.json"
    if not manifest_path.is_file():
        raise ValueError("ADR ratios manifest.json missing")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if type(manifest) is not dict:
        raise ValueError("ADR ratios manifest.json must be an object")
    if (
        manifest.get("dataset_schema") != ADR_RATIOS_DATASET_SCHEMA
        or manifest.get("writer_profile") != ADR_RATIOS_WRITER_PROFILE
    ):
        raise ValueError("incompatible ADR ratios dataset schema or writer profile")
    files_meta = manifest.get("files")
    if type(files_meta) is not dict or set(files_meta) != {_TABLE_FILENAME}:
        raise ValueError("ADR ratios manifest must list adr_ratios.parquet")
    meta = files_meta[_TABLE_FILENAME]
    if (
        type(meta) is not dict
        or type(meta.get("sha256")) is not str
        or _SHA256_RE.fullmatch(meta["sha256"]) is None
        or type(meta.get("bytes")) is not int
        or type(meta.get("rows")) is not int
    ):
        raise ValueError("ADR ratios manifest file metadata invalid")

    table_path = dest / _TABLE_FILENAME
    if not table_path.is_file():
        raise ValueError("required ADR ratios parquet missing")
    if table_path.stat().st_size != meta["bytes"] or _sha256_bytes(table_path) != meta["sha256"]:
        raise ValueError("ADR ratios hash or size mismatch")

    pa = _pa()
    pq: Any = importlib.import_module("pyarrow.parquet")
    pf = pq.ParquetFile(table_path)
    if not pf.schema_arrow.equals(_adr_ratios_schema(pa), check_metadata=True):
        raise ValueError("incompatible parquet schema for adr_ratios.parquet")
    counts = manifest.get("counts")
    status_counts = manifest.get("status_counts")
    if (
        type(counts) is not dict
        or type(status_counts) is not dict
        or pf.metadata.num_rows != meta["rows"]
        or pf.metadata.num_rows != counts.get("total_records")
    ):
        raise ValueError("ADR ratios row count mismatch")

    observed = {s.value: 0 for s in SecAdrRatioStatus}
    tbl = pf.read(columns=["status", "ordinary_shares_per_adr", "ratio_source", "accepted_at"])
    for st_val, ratio_val, src_val, acc_val in zip(
        tbl.column("status").to_pylist(),
        tbl.column("ordinary_shares_per_adr").to_pylist(),
        tbl.column("ratio_source").to_pylist(),
        tbl.column("accepted_at").to_pylist(),
        strict=True,
    ):
        if st_val not in observed:
            raise ValueError(f"invalid ADR ratio status: {st_val!r}")
        observed[st_val] += 1
        if acc_val is None:
            raise ValueError("accepted_at cannot be null in adr_ratios.parquet")
        if st_val in {SecAdrRatioStatus.RESOLVED.value, SecAdrRatioStatus.DIRECT_ORDINARY.value}:
            if ratio_val is None:
                raise ValueError("resolved ADR ratio row missing positive ordinary_shares_per_adr")
            try:
                dec_ratio = Decimal(str(ratio_val))
            except InvalidOperation as exc:
                raise ValueError(
                    "resolved ADR ratio row has invalid ordinary_shares_per_adr"
                ) from exc
            if not dec_ratio.is_finite() or dec_ratio <= 0:
                raise ValueError("resolved ADR ratio row missing positive ordinary_shares_per_adr")
            if not isinstance(src_val, str) or not src_val.strip():
                raise ValueError("resolved ADR ratio row missing ratio_source")
        elif ratio_val is not None:
            raise ValueError(f"non-resolved status {st_val!r} cannot carry ordinary_shares_per_adr")
    if status_counts != observed:
        raise ValueError("ADR ratios manifest status_counts mismatch")
    return manifest


def load_adr_ratio_table(path: str | Path) -> SecAdrRatioTable:
    """Load an immutable :class:`SecAdrRatioTable` from a validated dataset dir or Parquet file."""
    target = Path(path)
    if target.is_dir():
        validate_adr_ratios_dataset(target)
        pq_path = target / _TABLE_FILENAME
    elif target.is_file():
        pq_path = target
    else:
        raise FileNotFoundError(f"ADR ratios path not found: {target.name}")

    pq: Any = importlib.import_module("pyarrow.parquet")
    table = pq.read_table(pq_path, partitioning=None)
    records: list[SecAdrRatioRecord] = []
    for rec in table.to_pylist():
        acc = rec["accepted_at"]
        acc_utc = acc.astimezone(UTC) if isinstance(acc, datetime) else acc
        ver = rec.get("verified_at")
        ver_utc = ver.astimezone(UTC) if isinstance(ver, datetime) else ver
        raw_cands = json.loads(rec.get("candidate_ratios_json") or "[]")
        raw_ratio = rec.get("ordinary_shares_per_adr")
        records.append(
            SecAdrRatioRecord(
                cik=rec["cik"],
                symbols=tuple(rec["symbols"]),
                form=rec["form"],
                accession_number=rec["accession_number"],
                filing_date=rec["filing_date"],
                period_end=rec["period_end"],
                accepted_at=acc_utc,
                primary_document=rec.get("primary_document"),
                document_url=rec.get("document_url"),
                status=SecAdrRatioStatus(rec["status"]),
                ordinary_shares_per_adr=Decimal(raw_ratio) if raw_ratio is not None else None,
                share_basis=SecShareBasis(rec["share_basis"]),
                ratio_source=rec.get("ratio_source"),
                matched_snippet=rec.get("matched_snippet"),
                candidate_ratios=tuple(Decimal(str(c)) for c in raw_cands),
                verified_at=ver_utc,
                error_type=rec.get("error_type"),
                error_message=rec.get("error_message"),
            )
        )
    return SecAdrRatioTable.from_records(records)


__all__ = [
    "load_adr_ratio_table",
    "validate_adr_ratios_dataset",
    "write_adr_ratios_dataset",
]

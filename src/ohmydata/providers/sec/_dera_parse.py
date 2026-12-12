"""Streaming TSV reader, scalar parsers, and PIT availability helpers for SEC DERA ZIPs."""

from __future__ import annotations

import csv
import io
import re
import zipfile
import zlib
from collections.abc import Callable, Iterable, Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from types import MappingProxyType
from typing import Any, cast

from ._bulk_zip_io import BulkZipBombError
from ._dera_common import SecDeraZipLimits
from .errors import SchemaMismatchError
from .nport import parse_sec_date

_ACCESSION_RE = re.compile(r"^[0-9]{10}-[0-9]{2}-[0-9]{6}$")
_FIXED_RE = re.compile(r"^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)$")
_INT_RE = re.compile(r"^[+-]?[0-9]+$")
_BOOL_TRUE = frozenset({"1", "true", "t", "y", "yes"})
_BOOL_FALSE = frozenset({"0", "false", "f", "n", "no"})


class _BoundedDecompressStream(io.RawIOBase):
    """Stream wrapper enforcing runtime per-member and cumulative decompressed byte limits."""

    def __init__(
        self,
        raw: Any,
        member_name: str,
        *,
        max_entry_bytes: int,
        max_total_bytes: int,
        state: dict[str, int],
    ) -> None:
        self._raw = raw
        self._member = member_name
        self._max_entry = max_entry_bytes
        self._max_total = max_total_bytes
        self._state = state
        self._entry_read = 0

    def readable(self) -> bool:
        return True

    def readinto(self, b: Any) -> int:
        try:
            chunk = self._raw.read(len(b))
        except (zipfile.BadZipFile, zlib.error, OSError, EOFError, RuntimeError) as exc:
            raise SchemaMismatchError(f"corrupt ZIP member {self._member!r}") from exc
        if not chunk:
            return 0
        n = len(chunk)
        self._entry_read += n
        self._state["total_bytes"] = self._state.get("total_bytes", 0) + n
        if self._entry_read > self._max_entry:
            raise BulkZipBombError(
                f"ZIP member {self._member!r} decompressed size exceeds max_entry_bytes"
            )
        if self._state["total_bytes"] > self._max_total:
            raise BulkZipBombError(
                "ZIP archive cumulative decompressed bytes exceed max_total_bytes"
            )
        b[:n] = chunk
        return n


def iter_dera_tsv_member(
    zf: zipfile.ZipFile,
    member_path: str,
    *,
    required_columns: tuple[str, ...],
    limits: SecDeraZipLimits,
    decomp_state: dict[str, int],
    scan_counts: dict[str, int] | None = None,
    table_key: str | None = None,
    predicate: Callable[[dict[str, str]], bool] | None = None,
    header_validator: Callable[[tuple[str, ...]], None] | None = None,
) -> Iterator[dict[str, str]]:
    """Stream-parse one TSV member with strict UTF-8, header, row-width, and bomb guards."""
    info = zf.getinfo(member_path)
    raw = zf.open(info, "r")
    bounded = _BoundedDecompressStream(
        raw,
        member_path,
        max_entry_bytes=limits.max_entry_bytes,
        max_total_bytes=limits.max_total_bytes,
        state=decomp_state,
    )
    with raw, io.BufferedReader(bounded) as buf:
        try:
            text = io.TextIOWrapper(buf, encoding="utf-8", newline="")
            reader = csv.DictReader(text, delimiter="\t")
            if not reader.fieldnames:
                raise SchemaMismatchError(f"missing TSV header in {member_path!r}")
            columns = tuple(str(c).strip().upper() for c in reader.fieldnames)
            if len(set(columns)) != len(columns):
                raise SchemaMismatchError(f"duplicate TSV header column in {member_path!r}")
            missing = set(required_columns) - set(columns)
            if missing:
                raise SchemaMismatchError(
                    f"missing required TSV column(s) in {member_path!r}: {sorted(missing)}"
                )
            if header_validator is not None:
                header_validator(columns)
            for raw_row in reader:
                if None in raw_row or any(val is None for val in raw_row.values()):
                    raise SchemaMismatchError(f"malformed TSV row column count in {member_path!r}")
                row = {columns[i]: cast(str, val) for i, val in enumerate(raw_row.values())}
                if scan_counts is not None and table_key is not None:
                    scan_counts[table_key] = scan_counts.get(table_key, 0) + 1
                if predicate is not None and not predicate(row):
                    continue
                yield row
        except UnicodeDecodeError as exc:
            raise SchemaMismatchError(f"invalid UTF-8 in {member_path!r}") from exc
        except csv.Error as exc:
            raise SchemaMismatchError(f"invalid TSV framing in {member_path!r}") from exc


def parse_sec_accession(raw: str | None) -> str:
    val = raw or ""
    if not _ACCESSION_RE.fullmatch(val):
        raise SchemaMismatchError(f"invalid SEC accession number: {raw!r}")
    return val


def parse_sec_cik_optional(raw: str | None, field_name: str = "CIK") -> str | None:
    if raw is None or raw == "":
        return None
    val = raw.strip()
    if not val:
        return None
    if not val.isascii() or not val.isdigit() or not 1 <= len(val) <= 10:
        raise SchemaMismatchError(f"invalid SEC {field_name}: {raw!r}")
    return val.zfill(10)


def parse_sec_cik_required(raw: str | None, field_name: str = "CIK") -> str:
    parsed = parse_sec_cik_optional(raw, field_name)
    if parsed is None:
        raise SchemaMismatchError(f"missing required SEC {field_name}")
    return parsed


def normalize_sec_cik_filter(ciks: Iterable[str | int] | None) -> tuple[str, ...] | None:
    """Validate and zero-pad an explicit CIK allowlist."""
    if ciks is None:
        return None
    cleaned: set[str] = set()
    for raw in ciks:
        if isinstance(raw, bool):
            raise TypeError(f"invalid CIK filter: {raw!r}")
        val = str(raw).strip()
        if not val.isascii() or not val.isdigit() or not 1 <= len(val) <= 10:
            raise ValueError(f"invalid CIK filter: {raw!r}")
        cleaned.add(val.zfill(10))
    if not cleaned:
        raise ValueError("ciks filter cannot be empty when specified")
    return tuple(sorted(cleaned))


def parse_sec_date_optional(raw: str | None) -> date | None:
    if raw is None or raw == "":
        return None
    return parse_sec_date(raw)


def parse_sec_date_required(raw: str | None, field_name: str) -> date:
    parsed = parse_sec_date_optional(raw)
    if parsed is None:
        raise SchemaMismatchError(f"missing required SEC date {field_name}")
    return parsed


def parse_sec_decimal_optional(raw: str | None, field_name: str) -> Decimal | None:
    if raw is None or raw == "":
        return None
    if not _FIXED_RE.fullmatch(raw):
        raise SchemaMismatchError(f"invalid SEC decimal in {field_name}: {raw!r}")
    try:
        parsed = Decimal(raw)
    except InvalidOperation as exc:
        raise SchemaMismatchError(f"invalid SEC decimal in {field_name}") from exc
    if not parsed.is_finite():
        raise SchemaMismatchError(f"non-finite SEC decimal in {field_name}")
    return parsed


def parse_sec_int_optional(raw: str | None, field_name: str) -> int | None:
    if raw is None or raw == "":
        return None
    if not _INT_RE.fullmatch(raw):
        raise SchemaMismatchError(f"invalid SEC integer in {field_name}: {raw!r}")
    return int(raw)


def parse_sec_int_required(raw: str | None, field_name: str) -> int:
    parsed = parse_sec_int_optional(raw, field_name)
    if parsed is None:
        raise SchemaMismatchError(f"missing required SEC integer {field_name}")
    return parsed


def parse_sec_bool_optional(raw: str | None, field_name: str) -> bool | None:
    if raw is None or raw == "":
        return None
    low = raw.strip().lower()
    if low in _BOOL_TRUE:
        return True
    if low in _BOOL_FALSE:
        return False
    raise SchemaMismatchError(f"invalid SEC boolean in {field_name}: {raw!r}")


def optional_str(raw: str | None) -> str | None:
    return None if raw is None or raw == "" else raw


def validate_dera_availability_policy(policy: str, lag_days: int | None) -> None:
    """Validate DERA bulk availability policy (no EDGAR acceptance timestamps exist)."""
    if policy == "accepted-at-plus-lag":
        raise ValueError(
            "accepted-at-plus-lag is unavailable for SEC DERA Form 4/13F bulk ZIPs "
            "(no ACCEPTANCE_DATETIME); use observation-only or filing-date-plus-lag"
        )
    if policy not in {"observation-only", "filing-date-plus-lag"}:
        raise ValueError(f"invalid availability policy: {policy!r}")
    if policy == "observation-only" and lag_days is not None:
        raise ValueError("lag-days is invalid for observation-only")
    if policy == "filing-date-plus-lag" and (
        lag_days is None or type(lag_days) is not int or not 0 <= lag_days <= 30
    ):
        raise ValueError("lag-days must be an integer in 0..30 for filing-date-plus-lag")


def compute_dera_availability(
    filing_date: date | None,
    observed_at: datetime,
    *,
    policy: str,
    lag_days: int | None,
) -> MappingProxyType[str, Any]:
    """Build explicit PIT availability metadata without fabricating intraday timestamps."""
    validate_dera_availability_policy(policy, lag_days)
    if observed_at.tzinfo is None or observed_at.utcoffset() is None:
        raise ValueError("observed_at must be timezone-aware")
    obs = observed_at.astimezone(UTC)
    if policy == "observation-only":
        return MappingProxyType(
            {
                "availability_anchor": obs,
                "availability_date": None,
                "availability_basis": "PROVIDER_FIRST_OBSERVED",
                "availability_precision": "TIMESTAMP",
                "availability_policy": "OBSERVATION_ONLY_V1",
                "availability_lag_days": 0,
            }
        )
    assert lag_days is not None
    avail_date = filing_date + timedelta(days=lag_days) if filing_date is not None else None
    return MappingProxyType(
        {
            "availability_anchor": None,
            "availability_date": avail_date,
            "availability_basis": "INFERRED_SCHEDULE" if avail_date is not None else "UNKNOWN",
            "availability_precision": "DATE" if avail_date is not None else "UNKNOWN",
            "availability_policy": "FILING_DATE_PLUS_LAG_V1",
            "availability_lag_days": lag_days,
        }
    )


__all__ = [
    "compute_dera_availability",
    "iter_dera_tsv_member",
    "normalize_sec_cik_filter",
    "optional_str",
    "parse_sec_accession",
    "parse_sec_bool_optional",
    "parse_sec_cik_optional",
    "parse_sec_cik_required",
    "parse_sec_date_optional",
    "parse_sec_date_required",
    "parse_sec_decimal_optional",
    "parse_sec_int_optional",
    "parse_sec_int_required",
    "validate_dera_availability_policy",
]

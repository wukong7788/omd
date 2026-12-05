"""Typed manifest and coverage contracts for published yfinance daily-bar snapshots."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from types import MappingProxyType
from typing import Any

from .endpoints import (
    YFinanceAdjustmentMode,
    YFinanceCoveragePolicy,
    validate_yfinance_symbol,
)
from .errors import CoverageError, SchemaMismatchError

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX32_RE = re.compile(r"^[0-9a-f]{32}$")
_REQUIRED_PARQUET_FILES = ("daily_bars.parquet", "corporate_actions.parquet")
_ALLOWED_FILES = frozenset({*_REQUIRED_PARQUET_FILES, "analyst_estimates.parquet"})

R10A0_SYMBOLS: tuple[str, ...] = (
    "SPY",
    "QQQ",
    "IWM",
    "XLK",
    "XLF",
    "XLE",
    "XLV",
    "SMH",
    "USMV",
    "TLT",
    "GLD",
    "SHY",
    "IEF",
)

US_DUAL_SYMBOLS: tuple[str, ...] = (
    *R10A0_SYMBOLS,
    "DBMF",
    "PDBC",
    "BIL",
)

_DEFAULT_START = date(2018, 1, 3)
_DBMF_LISTING_DATE = date(2019, 5, 8)


@dataclass(frozen=True)
class YFinanceSnapshotFileSpec:
    """Verified file metadata inside a published yfinance snapshot manifest."""

    bytes: int
    sha256: str
    rows: int


@dataclass(frozen=True)
class YFinanceSnapshotDatasetSpec:
    """Canonical dataset specification for a published yfinance R2 snapshot."""

    dataset: str
    schema_version: int
    symbols: tuple[str, ...]
    start_date: date
    symbol_start_dates: MappingProxyType[str, date]
    coverage_policy: YFinanceCoveragePolicy
    adjustment_mode: YFinanceAdjustmentMode = YFinanceAdjustmentMode.RAW_WITH_ADJ_CLOSE
    interval: str = "1d"
    repair: bool = False
    include_actions: bool = True
    require_positive_volume: bool = True
    default_r2_prefix: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "symbols", tuple(self.symbols))
        starts = MappingProxyType(dict(self.symbol_start_dates))
        if set(starts) != set(self.symbols):
            raise ValueError("symbol_start_dates keys must match symbols")
        if starts and min(starts.values()) != self.start_date:
            raise ValueError("start_date must equal earliest symbol_start_dates value")
        object.__setattr__(self, "symbol_start_dates", starts)


@dataclass(frozen=True)
class YFinanceSnapshotManifest:
    """Parsed and validated manifest for an immutable yfinance R2 snapshot release."""

    schema_version: int
    dataset: str
    release_id: str
    release_path: str
    provider: str
    endpoint: str
    request_identity: str
    omd_version: str
    yfinance_version: str
    effective_parameters: MappingProxyType[str, Any]
    retrieved_at: datetime
    warnings: tuple[str, ...]
    start_date: date
    through_session: date
    coverage_policy: YFinanceCoveragePolicy
    volume_policy: str
    symbols: tuple[str, ...]
    symbol_start_dates: MappingProxyType[str, date]
    symbol_rows: MappingProxyType[str, int] | None
    bar_rows: int
    files: MappingProxyType[str, YFinanceSnapshotFileSpec]


R10A0_SNAPSHOT_DATASET = YFinanceSnapshotDatasetSpec(
    dataset="r10a0",
    schema_version=1,
    symbols=R10A0_SYMBOLS,
    start_date=_DEFAULT_START,
    symbol_start_dates=MappingProxyType(dict.fromkeys(R10A0_SYMBOLS, _DEFAULT_START)),
    coverage_policy=YFinanceCoveragePolicy.STRICT_EXPECTED_SESSIONS,
    require_positive_volume=True,
    default_r2_prefix="omd/yfinance/r10a0",
)

US_DUAL_SNAPSHOT_DATASET = YFinanceSnapshotDatasetSpec(
    dataset="us_dual",
    schema_version=2,
    symbols=US_DUAL_SYMBOLS,
    start_date=_DEFAULT_START,
    symbol_start_dates=MappingProxyType(
        {sym: (_DBMF_LISTING_DATE if sym == "DBMF" else _DEFAULT_START) for sym in US_DUAL_SYMBOLS}
    ),
    coverage_policy=YFinanceCoveragePolicy.EXPLICIT_COVERAGE_START,
    require_positive_volume=False,
    default_r2_prefix="omd/yfinance/us_dual",
)

SNAPSHOT_DATASETS: MappingProxyType[str, YFinanceSnapshotDatasetSpec] = MappingProxyType(
    {
        "r10a0": R10A0_SNAPSHOT_DATASET,
        "us_dual": US_DUAL_SNAPSHOT_DATASET,
    }
)


def get_yfinance_snapshot_dataset(name: str) -> YFinanceSnapshotDatasetSpec:
    """Return canonical snapshot dataset specification by name (case-insensitive)."""
    normalized = name.strip().lower()
    if normalized not in SNAPSHOT_DATASETS:
        available = ", ".join(sorted(SNAPSHOT_DATASETS))
        raise ValueError(f"Unknown yfinance snapshot dataset {name!r}. Available: {available}")
    return SNAPSHOT_DATASETS[normalized]


def _parse_strict_iso_date(value: Any, field_name: str) -> date:
    if not isinstance(value, str):
        raise SchemaMismatchError(f"Manifest field {field_name!r} must be an ISO YYYY-MM-DD string")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise SchemaMismatchError(
            f"Manifest field {field_name!r} is not a valid ISO date: {value!r}"
        ) from exc
    if parsed.isoformat() != value:
        raise SchemaMismatchError(f"Manifest field {field_name!r} must use YYYY-MM-DD format")
    return parsed


def _require_non_empty_str(payload: Mapping[str, Any], key: str) -> str:
    val = payload.get(key)
    if not isinstance(val, str) or not val.strip():
        raise SchemaMismatchError(f"Manifest field {key!r} must be a non-empty string")
    return val


def _require_strict_int(value: Any, field_name: str, *, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise SchemaMismatchError(f"Manifest field {field_name!r} must be an integer >= {minimum}")
    return value


def _parse_files(raw_files: Any, bar_rows: int) -> MappingProxyType[str, YFinanceSnapshotFileSpec]:
    if not isinstance(raw_files, Mapping):
        raise SchemaMismatchError("Manifest field 'files' must be a mapping")
    unknown_files = set(raw_files) - _ALLOWED_FILES
    if unknown_files:
        raise SchemaMismatchError(f"Manifest contains unexpected files: {sorted(unknown_files)}")
    for req_file in _REQUIRED_PARQUET_FILES:
        if req_file not in raw_files:
            raise SchemaMismatchError(f"Manifest is missing required file entry {req_file!r}")

    parsed: dict[str, YFinanceSnapshotFileSpec] = {}
    for name, entry in raw_files.items():
        if not isinstance(entry, Mapping) or set(entry) != {"bytes", "sha256", "rows"}:
            raise SchemaMismatchError(f"Manifest file entry {name!r} has invalid fields")
        size = _require_strict_int(entry["bytes"], f"files.{name}.bytes", minimum=1)
        sha = entry["sha256"]
        if not isinstance(sha, str) or not _HEX64_RE.fullmatch(sha):
            raise SchemaMismatchError(f"Manifest file entry {name!r} has invalid sha256")
        rows = _require_strict_int(entry["rows"], f"files.{name}.rows", minimum=0)
        parsed[str(name)] = YFinanceSnapshotFileSpec(bytes=size, sha256=sha, rows=rows)

    if parsed["daily_bars.parquet"].rows != bar_rows:
        raise SchemaMismatchError(
            "Manifest daily_bars.parquet rows does not match top-level bar_rows"
        )
    return MappingProxyType(parsed)


def _validate_effective_parameters(
    raw_params: Any,
    *,
    symbols: tuple[str, ...],
    start_date: date,
    schema_version: int,
) -> MappingProxyType[str, Any]:
    if not isinstance(raw_params, Mapping):
        raise SchemaMismatchError("Manifest field 'effective_parameters' must be a mapping")
    params = dict(raw_params)
    if schema_version >= 2:
        required_checks = {
            "interval": "1d",
            "adjustment_mode": YFinanceAdjustmentMode.RAW_WITH_ADJ_CLOSE.value,
            "repair": False,
            "keepna": True,
            "include_actions": True,
            "start_date": start_date.isoformat(),
        }
        for key, expected in required_checks.items():
            val = params.get(key)
            if type(val) is not type(expected) or val != expected:
                raise SchemaMismatchError(
                    f"Manifest effective_parameters[{key!r}] expected {expected!r}, got {val!r}"
                )
        ep_symbols = params.get("symbols")
        if not isinstance(ep_symbols, (list, tuple)) or tuple(ep_symbols) != symbols:
            raise SchemaMismatchError("Manifest effective_parameters['symbols'] mismatches symbols")
    return MappingProxyType(params)


def parse_yfinance_snapshot_manifest(
    payload: Mapping[str, Any] | str | bytes,
    *,
    expected_dataset: str | None = None,
    expected_schema_version: int | None = None,
    expected_yfinance_version: str | None = None,
) -> YFinanceSnapshotManifest:
    """Parse and validate an immutable yfinance R2 snapshot manifest (schema v1 or v2)."""
    if isinstance(payload, (str, bytes)):
        text = payload.decode("utf-8") if isinstance(payload, bytes) else payload
        try:
            loaded = json.loads(
                text,
                parse_constant=lambda bad: (_ for _ in ()).throw(
                    SchemaMismatchError(f"Non-finite JSON constant in manifest: {bad}")
                ),
            )
        except SchemaMismatchError:
            raise
        except (ValueError, UnicodeDecodeError) as exc:
            raise SchemaMismatchError("Manifest is not valid UTF-8 JSON") from exc
        if not isinstance(loaded, Mapping):
            raise SchemaMismatchError("Manifest JSON root must be an object")
        data: Mapping[str, Any] = loaded
    elif isinstance(payload, Mapping):
        data = payload
    else:
        raise SchemaMismatchError("Manifest payload must be a mapping, JSON string, or bytes")

    schema_version = _require_strict_int(data.get("schema_version"), "schema_version", minimum=1)
    if schema_version not in (1, 2):
        raise SchemaMismatchError(f"Unsupported manifest schema_version: {schema_version}")
    if expected_schema_version is not None and schema_version != expected_schema_version:
        raise SchemaMismatchError(
            f"Expected manifest schema_version {expected_schema_version}, got {schema_version}"
        )

    dataset = _require_non_empty_str(data, "dataset")
    if expected_dataset is not None and dataset != expected_dataset:
        raise SchemaMismatchError(
            f"Expected manifest dataset {expected_dataset!r}, got {dataset!r}"
        )

    start_date = _parse_strict_iso_date(data.get("start_date"), "start_date")
    through_session = _parse_strict_iso_date(data.get("through_session"), "through_session")
    if start_date > through_session:
        raise SchemaMismatchError("Manifest start_date must be <= through_session")

    release_id = _require_non_empty_str(data, "release_id")
    expected_prefix = f"{through_session.isoformat()}-"
    if not release_id.startswith(expected_prefix) or not _HEX32_RE.fullmatch(
        release_id.removeprefix(expected_prefix)
    ):
        raise SchemaMismatchError(f"Manifest release_id has invalid format: {release_id!r}")
    release_path = _require_non_empty_str(data, "release_path")
    if release_path != f"releases/{release_id}":
        raise SchemaMismatchError("Manifest release_path does not match release_id")

    provider = _require_non_empty_str(data, "provider")
    endpoint = _require_non_empty_str(data, "endpoint")
    if provider != "yfinance" or endpoint != "daily_bars":
        raise SchemaMismatchError(
            f"Unexpected manifest provider/endpoint: {provider!r}/{endpoint!r}"
        )

    request_identity = _require_non_empty_str(data, "request_identity")
    omd_version = _require_non_empty_str(data, "omd_version")
    yfinance_version = _require_non_empty_str(data, "yfinance_version")
    if expected_yfinance_version is not None and yfinance_version != expected_yfinance_version:
        raise SchemaMismatchError(
            f"Expected yfinance_version {expected_yfinance_version!r}, got {yfinance_version!r}"
        )

    retrieved_raw = _require_non_empty_str(data, "retrieved_at")
    try:
        retrieved_at = datetime.fromisoformat(retrieved_raw)
    except ValueError as exc:
        raise SchemaMismatchError("Manifest retrieved_at is not valid ISO datetime") from exc
    if retrieved_at.tzinfo is None or retrieved_at.utcoffset() is None:
        raise SchemaMismatchError("Manifest retrieved_at must be timezone-aware")

    raw_warnings = data.get("warnings", [])
    if not isinstance(raw_warnings, (list, tuple)) or not all(
        isinstance(w, str) for w in raw_warnings
    ):
        raise SchemaMismatchError("Manifest field 'warnings' must be a list of strings")
    warnings = tuple(raw_warnings)

    raw_symbols = data.get("symbols")
    if (
        not isinstance(raw_symbols, (list, tuple))
        or not raw_symbols
        or not all(isinstance(s, str) for s in raw_symbols)
    ):
        raise SchemaMismatchError("Manifest field 'symbols' must be a non-empty list of strings")
    try:
        symbols = tuple(validate_yfinance_symbol(s) for s in raw_symbols)
    except ValueError as exc:
        raise SchemaMismatchError(f"Manifest contains invalid symbol: {exc}") from exc
    if len(set(symbols)) != len(symbols):
        raise SchemaMismatchError("Manifest field 'symbols' contains duplicates")

    effective_parameters = _validate_effective_parameters(
        data.get("effective_parameters"),
        symbols=symbols,
        start_date=start_date,
        schema_version=schema_version,
    )

    bar_rows = _require_strict_int(data.get("bar_rows"), "bar_rows", minimum=1)
    files = _parse_files(data.get("files"), bar_rows)

    if schema_version == 1:
        raw_policy = data.get("coverage_policy")
        if (
            raw_policy is not None
            and raw_policy != YFinanceCoveragePolicy.STRICT_EXPECTED_SESSIONS.value
        ):
            raise SchemaMismatchError(f"Manifest v1 has unexpected coverage_policy: {raw_policy!r}")
        coverage_policy = YFinanceCoveragePolicy.STRICT_EXPECTED_SESSIONS
        volume_policy = str(data.get("volume_policy", "POSITIVE"))
        if volume_policy != "POSITIVE":
            raise SchemaMismatchError(
                f"Manifest v1 has unexpected volume_policy: {volume_policy!r}"
            )
        symbol_start_dates = MappingProxyType(dict.fromkeys(symbols, start_date))
        symbol_rows = None
    else:
        raw_policy = data.get("coverage_policy")
        if raw_policy != YFinanceCoveragePolicy.EXPLICIT_COVERAGE_START.value:
            raise SchemaMismatchError(
                f"Manifest v2 requires coverage_policy='EXPLICIT_COVERAGE_START', got {raw_policy!r}"
            )
        coverage_policy = YFinanceCoveragePolicy.EXPLICIT_COVERAGE_START
        raw_vol_policy = data.get("volume_policy")
        if raw_vol_policy not in ("POSITIVE", "NON_NEGATIVE"):
            raise SchemaMismatchError(
                "Manifest v2 requires volume_policy in ('POSITIVE', 'NON_NEGATIVE'), "
                f"got {raw_vol_policy!r}"
            )
        volume_policy = str(raw_vol_policy)

        raw_starts = data.get("symbol_start_dates")
        if not isinstance(raw_starts, Mapping) or set(raw_starts) != set(symbols):
            raise SchemaMismatchError(
                "Manifest v2 'symbol_start_dates' must map every symbol in 'symbols'"
            )
        parsed_starts: dict[str, date] = {}
        for sym in symbols:
            sym_start = _parse_strict_iso_date(raw_starts[sym], f"symbol_start_dates.{sym}")
            if not (start_date <= sym_start <= through_session):
                raise SchemaMismatchError(
                    f"Manifest symbol_start_dates[{sym!r}]={sym_start} outside [{start_date}, {through_session}]"
                )
            parsed_starts[sym] = sym_start
        if min(parsed_starts.values()) != start_date:
            raise SchemaMismatchError(
                "Manifest v2 'start_date' must equal earliest symbol_start_dates value"
            )
        symbol_start_dates = MappingProxyType(parsed_starts)

        raw_sym_rows = data.get("symbol_rows")
        if not isinstance(raw_sym_rows, Mapping) or set(raw_sym_rows) != set(symbols):
            raise SchemaMismatchError(
                "Manifest v2 'symbol_rows' must map every symbol in 'symbols'"
            )
        parsed_sym_rows = {
            sym: _require_strict_int(raw_sym_rows[sym], f"symbol_rows.{sym}", minimum=1)
            for sym in symbols
        }
        if sum(parsed_sym_rows.values()) != bar_rows:
            raise SchemaMismatchError("Manifest v2 bar_rows must equal sum(symbol_rows.values())")
        symbol_rows = MappingProxyType(parsed_sym_rows)

    return YFinanceSnapshotManifest(
        schema_version=schema_version,
        dataset=dataset,
        release_id=release_id,
        release_path=release_path,
        provider=provider,
        endpoint=endpoint,
        request_identity=request_identity,
        omd_version=omd_version,
        yfinance_version=yfinance_version,
        effective_parameters=effective_parameters,
        retrieved_at=retrieved_at,
        warnings=warnings,
        start_date=start_date,
        through_session=through_session,
        coverage_policy=coverage_policy,
        volume_policy=volume_policy,
        symbols=symbols,
        symbol_start_dates=symbol_start_dates,
        symbol_rows=symbol_rows,
        bar_rows=bar_rows,
        files=files,
    )


def _parse_session_date(value: date | datetime | str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value).strip())


def validate_yfinance_snapshot_coverage(
    manifest: YFinanceSnapshotManifest,
    sessions: Sequence[date | datetime | str],
) -> None:
    """Validate manifest per-symbol row counts against XNYS trading sessions."""
    expected_dates = sorted({_parse_session_date(s) for s in sessions})
    if not expected_dates:
        raise CoverageError("Expected XNYS sessions cannot be empty")
    if (
        expected_dates[0] < manifest.start_date
        or expected_dates[-1] != manifest.through_session
        or any(sym_start < expected_dates[0] for sym_start in manifest.symbol_start_dates.values())
    ):
        raise CoverageError(
            f"Expected XNYS sessions [{expected_dates[0]}, {expected_dates[-1]}] "
            f"do not match manifest [{manifest.start_date}, {manifest.through_session}]"
        )

    if manifest.symbol_rows is None:
        expected_total = len(manifest.symbols) * len(expected_dates)
        if manifest.bar_rows != expected_total:
            raise CoverageError(
                f"Manifest v1 bar_rows={manifest.bar_rows} != expected {expected_total}"
            )
        return

    for sym in manifest.symbols:
        sym_start = manifest.symbol_start_dates[sym]
        expected_count = sum(1 for session_dt in expected_dates if session_dt >= sym_start)
        actual_count = manifest.symbol_rows[sym]
        if expected_count <= 0 or actual_count != expected_count:
            raise CoverageError(
                f"Manifest symbol_rows[{sym!r}]={actual_count} != expected {expected_count} "
                f"from {sym_start} through {manifest.through_session}"
            )
    if sum(manifest.symbol_rows.values()) != manifest.bar_rows:
        raise CoverageError("Manifest bar_rows does not equal sum(symbol_rows.values())")


__all__ = [
    "R10A0_SNAPSHOT_DATASET",
    "R10A0_SYMBOLS",
    "SNAPSHOT_DATASETS",
    "US_DUAL_SNAPSHOT_DATASET",
    "US_DUAL_SYMBOLS",
    "YFinanceSnapshotDatasetSpec",
    "YFinanceSnapshotFileSpec",
    "YFinanceSnapshotManifest",
    "get_yfinance_snapshot_dataset",
    "parse_yfinance_snapshot_manifest",
    "validate_yfinance_snapshot_coverage",
]

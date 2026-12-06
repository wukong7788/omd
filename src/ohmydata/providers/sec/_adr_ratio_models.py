"""Typed data models and PIT-safe lookup table for SEC FPI/ADR share ratios."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from types import MappingProxyType
from typing import Any

from ._adr_ratio_parser import SecAdrRatioStatus
from ._bulk_zip_models import SecBulkArchiveProvenance
from ._companyfacts_models import normalize_sec_cik
from .adr_metadata import SecShareBasis

ADR_RATIOS_DATASET_SCHEMA = "sec-adr-ratios-v1"
ADR_RATIOS_WRITER_PROFILE = "sec-adr-ratios-parquet-v1"
_ACCESSION_RE = re.compile(r"^[0-9]{10}-[0-9]{2}-[0-9]{6}$")
_FPI_FORMS = frozenset({"20-F", "20-F/A", "40-F", "40-F/A", "6-K", "6-K/A"})


def _ensure_utc(value: datetime, name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be a timezone-aware datetime")
    return value.astimezone(UTC)


@dataclass(frozen=True)
class SecAdrRatioRecord:
    """Immutable PIT observation of one SEC filing's ADS-to-ordinary-share ratio."""

    cik: str
    symbols: tuple[str, ...]
    form: str
    accession_number: str
    filing_date: date
    period_end: date
    accepted_at: datetime
    primary_document: str | None
    document_url: str | None
    status: SecAdrRatioStatus
    ordinary_shares_per_adr: Decimal | None
    share_basis: SecShareBasis
    ratio_source: str | None
    matched_snippet: str | None = None
    candidate_ratios: tuple[Decimal, ...] = ()
    verified_at: datetime | None = None
    error_type: str | None = None
    error_message: str | None = None

    def __post_init__(self) -> None:
        norm_cik = normalize_sec_cik(self.cik)
        object.__setattr__(self, "cik", norm_cik)
        object.__setattr__(
            self,
            "symbols",
            tuple(s.strip().upper() for s in self.symbols if isinstance(s, str) and s.strip()),
        )
        if not isinstance(self.form, str) or not self.form.strip():
            raise ValueError("form must be a non-empty string")
        object.__setattr__(self, "form", self.form.strip().upper())
        if (
            not isinstance(self.accession_number, str)
            or _ACCESSION_RE.fullmatch(self.accession_number) is None
        ):
            raise ValueError("accession_number must be a valid SEC accession")
        if type(self.filing_date) is not date or type(self.period_end) is not date:
            raise TypeError("filing_date and period_end must be datetime.date")
        object.__setattr__(self, "accepted_at", _ensure_utc(self.accepted_at, "accepted_at"))
        if self.verified_at is not None:
            object.__setattr__(self, "verified_at", _ensure_utc(self.verified_at, "verified_at"))
        if not isinstance(self.status, SecAdrRatioStatus):
            raise TypeError("status must be a SecAdrRatioStatus")
        if not isinstance(self.share_basis, SecShareBasis):
            raise TypeError("share_basis must be a SecShareBasis")

        if self.status in {SecAdrRatioStatus.RESOLVED, SecAdrRatioStatus.DIRECT_ORDINARY}:
            if (
                not isinstance(self.ordinary_shares_per_adr, Decimal)
                or not self.ordinary_shares_per_adr.is_finite()
                or self.ordinary_shares_per_adr <= 0
            ):
                raise ValueError(
                    "RESOLVED/DIRECT_ORDINARY records require positive finite ordinary_shares_per_adr"
                )
            if not isinstance(self.ratio_source, str) or not self.ratio_source.strip():
                raise ValueError("RESOLVED/DIRECT_ORDINARY records require non-empty ratio_source")
            object.__setattr__(self, "ratio_source", self.ratio_source.strip())
        elif self.ordinary_shares_per_adr is not None:
            raise ValueError(f"{self.status.value} records cannot carry ordinary_shares_per_adr")

    def to_payload(self) -> dict[str, Any]:
        return {
            "cik": self.cik,
            "symbols": list(self.symbols),
            "form": self.form,
            "accession_number": self.accession_number,
            "filing_date": self.filing_date.isoformat(),
            "period_end": self.period_end.isoformat(),
            "accepted_at": self.accepted_at.isoformat(),
            "primary_document": self.primary_document,
            "document_url": self.document_url,
            "status": self.status.value,
            "ordinary_shares_per_adr": (
                str(self.ordinary_shares_per_adr)
                if self.ordinary_shares_per_adr is not None
                else None
            ),
            "share_basis": self.share_basis.value,
            "ratio_source": self.ratio_source,
            "matched_snippet": self.matched_snippet,
            "candidate_ratios": [str(r) for r in self.candidate_ratios],
            "verified_at": self.verified_at.isoformat() if self.verified_at is not None else None,
            "error_type": self.error_type,
            "error_message": self.error_message,
        }

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> SecAdrRatioRecord:
        raw_ratio = payload.get("ordinary_shares_per_adr")
        raw_cands = payload.get("candidate_ratios") or ()
        raw_verified = payload.get("verified_at")
        return cls(
            cik=str(payload["cik"]),
            symbols=tuple(payload.get("symbols") or ()),
            form=str(payload["form"]),
            accession_number=str(payload["accession_number"]),
            filing_date=date.fromisoformat(str(payload["filing_date"])),
            period_end=date.fromisoformat(str(payload["period_end"])),
            accepted_at=datetime.fromisoformat(str(payload["accepted_at"])),
            primary_document=payload.get("primary_document"),
            document_url=payload.get("document_url"),
            status=SecAdrRatioStatus(str(payload["status"])),
            ordinary_shares_per_adr=Decimal(str(raw_ratio)) if raw_ratio is not None else None,
            share_basis=SecShareBasis(str(payload["share_basis"])),
            ratio_source=payload.get("ratio_source"),
            matched_snippet=payload.get("matched_snippet"),
            candidate_ratios=tuple(Decimal(str(c)) for c in raw_cands),
            verified_at=datetime.fromisoformat(str(raw_verified)) if raw_verified else None,
            error_type=payload.get("error_type"),
            error_message=payload.get("error_message"),
        )


@dataclass(frozen=True)
class SecAdrRatioCikOutcome:
    """Explicit coverage and error summary for one requested CIK."""

    cik: str
    status: str  # RESOLVED | PARTIAL | UNRESOLVED | EMPTY | MISSING_SUBMISSIONS | FAILED
    entity_name: str | None = None
    symbols: tuple[str, ...] = ()
    filings_discovered: int = 0
    resolved_count: int = 0
    direct_ordinary_count: int = 0
    ambiguous_count: int = 0
    unknown_count: int = 0
    failed_count: int = 0
    latest_status: str = "EMPTY"
    latest_ratio: Decimal | None = None
    error_type: str | None = None
    error_message: str | None = None


@dataclass(frozen=True)
class SecAdrRatioResolution:
    """PIT lookup result binding one fundamental row to an ADR ratio decision."""

    status: str
    ordinary_shares_per_adr: Decimal | None
    source_share_basis: SecShareBasis
    ratio_source: str | None
    source_accession: str | None
    source_accepted_at: datetime | None
    source_document_url: str | None
    lookup_mode: str


class SecAdrRatioTable:
    """Immutable, strictly causal PIT lookup table for SEC FPI/ADR share ratios."""

    __slots__ = ("_by_cik", "_by_cik_accn", "_record_count")

    def __init__(
        self,
        by_cik: Mapping[str, tuple[SecAdrRatioRecord, ...]],
        by_cik_accn: Mapping[tuple[str, str], SecAdrRatioRecord],
        record_count: int,
    ) -> None:
        self._by_cik = MappingProxyType(dict(by_cik))
        self._by_cik_accn = MappingProxyType(dict(by_cik_accn))
        self._record_count = record_count

    @classmethod
    def from_records(cls, records: Iterable[SecAdrRatioRecord]) -> SecAdrRatioTable:
        by_key: dict[tuple[str, str], SecAdrRatioRecord] = {}
        for rec in records:
            if not isinstance(rec, SecAdrRatioRecord):
                raise TypeError("records must contain SecAdrRatioRecord instances")
            key = (rec.cik, rec.accession_number)
            existing = by_key.get(key)
            if existing is not None:
                if existing != rec:
                    raise ValueError(
                        f"conflicting duplicate ADR ratio record for ({rec.cik}, {rec.accession_number})"
                    )
                continue
            by_key[key] = rec

        grouped: dict[str, list[SecAdrRatioRecord]] = {}
        for rec in by_key.values():
            grouped.setdefault(rec.cik, []).append(rec)

        by_cik: dict[str, tuple[SecAdrRatioRecord, ...]] = {}
        total = 0
        for cik in sorted(grouped):
            ordered = tuple(
                sorted(grouped[cik], key=lambda item: (item.accepted_at, item.accession_number))
            )
            by_cik[cik] = ordered
            total += len(ordered)
        return cls(by_cik, by_key, total)

    @property
    def ciks(self) -> tuple[str, ...]:
        return tuple(self._by_cik.keys())

    @property
    def record_count(self) -> int:
        return self._record_count

    def __len__(self) -> int:
        return self._record_count

    def iter_records(self) -> tuple[SecAdrRatioRecord, ...]:
        out: list[SecAdrRatioRecord] = []
        for cik in self._by_cik:
            out.extend(self._by_cik[cik])
        return tuple(out)

    def _from_record(
        self, rec: SecAdrRatioRecord, *, lookup_mode: str, source_suffix: str = ""
    ) -> SecAdrRatioResolution:
        src = (
            f"{rec.ratio_source}{source_suffix}"
            if rec.ratio_source and source_suffix
            else rec.ratio_source
        )
        return SecAdrRatioResolution(
            status=rec.status.value,
            ordinary_shares_per_adr=rec.ordinary_shares_per_adr,
            source_share_basis=rec.share_basis,
            ratio_source=src,
            source_accession=rec.accession_number,
            source_accepted_at=rec.accepted_at,
            source_document_url=rec.document_url,
            lookup_mode=lookup_mode,
        )

    def _resolve_record_or_amendment_base(
        self,
        rec: SecAdrRatioRecord,
        norm_cik: str,
        *,
        lookup_mode: str,
    ) -> SecAdrRatioResolution:
        if rec.status in {SecAdrRatioStatus.RESOLVED, SecAdrRatioStatus.DIRECT_ORDINARY}:
            return self._from_record(rec, lookup_mode=lookup_mode)
        if rec.status in {SecAdrRatioStatus.AMBIGUOUS, SecAdrRatioStatus.FETCH_FAILED}:
            return self._from_record(rec, lookup_mode=lookup_mode)
        if rec.form.endswith("/A"):
            prior_same_period = [
                r
                for r in self._by_cik.get(norm_cik, ())
                if r.accepted_at < rec.accepted_at and r.period_end == rec.period_end
            ]
            for candidate in reversed(prior_same_period):
                if candidate.status in {
                    SecAdrRatioStatus.RESOLVED,
                    SecAdrRatioStatus.DIRECT_ORDINARY,
                }:
                    return self._from_record(
                        candidate,
                        lookup_mode="amendment_same_period",
                        source_suffix="+inherited_base_period",
                    )
                if candidate.status in {
                    SecAdrRatioStatus.AMBIGUOUS,
                    SecAdrRatioStatus.FETCH_FAILED,
                }:
                    return self._from_record(candidate, lookup_mode="amendment_same_period")
        return self._from_record(rec, lookup_mode=lookup_mode)

    def lookup_for_filing(
        self,
        cik: str,
        *,
        accession_number: str,
        accepted_at: datetime,
        form: str | None = None,
        report_date: date | None = None,
    ) -> SecAdrRatioResolution:
        """Resolve PIT-safe ADR ratio for a filing without ever looking past ``accepted_at``."""
        norm_cik = normalize_sec_cik(cik)
        accepted_utc = _ensure_utc(accepted_at, "accepted_at")
        norm_form = form.strip().upper() if isinstance(form, str) else ""

        exact = self._by_cik_accn.get((norm_cik, accession_number))
        if exact is not None and exact.accepted_at <= accepted_utc:
            return self._resolve_record_or_amendment_base(
                exact, norm_cik, lookup_mode="exact_accession"
            )

        if norm_form and norm_form not in _FPI_FORMS:
            return SecAdrRatioResolution(
                status="NOT_APPLICABLE",
                ordinary_shares_per_adr=None,
                source_share_basis=SecShareBasis.ORDINARY_SHARES,
                ratio_source=None,
                source_accession=None,
                source_accepted_at=None,
                source_document_url=None,
                lookup_mode="not_applicable_form",
            )

        prior = [r for r in self._by_cik.get(norm_cik, ()) if r.accepted_at <= accepted_utc]
        if prior:
            return self._resolve_record_or_amendment_base(
                prior[-1], norm_cik, lookup_mode="prior_pit_filing"
            )

        if not norm_form:
            return SecAdrRatioResolution(
                status="NOT_APPLICABLE",
                ordinary_shares_per_adr=None,
                source_share_basis=SecShareBasis.ORDINARY_SHARES,
                ratio_source=None,
                source_accession=None,
                source_accepted_at=None,
                source_document_url=None,
                lookup_mode="not_in_adr_table",
            )

        return SecAdrRatioResolution(
            status=SecAdrRatioStatus.UNKNOWN.value,
            ordinary_shares_per_adr=None,
            source_share_basis=SecShareBasis.UNKNOWN,
            ratio_source=None,
            source_accession=None,
            source_accepted_at=None,
            source_document_url=None,
            lookup_mode="pit_unavailable",
        )


@dataclass(frozen=True)
class SecAdrRatioBuildResult:
    """Aggregate result of building a PIT ADR ratio table from submissions.zip."""

    table: SecAdrRatioTable
    outcomes: tuple[SecAdrRatioCikOutcome, ...]
    submissions_archive: SecBulkArchiveProvenance
    filters: dict[str, Any]


__all__ = [
    "ADR_RATIOS_DATASET_SCHEMA",
    "ADR_RATIOS_WRITER_PROFILE",
    "SecAdrRatioBuildResult",
    "SecAdrRatioCikOutcome",
    "SecAdrRatioRecord",
    "SecAdrRatioResolution",
    "SecAdrRatioTable",
]

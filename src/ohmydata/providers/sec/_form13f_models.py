"""Typed models, period/window resolution, and request specs for SEC DERA Form 13F bulk ZIPs."""

from __future__ import annotations

import calendar
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import StrEnum

from ...core import FetchProvenance, RequestSpec
from ...core.snapshot import SnapshotRef
from ._dera_parse import normalize_sec_cik_filter
from .endpoints import SecEmptyPolicy

FORM13F_MIN_QUARTER = (2013, 2)
FORM13F_LAST_QUARTER_ARCHIVE = (2023, 4)
FORM13F_VALUE_DOLLARS_FILING_DATE = date(2023, 1, 3)
FORM13F_DSI_START_DATE = date(2026, 6, 1)

DEFAULT_FORM13F_FORMS: tuple[str, ...] = ("13F-HR", "13F-HR/A", "13F-NT", "13F-NT/A")
SUPPORTED_FORM13F_FORMS: frozenset[str] = frozenset(DEFAULT_FORM13F_FORMS)
FORM13F_SNAPSHOT_SERIALIZATION = "sec-form13f-zip-v1"
FORM13F_PARSER_VERSION = "1"

_QUARTER_RE = re.compile(r"^(\d{4})q([1-4])$", re.ASCII)
_WINDOW_RE = re.compile(r"^(\d{2})([a-z]{3})(\d{4})-(\d{2})([a-z]{3})(\d{4})$", re.ASCII)
_MONTHS = (
    "jan",
    "feb",
    "mar",
    "apr",
    "may",
    "jun",
    "jul",
    "aug",
    "sep",
    "oct",
    "nov",
    "dec",
)
_MONTH_TO_NUM = {m: idx for idx, m in enumerate(_MONTHS, 1)}


class Form13fValueUnit(StrEnum):
    """SEC Form 13F INFOTABLE.VALUE / SUMMARYPAGE.TABLEVALUETOTAL reporting unit."""

    USD_THOUSANDS = "USD_THOUSANDS"
    USD_DOLLARS = "USD_DOLLARS"


def classify_form13f_value_unit(filing_date: date) -> tuple[str, int]:
    """Return ``(value_unit, scale_to_usd)`` for a Form 13F filing by EDGAR filing date.

    Starting January 3, 2023 (EDGAR Release 22.4.1), SEC switched Form 13F
    ``VALUE`` and ``TABLEVALUETOTAL`` from thousands of dollars to whole dollars
    for all filings submitted on or after ``2023-01-03``, regardless of
    ``PERIODOFREPORT``.
    """
    if filing_date < FORM13F_VALUE_DOLLARS_FILING_DATE:
        return Form13fValueUnit.USD_THOUSANDS.value, 1000
    return Form13fValueUnit.USD_DOLLARS.value, 1


def normalize_form13f_forms(forms: Iterable[str]) -> tuple[str, ...]:
    resolved: set[str] = set()
    for raw in forms:
        if type(raw) is not str:
            raise TypeError("form entries must be strings")
        token = raw.strip().upper()
        if token not in SUPPORTED_FORM13F_FORMS:
            raise ValueError(f"unsupported Form 13F submission type: {raw!r}")
        resolved.add(token)
    if not resolved:
        raise ValueError("at least one Form 13F submission type must be selected")
    return tuple(sorted(resolved))


def _fmt_sec_window_date(d: date) -> str:
    return f"{d.day:02d}{_MONTHS[d.month - 1]}{d.year:04d}"


def _quarter_bounds(year: int, quarter: int) -> tuple[date, date]:
    start_m = (quarter - 1) * 3 + 1
    end_m = quarter * 3
    return (
        date(year, start_m, 1),
        date(year, end_m, calendar.monthrange(year, end_m)[1]),
    )


@dataclass(frozen=True)
class Form13fPeriod:
    """Canonical SEC DERA Form 13F archive period (2013q2..2023q4 or 2024+ filing window)."""

    period_key: str
    window_start: date
    window_end: date
    year: int | None = None
    quarter: int | None = None

    def __post_init__(self) -> None:
        if self.window_start < date(2013, 4, 1) or self.window_end < self.window_start:
            raise ValueError("invalid Form 13F period bounds")
        if self.year is not None and self.quarter is not None:
            if (self.year, self.quarter) < FORM13F_MIN_QUARTER or (
                self.year,
                self.quarter,
            ) > FORM13F_LAST_QUARTER_ARCHIVE:
                raise ValueError("quarterly Form 13F archive exists only for 2013q2..2023q4")
            expected_key = f"{self.year}q{self.quarter}"
            if self.period_key != expected_key:
                raise ValueError("Form 13F period_key mismatch")
        else:
            expected_key = (
                f"{_fmt_sec_window_date(self.window_start)}-{_fmt_sec_window_date(self.window_end)}"
            )
            if self.period_key != expected_key or not _is_canonical_2024_plus_window(
                self.window_start, self.window_end
            ):
                raise ValueError(f"invalid 2024+ Form 13F filing window: {self.period_key!r}")

    def __str__(self) -> str:
        return self.period_key

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, Form13fPeriod):
            return NotImplemented
        return (self.window_start, self.window_end) < (other.window_start, other.window_end)

    @property
    def filename(self) -> str:
        return f"{self.period_key}_form13f.zip"

    @property
    def source_urls(self) -> tuple[str, ...]:
        sd = f"https://www.sec.gov/files/structureddata/data/form-13f-data-sets/{self.filename}"
        dsi = (
            "https://www.sec.gov/files/datastandardsinnovation/data/form-13f-data-sets/"
            f"{self.filename}"
        )
        return (dsi, sd) if self.window_start >= FORM13F_DSI_START_DATE else (sd, dsi)

    @property
    def source_url(self) -> str:
        return self.source_urls[0]

    @classmethod
    def parse(cls, value: str) -> Form13fPeriod:
        if type(value) is not str:
            raise ValueError("period must be a string")
        token = value.strip().lower()
        q_match = _QUARTER_RE.fullmatch(token)
        if q_match is not None:
            year, quarter = int(q_match.group(1)), int(q_match.group(2))
            if (year, quarter) < FORM13F_MIN_QUARTER:
                raise ValueError("Form 13F period must be >= 2013q2")
            if (year, quarter) > FORM13F_LAST_QUARTER_ARCHIVE:
                raise ValueError(
                    "SEC replaced YYYYqN Form 13F ZIPs after 2023q4 with filing-window archives "
                    "(e.g. 01jan2024-29feb2024); use form13f_period_range for quarter spans"
                )
            ws, we = _quarter_bounds(year, quarter)
            return cls(f"{year}q{quarter}", ws, we, year=year, quarter=quarter)
        w_match = _WINDOW_RE.fullmatch(token)
        if w_match is not None:
            d1, m1, y1, d2, m2, y2 = w_match.groups()
            if m1 not in _MONTH_TO_NUM or m2 not in _MONTH_TO_NUM:
                raise ValueError(f"invalid month in Form 13F period: {value!r}")
            try:
                ws = date(int(y1), _MONTH_TO_NUM[m1], int(d1))
                we = date(int(y2), _MONTH_TO_NUM[m2], int(d2))
            except ValueError as exc:
                raise ValueError(f"invalid calendar date in Form 13F period: {value!r}") from exc
            return cls(token, ws, we)
        raise ValueError(
            "Form 13F period must be YYYYq[1-4] (2013q2..2023q4) or DDmmmYYYY-DDmmmYYYY (2024+)"
        )


def _is_canonical_2024_plus_window(ws: date, we: date) -> bool:
    if ws == date(2024, 1, 1) and we == date(2024, 2, 29):
        return True
    if ws < date(2024, 3, 1) or ws.year > 2100 or ws.day != 1 or ws.month not in (3, 6, 9, 12):
        return False
    end_y = ws.year + (1 if ws.month == 12 else 0)
    end_m = 2 if ws.month == 12 else ws.month + 2
    expected_we = date(end_y, end_m, calendar.monthrange(end_y, end_m)[1])
    return we == expected_we


def iter_form13f_periods_up_to(limit_date: date) -> tuple[Form13fPeriod, ...]:
    """Return all canonical SEC DERA Form 13F archive periods starting on or before ``limit_date``."""
    if limit_date < date(2013, 4, 1):
        return ()
    periods: list[Form13fPeriod] = []
    for year in range(2013, 2024):
        for q in range(1, 5):
            if (year, q) < FORM13F_MIN_QUARTER:
                continue
            ws, we = _quarter_bounds(year, q)
            if ws > limit_date:
                return tuple(periods)
            periods.append(Form13fPeriod(f"{year}q{q}", ws, we, year=year, quarter=q))
    if limit_date >= date(2024, 1, 1):
        periods.append(Form13fPeriod("01jan2024-29feb2024", date(2024, 1, 1), date(2024, 2, 29)))
    y, m = 2024, 3
    while y <= 2100:
        ws = date(y, m, 1)
        if ws > limit_date:
            break
        end_y = y + (1 if m == 12 else 0)
        end_m = 2 if m == 12 else m + 2
        we = date(end_y, end_m, calendar.monthrange(end_y, end_m)[1])
        periods.append(
            Form13fPeriod(f"{_fmt_sec_window_date(ws)}-{_fmt_sec_window_date(we)}", ws, we)
        )
        if m == 12:
            y, m = y + 1, 3
        else:
            m += 3
    return tuple(periods)


def _parse_bound_dates(token: str) -> tuple[date, date, bool]:
    low = token.strip().lower()
    q_match = _QUARTER_RE.fullmatch(low)
    if q_match is not None:
        year, quarter = int(q_match.group(1)), int(q_match.group(2))
        if (year, quarter) < FORM13F_MIN_QUARTER or year > 2100:
            raise ValueError("Form 13F quarter must be >= 2013q2")
        ws, we = _quarter_bounds(year, quarter)
        return ws, we, True
    p = Form13fPeriod.parse(token)
    return p.window_start, p.window_end, False


def latest_completed_form13f_period(*, now: Callable[[], datetime] | None = None) -> Form13fPeriod:
    clock = now or (lambda: datetime.now(UTC))
    current = clock()
    if current.tzinfo is None or current.utcoffset() is None:
        raise ValueError("clock must return an aware datetime")
    today = current.astimezone(UTC).date()
    completed = [p for p in iter_form13f_periods_up_to(today) if p.window_end < today]
    if not completed:
        raise ValueError("no completed Form 13F period before clock date")
    return completed[-1]


def form13f_period_range(
    start: str, end: str, *, now: Callable[[], datetime] | None = None
) -> tuple[Form13fPeriod, ...]:
    """Resolve an inclusive Form 13F quarter or filing-window range up to ``now``."""
    s_ws, s_we, _ = _parse_bound_dates(start)
    e_ws, e_we, _ = _parse_bound_dates(end)
    if s_ws > e_ws or s_we > e_we:
        raise ValueError("Form 13F period range is reversed")
    clock = now or (lambda: datetime.now(UTC))
    current = clock()
    if current.tzinfo is None or current.utcoffset() is None:
        raise ValueError("clock must return an aware datetime")
    today = current.astimezone(UTC).date()
    if e_ws > today:
        raise ValueError("Form 13F period is not yet current")
    all_periods = iter_form13f_periods_up_to(today)
    matched = tuple(p for p in all_periods if p.window_end >= s_ws and p.window_start <= e_we)
    if not matched:
        raise ValueError("empty Form 13F period range")
    return matched


@dataclass(frozen=True)
class SecForm13fPeriodRequest:
    """Typed request identifying one SEC DERA Form 13F archive period."""

    period: Form13fPeriod
    forms: tuple[str, ...] = DEFAULT_FORM13F_FORMS
    ciks: tuple[str, ...] | None = None
    empty_policy: SecEmptyPolicy = SecEmptyPolicy.ALLOW_EMPTY
    utc_now: Callable[[], datetime] = field(
        default=lambda: datetime.now(UTC), repr=False, compare=False
    )
    endpoint: str = field(init=False, default="form13f_period")

    def __post_init__(self) -> None:
        if type(self.period) is not Form13fPeriod:
            raise TypeError("period must be a Form13fPeriod")
        now = self.utc_now()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("utc_now must return aware datetime")
        if self.period.window_start > now.astimezone(UTC).date():
            raise ValueError("Form 13F period is not yet current")
        norm_forms = normalize_form13f_forms(self.forms)
        if type(self.empty_policy) is not SecEmptyPolicy:
            raise TypeError("empty_policy must be SecEmptyPolicy")
        norm_ciks = normalize_sec_cik_filter(self.ciks)
        object.__setattr__(self, "forms", norm_forms)
        object.__setattr__(self, "ciks", norm_ciks)

    @property
    def period_key(self) -> str:
        return self.period.period_key

    @property
    def spec(self) -> RequestSpec:
        """Canonical identity for the raw archive period (independent of downstream filters)."""
        return RequestSpec(
            "sec",
            self.endpoint,
            {"period": self.period.period_key},
            (),
        )

    @property
    def source_urls(self) -> tuple[str, ...]:
        return self.period.source_urls

    @property
    def source_url(self) -> str:
        return self.period.source_url


@dataclass(frozen=True)
class SecForm13fSubmissionRow:
    accession_number: str
    cik: str
    filingmanager_name: str | None
    submission_type: str
    cover_is_amendment: str | None
    is_amendment: bool
    amendment_no: int | None
    amendment_type: str | None
    report_type: str | None
    period_of_report: date
    report_calendar_or_quarter: date
    filing_date: date
    accepted_at: datetime | None
    observed_at: datetime
    availability_anchor: datetime | None
    availability_date: date | None
    availability_basis: str
    availability_precision: str
    availability_policy: str
    availability_lag_days: int
    other_included_managers_count: int | None
    table_entry_total: int | None
    table_value_total: Decimal | None
    table_value_total_native: str | None
    value_unit: str
    value_scale_to_usd: int
    is_confidential_omitted: bool | None
    conf_denied_expired: str | None
    date_denied_expired: date | None
    date_reported: date | None
    crd_number: str | None
    sec_file_number: str | None
    form13f_file_number: str | None
    artifact_sha256: str
    quality_flags: tuple[str, ...]


@dataclass(frozen=True)
class SecForm13fHoldingRow:
    accession_number: str
    infotable_sk: int
    cik: str
    period_of_report: date
    filing_date: date
    submission_type: str
    is_amendment: bool
    amendment_type: str | None
    nameofissuer: str | None
    titleofclass: str | None
    cusip: str | None
    figi: str | None
    value: Decimal
    value_native: str
    value_unit: str
    value_scale_to_usd: int
    sshprnamt: Decimal
    sshprnamt_native: str
    sshprnamttype: str | None
    putcall: str | None
    investment_discretion: str | None
    other_manager: str | None
    voting_auth_sole: int | None
    voting_auth_shared: int | None
    voting_auth_none: int | None
    artifact_sha256: str


@dataclass(frozen=True)
class SecForm13fOtherManagerRow:
    accession_number: str
    other_manager_sk: int
    manager_cik: str | None
    name: str | None
    form13f_file_number: str | None
    crd_number: str | None
    sec_file_number: str | None
    artifact_sha256: str


@dataclass(frozen=True)
class SecForm13fPeriodResult:
    """Extracted Form 13F period tables and provenance."""

    period_key: str
    snapshot_ref: SnapshotRef | None
    submissions: tuple[SecForm13fSubmissionRow, ...]
    holdings: tuple[SecForm13fHoldingRow, ...]
    other_managers: tuple[SecForm13fOtherManagerRow, ...]
    member_row_counts: dict[str, int]
    value_units_present: tuple[str, ...]
    quality_flags: tuple[str, ...]
    provenance: FetchProvenance


__all__ = [
    "DEFAULT_FORM13F_FORMS",
    "FORM13F_DSI_START_DATE",
    "FORM13F_LAST_QUARTER_ARCHIVE",
    "FORM13F_MIN_QUARTER",
    "FORM13F_PARSER_VERSION",
    "FORM13F_SNAPSHOT_SERIALIZATION",
    "FORM13F_VALUE_DOLLARS_FILING_DATE",
    "SUPPORTED_FORM13F_FORMS",
    "Form13fPeriod",
    "Form13fValueUnit",
    "SecForm13fHoldingRow",
    "SecForm13fOtherManagerRow",
    "SecForm13fPeriodRequest",
    "SecForm13fPeriodResult",
    "SecForm13fSubmissionRow",
    "classify_form13f_value_unit",
    "form13f_period_range",
    "iter_form13f_periods_up_to",
    "latest_completed_form13f_period",
    "normalize_form13f_forms",
]

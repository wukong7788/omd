"""Typed models, quarter parsing, and request specs for SEC DERA Form 3/4/5 bulk ZIPs."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal

from ...core import FetchProvenance, RequestSpec
from ...core.snapshot import SnapshotRef
from ._dera_parse import normalize_sec_cik_filter
from .endpoints import SecEmptyPolicy
from .errors import SchemaMismatchError

FORM4_MIN_QUARTER = (2006, 1)
DEFAULT_FORM4_FORMS: tuple[str, ...] = ("4", "4/A")
SUPPORTED_FORM4_FORMS: frozenset[str] = frozenset({"3", "3/A", "4", "4/A", "5", "5/A"})
FORM4_SNAPSHOT_SERIALIZATION = "sec-form345-zip-v1"
FORM4_PARSER_VERSION = "1"

_QUARTER_RE = re.compile(r"^(\d{4})q([1-4])$", re.ASCII)
_REL_OTHER_RE = re.compile(r"(?<!,)(?<=[A-Za-z])Other\b", re.IGNORECASE)


def normalize_form4_forms(forms: Iterable[str]) -> tuple[str, ...]:
    """Validate and canonically sort Section 16 document types (3, 3/A, 4, 4/A, 5, 5/A)."""
    resolved: set[str] = set()
    for raw in forms:
        if type(raw) is not str:
            raise TypeError("form entries must be strings")
        token = raw.strip().upper()
        if token.startswith("FORM "):
            token = token[5:].strip()
        if token not in SUPPORTED_FORM4_FORMS:
            raise ValueError(f"unsupported Section 16 form: {raw!r}")
        resolved.add(token)
    if not resolved:
        raise ValueError("at least one Section 16 form must be selected")
    return tuple(sorted(resolved))


def parse_rptowner_relationship(
    raw: str | None,
) -> tuple[bool | None, bool | None, bool | None, bool | None]:
    """Parse SEC DERA RPTOWNER_RELATIONSHIP including legacy missing-comma '*Other' values."""
    if raw is None or raw.strip() == "":
        return None, None, None, None
    normalized = _REL_OTHER_RE.sub(",Other", raw.strip())
    tokens = {part.strip().lower() for part in normalized.split(",") if part.strip()}
    known = {"director", "officer", "tenpercentowner", "other"}
    unknown = tokens - known
    if unknown:
        raise SchemaMismatchError(f"unexpected RPTOWNER_RELATIONSHIP token(s): {sorted(unknown)}")
    return (
        "director" in tokens,
        "officer" in tokens,
        "tenpercentowner" in tokens,
        "other" in tokens,
    )


@dataclass(frozen=True, order=True)
class Form4Quarter:
    """Calendar quarter in the SEC DERA Insider Transactions era (2006q1+)."""

    year: int
    number: int

    def __post_init__(self) -> None:
        if (
            type(self.year) is not int
            or type(self.number) is not int
            or self.number not in (1, 2, 3, 4)
            or (self.year, self.number) < FORM4_MIN_QUARTER
            or self.year > 2100
        ):
            raise ValueError("Form 4 quarter must be >= 2006q1")

    @classmethod
    def parse(cls, value: str) -> Form4Quarter:
        if type(value) is not str:
            raise ValueError("quarter must be a string")
        match = _QUARTER_RE.fullmatch(value.strip().lower())
        if match is None:
            raise ValueError("quarter must be YYYYq[1-4]")
        return cls(int(match.group(1)), int(match.group(2)))

    def __str__(self) -> str:
        return f"{self.year}q{self.number}"

    @property
    def source_urls(self) -> tuple[str, ...]:
        filename = f"{self.year}q{self.number}_form345.zip"
        dsi = f"https://www.sec.gov/files/datastandardsinnovation/data/insider-transactions-data-sets/{filename}"
        sd = f"https://www.sec.gov/files/structureddata/data/insider-transactions-data-sets/{filename}"
        return (dsi, sd) if (self.year, self.number) >= (2026, 2) else (sd, dsi)

    @property
    def source_url(self) -> str:
        return self.source_urls[0]


def latest_completed_form4_quarter(*, now: Callable[[], datetime] | None = None) -> Form4Quarter:
    clock = now or (lambda: datetime.now(UTC))
    current = clock()
    if current.tzinfo is None or current.utcoffset() is None:
        raise ValueError("clock must return an aware datetime")
    current = current.astimezone(UTC)
    if current.month <= 3:
        return Form4Quarter(current.year - 1, 4)
    if current.month <= 6:
        return Form4Quarter(current.year, 1)
    if current.month <= 9:
        return Form4Quarter(current.year, 2)
    return Form4Quarter(current.year, 3)


def form4_quarter_range(
    start: str, end: str, *, now: Callable[[], datetime] | None = None
) -> tuple[Form4Quarter, ...]:
    a, b = Form4Quarter.parse(start), Form4Quarter.parse(end)
    if a > b:
        raise ValueError("quarter range is reversed")
    clock = now or (lambda: datetime.now(UTC))
    current = clock()
    if current.tzinfo is None or current.utcoffset() is None:
        raise ValueError("clock must return an aware datetime")
    current = current.astimezone(UTC)
    maximum = Form4Quarter(current.year, (current.month - 1) // 3 + 1)
    if b > maximum:
        raise ValueError("quarter is not yet current")
    out: list[Form4Quarter] = []
    q = a
    while q <= b:
        out.append(q)
        q = Form4Quarter(q.year + (q.number == 4), 1 if q.number == 4 else q.number + 1)
    return tuple(out)


@dataclass(frozen=True)
class SecForm4QuarterRequest:
    """Typed request identifying one SEC DERA Insider Transactions quarterly ZIP."""

    year: int
    quarter: int
    forms: tuple[str, ...] = DEFAULT_FORM4_FORMS
    ciks: tuple[str, ...] | None = None
    empty_policy: SecEmptyPolicy = SecEmptyPolicy.ALLOW_EMPTY
    utc_now: Callable[[], datetime] = field(
        default=lambda: datetime.now(UTC), repr=False, compare=False
    )
    endpoint: str = field(init=False, default="form4_quarter")

    def __post_init__(self) -> None:
        q = Form4Quarter(self.year, self.quarter)
        now = self.utc_now()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("utc_now must return aware datetime")
        now_utc = now.astimezone(UTC)
        if (q.year, q.number) > (now_utc.year, (now_utc.month - 1) // 3 + 1):
            raise ValueError("quarter is not yet current")
        norm_forms = normalize_form4_forms(self.forms)
        if type(self.empty_policy) is not SecEmptyPolicy:
            raise TypeError("empty_policy must be SecEmptyPolicy")
        norm_ciks = normalize_sec_cik_filter(self.ciks)
        object.__setattr__(self, "forms", norm_forms)
        object.__setattr__(self, "ciks", norm_ciks)

    @property
    def period_key(self) -> str:
        return f"{self.year}q{self.quarter}"

    @property
    def spec(self) -> RequestSpec:
        """Canonical identity for the raw quarterly ZIP (independent of downstream row filters)."""
        return RequestSpec(
            "sec",
            self.endpoint,
            {"year": self.year, "quarter": self.quarter},
            (),
        )

    @property
    def source_urls(self) -> tuple[str, ...]:
        return Form4Quarter(self.year, self.quarter).source_urls

    @property
    def source_url(self) -> str:
        return Form4Quarter(self.year, self.quarter).source_url


@dataclass(frozen=True)
class SecForm4SubmissionRow:
    accession_number: str
    issuer_cik: str
    issuer_name: str | None
    issuer_trading_symbol: str | None
    document_type: str
    is_amendment: bool
    filing_date: date
    period_of_report: date
    date_of_orig_sub: date | None
    accepted_at: datetime | None
    observed_at: datetime
    availability_anchor: datetime | None
    availability_date: date | None
    availability_basis: str
    availability_precision: str
    availability_policy: str
    availability_lag_days: int
    no_securities_owned: bool | None
    not_subject_sec16: bool | None
    form3_holdings_reported: bool | None
    form4_trans_reported: bool | None
    aff10b5one: bool | None
    remarks: str | None
    artifact_sha256: str
    quality_flags: tuple[str, ...]


@dataclass(frozen=True)
class SecForm4ReportingOwnerRow:
    accession_number: str
    rptowner_cik: str
    issuer_cik: str
    filing_date: date
    document_type: str
    is_amendment: bool
    rptowner_name: str | None
    rptowner_relationship: str | None
    is_director: bool | None
    is_officer: bool | None
    is_ten_percent_owner: bool | None
    is_other: bool | None
    rptowner_title: str | None
    rptowner_txt: str | None
    rptowner_city: str | None
    rptowner_state: str | None
    rptowner_zipcode: str | None
    file_number: str | None
    artifact_sha256: str


@dataclass(frozen=True)
class SecForm4NonDerivTransRow:
    accession_number: str
    nonderiv_trans_sk: int
    issuer_cik: str
    filing_date: date
    period_of_report: date
    document_type: str
    is_amendment: bool
    security_title: str | None
    trans_date: date | None
    deemed_execution_date: date | None
    trans_form_type: str | None
    trans_code: str | None
    equity_swap_involved: bool | None
    trans_timeliness: str | None
    trans_shares: Decimal | None
    trans_shares_native: str | None
    trans_pricepershare: Decimal | None
    trans_pricepershare_native: str | None
    trans_acquired_disp_cd: str | None
    shrs_ownd_folwng_trans: Decimal | None
    shrs_ownd_folwng_trans_native: str | None
    valu_ownd_folwng_trans: Decimal | None
    valu_ownd_folwng_trans_native: str | None
    direct_indirect_ownership: str | None
    nature_of_ownership: str | None
    artifact_sha256: str


@dataclass(frozen=True)
class SecForm4NonDerivHoldingRow:
    accession_number: str
    nonderiv_holding_sk: int
    issuer_cik: str
    filing_date: date
    period_of_report: date
    document_type: str
    is_amendment: bool
    security_title: str | None
    trans_form_type: str | None
    shrs_ownd_folwng_trans: Decimal | None
    shrs_ownd_folwng_trans_native: str | None
    valu_ownd_folwng_trans: Decimal | None
    valu_ownd_folwng_trans_native: str | None
    direct_indirect_ownership: str | None
    nature_of_ownership: str | None
    artifact_sha256: str


@dataclass(frozen=True)
class SecForm4DerivTransRow:
    accession_number: str
    deriv_trans_sk: int
    issuer_cik: str
    filing_date: date
    period_of_report: date
    document_type: str
    is_amendment: bool
    security_title: str | None
    conv_exercise_price: Decimal | None
    conv_exercise_price_native: str | None
    trans_date: date | None
    deemed_execution_date: date | None
    trans_form_type: str | None
    trans_code: str | None
    equity_swap_involved: bool | None
    trans_timeliness: str | None
    trans_shares: Decimal | None
    trans_shares_native: str | None
    trans_total_value: Decimal | None
    trans_total_value_native: str | None
    trans_pricepershare: Decimal | None
    trans_pricepershare_native: str | None
    trans_acquired_disp_cd: str | None
    exercise_date: date | None
    expiration_date: date | None
    undlyng_sec_title: str | None
    undlyng_sec_shares: Decimal | None
    undlyng_sec_shares_native: str | None
    undlyng_sec_value: Decimal | None
    undlyng_sec_value_native: str | None
    shrs_ownd_folwng_trans: Decimal | None
    shrs_ownd_folwng_trans_native: str | None
    valu_ownd_folwng_trans: Decimal | None
    valu_ownd_folwng_trans_native: str | None
    direct_indirect_ownership: str | None
    nature_of_ownership: str | None
    artifact_sha256: str


@dataclass(frozen=True)
class SecForm4DerivHoldingRow:
    accession_number: str
    deriv_holding_sk: int
    issuer_cik: str
    filing_date: date
    period_of_report: date
    document_type: str
    is_amendment: bool
    security_title: str | None
    conv_exercise_price: Decimal | None
    conv_exercise_price_native: str | None
    trans_form_type: str | None
    exercise_date: date | None
    expiration_date: date | None
    undlyng_sec_title: str | None
    undlyng_sec_shares: Decimal | None
    undlyng_sec_shares_native: str | None
    undlyng_sec_value: Decimal | None
    undlyng_sec_value_native: str | None
    shrs_ownd_folwng_trans: Decimal | None
    shrs_ownd_folwng_trans_native: str | None
    valu_ownd_folwng_trans: Decimal | None
    valu_ownd_folwng_trans_native: str | None
    direct_indirect_ownership: str | None
    nature_of_ownership: str | None
    artifact_sha256: str


@dataclass(frozen=True)
class SecForm4QuarterResult:
    """Extracted Form 4 (Section 16) quarterly tables and provenance."""

    period_key: str
    snapshot_ref: SnapshotRef | None
    submissions: tuple[SecForm4SubmissionRow, ...]
    reporting_owners: tuple[SecForm4ReportingOwnerRow, ...]
    nonderiv_transactions: tuple[SecForm4NonDerivTransRow, ...]
    nonderiv_holdings: tuple[SecForm4NonDerivHoldingRow, ...]
    deriv_transactions: tuple[SecForm4DerivTransRow, ...]
    deriv_holdings: tuple[SecForm4DerivHoldingRow, ...]
    member_row_counts: dict[str, int]
    quality_flags: tuple[str, ...]
    provenance: FetchProvenance
    has_aff10b5one_column: bool = False


__all__ = [
    "DEFAULT_FORM4_FORMS",
    "FORM4_MIN_QUARTER",
    "FORM4_PARSER_VERSION",
    "FORM4_SNAPSHOT_SERIALIZATION",
    "SUPPORTED_FORM4_FORMS",
    "Form4Quarter",
    "SecForm4DerivHoldingRow",
    "SecForm4DerivTransRow",
    "SecForm4NonDerivHoldingRow",
    "SecForm4NonDerivTransRow",
    "SecForm4QuarterRequest",
    "SecForm4QuarterResult",
    "SecForm4ReportingOwnerRow",
    "SecForm4SubmissionRow",
    "form4_quarter_range",
    "latest_completed_form4_quarter",
    "normalize_form4_forms",
    "parse_rptowner_relationship",
]

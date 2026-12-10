"""Typed capabilities, request contracts, bar/action models, and results for Massive."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum

from ohmydata.core.policy import RetryPolicy

from ._results import (
    DIVIDEND_COLUMNS,
    SPLIT_COLUMNS,
    STANDARD_COLUMNS,
    MassiveDailyBarsResult,
    MassiveDividendsResult,
    MassiveGroupedDailyBarsResult,
    MassiveSplitsResult,
)

_VALID_SYMBOL_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def validate_massive_symbol(symbol: str) -> str:
    """Validate and normalize a Massive US equity/ETF ticker symbol."""
    if not isinstance(symbol, str):
        raise TypeError(f"symbol must be a str, got {type(symbol).__name__}")
    cleaned = symbol.strip().upper()
    if not cleaned:
        raise ValueError("symbol cannot be empty or whitespace")
    if not _VALID_SYMBOL_PATTERN.match(cleaned):
        raise ValueError(f"Invalid Massive symbol format: {symbol!r}")
    return cleaned


def _parse_iso_date(value: str | date | datetime, field_name: str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a date or ISO YYYY-MM-DD str")
    cleaned = value.strip()
    try:
        return date.fromisoformat(cleaned)
    except ValueError as exc:
        raise ValueError(f"{field_name} must use YYYY-MM-DD format, got {value!r}") from exc


def _validate_positive_finite(value: object, field_name: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
        or float(value) <= 0
    ):
        raise ValueError(f"{field_name} must be a positive finite number, got {value!r}")
    return float(value)


class MassiveAdjustmentMode(StrEnum):
    """Price adjustment policy for Massive daily bars."""

    UNADJUSTED = "UNADJUSTED"
    SPLIT_ADJUSTED = "SPLIT_ADJUSTED"
    TOTAL_RETURN = "TOTAL_RETURN"


class MassiveEmptyPolicy(StrEnum):
    """Explicit handling policy for empty endpoint responses."""

    ALLOW = "ALLOW"
    ERROR = "ERROR"


class MassiveBatchPolicy(StrEnum):
    """Handling policy when a symbol in a multi-symbol request returns empty bars."""

    STRICT = "STRICT"
    ALLOW_PARTIAL = "ALLOW_PARTIAL"


class MassiveSymbolOutcome(StrEnum):
    """Per-symbol retrieval outcome."""

    COMPLETE = "COMPLETE"
    EMPTY = "EMPTY"


@dataclass(frozen=True)
class MassiveRateLimitPolicy:
    """Sliding-window rate limit policy for Massive REST requests."""

    max_requests: int = 5
    window_seconds: float = 61.0

    def __post_init__(self) -> None:
        if type(self.max_requests) is not int or self.max_requests < 1:
            raise ValueError(f"max_requests must be an integer >= 1, got {self.max_requests!r}")
        object.__setattr__(
            self,
            "window_seconds",
            _validate_positive_finite(self.window_seconds, "window_seconds"),
        )


FREE_TIER_RATE_LIMIT = MassiveRateLimitPolicy(max_requests=5, window_seconds=61.0)


@dataclass(frozen=True)
class MassiveCapabilities:
    """Explicit Massive Stocks REST capabilities and known tier caveats."""

    eod_only_on_free_tier: bool = True
    consolidated_tape: bool = True
    free_tier_requests_per_minute: int = 5
    free_tier_history_years: int = 2
    native_bars_include_dividend_adjustment: bool = False
    supports_grouped_daily_bars: bool = True
    supports_corporate_actions: bool = True


MASSIVE_CAPABILITIES = MassiveCapabilities()


@dataclass(frozen=True)
class MassiveDailyBar:
    """Normalized daily OHLCV record (with optional backward dividend ``adj_close``)."""

    symbol: str
    date: date
    open: float | None
    high: float | None
    low: float | None
    close: float | None
    adj_close: float | None
    volume: float | None
    vwap: float | None = None
    transactions: int | None = None


@dataclass(frozen=True)
class MassiveDividendEvent:
    """Normalized Massive cash dividend record from ``/stocks/v1/dividends``."""

    symbol: str
    ex_dividend_date: date
    cash_amount: float
    split_adjusted_cash_amount: float | None = None
    historical_adjustment_factor: float | None = None
    currency: str | None = None
    distribution_type: str | None = None
    frequency: int | None = None
    declaration_date: date | None = None
    record_date: date | None = None
    pay_date: date | None = None
    event_id: str | None = None


@dataclass(frozen=True)
class MassiveSplitEvent:
    """Normalized Massive split record from ``/stocks/v1/splits``."""

    symbol: str
    execution_date: date
    split_from: float
    split_to: float
    ratio: float
    adjustment_type: str | None = None
    historical_adjustment_factor: float | None = None
    event_id: str | None = None


@dataclass(frozen=True)
class MassiveDailyBarsRequest:
    """Typed request for Massive EOD daily bars across one or more symbols (inclusive dates)."""

    symbols: tuple[str, ...]
    start_date: date | str
    end_date: date | str
    adjustment_mode: MassiveAdjustmentMode = MassiveAdjustmentMode.TOTAL_RETURN
    batch_policy: MassiveBatchPolicy = MassiveBatchPolicy.STRICT
    include_actions: bool = True
    limit: int = 50000
    timeout: float = 30.0
    retry_policy: RetryPolicy | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.symbols, (tuple, list)) or not self.symbols:
            raise ValueError("symbols must be a non-empty tuple or list of ticker strings")
        validated = [validate_massive_symbol(s) for s in self.symbols]
        if len(set(validated)) != len(validated):
            raise ValueError(f"Duplicate symbols provided in request: {self.symbols}")
        object.__setattr__(self, "symbols", tuple(validated))

        start_d = _parse_iso_date(self.start_date, "start_date")
        end_d = _parse_iso_date(self.end_date, "end_date")
        if start_d > end_d:
            raise ValueError(f"start_date ({start_d}) must be <= end_date ({end_d})")
        object.__setattr__(self, "start_date", start_d)
        object.__setattr__(self, "end_date", end_d)

        if not isinstance(self.adjustment_mode, MassiveAdjustmentMode):
            object.__setattr__(
                self, "adjustment_mode", MassiveAdjustmentMode(str(self.adjustment_mode))
            )
        if not isinstance(self.batch_policy, MassiveBatchPolicy):
            object.__setattr__(self, "batch_policy", MassiveBatchPolicy(str(self.batch_policy)))
        if type(self.include_actions) is not bool:
            raise TypeError("include_actions must be a bool")
        if type(self.limit) is not int or not (1 <= self.limit <= 50000):
            raise ValueError(f"limit must be an int in [1, 50000], got {self.limit!r}")
        object.__setattr__(self, "timeout", _validate_positive_finite(self.timeout, "timeout"))

    @property
    def start(self) -> date:
        return _parse_iso_date(self.start_date, "start_date")

    @property
    def end(self) -> date:
        return _parse_iso_date(self.end_date, "end_date")


@dataclass(frozen=True)
class MassiveGroupedDailyBarsRequest:
    """Typed request for ``/v2/aggs/grouped/locale/us/market/stocks/{date}``."""

    session_date: date | str
    symbols: tuple[str, ...] | None = None
    adjusted: bool = True
    include_otc: bool = False
    empty_policy: MassiveEmptyPolicy = MassiveEmptyPolicy.ERROR
    timeout: float = 30.0
    retry_policy: RetryPolicy | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "session_date", _parse_iso_date(self.session_date, "session_date"))
        if self.symbols is not None:
            if not isinstance(self.symbols, (tuple, list)) or not self.symbols:
                raise ValueError("symbols must be None or a non-empty sequence")
            validated = [validate_massive_symbol(s) for s in self.symbols]
            if len(set(validated)) != len(validated):
                raise ValueError(f"Duplicate symbols provided in request: {self.symbols}")
            object.__setattr__(self, "symbols", tuple(validated))
        if type(self.adjusted) is not bool:
            raise TypeError("adjusted must be a bool")
        if type(self.include_otc) is not bool:
            raise TypeError("include_otc must be a bool")
        if not isinstance(self.empty_policy, MassiveEmptyPolicy):
            object.__setattr__(self, "empty_policy", MassiveEmptyPolicy(str(self.empty_policy)))
        object.__setattr__(self, "timeout", _validate_positive_finite(self.timeout, "timeout"))

    @property
    def session(self) -> date:
        return _parse_iso_date(self.session_date, "session_date")


@dataclass(frozen=True)
class MassiveCorporateActionsRequest:
    """Typed request for ``/stocks/v1/dividends`` or ``/stocks/v1/splits``."""

    symbols: tuple[str, ...]
    start_date: date | str
    end_date: date | str
    empty_policy: MassiveEmptyPolicy = MassiveEmptyPolicy.ALLOW
    limit: int = 1000
    timeout: float = 30.0
    retry_policy: RetryPolicy | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.symbols, (tuple, list)) or not self.symbols:
            raise ValueError("symbols must be a non-empty tuple or list of ticker strings")
        validated = [validate_massive_symbol(s) for s in self.symbols]
        if len(set(validated)) != len(validated):
            raise ValueError(f"Duplicate symbols provided in request: {self.symbols}")
        object.__setattr__(self, "symbols", tuple(validated))

        start_d = _parse_iso_date(self.start_date, "start_date")
        end_d = _parse_iso_date(self.end_date, "end_date")
        if start_d > end_d:
            raise ValueError(f"start_date ({start_d}) must be <= end_date ({end_d})")
        object.__setattr__(self, "start_date", start_d)
        object.__setattr__(self, "end_date", end_d)

        if not isinstance(self.empty_policy, MassiveEmptyPolicy):
            object.__setattr__(self, "empty_policy", MassiveEmptyPolicy(str(self.empty_policy)))
        if type(self.limit) is not int or not (1 <= self.limit <= 5000):
            raise ValueError(f"limit must be an int in [1, 5000], got {self.limit!r}")
        object.__setattr__(self, "timeout", _validate_positive_finite(self.timeout, "timeout"))

    @property
    def start(self) -> date:
        return _parse_iso_date(self.start_date, "start_date")

    @property
    def end(self) -> date:
        return _parse_iso_date(self.end_date, "end_date")


__all__ = [
    "DIVIDEND_COLUMNS",
    "FREE_TIER_RATE_LIMIT",
    "MASSIVE_CAPABILITIES",
    "SPLIT_COLUMNS",
    "STANDARD_COLUMNS",
    "MassiveAdjustmentMode",
    "MassiveBatchPolicy",
    "MassiveCapabilities",
    "MassiveCorporateActionsRequest",
    "MassiveDailyBar",
    "MassiveDailyBarsRequest",
    "MassiveDailyBarsResult",
    "MassiveDividendEvent",
    "MassiveDividendsResult",
    "MassiveEmptyPolicy",
    "MassiveGroupedDailyBarsRequest",
    "MassiveGroupedDailyBarsResult",
    "MassiveRateLimitPolicy",
    "MassiveSplitEvent",
    "MassiveSplitsResult",
    "MassiveSymbolOutcome",
    "validate_massive_symbol",
]

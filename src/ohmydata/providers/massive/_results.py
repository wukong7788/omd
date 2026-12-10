"""Result containers and lazy Pandas adapters for Massive Stocks REST."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from ohmydata.core.provenance import FetchProvenance

if TYPE_CHECKING:
    from .endpoints import (
        MassiveAdjustmentMode,
        MassiveDailyBar,
        MassiveDividendEvent,
        MassiveSplitEvent,
        MassiveSymbolOutcome,
    )

STANDARD_COLUMNS: tuple[str, ...] = (
    "symbol",
    "date",
    "open",
    "high",
    "low",
    "close",
    "adj_close",
    "volume",
)
DIVIDEND_COLUMNS: tuple[str, ...] = (
    "symbol",
    "ex_dividend_date",
    "cash_amount",
    "split_adjusted_cash_amount",
    "historical_adjustment_factor",
    "currency",
    "distribution_type",
    "frequency",
    "declaration_date",
    "record_date",
    "pay_date",
)
SPLIT_COLUMNS: tuple[str, ...] = (
    "symbol",
    "execution_date",
    "split_from",
    "split_to",
    "ratio",
    "adjustment_type",
    "historical_adjustment_factor",
)


def _import_pandas() -> Any:
    try:
        import pandas as pd
    except ImportError as exc:
        raise ImportError(
            "pandas is required for .to_pandas(); install `ohmydata[yfinance]` or `ohmydata[polars]`"
        ) from exc
    return pd


def _bars_to_pandas(bars: tuple[MassiveDailyBar, ...]) -> Any:
    pd = _import_pandas()
    if not bars:
        return pd.DataFrame(columns=list(STANDARD_COLUMNS))
    rows = [
        {
            "symbol": b.symbol,
            "date": b.date,
            "open": b.open,
            "high": b.high,
            "low": b.low,
            "close": b.close,
            "adj_close": b.adj_close,
            "volume": b.volume,
        }
        for b in bars
    ]
    df = pd.DataFrame(rows, columns=list(STANDARD_COLUMNS))
    for col in ("open", "high", "low", "close", "adj_close", "volume"):
        df[col] = pd.to_numeric(df[col], errors="coerce").astype("float64")
    return df


def _dividends_to_pandas(dividends: tuple[MassiveDividendEvent, ...]) -> Any:
    pd = _import_pandas()
    if not dividends:
        return pd.DataFrame(columns=list(DIVIDEND_COLUMNS))
    rows = [
        {
            "symbol": d.symbol,
            "ex_dividend_date": d.ex_dividend_date,
            "cash_amount": d.cash_amount,
            "split_adjusted_cash_amount": d.split_adjusted_cash_amount,
            "historical_adjustment_factor": d.historical_adjustment_factor,
            "currency": d.currency,
            "distribution_type": d.distribution_type,
            "frequency": d.frequency,
            "declaration_date": d.declaration_date,
            "record_date": d.record_date,
            "pay_date": d.pay_date,
        }
        for d in dividends
    ]
    return pd.DataFrame(rows, columns=list(DIVIDEND_COLUMNS))


def _splits_to_pandas(splits: tuple[MassiveSplitEvent, ...]) -> Any:
    pd = _import_pandas()
    if not splits:
        return pd.DataFrame(columns=list(SPLIT_COLUMNS))
    rows = [
        {
            "symbol": s.symbol,
            "execution_date": s.execution_date,
            "split_from": s.split_from,
            "split_to": s.split_to,
            "ratio": s.ratio,
            "adjustment_type": s.adjustment_type,
            "historical_adjustment_factor": s.historical_adjustment_factor,
        }
        for s in splits
    ]
    return pd.DataFrame(rows, columns=list(SPLIT_COLUMNS))


@dataclass(frozen=True)
class MassiveDailyBarsResult:
    """Result container for Massive daily bars, optional actions, and provenance."""

    bars: tuple[MassiveDailyBar, ...]
    requested_symbols: tuple[str, ...]
    returned_symbols: tuple[str, ...]
    start_date: date
    end_date: date
    adjustment_mode: MassiveAdjustmentMode
    symbol_outcomes: Mapping[str, MassiveSymbolOutcome]
    dividends: tuple[MassiveDividendEvent, ...] = field(default_factory=tuple)
    splits: tuple[MassiveSplitEvent, ...] = field(default_factory=tuple)
    provenance: FetchProvenance | None = None
    action_provenances: tuple[FetchProvenance, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        object.__setattr__(self, "bars", tuple(self.bars))
        object.__setattr__(self, "requested_symbols", tuple(self.requested_symbols))
        object.__setattr__(self, "returned_symbols", tuple(self.returned_symbols))
        object.__setattr__(self, "dividends", tuple(self.dividends))
        object.__setattr__(self, "splits", tuple(self.splits))
        object.__setattr__(self, "action_provenances", tuple(self.action_provenances))
        if not isinstance(self.symbol_outcomes, MappingProxyType):
            object.__setattr__(
                self, "symbol_outcomes", MappingProxyType(dict(self.symbol_outcomes))
            )

    def to_pandas(self) -> Any:
        """Convert normalized bars into a Pandas DataFrame (requires pandas)."""
        return _bars_to_pandas(self.bars)

    def dividends_to_pandas(self) -> Any:
        """Convert retrieved dividend events into a Pandas DataFrame (requires pandas)."""
        return _dividends_to_pandas(self.dividends)

    def splits_to_pandas(self) -> Any:
        """Convert retrieved split events into a Pandas DataFrame (requires pandas)."""
        return _splits_to_pandas(self.splits)


@dataclass(frozen=True)
class MassiveGroupedDailyBarsResult:
    """Result container for Massive market-wide grouped daily bars."""

    bars: tuple[MassiveDailyBar, ...]
    session_date: date
    adjusted: bool
    include_otc: bool
    requested_symbols: tuple[str, ...] | None = None
    provenance: FetchProvenance | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "bars", tuple(self.bars))
        if self.requested_symbols is not None:
            object.__setattr__(self, "requested_symbols", tuple(self.requested_symbols))

    def to_pandas(self) -> Any:
        """Convert grouped bars into a Pandas DataFrame (requires pandas)."""
        return _bars_to_pandas(self.bars)


@dataclass(frozen=True)
class MassiveDividendsResult:
    """Result container for ``/stocks/v1/dividends``."""

    dividends: tuple[MassiveDividendEvent, ...]
    requested_symbols: tuple[str, ...]
    start_date: date
    end_date: date
    provenance: FetchProvenance | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "dividends", tuple(self.dividends))
        object.__setattr__(self, "requested_symbols", tuple(self.requested_symbols))

    def to_pandas(self) -> Any:
        """Convert dividend events into a Pandas DataFrame (requires pandas)."""
        return _dividends_to_pandas(self.dividends)


@dataclass(frozen=True)
class MassiveSplitsResult:
    """Result container for ``/stocks/v1/splits``."""

    splits: tuple[MassiveSplitEvent, ...]
    requested_symbols: tuple[str, ...]
    start_date: date
    end_date: date
    provenance: FetchProvenance | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "splits", tuple(self.splits))
        object.__setattr__(self, "requested_symbols", tuple(self.requested_symbols))

    def to_pandas(self) -> Any:
        """Convert split events into a Pandas DataFrame (requires pandas)."""
        return _splits_to_pandas(self.splits)


__all__ = [
    "DIVIDEND_COLUMNS",
    "SPLIT_COLUMNS",
    "STANDARD_COLUMNS",
    "MassiveDailyBarsResult",
    "MassiveDividendsResult",
    "MassiveGroupedDailyBarsResult",
    "MassiveSplitsResult",
]

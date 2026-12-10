"""Strict payload parsers for Massive Stocks REST responses."""

from __future__ import annotations

import math
from datetime import UTC, date, datetime
from typing import Any

from ohmydata.core.errors import SchemaMismatchError

from .endpoints import MassiveDailyBar, MassiveDividendEvent, MassiveSplitEvent


def opt_float(value: Any, field_name: str) -> float | None:
    """Parse an optional finite JSON number as ``float``."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SchemaMismatchError(f"Expected numeric {field_name}, got {type(value).__name__}")
    num = float(value)
    if not math.isfinite(num):
        raise SchemaMismatchError(f"Non-finite {field_name}: {value!r}")
    return num


def opt_int(value: Any, field_name: str) -> int | None:
    """Parse an optional exact JSON integer."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise SchemaMismatchError(f"Expected integer {field_name}, got {type(value).__name__}")
    return value


def opt_date(value: Any, field_name: str) -> date | None:
    """Parse an optional ISO ``YYYY-MM-DD`` date string."""
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise SchemaMismatchError(f"Expected ISO date string for {field_name}, got {value!r}")
    try:
        return date.fromisoformat(value.strip())
    except ValueError as exc:
        raise SchemaMismatchError(f"Invalid ISO date for {field_name}: {value!r}") from exc


def parse_agg_bar(item: Any, symbol: str) -> MassiveDailyBar:
    """Parse one ``/v2/aggs`` bar dict into a ``MassiveDailyBar``.

    Massive daily bars carry ``04:00``/``05:00`` UTC historically and ``02:00`` UTC on
    recent delayed sessions; taking the UTC calendar date preserves the US trading date.
    """
    if not isinstance(item, dict):
        raise SchemaMismatchError(f"Massive agg row must be a dict, got {type(item).__name__}")
    t_ms = opt_float(item.get("t"), "t")
    if t_ms is None:
        raise SchemaMismatchError("Massive agg row missing timestamp 't'")
    bar_date = datetime.fromtimestamp(t_ms / 1000.0, tz=UTC).date()
    return MassiveDailyBar(
        symbol=symbol,
        date=bar_date,
        open=opt_float(item.get("o"), "o"),
        high=opt_float(item.get("h"), "h"),
        low=opt_float(item.get("l"), "l"),
        close=opt_float(item.get("c"), "c"),
        adj_close=None,
        volume=opt_float(item.get("v"), "v"),
        vwap=opt_float(item.get("vw"), "vw"),
        transactions=opt_int(item.get("n"), "n"),
    )


def parse_dividend_row(item: Any) -> MassiveDividendEvent:
    """Parse one ``/stocks/v1/dividends`` row into a ``MassiveDividendEvent``."""
    if not isinstance(item, dict):
        raise SchemaMismatchError(f"Massive dividend row must be a dict, got {type(item).__name__}")
    ticker = item.get("ticker")
    if not isinstance(ticker, str) or not ticker.strip():
        raise SchemaMismatchError("Massive dividend row missing ticker")
    ex_d = opt_date(item.get("ex_dividend_date"), "ex_dividend_date")
    if ex_d is None:
        raise SchemaMismatchError("Massive dividend row missing ex_dividend_date")
    cash = opt_float(item.get("cash_amount"), "cash_amount")
    if cash is None:
        raise SchemaMismatchError("Massive dividend row missing cash_amount")
    return MassiveDividendEvent(
        symbol=ticker.strip().upper(),
        ex_dividend_date=ex_d,
        cash_amount=cash,
        split_adjusted_cash_amount=opt_float(
            item.get("split_adjusted_cash_amount"), "split_adjusted_cash_amount"
        ),
        historical_adjustment_factor=opt_float(
            item.get("historical_adjustment_factor"), "historical_adjustment_factor"
        ),
        currency=str(item["currency"]) if item.get("currency") is not None else None,
        distribution_type=(
            str(item["distribution_type"]) if item.get("distribution_type") is not None else None
        ),
        frequency=opt_int(item.get("frequency"), "frequency"),
        declaration_date=opt_date(item.get("declaration_date"), "declaration_date"),
        record_date=opt_date(item.get("record_date"), "record_date"),
        pay_date=opt_date(item.get("pay_date"), "pay_date"),
        event_id=str(item["id"]) if item.get("id") is not None else None,
    )


def parse_split_row(item: Any) -> MassiveSplitEvent:
    """Parse one ``/stocks/v1/splits`` row into a ``MassiveSplitEvent``."""
    if not isinstance(item, dict):
        raise SchemaMismatchError(f"Massive split row must be a dict, got {type(item).__name__}")
    ticker = item.get("ticker")
    if not isinstance(ticker, str) or not ticker.strip():
        raise SchemaMismatchError("Massive split row missing ticker")
    exec_d = opt_date(item.get("execution_date"), "execution_date")
    if exec_d is None:
        raise SchemaMismatchError("Massive split row missing execution_date")
    s_from = opt_float(item.get("split_from"), "split_from")
    s_to = opt_float(item.get("split_to"), "split_to")
    if s_from is None or s_from <= 0 or s_to is None or s_to <= 0:
        raise SchemaMismatchError(f"Invalid split ratio split_from={s_from!r}, split_to={s_to!r}")
    return MassiveSplitEvent(
        symbol=ticker.strip().upper(),
        execution_date=exec_d,
        split_from=s_from,
        split_to=s_to,
        ratio=s_to / s_from,
        adjustment_type=(
            str(item["adjustment_type"]) if item.get("adjustment_type") is not None else None
        ),
        historical_adjustment_factor=opt_float(
            item.get("historical_adjustment_factor"), "historical_adjustment_factor"
        ),
        event_id=str(item["id"]) if item.get("id") is not None else None,
    )


__all__ = [
    "opt_date",
    "opt_float",
    "opt_int",
    "parse_agg_bar",
    "parse_dividend_row",
    "parse_split_row",
]

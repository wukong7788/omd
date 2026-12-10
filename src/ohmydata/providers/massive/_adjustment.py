"""Backward dividend total-return adjustment helpers for Massive split-adjusted bars."""

from __future__ import annotations

import math
from bisect import bisect_left
from collections import defaultdict
from datetime import date

from .endpoints import MassiveDailyBar, MassiveDividendEvent


def _effective_dividend_cash(event: MassiveDividendEvent) -> float:
    cash = (
        event.split_adjusted_cash_amount
        if event.split_adjusted_cash_amount is not None
        else event.cash_amount
    )
    return float(cash)


def compute_backward_adj_close(
    bars: tuple[MassiveDailyBar, ...] | list[MassiveDailyBar],
    dividends: tuple[MassiveDividendEvent, ...] | list[MassiveDividendEvent],
) -> tuple[MassiveDailyBar, ...]:
    """Compute CRSP/Yahoo-style backward dividend-adjusted ``adj_close``.

    Input bars are expected to be split-adjusted (Massive ``adjusted=true``).
    For each dividend event on ``ex_dividend_date`` with positive cash amount ``D``,
    let ``C_prev`` be the split-adjusted close on the last trading bar strictly
    before ``ex_dividend_date``. All bars before ``ex_dividend_date`` are
    multiplied by ``1 - D / C_prev``.

    Multiple distributions on the same ``(symbol, ex_dividend_date)`` are summed
    before computing the event multiplier so the resulting total-return adjustment
    remains exact even when regular and special dividends share an ex-date.
    """
    if not bars:
        return ()

    grouped_bars: dict[str, list[MassiveDailyBar]] = defaultdict(list)
    for bar in bars:
        grouped_bars[bar.symbol].append(bar)

    grouped_divs: dict[str, dict[date, float]] = defaultdict(lambda: defaultdict(float))
    for div in dividends:
        cash = _effective_dividend_cash(div)
        if math.isfinite(cash) and cash > 0.0:
            grouped_divs[div.symbol][div.ex_dividend_date] += cash

    adjusted_all: list[MassiveDailyBar] = []
    for sym in sorted(grouped_bars):
        sym_bars = sorted(grouped_bars[sym], key=lambda b: b.date)
        sym_divs = sorted(grouped_divs.get(sym, {}).items(), key=lambda kv: kv[0])

        if not sym_divs:
            for bar in sym_bars:
                adjusted_all.append(
                    MassiveDailyBar(
                        symbol=bar.symbol,
                        date=bar.date,
                        open=bar.open,
                        high=bar.high,
                        low=bar.low,
                        close=bar.close,
                        adj_close=bar.close,
                        volume=bar.volume,
                        vwap=bar.vwap,
                        transactions=bar.transactions,
                    )
                )
            continue

        bar_dates = [b.date for b in sym_bars]
        factors = [1.0] * len(sym_bars)

        for ex_date, total_cash in sym_divs:
            prev_idx = bisect_left(bar_dates, ex_date) - 1
            if prev_idx < 0:
                continue
            prev_close = sym_bars[prev_idx].close
            if prev_close is None or not math.isfinite(prev_close) or prev_close <= 0.0:
                raise ValueError(
                    f"Cannot adjust dividend for {sym} on {ex_date}: invalid prior close {prev_close!r}"
                )
            if prev_close <= total_cash:
                raise ValueError(
                    f"Dividend cash {total_cash} >= prior close {prev_close} for {sym} on {ex_date}"
                )
            ev_factor = 1.0 - (total_cash / float(prev_close))
            for i in range(prev_idx + 1):
                factors[i] *= ev_factor

        for bar, factor in zip(sym_bars, factors, strict=True):
            adj_val = float(bar.close) * factor if bar.close is not None else None
            adjusted_all.append(
                MassiveDailyBar(
                    symbol=bar.symbol,
                    date=bar.date,
                    open=bar.open,
                    high=bar.high,
                    low=bar.low,
                    close=bar.close,
                    adj_close=adj_val,
                    volume=bar.volume,
                    vwap=bar.vwap,
                    transactions=bar.transactions,
                )
            )

    adjusted_all.sort(key=lambda b: (b.symbol, b.date))
    return tuple(adjusted_all)


__all__ = ["compute_backward_adj_close"]

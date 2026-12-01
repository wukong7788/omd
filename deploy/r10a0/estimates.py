"""Append-only analyst consensus observations for caller-selected equities."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC
from pathlib import Path
from typing import Any

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import yfinance

from ohmydata.providers.yfinance import (
    YFinanceClient,
    YFinanceFundamentalsRequest,
)

from .delivery import SyncError

ESTIMATES_FILE = "analyst_estimates.parquet"
HORIZONS = ("0q", "+1q", "0y", "+1y")
ESTIMATE_FIELDS = {
    f"{metric}_est_{period}": (source, horizon)
    for metric, source in (("eps", "earnings_estimate"), ("revenue", "revenue_estimate"))
    for period, horizon in zip(
        ("current_q", "next_q", "current_y", "next_y"), HORIZONS, strict=True
    )
}
ESTIMATES_SCHEMA = pa.schema(
    [
        ("symbol", pa.string()),
        ("observed_at", pa.timestamp("us", tz="UTC")),
        ("quote_type", pa.string()),
        ("provider_financial_currency", pa.string()),
        ("symbol_outcome", pa.string()),
        ("coverage", pa.string()),
        ("earnings_source_status", pa.string()),
        ("revenue_source_status", pa.string()),
        ("info_source_status", pa.string()),
        *((name, pa.float64()) for name in ESTIMATE_FIELDS),
        *((f"{name}_currency", pa.string()) for name in ESTIMATE_FIELDS),
        *(
            (f"{name}_methodology", pa.string())
            for name in ESTIMATE_FIELDS
            if name.startswith("eps_")
        ),
    ]
)


class ConsensusTicker:
    """Keep Yahoo's avg and exact relative labels through OMD normalization."""

    def __init__(self, ticker: Any) -> None:
        self.ticker = ticker
        self.frames: dict[str, pd.DataFrame] = {}

    @property
    def info(self) -> Any:
        return self.ticker.info

    @property
    def fast_info(self) -> Any:
        return self.ticker.fast_info

    def get_earnings_estimate(self) -> pd.DataFrame:
        return self._read("earnings_estimate", self.ticker.get_earnings_estimate())

    def get_revenue_estimate(self) -> pd.DataFrame:
        return self._read("revenue_estimate", self.ticker.get_revenue_estimate())

    def _read(self, source: str, frame: pd.DataFrame) -> pd.DataFrame:
        if not isinstance(frame, pd.DataFrame):
            raise TypeError("Analyst estimate response must be tabular")
        if not len(frame.index):
            return frame
        if "avg" not in frame or not frame.columns.is_unique or not frame.index.is_unique:
            raise ValueError("Analyst estimate response requires a unique avg and unique horizons")
        selected = frame.loc[frame.index.isin(HORIZONS)]
        if selected.empty:
            raise ValueError("Analyst estimate response has no recognized horizons")
        self.frames[source] = selected
        return selected[["avg"]]

    def text(self, source: str, horizon: str, field: str) -> str | None:
        frame = self.frames.get(source)
        if frame is None or horizon not in frame.index or field not in frame:
            return None
        value = frame.at[horizon, field]
        return value if isinstance(value, str) and value else None


def write_estimates(
    path: Path,
    symbols: tuple[str, ...],
    *,
    ticker_factory: Callable[[str], Any] = yfinance.Ticker,
) -> dict:
    tickers: dict[str, ConsensusTicker] = {}

    def consensus_ticker(symbol: str) -> ConsensusTicker:
        ticker = ConsensusTicker(ticker_factory(symbol))
        tickers[symbol] = ticker
        return ticker

    client = YFinanceClient(yf_module=yfinance, ticker_factory=consensus_ticker)
    # In this single-job process, let OMD classify and retry Yahoo failures.
    hide_exceptions = yfinance.config.debug.hide_exceptions
    yfinance.config.debug.hide_exceptions = False
    try:
        result = client.fetch_fundamentals(
            YFinanceFundamentalsRequest(
                symbols=symbols,
                include_financials=False,
                include_valuation=False,
                include_estimates=True,
            )
        )
    finally:
        yfinance.config.debug.hide_exceptions = hide_exceptions
    provenance = result.provenance
    if provenance is None or provenance.retrieved_at.utcoffset() is None:
        raise SyncError("OMD response omitted a timezone-aware analyst observation time")

    observed = provenance.retrieved_at.astimezone(UTC)
    rows = []
    for symbol in symbols:
        item = result.symbol_results.get(symbol)
        if item is None:
            raise SyncError(f"OMD omitted the analyst outcome for {symbol}")
        record = item.record
        excluded = record is not None and record.is_excluded
        estimates = record.estimates if record is not None and not excluded else None
        values = {name: getattr(estimates, name, None) for name in ESTIMATE_FIELDS}
        row = {
            "symbol": symbol,
            "observed_at": observed,
            "quote_type": record.quote_type if record is not None else None,
            "provider_financial_currency": (
                record.source_info.financial_currency if record is not None else None
            ),
            "symbol_outcome": item.outcome.value,
            "coverage": (
                "NOT_APPLICABLE"
                if excluded
                else "HAS_ESTIMATES"
                if any(value is not None for value in values.values())
                else "NO_ESTIMATES"
            ),
            **values,
        }
        ticker = tickers.get(symbol)
        if ticker is not None and not excluded:
            # yfinance broadcasts the first currency across all periods. The
            # nullable currency columns require evidence for the specific period.
            for name, (source, horizon) in ESTIMATE_FIELDS.items():
                if source == "earnings_estimate" and values[name] is not None:
                    row[f"{name}_methodology"] = ticker.text(source, horizon, "methodology")
        for source_name, column in (
            ("earnings_estimate", "earnings_source_status"),
            ("revenue_estimate", "revenue_source_status"),
            ("info", "info_source_status"),
        ):
            source = item.sources.get(source_name)
            row[column] = source.status.value if source is not None else None
        rows.append(row)

    pq.write_table(pa.Table.from_pylist(rows, schema=ESTIMATES_SCHEMA), path, compression="zstd")
    return {
        "symbols": list(symbols),
        "observed_at": observed.isoformat(),
        "with_estimates": sum(row["coverage"] == "HAS_ESTIMATES" for row in rows),
        "request_identity": provenance.request_identity,
        "effective_parameters": dict(provenance.effective_parameters),
        "fields": {
            name: f"{source}.{horizon}.avg" for name, (source, horizon) in ESTIMATE_FIELDS.items()
        },
    }

# Massive Provider (`ohmydata.providers.massive`)

`ohmydata.providers.massive` is a zero-extra stdlib REST adapter for **Massive** (formerly Polygon.io) US equity/ETF End-of-Day bars, market-wide grouped daily bars, dividends, and splits.

## Capabilities and Free-Tier Limits

- **Rate limiting (`FREE_TIER_RATE_LIMIT`)**: `MassiveClient` defaults to `MassiveRateLimitPolicy(max_requests=5, window_seconds=61.0)` so $0 Basic tier workloads stay safely within the 5 requests/minute cap. Paid plans can pass a higher policy or `rate_limit=None`.
- **History window**: Stocks Basic ($0) serves up to 2 years of EOD history (`adjusted=true` split-adjusted or `adjusted=false` unadjusted) plus `/stocks/v1/dividends` and `/stocks/v1/splits`.
- **Consolidated Tape**: Daily bars reflect US Consolidated Tape pricing and volume.
- **Credentials**: `api_key` is injected explicitly into `MassiveClient(api_key=...)` using `Authorization: Bearer` headers; the SDK never reads `.env` or environment variables, and rejects non-HTTPS or cross-host redirects.

## Timestamp and Adjustment Semantics

1. **UTC Trading Date Parsing**:
   Massive `/v2/aggs` daily timestamps (`t`) historically represent `00:00 America/New_York` (`04:00`/`05:00 UTC`), while recent `DELAYED` sessions may carry `02:00 UTC`. Converting `t` to a **UTC calendar date** preserves the exact US trading date in both cases.
2. **Dividend Total-Return Adjustment (`MassiveAdjustmentMode.TOTAL_RETURN`)**:
   Massive's `adjusted=true` bars are **split-adjusted only** (`native_bars_include_dividend_adjustment=False`). When `adjustment_mode=MassiveAdjustmentMode.TOTAL_RETURN` (default), `fetch_daily_bars` also fetches `/stocks/v1/dividends` and computes CRSP/Yahoo-style backward dividend-adjusted `adj_close` via `compute_backward_adj_close`.
   - Multiple distributions on the same `(symbol, ex_dividend_date)` are summed before computing `1 - total_cash / prior_close`.
   - Native `float` volumes from Massive are preserved without silent rounding (`BAR_SCHEMA` consumers needing `int64` should convert explicitly).

## Example

```python
from ohmydata.providers.massive import (
    FREE_TIER_RATE_LIMIT,
    MassiveAdjustmentMode,
    MassiveClient,
    MassiveDailyBarsRequest,
    MassiveGroupedDailyBarsRequest,
)

client = MassiveClient(
    api_key="FAKE_MASSIVE_API_KEY",
    rate_limit=FREE_TIER_RATE_LIMIT,  # default; pass None for unlimited paid tiers
)

res = client.fetch_daily_bars(
    MassiveDailyBarsRequest(
        symbols=("SPY", "QQQ", "BIL", "PDBC", "USMV"),
        start_date="2025-01-01",
        end_date="2026-12-09",
        adjustment_mode=MassiveAdjustmentMode.TOTAL_RETURN,
        include_actions=True,
    )
)
bars_df = res.to_pandas()
divs_df = res.dividends_to_pandas()

# Single-request daily update across the US market filtered to your universe
grouped = client.fetch_grouped_daily_bars(
    MassiveGroupedDailyBarsRequest(
        session_date="2026-12-09",
        symbols=("SPY", "QQQ", "BIL", "PDBC", "USMV"),
    )
)
```

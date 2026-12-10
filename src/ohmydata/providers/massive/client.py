"""Offline-testable stdlib client for Massive Stocks REST API."""

from __future__ import annotations

import random
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any, TypeVar

from ohmydata.core.errors import (
    AuthenticationError,
    EmptyResponseError,
    SchemaMismatchError,
)
from ohmydata.core.policy import AttemptRecord, RetryPolicy
from ohmydata.core.provenance import EmptyDisposition, FetchProvenance
from ohmydata.core.specs import RequestSpec

from ._adjustment import compute_backward_adj_close
from ._http import MassiveHttpSession
from ._parsers import parse_agg_bar, parse_dividend_row, parse_split_row
from ._transport import (
    SlidingWindowRateLimiter,
    _HttpsOnlyRedirectHandler,
    validate_base_url,
)
from .endpoints import (
    DIVIDEND_COLUMNS,
    FREE_TIER_RATE_LIMIT,
    SPLIT_COLUMNS,
    STANDARD_COLUMNS,
    MassiveAdjustmentMode,
    MassiveBatchPolicy,
    MassiveCorporateActionsRequest,
    MassiveDailyBar,
    MassiveDailyBarsRequest,
    MassiveDailyBarsResult,
    MassiveDividendEvent,
    MassiveDividendsResult,
    MassiveEmptyPolicy,
    MassiveGroupedDailyBarsRequest,
    MassiveGroupedDailyBarsResult,
    MassiveRateLimitPolicy,
    MassiveSplitEvent,
    MassiveSplitsResult,
    MassiveSymbolOutcome,
)

DEFAULT_BASE_URL = "https://api.massive.com"
_ANY_OF_CHUNK_SIZE = 25

_TAction = TypeVar("_TAction")


class MassiveClient:
    """Stdlib-only client for Massive Stocks EOD bars, grouped bars, dividends, and splits."""

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        opener: Callable[..., Any] | None = None,
        rate_limit: MassiveRateLimitPolicy | None = FREE_TIER_RATE_LIMIT,
        retry_policy: RetryPolicy | None = None,
        monotonic_clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
        random_value_fn: Callable[[], float] = random.random,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if not isinstance(api_key, str) or not api_key.strip():
            raise AuthenticationError("Massive api_key must be a non-empty string")
        if not isinstance(base_url, str) or not base_url.strip():
            raise ValueError("base_url must be a non-empty string")
        if rate_limit is not None and not isinstance(rate_limit, MassiveRateLimitPolicy):
            raise TypeError("rate_limit must be MassiveRateLimitPolicy or None")

        cleaned_key = api_key.strip()
        self._base_url = validate_base_url(base_url)
        parsed_base = urllib.parse.urlsplit(self._base_url)
        base_host = parsed_base.hostname
        base_port = parsed_base.port
        resolved_opener = opener or urllib.request.build_opener(_HttpsOnlyRedirectHandler()).open
        rate_limiter = (
            SlidingWindowRateLimiter(rate_limit, clock=monotonic_clock, sleep=sleep_fn)
            if rate_limit is not None
            else None
        )
        resolved_retry = retry_policy or RetryPolicy(
            max_attempts=3,
            base_delay_seconds=1.0,
            backoff_multiplier=2.0,
            max_delay_seconds=65.0,
            jitter_ratio=0.0,
        )
        self._http = MassiveHttpSession(
            api_key=cleaned_key,
            base_host=base_host,
            base_port=base_port,
            opener=resolved_opener,
            rate_limiter=rate_limiter,
            default_retry_policy=resolved_retry,
            sleep_fn=sleep_fn,
            random_value_fn=random_value_fn,
        )
        self._clock = clock

    def __repr__(self) -> str:
        return f"MassiveClient(base_url={self._base_url!r}, api_key='***')"

    def _build_provenance(
        self,
        *,
        endpoint: str,
        parameters: dict[str, Any],
        fields: tuple[str, ...],
        attempts: list[AttemptRecord],
        row_count: int,
        columns: tuple[str, ...],
        warnings: list[str],
    ) -> FetchProvenance:
        spec = RequestSpec(
            provider="massive",
            endpoint=endpoint,
            parameters=parameters,
            fields=fields,
        )
        return FetchProvenance.from_request(
            spec,
            retrieved_at=self._clock(),
            attempts=tuple(attempts),
            row_count=row_count,
            columns=columns,
            warnings=tuple(sorted(set(warnings))),
            snapshot_identities=(),
            empty_disposition=(
                EmptyDisposition.ALLOWED_EMPTY if row_count == 0 else EmptyDisposition.NOT_EMPTY
            ),
        )

    def _fetch_chunked_actions(
        self,
        request: MassiveCorporateActionsRequest,
        *,
        path: str,
        endpoint_name: str,
        date_field: str,
        columns: tuple[str, ...],
        parser: Callable[[Any], _TAction],
        symbol_of: Callable[[_TAction], str],
        date_of: Callable[[_TAction], date],
        event_id_of: Callable[[_TAction], str | None],
        sort_key: Callable[[_TAction], tuple[Any, ...]],
    ) -> tuple[tuple[_TAction, ...], FetchProvenance]:
        start_d, end_d = request.start, request.end
        all_events: list[_TAction] = []
        seen_ids: set[tuple[str, date, str]] = set()
        all_attempts: list[AttemptRecord] = []
        all_warnings: list[str] = []

        for idx in range(0, len(request.symbols), _ANY_OF_CHUNK_SIZE):
            chunk = request.symbols[idx : idx + _ANY_OF_CHUNK_SIZE]
            chunk_set = set(chunk)
            query = urllib.parse.urlencode(
                {
                    "ticker.any_of": ",".join(chunk),
                    f"{date_field}.gte": start_d.isoformat(),
                    f"{date_field}.lte": end_d.isoformat(),
                    "limit": str(request.limit),
                }
            )
            url = f"{self._base_url}{path}?{query}"
            raw_rows, attempts, warnings = self._http.fetch_paginated(
                url, timeout=request.timeout, retry_policy=request.retry_policy
            )
            all_attempts.extend(attempts)
            all_warnings.extend(warnings)
            for item in raw_rows:
                ev = parser(item)
                sym = symbol_of(ev)
                ev_date = date_of(ev)
                if sym not in chunk_set or not (start_d <= ev_date <= end_d):
                    continue
                ev_id = event_id_of(ev)
                if ev_id:
                    dedup_key = (sym, ev_date, ev_id)
                    if dedup_key in seen_ids:
                        continue
                    seen_ids.add(dedup_key)
                all_events.append(ev)

        all_events.sort(key=sort_key)
        if not all_events and request.empty_policy == MassiveEmptyPolicy.ERROR:
            raise EmptyResponseError(f"Massive {path} returned 0 rows for {request.symbols}")

        provenance = self._build_provenance(
            endpoint=endpoint_name,
            parameters={
                "symbols": list(request.symbols),
                "start_date": start_d,
                "end_date": end_d,
                "limit": request.limit,
            },
            fields=columns,
            attempts=all_attempts,
            row_count=len(all_events),
            columns=columns,
            warnings=all_warnings,
        )
        return tuple(all_events), provenance

    def fetch_dividends(self, request: MassiveCorporateActionsRequest) -> MassiveDividendsResult:
        """Fetch cash dividend events from ``/stocks/v1/dividends``."""
        events, provenance = self._fetch_chunked_actions(
            request,
            path="/stocks/v1/dividends",
            endpoint_name="stocks_v1_dividends",
            date_field="ex_dividend_date",
            columns=DIVIDEND_COLUMNS,
            parser=parse_dividend_row,
            symbol_of=lambda d: d.symbol,
            date_of=lambda d: d.ex_dividend_date,
            event_id_of=lambda d: d.event_id,
            sort_key=lambda d: (d.symbol, d.ex_dividend_date, d.event_id or ""),
        )
        return MassiveDividendsResult(
            dividends=events,
            requested_symbols=request.symbols,
            start_date=request.start,
            end_date=request.end,
            provenance=provenance,
        )

    def fetch_splits(self, request: MassiveCorporateActionsRequest) -> MassiveSplitsResult:
        """Fetch stock split events from ``/stocks/v1/splits``."""
        events, provenance = self._fetch_chunked_actions(
            request,
            path="/stocks/v1/splits",
            endpoint_name="stocks_v1_splits",
            date_field="execution_date",
            columns=SPLIT_COLUMNS,
            parser=parse_split_row,
            symbol_of=lambda s: s.symbol,
            date_of=lambda s: s.execution_date,
            event_id_of=lambda s: s.event_id,
            sort_key=lambda s: (s.symbol, s.execution_date, s.event_id or ""),
        )
        return MassiveSplitsResult(
            splits=events,
            requested_symbols=request.symbols,
            start_date=request.start,
            end_date=request.end,
            provenance=provenance,
        )

    def fetch_grouped_daily_bars(
        self, request: MassiveGroupedDailyBarsRequest
    ) -> MassiveGroupedDailyBarsResult:
        """Fetch all US stock/ETF EOD bars for one session via ``/v2/aggs/grouped``."""
        session_d = request.session
        query = urllib.parse.urlencode(
            {
                "adjusted": "true" if request.adjusted else "false",
                "include_otc": "true" if request.include_otc else "false",
            }
        )
        url = (
            f"{self._base_url}/v2/aggs/grouped/locale/us/market/stocks/"
            f"{session_d.isoformat()}?{query}"
        )
        raw_rows, attempts, warnings = self._http.fetch_paginated(
            url, timeout=request.timeout, retry_policy=request.retry_policy
        )
        symbol_filter = set(request.symbols) if request.symbols is not None else None
        dedup_bars: dict[tuple[str, date], MassiveDailyBar] = {}
        for item in raw_rows:
            if not isinstance(item, dict):
                raise SchemaMismatchError("Massive grouped agg row must be a dict")
            tkr = item.get("T")
            if not isinstance(tkr, str) or not tkr.strip():
                raise SchemaMismatchError("Massive grouped agg row missing ticker 'T'")
            norm_sym = tkr.strip().upper()
            if symbol_filter is not None and norm_sym not in symbol_filter:
                continue
            parsed = parse_agg_bar(item, norm_sym)
            dedup_bars[(parsed.symbol, parsed.date)] = parsed

        bars = sorted(dedup_bars.values(), key=lambda b: (b.symbol, b.date))
        if not bars and request.empty_policy == MassiveEmptyPolicy.ERROR:
            raise EmptyResponseError(
                f"Massive grouped daily bars returned 0 matching rows for {session_d}"
            )

        provenance = self._build_provenance(
            endpoint="v2_aggs_grouped_daily",
            parameters={
                "session_date": session_d,
                "symbols": list(request.symbols) if request.symbols is not None else None,
                "adjusted": request.adjusted,
                "include_otc": request.include_otc,
            },
            fields=STANDARD_COLUMNS,
            attempts=attempts,
            row_count=len(bars),
            columns=STANDARD_COLUMNS,
            warnings=warnings,
        )
        return MassiveGroupedDailyBarsResult(
            bars=tuple(bars),
            session_date=session_d,
            adjusted=request.adjusted,
            include_otc=request.include_otc,
            requested_symbols=request.symbols,
            provenance=provenance,
        )

    def fetch_daily_bars(self, request: MassiveDailyBarsRequest) -> MassiveDailyBarsResult:
        """Fetch daily bars for requested symbols with optional dividend total-return adjustment."""
        start_d, end_d = request.start, request.end
        split_adjusted = request.adjustment_mode != MassiveAdjustmentMode.UNADJUSTED
        all_bars: list[MassiveDailyBar] = []
        all_attempts: list[AttemptRecord] = []
        all_warnings: list[str] = []
        outcomes: dict[str, MassiveSymbolOutcome] = {}
        returned_symbols: list[str] = []

        for sym in request.symbols:
            encoded_sym = urllib.parse.quote(sym, safe="")
            query = urllib.parse.urlencode(
                {
                    "adjusted": "true" if split_adjusted else "false",
                    "sort": "asc",
                    "limit": str(request.limit),
                }
            )
            url = (
                f"{self._base_url}/v2/aggs/ticker/{encoded_sym}/range/1/day/"
                f"{start_d.isoformat()}/{end_d.isoformat()}?{query}"
            )
            raw_rows, attempts, warnings = self._http.fetch_paginated(
                url, timeout=request.timeout, retry_policy=request.retry_policy
            )
            all_attempts.extend(attempts)
            all_warnings.extend(warnings)

            sym_bars: dict[date, MassiveDailyBar] = {}
            for item in raw_rows:
                parsed = parse_agg_bar(item, sym)
                if start_d <= parsed.date <= end_d:
                    sym_bars[parsed.date] = parsed

            if not sym_bars:
                outcomes[sym] = MassiveSymbolOutcome.EMPTY
                if request.batch_policy == MassiveBatchPolicy.STRICT:
                    raise EmptyResponseError(
                        f"Massive daily bars returned 0 rows for symbol {sym} "
                        f"in [{start_d}, {end_d}]"
                    )
                continue

            outcomes[sym] = MassiveSymbolOutcome.COMPLETE
            returned_symbols.append(sym)
            all_bars.extend(sym_bars[d] for d in sorted(sym_bars))

        dividends: tuple[MassiveDividendEvent, ...] = ()
        splits: tuple[MassiveSplitEvent, ...] = ()
        action_provenances: list[FetchProvenance] = []

        need_dividends = bool(returned_symbols) and (
            request.adjustment_mode == MassiveAdjustmentMode.TOTAL_RETURN or request.include_actions
        )
        need_splits = bool(returned_symbols) and request.include_actions

        if need_dividends:
            div_res = self.fetch_dividends(
                MassiveCorporateActionsRequest(
                    symbols=tuple(returned_symbols),
                    start_date=start_d,
                    end_date=end_d,
                    empty_policy=MassiveEmptyPolicy.ALLOW,
                    timeout=request.timeout,
                    retry_policy=request.retry_policy,
                )
            )
            dividends = div_res.dividends
            if div_res.provenance is not None:
                action_provenances.append(div_res.provenance)

        if need_splits:
            split_res = self.fetch_splits(
                MassiveCorporateActionsRequest(
                    symbols=tuple(returned_symbols),
                    start_date=start_d,
                    end_date=end_d,
                    empty_policy=MassiveEmptyPolicy.ALLOW,
                    timeout=request.timeout,
                    retry_policy=request.retry_policy,
                )
            )
            splits = split_res.splits
            if split_res.provenance is not None:
                action_provenances.append(split_res.provenance)

        final_bars: tuple[MassiveDailyBar, ...]
        if request.adjustment_mode == MassiveAdjustmentMode.TOTAL_RETURN:
            final_bars = compute_backward_adj_close(all_bars, dividends)
        else:
            all_bars.sort(key=lambda b: (b.symbol, b.date))
            final_bars = tuple(all_bars)

        provenance = self._build_provenance(
            endpoint="v2_aggs_daily_bars",
            parameters={
                "symbols": list(request.symbols),
                "start_date": start_d,
                "end_date": end_d,
                "adjustment_mode": request.adjustment_mode.value,
                "batch_policy": request.batch_policy.value,
                "include_actions": request.include_actions,
                "limit": request.limit,
            },
            fields=STANDARD_COLUMNS,
            attempts=all_attempts,
            row_count=len(final_bars),
            columns=STANDARD_COLUMNS,
            warnings=all_warnings,
        )
        return MassiveDailyBarsResult(
            bars=final_bars,
            requested_symbols=request.symbols,
            returned_symbols=tuple(returned_symbols),
            start_date=start_d,
            end_date=end_d,
            adjustment_mode=request.adjustment_mode,
            symbol_outcomes=outcomes,
            dividends=dividends,
            splits=splits,
            provenance=provenance,
            action_provenances=tuple(action_provenances),
        )


__all__ = [
    "DEFAULT_BASE_URL",
    "MassiveClient",
    "SlidingWindowRateLimiter",
    "_HttpsOnlyRedirectHandler",
]

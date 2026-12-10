"""Offline tests for ohmydata.providers.massive."""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import UTC, date, datetime
from email.message import Message
from typing import Any, Self

import pandas as pd
import pytest

from ohmydata.core.errors import (
    AuthenticationError,
    EmptyResponseError,
    PaginationError,
    PermanentProviderError,
    PermissionDeniedError,
    RetryExhaustedError,
    SchemaMismatchError,
)
from ohmydata.core.policy import RetryPolicy
from ohmydata.core.provenance import EmptyDisposition
from ohmydata.providers.massive import (
    DEFAULT_BASE_URL,
    FREE_TIER_RATE_LIMIT,
    MASSIVE_CAPABILITIES,
    MassiveAdjustmentMode,
    MassiveBatchPolicy,
    MassiveClient,
    MassiveCorporateActionsRequest,
    MassiveDailyBar,
    MassiveDailyBarsRequest,
    MassiveDividendEvent,
    MassiveEmptyPolicy,
    MassiveGroupedDailyBarsRequest,
    MassiveRateLimitPolicy,
    compute_backward_adj_close,
    parse_retry_after_seconds,
    redact_secret,
)
from ohmydata.providers.massive._transport import _HttpsOnlyRedirectHandler

_FAKE_KEY = "FAKE_MASSIVE_TEST_KEY_123"


class _FakeResponse:
    def __init__(self, payload: dict[str, Any] | bytes) -> None:
        self._raw = (
            payload
            if isinstance(payload, bytes)
            else json.dumps(payload, separators=(",", ":")).encode("utf-8")
        )

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        return None


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _epoch_ms(dt_str: str) -> int:
    return int(datetime.fromisoformat(dt_str).timestamp() * 1000)


def _make_client(
    handler: Callable[[urllib.request.Request, float], Any],
    *,
    rate_limit: MassiveRateLimitPolicy | None = None,
    retry_policy: RetryPolicy | None = None,
    clock: _FakeClock | None = None,
) -> tuple[MassiveClient, _FakeClock, list[urllib.request.Request]]:
    fake_clock = clock or _FakeClock()
    seen_requests: list[urllib.request.Request] = []

    def opener(req: urllib.request.Request, timeout: float = 30.0) -> Any:
        seen_requests.append(req)
        return handler(req, timeout)

    client = MassiveClient(
        _FAKE_KEY,
        opener=opener,
        rate_limit=rate_limit,
        retry_policy=retry_policy,
        monotonic_clock=fake_clock.monotonic,
        sleep_fn=fake_clock.sleep,
        random_value_fn=lambda: 0.5,
        clock=lambda: datetime(2026, 12, 10, 5, 0, tzinfo=UTC),
    )
    return client, fake_clock, seen_requests


def test_capabilities_and_secret_redaction() -> None:
    assert MASSIVE_CAPABILITIES.free_tier_requests_per_minute == 5
    assert MASSIVE_CAPABILITIES.free_tier_history_years == 2
    assert MASSIVE_CAPABILITIES.native_bars_include_dividend_adjustment is False
    assert FREE_TIER_RATE_LIMIT == MassiveRateLimitPolicy(max_requests=5, window_seconds=61.0)

    client = MassiveClient(_FAKE_KEY, opener=lambda *a, **kw: None)
    assert _FAKE_KEY not in repr(client)
    assert _FAKE_KEY not in redact_secret(f"Bearer {_FAKE_KEY} failed", _FAKE_KEY)
    assert parse_retry_after_seconds("inf") is None
    assert parse_retry_after_seconds("nan") is None
    assert parse_retry_after_seconds("-5") is None
    assert parse_retry_after_seconds("12.5") == 12.5


def test_request_and_client_validation_fail_fast() -> None:
    with pytest.raises(AuthenticationError):
        MassiveClient("   ")
    with pytest.raises(ValueError, match="https://"):
        MassiveClient(_FAKE_KEY, base_url="http://api.massive.com")
    with pytest.raises(ValueError, match="https://"):
        MassiveClient(_FAKE_KEY, base_url="https://user:pass@api.massive.com")
    with pytest.raises(TypeError):
        MassiveClient(_FAKE_KEY, rate_limit="bad")  # type: ignore[arg-type]

    with pytest.raises(ValueError):
        MassiveRateLimitPolicy(max_requests=0)
    with pytest.raises(ValueError):
        MassiveRateLimitPolicy(max_requests=5, window_seconds=-1.0)

    with pytest.raises(ValueError):
        MassiveDailyBarsRequest(symbols=(), start_date="2026-01-01", end_date="2026-01-10")
    with pytest.raises(ValueError):
        MassiveDailyBarsRequest(
            symbols=("SPY", "spy"), start_date="2026-01-01", end_date="2026-01-10"
        )
    with pytest.raises(ValueError):
        MassiveDailyBarsRequest(symbols=("SPY",), start_date="2026-02-01", end_date="2026-01-01")
    with pytest.raises(ValueError):
        MassiveDailyBarsRequest(
            symbols=("SPY",), start_date="2026-01-01", end_date="2026-01-10", limit=50001
        )


def test_utc_date_parsing_preserves_recent_0200_utc_delayed_bars() -> None:
    def handler(req: urllib.request.Request, _timeout: float) -> _FakeResponse:
        assert req.headers.get("Authorization") == f"Bearer {_FAKE_KEY}"
        if "/v2/aggs/ticker/SPY/" in req.full_url:
            return _FakeResponse(
                {
                    "status": "DELAYED",
                    "results": [
                        {
                            "t": _epoch_ms("2026-12-04T05:00:00+00:00"),
                            "o": 729.0,
                            "h": 730.0,
                            "l": 727.0,
                            "c": 728.08,
                            "v": 54081000.25,
                        },
                        {
                            "t": _epoch_ms("2026-12-07T02:00:00+00:00"),
                            "o": 722.0,
                            "h": 725.0,
                            "l": 720.0,
                            "c": 721.14,
                            "v": 40041000.5,
                        },
                    ],
                }
            )
        return _FakeResponse({"status": "OK", "results": []})

    client, _, reqs = _make_client(handler)
    res = client.fetch_daily_bars(
        MassiveDailyBarsRequest(
            symbols=("spy",),
            start_date="2026-12-04",
            end_date="2026-12-07",
            adjustment_mode=MassiveAdjustmentMode.TOTAL_RETURN,
        )
    )
    assert [b.date for b in res.bars] == [date(2026, 12, 4), date(2026, 12, 7)]
    assert res.bars[0].volume == pytest.approx(54081000.25)
    assert res.provenance is not None
    assert res.provenance.warnings == ("status=DELAYED",)
    assert _FAKE_KEY not in json.dumps(res.provenance.to_dict())
    assert len(reqs) == 3  # aggs + dividends + splits


def test_total_return_backward_dividend_adjustment_and_same_day_merge() -> None:
    bars = [
        MassiveDailyBar("PDBC", date(2026, 12, 1), 18.0, 18.1, 17.9, 18.0, None, 1000.0),
        MassiveDailyBar("PDBC", date(2026, 12, 2), 18.0, 18.05, 17.9, 17.95, None, 1200.0),
        MassiveDailyBar("PDBC", date(2026, 12, 3), 13.37, 13.40, 13.35, 13.38, None, 2500.0),
    ]
    # Split total 4.48708 across two distributions on the same ex_dividend_date
    divs = [
        MassiveDividendEvent(
            symbol="PDBC",
            ex_dividend_date=date(2026, 12, 3),
            cash_amount=4.0,
            split_adjusted_cash_amount=4.0,
        ),
        MassiveDividendEvent(
            symbol="PDBC",
            ex_dividend_date=date(2026, 12, 3),
            cash_amount=0.999,
            split_adjusted_cash_amount=0.48708,
        ),
        # Ex-date on first bar does not adjust any bar strictly before start
        MassiveDividendEvent(
            symbol="PDBC",
            ex_dividend_date=date(2026, 12, 1),
            cash_amount=0.25,
            split_adjusted_cash_amount=0.25,
        ),
    ]
    adjusted = compute_backward_adj_close(bars, divs)
    expected_factor = 1.0 - (4.48708 / 17.95)
    assert adjusted[0].adj_close == pytest.approx(18.0 * expected_factor)
    assert adjusted[1].adj_close == pytest.approx(17.95 * expected_factor)
    assert adjusted[2].adj_close == pytest.approx(13.38)

    with pytest.raises(ValueError, match=">="):
        compute_backward_adj_close(
            bars,
            [MassiveDividendEvent("PDBC", date(2026, 12, 3), cash_amount=20.0)],
        )


def test_adjustment_modes_and_pandas_conversion() -> None:
    def handler(req: urllib.request.Request, _timeout: float) -> _FakeResponse:
        if "/v2/aggs/" in req.full_url:
            return _FakeResponse(
                {
                    "status": "OK",
                    "results": [
                        {
                            "t": _epoch_ms("2026-11-30T05:00:00+00:00"),
                            "o": 91.67,
                            "h": 91.67,
                            "l": 91.66,
                            "c": 91.67,
                            "v": 100.5,
                        },
                        {
                            "t": _epoch_ms("2026-12-01T05:00:00+00:00"),
                            "o": 91.39,
                            "h": 91.39,
                            "l": 91.38,
                            "c": 91.39,
                            "v": 200.0,
                        },
                    ],
                }
            )
        if "/stocks/v1/dividends" in req.full_url:
            return _FakeResponse(
                {
                    "status": "OK",
                    "results": [
                        {
                            "ticker": "BIL",
                            "ex_dividend_date": "2026-12-01",
                            "cash_amount": 0.29709,
                            "split_adjusted_cash_amount": 0.29709,
                            "historical_adjustment_factor": 0.996759,
                            "currency": "USD",
                            "distribution_type": "recurring",
                            "frequency": 12,
                        }
                    ],
                }
            )
        return _FakeResponse(
            {
                "status": "OK",
                "results": [
                    {
                        "ticker": "BIL",
                        "execution_date": "2026-12-01",
                        "split_from": 1,
                        "split_to": 2,
                        "adjustment_type": "forward_split",
                    }
                ],
            }
        )

    client, _, reqs = _make_client(handler)
    raw_res = client.fetch_daily_bars(
        MassiveDailyBarsRequest(
            symbols=("BIL",),
            start_date="2026-11-30",
            end_date="2026-12-01",
            adjustment_mode=MassiveAdjustmentMode.UNADJUSTED,
            include_actions=False,
        )
    )
    assert "adjusted=false" in reqs[0].full_url
    assert len(reqs) == 1
    assert all(b.adj_close is None for b in raw_res.bars)

    tr_res = client.fetch_daily_bars(
        MassiveDailyBarsRequest(
            symbols=("BIL",),
            start_date="2026-11-30",
            end_date="2026-12-01",
            adjustment_mode=MassiveAdjustmentMode.TOTAL_RETURN,
            include_actions=True,
        )
    )
    df = tr_res.to_pandas()
    assert list(df.columns) == [
        "symbol",
        "date",
        "open",
        "high",
        "low",
        "close",
        "adj_close",
        "volume",
    ]
    assert pd.api.types.is_float_dtype(df["volume"].dtype)
    assert df.loc[0, "adj_close"] == pytest.approx(91.67 * (1.0 - 0.29709 / 91.67))
    assert df.loc[1, "adj_close"] == pytest.approx(91.39)
    assert len(tr_res.dividends_to_pandas()) == 1
    assert len(tr_res.splits_to_pandas()) == 1


def test_free_tier_rate_limiter_enforces_5_per_61s_window() -> None:
    def handler(_req: urllib.request.Request, _timeout: float) -> _FakeResponse:
        return _FakeResponse({"status": "OK", "results": []})

    clock = _FakeClock(start=100.0)
    client, _, _ = _make_client(
        handler,
        rate_limit=FREE_TIER_RATE_LIMIT,
        clock=clock,
    )
    for idx in range(11):
        client.fetch_dividends(
            MassiveCorporateActionsRequest(
                symbols=("SPY",),
                start_date=date(2026, 1, 1),
                end_date=date(2026, 1, 2),
                empty_policy=MassiveEmptyPolicy.ALLOW,
            )
        )
        if idx < 4:
            assert clock.sleeps == []
        clock.now += 0.5

    # Requests 1..5 occupy [100.0..102.0]; req 6 waits 58.5s to 161.0, req 11 waits 58.5s to 222.0
    assert len(clock.sleeps) == 2
    assert clock.sleeps[0] == pytest.approx(61.0 - 5 * 0.5)
    assert clock.sleeps[1] == pytest.approx(61.0 - 5 * 0.5)


def test_grouped_daily_bars_filtering_and_empty_policy() -> None:
    def handler(req: urllib.request.Request, _timeout: float) -> _FakeResponse:
        assert "/v2/aggs/grouped/locale/us/market/stocks/2026-12-09" in req.full_url
        return _FakeResponse(
            {
                "status": "OK",
                "results": [
                    {
                        "T": "SPY",
                        "t": _epoch_ms("2026-12-09T02:00:00+00:00"),
                        "o": 722.0,
                        "h": 726.0,
                        "l": 721.0,
                        "c": 724.75,
                        "v": 46579000.0,
                    },
                    {
                        "T": "AAPL",
                        "t": _epoch_ms("2026-12-09T02:00:00+00:00"),
                        "o": 240.0,
                        "h": 241.0,
                        "l": 239.0,
                        "c": 240.5,
                        "v": 1000.0,
                    },
                ],
            }
        )

    client, _, _ = _make_client(handler)
    res = client.fetch_grouped_daily_bars(
        MassiveGroupedDailyBarsRequest(session_date="2026-12-09", symbols=("SPY",))
    )
    assert len(res.bars) == 1
    assert res.bars[0].symbol == "SPY"
    assert res.bars[0].date == date(2026, 12, 9)

    with pytest.raises(EmptyResponseError):
        client.fetch_grouped_daily_bars(
            MassiveGroupedDailyBarsRequest(
                session_date="2026-12-09",
                symbols=("MISSING",),
                empty_policy=MassiveEmptyPolicy.ERROR,
            )
        )


def test_pagination_chunking_and_cycle_rejection() -> None:
    seen_urls: list[str] = []

    def paginated_handler(req: urllib.request.Request, _timeout: float) -> _FakeResponse:
        seen_urls.append(req.full_url)
        if "cursor=p2" in req.full_url:
            sym = "T25" if "chunk=1" in req.full_url else "T01"
            return _FakeResponse(
                {
                    "status": "OK",
                    "results": [
                        # Duplicate event_id across page boundary must be deduplicated
                        {
                            "id": "dup-id-1",
                            "ticker": "T00",
                            "ex_dividend_date": "2026-06-18",
                            "cash_amount": 1.90352,
                        },
                        {
                            "id": f"id-{sym}",
                            "ticker": sym,
                            "ex_dividend_date": "2026-06-22",
                            "cash_amount": 0.81349,
                        },
                    ],
                }
            )
        chunk_tag = "chunk=1" if "T25" in req.full_url else "chunk=0"
        return _FakeResponse(
            {
                "status": "OK",
                "results": [
                    {
                        "id": "dup-id-1",
                        "ticker": "T00" if chunk_tag == "chunk=0" else "T25",
                        "ex_dividend_date": "2026-06-18",
                        "cash_amount": 1.90352,
                    },
                    {
                        "id": "out-of-chunk",
                        "ticker": "INTRUDER",
                        "ex_dividend_date": "2026-06-18",
                        "cash_amount": 9.99,
                    },
                ],
                "next_url": f"{DEFAULT_BASE_URL}/stocks/v1/dividends?cursor=p2&{chunk_tag}",
            }
        )

    client, _, _ = _make_client(paginated_handler)
    syms = tuple(f"T{i:02d}" for i in range(26))
    res = client.fetch_dividends(
        MassiveCorporateActionsRequest(symbols=syms, start_date="2026-01-01", end_date="2026-12-31")
    )
    assert (
        len(res.dividends) == 4
    )  # T00, T01 in chunk 0; T25 (x2 events) in chunk 1; INTRUDER & dup filtered
    assert {d.symbol for d in res.dividends} == {"T00", "T01", "T25"}
    assert len(seen_urls) == 4

    def cycle_handler(_req: urllib.request.Request, _timeout: float) -> _FakeResponse:
        return _FakeResponse(
            {
                "status": "OK",
                "results": [],
                "next_url": f"{DEFAULT_BASE_URL}/stocks/v1/dividends?cursor=same",
            }
        )

    cycle_client, _, _ = _make_client(cycle_handler)
    with pytest.raises(PaginationError, match="cycle"):
        cycle_client.fetch_dividends(
            MassiveCorporateActionsRequest(
                symbols=("SPY",), start_date="2026-01-01", end_date="2026-12-31"
            )
        )

    def evil_next_handler(_req: urllib.request.Request, _timeout: float) -> _FakeResponse:
        return _FakeResponse(
            {
                "status": "OK",
                "results": [],
                "next_url": "https://evil.example.com/steal",
            }
        )

    evil_client, _, _ = _make_client(evil_next_handler)
    with pytest.raises(PaginationError, match="unsafe next_url"):
        evil_client.fetch_dividends(
            MassiveCorporateActionsRequest(
                symbols=("SPY",), start_date="2026-01-01", end_date="2026-12-31"
            )
        )


def test_http_error_classification_retry_after_and_no_secret_leak() -> None:
    def make_http_err(code: int, msg: str, headers: dict[str, str] | None = None) -> Exception:
        hdrs = Message()
        for k, v in (headers or {}).items():
            hdrs[k] = v
        return urllib.error.HTTPError(
            f"{DEFAULT_BASE_URL}/test?apiKey={_FAKE_KEY}",
            code,
            msg,
            hdrs,
            io.BytesIO(b""),
        )

    def auth_err_handler(_req: urllib.request.Request, _timeout: float) -> Any:
        raise make_http_err(401, f"Unauthorized token {_FAKE_KEY}")

    auth_client, clock, reqs = _make_client(
        auth_err_handler, retry_policy=RetryPolicy(max_attempts=3)
    )
    with pytest.raises(AuthenticationError) as exc_info:
        auth_client.fetch_splits(
            MassiveCorporateActionsRequest(
                symbols=("NVDA",), start_date="2024-01-01", end_date="2024-12-31"
            )
        )
    assert len(reqs) == 1  # No retry on 401
    assert clock.sleeps == []
    assert _FAKE_KEY not in str(exc_info.value)

    def perm_handler(_req: urllib.request.Request, _timeout: float) -> Any:
        raise make_http_err(403, "Plan upgrade required")

    perm_client, _, reqs = _make_client(perm_handler, retry_policy=RetryPolicy(max_attempts=3))
    with pytest.raises(PermissionDeniedError):
        perm_client.fetch_splits(
            MassiveCorporateActionsRequest(
                symbols=("NVDA",), start_date="2024-01-01", end_date="2024-12-31"
            )
        )
    assert len(reqs) == 1

    calls = 0

    def rate_limit_then_ok(_req: urllib.request.Request, _timeout: float) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise make_http_err(429, "Too Many Requests", {"Retry-After": "65"})
        return _FakeResponse({"status": "OK", "results": []})

    rl_client, rl_clock, _ = _make_client(
        rate_limit_then_ok,
        retry_policy=RetryPolicy(max_attempts=2, base_delay_seconds=1.0, max_delay_seconds=60.0),
    )
    res = rl_client.fetch_splits(
        MassiveCorporateActionsRequest(
            symbols=("NVDA",),
            start_date="2024-01-01",
            end_date="2024-12-31",
            empty_policy=MassiveEmptyPolicy.ALLOW,
        )
    )
    assert rl_clock.sleeps == [65.0]
    assert res.provenance is not None
    assert res.provenance.empty_disposition == EmptyDisposition.ALLOWED_EMPTY
    assert len(res.provenance.attempts) == 2

    def always_503(_req: urllib.request.Request, _timeout: float) -> Any:
        raise make_http_err(503, f"Service unavailable {_FAKE_KEY}")

    fail_client, fail_clock, fail_reqs = _make_client(
        always_503,
        retry_policy=RetryPolicy(max_attempts=2, base_delay_seconds=2.0),
    )
    with pytest.raises(RetryExhaustedError) as exhaust_info:
        fail_client.fetch_splits(
            MassiveCorporateActionsRequest(
                symbols=("NVDA",), start_date="2024-01-01", end_date="2024-12-31"
            )
        )
    assert len(fail_reqs) == 2
    assert fail_clock.sleeps == [2.0]
    assert exhaust_info.value.__cause__ is not None
    assert _FAKE_KEY not in str(exhaust_info.value.__cause__)


def test_batch_policy_and_schema_mismatch_and_redirect_guard() -> None:
    def partial_handler(req: urllib.request.Request, _timeout: float) -> _FakeResponse:
        if "/ticker/EMPTY/" in req.full_url:
            return _FakeResponse({"status": "OK", "results": []})
        if "/v2/aggs/" in req.full_url:
            return _FakeResponse(
                {
                    "status": "OK",
                    "results": [
                        {
                            "t": _epoch_ms("2026-12-09T02:00:00+00:00"),
                            "o": 10.0,
                            "h": 10.5,
                            "l": 9.5,
                            "c": 10.2,
                            "v": 500.0,
                        }
                    ],
                }
            )
        return _FakeResponse({"status": "OK", "results": []})

    client, _, _ = _make_client(partial_handler)
    with pytest.raises(EmptyResponseError, match="EMPTY"):
        client.fetch_daily_bars(
            MassiveDailyBarsRequest(
                symbols=("SPY", "EMPTY"),
                start_date="2026-12-09",
                end_date="2026-12-09",
                batch_policy=MassiveBatchPolicy.STRICT,
            )
        )

    partial = client.fetch_daily_bars(
        MassiveDailyBarsRequest(
            symbols=("SPY", "EMPTY"),
            start_date="2026-12-09",
            end_date="2026-12-09",
            batch_policy=MassiveBatchPolicy.ALLOW_PARTIAL,
        )
    )
    assert partial.returned_symbols == ("SPY",)
    assert partial.symbol_outcomes["EMPTY"].value == "EMPTY"

    bad_client, _, _ = _make_client(lambda _r, _t: _FakeResponse(b"not json"))
    with pytest.raises(SchemaMismatchError):
        bad_client.fetch_dividends(
            MassiveCorporateActionsRequest(
                symbols=("SPY",), start_date="2026-01-01", end_date="2026-01-02"
            )
        )

    missing_status_client, _, _ = _make_client(lambda _r, _t: _FakeResponse({}))
    with pytest.raises(SchemaMismatchError, match="status"):
        missing_status_client.fetch_dividends(
            MassiveCorporateActionsRequest(
                symbols=("SPY",), start_date="2026-01-01", end_date="2026-01-02"
            )
        )

    redir = _HttpsOnlyRedirectHandler()
    req = urllib.request.Request(f"{DEFAULT_BASE_URL}/v2/aggs/test")
    with pytest.raises(PermanentProviderError, match="non-HTTPS"):
        redir.redirect_request(req, None, 302, "Found", Message(), "http://api.massive.com/next")
    with pytest.raises(PermanentProviderError, match="cross-host"):
        redir.redirect_request(req, None, 302, "Found", Message(), "https://other.example.com/next")

"""Bounded HTTP download and cover-prefix streaming helpers for SEC ADR filings."""

from __future__ import annotations

import http.client
from collections.abc import Callable

from ._financials_sync_state import SecRateLimiter
from .errors import PermanentProviderError, ResourceLimitError, TransientProviderError
from .http import SecHttpClient, SecHttpResponse, validate_sec_url

_READ_CHUNK_BYTES = 512 * 1024
_COVER_PREFIX_MIN_BYTES = 64 * 1024
_COVER_PREFIX_CAP_BYTES = 16 * 1024 * 1024


def _exact_sec_url(expected: str, actual: str) -> str:
    if validate_sec_url(actual) != validate_sec_url(expected):
        raise PermanentProviderError("SEC filing redirect changed URL")
    return actual


def _read_bounded_with_cover_prefix(
    response: SecHttpResponse,
    url: str,
    max_bytes: int,
    *,
    stop_at_prefix_cap: bool = False,
) -> tuple[bytes, bool]:
    prefix_chunks: list[bytes] = []
    prefix_len = 0
    all_chunks: list[bytes] = []
    cap_limit = min(max_bytes, _COVER_PREFIX_CAP_BYTES)
    read_step = min(_READ_CHUNK_BYTES, max(8 * 1024, max_bytes // 4))
    try:
        _exact_sec_url(url, response.url)
        while True:
            try:
                chunk = response.body.read(read_step)
            except PermanentProviderError as exc:
                if "too large" in str(exc).lower() and prefix_len >= min(
                    _COVER_PREFIX_MIN_BYTES, max_bytes
                ):
                    return b"".join(prefix_chunks), True
                raise
            if not chunk:
                body = b"".join(all_chunks)
                if type(body) is not bytes or not 0 < len(body) <= max_bytes:
                    raise ResourceLimitError("SEC ADR document exceeds byte limit")
                return body, stop_at_prefix_cap or response.status == 206
            all_chunks.append(chunk)
            if prefix_len < cap_limit:
                prefix_chunks.append(chunk)
                prefix_len += len(chunk)
                if stop_at_prefix_cap and prefix_len >= cap_limit:
                    return b"".join(prefix_chunks), True
    finally:
        response.body.close()


def _fetch_filing_bytes(
    client: SecHttpClient,
    url: str,
    primary_document: str,
    max_bytes: int,
    *,
    rate_limiter: SecRateLimiter | None,
    http_shares_limiter: bool,
) -> tuple[bytes, bool]:
    accept = "text/plain" if primary_document.lower().endswith(".txt") else "text/html"
    attempts = max(1, int(getattr(client, "max_attempts", 1)))
    sleep_fn: Callable[[float], None] = getattr(client, "_sleep", lambda _: None)
    last_exc: BaseException | None = None
    pref_mode = False
    for attempt in range(1, attempts + 1):
        if attempt > 1 and rate_limiter is not None and not http_shares_limiter:
            rate_limiter.acquire()
        req_limit = min(max_bytes, _COVER_PREFIX_CAP_BYTES) if pref_mode else max_bytes
        if pref_mode:
            response = client.open(
                url,
                accept=accept,
                max_bytes=req_limit,
                range_bytes=(0, req_limit - 1),
                redirect_validator=lambda actual: _exact_sec_url(url, actual),
            )
        else:
            try:
                response = client.open(
                    url,
                    accept=accept,
                    max_bytes=max_bytes,
                    redirect_validator=lambda actual: _exact_sec_url(url, actual),
                )
            except PermanentProviderError as exc:
                if "too large" in str(exc).lower() and max_bytes >= _COVER_PREFIX_MIN_BYTES:
                    pref_mode = True
                    req_limit = min(max_bytes, _COVER_PREFIX_CAP_BYTES)
                    if rate_limiter is not None and not http_shares_limiter:
                        rate_limiter.acquire()
                    response = client.open(
                        url,
                        accept=accept,
                        max_bytes=req_limit,
                        range_bytes=(0, req_limit - 1),
                        redirect_validator=lambda actual: _exact_sec_url(url, actual),
                    )
                else:
                    raise
        try:
            return _read_bounded_with_cover_prefix(
                response, url, req_limit, stop_at_prefix_cap=pref_mode
            )
        except (
            TransientProviderError,
            TimeoutError,
            ConnectionError,
            OSError,
            http.client.HTTPException,
        ) as exc:
            last_exc = exc
        if attempt < attempts:
            sleep_fn(min(60.0, 2.0 ** (attempt - 1)))
    raise TransientProviderError("SEC ADR document read failed") from last_exc


def fetch_filing_document(
    client: SecHttpClient,
    url: str,
    primary_document: str,
    max_bytes: int,
) -> bytes:
    body, is_prefix = _fetch_filing_bytes(
        client,
        url,
        primary_document,
        max_bytes,
        rate_limiter=None,
        http_shares_limiter=True,
    )
    if is_prefix:
        raise ResourceLimitError("SEC ADR document exceeds byte limit")
    return body


__all__ = ["_fetch_filing_bytes", "fetch_filing_document"]

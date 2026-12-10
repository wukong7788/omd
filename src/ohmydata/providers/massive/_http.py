"""HTTP retry, pagination, and rate-limited transport session for Massive REST."""

from __future__ import annotations

import contextlib
import http.client
import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

from ohmydata.core.errors import (
    PaginationError,
    RetryExhaustedError,
    SchemaMismatchError,
    TransientProviderError,
)
from ohmydata.core.policy import AttemptRecord, RetryPolicy

from ._transport import SlidingWindowRateLimiter
from .errors import (
    MassiveRateLimitError,
    classify_massive_http_error,
    parse_retry_after_seconds,
    redact_secret,
)

_USER_AGENT = "ohmydata-massive/0.1"
_MAX_PAGES = 200


class MassiveHttpSession:
    """Low-level HTTP JSON transport with rate limiting, retries, and pagination."""

    def __init__(
        self,
        *,
        api_key: str,
        base_host: str | None,
        base_port: int | None = None,
        opener: Callable[..., Any],
        rate_limiter: SlidingWindowRateLimiter | None,
        default_retry_policy: RetryPolicy,
        sleep_fn: Callable[[float], None],
        random_value_fn: Callable[[], float],
    ) -> None:
        self._api_key = api_key
        self._base_host = base_host
        self._base_port = base_port
        self._opener = opener
        self._rate_limiter = rate_limiter
        self._default_retry_policy = default_retry_policy
        self._sleep_fn = sleep_fn
        self._random_value_fn = random_value_fn

    def get_json_once(self, url: str, *, timeout: float) -> dict[str, Any]:
        if self._rate_limiter is not None:
            self._rate_limiter.acquire()
        req = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {self._api_key}",
                "User-Agent": _USER_AGENT,
                "Accept": "application/json",
            },
        )
        try:
            with self._opener(req, timeout=timeout) as resp:
                raw_bytes = resp.read()
        except urllib.error.HTTPError as exc:
            reason = str(getattr(exc, "reason", "") or exc)
            code = int(exc.code)
            retry_after = parse_retry_after_seconds(
                exc.headers.get("Retry-After") if exc.headers else None
            )
            with contextlib.suppress(Exception):
                exc.close()
            raise classify_massive_http_error(
                code, reason, self._api_key, retry_after_seconds=retry_after
            ) from None
        except urllib.error.URLError as exc:
            safe_reason = redact_secret(str(exc.reason), self._api_key)
            raise TransientProviderError(f"Massive network error: {safe_reason}") from None
        except (TimeoutError, OSError, http.client.HTTPException) as exc:
            safe_msg = redact_secret(str(exc), self._api_key)
            raise TransientProviderError(f"Massive transport error: {safe_msg}") from None

        try:
            payload = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SchemaMismatchError(f"Massive returned invalid JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise SchemaMismatchError(
                f"Massive JSON payload must be a dict, got {type(payload).__name__}"
            )
        status = str(payload.get("status", "")).upper()
        if status not in ("OK", "DELAYED"):
            raise SchemaMismatchError(f"Massive API returned unexpected status={status!r}")
        return payload

    def get_json_with_retry(
        self, url: str, *, timeout: float, retry_policy: RetryPolicy | None
    ) -> tuple[dict[str, Any], tuple[AttemptRecord, ...]]:
        policy = retry_policy or self._default_retry_policy
        records: list[AttemptRecord] = []
        for idx in range(policy.max_attempts):
            try:
                payload = self.get_json_once(url, timeout=timeout)
                records.append(AttemptRecord(idx + 1, None, None))
                return payload, tuple(records)
            except TransientProviderError as exc:
                delay: float | None = None
                if idx + 1 < policy.max_attempts:
                    r = self._random_value_fn()
                    if not 0 <= r <= 1:
                        raise ValueError("random value out of range")
                    bounded = min(
                        policy.max_delay_seconds,
                        policy.base_delay_seconds * policy.backoff_multiplier**idx,
                    )
                    delay = bounded * (1 + policy.jitter_ratio * (2 * r - 1))
                    if isinstance(exc, MassiveRateLimitError) and exc.retry_after_seconds:
                        delay = max(delay, exc.retry_after_seconds)
                    self._sleep_fn(delay)
                records.append(AttemptRecord(idx + 1, type(exc).__name__, delay))
                if idx + 1 == policy.max_attempts:
                    err = RetryExhaustedError(
                        tuple(records),
                        category=exc.category,
                        provider_code=exc.provider_code,
                    )
                    err.__cause__ = exc
                    raise err from exc
        raise AssertionError("unreachable")

    def _validate_next_url(self, next_url: str, seen_urls: set[str]) -> str:
        parsed = urllib.parse.urlsplit(next_url)
        safe_url = redact_secret(next_url, self._api_key)
        if (
            parsed.scheme.lower() != "https"
            or parsed.hostname != self._base_host
            or parsed.port != self._base_port
            or parsed.username is not None
            or parsed.password is not None
        ):
            raise PaginationError(f"Massive unsafe next_url host/scheme rejected: {safe_url!r}")
        if next_url in seen_urls:
            raise PaginationError(f"Massive pagination cycle detected on {safe_url!r}")
        return next_url

    def fetch_paginated(
        self, initial_url: str, *, timeout: float, retry_policy: RetryPolicy | None
    ) -> tuple[list[Any], list[AttemptRecord], list[str]]:
        rows: list[Any] = []
        attempts: list[AttemptRecord] = []
        warnings: list[str] = []
        seen_urls: set[str] = set()
        url: str | None = initial_url
        pages = 0

        while url is not None:
            if pages >= _MAX_PAGES:
                raise PaginationError(f"Massive pagination exceeded {_MAX_PAGES} pages")
            seen_urls.add(url)
            payload, page_attempts = self.get_json_with_retry(
                url, timeout=timeout, retry_policy=retry_policy
            )
            attempts.extend(page_attempts)
            pages += 1
            if str(payload.get("status", "")).upper() == "DELAYED":
                warnings.append("status=DELAYED")
            results = payload.get("results")
            if results is None:
                results = []
            if not isinstance(results, list):
                raise SchemaMismatchError("Massive response 'results' must be a list")
            rows.extend(results)
            next_raw = payload.get("next_url")
            url = (
                self._validate_next_url(str(next_raw), seen_urls)
                if next_raw is not None and str(next_raw).strip()
                else None
            )

        return rows, attempts, sorted(set(warnings))


__all__ = ["MassiveHttpSession"]

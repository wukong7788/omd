"""Massive exception classification, retry-after parsing, and secret redaction."""

from __future__ import annotations

import math
import urllib.parse

from ohmydata.core.errors import (
    AuthenticationError,
    EmptyResponseError,
    PaginationError,
    PermanentProviderError,
    PermissionDeniedError,
    ProviderError,
    RateLimitError,
    SchemaMismatchError,
    TransientProviderError,
)


class MassiveError(ProviderError):
    """Base error for Massive provider operations."""


class MassiveRateLimitError(MassiveError, RateLimitError):
    """Rate limit error (HTTP 429) carrying optional ``retry_after_seconds``."""

    def __init__(
        self,
        message: str,
        *,
        provider_code: int | str | None = 429,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(message, provider_code=provider_code)
        self.retry_after_seconds = retry_after_seconds


def redact_secret(text: str, api_key: str) -> str:
    """Redact plain, Bearer, and URL-encoded forms of ``api_key`` from ``text``."""
    if not text or not api_key:
        return text
    variants = {
        api_key,
        f"Bearer {api_key}",
        urllib.parse.quote(api_key, safe=""),
        urllib.parse.quote_plus(api_key),
    }
    redacted = text
    for variant in sorted((v for v in variants if v), key=len, reverse=True):
        redacted = redacted.replace(variant, "***")
    return redacted


def parse_retry_after_seconds(header_value: str | None) -> float | None:
    """Parse numeric ``Retry-After`` header seconds when positive and finite."""
    if not header_value:
        return None
    cleaned = header_value.strip()
    try:
        parsed = float(cleaned)
    except ValueError:
        return None
    if not math.isfinite(parsed) or parsed <= 0:
        return None
    return parsed


def classify_massive_http_error(
    status_code: int,
    reason: str,
    api_key: str,
    *,
    retry_after_seconds: float | None = None,
) -> ProviderError:
    """Map an HTTP status code from Massive REST API to an OMD ProviderError."""
    safe_reason = redact_secret(str(reason).strip(), api_key)
    message = (
        f"Massive HTTP {status_code}: {safe_reason}"
        if safe_reason
        else f"Massive HTTP {status_code}"
    )

    if status_code == 401:
        return AuthenticationError(message, provider_code=status_code)
    if status_code == 403:
        return PermissionDeniedError(message, provider_code=status_code)
    if status_code in (400, 404, 422):
        return PermanentProviderError(message, provider_code=status_code)
    if status_code == 429:
        return MassiveRateLimitError(
            message,
            provider_code=status_code,
            retry_after_seconds=retry_after_seconds,
        )
    if 500 <= status_code <= 599:
        return TransientProviderError(message, provider_code=status_code)
    return PermanentProviderError(message, provider_code=status_code)


__all__ = [
    "EmptyResponseError",
    "MassiveError",
    "MassiveRateLimitError",
    "PaginationError",
    "SchemaMismatchError",
    "classify_massive_http_error",
    "parse_retry_after_seconds",
    "redact_secret",
]

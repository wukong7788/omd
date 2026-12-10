"""Transport security helpers and sliding-window rate limiter for Massive REST."""

from __future__ import annotations

import math
import threading
import time
import urllib.parse
import urllib.request
from collections import deque
from collections.abc import Callable
from typing import Any

from ohmydata.core.errors import PermanentProviderError
from ohmydata.core.rate_limit import RateLimitDecision

from .endpoints import MassiveRateLimitPolicy


def validate_base_url(base_url: str) -> str:
    """Validate that ``base_url`` is a clean ``https://`` origin without credentials."""
    cleaned = base_url.strip().rstrip("/")
    parsed = urllib.parse.urlsplit(cleaned)
    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Massive base_url must be a clean https:// URL without credentials")
    return cleaned


class _HttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject non-HTTPS redirects and cross-host redirects that could leak Bearer token."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        src = urllib.parse.urlsplit(req.full_url)
        dst = urllib.parse.urlsplit(newurl)
        if dst.scheme.lower() != "https":
            raise PermanentProviderError("Massive non-HTTPS redirect rejected")
        if dst.hostname != src.hostname:
            raise PermanentProviderError("Massive cross-host redirect rejected")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class SlidingWindowRateLimiter:
    """Thread-safe sliding-window limiter with injectable clock and sleep."""

    def __init__(
        self,
        policy: MassiveRateLimitPolicy,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.policy = policy
        self.clock = clock
        self.sleep = sleep
        self._timestamps: deque[float] = deque()
        self._lock = threading.Lock()

    def acquire(self) -> RateLimitDecision:
        """Reserve one request slot, sleeping if the sliding window is saturated."""
        with self._lock:
            now = self.clock()
            if not math.isfinite(now):
                raise ValueError("clock must return finite value")
            while self._timestamps and (now - self._timestamps[0]) >= self.policy.window_seconds:
                self._timestamps.popleft()

            waited = 0.0
            if len(self._timestamps) >= self.policy.max_requests:
                wait_for = self.policy.window_seconds - (now - self._timestamps[0])
                if wait_for > 0:
                    self.sleep(wait_for)
                    waited = wait_for
                    now = self.clock()
                    if not math.isfinite(now):
                        raise ValueError("clock must return finite value")
                while (
                    self._timestamps and (now - self._timestamps[0]) >= self.policy.window_seconds
                ):
                    self._timestamps.popleft()
                if len(self._timestamps) >= self.policy.max_requests:
                    self._timestamps.popleft()

            self._timestamps.append(now)
            return RateLimitDecision(waited_seconds=waited, acquired_at=now)


__all__ = [
    "SlidingWindowRateLimiter",
    "_HttpsOnlyRedirectHandler",
    "validate_base_url",
]

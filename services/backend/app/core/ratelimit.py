"""In-memory rate limiter — local shim of the platform's ``app.core.ratelimit``.

Sliding-window limiter over an in-process dict. The copied code only
constructs it when a Redis client exists (which this assembly never
provides), so this is used only by direct callers. Counts are per
process and reset on restart — production needs the Redis-backed
limiter.
"""

from __future__ import annotations

import time
from dataclasses import dataclass


@dataclass
class RateLimitResult:
    allowed: bool
    retry_after_seconds: float = 0.0


class RateLimiter:
    """Sliding-window limiter: ``limit`` events per ``window_seconds``."""

    def __init__(self, client, *, limit: int, window_seconds: int, prefix: str):
        self.client = client  # accepted for signature compatibility; unused
        self.limit = limit
        self.window_seconds = window_seconds
        self.prefix = prefix
        self._hits: dict[str, list[float]] = {}

    async def allow(self, key: str) -> RateLimitResult:
        now = time.monotonic()
        bucket = self._hits.setdefault(f"{self.prefix}:{key}", [])
        cutoff = now - self.window_seconds
        bucket[:] = [t for t in bucket if t > cutoff]
        if len(bucket) >= self.limit:
            return RateLimitResult(allowed=False, retry_after_seconds=bucket[0] + self.window_seconds - now)
        bucket.append(now)
        return RateLimitResult(allowed=True)

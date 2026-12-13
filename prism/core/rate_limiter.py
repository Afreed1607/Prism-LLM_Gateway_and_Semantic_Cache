"""Race-safe sliding-window rate limiter (requests per minute, per key).

The classic bug is read-then-write: two concurrent requests both read
"9 of 10 used", both pass, and 11 get in. Here the check and the record are a
single step (``try_acquire``) executed under a lock with no ``await`` inside,
so concurrent requests are admitted strictly one at a time and the window can
never hold more than ``limit`` admitted requests.

The window is a true sliding window (a deque of admission timestamps), not a
fixed per-minute bucket, so a burst straddling a minute boundary cannot get
2x the limit through.

State is in memory, which the spec allows for a single instance. For several
gateway instances the same algorithm maps onto a Redis sorted set plus a Lua
script (see docs/ARCHITECTURE.md, "Scaling out").
"""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from dataclasses import dataclass


@dataclass(frozen=True)
class RateDecision:
    allowed: bool
    limit: int
    remaining: int
    retry_after_seconds: int  # 0 when allowed


class SlidingWindowRateLimiter:
    def __init__(self, window_seconds: float = 60.0, clock=time.monotonic):
        self._window = window_seconds
        self._clock = clock
        self._admitted: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def try_acquire(self, key: str, limit: int) -> RateDecision:
        """Atomically check the window and, if there is room, record this request."""
        with self._lock:
            now = self._clock()
            window = self._admitted.setdefault(key, deque())
            cutoff = now - self._window
            while window and window[0] <= cutoff:
                window.popleft()

            if len(window) < limit:
                window.append(now)
                return RateDecision(True, limit, limit - len(window), 0)

            retry_after = math.ceil(window[0] + self._window - now)
            return RateDecision(False, limit, 0, max(1, retry_after))

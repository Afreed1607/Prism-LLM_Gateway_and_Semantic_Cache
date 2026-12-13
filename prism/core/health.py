"""Provider health tracking and a small circuit breaker.

Two jobs, one data source:

1. **Ordering.** A provider that failed ``failure_threshold`` times in a row is
   "open": it moves to the *end* of the candidate list for ``cooldown_seconds``
   instead of being tried first. It is never removed outright, so if every
   other provider is down it still gets a chance. After the cooldown it gets its
   normal position back (half-open); one success closes the circuit again, one
   failure re-opens it. This stops a dead or very slow primary from adding its
   timeout to every request, while traffic returns to it within one cooldown
   once it recovers.
2. **Reporting.** ``snapshot()`` feeds ``GET /admin/providers/health`` with
   error rate, p95 latency and status over a sliding window.

All state is in memory (per gateway instance) and touched only from the event
loop, so no locks are needed.
"""

from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from prism.catalog import CircuitBreakerPolicy, DegradationPolicy


@dataclass
class _ProviderState:
    samples: deque = field(default_factory=deque)  # (ts, ok, latency_ms)
    consecutive_failures: int = 0
    opened_at: float | None = None
    last_error: str | None = None


class HealthTracker:
    def __init__(self, breaker: CircuitBreakerPolicy, degradation: DegradationPolicy, clock=time.monotonic):
        self._breaker = breaker
        self._degradation = degradation
        self._clock = clock
        self._state: dict[str, _ProviderState] = {}

    def _get(self, provider: str) -> _ProviderState:
        return self._state.setdefault(provider, _ProviderState())

    def _trim(self, state: _ProviderState, now: float) -> None:
        cutoff = now - self._degradation.window_seconds
        while state.samples and state.samples[0][0] < cutoff:
            state.samples.popleft()

    # ------------------------------------------------------------------ recording

    def record_success(self, provider: str, latency_ms: int) -> None:
        state, now = self._get(provider), self._clock()
        state.samples.append((now, True, latency_ms))
        state.consecutive_failures = 0
        state.opened_at = None
        self._trim(state, now)

    def record_failure(self, provider: str, latency_ms: int, error: str) -> None:
        state, now = self._get(provider), self._clock()
        state.samples.append((now, False, latency_ms))
        state.consecutive_failures += 1
        state.last_error = error
        if state.consecutive_failures >= self._breaker.failure_threshold:
            state.opened_at = now
        self._trim(state, now)

    # ------------------------------------------------------------------ decisions

    def circuit_state(self, provider: str) -> str:
        state = self._get(provider)
        if state.opened_at is None:
            return "closed"
        if self._clock() - state.opened_at < self._breaker.cooldown_seconds:
            return "open"
        return "half_open"

    def order(self, candidates: list[tuple[str, str]]) -> list[tuple[str, str]]:
        """Stable-sort (provider, model) pairs so providers with an open circuit go last."""
        return sorted(candidates, key=lambda pm: self.circuit_state(pm[0]) == "open")

    # ------------------------------------------------------------------ reporting

    def snapshot(self, providers: list[str]) -> list[dict[str, Any]]:
        now = self._clock()
        report = []
        for name in providers:
            state = self._get(name)
            self._trim(state, now)
            total = len(state.samples)
            errors = sum(1 for _, ok, _ in state.samples if not ok)
            latencies = sorted(lat for _, _, lat in state.samples)
            p95 = latencies[max(0, int(len(latencies) * 0.95) - 1)] if latencies else None
            error_rate = (errors / total) if total else 0.0
            circuit = self.circuit_state(name)

            if circuit == "open":
                status = "down"
            elif total and (error_rate >= self._degradation.error_rate_threshold
                            or (p95 or 0) > self._degradation.p95_latency_ms):
                status = "degraded"
            else:
                status = "healthy"

            report.append({
                "provider": name,
                "status": status,
                "healthy": status == "healthy",
                "circuit": circuit,
                "window_seconds": self._degradation.window_seconds,
                "requests": total,
                "errors": errors,
                "error_rate": round(error_rate, 3),
                "p95_latency_ms": p95,
                "consecutive_failures": state.consecutive_failures,
                "last_error": state.last_error,
            })
        return report

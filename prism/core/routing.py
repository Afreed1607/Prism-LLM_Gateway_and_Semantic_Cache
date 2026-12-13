"""Model resolution and the retry / failover executor.

``ModelResolver`` turns what the caller asked for (``fast``, ``smart``, or a
concrete model like ``alpha-small``) into an ordered chain of provider models.

``FailoverExecutor`` walks that chain:

    for each (provider, model) in chain (open circuits last):
        attempt up to retry.max_attempts times
            success                 -> return
            RETRY failure           -> back off (200ms, 400ms, ...) and retry same provider
            FAILOVER failure        -> stop retrying, go to the next provider
            FATAL failure           -> stop everything, the request itself is bad
    nothing worked                  -> AllProvidersFailed (HTTP 502)

The same loop serves non-streaming calls and opening streams; once a stream
has started sending tokens to the client, failover is no longer possible
(splicing two providers' outputs would corrupt the response).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Generic, TypeVar

from prism.catalog import AUTO_ALIAS, Catalog
from prism.core.health import HealthTracker
from prism.errors import InvalidRequest, ModelNotFound, UpstreamError
from prism.providers.base import FailureKind, ProviderAdapter, ProviderError

T = TypeVar("T")


@dataclass(frozen=True)
class RoutePlan:
    requested: str                 # what the caller sent: "fast", "auto", "alpha-small"
    alias: str | None              # alias actually used ("fast"/"smart"), None for direct models
    chain: tuple[str, ...]         # provider models, primary first
    route_reason: str | None = None
    # Savings ledger: the model this request would have used without Prism's
    # routing decision (the strong tier for auto, the original alias for a
    # budget downgrade). None when the caller picked the model directly.
    baseline_model: str | None = None
    downgraded: bool = False       # budget guard moved this request to a cheaper alias


class ModelResolver:
    def __init__(self, catalog: Catalog):
        self._catalog = catalog

    def resolve(self, name: str, route_reason: str | None = None) -> RoutePlan:
        if name == AUTO_ALIAS:
            raise ValueError("'auto' must be classified into a tier before resolution")
        alias = self._catalog.aliases.get(name)
        if alias:
            return RoutePlan(requested=name, alias=name, chain=alias.chain, route_reason=route_reason)
        if name in self._catalog.model_to_provider:
            return RoutePlan(requested=name, alias=None, chain=(name,), route_reason=route_reason)
        raise ModelNotFound(f"The model '{name}' does not exist. Use an alias such as 'fast', 'smart' or 'auto'.")


@dataclass
class ExecutionResult(Generic[T]):
    value: T
    provider: str
    model: str
    fallback: bool
    retries: int
    upstream_latency_ms: int


class AllProvidersFailed(UpstreamError):
    def __init__(self, attempts: list[str], retries: int):
        super().__init__("All upstream providers failed: " + "; ".join(attempts))
        self.attempts = attempts
        self.retries = retries


class FailoverExecutor:
    def __init__(
        self,
        catalog: Catalog,
        providers: dict[str, ProviderAdapter],
        health: HealthTracker,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self._catalog = catalog
        self._providers = providers
        self._health = health
        self._sleep = sleep  # injectable so tests do not actually wait

    async def execute(
        self, plan: RoutePlan, operation: Callable[[ProviderAdapter, str], Awaitable[T]]
    ) -> ExecutionResult[T]:
        policy = self._catalog.retry
        candidates = self._health.order(
            [(self._catalog.model_to_provider[m], m) for m in plan.chain if m in self._catalog.model_to_provider]
        )
        attempts_log: list[str] = []
        retries = 0

        for provider_name, model in candidates:
            adapter = self._providers[provider_name]
            backoff_s = policy.initial_backoff_ms / 1000

            for attempt in range(1, policy.max_attempts + 1):
                started = time.monotonic()
                try:
                    value = await operation(adapter, model)
                except ProviderError as err:
                    elapsed = _ms_since(started)
                    self._health.record_failure(provider_name, elapsed, err.message)
                    attempts_log.append(f"{provider_name}/{model} attempt {attempt}: {err.message}")

                    if err.kind is FailureKind.FATAL:
                        raise InvalidRequest(f"Upstream rejected the request ({err.message}).") from None
                    if err.kind is FailureKind.RETRY and attempt < policy.max_attempts:
                        retries += 1
                        await self._sleep(backoff_s)
                        backoff_s *= policy.backoff_multiplier
                        continue
                    break  # FAILOVER, or retries exhausted: next provider
                else:
                    elapsed = _ms_since(started)
                    self._health.record_success(provider_name, elapsed)
                    return ExecutionResult(
                        value=value,
                        provider=provider_name,
                        model=model,
                        fallback=model != plan.chain[0],
                        retries=retries,
                        upstream_latency_ms=elapsed,
                    )

        raise AllProvidersFailed(attempts_log or ["no enabled provider serves this model"], retries)


def _ms_since(started: float) -> int:
    return int((time.monotonic() - started) * 1000)

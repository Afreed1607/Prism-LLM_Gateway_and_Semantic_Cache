"""The chat-completion pipeline: every data-plane request flows through here.

    1. authenticate        virtual key -> tenant                          401
    2. validate body       OpenAI shape, non-empty messages               400
    3. model check         known alias/model?                             404
                           on the key's allowlist?                        403
    4. rate limit          atomic sliding window, per key                 429
    5. budget              month-to-date spend < monthly budget           402
    6. semantic cache      per key + model + context; hit -> serve, $0
    7. route               alias -> provider chain ("auto" is classified first);
                           budget guard: past 80% of budget, smart -> fast
    8. upstream call       timeouts, retries with backoff, failover       502 if all fail
    9. meter               cost from provider-reported usage x price table
   10. log + respond       one request-log row for every request, x-prism-* headers

Rejections are cheap checks first and the costly ones (cache embedding,
upstream call) last. Every exit path, including errors, writes exactly one
request-log entry.

Streaming follows the same steps, but steps 9-10 run when the stream ends,
because the final usage only arrives in the last chunk. The response header
says ``x-prism-cost-usd: pending`` and the final cost is sent as an SSE
comment just before ``[DONE]`` (comments are ignored by OpenAI clients).
Budget admission for a stream happens at the start, so an in-flight stream
may overshoot the budget by its own cost (documented in the README).

Savings ledger: every served request also records ``saved_nanos``, the money
Prism avoided spending - the original cost of a cached answer, or the price
gap to the strong tier when ``auto`` or the budget guard picked a cheaper
model. It is returned as ``x-prism-saved-usd`` and summed by the usage API.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import suppress
from dataclasses import dataclass, field, replace
from typing import Any

from pydantic import ValidationError

from prism.catalog import AUTO_ALIAS, Catalog
from prism.core.auth import KeyStore
from prism.core.difficulty import DifficultyClassifier
from prism.core.metering import cost_nanos, estimate_tokens, format_usd
from prism.core.rate_limiter import SlidingWindowRateLimiter
from prism.core.routing import AllProvidersFailed, FailoverExecutor, ModelResolver, RoutePlan
from prism.core.semantic_cache import CacheDecision, SemanticCache
from prism.errors import (
    BudgetExceeded,
    GatewayError,
    InvalidRequest,
    ModelNotAllowed,
    ModelNotFound,
    RateLimitExceeded,
)
from prism.models import ChatCompletionRequest, RequestLogEntry, Tenant
from prism.providers.base import FailureKind, ProviderError, UpstreamStream, Usage
from prism.providers.openai_compatible import parse_sse_json
from prism.storage.repositories import UsageRepository, month_of

log = logging.getLogger(__name__)


@dataclass
class ChatResult:
    """What the HTTP layer needs to build a response: JSON body or SSE stream."""

    status_code: int
    headers: dict[str, str]
    body: dict[str, Any] | None = None
    stream: AsyncIterator[bytes] | None = None


def contract_headers(provider: str, cache: str, fallback: bool, cost: int | None) -> dict[str, str]:
    """The x-prism-* header contract. ``cost=None`` means a stream whose cost is
    not known yet: the header says ``pending`` and the final value is sent as
    an SSE comment before ``[DONE]``."""
    return {
        "x-prism-provider": provider,
        "x-prism-cache": "hit" if cache == "hit" else "miss",
        "x-prism-fallback": "true" if fallback else "false",
        "x-prism-cost-usd": "pending" if cost is None else format_usd(cost),
    }


def ledger_headers(saved: int | None, downgraded: bool) -> dict[str, str]:
    """Savings-ledger and budget-guard headers (Prism extensions to the contract)."""
    return {
        "x-prism-saved-usd": "pending" if saved is None else format_usd(saved),
        "x-prism-downgraded": "true" if downgraded else "false",
    }


class ChatService:
    def __init__(
        self,
        *,
        catalog: Catalog,
        keys: KeyStore,
        limiter: SlidingWindowRateLimiter,
        usage: UsageRepository,
        resolver: ModelResolver,
        executor: FailoverExecutor,
        classifier: DifficultyClassifier,
        cache: SemanticCache,
        clock=time.time,
    ):
        self._catalog = catalog
        self._keys = keys
        self._limiter = limiter
        self._usage = usage
        self._resolver = resolver
        self._executor = executor
        self._classifier = classifier
        self._cache = cache
        self._clock = clock
        self._background: set[asyncio.Task] = set()

    # ================================================================== entry point

    async def handle(self, raw_body: bytes, authorization: str | None, cache_control: str | None) -> ChatResult:
        started = time.monotonic()
        entry = RequestLogEntry(requested_model=_peek_model(raw_body))
        rate_headers: dict[str, str] = {}
        try:
            tenant = self._keys.authenticate(authorization)
            entry.key_hash, entry.key_hint, entry.team = tenant.key_hash, tenant.key_hint, tenant.team

            request = _parse_request(raw_body)
            entry.requested_model, entry.stream = request.model, request.stream

            self._check_model_access(tenant, request.model)
            rate_headers = self._admit_rate_limit(tenant)
            spent = await self._admit_budget(tenant)

            cache = SemanticCache.eligibility(tenant, request, cache_control) or await self._cache.lookup(
                tenant, request
            )
            entry.cache = cache.status
            if cache.status == "hit":
                return await self._serve_cache_hit(entry, request, cache, rate_headers, started)

            plan = await self._plan_route(request, tenant, spent)
            entry.route_reason, entry.downgraded = plan.route_reason, plan.downgraded
            if request.stream:
                return await self._start_stream(entry, request, plan, cache, rate_headers)
            return await self._complete(entry, request, plan, cache, rate_headers, started)

        except GatewayError as err:
            entry.status, entry.error = err.log_status, err.message
            if isinstance(err, AllProvidersFailed):
                entry.retries = err.retries
            await self._record(entry, started)
            headers = {**contract_headers("none", "miss", False, 0), **err.headers, "x-request-id": entry.request_id}
            if not isinstance(err, RateLimitExceeded):
                headers.update(rate_headers)
            return ChatResult(err.status_code, headers, body=err.to_body())

    # ================================================================== admission

    def _check_model_access(self, tenant: Tenant, model: str) -> None:
        if not self._catalog.is_known_model(model) or (model == AUTO_ALIAS and not self._catalog.auto_tiers):
            raise ModelNotFound(f"The model '{model}' does not exist. Use an alias such as 'fast', 'smart' or 'auto'.")
        if model not in tenant.model_allowlist:
            raise ModelNotAllowed(
                f"This key may not use '{model}'. Allowed: {', '.join(tenant.model_allowlist)}."
            )

    def _admit_rate_limit(self, tenant: Tenant) -> dict[str, str]:
        decision = self._limiter.try_acquire(tenant.key_hash, tenant.requests_per_minute)
        headers = {
            "x-ratelimit-limit-requests": str(decision.limit),
            "x-ratelimit-remaining-requests": str(decision.remaining),
        }
        if not decision.allowed:
            raise RateLimitExceeded(
                f"Rate limit of {decision.limit} requests per minute exceeded for this key. "
                f"Retry in {decision.retry_after_seconds}s.",
                headers={**headers, "Retry-After": str(decision.retry_after_seconds)},
            )
        return headers

    async def _admit_budget(self, tenant: Tenant) -> int:
        """Reject when the month's budget is used up; otherwise return spend so far."""
        spent = await self._usage.month_spend_nanos(tenant.key_hash, month_of(self._clock()))
        if spent >= tenant.monthly_budget_nanos:
            raise BudgetExceeded(
                f"Monthly budget of ${format_usd(tenant.monthly_budget_nanos)} exhausted for this key "
                f"(spent ${format_usd(spent)} this month)."
            )
        return spent

    async def _plan_route(self, request: ChatCompletionRequest, tenant: Tenant, spent: int) -> RoutePlan:
        via_auto = request.model == AUTO_ALIAS
        alias, reasons, baseline_alias = request.model, [], None
        if via_auto:
            decision = await self._classifier.classify(request.last_user_text())
            alias = self._catalog.auto_tiers[decision.tier]
            reasons.append(f"auto -> {alias} [{decision.method}] {decision.reason}")
            # Without the router every auto request would need the strong tier.
            baseline_alias = self._catalog.auto_tiers.get("complex")

        cheaper = self._budget_downgrade(tenant, spent, alias, via_auto)
        if cheaper:
            used = 100 * spent / tenant.monthly_budget_nanos
            reasons.append(f"budget guard: {used:.0f}% of monthly budget spent, {alias} -> {cheaper}")
            baseline_alias = baseline_alias or alias
            alias = cheaper

        plan = self._resolver.resolve(alias, route_reason="; ".join(reasons) or None)
        # Savings only count when routing actually chose a different (cheaper) tier.
        baseline = self._catalog.aliases.get(baseline_alias) if baseline_alias and baseline_alias != alias else None
        return replace(plan, baseline_model=baseline.primary if baseline else None, downgraded=bool(cheaper))

    def _budget_downgrade(self, tenant: Tenant, spent: int, alias: str, via_auto: bool) -> str | None:
        """The cheaper alias to serve instead, once the key is near its budget, or None."""
        guard = self._catalog.budget_guard
        cheaper = guard.downgrade.get(alias)
        if not cheaper or cheaper not in self._catalog.aliases:
            return None
        if spent < guard.downgrade_at_fraction * tenant.monthly_budget_nanos:
            return None
        # An explicit request is only downgraded to an alias the key may use;
        # auto already chooses between tiers on the caller's behalf.
        if not via_auto and cheaper not in tenant.model_allowlist:
            return None
        return cheaper

    def _route_savings(self, plan: RoutePlan, usage: Usage, cost: int) -> int:
        """Price gap between the baseline model and what was actually paid (never negative)."""
        price = self._catalog.prices.get(plan.baseline_model) if plan.baseline_model else None
        return max(0, cost_nanos(price, usage) - cost) if price else 0

    def _cached_answer_cost(self, response: dict[str, Any] | None) -> int:
        """What the cached answer cost when it was first generated (= saved by the hit)."""
        response = response or {}
        price = self._catalog.prices.get(response.get("model"))
        usage = Usage.from_payload(response.get("usage"))
        return cost_nanos(price, usage) if price and usage else 0

    # ================================================================== non-streaming

    async def _complete(self, entry, request, plan, cache, rate_headers, started) -> ChatResult:
        result = await self._executor.execute(
            plan, lambda adapter, model: adapter.complete(model, request.upstream_body(model))
        )
        body = result.value.body
        usage, estimated = _usage_or_estimate(result.value.usage, request, _response_text(body))
        if estimated:
            body["usage"] = _usage_payload(usage)
        cost = cost_nanos(self._catalog.prices[result.model], usage)

        entry.resolved_provider, entry.resolved_model = result.provider, result.model
        entry.fallback, entry.retries = result.fallback, result.retries
        entry.upstream_latency_ms = result.upstream_latency_ms
        entry.prompt_tokens, entry.completion_tokens = usage.prompt_tokens, usage.completion_tokens
        entry.cost_nanos, entry.usage_estimated = cost, estimated
        entry.saved_nanos = self._route_savings(plan, usage, cost)

        # A downgraded answer is stored under the alias the caller asked for, so
        # caching it would keep serving the cheaper model after the budget resets.
        if _finished_normally(body) and not plan.downgraded:
            await self._safe_cache_store(cache, body)
        await self._record(entry, started)

        headers = {
            **contract_headers(f"{result.provider}/{result.model}", "miss", result.fallback, cost),
            **ledger_headers(entry.saved_nanos, plan.downgraded),
            **rate_headers,
            **_similarity_header(cache),
            "x-request-id": entry.request_id,
        }
        return ChatResult(200, headers, body=body)

    # ================================================================== streaming

    async def _start_stream(self, entry, request, plan, cache, rate_headers) -> ChatResult:
        # Failover is possible only until the upstream accepts the stream; after
        # that the client is receiving one provider's tokens.
        started = time.monotonic()
        result = await self._executor.execute(
            plan, lambda adapter, model: adapter.open_stream(model, request.upstream_body(model))
        )
        entry.resolved_provider, entry.resolved_model = result.provider, result.model
        entry.fallback, entry.retries = result.fallback, result.retries
        entry.upstream_latency_ms = result.upstream_latency_ms  # time until the stream opened

        headers = {
            **contract_headers(f"{result.provider}/{result.model}", "miss", result.fallback, None),
            **ledger_headers(None, plan.downgraded),
            **rate_headers,
            **_similarity_header(cache),
            "x-request-id": entry.request_id,
            "cache-control": "no-cache",
            "x-accel-buffering": "no",  # tell reverse proxies (nginx) not to buffer SSE
        }
        relay = self._relay_stream(result.value, entry, request, plan, result.model, cache, started)
        return ChatResult(200, headers, stream=relay)

    async def _relay_stream(self, upstream: UpstreamStream, entry, request, plan, model, cache, started):
        """Forward each upstream event the moment it arrives; never assemble first."""
        collector = _StreamCollector()
        outcome = "client_disconnected"  # stays this if the client goes away mid-stream
        try:
            async for payload in upstream.events():
                if payload == "[DONE]":
                    break
                collector.observe(payload)
                yield f"data: {payload}\n\n".encode()
            else:
                if collector.finish_reason is None:
                    raise ProviderError(FailureKind.RETRY, f"{entry.resolved_provider} closed the stream early")
            outcome = "ok"
            # The header said "pending"; now that usage is known, send the final
            # cost as an SSE comment (ignored by OpenAI clients, readable by humans/tools).
            self._meter_stream(entry, request, plan, model, collector)
            yield (f": x-prism-cost-usd={format_usd(entry.cost_nanos)} "
                   f"x-prism-saved-usd={format_usd(entry.saved_nanos)}\n\n").encode()
            yield b"data: [DONE]\n\n"
        except ProviderError as err:
            # Mid-stream failure: no silent restart on another provider (that
            # would splice two different answers). Tell the client and stop.
            outcome = "stream_interrupted"
            entry.error = f"{err.message} (mid-stream)"
            error = {"error": {"message": "Upstream provider failed mid-stream", "type": "upstream_error",
                               "code": "upstream_error"}}
            yield f"data: {json.dumps(error)}\n\n".encode()
            yield b"data: [DONE]\n\n"
        finally:
            # Runs on success, error and client disconnect. The bookkeeping is
            # handed to a background task so it completes even if this
            # generator is being cancelled.
            self._spawn(self._finish_stream(upstream, entry, request, plan, model, cache, collector, outcome, started))

    def _meter_stream(self, entry, request, plan, model, collector) -> Usage:
        """Set tokens, cost and savings on the log entry from what the stream reported."""
        usage, estimated = _usage_or_estimate(collector.usage, request, collector.text())
        entry.prompt_tokens, entry.completion_tokens = usage.prompt_tokens, usage.completion_tokens
        entry.cost_nanos = cost_nanos(self._catalog.prices[model], usage)
        entry.saved_nanos = self._route_savings(plan, usage, entry.cost_nanos)
        entry.usage_estimated = estimated
        return usage

    async def _finish_stream(self, upstream, entry, request, plan, model, cache, collector, outcome, started) -> None:
        with suppress(Exception):
            await upstream.aclose()
        entry.status = outcome
        usage = self._meter_stream(entry, request, plan, model, collector)
        if outcome == "ok" and collector.finish_reason == "stop" and not plan.downgraded:
            await self._safe_cache_store(cache, collector.as_completion(model, usage))
        await self._record(entry, started)

    # ================================================================== cache hits

    async def _serve_cache_hit(self, entry, request, cache: CacheDecision, rate_headers, started) -> ChatResult:
        body = dict(cache.response or {})
        body["id"] = f"chatcmpl-cache-{uuid.uuid4().hex[:20]}"
        body["created"] = int(self._clock())
        # No tokens were consumed upstream, so report (and bill) zero usage.
        body["usage"] = _usage_payload(Usage(0, 0))

        entry.status = "cache_hit"
        entry.route_reason = cache.reason
        entry.saved_nanos = self._cached_answer_cost(cache.response)
        await self._record(entry, started)

        headers = {
            **contract_headers("cache", "hit", False, 0),
            **ledger_headers(entry.saved_nanos, False),
            **rate_headers,
            "x-request-id": entry.request_id,
            "x-prism-cache-similarity": f"{cache.similarity:.3f}",
        }
        if request.stream:
            return ChatResult(200, {**headers, "cache-control": "no-cache"}, stream=_replay_as_sse(body))
        return ChatResult(200, headers, body=body)

    # ================================================================== helpers

    async def _safe_cache_store(self, cache: CacheDecision, body: dict[str, Any]) -> None:
        try:
            await self._cache.store(cache, body)
        except Exception:  # a cache failure must never fail the request
            log.exception("Failed to store cache entry")

    async def _record(self, entry: RequestLogEntry, started: float) -> None:
        entry.latency_ms = int((time.monotonic() - started) * 1000)
        try:
            await self._usage.record(entry)
        except Exception:
            # Availability over strict accounting: the response still goes out,
            # but this is loud because usage totals are now short by one request.
            log.exception("FAILED TO RECORD REQUEST %s - usage totals are incomplete", entry.request_id)

    def _spawn(self, coro) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def drain(self) -> None:
        """Wait for pending stream bookkeeping (called on shutdown)."""
        if self._background:
            await asyncio.gather(*self._background, return_exceptions=True)


# ====================================================================== module helpers


def _similarity_header(cache: CacheDecision) -> dict[str, str]:
    """On a miss, expose the closest entry's similarity (debugging aid for thresholds)."""
    return {"x-prism-cache-similarity": f"{cache.similarity:.3f}"} if cache.similarity is not None else {}


def _peek_model(raw_body: bytes) -> str:
    """Best-effort model name for logging requests rejected before validation."""
    try:
        value = json.loads(raw_body).get("model")
        return str(value)[:100] if value else "unknown"
    except Exception:
        return "unknown"


def _parse_request(raw_body: bytes) -> ChatCompletionRequest:
    try:
        payload = json.loads(raw_body or b"null")
    except ValueError:
        raise InvalidRequest("Request body is not valid JSON.") from None
    if not isinstance(payload, dict):
        raise InvalidRequest("Request body must be a JSON object.")
    try:
        return ChatCompletionRequest.model_validate(payload)
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(p) for p in first["loc"]) or "body"
        raise InvalidRequest(f"Invalid request: '{where}' {first['msg'].lower()}.") from None


def _response_text(body: dict[str, Any]) -> str:
    try:
        return body["choices"][0]["message"].get("content") or ""
    except (KeyError, IndexError, TypeError, AttributeError):
        return ""


def _finished_normally(body: dict[str, Any]) -> bool:
    try:
        return body["choices"][0].get("finish_reason") == "stop"
    except (KeyError, IndexError, TypeError, AttributeError):
        return False


def _usage_or_estimate(usage: Usage | None, request: ChatCompletionRequest, completion_text: str) -> tuple[Usage, bool]:
    if usage is not None:
        return usage, False
    prompt_text = " ".join(m.text() for m in request.messages)
    return Usage(estimate_tokens(prompt_text), estimate_tokens(completion_text) if completion_text else 0), True


def _usage_payload(usage: Usage) -> dict[str, int]:
    return {
        "prompt_tokens": usage.prompt_tokens,
        "completion_tokens": usage.completion_tokens,
        "total_tokens": usage.prompt_tokens + usage.completion_tokens,
    }


@dataclass
class _StreamCollector:
    """Watches chunks as they pass through (without delaying them) to capture
    usage, finish reason and the text for the cache."""

    parts: list[str] = field(default_factory=list)
    usage: Usage | None = None
    finish_reason: str | None = None

    def observe(self, payload: str) -> None:
        chunk = parse_sse_json(payload)
        if not chunk:
            return
        if chunk.get("usage"):
            self.usage = Usage.from_payload(chunk["usage"]) or self.usage
        for choice in chunk.get("choices") or []:
            delta = choice.get("delta") or {}
            if isinstance(delta.get("content"), str):
                self.parts.append(delta["content"])
            if choice.get("finish_reason"):
                self.finish_reason = choice["finish_reason"]

    def text(self) -> str:
        return "".join(self.parts)

    def as_completion(self, model: str, usage: Usage) -> dict[str, Any]:
        return {
            "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": self.text().strip()},
                         "finish_reason": self.finish_reason}],
            "usage": _usage_payload(usage),
        }


async def _replay_as_sse(body: dict[str, Any]) -> AsyncIterator[bytes]:
    """Replay a cached completion as OpenAI-style SSE chunks, then [DONE]."""
    base = {"id": body["id"], "object": "chat.completion.chunk", "created": body["created"], "model": body.get("model")}

    def chunk(delta: dict[str, Any], finish: str | None = None, usage: dict[str, int] | None = None) -> bytes:
        data = {**base, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
        if usage is not None:
            data["usage"] = usage
        return f"data: {json.dumps(data)}\n\n".encode()

    yield chunk({"role": "assistant", "content": ""})
    for word in _response_text(body).split(" "):
        yield chunk({"content": word + " "})
    yield chunk({}, finish="stop", usage=body["usage"])
    yield b"data: [DONE]\n\n"

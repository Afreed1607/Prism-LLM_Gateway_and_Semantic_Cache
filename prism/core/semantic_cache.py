"""Per-tenant semantic response cache.

Lookup rules - a cached response is served only if ALL of these hold:

* same virtual key        (tenants never share entries: a cross-tenant hit is a data leak)
* same requested model    (the alias/model string the caller sent, e.g. "fast")
* same conversation context: every message except the last user turn hashes
  identically (system prompt and earlier turns must match exactly)
* same exact tokens       (numbers / IDs in the last user message match exactly)
* same embedder           (vectors from different embedders are not comparable)
* cosine(last user message) >= the key's similarity_threshold
* entry not expired

Multi-turn choice: only the last user message is compared *semantically*; the
history is compared *exactly* via the context hash. Paraphrasing the latest
question still hits, but a different conversation never does.

Requests are not cached ("bypass") when the key has caching disabled, the
caller sends ``Cache-Control: no-cache``, the request uses tools or asks for
several choices, or the prompt is time-sensitive (current / today / latest /
status of ...), because a stored answer would be stale by definition.

Storage: entries live in SQLite (survive restarts) and in an in-memory index
for fast lookups. Eviction: TTL (``semantic_cache.ttl_seconds``) plus a per-key
cap (``max_entries_per_key``) that drops the oldest entries first.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from prism.catalog import CachePolicy
from prism.core.embeddings import Embedder, exact_tokens
from prism.models import ChatCompletionRequest, Tenant
from prism.storage.repositories import CacheRepository

log = logging.getLogger(__name__)

TIME_SENSITIVE = re.compile(
    r"\b(current(ly)?|right now|today|tonight|tomorrow|yesterday|latest|live|real[- ]time|at the moment"
    r"|this (week|month|year)|status of)\b",
    re.IGNORECASE,
)


@dataclass
class CacheDecision:
    status: str                      # hit | miss | bypass | disabled
    reason: str = ""
    response: dict[str, Any] | None = None
    similarity: float | None = None
    # Carried from lookup to store so the prompt is embedded once per request.
    _scope: tuple[str, str, str, str] | None = field(default=None, repr=False)
    _vector: np.ndarray | None = field(default=None, repr=False)
    _exact: frozenset[str] = field(default=frozenset(), repr=False)
    _prompt: str = field(default="", repr=False)


@dataclass
class _Entry:
    id: int
    vector: np.ndarray
    exact: frozenset[str]
    response: dict[str, Any]
    created_ts: float
    expires_ts: float


def context_hash(request: ChatCompletionRequest) -> str:
    """Hash of every message except the final user turn (exact-match part of the key)."""
    messages = list(request.messages)
    last_user = max((i for i, m in enumerate(messages) if m.role == "user"), default=None)
    history = [m.model_dump(exclude_none=True) for i, m in enumerate(messages) if i != last_user]
    return hashlib.sha256(json.dumps(history, sort_keys=True).encode()).hexdigest()[:32]


class SemanticCache:
    def __init__(self, repository: CacheRepository, embedder: Embedder, policy: CachePolicy, clock=time.time):
        self._repo = repository
        self._embedder = embedder
        self._policy = policy
        self._clock = clock
        self._index: dict[tuple[str, str, str, str], list[_Entry]] = {}

    @property
    def embedder_id(self) -> str:
        return self._embedder.id

    async def warm(self) -> int:
        """Load unexpired entries from the database into memory (called at startup)."""
        now = self._clock()
        await self._repo.delete_expired(now)
        rows = await self._repo.load_live(now)
        for row in rows:
            scope = (row["key_hash"], row["model"], row["context_hash"], row["embedder_id"])
            self._index.setdefault(scope, []).append(_Entry(
                id=row["id"],
                vector=np.frombuffer(row["embedding"], dtype=np.float32),
                exact=frozenset(json.loads(row["exact_tokens"])),
                response=json.loads(row["response_json"]),
                created_ts=row["created_ts"],
                expires_ts=row["expires_ts"],
            ))
        return len(rows)

    # ------------------------------------------------------------------ eligibility

    @staticmethod
    def eligibility(tenant: Tenant, request: ChatCompletionRequest, cache_control: str | None) -> CacheDecision | None:
        """Return a disabled/bypass decision, or None if the request may use the cache."""
        if not tenant.cache_enabled:
            return CacheDecision("disabled", "semantic cache disabled for this key")
        if cache_control and "no-cache" in cache_control.lower():
            return CacheDecision("bypass", "client sent Cache-Control: no-cache")
        extras = request.model_extra or {}
        if extras.get("tools") or extras.get("functions") or (extras.get("n") or 1) > 1:
            return CacheDecision("bypass", "tool calls / multiple choices are not cached")
        if TIME_SENSITIVE.search(request.last_user_text()):
            return CacheDecision("bypass", "time-sensitive prompt")
        if not request.last_user_text().strip():
            return CacheDecision("bypass", "no user text to match on")
        return None

    # ------------------------------------------------------------------ lookup / store

    async def lookup(self, tenant: Tenant, request: ChatCompletionRequest) -> CacheDecision:
        prompt = request.last_user_text()
        scope = (tenant.key_hash, request.model, context_hash(request), self._embedder.id)
        vector = await self._embedder.embed(prompt)
        exact = frozenset(exact_tokens(prompt))
        decision = CacheDecision("miss", _scope=scope, _vector=vector, _exact=exact, _prompt=prompt)

        if not np.any(vector):
            decision.reason = "prompt has no comparable content"
            return decision

        now = self._clock()
        candidates = [e for e in self._index.get(scope, []) if e.expires_ts > now and e.exact == exact]
        if not candidates:
            decision.reason = "no candidate entries"
            return decision

        similarities = np.stack([e.vector for e in candidates]) @ vector
        best = int(np.argmax(similarities))
        best_similarity = float(similarities[best])
        threshold = tenant.cache_threshold or 0.9
        if best_similarity < threshold:
            decision.reason = f"best similarity {best_similarity:.3f} < threshold {threshold}"
            decision.similarity = best_similarity
            return decision

        entry = candidates[best]
        await self._repo.mark_hit(entry.id, now)
        return CacheDecision("hit", f"similarity {best_similarity:.3f} >= {threshold}",
                             response=entry.response, similarity=best_similarity)

    async def store(self, decision: CacheDecision, response: dict[str, Any]) -> None:
        """Store a successful response using the vector computed during lookup."""
        if decision.status != "miss" or decision._scope is None or decision._vector is None:
            return
        if not np.any(decision._vector):
            return
        now = self._clock()
        key_hash, model, ctx, embedder_id = decision._scope
        entry_id = await self._repo.insert(
            key_hash=key_hash, model=model, context_hash=ctx, embedder_id=embedder_id,
            exact_tokens=sorted(decision._exact), prompt_text=decision._prompt, embedding=decision._vector,
            response=response, created_ts=now, expires_ts=now + self._policy.ttl_seconds,
        )
        entries = self._index.setdefault(decision._scope, [])
        entries.append(_Entry(entry_id, decision._vector, decision._exact, response, now,
                              now + self._policy.ttl_seconds))
        await self._enforce_cap(key_hash)

    async def _enforce_cap(self, key_hash: str) -> None:
        tenant_entries = [(scope, e) for scope, es in self._index.items() if scope[0] == key_hash for e in es]
        overflow = len(tenant_entries) - self._policy.max_entries_per_key
        if overflow <= 0:
            return
        oldest = sorted(tenant_entries, key=lambda se: se[1].created_ts)[:overflow]
        doomed = {e.id for _, e in oldest}
        for scope, _ in oldest:
            self._index[scope] = [e for e in self._index[scope] if e.id not in doomed]
        await self._repo.delete(list(doomed))

    def entry_counts(self) -> dict[str, int]:
        now = self._clock()
        counts: dict[str, int] = {}
        for (key_hash, *_), entries in self._index.items():
            counts[key_hash] = counts.get(key_hash, 0) + sum(1 for e in entries if e.expires_ts > now)
        return counts

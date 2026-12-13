"""Domain objects shared across layers.

* ``ChatCompletionRequest`` validates the incoming OpenAI-shaped body. Unknown
  fields (temperature, tools, ...) are kept and forwarded upstream untouched,
  which is what keeps the data plane OpenAI-compatible.
* ``Tenant`` is a virtual key as the gateway sees it at request time.
* ``RequestLogEntry`` is the per-request trace written for *every* data-plane
  request, including rejections.
"""

from __future__ import annotations

import hashlib
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

# Statuses that represent a served (and therefore metered) request.
BILLABLE_STATUSES = ("ok", "cache_hit", "stream_interrupted", "client_disconnected")


# --------------------------------------------------------------------------- request


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="allow")

    role: Literal["system", "user", "assistant", "tool", "developer"]
    # str for plain text; list for OpenAI multi-part content; None for tool-call turns.
    content: str | list[Any] | None = None

    def text(self) -> str:
        """Plain-text view of the content, used for caching and classification."""
        if isinstance(self.content, str):
            return self.content
        if isinstance(self.content, list):
            parts = [p.get("text", "") for p in self.content if isinstance(p, dict) and p.get("type") == "text"]
            return " ".join(parts)
        return ""


class ChatCompletionRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    model: str = Field(min_length=1)
    messages: list[ChatMessage] = Field(min_length=1)
    stream: bool = False

    @field_validator("model")
    @classmethod
    def _strip(cls, value: str) -> str:
        return value.strip()

    def last_user_text(self) -> str:
        for message in reversed(self.messages):
            if message.role == "user":
                return message.text()
        return ""

    def upstream_body(self, provider_model: str) -> dict[str, Any]:
        """Body to send upstream: the caller's body with the model swapped in."""
        body = self.model_dump(exclude_none=True)
        body["model"] = provider_model
        if self.stream:
            # Ask OpenAI-compatible upstreams to put usage in the final chunk so
            # streamed requests can be metered. The mocks send it regardless.
            body["stream_options"] = {**body.get("stream_options", {}), "include_usage": True}
        return body


# --------------------------------------------------------------------------- tenants


def hash_key(virtual_key: str) -> str:
    """Keys are stored and looked up by SHA-256 hash, never in plain text."""
    return hashlib.sha256(virtual_key.encode()).hexdigest()


def key_hint(virtual_key: str) -> str:
    """Display form for logs and the console, e.g. ``prism-sk-sea…2b3c``."""
    if len(virtual_key) <= 16:
        return virtual_key[:4] + "…"
    return f"{virtual_key[:12]}…{virtual_key[-4:]}"


@dataclass(frozen=True)
class Tenant:
    key_hash: str
    key_hint: str
    team: str
    monthly_budget_nanos: int
    requests_per_minute: int
    tokens_per_minute: int | None
    model_allowlist: tuple[str, ...]
    cache_enabled: bool
    cache_threshold: float | None
    status: str
    created_at: str

    @property
    def is_active(self) -> bool:
        return self.status == "active"


# --------------------------------------------------------------------------- request log


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


@dataclass
class RequestLogEntry:
    requested_model: str
    request_id: str = field(default_factory=lambda: f"req_{uuid.uuid4().hex[:20]}")
    key_hash: str | None = None
    key_hint: str | None = None
    team: str | None = None
    resolved_provider: str | None = None
    resolved_model: str | None = None
    status: str = "ok"
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_nanos: int = 0
    # Money Prism saved on this request: the original cost of a cached answer,
    # or the price gap to the strong tier when routing chose a cheaper model.
    saved_nanos: int = 0
    downgraded: bool = False  # budget guard moved this request to a cheaper alias
    cache: str = "none"  # hit | miss | bypass | disabled | none (rejected before the cache step)
    fallback: bool = False
    route_reason: str | None = None
    retries: int = 0
    latency_ms: int = 0
    upstream_latency_ms: int | None = None
    stream: bool = False
    usage_estimated: bool = False  # provider omitted usage; tokens were estimated
    error: str | None = None
    created_at: str = field(default_factory=utc_now_iso)
    created_ts: float = field(default_factory=time.time)

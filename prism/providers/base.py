"""Provider adapter contract.

The gateway core only talks to ``ProviderAdapter``. A real HTTP provider, the
mock providers and the in-process fakes used by tests all implement it, which
is what makes the core testable without a network.

Failures are classified once, here, into what the router should *do* about
them, so retry/failover policy never has to inspect HTTP status codes:

* ``RETRY``    - transient blip on a healthy provider (500/502/504, dropped
                 connection). Retry the same provider with backoff.
* ``FAILOVER`` - the provider is unavailable for now (503 down, 429 rate
                 limited, timeout, connection refused, model missing, bad
                 provider credentials). Retrying it would only add latency, so
                 move to the next model in the chain immediately.
* ``FATAL``    - the request itself is bad (400/422). Every provider would
                 reject it; stop and tell the caller.
"""

from __future__ import annotations

import enum
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, Protocol


class FailureKind(enum.Enum):
    RETRY = "retry"
    FAILOVER = "failover"
    FATAL = "fatal"


class ProviderError(Exception):
    def __init__(self, kind: FailureKind, message: str, status: int | None = None):
        super().__init__(message)
        self.kind = kind
        self.status = status
        # Safe to show to callers and logs: never contains credentials or raw upstream bodies.
        self.message = message


def classify_status(status: int) -> FailureKind:
    if status in (500, 502, 504):
        return FailureKind.RETRY
    if status in (400, 413, 422):
        return FailureKind.FATAL
    # 401/403 (our provider key is wrong), 404 (model missing there), 429, 503, anything else.
    return FailureKind.FAILOVER


@dataclass(frozen=True)
class Usage:
    prompt_tokens: int
    completion_tokens: int

    @classmethod
    def from_payload(cls, payload: dict[str, Any] | None) -> "Usage | None":
        if not payload:
            return None
        try:
            return cls(int(payload.get("prompt_tokens", 0)), int(payload.get("completion_tokens", 0)))
        except (TypeError, ValueError):
            return None


@dataclass(frozen=True)
class UpstreamResponse:
    body: dict[str, Any]
    usage: Usage | None


class UpstreamStream(Protocol):
    """An opened upstream SSE stream. Opening it already confirmed a 2xx status,
    so failover is still possible up to this point and impossible after it."""

    def events(self) -> AsyncIterator[str]:
        """Yield the payload of each ``data:`` line as it arrives (``[DONE]`` included)."""
        ...

    async def aclose(self) -> None: ...


class ProviderAdapter(Protocol):
    name: str

    async def complete(self, model: str, body: dict[str, Any]) -> UpstreamResponse: ...

    async def open_stream(self, model: str, body: dict[str, Any]) -> UpstreamStream: ...

    async def aclose(self) -> None: ...

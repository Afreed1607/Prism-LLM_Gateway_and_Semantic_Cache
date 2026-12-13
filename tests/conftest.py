"""Shared fixtures: an in-process gateway wired to scriptable fake providers.

No network, no mock servers, no sleeping: the fakes implement the same
``ProviderAdapter`` contract as the real HTTP adapter, which is exactly why
that adapter boundary exists.
"""

from __future__ import annotations

import json
from collections import deque
from pathlib import Path
from typing import Any

import pytest

from prism.app import create_app
from prism.providers.base import FailureKind, ProviderError, UpstreamResponse, Usage
from prism.providers.http import httpx
from prism.settings import PROJECT_ROOT, Settings

ADMIN_TOKEN = "test-admin-token"
SEARCH_KEY = "prism-sk-search-1a2b3c"      # fast only, cache on (0.92), 60 rpm
RESEARCH_KEY = "prism-sk-research-4d5e6f"  # fast/smart/auto, cache off, 300 rpm
FREE_KEY = "prism-sk-free-7g8h9i"          # fast only, cache on (0.85), 10 rpm
BUDGET_KEY = "prism-sk-budget-demo-0j1k2l"  # tiny budget, cache off


@pytest.fixture
def anyio_backend():
    return "asyncio"


class FakeProvider:
    """Scriptable provider. Queue failures with ``fail_next``; otherwise it answers.

    Records every model it was called with, so tests can assert routing.
    """

    def __init__(self, name: str, reply_words: int = 6):
        self.name = name
        self.calls: list[str] = []
        self._failures: deque[ProviderError] = deque()
        self._always_fail: ProviderError | None = None
        self._reply_words = reply_words
        self.include_usage = True

    def fail_next(self, kind: FailureKind, times: int = 1, status: int | None = 503) -> None:
        for _ in range(times):
            self._failures.append(ProviderError(kind, f"{self.name} injected {kind.value}", status))

    def fail_always(self, kind: FailureKind = FailureKind.FAILOVER) -> None:
        self._always_fail = ProviderError(kind, f"{self.name} is down", 503)

    def heal(self) -> None:
        self._always_fail = None
        self._failures.clear()

    def _maybe_fail(self, model: str) -> None:
        self.calls.append(model)
        if self._always_fail:
            raise self._always_fail
        if self._failures:
            raise self._failures.popleft()

    def _reply(self, model: str) -> str:
        return " ".join([f"[{self.name}:{model}]"] + ["word"] * (self._reply_words - 1))

    async def complete(self, model: str, body: dict[str, Any]) -> UpstreamResponse:
        self._maybe_fail(model)
        text = self._reply(model)
        prompt_tokens = sum(len(str(m.get("content", "")).split()) for m in body["messages"])
        usage = {"prompt_tokens": prompt_tokens, "completion_tokens": len(text.split()),
                 "total_tokens": prompt_tokens + len(text.split())}
        payload = {"id": "chatcmpl-fake", "object": "chat.completion", "model": model,
                   "choices": [
                       {
                           "index": 0,
                           "message": {"role": "assistant", "content": text},
                           "finish_reason": "stop",
                       }
                   ]}
        if self.include_usage:
            payload["usage"] = usage
        return UpstreamResponse(payload, Usage.from_payload(payload.get("usage")))

    async def open_stream(self, model: str, body: dict[str, Any]) -> FakeStream:
        self._maybe_fail(model)
        prompt_tokens = sum(len(str(m.get("content", "")).split()) for m in body["messages"])
        return FakeStream(model, self._reply(model).split(" "), prompt_tokens)

    async def aclose(self) -> None:
        return None


class FakeStream:
    def __init__(self, model: str, words: list[str], prompt_tokens: int, break_after: int | None = None):
        self.model, self.words, self.prompt_tokens = model, words, prompt_tokens
        self.break_after = break_after
        self.closed = False

    async def events(self):
        base = {"id": "chatcmpl-fake", "object": "chat.completion.chunk", "model": self.model}
        yield json.dumps({**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}}]})
        for i, word in enumerate(self.words):
            if self.break_after is not None and i == self.break_after:
                raise ProviderError(FailureKind.RETRY, "connection dropped")
            yield json.dumps({**base, "choices": [{"index": 0, "delta": {"content": word + " "}}]})
        usage = {"prompt_tokens": self.prompt_tokens, "completion_tokens": len(self.words),
                 "total_tokens": self.prompt_tokens + len(self.words)}
        yield json.dumps({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": usage})
        yield "[DONE]"

    async def aclose(self) -> None:
        self.closed = True


def make_settings(tmp_path: Path, **overrides) -> Settings:
    values = dict(
        host="127.0.0.1", port=0, log_level="WARNING",
        database_path=tmp_path / "prism-test.db",
        gateway_config_path=PROJECT_ROOT / "config" / "gateway.json",
        pricing_paths=(
            PROJECT_ROOT / "data" / "model_pricing.json",
            PROJECT_ROOT / "config" / "model_pricing.real.json",
        ),
        seed_keys_path=PROJECT_ROOT / "data" / "seed_keys.json",
        admin_token=ADMIN_TOKEN, router_strategy="heuristic", router_llm_model="x",
        embedder="local", embeddings_base_url="", embeddings_api_key="", embeddings_model="",
    )
    values.update(overrides)
    return Settings(**values)


class Gateway:
    """Test harness: an ASGI client plus handles on the fake providers."""

    def __init__(self, app, client, alpha: FakeProvider, beta: FakeProvider):
        self.app, self.client, self.alpha, self.beta = app, client, alpha, beta

    @property
    def container(self):
        return self.app.state.container

    async def chat(self, key: str | None, prompt: str = "hello there", model: str = "fast", **extra):
        body = {"model": model, "messages": [{"role": "user", "content": prompt}], **extra}
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        return await self.client.post("/v1/chat/completions", json=body, headers=headers)

    async def admin(self, path: str):
        return await self.client.get(path, headers={"Authorization": f"Bearer {ADMIN_TOKEN}"})


@pytest.fixture
async def gateway(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    alpha, beta = FakeProvider("alpha"), FakeProvider("beta")
    app = create_app(make_settings(tmp_path), providers={"alpha": alpha, "beta": beta})
    async with app.router.lifespan_context(app):
        # Never actually sleep between retries in tests.
        async def no_sleep(_seconds):
            return None
        app.state.container.chat_service._executor._sleep = no_sleep
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://prism.test") as client:
            yield Gateway(app, client, alpha, beta)

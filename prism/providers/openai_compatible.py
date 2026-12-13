"""Adapter for any OpenAI-compatible ``/chat/completions`` endpoint.

Works unchanged for the mock providers, OpenRouter, OpenAI, Ollama, vLLM, etc.
Every call has a timeout: ``timeout_seconds`` bounds connecting and waiting
for each read, so a provider that goes silent (before the first byte or in the
middle of a stream) can never hang the gateway.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

from prism.catalog import ProviderConfig
from prism.providers.base import (
    FailureKind,
    ProviderError,
    UpstreamResponse,
    Usage,
    classify_status,
)
from prism.providers.http import httpx


class OpenAICompatibleProvider:
    def __init__(self, config: ProviderConfig, client: httpx.AsyncClient):
        self.name = config.name
        self._config = config
        self._client = client
        self._url = f"{config.base_url}/chat/completions"
        self._timeout = httpx.Timeout(config.timeout_seconds, connect=min(config.timeout_seconds, 3.0))

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._config.api_key}",
            "Content-Type": "application/json",
            **self._config.extra_headers,
        }

    async def complete(self, model: str, body: dict[str, Any]) -> UpstreamResponse:
        try:
            response = await self._client.post(self._url, json=body, headers=self._headers(), timeout=self._timeout)
        except Exception as exc:  # network-level failure
            raise _transport_error(self.name, exc) from None

        if response.status_code >= 400:
            raise ProviderError(classify_status(response.status_code),
                                f"{self.name} returned HTTP {response.status_code}", response.status_code)
        try:
            payload = response.json()
        except ValueError:
            raise ProviderError(FailureKind.RETRY, f"{self.name} returned a non-JSON body") from None
        return UpstreamResponse(body=payload, usage=Usage.from_payload(payload.get("usage")))

    async def open_stream(self, model: str, body: dict[str, Any]) -> "_SSEStream":
        request = self._client.build_request("POST", self._url, json=body, headers=self._headers(),
                                             timeout=self._timeout)
        try:
            response = await self._client.send(request, stream=True)
        except Exception as exc:
            raise _transport_error(self.name, exc) from None

        if response.status_code >= 400:
            await response.aclose()
            raise ProviderError(classify_status(response.status_code),
                                f"{self.name} returned HTTP {response.status_code}", response.status_code)
        return _SSEStream(self.name, response)

    async def aclose(self) -> None:
        # The shared client is owned and closed by the application container.
        return None


class _SSEStream:
    def __init__(self, provider_name: str, response: Any):
        self._provider = provider_name
        self._response = response

    async def events(self) -> AsyncIterator[str]:
        try:
            async for line in self._response.aiter_lines():
                if line.startswith("data:"):
                    yield line[5:].strip()
        except Exception as exc:
            raise _transport_error(self._provider, exc) from None

    async def aclose(self) -> None:
        await self._response.aclose()


def _transport_error(provider: str, exc: Exception) -> ProviderError:
    if isinstance(exc, httpx.TimeoutException):
        return ProviderError(FailureKind.FAILOVER, f"{provider} timed out")
    if isinstance(exc, httpx.ConnectError):
        return ProviderError(FailureKind.FAILOVER, f"{provider} is unreachable")
    # Connection reset / protocol error after connecting: likely transient.
    return ProviderError(FailureKind.RETRY, f"{provider} connection error ({type(exc).__name__})")


def parse_sse_json(payload: str) -> dict[str, Any] | None:
    """Parse one SSE data payload; returns None for ``[DONE]`` or non-JSON lines."""
    if payload == "[DONE]":
        return None
    try:
        parsed = json.loads(payload)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None

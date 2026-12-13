"""End-to-end tests through the HTTP layer, with fake providers behind the adapter."""

import asyncio
import json

import pytest

from tests.conftest import ADMIN_TOKEN, BUDGET_KEY, FREE_KEY, RESEARCH_KEY, SEARCH_KEY, FakeStream

pytestmark = pytest.mark.anyio


def sse_payloads(text: str) -> list[str]:
    return [line[6:] for line in text.splitlines() if line.startswith("data: ")]


# ---------------------------------------------------------------------- happy path + contract


async def test_completion_is_openai_shaped_with_header_contract(gateway):
    response = await gateway.chat(SEARCH_KEY, "What is a load balancer?")
    assert response.status_code == 200
    body = response.json()
    assert body["object"] == "chat.completion" and body["choices"] and body["usage"]
    assert response.headers["x-prism-provider"] == "alpha/alpha-small"
    assert response.headers["x-prism-cache"] == "miss"
    assert response.headers["x-prism-fallback"] == "false"
    assert float(response.headers["x-prism-cost-usd"]) > 0
    assert response.headers["x-request-id"].startswith("req_")


async def test_fallback_header_when_primary_is_down(gateway):
    gateway.alpha.fail_always()
    response = await gateway.chat(RESEARCH_KEY)
    assert response.headers["x-prism-provider"] == "beta/beta-small"
    assert response.headers["x-prism-fallback"] == "true"


async def test_all_providers_down_returns_502_upstream_error(gateway):
    gateway.alpha.fail_always()
    gateway.beta.fail_always()
    response = await gateway.chat(RESEARCH_KEY)
    assert response.status_code == 502 and response.json()["error"]["type"] == "upstream_error"


# ---------------------------------------------------------------------- rejections


@pytest.mark.parametrize(
    "key, model, messages, status, error_type",
    [
        (None, "fast", [{"role": "user", "content": "hi"}], 401, "authentication_error"),
        ("prism-sk-not-real", "fast", [{"role": "user", "content": "hi"}], 401, "authentication_error"),
        (SEARCH_KEY, "smart", [{"role": "user", "content": "hi"}], 403, "model_not_allowed"),
        (SEARCH_KEY, "no-such-model-xyz", [{"role": "user", "content": "hi"}], 404, "not_found_error"),
        (SEARCH_KEY, "fast", [], 400, "invalid_request_error"),
    ],
)
async def test_rejections_have_distinct_status_and_type(gateway, key, model, messages, status, error_type):
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    response = await gateway.client.post("/v1/chat/completions", json={"model": model, "messages": messages},
                                         headers=headers)
    assert response.status_code == status
    assert response.json()["error"]["type"] == error_type


async def test_invalid_json_is_400(gateway):
    response = await gateway.client.post("/v1/chat/completions", content=b"{not json",
                                         headers={"Authorization": f"Bearer {SEARCH_KEY}"})
    assert response.status_code == 400


async def test_budget_demo_key_allows_one_request_then_rejects(gateway):
    gateway.alpha._reply_words = 30  # one reply then costs more than the $0.00001 budget, like the mocks
    first = await gateway.chat(BUDGET_KEY, "hello budget")
    second = await gateway.chat(BUDGET_KEY, "hello again")
    assert first.status_code == 200
    assert second.status_code == 402 and second.json()["error"]["type"] == "budget_exceeded"


async def test_rate_limit_rejects_past_limit_with_retry_after(gateway):
    statuses = [(await gateway.chat(FREE_KEY, f"burst {i}")).status_code for i in range(12)]
    assert statuses.count(200) == 10 and statuses.count(429) == 2
    rejected = await gateway.chat(FREE_KEY, "one more")
    assert rejected.json()["error"]["type"] == "rate_limit_exceeded"
    assert int(rejected.headers["retry-after"]) >= 1


async def test_concurrent_burst_never_over_admits(gateway):
    responses = await asyncio.gather(*(gateway.chat(FREE_KEY, f"concurrent {i}") for i in range(30)))
    assert sum(r.status_code == 200 for r in responses) == 10


# ---------------------------------------------------------------------- auto routing


async def test_auto_routes_hard_prompt_to_smart_and_logs_reason(gateway):
    response = await gateway.chat(RESEARCH_KEY, "Prove that the square root of 2 is irrational.", model="auto")
    assert response.headers["x-prism-provider"] == "alpha/alpha-large"
    log_entry = (await gateway.admin(f"/admin/logs?key={RESEARCH_KEY}&limit=1")).json()["logs"][0]
    assert log_entry["route_reason"].startswith("auto -> smart") and "proof" in log_entry["route_reason"]


async def test_auto_routes_easy_prompt_to_fast(gateway):
    response = await gateway.chat(RESEARCH_KEY, "Translate 'good morning' to Spanish.", model="auto")
    assert response.headers["x-prism-provider"] == "alpha/alpha-small"


# ---------------------------------------------------------------------- cache


async def test_cache_hit_on_paraphrase_costs_zero(gateway):
    await gateway.chat(SEARCH_KEY, "How do I reset my password on the dashboard?")
    hit = await gateway.chat(SEARCH_KEY, "What are the steps to reset my dashboard password?")
    assert hit.headers["x-prism-cache"] == "hit"
    assert hit.headers["x-prism-cost-usd"] == "0"
    assert hit.json()["usage"]["total_tokens"] == 0
    assert gateway.alpha.calls.count("alpha-small") == 1  # second one never went upstream


async def test_cache_never_crosses_tenants(gateway):
    await gateway.chat(SEARCH_KEY, "How do I rotate an API token?")
    other = await gateway.chat(FREE_KEY, "How do I rotate an API token?")
    assert other.headers["x-prism-cache"] == "miss"


# ---------------------------------------------------------------------- streaming


async def test_stream_relays_chunks_and_ends_with_done(gateway):
    response = await gateway.chat(SEARCH_KEY, "Explain SSE briefly.", stream=True)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["x-prism-provider"] == "alpha/alpha-small"
    assert response.headers["x-prism-cost-usd"] == "pending"  # final value is sent before [DONE]
    payloads = sse_payloads(response.text)
    assert payloads[-1] == "[DONE]" and len(payloads) >= 5


async def test_stream_usage_is_metered_after_it_ends(gateway):
    await gateway.chat(RESEARCH_KEY, "stream me", stream=True)
    await gateway.container.chat_service.drain()
    usage = (await gateway.admin(f"/admin/usage?key={RESEARCH_KEY}")).json()
    assert usage["requests"] == 1 and usage["completion_tokens"] > 0 and usage["cost_usd"] > 0


async def test_stream_fails_over_before_first_byte(gateway):
    gateway.alpha.fail_always()
    response = await gateway.chat(RESEARCH_KEY, "stream me", stream=True)
    assert response.headers["x-prism-provider"] == "beta/beta-small"
    assert response.headers["x-prism-fallback"] == "true"


async def test_mid_stream_failure_sends_error_event_and_done(gateway):
    async def broken_stream(model, body):
        return FakeStream(model, ["one", "two", "three", "four"], 3, break_after=2)

    gateway.alpha.open_stream = broken_stream
    response = await gateway.chat(RESEARCH_KEY, "break me", stream=True)
    payloads = sse_payloads(response.text)
    assert payloads[-1] == "[DONE]"
    assert json.loads(payloads[-2])["error"]["type"] == "upstream_error"
    await gateway.container.chat_service.drain()
    log_entry = (await gateway.admin(f"/admin/logs?key={RESEARCH_KEY}&limit=1")).json()["logs"][0]
    assert log_entry["status"] == "stream_interrupted"


async def test_streamed_answer_is_cached_and_replayed(gateway):
    await gateway.chat(SEARCH_KEY, "How do I export my invoices?", stream=True)
    await gateway.container.chat_service.drain()
    replay = await gateway.chat(SEARCH_KEY, "How do I export my invoices?", stream=True)
    assert replay.headers["x-prism-cache"] == "hit"
    assert sse_payloads(replay.text)[-1] == "[DONE]"


# ---------------------------------------------------------------------- metering + admin


async def test_usage_api_reconciles_with_cost_headers(gateway):
    header_total = 0.0
    for i in range(5):
        response = await gateway.chat(SEARCH_KEY, f"unique question number {i} zz{i}")
        header_total += float(response.headers["x-prism-cost-usd"])
    await gateway.chat(SEARCH_KEY, "smart please", model="smart")  # rejected: not billed
    usage = (await gateway.admin(f"/admin/usage?key={SEARCH_KEY}")).json()
    assert usage["requests"] == 5 and usage["rejected"] == 1
    assert usage["cost_usd"] == pytest.approx(header_total, abs=1e-9)


async def test_cost_is_computed_from_provider_usage_not_client_claims(gateway):
    response = await gateway.chat(SEARCH_KEY, "count me", usage={"prompt_tokens": 1, "completion_tokens": 1})
    body = response.json()
    assert body["usage"]["completion_tokens"] == 6  # the fake provider's reply length


async def test_every_request_is_logged_including_rejections(gateway):
    await gateway.chat("bad-key")
    await gateway.chat(SEARCH_KEY, model="smart")
    await gateway.chat(SEARCH_KEY, "fine")
    logs = (await gateway.admin("/admin/logs?limit=10")).json()["logs"]
    assert [entry["status"] for entry in logs] == ["ok", "rejected_allowlist", "rejected_auth"]
    required = {"request_id", "virtual_key", "requested_model", "resolved_provider", "resolved_model", "status",
                "prompt_tokens", "completion_tokens", "cost_usd", "cache", "fallback", "route_reason", "retries",
                "latency_ms", "created_at"}
    assert required <= set(logs[0])


async def test_admin_endpoints_require_token(gateway):
    for path in ("/admin/usage", "/admin/logs", "/admin/cache/stats", "/admin/providers/health", "/admin/tenants"):
        assert (await gateway.client.get(path)).status_code == 401
        assert (await gateway.client.get(path, headers={"Authorization": "Bearer wrong"})).status_code == 401
        assert (await gateway.admin(path)).status_code == 200


async def test_secrets_never_leak_into_responses_or_logs(gateway):
    gateway.alpha.fail_always()
    gateway.beta.fail_always()
    await gateway.chat(RESEARCH_KEY, "trigger an upstream error")
    everything = " ".join([
        (await gateway.admin("/admin/logs?limit=50")).text,
        (await gateway.admin("/admin/providers/health")).text,
        (await gateway.admin("/admin/tenants")).text,
        (await gateway.admin("/admin/usage")).text,
    ])
    for secret in ("mock-key-alpha", "mock-key-beta", RESEARCH_KEY, SEARCH_KEY):
        assert secret not in everything


async def test_cache_stats_report_hit_rate(gateway):
    await gateway.chat(SEARCH_KEY, "How do I reset my password on the dashboard?")
    await gateway.chat(SEARCH_KEY, "How do I reset my password on the dashboard?")
    stats = (await gateway.admin("/admin/cache/stats")).json()
    search = next(k for k in stats["per_key"] if k["team"] == "search")
    assert search["hits"] == 1 and search["misses"] == 1 and search["hit_rate"] == 0.5


async def test_classify_preview_endpoint(gateway):
    response = await gateway.client.post("/admin/routing/classify", json={"prompt": "Prove 2+2=4 formally."},
                                         headers={"Authorization": f"Bearer {ADMIN_TOKEN}"})
    assert response.json()["alias"] == "smart"


async def test_models_endpoint_lists_aliases(gateway):
    ids = [m["id"] for m in (await gateway.client.get("/v1/models")).json()["data"]]
    assert {"auto", "fast", "smart", "alpha-small"} <= set(ids)


async def test_missing_provider_usage_is_estimated_and_flagged(gateway):
    gateway.alpha.include_usage = False
    response = await gateway.chat(RESEARCH_KEY, "no usage from provider")
    assert response.json()["usage"]["prompt_tokens"] > 0
    log_entry = (await gateway.admin(f"/admin/logs?key={RESEARCH_KEY}&limit=1")).json()["logs"][0]
    assert log_entry["usage_estimated"] is True

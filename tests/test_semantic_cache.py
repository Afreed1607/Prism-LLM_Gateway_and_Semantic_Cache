import pytest

from prism.catalog import CachePolicy
from prism.core.embeddings import LocalConceptEmbedder, exact_tokens
from prism.core.semantic_cache import SemanticCache, context_hash
from prism.models import ChatCompletionRequest, Tenant
from prism.storage.database import Database
from prism.storage.repositories import CacheRepository

A1 = "How do I reset my password on the dashboard?"
A2 = "What are the steps to reset my dashboard password?"
A3 = "How do I reset my two-factor authentication on the dashboard?"
RESPONSE = {"choices": [{"message": {"role": "assistant", "content": "Go to settings."}, "finish_reason": "stop"}]}


def tenant(key_hash="tenant-a", enabled=True, threshold=0.85) -> Tenant:
    return Tenant(key_hash, "hint", "team", 10**9, 60, None, ("fast",), enabled, threshold, "active", "now")


def request(*user_messages: str, model="fast", **extra) -> ChatCompletionRequest:
    messages = []
    for i, text in enumerate(user_messages):
        if i:
            messages.append({"role": "assistant", "content": "previous answer"})
        messages.append({"role": "user", "content": text})
    return ChatCompletionRequest(model=model, messages=messages, **extra)


class Clock:
    now = 1_000_000.0

    def __call__(self):
        return self.now


@pytest.fixture
def cache(tmp_path):
    clock = Clock()
    c = SemanticCache(CacheRepository(Database(tmp_path / "c.db")), LocalConceptEmbedder(),
                      CachePolicy(ttl_seconds=60, max_entries_per_key=3), clock=clock)
    c.clock = clock
    return c


async def prime(cache, t, req):
    decision = await cache.lookup(t, req)
    assert decision.status == "miss"
    await cache.store(decision, RESPONSE)


@pytest.mark.anyio
async def test_paraphrase_hits(cache):
    await prime(cache, tenant(), request(A1))
    decision = await cache.lookup(tenant(), request(A2))
    assert decision.status == "hit" and decision.response == RESPONSE


@pytest.mark.anyio
async def test_similar_words_different_intent_misses(cache):
    await prime(cache, tenant(), request(A1))
    assert (await cache.lookup(tenant(), request(A3))).status == "miss"


@pytest.mark.anyio
async def test_cache_is_isolated_per_tenant(cache):
    await prime(cache, tenant("tenant-a"), request(A1))
    assert (await cache.lookup(tenant("tenant-b"), request(A1))).status == "miss"


@pytest.mark.anyio
async def test_cache_is_scoped_per_model(cache):
    await prime(cache, tenant(), request(A1, model="fast"))
    assert (await cache.lookup(tenant(), request(A1, model="smart"))).status == "miss"


@pytest.mark.anyio
async def test_numbers_and_ids_must_match_exactly(cache):
    await prime(cache, tenant(), request("What is the status of order 1234 refund?"))
    assert (await cache.lookup(tenant(), request("What is the status of order 1235 refund?"))).status == "miss"
    assert exact_tokens("(a1b2c3) What is a load balancer?") == ["a1b2c3"]


@pytest.mark.anyio
async def test_multi_turn_history_must_match_exactly(cache):
    await prime(cache, tenant(), request("What is connection pooling?", "What happens when it is exhausted?"))
    other_history = request("What is a thread pool?", "What happens when it is exhausted?")
    assert (await cache.lookup(tenant(), other_history)).status == "miss"
    same_history = request("What is connection pooling?", "What happens when it is exhausted?")
    assert (await cache.lookup(tenant(), same_history)).status == "hit"
    assert context_hash(other_history) != context_hash(same_history)


@pytest.mark.anyio
async def test_entries_expire_after_ttl(cache):
    await prime(cache, tenant(), request(A1))
    cache.clock.now += 61
    assert (await cache.lookup(tenant(), request(A1))).status == "miss"


@pytest.mark.anyio
async def test_per_key_cap_evicts_oldest(cache):
    for i, prompt in enumerate(["alpha topic", "beta topic", "gamma topic", "delta topic"]):
        cache.clock.now += 1
        await prime(cache, tenant(), request(prompt))
    assert cache.entry_counts()["tenant-a"] == 3
    assert (await cache.lookup(tenant(), request("alpha topic"))).status == "miss"
    assert (await cache.lookup(tenant(), request("delta topic"))).status == "hit"


@pytest.mark.anyio
async def test_entries_survive_restart(tmp_path):
    db = Database(tmp_path / "persist.db")
    first = SemanticCache(CacheRepository(db), LocalConceptEmbedder(), CachePolicy())
    await prime(first, tenant(), request(A1))
    second = SemanticCache(CacheRepository(db), LocalConceptEmbedder(), CachePolicy())
    assert await second.warm() == 1
    assert (await second.lookup(tenant(), request(A2))).status == "hit"


@pytest.mark.parametrize(
    "prompt, tenant_kwargs, cache_control, extra, expected",
    [
        (A1, {"enabled": False}, None, {}, "disabled"),
        (A1, {}, "no-cache", {}, "bypass"),
        ("What is the current status of the payments service?", {}, None, {}, "bypass"),
        (A1, {}, None, {"tools": [{"type": "function"}]}, "bypass"),
        (A1, {}, None, {}, None),
    ],
)
def test_eligibility(prompt, tenant_kwargs, cache_control, extra, expected):
    decision = SemanticCache.eligibility(tenant(**tenant_kwargs), request(prompt, **extra), cache_control)
    assert (decision.status if decision else None) == expected

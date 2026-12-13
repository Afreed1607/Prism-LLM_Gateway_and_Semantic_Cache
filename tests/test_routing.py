import pytest

from prism.catalog import CircuitBreakerPolicy, DegradationPolicy, load_catalog
from prism.core.health import HealthTracker
from prism.core.routing import AllProvidersFailed, FailoverExecutor, ModelResolver
from prism.errors import InvalidRequest, ModelNotFound
from prism.providers.base import FailureKind
from prism.settings import PROJECT_ROOT
from tests.conftest import FakeProvider


@pytest.fixture
def catalog(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    return load_catalog(PROJECT_ROOT / "config" / "gateway.json", (PROJECT_ROOT / "data" / "model_pricing.json",))


@pytest.fixture
def setup(catalog):
    alpha, beta = FakeProvider("alpha"), FakeProvider("beta")
    sleeps: list[float] = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    health = HealthTracker(CircuitBreakerPolicy(failure_threshold=3, cooldown_seconds=5), DegradationPolicy())
    executor = FailoverExecutor(catalog, {"alpha": alpha, "beta": beta}, health, sleep=fake_sleep)
    return executor, ModelResolver(catalog), alpha, beta, sleeps, health


async def call(executor, plan):
    return await executor.execute(plan, lambda adapter, model: adapter.complete(model, {"messages": []}))


# ---------------------------------------------------------------------- resolution


def test_aliases_resolve_to_primary_then_fallbacks(catalog):
    resolver = ModelResolver(catalog)
    assert resolver.resolve("fast").chain == ("alpha-small", "beta-small")
    assert resolver.resolve("smart").chain == ("alpha-large", "beta-large")


def test_concrete_model_has_no_fallbacks(catalog):
    assert ModelResolver(catalog).resolve("beta-large").chain == ("beta-large",)


def test_unknown_model_raises(catalog):
    with pytest.raises(ModelNotFound):
        ModelResolver(catalog).resolve("no-such-model-xyz")


def test_real_provider_aliases_hidden_without_key(catalog):
    assert "openrouter" not in catalog.providers
    assert "real-fast" not in catalog.aliases


# ---------------------------------------------------------------------- execution


@pytest.mark.anyio
async def test_healthy_primary_serves(setup):
    executor, resolver, alpha, beta, _, _ = setup
    result = await call(executor, resolver.resolve("fast"))
    assert (result.provider, result.fallback, result.retries) == ("alpha", False, 0)
    assert beta.calls == []


@pytest.mark.anyio
async def test_transient_errors_are_retried_with_exponential_backoff(setup):
    executor, resolver, alpha, _, sleeps, _ = setup
    alpha.fail_next(FailureKind.RETRY, times=2, status=500)
    result = await call(executor, resolver.resolve("fast"))
    assert result.provider == "alpha" and result.retries == 2
    assert sleeps == [0.2, 0.4]


@pytest.mark.anyio
async def test_down_provider_fails_over_immediately_without_retrying(setup):
    executor, resolver, alpha, beta, sleeps, _ = setup
    alpha.fail_next(FailureKind.FAILOVER, status=503)
    result = await call(executor, resolver.resolve("fast"))
    assert (result.provider, result.model, result.fallback) == ("beta", "beta-small", True)
    assert alpha.calls == ["alpha-small"] and sleeps == []


@pytest.mark.anyio
async def test_retries_exhausted_then_failover(setup):
    executor, resolver, alpha, _, _, _ = setup
    alpha.fail_next(FailureKind.RETRY, times=3, status=500)
    result = await call(executor, resolver.resolve("fast"))
    assert result.provider == "beta" and result.retries == 2 and len(alpha.calls) == 3


@pytest.mark.anyio
async def test_fatal_error_stops_without_failover(setup):
    executor, resolver, alpha, beta, _, _ = setup
    alpha.fail_next(FailureKind.FATAL, status=400)
    with pytest.raises(InvalidRequest):
        await call(executor, resolver.resolve("fast"))
    assert beta.calls == []


@pytest.mark.anyio
async def test_all_providers_down(setup):
    executor, resolver, alpha, beta, _, _ = setup
    alpha.fail_always()
    beta.fail_always()
    with pytest.raises(AllProvidersFailed) as exc:
        await call(executor, resolver.resolve("fast"))
    assert exc.value.status_code == 502 and len(exc.value.attempts) == 2


@pytest.mark.anyio
async def test_open_circuit_sends_traffic_to_fallback_first(setup):
    executor, resolver, alpha, beta, _, health = setup
    alpha.fail_always()
    for _ in range(3):
        await call(executor, resolver.resolve("fast"))
    assert health.circuit_state("alpha") == "open"

    alpha.heal()
    alpha.calls.clear()
    result = await call(executor, resolver.resolve("fast"))
    assert result.provider == "beta"   # alpha skipped while its circuit is open
    assert alpha.calls == []


def test_circuit_half_opens_after_cooldown():
    now = [0.0]
    health = HealthTracker(CircuitBreakerPolicy(3, 5), DegradationPolicy(), clock=lambda: now[0])
    for _ in range(3):
        health.record_failure("alpha", 10, "down")
    assert health.circuit_state("alpha") == "open"
    now[0] = 5.1
    assert health.circuit_state("alpha") == "half_open"
    health.record_success("alpha", 5)
    assert health.circuit_state("alpha") == "closed"

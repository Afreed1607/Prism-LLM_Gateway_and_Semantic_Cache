import json

import pytest

from prism.catalog import CatalogError, load_catalog, load_tenant_seeds
from prism.settings import PROJECT_ROOT

PRICES = (PROJECT_ROOT / "data" / "model_pricing.json",)


def write_config(tmp_path, providers, aliases):
    path = tmp_path / "gateway.json"
    path.write_text(json.dumps({"providers": providers, "model_aliases": aliases}))
    return path


def test_shipped_config_loads_with_seed_names(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    catalog = load_catalog(PROJECT_ROOT / "config" / "gateway.json", PRICES)
    assert set(catalog.providers) == {"alpha", "beta"}
    assert set(catalog.aliases) == {"fast", "smart"}
    assert catalog.auto_tiers == {"simple": "fast", "complex": "smart"}


def test_openrouter_enabled_only_when_key_is_set(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    catalog = load_catalog(PROJECT_ROOT / "config" / "gateway.json",
                           (*PRICES, PROJECT_ROOT / "config" / "model_pricing.real.json"))
    assert "openrouter" in catalog.providers
    assert catalog.aliases["real-fast"].chain == ("openai/gpt-4o-mini", "alpha-small")
    assert "sk-or-test" not in repr(catalog.providers["openrouter"])  # secret excluded from repr


def test_env_placeholders_are_resolved(tmp_path, monkeypatch):
    monkeypatch.setenv("ALPHA_URL_TEST", "http://alpha.internal/v1")
    path = write_config(
        tmp_path,
        [{"name": "alpha", "base_url": "${ALPHA_URL_TEST}", "api_key": "${MISSING_VAR:-fallback}",
          "models": ["alpha-small"]}],
        {"fast": {"primary": "alpha-small"}},
    )
    provider = load_catalog(path, PRICES).providers["alpha"]
    assert provider.base_url == "http://alpha.internal/v1" and provider.api_key == "fallback"


def test_unpriced_model_fails_fast(tmp_path):
    path = write_config(
        tmp_path,
        [{"name": "alpha", "base_url": "http://x", "api_key": "k", "models": ["alpha-small", "mystery-model"]}],
        {"fast": {"primary": "alpha-small"}},
    )
    with pytest.raises(CatalogError, match="mystery-model"):
        load_catalog(path, PRICES)


def test_seed_keys_are_preserved_exactly():
    seeds = {s.team: s for s in load_tenant_seeds(PROJECT_ROOT / "data" / "seed_keys.json")}
    assert seeds["search"].virtual_key == "prism-sk-search-1a2b3c"
    assert seeds["free-tier"].requests_per_minute == 10
    assert seeds["budget-demo"].cache_enabled is False

"""Static gateway catalog: providers, model aliases, prices and seed tenants.

This module turns the JSON files in ``data/`` and ``config/`` into small,
immutable, typed objects and validates that they agree with each other
(every alias points at a priced model that some enabled provider serves).
Loading fails fast at startup instead of failing on the first request.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

AUTO_ALIAS = "auto"
_ENV_PATTERN = re.compile(r"\$\{([A-Z0-9_]+)(?::-(.*?))?\}")


class CatalogError(ValueError):
    """Raised when configuration files are missing, malformed or inconsistent."""


# --------------------------------------------------------------------------- types


@dataclass(frozen=True)
class ModelPrice:
    model: str
    input_per_1m: Decimal
    output_per_1m: Decimal


@dataclass(frozen=True)
class ProviderConfig:
    name: str
    base_url: str
    api_key: str = field(repr=False)  # secret: never printed, logged or returned
    models: tuple[str, ...]
    timeout_seconds: float
    extra_headers: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class AliasConfig:
    alias: str
    primary: str
    fallbacks: tuple[str, ...]

    @property
    def chain(self) -> tuple[str, ...]:
        return (self.primary, *self.fallbacks)


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 3
    initial_backoff_ms: int = 200
    backoff_multiplier: float = 2.0


@dataclass(frozen=True)
class CircuitBreakerPolicy:
    failure_threshold: int = 3
    cooldown_seconds: float = 5.0


@dataclass(frozen=True)
class DegradationPolicy:
    error_rate_threshold: float = 0.5
    window_seconds: int = 60
    p95_latency_ms: int = 5000


@dataclass(frozen=True)
class CachePolicy:
    ttl_seconds: int = 86400
    max_entries_per_key: int = 1000


@dataclass(frozen=True)
class BudgetGuardPolicy:
    """Soft landing before the hard budget wall.

    Once a key has spent ``downgrade_at_fraction`` of its monthly budget,
    requests for an expensive alias are served by the cheaper alias it maps to
    in ``downgrade`` (e.g. smart -> fast), so a team keeps working at lower
    cost instead of hitting a 402 sooner. ``auto`` traffic that classifies as
    complex is downgraded the same way. Set the fraction to 1 or more to turn
    the guard off.
    """

    downgrade_at_fraction: float = 0.8
    downgrade: dict[str, str] = field(default_factory=lambda: {"smart": "fast"})


@dataclass(frozen=True)
class TenantSeed:
    team: str
    virtual_key: str = field(repr=False)
    monthly_budget_usd: Decimal
    requests_per_minute: int
    tokens_per_minute: int | None
    model_allowlist: tuple[str, ...]
    cache_enabled: bool
    cache_threshold: float | None


@dataclass(frozen=True)
class Catalog:
    providers: dict[str, ProviderConfig]
    aliases: dict[str, AliasConfig]
    auto_tiers: dict[str, str]  # {"simple": "fast", "complex": "smart"}
    prices: dict[str, ModelPrice]
    model_to_provider: dict[str, str]
    retry: RetryPolicy
    circuit_breaker: CircuitBreakerPolicy
    degradation: DegradationPolicy
    cache: CachePolicy
    budget_guard: BudgetGuardPolicy = field(default_factory=BudgetGuardPolicy)

    def is_known_model(self, name: str) -> bool:
        return name == AUTO_ALIAS or name in self.aliases or name in self.model_to_provider


# --------------------------------------------------------------------------- loading


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text())
    except FileNotFoundError as exc:
        raise CatalogError(f"Config file not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise CatalogError(f"Invalid JSON in {path}: {exc}") from exc


def _interpolate(value: Any) -> Any:
    """Resolve ``${VAR}`` and ``${VAR:-default}`` placeholders recursively."""
    if isinstance(value, str):
        return _ENV_PATTERN.sub(lambda m: os.environ.get(m.group(1)) or (m.group(2) or ""), value)
    if isinstance(value, list):
        return [_interpolate(v) for v in value]
    if isinstance(value, dict):
        return {k: _interpolate(v) for k, v in value.items()}
    return value


def _without_comments(obj: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in obj.items() if not k.startswith("_")}


def load_prices(paths: tuple[Path, ...]) -> dict[str, ModelPrice]:
    """Merge price files in order; later files may add models. Missing optional files are skipped."""
    prices: dict[str, ModelPrice] = {}
    for index, path in enumerate(paths):
        if index > 0 and not path.exists():
            continue
        for model, row in _without_comments(_read_json(path)).items():
            prices[model] = ModelPrice(
                model=model,
                input_per_1m=Decimal(str(row["input_per_1m"])),
                output_per_1m=Decimal(str(row["output_per_1m"])),
            )
    return prices


def load_tenant_seeds(path: Path) -> list[TenantSeed]:
    seeds = []
    for row in _read_json(path)["tenants"]:
        cache = row.get("semantic_cache", {})
        rate = row.get("rate_limit", {})
        seeds.append(
            TenantSeed(
                team=row["team"],
                virtual_key=row["virtual_key"],
                monthly_budget_usd=Decimal(str(row["monthly_budget_usd"])),
                requests_per_minute=int(rate["requests_per_minute"]),
                tokens_per_minute=rate.get("tokens_per_minute"),
                model_allowlist=tuple(row["model_allowlist"]),
                cache_enabled=bool(cache.get("enabled", False)),
                cache_threshold=cache.get("similarity_threshold"),
            )
        )
    return seeds


def load_catalog(gateway_config_path: Path, pricing_paths: tuple[Path, ...]) -> Catalog:
    raw = _interpolate(_read_json(gateway_config_path))
    prices = load_prices(pricing_paths)

    providers: dict[str, ProviderConfig] = {}
    for row in raw["providers"]:
        if not row.get("api_key"):
            log.info("Provider %s disabled (no API key configured)", row["name"])
            continue
        providers[row["name"]] = ProviderConfig(
            name=row["name"],
            base_url=row["base_url"].rstrip("/"),
            api_key=row["api_key"],
            models=tuple(row["models"]),
            timeout_seconds=float(row.get("timeout_seconds", 30)),
            extra_headers=dict(row.get("extra_headers", {})),
        )

    model_to_provider = {model: p.name for p in providers.values() for model in p.models}

    aliases: dict[str, AliasConfig] = {}
    auto_tiers: dict[str, str] = {}
    for name, row in _without_comments(raw["model_aliases"]).items():
        if name == AUTO_ALIAS:
            auto_tiers = dict(row["route_by_difficulty"])
            continue
        alias = AliasConfig(alias=name, primary=row["primary"], fallbacks=tuple(row.get("fallbacks", [])))
        if alias.primary not in model_to_provider:
            # e.g. real-fast while OPENROUTER_API_KEY is unset: hide the alias rather
            # than silently serving it from a fallback the caller did not ask for.
            log.info("Alias %s disabled (primary model %s has no enabled provider)", name, alias.primary)
            continue
        served = [m for m in alias.chain if m in model_to_provider]
        # Keep only models an enabled provider serves, preserving order.
        aliases[name] = AliasConfig(alias=name, primary=served[0], fallbacks=tuple(served[1:]))

    catalog = Catalog(
        providers=providers,
        aliases=aliases,
        auto_tiers=auto_tiers,
        prices=prices,
        model_to_provider=model_to_provider,
        retry=RetryPolicy(**_without_comments(raw.get("retry", {}))),
        circuit_breaker=CircuitBreakerPolicy(**_without_comments(raw.get("circuit_breaker", {}))),
        degradation=DegradationPolicy(**_without_comments(raw.get("degradation", {}))),
        cache=CachePolicy(**_without_comments(raw.get("semantic_cache", {}))),
        budget_guard=BudgetGuardPolicy(**_without_comments(raw.get("budget_guard", {}))),
    )
    _validate(catalog)
    return catalog


def _validate(catalog: Catalog) -> None:
    problems = []
    if len(catalog.providers) < 1:
        problems.append("at least one provider must be enabled")
    for model in catalog.model_to_provider:
        if model not in catalog.prices:
            problems.append(f"model {model!r} is served by a provider but has no price")
    for tier_alias in catalog.auto_tiers.values():
        if tier_alias not in catalog.aliases:
            problems.append(f"auto tier points at unknown alias {tier_alias!r}")
    for source, target in catalog.budget_guard.downgrade.items():
        if source in catalog.aliases and target not in catalog.aliases:
            problems.append(f"budget_guard downgrades {source!r} to unknown alias {target!r}")
    if problems:
        raise CatalogError("Invalid gateway configuration: " + "; ".join(problems))

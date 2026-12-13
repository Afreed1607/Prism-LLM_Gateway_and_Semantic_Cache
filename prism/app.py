"""Composition root: builds every component once and wires them together.

Reading this file top to bottom shows the whole system:

    Settings -> Catalog (providers, aliases, prices) -> Database + repositories
             -> KeyStore, RateLimiter, HealthTracker, FailoverExecutor,
                DifficultyClassifier, SemanticCache -> ChatService -> HTTP routes

Nothing else in the code base constructs these objects, so swapping an
implementation (a fake provider in tests, PostgreSQL instead of SQLite, a
remote embedder) happens here and only here.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from prism.api import admin, chat
from prism.api.middleware import AccessLogMiddleware
from prism.catalog import Catalog, load_catalog, load_tenant_seeds
from prism.core.auth import KeyStore
from prism.core.chat_service import ChatService
from prism.core.difficulty import DifficultyClassifier, HeuristicClassifier, HybridClassifier
from prism.core.embeddings import Embedder, LocalConceptEmbedder, RemoteEmbedder
from prism.core.health import HealthTracker
from prism.core.rate_limiter import SlidingWindowRateLimiter
from prism.core.routing import FailoverExecutor, ModelResolver
from prism.core.semantic_cache import SemanticCache
from prism.errors import GatewayError
from prism.providers.base import ProviderAdapter
from prism.providers.http import httpx
from prism.providers.openai_compatible import OpenAICompatibleProvider
from prism.settings import PROJECT_ROOT, Settings
from prism.storage.database import Database
from prism.storage.repositories import CacheRepository, TenantRepository, UsageRepository

log = logging.getLogger(__name__)


@dataclass
class Container:
    settings: Settings
    catalog: Catalog
    db: Database
    http_client: httpx.AsyncClient
    keys: KeyStore
    usage_repo: UsageRepository
    health: HealthTracker
    classifier: DifficultyClassifier
    semantic_cache: SemanticCache
    chat_service: ChatService

    async def aclose(self) -> None:
        await self.chat_service.drain()
        await self.http_client.aclose()
        self.db.close()


async def build_container(settings: Settings, providers: dict[str, ProviderAdapter] | None = None) -> Container:
    """Build the object graph. ``providers`` lets tests inject fake adapters."""
    catalog = load_catalog(settings.gateway_config_path, settings.pricing_paths)

    db = Database(settings.database_path)
    tenant_repo, usage_repo, cache_repo = TenantRepository(db), UsageRepository(db), CacheRepository(db)
    inserted = await tenant_repo.seed(load_tenant_seeds(settings.seed_keys_path))
    keys = KeyStore(tenant_repo)
    await keys.reload()

    http_client = httpx.AsyncClient(limits=httpx.Limits(max_connections=500, max_keepalive_connections=100))
    if providers is None:
        providers = {name: OpenAICompatibleProvider(cfg, http_client) for name, cfg in catalog.providers.items()}

    health = HealthTracker(catalog.circuit_breaker, catalog.degradation)
    executor = FailoverExecutor(catalog, providers, health)
    classifier = _build_classifier(settings, providers)
    semantic_cache = SemanticCache(cache_repo, _build_embedder(settings, http_client), catalog.cache)
    warmed = await semantic_cache.warm()

    chat_service = ChatService(
        catalog=catalog, keys=keys, limiter=SlidingWindowRateLimiter(), usage=usage_repo,
        resolver=ModelResolver(catalog), executor=executor, classifier=classifier, cache=semantic_cache,
    )
    log.info(
        "Prism ready: providers=%s aliases=%s tenants=%d (new %d) cache_entries=%d router=%s embedder=%s",
        list(catalog.providers), ["auto", *catalog.aliases], len(keys.all()), inserted, warmed,
        getattr(classifier, "method", "?"), semantic_cache.embedder_id,
    )
    return Container(settings, catalog, db, http_client, keys, usage_repo, health, classifier, semantic_cache,
                     chat_service)


def _build_classifier(settings: Settings, providers: dict[str, ProviderAdapter]) -> DifficultyClassifier:
    heuristic = HeuristicClassifier()
    if settings.router_strategy != "hybrid":
        return heuristic
    judge = providers.get("openrouter")
    if judge is None:
        log.warning("PRISM_ROUTER_STRATEGY=hybrid needs the openrouter provider (OPENROUTER_API_KEY); using heuristic")
        return heuristic
    return HybridClassifier(heuristic, judge, settings.router_llm_model)


def _build_embedder(settings: Settings, client: httpx.AsyncClient) -> Embedder:
    if settings.embedder == "remote":
        if not settings.embeddings_api_key:
            log.warning("PRISM_EMBEDDER=remote but no embeddings API key is set; using the local embedder")
        else:
            return RemoteEmbedder(client, settings.embeddings_base_url, settings.embeddings_api_key,
                                  settings.embeddings_model)
    return LocalConceptEmbedder()


# ----------------------------------------------------------------------------- HTTP app


async def _gateway_error(request: Request, exc: GatewayError) -> JSONResponse:
    return JSONResponse(exc.to_body(), status_code=exc.status_code, headers=exc.headers)


async def _healthz(request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok"})


async def _root(request: Request) -> RedirectResponse:
    return RedirectResponse("/console/")


def create_app(settings: Settings | None = None, providers: dict[str, ProviderAdapter] | None = None) -> Starlette:
    settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app: Starlette):
        app.state.container = await build_container(settings, providers)
        try:
            yield
        finally:
            await app.state.container.aclose()

    routes = [
        Route("/v1/chat/completions", chat.chat_completions, methods=["POST"]),
        Route("/v1/models", chat.list_models, methods=["GET"]),
        Route("/admin/usage", admin.usage, methods=["GET"]),
        Route("/admin/logs", admin.logs, methods=["GET"]),
        Route("/admin/cache/stats", admin.cache_stats, methods=["GET"]),
        Route("/admin/providers/health", admin.providers_health, methods=["GET"]),
        Route("/admin/tenants", admin.tenants, methods=["GET"]),
        Route("/admin/routing/classify", admin.classify, methods=["POST"]),
        Route("/healthz", _healthz, methods=["GET"]),
        Route("/", _root, methods=["GET"]),
        Mount("/console", StaticFiles(directory=PROJECT_ROOT / "prism" / "console", html=True), name="console"),
    ]
    app = Starlette(routes=routes, lifespan=lifespan, exception_handlers={GatewayError: _gateway_error})
    app.add_middleware(AccessLogMiddleware)
    return app

"""Admin plane: usage, request logs, cache stats, provider health, routing preview.

All routes require ``Authorization: Bearer <PRISM_ADMIN_TOKEN>`` (or the
``X-Admin-Token`` header). Provider API keys are never part of any response.
"""

from __future__ import annotations

import hmac
import time
from datetime import UTC, date, datetime, timedelta
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from prism.core.metering import nanos_to_usd
from prism.errors import AdminUnauthorized, InvalidRequest

MAX_LOG_LIMIT = 500


def _container(request: Request):
    return request.app.state.container


def require_admin(request: Request) -> None:
    expected = _container(request).settings.admin_token
    header = request.headers.get("authorization", "")
    supplied = header[7:].strip() if header.lower().startswith("bearer ") else request.headers.get("x-admin-token", "")
    if not supplied or not hmac.compare_digest(supplied, expected):
        raise AdminUnauthorized("Admin token missing or invalid.")


def _parse_bound(value: str | None, default: float, end_of_day: bool) -> float:
    """Accept YYYY-MM-DD (a `to` date is inclusive) or a full ISO-8601 timestamp."""
    if not value:
        return default
    try:
        if len(value) == 10:
            day = date.fromisoformat(value) + (timedelta(days=1) if end_of_day else timedelta())
            return datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp()
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)).timestamp()
    except ValueError:
        raise InvalidRequest(f"Invalid date '{value}'. Use YYYY-MM-DD or ISO-8601.") from None


def _window(request: Request) -> tuple[float, float, str, str]:
    now = datetime.now(UTC)
    month_start = datetime(now.year, now.month, 1, tzinfo=UTC).timestamp()
    from_ts = _parse_bound(request.query_params.get("from"), month_start, end_of_day=False)
    to_ts = _parse_bound(request.query_params.get("to"), time.time() + 1, end_of_day=True)
    fmt = lambda ts: datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds")  # noqa: E731
    return (
        from_ts,
        to_ts,
        request.query_params.get("from") or fmt(from_ts),
        request.query_params.get("to") or fmt(to_ts),
    )


def _key_hash_param(request: Request) -> tuple[str | None, str | None]:
    """Resolve ?key=<virtual key> to its hash. Returns (raw_key, key_hash)."""
    raw = request.query_params.get("key")
    if not raw:
        return None, None
    tenant = _container(request).keys.find(raw)
    if tenant is None:
        raise InvalidRequest("Unknown virtual key.")
    return raw, tenant.key_hash


def _usage_row(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "key_hint": row["key_hint"],
        "team": row["team"],
        "requests": row["requests"] or 0,
        "rejected": row["rejected"] or 0,
        "upstream_errors": row["upstream_errors"] or 0,
        "prompt_tokens": row["prompt_tokens"] or 0,
        "completion_tokens": row["completion_tokens"] or 0,
        "cost_usd": round(nanos_to_usd(row["cost_nanos"] or 0), 9),
        "saved_usd": round(nanos_to_usd(row["saved_nanos"] or 0), 9),
        "cache_hits": row["cache_hits"] or 0,
        "fallbacks": row["fallbacks"] or 0,
        "downgrades": row["downgrades"] or 0,
    }


# ----------------------------------------------------------------------------- routes


async def usage(request: Request) -> Response:
    require_admin(request)
    raw_key, key_hash = _key_hash_param(request)
    from_ts, to_ts, from_label, to_label = _window(request)
    rows = await _container(request).usage_repo.summary(key_hash, from_ts, to_ts)

    if raw_key:  # single-key shape from docs/capstone/API_CONTRACT.md
        empty = {"key_hint": None, "team": None, "requests": 0, "rejected": 0, "upstream_errors": 0,
                 "prompt_tokens": 0, "completion_tokens": 0, "cost_nanos": 0, "saved_nanos": 0, "cache_hits": 0,
                 "fallbacks": 0, "downgrades": 0}
        return JSONResponse(
            {"key": raw_key, "from": from_label, "to": to_label, **_usage_row(rows[0] if rows else empty)}
        )
    return JSONResponse({"from": from_label, "to": to_label, "keys": [_usage_row(r) for r in rows]})


async def logs(request: Request) -> Response:
    require_admin(request)
    _, key_hash = _key_hash_param(request)
    try:
        limit = max(1, min(int(request.query_params.get("limit", "50")), MAX_LOG_LIMIT))
    except ValueError:
        raise InvalidRequest("limit must be an integer.") from None
    rows = await _container(request).usage_repo.recent_logs(key_hash, limit, request.query_params.get("status"))
    entries = []
    for row in rows:
        row.pop("key_hash", None)  # internal identifier; key_hint is the display form
        row["virtual_key"] = row.pop("key_hint")
        row["cost_usd"] = round(nanos_to_usd(row.pop("cost_nanos")), 9)
        row["saved_usd"] = round(nanos_to_usd(row.pop("saved_nanos")), 9)
        row["fallback"] = bool(row["fallback"])
        row["downgraded"] = bool(row["downgraded"])
        row["stream"] = bool(row["stream"])
        row["usage_estimated"] = bool(row["usage_estimated"])
        row.pop("created_ts", None)
        entries.append(row)
    return JSONResponse({"count": len(entries), "logs": entries})


async def cache_stats(request: Request) -> Response:
    require_admin(request)
    container = _container(request)
    from_ts, to_ts, from_label, to_label = _window(request)
    rows = await container.usage_repo.cache_stats(from_ts, to_ts)
    entries = container.semantic_cache.entry_counts()
    tenants = {t.key_hash: t for t in container.keys.all()}

    per_key, total_hits, total_misses = [], 0, 0
    for row in rows:
        hits, misses = row["hits"] or 0, row["misses"] or 0
        tenant = tenants.get(row["key_hash"])
        total_hits, total_misses = total_hits + hits, total_misses + misses
        per_key.append({
            "key_hint": row["key_hint"], "team": row["team"],
            "cache_enabled": bool(tenant and tenant.cache_enabled),
            "similarity_threshold": tenant.cache_threshold if tenant else None,
            "hits": hits, "misses": misses, "bypassed": row["bypassed"] or 0,
            "hit_rate": round(hits / (hits + misses), 3) if hits + misses else 0.0,
            "entries": entries.get(row["key_hash"], 0),
        })
    lookups = total_hits + total_misses
    return JSONResponse({
        "from": from_label, "to": to_label, "embedder": container.semantic_cache.embedder_id,
        "hits": total_hits, "misses": total_misses,
        "hit_rate": round(total_hits / lookups, 3) if lookups else 0.0,
        "entries": sum(entries.values()), "per_key": per_key,
    })


async def providers_health(request: Request) -> Response:
    require_admin(request)
    container = _container(request)
    return JSONResponse({"providers": container.health.snapshot(list(container.catalog.providers))})


async def tenants(request: Request) -> Response:
    """Keys with limits and month-to-date spend (for the console). Never returns full keys."""
    require_admin(request)
    container = _container(request)
    from_ts, to_ts, _, _ = _window(request)
    spend = {r["key_hash"]: r for r in await container.usage_repo.summary(None, from_ts, to_ts)}
    out = []
    for t in container.keys.all():
        spent = (spend.get(t.key_hash) or {}).get("cost_nanos") or 0
        out.append({
            "key_hint": t.key_hint, "team": t.team, "status": t.status,
            "monthly_budget_usd": nanos_to_usd(t.monthly_budget_nanos),
            "spent_this_month_usd": round(nanos_to_usd(spent), 9),
            "budget_used_pct": round(100 * spent / t.monthly_budget_nanos, 1) if t.monthly_budget_nanos else None,
            "requests_per_minute": t.requests_per_minute, "model_allowlist": list(t.model_allowlist),
            "cache_enabled": t.cache_enabled, "cache_threshold": t.cache_threshold,
        })
    return JSONResponse({"tenants": out})


async def classify(request: Request) -> Response:
    """Preview the ``auto`` router's decision for a prompt without calling a provider."""
    require_admin(request)
    container = _container(request)
    try:
        prompt = (await request.json())["prompt"]
    except Exception:
        raise InvalidRequest('Body must be JSON: {"prompt": "..."}') from None
    decision = await container.classifier.classify(str(prompt))
    return JSONResponse({"tier": decision.tier, "alias": container.catalog.auto_tiers.get(decision.tier),
                         "score": decision.score, "method": decision.method, "reason": decision.reason})

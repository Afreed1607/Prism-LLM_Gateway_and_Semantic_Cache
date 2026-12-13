# Prism: LLM gateway with smart routing and semantic cache

Prism sits between your applications and LLM providers. Callers send OpenAI-compatible requests with a **virtual key**. Prism authenticates them, enforces per-team **rate limits and budgets**, picks a model (including an **`auto` mode that judges prompt difficulty**), answers repeats from a **per-tenant semantic cache**, **retries and fails over** across providers, **streams** tokens through without buffering, and **meters** every token and dollar.

```
app ──Bearer prism-sk-…──► Prism ──► alpha (mock / any OpenAI-compatible API)
                            │  └───► beta  (mock)
                            │  └···► OpenRouter (optional, real models)
                            └──► SQLite: keys · request logs · usage · cache
```

| Requirement (problem statement) | Where it lives | Proof |
|---|---|---|
| Unified OpenAI-compatible API, ≥2 providers, `x-prism-*` headers | `prism/api/chat.py`, `prism/core/chat_service.py` | smoke test 17/17 |
| Streaming pass-through, `[DONE]`, usage recorded | `ChatService._relay_stream` | smoke test, `test_api.py` |
| Virtual keys, allowlist, RPM limit, monthly budget, distinct errors | `core/auth.py`, `core/rate_limiter.py`, `ChatService` | load test: 0 over-admission |
| Aliases, retries with backoff, failover, timeouts | `core/routing.py`, `core/health.py` | failure drill |
| `auto` smart routing that beats length-only, one-command eval | `core/difficulty.py`, `scripts/routing_eval.py` | 20/20 (length-only: 75%) |
| Semantic cache scoped per key | `core/semantic_cache.py`, `core/embeddings.py` | smoke test pair A, isolation tests |
| Cost metering, request logs, usage API | `core/metering.py`, `storage/`, `api/admin.py` | usage API = client totals exactly |
| Ops console | `prism/console/index.html` → `/console/` | screenshot in report |
| Automated tests | `tests/` | 86 tests, ~1 s |

Results: **[VERIFICATION_REPORT.md](VERIFICATION_REPORT.md)**. Design: **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)**. Original brief: [docs/capstone/](docs/capstone/).

---

## Quick start

### Option A: local Python (3.11+)

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env               # optional; defaults work for the mock setup

make up                            # 2 mock providers + gateway in the background
make smoke                         # provided smoke test
open http://localhost:8080/console/   # admin token: prism-admin-dev-token
make down
```

`make up` is `scripts/dev_up.sh start`. To run pieces by hand:

```bash
python3 scripts/mock_provider.py --port 9001 --name alpha
python3 scripts/mock_provider.py --port 9002 --name beta
python3 -m prism                   # gateway on :8080
```

### Option B: Docker

```bash
docker compose up --build          # gateway :8080, alpha :9001, beta :9002
```

### Verify everything with one command

```bash
make verify     # tests → routing eval → fresh stack → smoke → load + reconciliation
                # → budget edge → cache/failover/latency drills; outputs saved in reports/
```

| Command | What it does |
|---|---|
| `make test` | 86 unit + integration tests (fake providers, no network) |
| `make eval` | Routing eval over `data/routing_eval.jsonl` → `reports/routing_eval.json` |
| `make smoke` / `make load` | The provided scripts against a running gateway |
| `python3 scripts/drills.py failover` | Live down / slow / flaky / restore drill on alpha |

---

## Demo walkthrough

Seed keys come from `data/seed_keys.json`:

| Key | Team | Models | RPM | Budget | Cache |
|---|---|---|---|---|---|
| `prism-sk-search-1a2b3c` | search | fast | 60 | $50 | on, 0.92 |
| `prism-sk-research-4d5e6f` | research | fast, smart, auto | 300 | $500 | off |
| `prism-sk-free-7g8h9i` | free-tier | fast | 10 | $5 | on, 0.85 |
| `prism-sk-budget-demo-0j1k2l` | budget-demo | fast | 60 | $0.00001 | off |

```bash
chat() {  # chat <key> <model> <prompt> [extra json]
  curl -s -i http://localhost:8080/v1/chat/completions \
    -H "Authorization: Bearer $1" -H "Content-Type: application/json" \
    -d "{\"model\":\"$2\",\"messages\":[{\"role\":\"user\",\"content\":\"$3\"}]$4}"
}
```

**1. Traffic and cache**
```bash
chat prism-sk-search-1a2b3c fast "How do I reset my password on the dashboard?"        # x-prism-cache: miss, cost > 0
chat prism-sk-search-1a2b3c fast "What are the steps to reset my dashboard password?"  # x-prism-cache: hit, cost 0
chat prism-sk-search-1a2b3c fast "How do I reset my two-factor authentication on the dashboard?"  # miss: different intent
chat prism-sk-search-1a2b3c fast "Explain how server-sent events work." ',"stream":true'    # tokens arrive progressively
```

**2. Limits and budgets**
```bash
for i in $(seq 1 12); do chat prism-sk-free-7g8h9i fast "burst $i" | head -1; done   # 10× 200, then 429
chat prism-sk-budget-demo-0j1k2l fast "hello"     # 200
chat prism-sk-budget-demo-0j1k2l fast "hello"     # 402 budget_exceeded
```

**3. Smart routing**
```bash
chat prism-sk-research-4d5e6f auto "Prove that the square root of 2 is irrational."   # → alpha-large
make eval                                                                              # 20/20 with reasons
curl -s "localhost:8080/admin/logs?key=prism-sk-research-4d5e6f&limit=1" \
  -H "Authorization: Bearer prism-admin-dev-token"                                     # route_reason
```

**4. Provider failure**
```bash
curl -s -X POST localhost:9001/admin/config -d '{"mode":"down"}'            # next fast → beta, x-prism-fallback: true
curl -s -X POST localhost:9001/admin/config -d '{"mode":"ok","latency_ms":3000}'  # 2 s timeout → beta, no hang
curl -s -X POST localhost:9001/admin/config -d '{"latency_ms":0,"fail_rate":0.3}' # retries absorb errors
curl -s -X POST localhost:9001/admin/config -d '{"mode":"ok","fail_rate":0}'      # back to alpha within 5 s
```

---

## API

### Data plane

`POST /v1/chat/completions`: OpenAI-compatible. Auth: `Authorization: Bearer <virtual-key>`. Any extra OpenAI fields (temperature, max_tokens, tools, …) are forwarded upstream unchanged.

`model` accepts an alias (`fast`, `smart`, `auto`) or a concrete model (`alpha-small`, …), provided the key's allowlist contains that exact name.

Response headers:

| Header | Meaning |
|---|---|
| `x-prism-provider` | `provider/model` that served it, `cache` for a cache hit, `none` for a rejection |
| `x-prism-cache` | `hit` or `miss` |
| `x-prism-fallback` | `true` when a fallback (not the primary) served it |
| `x-prism-cost-usd` | Exact cost, e.g. `0.0000135`; `0` for hits and rejections. On streams it is `pending`; the final value arrives as an SSE comment just before `data: [DONE]` (`: x-prism-cost-usd=0.0000124 x-prism-saved-usd=0`), which OpenAI clients ignore |
| `x-prism-saved-usd` | Savings ledger: money Prism avoided spending on this request (see below). `pending` on streams |
| `x-prism-downgraded` | `true` when the budget guard served a cheaper alias than the one requested |
| `x-prism-cache-similarity` | Similarity of the matched entry (hit) or the closest entry (miss) |
| `x-ratelimit-limit-requests` / `x-ratelimit-remaining-requests` | Rate-limit state for the key |
| `x-request-id` | Matches `request_id` in the request log |
| `Retry-After` | On 429 |

Send `Cache-Control: no-cache` to skip the cache for one request.

Errors are OpenAI-shaped: `{"error": {"message", "type", "code"}}`.

| Case | HTTP | `type` |
|---|---|---|
| Malformed body / empty messages | 400 | `invalid_request_error` |
| Missing or unknown virtual key | 401 | `authentication_error` |
| Monthly budget exhausted | 402 | `budget_exceeded` |
| Model not on the key's allowlist | 403 | `model_not_allowed` |
| Unknown model or alias | 404 | `not_found_error` |
| Rate limit exceeded | 429 | `rate_limit_exceeded` |
| All providers failed | 502 | `upstream_error` |

Budget uses 402 rather than 429 so a client can tell "slow down" from "out of money" by status alone.

`GET /v1/models`: aliases and models a caller can request.

### Admin plane

Auth: `Authorization: Bearer $PRISM_ADMIN_TOKEN` (or `X-Admin-Token`). Dates accept `YYYY-MM-DD` (a `to` date is inclusive) or ISO-8601; the default window is the current month.

| Route | Returns |
|---|---|
| `GET /admin/usage?key=&from=&to=` | With `key`: the contract's single-key shape (requests, tokens, cost_usd, cache_hits, plus rejected/fallbacks). Without: every key. |
| `GET /admin/logs?key=&limit=&status=` | Request log, newest first (max 500). Every field from `DATA_MODEL.md`, plus `usage_estimated`, `upstream_latency_ms`, `stream`, `error`. |
| `GET /admin/cache/stats?from=&to=` | Hits, misses, hit rate overall and per key; live entry counts; embedder in use. |
| `GET /admin/providers/health` | Per provider: status, circuit state, error rate, p95 latency over 60 s. |
| `GET /admin/tenants` | Keys (hints only), limits, budget and month-to-date spend. |
| `POST /admin/routing/classify` `{"prompt": "…"}` | The `auto` router's decision without calling a provider. |
| `GET /healthz` | Liveness. |
| `GET /console/` | Ops console. |

---

## Configuration

| File | Purpose |
|---|---|
| `config/gateway.json` | Providers (URL, `${ENV}` key, models, timeout), aliases + fallback chains, retry, circuit breaker, cache TTL/cap. Names match `data/gateway_config.sample.json`. |
| `data/model_pricing.json` | Mock model prices (source of truth, unchanged). |
| `config/model_pricing.real.json` | Prices for optional real models, merged at startup. |
| `data/seed_keys.json` | Seed tenants, inserted on first start (existing rows are never overwritten). |

Environment variables are documented in [`.env.example`](.env.example). The important ones:

| Variable | Default | Notes |
|---|---|---|
| `PRISM_ADMIN_TOKEN` | `prism-admin-dev-token` | **Change outside local dev.** |
| `PRISM_DB_PATH` | `var/prism.db` | SQLite file (WAL mode). |
| `PRISM_ALPHA_URL` / `PRISM_BETA_URL` | `http://localhost:900{1,2}/v1` | Mock provider locations. |
| `OPENROUTER_API_KEY` | unset | Enables the `openrouter` provider and the `real-fast` / `real-smart` aliases. |
| `PRISM_ROUTER_STRATEGY` | `heuristic` | `hybrid` = heuristic plus LLM judge for borderline prompts (needs OpenRouter). |
| `PRISM_EMBEDDER` | `local` | `remote` = OpenAI-compatible `/embeddings` API for the cache. |

### Using a real provider (OpenRouter)

1. Put the key in `.env`: `OPENROUTER_API_KEY=sk-or-...` (optionally pick models with `OPENROUTER_FAST_MODEL` / `OPENROUTER_SMART_MODEL`, and add their prices to `config/model_pricing.real.json`).
2. Give a key access: add `"real-fast"` and/or `"real-smart"` to its `model_allowlist` in `data/seed_keys.json`, then delete `var/prism.db` so the seed is re-applied (seeding never overwrites existing rows).
3. `make up`, then `chat prism-sk-research-4d5e6f real-fast "hello"`. The response header shows `openrouter/openai/gpt-4o-mini`; if OpenRouter fails, `alpha-small` serves it as the fallback.

Optional extras with the same key: `PRISM_ROUTER_STRATEGY=hybrid` (LLM judge for borderline `auto` prompts) and `PRISM_EMBEDDER=remote` (real embeddings for the cache).

The mocks stay the default for `fast`/`smart` so tests, load tests and failover drills remain free and deterministic. The real provider is added beside them, not instead of them.

---

## Project layout

```
prism/
  app.py                 composition root: builds and wires everything (start reading here)
  settings.py            environment variables
  catalog.py             loads + validates providers, aliases, prices, seed keys
  models.py              request schema, Tenant, RequestLogEntry
  errors.py              every rejection type → HTTP status + OpenAI error shape
  api/                   HTTP only: chat.py (data plane), admin.py, middleware.py
  core/
    chat_service.py      the request pipeline (steps 1-10)
    auth.py              virtual-key lookup
    rate_limiter.py      race-safe sliding window
    metering.py          cost in integer nano-dollars
    routing.py           alias resolution + retry/failover executor
    health.py            circuit breaker + provider health report
    difficulty.py        auto router: heuristic, length baseline, hybrid LLM judge
    embeddings.py        local concept embedder, remote embedder
    semantic_cache.py    per-tenant semantic cache
  providers/             ProviderAdapter contract + OpenAI-compatible HTTP adapter
  storage/               SQLite schema, connection, repositories (the only SQL)
  console/index.html     ops console
scripts/                 provided scripts + routing_eval.py, drills.py, dev_up.sh, verify.sh
tests/                   pytest suite with fake providers
config/  data/  docs/
```

---

## Beyond the brief: savings ledger and budget soft landing

Two small features that make the gateway's AI decisions visible and kinder to teams. Both are on by default and covered by `tests/test_ledger.py`.

**Savings ledger: "what did Prism save us?"** Every gateway either reports spend or nothing. Prism also records, per request, the money it *avoided* spending, and why:

| Saved because | Amount recorded |
|---|---|
| Semantic cache hit | What the cached answer cost when it was first generated |
| `auto` routed to `fast` | Same tokens priced at the strong tier's primary model, minus what was paid |
| Budget guard downgraded the request | Same tokens priced at the requested alias's primary model, minus what was paid |

Choosing a model directly (`fast`, `smart`, `alpha-small`) records 0, since Prism made no decision. The value comes back as `x-prism-saved-usd`, is stored in the request log (`saved_usd`), summed by `GET /admin/usage` (`saved_usd`) and shown as **Saved by Prism** in the console. It uses the same integer nano-dollar maths as cost, so it reconciles exactly. It turns the router and the cache from claims into a number a team lead can read.

**Budget soft landing.** A hard budget is a cliff: a team works normally until a 402 stops everything. Once a key has spent 80% of its monthly budget, Prism serves requests for `smart` (and `auto` prompts classified as complex) with `fast` instead. It marks the response `x-prism-downgraded: true` and writes the reason to the log (`budget guard: 90% of monthly budget spent, smart -> fast`). The remaining budget lasts many times longer, and the 402 still applies at 100%. Rules:

- Configured in `config/gateway.json` under `budget_guard` (`downgrade_at_fraction`, and a `downgrade` map such as `smart -> fast`, `real-smart -> real-fast`). Set the fraction to `1` to turn it off.
- An explicitly requested alias is only downgraded to an alias on the key's allowlist.
- Downgraded answers are **not cached**, because they would be stored under `smart` and keep serving the cheaper model after the budget resets.

## Design decisions (summary)

Full reasoning is in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

- **Python + Starlette + SQLite.** Async I/O suits a streaming proxy. SQLite in WAL mode gives persistence with zero infrastructure. Storage is isolated behind repositories, so moving to PostgreSQL touches one package.
- **Failures are classified once** (retry / failover / fatal) at the provider edge, so routing policy never inspects status codes.
- **Money is integer nano-dollars**, written in the same transaction as the log row, so headers, logs and the usage API reconcile exactly.
- **Cache key** = tenant + requested model + exact hash of conversation history + exact numbers/IDs + semantic similarity of the last user message.
- **Mid-stream failures are surfaced**, never spliced across providers.
- **The `auto` router reads the instruction, not the length.** An LLM judge is used only for borderline prompts.

## Known limitations

- **Single instance.** Rate-limit and circuit-breaker state is in memory; see "Scaling out" in the architecture doc for the Redis/PostgreSQL path.
- **Local embedder is lexical.** It catches paraphrases that share vocabulary or a mapped concept (pair A), not ones with no shared words (pair B, similarity 0.71). Set `PRISM_EMBEDDER=remote` for true semantic matching.
- **Heuristic router** scores 20/20 on the provided set but 14/16 on a held-out set; judgement-type prompts need `PRISM_ROUTER_STRATEGY=hybrid`.
- **Budget overshoot:** concurrent requests and in-flight streams admitted while budget remained can exceed it by their own cost (documented policy). The budget guard makes this rarer in practice, since spend slows down after 80%.
- **Savings are a counterfactual.** Routing savings assume the alternative was the strong tier; they show the value of routing, not a guaranteed bill difference.
- **`tokens_per_minute`** from the seed data is loaded but not enforced (Good To Have).
- **Key management API** (create, rotate, disable keys) is not implemented; keys come from the seed file.
- **Usage estimation:** if a provider omits usage, tokens are estimated (~4 chars/token) and flagged in the log.
#   P r i s m - L L M _ G a t e w a y _ a n d _ S e m a n t i c _ C a c h e  
 
# Prism architecture

This document explains how Prism is put together and why. For setup and usage see the [README](../README.md); for measured results see [VERIFICATION_REPORT.md](../VERIFICATION_REPORT.md).

## 1. The big picture

```mermaid
flowchart LR
    C[Application<br/>virtual key] -->|POST /v1/chat/completions| API[HTTP layer<br/>prism/api]
    API --> SVC[ChatService<br/>pipeline]
    SVC --> AUTH[KeyStore]
    SVC --> RL[Rate limiter]
    SVC --> BUD[Budget check]
    SVC --> CACHE[Semantic cache]
    SVC --> ROUTER[Difficulty classifier]
    SVC --> EXEC[Failover executor]
    EXEC --> HEALTH[Health tracker /<br/>circuit breaker]
    EXEC --> PA[Provider adapter: alpha]
    EXEC --> PB[Provider adapter: beta]
    EXEC -.optional.-> PO[Provider adapter: OpenRouter]
    SVC --> DB[(SQLite<br/>keys, logs, usage, cache)]
    OPS[Ops console /<br/>admin API] --> DB
```

One process, layered top to bottom:

| Layer | Package | Responsibility | Knows about HTTP? |
|---|---|---|---|
| HTTP | `prism/api` | Parse request, call the service, render JSON/SSE. Admin routes. | Yes |
| Pipeline | `prism/core/chat_service.py` | The ordered request pipeline (below). | No |
| Domain services | `prism/core/*` | Auth, rate limiting, metering, routing, failover, health, classification, cache. Each is small, single-purpose and unit-tested. | No |
| Providers | `prism/providers` | `ProviderAdapter` contract + OpenAI-compatible HTTP adapter. | Upstream only |
| Storage | `prism/storage` | SQLite connection + repositories. The only code that writes SQL. | No |
| Composition | `prism/app.py` | Builds every object once and wires them. The only place implementations are chosen. | — |

Rule of thumb for a new contributor: **business rules live in `prism/core`, I/O lives at the edges, and `app.py` is the table of contents.**

## 2. Request pipeline

Every data-plane request runs these steps in order (`ChatService.handle`). Cheap checks come first, so an invalid or over-limit request never costs an embedding or an upstream call.

| # | Step | Rejects with |
|---|---|---|
| 1 | Authenticate virtual key (SHA-256 lookup in memory) | 401 `authentication_error` |
| 2 | Validate OpenAI body (pydantic; unknown fields kept and forwarded) | 400 `invalid_request_error` |
| 3 | Model exists? / on the key's allowlist? | 404 `not_found_error` / 403 `model_not_allowed` |
| 4 | Rate limit (atomic sliding window) | 429 `rate_limit_exceeded` + `Retry-After` |
| 5 | Budget (month-to-date spend < monthly budget) | 402 `budget_exceeded` |
| 6 | Semantic cache lookup → on hit, serve at $0 | — |
| 7 | Route: alias → provider chain; `auto` is classified first | — |
| 8 | Upstream call with timeout, retries, failover | 502 `upstream_error` |
| 9 | Meter cost from provider-reported usage | — |
| 10 | Write one request-log row (+ usage roll-up), respond with `x-prism-*` headers | — |

Every exit path, including every rejection, writes exactly one request-log entry.

**Order decisions worth knowing**
- A request rejected for budget still used a rate-limit slot (step 4 runs before 5). This is intentional: the limiter protects the gateway, so it counts every attempt that reached it.
- The cache runs before classification, so a cache hit on `auto` traffic never pays for an LLM-judge call.
- Budget is checked before the cache: an exhausted key gets a clear `budget_exceeded` even for a prompt that happens to be cached. This is simpler to reason about, at the cost of refusing a few free answers.

## 3. Streaming

```
client ──► gateway ──► upstream
           │  open stream (failover allowed until the upstream says 200)
           │  send headers: x-prism-provider / cache / fallback
           │  for each upstream `data:` line → forward immediately (no buffering)
           │  watch chunks in passing: usage (final chunk), finish_reason, text
           │  data: [DONE]
           └─ background task: close upstream, meter, write log, store in cache
```

- **No buffering:** chunks are yielded to the client the moment they arrive. The access-log middleware is pure ASGI so nothing wraps the body, and `x-accel-buffering: no` tells reverse proxies not to buffer.
- **Metering:** OpenAI-compatible upstreams are asked for `stream_options.include_usage`; usage from the final chunk is metered. If a provider omits it, tokens are estimated (~4 chars/token) and the log row is flagged `usage_estimated`.
- **`x-prism-cost-usd`** is omitted on streams (unknown when headers go out), as the contract allows; the final cost is in the log and usage API.
- **Mid-stream failure:** the client receives an OpenAI-style error event and `data: [DONE]`; the log status is `stream_interrupted`. Prism never silently restarts on another provider, because that would splice two different answers.
- **Client disconnect:** bookkeeping runs in a background task, so the request is still logged and metered (`client_disconnected`).
- **Cache + streaming:** streamed answers are cached once they finish normally; a cache hit on a streaming request is replayed as SSE chunks.

## 4. Routing, retries and failover

`config/gateway.json` defines providers, the models each serves, and aliases:

```
fast  → alpha-small, then beta-small
smart → alpha-large, then beta-large
auto  → classify → fast | smart
```

`FailoverExecutor` walks the chain. Failures are classified **once**, in the provider layer, into what to do next:

| Failure | Examples | Action |
|---|---|---|
| `RETRY` | HTTP 500/502/504, connection reset | Retry the same provider with exponential backoff (200 ms, 400 ms; max 3 attempts) |
| `FAILOVER` | HTTP 503 (down), 429 (provider rate limit), timeout, connection refused, model missing, bad provider credentials | Go to the next model in the chain immediately: retrying would only add latency |
| `FATAL` | HTTP 400/422 | Stop and return 400: every provider would reject the same request |

**Timeouts:** every upstream call has one (`timeout_seconds` per provider: 2 s for the mocks, 60 s for OpenRouter). It bounds connecting and each read, so a provider that goes silent before *or during* a stream cannot hang the gateway.

**Circuit breaker** (`prism/core/health.py`): after 3 consecutive failures a provider moves to the *end* of the chain for 5 s, so a dead or slow primary stops adding its timeout to every request. It is never removed outright (it is still tried if everything else fails). After the cooldown it gets one probe; one success restores it. Result: traffic returns to the primary within one cooldown after recovery. The same tracker feeds `GET /admin/providers/health` (error rate, p95 latency, status).

`x-prism-fallback: true` means the model that served the request is not the chain's primary.

## 5. Smart routing (`auto`)

Length is a poor proxy for difficulty, so `HeuristicClassifier` scores **what the prompt asks for**:

1. **Isolate the instruction.** Quoted text is data, not the task, so it is dropped. For prompts longer than two sentences only the first and last sentences are scored; pasted context in between (logs, rosters, emails) is ignored. This is what defeats the long-but-trivial traps.
2. **Score signal groups** (each counted once): proof (+3); estimation, explicit reasoning, system design, trade-offs, algorithmic, diagnosis, multi-stage planning (+2 each); comparison, judgement, "why", "explain" (+1 each); technical depth terms (+1 each, capped at +2); transformation tasks (−2); short-output or simple-lookup phrasing (−1).
3. **Decide:** score ≥ 2 → `smart`, else `fast`. The matched signals become the logged `route_reason`, e.g. `auto -> smart [heuristic] score 4: estimation (+2); explicit reasoning requested (+2)`.

**Results:** 20/20 on `data/routing_eval.jsonl` (the best possible length-only threshold gets 75%). Because the signal list was designed while looking at that file, the test suite also measures a **held-out set of 16 prompts written separately**: 14/16 (88%). The two misses ("Should we use a monorepo or polyrepo? Recommend one and justify it" and a replication failure-mode question) need judgement that word-level rules cannot see.

**Hybrid mode** (`PRISM_ROUTER_STRATEGY=hybrid`) closes that gap without paying for an LLM call on every request: only prompts in the borderline band (score 1–2) go to an LLM judge (a cheap model via OpenRouter). The judge's prompt treats the user text as data. If the judge fails or answers garbage, the heuristic decision stands, so a provider outage never breaks routing.

Labels in the eval file are read only by `scripts/routing_eval.py`, never by routing code.

## 6. Semantic cache

A response is served from cache only if **all** of these match:

| Scope | Why |
|---|---|
| Same virtual key | A cross-tenant hit would leak one customer's data to another. |
| Same requested model/alias | A `fast` answer is not a `smart` answer. |
| Same conversation history (exact hash of every message except the last user turn, system prompt included) | Paraphrasing the latest question should hit; a different conversation never should. |
| Same "exact tokens" (anything containing a digit: numbers, IDs, versions) | "order 1234" and "order 1235" are different questions however similar the wording. (This is also why the smoke test's salted prompts never hit earlier runs.) |
| Same embedder | Vectors from different embedders are not comparable. |
| Cosine similarity of the last user message ≥ the key's `similarity_threshold` | The semantic part. |
| Entry not expired (TTL 24 h) | Freshness. |

**Not cached ("bypass"):** keys with caching disabled, `Cache-Control: no-cache`, tool calls or `n > 1`, time-sensitive prompts (current / today / latest / status of …), and responses that did not finish with `finish_reason: stop`.

**Embedder.** The default `LocalConceptEmbedder` is offline and needs no model download: it maps known phrases to shared concepts ("money back" → refund, "two-factor authentication" → 2FA, "what are the steps to" / "how do I" → how-to intent), removes stop words, stems, and hashes tokens into a 1024-dim vector (intent tokens weigh 0.5, content tokens 1.0). Measured on the sample pairs:

| Pair | Similarity | Result at 0.92 / 0.85 |
|---|---|---|
| A1 ↔ A2 (paraphrase) | 1.000 | hit / hit |
| A1 ↔ A3 (password vs 2FA reset) | 0.692 | miss / miss ✔ |
| B1 ↔ B2 (refund policy vs "money back") | 0.706 | miss / miss ✘ (soft) |

Pair B shares almost no words, which is the honest limit of a lexical substitute. `PRISM_EMBEDDER=remote` switches to any OpenAI-compatible `/embeddings` API (OpenAI, OpenRouter, Ollama) with no other code change; entries record their embedder so the two never mix.

**Storage and eviction:** entries are persisted in SQLite (they survive restarts) and mirrored in an in-memory index for lookups. Eviction is TTL plus a per-key cap (1000 entries, oldest first). A cache hit returns `usage` of zero and costs $0, which keeps the usage API consistent with what was actually spent.

**Privacy:** the cache stores the last user message and the response for up to the TTL, scoped to the key that sent them. Request logs store **no** prompt or response bodies.

## 7. Metering, budgets and rate limits

- **Cost** = `prompt_tokens × input_price + completion_tokens × output_price`, using **provider-reported** usage only (a client cannot declare its own token count). It is stored as integer **nano-dollars**, so the header, the log and the usage API all come from the same integer and reconcile exactly.
- **Usage roll-up:** `usage_monthly` (key, month) is updated with an atomic `INSERT … ON CONFLICT DO UPDATE SET cost = cost + ?` in the **same transaction** as the log insert. Logs and totals can never disagree, and two concurrent requests are always both counted.
- **Budget admission** reads one row by primary key: no log scan per request. Budgets are calendar months in UTC; a new month starts at zero automatically.
- **Overshoot policy:** a request is admitted if spend *before* it is below the budget. Requests admitted concurrently, and in-flight streams, can therefore overshoot by at most the cost of those in-flight requests. With the seed keys this means one extra request in the worst case. The alternative (reserving an estimated cost up front) would reject the budget-demo key's first request, which the spec says must succeed.
- **Rate limiting:** a sliding window of admission timestamps per key. Check-and-record is one critical section with no `await` inside, so there is no read-then-write race. The load test confirms 10 accepted out of 30 concurrent requests at a 10 rpm limit.

## 8. Security

- Virtual keys are stored as SHA-256 hashes; logs and the console show a hint (`prism-sk-sea…2b3c`).
- Provider API keys come from environment variables (`${VAR}` placeholders in config), are excluded from `repr`, and never appear in responses, logs or errors. Upstream error bodies are not forwarded to callers; callers see only "alpha returned HTTP 503". A test asserts none of the secrets appear in any admin output.
- Admin API + console require `PRISM_ADMIN_TOKEN` (constant-time comparison). The console keeps the token in `sessionStorage` only.
- The access log records method, path, status, duration and request id: never headers or bodies.
- The container runs as a non-root user.

## 9. Scaling out (beyond this capstone)

Prism is a single instance by design (the spec allows in-memory rate limiting for Must Have). To run several instances behind a load balancer:

| Concern | Today | Multi-instance |
|---|---|---|
| Rate limiter | In-memory sliding window | Redis sorted set + Lua script (same algorithm, atomic across instances) |
| Budgets/usage | SQLite atomic upsert | PostgreSQL, same upsert (or Redis `INCRBY` + periodic flush) |
| Logs | SQLite table | PostgreSQL / ClickHouse, or ship to a log pipeline |
| Cache | SQLite + in-memory index | pgvector / Redis vector index |
| Circuit breaker | Per instance | Fine per instance (each sees its own traffic), or shared in Redis |

Each row is a change inside one module (`storage/`, `core/rate_limiter.py`, `core/semantic_cache.py`) because the rest of the code only sees their interfaces.

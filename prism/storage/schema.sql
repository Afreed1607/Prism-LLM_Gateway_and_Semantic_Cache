-- Prism persistent schema (SQLite, WAL mode).
-- Money is stored as INTEGER nano-dollars (1 USD = 1,000,000,000) so sums are
-- exact and the usage API reconciles to the cent with the x-prism-cost-usd headers.

CREATE TABLE IF NOT EXISTS tenants (
    key_hash              TEXT PRIMARY KEY,        -- sha256(virtual key); plain key is never stored
    key_hint              TEXT NOT NULL,           -- display form, e.g. prism-sk-sea…2b3c
    team                  TEXT NOT NULL,
    monthly_budget_nanos  INTEGER NOT NULL,
    requests_per_minute   INTEGER NOT NULL,
    tokens_per_minute     INTEGER,
    model_allowlist       TEXT NOT NULL,           -- JSON array of aliases/models
    cache_enabled         INTEGER NOT NULL,
    cache_threshold       REAL,
    status                TEXT NOT NULL DEFAULT 'active',
    created_at            TEXT NOT NULL
);

-- One row per data-plane request, including rejections.
CREATE TABLE IF NOT EXISTS request_logs (
    request_id           TEXT PRIMARY KEY,
    key_hash             TEXT,                     -- NULL when the key was unknown
    key_hint             TEXT,
    team                 TEXT,
    requested_model      TEXT NOT NULL,
    resolved_provider    TEXT,
    resolved_model       TEXT,
    status               TEXT NOT NULL,
    prompt_tokens        INTEGER NOT NULL DEFAULT 0,
    completion_tokens    INTEGER NOT NULL DEFAULT 0,
    cost_nanos           INTEGER NOT NULL DEFAULT 0,
    saved_nanos          INTEGER NOT NULL DEFAULT 0,   -- savings ledger (cache hit or cheaper route)
    downgraded           INTEGER NOT NULL DEFAULT 0,   -- budget guard served a cheaper alias
    cache                TEXT NOT NULL,
    fallback             INTEGER NOT NULL DEFAULT 0,
    route_reason         TEXT,
    retries              INTEGER NOT NULL DEFAULT 0,
    latency_ms           INTEGER NOT NULL DEFAULT 0,
    upstream_latency_ms  INTEGER,
    stream               INTEGER NOT NULL DEFAULT 0,
    usage_estimated      INTEGER NOT NULL DEFAULT 0,
    error                TEXT,
    created_at           TEXT NOT NULL,
    created_ts           REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_logs_key_time ON request_logs (key_hash, created_ts);
CREATE INDEX IF NOT EXISTS idx_logs_time ON request_logs (created_ts);

-- Running monthly totals per key. Budget checks read one row by primary key,
-- so admission never scans the log. Updated in the same transaction as the log insert.
CREATE TABLE IF NOT EXISTS usage_monthly (
    key_hash           TEXT NOT NULL,
    month              TEXT NOT NULL,              -- 'YYYY-MM' (UTC)
    requests           INTEGER NOT NULL DEFAULT 0,
    prompt_tokens      INTEGER NOT NULL DEFAULT 0,
    completion_tokens  INTEGER NOT NULL DEFAULT 0,
    cost_nanos         INTEGER NOT NULL DEFAULT 0,
    cache_hits         INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (key_hash, month)
);

-- Semantic cache. Scoped per key (key_hash) and per requested model/alias.
CREATE TABLE IF NOT EXISTS cache_entries (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    key_hash       TEXT NOT NULL,
    model          TEXT NOT NULL,                  -- alias or model the entry was created under
    context_hash   TEXT NOT NULL,                  -- hash of every message except the last user turn
    embedder_id    TEXT NOT NULL,                  -- vectors from different embedders are never compared
    exact_tokens   TEXT NOT NULL,                  -- JSON array; numbers/IDs must match exactly
    prompt_text    TEXT NOT NULL,                  -- last user message (kept for debugging; expires with the entry)
    embedding      BLOB NOT NULL,                  -- float32 vector
    response_json  TEXT NOT NULL,                  -- stored OpenAI response body
    created_ts     REAL NOT NULL,
    expires_ts     REAL NOT NULL,
    hit_count      INTEGER NOT NULL DEFAULT 0,
    last_hit_ts    REAL
);
CREATE INDEX IF NOT EXISTS idx_cache_scope ON cache_entries (key_hash, model, context_hash);

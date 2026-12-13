"""Repositories: the only code that writes SQL.

Each repository owns one concern (tenants, request logs + usage, cache
entries). Services depend on these classes, never on SQL, so the storage engine
can change without touching business logic.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any

import numpy as np

from prism.catalog import TenantSeed
from prism.models import BILLABLE_STATUSES, RequestLogEntry, Tenant, hash_key, key_hint, utc_now_iso
from prism.storage.database import Database

NANOS_PER_USD = 1_000_000_000


def month_of(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m")


# --------------------------------------------------------------------------- tenants


class TenantRepository:
    def __init__(self, db: Database):
        self._db = db

    async def seed(self, seeds: list[TenantSeed]) -> int:
        """Insert seed tenants that do not exist yet. Existing rows are left alone,
        so restarts never reset a tenant an operator has changed."""

        def _seed(conn: sqlite3.Connection) -> int:
            inserted = 0
            for s in seeds:
                cur = conn.execute(
                    """INSERT OR IGNORE INTO tenants
                       (key_hash, key_hint, team, monthly_budget_nanos, requests_per_minute,
                        tokens_per_minute, model_allowlist, cache_enabled, cache_threshold, status, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?)""",
                    (
                        hash_key(s.virtual_key),
                        key_hint(s.virtual_key),
                        s.team,
                        int(s.monthly_budget_usd * NANOS_PER_USD),
                        s.requests_per_minute,
                        s.tokens_per_minute,
                        json.dumps(list(s.model_allowlist)),
                        int(s.cache_enabled),
                        s.cache_threshold,
                        utc_now_iso(),
                    ),
                )
                inserted += cur.rowcount
            return inserted

        return await self._db.run(_seed)

    async def list_all(self) -> list[Tenant]:
        rows = await self._db.run(lambda c: c.execute("SELECT * FROM tenants ORDER BY team").fetchall())
        return [_row_to_tenant(r) for r in rows]


def _row_to_tenant(row: sqlite3.Row) -> Tenant:
    return Tenant(
        key_hash=row["key_hash"],
        key_hint=row["key_hint"],
        team=row["team"],
        monthly_budget_nanos=row["monthly_budget_nanos"],
        requests_per_minute=row["requests_per_minute"],
        tokens_per_minute=row["tokens_per_minute"],
        model_allowlist=tuple(json.loads(row["model_allowlist"])),
        cache_enabled=bool(row["cache_enabled"]),
        cache_threshold=row["cache_threshold"],
        status=row["status"],
        created_at=row["created_at"],
    )


# --------------------------------------------------------------------------- logs + usage


class UsageRepository:
    """Request logs and the monthly usage roll-up, written together atomically."""

    def __init__(self, db: Database):
        self._db = db

    async def record(self, entry: RequestLogEntry) -> None:
        """Insert the log row and, for billable requests, bump the monthly totals —
        in one transaction, so logs and usage can never disagree."""
        row = asdict(entry)
        row["fallback"] = int(entry.fallback)
        row["stream"] = int(entry.stream)
        row["usage_estimated"] = int(entry.usage_estimated)
        row["downgraded"] = int(entry.downgraded)
        columns = ", ".join(row)
        placeholders = ", ".join(f":{k}" for k in row)

        def _record(conn: sqlite3.Connection) -> None:
            conn.execute(f"INSERT INTO request_logs ({columns}) VALUES ({placeholders})", row)
            if entry.key_hash and entry.status in BILLABLE_STATUSES:
                conn.execute(
                    """INSERT INTO usage_monthly
                         (key_hash, month, requests, prompt_tokens, completion_tokens, cost_nanos, cache_hits)
                       VALUES (?, ?, 1, ?, ?, ?, ?)
                       ON CONFLICT (key_hash, month) DO UPDATE SET
                         requests          = requests + 1,
                         prompt_tokens     = prompt_tokens + excluded.prompt_tokens,
                         completion_tokens = completion_tokens + excluded.completion_tokens,
                         cost_nanos        = cost_nanos + excluded.cost_nanos,
                         cache_hits        = cache_hits + excluded.cache_hits""",
                    (
                        entry.key_hash,
                        month_of(entry.created_ts),
                        entry.prompt_tokens,
                        entry.completion_tokens,
                        entry.cost_nanos,
                        int(entry.status == "cache_hit"),
                    ),
                )

        await self._db.run(_record)

    async def month_spend_nanos(self, key_hash: str, month: str) -> int:
        """Primary-key lookup used on every request for budget admission."""
        row = await self._db.run(
            lambda c: c.execute(
                "SELECT cost_nanos FROM usage_monthly WHERE key_hash = ? AND month = ?", (key_hash, month)
            ).fetchone()
        )
        return row["cost_nanos"] if row else 0

    async def summary(self, key_hash: str | None, from_ts: float, to_ts: float) -> list[dict[str, Any]]:
        """Totals per key over [from_ts, to_ts), computed from the request log."""
        billable = ", ".join(f"'{s}'" for s in BILLABLE_STATUSES)
        sql = f"""
            SELECT key_hash, MAX(key_hint) AS key_hint, MAX(team) AS team,
                   SUM(status IN ({billable}))                           AS requests,
                   SUM(status LIKE 'rejected_%')                         AS rejected,
                   SUM(status = 'upstream_error')                        AS upstream_errors,
                   SUM(CASE WHEN status IN ({billable}) THEN prompt_tokens ELSE 0 END)     AS prompt_tokens,
                   SUM(CASE WHEN status IN ({billable}) THEN completion_tokens ELSE 0 END) AS completion_tokens,
                   SUM(CASE WHEN status IN ({billable}) THEN cost_nanos ELSE 0 END)        AS cost_nanos,
                   SUM(CASE WHEN status IN ({billable}) THEN saved_nanos ELSE 0 END)       AS saved_nanos,
                   SUM(status = 'cache_hit')                             AS cache_hits,
                   SUM(fallback)                                         AS fallbacks,
                   SUM(downgraded)                                       AS downgrades
            FROM request_logs
            WHERE key_hash IS NOT NULL AND created_ts >= ? AND created_ts < ?
              {"AND key_hash = ?" if key_hash else ""}
            GROUP BY key_hash ORDER BY cost_nanos DESC"""
        params: tuple[Any, ...] = (from_ts, to_ts, key_hash) if key_hash else (from_ts, to_ts)
        rows = await self._db.run(lambda c: c.execute(sql, params).fetchall())
        return [dict(r) for r in rows]

    async def cache_stats(self, from_ts: float, to_ts: float) -> list[dict[str, Any]]:
        """Cache outcomes per key from the request log (hit / miss / bypass / disabled)."""
        sql = """
            SELECT key_hash, MAX(key_hint) AS key_hint, MAX(team) AS team,
                   SUM(cache = 'hit') AS hits, SUM(cache = 'miss') AS misses,
                   SUM(cache = 'bypass') AS bypassed, SUM(cache = 'disabled') AS disabled
            FROM request_logs
            WHERE key_hash IS NOT NULL AND status NOT LIKE 'rejected_%' AND created_ts >= ? AND created_ts < ?
            GROUP BY key_hash ORDER BY team"""
        rows = await self._db.run(lambda c: c.execute(sql, (from_ts, to_ts)).fetchall())
        return [dict(r) for r in rows]

    async def recent_logs(self, key_hash: str | None, limit: int, status: str | None = None) -> list[dict[str, Any]]:
        clauses, params = [], []
        if key_hash:
            clauses.append("key_hash = ?")
            params.append(key_hash)
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM request_logs {where} ORDER BY created_ts DESC LIMIT ?"
        params.append(limit)
        rows = await self._db.run(lambda c: c.execute(sql, params).fetchall())
        return [dict(r) for r in rows]


# --------------------------------------------------------------------------- cache


class CacheRepository:
    def __init__(self, db: Database):
        self._db = db

    async def insert(
        self,
        *,
        key_hash: str,
        model: str,
        context_hash: str,
        embedder_id: str,
        exact_tokens: list[str],
        prompt_text: str,
        embedding: np.ndarray,
        response: dict[str, Any],
        created_ts: float,
        expires_ts: float,
    ) -> int:
        def _insert(conn: sqlite3.Connection) -> int:
            cur = conn.execute(
                """INSERT INTO cache_entries
                   (key_hash, model, context_hash, embedder_id, exact_tokens, prompt_text,
                    embedding, response_json, created_ts, expires_ts)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    key_hash,
                    model,
                    context_hash,
                    embedder_id,
                    json.dumps(exact_tokens),
                    prompt_text,
                    embedding.astype(np.float32).tobytes(),
                    json.dumps(response),
                    created_ts,
                    expires_ts,
                ),
            )
            return int(cur.lastrowid)

        return await self._db.run(_insert)

    async def load_live(self, now: float) -> list[sqlite3.Row]:
        """All unexpired entries, used to warm the in-memory index at startup."""
        return await self._db.run(
            lambda c: c.execute("SELECT * FROM cache_entries WHERE expires_ts > ? ORDER BY id", (now,)).fetchall()
        )

    async def mark_hit(self, entry_id: int, ts: float) -> None:
        await self._db.run(
            lambda c: c.execute(
                "UPDATE cache_entries SET hit_count = hit_count + 1, last_hit_ts = ? WHERE id = ?", (ts, entry_id)
            )
        )

    async def delete(self, entry_ids: list[int]) -> None:
        if not entry_ids:
            return
        marks = ",".join("?" * len(entry_ids))
        await self._db.run(lambda c: c.execute(f"DELETE FROM cache_entries WHERE id IN ({marks})", entry_ids))

    async def delete_expired(self, now: float) -> int:
        return await self._db.run(
            lambda c: c.execute("DELETE FROM cache_entries WHERE expires_ts <= ?", (now,)).rowcount
        )

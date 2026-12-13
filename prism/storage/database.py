"""Thin async wrapper around one SQLite connection.

SQLite calls block, so they run in a worker thread (``anyio.to_thread``) and
never stall the event loop that is streaming tokens to other clients. A single
connection guarded by a lock keeps writes serialized and transactions simple;
WAL mode lets readers proceed while a write is in flight.

For a multi-instance deployment this module is the one place to swap in
PostgreSQL (see docs/ARCHITECTURE.md, "Scaling out").
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

import anyio.to_thread

T = TypeVar("T")
SCHEMA_PATH = Path(__file__).with_name("schema.sql")

# request_logs columns added after the first release (name -> column definition).
_ADDED_COLUMNS = {
    "saved_nanos": "INTEGER NOT NULL DEFAULT 0",
    "downgraded": "INTEGER NOT NULL DEFAULT 0",
}


class Database:
    def __init__(self, path: Path | str):
        self._path = str(path)
        if self._path != ":memory:":
            Path(self._path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self._path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.executescript(SCHEMA_PATH.read_text())
            self._add_missing_columns()

    def _add_missing_columns(self) -> None:
        """Additive migration: databases created by an older version get the new
        columns (with their defaults) instead of failing on insert."""
        existing = {row["name"] for row in self._conn.execute("PRAGMA table_info(request_logs)")}
        for name, ddl in _ADDED_COLUMNS.items():
            if name not in existing:
                self._conn.execute(f"ALTER TABLE request_logs ADD COLUMN {name} {ddl}")

    def run_sync(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """Run ``fn(conn)`` inside a transaction, holding the connection lock."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                result = fn(self._conn)
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")
            return result

    async def run(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """Async version of ``run_sync``: executes in a worker thread."""
        return await anyio.to_thread.run_sync(self.run_sync, fn)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

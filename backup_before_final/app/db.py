"""SQLite (stdlib) with a tiny async wrapper. All timestamps = epoch seconds."""
from __future__ import annotations

import asyncio
import sqlite3
import threading
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  tg_id INTEGER PRIMARY KEY, username TEXT, full_name TEXT,
  is_admin INTEGER DEFAULT 0, is_allowed INTEGER DEFAULT 0,
  max_targets INTEGER DEFAULT 50, created_at INTEGER
);
CREATE TABLE IF NOT EXISTS targets(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  owner_id INTEGER NOT NULL, platform TEXT NOT NULL, ttype TEXT NOT NULL,
  value TEXT NOT NULL, norm TEXT NOT NULL, display_name TEXT,
  status TEXT DEFAULT 'active', fails INTEGER DEFAULT 0, err_count INTEGER DEFAULT 0,
  is_active INTEGER DEFAULT 1, paused INTEGER DEFAULT 0,
  added_at INTEGER, last_check_at INTEGER, next_check_at INTEGER, status_changed_at INTEGER,
  followers INTEGER, following INTEGER, posts INTEGER,
  snapshot TEXT, meta TEXT, note TEXT,
  UNIQUE(owner_id, platform, ttype, norm)
);
CREATE INDEX IF NOT EXISTS idx_targets_due ON targets(is_active, paused, next_check_at);
CREATE TABLE IF NOT EXISTS history(
  id INTEGER PRIMARY KEY AUTOINCREMENT, target_id INTEGER, ts INTEGER,
  kind TEXT, state TEXT, source TEXT, detail TEXT
);
CREATE INDEX IF NOT EXISTS idx_history_target ON history(target_id, ts);
CREATE TABLE IF NOT EXISTS proxies(
  id INTEGER PRIMARY KEY AUTOINCREMENT, url TEXT UNIQUE NOT NULL,
  alive INTEGER DEFAULT 1, ok INTEGER DEFAULT 0, fail INTEGER DEFAULT 0,
  latency REAL, last_check INTEGER, last_error TEXT
);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
"""


class DB:
    def __init__(self, path: str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(SCHEMA)
        self.conn.commit()
        self._lock = threading.Lock()

    def _q(self, sql: str, args: tuple = ()) -> list[dict]:
        with self._lock:
            cur = self.conn.execute(sql, args)
            rows = [dict(r) for r in cur.fetchall()]
            self.conn.commit()
            return rows

    def _x(self, sql: str, args: tuple = ()) -> tuple[int, int]:
        with self._lock:
            cur = self.conn.execute(sql, args)
            self.conn.commit()
            return cur.lastrowid, cur.rowcount

    async def q(self, sql: str, args: tuple = ()) -> list[dict]:
        return await asyncio.to_thread(self._q, sql, args)

    async def one(self, sql: str, args: tuple = ()) -> dict | None:
        rows = await self.q(sql, args)
        return rows[0] if rows else None

    async def x(self, sql: str, args: tuple = ()) -> tuple[int, int]:
        return await asyncio.to_thread(self._x, sql, args)

    async def scalar(self, sql: str, args: tuple = (), default: Any = 0) -> Any:
        r = await self.one(sql, args)
        if not r:
            return default
        v = next(iter(r.values()))
        return default if v is None else v

    # ---- settings ----
    async def sget(self, key: str, default: str | None = None) -> str | None:
        r = await self.one("SELECT value FROM settings WHERE key=?", (key,))
        return r["value"] if r and r["value"] is not None else default

    async def sget_int(self, key: str, default: int) -> int:
        try:
            return int(float(await self.sget(key, str(default))))
        except (TypeError, ValueError):
            return default

    async def sset(self, key: str, value: str | None) -> None:
        if value is None:
            await self.x("DELETE FROM settings WHERE key=?", (key,))
        else:
            await self.x(
                "INSERT INTO settings(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    async def update(self, table: str, row_id: Any, id_col: str = "id", **fields: Any) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k}=?" for k in fields)
        await self.x(f"UPDATE {table} SET {cols} WHERE {id_col}=?", (*fields.values(), row_id))


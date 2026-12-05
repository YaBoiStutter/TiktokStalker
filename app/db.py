from __future__ import annotations

import sqlite3
import time
from typing import Any

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    username      TEXT PRIMARY KEY,
    enabled       INTEGER NOT NULL DEFAULT 1,
    do_posts      INTEGER NOT NULL DEFAULT 1,
    do_stories    INTEGER NOT NULL DEFAULT 1,
    do_lives      INTEGER NOT NULL DEFAULT 1,
    user_id       TEXT,
    sec_uid       TEXT,
    nickname      TEXT,
    posts_initialized INTEGER NOT NULL DEFAULT 0,
    last_posts    REAL DEFAULT 0,
    last_stories  REAL DEFAULT 0,
    last_live     REAL DEFAULT 0,
    next_posts    REAL DEFAULT 0,
    next_stories  REAL DEFAULT 0,
    next_live     REAL DEFAULT 0,
    is_live       INTEGER NOT NULL DEFAULT 0,
    n_posts       INTEGER NOT NULL DEFAULT 0,
    n_stories     INTEGER NOT NULL DEFAULT 0,
    n_lives       INTEGER NOT NULL DEFAULT 0,
    last_error    TEXT,
    error_at      REAL,
    added_at      REAL
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS seen (
    username TEXT, kind TEXT, item_id TEXT, at REAL,
    PRIMARY KEY (username, kind, item_id)
);
"""

ACCOUNT_FIELDS = {
    "enabled", "do_posts", "do_stories", "do_lives", "user_id", "sec_uid", "nickname",
    "posts_initialized", "last_posts", "last_stories", "last_live", "next_posts",
    "next_stories", "next_live", "is_live", "n_posts", "n_stories", "n_lives",
    "last_error", "error_at",
}


class DB:
    def __init__(self, path=None):
        self.conn = sqlite3.connect(str(path or config.DB_PATH), isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)

    # ---- settings ----
    def settings(self) -> dict[str, str]:
        s = dict(config.DEFAULT_SETTINGS)
        s.update({r["key"]: r["value"] for r in self.conn.execute("SELECT key, value FROM settings")})
        return s

    def set_setting(self, key: str, value: str) -> None:
        self.conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, value))

    # ---- accounts ----
    def accounts(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM accounts ORDER BY username")]

    def account(self, username: str) -> dict[str, Any] | None:
        r = self.conn.execute("SELECT * FROM accounts WHERE username = ?", (username,)).fetchone()
        return dict(r) if r else None

    def add_account(self, username: str) -> bool:
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO accounts (username, added_at) VALUES (?, ?)", (username, time.time())
        )
        return cur.rowcount > 0

    def update_account(self, username: str, **fields: Any) -> None:
        bad = set(fields) - ACCOUNT_FIELDS
        if bad:
            raise ValueError(f"unknown fields {bad}")
        if not fields:
            return
        cols = ", ".join(f"{k} = ?" for k in fields)
        self.conn.execute(f"UPDATE accounts SET {cols} WHERE username = ?", (*fields.values(), username))

    def bump(self, username: str, field: str, n: int) -> None:
        if field not in ("n_posts", "n_stories", "n_lives"):
            raise ValueError(field)
        self.conn.execute(f"UPDATE accounts SET {field} = {field} + ? WHERE username = ?", (n, username))

    def delete_account(self, username: str) -> None:
        self.conn.execute("DELETE FROM accounts WHERE username = ?", (username,))
        self.conn.execute("DELETE FROM seen WHERE username = ?", (username,))

    # ---- seen items (stories) ----
    def seen(self, username: str, kind: str, item_id: str) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM seen WHERE username = ? AND kind = ? AND item_id = ?", (username, kind, item_id)
        ).fetchone() is not None

    def mark_seen(self, username: str, kind: str, item_id: str) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO seen (username, kind, item_id, at) VALUES (?, ?, ?, ?)",
            (username, kind, item_id, time.time()),
        )

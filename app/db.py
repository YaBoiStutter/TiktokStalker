from __future__ import annotations

import re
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
    needs_login   INTEGER NOT NULL DEFAULT 0,
    bytes         INTEGER NOT NULL DEFAULT 0,
    n_posts       INTEGER NOT NULL DEFAULT 0,
    n_stories     INTEGER NOT NULL DEFAULT 0,
    n_lives       INTEGER NOT NULL DEFAULT 0,
    last_error    TEXT,
    error_at      REAL,
    added_at      REAL,
    post_limit    INTEGER,
    bio           TEXT,
    bio_link      TEXT,
    followers     INTEGER,
    following     INTEGER,
    hearts        INTEGER,
    videos        INTEGER,
    profile_checked REAL
);
CREATE TABLE IF NOT EXISTS profile_history (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    username   TEXT NOT NULL,
    field      TEXT NOT NULL,
    value      TEXT NOT NULL,
    first_seen REAL NOT NULL,
    last_seen  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS profile_by_user ON profile_history (username, field, first_seen);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS seen (
    username TEXT, kind TEXT, item_id TEXT, at REAL,
    PRIMARY KEY (username, kind, item_id)
);
CREATE TABLE IF NOT EXISTS files (
    path     TEXT PRIMARY KEY,
    username TEXT NOT NULL,
    kind     TEXT NOT NULL,
    item     TEXT,
    posted   TEXT,
    bytes    INTEGER NOT NULL,
    mtime    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS files_by_user ON files (username);
CREATE TABLE IF NOT EXISTS captions (
    username   TEXT NOT NULL,
    kind       TEXT NOT NULL,
    item_id    TEXT NOT NULL,
    caption    TEXT,
    views      INTEGER,
    likes      INTEGER,
    comments   INTEGER,
    shares     INTEGER,
    fetched_at REAL,
    PRIMARY KEY (username, kind, item_id)
);
CREATE TABLE IF NOT EXISTS media (
    path     TEXT PRIMARY KEY,
    mtime    REAL,
    duration REAL,
    width    INTEGER,
    height   INTEGER,
    container   TEXT,
    vcodec      TEXT,
    vprofile    TEXT,
    pix_fmt     TEXT,
    fps         REAL,
    vbitrate    INTEGER,
    hdr         INTEGER,
    acodec      TEXT,
    aprofile    TEXT,
    sample_rate INTEGER,
    channels    INTEGER,
    abitrate    INTEGER,
    bitrate     INTEGER,
    probed      INTEGER
);
"""

def _parse_ddl(schema: str) -> dict[str, list[tuple[str, str]]]:
    """Pull (column, definition) pairs per table out of SCHEMA, for migrations."""
    out: dict[str, list[tuple[str, str]]] = {}
    schema = re.sub(r"--[^\n]*", "", schema)  # SQL comments would confuse the comma split below
    for block in schema.split(";"):
        head, _, body = block.partition("(")
        words = head.split()
        if len(words) < 2 or words[0].upper() != "CREATE" or words[1].upper() != "TABLE":
            continue  # indexes etc. have nothing to migrate
        cols = []
        for line in body.rsplit(")", 1)[0].split(","):
            parts = line.strip().split(None, 1)
            if len(parts) == 2 and parts[0].upper() not in ("PRIMARY", "UNIQUE", "FOREIGN", "CHECK"):
                # PRIMARY KEY can't be added with ALTER TABLE; it only exists in the original CREATE.
                cols.append((parts[0], parts[1].replace("PRIMARY KEY", "").strip()))
        out[words[-1]] = cols
    return out


_TABLE_DDL = _parse_ddl(SCHEMA)

ACCOUNT_FIELDS = {
    "enabled", "do_posts", "do_stories", "do_lives", "user_id", "sec_uid", "nickname",
    "posts_initialized", "last_posts", "last_stories", "last_live", "next_posts",
    "next_stories", "next_live", "is_live", "n_posts", "n_stories", "n_lives",
    "last_error", "error_at", "needs_login", "bytes", "post_limit",
    "bio", "bio_link", "followers", "following", "hearts", "videos", "profile_checked",
}


class DB:
    def __init__(self, path=None):
        self.conn = sqlite3.connect(str(path or config.DB_PATH), isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        """Add any columns a newer version introduced, so an old database keeps working after an update."""
        for table, ddl in _TABLE_DDL.items():
            have = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            for col, definition in ddl:
                if col not in have:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {definition}")

    def snapshot(self) -> bytes:
        """The whole database as one self-contained SQLite file (includes anything still in the WAL)."""
        return self.conn.serialize()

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

    # ---- profile history: each bio / display name an account has had, and when we saw it ----
    def record_profile(self, username: str, field: str, value: str, now: float | None = None) -> bool:
        """Note today's value. Returns True if it differs from the last one we saw (a change)."""
        now = now or time.time()
        last = self.conn.execute(
            "SELECT id, value FROM profile_history WHERE username = ? AND field = ? ORDER BY first_seen DESC, id DESC LIMIT 1",
            (username, field),
        ).fetchone()
        if last and last["value"] == value:
            self.conn.execute("UPDATE profile_history SET last_seen = ? WHERE id = ?", (now, last["id"]))
            return False
        self.conn.execute(
            "INSERT INTO profile_history (username, field, value, first_seen, last_seen) VALUES (?, ?, ?, ?, ?)",
            (username, field, value, now, now),
        )
        return last is not None

    def profile_history(self, username: str, field: str) -> list[dict]:
        """Newest first."""
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM profile_history WHERE username = ? AND field = ? ORDER BY first_seen DESC, id DESC",
            (username, field),
        )]

    def delete_account(self, username: str) -> None:
        self.conn.execute("DELETE FROM accounts WHERE username = ?", (username,))
        self.conn.execute("DELETE FROM seen WHERE username = ?", (username,))

    # ---- file index (feeds sizes and the Stats page) ----
    def replace_files(self, rows: list[tuple], username: str | None = None) -> None:
        """Swap in a fresh scan: one account's rows, or everything when username is None."""
        c = self.conn
        c.execute("BEGIN")
        try:
            if username is None:
                c.execute("DELETE FROM files")
            else:
                c.execute("DELETE FROM files WHERE username = ?", (username,))
            c.executemany("INSERT OR REPLACE INTO files VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
            c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK")
            raise

    def latest_by_kind(self) -> dict[str, dict[str, float]]:
        """Per account, when their newest saved post / story went up and when their newest live was."""
        out: dict[str, dict[str, float]] = {}
        now = time.time()
        for username, kind, maxid, maxitem, posted, mtime in self.conn.execute(
            "SELECT username, kind, MAX(CASE WHEN item GLOB '[0-9]*' THEN CAST(item AS INTEGER) END), "
            "MAX(item), MAX(posted), MAX(mtime) FROM files WHERE kind IN ('posts', 'stories', 'lives') "
            "GROUP BY username, kind"
        ):
            ts = 0.0
            if kind == "lives":  # named <user>_<YYYYMMDD>_<HHMMSS>: the newest name is the newest live
                m = re.search(r"_(\d{8})_(\d{6})$", maxitem or "")
                try:
                    ts = time.mktime(time.strptime("".join(m.groups()), "%Y%m%d%H%M%S")) if m else mtime or 0
                except ValueError:
                    ts = mtime or 0
            else:
                ts = (maxid or 0) >> 32
                if not 1_400_000_000 < ts < now + 86400:
                    try:
                        ts = time.mktime(time.strptime(posted, "%Y%m%d")) if posted else 0
                    except ValueError:
                        ts = 0
            if ts:
                out.setdefault(username, {})[kind] = float(ts)
        return out

    def query(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        return self.conn.execute(sql, args).fetchall()

    # ---- seen items (stories) ----
    def seen(self, username: str, kind: str, item_id: str) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM seen WHERE username = ? AND kind = ? AND item_id = ?", (username, kind, item_id)
        ).fetchone() is not None

    # ---- captions: the text under a post, and its numbers when it was saved ----
    def save_caption(self, username: str, kind: str, item_id: str, meta: dict) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO captions (username, kind, item_id, caption, views, likes, comments, shares, "
            "fetched_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (username, kind, str(item_id), meta.get("caption") or "", meta.get("views"), meta.get("likes"),
             meta.get("comments"), meta.get("shares"), time.time()),
        )

    def captions(self, username: str, kind: str, ids: list[str]) -> dict[str, dict]:
        out = {}
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            q = ",".join("?" * len(chunk))
            for r in self.conn.execute(
                f"SELECT * FROM captions WHERE username = ? AND kind = ? AND item_id IN ({q})",
                (username, kind, *chunk),
            ):
                out[r["item_id"]] = dict(r)
        return out

    def delete_caption(self, username: str, kind: str, item_id: str) -> None:
        self.conn.execute("DELETE FROM captions WHERE username = ? AND kind = ? AND item_id = ?",
                          (username, kind, item_id))

    def prune_captions(self) -> int:
        """Forget captions of items that are no longer on disk (deleted outside the app).
        Only rows over a day old, so a download that's still being indexed isn't caught."""
        cur = self.conn.execute(
            "DELETE FROM captions WHERE fetched_at < ? AND NOT EXISTS (SELECT 1 FROM files f "
            "WHERE f.username = captions.username AND f.kind = captions.kind AND f.item = captions.item_id)",
            (time.time() - 86400,),
        )
        return cur.rowcount

    def mark_seen(self, username: str, kind: str, item_id: str) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO seen (username, kind, item_id, at) VALUES (?, ?, ?, ?)",
            (username, kind, item_id, time.time()),
        )

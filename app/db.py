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
    profile_checked REAL,
    renamed_from  TEXT,
    renamed_at    REAL,
    live_quality  TEXT,
    pinned        INTEGER NOT NULL DEFAULT 0,
    category      TEXT,
    last_room     TEXT,
    lives_from    REAL
);
CREATE TABLE IF NOT EXISTS missed_lives (
    username TEXT NOT NULL,
    room     TEXT NOT NULL,
    started  REAL NOT NULL,
    noticed  REAL NOT NULL,
    why      TEXT,
    hidden   INTEGER NOT NULL DEFAULT 0,
    seen_at  REAL,
    PRIMARY KEY (username, room)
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
CREATE TABLE IF NOT EXISTS versions (
    since   REAL PRIMARY KEY,
    version TEXT NOT NULL
);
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
    "renamed_from", "renamed_at", "live_quality", "pinned", "category", "last_room", "lives_from",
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

    # ---- which version of the app was running when ----
    def note_version(self, version: str) -> None:
        """Called at startup: remember when a different version took over."""
        r = self.conn.execute("SELECT version FROM versions ORDER BY since DESC LIMIT 1").fetchone()
        if not r or r["version"] != version:
            self.conn.execute("INSERT OR REPLACE INTO versions (since, version) VALUES (?, ?)", (time.time(), version))

    def version_at(self, when: float) -> str:
        """The version running at that time, or "before vX" if that's from before this was kept track of."""
        r = self.conn.execute("SELECT version FROM versions WHERE since <= ? ORDER BY since DESC LIMIT 1",
                              (when,)).fetchone()
        if r:
            return f"v{r['version']}"
        r = self.conn.execute("SELECT version FROM versions ORDER BY since LIMIT 1").fetchone()
        return f"before v{r['version']}" if r else "?"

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

    def add_profile_row(self, username: str, field: str, value: str, first: float, last: float) -> None:
        self.conn.execute(
            "INSERT INTO profile_history (username, field, value, first_seen, last_seen) VALUES (?, ?, ?, ?, ?)",
            (username, field, value, first, last))

    def tidy_history(self, username: str) -> None:
        """Fold back-to-back entries with the same value into one (after two accounts were merged)."""
        prev: dict[str, sqlite3.Row] = {}
        for r in self.conn.execute(
                "SELECT * FROM profile_history WHERE username = ? ORDER BY field, first_seen, id", (username,)).fetchall():
            p = prev.get(r["field"])
            if p is not None and p["value"] == r["value"]:
                last = max(p["last_seen"], r["last_seen"])
                self.conn.execute("UPDATE profile_history SET last_seen = ? WHERE id = ?", (last, p["id"]))
                self.conn.execute("DELETE FROM profile_history WHERE id = ?", (r["id"],))
                prev[r["field"]] = {**dict(p), "last_seen": last}
            else:
                prev[r["field"]] = r

    def renamed_to(self, old: str) -> str | None:
        """The account that used to be called @old, if we followed it through a username change."""
        r = self.conn.execute(
            "SELECT h.username FROM profile_history h JOIN accounts a ON a.username = h.username "
            "WHERE h.field = 'username' AND h.value = ? AND h.username <> ? ORDER BY h.last_seen DESC LIMIT 1",
            (old, old)).fetchone()
        return r["username"] if r else None

    def move_account(self, old: str, new: str) -> bool:
        """Point everything stored under @old at @new (they changed their username). If @new is already
        an account (added again under the new name) @old is merged into it, keeping @new's settings.
        Returns True if it was a merge. File paths move from "old/..." to "new/..." to match the folder."""
        c = self.conn
        merge = c.execute("SELECT 1 FROM accounts WHERE username = ?", (new,)).fetchone() is not None
        a, b = old + "/", new + "/"
        c.execute("BEGIN")
        try:
            if merge:
                c.execute("UPDATE accounts SET added_at = MIN(COALESCE(added_at, 9e99), "
                          "COALESCE((SELECT added_at FROM accounts WHERE username = ?), 9e99)) WHERE username = ?",
                          (old, new))
                c.execute("UPDATE accounts SET pinned = MAX(pinned, (SELECT pinned FROM accounts WHERE username = ?)), "
                          "category = COALESCE(category, (SELECT category FROM accounts WHERE username = ?)) "
                          "WHERE username = ?", (old, old, new))
                c.execute("DELETE FROM accounts WHERE username = ?", (old,))
            else:
                c.execute("UPDATE accounts SET username = ? WHERE username = ?", (new, old))
            for t in ("seen", "captions", "missed_lives"):
                c.execute(f"UPDATE OR IGNORE {t} SET username = ? WHERE username = ?", (new, old))
                c.execute(f"DELETE FROM {t} WHERE username = ?", (old,))
            c.execute("UPDATE profile_history SET username = ? WHERE username = ?", (new, old))
            c.execute("UPDATE OR IGNORE files SET username = ?, path = ? || substr(path, ?) WHERE username = ?",
                      (new, b, len(a) + 1, old))
            c.execute("DELETE FROM files WHERE username = ?", (old,))
            c.execute("UPDATE OR IGNORE media SET path = ? || substr(path, ?) WHERE substr(path, 1, ?) = ?",
                      (b, len(a) + 1, len(a), a))
            c.execute("DELETE FROM media WHERE substr(path, 1, ?) = ?", (len(a), a))
            c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK")
            raise
        if merge:
            self.tidy_history(new)
        return merge

    # ---- categories: just a name on each account, so one exists for as long as somebody is in it ----
    def categories(self) -> list[str]:
        return sorted((r["category"] for r in self.conn.execute(
            "SELECT DISTINCT category FROM accounts WHERE category IS NOT NULL")), key=str.casefold)

    def rename_category(self, old: str, new: str | None) -> int:
        """Rename a category everywhere, or take everyone out of it when new is None."""
        return self.conn.execute("UPDATE accounts SET category = ? WHERE category = ?", (new, old)).rowcount

    def same_person(self, username: str, user_id: str) -> list[str]:
        """Other accounts with this TikTok ID: older names of the same person."""
        return [r["username"] for r in self.conn.execute(
            "SELECT username FROM accounts WHERE user_id = ? AND username <> ?", (user_id, username))]

    def delete_account(self, username: str) -> None:
        self.conn.execute("DELETE FROM accounts WHERE username = ?", (username,))
        self.conn.execute("DELETE FROM seen WHERE username = ?", (username,))
        self.conn.execute("DELETE FROM missed_lives WHERE username = ?", (username,))

    def forget_files(self, username: str) -> list[str]:
        """Drop everything kept about an account's saved files. Returns the IDs of its posts."""
        ids = [r["item"] for r in self.conn.execute(
            "SELECT DISTINCT item FROM files WHERE username = ? AND kind = 'posts' AND item IS NOT NULL", (username,))]
        for t in ("files", "captions", "profile_history", "seen"):
            self.conn.execute(f"DELETE FROM {t} WHERE username = ?", (username,))
        return ids

    # ---- lives that happened but weren't recorded ----
    def add_missed(self, username: str, room: str, started: float, why: str) -> None:
        self.conn.execute("INSERT OR IGNORE INTO missed_lives (username, room, started, noticed, why) "
                          "VALUES (?, ?, ?, ?, ?)", (username, room, started, time.time(), why))

    def missed(self, username: str | None = None, days: float = 90, hidden: bool = True) -> list[dict]:
        """Newest first. With hidden=False, not the ones the user has dismissed from the accounts list."""
        q, args = "SELECT * FROM missed_lives WHERE started > ?", [time.time() - days * 86400]
        if username is not None:
            q, args = q + " AND username = ?", [*args, username]
        if not hidden:
            q += " AND hidden = 0"
        return [dict(r) for r in self.conn.execute(q + " ORDER BY started DESC", args)]

    def see_missed(self, usernames: list[str]) -> None:
        """These accounts' notices are on the user's screen: start their countdown, if it hasn't already."""
        self.conn.executemany("UPDATE missed_lives SET seen_at = ? WHERE username = ? AND hidden = 0 AND seen_at IS NULL",
                              [(time.time(), u) for u in usernames])

    def hide_missed(self, username: str) -> None:
        self.conn.execute("UPDATE missed_lives SET hidden = 1 WHERE username = ?", (username,))

    def last_recorded(self, username: str) -> float:
        """When the newest saved live finished (0 if there are none)."""
        r = self.conn.execute("SELECT MAX(mtime) m FROM files WHERE username = ? AND kind = 'lives'", (username,))
        return r.fetchone()["m"] or 0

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

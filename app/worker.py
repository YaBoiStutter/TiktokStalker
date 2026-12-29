"""Background scheduler: polls every account on staggered timers.

One loop wakes every few seconds, works out which checks are due, and spawns them.
Live checks are a single small HTTP request; posts/stories downloads share a
concurrency limit; each live recording is a lone ffmpeg process.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import shutil
import signal
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import config, media, tiktok, trim, updates
from .db import DB
from .stats import size

log = logging.getLogger("worker")


def _f(settings: dict, key: str, lo: float) -> float:
    try:
        return max(lo, float(settings.get(key) or config.DEFAULT_SETTINGS[key]))
    except ValueError:
        return float(config.DEFAULT_SETTINGS[key])


BACKOFF_KEY = {"posts": "posts_interval", "stories": "stories_interval", "live": "live_interval"}


def check_disk(settings: dict) -> None:
    """Refuse to start new downloads when the downloads disk is nearly full."""
    min_gb = _f(settings, "min_free_gb", 0)
    if min_gb <= 0:
        return
    try:
        free = shutil.disk_usage(config.DOWNLOAD_DIR).free / 1e9
    except OSError:
        return
    if free < min_gb:
        raise tiktok.TikTokError(f"low disk space: {free:.1f} GB free (minimum {min_gb:g} GB) - downloads paused")


def _next(minutes: float) -> float:
    # +/-10% jitter so requests don't line up into an obvious bot pattern
    return time.time() + minutes * 60 * random.uniform(0.9, 1.1)


def _default_signals() -> None:
    # Children inherit "ignored" signal dispositions (e.g. when launched from a background shell);
    # make sure yt-dlp/ffmpeg actually react to Ctrl+C so recordings close cleanly.
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    signal.signal(signal.SIGTERM, signal.SIG_DFL)


def post_limit(account: dict, settings: dict) -> int:
    """How many of an account's latest posts a first run or Backfill fetches (0 = all of them).
    Set per account on its page; otherwise the 'When adding an account' setting."""
    if account.get("post_limit") is not None:
        return max(0, int(account["post_limit"]))
    return int(_f(settings, "initial_posts", 0))


def live_quality(account: dict, settings: dict) -> str:
    """Highest quality to record this account's lives at: its own choice, else the Settings one."""
    q = account.get("live_quality") or settings.get("live_quality") or "source"
    return q if q in tiktok.LIVE_QUALITY_KEYS else "source"


def avatar_path(username: str) -> Path:
    return config.AVATAR_DIR / f"{username}.img"


_ITEM_RE = re.compile(r"^(\d{8})_(\d+)")           # posts/stories: <upload date>_<id>[_NN].ext
_LIVE_RE = re.compile(r"_(\d{8})_\d{6}(?:\.|$)")    # lives: <user>_<date>_<time>.ext


def scan_user(username: str) -> list[tuple]:
    """Index one account folder: (path, username, kind, item, posted, bytes, mtime) per file.
    mtime is when we downloaded it (downloads don't keep TikTok's timestamps)."""
    rows = []
    stack = [config.DOWNLOAD_DIR / username]
    while stack:
        try:
            with os.scandir(stack.pop()) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(Path(e.path))
                            continue
                        if e.name.startswith(".") or e.name.endswith(".part") \
                                or not e.is_file(follow_symlinks=False):
                            continue
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    rel = os.path.relpath(e.path, config.DOWNLOAD_DIR)
                    parts = rel.split(os.sep)
                    kind = parts[1] if len(parts) == 3 and parts[1] in ("posts", "stories", "lives") else "other"
                    item = posted = None
                    if m := _ITEM_RE.match(e.name):
                        posted, item = m.group(1), m.group(2)
                    elif kind == "lives":
                        item = e.name.rsplit(".", 1)[0]
                        posted = (m.group(1) if (m := _LIVE_RE.search(e.name)) else None)
                    rows.append((rel, username, kind, item, posted, st.st_size, st.st_mtime))
        except OSError:
            pass
    return rows


def user_dir(username: str, kind: str) -> Path:
    p = config.DOWNLOAD_DIR / username / kind
    p.mkdir(parents=True, exist_ok=True)
    return p


class Renamed(Exception):
    """The account changed its username; the move to the new name is under way, so drop this check."""


def _move_folder(old: str, new: str) -> tuple[int, int]:
    """Move downloads/<old> to downloads/<new>. If <new> already has files (the account was added again
    under its new name) the two are merged: identical copies of the same file are kept once, and a
    different file with the same name is kept as <name>_dup. Returns (files moved, duplicates dropped)."""
    src, dst = config.DOWNLOAD_DIR / old, config.DOWNLOAD_DIR / new
    if not src.is_dir():
        return 0, 0
    if not dst.exists():
        os.rename(src, dst)
        return -1, 0  # whole folder in one go
    moved = dropped = 0
    for root, _dirs, files in os.walk(src):
        for name in files:
            f = Path(root) / name
            target = dst / f.relative_to(src)
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                if target.stat().st_size == f.stat().st_size:
                    f.unlink()
                    dropped += 1
                    continue
                target = target.with_name(f"{target.stem}_dup{target.suffix}")
                if target.exists():
                    continue  # leave it where it is
            os.rename(f, target)
            moved += 1
    for root, _dirs, _files in os.walk(src, topdown=False):
        try:
            os.rmdir(root)
        except OSError:
            pass  # not empty: something was left behind on purpose
    return moved, dropped


@dataclass
class Recording:
    username: str
    stem: Path
    started: float = field(default_factory=time.time)
    proc: asyncio.subprocess.Process | None = None
    stopping: bool = False
    room_id: str | None = None
    quality: str | None = None

    def size(self) -> int:
        total = 0
        for p in self.stem.parent.glob(self.stem.name + ".*"):
            try:
                total += p.stat().st_size
            except OSError:
                pass
        return total


class Limiter:
    """Semaphore whose limit can change at runtime (read from settings)."""

    def __init__(self, limit_fn):
        self.limit_fn = limit_fn
        self.active = 0
        self.cond = asyncio.Condition()

    async def __aenter__(self):
        async with self.cond:
            await self.cond.wait_for(lambda: self.active < self.limit_fn())
            self.active += 1

    async def __aexit__(self, *exc):
        async with self.cond:
            self.active -= 1
            self.cond.notify_all()


class Worker:
    def __init__(self, db: DB):
        self.db = db
        self.recordings: dict[str, Recording] = {}
        self.updates = updates.Checker(db)  # newer TikTok Stalker on GitHub?
        self.skip_rooms: dict[str, str] = {}  # username -> live room the user manually stopped
        self.live_fail: dict[str, str] = {}  # username -> live room we couldn't record (log it once)
        self.avatar_tried: dict[str, float] = {}  # username -> last profile picture download attempt
        self.tally: dict[str, list[int]] = {}  # kind -> [checks that worked, failed] since the last summary
        # TikTok refuses every live check for a minute or three at a time. Meanwhile one account at a time is
        # tried, and as soon as one gets through everybody who's waiting is checked.
        self.refused_since: float | None = None
        self.next_probe = 0.0
        self.refusal_logged = False
        self.live_why: dict[str, tuple[str, str]] = {}  # username -> (live room, why it couldn't be recorded)
        self.live_problem: str | None = None  # why live checks are failing; None once any of them works
        self.live_meta: dict[str, dict] = {}  # username -> {"started", "viewers", "checked"} while live
        self.counting = asyncio.Lock()
        self.total_bytes: int | None = None  # whole downloads folder; None until the first count
        self.counted_at: float | None = None
        self.post_blips: set[str] = set()  # accounts whose last posts check hit a passing TikTok failure
        self.fails: dict[tuple[str, str], int] = {}  # consecutive failures per (username, kind)
        self.profile_busy: set[str] = set()
        self.photo_retry: dict[str, float] = {}  # slideshow id -> last try at fetching its missing photos
        self.busy: set[tuple[str, str]] = set()
        self.jobs: dict[tuple[str, str], asyncio.Task] = {}  # the task behind each busy entry
        self.erasing: set[str] = set()  # accounts whose files are being deleted
        self.renaming: set[str] = set()  # old usernames being moved to their new name
        self.rename_probe: dict[str, float] = {}  # username -> last "did they change their name?" lookup
        self.had_room: set[str] = set()  # accounts the live API knows (so "not found" there is suspicious)
        self.tasks: set[asyncio.Task] = set()
        self.wake = asyncio.Event()
        self.limiter = Limiter(lambda: int(_f(self.db.settings(), "max_parallel", 1)))
        self.ytdlp_version = "?"
        self.started = time.time()

    # ------------------------------------------------------------ public --
    def poke(self) -> None:
        self.wake.set()

    def backfill(self, username: str) -> bool:
        """Download the latest N posts (see post_limit), skipping files already saved."""
        if (username, "posts") in self.busy:
            return False
        self._job(username, "posts", lambda u: self._check_posts(u, backfill=True))
        return True

    def check_now(self, username: str) -> None:
        self.db.update_account(username, next_posts=0, next_stories=0, next_live=0)
        self._spawn(self._check_profile(username))
        self.poke()

    async def stop_recording(self, username: str) -> bool:
        rec = self.recordings.get(username)
        if not rec or not rec.proc:
            return False
        if rec.room_id:
            self.skip_rooms[username] = rec.room_id  # don't immediately re-record the same broadcast
        if not rec.stopping:
            rec.stopping = True
            self._spawn(self._kill_recorder(rec))
        return True

    async def _kill_recorder(self, rec: Recording) -> None:
        """Ask ffmpeg to finish ('q' on stdin - it ignores signals while streaming), then escalate
        through Ctrl+C / terminate / kill on the whole process group if it hangs."""
        proc = rec.proc
        assert proc
        if proc.stdin:
            try:
                proc.stdin.write(b"q")
                await proc.stdin.drain()
                await asyncio.wait_for(proc.wait(), timeout=10)
                return
            except (asyncio.TimeoutError, BrokenPipeError, ConnectionResetError):
                pass
        for sig, wait in ((signal.SIGINT, 15), (signal.SIGTERM, 10), (signal.SIGKILL, 0)):
            try:
                os.killpg(proc.pid, sig)
            except ProcessLookupError:
                return
            try:
                await asyncio.wait_for(proc.wait(), timeout=wait or 5)
                return
            except asyncio.TimeoutError:
                log.warning("[%s] recorder ignored %s, escalating", rec.username, sig.name)

    async def run(self) -> None:
        self._spawn(self._ytdlp_updater())
        self._spawn(self.updates.loop())
        self._spawn(self._profile_loop())
        self._spawn(self._summary_loop())
        await self._cleanup_leftovers()  # before the first check, so no live download gets touched
        self._spawn(self._size_counter())
        self._spawn(media.sweep(self.db))  # codec details for older files, slowly in the background
        log.info("worker started")
        while True:
            try:
                self._tick()
            except Exception:
                log.exception("scheduler tick failed")
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=10)
            except asyncio.TimeoutError:
                pass
            self.wake.clear()

    async def shutdown(self) -> None:
        for u in list(self.recordings):
            await self.stop_recording(u)
        # give recordings a moment to flush & remux
        deadline = time.time() + 25
        while self.recordings and time.time() < deadline:
            await asyncio.sleep(0.5)
        for t in list(self.tasks):
            t.cancel()

    async def _cleanup_leftovers(self) -> None:
        """Runs once at startup, before anything is downloading: delete half-finished temp files
        left by a crash or restart, and convert live recordings that never got finalised."""
        junk_suffixes = (".part", ".ytdl", ".remux.mp4")

        def scan():
            junk, orphans = [], []
            for root, _dirs, files in os.walk(config.DOWNLOAD_DIR):
                for name in files:
                    p = Path(root, name)
                    if name.endswith(junk_suffixes) or ".part-Frag" in name or name == ".backfill-archive.txt":
                        junk.append(p)
                    elif p.parent.name == "lives" and p.suffix in (".ts", ".flv"):
                        orphans.append(p)
            for p in junk:
                p.unlink(missing_ok=True)
            return junk, orphans

        try:
            junk, orphans = await asyncio.to_thread(scan)
        except Exception:
            log.exception("startup cleanup failed")
            return
        if junk:
            log.info("cleanup: removed %d leftover temp file(s)", len(junk))
        if orphans and self.db.settings().get("remux_lives") == "1":
            log.info("cleanup: converting %d unfinished live recording(s)", len(orphans))

            async def convert():
                for p in orphans:
                    await self._finalise(p, True)
            self._spawn(convert())

    async def _size_counter(self) -> None:
        """Count disk usage at startup and then daily. Between counts each account is re-measured
        right after it saves something, so the disks aren't scanned on every page refresh."""
        while True:
            try:
                await self._count_all()
            except Exception:
                log.exception("disk usage count failed")
            await asyncio.sleep(24 * 3600)

    async def recount(self) -> str:
        """The "Recount" button: look at the disk now, and say what changed."""
        old_files = self.db.conn.execute("SELECT COUNT(*) n FROM files").fetchone()["n"]
        old = self.total_bytes
        if not await self._count_all(careful=True):
            return "The downloads folder looks empty, so nothing was changed. Is it connected?"
        files = self.db.conn.execute("SELECT COUNT(*) n FROM files").fetchone()["n"]
        bits = []
        if files != old_files:
            bits.append(f"{abs(files - old_files):,} {'more' if files > old_files else 'fewer'}")
        if old is not None and abs(self.total_bytes - old) >= 1000:
            bits.append(f"{size(abs(self.total_bytes - old))} {'more' if self.total_bytes > old else 'less'}")
        text = f"Recounted: {files:,} file{'' if files == 1 else 's'}, {size(self.total_bytes)}"
        log.info("%s (%s)", text, ", ".join(bits) or "no change")
        return f"{text} ({', '.join(bits)} than before)." if bits else f"{text}. It was already right."

    async def _count_all(self, careful: bool = False) -> bool:
        async with self.counting:
            return await self._count_now(careful)

    async def _count_now(self, careful: bool) -> bool:
        def scan() -> list[tuple]:
            rows = []
            try:
                with os.scandir(config.DOWNLOAD_DIR) as it:
                    users = [e.name for e in it if e.is_dir(follow_symlinks=False) and not e.name.startswith(".")]
            except OSError:
                return rows
            for u in users:
                rows += scan_user(u)
            return rows
        def working() -> set[str]:  # saving something right now: its own code keeps count
            return {u for u, kind in self.busy if kind != "live"} | set(self.recordings)
        skip = working()
        rows = await asyncio.to_thread(scan)
        skip |= working()
        if careful and not rows and self.total_bytes:
            return False  # more likely the disk isn't there than that everything's been deleted
        self.db.replace_files(rows)
        media.prune(self.db)
        if n := self.db.prune_captions():
            log.info("forgot %d caption(s) of files that are gone", n)
        sizes: dict[str, int] = {}
        have: dict[tuple, set] = {}
        for r in rows:
            sizes[r[1]] = sizes.get(r[1], 0) + r[5]
            have.setdefault((r[1], r[2]), set()).add(r[3] or r[0])
        for a in self.db.accounts():
            u = a["username"]
            # how many are saved, in case files were deleted or added outside the app
            counts = {} if u in skip or not rows else {
                f"n_{k}": len(have.get((u, k), ())) for k in ("posts", "stories", "lives")}
            self.db.update_account(u, bytes=sizes.get(u, 0), **counts)
        self.total_bytes = sum(sizes.values())
        self.counted_at = time.time()
        return True

    async def _measure(self, username: str) -> None:
        """Re-index one account's folder after it saved something."""
        rows = await asyncio.to_thread(scan_user, username)
        self.db.replace_files(rows, username)
        self._spawn(media.warm(self.db, username))  # thumbnails for the new items, in the background
        size = sum(r[5] for r in rows)
        a = self.db.account(username)
        if a:
            if self.total_bytes is not None:
                self.total_bytes += size - a["bytes"]
            self.db.update_account(username, bytes=size)

    # ---------------------------------------------------------- internal --
    def _spawn(self, coro) -> asyncio.Task:
        t = asyncio.create_task(coro)
        self.tasks.add(t)
        t.add_done_callback(self.tasks.discard)
        return t

    async def erase(self, username: str) -> str:
        """Delete an account's saved files, after stopping anything still writing them. The account itself
        has already been removed, so nothing new starts. Returns what happened, for the user."""
        folder = config.DOWNLOAD_DIR / username
        root = config.DOWNLOAD_DIR.resolve()
        # Belt and braces: only ever a plain folder of that name directly inside the downloads folder.
        if not username.strip(".") or folder.is_symlink() or folder.resolve() != root / username:
            return f"@{username}'s folder isn't a normal one, so its files were left alone."
        self.erasing.add(username)
        try:
            for (u, _), t in list(self.jobs.items()):
                if u == username:
                    t.cancel()
            deadline = time.time() + 180
            while any(u == username for u, _ in self.busy) or username in self.recordings \
                    or username in self.profile_busy or trim.working(username):
                if time.time() > deadline:
                    log.warning("[%s] files not deleted: something was still using them", username)
                    return f"@{username}'s files are still being used, so they weren't deleted. Try again in a few minutes."
                await asyncio.sleep(0.3)

            def remove() -> tuple[int, int, str]:
                n = freed = 0
                problem = ""
                for kind in ("posts", "stories", "lives"):  # the app's own folders, not anything else put there
                    top = folder / kind
                    if top.is_symlink():
                        continue
                    for base, dirs, files in os.walk(top, topdown=False):
                        for name in files:
                            p = os.path.join(base, name)
                            try:
                                size_was = os.lstat(p).st_size
                                os.unlink(p)
                                n, freed = n + 1, freed + size_was
                            except OSError as e:
                                problem = e.strerror or str(e)
                        for d in [os.path.join(base, d) for d in dirs] + ([base] if base == str(top) else []):
                            try:
                                os.unlink(d) if os.path.islink(d) else os.rmdir(d)
                            except OSError:
                                pass
                try:
                    folder.rmdir()  # only goes if it's empty
                except OSError:
                    pass
                return n, freed, problem
            n, freed, problem = await asyncio.to_thread(remove)
            left = await asyncio.to_thread(scan_user, username)
            if not problem:
                self._forget_archived(self.db.forget_files(username))
            self.db.replace_files(left, username)
            media.prune(self.db)
            self.total_bytes = self.db.conn.execute("SELECT COALESCE(SUM(bytes), 0) b FROM files").fetchone()["b"]
            text = f"{n:,} file{'' if n == 1 else 's'} deleted, {size(freed)} freed"
            log.info("[%s] %s%s", username, text, f" (some couldn't be: {problem})" if problem else "")
            if problem:
                return f"{text}, but some couldn't be deleted: {problem}."
            return text + ("." if not left else f". {len(left)} other file{'' if len(left) == 1 else 's'} in their folder left alone.")
        finally:
            self.erasing.discard(username)

    @staticmethod
    def _forget_archived(ids: list[str]) -> None:
        """Take posts out of the "already downloaded" list, so adding the account again fetches them."""
        gone = {f"tiktok {i}" for i in ids}
        if not gone:
            return
        try:
            lines = config.ARCHIVE_PATH.read_text().splitlines()
        except OSError:
            return
        tmp = config.ARCHIVE_PATH.with_name("archive.tmp")
        tmp.write_text("".join(x + "\n" for x in lines if x not in gone))
        os.replace(tmp, config.ARCHIVE_PATH)

    def tally_text(self) -> str:
        return ", ".join(f"{k} {ok} ok" + (f" / {bad} FAILED" if bad else "")
                         for k, (ok, bad) in sorted(self.tally.items()))

    async def _summary_loop(self) -> None:
        """An hourly line in the log saying how the checks are going, so an outage shows up there too."""
        while True:
            await asyncio.sleep(3600)
            bad = any(b > ok for ok, b in self.tally.values())
            log.log(logging.WARNING if bad else logging.INFO, "last hour's checks: %s; recording %d",
                    self.tally_text() or "none", len(self.recordings))
            self.tally.clear()

    def live_down(self) -> dict | None:
        """If live checks have stopped working for everyone (not just an account or two): since when, and why."""
        if not self.live_problem:
            return None
        last = [a["last_live"] or 0 for a in self.db.accounts() if a["enabled"] and a["do_lives"]]
        if not last:
            return None
        since = max(last) or self.started
        quiet = max(15, 3 * _f(self.db.settings(), "live_interval", 0.5)) * 60
        return {"since": since, "why": self.live_problem} if time.time() - since > quiet else None

    def _start_live_checks(self, due: list[tuple[float, str]], watched: int) -> None:
        def start(u: str) -> None:
            # While recording, only refresh the viewer count etc. for the "Currently LIVE" box.
            self._job(u, "live", self._refresh_live_meta if u in self.recordings else self._check_live)
        due.sort()  # longest overdue first
        if self.refused_since is None:
            for _, u in due[:max(12, watched // 3)]:  # after a refusal everyone's due: spread them out a little
                start(u)
        elif due and time.time() >= self.next_probe and not any(kind == "live" for _, kind in self.busy):
            start(due[0][1])

    def _live_refused(self, e: Exception) -> None:
        now = time.time()
        if self.refused_since is None:
            self.refused_since = now
        so_far = now - self.refused_since
        self.next_probe = now + (15 if so_far < 300 else 30 if so_far < 1800 else 60)
        if so_far >= 300 and not self.refusal_logged:
            self.refusal_logged = True
            log.warning("live checks have been failing for everyone for 5 minutes (%s) - trying until they work", e)

    def _live_answered(self) -> None:
        self.live_problem = None
        if self.refused_since is not None:
            secs = int(time.time() - self.refused_since)
            log.info("live checks were turned away for %dm%02ds - working again", secs // 60, secs % 60)
            self.refused_since, self.refusal_logged = None, False
            self.poke()

    def _tick(self) -> None:
        now, due, watched = time.time(), [], 0
        for a in self.db.accounts():
            if not a["enabled"] or a["username"] in self.renaming:
                continue
            u = a["username"]
            watched += 1
            if a["do_lives"] and a["next_live"] <= now and (u, "live") not in self.busy:
                due.append((a["next_live"], u))
            if a["do_posts"] and a["next_posts"] <= now:
                self._job(u, "posts", self._check_posts)
            if a["do_stories"] and a["next_stories"] <= now:
                self._job(u, "stories", self._check_stories)
        self._start_live_checks(due, watched)

    def _job(self, username: str, kind: str, fn) -> None:
        key = (username, kind)
        if key in self.busy:
            return
        self.busy.add(key)

        async def wrapper():
            try:
                ok = await fn(username) is not False  # posts report a failure rather than raising it
                self.tally.setdefault(kind, [0, 0])[0 if ok else 1] += 1
                self.fails.pop(key, None)
                if kind == "live":
                    self._live_answered()
            except asyncio.CancelledError:
                raise
            except Renamed:
                self.fails.pop(key, None)
            except Exception as e:
                self.tally.setdefault(kind, [0, 0])[1] += 1
                n = self.fails[key] = self.fails.get(key, 0) + 1
                if kind == "live" and tiktok.is_outage(e):
                    self.live_problem = str(e)[:200]
                    self._live_refused(e)
                    if n < 6:  # not this account's fault: first in line again once TikTok answers anybody
                        if self.db.account(username):
                            self.db.update_account(username, next_live=time.time())
                        return
                # Live checks run every half minute: one failed check is just a blip, so the account
                # only shows an error once they fail twice in a row.
                fields = {"last_error": f"{kind}: {e}"[:300], "error_at": time.time()} \
                    if kind != "live" or n >= 2 else {}
                if n >= 3:
                    # Keep failing (typo'd username, banned account, blocked IP)? Back off: double the
                    # wait each time, up to 6 hours. One success resets it.
                    base = _f(self.db.settings(), BACKOFF_KEY[kind], 0.5)
                    # Live checks stay frequent (10 min): when TikTok turns everyone away for a while, waiting
                    # hours after it recovers would miss lives. Only an account that's gone waits longer.
                    longest = 10 if kind == "live" and not isinstance(e, tiktok.UserNotFound) else 360
                    delay = max(base, min(base * 2 ** (n - 2), longest))
                    fields[f"next_{'live' if kind == 'live' else kind}"] = time.time() + delay * 60
                    log.warning("[%s] %s check failed %d times in a row, next try in %.0f min: %s",
                                username, kind, n, delay, e)
                else:
                    log.warning("[%s] %s check failed: %s", username, kind, e)
                if self.db.account(username):
                    self.db.update_account(username, **fields)
            finally:
                self.busy.discard(key)

        self.jobs[key] = t = self._spawn(wrapper())
        t.add_done_callback(lambda t: self.jobs.pop(key, None) if self.jobs.get(key) is t else None)

    async def _resolve(self, username: str) -> dict:
        """Ensure we know the numeric user id / secUid (also returns live status)."""
        s = self.db.settings()
        async with tiktok.new_session(s["proxy"]) as sess:
            try:
                info = await tiktok.room_info(sess, username)
                self.had_room.add(username)
            except tiktok.UserNotFound:
                # The live API doesn't know accounts that have never gone live. That just means
                # "not live" - but we still need their ids, so look them up from the profile page
                # (once, then about daily to refresh the profile picture). It says the same about an
                # old username, though: for someone it knew before, look at the profile hourly to be sure.
                a = self.db.account(username)
                suspicious = a and (username in self.had_room or a["n_lives"]) \
                    and time.time() - self.rename_probe.get(username, 0) > 3600
                if a and a["user_id"] and not self._avatar_due(username) and not suspicious:
                    return {"user_id": a["user_id"], "sec_uid": a["sec_uid"], "nickname": a["nickname"],
                            "room_id": None, "is_live": False}
                if suspicious:
                    self.rename_probe[username] = time.time()
                try:
                    info = await tiktok.user_detail(sess, username)
                except tiktok.UserNotFound:
                    await self._probe_rename(sess, username)  # raises Renamed or a clear "not found"
                    raise
                except tiktok.ProfileHidden:
                    if a and a["user_id"]:  # still there, and we already know who they are
                        return {"user_id": a["user_id"], "sec_uid": a["sec_uid"], "nickname": a["nickname"],
                                "room_id": None, "is_live": False}
                    if not tiktok.has_cookies():
                        raise tiktok.LoginRequired("TikTok only shows this profile to logged-in visitors - "
                                                   "paste cookies from a logged-in TikTok account in Settings")
                    async with tiktok.new_session(s["proxy"], login=True) as member:
                        info = await tiktok.user_detail(member, username)
            if info.get("avatar") and self._avatar_due(username):
                await self._save_avatar(sess, username, info["avatar"])
        self.db.update_account(username, user_id=info["user_id"], sec_uid=info["sec_uid"],
                               nickname=info["nickname"])
        self._merge_old_names(username, info["user_id"])
        return info

    def _avatar_due(self, username: str) -> bool:
        """Profile pictures are refreshed about once a day (TikTok's image links expire anyway)."""
        if time.time() - self.avatar_tried.get(username, 0) < 3600:
            return False
        try:
            return time.time() - avatar_path(username).stat().st_mtime > 24 * 3600
        except OSError:
            return True

    async def _save_avatar(self, sess, username: str, url: str) -> None:
        self.avatar_tried[username] = time.time()
        try:
            r = await sess.get(url, timeout=30)
            if r.status_code != 200 or not r.content or len(r.content) > 2_000_000:
                raise tiktok.TikTokError(f"HTTP {r.status_code}")
            dest = avatar_path(username)
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_name(dest.name + ".part")
            tmp.write_bytes(r.content)
            os.replace(tmp, dest)
        except Exception as e:
            log.debug("[%s] profile picture download failed: %s", username, e)

    # -- profile (bio, name, follower counts) --------------------------------
    PROFILE_EVERY = 24 * 3600

    async def _profile_loop(self) -> None:
        """Look at each account's profile about once a day: a few at a time, spaced out, so it's gentle."""
        await asyncio.sleep(30)
        while True:
            now = time.time()
            due = sorted((a for a in self.db.accounts()
                          if a["enabled"] and now - (a["profile_checked"] or 0) > self.PROFILE_EVERY),
                         key=lambda a: a["profile_checked"] or 0)
            for a in due[:4]:
                await self._check_profile(a["username"])
                await asyncio.sleep(8)
            await asyncio.sleep(300)

    async def _check_profile(self, username: str) -> None:
        if username in self.profile_busy:
            return
        self.profile_busy.add(username)
        try:
            s = self.db.settings()
            async with tiktok.new_session(s["proxy"]) as sess:
                try:
                    info = await tiktok.user_detail(sess, username)
                except tiktok.UserNotFound:
                    await self._probe_rename(sess, username)
                    raise
                except tiktok.ProfileHidden:
                    info = await self._hidden_profile(sess, username)
                if info.get("avatar") and self._avatar_due(username):
                    await self._save_avatar(sess, username, info["avatar"])
        except Renamed:
            return
        except Exception as e:
            log.debug("[%s] profile check failed: %s", username, e)
            if isinstance(e, tiktok.UserNotFound) and self.db.account(username):
                self.db.update_account(username, last_error=str(e)[:300], error_at=time.time())
            if self.db.account(username):  # try again in about an hour
                self.db.update_account(username, profile_checked=time.time() - self.PROFILE_EVERY + 3600)
            return
        finally:
            self.profile_busy.discard(username)
        if not self.db.account(username):
            return
        now = time.time()
        if "isn't on TikTok any more" in (self.db.account(username)["last_error"] or ""):
            self.db.update_account(username, last_error=None, error_at=None)  # they're back
        if info.get("hidden"):
            if info.get("signature") and self.db.record_profile(username, "bio", info["signature"], now):
                log.info("[%s] changed their bio", username)
            if info.get("nickname") and self.db.record_profile(username, "name", info["nickname"], now):
                log.info("[%s] changed their name to %r", username, info["nickname"])
            self.db.update_account(username, profile_checked=now,
                                   **{f: info[k] for f, k in (("bio", "signature"), ("nickname", "nickname"))
                                      if info.get(k)})
            return
        if self.db.record_profile(username, "bio", info["signature"], now):
            log.info("[%s] changed their bio", username)
        if info.get("nickname") is not None and self.db.record_profile(username, "name", info["nickname"], now):
            log.info("[%s] changed their name to %r", username, info["nickname"])
        if self.db.profile_history(username, "username"):  # keeps "last seen" fresh once there's a history
            self.db.record_profile(username, "username", username, now)
        self.db.update_account(
            username, profile_checked=now, bio=info["signature"], bio_link=info["bio_link"],
            followers=info["followers"], following=info["following"], hearts=info["hearts"],
            videos=info["videos"], nickname=info["nickname"],
            user_id=info["user_id"], sec_uid=info["sec_uid"],
        )
        self._merge_old_names(username, info["user_id"])

    async def _hidden_profile(self, sess, username: str) -> dict:
        """Their profile page is only for logged-in visitors. The live lookup still gives the name, bio
        and picture (not the follower counts) of anyone who has ever been live; otherwise nothing new."""
        try:
            return {**await tiktok.room_info(sess, username), "hidden": True}
        except tiktok.UserNotFound:
            return {"hidden": True}

    # -- username changes ----------------------------------------------------
    async def _probe_rename(self, sess, username: str) -> None:
        """@username has vanished from TikTok. Look the account up by its permanent ID: if it's there
        under a new name, start following that (raises Renamed). Otherwise raises UserNotFound."""
        a = self.db.account(username)
        if not a or not a["user_id"] or username in self.renaming:
            if username in self.renaming:
                raise Renamed(username)
            return  # never looked up, so no ID: the caller's "not found" stands (probably a typo)
        self.rename_probe[username] = time.time()
        try:
            info = await tiktok.user_by_id(sess, a["user_id"])
        except tiktok.UserNotFound:
            raise tiktok.UserNotFound("@%s isn't on TikTok any more - the account looks deleted or banned" % username) from None
        new = info.get("username")
        if not new or new == username:
            raise tiktok.TikTokError("their profile didn't load (TikTok hiccup?) - trying again later")
        log.info("[%s] changed their username to @%s - following them there", username, new)
        self._queue_rename(username, new)
        raise Renamed(new)

    def _merge_old_names(self, username: str, user_id: str | None) -> None:
        """@username works and has this ID. Any other account with the same ID is an old name of theirs
        (e.g. they were added again under the new name): fold it into this one."""
        if not user_id:
            return
        for old in self.db.same_person(username, user_id):
            if old not in self.renaming:
                log.info("[%s] is the same person as @%s (they changed their username) - merging them", old, username)
                self._queue_rename(old, username)

    def _queue_rename(self, old: str, new: str) -> None:
        if old in self.renaming:
            return
        self.renaming.add(old)
        self._spawn(self._rename(old, new))

    async def _rename(self, old: str, new: str) -> None:
        try:
            # Let anything already running for the old name finish first (a live recording included),
            # so nothing is writing into the folder while it moves.
            while any(u == old for u, _ in self.busy) or old in self.recordings or old in self.profile_busy:
                await asyncio.sleep(5)
            before = self.db.account(old)
            if not before:
                return
            rels = [r["path"] for r in self.db.query("SELECT path FROM files WHERE username = ?", (old,))]
            moved, dropped = await asyncio.to_thread(_move_folder, old, new)
            merged = self.db.move_account(old, new)
            # Thumbnails are cached by file path: carry them across rather than making them again.
            for rel in rels:
                src = media.thumb_path(rel)
                try:
                    os.replace(src, media.thumb_path(new + rel[len(old):]))
                except OSError:
                    pass
            # Profile picture
            try:
                if avatar_path(new).exists():
                    avatar_path(old).unlink(missing_ok=True)
                else:
                    os.replace(avatar_path(old), avatar_path(new))
            except OSError:
                pass
            # Username history on the Info tab: the old name (from when we started watching), then the new
            now = time.time()
            if not any(h["value"] == old for h in self.db.profile_history(new, "username")):
                first = before["added_at"] or now
                self.db.add_profile_row(new, "username", old, first,
                                        max(first, before["profile_checked"] or before["last_posts"] or first))
            self.db.record_profile(new, "username", new, now)
            self.db.update_account(new, renamed_from=old, renamed_at=now, last_error=None, error_at=None,
                                   profile_checked=0, next_live=0, next_posts=0, next_stories=0)
            for d in (self.skip_rooms, self.live_fail, self.live_why, self.avatar_tried, self.live_meta, self.rename_probe):
                d.pop(old, None)
            self.had_room.discard(old)
            for k in [k for k in self.fails if k[0] == old]:
                self.fails.pop(k, None)
            what = "merged into" if merged else "renamed to"
            files = "folder moved" if moved < 0 else f"{moved} file(s) moved" + (f", {dropped} duplicate(s) dropped" if dropped else "")
            log.info("[%s] %s @%s (%s)", old, what, new, files)
            await self._measure(new)
            self._spawn(self._check_profile(new))
            self.poke()
        except Exception:
            log.exception("[%s] couldn't move to the new username @%s", old, new)
            if self.db.account(old):
                self.db.update_account(old, last_error=f"changed username to @{new}, but moving it failed - see the log",
                                       error_at=time.time())
        finally:
            self.renaming.discard(old)

    # -- live --------------------------------------------------------------
    async def _check_live(self, username: str) -> None:
        s = self.db.settings()
        # schedule first, so a failure still backs off
        self.db.update_account(username, next_live=_next(_f(s, "live_interval", 0.5)))
        before = self.db.account(username) or {}
        info = await self._resolve(username)
        if not info["is_live"]:
            self._note_missed(username, before, info["room_id"])
        failing = info["is_live"] and self.live_fail.get(username) == info["room_id"]
        a = self.db.account(username)
        # Clears live and "can't find them" errors; posts and stories clear their own.
        stays = failing or not a or (a["last_error"] or "").startswith(("posts:", "stories:"))
        self.db.update_account(username, last_live=time.time(), is_live=int(info["is_live"]),
                               **({} if stays else {"last_error": None}))
        if info["is_live"]:
            self._set_live_meta(username, info)
        else:
            self.live_meta.pop(username, None)
        if not info["is_live"]:
            self.skip_rooms.pop(username, None)
            self.live_fail.pop(username, None)
        elif self.skip_rooms.get(username) == info["room_id"]:
            pass  # user pressed STOP on this broadcast
        elif username not in self.recordings:
            check_disk(s)
            if not failing:  # same broadcast we already failed on: retry quietly
                log.info("[%s] is LIVE - starting recording", username)
            stamp = time.strftime("%Y%m%d_%H%M%S")
            rec = Recording(username, user_dir(username, "lives") / f"{username}_{stamp}",
                            room_id=info["room_id"])
            self.recordings[username] = rec
            self._spawn(self._record(rec))

    def _note_missed(self, username: str, before: dict, room) -> None:
        """They're not live. TikTok still gives the ID of their latest live, which has its start time in it:
        if that's one we never recorded, say so."""
        room = str(room or "")
        if not room.isdigit() or room == before.get("last_room") or username in self.recordings:
            return
        self.db.update_account(username, last_room=room)
        now, started = time.time(), int(room) >> 32
        if self.skip_rooms.get(username) == room:
            return  # stopped by the user
        if not now - 7 * 86400 < started < now \
                or started < max(before.get("added_at") or 0, before.get("lives_from") or 0) \
                or started <= self.db.last_recorded(username):
            return
        failed_room, why = self.live_why.pop(username, ("", ""))
        last = before.get("last_live") or 0
        if failed_room != room:
            why = ""
            if last and now - last > max(600, 180 * _f(self.db.settings(), "live_interval", 0.5)):
                def clock(t):
                    return time.strftime("%H:%M on %-d %b", time.localtime(t))
                why = f"no live check got through between {clock(last)} and {clock(now)}"
            elif before.get("last_room"):  # (unknown for lives from before this was kept track of)
                why = "it was over before the next check"
        self.db.add_missed(username, room, started, why)
        log.warning("[%s] missed a live that started %s%s", username,
                    time.strftime("%Y-%m-%d %H:%M", time.localtime(started)), f": {why}" if why else "")

    async def _refresh_live_meta(self, username: str) -> None:
        s = self.db.settings()
        self.db.update_account(username, next_live=_next(_f(s, "live_interval", 0.5)))
        async with tiktok.new_session(s["proxy"]) as sess:
            info = await tiktok.room_info(sess, username)
        if info["is_live"]:
            self._set_live_meta(username, info)

    def _set_live_meta(self, username: str, info: dict) -> None:
        """Details for the "Currently LIVE" box. TikTok hides the start time and viewer count of 18+
        lives from logged-out requests; then count from when we first saw the broadcast instead."""
        prev = self.live_meta.get(username) or {}
        started, viewers = info.get("live_started"), info.get("viewers")
        approx = not started
        if approx:
            same = prev.get("room") == info.get("room_id")
            started = prev.get("started") if same and prev.get("started") else time.time()
            viewers = None  # reported as 0, which isn't true
        self.live_meta[username] = {"started": started, "approx": approx, "viewers": viewers,
                                    "checked": time.time(), "room": info.get("room_id")}

    async def _record(self, rec: Recording) -> None:
        u = rec.username
        s = self.db.settings()
        kept = 0
        # Same broadcast we already failed on: keep retrying, but don't fill the log every time.
        quiet = self.live_fail.get(u) == rec.room_id
        try:
            try:
                plans = await self._recorder_plans(rec, s["proxy"])
            except tiktok.TikTokError as e:
                if not quiet:
                    log.warning("[%s] live: can't record: %s", u, e)
                self._live_failed(u, rec, f"live: {e}")
                return
            problem, tried = "", []
            for n, (how, cmd) in enumerate(plans):
                if rec.stopping:
                    problem = ""
                    break
                began = time.time()
                code, errors = await self._run_recorder(rec, cmd, quiet)
                if rec.stopping or rec.size() >= 200_000:
                    problem = ""
                    log.info("[%s] recording ended (exit %s, %.0f min, %.1f MB)", u, code,
                             (time.time() - rec.started) / 60, rec.size() / 1e6)
                    break
                problem = errors[-1] if errors else f"exit {code}"
                if time.time() - began > 20:  # connected but no video ever arrived: not a refusal
                    problem = errors[-1] if errors else "no video arrived from the stream"
                    tried.append(problem)
                    for p in rec.stem.parent.glob(rec.stem.name + ".*"):
                        p.unlink(missing_ok=True)
                    break
                tried.append(problem)
                for p in rec.stem.parent.glob(rec.stem.name + ".*"):  # a few bytes from the failed try
                    p.unlink(missing_ok=True)
                if n + 1 < len(plans) and not quiet:
                    log.info("[%s] live: %s didn't work (%s) - trying %s", u, how, problem[:120], plans[n + 1][0])
            # The stream isn't there at all: normal for a moment as a live starts, pauses or ends, because
            # TikTok's "is live" flag lags behind. So see if it's over, and only complain if it carries on.
            missing = bool(problem) and any("404 Not Found" in t for t in tried)
            if missing and await self._live_over(rec, s["proxy"]):
                log.info("[%s] live: it had already ended", u)
                self.live_why[u] = (rec.room_id or "", "it ended just as recording started")
                self.live_fail.pop(u, None)
                if self.db.account(u):
                    self.db.update_account(u, is_live=0, last_error=None, error_at=None)
            elif missing and not quiet:
                log.info("[%s] live: TikTok says they're live, but the stream isn't there (yet?) - trying again", u)
                self.live_fail[u] = rec.room_id or ""
            elif problem:
                # The last try is yt-dlp, which only says that ffmpeg failed: go by the most telling one.
                if missing:
                    msg = ("TikTok says they're live, but the stream isn't there (404 Not Found). They may have "
                           "paused or just ended it. Trying again about every half minute.")
                elif any("403" in t or "Forbidden" in t for t in tried):
                    msg = ("TikTok's video server refused the stream (403 Forbidden). This happens with some "
                           "18+ lives: check the cookies in Settings are from an 18+ account that can watch "
                           "this live. Still trying.")
                else:
                    msg = f"the stream stopped straight away ({tried[0][:160]}). Still trying."
                if not quiet:
                    log.warning("[%s] live: couldn't record: %s", u, msg)
                self._live_failed(u, rec, f"live: {msg}")
            else:
                self.live_fail.pop(u, None)
            files = [p for p in rec.stem.parent.glob(rec.stem.name + ".*") if p.is_file()]
            for p in files:
                if p.stat().st_size < 200_000:  # aborted start, nothing useful
                    p.unlink(missing_ok=True)
                    continue
                kept += 1
                await self._finalise(p, s["remux_lives"] == "1")
            if kept:
                if rec.room_id and self.db.account(u):
                    self.db.update_account(u, last_room=str(rec.room_id))  # got (some of) this one
                self.db.bump(u, "n_lives", kept)
                await self._measure(u)
        finally:
            self.recordings.pop(u, None)
            if self.db.account(u):
                if kept or rec.stopping:
                    # Re-check soon: they may still be live (stream hiccup) or we'll see them go offline.
                    nxt = time.time() + 20
                else:
                    # Nothing recorded (blocked, region-locked, stream not ready): don't retry in a tight loop.
                    nxt = _next(_f(s, "live_interval", 0.5))
                self.db.update_account(u, next_live=nxt)
            self.poke()

    async def _live_over(self, rec: Recording, proxy: str) -> bool:
        """Has this broadcast ended? Asked a few seconds after its stream turned out to be missing."""
        await asyncio.sleep(5)
        try:
            async with tiktok.new_session(proxy) as sess:
                info = await tiktok.room_info(sess, rec.username)
        except Exception:
            return False  # couldn't tell: the next check will
        return not info["is_live"] or info["room_id"] != rec.room_id

    def _live_failed(self, u: str, rec: Recording, error: str) -> None:
        """Remember we couldn't record this broadcast, and say why on the account and in the live box."""
        self.live_fail[u] = rec.room_id or ""
        self.live_why[u] = (rec.room_id or "", error.removeprefix("live: "))
        if self.db.account(u):
            self.db.update_account(u, last_error=error[:300], error_at=time.time())

    async def _run_recorder(self, rec: Recording, cmd: list[str], quiet: bool) -> tuple[int, list[str]]:
        """Run one recorder process to the end. Returns (exit code, its error lines)."""
        u = rec.username
        is_ytdlp = cmd[0] == sys.executable
        rec.proc = await asyncio.create_subprocess_exec(
            *cmd, env=tiktok.ytdlp_env(),
            stdin=asyncio.subprocess.DEVNULL if is_ytdlp else asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,  # own process group, so STOP reaches ffmpeg too
            preexec_fn=_default_signals,
        )
        errors: list[str] = []
        began = time.time()
        held: list[str] = []  # lines from the first few seconds: dropped if this try is refused outright
        assert rec.proc.stdout
        async for raw in rec.proc.stdout:
            line = raw.decode(errors="replace").strip()
            if line.startswith("ERROR") or (line and not is_ytdlp):
                errors.append(line.removeprefix("ERROR: "))
                if quiet:
                    continue
                if time.time() - began < 5:
                    held.append(line)
                else:
                    for h in held:
                        log.warning("[%s] live: %s", u, h[:300])
                    held.clear()
                    log.warning("[%s] live: %s", u, line[:300])
        code = await rec.proc.wait()
        if held and (rec.size() >= 200_000 or time.time() - began >= 5):
            for h in held:  # it did run: keep its early messages
                log.warning("[%s] live: %s", u, h[:300])
        return code, errors

    async def _recorder_plans(self, rec: Recording, proxy: str) -> list[tuple[str, list[str]]]:
        """Ways to record this live, best first. Each fails within a second if TikTok refuses it,
        and the next is tried: the best stream with ffmpeg, then (for 18+ lives) with the cookies,
        then the other stream format, then yt-dlp doing the recording itself.

        ffmpeg alone is preferred: keeping yt-dlp running for the whole live costs ~55 MB of RAM per
        recording just to babysit ffmpeg. SOCKS proxies aren't supported by ffmpeg, so those use yt-dlp.
        """
        url_tpl = f"https://www.tiktok.com/@{rec.username}/live"
        fmt = ["-f", "b[vcodec!=?none]"]  # never the audio-only stream
        cap = live_quality(self.db.account(rec.username) or {}, self.db.settings())
        if cap.isdigit():  # best at or below that (yt-dlp's "res" is the short side), else the nearest
            fmt += ["-S", f"res:{cap}"]
        ffmpeg = shutil.which("ffmpeg")
        login = False

        def via_ytdlp(with_login: bool) -> tuple[str, list[str]]:
            return ("yt-dlp" + (" with your cookies" if with_login and tiktok.has_cookies() else ""),
                    [*tiktok.ytdlp_cmd(proxy, with_login), "--no-part", *fmt, "-o", f"{rec.stem}.%(ext)s", url_tpl])

        if not ffmpeg or (proxy and not proxy.startswith("http")):
            return [via_ytdlp(False)]
        streams: list[tuple[str, str]] = []
        headers = {"User-Agent": tiktok.LIVE_UA, "Referer": "https://www.tiktok.com/",
                   "Origin": "https://www.tiktok.com"}
        if rec.room_id:
            # Our own lookup: one HTTP request, and it uses the room id we already have.
            try:
                try:
                    async with tiktok.new_session(proxy) as sess:
                        streams = await tiktok.live_stream_urls(sess, rec.room_id)
                except tiktok.LoginRequired:
                    if not tiktok.has_cookies():
                        raise
                    # 18+ / logged-in-only live: this is the one place lives use the cookies.
                    login = True
                    async with tiktok.new_session(proxy, login=True) as sess:
                        streams = await tiktok.live_stream_urls(sess, rec.room_id)
            except tiktok.LoginRequired:
                raise
            except Exception as e:
                log.info("[%s] live: direct stream lookup failed (%s), asking yt-dlp", rec.username, e)
        if not streams:
            code, out, errors = await tiktok.run_ytdlp(
                [*fmt, "--print", "%(url)s", "--print", "%(http_headers)j", url_tpl], rec.username, proxy,
                raw=True)
            if code != 0 or len(out) < 2 or not out[-2].startswith("http"):
                err = errors[-1] if errors else f"yt-dlp exit {code}"
                raise tiktok.TikTokError(f"could not get the stream URL: {err.removeprefix('ERROR: ')}"[:300])
            streams = [(out[-2], "")]
            headers = json.loads(out[-1] or "{}") or headers
        streams = tiktok.cap_streams(streams, cap)
        rec.quality = streams[0][1] or None

        def ffmpeg_cmd(stream: str, cookie: str = "") -> list[str]:
            cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y"]  # no -nostdin: STOP sends 'q'
            if headers.get("User-Agent"):
                cmd += ["-user_agent", headers["User-Agent"]]
            extra = "".join(f"{k}: {v}\r\n" for k, v in headers.items() if k != "User-Agent")
            if cookie:
                extra += f"Cookie: {cookie}\r\n"
            if extra:
                cmd += ["-headers", extra]
            if proxy:
                cmd += ["-http_proxy", proxy]
            if ".m3u8" not in stream:
                cmd += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"]
            # Give up if the CDN goes silent for 30 s (stream ended without closing the connection).
            cmd += ["-rw_timeout", "30000000", "-i", stream, "-map", "0:v?", "-map", "0:a?", "-c", "copy",
                    "-f", "mpegts", f"{rec.stem}.ts"]
            return cmd

        def fmt_name(url: str) -> str:
            return "HLS" if ".m3u8" in url else "FLV"

        best = streams[0][0]
        plans = [(f"the {fmt_name(best)} stream", ffmpeg_cmd(best))]
        cookie = tiktok.cookie_header() if login else ""
        if cookie:
            plans.append((f"the {fmt_name(best)} stream with your cookies", ffmpeg_cmd(best, cookie)))
        other = next((url for url, _ in streams if fmt_name(url) != fmt_name(best)), None)
        if other:
            plans.append((f"the {fmt_name(other)} stream", ffmpeg_cmd(other, cookie)))
        plans.append(via_ytdlp(login))
        return plans

    async def _finalise(self, src: Path, remux: bool) -> None:
        """Lives are recorded as MPEG-TS (crash-safe); the SOCKS-proxy fallback via yt-dlp may leave
        TS/FLV, sometimes with an .mp4 name. Detect the real container, then remux to .mp4 or rename."""
        ffprobe, ffmpeg = shutil.which("ffprobe"), shutil.which("ffmpeg")
        if not ffprobe or not ffmpeg:
            return
        p = await asyncio.create_subprocess_exec(
            ffprobe, "-v", "error", "-show_entries", "format=format_name", "-of", "csv=p=0", str(src),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        fmt = (await p.communicate())[0].decode().strip()
        if fmt not in ("mpegts", "flv"):
            return  # already a proper mp4 (or unreadable - leave it alone)
        if not remux:
            want = src.with_suffix(".ts" if fmt == "mpegts" else ".flv")
            if want != src:
                os.replace(src, want)
            return
        dst = src.with_suffix(".mp4")
        tmp = src.with_name(src.stem + ".remux.mp4")
        p = await asyncio.create_subprocess_exec(
            ffmpeg, "-nostdin", "-loglevel", "error", "-y", "-i", str(src), "-c", "copy",
            "-movflags", "+faststart", str(tmp),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
        _, err = await p.communicate()
        if p.returncode == 0 and tmp.exists() and tmp.stat().st_size > 0:
            os.replace(tmp, dst)
            if src != dst:
                src.unlink(missing_ok=True)
            log.info("remuxed %s (%s) -> %s", src.name, fmt, dst.name)
        else:
            tmp.unlink(missing_ok=True)
            log.warning("remux failed for %s (kept original): %s", src.name, err.decode()[-300:])

    # -- posts -------------------------------------------------------------
    async def _check_posts(self, username: str, backfill: bool = False) -> bool | None:
        s = self.db.settings()
        self.db.update_account(username, next_posts=_next(_f(s, "posts_interval", 5)))
        check_disk(s)
        a = self.db.account(username)
        if not a:
            return
        if not a["sec_uid"]:
            await self._resolve(username)
            a = self.db.account(username)
        elif self._avatar_due(username):  # accounts with lives off never get resolved otherwise
            try:
                await self._resolve(username)
            except Exception:
                pass
        first = not a["posts_initialized"]
        window = int(_f(s, "recent_window", 1))
        limit = post_limit(a, s) if (first or backfill) else window
        # prefer the stable secUid form; the @url form needs a page scrape that breaks more often
        target = f"tiktokuser:{a['sec_uid']}" if a["sec_uid"] else f"https://www.tiktok.com/@{username}"
        posts_dir = user_dir(username, "posts")
        # Backfill uses a fresh, empty archive so posts that were only *marked* as skipped get
        # fetched; anything already on disk is still skipped because its filename exists.
        archive = posts_dir / ".backfill-archive.txt" if backfill else config.ARCHIVE_PATH
        if backfill:
            archive.unlink(missing_ok=True)
        before = {str(p) for p in posts_dir.iterdir()} if backfill else set()
        args = [
            "--download-archive", str(archive),
            "-f", tiktok.VIDEO_ONLY,  # slideshows fail here and are saved as images instead
            "--print", "after_move:filepath",
            "--print", tiktok.META_TEMPLATE,  # caption + counts of each saved post
            "-o", str(posts_dir / "%(upload_date)s_%(id)s.%(ext)s"),
        ]
        meta: dict[str, dict] = {}
        if limit > 0:
            args += ["--playlist-end", str(int(limit))]
        login = bool(a["needs_login"])
        async with self.limiter:
            what = "backfilling latest %s posts" % (limit or "all") if backfill else "checking posts"
            log.info("[%s] %s%s", username, what, " (first run)" if first and not backfill else "")
            code, saved, errors = await tiktok.run_ytdlp(args + [target], username, s["proxy"], login=login,
                                                         meta=meta)
            if (not login and not saved and tiktok.has_cookies()
                    and any(tiktok.LOGIN_RE.search(e) for e in errors)):
                # Private account: from now on this account (and only this one) uses the cookies.
                log.info("[%s] private account - using your cookies for it from now on", username)
                login = True
                self.db.update_account(username, needs_login=1)
                code, saved, errors = await tiktok.run_ytdlp(args + [target], username, s["proxy"], login=True,
                                                             meta=meta)
            saved = [p for p in saved if p not in before]
            photo_ids = [m.group(1) for e in errors for m in [tiktok.NO_FORMATS_RE.search(e)] if m]
            n_photos = (await self._save_photo_posts(username, photo_ids, s["proxy"], login)
                        if photo_ids else 0)
            # Older versions saved only the sound of slideshows: fetch their photos too (a few per check).
            repaired = 0
            if missing := self._sound_only_posts(username):
                repaired = await self._save_photo_posts(username, missing, s["proxy"], login)
                if repaired:
                    log.info("[%s] fetched the photos of %d older slideshow(s)", username, repaired)
            if backfill:
                self._merge_archive(archive)
            elif first and 0 < limit < window:
                # Mark older posts inside the scan window as done, so the next check
                # doesn't backfill them and ignore the "initial posts" setting.
                await self._archive_only(target, limit + 1, window, username, s["proxy"], login)
        for item_id, m in meta.items():
            self.db.save_caption(username, "posts", item_id, m)
        errors = [e for e in errors if not (tiktok.NO_FORMATS_RE.search(e) or tiktok.NO_POSTS_RE.search(e))]
        total = len(saved) + n_photos
        if total:
            self.db.bump(username, "n_posts", total)
        fields = {"last_posts": time.time()}
        if not errors or total:
            fields["posts_initialized"] = 1
            now = self.db.account(username) or {}
            if not (now.get("last_error") or "").startswith(("stories:", "live:") if now.get("do_lives") else "stories:"):
                fields["last_error"] = None
        blip = False
        if errors and not total:
            why, blip = tiktok.explain_ytdlp_error(errors[-1])
            if blip and not backfill and username not in self.post_blips:
                # Usually fine a few minutes later: try again soon, and only complain if that fails too.
                self.post_blips.add(username)
                fields["next_posts"] = min(time.time() + 300, _next(_f(s, "posts_interval", 5)))
                log.info("[%s] posts: %s - trying again in a few minutes", username, why)
            else:
                fields["last_error"] = f"posts: {why}"[:300]
                fields["error_at"] = time.time()
        if not blip:
            self.post_blips.discard(username)
        self.db.update_account(username, **fields)
        if total:
            log.info("[%s] %d new post(s)", username, total)
        if total or repaired:
            await self._measure(username)
        return not errors or bool(total)

    @staticmethod
    def _merge_archive(extra: Path) -> None:
        """Append IDs from a temporary yt-dlp archive into the main one, then delete it."""
        try:
            new = extra.read_text().splitlines()
        except OSError:
            return
        try:
            have = set(config.ARCHIVE_PATH.read_text().splitlines())
        except OSError:
            have = set()
        add = [line for line in new if line.strip() and line not in have]
        if add:
            with open(config.ARCHIVE_PATH, "a") as f:
                f.writelines(line + "\n" for line in add)
        extra.unlink(missing_ok=True)

    async def _archive_only(self, target: str, start: int, end: int, username: str, proxy: str,
                            login: bool = False) -> None:
        proc = await asyncio.create_subprocess_exec(
            *tiktok.ytdlp_cmd(proxy, login), "--flat-playlist", "--playlist-items", f"{start}:{end}",
            "--print", "id", target,
            env=tiktok.ytdlp_env(), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await proc.communicate()
        ids = [x for x in out.decode().split() if x.isdigit()]
        if ids:
            with open(config.ARCHIVE_PATH, "a") as f:
                f.writelines(f"tiktok {i}\n" for i in ids)
            log.info("[%s] skipped %d older post(s) (initial posts limit)", username, len(ids))

    def _sound_only_posts(self, username: str, most: int = 10) -> list[str]:
        """Slideshows with only their sound on disk; each one is tried at most once a day."""
        now, out = time.time(), []
        for g in media.items(self.db, username):
            if g["kind"] == "posts" and g["type"] == "audio" and g["id"] \
                    and now - self.photo_retry.get(g["id"], 0) > 86400:
                self.photo_retry[g["id"]] = now
                out.append(g["id"])
                if len(out) >= most:
                    break
        return out

    async def _save_photo_posts(self, username: str, ids: list[str], proxy: str, login: bool = False) -> int:
        """Slideshow posts: yt-dlp finds no video, so scrape the images ourselves."""
        n = 0
        outdir = user_dir(username, "posts")
        async with tiktok.new_session(proxy, login) as sess:
            for item_id in ids:
                if any(outdir.glob(f"*_{item_id}_01.*")):
                    continue  # already have this slideshow
                try:
                    it = await tiktok.item_detail(sess, username, item_id)
                    day = time.strftime("%Y%m%d", time.localtime(int(it.get("createTime") or time.time())))
                    if not await self._save_images(sess, username, it, outdir / f"{day}_{item_id}"):
                        raise tiktok.TikTokError("no images in item")
                    self.db.save_caption(username, "posts", item_id, tiktok.item_meta(it))
                    # record in yt-dlp's archive so it skips this post from now on
                    with open(config.ARCHIVE_PATH, "a") as f:
                        f.write(f"tiktok {item_id}\n")
                    n += 1
                except Exception as e:
                    log.warning("[%s] photo post %s failed: %s", username, item_id, e)
        return n

    async def _save_images(self, sess, username: str, it: dict, stem: Path) -> int:
        images = ((it.get("imagePost") or {}).get("images")) or []
        saved = 0
        for i, img in enumerate(images, 1):
            urls = (img.get("imageURL") or {}).get("urlList") or []
            if not urls:
                continue
            p = await tiktok.fetch_to(sess, urls[0], stem.with_name(f"{stem.name}_{i:02d}"), "jpg")
            log.info("[%s] saved %s", username, p.name)
            saved += 1
        return saved

    # -- stories -----------------------------------------------------------
    async def _check_stories(self, username: str) -> None:
        s = self.db.settings()
        self.db.update_account(username, next_stories=_next(_f(s, "stories_interval", 5)))
        check_disk(s)
        a = self.db.account(username)
        if not a:
            return
        uid = a["user_id"] or (await self._resolve(username))["user_id"]
        login = bool(a["needs_login"])  # only private accounts' stories are fetched logged in
        new = 0
        async with self.limiter, tiktok.new_session(s["proxy"], login) as sess:
            items = await tiktok.story_items(sess, uid)
            outdir = user_dir(username, "stories")
            for it in items:
                sid = str(it.get("id") or "")
                if not sid or self.db.seen(username, "story", sid):
                    continue
                day = time.strftime("%Y%m%d", time.localtime(int(it.get("createTime") or time.time())))
                stem = outdir / f"{day}_{sid}"
                try:
                    await self._save_story(sess, username, it, stem, s["proxy"], login)
                    self.db.mark_seen(username, "story", sid)
                    self.db.save_caption(username, "stories", sid, tiktok.item_meta(it))
                    new += 1
                except Exception as e:
                    log.warning("[%s] story %s failed: %s", username, sid, e)
        if new:
            self.db.bump(username, "n_stories", new)
            log.info("[%s] %d new story item(s)", username, new)
            await self._measure(username)
        a = self.db.account(username)
        self.db.update_account(username, last_stories=time.time(), **(
            {"last_error": None} if a and (a["last_error"] or "").startswith("stories:") else {}))

    async def _save_story(self, sess, username: str, it: dict, stem: Path, proxy: str,
                          login: bool = False) -> None:
        if (it.get("imagePost") or {}).get("images"):
            if not await self._save_images(sess, username, it, stem):
                raise tiktok.TikTokError("no image URLs")
            return
        video = it.get("video") or {}
        url = video.get("playAddr") or video.get("downloadAddr")
        if url:
            p = await tiktok.fetch_to(sess, url, stem, "mp4")
            log.info("[%s] saved story %s", username, p.name)
            return
        # Fall back to yt-dlp on the item's normal video URL
        code, saved, errors = await tiktok.run_ytdlp(
            ["--print", "after_move:filepath", "-f", tiktok.VIDEO_ONLY, "-o", f"{stem}.%(ext)s",
             f"https://www.tiktok.com/@{username}/video/{it['id']}"],
            username, proxy, login=login,
        )
        if not saved:
            raise tiktok.TikTokError(errors[-1] if errors else f"yt-dlp exit {code}")

    # -- yt-dlp self update ------------------------------------------------
    async def _ytdlp_updater(self) -> None:
        while True:
            if config.YTDLP_AUTO_UPDATE:
                await self._update_ytdlp()
            self.ytdlp_version = await tiktok.ytdlp_version()
            log.info("yt-dlp version %s", self.ytdlp_version)
            await asyncio.sleep(24 * 3600)

    async def _update_ytdlp(self) -> None:
        """TikTok breaks yt-dlp often; keep a fresh copy in /config without rebuilding the image."""
        new = config.YTDLP_DIR.with_name(".ytdlp-new")
        shutil.rmtree(new, ignore_errors=True)
        p = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
            "--no-deps", "--upgrade", "--target", str(new), "yt-dlp",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
        _, err = await p.communicate()
        if p.returncode == 0 and (new / "yt_dlp").is_dir():
            old = config.YTDLP_DIR.with_name(".ytdlp-old")
            shutil.rmtree(old, ignore_errors=True)
            if config.YTDLP_DIR.exists():
                os.replace(config.YTDLP_DIR, old)
            os.replace(new, config.YTDLP_DIR)
            shutil.rmtree(old, ignore_errors=True)
        else:
            shutil.rmtree(new, ignore_errors=True)
            log.warning("yt-dlp self-update failed (using bundled copy): %s", err.decode()[-200:])

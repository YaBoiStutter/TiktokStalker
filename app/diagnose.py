"""The diagnostic report: one text file with everything useful for working out what's wrong, and no secrets."""
from __future__ import annotations

import asyncio
import platform
import re
import shutil
import time
from http.cookiejar import MozillaCookieJar

import curl_cffi

from . import config, logbuf, tiktok
from .stats import size

PERIODS = {"24": "Last 24 hours", "72": "Last 3 days", "168": "Last 7 days"}
MAX_LOG = 20_000_000  # characters; the newest are kept


def _span(seconds: float) -> str:
    s = int(abs(seconds))
    return f"{s}s" if s < 60 else f"{s // 60}m" if s < 3600 else f"{s // 3600}h{s % 3600 // 60:02d}m" if s < 86400 \
        else f"{s // 86400}d{s % 86400 // 3600}h"


def _ago(ts) -> str:
    return "never" if not ts else _span(time.time() - ts) + (" ago" if ts <= time.time() else " ahead")


def _jar() -> list:
    if not tiktok.has_cookies():
        return []
    jar = MozillaCookieJar(str(config.COOKIES_PATH))
    jar.load(ignore_discard=True, ignore_expires=True)
    return [c for c in jar if "tiktok" in c.domain]


def redactor():
    """A function that blanks anything private in a piece of text: cookie values, proxy logins, the made-up
    admin password from the log, signed link parameters and visitors' addresses."""
    try:
        values = sorted({c.value for c in _jar() if c.value and len(c.value) >= 8}, key=len, reverse=True)
    except Exception:
        values = []
    rules = [
        (re.compile(r"(using a random one for this run: )\S+"), r"\1[hidden]"),
        (re.compile(r"(\w+://)[^\s/@]+@"), r"\1[hidden]@"),
        (re.compile(r"(https?://[^\s?\"'<>]+)\?[^\s\"'<>)]+"), r"\1?[hidden]"),
        (re.compile(r"(failed login from )\S+"), r"\1[hidden]"),
    ]
    if values:
        rules.insert(0, (re.compile("|".join(map(re.escape, values))), "[cookie]"))

    def clean(text: str) -> str:
        for rx, to in rules:
            text = rx.sub(to, text)
        return text
    return clean


def _cookies() -> str:
    try:
        jar = _jar()
    except Exception as e:
        return f"cookies.txt is there but can't be read ({type(e).__name__})"
    if not jar:
        return "none"
    login = [c for c in jar if c.name == "sessionid" and c.value]
    if not login:
        state = "NO login cookie (sessionid) - exported while logged out?"
    elif login[0].expires and login[0].expires < time.time():
        state = f"login EXPIRED {_ago(login[0].expires)}"
    else:
        state = "login runs out in " + _span(login[0].expires - time.time()) if login[0].expires else "login has no end date"
    return f"{len(jar)} TikTok cookies, saved {_ago(config.COOKIES_PATH.stat().st_mtime)}, {state}"


def _memory() -> str:
    def read(name):
        try:
            v = open(f"/sys/fs/cgroup/{name}").read().strip()
            return size(int(v)) if v.isdigit() else "no limit"
        except OSError:
            return "?"
    kills = "?"
    try:
        kills = next((x.split()[1] for x in open("/sys/fs/cgroup/memory.events") if x.startswith("oom_kill ")), "?")
    except OSError:
        pass
    return f"{read('memory.current')} in use, peak {read('memory.peak')}, limit {read('memory.max')}, " \
           f"killed for running out: {kills}"


async def _connection(proxy: str) -> list[str]:
    """Try each thing the app asks TikTok for, logged out, on TikTok's own account."""
    async def attempt(name, coro):
        t = time.time()
        try:
            result = "ok - " + await asyncio.wait_for(coro, 25)
        except asyncio.TimeoutError:
            result = "FAILED - no answer in 25s"
        except Exception as e:
            result = f"FAILED - {type(e).__name__}: {e}"[:300]
        return f"  {name:<14} {result} ({time.time() - t:.1f}s)"

    async def live():
        async with tiktok.new_session(proxy) as s:
            return "found @tiktok, " + ("live" if (await tiktok.room_info(s, "tiktok"))["is_live"] else "not live")

    async def profile():
        async with tiktok.new_session(proxy) as s:
            return f"{(await tiktok.user_detail(s, 'tiktok'))['followers']} followers"

    async def stories():
        async with tiktok.new_session(proxy) as s:
            return f"{len(await tiktok.story_items(s, '107955'))} stories"

    async def posts():
        code, out, errors = await tiktok.run_ytdlp(
            ["--flat-playlist", "--playlist-end", "3", "--print", "id",
             "tiktokuser:MS4wLjABAAAAv7iSuuXDJGDvJkmH_vz1qkDZYo1apxgzaxdBSeIuPiM"], "diagnostics", proxy, raw=True)
        if errors or code:
            raise tiktok.TikTokError(errors[-1] if errors else f"yt-dlp exit {code}")
        return f"{len(out)} posts listed"
    return list(await asyncio.gather(attempt("Live lookup", live()), attempt("Profile page", profile()),
                                     attempt("Stories", stories()), attempt("Posts (yt-dlp)", posts())))


async def report(db, worker, hours: int) -> str:
    now, s = time.time(), db.settings()
    clean = redactor()
    checks = await _connection(s["proxy"])
    out = [f"TikTok Stalker diagnostic report, {time.strftime('%Y-%m-%d %H:%M:%S %Z')}",
           "Passwords, cookies and link signatures are left out. It does list the accounts you watch.", "",
           "== App ==",
           f"Version {config.APP_VERSION}, yt-dlp {worker.ytdlp_version}, curl_cffi {curl_cffi.__version__}, "
           f"Python {platform.python_version()}, {platform.machine()}",
           f"Running for {_span(now - worker.started)}", f"Memory: {_memory()}"]
    try:
        out.append(f"Downloads disk: {size(shutil.disk_usage(config.DOWNLOAD_DIR).free)} free")
    except OSError as e:
        out.append(f"Downloads disk: can't be read ({e})")
    out.append("Downloads folder: " + ("not counted yet" if worker.total_bytes is None else size(worker.total_bytes)))
    out.append(f"Cookies: {_cookies()}")
    out += ["", "== Connection test (just now) =="] + checks

    out += ["", "== Settings =="]
    for k in config.DEFAULT_SETTINGS:
        out.append(f"  {k} = {('set' if s[k] else 'none') if k == 'proxy' else s[k]}")

    out += ["", "== Lives =="]
    down = worker.live_down()
    out.append("Live checks: " + (f"NOT WORKING since {_ago(down['since'])}: {down['why']}" if down else "ok"))
    for r in worker.recordings.values():
        out.append(f"  recording @{r.username} for {_span(now - r.started)}, {size(r.size())}, {r.quality or '?'}")
    for u, room in worker.live_fail.items():
        out.append(f"  couldn't record @{u} (room {room})")
    for u, room in worker.skip_rooms.items():
        out.append(f"  stopped by you: @{u} (room {room})")
    if worker.refused_since:
        out.append(f"  being turned away right now, for {_span(now - worker.refused_since)}")
    for m in db.missed(days=7):
        out.append(f"  missed @{m['username']} {time.strftime('%Y-%m-%d %H:%M', time.localtime(m['started']))}: "
                   f"{m['why'] or 'reason not known'}")
    out.append("Checks since the last hourly summary: " + (worker.tally_text() or "none yet"))

    accts = db.accounts()
    out += ["", f"== Accounts ({len(accts)}) ==",
            "P/S/L = posts, stories and lives switched on. Times are the last check that worked, then the next one due."]
    for a in accts:
        flags = "".join(c if a[f] else "-" for c, f in (("P", "do_posts"), ("S", "do_stories"), ("L", "do_lives")))
        notes = [n for n, on in (("PAUSED", not a["enabled"]), ("LIVE", a["is_live"]), ("uses login", a["needs_login"]),
                                 (f"was @{a['renamed_from']}", a["renamed_from"])) if on]
        notes += [f"{kind} failed {n}x in a row" for (u, kind), n in worker.fails.items() if u == a["username"]]
        out.append(f"@{a['username']} {flags} | posts {_ago(a['last_posts'])} / {_ago(a['next_posts'])}"
                   f" | stories {_ago(a['last_stories'])} / {_ago(a['next_stories'])}"
                   f" | live {_ago(a['last_live'])} / {_ago(a['next_live'])}"
                   f" | {a['n_posts']}p {a['n_stories']}s {a['n_lives']}l" + (" | " + ", ".join(notes) if notes else ""))
        if a["last_error"]:
            out.append(f"    error {_ago(a['error_at'])}: {a['last_error']}")

    lines = await asyncio.to_thread(logbuf.since, now - hours * 3600)
    out += ["", f"== Log, {PERIODS[str(hours)].lower()} ({len(lines)} lines, oldest first) =="]

    def finish() -> str:
        text = "\n".join(lines)
        if len(text) > MAX_LOG:
            text = "(cut to the newest part)\n" + text[-MAX_LOG:]
        return clean("\n".join(out) + "\n" + text + "\n")
    return await asyncio.to_thread(finish)

from __future__ import annotations

import asyncio
import hashlib
import hmac
import io
import logging
import re
import secrets
import shutil
import time
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urlparse

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.templating import Jinja2Templates

from . import appearance, config, diagnose, holidays, logbuf, media, stats, tiktok, trim, updates, watch
from .db import DB
from .tiktok import normalize_username
from .worker import Worker, avatar_path, live_quality, post_limit, scan_user

log = logging.getLogger("web")
HERE = Path(__file__).parent

config.ensure_dirs()
PASSWORD = config.ADMIN_PASSWORD
if PASSWORD.strip().lower() in ("", "change-me", "changeme", "password"):
    # Never run with the example password from the README / compose files.
    PASSWORD = secrets.token_urlsafe(9)
    logging.getLogger().warning("ADMIN_PASSWORD is not set (or is still the example) - using a random one for this "
                                "run: %s  Set ADMIN_PASSWORD in your compose file.", PASSWORD)
# Sessions remember which password they logged in with: change it and everyone is logged out.
PW_MARK = hashlib.sha256((config.secret_key() + "\0" + PASSWORD).encode()).hexdigest()[:20]
_failed: dict[str, list[float]] = {}  # ip -> recent failed login times
MAX_FAILS, FAIL_WINDOW = 10, 15 * 60

db = DB()
worker = Worker(db)


@asynccontextmanager
async def lifespan(app):
    db.note_version(config.APP_VERSION)
    task = asyncio.create_task(worker.run())
    yield
    await worker.shutdown()
    task.cancel()


templates = Jinja2Templates(directory=HERE / "templates")


# ------------------------------------------------------------- helpers ----

def ago(ts) -> str:
    if not ts:
        return "never"
    d = time.time() - float(ts)
    future = d < 0
    d = abs(d)
    if d < 60:
        s = f"{int(d)}s"
    elif d < 3600:
        s = f"{int(d // 60)}m"
    elif d < 86400:
        s = f"{int(d // 3600)}h{int(d % 3600 // 60):02d}m"
    else:
        s = f"{int(d // 86400)}d"
    return f"in {s}" if future else f"{s} ago"


def hms(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def duration(seconds) -> str:
    """Video length: 0:15, 3:07, 1:02:33."""
    if seconds is None:
        return ""
    s = int(round(float(seconds)))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def resolution(info: dict | None) -> str:
    if not info or not info.get("width") or not info.get("height"):
        return ""
    return f"{min(info['width'], info['height'])}p"


def day(ts) -> str:
    return time.strftime("%-d %b %Y", time.localtime(float(ts))) if ts else ""


def stamp(ts) -> str:
    return time.strftime("%-d %b %Y, %H:%M", time.localtime(float(ts))) if ts else ""


templates.env.filters["ago"] = ago
templates.env.filters["size"] = stats.size
templates.env.filters["hms"] = hms
templates.env.filters["duration"] = duration
templates.env.filters["resolution"] = resolution
templates.env.filters["day"] = day
templates.env.filters["big"] = lambda n: big(n)
templates.env.filters["clock"] = lambda ts: time.strftime("%a %-d %b, %H:%M", time.localtime(ts))
templates.env.filters["num"] = lambda n: "?" if n is None else f"{int(n):,}"
templates.env.filters["stamp"] = stamp
# Changes whenever style.css does, so browsers never keep an old copy after an update.
templates.env.globals["app_version"] = config.APP_VERSION
templates.env.globals["css_v"] = hashlib.md5((HERE / "static" / "style.css").read_bytes()).hexdigest()[:10]


def authed(request: Request) -> bool:
    return request.session.get("ok") is True


def page(request: Request, name: str, **ctx) -> HTMLResponse:
    try:
        du = shutil.disk_usage(config.DOWNLOAD_DIR)
        disk = f"{stats.size(du.free)} free"
    except OSError:
        disk = "?"
    s = db.settings()
    ctx.update(request=request, disk=disk, ytdlp=worker.ytdlp_version, now=time.time(),
               nav=name.split(".")[0],
               holiday=holidays.today() if s.get("holidays", "1") == "1" else None,
               theme_css=appearance.css(s), theme_body=appearance.body_classes(s))
    if authed(request):
        for k, v in status_ctx().items():
            ctx.setdefault(k, v)
        ctx.setdefault("lives", live_ctx())
        ctx.setdefault("fresh", new_ctx())
        ctx.setdefault("update", worker.updates.state())
    return templates.TemplateResponse(request, name, ctx)


NEW_FOR = 120  # seconds an account stays in the "Just added" box


def new_ctx() -> list[dict]:
    """Accounts added in the last couple of minutes and how they're getting on, newest first."""
    now = time.time()
    out = []
    for a in db.accounts():
        u = a["username"]
        if not 0 <= now - (a["added_at"] or 0) < NEW_FOR:
            continue
        busy = {kind for name, kind in worker.busy if name == u}
        saved = [f"{a[f]} {one if a[f] == 1 else many}" for f, one, many in (
            ("n_posts", "post", "posts"), ("n_stories", "story", "stories"), ("n_lives", "live", "lives")) if a[f]]
        if not a["enabled"]:
            status, cls = "Paused", "grey"
        elif a["last_error"]:
            status, cls = a["last_error"], "err"
        elif a["is_live"]:
            status, cls = "LIVE now", "live"
        elif "posts" in busy:
            status, cls = "Getting posts...", "grey"
        elif busy:
            status, cls = "Checking...", "grey"
        elif saved:
            status, cls = "Saved " + ", ".join(saved), "grey"
        elif a["last_posts"] or a["last_stories"] or a["last_live"]:
            status, cls = "Checked, nothing new yet", "grey"
        else:
            status, cls = "Starting...", "grey"
        out.append({"username": u, "avatar": avatar_path(u).exists(), "status": status, "cls": cls,
                    "added": a["added_at"], "until": a["added_at"] + NEW_FOR})
    out.sort(key=lambda n: -n["added"])
    return out


def live_ctx() -> list[dict]:
    """Everyone currently live (lives enabled), recording or not, for the "Currently LIVE" box."""
    now = time.time()
    try:
        avatars = {p.stem for p in config.AVATAR_DIR.glob("*.img")}
    except OSError:
        avatars = set()
    out = []
    for a in db.accounts():
        u = a["username"]
        rec = worker.recordings.get(u)
        if not rec and not (a["enabled"] and a["do_lives"] and a["is_live"]):
            continue
        meta = worker.live_meta.get(u, {})
        item = {"username": u, "avatar": u in avatars, "live_since": meta.get("started"),
                "approx": meta.get("approx"),
                "viewers": meta.get("viewers"), "checked": meta.get("checked")}
        if rec:
            secs = max(now - rec.started, 1)
            nbytes = rec.size()
            item.update(recording=True, stopping=rec.stopping, rec_since=rec.started, quality=rec.quality,
                        bytes=nbytes, mbps=nbytes * 8 / secs / 1e6, gb_hour=nbytes / secs * 3600 / 1e9)
        else:
            if u in worker.skip_rooms:
                why = "Stopped by you"
            elif u in worker.live_fail:
                why = (a["last_error"] or "Waiting for their stream...").removeprefix("live: ")
            else:
                why = "Starting..."
            item.update(recording=False, why=why)
        out.append(item)
    out.sort(key=lambda i: (not i["recording"], i["username"]))
    return out


def status_ctx() -> dict:
    accts = db.accounts()
    return {
        "n_watch": sum(1 for a in accts if a["enabled"]),
        "n_rec": len(worker.recordings),
        "total": sum(a["n_posts"] + a["n_stories"] + a["n_lives"] for a in accts),
        "total_bytes": worker.total_bytes,
        "live_down": worker.live_down(),
        "busy_any": bool(worker.busy),
        "uptime": hms(time.time() - worker.started),
    }


def back(to: str = "/") -> RedirectResponse:
    return RedirectResponse(to, status_code=303)


def home(request: Request, msg: str | None = None) -> RedirectResponse:
    """Back to the accounts list, on the page the button was pressed from."""
    ref = urlparse(request.headers.get("referer") or "")
    if ref.path.startswith("/u/"):  # pressed on an account's own page: go back there
        q = {k: v[0] for k, v in parse_qs(ref.query).items() if k == "kind"}
        if msg:
            q["msg"] = msg
        return back(ref.path + ("?" + urlencode(q) if q else ""))
    was = parse_qs(ref.query) if ref.path == "/" else {}
    page_no, cat = (was.get("page") or [""])[0], (was.get("cat") or [""])[0]
    q = {k: v for k, v in (("cat", cat), ("page", page_no if page_no.isdigit() and page_no != "1" else ""), ("msg", msg)) if v}
    return back("/" + ("?" + urlencode(q) if q else ""))


SECURITY_HEADERS = [
    (b"x-frame-options", b"DENY"),                # can't be shown inside another site's page (clickjacking)
    (b"x-content-type-options", b"nosniff"),      # files are only ever treated as what they say they are
    (b"referrer-policy", b"same-origin"),         # links out don't tell other sites this app's address
]


def _same_origin(scope) -> bool:
    """POSTs must come from this app's own pages (blocks other sites, or other apps on the same server,
    from pressing buttons through a logged-in browser)."""
    h = {k.decode().lower(): v.decode(errors="replace") for k, v in scope.get("headers", [])}
    src = h.get("origin") or h.get("referer")
    if not src or src == "null":
        return "origin" not in h  # no header at all (some privacy setups strip it): allow; "null" origin: refuse
    return urlparse(src).netloc.lower() == h.get("host", "").lower()


class RequireLogin:
    """Plain ASGI middleware: everything except the login page, static files and /healthz needs a session.
    Also adds security headers to every response and refuses cross-site POSTs."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            async def send_secure(msg, _send=send):
                if msg["type"] == "http.response.start":
                    msg["headers"] = [*msg.get("headers", []), *SECURITY_HEADERS]
                await _send(msg)
            send = send_secure
            path = scope["path"]
            if scope["method"] not in ("GET", "HEAD") and not _same_origin(scope):
                log.warning("refused a %s to %s from another site", scope["method"], path)
                return await Response("Refused: that request came from another site.", status_code=403)(scope, receive, send)
            sess = scope.get("session", {})
            if not (path.startswith("/static") or path in ("/login", "/healthz", "/appearance/background")
                    or (sess.get("ok") is True and sess.get("pw") == PW_MARK)):
                if path.startswith("/partials"):
                    resp = JSONResponse({"error": "auth"}, status_code=401)
                else:
                    resp = back("/login")
                return await resp(scope, receive, send)
        await self.app(scope, receive, send)


ROUTES: list = []


def route(path: str, method: str = "GET"):
    def deco(fn):
        ROUTES.append(Route(path, fn, methods=[method]))
        return fn
    return deco


# -------------------------------------------------------------- routes ----

@route("/healthz")
async def healthz(request: Request):
    return JSONResponse({"ok": True})


@route("/login")
async def login_form(request: Request):
    return page(request, "login.html", error=None)


@route("/login", "POST")
async def login(request: Request):
    ip = request.client.host if request.client else "?"
    now = time.time()
    recent = _failed[ip] = [t for t in _failed.get(ip, []) if now - t < FAIL_WINDOW]
    if len(recent) >= MAX_FAILS:  # too many wrong guesses: stop checking for a while
        wait = int((recent[0] + FAIL_WINDOW - now) / 60) + 1
        return page(request, "login.html", error=f"Too many wrong passwords. Try again in {wait} minute{'s' if wait != 1 else ''}.")
    password = str((await request.form()).get("password", ""))[:1000]
    if hmac.compare_digest(password.encode(), PASSWORD.encode()):
        _failed.pop(ip, None)
        request.session.clear()
        request.session.update(ok=True, pw=PW_MARK)
        return back("/")
    recent.append(now)
    await asyncio.sleep(1.5)  # slow down guessing
    log.warning("failed login from %s (%d in the last 15 min)", ip, len(recent))
    return page(request, "login.html", error="Incorrect password.")


@route("/logout", "POST")
async def logout(request: Request):
    request.session.clear()
    return back("/login")


# How the account list can be ordered: (key, label, what it measures, direction note).
SORTS = [
    ("latest", "Latest upload", "newest post or story", "newest first"),
    ("posts_at", "Latest post", "newest post", "newest first"),
    ("stories_at", "Latest story", "newest story", "newest first"),
    ("lives_at", "Latest live", "newest live", "newest first"),
    ("n_posts", "Most posts", "posts", "most first"),
    ("n_stories", "Most stories", "stories", "most first"),
    ("n_lives", "Most lives", "lives", "most first"),
    ("bytes", "Most space used", "space", "biggest first"),
    ("added_at", "Recently added", "added", "newest first"),
    ("username", "Name (A-Z)", "name", "A to Z"),
]
SORT_KEYS = {k for k, *_ in SORTS}
_FLIP = {"newest first": "oldest first", "most first": "fewest first", "biggest first": "smallest first",
         "A to Z": "Z to A"}


PINNED, NO_CATEGORY = "~pinned", "~none"  # the filters that aren't categories (names can't start with ~)


def category_name(raw) -> str | None:
    """A tidy category name, or None for "no category". Matches an existing one whatever its capitals."""
    name = " ".join(str(raw or "").split()).lstrip("~ ")[:24].strip()
    if not name:
        return None
    return next((c for c in db.categories() if c.casefold() == name.casefold()), name)


def accounts_ctx(request: Request) -> dict:
    now = time.time()
    recs = [
        {"username": r.username, "elapsed": now - r.started, "mb": r.size() / 1e6, "stopping": r.stopping}
        for r in worker.recordings.values()
    ]
    busy = {}
    for u, kind in worker.busy:
        busy.setdefault(u, []).append(kind)
    # Recording / live accounts first, then newly added ones until their first checks finish,
    # paused ones last, otherwise whoever posted most recently.
    s = db.settings()
    sort = s.get("acct_sort") if s.get("acct_sort") in SORT_KEYS else "latest"
    rev = s.get("acct_sort_rev") == "1"
    by_kind = db.latest_by_kind()
    accts = db.accounts()
    for a in accts:
        k = by_kind.get(a["username"], {})
        a["posts_at"], a["stories_at"], a["lives_at"] = k.get("posts", 0), k.get("stories", 0), k.get("lives", 0)
        a["latest"] = max(a["posts_at"], a["stories_at"])
        a["is_new"] = bool(a["enabled"] and ((a["do_posts"] and not a["last_posts"])
                                             or (a["do_stories"] and not a["last_stories"])))

    def value(a):
        v = a.get(sort) or 0
        return (not v, v if rev else -v)  # biggest / newest first (or the reverse); "none" always last
    # The chosen order, with "Reverse" flipping it. Pinned accounts always come first, then live and
    # recording ones, with paused ones at the bottom; brand-new accounts only jump the queue in the default order.
    accts.sort(key=lambda a: a["username"], reverse=rev and sort == "username")
    if sort != "username":
        accts.sort(key=value)
    accts.sort(key=lambda a: (a["username"] not in worker.recordings, not a["is_live"],
                              not (a["is_new"] and sort == "latest" and not rev), not a["enabled"]))
    if sort == "latest" and not rev:  # among the new ones, the most recently added first
        accts.sort(key=lambda a: -(a["added_at"] or 0) if a["is_new"] and a["enabled"] else 0)
        accts.sort(key=lambda a: (a["username"] not in worker.recordings, not a["is_live"],
                                  not a["is_new"], not a["enabled"]))
    accts.sort(key=lambda a: not a["pinned"])
    n_all = len(accts)
    cats = db.categories()
    filters = []  # (key, label, how many)
    n_pinned = sum(1 for a in accts if a["pinned"])
    if cats or n_pinned:
        filters.append(("", "All", n_all))
        if n_pinned:
            filters.append((PINNED, "\u2605 Pinned", n_pinned))
        filters += [(c, c, sum(1 for a in accts if a["category"] == c)) for c in cats]
        loose = sum(1 for a in accts if not a["category"])
        if cats and loose:
            filters.append((NO_CATEGORY, "No category", loose))
    cat = request.query_params.get("cat", "")
    if cat not in {k for k, *_ in filters}:
        cat = ""  # its last account has left it
    if cat == PINNED:
        accts = [a for a in accts if a["pinned"]]
    elif cat:
        accts = [a for a in accts if a["category"] == (None if cat == NO_CATEGORY else cat)]
    try:
        per = max(5, int(float(db.settings().get("per_page") or 25)))
    except ValueError:
        per = 25
    pages = max(1, -(-len(accts) // per))
    try:
        page_no = min(pages, max(1, int(request.query_params.get("page", "1"))))
    except ValueError:
        page_no = 1
    total = len(accts)
    accts = accts[(page_no - 1) * per: page_no * per]
    try:
        avatars = {p.stem for p in config.AVATAR_DIR.glob("*.img")}
    except OSError:
        avatars = set()
    missed = missed_ctx()
    if shown := [a["username"] for a in accts if a["username"] in missed]:  # only the ones on this page
        db.see_missed(shown)
    return {"accounts": accts, "recordings": recs, "busy": busy, "skipped": set(worker.skip_rooms),
            "sort": sort, "sort_rev": rev, "sorts": SORTS,
            "sort_dir": next(_FLIP[n] if rev else n for k, _, _, n in SORTS if k == sort),
            "avatars": avatars, "missed": missed, "page": page_no, "pages": pages, "n_accounts": total, "n_all": n_all,
            "cat": cat, "cats": cats, "filters": filters, "in_category": cat in cats,
            "cat_q": urlencode({"cat": cat}) + "&" if cat else "",
            "first": (page_no - 1) * per + 1, "last": (page_no - 1) * per + len(accts)}


@route("/")
async def index(request: Request):
    return page(request, "index.html", msg=request.query_params.get("msg"), **accounts_ctx(request))


@route("/partials/accounts")
async def accounts_partial(request: Request):
    return page(request, "_accounts.html", **accounts_ctx(request))


@route("/partials/new")
async def new_partial(request: Request):
    return page(request, "_new.html")


@route("/partials/live")
async def live_partial(request: Request):
    return page(request, "_live.html")


@route("/live/{username}/watch")
async def watch_live(request: Request):
    """The live being recorded right now, as a video that keeps going until the live ends."""
    u = request.path_params["username"]
    rec = worker.recordings.get(u)
    if not rec or rec.stopping:
        a = db.account(u) or {}
        # Between recordings: a dropped stream is picked up again within half a minute.
        wait = bool(rec or (a.get("enabled") and a.get("do_lives") and a.get("is_live"))) and u not in worker.skip_rooms
        return JSONResponse({"wait": wait, "over": not wait, "msg": "Seeing if they're still live..."}, status_code=404)
    if watch.viewers >= watch.MAX_VIEWERS:
        return JSONResponse({"msg": f"{watch.MAX_VIEWERS} live windows are already open. Close one first."}, status_code=503)
    feed = watch.Feed(rec, lambda: worker.recordings.get(u) is rec and not rec.stopping
                      and (rec.proc is None or rec.proc.returncode is None))
    try:
        await feed.open()
    except watch.Unwatchable as e:
        return JSONResponse({"wait": True, "msg": str(e)}, status_code=404)
    except LookupError as e:
        return JSONResponse({"msg": str(e)}, status_code=409)
    return watch.WatchResponse(feed)


@route("/partials/status")
async def status_partial(request: Request):
    return page(request, "_status.html")


@route("/accounts/sort", "POST")
async def sort_accounts(request: Request):
    form = await request.form()
    if form.get("sort") in SORT_KEYS:
        db.set_setting("acct_sort", str(form.get("sort")))
    if "rev" in form:
        db.set_setting("acct_sort_rev", "1" if form.get("rev") == "1" else "0")
    cat = (parse_qs(urlparse(request.headers.get("referer") or "").query).get("cat") or [""])[0]
    return back("/" + ("?" + urlencode({"cat": cat}) if cat else ""))  # first page of the new order


def missed_ctx() -> dict[str, dict]:
    """The last week's missed lives for the accounts list: username -> latest, and how many. Not the ones
    dismissed, or first seen longer ago than the setting says."""
    out: dict[str, dict] = {}
    try:
        hours = float(db.settings()["missed_hours"])
    except ValueError:
        hours = 12
    for m in db.missed(days=7, hidden=False):
        if hours and m["seen_at"] and time.time() - m["seen_at"] > hours * 3600:
            continue
        out.setdefault(m["username"], {**m, "n": 0})["n"] += 1
    return out


@route("/accounts/{username}/missed/hide", "POST")
async def hide_missed(request: Request):
    db.hide_missed(request.path_params["username"])
    return home(request)


@route("/accounts/{username}/category", "POST")
async def set_category(request: Request):
    username = request.path_params["username"]
    if not db.account(username):
        return home(request)
    name = category_name((await request.form()).get("category"))
    db.update_account(username, category=name)
    return home(request, f"@{username} is in {name}." if name else f"@{username} has no category.")


@route("/categories/rename", "POST")
async def rename_category(request: Request):
    form = await request.form()
    old, new = str(form.get("old", "")), category_name(form.get("new"))
    if old not in db.categories() or not new:
        return home(request)
    if new.casefold() == old.casefold():  # only the capitals changed
        new = " ".join(str(form.get("new")).split()).lstrip("~ ")[:24].strip()
    db.rename_category(old, new)
    return back("/?" + urlencode({"cat": new, "msg": f"{old} is now {new}."}))


@route("/categories/remove", "POST")
async def remove_category(request: Request):
    old = str((await request.form()).get("old", ""))
    n = db.rename_category(old, None) if old else 0
    return back("/?" + urlencode({"msg": f"Removed the category {old}. Its {n} account{'s are' if n != 1 else ' is'} "
                                         "still being watched."}) if n else "/")


@route("/accounts/add", "POST")
async def add_accounts(request: Request):
    form = await request.form()
    usernames, category, filed = str(form.get("usernames", "")), category_name(form.get("category")), 0
    added, bad, known, have = [], [], [], []
    for raw in re.split(r"[\s,;]+", usernames.strip()):  # one per line, spaces, commas: anything goes
        if not raw:
            continue
        u = normalize_username(raw)
        if u is None:
            bad.append(raw)
        elif u in worker.erasing:
            known.append(f"@{u}'s files are still being deleted - add them again in a minute")
        elif not db.account(u) and (now := db.renamed_to(u)):
            known.append(f"@{u} is now @{now}, which you're already watching")  # an old name of theirs
        elif db.add_account(u):
            added.append(u)
            if category:
                db.update_account(u, category=category)
        elif u not in added and u not in have:
            have.append(u)
            if category and not db.account(u)["category"]:  # never moves anyone out of another category
                db.update_account(u, category=category)
                filed += 1
    if added:
        log.info("added %s", ", ".join(added))
        worker.poke()
    msg = f"added {len(added)}" + (f" to {category}" if category and added else "") + (f"; already watching {len(have)}" if have else "") + (
        f" ({filed} put in {category})" if filed else "") + (f"; ignored invalid: {' '.join(bad)[:80]}" if bad else "")
    if known:
        msg = "; ".join(known) if not added and not bad else msg + "; " + "; ".join(known)
    return home(request, msg)


TOGGLES = {"enabled", "do_posts", "do_stories", "do_lives", "pinned"}


@route("/accounts/{username}/toggle/{field}", "POST")
async def toggle(request: Request):
    username, field = request.path_params["username"], request.path_params["field"]
    a = db.account(username)
    if a and field in TOGGLES:
        db.update_account(username, **{field: 0 if a[field] else 1})
        if field in ("enabled", "do_lives") and not a[field]:
            db.update_account(username, lives_from=time.time())  # lives from while it was off weren't "missed"
        if field in ("enabled", "do_lives") and a[field]:
            await worker.stop_recording(username)
        worker.poke()
    return home(request)


@route("/accounts/{username}/check", "POST")
async def check(request: Request):
    username = request.path_params["username"]
    if db.account(username):
        worker.check_now(username)
    return home(request)


@route("/accounts/{username}/backfill", "POST")
async def backfill(request: Request):
    username = request.path_params["username"]
    if not db.account(username):
        return home(request)
    n = post_limit(db.account(username), db.settings())
    what = "all posts" if n == 0 else f"the latest {n} posts"
    if worker.backfill(username):
        return home(request, f"Backfilling {what} for @{username}. Already-saved posts are skipped.")
    return home(request, f"@{username} is already checking posts. Try again in a moment.")


@route("/accounts/{username}/stop", "POST")
async def stop(request: Request):
    username = request.path_params["username"]
    await worker.stop_recording(username)
    ref = urlparse(request.headers.get("referer") or "")
    if ref.path in ("/stats", "/settings", "/logs"):  # Stop pressed in the LIVE box on another page
        return back(ref.path)
    return home(request)


@route("/accounts/{username}/delete", "POST")
async def delete(request: Request):
    username = normalize_username(request.path_params["username"])
    if not username:
        return home(request)
    files = (await request.form()).get("files") == "1"
    was = db.account(username)
    if files and username in worker.erasing:
        return home(request, f"@{username}'s files are already being deleted.")
    await worker.stop_recording(username)
    db.delete_account(username)
    avatar_path(username).unlink(missing_ok=True)
    if files:
        log.info("[%s] deleting the account and its files" if was else "[%s] deleting the files", username)
        job = worker._spawn(worker.erase(username))
        done, _ = await asyncio.wait([job], timeout=20)
        what = f"Removed @{username}. " if was else f"@{username}: "
        msg = what + (job.result() if done else "Their files are still being deleted - the log says when it's done.")
    else:
        log.info("removed %s (files kept)", username)
        msg = f"Removed @{username}. Their files are kept."
    if urlparse(request.headers.get("referer") or "").path.startswith("/u/"):  # its own page is gone now
        return back("/?" + urlencode({"msg": msg}))
    return home(request, msg)


_IMG_TYPES = ((b"\xff\xd8", "image/jpeg"), (b"\x89PNG", "image/png"), (b"GIF8", "image/gif"))


@route("/avatar/{username}")
async def avatar(request: Request):
    username = normalize_username(request.path_params["username"])
    try:
        data = avatar_path(username).read_bytes() if username else b""
    except OSError:
        data = b""
    if not data:
        return Response(status_code=404)
    kind = next((t for magic, t in _IMG_TYPES if data.startswith(magic)),
                "image/webp" if data[8:12] == b"WEBP" else "application/octet-stream")
    return Response(data, media_type=kind, headers={"Cache-Control": "private, max-age=3600"})


@route("/settings")
async def settings_form(request: Request):
    cookies = config.COOKIES_PATH.read_text() if config.COOKIES_PATH.exists() else ""
    return page(request, "settings.html", s=db.settings(), diag_periods=diagnose.PERIODS, has_cookies=bool(cookies.strip()),
                qualities=tiktok.LIVE_QUALITIES,
                ap=appearance.values(db.settings()), ap_accents=appearance.ACCENTS, ap_modes=appearance.BG_MODES,
                ap_widths=appearance.WIDTHS, ap_cards=appearance.CARDS,
                saved=request.query_params.get("saved"), msg=request.query_params.get("msg"),
                update_checked=worker.updates.last_checked(),
                update_latest=db.settings().get("update_latest"))


NUMERIC = {"posts_interval": (5, 10080), "stories_interval": (5, 10080), "live_interval": (0.5, 1440),
           "initial_posts": (0, 100000), "recent_window": (1, 1000), "max_parallel": (1, 10),
           "min_free_gb": (0, 100000), "per_page": (5, 500), "missed_hours": (0, 168)}


@route("/settings", "POST")
async def save_settings(request: Request):
    form = await request.form()
    for key, (lo, hi) in NUMERIC.items():
        try:
            v = min(hi, max(lo, float(form.get(key, ""))))
            db.set_setting(key, str(int(v)) if v == int(v) else str(v))
        except ValueError:
            pass
    db.set_setting("remux_lives", "1" if form.get("remux_lives") else "0")
    db.set_setting("holidays", "1" if form.get("holidays") else "0")
    db.set_setting("update_check", "1" if form.get("update_check") else "0")
    db.set_setting("proxy", str(form.get("proxy", "")).strip())
    if form.get("live_quality") in tiktok.LIVE_QUALITY_KEYS:
        db.set_setting("live_quality", str(form.get("live_quality")))
    if form.get("clear_cookies"):
        config.COOKIES_PATH.unlink(missing_ok=True)
    elif str(form.get("cookies", "")).strip():
        txt = str(form["cookies"]).replace("\r\n", "\n").strip() + "\n"
        if not txt.startswith("#"):
            txt = "# Netscape HTTP Cookie File\n" + txt
        config.COOKIES_PATH.write_text(txt)
        try:
            config.COOKIES_PATH.chmod(0o600)
        except OSError:
            pass
    worker.poke()
    return back("/settings?saved=1")


# ------------------------------------------------------------- exports ----

RESTORE_TXT = """TikTok Stalker backup ({when})

To move to a new install:
  1. Create the new container but don't start it yet (or stop it).
  2. Copy these files into its config folder (the one mounted at /config),
     replacing any that are there.
  3. Start it. Accounts, settings, counts and download history carry over, and
     files already in the downloads folder aren't downloaded again.

tiktokstalker.db  accounts, settings and counts
archive.txt       IDs of every post already downloaded
cookies.txt       only if you ticked "include cookies" (it's a login - keep it private)
"""


def _download(data: bytes, filename: str, media_type: str) -> Response:
    return Response(data, media_type=media_type, headers={
        "Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"})


@route("/export/accounts.txt")
async def export_accounts(request: Request):
    names = "\n".join(a["username"] for a in db.accounts()) + "\n"
    return _download(names.encode(), f"tiktokstalker-accounts-{time.strftime('%Y%m%d')}.txt", "text/plain")


@route("/export/backup.zip")
async def export_backup(request: Request):
    stamp = time.strftime("%Y%m%d-%H%M")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("tiktokstalker.db", db.snapshot())  # consistent copy, even mid-write
        if config.ARCHIVE_PATH.exists():
            z.write(config.ARCHIVE_PATH, "archive.txt")
        if request.query_params.get("cookies") and config.COOKIES_PATH.exists():
            z.write(config.COOKIES_PATH, "cookies.txt")
        z.writestr("RESTORE.txt", RESTORE_TXT.format(when=time.strftime("%Y-%m-%d %H:%M")))
    log.info("backup exported%s", " (with cookies)" if request.query_params.get("cookies") else "")
    return _download(buf.getvalue(), f"tiktokstalker-backup-{stamp}.zip", "application/zip")


@route("/export/diagnostics.txt")
async def export_diagnostics(request: Request):
    hours = request.query_params.get("hours")
    text = await diagnose.report(db, worker, int(hours) if hours in diagnose.PERIODS else 24)
    return _download(text.encode(), f"tiktokstalker-report-{time.strftime('%Y%m%d-%H%M')}.txt",
                     "text/plain; charset=utf-8")


# ------------------------------------------------------ account page ----
ITEMS_PER_PAGE = 40
KINDS = [("posts", "Posts"), ("stories", "Stories"), ("lives", "Lives")]
COUNT_FIELD = {"posts": "n_posts", "stories": "n_stories", "lives": "n_lives"}


def user_items(username: str) -> list[dict]:
    """Saved items for one account, minus any live that's still being recorded."""
    busy = {r.stem.name for r in worker.recordings.values()}
    return [g for g in media.items(db, username) if not (g["kind"] == "lives" and g["key"] in busy)]


def tiktok_url(username: str, it: dict) -> str | None:
    if it["kind"] != "posts" or not it["id"]:
        return None
    slideshow = it["type"] in ("photos", "audio")
    return f"https://www.tiktok.com/@{username}/{'photo' if slideshow else 'video'}/{it['id']}"


def batch(request: Request, items: list[dict]) -> tuple[list[dict], int, int | None]:
    """One screenful of the grid: (items, offset, offset of the next batch or None at the end)."""
    try:
        start = max(0, int(request.query_params.get("offset", "0")))
    except ValueError:
        start = 0
    end = start + ITEMS_PER_PAGE
    return items[start:end], start, (end if end < len(items) else None)


def caption_json(row: dict | None) -> dict | None:
    if not row:
        return None
    return {"caption": row.get("caption") or "", "views": row.get("views"), "likes": row.get("likes"),
            "comments": row.get("comments"), "shares": row.get("shares"), "when": day(row.get("fetched_at"))}


def prepare(username: str, kind: str, shown: list[dict]) -> list[dict]:
    """Attach cached video info, captions and TikTok links to grid items; returns what the viewer needs."""
    info = media.known(db, [g["primary"] for g in shown])
    caps = db.captions(username, kind, [g["id"] for g in shown if g["id"]])
    play = []
    for g in shown:
        g["info"] = info.get(g["primary"])
        g["tiktok"] = tiktok_url(username, g)
        cap = caps.get(g["id"]) if g["id"] else None
        g["caption"] = (cap or {}).get("caption") or ""
        g["views"], g["likes"] = (cap or {}).get("views"), (cap or {}).get("likes")
        play.append({
            "id": g["id"], "key": g["key"], "cap": caption_json(cap),
            # older posts saved before captions were kept: the viewer asks for it when opened
            "can_fetch": bool(kind == "posts" and g["id"] and not cap),
            "type": g["type"], "src": "/file/" + quote(g["primary"]),
            "images": ["/file/" + quote(p) for p in g["images"]] if g["type"] == "photos" else [],
            "audio": "/file/" + quote(g["audio"]) if g["audio"] else None,
            "ts_file": g["primary"].endswith(".ts"), "bytes": g["bytes"],
            "trim": kind == "lives" and g["primary"].lower().endswith(".mp4"), "tiktok": g["tiktok"],
            "title": stamp(g["ts"]), "kind": kind,
        })
    return play


def user_summary(username: str, items: list[dict]) -> dict:
    counts = {k: sum(1 for g in items if g["kind"] == k) for k, _ in KINDS}
    posts = [g for g in items if g["kind"] == "posts"]
    total = sum(g["bytes"] for g in items)
    return {
        "counts": counts,
        "tiles": [
            ("Posts", counts["posts"]),
            ("Stories", counts["stories"]),
            ("Lives", counts["lives"]),
            ("Space used", stats.size(total)),
            ("Newest post", ago(posts[0]["ts"]) if posts else "-"),
            ("Oldest saved post", day(posts[-1]["ts"]) if posts else "-"),
            ("Average post", stats.size(sum(g["bytes"] for g in posts) / len(posts)) if posts else "-"),
            ("Last download", ago(max(g["downloaded"] for g in items)) if items else "-"),
        ],
    }


# A user's saved items: key, label, which way round, and whether it's only for posts (stories and lives have no counts).
ITEM_SORTS = [
    ("ts", "Date posted", "newest first", False),
    ("duration", "Length", "longest first", False),
    ("bytes", "File size", "biggest first", False),
    ("views", "Views", "most first", True),
    ("likes", "Likes", "most first", True),
]
_ITEM_FLIP = {**_FLIP, "longest first": "shortest first"}


def item_sort(request: Request, kind: str) -> tuple[str, bool]:
    """The order to show items in. The page passes along the one it was opened with, so that scrolling
    down carries on in the same order even if it's been changed elsewhere since."""
    q, s = request.query_params, db.settings()
    sort, rev = (q["sort"], q.get("rev")) if "sort" in q else (s["item_sort"], s["item_sort_rev"])
    if sort not in {k for k, _, _, posts_only in ITEM_SORTS if kind == "posts" or not posts_only}:
        return "ts", False
    return sort, rev == "1"


def sorted_items(request: Request, username: str, kind: str, items: list[dict]) -> list[dict]:
    """One kind of a user's items in the chosen order. Ones with nothing to go by always come last."""
    items = [g for g in items if g["kind"] == kind]  # newest first already
    sort, rev = item_sort(request, kind)
    if sort == "ts":
        return items[::-1] if rev else items
    if sort == "bytes":
        value = {g["key"]: g["bytes"] for g in items}
    elif sort == "duration":
        info = media.known(db, [g["primary"] for g in items])
        value = {g["key"]: (info.get(g["primary"]) or {}).get("duration") for g in items}
    else:
        caps = db.captions(username, kind, [g["id"] for g in items if g["id"]])
        value = {g["key"]: (caps.get(g["id"]) or {}).get(sort) for g in items}
    return sorted(items, key=lambda g: (value[g["key"]] is None, (value[g["key"]] or 0) * (1 if rev else -1)))


def big(n) -> str:
    for div, unit in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if n >= div and n >= 1e4:
            return f"{n / div:.1f}".rstrip("0").rstrip(".") + unit if n < div * 100 else f"{n / div:.0f}{unit}"
    return f"{n:,}"


@route("/u/{username}/sort", "POST")
async def sort_items(request: Request):
    form = await request.form()
    if form.get("sort") in {k for k, *_ in ITEM_SORTS}:
        db.set_setting("item_sort", str(form.get("sort")))
        db.set_setting("item_sort_rev", "1" if form.get("rev") == "1" else "0")  # a new choice starts the usual way round
    return home(request)


def _user_kind(request: Request, counts: dict) -> str:
    kind = request.query_params.get("kind")
    if kind not in counts:
        kind = next((k for k, _ in KINDS if counts[k]), "posts")
    return kind


def profile_timeline(rows: list[dict]) -> list[dict]:
    """Bio (or name) history, newest first, with plain-English 'when' lines."""
    out = []
    for i, r in enumerate(rows):
        older = rows[i + 1] if i + 1 < len(rows) else None
        newer = rows[i - 1] if i else None
        if older is None:
            when = f"First seen {day(r['first_seen'])}"
        elif day(older["last_seen"]) == day(r["first_seen"]) or r["first_seen"] - older["last_seen"] < 36 * 3600:
            when = f"Changed {day(r['first_seen'])}"
        else:
            when = f"Changed between {day(older['last_seen'])} and {day(r['first_seen'])}"
        if newer is None:
            span = f"current, last seen {ago(r['last_seen'])}"
        else:
            days = max(0, round((newer["first_seen"] - r["first_seen"]) / 86400))
            span = f"until {day(r['last_seen'])}" + (f" &middot; about {days} day{'s' if days != 1 else ''}" if days else "")
        out.append({**r, "when": when, "span": span, "current": newer is None})
    return out


@route("/u/{username}")
async def user_page(request: Request):
    username = normalize_username(request.path_params["username"])
    a = db.account(username) if username else None
    items = user_items(username) if username else []
    if not a and not items:
        if username and (now := db.renamed_to(username)):  # an old link: they changed their username
            return RedirectResponse(f"/u/{now}" + (f"?{request.url.query}" if request.url.query else ""), 303)
        return home(request, f"There's nothing saved for @{username}.")
    summary = user_summary(username, items)
    bios = profile_timeline(db.profile_history(username, "bio"))
    names = profile_timeline(db.profile_history(username, "name"))
    handles = profile_timeline(db.profile_history(username, "username"))
    if request.query_params.get("kind") == "info" or (request.query_params.get("kind") == "settings" and a):
        kind, shown, nxt, play = request.query_params["kind"], [], None, []
    else:
        kind = _user_kind(request, summary["counts"])
        shown, _, nxt = batch(request, sorted_items(request, username, kind, items))
        play = prepare(username, kind, shown)
    try:
        has_avatar = avatar_path(username).exists()
    except OSError:
        has_avatar = False
    s = db.settings()
    sort, rev = item_sort(request, kind)
    sorts = [(k, label, note) for k, label, note, posts_only in ITEM_SORTS if kind == "posts" or not posts_only]
    return page(request, "user.html", sort=sort, sort_rev=rev, sorts=sorts,
                sort_dir=next(_ITEM_FLIP[n] if rev else n for k, _, n, _ in ITEM_SORTS if k == sort), username=username, a=a, kind=kind, kinds=KINDS, items=shown,
                offset=0, next_offset=nxt, play=play, has_avatar=has_avatar,
                limit=post_limit(a, s) if a else None, default_limit=post_limit({}, s),
                missed=db.missed(username) if kind == "lives" else [],
                cats=db.categories(), qualities=tiktok.LIVE_QUALITIES,
                default_quality=dict(tiktok.LIVE_QUALITIES)[live_quality({}, s)],
                msg=request.query_params.get("msg"), bios=bios, names=names, handles=handles,
                bio_new=any(len(h) > 1 and time.time() - h[0]["first_seen"] < 7 * 86400 for h in (bios, handles)),
                **summary)


@route("/u/{username}/items")
async def user_more(request: Request):
    """The next screenful of the grid, for infinite scrolling."""
    username = normalize_username(request.path_params["username"])
    items = user_items(username) if username else []
    kind = _user_kind(request, {k: 1 for k, _ in KINDS})
    shown, start, nxt = batch(request, sorted_items(request, username, kind, items))
    play = prepare(username, kind, shown)
    html = templates.get_template("_cards.html").render(items=shown, offset=start, sort=item_sort(request, kind)[0])
    return JSONResponse({"html": html, "play": play, "next": nxt})


_caption_jobs: dict[str, asyncio.Task] = {}
_caption_failed: dict[str, float] = {}


async def _fetch_caption(username: str, item_id: str) -> dict:
    a = db.account(username) or {}
    async with tiktok.new_session(db.settings()["proxy"], login=bool(a.get("needs_login"))) as sess:
        it = await tiktok.item_detail(sess, username, item_id)
    meta = tiktok.item_meta(it)
    db.save_caption(username, "posts", item_id, meta)
    return meta


@route("/u/{username}/caption")
async def user_caption(request: Request):
    """Caption of an older saved post (from before captions were kept): fetched from TikTok once, then kept."""
    username = normalize_username(request.path_params["username"])
    item_id = request.query_params.get("id", "")
    if not username or not item_id.isdigit():
        return JSONResponse({"ok": False}, status_code=404)
    row = db.captions(username, "posts", [item_id]).get(item_id)
    if not row:
        if not db.conn.execute("SELECT 1 FROM files WHERE username = ? AND kind = 'posts' AND item = ?",
                               (username, item_id)).fetchone():
            return JSONResponse({"ok": False}, status_code=404)
        key = f"{username}/{item_id}"
        if time.time() - _caption_failed.get(key, 0) < 600:  # failed recently: don't keep asking TikTok
            return JSONResponse({"ok": False, "msg": "TikTok didn't send the caption. Try again later."}, status_code=502)
        job = _caption_jobs.get(key)
        if job is None:
            job = _caption_jobs[key] = asyncio.create_task(_fetch_caption(username, item_id))
            job.add_done_callback(lambda _t: _caption_jobs.pop(key, None))
        try:
            await asyncio.shield(job)
        except Exception as e:
            _caption_failed[key] = time.time()
            log.info("[%s] couldn't fetch the caption of %s: %s", username, item_id, e)
            return JSONResponse({"ok": False, "msg": "TikTok didn't send the caption. Try again later."}, status_code=502)
        row = db.captions(username, "posts", [item_id]).get(item_id)
    return JSONResponse({"ok": True, **(caption_json(row) or {})})


@route("/u/{username}/props")
async def user_props(request: Request):
    """The viewer's Properties window: file, codec and post details for one item (or one photo of it)."""
    username = normalize_username(request.path_params["username"])
    q = request.query_params
    kind, key = q.get("kind"), q.get("key")
    it = next((g for g in user_items(username) if g["kind"] == kind and g["key"] == key), None) if username else None
    if not it:
        return JSONResponse({"ok": False}, status_code=404)
    try:
        n = max(0, int(q.get("photo", 0)))
    except ValueError:
        n = 0
    rel = it["images"][min(n, len(it["images"]) - 1)] if it["type"] == "photos" else it["primary"]
    m = await media.probe_only(db, rel)
    sizes = {r["path"]: r["bytes"] for r in db.conn.execute(
        f"SELECT path, bytes FROM files WHERE path IN ({','.join('?' * len(it['files']))})", it["files"])}
    sections = media.describe(rel, sizes.get(rel, 0), m)
    post = [("Posted", stamp(it["ts"])), ("Downloaded", stamp(it["downloaded"])),
            ("Stalker", db.version_at(it["downloaded"]))]
    if it["id"]:
        post.append(("Post ID", it["id"]))
    if it["type"] == "photos":
        post.append(("Photos", f"{len(it['images'])} ({stats.size(sum(sizes.get(p, 0) for p in it['images']))})"))
    if it.get("audio"):
        post.append(("Sound", f"{Path(it['audio']).name} ({stats.size(sizes.get(it['audio'], 0))})"))
    if len(it["files"]) > 1:
        post.append(("All files", f"{len(it['files'])} · {stats.size(it['bytes'])}"))
    sections.append(("Post" if kind == "posts" else kind[:-1].title() if kind != "stories" else "Story", post))
    return JSONResponse({"ok": True, "sections": sections})


@route("/u/{username}/quality", "POST")
async def user_quality(request: Request):
    """Per-account live recording quality (blank = the Settings default)."""
    username = normalize_username(request.path_params["username"])
    a = db.account(username) if username else None
    if not a:
        return home(request)
    q = str((await request.form()).get("quality", ""))
    db.update_account(username, live_quality=q if q in tiktok.LIVE_QUALITY_KEYS else None)
    now = dict(tiktok.LIVE_QUALITIES)[live_quality(db.account(username), db.settings())]
    later = " (from their next live - this one carries on as it is)" if username in worker.recordings else ""
    return home(request, f"Saved. Lives are recorded at: {now.lower()}{later}.")


@route("/u/{username}/limit", "POST")
async def user_limit(request: Request):
    """Per-account history size: how many latest posts a Backfill (or first run) fetches."""
    username = normalize_username(request.path_params["username"])
    a = db.account(username) if username else None
    if not a:
        return home(request)
    raw = str((await request.form()).get("limit", "")).strip()
    s = db.settings()
    before = post_limit(a, s)
    if raw in ("", "default"):
        value = None
    else:
        try:
            value = max(0, min(100_000, int(float(raw))))
        except ValueError:
            return home(request, "That isn't a number - enter how many posts to keep, or 0 for all of them.")
    db.update_account(username, post_limit=value)
    after = post_limit({**a, "post_limit": value}, s)
    what = "all of their posts" if after == 0 else f"their latest {after} posts"
    if (after == 0 and before != 0) or (before != 0 and after > before):
        if worker.backfill(username):
            return home(request, f"Saved. Getting {what} now - posts you already have are skipped.")
        return home(request, f"Saved. @{username} is busy checking posts - press Backfill when it's done to get {what}.")
    return home(request, f"Saved. Backfill will fetch {what}. Posts already saved are kept.")


@route("/u/{username}/info")
async def user_info(request: Request):
    """Length and resolution for the items on one page of the grid (worked out now if needed)."""
    username = normalize_username(request.path_params["username"])
    items = user_items(username) if username else []
    kind = _user_kind(request, {k: 1 for k, _ in KINDS})
    shown, _, _ = batch(request, sorted_items(request, username, kind, items))
    todo = [g for g in shown if g["type"] in ("video", "photos")]
    infos = await asyncio.gather(*(media.ensure(db, g["primary"]) for g in todo), return_exceptions=True)
    out = {}
    for g, i in zip(todo, infos):
        if isinstance(i, dict):
            out[g["key"]] = {"dur": duration(i.get("duration")), "res": resolution(i)}
    return JSONResponse(out)


_SERVABLE = media.VIDEO_EXT | media.IMAGE_EXT | media.AUDIO_EXT


def _saved_file(rel: str) -> Path | None:
    """Only serve media files the app itself indexed under the downloads folder."""
    if not rel or Path(rel).suffix.lower() not in _SERVABLE \
            or not db.conn.execute("SELECT 1 FROM files WHERE path = ?", (rel,)).fetchone():
        return None
    p = config.DOWNLOAD_DIR / rel
    return p if p.is_file() else None


@route("/file/{path:path}")
async def saved_file(request: Request):
    p = _saved_file(request.path_params["path"])
    if not p:
        return Response(status_code=404)
    return FileResponse(p, headers={"Cache-Control": "private, max-age=3600"})


@route("/thumb/{path:path}")
async def thumb(request: Request):
    rel = request.path_params["path"]
    if not _saved_file(rel):
        return Response(status_code=404)
    await media.ensure(db, rel)
    t = media.thumb_path(rel)
    if not t.exists():
        return Response(status_code=404)
    return FileResponse(t, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=604800"})


@route("/u/{username}/delete", "POST")
async def delete_item(request: Request):
    username = normalize_username(request.path_params["username"])
    form = await request.form()
    kind, key = form.get("kind"), form.get("key")
    it = next((g for g in user_items(username) if g["kind"] == kind and g["key"] == key), None) if username else None
    if not it:
        return JSONResponse({"ok": False, "msg": "That's already gone."}, status_code=404)
    for rel in it["files"]:
        try:
            (config.DOWNLOAD_DIR / rel).unlink(missing_ok=True)
        except OSError as e:
            log.warning("[%s] couldn't delete %s: %s", username, rel, e)
            return JSONResponse({"ok": False, "msg": f"Couldn't delete it: {e.strerror}"}, status_code=500)
        media.drop(db, rel)
    # Remember it, so the normal checks don't download it again (a Backfill still will).
    if kind == "posts" and it["id"]:
        line = f"tiktok {it['id']}"
        try:
            have = line in config.ARCHIVE_PATH.read_text().splitlines()
        except OSError:
            have = False
        if not have:
            with open(config.ARCHIVE_PATH, "a") as f:
                f.write(line + "\n")
    elif kind == "stories" and it["id"]:
        db.mark_seen(username, "story", it["id"])
    if it["id"]:
        db.delete_caption(username, kind, it["id"])
    if db.account(username):
        db.conn.execute(f"UPDATE accounts SET {COUNT_FIELD[kind]} = MAX(0, {COUNT_FIELD[kind]} - 1) "
                        "WHERE username = ?", (username,))
        await worker._measure(username)
    else:
        db.replace_files(await asyncio.to_thread(scan_user, username), username)
    log.info("[%s] deleted %s %s from the account page", username, kind.rstrip("s"), key)
    summary = user_summary(username, user_items(username))
    msg = {"posts": "Deleted. It won't be downloaded again unless you press Backfill.",
           "stories": "Deleted. It won't be downloaded again.",
           "lives": "Recording deleted."}[kind]
    return JSONResponse({"ok": True, "msg": msg, "counts": summary["counts"],
                         "tiles": [v for _, v in summary["tiles"]]})


# ----------------------------------------------------------- appearance --
@route("/appearance/background")
async def appearance_background(request: Request):
    """The uploaded background picture (public, so the login page can use it too)."""
    mime = db.settings().get("ap_bg_type")
    if not mime or not appearance.BG_PATH.exists():
        return Response(status_code=404)
    return FileResponse(appearance.BG_PATH, media_type=mime,
                        headers={"Cache-Control": "public, max-age=31536000, immutable"})


@route("/appearance", "POST")
async def appearance_save(request: Request):
    form = await request.form()
    for k in ("ap_bg", "ap_bg_color", "ap_bg_mode", "ap_accent", "ap_width", "ap_cards"):
        if k in form:
            db.set_setting(k, str(form.get(k))[:20])
    db.set_setting("ap_rainbow", "1" if form.get("ap_rainbow") else "0")
    up = form.get("ap_file")
    msg = "Appearance saved."
    if up is not None and getattr(up, "filename", ""):
        data = await up.read(appearance.MAX_BYTES + 1)
        err = appearance.save_image(db, data)
        if err:
            msg = err
        else:
            db.set_setting("ap_bg", "image")  # picked a picture: use it
            log.info("new background picture (%d KB)", len(data) // 1024)
    if db.settings().get("ap_bg") == "image" and not appearance.values(db.settings())["has_image"]:
        msg = "Choose a picture to use as the background first."
        db.set_setting("ap_bg", "default")
    return back("/settings?" + urlencode({"msg": msg}) + "#appearance")


@route("/appearance/reset", "POST")
async def appearance_reset(request: Request):
    appearance.reset(db)
    log.info("appearance reset to default")
    return back("/settings?" + urlencode({"msg": "Appearance is back to the default."}) + "#appearance")


# -------------------------------------------------------------- updates --
@route("/updates/check", "POST")
async def updates_check(request: Request):
    latest = await worker.updates.check()
    if latest is None:
        msg = "Couldn't reach GitHub to check - try again in a bit."
    elif updates.parse(latest) > updates.parse(config.APP_VERSION):
        msg = f"Version {latest} is available - see the box in the corner."
        db.set_setting("update_skipped", "")  # asked on purpose: show it even if it was skipped
    else:
        msg = f"You're up to date (v{config.APP_VERSION})."
    return back("/settings?" + urlencode({"msg": msg}))


@route("/updates/skip", "POST")
async def updates_skip(request: Request):
    version = str((await request.form()).get("version", ""))[:20]
    if updates.parse(version):
        worker.updates.skip(version)
    return JSONResponse({"ok": True})


@route("/u/{username}/trim", "POST")
async def trim_start(request: Request):
    """Save the chosen parts of a live as a new video, and optionally delete the original."""
    username = normalize_username(request.path_params["username"])
    try:
        body = await request.json()
        key, parts = body["key"], body["parts"]
        if not isinstance(parts, list) or len(parts) > 500:
            raise ValueError
    except (ValueError, KeyError, TypeError):
        return JSONResponse({"ok": False, "msg": "Bad request."}, status_code=400)
    it = next((g for g in user_items(username) if g["kind"] == "lives" and g["key"] == key), None) if username else None
    if not it or not it["primary"].lower().endswith(".mp4") or not _saved_file(it["primary"]):
        return JSONResponse({"ok": False, "msg": "That live isn't there any more."}, status_code=404)
    try:
        job = trim.start(db, worker, username, it["primary"], parts, bool(body.get("join")), body.get("replace") is True)
    except trim.TrimError as e:
        return JSONResponse({"ok": False, "msg": str(e)}, status_code=409)
    return JSONResponse({"ok": True, "job": job})


@route("/trim/{job}")
async def trim_status(request: Request):
    j = trim.jobs.get(request.path_params["job"])
    if not j:
        return JSONResponse({"state": "failed", "msg": "The app restarted before it finished. Check the Lives tab."}, status_code=404)
    return JSONResponse({k: j.get(k) for k in ("state", "pct", "msg", "key")})


@route("/recount", "POST")
async def recount(request: Request):
    """Count the files on disk now, rather than waiting for the daily count."""
    return back("/settings?" + urlencode({"msg": await worker.recount()}) + "#recount")


@route("/stats")
async def stats_page(request: Request):
    return page(request, "stats.html", **stats.build(db, worker))


@route("/logs")
async def logs(request: Request):
    return page(request, "logs.html", lines=logbuf.recent(600), diag_periods=diagnose.PERIODS)


@route("/logs/clear", "POST")
async def clear_logs(request: Request):
    logbuf.clear()
    log.info("logs cleared")
    return back("/logs")


app = Starlette(
    routes=ROUTES + [Mount("/static", StaticFiles(directory=HERE / "static"), name="static")],
    middleware=[
        # Listed outermost first: the session must be decoded before RequireLogin looks at it.
        Middleware(SessionMiddleware, secret_key=config.secret_key(), session_cookie="tts_session",
                   max_age=30 * 24 * 3600, same_site="lax"),
        Middleware(RequireLogin),
    ],
    lifespan=lifespan,
)

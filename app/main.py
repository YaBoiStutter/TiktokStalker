from __future__ import annotations

import asyncio
import hashlib
import hmac
import io
import logging
import secrets
import shutil
import time
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.templating import Jinja2Templates

from . import config, holidays, logbuf, stats
from .db import DB
from .tiktok import normalize_username
from .worker import Worker, avatar_path

log = logging.getLogger("web")
HERE = Path(__file__).parent

config.ensure_dirs()
PASSWORD = config.ADMIN_PASSWORD
if not PASSWORD:
    PASSWORD = secrets.token_urlsafe(9)
    logging.getLogger().warning("ADMIN_PASSWORD not set - generated one for this run: %s", PASSWORD)

db = DB()
worker = Worker(db)


@asynccontextmanager
async def lifespan(app):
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


templates.env.filters["ago"] = ago
templates.env.filters["size"] = stats.size
templates.env.filters["hms"] = hms
# Changes whenever style.css does, so browsers never keep an old copy after an update.
templates.env.globals["css_v"] = hashlib.md5((HERE / "static" / "style.css").read_bytes()).hexdigest()[:10]


def authed(request: Request) -> bool:
    return request.session.get("ok") is True


def page(request: Request, name: str, **ctx) -> HTMLResponse:
    try:
        du = shutil.disk_usage(config.DOWNLOAD_DIR)
        disk = f"{du.free / 1e9:.0f}G free"
    except OSError:
        disk = "?"
    ctx.update(request=request, disk=disk, ytdlp=worker.ytdlp_version, now=time.time(),
               nav=name.split(".")[0],
               holiday=holidays.today() if db.settings().get("holidays", "1") == "1" else None)
    if authed(request):
        for k, v in status_ctx().items():
            ctx.setdefault(k, v)
        ctx.setdefault("lives", live_ctx())
    return templates.TemplateResponse(request, name, ctx)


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
                why = (a["last_error"] or "Can't record").removeprefix("live: ")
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
        "busy_any": bool(worker.busy),
        "uptime": hms(time.time() - worker.started),
    }


def back(to: str = "/") -> RedirectResponse:
    return RedirectResponse(to, status_code=303)


def home(request: Request, msg: str | None = None) -> RedirectResponse:
    """Back to the accounts list, on the page the button was pressed from."""
    ref = urlparse(request.headers.get("referer") or "")
    page_no = (parse_qs(ref.query).get("page") or [""])[0] if ref.path == "/" else ""
    q = {k: v for k, v in (("page", page_no if page_no.isdigit() and page_no != "1" else ""), ("msg", msg)) if v}
    return back("/" + ("?" + urlencode(q) if q else ""))


class RequireLogin:
    """Plain ASGI middleware: everything except the login page, static files and /healthz needs a session."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            path = scope["path"]
            if not (path.startswith("/static") or path in ("/login", "/healthz")
                    or scope.get("session", {}).get("ok") is True):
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
    password = str((await request.form()).get("password", ""))
    if hmac.compare_digest(password.encode(), PASSWORD.encode()):
        request.session["ok"] = True
        return back("/")
    await asyncio.sleep(1.5)  # slow down guessing
    log.warning("failed login from %s", request.client.host if request.client else "?")
    return page(request, "login.html", error="ACCESS DENIED")


@route("/logout", "POST")
async def logout(request: Request):
    request.session.clear()
    return back("/login")


def accounts_ctx(request: Request) -> dict:
    now = time.time()
    recs = [
        {"username": r.username, "elapsed": now - r.started, "mb": r.size() / 1e6, "stopping": r.stopping}
        for r in worker.recordings.values()
    ]
    busy = {}
    for u, kind in worker.busy:
        busy.setdefault(u, []).append(kind)
    # Recording / live accounts first, paused ones last, otherwise whoever posted most recently.
    latest = db.latest_uploads()
    accts = db.accounts()
    for a in accts:
        a["latest"] = latest.get(a["username"], 0)
    accts.sort(key=lambda a: (
        a["username"] not in worker.recordings, not a["is_live"], not a["enabled"], -a["latest"], a["username"]))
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
    return {"accounts": accts, "recordings": recs, "busy": busy, "skipped": set(worker.skip_rooms),
            "avatars": avatars, "page": page_no, "pages": pages, "n_accounts": total,
            "first": (page_no - 1) * per + 1, "last": (page_no - 1) * per + len(accts)}


@route("/")
async def index(request: Request):
    return page(request, "index.html", msg=request.query_params.get("msg"), **accounts_ctx(request))


@route("/partials/accounts")
async def accounts_partial(request: Request):
    return page(request, "_accounts.html", **accounts_ctx(request))


@route("/partials/live")
async def live_partial(request: Request):
    return page(request, "_live.html")


@route("/partials/status")
async def status_partial(request: Request):
    return page(request, "_status.html")


@route("/accounts/add", "POST")
async def add_accounts(request: Request):
    usernames = str((await request.form()).get("usernames", ""))
    added, bad = [], []
    for raw in usernames.replace(",", "\n").split():
        u = normalize_username(raw)
        if u is None:
            bad.append(raw)
        elif db.add_account(u):
            added.append(u)
    if added:
        log.info("added %s", ", ".join(added))
        worker.poke()
    msg = f"added {len(added)}" + (f"; ignored invalid: {' '.join(bad)[:80]}" if bad else "")
    return home(request, msg)


TOGGLES = {"enabled", "do_posts", "do_stories", "do_lives"}


@route("/accounts/{username}/toggle/{field}", "POST")
async def toggle(request: Request):
    username, field = request.path_params["username"], request.path_params["field"]
    a = db.account(username)
    if a and field in TOGGLES:
        db.update_account(username, **{field: 0 if a[field] else 1})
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
    n = db.settings()["initial_posts"]
    what = "all posts" if n == "0" else f"the latest {n} posts"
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
    username = request.path_params["username"]
    await worker.stop_recording(username)
    db.delete_account(username)
    avatar_path(username).unlink(missing_ok=True)
    log.info("removed %s (files kept)", username)
    return home(request, f"removed {username} (files kept)")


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
    return page(request, "settings.html", s=db.settings(), has_cookies=bool(cookies.strip()),
                saved=request.query_params.get("saved"))


NUMERIC = {"posts_interval": (5, 10080), "stories_interval": (5, 10080), "live_interval": (0.5, 1440),
           "initial_posts": (0, 100000), "recent_window": (1, 1000), "max_parallel": (1, 10),
           "min_free_gb": (0, 100000), "per_page": (5, 500)}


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
    db.set_setting("proxy", str(form.get("proxy", "")).strip())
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


@route("/stats")
async def stats_page(request: Request):
    return page(request, "stats.html", **stats.build(db, worker))


@route("/logs")
async def logs(request: Request):
    return page(request, "logs.html", lines=logbuf.recent(600))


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

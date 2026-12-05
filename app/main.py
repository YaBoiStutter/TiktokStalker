from __future__ import annotations

import asyncio
import hmac
import logging
import secrets
import shutil
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from . import config, logbuf
from .db import DB
from .tiktok import normalize_username
from .worker import Worker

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
async def lifespan(app: FastAPI):
    task = asyncio.create_task(worker.run())
    yield
    await worker.shutdown()
    task.cancel()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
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
templates.env.filters["hms"] = hms


def authed(request: Request) -> bool:
    return request.session.get("ok") is True


def page(request: Request, name: str, **ctx) -> HTMLResponse:
    try:
        du = shutil.disk_usage(config.DOWNLOAD_DIR)
        disk = f"{du.free / 1e9:.0f}G free"
    except OSError:
        disk = "?"
    ctx.update(request=request, disk=disk, ytdlp=worker.ytdlp_version, now=time.time(),
               nav=name.split(".")[0])
    if authed(request):
        for k, v in status_ctx().items():
            ctx.setdefault(k, v)
    return templates.TemplateResponse(request, name, ctx)


def status_ctx() -> dict:
    accts = db.accounts()
    return {
        "n_watch": sum(1 for a in accts if a["enabled"]),
        "n_rec": len(worker.recordings),
        "total": sum(a["n_posts"] + a["n_stories"] + a["n_lives"] for a in accts),
        "busy_any": bool(worker.busy),
        "uptime": hms(time.time() - worker.started),
    }


def back(to: str = "/") -> RedirectResponse:
    return RedirectResponse(to, status_code=303)


@app.middleware("http")
async def require_login(request: Request, call_next):
    path = request.url.path
    if path.startswith("/static") or path in ("/login", "/healthz") or authed(request):
        return await call_next(request)
    if path.startswith("/api") or path.startswith("/partials"):
        return JSONResponse({"error": "auth"}, status_code=401)
    return back("/login")


# Added after require_login so it is the outer layer and request.session exists inside it.
app.add_middleware(SessionMiddleware, secret_key=config.secret_key(), session_cookie="tts_session",
                   max_age=30 * 24 * 3600, same_site="lax")


# -------------------------------------------------------------- routes ----

@app.get("/healthz")
async def healthz():
    return {"ok": True}


@app.get("/login", response_class=HTMLResponse)
async def login_form(request: Request):
    return page(request, "login.html", error=None)


@app.post("/login")
async def login(request: Request, password: str = Form("")):
    if hmac.compare_digest(password.encode(), PASSWORD.encode()):
        request.session["ok"] = True
        return back("/")
    await asyncio.sleep(1.5)  # slow down guessing
    log.warning("failed login from %s", request.client.host if request.client else "?")
    return page(request, "login.html", error="ACCESS DENIED")


@app.post("/logout")
async def logout(request: Request):
    request.session.clear()
    return back("/login")


def accounts_ctx() -> dict:
    now = time.time()
    recs = [
        {"username": r.username, "elapsed": now - r.started, "mb": r.size() / 1e6, "stopping": r.stopping}
        for r in worker.recordings.values()
    ]
    busy = {}
    for u, kind in worker.busy:
        busy.setdefault(u, []).append(kind)
    # Recording / live accounts first, paused ones last, otherwise alphabetical.
    accts = sorted(db.accounts(), key=lambda a: (
        a["username"] not in worker.recordings, not a["is_live"], not a["enabled"], a["username"]))
    return {"accounts": accts, "recordings": recs, "busy": busy, "skipped": set(worker.skip_rooms)}


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return page(request, "index.html", msg=request.query_params.get("msg"), **accounts_ctx())


@app.get("/partials/accounts", response_class=HTMLResponse)
async def accounts_partial(request: Request):
    return page(request, "_accounts.html", **accounts_ctx())


@app.get("/partials/status", response_class=HTMLResponse)
async def status_partial(request: Request):
    return page(request, "_status.html")


@app.post("/accounts/add")
async def add_accounts(usernames: str = Form("")):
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
    return back(f"/?msg={msg}")


TOGGLES = {"enabled", "do_posts", "do_stories", "do_lives"}


@app.post("/accounts/{username}/toggle/{field}")
async def toggle(username: str, field: str):
    a = db.account(username)
    if a and field in TOGGLES:
        db.update_account(username, **{field: 0 if a[field] else 1})
        if field in ("enabled", "do_lives") and a[field]:
            await worker.stop_recording(username)
        worker.poke()
    return back()


@app.post("/accounts/{username}/check")
async def check(username: str):
    if db.account(username):
        worker.check_now(username)
    return back()


@app.post("/accounts/{username}/backfill")
async def backfill(username: str):
    if not db.account(username):
        return back()
    n = db.settings()["initial_posts"]
    what = "all posts" if n == "0" else f"the latest {n} posts"
    if worker.backfill(username):
        return back(f"/?msg=Backfilling {what} for @{username}. Already-saved posts are skipped.")
    return back(f"/?msg=@{username} is already checking posts. Try again in a moment.")


@app.post("/accounts/{username}/stop")
async def stop(username: str):
    await worker.stop_recording(username)
    return back()


@app.post("/accounts/{username}/delete")
async def delete(username: str):
    await worker.stop_recording(username)
    db.delete_account(username)
    log.info("removed %s (files kept)", username)
    return back(f"/?msg=removed {username} (files kept)")


@app.get("/settings", response_class=HTMLResponse)
async def settings_form(request: Request):
    cookies = config.COOKIES_PATH.read_text() if config.COOKIES_PATH.exists() else ""
    return page(request, "settings.html", s=db.settings(), has_cookies=bool(cookies.strip()),
                saved=request.query_params.get("saved"))


NUMERIC = {"posts_interval": (5, 10080), "stories_interval": (5, 10080), "live_interval": (0.5, 1440),
           "initial_posts": (0, 100000), "recent_window": (1, 1000), "max_parallel": (1, 10),
           "min_free_gb": (0, 100000)}


@app.post("/settings")
async def save_settings(request: Request):
    form = await request.form()
    for key, (lo, hi) in NUMERIC.items():
        try:
            v = min(hi, max(lo, float(form.get(key, ""))))
            db.set_setting(key, str(int(v)) if v == int(v) else str(v))
        except ValueError:
            pass
    db.set_setting("remux_lives", "1" if form.get("remux_lives") else "0")
    db.set_setting("save_audio", "1" if form.get("save_audio") else "0")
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


@app.get("/logs", response_class=HTMLResponse)
async def logs(request: Request):
    return page(request, "logs.html", lines=logbuf.recent(600))

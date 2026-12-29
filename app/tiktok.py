"""Thin layer over TikTok's public web endpoints and the yt-dlp CLI."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import sys
from http.cookiejar import MozillaCookieJar
from pathlib import Path

from curl_cffi.requests import AsyncSession
from curl_cffi.requests.errors import RequestsError

from . import config

log = logging.getLogger("tiktok")

USERNAME_RE = re.compile(r"^[a-z0-9._]{2,24}$")


class TikTokError(Exception):
    pass


class UserNotFound(TikTokError):
    pass


class Refused(TikTokError):
    """TikTok turned the request away or sent rubbish: about its mood (or ours), not about the account."""


def is_outage(e: Exception) -> bool:
    """Would asking about any other account have failed the same way just now?"""
    return isinstance(e, (Refused, RequestsError))


class LoginRequired(TikTokError):
    pass


class ProfileHidden(LoginRequired):
    """The account exists, but TikTok only shows its profile page to logged-in visitors."""


def normalize_username(raw: str) -> str | None:
    s = raw.strip()
    m = re.search(r"tiktok\.com/@([A-Za-z0-9._]+)", s)
    if m:
        s = m.group(1)
    s = s.lstrip("@").strip().lower()
    return s if USERNAME_RE.match(s) else None


# ---------------------------------------------------------------- HTTP ----

def has_cookies() -> bool:
    return config.COOKIES_PATH.exists() and config.COOKIES_PATH.stat().st_size > 0


# yt-dlp's wording when a profile or post needs a logged-in account.
LOGIN_RE = re.compile(r"account is (?:likely either )?private|Log into an account", re.I)


def new_session(proxy: str = "", login: bool = False) -> AsyncSession:
    """HTTP session. Anonymous unless login=True: cookies are only used where TikTok demands them
    (private accounts, 18+ lives), so the burner account touches as little as possible."""
    kw = {"impersonate": "chrome", "timeout": 30}
    if proxy:
        kw["proxies"] = {"http": proxy, "https": proxy}
    s = AsyncSession(**kw)
    s.headers.update({"Referer": "https://www.tiktok.com/"})
    if login and has_cookies():
        try:
            jar = MozillaCookieJar(str(config.COOKIES_PATH))
            jar.load(ignore_discard=True, ignore_expires=True)
            for c in jar:
                if "tiktok" in c.domain:
                    s.cookies.set(c.name, c.value, domain=c.domain)
        except Exception as e:  # malformed file shouldn't break checks
            log.warning("could not load cookies.txt: %s", e)
    return s


# What TikTok's own website sends with every API call. Since 22 Dec 2026 the live lookup answers 403 without it.
WEB_PARAMS = {
    "aid": "1988", "app_language": "en", "app_name": "tiktok_web", "browser_language": "en-US",
    "browser_name": "Mozilla", "browser_online": "true", "browser_platform": "Win32",
    "browser_version": "5.0 (Windows)", "channel": "tiktok_web", "cookie_enabled": "true",
    "device_id": str(random.randint(7250000000000000000, 7325099899999994577)),  # one per run, like a browser
    "device_platform": "web_pc", "focus_state": "true", "from_page": "user", "history_len": "2",
    "is_fullscreen": "false", "is_page_visible": "true", "os": "windows", "priority_region": "", "referer": "",
    "region": "GB", "screen_height": "1080", "screen_width": "1920", "tz_name": "Europe/London",
    "webcast_language": "en",
}


async def room_info(s: AsyncSession, username: str) -> dict:
    """One cheap call that gives user ids AND live status."""
    for attempt in range(2):
        r = await s.get(
            "https://www.tiktok.com/api-live/user/room/",
            params={**WEB_PARAMS, "sourceType": "54", "uniqueId": username},
        )
        # TikTok's bot protection now and then turns one of these away (403 / 429); a second go a
        # moment later nearly always works, so only report it if that fails too.
        if r.status_code not in (403, 429, 502, 503, 504) or attempt:
            break
        await asyncio.sleep(random.uniform(2, 5))
    if r.status_code != 200:
        raise Refused(f"room info HTTP {r.status_code}")
    try:
        d = r.json()
    except Exception:
        raise Refused("room info: non-JSON response (blocked / rate-limited?)")
    data = d.get("data") or {}
    user = data.get("user") or {}
    if d.get("message") == "user_not_found":
        # Also returned for real accounts that have never gone live - callers fall back to user_detail().
        raise UserNotFound("no live room")
    if d.get("statusCode", 0) != 0 or not user.get("id"):
        raise Refused(f"room info: {d.get('message') or d.get('statusCode')}")
    room = data.get("liveRoom") or {}
    status = room.get("status") or user.get("status")
    started = room.get("startTime")
    try:
        started = float(started) / (1000 if float(started) > 1e12 else 1) if started else None
    except (TypeError, ValueError):
        started = None
    viewers = (room.get("liveRoomStats") or {}).get("userCount")
    return {
        "user_id": str(user["id"]),
        "sec_uid": user.get("secUid"),
        "nickname": user.get("nickname"),
        "avatar": user.get("avatarThumb") or user.get("avatarMedium"),
        "signature": user.get("signature") or "",
        "room_id": user.get("roomId"),
        "is_live": status == 2,
        "live_started": started,  # when the broadcast began (TikTok's clock)
        "viewers": viewers if isinstance(viewers, int) else None,
    }


async def user_detail(s: AsyncSession, username: str) -> dict:
    """Look the user up from their profile page. Heavier than room_info, but works for everyone."""
    return _profile(await s.get(f"https://www.tiktok.com/@{username}"))


async def user_by_id(s: AsyncSession, user_id: str) -> dict:
    """Look an account up by its permanent numeric ID, which survives username changes. TikTok's share
    link for it redirects to their profile under whatever they're called now (or to /404 if the account
    is gone). Raises UserNotFound when there's no such account."""
    r = await s.get(f"https://www.tiktok.com/share/user/{user_id}", allow_redirects=True)
    if "/404" in str(r.url):
        raise UserNotFound("no account with this ID")
    try:
        info = _profile(r)
    except ProfileHidden:  # the page is blank, but the address it sent us to still has their name in it
        name = normalize_username(str(r.url))
        if not name:
            raise
        try:
            info = {**await room_info(s, name), "username": name}
        except UserNotFound:  # never been live, so there's nothing to compare: go by the redirect
            info = {"user_id": str(user_id), "username": name}
    if info["user_id"] != str(user_id):  # never trust a redirect to someone else
        raise TikTokError("the ID lookup came back with a different account")
    return info


def _profile(r) -> dict:
    m = re.search(r'<script[^>]+id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>', r.text, re.S)
    if r.status_code != 200 or not m:
        raise TikTokError(f"profile page HTTP {r.status_code} (blocked / rate-limited?)")
    detail = json.loads(m.group(1)).get("__DEFAULT_SCOPE__", {}).get("webapp.user-detail") or {}
    user = (detail.get("userInfo") or {}).get("user") or {}
    if not user.get("id"):
        # 10221 = no such user. 209002 = there is one, but the page is blank unless you're logged in.
        if detail.get("statusCode") == 209002:
            raise ProfileHidden("TikTok only shows this profile to logged-in visitors")
        raise UserNotFound("user not found - check the spelling of the username")
    st = (detail.get("userInfo") or {}).get("statsV2") or (detail.get("userInfo") or {}).get("stats") or {}

    def n(*keys):
        for k in keys:
            try:
                if st.get(k) is not None:
                    return int(st[k])
            except (TypeError, ValueError):
                pass
        return None
    return {
        "signature": user.get("signature") or "",
        "bio_link": ((user.get("bioLink") or {}).get("link") or ""),
        "followers": n("followerCount"), "following": n("followingCount"),
        "hearts": n("heartCount", "heart"), "videos": n("videoCount"),
        "user_id": str(user["id"]),
        "sec_uid": user.get("secUid"),
        "username": normalize_username(user.get("uniqueId") or ""),
        "nickname": user.get("nickname"),
        "avatar": user.get("avatarThumb") or user.get("avatarMedium"),
        "room_id": None,
        "is_live": False,
    }


# Stream qualities from worst to best, as TikTok names them in its two formats.
_LIVE_QUALITY = ("ld", "SD1", "sd", "SD2", "hd", "HD1", "uhd", "FULL_HD1", "origin", "ORIGION")
_QUALITY_NAME = {"ld": "360p", "SD1": "360p", "sd": "480p", "SD2": "480p", "hd": "720p", "HD1": "720p",
                 "uhd": "1080p", "FULL_HD1": "1080p", "origin": "source", "ORIGION": "source"}
LIVE_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
           "Chrome/131.0.0.0 Safari/537.36")


# The choices for "record lives at": the highest quality to take (TikTok offers a few; lower ones are
# much smaller files). "source" = whatever the streamer sends, usually 1080p.
LIVE_QUALITIES = [("source", "Best available"), ("1080", "1080p"), ("720", "720p"), ("480", "480p"),
                  ("360", "360p")]
LIVE_QUALITY_KEYS = {k for k, _ in LIVE_QUALITIES}


def stream_height(label: str) -> int | None:
    """'720p' -> 720, '720x1280' -> 720 (the short side, so portrait and landscape compare fairly)."""
    if m := re.fullmatch(r"(\d{3,4})p", label or ""):
        return int(m.group(1))
    if m := re.fullmatch(r"(\d{3,4})x(\d{3,4})", label or ""):
        return min(int(m.group(1)), int(m.group(2)))
    return None


def cap_streams(streams: list[tuple[str, str]], cap: str) -> list[tuple[str, str]]:
    """Keep the streams at or below the chosen quality (best first). If TikTok doesn't offer anything
    that low, the lowest it does offer; if it doesn't say what quality its streams are, all of them."""
    if not (cap or "").isdigit():
        return streams
    known = [(s, h) for s in streams if (h := stream_height(s[1]))]
    ok = [s for s, h in known if h <= int(cap)]
    if ok:
        return ok
    if known:
        low = min(h for _, h in known)
        return [s for s, h in known if h == low]
    return streams


def cookie_header() -> str:
    """The TikTok cookies from cookies.txt as one Cookie header (for ffmpeg), or "" if there are none."""
    if not has_cookies():
        return ""
    try:
        jar = MozillaCookieJar(str(config.COOKIES_PATH))
        jar.load(ignore_discard=True, ignore_expires=True)
        return "; ".join(f"{c.name}={c.value}" for c in jar if "tiktok" in c.domain)
    except Exception as e:
        log.warning("could not load cookies.txt: %s", e)
        return ""


async def live_stream_urls(s: AsyncSession, room_id: str) -> list[tuple[str, str]]:
    """Every video stream TikTok offers for a live room, best first (FLV before HLS at the same
    quality), straight from TikTok's webcast API. Each is (url, quality label)."""
    r = await s.get("https://webcast.tiktok.com/webcast/room/info/", params={"aid": "1988", "room_id": room_id})
    try:
        d = r.json()
    except Exception:
        raise TikTokError(f"live room info HTTP {r.status_code} (blocked / rate-limited?)")
    code = d.get("status_code")
    if code == 4003110:
        raise LoginRequired("this live is 18+ / logged-in only - paste cookies from a logged-in "
                            "TikTok account (18+) in Settings")
    data = d.get("data") or {}
    if code or data.get("status") != 2:
        raise TikTokError(f"live room info: status_code {code}, room status {data.get('status')}")
    su = data.get("stream_url") or {}
    rank = {q: i for i, q in enumerate(_LIVE_QUALITY)}
    found: list[tuple[int, int, str, str]] = []  # (quality rank, prefer flv, url, label)
    try:
        inner = json.loads(su["live_core_sdk_data"]["pull_data"]["stream_data"])["data"]
    except (KeyError, TypeError, ValueError):
        inner = {}
    for q, v in inner.items():
        main = (v or {}).get("main") or {}
        try:
            sdk = json.loads(main.get("sdk_params") or "{}")
        except ValueError:
            sdk = {}
        if sdk.get("VCodec") == "" or q == "ao":
            continue  # audio-only rendition
        label = str(sdk.get("resolution") or _QUALITY_NAME.get(q, q))
        for kind, pref in (("flv", 1), ("hls", 0)):
            if str(main.get(kind) or "").startswith("http"):
                found.append((rank.get(q, -1), pref, main[kind], label))
    for q, url in (su.get("flv_pull_url") or {}).items():
        if str(url).startswith("http"):
            found.append((rank.get(q, -1), 1, url, _QUALITY_NAME.get(q, q)))
    # The plain HLS / RTMP links are TikTok's default rendition, which isn't always the best one: name
    # them by their real size where TikTok says it, so the quality setting can compare them.
    w, h = su.get("stream_size_width"), su.get("stream_size_height")
    default = su.get("default_resolution") or ""
    if isinstance(w, int) and isinstance(h, int) and w > 0 and h > 0:
        dlabel = f"{w}x{h}"
    else:
        dlabel = str((su.get("resolution_name") or {}).get(default) or "source")
    drank = rank.get(default, rank["origin"] - 1)
    for key in ("hls_pull_url", "rtmp_pull_url"):
        if str(su.get(key) or "").startswith("http"):
            found.append((drank, 0, su[key], dlabel))
    if not found:
        raise TikTokError("live room info: no stream URLs")
    out, seen = [], set()
    for _, _, url, label in sorted(found, reverse=True):
        if url not in seen:
            seen.add(url)
            out.append((url, label))
    return out


async def story_items(s: AsyncSession, user_id: str) -> list[dict]:
    r = await s.get(
        "https://www.tiktok.com/api/story/item_list/",
        params={"aid": "1988", "authorId": user_id, "count": "20", "cursor": "0", "loadBackward": "false"},
    )
    if r.status_code != 200:
        raise TikTokError(f"stories HTTP {r.status_code}")
    try:
        d = r.json()
    except Exception:
        raise TikTokError("stories: non-JSON response (blocked / rate-limited?)")
    return d.get("itemList") or []


def item_meta(it: dict) -> dict:
    """Caption and counts from a TikTok item (web API / page JSON)."""
    st = it.get("statsV2") or it.get("stats") or {}

    def n(*keys):
        for k in keys:
            v = st.get(k)
            try:
                return int(v) if v is not None else None
            except (TypeError, ValueError):
                continue
        return None
    return {"caption": it.get("desc") or "", "views": n("playCount"), "likes": n("diggCount"),
            "comments": n("commentCount"), "shares": n("shareCount")}


# yt-dlp prints this line (tab-separated JSON fields) for every post it saves.
META_TEMPLATE = "after_move:META\t%(id)j\t%(description)j\t%(view_count)j\t%(like_count)j\t%(comment_count)j\t%(repost_count)j"


def parse_meta_line(line: str) -> tuple[str, dict] | None:
    parts = line.split("\t")
    if len(parts) != 7 or parts[0] != "META":
        return None
    try:
        vals = [json.loads(p) if p not in ("", "NA") else None for p in parts[1:]]
    except ValueError:
        return None
    item_id, caption, views, likes, comments, shares = vals
    if not item_id:
        return None

    def num(v):
        return v if isinstance(v, int) else None
    return str(item_id), {"caption": caption if isinstance(caption, str) else "", "views": num(views),
                          "likes": num(likes), "comments": num(comments), "shares": num(shares)}


async def item_detail(s: AsyncSession, username: str, item_id: str) -> dict:
    """Full item JSON scraped from its web page (used for photo/slideshow posts yt-dlp can't do)."""
    r = await s.get(f"https://www.tiktok.com/@{username}/video/{item_id}")
    m = re.search(r'<script[^>]+id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>', r.text, re.S)
    if r.status_code != 200 or not m:
        raise TikTokError(f"item page HTTP {r.status_code}")
    scope = json.loads(m.group(1)).get("__DEFAULT_SCOPE__", {})
    item = ((scope.get("webapp.video-detail") or {}).get("itemInfo") or {}).get("itemStruct")
    if not item:
        raise TikTokError("item page: no item data")
    return item


_EXT = {"image/jpeg": "jpg", "image/webp": "webp", "image/png": "png", "image/heic": "heic",
        "video/mp4": "mp4"}


async def fetch_to(s: AsyncSession, url: str, stem: Path, default_ext: str) -> Path:
    """Download url to <stem>.<ext>, ext chosen from content-type."""
    r = await s.get(url, timeout=120)
    if r.status_code != 200 or not r.content:
        raise TikTokError(f"download HTTP {r.status_code}")
    ctype = (r.headers.get("content-type") or "").split(";")[0].strip()
    dest = stem.with_name(f"{stem.name}.{_EXT.get(ctype, default_ext)}")
    tmp = dest.with_name(dest.name + ".part")
    tmp.write_bytes(r.content)
    os.replace(tmp, dest)
    return dest


# -------------------------------------------------------------- yt-dlp ----

def ytdlp_env() -> dict:
    env = dict(os.environ)
    if (config.YTDLP_DIR / "yt_dlp").is_dir():
        env["PYTHONPATH"] = str(config.YTDLP_DIR) + os.pathsep + env.get("PYTHONPATH", "")
    env.setdefault("XDG_CACHE_HOME", str(config.CONFIG_DIR / ".cache"))
    env["PYTHONWARNINGS"] = "ignore"
    return env


# Photo slideshows have no video: older yt-dlp says "No video formats found"; newer ones offer the
# soundtrack only, which our video-only format filter (VIDEO_ONLY) rejects as "Requested format is
# not available". Either way, the caller downloads the images itself.
# yt-dlp failing to fetch the list of posts. TikTok does this for a moment now and then.
_LIST_FAIL_RE = re.compile(r"Failed to parse JSON|Unable to download JSON metadata: *(.*)", re.S)


def explain_ytdlp_error(line: str) -> tuple[str, bool]:
    """yt-dlp's error line in plain words, and whether it's likely just a blip worth trying again."""
    text = re.sub(r"^ERROR: *", "", line)
    text = re.sub(r"^(?:\[[\w:]+\] *)?MS4wLjABAAAA[\w-]+: *", "", text)  # the account's long internal ID
    text = re.split(r"; please report this issue| \(caused by ", text)[0].strip()
    if re.search(r"account is (?:likely either )?private", text, re.I):
        return ("this account is private - the cookies in Settings need to be from a TikTok account "
                "that follows them"), False
    if m := _LIST_FAIL_RE.search(text):
        if m.group(1) is None:
            return "TikTok sent back a blank reply instead of their posts", True
        if code := re.search(r"HTTP Error (\d+)", m.group(1)):
            return f"TikTok wouldn't send their posts (HTTP {code.group(1)})", True
        return f"couldn't reach TikTok for their posts ({m.group(1)[:120]})", True
    return text or line, False


NO_POSTS_RE = re.compile(r"account does not have any videos posted")  # an empty profile, not a failure
NO_FORMATS_RE = re.compile(r"\[TikTok\] (\d+): (?:No video formats found|Requested format is not available)")
VIDEO_ONLY = "b[vcodec!=none]/bv*+ba"


def ytdlp_cmd(proxy: str = "", login: bool = False) -> list[str]:
    cmd = [sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-progress", "--no-mtime",
           "--retries", "5", "--socket-timeout", "30"]
    if login and has_cookies():
        cmd += ["--cookies", str(config.COOKIES_PATH)]
    if proxy:
        cmd += ["--proxy", proxy]
    return cmd


async def ytdlp_version() -> str:
    p = await asyncio.create_subprocess_exec(
        *ytdlp_cmd(), "--version", env=ytdlp_env(),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    out, _ = await p.communicate()
    return out.decode().strip() or "?"


async def run_ytdlp(args: list[str], tag: str, proxy: str = "", raw: bool = False, login: bool = False,
                    meta: dict | None = None) -> tuple[int, list[str], list[str]]:
    """Run yt-dlp, return (exit code, saved file paths, error lines).

    Callers pass `--print after_move:filepath` so every finished file is echoed on stdout.
    With raw=True every other stdout line is returned instead of saved files.
    Pass a dict as `meta` (and `--print META_TEMPLATE`) to collect each saved post's caption and counts.
    """
    proc = await asyncio.create_subprocess_exec(
        *ytdlp_cmd(proxy, login), *args, env=ytdlp_env(),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    saved, errors = [], []
    root = str(config.DOWNLOAD_DIR.resolve())
    assert proc.stdout
    try:
        await _read_ytdlp(proc, saved, errors, root, tag, raw, meta)
        return await proc.wait(), saved, errors
    finally:
        if proc.returncode is None:  # cancelled (their account was deleted, or the app is stopping)
            proc.kill()
            await proc.wait()


async def _read_ytdlp(proc, saved: list, errors: list, root: str, tag: str, raw: bool, meta: dict | None) -> None:
    async for chunk in proc.stdout:
        line = chunk.decode(errors="replace").rstrip()
        if not line:
            continue
        if line.startswith("ERROR"):
            errors.append(line)
            if not raw and not (NO_FORMATS_RE.search(line) or NO_POSTS_RE.search(line)):  # caller handles photo posts / raw errors
                log.warning("[%s] yt-dlp: %s", tag, explain_ytdlp_error(line)[0][:300])
        elif line.startswith("WARNING"):
            log.debug("[%s] %s", tag, line)
        elif line.startswith("META\t"):
            if meta is not None and (m := parse_meta_line(line)):
                meta[m[0]] = m[1]
        elif raw:
            saved.append(line)
        elif os.path.isfile(line) and os.path.realpath(line).startswith(root):
            saved.append(line)
            log.info("[%s] saved %s", tag, os.path.basename(line))

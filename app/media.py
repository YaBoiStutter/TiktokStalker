"""Thumbnails and basic video info (length, resolution) for the per-account page.

Made with ffmpeg the first time something asks for them, then cached: the picture in /config/thumbs,
the numbers in the `media` table. One ffmpeg run gives both. At most two run at once, at low priority.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import shutil
import time
from pathlib import Path

from . import config

log = logging.getLogger("media")

THUMB_DIR = config.CONFIG_DIR / "thumbs"
THUMB_WIDTH = 300
VIDEO_EXT = {".mp4", ".webm", ".mov", ".mkv", ".ts", ".m4v"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic"}
AUDIO_EXT = {".mp3", ".m4a", ".aac", ".opus", ".ogg", ".wav"}  # a slideshow's sound (older versions saved only this)

_sem = asyncio.Semaphore(2)
_inflight: dict[str, asyncio.Task] = {}
_DUR = re.compile(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)")
_RES = re.compile(r"Stream #[^\n]*Video:[^\n]*?\b(\d{2,5})x(\d{2,5})\b")
_NICE = ["nice", "-n", "10"] if shutil.which("nice") else []


def is_video(path: str) -> bool:
    return Path(path).suffix.lower() in VIDEO_EXT


def is_image(path: str) -> bool:
    return Path(path).suffix.lower() in IMAGE_EXT


def is_audio(path: str) -> bool:
    return Path(path).suffix.lower() in AUDIO_EXT


def thumb_path(rel: str) -> Path:
    return THUMB_DIR / (hashlib.sha1(rel.encode()).hexdigest() + ".jpg")


def drop(db, rel: str) -> None:
    """Forget a file's thumbnail and info (it was deleted)."""
    thumb_path(rel).unlink(missing_ok=True)
    db.conn.execute("DELETE FROM media WHERE path = ?", (rel,))


async def ensure(db, rel: str) -> dict | None:
    """Thumbnail + info for one file under the downloads folder; cached until the file changes."""
    src = config.DOWNLOAD_DIR / rel
    try:
        mtime = src.stat().st_mtime
    except OSError:
        return None
    row = db.conn.execute("SELECT * FROM media WHERE path = ?", (rel,)).fetchone()
    if row and row["mtime"] == mtime and thumb_path(rel).exists():
        return dict(row)
    task = _inflight.get(rel)
    if task is None:
        task = asyncio.create_task(_make(db, rel, src, mtime))
        _inflight[rel] = task
        task.add_done_callback(lambda _t: _inflight.pop(rel, None))
    return await asyncio.shield(task)


async def _make(db, rel: str, src: Path, mtime: float) -> dict | None:
    out = thumb_path(rel)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp.jpg")
    scale = f"scale={THUMB_WIDTH}:-2:flags=bicubic"
    async with _sem:
        err = ""
        # Videos: a frame from 1s in (skips black first frames); retry from the start for very short clips.
        seeks = (["-ss", "1"], []) if is_video(rel) else ([],)
        for seek in seeks:
            proc = await asyncio.create_subprocess_exec(
                *_NICE, "ffmpeg", "-hide_banner", "-nostdin", "-y", *seek, "-i", str(src),
                "-frames:v", "1", "-vf", scale, "-q:v", "5", str(tmp),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await proc.communicate()
            err = stderr.decode(errors="replace")
            if proc.returncode == 0 and tmp.exists() and tmp.stat().st_size > 0:
                break
    info = {"path": rel, "mtime": mtime, "duration": None, "width": None, "height": None}
    if m := _DUR.search(err):
        h, mi, s = m.groups()
        info["duration"] = int(h) * 3600 + int(mi) * 60 + float(s)
    if m := _RES.search(err):
        info["width"], info["height"] = int(m.group(1)), int(m.group(2))
    if not is_video(rel):
        info["duration"] = None  # images report a meaningless 0.04s
    if tmp.exists() and tmp.stat().st_size > 0:
        os.replace(tmp, out)
    else:
        tmp.unlink(missing_ok=True)
        log.debug("no thumbnail for %s: %s", rel, err[-300:])
    db.conn.execute(
        "INSERT OR REPLACE INTO media (path, mtime, duration, width, height) VALUES (?, ?, ?, ?, ?)",
        (rel, mtime, info["duration"], info["width"], info["height"]),
    )
    return info


def known(db, paths: list[str]) -> dict[str, dict]:
    """Cached info for these files (only the ones already worked out)."""
    out = {}
    for i in range(0, len(paths), 500):
        chunk = paths[i:i + 500]
        q = ",".join("?" * len(chunk))
        for r in db.conn.execute(f"SELECT * FROM media WHERE path IN ({q})", chunk):
            out[r["path"]] = dict(r)
    return out


def items(db, username: str) -> list[dict]:
    """An account's saved files grouped into items (a slideshow is one item with many images),
    newest first by when it went up on TikTok."""
    groups: dict[tuple, dict] = {}
    for r in db.conn.execute(
        "SELECT path, kind, item, posted, bytes, mtime FROM files WHERE username = ? "
        "AND kind IN ('posts', 'stories', 'lives') ORDER BY path", (username,)
    ):
        key = (r["kind"], r["item"] or r["path"])
        g = groups.get(key)
        if g is None:
            g = groups[key] = {"kind": r["kind"], "key": key[1], "files": [], "bytes": 0,
                               "posted": r["posted"], "downloaded": 0}
        g["files"].append(r["path"])
        g["bytes"] += r["bytes"]
        g["downloaded"] = max(g["downloaded"], r["mtime"])
    out = []
    for g in groups.values():
        files = g["files"]
        videos = [f for f in files if is_video(f)]
        images = [f for f in files if is_image(f)]
        audio = [f for f in files if is_audio(f)]
        g["primary"] = (videos or images or audio or files)[0]
        g["type"] = "video" if videos else "photos" if images else "audio" if audio else "other"
        g["images"] = images
        g["audio"] = audio[0] if audio and not videos else None
        g["ts"] = posted_time(g["key"], g["posted"], g["downloaded"])
        g["id"] = g["key"] if g["key"].isdigit() else None
        out.append(g)
    out.sort(key=lambda g: g["ts"], reverse=True)
    return out


def posted_time(key: str, posted: str | None, fallback: float) -> float:
    """When it went up: TikTok IDs carry their creation time in the top 32 bits."""
    if key.isdigit():
        ts = int(key) >> 32
        if 1_400_000_000 < ts < time.time() + 86400:
            return float(ts)
    if posted:
        try:
            day = time.mktime(time.strptime(posted[:8], "%Y%m%d"))
            # lives are named <user>_<date>_<time>: use the time too
            m = re.search(r"_(\d{8})_(\d{6})$", key)
            return time.mktime(time.strptime("".join(m.groups()), "%Y%m%d%H%M%S")) if m else day
        except ValueError:
            pass
    return fallback


async def warm(db, username: str) -> None:
    """Make thumbnails for an account's new items in the background, so its page opens ready."""
    todo = [g["primary"] for g in items(db, username) if g["type"] in ("video", "photos")]
    have = known(db, todo)
    for p in todo:
        if p not in have:
            try:
                await ensure(db, p)
            except Exception:
                log.exception("thumbnail failed for %s", p)


def prune(db) -> None:
    """Drop thumbnails/info for files that no longer exist (deleted outside the app)."""
    gone = [r["path"] for r in db.conn.execute(
        "SELECT m.path FROM media m LEFT JOIN files f ON f.path = m.path WHERE f.path IS NULL")]
    for p in gone:
        drop(db, p)
    if gone:
        log.info("removed %d old thumbnail(s)", len(gone))

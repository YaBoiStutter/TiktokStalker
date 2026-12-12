"""Thumbnails and basic video info (length, resolution) for the per-account page.

Made with ffmpeg the first time something asks for them, then cached: the picture in /config/thumbs,
the numbers in the `media` table. One ffmpeg run gives both. At most two run at once, at low priority.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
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
PROBE_V = 1  # bump to make every file be looked at again (when probe() learns something new)
PROBE_COLS = ("container", "vcodec", "vprofile", "pix_fmt", "fps", "vbitrate", "hdr", "acodec", "aprofile",
              "sample_rate", "channels", "abitrate", "bitrate")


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
        if (row["probed"] or 0) >= PROBE_V:
            return dict(row)
        return await probe_only(db, rel)  # picture's fine, just missing the codec details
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
    p = await probe(src)
    for k, v in p.items():  # ffprobe's numbers are better; keep ffmpeg's where it found nothing
        if v is not None or k not in info:
            info[k] = v
    if not is_video(rel):
        info["duration"] = None
    _save(db, rel, mtime, info)
    return info


def _save(db, rel: str, mtime: float, info: dict) -> None:
    cols = ("path", "mtime", "duration", "width", "height", *PROBE_COLS, "probed")
    row = {**info, "path": rel, "mtime": mtime, "probed": PROBE_V}
    db.conn.execute(f"INSERT OR REPLACE INTO media ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                    tuple(row.get(c) for c in cols))


async def probe_only(db, rel: str) -> dict | None:
    """Codec details for one file without making a thumbnail (keeps any thumbnail it already has)."""
    src = config.DOWNLOAD_DIR / rel
    try:
        mtime = src.stat().st_mtime
    except OSError:
        return None
    row = db.conn.execute("SELECT * FROM media WHERE path = ?", (rel,)).fetchone()
    if row and row["mtime"] == mtime and (row["probed"] or 0) >= PROBE_V:
        return dict(row)
    async with _sem:
        info = await probe(src)
    if not info:  # unreadable: remember that, so the sweep doesn't keep trying it
        info = {k: row[k] for k in ("duration", "width", "height")} if row else {}
    if not is_video(rel):
        info["duration"] = None
    _save(db, rel, mtime, info)
    return {**info, "path": rel, "mtime": mtime}


def _num(v, kind=int):
    try:
        return kind(v) if v not in (None, "", "N/A") else None
    except (TypeError, ValueError):
        return None


def _rate(v) -> float | None:
    """'30000/1001' -> 29.97"""
    try:
        a, _, b = str(v).partition("/")
        f = float(a) / float(b or 1)
        return round(f, 3) if 0 < f < 1000 else None
    except (TypeError, ValueError, ZeroDivisionError):
        return None


async def probe(src: Path) -> dict:
    """Container, codecs, bitrates etc. from ffprobe (reads headers only, no decoding)."""
    exe = shutil.which("ffprobe")
    if not exe:
        return {}
    proc = await asyncio.create_subprocess_exec(
        *_NICE, exe, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(src),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), 30)
        data = json.loads(out or b"{}")
    except (asyncio.TimeoutError, ValueError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        return {}
    fmt = data.get("format") or {}
    streams = data.get("streams") or []
    v = next((s for s in streams if s.get("codec_type") == "video"
              and not (s.get("disposition") or {}).get("attached_pic")), None)
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    info = {"container": fmt.get("format_name"), "bitrate": _num(fmt.get("bit_rate")),
            "duration": _num(fmt.get("duration"), float)}
    if v:
        w, h = _num(v.get("width")), _num(v.get("height"))
        rot = next((_num(sd.get("rotation")) for sd in v.get("side_data_list") or [] if "rotation" in sd), None)
        if rot and abs(rot) % 180 == 90:
            w, h = h, w
        info.update(vcodec=v.get("codec_name"), vprofile=v.get("profile"), pix_fmt=v.get("pix_fmt"),
                    width=w, height=h, fps=_rate(v.get("avg_frame_rate")) or _rate(v.get("r_frame_rate")),
                    vbitrate=_num(v.get("bit_rate")),
                    hdr=int(v.get("color_transfer") in ("smpte2084", "arib-std-b67")))
    if a:
        info.update(acodec=a.get("codec_name"), aprofile=a.get("profile"),
                    sample_rate=_num(a.get("sample_rate")), channels=_num(a.get("channels")),
                    abitrate=_num(a.get("bit_rate")))
    return info


async def sweep(db) -> None:
    """Fill in codec details for files saved before they were recorded: a few at a time, forever, at low
    priority. New downloads get theirs with their thumbnail; this catches everything else."""
    await asyncio.sleep(120)
    exts = tuple(VIDEO_EXT | IMAGE_EXT | AUDIO_EXT)
    while True:
        todo = [r["path"] for r in db.conn.execute(
            "SELECT f.path FROM files f LEFT JOIN media m ON m.path = f.path "
            "WHERE f.kind IN ('posts', 'stories', 'lives') AND (m.path IS NULL OR COALESCE(m.probed, 0) < ? "
            "OR m.mtime != f.mtime) LIMIT 200", (PROBE_V,)) if r["path"].lower().endswith(exts)]
        if not todo:
            await asyncio.sleep(900)
            continue
        for p in todo:
            try:
                await probe_only(db, p)
            except Exception:
                log.exception("couldn't read %s", p)
            await asyncio.sleep(0.3)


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


# ------------------------------------------------------- plain-English names ----
CODEC_NAMES = {
    "h264": "H.264 (AVC)", "hevc": "H.265 (HEVC)", "vp9": "VP9", "av1": "AV1", "vp8": "VP8", "mpeg4": "MPEG-4",
    "mjpeg": "JPEG", "png": "PNG", "webp": "WebP", "gif": "GIF", "bmp": "BMP",
    "aac": "AAC", "mp3": "MP3", "opus": "Opus", "vorbis": "Vorbis", "flac": "FLAC", "ac3": "AC-3", "eac3": "E-AC-3",
}
TYPE_NAMES = {
    ".mp4": "MP4 video", ".m4v": "MP4 video", ".mov": "QuickTime video", ".webm": "WebM video", ".mkv": "Matroska video",
    ".ts": "MPEG-TS recording", ".jpg": "JPEG image", ".jpeg": "JPEG image", ".png": "PNG image", ".webp": "WebP image",
    ".gif": "GIF image", ".heic": "HEIC image", ".mp3": "MP3 audio", ".m4a": "AAC audio (M4A)", ".aac": "AAC audio",
    ".opus": "Opus audio", ".ogg": "Ogg audio", ".wav": "WAV audio",
}
CONTAINER_NAMES = {"mov,mp4,m4a,3gp,3g2,mj2": "MP4 / QuickTime", "mpegts": "MPEG transport stream",
                   "matroska,webm": "Matroska / WebM", "image2": "Still image", "png_pipe": "Still image",
                   "jpeg_pipe": "Still image", "webp_pipe": "Still image", "mp3": "MP3", "flv": "Flash video"}


def codec_name(c: str | None) -> str:
    return CODEC_NAMES.get(c or "", (c or "?").upper())


def kbps(bps) -> str | None:
    return f"{bps / 1000:,.0f} kb/s" if bps else None


def res_label(w, h) -> str | None:
    """1080x1920 -> '1080p' (by the short side, so portrait and landscape read the same)."""
    if not w or not h:
        return None
    short = min(w, h)
    return "4K" if short >= 2100 else f"{short}p"


def aspect(w, h) -> str | None:
    if not w or not h:
        return None
    for a, b in ((9, 16), (16, 9), (3, 4), (4, 3), (1, 1), (4, 5), (5, 4), (2, 3), (3, 2)):
        if abs(w / h - a / b) < 0.02:
            return f"{a}:{b}"
    return f"{w / h:.2f}:1"


def fps_label(f) -> str | None:
    if not f:
        return None
    return f"{f:.0f} fps" if abs(f - round(f)) < 0.05 else f"{f:.2f} fps"


def channels_label(n) -> str:
    return {1: "mono", 2: "stereo", 6: "5.1"}.get(n or 0, f"{n} channels" if n else "")


def describe(rel: str, nbytes: int, m: dict | None) -> list[tuple[str, list[tuple[str, str]]]]:
    """Sections of (label, value) rows for the viewer's Properties window."""
    m = m or {}
    ext = Path(rel).suffix.lower()
    size = f"{nbytes / 1e6:,.1f} MB" if nbytes >= 1e6 else f"{nbytes / 1e3:,.0f} KB"
    rows = [("Name", Path(rel).name), ("Folder", str(Path(rel).parent)),
            ("Type", TYPE_NAMES.get(ext, (ext[1:] or "?").upper() + " file")),
            ("Size", f"{size} ({nbytes:,} bytes)")]
    if m.get("container"):
        rows.append(("Container", CONTAINER_NAMES.get(m["container"], m["container"])))
    out = [("File", rows)]
    w, h = m.get("width"), m.get("height")
    if m.get("vcodec"):
        pic = []
        if is_video(rel) and m.get("duration"):
            d = int(round(m["duration"]))
            pic.append(("Length", f"{d // 3600}:{d // 60 % 60:02d}:{d % 60:02d}" if d >= 3600 else f"{d // 60}:{d % 60:02d}"))
        if w and h:
            pic.append(("Resolution", f"{w} × {h}  ({res_label(w, h)}, {aspect(w, h)})"))
        if is_video(rel):
            pic.append(("Frame rate", fps_label(m.get("fps")) or "?"))
        codec = codec_name(m["vcodec"]) + (f" · {m['vprofile']}" if m.get("vprofile") else "")
        pic.append(("Codec", codec))
        if m.get("pix_fmt"):
            pic.append(("Pixels", m["pix_fmt"] + (" · HDR" if m.get("hdr") else "")))
        if is_video(rel) and kbps(m.get("vbitrate")):
            pic.append(("Bitrate", kbps(m["vbitrate"])))
        out.append(("Video" if is_video(rel) else "Image", pic))
    if m.get("acodec"):
        snd = [("Codec", codec_name(m["acodec"]) + (f" · {m['aprofile']}" if m.get("aprofile") else ""))]
        bits = [f"{m['sample_rate'] / 1000:g} kHz" if m.get("sample_rate") else "", channels_label(m.get("channels"))]
        if any(bits):
            snd.append(("Format", " ".join(b for b in bits if b)))
        if kbps(m.get("abitrate")):
            snd.append(("Bitrate", kbps(m["abitrate"])))
        if not m.get("vcodec") and m.get("duration"):
            d = int(round(m["duration"]))
            snd.insert(0, ("Length", f"{d // 60}:{d % 60:02d}"))
        out.append(("Audio", snd))
    elif m.get("vcodec") and is_video(rel):
        out.append(("Audio", [("Codec", "none (silent)")]))
    if is_video(rel) and kbps(m.get("bitrate")):
        out[0][1].append(("Overall bitrate", kbps(m["bitrate"])))
    return out

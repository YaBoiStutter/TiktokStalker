"""Cutting the good bits out of a saved live without re-encoding, like LosslessCut.

ffmpeg copies the chosen stretches as they are, which is quick and loses no quality. The catch is that a
video can only be cut into at a keyframe, so a part can start a little earlier than asked, never later.
New files get names of their own and the original is only deleted once the result has been checked."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import secrets
import shutil
import time
from pathlib import Path

from . import config, media

log = logging.getLogger("trim")

MAX_PARTS = 50
MIN_PART = 0.5    # seconds
SLACK = 15        # how much longer than asked a part may come out (the wait for a keyframe)
_NAME = re.compile(r"^(.*_)(\d{8}_\d{6})$")
_lock = asyncio.Lock()
jobs: dict[str, dict] = {}


class TrimError(Exception):
    pass


def tidy(parts, duration: float) -> list[tuple[float, float]]:
    """In order, inside the video, with overlapping ones merged."""
    out: list[list[float]] = []
    try:
        clean = sorted((max(0.0, float(a)), min(duration, float(b))) for a, b in parts)
    except (TypeError, ValueError):
        raise TrimError("Those times don't make sense.")
    for a, b in clean:
        if not b - a >= MIN_PART:  # (also catches NaN)
            continue
        if out and a <= out[-1][1] + 0.05:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    if not out:
        raise TrimError("Choose at least one part to keep.")
    if len(out) > MAX_PARTS:
        raise TrimError(f"That's too many parts ({MAX_PARTS} at most).")
    return [(a, b) for a, b in out]


def _free_name(src: Path, offset: float) -> Path:
    """Lives are named after when they started, so a part is named after when *it* started. Always a new
    name: the browser and the thumbnails remember files by name."""
    if m := _NAME.match(src.stem):
        try:
            t = time.mktime(time.strptime(m.group(2), "%Y%m%d_%H%M%S")) + int(offset)
            while True:
                p = src.with_name(m.group(1) + time.strftime("%Y%m%d_%H%M%S", time.localtime(t)) + ".mp4")
                if not any(p.with_suffix(e).exists() for e in (".mp4", ".ts", ".flv")):
                    return p
                t += 1
        except (ValueError, OverflowError):
            pass
    n = 1
    while (p := src.with_name(f"{src.stem}_part{n}.mp4")).exists():
        n += 1
    return p


async def _ffmpeg(args: list[str], out: Path, tick) -> None:
    proc = await asyncio.create_subprocess_exec(
        *media._NICE, "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", *args, "-f", "mp4", str(out),
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    talk = asyncio.create_task(proc.communicate())
    try:
        while not talk.done():
            await asyncio.wait([talk], timeout=0.5)
            tick(out)
        if proc.returncode:
            log.warning("ffmpeg: %s", talk.result()[1].decode(errors="replace")[-400:])
            raise TrimError("ffmpeg couldn't cut this video. The original is untouched.")
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        talk.cancel()


async def _check(p: Path, wanted: float, parts: int) -> None:
    info = await media.probe(p)
    got = info.get("duration") or 0
    if not info.get("vcodec") or not wanted - 1 - parts <= got <= wanted + SLACK * parts:
        raise TrimError(f"The result didn't come out right ({got:.0f}s instead of {wanted:.0f}s), so nothing was changed.")


async def cut(src: Path, parts, join: bool, job: dict) -> list[Path]:
    """Save the parts of src as one new video, or one each. Returns the new files; src is left alone."""
    st = src.stat()
    whole = await media.probe(src)
    duration = whole.get("duration") or 0
    if not duration or not whole.get("vcodec"):
        raise TrimError("Couldn't read this video.")
    parts = tidy(parts, duration)
    join = join and len(parts) > 1
    keep = sum(b - a for a, b in parts)
    estimate = st.st_size * min(1, keep / duration)
    work = estimate * (2 if join else 1)
    if shutil.disk_usage(src.parent).free < work * 1.1 + 50e6:
        raise TrimError("There isn't enough free space to save it.")
    done = 0

    def tick(out: Path) -> None:
        try:
            job["pct"] = min(99, int(100 * (done + out.stat().st_size) / max(work, 1)))
        except OSError:
            pass
    tag = secrets.token_hex(3)
    temps = [src.with_name(f".trim-{tag}-{i}.part") for i in range(len(parts))]
    joined, listing = src.with_name(f".trim-{tag}-all.part"), src.with_name(f".trim-{tag}-list.part")
    made: list[Path] = []
    try:
        for (a, b), t in zip(parts, temps):
            await _ffmpeg([*(["-ss", f"{a:.3f}"] if a else []), "-i", str(src), "-t", f"{b - a:.3f}",
                           "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", "-avoid_negative_ts", "make_zero",
                           *([] if join else ["-movflags", "+faststart"])], t, tick)
            await _check(t, b - a, 1)
            done += t.stat().st_size
        ready = [(t, a) for t, (a, _) in zip(temps, parts)]
        if join:
            listing.write_text("".join("file '%s'\n" % str(t).replace("'", "'\\''") for t in temps))
            await _ffmpeg(["-f", "concat", "-safe", "0", "-i", str(listing), "-map", "0", "-c", "copy",
                           "-movflags", "+faststart"], joined, tick)
            await _check(joined, keep, len(parts))
            ready = [(joined, parts[0][0])]
        for t, a in ready:
            dst = _free_name(src, a)
            os.utime(t, (st.st_atime, st.st_mtime))  # still downloaded when it was: only the length changed
            os.replace(t, dst)
            made.append(dst)
        return made
    except BaseException:
        for p in made:
            p.unlink(missing_ok=True)
        raise
    finally:
        for p in (*temps, joined, listing):
            p.unlink(missing_ok=True)


async def run(db, worker, username: str, rel: str, parts, join: bool, replace: bool, job: dict) -> None:
    """The whole job, in the background: cut, swap or add, and bring the counts up to date."""
    src = config.DOWNLOAD_DIR / rel
    try:
        async with _lock:  # one at a time: it's all disk work
            before = src.stat().st_size
            made = await cut(src, parts, join, job)
            after = sum(p.stat().st_size for p in made)
            if replace:
                src.unlink(missing_ok=True)
                media.drop(db, rel)
        if db.account(username):
            db.bump(username, "n_lives", len(made) - (1 if replace else 0))
        await worker._measure(username)
        what = "clip" if len(made) == 1 else f"{len(made)} clips"
        from .stats import size
        job.update(state="done", pct=100, key=made[0].stem, msg=f"Saved {what} ({size(after)}). " + (
            f"Original deleted, {size(max(0, before - after))} freed." if replace else "The original is still there."))
        log.info("[%s] trimmed %s -> %s (%s -> %s)%s", username, src.name, ", ".join(p.name for p in made),
                 size(before), size(after), ", original deleted" if replace else "")
    except asyncio.CancelledError:
        job.update(state="failed", msg="The app restarted before it finished. The original is untouched.")
        raise
    except TrimError as e:
        job.update(state="failed", msg=str(e))
        log.warning("[%s] couldn't trim %s: %s", username, src.name, e)
    except Exception as e:
        job.update(state="failed", msg=f"It didn't work: {getattr(e, 'strerror', None) or e}")
        log.exception("[%s] couldn't trim %s", username, src.name)
    finally:
        job["ended"] = time.time()


def working(username: str) -> bool:
    return any(j["user"] == username and j["state"] == "working" for j in jobs.values())


def start(db, worker, username: str, rel: str, parts, join: bool, replace: bool) -> str:
    now = time.time()
    for k in [k for k, j in jobs.items() if j.get("ended") and now - j["ended"] > 3600]:
        del jobs[k]
    if any(j["rel"] == rel and j["state"] == "working" for j in jobs.values()):
        raise TrimError("This live is already being trimmed.")
    k = secrets.token_hex(8)
    jobs[k] = {"state": "working", "pct": 0, "msg": "", "rel": rel, "user": username}
    worker._spawn(run(db, worker, username, rel, parts, join, replace, jobs[k]))
    return k

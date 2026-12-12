"""Numbers and chart geometry for the Stats page.

Everything comes from the `files` index (filled by the worker's disk counts), so this page never
touches the disks. Charts are plain SVG built here; the template just draws the shapes.
"""
from __future__ import annotations

import math
import os
import time
from datetime import date, datetime, timedelta

from . import config, media

# Validated categorical palette (colour-blind separation + 3:1 contrast on white): fixed order.
KINDS = [("posts", "Posts", "#3b55c4"), ("stories", "Stories", "#18a58a"), ("lives", "Lives", "#d23f3f")]
SINGULAR = {"posts": "post", "stories": "story", "lives": "live"}
COLOR = {k: c for k, _, c in KINDS}
OTHER = "#8a8aa3"
ITEM = "COUNT(DISTINCT username || '/' || COALESCE(item, path))"  # a photo post = one item, many files


def size(n) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1000:
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1000
    return f"{n:.2f} TB"


def compact(n: float) -> str:
    return f"{n / 1000:.0f}K" if n >= 10000 else f"{n:,.0f}"


def nice_max(v: float, whole: bool = False) -> tuple[float, float]:
    """A round axis maximum >= v and its tick step (about 4 steps). whole=True for counts:
    never a fractional tick (a max of 2 gives 0, 1, 2 rather than 0, 0.5, 1, 1.5, 2)."""
    if whole and v <= 4:
        return max(1, math.ceil(v)), 1
    if v <= 0:
        return 4, 1
    step = v / 4
    mag = 10 ** math.floor(math.log10(step))
    for m in (1, 2, 2.5, 5, 10):
        if m * mag >= step:
            step = m * mag
            break
    return step * 4, step


def ticks(top: float, step: float) -> list[float]:
    return [step * n for n in range(int(round(top / step)) + 1)]


def bytes_axis(v: float) -> tuple[float, float, float, str]:
    """Axis max/step in a single unit for byte values: (max, step, divisor, unit)."""
    for div, unit in ((1e12, "TB"), (1e9, "GB"), (1e6, "MB"), (1e3, "KB")):
        if v >= div:
            break
    else:
        div, unit = 1, "B"
    top, step = nice_max(v / div)
    return top, step, div, unit


def top_rounded(x: float, y: float, w: float, h: float, r: float = 4) -> str:
    """Rect path with rounded top corners only (square at the baseline)."""
    r = min(r, w / 2, h)
    return (f"M{x:.1f},{y + h:.1f} V{y + r:.1f} Q{x:.1f},{y:.1f} {x + r:.1f},{y:.1f} "
            f"H{x + w - r:.1f} Q{x + w:.1f},{y:.1f} {x + w:.1f},{y + r:.1f} V{y + h:.1f} Z")


def right_rounded(x: float, y: float, w: float, h: float, r: float = 4) -> str:
    """Rect path with rounded right corners only (square at the left baseline)."""
    r = min(r, h / 2, w)
    return (f"M{x:.1f},{y:.1f} H{x + w - r:.1f} Q{x + w:.1f},{y:.1f} {x + w:.1f},{y + r:.1f} "
            f"V{y + h - r:.1f} Q{x + w:.1f},{y + h:.1f} {x + w - r:.1f},{y + h:.1f} H{x:.1f} Z")


def _plural(n: int, word: str) -> str:
    if n == 1:
        return f"{n} {word}"
    return f"{n} {word[:-1]}ies" if word.endswith("y") else f"{n} {word}s"


# --------------------------------------------------------------- charts ----
W, PAD_L, PAD_R = 640, 44, 10


def daily_chart(db, days: int = 30) -> dict:
    """Stacked columns: items downloaded per day, by type."""
    today = date.today()
    start = today - timedelta(days=days - 1)
    since = time.mktime(start.timetuple())
    counts: dict[str, dict[str, int]] = {}
    sizes: dict[str, int] = {}
    for r in db.query(f"""SELECT date(mtime, 'unixepoch', 'localtime') d, kind, {ITEM} n, SUM(bytes) b
                          FROM files WHERE mtime >= ? AND kind IN ('posts','stories','lives')
                          GROUP BY d, kind""", (since,)):
        counts.setdefault(r["d"], {})[r["kind"]] = r["n"]
        sizes[r["d"]] = sizes.get(r["d"], 0) + (r["b"] or 0)
    day_list = [start + timedelta(days=i) for i in range(days)]
    totals = [sum(counts.get(d.isoformat(), {}).values()) for d in day_list]
    top, step = nice_max(max(totals) if totals else 0, whole=True)
    H, PT, PB = 190, 10, 22
    ph = H - PT - PB
    slot = (W - PAD_L - PAD_R) / days
    bw = min(24, slot * 0.7)
    shapes, hits, xlabels, rows = [], [], [], []
    for i, d in enumerate(day_list):
        key = d.isoformat()
        c = counts.get(key, {})
        x = PAD_L + i * slot + (slot - bw) / 2
        y_base = PT + ph
        present = [(k, c.get(k, 0)) for k, _, _ in KINDS if c.get(k, 0)]
        for j, (k, n) in enumerate(present):
            h = n / top * ph
            gap = 2 if j < len(present) - 1 else 0  # 2px surface gap between stacked segments
            y = y_base - h
            seg_h = max(h - gap, 1)
            if j == len(present) - 1:
                shapes.append({"d": top_rounded(x, y, bw, seg_h), "fill": COLOR[k]})
            else:
                shapes.append({"d": f"M{x:.1f},{y + gap:.1f} h{bw:.1f} v{seg_h:.1f} h{-bw:.1f} Z", "fill": COLOR[k]})
            y_base = y
        label = d.strftime("%a %d %b")
        tip = label + ": " + (", ".join(_plural(c.get(k, 0), SINGULAR[k]) for k, _, _ in KINDS)
                              + f" ({size(sizes.get(key, 0))})" if totals[i] else "nothing new")
        hits.append({"x": PAD_L + i * slot, "y": PT, "w": slot, "h": ph, "tip": tip})
        if i % 5 == 0 or i == days - 1:
            xlabels.append({"x": x + bw / 2, "label": d.strftime("%d %b")})
        rows.append({"day": label, **{k: c.get(k, 0) for k, _, _ in KINDS}, "size": size(sizes.get(key, 0))})
    grid = [{"y": PT + ph - v / top * ph, "label": compact(v)}
            for v in ticks(top, step)]
    return {"w": W, "h": H, "x0": PAD_L, "x1": W - PAD_R, "base": PT + ph, "grid": grid, "shapes": shapes,
            "hits": hits, "xlabels": xlabels, "rows": list(reversed(rows)), "empty": not any(totals),
            "total": sum(totals)}


def growth_chart(db) -> dict:
    """Line + wash: space used by files still on disk, by the day they were downloaded."""
    rs = db.query("""SELECT date(mtime, 'unixepoch', 'localtime') d, SUM(bytes) b
                     FROM files GROUP BY d ORDER BY d""")
    if not rs:
        return {"empty": True}
    first = date.fromisoformat(rs[0]["d"])
    per_day = {r["d"]: r["b"] or 0 for r in rs}
    n_days = (date.today() - first).days + 1
    # Up to ~120 points: daily for short histories, wider buckets for long ones.
    bucket = max(1, math.ceil(n_days / 120))
    pts, running = [], 0
    for i in range(0, n_days, bucket):
        for k in range(bucket):
            d = first + timedelta(days=i + k)
            running += per_day.get(d.isoformat(), 0)
        pts.append((min(first + timedelta(days=i + bucket - 1), date.today()), running))
    top, step, div, unit = bytes_axis(pts[-1][1])
    H, PT, PB = 190, 14, 22
    ph = H - PT - PB
    span = max(len(pts) - 1, 1)
    xy = [(PAD_L + i / span * (W - PAD_L - PAD_R - 60), PT + ph - (b / div) / top * ph)
          for i, (_, b) in enumerate(pts)]
    if len(xy) == 1:
        xy = [(PAD_L, xy[0][1]), (W - PAD_R - 60, xy[0][1])]
        pts = pts * 2
    line = "M" + " L".join(f"{x:.1f},{y:.1f}" for x, y in xy)
    area = line + f" L{xy[-1][0]:.1f},{PT + ph:.1f} L{xy[0][0]:.1f},{PT + ph:.1f} Z"
    hw = (xy[1][0] - xy[0][0]) if len(xy) > 1 else 10
    hits = [{"x": x - hw / 2, "y": PT, "w": hw, "h": ph, "cx": x, "cy": y,
             "tip": f"{d.strftime('%d %b %Y')}: {size(b)}"} for (x, y), (d, b) in zip(xy, pts)]
    xl_every = max(1, len(pts) // 5)
    xlabels = [{"x": xy[i][0], "label": pts[i][0].strftime("%d %b")} for i in range(0, len(pts), xl_every)]
    grid = [{"y": PT + ph - v / top * ph, "label": f"{v:g} {unit}"} for v in ticks(top, step)]
    rows = [{"day": d.strftime("%d %b %Y"), "size": size(b)} for d, b in reversed(pts)]
    return {"w": W, "h": H, "x0": PAD_L, "x1": W - PAD_R, "base": PT + ph, "line": line, "area": area,
            "end": {"x": xy[-1][0], "y": xy[-1][1], "label": size(pts[-1][1])}, "hits": hits, "grid": grid,
            "xlabels": xlabels, "rows": rows, "empty": False, "per": "day" if bucket == 1 else f"{bucket} days"}


def account_chart(db, limit: int = 12) -> dict:
    """Horizontal stacked bars: space per account, by type."""
    data: dict[str, dict[str, int]] = {}
    for r in db.query("SELECT username, kind, SUM(bytes) b FROM files GROUP BY username, kind"):
        k = r["kind"] if r["kind"] in COLOR else "other"
        per = data.setdefault(r["username"], {})
        per[k] = per.get(k, 0) + (r["b"] or 0)
    ranked = sorted(data.items(), key=lambda kv: -sum(kv[1].values()))
    if len(ranked) > limit:
        rest = ranked[limit - 1:]
        merged: dict[str, int] = {}
        for _, v in rest:
            for k, b in v.items():
                merged[k] = merged.get(k, 0) + b
        ranked = ranked[:limit - 1] + [(f"{len(rest)} others", merged)]
    if not ranked:
        return {"empty": True}
    LBL, VAL, ROW, BAR = 120, 70, 24, 14
    biggest = max(sum(v.values()) for _, v in ranked) or 1
    pw = W - LBL - VAL
    bars, hits = [], []
    for i, (name, v) in enumerate(ranked):
        y = 6 + i * ROW
        x = LBL
        segs = [(k, v.get(k, 0)) for k in [*COLOR, "other"] if v.get(k, 0)]
        for j, (k, b) in enumerate(segs):
            w = max(b / biggest * pw, 1)
            gap = 2 if j < len(segs) - 1 else 0
            fill = COLOR.get(k, OTHER)
            if j == len(segs) - 1:
                bars.append({"d": right_rounded(x, y, w, BAR), "fill": fill})
            else:
                bars.append({"d": f"M{x:.1f},{y:.1f} h{max(w - gap, 1):.1f} v{BAR} h{-max(w - gap, 1):.1f} Z",
                             "fill": fill})
            x += w
        total = sum(v.values())
        parts = ", ".join(f"{lbl} {size(v.get(k, 0))}" for k, lbl, _ in KINDS if v.get(k, 0))
        hits.append({"x": 0, "y": y - 5, "w": W, "h": ROW, "tip": f"{name}: {size(total)}" + (f" ({parts})" if parts else "")})
        bars.append({"label": name, "ly": y + BAR - 3, "value": size(total), "vx": x + 6})
    return {"w": W, "h": 6 + len(ranked) * ROW, "x0": LBL, "bars": bars, "hits": hits, "empty": False}


def monthly_posts_chart(db, months: int = 12) -> dict:
    """Columns: saved posts by the month TikTok says they were uploaded."""
    today = date.today()
    ym = [(today.year, today.month)]
    for _ in range(months - 1):
        y, m = ym[-1]
        ym.append((y - 1, 12) if m == 1 else (y, m - 1))
    ym.reverse()
    first = f"{ym[0][0]}{ym[0][1]:02d}01"
    counts = {r["m"]: r["n"] for r in db.query(
        f"SELECT substr(posted, 1, 6) m, {ITEM} n FROM files WHERE kind = 'posts' AND posted >= ? GROUP BY m",
        (first,))}
    vals = [counts.get(f"{y}{m:02d}", 0) for y, m in ym]
    if not any(vals):
        return {"empty": True}
    top, step = nice_max(max(vals), whole=True)
    H, PT, PB = 170, 16, 22
    ph = H - PT - PB
    slot = (W - PAD_L - PAD_R) / months
    bw = min(24, slot * 0.6)
    cols, hits, xlabels = [], [], []
    peak = vals.index(max(vals))
    for i, ((y, m), n) in enumerate(zip(ym, vals)):
        x = PAD_L + i * slot + (slot - bw) / 2
        h = n / top * ph
        label = datetime(y, m, 1).strftime("%b %Y")
        if n:
            cols.append({"d": top_rounded(x, PT + ph - h, bw, h), "cap": n if i == peak else None,
                         "cx": x + bw / 2, "cy": PT + ph - h - 4})
        hits.append({"x": PAD_L + i * slot, "y": PT, "w": slot, "h": ph, "tip": f"{label}: {_plural(n, 'post')}"})
        xlabels.append({"x": x + bw / 2, "label": datetime(y, m, 1).strftime("%b")})
    grid = [{"y": PT + ph - v / top * ph, "label": compact(v)} for v in ticks(top, step)]
    rows = [{"month": datetime(y, m, 1).strftime("%b %Y"), "n": n} for (y, m), n in reversed(list(zip(ym, vals)))]
    return {"w": W, "h": H, "x0": PAD_L, "x1": W - PAD_R, "base": PT + ph, "cols": cols, "hits": hits,
            "grid": grid, "xlabels": xlabels, "rows": rows, "empty": False, "fill": COLOR["posts"]}


def type_split(db) -> dict:
    """One whole split into parts: space by type."""
    by = {r["kind"]: r["b"] or 0 for r in db.query("SELECT kind, SUM(bytes) b FROM files GROUP BY kind")}
    parts = [(k, lbl, c, by.get(k, 0)) for k, lbl, c in KINDS]
    other = sum(b for k, b in by.items() if k not in COLOR)
    if other:
        parts.append(("other", "Other", OTHER, other))
    total = sum(p[3] for p in parts)
    if not total:
        return {"empty": True}
    segs = [{"label": lbl, "fill": c, "pct": b / total * 100, "size": size(b)} for _, lbl, c, b in parts if b]
    return {"segs": segs, "legend": [{"label": lbl, "fill": c, "size": size(b),
                                      "pct": f"{b / total * 100:.0f}%"} for _, lbl, c, b in parts], "empty": False}


# ---------------------------------------------------------- file formats ----

def _bars(counts: dict[str, list], total: int, top: int = 6, unit: str = "video") -> list[dict]:
    """Ranked bar rows from {label: [count, bytes]}: the biggest `top`, then one 'Other' row."""
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1][0], kv[0]))
    if len(ranked) > top + 1:
        rest = ranked[top:]
        ranked = ranked[:top] + [("Other", [sum(v[0] for _, v in rest), sum(v[1] for _, v in rest)])]
    peak = max((v[0] for _, v in ranked), default=1) or 1
    return [{"label": k, "n": v[0], "pct": f"{v[0] / total * 100:.0f}%" if total else "", "w": v[0] / peak * 100,
             "size": size(v[1]), "tip": f"{k}: {_plural(v[0], unit)} ({v[0] / total * 100:.1f}%) \u00b7 {size(v[1])}"}
            for k, v in ranked]


def formats(db) -> dict:
    """What the saved videos and photos are made of: codecs, resolutions, frame rates, file types."""
    rows = db.query("""SELECT f.path, f.bytes, m.duration, m.width, m.height, m.vcodec, m.fps, m.acodec,
                              m.channels, m.bitrate, m.hdr, m.probed
                       FROM files f LEFT JOIN media m ON m.path = f.path
                       WHERE f.kind IN ('posts', 'stories', 'lives')""")
    types: dict[str, list] = {}
    for r in rows:
        ext = os.path.splitext(r["path"])[1].lower()
        t = types.setdefault(media.TYPE_NAMES.get(ext, (ext[1:] or "?").upper() + " file"), [0, 0])
        t[0] += 1
        t[1] += r["bytes"] or 0
    vids = [r for r in rows if media.is_video(r["path"])]
    known = [r for r in vids if (r["probed"] or 0) >= media.PROBE_V and r["vcodec"]]
    imgs = [r for r in rows if media.is_image(r["path"]) and (r["probed"] or 0) >= media.PROBE_V and r["vcodec"]]
    by = {k: {} for k in ("codec", "res", "fps", "audio", "photo", "photo_res")}

    def add(group, label, r):
        v = by[group].setdefault(label or "?", [0, 0])
        v[0] += 1
        v[1] += r["bytes"] or 0
    codec_tbl: dict[str, dict] = {}
    for r in known:
        c = media.codec_name(r["vcodec"])
        add("codec", c, r)
        add("res", media.res_label(r["width"], r["height"]), r)
        add("fps", media.fps_label(r["fps"]), r)
        add("audio", (media.codec_name(r["acodec"]) + (" " + media.channels_label(r["channels"]) if r["channels"] else ""))
            if r["acodec"] else "No sound", r)
        t = codec_tbl.setdefault(c, {"n": 0, "bytes": 0, "secs": 0.0, "rate": 0, "rated": 0, "hdr": 0})
        t["n"] += 1
        t["bytes"] += r["bytes"] or 0
        t["secs"] += r["duration"] or 0
        if r["bitrate"]:
            t["rate"] += r["bitrate"]
            t["rated"] += 1
        t["hdr"] += r["hdr"] or 0
    for r in imgs:
        add("photo", media.codec_name(r["vcodec"]), r)
        add("photo_res", f"{r['width']}\u00d7{r['height']}" if r["width"] else "?", r)
    table = [{"codec": c, "n": f"{t['n']:,}", "size": size(t["bytes"]), "avg_size": size(t["bytes"] / t["n"]),
              "length": hms_long(t["secs"]), "avg_len": hms_long(t["secs"] / t["n"]),
              "rate": media.kbps(t["rate"] / t["rated"]) if t["rated"] else "-", "hdr": t["hdr"]}
             for c, t in sorted(codec_tbl.items(), key=lambda kv: -kv[1]["n"])]
    nv, ni = len(known), len(imgs)
    return {
        "empty": not rows, "videos": len(vids), "known": nv, "pending": len(vids) - nv,
        "photos": ni,
        "codec": _bars(by["codec"], nv), "res": _bars(by["res"], nv), "fps": _bars(by["fps"], nv),
        "audio": _bars(by["audio"], nv), "photo": _bars(by["photo"], ni, unit="photo"),
        "photo_res": _bars(by["photo_res"], ni, top=4, unit="photo"),
        "types": _bars(types, len(rows), top=8, unit="file"), "files": len(rows),
        "table": table, "any_hdr": any(t["hdr"] for t in table),
    }


def hms_long(secs: float) -> str:
    secs = int(round(secs or 0))
    if secs >= 3600:
        return f"{secs // 3600}h {secs // 60 % 60:02d}m"
    return f"{secs // 60}m {secs % 60:02d}s" if secs >= 60 else f"{secs}s"


# ------------------------------------------------------------ raw tables ----

def account_rows(db) -> list[dict]:
    accts = {a["username"]: a for a in db.accounts()}
    rows = {}
    for r in db.query("""SELECT username,
            COUNT(DISTINCT CASE WHEN kind='posts' THEN COALESCE(item, path) END) posts,
            COUNT(DISTINCT CASE WHEN kind='stories' THEN COALESCE(item, path) END) stories,
            COUNT(DISTINCT CASE WHEN kind='lives' THEN COALESCE(item, path) END) lives,
            COUNT(*) files, SUM(bytes) b,
            SUM(CASE WHEN kind='posts' THEN bytes ELSE 0 END) post_bytes,
            SUM(CASE WHEN kind='lives' THEN bytes ELSE 0 END) live_bytes,
            MAX(mtime) last_dl, MAX(CASE WHEN kind='posts' THEN posted END) newest_post
            FROM files GROUP BY username"""):
        rows[r["username"]] = dict(r)
    out = []
    for name in sorted(set(rows) | set(accts)):
        r = rows.get(name, {})
        a = accts.get(name)
        np = r.get("newest_post")
        out.append({
            "username": name, "watched": a is not None, "enabled": bool(a and a["enabled"]),
            "private": bool(a and a["needs_login"]), "error": bool(a and a["last_error"]),
            "posts": r.get("posts", 0), "stories": r.get("stories", 0), "lives": r.get("lives", 0),
            "files": r.get("files", 0), "bytes": r.get("b") or 0, "size": size(r.get("b")),
            "avg_post": size(r["post_bytes"] / r["posts"]) if r.get("posts") else "-",
            "avg_live": size(r["live_bytes"] / r["lives"]) if r.get("lives") else "-",
            "last_dl": r.get("last_dl"),
            "newest_post": datetime.strptime(np, "%Y%m%d").strftime("%d %b %Y") if np else "-",
            "added": a["added_at"] if a else None,
        })
    out.sort(key=lambda r: -r["bytes"])
    return out


def _file_size(p) -> int:
    try:
        return p.stat().st_size
    except OSError:
        return 0


def system_rows(db, worker) -> list[tuple[str, str]]:
    r = db.query(f"SELECT COUNT(*) n, SUM(bytes) b, {ITEM} items, MIN(mtime) first FROM files")[0]
    try:
        with open(config.ARCHIVE_PATH) as f:
            archived = sum(1 for _ in f)
    except OSError:
        archived = 0
    avatars = list(config.AVATAR_DIR.glob("*.img")) if config.AVATAR_DIR.exists() else []
    db_bytes = sum(_file_size(config.DB_PATH.with_name(config.DB_PATH.name + s)) for s in ("", "-wal", "-shm"))
    logs = sum(_file_size(p) for p in (config.CONFIG_DIR / "logs").glob("*")) if (config.CONFIG_DIR / "logs").exists() else 0
    try:
        st = os.statvfs(config.DOWNLOAD_DIR)
        free, disk = st.f_bavail * st.f_frsize, st.f_blocks * st.f_frsize
    except OSError:
        free = disk = 0
    accts = db.accounts()
    counted = worker.counted_at
    return [
        ("Files on disk", f"{r['n']:,} ({r['items']:,} items)"),
        ("Space used", size(r["b"])),
        ("Free on downloads disk", f"{size(free)} of {size(disk)}" if disk else "?"),
        ("First download", datetime.fromtimestamp(r["first"]).strftime("%d %b %Y %H:%M") if r["first"] else "-"),
        ("Accounts", f"{len(accts)} ({sum(1 for a in accts if a['enabled'])} active, "
                     f"{sum(1 for a in accts if a['needs_login'])} private, "
                     f"{sum(1 for a in accts if a['last_error'])} with errors)"),
        ("Download history (archive.txt)", f"{archived:,} posts"),
        ("Database", size(db_bytes)),
        ("Profile pictures", f"{len(avatars)} ({size(sum(_file_size(p) for p in avatars))})"),
        ("Logs", size(logs)),
        ("yt-dlp", worker.ytdlp_version),
        ("Files last counted", datetime.fromtimestamp(counted).strftime("%d %b %H:%M") if counted else "counting..."),
    ]


def build(db, worker) -> dict:
    tiles_q = db.query("""SELECT
        COUNT(DISTINCT CASE WHEN kind='posts' THEN username || '/' || COALESCE(item, path) END) posts,
        COUNT(DISTINCT CASE WHEN kind='stories' THEN username || '/' || COALESCE(item, path) END) stories,
        COUNT(DISTINCT CASE WHEN kind='lives' THEN username || '/' || COALESCE(item, path) END) lives,
        COUNT(*) files, SUM(bytes) b,
        SUM(CASE WHEN mtime >= ? THEN bytes ELSE 0 END) week_b,
        COUNT(DISTINCT CASE WHEN mtime >= ? THEN username || '/' || COALESCE(item, path) END) week_n
        FROM files""", (time.time() - 7 * 86400,) * 2)[0]
    tiles = [
        ("Space used", size(tiles_q["b"])),
        ("Posts", f"{tiles_q['posts']:,}"),
        ("Stories", f"{tiles_q['stories']:,}"),
        ("Lives", f"{tiles_q['lives']:,}"),
        ("Files", f"{tiles_q['files']:,}"),
        ("Last 7 days", f"{_plural(tiles_q['week_n'], 'item')} · {size(tiles_q['week_b'])}"),
    ]
    return {
        "counting": worker.counted_at is None,
        "tiles": tiles,
        "kinds": KINDS,
        "daily": daily_chart(db),
        "growth": growth_chart(db),
        "accounts_chart": account_chart(db),
        "monthly": monthly_posts_chart(db),
        "split": type_split(db),
        "formats": formats(db),
        "account_rows": account_rows(db),
        "system": system_rows(db, worker),
    }

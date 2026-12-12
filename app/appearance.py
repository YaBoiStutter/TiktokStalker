"""Settings > Appearance: background picture, accent colour, page width and the like.

Every value is checked against a fixed list or a strict pattern before it goes anywhere near the page,
so what ends up in the <style> tag is always safe. The uploaded background lives in /config/appearance.
"""
from __future__ import annotations

import os
import re
import time

from . import config

DEFAULTS = {
    "ap_bg": "default",        # default | color | image
    "ap_bg_color": "#78778f",
    "ap_bg_mode": "tile",      # tile | fill | centre
    "ap_accent": "#2c2c5a",
    "ap_width": "normal",      # normal | wide | full
    "ap_cards": "medium",      # small | medium | large
    "ap_rainbow": "1",
}
KEYS = (*DEFAULTS, "ap_bg_type", "ap_bg_v")

ACCENTS = [("Navy", "#2c2c5a"), ("Ocean", "#1d4f91"), ("Teal", "#1f5f66"), ("Forest", "#2d5a2d"),
           ("Burgundy", "#6b1f2e"), ("Plum", "#5a2c5a"), ("Rust", "#8a3a12"), ("Graphite", "#3a3a3a")]
BG_MODES = [("tile", "Tile (repeat it)"), ("fill", "Fill the screen"), ("centre", "Centre it once")]
WIDTHS = [("normal", "Normal (820px)"), ("wide", "Wide (1100px)"), ("full", "Full width")]
CARDS = [("small", "Small"), ("medium", "Medium"), ("large", "Large")]
CARD_PX = {"small": "110px", "medium": "140px", "large": "200px"}

BG_DIR = config.CONFIG_DIR / "appearance"
BG_PATH = BG_DIR / "background"
MAX_BYTES = 5 * 1024 * 1024
_HEX = re.compile(r"^#[0-9a-fA-F]{6}$")
# Only plain raster pictures (never SVG, which can carry scripts).
_MAGIC = [(b"\xff\xd8\xff", "image/jpeg"), (b"\x89PNG\r\n\x1a\n", "image/png"), (b"GIF87a", "image/gif"),
          (b"GIF89a", "image/gif")]


def _pick(v: str | None, options, default: str) -> str:
    return v if v in {o[0] for o in options} else default


def values(s: dict) -> dict:
    """The current choices, each one checked (anything odd falls back to the default)."""
    v = {
        "ap_bg": s.get("ap_bg") if s.get("ap_bg") in ("default", "color", "image") else "default",
        "ap_bg_color": s.get("ap_bg_color") if _HEX.match(s.get("ap_bg_color") or "") else DEFAULTS["ap_bg_color"],
        "ap_bg_mode": _pick(s.get("ap_bg_mode"), BG_MODES, "tile"),
        "ap_accent": s.get("ap_accent") if _HEX.match(s.get("ap_accent") or "") else DEFAULTS["ap_accent"],
        "ap_width": _pick(s.get("ap_width"), WIDTHS, "normal"),
        "ap_cards": _pick(s.get("ap_cards"), CARDS, "medium"),
        "ap_rainbow": "0" if s.get("ap_rainbow") == "0" else "1",
        "ap_bg_v": re.sub(r"[^0-9]", "", s.get("ap_bg_v") or "")[:20],
    }
    v["has_image"] = BG_PATH.exists() and bool(s.get("ap_bg_type"))
    if v["ap_bg"] == "image" and not v["has_image"]:
        v["ap_bg"] = "default"
    v["is_default"] = all(v[k] == DEFAULTS[k] for k in DEFAULTS) and not v["has_image"]
    return v


def css(s: dict) -> str:
    """:root overrides for anything that isn't the default (empty string if nothing is)."""
    v = values(s)
    out = []
    a = v["ap_accent"].lower()
    if a != DEFAULTS["ap_accent"]:
        out += [f"--accent:{a}", f"--accent-mid:color-mix(in srgb,{a} 76%,#fff)",
                f"--accent-hi:color-mix(in srgb,{a} 48%,#fff)", f"--accent-pale:color-mix(in srgb,{a} 26%,#fff)"]
    if v["ap_bg"] == "color":
        out += ["--bg-image:none", f"--bg-color:{v['ap_bg_color']}"]
    elif v["ap_bg"] == "image":
        out += [f"--bg-image:url(/appearance/background?v={v['ap_bg_v']})", f"--bg-color:{v['ap_bg_color']}"]
        if v["ap_bg_mode"] == "fill":
            out += ["--bg-repeat:no-repeat", "--bg-size:cover", "--bg-pos:center", "--bg-attach:fixed"]
        elif v["ap_bg_mode"] == "centre":
            out += ["--bg-repeat:no-repeat", "--bg-pos:center", "--bg-attach:fixed"]
    if v["ap_cards"] != "medium":
        out.append(f"--card-min:{CARD_PX[v['ap_cards']]}")
    return ":root{" + ";".join(out) + "}" if out else ""


def body_classes(s: dict) -> str:
    v = values(s)
    cls = []
    if v["ap_width"] != "normal":
        cls.append("w-" + v["ap_width"])
    if v["ap_rainbow"] == "0":
        cls.append("no-rainbow")
    return " ".join(cls)


def image_type(data: bytes) -> str | None:
    for magic, mime in _MAGIC:
        if data.startswith(magic):
            return mime
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def save_image(db, data: bytes) -> str | None:
    """Store an uploaded background. Returns an error message, or None if it worked."""
    if not data:
        return "That file was empty."
    if len(data) > MAX_BYTES:
        return "That picture is over 5 MB. Try a smaller one (tiling pictures are usually tiny)."
    mime = image_type(data)
    if not mime:
        return "That isn't a picture I can use. JPEG, PNG, GIF or WebP please."
    BG_DIR.mkdir(parents=True, exist_ok=True)
    tmp = BG_PATH.with_name("background.part")
    tmp.write_bytes(data)
    os.replace(tmp, BG_PATH)
    db.set_setting("ap_bg_type", mime)
    db.set_setting("ap_bg_v", str(int(time.time())))
    return None


def reset(db) -> None:
    db.conn.execute(f"DELETE FROM settings WHERE key IN ({','.join('?' * len(KEYS))})", KEYS)
    BG_PATH.unlink(missing_ok=True)

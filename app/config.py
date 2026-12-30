from __future__ import annotations

import os
import secrets
from pathlib import Path

CONFIG_DIR = Path(os.environ.get("CONFIG_DIR", "/config"))
DOWNLOAD_DIR = Path(os.environ.get("DOWNLOAD_DIR", "/downloads"))
PORT = int(os.environ.get("PORT", "8080"))
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
YTDLP_AUTO_UPDATE = os.environ.get("YTDLP_AUTO_UPDATE", "true").lower() not in ("0", "false", "no")

# This build's version (v1.2.x), compared against GitHub's to offer updates.
APP_VERSION = (Path(__file__).parent / "VERSION").read_text().strip()

DB_PATH = CONFIG_DIR / "tiktokstalker.db"
ARCHIVE_PATH = CONFIG_DIR / "archive.txt"
COOKIES_PATH = CONFIG_DIR / "cookies.txt"
YTDLP_DIR = CONFIG_DIR / ".ytdlp"  # self-updated copy of yt-dlp lives here
AVATAR_DIR = CONFIG_DIR / "avatars"  # cached profile pictures, <username>.img

# Defaults for settings editable in the web UI (stored in SQLite).
DEFAULT_SETTINGS: dict[str, str] = {
    "posts_interval": "30",     # minutes between checks for new posts
    "stories_interval": "60",   # minutes between story checks
    "live_interval": "2",       # minutes between "is live?" checks
    "initial_posts": "100",     # posts to grab when a user is first added (0 = entire history)
    "recent_window": "30",      # newest N posts scanned on each later check
    "max_parallel": "2",        # simultaneous post/story download jobs (lives don't count)
    "remux_lives": "1",         # convert finished .ts recordings to .mp4
    "per_page": "25",           # accounts per page in the web UI
    "missed_hours": "12",       # "missed a live" notices go this long after they're first seen (0 = stay)
    "holidays": "1",            # holiday banners and colours (St George's Day, Christmas...)
    "update_check": "1",        # look on GitHub twice a day for a newer version
    "acct_sort": "latest",      # how the account list is ordered (see SORTS in main.py)
    "acct_sort_rev": "0",
    "item_sort": "ts",          # how a user's saved posts, stories and lives are ordered (see ITEM_SORTS)
    "item_sort_rev": "0",
    "live_quality": "source",   # highest quality lives are recorded at: source, 1080, 720, 480 or 360
    "min_free_gb": "5",         # pause downloads/recordings below this much free space (0 = off)
    "proxy": "",                # optional http/socks proxy for everything
}


def ensure_dirs() -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)


def secret_key() -> str:
    """Stable session-signing key, generated on first run."""
    p = CONFIG_DIR / ".secret_key"
    if p.exists():
        return p.read_text().strip()
    key = secrets.token_urlsafe(48)
    p.write_text(key)
    try:
        p.chmod(0o600)
    except OSError:
        pass
    return key

"""Checks GitHub for a newer version of TikTok Stalker, so the web page can offer it.

Twice a day it reads two small files from the repo's main branch: app/VERSION and CHANGELOG.md.
That's one anonymous request each; nothing about this install is sent. Turn it off in Settings.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time

from curl_cffi.requests import AsyncSession

from . import config

log = logging.getLogger("updates")

REPO = os.environ.get("UPDATE_REPO", "YaBoiStutter/TiktokStalker")
# Where VERSION and CHANGELOG.md are read from (overridable for forks and testing).
SOURCE = os.environ.get("UPDATE_SOURCE", f"https://raw.githubusercontent.com/{REPO}/main").rstrip("/")
EVERY = 12 * 3600
_HEADING = re.compile(r"^##\s+v?(\d+(?:\.\d+)*)")


def parse(v: str) -> tuple[int, ...]:
    """'1.2.10' -> (1, 2, 10); anything odd -> ()."""
    m = re.match(r"\s*v?(\d+(?:\.\d+)*)", v or "")
    if not m:
        return ()
    parts = [int(x) for x in m.group(1).split(".")]
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def changes_since(changelog: str, current: str, limit: int = 12) -> list[dict]:
    """Versions newer than `current` from CHANGELOG.md, newest first: [{"version", "items"}]."""
    have = parse(current)
    out: list[dict] = []
    block = None
    for line in changelog.splitlines():
        m = _HEADING.match(line)
        if m:
            block = {"version": m.group(1), "items": []} if parse(m.group(1)) > have else None
            if block:
                out.append(block)
            continue
        if block is not None and line.startswith("- "):
            block["items"].append(line[2:].strip())
    total = 0
    for b in out:  # keep the box short: at most `limit` lines in all
        b["items"] = b["items"][:max(0, limit - total)]
        total += len(b["items"])
    return [b for b in out if b["items"]] or out[:1]


class Checker:
    def __init__(self, db):
        self.db = db

    def state(self) -> dict | None:
        """What the page shows: None when up to date (or the check is off)."""
        s = self.db.settings()
        if s.get("update_check", "1") != "1":
            return None
        latest = s.get("update_latest", "")
        if not latest or parse(latest) <= parse(config.APP_VERSION):
            return None
        try:
            notes = json.loads(s.get("update_notes") or "[]")
        except ValueError:
            notes = []
        return {"latest": latest, "current": config.APP_VERSION, "notes": notes,
                "skipped": s.get("update_skipped") == latest,
                "url": f"https://github.com/{REPO}", "commits": f"https://github.com/{REPO}/commits/main"}

    def last_checked(self) -> float:
        try:
            return float(self.db.settings().get("update_checked") or 0)
        except ValueError:
            return 0.0

    async def check(self) -> str | None:
        """Look now. Returns the newest version found, or None if it couldn't tell."""
        s = self.db.settings()
        try:
            proxy = s.get("proxy", "")
            async with AsyncSession(timeout=20, proxies={"http": proxy, "https": proxy} if proxy else None) as sess:
                r = await sess.get(f"{SOURCE}/app/VERSION", timeout=20)
                if r.status_code != 200:
                    raise RuntimeError(f"HTTP {r.status_code}")
                latest = r.text.strip()
                if not parse(latest):
                    raise RuntimeError(f"odd version {latest[:20]!r}")
                notes: list[dict] = []
                if parse(latest) > parse(config.APP_VERSION):
                    c = await sess.get(f"{SOURCE}/CHANGELOG.md", timeout=20)
                    if c.status_code == 200:
                        notes = changes_since(c.text, config.APP_VERSION)
        except Exception as e:
            log.info("couldn't check for updates: %s", e)
            return None
        newer = parse(latest) > parse(config.APP_VERSION)
        if newer and latest != s.get("update_latest"):
            log.info("update available: v%s (this is v%s)", latest, config.APP_VERSION)
        self.db.set_setting("update_latest", latest)
        self.db.set_setting("update_notes", json.dumps(notes))
        self.db.set_setting("update_checked", str(time.time()))
        return latest

    def skip(self, version: str) -> None:
        self.db.set_setting("update_skipped", version)

    async def loop(self) -> None:
        await asyncio.sleep(90)  # let startup settle first
        while True:
            if self.db.settings().get("update_check", "1") == "1" \
                    and time.time() - self.last_checked() > EVERY - 60:
                await self.check()
            await asyncio.sleep(3600)

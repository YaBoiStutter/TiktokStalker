"""Logging: the Logs tab (last lines, in memory) and a file per day under /config/logs, kept for a week."""
from __future__ import annotations

import logging
import time
from collections import deque
from datetime import datetime
from pathlib import Path

from . import config

LOG_LINES: deque = deque(maxlen=1000)
LOG_DIR = config.CONFIG_DIR / "logs"
PREFIX = "tiktokstalker"
KEEP_DAYS = 7
MAX_BYTES = 5_000_000  # per file; a very noisy day keeps its newest 5-10 MB
DATEFMT = "%Y-%m-%d %H:%M:%S"


class BufferHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        try:
            LOG_LINES.append((record.created, record.levelname, record.getMessage()))
        except Exception:
            pass


def _files() -> list[Path]:
    """Every log file, oldest first (including the single file versions before 1.2.20 wrote)."""
    found = []
    for p in LOG_DIR.glob(PREFIX + "*.log*"):
        try:
            found.append((p.stat().st_mtime, p.name, p))
        except OSError:
            pass
    return [p for *_, p in sorted(found)]


class DailyFileHandler(logging.Handler):
    """Writes tiktokstalker-YYYYMMDD.log, and deletes files nothing was written to for KEEP_DAYS days."""

    def __init__(self) -> None:
        super().__init__()
        self.day = ""
        self.stream = None
        self._open(time.strftime("%Y%m%d"))  # so an unwritable folder is noticed at startup

    def _open(self, day: str) -> None:
        if self.stream:
            self.stream.close()
        self.day = day
        self.path = LOG_DIR / f"{PREFIX}-{day}.log"
        self.stream = open(self.path, "a", encoding="utf-8")
        for p in _files():
            try:
                if p != self.path and time.time() - p.stat().st_mtime > KEEP_DAYS * 86400:
                    p.unlink()
            except OSError:
                pass

    def emit(self, record: logging.LogRecord) -> None:
        try:
            day = time.strftime("%Y%m%d", time.localtime(record.created))
            if day != self.day:
                self._open(day)
            elif self.stream.tell() > MAX_BYTES:
                self.stream.close()
                self.path.replace(self.path.with_suffix(".log.1"))
                self._open(day)
            self.stream.write(self.format(record) + "\n")
            self.stream.flush()
        except Exception:  # disk full or similar: never take the app down over a log line
            pass

    def clear(self) -> None:
        self.acquire()
        try:
            for p in _files():
                if p != self.path:
                    p.unlink(missing_ok=True)
            self.stream.truncate(0)
        finally:
            self.release()


def _when(line: str) -> float | None:
    try:
        return datetime.strptime(line[:19], DATEFMT).timestamp()
    except ValueError:
        return None  # a traceback's extra lines


def _preload() -> None:
    """Fill the Logs tab with the end of the previous run's log, so a restart doesn't wipe history."""
    lines: list[str] = []
    for p in reversed(_files()):
        try:
            with open(p, "rb") as f:
                f.seek(max(0, p.stat().st_size - 400_000))
                lines = f.read().decode(errors="replace").splitlines() + lines
        except OSError:
            continue
        if len(lines) >= LOG_LINES.maxlen:
            break
    for line in lines[-LOG_LINES.maxlen:]:
        ts = _when(line)
        try:
            level, msg = line[20:].split(None, 1)
        except ValueError:
            continue
        if ts is not None:
            LOG_LINES.append((ts, level, msg))


def since(start: float) -> list[str]:
    """Every logged line from `start` on, oldest first."""
    out: list[str] = []
    for p in _files():
        try:
            if p.stat().st_mtime < start:
                continue
            with open(p, encoding="utf-8", errors="replace") as f:
                keep = False
                for line in f:
                    ts = _when(line)
                    if ts is not None:
                        keep = ts >= start
                    if keep:
                        out.append(line.rstrip("\n"))
        except OSError:
            continue
    return out


def setup_logging() -> None:
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", DATEFMT)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    root.addHandler(sh)
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        _preload()
        fh = DailyFileHandler()
        fh.setFormatter(fmt)
        root.addHandler(fh)
    except OSError as e:
        root.warning("file logging disabled: %s", e)
    root.addHandler(BufferHandler())
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)


def recent(n: int = 500) -> list[tuple[str, str, str]]:
    out = []
    for ts, lvl, msg in list(LOG_LINES)[-n:]:
        out.append((time.strftime("%m-%d %H:%M:%S", time.localtime(ts)), lvl, msg))
    return list(reversed(out))


def clear() -> None:
    """Empty the Logs tab and delete the log files."""
    LOG_LINES.clear()
    for h in logging.getLogger().handlers:
        if isinstance(h, DailyFileHandler):
            h.clear()

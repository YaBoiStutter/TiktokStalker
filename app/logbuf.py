from __future__ import annotations

import logging
import time
from collections import deque
from datetime import datetime
from logging.handlers import RotatingFileHandler

from . import config

LOG_LINES: deque = deque(maxlen=1000)
LOG_FILE = config.CONFIG_DIR / "logs" / "tiktokstalker.log"
DATEFMT = "%Y-%m-%d %H:%M:%S"


class BufferHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        try:
            LOG_LINES.append((record.created, record.levelname, record.getMessage()))
        except Exception:
            pass


def _preload() -> None:
    """Fill the Logs tab with the end of the previous run's log, so a restart doesn't wipe history."""
    try:
        lines = LOG_FILE.read_text(errors="replace").splitlines()[-LOG_LINES.maxlen:]
    except OSError:
        return
    for line in lines:
        try:
            ts = datetime.strptime(line[:19], DATEFMT).timestamp()
            level, msg = line[20:].split(None, 1)
        except ValueError:
            continue
        LOG_LINES.append((ts, level, msg))


def setup_logging() -> None:
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", DATEFMT)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    root.addHandler(sh)
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        _preload()
        fh = RotatingFileHandler(LOG_FILE, maxBytes=1_000_000, backupCount=1, encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)
    except OSError as e:
        root.warning("file logging disabled: %s", e)
    root.addHandler(BufferHandler())
    for noisy in ("uvicorn.access", "httpx"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def recent(n: int = 500) -> list[tuple[str, str, str]]:
    out = []
    for ts, lvl, msg in list(LOG_LINES)[-n:]:
        out.append((time.strftime("%m-%d %H:%M:%S", time.localtime(ts)), lvl, msg))
    return list(reversed(out))


def clear() -> None:
    """Empty the Logs tab and delete the log files (the current one is truncated in place)."""
    LOG_LINES.clear()
    for h in logging.getLogger().handlers:
        if isinstance(h, RotatingFileHandler):
            h.acquire()
            try:
                if h.stream:
                    h.stream.seek(0)
                    h.stream.truncate()
            finally:
                h.release()
    for old in LOG_FILE.parent.glob(LOG_FILE.name + ".*"):
        old.unlink(missing_ok=True)

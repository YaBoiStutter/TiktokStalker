from __future__ import annotations

import logging
import time
from collections import deque

LOG_LINES: deque = deque(maxlen=1500)


class BufferHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        try:
            LOG_LINES.append((record.created, record.levelname, record.getMessage()))
        except Exception:
            pass


def setup_logging() -> None:
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    root.addHandler(sh)
    root.addHandler(BufferHandler())
    for noisy in ("uvicorn.access", "httpx"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def recent(n: int = 500) -> list[tuple[str, str, str]]:
    out = []
    for ts, lvl, msg in list(LOG_LINES)[-n:]:
        out.append((time.strftime("%m-%d %H:%M:%S", time.localtime(ts)), lvl, msg))
    return list(reversed(out))

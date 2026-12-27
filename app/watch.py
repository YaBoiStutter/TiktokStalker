"""Watching a live while it records.

The recorder writes MPEG-TS, which can be joined at any point. So a viewer gets the last few seconds of
that file and then whatever is added to it, repackaged by ffmpeg (nothing is re-encoded) as fragmented MP4,
which browsers can play as it arrives. TikTok isn't contacted again and the recording isn't touched."""
import asyncio
import logging
import shutil
import time

from starlette.responses import StreamingResponse

from .worker import Recording

log = logging.getLogger("watch")

MAX_VIEWERS = 4      # each one is a small ffmpeg process (~30 MB)
HEAD_START = 9       # seconds of the recording to begin with, so it can start at once and ride out hiccups
PACKET = 188
CHUNK = PACKET * 1024
viewers = 0


class Unwatchable(Exception):
    pass


def _file(rec: Recording):
    """The file being recorded (the biggest one, if a failed first try left another)."""
    found = []
    for p in rec.stem.parent.glob(rec.stem.name + ".*"):
        try:
            found.append((p.stat().st_size, p))
        except OSError:
            pass
    return max(found, default=(0, None))


def _is_hevc(data: bytes) -> bool:
    """Look for the stream's table of contents (PMT), which names the video codec."""
    for i in range(0, len(data) - PACKET + 1, PACKET):
        pk = data[i:i + PACKET]
        if pk[0] != 0x47 or not pk[1] & 0x40 or not pk[3] & 0x10:
            continue
        at = 4 + (1 + pk[4] if pk[3] & 0x20 else 0)
        if at >= PACKET:
            continue
        t = pk[at + 1 + pk[at]:]
        if len(t) < 12 or t[0] != 0x02 or pk[at]:
            continue
        end = 3 + ((t[1] & 0x0F) << 8 | t[2]) - 4
        j = 12 + ((t[10] & 0x0F) << 8 | t[11])
        while j + 5 <= min(end, len(t)):
            if t[j] == 0x24:
                return True
            j += 5 + ((t[j + 3] & 0x0F) << 8 | t[j + 4])
        return False
    return False


class Feed:
    """One viewer's stream."""

    def __init__(self, rec: Recording, recording):
        self.rec, self.recording = rec, recording  # recording(): is it still being written?
        self.src = self.proc = self.pump = None

    async def open(self) -> None:
        deadline = time.time() + 8
        while True:
            size, path = _file(self.rec)
            if size >= 100_000:
                break
            if time.time() > deadline or not self.recording():
                raise Unwatchable("Waiting for their video to start...")
            await asyncio.sleep(0.4)
        try:
            self.src = await asyncio.to_thread(open, path, "rb")
        except OSError:  # finished and converted just now
            raise Unwatchable("The recording has just finished.")
        head = await asyncio.to_thread(self.src.read, PACKET + 1)
        if len(head) <= PACKET or head[0] != 0x47 or head[PACKET] != 0x47:
            self.src.close()
            raise LookupError("This one is being recorded in a format that can't be watched until it's finished.")
        back = int(size / max(time.time() - self.rec.started, 1) * HEAD_START)
        start = max(0, size - max(back, 400_000))
        self.src.seek(start - start % PACKET)
        first = await asyncio.to_thread(self.src.read, CHUNK * 2)
        first = first[:len(first) - len(first) % PACKET]
        self.src.seek(start - start % PACKET + len(first))
        self.proc = await asyncio.create_subprocess_exec(
            shutil.which("ffmpeg") or "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-probesize", "2000000", "-analyzeduration", "3000000", "-f", "mpegts", "-i", "pipe:0",
            "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", "-bsf:a", "aac_adtstoasc",
            *(["-tag:v", "hvc1"] if _is_hevc(first) else []),
            "-f", "mp4", "-movflags", "+delay_moov+default_base_moof", "-frag_duration", "500000",
            "-flush_packets", "1", "pipe:1",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True)
        self.pump = asyncio.create_task(self._fill(first))

    async def _fill(self, data: bytes) -> None:
        """Pass the recording to ffmpeg as it grows, until it's finished."""
        w = self.proc.stdin
        try:
            while True:
                if data:
                    w.write(data)
                    await w.drain()
                else:
                    if not self.recording():
                        break
                    await asyncio.sleep(0.25)
                data = await asyncio.to_thread(self.src.read, CHUNK)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            w.close()

    async def chunks(self):
        while data := await self.proc.stdout.read(65536):
            yield data

    async def close(self) -> None:
        if self.pump:
            self.pump.cancel()
            await asyncio.gather(self.pump, return_exceptions=True)
        if self.proc and self.proc.returncode is None:
            try:
                self.proc.kill()
            except ProcessLookupError:
                pass
            await self.proc.wait()
        if self.src:
            self.src.close()


class WatchResponse(StreamingResponse):
    """Streams a feed, and always tidies up after it however the viewer leaves."""

    def __init__(self, feed: Feed):
        super().__init__(feed.chunks(), media_type="video/mp4",
                         headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
        self.feed = feed

    async def __call__(self, scope, receive, send):
        global viewers
        viewers += 1
        try:
            await super().__call__(scope, receive, send)
        except asyncio.CancelledError:  # the app is shutting down: end the video properly
            await send({"type": "http.response.body", "body": b"", "more_body": False})
        finally:
            viewers -= 1
            await asyncio.shield(self.feed.close())

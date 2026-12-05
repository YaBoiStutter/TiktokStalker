# Static ffmpeg build (multi-arch: amd64 for Unraid, arm64 for Apple Silicon) - much smaller than apt's.
FROM mwader/static-ffmpeg:7.1 AS ffmpeg

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MALLOC_ARENA_MAX=2 \
    PIP_NO_CACHE_DIR=1 \
    CONFIG_DIR=/config \
    DOWNLOAD_DIR=/downloads \
    XDG_CACHE_HOME=/config/.cache \
    HOME=/config \
    PORT=8080 \
    PUID=99 \
    PGID=100 \
    TZ=Etc/UTC

COPY --from=ffmpeg /ffmpeg /ffprobe /usr/local/bin/

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY app ./app
COPY entrypoint.sh /entrypoint.sh
RUN chmod 755 /entrypoint.sh && mkdir -p /config /downloads

EXPOSE 8080
VOLUME ["/config", "/downloads"]

HEALTHCHECK --interval=60s --timeout=5s --start-period=20s \
  CMD python -c "import urllib.request,os;urllib.request.urlopen(f'http://127.0.0.1:{os.environ[\"PORT\"]}/healthz',timeout=4)"

# The entrypoint execs python, so it ends up as PID 1: uvicorn handles SIGTERM and recordings stop cleanly.
STOPSIGNAL SIGTERM
ENTRYPOINT ["/entrypoint.sh"]

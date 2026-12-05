# Static ffmpeg build (multi-arch: amd64 for Unraid, arm64 for Apple Silicon) - much smaller than apt's.
FROM mwader/static-ffmpeg:7.1 AS ffmpeg

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    CONFIG_DIR=/config \
    DOWNLOAD_DIR=/downloads \
    XDG_CACHE_HOME=/config/.cache \
    HOME=/config \
    PORT=8080 \
    TZ=Etc/UTC

COPY --from=ffmpeg /ffmpeg /ffprobe /usr/local/bin/

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY app ./app
# World-writable so the container also works when run as Unraid's nobody:users (99:100).
RUN mkdir -p /config /downloads && chmod 777 /config /downloads

EXPOSE 8080
VOLUME ["/config", "/downloads"]

HEALTHCHECK --interval=60s --timeout=5s --start-period=20s \
  CMD python -c "import urllib.request,os;urllib.request.urlopen(f'http://127.0.0.1:{os.environ[\"PORT\"]}/healthz',timeout=4)"

# exec form + python as PID 1 is fine: uvicorn handles SIGTERM and we stop recordings cleanly.
STOPSIGNAL SIGTERM
CMD ["python", "-m", "app"]

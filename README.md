# TikTok Stalker

A self-hosted Docker container that watches a list of TikTok accounts and automatically:

- **downloads new posts**: videos via yt-dlp, and photo slideshows as images plus audio
- **downloads stories**: image and video stories, before they expire after 24h
- **records lives**: starts recording when the account goes live and stops when the stream ends

You manage it from a password-protected web UI styled like an old router admin page. From there you can add or remove accounts, choose posts, stories or lives for each account, pause, check now, stop a recording, change polling intervals, set a proxy, paste cookies, and view the logs.

## How it stays light

- One Python process. Idle memory use is about 60 MB.
- The live check is one small JSON request per account. That same request also returns the user and secUid IDs, which are cached.
- yt-dlp's `--download-archive` tracks posts that are already downloaded, so each check only scans the newest *N* posts.
- Check times vary by ±10% so requests don't hit in an obvious bot pattern. A shared limit caps how many download jobs run at once.
- yt-dlp updates itself into `/config/.ytdlp` once a day, so you don't need to rebuild the image when TikTok breaks yt-dlp. Set `YTDLP_AUTO_UPDATE=false` to turn this off.
- Lives are recorded as MPEG-TS while the stream runs, so a crash or power cut still leaves a playable file. The recording is converted to `.mp4` when it ends.

## Files

```
downloads/<username>/posts/    20261205_<id>.mp4   (slideshows: _01.jpg, _02.jpg, optional _audio.mp3)
downloads/<username>/stories/  20261205_<id>.mp4 / _01.jpg
downloads/<username>/lives/    <username>_20261205_194236.mp4
config/                        sqlite db, archive.txt, cookies.txt, self-updated yt-dlp
```

## Run it on a Mac (testing)

You need a Docker runtime: [OrbStack](https://orbstack.dev) (lightweight, recommended) or Docker Desktop.

```bash
cp .env.example .env        # set ADMIN_PASSWORD; set PUID=501 PGID=20 on a Mac
docker compose up -d --build
open http://localhost:8080
```

The image is multi-arch. The base image and static ffmpeg build both ship arm64 and amd64, so it builds natively on Apple Silicon and on Unraid.

### Without Docker

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
CONFIG_DIR=./data/config DOWNLOAD_DIR=$PWD/data/downloads ADMIN_PASSWORD=pass PORT=8080 .venv/bin/python -m app
```

This needs `ffmpeg`/`ffprobe` on your PATH (`brew install ffmpeg`).

## Deploy on Unraid

1. Install the **Docker Compose Manager** plugin (Apps tab).
2. Copy this folder to the server, e.g. `/mnt/user/appdata/tiktokstalker-src`.
3. Create `.env`:
   ```
   ADMIN_PASSWORD=something-long
   PUID=99
   PGID=100
   CONFIG_PATH=/mnt/user/appdata/tiktokstalker
   DOWNLOADS_PATH=/mnt/user/media/tiktok
   TZ=Europe/London
   ```
4. In Docker Compose Manager, add a stack that points to that folder, then select **Compose Up**. Or from a terminal: `docker compose up -d --build`.

The container runs as `99:100` (nobody:users), so files on the array get normal share permissions.

## Settings (web UI)

| Setting | Default | Notes |
|---|---|---|
| posts every | 30 min | |
| stories every | 60 min | Stories last 24h. |
| live check every | 2 min | One small request per account. |
| on new target grab | 10 | Latest posts to download when you add an account. 0 = whole history. Older posts inside the scan window are marked as seen, so they aren't backfilled later. |
| then scan newest | 30 | How many of the newest posts each check looks at. |
| parallel jobs | 2 | Post and story jobs. Live recordings don't count toward this. |
| save audio files | off | Saves the soundtrack of photo slideshows and image stories as a separate `_audio.mp3`. Videos keep their sound either way. |
| remux lives | on | Converts recordings to `.mp4` when they finish. |
| proxy | – | `http://` or `socks5://`. Useful if TikTok blocks your region or IP. |
| cookies.txt | – | Only needed for private or followers-only accounts, or if anonymous requests start getting blocked. |

When you press **STOP** on a live, that broadcast is skipped. The next broadcast from the same account is recorded as normal.

## Caveats

- This relies on TikTok's undocumented web endpoints and on yt-dlp, and TikTok changes things often. Breakages usually come from yt-dlp, which self-updates daily. Check the LOGS page first.
- Private accounts need cookies from a logged-in browser session that follows the account.
- Only download content you have the right to keep. Respect creators' privacy and TikTok's terms.

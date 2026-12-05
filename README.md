# TikTok Stalker

A self-hosted Docker container that watches a list of TikTok accounts and automatically:

- **downloads new posts**: videos via yt-dlp, and photo slideshows as images (soundtrack optional)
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

## Install on Unraid

You need a compose plugin from the Apps tab: **Compose Manager Plus** or the original **Docker Compose Manager**.

### Option A: paste a compose (simplest)

1. Go to **Docker → Compose → Add New Stack** and name it `tiktokstalker`.
2. Paste in [`unraid/docker-compose.yml`](unraid/docker-compose.yml) and edit the marked lines: password, port, timezone and downloads path.
3. Select **Compose Up**. The first build takes a few minutes.
4. Open `http://<your-server>:8080`, or whichever port you chose.

Docker builds the image straight from this GitHub repo, so you don't need to copy anything to the server.

To update the app, run **Compose Down**, then **Compose Up** with a rebuild. You rarely need to, because yt-dlp updates itself daily inside the container.

### Option B: add the repo with a Git option

If your compose plugin can create a stack from a Git repo, point it at `https://github.com/YaBoiStutter/TiktokStalker` on the `main` branch. It uses the root `docker-compose.yml`. Set these in the stack's environment or env settings:

```
ADMIN_PASSWORD=something-long
CONFIG_PATH=/mnt/user/appdata/tiktokstalker
DOWNLOADS_PATH=/mnt/user/media/tiktok
WEB_PORT=8080
TZ=Europe/London
```

`CONFIG_PATH` and `DOWNLOADS_PATH` are required on purpose, so data never ends up inside the plugin's checkout folder (which may be on the flash drive).

### Permissions

The container starts as root only long enough to take ownership of `/config` and the top level of `/downloads`. It then drops to `PUID:PGID`, which defaults to `99:100` (nobody:users). You don't need to create or `chown` any folders first, and files on the array get normal share permissions.

## Run it locally (testing)

You need Docker: [OrbStack](https://orbstack.dev) (lightweight) or Docker Desktop. The image is multi-arch, so it builds natively on Apple Silicon and on x86.

```bash
cp .env.example .env        # set ADMIN_PASSWORD; on a Mac also set PUID=501 PGID=20
docker compose up -d --build
open http://localhost:8080
```

### Without Docker

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
CONFIG_DIR=./data/config DOWNLOAD_DIR=$PWD/data/downloads ADMIN_PASSWORD=pass PORT=8080 .venv/bin/python -m app
```

This needs `ffmpeg`/`ffprobe` on your PATH (`brew install ffmpeg`).

## Settings (web UI)

| Setting | Default | Notes |
|---|---|---|
| Check for new posts every | 30 min | |
| Check for stories every | 60 min | Stories last 24h. |
| Check if live every | 2 min | One small request per account. |
| When adding an account, download | 10 | Latest posts to download when you add an account. 0 = whole history. Older posts inside the scan window are marked as seen, so they aren't backfilled later. |
| After that, look at the newest | 30 | How many of the newest posts each check looks at. |
| Downloads at once | 2 | Post and story downloads. Live recordings don't count toward this. |
| Save audio files | off | Saves the soundtrack of photo slideshows and image stories as a separate `_audio.mp3`. Videos keep their sound either way. |
| Convert lives to MP4 | on | Converts recordings to `.mp4` when they finish. |
| Proxy | – | `http://` or `socks5://`. Useful if TikTok blocks your region or IP. |
| Cookies (cookies.txt) | – | Only needed for private or followers-only accounts, or if anonymous requests start getting blocked. |

When you press **Stop** on a live, that broadcast is skipped. The next broadcast from the same account is recorded as normal.

## Caveats

- This relies on TikTok's undocumented web endpoints and on yt-dlp, and TikTok changes things often. Breakages usually come from yt-dlp, which self-updates daily. Check the Logs tab first.
- Private accounts need cookies from a logged-in browser session that follows the account.
- Only download content you have the right to keep. Respect creators' privacy and TikTok's terms.

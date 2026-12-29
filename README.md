# TikTok Stalker

A small Docker app for your homelab/home server. Give it some TikTok usernames and it keeps an archive of them: new posts, stories before they vanish, and lives recorded as they happen. You manage it from a simple password-protected web page.

## What it saves

```
<username>/posts/    videos, and photo slideshows as images
<username>/stories/  image and video stories
<username>/lives/    one .mp4 per live
```

It skips anything it already has. If you add someone with a big back catalogue, it grabs their latest 100 posts by default. Change that number in Settings, and press **Backfill** on an account to fetch more later.

## Install on Unraid

1. Install **Compose Manager Plus** (or Docker Compose Manager) from the Apps tab.
2. Go to **Docker → Compose → Add New Stack** and choose the **Project folder** source.
3. Paste in [`unraid/docker-compose.yml`](unraid/docker-compose.yml), then set your password, port, timezone and downloads folder.
4. Select **Compose Up**. The first build takes a few minutes.

Then open `http://<your-server>:<port>`.

The image builds straight from this repo, so you don't need to copy anything to the server. Folder permissions are handled for you: files are owned by `nobody:users` like the rest of your shares.

**Updating:** the app checks GitHub twice a day and pops up a box in the corner when there's a new version, with what's changed. To update, rebuild the stack (Compose Down, then Compose Up with a rebuild). You can turn the check off in Settings. Your accounts, settings and history live in the config folder and survive updates. You won't need to rebuild often, because yt-dlp (the downloader that breaks when TikTok changes things) updates itself daily.

## Run it anywhere else

```bash
cp .env.example .env    # set a password and the two folders
docker compose up -d --build
```

## Good to know

- **Private accounts and 18+ lives** need cookies from a logged-in browser (a burner account that follows them). Paste them in Settings. Everything else is still fetched logged out.
- **Region blocks or a blocked IP:** set a proxy in Settings.
- **Watching a live:** press **Watch live** in the "Currently LIVE" box. It plays from the recording, a few seconds behind, so it only works for lives being recorded.
- **Trimming a live:** open it from the Lives tab and press **Trim**. It cuts without re-encoding. It needs "Convert lives to MP4" on in Settings (it is by default).
- **Stopping a live** skips the rest of that broadcast. Their next live still records.
- **Something not working?** Check the Logs tab first. It's usually TikTok changing something, and an update fixes it. **Settings > Troubleshooting** downloads a report with the last 24 hours (or up to 7 days) of logs, each account's state and a connection test. Passwords and cookies are left out, but it lists the accounts you watch.
- **Disk space:** downloads pause automatically when free space drops below 5 GB. You can change this in Settings.
- **Moving to another server:** Settings → Backup downloads your account list or a full backup with restore instructions inside.
- **Keep it on your home network.** The web UI is plain HTTP with one password, made for a LAN. Don't port-forward it to the internet. For access away from home, use a VPN such as Tailscale or WireGuard, or put it behind a reverse proxy with HTTPS. Always set your own `ADMIN_PASSWORD`: the app refuses the example `change-me` and makes up a random one instead, printed in the container log.

It relies on TikTok's unofficial web endpoints, so expect the odd hiccup. Please only archive things you have a right to keep, and respect people's privacy.

## AI Usage
This was heavily created with Claude.

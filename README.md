<div align="center">

<img src="docs/logo.png" width="180" alt="TikTok Stalker logo: a spy in a hat looking through binoculars">

# TikTok Stalker

**Give it some TikTok usernames and it keeps an archive of them.**<br>
New posts, stories before they vanish, and lives recorded as they happen.

[Features](#features) · [Install on Unraid](#install-on-unraid) · [Install anywhere else](#install-anywhere-else) · [Using it](#using-it) · [Problems?](#problems) · [What's new](CHANGELOG.md)

</div>

It's one small Docker container for your home server, run from a password-protected web page that looks like it's from 2003.

## Features

**Saving**
- **Posts:** videos, and photo slideshows with their sound. Captions, views and likes are kept too.
- **Stories:** saved before their 24 hours are up.
- **Lives:** recorded from when they're noticed, at the best quality or a lower one to save space.
- **Username changes:** if someone renames their account, it follows them and moves their files.
- **Bio history:** checked daily, with every change kept.

**Watching**
- **Built-in viewer** for everything saved, with sorting by date, length, size, views or likes.
- **Watch lives while they record**, a few seconds behind.
- **Trim lives** down to the good bits, with no loss of quality.

**Keeping on top of it**
- **Pins, categories and sorting** for long account lists.
- **Stats** on what you've saved and the space it takes.
- **Your own look:** backgrounds, colours and layout.
- **Updates:** yt-dlp, the downloader that breaks when TikTok changes things, updates itself daily. The app tells you when it has a new version of its own.

## Install on Unraid

1. Install **Compose Manager Plus** (or Docker Compose Manager) from the Apps tab.
2. Go to **Docker → Compose → Add New Stack** and choose the **Project folder** source.
3. Paste in [`unraid/docker-compose.yml`](unraid/docker-compose.yml), then set your password, port, timezone and downloads folder.
4. Select **Compose Up**. The first build takes a few minutes.
5. Open `http://<your-server>:<port>` and log in.

It builds straight from this repo, so there's nothing to copy to the server. Files are owned by `nobody:users`, like the rest of your shares.

## Install anywhere else

You need Docker with Compose. It runs on Intel/AMD and ARM, including Apple Silicon.

```bash
git clone https://github.com/YaBoiStutter/TiktokStalker.git
cd TiktokStalker
cp .env.example .env
```

Edit `.env`:

| Setting | What it is |
|---|---|
| `ADMIN_PASSWORD` | Password for the web page. Change it: the example one is refused, and a random one is used instead (it's in the container's log). |
| `WEB_PORT` | Port for the web page. `8080` unless you change it. |
| `TZ` | Your timezone, such as `Europe/London`. |
| `CONFIG_PATH` | Where settings and history are kept. |
| `DOWNLOADS_PATH` | Where videos are saved. |
| `PUID` / `PGID` | Who owns the files. `99` / `100` suits Unraid. Elsewhere, use the numbers from `id -u` and `id -g`. |

Then start it and open `http://localhost:8080`:

```bash
docker compose up -d --build
```

## Using it

Paste usernames or profile links into **Add account**, as many as you like. It gets each person's latest 100 posts, then checks for new ones. You can change these in Settings:

| Checks for | Every |
|---|---|
| Posts | 30 minutes |
| Stories | 60 minutes |
| Lives | 2 minutes |

Files are saved in a folder per person, and anything you already have is skipped:

```
<username>/posts/    videos, and slideshows as images
<username>/stories/  image and video stories
<username>/lives/    one .mp4 per live
```

- **Older posts:** raise **Video history** in the Settings tab on someone's page. `0` gets everything.
- **Private accounts and 18+ lives:** these need cookies from a logged-in browser, pasted into Settings. Use a burner account, and have it follow any private accounts. Everything else is fetched logged out.
- **Watching a live:** press **Watch live** in the "Currently LIVE" box. It plays from the recording, so TikTok doesn't see an extra viewer.
- **Trimming a live:** open it from the Lives tab and press **Trim**.
- **Stopping a live:** this skips the rest of that broadcast. Their next one still records.
- **Disk space:** downloads pause when free space drops below 5 GB.

### Updating

**On Unraid**, do Compose Down, then Compose Up with a rebuild. **Anywhere else**, run this in the project folder:

```bash
git pull && docker compose up -d --build
```

Updating stops any live being recorded, so pick a quiet moment. Your accounts, settings and history are kept.

### Moving to another server

**Settings → Backup** downloads your account list, or a full backup with restore instructions inside. Copy your downloads folder across separately.

## Problems?

- **Something's stopped working:** look at the **Logs** tab. It's usually TikTok changing something, and an update fixes it.
- **Region blocks or a blocked IP:** set a proxy in Settings.
- **Still stuck:** **Settings → Troubleshooting** downloads a report with recent logs, how each account is doing and a connection test. Passwords and cookies are left out, but **it lists the accounts you watch**, so think before posting it publicly.

It relies on TikTok's unofficial web endpoints, so expect the odd hiccup.

## Keep it on your home network

The web page is plain HTTP with one password, made for home use. **Don't port-forward it to the internet.** To reach it when you're out, use a VPN such as Tailscale or WireGuard, or put it behind a reverse proxy with HTTPS.

## Please be decent

Only archive things you have a right to keep, and respect people's privacy. This project isn't connected to TikTok.

## AI usage

This was heavily created with Claude.

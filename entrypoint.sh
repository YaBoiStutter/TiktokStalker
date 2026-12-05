#!/bin/sh
# Start as root just long enough to make /config and /downloads writable,
# then drop to PUID:PGID (Unraid default 99:100 = nobody:users).
set -e

PUID="${PUID:-99}"
PGID="${PGID:-100}"
umask 002

if [ "$(id -u)" = "0" ]; then
    mkdir -p /config /downloads
    chown -R "$PUID:$PGID" /config       # small: db, archive, cookies, yt-dlp copy
    chown "$PUID:$PGID" /downloads       # top level only; never walk the whole library
    exec setpriv --reuid="$PUID" --regid="$PGID" --clear-groups python -m app
fi

# Already running as a specific user (e.g. `user:` set in compose).
exec python -m app

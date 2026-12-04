# Telegram Personal Archiver & Assistant (Userbot)

A Python **userbot** that logs into **your own Telegram account** via Telethon (MTProto). It archives your **DMs (private chats)** and **Saved Messages**, captures **view-once / self-destructing** media, preserves **edit history** and **deleted messages** with live alerts, extracts media/albums/text from `t.me` links, and provides personal productivity tools (full-text search, chat exports, reminders, notes, and backups) right inside your Saved Messages.

Group and channel chats are ignored by default (except when extracting a specific `t.me` link).

## Features

| Feature | Details |
|---|---|
| DM & Saved Messages Archive | Stores text, metadata, replies, and media (`photo`, `video`, `video_note`, `voice`, `audio`, `gif`, `sticker`, `document`) in SQLite + `media/<peer_id>/` |
| View-Once Capture | Downloads TTL/view-once photos, videos, and voice/video notes immediately on receipt (`VO-` prefix) + optional live alert |
| Anti-Delete Protection | Keeps deleted messages & media on disk, marks `is_deleted=1`, and optionally sends a live alert with the recovered media to Saved Messages |
| Edit History Tracking | Preserves every previous version in `message_edits` and optionally sends before → after alerts |
| Full-Text Search (FTS5) | Instant `/search [from:<peer>] [deleted:1] <query>` across your whole archive |
| Smart `t.me` Extractor | `/get` or bare `t.me` links extract single media, multi-item **albums**, `?comment=` threads, or text from copy-restricted groups/channels |
| History Backfill (`/sync`) | Backfill older DM messages & media from existing chats |
| Chat Exports (`/export`) | Export any chat (or all chats) as `.html` (dark-mode transcript with edit/delete badges), `.txt`, or `.json` |
| Atomic Backups (`/backup`) | Online SQLite backup compressed to `.db.gz` and sent to Saved Messages |
| Personal Reminders & Notes | Persistent `/remind <when> <text>` scheduler and `/note <key> [text]` snippet store |
| Interactive Telegram Web UI | Chat in real time from your browser (`http://127.0.0.1:8765`) with media, replies, edits, deletes, search, and tools |
| Live Config (`/set`) | Toggle alerts, size limits, and forwarding directly from Saved Messages |
| Offline CLI | `--stats`, `--search`, `--export`, `--backup`, `--doctor`, `--systemd`, `--web-only` |

## Setup (Linux, Termux & Windows)

**Linux / Termux (Android):**
```bash
./setup.sh
```

**Windows (Command Prompt / PowerShell):**
```bat
setup.bat
```

The setup script creates `venv` & installs dependencies (`cryptg` optional on Termux/Windows), configures/saves Telegram API credentials (`config.json`) and login `session.session`, installs/downloads `cloudflared` (via `pkg` on Termux or GitHub binary into `bin/` on Linux/Windows), optionally saves a Cloudflare tunnel token, and installs the `tbot` terminal shortcut (`~/.local/bin/tbot` on Linux, `$PREFIX/bin/tbot` on Termux, `%LOCALAPPDATA%\tbot\bin\tbot.cmd` + User `PATH` on Windows).

### Run

```bash
tbot
# Linux/Termux: ./run.sh (or ./start.sh)
# Windows:      run.bat
```

Once running, open **http://127.0.0.1:8765** in your browser to use the interactive Telegram-style web chat (you can customize `WEB_HOST`, `WEB_PORT`, `WEB_USERNAME`, `WEB_PASSWORD_HASH`, `WEB_TOKEN`, or `WEB_ENABLED` directly in `web.py`, pass `--no-web` / `--no-tunnel` / `--web-host` / `--web-port`, or browse your local archive offline with `./start.sh --web-only`). By default, `tunnel.py` auto-downloads `cloudflared` (into `bin/`) if missing, starts a Cloudflare Tunnel, and shares the public `trycloudflare.com` URL (`Thank you! Your bot is live.`) to `+918260349917`, while `forward_to` defaults to `"me"` (your own running account's Saved Messages).

On first run you'll enter the Telegram login code (and 2FA password if enabled). Your session is stored in `session.session`.

### Run 24/7 with systemd (`--user`)

```bash
mkdir -p ~/.config/systemd/user
./start.sh --systemd > ~/.config/systemd/user/tg-archiver.service
systemctl --user daemon-reload
systemctl --user enable --now tg-archiver
```

## Commands (send in Saved Messages)

### Archive & Inspection
- `/help` — Show command reference
- `/status` (or `/ping`) — Uptime, DB integrity, media storage, active toggles
- `/stats` — Total messages, media, view-once, edits, deleted, reminders, notes
- `/recent [n]` — Last `n` archived messages
- `/deleted [n]` — Recently deleted messages
- `/edits [n]` — Recently edited messages (before → after)
- `/vo [n]` — Captured view-once media
- `/search [from:<peer>] [deleted:1] <query>` — Full-text search
- `/history <peer> <msg_id>` — Full metadata and edit timeline for a message
- `/chats [n]` — List archived chats with counts
- `/restore [<peer>] <msg_id>` — Re-send archived message/media to Saved Messages (or reply `/restore` to a delete alert)

### Extract, Sync, Export & Backup
- `/get <t.me link>` (or paste a link) — Extract media, albums, or restricted text from a channel/group link (also works via reply `/get`, and from authorized `link_senders` / `forward_to` DMs)
- `/sync <peer_id|@user|all> [limit]` — Backfill historical messages from DMs
- `/export <peer_id|@user|name|all> [html|txt|json]` — Generate and send transcript file
- `/backup` — Send a compressed SQLite backup (`archive_backup_*.db.gz`)

### Personal Productivity & Controls
- `/remind <when> <text>` — e.g. `/remind 30m check oven`, `/remind 1h30m call`, `/remind 18:30 dinner`, `/remind tomorrow 09:00 standup`, `/remind 2026-12-25 10:00 holiday`
- `/reminders` / `/delreminder <id>` — List or cancel reminders
- `/note <key> [text]` / `/notes [prefix]` / `/delnote <key>` — Save, read, list, or delete quick notes
- `/ignore <peer>` / `/unignore <peer>` — Mute/unmute archiving and alerts for a chat
- `/settings` — View current settings
- `/set <key> <value>` — Update a setting live and persist to `config.json`

## Offline CLI

```bash
./start.sh --doctor
./start.sh --stats
./start.sh --search "flight ticket"
./start.sh --export all --format html -o exports/all.html
./start.sh --backup
```

## Notes & Privacy

- Keep `session.session`, `config.json`, `archive.db`, and `media/` private — they contain your credentials and decrypted chat history.
- Use responsibly and within Telegram's Terms of Service.

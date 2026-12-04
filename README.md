# Telegram Personal Archiver & Assistant (Userbot)

A Python **userbot** that logs into **your own Telegram account** via Telethon (MTProto). It archives your **DMs (private chats)** and **Saved Messages**, captures **view-once / self-destructing** media, preserves **edit history** and **deleted messages** with live alerts, auto-forwards DM photos/videos, extracts media/albums/text from `t.me` links, and provides personal productivity tools (full-text search, chat exports, reminders, notes, and backups) right inside your Saved Messages.

Group and channel chats are ignored by default (except when extracting a specific `t.me` link).

> **Disclaimer:** This is an independent project and is **not affiliated with, endorsed by, or connected to Telegram LLC / Telegram FZ-LLC**. Use responsibly on your own account and in compliance with Telegram's Terms of Service and applicable laws.

---

## Features

| Feature | Details |
|---|---|
| DM & Saved Messages Archive | Stores text, metadata, replies, and media (`photo`, `video`, `video_note`, `voice`, `audio`, `gif`, `sticker`, `document`) in SQLite + `media/<peer_id>/` |
| View-Once Capture | Downloads TTL/view-once photos, videos, and voice/video notes immediately on receipt (`VO-` prefix) + optional live alert |
| Anti-Delete Protection | Keeps deleted messages & media on disk, marks `is_deleted=1`, and optionally sends a live alert with the recovered media to Saved Messages |
| Edit History Tracking | Preserves every previous version in `message_edits` and optionally sends before → after alerts |
| Full-Text Search (FTS5) | Instant `/search [from:<peer>] [deleted:1] <query>` across your whole archive |
| Smart `t.me` Extractor | `/get` or bare `t.me` links extract single media/videos, multi-item **albums**, `?comment=` threads, or text from copy-restricted groups/channels and auto-send to `forward_to` (defaults to `"me"` / Saved Messages) |
| History Backfill (`/sync`) | Backfill older DM messages & media from existing chats |
| Chat Exports (`/export`) | Export any chat (or all chats) as `.html` (dark-mode transcript with edit/delete badges), `.txt`, or `.json` |
| Atomic Backups (`/backup`) | Online SQLite backup compressed to `.db.gz` and sent to Saved Messages |
| Personal Reminders & Notes | Persistent `/remind <when> <text>` scheduler and `/note <key> [text]` snippet store |
| Live Config (`/set`) | Toggle alerts, size limits, and forwarding directly from Saved Messages |
| Offline CLI | `--stats`, `--search`, `--export`, `--backup`, `--doctor`, `--systemd` |

---

## Prerequisites

1. **Telegram API Credentials** (free, takes ~1 minute):
   - Visit [https://my.telegram.org](https://my.telegram.org) and sign in with your Telegram phone number.
   - Open **API development tools** and create an application.
   - Note down your **`api_id`** (numeric) and **`api_hash`** (secret string).
2. **Supported Devices & OS:**
   - **Linux / macOS:** Bash shell (`setup.sh` auto-installs Python 3.10+ via `apt`, `dnf`, `yum`, `pacman`, `zypper`, `apk`, or Homebrew if missing).
   - **Android (Termux):** Termux installed from F-Droid/GitHub (`setup.sh` auto-installs `python`, `openssl`, `termux-api`, and `iproute2` via `pkg` and requests Android storage permission; install the **Termux:API** companion Android app from F-Droid/GitHub if you want live battery and Wi-Fi/5G telemetry).
   - **Windows 10/11:** Command Prompt or PowerShell (`setup.bat` auto-installs Python 3.12 via `winget` or the official Python installer if Python 3.10+ is missing).

---

## Detailed Setup Guide

### 1. Clone the Repository

```bash
git clone https://github.com/abhilashkardev/tgbot.git
cd tgbot
```

*(On Linux/macOS/Termux, if scripts are not executable yet, run `chmod +x setup.sh run.sh start.sh`.)*

### 2. Run the Setup Script

- **Linux / macOS / Termux (Android):**
  ```bash
  ./setup.sh
  ```
- **Windows (Command Prompt / PowerShell):**
  ```bat
  setup.bat
  ```

### 3. Follow the Interactive Setup Prompts

During first-time setup, the script creates `venv/`, installs required packages (`telethon>=1.34.0`, plus optional `cryptg`), creates `media/`, and walks you through:

1. **Terms & Conditions:** Displays the independence/usage notice and asks `Do you accept these Terms & Conditions? (yes/no):`.
   - Type `yes` (or `y`) to continue and save acceptance in `config.json`.
   - Typing `no` exits setup immediately without modifying configuration.
2. **`Telegram api_id`:** Enter the numeric `api_id` from `https://my.telegram.org`.
3. **`Telegram api_hash`:** Enter the `api_hash` from `https://my.telegram.org`.
4. **Telegram Phone Number (2-step entry):**
   - `1. Country code (e.g. +91):` Press Enter for default `+91` or enter your country code (with or without `+`, e.g. `+1`, `44`).
   - `2. Phone number (without country code):` Enter your mobile digits without the country code.
5. **Forward Target:** Defaults to `me` (your own Saved Messages). Press Enter to keep `me`, or enter a `@username`, user ID, or `+phone`.
6. **Telegram Login Verification:** Enter the OTP code sent to your Telegram app (and your Two-Step Verification password if enabled). This creates `session.session` locally so you won't need to log in again.
7. **`tbot` CLI Shortcut Installation:**
   - **Linux / macOS:** `~/.local/bin/tbot` (automatically added to `~/.zshrc`, `~/.bashrc`, or `~/.profile` if missing).
   - **Termux:** `$PREFIX/bin/tbot`.
   - **Windows:** `%LOCALAPPDATA%\tbot\bin\tbot.cmd` (automatically added to Windows User `PATH`; open a new terminal to use `tbot`).

### Reconfiguring Later

To update `api_id`, `api_hash`, phone number, or `forward_to` at any time:

```bash
# Linux / macOS / Termux
./setup.sh --reconfigure

# Windows
setup.bat --reconfigure
```

*(When reconfiguring your phone, press Enter on both country-code and number prompts to keep the existing number.)*

---

## Running the Bot

Once setup completes:

```bash
# Anywhere in a new terminal (all platforms)
tbot

# Or directly from the project folder:
./start.sh        # Linux / macOS / Termux (same as ./run.sh)
run.bat           # Windows
```

- On subsequent starts, the bot checks `config.json`, confirms `Terms and Conditions already accepted.`, connects to Telegram, and prints `Bot is online.`
- If you ever start `run.sh` / `run.bat` before running setup, it automatically runs setup first.

### Run 24/7 in the Background on Linux (`systemd --user`)

```bash
mkdir -p ~/.config/systemd/user
./start.sh --systemd > ~/.config/systemd/user/tg-archiver.service
systemctl --user daemon-reload
systemctl --user enable --now tg-archiver
```

To check status or logs:

```bash
systemctl --user status tg-archiver
journalctl --user -u tg-archiver -f
```

### Termux (Android) Tips

- Acquire a wake lock in Termux notifications (or run `termux-wake-lock`) and disable battery optimization for Termux so Android does not suspend the bot in the background.
- If shared storage wasn't granted during setup, run `termux-setup-storage`.

---

## Configuration (`config.json`)

Setup generates `config.json` from `config.example.json`. Key options:

| Key | Default | Description |
|---|---|---|
| `api_id` / `api_hash` / `phone` | *(required)* | Your Telegram account credentials |
| `forward_to` | `"me"` | Target for auto-forwarded DM photos/videos & extracted `t.me` media (`"me"` = Saved Messages) |
| `save_media` / `save_media_types` | `true` / `["photo", "video"]` | Save DM photos and videos locally |
| `forward_media_types` | `["photo", "video"]` | Media types forwarded automatically to `forward_to` |
| `capture_view_once` | `true` | Capture self-destructing/view-once media (`VO-` prefix) |
| `notify_on_delete` / `notify_on_edit` / `notify_on_view_once` | `true` | Send live alerts to Saved Messages |
| `max_media_mb` / `max_extract_mb` | `100` / `500` | Per-file download size caps in MB (`0` = unlimited) |
| `extract_from_all_dms` / `link_senders` | `false` / `[]` | Allow `t.me` link extraction from all DMs or specific peer IDs/`@usernames` |
| `terms_accepted` | `false` | Set to `true` after accepting Terms & Conditions |

---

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
- `/get <t.me link>` (or paste a `t.me` link) — Extract media, videos, albums, or restricted text from a channel/group link (also works via reply `/get`, and from authorized `link_senders` / `forward_to` DMs)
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

---

## Offline CLI & Diagnostics

```bash
./start.sh --doctor
./start.sh --stats
./start.sh --search "flight ticket"
./start.sh --export all --format html -o exports/all.html
./start.sh --backup
```

*(On Windows, replace `./start.sh` with `run.bat` or `tbot`.)*

---

## Notes & Privacy

- Keep `session.session`, `config.json`, `archive.db`, and `media/` private — they contain your credentials and decrypted chat history (all excluded in `.gitignore`).
- Use responsibly and within Telegram's Terms of Service.

"""Shared utilities for Telegram Personal Archiver: link parsing, time parsing, formatting."""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import html
import json
from pathlib import Path
import re
import secrets
from typing import Any, Callable

from telethon.tl.types import (
    DocumentAttributeAnimated,
    DocumentAttributeAudio,
    DocumentAttributeFilename,
    DocumentAttributeSticker,
    DocumentAttributeVideo,
    MessageActionTopicCreate,
    MessageMediaContact,
    MessageMediaDocument,
    MessageMediaGeo,
    MessageMediaGeoLive,
    MessageMediaPhoto,
    MessageMediaPoll,
    MessageMediaWebPage,
    PeerChannel,
)

TG_LINK_RE = re.compile(
    r"(?:https?://)?(?:t\.me|telegram\.me)/"
    r"(?:"
    r"c/(?P<channel_id>\d+)/(?:\d+/)?(?P<c_msg_id>\d+)"
    r"|"
    r"(?:s/)?(?P<username>[A-Za-z][A-Za-z0-9_]{3,})/(?:\d+/)?(?P<u_msg_id>\d+)"
    r")"
    r"(?P<query>\?[^\s]*)?"
)

_COMMENT_RE = re.compile(r"(?:^|[?&])comment=(\d+)")

_NON_CHAT_TG_PREFIXES = {
    "joinchat",
    "addstickers",
    "addemoji",
    "proxy",
    "socks",
    "setlanguage",
    "share",
}

_DURATION_UNITS = (
    "seconds|second|secs|sec|s|"
    "minutes|minute|mins|min|m|"
    "hours|hour|hrs|hr|h|"
    "days|day|d|"
    "weeks|week|wks|wk|w"
)
_DURATION_PART_RE = re.compile(rf"(\d+)\s*({_DURATION_UNITS})(?![a-zA-Z])", re.IGNORECASE)


def parse_ttl(seconds: int | None) -> int | None:
    """Return view-once/TTL seconds if media is self-destructing, else None."""
    return seconds if seconds is not None and seconds > 0 else None


def parse_tg_links(text: str | None) -> list[tuple[str | PeerChannel, int, int | None]]:
    """Extract Telegram group/channel message links.

    Returns list of ``(chat_ref, msg_id, comment_id)`` tuples, deduplicated.
    """
    if not text:
        return []
    results: list[tuple[str | PeerChannel, int, int | None]] = []
    seen: set[tuple[str, int, int | None]] = set()
    for match in TG_LINK_RE.finditer(text):
        query = match.group("query") or ""
        comment_match = _COMMENT_RE.search(query)
        comment_id = int(comment_match.group(1)) if comment_match else None

        channel_id = match.group("channel_id")
        if channel_id:
            cid = int(channel_id)
            mid = int(match.group("c_msg_id"))
            key = (f"c:{cid}", mid, comment_id)
            if key not in seen:
                seen.add(key)
                results.append((PeerChannel(cid), mid, comment_id))
            continue

        username = match.group("username")
        if username.lower() in _NON_CHAT_TG_PREFIXES:
            continue
        mid = int(match.group("u_msg_id"))
        key = (f"u:{username.lower()}", mid, comment_id)
        if key not in seen:
            seen.add(key)
            results.append((username, mid, comment_id))
    return results


def format_bytes(num_bytes: int | float | None) -> str:
    """Format byte count into a human-readable string."""
    if not num_bytes or num_bytes <= 0:
        return "0 B"
    units = ("B", "KB", "MB", "GB", "TB")
    val = float(num_bytes)
    for unit in units:
        if val < 1024.0 or unit == units[-1]:
            if unit == "B":
                return f"{int(val)} B"
            return f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{val:.1f} TB"


def format_ts(ts: int | float | None) -> str:
    """Format a Unix timestamp in local time."""
    if not ts:
        return "unknown"
    return dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def format_duration(seconds: int | float | None) -> str:
    """Format seconds as e.g. '2d 3h 15m' or '45s'."""
    if seconds is None or seconds < 0:
        return "0s"
    s = int(seconds)
    days, rem = divmod(s, 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if mins:
        parts.append(f"{mins}m")
    if secs or not parts:
        parts.append(f"{secs}s")
    return " ".join(parts)


def parse_reminder_spec(spec_and_text: str, now: float | None = None) -> tuple[int, str] | None:
    """Parse reminder input like '30m check oven', '1h30m call mom', '2026-12-03 09:00 standup', or '18:30 dinner'.

    Returns ``(fire_at_unix_ts, reminder_text)`` or None if invalid.
    """
    raw = (spec_and_text or "").strip()
    if not raw:
        return None

    now_ts = int(now if now is not None else dt.datetime.now().timestamp())
    now_dt = dt.datetime.fromtimestamp(now_ts)

    # 1. Explicit ISO-ish date + time: YYYY-MM-DD HH:MM [text]
    m_dt = re.match(r"^(\d{4}-\d{2}-\d{2})\s+(\d{1,2}:\d{2})\s+(.+)$", raw, re.DOTALL)
    if m_dt:
        try:
            target = dt.datetime.strptime(f"{m_dt.group(1)} {m_dt.group(2)}", "%Y-%m-%d %H:%M")
            return int(target.timestamp()), m_dt.group(3).strip()
        except ValueError:
            return None

    # 2. Tomorrow HH:MM [text]
    m_tmrw = re.match(r"^tomorrow\s+(\d{1,2}:\d{2})\s+(.+)$", raw, re.IGNORECASE | re.DOTALL)
    if m_tmrw:
        try:
            t = dt.datetime.strptime(m_tmrw.group(1), "%H:%M").time()
            target = dt.datetime.combine(now_dt.date() + dt.timedelta(days=1), t)
            return int(target.timestamp()), m_tmrw.group(2).strip()
        except ValueError:
            return None

    # 3. Today (or next occurrence) HH:MM [text]
    m_time = re.match(r"^(\d{1,2}:\d{2})\s+(.+)$", raw, re.DOTALL)
    if m_time:
        try:
            t = dt.datetime.strptime(m_time.group(1), "%H:%M").time()
            target = dt.datetime.combine(now_dt.date(), t)
            if target.timestamp() <= now_ts:
                target += dt.timedelta(days=1)
            return int(target.timestamp()), m_time.group(2).strip()
        except ValueError:
            return None

    # 4. Relative duration tokens at the start: e.g. '1h30m', '45m', '2d', '1h 15m'
    # Match contiguous duration prefix followed by whitespace and message text
    m_dur = re.match(
        rf"^((?:\d+\s*(?:{_DURATION_UNITS})(?![a-zA-Z])\s*)+)\s+(.+)$",
        raw,
        re.IGNORECASE | re.DOTALL,
    )
    if m_dur:
        dur_str = m_dur.group(1)
        body = m_dur.group(2).strip()
        if not body:
            return None
        total_seconds = 0
        mult = {
            "s": 1, "sec": 1, "secs": 1, "second": 1, "seconds": 1,
            "m": 60, "min": 60, "mins": 60, "minute": 60, "minutes": 60,
            "h": 3600, "hr": 3600, "hrs": 3600, "hour": 3600, "hours": 3600,
            "d": 86400, "day": 86400, "days": 86400,
            "w": 604800, "wk": 604800, "wks": 604800, "week": 604800, "weeks": 604800,
        }
        for num_s, unit in _DURATION_PART_RE.findall(dur_str):
            total_seconds += int(num_s) * mult[unit.lower()]
        if total_seconds <= 0:
            return None
        return now_ts + total_seconds, body

    return None


def inspect_media(media: Any) -> dict[str, Any]:
    """Inspect a Telethon media object and return type, extension, size, filename, ttl."""
    if media is None:
        return {"type": None, "ext": None, "size": None, "filename": None, "ttl": None, "mime": None}

    if isinstance(media, MessageMediaPhoto):
        ttl = parse_ttl(getattr(media, "ttl_seconds", None))
        photo = getattr(media, "photo", None)
        size = None
        if photo is not None and getattr(photo, "sizes", None):
            sizes = [getattr(s, "size", 0) or 0 for s in photo.sizes]
            size = max(sizes) if sizes else None
        return {"type": "photo", "ext": "jpg", "size": size, "filename": None, "ttl": ttl, "mime": "image/jpeg"}

    if isinstance(media, MessageMediaDocument):
        ttl = parse_ttl(getattr(media, "ttl_seconds", None))
        doc = getattr(media, "document", None)
        mime = (getattr(doc, "mime_type", "") or "").lower()
        size = getattr(doc, "size", None)
        attrs = getattr(doc, "attributes", None) or []

        filename = None
        is_sticker = False
        is_animated = False
        is_round_video = False
        is_voice = False
        is_video = False
        is_audio = False

        for attr in attrs:
            if isinstance(attr, DocumentAttributeFilename):
                filename = attr.file_name
            elif isinstance(attr, DocumentAttributeSticker):
                is_sticker = True
            elif isinstance(attr, DocumentAttributeAnimated):
                is_animated = True
            elif isinstance(attr, DocumentAttributeVideo):
                is_video = True
                if getattr(attr, "round_message", False):
                    is_round_video = True
            elif isinstance(attr, DocumentAttributeAudio):
                is_audio = True
                if getattr(attr, "voice", False):
                    is_voice = True

        ext = None
        if filename and "." in filename:
            ext = filename.rsplit(".", 1)[-1].lower()[:10]

        if is_sticker:
            mtype = "sticker"
            if not ext:
                ext = "webp" if "webp" in mime else ("tgs" if "tgsticker" in mime else "webm")
        elif is_animated or mime == "image/gif":
            mtype = "gif"
            ext = ext or ("mp4" if "mp4" in mime else "gif")
        elif is_round_video:
            mtype = "video_note"
            ext = ext or "mp4"
        elif is_voice or mime == "audio/ogg":
            mtype = "voice"
            ext = ext or "ogg"
        elif is_video or mime.startswith("video/"):
            mtype = "video"
            ext = ext or ("mp4" if "mp4" in mime else None)
        elif is_audio or mime.startswith("audio/"):
            mtype = "audio"
            ext = ext or ("mp3" if "mpeg" in mime else None)
        elif mime.startswith("image/"):
            mtype = "photo"
        else:
            mtype = "document"
            if not ext:
                if mime == "application/pdf":
                    ext = "pdf"
                elif mime == "application/zip":
                    ext = "zip"

        return {
            "type": mtype,
            "ext": ext,
            "size": size,
            "filename": filename,
            "ttl": ttl,
            "mime": mime or None,
        }

    if isinstance(media, MessageMediaWebPage):
        return {"type": "webpage", "ext": None, "size": None, "filename": None, "ttl": None, "mime": None}
    if isinstance(media, MessageMediaPoll):
        return {"type": "poll", "ext": None, "size": None, "filename": None, "ttl": None, "mime": None}
    if isinstance(media, (MessageMediaGeo, MessageMediaGeoLive)):
        return {"type": "location", "ext": None, "size": None, "filename": None, "ttl": None, "mime": None}
    if isinstance(media, MessageMediaContact):
        return {"type": "contact", "ext": None, "size": None, "filename": None, "ttl": None, "mime": None}

    return {"type": "media", "ext": None, "size": None, "filename": None, "ttl": None, "mime": None}


def html_escape(val: Any) -> str:
    return html.escape("" if val is None else str(val), quote=True)


def extract_topic_id(msg: Any, is_forum: bool = False) -> int | None:
    """Return the forum topic ID for a Telethon message, or None for non-forum chats."""
    if isinstance(getattr(msg, "action", None), MessageActionTopicCreate):
        return getattr(msg, "id", None)
    reply_to = getattr(msg, "reply_to", None)
    if reply_to is not None:
        top_id = getattr(reply_to, "reply_to_top_id", None)
        if top_id:
            return int(top_id)
        if getattr(reply_to, "forum_topic", False):
            rep_id = getattr(reply_to, "reply_to_msg_id", None)
            if rep_id:
                return int(rep_id)
    if is_forum:
        return 1
    return None


def hash_password(password: str, iterations: int = 200_000) -> str:
    """Hash a password with PBKDF2-HMAC-SHA256 and a random 16-byte salt."""
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("ascii"), iterations)
    return f"pbkdf2_sha256${iterations}${salt}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    """Verify a plaintext password against a stored PBKDF2 hash (or plaintext fallback)."""
    if not stored:
        return False
    if stored.startswith("pbkdf2_sha256$"):
        parts = stored.split("$")
        if len(parts) != 4:
            return False
        _, iters_s, salt, hex_digest = parts
        try:
            iters = int(iters_s)
        except ValueError:
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("ascii"), iters)
        return hmac.compare_digest(dk.hex(), hex_digest)
    return hmac.compare_digest(password, stored)


TERMS_AND_CONDITIONS_TEXT = """==================== TERMS & CONDITIONS ====================
1. No Telegram Affiliation:
   This bot is an independent tool and is NOT affiliated with,
   endorsed by, sponsored by, or connected to Telegram LLC /
   Telegram FZ-LLC in any way.
2. User Responsibility:
   Use this software only on your own account and ensure you
   comply with Telegram's Terms of Service and applicable laws.
3. Local Data & Privacy:
   Archived data, media, and credentials are stored locally on
   your device. You are responsible for keeping them secure.
4. No Warranty:
   Provided "as is" without warranty of any kind. The author
   is not liable for account limits, bans, or data loss.
============================================================"""


def prompt_terms_acceptance(input_fn: Callable[[str], str] | None = None) -> bool:
    """Display Terms & Conditions and prompt the user for yes/no acceptance."""
    fn = input_fn if input_fn is not None else input
    print(TERMS_AND_CONDITIONS_TEXT)
    try:
        answer = fn("Do you accept these Terms & Conditions? (yes/no): ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print("\nTerms & Conditions declined. Exiting.")
        return False
    if answer in {"y", "yes"}:
        return True
    print("Terms & Conditions declined. Exiting.")
    return False


def ensure_terms_accepted(
    cfg: dict,
    config_path: Path | None = None,
    non_interactive: bool = False,
    accept_terms_flag: bool = False,
    input_fn: Callable[[str], str] | None = None,
) -> tuple[bool, bool]:
    """Ensure Terms & Conditions are accepted, returning (accepted, already_accepted)."""
    if cfg.get("terms_accepted") is True:
        return True, True
    if accept_terms_flag:
        cfg["terms_accepted"] = True
        if config_path is not None and config_path.exists():
            tmp = config_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            tmp.replace(config_path)
        return True, False
    if non_interactive:
        print("Terms & Conditions not accepted. Run setup interactively to accept.")
        return False, False
    if not prompt_terms_acceptance(input_fn=input_fn):
        return False, False
    cfg["terms_accepted"] = True
    if config_path is not None and config_path.exists():
        tmp = config_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(config_path)
    return True, False

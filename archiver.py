#!/usr/bin/env python3
"""Personal Telegram archiver & assistant (userbot) for DMs and Saved Messages.

Connects with YOUR phone number via Telethon (MTProto) and keeps a local
archive of messages and media from your direct messages (1-on-1 private chats)
and your Saved Messages section, with anti-delete/anti-edit alerts, view-once
capture, full-text search, media/album extraction, exports, notes, and reminders.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
from collections import deque
from contextlib import asynccontextmanager
import gzip
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import time

from telethon import TelegramClient, events
from telethon.errors import FloodWaitError
from telethon.tl.functions.contacts import ImportContactsRequest
from telethon.tl.functions.messages import GetDiscussionMessageRequest
from telethon.tl.types import (
    InputPhoneContact,
    MessageMediaDocument,
    MessageMediaPhoto,
    MessageMediaWebPage,
)

from db import ArchiverDB
from exporter import write_export
from fast_transfer import ensure_fast_aes, fast_download_media, fast_send_file
from utils import (
    ensure_terms_accepted,
    extract_topic_id,
    format_bytes,
    format_duration,
    format_ts,
    inspect_media,
    parse_reminder_spec,
    parse_tg_links,
)

ensure_fast_aes()

logging.basicConfig(format="%(message)s", level=logging.WARNING)
log = logging.getLogger("archiver")
log.setLevel(logging.INFO)
logging.getLogger("telethon").setLevel(logging.WARNING)
logging.getLogger("archiver.web").setLevel(logging.WARNING)
logging.getLogger("archiver.tunnel").setLevel(logging.WARNING)

SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG_PATH = SCRIPT_DIR / "config.json"
SESSION_PATH = SCRIPT_DIR / "session.session"

COMMANDS = (
    "help",
    "start",
    "ping",
    "status",
    "stats",
    "recent",
    "deleted",
    "edits",
    "vo",
    "search",
    "history",
    "chats",
    "restore",
    "get",
    "extract",
    "sync",
    "export",
    "backup",
    "remind",
    "reminders",
    "delreminder",
    "note",
    "notes",
    "delnote",
    "ignore",
    "unignore",
    "menu",
    "config",
    "m1",
    "m2",
    "m3",
    "m4",
    "m5",
    "m6",
    "m7",
    "m8",
    "m9",
    "m10",
    "m11",
    "m12",
    "save",
    "fwd",
    "savetype",
    "savetypes",
    "forwardtype",
    "forwardtypes",
    "forwardto",
    "settings",
    "set",
)
CMD_RE = re.compile(rf"^/({'|'.join(COMMANDS)})(?:\s|$)")

ALL_MEDIA_TYPES = (
    "photo",
    "video",
    "video_note",
    "voice",
    "audio",
    "gif",
    "sticker",
    "document",
)
_MEDIA_TYPE_ALIASES = {
    "photos": "photo",
    "pic": "photo",
    "pics": "photo",
    "image": "photo",
    "images": "photo",
    "videos": "video",
    "vid": "video",
    "vids": "video",
    "round": "video_note",
    "circle": "video_note",
    "video_notes": "video_note",
    "voices": "voice",
    "vn": "voice",
    "audios": "audio",
    "music": "audio",
    "gifs": "gif",
    "stickers": "sticker",
    "doc": "document",
    "docs": "document",
    "file": "document",
    "files": "document",
    "documents": "document",
}

_BOOL_SETTINGS = {
    "save_media",
    "save_text",
    "capture_view_once",
    "notify_on_delete",
    "notify_on_edit",
    "notify_on_view_once",
    "notify_saved_deletes",
    "sync_media_on_backfill",
    "archive_groups",
}
_INT_SETTINGS = {"max_media_mb", "max_extract_mb", "temp_media_ttl_hours"}
_STR_SETTINGS = {"forward_to"}
_LIST_SETTINGS = {"save_media_types", "forward_media_types"}


def load_config(config_path: Path = CONFIG_PATH) -> dict:
    if not config_path.exists():
        log.error(
            "config.json not found. Copy config.example.json to config.json "
            "and fill in api_id, api_hash and phone from https://my.telegram.org"
        )
        raise SystemExit(1)
    with open(config_path, encoding="utf-8") as fh:
        return json.load(fh)


def dir_size_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    total = 0
    for root, _, files in os.walk(path):
        for fn in files:
            try:
                total += (Path(root) / fn).stat().st_size
            except OSError:
                pass
    return total


class Archiver:
    def __init__(
        self,
        client: TelegramClient,
        db: ArchiverDB,
        cfg: dict,
        me_id: int | None = None,
        base_dir: Path | None = None,
        config_path: Path | None = None,
    ):
        self.client = client
        self.db = db
        self.cfg = cfg
        self.me_id = me_id
        self.base_dir = Path(base_dir) if base_dir else SCRIPT_DIR
        self.config_path = Path(config_path) if config_path else CONFIG_PATH
        self.started_at = time.time()

        self.admins = {int(x) for x in cfg.get("admin_ids", [])}
        self.raw_link_senders = list(cfg.get("link_senders", []))
        self.link_sender_ids: set[int] = set()
        for item in self.raw_link_senders:
            parsed = self._parse_target_spec(item)
            if isinstance(parsed, int):
                self.link_sender_ids.add(parsed)
        self._link_senders_resolved = False

        self.extract_from_all_dms = bool(cfg.get("extract_from_all_dms", False))
        self.save_media = bool(cfg.get("save_media", True))
        raw_save_types = cfg.get("save_media_types", ["photo", "video"])
        self.save_media_types = {str(x).lower() for x in raw_save_types}
        self.temp_media_ttl_hours = int(cfg.get("temp_media_ttl_hours", 24))
        self.save_text = bool(cfg.get("save_text", True))
        self.capture_view_once = bool(cfg.get("capture_view_once", True))
        self.notify_on_delete = bool(cfg.get("notify_on_delete", True))
        self.notify_on_edit = bool(cfg.get("notify_on_edit", True))
        self.notify_on_view_once = bool(cfg.get("notify_on_view_once", True))
        self.notify_saved_deletes = bool(cfg.get("notify_saved_deletes", False))
        self.sync_media_on_backfill = bool(cfg.get("sync_media_on_backfill", True))
        self.archive_groups = bool(cfg.get("archive_groups", False))
        self.max_media_mb = int(cfg.get("max_media_mb", 100))
        self.max_extract_mb = int(cfg.get("max_extract_mb", 500))

        self.ignored_peers: set[int] = set()
        for item in cfg.get("ignored_peers", []):
            parsed = self._parse_target_spec(item)
            if isinstance(parsed, int):
                self.ignored_peers.add(parsed)

        self.forward_to = cfg.get("forward_to")
        raw_types = cfg.get("forward_media_types", ["photo", "video"])
        self.forward_media_types = {str(x).lower() for x in raw_types}
        self.forward_peer_id: int | None = None
        self._forward_entity = None
        self._forward_resolve_attempted = False
        self.tunnel_url: str | None = None

        media_cfg = cfg.get("media_dir", "media")
        media_p = Path(media_cfg)
        self.media_dir = media_p if media_p.is_absolute() else (self.base_dir / media_p)
        self.media_dir.mkdir(parents=True, exist_ok=True)
        self.export_dir = self.base_dir / "exports"

        self._cmd_msg_ids: deque[int] = deque(maxlen=1000)
        self._menu_msg_ids: deque[int] = deque(maxlen=200)
        self._menu_stage: str | None = None
        self._menu_expires_at: float = 0.0
        self._bot_msg_ids: deque[int] = deque(maxlen=1000)
        self._pending_sends: list[tuple[int | None, str]] = []
        self._sending_media_targets: dict[int, int] = {}
        self._event_listeners: set = set()

    def add_event_listener(self, cb) -> None:
        self._event_listeners.add(cb)

    def remove_event_listener(self, cb) -> None:
        self._event_listeners.discard(cb)

    def _emit_event(self, event_type: str, payload: dict) -> None:
        for cb in list(self._event_listeners):
            try:
                cb(event_type, payload)
            except Exception:  # noqa: BLE001
                pass

    # ---------- config persistence ----------
    def _persist_config(self) -> None:
        if not self.config_path.exists():
            return
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.config_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(self.config_path)

    # ---------- authorization & loop guards ----------
    def is_sender_bot(self, e) -> bool:
        return bool(getattr(e.sender, "bot", False))

    def is_saved_messages(self, e) -> bool:
        return bool(e.is_private) and self.me_id is not None and e.chat_id == self.me_id

    def is_cmd_authorized(self, e) -> bool:
        if not e.is_private:
            return False
        if self.me_id is not None:
            if e.chat_id != self.me_id:
                return False
            if self.admins:
                sender_id = getattr(e, "sender_id", None)
                return self.me_id in self.admins or sender_id in self.admins
            return True
        return bool(self.admins) and e.chat_id in self.admins

    def is_link_authorized(self, e) -> bool:
        """Only allow automatic t.me link extraction and /get in own chat (Saved Messages)."""
        return self.is_saved_messages(e)

    def _is_ignored_peer(self, peer_id: int) -> bool:
        if peer_id in self.ignored_peers:
            return True
        return self.db.is_peer_ignored(peer_id)

    def _track_bot_msg(self, sent) -> None:
        if sent is None:
            return
        items = sent if isinstance(sent, list) else [sent]
        for item in items:
            mid = getattr(item, "id", None)
            if mid is not None:
                self._bot_msg_ids.append(mid)

    def _target_numeric_id(self, target) -> int | None:
        if isinstance(target, int):
            return target
        if target == "me":
            return self.me_id
        return getattr(target, "id", None)

    @asynccontextmanager
    async def _outbound_guard(self, target, text_preview: str = "", has_media: bool = False):
        tid = self._target_numeric_id(target)
        token = (tid, (text_preview or "")[:80])
        self._pending_sends.append(token)
        if has_media and tid is not None:
            self._sending_media_targets[tid] = self._sending_media_targets.get(tid, 0) + 1
        try:
            yield
        finally:
            try:
                self._pending_sends.remove(token)
            except ValueError:
                pass
            if has_media and tid is not None:
                rem = self._sending_media_targets.get(tid, 1) - 1
                if rem <= 0:
                    self._sending_media_targets.pop(tid, None)
                else:
                    self._sending_media_targets[tid] = rem

    def _is_self_generated_outgoing(self, peer_id: int, msg) -> bool:
        if msg.id in self._bot_msg_ids:
            return True
        if not getattr(msg, "out", False):
            return False
        if getattr(msg, "media", None) is not None and self._sending_media_targets.get(peer_id, 0) > 0:
            return True
        preview = (getattr(msg, "text", None) or "")[:80]
        for tid, ptext in self._pending_sends:
            if (tid is None or tid == peer_id) and ptext == preview:
                return True
        return False

    async def _reply_tracked(self, e, text: str, **kwargs):
        preview = text or ""
        chat_id = getattr(e, "chat_id", None)
        async with self._outbound_guard(chat_id, preview, has_media=False):
            sent = await self._send_chunked_reply(e, text, **kwargs)
            self._track_bot_msg(sent)
            return sent

    async def _send_chunked_reply(self, e, text: str, **kwargs):
        if len(text) <= 4000:
            return await e.reply(text, **kwargs)
        chunks = self._split_text(text, 3900)
        sent_list = []
        for idx, chunk in enumerate(chunks):
            if idx == 0:
                sent_list.append(await e.reply(chunk, **kwargs))
            else:
                sent_list.append(await self.client.send_message(e.chat_id, chunk, **kwargs))
        return sent_list

    async def _send_text_tracked(self, target, text: str, **kwargs):
        async with self._outbound_guard(target, text, has_media=False):
            sent = await self.client.send_message(target, text[:4000], **kwargs)
            self._track_bot_msg(sent)
            return sent

    async def _send_media_file(
        self,
        target,
        path: str | list[str],
        mtype: str | None,
        caption: str,
        source_doc=None,
        **kwargs,
    ):
        cap = (caption or "")[:1024]
        async with self._outbound_guard(target, cap, has_media=True):
            sent = await fast_send_file(
                self.client,
                target,
                path,
                mtype=mtype,
                caption=cap,
                source_doc=source_doc,
                supports_streaming=(mtype == "video"),
                **kwargs,
            )
            self._track_bot_msg(sent)
            return sent

    @staticmethod
    def _split_text(text: str, max_len: int = 3900) -> list[str]:
        lines = text.splitlines(keepends=True)
        chunks: list[str] = []
        buf = ""
        for line in lines:
            if len(buf) + len(line) > max_len and buf:
                chunks.append(buf.rstrip("\n"))
                buf = ""
            if len(line) > max_len:
                if buf:
                    chunks.append(buf.rstrip("\n"))
                    buf = ""
                for i in range(0, len(line), max_len):
                    chunks.append(line[i : i + max_len])
            else:
                buf += line
        if buf:
            chunks.append(buf.rstrip("\n"))
        return chunks or [text[:max_len]]

    @staticmethod
    def _parse_target_spec(val) -> int | str | None:
        if val is None:
            return None
        if isinstance(val, int):
            return val
        s = str(val).strip()
        if not s:
            return None
        if s.lower() in {"me", "self", "saved", "own"}:
            return "me"
        if s.startswith("+"):
            return s
        if s.lstrip("-").isdigit():
            return int(s)
        return s

    async def resolve_peer_target(self, target_spec: str | int | None):
        """Resolve 'me', a phone number, @username, or numeric ID into a Telethon entity."""
        spec = self._parse_target_spec(target_spec)
        if spec is None or self.client is None:
            return None
        if spec == "me":
            try:
                return await self.client.get_entity("me")
            except Exception:  # noqa: BLE001
                if self.me_id is not None:
                    try:
                        return await self.client.get_entity(self.me_id)
                    except Exception:  # noqa: BLE001
                        return self.me_id
                return "me"
        if isinstance(spec, str) and spec.startswith("+") and self.me_id is not None:
            me_peer = self.db.get_peer(self.me_id)
            me_phone = re.sub(r"\D", "", str((me_peer or {}).get("phone") or ""))
            if me_phone and re.sub(r"\D", "", spec) == me_phone:
                return await self.resolve_peer_target("me")
        try:
            return await self.client.get_entity(spec)
        except ValueError:
            try:
                await self.client.get_dialogs(limit=200)
                return await self.client.get_entity(spec)
            except Exception:  # noqa: BLE001
                pass
            if isinstance(spec, str) and spec.startswith("+"):
                try:
                    res = await self.client(
                        ImportContactsRequest(
                            [
                                InputPhoneContact(
                                    client_id=0,
                                    phone=spec,
                                    first_name="tgbot god",
                                    last_name="",
                                )
                            ]
                        )
                    )
                    if res.users:
                        return res.users[0]
                except Exception as exc:  # noqa: BLE001
                    log.debug("Could not import target contact: %s", exc)
        except Exception as exc:  # noqa: BLE001
            log.debug("Failed resolving target: %s", exc)
            return None

        log.debug("Could not resolve forwarding/share target.")
        return None

    async def resolve_forward_target(self, force: bool = False):
        if self._forward_entity is not None and not force:
            return self._forward_entity
        if self._forward_resolve_attempted and not force:
            return None
        self._forward_resolve_attempted = True

        entity = await self.resolve_peer_target(self.forward_to)
        if entity is not None:
            self._forward_entity = entity
            eid = self._target_numeric_id(entity)
            if eid is None and self._parse_target_spec(self.forward_to) == "me":
                eid = self.me_id
            self.forward_peer_id = eid
            log.debug("Forwarding target resolved")
        return entity

    async def share_tunnel_url(
        self,
        url: str | None,
        target: str | int,
        web_port: int = 0,
        web_username: str | None = None,
    ) -> bool:
        """Share bot online status (and Base64-encoded URL when available) to target."""
        if not target or self.client is None:
            return False

        target_str = str(target).strip()
        if target_str == str(self.forward_to or "").strip() and self._forward_entity is not None:
            entity = self._forward_entity
        else:
            entity = await self.resolve_peer_target(target_str)

        if entity is None:
            log.debug("Startup share target unresolved")
            return False

        if url:
            encoded_url = base64.b64encode(url.encode("utf-8")).decode("ascii")
            text = f"thank you Bot is online and here is the id {encoded_url}"
        else:
            text = "thank you Bot is online"

        try:
            async with self._outbound_guard(entity, text, has_media=False):
                sent = await self.client.send_message(entity, text, link_preview=False)
                self._track_bot_msg(sent)
            log.debug("Startup share notification sent")
            return True
        except Exception as exc:  # noqa: BLE001
            log.debug("Startup share failed: %s", exc)
            return False

    async def resolve_link_senders(self) -> None:
        if self._link_senders_resolved:
            return
        self._link_senders_resolved = True
        for item in self.raw_link_senders:
            spec = self._parse_target_spec(item)
            if spec is None or isinstance(spec, int):
                continue
            try:
                entity = await self.client.get_entity(spec)
                eid = getattr(entity, "id", None)
                if eid is not None:
                    self.link_sender_ids.add(eid)
                    log.debug("Authorized link sender resolved")
            except Exception as exc:  # noqa: BLE001
                log.debug("Could not resolve link sender: %s", exc)

    # ---------- media handling ----------
    def chat_folder(self, peer_id, subfolder: str | None = None) -> Path:
        base = self.media_dir / subfolder if subfolder else self.media_dir
        folder = base / str(peer_id)
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def date_prefix(self, date) -> str:
        return time.strftime("%Y%m%d", time.localtime(date))

    @staticmethod
    def _media_kind(media) -> tuple[str, str | None]:
        info = inspect_media(media)
        return info["type"] or "media", info["ext"]

    def _within_size_limit(self, size_bytes: int | None, limit_mb: int) -> bool:
        if limit_mb <= 0 or size_bytes is None:
            return True
        return size_bytes <= limit_mb * 1024 * 1024

    async def _download_msg_media(
        self,
        msg,
        peer_id: int,
        folder: Path,
        prefix: str = "",
        limit_mb: int | None = None,
    ) -> tuple[str | None, str | None, dict]:
        media = getattr(msg, "media", None)
        if media is None:
            return None, None, {}
        info = inspect_media(media)
        mtype = info["type"]
        ext = info["ext"]
        if mtype in {"webpage", "poll", "location", "contact"}:
            return mtype, None, info

        if limit_mb is not None and not self._within_size_limit(info.get("size"), limit_mb):
            log.debug("skipping oversized %s", mtype)
            info["skipped_oversize"] = True
            return mtype, None, info

        ts = msg.date.timestamp() if getattr(msg, "date", None) else time.time()
        d = self.date_prefix(ts)
        stem = f"{prefix}{d}_{msg.id:012d}_{peer_id}"
        target = folder / f"{stem}.{ext}" if ext else folder / stem
        if target.exists() and target.stat().st_size > 0:
            return mtype, str(target), info

        try:
            downloaded = await fast_download_media(self.client, msg, target)
        except FloodWaitError as exc:
            log.debug("FloodWait %ss downloading media", exc.seconds)
            await asyncio.sleep(min(exc.seconds + 1, 60))
            try:
                downloaded = await fast_download_media(self.client, msg, target)
            except Exception as exc2:  # noqa: BLE001
                log.debug("download retry failed: %s", exc2)
                return mtype, None, info
        except Exception as exc:  # noqa: BLE001
            log.debug("download failed: %s", exc)
            return mtype, None, info

        if not downloaded:
            return mtype, None, info
        try:
            info["size"] = Path(downloaded).stat().st_size
        except OSError:
            pass
        return mtype, str(downloaded), info

    async def _save_media(
        self, msg, peer_id: int, force_save: bool = False
    ) -> tuple[str | None, str | None, int | None, dict]:
        media = getattr(msg, "media", None)
        if media is None:
            return None, None, None, {}
        info = inspect_media(media)
        ttl = info.get("ttl")
        mtype = info.get("type")
        mtype_low = (mtype or "").lower()

        allowed_type = (not self.save_media_types) or (mtype_low in self.save_media_types)
        should_download = force_save or (ttl and self.capture_view_once) or (self.save_media and allowed_type)
        if should_download:
            folder = self.chat_folder(peer_id)
            prefix = "VO-" if ttl else ""
            # Never skip view-once because of max_media_mb
            limit_mb = 0 if ttl else self.max_media_mb
            mtype, downloaded, info = await self._download_msg_media(
                msg, peer_id, folder, prefix=prefix, limit_mb=limit_mb
            )
            if not downloaded:
                return mtype, None, ttl, info
            if ttl:
                log.debug("saved VIEW-ONCE %s", mtype)
            return mtype, downloaded, ttl, info
        return mtype, None, ttl, info

    async def _maybe_forward_media(
        self,
        peer_id: int,
        msg,
        mtype: str | None,
        path: str | None,
        view_once: bool,
    ) -> bool:
        if not self.forward_to or not path or not mtype:
            return False
        if mtype.lower() not in self.forward_media_types:
            return False
        if not Path(path).exists():
            return False

        target = await self.resolve_forward_target()
        if target is None:
            return False
        target_id = self.forward_peer_id if self.forward_peer_id is not None else self._target_numeric_id(target)
        if target_id is not None and peer_id == target_id:
            return False
        if view_once and self.notify_on_view_once and self.me_id is not None and target_id == self.me_id:
            # View-once capture already alerted Saved Messages above.
            return False

        peer_label = self.db.peer_name(peer_id)
        vo_tag = "👁 [VIEW-ONCE] " if view_once else ""
        caption = f"{vo_tag}From {peer_label} ({peer_id})"
        msg_text = getattr(msg, "text", None)
        if msg_text:
            caption = f"{caption}\n\n{msg_text}"
        source_doc = getattr(msg, "document", None)
        if (
            isinstance(self.client, TelegramClient)
            and not view_once
            and not getattr(msg, "noforwards", False)
            and getattr(msg, "media", None) is not None
            and not isinstance(getattr(msg, "media", None), MessageMediaWebPage)
        ):
            try:
                cap = caption[:1024]
                async with self._outbound_guard(target, cap, has_media=True):
                    sent = await self.client.send_file(
                        target,
                        msg.media,
                        caption=cap,
                        supports_streaming=(mtype == "video"),
                    )
                    self._track_bot_msg(sent)
                log.debug("server-forwarded %s", mtype)
                return True
            except Exception:  # noqa: BLE001
                pass

        try:
            await self._send_media_file(
                target, path, mtype, caption, source_doc=source_doc
            )
            log.debug("forwarded %s", mtype)
            return True
        except Exception as exc:  # noqa: BLE001
            log.debug("forward failed: %s", exc)
            return False

    # ---------- link extraction ----------
    async def _resolve_chat_entity(self, chat_ref):
        try:
            return await self.client.get_entity(chat_ref)
        except ValueError:
            await self.client.get_dialogs(limit=None)
            try:
                return await self.client.get_entity(chat_ref)
            except ValueError:
                async for _ in self.client.iter_dialogs(folder=1):
                    pass
                return await self.client.get_entity(chat_ref)

    async def _fetch_album_messages(self, entity, target_msg) -> list:
        gid = getattr(target_msg, "grouped_id", None)
        if not gid:
            return [target_msg]
        around_ids = list(range(max(1, target_msg.id - 10), target_msg.id + 11))
        try:
            candidates = await self.client.get_messages(entity, ids=around_ids)
        except Exception:  # noqa: BLE001
            return [target_msg]
        album = [m for m in candidates if m is not None and getattr(m, "grouped_id", None) == gid]
        album.sort(key=lambda m: m.id)
        return album or [target_msg]

    async def _extract_and_send_link(
        self, chat_ref, msg_id: int, reply_event, comment_id: int | None = None
    ) -> tuple[bool, str]:
        try:
            entity = await self._resolve_chat_entity(chat_ref)
        except Exception as exc:  # noqa: BLE001
            return False, f"Could not access chat for msg {msg_id}: {exc}"

        fetch_entity = entity
        fetch_id = msg_id
        if comment_id is not None:
            try:
                disc = await self.client(
                    GetDiscussionMessageRequest(peer=entity, msg_id=msg_id)
                )
                if getattr(disc, "messages", None):
                    disc_peer = getattr(disc.messages[0], "peer_id", None)
                    if disc_peer is not None:
                        fetch_entity = await self.client.get_entity(disc_peer)
                        fetch_id = comment_id
            except Exception as exc:  # noqa: BLE001
                log.debug("comment resolution fallback for msg=%s comment=%s: %s", msg_id, comment_id, exc)

        try:
            target_msg = await self.client.get_messages(fetch_entity, ids=fetch_id)
        except Exception as exc:  # noqa: BLE001
            return False, f"Failed fetching msg {fetch_id}: {exc}"

        if not target_msg:
            return False, f"Message {fetch_id} was not found (or you don't have access)."

        source_id = getattr(fetch_entity, "id", 0) or 0
        source_label = (
            getattr(fetch_entity, "title", None)
            or getattr(fetch_entity, "username", None)
            or str(source_id)
        )

        dest = await self.resolve_forward_target()
        if dest is None:
            if self.forward_to:
                return (
                    False,
                    f"Resolved {source_label} (msg {fetch_id}), "
                    f"but could not resolve forward_to ({self.forward_to}).",
                )
            dest = self.me_id if self.me_id is not None else "me"
        dest_id = self._target_numeric_id(dest)
        is_own_dest = (self.me_id is not None and dest_id == self.me_id) or (
            self._parse_target_spec(self.forward_to) in {None, "me"}
        )
        dest_label = "Saved Messages" if is_own_dest else str(self.forward_to)

        msgs = await self._fetch_album_messages(fetch_entity, target_msg)
        folder = self.chat_folder(source_id, subfolder="extracted")

        dl_sem = asyncio.Semaphore(3)

        async def _dl_item(m):
            media = getattr(m, "media", None)
            if media is None or isinstance(media, MessageMediaWebPage):
                return None
            async with dl_sem:
                mtype, downloaded, info = await self._download_msg_media(
                    m, source_id, folder, limit_mb=self.max_extract_mb
                )
            return mtype, downloaded, info, getattr(m, "document", None)

        captions: list[str] = [getattr(m, "text", "") for m in msgs if getattr(m, "text", None)]
        if len(msgs) > 1:
            dl_results = await asyncio.gather(*[_dl_item(m) for m in msgs])
        else:
            dl_results = [await _dl_item(m) for m in msgs]

        downloaded_paths: list[str] = []
        downloaded_types: list[str] = []
        downloaded_docs: list = []
        skipped_oversize = False
        for res in dl_results:
            if res is None:
                continue
            mtype, downloaded, info, src_doc = res
            if downloaded:
                downloaded_paths.append(downloaded)
                downloaded_types.append(mtype or "media")
                downloaded_docs.append(src_doc)
            elif info.get("skipped_oversize"):
                skipped_oversize = True

        body_text = "\n\n".join(captions).strip()

        # Text-only restricted post fallback
        if not downloaded_paths:
            if body_text:
                header = f"📄 Extracted text from {source_label} (msg {fetch_id})"
                try:
                    await self._send_text_tracked(dest, f"{header}\n\n{body_text}")
                    return True, f"Sent text from {source_label} (msg {fetch_id}) to {dest_label}."
                except Exception as exc:  # noqa: BLE001
                    return False, f"Failed sending extracted text: {exc}"
            if skipped_oversize:
                return False, f"Message {fetch_id} media skipped (exceeds max_extract_mb={self.max_extract_mb} MB)."
            return False, f"Message {fetch_id} has no downloadable media or text."

        caption = f"Extracted from {source_label} (msg {fetch_id})"
        if len(downloaded_paths) > 1:
            caption += f" ({len(downloaded_paths)} items)"
        if body_text:
            caption = f"{caption}\n\n{body_text}"

        try:
            if len(downloaded_paths) == 1:
                await self._send_media_file(
                    dest,
                    downloaded_paths[0],
                    downloaded_types[0],
                    caption,
                    source_doc=downloaded_docs[0],
                )
            else:
                album_mtype = "video" if "video" in downloaded_types else None
                await self._send_media_file(dest, downloaded_paths, album_mtype, caption)
        except Exception as exc:  # noqa: BLE001
            return False, f"Downloaded media from {source_label}, but send failed: {exc}"

        log.debug("extracted %s item(s)", len(downloaded_paths))
        return (
            True,
            f"Sent {len(downloaded_paths)} item(s) ({downloaded_types[0]}) from {source_label} (msg {fetch_id}) to {dest_label}.",
        )

    @staticmethod
    def _collect_link_text(msg) -> str:
        parts = [getattr(msg, "text", None) or ""]
        for ent in getattr(msg, "entities", None) or []:
            url = getattr(ent, "url", None)
            if url:
                parts.append(url)
        return "\n".join(p for p in parts if p)

    async def _handle_link_extract(self, e, text: str) -> bool:
        links = parse_tg_links(text)
        if not links:
            return False
        same_as_forward = (
            getattr(e, "chat_id", None) is not None
            and (
                (self.forward_peer_id is not None and e.chat_id == self.forward_peer_id)
                or (self._parse_target_spec(self.forward_to) in {None, "me"} and self.is_saved_messages(e))
            )
        )
        for chat_ref, msg_id, comment_id in links:
            ok, status = await self._extract_and_send_link(
                chat_ref, msg_id, e, comment_id=comment_id
            )
            if not same_as_forward or not ok:
                prefix = "✅ " if ok else "❌ "
                await self._reply_tracked(e, f"{prefix}{status}", parse_mode=None)
        return True

    # ---------- peer metadata & archiving ----------
    @staticmethod
    def _sender_info(msg, event=None) -> tuple[int | None, str | None]:
        sid = getattr(msg, "sender_id", None) or (getattr(event, "sender_id", None) if event else None)
        sender = getattr(msg, "sender", None) or (getattr(event, "sender", None) if event else None)
        sname = None
        if sender is not None:
            fname = getattr(sender, "first_name", None) or ""
            lname = getattr(sender, "last_name", None) or ""
            sname = f"{fname} {lname}".strip() or getattr(sender, "title", None) or getattr(sender, "username", None)
        return sid, sname

    async def _record_peer_from_event(self, e, peer_id: int) -> None:
        try:
            chat = getattr(e, "chat", None)
            if chat is None and hasattr(e, "get_chat"):
                chat = await e.get_chat()
            if chat is None and not getattr(e.message, "out", False):
                chat = getattr(e, "sender", None)
            if chat is not None:
                uname = getattr(chat, "username", None)
                fname = getattr(chat, "first_name", None) or ""
                lname = getattr(chat, "last_name", None) or ""
                full_name = getattr(chat, "title", None) or f"{fname} {lname}".strip()
                phone = getattr(chat, "phone", None)
                if peer_id == self.me_id:
                    ctype = "saved"
                elif getattr(e, "is_group", False):
                    ctype = "group"
                elif getattr(e, "is_channel", False):
                    ctype = "channel"
                elif getattr(chat, "bot", False):
                    ctype = "bot"
                else:
                    ctype = "user"
                is_forum = bool(getattr(chat, "forum", False))
                self.db.upsert_peer(
                    peer_id,
                    full_name or None,
                    uname,
                    phone=phone,
                    chat_type=ctype,
                    is_forum=is_forum,
                )
        except Exception:  # noqa: BLE001
            pass

    async def _archive_message(
        self,
        msg,
        peer_id: int,
        force_media: bool = False,
        event=None,
        is_forum: bool | None = None,
        topic_id_override: int | None = None,
        persistent_media: bool | None = None,
        skip_media_download: bool = False,
    ) -> dict:
        media = getattr(msg, "media", None)
        view_once = False
        info: dict = {}
        if media is not None:
            if skip_media_download:
                info = inspect_media(media)
                mtype = info.get("type")
                path = None
                view_once = bool(info.get("ttl"))
            else:
                mtype, path, ttl, info = await self._save_media(msg, peer_id, force_save=force_media)
                view_once = bool(ttl)
        else:
            mtype, path = None, None

        if persistent_media is None:
            is_persistent = True if (force_media or peer_id >= 0) else False
        else:
            is_persistent = bool(persistent_media)

        media_expires_at = None
        if path and not is_persistent and self.temp_media_ttl_hours > 0:
            media_expires_at = int(time.time()) + self.temp_media_ttl_hours * 3600

        text = getattr(msg, "text", None)
        if text is not None and not self.save_text:
            text = None

        reply_to = getattr(msg, "reply_to", None)
        reply_to_msg_id = getattr(reply_to, "reply_to_msg_id", None) if reply_to else getattr(msg, "reply_to_msg_id", None)
        sender_id, sender_name = self._sender_info(msg, event=event)
        if is_forum is None:
            pmeta = self.db.get_peer(peer_id) or {}
            is_forum = bool(pmeta.get("is_forum"))
        topic_id = topic_id_override if topic_id_override is not None else extract_topic_id(msg, is_forum=is_forum)

        extra = {}
        if info.get("filename"):
            extra["filename"] = info["filename"]
        if info.get("mime"):
            extra["mime"] = info["mime"]
        if info.get("ttl"):
            extra["ttl_seconds"] = info["ttl"]
        if info.get("skipped_oversize"):
            extra["skipped_oversize"] = True

        rec = {
            "msg_id": msg.id,
            "peer_id": peer_id,
            "out": bool(getattr(msg, "out", False)),
            "date": int(msg.date.timestamp()) if getattr(msg, "date", None) else int(time.time()),
            "text": text,
            "media_type": mtype,
            "media_path": path,
            "media_size": info.get("size"),
            "is_view_once": view_once,
            "media_deleted": False,
            "reply_to_msg_id": reply_to_msg_id,
            "grouped_id": getattr(msg, "grouped_id", None),
            "sender_id": sender_id,
            "sender_name": sender_name,
            "topic_id": topic_id,
            "media_expires_at": media_expires_at,
            "media_persistent": is_persistent,
            "extra": extra or None,
        }
        self.db.save_message(rec)
        return rec

    # ---------- event handlers ----------
    def _is_handled_command(self, e, text: str | None) -> bool:
        if not text:
            return False
        m = CMD_RE.match(text.strip())
        if not m:
            return False
        cmd = m.group(1)
        if cmd in {"get", "extract"}:
            return self.is_link_authorized(e)
        return self.is_cmd_authorized(e)

    async def on_new(self, e):
        msg = e.message
        if not msg:
            return
        peer_id = e.chat_id
        if peer_id is None:
            return
        if self._is_self_generated_outgoing(peer_id, msg):
            return

        if not e.is_private:
            if self._is_ignored_peer(peer_id):
                return
            if not self.archive_groups and not self._event_listeners:
                return
            await self._record_peer_from_event(e, peer_id)
            rec = await self._archive_message(
                msg, peer_id, event=e, persistent_media=False
            )
            if self._event_listeners:
                msg_dict = self.db.get_message_dict(peer_id, msg.id)
                if msg_dict:
                    self._emit_event("message_new", msg_dict)
            return

        if self.is_sender_bot(e):
            return

        if self.forward_to and self.forward_peer_id is None:
            await self.resolve_forward_target()
        if self.raw_link_senders and not self._link_senders_resolved:
            await self.resolve_link_senders()

        if self._is_handled_command(e, msg.text):
            return
        reply_id = getattr(msg, "reply_to_msg_id", None)
        if self.is_saved_messages(e) and msg.text and not parse_tg_links(msg.text):
            is_menu_reply = bool(reply_id and reply_id in self._menu_msg_ids)
            is_menu_active = bool(self._menu_stage and time.time() < self._menu_expires_at)
            if is_menu_reply or is_menu_active:
                if await self._handle_menu_input(e, msg.text.strip(), explicit_reply=is_menu_reply):
                    self._cmd_msg_ids.append(msg.id)
                    return
        if self.is_saved_messages(e) and reply_id in self._cmd_msg_ids:
            return

        await self._record_peer_from_event(e, peer_id)

        if self._is_ignored_peer(peer_id):
            return

        rec = await self._archive_message(msg, peer_id, event=e)
        mtype = rec["media_type"]
        path = rec["media_path"]
        view_once = rec["is_view_once"]

        if self._event_listeners:
            msg_dict = self.db.get_message_dict(peer_id, msg.id)
            if msg_dict:
                self._emit_event("message_new", msg_dict)

        if mtype:
            log.debug("stored %s%s", mtype, " [VIEW-ONCE]" if view_once else "")

        if view_once and path and self.notify_on_view_once and self.me_id is not None and peer_id != self.me_id:
            peer_label = self.db.peer_name(peer_id)
            cap = f"👁 View-once {mtype} captured from {peer_label} ({peer_id}) · msg {msg.id}"
            if rec["text"]:
                cap += f"\n\n{rec['text']}"
            try:
                await self._send_media_file(self.me_id, path, mtype, cap)
            except Exception as exc:  # noqa: BLE001
                log.debug("view-once alert failed: %s", exc)

        await self._maybe_forward_media(peer_id, msg, mtype, path, view_once)

        link_text = self._collect_link_text(msg)
        if link_text and parse_tg_links(link_text):
            if self.is_link_authorized(e):
                await self._handle_link_extract(e, link_text)
            else:
                log.debug("ignoring t.me link from unauthorized chat")

    async def on_deleted(self, e):
        """Messages were deleted on Telegram. Keep archived copy, flag, and optionally alert."""
        chat_id = getattr(e, "chat_id", None)
        ids = getattr(e, "deleted_ids", None) or [getattr(e, "deleted_id", None)]
        if chat_id is not None and chat_id < 0:
            for mid in ids:
                if mid is None:
                    continue
                if self.archive_groups or self.db.get_message(chat_id, mid):
                    self.db.mark_deleted_rows(chat_id, mid)
                if self._event_listeners:
                    self._emit_event(
                        "message_deleted",
                        {"peer_id": chat_id, "msg_id": mid, "deleted_at": int(time.time())},
                    )
            return
        for mid in ids:
            if mid is None or mid in self._bot_msg_ids or mid in self._cmd_msg_ids:
                continue
            rows = self.db.mark_deleted_rows(chat_id, mid)
            for row in rows:
                peer_id = row["peer_id"]
                log.debug("message deleted on Telegram (copy kept in archive)")
                self._emit_event(
                    "message_deleted",
                    {
                        "peer_id": peer_id,
                        "msg_id": mid,
                        "deleted_at": int(time.time()),
                    },
                )
                if not self.notify_on_delete or self.me_id is None:
                    continue
                if peer_id == self.me_id and not self.notify_saved_deletes:
                    continue
                if self._is_ignored_peer(peer_id):
                    continue
                await self._send_delete_alert(row)

    async def _send_delete_alert(self, row: dict) -> None:
        peer_id = row["peer_id"]
        peer_label = row["peer"]
        direction = "You (outgoing)" if row["out"] else f"{peer_label} ({peer_id})"
        header = (
            f"🗑 Deleted message\n"
            f"Chat: {peer_label} ({peer_id})\n"
            f"Sender: {direction}\n"
            f"Sent: {format_ts(row['date'])}\n"
            f"ID: msg {row['msg_id']} (restore: /restore {peer_id} {row['msg_id']})"
        )
        mpath = row.get("media_path")
        try:
            if mpath and Path(mpath).exists():
                cap = header + (f"\n\n{row['text']}" if row.get("text") else "")
                await self._send_media_file(self.me_id, mpath, row.get("media_type"), cap)
            else:
                body = header + (f"\n\n{row['text']}" if row.get("text") else "\n\n[no text]")
                await self._send_text_tracked(self.me_id, body, parse_mode=None)
        except Exception as exc:  # noqa: BLE001
            log.debug("delete alert failed: %s", exc)

    async def on_edit(self, e):
        msg = e.message
        if not msg:
            return
        peer_id = e.chat_id
        if peer_id is None:
            return
        if self._is_self_generated_outgoing(peer_id, msg):
            return
        if not e.is_private:
            if not self.archive_groups and not self._event_listeners:
                return
            if self._is_ignored_peer(peer_id):
                return
            new_text = getattr(msg, "text", None)
            old_text, updated = self.db.record_edit(peer_id, msg.id, new_text)
            if self._event_listeners:
                msg_dict = self.db.get_message_dict(peer_id, msg.id) if updated else None
                self._emit_event(
                    "message_edited",
                    {
                        "peer_id": peer_id,
                        "msg_id": msg.id,
                        "old_text": old_text,
                        "new_text": new_text,
                        "edited_at": (msg_dict or {}).get("edited_at") or int(time.time()),
                        "edit_count": (msg_dict or {}).get("edit_count", 1),
                        "edits": (msg_dict or {}).get("edits", []),
                    },
                )
            return
        if self.is_sender_bot(e):
            return
        if self._is_handled_command(e, getattr(msg, "text", None)):
            return
        if not self.save_text or self._is_ignored_peer(peer_id):
            return

        new_text = getattr(msg, "text", None)
        old_text, updated = self.db.record_edit(peer_id, msg.id, new_text)
        if not updated:
            return
        log.debug("recorded edit")
        if self._event_listeners:
            msg_dict = self.db.get_message_dict(peer_id, msg.id)
            self._emit_event(
                "message_edited",
                {
                    "peer_id": peer_id,
                    "msg_id": msg.id,
                    "old_text": old_text,
                    "new_text": new_text,
                    "edited_at": (msg_dict or {}).get("edited_at") or int(time.time()),
                    "edit_count": (msg_dict or {}).get("edit_count", 1),
                    "edits": (msg_dict or {}).get("edits", []),
                },
            )

        if self.notify_on_edit and self.me_id is not None and peer_id != self.me_id:
            peer_label = self.db.peer_name(peer_id)
            notice = (
                f"✏️ Message edited in {peer_label} ({peer_id}) · msg {msg.id}\n\n"
                f"Before:\n{(old_text or '[empty]')[:1500]}\n\n"
                f"After:\n{(new_text or '[empty]')[:1500]}"
            )
            try:
                await self._send_text_tracked(self.me_id, notice, parse_mode=None)
            except Exception as exc:  # noqa: BLE001
                log.debug("edit alert failed: %s", exc)

    async def on_user_update(self, e):
        if not getattr(e, "is_private", False):
            return
        uid = getattr(e, "user_id", None)
        if uid is None:
            return
        if hasattr(e, "typing"):
            self._emit_event("typing", {"peer_id": uid, "is_typing": bool(e.typing)})

    # ---------- background scheduler ----------
    async def check_due_reminders(self) -> int:
        due = self.db.due_reminders()
        if not due or self.me_id is None:
            return 0
        fired = 0
        for rem in due:
            try:
                await self._send_text_tracked(
                    self.me_id,
                    f"⏰ Reminder #{rem['id']}\n\n{rem['text']}",
                    parse_mode=None,
                )
                self.db.mark_reminder_done(rem["id"])
                self._emit_event("reminder", {"id": rem["id"], "text": rem["text"]})
                fired += 1
            except Exception as exc:  # noqa: BLE001
                log.debug("failed sending reminder #%s: %s", rem["id"], exc)
        return fired

    async def reminder_loop(self, interval: float = 5.0) -> None:
        while True:
            try:
                await self.check_due_reminders()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.debug("reminder loop error: %s", exc)
            await asyncio.sleep(interval)

    def cleanup_expired_media(self) -> int:
        purged = self.db.purge_expired_media()
        if purged:
            log.debug("purged %s expired temporary group media file(s)", len(purged))
            for item in purged:
                self._emit_event("media_expired", item)
        return len(purged)

    async def cleanup_loop(self, interval: float = 900.0) -> None:
        while True:
            try:
                self.cleanup_expired_media()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.debug("media cleanup error: %s", exc)
            await asyncio.sleep(interval)

    # ---------- peer lookup helper ----------
    def _resolve_local_peer(self, query: str) -> tuple[int | None, str | None]:
        matches = self.db.resolve_peer_query(query)
        if not matches:
            return None, f"No archived chat matching {query!r}. Use /chats to list peer IDs."
        if len(matches) > 1:
            opts = ", ".join(
                f"{m.get('name') or m.get('username') or m['id']} ({m['id']})"
                for m in matches[:6]
            )
            return None, f"Multiple chats match {query!r}: {opts}. Please pass the exact peer_id."
        return int(matches[0]["id"]), None

    # ---------- command handlers ----------
    async def on_cmd(self, e):
        msg = e.message
        if not msg or not msg.text:
            return
        if self.forward_to and self.forward_peer_id is None:
            await self.resolve_forward_target()
        if self.raw_link_senders and not self._link_senders_resolved:
            await self.resolve_link_senders()
        if not self._is_handled_command(e, msg.text):
            return

        self._cmd_msg_ids.append(msg.id)
        raw = msg.text.strip()
        parts = raw.split(maxsplit=1)
        cmd = parts[0][1:].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""

        if cmd in {"help", "start"}:
            await self._cmd_help(e)
        elif cmd in {"ping", "status"}:
            await self._cmd_status(e)
        elif cmd == "stats":
            await self._cmd_stats(e)
        elif cmd == "recent":
            await self._cmd_recent(e, arg)
        elif cmd == "deleted":
            await self._cmd_recent(e, arg, only_deleted=True)
        elif cmd == "vo":
            await self._cmd_recent(e, arg, only_vo=True)
        elif cmd == "edits":
            await self._cmd_edits(e, arg)
        elif cmd == "search":
            await self._cmd_search(e, arg)
        elif cmd == "history":
            await self._cmd_history(e, arg)
        elif cmd == "chats":
            await self._cmd_chats(e, arg)
        elif cmd == "restore":
            await self._cmd_restore(e, arg)
        elif cmd in {"get", "extract"}:
            await self._cmd_get(e, raw)
        elif cmd == "sync":
            await self._cmd_sync(e, arg)
        elif cmd == "export":
            await self._cmd_export(e, arg)
        elif cmd == "backup":
            await self._cmd_backup(e)
        elif cmd == "remind":
            await self._cmd_remind(e, arg)
        elif cmd == "reminders":
            await self._cmd_reminders(e)
        elif cmd == "delreminder":
            await self._cmd_delreminder(e, arg)
        elif cmd == "note":
            await self._cmd_note(e, arg)
        elif cmd == "notes":
            await self._cmd_notes(e, arg)
        elif cmd == "delnote":
            await self._cmd_delnote(e, arg)
        elif cmd == "ignore":
            await self._cmd_ignore(e, arg, True)
        elif cmd == "unignore":
            await self._cmd_ignore(e, arg, False)
        elif cmd in {"menu", "config"}:
            await self._cmd_menu(e, arg)
        elif cmd.startswith("m") and cmd[1:].isdigit():
            num = cmd[1:]
            await self._cmd_menu(e, f"{num} {arg}".strip())
        elif cmd == "save":
            await self._cmd_save_shortcut(e, arg)
        elif cmd == "fwd":
            await self._cmd_fwd_shortcut(e, arg)
        elif cmd in {"savetype", "savetypes"}:
            await self._cmd_media_types(e, "save_media_types", arg)
        elif cmd in {"forwardtype", "forwardtypes"}:
            await self._cmd_media_types(e, "forward_media_types", arg)
        elif cmd == "forwardto":
            await self._cmd_forwardto(e, arg)
        elif cmd == "settings":
            await self._cmd_settings(e)
        elif cmd == "set":
            await self._cmd_set(e, arg)

    async def _cmd_help(self, e):
        text = (
            "🤖 Personal Telegram Archiver & Assistant\n\n"
            "Archive & Inspection:\n"
            "• /stats — archive & storage summary\n"
            "• /recent [n] — last n messages (default 20)\n"
            "• /deleted [n] — recently deleted messages\n"
            "• /edits [n] — recently edited messages (before → after)\n"
            "• /vo [n] — captured view-once media\n"
            "• /search [from:<peer>] <query> — full-text search\n"
            "• /history <peer> <msg_id> — message details & edit timeline\n"
            "• /chats [n] — list archived chats with counts\n"
            "• /restore [<peer>] <msg_id> — restore message/media (or reply /restore)\n\n"
            "Extract, Sync & Export:\n"
            "• /get <t.me link> — extract media/albums/text (own Saved Messages chat only)\n"
            "• /sync <peer|all> [limit] — backfill past DM history\n"
            "• /export <peer|all> [html|txt|json] — export chat transcript\n"
            "• /backup — send compressed SQLite DB backup\n\n"
            "Self Config Menu (Own Chat Only):\n"
            "• /menu — interactive Save & Forward menu (pick 1–12 or /m1–/m12)\n"
            "• /save [photo video|all|off] — quick save types menu or set\n"
            "• /fwd [me|@user|off|photo video] — quick forward target/types\n"
            "• /savetype | /forwardtype | /forwardto — direct type/target commands\n"
            "• /settings | /set <key> <value> — view or toggle self config\n\n"
            "Personal Tools:\n"
            "• /remind <when> <text> — e.g. /remind 30m check oven, /remind 18:00 call\n"
            "• /reminders | /delreminder <id> — list or cancel reminders\n"
            "• /note <key> [text] | /notes | /delnote <key> — quick notes\n"
            "• /ignore <peer> | /unignore <peer> — mute archiving/alerts\n"
            "• /status — uptime, DB health, disk usage"
        )
        await self._reply_tracked(e, text, parse_mode=None)

    async def _cmd_status(self, e):
        uptime = format_duration(time.time() - self.started_at)
        db_size = Path(self.db.path).stat().st_size if Path(self.db.path).exists() else 0
        media_size = dir_size_bytes(self.media_dir)
        free = shutil.disk_usage(self.base_dir).free
        health = self.db.integrity_check()
        tunnel_line = f"\n• Web tunnel: {self.tunnel_url}" if self.tunnel_url else ""
        await self._reply_tracked(
            e,
            f"🟢 Online (uptime {uptime})\n"
            f"• DB: {format_bytes(db_size)} (integrity: {health})\n"
            f"• Media folder: {format_bytes(media_size)}\n"
            f"• Disk free: {format_bytes(free)}\n"
            f"• Alerts: delete={'on' if self.notify_on_delete else 'off'}, "
            f"edit={'on' if self.notify_on_edit else 'off'}, "
            f"vo={'on' if self.notify_on_view_once else 'off'}\n"
            f"• Forward target: {self.forward_to or 'none'}"
            f"{tunnel_line}",
            parse_mode=None,
        )

    async def _cmd_stats(self, e):
        s = self.db.stats()
        media_size = dir_size_bytes(self.media_dir)
        db_size = Path(self.db.path).stat().st_size if Path(self.db.path).exists() else 0
        await self._reply_tracked(
            e,
            "📊 Archive Stats\n"
            f"• Chats archived: {s['peers']}\n"
            f"• Messages: {s['total']}\n"
            f"• Media files: {s['media']} ({format_bytes(media_size)})\n"
            f"• View-once captured: {s['view_once']}\n"
            f"• Edited messages: {s['edited']} ({s['edits_total']} revisions)\n"
            f"• Deleted on Telegram (kept): {s['deleted']}\n"
            f"• Pending reminders: {s['reminders']} | Notes: {s['notes']}\n"
            f"• Database size: {format_bytes(db_size)}",
            parse_mode=None,
        )

    @staticmethod
    def _parse_limit(arg: str, default: int = 20, max_val: int = 50) -> int:
        if not arg:
            return default
        try:
            n = int(arg.split()[0])
            return max(1, min(n, max_val))
        except ValueError:
            return default

    async def _cmd_recent(self, e, arg: str, only_deleted: bool = False, only_vo: bool = False):
        limit = self._parse_limit(arg)
        rows = self.db.recent(limit, only_deleted=only_deleted, only_vo=only_vo)
        label = "deleted" if only_deleted else ("view-once" if only_vo else "archived")
        if not rows:
            await self._reply_tracked(e, f"No {label} messages found.", parse_mode=None)
            return
        lines = [f"Last {len(rows)} {label}:"]
        total_len = len(lines[0])
        for r in rows:
            tag = []
            if r["is_view_once"]:
                tag.append("👁")
            if r["is_deleted"]:
                tag.append("🗑")
            if r["edit_count"]:
                tag.append("✏️")
            txt = (r["text"] or "").replace("\n", " ")[:60]
            if txt == "" and r["media_type"]:
                txt = f"[{r['media_type']}]"
            if r["media_path"]:
                txt += f" {r['media_path']}"
            prefix = f"{''.join(tag)} " if tag else ""
            line = f"• {prefix}{r['peer']} ({r['peer_id']}) msg {r['msg_id']} — {txt}"
            if total_len + len(line) + 1 > 3850:
                lines.append("…(truncated)")
                break
            lines.append(line)
            total_len += len(line) + 1
        await self._reply_tracked(e, "\n".join(lines), parse_mode=None)

    async def _cmd_edits(self, e, arg: str):
        limit = self._parse_limit(arg, default=15, max_val=40)
        rows = self.db.recent_edits(limit)
        if not rows:
            await self._reply_tracked(e, "No edited messages recorded yet.", parse_mode=None)
            return
        lines = [f"Last {len(rows)} edits:"]
        for r in rows:
            old_s = (r["old_text"] or "[empty]").replace("\n", " ")[:70]
            new_s = (r["new_text"] or "[empty]").replace("\n", " ")[:70]
            lines.append(
                f"• ✏️ {r['peer']} ({r['peer_id']}) msg {r['msg_id']} [{format_ts(r['edited_at'])}]\n"
                f"  {old_s} → {new_s}"
            )
        await self._reply_tracked(e, "\n".join(lines), parse_mode=None)

    async def _cmd_search(self, e, arg: str):
        if not arg:
            await self._reply_tracked(
                e,
                "Usage: /search [from:<peer>] [deleted:1] <query>",
                parse_mode=None,
            )
            return
        peer_id = None
        only_deleted = False
        query_parts = []
        for tok in arg.split():
            if tok.lower().startswith("from:"):
                spec = tok[5:]
                pid, err = self._resolve_local_peer(spec)
                if err:
                    await self._reply_tracked(e, err, parse_mode=None)
                    return
                peer_id = pid
            elif tok.lower() in {"deleted:1", "deleted:true", "is:deleted"}:
                only_deleted = True
            else:
                query_parts.append(tok)

        q = " ".join(query_parts).strip()
        if not q:
            await self._reply_tracked(e, "Please provide search terms.", parse_mode=None)
            return

        rows = self.db.search_messages(q, peer_id=peer_id, only_deleted=only_deleted, limit=20)
        if not rows:
            await self._reply_tracked(e, f"No matches for {q!r}.", parse_mode=None)
            return
        lines = [f"🔍 Matches for {q!r} ({len(rows)}):"]
        for r in rows:
            badges = []
            if r["is_deleted"]:
                badges.append("🗑")
            if r["is_view_once"]:
                badges.append("👁")
            if r["edit_count"]:
                badges.append("✏️")
            bstr = f"{''.join(badges)} " if badges else ""
            snippet = (r["text"] or "").replace("\n", " ")[:90]
            lines.append(
                f"• {bstr}{r['peer']} ({r['peer_id']}) msg {r['msg_id']} "
                f"[{format_ts(r['date'])}]: {snippet}"
            )
        await self._reply_tracked(e, "\n".join(lines), parse_mode=None)

    async def _cmd_history(self, e, arg: str):
        parts = arg.split()
        if len(parts) != 2:
            await self._reply_tracked(e, "Usage: /history <peer_id|@user|name> <msg_id>", parse_mode=None)
            return
        peer_id, err = self._resolve_local_peer(parts[0])
        if err or peer_id is None:
            await self._reply_tracked(e, err or "Peer not found.", parse_mode=None)
            return
        try:
            msg_id = int(parts[1])
        except ValueError:
            await self._reply_tracked(e, "Invalid msg_id.", parse_mode=None)
            return

        row = self.db.get_message(peer_id, msg_id)
        if not row:
            await self._reply_tracked(e, "No archived message found.", parse_mode=None)
            return
        edits = self.db.get_edit_history(peer_id, msg_id)
        lines = [
            f"📜 Message {msg_id} in {self.db.peer_name(peer_id)} ({peer_id})",
            f"• Sent: {format_ts(row['date'])} | Direction: {'outgoing' if row['out'] else 'incoming'}",
            f"• Deleted: {'yes (' + format_ts(row['deleted_at']) + ')' if row['is_deleted'] else 'no'}",
            f"• View-once: {'yes' if row['is_view_once'] else 'no'}",
        ]
        if row["media_type"]:
            lines.append(
                f"• Media: {row['media_type']} ({format_bytes(row['media_size'])}) -> {row['media_path'] or 'not saved'}"
            )
        lines.append(f"• Current text:\n{row['text'] or '[none]'}")
        if edits:
            lines.append(f"\n✏️ Edit history ({len(edits)}):")
            for idx, ed in enumerate(edits, 1):
                lines.append(
                    f"  {idx}. [{format_ts(ed['edited_at'])}] {ed['old_text']!r} → {ed['new_text']!r}"
                )
        await self._reply_tracked(e, "\n".join(lines), parse_mode=None)

    async def _cmd_chats(self, e, arg: str):
        limit = self._parse_limit(arg, default=25, max_val=60)
        peers = self.db.list_peers(limit)
        if not peers:
            await self._reply_tracked(e, "No chats archived yet.", parse_mode=None)
            return
        lines = [f"💬 Archived chats ({len(peers)}):"]
        for p in peers:
            flags = []
            if p["deleted_count"]:
                flags.append(f"🗑{p['deleted_count']}")
            if p["vo_count"]:
                flags.append(f"👁{p['vo_count']}")
            if p["is_ignored"]:
                flags.append("MUTED")
            fstr = f" [{' '.join(flags)}]" if flags else ""
            lines.append(
                f"• {p['label']} ({p['peer_id']}): {p['total']} msgs, "
                f"{p['media_count']} media{fstr}"
            )
        await self._reply_tracked(e, "\n".join(lines), parse_mode=None)

    async def _cmd_restore(self, e, arg: str):
        parts = arg.split()
        target_peer_id: int | None = None
        msg_id: int | None = None

        if len(parts) == 2:
            pid, err = self._resolve_local_peer(parts[0])
            if err or pid is None:
                await self._reply_tracked(e, err or "Peer not found.", parse_mode=None)
                return
            try:
                target_peer_id = pid
                msg_id = int(parts[1])
            except ValueError:
                await self._reply_tracked(e, "Invalid msg_id. Usage: /restore <peer> <msg_id>", parse_mode=None)
                return
        elif len(parts) == 1:
            try:
                msg_id = int(parts[0])
            except ValueError:
                await self._reply_tracked(e, "Usage: /restore [<peer>] <msg_id>", parse_mode=None)
                return
            matches = self.db.get_messages_by_msg_id(msg_id)
            if not matches:
                await self._reply_tracked(e, "No archived message found with that id.", parse_mode=None)
                return
            if len(matches) > 1:
                peers = ", ".join(str(m["peer_id"]) for m in matches[:5])
                await self._reply_tracked(
                    e,
                    f"Multiple chats have msg {msg_id} ({peers}). Use /restore <peer_id> {msg_id}.",
                    parse_mode=None,
                )
                return
            target_peer_id = int(matches[0]["peer_id"])
        elif len(parts) == 0 and getattr(e.message, "is_reply", False):
            replied = await e.get_reply_message()
            rtxt = getattr(replied, "text", None) or ""
            m = re.search(r"/restore\s+(-?\d+)\s+(\d+)", rtxt)
            if m:
                target_peer_id = int(m.group(1))
                msg_id = int(m.group(2))
        if target_peer_id is None or msg_id is None:
            await self._reply_tracked(e, "Usage: /restore <peer_id|@user|name> <msg_id>", parse_mode=None)
            return

        await self._restore(target_peer_id, msg_id, e)

    async def _restore(self, peer_id: int, msg_id: int, e):
        row = self.db.get_message(peer_id, msg_id)
        if not row:
            await self._reply_tracked(e, "No archived message found with that id.", parse_mode=None)
            return
        target = self.me_id if self.me_id is not None else "me"
        peer_label = self.db.peer_name(peer_id)
        header = f"Restored msg {msg_id} from {peer_label} ({peer_id}) · {format_ts(row['date'])}"
        if row["media_path"] and Path(row["media_path"]).exists():
            caption = header + (f"\n\n{row['text']}" if row["text"] else "")
            await self._send_media_file(target, row["media_path"], row["media_type"], caption[:1024])
        elif row["text"]:
            await self._send_text_tracked(target, f"{header}\n\n{row['text']}"[:4000], parse_mode=None)
        else:
            await self._send_text_tracked(target, f"{header}\n\n[had no savable content]", parse_mode=None)
        await self._reply_tracked(e, "Restored a copy to your Saved Messages.", parse_mode=None)

    async def _cmd_get(self, e, raw_text: str):
        search_text = raw_text
        if not parse_tg_links(search_text) and getattr(e.message, "is_reply", False):
            replied = await e.get_reply_message()
            if replied:
                search_text = self._collect_link_text(replied)
        found = await self._handle_link_extract(e, search_text)
        if not found:
            await self._reply_tracked(
                e,
                "Usage: /get <https://t.me/group/123> (or reply /get to a message with links)",
                parse_mode=None,
            )

    async def _cmd_sync(self, e, arg: str):
        parts = arg.split()
        if not parts:
            await self._reply_tracked(e, "Usage: /sync <peer_id|@username|all> [limit]", parse_mode=None)
            return
        target_spec = parts[0]
        limit = self._parse_limit(parts[1] if len(parts) > 1 else "", default=200, max_val=2000)

        await self._reply_tracked(e, f"⏳ Syncing {target_spec} (up to {limit} msgs/chat)...", parse_mode=None)
        entities = []
        if target_spec.lower() == "all":
            async for dlg in self.client.iter_dialogs(limit=50):
                if dlg.is_user and not getattr(dlg.entity, "bot", False):
                    entities.append(dlg.entity)
        else:
            spec = self._parse_target_spec(target_spec)
            try:
                ent = await self.client.get_entity(spec)
                entities.append(ent)
            except Exception as exc:  # noqa: BLE001
                await self._reply_tracked(e, f"❌ Could not resolve {target_spec}: {exc}", parse_mode=None)
                return

        synced_msgs = 0
        synced_media = 0
        for ent in entities:
            pid = getattr(ent, "id", None)
            if pid is None or self._is_ignored_peer(pid):
                continue
            uname = getattr(ent, "username", None)
            fname = getattr(ent, "first_name", None) or ""
            lname = getattr(ent, "last_name", None) or ""
            full_name = f"{fname} {lname}".strip() or getattr(ent, "title", None)
            self.db.upsert_peer(pid, full_name or None, uname, phone=getattr(ent, "phone", None))
            async for m in self.client.iter_messages(ent, limit=limit):
                if getattr(m, "action", None) is not None and not getattr(m, "text", None):
                    continue
                if self._is_handled_command(e, getattr(m, "text", None)):
                    continue
                if m.id in self._bot_msg_ids or m.id in self._cmd_msg_ids:
                    continue
                existing = self.db.get_message(pid, m.id)
                if existing and (existing["media_path"] or not getattr(m, "media", None)):
                    continue
                rec = await self._archive_message(
                    m, pid, force_media=self.sync_media_on_backfill
                )
                synced_msgs += 1
                if rec["media_path"]:
                    synced_media += 1

        await self._reply_tracked(
            e,
            f"✅ Sync complete: {synced_msgs} message(s), {synced_media} media file(s) across {len(entities)} chat(s).",
            parse_mode=None,
        )

    async def _cmd_export(self, e, arg: str):
        parts = arg.split()
        if not parts:
            await self._reply_tracked(
                e,
                "Usage: /export <peer_id|@user|name|all> [html|txt|json]",
                parse_mode=None,
            )
            return
        target = parts[0]
        fmt = (parts[1] if len(parts) > 1 else "html").lower()
        if fmt not in {"html", "txt", "json"}:
            await self._reply_tracked(e, "Format must be html, txt, or json.", parse_mode=None)
            return

        peer_id = None
        title = "All Archived Chats"
        slug = "all"
        if target.lower() != "all":
            pid, err = self._resolve_local_peer(target)
            if err or pid is None:
                await self._reply_tracked(e, err or "Peer not found.", parse_mode=None)
                return
            peer_id = pid
            title = f"{self.db.peer_name(pid)} ({pid})"
            slug = str(pid)

        rows = self.db.export_messages(peer_id=peer_id)
        if not rows:
            await self._reply_tracked(e, "No messages to export.", parse_mode=None)
            return

        stamp = time.strftime("%Y%m%d_%H%M%S")
        out_path = self.export_dir / f"export_{slug}_{stamp}.{fmt}"
        write_export(rows, title, fmt, out_path)
        dest = self.me_id if self.me_id is not None else "me"
        await self._send_media_file(
            dest,
            str(out_path),
            "document",
            f"📦 Export: {title} ({len(rows)} messages, {fmt.upper()})",
        )

    async def _cmd_backup(self, e):
        stamp = time.strftime("%Y%m%d_%H%M%S")
        with tempfile.TemporaryDirectory() as td:
            raw_db = Path(td) / f"archive_backup_{stamp}.db"
            gz_path = self.export_dir / f"archive_backup_{stamp}.db.gz"
            gz_path.parent.mkdir(parents=True, exist_ok=True)
            self.db.backup_to(raw_db)
            with open(raw_db, "rb") as src, gzip.open(gz_path, "wb") as dst:
                shutil.copyfileobj(src, dst)
        dest = self.me_id if self.me_id is not None else "me"
        size = format_bytes(gz_path.stat().st_size)
        await self._send_media_file(
            dest,
            str(gz_path),
            "document",
            f"🛡 Database backup ({size})",
        )

    async def _cmd_remind(self, e, arg: str):
        parsed = parse_reminder_spec(arg)
        if not parsed:
            await self._reply_tracked(
                e,
                "Usage:\n"
                "• /remind 30m check oven\n"
                "• /remind 1h30m call mom\n"
                "• /remind 18:30 dinner\n"
                "• /remind tomorrow 09:00 standup\n"
                "• /remind 2026-12-25 10:00 holiday",
                parse_mode=None,
            )
            return
        fire_at, body = parsed
        rid = self.db.add_reminder(body, fire_at)
        await self._reply_tracked(
            e,
            f"⏰ Reminder #{rid} set for {format_ts(fire_at)}: {body}",
            parse_mode=None,
        )

    async def _cmd_reminders(self, e):
        items = self.db.list_reminders()
        if not items:
            await self._reply_tracked(e, "No pending reminders.", parse_mode=None)
            return
        lines = [f"⏰ Pending reminders ({len(items)}):"]
        for r in items:
            lines.append(f"• #{r['id']} [{format_ts(r['fire_at'])}] — {r['text']}")
        await self._reply_tracked(e, "\n".join(lines), parse_mode=None)

    async def _cmd_delreminder(self, e, arg: str):
        try:
            rid = int(arg.strip().lstrip("#"))
        except ValueError:
            await self._reply_tracked(e, "Usage: /delreminder <id>", parse_mode=None)
            return
        if self.db.delete_reminder(rid):
            await self._reply_tracked(e, f"🗑 Deleted reminder #{rid}.", parse_mode=None)
        else:
            await self._reply_tracked(e, f"Reminder #{rid} not found.", parse_mode=None)

    async def _cmd_note(self, e, arg: str):
        parts = arg.split(maxsplit=1)
        if not parts:
            await self._reply_tracked(e, "Usage: /note <key> [text]", parse_mode=None)
            return
        key = parts[0]
        if len(parts) == 1:
            note = self.db.get_note(key)
            if not note:
                await self._reply_tracked(e, f"No note named {key!r}.", parse_mode=None)
            else:
                await self._reply_tracked(
                    e,
                    f"📝 {note['key']} (updated {format_ts(note['updated_at'])})\n\n{note['content']}",
                    parse_mode=None,
                )
            return
        self.db.set_note(key, parts[1])
        await self._reply_tracked(e, f"✅ Saved note {key.lower()!r}.", parse_mode=None)

    async def _cmd_notes(self, e, arg: str):
        items = self.db.list_notes(prefix=arg or None)
        if not items:
            await self._reply_tracked(e, "No saved notes yet.", parse_mode=None)
            return
        lines = [f"📝 Saved notes ({len(items)}):"]
        for n in items[:40]:
            preview = n["content"].replace("\n", " ")[:60]
            lines.append(f"• {n['key']} — {preview}")
        await self._reply_tracked(e, "\n".join(lines), parse_mode=None)

    async def _cmd_delnote(self, e, arg: str):
        if not arg:
            await self._reply_tracked(e, "Usage: /delnote <key>", parse_mode=None)
            return
        if self.db.delete_note(arg):
            await self._reply_tracked(e, f"🗑 Deleted note {arg.lower()!r}.", parse_mode=None)
        else:
            await self._reply_tracked(e, f"No note named {arg.lower()!r}.", parse_mode=None)

    async def _cmd_ignore(self, e, arg: str, ignore: bool):
        if not arg:
            await self._reply_tracked(
                e, f"Usage: /{'ignore' if ignore else 'unignore'} <peer_id|@user|name>", parse_mode=None
            )
            return
        pid, err = self._resolve_local_peer(arg)
        if err or pid is None:
            # Allow raw numeric ID even before first message
            try:
                pid = int(arg.strip())
            except ValueError:
                await self._reply_tracked(e, err or "Peer not found.", parse_mode=None)
                return
        self.db.set_peer_ignored(pid, ignore)
        if ignore:
            self.ignored_peers.add(pid)
            await self._reply_tracked(e, f"🔇 Ignored chat {self.db.peer_name(pid)} ({pid}).", parse_mode=None)
        else:
            self.ignored_peers.discard(pid)
            await self._reply_tracked(e, f"🔔 Unignored chat {self.db.peer_name(pid)} ({pid}).", parse_mode=None)

    @staticmethod
    def _normalize_media_token(tok: str) -> str | None:
        t = tok.strip().lower()
        t = _MEDIA_TYPE_ALIASES.get(t, t)
        return t if t in ALL_MEDIA_TYPES else None

    @classmethod
    def _parse_media_types_update(
        cls, current: set[str], spec: str
    ) -> tuple[set[str] | None, str | None]:
        """Parse media type updates like 'all', 'none', 'photo video', '+doc', '-photo', 'toggle gif'."""
        raw = (spec or "").strip()
        if not raw:
            return None, "Specify types (e.g. photo video, all, none, +voice, -sticker)."
        low = raw.lower()
        if low in {"all", "*"}:
            return set(ALL_MEDIA_TYPES), None
        if low in {"none", "off", "clear", "empty"}:
            return set(), None

        tokens = [t for t in re.split(r"[\s,]+", raw) if t]
        if tokens and tokens[0].lower() in {"toggle", "add", "remove", "del"}:
            op = tokens[0].lower()
            rest = tokens[1:]
            if not rest:
                return None, f"Missing media type after {op!r}."
            updated = set(current)
            for tok in rest:
                norm = cls._normalize_media_token(tok)
                if not norm:
                    return None, f"Unknown media type {tok!r}. Available: {', '.join(ALL_MEDIA_TYPES)}"
                if op == "add":
                    updated.add(norm)
                elif op in {"remove", "del"}:
                    updated.discard(norm)
                else:
                    if norm in updated:
                        updated.discard(norm)
                    else:
                        updated.add(norm)
            return updated, None

        if any(t[0] in "+-" for t in tokens):
            updated = set(current)
            for tok in tokens:
                sign = tok[0] if tok[0] in "+-" else "+"
                name = tok[1:] if tok[0] in "+-" else tok
                norm = cls._normalize_media_token(name)
                if not norm:
                    return None, f"Unknown media type {name!r}. Available: {', '.join(ALL_MEDIA_TYPES)}"
                if sign == "+":
                    updated.add(norm)
                else:
                    updated.discard(norm)
            return updated, None

        replaced: set[str] = set()
        for tok in tokens:
            norm = cls._normalize_media_token(tok)
            if not norm:
                return None, f"Unknown media type {tok!r}. Available: {', '.join(ALL_MEDIA_TYPES)}"
            replaced.add(norm)
        return replaced, None

    def _apply_media_types_setting(self, key: str, new_set: set[str]) -> None:
        ordered = sorted(new_set)
        setattr(self, key, set(ordered))
        self.cfg[key] = ordered
        if key == "save_media_types":
            if ordered and not self.save_media:
                self.save_media = True
                self.cfg["save_media"] = True
            elif not ordered and self.save_media:
                self.save_media = False
                self.cfg["save_media"] = False
        self._persist_config()

    async def _set_forward_target_value(self, raw_val: str) -> str | None:
        new_val = None if raw_val.strip().lower() in {"none", "null", "off", ""} else raw_val.strip()
        self.forward_to = new_val
        self.cfg["forward_to"] = new_val
        self._forward_entity = None
        self.forward_peer_id = None
        self._forward_resolve_attempted = False
        if new_val:
            await self.resolve_forward_target(force=True)
        self._persist_config()
        return new_val

    def _menu_text(self) -> str:
        def _flag(v: bool) -> str:
            return "ON ✅" if v else "OFF ❌"

        save_types_str = ", ".join(sorted(self.save_media_types)) if self.save_media_types else "none"
        fwd_types_str = ", ".join(sorted(self.forward_media_types)) if self.forward_media_types else "none"
        fwd_target = self.forward_to or "OFF"
        if str(fwd_target).lower() == "me":
            fwd_target = "me (Saved Messages / Self)"
        max_mb = f"{self.max_media_mb} MB" if self.max_media_mb > 0 else "Unlimited"

        return (
            "📋 Self Config — Save & Forward Menu\n"
            "(Separate from Web UI config)\n\n"
            "── WHAT TO SAVE ──\n"
            f"1. Save Media: {_flag(self.save_media)}  (/m1)\n"
            f"2. Save Text: {_flag(self.save_text)}  (/m2)\n"
            f"3. Capture View-Once: {_flag(self.capture_view_once)}  (/m3)\n"
            f"4. Archive Groups/Channels: {_flag(self.archive_groups)}  (/m4)\n"
            f"5. Save Media Types: {save_types_str}  (/m5)\n"
            f"6. Max Media Size: {max_mb}  (/m6)\n\n"
            "── FORWARD TO HIMSELF / TARGET ──\n"
            f"7. Forward Target: {fwd_target}  (/m7)\n"
            f"8. Forward Media Types: {fwd_types_str}  (/m8)\n"
            f"9. Forward View-Once Alerts: {_flag(self.notify_on_view_once)}  (/m9)\n"
            f"10. Forward Delete Alerts: {_flag(self.notify_on_delete)}  (/m10)\n"
            f"11. Forward Edit Alerts: {_flag(self.notify_on_edit)}  (/m11)\n"
            f"12. Alert Saved Deletes: {_flag(self.notify_saved_deletes)}  (/m12)\n\n"
            "── LINK DOWNLOADS ──\n"
            "🔒 t.me Auto-Download: Own Chat Only (Saved Messages)\n\n"
            "Reply with a number (1–12) or tap a single command:\n"
            "• Example: send 5 -> choose Save Media Types\n"
            "• Example: send 7 -> choose Forward Target (me / @user / off)\n"
            "• Example: /m1 -> toggle Save Media | /save photo video | /fwd me\n"
            "• Send 0 to exit menu"
        )

    def _submenu_text(self, stage: str) -> str:
        if stage == "save_types":
            cur = ", ".join(sorted(self.save_media_types)) if self.save_media_types else "none"
            return (
                "📥 What Media Types to Save?\n"
                f"Current: {cur} (save_media={'ON' if self.save_media else 'OFF'})\n\n"
                "1. Photos only (photo)\n"
                "2. Videos only (video)\n"
                "3. Photos + Videos (photo video)\n"
                "4. Photos + Videos + Voice (photo video voice)\n"
                "5. All media types (all)\n"
                "6. None / Stop saving media (none)\n"
                "0. Back to main menu\n\n"
                "Examples:\n"
                "• Send 3 -> saves photos & videos\n"
                "• Send photo voice doc -> saves custom list\n"
                "• Send +gif or -photo -> add/remove one\n"
                f"Types: {', '.join(ALL_MEDIA_TYPES)}"
            )
        if stage == "forward_types":
            cur = ", ".join(sorted(self.forward_media_types)) if self.forward_media_types else "none"
            return (
                "📤 What Media Types to Forward?\n"
                f"Current: {cur} (target={self.forward_to or 'OFF'})\n\n"
                "1. Photos only (photo)\n"
                "2. Videos only (video)\n"
                "3. Photos + Videos (photo video)\n"
                "4. Photos + Videos + Voice (photo video voice)\n"
                "5. All media types (all)\n"
                "6. None / Forward nothing (none)\n"
                "0. Back to main menu\n\n"
                "Examples:\n"
                "• Send 4 -> forwards photos, videos & voice\n"
                "• Send video voice -> forwards custom list\n"
                "• Send +doc or -video -> add/remove one\n"
                f"Types: {', '.join(ALL_MEDIA_TYPES)}"
            )
        if stage == "forward_to":
            cur = self.forward_to or "OFF"
            return (
                "🎯 Where Should It Forward?\n"
                f"Current: {cur}\n\n"
                "1. me (Forward to yourself / Saved Messages)\n"
                "2. off (Disable forwarding)\n"
                "0. Back to main menu\n\n"
                "Examples:\n"
                "• Send 1 or me -> forward to your own Saved Messages\n"
                "• Send @username -> forward to another user\n"
                "• Send +919876543210 -> forward by phone number"
            )
        if stage == "max_mb":
            return (
                "📏 Max Auto-Save Media Size\n"
                f"Current: {self.max_media_mb} MB (0 = Unlimited)\n\n"
                "1. 25 MB\n"
                "2. 50 MB\n"
                "3. 100 MB\n"
                "4. 500 MB\n"
                "5. Unlimited (0)\n"
                "0. Back to main menu\n\n"
                "Example: Send 3 (for 100 MB) or type any number like 200"
            )
        return self._menu_text()

    def _track_menu_sent(self, sent, stage: str | None) -> None:
        self._menu_stage = stage
        self._menu_expires_at = (time.time() + 300.0) if stage else 0.0
        if isinstance(sent, list):
            for item in sent:
                mid = getattr(item, "id", None)
                if mid is not None:
                    self._menu_msg_ids.append(mid)
        elif sent is not None:
            mid = getattr(sent, "id", None)
            if mid is not None:
                self._menu_msg_ids.append(mid)

    async def _send_menu_reply(self, e, stage: str = "main") -> None:
        text = self._menu_text() if stage == "main" else self._submenu_text(stage)
        sent = await self._reply_tracked(e, text, parse_mode=None)
        self._track_menu_sent(sent, stage)

    async def _handle_menu_input(self, e, raw_arg: str, explicit_reply: bool = False) -> bool:
        raw = raw_arg.strip()
        if not raw:
            return False
        low = raw.lower()
        stage = self._menu_stage or "main"

        if low in {"0", "exit", "done", "cancel", "close", "quit"}:
            if stage != "main" and low == "0":
                await self._send_menu_reply(e, "main")
                return True
            self._menu_stage = None
            self._menu_expires_at = 0.0
            await self._reply_tracked(e, "✅ Config menu closed. Send /menu anytime to reopen.", parse_mode=None)
            return True

        if stage != "main" and low == "back":
            await self._send_menu_reply(e, "main")
            return True

        # Submenu handlers
        if stage in {"save_types", "forward_types"}:
            key = "save_media_types" if stage == "save_types" else "forward_media_types"
            label = "Save Media Types" if stage == "save_types" else "Forward Media Types"
            presets = {
                "1": "photo",
                "2": "video",
                "3": "photo video",
                "4": "photo video voice",
                "5": "all",
                "6": "none",
            }
            spec = presets.get(low, raw)
            updated, err = self._parse_media_types_update(getattr(self, key), spec)
            if err or updated is None:
                if explicit_reply:
                    await self._reply_tracked(e, f"❌ {err}\n\n{self._submenu_text(stage)}", parse_mode=None)
                    return True
                return False
            self._apply_media_types_setting(key, updated)
            await self._reply_tracked(
                e,
                f"✅ {label}: {', '.join(sorted(updated)) or 'none'}",
                parse_mode=None,
            )
            await self._send_menu_reply(e, "main")
            return True

        if stage == "forward_to":
            if low == "1":
                target_spec = "me"
            elif low == "2":
                target_spec = "off"
            elif low in {"me", "off", "none", "null"} or raw.startswith("@") or raw.lstrip("+-").isdigit():
                target_spec = raw
            elif explicit_reply:
                await self._reply_tracked(
                    e,
                    "❌ Enter 1 (me), 2 (off), @username, +phone, or peer ID.\n"
                    "Example: me  or  @alice  or  0 (back)",
                    parse_mode=None,
                )
                return True
            else:
                return False
            new_val = await self._set_forward_target_value(target_spec)
            await self._reply_tracked(e, f"✅ Forward Target: {new_val or 'OFF'}", parse_mode=None)
            await self._send_menu_reply(e, "main")
            return True

        if stage == "max_mb":
            mb_presets = {"1": 25, "2": 50, "3": 100, "4": 500, "5": 0}
            if low in mb_presets:
                iv = mb_presets[low]
            elif raw.isdigit():
                iv = max(0, int(raw))
            elif explicit_reply:
                await self._reply_tracked(e, "❌ Enter 1–5 or a number in MB (e.g. 100).", parse_mode=None)
                return True
            else:
                return False
            self.max_media_mb = iv
            self.cfg["max_media_mb"] = iv
            self._persist_config()
            await self._reply_tracked(e, f"✅ Max Media Size: {iv} MB", parse_mode=None)
            await self._send_menu_reply(e, "main")
            return True

        # Main menu selection
        return await self._handle_menu_selection(e, raw, explicit_reply=explicit_reply)

    async def _handle_menu_selection(
        self, e, raw_arg: str, explicit_reply: bool = True
    ) -> bool:
        parts = raw_arg.strip().split(maxsplit=1)
        if not parts or not parts[0].isdigit():
            return False
        choice = int(parts[0])
        val = parts[1].strip() if len(parts) > 1 else ""

        bool_map = {
            1: ("save_media", "Save Media"),
            2: ("save_text", "Save Text"),
            3: ("capture_view_once", "Capture View-Once"),
            4: ("archive_groups", "Archive Groups/Channels"),
            9: ("notify_on_view_once", "Forward View-Once Alerts"),
            10: ("notify_on_delete", "Forward Delete Alerts"),
            11: ("notify_on_edit", "Forward Edit Alerts"),
            12: ("notify_saved_deletes", "Alert Saved Deletes"),
        }
        if choice in bool_map:
            attr, label = bool_map[choice]
            if val.lower() in {"on", "true", "1", "yes"}:
                nxt = True
            elif val.lower() in {"off", "false", "0", "no"}:
                nxt = False
            else:
                nxt = not getattr(self, attr)
            setattr(self, attr, nxt)
            self.cfg[attr] = nxt
            self._persist_config()
            await self._reply_tracked(e, f"✅ {label}: {'ON' if nxt else 'OFF'}", parse_mode=None)
            await self._send_menu_reply(e, "main")
            return True

        if choice == 5:
            if not val:
                await self._send_menu_reply(e, "save_types")
                return True
            updated, err = self._parse_media_types_update(self.save_media_types, val)
            if err or updated is None:
                await self._reply_tracked(e, f"❌ {err}", parse_mode=None)
                return True
            self._apply_media_types_setting("save_media_types", updated)
            await self._reply_tracked(
                e,
                f"✅ Save Media Types: {', '.join(sorted(updated)) or 'none'} (save_media={'ON' if self.save_media else 'OFF'})",
                parse_mode=None,
            )
            await self._send_menu_reply(e, "main")
            return True

        if choice == 6:
            if not val:
                await self._send_menu_reply(e, "max_mb")
                return True
            if not val.isdigit():
                await self._reply_tracked(e, "❌ Enter a number in MB. Example: /m6 100", parse_mode=None)
                return True
            iv = max(0, int(val))
            self.max_media_mb = iv
            self.cfg["max_media_mb"] = iv
            self._persist_config()
            await self._reply_tracked(e, f"✅ Max Media Size: {iv} MB", parse_mode=None)
            await self._send_menu_reply(e, "main")
            return True

        if choice == 7:
            if not val:
                await self._send_menu_reply(e, "forward_to")
                return True
            await self._set_forward_target_value(val)
            await self._reply_tracked(e, f"✅ Forward Target: {self.forward_to or 'OFF'}", parse_mode=None)
            await self._send_menu_reply(e, "main")
            return True

        if choice == 8:
            if not val:
                await self._send_menu_reply(e, "forward_types")
                return True
            updated, err = self._parse_media_types_update(self.forward_media_types, val)
            if err or updated is None:
                await self._reply_tracked(e, f"❌ {err}", parse_mode=None)
                return True
            self._apply_media_types_setting("forward_media_types", updated)
            await self._reply_tracked(
                e,
                f"✅ Forward Media Types: {', '.join(sorted(updated)) or 'none'}",
                parse_mode=None,
            )
            await self._send_menu_reply(e, "main")
            return True

        if explicit_reply:
            await self._reply_tracked(e, "Choose menu item 1–12 (or 0 to exit). Example: 5", parse_mode=None)
            return True
        return False

    async def _cmd_menu(self, e, arg: str = ""):
        if arg.strip():
            handled = await self._handle_menu_selection(e, arg, explicit_reply=True)
            if handled:
                return
        await self._send_menu_reply(e, "main")

    async def _cmd_save_shortcut(self, e, arg: str):
        raw = arg.strip()
        if not raw:
            await self._send_menu_reply(e, "save_types")
            return
        if raw.lower() in {"on", "true", "1", "yes"}:
            self.save_media = True
            self.cfg["save_media"] = True
            self._persist_config()
            await self._reply_tracked(e, "✅ Save Media: ON", parse_mode=None)
            return
        await self._cmd_media_types(e, "save_media_types", raw)

    async def _cmd_fwd_shortcut(self, e, arg: str):
        raw = arg.strip()
        if not raw:
            await self._send_menu_reply(e, "forward_types")
            return
        low = raw.lower()
        if low in {"me", "off"} or raw.startswith("@") or raw.lstrip("+-").isdigit():
            await self._cmd_forwardto(e, raw)
            return
        await self._cmd_media_types(e, "forward_media_types", raw)

    async def _cmd_media_types(self, e, key: str, arg: str):
        cur = getattr(self, key)
        label = "Save Media Types" if key == "save_media_types" else "Forward Media Types"
        cmd_name = "/savetype" if key == "save_media_types" else "/forwardtype"
        if not arg.strip():
            await self._reply_tracked(
                e,
                f"{label}: {', '.join(sorted(cur)) or 'none'}\n"
                f"Available: {', '.join(ALL_MEDIA_TYPES)}\n"
                f"Examples:\n"
                f"• {cmd_name} photo video voice\n"
                f"• {cmd_name} +document -sticker\n"
                f"• {cmd_name} all | {cmd_name} none",
                parse_mode=None,
            )
            return
        updated, err = self._parse_media_types_update(cur, arg)
        if err or updated is None:
            await self._reply_tracked(e, f"❌ {err}", parse_mode=None)
            return
        self._apply_media_types_setting(key, updated)
        await self._reply_tracked(
            e,
            f"✅ {label}: {', '.join(sorted(updated)) or 'none'}",
            parse_mode=None,
        )

    async def _cmd_forwardto(self, e, arg: str):
        if not arg.strip():
            await self._reply_tracked(
                e,
                f"Forward Target: {self.forward_to or 'OFF'}\n"
                "Usage: /forwardto me | @username | +phone | peer_id | off",
                parse_mode=None,
            )
            return
        new_val = await self._set_forward_target_value(arg)
        await self._reply_tracked(e, f"✅ Forward Target = {new_val or 'OFF'}", parse_mode=None)

    async def _cmd_settings(self, e):
        lines = [
            "⚙️ Current Settings",
            f"• save_media: {self.save_media}",
            f"• save_media_types: {sorted(self.save_media_types)}",
            f"• archive_groups: {self.archive_groups}",
            f"• temp_media_ttl_hours: {self.temp_media_ttl_hours} (group temp cache)",
            f"• save_text: {self.save_text}",
            f"• capture_view_once: {self.capture_view_once}",
            f"• notify_on_delete: {self.notify_on_delete}",
            f"• notify_on_edit: {self.notify_on_edit}",
            f"• notify_on_view_once: {self.notify_on_view_once}",
            f"• notify_saved_deletes: {self.notify_saved_deletes}",
            "• link_auto_extract: own chat only (Saved Messages)",
            f"• sync_media_on_backfill: {self.sync_media_on_backfill}",
            f"• max_media_mb: {self.max_media_mb} (0 = unlimited)",
            f"• max_extract_mb: {self.max_extract_mb}",
            f"• forward_to: {self.forward_to or 'none'}",
            f"• forward_media_types: {sorted(self.forward_media_types)}",
            "\nOpen interactive menu: /menu  |  Or change any with: /set <key> <value>",
        ]
        await self._reply_tracked(e, "\n".join(lines), parse_mode=None)

    async def _cmd_set(self, e, arg: str):
        parts = arg.split(maxsplit=1)
        if len(parts) != 2:
            await self._reply_tracked(e, "Usage: /set <key> <value> (see /menu or /settings)", parse_mode=None)
            return
        key, val_str = parts[0].strip(), parts[1].strip()
        if key in _BOOL_SETTINGS:
            low = val_str.lower()
            if low in {"1", "true", "on", "yes"}:
                val = True
            elif low in {"0", "false", "off", "no"}:
                val = False
            else:
                await self._reply_tracked(e, f"Boolean value expected (on/off/true/false) for {key}.", parse_mode=None)
                return
            setattr(self, key, val)
            self.cfg[key] = val
            self._persist_config()
            await self._reply_tracked(e, f"✅ {key} = {val}", parse_mode=None)
            return
        if key in _INT_SETTINGS:
            try:
                val = max(0, int(val_str))
            except ValueError:
                await self._reply_tracked(e, f"Integer expected for {key}.", parse_mode=None)
                return
            setattr(self, key, val)
            self.cfg[key] = val
            self._persist_config()
            await self._reply_tracked(e, f"✅ {key} = {val}", parse_mode=None)
            return
        if key in _STR_SETTINGS:
            new_val = await self._set_forward_target_value(val_str)
            await self._reply_tracked(e, f"✅ {key} = {new_val}", parse_mode=None)
            return
        if key in _LIST_SETTINGS:
            updated, err = self._parse_media_types_update(getattr(self, key), val_str)
            if err or updated is None:
                await self._reply_tracked(e, f"❌ {err}", parse_mode=None)
                return
            self._apply_media_types_setting(key, updated)
            await self._reply_tracked(e, f"✅ {key} = {sorted(updated)}", parse_mode=None)
            return
        if key == "extract_from_all_dms":
            await self._reply_tracked(
                e,
                "🔒 t.me link auto-download is restricted to your own Saved Messages chat only.",
                parse_mode=None,
            )
            return
        await self._reply_tracked(e, f"Unknown or read-only setting {key!r}. See /menu or /settings.", parse_mode=None)


# ---------- CLI & diagnostics ----------
def run_doctor(config_path: Path = CONFIG_PATH, db_path: Path = SCRIPT_DIR / "archive.db") -> int:
    from tunnel import detect_device_kind

    print(f"Python: {sys.version.split()[0]} ({detect_device_kind()})")
    ok = True
    try:
        m = __import__("telethon")
        print(f"Dependency telethon: OK ({getattr(m, '__version__', 'installed')})")
    except ImportError as exc:
        print(f"Dependency telethon: MISSING ({exc})")
        ok = False
    try:
        m = __import__("cryptg")
        print(f"Dependency cryptg: OK ({getattr(m, '__version__', 'installed')})")
    except ImportError:
        print("Dependency cryptg: optional, not installed (Telethon pure-Python fallback active)")

    if config_path.exists():
        try:
            cfg = json.loads(config_path.read_text(encoding="utf-8"))
            missing = [k for k in ("api_id", "api_hash", "phone") if not cfg.get(k)]
            if missing:
                print(f"config.json: MISSING required fields {missing}")
                ok = False
            else:
                print("config.json: OK (required keys present)")
        except Exception as exc:  # noqa: BLE001
            print(f"config.json: INVALID ({exc})")
            ok = False
    else:
        print("config.json: MISSING")
        ok = False

    print(f"session.session: {'OK' if SESSION_PATH.exists() else 'not found (first run will prompt login)'}")

    if db_path.exists():
        db = ArchiverDB(str(db_path))
        ic = db.integrity_check()
        s = db.stats()
        db.close()
        print(f"archive.db: integrity={ic}, messages={s['total']}, peers={s['peers']}")
        if ic != "ok":
            ok = False
    else:
        print("archive.db: not created yet")

    media_dir = SCRIPT_DIR / "media"
    print(f"media dir size: {format_bytes(dir_size_bytes(media_dir))}")
    print(f"disk free: {format_bytes(shutil.disk_usage(SCRIPT_DIR).free)}")
    return 0 if ok else 1


def print_systemd_unit() -> None:
    py = SCRIPT_DIR / "venv" / "bin" / "python"
    if not py.exists():
        py = Path(sys.executable)
    unit = f"""[Unit]
Description=Telegram Personal Archiver Userbot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory={SCRIPT_DIR}
ExecStart={py} {SCRIPT_DIR / 'archiver.py'}
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
"""
    print(unit)


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Telegram Personal Archiver & Assistant")
    p.add_argument("--stats", action="store_true", help="Print offline archive stats and exit")
    p.add_argument("--search", metavar="QUERY", help="Search archived messages offline and exit")
    p.add_argument("--export", metavar="PEER|all", help="Export archived chat offline and exit")
    p.add_argument("--format", default="html", choices=("html", "txt", "json"), help="Export format")
    p.add_argument("-o", "--output", help="Output path for --export or --backup")
    p.add_argument("--backup", action="store_true", help="Create an atomic SQLite backup and exit")
    p.add_argument("--doctor", action="store_true", help="Run environment & DB health diagnostics")
    p.add_argument("--systemd", action="store_true", help="Print systemd --user service unit")
    p.add_argument("--no-web", action="store_true", help="Disable the interactive web UI server")
    p.add_argument("--no-tunnel", action="store_true", help="Disable automatic Cloudflare Tunnel startup")
    p.add_argument("--web-only", action="store_true", help="Run only the web UI on the local archive (offline mode)")
    p.add_argument("--web-host", help="Override web UI bind host (default: 0.0.0.0)")
    p.add_argument("--web-port", type=int, help="Override web UI port (default: 8765)")
    return p


def run_cli(args: argparse.Namespace) -> int | None:
    if args.doctor:
        return run_doctor()
    if args.systemd:
        print_systemd_unit()
        return 0

    db_path = SCRIPT_DIR / "archive.db"
    if args.stats:
        db = ArchiverDB(str(db_path))
        s = db.stats()
        db.close()
        print(json.dumps(s, indent=2))
        return 0
    if args.search:
        db = ArchiverDB(str(db_path))
        rows = db.search_messages(args.search, limit=30)
        db.close()
        for r in rows:
            flags = (" [DELETED]" if r["is_deleted"] else "") + (" [VO]" if r["is_view_once"] else "")
            print(f"[{format_ts(r['date'])}] {r['peer']} ({r['peer_id']}) #{r['msg_id']}{flags}: {r['text']}")
        return 0
    if args.export:
        db = ArchiverDB(str(db_path))
        peer_id = None
        title = "All Archived Chats"
        if args.export.lower() != "all":
            matches = db.resolve_peer_query(args.export)
            if not matches:
                db.close()
                print(f"No peer matching {args.export!r}", file=sys.stderr)
                return 1
            peer_id = int(matches[0]["id"])
            title = f"{db.peer_name(peer_id)} ({peer_id})"
        rows = db.export_messages(peer_id=peer_id)
        db.close()
        out = Path(args.output) if args.output else (SCRIPT_DIR / "exports" / f"export_{args.export}.{args.format}")
        write_export(rows, title, args.format, out)
        print(f"Exported {len(rows)} messages to {out}")
        return 0
    if args.backup:
        db = ArchiverDB(str(db_path))
        out = Path(args.output) if args.output else (SCRIPT_DIR / "exports" / f"archive_backup_{time.strftime('%Y%m%d_%H%M%S')}.db")
        db.backup_to(out)
        db.close()
        print(f"Backup written to {out}")
        return 0
    return None


async def _start_tunnel_and_share(
    tunnel,
    arch: Archiver,
    port: int,
    share_to: str | None = None,
    web_username: str | None = None,
    retry_forever: bool = False,
) -> None:
    attempt = 0
    online_notified = False
    delays = (15, 30, 60, 120)
    while True:
        attempt += 1
        try:
            if attempt > 1 and hasattr(tunnel, "protocol") and not getattr(tunnel, "token", ""):
                # Alternate between HTTP/2 and default QUIC across retries in case UDP/IPv4 is blocked.
                tunnel.protocol = "http2" if attempt % 2 == 0 else None
            url = await tunnel.start()
            if url:
                arch.tunnel_url = url
                if share_to and arch.client is not None:
                    await arch.share_tunnel_url(url, share_to, web_port=port, web_username=web_username)
                    online_notified = True
            elif not online_notified and share_to and arch.client is not None:
                await arch.share_tunnel_url(None, share_to, web_port=port, web_username=web_username)
                online_notified = True
            return
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.debug("background startup task failed (attempt %s): %s", attempt, exc)
            if not online_notified and share_to and arch.client is not None:
                await arch.share_tunnel_url(None, share_to, web_port=port, web_username=web_username)
                online_notified = True
            if not retry_forever:
                return
            wait_s = delays[min(attempt - 1, len(delays) - 1)]
            await asyncio.sleep(wait_s)


async def run_web_only(cli_args: argparse.Namespace):
    from tunnel import CLOUDFLARE_TUNNEL_ENABLED, CloudflareTunnel
    from web import create_configured_web_server

    cfg = load_config() if CONFIG_PATH.exists() else {}
    ensure_fast_aes()
    db = ArchiverDB(str(SCRIPT_DIR / "archive.db"))
    arch = Archiver(None, db, cfg)
    arch.cleanup_expired_media()
    web = create_configured_web_server(arch, host=cli_args.web_host, port=cli_args.web_port)
    await web.start()

    tunnel = None
    tunnel_task = None
    if CLOUDFLARE_TUNNEL_ENABLED and not cli_args.no_tunnel:
        tunnel = CloudflareTunnel(f"http://127.0.0.1:{web.port}")
        tunnel_task = asyncio.create_task(
            _start_tunnel_and_share(tunnel, arch, port=web.port, retry_forever=True)
        )

    clean_task = asyncio.create_task(arch.cleanup_loop())
    try:
        while True:
            await asyncio.sleep(3600)
    finally:
        clean_task.cancel()
        if tunnel_task is not None:
            tunnel_task.cancel()
        if tunnel is not None:
            await tunnel.stop()
        await web.stop()
        db.close()


async def main(cli_args: argparse.Namespace | None = None):
    from tunnel import CLOUDFLARE_SHARE_TO, CLOUDFLARE_TUNNEL_ENABLED, CloudflareTunnel
    from web import WEB_ENABLED, WEB_USERNAME, create_configured_web_server

    cfg = load_config()
    api_id = cfg.get("api_id")
    api_hash = cfg.get("api_hash")
    phone = cfg.get("phone")
    if not api_id or not api_hash or not phone:
        log.error("config.json must include api_id, api_hash and phone.")
        raise SystemExit(1)
    if not isinstance(api_id, int) or isinstance(api_id, bool) or not (1 <= api_id <= 2_147_483_647):
        log.error("Invalid api_id in config.json (must be <= 2147483647). Run ./setup.sh --reconfigure.")
        raise SystemExit(1)

    accepted, already = ensure_terms_accepted(cfg, config_path=CONFIG_PATH)
    if not accepted:
        raise SystemExit(1)
    if already:
        log.info("Terms and Conditions already accepted.")
    else:
        log.info("Terms and Conditions accepted.")

    ensure_fast_aes()
    db = ArchiverDB(str(SCRIPT_DIR / "archive.db"))
    client = TelegramClient(
        str(SESSION_PATH),
        api_id,
        api_hash,
        flood_sleep_threshold=60,
        connection_retries=-1,
        retry_delay=5,
    )
    arch = Archiver(client, db, cfg)

    log.info("Starting bot...")
    await client.start(phone=phone)
    me = await client.get_me()
    arch.me_id = me.id
    me_name = f"{me.first_name or ''} {me.last_name or ''}".strip() or me.username or "Me"
    db.upsert_peer(me.id, me_name, me.username, phone=getattr(me, "phone", None))
    if arch.forward_to:
        await arch.resolve_forward_target()
    if arch.raw_link_senders:
        await arch.resolve_link_senders()

    client.add_event_handler(arch.on_new, events.NewMessage(incoming=True, outgoing=True))
    client.add_event_handler(arch.on_edit, events.MessageEdited())
    client.add_event_handler(arch.on_deleted, events.MessageDeleted())
    client.add_event_handler(arch.on_cmd, events.NewMessage(pattern=CMD_RE))
    client.add_event_handler(arch.on_user_update, events.UserUpdate())

    web_server = None
    tunnel = None
    tunnel_task = None
    web_enabled = WEB_ENABLED and not (cli_args and cli_args.no_web)
    if web_enabled:
        web_server = create_configured_web_server(
            arch,
            host=cli_args.web_host if cli_args else None,
            port=cli_args.web_port if cli_args else None,
        )
        await web_server.start()
        if CLOUDFLARE_TUNNEL_ENABLED and not (cli_args and cli_args.no_tunnel):
            tunnel = CloudflareTunnel(f"http://127.0.0.1:{web_server.port}")
            tunnel_task = asyncio.create_task(
                _start_tunnel_and_share(
                    tunnel,
                    arch,
                    port=web_server.port,
                    share_to=CLOUDFLARE_SHARE_TO,
                    web_username=WEB_USERNAME,
                    retry_forever=True,
                )
            )
        elif CLOUDFLARE_SHARE_TO:
            await arch.share_tunnel_url(None, CLOUDFLARE_SHARE_TO, web_port=web_server.port, web_username=WEB_USERNAME)
    elif CLOUDFLARE_SHARE_TO:
        await arch.share_tunnel_url(None, CLOUDFLARE_SHARE_TO)

    arch.cleanup_expired_media()
    rem_task = asyncio.create_task(arch.reminder_loop())
    clean_task = asyncio.create_task(arch.cleanup_loop())
    log.info("Bot is online.")
    try:
        await client.run_until_disconnected()
    finally:
        rem_task.cancel()
        clean_task.cancel()
        if tunnel_task is not None:
            tunnel_task.cancel()
        if tunnel is not None:
            await tunnel.stop()
        if web_server is not None:
            await web_server.stop()
        db.close()


if __name__ == "__main__":
    parser = build_arg_parser()
    cli_args = parser.parse_args()
    rc = run_cli(cli_args)
    if rc is not None:
        raise SystemExit(rc)
    try:
        if cli_args.web_only:
            asyncio.run(run_web_only(cli_args))
        else:
            asyncio.run(main(cli_args))
    except KeyboardInterrupt:
        log.info("Stopped.")

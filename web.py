"""Zero-dependency asyncio HTTP + SSE web server for the Telegram Personal Archiver."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import email.parser
import email.policy
import hmac
from http import HTTPStatus
import json
import logging
import mimetypes
import os
from pathlib import Path
import secrets
import tempfile
import time
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from telethon.tl.functions.messages import GetForumTopicsRequest
from telethon.tl.types import Channel, Chat, UserStatusOnline, UserStatusRecently
from telethon.utils import get_peer_id

from device import collect_device_info
from exporter import export_html, export_json, export_txt
from files import (
    FileManagerError,
    build_zip_file,
    create_folder,
    get_setup_state,
    list_directory,
    read_text_file,
    rename_entry,
    resolve_file_for_read,
    run_termux_storage_setup,
    save_text_file,
    save_uploaded_files,
    transfer_entry,
    update_setup_config,
    delete_entry as fm_delete_entry,
)
from utils import format_bytes, parse_reminder_spec, parse_tg_links, verify_password

log = logging.getLogger("archiver.web")

STATIC_DIR = Path(__file__).resolve().parent / "static"
MAX_HEADER_BYTES = 64 * 1024
MAX_BODY_BYTES = 64 * 1024 * 1024  # 64 MB upload cap

# Hardcoded web server connection & authentication configuration
WEB_ENABLED = True
WEB_HOST = "0.0.0.0"
WEB_PORT = 8765
WEB_USERNAME = "abhilash"
WEB_PASSWORD_HASH = (
    "pbkdf2_sha256$200000$869924abaa1ad129c508cf9a7ff6c669$"
    "1848ea8f17f4713dd61b90ac43d9981c6a84519e26974d1838b10323c7fbd7e5"
)
WEB_TOKEN = ""

# Ensure common Telegram media extensions resolve properly
mimetypes.add_type("video/mp4", ".mp4")
mimetypes.add_type("audio/ogg", ".ogg")
mimetypes.add_type("image/webp", ".webp")
mimetypes.add_type("video/webm", ".webm")
mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("text/css", ".css")


@dataclass
class HttpRequest:
    method: str
    path: str
    query: dict[str, list[str]]
    headers: dict[str, str]
    body: bytes

    def q(self, key: str, default: str = "") -> str:
        vals = self.query.get(key)
        return vals[0] if vals else default

    def json_body(self) -> dict[str, Any]:
        if not self.body:
            return {}
        return json.loads(self.body.decode("utf-8"))


class WebServer:
    def __init__(
        self,
        archiver,
        host: str = WEB_HOST,
        port: int = WEB_PORT,
        token: str | None = None,
        username: str | None = None,
        password: str | None = None,
        static_dir: Path | None = None,
    ):
        self.arch = archiver
        self.host = host
        self.port = int(port)
        self.token = (token or "").strip() or None
        self.username = (username or "").strip() or None
        self.password_secret = (password or "").strip() or None
        self.static_dir = (static_dir or STATIC_DIR).resolve()
        self.server: asyncio.AbstractServer | None = None
        self._sse_queues: set[asyncio.Queue] = set()
        self._dialog_cache: dict[int, dict] = {}
        self._dialog_cache_at: float = 0.0
        self._avatar_missing: set[int] = set()
        self._sessions: dict[str, float] = {}
        self._failed_logins: dict[str, list[float]] = {}
        self._peer_status_cache: dict[int, tuple[float, str | None]] = {}
        self._sync_recent_at: dict[tuple[int, int | None], float] = {}
        self._media_inflight: set[tuple[int, int]] = set()
        self._media_sem = asyncio.Semaphore(4)
        self._active_view_key: tuple[int, int | None] | None = None
        self._bg_tasks: set[asyncio.Task] = set()
        self._web_cfg = self._load_web_config()

    @staticmethod
    def _default_web_config() -> dict[str, Any]:
        return {
            "auto_download_media": True,
            "web_media_types": ["photo", "video"],
            "max_web_media_mb": 50,
            "auto_sync_on_open": True,
            "show_deleted_badges": True,
            "show_edit_badges": True,
            "live_toasts": True,
            "notify_on_delete": True,
            "notify_on_edit": True,
            "notify_on_view_once": True,
            "default_chat_filter": "all",
            "theme": "ocean",
            "temp_media_ttl_hours": 24,
        }

    def _load_web_config(self) -> dict[str, Any]:
        base = self._default_web_config()
        raw = self.arch.cfg.get("web_config")
        if isinstance(raw, dict):
            for k in base:
                if k in raw:
                    base[k] = raw[k]
        valid_types = {"photo", "video", "video_note", "voice", "audio", "gif", "sticker", "document"}
        base["web_media_types"] = sorted(
            {str(x).strip().lower() for x in (base.get("web_media_types") or []) if str(x).strip().lower() in valid_types}
        )
        base["max_web_media_mb"] = max(0, int(base.get("max_web_media_mb") or 0))
        base["temp_media_ttl_hours"] = max(0, int(base.get("temp_media_ttl_hours") or 24))
        if base.get("default_chat_filter") not in {"all", "user", "group", "channel"}:
            base["default_chat_filter"] = "all"
        if base.get("theme") not in {"ocean", "midnight", "emerald", "rose"}:
            base["theme"] = "ocean"
        return base

    @property
    def auth_enabled(self) -> bool:
        return bool(self.token or (self.username and self.password_secret))

    @property
    def auth_mode(self) -> str:
        if self.username and self.password_secret:
            return "credentials"
        if self.token:
            return "token"
        return "none"

    # ---------- lifecycle ----------
    async def start(self) -> None:
        self.arch.add_event_listener(self.broadcast)
        self.server = await asyncio.start_server(
            self._handle_conn, self.host, self.port
        )
        log.debug("HTTP listener started")

    async def stop(self) -> None:
        self.arch.remove_event_listener(self.broadcast)
        for t in list(self._bg_tasks):
            t.cancel()
        self._bg_tasks.clear()
        for q in list(self._sse_queues):
            try:
                q.put_nowait(None)
            except asyncio.QueueFull:
                pass
        self._sse_queues.clear()
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
            self.server = None

    def broadcast(self, event_type: str, payload: dict) -> None:
        # Keep cached dialog unread/last-message state fresh
        if event_type == "message_new":
            pid = payload.get("peer_id")
            if pid is not None:
                entry = self._dialog_cache.get(pid)
                if entry is not None:
                    entry["last_date"] = payload.get("date") or int(time.time())
                    entry["last_text"] = payload.get("text")
                    entry["last_media_type"] = payload.get("media_type")
                    entry["last_out"] = payload.get("out")
                    entry["last_sender_name"] = payload.get("sender_name")
                    if not payload.get("out") and pid != self.arch.me_id:
                        entry["unread_count"] = int(entry.get("unread_count") or 0) + 1
        elif event_type == "chat_read":
            pid = payload.get("peer_id")
            if pid in self._dialog_cache:
                self._dialog_cache[pid]["unread_count"] = 0

        dead = []
        msg = (event_type, payload)
        for q in self._sse_queues:
            try:
                q.put_nowait(msg)
            except asyncio.QueueFull:
                dead.append(q)
        for q in dead:
            self._sse_queues.discard(q)

    # ---------- HTTP framing ----------
    async def _read_request(self, reader: asyncio.StreamReader) -> HttpRequest | None:
        raw_head = await reader.readuntil(b"\r\n\r\n")
        if len(raw_head) > MAX_HEADER_BYTES:
            raise ValueError("Headers too large")
        head_text = raw_head[:-4].decode("latin-1")
        lines = head_text.split("\r\n")
        if not lines or not lines[0]:
            return None
        parts = lines[0].split(" ", 2)
        if len(parts) != 3:
            raise ValueError("Malformed request line")
        method, raw_target, _ = parts
        headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()

        clen = int(headers.get("content-length") or 0)
        if clen < 0 or clen > MAX_BODY_BYTES:
            raise OverflowError("Payload too large")
        body = await reader.readexactly(clen) if clen > 0 else b""
        parsed = urlparse(raw_target)
        return HttpRequest(
            method=method.upper(),
            path=unquote(parsed.path),
            query=parse_qs(parsed.query, keep_blank_values=True),
            headers=headers,
            body=body,
        )

    @staticmethod
    def _cookie_get(headers: dict[str, str], name: str) -> str | None:
        raw = headers.get("cookie", "")
        for part in raw.split(";"):
            if "=" in part:
                k, v = part.strip().split("=", 1)
                if k == name:
                    return v
        return None

    def _is_authorized(self, req: HttpRequest) -> tuple[bool, bool]:
        """Return (is_ok, set_cookie_needed)."""
        if not self.auth_enabled:
            return True, False
        sid = self._cookie_get(req.headers, "tg_web_session")
        if sid:
            exp = self._sessions.get(sid)
            if exp is not None:
                if exp > time.time():
                    return True, False
                self._sessions.pop(sid, None)
        if self.token:
            auth = req.headers.get("authorization", "")
            if auth.lower().startswith("bearer ") and hmac.compare_digest(auth[7:].strip(), self.token):
                return True, False
            if hmac.compare_digest(req.q("token"), self.token):
                return True, True
            cookie_tok = self._cookie_get(req.headers, "tg_web_token") or ""
            if cookie_tok and hmac.compare_digest(cookie_tok, self.token):
                return True, False
        return False, False

    def _client_ip(self, writer: asyncio.StreamWriter) -> str:
        peer = writer.get_extra_info("peername")
        return str(peer[0]) if isinstance(peer, tuple) and peer else "unknown"

    def _is_rate_limited(self, ip: str) -> bool:
        now = time.time()
        recent = [t for t in self._failed_logins.get(ip, []) if now - t < 60.0]
        if recent:
            self._failed_logins[ip] = recent
        else:
            self._failed_logins.pop(ip, None)
        return len(recent) >= 10

    def _record_failed_login(self, ip: str) -> None:
        now = time.time()
        recent = [t for t in self._failed_logins.get(ip, []) if now - t < 60.0]
        recent.append(now)
        self._failed_logins[ip] = recent

    async def _send_response(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        body: bytes,
        content_type: str = "application/json; charset=utf-8",
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        phrase = HTTPStatus(status).phrase
        hdrs = [
            f"HTTP/1.1 {status} {phrase}",
            f"Content-Type: {content_type}",
            f"Content-Length: {len(body)}",
            "Cache-Control: no-store",
            "Connection: close",
        ]
        if extra_headers:
            for k, v in extra_headers.items():
                hdrs.append(f"{k}: {v}")
        hdrs.append("")
        hdrs.append("")
        writer.write("\r\n".join(hdrs).encode("latin-1") + body)
        await writer.drain()

    async def _send_json(
        self,
        writer: asyncio.StreamWriter,
        data: Any,
        status: int = 200,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        await self._send_response(
            writer, status, body, "application/json; charset=utf-8", extra_headers
        )

    async def _send_file_stream(
        self,
        req: HttpRequest,
        writer: asyncio.StreamWriter,
        file_path: Path,
        download_name: str | None = None,
    ) -> None:
        if not file_path.exists() or not file_path.is_file():
            await self._send_json(writer, {"error": "File not found"}, status=404)
            return
        size = file_path.stat().st_size
        ctype, _ = mimetypes.guess_type(str(file_path))
        ctype = ctype or "application/octet-stream"

        start = 0
        end = size - 1
        status = 200
        range_hdr = req.headers.get("range", "")
        if range_hdr.startswith("bytes=") and size > 0:
            spec = range_hdr[6:].split(",", 1)[0].strip()
            if "-" in spec:
                s_part, e_part = spec.split("-", 1)
                try:
                    if s_part == "":
                        suffix = int(e_part)
                        start = max(0, size - suffix)
                    else:
                        start = int(s_part)
                        if e_part:
                            end = min(size - 1, int(e_part))
                    if 0 <= start <= end < size:
                        status = 206
                    else:
                        start, end = 0, size - 1
                except ValueError:
                    pass

        stat = file_path.stat()
        etag = f'"{stat.st_size}-{stat.st_mtime_ns}"'
        if req.headers.get("if-none-match") == etag and status == 200 and not download_name:
            hdrs_304 = [
                "HTTP/1.1 304 Not Modified",
                f"ETag: {etag}",
                "Cache-Control: private, max-age=3600",
                "Connection: close",
                "",
                "",
            ]
            writer.write("\r\n".join(hdrs_304).encode("latin-1"))
            await writer.drain()
            return

        length = max(0, end - start + 1) if size > 0 else 0
        phrase = HTTPStatus(status).phrase
        hdrs = [
            f"HTTP/1.1 {status} {phrase}",
            f"Content-Type: {ctype}",
            f"Content-Length: {length}",
            f"ETag: {etag}",
            "Cache-Control: private, max-age=3600",
            "Accept-Ranges: bytes",
            "Connection: close",
        ]
        if status == 206:
            hdrs.append(f"Content-Range: bytes {start}-{end}/{size}")
        if download_name:
            hdrs.append(f'Content-Disposition: attachment; filename="{download_name}"')
        hdrs.append("")
        hdrs.append("")
        writer.write("\r\n".join(hdrs).encode("latin-1"))
        await writer.drain()

        if req.method == "HEAD" or length == 0:
            return

        with open(file_path, "rb") as fh:
            fh.seek(start)
            remaining = length
            while remaining > 0:
                chunk = fh.read(min(65536, remaining))
                if not chunk:
                    break
                writer.write(chunk)
                await writer.drain()
                remaining -= len(chunk)

    # ---------- connection router ----------
    async def _handle_conn(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            try:
                req = await self._read_request(reader)
            except asyncio.IncompleteReadError:
                return
            except asyncio.LimitOverrunError:
                await self._send_json(writer, {"error": "Header too large"}, status=431)
                return
            except OverflowError:
                await self._send_json(writer, {"error": "Payload too large"}, status=413)
                return
            except Exception as exc:  # noqa: BLE001
                await self._send_json(writer, {"error": f"Bad request: {exc}"}, status=400)
                return

            if req is None:
                return

            if req.path == "/api/auth/status" and req.method == "GET":
                ok_auth, _ = self._is_authorized(req)
                await self._send_json(
                    writer,
                    {
                        "authenticated": ok_auth,
                        "auth_enabled": self.auth_enabled,
                        "mode": self.auth_mode,
                        "username": self.username if ok_auth else None,
                    },
                )
                return

            if req.path == "/api/auth" and req.method == "POST":
                ip = self._client_ip(writer)
                if self._is_rate_limited(ip):
                    await self._send_json(
                        writer, {"error": "Too many failed attempts. Wait 1 minute."}, status=429
                    )
                    return
                data = req.json_body()
                if not self.auth_enabled:
                    await self._send_json(writer, {"ok": True})
                    return

                valid_creds = False
                if self.username and self.password_secret:
                    u = str(data.get("username") or "").strip()
                    p = str(data.get("password") or "")
                    if hmac.compare_digest(u, self.username) and await asyncio.to_thread(
                        verify_password, p, self.password_secret
                    ):
                        valid_creds = True
                if not valid_creds and self.token:
                    tok = str(data.get("token") or "")
                    if tok and hmac.compare_digest(tok, self.token):
                        valid_creds = True

                if valid_creds:
                    self._failed_logins.pop(ip, None)
                    sid = secrets.token_urlsafe(32)
                    self._sessions[sid] = time.time() + 7 * 86400
                    await self._send_json(
                        writer,
                        {"ok": True, "username": self.username},
                        extra_headers={
                            "Set-Cookie": f"tg_web_session={sid}; Path=/; HttpOnly; SameSite=Lax; Max-Age=604800"
                        },
                    )
                else:
                    self._record_failed_login(ip)
                    await self._send_json(
                        writer, {"error": "Invalid username or password"}, status=401
                    )
                return

            if req.path == "/api/logout" and req.method == "POST":
                sid = self._cookie_get(req.headers, "tg_web_session")
                if sid:
                    self._sessions.pop(sid, None)
                await self._send_json(
                    writer,
                    {"ok": True},
                    extra_headers={
                        "Set-Cookie": "tg_web_session=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"
                    },
                )
                return

            # Allow static login shell (HTML/CSS/JS) to load so the browser can present the login form,
            # while keeping ALL /api/* data, media, avatars, and SSE strictly locked behind auth!
            is_static_shell = req.method in {"GET", "HEAD"} and (
                req.path in {"/", "/index.html"} or req.path.startswith("/static/")
            )

            ok_auth, set_cookie = self._is_authorized(req)
            if not ok_auth and not is_static_shell:
                await self._send_json(
                    writer,
                    {"error": "Unauthorized", "auth_required": True, "mode": self.auth_mode},
                    status=401,
                )
                return

            extra_hdrs = (
                {"Set-Cookie": f"tg_web_token={self.token}; Path=/; HttpOnly; SameSite=Lax"}
                if set_cookie and self.token
                else None
            )

            await self._dispatch(req, writer, extra_hdrs)
        except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError):
            pass
        except Exception as exc:  # noqa: BLE001
            log.exception("Web request failed: %s", exc)
            try:
                await self._send_json(writer, {"error": str(exc)}, status=500)
            except Exception:  # noqa: BLE001
                pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass

    async def _dispatch(
        self,
        req: HttpRequest,
        writer: asyncio.StreamWriter,
        extra_hdrs: dict[str, str] | None = None,
    ) -> None:
        path = req.path

        # Static UI
        if path in {"/", "/index.html"} and req.method in {"GET", "HEAD"}:
            target = (self.static_dir / "index.html").resolve()
            if not target.exists():
                await self._send_json(writer, {"error": "UI missing"}, status=404)
                return
            data = target.read_bytes()
            await self._send_response(writer, 200, data, "text/html; charset=utf-8", extra_hdrs)
            return

        if path.startswith("/static/") and req.method in {"GET", "HEAD"}:
            rel = path[len("/static/"):]
            target = (self.static_dir / rel).resolve()
            if not target.is_relative_to(self.static_dir) or not target.is_file():
                await self._send_json(writer, {"error": "Not found"}, status=404)
                return
            ctype, _ = mimetypes.guess_type(str(target))
            await self._send_response(
                writer,
                200,
                target.read_bytes(),
                ctype or "application/octet-stream",
                extra_hdrs,
            )
            return

        # SSE stream
        if path == "/api/events" and req.method == "GET":
            await self._handle_sse(writer)
            return

        # Media & avatars
        if path == "/api/media" and req.method in {"GET", "HEAD"}:
            raw_p = req.q("path")
            if not raw_p:
                await self._send_json(writer, {"error": "Missing path"}, status=400)
                return
            p = Path(raw_p)
            media_root = self.arch.media_dir.resolve()
            cand = (p if p.is_absolute() else (media_root / p)).resolve()
            if not cand.is_relative_to(media_root):
                await self._send_json(writer, {"error": "Forbidden path"}, status=403)
                return
            await self._send_file_stream(req, writer, cand)
            return

        if path.startswith("/api/avatar/") and req.method in {"GET", "HEAD"}:
            try:
                peer_id = int(path.split("/")[3])
            except (IndexError, ValueError):
                await self._send_json(writer, {"error": "Invalid peer_id"}, status=400)
                return
            await self._handle_avatar(req, writer, peer_id)
            return

        # Core APIs
        if path == "/api/me" and req.method == "GET":
            await self._handle_me(writer, extra_hdrs)
            return

        if path == "/api/chats" and req.method == "GET":
            refresh = req.q("refresh") == "1"
            await self._handle_chats(writer, refresh=refresh, extra_hdrs=extra_hdrs)
            return

        if path == "/api/chats/open" and req.method == "POST":
            await self._handle_open_chat(req, writer)
            return

        if path.startswith("/api/chats/"):
            parts = path.strip("/").split("/")
            # /api/chats/<peer_id>/<action>[/<arg>]
            if len(parts) >= 4:
                try:
                    peer_id = int(parts[2])
                except ValueError:
                    await self._send_json(writer, {"error": "Invalid peer_id"}, status=400)
                    return
                action = parts[3]
                if action == "topics" and req.method == "GET":
                    await self._handle_get_topics(writer, peer_id)
                    return
                if action == "messages" and req.method == "GET":
                    await self._handle_get_messages(req, writer, peer_id)
                    return
                if action == "send" and req.method == "POST":
                    await self._handle_send(req, writer, peer_id)
                    return
                if action == "edit" and req.method == "POST":
                    await self._handle_edit(req, writer, peer_id)
                    return
                if action == "delete" and req.method == "POST":
                    await self._handle_delete(req, writer, peer_id)
                    return
                if action == "forward" and req.method == "POST":
                    await self._handle_forward(req, writer, peer_id)
                    return
                if action == "read" and req.method == "POST":
                    await self._handle_mark_read(writer, peer_id)
                    return
                if action == "sync" and req.method == "POST":
                    await self._handle_sync_chat(req, writer, peer_id)
                    return
                if action == "ignore" and req.method == "POST":
                    await self._handle_ignore_chat(req, writer, peer_id)
                    return
                if action == "export" and req.method == "GET":
                    await self._handle_export_chat(req, writer, peer_id)
                    return
                if action == "download" and len(parts) == 5 and req.method == "POST":
                    try:
                        msg_id = int(parts[4])
                    except ValueError:
                        await self._send_json(writer, {"error": "Invalid msg_id"}, status=400)
                        return
                    await self._handle_download_msg_media(writer, peer_id, msg_id)
                    return

        if path == "/api/search" and req.method == "GET":
            q = req.q("q")
            pid_raw = req.q("peer_id")
            peer_id = int(pid_raw) if pid_raw.lstrip("-").isdigit() else None
            only_del = req.q("deleted") == "1"
            rows = self.arch.db.search_messages(q, peer_id=peer_id, only_deleted=only_del, limit=50)
            await self._send_json(writer, {"results": [self._serialize_msg(r) for r in rows]})
            return

        if path == "/api/deleted" and req.method == "GET":
            rows = self.arch.db.recent(50, only_deleted=True)
            await self._send_json(writer, {"messages": [self._serialize_msg(r) for r in rows]})
            return

        if path == "/api/vo" and req.method == "GET":
            rows = self.arch.db.recent(50, only_vo=True)
            await self._send_json(writer, {"messages": [self._serialize_msg(r) for r in rows]})
            return

        if path == "/api/edits" and req.method == "GET":
            await self._send_json(writer, {"edits": self.arch.db.recent_edits(40)})
            return

        if path == "/api/extract" and req.method == "POST":
            await self._handle_extract(req, writer)
            return

        if path == "/api/reminders":
            if req.method == "GET":
                await self._send_json(writer, {"reminders": self.arch.db.list_reminders()})
                return
            if req.method == "POST":
                data = req.json_body()
                parsed = parse_reminder_spec(data.get("spec", ""))
                if not parsed:
                    await self._send_json(writer, {"error": "Invalid reminder format (try '30m check server')"}, status=400)
                    return
                rid = self.arch.db.add_reminder(parsed[1], parsed[0])
                await self._send_json(writer, {"ok": True, "id": rid, "fire_at": parsed[0], "text": parsed[1]})
                return

        if path.startswith("/api/reminders/") and req.method == "DELETE":
            try:
                rid = int(path.split("/")[3])
            except (IndexError, ValueError):
                await self._send_json(writer, {"error": "Invalid id"}, status=400)
                return
            deleted = self.arch.db.delete_reminder(rid)
            await self._send_json(writer, {"ok": bool(deleted)})
            return

        if path == "/api/notes":
            if req.method == "GET":
                await self._send_json(writer, {"notes": self.arch.db.list_notes()})
                return
            if req.method == "POST":
                data = req.json_body()
                key = (data.get("key") or "").strip()
                content = data.get("content") or ""
                if not key or not content:
                    await self._send_json(writer, {"error": "Both key and content are required"}, status=400)
                    return
                self.arch.db.set_note(key, content)
                await self._send_json(writer, {"ok": True})
                return

        if path.startswith("/api/notes/") and req.method == "DELETE":
            key = unquote(path[len("/api/notes/"):]).strip()
            deleted = self.arch.db.delete_note(key)
            await self._send_json(writer, {"ok": bool(deleted)})
            return

        if path == "/api/settings":
            if req.method == "GET":
                await self._send_json(
                    writer,
                    {
                        "settings": self._get_settings_dict(),
                        "self_config": self._get_self_settings_dict(),
                    },
                )
                return
            if req.method == "POST":
                await self._handle_update_settings(req, writer)
                return

        if path == "/api/device" and req.method == "GET":
            bound_port = self.port
            if self.server and self.server.sockets:
                with_port = self.server.sockets[0].getsockname()
                if len(with_port) >= 2:
                    bound_port = int(with_port[1])
            info = await asyncio.to_thread(
                collect_device_info,
                self.arch,
                self.host,
                bound_port,
                self._client_connected(),
            )
            await self._send_json(writer, info, extra_headers=extra_hdrs)
            return

        if path.startswith("/api/files/"):
            await self._dispatch_files(req, writer, extra_hdrs)
            return

        await self._send_json(writer, {"error": f"Not found: {path}"}, status=404)

    # ---------- helpers & endpoint implementations ----------
    def _client_connected(self) -> bool:
        c = self.arch.client
        if c is None:
            return False
        fn = getattr(c, "is_connected", None)
        if callable(fn):
            try:
                return bool(fn())
            except Exception:  # noqa: BLE001
                return True
        return True

    def _serialize_msg(self, row: dict) -> dict:
        out = dict(row)
        mpath = out.get("media_path")
        if mpath:
            p = Path(mpath)
            resolved = (p if p.is_absolute() else (self.arch.base_dir / p)).resolve()
            media_root = self.arch.media_dir.resolve()
            if resolved.is_relative_to(media_root) and resolved.exists():
                rel = resolved.relative_to(media_root)
                out["media_url"] = f"/api/media?path={rel.as_posix()}"
                out["media_name"] = resolved.name
            else:
                out["media_url"] = None
        else:
            out["media_url"] = None
        key = (out.get("peer_id"), out.get("msg_id"))
        out["media_loading"] = bool(
            out["media_url"] is None and key in self._media_inflight
        )
        return out

    async def _handle_sse(self, writer: asyncio.StreamWriter) -> None:
        q: asyncio.Queue = asyncio.Queue(maxsize=256)
        self._sse_queues.add(q)
        writer.write(
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: text/event-stream\r\n"
            b"Cache-Control: no-cache\r\n"
            b"Connection: keep-alive\r\n\r\n"
        )
        writer.write(b"event: ready\ndata: {}\n\n")
        await writer.drain()
        try:
            while True:
                try:
                    item = await asyncio.wait_for(q.get(), timeout=20.0)
                except asyncio.TimeoutError:
                    writer.write(b": keepalive\n\n")
                    await writer.drain()
                    continue
                if item is None:
                    break
                ev_type, payload = item
                if ev_type in {"message_new", "media_ready"}:
                    payload = self._serialize_msg(payload)
                data_str = json.dumps(payload, ensure_ascii=False)
                writer.write(f"event: {ev_type}\ndata: {data_str}\n\n".encode("utf-8"))
                await writer.drain()
        finally:
            self._sse_queues.discard(q)

    async def _handle_me(self, writer: asyncio.StreamWriter, extra_hdrs) -> None:
        me_id = self.arch.me_id
        me_meta = self.arch.db.get_peer(me_id) if me_id else None
        stats = self.arch.db.stats()
        stats["media_size_human"] = format_bytes(
            sum(
                f.stat().st_size
                for f in self.arch.media_dir.rglob("*")
                if f.is_file()
            )
            if self.arch.media_dir.exists()
            else 0
        )
        await self._send_json(
            writer,
            {
                "id": me_id,
                "name": (me_meta or {}).get("name") or "Me",
                "username": (me_meta or {}).get("username"),
                "online": self._client_connected(),
                "started_at": self.arch.started_at,
                "stats": stats,
            },
            extra_headers=extra_hdrs,
        )

    def _entity_meta(self, ent, dlg=None) -> tuple[int | None, str, str | None, str, bool]:
        """Return (signed_peer_id, label, username, chat_type, is_forum)."""
        pid = getattr(dlg, "id", None) if dlg is not None else None
        if pid is None:
            try:
                pid = get_peer_id(ent)
            except Exception:  # noqa: BLE001
                pid = getattr(ent, "id", None)
        uname = getattr(ent, "username", None)
        fname = getattr(ent, "first_name", None) or ""
        lname = getattr(ent, "last_name", None) or ""
        title = getattr(ent, "title", None)
        is_forum = bool(getattr(ent, "forum", False))
        label = (
            "Saved Messages"
            if (pid is not None and pid == self.arch.me_id)
            else (title or f"{fname} {lname}".strip() or uname or str(pid))
        )
        if pid is not None and pid == self.arch.me_id:
            ctype = "saved"
        elif dlg is not None:
            if getattr(dlg, "is_group", False):
                ctype = "group"
            elif getattr(dlg, "is_channel", False):
                ctype = "channel"
            elif getattr(ent, "bot", False):
                ctype = "bot"
            else:
                ctype = "user"
        else:
            if isinstance(ent, Channel):
                ctype = "group" if getattr(ent, "megagroup", False) else "channel"
            elif isinstance(ent, Chat):
                ctype = "group"
            elif getattr(ent, "bot", False):
                ctype = "bot"
            else:
                ctype = "user"
        return pid, label, uname, ctype, is_forum

    async def _refresh_dialogs_if_needed(self, force: bool = False) -> None:
        if not self._client_connected():
            return
        if not force and self._dialog_cache and (time.time() - self._dialog_cache_at) < 30:
            return
        try:
            dialogs: dict[int, dict] = {}
            async for dlg in self.arch.client.iter_dialogs(limit=120):
                ent = dlg.entity
                if ent is None:
                    continue
                pid, label, uname, ctype, is_forum = self._entity_meta(ent, dlg=dlg)
                if pid is None:
                    continue
                self.arch.db.upsert_peer(
                    pid,
                    label,
                    uname,
                    phone=getattr(ent, "phone", None),
                    chat_type=ctype,
                    is_forum=is_forum,
                )
                msg = getattr(dlg, "message", None)
                last_date = int(msg.date.timestamp()) if msg and getattr(msg, "date", None) else 0
                last_text = getattr(msg, "text", None) if msg else None
                last_mtype = None
                if msg and getattr(msg, "media", None):
                    last_mtype, _ = self.arch._media_kind(msg.media)
                sender = getattr(msg, "sender", None) if msg else None
                last_sender = None
                if sender is not None and ctype == "group" and not getattr(msg, "out", False):
                    sf = getattr(sender, "first_name", None) or ""
                    sl = getattr(sender, "last_name", None) or ""
                    last_sender = f"{sf} {sl}".strip() or getattr(sender, "username", None) or getattr(sender, "title", None)
                dialogs[pid] = {
                    "peer_id": pid,
                    "label": label,
                    "username": uname,
                    "chat_type": ctype,
                    "is_forum": is_forum,
                    "unread_count": int(getattr(dlg, "unread_count", 0) or 0),
                    "pinned": bool(getattr(dlg, "pinned", False)),
                    "last_date": last_date,
                    "last_text": last_text,
                    "last_media_type": last_mtype,
                    "last_out": bool(getattr(msg, "out", False)) if msg else False,
                    "last_sender_name": last_sender,
                }
            self._dialog_cache = dialogs
            self._dialog_cache_at = time.time()
        except Exception as exc:  # noqa: BLE001
            log.debug("dialog refresh skipped: %s", exc)

    @staticmethod
    def _infer_chat_type(pid: int, me_id: int | None, stored: str | None) -> str:
        if pid == me_id:
            return "saved"
        if stored:
            return stored
        if pid < 0:
            return "group"
        return "user"

    async def _handle_chats(self, writer: asyncio.StreamWriter, refresh: bool, extra_hdrs) -> None:
        await self._refresh_dialogs_if_needed(force=refresh)
        archived = {p["peer_id"]: p for p in self.arch.db.list_peers(limit=150)}
        merged: dict[int, dict] = {}

        for pid, d in self._dialog_cache.items():
            arch_p = archived.get(pid, {})
            ctype = self._infer_chat_type(pid, self.arch.me_id, d.get("chat_type") or arch_p.get("chat_type"))
            use_arch = (arch_p.get("last_date") or 0) >= (d.get("last_date") or 0) and arch_p.get("last_date")
            merged[pid] = {
                "peer_id": pid,
                "label": "Saved Messages" if pid == self.arch.me_id else d["label"],
                "username": d.get("username") or arch_p.get("username"),
                "chat_type": ctype,
                "is_forum": bool(d.get("is_forum") or arch_p.get("is_forum")),
                "unread_count": d.get("unread_count", 0),
                "pinned": d.get("pinned", False),
                "is_saved_messages": pid == self.arch.me_id,
                "is_ignored": bool(arch_p.get("is_ignored", 0)) or (pid in self.arch.ignored_peers),
                "total": arch_p.get("total", 0),
                "deleted_count": arch_p.get("deleted_count", 0),
                "vo_count": arch_p.get("vo_count", 0),
                "last_date": max(d.get("last_date") or 0, arch_p.get("last_date") or 0),
                "last_text": arch_p.get("last_text") if use_arch else d.get("last_text"),
                "last_media_type": arch_p.get("last_media_type") if use_arch else d.get("last_media_type"),
                "last_out": bool(arch_p.get("last_out")) if use_arch else bool(d.get("last_out")),
                "last_sender_name": arch_p.get("last_sender_name") if use_arch else d.get("last_sender_name"),
            }

        for pid, arch_p in archived.items():
            if pid in merged:
                continue
            ctype = self._infer_chat_type(pid, self.arch.me_id, arch_p.get("chat_type"))
            merged[pid] = {
                "peer_id": pid,
                "label": "Saved Messages" if pid == self.arch.me_id else arch_p["label"],
                "username": arch_p.get("username"),
                "chat_type": ctype,
                "is_forum": bool(arch_p.get("is_forum")),
                "unread_count": 0,
                "pinned": False,
                "is_saved_messages": pid == self.arch.me_id,
                "is_ignored": bool(arch_p.get("is_ignored", 0)) or (pid in self.arch.ignored_peers),
                "total": arch_p.get("total", 0),
                "deleted_count": arch_p.get("deleted_count", 0),
                "vo_count": arch_p.get("vo_count", 0),
                "last_date": arch_p.get("last_date") or 0,
                "last_text": arch_p.get("last_text"),
                "last_media_type": arch_p.get("last_media_type"),
                "last_out": bool(arch_p.get("last_out")),
                "last_sender_name": arch_p.get("last_sender_name"),
            }

        chats = sorted(
            merged.values(),
            key=lambda c: (1 if c["is_saved_messages"] else 0, 1 if c["pinned"] else 0, c["last_date"] or 0),
            reverse=True,
        )
        await self._send_json(writer, {"chats": chats}, extra_headers=extra_hdrs)

    async def _handle_open_chat(self, req: HttpRequest, writer: asyncio.StreamWriter) -> None:
        data = req.json_body()
        query = str(data.get("query") or "").strip()
        if not query:
            await self._send_json(writer, {"error": "Enter a @username, phone, or user ID"}, status=400)
            return

        if self._client_connected():
            try:
                spec = self.arch._parse_target_spec(query)
                ent = await self.arch.client.get_entity(spec)
                pid, label, uname, ctype, is_forum = self._entity_meta(ent)
                if pid is None:
                    raise ValueError("Resolved entity has no id")
                self.arch.db.upsert_peer(
                    pid,
                    label,
                    uname,
                    phone=getattr(ent, "phone", None),
                    chat_type=ctype,
                    is_forum=is_forum,
                )
                chat = {
                    "peer_id": pid,
                    "label": label,
                    "username": uname,
                    "chat_type": ctype,
                    "is_forum": is_forum,
                    "unread_count": 0,
                    "is_saved_messages": pid == self.arch.me_id,
                    "is_ignored": self.arch._is_ignored_peer(pid),
                }
                self._dialog_cache.setdefault(pid, {**chat, "last_date": int(time.time()), "pinned": False})
                await self._send_json(writer, {"chat": chat})
                return
            except Exception as exc:  # noqa: BLE001
                await self._send_json(writer, {"error": f"Could not resolve {query}: {exc}"}, status=404)
                return

        matches = self.arch.db.resolve_peer_query(query)
        if not matches:
            await self._send_json(writer, {"error": f"No local chat matching {query}"}, status=404)
            return
        m = matches[0]
        await self._send_json(
            writer,
            {
                "chat": {
                    "peer_id": m["id"],
                    "label": m.get("name") or m.get("username") or str(m["id"]),
                    "username": m.get("username"),
                    "chat_type": self._infer_chat_type(m["id"], self.arch.me_id, m.get("chat_type")),
                }
            },
        )

    async def _peer_status_text(self, peer_id: int) -> str | None:
        if peer_id == self.arch.me_id:
            return "cloud notes & personal vault"
        if not self._client_connected():
            return "offline archive"
        cached = self._peer_status_cache.get(peer_id)
        if cached and (time.time() - cached[0]) < 60.0:
            return cached[1]
        status_val = None
        try:
            ent = await self.arch.client.get_entity(peer_id)
            if isinstance(ent, (Chat, Channel)):
                count = getattr(ent, "participants_count", None)
                is_group = isinstance(ent, Chat) or getattr(ent, "megagroup", False)
                if is_group:
                    status_val = f"group · {count} members" if count else "group"
                else:
                    status_val = f"channel · {count} subscribers" if count else "channel"
            elif getattr(ent, "bot", False):
                status_val = "bot"
            else:
                st = getattr(ent, "status", None)
                if isinstance(st, UserStatusOnline):
                    status_val = "online"
                elif isinstance(st, UserStatusRecently):
                    status_val = "last seen recently"
                else:
                    was_online = getattr(st, "was_online", None)
                    if was_online:
                        status_val = f"last seen {time.strftime('%b %d %H:%M', time.localtime(was_online.timestamp()))}"
        except Exception:  # noqa: BLE001
            pass
        self._peer_status_cache[peer_id] = (time.time(), status_val)
        return status_val

    async def _handle_get_topics(self, writer: asyncio.StreamWriter, peer_id: int) -> None:
        topics: list[dict] = []
        if self._client_connected():
            try:
                ent = await self.arch.client.get_entity(peer_id)
                res = await self.arch.client(
                    GetForumTopicsRequest(
                        peer=ent,
                        offset_date=None,
                        offset_id=0,
                        offset_topic=0,
                        limit=100,
                    )
                )
                msg_map = {
                    m.id: m
                    for m in (getattr(res, "messages", None) or [])
                    if hasattr(m, "id")
                }
                for t in getattr(res, "topics", None) or []:
                    title = getattr(t, "title", None)
                    if not title:
                        continue
                    top_id = getattr(t, "top_message", None)
                    top_msg = msg_map.get(top_id)
                    last_date = (
                        int(top_msg.date.timestamp())
                        if top_msg and getattr(top_msg, "date", None)
                        else (int(t.date.timestamp()) if getattr(t, "date", None) else 0)
                    )
                    last_text = getattr(top_msg, "text", None) if top_msg else None
                    if not last_text and top_msg and getattr(top_msg, "media", None):
                        mtype, _ = self.arch._media_kind(top_msg.media)
                        last_text = f"[{mtype}]"
                    topics.append(
                        {
                            "topic_id": int(t.id),
                            "title": title,
                            "icon_color": getattr(t, "icon_color", None),
                            "top_msg_id": top_id,
                            "unread_count": int(getattr(t, "unread_count", 0) or 0),
                            "pinned": bool(getattr(t, "pinned", False)),
                            "closed": bool(getattr(t, "closed", False)),
                            "last_date": last_date,
                            "last_text": last_text,
                        }
                    )
                if topics:
                    self.arch.db.upsert_topics(peer_id, topics)
            except Exception as exc:  # noqa: BLE001
                log.debug("forum topics fetch failed peer=%s: %s", peer_id, exc)
        if not topics:
            topics = self.arch.db.list_topics(peer_id)
        await self._send_json(writer, {"topics": topics})

    def _spawn_bg_task(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    def _should_auto_download_msg(self, msg) -> bool:
        if not self._web_cfg.get("auto_download_media", True):
            return False
        media = getattr(msg, "media", None)
        if media is None:
            return False
        mtype, _ = self.arch._media_kind(media)
        mlow = (mtype or "").lower()
        web_types = self._web_cfg.get("web_media_types") or []
        return (not web_types) or (mlow in web_types)

    async def _download_media_item(
        self, msg, peer_id: int, is_forum: bool, topic_id: int | None
    ) -> None:
        key = (peer_id, msg.id)
        try:
            async with self._media_sem:
                if not self._client_connected():
                    return
                existing = self.arch.db.get_message(peer_id, msg.id)
                if existing and existing["media_path"] and Path(existing["media_path"]).exists():
                    return
                await self.arch._archive_message(
                    msg,
                    peer_id,
                    force_media=False,
                    is_forum=is_forum,
                    topic_id_override=topic_id,
                    persistent_media=(peer_id >= 0),
                    skip_media_download=False,
                )
                msg_dict = self.arch.db.get_message_dict(peer_id, msg.id)
                if msg_dict and msg_dict.get("media_path"):
                    self.broadcast("media_ready", msg_dict)
        except Exception as exc:  # noqa: BLE001
            log.debug("bg media download failed peer=%s msg=%s: %s", peer_id, msg.id, exc)
        finally:
            self._media_inflight.discard(key)

    def _schedule_media_downloads(
        self,
        pending_msgs: list,
        peer_id: int,
        is_forum: bool,
        topic_id: int | None,
    ) -> None:
        if not pending_msgs:
            return
        # Newest messages first so the visible bottom of the chat loads immediately
        ordered = sorted(pending_msgs, key=lambda m: m.id, reverse=True)
        for m in ordered:
            key = (peer_id, m.id)
            if key in self._media_inflight:
                continue
            self._media_inflight.add(key)
            self._spawn_bg_task(
                self._download_media_item(m, peer_id, is_forum, topic_id)
            )

    async def _sync_peer_messages(
        self,
        peer_id: int,
        limit: int = 40,
        max_id: int = 0,
        download_media: bool = True,
        topic_id: int | None = None,
        background_media: bool = False,
        emit_new: bool = False,
    ) -> int:
        if not self._client_connected():
            return 0
        ent = await self.arch.client.get_entity(peer_id)
        _, label, uname, ctype, is_forum = self._entity_meta(ent)
        self.arch.db.upsert_peer(
            peer_id,
            label,
            uname,
            phone=getattr(ent, "phone", None),
            chat_type=ctype,
            is_forum=is_forum,
        )

        count = 0
        pending_media: list = []
        new_msg_ids: list[int] = []
        kwargs: dict[str, Any] = {"limit": limit}
        if max_id > 0:
            kwargs["max_id"] = max_id
        if topic_id is not None:
            kwargs["reply_to"] = topic_id

        async def _iter_and_store(it):
            nonlocal count
            async for m in it:
                if getattr(m, "action", None) is not None and not getattr(m, "text", None):
                    continue
                existing = self.arch.db.get_message(peer_id, m.id)
                has_file = bool(
                    existing and existing["media_path"] and Path(existing["media_path"]).exists()
                )
                if existing and (has_file or not getattr(m, "media", None) or not download_media):
                    continue
                want_dl_now = download_media and not background_media
                await self.arch._archive_message(
                    m,
                    peer_id,
                    force_media=False,
                    is_forum=is_forum,
                    topic_id_override=topic_id,
                    persistent_media=(peer_id >= 0),
                    skip_media_download=(not want_dl_now),
                )
                if not existing:
                    new_msg_ids.append(m.id)
                if download_media and background_media and self._should_auto_download_msg(m):
                    pending_media.append(m)
                count += 1

        try:
            await _iter_and_store(self.arch.client.iter_messages(ent, **kwargs))
        except Exception as exc:
            if topic_id == 1:
                kwargs.pop("reply_to", None)
                await _iter_and_store(self.arch.client.iter_messages(ent, **kwargs))
            else:
                raise exc

        if emit_new and new_msg_ids:
            for mid in reversed(new_msg_ids):
                md = self.arch.db.get_message_dict(peer_id, mid)
                if md:
                    self.broadcast("message_new", md)

        if pending_media:
            self._schedule_media_downloads(pending_media, peer_id, is_forum, topic_id)
        return count

    async def _bg_sync_chat(
        self, peer_id: int, topic_id: int | None, limit: int = 30
    ) -> None:
        try:
            await self._sync_peer_messages(
                peer_id,
                limit=limit,
                download_media=True,
                topic_id=topic_id,
                background_media=True,
                emit_new=True,
            )
        except Exception as exc:  # noqa: BLE001
            log.debug("background sync failed peer=%s: %s", peer_id, exc)

    async def _handle_get_messages(
        self, req: HttpRequest, writer: asyncio.StreamWriter, peer_id: int
    ) -> None:
        limit = max(1, min(int(req.q("limit", "60") or 60), 200))
        before_raw = req.q("before_id")
        before_id = int(before_raw) if before_raw.isdigit() else None
        topic_raw = req.q("topic_id")
        topic_id = int(topic_raw) if topic_raw.isdigit() else None
        want_sync = req.q("sync") == "1"

        view_key = (peer_id, topic_id)
        self._active_view_key = view_key

        rows = self.arch.db.get_chat_messages(
            peer_id, limit=limit, before_msg_id=before_id, topic_id=topic_id
        )
        if self._client_connected():
            if want_sync or (before_id is None and not rows):
                # Fast metadata sync (non-blocking for media) so messages appear immediately
                try:
                    await self._sync_peer_messages(
                        peer_id,
                        limit=min(limit, 35),
                        max_id=before_id or 0,
                        download_media=True,
                        topic_id=topic_id,
                        background_media=True,
                    )
                    rows = self.arch.db.get_chat_messages(
                        peer_id, limit=limit, before_msg_id=before_id, topic_id=topic_id
                    )
                    self._sync_recent_at[view_key] = time.time()
                except Exception as exc:  # noqa: BLE001
                    log.debug("fast sync failed for peer=%s: %s", peer_id, exc)
            elif before_id is None:
                # Cached rows exist: return immediately and refresh delta + media in background
                last_sync = self._sync_recent_at.get(view_key, 0.0)
                if (time.time() - last_sync) >= 12.0:
                    self._sync_recent_at[view_key] = time.time()
                    self._spawn_bg_task(self._bg_sync_chat(peer_id, topic_id, limit=30))

        peer_meta = self.arch.db.get_peer(peer_id) or {}
        ctype = self._infer_chat_type(peer_id, self.arch.me_id, peer_meta.get("chat_type"))
        peer_info = {
            "peer_id": peer_id,
            "label": "Saved Messages" if peer_id == self.arch.me_id else self.arch.db.peer_name(peer_id),
            "username": peer_meta.get("username"),
            "chat_type": ctype,
            "is_forum": bool(peer_meta.get("is_forum")),
            "is_ignored": self.arch._is_ignored_peer(peer_id),
            "is_saved_messages": peer_id == self.arch.me_id,
            "status_text": await self._peer_status_text(peer_id),
        }
        await self._send_json(
            writer,
            {
                "peer": peer_info,
                "messages": [self._serialize_msg(r) for r in rows],
                "has_more": len(rows) >= limit,
            },
        )

    @staticmethod
    def _parse_multipart_many(
        req: HttpRequest,
    ) -> tuple[dict[str, str], list[tuple[str, bytes]]]:
        ctype = req.headers.get("content-type", "")
        raw_msg = (
            f"Content-Type: {ctype}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1")
            + req.body
        )
        parsed = email.parser.BytesParser(policy=email.policy.default).parsebytes(raw_msg)
        fields: dict[str, str] = {}
        files: list[tuple[str, bytes]] = []
        for part in parsed.iter_parts():
            name = part.get_param("name", header="content-disposition")
            filename = part.get_filename()
            payload = part.get_payload(decode=True) or b""
            if filename is not None:
                safe_name = Path(filename).name or "upload.bin"
                files.append((safe_name, payload))
            elif name:
                fields[name] = payload.decode("utf-8", errors="replace")
        return fields, files

    @staticmethod
    def _parse_multipart(req: HttpRequest) -> tuple[dict[str, str], tuple[str, bytes] | None]:
        fields, files = WebServer._parse_multipart_many(req)
        return fields, (files[0] if files else None)

    async def _handle_send(
        self, req: HttpRequest, writer: asyncio.StreamWriter, peer_id: int
    ) -> None:
        if not self._client_connected():
            await self._send_json(writer, {"error": "Telegram client is disconnected"}, status=503)
            return

        ctype = req.headers.get("content-type", "").lower()
        text = ""
        reply_to: int | None = None
        topic_id: int | None = None
        file_part: tuple[str, bytes] | None = None

        if "multipart/form-data" in ctype:
            fields, file_part = self._parse_multipart(req)
            text = fields.get("text", "") or fields.get("caption", "")
            rep_raw = fields.get("reply_to", "")
            if rep_raw.isdigit():
                reply_to = int(rep_raw)
            top_raw = fields.get("topic_id", "")
            if top_raw.isdigit():
                topic_id = int(top_raw)
        else:
            data = req.json_body()
            text = str(data.get("text") or "")
            if data.get("reply_to"):
                reply_to = int(data["reply_to"])
            if data.get("topic_id"):
                topic_id = int(data["topic_id"])

        if not text.strip() and file_part is None:
            await self._send_json(writer, {"error": "Empty message"}, status=400)
            return

        target = "me" if (self.arch.me_id is not None and peer_id == self.arch.me_id) else peer_id
        send_reply_to = reply_to if reply_to else (topic_id if (topic_id and topic_id != 1) else None)
        try:
            if file_part is not None:
                fname, fbytes = file_part
                with tempfile.TemporaryDirectory() as td:
                    tmp_path = Path(td) / fname
                    tmp_path.write_bytes(fbytes)
                    sent = await self.arch.client.send_file(
                        target,
                        str(tmp_path),
                        caption=text[:1024] if text else None,
                        reply_to=send_reply_to,
                    )
            else:
                sent = await self.arch.client.send_message(
                    target, text, reply_to=send_reply_to
                )
        except Exception as exc:  # noqa: BLE001
            await self._send_json(writer, {"error": f"Send failed: {exc}"}, status=500)
            return

        # Ensure archived immediately and return serialized message
        existing = self.arch.db.get_message(peer_id, sent.id)
        if not existing:
            await self.arch._archive_message(
                sent,
                peer_id,
                force_media=True,
                topic_id_override=topic_id,
                persistent_media=(peer_id >= 0),
            )
        msg_dict = self.arch.db.get_message_dict(peer_id, sent.id)
        if msg_dict:
            self.broadcast("message_new", msg_dict)
        await self._send_json(
            writer,
            {"ok": True, "message": self._serialize_msg(msg_dict) if msg_dict else None},
        )

    async def _handle_edit(
        self, req: HttpRequest, writer: asyncio.StreamWriter, peer_id: int
    ) -> None:
        if not self._client_connected():
            await self._send_json(writer, {"error": "Telegram client is disconnected"}, status=503)
            return
        data = req.json_body()
        msg_id = int(data.get("msg_id") or 0)
        new_text = str(data.get("text") or "").strip()
        if not msg_id or not new_text:
            await self._send_json(writer, {"error": "msg_id and non-empty text required"}, status=400)
            return
        target = "me" if (self.arch.me_id is not None and peer_id == self.arch.me_id) else peer_id
        try:
            await self.arch.client.edit_message(target, msg_id, new_text)
        except Exception as exc:  # noqa: BLE001
            await self._send_json(writer, {"error": f"Edit failed: {exc}"}, status=500)
            return

        now = int(time.time())
        old_text, _ = self.arch.db.record_edit(peer_id, msg_id, new_text, edited_at=now)
        msg_dict = self.arch.db.get_message_dict(peer_id, msg_id)
        self.broadcast(
            "message_edited",
            {
                "peer_id": peer_id,
                "msg_id": msg_id,
                "old_text": old_text,
                "new_text": new_text,
                "edited_at": now,
                "edit_count": (msg_dict or {}).get("edit_count", 1),
                "edits": (msg_dict or {}).get("edits", []),
            },
        )
        await self._send_json(writer, {"ok": True, "message": self._serialize_msg(msg_dict) if msg_dict else None})

    async def _handle_delete(
        self, req: HttpRequest, writer: asyncio.StreamWriter, peer_id: int
    ) -> None:
        if not self._client_connected():
            await self._send_json(writer, {"error": "Telegram client is disconnected"}, status=503)
            return
        data = req.json_body()
        msg_id = int(data.get("msg_id") or 0)
        revoke = bool(data.get("revoke", True))
        if not msg_id:
            await self._send_json(writer, {"error": "msg_id required"}, status=400)
            return
        target = "me" if (self.arch.me_id is not None and peer_id == self.arch.me_id) else peer_id
        try:
            await self.arch.client.delete_messages(target, [msg_id], revoke=revoke)
        except Exception as exc:  # noqa: BLE001
            await self._send_json(writer, {"error": f"Delete failed: {exc}"}, status=500)
            return

        now = int(time.time())
        self.arch.db.mark_deleted_rows(peer_id, msg_id, deleted_at=now)
        self.broadcast("message_deleted", {"peer_id": peer_id, "msg_id": msg_id, "deleted_at": now})
        await self._send_json(writer, {"ok": True})

    async def _handle_forward(
        self, req: HttpRequest, writer: asyncio.StreamWriter, peer_id: int
    ) -> None:
        if not self._client_connected():
            await self._send_json(writer, {"error": "Telegram client is disconnected"}, status=503)
            return
        data = req.json_body()
        msg_id = int(data.get("msg_id") or 0)
        to_peer = data.get("to_peer_id")
        dest = self.arch.me_id if not to_peer else int(to_peer)
        if dest is None:
            dest = "me"

        row = self.arch.db.get_message(peer_id, msg_id)
        if not row:
            await self._send_json(writer, {"error": "Message not found"}, status=404)
            return
        peer_label = self.arch.db.peer_name(peer_id)
        header = f"Forwarded from {peer_label} ({peer_id}) · msg {msg_id}"
        try:
            if row["media_path"] and Path(row["media_path"]).exists():
                cap = header + (f"\n\n{row['text']}" if row["text"] else "")
                await self.arch._send_media_file(dest, row["media_path"], row["media_type"], cap)
            else:
                body = header + (f"\n\n{row['text']}" if row["text"] else "\n\n[empty]")
                await self.arch._send_text_tracked(dest, body, parse_mode=None)
        except Exception as exc:  # noqa: BLE001
            await self._send_json(writer, {"error": f"Forward failed: {exc}"}, status=500)
            return
        await self._send_json(writer, {"ok": True})

    async def _handle_mark_read(self, writer: asyncio.StreamWriter, peer_id: int) -> None:
        if self._client_connected():
            try:
                ent = "me" if (self.arch.me_id is not None and peer_id == self.arch.me_id) else await self.arch.client.get_entity(peer_id)
                await self.arch.client.send_read_acknowledge(ent)
            except Exception:  # noqa: BLE001
                pass
        self.broadcast("chat_read", {"peer_id": peer_id})
        await self._send_json(writer, {"ok": True})

    async def _handle_sync_chat(
        self, req: HttpRequest, writer: asyncio.StreamWriter, peer_id: int
    ) -> None:
        if not self._client_connected():
            await self._send_json(writer, {"error": "Telegram client is disconnected"}, status=503)
            return
        data = req.json_body() if req.body else {}
        limit = max(1, min(int(data.get("limit", 100)), 500))
        topic_id = int(data["topic_id"]) if data.get("topic_id") else None
        try:
            synced = await self._sync_peer_messages(peer_id, limit=limit, topic_id=topic_id)
        except Exception as exc:  # noqa: BLE001
            await self._send_json(writer, {"error": f"Sync failed: {exc}"}, status=500)
            return
        await self._send_json(writer, {"ok": True, "synced": synced})

    async def _handle_ignore_chat(
        self, req: HttpRequest, writer: asyncio.StreamWriter, peer_id: int
    ) -> None:
        data = req.json_body()
        ignored = bool(data.get("ignored", True))
        self.arch.db.set_peer_ignored(peer_id, ignored)
        if ignored:
            self.arch.ignored_peers.add(peer_id)
        else:
            self.arch.ignored_peers.discard(peer_id)
        await self._send_json(writer, {"ok": True, "ignored": ignored})

    async def _handle_export_chat(
        self, req: HttpRequest, writer: asyncio.StreamWriter, peer_id: int
    ) -> None:
        fmt = req.q("format", "html").lower()
        if fmt not in {"html", "txt", "json"}:
            fmt = "html"
        rows = self.arch.db.export_messages(peer_id=peer_id)
        title = f"{self.arch.db.peer_name(peer_id)} ({peer_id})"
        if fmt == "json":
            content = export_json(rows, title).encode("utf-8")
            ctype = "application/json; charset=utf-8"
        elif fmt == "txt":
            content = export_txt(rows, title).encode("utf-8")
            ctype = "text/plain; charset=utf-8"
        else:
            content = export_html(rows, title).encode("utf-8")
            ctype = "text/html; charset=utf-8"
        await self._send_response(
            writer,
            200,
            content,
            ctype,
            {"Content-Disposition": f'attachment; filename="chat_{peer_id}.{fmt}"'},
        )

    async def _handle_download_msg_media(
        self, writer: asyncio.StreamWriter, peer_id: int, msg_id: int
    ) -> None:
        existing = self.arch.db.get_message(peer_id, msg_id)
        if existing and existing["media_path"] and Path(existing["media_path"]).exists():
            self.arch.db.mark_media_persistent(peer_id, msg_id)
            msg_dict = self.arch.db.get_message_dict(peer_id, msg_id)
            await self._send_json(
                writer,
                {"ok": True, "message": self._serialize_msg(msg_dict) if msg_dict else None},
            )
            return

        if not self._client_connected():
            await self._send_json(writer, {"error": "Telegram client is disconnected"}, status=503)
            return
        try:
            ent = await self.arch.client.get_entity(peer_id)
            m = await self.arch.client.get_messages(ent, ids=msg_id)
            if not m:
                await self._send_json(writer, {"error": "Message not found on Telegram"}, status=404)
                return
            await self.arch._archive_message(
                m, peer_id, force_media=True, persistent_media=True
            )
            msg_dict = self.arch.db.get_message_dict(peer_id, msg_id)
            await self._send_json(
                writer,
                {"ok": True, "message": self._serialize_msg(msg_dict) if msg_dict else None},
            )
        except Exception as exc:  # noqa: BLE001
            await self._send_json(writer, {"error": str(exc)}, status=500)

    async def _handle_avatar(
        self, req: HttpRequest, writer: asyncio.StreamWriter, peer_id: int
    ) -> None:
        av_dir = self.arch.media_dir / "_avatars"
        av_dir.mkdir(parents=True, exist_ok=True)
        av_path = av_dir / f"{peer_id}.jpg"
        if not av_path.exists() and peer_id not in self._avatar_missing and self._client_connected():
            try:
                ent = await self.arch.client.get_entity(peer_id)
                got = await self.arch.client.download_profile_photo(ent, file=str(av_path))
                if not got:
                    self._avatar_missing.add(peer_id)
            except Exception:  # noqa: BLE001
                self._avatar_missing.add(peer_id)
        if av_path.exists():
            await self._send_file_stream(req, writer, av_path)
        else:
            await self._send_json(writer, {"error": "No avatar"}, status=404)

    async def _handle_extract(self, req: HttpRequest, writer: asyncio.StreamWriter) -> None:
        if not self._client_connected():
            await self._send_json(writer, {"error": "Telegram client is disconnected"}, status=503)
            return
        data = req.json_body()
        url = str(data.get("url") or "").strip()
        links = parse_tg_links(url)
        if not links:
            await self._send_json(writer, {"error": "No valid t.me message link found"}, status=400)
            return
        results = []
        for chat_ref, msg_id, comment_id in links:
            ok, status = await self.arch._extract_and_send_link(
                chat_ref, msg_id, None, comment_id=comment_id
            )
            results.append({"ok": ok, "status": status})
        await self._send_json(writer, {"results": results})

    def _get_self_settings_dict(self) -> dict[str, Any]:
        return {
            "save_media": self.arch.save_media,
            "save_text": self.arch.save_text,
            "capture_view_once": self.arch.capture_view_once,
            "archive_groups": self.arch.archive_groups,
            "save_media_types": sorted(self.arch.save_media_types),
            "max_media_mb": self.arch.max_media_mb,
            "forward_to": self.arch.forward_to or "",
            "forward_media_types": sorted(self.arch.forward_media_types),
            "notify_on_view_once": self.arch.notify_on_view_once,
            "notify_on_delete": self.arch.notify_on_delete,
            "notify_on_edit": self.arch.notify_on_edit,
            "notify_saved_deletes": self.arch.notify_saved_deletes,
        }

    def _get_settings_dict(self) -> dict[str, Any]:
        """Return Web UI config (independent from Telegram Self Config)."""
        return dict(self._web_cfg)

    async def _handle_update_settings(
        self, req: HttpRequest, writer: asyncio.StreamWriter
    ) -> None:
        data = req.json_body()
        bool_keys = {
            "auto_download_media",
            "auto_sync_on_open",
            "show_deleted_badges",
            "show_edit_badges",
            "live_toasts",
            "notify_on_delete",
            "notify_on_edit",
            "notify_on_view_once",
        }
        int_keys = {"max_web_media_mb", "temp_media_ttl_hours"}
        valid_media_types = {
            "photo", "video", "video_note", "voice", "audio", "gif", "sticker", "document"
        }
        for k, v in data.items():
            if k in bool_keys:
                self._web_cfg[k] = bool(v)
            elif k in int_keys:
                self._web_cfg[k] = max(0, int(v))
            elif k == "web_media_types" and isinstance(v, list):
                self._web_cfg["web_media_types"] = sorted(
                    {str(x).strip().lower() for x in v if str(x).strip().lower() in valid_media_types}
                )
            elif k == "default_chat_filter" and str(v) in {"all", "user", "group", "channel"}:
                self._web_cfg["default_chat_filter"] = str(v)
            elif k == "theme" and str(v) in {"ocean", "midnight", "emerald", "rose"}:
                self._web_cfg["theme"] = str(v)

        self.arch.cfg["web_config"] = dict(self._web_cfg)
        self.arch._persist_config()
        await self._send_json(
            writer,
            {
                "ok": True,
                "settings": self._get_settings_dict(),
                "self_config": self._get_self_settings_dict(),
            },
        )

    # ---------- Device-aware File Manager endpoints ----------
    async def _dispatch_files(
        self,
        req: HttpRequest,
        writer: asyncio.StreamWriter,
        extra_hdrs: dict[str, str] | None = None,
    ) -> None:
        path = req.path
        try:
            if path == "/api/files/setup":
                if req.method == "GET":
                    data = await asyncio.to_thread(get_setup_state, self.arch)
                    await self._send_json(writer, data, extra_headers=extra_hdrs)
                    return
                if req.method == "POST":
                    payload = req.json_body()
                    data = await asyncio.to_thread(update_setup_config, self.arch, payload)
                    await self._send_json(writer, {"ok": True, **data}, extra_headers=extra_hdrs)
                    return

            if path == "/api/files/termux-storage-setup" and req.method == "POST":
                res = await asyncio.to_thread(run_termux_storage_setup)
                state = await asyncio.to_thread(get_setup_state, self.arch)
                await self._send_json(writer, {**res, "setup": state}, extra_headers=extra_hdrs)
                return

            if path == "/api/files/list" and req.method == "GET":
                hidden_q = req.q("hidden")
                show_hidden = None if hidden_q == "" else (hidden_q == "1")
                res = await asyncio.to_thread(
                    list_directory,
                    self.arch,
                    req.q("path"),
                    show_hidden,
                    req.q("sort", "name"),
                    req.q("dir", "asc"),
                    req.q("q", ""),
                )
                await self._send_json(writer, res, extra_headers=extra_hdrs)
                return

            if path == "/api/files/raw" and req.method in {"GET", "HEAD"}:
                target = await asyncio.to_thread(resolve_file_for_read, self.arch, req.q("path"))
                dl_name = target.name if req.q("download") == "1" else None
                await self._send_file_stream(req, writer, target, download_name=dl_name)
                return

            if path == "/api/files/read" and req.method == "GET":
                res = await asyncio.to_thread(read_text_file, self.arch, req.q("path"))
                await self._send_json(writer, res, extra_headers=extra_hdrs)
                return

            if path == "/api/files/write" and req.method == "POST":
                data = req.json_body()
                res = await asyncio.to_thread(
                    save_text_file,
                    self.arch,
                    str(data.get("path") or ""),
                    str(data.get("content") or ""),
                )
                await self._send_json(writer, res, extra_headers=extra_hdrs)
                return

            if path == "/api/files/mkdir" and req.method == "POST":
                data = req.json_body()
                res = await asyncio.to_thread(
                    create_folder,
                    self.arch,
                    str(data.get("parent") or ""),
                    str(data.get("name") or ""),
                )
                await self._send_json(writer, res, extra_headers=extra_hdrs)
                return

            if path == "/api/files/rename" and req.method == "POST":
                data = req.json_body()
                res = await asyncio.to_thread(
                    rename_entry,
                    self.arch,
                    str(data.get("path") or ""),
                    str(data.get("new_name") or ""),
                )
                await self._send_json(writer, res, extra_headers=extra_hdrs)
                return

            if path == "/api/files/transfer" and req.method == "POST":
                data = req.json_body()
                res = await asyncio.to_thread(
                    transfer_entry,
                    self.arch,
                    str(data.get("path") or ""),
                    str(data.get("dest_dir") or ""),
                    str(data.get("mode") or "move"),
                )
                await self._send_json(writer, res, extra_headers=extra_hdrs)
                return

            if path == "/api/files/delete" and req.method == "POST":
                data = req.json_body()
                res = await asyncio.to_thread(
                    fm_delete_entry,
                    self.arch,
                    str(data.get("path") or ""),
                )
                await self._send_json(writer, res, extra_headers=extra_hdrs)
                return

            if path == "/api/files/upload" and req.method == "POST":
                ctype = req.headers.get("content-type", "").lower()
                if "multipart/form-data" not in ctype:
                    await self._send_json(writer, {"error": "Multipart upload required"}, status=400)
                    return
                fields, files = self._parse_multipart_many(req)
                dest_dir = req.q("dir") or fields.get("dir", "")
                saved = await asyncio.to_thread(save_uploaded_files, self.arch, dest_dir, files)
                await self._send_json(writer, {"ok": True, "files": saved}, extra_headers=extra_hdrs)
                return

            if path == "/api/files/zip" and req.method == "POST":
                data = req.json_body()
                paths = data.get("paths") or []
                if not isinstance(paths, list):
                    await self._send_json(writer, {"error": "paths must be a list"}, status=400)
                    return
                with tempfile.TemporaryDirectory() as td:
                    zip_path, dl_name = await asyncio.to_thread(
                        build_zip_file, self.arch, [str(p) for p in paths], Path(td)
                    )
                    await self._send_file_stream(req, writer, zip_path, download_name=dl_name)
                return

            if path == "/api/files/send-to-chat" and req.method == "POST":
                if not self._client_connected():
                    await self._send_json(writer, {"error": "Telegram client is disconnected"}, status=503)
                    return
                data = req.json_body()
                target_file = await asyncio.to_thread(
                    resolve_file_for_read, self.arch, str(data.get("path") or "")
                )
                peer_raw = data.get("peer_id")
                if peer_raw is None:
                    await self._send_json(writer, {"error": "peer_id is required"}, status=400)
                    return
                peer_id = int(peer_raw)
                caption = str(data.get("caption") or "").strip()
                target = "me" if (self.arch.me_id is not None and peer_id == self.arch.me_id) else peer_id
                sent = await self.arch.client.send_file(
                    target,
                    str(target_file),
                    caption=caption[:1024] if caption else None,
                )
                existing = self.arch.db.get_message(peer_id, sent.id)
                if not existing:
                    await self.arch._archive_message(
                        sent,
                        peer_id,
                        force_media=True,
                        persistent_media=(peer_id >= 0),
                    )
                msg_dict = self.arch.db.get_message_dict(peer_id, sent.id)
                if msg_dict:
                    self.broadcast("message_new", msg_dict)
                await self._send_json(
                    writer,
                    {"ok": True, "message": self._serialize_msg(msg_dict) if msg_dict else None},
                    extra_headers=extra_hdrs,
                )
                return

            await self._send_json(writer, {"error": f"Not found: {path}"}, status=404)
        except FileManagerError as exc:
            await self._send_json(writer, {"error": str(exc)}, status=exc.status)


def create_configured_web_server(
    archiver,
    host: str | None = None,
    port: int | None = None,
) -> WebServer:
    """Create a WebServer using hardcoded connection and auth settings."""
    return WebServer(
        archiver,
        host=host or WEB_HOST,
        port=int(port) if port is not None else WEB_PORT,
        token=WEB_TOKEN,
        username=WEB_USERNAME,
        password=WEB_PASSWORD_HASH,
    )

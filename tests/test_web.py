import asyncio
import datetime as dt
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock

from archiver import Archiver
from db import ArchiverDB
from web import WebServer


async def http_call(
    port: int,
    method: str,
    path: str,
    headers: dict[str, str] | None = None,
    body: bytes = b"",
) -> tuple[int, dict[str, str], bytes]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        hdrs = {"Host": f"127.0.0.1:{port}", "Connection": "close"}
        if body:
            hdrs["Content-Length"] = str(len(body))
        if headers:
            hdrs.update(headers)
        req_lines = [f"{method} {path} HTTP/1.1"] + [f"{k}: {v}" for k, v in hdrs.items()] + ["", ""]
        writer.write("\r\n".join(req_lines).encode("latin-1") + body)
        await writer.drain()

        raw_head = await reader.readuntil(b"\r\n\r\n")
        head_lines = raw_head[:-4].decode("latin-1").split("\r\n")
        status = int(head_lines[0].split(" ", 2)[1])
        resp_hdrs: dict[str, str] = {}
        for line in head_lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                resp_hdrs[k.strip().lower()] = v.strip()
        resp_body = await reader.read()
        return status, resp_hdrs, resp_body
    finally:
        writer.close()
        await writer.wait_closed()


class TestWebServer(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.base = Path(self.td.name)
        self.cfg_path = self.base / "config.json"
        self.cfg = {
            "api_id": 1,
            "api_hash": "abc",
            "phone": "+10000000000",
            "media_dir": "media",
        }
        self.cfg_path.write_text(json.dumps(self.cfg), encoding="utf-8")
        self.db = ArchiverDB(str(self.base / "archive.db"))
        self.db.upsert_peer(100, "Me", "me_user")
        self.db.upsert_peer(202, "Alice", "alice")
        self.db.save_message(
            {
                "msg_id": 1,
                "peer_id": 202,
                "out": False,
                "date": 1700000000,
                "text": "hello from archive",
            }
        )

        # Create a sample media file inside media_dir
        mfile = self.base / "media" / "202" / "clip.mp4"
        mfile.parent.mkdir(parents=True, exist_ok=True)
        mfile.write_bytes(b"0123456789ABCDEF")
        self.db.save_message(
            {
                "msg_id": 2,
                "peer_id": 202,
                "out": False,
                "date": 1700000010,
                "text": "watch this",
                "media_type": "video",
                "media_path": str(mfile),
                "reply_to_msg_id": 1,
            }
        )

        self.client = MagicMock()
        self.client.is_connected = MagicMock(return_value=True)
        self.next_id = 100

        async def fake_iter_dialogs(**kwargs):
            if False:
                yield None

        async def fake_send_message(target, text, reply_to=None):
            self.next_id += 1
            return SimpleNamespace(
                id=self.next_id, text=text, out=True, date=dt.datetime.now(),
                media=None, reply_to_msg_id=reply_to, grouped_id=None,
            )

        async def fake_send_file(target, path, caption=None, reply_to=None, **kwargs):
            self.next_id += 1
            return SimpleNamespace(
                id=self.next_id, text=caption, out=True, date=dt.datetime.now(),
                media=None, reply_to_msg_id=reply_to, grouped_id=None,
            )

        self.client.iter_dialogs = MagicMock(side_effect=fake_iter_dialogs)
        self.client.get_entity = AsyncMock(return_value=SimpleNamespace(id=202, username="alice", first_name="Alice", last_name="", status=None))
        self.client.send_message = AsyncMock(side_effect=fake_send_message)
        self.client.send_file = AsyncMock(side_effect=fake_send_file)
        self.client.edit_message = AsyncMock()
        self.client.delete_messages = AsyncMock()
        self.client.send_read_acknowledge = AsyncMock()

        self.arch = Archiver(
            self.client, self.db, self.cfg, me_id=100, base_dir=self.base, config_path=self.cfg_path
        )
        self.web = WebServer(self.arch, host="127.0.0.1", port=0)
        await self.web.start()
        self.port = self.web.server.sockets[0].getsockname()[1]

    async def asyncTearDown(self):
        await self.web.stop()
        self.db.close()
        self.td.cleanup()

    async def test_static_and_security_guards(self):
        st, hdrs, body = await http_call(self.port, "GET", "/")
        self.assertEqual(st, 200)
        self.assertIn(b"Telegram Personal Web", body)
        self.assertIn("text/html", hdrs["content-type"])

        st_js, _, body_js = await http_call(self.port, "GET", "/static/app.js")
        self.assertEqual(st_js, 200)
        self.assertIn(b"EventSource", body_js)

        # Traversal rejected
        st_trav, _, _ = await http_call(self.port, "GET", "/static/../config.json")
        self.assertEqual(st_trav, 404)

        st_media_trav, _, _ = await http_call(self.port, "GET", "/api/media?path=../../etc/passwd")
        self.assertEqual(st_media_trav, 403)

    async def test_media_range_streaming(self):
        st, hdrs, body = await http_call(
            self.port, "GET", "/api/media?path=202/clip.mp4", headers={"Range": "bytes=4-9"}
        )
        self.assertEqual(st, 206)
        self.assertEqual(hdrs["content-range"], "bytes 4-9/16")
        self.assertEqual(body, b"456789")

    async def test_chat_messages_send_multipart_edit_delete_and_tools(self):
        # /api/me & /api/chats
        st, _, b = await http_call(self.port, "GET", "/api/me")
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(b)["id"], 100)

        st, _, b = await http_call(self.port, "GET", "/api/chats")
        self.assertEqual(st, 200)
        chats = json.loads(b)["chats"]
        self.assertTrue(any(c["peer_id"] == 202 for c in chats))

        # /api/chats/202/messages includes reply preview
        st, _, b = await http_call(self.port, "GET", "/api/chats/202/messages")
        self.assertEqual(st, 200)
        msgs = json.loads(b)["messages"]
        self.assertEqual(len(msgs), 2)
        self.assertEqual(msgs[1]["reply_preview"]["text"], "hello from archive")
        self.assertTrue(msgs[1]["media_url"].startswith("/api/media?path="))

        # Send JSON text message
        payload = json.dumps({"text": "hi alice", "reply_to": 1}).encode("utf-8")
        st, _, b = await http_call(
            self.port,
            "POST",
            "/api/chats/202/send",
            headers={"Content-Type": "application/json"},
            body=payload,
        )
        self.assertEqual(st, 200)
        sent_msg = json.loads(b)["message"]
        self.assertEqual(sent_msg["text"], "hi alice")

        # Send multipart file upload
        mp_body = (
            b"--bnd123\r\n"
            b'Content-Disposition: form-data; name="text"\r\n\r\n'
            b"pic caption\r\n"
            b"--bnd123\r\n"
            b'Content-Disposition: form-data; name="file"; filename="photo.jpg"\r\n'
            b"Content-Type: image/jpeg\r\n\r\n"
            b"JPEGDATA\r\n"
            b"--bnd123--\r\n"
        )
        st, _, b = await http_call(
            self.port,
            "POST",
            "/api/chats/202/send",
            headers={"Content-Type": "multipart/form-data; boundary=bnd123"},
            body=mp_body,
        )
        self.assertEqual(st, 200)
        self.client.send_file.assert_awaited()

        # Edit message
        st, _, b = await http_call(
            self.port,
            "POST",
            "/api/chats/202/edit",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"msg_id": sent_msg["msg_id"], "text": "hi alice edited"}).encode(),
        )
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(b)["message"]["edit_count"], 1)

        # Delete message
        st, _, _ = await http_call(
            self.port,
            "POST",
            "/api/chats/202/delete",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"msg_id": sent_msg["msg_id"], "revoke": True}).encode(),
        )
        self.assertEqual(st, 200)
        self.assertEqual(self.db.get_message(202, sent_msg["msg_id"])["is_deleted"], 1)

        # Search, reminders, notes, settings
        st, _, b = await http_call(self.port, "GET", "/api/search?q=archive")
        self.assertEqual(len(json.loads(b)["results"]), 1)

        st, _, _ = await http_call(
            self.port,
            "POST",
            "/api/reminders",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"spec": "10m tea"}).encode(),
        )
        self.assertEqual(st, 200)

        st, _, _ = await http_call(
            self.port,
            "POST",
            "/api/notes",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"key": "pin", "content": "1234"}).encode(),
        )
        self.assertEqual(st, 200)

        st, _, b = await http_call(
            self.port,
            "POST",
            "/api/settings",
            headers={"Content-Type": "application/json"},
            body=json.dumps({
                "notify_on_delete": False,
                "auto_download_media": False,
                "web_media_types": ["document"],
            }).encode(),
        )
        self.assertEqual(st, 200)
        res_s = json.loads(b)
        self.assertFalse(res_s["settings"]["notify_on_delete"])
        self.assertFalse(res_s["settings"]["auto_download_media"])
        self.assertEqual(res_s["settings"]["web_media_types"], ["document"])
        # Self Config (Telegram bot) stays completely independent from Web Config!
        self.assertTrue(self.arch.notify_on_delete)
        self.assertTrue(self.arch.save_media)
        self.assertEqual(self.arch.save_media_types, {"photo", "video"})
        self.assertTrue(res_s["self_config"]["notify_on_delete"])

    async def test_sse_live_events_and_token_auth(self):
        # Connect to SSE stream and trigger on_new
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        try:
            writer.write(b"GET /api/events HTTP/1.1\r\nHost: localhost\r\n\r\n")
            await writer.drain()
            # Read headers + ready event
            chunk = await asyncio.wait_for(reader.readuntil(b"event: ready\ndata: {}\n\n"), timeout=2.0)
            self.assertIn(b"200 OK", chunk)

            ev = MagicMock()
            ev.is_private = True
            ev.chat_id = 202
            ev.sender_id = 202
            ev.sender = SimpleNamespace(id=202, bot=False)
            ev.chat = SimpleNamespace(id=202, username="alice", first_name="Alice", last_name="", phone=None)
            ev.message = SimpleNamespace(
                id=888, text="live sse msg", out=False, date=dt.datetime.now(),
                media=None, entities=[], grouped_id=None, reply_to=None, reply_to_msg_id=None,
            )
            await self.arch.on_new(ev)

            sse_data = await asyncio.wait_for(reader.readuntil(b"\n\n"), timeout=2.0)
            self.assertIn(b"event: message_new", sse_data)
            self.assertIn(b"live sse msg", sse_data)
        finally:
            writer.close()
            await writer.wait_closed()

        # Token enforcement
        self.web.token = "secret123"
        st_no, _, _ = await http_call(self.port, "GET", "/api/me")
        self.assertEqual(st_no, 401)
        st_ok, _, _ = await http_call(
            self.port, "GET", "/api/me", headers={"Authorization": "Bearer secret123"}
        )
        self.assertEqual(st_ok, 200)

    async def test_group_dialogs_messages_send_and_live_sse(self):
        from telethon.tl.types import Channel

        group_ent = Channel(
            id=123456, title="Weekend Crew", photo=MagicMock(), date=dt.datetime.now(),
            username="weekendcrew", megagroup=True, participants_count=12,
        )
        group_peer_id = -1000000123456  # wait: Telethon get_peer_id(Channel(123456)) == -1000000123456? Let's use actual get_peer_id!
        from telethon.utils import get_peer_id
        group_peer_id = get_peer_id(group_ent)

        bob = SimpleNamespace(id=505, first_name="Bob", last_name="Lee", username="bob")
        last_msg = SimpleNamespace(
            id=70, text="see you at 8", out=False, date=dt.datetime.now(),
            media=None, sender=bob, sender_id=505,
        )
        dlg = SimpleNamespace(
            id=group_peer_id, entity=group_ent, is_user=False, is_group=True, is_channel=True,
            unread_count=3, pinned=False, message=last_msg,
        )

        async def fake_iter_dialogs(**kwargs):
            yield dlg

        async def fake_iter_messages(entity, **kwargs):
            yield SimpleNamespace(
                id=69, text="hi group", out=False, date=dt.datetime.now(),
                media=None, sender=bob, sender_id=505, reply_to=None, grouped_id=None,
            )
            yield last_msg

        self.client.iter_dialogs = MagicMock(side_effect=fake_iter_dialogs)
        self.client.iter_messages = MagicMock(side_effect=fake_iter_messages)
        self.client.get_entity = AsyncMock(return_value=group_ent)

        st, _, b = await http_call(self.port, "GET", "/api/chats?refresh=1")
        self.assertEqual(st, 200)
        chats = json.loads(b)["chats"]
        grp = next((c for c in chats if c["peer_id"] == group_peer_id), None)
        self.assertIsNotNone(grp)
        self.assertEqual(grp["chat_type"], "group")
        self.assertEqual(grp["label"], "Weekend Crew")
        self.assertEqual(grp["unread_count"], 3)
        self.assertEqual(grp["last_sender_name"], "Bob Lee")

        # Open group messages
        st, _, b = await http_call(self.port, "GET", f"/api/chats/{group_peer_id}/messages")
        self.assertEqual(st, 200)
        data = json.loads(b)
        self.assertEqual(data["peer"]["chat_type"], "group")
        self.assertEqual(len(data["messages"]), 2)
        self.assertEqual(data["messages"][0]["sender_name"], "Bob Lee")

        # Send message to group
        st, _, b = await http_call(
            self.port,
            "POST",
            f"/api/chats/{group_peer_id}/send",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"text": "count me in"}).encode(),
        )
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(b)["message"]["text"], "count me in")

        # Live group message SSE even when archive_groups=False
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        try:
            writer.write(b"GET /api/events HTTP/1.1\r\nHost: localhost\r\n\r\n")
            await writer.drain()
            await asyncio.wait_for(reader.readuntil(b"event: ready\ndata: {}\n\n"), timeout=2.0)

            ev = MagicMock()
            ev.is_private = False
            ev.is_group = True
            ev.is_channel = True
            ev.chat_id = group_peer_id
            ev.sender_id = 505
            ev.sender = bob
            ev.chat = group_ent
            ev.message = SimpleNamespace(
                id=71, text="live group ping", out=False, date=dt.datetime.now(),
                media=None, entities=[], grouped_id=None, reply_to=None, reply_to_msg_id=None,
                sender=bob, sender_id=505,
            )
            await self.arch.on_new(ev)
            sse_data = await asyncio.wait_for(reader.readuntil(b"\n\n"), timeout=2.0)
            self.assertIn(b"live group ping", sse_data)
            self.assertIn(b"Bob Lee", sse_data)
        finally:
            writer.close()
            await writer.wait_closed()

    async def test_forum_topics_and_topic_send(self):
        from telethon.tl.types import Channel, ForumTopic, MessageReplyHeader, PeerChannel, PeerUser, PeerNotifySettings
        from telethon.utils import get_peer_id
        from utils import extract_topic_id

        forum_ent = Channel(
            id=888999, title="Dev Community", photo=MagicMock(), date=dt.datetime.now(),
            username="devcomm", megagroup=True, forum=True, participants_count=42,
        )
        forum_id = get_peer_id(forum_ent)
        bob = SimpleNamespace(id=505, first_name="Bob", last_name="Lee", username="bob")

        m_topic = SimpleNamespace(
            id=200,
            action=None,
            reply_to=MessageReplyHeader(forum_topic=True, reply_to_msg_id=42, reply_to_top_id=42),
        )
        self.assertEqual(extract_topic_id(m_topic, is_forum=True), 42)
        m_gen = SimpleNamespace(id=201, action=None, reply_to=None)
        self.assertEqual(extract_topic_id(m_gen, is_forum=True), 1)

        t_gen = ForumTopic(
            id=1, date=dt.datetime.now(), peer=PeerChannel(888999), title="General",
            icon_color=0x6FB9F0, top_message=201, read_inbox_max_id=0, read_outbox_max_id=0,
            unread_count=0, unread_mentions_count=0, unread_reactions_count=0,
            unread_poll_votes_count=0, from_id=PeerUser(505), notify_settings=PeerNotifySettings(),
        )
        t_bugs = ForumTopic(
            id=42, date=dt.datetime.now(), peer=PeerChannel(888999), title="Bug Reports",
            icon_color=0xFB6F5F, top_message=200, read_inbox_max_id=0, read_outbox_max_id=0,
            unread_count=2, unread_mentions_count=0, unread_reactions_count=0,
            unread_poll_votes_count=0, from_id=PeerUser(505), notify_settings=PeerNotifySettings(),
            pinned=True,
        )
        top_msg_bugs = SimpleNamespace(id=200, text="crash on login", date=dt.datetime.now(), media=None)
        top_msg_gen = SimpleNamespace(id=201, text="welcome everyone", date=dt.datetime.now(), media=None)

        self.client.get_entity = AsyncMock(return_value=forum_ent)

        async def fake_rpc(req):
            return SimpleNamespace(topics=[t_gen, t_bugs], messages=[top_msg_gen, top_msg_bugs])

        self.client.side_effect = fake_rpc

        # Fetch topics
        st, _, b = await http_call(self.port, "GET", f"/api/chats/{forum_id}/topics")
        self.assertEqual(st, 200)
        topics = json.loads(b)["topics"]
        self.assertEqual(len(topics), 2)
        self.assertEqual(topics[0]["title"], "General")
        self.assertEqual(topics[1]["title"], "Bug Reports")
        self.assertEqual(topics[1]["unread_count"], 2)

        # Fetch topic messages
        async def fake_iter_msgs(entity, **kwargs):
            if kwargs.get("reply_to") == 42:
                yield SimpleNamespace(
                    id=200, text="crash on login", out=False, date=dt.datetime.now(),
                    media=None, sender=bob, sender_id=505,
                    reply_to=MessageReplyHeader(forum_topic=True, reply_to_msg_id=42, reply_to_top_id=42),
                    grouped_id=None,
                )

        self.client.iter_messages = MagicMock(side_effect=fake_iter_msgs)
        st, _, b = await http_call(self.port, "GET", f"/api/chats/{forum_id}/messages?topic_id=42")
        self.assertEqual(st, 200)
        mdata = json.loads(b)
        self.assertTrue(mdata["peer"]["is_forum"])
        self.assertEqual(len(mdata["messages"]), 1)
        self.assertEqual(mdata["messages"][0]["topic_id"], 42)

        # Send message inside topic 42
        st, _, b = await http_call(
            self.port,
            "POST",
            f"/api/chats/{forum_id}/send",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"text": "fixed it", "topic_id": 42}).encode(),
        )
        self.assertEqual(st, 200)
        self.client.send_message.assert_awaited_with(forum_id, "fixed it", reply_to=42)
        self.assertEqual(json.loads(b)["message"]["topic_id"], 42)

    async def test_dm_photo_video_only_group_temp_1day_and_keep_persistent(self):
        import time
        from telethon.tl.types import (
            Channel, Document, DocumentAttributeFilename, MessageMediaDocument,
            MessageMediaPhoto, Photo, PhotoSizeEmpty,
        )
        from telethon.utils import get_peer_id

        async def fake_download(msg, file=None):
            p = Path(file)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"media-bytes")
            return str(p)

        self.client.download_media = AsyncMock(side_effect=fake_download)

        photo_media = MessageMediaPhoto(
            photo=Photo(id=1, access_hash=1, file_reference=b"", date=dt.datetime.now(), sizes=[PhotoSizeEmpty(type="s")], dc_id=1)
        )
        doc_media = MessageMediaDocument(
            document=Document(
                id=2, access_hash=2, file_reference=b"", date=dt.datetime.now(),
                mime_type="application/pdf", size=100, dc_id=1,
                attributes=[DocumentAttributeFilename(file_name="report.pdf")],
            )
        )

        # 1. DM photo -> saved persistently; DM PDF document -> NOT auto-downloaded
        dm_photo = SimpleNamespace(id=301, text="pic", out=False, date=dt.datetime.now(), media=photo_media, grouped_id=None, reply_to=None)
        dm_doc = SimpleNamespace(id=302, text="doc", out=False, date=dt.datetime.now(), media=doc_media, grouped_id=None, reply_to=None)
        rec_p = await self.arch._archive_message(dm_photo, 202)
        rec_d = await self.arch._archive_message(dm_doc, 202)
        self.assertIsNotNone(rec_p["media_path"])
        self.assertTrue(rec_p["media_persistent"])
        self.assertIsNone(rec_p["media_expires_at"])
        self.assertIsNone(rec_d["media_path"])  # document skipped auto-save in DM

        # Clicking Download on DM document downloads & saves persistently
        self.client.get_entity = AsyncMock(return_value=SimpleNamespace(id=202))
        self.client.get_messages = AsyncMock(return_value=dm_doc)
        st, _, b = await http_call(self.port, "POST", "/api/chats/202/download/302")
        self.assertEqual(st, 200)
        dl_doc = json.loads(b)["message"]
        self.assertIsNotNone(dl_doc["media_url"])
        self.assertTrue(dl_doc["media_persistent"])

        # 2. Group photos -> saved temporarily for 1 day (24h)
        grp_ent = Channel(id=777111, title="Media Group", photo=MagicMock(), date=dt.datetime.now(), megagroup=True)
        grp_id = get_peer_id(grp_ent)
        grp_msg_temp = SimpleNamespace(id=401, text="temp pic", out=False, date=dt.datetime.now(), media=photo_media, grouped_id=None, reply_to=None)
        grp_msg_keep = SimpleNamespace(id=402, text="keep pic", out=False, date=dt.datetime.now(), media=photo_media, grouped_id=None, reply_to=None)

        rec_g1 = await self.arch._archive_message(grp_msg_temp, grp_id, persistent_media=False)
        rec_g2 = await self.arch._archive_message(grp_msg_keep, grp_id, persistent_media=False)
        self.assertFalse(rec_g1["media_persistent"])
        self.assertIsNotNone(rec_g1["media_expires_at"])
        self.assertTrue(Path(rec_g1["media_path"]).exists())
        self.assertTrue(Path(rec_g2["media_path"]).exists())

        # Click Download / Keep on msg 402 -> becomes persistent without deleting file
        st, _, b = await http_call(self.port, "POST", f"/api/chats/{grp_id}/download/402")
        self.assertEqual(st, 200)
        kept = json.loads(b)["message"]
        self.assertTrue(kept["media_persistent"])
        self.assertIsNone(kept["media_expires_at"])

        # Simulate > 1 day passing -> purge deletes 401 file, keeps 402 and DM 301/302
        purged = self.db.purge_expired_media(now=int(time.time()) + 90000)
        self.assertEqual(len(purged), 1)
        self.assertEqual(purged[0]["msg_id"], 401)
        self.assertFalse(Path(rec_g1["media_path"]).exists())
        self.assertTrue(Path(rec_g2["media_path"]).exists())
        self.assertTrue(Path(rec_p["media_path"]).exists())

    async def test_mobile_ui_assets(self):
        _, _, html_b = await http_call(self.port, "GET", "/")
        _, _, css_b = await http_call(self.port, "GET", "/static/style.css")
        _, _, js_b = await http_call(self.port, "GET", "/static/app.js")
        self.assertIn(b"viewport-fit=cover", html_b)
        self.assertIn(b"btn-chat-more", html_b)
        self.assertIn(b"mobile-nav", html_b)
        self.assertIn(b"btn-sidebar-more", html_b)
        self.assertIn(b"100dvh", css_b)
        self.assertIn(b"actions-open", css_b)
        self.assertIn(b".mobile-nav", css_b)
        self.assertIn(b"keep-btn", js_b)
        self.assertIn(b"popstate", js_b)
        self.assertIn(b"mnav-btn", js_b)

    async def test_username_password_login_logout_and_rate_limit(self):
        from utils import hash_password, verify_password

        pw_hash = hash_password("pass-test-123")
        self.assertTrue(verify_password("pass-test-123", pw_hash))
        self.assertFalse(verify_password("wrong", pw_hash))

        self.web.username = "alice_admin"
        self.web.password_secret = pw_hash

        # Status unauthenticated
        st, _, b = await http_call(self.port, "GET", "/api/auth/status")
        self.assertEqual(st, 200)
        info = json.loads(b)
        self.assertFalse(info["authenticated"])
        self.assertEqual(info["mode"], "credentials")

        # Chats & media blocked without login
        st_c, _, _ = await http_call(self.port, "GET", "/api/chats")
        self.assertEqual(st_c, 401)
        st_m, _, _ = await http_call(self.port, "GET", "/api/media?path=202/clip.mp4")
        self.assertEqual(st_m, 401)

        # Wrong password rejected
        st_bad, _, _ = await http_call(
            self.port,
            "POST",
            "/api/auth",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"username": "alice_admin", "password": "bad"}).encode(),
        )
        self.assertEqual(st_bad, 401)

        # Valid login issues HttpOnly session cookie
        st_ok, hdrs, _ = await http_call(
            self.port,
            "POST",
            "/api/auth",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"username": "alice_admin", "password": "pass-test-123"}).encode(),
        )
        self.assertEqual(st_ok, 200)
        cookie_hdr = hdrs.get("set-cookie", "")
        self.assertIn("tg_web_session=", cookie_hdr)
        cookie_val = cookie_hdr.split(";", 1)[0]

        # Session cookie grants access to chats & status
        st_c2, _, _ = await http_call(
            self.port, "GET", "/api/chats", headers={"Cookie": cookie_val}
        )
        self.assertEqual(st_c2, 200)
        st_s2, _, sb = await http_call(
            self.port, "GET", "/api/auth/status", headers={"Cookie": cookie_val}
        )
        self.assertTrue(json.loads(sb)["authenticated"])

        # Logout revokes session
        st_lo, _, _ = await http_call(
            self.port, "POST", "/api/logout", headers={"Cookie": cookie_val}
        )
        self.assertEqual(st_lo, 200)
        st_c3, _, _ = await http_call(
            self.port, "GET", "/api/chats", headers={"Cookie": cookie_val}
        )
        self.assertEqual(st_c3, 401)

        # Brute-force rate limit (after 10 failures -> 429)
        for _ in range(10):
            await http_call(
                self.port,
                "POST",
                "/api/auth",
                headers={"Content-Type": "application/json"},
                body=json.dumps({"username": "alice_admin", "password": "nope"}).encode(),
            )
        st_rl, _, _ = await http_call(
            self.port,
            "POST",
            "/api/auth",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"username": "alice_admin", "password": "nope"}).encode(),
        )
        self.assertEqual(st_rl, 429)

    async def test_nonblocking_group_switch_media_ready_and_etag(self):
        import time as _time
        from telethon.tl.types import Channel, MessageMediaPhoto, Photo, PhotoSizeEmpty
        from telethon.utils import get_peer_id

        # ETag / 304 check on media
        st1, hdrs1, _ = await http_call(self.port, "GET", "/api/media?path=202/clip.mp4")
        self.assertEqual(st1, 200)
        etag = hdrs1.get("etag")
        self.assertTrue(etag)
        self.assertIn("max-age=3600", hdrs1.get("cache-control", ""))
        st304, _, _ = await http_call(
            self.port, "GET", "/api/media?path=202/clip.mp4", headers={"If-None-Match": etag}
        )
        self.assertEqual(st304, 304)

        grp_ent = Channel(id=555666, title="Fast Group", photo=MagicMock(), date=dt.datetime.now(), megagroup=True)
        grp_id = get_peer_id(grp_ent)
        photo_media = MessageMediaPhoto(
            photo=Photo(id=9, access_hash=9, file_reference=b"", date=dt.datetime.now(), sizes=[PhotoSizeEmpty(type="s")], dc_id=1)
        )
        bob = SimpleNamespace(id=505, first_name="Bob", last_name="", username="bob")

        async def slow_download(msg, file=None):
            await asyncio.sleep(0.12)
            p = Path(file)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"img-bytes")
            return str(p)

        async def fake_iter_msgs(entity, **kwargs):
            yield SimpleNamespace(
                id=901, text="fast pic", out=False, date=dt.datetime.now(),
                media=photo_media, sender=bob, sender_id=505, reply_to=None, grouped_id=None,
            )

        self.client.get_entity = AsyncMock(return_value=grp_ent)
        self.client.iter_messages = MagicMock(side_effect=fake_iter_msgs)
        self.client.download_media = AsyncMock(side_effect=slow_download)

        # Open SSE to catch media_ready
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        try:
            writer.write(b"GET /api/events HTTP/1.1\r\nHost: localhost\r\n\r\n")
            await writer.drain()
            await asyncio.wait_for(reader.readuntil(b"event: ready\ndata: {}\n\n"), timeout=2.0)

            t0 = _time.monotonic()
            st, _, b = await http_call(self.port, "GET", f"/api/chats/{grp_id}/messages")
            elapsed = _time.monotonic() - t0
            self.assertEqual(st, 200)
            # Must return fast without waiting for slow_download(0.12s)
            self.assertLess(elapsed, 0.1)
            msgs = json.loads(b)["messages"]
            self.assertEqual(len(msgs), 1)
            self.assertTrue(msgs[0]["media_loading"])
            self.assertIsNone(msgs[0]["media_url"])

            sse_data = await asyncio.wait_for(reader.readuntil(b"\n\n"), timeout=2.0)
            self.assertIn(b"event: media_ready", sse_data)
            self.assertIn(b"/api/media?path=", sse_data)
        finally:
            writer.close()
            await writer.wait_closed()

    async def test_hardcoded_web_connection_config_ignores_cfg_json(self):
        from web import (
            WEB_ENABLED,
            WEB_HOST,
            WEB_PASSWORD_HASH,
            WEB_PORT,
            WEB_TOKEN,
            WEB_USERNAME,
            create_configured_web_server,
        )

        # Even if cfg has legacy web_* keys, create_configured_web_server uses hardcoded values
        self.arch.cfg.update(
            {
                "web_enabled": False,
                "web_host": "192.0.2.1",
                "web_port": 9999,
                "web_username": "other_user",
                "web_password_hash": "other_hash",
                "web_token": "other_token",
            }
        )
        srv = create_configured_web_server(self.arch)
        self.assertTrue(WEB_ENABLED)
        self.assertEqual(srv.host, WEB_HOST)
        self.assertEqual(srv.port, WEB_PORT)
        self.assertEqual(srv.username, WEB_USERNAME or None)
        self.assertEqual(srv.password_secret, WEB_PASSWORD_HASH or None)
        self.assertEqual(srv.token, (WEB_TOKEN or "").strip() or None)

    async def test_device_info_endpoint_auth_and_ui_assets(self):
        self.arch.tunnel_url = "https://demo-device-test.trycloudflare.com"
        st, _, body = await http_call(self.port, "GET", "/api/device")
        self.assertEqual(st, 200)
        data = json.loads(body)
        for section in ("device", "hardware", "storage", "battery", "network"):
            self.assertIn(section, data)
        self.assertGreaterEqual(data["hardware"]["cpu_cores"], 1)
        self.assertGreater(data["storage"]["total_bytes"], 0)
        self.assertIn("present", data["battery"])
        self.assertEqual(data["network"]["web_port"], self.port)
        self.assertEqual(data["network"]["tunnel_url"], "https://demo-device-test.trycloudflare.com")
        self.assertTrue(data["network"]["telegram_online"])
        self.assertIn("connection_type", data["network"])
        self.assertTrue(bool(data["network"]["connection_type"]))

        # Auth guard applies to /api/device when token/credentials are active
        self.web.token = "secret-dev-token"
        st_unauth, _, _ = await http_call(self.port, "GET", "/api/device")
        self.assertEqual(st_unauth, 401)
        st_auth, _, _ = await http_call(
            self.port,
            "GET",
            "/api/device",
            headers={"Authorization": "Bearer secret-dev-token"},
        )
        self.assertEqual(st_auth, 200)
        self.web.token = None

        # Verify HTML/CSS/JS expose Device Info UI
        _, _, html_b = await http_call(self.port, "GET", "/")
        _, _, css_b = await http_call(self.port, "GET", "/static/style.css")
        _, _, js_b = await http_call(self.port, "GET", "/static/app.js")
        self.assertIn(b"btn-device-info", html_b)
        self.assertIn(b'data-tool="device"', html_b)
        self.assertIn(b".dev-card", css_b)
        self.assertIn(b"/api/device", js_b)
        self.assertIn(b"Connection Type", js_b)
        self.assertIn(b"Power & Other Info", js_b)
        self.assertIn(b"host-browser-battery-fallback", js_b)
        self.assertIn(b"Thermal Sensors", js_b)

    async def test_device_info_battery_sysfs_parser(self):
        import device

        with tempfile.TemporaryDirectory() as td:
            ps = Path(td)
            bat = ps / "BAT0"
            bat.mkdir()
            (bat / "type").write_text("Battery\n", encoding="utf-8")
            (bat / "capacity").write_text("78\n", encoding="utf-8")
            (bat / "status").write_text("Charging\n", encoding="utf-8")
            (bat / "health").write_text("Good\n", encoding="utf-8")
            (bat / "technology").write_text("Li-ion\n", encoding="utf-8")
            (bat / "temp").write_text("325\n", encoding="utf-8")
            (bat / "voltage_now").write_text("4180000\n", encoding="utf-8")
            (bat / "power_now").write_text("12500000\n", encoding="utf-8")
            (bat / "cycle_count").write_text("42\n", encoding="utf-8")

            ac = ps / "AC0"
            ac.mkdir()
            (ac / "type").write_text("Mains\n", encoding="utf-8")
            (ac / "online").write_text("1\n", encoding="utf-8")

            res = device._get_battery_info(power_supply_dir=ps)
            self.assertTrue(res["present"])
            self.assertEqual(res["percent"], 78)
            self.assertEqual(res["status"], "Charging")
            self.assertTrue(res["is_charging"])
            self.assertTrue(res["plugged_in"])
            self.assertEqual(res["charging_state"], "Charging")
            self.assertEqual(res["plugged"], "AC0")
            self.assertEqual(res["temperature_c"], 32.5)
            self.assertEqual(res["health"], "Good")
            self.assertEqual(res["voltage_v"], 4.18)
            self.assertEqual(res["power_w"], 12.5)
            self.assertEqual(res["cycle_count"], 42)

            # Discharging state
            (bat / "status").write_text("Discharging\n", encoding="utf-8")
            (ac / "online").write_text("0\n", encoding="utf-8")
            res_dis = device._get_battery_info(power_supply_dir=ps)
            self.assertFalse(res_dis["is_charging"])
            self.assertFalse(res_dis["plugged_in"])
            self.assertEqual(res_dis["charging_state"], "Not charging (On battery)")

            # Termux battery status fallback
            from unittest.mock import patch
            termux_json = json.dumps(
                {
                    "percentage": 64,
                    "status": "CHARGING",
                    "plugged": "PLUGGED_AC",
                    "temperature": 31.4,
                    "health": "GOOD",
                    "current": 1850000,
                }
            )
            with patch("device.is_termux", return_value=True), patch(
                "device._find_termux_cmd", return_value="/data/data/com.termux/files/usr/bin/termux-battery-status"
            ), patch("device.subprocess.check_output", return_value=termux_json):
                res_tmx = device._get_battery_info(power_supply_dir=Path(td) / "missing_sys_ps")
            self.assertTrue(res_tmx["present"])
            self.assertEqual(res_tmx["percent"], 64)
            self.assertTrue(res_tmx["is_charging"])
            self.assertTrue(res_tmx["plugged_in"])
            self.assertEqual(res_tmx["plugged"], "AC Charger")
            self.assertEqual(res_tmx["current_ma"], 1850.0)

            # Android SELinux: /sys/class/power_supply/battery dir exists but unreadable -> falls through to termux-battery-status
            selinux_ps = Path(td) / "selinux_ps"
            (selinux_ps / "battery").mkdir(parents=True)
            with patch("device.is_termux", return_value=True), patch(
                "device._find_termux_cmd", return_value="/data/data/com.termux/files/usr/bin/termux-battery-status"
            ), patch("device.subprocess.check_output", return_value=termux_json):
                res_fall = device._get_battery_info(power_supply_dir=selinux_ps)
            self.assertTrue(res_fall["present"])
            self.assertEqual(res_fall["percent"], 64)
            self.assertEqual(res_fall["power_source"], "Android Battery")

            # dumpsys battery parser fallback
            dumpsys_txt = (
                "Current Battery Service state:\n"
                "  AC powered: false\n"
                "  USB powered: true\n"
                "  status: 2\n"
                "  level: 51\n"
                "  temperature: 305\n"
                "  voltage: 4050\n"
            )
            parsed_ds = device._parse_dumpsys_battery(dumpsys_txt)
            self.assertIsNotNone(parsed_ds)
            self.assertEqual(parsed_ds["percent"], 51)
            self.assertTrue(parsed_ds["is_charging"])
            self.assertEqual(parsed_ds["plugged"], "USB")
            self.assertEqual(parsed_ds["voltage_v"], 4.05)

            # When battery status is unavailable on Termux, fallback includes thermal & power source info
            therm = Path(td) / "thermal"
            z0 = therm / "thermal_zone0"
            z0.mkdir(parents=True)
            (z0 / "type").write_text("soc-thermal\n", encoding="utf-8")
            (z0 / "temp").write_text("41500\n", encoding="utf-8")

            usb_ps = Path(td) / "usb_only_ps"
            usb_dir = usb_ps / "usb"
            usb_dir.mkdir(parents=True)
            (usb_dir / "type").write_text("USB\n", encoding="utf-8")
            (usb_dir / "online").write_text("1\n", encoding="utf-8")

            with patch("device.is_termux", return_value=True), patch(
                "device._find_termux_cmd", return_value=None
            ), patch("device._find_android_tool", return_value=None):
                res_unavail = device._get_battery_info(
                    power_supply_dir=usb_ps,
                    thermal_dir=therm,
                )
            self.assertFalse(res_unavail["present"])
            self.assertEqual(res_unavail["temperature_c"], 41.5)
            self.assertEqual(res_unavail["thermal_zones"][0]["name"], "soc-thermal")
            self.assertEqual(res_unavail["plugged"], "usb")
            self.assertTrue(res_unavail["plugged_in"])
            self.assertIn("usb", res_unavail["power_source"])

    async def test_device_network_connection_type_variants(self):
        from unittest.mock import patch
        import device

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sys_net = root / "net"
            sys_net.mkdir()

            # 1. Wi-Fi default route + active Tailscale VPN
            wlan = sys_net / "wlan0"
            (wlan / "wireless").mkdir(parents=True)
            (wlan / "operstate").write_text("up\n", encoding="utf-8")
            ts = sys_net / "tailscale0"
            ts.mkdir()
            (ts / "operstate").write_text("up\n", encoding="utf-8")
            route = root / "route"
            route.write_text(
                "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\n"
                "tailscale0\t00000000\t00000000\t0003\t0\t0\t5\n"
                "wlan0\t00000000\t0101A8C0\t0003\t0\t0\t600\n",
                encoding="utf-8",
            )
            with patch("device.os.name", "posix"), patch("device.sys.platform", "linux"):
                net_wifi = device._get_network_info(
                    "0.0.0.0", 8765, None, True, sys_net_dir=sys_net, proc_route_path=route
                )
            self.assertEqual(net_wifi["connection_type"], "Wi-Fi + VPN")
            self.assertTrue(net_wifi["vpn_active"])

            # 2. Wired Ethernet with link speed
            eth = sys_net / "enp3s0"
            eth.mkdir()
            (eth / "operstate").write_text("up\n", encoding="utf-8")
            (eth / "type").write_text("1\n", encoding="utf-8")
            (eth / "speed").write_text("1000\n", encoding="utf-8")
            (wlan / "operstate").write_text("down\n", encoding="utf-8")
            (ts / "operstate").write_text("down\n", encoding="utf-8")
            route.write_text(
                "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\n"
                "enp3s0\t00000000\t0101A8C0\t0003\t0\t0\t100\n",
                encoding="utf-8",
            )
            with patch("device.os.name", "posix"), patch("device.sys.platform", "linux"):
                net_eth = device._get_network_info(
                    "0.0.0.0", 8765, None, True, sys_net_dir=sys_net, proc_route_path=route
                )
            self.assertEqual(net_eth["connection_type"], "Ethernet")
            self.assertIn("1000 Mbps", net_eth["connection_detail"])

            # 3. Mobile Data 5G on Termux
            cell = sys_net / "rmnet_data0"
            cell.mkdir()
            (cell / "operstate").write_text("up\n", encoding="utf-8")
            (eth / "operstate").write_text("down\n", encoding="utf-8")
            route.write_text(
                "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\n"
                "rmnet_data0\t00000000\t00000000\t0003\t0\t0\t50\n",
                encoding="utf-8",
            )
            with patch("device.os.name", "posix"), patch("device.sys.platform", "linux"), patch(
                "device.is_termux", return_value=True
            ), patch("device._get_termux_wifi_info", return_value=(False, None, None)), patch(
                "device._get_termux_cellular_info", return_value=("5G", "Jio", True)
            ):
                net_5g = device._get_network_info(
                    "0.0.0.0", 8765, None, True, sys_net_dir=sys_net, proc_route_path=route
                )
            self.assertEqual(net_5g["connection_type"], "5G")
            self.assertIn("Jio", net_5g["connection_detail"])

            # 4. Termux with SELinux-blocked /sys/class/net and /proc/net/route
            missing_net = root / "no_sys_net"
            missing_route = root / "no_route"
            with patch("device.os.name", "posix"), patch("device.sys.platform", "linux"), patch(
                "device.is_termux", return_value=True
            ), patch("device._list_interfaces_via_ip_cmd", return_value=[]), patch(
                "device._default_route_interface", return_value="tun0"
            ), patch("device._get_termux_wifi_info", return_value=(False, None, None)), patch(
                "device._get_termux_cellular_info", return_value=("4G (LTE)", "Airtel", True)
            ):
                ctype, cdetail, _, vpn = device._detect_connection_type(
                    [], "100.64.0.1", sys_net_dir=missing_net, proc_route_path=missing_route
                )
            self.assertEqual(ctype, "4G (LTE) + VPN")
            self.assertIn("Airtel", cdetail or "")
            self.assertTrue(vpn)

            with patch("device.os.name", "posix"), patch("device.sys.platform", "linux"), patch(
                "device.is_termux", return_value=True
            ), patch("device._default_route_interface", return_value=None), patch(
                "device._get_termux_wifi_info", return_value=(True, "192.168.1.50", "5 GHz · 866 Mbps")
            ), patch(
                "device._get_termux_cellular_info", return_value=("5G", "Jio", False)
            ):
                ctype_w, cdetail_w, _, vpn_w = device._detect_connection_type(
                    [], "192.168.1.50", sys_net_dir=missing_net, proc_route_path=missing_route
                )
            self.assertEqual(ctype_w, "Wi-Fi")
            self.assertEqual(cdetail_w, "5 GHz · 866 Mbps")
            self.assertFalse(vpn_w)

            self.assertEqual(device._normalize_cellular_gen("Unknown,NR"), "5G")


if __name__ == "__main__":
    unittest.main()

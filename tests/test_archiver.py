import datetime as dt
import gzip
import json
from pathlib import Path
import sqlite3
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock

from telethon.tl.types import (
    Document,
    DocumentAttributeAnimated,
    DocumentAttributeAudio,
    DocumentAttributeFilename,
    DocumentAttributeSticker,
    DocumentAttributeVideo,
    MessageMediaDocument,
    MessageMediaPhoto,
    MessageMediaWebPage,
    PeerChannel,
    Photo,
    PhotoSizeEmpty,
)

from archiver import Archiver
from db import ArchiverDB
from exporter import export_html, export_json, export_txt
from utils import (
    TERMS_AND_CONDITIONS_TEXT,
    ensure_terms_accepted,
    format_bytes,
    format_duration,
    parse_reminder_spec,
    parse_tg_links,
    inspect_media,
)


class TestUtils(unittest.TestCase):
    def test_parse_tg_links(self):
        text = (
            "Check https://t.me/mychannel/123 and "
            "t.me/s/mychannel/123 (dup) and "
            "https://t.me/c/987654/55/99 and "
            "https://t.me/c/987654/100?comment=777 and "
            "https://t.me/joinchat/AAAAAE and https://t.me/addstickers/pack"
        )
        links = parse_tg_links(text)
        self.assertEqual(
            links,
            [
                ("mychannel", 123, None),
                (PeerChannel(987654), 99, None),
                (PeerChannel(987654), 100, 777),
            ],
        )

    def test_parse_reminder_spec(self):
        base = int(dt.datetime(2026, 12, 2, 10, 0, 0).timestamp())
        res = parse_reminder_spec("1h30m drink water", now=base)
        self.assertEqual(res, (base + 5400, "drink water"))

        res2 = parse_reminder_spec("18:30 dinner", now=base)
        expected2 = int(dt.datetime(2026, 12, 2, 18, 30, 0).timestamp())
        self.assertEqual(res2, (expected2, "dinner"))

        # Past time today rolls over to tomorrow
        res3 = parse_reminder_spec("08:00 morning", now=base)
        expected3 = int(dt.datetime(2026, 12, 3, 8, 0, 0).timestamp())
        self.assertEqual(res3, (expected3, "morning"))

        res4 = parse_reminder_spec("2026-12-25 09:00 christmas", now=base)
        expected4 = int(dt.datetime(2026, 12, 25, 9, 0, 0).timestamp())
        self.assertEqual(res4, (expected4, "christmas"))

        self.assertIsNone(parse_reminder_spec("invalid"))
        self.assertIsNone(parse_reminder_spec("30m"))

    def test_inspect_media_variants(self):
        photo = MessageMediaPhoto(photo=Photo(id=1, access_hash=1, file_reference=b"", date=dt.datetime.now(), sizes=[PhotoSizeEmpty(type="s")], dc_id=1), ttl_seconds=5)
        info_p = inspect_media(photo)
        self.assertEqual(info_p["type"], "photo")
        self.assertEqual(info_p["ttl"], 5)

        vnote_doc = Document(
            id=2, access_hash=2, file_reference=b"", date=dt.datetime.now(),
            mime_type="video/mp4", size=12345, dc_id=1,
            attributes=[DocumentAttributeVideo(duration=10, w=240, h=240, round_message=True)],
        )
        info_vn = inspect_media(MessageMediaDocument(document=vnote_doc, ttl_seconds=10))
        self.assertEqual(info_vn["type"], "video_note")
        self.assertEqual(info_vn["ttl"], 10)
        self.assertEqual(info_vn["size"], 12345)

        voice_doc = Document(
            id=3, access_hash=3, file_reference=b"", date=dt.datetime.now(),
            mime_type="audio/ogg", size=500, dc_id=1,
            attributes=[DocumentAttributeAudio(duration=5, voice=True)],
        )
        self.assertEqual(inspect_media(MessageMediaDocument(document=voice_doc))["type"], "voice")

        sticker_doc = Document(
            id=4, access_hash=4, file_reference=b"", date=dt.datetime.now(),
            mime_type="image/webp", size=400, dc_id=1,
            attributes=[DocumentAttributeSticker(alt="😀", stickerset=MagicMock())],
        )
        self.assertEqual(inspect_media(MessageMediaDocument(document=sticker_doc))["type"], "sticker")

        gif_doc = Document(
            id=5, access_hash=5, file_reference=b"", date=dt.datetime.now(),
            mime_type="video/mp4", size=900, dc_id=1,
            attributes=[DocumentAttributeAnimated(), DocumentAttributeFilename(file_name="anim.mp4")],
        )
        self.assertEqual(inspect_media(MessageMediaDocument(document=gif_doc))["type"], "gif")

    def test_formatters(self):
        self.assertEqual(format_bytes(512), "512 B")
        self.assertEqual(format_bytes(2048), "2.0 KB")
        self.assertEqual(format_duration(3665), "1h 1m 5s")

    def test_terms_and_conditions_helpers(self):
        self.assertIn("NOT affiliated", TERMS_AND_CONDITIONS_TEXT)
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            cfg = {"api_id": 1, "api_hash": "h", "phone": "+91123"}
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

            # Declining returns (False, False) and leaves config unchanged
            accepted, already = ensure_terms_accepted(
                cfg, config_path=cfg_path, input_fn=lambda _p: "no"
            )
            self.assertFalse(accepted)
            self.assertFalse(already)

            # Accepting saves terms_accepted=True
            accepted2, already2 = ensure_terms_accepted(
                cfg, config_path=cfg_path, input_fn=lambda _p: "yes"
            )
            self.assertTrue(accepted2)
            self.assertFalse(already2)
            self.assertTrue(json.loads(cfg_path.read_text(encoding="utf-8"))["terms_accepted"])

            # Subsequent call reports already accepted without prompting
            accepted3, already3 = ensure_terms_accepted(
                cfg, config_path=cfg_path, input_fn=lambda _p: (_ for _ in ()).throw(AssertionError("should not prompt"))
            )
            self.assertTrue(accepted3)
            self.assertTrue(already3)


class TestDBAndExporter(unittest.TestCase):
    def test_legacy_migration_and_fts_search(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "legacy.db"
            conn = sqlite3.connect(db_path)
            conn.executescript(
                """
                CREATE TABLE messages (
                    id INTEGER PRIMARY KEY, msg_id INTEGER, peer_id INTEGER,
                    out INTEGER DEFAULT 0, date INTEGER, text TEXT,
                    media_type TEXT, media_path TEXT,
                    media_deleted INTEGER DEFAULT 0, is_deleted INTEGER DEFAULT 0,
                    is_view_once INTEGER DEFAULT 0, extra TEXT,
                    UNIQUE(peer_id, msg_id)
                );
                CREATE TABLE peer_meta (id INTEGER PRIMARY KEY, name TEXT, username TEXT);
                INSERT INTO peer_meta VALUES (101, 'Alice Smith', 'alice');
                INSERT INTO messages (msg_id, peer_id, out, date, text)
                VALUES (1, 101, 0, 1700000000, 'secret flight itinerary');
                """
            )
            conn.commit()
            conn.close()

            db = ArchiverDB(str(db_path))
            self.assertEqual(db.integrity_check(), "ok")
            hits = db.search_messages("flight")
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0]["peer"], "Alice Smith")

            # Edit history
            old_text, updated = db.record_edit(101, 1, "updated flight itinerary", edited_at=1700000100)
            self.assertEqual(old_text, "secret flight itinerary")
            self.assertEqual(updated, 1)
            self.assertEqual(len(db.search_messages("updated")), 1)
            self.assertEqual(len(db.search_messages("secret")), 0)
            history = db.get_edit_history(101, 1)
            self.assertEqual(len(history), 1)
            self.assertEqual(history[0]["old_text"], "secret flight itinerary")

            # Delete returning rows once
            del_rows = db.mark_deleted_rows(None, 1)
            self.assertEqual(len(del_rows), 1)
            self.assertEqual(db.mark_deleted_rows(None, 1), [])

            # Export formats
            exp = db.export_messages(peer_id=101)
            txt = export_txt(exp, "Alice")
            js = json.loads(export_json(exp, "Alice"))
            html_out = export_html(exp, "Alice <script>")
            self.assertIn("EDITED x1", txt)
            self.assertIn("DELETED", txt)
            self.assertEqual(js["count"], 1)
            self.assertIn("&lt;script&gt;", html_out)
            self.assertIn("Edit history (1)", html_out)

            # Backup
            bk = db.backup_to(Path(td) / "bk.db")
            self.assertTrue(bk.exists())
            db.close()

    def test_reminders_and_notes(self):
        with tempfile.TemporaryDirectory() as td:
            db = ArchiverDB(str(Path(td) / "test.db"))
            rid = db.add_reminder("past task", int(time.time()) - 10)
            db.add_reminder("future task", int(time.time()) + 3600)
            due = db.due_reminders()
            self.assertEqual([r["id"] for r in due], [rid])
            db.mark_reminder_done(rid)
            self.assertEqual(db.due_reminders(), [])
            self.assertEqual(len(db.list_reminders()), 1)

            db.set_note("WiFi", "Pass123")
            self.assertEqual(db.get_note("wifi")["content"], "Pass123")
            self.assertEqual(len(db.list_notes("wi")), 1)
            self.assertEqual(db.delete_note("wifi"), 1)
            db.close()


class TestArchiverAsync(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.base = Path(self.td.name)
        self.cfg_path = self.base / "config.json"
        self.cfg = {
            "api_id": 1,
            "api_hash": "abc",
            "phone": "+10000000000",
            "media_dir": "media",
            "notify_on_delete": True,
            "notify_on_edit": True,
            "notify_on_view_once": True,
            "notify_saved_deletes": False,
        }
        self.cfg_path.write_text(json.dumps(self.cfg), encoding="utf-8")
        self.db = ArchiverDB(str(self.base / "archive.db"))

        self.client = MagicMock()
        self.next_msg_id = 5000
        self.sent_messages = []
        self.sent_files = []

        async def fake_send_message(target, text, **kwargs):
            self.next_msg_id += 1
            m = SimpleNamespace(id=self.next_msg_id, text=text, out=True, media=None)
            self.sent_messages.append((target, text, m))
            return m

        async def fake_send_file(target, path, **kwargs):
            self.next_msg_id += 1
            m = SimpleNamespace(id=self.next_msg_id, text=kwargs.get("caption", ""), out=True, media=MagicMock())
            self.sent_files.append((target, path, kwargs, m))
            return m

        async def fake_download(msg, file=None):
            p = Path(file)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"fake-media-bytes")
            return str(p)

        self.client.send_message = AsyncMock(side_effect=fake_send_message)
        self.client.send_file = AsyncMock(side_effect=fake_send_file)
        self.client.download_media = AsyncMock(side_effect=fake_download)

        self.arch = Archiver(
            self.client,
            self.db,
            self.cfg,
            me_id=100,
            base_dir=self.base,
            config_path=self.cfg_path,
        )

    async def asyncTearDown(self):
        self.db.close()
        self.td.cleanup()

    def _make_event(self, chat_id, msg_id, text=None, out=False, media=None, is_private=True, sender_bot=False, grouped_id=None, is_reply=False, reply_msg=None):
        chat = SimpleNamespace(id=chat_id, username=f"user{chat_id}", first_name=f"User{chat_id}", last_name="", phone=None)
        sender = SimpleNamespace(id=100 if out else chat_id, bot=sender_bot)
        msg = SimpleNamespace(
            id=msg_id,
            text=text,
            out=out,
            date=dt.datetime.now(),
            media=media,
            entities=[],
            grouped_id=grouped_id,
            reply_to=None,
            reply_to_msg_id=None,
            is_reply=is_reply,
        )
        ev = MagicMock()
        ev.is_private = is_private
        ev.chat_id = chat_id
        ev.sender_id = sender.id
        ev.sender = sender
        ev.chat = chat
        ev.message = msg

        async def fake_reply(reply_text, **kwargs):
            self.next_msg_id += 1
            rm = SimpleNamespace(id=self.next_msg_id, text=reply_text, out=True, media=None)
            # Simulate Telethon race: on_new fires BEFORE reply() returns!
            race_ev = self._make_event(chat_id, rm.id, text=reply_text, out=True)
            await self.arch.on_new(race_ev)
            self.sent_messages.append((chat_id, reply_text, rm))
            return rm

        ev.reply = AsyncMock(side_effect=fake_reply)
        ev.get_reply_message = AsyncMock(return_value=reply_msg)
        return ev

    async def test_dm_archive_view_once_edit_delete_and_race_guard(self):
        # 1. Incoming view-once photo in DM from peer 202
        vo_media = MessageMediaPhoto(
            photo=Photo(id=1, access_hash=1, file_reference=b"", date=dt.datetime.now(), sizes=[PhotoSizeEmpty(type="s")], dc_id=1),
            ttl_seconds=5,
        )
        ev1 = self._make_event(202, 11, text="look fast", media=vo_media)
        await self.arch.on_new(ev1)

        row = self.db.get_message(202, 11)
        self.assertIsNotNone(row)
        self.assertEqual(row["is_view_once"], 1)
        self.assertIn("VO-", row["media_path"])
        # View-once alert sent to Saved Messages (100)
        self.assertEqual(len(self.sent_files), 1)
        self.assertEqual(self.sent_files[0][0], 100)

        # 2. Edit message 11 -> records edit + sends alert
        ev_edit = self._make_event(202, 11, text="look fast edited")
        await self.arch.on_edit(ev_edit)
        self.assertEqual(len(self.db.get_edit_history(202, 11)), 1)
        self.assertTrue(any("Message edited" in txt for _, txt, _ in self.sent_messages))

        # 3. Delete message 11 -> flags deleted + sends alert with recovered media
        del_ev = SimpleNamespace(chat_id=None, deleted_ids=[11], deleted_id=11)
        await self.arch.on_deleted(del_ev)
        row_after = self.db.get_message(202, 11)
        self.assertEqual(row_after["is_deleted"], 1)
        self.assertEqual(len(self.sent_files), 2)

        # 4. Command in Saved Messages triggers race-condition reply; reply must NOT be archived
        cmd_ev = self._make_event(100, 90, text="/stats", out=True)
        await self.arch.on_cmd(cmd_ev)
        self.assertTrue(any("Archive Stats" in txt for _, txt, _ in self.sent_messages))
        self.assertIsNone(self.db.get_message(100, self.next_msg_id))

        # 5. Unauthorized command in DM 202 must be ignored
        bad_cmd = self._make_event(202, 91, text="/stats", out=False)
        before_count = len(self.sent_messages)
        await self.arch.on_cmd(bad_cmd)
        self.assertEqual(len(self.sent_messages), before_count)

    async def test_commands_notes_reminders_settings_export_backup(self):
        # Seed a message
        await self.arch.on_new(self._make_event(303, 55, text="hello personal bot"))

        # /note & /notes
        await self.arch.on_cmd(self._make_event(100, 101, text="/note todo buy milk", out=True))
        await self.arch.on_cmd(self._make_event(100, 102, text="/note todo", out=True))
        self.assertTrue(any("buy milk" in txt for _, txt, _ in self.sent_messages))

        # /remind & check_due_reminders
        await self.arch.on_cmd(self._make_event(100, 103, text="/remind 1s ping me", out=True))
        self.db.conn.execute("UPDATE reminders SET fire_at=1")
        self.db.conn.commit()
        fired = await self.arch.check_due_reminders()
        self.assertEqual(fired, 1)
        self.assertTrue(any("Reminder #" in txt for _, txt, _ in self.sent_messages))

        # /set persists to config.json
        await self.arch.on_cmd(self._make_event(100, 104, text="/set notify_on_edit off", out=True))
        self.assertFalse(self.arch.notify_on_edit)
        reloaded = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertFalse(reloaded["notify_on_edit"])

        # /export & /backup
        await self.arch.on_cmd(self._make_event(100, 105, text="/export 303 html", out=True))
        await self.arch.on_cmd(self._make_event(100, 106, text="/backup", out=True))
        export_files = [p for _, p, _, _ in self.sent_files if str(p).endswith(".html")]
        backup_files = [p for _, p, _, _ in self.sent_files if str(p).endswith(".db.gz")]
        self.assertEqual(len(export_files), 1)
        self.assertEqual(len(backup_files), 1)
        with gzip.open(backup_files[0], "rb") as fh:
            self.assertTrue(fh.read(15).startswith(b"SQLite format 3"))

    async def test_link_extract_album_and_text_only(self):
        ch = SimpleNamespace(id=777, title="Cool Channel", username="coolchan")
        self.client.get_entity = AsyncMock(return_value=ch)

        photo1 = MessageMediaPhoto(
            photo=Photo(id=1, access_hash=1, file_reference=b"", date=dt.datetime.now(), sizes=[PhotoSizeEmpty(type="s")], dc_id=1)
        )
        m1 = SimpleNamespace(id=10, text="album cap", media=photo1, grouped_id=999, date=dt.datetime.now())
        m2 = SimpleNamespace(id=11, text="", media=photo1, grouped_id=999, date=dt.datetime.now())
        m3 = SimpleNamespace(id=12, text="other", media=photo1, grouped_id=111, date=dt.datetime.now())

        async def fake_get_messages(entity, ids=None):
            if isinstance(ids, int):
                if ids == 10:
                    return m1
                if ids == 50:
                    return SimpleNamespace(id=50, text="Restricted text post", media=MessageMediaWebPage(webpage=MagicMock()), grouped_id=None, date=dt.datetime.now())
                return None
            return [m1, m2, m3]

        self.client.get_messages = AsyncMock(side_effect=fake_get_messages)

        # Album link
        ev_album = self._make_event(100, 200, text="/get https://t.me/coolchan/10", out=True)
        await self.arch.on_cmd(ev_album)
        album_sends = [s for s in self.sent_files if isinstance(s[1], list)]
        self.assertEqual(len(album_sends), 1)
        self.assertEqual(len(album_sends[0][1]), 2)

        # Text-only restricted post
        ev_text = self._make_event(100, 201, text="/get https://t.me/coolchan/50", out=True)
        await self.arch.on_cmd(ev_text)
        self.assertTrue(any("Restricted text post" in txt for _, txt, _ in self.sent_messages))

    async def test_forward_dm_video_and_link_extract_video_to_own_account(self):
        me_entity = SimpleNamespace(id=100, username="meuser", phone="919999888877")
        vid_doc = Document(
            id=55,
            access_hash=55,
            file_reference=b"",
            date=dt.datetime.now(),
            mime_type="video/mp4",
            size=4096,
            dc_id=1,
            attributes=[DocumentAttributeVideo(duration=12, w=720, h=1280)],
        )
        vid_media = MessageMediaDocument(document=vid_doc)
        vo_photo = MessageMediaPhoto(
            photo=Photo(
                id=9,
                access_hash=9,
                file_reference=b"",
                date=dt.datetime.now(),
                sizes=[PhotoSizeEmpty(type="s")],
                dc_id=1,
            ),
            ttl_seconds=5,
        )
        ch = SimpleNamespace(id=888, title="Video Channel", username="vidchan")

        async def fake_get_entity(ref):
            if ref in ("me", 100):
                return me_entity
            return ch

        async def fake_get_messages(entity, ids=None):
            if isinstance(ids, int) and ids == 20:
                return SimpleNamespace(id=20, text="cool clip", media=vid_media, grouped_id=None, date=dt.datetime.now())
            return []

        self.client.get_entity = AsyncMock(side_effect=fake_get_entity)
        self.client.get_messages = AsyncMock(side_effect=fake_get_messages)

        self.arch.forward_to = "me"
        self.arch._forward_entity = None
        self.arch.forward_peer_id = None
        self.arch._forward_resolve_attempted = False

        # 1. Incoming DM video -> downloaded & auto-forwarded to own running account ('me')
        await self.arch.on_new(self._make_event(202, 301, text="watch this", media=vid_media))
        row = self.db.get_message(202, 301)
        self.assertIsNotNone(row)
        self.assertEqual(row["media_type"], "video")
        self.assertEqual(len(self.sent_files), 1)
        self.assertEqual(self.sent_files[0][0], me_entity)
        self.assertTrue(self.sent_files[0][2].get("supports_streaming"))

        # 2. View-once DM photo when forward_to='me' -> sent ONCE (no duplicate forward)
        await self.arch.on_new(self._make_event(202, 302, text="secret", media=vo_photo))
        self.assertEqual(len(self.sent_files), 2)

        # 3. Putting a plain t.me video link in own Saved Messages auto-downloads & sends video there
        sent_msg_before = len(self.sent_messages)
        await self.arch.on_new(
            self._make_event(100, 303, text="https://t.me/vidchan/20", out=True)
        )
        self.assertEqual(len(self.sent_files), 3)
        self.assertEqual(self.sent_files[2][0], me_entity)
        self.assertTrue(self.sent_files[2][2].get("supports_streaming"))
        self.assertEqual(len(self.sent_messages), sent_msg_before)

    async def test_tme_link_auto_download_only_in_own_chat(self):
        ch = SimpleNamespace(id=888, title="Chan", username="chan")
        self.client.get_entity = AsyncMock(return_value=ch)
        self.client.get_messages = AsyncMock(return_value=SimpleNamespace(id=15, text="post", media=None, grouped_id=None, date=dt.datetime.now()))

        # Even if legacy flags or forward_peer_id point to peer 202, DM links must NOT auto-download
        self.arch.extract_from_all_dms = True
        self.arch.link_sender_ids = {202}
        self.arch.admins = {202}
        self.arch.forward_peer_id = 202

        await self.arch.on_new(self._make_event(202, 401, text="check https://t.me/chan/15", out=False))
        await self.arch.on_new(self._make_event(202, 402, text="see https://t.me/chan/15", out=True))
        await self.arch.on_cmd(self._make_event(202, 403, text="/get https://t.me/chan/15", out=False))
        self.client.get_messages.assert_not_awaited()

        # In own chat (Saved Messages = 100), t.me link DOES extract
        await self.arch.on_new(self._make_event(100, 404, text="https://t.me/chan/15", out=True))
        self.client.get_messages.assert_awaited()

    async def test_own_chat_menu_save_and_forward_types(self):
        # /menu displays Save & Forward Config Menu in own chat
        await self.arch.on_cmd(self._make_event(100, 601, text="/menu", out=True))
        menu_msgs = [(t, m) for _, t, m in self.sent_messages if "Self Config — Save & Forward Menu" in t]
        self.assertTrue(menu_msgs)
        menu_msg_id = menu_msgs[-1][1].id

        # Reply "1" to menu message -> toggles save_media OFF and persists
        self.assertTrue(self.arch.save_media)
        rep_ev = self._make_event(100, 602, text="1", out=True, is_reply=True)
        rep_ev.message.reply_to_msg_id = menu_msg_id
        await self.arch.on_new(rep_ev)
        self.assertFalse(self.arch.save_media)

        # /savetype & /forwardtype & /forwardto
        await self.arch.on_cmd(self._make_event(100, 603, text="/savetype photo voice", out=True))
        self.assertTrue(self.arch.save_media)
        self.assertEqual(self.arch.save_media_types, {"photo", "voice"})

        await self.arch.on_cmd(self._make_event(100, 604, text="/savetype +doc -voice", out=True))
        self.assertEqual(self.arch.save_media_types, {"photo", "document"})

        await self.arch.on_cmd(self._make_event(100, 605, text="/forwardtype video voice", out=True))
        self.assertEqual(self.arch.forward_media_types, {"video", "voice"})

        await self.arch.on_cmd(self._make_event(100, 606, text="/forwardto me", out=True))
        self.assertEqual(self.arch.forward_to, "me")

        reloaded = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(reloaded["save_media_types"], ["document", "photo"])
        self.assertEqual(reloaded["forward_media_types"], ["video", "voice"])
        self.assertEqual(reloaded["forward_to"], "me")

        # /menu from another user DM is ignored
        before = len(self.sent_messages)
        await self.arch.on_cmd(self._make_event(202, 607, text="/menu", out=False))
        self.assertEqual(len(self.sent_messages), before)

    async def test_interactive_menu_submenus_and_single_commands(self):
        # 1. Open /menu -> send '5' (no reply needed while active) -> opens Save Types submenu -> send '4' (photo video voice)
        await self.arch.on_cmd(self._make_event(100, 701, text="/menu", out=True))
        await self.arch.on_new(self._make_event(100, 702, text="5", out=True))
        self.assertTrue(any("What Media Types to Save?" in t for _, t, _ in self.sent_messages))
        await self.arch.on_new(self._make_event(100, 703, text="4", out=True))
        self.assertEqual(self.arch.save_media_types, {"photo", "video", "voice"})

        # 2. Send '7' -> opens Forward Target submenu -> send '1' (me)
        await self.arch.on_new(self._make_event(100, 704, text="7", out=True))
        self.assertTrue(any("Where Should It Forward?" in t for _, t, _ in self.sent_messages))
        await self.arch.on_new(self._make_event(100, 705, text="1", out=True))
        self.assertEqual(self.arch.forward_to, "me")

        # 3. Exit menu with '0'
        await self.arch.on_new(self._make_event(100, 706, text="0", out=True))
        self.assertIsNone(self.arch._menu_stage)

        # 4. Single short commands (/m1, /save, /fwd)
        await self.arch.on_cmd(self._make_event(100, 707, text="/m1", out=True))
        self.assertFalse(self.arch.save_media)
        await self.arch.on_cmd(self._make_event(100, 708, text="/save all", out=True))
        self.assertTrue(self.arch.save_media)
        self.assertIn("document", self.arch.save_media_types)
        await self.arch.on_cmd(self._make_event(100, 709, text="/fwd video", out=True))
        self.assertEqual(self.arch.forward_media_types, {"video"})
        await self.arch.on_cmd(self._make_event(100, 710, text="/fwd off", out=True))
        self.assertIsNone(self.arch.forward_to)


if __name__ == "__main__":
    unittest.main()

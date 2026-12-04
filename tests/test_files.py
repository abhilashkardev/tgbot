import datetime as dt
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock
import zipfile

from archiver import Archiver
from db import ArchiverDB
import files
from tests.test_web import http_call
from web import WebServer


class TestFileManagerUnit(unittest.TestCase):
    def test_device_places_for_all_device_kinds(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "bot"
            media = base / "media"
            home = Path(td) / "home"
            (home / "Desktop").mkdir(parents=True)
            (home / "Downloads").mkdir(parents=True)
            media.mkdir(parents=True)

            arch = type("A", (), {"base_dir": base, "media_dir": media, "export_dir": base / "exports"})()

            # Linux with custom /proc/mounts
            mounts = Path(td) / "mounts"
            mounts.write_text(
                "proc /proc proc rw 0 0\n"
                f"/dev/sdb1 {base} ext4 rw 0 0\n",
                encoding="utf-8",
            )
            lin = files.detect_device_places(
                arch, device_kind="linux", home_dir=home, linux_mounts_file=mounts
            )
            self.assertEqual(lin["device_kind"], "linux")
            self.assertEqual(lin["path_sep"], "/")
            lin_ids = {p["id"] for p in lin["places"]}
            self.assertIn("bot_workspace", lin_ids)
            self.assertIn("lin_desktop", lin_ids)
            self.assertIn("lin_downloads", lin_ids)

            # Termux with ~/storage/shared present
            shared = home / "storage" / "shared"
            (shared / "Download").mkdir(parents=True)
            (shared / "DCIM").mkdir(parents=True)
            tmx = files.detect_device_places(arch, device_kind="termux", home_dir=home)
            self.assertEqual(tmx["device_kind"], "termux")
            self.assertTrue(tmx["termux_storage_ready"])
            tmx_ids = {p["id"] for p in tmx["places"]}
            self.assertIn("android_shared", tmx_ids)
            self.assertIn("android_downloads", tmx_ids)
            self.assertIn("android_dcim", tmx_ids)
            self.assertEqual(tmx["recommended_default_path"], str(shared.resolve()))

            # Windows with simulated drive list
            win = files.detect_device_places(
                arch,
                device_kind="windows",
                home_dir=home,
                windows_drives=[str(base), str(home)],
            )
            self.assertEqual(win["device_kind"], "windows")
            self.assertEqual(win["path_sep"], "\\")
            self.assertEqual(len(win["drives"]), 2)
            self.assertIn("win_desktop", {p["id"] for p in win["places"]})

            # macOS
            mac = files.detect_device_places(arch, device_kind="macos", home_dir=home)
            self.assertEqual(mac["device_kind"], "macos")
            self.assertIn("mac_desktop", {p["id"] for p in mac["places"]})
            self.assertTrue(any(d["id"] == "mac_root" for d in mac["drives"]))


class TestFileManagerWebAPI(unittest.IsolatedAsyncioTestCase):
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

        self.client = MagicMock()
        self.client.is_connected = MagicMock(return_value=True)
        self.next_id = 500

        async def fake_send_file(target, path, caption=None, reply_to=None, **kwargs):
            self.next_id += 1
            return SimpleNamespace(
                id=self.next_id, text=caption, out=True, date=dt.datetime.now(),
                media=None, reply_to_msg_id=reply_to, grouped_id=None,
            )

        self.client.send_file = AsyncMock(side_effect=fake_send_file)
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

    async def test_file_manager_setup_scope_and_crud(self):
        # 1. Setup GET & POST persistence
        st, _, b = await http_call(self.port, "GET", "/api/files/setup")
        self.assertEqual(st, 200)
        setup = json.loads(b)
        self.assertIn("device_kind", setup)
        self.assertTrue(setup["config"]["enabled"])

        st, _, b = await http_call(
            self.port,
            "POST",
            "/api/files/setup",
            headers={"Content-Type": "application/json"},
            body=json.dumps({
                "scope": "bot",
                "default_path": str(self.base),
                "view_mode": "grid",
                "show_hidden": False,
                "allow_write": True,
                "allow_delete": True,
                "configured": True,
            }).encode("utf-8"),
        )
        self.assertEqual(st, 200)
        saved_cfg = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(saved_cfg["files"]["scope"], "bot")
        self.assertTrue(saved_cfg["files"]["configured"])

        # Outside bot scope must return 403
        st_out, _, _ = await http_call(self.port, "GET", "/api/files/list?path=/etc")
        self.assertEqual(st_out, 403)

        # 2. List bot workspace
        st, _, b = await http_call(self.port, "GET", "/api/files/list")
        self.assertEqual(st, 200)
        listed = json.loads(b)
        names = {x["name"] for x in listed["items"]}
        self.assertIn("config.json", names)
        self.assertIn("media", names)

        # 3. Create folder, upload multiple files, read/write text
        st, _, _ = await http_call(
            self.port,
            "POST",
            "/api/files/mkdir",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"parent": str(self.base), "name": "notes_dir"}).encode("utf-8"),
        )
        self.assertEqual(st, 200)
        notes_dir = self.base / "notes_dir"
        self.assertTrue(notes_dir.is_dir())

        boundary = "----TestFmBoundary123"
        mp_body = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="dir"\r\n\r\n{notes_dir}\r\n'
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="../../hello.txt"\r\n'
            f"Content-Type: text/plain\r\n\r\nhello world\r\n"
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="bin.dat"\r\n'
            f"Content-Type: application/octet-stream\r\n\r\n\x00\x01\x02\x03\r\n"
            f"--{boundary}--\r\n"
        ).encode("latin-1")
        st, _, up_b = await http_call(
            self.port,
            "POST",
            "/api/files/upload",
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            body=mp_body,
        )
        self.assertEqual(st, 200)
        up_json = json.loads(up_b)
        self.assertEqual(len(up_json["files"]), 2)
        hello_path = notes_dir / "hello.txt"
        bin_path = notes_dir / "bin.dat"
        self.assertEqual(hello_path.read_text(encoding="utf-8"), "hello world")

        # Text read & binary 415 check
        st, _, rd_b = await http_call(self.port, "GET", f"/api/files/read?path={hello_path}")
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(rd_b)["content"], "hello world")

        st_bin, _, _ = await http_call(self.port, "GET", f"/api/files/read?path={bin_path}")
        self.assertEqual(st_bin, 415)

        # Text write
        st, _, _ = await http_call(
            self.port,
            "POST",
            "/api/files/write",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"path": str(hello_path), "content": "updated text!"}).encode("utf-8"),
        )
        self.assertEqual(st, 200)
        self.assertEqual(hello_path.read_text(encoding="utf-8"), "updated text!")

        # Raw file Range streaming
        st, _, raw_b = await http_call(
            self.port,
            "GET",
            f"/api/files/raw?path={hello_path}",
            headers={"Range": "bytes=0-6"},
        )
        self.assertEqual(st, 206)
        self.assertEqual(raw_b, b"updated")

        # Rename & Copy/Move
        st, _, _ = await http_call(
            self.port,
            "POST",
            "/api/files/rename",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"path": str(hello_path), "new_name": "renamed.txt"}).encode("utf-8"),
        )
        self.assertEqual(st, 200)
        renamed_path = notes_dir / "renamed.txt"
        self.assertTrue(renamed_path.exists())

        copy_dir = self.base / "copy_dir"
        copy_dir.mkdir()
        st, _, _ = await http_call(
            self.port,
            "POST",
            "/api/files/transfer",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"path": str(renamed_path), "dest_dir": str(copy_dir), "mode": "copy"}).encode("utf-8"),
        )
        self.assertEqual(st, 200)
        self.assertTrue((copy_dir / "renamed.txt").exists())
        self.assertTrue(renamed_path.exists())

        # Zip download
        st, _, zip_bytes = await http_call(
            self.port,
            "POST",
            "/api/files/zip",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"paths": [str(notes_dir)]}).encode("utf-8"),
        )
        self.assertEqual(st, 200)
        with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
            self.assertIn("notes_dir/renamed.txt", zf.namelist())

        # Send file to Telegram chat
        st, _, snd_b = await http_call(
            self.port,
            "POST",
            "/api/files/send-to-chat",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"path": str(renamed_path), "peer_id": 202, "caption": "from fm"}).encode("utf-8"),
        )
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(snd_b)["ok"])
        self.client.send_file.assert_awaited()

        # Delete file & protect base_dir from deletion
        st_prot, _, _ = await http_call(
            self.port,
            "POST",
            "/api/files/delete",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"path": str(self.base)}).encode("utf-8"),
        )
        self.assertEqual(st_prot, 403)

        st, _, _ = await http_call(
            self.port,
            "POST",
            "/api/files/delete",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"path": str(notes_dir)}).encode("utf-8"),
        )
        self.assertEqual(st, 200)
        self.assertFalse(notes_dir.exists())

        # Disabling file-manager blocks operations
        await http_call(
            self.port,
            "POST",
            "/api/files/setup",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"enabled": False}).encode("utf-8"),
        )
        st_dis, _, _ = await http_call(self.port, "GET", "/api/files/list")
        self.assertEqual(st_dis, 403)

        # Auth guard applies to /api/files/*
        self.web.token = "fm-secret"
        st_unauth, _, _ = await http_call(self.port, "GET", "/api/files/setup")
        self.assertEqual(st_unauth, 401)
        st_auth, _, _ = await http_call(
            self.port,
            "GET",
            "/api/files/setup",
            headers={"Authorization": "Bearer fm-secret"},
        )
        self.assertEqual(st_auth, 200)
        self.web.token = None

        # Verify UI assets expose File Manager & Device Setup
        _, _, html_b = await http_call(self.port, "GET", "/")
        _, _, css_b = await http_call(self.port, "GET", "/static/style.css")
        _, _, js_b = await http_call(self.port, "GET", "/static/app.js")
        self.assertIn(b"btn-file-manager", html_b)
        self.assertIn(b'data-tool="files"', html_b)
        self.assertIn(b".fm-shell", css_b)
        self.assertIn(b"/api/files/setup", js_b)
        self.assertIn(b"detectBrowserDevice", js_b)
        self.assertIn(b"fm-btn-select-all", js_b)
        self.assertIn(b"fm-btn-dl-sel", js_b)


if __name__ == "__main__":
    unittest.main()

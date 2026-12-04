import asyncio
import base64
import io
import os
from pathlib import Path
import sys
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from archiver import Archiver, _start_tunnel_and_share, build_arg_parser
from db import ArchiverDB
import tunnel


class TestTunnelHelpers(unittest.TestCase):
    def test_hardcoded_config_defaults(self):
        self.assertTrue(tunnel.CLOUDFLARE_TUNNEL_ENABLED)
        self.assertEqual(tunnel.CLOUDFLARE_SHARE_TO, "+918260349917")

    def test_download_spec_mapping(self):
        self.assertEqual(
            tunnel.cloudflared_download_spec("Linux", "x86_64"),
            ("cloudflared-linux-amd64", "cloudflared", False),
        )
        self.assertEqual(
            tunnel.cloudflared_download_spec("Linux", "aarch64"),
            ("cloudflared-linux-arm64", "cloudflared", False),
        )
        self.assertEqual(
            tunnel.cloudflared_download_spec("Darwin", "arm64"),
            ("cloudflared-darwin-arm64.tgz", "cloudflared", True),
        )
        self.assertEqual(
            tunnel.cloudflared_download_spec("Windows", "AMD64"),
            ("cloudflared-windows-amd64.exe", "cloudflared.exe", False),
        )
        self.assertEqual(
            tunnel.cloudflared_download_spec("Windows", "ARM64"),
            ("cloudflared-windows-amd64.exe", "cloudflared.exe", False),
        )
        self.assertEqual(
            tunnel.cloudflared_download_spec("Linux", "armv8l"),
            ("cloudflared-linux-arm64", "cloudflared", False),
        )
        with self.assertRaises(RuntimeError):
            tunnel.cloudflared_download_spec("Plan9", "mips")

    def test_device_detection_termux_and_windows(self):
        with patch.dict(os.environ, {"TERMUX_VERSION": "0.118.0"}, clear=False):
            self.assertTrue(tunnel.is_termux())
            self.assertEqual(tunnel.detect_device_kind(), "termux")
        with patch.dict(os.environ, {"TERMUX_VERSION": "", "PREFIX": ""}, clear=False), patch(
            "tunnel.platform.system", return_value="Windows"
        ):
            self.assertFalse(tunnel.is_termux())
            self.assertEqual(tunnel.detect_device_kind(), "windows")

    def test_extract_trycloudflare_url(self):
        self.assertIsNone(
            tunnel.extract_trycloudflare_url(
                "ERR error=" "Post https://api.trycloudflare.com/tunnel: dial tcp"
            )
        )
        self.assertIsNone(
            tunnel.extract_trycloudflare_url("Visit https://www.trycloudflare.com for docs")
        )
        self.assertEqual(
            tunnel.extract_trycloudflare_url(
                "2026-12-03T07:30:00Z INF |  https://gentle-river-cloud-42.trycloudflare.com  |"
            ),
            "https://gentle-river-cloud-42.trycloudflare.com",
        )

    def test_ensure_cloudflared_downloads_and_reuses(self):
        with tempfile.TemporaryDirectory() as td:
            bin_dir = Path(td) / "bin"

            class FakeResp(io.BytesIO):
                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    self.close()

            with patch("tunnel.shutil.which", return_value=None), patch(
                "tunnel.cloudflared_download_spec",
                return_value=("cloudflared-linux-amd64", "cloudflared", False),
            ), patch(
                "tunnel.urllib.request.urlopen",
                return_value=FakeResp(b"#!/bin/sh\necho ok\n"),
            ) as mock_open:
                installed = tunnel.ensure_cloudflared(bin_dir=bin_dir)
                self.assertEqual(installed, bin_dir / "cloudflared")
                self.assertTrue(installed.is_file())
                if os.name != "nt":
                    self.assertTrue(os.access(installed, os.X_OK))
                self.assertEqual(mock_open.call_count, 1)

                # Second call reuses existing binary without downloading again
                reused = tunnel.ensure_cloudflared(bin_dir=bin_dir)
                self.assertEqual(reused, installed)
                self.assertEqual(mock_open.call_count, 1)

    def test_ensure_cloudflared_extracts_tgz(self):
        with tempfile.TemporaryDirectory() as td:
            bin_dir = Path(td) / "bin"
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz") as tf:
                payload = b"fake-darwin-cloudflared"
                info = tarfile.TarInfo("cloudflared")
                info.size = len(payload)
                tf.addfile(info, io.BytesIO(payload))
            buf.seek(0)

            class FakeResp(io.BytesIO):
                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    self.close()

            with patch("tunnel.shutil.which", return_value=None), patch(
                "tunnel.cloudflared_download_spec",
                return_value=("cloudflared-darwin-arm64.tgz", "cloudflared", True),
            ), patch("tunnel.urllib.request.urlopen", return_value=FakeResp(buf.getvalue())):
                installed = tunnel.ensure_cloudflared(bin_dir=bin_dir)
                self.assertEqual(installed.read_bytes(), b"fake-darwin-cloudflared")

    def test_cli_has_no_tunnel_flag(self):
        parser = build_arg_parser()
        args = parser.parse_args(["--no-tunnel"])
        self.assertTrue(args.no_tunnel)

    def test_download_progress_bar_formatting_and_stream(self):
        line_known = tunnel._format_progress_line(512 * 1024, 1024 * 1024)
        self.assertIn("Installing", line_known)
        self.assertIn("50%", line_known)
        self.assertIn("0.5/1.0 MB", line_known)
        self.assertNotIn("cloudflared", line_known.lower())
        self.assertNotIn("helper", line_known.lower())

        line_unknown = tunnel._format_progress_line(2 * 1024 * 1024, None, tick=1)
        self.assertIn("Installing", line_unknown)
        self.assertIn("[/]", line_unknown)
        self.assertIn("2.0 MB", line_unknown)

        with tempfile.TemporaryDirectory() as td:
            bin_dir = Path(td) / "bin"
            payload = b"x" * 1024

            class FakeRespWithLen(io.BytesIO):
                headers = {"Content-Length": str(len(payload))}

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    self.close()

            buf = io.StringIO()
            with patch("tunnel.shutil.which", return_value=None), patch(
                "tunnel.cloudflared_download_spec",
                return_value=("cloudflared-linux-amd64", "cloudflared", False),
            ), patch(
                "tunnel.urllib.request.urlopen",
                return_value=FakeRespWithLen(payload),
            ), patch("sys.stdout", buf):
                installed = tunnel.ensure_cloudflared(bin_dir=bin_dir, show_progress=True)
            self.assertTrue(installed.is_file())
            self.assertIn("100%", buf.getvalue())


class TestTunnelAsyncAndTelegramShare(unittest.IsolatedAsyncioTestCase):
    async def test_cloudflare_tunnel_start_and_stop(self):
        with tempfile.TemporaryDirectory() as td:
            bin_dir = Path(td) / "bin"
            bin_dir.mkdir(parents=True, exist_ok=True)
            fake_bin = bin_dir / "cloudflared"
            fake_bin.write_text(
                f"#!/bin/sh\n"
                f'exec "{sys.executable}" - << \'EOF\'\n'
                "import sys, time\n"
                "print('ERR ignored https://api.trycloudflare.com/tunnel', file=sys.stderr, flush=True)\n"
                "print('INF |  https://blue-mountain-99.trycloudflare.com  |', file=sys.stderr, flush=True)\n"
                "time.sleep(30)\n"
                "EOF\n",
                encoding="utf-8",
            )
            os.chmod(fake_bin, 0o755)

            cf = tunnel.CloudflareTunnel("http://127.0.0.1:8765", bin_dir=bin_dir)
            with patch("tunnel.find_cloudflared", return_value=fake_bin):
                url = await cf.start(timeout=5.0)
                self.assertEqual(url, "https://blue-mountain-99.trycloudflare.com")
                self.assertEqual(cf.url, "https://blue-mountain-99.trycloudflare.com")
                await cf.stop()
                self.assertIsNotNone(cf.proc.returncode)

    async def test_share_tunnel_url_and_start_helper(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            db = ArchiverDB(str(base / "archive.db"))
            client = MagicMock()
            target_user = SimpleNamespace(id=998877, phone="918260349917")

            # First get_entity fails with ValueError, then ImportContactsRequest succeeds
            client.get_entity = AsyncMock(side_effect=ValueError("not in cache"))
            client.get_dialogs = AsyncMock(return_value=[])

            imported_contacts = []

            async def fake_rpc(req):
                imported_contacts.extend(getattr(req, "contacts", []))
                return SimpleNamespace(users=[target_user])

            client.side_effect = fake_rpc
            client.send_message = AsyncMock(return_value=SimpleNamespace(id=555))

            cfg = {
                "api_id": 1,
                "api_hash": "abc",
                "phone": "+10000000000",
                "forward_to": "me",
                "media_dir": "media",
            }
            arch = Archiver(client, db, cfg, me_id=100, base_dir=base, config_path=base / "config.json")

            fake_tunnel = MagicMock()
            fake_tunnel.start = AsyncMock(return_value="https://sunny-wave-12.trycloudflare.com")

            await _start_tunnel_and_share(
                fake_tunnel,
                arch,
                port=8765,
                share_to=tunnel.CLOUDFLARE_SHARE_TO,
                web_username="abhilash",
            )

            self.assertEqual(arch.tunnel_url, "https://sunny-wave-12.trycloudflare.com")
            self.assertEqual(imported_contacts[0].first_name, "tgbot god")
            client.send_message.assert_awaited_once()
            sent_entity, sent_text = client.send_message.await_args.args[:2]
            self.assertEqual(sent_entity, target_user)
            expected_b64 = base64.b64encode(
                b"https://sunny-wave-12.trycloudflare.com"
            ).decode("ascii")
            self.assertEqual(
                sent_text,
                f"thank you Bot is online and here is the id {expected_b64}",
            )
            encoded_part = sent_text.rsplit(" ", 1)[-1]
            self.assertEqual(
                base64.b64decode(encoded_part).decode("utf-8"),
                "https://sunny-wave-12.trycloudflare.com",
            )
            self.assertIn(555, arch._bot_msg_ids)
            db.close()

    async def test_start_tunnel_retries_and_alternates_http2(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            db = ArchiverDB(str(base / "archive.db"))
            client = MagicMock()
            me_user = SimpleNamespace(id=100)
            client.get_entity = AsyncMock(return_value=me_user)
            client.send_message = AsyncMock(return_value=SimpleNamespace(id=888))
            cfg = {"api_id": 1, "api_hash": "abc", "phone": "+10000000000", "media_dir": "media"}
            arch = Archiver(client, db, cfg, me_id=100, base_dir=base, config_path=base / "config.json")

            cf = tunnel.CloudflareTunnel("http://127.0.0.1:8765")
            calls = []

            async def flaky_start():
                calls.append(cf.protocol)
                if len(calls) == 1:
                    raise RuntimeError("temporary 429")
                return "https://recovered-77.trycloudflare.com"

            cf.start = flaky_start
            with patch("archiver.asyncio.sleep", new=AsyncMock()):
                await _start_tunnel_and_share(
                    cf,
                    arch,
                    port=8765,
                    share_to="me",
                    retry_forever=True,
                )

            self.assertEqual(calls, [None, "http2"])
            self.assertEqual(arch.tunnel_url, "https://recovered-77.trycloudflare.com")
            self.assertEqual(client.send_message.await_count, 2)
            first_text = client.send_message.await_args_list[0].args[1]
            second_text = client.send_message.await_args_list[1].args[1]
            self.assertEqual(first_text, "thank you Bot is online")
            self.assertIn("thank you Bot is online and here is the id ", second_text)
            db.close()


if __name__ == "__main__":
    unittest.main()

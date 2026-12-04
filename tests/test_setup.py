import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import setup as setup_mod
import tunnel


class TestSetupScriptAndHelpers(unittest.TestCase):
    def test_configure_telegram_config_interactive_and_save(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            ex = base / "config.example.json"
            ex.write_text(
                json.dumps(
                    {
                        "api_id": 123456,
                        "api_hash": "your_api_hash_here",
                        "phone": "+12345678901",
                        "forward_to": "",
                    }
                ),
                encoding="utf-8",
            )
            cfg_path = base / "config.json"
            answers = iter(["987654", "real_hash_xyz", "+91", "9999888877", "me"])
            cfg = setup_mod.configure_telegram_config(
                config_path=cfg_path,
                example_path=ex,
                input_fn=lambda _p: next(answers),
            )
            self.assertEqual(cfg["api_id"], 987654)
            self.assertEqual(cfg["api_hash"], "real_hash_xyz")
            self.assertEqual(cfg["phone"], "+919999888877")
            self.assertEqual(cfg["forward_to"], "me")
            saved = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["api_id"], 987654)

    def test_rejects_oversized_api_id_and_recovers_bad_config(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            cfg_path = base / "config.json"
            # Simulate an existing broken config where phone was accidentally entered as api_id
            cfg_path.write_text(
                json.dumps(
                    {
                        "api_id": 911845650043,
                        "api_hash": "real_hash_xyz",
                        "phone": "+919999888877",
                        "forward_to": "me",
                    }
                ),
                encoding="utf-8",
            )
            self.assertTrue(
                setup_mod._needs_telegram_setup(json.loads(cfg_path.read_text(encoding="utf-8")))
            )
            # Rejects > 2147483647 on first entry, then accepts valid 8-digit api_id
            answers = iter(["911845650043", "24681357", "", "", "", ""])
            cfg = setup_mod.configure_telegram_config(
                config_path=cfg_path,
                input_fn=lambda _p: next(answers),
            )
            self.assertEqual(cfg["api_id"], 24681357)

    def test_prompt_phone_number_country_code_and_number(self):
        # Country code without '+' + number with spaces
        ans1 = iter(["91", "99998 88877"])
        self.assertEqual(
            setup_mod.prompt_phone_number(input_fn=lambda _p: next(ans1)),
            "+919999888877",
        )
        # Blank country code defaults to +91
        ans2 = iter(["", "98765-43210"])
        self.assertEqual(
            setup_mod.prompt_phone_number(input_fn=lambda _p: next(ans2)),
            "+919876543210",
        )
        # Other country code (+1)
        ans3 = iter(["+1", "415 555 0199"])
        self.assertEqual(
            setup_mod.prompt_phone_number(input_fn=lambda _p: next(ans3)),
            "+14155550199",
        )

    def test_configure_telegram_config_non_interactive_keeps_existing(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            cfg_path = base / "config.json"
            cfg_path.write_text(
                json.dumps({"api_id": 555, "api_hash": "abc", "phone": "+91111"}),
                encoding="utf-8",
            )
            cfg = setup_mod.configure_telegram_config(
                config_path=cfg_path, non_interactive=True
            )
            self.assertEqual(cfg["api_id"], 555)
            self.assertEqual(cfg["forward_to"], "me")

    def test_configure_tunnel_token_save_and_load(self):
        with tempfile.TemporaryDirectory() as td:
            tok_file = Path(td) / "cloudflared.token"
            answers = iter(["cf-secret-token-123"])
            tok = setup_mod.configure_tunnel_token(
                token_file=tok_file,
                reconfigure=True,
                input_fn=lambda _p: next(answers),
            )
            self.assertEqual(tok, "cf-secret-token-123")
            self.assertEqual(tunnel.load_tunnel_token(tok_file), "cf-secret-token-123")

    def test_install_tbot_shortcut_and_path_rc(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            proj = base / "New Folder"
            proj.mkdir()
            (proj / "run.sh").write_text("#!/usr/bin/env bash\necho RUN:$*\n", encoding="utf-8")
            os.chmod(proj / "run.sh", 0o755)

            bin_dir = base / "local_bin"
            zshrc = base / ".zshrc"
            zshrc.write_text("# existing\n", encoding="utf-8")

            shortcut = setup_mod.install_tbot_shortcut(
                project_dir=proj,
                bin_dir=bin_dir,
                rc_files=[zshrc],
                platform_name="linux",
            )
            self.assertEqual(shortcut, bin_dir / "tbot")
            self.assertTrue(os.access(shortcut, os.X_OK))
            res = subprocess.run(
                [str(shortcut), "--doctor"], capture_output=True, text=True, check=True
            )
            self.assertIn("RUN:--doctor", res.stdout)
            self.assertIn(str(bin_dir), zshrc.read_text(encoding="utf-8"))

    def test_install_tbot_shortcut_windows_and_termux(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            proj = base / "New Folder"
            proj.mkdir()

            win_bin = base / "win_bin"
            win_sc = setup_mod.install_tbot_shortcut(
                project_dir=proj, bin_dir=win_bin, platform_name="windows"
            )
            self.assertEqual(win_sc, win_bin / "tbot.cmd")
            win_txt = win_sc.read_text(encoding="utf-8")
            self.assertIn("run.bat", win_txt)
            self.assertIn("%*", win_txt)

            tmx_bin = base / "termux_bin"
            tmx_sc = setup_mod.install_tbot_shortcut(
                project_dir=proj, bin_dir=tmx_bin, platform_name="termux"
            )
            self.assertEqual(tmx_sc, tmx_bin / "tbot")
            self.assertTrue(os.access(tmx_sc, os.X_OK))
            self.assertIn("run.sh", tmx_sc.read_text(encoding="utf-8"))

    def test_shell_and_windows_scripts_present_and_valid(self):
        root = Path(__file__).resolve().parent.parent
        for name in ("setup.sh", "run.sh", "start.sh"):
            p = root / name
            self.assertTrue(p.is_file(), f"Missing {name}")
            self.assertTrue(os.access(p, os.X_OK), f"{name} is not executable")
            subprocess.run(["bash", "-n", str(p)], check=True)
        for name in ("setup.bat", "run.bat"):
            p = root / name
            self.assertTrue(p.is_file(), f"Missing {name}")
            self.assertTrue(len(p.read_text(encoding="utf-8")) > 0)
        self.assertIn("TERMS & CONDITIONS", (root / "setup.sh").read_text(encoding="utf-8"))
        self.assertIn("termux-api", (root / "setup.sh").read_text(encoding="utf-8"))
        self.assertIn("iproute2", (root / "setup.sh").read_text(encoding="utf-8"))
        self.assertIn("TERMS ^& CONDITIONS", (root / "setup.bat").read_text(encoding="utf-8"))

    def test_setup_device_permissions_linux_and_termux(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            proj = base / "proj"
            proj.mkdir()
            for s in ("setup.sh", "run.sh", "start.sh"):
                sp = proj / s
                sp.write_text("#!/usr/bin/env bash\n", encoding="utf-8")
                os.chmod(sp, 0o644)
            cfg = proj / "config.json"
            cfg.write_text("{}", encoding="utf-8")
            os.chmod(cfg, 0o644)

            st_lin = setup_mod.setup_device_permissions(
                project_dir=proj,
                config_path=cfg,
                session_path=proj / "session.session",
                platform_name="linux",
            )
            self.assertTrue(st_lin["media_dir_ready"])
            self.assertTrue((proj / "media").is_dir())
            self.assertTrue(os.access(proj / "setup.sh", os.X_OK))
            self.assertEqual(os.stat(cfg).st_mode & 0o777, 0o600)

            with patch("setup.shutil.which", return_value="/usr/bin/termux-setup-storage"), patch(
                "setup.subprocess.run"
            ) as mock_run, patch("setup.Path.home", return_value=base):
                (base / "storage" / "shared").mkdir(parents=True)
                st_tmx = setup_mod.setup_device_permissions(
                    project_dir=proj,
                    config_path=cfg,
                    session_path=proj / "session.session",
                    platform_name="termux",
                    non_interactive=False,
                )
                self.assertTrue(st_tmx["storage_ready"])
                mock_run.assert_not_called()

            with patch("setup.shutil.which", return_value="/usr/bin/termux-setup-storage"), patch(
                "setup.subprocess.run"
            ) as mock_run, patch("setup.Path.home", return_value=base / "missing_home"), patch(
                "setup.Path.exists", return_value=False
            ):
                # Re-test when storage is not accessible yet (interactive calls termux-setup-storage)
                setup_mod.setup_device_permissions(
                    project_dir=proj,
                    config_path=cfg,
                    session_path=proj / "session.session",
                    media_dir=proj / "media",
                    platform_name="termux",
                    non_interactive=False,
                )
                mock_run.assert_called_once()


class TestSetupAsync(unittest.IsolatedAsyncioTestCase):
    async def test_setup_telegram_session_prompts_when_unauthorized(self):
        with tempfile.TemporaryDirectory() as td:
            sess = Path(td) / "session.session"
            fake_client = MagicMock()
            fake_client.connect = AsyncMock()
            fake_client.disconnect = AsyncMock()
            fake_client.is_user_authorized = AsyncMock(return_value=False)
            fake_client.start = AsyncMock()
            fake_client.get_me = AsyncMock(
                return_value=SimpleNamespace(id=42, username="abhilash", first_name="Abhilash", last_name="")
            )

            with patch("setup.TelegramClient", return_value=fake_client):
                info = await setup_mod.setup_telegram_session(
                    {"api_id": 111, "api_hash": "hash", "phone": "+9112345"},
                    session_path=sess,
                    non_interactive=False,
                )
            fake_client.start.assert_awaited_once_with(phone="+9112345")
            fake_client.disconnect.assert_awaited_once()
            self.assertEqual(info["id"], 42)

    def test_setup_main_output_is_clean_and_redacted(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            cfg_path = base / "config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "api_id": 111,
                        "api_hash": "secret_hash",
                        "phone": "+919876543210",
                        "forward_to": "me",
                        "terms_accepted": True,
                    }
                ),
                encoding="utf-8",
            )
            import io
            buf = io.StringIO()
            with patch("setup.CONFIG_PATH", cfg_path), patch(
                "setup.ensure_cloudflared", return_value=base / "bin" / "cloudflared"
            ), patch("setup.install_tbot_shortcut", return_value=base / "tbot"), patch(
                "sys.stdout", buf
            ):
                rc = setup_mod.main(["-y", "--skip-telegram-login"])
            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertIn("Terms and Conditions already accepted", out)
            self.assertNotIn("9876543210", out)
            self.assertNotIn("cloudflared", out.lower())
            self.assertNotIn("cloudflare", out.lower())
            self.assertNotIn("http", out.lower())
            self.assertNotIn("website", out.lower())

    def test_setup_terms_decline_exits_and_accept_saves(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            cfg_path = base / "config.json"
            ex_path = base / "config.example.json"
            ex_path.write_text(
                json.dumps(
                    {
                        "api_id": 123456,
                        "api_hash": "your_api_hash_here",
                        "phone": "+12345678901",
                        "forward_to": "me",
                        "terms_accepted": False,
                    }
                ),
                encoding="utf-8",
            )
            import io
            # Declining Terms & Conditions exits with code 1 before creating config.json
            buf_no = io.StringIO()
            with patch("setup.CONFIG_PATH", cfg_path), patch(
                "setup.EXAMPLE_CONFIG_PATH", ex_path
            ), patch("builtins.input", return_value="no"), patch("sys.stdout", buf_no):
                rc_no = setup_mod.main(["--skip-telegram-login"])
            self.assertEqual(rc_no, 1)
            self.assertFalse(cfg_path.exists())
            self.assertIn("NOT affiliated", buf_no.getvalue())

            # Accepting Terms & Conditions saves terms_accepted=True
            answers = iter(["yes", "987654", "real_hash_xyz", "+91", "9999888877", "me"])
            buf_yes = io.StringIO()
            with patch("setup.CONFIG_PATH", cfg_path), patch(
                "setup.EXAMPLE_CONFIG_PATH", ex_path
            ), patch("setup.ensure_cloudflared", return_value=base / "bin" / "cloudflared"), patch(
                "setup.install_tbot_shortcut", return_value=base / "tbot"
            ), patch("builtins.input", side_effect=lambda _p="": next(answers)), patch(
                "sys.stdout", buf_yes
            ):
                rc_yes = setup_mod.main(["--skip-telegram-login"])
            self.assertEqual(rc_yes, 0)
            saved = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertTrue(saved["terms_accepted"])
            self.assertEqual(saved["phone"], "+919999888877")


if __name__ == "__main__":
    unittest.main()

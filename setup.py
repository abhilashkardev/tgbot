#!/usr/bin/env python3
"""Interactive & automated setup for Telegram Archiver, cloudflared, and 'tbot' CLI shortcut."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
from typing import Callable

from telethon import TelegramClient

from tunnel import (
    CLOUDFLARE_BIN_DIR,
    CLOUDFLARE_TOKEN_FILE,
    detect_device_kind,
    ensure_cloudflared,
    load_tunnel_token,
)
from utils import ensure_terms_accepted

DEFAULT_FORWARD_TO = "me"

SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG_PATH = SCRIPT_DIR / "config.json"
EXAMPLE_CONFIG_PATH = SCRIPT_DIR / "config.example.json"
SESSION_PATH = SCRIPT_DIR / "session.session"

_PLACEHOLDER_API_HASHES = {"", "your_api_hash_here"}
_PLACEHOLDER_PHONES = {"", "+12345678901"}
_MAX_TELEGRAM_API_ID = 2_147_483_647


def _is_valid_api_id(val: object) -> bool:
    return (
        isinstance(val, int)
        and not isinstance(val, bool)
        and 1 <= val <= _MAX_TELEGRAM_API_ID
        and val != 123456
    )


def _prompt_value(
    label: str,
    current: str = "",
    secret: bool = False,
    input_fn: Callable[[str], str] | None = None,
) -> str:
    fn = input_fn if input_fn is not None else input
    hint = f" [{('*' * 6) if (secret and current) else current}]" if current else ""
    raw = fn(f"{label}{hint}: ").strip()
    return raw if raw else current


def _needs_telegram_setup(cfg: dict) -> bool:
    api_id = cfg.get("api_id")
    api_hash = str(cfg.get("api_hash") or "").strip()
    phone = str(cfg.get("phone") or "").strip()
    return (
        not _is_valid_api_id(api_id)
        or api_hash in _PLACEHOLDER_API_HASHES
        or phone in _PLACEHOLDER_PHONES
    )


def prompt_phone_number(
    current: str = "",
    input_fn: Callable[[str], str] | None = None,
) -> str:
    """Prompt separately for country code and local phone number, returning E.164 format."""
    has_current = bool(current and current not in _PLACEHOLDER_PHONES)
    if has_current:
        print(f"Current Telegram phone: {current} (press Enter on both prompts to keep it)")
    default_cc = "" if has_current else "+91"

    while True:
        cc_raw = _prompt_value("1. Country code (e.g. +91)", default_cc, input_fn=input_fn)
        if has_current and not cc_raw:
            cc = ""
            break
        cc_digits = re.sub(r"\D", "", cc_raw)
        if 1 <= len(cc_digits) <= 4:
            cc = f"+{cc_digits}"
            break
        print("Please enter a valid country code (e.g. +91 or 91).")

    while True:
        num_raw = _prompt_value("2. Phone number (without country code)", "", input_fn=input_fn)
        if has_current and not cc and not num_raw:
            return current
        num_digits = re.sub(r"\D", "", num_raw)
        if num_digits:
            if num_raw.strip().startswith("+"):
                return f"+{num_digits}"
            chosen_cc = cc or "+91"
            return f"{chosen_cc}{num_digits}"
        print("Phone number cannot be empty.")


def configure_telegram_config(
    config_path: Path = CONFIG_PATH,
    example_path: Path = EXAMPLE_CONFIG_PATH,
    non_interactive: bool = False,
    reconfigure: bool = False,
    input_fn: Callable[[str], str] | None = None,
    terms_accepted: bool | None = None,
) -> dict:
    """Load, optionally prompt for, and persist Telegram credentials in config.json."""
    if config_path.exists():
        cfg = json.loads(config_path.read_text(encoding="utf-8"))
    elif example_path.exists():
        cfg = json.loads(example_path.read_text(encoding="utf-8"))
    else:
        cfg = {}

    needs_prompt = _needs_telegram_setup(cfg) or reconfigure
    if needs_prompt:
        if non_interactive and _needs_telegram_setup(cfg):
            setup_hint = "setup.bat" if detect_device_kind() == "windows" else "./setup.sh"
            raise RuntimeError(
                f"{config_path} is missing valid api_id, api_hash, or phone. "
                f"Run {setup_hint} interactively to configure Telegram credentials."
            )
        if not non_interactive:
            print("Configure Telegram API credentials (from https://my.telegram.org):")
            cur_id = str(cfg.get("api_id") or "")
            if not cur_id.isdigit() or not _is_valid_api_id(int(cur_id)):
                cur_id = ""
            while True:
                val = _prompt_value("Telegram api_id", cur_id, input_fn=input_fn)
                if val.isdigit() and 1 <= int(val) <= _MAX_TELEGRAM_API_ID:
                    cfg["api_id"] = int(val)
                    break
                print(
                    f"Invalid api_id (must be 1 to {_MAX_TELEGRAM_API_ID} from "
                    "https://my.telegram.org, not your phone number)."
                )

            cur_hash = str(cfg.get("api_hash") or "")
            if cur_hash in _PLACEHOLDER_API_HASHES:
                cur_hash = ""
            while True:
                val = _prompt_value("Telegram api_hash", cur_hash, secret=True, input_fn=input_fn)
                if val:
                    cfg["api_hash"] = val
                    break
                print("api_hash cannot be empty.")

            cur_phone = str(cfg.get("phone") or "")
            if cur_phone in _PLACEHOLDER_PHONES:
                cur_phone = ""
            cfg["phone"] = prompt_phone_number(cur_phone, input_fn=input_fn)

            cur_fwd = str(cfg.get("forward_to") or DEFAULT_FORWARD_TO)
            cfg["forward_to"] = _prompt_value(
                "Forward target ('me' = own Saved Messages)",
                cur_fwd,
                input_fn=input_fn,
            )
    elif not cfg.get("forward_to"):
        cfg["forward_to"] = DEFAULT_FORWARD_TO

    if terms_accepted is not None:
        cfg["terms_accepted"] = bool(terms_accepted)

    config_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = config_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(config_path)
    return cfg


def configure_tunnel_token(
    token_file: Path = CLOUDFLARE_TOKEN_FILE,
    non_interactive: bool = False,
    reconfigure: bool = False,
    input_fn: Callable[[str], str] = input,
) -> str:
    """Optionally save a Cloudflare named-tunnel token (blank uses free quick tunnel)."""
    current = load_tunnel_token(token_file)
    if non_interactive or not reconfigure:
        return current

    val = _prompt_value(
        "Cloudflare Tunnel token (leave blank for automatic trycloudflare.com URL)",
        current,
        secret=True,
        input_fn=input_fn,
    ).strip()
    if val:
        token_file.write_text(val + "\n", encoding="utf-8")
        if os.name != "nt":
            os.chmod(token_file, 0o600)
        return val
    if token_file.exists():
        token_file.unlink()
    return ""


async def setup_telegram_session(
    cfg: dict,
    session_path: Path = SESSION_PATH,
    non_interactive: bool = False,
) -> dict | None:
    """Verify or interactively create the Telethon session file."""
    client = TelegramClient(str(session_path), int(cfg["api_id"]), str(cfg["api_hash"]))
    await client.connect()
    try:
        authorized = await client.is_user_authorized()
        if not authorized:
            if non_interactive:
                print(
                    "[setup] Telegram session not authorized yet; run ./setup.sh interactively "
                    "(or run tbot) to enter your login code."
                )
                return None
            await client.start(phone=str(cfg["phone"]))
        me = await client.get_me()
        info = {
            "id": me.id,
            "username": getattr(me, "username", None),
            "name": f"{getattr(me, 'first_name', '') or ''} {getattr(me, 'last_name', '') or ''}".strip(),
        }
        print("[setup] Telegram session ready.")
        return info
    finally:
        await client.disconnect()


def _add_windows_user_path(bin_dir: Path) -> bool:
    """Persist bin_dir in the Windows User PATH environment variable."""
    if os.name != "nt":
        return False
    try:
        import ctypes
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_READ | winreg.KEY_SET_VALUE
        ) as key:
            try:
                cur_path, reg_type = winreg.QueryValueEx(key, "Path")
            except FileNotFoundError:
                cur_path, reg_type = "", winreg.REG_EXPAND_SZ
            entries = [p for p in cur_path.split(";") if p]
            target = str(bin_dir)
            if any(p.rstrip("\\/").lower() == target.rstrip("\\/").lower() for p in entries):
                return False
            new_path = ";".join([*entries, target]) if entries else target
            winreg.SetValueEx(key, "Path", 0, reg_type, new_path)
        ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, "Environment", 0x0002, 2000, None)
        return True
    except Exception:  # noqa: BLE001
        return False


def _default_shortcut_bin_dir(platform_name: str) -> Path:
    if platform_name == "windows":
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            return Path(local_app) / "tbot" / "bin"
        return Path.home() / ".local" / "bin"
    if platform_name == "termux":
        prefix = os.environ.get("PREFIX") or "/data/data/com.termux/files/usr"
        return Path(prefix) / "bin"
    return Path.home() / ".local" / "bin"


def install_tbot_shortcut(
    project_dir: Path = SCRIPT_DIR,
    bin_dir: Path | None = None,
    rc_files: list[Path] | None = None,
    platform_name: str | None = None,
) -> Path:
    """Install the 'tbot' terminal shortcut for Linux, Termux, Windows, or macOS."""
    plat = (platform_name or detect_device_kind()).strip().lower()
    proj = Path(project_dir).resolve()
    target_bin_dir = Path(bin_dir) if bin_dir is not None else _default_shortcut_bin_dir(plat)
    target_bin_dir.mkdir(parents=True, exist_ok=True)

    if plat == "windows":
        runner = proj / "run.bat"
        shortcut = target_bin_dir / "tbot.cmd"
        shortcut.write_text(f'@echo off\r\ncall "{runner}" %*\r\n', encoding="utf-8")
        if _add_windows_user_path(target_bin_dir):
            print("[setup] Added shortcut to Windows User PATH (reopen terminal to use 'tbot').")
        return shortcut

    runner = proj / "run.sh"
    shortcut = target_bin_dir / "tbot"
    if plat == "termux":
        bash_bin = shutil.which("bash") or f"{os.environ.get('PREFIX', '/data/data/com.termux/files/usr')}/bin/bash"
        shebang = f"#!{bash_bin}"
    else:
        shebang = "#!/usr/bin/env bash"
    script_body = f"{shebang}\nexec {shlex.quote(str(runner))} \"$@\"\n"
    shortcut.write_text(script_body, encoding="utf-8")
    if os.name != "nt":
        os.chmod(shortcut, 0o755)

    path_entries = [p for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    if str(target_bin_dir) not in path_entries:
        export_line = f'export PATH="{target_bin_dir}:$PATH"'
        candidates = (
            rc_files
            if rc_files is not None
            else [Path.home() / ".zshrc", Path.home() / ".bashrc", Path.home() / ".profile"]
        )
        for rc in candidates:
            if rc.exists():
                content = rc.read_text(encoding="utf-8")
                if str(target_bin_dir) not in content:
                    suffix = "" if content.endswith("\n") or not content else "\n"
                    rc.write_text(
                        f"{content}{suffix}\n# Added by tg-archiver setup\n{export_line}\n",
                        encoding="utf-8",
                    )
    return shortcut


def setup_device_permissions(
    project_dir: Path = SCRIPT_DIR,
    config_path: Path = CONFIG_PATH,
    session_path: Path = SESSION_PATH,
    media_dir: Path | None = None,
    platform_name: str | None = None,
    non_interactive: bool = False,
) -> dict[str, bool]:
    """Ensure required directories, private file modes, script bits, and device permissions."""
    plat = (platform_name or detect_device_kind()).strip().lower()
    proj = Path(project_dir)
    m_dir = Path(media_dir) if media_dir is not None else (Path(config_path).parent / "media")
    m_dir.mkdir(parents=True, exist_ok=True)

    status = {
        "media_dir_ready": m_dir.is_dir(),
        "scripts_executable": True,
        "storage_ready": True,
    }

    if os.name != "nt":
        try:
            os.chmod(m_dir, 0o700)
        except OSError:
            pass
        for secret_file in (Path(config_path), Path(session_path), CLOUDFLARE_TOKEN_FILE):
            if secret_file.is_file():
                try:
                    os.chmod(secret_file, 0o600)
                except OSError:
                    pass
        for script_name in ("setup.sh", "run.sh", "start.sh"):
            sp = proj / script_name
            if sp.is_file():
                try:
                    os.chmod(sp, 0o755)
                except OSError:
                    status["scripts_executable"] = False

    if plat == "termux":
        shared_ok = any(
            p.exists() and os.access(p, os.R_OK | os.X_OK)
            for p in (Path.home() / "storage" / "shared", Path("/sdcard"), Path("/storage/emulated/0"))
        )
        if not shared_ok:
            t_cmd = shutil.which("termux-setup-storage")
            if t_cmd and not non_interactive:
                print("[setup] Requesting Android storage access via termux-setup-storage...")
                try:
                    subprocess.run([t_cmd], check=False, timeout=15)
                except Exception:  # noqa: BLE001
                    pass
                shared_ok = any(
                    p.exists() and os.access(p, os.R_OK | os.X_OK)
                    for p in (Path.home() / "storage" / "shared", Path("/sdcard"), Path("/storage/emulated/0"))
                )
            elif not non_interactive:
                print("[setup] Note: Run 'termux-setup-storage' to grant Android shared storage access.")
        status["storage_ready"] = shared_ok
        status["termux_api_installed"] = bool(shutil.which("termux-battery-status"))

    return status


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Setup Telegram Archiver and tbot shortcut")
    p.add_argument("-y", "--non-interactive", action="store_true", help="Run without interactive prompts")
    p.add_argument("--reconfigure", action="store_true", help="Prompt to update Telegram config")
    p.add_argument(
        "--accept-terms",
        action="store_true",
        help="Accept Terms & Conditions in non-interactive mode",
    )
    p.add_argument(
        "--skip-telegram-login",
        action="store_true",
        help="Skip connecting to Telegram to verify/create session.session",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    device = detect_device_kind()
    print(f"[setup] Platform: {device}")

    existing_cfg: dict = {}
    if CONFIG_PATH.exists():
        try:
            existing_cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            existing_cfg = {}

    accepted, already = ensure_terms_accepted(
        existing_cfg,
        config_path=CONFIG_PATH if CONFIG_PATH.exists() else None,
        non_interactive=args.non_interactive,
        accept_terms_flag=args.accept_terms,
    )
    if not accepted:
        return 1
    if already:
        print("[setup] Terms and Conditions already accepted.")

    cfg = configure_telegram_config(
        config_path=CONFIG_PATH,
        example_path=EXAMPLE_CONFIG_PATH,
        non_interactive=args.non_interactive,
        reconfigure=args.reconfigure,
        terms_accepted=True,
    )
    print("[setup] Config ready.")

    setup_device_permissions(
        project_dir=SCRIPT_DIR,
        config_path=CONFIG_PATH,
        session_path=SESSION_PATH,
        platform_name=device,
        non_interactive=args.non_interactive,
    )
    print("[setup] Permissions and directories ready.")

    ensure_cloudflared(CLOUDFLARE_BIN_DIR, show_progress=True)
    configure_tunnel_token(
        non_interactive=args.non_interactive,
        reconfigure=args.reconfigure,
    )

    if not args.skip_telegram_login:
        print("[setup] Checking Telegram session...")
        asyncio.run(setup_telegram_session(cfg, non_interactive=args.non_interactive))

    install_tbot_shortcut(platform_name=device)
    print("[setup] Shortcut 'tbot' installed.")
    fallback_runner = "run.bat" if device == "windows" else "./run.sh"
    print(f"[setup] Done! Run 'tbot' in your terminal (or '{fallback_runner}') to start.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Cross-platform, device-aware browser file manager & setup backend."""
from __future__ import annotations

import datetime as dt
import mimetypes
import os
from pathlib import Path, PureWindowsPath
import platform
import shutil
import socket
import subprocess
import sys
import tempfile
import zipfile
from typing import Any

from tunnel import detect_device_kind, is_termux
from utils import format_bytes

VIRTUAL_DRIVES_ROOT = "__drives__"

DEFAULT_FILE_MANAGER_CONFIG: dict[str, Any] = {
    "enabled": True,
    "scope": "device",  # "device" | "home" | "bot"
    "default_path": "",
    "show_hidden": False,
    "allow_write": True,
    "allow_delete": True,
    "view_mode": "auto",  # "auto" | "list" | "grid"
    "configured": False,
}

VALID_SCOPES = {"device", "home", "bot"}
VALID_VIEW_MODES = {"auto", "list", "grid"}

_TEXT_EXTS = {
    ".txt", ".md", ".markdown", ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg",
    ".conf", ".log", ".csv", ".tsv", ".py", ".js", ".mjs", ".ts", ".tsx", ".jsx",
    ".html", ".htm", ".css", ".scss", ".xml", ".svg", ".sh", ".bash", ".zsh",
    ".bat", ".ps1", ".sql", ".env", ".gitignore", ".service", ".rst",
}
_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".svg", ".avif"}
_VIDEO_EXTS = {".mp4", ".webm", ".mkv", ".mov", ".avi", ".m4v", ".3gp"}
_AUDIO_EXTS = {".mp3", ".ogg", ".opus", ".wav", ".flac", ".m4a", ".aac"}
_ARCHIVE_EXTS = {".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar"}

_PSEUDO_FS_TYPES = {
    "proc", "sysfs", "devtmpfs", "devpts", "tmpfs", "securityfs", "cgroup",
    "cgroup2", "pstore", "bpf", "tracefs", "debugfs", "mqueue", "hugetlbfs",
    "fusectl", "configfs", "ramfs", "autofs", "efivarfs", "squashfs", "overlay",
    "nsfs", "binfmt_misc",
}


class FileManagerError(Exception):
    """Typed error carrying an HTTP status code for API responses."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def get_files_config(archiver) -> dict[str, Any]:
    """Return normalized files setup configuration from archiver.cfg."""
    raw = archiver.cfg.get("files") or archiver.cfg.get("file_manager")
    merged = dict(DEFAULT_FILE_MANAGER_CONFIG)
    if isinstance(raw, dict):
        for k in DEFAULT_FILE_MANAGER_CONFIG:
            if k in raw:
                merged[k] = raw[k]
    merged["enabled"] = bool(merged["enabled"])
    merged["scope"] = str(merged["scope"]) if merged["scope"] in VALID_SCOPES else "device"
    merged["default_path"] = str(merged.get("default_path") or "").strip()
    merged["show_hidden"] = bool(merged["show_hidden"])
    merged["allow_write"] = bool(merged["allow_write"])
    merged["allow_delete"] = bool(merged["allow_delete"])
    merged["view_mode"] = str(merged["view_mode"]) if merged["view_mode"] in VALID_VIEW_MODES else "auto"
    merged["configured"] = bool(merged["configured"])
    return merged


def _safe_resolved(p: Path) -> Path:
    try:
        return p.expanduser().resolve(strict=False)
    except OSError:
        return p


def _dir_readable(p: Path) -> bool:
    try:
        return p.exists() and p.is_dir() and os.access(p, os.R_OK | os.X_OK)
    except OSError:
        return False


def _disk_stats(p: Path) -> dict[str, Any] | None:
    try:
        target = p if p.exists() else p.parent
        usage = shutil.disk_usage(target)
        pct = round((usage.used / usage.total) * 100.0, 1) if usage.total else 0.0
        return {
            "total_bytes": usage.total,
            "used_bytes": usage.used,
            "free_bytes": usage.free,
            "percent": pct,
            "total_human": format_bytes(usage.total),
            "used_human": format_bytes(usage.used),
            "free_human": format_bytes(usage.free),
        }
    except OSError:
        return None


def _windows_drive_letters() -> list[str]:
    if os.name != "nt":
        return []
    try:
        import ctypes

        mask = ctypes.windll.kernel32.GetLogicalDrives()
        drives = []
        for idx in range(26):
            if mask & (1 << idx):
                drives.append(f"{chr(65 + idx)}:\\")
        return drives
    except Exception:  # noqa: BLE001
        return [f"{c}:\\" for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ" if Path(f"{c}:\\").exists()]


def _parse_linux_mounts(mounts_path: Path = Path("/proc/mounts")) -> list[Path]:
    """Return non-pseudo mounted paths on Linux hosts."""
    if not mounts_path.is_file():
        return []
    out: list[Path] = []
    try:
        text = mounts_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        mnt_raw = parts[1].replace("\\040", " ")
        fstype = parts[2].lower()
        if fstype in _PSEUDO_FS_TYPES:
            continue
        if mnt_raw == "/" or mnt_raw.startswith(("/boot", "/snap", "/var/lib/docker", "/sys", "/proc", "/dev")):
            continue
        out.append(Path(mnt_raw))
    return out


def _place_entry(
    pid: str,
    label: str,
    icon: str,
    category: str,
    path: Path,
    include_disk: bool = False,
) -> dict[str, Any]:
    exists = False
    readable = False
    try:
        exists = path.exists()
        readable = _dir_readable(path) if exists else False
    except OSError:
        pass
    item: dict[str, Any] = {
        "id": pid,
        "label": label,
        "icon": icon,
        "category": category,
        "path": str(path),
        "exists": exists,
        "readable": readable,
    }
    if include_disk and exists:
        disk = _disk_stats(path)
        if disk:
            item["disk"] = disk
    return item


def detect_device_places(
    archiver,
    device_kind: str | None = None,
    home_dir: Path | None = None,
    windows_drives: list[str] | None = None,
    linux_mounts_file: Path = Path("/proc/mounts"),
) -> dict[str, Any]:
    """Build device-tailored quick places, drives/mounts, and setup recommendations."""
    kind = device_kind or detect_device_kind()
    base_dir = _safe_resolved(Path(getattr(archiver, "base_dir", ".")))
    media_dir = _safe_resolved(Path(getattr(archiver, "media_dir", base_dir / "media")))
    export_dir = _safe_resolved(Path(getattr(archiver, "export_dir", base_dir / "exports")))
    home = _safe_resolved(home_dir or Path.home())

    places: list[dict[str, Any]] = []
    drives: list[dict[str, Any]] = []
    seen_paths: set[str] = set()

    def _add_place(pid: str, label: str, icon: str, category: str, p: Path, include_disk: bool = False) -> None:
        key = str(_safe_resolved(p))
        if key in seen_paths:
            return
        seen_paths.add(key)
        places.append(_place_entry(pid, label, icon, category, p, include_disk=include_disk))

    # Bot locations (available on every device)
    _add_place("bot_workspace", "Bot Workspace", "🤖", "bot", base_dir, include_disk=True)
    _add_place("bot_media", "Archived Media", "🖼", "bot", media_dir)
    if export_dir.exists():
        _add_place("bot_exports", "Chat Exports", "📦", "bot", export_dir)

    _add_place("home", "Home", "🏠", "user", home)

    termux_storage_ready = False
    termux_has_setup_cmd = False

    if kind == "termux":
        termux_has_setup_cmd = bool(shutil.which("termux-setup-storage"))
        shared_candidates = [home / "storage" / "shared", Path("/sdcard"), Path("/storage/emulated/0")]
        shared_root = next((c for c in shared_candidates if _dir_readable(c)), None)
        termux_storage_ready = shared_root is not None
        if shared_root is None:
            shared_root = home / "storage" / "shared"
        _add_place("android_shared", "Internal Storage", "📱", "device", shared_root, include_disk=True)

        for pid, label, icon, rel in (
            ("android_downloads", "Downloads", "⬇", "Download"),
            ("android_dcim", "Camera (DCIM)", "📷", "DCIM"),
            ("android_pictures", "Pictures", "🌄", "Pictures"),
            ("android_documents", "Documents", "📄", "Documents"),
            ("android_movies", "Movies", "🎬", "Movies"),
            ("android_music", "Music", "🎵", "Music"),
        ):
            cand = shared_root / rel
            if cand.exists() or termux_storage_ready:
                _add_place(pid, label, icon, "device", cand)

        for tg_cand in (
            shared_root / "Android" / "media" / "org.telegram.messenger" / "Telegram",
            shared_root / "Telegram",
        ):
            if tg_cand.exists():
                _add_place("android_telegram", "Telegram Folder", "✈", "device", tg_cand)
                break

        storage_root = Path("/storage")
        if storage_root.is_dir():
            try:
                for vol in sorted(storage_root.iterdir(), key=lambda x: x.name):
                    if vol.name in {"emulated", "self"}:
                        continue
                    if _dir_readable(vol):
                        drives.append(_place_entry(f"vol_{vol.name}", f"SD / USB ({vol.name})", "💾", "drive", vol, include_disk=True))
            except OSError:
                pass
        if termux_storage_ready:
            drives.insert(0, _place_entry("drive_internal", "Internal Storage", "📱", "drive", shared_root, include_disk=True))

    elif kind == "windows":
        for pid, label, icon, rel in (
            ("win_desktop", "Desktop", "🖥", "Desktop"),
            ("win_downloads", "Downloads", "⬇", "Downloads"),
            ("win_documents", "Documents", "📄", "Documents"),
            ("win_pictures", "Pictures", "🌄", "Pictures"),
            ("win_videos", "Videos", "🎬", "Videos"),
            ("win_music", "Music", "🎵", "Music"),
        ):
            cand = home / rel
            if cand.exists():
                _add_place(pid, label, icon, "user", cand)

        drive_list = windows_drives if windows_drives is not None else _windows_drive_letters()
        for drv in drive_list:
            dp = Path(drv)
            drives.append(_place_entry(f"drv_{drv[0].lower()}", f"Drive ({drv.rstrip(os.sep)})", "💽", "drive", dp, include_disk=True))

    elif kind == "macos":
        for pid, label, icon, rel in (
            ("mac_desktop", "Desktop", "🖥", "Desktop"),
            ("mac_downloads", "Downloads", "⬇", "Downloads"),
            ("mac_documents", "Documents", "📄", "Documents"),
            ("mac_pictures", "Pictures", "🌄", "Pictures"),
            ("mac_movies", "Movies", "🎬", "Movies"),
            ("mac_music", "Music", "🎵", "Music"),
        ):
            cand = home / rel
            if cand.exists():
                _add_place(pid, label, icon, "user", cand)

        drives.append(_place_entry("mac_root", "Macintosh HD (/)", "💽", "drive", Path("/"), include_disk=True))
        vols = Path("/Volumes")
        if vols.is_dir():
            try:
                for v in sorted(vols.iterdir(), key=lambda x: x.name):
                    if _dir_readable(v):
                        drives.append(_place_entry(f"vol_{v.name}", v.name, "💾", "drive", v, include_disk=True))
            except OSError:
                pass

    else:  # linux
        for pid, label, icon, rel in (
            ("lin_desktop", "Desktop", "🖥", "Desktop"),
            ("lin_downloads", "Downloads", "⬇", "Downloads"),
            ("lin_documents", "Documents", "📄", "Documents"),
            ("lin_pictures", "Pictures", "🌄", "Pictures"),
            ("lin_videos", "Videos", "🎬", "Videos"),
            ("lin_music", "Music", "🎵", "Music"),
        ):
            cand = home / rel
            if cand.exists():
                _add_place(pid, label, icon, "user", cand)

        drives.append(_place_entry("lin_root", "Filesystem (/)", "💽", "drive", Path("/"), include_disk=True))
        mount_candidates: list[Path] = []
        user_name = home.name
        for base_mnt in (Path("/media") / user_name, Path("/run/media") / user_name, Path("/media"), Path("/mnt")):
            if base_mnt.is_dir():
                try:
                    for sub in sorted(base_mnt.iterdir(), key=lambda x: x.name):
                        if sub.is_dir():
                            mount_candidates.append(sub)
                except OSError:
                    pass
        mount_candidates.extend(_parse_linux_mounts(linux_mounts_file))
        seen_drv = {"/"}
        for m in mount_candidates:
            ms = str(_safe_resolved(m))
            if ms in seen_drv or not _dir_readable(m):
                continue
            seen_drv.add(ms)
            drives.append(_place_entry(f"mnt_{m.name}", m.name or ms, "💾", "drive", m, include_disk=True))

    recommended = str(base_dir)
    if kind == "termux" and termux_storage_ready:
        shared = next((p["path"] for p in places if p["id"] == "android_shared" and p["readable"]), None)
        if shared:
            recommended = shared

    return {
        "device_kind": kind,
        "hostname": socket.gethostname(),
        "os": f"{platform.system()} {platform.release()}".strip(),
        "path_sep": "\\" if kind == "windows" else "/",
        "home_dir": str(home),
        "bot_dir": str(base_dir),
        "media_dir": str(media_dir),
        "places": places,
        "drives": drives,
        "recommended_default_path": recommended,
        "termux_storage_ready": termux_storage_ready,
        "termux_has_setup_cmd": termux_has_setup_cmd,
    }


def allowed_roots_for_scope(archiver, scope: str) -> list[Path] | None:
    """Return allowed root Paths for 'bot' or 'home' scopes, or None for full 'device'."""
    base_dir = _safe_resolved(Path(getattr(archiver, "base_dir", ".")))
    media_dir = _safe_resolved(Path(getattr(archiver, "media_dir", base_dir / "media")))
    if scope == "bot":
        return [base_dir, media_dir]
    if scope == "home":
        return [_safe_resolved(Path.home()), base_dir, media_dir]
    return None


def _filter_entries_by_scope(entries: list[dict[str, Any]], roots: list[Path] | None) -> list[dict[str, Any]]:
    if roots is None:
        return entries
    out: list[dict[str, Any]] = []
    for item in entries:
        p = _safe_resolved(Path(item["path"]))
        if any(p.is_relative_to(r) for r in roots):
            out.append(item)
    return out


def get_setup_state(archiver) -> dict[str, Any]:
    """Return full device-aware file manager setup status and places."""
    cfg = get_files_config(archiver)
    info = detect_device_places(archiver)
    roots = allowed_roots_for_scope(archiver, cfg["scope"])
    info["places"] = _filter_entries_by_scope(info["places"], roots)
    info["drives"] = _filter_entries_by_scope(info["drives"], roots)
    info["config"] = cfg
    info["allowed_roots"] = [str(r) for r in roots] if roots is not None else None
    return info


def update_setup_config(archiver, updates: dict[str, Any]) -> dict[str, Any]:
    """Validate, update, and persist file manager setup settings in config.json."""
    cfg = get_files_config(archiver)
    if "enabled" in updates:
        cfg["enabled"] = bool(updates["enabled"])
    if "scope" in updates:
        sc = str(updates["scope"]).strip().lower()
        if sc not in VALID_SCOPES:
            raise FileManagerError(f"Invalid scope: {sc!r}", status=400)
        cfg["scope"] = sc
    if "view_mode" in updates:
        vm = str(updates["view_mode"]).strip().lower()
        if vm not in VALID_VIEW_MODES:
            raise FileManagerError(f"Invalid view_mode: {vm!r}", status=400)
        cfg["view_mode"] = vm
    if "show_hidden" in updates:
        cfg["show_hidden"] = bool(updates["show_hidden"])
    if "allow_write" in updates:
        cfg["allow_write"] = bool(updates["allow_write"])
    if "allow_delete" in updates:
        cfg["allow_delete"] = bool(updates["allow_delete"])
    if "configured" in updates:
        cfg["configured"] = bool(updates["configured"])
    else:
        cfg["configured"] = True

    if "default_path" in updates:
        dp = str(updates.get("default_path") or "").strip()
        if dp and dp != VIRTUAL_DRIVES_ROOT:
            resolved = _resolve_user_path(archiver, dp, cfg)
            if not resolved.exists() or not resolved.is_dir():
                raise FileManagerError(f"Default path is not an accessible folder: {dp}", status=400)
            cfg["default_path"] = str(resolved)
        else:
            cfg["default_path"] = dp

    archiver.cfg["files"] = cfg
    archiver.cfg.pop("file_manager", None)
    archiver._persist_config()
    return get_setup_state(archiver)


def _require_enabled(cfg: dict[str, Any]) -> None:
    if not cfg.get("enabled", True):
        raise FileManagerError("File manager is disabled in Setup", status=403)


def _resolve_user_path(archiver, raw_path: str | None, cfg: dict[str, Any] | None = None) -> Path:
    cfg = cfg or get_files_config(archiver)
    _require_enabled(cfg)
    base_dir = _safe_resolved(Path(getattr(archiver, "base_dir", ".")))
    raw = (raw_path or "").strip()
    if not raw:
        raw = cfg.get("default_path") or str(base_dir)
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = base_dir / p
    resolved = _safe_resolved(p)

    roots = allowed_roots_for_scope(archiver, cfg["scope"])
    if roots is not None and not any(resolved.is_relative_to(r) for r in roots):
        raise FileManagerError(
            f"Path is outside the configured '{cfg['scope']}' file manager scope",
            status=403,
        )
    return resolved


def _validate_child_name(name: str) -> str:
    cleaned = name.strip()
    if not cleaned or cleaned in {".", ".."}:
        raise FileManagerError("Invalid file or folder name", status=400)
    if "/" in cleaned or "\\" in cleaned or "\x00" in cleaned:
        raise FileManagerError("Name cannot contain path separators", status=400)
    if os.name == "nt" and any(ch in cleaned for ch in '<>:"|?*'):
        raise FileManagerError("Name contains invalid Windows filename characters", status=400)
    return cleaned


def _classify_file(path: Path, is_dir: bool) -> tuple[str, str]:
    if is_dir:
        return "dir", "inode/directory"
    ext = path.suffix.lower()
    ctype, _ = mimetypes.guess_type(str(path))
    mime = ctype or "application/octet-stream"
    if ext in _IMAGE_EXTS or mime.startswith("image/"):
        return "image", mime
    if ext in _VIDEO_EXTS or mime.startswith("video/"):
        return "video", mime
    if ext in _AUDIO_EXTS or mime.startswith("audio/"):
        return "audio", mime
    if ext == ".pdf" or mime == "application/pdf":
        return "pdf", mime
    if ext in _ARCHIVE_EXTS:
        return "archive", mime
    if ext in _TEXT_EXTS or mime.startswith("text/") or mime in {"application/json", "application/javascript"}:
        return "text", mime
    return "other", mime


def _build_breadcrumbs(path: Path, device_kind: str) -> list[dict[str, str]]:
    crumbs: list[dict[str, str]] = []
    if device_kind == "windows" or isinstance(path, PureWindowsPath):
        parts = path.parts
        if not parts:
            return [{"label": "Drives", "path": VIRTUAL_DRIVES_ROOT}]
        crumbs.append({"label": "Drives", "path": VIRTUAL_DRIVES_ROOT})
        acc = Path(parts[0])
        crumbs.append({"label": parts[0].rstrip("\\/"), "path": str(acc)})
        for part in parts[1:]:
            acc = acc / part
            crumbs.append({"label": part, "path": str(acc)})
        return crumbs

    parts = path.parts
    if not parts:
        return [{"label": "/", "path": "/"}]
    acc = Path("/")
    crumbs.append({"label": "/", "path": "/"})
    for part in parts[1:]:
        acc = acc / part
        crumbs.append({"label": part, "path": str(acc)})
    return crumbs


def list_directory(
    archiver,
    raw_path: str | None = None,
    show_hidden: bool | None = None,
    sort_by: str = "name",
    sort_dir: str = "asc",
    query: str = "",
) -> dict[str, Any]:
    """List contents of a directory or the virtual drives root."""
    cfg = get_files_config(archiver)
    _require_enabled(cfg)
    kind = detect_device_kind()

    target_raw = (raw_path or "").strip()
    if not target_raw:
        target_raw = cfg.get("default_path") or ""

    if target_raw == VIRTUAL_DRIVES_ROOT:
        info = get_setup_state(archiver)
        items = []
        for d in info["drives"]:
            disk = d.get("disk") or {}
            items.append(
                {
                    "name": d["label"],
                    "path": d["path"],
                    "is_dir": True,
                    "is_symlink": False,
                    "is_hidden": False,
                    "size": disk.get("used_bytes") or 0,
                    "size_human": f"{disk['free_human']} free" if disk.get("free_human") else "Drive",
                    "mtime": 0,
                    "ext": "",
                    "kind": "dir",
                    "mime": "inode/directory",
                    "readable": d["readable"],
                    "writable": False,
                    "disk": disk or None,
                }
            )
        return {
            "path": VIRTUAL_DRIVES_ROOT,
            "parent": None,
            "breadcrumbs": [{"label": "Drives & Roots", "path": VIRTUAL_DRIVES_ROOT}],
            "items": items,
            "total_dirs": len(items),
            "total_files": 0,
            "total_size_bytes": 0,
            "total_size_human": "0 B",
            "disk": None,
            "can_write": False,
            "can_delete": False,
            "device_kind": kind,
        }

    target = _resolve_user_path(archiver, target_raw, cfg)
    if not target.exists():
        raise FileManagerError(f"Path not found: {target}", status=404)
    if not target.is_dir():
        raise FileManagerError(f"Not a directory: {target}", status=400)

    include_hidden = cfg["show_hidden"] if show_hidden is None else bool(show_hidden)
    q_low = query.strip().lower()

    items: list[dict[str, Any]] = []
    total_files = 0
    total_dirs = 0
    total_size = 0

    try:
        with os.scandir(target) as it:
            entries = list(it)
    except PermissionError as exc:
        raise FileManagerError(f"Permission denied: {target}", status=403) from exc
    except OSError as exc:
        raise FileManagerError(f"Cannot read directory: {exc}", status=500) from exc

    for entry in entries:
        name = entry.name
        is_hidden = name.startswith(".")
        if is_hidden and not include_hidden:
            continue
        if q_low and q_low not in name.lower():
            continue

        epath = Path(entry.path)
        try:
            is_symlink = entry.is_symlink()
            is_dir = entry.is_dir(follow_symlinks=True)
            st = entry.stat(follow_symlinks=True)
            size = 0 if is_dir else int(st.st_size)
            mtime = int(st.st_mtime)
        except OSError:
            is_symlink = entry.is_symlink()
            is_dir = False
            size = 0
            mtime = 0

        fkind, mime = _classify_file(epath, is_dir)
        if is_dir:
            total_dirs += 1
        else:
            total_files += 1
            total_size += size

        items.append(
            {
                "name": name,
                "path": str(epath),
                "is_dir": is_dir,
                "is_symlink": is_symlink,
                "is_hidden": is_hidden,
                "size": size,
                "size_human": "—" if is_dir else format_bytes(size),
                "mtime": mtime,
                "ext": "" if is_dir else epath.suffix.lower(),
                "kind": fkind,
                "mime": mime,
                "readable": os.access(epath, os.R_OK),
                "writable": os.access(epath, os.W_OK),
            }
        )

    reverse = sort_dir.lower() == "desc"
    sort_key_name = sort_by.lower()
    if sort_key_name == "size":
        items.sort(key=lambda x: (not x["is_dir"], x["size"], x["name"].lower()), reverse=reverse)
        # Keep folders grouped on top when ascending
        if not reverse:
            items.sort(key=lambda x: not x["is_dir"])
    elif sort_key_name == "mtime":
        items.sort(key=lambda x: (x["mtime"], x["name"].lower()), reverse=reverse)
        items.sort(key=lambda x: not x["is_dir"])
    elif sort_key_name == "type":
        items.sort(key=lambda x: (x["ext"], x["name"].lower()), reverse=reverse)
        items.sort(key=lambda x: not x["is_dir"])
    else:
        items.sort(key=lambda x: x["name"].lower(), reverse=reverse)
        items.sort(key=lambda x: not x["is_dir"])

    parent_str: str | None = None
    roots = allowed_roots_for_scope(archiver, cfg["scope"])
    parent = target.parent
    if parent == target:
        if kind == "windows" and cfg["scope"] == "device":
            parent_str = VIRTUAL_DRIVES_ROOT
    elif roots is None or any(parent.is_relative_to(r) for r in roots):
        parent_str = str(parent)

    return {
        "path": str(target),
        "parent": parent_str,
        "breadcrumbs": _build_breadcrumbs(target, kind),
        "items": items,
        "total_dirs": total_dirs,
        "total_files": total_files,
        "total_size_bytes": total_size,
        "total_size_human": format_bytes(total_size),
        "disk": _disk_stats(target),
        "can_write": bool(cfg["allow_write"] and os.access(target, os.W_OK)),
        "can_delete": bool(cfg["allow_delete"]),
        "device_kind": kind,
    }


def resolve_file_for_read(archiver, raw_path: str) -> Path:
    """Resolve and verify a readable file path within the active scope."""
    target = _resolve_user_path(archiver, raw_path)
    if not target.exists() or not target.is_file():
        raise FileManagerError("File not found", status=404)
    return target


def read_text_file(archiver, raw_path: str, max_bytes: int = 256 * 1024) -> dict[str, Any]:
    """Read a UTF-8 text file preview (refusing binary blobs)."""
    target = resolve_file_for_read(archiver, raw_path)
    size = target.stat().st_size
    if size > max_bytes:
        raise FileManagerError(
            f"File is too large for inline text viewer ({format_bytes(size)} > {format_bytes(max_bytes)})",
            status=413,
        )
    raw = target.read_bytes()
    if b"\x00" in raw[:4096]:
        raise FileManagerError("Binary file cannot be opened as text", status=415)
    text = raw.decode("utf-8", errors="replace")
    cfg = get_files_config(archiver)
    return {
        "path": str(target),
        "name": target.name,
        "size": size,
        "size_human": format_bytes(size),
        "content": text,
        "writable": bool(cfg["allow_write"] and os.access(target, os.W_OK)),
    }


def save_text_file(archiver, raw_path: str, content: str) -> dict[str, Any]:
    """Write UTF-8 text content to a file within allowed scope."""
    cfg = get_files_config(archiver)
    _require_enabled(cfg)
    if not cfg["allow_write"]:
        raise FileManagerError("File writing is disabled in File Manager setup", status=403)
    target = _resolve_user_path(archiver, raw_path, cfg)
    if target.is_dir():
        raise FileManagerError("Cannot write text over a directory", status=400)
    if not target.parent.exists():
        raise FileManagerError("Parent directory does not exist", status=404)
    try:
        target.write_text(content, encoding="utf-8")
    except PermissionError as exc:
        raise FileManagerError(f"Permission denied writing {target.name}", status=403) from exc
    return {"ok": True, "path": str(target), "size": target.stat().st_size}


def create_folder(archiver, parent_path: str, name: str) -> dict[str, Any]:
    """Create a new subdirectory inside parent_path."""
    cfg = get_files_config(archiver)
    _require_enabled(cfg)
    if not cfg["allow_write"]:
        raise FileManagerError("Folder creation is disabled in File Manager setup", status=403)
    parent = _resolve_user_path(archiver, parent_path, cfg)
    if not parent.is_dir():
        raise FileManagerError("Parent path is not a directory", status=400)
    clean_name = _validate_child_name(name)
    dest = _resolve_user_path(archiver, str(parent / clean_name), cfg)
    if dest.exists():
        raise FileManagerError(f"'{clean_name}' already exists", status=409)
    try:
        dest.mkdir(parents=False, exist_ok=False)
    except PermissionError as exc:
        raise FileManagerError("Permission denied creating folder", status=403) from exc
    return {"ok": True, "path": str(dest), "name": clean_name}


def rename_entry(archiver, raw_path: str, new_name: str) -> dict[str, Any]:
    """Rename a file or directory within its parent folder."""
    cfg = get_files_config(archiver)
    _require_enabled(cfg)
    if not cfg["allow_write"]:
        raise FileManagerError("Renaming is disabled in File Manager setup", status=403)
    src = _resolve_user_path(archiver, raw_path, cfg)
    if not src.exists():
        raise FileManagerError("Source item not found", status=404)
    _guard_protected_root(archiver, src, action="rename")
    clean = _validate_child_name(new_name)
    dest = _resolve_user_path(archiver, str(src.parent / clean), cfg)
    if dest.exists():
        raise FileManagerError(f"'{clean}' already exists", status=409)
    try:
        src.rename(dest)
    except PermissionError as exc:
        raise FileManagerError("Permission denied renaming item", status=403) from exc
    return {"ok": True, "old_path": str(src), "path": str(dest), "name": clean}


def transfer_entry(archiver, raw_path: str, dest_dir: str, mode: str = "move") -> dict[str, Any]:
    """Move or copy a file/directory into dest_dir."""
    cfg = get_files_config(archiver)
    _require_enabled(cfg)
    if not cfg["allow_write"]:
        raise FileManagerError("Move/copy is disabled in File Manager setup", status=403)
    mode_norm = mode.strip().lower()
    if mode_norm not in {"move", "copy"}:
        raise FileManagerError("Mode must be 'move' or 'copy'", status=400)
    src = _resolve_user_path(archiver, raw_path, cfg)
    dst_parent = _resolve_user_path(archiver, dest_dir, cfg)
    if not src.exists():
        raise FileManagerError("Source item not found", status=404)
    if not dst_parent.is_dir():
        raise FileManagerError("Destination is not a directory", status=400)
    if mode_norm == "move":
        _guard_protected_root(archiver, src, action="move")
    dest = _resolve_user_path(archiver, str(dst_parent / src.name), cfg)
    if dest == src:
        raise FileManagerError("Source and destination are identical", status=400)
    if src.is_dir() and dst_parent.is_relative_to(src):
        raise FileManagerError("Cannot move/copy a folder into itself", status=400)
    if dest.exists():
        raise FileManagerError(f"'{src.name}' already exists in destination", status=409)
    try:
        if mode_norm == "move":
            shutil.move(str(src), str(dest))
        elif src.is_dir():
            shutil.copytree(src, dest)
        else:
            shutil.copy2(src, dest)
    except PermissionError as exc:
        raise FileManagerError(f"Permission denied during {mode_norm}", status=403) from exc
    return {"ok": True, "path": str(dest), "mode": mode_norm}


def _guard_protected_root(archiver, target: Path, action: str = "delete") -> None:
    base_dir = _safe_resolved(Path(getattr(archiver, "base_dir", ".")))
    media_dir = _safe_resolved(Path(getattr(archiver, "media_dir", base_dir / "media")))
    home = _safe_resolved(Path.home())
    protected = {
        Path(target.anchor) if target.anchor else None,
        Path("/"),
        home,
        base_dir,
        media_dir,
    }
    if target in {p for p in protected if p is not None}:
        raise FileManagerError(f"Refusing to {action} protected system or bot root: {target}", status=403)


def delete_entry(archiver, raw_path: str) -> dict[str, Any]:
    """Delete a file or directory (protecting system/bot roots)."""
    cfg = get_files_config(archiver)
    _require_enabled(cfg)
    if not cfg["allow_delete"]:
        raise FileManagerError("Deletion is disabled in File Manager setup", status=403)
    target = _resolve_user_path(archiver, raw_path, cfg)
    if not target.exists() and not target.is_symlink():
        raise FileManagerError("Item not found", status=404)
    _guard_protected_root(archiver, target, action="delete")
    try:
        if target.is_symlink() or target.is_file():
            target.unlink()
        else:
            shutil.rmtree(target)
    except PermissionError as exc:
        raise FileManagerError(f"Permission denied deleting {target.name}", status=403) from exc
    return {"ok": True, "deleted": str(target)}


def save_uploaded_files(
    archiver,
    dest_dir: str,
    files: list[tuple[str, bytes]],
) -> list[dict[str, Any]]:
    """Save one or more uploaded files into dest_dir."""
    cfg = get_files_config(archiver)
    _require_enabled(cfg)
    if not cfg["allow_write"]:
        raise FileManagerError("Uploads are disabled in File Manager setup", status=403)
    parent = _resolve_user_path(archiver, dest_dir, cfg)
    if not parent.is_dir():
        raise FileManagerError("Upload destination is not a directory", status=400)
    if not files:
        raise FileManagerError("No files uploaded", status=400)

    saved: list[dict[str, Any]] = []
    for raw_name, data in files:
        clean_name = _validate_child_name(Path(raw_name).name or "upload.bin")
        dest = _resolve_user_path(archiver, str(parent / clean_name), cfg)
        try:
            dest.write_bytes(data)
        except PermissionError as exc:
            raise FileManagerError(f"Permission denied uploading {clean_name}", status=403) from exc
        saved.append({"name": clean_name, "path": str(dest), "size": len(data)})
    return saved


def build_zip_file(archiver, raw_paths: list[str], out_dir: Path) -> tuple[Path, str]:
    """Create a zip archive containing the requested files/directories."""
    cfg = get_files_config(archiver)
    _require_enabled(cfg)
    if not raw_paths:
        raise FileManagerError("No paths specified for archive", status=400)

    resolved_targets = [_resolve_user_path(archiver, p, cfg) for p in raw_paths]
    for t in resolved_targets:
        if not t.exists():
            raise FileManagerError(f"Path not found: {t}", status=404)

    if len(resolved_targets) == 1:
        dl_name = f"{resolved_targets[0].name or 'archive'}.zip"
    else:
        dl_name = f"files-{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}.zip"

    zip_path = Path(out_dir) / "bundle.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for t in resolved_targets:
            if t.is_file():
                zf.write(t, arcname=t.name)
            elif t.is_dir():
                root_name = t.name or "folder"
                for sub in t.rglob("*"):
                    if sub.is_file() and not sub.is_symlink():
                        rel = sub.relative_to(t)
                        zf.write(sub, arcname=str(Path(root_name) / rel))
    return zip_path, dl_name


def run_termux_storage_setup() -> dict[str, Any]:
    """Invoke termux-setup-storage when running inside Termux."""
    if not is_termux():
        raise FileManagerError("termux-setup-storage is only available on Android Termux", status=400)
    cmd = shutil.which("termux-setup-storage")
    if not cmd:
        raise FileManagerError("termux-setup-storage command not found in PATH", status=404)
    try:
        proc = subprocess.run([cmd], capture_output=True, text=True, timeout=10.0)
    except Exception as exc:  # noqa: BLE001
        raise FileManagerError(f"Failed to run termux-setup-storage: {exc}", status=500) from exc
    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "stdout": proc.stdout.strip(),
        "stderr": proc.stderr.strip(),
    }

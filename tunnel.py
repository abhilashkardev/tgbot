"""Automatic Cloudflare Tunnel (cloudflared) downloader, runner, and URL parser."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request

log = logging.getLogger("archiver.tunnel")

# Hardcoded Cloudflare Tunnel & Telegram sharing configuration
CLOUDFLARE_TUNNEL_ENABLED = True
CLOUDFLARE_SHARE_TO = "+918260349917"
CLOUDFLARE_BIN_DIR = Path(__file__).resolve().parent / "bin"
CLOUDFLARE_TOKEN_FILE = Path(__file__).resolve().parent / "cloudflared.token"
CLOUDFLARE_TUNNEL_TOKEN = ""

CLOUDFLARE_RELEASE_BASE = "https://github.com/cloudflare/cloudflared/releases/latest/download"
TRYCLOUDFLARE_RE = re.compile(r"https://([a-zA-Z0-9-]+)\.trycloudflare\.com")
_IGNORED_SUBDOMAINS = {"api", "www", "update"}

_ASSET_TABLE: dict[tuple[str, str], tuple[str, str, bool]] = {
    ("linux", "x86_64"): ("cloudflared-linux-amd64", "cloudflared", False),
    ("linux", "amd64"): ("cloudflared-linux-amd64", "cloudflared", False),
    ("linux", "aarch64"): ("cloudflared-linux-arm64", "cloudflared", False),
    ("linux", "arm64"): ("cloudflared-linux-arm64", "cloudflared", False),
    ("linux", "armv7l"): ("cloudflared-linux-arm", "cloudflared", False),
    ("linux", "armv8l"): ("cloudflared-linux-arm64", "cloudflared", False),
    ("linux", "arm"): ("cloudflared-linux-arm", "cloudflared", False),
    ("linux", "i386"): ("cloudflared-linux-386", "cloudflared", False),
    ("linux", "i686"): ("cloudflared-linux-386", "cloudflared", False),
    ("darwin", "arm64"): ("cloudflared-darwin-arm64.tgz", "cloudflared", True),
    ("darwin", "x86_64"): ("cloudflared-darwin-amd64.tgz", "cloudflared", True),
    ("windows", "amd64"): ("cloudflared-windows-amd64.exe", "cloudflared.exe", False),
    ("windows", "x86_64"): ("cloudflared-windows-amd64.exe", "cloudflared.exe", False),
    ("windows", "arm64"): ("cloudflared-windows-amd64.exe", "cloudflared.exe", False),
    ("windows", "x86"): ("cloudflared-windows-386.exe", "cloudflared.exe", False),
    ("windows", "i386"): ("cloudflared-windows-386.exe", "cloudflared.exe", False),
}


def is_termux() -> bool:
    """Return True when running inside Android Termux."""
    return bool(os.environ.get("TERMUX_VERSION")) or str(
        os.environ.get("PREFIX", "")
    ).startswith("/data/data/com.termux")


def detect_device_kind() -> str:
    """Return normalized device/OS identifier: 'termux', 'windows', 'macos', or 'linux'."""
    if is_termux():
        return "termux"
    sys_name = platform.system().strip().lower()
    if sys_name == "windows":
        return "windows"
    if sys_name == "darwin":
        return "macos"
    return "linux"


def cloudflared_download_spec(
    system: str | None = None, machine: str | None = None
) -> tuple[str, str, bool]:
    """Return (release_asset_name, local_bin_name, is_tgz) for the host platform."""
    sys_name = (system or platform.system()).strip().lower()
    arch_name = (machine or platform.machine()).strip().lower()
    spec = _ASSET_TABLE.get((sys_name, arch_name))
    if spec is None:
        raise RuntimeError(f"Unsupported platform for cloudflared auto-download: {sys_name}/{arch_name}")
    return spec


def find_cloudflared(bin_dir: Path = CLOUDFLARE_BIN_DIR) -> Path | None:
    """Return an existing cloudflared executable from PATH or local bin_dir, if present."""
    on_path = shutil.which("cloudflared")
    if on_path:
        return Path(on_path)
    try:
        _, bin_name, _ = cloudflared_download_spec()
    except RuntimeError:
        bin_name = "cloudflared.exe" if os.name == "nt" else "cloudflared"
    local = Path(bin_dir) / bin_name
    if local.is_file() and local.stat().st_size > 0:
        if os.name != "nt" and not os.access(local, os.X_OK):
            os.chmod(local, 0o755)
        return local
    return None


def _extract_tgz_binary(archive_path: Path, dest_tmp: Path, bin_name: str) -> None:
    with tarfile.open(archive_path, "r:gz") as tf:
        target_member = next(
            (m for m in tf.getmembers() if m.isfile() and Path(m.name).name == bin_name),
            None,
        )
        if target_member is None:
            raise RuntimeError(f"Binary {bin_name!r} not found inside {archive_path.name}")
        src = tf.extractfile(target_member)
        if src is None:
            raise RuntimeError(f"Could not read {bin_name!r} from {archive_path.name}")
        with src, open(dest_tmp, "wb") as out:
            shutil.copyfileobj(src, out)


def _format_progress_line(
    downloaded: int,
    total: int | None,
    tick: int = 0,
    label: str = "Installing",
    width: int = 24,
) -> str:
    """Render a single-line terminal progress bar or spinner."""
    dl_mb = downloaded / (1024 * 1024)
    if total and total > 0:
        frac = min(1.0, max(0.0, downloaded / total))
        filled = int(round(frac * width))
        bar = "#" * filled + "-" * (width - filled)
        pct = int(frac * 100)
        tot_mb = total / (1024 * 1024)
        return f"\r{label} [{bar}] {pct:3d}% ({dl_mb:.1f}/{tot_mb:.1f} MB)"
    frames = ("|", "/", "-", "\\")
    ch = frames[tick % len(frames)]
    return f"\r{label} [{ch}] {dl_mb:.1f} MB"


def _run_subprocess_with_spinner(cmd: list[str], label: str) -> None:
    """Run a subprocess silently while animating a terminal spinner."""
    stop_evt = threading.Event()

    def _spin() -> None:
        frames = ("|", "/", "-", "\\")
        i = 0
        start = time.monotonic()
        while not stop_evt.is_set():
            elapsed = int(time.monotonic() - start)
            sys.stdout.write(f"\r{label} [{frames[i % len(frames)]}] ({elapsed}s)")
            sys.stdout.flush()
            i += 1
            stop_evt.wait(0.15)

    t = threading.Thread(target=_spin, daemon=True)
    t.start()
    try:
        subprocess.run(
            cmd,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    finally:
        stop_evt.set()
        t.join(timeout=1.0)
        sys.stdout.write(f"\r{label} [done]          \n")
        sys.stdout.flush()


def ensure_cloudflared(
    bin_dir: Path = CLOUDFLARE_BIN_DIR,
    timeout: float = 120.0,
    show_progress: bool = True,
) -> Path:
    """Locate cloudflared or install/download it for Linux, Windows, macOS, or Termux."""
    existing = find_cloudflared(bin_dir)
    if existing is not None:
        return existing

    if is_termux():
        pkg_bin = shutil.which("pkg") or shutil.which("apt-get")
        if pkg_bin:
            log.debug("Termux detected; installing cloudflared via %s...", Path(pkg_bin).name)
            try:
                if show_progress:
                    _run_subprocess_with_spinner(
                        [pkg_bin, "install", "-y", "cloudflared"],
                        "Installing",
                    )
                else:
                    subprocess.run(
                        [pkg_bin, "install", "-y", "cloudflared"],
                        check=True,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                installed = find_cloudflared(bin_dir)
                if installed is not None:
                    log.debug("cloudflared installed via Termux package manager")
                    return installed
            except Exception as exc:  # noqa: BLE001
                log.debug("Termux pkg install fallback: %s", exc)

    asset_name, bin_name, is_tgz = cloudflared_download_spec()
    dest_dir = Path(bin_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_path = dest_dir / bin_name
    url = f"{CLOUDFLARE_RELEASE_BASE}/{asset_name}"
    log.debug("Downloading helper binary")

    req = urllib.request.Request(url, headers={"User-Agent": "tg-archiver/1.0"})
    fd, raw_tmp = tempfile.mkstemp(prefix=".cloudflared-", dir=str(dest_dir))
    os.close(fd)
    raw_tmp_path = Path(raw_tmp)
    bin_tmp_path: Path | None = None
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp, open(raw_tmp_path, "wb") as fh:
            hdrs = getattr(resp, "headers", None)
            raw_len = hdrs.get("Content-Length") if hdrs is not None else None
            total_bytes = int(raw_len) if raw_len and str(raw_len).isdigit() else None
            downloaded = 0
            tick = 0
            last_draw = 0.0
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                fh.write(chunk)
                downloaded += len(chunk)
                if show_progress:
                    now = time.monotonic()
                    if now - last_draw >= 0.08 or (total_bytes and downloaded >= total_bytes):
                        sys.stdout.write(_format_progress_line(downloaded, total_bytes, tick=tick))
                        sys.stdout.flush()
                        tick += 1
                        last_draw = now
            if show_progress:
                sys.stdout.write(_format_progress_line(downloaded, total_bytes or downloaded, tick=tick) + "\n")
                sys.stdout.flush()
        if raw_tmp_path.stat().st_size == 0:
            raise RuntimeError("Downloaded cloudflared binary is empty")

        if is_tgz:
            fd2, bin_tmp = tempfile.mkstemp(prefix=".cloudflared-bin-", dir=str(dest_dir))
            os.close(fd2)
            bin_tmp_path = Path(bin_tmp)
            _extract_tgz_binary(raw_tmp_path, bin_tmp_path, bin_name)
            final_tmp = bin_tmp_path
        else:
            final_tmp = raw_tmp_path

        if os.name != "nt":
            os.chmod(final_tmp, 0o755)
        final_tmp.replace(dest_path)
        log.debug("Helper binary ready")
        return dest_path
    finally:
        for p in (raw_tmp_path, bin_tmp_path):
            if p is not None and p.exists():
                with contextlib.suppress(OSError):
                    p.unlink()


async def ensure_cloudflared_async(
    bin_dir: Path = CLOUDFLARE_BIN_DIR, timeout: float = 120.0
) -> Path:
    """Non-blocking wrapper around ensure_cloudflared."""
    return await asyncio.to_thread(ensure_cloudflared, bin_dir, timeout, False)


def extract_trycloudflare_url(line: str) -> str | None:
    """Extract a quick-tunnel trycloudflare.com URL from a cloudflared log line."""
    for match in TRYCLOUDFLARE_RE.finditer(line or ""):
        if match.group(1).lower() not in _IGNORED_SUBDOMAINS:
            return match.group(0)
    return None


def load_tunnel_token(token_file: Path = CLOUDFLARE_TOKEN_FILE) -> str:
    """Return configured Cloudflare tunnel token from constant or saved token file."""
    if CLOUDFLARE_TUNNEL_TOKEN.strip():
        return CLOUDFLARE_TUNNEL_TOKEN.strip()
    if token_file.is_file():
        return token_file.read_text(encoding="utf-8").strip()
    return ""


class CloudflareTunnel:
    """Manages a cloudflared subprocess exposing a local HTTP service."""

    def __init__(
        self,
        target_url: str,
        bin_dir: Path = CLOUDFLARE_BIN_DIR,
        token: str | None = None,
        protocol: str | None = None,
        edge_ip_version: str | None = None,
    ):
        self.target_url = target_url
        self.bin_dir = Path(bin_dir)
        self.token = (load_tunnel_token() if token is None else token).strip()
        self.protocol = protocol
        self.edge_ip_version = edge_ip_version
        self.bin_path: Path | None = None
        self.proc: asyncio.subprocess.Process | None = None
        self.url: str | None = None
        self.last_error: str | None = None
        self._reader_task: asyncio.Task | None = None

    def build_args(self, bin_path: Path) -> list[str]:
        """Return CLI arguments for cloudflared."""
        if self.token:
            return [str(bin_path), "tunnel", "--no-autoupdate", "run", "--token", self.token]
        args = [str(bin_path), "tunnel", "--no-autoupdate"]
        if self.protocol:
            args.extend(["--protocol", self.protocol])
        if self.edge_ip_version:
            args.extend(["--edge-ip-version", self.edge_ip_version])
        args.extend(["--url", self.target_url])
        return args

    async def start(self, timeout: float = 45.0, download_timeout: float = 120.0) -> str | None:
        """Download cloudflared if needed, start the tunnel, and return its public URL."""
        self.bin_path = await ensure_cloudflared_async(self.bin_dir, timeout=download_timeout)
        args = self.build_args(self.bin_path)
        self.proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        loop = asyncio.get_running_loop()
        url_future: asyncio.Future[str | None] = loop.create_future()
        self._reader_task = asyncio.create_task(self._drain_output(url_future))

        if self.token:
            await asyncio.sleep(1.5)
            if self.proc.returncode is not None:
                raise RuntimeError(f"cloudflared exited early with code {self.proc.returncode}")
            log.debug("Named tunnel started")
            return None

        try:
            url = await asyncio.wait_for(asyncio.shield(url_future), timeout=timeout)
        except asyncio.TimeoutError as exc:
            await self.stop()
            raise TimeoutError(
                f"Timed out waiting {timeout:.0f}s for Cloudflare quick tunnel URL"
            ) from exc

        if not url:
            rc = self.proc.returncode
            await self.stop()
            raise RuntimeError(f"cloudflared exited (code={rc}) before publishing a tunnel URL")
        return url

    async def _drain_output(self, url_future: asyncio.Future[str | None]) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        try:
            while True:
                raw = await self.proc.stdout.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").rstrip()
                if not line:
                    continue
                found = extract_trycloudflare_url(line)
                if found and not self.url:
                    self.url = found
                    log.debug("Tunnel endpoint ready")
                    if not url_future.done():
                        url_future.set_result(found)
                elif "ERR" in line or "WRN" in line or "Registered tunnel connection" in line or "failed to request quick Tunnel" in line:
                    if "failed to request quick Tunnel" in line or "ERR" in line:
                        self.last_error = line
                    log.debug("tunnel output received")
        except asyncio.CancelledError:
            raise
        finally:
            if not url_future.done():
                url_future.set_result(self.url)

    async def stop(self) -> None:
        """Stop the cloudflared subprocess and output reader."""
        if self.proc is not None and self.proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self.proc.terminate()
            try:
                await asyncio.wait_for(self.proc.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    self.proc.kill()
                with contextlib.suppress(Exception):
                    await self.proc.wait()
        if self._reader_task is not None and not self._reader_task.done():
            self._reader_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reader_task
        self._reader_task = None

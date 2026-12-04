"""Cross-platform zero-dependency host device telemetry (Hardware, Storage, Battery, Network)."""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import platform
import re
import shutil
import socket
import subprocess
import sys
import time
from typing import Any

from tunnel import detect_device_kind, is_termux
from utils import format_bytes, format_duration


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None


def _get_cpu_model() -> str:
    cpuinfo = _read_text(Path("/proc/cpuinfo"))
    if cpuinfo:
        for key in ("model name", "Hardware", "Processor", "cpu model", "Model"):
            for line in cpuinfo.splitlines():
                if line.lower().startswith(key.lower()) and ":" in line:
                    val = line.split(":", 1)[1].strip()
                    if val:
                        return val
    dt_model = _read_text(Path("/sys/firmware/devicetree/base/model"))
    if dt_model:
        cleaned = dt_model.replace("\x00", "").strip()
        if cleaned:
            return cleaned
    if sys.platform == "darwin":
        try:
            out = subprocess.check_output(
                ["sysctl", "-n", "machdep.cpu.brand_string"],
                text=True,
                timeout=1.5,
                stderr=subprocess.DEVNULL,
            ).strip()
            if out:
                return out
        except Exception:  # noqa: BLE001
            pass
    return platform.processor() or platform.machine() or "Unknown CPU"


def _get_memory_info() -> dict[str, Any]:
    out: dict[str, Any] = {
        "ram_total_bytes": None,
        "ram_used_bytes": None,
        "ram_available_bytes": None,
        "ram_percent": None,
        "ram_total_human": "Unknown",
        "ram_used_human": "Unknown",
        "ram_available_human": "Unknown",
        "swap_total_bytes": None,
        "swap_used_bytes": None,
        "swap_total_human": None,
        "swap_used_human": None,
    }
    meminfo = _read_text(Path("/proc/meminfo"))
    if meminfo:
        vals: dict[str, int] = {}
        for line in meminfo.splitlines():
            if ":" not in line:
                continue
            k, rest = line.split(":", 1)
            parts = rest.strip().split()
            if parts and parts[0].isdigit():
                vals[k.strip()] = int(parts[0]) * 1024
        total = vals.get("MemTotal")
        avail = vals.get("MemAvailable")
        if avail is None and "MemFree" in vals:
            avail = vals["MemFree"] + vals.get("Buffers", 0) + vals.get("Cached", 0)
        if total and avail is not None:
            used = max(0, total - avail)
            out.update(
                {
                    "ram_total_bytes": total,
                    "ram_used_bytes": used,
                    "ram_available_bytes": avail,
                    "ram_percent": round((used / total) * 100.0, 1),
                    "ram_total_human": format_bytes(total),
                    "ram_used_human": format_bytes(used),
                    "ram_available_human": format_bytes(avail),
                }
            )
        swap_total = vals.get("SwapTotal")
        swap_free = vals.get("SwapFree")
        if swap_total is not None and swap_free is not None:
            swap_used = max(0, swap_total - swap_free)
            out.update(
                {
                    "swap_total_bytes": swap_total,
                    "swap_used_bytes": swap_used,
                    "swap_total_human": format_bytes(swap_total),
                    "swap_used_human": format_bytes(swap_used),
                }
            )
        return out

    if os.name == "nt":
        try:
            import ctypes

            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                total = int(stat.ullTotalPhys)
                avail = int(stat.ullAvailPhys)
                used = max(0, total - avail)
                out.update(
                    {
                        "ram_total_bytes": total,
                        "ram_used_bytes": used,
                        "ram_available_bytes": avail,
                        "ram_percent": round((used / total) * 100.0, 1) if total else None,
                        "ram_total_human": format_bytes(total),
                        "ram_used_human": format_bytes(used),
                        "ram_available_human": format_bytes(avail),
                    }
                )
        except Exception:  # noqa: BLE001
            pass
    elif sys.platform == "darwin":
        try:
            total = int(
                subprocess.check_output(
                    ["sysctl", "-n", "hw.memsize"],
                    text=True,
                    timeout=1.5,
                    stderr=subprocess.DEVNULL,
                ).strip()
            )
            vm_out = subprocess.check_output(
                ["vm_stat"], text=True, timeout=1.5, stderr=subprocess.DEVNULL
            )
            page_m = re.search(r"page size of (\d+) bytes", vm_out)
            page_size = int(page_m.group(1)) if page_m else 4096
            pages_free = 0
            for label in ("Pages free", "Pages inactive", "Pages speculative"):
                m = re.search(rf"{label}:\s+(\d+)\.", vm_out)
                if m:
                    pages_free += int(m.group(1))
            avail = min(total, pages_free * page_size)
            used = max(0, total - avail)
            out.update(
                {
                    "ram_total_bytes": total,
                    "ram_used_bytes": used,
                    "ram_available_bytes": avail,
                    "ram_percent": round((used / total) * 100.0, 1) if total else None,
                    "ram_total_human": format_bytes(total),
                    "ram_used_human": format_bytes(used),
                    "ram_available_human": format_bytes(avail),
                }
            )
        except Exception:  # noqa: BLE001
            pass
    return out


def _get_system_uptime() -> float | None:
    raw = _read_text(Path("/proc/uptime"))
    if raw:
        try:
            return float(raw.split()[0])
        except (IndexError, ValueError):
            pass
    if os.name == "nt":
        try:
            import ctypes

            return float(ctypes.windll.kernel32.GetTickCount64()) / 1000.0
        except Exception:  # noqa: BLE001
            pass
    elif sys.platform == "darwin":
        try:
            out = subprocess.check_output(
                ["sysctl", "-n", "kern.boottime"],
                text=True,
                timeout=1.5,
                stderr=subprocess.DEVNULL,
            )
            m = re.search(r"sec\s*=\s*(\d+)", out)
            if m:
                return max(0.0, time.time() - int(m.group(1)))
        except Exception:  # noqa: BLE001
            pass
    return None


def _get_battery_info(
    power_supply_dir: Path = Path("/sys/class/power_supply"),
) -> dict[str, Any]:
    ps_root = Path(power_supply_dir)
    if ps_root.is_dir():
        try:
            entries = sorted(ps_root.iterdir(), key=lambda p: p.name)
        except OSError:
            entries = []
        plugged_sources: list[str] = []
        bat_dir: Path | None = None
        for entry in entries:
            ptype = (_read_text(entry / "type") or "").lower()
            if ptype == "battery" or entry.name.upper().startswith("BAT") or entry.name.lower() == "battery":
                if bat_dir is None:
                    bat_dir = entry
            elif ptype in {"mains", "usb", "ac"} or entry.name.upper().startswith(("AC", "ADP", "USB")):
                if _read_text(entry / "online") == "1":
                    plugged_sources.append(entry.name)
        if bat_dir is not None:
            cap_raw = _read_text(bat_dir / "capacity")
            percent = int(cap_raw) if cap_raw and cap_raw.isdigit() else None
            status = _read_text(bat_dir / "status") or "Unknown"
            health = _read_text(bat_dir / "health")
            tech = _read_text(bat_dir / "technology")
            temp_raw = _read_text(bat_dir / "temp")
            temp_c: float | None = None
            if temp_raw:
                try:
                    tval = float(temp_raw)
                    temp_c = round(tval / 10.0 if abs(tval) > 100 else tval, 1)
                except ValueError:
                    pass
            return {
                "present": True,
                "percent": percent,
                "status": status,
                "plugged": ", ".join(plugged_sources) if plugged_sources else ("Plugged" if status == "Charging" else "Battery"),
                "power_source": bat_dir.name,
                "technology": tech,
                "temperature_c": temp_c,
                "health": health,
            }

    if is_termux():
        t_bat = shutil.which("termux-battery-status")
        if t_bat:
            try:
                raw = subprocess.check_output(
                    [t_bat], text=True, timeout=1.5, stderr=subprocess.DEVNULL
                )
                data = json.loads(raw)
                return {
                    "present": True,
                    "percent": data.get("percentage"),
                    "status": str(data.get("status") or "Unknown").title(),
                    "plugged": str(data.get("plugged") or "Unknown"),
                    "power_source": "Android Battery",
                    "technology": None,
                    "temperature_c": data.get("temperature"),
                    "health": str(data.get("health") or "").title() or None,
                }
            except Exception:  # noqa: BLE001
                pass

    if os.name == "nt":
        try:
            import ctypes

            class SYSTEM_POWER_STATUS(ctypes.Structure):
                _fields_ = [
                    ("ACLineStatus", ctypes.c_byte),
                    ("BatteryFlag", ctypes.c_byte),
                    ("BatteryLifePercent", ctypes.c_byte),
                    ("SystemStatusFlag", ctypes.c_byte),
                    ("BatteryLifeTime", ctypes.c_ulong),
                    ("BatteryFullLifeTime", ctypes.c_ulong),
                ]

            sps = SYSTEM_POWER_STATUS()
            if ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(sps)):
                has_bat = (sps.BatteryFlag & 128) == 0 and sps.BatteryFlag != 255
                if has_bat:
                    pct = None if sps.BatteryLifePercent == 255 else int(sps.BatteryLifePercent)
                    ac = sps.ACLineStatus == 1
                    charging = (sps.BatteryFlag & 8) != 0
                    status = "Charging" if charging else ("AC / Full" if ac else "Discharging")
                    return {
                        "present": True,
                        "percent": pct,
                        "status": status,
                        "plugged": "AC" if ac else "Battery",
                        "power_source": "System Battery",
                        "technology": None,
                        "temperature_c": None,
                        "health": None,
                    }
        except Exception:  # noqa: BLE001
            pass

    if sys.platform == "darwin":
        try:
            out = subprocess.check_output(
                ["pmset", "-g", "batt"], text=True, timeout=1.5, stderr=subprocess.DEVNULL
            )
            m = re.search(r"(\d+)%;\s*([^;]+)", out)
            if m:
                plugged = "AC" if "AC Power" in out else "Battery"
                return {
                    "present": True,
                    "percent": int(m.group(1)),
                    "status": m.group(2).strip().title(),
                    "plugged": plugged,
                    "power_source": "InternalBattery",
                    "technology": None,
                    "temperature_c": None,
                    "health": None,
                }
        except Exception:  # noqa: BLE001
            pass

    return {
        "present": False,
        "percent": None,
        "status": "No battery detected (AC / Desktop)",
        "plugged": "AC",
        "power_source": None,
        "technology": None,
        "temperature_c": None,
        "health": None,
    }


def _get_network_info(
    web_host: str,
    web_port: int,
    tunnel_url: str | None,
    telegram_online: bool,
) -> dict[str, Any]:
    hostname = socket.gethostname()
    primary_ip: str | None = None
    ips: list[str] = []

    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("8.8.8.8", 80))
            ip = sock.getsockname()[0]
            if ip:
                primary_ip = ip
                ips.append(ip)
        finally:
            sock.close()
    except OSError:
        pass

    try:
        for res in socket.getaddrinfo(hostname, None):
            addr = res[4][0]
            if addr and addr not in ips and not addr.startswith("127.") and addr != "::1":
                ips.append(addr)
    except OSError:
        pass

    if not primary_ip and ips:
        primary_ip = ips[0]

    net_stats: dict[str, tuple[int, int]] = {}
    proc_net = _read_text(Path("/proc/net/dev"))
    if proc_net:
        for line in proc_net.splitlines()[2:]:
            if ":" not in line:
                continue
            name, rest = line.split(":", 1)
            cols = rest.split()
            if len(cols) >= 9 and cols[0].isdigit() and cols[8].isdigit():
                net_stats[name.strip()] = (int(cols[0]), int(cols[8]))

    interfaces: list[dict[str, Any]] = []
    sys_net = Path("/sys/class/net")
    if sys_net.is_dir():
        try:
            iface_dirs = sorted(sys_net.iterdir(), key=lambda p: p.name)
        except OSError:
            iface_dirs = []
        for entry in iface_dirs:
            name = entry.name
            state = _read_text(entry / "operstate") or "unknown"
            mac = _read_text(entry / "address")
            mtu_raw = _read_text(entry / "mtu")
            rx, tx = net_stats.get(name, (None, None))
            interfaces.append(
                {
                    "name": name,
                    "state": state,
                    "mac": mac,
                    "mtu": int(mtu_raw) if mtu_raw and mtu_raw.isdigit() else None,
                    "rx_bytes": rx,
                    "tx_bytes": tx,
                    "rx_human": format_bytes(rx) if rx is not None else None,
                    "tx_human": format_bytes(tx) if tx is not None else None,
                }
            )
        interfaces.sort(key=lambda x: (x["name"] == "lo", x["state"] != "up", x["name"]))

    return {
        "hostname": hostname,
        "primary_ip": primary_ip,
        "ips": ips,
        "interfaces": interfaces,
        "web_host": web_host,
        "web_port": web_port,
        "tunnel_url": tunnel_url,
        "telegram_online": telegram_online,
    }


def _get_storage_info(base_dir: Path, db_path: Path, media_dir: Path) -> dict[str, Any]:
    usage = shutil.disk_usage(base_dir)
    percent = round((usage.used / usage.total) * 100.0, 1) if usage.total else 0.0
    db_size = 0
    try:
        if db_path.exists():
            db_size = db_path.stat().st_size
    except OSError:
        db_size = 0

    media_size = 0
    try:
        if media_dir.exists():
            for f in media_dir.rglob("*"):
                if f.is_file():
                    media_size += f.stat().st_size
    except OSError:
        pass

    return {
        "path": str(base_dir),
        "total_bytes": usage.total,
        "used_bytes": usage.used,
        "free_bytes": usage.free,
        "percent": percent,
        "total_human": format_bytes(usage.total),
        "used_human": format_bytes(usage.used),
        "free_human": format_bytes(usage.free),
        "db_size_bytes": db_size,
        "db_size_human": format_bytes(db_size),
        "media_size_bytes": media_size,
        "media_size_human": format_bytes(media_size),
    }


def collect_device_info(
    archiver,
    web_host: str,
    web_port: int,
    telegram_online: bool,
) -> dict[str, Any]:
    """Collect host device system, hardware, storage, battery, and network info."""
    sys_uptime = _get_system_uptime()
    bot_uptime = max(0.0, time.time() - getattr(archiver, "started_at", time.time()))
    load_avg: list[float] | None = None
    if hasattr(os, "getloadavg"):
        try:
            load_avg = [round(x, 2) for x in os.getloadavg()]
        except OSError:
            load_avg = None

    mem = _get_memory_info()
    hardware = {
        "cpu_model": _get_cpu_model(),
        "cpu_cores": os.cpu_count() or 1,
        "load_avg": load_avg,
        **mem,
    }

    now_local = dt.datetime.now().astimezone()
    device = {
        "kind": detect_device_kind(),
        "hostname": socket.gethostname(),
        "os": f"{platform.system()} {platform.release()}".strip(),
        "platform": platform.platform(),
        "arch": platform.machine() or "unknown",
        "python": platform.python_version(),
        "uptime_seconds": int(sys_uptime) if sys_uptime is not None else None,
        "uptime_human": format_duration(sys_uptime) if sys_uptime is not None else "Unknown",
        "bot_uptime_seconds": int(bot_uptime),
        "bot_uptime_human": format_duration(bot_uptime),
        "local_time": now_local.strftime("%Y-%m-%d %H:%M:%S %Z"),
    }

    base_dir = Path(getattr(archiver, "base_dir", "."))
    db_path = Path(getattr(archiver.db, "path", base_dir / "archive.db"))
    media_dir = Path(getattr(archiver, "media_dir", base_dir / "media"))

    return {
        "collected_at": int(time.time()),
        "device": device,
        "hardware": hardware,
        "storage": _get_storage_info(base_dir, db_path, media_dir),
        "battery": _get_battery_info(),
        "network": _get_network_info(
            web_host=web_host,
            web_port=web_port,
            tunnel_url=getattr(archiver, "tunnel_url", None),
            telegram_online=telegram_online,
        ),
    }

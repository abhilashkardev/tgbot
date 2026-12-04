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


def _format_charging_state(status: str, plugged_in: bool) -> tuple[bool, str]:
    low = (status or "").strip().lower()
    is_charging = low == "charging"
    if is_charging:
        return True, "Charging"
    if low == "full" and plugged_in:
        return False, "Full (Plugged in)"
    if plugged_in:
        return False, "Not charging (Plugged in)"
    return False, "Not charging (On battery)"


def _parse_uevent(path: Path) -> dict[str, str]:
    raw = _read_text(path)
    out: dict[str, str] = {}
    if not raw:
        return out
    for line in raw.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def _find_termux_cmd(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    prefix = os.environ.get("PREFIX", "/data/data/com.termux/files/usr")
    cand = Path(prefix) / "bin" / name
    return str(cand) if cand.is_file() else None


def _parse_dumpsys_battery(text: str) -> dict[str, Any] | None:
    if not text or "level:" not in text.lower():
        return None
    kv: dict[str, str] = {}
    for line in text.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            kv[k.strip().lower()] = v.strip()
    level_s = kv.get("level", "")
    if not level_s.isdigit():
        return None
    percent = int(level_s)
    ac = kv.get("ac powered", "").lower() == "true"
    usb = kv.get("usb powered", "").lower() == "true"
    wireless = kv.get("wireless powered", "").lower() == "true"
    plugged_in = ac or usb or wireless
    status_code = kv.get("status", "")
    status_map = {"2": "Charging", "3": "Discharging", "4": "Not charging", "5": "Full"}
    status = status_map.get(status_code, "Charging" if plugged_in else "Discharging")
    if status == "Charging":
        plugged_in = True
    is_charging, charging_state = _format_charging_state(status, plugged_in)
    plugged = "AC Charger" if ac else ("USB" if usb else ("Wireless" if wireless else "Battery"))
    temp_raw = kv.get("temperature", "")
    temp_c = round(int(temp_raw) / 10.0, 1) if temp_raw.lstrip("-").isdigit() else None
    volt_raw = kv.get("voltage", "")
    voltage_v = round(int(volt_raw) / 1000.0, 2) if volt_raw.isdigit() else None
    return {
        "present": True,
        "percent": percent,
        "status": status,
        "is_charging": is_charging,
        "plugged_in": plugged_in,
        "charging_state": charging_state,
        "plugged": plugged,
        "power_source": "Android Battery",
        "technology": kv.get("technology") or None,
        "temperature_c": temp_c,
        "health": None,
        "voltage_v": voltage_v,
        "power_w": None,
        "cycle_count": None,
    }


def _get_thermal_info(
    thermal_dir: Path = Path("/sys/class/thermal"),
) -> dict[str, Any]:
    """Read accessible Linux/Android thermal zones as a lightweight temperature fallback."""
    t_root = Path(thermal_dir)
    if not t_root.is_dir():
        return {"temperature_c": None, "thermal_zones": []}
    try:
        entries = sorted(t_root.iterdir(), key=lambda p: p.name)
    except OSError:
        entries = [t_root / f"thermal_zone{i}" for i in range(16) if (t_root / f"thermal_zone{i}").is_dir()]

    zones: list[dict[str, Any]] = []
    bat_temp: float | None = None
    primary_temp: float | None = None
    for entry in entries:
        if not entry.name.startswith("thermal_zone"):
            continue
        raw_t = _read_text(entry / "temp")
        if not raw_t or not raw_t.lstrip("-").isdigit():
            continue
        val = int(raw_t)
        temp_c = round(val / 1000.0 if abs(val) > 200 else (val / 10.0 if abs(val) > 120 else float(val)), 1)
        if not (5.0 <= temp_c <= 110.0):
            continue
        zname = _read_text(entry / "type") or entry.name
        zones.append({"name": zname, "temp_c": temp_c})
        low = zname.lower()
        if bat_temp is None and any(k in low for k in ("battery", "bat", "bms")):
            bat_temp = temp_c
        if primary_temp is None and any(k in low for k in ("cpu", "soc", "pkg", "x86_pkg", "tsens", "skin", "ap")):
            primary_temp = temp_c
        if len(zones) >= 8:
            break

    chosen = bat_temp if bat_temp is not None else (primary_temp if primary_temp is not None else (zones[0]["temp_c"] if zones else None))
    return {"temperature_c": chosen, "thermal_zones": zones[:4]}


def _get_battery_info(
    power_supply_dir: Path = Path("/sys/class/power_supply"),
    thermal_dir: Path = Path("/sys/class/thermal"),
    thermal_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    therm = thermal_info if thermal_info is not None else _get_thermal_info(thermal_dir)

    def _enrich(res: dict[str, Any]) -> dict[str, Any]:
        if res.get("temperature_c") is None and therm.get("temperature_c") is not None:
            res["temperature_c"] = therm["temperature_c"]
        if therm.get("thermal_zones") and not res.get("thermal_zones"):
            res["thermal_zones"] = therm["thermal_zones"]
        return res

    ps_root = Path(power_supply_dir)
    plugged_sources: list[str] = []
    if ps_root.is_dir():
        try:
            entries = sorted(ps_root.iterdir(), key=lambda p: p.name)
        except OSError:
            entries = []
        if not entries:
            entries = [
                ps_root / cand
                for cand in ("battery", "BAT0", "BAT1", "BAT2", "bms", "ac", "AC", "AC0", "usb", "USB", "Mains")
                if (ps_root / cand).is_dir()
            ]
        bat_dir: Path | None = None
        for entry in entries:
            uev = _parse_uevent(entry / "uevent")
            ptype = (_read_text(entry / "type") or uev.get("POWER_SUPPLY_TYPE", "")).lower()
            if ptype == "battery" or entry.name.upper().startswith("BAT") or entry.name.lower() == "battery":
                if bat_dir is None:
                    bat_dir = entry
            elif ptype in {"mains", "usb", "ac", "wireless"} or entry.name.upper().startswith(("AC", "ADP", "USB")):
                online = _read_text(entry / "online") or uev.get("POWER_SUPPLY_ONLINE")
                if online == "1":
                    plugged_sources.append(entry.name)
        if bat_dir is not None:
            uev = _parse_uevent(bat_dir / "uevent")
            cap_raw = _read_text(bat_dir / "capacity") or uev.get("POWER_SUPPLY_CAPACITY")
            percent = int(cap_raw) if cap_raw and cap_raw.isdigit() else None
            status = _read_text(bat_dir / "status") or uev.get("POWER_SUPPLY_STATUS") or "Unknown"
            # On Android SELinux, /sys/class/power_supply/battery exists but files are unreadable:
            # only trust sysfs if we actually read percentage or a non-Unknown status.
            if percent is not None or status != "Unknown":
                health = _read_text(bat_dir / "health") or uev.get("POWER_SUPPLY_HEALTH")
                tech = _read_text(bat_dir / "technology") or uev.get("POWER_SUPPLY_TECHNOLOGY")
                temp_raw = _read_text(bat_dir / "temp") or uev.get("POWER_SUPPLY_TEMP")
                temp_c: float | None = None
                if temp_raw:
                    try:
                        tval = float(temp_raw)
                        temp_c = round(tval / 10.0 if abs(tval) > 100 else tval, 1)
                    except ValueError:
                        pass
                volt_raw = _read_text(bat_dir / "voltage_now") or uev.get("POWER_SUPPLY_VOLTAGE_NOW")
                voltage_v: float | None = None
                if volt_raw and volt_raw.lstrip("-").isdigit():
                    voltage_v = round(abs(int(volt_raw)) / 1_000_000.0, 2)
                pwr_raw = _read_text(bat_dir / "power_now") or uev.get("POWER_SUPPLY_POWER_NOW")
                cur_raw = _read_text(bat_dir / "current_now") or uev.get("POWER_SUPPLY_CURRENT_NOW")
                power_w: float | None = None
                if pwr_raw and pwr_raw.lstrip("-").isdigit():
                    power_w = round(abs(int(pwr_raw)) / 1_000_000.0, 2)
                elif cur_raw and cur_raw.lstrip("-").isdigit() and voltage_v is not None:
                    power_w = round((abs(int(cur_raw)) / 1_000_000.0) * voltage_v, 2)
                cyc_raw = _read_text(bat_dir / "cycle_count") or uev.get("POWER_SUPPLY_CYCLE_COUNT")
                cycle_count = int(cyc_raw) if cyc_raw and cyc_raw.isdigit() and int(cyc_raw) >= 0 else None

                plugged_in = bool(plugged_sources) or status.lower() in {"charging", "full", "not charging"}
                is_charging, charging_state = _format_charging_state(status, plugged_in)
                return _enrich({
                    "present": True,
                    "percent": percent,
                    "status": status,
                    "is_charging": is_charging,
                    "plugged_in": plugged_in,
                    "charging_state": charging_state,
                    "plugged": ", ".join(plugged_sources) if plugged_sources else ("Plugged" if plugged_in else "Battery"),
                    "power_source": bat_dir.name,
                    "technology": tech,
                    "temperature_c": temp_c,
                    "health": health,
                    "voltage_v": voltage_v,
                    "power_w": power_w,
                    "cycle_count": cycle_count,
                })

    if is_termux():
        t_bat = _find_termux_cmd("termux-battery-status")
        if t_bat:
            try:
                raw = subprocess.check_output(
                    [t_bat], text=True, timeout=2.0, stderr=subprocess.DEVNULL
                )
                data = json.loads(raw)
                raw_status = str(data.get("status") or "Unknown").strip()
                status_title = raw_status.replace("_", " ").title()
                raw_plugged = str(data.get("plugged") or "UNPLUGGED").upper()
                plug_map = {
                    "PLUGGED_AC": "AC Charger",
                    "PLUGGED_USB": "USB",
                    "PLUGGED_WIRELESS": "Wireless",
                    "UNPLUGGED": "Battery",
                }
                plugged_in = raw_plugged != "UNPLUGGED" or raw_status.upper() in {"CHARGING", "FULL"}
                is_charging, charging_state = _format_charging_state(status_title, plugged_in)
                cur_val = data.get("current")
                current_ma = round(abs(float(cur_val)) / 1000.0, 1) if isinstance(cur_val, (int, float)) else None
                return _enrich({
                    "present": True,
                    "percent": data.get("percentage"),
                    "status": status_title,
                    "is_charging": is_charging,
                    "plugged_in": plugged_in,
                    "charging_state": charging_state,
                    "plugged": plug_map.get(raw_plugged, raw_plugged.title()),
                    "power_source": "Android Battery",
                    "technology": None,
                    "temperature_c": data.get("temperature"),
                    "health": str(data.get("health") or "").title() or None,
                    "voltage_v": None,
                    "power_w": None,
                    "current_ma": current_ma,
                    "cycle_count": None,
                })
            except Exception:  # noqa: BLE001
                pass

        dumpsys = _find_android_tool("dumpsys")
        if dumpsys:
            try:
                out = subprocess.check_output(
                    [dumpsys, "battery"], text=True, timeout=1.5, stderr=subprocess.DEVNULL
                )
                parsed = _parse_dumpsys_battery(out)
                if parsed is not None:
                    return _enrich(parsed)
            except Exception:  # noqa: BLE001
                pass

        has_ext = bool(plugged_sources)
        return _enrich({
            "present": False,
            "percent": None,
            "status": "Battery unavailable on Termux",
            "is_charging": False,
            "plugged_in": has_ext,
            "charging_state": "Plugged (" + ", ".join(plugged_sources) + ")" if has_ext else "Unavailable",
            "plugged": ", ".join(plugged_sources) if has_ext else "Unknown",
            "power_source": ", ".join(plugged_sources) if has_ext else "Android (Sensor Restricted)",
            "technology": None,
            "temperature_c": None,
            "health": None,
            "voltage_v": None,
            "power_w": None,
            "cycle_count": None,
            "hint": "Showing thermal & system telemetry instead; install Termux:API for battery %.",
        })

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
                    status = "Charging" if charging else ("Full" if ac and pct == 100 else ("Not charging" if ac else "Discharging"))
                    is_charging, charging_state = _format_charging_state(status, ac or charging)
                    return {
                        "present": True,
                        "percent": pct,
                        "status": status,
                        "is_charging": is_charging,
                        "plugged_in": bool(ac or charging),
                        "charging_state": charging_state,
                        "plugged": "AC" if ac else "Battery",
                        "power_source": "System Battery",
                        "technology": None,
                        "temperature_c": None,
                        "health": None,
                        "voltage_v": None,
                        "power_w": None,
                        "cycle_count": None,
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
                plugged_in = "AC Power" in out
                status = m.group(2).strip().title()
                is_charging, charging_state = _format_charging_state(status, plugged_in)
                return {
                    "present": True,
                    "percent": int(m.group(1)),
                    "status": status,
                    "is_charging": is_charging,
                    "plugged_in": plugged_in,
                    "charging_state": charging_state,
                    "plugged": "AC" if plugged_in else "Battery",
                    "power_source": "InternalBattery",
                    "technology": None,
                    "temperature_c": None,
                    "health": None,
                    "voltage_v": None,
                    "power_w": None,
                    "cycle_count": None,
                }
        except Exception:  # noqa: BLE001
            pass

    return _enrich({
        "present": False,
        "percent": None,
        "status": "No battery detected (AC / Desktop)",
        "is_charging": False,
        "plugged_in": True,
        "charging_state": "AC Power",
        "plugged": ", ".join(plugged_sources) if plugged_sources else "AC",
        "power_source": ", ".join(plugged_sources) if plugged_sources else "AC Mains",
        "technology": None,
        "temperature_c": None,
        "health": None,
        "voltage_v": None,
        "power_w": None,
        "cycle_count": None,
    })


_CELLULAR_GEN_MAP = {
    "NR": "5G",
    "NR_NSA": "5G",
    "NR_SA": "5G",
    "5G": "5G",
    "LTE": "4G (LTE)",
    "LTE_CA": "4G (LTE+)",
    "LTE+": "4G (LTE+)",
    "4G": "4G (LTE)",
    "HSPAP": "3G (HSPA+)",
    "HSPA+": "3G (HSPA+)",
    "HSPA": "3G",
    "HSDPA": "3G",
    "HSUPA": "3G",
    "UMTS": "3G",
    "EVDO": "3G",
    "3G": "3G",
    "EDGE": "2G (EDGE)",
    "GPRS": "2G",
    "CDMA": "2G",
    "1XRTT": "2G",
    "GSM": "2G",
    "2G": "2G",
}

_PHYSICAL_PRIORITY = {
    "Wi-Fi": 0,
    "Ethernet": 1,
    "Mobile Data": 2,
    "USB Tethering": 3,
}


_CELLULAR_GEN_RANK = {
    "5G": 5,
    "4G (LTE+)": 4,
    "4G (LTE)": 4,
    "3G (HSPA+)": 3,
    "3G": 3,
    "2G (EDGE)": 2,
    "2G": 2,
}


def _normalize_cellular_gen(raw: str | None) -> str | None:
    if not raw:
        return None
    best: str | None = None
    best_rank = -1
    for part in re.split(r"[,;/|\s]+", str(raw).strip().upper()):
        if not part or part in {"UNKNOWN", "NONE", "NULL"}:
            continue
        matched = _CELLULAR_GEN_MAP.get(part)
        if not matched:
            if "5G" in part or part == "NR":
                matched = "5G"
            elif "LTE" in part or "4G" in part:
                matched = "4G (LTE)"
            elif "HSPA" in part or "UMTS" in part or "3G" in part:
                matched = "3G"
            elif "EDGE" in part or "GPRS" in part or "2G" in part:
                matched = "2G"
        if matched:
            rank = _CELLULAR_GEN_RANK.get(matched, 1)
            if rank > best_rank:
                best = matched
                best_rank = rank
    return best


def _classify_interface_type(name: str, sys_entry: Path | None = None) -> str:
    low = name.lower()
    if low == "lo" or low.startswith("loop"):
        return "Loopback"
    if sys_entry is not None:
        if (sys_entry / "wireless").exists() or (sys_entry / "phy80211").exists():
            return "Wi-Fi"
        uevent = (_read_text(sys_entry / "uevent") or "").lower()
        if "devtype=wlan" in uevent:
            return "Wi-Fi"
        if "devtype=wwan" in uevent:
            return "Mobile Data"
        if "devtype=gadget" in uevent:
            return "USB Tethering"
    if low.startswith(("wl", "wlan", "wifi", "ath", "ra")):
        return "Wi-Fi"
    if low.startswith(("rmnet", "ccmni", "wwan", "wwp", "qmi", "cdc_mbim")):
        return "Mobile Data"
    if low.startswith(("usb", "rndis", "ncm", "ecm")):
        return "USB Tethering"
    if low.startswith(("tailscale", "tun", "tap", "wg", "utun", "ppp")):
        return "VPN / Tunnel"
    if low.startswith(("br", "virbr", "docker", "veth", "cni", "podman")):
        return "Virtual / Bridge"
    if low.startswith(("en", "eth", "em", "eno", "ens", "enp")):
        return "Ethernet"
    if sys_entry is not None and _read_text(sys_entry / "type") == "1":
        return "Ethernet"
    return "Other"


def _find_android_tool(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    sys_cand = Path("/system/bin") / name
    return str(sys_cand) if sys_cand.is_file() else None


def _default_route_interface(proc_route_path: Path = Path("/proc/net/route")) -> str | None:
    raw = _read_text(proc_route_path)
    if raw:
        candidates: list[tuple[int, str]] = []
        for line in raw.splitlines()[1:]:
            cols = line.split()
            if len(cols) < 7:
                continue
            iface, dest, _, flags_hex = cols[0], cols[1], cols[2], cols[3]
            if dest != "00000000":
                continue
            try:
                flags = int(flags_hex, 16)
                metric = int(cols[6]) if cols[6].isdigit() else 0
            except ValueError:
                continue
            if (flags & 0x3) == 0x3:  # RTF_UP | RTF_GATEWAY
                candidates.append((metric, iface))
        if candidates:
            candidates.sort(key=lambda x: x[0])
            return candidates[0][1]

    ip_bin = _find_android_tool("ip")
    if ip_bin:
        for cmd in ([ip_bin, "route", "get", "1.1.1.1"], [ip_bin, "route", "show", "default"]):
            try:
                out = subprocess.check_output(
                    cmd, text=True, timeout=1.5, stderr=subprocess.DEVNULL
                )
                m = re.search(r"\bdev\s+(\S+)", out)
                if m:
                    return m.group(1)
            except Exception:  # noqa: BLE001
                pass

    if sys.platform == "darwin":
        try:
            out = subprocess.check_output(
                ["route", "-n", "get", "default"],
                text=True,
                timeout=1.5,
                stderr=subprocess.DEVNULL,
            )
            m = re.search(r"interface:\s*(\S+)", out)
            if m:
                return m.group(1)
        except Exception:  # noqa: BLE001
            pass
    return None


def _get_termux_wifi_info() -> tuple[bool, str | None, str | None]:
    """Return (connected, wifi_ip, detail_label) using termux-wifi-connectioninfo if available."""
    t_wifi = shutil.which("termux-wifi-connectioninfo")
    if not t_wifi:
        return False, None, None
    try:
        raw = subprocess.check_output(
            [t_wifi], text=True, timeout=1.2, stderr=subprocess.DEVNULL
        )
        data = json.loads(raw)
        state = str(data.get("supplicant_state") or "").upper()
        wifi_ip = str(data.get("ip") or "").strip() or None
        speed = data.get("link_speed_mbps")
        freq = data.get("frequency_mhz")
        connected = state == "COMPLETED" or (
            bool(wifi_ip) and wifi_ip != "0.0.0.0" and isinstance(speed, (int, float)) and speed > 0
        )
        if not connected:
            return False, None, None
        parts: list[str] = []
        if isinstance(freq, (int, float)) and freq > 0:
            if freq >= 5925:
                parts.append("6 GHz")
            elif freq >= 4900:
                parts.append("5 GHz")
            elif freq >= 2400:
                parts.append("2.4 GHz")
        if isinstance(speed, (int, float)) and speed > 0:
            parts.append(f"{int(speed)} Mbps")
        return True, wifi_ip, " · ".join(parts) if parts else None
    except Exception:  # noqa: BLE001
        return False, None, None


def _get_termux_cellular_info() -> tuple[str | None, str | None, bool | None]:
    """Return (generation_label, operator_name, data_connected) on Android Termux."""
    gen: str | None = None
    operator: str | None = None
    data_connected: bool | None = None
    t_tel = shutil.which("termux-telephony-deviceinfo")
    if t_tel:
        try:
            raw = subprocess.check_output(
                [t_tel], text=True, timeout=1.2, stderr=subprocess.DEVNULL
            )
            data = json.loads(raw)
            gen = _normalize_cellular_gen(data.get("network_type"))
            op = str(data.get("network_operator_name") or "").strip()
            operator = op or None
            ds = str(data.get("data_state") or "").strip().lower()
            if ds:
                data_connected = ds == "connected"
        except Exception:  # noqa: BLE001
            pass
    if not gen or not operator:
        getprop = _find_android_tool("getprop")
        if getprop:
            for prop in ("gsm.network.type", "gsm.operator.alpha"):
                try:
                    val = subprocess.check_output(
                        [getprop, prop], text=True, timeout=1.0, stderr=subprocess.DEVNULL
                    ).strip()
                    if prop == "gsm.network.type" and not gen:
                        gen = _normalize_cellular_gen(val)
                    elif prop == "gsm.operator.alpha" and not operator and val and val.strip(","):
                        op_parts = [p.strip() for p in val.split(",") if p.strip()]
                        operator = op_parts[0] if op_parts else None
                except Exception:  # noqa: BLE001
                    pass
    return gen, operator, data_connected


def _get_windows_connection_type() -> tuple[str | None, str | None]:
    try:
        ps_cmd = (
            "Get-NetRoute -DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue | "
            "Sort-Object RouteMetric | Select-Object -First 1 InterfaceIndex | "
            "ForEach-Object { Get-NetAdapter -InterfaceIndex $_.InterfaceIndex -ErrorAction SilentlyContinue | "
            "Select-Object Name,InterfaceDescription,LinkSpeed,NdisPhysicalMedium | ConvertTo-Json -Compress }"
        )
        raw = subprocess.check_output(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            text=True,
            timeout=2.5,
            stderr=subprocess.DEVNULL,
        ).strip()
        if raw:
            info = json.loads(raw)
            if isinstance(info, list):
                info = info[0] if info else {}
            desc = str(info.get("InterfaceDescription") or info.get("Name") or "").lower()
            medium = str(info.get("NdisPhysicalMedium") or "").lower()
            speed = str(info.get("LinkSpeed") or "").strip()
            if "wi-fi" in desc or "wireless" in desc or "wlan" in desc or "native802_11" in medium or medium == "9":
                return "Wi-Fi", speed or None
            if "wwan" in desc or "cellular" in desc or "lte" in desc or "5g" in desc or "mobile" in desc:
                gen = _normalize_cellular_gen(desc) or "Mobile Data"
                return gen, info.get("Name")
            if "tailscale" in desc or "wireguard" in desc or "vpn" in desc or "tap" in desc:
                return "VPN / Tunnel", info.get("Name")
            return "Ethernet", speed or info.get("Name")
    except Exception:  # noqa: BLE001
        pass
    return None, None


def _get_darwin_interface_type(iface: str) -> str:
    try:
        out = subprocess.check_output(
            ["networksetup", "-listallhardwareports"],
            text=True,
            timeout=1.5,
            stderr=subprocess.DEVNULL,
        )
        cur_port = ""
        for line in out.splitlines():
            if line.startswith("Hardware Port:"):
                cur_port = line.split(":", 1)[1].strip().lower()
            elif line.startswith("Device:") and line.split(":", 1)[1].strip() == iface:
                if "wi-fi" in cur_port or "airport" in cur_port:
                    return "Wi-Fi"
                if "usb" in cur_port or "iphone" in cur_port:
                    return "USB Tethering"
                return "Ethernet"
    except Exception:  # noqa: BLE001
        pass
    return _classify_interface_type(iface)


def _detect_connection_type(
    interfaces: list[dict[str, Any]],
    primary_ip: str | None,
    sys_net_dir: Path = Path("/sys/class/net"),
    proc_route_path: Path = Path("/proc/net/route"),
) -> tuple[str, str | None, str | None, bool]:
    """Detect active host network connection type (Wi-Fi, Ethernet, 4G/5G, VPN, Offline)."""
    by_name = {it["name"]: it for it in interfaces}
    default_iface = _default_route_interface(proc_route_path)
    vpn_active = any(
        it.get("type") == "VPN / Tunnel" and it.get("state") == "up"
        for it in interfaces
    ) or (bool(default_iface) and _classify_interface_type(default_iface) == "VPN / Tunnel")

    if os.name == "nt":
        win_type, win_detail = _get_windows_connection_type()
        if win_type:
            return win_type, win_detail, None, vpn_active

    if is_termux():
        wifi_conn, wifi_ip, wifi_detail = _get_termux_wifi_info()
        cell_gen, cell_op, cell_data_conn = _get_termux_cellular_info()
        def_type = (
            (by_name[default_iface].get("type") if default_iface in by_name else _classify_interface_type(default_iface))
            if default_iface
            else None
        )
        if def_type == "Wi-Fi" or (wifi_conn and (def_type in {None, "VPN / Tunnel"} or wifi_ip == primary_ip)):
            label = "Wi-Fi + VPN" if vpn_active else "Wi-Fi"
            detail_parts = [p for p in (default_iface if def_type == "Wi-Fi" else None, wifi_detail) if p]
            return label, " · ".join(detail_parts) if detail_parts else None, default_iface or "wlan0", vpn_active
        if def_type == "Mobile Data" or cell_data_conn is True or (not wifi_conn and primary_ip and cell_gen):
            base_label = cell_gen or "Mobile Data (4G/5G)"
            label = f"{base_label} + VPN" if vpn_active else base_label
            detail_parts = [p for p in (default_iface if def_type == "Mobile Data" else None, cell_op) if p]
            return label, " · ".join(detail_parts) if detail_parts else None, default_iface, vpn_active
        if def_type in {"Ethernet", "USB Tethering"}:
            label = f"{def_type} + VPN" if vpn_active else def_type
            return label, default_iface, default_iface, vpn_active

    chosen: dict[str, Any] | None = by_name.get(default_iface) if default_iface else None
    if chosen is None and default_iface:
        # Handle routes whose interface was returned by `ip route` when sysfs wasn't readable
        def_type = _classify_interface_type(default_iface)
        if def_type != "VPN / Tunnel":
            chosen = {"name": default_iface, "type": def_type, "state": "up"}

    if chosen and chosen.get("type") == "VPN / Tunnel":
        underlying = [
            it for it in interfaces
            if it.get("state") == "up" and it.get("type") in _PHYSICAL_PRIORITY
        ]
        if underlying:
            underlying.sort(key=lambda x: _PHYSICAL_PRIORITY.get(x.get("type", ""), 99))
            chosen = underlying[0]

    if chosen is None:
        up_phys = [
            it for it in interfaces
            if it.get("state") == "up" and it.get("type") in _PHYSICAL_PRIORITY
        ]
        if up_phys:
            up_phys.sort(key=lambda x: _PHYSICAL_PRIORITY.get(x.get("type", ""), 99))
            chosen = up_phys[0]

    if chosen is None:
        if primary_ip:
            if vpn_active:
                return "VPN / Tunnel", default_iface, default_iface, True
            return "Connected", default_iface, default_iface, vpn_active
        return "Offline", None, None, False

    iface_name = chosen["name"]
    base_type = (
        _get_darwin_interface_type(iface_name)
        if sys.platform == "darwin" and not sys_net_dir.is_dir()
        else chosen.get("type", "Other")
    )

    details: list[str] = [iface_name]
    if base_type == "Mobile Data":
        cell_gen, cell_op, _ = _get_termux_cellular_info() if is_termux() else (None, None, None)
        conn_label = cell_gen or "Mobile Data (4G/5G)"
        if cell_op:
            details.append(cell_op)
    else:
        conn_label = base_type
        speed_raw = _read_text(sys_net_dir / iface_name / "speed")
        if speed_raw and speed_raw.isdigit() and int(speed_raw) > 0:
            details.append(f"{speed_raw} Mbps")

    if vpn_active and base_type != "VPN / Tunnel":
        conn_label = f"{conn_label} + VPN"

    return conn_label, " · ".join(details), default_iface or iface_name, vpn_active


def _list_interfaces_via_ip_cmd(net_stats: dict[str, tuple[int, int]]) -> list[dict[str, Any]]:
    ip_bin = _find_android_tool("ip")
    if not ip_bin:
        return []
    try:
        out = subprocess.check_output(
            [ip_bin, "-o", "link", "show"], text=True, timeout=1.5, stderr=subprocess.DEVNULL
        )
    except Exception:  # noqa: BLE001
        return []
    items: list[dict[str, Any]] = []
    for line in out.splitlines():
        m = re.match(r"^\d+:\s*([^:@]+)(?:@[^:]+)?:\s*<([^>]*)>(.*)$", line.strip())
        if not m:
            continue
        name = m.group(1).strip()
        flags = m.group(2)
        rest = m.group(3)
        mtu_m = re.search(r"\bmtu\s+(\d+)", rest)
        mac_m = re.search(r"\blink/\S+\s+([0-9a-fA-F:]{17})", rest)
        state = "up" if ("UP" in flags.split(",") or "state UP" in rest) else "down"
        rx, tx = net_stats.get(name, (None, None))
        items.append(
            {
                "name": name,
                "type": _classify_interface_type(name),
                "state": state,
                "mac": mac_m.group(1) if mac_m else None,
                "mtu": int(mtu_m.group(1)) if mtu_m else None,
                "rx_bytes": rx,
                "tx_bytes": tx,
                "rx_human": format_bytes(rx) if rx is not None else None,
                "tx_human": format_bytes(tx) if tx is not None else None,
            }
        )
    return items


def _get_network_info(
    web_host: str,
    web_port: int,
    tunnel_url: str | None,
    telegram_online: bool,
    sys_net_dir: Path = Path("/sys/class/net"),
    proc_route_path: Path = Path("/proc/net/route"),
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
    sys_net = Path(sys_net_dir)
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
                    "type": _classify_interface_type(name, entry),
                    "state": state,
                    "mac": mac,
                    "mtu": int(mtu_raw) if mtu_raw and mtu_raw.isdigit() else None,
                    "rx_bytes": rx,
                    "tx_bytes": tx,
                    "rx_human": format_bytes(rx) if rx is not None else None,
                    "tx_human": format_bytes(tx) if tx is not None else None,
                }
            )
    if not interfaces and os.name != "nt":
        interfaces = _list_interfaces_via_ip_cmd(net_stats)
    interfaces.sort(key=lambda x: (x["name"] == "lo", x["state"] != "up", x["name"]))

    conn_type, conn_detail, default_iface, vpn_active = _detect_connection_type(
        interfaces,
        primary_ip=primary_ip,
        sys_net_dir=sys_net,
        proc_route_path=proc_route_path,
    )

    return {
        "hostname": hostname,
        "connection_type": conn_type,
        "connection_detail": conn_detail,
        "default_interface": default_iface,
        "vpn_active": vpn_active,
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

    therm = _get_thermal_info()
    mem = _get_memory_info()
    hardware = {
        "cpu_model": _get_cpu_model(),
        "cpu_cores": os.cpu_count() or 1,
        "load_avg": load_avg,
        "temperature_c": therm.get("temperature_c"),
        "thermal_zones": therm.get("thermal_zones") or [],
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
        "battery": _get_battery_info(thermal_info=therm),
        "network": _get_network_info(
            web_host=web_host,
            web_port=web_port,
            tunnel_url=getattr(archiver, "tunnel_url", None),
            telegram_online=telegram_online,
        ),
    }

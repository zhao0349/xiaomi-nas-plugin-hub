"""Stateless host procfs/sysfs/hwmon/thermal/ATA metric parsers for DeviceManager."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from .common import PHYSICAL_DISK_RE, _as_dict, _read_text

VIRTUAL_IFACE_PREFIXES = ("lo", "veth", "docker", "br-", "virbr", "tun", "tap", "wg")


def parse_cpu_jiffies(proc_stat_text: str | None) -> tuple[int, int] | None:
    if not proc_stat_text:
        return None
    for line in proc_stat_text.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[0] == "cpu":
            try:
                nums = [int(x) for x in parts[1:9]]
            except ValueError:
                return None
            while len(nums) < 8:
                nums.append(0)
            user, nice, system, idle, iowait, irq, softirq, steal = nums[:8]
            idle_all = idle + iowait
            total = user + nice + system + idle + iowait + irq + softirq + steal
            return (total, idle_all) if total > 0 else None
    return None


def compute_cpu_percent(first: tuple[int, int] | None, second: tuple[int, int] | None) -> float | None:
    if first is None or second is None:
        return None
    d_total = second[0] - first[0]
    d_idle = second[1] - first[1]
    if d_total <= 0 or d_idle < 0 or d_idle > d_total:
        return None
    return round(max(0.0, min(100.0, ((d_total - d_idle) / d_total) * 100.0)), 1)


def parse_loadavg(text: str | None) -> dict[str, float | None]:
    if not text:
        return {"load1": None, "load5": None, "load15": None}
    parts = text.split()
    if len(parts) < 3:
        return {"load1": None, "load5": None, "load15": None}
    try:
        vals = [float(parts[0]), float(parts[1]), float(parts[2])]
        if not all(math.isfinite(v) and v >= 0.0 for v in vals):
            return {"load1": None, "load5": None, "load15": None}
        return {
            "load1": round(vals[0], 2),
            "load5": round(vals[1], 2),
            "load15": round(vals[2], 2),
        }
    except ValueError:
        return {"load1": None, "load5": None, "load15": None}


def parse_meminfo(text: str | None) -> dict[str, Any]:
    if not text:
        return {
            "available": False,
            "percent": None,
            "totalBytes": None,
            "usedBytes": None,
            "availBytes": None,
            "availableBytes": None,
            "cachedBytes": None,
            "swapTotalBytes": None,
            "swapUsedBytes": None,
            "swapPercent": None,
            "source": "unavailable",
        }
    values_kb: dict[str, int] = {}
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        tokens = rest.split()
        if tokens:
            try:
                values_kb[key.strip()] = int(tokens[0])
            except ValueError:
                continue
    total_kb = values_kb.get("MemTotal", 0)
    if total_kb <= 0:
        return {
            "available": False,
            "percent": None,
            "totalBytes": None,
            "usedBytes": None,
            "availBytes": None,
            "availableBytes": None,
            "cachedBytes": None,
            "swapTotalBytes": None,
            "swapUsedBytes": None,
            "swapPercent": None,
            "source": "unavailable",
        }
    if "MemAvailable" in values_kb:
        avail_kb = max(0, values_kb["MemAvailable"])
    else:
        avail_kb = max(
            0,
            values_kb.get("MemFree", 0) + values_kb.get("Buffers", 0) + values_kb.get("Cached", 0),
        )
    total_bytes = total_kb * 1024
    avail_bytes = min(total_bytes, avail_kb * 1024)
    used_bytes = max(0, total_bytes - avail_bytes)
    percent = round((used_bytes / total_bytes) * 100.0, 1)
    cached_bytes = max(0, values_kb.get("Cached", 0)) * 1024 if "Cached" in values_kb else None
    swap_total_kb = max(0, values_kb.get("SwapTotal", 0))
    swap_total_bytes = swap_total_kb * 1024
    if "SwapTotal" in values_kb and swap_total_bytes > 0:
        swap_free_kb = max(0, values_kb.get("SwapFree", 0))
        swap_free_bytes = min(swap_total_bytes, swap_free_kb * 1024)
        swap_used_bytes = max(0, swap_total_bytes - swap_free_bytes)
        swap_percent: float | None = round((swap_used_bytes / swap_total_bytes) * 100.0, 1)
    else:
        swap_used_bytes = 0
        swap_percent = None
    return {
        "available": True,
        "percent": percent,
        "totalBytes": total_bytes,
        "usedBytes": used_bytes,
        "availBytes": avail_bytes,
        "availableBytes": avail_bytes,
        "cachedBytes": cached_bytes,
        "swapTotalBytes": swap_total_bytes,
        "swapUsedBytes": swap_used_bytes,
        "swapPercent": swap_percent,
        "source": "proc_meminfo",
    }


def list_active_physical_interfaces(sys_root: Path) -> list[str]:
    net_dir = sys_root / "class" / "net"
    try:
        if not net_dir.is_dir():
            return []
        entries = sorted(net_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return []
    active: list[str] = []
    for entry in entries:
        name = entry.name
        if any(name == prefix or name.startswith(prefix) for prefix in VIRTUAL_IFACE_PREFIXES):
            continue
        try:
            resolved_str = str(entry.resolve()).replace("\\", "/")
            if "/virtual/" in resolved_str:
                continue
        except OSError:
            pass
        if _read_text(entry / "operstate") == "up":
            active.append(name)
    return active


def parse_net_dev_counters(text: str | None, allowed_interfaces: list[str]) -> tuple[int, int] | None:
    if not text:
        return None
    if not allowed_interfaces:
        return (0, 0)
    allowed = set(allowed_interfaces)
    rx_total = 0
    tx_total = 0
    matched = set()
    for line in text.splitlines():
        if ":" not in line:
            continue
        iface, payload = line.split(":", 1)
        iface = iface.strip()
        if iface not in allowed:
            continue
        cols = payload.split()
        if len(cols) < 9:
            continue
        try:
            rx, tx = int(cols[0]), int(cols[8])
            if rx < 0 or tx < 0 or iface in matched:
                return None
            rx_total += rx
            tx_total += tx
            matched.add(iface)
        except ValueError:
            continue
    return (rx_total, tx_total) if matched == allowed else None


def list_physical_disks(sys_root: Path) -> list[str]:
    block_dir = sys_root / "block"
    try:
        if not block_dir.is_dir():
            return []
        return sorted(
            entry.name
            for entry in block_dir.iterdir()
            if PHYSICAL_DISK_RE.fullmatch(entry.name)
        )
    except OSError:
        return []


def parse_diskstats_counters(text: str | None, allowed_disks: list[str]) -> tuple[int, int] | None:
    if not text:
        return None
    if not allowed_disks:
        return (0, 0)
    allowed = set(allowed_disks)
    read_bytes = 0
    write_bytes = 0
    matched = set()
    for line in text.splitlines():
        cols = line.split()
        if len(cols) < 10:
            continue
        dev_name = cols[2]
        if dev_name not in allowed or not PHYSICAL_DISK_RE.fullmatch(dev_name):
            continue
        try:
            read, write = int(cols[5]), int(cols[9])
            if read < 0 or write < 0 or dev_name in matched:
                return None
            read_bytes += read * 512
            write_bytes += write * 512
            matched.add(dev_name)
        except ValueError:
            continue
    return (read_bytes, write_bytes) if matched == allowed else None


def _read_fan_rpm(path: Path) -> int | None:
    raw = _read_text(path)
    if raw is None:
        return None
    try:
        rpm = int(raw)
    except ValueError:
        return None
    return rpm if rpm >= 0 else None


def read_sensors(sys_root: Path) -> dict[str, Any]:
    temperatures: list[dict[str, Any]] = []
    fans: list[dict[str, Any]] = []
    drive_index = 1

    hwmon_base = sys_root / "class" / "hwmon"
    try:
        hw_dirs = sorted(hwmon_base.iterdir(), key=lambda p: p.name) if hwmon_base.is_dir() else []
    except OSError:
        hw_dirs = []
    for hw_dir in hw_dirs:
        try:
            if not hw_dir.is_dir():
                continue
            entries = sorted(hw_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        chip = _read_text(hw_dir / "name") or hw_dir.name
        for item in entries:
            fname = item.name
            if fname.startswith("temp") and fname.endswith("_input"):
                idx = fname[4:-6]
                raw_text = _read_text(item)
                if raw_text is None:
                    continue
                try:
                    raw_val = int(raw_text)
                except ValueError:
                    continue
                celsius = raw_val / 1000.0 if abs(raw_val) >= 200 else float(raw_val)
                label = _read_text(hw_dir / f"temp{idx}_label") or ""
                if not label:
                    if chip == "drivetemp":
                        label = f"硬盘{drive_index}"
                        drive_index += 1
                    else:
                        label = f"{chip}:temp{idx}"
                temperatures.append(
                    {
                        "id": f"{hw_dir.name}:temp{idx}",
                        "source": "hwmon",
                        "chip": chip,
                        "label": label,
                        "celsius": round(celsius, 1),
                    }
                )
            elif fname.startswith("fan") and fname.endswith("_input"):
                idx = fname[3:-6]
                rpm = _read_fan_rpm(item)
                if rpm is None:
                    continue
                label = _read_text(hw_dir / f"fan{idx}_label") or f"{chip}:fan{idx}"
                fans.append(
                    {
                        "id": f"{hw_dir.name}:fan{idx}",
                        "source": "hwmon",
                        "chip": chip,
                        "label": label,
                        "rpm": rpm,
                    }
                )

    if not fans:
        rpm = _read_fan_rpm(sys_root / "module/mifan_rpm/parameters/p_rpm")
        if rpm is not None:
            fans.append({
                "id": "mifan_rpm:p_rpm",
                "source": "mifan_rpm",
                "chip": "mifan_rpm",
                "label": "机箱风扇",
                "rpm": rpm,
            })

    thermal_base = sys_root / "class" / "thermal"
    try:
        tz_dirs = sorted(thermal_base.iterdir(), key=lambda p: p.name) if thermal_base.is_dir() else []
    except OSError:
        tz_dirs = []
    for tz_dir in tz_dirs:
        try:
            if not tz_dir.name.startswith("thermal_zone") or not tz_dir.is_dir():
                continue
        except OSError:
            continue
        raw_text = _read_text(tz_dir / "temp")
        if raw_text is None:
            continue
        try:
            raw_val = int(raw_text)
        except ValueError:
            continue
        celsius = raw_val / 1000.0 if abs(raw_val) >= 200 else float(raw_val)
        tz_type = _read_text(tz_dir / "type") or tz_dir.name
        temperatures.append(
            {
                "id": tz_dir.name,
                "source": "thermal",
                "chip": tz_dir.name,
                "label": tz_type,
                "celsius": round(celsius, 1),
            }
        )

    if temperatures:
        hottest = max(temperatures, key=lambda item: float(item["celsius"]))
        avg_celsius = round(sum(float(item["celsius"]) for item in temperatures) / len(temperatures), 1)
        summary = {
            "maxCelsius": hottest["celsius"],
            "avgCelsius": avg_celsius,
            "tempCount": len(temperatures),
            "fanCount": len(fans),
            "sensorLabel": hottest["label"],
            "sensorSource": hottest["source"],
            "chip": hottest["chip"],
        }
    else:
        summary = {
            "maxCelsius": None,
            "avgCelsius": None,
            "tempCount": 0,
            "fanCount": len(fans),
            "sensorLabel": None,
            "sensorSource": None,
            "chip": None,
        }

    return {
        "available": bool(temperatures or fans),
        "summary": summary,
        "temperatures": temperatures,
        "fans": fans,
    }


def _extract_ata_attr(smart_payload: dict[str, Any], attr_id: int) -> int | None:
    table = _as_dict(smart_payload.get("ata_smart_attributes")).get("table")
    if not isinstance(table, list):
        return None
    for entry in table:
        if isinstance(entry, dict) and entry.get("id") == attr_id:
            raw = _as_dict(entry.get("raw"))
            val = raw.get("value")
            if type(val) is int:
                return val
    return None

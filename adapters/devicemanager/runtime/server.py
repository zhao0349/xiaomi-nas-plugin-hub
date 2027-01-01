#!/usr/bin/env python3
"""Unified Xiaomi NAS Device Manager backend (merging sysmon + devicemanager).

Provides:
- Shared real-time snapshot sampling (CPU, load, memory, storage, physical network & disk I/O,
  hwmon/thermal multi-sensor temperatures, and hwmon or RP05 fan RPMs) without per-request blocking sleeps.
- Cached slow probes: physical disk SMART health (300s TTL, `-n standby,0` standby protection)
  and all Docker containers merged with running-container resource stats (10s TTL).
- Persistent 24-hour history (60s interval, 1440 points) stored outside `releases/`.
- Independent background UPS monitor with default-off auto-shutdown policy, boot_id + monotonic
  boottime persistence across same-boot service restarts, 300s threshold, and 30s retry throttle.
- Loopback-only HTTP server with same-origin Xiaomi client verification, HMAC session cookie,
  and CSRF protection on policy updates.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import hmac
import json
import logging
import math
import mimetypes
import os
import platform
import re
import ipaddress
import secrets
import shutil
import socket
import socketserver
import stat
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from collections.abc import Callable
from urllib.parse import parse_qs, unquote, urlparse
from urllib.request import Request as _UrlRequest, urlopen as _url_open

_dm_resolved = Path(__file__).resolve()
_dm_candidates = [_dm_resolved.parent / "_vendor"]
if len(_dm_resolved.parents) > 3:
    _dm_candidates.append(_dm_resolved.parents[3])
for _dm_cand in _dm_candidates:
    if (_dm_cand / "hub" / "security.py").is_file() or (_dm_cand / "hub" / "log_utils.py").is_file():
        if str(_dm_cand) not in sys.path:
            sys.path.insert(0, str(_dm_cand))
        break

try:
    from hub import log_utils as _dm_log_utils
except ImportError:  # pragma: no cover - fallback when vendored log_utils is absent
    _dm_log_utils = None  # type: ignore[assignment]

try:
    from hub.notification_reporter import HubNotificationReporter as _HubNotificationReporter
except ImportError:  # pragma: no cover - fallback when vendored notification_reporter is absent
    _HubNotificationReporter = None  # type: ignore[assignment]

from hub import http_delivery as _dm_http_delivery
from hub.security import (
    NON_ADMIN_ROLES,
    SecurityBoundaryError,
    ZeroTrustPluginRequestHandler,
    account_in_admin_users as _account_in_admin_users,
    ensure_private_dir as _hub_ensure_private_dir,
    extract_cookie_value as _extract_cookie_value,
    is_authorized_admin_dn,
    normalize_admin_users as _normalize_admin_users,
    prepare_unix_socket_path as _hub_prepare_unix_socket_path,
    read_regular_file_bytes as _hub_read_regular_file_bytes,
    read_stream_with_deadline as _read_stream_with_deadline,
    reject_overloaded_http_request as _reject_overloaded_http_request,
    resolve_socket_gid,
    sigterm_shutdown_context as _sigterm_shutdown_context,
    validate_http_header_part as _validate_http_header_part,
)


def _dm_log(
    logger: logging.Logger | None,
    level: int,
    event: str,
    *,
    persist: bool = False,
    exc_info: Any = False,
    **fields: Any,
) -> None:
    if _dm_log_utils is not None and logger is not None:
        _dm_log_utils.log_event(logger, level, event, persist=persist, exc_info=exc_info, **fields)


def _dm_safe_route_path(raw_path: str | None) -> str:
    if _dm_log_utils is not None:
        return _dm_log_utils.sanitize_route_path(raw_path)
    return "/"


PLUGIN_VERSION = "1.0.0-hub.18"
COOKIE_NAME = "xiaomi_devicemanager_session"
SESSION_TTL_SECONDS = 30 * 24 * 60 * 60
DEFAULT_UNIX_SOCKET = "/run/xiaomi-device-manager/http.sock"
DEFAULT_SOCKET_GROUP = "www-data"
UPS_SHUTDOWN_AFTER_SEC = 300
UPS_RETRY_THROTTLE_SEC = 30
UPS_MAX_SAMPLE_GAP_SEC = 30
UPS_SAMPLE_CHECKPOINT_SEC = 10
UPS_UCI_STAT_PATHS = (Path("/etc/config/system"), Path("/tmp/.uci/system"))
UPS_UCI_CACHE_TTL_SEC = 15.0
UPS_POLL_ACTIVE_SEC = 1.0
UPS_POLL_ADAPTER_IDLE_SEC = 5.0
UPS_POLL_DISCONNECTED_IDLE_SEC = 10.0
COMMAND_TIMEOUT_RC = 124
UPS_SUPPLY_MODES = ("ADAPTER", "UPS", "DISABLE")
UPS_TICKET_TTL_SECONDS = 15 * 60
PHYSICAL_DISK_RE = re.compile(r"^(?:sd[a-z]+|nvme\d+n\d+)$")
VIRTUAL_IFACE_PREFIXES = ("lo", "veth", "docker", "br-", "virbr", "tun", "tap", "wg")
SMART_TEST_ACTIONS = ("short", "long", "abort")
SMART_SCHEDULE_FREQUENCIES = ("daily", "weekly", "monthly")
SMART_HISTORY_MAX_ITEMS = 100
ALERT_RECENT_EVENTS_MAX = 50
ALERT_COOLDOWN_MIN_SEC = 60
ALERT_COOLDOWN_MAX_SEC = 86400
ALERT_DEFAULT_COOLDOWN_SEC = 900
WEBHOOK_MAX_TIMEOUT_SEC = 5.0
WEBHOOK_MAX_CONCURRENT = 4
WEBHOOK_URL_MAX_LEN = 512


def prepare_unix_socket_path(
    socket_path: str | Path,
    socket_group: str | int | None = None,
) -> Path:
    return _hub_prepare_unix_socket_path(
        socket_path,
        socket_group=socket_group,
        default_dedicated_socket=DEFAULT_UNIX_SOCKET,
    )


def _default_boottime() -> float:
    clock_id = getattr(time, "CLOCK_BOOTTIME", getattr(time, "CLOCK_MONOTONIC", None))
    if clock_id is not None and hasattr(time, "clock_gettime"):
        try:
            return float(time.clock_gettime(clock_id))
        except OSError:
            pass
    return float(time.monotonic())


def _default_cmd_runner(cmd: list[str], timeout: float = 5.0) -> tuple[int, str, str]:
    try:
        completed = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return completed.returncode, completed.stdout or "", completed.stderr or ""
    except subprocess.TimeoutExpired as exc:
        return COMMAND_TIMEOUT_RC, "", str(exc)
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, "", str(exc)


def _read_mount_identity(mount_path: Path, proc_root: Path) -> bytes | None:
    # Read kernel metadata without resolving or touching the pool path.
    target = os.fsencode(mount_path.absolute())
    match = None
    for line in (proc_root / "self" / "mountinfo").read_bytes().split(b"\n"):
        before, separator, after = line.partition(b" - ")
        fields = before.split(b" ")
        if not separator or len(fields) < 6 or len(after.split(b" ")) < 3:
            continue
        mounted_at = fields[4]
        if b"\\" in mounted_at:
            mounted_at = re.sub(rb"\\([0-3][0-7]{2})", lambda m: bytes([int(m[1], 8)]), mounted_at)
        if mounted_at == target:
            if match is not None:  # Stacked entries at the same path are ambiguous.
                return None
            match = line
    return match


def _default_statvfs_reader(mount_path: Path, proc_root: Path = Path("/proc")) -> tuple[int, int] | None:
    try:
        mount_identity = _read_mount_identity(mount_path, proc_root)
        if mount_identity is None:
            return None
        if hasattr(os, "statvfs"):
            st = os.statvfs(mount_path)
            total = int(st.f_blocks) * int(st.f_frsize)
            free = int(st.f_bavail) * int(st.f_frsize)
        else:
            usage = shutil.disk_usage(mount_path)
            total, free = int(usage.total), int(usage.free)
        # Discard a sample if the pool disappeared or changed while querying its capacity.
        if _read_mount_identity(mount_path, proc_root) != mount_identity:
            return None
        return (total, free) if total > 0 else None
    except OSError:
        return None


def _ensure_private_dir(dir_path: Path) -> None:
    try:
        _hub_ensure_private_dir(dir_path)
    except SecurityBoundaryError as exc:
        raise OSError(str(exc)) from exc


def _read_regular_file_bytes(path: Path, max_bytes: int = 1024 * 1024) -> bytes:
    try:
        return _hub_read_regular_file_bytes(path, max_bytes=max_bytes)
    except SecurityBoundaryError as exc:
        raise OSError(str(exc)) from exc


def _atomic_write_bytes(path: Path, payload: bytes, mode: int = 0o600) -> None:
    _ensure_private_dir(path.parent)
    try:
        existing = os.lstat(path)
        if stat.S_ISLNK(existing.st_mode) or stat.S_ISDIR(existing.st_mode):
            raise OSError(f"Refusing to overwrite non-regular target: {path}")
    except FileNotFoundError:
        pass
    tmp_name = f".{path.name}.tmp-{os.getpid()}-{secrets.token_hex(6)}"
    if len(tmp_name.encode("utf-8")) > 255:
        tmp_name = f".dm-{os.getpid()}-{secrets.token_hex(10)}.tmp"
    tmp_path = path.parent / tmp_name
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    if hasattr(os, "O_BINARY"):
        flags |= getattr(os, "O_BINARY")
    fd = os.open(tmp_path, flags, mode)
    try:
        written = 0
        while written < len(payload):
            n = os.write(fd, payload[written:])
            if n <= 0:
                raise OSError("Short write")
            written += n
        os.fsync(fd)
        if os.name != "nt" and hasattr(os, "fchmod"):
            os.fchmod(fd, mode)
    except Exception:
        os.close(fd)
        tmp_path.unlink(missing_ok=True)
        raise
    os.close(fd)
    try:
        if os.name == "nt":
            try:
                os.chmod(tmp_path, mode)
            except OSError:
                pass
        os.replace(tmp_path, path)
        if os.name == "nt":
            try:
                os.chmod(path, mode)
            except OSError:
                pass
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _atomic_write_json(path: Path, payload: Any, mode: int = 0o600, *, compact: bool = False) -> None:
    if compact:
        encoded = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    else:
        encoded = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    _atomic_write_bytes(path, encoded, mode=mode)


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None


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


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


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


def _parse_smart_power_state(rc: int, smart_payload: dict[str, Any]) -> str:
    """Classify drive power state strictly from semantic smartctl JSON fields.

    Returns one of: 'standby', 'active', or 'unknown'.
    Supports both smartmontools 7.5 structured ``power_mode.name`` objects and
    legacy plain string ``power_mode`` values. Never scans raw serialized stdout
    or command metadata (e.g. ``smartctl.argv``).
    """
    _ = rc
    if not isinstance(smart_payload, dict) or not smart_payload:
        return "unknown"
    raw_power_mode = smart_payload.get("power_mode")
    if isinstance(raw_power_mode, dict):
        raw_power_mode = raw_power_mode.get("name")
    if isinstance(raw_power_mode, str):
        pm = raw_power_mode.strip().lower()
        if pm:
            if "standby" in pm or "sleep" in pm:
                return "standby"
            if "active" in pm or "idle" in pm:
                return "active"
            return "unknown"
    messages = _as_dict(smart_payload.get("smartctl")).get("messages")
    if isinstance(messages, list):
        for msg in messages:
            text = str(msg.get("string") if isinstance(msg, dict) else msg).strip().lower()
            if not text:
                continue
            if (
                "not implemented" in text
                or "unsupported" in text
                or "unknown" in text
                or "incomplete response" in text
            ):
                return "unknown"
            if "standby" in text or "sleep" in text:
                return "standby"
            if "active" in text or "idle" in text:
                return "active"
    return "unknown"


def _is_smart_standby(rc: int, stdout: str, smart_payload: dict[str, Any]) -> bool:
    _ = stdout
    return _parse_smart_power_state(rc, smart_payload) == "standby"


def _unquote_uci_value(raw: str) -> str:
    value = raw.strip()
    if len(value) >= 2 and value[0] == "'" and value[-1] == "'":
        return value[1:-1].replace("'\\''", "'").strip()
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        return value[1:-1].strip()
    return value


def _parse_uci_show_system(output: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line or "=" not in line:
            continue
        key, _, raw_val = line.partition("=")
        key = key.strip()
        if not key.startswith("system."):
            continue
        parsed[key] = _unquote_uci_value(raw_val)
    return parsed


class UpsMonitor:
    """Independent UPS state & countdown monitor with default-off auto-shutdown policy."""

    def __init__(
        self,
        state_dir: Path,
        cmd_runner: Callable[[list[str], float], tuple[int, str, str]] = _default_cmd_runner,
        clock: Callable[[], float] = _default_boottime,
        wall_clock: Callable[[], float] = time.time,
        boot_id_reader: Callable[[], str | None] | None = None,
        shutdown_executor: Callable[[], None] | None = None,
        shutdown_after_sec: int = UPS_SHUTDOWN_AFTER_SEC,
        retry_throttle_sec: int = UPS_RETRY_THROTTLE_SEC,
        logger: logging.Logger | None = None,
        uci_stat_paths: tuple[Path, ...] | list[Path] | None = None,
    ) -> None:
        self.state_dir = state_dir
        self._logger = logger
        self.config_file = state_dir / "config.json"
        self.timer_file = state_dir / "ups-timer.json"
        self.cmd_runner = cmd_runner
        self.clock = clock
        self.wall_clock = wall_clock
        self.boot_id_reader = boot_id_reader or (
            lambda: _read_text(Path("/proc/sys/kernel/random/boot_id"))
        )
        self.shutdown_executor = shutdown_executor or self._default_poweroff
        self.shutdown_after_sec = shutdown_after_sec
        self.retry_throttle_sec = retry_throttle_sec
        if uci_stat_paths is not None:
            self._uci_stat_paths: tuple[Path, ...] | None = tuple(Path(p) for p in uci_stat_paths)
        elif cmd_runner is _default_cmd_runner:
            self._uci_stat_paths = UPS_UCI_STAT_PATHS
        else:
            self._uci_stat_paths = None

        self._lock = threading.Lock()
        self._sample_ready = threading.Condition(self._lock)
        self._tick_lock = threading.Lock()
        self.wakeup_event = threading.Event()
        self._watch_waiters = 0
        self._uci_cache_sig: tuple[tuple[int, int, int, int, int] | None, ...] | None = None
        self._uci_cache_value: tuple[str | None, str | None, str | None] | None = None
        self._uci_cache_boottime: float | None = None
        self._boot_id = self.boot_id_reader()
        self._policy_enabled = self._load_policy()
        self._started_boottime: float | None = None
        self._started_at: int | None = None
        self._last_shutdown_attempt: float | None = None
        self._shutdown_request: str | None = None
        self._request_revision = 0
        self._last_state: str | None = None
        self._last_health: str | None = None
        self._device_power: str | None = None
        self._sampled_at_ms: int | None = None
        self._sample_boottime = 0.0
        self._last_ups_boottime: float | None = None
        self._timer_checkpoint_bt: float | None = None
        self._client_seqs: dict[str, int] = {}
        self._load_timer()

    def _default_poweroff(self) -> None:
        rc, _out, err = self.cmd_runner(["systemctl", "poweroff"], 10.0)
        if rc == COMMAND_TIMEOUT_RC or rc < 0:
            # The caller timed out or was killed. The manager may already have queued the request.
            raise subprocess.SubprocessError(f"systemctl poweroff result unavailable ({rc})")
        if rc != 0:
            raise RuntimeError(f"systemctl poweroff failed ({rc}): {err.strip()}")

    def _load_policy(self) -> bool:
        try:
            raw = _read_regular_file_bytes(self.config_file, max_bytes=65536).decode("utf-8")
            data = json.loads(raw)
            if isinstance(data, dict) and isinstance(data.get("upsAutoShutdown"), bool):
                return data["upsAutoShutdown"]
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            pass
        return False

    def _save_policy(self, enabled: bool) -> None:
        payload: dict[str, Any] = {}
        try:
            raw = _read_regular_file_bytes(self.config_file, max_bytes=65536).decode("utf-8")
            existing = json.loads(raw)
            if isinstance(existing, dict):
                payload.update(existing)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            pass
        payload["upsAutoShutdown"] = bool(enabled)
        _atomic_write_json(self.config_file, payload)

    def _load_timer(self) -> None:
        if not self._policy_enabled:
            self._unlink_timer_file()
            return
        try:
            raw = _read_regular_file_bytes(self.timer_file, max_bytes=16384).decode("utf-8")
            saved = json.loads(raw)
            if not isinstance(saved, dict):
                self._unlink_timer_file()
                return
            saved_boot = saved.get("boot_id")
            raw_bt = saved["started_boottime"]
            raw_at = saved["started_at"]
            if isinstance(raw_bt, bool) or isinstance(raw_at, bool):
                self._unlink_timer_file()
                return
            started_bt = float(raw_bt)
            started_at = int(raw_at)
            now_bt = self.clock()
            if (
                not self._boot_id
                or saved_boot != self._boot_id
                or not math.isfinite(started_bt)
                or started_bt < 0
                or started_bt > now_bt
            ):
                self._unlink_timer_file()
                return
            self._started_boottime = started_bt
            self._started_at = started_at
            request = saved.get("shutdown_request")
            attempt = saved.get("last_shutdown_attempt")
            if (
                request in ("pending", "failed", "unconfirmed", "accepted")
                and type(attempt) in (int, float)
                and started_bt <= attempt <= now_bt
            ):
                self._last_shutdown_attempt = attempt
                # The old process cannot report the result of an in-flight command after restart.
                self._shutdown_request = "unconfirmed" if request == "pending" else request
            last_sample = saved.get("last_ups_boottime")
            if (type(last_sample) in (int, float) and math.isfinite(last_sample)
                    and started_bt <= last_sample <= now_bt
                    and now_bt - last_sample <= UPS_MAX_SAMPLE_GAP_SEC):
                self._last_ups_boottime = float(last_sample)
                self._timer_checkpoint_bt = float(last_sample)
            elif self._shutdown_request != "accepted":
                # Legacy state or a long observation gap does not prove
                # continuous battery power.
                self._started_boottime = None
                self._started_at = None
                self._last_shutdown_attempt = None
                self._shutdown_request = None
                self._unlink_timer_file()
        except (OSError, UnicodeDecodeError, ValueError, TypeError, KeyError, OverflowError, json.JSONDecodeError):
            self._unlink_timer_file()

    def _save_timer(self) -> None:
        try:
            _atomic_write_json(
                self.timer_file,
                {
                    "boot_id": self._boot_id,
                    "started_boottime": self._started_boottime,
                    "started_at": self._started_at,
                    "shutdown_request": self._shutdown_request,
                    "last_shutdown_attempt": self._last_shutdown_attempt,
                    "last_ups_boottime": self._last_ups_boottime,
                },
            )
            self._timer_checkpoint_bt = self._last_ups_boottime
        except OSError:
            pass

    def _unlink_timer_file(self) -> None:
        try:
            self.timer_file.unlink(missing_ok=True)
        except OSError:
            pass

    def _reset_timer_locked(self) -> None:
        if self._started_boottime is not None:
            self._request_revision += 1
            self._sample_ready.notify_all()
        self._started_boottime = None
        self._started_at = None
        self._last_shutdown_attempt = None
        self._shutdown_request = None
        self._last_ups_boottime = None
        self._timer_checkpoint_bt = None
        self._unlink_timer_file()

    def _read_uci_stat_signature(self) -> tuple[tuple[int, int, int, int, int] | None, ...] | None:
        if not self._uci_stat_paths:
            return None
        entries: list[tuple[int, int, int, int, int] | None] = []
        any_present = False
        for path in self._uci_stat_paths:
            try:
                st = os.stat(path)
            except FileNotFoundError:
                entries.append(None)
            except OSError:
                return None
            else:
                any_present = True
                entries.append((st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size))
        if not any_present:
            return None
        return tuple(entries)

    def read_uci_ups(self, *, force: bool = False) -> tuple[str | None, str | None, str | None]:
        stat_enabled = bool(self._uci_stat_paths)
        sig = self._read_uci_stat_signature() if stat_enabled else None
        if stat_enabled and not force and sig is not None:
            now_bt = self.clock()
            with self._lock:
                if (
                    not self._policy_enabled
                    and self._watch_waiters == 0
                    and self._uci_cache_value is not None
                    and self._uci_cache_sig == sig
                    and self._last_state == "ADAPTER"
                    and self._uci_cache_value[0] == "ADAPTER"
                    and self._uci_cache_boottime is not None
                    and 0.0 <= now_bt - self._uci_cache_boottime < UPS_UCI_CACHE_TTL_SEC
                ):
                    return self._uci_cache_value

        rc, out, _ = self.cmd_runner(["uci", "-q", "show", "system"], 2.0)
        parsed = _parse_uci_show_system(out) if rc == 0 else {}
        if parsed:
            state = parsed.get("system.ups.state", "").upper()
            health = parsed.get("system.ups.health", "").upper()
            device_power = parsed.get("system.device.power", "").lower()
        else:
            def read(key: str) -> str:
                key_rc, key_out, _ = self.cmd_runner(["uci", "-q", "get", key], 2.0)
                return key_out.strip() if key_rc == 0 else ""

            state = read("system.ups.state").upper()
            health = read("system.ups.health").upper()
            device_power = read("system.device.power").lower()

        result = (
            state or None,
            health or None,
            device_power if device_power in ("wake", "sleep") else None,
        )
        if stat_enabled:
            with self._lock:
                if sig is not None:
                    self._uci_cache_sig = sig
                    self._uci_cache_value = result
                    self._uci_cache_boottime = self.clock()
                else:
                    self._uci_cache_sig = None
                    self._uci_cache_value = None
                    self._uci_cache_boottime = None
        return result

    def _record_sample_locked(
        self, state: str | None, health: str | None, device_power: str | None, sampled_bt: float
    ) -> None:
        prev_state = self._last_state
        self._last_state = state
        self._last_health = health
        self._device_power = device_power
        self._sample_boottime = sampled_bt
        self._sampled_at_ms = int(self.wall_clock() * 1000)
        if state is not None and prev_state != state:
            lvl = logging.WARNING if state == "UPS" or prev_state == "UPS" else logging.INFO
            _dm_log(
                self._logger,
                lvl,
                "ups_state_changed",
                prev=prev_state or "unknown",
                state=state,
                health=health or "unknown",
                persist=(state == "UPS" or prev_state == "UPS"),
            )
        if self._started_boottime is not None and (not self._policy_enabled or state != "UPS"):
            # An unreadable supply cannot undo an already accepted request.
            preserve_accepted = (
                self._policy_enabled and self._shutdown_request == "accepted"
                and state not in UPS_SUPPLY_MODES
            )
            if not preserve_accepted:
                if self._policy_enabled and state not in UPS_SUPPLY_MODES:
                    _dm_log(self._logger, logging.WARNING, "ups_countdown_cancelled",
                            reason="unknown_supply", persist=True)
                self._reset_timer_locked()
        self._sample_ready.notify_all()

    def set_policy(
        self,
        enabled: bool,
        *,
        client_id: str | None = None,
        client_seq: int | None = None,
    ) -> dict[str, Any]:
        """Persist and update UPS auto-shutdown policy.

        Ordering scope: (client_id, client_seq) enforces monotonic ordering
        within the same mounted UI instance so a timed-out in-flight request
        cannot overwrite a newer toggle from that instance. It does not aim to
        provide cross-instance/multi-tab global linearizability (which would
        require a server-side revision/CAS token if mandated in the future).
        """
        target_enabled = bool(enabled)
        with self._lock:
            stale = False
            if client_seq is not None and client_seq > 0:
                key = (client_id or "default").strip() or "default"
                last_seq = self._client_seqs.get(key, 0)
                if client_seq <= last_seq:
                    stale = True
            if not stale:
                self._save_policy(target_enabled)
                if client_seq is not None and client_seq > 0:
                    key = (client_id or "default").strip() or "default"
                    self._client_seqs.pop(key, None)
                    self._client_seqs[key] = client_seq
                    if len(self._client_seqs) > 64:
                        oldest_key = next(iter(self._client_seqs))
                        if oldest_key != key:
                            self._client_seqs.pop(oldest_key, None)
                self._policy_enabled = target_enabled
                if not self._policy_enabled:
                    self._reset_timer_locked()
                else:
                    self.wakeup_event.set()
            snap = self._format_snapshot_locked(self.clock())
        if not stale:
            _dm_log(
                self._logger,
                logging.INFO,
                "ups_policy_changed",
                enabled=target_enabled,
                persist=True,
            )
        snap["applied"] = not stale
        return snap

    def _attempt_due_locked(self, now_bt: float) -> bool:
        return (
            self._started_boottime is not None
            and now_bt - self._started_boottime >= self.shutdown_after_sec
            and self._shutdown_request != "accepted"
            and (self._last_shutdown_attempt is None or now_bt - self._last_shutdown_attempt >= self.retry_throttle_sec)
        )

    def _set_shutdown_request_locked(self, state: str) -> None:
        self._shutdown_request = state
        self._request_revision += 1
        self._save_timer()
        self._sample_ready.notify_all()

    def tick(self) -> dict[str, Any]:
        with self._tick_lock:
            state, health, device_power = self.read_uci_ups()
            now_bt = self.clock()

            with self._lock:
                self._record_sample_locked(state, health, device_power, now_bt)
                if not self._policy_enabled or state != "UPS":
                    return self._format_snapshot_locked(now_bt)

                if (self._started_boottime is not None and self._shutdown_request != "accepted"
                        and (self._last_ups_boottime is None
                             or not 0 <= now_bt - self._last_ups_boottime <= UPS_MAX_SAMPLE_GAP_SEC)):
                    self._reset_timer_locked()
                self._last_ups_boottime = now_bt
                if self._started_boottime is None:
                    self._started_boottime = now_bt
                    self._started_at = int(self.wall_clock())
                    self._save_timer()
                    _dm_log(
                        self._logger,
                        logging.WARNING,
                        "ups_outage_countdown_started",
                        shutdown_after_sec=self.shutdown_after_sec,
                        persist=True,
                    )

                if (self._shutdown_request != "accepted" and
                        (self._timer_checkpoint_bt is None or now_bt - self._timer_checkpoint_bt >= UPS_SAMPLE_CHECKPOINT_SEC)):
                    self._save_timer()
                if not self._attempt_due_locked(now_bt):
                    return self._format_snapshot_locked(now_bt)

            confirm_state, confirm_health, confirm_power = self.read_uci_ups(force=True)
            confirm_bt = self.clock()
            with self._lock:
                self._record_sample_locked(confirm_state, confirm_health, confirm_power, confirm_bt)
                if not self._policy_enabled or confirm_state != "UPS":
                    return self._format_snapshot_locked(confirm_bt)
                if not 0 <= confirm_bt - now_bt <= UPS_MAX_SAMPLE_GAP_SEC:
                    self._reset_timer_locked()
                    return self._format_snapshot_locked(confirm_bt)
                self._last_ups_boottime = confirm_bt
                if not self._attempt_due_locked(confirm_bt):
                    return self._format_snapshot_locked(confirm_bt)
                self._last_shutdown_attempt = confirm_bt
                self._set_shutdown_request_locked("pending")
                attempt_revision = self._request_revision

            try:
                self.shutdown_executor()
                result = "accepted"
            except (subprocess.TimeoutExpired, TimeoutError):
                result = "unconfirmed"
            except (RuntimeError, OSError, subprocess.CalledProcessError):
                result = "failed"
            except Exception:
                result = "unconfirmed"
            with self._lock:
                # A policy change while systemctl was running may have retired this event.
                if self._request_revision == attempt_revision:
                    self._set_shutdown_request_locked(result)
                _dm_log(
                    self._logger,
                    logging.ERROR if result in ("failed", "unconfirmed") else logging.WARNING,
                    "ups_auto_shutdown_result",
                    result=result,
                    persist=True,
                )
                return self._format_snapshot_locked(self.clock())

    def _format_snapshot_locked(self, now_bt: float) -> dict[str, Any]:
        available = bool(self._last_state or self._last_health)
        # The firmware may initialize HEALTH even with no UPS connected.
        connected = {"ADAPTER": True, "UPS": True, "DISABLE": False}.get(self._last_state or "")
        if self._started_boottime is None or not self._policy_enabled or self._last_state != "UPS":
            timer = {
                "active": False,
                "elapsedSec": 0,
                "remainingSec": None,
                "startedAt": None,
                "bootId": self._boot_id,
            }
        else:
            elapsed = max(0, int(self._sample_boottime - self._started_boottime))
            timer = {
                "active": self._shutdown_request is None,
                "elapsedSec": elapsed,
                "remainingSec": max(0, self.shutdown_after_sec - elapsed) if self._shutdown_request is None else None,
                "startedAt": self._started_at,
                "bootId": self._boot_id,
            }
        timer["shutdownRequest"] = self._shutdown_request
        timer["retryInSec"] = None
        if self._shutdown_request in ("failed", "unconfirmed") and self._last_shutdown_attempt is not None:
            since_attempt = self._sample_boottime - self._last_shutdown_attempt
            timer["retryInSec"] = max(0, math.ceil(self.retry_throttle_sec - since_attempt))
        return {
            "requestRevision": self._request_revision,
            "sampledAtMs": self._sampled_at_ms,
            "sampleBootMs": int(self._sample_boottime * 1000) if self._sampled_at_ms is not None else None,
            "sampleAgeMs": max(0, int((now_bt - self._sample_boottime) * 1000)) if self._sampled_at_ms is not None else None,
            "available": available,
            "state": self._last_state,
            "health": self._last_health,
            "connected": connected,
            "devicePower": self._device_power,
            "policyEnabled": self._policy_enabled,
            "shutdownAfterSec": self.shutdown_after_sec,
            "timer": timer,
        }

    def _ensure_first_sample(self) -> None:
        with self._lock:
            if self._sampled_at_ms is not None:
                return
        state, health, device_power = self.read_uci_ups()
        with self._lock:
            if self._sampled_at_ms is None:
                self._record_sample_locked(state, health, device_power, self.clock())

    def _has_active_shutdown_countdown_locked(self) -> bool:
        if self._started_boottime is None or not self._policy_enabled:
            return False
        return self._last_state == "UPS" or self._shutdown_request in ("pending", "accepted")

    def has_active_shutdown_countdown(self) -> bool:
        with self._lock:
            return self._has_active_shutdown_countdown_locked()

    def poll_interval_sec(self) -> float:
        with self._lock:
            if (
                self._policy_enabled
                or self._last_state == "UPS"
                or self._has_active_shutdown_countdown_locked()
                or self._watch_waiters > 0
            ):
                return UPS_POLL_ACTIVE_SEC
            if self._last_state == "ADAPTER":
                if self._uci_cache_sig is not None:
                    return UPS_POLL_ACTIVE_SEC
                return UPS_POLL_ADAPTER_IDLE_SEC
            return UPS_POLL_DISCONNECTED_IDLE_SEC

    def snapshot(self) -> dict[str, Any]:
        self._ensure_first_sample()
        with self._lock:
            return self._format_snapshot_locked(self.clock())

    def watch(self, previous_mode: str | None, timeout_sec: float = 15.0) -> dict[str, Any]:
        """Return on supply change, a battery sample, or a shutdown request result."""
        self._ensure_first_sample()
        with self._sample_ready:
            initial_bt = self._sample_boottime
            initial_revision = self._request_revision

            def ready() -> bool:
                mode = self._last_state if self._last_state in UPS_SUPPLY_MODES else "UNKNOWN"
                return (
                    mode != previous_mode or self._request_revision != initial_revision
                    or (mode == "UPS" and self._sample_boottime != initial_bt)
                )

            if not ready():
                self._watch_waiters += 1
                self.wakeup_event.set()
                try:
                    self._sample_ready.wait_for(ready, timeout=timeout_sec)
                finally:
                    self._watch_waiters -= 1
            return {
                "ok": True, "sampledAtMs": self._sampled_at_ms,
                "ups": self._format_snapshot_locked(self.clock()),
            }


class UpsMonitorPairing:
    """One LAN-owner-approved Windows installation, with read-only, expiring tickets."""

    def __init__(self, state_dir: Path) -> None:
        self.path = state_dir / "ups-monitor-pairing.json"

    @staticmethod
    def origin_for_host(host: str) -> str:
        # This exact HTTPS origin will also appear in the plugin's connect-src policy.
        if not re.fullmatch(r"(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:]+\])(?::[0-9]{1,5})?", host):
            raise ValueError("无效的局域网 HTTPS 地址")
        parsed = urlparse("https://" + host)
        if not parsed.hostname or parsed.port == 0:
            raise ValueError("无效的局域网 HTTPS 地址或端口")
        hostname = parsed.hostname
        if ":" in hostname:
            hostname = "[" + ipaddress.IPv6Address(hostname).compressed + "]"
        else:
            labels = hostname.rstrip(".").split(".")
            if not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                       for label in labels):
                raise ValueError("无效的局域网 HTTPS 主机名")
        return "https://" + hostname + (f":{parsed.port}" if parsed.port not in (None, 443) else "")

    def _read(self) -> dict[str, str] | None:
        try:
            data = json.loads(_read_regular_file_bytes(self.path, max_bytes=2048).decode("utf-8"))
            if (
                isinstance(data, dict)
                and re.fullmatch(r"[a-f0-9]{32}", data["clientId"])
                and re.fullmatch(r"[a-f0-9]{64}", data["secret"])
                and isinstance(data["origin"], str)
                and data["origin"] == "https://" + urlparse(data["origin"]).netloc
            ):
                return {**data, "origin": self.origin_for_host(urlparse(data["origin"]).netloc)}
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return None

    def status(self) -> dict[str, Any]:
        binding = self._read()
        if not binding:
            return {"ok": True, "paired": False}
        return {"ok": True, "paired": True, "origin": binding["origin"], "clientId": binding["clientId"]}

    def configure(self, body: Any, host: str) -> dict[str, Any]:
        if body == {"action": "revoke"}:
            self.path.unlink(missing_ok=True)
            return {"ok": True, "paired": False}
        if not isinstance(body, dict) or set(body) != {"action", "clientId"} or body["action"] != "authorize":
            raise ValueError("无效的 UPS 配对操作")
        client_id = body["clientId"]
        if not isinstance(client_id, str) or not re.fullmatch(r"[a-f0-9]{32}", client_id):
            raise ValueError("无效的 Windows 配对标识")
        origin = self.origin_for_host(host)
        _atomic_write_json(self.path, {"origin": origin, "clientId": client_id, "secret": secrets.token_hex(32)})
        return {"ok": True, "paired": True, "origin": origin, "clientId": client_id}

    @staticmethod
    def _signature(binding: dict[str, str], expires: int) -> str:
        return hmac.new(bytes.fromhex(binding["secret"]), f"ups-read:{expires}".encode("ascii"), hashlib.sha256).hexdigest()

    def issue_ticket(self, client_id: str) -> dict[str, Any] | None:
        binding = self._read()
        if not binding or client_id != binding["clientId"]:
            return None
        expires = int(time.time()) + UPS_TICKET_TTL_SECONDS
        key = f"{expires}.{self._signature(binding, expires)}"
        return {"ok": True, "origin": binding["origin"], "key": key, "expiresAt": expires, "ttlSec": UPS_TICKET_TTL_SECONDS}

    def accepts_ticket(self, key: str) -> bool:
        match = re.fullmatch(r"([0-9]{1,12})\.([0-9a-f]{64})", key)
        now = time.time()
        if not match or not now < int(match[1]) <= now + UPS_TICKET_TTL_SECONDS:
            return False
        binding = self._read()
        return bool(binding and hmac.compare_digest(match[2], self._signature(binding, int(match[1]))))


class StandbyConfirmRequiredError(Exception):
    """Raised when an on-demand SMART self-test targets a standby or unknown-power-state drive without confirmWake=True."""

    def __init__(self, device: str, power_state: str = "standby") -> None:
        self.device = device
        self.power_state = power_state if power_state in ("standby", "unknown") else "standby"
        if self.power_state == "unknown":
            msg = f"硬盘 {device} 当前电源状态未知（可能处于休眠态），请确认后继续启动 SMART 自检"
        else:
            msg = f"硬盘 {device} 当前处于休眠状态，请确认唤醒后再启动 SMART 自检"
        super().__init__(msg)


class SmartTestConflictError(Exception):
    """Raised when a SMART self-test is already running on the target physical drive."""

    def __init__(self, device: str) -> None:
        self.device = device
        super().__init__(f"硬盘 {device} 已有正在进行的 SMART 自检任务")


def _normalize_physical_disk_name(raw_device: Any) -> str:
    if not isinstance(raw_device, str):
        raise ValueError("Field 'device' must be a string")
    cleaned = raw_device.strip()
    if cleaned.startswith("/dev/"):
        cleaned = cleaned[5:]
    if not PHYSICAL_DISK_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid physical disk device: {raw_device!r}")
    return cleaned


def _validate_webhook_url(raw_url: Any, *, required: bool) -> str:
    if not isinstance(raw_url, str):
        raise ValueError("Field 'webhook.url' must be a string")
    cleaned = raw_url.strip()
    if not cleaned:
        if required:
            raise ValueError("启用 Webhook 时必须提供有效的 HTTP 或 HTTPS 地址")
        return ""
    if len(cleaned) > WEBHOOK_URL_MAX_LEN:
        raise ValueError(f"Webhook URL length must be <= {WEBHOOK_URL_MAX_LEN}")
    if any(ord(c) <= 32 or ord(c) == 127 for c in cleaned):
        raise ValueError("Webhook URL contains invalid control or whitespace characters")
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Webhook URL scheme must be http or https")
    if not parsed.hostname:
        raise ValueError("Webhook URL must include a valid hostname")
    if parsed.port is not None and not (1 <= parsed.port <= 65535):
        raise ValueError("Webhook URL port out of range")
    return cleaned


def _default_webhook_sender(url: str, payload: dict[str, Any], timeout_sec: float = WEBHOOK_MAX_TIMEOUT_SEC) -> bool:
    bounded_timeout = max(0.5, min(WEBHOOK_MAX_TIMEOUT_SEC, float(timeout_sec)))
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    req = _UrlRequest(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "User-Agent": "xiaomi-device-manager",
        },
    )
    try:
        with _url_open(req, timeout=bounded_timeout) as resp:
            return 200 <= int(getattr(resp, "status", 0) or 0) < 400
    except Exception:
        return False


def _default_smart_schedule() -> dict[str, Any]:
    return {
        "quick": {
            "enabled": False,
            "frequency": "weekly",
            "dayOfWeek": 6,
            "dayOfMonth": 1,
            "hour": 3,
            "minute": 0,
        },
        "extended": {
            "enabled": False,
            "frequency": "monthly",
            "dayOfWeek": 6,
            "dayOfMonth": 1,
            "hour": 4,
            "minute": 0,
        },
        "skipStandby": True,
        "devices": [],
        "lastRunSlots": {},
    }


def _validate_schedule_entry(raw: Any, label: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f"Field '{label}' must be an object")
    unexpected = set(raw.keys()) - {"enabled", "frequency", "dayOfWeek", "dayOfMonth", "hour", "minute"}
    if unexpected:
        raise ValueError(f"Unexpected fields in '{label}': {', '.join(sorted(unexpected))}")
    enabled = raw.get("enabled")
    if not isinstance(enabled, bool):
        raise ValueError(f"Field '{label}.enabled' must be a boolean")
    frequency = raw.get("frequency")
    if not isinstance(frequency, str) or frequency not in SMART_SCHEDULE_FREQUENCIES:
        raise ValueError(f"Field '{label}.frequency' must be one of {', '.join(SMART_SCHEDULE_FREQUENCIES)}")
    day_of_week = raw.get("dayOfWeek", 0)
    if type(day_of_week) is not int or not (0 <= day_of_week <= 6):
        raise ValueError(f"Field '{label}.dayOfWeek' must be an integer between 0 and 6")
    day_of_month = raw.get("dayOfMonth", 1)
    if type(day_of_month) is not int or not (1 <= day_of_month <= 28):
        raise ValueError(f"Field '{label}.dayOfMonth' must be an integer between 1 and 28")
    hour = raw.get("hour", 3)
    if type(hour) is not int or not (0 <= hour <= 23):
        raise ValueError(f"Field '{label}.hour' must be an integer between 0 and 23")
    minute = raw.get("minute", 0)
    if type(minute) is not int or not (0 <= minute <= 59):
        raise ValueError(f"Field '{label}.minute' must be an integer between 0 and 59")
    return {
        "enabled": enabled,
        "frequency": frequency,
        "dayOfWeek": day_of_week,
        "dayOfMonth": day_of_month,
        "hour": hour,
        "minute": minute,
    }


def _ata_log_entry_matches_test_type(entry: dict[str, Any], test_type: str) -> bool | None:
    """Return True if an ATA self-test log entry matches test_type ('short'|'long'),
    False if it explicitly belongs to a different test type, or None if type metadata is absent."""
    if not isinstance(entry, dict) or not entry:
        return None
    raw_type = entry.get("type")
    if isinstance(raw_type, dict):
        type_str = str(raw_type.get("string") or "").strip().lower()
        type_val = raw_type.get("value")
    elif isinstance(raw_type, str):
        type_str = raw_type.strip().lower()
        type_val = None
    else:
        return None

    if type_str:
        is_short = "short" in type_str
        is_extended = "extended" in type_str or "long" in type_str
        if test_type == "short":
            if is_short:
                return True
            if is_extended or "conveyance" in type_str or "selective" in type_str:
                return False
            return None
        if test_type == "long":
            if is_extended:
                return True
            if is_short or "conveyance" in type_str or "selective" in type_str:
                return False
            return None
    if isinstance(type_val, int) and not isinstance(type_val, bool):
        if test_type == "short":
            if type_val in (1, 129):
                return True
            if type_val in (2, 3, 4, 130, 131, 132):
                return False
        elif test_type == "long":
            if type_val in (2, 130):
                return True
            if type_val in (1, 3, 4, 129, 131, 132):
                return False
    return None


def _nvme_log_entry_matches_test_type(entry: dict[str, Any], test_type: str) -> bool | None:
    """Return True if an NVMe self-test log entry matches test_type ('short'|'long'),
    False if it explicitly belongs to a different test type, or None if type metadata is absent."""
    if not isinstance(entry, dict) or not entry:
        return None
    raw_code = entry.get("self_test_code")
    if isinstance(raw_code, dict):
        code_str = str(raw_code.get("string") or "").strip().lower()
        code_val = raw_code.get("value")
    elif isinstance(raw_code, str):
        code_str = raw_code.strip().lower()
        code_val = None
    else:
        return None

    if code_str:
        if test_type == "short":
            if "short" in code_str:
                return True
            if "extended" in code_str or "long" in code_str:
                return False
        elif test_type == "long":
            if "extended" in code_str or "long" in code_str:
                return True
            if "short" in code_str:
                return False
    if isinstance(code_val, int) and not isinstance(code_val, bool):
        if test_type == "short":
            if code_val == 1:
                return True
            if code_val == 2:
                return False
        elif test_type == "long":
            if code_val == 2:
                return True
            if code_val == 1:
                return False
    return None


def _extract_selftest_log_fingerprint(smart_payload: dict[str, Any]) -> str | None:
    """Return a canonical fingerprint of the latest ATA or NVMe self-test log table state,
    or None if no self-test log section is present in smart_payload."""
    ata_std = _as_dict(_as_dict(smart_payload.get("ata_smart_self_test_log")).get("standard"))
    if "table" in ata_std or "count" in ata_std:
        table = ata_std.get("table")
        if isinstance(table, list) and table and isinstance(table[0], dict):
            first = table[0]
            sig = {
                "kind": "ata",
                "count": ata_std.get("count", len(table)),
                "len": len(table),
                "type": first.get("type"),
                "status": first.get("status"),
                "lifetime_hours": first.get("lifetime_hours"),
                "lba_of_first_error": first.get("lba_of_first_error"),
            }
            return json.dumps(sig, sort_keys=True, ensure_ascii=False)
        return json.dumps({"kind": "ata", "count": ata_std.get("count", 0), "len": 0}, sort_keys=True)

    nvme_log = _as_dict(smart_payload.get("nvme_self_test_log"))
    if nvme_log and ("table" in nvme_log or "current_self_test_operation" in nvme_log):
        nvme_table = nvme_log.get("table")
        if isinstance(nvme_table, list) and nvme_table and isinstance(nvme_table[0], dict):
            first = nvme_table[0]
            sig = {
                "kind": "nvme",
                "len": len(nvme_table),
                "self_test_code": first.get("self_test_code"),
                "self_test_result": first.get("self_test_result"),
                "power_on_hours": first.get("power_on_hours"),
                "nsid": first.get("nsid"),
                "failing_lba": first.get("failing_lba"),
            }
            return json.dumps(sig, sort_keys=True, ensure_ascii=False)
        return json.dumps({"kind": "nvme", "len": 0}, sort_keys=True)

    return None


def _parse_smart_selftest_progress(
    smart_payload: dict[str, Any],
    test_type: str,
    started_at_ms: int,
    now_ms: int,
    estimated_duration_sec: int,
    *,
    read_failed: bool = False,
    observed_running: bool = False,
    baseline_log_fingerprint: str | None = None,
) -> dict[str, Any]:
    """Parse ATA or NVMe self-test execution progress and completion status from smartctl -j output.

    Only attributes a completion ('passed') to the current round when either:
    - a running -> completed transition was observed in this round (observed_running=True), or
    - a newly added log entry compared to baseline_log_fingerprint explicitly matches test_type.
    Explicit current ATA interruption/abort/failure always takes precedence over older log entries.
    """
    current_fp = _extract_selftest_log_fingerprint(smart_payload)
    log_changed = (
        baseline_log_fingerprint is not None
        and current_fp is not None
        and current_fp != baseline_log_fingerprint
    )

    # Check ATA self-test status first
    ata_status = _as_dict(_as_dict(smart_payload.get("ata_smart_data")).get("self_test")).get("status")
    if isinstance(ata_status, dict):
        rem_pct = ata_status.get("remaining_percent")
        status_str = str(ata_status.get("string") or "").strip()
        status_lower = status_str.lower()
        passed = ata_status.get("passed")
        val = ata_status.get("value")
        # ATA: remaining_percent present and > 0 (or value 240..255 means in-progress)
        in_progress = (
            (isinstance(rem_pct, (int, float)) and not isinstance(rem_pct, bool) and 0 < float(rem_pct) <= 100)
            or (isinstance(val, int) and not isinstance(val, bool) and 240 <= val <= 255)
            or "in progress" in status_lower
        )
        if in_progress:
            rem_f = float(rem_pct) if isinstance(rem_pct, (int, float)) and not isinstance(rem_pct, bool) else 50.0
            progress = max(0, min(99, int(round(100.0 - rem_f))))
            rem_sec = max(1, int(round(estimated_duration_sec * (rem_f / 100.0))))
            return {
                "running": True,
                "observedRunning": True,
                "progressPercent": progress,
                "remainingSec": rem_sec,
                "status": "running",
                "detail": status_str or f"正在执行（已完成 {progress}%）",
            }
        # Current ata_smart_data.self_test.status interruption/abort/failure ALWAYS takes
        # precedence over older entries in ata_smart_self_test_log.standard.table.
        # ATA status codes: 0x10..0x1F (16..31) aborted by host, 0x20..0x2F (32..47) interrupted by reset.
        if (
            (isinstance(val, int) and not isinstance(val, bool) and 16 <= val <= 47)
            or "aborted" in status_lower
            or "interrupted" in status_lower
            or "reset" in status_lower
        ):
            return {
                "running": False,
                "observedRunning": False,
                "progressPercent": 100,
                "remainingSec": 0,
                "status": "aborted",
                "detail": status_str or "自检已中止或被中断",
            }
        if (
            passed is False
            or (isinstance(val, int) and not isinstance(val, bool) and 48 <= val <= 143)
            or "failed" in status_lower
            or "fatal" in status_lower
        ):
            return {
                "running": False,
                "observedRunning": False,
                "progressPercent": 100,
                "remainingSec": 0,
                "status": "failed",
                "detail": status_str or "SMART 自检未通过",
            }

        # Check latest log entry ONLY when it explicitly matches test_type (True, not False/None)
        # AND is attributable to this round (newly added vs pre-start baseline or observed running).
        table = _as_dict(_as_dict(smart_payload.get("ata_smart_self_test_log")).get("standard")).get("table")
        latest_entry = table[0] if isinstance(table, list) and table and isinstance(table[0], dict) else {}
        latest_type_match = _ata_log_entry_matches_test_type(latest_entry, test_type)
        latest_attributable = bool(latest_entry) and latest_type_match is True and (observed_running or log_changed)

        if latest_attributable:
            latest_status = _as_dict(latest_entry.get("status"))
            latest_passed = latest_status.get("passed")
            latest_val = latest_status.get("value")
            latest_str = str(latest_status.get("string") or "").strip()
            latest_lower = latest_str.lower()
            if latest_status:
                if (
                    (isinstance(latest_val, int) and not isinstance(latest_val, bool) and 16 <= latest_val <= 47)
                    or "aborted" in latest_lower
                    or "interrupted" in latest_lower
                    or "reset" in latest_lower
                ):
                    return {
                        "running": False,
                        "observedRunning": False,
                        "progressPercent": 100,
                        "remainingSec": 0,
                        "status": "aborted",
                        "detail": latest_str or "自检已中止或被中断",
                    }
                if (
                    latest_passed is False
                    or (isinstance(latest_val, int) and not isinstance(latest_val, bool) and 48 <= latest_val <= 143)
                    or "failed" in latest_lower
                    or "fatal" in latest_lower
                ):
                    return {
                        "running": False,
                        "observedRunning": False,
                        "progressPercent": 100,
                        "remainingSec": 0,
                        "status": "failed",
                        "detail": latest_str or "SMART 自检未通过",
                    }
                if latest_passed is True or "completed without error" in latest_lower:
                    return {
                        "running": False,
                        "observedRunning": False,
                        "progressPercent": 100,
                        "remainingSec": 0,
                        "status": "passed",
                        "detail": latest_str or status_str or "自检完成，未发现错误",
                    }

        # ATA status value=0/passed=true also means "no self-test has ever been run" (ataprint.cpp),
        # so only accept it without a new matching log entry when we observed running -> completed
        # in this round and there is no conflicting/untyped log entry.
        ata_explicit_pass = passed is True or "completed without error" in status_lower
        if observed_running and ata_explicit_pass and not latest_entry:
            return {
                "running": False,
                "observedRunning": False,
                "progressPercent": 100,
                "remainingSec": 0,
                "status": "passed",
                "detail": status_str or "自检完成，未发现错误",
            }

    # Check NVMe self-test log
    nvme_log = _as_dict(smart_payload.get("nvme_self_test_log"))
    if nvme_log:
        cur_op = _as_dict(nvme_log.get("current_self_test_operation"))
        op_val = cur_op.get("value")
        if isinstance(op_val, int) and op_val in (1, 2):
            raw_comp = nvme_log.get("current_self_test_completion_percent")
            progress = (
                max(0, min(99, int(raw_comp)))
                if isinstance(raw_comp, (int, float)) and not isinstance(raw_comp, bool)
                else 0
            )
            rem_sec = max(1, int(round(estimated_duration_sec * ((100 - progress) / 100.0))))
            return {
                "running": True,
                "observedRunning": True,
                "progressPercent": progress,
                "remainingSec": rem_sec,
                "status": "running",
                "detail": str(cur_op.get("string") or f"NVMe 自检进行中（{progress}%）"),
            }
        nvme_table = nvme_log.get("table")
        if isinstance(nvme_table, list) and nvme_table and isinstance(nvme_table[0], dict):
            nvme_type_match = _nvme_log_entry_matches_test_type(nvme_table[0], test_type)
            if nvme_type_match is True and (observed_running or log_changed):
                res_dict = _as_dict(nvme_table[0].get("self_test_result"))
                res_val = res_dict.get("value")
                res_str = str(res_dict.get("string") or "").strip()
                if res_val == 0:
                    return {
                        "running": False,
                        "observedRunning": False,
                        "progressPercent": 100,
                        "remainingSec": 0,
                        "status": "passed",
                        "detail": res_str or "NVMe 自检完成，未发现错误",
                    }
                if res_val in (1, 2):
                    return {
                        "running": False,
                        "observedRunning": False,
                        "progressPercent": 100,
                        "remainingSec": 0,
                        "status": "aborted",
                        "detail": res_str or "NVMe 自检已中止",
                    }
                if isinstance(res_val, int):
                    return {
                        "running": False,
                        "observedRunning": False,
                        "progressPercent": 100,
                        "remainingSec": 0,
                        "status": "failed",
                        "detail": res_str or "NVMe 自检异常",
                    }

    # Fallback: keep waiting until estimated duration elapses when no attributable round result yet
    elapsed_sec = max(0.0, (now_ms - started_at_ms) / 1000.0)
    if elapsed_sec < max(5.0, float(estimated_duration_sec)):
        progress = max(0, min(95, int((elapsed_sec / max(1.0, float(estimated_duration_sec))) * 100)))
        rem_sec = max(1, int(estimated_duration_sec - elapsed_sec))
        return {
            "running": True,
            "observedRunning": False,
            "progressPercent": progress,
            "remainingSec": rem_sec,
            "status": "running",
            "detail": f"正在执行 {'快速' if test_type == 'short' else '扩展'}自检",
        }
    return {
        "running": False,
        "observedRunning": False,
        "progressPercent": 100,
        "remainingSec": 0,
        "status": "unknown",
        "detail": "无法读取自检结果（结果未确认）" if read_failed else "未识别到本轮自检结果（结果未确认）",
    }


def _supports_strict_ata_nocheck(disk_name: str, blk: dict[str, Any]) -> bool:
    """Return True only when smartctl -n standby,0,2 (STATUS2) can guarantee non-waking
    exit on unknown/unsupported power mode. Per smartctl(8), STATUS2 applies to ATA only.
    Missing or empty transport metadata is treated as unknown (never guessed from device name)."""
    del disk_name
    raw_tran = blk.get("tran")
    tran = raw_tran.strip().lower() if isinstance(raw_tran, str) else ""
    return tran in ("sata", "ata")


class SmartSelfTestManager:
    """Manages on-demand and scheduled SMART self-tests, progress polling, and persistent history."""

    def __init__(
        self,
        state_dir: Path,
        *,
        smartctl_bin: str = "/usr/sbin/smartctl",
        cmd_runner: Callable[[list[str], float], tuple[int, str, str]] = _default_cmd_runner,
        wall_clock: Callable[[], float] = time.time,
        notifier: Any = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.state_dir = state_dir
        self.smartctl_bin = smartctl_bin
        self.cmd_runner = cmd_runner
        self.wall_clock = wall_clock
        self.notifier = notifier
        self.logger = logger
        self.schedule_file = state_dir / "smart-schedule.json"
        self.history_file = state_dir / "smart-history.json"

        self._state_lock = threading.Lock()
        self._launch_lock = threading.Lock()
        self._active_tests: dict[str, dict[str, Any]] = {}
        self._schedule: dict[str, Any] = self._load_schedule()
        self._history: list[dict[str, Any]] = self._load_history()

    def _load_schedule(self) -> dict[str, Any]:
        default = _default_smart_schedule()
        try:
            raw_bytes = _read_regular_file_bytes(self.schedule_file, max_bytes=32768)
            parsed = json.loads(raw_bytes.decode("utf-8"))
            if isinstance(parsed, dict):
                quick = _validate_schedule_entry(parsed.get("quick", default["quick"]), "quick")
                extended = _validate_schedule_entry(parsed.get("extended", default["extended"]), "extended")
                skip_standby = bool(parsed.get("skipStandby", True))
                raw_devices = parsed.get("devices", [])
                devices: list[str] = []
                if isinstance(raw_devices, list):
                    for d in raw_devices:
                        try:
                            devices.append(f"/dev/{_normalize_physical_disk_name(d)}")
                        except ValueError:
                            continue
                raw_slots = parsed.get("lastRunSlots", {})
                slots = (
                    {str(k): str(v) for k, v in raw_slots.items() if k in ("quick", "extended") and isinstance(v, str)}
                    if isinstance(raw_slots, dict)
                    else {}
                )
                return {
                    "quick": quick,
                    "extended": extended,
                    "skipStandby": skip_standby,
                    "devices": sorted(set(devices)),
                    "lastRunSlots": slots,
                }
        except (OSError, UnicodeDecodeError, ValueError, RecursionError):
            pass
        return default

    def _save_schedule_locked(self) -> None:
        _atomic_write_json(self.schedule_file, self._schedule, mode=0o600)

    def _load_history(self) -> list[dict[str, Any]]:
        try:
            raw_bytes = _read_regular_file_bytes(self.history_file, max_bytes=256 * 1024)
            parsed = json.loads(raw_bytes.decode("utf-8"))
            if isinstance(parsed, list):
                return [item for item in parsed if isinstance(item, dict)][:SMART_HISTORY_MAX_ITEMS]
        except (OSError, UnicodeDecodeError, ValueError, RecursionError):
            pass
        return []

    def _save_history_locked(self) -> None:
        try:
            _atomic_write_json(self.history_file, self._history[:SMART_HISTORY_MAX_ITEMS], mode=0o600)
        except OSError:
            pass

    def _discover_physical_disks(self) -> dict[str, dict[str, Any]]:
        rc, out, _err = self.cmd_runner(
            ["lsblk", "-b", "-J", "-o", "NAME,TYPE,MODEL,SERIAL,TRAN"],
            5.0,
        )
        if rc != 0 or not out.strip():
            return {}
        try:
            parsed = json.loads(out)
        except (json.JSONDecodeError, ValueError, RecursionError):
            return {}
        block_devices = parsed.get("blockdevices") if isinstance(parsed, dict) else None
        if not isinstance(block_devices, list):
            return {}
        disks: dict[str, dict[str, Any]] = {}
        for blk in block_devices:
            if not isinstance(blk, dict):
                continue
            name = str(blk.get("name") or "")
            if blk.get("type") != "disk" or not PHYSICAL_DISK_RE.fullmatch(name):
                continue
            disk_info: dict[str, Any] = {
                "model": str(blk.get("model") or "").strip() or "未知型号",
                "serial": str(blk.get("serial") or "").strip(),
                "supportsStrictAtaNocheck": _supports_strict_ata_nocheck(name, blk),
            }
            if "tran" in blk:
                disk_info["tran"] = str(blk.get("tran") or "").strip().lower()
            disks[name] = disk_info
        return disks

    def _probe_drive_power_state(self, disk_name: str) -> str:
        # Specify STATUS2=2 so smartctl exits immediately if the device does not
        # support CHECK POWER MODE or returns an unknown power mode (smartctl(8) -n).
        rc, out, _err = self.cmd_runner(
            [self.smartctl_bin, "-n", "standby,0,2", "-i", "-j", f"/dev/{disk_name}"],
            8.0,
        )
        try:
            payload = json.loads(out) if out.strip() else {}
        except (json.JSONDecodeError, ValueError, RecursionError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        return _parse_smart_power_state(rc, payload)

    def _probe_selftest_log_baseline(self, device_path: str) -> str | None:
        rc, out, _err = self.cmd_runner(
            [self.smartctl_bin, "-n", "standby,0,2", "-l", "selftest", "-j", device_path],
            8.0,
        )
        if rc != 0 or not out.strip():
            return None
        try:
            payload = json.loads(out)
        except (json.JSONDecodeError, ValueError, RecursionError):
            return None
        if not isinstance(payload, dict):
            return None
        return _extract_selftest_log_fingerprint(payload)

    @staticmethod
    def _public_active_record(rec: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in rec.items() if not k.startswith("_")}

    def _notify_test(
        self,
        disk_name: str,
        test_type: str,
        status: str,
        *,
        percent: float | None = None,
        detail: str = "",
        error: str | None = None,
    ) -> None:
        if self.notifier is None:
            return
        type_label = "快速自检" if test_type == "short" else "扩展自检"
        self.notifier.upsert(
            f"smart-test:{disk_name}",
            title=f"硬盘 /dev/{disk_name} SMART {type_label}",
            status=status,
            stage=status,
            percent=percent,
            detail=detail,
            error=error,
        )

    def _record_history_locked(self, entry: dict[str, Any]) -> None:
        self._history.insert(0, entry)
        del self._history[SMART_HISTORY_MAX_ITEMS:]
        self._save_history_locked()

    def start_test(
        self,
        raw_device: Any,
        test_type: str,
        *,
        confirm_wake: bool = False,
        source: str = "manual",
    ) -> dict[str, Any]:
        if test_type not in ("short", "long"):
            raise ValueError("Field 'action' must be 'short', 'long', or 'abort'")
        disk_name = _normalize_physical_disk_name(raw_device)
        device_path = f"/dev/{disk_name}"

        with self._launch_lock:
            discovered = self._discover_physical_disks()
            if disk_name not in discovered:
                raise ValueError(f"Physical disk {device_path} was not found by lsblk")

            with self._state_lock:
                if device_path in self._active_tests:
                    raise SmartTestConflictError(device_path)
                skip_standby = bool(self._schedule.get("skipStandby", True)) if source == "scheduled" else False

            if source == "scheduled" and skip_standby and not discovered[disk_name].get("supportsStrictAtaNocheck", False):
                power_state = "unknown"
            else:
                power_state = self._probe_drive_power_state(disk_name)

            if power_state != "active":
                if source == "scheduled":
                    if skip_standby:
                        _dm_log(
                            self.logger,
                            logging.INFO,
                            "smart_scheduled_test_skipped_non_active",
                            device=device_path,
                            test_type=test_type,
                            power_state=power_state,
                        )
                        return {
                            "skipped": True,
                            "reason": power_state,
                            "powerState": power_state,
                            "device": device_path,
                        }
                elif not confirm_wake:
                    raise StandbyConfirmRequiredError(device_path, power_state=power_state)

            baseline_fp = self._probe_selftest_log_baseline(device_path) if power_state == "active" else None

            rc, out, err = self.cmd_runner([self.smartctl_bin, "-t", test_type, device_path], 10.0)
            if rc != 0:
                detail_msg = (err or out or f"smartctl exited with code {rc}").strip()[:240]
                raise RuntimeError(f"启动 {device_path} SMART 自检失败：{detail_msg}")

            # Estimate duration (2 min for short, 60 min for long unless output specifies minutes)
            est_sec = 120 if test_type == "short" else 3600
            m = re.search(r"Please wait\s+(\d+)\s+minutes?", out, re.IGNORECASE)
            if m:
                try:
                    est_sec = max(60, int(m.group(1)) * 60)
                except ValueError:
                    pass

            now_ms = int(self.wall_clock() * 1000)
            active_record = {
                "id": f"st-{now_ms}-{secrets.token_hex(3)}",
                "device": device_path,
                "model": discovered[disk_name]["model"],
                "testType": test_type,
                "source": source,
                "status": "running",
                "startedAtMs": now_ms,
                "updatedAtMs": now_ms,
                "progressPercent": 0,
                "estimatedDurationSec": est_sec,
                "remainingSec": est_sec,
                "detail": f"已启动 {'快速' if test_type == 'short' else '扩展'}自检",
                "_observedRunning": False,
                "_baselineLogFingerprint": baseline_fp,
            }
            with self._state_lock:
                self._active_tests[device_path] = active_record

            self._notify_test(
                disk_name,
                test_type,
                "running",
                percent=0.0,
                detail=active_record["detail"],
            )
            _dm_log(
                self.logger,
                logging.INFO,
                "smart_test_started",
                device=device_path,
                test_type=test_type,
                source=source,
                persist=True,
            )
            return {"skipped": False, "test": copy_snapshot(self._public_active_record(active_record))}

    def abort_test(self, raw_device: Any) -> dict[str, Any]:
        disk_name = _normalize_physical_disk_name(raw_device)
        device_path = f"/dev/{disk_name}"

        with self._launch_lock:
            discovered = self._discover_physical_disks()
            if disk_name not in discovered:
                raise ValueError(f"Physical disk {device_path} was not found by lsblk")

            rc, out, err = self.cmd_runner([self.smartctl_bin, "-X", device_path], 10.0)
            if rc != 0:
                detail_msg = (err or out or f"smartctl exited with code {rc}").strip()[:240]
                raise RuntimeError(f"中止 {device_path} SMART 自检失败：{detail_msg}")

            now_ms = int(self.wall_clock() * 1000)
            aborted_entry: dict[str, Any] | None = None
            with self._state_lock:
                active = self._active_tests.pop(device_path, None)
                if active is not None:
                    aborted_entry = {
                        "id": active["id"],
                        "device": device_path,
                        "model": active.get("model", discovered[disk_name]["model"]),
                        "testType": active["testType"],
                        "source": active.get("source", "manual"),
                        "status": "aborted",
                        "startedAtMs": active["startedAtMs"],
                        "finishedAtMs": now_ms,
                        "detail": "已由管理员手动中止",
                    }
                    self._record_history_locked(aborted_entry)

            if aborted_entry is not None:
                self._notify_test(
                    disk_name,
                    aborted_entry["testType"],
                    "interrupted",
                    detail=aborted_entry["detail"],
                )
            _dm_log(
                self.logger,
                logging.INFO,
                "smart_test_aborted",
                device=device_path,
                persist=True,
            )
            return {"aborted": True, "device": device_path}

    def poll_active_tests(self) -> None:
        with self._state_lock:
            active_items = [dict(v) for v in self._active_tests.values()]
        if not active_items:
            return

        for item in active_items:
            device_path = str(item["device"])
            disk_name = device_path.removeprefix("/dev/")
            rc, out, _err = self.cmd_runner(
                [self.smartctl_bin, "-n", "standby,0,2", "-c", "-l", "selftest", "-j", device_path],
                8.0,
            )
            try:
                smart_payload = json.loads(out) if out.strip() else {}
            except (json.JSONDecodeError, ValueError, RecursionError):
                smart_payload = {}
            if not isinstance(smart_payload, dict):
                smart_payload = {}

            now_ms = int(self.wall_clock() * 1000)
            parsed = _parse_smart_selftest_progress(
                smart_payload,
                item["testType"],
                int(item["startedAtMs"]),
                now_ms,
                int(item.get("estimatedDurationSec") or 120),
                read_failed=(rc != 0),
                observed_running=bool(item.get("_observedRunning", False)),
                baseline_log_fingerprint=item.get("_baselineLogFingerprint"),
            )
            if parsed["running"]:
                with self._state_lock:
                    cur = self._active_tests.get(device_path)
                    if cur is not None and cur.get("id") == item["id"]:
                        cur["progressPercent"] = parsed["progressPercent"]
                        cur["remainingSec"] = parsed["remainingSec"]
                        cur["updatedAtMs"] = now_ms
                        cur["detail"] = parsed["detail"]
                        if parsed.get("observedRunning"):
                            cur["_observedRunning"] = True
                self._notify_test(
                    disk_name,
                    item["testType"],
                    "running",
                    percent=float(parsed["progressPercent"]),
                    detail=parsed["detail"],
                )
            else:
                terminal_status = parsed["status"]
                history_entry = {
                    "id": item["id"],
                    "device": device_path,
                    "model": item.get("model", "未知型号"),
                    "testType": item["testType"],
                    "source": item.get("source", "manual"),
                    "status": terminal_status,
                    "startedAtMs": item["startedAtMs"],
                    "finishedAtMs": now_ms,
                    "detail": parsed["detail"],
                }
                with self._state_lock:
                    cur = self._active_tests.get(device_path)
                    if cur is not None and cur.get("id") == item["id"]:
                        self._active_tests.pop(device_path, None)
                        self._record_history_locked(history_entry)
                notif_status = (
                    "succeeded"
                    if terminal_status == "passed"
                    else "interrupted"
                    if terminal_status in ("aborted", "unknown")
                    else "failed"
                )
                self._notify_test(
                    disk_name,
                    item["testType"],
                    notif_status,
                    percent=100.0 if notif_status == "succeeded" else None,
                    detail=parsed["detail"],
                    error=parsed["detail"] if notif_status == "failed" else None,
                )

    def update_schedule(self, body: Any) -> dict[str, Any]:
        if not isinstance(body, dict):
            raise ValueError("Schedule payload must be a JSON object")
        unexpected = set(body.keys()) - {"quick", "extended", "skipStandby", "devices"}
        if unexpected:
            raise ValueError(f"Unexpected fields: {', '.join(sorted(unexpected))}")
        quick = _validate_schedule_entry(body.get("quick"), "quick")
        extended = _validate_schedule_entry(body.get("extended"), "extended")
        skip_standby = body.get("skipStandby")
        if not isinstance(skip_standby, bool):
            raise ValueError("Field 'skipStandby' must be a boolean")
        raw_devices = body.get("devices", [])
        if not isinstance(raw_devices, list) or len(raw_devices) > 32:
            raise ValueError("Field 'devices' must be a list of up to 32 disk paths")
        devices = sorted({f"/dev/{_normalize_physical_disk_name(d)}" for d in raw_devices})

        with self._state_lock:
            prev_slots = dict(self._schedule.get("lastRunSlots") or {})
            self._schedule = {
                "quick": quick,
                "extended": extended,
                "skipStandby": skip_standby,
                "devices": devices,
                "lastRunSlots": prev_slots,
            }
            self._save_schedule_locked()
            return copy_snapshot(self._schedule)

    def tick_schedule(self) -> list[dict[str, Any]]:
        now_dt = datetime.fromtimestamp(self.wall_clock())
        slot_key = now_dt.strftime("%Y-%m-%dT%H:%M")
        due_kinds: list[tuple[str, str]] = []
        configured_devices: list[str] = []

        with self._state_lock:
            slots = self._schedule.setdefault("lastRunSlots", {})
            for kind, test_type in (("quick", "short"), ("extended", "long")):
                cfg = self._schedule.get(kind)
                if not isinstance(cfg, dict) or not cfg.get("enabled"):
                    continue
                if slots.get(kind) == slot_key:
                    continue
                if int(cfg.get("hour", -1)) != now_dt.hour or int(cfg.get("minute", -1)) != now_dt.minute:
                    continue
                freq = cfg.get("frequency")
                matched = False
                if freq == "daily":
                    matched = True
                elif freq == "weekly" and int(cfg.get("dayOfWeek", -1)) == now_dt.weekday():
                    matched = True
                elif freq == "monthly" and int(cfg.get("dayOfMonth", -1)) == now_dt.day:
                    matched = True
                if matched:
                    slots[kind] = slot_key
                    due_kinds.append((kind, test_type))
            if due_kinds:
                configured_devices = list(self._schedule.get("devices") or [])
                try:
                    self._save_schedule_locked()
                except OSError:
                    pass

        if not due_kinds:
            return []

        discovered = self._discover_physical_disks()
        if not discovered:
            return []
        if configured_devices:
            allowed_names = {d.removeprefix("/dev/") for d in configured_devices}
            targets = [name for name in sorted(discovered) if name in allowed_names]
        else:
            targets = sorted(discovered)

        results: list[dict[str, Any]] = []
        for _kind, test_type in due_kinds:
            for disk_name in targets:
                try:
                    res = self.start_test(disk_name, test_type, confirm_wake=False, source="scheduled")
                    results.append(res)
                except (SmartTestConflictError, StandbyConfirmRequiredError, RuntimeError, ValueError) as exc:
                    _dm_log(
                        self.logger,
                        logging.WARNING,
                        "smart_scheduled_test_skipped",
                        device=f"/dev/{disk_name}",
                        test_type=test_type,
                        reason=str(exc),
                    )
        return results

    def status(self) -> dict[str, Any]:
        with self._state_lock:
            return {
                "active": copy.deepcopy(
                    {k: self._public_active_record(v) for k, v in self._active_tests.items()}
                ),
                "history": copy.deepcopy(self._history),
                "schedule": copy.deepcopy(self._schedule),
            }

    def summary(self) -> dict[str, Any]:
        with self._state_lock:
            return {
                "activeCount": len(self._active_tests),
                "activeDevices": sorted(self._active_tests.keys()),
            }


def _default_alert_rules() -> dict[str, Any]:
    return {
        "cooldownSec": ALERT_DEFAULT_COOLDOWN_SEC,
        "webhook": {
            "enabled": False,
            "url": "",
        },
        "rules": {
            "driveTemp": {"enabled": True, "warn": 50, "critical": 60},
            "sensorTemp": {"enabled": True, "warn": 75, "critical": 85},
            "badSectors": {"enabled": True, "warn": 1, "critical": 10},
            "smartHealth": {"enabled": True},
            "storageUsage": {"enabled": True, "warn": 80, "critical": 90},
        },
    }


def _validate_threshold_rule(
    raw: Any,
    name: str,
    *,
    min_val: float,
    max_val: float,
    integer_only: bool = False,
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f"Rule '{name}' must be an object")
    unexpected = set(raw.keys()) - {"enabled", "warn", "critical"}
    if unexpected:
        raise ValueError(f"Unexpected fields in rule '{name}': {', '.join(sorted(unexpected))}")
    enabled = raw.get("enabled")
    if not isinstance(enabled, bool):
        raise ValueError(f"Field 'rules.{name}.enabled' must be a boolean")
    warn = raw.get("warn")
    crit = raw.get("critical")
    if integer_only:
        if type(warn) is not int or type(crit) is not int:
            raise ValueError(f"Rule '{name}' thresholds must be integers")
    else:
        if (
            not isinstance(warn, (int, float))
            or isinstance(warn, bool)
            or not math.isfinite(float(warn))
            or not isinstance(crit, (int, float))
            or isinstance(crit, bool)
            or not math.isfinite(float(crit))
        ):
            raise ValueError(f"Rule '{name}' thresholds must be finite numbers")
    if float(warn) < min_val or float(crit) > max_val or float(warn) >= float(crit):
        raise ValueError(
            f"Rule '{name}' thresholds must satisfy {min_val} <= warn < critical <= {max_val}"
        )
    return {
        "enabled": enabled,
        "warn": int(warn) if integer_only else round(float(warn), 1),
        "critical": int(crit) if integer_only else round(float(crit), 1),
    }


def _validate_alert_rules_payload(body: Any) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise ValueError("Alert rules payload must be a JSON object")
    unexpected = set(body.keys()) - {"cooldownSec", "webhook", "rules"}
    if unexpected:
        raise ValueError(f"Unexpected fields: {', '.join(sorted(unexpected))}")

    cooldown_sec = body.get("cooldownSec")
    if type(cooldown_sec) is not int or not (ALERT_COOLDOWN_MIN_SEC <= cooldown_sec <= ALERT_COOLDOWN_MAX_SEC):
        raise ValueError(
            f"Field 'cooldownSec' must be an integer between {ALERT_COOLDOWN_MIN_SEC} and {ALERT_COOLDOWN_MAX_SEC}"
        )

    raw_webhook = body.get("webhook")
    if not isinstance(raw_webhook, dict):
        raise ValueError("Field 'webhook' must be an object")
    wh_unexpected = set(raw_webhook.keys()) - {"enabled", "url"}
    if wh_unexpected:
        raise ValueError(f"Unexpected fields in 'webhook': {', '.join(sorted(wh_unexpected))}")
    wh_enabled = raw_webhook.get("enabled")
    if not isinstance(wh_enabled, bool):
        raise ValueError("Field 'webhook.enabled' must be a boolean")
    wh_url = _validate_webhook_url(raw_webhook.get("url", ""), required=wh_enabled)

    raw_rules = body.get("rules")
    if not isinstance(raw_rules, dict):
        raise ValueError("Field 'rules' must be an object")
    expected_rule_keys = {"driveTemp", "sensorTemp", "badSectors", "smartHealth", "storageUsage"}
    rules_unexpected = set(raw_rules.keys()) - expected_rule_keys
    if rules_unexpected:
        raise ValueError(f"Unexpected rules: {', '.join(sorted(rules_unexpected))}")

    raw_smart_health = raw_rules.get("smartHealth")
    if not isinstance(raw_smart_health, dict) or not isinstance(raw_smart_health.get("enabled"), bool):
        raise ValueError("Rule 'smartHealth' must be an object with boolean 'enabled'")
    if set(raw_smart_health.keys()) - {"enabled"}:
        raise ValueError("Unexpected fields in rule 'smartHealth'")

    return {
        "cooldownSec": cooldown_sec,
        "webhook": {"enabled": wh_enabled, "url": wh_url},
        "rules": {
            "driveTemp": _validate_threshold_rule(raw_rules.get("driveTemp"), "driveTemp", min_val=20, max_val=100),
            "sensorTemp": _validate_threshold_rule(raw_rules.get("sensorTemp"), "sensorTemp", min_val=30, max_val=120),
            "badSectors": _validate_threshold_rule(
                raw_rules.get("badSectors"), "badSectors", min_val=1, max_val=100000, integer_only=True
            ),
            "smartHealth": {"enabled": raw_smart_health["enabled"]},
            "storageUsage": _validate_threshold_rule(raw_rules.get("storageUsage"), "storageUsage", min_val=10, max_val=100),
        },
    }


class HardwareAlertManager:
    """Evaluates hardware threshold rules with hysteresis, cooldowns, Hub notifications, and webhooks."""

    _HYSTERESIS = {
        "driveTemp": 2.0,
        "sensorTemp": 3.0,
        "badSectors": 0.0,
        "storageUsage": 2.0,
    }
    _SEVERITY_RANK = {"ok": 0, "warning": 1, "critical": 2}

    def __init__(
        self,
        state_dir: Path,
        *,
        wall_clock: Callable[[], float] = time.time,
        notifier: Any = None,
        webhook_sender: Callable[[str, dict[str, Any], float], bool] | None = None,
        webhook_timeout_sec: float = WEBHOOK_MAX_TIMEOUT_SEC,
        logger: logging.Logger | None = None,
    ) -> None:
        self.state_dir = state_dir
        self.wall_clock = wall_clock
        self.notifier = notifier
        self.webhook_sender = webhook_sender or _default_webhook_sender
        self.webhook_timeout_sec = max(0.5, min(WEBHOOK_MAX_TIMEOUT_SEC, float(webhook_timeout_sec)))
        self.logger = logger
        self.rules_file = state_dir / "alert-rules.json"
        self.state_file = state_dir / "alert-state.json"

        self._lock = threading.Lock()
        self._webhook_sem = threading.Semaphore(WEBHOOK_MAX_CONCURRENT)
        self._rules: dict[str, Any] = self._load_rules()
        self._state: dict[str, Any] = self._load_state()
        self._active_alerts: dict[str, dict[str, Any]] = {}

    def _load_rules(self) -> dict[str, Any]:
        try:
            raw_bytes = _read_regular_file_bytes(self.rules_file, max_bytes=32768)
            parsed = json.loads(raw_bytes.decode("utf-8"))
            return _validate_alert_rules_payload(parsed)
        except (OSError, UnicodeDecodeError, ValueError, RecursionError):
            return _default_alert_rules()

    def _load_state(self) -> dict[str, Any]:
        try:
            raw_bytes = _read_regular_file_bytes(self.state_file, max_bytes=256 * 1024)
            parsed = json.loads(raw_bytes.decode("utf-8"))
            if isinstance(parsed, dict):
                entries = parsed.get("entries")
                events = parsed.get("recentEvents")
                return {
                    "entries": entries if isinstance(entries, dict) else {},
                    "recentEvents": [e for e in events if isinstance(e, dict)][:ALERT_RECENT_EVENTS_MAX]
                    if isinstance(events, list)
                    else [],
                }
        except (OSError, UnicodeDecodeError, ValueError, RecursionError):
            pass
        return {"entries": {}, "recentEvents": []}

    def _save_state_locked(self) -> None:
        try:
            _atomic_write_json(self.state_file, self._state, mode=0o600)
        except OSError:
            pass

    def update_rules(self, body: Any) -> dict[str, Any]:
        validated = _validate_alert_rules_payload(body)
        with self._lock:
            self._rules = validated
            _atomic_write_json(self.rules_file, self._rules, mode=0o600)
            return self._status_locked()

    def _classify_with_hysteresis(
        self,
        rule_key: str,
        value: float,
        warn: float,
        critical: float,
        prev_severity: str,
    ) -> str:
        hyst = self._HYSTERESIS.get(rule_key, 0.0)
        if value >= critical:
            return "critical"
        if prev_severity == "critical" and value >= (critical - hyst):
            return "critical"
        if value >= warn:
            return "warning"
        if prev_severity in ("warning", "critical") and value >= (warn - hyst):
            return "warning"
        return "ok"

    def _dispatch_webhook_async(self, url: str, event: dict[str, Any]) -> None:
        if not self._webhook_sem.acquire(blocking=False):
            _dm_log(self.logger, logging.WARNING, "alert_webhook_dropped_busy")
            return

        def _worker() -> None:
            try:
                ok = self.webhook_sender(url, event, self.webhook_timeout_sec)
                if not ok:
                    _dm_log(self.logger, logging.WARNING, "alert_webhook_delivery_failed", rule=event.get("rule"))
            except Exception as exc:
                _dm_log(
                    self.logger,
                    logging.WARNING,
                    "alert_webhook_exception",
                    rule=event.get("rule"),
                    exc_type=type(exc).__name__,
                )
            finally:
                self._webhook_sem.release()

        threading.Thread(target=_worker, name="dm-alert-webhook", daemon=True).start()

    def evaluate(
        self,
        live_snapshot: dict[str, Any] | None,
        drives_snapshot: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        now_wall = float(self.wall_clock())
        now_ms = int(now_wall * 1000)

        with self._lock:
            rules_cfg = copy_snapshot(self._rules)
            entries: dict[str, Any] = self._state.setdefault("entries", {})
            recent_events: list[dict[str, Any]] = self._state.setdefault("recentEvents", [])
            cooldown_sec = int(rules_cfg["cooldownSec"])
            rules = rules_cfg["rules"]

            # Build list of observations: (alert_key, rule_key, target, severity, title, detail, value, threshold)
            observations: list[tuple[str, str, str, str, str, str, Any, Any]] = []
            seen_keys: set[str] = set()

            if isinstance(live_snapshot, dict):
                # 1. System temperature sensors
                st_rule = rules["sensorTemp"]
                if st_rule["enabled"]:
                    for temp in _as_dict(live_snapshot.get("sensors")).get("temperatures") or []:
                        if not isinstance(temp, dict):
                            continue
                        celsius = temp.get("celsius")
                        if not isinstance(celsius, (int, float)) or isinstance(celsius, bool) or not math.isfinite(float(celsius)):
                            continue
                        target = str(temp.get("id") or temp.get("label") or "sensor")
                        label = str(temp.get("label") or target)
                        key = f"sensorTemp:{target}"
                        seen_keys.add(key)
                        prev_sev = str(_as_dict(entries.get(key)).get("severity") or "ok")
                        sev = self._classify_with_hysteresis(
                            "sensorTemp", float(celsius), float(st_rule["warn"]), float(st_rule["critical"]), prev_sev
                        )
                        thresh = st_rule["critical"] if sev == "critical" else st_rule["warn"]
                        observations.append((
                            key,
                            "sensorTemp",
                            label,
                            sev,
                            f"{'严重' if sev == 'critical' else '警告'}：温度传感器 {label} 过高",
                            f"{label} 当前温度 {float(celsius):.1f}°C（阈值 {thresh}°C）",
                            round(float(celsius), 1),
                            thresh,
                        ))

                # 2. /nas/pool0 storage usage
                su_rule = rules["storageUsage"]
                if su_rule["enabled"]:
                    storage = _as_dict(live_snapshot.get("storage"))
                    pct = storage.get("percent")
                    mount = str(storage.get("mount") or "/nas/pool0")
                    if isinstance(pct, (int, float)) and not isinstance(pct, bool) and math.isfinite(float(pct)):
                        key = f"storageUsage:{mount}"
                        seen_keys.add(key)
                        prev_sev = str(_as_dict(entries.get(key)).get("severity") or "ok")
                        sev = self._classify_with_hysteresis(
                            "storageUsage", float(pct), float(su_rule["warn"]), float(su_rule["critical"]), prev_sev
                        )
                        thresh = su_rule["critical"] if sev == "critical" else su_rule["warn"]
                        observations.append((
                            key,
                            "storageUsage",
                            mount,
                            sev,
                            f"{'严重' if sev == 'critical' else '警告'}：存储池 {mount} 空间不足",
                            f"{mount} 已使用 {float(pct):.1f}%（阈值 {thresh}%）",
                            round(float(pct), 1),
                            thresh,
                        ))

            # 3. Drive rules (temperature, bad sectors, SMART health)
            drives_fresh = (
                isinstance(drives_snapshot, dict)
                and bool(drives_snapshot.get("available"))
                and drives_snapshot.get("stale") is not True
            )
            if drives_fresh:
                cached_at_ms = drives_snapshot.get("cachedAtMs")
                raw_ttl_sec = drives_snapshot.get("ttlSec")
                max_age_ms = (
                    float(raw_ttl_sec) * 1000.0
                    if isinstance(raw_ttl_sec, (int, float))
                    and not isinstance(raw_ttl_sec, bool)
                    and math.isfinite(float(raw_ttl_sec))
                    and float(raw_ttl_sec) > 0
                    else 300_000.0
                )
                if (
                    isinstance(cached_at_ms, (int, float))
                    and not isinstance(cached_at_ms, bool)
                    and math.isfinite(float(cached_at_ms))
                    and (now_ms - float(cached_at_ms)) > max_age_ms
                ):
                    drives_fresh = False

            if drives_fresh:
                dt_rule = rules["driveTemp"]
                bs_rule = rules["badSectors"]
                sh_rule = rules["smartHealth"]
                for drv in drives_snapshot.get("items") or []:
                    if (
                        not isinstance(drv, dict)
                        or drv.get("standby")
                        or drv.get("powerState") in ("standby", "unknown")
                        or drv.get("smartAvailable") is False
                    ):
                        continue
                    device = str(drv.get("device") or "")
                    if not device:
                        continue

                    if dt_rule["enabled"]:
                        dtemp = drv.get("temperatureCelsius")
                        if isinstance(dtemp, (int, float)) and not isinstance(dtemp, bool) and math.isfinite(float(dtemp)):
                            key = f"driveTemp:{device}"
                            seen_keys.add(key)
                            prev_sev = str(_as_dict(entries.get(key)).get("severity") or "ok")
                            sev = self._classify_with_hysteresis(
                                "driveTemp", float(dtemp), float(dt_rule["warn"]), float(dt_rule["critical"]), prev_sev
                            )
                            thresh = dt_rule["critical"] if sev == "critical" else dt_rule["warn"]
                            observations.append((
                                key,
                                "driveTemp",
                                device,
                                sev,
                                f"{'严重' if sev == 'critical' else '警告'}：硬盘 {device} 温度过高",
                                f"硬盘 {device} 温度 {float(dtemp):.0f}°C（阈值 {thresh}°C）",
                                round(float(dtemp), 1),
                                thresh,
                            ))

                    if bs_rule["enabled"]:
                        reallocated = drv.get("reallocatedSectors")
                        pending = drv.get("pendingSectors")
                        uncorr = drv.get("offlineUncorrectable")
                        if any(isinstance(v, int) and not isinstance(v, bool) for v in (reallocated, pending, uncorr)):
                            total_bad = sum(
                                int(v) for v in (reallocated, pending, uncorr) if isinstance(v, int) and not isinstance(v, bool) and v > 0
                            )
                            key = f"badSectors:{device}"
                            seen_keys.add(key)
                            prev_sev = str(_as_dict(entries.get(key)).get("severity") or "ok")
                            sev = self._classify_with_hysteresis(
                                "badSectors", float(total_bad), float(bs_rule["warn"]), float(bs_rule["critical"]), prev_sev
                            )
                            thresh = bs_rule["critical"] if sev == "critical" else bs_rule["warn"]
                            observations.append((
                                key,
                                "badSectors",
                                device,
                                sev,
                                f"{'严重' if sev == 'critical' else '警告'}：硬盘 {device} 检测到坏道扇区",
                                f"硬盘 {device} 异常扇区合计 {total_bad}（阈值 {thresh}）",
                                total_bad,
                                thresh,
                            ))

                    if sh_rule["enabled"] and drv.get("smartPassed") is not None:
                        key = f"smartHealth:{device}"
                        seen_keys.add(key)
                        sev = "critical" if drv.get("smartPassed") is False else "ok"
                        observations.append((
                            key,
                            "smartHealth",
                            device,
                            sev,
                            f"严重：硬盘 {device} SMART 健康检测失败",
                            f"硬盘 {device} SMART 整体状态异常，请尽快备份数据并排查硬盘故障",
                            False if sev == "critical" else True,
                            True,
                        ))

            emitted: list[dict[str, Any]] = []
            state_dirty = False
            next_active: dict[str, dict[str, Any]] = {}

            for key, rule_key, target, sev, title, detail, value, threshold in observations:
                prev_entry = _as_dict(entries.get(key))
                prev_sev = str(prev_entry.get("severity") or "ok")
                last_notified = prev_entry.get("lastNotifiedAt")
                last_notified_f = float(last_notified) if isinstance(last_notified, (int, float)) else None

                if sev == "ok":
                    if prev_sev != "ok":
                        entries[key] = {
                            "severity": "ok",
                            "lastNotifiedAt": last_notified_f,
                            "updatedAtMs": now_ms,
                        }
                        state_dirty = True
                    continue

                alert_item = {
                    "key": key,
                    "rule": rule_key,
                    "target": target,
                    "severity": sev,
                    "title": title,
                    "detail": detail,
                    "value": value,
                    "threshold": threshold,
                    "updatedAtMs": now_ms,
                }
                next_active[key] = alert_item

                escalated = self._SEVERITY_RANK[sev] > self._SEVERITY_RANK.get(prev_sev, 0)
                cooldown_elapsed = last_notified_f is None or (now_wall - last_notified_f) >= cooldown_sec
                if escalated or cooldown_elapsed:
                    event = {
                        "id": f"al-{now_ms}-{secrets.token_hex(3)}",
                        "source": "devicemanager",
                        "event": "hardware_alert",
                        "key": key,
                        "rule": rule_key,
                        "target": target,
                        "severity": sev,
                        "title": title,
                        "detail": detail,
                        "value": value,
                        "threshold": threshold,
                        "timestampMs": now_ms,
                    }
                    entries[key] = {
                        "severity": sev,
                        "lastNotifiedAt": now_wall,
                        "updatedAtMs": now_ms,
                    }
                    recent_events.insert(0, event)
                    del recent_events[ALERT_RECENT_EVENTS_MAX:]
                    emitted.append(event)
                    state_dirty = True
                elif prev_sev != sev:
                    entries[key] = {
                        "severity": sev,
                        "lastNotifiedAt": last_notified_f,
                        "updatedAtMs": now_ms,
                    }
                    state_dirty = True

            # Preserve active alerts only for live-snapshot rules when live_snapshot was omitted.
            # Stale/unavailable drive snapshots or standby/unknown drives are never kept as current facts.
            for old_key, old_alert in self._active_alerts.items():
                if old_key not in seen_keys:
                    rk = old_alert.get("rule")
                    if rk in rules and rules[rk].get("enabled"):
                        if rk in ("sensorTemp", "storageUsage") and live_snapshot is None:
                            next_active[old_key] = old_alert

            self._active_alerts = next_active
            if state_dirty:
                self._save_state_locked()

            webhook_cfg = rules_cfg["webhook"]

        # Perform Hub Notification Center & Webhook dispatches outside self._lock
        for event in emitted:
            if self.notifier is not None:
                self.notifier.upsert(
                    f"alert:{event['key']}",
                    title=event["title"],
                    status="failed" if event["severity"] == "critical" else "interrupted",
                    stage=event["severity"],
                    detail=event["detail"],
                    error=event["detail"] if event["severity"] == "critical" else None,
                )
            if webhook_cfg["enabled"] and webhook_cfg["url"]:
                self._dispatch_webhook_async(webhook_cfg["url"], event)

        return emitted

    def _status_locked(self) -> dict[str, Any]:
        active_list = sorted(
            self._active_alerts.values(),
            key=lambda item: (0 if item.get("severity") == "critical" else 1, str(item.get("key") or "")),
        )
        return {
            "rules": copy.deepcopy(self._rules),
            "activeAlerts": copy.deepcopy(active_list),
            "recentEvents": copy.deepcopy(self._state.get("recentEvents") or []),
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            return self._status_locked()

    def summary(self) -> dict[str, Any]:
        with self._lock:
            active_list = sorted(
                self._active_alerts.values(),
                key=lambda item: (0 if item.get("severity") == "critical" else 1, str(item.get("key") or "")),
            )
            crit = sum(1 for a in active_list if a.get("severity") == "critical")
            warn = sum(1 for a in active_list if a.get("severity") == "warning")
            return {
                "activeCount": len(active_list),
                "criticalCount": crit,
                "warningCount": warn,
                "activeAlerts": copy_snapshot(active_list),
            }


class DeviceMonitorBackend:
    """Unified collector, cache manager, history recorder, and UPS coordinator."""

    def __init__(
        self,
        state_dir: Path = Path("/data/plugin/xiaomi-device-manager/state"),
        proc_root: Path = Path("/proc"),
        sys_root: Path = Path("/sys"),
        pool_mount: Path = Path("/nas/pool0"),
        docker_bin: str = "/data/docker/docker",
        smartctl_bin: str = "/usr/sbin/smartctl",
        cmd_runner: Callable[[list[str], float], tuple[int, str, str]] = _default_cmd_runner,
        statvfs_reader: Callable[[Path], tuple[int, int] | None] | None = None,
        clock: Callable[[], float] = _default_boottime,
        wall_clock: Callable[[], float] = time.time,
        boot_id_reader: Callable[[], str | None] | None = None,
        shutdown_executor: Callable[[], None] | None = None,
        drive_ttl_sec: int = 300,
        docker_stats_ttl_sec: int = 10,
        docker_version_ttl_sec: int = 300,
        history_interval_sec: int = 60,
        history_flush_interval_sec: float = 900.0,
        max_history_points: int = 1440,
        logger: logging.Logger | None = None,
        notification_reporter: Any = None,
        webhook_sender: Callable[[str, dict[str, Any], float], bool] | None = None,
    ) -> None:
        self.state_dir = state_dir
        self.logger = logger
        self.ups_pairing = UpsMonitorPairing(state_dir)
        self.proc_root = proc_root
        self.sys_root = sys_root
        self.pool_mount = pool_mount
        self.docker_bin = docker_bin
        self.smartctl_bin = smartctl_bin
        self.cmd_runner = cmd_runner
        self.statvfs_reader = statvfs_reader if statvfs_reader is not None else (
            lambda path: _default_statvfs_reader(path, self.proc_root)
        )
        self.clock = clock
        self.wall_clock = wall_clock
        self.drive_ttl_sec = drive_ttl_sec
        self.docker_stats_ttl_sec = docker_stats_ttl_sec
        self.docker_version_ttl_sec = docker_version_ttl_sec
        self.history_interval_sec = history_interval_sec
        self.history_flush_interval_sec = max(0.0, float(history_flush_interval_sec))
        self.max_history_points = max_history_points
        self.history_file = state_dir / "history.json"

        self._snapshot_lock = threading.Lock()
        self._prev_cpu: tuple[int, int] | None = None
        self._prev_net: tuple[int, int] | None = None
        self._prev_disk: tuple[int, int] | None = None
        self._prev_interfaces: list[str] | None = None
        self._prev_disks: list[str] | None = None
        self._prev_clock: float | None = None
        self._latest_snapshot: dict[str, Any] | None = None

        self._drive_lock = threading.Lock()
        self._drive_probe_lock = threading.Lock()
        self._drive_cache: dict[str, Any] | None = None
        self._drive_cache_clock: float | None = None
        self._drive_refreshing: bool = False
        self._bg_drive_cache: dict[str, Any] | None = None
        self._bg_drive_cache_clock: float | None = None

        self._docker_lock = threading.Lock()
        self._docker_probe_lock = threading.Lock()
        self._docker_collect_lock = threading.Lock()
        self._docker_stats_cache: dict[str, dict[str, str]] = {}
        self._docker_stats_clock: float | None = None
        self._docker_stats_wall_ms: int | None = None
        self._docker_payload_cache: dict[str, Any] | None = None
        self._docker_payload_clock: float | None = None
        self._docker_version_cache: str | None = None
        self._docker_version_clock: float | None = None
        self._docker_refreshing: bool = False

        self._history_lock = threading.Lock()
        self._history_io_lock = threading.Lock()
        self._history: list[dict[str, Any]] = self._load_history()
        self._history_epoch: str = ""
        self._history_seq: int = 0
        self._history_meta: list[tuple[int, tuple[Any, ...]]] = []
        self._history_dirty_gen: int = 0
        self._history_flushed_gen: int = 0
        self._history_last_flush_clock: float = self.clock()
        self._reset_history_meta_locked()

        self.ups = UpsMonitor(
            state_dir=state_dir,
            cmd_runner=cmd_runner,
            clock=clock,
            wall_clock=wall_clock,
            boot_id_reader=boot_id_reader or (
                lambda: _read_text(proc_root / "sys" / "kernel" / "random" / "boot_id")
            ),
            shutdown_executor=shutdown_executor,
            logger=logger,
        )
        self._owns_notifier = notification_reporter is None and _HubNotificationReporter is not None
        self.notifier = (
            notification_reporter
            if notification_reporter is not None
            else (_HubNotificationReporter("devicemanager", "设备管家") if _HubNotificationReporter is not None else None)
        )
        self.smart_tests = SmartSelfTestManager(
            state_dir=state_dir,
            smartctl_bin=smartctl_bin,
            cmd_runner=cmd_runner,
            wall_clock=wall_clock,
            notifier=self.notifier,
            logger=logger,
        )
        self.alerts = HardwareAlertManager(
            state_dir=state_dir,
            wall_clock=wall_clock,
            notifier=self.notifier,
            webhook_sender=webhook_sender,
            logger=logger,
        )

    def close(self) -> None:
        if self._owns_notifier and self.notifier is not None:
            try:
                self.notifier.close(timeout=1.5)
            except Exception:
                pass

    def get_cached_drives(self) -> dict[str, Any] | None:
        now_bt = self.clock()
        with self._drive_lock:
            if (
                self._drive_cache is not None
                and self._drive_cache_clock is not None
                and (now_bt - self._drive_cache_clock) < self.drive_ttl_sec
            ):
                return copy_snapshot(self._drive_cache)
            if (
                self._bg_drive_cache is not None
                and self._bg_drive_cache_clock is not None
                and (now_bt - self._bg_drive_cache_clock) < self.drive_ttl_sec
            ):
                return copy_snapshot(self._bg_drive_cache)
            return None

    def run_diagnostics_tick(self) -> None:
        """Poll active SMART self-tests, evaluate schedules, and run alert rules with strict non-waking drive cache."""
        self.smart_tests.poll_active_tests()
        self.smart_tests.tick_schedule()
        snap = self.get_live_snapshot()
        drives_snap = self.collect_drives(force=False, strict_nocheck=True)
        self.alerts.evaluate(snap, drives_snap)

    def _load_history(self) -> list[dict[str, Any]]:
        if self.max_history_points <= 0:
            return []
        try:
            raw_bytes = _read_regular_file_bytes(self.history_file, max_bytes=4 * 1024 * 1024)
            raw = json.loads(raw_bytes.decode("utf-8"))
            if isinstance(raw, list):
                return [item for item in raw if isinstance(item, dict)][-self.max_history_points :]
        except (OSError, UnicodeDecodeError, ValueError, RecursionError):
            pass
        return []

    def flush_history(self, force: bool = True) -> bool:
        """Persist dirty history points as compact JSON outside `_history_lock`."""
        if not force:
            now_bt = self.clock()
            with self._history_lock:
                if self._history_dirty_gen <= self._history_flushed_gen:
                    return False
                if (
                    self.history_flush_interval_sec > 0
                    and (now_bt - self._history_last_flush_clock) < self.history_flush_interval_sec
                ):
                    return False
        with self._history_io_lock:
            now_bt = self.clock()
            with self._history_lock:
                dirty_gen = self._history_dirty_gen
                if dirty_gen <= self._history_flushed_gen:
                    return False
                if (
                    not force
                    and self.history_flush_interval_sec > 0
                    and (now_bt - self._history_last_flush_clock) < self.history_flush_interval_sec
                ):
                    return False
                snapshot = [dict(item) for item in self._history]
            try:
                _atomic_write_json(self.history_file, snapshot, mode=0o600, compact=True)
            except OSError:
                return False
            with self._history_lock:
                if dirty_gen > self._history_flushed_gen:
                    self._history_flushed_gen = dirty_gen
                self._history_last_flush_clock = now_bt
            return True

    def _reset_history_meta_locked(self) -> None:
        self._history_epoch = secrets.token_hex(6)
        self._history_meta = []
        self._history_seq = 0
        for item in self._history:
            self._history_seq += 1
            self._history_meta.append((self._history_seq, _history_point_fingerprint(item)))

    def _sync_history_meta_locked(self) -> None:
        if len(self._history) != len(self._history_meta):
            self._reset_history_meta_locked()

    def _current_history_cursor_locked(self) -> str:
        return f"{self._history_epoch}:{self._history_seq}"

    def _read_uptime_sec(self) -> int | None:
        raw = _read_text(self.proc_root / "uptime")
        if not raw:
            return None
        try:
            val = float(raw.split()[0])
            return max(0, int(val)) if math.isfinite(val) else None
        except (ValueError, IndexError, OverflowError):
            return None

    def sample_live_snapshot(self) -> dict[str, Any]:
        """Collect one counter reading, update deltas and the shared live snapshot."""
        with self._snapshot_lock:
            now_bt = self.clock()
            now_wall = self.wall_clock()
            now_ms = int(now_wall * 1000)

            load = parse_loadavg(_read_text(self.proc_root / "loadavg"))
            cores = os.cpu_count() or 1
            cur_cpu = parse_cpu_jiffies(_read_text(self.proc_root / "stat"))

            interfaces = list_active_physical_interfaces(self.sys_root)
            cur_net = parse_net_dev_counters(_read_text(self.proc_root / "net" / "dev"), interfaces)

            disks = list_physical_disks(self.sys_root)
            cur_disk = parse_diskstats_counters(_read_text(self.proc_root / "diskstats"), disks)

            dt = (now_bt - self._prev_clock) if self._prev_clock is not None else 0.0
            cpu_pct = compute_cpu_percent(self._prev_cpu, cur_cpu) if dt > 0 else None
            cpu_source = "proc_stat"
            if cpu_pct is None:
                if cur_cpu is not None and self._prev_cpu is None:
                    # First baseline reading taken; if load1 is available provide fallback until next tick
                    if load["load1"] is not None:
                        cpu_pct = round(min(100.0, max(0.0, (float(load["load1"]) / cores) * 100.0)), 1)
                        cpu_source = "load_average_fallback"
                    else:
                        cpu_pct = None
                        cpu_source = "unavailable"
                elif load["load1"] is not None:
                    cpu_pct = round(min(100.0, max(0.0, (float(load["load1"]) / cores) * 100.0)), 1)
                    cpu_source = "load_average_fallback"
                else:
                    cpu_pct = None
                    cpu_source = "unavailable"

            if cur_net is None:
                net_info = {
                    "interfaces": interfaces,
                    "rxBps": None,
                    "txBps": None,
                    "unit": "B/s",
                    "source": "unavailable",
                }
            elif (self._prev_net is not None and dt > 0 and interfaces == self._prev_interfaces
                    and all(now >= before for now, before in zip(cur_net, self._prev_net))):
                net_info = {
                    "interfaces": interfaces,
                    "rxBps": max(0, round((cur_net[0] - self._prev_net[0]) / dt)),
                    "txBps": max(0, round((cur_net[1] - self._prev_net[1]) / dt)),
                    "unit": "B/s",
                    "source": "proc_net_dev",
                }
            else:
                net_info = {
                    "interfaces": interfaces,
                    "rxBps": 0 if interfaces and self._prev_clock is None else None,
                    "txBps": 0 if interfaces and self._prev_clock is None else None,
                    "unit": "B/s",
                    "source": "proc_net_dev" if interfaces else "unavailable",
                }

            if cur_disk is None:
                disk_io = {
                    "devices": disks,
                    "readBps": None,
                    "writeBps": None,
                    "unit": "B/s",
                    "source": "unavailable",
                }
            elif (self._prev_disk is not None and dt > 0 and disks == self._prev_disks
                    and all(now >= before for now, before in zip(cur_disk, self._prev_disk))):
                disk_io = {
                    "devices": disks,
                    "readBps": max(0, round((cur_disk[0] - self._prev_disk[0]) / dt)),
                    "writeBps": max(0, round((cur_disk[1] - self._prev_disk[1]) / dt)),
                    "unit": "B/s",
                    "source": "proc_diskstats",
                }
            else:
                disk_io = {
                    "devices": disks,
                    "readBps": 0 if disks and self._prev_clock is None else None,
                    "writeBps": 0 if disks and self._prev_clock is None else None,
                    "unit": "B/s",
                    "source": "proc_diskstats" if disks else "unavailable",
                }

            if cur_cpu is not None:
                self._prev_cpu = cur_cpu
            self._prev_net = cur_net
            self._prev_disk = cur_disk
            self._prev_interfaces = interfaces
            self._prev_disks = disks
            self._prev_clock = now_bt

            mem_info = parse_meminfo(_read_text(self.proc_root / "meminfo"))
            vfs = self.statvfs_reader(self.pool_mount)
            if vfs is not None and vfs[0] > 0:
                total_b, free_b = vfs
                used_b = max(0, total_b - free_b)
                storage_info = {
                    "mount": str(self.pool_mount).replace("\\", "/"),
                    "percent": round((used_b / total_b) * 100.0, 1),
                    "totalBytes": total_b,
                    "usedBytes": used_b,
                    "freeBytes": free_b,
                    "source": "statvfs",
                }
            else:
                storage_info = {
                    "mount": str(self.pool_mount).replace("\\", "/"),
                    "percent": None,
                    "totalBytes": None,
                    "usedBytes": None,
                    "freeBytes": None,
                    "source": "unavailable",
                }

            sensors = read_sensors(self.sys_root)
            ups_status = self.ups.snapshot()

            snapshot = {
                "ok": True,
                "sampledAtMs": now_ms,
                "updatedAt": datetime.fromtimestamp(now_wall).strftime("%H:%M:%S"),
                "hostname": socket.gethostname(),
                "platform": platform.platform(),
                "kernel": platform.release(),
                "uptimeSec": self._read_uptime_sec(),
                "cpu": {
                    "percent": cpu_pct,
                    "source": cpu_source,
                    "cores": cores,
                    "load": load,
                },
                "memory": mem_info,
                "storage": storage_info,
                "network": net_info,
                "diskIo": disk_io,
                "sensors": sensors,
                "ups": ups_status,
                "alertSummary": self.alerts.summary(),
                "smartTestSummary": self.smart_tests.summary(),
            }
            self._latest_snapshot = snapshot
            return copy_snapshot(snapshot)

    def get_live_snapshot(self, max_age_sec: float = 2.5) -> dict[str, Any]:
        """Return the shared real-time snapshot, refreshing only if stale or absent."""
        with self._snapshot_lock:
            if (
                self._latest_snapshot is not None
                and self._prev_clock is not None
                and (self.clock() - self._prev_clock) <= max_age_sec
            ):
                snap = copy_snapshot(self._latest_snapshot)
                snap["ups"] = self.ups.snapshot()
                snap["alertSummary"] = self.alerts.summary()
                snap["smartTestSummary"] = self.smart_tests.summary()
                return snap
        return self.sample_live_snapshot()

    def record_history_point(self, snapshot: dict[str, Any] | None = None) -> dict[str, Any]:
        """Record a history point reusing the shared snapshot."""
        snap = snapshot or self.get_live_snapshot()
        rx = snap["network"]["rxBps"]
        tx = snap["network"]["txBps"]
        net_total = (rx + tx) if (rx is not None and tx is not None) else None
        r_bps = snap["diskIo"]["readBps"]
        w_bps = snap["diskIo"]["writeBps"]
        disk_total = (r_bps + w_bps) if (r_bps is not None and w_bps is not None) else None

        point = {
            "at": int(snap["sampledAtMs"]),
            "cpuPercent": snap["cpu"]["percent"],
            "memoryPercent": snap["memory"]["percent"],
            "storagePercent": snap["storage"]["percent"],
            "storageUsedBytes": snap["storage"]["usedBytes"],
            "maxTempCelsius": snap["sensors"]["summary"]["maxCelsius"],
            "maxFanRpm": max((fan["rpm"] for fan in snap["sensors"]["fans"]), default=None),
            "networkBps": net_total,
            "diskIoBps": disk_total,
        }
        window_ms = int(self.history_interval_sec * 900)
        force_flush = False
        with self._history_lock:
            self._sync_history_meta_locked()
            if self.max_history_points <= 0:
                self._history.clear()
                self._reset_history_meta_locked()
                self._history_dirty_gen += 1
                force_flush = True
            else:
                last_at: int | None = None
                if self._history:
                    raw_last_at = self._history[-1].get("at", 0)
                    if isinstance(raw_last_at, (int, float)) and not isinstance(raw_last_at, bool) and math.isfinite(float(raw_last_at)):
                        last_at = int(raw_last_at)
                self._history_seq += 1
                fp = _history_point_fingerprint(point)
                if last_at is not None and (point["at"] - last_at) < window_ms:
                    self._history[-1] = point
                    self._history_meta[-1] = (self._history_seq, fp)
                else:
                    self._history.append(point)
                    self._history_meta.append((self._history_seq, fp))
                if len(self._history) > self.max_history_points:
                    del self._history[: -self.max_history_points]
                    del self._history_meta[: -self.max_history_points]
                self._history_dirty_gen += 1
        self.flush_history(force=force_flush)
        return point

    def get_history(self, cursor: str | None = None) -> dict[str, Any]:
        with self._history_lock:
            self._sync_history_meta_locked()
            if cursor is None:
                # Older samples keep their original readings, including unknown byte counts and RPM.
                points = [_normalize_history_point(item) for item in self._history]
                return {
                    "intervalSec": self.history_interval_sec,
                    "maxPoints": self.max_history_points,
                    "cursor": self._current_history_cursor_locked(),
                    "points": points,
                }

            match = HISTORY_CURSOR_RE.fullmatch(cursor)
            if match and match.group(1) == self._history_epoch:
                cursor_seq = int(match.group(2))
                if cursor_seq == 0:
                    if not self._history and self._history_seq == 0:
                        return {
                            "intervalSec": self.history_interval_sec,
                            "maxPoints": self.max_history_points,
                            "cursor": self._current_history_cursor_locked(),
                            "incremental": True,
                            "points": [],
                        }
                else:
                    matched_idx: int | None = None
                    for idx in range(len(self._history_meta) - 1, -1, -1):
                        entry_seq, entry_fp = self._history_meta[idx]
                        if entry_seq == cursor_seq:
                            if _history_point_fingerprint(self._history[idx]) == entry_fp:
                                matched_idx = idx
                            else:
                                self._reset_history_meta_locked()
                            break
                        if entry_seq < cursor_seq:
                            break
                    if matched_idx is not None:
                        points = [_normalize_history_point(item) for item in self._history[matched_idx + 1 :]]
                        return {
                            "intervalSec": self.history_interval_sec,
                            "maxPoints": self.max_history_points,
                            "cursor": self._current_history_cursor_locked(),
                            "incremental": True,
                            "points": points,
                        }

            points = [_normalize_history_point(item) for item in self._history]
            return {
                "intervalSec": self.history_interval_sec,
                "maxPoints": self.max_history_points,
                "cursor": self._current_history_cursor_locked(),
                "incremental": False,
                "points": points,
            }

    _supports_strict_ata_nocheck = staticmethod(_supports_strict_ata_nocheck)

    def _probe_single_drive(
        self,
        name: str,
        blk: dict[str, Any],
        *,
        strict_nocheck: bool = False,
    ) -> dict[str, Any]:
        nocheck_arg = "standby,0,2" if strict_nocheck else "standby,0"
        if strict_nocheck and not self._supports_strict_ata_nocheck(name, blk):
            # Non-ATA transports (e.g. NVMe/USB/unknown) have no smartctl STATUS2
            # non-waking guarantee; skip deep SMART read during unattended background sampling.
            smart: dict[str, Any] = {}
            power_state = "unknown"
            standby = False
            ignore_smart = True
        else:
            s_rc, s_out, _s_err = self.cmd_runner(
                [self.smartctl_bin, "-n", nocheck_arg, "-H", "-A", "-i", "-j", f"/dev/{name}"],
                8.0,
            )
            try:
                smart = json.loads(s_out) if s_out.strip() else {}
            except (json.JSONDecodeError, ValueError, RecursionError):
                smart = {}
            if not isinstance(smart, dict):
                smart = {}

            power_state = _parse_smart_power_state(s_rc, smart)
            standby = power_state == "standby"
            ignore_smart = standby or (strict_nocheck and power_state != "active")
            if not standby and s_rc not in (0, 2) and not smart:
                _dm_log(self.logger, logging.WARNING, "drive_probe_failed", cmd="smartctl", device=name, rc=s_rc)

        raw_cap = _as_dict(smart.get("user_capacity")).get("bytes")
        if raw_cap is None:
            raw_cap = blk.get("size")
        if isinstance(raw_cap, bool):
            cap_bytes: int | None = None
        elif isinstance(raw_cap, int):
            cap_bytes = raw_cap if raw_cap >= 0 else None
        elif isinstance(raw_cap, float):
            cap_bytes = int(raw_cap) if math.isfinite(raw_cap) and raw_cap >= 0 else None
        elif isinstance(raw_cap, str) and raw_cap.isascii() and raw_cap.isdigit():
            cap_bytes = int(raw_cap)
        else:
            cap_bytes = None

        raw_temp = None if ignore_smart else _as_dict(smart.get("temperature")).get("current")
        temp_c: float | None = (
            float(raw_temp)
            if isinstance(raw_temp, (int, float))
            and not isinstance(raw_temp, bool)
            and math.isfinite(float(raw_temp))
            else None
        )
        if temp_c is None and not ignore_smart:
            nvme_temp = _as_dict(smart.get("nvme_smart_health_information_log")).get("temperature")
            if (
                isinstance(nvme_temp, (int, float))
                and not isinstance(nvme_temp, bool)
                and math.isfinite(float(nvme_temp))
            ):
                temp_c = float(nvme_temp)

        raw_passed = None if ignore_smart else _as_dict(smart.get("smart_status")).get("passed")
        smart_passed = raw_passed if type(raw_passed) is bool else None
        smart_avail = bool(not ignore_smart and (smart_passed is not None or temp_c is not None))

        raw_rot = smart.get("rotation_rate")
        rot_rate = raw_rot if type(raw_rot) is int and raw_rot >= 0 else None

        raw_poh = None if ignore_smart else _as_dict(smart.get("power_on_time")).get("hours")
        if isinstance(raw_poh, bool):
            poh_hours: int | None = None
        elif isinstance(raw_poh, int):
            poh_hours = raw_poh if raw_poh >= 0 else None
        elif isinstance(raw_poh, float) and math.isfinite(raw_poh) and raw_poh >= 0:
            poh_hours = int(raw_poh)
        else:
            poh_hours = None

        effective_power_state = (
            "standby"
            if standby
            else (
                "active"
                if (power_state == "active" or (not strict_nocheck and smart_avail))
                else "unknown"
            )
        )
        return {
            "device": f"/dev/{name}",
            "model": str(smart.get("model_name") or blk.get("model") or "").strip() or "未知型号",
            "serial": str(smart.get("serial_number") or blk.get("serial") or "").strip(),
            "capacityBytes": cap_bytes,
            "rotationRate": rot_rate,
            "standby": standby,
            "powerState": effective_power_state,
            "smartAvailable": smart_avail,
            "smartPassed": smart_passed,
            "temperatureCelsius": temp_c,
            "powerOnHours": poh_hours,
            "reallocatedSectors": _extract_ata_attr(smart, 5) if not ignore_smart else None,
            "pendingSectors": _extract_ata_attr(smart, 197) if not ignore_smart else None,
            "offlineUncorrectable": _extract_ata_attr(smart, 198) if not ignore_smart else None,
            "crcErrors": _extract_ata_attr(smart, 199) if not ignore_smart else None,
        }

    def _drive_unavailable_payload(self) -> dict[str, Any]:
        return {
            "available": False,
            "cachedAtMs": None,
            "ttlSec": self.drive_ttl_sec,
            "standbyProtected": True,
            "items": [],
        }

    def _record_drive_failure(
        self,
        payload: dict[str, Any],
        *,
        strict_nocheck: bool = False,
    ) -> dict[str, Any]:
        with self._drive_lock:
            if strict_nocheck:
                if self._bg_drive_cache is not None:
                    self._bg_drive_cache = payload
                    self._bg_drive_cache_clock = None
            elif self._drive_cache is not None:
                self._drive_cache = payload
                self._drive_cache_clock = None
        return payload

    def _refresh_drives(self, force: bool = False, *, strict_nocheck: bool = False) -> dict[str, Any]:
        with self._drive_probe_lock:
            if not force:
                now_bt = self.clock()
                with self._drive_lock:
                    if (
                        self._drive_cache is not None
                        and self._drive_cache_clock is not None
                        and (now_bt - self._drive_cache_clock) < self.drive_ttl_sec
                    ):
                        return self._drive_cache
                    if (
                        strict_nocheck
                        and self._bg_drive_cache is not None
                        and self._bg_drive_cache_clock is not None
                        and (now_bt - self._bg_drive_cache_clock) < self.drive_ttl_sec
                    ):
                        return self._bg_drive_cache

            rc, out, _err = self.cmd_runner(
                ["lsblk", "-b", "-J", "-o", "NAME,TYPE,SIZE,MODEL,SERIAL,ROTA,TRAN"],
                5.0,
            )
            if rc != 0 or not out.strip():
                _dm_log(self.logger, logging.WARNING, "drive_probe_failed", cmd="lsblk", rc=rc)
                return self._record_drive_failure(
                    self._drive_unavailable_payload(),
                    strict_nocheck=strict_nocheck,
                )

            try:
                parsed_lsblk = json.loads(out)
            except (json.JSONDecodeError, ValueError, RecursionError):
                return self._record_drive_failure(
                    self._drive_unavailable_payload(),
                    strict_nocheck=strict_nocheck,
                )
            block_devices = parsed_lsblk.get("blockdevices") if isinstance(parsed_lsblk, dict) else None
            if block_devices is None:
                block_devices = []
            if not isinstance(block_devices, list):
                return self._record_drive_failure(
                    self._drive_unavailable_payload(),
                    strict_nocheck=strict_nocheck,
                )

            disks: list[tuple[str, dict[str, Any]]] = []
            for blk in block_devices:
                if not isinstance(blk, dict):
                    continue
                name = str(blk.get("name") or "")
                if blk.get("type") != "disk" or not PHYSICAL_DISK_RE.fullmatch(name):
                    continue
                disks.append((name, blk))

            if not disks:
                items: list[dict[str, Any]] = []
            elif len(disks) == 1:
                items = [self._probe_single_drive(disks[0][0], disks[0][1], strict_nocheck=strict_nocheck)]
            else:
                max_workers = min(4, len(disks))
                with ThreadPoolExecutor(max_workers=max_workers) as executor:
                    items = list(
                        executor.map(
                            lambda pair: self._probe_single_drive(pair[0], pair[1], strict_nocheck=strict_nocheck),
                            disks,
                        )
                    )

            finish_bt = self.clock()
            cached_at_ms = int(self.wall_clock() * 1000)
            payload = {
                "available": True,
                "cachedAtMs": cached_at_ms,
                "ttlSec": self.drive_ttl_sec,
                "standbyProtected": True,
                "items": items,
            }
            with self._drive_lock:
                if strict_nocheck:
                    self._bg_drive_cache = payload
                    self._bg_drive_cache_clock = finish_bt
                else:
                    self._drive_cache = payload
                    self._drive_cache_clock = finish_bt
            return payload

    def _start_drive_refresh_thread(self) -> None:
        def _worker() -> None:
            try:
                self._refresh_drives(force=False)
            except Exception:
                _dm_log(self.logger, logging.WARNING, "drive_bg_refresh_failed", exc_info=True)
            finally:
                with self._drive_lock:
                    self._drive_refreshing = False

        try:
            threading.Thread(
                target=_worker,
                name="dm-drive-refresh",
                daemon=True,
            ).start()
        except Exception:
            with self._drive_lock:
                self._drive_refreshing = False
            raise

    def collect_drives(
        self,
        force: bool = False,
        *,
        wait_if_stale: bool = False,
        strict_nocheck: bool = False,
    ) -> dict[str, Any]:
        if not force:
            now_bt = self.clock()
            stale_payload: dict[str, Any] | None = None
            start_refresh = False
            with self._drive_lock:
                if self._drive_cache is not None:
                    if (
                        self._drive_cache_clock is not None
                        and (now_bt - self._drive_cache_clock) < self.drive_ttl_sec
                    ):
                        return self._drive_cache
                    if not wait_if_stale and not strict_nocheck:
                        stale_payload = self._drive_cache
                        if not self._drive_refreshing:
                            self._drive_refreshing = True
                            start_refresh = True
                if (
                    strict_nocheck
                    and self._bg_drive_cache is not None
                    and self._bg_drive_cache_clock is not None
                    and (now_bt - self._bg_drive_cache_clock) < self.drive_ttl_sec
                ):
                    return self._bg_drive_cache
            if stale_payload is not None:
                if start_refresh:
                    self._start_drive_refresh_thread()
                return stale_payload

        return self._refresh_drives(force=force, strict_nocheck=strict_nocheck)

    def _get_docker_stats(self) -> tuple[dict[str, dict[str, str]], int | None]:
        now_bt = self.clock()
        with self._docker_lock:
            if (
                self._docker_stats_clock is not None
                and (now_bt - self._docker_stats_clock) < self.docker_stats_ttl_sec
            ):
                return (
                    {k: dict(v) for k, v in self._docker_stats_cache.items()},
                    self._docker_stats_wall_ms,
                )

        with self._docker_probe_lock:
            now_bt = self.clock()
            with self._docker_lock:
                if (
                    self._docker_stats_clock is not None
                    and (now_bt - self._docker_stats_clock) < self.docker_stats_ttl_sec
                ):
                    return (
                        {k: dict(v) for k, v in self._docker_stats_cache.items()},
                        self._docker_stats_wall_ms,
                    )

            rc, out, _err = self.cmd_runner(
                [self.docker_bin, "stats", "--no-stream", "--format", "{{json .}}"],
                8.0,
            )
            stats_map: dict[str, dict[str, str]] = {}
            if rc == 0 and out.strip():
                for line in out.splitlines():
                    try:
                        row = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(row, dict):
                        continue
                    name = str(row.get("Name") or "").strip().lstrip("/")
                    if not name:
                        continue
                    stats_map[name] = {
                        "cpuPercent": str(row.get("CPUPerc") or ""),
                        "memoryPercent": str(row.get("MemPerc") or ""),
                        "memoryUsage": str(row.get("MemUsage") or ""),
                        "networkIo": str(row.get("NetIO") or ""),
                        "blockIo": str(row.get("BlockIO") or ""),
                        "pids": str(row.get("PIDs") or ""),
                    }
            finish_bt = self.clock()
            wall_ms = int(self.wall_clock() * 1000)
            with self._docker_lock:
                self._docker_stats_cache = {k: dict(v) for k, v in stats_map.items()}
                self._docker_stats_clock = finish_bt
                self._docker_stats_wall_ms = wall_ms
            return stats_map, wall_ms

    def _refresh_docker(self, force: bool = False) -> dict[str, Any]:
        with self._docker_collect_lock:
            now_bt = self.clock()
            with self._docker_lock:
                if (
                    not force
                    and self._docker_payload_cache is not None
                    and self._docker_payload_clock is not None
                    and (now_bt - self._docker_payload_clock) < self.docker_stats_ttl_sec
                ):
                    return self._docker_payload_cache
                version_fresh = (
                    not force
                    and self._docker_version_cache is not None
                    and self._docker_version_clock is not None
                    and (now_bt - self._docker_version_clock) < self.docker_version_ttl_sec
                )
                cached_version = self._docker_version_cache if version_fresh else None

            if version_fresh:
                rc, out, _err = self.cmd_runner(
                    [self.docker_bin, "ps", "-a", "--format", "{{json .}}"],
                    5.0,
                )
                ver_rc, ver_out = 0, ""
            else:
                with ThreadPoolExecutor(max_workers=1) as executor:
                    ver_future = executor.submit(
                        self.cmd_runner,
                        [self.docker_bin, "version", "--format", "{{.Server.Version}}"],
                        3.0,
                    )
                    rc, out, _err = self.cmd_runner(
                        [self.docker_bin, "ps", "-a", "--format", "{{json .}}"],
                        5.0,
                    )
                    ver_rc, ver_out, _ = ver_future.result()

            if rc != 0:
                _dm_log(self.logger, logging.WARNING, "docker_probe_failed", cmd="docker_ps", rc=rc)
                error_payload = {
                    "available": False,
                    "cachedAtMs": None,
                    "statsTtlSec": self.docker_stats_ttl_sec,
                    "serviceActive": False,
                    "version": None,
                    "error": "docker unavailable",
                    "counts": {"total": 0, "running": 0, "exited": 0, "other": 0},
                    "containers": [],
                }
                with self._docker_lock:
                    self._docker_version_cache = None
                    self._docker_version_clock = None
                    if self._docker_payload_cache is not None:
                        self._docker_payload_cache = error_payload
                        self._docker_payload_clock = None
                return error_payload

            if version_fresh:
                version = cached_version
            else:
                version = ver_out.strip() if ver_rc == 0 and ver_out.strip() else None
                ver_bt = self.clock()
                with self._docker_lock:
                    if version is not None:
                        self._docker_version_cache = version
                        self._docker_version_clock = ver_bt
                    else:
                        self._docker_version_cache = None
                        self._docker_version_clock = None

            raw_containers: list[dict[str, Any]] = []
            container_aliases: list[list[str]] = []
            counts = {"total": 0, "running": 0, "exited": 0, "other": 0}
            for line in out.splitlines():
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(row, dict):
                    continue
                cnames = [
                    part.strip().lstrip("/")
                    for part in str(row.get("Names") or "").split(",")
                    if part.strip().lstrip("/")
                ]
                name = cnames[0] if cnames else ""
                state = str(row.get("State") or "").strip().lower()
                counts["total"] += 1
                if state == "running":
                    counts["running"] += 1
                elif state == "exited":
                    counts["exited"] += 1
                else:
                    counts["other"] += 1
                container_aliases.append(cnames)
                raw_containers.append(
                    {
                        "id": str(row.get("ID") or ""),
                        "name": name,
                        "image": str(row.get("Image") or ""),
                        "state": state,
                        "status": str(row.get("Status") or ""),
                        "ports": str(row.get("Ports") or ""),
                        "runningFor": str(row.get("RunningFor") or ""),
                        "system": any(n.lower() == "miot_central" for n in cnames),
                        "stats": None,
                    }
                )

            stats_map: dict[str, dict[str, str]] = {}
            cached_ms: int | None = int(self.wall_clock() * 1000)
            if counts["running"] > 0:
                stats_map, cached_ms = self._get_docker_stats()
                for container, cnames in zip(raw_containers, container_aliases):
                    if container["state"] == "running":
                        container["stats"] = next(
                            (stats_map[n] for n in cnames if n in stats_map),
                            None,
                        )

            payload = {
                "available": True,
                "cachedAtMs": cached_ms,
                "statsTtlSec": self.docker_stats_ttl_sec,
                "serviceActive": True,
                "version": version,
                "error": None,
                "counts": counts,
                "containers": raw_containers,
            }
            finish_bt = self.clock()
            with self._docker_lock:
                self._docker_payload_cache = payload
                self._docker_payload_clock = finish_bt
            return payload

    def _start_docker_refresh_thread(self) -> None:
        def _worker() -> None:
            try:
                self._refresh_docker(force=False)
            except Exception:
                _dm_log(self.logger, logging.WARNING, "docker_bg_refresh_failed", exc_info=True)
            finally:
                with self._docker_lock:
                    self._docker_refreshing = False

        try:
            threading.Thread(
                target=_worker,
                name="dm-docker-refresh",
                daemon=True,
            ).start()
        except Exception:
            with self._docker_lock:
                self._docker_refreshing = False
            raise

    def collect_docker(self, force: bool = False, *, wait_if_stale: bool = False) -> dict[str, Any]:
        if not force:
            now_bt = self.clock()
            stale_payload: dict[str, Any] | None = None
            start_refresh = False
            with self._docker_lock:
                if self._docker_payload_cache is not None:
                    if (
                        self._docker_payload_clock is not None
                        and (now_bt - self._docker_payload_clock) < self.docker_stats_ttl_sec
                    ):
                        return self._docker_payload_cache
                    if not wait_if_stale:
                        stale_payload = self._docker_payload_cache
                        if not self._docker_refreshing:
                            self._docker_refreshing = True
                            start_refresh = True
            if stale_payload is not None:
                if start_refresh:
                    self._start_docker_refresh_thread()
                return stale_payload

        return self._refresh_docker(force=force)

    def get_details(
        self,
        history_cursor: str | None = None,
        wait_if_stale: bool = False,
    ) -> dict[str, Any]:
        now_bt = self.clock()
        with self._drive_lock:
            drives_sync = self._drive_cache is None or (
                wait_if_stale
                and (
                    self._drive_cache_clock is None
                    or (now_bt - self._drive_cache_clock) >= self.drive_ttl_sec
                )
            )
        with self._docker_lock:
            docker_sync = self._docker_payload_cache is None or (
                wait_if_stale
                and (
                    self._docker_payload_clock is None
                    or (now_bt - self._docker_payload_clock) >= self.docker_stats_ttl_sec
                )
            )

        if drives_sync and docker_sync:
            with ThreadPoolExecutor(max_workers=1) as executor:
                docker_future = executor.submit(self.collect_docker, wait_if_stale=wait_if_stale)
                drives = self.collect_drives(wait_if_stale=wait_if_stale)
                docker = docker_future.result()
        elif drives_sync:
            docker = self.collect_docker(wait_if_stale=wait_if_stale)
            drives = self.collect_drives(wait_if_stale=wait_if_stale)
        else:
            drives = self.collect_drives(wait_if_stale=wait_if_stale)
            docker = self.collect_docker(wait_if_stale=wait_if_stale)

        return {
            "ok": True,
            "sampledAtMs": int(self.wall_clock() * 1000),
            "drives": drives,
            "docker": docker,
            "history": self.get_history(cursor=history_cursor),
            "smartTests": self.smart_tests.status(),
            "alerts": self.alerts.status(),
        }


HISTORY_CURSOR_RE = re.compile(r"^([0-9a-f]{12}):([0-9]{1,12})$")
_HISTORY_FINGERPRINT_KEYS = (
    "at",
    "cpuPercent",
    "memoryPercent",
    "storagePercent",
    "storageUsedBytes",
    "maxTempCelsius",
    "maxFanRpm",
    "networkBps",
    "diskIoBps",
)


def _normalize_history_point(item: dict[str, Any]) -> dict[str, Any]:
    return {"storageUsedBytes": None, "maxFanRpm": None, **item}


def _history_point_fingerprint(item: dict[str, Any]) -> tuple[Any, ...]:
    return tuple(item.get(key) for key in _HISTORY_FINGERPRINT_KEYS)


def copy_snapshot(obj: dict[str, Any]) -> dict[str, Any]:
    return json.loads(json.dumps(obj))


def parse_plugin_route(raw_path: str) -> tuple[str, str, str | None]:
    """Parse optional `/plugin/<uid>/devicemanager` prefix into (base_prefix, sub_path, route_user)."""
    try:
        parsed = urlparse(raw_path).path
    except ValueError:
        return "", "/", None
    match = re.match(r"^(/plugin/([^/]+)/devicemanager)(/.*)?$", parsed)
    if match:
        base_prefix = match.group(1)
        route_user = match.group(2)
        sub_path = match.group(3) or "/"
        return base_prefix, sub_path, route_user
    return "", parsed or "/", None


def normalize_plugin_route(raw_path: str) -> tuple[str, str]:
    """Strip optional `/plugin/<uid>/devicemanager` prefix and return (base_prefix, sub_path)."""
    base_prefix, sub_path, _ = parse_plugin_route(raw_path)
    return base_prefix, sub_path


class DeviceManagerHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    DEFAULT_MAX_CONCURRENT_REQUESTS = 16
    DEFAULT_REQUEST_TIMEOUT_SEC = 30.0

    def __init__(
        self,
        address: tuple[str, int] | str | Path,
        backend: DeviceMonitorBackend,
        ui_dir: Path,
        dev: bool = False,
        user_id: str | None = None,
        admin_users: set[str] | None = None,
        trusted_proxy: bool | None = None,
        proxy_token: str | None = None,
        cgi_proxy_token: str | None = None,
        socket_group: str | int | None = None,
        require_account_header: bool = False,
        health_only: bool = False,
        max_concurrent_requests: int = DEFAULT_MAX_CONCURRENT_REQUESTS,
        request_timeout_sec: float = DEFAULT_REQUEST_TIMEOUT_SEC,
        slot_acquire_timeout_sec: float = 2.0,
        logger: logging.Logger | None = None,
    ) -> None:
        self.backend = backend
        self.ui_dir = ui_dir
        self.dev = dev
        self.require_account_header = require_account_header
        self.health_only = health_only
        self.logger: logging.Logger | None = (
            None
            if health_only
            else (
                logger
                if logger is not None
                else (
                    getattr(backend, "logger", None)
                    or (_dm_log_utils.configure_service_logger("devicemanager") if _dm_log_utils is not None else None)
                )
            )
        )
        self.proxy_token = proxy_token
        self.cgi_proxy_token = cgi_proxy_token
        self.socket_group = socket_group
        self.max_concurrent_requests = max(1, int(max_concurrent_requests))
        self.request_timeout_sec = max(1.0, float(request_timeout_sec))
        self.slot_acquire_timeout_sec = max(0.05, float(slot_acquire_timeout_sec))
        self._request_slots = threading.BoundedSemaphore(self.max_concurrent_requests)
        self._user_activity_lock = threading.Lock()
        self._last_user_activity_at: float | None = None
        self._bound_unix_socket = False
        self._bound_socket_identity: tuple[int, int] | None = None
        self.static_asset_cache = _dm_http_delivery.StaticAssetCache()
        raw_uid = (user_id or os.environ.get("NAS_USER_ID", "u10001")).strip() or "u10001"
        self.user_id = raw_uid if raw_uid.startswith("u") else f"u{raw_uid}"
        self.uid_num = self.user_id[1:] if self.user_id.startswith("u") else self.user_id
        self.admin_users = _normalize_admin_users(admin_users, self.user_id)
        if not health_only:
            _ensure_private_dir(backend.state_dir)
        self.secret_key = (
            b""
            if health_only
            else self._load_or_create_secret(backend.state_dir / "session.key")
        )
        if isinstance(address, (str, Path)):
            if not hasattr(socket, "AF_UNIX"):
                raise RuntimeError("AF_UNIX sockets are not supported on this platform")
            self.is_unix_socket = True
            self.socket_path: Path | None = Path(address)
            self.address_family = getattr(socket, "AF_UNIX")
            self.trusted_proxy = True if trusted_proxy is None else bool(trusted_proxy)
            bind_addr: Any = str(self.socket_path)
        else:
            self.is_unix_socket = False
            self.socket_path = None
            self.trusted_proxy = (
                (bool(dev) or bool(proxy_token))
                if trusted_proxy is None
                else bool(trusted_proxy)
            )
            bind_addr = address
        super().__init__(bind_addr, DeviceManagerRequestHandler)

    def server_bind(self) -> None:
        if self.is_unix_socket and self.socket_path is not None:
            gid = resolve_socket_gid(self.socket_group)
            prepare_unix_socket_path(self.socket_path, socket_group=self.socket_group)
            is_private_socket = isinstance(self.socket_group, str) and not self.socket_group.strip()
            sock_mode = 0o600 if is_private_socket else 0o660
            old_umask = os.umask(0o177)
            try:
                socketserver.TCPServer.server_bind(self)
                self._bound_unix_socket = True
                try:
                    st_bound = os.lstat(self.socket_path)
                    self._bound_socket_identity = (int(st_bound.st_dev), int(st_bound.st_ino))
                except OSError:
                    self._bound_socket_identity = None
            finally:
                os.umask(old_umask)
            if gid is not None and hasattr(os, "chown"):
                os.chown(self.socket_path, -1, gid)
            try:
                os.chmod(self.socket_path, sock_mode)
            except OSError:
                pass
            self.server_name = "localhost"
            self.server_port = 0
        else:
            super().server_bind()

    def record_user_activity(self, timestamp: float | None = None) -> None:
        if self.health_only:
            return
        ts = float(time.time() if timestamp is None else timestamp)
        with self._user_activity_lock:
            self._last_user_activity_at = ts

    @property
    def last_user_activity_at(self) -> float | None:
        with self._user_activity_lock:
            return self._last_user_activity_at

    def update_readiness(self) -> tuple[bool, str]:
        try:
            if self.backend.ups.has_active_shutdown_countdown():
                return True, "UPS 断电自动关机倒计时进行中"
        except Exception:
            return True, "设备管家状态检查异常，暂推迟更新"
        return False, ""

    def get_request(self) -> tuple[Any, tuple[str, int]]:
        sock, addr = super().get_request()
        if not isinstance(addr, tuple) or len(addr) < 2:
            addr = ("unix", 0)
        return sock, addr

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._request_slots.acquire(timeout=self.slot_acquire_timeout_sec):
            _reject_overloaded_http_request(self, request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._request_slots.release()
            self.shutdown_request(request)
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            try:
                request.settimeout(self.request_timeout_sec)
            except OSError:
                pass
            super().process_request_thread(request, client_address)
        finally:
            self._request_slots.release()

    def serve_forever(self, poll_interval: float = 0.5) -> None:
        if not self.health_only:
            _dm_log(
                self.logger,
                logging.INFO,
                "service_started",
                plugin="devicemanager",
                version=PLUGIN_VERSION,
                unix_socket=self.is_unix_socket,
                persist=True,
            )
        try:
            super().serve_forever(poll_interval=poll_interval)
        finally:
            if not self.health_only:
                _dm_log(
                    self.logger,
                    logging.INFO,
                    "service_stopped",
                    plugin="devicemanager",
                    version=PLUGIN_VERSION,
                    persist=True,
                )

    def server_close(self) -> None:
        super().server_close()
        if self.socket_path is not None and self._bound_unix_socket:
            try:
                st = os.lstat(self.socket_path)
                if stat.S_ISSOCK(st.st_mode) and (
                    self._bound_socket_identity is None
                    or (int(st.st_dev), int(st.st_ino)) == self._bound_socket_identity
                ):
                    self.socket_path.unlink()
            except OSError:
                pass

    @staticmethod
    def _load_or_create_secret(key_file: Path) -> bytes:
        if key_file.exists() or key_file.is_symlink():
            raw = _read_regular_file_bytes(key_file, max_bytes=4096)
            if len(raw) < 32:
                raise OSError(f"Corrupted session key file: {key_file}")
            return hmac.new(raw, b"xiaomi-device-manager:session:v1", hashlib.sha256).digest()
        secret = secrets.token_bytes(32)
        _atomic_write_bytes(key_file, secret, mode=0o600)
        return hmac.new(secret, b"xiaomi-device-manager:session:v1", hashlib.sha256).digest()


class DeviceManagerUnixHTTPServer(DeviceManagerHTTPServer):
    """Permission-isolated Unix domain socket HTTP server for Nginx reverse proxy."""

    def __init__(
        self,
        socket_path: str | Path,
        backend: DeviceMonitorBackend,
        ui_dir: Path,
        dev: bool = False,
        user_id: str | None = None,
        admin_users: set[str] | None = None,
        proxy_token: str | None = None,
        cgi_proxy_token: str | None = None,
        socket_group: str | int | None = None,
        require_account_header: bool = False,
        logger: logging.Logger | None = None,
    ) -> None:
        super().__init__(
            Path(socket_path),
            backend=backend,
            ui_dir=ui_dir,
            dev=dev,
            user_id=user_id,
            admin_users=admin_users,
            trusted_proxy=True,
            proxy_token=proxy_token,
            cgi_proxy_token=cgi_proxy_token,
            socket_group=socket_group,
            require_account_header=require_account_header,
            logger=logger,
        )


class DeviceManagerRequestHandler(BaseHTTPRequestHandler):
    server_version = "XiaomiDeviceManager/1.0"

    @property
    def dm_server(self) -> DeviceManagerHTTPServer:
        return self.server  # type: ignore[return-value]

    def address_string(self) -> str:
        if isinstance(self.client_address, tuple) and self.client_address:
            return str(self.client_address[0])
        return "unix"

    def log_message(self, format_str: str, *args: Any) -> None:
        return

    def _send_bytes(
        self,
        status: int,
        payload: bytes,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
        *,
        precompressed_gzip: bytes | None = None,
    ) -> None:
        safe_content_type = _validate_http_header_part(content_type, label="Content-Type")
        body_bytes, effective_extra = _dm_http_delivery.negotiate_payload_delivery(
            int(status),
            payload,
            safe_content_type,
            extra_headers,
            _dm_http_delivery.handler_header_values(self, "Accept-Encoding"),
            precompressed_gzip=precompressed_gzip,
        )
        safe_extra = [
            (
                _validate_http_header_part(k, label="header name"),
                _validate_http_header_part(v, label="header value"),
            )
            for k, v in effective_extra.items()
        ]
        has_cache_control = any(k.lower() == "cache-control" for k, _ in safe_extra)
        status_int = int(status)
        bodyless_status = status_int in (204, 304)
        is_head = getattr(self, "command", "GET") == "HEAD"
        self.send_response(status)
        self.send_header("Content-Type", safe_content_type)
        if not bodyless_status:
            self.send_header("Content-Length", str(len(body_bytes)))
        if not has_cache_control:
            self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        connect_src = "'self'"
        if safe_content_type.startswith("text/html") and self._current_channel() == "app_proxy":
            pairing = self.dm_server.backend.ups_pairing.status()
            if pairing["paired"]:
                connect_src += " " + pairing["origin"]
        self.send_header(
            "Content-Security-Policy",
            f"default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; connect-src {connect_src}; base-uri 'none'; form-action 'self'",
        )
        for k, v in safe_extra:
            self.send_header(k, v)
        try:
            self.end_headers()
            if not bodyless_status and not is_head:
                self.wfile.write(body_bytes)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True

    def _logger(self) -> logging.Logger | None:
        return getattr(getattr(self, "server", None), "logger", None)

    def _send_json(
        self,
        status: int,
        payload: dict[str, Any],
        extra_headers: dict[str, str] | None = None,
        *,
        _skip_error_log: bool = False,
    ) -> None:
        if not _skip_error_log and int(status) >= 400 and isinstance(payload, dict):
            _dm_log(
                self._logger(),
                logging.ERROR if int(status) >= 500 else logging.WARNING,
                "http_api_error",
                method=getattr(self, "command", "UNKNOWN"),
                path=_dm_safe_route_path(getattr(self, "path", "/")),
                status=int(status),
                error_code=payload.get("errorCode"),
            )
        body = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8", extra_headers)

    def _sign(self, text: str) -> str:
        return hmac.new(self.dm_server.secret_key, text.encode("ascii"), hashlib.sha256).hexdigest()

    def _current_channel(self) -> str:
        if getattr(self.dm_server, "dev", False):
            return "dev"
        if (
            self.headers.get("X-Xiaomi-Authenticated-User") is not None
            and self.headers.get("X-Xiaomi-LAN-Proxy-Token") is not None
            and self._has_valid_cgi_proxy_token()
        ):
            return "lan_panel"
        return "app_proxy" if self._is_trusted_proxy() else "lan_direct"

    def _issue_session(self) -> tuple[str, str]:
        expires = int(time.time()) + SESSION_TTL_SECONDS
        channel = self._current_channel()
        body = f"{expires}.{self.dm_server.user_id}.{channel}.{secrets.token_urlsafe(24)}"
        token = f"{body}.{self._sign(body)}"
        csrf = self._sign(f"csrf:{token}")
        return token, csrf

    def _extract_token(self) -> str | None:
        hdr = self.headers.get("X-DeviceManager-Session", "").strip()
        if hdr:
            return hdr
        return _extract_cookie_value(self.headers.get("Cookie", ""), COOKIE_NAME)

    def _is_matching_route_user(self) -> bool:
        _, _, route_user = parse_plugin_route(getattr(self, "path", "/"))
        if route_user is not None and route_user not in {
            self.dm_server.user_id,
            self.dm_server.uid_num,
        }:
            return False
        return _account_in_admin_users(self.dm_server.user_id, self.dm_server.admin_users)

    def _has_valid_proxy_token(self) -> bool:
        if not self.dm_server.trusted_proxy:
            return False
        if not self.dm_server.proxy_token:
            return False
        native_vals = self._header_values("X-Xiaomi-Proxy-Token")
        if len(native_vals) != 1:
            return False
        provided = native_vals[0].strip()
        return bool(provided) and secrets.compare_digest(
            provided.encode("utf-8"),
            str(self.dm_server.proxy_token).encode("utf-8"),
        )

    def _has_valid_cgi_proxy_token(self) -> bool:
        if not self.dm_server.trusted_proxy:
            return False
        expected = self.dm_server.cgi_proxy_token or self.dm_server.proxy_token
        if not expected:
            return False
        native_vals = self._header_values("X-Xiaomi-Proxy-Token")
        lan_vals = self._header_values("X-Xiaomi-LAN-Proxy-Token")
        if len(native_vals) > 1 or len(lan_vals) > 1:
            return False
        if native_vals and lan_vals:
            return False
        provided = ((native_vals[0] if native_vals else "") or (lan_vals[0] if lan_vals else "")).strip()
        return bool(provided) and secrets.compare_digest(
            provided.encode("utf-8"),
            str(expected).encode("utf-8"),
        )

    def _is_trusted_proxy(self) -> bool:
        if not self.dm_server.trusted_proxy:
            return False
        if self.headers.get("X-Xiaomi-Authenticated-User") is not None:
            return self._has_valid_cgi_proxy_token()
        if self.headers.get("X-Xiaomi-LAN-Proxy-Token") is not None:
            return False
        if self.dm_server.proxy_token:
            return self._has_valid_proxy_token()
        return True

    def _has_valid_mtls_headers(self) -> bool:
        verify_hdr = (self.headers.get("X-Xiaomi-Client-Verify") or "").strip()
        dn_hdr = (self.headers.get("X-Xiaomi-Client-DN") or "").strip()
        if verify_hdr.upper() != "SUCCESS" or not dn_hdr:
            return False
        return is_authorized_admin_dn(
            dn_hdr,
            self.dm_server.user_id,
            self.dm_server.admin_users,
        )

    def _verify_session(self) -> dict[str, Any] | None:
        if getattr(getattr(self, "server", None), "health_only", False):
            return None
        if not self._is_matching_route_user():
            return None
        if not self.dm_server.dev and not self._is_trusted_proxy():
            return None
        token = self._extract_token()
        if not token or len(token) > 320 or not token.isascii():
            return None
        try:
            body, sig = token.rsplit(".", 1)
            parts = body.split(".")
            if len(parts) != 4:
                return None
            expires_str, token_user, channel, _nonce = parts
            expires = int(expires_str)
        except (ValueError, TypeError):
            return None
        if token_user != self.dm_server.user_id:
            return None
        if expires < int(time.time()):
            return None
        if not secrets.compare_digest(self._sign(body).encode("utf-8"), sig.encode("utf-8")):
            return None
        if channel != self._current_channel():
            return None
        return {
            "token": token,
            "channel": channel,
            "csrf": self._sign(f"csrf:{token}"),
            "expires": expires,
        }

    def _has_mtls_attempt_headers(self) -> bool:
        raw_verify = self.headers.get("X-Xiaomi-Client-Verify")
        verify_val = (raw_verify or "").strip().upper()
        raw_dn = self.headers.get("X-Xiaomi-Client-DN")
        return (raw_verify is not None and verify_val not in ("", "NONE")) or (raw_dn is not None)

    def _is_trusted_client(self) -> bool:
        if not self._is_matching_route_user():
            return False
        if self.dm_server.dev:
            return True
        if not self.dm_server.trusted_proxy:
            return False
        role_hdr = (self.headers.get("X-Xiaomi-Client-Role") or "").strip().lower()
        if role_hdr and role_hdr not in {"admin", "owner", "root"}:
            return False
        raw_account = self.headers.get("X-Xiaomi-Authenticated-User")
        has_mtls_hdrs = self._has_mtls_attempt_headers()
        if raw_account is not None:
            if not self._has_valid_cgi_proxy_token():
                return False
            account = raw_account.strip()
            if not account or not _account_in_admin_users(account, self.dm_server.admin_users):
                return False
            if has_mtls_hdrs:
                return self._has_valid_mtls_headers()
            return True
        if not self._is_trusted_proxy():
            return False
        if self.headers.get("X-Xiaomi-LAN-Proxy-Token") is not None:
            return False
        if self.headers.get("X-Xiaomi-Proxy-Token") is not None and not self._has_valid_proxy_token():
            return False
        return self._has_valid_mtls_headers()

    def _has_conflicting_client_identity(self) -> bool:
        if not self._is_matching_route_user():
            return True
        if self.dm_server.dev:
            return False
        has_proxy_hdr = (
            self.headers.get("X-Xiaomi-Proxy-Token") is not None
            or self.headers.get("X-Xiaomi-LAN-Proxy-Token") is not None
        )
        has_account_hdr = self.headers.get("X-Xiaomi-Authenticated-User") is not None
        has_role_hdr = self.headers.get("X-Xiaomi-Client-Role") is not None
        has_mtls_hdrs = self._has_mtls_attempt_headers()
        if not self._is_trusted_proxy():
            return has_proxy_hdr or has_account_hdr or has_role_hdr or has_mtls_hdrs
        if has_proxy_hdr or has_account_hdr or has_role_hdr or has_mtls_hdrs:
            return not self._is_trusted_client()
        return False

    def _header_values(self, name: str) -> list[str]:
        return ZeroTrustPluginRequestHandler._header_values(self, name)

    def _drain_small_request_body(self, max_bytes: int = 65536) -> None:
        try:
            if self._header_values("Transfer-Encoding"):
                self.close_connection = True
                return
            cl_values = self._header_values("Content-Length")
            if len(cl_values) > 1:
                self.close_connection = True
                return
            if not cl_values:
                return
            raw_cl = cl_values[0].strip()
            if not raw_cl or not raw_cl.isascii() or not raw_cl.isdigit():
                self.close_connection = True
                return
            length = int(raw_cl)
            if length == 0:
                return
            if length > max_bytes:
                self.close_connection = True
                return
            drained = _read_stream_with_deadline(
                self.rfile,
                getattr(self, "connection", None),
                length,
                timeout_sec=0.5,
            )
            if len(drained) != length:
                self.close_connection = True
        except Exception:
            self.close_connection = True

    def _read_exact_body(self, length: int, *, timeout_sec: float = 5.0) -> bytes:
        try:
            raw = _read_stream_with_deadline(
                self.rfile,
                getattr(self, "connection", None),
                length,
                timeout_sec=timeout_sec,
            )
        except (OSError, TimeoutError) as exc:
            self.close_connection = True
            raise ValueError("Failed to read complete request body") from exc
        if len(raw) != length:
            self.close_connection = True
            raise ValueError("Incomplete request body")
        return raw

    def _check_same_origin_headers(self) -> bool:
        origin_vals = self._header_values("Origin")
        host_vals = self._header_values("Host")
        sec_site = self.headers.get("Sec-Fetch-Site", "")
        if len(origin_vals) > 1 or len(host_vals) > 1:
            return False
        raw_origin = origin_vals[0] if origin_vals else ""
        raw_host = host_vals[0] if host_vals else ""
        if any(
            ord(ch) < 32 or ord(ch) == 127
            for val in (raw_origin, raw_host, sec_site)
            for ch in val
        ):
            return False
        origin = raw_origin.strip()
        host = raw_host.strip()
        sec = sec_site.strip().lower()
        allow_app_host_origin = (
            getattr(self, "server", None) is not None and self._current_channel() == "app_proxy"
        )

        if not allow_app_host_origin:
            if sec and sec not in ("same-origin", "none"):
                return False
            if origin:
                if origin.lower() == "null":
                    return False
                try:
                    parsed_origin = urlparse(origin)
                except ValueError:
                    return False
                if parsed_origin.scheme.lower() not in ("http", "https") or not parsed_origin.netloc:
                    return False
                if not host or parsed_origin.netloc.lower() != host.lower():
                    return False
            return True

        if origin and origin.lower() != "null":
            try:
                parsed_origin = urlparse(origin)
            except ValueError:
                return False
            scheme = (parsed_origin.scheme or "").lower()
            if scheme in ("http", "https"):
                if sec and sec not in ("same-origin", "none"):
                    return False
                if not parsed_origin.netloc or not host or parsed_origin.netloc.lower() != host.lower():
                    return False
                return True
            if not re.fullmatch(r"^[A-Za-z][A-Za-z0-9+.-]*$", scheme) or not origin.lower().startswith(f"{scheme}://"):
                return False
            return (not sec) or (sec in ("same-origin", "none", "cross-site"))

        return (not sec) or (sec in ("same-origin", "none", "cross-site"))

    def _require_auth(self, mutate: bool = False) -> dict[str, Any] | None:
        if getattr(getattr(self, "server", None), "health_only", False):
            if mutate:
                self._drain_small_request_body()
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "errorCode": "HEALTH_PORT_ISOLATED", "error": "探活监听端口不提供管理接口"},
            )
            return None
        if self._has_conflicting_client_identity():
            if mutate:
                self._drain_small_request_body()
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "error": "当前账号无设备管家管理权限"},
            )
            return None
        sess = self._verify_session()
        if sess is None:
            if mutate:
                self._drain_small_request_body()
            self._send_json(
                HTTPStatus.UNAUTHORIZED,
                {"ok": False, "error": "未授权访问，请从小米智能存储客户端打开设备管家"},
            )
            return None
        if mutate:
            if not self._check_same_origin_headers():
                self._drain_small_request_body()
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"ok": False, "errorCode": "CROSS_ORIGIN_DENIED", "error": "拒绝跨源状态变更请求"},
                )
                return None
            csrf_hdr = self.headers.get("X-CSRF-Token", "").strip()
            if not csrf_hdr or not secrets.compare_digest(
                str(sess["csrf"]).encode("utf-8"),
                csrf_hdr.encode("utf-8"),
            ):
                self._drain_small_request_body()
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"ok": False, "error": "安全令牌无效，请刷新页面后重试"},
                )
                return None
        self.dm_server.record_user_activity()
        return sess

    def _resolve_static(self, rel_path: str) -> Path | None:
        rel_clean = unquote(rel_path).lstrip("/")
        if "\x00" in rel_clean:
            return None
        try:
            ui_root = self.dm_server.ui_dir.resolve()
            candidate = (self.dm_server.ui_dir / rel_clean).resolve()
            candidate.relative_to(ui_root)
        except (ValueError, OSError):
            return None
        if os.path.normcase(str(candidate)) == os.path.normcase(
            str((self.dm_server.ui_dir / "index.html").resolve())
        ):
            return None
        return candidate if candidate.is_file() else None

    def _serve_index(self, base_prefix: str) -> None:
        if self._has_conflicting_client_identity():
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "error": "当前账号无设备管家管理权限"},
            )
            return
        sess = self._verify_session()
        new_token: str | None = None
        if sess is None and self._is_trusted_client():
            new_token, csrf = self._issue_session()
            sess = {"token": new_token, "csrf": csrf}
        if sess is None:
            self._send_json(
                HTTPStatus.UNAUTHORIZED,
                {"ok": False, "error": "请从已授权的小米客户端入口打开设备管家"},
            )
            return

        index_file = self.dm_server.ui_dir / "index.html"
        if not index_file.is_file():
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "UI index not found"})
            return

        html = index_file.read_text(encoding="utf-8")
        html = html.replace("__CSRF_TOKEN__", str(sess["csrf"])).replace(
            "__SESSION_TOKEN__", str(sess["token"])
        )
        if not self._has_valid_cgi_proxy_token():
            html = html.replace("__COMMUNITY_BASE_PATH__", base_prefix)
            html = html.replace("__PLUGIN_MARKET_PATH__", f"/plugin/{self.dm_server.uid_num}/pluginhub/")
        headers: dict[str, str] = {}
        if new_token:
            cookie_path = (base_prefix + "/") if base_prefix else "/"
            secure_flag = "" if self.dm_server.dev else "; Secure"
            headers["Set-Cookie"] = (
                f"{COOKIE_NAME}={new_token}; Path={cookie_path}; HttpOnly; SameSite=Strict{secure_flag}; Max-Age={SESSION_TTL_SECONDS}"
            )
        self.dm_server.record_user_activity()
        self._send_bytes(HTTPStatus.OK, html.encode("utf-8"), "text/html; charset=utf-8", headers)

    def do_GET(self) -> None:
        if any(ord(c) < 32 or ord(c) == 127 for c in self.path):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "errorCode": "INVALID_URL", "error": "请求路径格式无效"},
            )
            return
        try:
            parsed_raw = urlparse(self.path)
        except ValueError:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "errorCode": "INVALID_URL", "error": "请求路径格式无效"},
            )
            return
        try:
            base_prefix, sub_path = normalize_plugin_route(self.path)
            if sub_path == "/healthz":
                if getattr(getattr(self, "server", None), "health_only", False):
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "service": "xiaomi-device-manager",
                            "version": PLUGIN_VERSION,
                        },
                    )
                    return
                defer, reason = self.dm_server.update_readiness()
                last_act = self.dm_server.last_user_activity_at
                payload: dict[str, Any] = {
                    "ok": True,
                    "service": "xiaomi-device-manager",
                    "version": PLUGIN_VERSION,
                    "deferUpdate": defer,
                    "lastUserActivityAt": int(last_act) if last_act is not None else None,
                }
                if defer and reason:
                    payload["deferReason"] = reason
                self._send_json(HTTPStatus.OK, payload)
                return
            if getattr(getattr(self, "server", None), "health_only", False):
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"ok": False, "errorCode": "HEALTH_PORT_ISOLATED", "error": "探活监听端口仅开放 /healthz"},
                )
                return
            if base_prefix and parsed_raw.path == base_prefix:
                if self._has_conflicting_client_identity():
                    self._send_json(
                        HTTPStatus.FORBIDDEN,
                        {"ok": False, "error": "当前账号无设备管家管理权限"},
                    )
                    return
                safe_query = "".join(c for c in parsed_raw.query if ord(c) >= 32 and ord(c) != 127)
                redirect_target = f"{base_prefix}/" + (f"?{safe_query}" if safe_query else "")
                self._send_bytes(
                    HTTPStatus.FOUND,
                    b"",
                    "text/plain; charset=utf-8",
                    {"Location": redirect_target},
                )
                return
            if sub_path in ("/", "/index.html"):
                self._serve_index(base_prefix)
                return
            if self.path == "/internal/ups-monitor/sample" and self.dm_server.is_unix_socket:
                keys = self._header_values("X-UPS-Monitor-Key")
                if len(keys) != 1 or not self.dm_server.backend.ups_pairing.accepts_ticket(keys[0]):
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "errorCode": "UPS_TICKET_INVALID"})
                    return
                self._send_json(HTTPStatus.OK, self.dm_server.backend.ups.watch(None))
                return
            if sub_path in ("/api/ups/pairing", "/api/ups/monitor-ticket"):
                session = self._require_auth()
                if not session:
                    return
                if sub_path == "/api/ups/pairing" and session["channel"] == "lan_panel":
                    self._send_json(HTTPStatus.OK, self.dm_server.backend.ups_pairing.status())
                    return
                if sub_path == "/api/ups/monitor-ticket" and session["channel"] == "app_proxy":
                    ids = parse_qs(parsed_raw.query, keep_blank_values=True).get("clientId", [])
                    ticket = self.dm_server.backend.ups_pairing.issue_ticket(ids[0]) if len(ids) == 1 else None
                    if ticket:
                        self._send_json(HTTPStatus.OK, ticket)
                        return
                    self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "errorCode": "UPS_MONITOR_NOT_PAIRED"})
                    return
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "当前入口不支持此操作"})
                return
            if sub_path == "/api/live":
                if not self._require_auth(mutate=False):
                    return
                self._send_json(HTTPStatus.OK, self.dm_server.backend.get_live_snapshot())
                return
            if sub_path == "/api/ups/watch":
                if not self._require_auth(mutate=False):
                    return
                modes = parse_qs(parsed_raw.query, keep_blank_values=True).get("mode", [])
                if modes and (len(modes) != 1 or modes[0] not in (*UPS_SUPPLY_MODES, "UNKNOWN")):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "无效的供电模式"})
                    return
                self._send_json(HTTPStatus.OK, self.dm_server.backend.ups.watch(modes[0] if modes else None))
                return
            if sub_path == "/api/details":
                if not self._require_auth(mutate=False):
                    return
                query_params = parse_qs(parsed_raw.query, keep_blank_values=True)
                cursor_values = query_params.get("historyCursor", [])
                history_cursor: str | None = None
                if cursor_values:
                    raw_cursor = cursor_values[0] if len(cursor_values) == 1 else ""
                    if len(cursor_values) != 1 or not HISTORY_CURSOR_RE.fullmatch(raw_cursor):
                        self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "无效的 historyCursor 参数"})
                        return
                    history_cursor = raw_cursor
                refresh_values = query_params.get("refresh", [])
                wait_if_stale = False
                if refresh_values:
                    if len(refresh_values) != 1 or refresh_values[0] not in ("0", "1"):
                        self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "无效的 refresh 参数"})
                        return
                    wait_if_stale = refresh_values[0] == "1"
                get_details_kwargs: dict[str, Any] = {}
                if history_cursor is not None:
                    get_details_kwargs["history_cursor"] = history_cursor
                if wait_if_stale:
                    get_details_kwargs["wait_if_stale"] = True
                details = self.dm_server.backend.get_details(**get_details_kwargs)
                self._send_json(HTTPStatus.OK, details)
                return
            if sub_path.startswith("/api/"):
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
                return

            static_file = self._resolve_static(sub_path)
            if static_file is None or not _dm_http_delivery.send_static_file(self, static_file):
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
                return
        except Exception:
            _dm_log(
                self._logger(),
                logging.ERROR,
                "http_unhandled_exception",
                method=getattr(self, "command", "GET"),
                path=_dm_safe_route_path(getattr(self, "path", "/")),
                exc_info=True,
            )
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"ok": False, "errorCode": "INTERNAL_ERROR", "error": "内部服务处理异常，请稍后重试"},
                _skip_error_log=True,
            )

    def do_HEAD(self) -> None:
        if any(ord(c) < 32 or ord(c) == 127 for c in self.path):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "errorCode": "INVALID_URL", "error": "请求路径格式无效"},
            )
            return
        try:
            urlparse(self.path)
        except ValueError:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "errorCode": "INVALID_URL", "error": "请求路径格式无效"},
            )
            return
        if getattr(getattr(self, "server", None), "health_only", False):
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "errorCode": "HEALTH_PORT_ISOLATED", "error": "探活监听端口仅开放 /healthz"},
            )
            return
        _, sub_path = normalize_plugin_route(self.path)
        if sub_path in ("/", "/index.html", "/healthz") or sub_path.startswith(("/api/", "/internal/")):
            self.send_error(HTTPStatus.METHOD_NOT_ALLOWED)
            return
        static_file = self._resolve_static(sub_path)
        if static_file is None or not _dm_http_delivery.send_static_file(self, static_file):
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})

    def do_POST(self) -> None:
        if any(ord(c) < 32 or ord(c) == 127 for c in self.path):
            self._drain_small_request_body()
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "errorCode": "INVALID_URL", "error": "请求路径格式无效"},
            )
            return
        try:
            urlparse(self.path)
        except ValueError:
            self._drain_small_request_body()
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "errorCode": "INVALID_URL", "error": "请求路径格式无效"},
            )
            return
        try:
            if getattr(getattr(self, "server", None), "health_only", False):
                self._drain_small_request_body()
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"ok": False, "errorCode": "HEALTH_PORT_ISOLATED", "error": "探活监听端口仅开放 GET /healthz"},
                )
                return
            _base_prefix, sub_path = normalize_plugin_route(self.path)
            if sub_path not in (
                "/api/ups/policy",
                "/api/ups/pairing",
                "/api/smart/test",
                "/api/smart/schedule",
                "/api/alerts/rules",
            ):
                self._drain_small_request_body()
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
                return
            sess = self._require_auth(mutate=True)
            if not sess:
                return
            if sub_path == "/api/ups/pairing" and sess["channel"] != "lan_panel":
                self._drain_small_request_body()
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "请通过局域网管理面板修改配对"})
                return
            try:
                if self._header_values("Transfer-Encoding"):
                    self.close_connection = True
                    raise ValueError("Transfer-Encoding is not supported")
                cl_values = self._header_values("Content-Length")
                if len(cl_values) > 1:
                    self.close_connection = True
                    raise ValueError("Duplicate Content-Length header")
                raw_cl = cl_values[0].strip() if cl_values else "0"
                if not raw_cl or not raw_cl.isascii() or not raw_cl.isdigit():
                    self.close_connection = True
                    raise ValueError("Invalid request body length")
                length = int(raw_cl)
                max_body_bytes = 8192 if sub_path in ("/api/smart/schedule", "/api/alerts/rules") else 2048
                if length <= 0 or length > max_body_bytes:
                    if length > 0:
                        self._drain_small_request_body(max_bytes=65536)
                    self.close_connection = True
                    raise ValueError("Invalid request body length")
                raw_body = self._read_exact_body(length, timeout_sec=5.0)
                try:
                    body = json.loads(raw_body.decode("utf-8"))
                except (UnicodeDecodeError, ValueError, RecursionError) as exc:
                    raise ValueError("Invalid JSON request body") from exc
                if sub_path == "/api/smart/test":
                    if not isinstance(body, dict):
                        raise ValueError("Request body must be a JSON object")
                    unexpected_fields = set(body.keys()) - {"device", "action", "confirmWake"}
                    if unexpected_fields:
                        raise ValueError(f"Unexpected fields: {', '.join(sorted(unexpected_fields))}")
                    action = body.get("action")
                    if not isinstance(action, str) or action not in SMART_TEST_ACTIONS:
                        raise ValueError("Field 'action' must be 'short', 'long', or 'abort'")
                    confirm_wake = body.get("confirmWake", False)
                    if not isinstance(confirm_wake, bool):
                        raise ValueError("Field 'confirmWake' must be a boolean")
                    if action == "abort":
                        res = self.dm_server.backend.smart_tests.abort_test(body.get("device"))
                    else:
                        res = self.dm_server.backend.smart_tests.start_test(
                            body.get("device"),
                            action,
                            confirm_wake=confirm_wake,
                            source="manual",
                        )
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "result": res,
                            "smartTests": self.dm_server.backend.smart_tests.status(),
                        },
                    )
                    return
                if sub_path == "/api/smart/schedule":
                    schedule = self.dm_server.backend.smart_tests.update_schedule(body)
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "schedule": schedule,
                            "smartTests": self.dm_server.backend.smart_tests.status(),
                        },
                    )
                    return
                if sub_path == "/api/alerts/rules":
                    alerts_state = self.dm_server.backend.alerts.update_rules(body)
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "alerts": alerts_state,
                        },
                    )
                    return
                if sub_path == "/api/ups/pairing":
                    result = self.dm_server.backend.ups_pairing.configure(body, self.headers.get("Host", ""))
                    _dm_log(
                        self._logger(),
                        logging.INFO,
                        "ups_pairing_updated",
                        paired=result.get("paired"),
                        persist=True,
                    )
                    self._send_json(HTTPStatus.OK, result)
                    return
                if not isinstance(body, dict) or not isinstance(body.get("enabled"), bool):
                    raise ValueError("Field 'enabled' must be a boolean")
                unexpected_fields = set(body.keys()) - {"enabled", "clientSeq", "clientId"}
                if unexpected_fields:
                    raise ValueError(f"Unexpected fields: {', '.join(sorted(unexpected_fields))}")
                raw_seq = body.get("clientSeq")
                if raw_seq is not None and (
                    not isinstance(raw_seq, int) or isinstance(raw_seq, bool) or raw_seq <= 0
                ):
                    raise ValueError("Field 'clientSeq' must be a positive integer")
                raw_client_id = body.get("clientId")
                if raw_client_id is not None and (
                    not isinstance(raw_client_id, str) or len(raw_client_id) > 128
                ):
                    raise ValueError("Field 'clientId' must be a string up to 128 chars")
                effective_client_id = (
                    (raw_client_id.strip() if isinstance(raw_client_id, str) else "")
                    or self.headers.get("X-DeviceManager-Session", "").strip()
                    or str(sess["token"])
                )
                ups_state = self.dm_server.backend.ups.set_policy(
                    body["enabled"],
                    client_id=effective_client_id,
                    client_seq=raw_seq,
                )
                if ups_state.get("applied") is False:
                    self._send_json(
                        HTTPStatus.CONFLICT,
                        {
                            "ok": False,
                            "applied": False,
                            "error": "忽略过期的乱序 UPS 策略请求",
                            "ups": ups_state,
                        },
                    )
                    return
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "applied": True, "ups": ups_state},
                )
            except StandbyConfirmRequiredError as exc:
                self._send_json(
                    HTTPStatus.CONFLICT,
                    {
                        "ok": False,
                        "errorCode": "STANDBY_CONFIRM_REQUIRED",
                        "standby": exc.power_state == "standby",
                        "powerState": exc.power_state,
                        "device": exc.device,
                        "error": str(exc),
                    },
                )
            except SmartTestConflictError as exc:
                self._send_json(
                    HTTPStatus.CONFLICT,
                    {
                        "ok": False,
                        "errorCode": "SMART_TEST_CONFLICT",
                        "device": exc.device,
                        "error": str(exc),
                    },
                )
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            except RuntimeError as exc:
                self._send_json(HTTPStatus.BAD_GATEWAY, {"ok": False, "error": str(exc)})
            except OSError:
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"ok": False, "error": ("持久化 UPS 配对失败，配置目录不可写" if sub_path == "/api/ups/pairing"
                                             else "持久化配置失败，配置目录不可写")},
                )
        except Exception:
            _dm_log(
                self._logger(),
                logging.ERROR,
                "http_unhandled_exception",
                method=getattr(self, "command", "GET"),
                path=_dm_safe_route_path(getattr(self, "path", "/")),
                exc_info=True,
            )
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"ok": False, "errorCode": "INTERNAL_ERROR", "error": "内部服务处理异常，请稍后重试"},
                _skip_error_log=True,
            )


def start_background_workers(
    backend: DeviceMonitorBackend,
    stop_event: threading.Event,
    live_interval_sec: float = 1.0,
    diagnostics_interval_sec: float = 5.0,
) -> list[threading.Thread]:
    """Start independent live/history sampler, UPS monitor, and diagnostics/alert threads."""

    def sampler_loop() -> None:
        last_history_bt: float | None = None
        while not stop_event.is_set():
            try:
                snap = backend.sample_live_snapshot()
                now_bt = backend.clock()
                if (
                    last_history_bt is None
                    or (now_bt - last_history_bt) >= backend.history_interval_sec
                ):
                    backend.record_history_point(snap)
                    last_history_bt = now_bt
            except Exception as exc:
                _dm_log(backend.logger, logging.ERROR, "worker_loop_error", worker="sampler", exc_type=type(exc).__name__, exc_info=True)
            stop_event.wait(live_interval_sec)

    def ups_loop() -> None:
        while not stop_event.is_set():
            backend.ups.wakeup_event.clear()
            try:
                backend.ups.tick()
            except Exception as exc:
                _dm_log(backend.logger, logging.ERROR, "worker_loop_error", worker="ups", exc_type=type(exc).__name__, exc_info=True)
            interval = backend.ups.poll_interval_sec()
            deadline = time.monotonic() + interval
            while not stop_event.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                if backend.ups.wakeup_event.wait(min(remaining, 0.5)):
                    break

    def diagnostics_loop() -> None:
        while not stop_event.is_set():
            try:
                backend.run_diagnostics_tick()
            except Exception as exc:
                _dm_log(
                    backend.logger,
                    logging.ERROR,
                    "worker_loop_error",
                    worker="diagnostics",
                    exc_type=type(exc).__name__,
                    exc_info=True,
                )
            stop_event.wait(diagnostics_interval_sec)

    threads = [
        threading.Thread(target=sampler_loop, name="dm-shared-sampler", daemon=True),
        threading.Thread(target=ups_loop, name="dm-ups-monitor", daemon=True),
        threading.Thread(target=diagnostics_loop, name="dm-diagnostics-worker", daemon=True),
    ]
    for t in threads:
        t.start()
    return threads


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Xiaomi NAS Unified Device Manager")
    parser.add_argument("--host", default=os.environ.get("HOST", "").strip() or "127.0.0.1")
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument(
        "--unix-socket",
        default=os.environ.get("UNIX_SOCKET", DEFAULT_UNIX_SOCKET).strip(),
        help="Permission-isolated Unix domain socket path for Nginx reverse proxy",
    )
    parser.add_argument(
        "--socket-group",
        default=os.environ.get("SOCKET_GROUP", "").strip() or DEFAULT_SOCKET_GROUP,
        help="Group name or GID granted rw access to the Unix domain socket",
    )
    parser.add_argument(
        "--ui-dir",
        type=Path,
        default=Path(
            os.environ.get("STATIC_DIR", "").strip() or str(Path(__file__).resolve().parent / "ui")
        ),
    )
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=Path(
            os.environ.get("STATE_DIR", "").strip() or "/data/plugin/xiaomi-device-manager/state"
        ),
    )
    parser.add_argument(
        "--pool-mount",
        type=Path,
        default=Path(os.environ.get("POOL_MOUNT", "").strip() or "/nas/pool0"),
    )
    parser.add_argument("--user-id", default=os.environ.get("NAS_USER_ID", "").strip() or "u10001")
    parser.add_argument("--dev", action="store_true")
    _raw_native_access = os.environ.get("NATIVE_ACCESS_FILE", "").strip()
    parser.add_argument('--native-access-file', type=Path, default=None)
    _raw_proxy_token_file = os.environ.get("GATEWAY_PROXY_TOKEN_FILE", "").strip()
    parser.add_argument('--proxy-token-file', type=Path, default=Path(_raw_proxy_token_file) if _raw_proxy_token_file else None)
    args = parser.parse_args(argv)
    if args.port is None:
        raw_port = os.environ.get("PORT", "").strip()
        if raw_port:
            try:
                args.port = int(raw_port)
            except ValueError:
                parser.error(f"Invalid PORT environment value: {raw_port!r}")
        else:
            args.port = 18080
    if not (0 <= int(args.port) <= 65535):
        parser.error(f"Port out of range (0..65535): {args.port}")
    args.unix_socket = str(args.unix_socket or "").strip()
    os.umask(0o077)
    raw_uid = (args.user_id or "").strip() or "u10001"
    owner_uid = raw_uid if raw_uid.startswith("u") else f"u{raw_uid}"
    effective_native_access = (
        args.native_access_file
        if args.native_access_file is not None
        else (Path(_raw_native_access) if _raw_native_access else None)
    )
    optional_native_access = args.native_access_file is None and bool(_raw_native_access)
    admin_users = None
    na_loaded = False
    if effective_native_access is not None:
        na_path = Path(effective_native_access)
        if not (optional_native_access and not na_path.exists() and not na_path.is_symlink()):
            try:
                access = json.loads(_read_regular_file_bytes(na_path, max_bytes=65536).decode("utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise SystemExit(f"Invalid native access configuration {na_path}: {exc}") from exc
            if not isinstance(access, dict):
                raise SystemExit("Native access configuration must be a JSON object")
            raw_acc_uid = access.get("user_id")
            if not isinstance(raw_acc_uid, str):
                raise SystemExit('Native access configuration does not match the service owner')
            access_uid_raw = raw_acc_uid.strip()
            access_uid = access_uid_raw if access_uid_raw.startswith("u") else f"u{access_uid_raw}"
            allowed = access.get("allowed_users")
            if (
                not access_uid_raw
                or access_uid != owner_uid
                or not isinstance(allowed, list)
                or not allowed
                or not all(isinstance(u, str) for u in allowed)
            ):
                raise SystemExit('Native access configuration does not match the service owner')
            admin_users = {u.strip() for u in allowed if u.strip()}
            if not admin_users:
                raise SystemExit('Native access configuration has no valid allowed_users')
            na_loaded = True

    proxy_token: str | None = None
    explicit_token_path = Path(args.proxy_token_file) if args.proxy_token_file is not None else None
    candidate_token_path = explicit_token_path
    if candidate_token_path is None and effective_native_access is not None and na_loaded:
        candidate_token_path = Path(effective_native_access).parent / "gateway-proxy-token"
    if candidate_token_path is not None:
        if explicit_token_path is not None or candidate_token_path.exists() or candidate_token_path.is_symlink():
            try:
                tok = _read_regular_file_bytes(candidate_token_path, max_bytes=4096).decode("utf-8").strip()
            except (OSError, UnicodeDecodeError) as exc:
                raise SystemExit(f"Invalid gateway proxy token file: {candidate_token_path}") from exc
            if len(tok) < 20 or not all(0x20 < ord(ch) < 0x7F for ch in tok):
                raise SystemExit(f"Invalid gateway proxy token file: {candidate_token_path}")
            proxy_token = tok

    dm_logger = _dm_log_utils.configure_service_logger("devicemanager") if _dm_log_utils is not None else None
    backend = DeviceMonitorBackend(
        state_dir=args.state_dir,
        pool_mount=args.pool_mount,
        docker_bin=os.environ.get("DOCKER_BIN", "").strip() or "/data/docker/docker",
        smartctl_bin=os.environ.get("SMARTCTL_BIN", "").strip() or "/usr/sbin/smartctl",
        logger=dm_logger,
    )
    stop_event = threading.Event()
    worker_threads: list[threading.Thread] = []
    with _sigterm_shutdown_context() as (stop_requested, register_active_server, dispatched_box):
        try:
            backend.sample_live_snapshot()
            backend.ups.tick()
            worker_threads = start_background_workers(backend, stop_event)

            if not args.dev and args.unix_socket and hasattr(socket, "AF_UNIX"):
                unix_srv: DeviceManagerUnixHTTPServer | None = None
                health_srv: DeviceManagerHTTPServer | None = None
                health_thread: threading.Thread | None = None
                health_started = False
                try:
                    unix_srv = DeviceManagerUnixHTTPServer(
                        args.unix_socket,
                        backend=backend,
                        ui_dir=args.ui_dir,
                        dev=False,
                        user_id=owner_uid,
                        proxy_token=None,
                        cgi_proxy_token=proxy_token,
                        socket_group=args.socket_group,
                        admin_users=admin_users,
                        require_account_header=bool(admin_users is not None),
                    )
                    health_srv = DeviceManagerHTTPServer(
                        (args.host, args.port),
                        backend=backend,
                        ui_dir=args.ui_dir,
                        dev=False,
                        user_id=owner_uid,
                        trusted_proxy=False,
                        health_only=True,
                    )
                    health_thread = threading.Thread(
                        target=health_srv.serve_forever,
                        name="dm-health-tcp",
                        daemon=True,
                    )
                    health_thread.start()
                    health_started = True
                    register_active_server(unix_srv)
                    if not stop_requested.is_set() or dispatched_box[0]:
                        try:
                            unix_srv.serve_forever()
                        except KeyboardInterrupt:
                            pass
                finally:
                    register_active_server(None)
                    try:
                        if unix_srv is not None:
                            unix_srv.server_close()
                    finally:
                        try:
                            if health_started and health_srv is not None:
                                health_srv.shutdown()
                        finally:
                            try:
                                if health_started and health_thread is not None:
                                    health_thread.join(timeout=2.0)
                            finally:
                                if health_srv is not None:
                                    health_srv.server_close()
                return 0

            server: DeviceManagerHTTPServer | None = None
            try:
                server = DeviceManagerHTTPServer(
                    (args.host, args.port),
                    backend=backend,
                    ui_dir=args.ui_dir,
                    dev=args.dev,
                    user_id=owner_uid,
                    admin_users=admin_users,
                    trusted_proxy=bool(args.dev),
                    proxy_token=None,
                    cgi_proxy_token=None,
                )
                register_active_server(server)
                if not stop_requested.is_set() or dispatched_box[0]:
                    try:
                        server.serve_forever()
                    except KeyboardInterrupt:
                        pass
            finally:
                register_active_server(None)
                if server is not None:
                    server.server_close()
            return 0
        finally:
            stop_event.set()
            backend.ups.wakeup_event.set()
            for wt in worker_threads:
                wt.join(timeout=3.0)
            try:
                backend.flush_history(force=True)
            finally:
                backend.close()


if __name__ == "__main__":
    raise SystemExit(main())

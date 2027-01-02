"""Host telemetry parsers, history persistence, and DeviceMonitorBackend."""

from __future__ import annotations

import json
import logging
import math
import os
import platform
import re
import secrets
import socket
import threading
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from alerts import HardwareAlertManager
from common import (
    PHYSICAL_DISK_RE,
    _HubNotificationReporter,
    _as_dict,
    _atomic_write_json,
    _default_boottime,
    _default_cmd_runner,
    _default_statvfs_reader,
    _dm_log,
    _is_smart_standby as _is_smart_standby,
    _parse_smart_power_state as _parse_smart_power_state,
    _read_regular_file_bytes,
    _read_text,
    copy_snapshot as copy_snapshot,
)
from smart_selftest import SmartSelfTestManager, _supports_strict_ata_nocheck
from ups import UpsMonitor, UpsMonitorPairing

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

    def collect_drives(self, force: bool = False, *, strict_nocheck: bool = False) -> dict[str, Any]:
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
                return {
                    "available": False,
                    "cachedAtMs": None,
                    "ttlSec": self.drive_ttl_sec,
                    "standbyProtected": True,
                    "items": [],
                }

            try:
                parsed_lsblk = json.loads(out)
            except (json.JSONDecodeError, ValueError, RecursionError):
                return {
                    "available": False,
                    "cachedAtMs": None,
                    "ttlSec": self.drive_ttl_sec,
                    "standbyProtected": True,
                    "items": [],
                }
            block_devices = parsed_lsblk.get("blockdevices") if isinstance(parsed_lsblk, dict) else None
            if block_devices is None:
                block_devices = []
            if not isinstance(block_devices, list):
                return {
                    "available": False,
                    "cachedAtMs": None,
                    "ttlSec": self.drive_ttl_sec,
                    "standbyProtected": True,
                    "items": [],
                }

            nocheck_arg = "standby,0,2" if strict_nocheck else "standby,0"
            items: list[dict[str, Any]] = []
            for blk in block_devices:
                if not isinstance(blk, dict):
                    continue
                name = str(blk.get("name") or "")
                if blk.get("type") != "disk" or not PHYSICAL_DISK_RE.fullmatch(name):
                    continue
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
                items.append(
                    {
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

    def collect_docker(self, force: bool = False) -> dict[str, Any]:
        if not force:
            now_bt = self.clock()
            with self._docker_lock:
                if (
                    self._docker_payload_cache is not None
                    and self._docker_payload_clock is not None
                    and (now_bt - self._docker_payload_clock) < self.docker_stats_ttl_sec
                ):
                    return self._docker_payload_cache

        with self._docker_collect_lock:
            if not force:
                now_bt = self.clock()
                with self._docker_lock:
                    if (
                        self._docker_payload_cache is not None
                        and self._docker_payload_clock is not None
                        and (now_bt - self._docker_payload_clock) < self.docker_stats_ttl_sec
                    ):
                        return self._docker_payload_cache

            rc, out, _err = self.cmd_runner(
                [self.docker_bin, "ps", "-a", "--format", "{{json .}}"],
                5.0,
            )
            if rc != 0:
                _dm_log(self.logger, logging.WARNING, "docker_probe_failed", cmd="docker_ps", rc=rc)
                return {
                    "available": False,
                    "cachedAtMs": None,
                    "statsTtlSec": self.docker_stats_ttl_sec,
                    "serviceActive": False,
                    "version": None,
                    "error": "docker unavailable",
                    "counts": {"total": 0, "running": 0, "exited": 0, "other": 0},
                    "containers": [],
                }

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

            ver_rc, ver_out, _ = self.cmd_runner(
                [self.docker_bin, "version", "--format", "{{.Server.Version}}"],
                3.0,
            )
            version = ver_out.strip() if ver_rc == 0 and ver_out.strip() else None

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

    def get_details(self, history_cursor: str | None = None) -> dict[str, Any]:
        return {
            "ok": True,
            "sampledAtMs": int(self.wall_clock() * 1000),
            "drives": self.collect_drives(),
            "docker": self.collect_docker(),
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

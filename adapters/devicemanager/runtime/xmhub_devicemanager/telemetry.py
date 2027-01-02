"""DeviceMonitorBackend: live snapshot sampling, TTL caches, history persistence, and subsystem orchestration."""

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

from .alerts import HardwareAlertManager
from .common import (
    _HubNotificationReporter,
    _atomic_write_json,
    _default_boottime,
    _default_cmd_runner,
    _default_statvfs_reader,
    _is_smart_standby as _is_smart_standby,
    _parse_smart_power_state as _parse_smart_power_state,
    _read_regular_file_bytes,
    _read_text,
    copy_snapshot as copy_snapshot,
)
from .host_metrics import (
    VIRTUAL_IFACE_PREFIXES as VIRTUAL_IFACE_PREFIXES,
    _extract_ata_attr as _extract_ata_attr,
    _read_fan_rpm as _read_fan_rpm,
    compute_cpu_percent,
    list_active_physical_interfaces,
    list_physical_disks,
    parse_cpu_jiffies,
    parse_diskstats_counters,
    parse_loadavg,
    parse_meminfo,
    parse_net_dev_counters,
    read_sensors,
)
from .probes import probe_docker_containers, probe_docker_stats, probe_drives
from .smart_selftest import SmartSelfTestManager, _supports_strict_ata_nocheck
from .ups import UpsMonitor, UpsMonitorPairing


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

            cacheable, payload = probe_drives(
                cmd_runner=self.cmd_runner,
                smartctl_bin=self.smartctl_bin,
                drive_ttl_sec=self.drive_ttl_sec,
                strict_nocheck=strict_nocheck,
                supports_strict_ata_nocheck=self._supports_strict_ata_nocheck,
                logger=self.logger,
            )
            if not cacheable:
                return payload
            finish_bt = self.clock()
            payload["cachedAtMs"] = int(self.wall_clock() * 1000)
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

            stats_map = probe_docker_stats(self.cmd_runner, self.docker_bin)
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

            cacheable, payload = probe_docker_containers(
                cmd_runner=self.cmd_runner,
                docker_bin=self.docker_bin,
                stats_ttl_sec=self.docker_stats_ttl_sec,
                wall_clock=self.wall_clock,
                get_docker_stats=self._get_docker_stats,
                logger=self.logger,
            )
            if not cacheable:
                return payload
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

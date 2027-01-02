"""Smart idle-window auto-updater for Hub and subscribed plugins."""

from __future__ import annotations

import copy
import http.client
import json
import logging
import math
import random
import re
import threading
import time
from pathlib import Path
from typing import Any
from collections.abc import Callable

from shared.plugin_runtime import log_utils
from .installer import HubError
from .manifest import compare_semver
from .market_sources import OFFICIAL
from .native_entry import UnixConnection, plugin_socket_path
from shared.plugin_runtime.operations import ACTIVE_OP_STATUSES, OperationConflictError
from shared.plugin_runtime.security import SecurityBoundaryError, atomic_write_private_json, ensure_private_dir, read_private_json
from .version import HUB_VERSION, parse_version

CONFIG_FILENAME = "auto-update-config.json"
STATE_FILENAME = "auto-update-state.json"

MIN_CHECK_INTERVAL_SEC = 12 * 3600
MAX_CHECK_INTERVAL_SEC = 24 * 3600
INITIAL_CHECK_MIN_DELAY_SEC = 60
INITIAL_CHECK_MAX_DELAY_SEC = 300
EXECUTION_JITTER_MIN_SEC = 60
EXECUTION_JITTER_MAX_SEC = 600

USER_INACTIVITY_COOLDOWN_SEC = 15 * 60
FALLBACK_WINDOW_WAIT_SEC = 48 * 3600
FALLBACK_INACTIVITY_COOLDOWN_SEC = 45 * 60

REQUIRED_LEARNING_HOURS = 48
DEFAULT_QUIET_START_HOUR = 2
QUIET_WINDOW_HOURS = 3

PROFILE_SAMPLE_INTERVAL_SEC = 60.0
PROFILE_PERSIST_INTERVAL_SEC = 6 * 3600.0
PROFILE_PLUGIN_PROBE_INTERVAL_SEC = 5 * 60.0
PLUGIN_DEFER_RETRY_SEC = 5 * 60.0
MAX_CONSECUTIVE_FAILURES = 3
TRANSIENT_BACKOFF_SEC = (3600, 6 * 3600)
MAX_HISTORY_ENTRIES = 20

WHOLE_DISK_RE = re.compile(r"^(?:sd[a-z]+|nvme\d+n\d+|mmcblk\d+|vd[a-z]+|hd[a-z]+)$")
IGNORED_NET_PREFIXES = ("lo", "docker", "veth", "br-", "virbr", "tun", "tap")

PERMANENT_UPDATE_ERRORS = frozenset(
    {
        "PLUGIN_INCOMPATIBLE",
        "PLUGIN_DATA_INCOMPATIBLE",
        "PLUGIN_SIGNER_MISMATCH",
        "PLUGIN_SOURCE_MISMATCH",
        "PLUGIN_DOWNGRADE",
        "PLUGIN_RESOURCE_CONFLICT",
        "PLUGIN_UPDATE_SUPPRESSED",
        "UPDATE_SUPPRESSED",
        "AUTO_UPDATE_DISABLED",
        "UPDATE_TRUST_ANCHOR_INVALID",
    }
)


def _finite_number(value: Any) -> bool:
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:  # Oversized JSON integer cannot be used as a timestamp/load.
        return False


def _default_config() -> dict[str, Any]:
    return {
        "schemaVersion": 1,
        "autoUpdateHub": False,
        "autoUpdatePlugins": False,
        "includeThirdPartySources": False,
    }


def _default_buckets() -> list[dict[str, Any]]:
    return [{"samples": 0, "activityScore": 0.0, "loadEwma": 0.0} for _ in range(24)]


def _default_state() -> dict[str, Any]:
    return {
        "schemaVersion": 1,
        "lastCheckAt": None,
        "nextCheckAt": None,
        "pendingCheckDiscoveredAt": None,
        "pendingExecutionNotBefore": None,
        "lastSampleHourKey": None,
        "totalSampleHours": 0,
        "hourlyBuckets": _default_buckets(),
        "baselineCpuPct": 5.0,
        "baselineDiskKBps": 0.0,
        "baselineNetKBps": 0.0,
        "pendingAutoHub": None,
        "failures": {},
        "dedupEvents": {},
        "history": [],
    }


def _read_text_safe(path: Path) -> str | None:
    try:
        if path.is_symlink() or not path.is_file():
            return None
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _parse_proc_stat(text: str | None) -> tuple[int, int] | None:
    if not text:
        return None
    for line in text.splitlines():
        if line.startswith("cpu "):
            parts = line.split()
            if len(parts) < 5:
                return None
            try:
                nums = [int(p) for p in parts[1:9]]
            except ValueError:
                return None
            if len(nums) < 4:
                return None
            idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
            total = sum(nums)
            return (total, idle) if total > 0 else None
    return None


def _parse_proc_diskstats(text: str | None) -> int | None:
    if not text:
        return None
    total_sectors = 0
    found = False
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 10:
            continue
        dev_name = parts[2]
        if not WHOLE_DISK_RE.fullmatch(dev_name):
            continue
        try:
            sectors_read = int(parts[5])
            sectors_written = int(parts[9])
        except ValueError:
            continue
        total_sectors += max(0, sectors_read) + max(0, sectors_written)
        found = True
    return total_sectors if found else None


def _parse_proc_net_dev(text: str | None) -> int | None:
    if not text:
        return None
    total_bytes = 0
    found = False
    for line in text.splitlines():
        if ":" not in line:
            continue
        iface_part, stats_part = line.split(":", 1)
        iface = iface_part.strip()
        if not iface or any(iface == prefix or iface.startswith(prefix) for prefix in IGNORED_NET_PREFIXES):
            continue
        fields = stats_part.split()
        if len(fields) < 9:
            continue
        try:
            rx_bytes = int(fields[0])
            tx_bytes = int(fields[8])
        except ValueError:
            continue
        total_bytes += max(0, rx_bytes) + max(0, tx_bytes)
        found = True
    return total_bytes if found else None


class HostLoadSampler:
    """Zero-HDD-wakeup system load sampler reading /proc counters only."""

    def __init__(
        self,
        *,
        proc_root: Path = Path("/proc"),
        monotonic_clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.proc_root = Path(proc_root)
        self.monotonic_clock = monotonic_clock
        self._lock = threading.Lock()
        self._prev: tuple[float, tuple[int, int] | None, int | None, int | None] | None = None

    def proc_available(self) -> bool:
        return (self.proc_root / "stat").is_file()

    def sample(self) -> dict[str, float] | None:
        cpu_pair = _parse_proc_stat(_read_text_safe(self.proc_root / "stat"))
        disk_sectors = _parse_proc_diskstats(_read_text_safe(self.proc_root / "diskstats"))
        net_bytes = _parse_proc_net_dev(_read_text_safe(self.proc_root / "net/dev"))
        now = float(self.monotonic_clock())

        with self._lock:
            prev = self._prev
            self._prev = (now, cpu_pair, disk_sectors, net_bytes)

        if prev is None:
            return None
        prev_ts, prev_cpu, prev_disk, prev_net = prev
        dt = now - prev_ts
        if dt < 0.5:
            return None

        cpu_pct = 0.0
        if cpu_pair is not None and prev_cpu is not None:
            d_total = cpu_pair[0] - prev_cpu[0]
            d_idle = cpu_pair[1] - prev_cpu[1]
            if d_total <= 0 or d_idle < 0 or d_idle > d_total:
                return None
            cpu_pct = round(max(0.0, min(100.0, ((d_total - d_idle) / d_total) * 100.0)), 1)

        disk_kbps = 0.0
        if disk_sectors is not None and prev_disk is not None and disk_sectors >= prev_disk:
            disk_kbps = round(((disk_sectors - prev_disk) * 512.0 / 1024.0) / dt, 1)

        net_kbps = 0.0
        if net_bytes is not None and prev_net is not None and net_bytes >= prev_net:
            net_kbps = round(((net_bytes - prev_net) / 1024.0) / dt, 1)

        return {"cpuPct": cpu_pct, "diskKBps": disk_kbps, "netKBps": net_kbps}


def probe_plugin_healthz(
    plugin_id: str,
    *,
    root: Path = Path("/"),
    timeout: float = 2.0,
) -> dict[str, Any]:
    """Query a plugin's Unix-socket /healthz endpoint with graceful legacy fallback."""
    try:
        sock_posix = plugin_socket_path(plugin_id)
    except ValueError:
        return {"reachable": False, "deferUpdate": False, "deferReason": "", "lastUserActivityAt": None}

    host_sock = Path(sock_posix) if root == Path("/") else root / sock_posix.lstrip("/")
    if not host_sock.is_socket():
        return {"reachable": False, "deferUpdate": False, "deferReason": "", "lastUserActivityAt": None}

    conn: UnixConnection | None = None
    try:
        conn = UnixConnection("localhost", timeout=timeout, socket_path=str(host_sock))
        conn.request("GET", "/healthz", headers={"Host": "localhost"})
        resp = conn.getresponse()
        body = resp.read(8192)
        if resp.status != 200:
            return {
                "reachable": False,
                "deferUpdate": True,
                "deferReason": "插件健康检查未就绪，暂不重启",
                "lastUserActivityAt": None,
            }
        try:
            parsed = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return {"reachable": True, "deferUpdate": False, "deferReason": "", "lastUserActivityAt": None}
        if not isinstance(parsed, dict):
            return {"reachable": True, "deferUpdate": False, "deferReason": "", "lastUserActivityAt": None}
        defer = parsed.get("deferUpdate") is True
        reason = str(parsed.get("deferReason") or "").strip()[:120] if defer else ""
        raw_act = parsed.get("lastUserActivityAt")
        last_act = (
            float(raw_act)
            if isinstance(raw_act, (int, float)) and not isinstance(raw_act, bool) and raw_act > 0
            else None
        )
        return {
            "reachable": True,
            "deferUpdate": defer,
            "deferReason": reason,
            "lastUserActivityAt": last_act,
        }
    except (OSError, http.client.HTTPException, TimeoutError, ValueError):
        return {
            "reachable": False,
            "deferUpdate": True,
            "deferReason": "插件当前响应超时，暂不重启",
            "lastUserActivityAt": None,
        }
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


class IdleProfile:
    """24-hour user-activity profile and relative quiet-load baseline."""

    def __init__(self, state: dict[str, Any]) -> None:
        self._state = state
        raw_buckets = state.get("hourlyBuckets")
        if not isinstance(raw_buckets, list) or len(raw_buckets) != 24:
            state["hourlyBuckets"] = _default_buckets()
        else:
            normalized: list[dict[str, Any]] = []
            for item in raw_buckets:
                if (isinstance(item, dict) and type(item.get("samples")) is int and item["samples"] >= 0
                        and all(_finite_number(item.get(k)) and item[k] >= 0 for k in ("activityScore", "loadEwma"))):
                    normalized.append({k: item[k] for k in ("samples", "activityScore", "loadEwma")})
                else:
                    normalized.append({"samples": 0, "activityScore": 0.0, "loadEwma": 0.0})
            state["hourlyBuckets"] = normalized

    def record_sample(
        self,
        *,
        hour: int,
        hour_key: str,
        user_active: bool,
        load_sample: dict[str, float] | None,
    ) -> None:
        idx = int(hour) % 24
        bucket = self._state["hourlyBuckets"][idx]
        load_metric = 0.0
        if load_sample is not None:
            load_metric = (
                min(1.0, max(0.0, load_sample["cpuPct"]) / 100.0)
                + min(1.0, max(0.0, load_sample["diskKBps"]) / 20480.0)
                + min(1.0, max(0.0, load_sample["netKBps"]) / 10240.0)
            )
            prev_ewma = float(bucket["loadEwma"])
            bucket["loadEwma"] = round(load_metric if bucket["samples"] == 0 else prev_ewma * 0.85 + load_metric * 0.15, 4)

        inst_score = (1.0 if user_active else 0.0) + min(1.0, load_metric * 0.5)
        n = int(bucket["samples"])
        prev_score = float(bucket["activityScore"])
        alpha = 1.0 / min(20, n + 1)
        bucket["activityScore"] = round(prev_score * (1.0 - alpha) + inst_score * alpha, 4)
        bucket["samples"] = n + 1

        if self._state.get("lastSampleHourKey") != hour_key:
            self._state["lastSampleHourKey"] = hour_key
            self._state["totalSampleHours"] = int(self._state.get("totalSampleHours") or 0) + 1

        # Learn steady-state quiet baseline from low-activity samples (absorbs 24/7 NVR/seeding background load).
        if load_sample is not None and not user_active:
            in_quiet = idx in self.window_hours()
            low_cpu = load_sample["cpuPct"] <= 45.0
            if in_quiet or low_cpu:
                b_cpu = float(self._state.get("baselineCpuPct") or 5.0)
                b_disk = float(self._state.get("baselineDiskKBps") or 0.0)
                b_net = float(self._state.get("baselineNetKBps") or 0.0)
                self._state["baselineCpuPct"] = round(min(40.0, b_cpu * 0.95 + load_sample["cpuPct"] * 0.05), 1)
                self._state["baselineDiskKBps"] = round(min(16384.0, b_disk * 0.95 + load_sample["diskKBps"] * 0.05), 1)
                self._state["baselineNetKBps"] = round(min(8192.0, b_net * 0.95 + load_sample["netKBps"] * 0.05), 1)

    def is_learning(self) -> bool:
        return int(self._state.get("totalSampleHours") or 0) < REQUIRED_LEARNING_HOURS

    def window_hours(self) -> list[int]:
        if self.is_learning():
            return [(DEFAULT_QUIET_START_HOUR + offset) % 24 for offset in range(QUIET_WINDOW_HOURS)]
        buckets = self._state["hourlyBuckets"]
        best_start = DEFAULT_QUIET_START_HOUR
        default_window = [buckets[(DEFAULT_QUIET_START_HOUR + k) % 24] for k in range(QUIET_WINDOW_HOURS)]
        best_score = (sum(float(b["activityScore"]) for b in default_window)
                      if all(b["samples"] > 0 for b in default_window) else float("inf"))
        for start in range(24):
            window = [buckets[(start + k) % 24] for k in range(QUIET_WINDOW_HOURS)]
            if any(bucket["samples"] <= 0 for bucket in window):
                continue
            score = sum(float(bucket["activityScore"]) for bucket in window)
            if score + 1e-6 < best_score:
                best_score = score
                best_start = start
        return [(best_start + offset) % 24 for offset in range(QUIET_WINDOW_HOURS)]

    def window_label(self) -> str:
        hours = self.window_hours()
        start_h = hours[0]
        end_h = (hours[-1] + 1) % 24
        return f"{start_h:02d}:00 - {end_h:02d}:00"

    def is_host_load_idle(self, load_sample: dict[str, float] | None, *, proc_available: bool) -> tuple[bool, str]:
        if load_sample is None:
            if proc_available:
                return False, "正在采样系统负载"
            return True, ""
        b_cpu = float(self._state.get("baselineCpuPct") or 5.0)
        b_disk = float(self._state.get("baselineDiskKBps") or 0.0)
        b_net = float(self._state.get("baselineNetKBps") or 0.0)
        cpu_limit = min(65.0, max(35.0, b_cpu + 20.0))
        disk_limit = max(4096.0, b_disk * 2.5 + 2048.0)
        net_limit = max(2048.0, b_net * 2.5 + 1024.0)
        if load_sample["cpuPct"] > cpu_limit:
            return False, "当前 CPU 负载较高"
        if load_sample["diskKBps"] > disk_limit:
            return False, "当前磁盘读写繁忙"
        if load_sample["netKBps"] > net_limit:
            return False, "当前网络流量繁忙"
        return True, ""


class AutoUpdater:
    """Coordinator for scheduled, smart-idle unattended Hub & plugin updates."""

    def __init__(
        self,
        *,
        installer: Any,
        hub_updater: Any,
        distribution: Any,
        operation_coordinator: Any,
        online_catalog: bool = True,
        wall_clock: Callable[[], float] = time.time,
        monotonic_clock: Callable[[], float] = time.monotonic,
        local_time_fn: Callable[[float], time.struct_time] = time.localtime,
        rand_uniform: Callable[[float, float], float] = random.uniform,
        load_sampler: HostLoadSampler | None = None,
        plugin_health_prober: Callable[[str], dict[str, Any]] | None = None,
        deploy_lock_factory: Callable[[Path], Any] | None = None,
        tick_interval_sec: float = PROFILE_SAMPLE_INTERVAL_SEC,
        update_center: Any | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.installer = installer
        self.hub_updater = hub_updater
        self.distribution = distribution
        self.operation_coordinator = operation_coordinator
        self.update_center = update_center
        self.online_catalog = bool(online_catalog)
        self.wall_clock = wall_clock
        self.monotonic_clock = monotonic_clock
        self.local_time_fn = local_time_fn
        self.rand_uniform = rand_uniform
        self.load_sampler = load_sampler or HostLoadSampler(monotonic_clock=monotonic_clock)
        self.plugin_health_prober = plugin_health_prober or (
            lambda pid: probe_plugin_healthz(pid, root=self.installer.root)
        )
        self._deploy_lock_factory = deploy_lock_factory
        self.tick_interval_sec = max(0.05, float(tick_interval_sec))
        self._logger = logger if logger is not None else getattr(installer, "logger", None)

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: threading.Thread | None = None

        self._last_hub_activity_at: float | None = None
        self._inflight_requests = 0
        self._last_load_sample: dict[str, float] | None = None
        self._dirty_profile = False
        self._last_profile_persist_mono = float(self.monotonic_clock())
        self._last_profile_plugin_probe_mono: float | None = None
        self._last_plugin_activity_at: float | None = None

        self._config = self._load_config()
        self._state = self._load_state()
        self._profile = IdleProfile(self._state)
        self.reconcile_pending_hub_update()

    @property
    def _update_dir(self) -> Path:
        return self.installer.hub_root / "update"

    @property
    def _config_file(self) -> Path:
        return self._update_dir / CONFIG_FILENAME

    @property
    def _state_file(self) -> Path:
        return self._update_dir / STATE_FILENAME

    def _load_config(self) -> dict[str, Any]:
        default = _default_config()
        try:
            raw = read_private_json(self._config_file, default=default)
        except SecurityBoundaryError as exc:
            if exc.code != "CORRUPTED_STATE_JSON":
                raise
            log_utils.log_event(self._logger, logging.WARNING, "auto_update_config_unreadable",
                                error_code=exc.code)
            raw = default
        if not isinstance(raw, dict):
            return default
        return {
            "schemaVersion": 1,
            "autoUpdateHub": bool(raw.get("autoUpdateHub") is True),
            "autoUpdatePlugins": bool(raw.get("autoUpdatePlugins") is True),
            "includeThirdPartySources": bool(raw.get("includeThirdPartySources") is True),
        }

    def _load_state(self) -> dict[str, Any]:
        default = _default_state()
        try:
            raw = read_private_json(self._state_file, default=default)
        except SecurityBoundaryError as exc:
            if exc.code != "CORRUPTED_STATE_JSON":
                raise
            # The failure/paused state is not trustworthy; fail closed for
            # automatic installation while preserving the main Hub service.
            log_utils.log_event(self._logger, logging.WARNING, "auto_update_state_unreadable",
                                error_code=exc.code)
            self._config = _default_config()
            self._persist_config_locked()
            return default
        if not isinstance(raw, dict):
            self._config = _default_config()
            self._persist_config_locked()
            return default
        merged = {**default, **raw}
        for key in ("lastCheckAt", "nextCheckAt", "pendingCheckDiscoveredAt", "pendingExecutionNotBefore",
                    "totalSampleHours", "baselineCpuPct", "baselineDiskKBps", "baselineNetKBps"):
            if not _finite_number(merged[key]):
                merged[key] = default[key]
        failures = merged["failures"]
        valid_failures = {k: rec for k, rec in failures.items()
                          if isinstance(rec, dict) and isinstance(rec.get("version"), str) and rec["version"]
                          and type(rec.get("count")) is int and rec["count"] >= 1
                          and type(rec.get("paused")) is bool
                          and (rec["paused"] or _finite_number(rec.get("backoffUntil")))} if isinstance(failures, dict) else {}
        if not isinstance(failures, dict) or len(valid_failures) != len(failures):
            # A damaged failure/pause record must not silently re-enable retries.
            log_utils.log_event(self._logger, logging.WARNING, "auto_update_failure_state_invalid")
            self._config = _default_config()
            self._persist_config_locked()
        merged["failures"] = valid_failures
        if not isinstance(merged.get("dedupEvents"), dict):
            merged["dedupEvents"] = {}
        if not isinstance(merged.get("history"), list):
            merged["history"] = []
        merged["history"] = [entry for entry in merged["history"] if isinstance(entry, dict)][:MAX_HISTORY_ENTRIES]
        return merged

    def _persist_config_locked(self) -> None:
        ensure_private_dir(self._update_dir, mode=0o700)
        atomic_write_private_json(self._config_file, self._config)

    def _persist_state_locked(self) -> None:
        ensure_private_dir(self._update_dir, mode=0o700)
        atomic_write_private_json(self._state_file, self._state)
        self._dirty_profile = False
        self._last_profile_persist_mono = float(self.monotonic_clock())

    def get_config(self) -> dict[str, bool]:
        with self._lock:
            return {
                "autoUpdateHub": bool(self._config["autoUpdateHub"]),
                "autoUpdatePlugins": bool(self._config["autoUpdatePlugins"]),
                "includeThirdPartySources": bool(self._config["includeThirdPartySources"]),
            }

    def update_config(self, updates: dict[str, Any]) -> dict[str, Any]:
        allowed = {"autoUpdateHub", "autoUpdatePlugins", "includeThirdPartySources"}
        if not isinstance(updates, dict) or not set(updates.keys()) <= allowed or not updates:
            raise ValueError("无效的自动更新配置参数。")
        for key, val in updates.items():
            if type(val) is not bool:
                raise ValueError(f"字段 {key} 必须为布尔值。")
        with self._lock:
            was_enabled = self._config["autoUpdateHub"] or self._config["autoUpdatePlugins"]
            for key, val in updates.items():
                self._config[key] = val
            self._persist_config_locked()
            now_enabled = self._config["autoUpdateHub"] or self._config["autoUpdatePlugins"]
            now = float(self.wall_clock())
            if now_enabled and not was_enabled:
                delay = max(0.0, float(self.rand_uniform(INITIAL_CHECK_MIN_DELAY_SEC, INITIAL_CHECK_MAX_DELAY_SEC)))
                self._state["nextCheckAt"] = int(now + delay)
                self._persist_state_locked()
            elif not now_enabled:
                self._state["pendingCheckDiscoveredAt"] = None
                self._state["pendingExecutionNotBefore"] = None
                self._persist_state_locked()
        self._wake_event.set()
        log_utils.log_event(
            self._logger,
            logging.INFO,
            "auto_update_config_changed",
            auto_hub=self._config["autoUpdateHub"],
            auto_plugins=self._config["autoUpdatePlugins"],
            include_third_party=self._config["includeThirdPartySources"],
            persist=True,
        )
        return self.status()

    def record_hub_activity(self) -> None:
        now = float(self.wall_clock())
        with self._lock:
            self._last_hub_activity_at = now

    def begin_user_request(self) -> None:
        with self._lock:
            self._inflight_requests += 1

    def end_user_request(self) -> None:
        with self._lock:
            self._inflight_requests = max(0, self._inflight_requests - 1)

    def clear_pause(self, target_key: str) -> None:
        with self._lock:
            changed = False
            if self._state["failures"].pop(target_key, None) is not None:
                changed = True
            if self._state["dedupEvents"].pop(target_key, None) is not None:
                changed = True
            if changed:
                self._persist_state_locked()

    def _append_history_locked(
        self,
        *,
        target_type: str,
        target_id: str,
        target_name: str,
        from_version: str,
        to_version: str,
        status: str,
        reason: str,
        dedup_key: str | None = None,
    ) -> bool:
        if dedup_key is not None:
            sig = f"{status}:{to_version}:{reason}"
            if self._state["dedupEvents"].get(dedup_key) == sig:
                return False
            self._state["dedupEvents"][dedup_key] = sig
        else:
            self._state["dedupEvents"].pop(f"{target_type}:{target_id}" if target_type == "plugin" else "hub", None)
        entry = {
            "timestamp": int(self.wall_clock()),
            "targetType": target_type,
            "targetId": target_id,
            "targetName": target_name,
            "fromVersion": from_version,
            "toVersion": to_version,
            "status": status,
            "reason": reason[:160],
        }
        history = [entry, *(item for item in self._state["history"] if isinstance(item, dict))]
        self._state["history"] = history[:MAX_HISTORY_ENTRIES]
        return True

    def _record_failure_locked(
        self,
        *,
        target_key: str,
        target_type: str,
        target_id: str,
        target_name: str,
        from_version: str,
        to_version: str,
        error_code: str,
        message: str,
    ) -> None:
        now = float(self.wall_clock())
        permanent = error_code in PERMANENT_UPDATE_ERRORS
        prev = self._state["failures"].get(target_key)
        if isinstance(prev, dict) and prev.get("version") == to_version:
            count = int(prev.get("count") or 0) + 1
        else:
            count = 1
        paused = permanent or count >= MAX_CONSECUTIVE_FAILURES
        backoff = 0
        if not paused:
            backoff = TRANSIENT_BACKOFF_SEC[min(count - 1, len(TRANSIENT_BACKOFF_SEC) - 1)]
            cur_next = self._state.get("nextCheckAt")
            if cur_next is None or float(cur_next) > now + backoff:
                self._state["nextCheckAt"] = int(now + backoff)
        pause_reason = (
            message
            if permanent
            else f"连续 {count} 次自动更新失败，已暂停此版本重试（{message}）"
            if paused
            else message
        )
        self._state["failures"][target_key] = {
            "targetType": target_type,
            "targetId": target_id,
            "targetName": target_name,
            "version": to_version,
            "count": count,
            "paused": paused,
            "pausedAt": int(now) if paused else None,
            "backoffUntil": None if paused else int(now + backoff),
            "reason": pause_reason[:160],
        }
        self._append_history_locked(
            target_type=target_type,
            target_id=target_id,
            target_name=target_name,
            from_version=from_version,
            to_version=to_version,
            status="failed",
            reason=pause_reason,
        )
        log_utils.log_event(
            self._logger,
            logging.WARNING,
            "auto_update_target_paused" if paused else "auto_update_attempt_failed",
            target=target_key,
            from_version=from_version,
            to_version=to_version,
            error_code=error_code,
            failures=count,
            paused=paused,
        )

    def _is_target_blocked_locked(self, target_key: str, version: str, now: float) -> bool:
        rec = self._state["failures"].get(target_key)
        if not isinstance(rec, dict) or rec.get("version") != version:
            return False
        if rec.get("paused") is True:
            return True
        backoff_until = rec.get("backoffUntil")
        return isinstance(backoff_until, (int, float)) and now < float(backoff_until)

    def reconcile_pending_hub_update(self) -> None:
        with self._lock:
            pending = self._state.get("pendingAutoHub")
            if not isinstance(pending, dict):
                return
            to_ver = str(pending.get("toVersion") or "")
            from_ver = str(pending.get("fromVersion") or "")
            if not to_ver:
                self._state["pendingAutoHub"] = None
                self._persist_state_locked()
                log_utils.log_event(
                    self._logger,
                    logging.INFO,
                    "auto_update_hub_reconciled",
                    from_version=from_ver,
                    to_version=HUB_VERSION,
                    persist=True,
                )
                return
            try:
                reached = parse_version(HUB_VERSION) >= parse_version(to_ver)
            except ValueError:
                reached = HUB_VERSION == to_ver
            if reached:
                self._state["failures"].pop("hub", None)
                self._append_history_locked(
                    target_type="hub",
                    target_id="hub",
                    target_name="Hub 本体",
                    from_version=from_ver,
                    to_version=HUB_VERSION,
                    status="succeeded",
                    reason="空闲时段自动更新成功",
                )
                self._state["pendingAutoHub"] = None
                self._persist_state_locked()
                log_utils.log_event(
                    self._logger,
                    logging.INFO,
                    "auto_update_hub_reconciled",
                    from_version=from_ver,
                    to_version=HUB_VERSION,
                    persist=True,
                )
                return
            try:
                hub_status = self.hub_updater.status()
            except SecurityBoundaryError:
                # A failed status read says nothing about the dispatched update.
                return
            if hub_status.get("status") == "installing":
                return
            msg = str(hub_status.get("message") or "Hub 自动更新未完成")
            err_code = "UPDATE_FAILED"
            if "已关闭自动更新" in msg:
                err_code = "AUTO_UPDATE_DISABLED"
            elif "暂停在线推送" in msg:
                err_code = "UPDATE_SUPPRESSED"
            self._record_failure_locked(
                target_key="hub",
                target_type="hub",
                target_id="hub",
                target_name="Hub 本体",
                from_version=from_ver,
                to_version=to_ver,
                error_code=err_code,
                message=msg,
            )
            self._state["pendingAutoHub"] = None
            self._persist_state_locked()

    def _current_idle_evaluation(self, *, now: float, sample: dict[str, float] | None) -> tuple[bool, str, float]:
        local_tm = self.local_time_fn(now)
        in_window = local_tm.tm_hour in self._profile.window_hours()
        discovered_at = self._state.get("pendingCheckDiscoveredAt")
        starved = (
            isinstance(discovered_at, (int, float))
            and (now - float(discovered_at)) >= FALLBACK_WINDOW_WAIT_SEC
        )
        if not in_window and not starved:
            return False, f"等待偏好空闲时段（{self._profile.window_label()}）", USER_INACTIVITY_COOLDOWN_SEC
        cooldown = USER_INACTIVITY_COOLDOWN_SEC if in_window else FALLBACK_INACTIVITY_COOLDOWN_SEC
        with self._lock:
            inflight = self._inflight_requests
            last_hub_act = self._last_hub_activity_at
        if inflight > 0:
            return False, "正在处理管理面板请求", cooldown
        if last_hub_act is not None and (now - last_hub_act) < cooldown:
            return False, "近期有面板操作", cooldown
        active_ops = [
            op for op in self.operation_coordinator.list_operations()
            if isinstance(op, dict) and op.get("operationStatus") in ACTIVE_OP_STATUSES
        ]
        if active_ops:
            return False, "存在进行中的插件操作", cooldown
        if self.update_center is not None and self.update_center.has_active_batch():
            return False, "存在进行中的手动批量更新", cooldown
        try:
            if self.hub_updater.status().get("status") == "installing":
                return False, "Hub 更新正在进行中", cooldown
        except SecurityBoundaryError:
            return False, "无法查询 Hub 更新状态", cooldown
        load_ok, load_reason = self._profile.is_host_load_idle(
            sample, proc_available=self.load_sampler.proc_available()
        )
        if not load_ok:
            return False, load_reason, cooldown
        return True, "", cooldown

    def _probe_installed_plugins_activity(self, *, cooldown: float, now: float) -> dict[str, dict[str, Any]]:
        probes: dict[str, dict[str, Any]] = {}
        managed = self.installer._load_valid_managed_states()
        for plugin_id in sorted(managed):
            probe = self.plugin_health_prober(plugin_id)
            last_act = probe.get("lastUserActivityAt")
            probe["userRecentlyActive"] = bool(last_act is not None and (now - float(last_act)) < cooldown)
            probes[plugin_id] = probe
        return probes

    def _refresh_plugin_activity(self, mono_now: float) -> None:
        self._last_profile_plugin_probe_mono = mono_now
        try:
            managed = self.installer._load_valid_managed_states()
        except Exception:
            return
        if not managed:
            return
        max_act: float | None = None
        for pid in sorted(managed):
            try:
                probe = self.plugin_health_prober(pid)
            except Exception:
                continue
            last_act = probe.get("lastUserActivityAt") if isinstance(probe, dict) else None
            if isinstance(last_act, (int, float)) and not isinstance(last_act, bool):
                val = float(last_act)
                if max_act is None or val > max_act:
                    max_act = val
        if max_act is not None:
            with self._lock:
                if self._last_plugin_activity_at is None or max_act > self._last_plugin_activity_at:
                    self._last_plugin_activity_at = max_act

    def _sample_profile_locked(self, now: float, sample: dict[str, float] | None) -> None:
        local_tm = self.local_time_fn(now)
        hour_key = f"{local_tm.tm_year:04d}-{local_tm.tm_mon:02d}-{local_tm.tm_mday:02d}-{local_tm.tm_hour:02d}"
        user_active = (
            self._inflight_requests > 0
            or (
                self._last_hub_activity_at is not None
                and (now - self._last_hub_activity_at) < PROFILE_SAMPLE_INTERVAL_SEC * 2
            )
            or (
                self._last_plugin_activity_at is not None
                and (now - self._last_plugin_activity_at) < PROFILE_PLUGIN_PROBE_INTERVAL_SEC + PROFILE_SAMPLE_INTERVAL_SEC
            )
        )
        self._profile.record_sample(
            hour=local_tm.tm_hour,
            hour_key=hour_key,
            user_active=user_active,
            load_sample=sample,
        )
        self._dirty_profile = True

    def _acquire_deploy_lock(self):
        if self._deploy_lock_factory is not None:
            return self._deploy_lock_factory(self.installer.root)
        from .server import _deploy_lock

        return _deploy_lock(self.installer.root)

    def _schedule_next_check_locked(self, now: float) -> None:
        interval = max(1.0, float(self.rand_uniform(MIN_CHECK_INTERVAL_SEC, MAX_CHECK_INTERVAL_SEC)))
        self._state["lastCheckAt"] = int(now)
        self._state["nextCheckAt"] = int(now + interval)

    def _evaluate_hub_update(
        self,
        *,
        now: float,
        sample: dict[str, float] | None,
    ) -> tuple[bool, bool | None]:
        """Return (attempted_or_started_hub, has_pending_work); None means unknown."""
        if self.update_center is not None and self.update_center.is_ignored("hub", None):
            return False, False
        try:
            release = self.hub_updater.inspect_release()
        except SecurityBoundaryError:
            return False, None
        if not release or not release.get("hasUpdate"):
            return False, False
        if release.get("suppressed"):
            return False, False
        target_ver = str(release["version"])
        if self.update_center is not None and self.update_center.is_ignored("hub", target_ver):
            return False, False
        if not release.get("autoUpdateAllowed"):
            log_utils.log_event(self._logger, logging.DEBUG, "auto_update_skipped", target="hub", to_version=target_ver, reason="auto_update_disabled")
            with self._lock:
                if self._append_history_locked(
                    target_type="hub",
                    target_id="hub",
                    target_name="Hub 本体",
                    from_version=HUB_VERSION,
                    to_version=target_ver,
                    status="skipped",
                    reason="该 Hub 版本已关闭自动更新",
                    dedup_key="hub",
                ):
                    self._persist_state_locked()
            return False, False
        with self._lock:
            if self._is_target_blocked_locked("hub", target_ver, now):
                return False, False

        idle_ok, idle_reason, cooldown = self._current_idle_evaluation(now=now, sample=sample)
        if not idle_ok:
            log_utils.log_event(self._logger, logging.DEBUG, "auto_update_deferred", target="hub", to_version=target_ver, reason=idle_reason)
            with self._lock:
                changed = False
                if self._state.get("pendingCheckDiscoveredAt") is None:
                    self._state["pendingCheckDiscoveredAt"] = int(now)
                    changed = True
                if self._append_history_locked(
                    target_type="hub",
                    target_id="hub",
                    target_name="Hub 本体",
                    from_version=HUB_VERSION,
                    to_version=target_ver,
                    status="deferred",
                    reason=idle_reason,
                    dedup_key="hub",
                ):
                    changed = True
                if changed:
                    self._persist_state_locked()
            return False, True

        with self._lock:
            changed = False
            if self._state.get("pendingCheckDiscoveredAt") is None:
                self._state["pendingCheckDiscoveredAt"] = int(now)
                changed = True
            if self._state.get("pendingExecutionNotBefore") is None:
                jitter = max(0.0, float(self.rand_uniform(EXECUTION_JITTER_MIN_SEC, EXECUTION_JITTER_MAX_SEC)))
                self._state["pendingExecutionNotBefore"] = int(now + jitter)
                changed = True
            if changed:
                self._persist_state_locked()
            not_before = float(self._state["pendingExecutionNotBefore"])

        if now < not_before:
            return False, True

        probes = self._probe_installed_plugins_activity(cooldown=cooldown, now=now)
        for pid, probe in probes.items():
            if probe.get("deferUpdate") or probe.get("userRecentlyActive"):
                reason = str(probe.get("deferReason") or f"插件「{pid}」当前正在使用中")
                with self._lock:
                    self._state["pendingExecutionNotBefore"] = int(now + PLUGIN_DEFER_RETRY_SEC)
                    self._append_history_locked(
                        target_type="hub",
                        target_id="hub",
                        target_name="Hub 本体",
                        from_version=HUB_VERSION,
                        to_version=target_ver,
                        status="deferred",
                        reason=reason,
                        dedup_key="hub",
                    )
                    self._persist_state_locked()
                return False, True

        with self._lock:
            self._state["pendingAutoHub"] = {
                "fromVersion": HUB_VERSION,
                "toVersion": target_ver,
                "startedAt": int(now),
            }
            self._state["pendingCheckDiscoveredAt"] = None
            self._state["pendingExecutionNotBefore"] = None
            self._persist_state_locked()

        try:
            log_utils.log_event(
                self._logger,
                logging.INFO,
                "auto_update_triggered",
                target="hub",
                from_version=HUB_VERSION,
                to_version=target_ver,
                persist=True,
            )
            self.hub_updater.install_from_auto(target_ver, str(release["digest"]))
        except SecurityBoundaryError as exc:
            with self._lock:
                self._state["pendingAutoHub"] = None
                self._record_failure_locked(
                    target_key="hub",
                    target_type="hub",
                    target_id="hub",
                    target_name="Hub 本体",
                    from_version=HUB_VERSION,
                    to_version=target_ver,
                    error_code=exc.code,
                    message=exc.message,
                )
                self._persist_state_locked()
            return True, False
        return True, False

    def _eligible_plugin_candidates(self, *, include_third_party: bool, now: float) -> tuple[list[dict[str, Any]], bool]:
        candidates, changed, _ = self._scan_plugin_candidates(include_third_party=include_third_party, now=now)
        return candidates, changed

    def _scan_plugin_candidates(self, *, include_third_party: bool, now: float) -> tuple[list[dict[str, Any]], bool, bool]:
        catalog_incomplete = False
        if self.online_catalog:
            catalog_doc, error = self.distribution.catalog(cached=False)
            catalog_incomplete = bool(error)
            packages = catalog_doc.get("packages") or []
        else:
            status_doc = self.installer.catalog_status()
            packages = status_doc.get("packages") or []

        by_id = {pkg["id"]: pkg for pkg in packages if isinstance(pkg, dict) and isinstance(pkg.get("id"), str)}
        managed = self.installer._load_valid_managed_states()
        official_fp = self.installer._key_fingerprint(self.installer.public_key)
        candidates: list[dict[str, Any]] = []
        changed_history = False

        for plugin_id in sorted(managed):
            state, manifest = managed[plugin_id]
            pkg = by_id.get(plugin_id)
            if not pkg or pkg.get("suppressUpdate") is True:
                continue
            try:
                if compare_semver(str(pkg["version"]), str(manifest["version"])) <= 0:
                    continue
            except ValueError:
                continue

            bound = self.installer.installed_source(state)
            if bound == "manual":
                continue
            if self.online_catalog:
                if pkg.get("sourceId") != bound or pkg.get("sourceIssue"):
                    continue
            if bound != OFFICIAL and not include_third_party:
                continue

            target_key = f"plugin:{plugin_id}"
            target_ver = str(pkg["version"])
            from_ver = str(manifest["version"])
            plugin_name = str(manifest.get("name") or plugin_id)

            if self.update_center is not None and self.update_center.is_ignored(target_key, target_ver):
                continue

            if pkg.get("autoUpdate") is False:
                with self._lock:
                    if self._append_history_locked(
                        target_type="plugin",
                        target_id=plugin_id,
                        target_name=plugin_name,
                        from_version=from_ver,
                        to_version=target_ver,
                        status="skipped",
                        reason="该插件版本已关闭自动更新",
                        dedup_key=target_key,
                    ):
                        changed_history = True
                continue

            with self._lock:
                if self._is_target_blocked_locked(target_key, target_ver, now):
                    continue

            expected_fp = pkg.get("sourceFingerprint") or official_fp
            compat_manifest = {
                "id": plugin_id,
                "version": target_ver,
                "pluginId": pkg.get("pluginId", manifest["pluginId"]),
                "port": pkg.get("port", manifest["port"]),
                **({"extension": pkg["extension"]} if "extension" in pkg else {}),
                **({"dataVersion": pkg["dataVersion"]} if "dataVersion" in pkg else {}),
                **({"minDataVersion": pkg["minDataVersion"]} if "minDataVersion" in pkg else {}),
            }
            try:
                _prev, compat = self.installer.evaluate_install_compatibility(
                    compat_manifest,
                    expected_fp,
                    channel="online",
                    source_id=bound,
                    clean_mode="none",
                )
            except HubError as exc:
                with self._lock:
                    if self._append_history_locked(
                        target_type="plugin",
                        target_id=plugin_id,
                        target_name=plugin_name,
                        from_version=from_ver,
                        to_version=target_ver,
                        status="skipped",
                        reason=str(exc),
                        dedup_key=target_key,
                    ):
                        changed_history = True
                continue
            if str(compat.get("status") or "").startswith("incompatible_"):
                with self._lock:
                    if self._append_history_locked(
                        target_type="plugin",
                        target_id=plugin_id,
                        target_name=plugin_name,
                        from_version=from_ver,
                        to_version=target_ver,
                        status="skipped",
                        reason=str(compat.get("message") or "数据版本不兼容，需手动处理"),
                        dedup_key=target_key,
                    ):
                        changed_history = True
                continue

            candidates.append(
                {
                    "id": plugin_id,
                    "name": plugin_name,
                    "fromVersion": from_ver,
                    "toVersion": target_ver,
                    "sourceId": bound,
                }
            )
        return candidates, changed_history, catalog_incomplete

    def _evaluate_plugin_updates(
        self,
        *,
        now: float,
        sample: dict[str, float] | None,
        include_third_party: bool,
    ) -> bool | None:
        try:
            candidates, changed_history, catalog_incomplete = self._scan_plugin_candidates(
                include_third_party=include_third_party,
                now=now,
            )
        except Exception:
            return None

        if not candidates:
            if changed_history:
                with self._lock:
                    self._persist_state_locked()
            return None if catalog_incomplete else False

        idle_ok, idle_reason, _ = self._current_idle_evaluation(now=now, sample=sample)
        if not idle_ok:
            first = candidates[0]
            with self._lock:
                changed = changed_history
                if self._state.get("pendingCheckDiscoveredAt") is None:
                    self._state["pendingCheckDiscoveredAt"] = int(now)
                    changed = True
                if self._append_history_locked(
                    target_type="plugin",
                    target_id=first["id"],
                    target_name=first["name"],
                    from_version=first["fromVersion"],
                    to_version=first["toVersion"],
                    status="deferred",
                    reason=idle_reason,
                    dedup_key=f"plugin:{first['id']}",
                ):
                    changed = True
                if changed:
                    self._persist_state_locked()
            return True

        with self._lock:
            changed = changed_history
            if self._state.get("pendingCheckDiscoveredAt") is None:
                self._state["pendingCheckDiscoveredAt"] = int(now)
                changed = True
            if self._state.get("pendingExecutionNotBefore") is None:
                jitter = max(0.0, float(self.rand_uniform(EXECUTION_JITTER_MIN_SEC, EXECUTION_JITTER_MAX_SEC)))
                self._state["pendingExecutionNotBefore"] = int(now + jitter)
                changed = True
            if changed:
                self._persist_state_locked()
            not_before = float(self._state["pendingExecutionNotBefore"])

        if now < not_before:
            return True

        remaining_pending = False
        deferred_by_plugin = False
        for idx, item in enumerate(candidates):
            if idx > 0:
                now = float(self.wall_clock())
                sample = self.load_sampler.sample()
            pid = item["id"]
            name = item["name"]
            from_ver = item["fromVersion"]
            to_ver = item["toVersion"]
            target_key = f"plugin:{pid}"

            idle_ok, idle_reason, cooldown = self._current_idle_evaluation(now=now, sample=sample)
            if not idle_ok:
                remaining_pending = True
                deferred_by_plugin = False
                with self._lock:
                    changed = False
                    if self._state.get("pendingExecutionNotBefore") is not None:
                        self._state["pendingExecutionNotBefore"] = None
                        changed = True
                    if self._append_history_locked(
                        target_type="plugin",
                        target_id=pid,
                        target_name=name,
                        from_version=from_ver,
                        to_version=to_ver,
                        status="deferred",
                        reason=idle_reason,
                        dedup_key=target_key,
                    ):
                        changed = True
                    if changed:
                        self._persist_state_locked()
                break

            probe = self.plugin_health_prober(pid)
            last_act = probe.get("lastUserActivityAt")
            user_recent = bool(last_act is not None and (now - float(last_act)) < cooldown)
            if probe.get("deferUpdate") or user_recent:
                remaining_pending = True
                deferred_by_plugin = True
                defer_reason = str(probe.get("deferReason") or f"插件「{name}」当前正在使用中")
                with self._lock:
                    if self._append_history_locked(
                        target_type="plugin",
                        target_id=pid,
                        target_name=name,
                        from_version=from_ver,
                        to_version=to_ver,
                        status="deferred",
                        reason=defer_reason,
                        dedup_key=target_key,
                    ):
                        self._persist_state_locked()
                continue

            def _run_install(op_id: str, *, _pid: str = pid, _src: str = item["sourceId"]) -> dict[str, Any]:
                with self._acquire_deploy_lock():
                    if self.online_catalog:
                        return self.distribution.install_online(
                            _pid,
                            clean_mode="none",
                            source_id=_src,
                            operation_id=op_id,
                            progress=self.operation_coordinator.update_progress,
                        )
                    return self.installer.install(_pid, clean_mode="none")

            try:
                log_utils.log_event(
                    self._logger,
                    logging.INFO,
                    "auto_update_triggered",
                    target=pid,
                    from_version=from_ver,
                    to_version=to_ver,
                    persist=True,
                )
                _status_code, op_res = self.operation_coordinator.run_operation(
                    kind="plugin_install",
                    target=pid,
                    resource_key=target_key,
                    lock_scopes=[target_key, "host:lifecycle"],
                    title=f"自动更新插件 {name}",
                    initial_stage="queued" if self.online_catalog else "installing",
                    runner_fn=_run_install,
                    error_mapper=lambda exc: (getattr(exc, "status_code", None) or 500,
                                              getattr(exc, "code", None) or "PLUGIN_INSTALL_FAILED",
                                              "插件自动更新失败，请查看 Hub 日志。"),
                    wait_timeout_sec=None,
                )
            except OperationConflictError:
                remaining_pending = True
                deferred_by_plugin = True
                continue
            except (HubError, SecurityBoundaryError) as exc:
                err_code = str(getattr(exc, "code", None) or "PLUGIN_INSTALL_FAILED")
                with self._lock:
                    self._record_failure_locked(
                        target_key=target_key,
                        target_type="plugin",
                        target_id=pid,
                        target_name=name,
                        from_version=from_ver,
                        to_version=to_ver,
                        error_code=err_code,
                        message="插件自动更新失败，请查看 Hub 日志。",
                    )
                    self._persist_state_locked()
            except Exception as exc:
                if getattr(exc, "code", None) == "DEPLOY_LOCKED":
                    remaining_pending = True
                    deferred_by_plugin = True
                    continue
                with self._lock:
                    self._record_failure_locked(
                        target_key=target_key,
                        target_type="plugin",
                        target_id=pid,
                        target_name=name,
                        from_version=from_ver,
                        to_version=to_ver,
                        error_code="PLUGIN_INSTALL_FAILED",
                        message="插件自动更新失败，请查看 Hub 日志。",
                    )
                    self._persist_state_locked()
            else:
                raw_ver = op_res.get("version") if isinstance(op_res, dict) else None
                installed_ver = raw_ver.strip() if isinstance(raw_ver, str) and raw_ver.strip() else to_ver
                if self.update_center is not None:
                    self.update_center.on_plugin_installed(pid, installed_ver)
                with self._lock:
                    self._state["failures"].pop(target_key, None)
                    self._append_history_locked(
                        target_type="plugin",
                        target_id=pid,
                        target_name=name,
                        from_version=from_ver,
                        to_version=installed_ver,
                        status="succeeded",
                        reason="空闲时段自动更新成功",
                    )
                    self._persist_state_locked()
                log_utils.log_event(
                    self._logger,
                    logging.INFO,
                    "auto_update_plugin_succeeded",
                    target=pid,
                    from_version=from_ver,
                    to_version=installed_ver,
                    persist=True,
                )

        if remaining_pending and deferred_by_plugin:
            with self._lock:
                self._state["pendingExecutionNotBefore"] = int(now + PLUGIN_DEFER_RETRY_SEC)
                self._persist_state_locked()
        return True if remaining_pending else (None if catalog_incomplete else False)

    def run_once(self) -> None:
        # A dispatched update can fail without restarting Hub. Reconcile that
        # terminal status even when the user has since disabled auto updates.
        self.reconcile_pending_hub_update()
        now = float(self.wall_clock())
        mono_now = float(self.monotonic_clock())
        if (
            self._last_profile_plugin_probe_mono is None
            or (mono_now - self._last_profile_plugin_probe_mono) >= PROFILE_PLUGIN_PROBE_INTERVAL_SEC
        ):
            self._refresh_plugin_activity(mono_now)
        sample = self.load_sampler.sample()
        self._last_load_sample = sample

        with self._lock:
            self._sample_profile_locked(now, sample)
            cfg = dict(self._config)
            enabled = bool(cfg["autoUpdateHub"] or cfg["autoUpdatePlugins"])
            if not enabled:
                if self._dirty_profile and (float(self.monotonic_clock()) - self._last_profile_persist_mono) >= PROFILE_PERSIST_INTERVAL_SEC:
                    self._persist_state_locked()
                return
            next_check = self._state.get("nextCheckAt")
            has_pending = self._state.get("pendingCheckDiscoveredAt") is not None
            due_for_check = next_check is None or now >= float(next_check)
            if not due_for_check and not has_pending:
                if self._dirty_profile and (float(self.monotonic_clock()) - self._last_profile_persist_mono) >= PROFILE_PERSIST_INTERVAL_SEC:
                    self._persist_state_locked()
                return
            if due_for_check:
                self._schedule_next_check_locked(now)
                self._persist_state_locked()
            not_before = self._state.get("pendingExecutionNotBefore")

        if not due_for_check and has_pending:
            if not_before is not None and now < float(not_before):
                with self._lock:
                    if self._dirty_profile and (float(self.monotonic_clock()) - self._last_profile_persist_mono) >= PROFILE_PERSIST_INTERVAL_SEC:
                        self._persist_state_locked()
                return
            idle_ok, _reason, _cooldown = self._current_idle_evaluation(now=now, sample=sample)
            if not idle_ok:
                with self._lock:
                    if self._dirty_profile and (float(self.monotonic_clock()) - self._last_profile_persist_mono) >= PROFILE_PERSIST_INTERVAL_SEC:
                        self._persist_state_locked()
                return
            if not_before is None:
                with self._lock:
                    if self._state.get("pendingExecutionNotBefore") is None:
                        jitter = max(0.0, float(self.rand_uniform(EXECUTION_JITTER_MIN_SEC, EXECUTION_JITTER_MAX_SEC)))
                        self._state["pendingExecutionNotBefore"] = int(now + jitter)
                        self._persist_state_locked()
                    not_before_now = float(self._state["pendingExecutionNotBefore"])
                if now < not_before_now:
                    return

        pending_hub = False
        if cfg["autoUpdateHub"]:
            started_or_failed, pending_hub = self._evaluate_hub_update(now=now, sample=sample)
            if started_or_failed:
                return

        pending_plugins = False
        if cfg["autoUpdatePlugins"] and not pending_hub:
            pending_plugins = self._evaluate_plugin_updates(
                now=now,
                sample=sample,
                include_third_party=bool(cfg["includeThirdPartySources"]),
            )

        with self._lock:
            if pending_hub is False and pending_plugins is False:
                changed = False
                if self._state.get("pendingCheckDiscoveredAt") is not None:
                    self._state["pendingCheckDiscoveredAt"] = None
                    changed = True
                if self._state.get("pendingExecutionNotBefore") is not None:
                    self._state["pendingExecutionNotBefore"] = None
                    changed = True
                if changed or (
                    self._dirty_profile
                    and (float(self.monotonic_clock()) - self._last_profile_persist_mono) >= PROFILE_PERSIST_INTERVAL_SEC
                ):
                    self._persist_state_locked()
            elif self._dirty_profile and (
                float(self.monotonic_clock()) - self._last_profile_persist_mono
            ) >= PROFILE_PERSIST_INTERVAL_SEC:
                self._persist_state_locked()

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.run_once()
            except Exception as exc:
                log_utils.log_event(
                    self._logger,
                    logging.ERROR,
                    "auto_updater_loop_error",
                    exc_type=type(exc).__name__,
                    exc_info=True,
                )
            self._wake_event.wait(timeout=self.tick_interval_sec)
            self._wake_event.clear()

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._wake_event.clear()
            self._thread = threading.Thread(target=self._loop, name="hub-auto-updater", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        with self._lock:
            if self._dirty_profile:
                try:
                    self._persist_state_locked()
                except OSError:
                    pass

    def status(self) -> dict[str, Any]:
        now = float(self.wall_clock())
        with self._lock:
            cfg = {
                "autoUpdateHub": bool(self._config["autoUpdateHub"]),
                "autoUpdatePlugins": bool(self._config["autoUpdatePlugins"]),
                "includeThirdPartySources": bool(self._config["includeThirdPartySources"]),
            }
            sample_hours = int(self._state.get("totalSampleHours") or 0)
            learning = self._profile.is_learning()
            window_hours = self._profile.window_hours()
            window_label = self._profile.window_label()
            last_check_at = self._state.get("lastCheckAt")
            next_check_at = self._state.get("nextCheckAt")
            history = copy.deepcopy(self._state.get("history") or [])
            paused_targets = [
                {
                    "targetKey": key,
                    "targetName": str(rec.get("targetName") or key),
                    "version": str(rec.get("version") or ""),
                    "reason": str(rec.get("reason") or ""),
                    "pausedAt": rec.get("pausedAt"),
                }
                for key, rec in sorted(self._state.get("failures", {}).items())
                if isinstance(rec, dict) and rec.get("paused") is True
            ]
            last_sample = self._last_load_sample
            enabled = cfg["autoUpdateHub"] or cfg["autoUpdatePlugins"]

        idle_ok, idle_reason, _ = self._current_idle_evaluation(now=now, sample=last_sample)
        if not enabled:
            summary_text = "自动更新未开启"
        elif history:
            latest = history[0]
            outcome_label = {
                "succeeded": "已自动更新至",
                "failed": "自动更新失败",
                "skipped": "已跳过自动更新",
                "deferred": "已推迟自动更新",
            }.get(str(latest.get("status") or ""), "已记录")
            ver_text = f" {latest.get('toVersion')}" if latest.get("toVersion") else ""
            summary_text = f"最近：{latest.get('targetName') or latest.get('targetId')} {outcome_label}{ver_text}"
        elif learning:
            summary_text = f"正在学习使用习惯，当前优先在 {window_label} 执行自动更新"
        else:
            summary_text = f"已识别偏好空闲时段 {window_label}"

        return {
            "config": cfg,
            "idleProfile": {
                "learning": learning,
                "sampleHours": sample_hours,
                "requiredSampleHours": REQUIRED_LEARNING_HOURS,
                "windowHours": window_hours,
                "windowLabel": window_label,
                "currentlyIdle": idle_ok,
                "idleReason": "" if idle_ok else idle_reason,
            },
            "lastCheckAt": last_check_at,
            "nextCheckAt": next_check_at,
            "summary": {
                "text": summary_text,
                "lastOutcome": history[0] if history else None,
            },
            "pausedTargets": paused_targets,
            "history": history,
        }

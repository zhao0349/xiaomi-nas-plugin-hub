"""Host load sampling, plugin healthz activity probing, and idle-window profile for AutoUpdater."""

from __future__ import annotations

import http.client
import json
import math
import re
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .native_entry import UnixConnection, plugin_socket_path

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

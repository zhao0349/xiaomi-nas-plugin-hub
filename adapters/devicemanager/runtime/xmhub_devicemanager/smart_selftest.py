"""Scheduled and on-demand SMART self-test orchestration and log parsing."""

from __future__ import annotations

import copy
import json
import logging
import re
import secrets
import threading
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from .common import (
    PHYSICAL_DISK_RE,
    _as_dict,
    _atomic_write_json,
    _default_cmd_runner,
    _dm_log,
    _parse_smart_power_state,
    _read_regular_file_bytes,
    copy_snapshot,
)

SMART_TEST_ACTIONS = ("short", "long", "abort")
SMART_SCHEDULE_FREQUENCIES = ("daily", "weekly", "monthly")
SMART_HISTORY_MAX_ITEMS = 100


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

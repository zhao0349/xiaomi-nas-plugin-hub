"""Shared low-level runtime helpers and vendored hub bootstrap for Device Manager."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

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
from hub.security import (
    SecurityBoundaryError,
    atomic_write_private_bytes as _hub_atomic_write_private_bytes,
    ensure_private_dir as _hub_ensure_private_dir,
    read_regular_file_bytes as _hub_read_regular_file_bytes,
)


COMMAND_TIMEOUT_RC = 124
PHYSICAL_DISK_RE = re.compile(r"^(?:sd[a-z]+|nvme\d+n\d+)$")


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
    try:
        _hub_atomic_write_private_bytes(path, payload, mode=mode)
    except SecurityBoundaryError as exc:
        raise OSError(str(exc)) from exc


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


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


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


def copy_snapshot(obj: dict[str, Any]) -> dict[str, Any]:
    return json.loads(json.dumps(obj))

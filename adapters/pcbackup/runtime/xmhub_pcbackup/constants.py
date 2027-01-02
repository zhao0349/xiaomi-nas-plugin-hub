"""Constants, logging helper, and pure validators for PC Backup (`xmhub_pcbackup`)."""

from __future__ import annotations

import functools
import re
from collections.abc import Callable
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

from hub.security import SecurityBoundaryError

try:
    from hub import log_utils as _pcb_log_utils
except ImportError:  # pragma: no cover - isolated fallback
    _pcb_log_utils = None  # type: ignore[assignment]

if TYPE_CHECKING:
    from .backend import PcBackupBackend

def _pcb_log(level: int, event: str, *, persist: bool = False, **fields: Any) -> None:
    if _pcb_log_utils is not None:
        _pcb_log_utils.log_event(_pcb_log_utils.get_service_logger("pcbackup"), level, event, persist=persist, **fields)


PCBACKUP_PROTOCOL_VERSION = 1
PAIRING_TTL_SEC = 600
MAX_PAIRINGS = 16
MAX_DEVICES = 32
MAX_AUTHORIZED_SOURCES = 64
DEVICE_ONLINE_WINDOW_SEC = 90
COMMAND_IDLE_TTL_SEC = 600
SESSION_MAX_AGE_SEC = 7 * 24 * 3600

PCBACKUP_COMPANION_ALLOWED_ROUTES: frozenset[tuple[str, str]] = frozenset({
    ("POST", "/api/companion/exchange"),
    ("POST", "/api/companion/heartbeat"),
    ("GET", "/api/companion/jobs"),
    ("GET", "/api/jobs/session"),
    ("POST", "/api/jobs/plan"),
    ("POST", "/api/jobs/chunk"),
    ("POST", "/api/jobs/commit"),
    ("POST", "/api/companion/job-state"),
})

VALID_JOB_PHASES: frozenset[str] = frozenset({
    "queued",
    "scanning",
    "hashing",
    "planning",
    "transferring",
    "retrying",
    "resuming",
    "confirming",
    "completed",
    "completed_with_warnings",
    "failed",
    "paused",
})

SCHEDULE_LABELS: dict[str, str] = {
    "manual": "仅手动触发增量同步",
    "15m": "每 15 分钟增量同步",
    "1h": "每 1 小时增量同步",
    "6h": "每 6 小时增量同步",
    "24h": "每 24 小时增量同步",
}
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


def _safe_int(value: Any, default: int | None = 0) -> int | None:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def format_bytes_human(num_bytes: int) -> str:
    val = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            return f"{int(val)} B" if unit == "B" else f"{val:.2f} {unit}"
        val /= 1024.0
    return f"{val:.2f} TB"


def validate_backup_rel_path(raw_rel: Any) -> str:
    if not isinstance(raw_rel, str):
        raise SecurityBoundaryError("INVALID_REL_PATH", "备份相对路径必须为字符串", int(HTTPStatus.BAD_REQUEST))
    cleaned = raw_rel.replace("\\", "/")
    try:
        encoded_full = cleaned.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise SecurityBoundaryError(
            "INVALID_REL_PATH",
            "备份文件相对路径包含无效的 UTF-8 代理字符",
            int(HTTPStatus.BAD_REQUEST),
        ) from exc
    if (
        not cleaned
        or len(cleaned) > 512
        or len(encoded_full) > 1024
        or "\x00" in cleaned
        or any(ord(c) < 32 or ord(c) == 127 for c in cleaned)
        or cleaned.startswith("/")
        or re.match(r"^[A-Za-z]:", cleaned)
    ):
        raise SecurityBoundaryError(
            "INVALID_REL_PATH",
            "备份文件相对路径格式非法、超出长度上限或使用了受保护的 .del 后缀",
            int(HTTPStatus.BAD_REQUEST),
        )
    raw_parts = cleaned.split("/")
    if (
        not raw_parts
        or any(seg in (".", "..") for seg in raw_parts)
        or any(seg in RESERVED_PCBACKUP_STAGING_NAMES for seg in raw_parts)
    ):
        raise SecurityBoundaryError("REL_PATH_TRAVERSAL_DENIED", "备份文件相对路径禁止包含 .. 或保留暂存目录")
    if any(seg == "" or seg.endswith(".del") or len(seg.encode("utf-8")) > 255 for seg in raw_parts):
        raise SecurityBoundaryError(
            "INVALID_REL_PATH",
            "备份文件相对路径格式非法、单段超出 255 字节上限或使用了受保护的 .del 后缀",
            int(HTTPStatus.BAD_REQUEST),
        )
    return "/".join(raw_parts)


PCBACKUP_STAGING_DIRNAME = ".xiaomi-pcbackup-staging"
PCBACKUP_VERSIONS_DIRNAME = ".xiaomi-pcbackup-versions"
PCBACKUP_VERSIONS_INDEX_FILENAME = "index.json"
RESERVED_PCBACKUP_STAGING_NAMES = frozenset({
    ".pcbackup-staging",
    PCBACKUP_STAGING_DIRNAME,
    PCBACKUP_VERSIONS_DIRNAME,
    ".xiaomi-plugin-hub-staging",
})
SAFE_STATE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")
SAFE_VERSION_ID_RE = re.compile(r"^v[0-9]{1,12}-[0-9]{1,16}-[0-9a-f]{12}$")

VALID_RETENTION_MODES: frozenset[str] = frozenset({"off", "count", "days"})
DEFAULT_RETENTION_MAX_VERSIONS = 10
DEFAULT_RETENTION_DAYS = 30
MAX_RETENTION_VERSIONS = 1000
MAX_RETENTION_DAYS = 3650


def normalize_retention_policy(raw: Any) -> dict[str, Any]:
    """Normalize persisted or missing retentionPolicy into a safe backward-compatible dict."""
    if not isinstance(raw, dict):
        return {
            "mode": "off",
            "maxVersions": DEFAULT_RETENTION_MAX_VERSIONS,
            "retentionDays": DEFAULT_RETENTION_DAYS,
        }
    mode = str(raw.get("mode") or "off").strip().lower()
    if mode not in VALID_RETENTION_MODES:
        mode = "off"
    max_versions = _safe_int(raw.get("maxVersions"), DEFAULT_RETENTION_MAX_VERSIONS)
    if max_versions is None or max_versions < 1:
        max_versions = DEFAULT_RETENTION_MAX_VERSIONS
    max_versions = min(MAX_RETENTION_VERSIONS, max_versions)
    retention_days = _safe_int(raw.get("retentionDays"), DEFAULT_RETENTION_DAYS)
    if retention_days is None or retention_days < 1:
        retention_days = DEFAULT_RETENTION_DAYS
    retention_days = min(MAX_RETENTION_DAYS, retention_days)
    return {
        "mode": mode,
        "maxVersions": max_versions,
        "retentionDays": retention_days,
    }


def validate_retention_policy(raw: Any) -> dict[str, Any]:
    """Strictly validate user-supplied retentionPolicy payloads."""
    if raw is None:
        return normalize_retention_policy(None)
    if not isinstance(raw, dict):
        raise SecurityBoundaryError(
            "INVALID_RETENTION_POLICY",
            "保留策略必须为 JSON 对象",
            int(HTTPStatus.BAD_REQUEST),
        )
    allowed = {"mode", "maxVersions", "retentionDays"}
    unknown = set(raw.keys()) - allowed
    if unknown:
        raise SecurityBoundaryError(
            "INVALID_RETENTION_POLICY",
            f"保留策略包含不支持的字段: {', '.join(sorted(unknown))}",
            int(HTTPStatus.BAD_REQUEST),
        )
    mode = raw.get("mode")
    if not isinstance(mode, str) or mode.strip().lower() not in VALID_RETENTION_MODES:
        raise SecurityBoundaryError(
            "INVALID_RETENTION_POLICY",
            "保留策略模式仅支持 off、count 或 days",
            int(HTTPStatus.BAD_REQUEST),
        )
    mode_clean = mode.strip().lower()
    max_versions_raw = raw.get("maxVersions", DEFAULT_RETENTION_MAX_VERSIONS)
    if (
        not isinstance(max_versions_raw, int)
        or isinstance(max_versions_raw, bool)
        or max_versions_raw < 1
        or max_versions_raw > MAX_RETENTION_VERSIONS
    ):
        raise SecurityBoundaryError(
            "INVALID_RETENTION_POLICY",
            f"保留版本数量必须为 1 至 {MAX_RETENTION_VERSIONS} 之间的整数",
            int(HTTPStatus.BAD_REQUEST),
        )
    retention_days_raw = raw.get("retentionDays", DEFAULT_RETENTION_DAYS)
    if (
        not isinstance(retention_days_raw, int)
        or isinstance(retention_days_raw, bool)
        or retention_days_raw < 1
        or retention_days_raw > MAX_RETENTION_DAYS
    ):
        raise SecurityBoundaryError(
            "INVALID_RETENTION_POLICY",
            f"保留天数必须为 1 至 {MAX_RETENTION_DAYS} 之间的整数",
            int(HTTPStatus.BAD_REQUEST),
        )
    return {
        "mode": mode_clean,
        "maxVersions": max_versions_raw,
        "retentionDays": retention_days_raw,
    }


def format_retention_label(policy: dict[str, Any]) -> str:
    norm = normalize_retention_policy(policy)
    if norm["mode"] == "count":
        return f"保留最近 {norm['maxVersions']} 个历史版本"
    if norm["mode"] == "days":
        return f"保留 {norm['retentionDays']} 天内历史版本"
    return "未开启历史版本"


def _tracked_transfer_call(fn: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(fn)
    def wrapper(self: PcBackupBackend, *args: Any, **kwargs: Any) -> Any:
        raw_job_id = kwargs.get("job_id")
        job_id = raw_job_id if isinstance(raw_job_id, str) and raw_job_id else None
        now_start = float(self.wall_clock())
        with self._transfer_guard_lock:
            self._active_transfer_calls += 1
            self._last_transfer_activity_at = now_start
            if job_id is not None:
                self._active_transfer_calls_by_job[job_id] = self._active_transfer_calls_by_job.get(job_id, 0) + 1
                self._last_transfer_activity_by_job[job_id] = now_start
        try:
            return fn(self, *args, **kwargs)
        finally:
            now_end = float(self.wall_clock())
            with self._transfer_guard_lock:
                self._active_transfer_calls = max(0, self._active_transfer_calls - 1)
                self._last_transfer_activity_at = now_end
                if job_id is not None:
                    remaining = self._active_transfer_calls_by_job.get(job_id, 0) - 1
                    if remaining > 0:
                        self._active_transfer_calls_by_job[job_id] = remaining
                    else:
                        self._active_transfer_calls_by_job.pop(job_id, None)
                    self._last_transfer_activity_by_job[job_id] = now_end

    return wrapper


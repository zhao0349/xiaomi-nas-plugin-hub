"""First-party zero-trust NAS backend for PC Incremental Backup (`pcbackup`).

Responsibilities (NAS side ONLY):
- Strictly prohibits `/api/select-folder` on the NAS origin (preventing cross-device path footguns).
- Anchors `nasTargetPath` inside the owner's external data pool via `DataPoolSandbox`.
- Issues short-lived single-use pairing codes and per-device long-lived opaque companion tokens.
- Implements batched & resumable incremental upload with idempotent chunk replay, SHA-256 verification,
  atomic target replacement, and non-destructive defaults.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import copy
import errno
import functools
import hashlib
import json
import logging
import os
import re
import secrets
import socket
import stat
import threading
import time
import urllib.parse
from http import HTTPStatus
from pathlib import Path, PurePosixPath
from collections.abc import Callable, Iterable
from typing import Any

from ..security import (
    DataPoolSandbox,
    SecurityBoundaryError,
    ZeroTrustPluginHTTPServer,
    ZeroTrustPluginRequestHandler,
    atomic_write_private_bytes,
    ensure_private_dir,
    load_native_access_and_proxy_token,
    leaf_certificate_sha256,
    read_private_json,
    read_regular_file_bytes,
    sigterm_shutdown_context,
)

try:
    from .. import log_utils as _pcb_log_utils
except ImportError:  # pragma: no cover - isolated fallback
    _pcb_log_utils = None  # type: ignore[assignment]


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


class PcBackupBackend:
    """Zero-trust incremental backup engine running on the Xiaomi NAS."""

    MAX_CHUNK_BYTES = 8 * 1024 * 1024
    STREAM_BUFFER_BYTES = 65536
    MAX_STATE_JSON_BYTES = 48 * 1024 * 1024
    MAX_COMMIT_JOURNAL_BYTES = 48 * 1024 * 1024
    MANIFEST_DELTA_MAX_BYTES = 1 * 1024 * 1024
    MANIFEST_DELTA_MAX_ENTRIES = 5000
    CHECKPOINT_FLUSH_BYTES = 16 * 1024 * 1024
    CHECKPOINT_FLUSH_SEC = 5.0
    MAX_CONCURRENT_HEAVY_IO = 2
    _COMMIT_JOURNAL_KEYS = (
        "commitStarted",
        "commitGeneration",
        "excludedRelPaths",
        "deletePlan",
        "dirDeletePlan",
        "archivedDeletes",
        "archivedDirDeletes",
        "archivedVersions",
        "publishedFiles",
        "zeroPublishIntents",
    )

    def __init__(
        self,
        *,
        state_dir: Path,
        pool_mount: Path,
        owner_id: str = "u10001",
        wall_clock: Callable[[], float] = time.time,
        require_pool_ready: bool = True,
        require_pool_mount: bool = False,
        mount_checker: Callable[[Path], bool] = os.path.ismount,
        free_space_reader: Callable[[Path], tuple[int, int] | None] | None = None,
        min_free_reserve_bytes: int | None = None,
        max_concurrent_heavy_io: int = MAX_CONCURRENT_HEAVY_IO,
        command_idle_ttl_sec: int = COMMAND_IDLE_TTL_SEC,
    ) -> None:
        self.state_dir = ensure_private_dir(state_dir, mode=0o700)
        self.manifests_dir = ensure_private_dir(self.state_dir / "manifests", mode=0o700)
        self.sessions_dir = ensure_private_dir(self.state_dir / "sessions", mode=0o700)
        self.state_file = self.state_dir / "pcbackup-jobs.json"
        self.sandbox = DataPoolSandbox(
            pool_mount=pool_mount,
            owner_id=owner_id,
            require_ready=require_pool_ready,
            require_mount=require_pool_mount,
            mount_checker=mount_checker,
            free_space_reader=free_space_reader,
            min_free_reserve_bytes=min_free_reserve_bytes,
        )
        self.wall_clock = wall_clock
        self.command_idle_ttl_sec = max(1, int(command_idle_ttl_sec))
        self._lock = threading.RLock()
        self._job_locks_guard = threading.Lock()
        self._job_locks: dict[str, list[Any]] = {}
        self._heavy_io_sem = threading.BoundedSemaphore(max(1, int(max_concurrent_heavy_io)))
        self._orphan_cleanup_lock = threading.Lock()
        self._manifests: dict[str, dict[str, dict[str, Any]]] = {}
        self._manifest_delta_bytes: dict[str, int] = {}
        self._manifest_delta_entries: dict[str, int] = {}
        self._manifest_base_hash: dict[str, str | None] = {}
        self._manifest_encoded_meta: dict[str, tuple[int, int]] = {}
        self._tombstones: dict[str, dict[str, Any]] = {}
        self._versions: dict[str, dict[str, list[dict[str, Any]]]] = {}
        self._sessions: dict[str, dict[str, Any]] = {}
        self._session_flush_meta: dict[str, tuple[int, float]] = {}
        self._session_dirty_parts: dict[str, set[Path]] = {}
        self._device_last_seen_mem: dict[str, int] = {}
        self._live_job_overlay: dict[str, dict[str, Any]] = {}
        self._transfer_guard_lock = threading.Lock()
        self._active_transfer_calls = 0
        self._last_transfer_activity_at: float | None = None
        self._active_transfer_calls_by_job: dict[str, int] = {}
        self._last_transfer_activity_by_job: dict[str, float] = {}
        self._state = self._load_state()
        if self._reclaim_orphan_staging_locked():
            self._persist_locked()

    @contextlib.contextmanager
    def _job_lock(self, job_id: str):
        """Acquire a per-job reentrant lock.

        Strict lock order: `_job_lock(job_id)` -> `_heavy_io_sem` -> `_lock`.
        Never acquire `_job_lock` while holding `_lock`.
        """
        with self._job_locks_guard:
            entry = self._job_locks.get(job_id)
            if entry is None:
                entry = [threading.RLock(), 0]
                self._job_locks[job_id] = entry
            entry[1] += 1
            lock = entry[0]
        try:
            with lock:
                yield
        finally:
            with self._job_locks_guard:
                entry[1] -= 1
                if entry[1] <= 0 and self._job_locks.get(job_id) is entry:
                    self._job_locks.pop(job_id, None)

    @contextlib.contextmanager
    def _job_locks_ordered(self, job_ids: Iterable[str]):
        """Acquire multiple per-job locks in deterministic ascending order to prevent deadlocks."""
        ordered_ids = sorted({str(jid) for jid in job_ids if isinstance(jid, str) and jid})
        with contextlib.ExitStack() as stack:
            for jid in ordered_ids:
                stack.enter_context(self._job_lock(jid))
            yield

    def update_readiness(self) -> tuple[bool, str]:
        with self._transfer_guard_lock:
            active_calls = self._active_transfer_calls
            last_at = self._last_transfer_activity_at
        if active_calls > 0:
            return True, "正在执行 PC 增量备份传输"
        now = float(self.wall_clock())
        with self._lock:
            jobs = self._state.get("jobs") or []
            transferring = any(
                isinstance(j, dict) and j.get("status") in ("transferring", "confirming")
                for j in jobs
            )
        if transferring and last_at is not None and (now - last_at) < 180.0:
            return True, "PC 增量备份传输尚未结束"
        return False, ""

    @property
    def staging_root(self) -> Path:
        return self.sandbox.pool_staging_dir("pcbackup")

    def _pool_staging_root(self) -> Path:
        return self.sandbox.ensure_pool_staging_dir("pcbackup", mode=0o700)

    @staticmethod
    def _verify_existing_target_staging_root(host_target_root: Path) -> Path | None:
        staging_root = host_target_root / PCBACKUP_STAGING_DIRNAME
        try:
            lst = os.lstat(staging_root)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise SecurityBoundaryError("STAGING_DIR_UNACCESSIBLE", "无法访问备份目标暂存目录") from exc
        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
            raise SecurityBoundaryError("SYMLINK_ESCAPE_DENIED", "备份目标暂存路径不允许为符号链接或非常规目录")
        return staging_root

    @staticmethod
    def _ensure_target_staging_root(host_target_root: Path) -> Path:
        try:
            target_lst = os.lstat(host_target_root)
        except OSError as exc:
            raise SecurityBoundaryError("TARGET_DIR_UNAVAILABLE", "备份目标目录不可访问") from exc
        if stat.S_ISLNK(target_lst.st_mode) or not stat.S_ISDIR(target_lst.st_mode):
            raise SecurityBoundaryError("SYMLINK_ESCAPE_DENIED", "备份目标根目录不允许为符号链接或非常规目录")
        return ensure_private_dir(host_target_root / PCBACKUP_STAGING_DIRNAME, mode=0o700)

    def _target_session_staging_dir(
        self,
        host_target_root: Path,
        session_id: str,
        *,
        create: bool = True,
    ) -> Path | None:
        if not SAFE_STATE_ID_RE.fullmatch(session_id):
            raise SecurityBoundaryError("SESSION_NOT_FOUND", "同步会话标识格式非法", int(HTTPStatus.BAD_REQUEST))
        if create:
            root = self._ensure_target_staging_root(host_target_root)
            return ensure_private_dir(root / session_id, mode=0o700)
        root = self._verify_existing_target_staging_root(host_target_root)
        if root is None:
            return None
        cand = root / session_id
        try:
            lst = os.lstat(cand)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise SecurityBoundaryError("STAGING_DIR_UNACCESSIBLE", "无法访问会话暂存目录") from exc
        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
            raise SecurityBoundaryError("SYMLINK_ESCAPE_DENIED", "会话暂存目录不允许为符号链接或非常规目录")
        return cand

    def _locate_existing_session_staging_dir(
        self,
        host_target_root: Path | None,
        session_id: str,
    ) -> Path | None:
        if not SAFE_STATE_ID_RE.fullmatch(session_id):
            return None
        if host_target_root is not None:
            local_dir = self._target_session_staging_dir(host_target_root, session_id, create=False)
            if local_dir is not None:
                return local_dir
        try:
            pool_staging = self.sandbox.verify_existing_pool_staging_dir("pcbackup")
        except SecurityBoundaryError:
            pool_staging = None
        if pool_staging is not None:
            cand = pool_staging / session_id
            try:
                lst = os.lstat(cand)
            except OSError:
                return None
            if not stat.S_ISLNK(lst.st_mode) and stat.S_ISDIR(lst.st_mode):
                return cand
        return None

    def _resolve_session_target_logical_locked(
        self,
        session_id: str,
        explicit_target: str | None = None,
    ) -> str | None:
        if isinstance(explicit_target, str) and explicit_target.strip():
            return explicit_target.strip()
        sess = self._sessions.get(session_id)
        if isinstance(sess, dict):
            nas_tp = sess.get("nasTargetPath")
            if isinstance(nas_tp, str) and nas_tp.strip():
                return nas_tp.strip()
            jid = sess.get("jobId")
            if isinstance(jid, str):
                for j in self._state.get("jobs") or []:
                    if j.get("id") == jid and isinstance(j.get("nasTargetPath"), str):
                        return str(j["nasTargetPath"])
        pending_targets = self._state.get("pendingStagingTargets")
        if isinstance(pending_targets, dict):
            mapped = pending_targets.get(session_id)
            if isinstance(mapped, str) and mapped.strip():
                return mapped.strip()
        return None

    @classmethod
    def _write_bounded_json(cls, path: Path, payload: Any) -> None:
        encoded = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        if len(encoded) > cls.MAX_STATE_JSON_BYTES:
            raise SecurityBoundaryError(
                "MANIFEST_TOO_LARGE",
                "备份元数据序列化体积超出安全持久化上限",
                int(HTTPStatus.BAD_REQUEST),
            )
        atomic_write_private_bytes(path, encoded, mode=0o600)

    @classmethod
    def _read_bounded_json(cls, path: Path, default: Any = None) -> Any:
        return read_private_json(path, default=default, max_bytes=cls.MAX_STATE_JSON_BYTES)

    @classmethod
    def _write_commit_journal_json(cls, path: Path, payload: Any) -> None:
        encoded = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        if len(encoded) > cls.MAX_COMMIT_JOURNAL_BYTES:
            raise SecurityBoundaryError(
                "MANIFEST_TOO_LARGE",
                "备份提交日志序列化体积超出安全持久化上限",
                int(HTTPStatus.BAD_REQUEST),
            )
        atomic_write_private_bytes(path, encoded, mode=0o600)

    @classmethod
    def _read_commit_journal_json(cls, path: Path, default: Any = None) -> Any:
        return read_private_json(path, default=default, max_bytes=cls.MAX_COMMIT_JOURNAL_BYTES)

    @classmethod
    def _extract_session_commit_doc(cls, sess: dict[str, Any]) -> dict[str, Any]:
        raw_excluded = sess.get("excludedRelPaths")
        return {
            "commitStarted": bool(sess.get("commitStarted", False)),
            "commitGeneration": _safe_int(sess.get("commitGeneration"), None),
            "excludedRelPaths": (
                [p for p in raw_excluded if isinstance(p, str)] if isinstance(raw_excluded, list) else []
            ),
            "deletePlan": dict(sess.get("deletePlan")) if isinstance(sess.get("deletePlan"), dict) else {},
            "dirDeletePlan": dict(sess.get("dirDeletePlan")) if isinstance(sess.get("dirDeletePlan"), dict) else {},
            "archivedDeletes": (
                dict(sess.get("archivedDeletes")) if isinstance(sess.get("archivedDeletes"), dict) else {}
            ),
            "archivedDirDeletes": (
                dict(sess.get("archivedDirDeletes"))
                if isinstance(sess.get("archivedDirDeletes"), dict)
                else {}
            ),
            "archivedVersions": (
                dict(sess.get("archivedVersions"))
                if isinstance(sess.get("archivedVersions"), dict)
                else {}
            ),
            "publishedFiles": (
                dict(sess.get("publishedFiles")) if isinstance(sess.get("publishedFiles"), dict) else {}
            ),
            "zeroPublishIntents": (
                dict(sess.get("zeroPublishIntents")) if isinstance(sess.get("zeroPublishIntents"), dict) else {}
            ),
        }

    def _manifest_file(self, job_id: str) -> Path:
        if not SAFE_STATE_ID_RE.fullmatch(job_id):
            raise SecurityBoundaryError("JOB_NOT_FOUND", "备份任务标识格式非法", int(HTTPStatus.BAD_REQUEST))
        return self.manifests_dir / f"{job_id}.json"

    def _manifest_delta_file(self, job_id: str) -> Path:
        if not SAFE_STATE_ID_RE.fullmatch(job_id):
            raise SecurityBoundaryError("JOB_NOT_FOUND", "备份任务标识格式非法", int(HTTPStatus.BAD_REQUEST))
        return self.manifests_dir / f"{job_id}-delta.jsonl"

    @classmethod
    def _append_manifest_delta_bytes(cls, path: Path, payload: bytes, confirmed_size: int) -> int:
        ensure_private_dir(path.parent, mode=0o700)
        try:
            existing = os.lstat(path)
            if stat.S_ISLNK(existing.st_mode) or stat.S_ISDIR(existing.st_mode):
                raise SecurityBoundaryError(
                    "UNSAFE_TARGET_FILE",
                    "拒绝覆盖符号链接或目录目标",
                )
        except FileNotFoundError:
            pass
        if confirmed_size + len(payload) > cls.MAX_STATE_JSON_BYTES:
            raise SecurityBoundaryError(
                "MANIFEST_TOO_LARGE",
                "备份元数据增量日志体积超出安全持久化上限",
                int(HTTPStatus.BAD_REQUEST),
            )
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_APPEND
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        if hasattr(os, "O_BINARY"):
            flags |= getattr(os, "O_BINARY")
        fd = os.open(path, flags, 0o600)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise SecurityBoundaryError(
                    "UNSAFE_TARGET_FILE",
                    "拒绝写入非常规增量日志文件",
                )
            if st.st_size < confirmed_size:
                raise SecurityBoundaryError(
                    "CORRUPTED_STATE_JSON", "增量日志缺少已确认的记录", int(HTTPStatus.INTERNAL_SERVER_ERROR)
                )
            if st.st_size > confirmed_size:
                # An earlier write/fsync failed. Never append after its unconfirmed suffix.
                os.ftruncate(fd, confirmed_size)
            if os.name != "nt" and hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            written = 0
            while written < len(payload):
                n = os.write(fd, payload[written:])
                if n <= 0:
                    raise OSError("short write while appending manifest delta")
                written += n
            os.fsync(fd)
            final_size = int(os.fstat(fd).st_size)
        finally:
            os.close(fd)
        if os.name == "nt":
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        return final_size

    def _unlink_manifest_delta_locked(self, job_id: str) -> None:
        if SAFE_STATE_ID_RE.fullmatch(job_id):
            delta_path = self._manifest_delta_file(job_id)
            if delta_path.is_file() and not delta_path.is_symlink():
                delta_path.unlink(missing_ok=True)
        self._manifest_delta_bytes.pop(job_id, None)
        self._manifest_delta_entries.pop(job_id, None)

    def _write_manifest_snapshot_locked(
        self, job_id: str, manifest: dict[str, dict[str, Any]]
    ) -> None:
        self._write_bounded_json(self._manifest_file(job_id), manifest)
        self._manifest_base_hash.pop(job_id, None)
        self._manifest_encoded_meta.pop(job_id, None)
        self._unlink_manifest_delta_locked(job_id)

    def _compact_manifest_locked(self, job_id: str) -> bool:
        delta_path = self._manifest_delta_file(job_id)
        has_delta = (
            self._manifest_delta_bytes.get(job_id, 0) > 0
            or self._manifest_delta_entries.get(job_id, 0) > 0
            or delta_path.exists()
            or delta_path.is_symlink()
        )
        if not has_delta:
            return False
        manifest = self._manifests.get(job_id)
        if not isinstance(manifest, dict):
            manifest = {}
            self._manifests[job_id] = manifest
        self._write_manifest_snapshot_locked(job_id, manifest)
        return True

    def _read_manifest_snapshot_with_hash(
        self, job_id: str
    ) -> tuple[dict[str, dict[str, Any]], str | None]:
        path = self._manifest_file(job_id)
        if not path.exists() and not path.is_symlink():
            return {}, None
        raw = read_regular_file_bytes(path, max_bytes=self.MAX_STATE_JSON_BYTES)
        try:
            loaded = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SecurityBoundaryError(
                "CORRUPTED_STATE_JSON",
                "敏感状态配置文件内容损坏或编码无效，系统已拒绝静默降级或覆盖",
                int(HTTPStatus.INTERNAL_SERVER_ERROR),
            ) from exc
        base_sha = hashlib.sha256(raw).hexdigest()
        return (loaded if isinstance(loaded, dict) else {}), base_sha

    def _manifest_base_hash_locked(self, job_id: str) -> str | None:
        if job_id in self._manifest_base_hash:
            return self._manifest_base_hash[job_id]
        manifest_path = self._manifest_file(job_id)
        if not manifest_path.exists() and not manifest_path.is_symlink():
            self._manifest_base_hash[job_id] = None
            return None
        raw = read_regular_file_bytes(manifest_path, max_bytes=self.MAX_STATE_JSON_BYTES)
        digest = hashlib.sha256(raw).hexdigest()
        self._manifest_base_hash[job_id] = digest
        return digest

    @staticmethod
    def _manifest_entry_encoded_bytes(rel: str, entry: dict[str, Any]) -> int:
        return (
            len(json.dumps(rel, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            + 1
            + len(json.dumps(entry, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        )

    def _current_manifest_encoded_meta_locked(
        self, job_id: str, committed_prev: dict[str, dict[str, Any]]
    ) -> tuple[int, int]:
        count = len(committed_prev)
        cached = self._manifest_encoded_meta.get(job_id)
        if cached is not None and cached[0] == count:
            return cached
        if count == 0:
            meta = (0, 3)
        else:
            encoded_len = len(
                (json.dumps(committed_prev, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
            )
            meta = (count, encoded_len)
        self._manifest_encoded_meta[job_id] = meta
        return meta

    def _project_manifest_encoded_meta_locked(
        self,
        job_id: str,
        committed_prev: dict[str, dict[str, Any]],
        delta_set: dict[str, dict[str, Any]],
        delta_remove: list[str],
    ) -> tuple[int, int]:
        cur_count, cur_bytes = self._current_manifest_encoded_meta_locked(job_id, committed_prev)
        new_count = cur_count
        byte_delta = 0
        removed_seen: set[str] = set()
        for rem in delta_remove:
            if rem in removed_seen or rem in delta_set:
                continue
            removed_seen.add(rem)
            old_entry = committed_prev.get(rem)
            if old_entry is not None:
                byte_delta -= self._manifest_entry_encoded_bytes(rem, old_entry)
                new_count -= 1
        for rel, new_entry in delta_set.items():
            old_entry = committed_prev.get(rel)
            if old_entry is not None:
                byte_delta += (
                    self._manifest_entry_encoded_bytes(rel, new_entry)
                    - self._manifest_entry_encoded_bytes(rel, old_entry)
                )
            else:
                byte_delta += self._manifest_entry_encoded_bytes(rel, new_entry)
                new_count += 1
        old_commas = max(0, cur_count - 1)
        new_commas = max(0, new_count - 1)
        projected_bytes = cur_bytes + byte_delta + (new_commas - old_commas)
        return new_count, projected_bytes

    def _replay_manifest_delta(
        self,
        job_id: str,
        manifest: dict[str, dict[str, Any]],
        *,
        cur_base_sha: str | None = None,
    ) -> tuple[int, int]:
        delta_path = self._manifest_delta_file(job_id)
        if not delta_path.exists() and not delta_path.is_symlink():
            return 0, 0
        raw = read_regular_file_bytes(delta_path, max_bytes=self.MAX_STATE_JSON_BYTES)
        if not raw:
            delta_path.unlink(missing_ok=True)
            return 0, 0
        missing_trailing_newline = not raw.endswith(b"\n")
        lines = raw.splitlines()
        while lines and not lines[-1].strip():
            lines.pop()
        applied_entries = 0
        valid_records = 0
        obsolete_records = 0
        truncated_tail = False
        for idx, raw_line in enumerate(lines):
            if not raw_line.strip():
                continue
            is_last = idx == len(lines) - 1
            try:
                rec = json.loads(raw_line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                if is_last:
                    truncated_tail = True
                    _pcb_log(logging.WARNING, "pcbackup_delta_truncated_tail", job_id=job_id)
                    break
                raise SecurityBoundaryError(
                    "CORRUPTED_STATE_JSON",
                    "备份增量日志文件损坏，系统已拒绝静默降级或覆盖",
                    int(HTTPStatus.INTERNAL_SERVER_ERROR),
                ) from exc
            if not isinstance(rec, dict):
                if is_last:
                    truncated_tail = True
                    _pcb_log(logging.WARNING, "pcbackup_delta_truncated_tail", job_id=job_id)
                    break
                raise SecurityBoundaryError(
                    "CORRUPTED_STATE_JSON",
                    "备份增量日志记录格式损坏，系统已拒绝静默降级或覆盖",
                    int(HTTPStatus.INTERNAL_SERVER_ERROR),
                )
            has_base_sha = "baseSha256" in rec
            rec_base_sha = rec.get("baseSha256")
            if (
                has_base_sha
                and cur_base_sha is not None
                and (rec_base_sha is None or isinstance(rec_base_sha, str))
                and rec_base_sha != cur_base_sha
            ):
                obsolete_records += 1
                continue
            valid_records += 1
            raw_remove = rec.get("remove")
            if isinstance(raw_remove, list):
                for rel in raw_remove:
                    if isinstance(rel, str):
                        manifest.pop(rel, None)
                        applied_entries += 1
            raw_set = rec.get("set")
            if isinstance(raw_set, dict):
                for rel, entry in raw_set.items():
                    if isinstance(rel, str) and isinstance(entry, dict):
                        manifest[rel] = entry
                        applied_entries += 1
        if obsolete_records > 0 and valid_records == 0:
            self._unlink_manifest_delta_locked(job_id)
            return 0, 0
        if truncated_tail or missing_trailing_newline:
            if missing_trailing_newline and not truncated_tail:
                _pcb_log(logging.WARNING, "pcbackup_delta_missing_newline", job_id=job_id)
            self._write_manifest_snapshot_locked(job_id, manifest)
            return 0, 0
        return applied_entries, len(raw)

    def _tombstones_file(self, job_id: str) -> Path:
        if not SAFE_STATE_ID_RE.fullmatch(job_id):
            raise SecurityBoundaryError("JOB_NOT_FOUND", "备份任务标识格式非法", int(HTTPStatus.BAD_REQUEST))
        return self.manifests_dir / f"{job_id}-tombstones.json"

    def _versions_file(self, job_id: str) -> Path:
        if not SAFE_STATE_ID_RE.fullmatch(job_id):
            raise SecurityBoundaryError("JOB_NOT_FOUND", "备份任务标识格式非法", int(HTTPStatus.BAD_REQUEST))
        return self.manifests_dir / f"{job_id}-versions.json"

    def _restore_intent_file(self, job_id: str) -> Path:
        if not SAFE_STATE_ID_RE.fullmatch(job_id):
            raise SecurityBoundaryError("JOB_NOT_FOUND", "备份任务标识格式非法", int(HTTPStatus.BAD_REQUEST))
        return self.manifests_dir / f"{job_id}-restore.json"

    def _session_plan_file(self, session_id: str) -> Path:
        if not SAFE_STATE_ID_RE.fullmatch(session_id):
            raise SecurityBoundaryError("SESSION_NOT_FOUND", "同步会话标识格式非法", int(HTTPStatus.BAD_REQUEST))
        return self.sessions_dir / f"{session_id}-plan.json"

    def _session_offsets_file(self, session_id: str) -> Path:
        if not SAFE_STATE_ID_RE.fullmatch(session_id):
            raise SecurityBoundaryError("SESSION_NOT_FOUND", "同步会话标识格式非法", int(HTTPStatus.BAD_REQUEST))
        return self.sessions_dir / f"{session_id}-offsets.json"

    def _session_commit_file(self, session_id: str) -> Path:
        if not SAFE_STATE_ID_RE.fullmatch(session_id):
            raise SecurityBoundaryError("SESSION_NOT_FOUND", "同步会话标识格式非法", int(HTTPStatus.BAD_REQUEST))
        return self.sessions_dir / f"{session_id}-commit.json"

    def _load_state(self) -> dict[str, Any]:
        loaded = self._read_bounded_json(self.state_file, default=None)
        jobs_out: list[dict[str, Any]] = []

        if isinstance(loaded, dict) and isinstance(loaded.get("jobs"), list):
            for raw_job in loaded["jobs"]:
                if not isinstance(raw_job, dict) or not SAFE_STATE_ID_RE.fullmatch(str(raw_job.get("id") or "")):
                    continue
                job_copy = dict(raw_job)
                jid = str(job_copy["id"])
                manifest, base_sha = self._read_manifest_snapshot_with_hash(jid)
                self._manifest_base_hash[jid] = base_sha
                delta_entries, delta_bytes = self._replay_manifest_delta(
                    jid, manifest, cur_base_sha=base_sha
                )
                self._manifests[jid] = manifest
                if delta_entries > 0 or delta_bytes > 0:
                    self._manifest_delta_entries[jid] = delta_entries
                    self._manifest_delta_bytes[jid] = delta_bytes
                disk_tombs = self._read_bounded_json(self._tombstones_file(jid), default={})
                self._tombstones[jid] = self._normalize_tombstones_doc(disk_tombs)
                disk_vers = self._read_bounded_json(self._versions_file(jid), default={})
                norm_vers = self._normalize_versions_doc(disk_vers)
                self._versions[jid] = norm_vers
                job_copy["retentionPolicy"] = normalize_retention_policy(job_copy.get("retentionPolicy"))
                ver_bytes, ver_count = self._compute_versions_totals(norm_vers)
                job_copy["versionArchiveBytes"] = ver_bytes
                job_copy["versionArchiveCount"] = ver_count
                jobs_out.append(job_copy)

        # Load active split sessions from `sessions/`
        jobs_by_id = {str(j["id"]): j for j in jobs_out}
        orphan_staging_targets: dict[str, str] = {}
        for plan_path in sorted(self.sessions_dir.glob("*-plan.json")):
            sid = plan_path.name[: -len("-plan.json")]
            if not SAFE_STATE_ID_RE.fullmatch(sid):
                continue
            plan_doc = self._read_bounded_json(plan_path, default=None)
            if not isinstance(plan_doc, dict):
                continue
            p_job_id = str(plan_doc.get("jobId") or "")
            p_job = jobs_by_id.get(p_job_id)
            job_gen = _safe_int(p_job.get("manifestGeneration", 0), None) if p_job is not None else None
            plan_gen = _safe_int(plan_doc.get("baseGeneration", 0), None)
            is_orphan_session = p_job is None or (
                sid in (p_job.get("supersededSessionIds") or [])
                or p_job.get("activeSessionId") != sid
                or job_gen is None
                or plan_gen is None
                or job_gen > plan_gen
            )
            if is_orphan_session:
                orphan_target = plan_doc.get("nasTargetPath")
                if isinstance(orphan_target, str) and orphan_target.strip():
                    orphan_staging_targets[sid] = orphan_target.strip()
                elif p_job is not None and isinstance(p_job.get("nasTargetPath"), str):
                    orphan_staging_targets[sid] = str(p_job["nasTargetPath"])
                for p_clean in (
                    plan_path,
                    self._session_offsets_file(sid),
                    self._session_commit_file(sid),
                ):
                    if p_clean.is_file() and not p_clean.is_symlink():
                        p_clean.unlink(missing_ok=True)
                continue
            offsets_doc = self._read_bounded_json(self._session_offsets_file(sid), default={})
            offsets_clean = offsets_doc if isinstance(offsets_doc, dict) else {}
            plan_doc["uploadedOffsets"] = offsets_clean
            commit_path = self._session_commit_file(sid)
            commit_doc = self._read_commit_journal_json(commit_path, default=None)
            if isinstance(commit_doc, dict):
                for ck, cv in self._extract_session_commit_doc(commit_doc).items():
                    plan_doc[ck] = cv
            self._sessions[sid] = plan_doc
            flushed_sum = sum(int(v) for v in offsets_clean.values() if isinstance(v, int))
            self._session_flush_meta[sid] = (flushed_sum, float(self.wall_clock()))

        if isinstance(loaded, dict):
            for m_path in sorted(self.manifests_dir.iterdir()):
                if m_path.is_symlink() or not m_path.is_file():
                    continue
                if m_path.name.endswith("-versions.json") or m_path.name.endswith("-restore.json"):
                    continue
                if m_path.name.endswith("-tombstones.json"):
                    m_jid = m_path.name[: -len("-tombstones.json")]
                elif m_path.name.endswith("-delta.jsonl"):
                    m_jid = m_path.name[: -len("-delta.jsonl")]
                elif m_path.name.endswith(".json"):
                    m_jid = m_path.stem
                else:
                    continue
                if SAFE_STATE_ID_RE.fullmatch(m_jid) and m_jid not in jobs_by_id:
                    m_path.unlink(missing_ok=True)

        for suffix in ("-offsets.json", "-commit.json"):
            for stray_path in sorted(self.sessions_dir.glob(f"*{suffix}")):
                if stray_path.is_symlink() or not stray_path.is_file():
                    continue
                sid = stray_path.name[: -len(suffix)]
                if SAFE_STATE_ID_RE.fullmatch(sid) and sid not in self._sessions:
                    stray_path.unlink(missing_ok=True)

        pending_cleanup: list[str] = []
        if isinstance(loaded, dict) and isinstance(loaded.get("pendingStagingCleanup"), list):
            for raw_sid in loaded["pendingStagingCleanup"]:
                if isinstance(raw_sid, str) and SAFE_STATE_ID_RE.fullmatch(raw_sid) and raw_sid not in pending_cleanup:
                    pending_cleanup.append(raw_sid)
        pending_targets: dict[str, str] = {}
        if isinstance(loaded, dict) and isinstance(loaded.get("pendingStagingTargets"), dict):
            for raw_sid, raw_tp in loaded["pendingStagingTargets"].items():
                if (
                    isinstance(raw_sid, str)
                    and SAFE_STATE_ID_RE.fullmatch(raw_sid)
                    and isinstance(raw_tp, str)
                    and raw_tp.strip()
                ):
                    pending_targets[raw_sid] = raw_tp.strip()
        for orphan_sid, orphan_tp in orphan_staging_targets.items():
            if orphan_sid not in pending_cleanup:
                pending_cleanup.append(orphan_sid)
            pending_targets.setdefault(orphan_sid, orphan_tp)

        pairings: list[dict[str, Any]] = []
        if isinstance(loaded, dict) and isinstance(loaded.get("pairings"), list):
            for raw_p in loaded["pairings"]:
                if (
                    isinstance(raw_p, dict)
                    and SAFE_STATE_ID_RE.fullmatch(str(raw_p.get("pairingId") or ""))
                    and SHA256_HEX_RE.fullmatch(str(raw_p.get("codeHash") or ""))
                ):
                    pairings.append(
                        {
                            "pairingId": str(raw_p["pairingId"]),
                            "codeHash": str(raw_p["codeHash"]),
                            "createdAt": _safe_int(raw_p.get("createdAt"), 0) or 0,
                            "expiresAt": _safe_int(raw_p.get("expiresAt"), 0) or 0,
                            "consumedAt": _safe_int(raw_p.get("consumedAt"), None),
                            "label": str(raw_p.get("label") or "")[:80],
                        }
                    )

        devices: dict[str, dict[str, Any]] = {}
        if isinstance(loaded, dict) and isinstance(loaded.get("devices"), dict):
            for did, raw_d in loaded["devices"].items():
                if (
                    not isinstance(did, str)
                    or not SAFE_STATE_ID_RE.fullmatch(did)
                    or not isinstance(raw_d, dict)
                    or not SHA256_HEX_RE.fullmatch(str(raw_d.get("tokenHash") or ""))
                ):
                    continue
                devices[did] = {
                    "deviceId": did,
                    "deviceName": str(raw_d.get("deviceName") or "Windows-PC")[:80],
                    "tokenHash": str(raw_d["tokenHash"]),
                    "createdAt": _safe_int(raw_d.get("createdAt"), 0) or 0,
                    "lastSeenAt": _safe_int(raw_d.get("lastSeenAt"), 0) or 0,
                    "clientVersion": str(raw_d.get("clientVersion") or "0.1.0")[:40],
                    "protocolVersion": _safe_int(raw_d.get("protocolVersion"), PCBACKUP_PROTOCOL_VERSION)
                    or PCBACKUP_PROTOCOL_VERSION,
                    "revoked": bool(raw_d.get("revoked", False)),
                    "revokedAt": _safe_int(raw_d.get("revokedAt"), None),
                    "authorizedSources": self._normalize_authorized_sources(raw_d.get("authorizedSources")),
                }

        return {
            "jobs": jobs_out,
            "pairings": pairings[-MAX_PAIRINGS:],
            "devices": devices,
            "pendingStagingCleanup": pending_cleanup,
            "pendingStagingTargets": pending_targets,
        }

    @staticmethod
    def _normalize_tombstones_doc(raw: Any) -> dict[str, Any]:
        files_out: dict[str, dict[str, Any]] = {}
        dirs_out: dict[str, list[int]] = {}
        if isinstance(raw, dict):
            raw_files = raw.get("files")
            if isinstance(raw_files, dict):
                for k, v in raw_files.items():
                    if (
                        isinstance(k, str)
                        and isinstance(v, dict)
                        and isinstance(v.get("path"), str)
                        and isinstance(v.get("stat"), list)
                        and len(v["stat"]) == 3
                    ):
                        try:
                            files_out[k] = {
                                "path": str(v["path"]),
                                "stat": [int(v["stat"][0]), int(v["stat"][1]), int(v["stat"][2])],
                            }
                        except (TypeError, ValueError):
                            continue
            raw_dirs = raw.get("dirs")
            if isinstance(raw_dirs, dict):
                for k, v in raw_dirs.items():
                    if isinstance(k, str) and isinstance(v, list) and len(v) == 2:
                        try:
                            dirs_out[k] = [int(v[0]), int(v[1])]
                        except (TypeError, ValueError):
                            continue
        return {"files": files_out, "dirs": dirs_out}

    @staticmethod
    def _lstat_file_triple(path: Path | None) -> list[int] | None:
        if path is None:
            return None
        try:
            lst = os.lstat(path)
        except OSError:
            return None
        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
            return None
        return [int(lst.st_size), int(lst.st_mtime_ns), int(lst.st_ino)]

    @staticmethod
    def _write_zero_byte_part_file(part_file: Path) -> None:
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_TRUNC
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        if hasattr(os, "O_BINARY"):
            flags |= getattr(os, "O_BINARY")
        if part_file.is_symlink():
            raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "拒绝覆盖符号链接")
        try:
            fd = os.open(part_file, flags, 0o600)
        except OSError as exc:
            if exc.errno == getattr(errno, "ELOOP", -1):
                raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "拒绝覆盖符号链接") from exc
            raise
        os.close(fd)

    @staticmethod
    def _lstat_matches_file_tombstone(path: Path, expected_stat: Any) -> bool:
        if not isinstance(expected_stat, list) or len(expected_stat) != 3:
            return False
        try:
            expected = [int(expected_stat[0]), int(expected_stat[1]), int(expected_stat[2])]
        except (TypeError, ValueError):
            return False
        try:
            lst = os.lstat(path)
        except OSError:
            return False
        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
            return False
        return [int(lst.st_size), int(lst.st_mtime_ns), int(lst.st_ino)] == expected

    @staticmethod
    def _lstat_matches_dir_tombstone(path: Path, expected_stat: Any) -> bool:
        if not isinstance(expected_stat, list) or len(expected_stat) != 2:
            return False
        try:
            expected = [int(expected_stat[0]), int(expected_stat[1])]
        except (TypeError, ValueError):
            return False
        try:
            lst = os.lstat(path)
        except OSError:
            return False
        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
            return False
        return [int(lst.st_mtime_ns), int(lst.st_ino)] == expected

    def _persist_locked(self) -> None:
        self._write_bounded_json(self.state_file, self._state)

    @staticmethod
    def _normalize_authorized_sources(raw: Any) -> list[dict[str, Any]]:
        if not isinstance(raw, list):
            return []
        seen: set[str] = set()
        out: list[dict[str, Any]] = []
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            sid = str(entry.get("sourceId") or "").strip()
            if not SAFE_STATE_ID_RE.fullmatch(sid) or sid in seen:
                continue
            disp_name = str(entry.get("displayName") or entry.get("label") or "").strip()[:120]
            disp_path = str(entry.get("displayPath") or "").strip()[:512]
            if not disp_name or any(ord(c) < 32 or ord(c) == 127 for c in disp_name + disp_path):
                continue
            seen.add(sid)
            out.append(
                {
                    "sourceId": sid,
                    "displayName": disp_name,
                    "displayPath": disp_path,
                    "available": bool(entry.get("available", True)),
                    "revoked": bool(entry.get("revoked", False)),
                    "updatedAt": _safe_int(entry.get("updatedAt"), 0) or 0,
                }
            )
            if len(out) >= MAX_AUTHORIZED_SOURCES:
                break
        return out

    def _public_device_view(self, dev: dict[str, Any], *, now_ts: int | None = None) -> dict[str, Any]:
        now = int(self.wall_clock()) if now_ts is None else int(now_ts)
        did = str(dev["deviceId"])
        persisted_seen = _safe_int(dev.get("lastSeenAt"), 0) or 0
        mem_seen = _safe_int(self._device_last_seen_mem.get(did), 0) or 0
        last_seen = max(persisted_seen, mem_seen)
        revoked = bool(dev.get("revoked", False))
        online = (not revoked) and last_seen > 0 and (now - last_seen) <= DEVICE_ONLINE_WINDOW_SEC
        return {
            "deviceId": did,
            "deviceName": str(dev.get("deviceName") or "Windows-PC"),
            "clientVersion": str(dev.get("clientVersion") or "0.1.0"),
            "protocolVersion": _safe_int(dev.get("protocolVersion"), PCBACKUP_PROTOCOL_VERSION)
            or PCBACKUP_PROTOCOL_VERSION,
            "createdAt": _safe_int(dev.get("createdAt"), 0) or 0,
            "lastSeenAt": last_seen,
            "online": online,
            "revoked": revoked,
            "revokedAt": _safe_int(dev.get("revokedAt"), None),
            "authorizedSources": copy.deepcopy(dev.get("authorizedSources") or []),
        }

    def _public_job_view(self, job: dict[str, Any]) -> dict[str, Any]:
        jid = str(job["id"])
        overlay = self._live_job_overlay.get(jid)
        merged = {**job, **overlay} if overlay else job
        did = merged.get("deviceId")
        devices = self._state.get("devices") if isinstance(self._state.get("devices"), dict) else {}
        dev_obj = devices.get(did) if isinstance(did, str) else None
        device_revoked = bool(isinstance(dev_obj, dict) and dev_obj.get("revoked"))
        policy = normalize_retention_policy(merged.get("retentionPolicy"))
        archive_bytes = max(0, _safe_int(merged.get("versionArchiveBytes", 0), 0) or 0)
        archive_count = max(0, _safe_int(merged.get("versionArchiveCount", 0), 0) or 0)
        return {
            "id": jid,
            "deviceId": did,
            "sourceId": merged.get("sourceId"),
            "sourceName": str(merged.get("sourceName") or ""),
            "pcName": merged["pcName"],
            "sourcePath": merged["sourcePath"],
            "nasTargetPath": merged["nasTargetPath"],
            "schedule": merged.get("schedule", "6h"),
            "scheduleLabel": SCHEDULE_LABELS.get(merged.get("schedule"), merged["scheduleLabel"]),
            "retentionPolicy": policy,
            "retentionLabel": format_retention_label(policy),
            "versionArchiveBytes": archive_bytes,
            "versionArchiveBytesText": format_bytes_human(archive_bytes),
            "versionArchiveCount": archive_count,
            "addedFiles": _safe_int(merged.get("addedFiles", 0), 0) or 0,
            "modifiedFiles": _safe_int(merged.get("modifiedFiles", 0), 0) or 0,
            "unchangedFiles": _safe_int(merged.get("unchangedFiles", 0), 0) or 0,
            "deletedMarkedFiles": _safe_int(merged.get("deletedMarkedFiles", 0), 0) or 0,
            "transferredBytesText": merged.get("transferredBytesText", "0 B / 0 B"),
            "percent": _safe_int(merged.get("percent", 0), 0) or 0,
            "serverConfirmedCompleted": bool(merged.get("serverConfirmedCompleted", False)),
            "status": merged.get("status", "queued"),
            "phase": merged.get("phase", merged.get("status", "queued")),
            "localPaused": bool(merged.get("localPaused", False)),
            "pendingCommand": copy.deepcopy(merged.get("pendingCommand")),
            "reportSummary": copy.deepcopy(merged.get("reportSummary")),
            "runId": merged.get("runId"),
            "deviceRevoked": device_revoked,
            "lastSyncAt": merged.get("lastSyncAt", "等待首次增量扫描"),
            "manifestGeneration": _safe_int(merged.get("manifestGeneration", 0), 0) or 0,
        }

    def _command_is_expired_locked(
        self,
        job: dict[str, Any],
        *,
        now_ts: float,
        last_transfer_at: float | None,
    ) -> tuple[bool, dict[str, Any] | None, dict[str, Any]]:
        jid = str(job["id"])
        overlay = self._live_job_overlay.get(jid)
        merged = {**job, **overlay} if overlay else job
        pending_cmd = merged.get("pendingCommand")
        if not isinstance(pending_cmd, dict) or pending_cmd.get("status") not in ("dispatched", "running"):
            return False, None, merged
        cmd_ts = _safe_int(pending_cmd.get("updatedAt"), None)
        if cmd_ts is None:
            cmd_ts = _safe_int(pending_cmd.get("requestedAt"), 0) or 0
        last_activity = float(cmd_ts)
        if last_transfer_at is not None and last_transfer_at > last_activity:
            last_activity = last_transfer_at
        return (now_ts - last_activity) > self.command_idle_ttl_sec, pending_cmd, merged

    def _reconcile_stale_commands(self, *, device_id: str | None = None) -> None:
        with self._transfer_guard_lock:
            active_by_job = dict(self._active_transfer_calls_by_job)
            last_transfer_by_job = dict(self._last_transfer_activity_by_job)
        now_ts = float(self.wall_clock())
        candidate_ids: list[str] = []
        with self._lock:
            for job in self._state.get("jobs") or []:
                if not isinstance(job, dict):
                    continue
                if device_id is not None and job.get("deviceId") != device_id:
                    continue
                jid = str(job["id"])
                if active_by_job.get(jid, 0) > 0:
                    continue
                expired, _, _ = self._command_is_expired_locked(
                    job, now_ts=now_ts, last_transfer_at=last_transfer_by_job.get(jid)
                )
                if expired:
                    candidate_ids.append(jid)
        if not candidate_ids:
            return

        for jid in sorted(set(candidate_ids)):
            with self._job_lock(jid):
                with self._transfer_guard_lock:
                    job_active_calls = self._active_transfer_calls_by_job.get(jid, 0)
                    job_last_transfer_at = self._last_transfer_activity_by_job.get(jid)
                if job_active_calls > 0:
                    continue
                cleanup_item: tuple[str, str | None] | None = None
                with self._lock:
                    job = next((j for j in self._state.get("jobs") or [] if j.get("id") == jid), None)
                    if job is None:
                        continue
                    now_inner = float(self.wall_clock())
                    expired, pending_cmd, merged = self._command_is_expired_locked(
                        job, now_ts=now_inner, last_transfer_at=job_last_transfer_at
                    )
                    if not expired or pending_cmd is None:
                        continue
                    prev_job = copy.deepcopy(job)
                    eff_status = str(merged.get("status") or "")
                    stalled_non_terminal = eff_status not in (
                        "completed",
                        "completed_with_warnings",
                        "failed",
                        "paused",
                    )
                    job["pendingCommand"] = {
                        **pending_cmd,
                        "status": "rejected",
                        "updatedAt": int(now_inner),
                    }
                    detach_sid: str | None = None
                    if stalled_non_terminal:
                        job["status"] = "failed"
                        job["phase"] = "failed"
                        job["serverConfirmedCompleted"] = False
                        job["lastSyncAt"] = "备份指令超时未响应，已自动标记失败"
                        active_sid = str(job.get("activeSessionId") or "")
                        if active_sid:
                            sess = self._sessions.get(active_sid)
                            if (
                                isinstance(sess, dict)
                                and sess.get("jobId") == jid
                                and not sess.get("commitStarted")
                            ):
                                job["activeSessionId"] = None
                                detach_sid = active_sid
                    else:
                        job["lastSyncAt"] = "备份指令超时未响应，已自动取消"
                    self._live_job_overlay.pop(jid, None)
                    try:
                        self._persist_locked()
                    except Exception:
                        job.clear()
                        job.update(prev_job)
                        raise
                    if detach_sid is not None:
                        resolved_tp = self._detach_session_mem_locked(
                            detach_sid, nas_target_path=str(job.get("nasTargetPath") or "")
                        )
                        cleanup_item = (detach_sid, resolved_tp)
                    _pcb_log(
                        logging.WARNING,
                        "pcbackup_command_expired",
                        job_id=jid,
                        command_id=str(pending_cmd.get("id") or ""),
                        stalled=stalled_non_terminal,
                        persist=True,
                    )
                if cleanup_item is not None:
                    self._finish_session_artifact_cleanup(cleanup_item[0], cleanup_item[1])

    def list_jobs(self) -> list[dict[str, Any]]:
        self._reconcile_stale_commands()
        if self._orphan_cleanup_lock.acquire(blocking=False):
            try:
                cleaned_pending = self._reclaim_orphan_staging_unlocked()
                if cleaned_pending:
                    with self._lock:
                        prev_pending = list(self._state.get("pendingStagingCleanup") or [])
                        prev_pending_targets = dict(self._state.get("pendingStagingTargets") or {})
                        new_pending = [sid for sid in prev_pending if sid not in cleaned_pending]
                        new_targets = {
                            sid: tp
                            for sid, tp in prev_pending_targets.items()
                            if sid not in cleaned_pending
                        }
                        if new_pending != prev_pending or new_targets != prev_pending_targets:
                            self._state["pendingStagingCleanup"] = new_pending
                            self._state["pendingStagingTargets"] = new_targets
                            try:
                                self._persist_locked()
                            except Exception:
                                self._state["pendingStagingCleanup"] = prev_pending
                                self._state["pendingStagingTargets"] = prev_pending_targets
                                raise
            finally:
                self._orphan_cleanup_lock.release()
        with self._lock:
            return [self._public_job_view(j) for j in self._state["jobs"]]

    def list_jobs_for_device(self, device_id: str) -> list[dict[str, Any]]:
        self._reconcile_stale_commands(device_id=device_id)
        with self._lock:
            return [
                self._public_job_view(j)
                for j in self._state["jobs"]
                if j.get("deviceId") == device_id
            ]

    def list_devices(self) -> list[dict[str, Any]]:
        with self._lock:
            now_ts = int(self.wall_clock())
            devices = self._state.get("devices") or {}
            views = [self._public_device_view(d, now_ts=now_ts) for d in devices.values()]
            views.sort(key=lambda item: (item["revoked"], -item["lastSeenAt"], -item["createdAt"]))
            return views

    @staticmethod
    def _validate_nas_https_url(raw_url: str) -> str:
        cleaned = (raw_url or "").strip().rstrip("/")
        if not cleaned or len(cleaned) > 256 or any(ord(c) < 32 or ord(c) == 127 for c in cleaned):
            raise SecurityBoundaryError(
                "INVALID_NAS_URL",
                "NAS HTTPS 地址格式无效",
                int(HTTPStatus.BAD_REQUEST),
            )
        try:
            parsed = urllib.parse.urlparse(cleaned)
        except ValueError as exc:
            raise SecurityBoundaryError("INVALID_NAS_URL", "NAS HTTPS 地址格式无效", int(HTTPStatus.BAD_REQUEST)) from exc
        if (
            parsed.scheme != "https"
            or not parsed.netloc
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
            or parsed.username
            or parsed.password
        ):
            raise SecurityBoundaryError(
                "INVALID_NAS_URL",
                "NAS 配对地址必须为纯 https://host[:port] 格式",
                int(HTTPStatus.BAD_REQUEST),
            )
        try:
            port = parsed.port
        except ValueError as exc:
            raise SecurityBoundaryError("INVALID_NAS_URL", "NAS HTTPS 端口无效", int(HTTPStatus.BAD_REQUEST)) from exc
        if port is not None and not (1 <= port <= 65535):
            raise SecurityBoundaryError("INVALID_NAS_URL", "NAS HTTPS 端口超出范围", int(HTTPStatus.BAD_REQUEST))
        host = parsed.hostname or ""
        if not host:
            raise SecurityBoundaryError("INVALID_NAS_URL", "NAS 主机名不能为空", int(HTTPStatus.BAD_REQUEST))
        return f"https://{parsed.netloc}"

    def create_pairing(
        self,
        *,
        nas_url: str,
        cert_sha256: str,
        label: str = "",
    ) -> dict[str, Any]:
        norm_url = self._validate_nas_https_url(nas_url)
        norm_cert = (cert_sha256 or "").strip().lower()
        if not SHA256_HEX_RE.fullmatch(norm_cert):
            raise SecurityBoundaryError(
                "LAN_TLS_CERT_UNAVAILABLE",
                "未检测到有效的 NAS 局域网 HTTPS 证书指纹，无法生成可信配对串",
                int(HTTPStatus.SERVICE_UNAVAILABLE),
            )
        cleaned_label = (label or "").strip()[:80]
        if any(ord(c) < 32 or ord(c) == 127 for c in cleaned_label):
            raise SecurityBoundaryError("INVALID_LABEL", "配对备注不能包含控制字符", int(HTTPStatus.BAD_REQUEST))

        with self._lock:
            now_ts = int(self.wall_clock())
            expires_at = now_ts + PAIRING_TTL_SEC
            pairing_id = f"pair-{secrets.token_hex(6)}"
            pair_code = secrets.token_urlsafe(24)
            code_hash = hashlib.sha256(pair_code.encode("utf-8")).hexdigest()
            entry = {
                "pairingId": pairing_id,
                "codeHash": code_hash,
                "createdAt": now_ts,
                "expiresAt": expires_at,
                "consumedAt": None,
                "label": cleaned_label,
            }
            pairings = [
                p
                for p in (self._state.get("pairings") or [])
                if p.get("consumedAt") is None and int(p.get("expiresAt", 0)) > now_ts
            ]
            pairings.append(entry)
            self._state["pairings"] = pairings[-MAX_PAIRINGS:]
            self._persist_locked()

        bundle_payload = {
            "v": PCBACKUP_PROTOCOL_VERSION,
            "nasUrl": norm_url,
            "certSha256": norm_cert,
            "pairCode": pair_code,
            "expiresAt": expires_at,
        }
        raw_b64 = base64.urlsafe_b64encode(
            json.dumps(bundle_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).decode("ascii").rstrip("=")
        return {
            "ok": True,
            "pairingId": pairing_id,
            "nasUrl": norm_url,
            "certSha256": norm_cert,
            "expiresAt": expires_at,
            "ttlSec": PAIRING_TTL_SEC,
            "pairingBundle": f"XMHUB-PAIR-V1:{raw_b64}",
        }

    def exchange_pairing(
        self,
        *,
        pair_code: str,
        device_name: str,
        client_version: str = "0.1.0",
        protocol_version: int = PCBACKUP_PROTOCOL_VERSION,
        authorized_sources: Any = None,
    ) -> dict[str, Any]:
        cleaned_code = (pair_code or "").strip()
        if (
            len(cleaned_code) < 16
            or len(cleaned_code) > 256
            or not cleaned_code.isascii()
            or any(ord(c) <= 32 or ord(c) == 127 for c in cleaned_code)
        ):
            raise SecurityBoundaryError(
                "INVALID_PAIRING_CODE",
                "一次性配对凭据无效",
                int(HTTPStatus.UNAUTHORIZED),
            )
        if protocol_version != PCBACKUP_PROTOCOL_VERSION:
            raise SecurityBoundaryError(
                "UNSUPPORTED_PROTOCOL_VERSION",
                f"伴侣协议版本不兼容 (expected {PCBACKUP_PROTOCOL_VERSION})",
                int(HTTPStatus.BAD_REQUEST),
            )
        cleaned_name = (device_name or "").strip()[:80]
        if not cleaned_name or any(ord(c) < 32 or ord(c) == 127 for c in cleaned_name):
            raise SecurityBoundaryError(
                "INVALID_DEVICE_NAME",
                "设备名称不能为空或包含控制字符",
                int(HTTPStatus.BAD_REQUEST),
            )
        cleaned_ver = (client_version or "0.1.0").strip()[:40] or "0.1.0"
        if any(ord(c) < 32 or ord(c) == 127 for c in cleaned_ver):
            cleaned_ver = "0.1.0"
        norm_sources = self._normalize_authorized_sources(authorized_sources)
        cand_hash = hashlib.sha256(cleaned_code.encode("utf-8")).hexdigest()

        with self._lock:
            now_ts = int(self.wall_clock())
            pairings = self._state.setdefault("pairings", [])
            matched: dict[str, Any] | None = None
            for item in pairings:
                if secrets.compare_digest(str(item.get("codeHash") or ""), cand_hash):
                    matched = item
                    break
            if matched is None:
                raise SecurityBoundaryError(
                    "INVALID_PAIRING_CODE",
                    "一次性配对凭据无效或不存在",
                    int(HTTPStatus.UNAUTHORIZED),
                )
            if matched.get("consumedAt") is not None:
                raise SecurityBoundaryError(
                    "PAIRING_CODE_USED",
                    "该一次性配对串已被使用，请在 Hub 重新生成",
                    int(HTTPStatus.UNAUTHORIZED),
                )
            if now_ts > int(matched.get("expiresAt") or 0):
                raise SecurityBoundaryError(
                    "PAIRING_CODE_EXPIRED",
                    "该配对串已过期（10 分钟有效），请在 Hub 重新生成",
                    int(HTTPStatus.UNAUTHORIZED),
                )

            devices = self._state.setdefault("devices", {})
            if len([d for d in devices.values() if not d.get("revoked")]) >= MAX_DEVICES:
                raise SecurityBoundaryError(
                    "DEVICE_LIMIT_REACHED",
                    "已配对设备数量达到上限，请先吊销不再使用的旧设备",
                    int(HTTPStatus.CONFLICT),
                )

            device_id = f"pc-{secrets.token_hex(6)}"
            device_token = secrets.token_urlsafe(32)
            token_hash = hashlib.sha256(device_token.encode("utf-8")).hexdigest()
            prev_consumed = matched.get("consumedAt")
            matched["consumedAt"] = now_ts
            devices[device_id] = {
                "deviceId": device_id,
                "deviceName": cleaned_name,
                "tokenHash": token_hash,
                "createdAt": now_ts,
                "lastSeenAt": now_ts,
                "clientVersion": cleaned_ver,
                "protocolVersion": PCBACKUP_PROTOCOL_VERSION,
                "revoked": False,
                "revokedAt": None,
                "authorizedSources": norm_sources,
            }
            try:
                self._persist_locked()
            except Exception:
                matched["consumedAt"] = prev_consumed
                devices.pop(device_id, None)
                raise
            self._device_last_seen_mem[device_id] = now_ts
            _pcb_log(
                logging.INFO,
                "pcbackup_device_paired",
                device_id=device_id,
                device_name=cleaned_name,
                persist=True,
            )
            return {
                "ok": True,
                "deviceId": device_id,
                "deviceToken": device_token,
                "deviceName": cleaned_name,
                "protocolVersion": PCBACKUP_PROTOCOL_VERSION,
                "ownerId": self.sandbox.owner_id,
                "pollIntervalSec": 30,
            }

    def authenticate_device_token(self, raw_token: str) -> dict[str, Any]:
        cleaned = (raw_token or "").strip()
        if (
            len(cleaned) < 16
            or len(cleaned) > 256
            or not cleaned.isascii()
            or any(ord(c) <= 32 or ord(c) == 127 for c in cleaned)
        ):
            raise SecurityBoundaryError(
                "INVALID_COMPANION_TOKEN",
                "伴侣同步令牌格式无效",
                int(HTTPStatus.UNAUTHORIZED),
            )
        cand_hash = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()
        with self._lock:
            devices = self._state.get("devices") or {}
            matched: dict[str, Any] | None = None
            for dev in devices.values():
                if secrets.compare_digest(str(dev.get("tokenHash") or ""), cand_hash):
                    matched = dev
                    break
            if matched is None:
                raise SecurityBoundaryError(
                    "INVALID_COMPANION_TOKEN",
                    "伴侣同步令牌无效",
                    int(HTTPStatus.UNAUTHORIZED),
                )
            if matched.get("revoked"):
                raise SecurityBoundaryError(
                    "DEVICE_REVOKED",
                    "该电脑设备授权已被吊销，请重新配对",
                    int(HTTPStatus.UNAUTHORIZED),
                )
            return self._public_device_view(matched)

    def companion_heartbeat(
        self,
        *,
        device_id: str,
        device_name: str | None = None,
        client_version: str | None = None,
        authorized_sources: Any = None,
    ) -> dict[str, Any]:
        with self._lock:
            devices = self._state.get("devices") or {}
            dev = devices.get(device_id)
            if not isinstance(dev, dict):
                raise SecurityBoundaryError("DEVICE_NOT_FOUND", "设备未注册", int(HTTPStatus.UNAUTHORIZED))
            if dev.get("revoked"):
                raise SecurityBoundaryError("DEVICE_REVOKED", "设备已吊销", int(HTTPStatus.UNAUTHORIZED))
            now_ts = int(self.wall_clock())
            self._device_last_seen_mem[device_id] = now_ts
            dirty = False
            if isinstance(device_name, str) and device_name.strip():
                cleaned_name = device_name.strip()[:80]
                if not any(ord(c) < 32 or ord(c) == 127 for c in cleaned_name) and dev.get("deviceName") != cleaned_name:
                    dev["deviceName"] = cleaned_name
                    dirty = True
            if isinstance(client_version, str) and client_version.strip():
                cleaned_ver = client_version.strip()[:40]
                if not any(ord(c) < 32 or ord(c) == 127 for c in cleaned_ver) and dev.get("clientVersion") != cleaned_ver:
                    dev["clientVersion"] = cleaned_ver
                    dirty = True
            if authorized_sources is not None:
                if not isinstance(authorized_sources, list):
                    raise SecurityBoundaryError(
                        "INVALID_SOURCES",
                        "authorizedSources 必须为数组",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                norm_sources = self._normalize_authorized_sources(authorized_sources)
                if norm_sources != (dev.get("authorizedSources") or []):
                    dev["authorizedSources"] = norm_sources
                    dirty = True
            if (_safe_int(dev.get("lastSeenAt"), 0) or 0) == 0 or (now_ts - (_safe_int(dev.get("lastSeenAt"), 0) or 0)) >= 300:
                dev["lastSeenAt"] = now_ts
                dirty = True
            if dirty:
                self._persist_locked()
        jobs = self.list_jobs_for_device(device_id)
        return {
            "ok": True,
            "serverTime": now_ts,
            "deviceId": device_id,
            "pollIntervalSec": 30,
            "jobs": jobs,
        }

    def revoke_device(self, *, device_id: str) -> dict[str, Any]:
        if not SAFE_STATE_ID_RE.fullmatch(device_id or ""):
            raise SecurityBoundaryError("DEVICE_NOT_FOUND", "找不到指定的电脑设备", int(HTTPStatus.NOT_FOUND))
        while True:
            with self._lock:
                devices = self._state.get("devices") or {}
                dev = devices.get(device_id)
                if not isinstance(dev, dict):
                    raise SecurityBoundaryError("DEVICE_NOT_FOUND", "找不到指定的电脑设备", int(HTTPStatus.NOT_FOUND))
                target_job_ids = sorted(
                    str(j["id"])
                    for j in self._state["jobs"]
                    if j.get("deviceId") == device_id and isinstance(j.get("id"), str)
                )
            with self._job_locks_ordered(target_job_ids):
                detached_sids: list[tuple[str, str | None]] = []
                with self._lock:
                    devices = self._state.get("devices") or {}
                    dev = devices.get(device_id)
                    if not isinstance(dev, dict):
                        raise SecurityBoundaryError("DEVICE_NOT_FOUND", "找不到指定的电脑设备", int(HTTPStatus.NOT_FOUND))
                    current_job_ids = sorted(
                        str(j["id"])
                        for j in self._state["jobs"]
                        if j.get("deviceId") == device_id and isinstance(j.get("id"), str)
                    )
                    if current_job_ids != target_job_ids:
                        continue
                    now_ts = int(self.wall_clock())
                    prev_dev = copy.deepcopy(dev)
                    previous_jobs = []
                    dev["revoked"] = True
                    dev["revokedAt"] = now_ts
                    affected_sids: list[tuple[str, str]] = []
                    seen_sids: set[str] = set()
                    for job in self._state["jobs"]:
                        if job.get("deviceId") != device_id:
                            continue
                        jid = str(job["id"])
                        target_tp = str(job.get("nasTargetPath") or "")
                        previous_jobs.append((job, dict(job)))
                        active_sid = job.get("activeSessionId")
                        if isinstance(active_sid, str) and active_sid and active_sid not in seen_sids:
                            seen_sids.add(active_sid)
                            affected_sids.append((active_sid, target_tp))
                        for sid, sdoc in self._sessions.items():
                            if sdoc.get("jobId") == jid and sid not in seen_sids:
                                seen_sids.add(sid)
                                affected_sids.append((sid, target_tp))
                        job["activeSessionId"] = None
                        job["pendingCommand"] = None
                        if not job.get("serverConfirmedCompleted") and job.get("status") != "paused":
                            job["status"] = "queued"
                            job["phase"] = "queued"
                        job["lastSyncAt"] = "设备授权已吊销 · 已提交的历史 NAS 备份文件完整保留"
                    try:
                        self._persist_locked()
                    except Exception:
                        dev.clear()
                        dev.update(prev_dev)
                        for job, previous in previous_jobs:
                            job.clear()
                            job.update(previous)
                        raise
                    for jid in current_job_ids:
                        self._live_job_overlay.pop(jid, None)
                    for sid, target_tp in affected_sids:
                        resolved_tp = self._detach_session_mem_locked(sid, nas_target_path=target_tp)
                        detached_sids.append((sid, resolved_tp))
                    dev_view = self._public_device_view(dev, now_ts=now_ts)
                for sid, resolved_tp in detached_sids:
                    self._finish_session_artifact_cleanup(sid, resolved_tp)
                _pcb_log(logging.INFO, "pcbackup_device_revoked", device_id=device_id, persist=True)
                return {"ok": True, "device": dev_view}

    def create_job(
        self,
        *,
        device_id: str | None = None,
        source_id: str | None = None,
        pc_name: str | None = None,
        source_path: str | None = None,
        nas_target_path: str,
        schedule: str = "6h",
        retention_policy: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if schedule not in SCHEDULE_LABELS:
            raise SecurityBoundaryError(
                "INVALID_SCHEDULE",
                "无效的备份调度周期",
                int(HTTPStatus.BAD_REQUEST),
            )
        validated_retention = validate_retention_policy(retention_policy)

        with self._lock:
            resolved_device_id: str | None = None
            resolved_source_id: str | None = None
            resolved_source_name = ""
            if device_id is not None or source_id is not None:
                did = (device_id or "").strip()
                sid = (source_id or "").strip()
                if not SAFE_STATE_ID_RE.fullmatch(did) or not SAFE_STATE_ID_RE.fullmatch(sid):
                    raise SecurityBoundaryError(
                        "DEVICE_AND_SOURCE_REQUIRED",
                        "请选择有效的已配对电脑与本机已授权目录",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                devices = self._state.get("devices") or {}
                dev = devices.get(did)
                if not isinstance(dev, dict):
                    raise SecurityBoundaryError("DEVICE_NOT_FOUND", "找不到指定的已配对电脑", int(HTTPStatus.NOT_FOUND))
                if dev.get("revoked"):
                    raise SecurityBoundaryError("DEVICE_REVOKED", "该电脑设备已吊销，请重新配对", int(HTTPStatus.CONFLICT))
                src_entry = next(
                    (s for s in (dev.get("authorizedSources") or []) if s.get("sourceId") == sid),
                    None,
                )
                if not isinstance(src_entry, dict):
                    raise SecurityBoundaryError(
                        "SOURCE_NOT_AUTHORIZED",
                        "该目录未在 Windows 伴侣端授权或已撤销，请在电脑端重新授权后重试",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                if src_entry.get("revoked"):
                    raise SecurityBoundaryError(
                        "SOURCE_REVOKED",
                        "该目录本机授权已撤销，请在电脑端重新授权",
                        int(HTTPStatus.CONFLICT),
                    )
                resolved_device_id = did
                resolved_source_id = sid
                cleaned_pc = str(dev.get("deviceName") or "Windows-PC")[:80]
                resolved_source_name = str(src_entry.get("displayName") or sid)[:120]
                raw_src = str(src_entry.get("displayPath") or resolved_source_name)[:512]
            else:
                cleaned_pc = (pc_name or "PC-Client").strip()[:80] or "PC-Client"
                raw_src = source_path if isinstance(source_path, str) else ""
                if (
                    not raw_src
                    or not raw_src.strip()
                    or len(raw_src) > 512
                    or any(ord(c) < 32 or ord(c) == 127 for c in raw_src)
                ):
                    raise SecurityBoundaryError(
                        "INVALID_SOURCE_PATH",
                        "PC 源目录路径不能为空或包含控制字符",
                        int(HTTPStatus.BAD_REQUEST),
                    )

            self.sandbox.ensure_pool_ready()
            norm_nas_target, host_target_root = self.sandbox.normalize_logical_and_host_path(nas_target_path)
            self._ensure_no_target_conflict_locked(norm_nas_target, host_target_root)
            rel_target_segs = host_target_root.relative_to(self.sandbox.data_root).parts
            probe_dir = self.sandbox.data_root
            created_target_dirs: list[Path] = []
            for seg in rel_target_segs:
                probe_dir = probe_dir / seg
                if not probe_dir.exists() and not probe_dir.is_symlink():
                    created_target_dirs.append(probe_dir)

            def _rollback_target_dirs() -> None:
                for created_dir in reversed(created_target_dirs):
                    try:
                        if not created_dir.is_symlink():
                            created_dir.rmdir()
                    except OSError:
                        pass

            try:
                norm_nas_target, host_target_root = self.sandbox.ensure_host_dir(nas_target_path)
            except Exception:
                _rollback_target_dirs()
                raise
            job_id = f"pc-job-{secrets.token_hex(6)}"
            job = {
                "id": job_id,
                "deviceId": resolved_device_id,
                "sourceId": resolved_source_id,
                "sourceName": resolved_source_name,
                "pcName": cleaned_pc,
                "sourcePath": raw_src,
                "nasTargetPath": norm_nas_target,
                "schedule": schedule,
                "scheduleLabel": SCHEDULE_LABELS[schedule],
                "retentionPolicy": validated_retention,
                "versionArchiveBytes": 0,
                "versionArchiveCount": 0,
                "addedFiles": 0,
                "modifiedFiles": 0,
                "unchangedFiles": 0,
                "deletedMarkedFiles": 0,
                "transferredBytesText": "0 B / 0 B",
                "percent": 0,
                "manifestGeneration": 0,
                "lastCommittedSessionId": None,
                "lastCommittedGeneration": None,
                "supersededSessionIds": [],
                "serverConfirmedCompleted": False,
                "status": "queued",
                "phase": "queued",
                "localPaused": False,
                "pendingCommand": None,
                "reportSummary": None,
                "runId": None,
                "lastSyncAt": "已创建任务 · 等待桌面伴侣拉取并开始扫描",
            }
            self._manifests[job_id] = {}
            self._tombstones[job_id] = {}
            self._versions[job_id] = {}
            self._state["jobs"].insert(0, job)
            try:
                self._persist_locked()
            except Exception:
                self._state["jobs"] = [j for j in self._state["jobs"] if j["id"] != job_id]
                self._manifests.pop(job_id, None)
                self._tombstones.pop(job_id, None)
                self._versions.pop(job_id, None)
                _rollback_target_dirs()
                raise
            return self._public_job_view(job)

    @staticmethod
    def _paths_overlap(path_a: str, path_b: str) -> bool:
        a = (path_a or "").rstrip("/") or "/"
        b = (path_b or "").rstrip("/") or "/"
        if a == b:
            return True
        a_prefix = "/" if a == "/" else a + "/"
        b_prefix = "/" if b == "/" else b + "/"
        return a.startswith(b_prefix) or b.startswith(a_prefix)

    @staticmethod
    def _host_paths_overlap(host_a: Path, host_b: Path) -> bool:
        ra = Path(os.path.normcase(str(host_a.resolve())))
        rb = Path(os.path.normcase(str(host_b.resolve())))
        if ra == rb:
            return True
        if host_a.exists() and host_b.exists():
            try:
                if os.path.samefile(host_a, host_b):
                    return True
            except OSError:
                pass
        try:
            ra.relative_to(rb)
            return True
        except ValueError:
            pass
        try:
            rb.relative_to(ra)
            return True
        except ValueError:
            return False

    def _ensure_no_target_conflict_against(
        self,
        norm_nas_target: str,
        host_target_root: Path,
        other_targets: list[str],
    ) -> None:
        for other_target in other_targets:
            if not other_target:
                continue
            overlaps = self._paths_overlap(norm_nas_target, other_target)
            if not overlaps:
                try:
                    _, other_host = self.sandbox.normalize_logical_and_host_path(other_target)
                    overlaps = self._host_paths_overlap(host_target_root, other_host)
                except SecurityBoundaryError:
                    overlaps = False
            if overlaps:
                raise SecurityBoundaryError(
                    "TARGET_PATH_CONFLICT",
                    f"NAS 目标目录 {norm_nas_target} 与现有备份任务目录 ({other_target}) 重叠，请指定独立子目录",
                    int(HTTPStatus.CONFLICT),
                )

    def _ensure_no_target_conflict_locked(
        self,
        norm_nas_target: str,
        host_target_root: Path,
        *,
        exclude_job_id: str | None = None,
    ) -> None:
        other_targets = [
            str(other.get("nasTargetPath") or "")
            for other in self._state["jobs"]
            if exclude_job_id is None or other.get("id") != exclude_job_id
        ]
        self._ensure_no_target_conflict_against(norm_nas_target, host_target_root, other_targets)

    EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()

    @classmethod
    def _verify_target_regular_file(
        cls,
        root_dir: Path,
        rel_posix: str,
        expected_size: int,
        expected_sha256: str,
        saved_stat: Any = None,
        full_verify: bool = False,
    ) -> list[int] | None:
        parts = PurePosixPath(rel_posix).parts
        if not parts:
            return None
        curr = root_dir
        for seg in parts[:-1]:
            curr = curr / seg
            try:
                lst = os.lstat(curr)
            except OSError:
                return None
            if stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
                return None
        leaf = curr / parts[-1]
        try:
            leaf_st = os.lstat(leaf)
        except OSError:
            return None
        if stat.S_ISLNK(leaf_st.st_mode) or not stat.S_ISREG(leaf_st.st_mode):
            return None
        if int(leaf_st.st_size) != int(expected_size):
            return None
        cur_stat = [
            int(leaf_st.st_ino),
            int(leaf_st.st_mtime_ns),
            int(getattr(leaf_st, "st_ctime_ns", leaf_st.st_mtime_ns)),
        ]
        if expected_size == 0:
            return cur_stat if expected_sha256 == cls.EMPTY_SHA256 else None
        saved_vec: list[int] | None = None
        if isinstance(saved_stat, list) and len(saved_stat) == 3:
            try:
                saved_vec = [int(saved_stat[0]), int(saved_stat[1]), int(saved_stat[2])]
            except (TypeError, ValueError):
                saved_vec = None
        if (
            not full_verify
            and expected_size > cls.STREAM_BUFFER_BYTES
            and saved_vec is not None
            and cur_stat == saved_vec
            and abs(time.time_ns() - cur_stat[1]) >= 200_000_000
        ):
            return cur_stat

        flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        if hasattr(os, "O_BINARY"):
            flags |= getattr(os, "O_BINARY")
        try:
            fd = os.open(leaf, flags)
        except OSError:
            return None
        try:
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode) or int(fst.st_size) != int(expected_size):
                return None
            hasher = hashlib.sha256()
            remaining = int(expected_size)
            while remaining > 0:
                chunk = os.read(fd, min(cls.STREAM_BUFFER_BYTES, remaining))
                if not chunk:
                    return None
                hasher.update(chunk)
                remaining -= len(chunk)
            if hasher.hexdigest() != expected_sha256:
                return None
            return [
                int(fst.st_ino),
                int(fst.st_mtime_ns),
                int(getattr(fst, "st_ctime_ns", fst.st_mtime_ns)),
            ]
        except OSError:
            return None
        finally:
            os.close(fd)

    def _find_job_locked(self, job_id: str) -> dict[str, Any]:
        job = next((j for j in self._state["jobs"] if j["id"] == job_id), None)
        if job is None:
            raise SecurityBoundaryError(
                "JOB_NOT_FOUND",
                "找不到指定的 PC 备份任务",
                int(HTTPStatus.NOT_FOUND),
            )
        return job

    def _purge_staging_dir_if_exists(
        self,
        staging_parent: Path,
        session_id: str,
        *,
        remove_empty_parent: bool = False,
    ) -> bool:
        if not SAFE_STATE_ID_RE.fullmatch(session_id):
            return True
        staging_dir = staging_parent / session_id
        try:
            lst = os.lstat(staging_dir)
        except FileNotFoundError:
            if remove_empty_parent:
                try:
                    staging_parent.rmdir()
                except OSError:
                    pass
            return True
        except OSError:
            return False
        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
            return False
        try:
            for child in staging_dir.iterdir():
                clst = os.lstat(child)
                if not stat.S_ISLNK(clst.st_mode) and stat.S_ISREG(clst.st_mode) and child.suffix == ".part":
                    child.unlink(missing_ok=True)
            staging_dir.rmdir()
            if remove_empty_parent:
                try:
                    staging_parent.rmdir()
                except OSError:
                    pass
            return True
        except OSError:
            return False

    def _purge_target_staging_if_exists(
        self,
        target_logical: str | None,
        session_id: str,
        *,
        remove_empty_parent: bool = True,
    ) -> bool:
        if not target_logical:
            return True
        try:
            self.sandbox.ensure_pool_ready()
            _, host_target_root = self.sandbox.normalize_logical_and_host_path(target_logical)
        except SecurityBoundaryError:
            return False
        try:
            t_lst = os.lstat(host_target_root)
        except FileNotFoundError:
            return True
        except OSError:
            return False
        if stat.S_ISLNK(t_lst.st_mode) or not stat.S_ISDIR(t_lst.st_mode):
            return False
        try:
            target_staging = self._verify_existing_target_staging_root(host_target_root)
        except SecurityBoundaryError:
            return False
        if target_staging is None:
            return True
        return self._purge_staging_dir_if_exists(
            target_staging,
            session_id,
            remove_empty_parent=remove_empty_parent,
        )

    def _reclaim_orphan_staging_locked(self) -> bool:
        try:
            pool_staging = self.sandbox.verify_existing_pool_staging_dir("pcbackup")
        except SecurityBoundaryError:
            return False
        pending = list(self._state.get("pendingStagingCleanup") or [])
        pending_targets = dict(self._state.get("pendingStagingTargets") or {})
        still_pending: list[str] = []
        still_targets: dict[str, str] = {}
        dirty = False

        for sid in pending:
            if sid in self._sessions:
                dirty = True
                continue
            target_logical = pending_targets.get(sid)
            target_ok = self._purge_target_staging_if_exists(target_logical, sid)
            pool_ok = (
                True
                if pool_staging is None
                else self._purge_staging_dir_if_exists(pool_staging, sid)
            )
            if target_ok and pool_ok:
                dirty = True
            else:
                still_pending.append(sid)
                if isinstance(target_logical, str) and target_logical:
                    still_targets[sid] = target_logical

        if pool_staging is not None:
            try:
                children = list(pool_staging.iterdir())
            except OSError:
                children = []
            for child in children:
                cname = child.name
                if SAFE_STATE_ID_RE.fullmatch(cname) and cname not in self._sessions and cname not in still_pending:
                    self._purge_staging_dir_if_exists(pool_staging, cname)

        if not self.sandbox.is_pool_ready():
            if still_pending != pending or still_targets != pending_targets:
                self._state["pendingStagingCleanup"] = still_pending
                self._state["pendingStagingTargets"] = still_targets
                dirty = True
            return dirty
        seen_targets: set[str] = set()
        for job in self._state.get("jobs") or []:
            tp = job.get("nasTargetPath")
            if not isinstance(tp, str) or not tp or tp in seen_targets:
                continue
            seen_targets.add(tp)
            try:
                _, host_target_root = self.sandbox.normalize_logical_and_host_path(tp)
                target_staging = self._verify_existing_target_staging_root(host_target_root)
            except (SecurityBoundaryError, OSError):
                continue
            if target_staging is None:
                continue
            try:
                t_children = list(target_staging.iterdir())
            except OSError:
                t_children = []
            for child in t_children:
                cname = child.name
                if SAFE_STATE_ID_RE.fullmatch(cname) and cname not in self._sessions and cname not in still_pending:
                    self._purge_staging_dir_if_exists(target_staging, cname, remove_empty_parent=True)
            try:
                target_staging.rmdir()
            except OSError:
                pass

        if still_pending != pending or still_targets != pending_targets:
            self._state["pendingStagingCleanup"] = still_pending
            self._state["pendingStagingTargets"] = still_targets
            dirty = True
        return dirty

    def _reclaim_orphan_staging_unlocked(self) -> set[str]:
        """Reclaim orphan staging directories without holding `self._lock` during filesystem I/O.

        Returns the set of `pendingStagingCleanup` session IDs that were resolved and can be removed.
        """
        try:
            pool_staging = self.sandbox.verify_existing_pool_staging_dir("pcbackup")
        except SecurityBoundaryError:
            return set()
        with self._lock:
            pending = list(self._state.get("pendingStagingCleanup") or [])
            pending_targets = dict(self._state.get("pendingStagingTargets") or {})
            job_targets: list[str] = []
            seen_targets: set[str] = set()
            for job in self._state.get("jobs") or []:
                tp = job.get("nasTargetPath")
                if isinstance(tp, str) and tp and tp not in seen_targets:
                    seen_targets.add(tp)
                    job_targets.append(tp)

        cleaned_pending: set[str] = set()
        still_pending_set: set[str] = set()
        for sid in pending:
            with self._lock:
                if sid in self._sessions:
                    cleaned_pending.add(sid)
                    continue
            target_logical = pending_targets.get(sid)
            target_ok = self._purge_target_staging_if_exists(
                target_logical,
                sid,
                remove_empty_parent=False,
            )
            pool_ok = (
                True
                if pool_staging is None
                else self._purge_staging_dir_if_exists(pool_staging, sid)
            )
            if target_ok and pool_ok:
                cleaned_pending.add(sid)
            else:
                still_pending_set.add(sid)

        if pool_staging is not None:
            try:
                children = list(pool_staging.iterdir())
            except OSError:
                children = []
            for child in children:
                cname = child.name
                if not SAFE_STATE_ID_RE.fullmatch(cname) or cname in still_pending_set:
                    continue
                with self._lock:
                    if cname in self._sessions:
                        continue
                self._purge_staging_dir_if_exists(pool_staging, cname)

        if not self.sandbox.is_pool_ready():
            return cleaned_pending

        for tp in job_targets:
            try:
                _, host_target_root = self.sandbox.normalize_logical_and_host_path(tp)
                target_staging = self._verify_existing_target_staging_root(host_target_root)
            except (SecurityBoundaryError, OSError):
                continue
            if target_staging is None:
                continue
            try:
                t_children = list(target_staging.iterdir())
            except OSError:
                t_children = []
            for child in t_children:
                cname = child.name
                if not SAFE_STATE_ID_RE.fullmatch(cname) or cname in still_pending_set:
                    continue
                with self._lock:
                    if cname in self._sessions:
                        continue
                self._purge_staging_dir_if_exists(target_staging, cname, remove_empty_parent=False)

        return cleaned_pending

    @staticmethod
    def _fsync_part_paths(part_paths: list[Path]) -> list[Path]:
        """Fsync the given `.part` files on disk without holding `self._lock`."""
        if not part_paths:
            return []
        sync_flags = (
            os.O_RDWR
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        if hasattr(os, "O_BINARY"):
            sync_flags |= getattr(os, "O_BINARY")
        synced: list[Path] = []
        for part_path in sorted(set(part_paths), key=str):
            if not part_path.exists() and not part_path.is_symlink():
                synced.append(part_path)
                continue
            fd = os.open(part_path, sync_flags)
            try:
                fst = os.fstat(fd)
                if not stat.S_ISREG(fst.st_mode):
                    raise SecurityBoundaryError("NON_REGULAR_STAGING_FILE", "分片暂存目标不是常规文件")
                os.fsync(fd)
            finally:
                os.close(fd)
            synced.append(part_path)
        return synced

    def _discard_dirty_parts_locked(self, session_id: str, synced_paths: list[Path]) -> None:
        if not synced_paths:
            return
        dirty = self._session_dirty_parts.get(session_id)
        if dirty is None:
            return
        for part_path in synced_paths:
            dirty.discard(part_path)
        if not dirty:
            self._session_dirty_parts.pop(session_id, None)

    def _fsync_dirty_session_parts_locked(self, session_id: str) -> None:
        """Ensure all buffered `.part` bytes for `session_id` hit stable media BEFORE persisting checkpoint offsets."""
        dirty = self._session_dirty_parts.get(session_id)
        if not dirty:
            return
        synced = self._fsync_part_paths(list(dirty))
        self._discard_dirty_parts_locked(session_id, synced)

    def _detach_session_mem_locked(
        self,
        session_id: str,
        *,
        nas_target_path: str | None = None,
    ) -> str | None:
        target_logical = self._resolve_session_target_logical_locked(session_id, nas_target_path)
        self._sessions.pop(session_id, None)
        self._session_flush_meta.pop(session_id, None)
        self._session_dirty_parts.pop(session_id, None)
        return target_logical

    def _purge_session_disk_artifacts(
        self,
        session_id: str,
        target_logical: str | None,
        *,
        remove_empty_parent: bool = True,
    ) -> bool:
        """Remove staging dirs and session JSON files on disk without holding `self._lock`."""
        if not SAFE_STATE_ID_RE.fullmatch(session_id):
            return True
        cleaned_target = self._purge_target_staging_if_exists(
            target_logical,
            session_id,
            remove_empty_parent=remove_empty_parent,
        )
        cleaned_on_pool = False
        try:
            pool_staging = self.sandbox.verify_existing_pool_staging_dir("pcbackup")
        except SecurityBoundaryError:
            cleaned_on_pool = False
        else:
            cleaned_on_pool = (
                True
                if pool_staging is None
                else self._purge_staging_dir_if_exists(pool_staging, session_id)
            )
        self._session_plan_file(session_id).unlink(missing_ok=True)
        self._session_offsets_file(session_id).unlink(missing_ok=True)
        self._session_commit_file(session_id).unlink(missing_ok=True)
        return cleaned_target and cleaned_on_pool

    def _record_staging_cleanup_result_locked(
        self,
        session_id: str,
        target_logical: str | None,
        cleaned: bool,
    ) -> bool:
        if not SAFE_STATE_ID_RE.fullmatch(session_id):
            return False
        pending = list(self._state.get("pendingStagingCleanup") or [])
        pending_targets = dict(self._state.get("pendingStagingTargets") or {})
        changed = False
        if cleaned:
            if session_id in pending:
                self._state["pendingStagingCleanup"] = [s for s in pending if s != session_id]
                changed = True
            if session_id in pending_targets:
                pending_targets.pop(session_id, None)
                self._state["pendingStagingTargets"] = pending_targets
                changed = True
        else:
            if session_id not in pending:
                pending.append(session_id)
                self._state["pendingStagingCleanup"] = pending
                changed = True
            if target_logical and pending_targets.get(session_id) != target_logical:
                pending_targets[session_id] = target_logical
                self._state["pendingStagingTargets"] = pending_targets
                changed = True
        return changed

    def _finish_session_artifact_cleanup(
        self,
        session_id: str,
        target_logical: str | None,
        *,
        persist_on_change: bool = True,
        remove_empty_parent: bool = True,
    ) -> None:
        cleaned = self._purge_session_disk_artifacts(
            session_id,
            target_logical,
            remove_empty_parent=remove_empty_parent,
        )
        with self._lock:
            changed = self._record_staging_cleanup_result_locked(session_id, target_logical, cleaned)
            if changed and persist_on_change:
                try:
                    self._persist_locked()
                except (OSError, SecurityBoundaryError):
                    pass

    def _remove_session_artifacts_locked(
        self,
        session_id: str,
        *,
        nas_target_path: str | None = None,
    ) -> None:
        target_logical = self._detach_session_mem_locked(session_id, nas_target_path=nas_target_path)
        cleaned = self._purge_session_disk_artifacts(session_id, target_logical)
        self._record_staging_cleanup_result_locked(session_id, target_logical, cleaned)

    @classmethod
    def _locate_matching_tombstone_file(
        cls,
        host_target_root: Path,
        rec_path: str,
        expected_stat: Any,
    ) -> Path | None:
        if not isinstance(rec_path, str) or not rec_path:
            return None
        try:
            cand = cls._locate_existing_regular_file_no_symlink(host_target_root, rec_path)
        except SecurityBoundaryError:
            return None
        if cand is None or not cls._lstat_matches_file_tombstone(cand, expected_stat):
            return None
        return cand

    def _reconcile_interrupted_commit(self, job_id: str, host_target_root: Path) -> None:
        """Reconcile an interrupted commit journal without holding `self._lock` during disk I/O.

        Caller MUST hold `self._job_lock(job_id)` and MUST NOT hold `self._lock`.
        """
        self._reconcile_pending_restore(job_id, host_target_root)
        with self._lock:
            job = next((j for j in self._state["jobs"] if j["id"] == job_id), None)
            if job is None:
                return
            active_sid = str(job.get("activeSessionId") or "")
            if not active_sid:
                return
            active_sess_live = self._sessions.get(active_sid)
            if (
                not isinstance(active_sess_live, dict)
                or active_sess_live.get("jobId") != job_id
                or not active_sess_live.get("commitStarted")
            ):
                return
            active_sess = {
                **active_sess_live,
                "deletePlan": dict(active_sess_live.get("deletePlan"))
                if isinstance(active_sess_live.get("deletePlan"), dict)
                else {},
                "dirDeletePlan": dict(active_sess_live.get("dirDeletePlan"))
                if isinstance(active_sess_live.get("dirDeletePlan"), dict)
                else {},
                "archivedDeletes": dict(active_sess_live.get("archivedDeletes"))
                if isinstance(active_sess_live.get("archivedDeletes"), dict)
                else {},
                "archivedDirDeletes": dict(active_sess_live.get("archivedDirDeletes"))
                if isinstance(active_sess_live.get("archivedDirDeletes"), dict)
                else {},
                "archivedVersions": dict(active_sess_live.get("archivedVersions"))
                if isinstance(active_sess_live.get("archivedVersions"), dict)
                else {},
                "publishedFiles": dict(active_sess_live.get("publishedFiles"))
                if isinstance(active_sess_live.get("publishedFiles"), dict)
                else {},
                "zeroPublishIntents": dict(active_sess_live.get("zeroPublishIntents"))
                if isinstance(active_sess_live.get("zeroPublishIntents"), dict)
                else {},
            }
            committed = dict(self._manifests.get(job_id) or {})
            tombs_doc = self._normalize_tombstones_doc(self._tombstones.get(job_id))

        try:
            sess_staging_dir = self._locate_existing_session_staging_dir(host_target_root, active_sid)
        except SecurityBoundaryError:
            sess_staging_dir = None
        staging_accessible = sess_staging_dir is not None

        target_manifest = active_sess.get("targetManifest") or {}
        delete_plan = active_sess["deletePlan"]
        dir_delete_plan = active_sess["dirDeletePlan"]
        archived_deletes = active_sess["archivedDeletes"]
        archived_dir_deletes = active_sess["archivedDirDeletes"]
        published_files = active_sess["publishedFiles"]
        file_tombs: dict[str, dict[str, Any]] = dict(tombs_doc["files"])
        dir_tombs: dict[str, list[int]] = dict(tombs_doc["dirs"])
        dirty = False
        tombs_dirty = False
        sess_dirty = False

        if isinstance(archived_dir_deletes, dict):
            for d_rel, d_stat in archived_dir_deletes.items():
                if not isinstance(d_rel, str) or not isinstance(d_stat, list) or len(d_stat) != 2:
                    continue
                try:
                    norm_dstat = [int(d_stat[0]), int(d_stat[1])]
                except (TypeError, ValueError):
                    continue
                tomb_dir = self._locate_existing_dir_no_symlink(host_target_root, d_rel)
                if tomb_dir is not None and self._lstat_matches_dir_tombstone(tomb_dir, norm_dstat):
                    if dir_tombs.get(d_rel) != norm_dstat:
                        dir_tombs[d_rel] = norm_dstat
                        tombs_dirty = True

        for orig_rel, dplan in dir_delete_plan.items():
            if not isinstance(orig_rel, str) or not isinstance(dplan, dict):
                continue
            target_rel = dplan.get("targetRel")
            src_stat = dplan.get("sourceStat")
            if not isinstance(target_rel, str) or not isinstance(src_stat, list) or len(src_stat) != 2:
                continue
            try:
                expected_mtime = int(src_stat[0])
                expected_ino = int(src_stat[1])
            except (TypeError, ValueError):
                continue
            tomb_dir = self._locate_existing_dir_no_symlink(host_target_root, target_rel)
            if tomb_dir is None:
                continue
            try:
                tomb_st = os.lstat(tomb_dir)
            except OSError:
                continue
            if stat.S_ISLNK(tomb_st.st_mode) or not stat.S_ISDIR(tomb_st.st_mode):
                continue
            tomb_vec = [int(tomb_st.st_mtime_ns), int(tomb_st.st_ino)]
            if tomb_vec != [expected_mtime, expected_ino] and not (
                expected_ino > 0 and int(tomb_st.st_ino) == expected_ino
            ):
                continue
            prefix = f"{orig_rel}/"
            for child in [k for k in committed if k.startswith(prefix)]:
                committed.pop(child)
                dirty = True
            for child_key in [k for k in file_tombs if k.startswith(prefix)]:
                file_tombs.pop(child_key, None)
                tombs_dirty = True
            for child_dir_key in [k for k in dir_tombs if k.startswith(prefix)]:
                dir_tombs.pop(child_dir_key, None)
                tombs_dirty = True
            if dir_tombs.get(target_rel) != tomb_vec:
                dir_tombs[target_rel] = tomb_vec
                tombs_dirty = True
            if archived_dir_deletes.get(target_rel) != tomb_vec:
                archived_dir_deletes[target_rel] = tomb_vec
                sess_dirty = True

        reconcile_deleted_paths = list(
            dict.fromkeys(
                [
                    *(active_sess.get("deletedPaths") or []),
                    *delete_plan.keys(),
                    *archived_deletes.keys(),
                ]
            )
        )
        for del_rel in reconcile_deleted_paths:
            if not isinstance(del_rel, str):
                continue
            dplan = delete_plan.get(del_rel)
            if isinstance(dplan, dict) and dplan.get("noop"):
                if del_rel in committed:
                    committed.pop(del_rel, None)
                    dirty = True
                continue
            existing_file = self._locate_existing_regular_file_no_symlink(host_target_root, del_rel)
            cur_src_triple = self._lstat_file_triple(existing_file)
            already_archived = (
                del_rel in archived_deletes
                or existing_file is None
                or (isinstance(dplan, dict) and cur_src_triple != dplan.get("sourceStat"))
            )
            if not already_archived:
                continue
            if del_rel in committed:
                committed.pop(del_rel, None)
                dirty = True
            rec_entry = archived_deletes.get(del_rel)
            if isinstance(rec_entry, dict) and isinstance(rec_entry.get("path"), str):
                rec_path = str(rec_entry["path"])
                rec_stat = rec_entry.get("stat")
                rec_vec: list[int] | None = None
                if isinstance(rec_stat, list) and len(rec_stat) == 3:
                    try:
                        rec_vec = [int(rec_stat[0]), int(rec_stat[1]), int(rec_stat[2])]
                    except (TypeError, ValueError):
                        rec_vec = None
                if (
                    rec_vec is not None
                    and self._locate_matching_tombstone_file(host_target_root, rec_path, rec_vec) is not None
                ):
                    norm_rec = {"path": rec_path, "stat": rec_vec}
                    if file_tombs.get(del_rel) != norm_rec:
                        file_tombs[del_rel] = norm_rec
                        tombs_dirty = True
                elif file_tombs.get(del_rel) == rec_entry:
                    file_tombs.pop(del_rel, None)
                    tombs_dirty = True
            elif isinstance(dplan, dict) and isinstance(dplan.get("targetRel"), str):
                target_rel = str(dplan["targetRel"])
                dplan_sz = _safe_int(dplan.get("sourceSize"), None)
                dplan_sha = dplan.get("sourceSha256")
                tomb_verified = (
                    self._verify_target_regular_file(
                        host_target_root,
                        target_rel,
                        dplan_sz,
                        str(dplan_sha),
                        None,
                    )
                    if dplan_sz is not None and isinstance(dplan_sha, str) and dplan_sha
                    else None
                )
                if tomb_verified is not None:
                    tomb_file = self._locate_existing_regular_file_no_symlink(host_target_root, target_rel)
                    tomb_triple = self._lstat_file_triple(tomb_file)
                    if tomb_triple is not None:
                        rec = {"path": target_rel, "stat": tomb_triple}
                        archived_deletes[del_rel] = rec
                        sess_dirty = True
                        if file_tombs.get(del_rel) != rec:
                            file_tombs[del_rel] = rec
                            tombs_dirty = True

        excluded_set = {
            p for p in (active_sess.get("excludedRelPaths") or []) if isinstance(p, str)
        }
        for rel in active_sess.get("uploadPaths") or []:
            if not isinstance(rel, str) or rel in excluded_set:
                continue
            meta = target_manifest.get(rel)
            if not isinstance(meta, dict):
                continue
            exp_sz = _safe_int(meta.get("size"), None)
            exp_sha = meta.get("sha256")
            if exp_sz is None or not isinstance(exp_sha, str) or not exp_sha:
                continue
            part_key = hashlib.sha256(rel.encode("utf-8")).hexdigest()
            part_exists = bool(
                staging_accessible
                and sess_staging_dir is not None
                and (sess_staging_dir / f"{part_key}.part").exists()
            )
            was_published_by_session = (rel in published_files) or (staging_accessible and not part_exists)
            if exp_sz == 0 and not was_published_by_session:
                intent = (active_sess.get("zeroPublishIntents") or {}).get(rel)
                if isinstance(intent, list) and len(intent) == 3:
                    existing = self._locate_existing_regular_file_no_symlink(host_target_root, rel)
                    if existing is not None:
                        try:
                            identity = os.lstat(existing)
                            was_published_by_session = (
                                [identity.st_dev, identity.st_ino, identity.st_mtime_ns] == intent
                            )
                        except OSError:
                            pass
            if not was_published_by_session:
                continue
            cur_stat = self._verify_target_regular_file(
                host_target_root, rel, exp_sz, exp_sha, published_files.get(rel)
            )
            if cur_stat is not None:
                if published_files.get(rel) != cur_stat:
                    published_files[rel] = cur_stat
                    sess_dirty = True
                new_entry = {"size": exp_sz, "sha256": exp_sha, "nasStat": cur_stat}
                if committed.get(rel) != new_entry:
                    committed[rel] = new_entry
                    dirty = True
                if rel in file_tombs:
                    t_entry = file_tombs.pop(rel, None)
                    tombs_dirty = True
                    if isinstance(t_entry, dict):
                        t_path = str(t_entry.get("path") or "")
                        t_stat = t_entry.get("stat")
                        if t_path:
                            stale_tomb = self._locate_matching_tombstone_file(
                                host_target_root, t_path, t_stat
                            )
                            if stale_tomb is not None:
                                stale_tomb.unlink(missing_ok=True)

        versions_dirty = False
        archived_versions_rec = active_sess.get("archivedVersions")
        if isinstance(archived_versions_rec, dict) and archived_versions_rec:
            reconciled_vers: dict[str, dict[str, Any]] = {}
            existing_vers_map = self._versions.get(job_id) or {}
            for v_rel, v_rec in archived_versions_rec.items():
                if not isinstance(v_rel, str) or not isinstance(v_rec, dict):
                    continue
                if v_rel not in published_files and v_rel not in archived_deletes:
                    continue
                vid = str(v_rec.get("versionId") or "").strip()
                if not SAFE_VERSION_ID_RE.fullmatch(vid):
                    continue
                if any(item.get("versionId") == vid for item in (existing_vers_map.get(v_rel) or [])):
                    continue
                if self._version_blob_exists(host_target_root, v_rec):
                    reconciled_vers[v_rel] = v_rec
            if reconciled_vers:
                self._merge_archived_versions_locked(job_id, reconciled_vers)
                versions_dirty = True

        if not (tombs_dirty or dirty or sess_dirty or versions_dirty):
            return
        owner_ids = self.sandbox.data_owner_ids() if os.name == "posix" and os.geteuid() == 0 else None
        if versions_dirty:
            self._persist_versions_index_locked(job_id, host_target_root, owner_ids=owner_ids)
        updated_tombs = {"files": file_tombs, "dirs": dir_tombs}
        commit_doc_out = self._extract_session_commit_doc(active_sess)
        with self._lock:
            job_now = next((j for j in self._state["jobs"] if j["id"] == job_id), None)
            if job_now is None or str(job_now.get("activeSessionId") or "") != active_sid:
                return
            live_sess = self._sessions.get(active_sid)
            if not isinstance(live_sess, dict) or live_sess.get("jobId") != job_id:
                return
            if sess_dirty:
                for ck, cv in commit_doc_out.items():
                    live_sess[ck] = cv
            if versions_dirty:
                ver_bytes, ver_count = self._compute_versions_totals(self._versions.get(job_id) or {})
                job_now["versionArchiveBytes"] = ver_bytes
                job_now["versionArchiveCount"] = ver_count
                self._persist_locked()
        if tombs_dirty:
            self._write_bounded_json(self._tombstones_file(job_id), updated_tombs)
            self._tombstones[job_id] = updated_tombs
        if sess_dirty and SAFE_STATE_ID_RE.fullmatch(active_sid):
            try:
                self._write_commit_journal_json(
                    self._session_commit_file(active_sid),
                    commit_doc_out,
                )
            except (OSError, SecurityBoundaryError):
                pass

        if dirty:
            self._write_manifest_snapshot_locked(job_id, committed)
            self._manifests[job_id] = committed

    def _verify_job_ownership_locked(self, job: dict[str, Any], auth_device_id: str | None) -> None:
        if auth_device_id is None:
            return
        dev = (self._state.get("devices") or {}).get(auth_device_id)
        if not isinstance(dev, dict) or dev.get("revoked"):
            raise SecurityBoundaryError(
                "DEVICE_REVOKED",
                "该电脑设备授权已被吊销，请重新配对",
                int(HTTPStatus.UNAUTHORIZED),
            )
        if job.get("deviceId") != auth_device_id:
            raise SecurityBoundaryError(
                "DEVICE_JOB_FORBIDDEN",
                "无权操作不属于当前已配对电脑的备份任务",
                int(HTTPStatus.FORBIDDEN),
            )

    def get_resumable_session(
        self,
        *,
        job_id: str,
        auth_device_id: str | None = None,
    ) -> dict[str, Any]:
        with self._job_lock(job_id):
            expired_cleanup: tuple[str, str | None] | None = None
            with self._lock:
                job = self._find_job_locked(job_id)
                self._verify_job_ownership_locked(job, auth_device_id)
                active_sid = str(job.get("activeSessionId") or "")
                if not active_sid:
                    return {"ok": True, "session": None}
                sess = self._sessions.get(active_sid)
                if not isinstance(sess, dict) or sess.get("jobId") != job_id:
                    return {"ok": True, "session": None}
                now_ts = int(self.wall_clock())
                created_at = _safe_int(sess.get("createdAt"), now_ts) or now_ts
                if not sess.get("commitStarted") and (now_ts - created_at) > SESSION_MAX_AGE_SEC:
                    job["activeSessionId"] = None
                    self._persist_locked()
                    resolved_tp = self._detach_session_mem_locked(
                        active_sid, nas_target_path=str(job.get("nasTargetPath") or "")
                    )
                    expired_cleanup = (active_sid, resolved_tp)
                else:
                    nas_target_path = str(job["nasTargetPath"])
            if expired_cleanup is not None:
                self._finish_session_artifact_cleanup(expired_cleanup[0], expired_cleanup[1])
                return {"ok": True, "session": None}

            host_target_root: Path | None = None
            if self.sandbox.is_pool_ready():
                try:
                    _, host_target_root = self.sandbox.ensure_host_dir(nas_target_path)
                except SecurityBoundaryError:
                    host_target_root = None
            if host_target_root is None:
                raise SecurityBoundaryError(
                    "DATA_POOL_NOT_READY",
                    "备份目标暂不可用，请稍后重试",
                    int(HTTPStatus.SERVICE_UNAVAILABLE),
                )
            self._reconcile_interrupted_commit(job_id, host_target_root)

            with self._lock:
                job = self._find_job_locked(job_id)
                self._verify_job_ownership_locked(job, auth_device_id)
                sess = self._sessions.get(active_sid)
                if (
                    str(job.get("activeSessionId") or "") != active_sid
                    or not isinstance(sess, dict)
                    or sess.get("jobId") != job_id
                ):
                    return {"ok": True, "session": None}
                upload_paths_snap = list(sess.get("uploadPaths") or [])
                uploaded_offsets_snap = dict(sess.get("uploadedOffsets") or {})
                target_manifest_snap = sess.get("targetManifest") or {}

            staging_dir = self._locate_existing_session_staging_dir(host_target_root, active_sid)
            offsets_changed = False
            cleaned_offsets: dict[str, int] = {}
            for rel in upload_paths_snap:
                rec_off = int(uploaded_offsets_snap.get(rel, 0))
                exp_sz = int(target_manifest_snap[rel]["size"])
                if exp_sz == 0:
                    actual_off = 0
                elif staging_dir is None:
                    actual_off = 0
                else:
                    part_key = hashlib.sha256(rel.encode("utf-8")).hexdigest()
                    part_file = staging_dir / f"{part_key}.part"
                    try:
                        lst = os.lstat(part_file)
                        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
                            actual_off = 0
                        else:
                            actual_off = min(rec_off, exp_sz, int(lst.st_size))
                    except OSError:
                        actual_off = 0
                cleaned_offsets[rel] = actual_off
                if actual_off != rec_off:
                    offsets_changed = True

            with self._lock:
                job = self._find_job_locked(job_id)
                self._verify_job_ownership_locked(job, auth_device_id)
                sess = self._sessions.get(active_sid)
                if (
                    str(job.get("activeSessionId") or "") != active_sid
                    or not isinstance(sess, dict)
                    or sess.get("jobId") != job_id
                ):
                    return {"ok": True, "session": None}
                if offsets_changed:
                    sess["uploadedOffsets"].update(cleaned_offsets)
                    try:
                        self._write_bounded_json(self._session_offsets_file(active_sid), sess["uploadedOffsets"])
                    except (OSError, SecurityBoundaryError):
                        pass

                upload_set = set(sess.get("uploadPaths") or [])
                return {
                    "ok": True,
                    "session": {
                        "sessionId": active_sid,
                        "jobId": job_id,
                        "baseGeneration": _safe_int(sess.get("baseGeneration"), 0) or 0,
                        "mode": sess.get("mode", "full"),
                        "runId": sess.get("runId"),
                        "commitStarted": bool(sess.get("commitStarted", False)),
                        "uploadPaths": list(sess.get("uploadPaths") or []),
                        "uploadedOffsets": cleaned_offsets,
                        "targetManifest": {
                            rel: {"size": int(m["size"]), "sha256": str(m["sha256"])}
                            for rel, m in (sess.get("targetManifest") or {}).items()
                            if rel in upload_set
                        },
                        "totalBytes": int(sess.get("totalBytes") or 0),
                        "createdAt": created_at,
                    },
                }

    @_tracked_transfer_call
    def plan_incremental_sync(
        self,
        *,
        job_id: str,
        files: list[dict[str, Any]],
        mode: str = "full",
        run_id: str | None = None,
        auth_device_id: str | None = None,
        full_verify: bool = False,
    ) -> dict[str, Any]:
        if mode not in ("full", "batch"):
            raise SecurityBoundaryError(
                "INVALID_PLAN_MODE",
                "增量计划模式必须为 full 或 batch",
                int(HTTPStatus.BAD_REQUEST),
            )
        cleaned_run_id: str | None = None
        if run_id is not None and str(run_id).strip():
            cleaned_run_id = str(run_id).strip()
            if not SAFE_STATE_ID_RE.fullmatch(cleaned_run_id):
                raise SecurityBoundaryError("INVALID_RUN_ID", "运行标识格式非法", int(HTTPStatus.BAD_REQUEST))
        if not isinstance(files, list) or len(files) > 10000:
            raise SecurityBoundaryError(
                "INVALID_MANIFEST",
                "文件增量清单格式无效或单批条目超出上限",
                int(HTTPStatus.BAD_REQUEST),
            )
        normalized_manifest: dict[str, dict[str, Any]] = {}
        for entry in files:
            if not isinstance(entry, dict):
                raise SecurityBoundaryError("INVALID_MANIFEST_ENTRY", "清单条目必须为对象", int(HTTPStatus.BAD_REQUEST))
            rel = validate_backup_rel_path(entry.get("relPath"))
            if rel in normalized_manifest:
                raise SecurityBoundaryError(
                    "DUPLICATE_REL_PATH",
                    f"备份增量清单存在重复或冲突的目标路径: {rel}",
                    int(HTTPStatus.CONFLICT),
                )
            size = entry.get("size")
            sha256_hex = str(entry.get("sha256", "")).strip().lower()
            if not isinstance(size, int) or isinstance(size, bool) or size < 0 or not SHA256_HEX_RE.fullmatch(sha256_hex):
                raise SecurityBoundaryError(
                    "INVALID_MANIFEST_ENTRY",
                    "清单条目必须提供非负整数 size 与 64 位十六进制 sha256",
                    int(HTTPStatus.BAD_REQUEST),
                )
            normalized_manifest[rel] = {"size": size, "sha256": sha256_hex}

        for rel in normalized_manifest:
            parts = PurePosixPath(rel).parts
            for depth in range(1, len(parts)):
                if "/".join(parts[:depth]) in normalized_manifest:
                    raise SecurityBoundaryError(
                        "INVALID_MANIFEST",
                        "备份清单中同一相对路径不能同时声明为文件与目录",
                        int(HTTPStatus.BAD_REQUEST),
                    )

        with self._job_lock(job_id):
            with self._lock:
                job = self._find_job_locked(job_id)
                self._verify_job_ownership_locked(job, auth_device_id)
                if job.get("status") == "paused":
                    raise SecurityBoundaryError(
                        "JOB_PAUSED",
                        "备份任务已暂停，请先恢复任务后再生成增量计划",
                        int(HTTPStatus.CONFLICT),
                    )
                nas_target_path = str(job["nasTargetPath"])
                other_targets = [
                    str(other.get("nasTargetPath") or "")
                    for other in self._state["jobs"]
                    if other.get("id") != job_id
                ]

            with self._heavy_io_sem:
                norm_nas_target, host_target_root = self.sandbox.ensure_host_dir(nas_target_path)
                self._ensure_no_target_conflict_against(norm_nas_target, host_target_root, other_targets)
                self._reconcile_interrupted_commit(job_id, host_target_root)

                with self._lock:
                    job = self._find_job_locked(job_id)
                    self._verify_job_ownership_locked(job, auth_device_id)
                    if job.get("status") == "paused":
                        raise SecurityBoundaryError(
                            "JOB_PAUSED",
                            "备份任务已暂停，请先恢复任务后再生成增量计划",
                            int(HTTPStatus.CONFLICT),
                        )
                    base_generation = _safe_int(job.get("manifestGeneration", 0), 0) or 0
                    committed: dict[str, dict[str, Any]] = self._manifests.get(job_id) or {}
                    tombs_doc = self._normalize_tombstones_doc(self._tombstones.get(job_id))

                added_paths: list[str] = []
                modified_paths: list[str] = []
                unchanged_paths: list[str] = []
                for rel, meta in sorted(normalized_manifest.items()):
                    prev = committed.get(rel)
                    if not isinstance(prev, dict):
                        added_paths.append(rel)
                    elif (
                        prev.get("sha256") == meta["sha256"]
                        and _safe_int(prev.get("size"), -1) == meta["size"]
                        and self._verify_target_regular_file(
                            host_target_root,
                            rel,
                            int(meta["size"]),
                            str(meta["sha256"]),
                            prev.get("nasStat"),
                            full_verify=bool(full_verify),
                        )
                        is not None
                    ):
                        unchanged_paths.append(rel)
                    else:
                        modified_paths.append(rel)

                deleted_paths = (
                    []
                    if mode == "batch"
                    else sorted(rel for rel in committed if rel not in normalized_manifest)
                )
                upload_paths = added_paths + modified_paths
                self._ensure_no_foreign_path_type_conflict(
                    host_target_root,
                    upload_paths=upload_paths,
                    deleted_set=set(deleted_paths),
                    committed_manifest=committed,
                    file_tombstones=tombs_doc["files"],
                    dir_tombstones=tombs_doc["dirs"],
                    allow_owned_ancestor_files=(mode == "batch"),
                )
                total_upload_bytes = sum(normalized_manifest[p]["size"] for p in upload_paths)
                self.sandbox.assert_pool_space_available(total_upload_bytes)

            stale_cleanup_targets: list[tuple[str, str | None]] = []
            with self._lock:
                job = self._find_job_locked(job_id)
                self._verify_job_ownership_locked(job, auth_device_id)
                if job.get("status") == "paused":
                    raise SecurityBoundaryError(
                        "JOB_PAUSED",
                        "备份任务已暂停，请先恢复任务后再生成增量计划",
                        int(HTTPStatus.CONFLICT),
                    )
                if (_safe_int(job.get("manifestGeneration", 0), 0) or 0) != base_generation:
                    raise SecurityBoundaryError(
                        "STALE_BACKUP_SESSION",
                        "备份任务清单版本在规划期间发生变化，请重新生成增量计划",
                        int(HTTPStatus.CONFLICT),
                    )
                self._ensure_no_target_conflict_locked(
                    norm_nas_target, host_target_root, exclude_job_id=job_id
                )

                session_id = f"sync-{secrets.token_hex(8)}"
                session_dir_path = host_target_root / PCBACKUP_STAGING_DIRNAME / session_id

                stale_sids = [s for s, sdoc in self._sessions.items() if sdoc.get("jobId") == job_id]
                prev_job = copy.deepcopy(job)
                prev_pending = list(self._state.get("pendingStagingCleanup") or [])
                prev_pending_targets = dict(self._state.get("pendingStagingTargets") or {})
                superseded_ids = list(job.get("supersededSessionIds") or [])
                for stale_sid in stale_sids:
                    if stale_sid not in superseded_ids:
                        superseded_ids.append(stale_sid)

                initial_offsets = {p: 0 for p in upload_paths}
                plan_doc = {
                    "sessionId": session_id,
                    "jobId": job_id,
                    "nasTargetPath": norm_nas_target,
                    "baseGeneration": base_generation,
                    "mode": mode,
                    "runId": cleaned_run_id,
                    "stagingDir": str(session_dir_path),
                    "targetManifest": normalized_manifest,
                    "uploadPaths": upload_paths,
                    "deletedPaths": deleted_paths,
                    "totalBytes": total_upload_bytes,
                    "createdAt": int(self.wall_clock()),
                }
                plan_file = self._session_plan_file(session_id)
                offsets_file = self._session_offsets_file(session_id)
                popped_stale: dict[str, dict[str, Any]] = {}
                try:
                    self._write_bounded_json(plan_file, plan_doc)
                    self._write_bounded_json(offsets_file, initial_offsets)
                    for stale_sid in stale_sids:
                        popped = self._sessions.pop(stale_sid, None)
                        if popped is not None:
                            popped_stale[stale_sid] = popped
                    self._sessions[session_id] = {**plan_doc, "uploadedOffsets": initial_offsets}
                    self._session_flush_meta[session_id] = (0, float(self.wall_clock()))
                    job["supersededSessionIds"] = superseded_ids[-16:]
                    job["activeSessionId"] = session_id
                    if cleaned_run_id:
                        job["runId"] = cleaned_run_id

                    job["addedFiles"] = len(added_paths)
                    job["modifiedFiles"] = len(modified_paths)
                    job["unchangedFiles"] = len(unchanged_paths)
                    job["deletedMarkedFiles"] = len(deleted_paths)
                    job["serverConfirmedCompleted"] = False
                    if total_upload_bytes == 0:
                        job["percent"] = 100
                        job["status"] = "confirming"
                        job["phase"] = "confirming"
                        job["transferredBytesText"] = "0 B / 0 B"
                        job["lastSyncAt"] = "增量比对完成（无新增字节）· 等待提交确认"
                    else:
                        job["percent"] = 0
                        job["status"] = "transferring"
                        job["phase"] = "transferring"
                        job["transferredBytesText"] = f"0 B / {format_bytes_human(total_upload_bytes)}"
                        job["lastSyncAt"] = "正在传输增量分块 (0%)…"
                    self._persist_locked()
                except Exception:
                    job.clear()
                    job.update(prev_job)
                    self._sessions.pop(session_id, None)
                    self._session_flush_meta.pop(session_id, None)
                    self._session_dirty_parts.pop(session_id, None)
                    self._sessions.update(popped_stale)
                    self._state["pendingStagingCleanup"] = prev_pending
                    self._state["pendingStagingTargets"] = prev_pending_targets
                    plan_file.unlink(missing_ok=True)
                    offsets_file.unlink(missing_ok=True)
                    raise

                for stale_sid in stale_sids:
                    stale = popped_stale.get(stale_sid) or {}
                    resolved_tp = self._detach_session_mem_locked(
                        stale_sid, nas_target_path=str(stale.get("nasTargetPath") or norm_nas_target)
                    )
                    stale_cleanup_targets.append((stale_sid, resolved_tp))
                if cleaned_run_id:
                    overlay = self._live_job_overlay.get(job_id)
                    if isinstance(overlay, dict):
                        overlay["runId"] = cleaned_run_id
                job_view = self._public_job_view(job)

            for stale_sid, resolved_tp in stale_cleanup_targets:
                self._finish_session_artifact_cleanup(stale_sid, resolved_tp)

            return {
                "ok": True,
                "sessionId": session_id,
                "mode": mode,
                "runId": cleaned_run_id,
                "uploadPaths": upload_paths,
                "unchangedPaths": unchanged_paths,
                "deletedPaths": deleted_paths,
                "totalUploadBytes": total_upload_bytes,
                "job": job_view,
            }

    @_tracked_transfer_call
    def upload_chunk(
        self,
        *,
        job_id: str,
        session_id: str,
        rel_path: Any,
        offset: int,
        chunk_bytes: bytes,
        chunk_sha256: str | None = None,
        file_sha256: str | None = None,
        auth_device_id: str | None = None,
    ) -> dict[str, Any]:
        norm_rel = validate_backup_rel_path(rel_path)
        if len(chunk_bytes) > self.MAX_CHUNK_BYTES:
            raise SecurityBoundaryError(
                "CHUNK_TOO_LARGE",
                "单片上传体积超出上限",
                int(HTTPStatus.BAD_REQUEST),
            )
        if chunk_sha256 is not None and chunk_sha256 != "":
            norm_chunk_sha = chunk_sha256.strip().lower()
            if not SHA256_HEX_RE.fullmatch(norm_chunk_sha):
                raise SecurityBoundaryError("INVALID_CHECKSUM", "分片摘要格式无效", int(HTTPStatus.BAD_REQUEST))
            if hashlib.sha256(chunk_bytes).hexdigest() != norm_chunk_sha:
                raise SecurityBoundaryError("CHUNK_CHECKSUM_MISMATCH", "分片内容 SHA-256 校验失败", int(HTTPStatus.BAD_REQUEST))

        with self._job_lock(job_id):
            stale_cleanup_target: str | None = None
            stale_detected = False
            with self._lock:
                job = self._find_job_locked(job_id)
                self._verify_job_ownership_locked(job, auth_device_id)
                if job.get("status") == "paused":
                    raise SecurityBoundaryError(
                        "JOB_PAUSED",
                        "备份任务已暂停，请先恢复任务后再继续上传分片",
                        int(HTTPStatus.CONFLICT),
                    )
                if session_id in (job.get("supersededSessionIds") or []):
                    raise SecurityBoundaryError(
                        "STALE_BACKUP_SESSION",
                        "当前增量备份会话已被更新的备份计划取代，请重新生成增量清单",
                        int(HTTPStatus.CONFLICT),
                    )
                sess = self._sessions.get(session_id)
                if not isinstance(sess, dict) or sess.get("jobId") != job_id:
                    raise SecurityBoundaryError(
                        "SESSION_NOT_FOUND",
                        "未找到对应的增量备份传输会话",
                        int(HTTPStatus.NOT_FOUND),
                    )
                base_generation = int(job.get("manifestGeneration", 0))
                if int(sess.get("baseGeneration", 0)) != base_generation or (
                    job.get("activeSessionId") and job.get("activeSessionId") != session_id
                ):
                    stale_cleanup_target = self._detach_session_mem_locked(session_id)
                    stale_detected = True
                else:
                    if sess.get("commitStarted"):
                        raise SecurityBoundaryError(
                            "COMMIT_IN_PROGRESS",
                            "当前增量备份会话已进入提交落盘阶段，禁止继续上传分片，请重试提交或重新生成增量计划",
                            int(HTTPStatus.CONFLICT),
                        )
                    if norm_rel not in sess["uploadedOffsets"]:
                        raise SecurityBoundaryError(
                            "UNPLANNED_FILE",
                            "禁止上传不在本次增量计划中的文件",
                            int(HTTPStatus.FORBIDDEN),
                        )
                    expected_meta = sess["targetManifest"][norm_rel]
                    if file_sha256 is not None and file_sha256 != "":
                        norm_file_sha = file_sha256.strip().lower()
                        if norm_file_sha != str(expected_meta["sha256"]):
                            raise SecurityBoundaryError(
                                "FILE_VERSION_CONFLICT",
                                f"文件 {norm_rel} 本地内容已变更，与当前传输会话版本不一致，请重新规划",
                                int(HTTPStatus.CONFLICT),
                            )
                    current_offset = int(sess["uploadedOffsets"][norm_rel])
                    nas_target_path = str(job["nasTargetPath"])
                    expected_size_int = int(expected_meta["size"])
                    is_idempotent_replay = offset < current_offset
                    if is_idempotent_replay:
                        if offset + len(chunk_bytes) > current_offset:
                            raise SecurityBoundaryError(
                                "OFFSET_MISMATCH",
                                f"重传分片边界超出服务端当前偏移量 {current_offset}",
                                int(HTTPStatus.CONFLICT),
                            )
                        if len(chunk_bytes) == 0:
                            return {
                                "ok": True,
                                "relPath": norm_rel,
                                "nextOffset": current_offset,
                                "idempotentReplay": True,
                                "job": self._public_job_view(job),
                            }
                        other_offsets_sum = 0
                        total = int(sess["totalBytes"])
                        last_flushed_bytes, last_flushed_at = (0, 0.0)
                        dirty_parts_snapshot: list[Path] = []
                        new_offset = current_offset
                    else:
                        if offset != current_offset:
                            raise SecurityBoundaryError(
                                "OFFSET_MISMATCH",
                                f"断点偏移量不匹配，服务端当前偏移量为 {current_offset}",
                                int(HTTPStatus.CONFLICT),
                            )
                        new_offset = current_offset + len(chunk_bytes)
                        if new_offset > expected_size_int:
                            raise SecurityBoundaryError(
                                "FILE_SIZE_OVERFLOW",
                                "分片累计字节数超出清单声明大小",
                                int(HTTPStatus.BAD_REQUEST),
                            )
                        other_offsets_sum = sum(
                            int(v) for k, v in sess["uploadedOffsets"].items() if k != norm_rel
                        )
                        total = int(sess["totalBytes"])
                        last_flushed_bytes, last_flushed_at = self._session_flush_meta.get(session_id, (0, 0.0))
                        dirty_parts_snapshot = sorted(
                            list(self._session_dirty_parts.get(session_id) or ()), key=str
                        )

            if stale_detected:
                self._finish_session_artifact_cleanup(session_id, stale_cleanup_target)
                raise SecurityBoundaryError(
                    "STALE_BACKUP_SESSION",
                    "当前增量备份会话所基于的历史清单版本已过期，请重新生成增量清单",
                    int(HTTPStatus.CONFLICT),
                )

            _, host_target_root = self.sandbox.ensure_host_dir(nas_target_path)
            part_key = hashlib.sha256(norm_rel.encode("utf-8")).hexdigest()

            if is_idempotent_replay:
                staging_existing = self._locate_existing_session_staging_dir(host_target_root, session_id)
                part_existing = (staging_existing / f"{part_key}.part") if staging_existing is not None else None
                if part_existing is None or part_existing.is_symlink() or not part_existing.is_file():
                    raise SecurityBoundaryError(
                        "CHUNK_CONFLICT",
                        "暂存分片文件不可读，无法确认重传一致性",
                        int(HTTPStatus.CONFLICT),
                    )
                rflags = (
                    os.O_RDONLY
                    | getattr(os, "O_NOFOLLOW", 0)
                    | getattr(os, "O_CLOEXEC", 0)
                    | getattr(os, "O_BINARY", 0)
                )
                rfd = os.open(part_existing, rflags)
                try:
                    os.lseek(rfd, offset, os.SEEK_SET)
                    existing_chunks: list[bytes] = []
                    rem = len(chunk_bytes)
                    while rem > 0:
                        buf = os.read(rfd, rem)
                        if not buf:
                            break
                        existing_chunks.append(buf)
                        rem -= len(buf)
                    existing_slice = b"".join(existing_chunks)
                finally:
                    os.close(rfd)
                if existing_slice != chunk_bytes:
                    raise SecurityBoundaryError(
                        "CHUNK_CONFLICT",
                        f"重传分片与已暂存字节不一致（offset={offset}），禁止拼接不同内容",
                        int(HTTPStatus.CONFLICT),
                    )
                with self._lock:
                    job = self._find_job_locked(job_id)
                    self._verify_job_ownership_locked(job, auth_device_id)
                    return {
                        "ok": True,
                        "relPath": norm_rel,
                        "nextOffset": current_offset,
                        "idempotentReplay": True,
                        "job": self._public_job_view(job),
                    }

            self.sandbox.assert_pool_space_available(len(chunk_bytes))

            next_transferred = other_offsets_sum + new_offset
            now_ts = float(self.wall_clock())
            should_flush_flash = (
                total < 65536
                or last_flushed_bytes == 0
                or new_offset >= expected_size_int
                or next_transferred >= total
                or (next_transferred - last_flushed_bytes) >= self.CHECKPOINT_FLUSH_BYTES
                or (now_ts - last_flushed_at) >= self.CHECKPOINT_FLUSH_SEC
            )

            staging_dir = self._target_session_staging_dir(host_target_root, session_id, create=True)
            assert staging_dir is not None
            part_file = staging_dir / f"{part_key}.part"
            if part_file.is_symlink():
                raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "分片暂存目标不允许为符号链接")
            flags = (
                os.O_WRONLY
                | os.O_CREAT
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_CLOEXEC", 0)
            )
            if hasattr(os, "O_BINARY"):
                flags |= getattr(os, "O_BINARY")
            try:
                fd = os.open(part_file, flags, 0o600)
            except OSError as exc:
                if exc.errno == getattr(errno, "ELOOP", -1):
                    raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "分片暂存目标不允许为符号链接") from exc
                raise
            try:
                fst = os.fstat(fd)
                if not stat.S_ISREG(fst.st_mode):
                    raise SecurityBoundaryError("NON_REGULAR_STAGING_FILE", "分片暂存目标不是常规文件")
                os.lseek(fd, current_offset, os.SEEK_SET)
                written = 0
                while written < len(chunk_bytes):
                    n = os.write(fd, chunk_bytes[written:])
                    if n <= 0:
                        raise OSError("short chunk write")
                    written += n
                if should_flush_flash:
                    os.fsync(fd)
            finally:
                os.close(fd)

            synced_other_parts: list[Path] = []
            if should_flush_flash:
                # Sync any other dirty `.part` files in this session FIRST before persisting offsets JSON!
                other_dirty = [p for p in dirty_parts_snapshot if p != part_file]
                if other_dirty:
                    synced_other_parts = self._fsync_part_paths(other_dirty)

            with self._lock:
                job = self._find_job_locked(job_id)
                self._verify_job_ownership_locked(job, auth_device_id)
                if job.get("status") == "paused":
                    raise SecurityBoundaryError(
                        "JOB_PAUSED",
                        "备份任务已暂停，请先恢复任务后再继续上传分片",
                        int(HTTPStatus.CONFLICT),
                    )
                if session_id in (job.get("supersededSessionIds") or []):
                    raise SecurityBoundaryError(
                        "STALE_BACKUP_SESSION",
                        "当前增量备份会话已被更新的备份计划取代，请重新生成增量清单",
                        int(HTTPStatus.CONFLICT),
                    )
                sess = self._sessions.get(session_id)
                if not isinstance(sess, dict) or sess.get("jobId") != job_id:
                    raise SecurityBoundaryError(
                        "SESSION_NOT_FOUND",
                        "未找到对应的增量备份传输会话",
                        int(HTTPStatus.NOT_FOUND),
                    )
                if (
                    int(sess.get("baseGeneration", 0)) != base_generation
                    or int(job.get("manifestGeneration", 0)) != base_generation
                    or (job.get("activeSessionId") and job.get("activeSessionId") != session_id)
                ):
                    raise SecurityBoundaryError(
                        "STALE_BACKUP_SESSION",
                        "当前增量备份会话所基于的历史清单版本已过期，请重新生成增量清单",
                        int(HTTPStatus.CONFLICT),
                    )
                if sess.get("commitStarted"):
                    raise SecurityBoundaryError(
                        "COMMIT_IN_PROGRESS",
                        "当前增量备份会话已进入提交落盘阶段，禁止继续上传分片，请重试提交或重新生成增量计划",
                        int(HTTPStatus.CONFLICT),
                    )

                if should_flush_flash:
                    self._discard_dirty_parts_locked(session_id, [*synced_other_parts, part_file])
                else:
                    self._session_dirty_parts.setdefault(session_id, set()).add(part_file)

                prev_job = copy.deepcopy(job)
                sess["uploadedOffsets"][norm_rel] = new_offset
                transferred = next_transferred
                pct = 100 if total == 0 else min(100, int((transferred * 100) // total))
                job["percent"] = pct
                job["serverConfirmedCompleted"] = False
                job["transferredBytesText"] = f"{format_bytes_human(transferred)} / {format_bytes_human(total)}"
                if transferred >= total:
                    # Type B semantic: 100% uploaded stays `confirming` until commit verifies SHA-256 & replaces!
                    job["status"] = "confirming"
                    job["phase"] = "confirming"
                    job["lastSyncAt"] = "分块上传已完成 · 等待服务端完整性校验与落盘确认"
                else:
                    job["status"] = "transferring"
                    job["phase"] = "transferring"
                    job["lastSyncAt"] = f"正在传输增量分块 ({pct}%)…"

                if should_flush_flash:
                    try:
                        self._write_bounded_json(self._session_offsets_file(session_id), sess["uploadedOffsets"])
                    except Exception:
                        job.clear()
                        job.update(prev_job)
                        sess["uploadedOffsets"][norm_rel] = current_offset
                        raise
                    try:
                        self._persist_locked()
                    except Exception:
                        job.clear()
                        job.update(prev_job)
                        sess["uploadedOffsets"][norm_rel] = current_offset
                        try:
                            self._write_bounded_json(self._session_offsets_file(session_id), sess["uploadedOffsets"])
                        except (OSError, SecurityBoundaryError):
                            pass
                        raise
                    self._session_flush_meta[session_id] = (transferred, now_ts)
                return {
                    "ok": True,
                    "relPath": norm_rel,
                    "nextOffset": new_offset,
                    "idempotentReplay": False,
                    "job": self._public_job_view(job),
                }

    @staticmethod
    def _preflight_verify_no_symlinks(root_dir: Path, rel_posix: str) -> None:
        parts = PurePosixPath(rel_posix).parts
        curr = root_dir
        for idx, seg in enumerate(parts):
            curr = curr / seg
            try:
                lst = os.lstat(curr)
            except (FileNotFoundError, NotADirectoryError):
                return
            if stat.S_ISLNK(lst.st_mode):
                raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "备份目标路径不允许包含符号链接")
            if idx < len(parts) - 1 and not stat.S_ISDIR(lst.st_mode):
                return
            if idx == len(parts) - 1 and stat.S_ISDIR(lst.st_mode):
                for walk_root, dirnames, filenames in os.walk(curr, followlinks=False):
                    wpath = Path(walk_root)
                    if wpath == root_dir:
                        for hidden_dir in (PCBACKUP_STAGING_DIRNAME, PCBACKUP_VERSIONS_DIRNAME):
                            if hidden_dir in dirnames:
                                dirnames.remove(hidden_dir)
                    for name in (*dirnames, *filenames):
                        entry_st = os.lstat(wpath / name)
                        if stat.S_ISLNK(entry_st.st_mode):
                            raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "待转换目录内包含符号链接，拒绝操作")

    @staticmethod
    def _locate_existing_regular_file_no_symlink(root_dir: Path, rel_posix: str) -> Path | None:
        if not rel_posix or rel_posix.startswith("/"):
            return None
        parts = PurePosixPath(rel_posix).parts
        if not parts or any(seg in ("", ".", "..", "/") or "/" in seg or "\\" in seg for seg in parts):
            return None
        curr = root_dir
        for seg in parts[:-1]:
            curr = curr / seg
            try:
                lst = os.lstat(curr)
            except OSError:
                return None
            if stat.S_ISLNK(lst.st_mode):
                raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "备份目标子目录不允许包含符号链接")
            if not stat.S_ISDIR(lst.st_mode):
                return None
        leaf = curr / parts[-1]
        try:
            leaf_st = os.lstat(leaf)
        except OSError:
            return None
        if stat.S_ISLNK(leaf_st.st_mode):
            raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "拒绝操作符号链接目标")
        if stat.S_ISREG(leaf_st.st_mode):
            return leaf
        return None

    @staticmethod
    def _locate_existing_dir_no_symlink(root_dir: Path, rel_posix: str) -> Path | None:
        if not rel_posix or rel_posix.startswith("/"):
            return None
        parts = PurePosixPath(rel_posix).parts
        if not parts or any(seg in ("", ".", "..", "/") or "/" in seg or "\\" in seg for seg in parts):
            return None
        curr = root_dir
        for seg in parts[:-1]:
            curr = curr / seg
            try:
                lst = os.lstat(curr)
            except OSError:
                return None
            if stat.S_ISLNK(lst.st_mode):
                raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "备份目标子目录不允许包含符号链接")
            if not stat.S_ISDIR(lst.st_mode):
                return None
        leaf = curr / parts[-1]
        try:
            leaf_st = os.lstat(leaf)
        except OSError:
            return None
        if stat.S_ISLNK(leaf_st.st_mode):
            raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "拒绝操作符号链接目标")
        if stat.S_ISDIR(leaf_st.st_mode):
            return leaf
        return None

    @classmethod
    def _ensure_no_foreign_path_type_conflict(
        cls,
        root_dir: Path,
        *,
        upload_paths: list[str],
        deleted_set: set[str],
        committed_manifest: dict[str, dict[str, Any]],
        file_tombstones: dict[str, dict[str, Any]],
        dir_tombstones: dict[str, list[int]],
        allow_owned_ancestor_files: bool = False,
    ) -> None:
        if not upload_paths:
            return
        owned_tombstone_files: dict[str, list[int]] | None = None
        tracked_dirs: set[str] | None = None
        verified_owned_ancestors: set[str] = set()

        for rel in upload_paths:
            parts = PurePosixPath(rel).parts
            curr = root_dir
            ancestor_will_be_archived = False
            for idx, seg in enumerate(parts[:-1]):
                anc_rel = "/".join(parts[: idx + 1])
                curr = curr / seg
                try:
                    lst = os.lstat(curr)
                except OSError:
                    ancestor_will_be_archived = True
                    break
                if stat.S_ISLNK(lst.st_mode):
                    raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "备份目标子目录不允许包含符号链接")
                if not stat.S_ISDIR(lst.st_mode):
                    if anc_rel not in deleted_set:
                        owned_anc_verified = False
                        if allow_owned_ancestor_files and stat.S_ISREG(lst.st_mode):
                            if anc_rel in verified_owned_ancestors:
                                owned_anc_verified = True
                            else:
                                anc_meta = committed_manifest.get(anc_rel)
                                anc_size = _safe_int(anc_meta.get("size"), None) if isinstance(anc_meta, dict) else None
                                anc_sha = anc_meta.get("sha256") if isinstance(anc_meta, dict) else None
                                if (
                                    anc_size is not None
                                    and isinstance(anc_sha, str)
                                    and anc_sha
                                    and cls._verify_target_regular_file(
                                        root_dir,
                                        anc_rel,
                                        anc_size,
                                        anc_sha,
                                        anc_meta.get("nasStat"),
                                    )
                                    is not None
                                ):
                                    verified_owned_ancestors.add(anc_rel)
                                    owned_anc_verified = True
                        if not owned_anc_verified:
                            raise SecurityBoundaryError(
                                "PATH_TYPE_CONFLICT",
                                f"备份目标父路径 {anc_rel} 已被非本任务同名文件占用，拒绝覆盖",
                                int(HTTPStatus.CONFLICT),
                            )
                    ancestor_will_be_archived = True
                    break
            if ancestor_will_be_archived:
                continue

            leaf = curr / parts[-1]
            try:
                leaf_st = os.lstat(leaf)
            except OSError:
                continue
            if stat.S_ISLNK(leaf_st.st_mode):
                raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "拒绝覆盖符号链接")
            if not stat.S_ISDIR(leaf_st.st_mode):
                if rel not in committed_manifest:
                    raise SecurityBoundaryError(
                        "PATH_TYPE_CONFLICT",
                        f"备份目标路径 {rel} 已被非本任务既有文件占用，拒绝覆盖",
                        int(HTTPStatus.CONFLICT),
                    )
                continue
            if tracked_dirs is None:
                owned_tombstone_files = {
                    str(entry["path"]): list(entry["stat"])
                    for entry in file_tombstones.values()
                    if isinstance(entry, dict)
                    and isinstance(entry.get("path"), str)
                    and isinstance(entry.get("stat"), list)
                }
                tracked_dirs = set()
                for source_keys in (committed_manifest, owned_tombstone_files, dir_tombstones):
                    for prev_rel in source_keys:
                        prev_parts = PurePosixPath(prev_rel).parts
                        for depth in range(1, len(prev_parts)):
                            tracked_dirs.add("/".join(prev_parts[:depth]))
            assert owned_tombstone_files is not None
            if rel not in tracked_dirs:
                raise SecurityBoundaryError(
                    "PATH_TYPE_CONFLICT",
                    f"备份目标路径 {rel} 已被非本任务既有目录占用，拒绝搬移独立目录",
                    int(HTTPStatus.CONFLICT),
                )
            for walk_root, dirnames, filenames in os.walk(leaf, followlinks=False):
                wpath = Path(walk_root)
                pruned_dirs: list[str] = []
                for dname in dirnames:
                    if wpath == root_dir and dname in (PCBACKUP_STAGING_DIRNAME, PCBACKUP_VERSIONS_DIRNAME):
                        continue
                    d_full = wpath / dname
                    d_st = os.lstat(d_full)
                    if stat.S_ISLNK(d_st.st_mode):
                        raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "待转换目录内包含符号链接，拒绝操作")
                    d_rel = d_full.relative_to(root_dir).as_posix()
                    if d_rel in dir_tombstones and cls._lstat_matches_dir_tombstone(d_full, dir_tombstones[d_rel]):
                        continue
                    if d_rel not in tracked_dirs:
                        raise SecurityBoundaryError(
                            "PATH_TYPE_CONFLICT",
                            f"备份目标目录 {rel} 内包含非本任务子目录 ({d_rel})，拒绝搬移",
                            int(HTTPStatus.CONFLICT),
                        )
                    pruned_dirs.append(dname)
                dirnames[:] = pruned_dirs
                for fname in filenames:
                    f_full = wpath / fname
                    f_st = os.lstat(f_full)
                    if stat.S_ISLNK(f_st.st_mode):
                        raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "待转换目录内包含符号链接，拒绝操作")
                    f_rel = f_full.relative_to(root_dir).as_posix()
                    if f_rel in committed_manifest:
                        continue
                    if f_rel in owned_tombstone_files and cls._lstat_matches_file_tombstone(
                        f_full, owned_tombstone_files[f_rel]
                    ):
                        continue
                    raise SecurityBoundaryError(
                        "PATH_TYPE_CONFLICT",
                        f"备份目标目录 {rel} 内存在非本任务独立文件 ({f_rel})，拒绝搬移",
                        int(HTTPStatus.CONFLICT),
                    )

    @staticmethod
    def _bounded_tombstone_name(base_name: str, suffix: str) -> str:
        candidate = f"{base_name}{suffix}"
        if len(candidate.encode("utf-8")) <= 255:
            return candidate
        digest = hashlib.sha256(base_name.encode("utf-8")).hexdigest()[:8]
        tagged_suffix = f".{digest}{suffix}"
        max_prefix = max(1, 255 - len(tagged_suffix.encode("utf-8")))
        prefix = base_name.encode("utf-8")[:max_prefix].decode("utf-8", errors="ignore")
        return f"{prefix}{tagged_suffix}"

    @classmethod
    def _plan_dir_tombstone(
        cls,
        root_dir: Path,
        rel_posix: str,
        generation: int,
    ) -> dict[str, Any] | None:
        leaf = cls._locate_existing_dir_no_symlink(root_dir, rel_posix)
        if leaf is None:
            return None
        cls._preflight_verify_no_symlinks(root_dir, rel_posix)
        try:
            leaf_st = os.lstat(leaf)
        except OSError:
            return None
        if stat.S_ISLNK(leaf_st.st_mode) or not stat.S_ISDIR(leaf_st.st_mode):
            return None
        dir_tombstone = leaf.with_name(cls._bounded_tombstone_name(leaf.name, ".dir.del"))
        if dir_tombstone.exists() or dir_tombstone.is_symlink():
            dir_tombstone = leaf.with_name(
                cls._bounded_tombstone_name(leaf.name, f".dir.{generation}.{secrets.token_hex(3)}.del")
            )
            while dir_tombstone.exists() or dir_tombstone.is_symlink():
                dir_tombstone = leaf.with_name(
                    cls._bounded_tombstone_name(leaf.name, f".dir.{generation}.{secrets.token_hex(3)}.del")
                )
        return {
            "sourceStat": [int(leaf_st.st_mtime_ns), int(leaf_st.st_ino)],
            "targetRel": dir_tombstone.relative_to(root_dir).as_posix(),
        }

    @classmethod
    def _tombstone_directory_for_file_transition(
        cls,
        root_dir: Path,
        rel_posix: str,
        generation: int,
        *,
        preferred_target_rel: str | None = None,
        before_rename: Callable[[str, list[int]], None] | None = None,
    ) -> tuple[str, list[int]] | None:
        parts = PurePosixPath(rel_posix).parts
        curr = root_dir
        for seg in parts[:-1]:
            curr = curr / seg
            try:
                lst = os.lstat(curr)
            except OSError:
                return None
            if stat.S_ISLNK(lst.st_mode):
                raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "备份目标子目录不允许包含符号链接")
            if not stat.S_ISDIR(lst.st_mode):
                return None
        leaf = curr / parts[-1]
        try:
            leaf_st = os.lstat(leaf)
        except OSError:
            return None
        if stat.S_ISLNK(leaf_st.st_mode):
            raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "拒绝覆盖符号链接")
        if not stat.S_ISDIR(leaf_st.st_mode):
            return None
        cls._preflight_verify_no_symlinks(root_dir, rel_posix)
        dir_tombstone: Path | None = None
        if preferred_target_rel:
            preferred_cand = cls._verify_safe_subpath(root_dir, preferred_target_rel)
            if not preferred_cand.exists() and not preferred_cand.is_symlink():
                dir_tombstone = preferred_cand
        if dir_tombstone is None:
            dir_tombstone = leaf.with_name(cls._bounded_tombstone_name(leaf.name, ".dir.del"))
            if dir_tombstone.exists() or dir_tombstone.is_symlink():
                dir_tombstone = leaf.with_name(
                    cls._bounded_tombstone_name(leaf.name, f".dir.{generation}.{secrets.token_hex(3)}.del")
                )
                while dir_tombstone.exists() or dir_tombstone.is_symlink():
                    dir_tombstone = leaf.with_name(
                        cls._bounded_tombstone_name(leaf.name, f".dir.{generation}.{secrets.token_hex(3)}.del")
                    )
        resolved_tomb_rel = dir_tombstone.relative_to(root_dir).as_posix()
        if before_rename is not None and resolved_tomb_rel != preferred_target_rel:
            before_rename(resolved_tomb_rel, [int(leaf_st.st_mtime_ns), int(leaf_st.st_ino)])
        os.rename(leaf, dir_tombstone)
        dir_st = os.lstat(dir_tombstone)
        return (
            dir_tombstone.relative_to(root_dir).as_posix(),
            [int(dir_st.st_mtime_ns), int(dir_st.st_ino)],
        )

    @staticmethod
    def _verify_safe_subpath(root_dir: Path, rel_posix: str, owner_ids=None) -> Path:
        parts = PurePosixPath(rel_posix).parts
        curr = root_dir
        for seg in parts[:-1]:
            curr = curr / seg
            if curr.exists() or curr.is_symlink():
                lst = os.lstat(curr)
                if stat.S_ISLNK(lst.st_mode):
                    raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "备份目标子目录不允许包含符号链接")
                if not stat.S_ISDIR(lst.st_mode):
                    raise SecurityBoundaryError(
                        "PATH_TYPE_CONFLICT",
                        "备份目标父路径已被同名非目录文件占用",
                        int(HTTPStatus.CONFLICT),
                    )
            else:
                created_here = False
                try:
                    curr.mkdir(mode=0o755)
                    created_here = True
                except FileExistsError:
                    pass
                lst_created = os.lstat(curr)
                if stat.S_ISLNK(lst_created.st_mode) or not stat.S_ISDIR(lst_created.st_mode):
                    raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "备份目标子目录不允许包含符号链接")
                if created_here:
                    if owner_ids is not None:
                        fd = os.open(curr, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
                        try:
                            os.fchown(fd, *owner_ids)
                        finally:
                            os.close(fd)
                    try:
                        os.chmod(curr, 0o755)
                    except OSError:
                        pass
        leaf = curr / parts[-1]
        if leaf.exists() or leaf.is_symlink():
            lst_leaf = os.lstat(leaf)
            if stat.S_ISLNK(lst_leaf.st_mode):
                raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "拒绝覆盖符号链接")
            if stat.S_ISDIR(lst_leaf.st_mode):
                raise SecurityBoundaryError(
                    "PATH_TYPE_CONFLICT",
                    "备份目标路径已被同名目录占用",
                    int(HTTPStatus.CONFLICT),
                )
        resolved_parent = curr.resolve()
        try:
            resolved_parent.relative_to(root_dir.resolve())
        except ValueError as exc:
            raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "备份目标子目录解析越界或包含符号链接") from exc
        return leaf

    @classmethod
    def _stream_verify_part_file(cls, part_file: Path, expected_size: int) -> str:
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        if hasattr(os, "O_BINARY"):
            flags |= getattr(os, "O_BINARY")
        if part_file.is_symlink() or not part_file.exists():
            raise SecurityBoundaryError(
                "INCOMPLETE_UPLOAD",
                "分片暂存文件缺失或存在非法符号链接",
                int(HTTPStatus.CONFLICT),
            )
        try:
            fd = os.open(part_file, flags)
        except OSError as exc:
            if exc.errno == getattr(errno, "ELOOP", -1):
                raise SecurityBoundaryError(
                    "SYMLINK_TARGET_DENIED",
                    "分片暂存文件不允许为符号链接",
                ) from exc
            raise
        try:
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode):
                raise SecurityBoundaryError("NON_REGULAR_STAGING_FILE", "分片暂存目标不是常规文件")
            if int(fst.st_size) != expected_size:
                raise SecurityBoundaryError(
                    "INCOMPLETE_UPLOAD",
                    f"分片暂存文件大小 ({fst.st_size} B) 与预期 ({expected_size} B) 不一致",
                    int(HTTPStatus.CONFLICT),
                )
            hasher = hashlib.sha256()
            remaining = expected_size
            while remaining > 0:
                chunk = os.read(fd, min(cls.STREAM_BUFFER_BYTES, remaining))
                if not chunk:
                    raise SecurityBoundaryError(
                        "INCOMPLETE_UPLOAD",
                        "分片暂存文件读取提前结束",
                        int(HTTPStatus.CONFLICT),
                    )
                hasher.update(chunk)
                remaining -= len(chunk)
            return hasher.hexdigest()
        finally:
            os.close(fd)

    @classmethod
    def _stream_atomic_replace(
        cls,
        part_file: Path | None,
        dest_file: Path,
        expected_size: int,
        expected_sha256: str,
        *, owner_ids=None, before_publish=None, unlink_part: bool = True,
    ) -> None:
        tmp_dest = dest_file.parent / f".pcbackup.{secrets.token_hex(12)}.tmp"
        wflags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        rflags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        if hasattr(os, "O_BINARY"):
            wflags |= getattr(os, "O_BINARY")
            rflags |= getattr(os, "O_BINARY")

        try:
            wfd = os.open(tmp_dest, wflags, 0o644)
        except OSError as exc:
            if exc.errno == getattr(errno, "ELOOP", -1):
                raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "暂存目标不允许为符号链接") from exc
            raise
        try:
            hasher = hashlib.sha256()
            copied = 0
            if part_file is not None and expected_size > 0:
                if part_file.is_symlink():
                    raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "分片暂存目标不允许为符号链接")
                try:
                    rfd = os.open(part_file, rflags)
                except OSError as exc:
                    if exc.errno == getattr(errno, "ELOOP", -1):
                        raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "分片暂存目标不允许为符号链接") from exc
                    raise
                try:
                    fst = os.fstat(rfd)
                    if not stat.S_ISREG(fst.st_mode):
                        raise SecurityBoundaryError("NON_REGULAR_STAGING_FILE", "分片暂存目标不是常规文件")
                    while True:
                        buf = os.read(rfd, cls.STREAM_BUFFER_BYTES)
                        if not buf:
                            break
                        hasher.update(buf)
                        view = memoryview(buf)
                        written = 0
                        while written < len(view):
                            n = os.write(wfd, view[written:])
                            if n <= 0:
                                raise OSError("short stream write")
                            written += n
                        copied += len(buf)
                finally:
                    os.close(rfd)
            if copied != expected_size or hasher.hexdigest() != expected_sha256:
                raise SecurityBoundaryError(
                    "CHECKSUM_MISMATCH",
                    "落盘阶段流式完整性复核未通过",
                    int(HTTPStatus.BAD_REQUEST),
                )
            os.fsync(wfd)
            if owner_ids is not None:
                os.fchown(wfd, *owner_ids)
            if os.name != "nt" and hasattr(os, "fchmod"):
                os.fchmod(wfd, 0o644)
            if before_publish is not None:
                before_publish(os.fstat(wfd))
        except Exception:
            try:
                os.close(wfd)
            except OSError:
                pass
            tmp_dest.unlink(missing_ok=True)
            raise
        os.close(wfd)
        try:
            if os.name == "nt":
                try:
                    os.chmod(tmp_dest, 0o644)
                except OSError:
                    pass
            if dest_file.is_symlink():
                raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "拒绝覆盖符号链接")
            os.replace(tmp_dest, dest_file)
        except Exception:
            tmp_dest.unlink(missing_ok=True)
            raise
        if part_file is not None and unlink_part:
            try:
                part_file.unlink(missing_ok=True)
            except OSError:
                pass

    @staticmethod
    def _normalize_exclude_rel_paths(exclude_rel_paths: list[str] | None) -> tuple[bool, list[str]]:
        if exclude_rel_paths is None:
            return False, []
        if not isinstance(exclude_rel_paths, list) or len(exclude_rel_paths) > 1000:
            raise SecurityBoundaryError(
                "INVALID_EXCLUDE_PATHS",
                "excludeRelPaths 必须是不超过 1000 项的相对路径数组",
                int(HTTPStatus.BAD_REQUEST),
            )
        seen: set[str] = set()
        total_utf8_bytes = 0
        for raw in exclude_rel_paths:
            if not isinstance(raw, str):
                raise SecurityBoundaryError(
                    "INVALID_EXCLUDE_PATHS",
                    "excludeRelPaths 中的每一项都必须是字符串相对路径",
                    int(HTTPStatus.BAD_REQUEST),
                )
            rel = validate_backup_rel_path(raw)
            total_utf8_bytes += len(rel.encode("utf-8"))
            if total_utf8_bytes > 48 * 1024:
                raise SecurityBoundaryError(
                    "INVALID_EXCLUDE_PATHS",
                    "excludeRelPaths 路径总字节数超出限制",
                    int(HTTPStatus.BAD_REQUEST),
                )
            seen.add(rel)
        return True, sorted(seen)

    @_tracked_transfer_call
    def commit_incremental_sync(
        self,
        *,
        job_id: str,
        session_id: str,
        exclude_rel_paths: list[str] | None = None,
        auth_device_id: str | None = None,
    ) -> dict[str, Any]:
        has_excludes_arg, normalized_excludes = self._normalize_exclude_rel_paths(exclude_rel_paths)
        with self._job_lock(job_id):
            stale_cleanup_target: str | None = None
            stale_detected = False
            with self._lock:
                job = self._find_job_locked(job_id)
                self._verify_job_ownership_locked(job, auth_device_id)
                if session_id in (job.get("supersededSessionIds") or []):
                    raise SecurityBoundaryError(
                        "STALE_BACKUP_SESSION",
                        "待提交的备份会话已被更新的备份计划取代，拒绝覆盖最新清单",
                        int(HTTPStatus.CONFLICT),
                    )
                if (
                    isinstance(session_id, str)
                    and bool(session_id)
                    and job.get("lastCommittedSessionId") == session_id
                    and _safe_int(job.get("lastCommittedGeneration"), -1)
                    == _safe_int(job.get("manifestGeneration"), -2)
                ):
                    if job.get("activeSessionId"):
                        raise SecurityBoundaryError(
                            "STALE_BACKUP_SESSION",
                            "待提交的备份会话已被更新的备份计划取代，拒绝覆盖最新清单",
                            int(HTTPStatus.CONFLICT),
                        )
                    return {
                        "ok": True,
                        "idempotentReplay": True,
                        "manifestGeneration": int(job.get("manifestGeneration", 0)),
                        "job": self._public_job_view(job),
                    }
                if job.get("status") == "paused":
                    raise SecurityBoundaryError(
                        "JOB_PAUSED",
                        "备份任务已暂停，请先恢复任务后再提交增量同步",
                        int(HTTPStatus.CONFLICT),
                    )
                sess = self._sessions.get(session_id)
                if not isinstance(sess, dict) or sess.get("jobId") != job_id:
                    raise SecurityBoundaryError(
                        "SESSION_NOT_FOUND",
                        "未找到待提交的增量备份会话",
                        int(HTTPStatus.NOT_FOUND),
                    )
                base_generation = int(job.get("manifestGeneration", 0))
                if int(sess.get("baseGeneration", 0)) != base_generation or (
                    job.get("activeSessionId") and job.get("activeSessionId") != session_id
                ):
                    stale_cleanup_target = self._detach_session_mem_locked(session_id)
                    stale_detected = True
                else:
                    if has_excludes_arg and sess.get("mode", "full") != "batch":
                        raise SecurityBoundaryError(
                            "INVALID_COMMIT_OPTIONS",
                            "仅 batch 增量会话支持 excludeRelPaths 部分提交",
                            int(HTTPStatus.BAD_REQUEST),
                        )
                    if sess.get("commitStarted"):
                        recorded_excludes = sorted(
                            p for p in (sess.get("excludedRelPaths") or []) if isinstance(p, str)
                        )
                        if has_excludes_arg and normalized_excludes != recorded_excludes:
                            raise SecurityBoundaryError(
                                "COMMIT_ALREADY_STARTED",
                                "会话已开始提交，禁止更改 excludeRelPaths 列表",
                                int(HTTPStatus.CONFLICT),
                            )
                        active_excludes = set(recorded_excludes)
                    else:
                        session_upload_set = set(sess["uploadPaths"])
                        unknown_excludes = [p for p in normalized_excludes if p not in session_upload_set]
                        if unknown_excludes:
                            raise SecurityBoundaryError(
                                "INVALID_EXCLUDE_PATHS",
                                f"excludeRelPaths 包含非本会话待传路径: {unknown_excludes[0]}",
                                int(HTTPStatus.BAD_REQUEST),
                            )
                        active_excludes = set(normalized_excludes)
                    effective_upload_paths = [p for p in sess["uploadPaths"] if p not in active_excludes]
                    effective_target_manifest = {
                        k: v for k, v in sess["targetManifest"].items() if k not in active_excludes
                    }
                    nas_target_path = str(job["nasTargetPath"])
                    other_targets = [
                        str(other.get("nasTargetPath") or "")
                        for other in self._state["jobs"]
                        if other.get("id") != job_id
                    ]

            if stale_detected:
                self._finish_session_artifact_cleanup(session_id, stale_cleanup_target)
                raise SecurityBoundaryError(
                    "STALE_BACKUP_SESSION",
                    "待提交的备份会话所基于的历史清单版本已过期，拒绝覆盖最新清单",
                    int(HTTPStatus.CONFLICT),
                )

            with self._heavy_io_sem:
                norm_nas_target, host_target_root = self.sandbox.ensure_host_dir(nas_target_path)
                self._ensure_no_target_conflict_against(norm_nas_target, host_target_root, other_targets)
                self._reconcile_interrupted_commit(job_id, host_target_root)

                with self._lock:
                    job = self._find_job_locked(job_id)
                    self._verify_job_ownership_locked(job, auth_device_id)
                    if job.get("status") == "paused":
                        raise SecurityBoundaryError(
                            "JOB_PAUSED",
                            "备份任务已暂停，请先恢复任务后再提交增量同步",
                            int(HTTPStatus.CONFLICT),
                        )
                    sess_live = self._sessions.get(session_id)
                    if not isinstance(sess_live, dict) or sess_live.get("jobId") != job_id:
                        raise SecurityBoundaryError(
                            "SESSION_NOT_FOUND",
                            "未找到待提交的增量备份会话",
                            int(HTTPStatus.NOT_FOUND),
                        )
                    if (
                        int(sess_live.get("baseGeneration", 0)) != base_generation
                        or int(job.get("manifestGeneration", 0)) != base_generation
                        or (job.get("activeSessionId") and job.get("activeSessionId") != session_id)
                    ):
                        raise SecurityBoundaryError(
                            "STALE_BACKUP_SESSION",
                            "待提交的备份会话所基于的历史清单版本已过期，拒绝覆盖最新清单",
                            int(HTTPStatus.CONFLICT),
                        )
                    committed_prev = self._manifests.get(job_id) or {}
                    tombs_doc = self._normalize_tombstones_doc(self._tombstones.get(job_id))
                    retention_policy = normalize_retention_policy(job.get("retentionPolicy"))
                    versioning_active = retention_policy["mode"] != "off"
                    dirty_parts_snapshot = sorted(
                        list(self._session_dirty_parts.get(session_id) or ()), key=str
                    )
                    sess_work: dict[str, Any] = {
                        "commitStarted": bool(sess_live.get("commitStarted", False)),
                        "commitGeneration": sess_live.get("commitGeneration"),
                        "excludedRelPaths": list(sess_live.get("excludedRelPaths") or []),
                        "deletePlan": dict(sess_live["deletePlan"])
                        if isinstance(sess_live.get("deletePlan"), dict)
                        else {},
                        "dirDeletePlan": dict(sess_live["dirDeletePlan"])
                        if isinstance(sess_live.get("dirDeletePlan"), dict)
                        else {},
                        "archivedDeletes": dict(sess_live.get("archivedDeletes") or {}),
                        "archivedDirDeletes": dict(sess_live.get("archivedDirDeletes") or {}),
                        "archivedVersions": dict(sess_live.get("archivedVersions") or {}),
                        "publishedFiles": dict(sess_live.get("publishedFiles") or {}),
                        "zeroPublishIntents": dict(sess_live.get("zeroPublishIntents") or {}),
                        "uploadedOffsets": dict(sess_live.get("uploadedOffsets") or {}),
                        "deletedPaths": list(sess_live.get("deletedPaths") or []),
                        "mode": sess_live.get("mode", "full"),
                        "totalBytes": int(sess_live.get("totalBytes") or 0),
                    }
                    next_gen = int(sess_work.get("commitGeneration") or (base_generation + 1))

                owner_ids = self.sandbox.data_owner_ids() if os.name == "posix" and os.geteuid() == 0 else None
                staging_dir = self._locate_existing_session_staging_dir(host_target_root, session_id)
                if (
                    staging_dir is None
                    and not sess_work.get("commitStarted")
                    and any(int(effective_target_manifest[rel]["size"]) == 0 for rel in effective_upload_paths)
                ):
                    staging_dir = self._target_session_staging_dir(host_target_root, session_id)
                if dirty_parts_snapshot:
                    synced_dirty = self._fsync_part_paths(dirty_parts_snapshot)
                    with self._lock:
                        self._discard_dirty_parts_locked(session_id, synced_dirty)

                # 1a. Re-verify all skipped `unchanged` entries still exist on NAS with verified content & stat identity!
                verified_nas_stats: dict[str, list[int]] = {}
                upload_set = set(effective_upload_paths)
                for rel, meta in effective_target_manifest.items():
                    if rel in upload_set:
                        continue
                    prev_entry = committed_prev.get(rel)
                    prev_stat = (
                        prev_entry.get("nasStat")
                        if isinstance(prev_entry, dict)
                        and _safe_int(prev_entry.get("size"), -1) == int(meta["size"])
                        and str(prev_entry.get("sha256") or "") == str(meta["sha256"])
                        else None
                    )
                    cur_stat = self._verify_target_regular_file(
                        host_target_root,
                        rel,
                        int(meta["size"]),
                        str(meta["sha256"]),
                        prev_stat,
                    )
                    if cur_stat is None:
                        raise SecurityBoundaryError(
                            "TARGET_DRIFT_DETECTED",
                            f"NAS 目标文件 {rel} 已缺失或内容被修改，请重新生成增量计划补传",
                            int(HTTPStatus.CONFLICT),
                        )
                    verified_nas_stats[rel] = cur_stat

                # 1. Stream-verify completeness, symlinks & SHA-256 in bounded 64 KiB buffers BEFORE mutating NAS target
                file_tombs: dict[str, dict[str, Any]] = dict(tombs_doc["files"])
                dir_tombs: dict[str, list[int]] = dict(tombs_doc["dirs"])
                delete_plan: dict[str, dict[str, Any]] = sess_work["deletePlan"]
                dir_delete_plan: dict[str, dict[str, Any]] = sess_work["dirDeletePlan"]
                archived_deletes: dict[str, dict[str, Any]] = sess_work["archivedDeletes"]
                archived_dir_deletes: dict[str, list[int]] = sess_work["archivedDirDeletes"]
                archived_versions: dict[str, dict[str, Any]] = sess_work["archivedVersions"]
                published_files: dict[str, list[int]] = sess_work["publishedFiles"]

                effective_deleted_paths: list[str] = list(sess_work["deletedPaths"])
                seen_delete_paths: set[str] = set(effective_deleted_paths)
                for rel in effective_upload_paths:
                    parts = PurePosixPath(rel).parts
                    for depth in range(1, len(parts)):
                        anc_rel = "/".join(parts[:depth])
                        if anc_rel in seen_delete_paths or anc_rel not in committed_prev:
                            continue
                        seen_delete_paths.add(anc_rel)
                        effective_deleted_paths.append(anc_rel)
                for plan_rel in delete_plan:
                    if plan_rel not in seen_delete_paths:
                        seen_delete_paths.add(plan_rel)
                        effective_deleted_paths.append(plan_rel)

                for del_rel in effective_deleted_paths:
                    self._preflight_verify_no_symlinks(host_target_root, del_rel)

                if not sess_work.get("commitStarted"):
                    delete_plan = {}
                    for del_rel in sorted(
                        effective_deleted_paths,
                        key=lambda p: (-len(PurePosixPath(p).parts), p),
                    ):
                        src_meta = committed_prev.get(del_rel)
                        existing_file = self._locate_existing_regular_file_no_symlink(host_target_root, del_rel)
                        src_size = _safe_int(src_meta.get("size"), None) if isinstance(src_meta, dict) else None
                        src_sha = src_meta.get("sha256") if isinstance(src_meta, dict) else None
                        if existing_file is None or src_size is None or not isinstance(src_sha, str) or not src_sha:
                            delete_plan[del_rel] = {"noop": True}
                            continue
                        verified_src = self._verify_target_regular_file(
                            host_target_root,
                            del_rel,
                            src_size,
                            src_sha,
                            src_meta.get("nasStat"),
                        )
                        src_triple = self._lstat_file_triple(existing_file)
                        if verified_src is None or src_triple is None:
                            delete_plan[del_rel] = {"noop": True}
                            continue
                        prev_entry = file_tombs.get(del_rel)
                        prev_owned_rel = str(prev_entry["path"]) if isinstance(prev_entry, dict) else ""
                        prev_owned_stat = prev_entry.get("stat") if isinstance(prev_entry, dict) else None
                        default_name = self._bounded_tombstone_name(existing_file.name, ".del")
                        default_cand = existing_file.with_name(default_name)
                        default_rel = default_cand.relative_to(host_target_root).as_posix()
                        if default_cand.is_symlink():
                            del_target = existing_file.with_name(
                                self._bounded_tombstone_name(
                                    existing_file.name, f".{next_gen}.{secrets.token_hex(4)}.del"
                                )
                            )
                            while del_target.exists() or del_target.is_symlink():
                                del_target = existing_file.with_name(
                                    self._bounded_tombstone_name(
                                        existing_file.name, f".{next_gen}.{secrets.token_hex(4)}.del"
                                    )
                                )
                        elif not default_cand.exists() or (
                            prev_owned_rel == default_rel
                            and self._lstat_matches_file_tombstone(default_cand, prev_owned_stat)
                        ):
                            del_target = default_cand
                        else:
                            del_target = existing_file.with_name(
                                self._bounded_tombstone_name(
                                    existing_file.name, f".{next_gen}.{secrets.token_hex(4)}.del"
                                )
                            )
                            while del_target.exists() or del_target.is_symlink():
                                del_target = existing_file.with_name(
                                    self._bounded_tombstone_name(
                                        existing_file.name, f".{next_gen}.{secrets.token_hex(4)}.del"
                                    )
                                )
                        delete_plan[del_rel] = {
                            "noop": False,
                            "sourceStat": src_triple,
                            "sourceSize": src_size,
                            "sourceSha256": src_sha,
                            "targetRel": del_target.relative_to(host_target_root).as_posix(),
                            "prevOwnedRel": prev_owned_rel,
                            "prevOwnedStat": prev_owned_stat,
                        }

                archivable_deleted_set: set[str] = set()
                for del_rel in effective_deleted_paths:
                    dplan = delete_plan.get(del_rel)
                    if not isinstance(dplan, dict) or dplan.get("noop") or del_rel in archived_deletes:
                        continue
                    existing_file = self._locate_existing_regular_file_no_symlink(host_target_root, del_rel)
                    if self._lstat_file_triple(existing_file) == dplan.get("sourceStat"):
                        archivable_deleted_set.add(del_rel)

                self._ensure_no_foreign_path_type_conflict(
                    host_target_root,
                    upload_paths=effective_upload_paths,
                    deleted_set=archivable_deleted_set,
                    committed_manifest=committed_prev,
                    file_tombstones=file_tombs,
                    dir_tombstones=dir_tombs,
                )
                staged_plan: list[tuple[str, Path | None, int, str, bool]] = []
                for rel in effective_upload_paths:
                    expected = effective_target_manifest[rel]
                    expected_size = int(expected["size"])
                    expected_sha = str(expected["sha256"])
                    part_key = hashlib.sha256(rel.encode("utf-8")).hexdigest()
                    part_cand = (staging_dir / f"{part_key}.part") if staging_dir is not None else None
                    was_published = bool(
                        sess_work.get("commitStarted")
                        and ((rel in published_files) or part_cand is None or not part_cand.exists())
                    )
                    if was_published:
                        already_stat = self._verify_target_regular_file(
                            host_target_root,
                            rel,
                            expected_size,
                            expected_sha,
                            None,
                        )
                        if already_stat is not None:
                            published_files[rel] = already_stat
                            verified_nas_stats[rel] = already_stat
                            staged_plan.append((rel, None, expected_size, expected_sha, True))
                            continue
                    if int(sess_work["uploadedOffsets"].get(rel, -1)) != expected_size:
                        raise SecurityBoundaryError(
                            "INCOMPLETE_UPLOAD",
                            f"文件 {rel} 尚未传输完毕，无法确认完成",
                            int(HTTPStatus.CONFLICT),
                        )
                    self._preflight_verify_no_symlinks(host_target_root, rel)
                    if expected_size == 0:
                        if part_cand is not None:
                            self._write_zero_byte_part_file(part_cand)
                            part_file: Path | None = part_cand
                        else:
                            part_file = None
                        actual_sha = hashlib.sha256(b"").hexdigest()
                    else:
                        if part_cand is None:
                            raise SecurityBoundaryError(
                                "INCOMPLETE_UPLOAD",
                                f"文件 {rel} 分片暂存文件缺失，无法提交",
                                int(HTTPStatus.CONFLICT),
                            )
                        part_file = part_cand
                        actual_sha = self._stream_verify_part_file(part_file, expected_size)
                    if actual_sha != expected_sha:
                        raise SecurityBoundaryError(
                            "CHECKSUM_MISMATCH",
                            f"文件 {rel} 的 SHA-256 完整性校验未通过",
                            int(HTTPStatus.BAD_REQUEST),
                        )
                    staged_plan.append((rel, part_file, expected_size, expected_sha, False))

                if not sess_work.get("commitStarted"):
                    dir_delete_plan = {}
                    for rel, _, _, _, already_published in staged_plan:
                        if not already_published:
                            d_plan = self._plan_dir_tombstone(host_target_root, rel, next_gen)
                            if d_plan is not None:
                                dir_delete_plan[rel] = d_plan
                    excluded_sorted = sorted(active_excludes)
                    commit_doc = {
                        "commitStarted": True,
                        "commitGeneration": next_gen,
                        "excludedRelPaths": excluded_sorted,
                        "deletePlan": delete_plan,
                        "dirDeletePlan": dir_delete_plan,
                        "archivedDeletes": archived_deletes,
                        "archivedDirDeletes": archived_dir_deletes,
                        "archivedVersions": archived_versions,
                        "publishedFiles": published_files,
                    }
                    with self._lock:
                        job = self._find_job_locked(job_id)
                        self._verify_job_ownership_locked(job, auth_device_id)
                        if job.get("status") == "paused":
                            raise SecurityBoundaryError(
                                "JOB_PAUSED",
                                "备份任务已暂停，请先恢复任务后再提交增量同步",
                                int(HTTPStatus.CONFLICT),
                            )
                        sess_live = self._sessions.get(session_id)
                        if not isinstance(sess_live, dict) or sess_live.get("jobId") != job_id:
                            raise SecurityBoundaryError(
                                "SESSION_NOT_FOUND",
                                "未找到待提交的增量备份会话",
                                int(HTTPStatus.NOT_FOUND),
                            )
                        if (
                            int(sess_live.get("baseGeneration", 0)) != base_generation
                            or int(job.get("manifestGeneration", 0)) != base_generation
                            or (job.get("activeSessionId") and job.get("activeSessionId") != session_id)
                        ):
                            raise SecurityBoundaryError(
                                "STALE_BACKUP_SESSION",
                                "待提交的备份会话所基于的历史清单版本已过期，拒绝覆盖最新清单",
                                int(HTTPStatus.CONFLICT),
                            )
                        self._write_commit_journal_json(self._session_commit_file(session_id), commit_doc)
                        sess_live["commitStarted"] = True
                        sess_live["commitGeneration"] = next_gen
                        sess_live["excludedRelPaths"] = excluded_sorted
                        sess_live["deletePlan"] = delete_plan
                        sess_live["dirDeletePlan"] = dir_delete_plan
                    sess_work["commitStarted"] = True
                    sess_work["commitGeneration"] = next_gen
                    sess_work["excludedRelPaths"] = excluded_sorted
                    sess_work["deletePlan"] = delete_plan
                    sess_work["dirDeletePlan"] = dir_delete_plan

                def _sync_live_commit_journal() -> None:
                    doc = self._extract_session_commit_doc(sess_work)
                    with self._lock:
                        live = self._sessions.get(session_id)
                        if isinstance(live, dict) and live.get("jobId") == job_id:
                            for ck, cv in doc.items():
                                live[ck] = cv
                    self._write_commit_journal_json(self._session_commit_file(session_id), doc)

                # Use the established NAS account/group policy only for freshly
                # written files; do not recursively chown users' existing trees.
                # 2. Mark PC-deleted files on NAS as non-overwriting `.del` tombstones FIRST so File -> Dir transitions free parent paths
                working_manifest: dict[str, dict[str, Any]] | None = None
                mutated_on_nas = False
                try:
                    for del_rel in sorted(
                        effective_deleted_paths,
                        key=lambda p: (-len(PurePosixPath(p).parts), p),
                    ):
                        if working_manifest is None:
                            working_manifest = dict(committed_prev)
                        dplan = delete_plan.get(del_rel)
                        if not isinstance(dplan, dict) or dplan.get("noop") or del_rel in archived_deletes:
                            working_manifest.pop(del_rel, None)
                            continue
                        existing_file = self._locate_existing_regular_file_no_symlink(host_target_root, del_rel)
                        if existing_file is None:
                            working_manifest.pop(del_rel, None)
                            continue
                        if self._lstat_file_triple(existing_file) != dplan.get("sourceStat"):
                            continue
                        target_rel = str(dplan["targetRel"])
                        prev_owned_rel = str(dplan.get("prevOwnedRel") or "")
                        prev_owned_stat = dplan.get("prevOwnedStat")
                        del_target = self._verify_safe_subpath(host_target_root, target_rel)
                        if (del_target.exists() or del_target.is_symlink()) and not (
                            prev_owned_rel == target_rel
                            and self._lstat_matches_file_tombstone(del_target, prev_owned_stat)
                        ):
                            del_target = existing_file.with_name(
                                self._bounded_tombstone_name(
                                    existing_file.name, f".{next_gen}.{secrets.token_hex(4)}.del"
                                )
                            )
                            while del_target.exists() or del_target.is_symlink():
                                del_target = existing_file.with_name(
                                    self._bounded_tombstone_name(
                                        existing_file.name, f".{next_gen}.{secrets.token_hex(4)}.del"
                                    )
                                )
                            dplan["targetRel"] = del_target.relative_to(host_target_root).as_posix()
                            delete_plan[del_rel] = dplan
                            sess_work["deletePlan"] = delete_plan
                            _sync_live_commit_journal()
                        if versioning_active and not self._version_blob_exists(
                            host_target_root, archived_versions.get(del_rel)
                        ):
                            ver_rec = self._archive_file_revision_locked(
                                host_target_root,
                                existing_file,
                                rel_path=del_rel,
                                generation=max(0, next_gen - 1),
                                reason="deleted",
                                expected_sha=str(dplan.get("sourceSha256") or "") or None,
                                owner_ids=owner_ids,
                                seq=self._next_version_seq_locked(job_id, del_rel, archived_versions),
                            )
                            if ver_rec is not None:
                                archived_versions[del_rel] = ver_rec
                                sess_work["archivedVersions"] = archived_versions
                                _sync_live_commit_journal()
                        os.replace(existing_file, del_target)
                        mutated_on_nas = True
                        working_manifest.pop(del_rel, None)
                        tomb_st = os.lstat(del_target)
                        allocated_rel = del_target.relative_to(host_target_root).as_posix()
                        if prev_owned_rel and prev_owned_rel != allocated_rel:
                            old_owned = self._locate_existing_regular_file_no_symlink(
                                host_target_root, prev_owned_rel
                            )
                            if old_owned is not None and self._lstat_matches_file_tombstone(
                                old_owned, prev_owned_stat
                            ):
                                old_owned.unlink(missing_ok=True)
                        tomb_record = {
                            "path": allocated_rel,
                            "stat": [int(tomb_st.st_size), int(tomb_st.st_mtime_ns), int(tomb_st.st_ino)],
                        }
                        file_tombs[del_rel] = tomb_record
                        archived_deletes[del_rel] = tomb_record

                    # 3. Tombstone Dir -> File transitions (`<dir>.dir.del`) and atomically write verified `.part` files
                    for rel, part_file, expected_size, expected_sha, already_published in staged_plan:
                        if not already_published:
                            if working_manifest is None:
                                working_manifest = dict(committed_prev)
                            planned_dir_entry = dir_delete_plan.get(rel)
                            preferred_dir_tomb = (
                                str(planned_dir_entry["targetRel"])
                                if isinstance(planned_dir_entry, dict) and isinstance(planned_dir_entry.get("targetRel"), str)
                                else None
                            )

                            def _persist_fallback_dir_tomb(
                                new_tomb_rel: str,
                                src_stat: list[int],
                                target_key: str = rel,
                            ) -> None:
                                dir_delete_plan[target_key] = {
                                    "sourceStat": src_stat,
                                    "targetRel": new_tomb_rel,
                                }
                                sess_work["dirDeletePlan"] = dir_delete_plan
                                _sync_live_commit_journal()

                            archived_dir = self._tombstone_directory_for_file_transition(
                                host_target_root,
                                rel,
                                next_gen,
                                preferred_target_rel=preferred_dir_tomb,
                                before_rename=_persist_fallback_dir_tomb,
                            )
                            if archived_dir is not None:
                                mutated_on_nas = True
                                dir_tomb_rel, dir_tomb_stat = archived_dir
                                if isinstance(planned_dir_entry, dict):
                                    planned_dir_entry["targetRel"] = dir_tomb_rel
                                prefix = f"{rel}/"
                                for child in [k for k in working_manifest if k.startswith(prefix)]:
                                    working_manifest.pop(child)
                                for child_key in [k for k in file_tombs if k.startswith(prefix)]:
                                    file_tombs.pop(child_key, None)
                                for child_dir_key in [k for k in dir_tombs if k.startswith(prefix)]:
                                    dir_tombs.pop(child_dir_key, None)
                                dir_tombs[dir_tomb_rel] = dir_tomb_stat
                                archived_dir_deletes[dir_tomb_rel] = dir_tomb_stat
                            dest_file = self._verify_safe_subpath(host_target_root, rel, owner_ids)
                            if versioning_active and not self._version_blob_exists(
                                host_target_root, archived_versions.get(rel)
                            ):
                                prev_existing = self._locate_existing_regular_file_no_symlink(host_target_root, rel)
                                if prev_existing is not None:
                                    prev_sha = self._verified_existing_file_sha(
                                        host_target_root, rel, committed_prev.get(rel)
                                    )
                                    ver_rec = self._archive_file_revision_locked(
                                        host_target_root,
                                        prev_existing,
                                        rel_path=rel,
                                        generation=max(0, next_gen - 1),
                                        reason="modified",
                                        expected_sha=prev_sha,
                                        owner_ids=owner_ids,
                                        seq=self._next_version_seq_locked(job_id, rel, archived_versions),
                                    )
                                    if ver_rec is not None:
                                        archived_versions[rel] = ver_rec
                                        sess_work["archivedVersions"] = archived_versions
                                        _sync_live_commit_journal()
                            promoted_same_fs = False
                            if (
                                "_stream_atomic_replace" not in self.__dict__
                                and part_file is not None
                            ):
                                part_st = os.lstat(part_file)
                                if (
                                    stat.S_ISREG(part_st.st_mode)
                                    and not stat.S_ISLNK(part_st.st_mode)
                                    and int(part_st.st_size) == expected_size
                                    and (os.name == "nt" or part_st.st_nlink == 1)
                                ):
                                    if dest_file.is_symlink():
                                        raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "拒绝覆盖符号链接")
                                    part_fd = os.open(part_file, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
                                    try:
                                        if not os.path.samestat(part_st, os.fstat(part_fd)):
                                            raise SecurityBoundaryError("TARGET_DRIFT_DETECTED", "暂存分片已变化，请重试")
                                        if owner_ids is not None:
                                            os.fchown(part_fd, *owner_ids)
                                        if os.name != "nt":
                                            os.fchmod(part_fd, 0o644)
                                    finally:
                                        os.close(part_fd)
                                    if os.name == "nt":
                                        os.chmod(part_file, 0o644)
                                    try:
                                        os.replace(part_file, dest_file)
                                        promoted_same_fs = True
                                    except OSError as exc:
                                        if exc.errno != errno.EXDEV:
                                            raise
                                        promoted_same_fs = False
                            if not promoted_same_fs:
                                copy_options = {"owner_ids": owner_ids} if owner_ids is not None else {}
                                if expected_size == 0:
                                    def record_zero_intent(file_stat, rel_key: str = rel):
                                        sess_work.setdefault("zeroPublishIntents", {})[rel_key] = [
                                            file_stat.st_dev, file_stat.st_ino, file_stat.st_mtime_ns,
                                        ]
                                        _sync_live_commit_journal()
                                    copy_options["before_publish"] = record_zero_intent
                                self._stream_atomic_replace(part_file, dest_file, expected_size, expected_sha, **copy_options)
                            mutated_on_nas = True
                            dest_st = os.lstat(dest_file)
                            stat_vec = [
                                int(dest_st.st_ino),
                                int(dest_st.st_mtime_ns),
                                int(getattr(dest_st, "st_ctime_ns", dest_st.st_mtime_ns)),
                            ]
                            published_files[rel] = stat_vec
                            verified_nas_stats[rel] = stat_vec
                            working_manifest[rel] = {
                                "size": expected_size,
                                "sha256": expected_sha,
                                "nasStat": stat_vec,
                            }
                        # Only remove the exact `.del` tombstone whose recorded stat identity matches THIS job!
                        owned_tomb_entry = file_tombs.pop(rel, None)
                        if isinstance(owned_tomb_entry, dict) and isinstance(owned_tomb_entry.get("path"), str):
                            mutated_on_nas = True
                            stale_del = self._locate_existing_regular_file_no_symlink(
                                host_target_root, str(owned_tomb_entry["path"])
                            )
                            if stale_del is not None and self._lstat_matches_file_tombstone(
                                stale_del, owned_tomb_entry.get("stat")
                            ):
                                stale_del.unlink(missing_ok=True)
                except Exception:
                    if mutated_on_nas:
                        if working_manifest is None:
                            working_manifest = dict(committed_prev)
                        partial_tombs = {"files": file_tombs, "dirs": dir_tombs}
                        try:
                            _sync_live_commit_journal()
                        except (OSError, SecurityBoundaryError):
                            pass
                        try:
                            self._write_bounded_json(self._tombstones_file(job_id), partial_tombs)
                            self._tombstones[job_id] = partial_tombs
                        except (OSError, SecurityBoundaryError):
                            pass
                        try:
                            self._write_manifest_snapshot_locked(job_id, working_manifest)
                            self._manifests[job_id] = working_manifest
                        except (OSError, SecurityBoundaryError):
                            pass
                    raise

                updated_tombs_doc = {"files": file_tombs, "dirs": dir_tombs}
                try:
                    if updated_tombs_doc != tombs_doc:
                        self._write_bounded_json(self._tombstones_file(job_id), updated_tombs_doc)
                        self._tombstones[job_id] = updated_tombs_doc
                    self._persist_commit_manifest(
                        job_id, committed_prev, effective_target_manifest, verified_nas_stats,
                        upload_set, batch=sess_work.get("mode", "full") == "batch",
                    )
                    # 4b. Merge newly archived revisions, apply retention pruning, and persist versions index
                    if archived_versions or versioning_active:
                        self._merge_archived_versions_locked(job_id, archived_versions)
                        if versioning_active:
                            self._prune_versions_locked(
                                {"id": job_id, "retentionPolicy": retention_policy},
                                host_target_root,
                            )
                        self._persist_versions_index_locked(job_id, host_target_root, owner_ids=owner_ids)
                except (OSError, SecurityBoundaryError):
                    try:
                        _sync_live_commit_journal()
                    except (OSError, SecurityBoundaryError):
                        pass
                    raise

            with self._lock:
                job = self._find_job_locked(job_id)
                self._verify_job_ownership_locked(job, auth_device_id)
                if int(job.get("manifestGeneration", 0)) != base_generation or (
                    job.get("activeSessionId") and job.get("activeSessionId") != session_id
                ):
                    raise SecurityBoundaryError(
                        "STALE_BACKUP_SESSION",
                        "待提交的备份会话所基于的历史清单版本已过期，拒绝覆盖最新清单",
                        int(HTTPStatus.CONFLICT),
                    )
                prev_job = dict(job)
                ver_bytes, ver_count = self._compute_versions_totals(self._versions.get(job_id) or {})
                job["versionArchiveBytes"] = ver_bytes
                job["versionArchiveCount"] = ver_count
                new_generation = int(job.get("manifestGeneration", 0)) + 1
                job["manifestGeneration"] = new_generation
                job["activeSessionId"] = None
                job["lastCommittedSessionId"] = session_id
                job["lastCommittedGeneration"] = new_generation
                effective_run_id = self._live_job_overlay.get(job_id, {}).get("runId") or job.get("runId")
                job["lastCommittedRunId"] = effective_run_id
                if effective_run_id:
                    job["runId"] = effective_run_id

                total = (
                    sum(int(effective_target_manifest[p]["size"]) for p in effective_upload_paths)
                    if active_excludes
                    else int(sess_work["totalBytes"])
                )
                job["percent"] = 100
                job["serverConfirmedCompleted"] = not active_excludes
                job["status"] = "completed_with_warnings" if active_excludes else "completed"
                job["phase"] = job["status"]
                job["transferredBytesText"] = f"{format_bytes_human(total)} / {format_bytes_human(total)}"
                job["lastSyncAt"] = (
                    f"本批已提交，{len(active_excludes)} 个文件未备份"
                    if active_excludes else "刚刚完成 · 增量落盘与 SHA-256 校验通过"
                )
                try:
                    self._persist_locked()
                except Exception:
                    job.clear()
                    job.update(prev_job)
                    raise
                self._live_job_overlay.pop(job_id, None)
                resolved_tp = self._detach_session_mem_locked(session_id)
                job_view = self._public_job_view(job)

            self._finish_session_artifact_cleanup(session_id, resolved_tp)
            _pcb_log(
                logging.WARNING if active_excludes else logging.INFO,
                "pcbackup_commit_ok",
                job_id=job_id,
                session_id=session_id,
                generation=new_generation,
                warnings=len(active_excludes),
                persist=bool(active_excludes),
            )
            return {
                "ok": True,
                "manifestGeneration": new_generation,
                "job": job_view,
            }

    def _persist_commit_manifest(
        self,
        job_id: str,
        committed_prev: dict[str, dict[str, Any]],
        effective_target_manifest: dict[str, dict[str, Any]],
        verified_nas_stats: dict[str, list[int]],
        upload_set: set[str],
        *,
        batch: bool,
    ) -> None:
        """Persist the job's snapshot or delta before publishing it; caller holds the job lock."""
        if batch:
            delta_remove: list[str] = []
            if upload_set:
                delta_remove_seen: set[str] = set()
                for child in committed_prev:
                    idx = child.find("/")
                    while idx != -1:
                        if child[:idx] in upload_set:
                            delta_remove.append(child)
                            delta_remove_seen.add(child)
                            break
                        idx = child.find("/", idx + 1)
                for rel in sorted(upload_set):
                    idx = rel.find("/")
                    while idx != -1:
                        anc = rel[:idx]
                        if anc in committed_prev and anc not in delta_remove_seen:
                            delta_remove.append(anc)
                            delta_remove_seen.add(anc)
                        idx = rel.find("/", idx + 1)
            delta_set: dict[str, dict[str, Any]] = {}
            for rel, meta in effective_target_manifest.items():
                entry = {"size": int(meta["size"]), "sha256": str(meta["sha256"])}
                if rel in verified_nas_stats:
                    entry["nasStat"] = verified_nas_stats[rel]
                if committed_prev.get(rel) != entry:
                    delta_set[rel] = entry
            if delta_set or delta_remove:
                projected_count, projected_manifest_bytes = self._project_manifest_encoded_meta_locked(
                    job_id, committed_prev, delta_set, delta_remove
                )
                if projected_manifest_bytes > self.MAX_STATE_JSON_BYTES:
                    raise SecurityBoundaryError(
                        "MANIFEST_TOO_LARGE",
                        "备份元数据序列化体积超出安全持久化上限",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                delta_record: dict[str, Any] = {
                    "v": 1,
                    "baseSha256": self._manifest_base_hash_locked(job_id),
                }
                if delta_set:
                    delta_record["set"] = delta_set
                if delta_remove:
                    delta_record["remove"] = delta_remove
                encoded_delta = (
                    json.dumps(delta_record, ensure_ascii=False, separators=(",", ":")) + "\n"
                ).encode("utf-8")
                cur_delta_bytes = self._manifest_delta_bytes.get(job_id, 0)
                cur_delta_entries = self._manifest_delta_entries.get(job_id, 0)
                added_entries = len(delta_set) + len(delta_remove)
                should_compact = (
                    (cur_delta_bytes + len(encoded_delta)) > self.MANIFEST_DELTA_MAX_BYTES
                    or (cur_delta_entries + added_entries) > self.MANIFEST_DELTA_MAX_ENTRIES
                )
                if should_compact:
                    target_manifest = dict(committed_prev)
                    for rem in delta_remove:
                        target_manifest.pop(rem, None)
                    target_manifest.update(delta_set)
                    self._write_manifest_snapshot_locked(job_id, target_manifest)
                    self._manifests[job_id] = target_manifest
                    self._manifest_encoded_meta[job_id] = (projected_count, projected_manifest_bytes)
                else:
                    new_delta_size = self._append_manifest_delta_bytes(
                        self._manifest_delta_file(job_id), encoded_delta, cur_delta_bytes
                    )
                    live_manifest = self._manifests.setdefault(job_id, {})
                    for rem in delta_remove:
                        live_manifest.pop(rem, None)
                    live_manifest.update(delta_set)
                    self._manifest_encoded_meta[job_id] = (projected_count, projected_manifest_bytes)
                    self._manifest_delta_bytes[job_id] = new_delta_size
                    self._manifest_delta_entries[job_id] = cur_delta_entries + added_entries
        else:
            target_manifest: dict[str, dict[str, Any]] = {}
            for rel, meta in effective_target_manifest.items():
                entry = {"size": int(meta["size"]), "sha256": str(meta["sha256"])}
                if rel in verified_nas_stats:
                    entry["nasStat"] = verified_nas_stats[rel]
                target_manifest[rel] = entry
            self._write_manifest_snapshot_locked(job_id, target_manifest)
            self._manifests[job_id] = target_manifest


    def report_job_state(
        self,
        *,
        job_id: str,
        auth_device_id: str,
        phase: str,
        local_paused: bool | None = None,
        percent: int | None = None,
        transferred_bytes_text: str | None = None,
        last_sync_at: str | None = None,
        command_ack: dict[str, Any] | None = None,
        report_summary: dict[str, Any] | None = None,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        if phase not in VALID_JOB_PHASES:
            raise SecurityBoundaryError("INVALID_PHASE", "不支持的任务阶段状态", int(HTTPStatus.BAD_REQUEST))
        with self._job_lock(job_id):
            with self._lock:
                job = self._find_job_locked(job_id)
                self._verify_job_ownership_locked(job, auth_device_id)
                prev_job = copy.deepcopy(job)
                boundary_persist = False
                nas_paused = job.get("status") == "paused"
                if nas_paused and phase not in ("paused", "queued"):
                    raise SecurityBoundaryError("JOB_PAUSED", "任务已在 NAS 暂停", int(HTTPStatus.CONFLICT))

                eff_phase = phase
                cleaned_summary: dict[str, Any] | None = None
                if report_summary is not None:
                    if not isinstance(report_summary, dict):
                        raise SecurityBoundaryError("INVALID_REPORT", "reportSummary 必须为对象", int(HTTPStatus.BAD_REQUEST))
                    backed_up = max(0, _safe_int(report_summary.get("backedUp"), 0) or 0)
                    unchanged = max(0, _safe_int(report_summary.get("unchanged"), 0) or 0)
                    filtered = max(0, _safe_int(report_summary.get("filtered"), 0) or 0)
                    skipped = max(0, _safe_int(report_summary.get("skipped"), 0) or 0)
                    failed = max(0, _safe_int(report_summary.get("failed"), 0) or 0)
                    raw_issues = report_summary.get("issues") if isinstance(report_summary.get("issues"), list) else []
                    clean_issues: list[dict[str, str]] = []
                    for issue in raw_issues[:50]:
                        if not isinstance(issue, dict):
                            continue
                        clean_issues.append(
                            {
                                "path": str(issue.get("path") or "")[:256],
                                "kind": str(issue.get("kind") or "error")[:32],
                                "reason": str(issue.get("reason") or "")[:200],
                            }
                        )
                    cleaned_summary = {
                        "backedUp": backed_up,
                        "unchanged": unchanged,
                        "filtered": filtered,
                        "skipped": skipped,
                        "failed": failed,
                        "issues": clean_issues,
                    }
                    if eff_phase in ("completed", "completed_with_warnings") and failed > 0:
                        eff_phase = "completed_with_warnings" if (backed_up > 0 or unchanged > 0) else "failed"
                    elif eff_phase == "completed" and skipped > 0:
                        eff_phase = "completed_with_warnings"

                incoming_run = str(run_id).strip() if isinstance(run_id, str) else ""
                if not nas_paused and eff_phase in ("failed", "completed_with_warnings"):
                    overlay = self._live_job_overlay.get(job_id)
                    current_run = (
                        str(overlay.get("runId") or "").strip()
                        if isinstance(overlay, dict) and overlay.get("runId")
                        else ""
                    )
                    if not current_run:
                        current_run = str(job.get("runId") or "").strip()
                    if not current_run:
                        current_run = str(job.get("lastCommittedRunId") or "").strip()
                    if current_run and incoming_run and incoming_run != current_run:
                        return {"ok": True, "job": self._public_job_view(job), "ignored": True}

                updates: dict[str, Any] = {"phase": eff_phase}
                if run_id is not None and SAFE_STATE_ID_RE.fullmatch(str(run_id).strip()):
                    updates["runId"] = str(run_id).strip()
                if local_paused is not None:
                    if bool(job.get("localPaused", False)) != bool(local_paused):
                        boundary_persist = True
                    updates["localPaused"] = bool(local_paused)
                if percent is not None:
                    updates["percent"] = max(0, min(100, int(percent)))
                if isinstance(transferred_bytes_text, str) and transferred_bytes_text.strip():
                    updates["transferredBytesText"] = transferred_bytes_text.strip()[:80]
                if isinstance(last_sync_at, str) and last_sync_at.strip():
                    clean_msg = "".join(c for c in last_sync_at.strip() if ord(c) >= 32 and ord(c) != 127)[:180]
                    if clean_msg:
                        updates["lastSyncAt"] = clean_msg
                if cleaned_summary is not None:
                    updates["reportSummary"] = cleaned_summary
                    updates["addedFiles"] = cleaned_summary["backedUp"]
                    updates["unchangedFiles"] = cleaned_summary["unchanged"]

                if eff_phase == "completed" and (
                    not job.get("serverConfirmedCompleted")
                    or job.get("activeSessionId")
                    or run_id != job.get("lastCommittedRunId")
                ):
                    raise SecurityBoundaryError(
                        "COMMIT_REQUIRED", "NAS 尚未确认本次备份提交", int(HTTPStatus.CONFLICT)
                    )
                if nas_paused:
                    updates = {"phase": "paused"}
                    if local_paused is not None:
                        updates["localPaused"] = local_paused
                    boundary_persist = True
                elif eff_phase in ("completed", "completed_with_warnings", "failed"):
                    boundary_persist = True
                    updates["status"] = eff_phase
                    if eff_phase != "completed":
                        updates["serverConfirmedCompleted"] = False
                elif eff_phase == "paused":
                    boundary_persist = True
                    # Local pause updates phase="paused" + localPaused without altering NAS-side pause status.
                elif eff_phase == "queued":
                    boundary_persist = True
                    if job.get("status") != "paused":
                        updates["status"] = "completed" if job.get("serverConfirmedCompleted") else "queued"
                elif eff_phase == "confirming":
                    boundary_persist = True
                    if job.get("status") != "paused":
                        updates["status"] = "confirming"
                elif job.get("status") != "paused":
                    updates["status"] = "transferring"
                    if eff_phase == "scanning":
                        boundary_persist = True
                        updates["serverConfirmedCompleted"] = False

                if isinstance(command_ack, dict):
                    cmd_id = str(command_ack.get("id") or "").strip()
                    cmd_status = str(command_ack.get("status") or "").strip()
                    pending_cmd = job.get("pendingCommand")
                    if (
                        isinstance(pending_cmd, dict)
                        and pending_cmd.get("id") == cmd_id
                        and cmd_status in ("acknowledged", "running", "completed", "rejected")
                    ):
                        boundary_persist = True
                        updates["pendingCommand"] = {
                            **pending_cmd,
                            "status": cmd_status,
                            "updatedAt": int(self.wall_clock()),
                        }
                elif not nas_paused and eff_phase not in (
                    "completed",
                    "completed_with_warnings",
                    "failed",
                    "paused",
                ):
                    overlay = self._live_job_overlay.get(job_id)
                    pending_cmd = (
                        overlay.get("pendingCommand")
                        if isinstance(overlay, dict) and "pendingCommand" in overlay
                        else job.get("pendingCommand")
                    )
                    if isinstance(pending_cmd, dict) and pending_cmd.get("status") in (
                        "dispatched",
                        "running",
                    ):
                        updates["pendingCommand"] = {
                            **pending_cmd,
                            "updatedAt": int(self.wall_clock()),
                        }

            if not nas_paused and eff_phase in ("completed", "completed_with_warnings", "failed"):
                try:
                    self._compact_manifest_locked(job_id)
                except (OSError, SecurityBoundaryError):
                    if eff_phase != "failed":
                        raise

            failed_session_cleanup: tuple[str, str | None] | None = None
            with self._lock:
                detach_sid: str | None = None
                if not nas_paused and eff_phase == "failed":
                    active_sid = str(job.get("activeSessionId") or "")
                    if active_sid:
                        sess = self._sessions.get(active_sid)
                        if (
                            isinstance(sess, dict)
                            and sess.get("jobId") == job_id
                            and not sess.get("commitStarted")
                        ):
                            updates["activeSessionId"] = None
                            detach_sid = active_sid
                if boundary_persist:
                    job.update(updates)
                    self._live_job_overlay.pop(job_id, None)
                    try:
                        self._persist_locked()
                    except Exception:
                        job.clear()
                        job.update(prev_job)
                        raise
                    if detach_sid is not None:
                        resolved_tp = self._detach_session_mem_locked(
                            detach_sid, nas_target_path=str(job.get("nasTargetPath") or "")
                        )
                        failed_session_cleanup = (detach_sid, resolved_tp)
                else:
                    overlay = self._live_job_overlay.setdefault(job_id, {})
                    overlay.update(updates)
                if eff_phase in ("completed_with_warnings", "failed"):
                    _pcb_log(
                        logging.ERROR if eff_phase == "failed" else logging.WARNING,
                        "pcbackup_job_terminal",
                        job_id=job_id,
                        status=eff_phase,
                        persist=True,
                    )
                result = {"ok": True, "job": self._public_job_view(job)}
            if failed_session_cleanup is not None:
                self._finish_session_artifact_cleanup(
                    failed_session_cleanup[0], failed_session_cleanup[1]
                )
            return result

    def mutate_job(self, *, job_id: str, action: str) -> dict[str, Any]:
        if action not in ("pause", "resume", "delete", "trigger", "full_verify"):
            raise SecurityBoundaryError("INVALID_ACTION", "不支持的任务操作", int(HTTPStatus.BAD_REQUEST))
        if action == "delete":
            with self._job_lock(job_id):
                with self._lock:
                    job = self._find_job_locked(job_id)
                    nas_target_path = str(job.get("nasTargetPath") or "")
                intent_path = (
                    self._restore_intent_file(job_id)
                    if SAFE_STATE_ID_RE.fullmatch(job_id)
                    else None
                )
                if intent_path is not None and intent_path.is_file() and not intent_path.is_symlink():
                    self.sandbox.ensure_pool_ready()
                    _, host_target_root = self.sandbox.normalize_logical_and_host_path(nas_target_path)
                    if host_target_root.exists() and not host_target_root.is_symlink() and host_target_root.is_dir():
                        self._reconcile_pending_restore(job_id, host_target_root)
                detached_sids: list[tuple[str, str | None]] = []
                with self._lock:
                    job = self._find_job_locked(job_id)
                    prev_jobs = list(self._state["jobs"])
                    job_sids = [s for s, sdoc in self._sessions.items() if sdoc.get("jobId") == job_id]
                    self._state["jobs"] = [j for j in prev_jobs if j["id"] != job_id]
                    self._live_job_overlay.pop(job_id, None)
                    try:
                        self._persist_locked()
                    except Exception:
                        self._state["jobs"] = prev_jobs
                        raise
                    deleted_target = str(job.get("nasTargetPath") or "")
                    for sid in job_sids:
                        resolved_tp = self._detach_session_mem_locked(sid, nas_target_path=deleted_target)
                        detached_sids.append((sid, resolved_tp))
                    self._manifests.pop(job_id, None)
                    self._manifest_base_hash.pop(job_id, None)
                    self._manifest_encoded_meta.pop(job_id, None)
                    self._tombstones.pop(job_id, None)
                    self._versions.pop(job_id, None)
                with self._transfer_guard_lock:
                    self._last_transfer_activity_by_job.pop(job_id, None)
                for sid, resolved_tp in detached_sids:
                    self._finish_session_artifact_cleanup(sid, resolved_tp, remove_empty_parent=False)
                if SAFE_STATE_ID_RE.fullmatch(job_id):
                    self._manifest_file(job_id).unlink(missing_ok=True)
                    self._tombstones_file(job_id).unlink(missing_ok=True)
                    self._unlink_manifest_delta_locked(job_id)
                return {"ok": True, "deletedJobId": job_id}

        if action == "pause":
            with self._job_lock(job_id):
                with self._lock:
                    self._find_job_locked(job_id)
                    job_dirty_sessions: list[tuple[str, list[Path]]] = [
                        (sid, sorted(list(self._session_dirty_parts.get(sid) or ()), key=str))
                        for sid, sdoc in self._sessions.items()
                        if sdoc.get("jobId") == job_id
                    ]
                synced_by_sid: list[tuple[str, list[Path]]] = []
                for sid, dirty_parts in job_dirty_sessions:
                    if dirty_parts:
                        synced_by_sid.append((sid, self._fsync_part_paths(dirty_parts)))
                with self._lock:
                    job = self._find_job_locked(job_id)
                    prev_job = copy.deepcopy(job)
                    for sid, synced_parts in synced_by_sid:
                        self._discard_dirty_parts_locked(sid, synced_parts)
                    for sid, sdoc in self._sessions.items():
                        if sdoc.get("jobId") == job_id:
                            self._write_bounded_json(self._session_offsets_file(sid), sdoc["uploadedOffsets"])
                            transferred = sum(int(v) for v in sdoc["uploadedOffsets"].values())
                            self._session_flush_meta[sid] = (transferred, float(self.wall_clock()))
                    job["status"] = "paused"
                    job["phase"] = "paused"
                    job["lastSyncAt"] = "已在 NAS 端暂停 · 保留分片断点"
                    self._live_job_overlay.pop(job_id, None)
                    try:
                        self._persist_locked()
                    except Exception:
                        job.clear()
                        job.update(prev_job)
                        raise
                    return {"ok": True, "job": self._public_job_view(job)}

        with self._job_lock(job_id), self._lock:
            job = self._find_job_locked(job_id)
            prev_job = copy.deepcopy(job)
            if action in ("trigger", "full_verify"):
                if job.get("status") == "paused":
                    raise SecurityBoundaryError(
                        "JOB_PAUSED",
                        "备份任务已暂停，请先恢复后再触发备份",
                        int(HTTPStatus.CONFLICT),
                    )
                did = job.get("deviceId")
                if isinstance(did, str) and did:
                    dev = (self._state.get("devices") or {}).get(did)
                    if not isinstance(dev, dict) or dev.get("revoked"):
                        raise SecurityBoundaryError(
                            "DEVICE_REVOKED",
                            "关联电脑授权已被吊销，请重新配对后操作",
                            int(HTTPStatus.CONFLICT),
                        )
                job["pendingCommand"] = {
                    "id": f"cmd-{secrets.token_hex(6)}",
                    "type": action,
                    "requestedAt": int(self.wall_clock()),
                    "status": "dispatched",
                }
                job["lastSyncAt"] = (
                    "已下发完整校验扫描指令 · 等待桌面伴侣确认"
                    if action == "full_verify"
                    else "已下发立即备份指令 · 等待桌面伴侣确认"
                )
            else:
                active_sid = job.get("activeSessionId")
                active_sess = self._sessions.get(str(active_sid)) if active_sid else None
                if isinstance(active_sess, dict) and active_sess.get("jobId") == job_id:
                    transferred = sum(int(v) for v in active_sess["uploadedOffsets"].values())
                    total = int(active_sess["totalBytes"])
                    if transferred >= total:
                        job["status"] = "confirming"
                        job["phase"] = "confirming"
                        job["lastSyncAt"] = "已恢复 · 等待服务端完整性校验与落盘确认"
                    else:
                        job["status"] = "transferring"
                        job["phase"] = "transferring"
                        job["lastSyncAt"] = f"已恢复增量传输 ({job.get('percent', 0)}%)…"
                elif job.get("serverConfirmedCompleted"):
                    job["status"] = "completed"
                    job["phase"] = "completed"
                    job["lastSyncAt"] = "已恢复 · 最近一次增量备份已完成"
                else:
                    job["status"] = "queued"
                    job["phase"] = "queued"
                    job["lastSyncAt"] = "已恢复 · 等待桌面伴侣提交增量清单"
                self._live_job_overlay.pop(job_id, None)
            try:
                self._persist_locked()
            except Exception:
                job.clear()
                job.update(prev_job)
                raise
            return {"ok": True, "job": self._public_job_view(job)}

    # =========================================================================
    # Per-Job Version Archive, Retention Pruning & Web Restore Engine
    # =========================================================================

    @staticmethod
    def _version_sort_key(rec: dict[str, Any]) -> tuple[int, int, int, str]:
        return (
            _safe_int(rec.get("seq"), 0) or 0,
            _safe_int(rec.get("archivedAt"), 0) or 0,
            _safe_int(rec.get("generation"), 0) or 0,
            str(rec.get("versionId") or ""),
        )

    def _next_version_seq_locked(
        self,
        job_id: str,
        rel_path: str,
        extra_records: dict[str, dict[str, Any]] | None = None,
    ) -> int:
        max_seq = 0
        for item in (self._versions.get(job_id) or {}).get(rel_path) or []:
            if isinstance(item, dict):
                s = _safe_int(item.get("seq"), 0) or 0
                if s > max_seq:
                    max_seq = s
        if isinstance(extra_records, dict):
            extra = extra_records.get(rel_path)
            if isinstance(extra, dict):
                s = _safe_int(extra.get("seq"), 0) or 0
                if s > max_seq:
                    max_seq = s
        return max_seq + 1

    @classmethod
    def _normalize_versions_doc(cls, raw: Any) -> dict[str, list[dict[str, Any]]]:
        if not isinstance(raw, dict):
            return {}
        files_map = raw.get("files") if isinstance(raw.get("files"), dict) else raw
        out: dict[str, list[dict[str, Any]]] = {}
        for rel, entries in files_map.items():
            if not isinstance(rel, str) or not isinstance(entries, list):
                continue
            try:
                norm_rel = validate_backup_rel_path(rel)
            except SecurityBoundaryError:
                continue
            cleaned: list[dict[str, Any]] = []
            seen_ids: set[str] = set()
            for item in entries:
                if not isinstance(item, dict):
                    continue
                vid = str(item.get("versionId") or "").strip()
                if not SAFE_VERSION_ID_RE.fullmatch(vid) or vid in seen_ids:
                    continue
                seen_ids.add(vid)
                blob_name = str(item.get("blobName") or f"{vid}.ver").strip()
                if blob_name != f"{vid}.ver":
                    continue
                size_val = max(0, _safe_int(item.get("size"), 0) or 0)
                gen_val = max(0, _safe_int(item.get("generation"), 0) or 0)
                ts_val = max(0, _safe_int(item.get("archivedAt"), 0) or 0)
                seq_val = max(0, _safe_int(item.get("seq"), 0) or 0)
                sha_val = str(item.get("sha256") or "").strip().lower()
                if sha_val and not SHA256_HEX_RE.fullmatch(sha_val):
                    sha_val = ""
                reason = str(item.get("reason") or "modified").strip()
                if reason not in ("modified", "deleted", "pre_restore"):
                    reason = "modified"
                cleaned.append({
                    "versionId": vid,
                    "relPath": norm_rel,
                    "seq": seq_val,
                    "generation": gen_val,
                    "archivedAt": ts_val,
                    "size": size_val,
                    "sha256": sha_val,
                    "reason": reason,
                    "blobName": blob_name,
                })
            if cleaned:
                cleaned.sort(key=cls._version_sort_key, reverse=True)
                out[norm_rel] = cleaned
        return out

    @staticmethod
    def _compute_versions_totals(versions_map: dict[str, list[dict[str, Any]]]) -> tuple[int, int]:
        total_bytes = 0
        total_count = 0
        for entries in versions_map.values():
            for item in entries:
                total_bytes += max(0, _safe_int(item.get("size"), 0) or 0)
                total_count += 1
        return total_bytes, total_count

    @staticmethod
    def _verify_existing_versions_dir(host_target_root: Path) -> Path | None:
        versions_root = host_target_root / PCBACKUP_VERSIONS_DIRNAME
        try:
            lst = os.lstat(versions_root)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise SecurityBoundaryError("VERSION_ARCHIVE_UNAVAILABLE", "无法访问历史版本归档目录") from exc
        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
            raise SecurityBoundaryError("SYMLINK_ESCAPE_DENIED", "历史版本归档目录不允许为符号链接或非常规目录")
        return versions_root

    @staticmethod
    def _ensure_versions_dir(host_target_root: Path, owner_ids: tuple[int, int] | None = None) -> Path:
        try:
            target_lst = os.lstat(host_target_root)
        except OSError as exc:
            raise SecurityBoundaryError("TARGET_DIR_UNAVAILABLE", "备份目标目录不可访问") from exc
        if stat.S_ISLNK(target_lst.st_mode) or not stat.S_ISDIR(target_lst.st_mode):
            raise SecurityBoundaryError("SYMLINK_ESCAPE_DENIED", "备份目标根目录不允许为符号链接或非常规目录")
        versions_root = ensure_private_dir(host_target_root / PCBACKUP_VERSIONS_DIRNAME, mode=0o700)
        if owner_ids is not None:
            try:
                fd = os.open(versions_root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
                try:
                    os.fchown(fd, *owner_ids)
                finally:
                    os.close(fd)
            except OSError:
                pass
        return versions_root

    def _version_blob_exists(self, host_target_root: Path, rec: Any) -> bool:
        if not isinstance(rec, dict):
            return False
        blob_name = str(rec.get("blobName") or "").strip()
        if not blob_name.endswith(".ver"):
            return False
        if not SAFE_VERSION_ID_RE.fullmatch(blob_name[:-4]):
            return False
        versions_dir = self._verify_existing_versions_dir(host_target_root)
        if versions_dir is None:
            return False
        cand = versions_dir / blob_name
        try:
            st = os.lstat(cand)
        except OSError:
            return False
        return (not stat.S_ISLNK(st.st_mode)) and stat.S_ISREG(st.st_mode)

    def _verified_existing_file_sha(
        self,
        host_target_root: Path,
        rel_path: str,
        prev_meta: Any,
    ) -> str | None:
        if not isinstance(prev_meta, dict):
            return None
        prev_size = _safe_int(prev_meta.get("size"), None)
        prev_sha = str(prev_meta.get("sha256") or "").strip().lower()
        if prev_size is None or prev_size < 0 or not SHA256_HEX_RE.fullmatch(prev_sha):
            return None
        verified = self._verify_target_regular_file(
            host_target_root,
            rel_path,
            prev_size,
            prev_sha,
            prev_meta.get("nasStat"),
        )
        return prev_sha if verified is not None else None

    def _persist_versions_index_locked(
        self,
        job_id: str,
        host_target_root: Path | None,
        owner_ids: tuple[int, int] | None = None,
    ) -> None:
        versions_map = self._versions.get(job_id) or {}
        self._write_bounded_json(self._versions_file(job_id), versions_map)
        if host_target_root is None:
            return
        versions_dir = (
            self._ensure_versions_dir(host_target_root, owner_ids=owner_ids)
            if versions_map
            else self._verify_existing_versions_dir(host_target_root)
        )
        if versions_dir is None:
            return

        def _fchown_if_needed(path: Path) -> None:
            if owner_ids is not None:
                try:
                    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
                    try:
                        os.fchown(fd, *owner_ids)
                    finally:
                        os.close(fd)
                except OSError:
                    pass

        job_index_name = f"index-{job_id}.json"
        job_index_path = versions_dir / job_index_name
        if versions_map or (job_index_path.is_file() and not job_index_path.is_symlink()):
            self._write_bounded_json(
                job_index_path,
                {
                    "schemaVersion": 1,
                    "jobId": job_id,
                    "files": versions_map,
                },
            )
            _fchown_if_needed(job_index_path)

        index_path = versions_dir / PCBACKUP_VERSIONS_INDEX_FILENAME
        existing_index = self._read_bounded_json(index_path, default=None)
        jobs_map: dict[str, dict[str, Any]] = {}
        if isinstance(existing_index, dict):
            if isinstance(existing_index.get("jobs"), dict):
                for raw_jid, raw_jdoc in existing_index["jobs"].items():
                    if (
                        isinstance(raw_jid, str)
                        and SAFE_STATE_ID_RE.fullmatch(raw_jid)
                        and isinstance(raw_jdoc, dict)
                        and isinstance(raw_jdoc.get("files"), dict)
                    ):
                        jobs_map[raw_jid] = {
                            "jobId": raw_jid,
                            "indexFile": str(raw_jdoc.get("indexFile") or f"index-{raw_jid}.json"),
                            "files": raw_jdoc["files"],
                        }
            elif (
                isinstance(existing_index.get("jobId"), str)
                and SAFE_STATE_ID_RE.fullmatch(existing_index["jobId"])
                and isinstance(existing_index.get("files"), dict)
            ):
                old_jid = str(existing_index["jobId"])
                jobs_map[old_jid] = {
                    "jobId": old_jid,
                    "indexFile": f"index-{old_jid}.json",
                    "files": existing_index["files"],
                }

        should_update_shared = bool(versions_map) or (job_id in jobs_map)
        if should_update_shared:
            jobs_map[job_id] = {
                "jobId": job_id,
                "indexFile": job_index_name,
                "files": versions_map,
            }
            merged_files: dict[str, list[dict[str, Any]]] = {}
            for j_entry in jobs_map.values():
                j_files = j_entry.get("files") if isinstance(j_entry, dict) else None
                if not isinstance(j_files, dict):
                    continue
                for rel_k, recs in j_files.items():
                    if not isinstance(rel_k, str) or not isinstance(recs, list):
                        continue
                    bucket = merged_files.setdefault(rel_k, [])
                    seen_vids = {str(x.get("versionId") or "") for x in bucket if isinstance(x, dict)}
                    for rec in recs:
                        if isinstance(rec, dict):
                            vid = str(rec.get("versionId") or "")
                            if vid and vid not in seen_vids:
                                seen_vids.add(vid)
                                bucket.append(rec)
            self._write_bounded_json(
                index_path,
                {
                    "schemaVersion": 2,
                    "jobs": jobs_map,
                    "files": merged_files,
                },
            )
            _fchown_if_needed(index_path)

    def _archive_file_revision_locked(
        self,
        host_target_root: Path,
        existing_file: Path,
        *,
        rel_path: str,
        generation: int,
        reason: str,
        expected_sha: str | None = None,
        owner_ids: tuple[int, int] | None = None,
        seq: int | None = None,
    ) -> dict[str, Any] | None:
        try:
            src_st = os.lstat(existing_file)
        except OSError:
            return None
        if stat.S_ISLNK(src_st.st_mode):
            raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "拒绝归档符号链接目标")
        if not stat.S_ISREG(src_st.st_mode):
            return None
        size = int(src_st.st_size)
        now_ts = int(self.wall_clock())
        version_id = f"v{max(0, int(generation))}-{now_ts}-{secrets.token_hex(6)}"
        blob_name = f"{version_id}.ver"
        versions_dir = self._ensure_versions_dir(host_target_root, owner_ids=owner_ids)
        dest_blob = versions_dir / blob_name
        sha_hex = expected_sha if (isinstance(expected_sha, str) and SHA256_HEX_RE.fullmatch(expected_sha)) else ""

        linked = False
        try:
            os.link(existing_file, dest_blob)
            linked = True
        except OSError:
            linked = False

        if not linked:
            tmp_blob = versions_dir / f".{version_id}.{secrets.token_hex(4)}.tmp"
            rflags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
            wflags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
            if hasattr(os, "O_BINARY"):
                rflags |= getattr(os, "O_BINARY")
                wflags |= getattr(os, "O_BINARY")
            hasher = hashlib.sha256()
            try:
                rfd = os.open(existing_file, rflags)
            except OSError as exc:
                if exc.errno == getattr(errno, "ELOOP", -1):
                    raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "拒绝归档符号链接目标") from exc
                raise
            try:
                rfst = os.fstat(rfd)
                if not stat.S_ISREG(rfst.st_mode):
                    return None
                size = int(rfst.st_size)
                wfd = os.open(tmp_blob, wflags, 0o600)
                try:
                    while True:
                        buf = os.read(rfd, self.STREAM_BUFFER_BYTES)
                        if not buf:
                            break
                        hasher.update(buf)
                        view = memoryview(buf)
                        written = 0
                        while written < len(view):
                            n = os.write(wfd, view[written:])
                            if n <= 0:
                                raise OSError("short write while archiving version")
                            written += n
                    os.fsync(wfd)
                    if owner_ids is not None:
                        try:
                            os.fchown(wfd, *owner_ids)
                        except OSError:
                            pass
                except Exception:
                    try:
                        os.close(wfd)
                    except OSError:
                        pass
                    tmp_blob.unlink(missing_ok=True)
                    raise
                os.close(wfd)
                os.replace(tmp_blob, dest_blob)
                sha_hex = hasher.hexdigest()
            finally:
                os.close(rfd)
        else:
            dest_st = os.lstat(dest_blob)
            size = int(dest_st.st_size)
            if not sha_hex:
                sha_hex = self._stream_verify_part_file(dest_blob, size)

        return {
            "versionId": version_id,
            "relPath": rel_path,
            "seq": max(0, int(seq)) if seq is not None else 0,
            "generation": max(0, int(generation)),
            "archivedAt": now_ts,
            "size": size,
            "sha256": sha_hex,
            "reason": reason,
            "blobName": blob_name,
        }

    def _merge_archived_versions_locked(self, job_id: str, archived_versions: dict[str, dict[str, Any]]) -> None:
        if not archived_versions:
            return
        versions_map = self._versions.setdefault(job_id, {})
        for rel, rec in archived_versions.items():
            if not isinstance(rec, dict):
                continue
            vid = str(rec.get("versionId") or "").strip()
            if not SAFE_VERSION_ID_RE.fullmatch(vid):
                continue
            existing_list = versions_map.setdefault(rel, [])
            if any(item.get("versionId") == vid for item in existing_list):
                continue
            existing_list.append(dict(rec))
            existing_list.sort(key=self._version_sort_key, reverse=True)

    def _unlink_version_blob_safe(self, versions_dir: Path | None, blob_name: str) -> bool:
        if versions_dir is None or not blob_name.endswith(".ver"):
            return False
        vid = blob_name[:-4]
        if not SAFE_VERSION_ID_RE.fullmatch(vid):
            return False
        blob_path = versions_dir / blob_name
        try:
            st = os.lstat(blob_path)
        except FileNotFoundError:
            return True
        except OSError:
            return False
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return False
        try:
            blob_path.resolve().relative_to(versions_dir.resolve())
        except (ValueError, OSError):
            return False
        try:
            blob_path.unlink()
        except FileNotFoundError:
            return True
        except OSError:
            return False
        return True

    def _prune_versions_locked(self, job: dict[str, Any], host_target_root: Path) -> int:
        job_id = str(job["id"])
        policy = normalize_retention_policy(job.get("retentionPolicy"))
        mode = policy["mode"]
        if mode not in ("count", "days"):
            return 0
        versions_map = self._versions.get(job_id)
        if not versions_map:
            return 0
        versions_dir = self._verify_existing_versions_dir(host_target_root)
        pruned_count = 0
        now_ts = int(self.wall_clock())
        cutoff_ts = now_ts - int(policy["retentionDays"]) * 86400

        for rel in list(versions_map.keys()):
            entries = list(versions_map.get(rel) or [])
            entries.sort(key=self._version_sort_key, reverse=True)
            if mode == "count":
                limit = max(1, int(policy["maxVersions"]))
                kept = entries[:limit]
                expired = entries[limit:]
            else:
                kept = [e for e in entries if (_safe_int(e.get("archivedAt"), 0) or 0) >= cutoff_ts]
                expired = [e for e in entries if (_safe_int(e.get("archivedAt"), 0) or 0) < cutoff_ts]
            retained_expired: list[dict[str, Any]] = []
            for exp in expired:
                removed = versions_dir is None or self._unlink_version_blob_safe(
                    versions_dir, str(exp.get("blobName") or "")
                )
                if removed:
                    pruned_count += 1
                else:
                    retained_expired.append(exp)
            remaining = kept + retained_expired
            if retained_expired:
                remaining.sort(key=self._version_sort_key, reverse=True)
            if remaining:
                versions_map[rel] = remaining
            else:
                versions_map.pop(rel, None)
        return pruned_count

    def update_job_retention(self, *, job_id: str, retention_policy: dict[str, Any]) -> dict[str, Any]:
        validated = validate_retention_policy(retention_policy)
        with self._job_lock(job_id):
            with self._lock:
                job = self._find_job_locked(job_id)
                nas_target_path = str(job["nasTargetPath"])
            pruned_count = 0
            if validated["mode"] in ("count", "days") and self.sandbox.is_pool_ready():
                try:
                    _, host_target_root = self.sandbox.normalize_logical_and_host_path(nas_target_path)
                    if host_target_root.exists() and not host_target_root.is_symlink() and host_target_root.is_dir():
                        self._reconcile_pending_restore(job_id, host_target_root)
                        owner_ids = (
                            self.sandbox.data_owner_ids() if os.name == "posix" and os.geteuid() == 0 else None
                        )
                        pruned_count = self._prune_versions_locked(
                            {"id": job_id, "retentionPolicy": validated},
                            host_target_root,
                        )
                        if pruned_count > 0:
                            self._persist_versions_index_locked(job_id, host_target_root, owner_ids=owner_ids)
                except SecurityBoundaryError:
                    pass
            with self._lock:
                job = self._find_job_locked(job_id)
                prev_policy = copy.deepcopy(job.get("retentionPolicy"))
                prev_bytes = job.get("versionArchiveBytes", 0)
                prev_count = job.get("versionArchiveCount", 0)
                job["retentionPolicy"] = validated
                ver_bytes, ver_count = self._compute_versions_totals(self._versions.get(job_id) or {})
                job["versionArchiveBytes"] = ver_bytes
                job["versionArchiveCount"] = ver_count
                try:
                    self._persist_locked()
                except Exception:
                    job["retentionPolicy"] = prev_policy
                    job["versionArchiveBytes"] = prev_bytes
                    job["versionArchiveCount"] = prev_count
                    raise
                return {
                    "ok": True,
                    "job": self._public_job_view(job),
                    "prunedCount": pruned_count,
                }

    @staticmethod
    def _resolve_browse_dir_no_symlink(host_target_root: Path, rel_dir: str) -> Path | None:
        curr = host_target_root
        try:
            root_st = os.lstat(curr)
        except OSError:
            return None
        if stat.S_ISLNK(root_st.st_mode) or not stat.S_ISDIR(root_st.st_mode):
            raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "备份目标根目录不允许为符号链接")
        if not rel_dir:
            return curr
        for seg in PurePosixPath(rel_dir).parts:
            curr = curr / seg
            try:
                st = os.lstat(curr)
            except FileNotFoundError:
                return None
            except OSError as exc:
                raise SecurityBoundaryError("BROWSE_PATH_UNAVAILABLE", "无法访问目标目录") from exc
            if stat.S_ISLNK(st.st_mode):
                raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "拒绝访问符号链接目录")
            if not stat.S_ISDIR(st.st_mode):
                raise SecurityBoundaryError("NOT_A_DIRECTORY", "指定路径不是目录", int(HTTPStatus.BAD_REQUEST))
        try:
            curr.resolve().relative_to(host_target_root.resolve())
        except ValueError as exc:
            raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "目录路径解析越界") from exc
        return curr

    def browse_job_files(
        self,
        *,
        job_id: str,
        rel_dir: str = "",
        include_deleted: bool = False,
    ) -> dict[str, Any]:
        cleaned_dir = (rel_dir or "").strip().strip("/")
        norm_dir = validate_backup_rel_path(cleaned_dir) if cleaned_dir else ""
        with self._job_lock(job_id):
            with self._lock:
                job = self._find_job_locked(job_id)
                nas_target_path = str(job["nasTargetPath"])
            self.sandbox.ensure_pool_ready()
            norm_target, host_target_root = self.sandbox.normalize_logical_and_host_path(nas_target_path)
            if host_target_root.exists() and not host_target_root.is_symlink() and host_target_root.is_dir():
                self._reconcile_pending_restore(job_id, host_target_root)
            with self._lock:
                versions_map = self._versions.get(job_id) or {}
                tombs_doc = self._normalize_tombstones_doc(self._tombstones.get(job_id))
                file_tombs = tombs_doc["files"]

            entries_by_name: dict[str, dict[str, Any]] = {}
            target_dir = self._resolve_browse_dir_no_symlink(host_target_root, norm_dir)
            if target_dir is not None:
                try:
                    with os.scandir(target_dir) as it:
                        for sc in it:
                            name = sc.name
                            if not norm_dir and name in RESERVED_PCBACKUP_STAGING_NAMES:
                                continue
                            if name.endswith(".del"):
                                continue
                            try:
                                st = os.lstat(sc.path)
                            except OSError:
                                continue
                            if stat.S_ISLNK(st.st_mode):
                                continue
                            child_rel = f"{norm_dir}/{name}" if norm_dir else name
                            if stat.S_ISDIR(st.st_mode):
                                entries_by_name[name] = {
                                    "name": name,
                                    "relPath": child_rel,
                                    "kind": "dir",
                                    "deleted": False,
                                    "size": 0,
                                    "mtime": int(st.st_mtime),
                                    "versionCount": 0,
                                    "latestVersionId": None,
                                }
                            elif stat.S_ISREG(st.st_mode):
                                vers = versions_map.get(child_rel) or []
                                entries_by_name[name] = {
                                    "name": name,
                                    "relPath": child_rel,
                                    "kind": "file",
                                    "deleted": False,
                                    "size": int(st.st_size),
                                    "mtime": int(st.st_mtime),
                                    "versionCount": len(vers),
                                    "latestVersionId": vers[0]["versionId"] if vers else None,
                                }
                except OSError as exc:
                    raise SecurityBoundaryError("BROWSE_FAILED", f"读取备份目录失败: {exc}") from exc

            if include_deleted:
                prefix = f"{norm_dir}/" if norm_dir else ""
                candidate_rels = set(versions_map.keys()) | set(file_tombs.keys())
                for cand_rel in sorted(candidate_rels):
                    if prefix and not cand_rel.startswith(prefix):
                        continue
                    remainder = cand_rel[len(prefix):] if prefix else cand_rel
                    if not remainder:
                        continue
                    parts = remainder.split("/")
                    head = parts[0]
                    if len(parts) == 1:
                        if head in entries_by_name:
                            continue
                        vers = versions_map.get(cand_rel) or []
                        if vers:
                            latest = vers[0]
                            entries_by_name[head] = {
                                "name": head,
                                "relPath": cand_rel,
                                "kind": "file",
                                "deleted": True,
                                "size": _safe_int(latest.get("size"), 0) or 0,
                                "mtime": _safe_int(latest.get("archivedAt"), 0) or 0,
                                "versionCount": len(vers),
                                "latestVersionId": latest.get("versionId"),
                            }
                        else:
                            tomb = file_tombs.get(cand_rel)
                            if isinstance(tomb, dict) and isinstance(tomb.get("path"), str):
                                tomb_file = self._locate_existing_regular_file_no_symlink(
                                    host_target_root, str(tomb["path"])
                                )
                                if tomb_file is not None:
                                    tst = os.lstat(tomb_file)
                                    entries_by_name[head] = {
                                        "name": head,
                                        "relPath": cand_rel,
                                        "kind": "file",
                                        "deleted": True,
                                        "size": int(tst.st_size),
                                        "mtime": int(tst.st_mtime),
                                        "versionCount": 0,
                                        "latestVersionId": None,
                                    }
                    else:
                        if head not in entries_by_name:
                            dir_rel = f"{norm_dir}/{head}" if norm_dir else head
                            entries_by_name[head] = {
                                "name": head,
                                "relPath": dir_rel,
                                "kind": "dir",
                                "deleted": True,
                                "size": 0,
                                "mtime": 0,
                                "versionCount": 0,
                                "latestVersionId": None,
                            }

            sorted_entries = sorted(
                entries_by_name.values(),
                key=lambda item: (0 if item["kind"] == "dir" else 1, item["deleted"], item["name"].lower()),
            )
            return {
                "ok": True,
                "jobId": job_id,
                "path": norm_dir,
                "nasTargetPath": norm_target,
                "entries": sorted_entries,
            }

    def list_file_versions(self, *, job_id: str, rel_path: str) -> dict[str, Any]:
        norm_rel = validate_backup_rel_path(rel_path)
        with self._job_lock(job_id):
            with self._lock:
                job = self._find_job_locked(job_id)
                nas_target_path = str(job["nasTargetPath"])
            self.sandbox.ensure_pool_ready()
            _, host_target_root = self.sandbox.normalize_logical_and_host_path(nas_target_path)
            if host_target_root.exists() and not host_target_root.is_symlink() and host_target_root.is_dir():
                self._reconcile_pending_restore(job_id, host_target_root)
            with self._lock:
                manifest_entry = (self._manifests.get(job_id) or {}).get(norm_rel)
                raw_versions = list((self._versions.get(job_id) or {}).get(norm_rel) or [])
            current_file = self._locate_existing_regular_file_no_symlink(host_target_root, norm_rel)
            if current_file is not None:
                st = os.lstat(current_file)
                current_info: dict[str, Any] = {
                    "exists": True,
                    "size": int(st.st_size),
                    "mtime": int(st.st_mtime),
                    "sha256": str(manifest_entry.get("sha256") or "") if isinstance(manifest_entry, dict) else "",
                }
            else:
                current_info = {"exists": False, "size": 0, "mtime": 0, "sha256": ""}

            versions_dir = self._verify_existing_versions_dir(host_target_root)
            versions_out: list[dict[str, Any]] = []
            for item in raw_versions:
                blob_name = str(item.get("blobName") or "")
                available = False
                if versions_dir is not None and blob_name:
                    cand = versions_dir / blob_name
                    try:
                        cst = os.lstat(cand)
                        available = (not stat.S_ISLNK(cst.st_mode)) and stat.S_ISREG(cst.st_mode)
                    except OSError:
                        available = False
                versions_out.append({
                    "versionId": item["versionId"],
                    "generation": item["generation"],
                    "archivedAt": item["archivedAt"],
                    "size": item["size"],
                    "sha256": item["sha256"],
                    "reason": item["reason"],
                    "available": available,
                })

            return {
                "ok": True,
                "jobId": job_id,
                "relPath": norm_rel,
                "current": current_info,
                "versions": versions_out,
            }

    def _resolve_source_file_locked(
        self,
        job_id: str,
        host_target_root: Path,
        norm_rel: str,
        version_id: str | None,
    ) -> tuple[Path, str, str]:
        cleaned_vid = (version_id or "").strip()
        if not cleaned_vid or cleaned_vid == "current":
            current_file = self._locate_existing_regular_file_no_symlink(host_target_root, norm_rel)
            if current_file is None:
                raise SecurityBoundaryError(
                    "FILE_NOT_FOUND",
                    "当前备份目录中不存在该文件，请选择历史版本",
                    int(HTTPStatus.NOT_FOUND),
                )
            manifest_entry = (self._manifests.get(job_id) or {}).get(norm_rel)
            expected_sha = str(manifest_entry.get("sha256") or "") if isinstance(manifest_entry, dict) else ""
            return current_file, "current", expected_sha

        if not SAFE_VERSION_ID_RE.fullmatch(cleaned_vid):
            raise SecurityBoundaryError("INVALID_VERSION_ID", "历史版本标识格式非法", int(HTTPStatus.BAD_REQUEST))
        vers = (self._versions.get(job_id) or {}).get(norm_rel) or []
        match = next((v for v in vers if v.get("versionId") == cleaned_vid), None)
        if match is None:
            raise SecurityBoundaryError("VERSION_NOT_FOUND", "找不到指定的历史版本记录", int(HTTPStatus.NOT_FOUND))
        versions_dir = self._verify_existing_versions_dir(host_target_root)
        if versions_dir is None:
            raise SecurityBoundaryError("VERSION_BLOB_MISSING", "历史版本归档文件不存在", int(HTTPStatus.NOT_FOUND))
        blob_path = versions_dir / str(match["blobName"])
        try:
            st = os.lstat(blob_path)
        except FileNotFoundError as exc:
            raise SecurityBoundaryError("VERSION_BLOB_MISSING", "历史版本归档文件已丢失", int(HTTPStatus.NOT_FOUND)) from exc
        if stat.S_ISLNK(st.st_mode):
            raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "拒绝访问符号链接归档文件")
        if not stat.S_ISREG(st.st_mode):
            raise SecurityBoundaryError("NON_REGULAR_FILE", "历史版本归档目标不是常规文件")
        try:
            blob_path.resolve().relative_to(versions_dir.resolve())
        except ValueError as exc:
            raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "归档文件路径解析越界") from exc
        return blob_path, cleaned_vid, str(match.get("sha256") or "")

    def open_download_file(
        self,
        *,
        job_id: str,
        rel_path: str,
        version_id: str | None = None,
    ) -> tuple[int, int, str]:
        norm_rel = validate_backup_rel_path(rel_path)
        with self._job_lock(job_id):
            with self._lock:
                job = self._find_job_locked(job_id)
                nas_target_path = str(job["nasTargetPath"])
            self.sandbox.ensure_pool_ready()
            _, host_target_root = self.sandbox.normalize_logical_and_host_path(nas_target_path)
            if host_target_root.exists() and not host_target_root.is_symlink() and host_target_root.is_dir():
                self._reconcile_pending_restore(job_id, host_target_root)
            source_path, resolved_vid, _ = self._resolve_source_file_locked(
                job_id, host_target_root, norm_rel, version_id
            )
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
            if hasattr(os, "O_BINARY"):
                flags |= getattr(os, "O_BINARY")
            try:
                fd = os.open(source_path, flags)
            except OSError as exc:
                if exc.errno == getattr(errno, "ELOOP", -1):
                    raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "拒绝下载符号链接文件") from exc
                raise SecurityBoundaryError("FILE_UNREADABLE", "无法打开待下载文件", int(HTTPStatus.NOT_FOUND)) from exc
            try:
                fst = os.fstat(fd)
                if not stat.S_ISREG(fst.st_mode):
                    raise SecurityBoundaryError("NON_REGULAR_FILE", "仅支持下载常规文件")
                size = int(fst.st_size)
            except Exception:
                os.close(fd)
                raise
            base_name = PurePosixPath(norm_rel).name
            if resolved_vid != "current":
                stem = Path(base_name).stem
                suffix = Path(base_name).suffix
                download_name = f"{stem}.{resolved_vid}{suffix}"
            else:
                download_name = base_name
            return fd, size, download_name

    def _record_pre_restore_version(
        self,
        job_id: str,
        host_target_root: Path,
        norm_rel: str,
        pre_restore_rec: dict[str, Any] | None,
        policy: dict[str, Any],
        *,
        owner_ids: tuple[int, int] | None = None,
    ) -> dict[str, Any]:
        """Persist a pre_restore archive entry, prune if configured, and update job archive totals.

        Caller MUST hold `self._job_lock(job_id)` and MUST NOT hold `self._lock`.
        """
        versions_updated = False
        if pre_restore_rec is not None and self._version_blob_exists(host_target_root, pre_restore_rec):
            self._merge_archived_versions_locked(job_id, {norm_rel: pre_restore_rec})
            if policy["mode"] != "off":
                self._prune_versions_locked(
                    {"id": job_id, "retentionPolicy": policy},
                    host_target_root,
                )
            self._persist_versions_index_locked(job_id, host_target_root, owner_ids=owner_ids)
            versions_updated = True

        with self._lock:
            job = self._find_job_locked(job_id)
            if versions_updated:
                ver_bytes, ver_count = self._compute_versions_totals(self._versions.get(job_id) or {})
                job["versionArchiveBytes"] = ver_bytes
                job["versionArchiveCount"] = ver_count
                self._persist_locked()
            return self._public_job_view(job)

    def _complete_restore_intent(
        self,
        job_id: str,
        host_target_root: Path,
        intent: dict[str, Any],
        *,
        owner_ids: tuple[int, int] | None = None,
    ) -> dict[str, Any]:
        """Finalize an in-place restore after the target file has been published on disk.

        Caller MUST hold `self._job_lock(job_id)` and MUST NOT hold `self._lock`.
        """
        norm_rel = validate_backup_rel_path(str(intent.get("relPath") or ""))
        src_size = max(0, _safe_int(intent.get("restoredSize"), 0) or 0)
        actual_sha = str(intent.get("restoredSha256") or "").strip().lower()
        policy = normalize_retention_policy(intent.get("policy"))
        pre_restore_rec = intent.get("preRestore") if isinstance(intent.get("preRestore"), dict) else None

        dest_file = self._locate_existing_regular_file_no_symlink(host_target_root, norm_rel)
        if dest_file is None:
            raise SecurityBoundaryError("FILE_NOT_FOUND", "恢复目标文件不存在", int(HTTPStatus.NOT_FOUND))
        dest_st = os.lstat(dest_file)
        stat_vec = [
            int(dest_st.st_ino),
            int(dest_st.st_mtime_ns),
            int(getattr(dest_st, "st_ctime_ns", dest_st.st_mtime_ns)),
        ]
        with self._lock:
            committed_prev = dict(self._manifests.get(job_id) or {})
            tombs_doc = self._normalize_tombstones_doc(self._tombstones.get(job_id))
        self._persist_commit_manifest(
            job_id,
            committed_prev,
            {norm_rel: {"size": src_size, "sha256": actual_sha}},
            {norm_rel: stat_vec},
            {norm_rel},
            batch=True,
        )
        owned_tomb = tombs_doc["files"].pop(norm_rel, None)
        if isinstance(owned_tomb, dict):
            if isinstance(owned_tomb.get("path"), str):
                stale_del = self._locate_existing_regular_file_no_symlink(
                    host_target_root, str(owned_tomb["path"])
                )
                if stale_del is not None and self._lstat_matches_file_tombstone(
                    stale_del, owned_tomb.get("stat")
                ):
                    stale_del.unlink(missing_ok=True)
            self._tombstones[job_id] = tombs_doc
            self._write_bounded_json(self._tombstones_file(job_id), tombs_doc)

        job_view = self._record_pre_restore_version(
            job_id,
            host_target_root,
            norm_rel,
            pre_restore_rec,
            policy,
            owner_ids=owner_ids,
        )
        self._restore_intent_file(job_id).unlink(missing_ok=True)
        return job_view

    def _reconcile_pending_restore(self, job_id: str, host_target_root: Path) -> dict[str, Any] | None:
        """Reconcile an interrupted in-place restore intent before any further job mutation or read.

        Caller MUST hold `self._job_lock(job_id)` and MUST NOT hold `self._lock`.
        Returns the reconciled intent dict if the interrupted restore had already published and was
        completed; otherwise returns None (including when rolled back or superseded by external edits).
        """
        if not SAFE_STATE_ID_RE.fullmatch(job_id):
            return None
        intent_path = self._restore_intent_file(job_id)
        if not intent_path.is_file() or intent_path.is_symlink():
            return None
        intent = self._read_bounded_json(intent_path, default=None)
        if not isinstance(intent, dict) or str(intent.get("jobId") or "") != job_id:
            intent_path.unlink(missing_ok=True)
            return None
        try:
            norm_rel = validate_backup_rel_path(str(intent.get("relPath") or ""))
        except SecurityBoundaryError:
            intent_path.unlink(missing_ok=True)
            return None
        restored_size = _safe_int(intent.get("restoredSize"), None)
        restored_sha = str(intent.get("restoredSha256") or "").strip().lower()
        if restored_size is None or restored_size < 0 or not SHA256_HEX_RE.fullmatch(restored_sha):
            intent_path.unlink(missing_ok=True)
            return None

        existing = self._locate_existing_regular_file_no_symlink(host_target_root, norm_rel)
        cur_triple = self._lstat_file_triple(existing)
        prev_triple = intent.get("prevStat")
        pre_restore_rec = intent.get("preRestore") if isinstance(intent.get("preRestore"), dict) else None
        published = False
        if existing is not None and (prev_triple is None or cur_triple != prev_triple):
            verified = self._verify_target_regular_file(
                host_target_root, norm_rel, restored_size, restored_sha, None
            )
            published = verified is not None

        owner_ids = self.sandbox.data_owner_ids() if os.name == "posix" and os.geteuid() == 0 else None
        if published:
            self._complete_restore_intent(job_id, host_target_root, intent, owner_ids=owner_ids)
            return intent

        still_pre_restore = False
        if prev_triple is None:
            still_pre_restore = existing is None
        elif existing is not None and cur_triple == prev_triple:
            if pre_restore_rec is not None:
                pre_size = _safe_int(pre_restore_rec.get("size"), None)
                pre_sha = str(pre_restore_rec.get("sha256") or "").strip().lower()
                if pre_size is not None and pre_size >= 0 and SHA256_HEX_RE.fullmatch(pre_sha):
                    still_pre_restore = (
                        self._verify_target_regular_file(
                            host_target_root, norm_rel, pre_size, pre_sha, None
                        )
                        is not None
                    )
                else:
                    still_pre_restore = True
            else:
                still_pre_restore = True

        if still_pre_restore:
            if pre_restore_rec is not None:
                pre_vid = str(pre_restore_rec.get("versionId") or "").strip()
                existing_vers = (self._versions.get(job_id) or {}).get(norm_rel) or []
                if pre_vid and not any(item.get("versionId") == pre_vid for item in existing_vers):
                    self._unlink_version_blob_safe(
                        self._verify_existing_versions_dir(host_target_root),
                        str(pre_restore_rec.get("blobName") or ""),
                    )
            intent_path.unlink(missing_ok=True)
            return None

        if pre_restore_rec is not None:
            policy = normalize_retention_policy(intent.get("policy"))
            self._record_pre_restore_version(
                job_id,
                host_target_root,
                norm_rel,
                pre_restore_rec,
                policy,
                owner_ids=owner_ids,
            )
        intent_path.unlink(missing_ok=True)
        return None

    def restore_file_version(
        self,
        *,
        job_id: str,
        rel_path: str,
        version_id: str | None = None,
        target_mode: str = "original",
        target_dir: str | None = None,
    ) -> dict[str, Any]:
        norm_rel = validate_backup_rel_path(rel_path)
        mode = (target_mode or "original").strip().lower()
        if mode not in ("original", "custom"):
            raise SecurityBoundaryError(
                "INVALID_RESTORE_MODE",
                "恢复目标模式仅支持 original 或 custom",
                int(HTTPStatus.BAD_REQUEST),
            )
        with self._job_lock(job_id):
            with self._lock:
                job = self._find_job_locked(job_id)
                nas_target_path = str(job["nasTargetPath"])
            with self._heavy_io_sem:
                self.sandbox.ensure_pool_ready()
                norm_job_root, host_target_root = self.sandbox.ensure_host_dir(nas_target_path)
                reconciled_intent = self._reconcile_pending_restore(job_id, host_target_root)
                cleaned_req_vid = (version_id or "").strip()
                if (
                    mode == "original"
                    and isinstance(reconciled_intent, dict)
                    and str(reconciled_intent.get("relPath") or "") == norm_rel
                    and str(reconciled_intent.get("sourceVersionId") or "") == cleaned_req_vid
                ):
                    with self._lock:
                        job = self._find_job_locked(job_id)
                        job_view = self._public_job_view(job)
                    return {
                        "ok": True,
                        "restoredPath": f"{norm_job_root}/{norm_rel}",
                        "size": max(0, _safe_int(reconciled_intent.get("restoredSize"), 0) or 0),
                        "sha256": str(reconciled_intent.get("restoredSha256") or ""),
                        "job": job_view,
                    }

                with self._lock:
                    job = self._find_job_locked(job_id)
                    policy = normalize_retention_policy(job.get("retentionPolicy"))
                    cur_gen = _safe_int(job.get("manifestGeneration"), 0) or 0
                    committed_prev = dict(self._manifests.get(job_id) or {})

                source_path, resolved_vid, expected_sha = self._resolve_source_file_locked(
                    job_id, host_target_root, norm_rel, version_id
                )
                if mode == "original" and resolved_vid == "current":
                    raise SecurityBoundaryError(
                        "INVALID_RESTORE_TARGET",
                        "当前版本已位于原备份路径，请选择历史版本或指定其他 NAS 恢复目录",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                src_st = os.lstat(source_path)
                if stat.S_ISLNK(src_st.st_mode) or not stat.S_ISREG(src_st.st_mode):
                    raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "拒绝从符号链接或非常规文件恢复")
                src_size = int(src_st.st_size)
                self.sandbox.assert_pool_space_available(src_size)
                actual_sha = self._stream_verify_part_file(source_path, src_size)
                if expected_sha and actual_sha != expected_sha:
                    raise SecurityBoundaryError(
                        "CHECKSUM_MISMATCH",
                        "待恢复文件的 SHA-256 校验未通过",
                        int(HTTPStatus.CONFLICT),
                    )

                owner_ids = self.sandbox.data_owner_ids() if os.name == "posix" and os.geteuid() == 0 else None
                if mode == "original":
                    dest_file = self._verify_safe_subpath(host_target_root, norm_rel, owner_ids)
                    prev_existing = self._locate_existing_regular_file_no_symlink(host_target_root, norm_rel)
                    prev_stat_triple = self._lstat_file_triple(prev_existing)
                    pre_restore_rec: dict[str, Any] | None = None
                    if policy["mode"] != "off" and prev_existing is not None:
                        prev_sha = self._verified_existing_file_sha(
                            host_target_root, norm_rel, committed_prev.get(norm_rel)
                        )
                        pre_restore_rec = self._archive_file_revision_locked(
                            host_target_root,
                            prev_existing,
                            rel_path=norm_rel,
                            generation=cur_gen,
                            reason="pre_restore",
                            expected_sha=prev_sha,
                            owner_ids=owner_ids,
                            seq=self._next_version_seq_locked(job_id, norm_rel),
                        )

                    restore_intent = {
                        "jobId": job_id,
                        "relPath": norm_rel,
                        "sourceVersionId": resolved_vid,
                        "restoredSize": src_size,
                        "restoredSha256": actual_sha,
                        "preRestore": pre_restore_rec,
                        "policy": policy,
                        "prevStat": prev_stat_triple,
                    }
                    intent_path = self._restore_intent_file(job_id)
                    try:
                        self._write_bounded_json(intent_path, restore_intent)
                    except Exception:
                        if pre_restore_rec is not None:
                            self._unlink_version_blob_safe(
                                self._verify_existing_versions_dir(host_target_root),
                                str(pre_restore_rec.get("blobName") or ""),
                            )
                        raise

                    try:
                        self._stream_atomic_replace(
                            source_path,
                            dest_file,
                            src_size,
                            actual_sha,
                            owner_ids=owner_ids,
                            unlink_part=False,
                        )
                    except Exception:
                        if pre_restore_rec is not None:
                            self._unlink_version_blob_safe(
                                self._verify_existing_versions_dir(host_target_root),
                                str(pre_restore_rec.get("blobName") or ""),
                            )
                        intent_path.unlink(missing_ok=True)
                        raise

                    job_view = self._complete_restore_intent(
                        job_id,
                        host_target_root,
                        restore_intent,
                        owner_ids=owner_ids,
                    )
                    restored_logical = f"{norm_job_root}/{norm_rel}"
                else:
                    raw_target_dir = (target_dir or "").strip()
                    if not raw_target_dir:
                        raise SecurityBoundaryError(
                            "TARGET_DIR_REQUIRED",
                            "请选择有效的 NAS 恢复目标目录",
                            int(HTTPStatus.BAD_REQUEST),
                        )
                    norm_dest_dir, host_dest_dir = self.sandbox.ensure_host_dir(raw_target_dir)
                    dest_owner_ids = owner_ids
                    base_name = PurePosixPath(norm_rel).name
                    dest_name = base_name
                    cand = host_dest_dir / dest_name
                    if cand.exists() or cand.is_symlink():
                        stem = Path(base_name).stem
                        suffix = Path(base_name).suffix
                        ts_tag = int(self.wall_clock())
                        dest_name = f"{stem}.restored-{ts_tag}{suffix}"
                        cand = host_dest_dir / dest_name
                        while cand.exists() or cand.is_symlink():
                            dest_name = f"{stem}.restored-{ts_tag}-{secrets.token_hex(3)}{suffix}"
                            cand = host_dest_dir / dest_name
                    dest_file = self._verify_safe_subpath(host_dest_dir, dest_name, dest_owner_ids)
                    self._stream_atomic_replace(
                        source_path,
                        dest_file,
                        src_size,
                        actual_sha,
                        owner_ids=dest_owner_ids,
                        unlink_part=False,
                    )
                    with self._lock:
                        job = self._find_job_locked(job_id)
                        job_view = self._public_job_view(job)
                    restored_logical = f"{norm_dest_dir}/{dest_name}"

            return {
                "ok": True,
                "restoredPath": restored_logical,
                "size": src_size,
                "sha256": actual_sha,
                "job": job_view,
            }


class _CompanionFailureLimiter:
    """Bounded sliding-window failure rate limiter (valid requests are never throttled)."""

    def __init__(
        self,
        *,
        max_failures: int = 8,
        window_sec: float = 60.0,
        cooldown_sec: float = 30.0,
        max_buckets: int = 64,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_failures = max_failures
        self.window_sec = window_sec
        self.cooldown_sec = cooldown_sec
        self.max_buckets = max_buckets
        self.clock = clock
        self._lock = threading.Lock()
        self._buckets: dict[str, tuple[list[float], float]] = {}

    def check_allowed(self, bucket_key: str) -> tuple[bool, int]:
        now = self.clock()
        key = (bucket_key or "default")[:128]
        with self._lock:
            entry = self._buckets.get(key)
            if entry is None:
                return True, 0
            failures, cooldown_until = entry
            if cooldown_until > now:
                return False, max(1, int(cooldown_until - now + 0.999))
            pruned = [ts for ts in failures if (now - ts) <= self.window_sec]
            if pruned:
                self._buckets[key] = (pruned, 0.0)
            else:
                self._buckets.pop(key, None)
            return True, 0

    def record_failure(self, bucket_key: str) -> int:
        now = self.clock()
        key = (bucket_key or "default")[:128]
        with self._lock:
            failures, cooldown_until = self._buckets.get(key, ([], 0.0))
            pruned = [ts for ts in failures if (now - ts) <= self.window_sec]
            pruned.append(now)
            if len(pruned) >= self.max_failures:
                cooldown_until = max(cooldown_until, now + self.cooldown_sec)
            self._buckets.pop(key, None)
            self._buckets[key] = (pruned, cooldown_until)
            while len(self._buckets) > self.max_buckets:
                evict = next((k for k in self._buckets if k != key), next(iter(self._buckets)))
                self._buckets.pop(evict, None)
            return max(0, int(cooldown_until - now + 0.999)) if cooldown_until > now else 0

    def record_success(self, bucket_key: str) -> None:
        key = (bucket_key or "default")[:128]
        with self._lock:
            self._buckets.pop(key, None)


class PcBackupHTTPServer(ZeroTrustPluginHTTPServer):
    """Zero-trust HTTP/Unix-socket server for NAS-side pcbackup."""

    MAX_CONCURRENT_CHUNK_DECODES = 4

    def __init__(
        self,
        address: tuple[str, int] | str | Path,
        *,
        backend: PcBackupBackend,
        ui_dir: Path | None = None,
        user_id: str = "u10001",
        admin_users: set[str] | None = None,
        dev: bool = False,
        trusted_proxy: bool | None = None,
        proxy_token: str | None = None,
        cgi_proxy_token: str | None = None,
        socket_group: str | int | None = None,
        require_account_header: bool = False,
        health_only: bool = False,
        default_dedicated_socket: str | Path | None = "/run/xiaomi-pcbackup/http.sock",
        max_concurrent_requests: int = ZeroTrustPluginHTTPServer.DEFAULT_MAX_CONCURRENT_REQUESTS,
        request_timeout_sec: float = ZeroTrustPluginHTTPServer.DEFAULT_REQUEST_TIMEOUT_SEC,
        lan_tls_cert_path: Path | None = None,
        lan_tls_cert_sha256: str | None = None,
        lan_tls_port: int = 18443,
        companion_release_manifest_path: Path | None = None,
    ) -> None:
        self.backend = backend
        self._chunk_decode_slots = threading.BoundedSemaphore(self.MAX_CONCURRENT_CHUNK_DECODES)
        self.pairing_limiter = _CompanionFailureLimiter(max_failures=6, window_sec=60.0, cooldown_sec=30.0)
        self.companion_auth_limiter = _CompanionFailureLimiter(max_failures=12, window_sec=60.0, cooldown_sec=30.0)
        self.lan_tls_cert_path = Path(lan_tls_cert_path) if lan_tls_cert_path is not None else None
        self.lan_tls_cert_sha256 = (lan_tls_cert_sha256 or "").strip().lower() or None
        self.lan_tls_port = int(lan_tls_port)
        self.companion_release_manifest_path = (
            Path(companion_release_manifest_path) if companion_release_manifest_path is not None else None
        )
        super().__init__(
            address,
            PcBackupRequestHandler,
            plugin_id="pcbackup",
            ui_key="pcbackup",
            cookie_name="xiaomi_pcbackup_session",
            session_header_name="X-Pcbackup-Session",
            state_dir=backend.state_dir,
            ui_dir=ui_dir,
            user_id=user_id,
            admin_users=admin_users,
            dev=dev,
            trusted_proxy=trusted_proxy,
            proxy_token=proxy_token,
            cgi_proxy_token=cgi_proxy_token,
            socket_group=socket_group,
            require_account_header=require_account_header,
            health_only=health_only,
            health_paths=("/healthz", "/api/health"),
            default_dedicated_socket=default_dedicated_socket,
            max_concurrent_requests=max_concurrent_requests,
            request_timeout_sec=request_timeout_sec,
            update_readiness_provider=(None if health_only else backend.update_readiness),
        )


class PcBackupRequestHandler(ZeroTrustPluginRequestHandler):
    max_json_body_bytes = 12 * 1024 * 1024

    @property
    def pb_server(self) -> PcBackupHTTPServer:
        return self.server  # type: ignore[return-value]

    @staticmethod
    def _opt_str(body: dict[str, Any], key: str, *, default: str = "") -> str:
        if key not in body or body[key] is None:
            return default
        val = body[key]
        if not isinstance(val, str):
            raise SecurityBoundaryError("INVALID_FIELD_TYPE", f"字段 {key} 必须为字符串", int(HTTPStatus.BAD_REQUEST))
        return val

    def _resolve_lan_tls_cert_info(self) -> tuple[str | None, int]:
        port = self.pb_server.lan_tls_port
        raw_port_hdr = (self.headers.get("X-Xiaomi-LAN-TLS-Port") or "").strip()
        if raw_port_hdr.isdigit() and 1 <= int(raw_port_hdr) <= 65535 and (
            self.pb_server.dev or self._has_valid_cgi_proxy_token()
        ):
            port = int(raw_port_hdr)

        raw_fp_hdr = (self.headers.get("X-Xiaomi-LAN-TLS-Cert-SHA256") or "").strip().lower()
        if SHA256_HEX_RE.fullmatch(raw_fp_hdr) and (self.pb_server.dev or self._has_valid_cgi_proxy_token()):
            return raw_fp_hdr, port

        if self.pb_server.lan_tls_cert_sha256 and SHA256_HEX_RE.fullmatch(self.pb_server.lan_tls_cert_sha256):
            return self.pb_server.lan_tls_cert_sha256, port

        cert_path = self.pb_server.lan_tls_cert_path
        if cert_path is not None:
            try:
                if not cert_path.parent.is_symlink() and not cert_path.is_symlink() and cert_path.is_file():
                    pem_text = read_regular_file_bytes(cert_path, max_bytes=65536).decode("utf-8")
                    return leaf_certificate_sha256(pem_text), port
            except (OSError, UnicodeDecodeError, ValueError, SecurityBoundaryError):
                pass
        return None, port

    def _companion_release_info(self) -> dict[str, Any]:
        default_info: dict[str, Any] = {
            "available": False,
            "version": "0.1.0",
            "protocolVersion": PCBACKUP_PROTOCOL_VERSION,
            "arch": "win-x64",
            "packaging": "pyinstaller-onedir-zip",
            "authenticodeSigned": False,
            "signatureType": "project-p256-detached",
            "downloadUrl": None,
            "sha256": None,
            "filename": None,
        }
        m_path = self.pb_server.companion_release_manifest_path
        if m_path is None or m_path.is_symlink() or not m_path.is_file():
            return default_info
        try:
            doc = json.loads(read_regular_file_bytes(m_path, max_bytes=65536).decode("utf-8"))
        except (OSError, UnicodeDecodeError, ValueError, SecurityBoundaryError):
            return default_info
        if not isinstance(doc, dict):
            return default_info
        art = doc.get("artifact") if isinstance(doc.get("artifact"), dict) else {}
        raw_url = doc.get("downloadUrl")
        safe_url = None
        if isinstance(raw_url, str):
            try:
                candidate = raw_url.strip()
                parsed = urllib.parse.urlsplit(candidate)
                if (parsed.scheme == "https" and parsed.hostname and not parsed.username and not parsed.password
                        and not any(c.isspace() or ord(c) < 32 for c in candidate)
                        and (parsed.port is None or 0 < parsed.port < 65536)):
                    safe_url = candidate
            except ValueError:
                pass
        sha256 = art.get("sha256")
        verified_digest_format = sha256.lower() if isinstance(sha256, str) and re.fullmatch(r"[a-fA-F0-9]{64}", sha256) else None
        return {
            "available": bool(safe_url and verified_digest_format),
            "version": str(doc.get("version") or "0.1.0")[:40],
            "protocolVersion": _safe_int(doc.get("protocolVersion"), PCBACKUP_PROTOCOL_VERSION)
            or PCBACKUP_PROTOCOL_VERSION,
            "arch": str(doc.get("arch") or "win-x64")[:32],
            "packaging": str(doc.get("packaging") or "pyinstaller-onedir-zip")[:48],
            "authenticodeSigned": bool(doc.get("authenticodeSigned", False)),
            "signatureType": str(doc.get("signatureType") or "project-p256-detached")[:48],
            "downloadUrl": safe_url,
            "sha256": verified_digest_format,
            "filename": str(art.get("filename") or "").strip() or None,
        }

    def _is_companion_gateway_request(self) -> bool:
        if (self.headers.get("X-Xiaomi-Companion-Gateway") or "").strip() == "1":
            return True
        auth_vals = self._header_values("Authorization")
        return bool(auth_vals and auth_vals[0].strip().lower().startswith("bearer "))

    def _verify_companion_channel_and_origin(self, method: str, sub_path: str) -> bool:
        if (method, sub_path) not in PCBACKUP_COMPANION_ALLOWED_ROUTES:
            if method == "POST":
                self._drain_small_request_body()
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "errorCode": "COMPANION_ROUTE_FORBIDDEN", "error": "伴侣令牌仅允许访问受限 PC 备份接口"},
            )
            return False
        if (self.headers.get("Origin") or "").strip() or (
            self.headers.get("Sec-Fetch-Site") or ""
        ).strip().lower() == "cross-site":
            if method == "POST":
                self._drain_small_request_body()
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "errorCode": "BROWSER_ORIGIN_FORBIDDEN", "error": "拒绝浏览器跨源调用伴侣接口"},
            )
            return False
        if self.pb_server.dev:
            return True
        if self.headers.get("X-Xiaomi-Proxy-Token") is not None:
            if method == "POST":
                self._drain_small_request_body()
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "errorCode": "COMPANION_ROUTE_FORBIDDEN", "error": "禁止从 App 代理通道进入伴侣认证模式"},
            )
            return False
        if self.pb_server.cgi_proxy_token:
            if (self.headers.get("X-Xiaomi-Companion-Gateway") or "").strip() != "1":
                if method == "POST":
                    self._drain_small_request_body()
                self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "errorCode": "GATEWAY_REQUIRED", "error": "缺少网关认证头"})
                return False
            if not self._has_valid_cgi_proxy_token():
                if method == "POST":
                    self._drain_small_request_body()
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "errorCode": "INVALID_GATEWAY_TOKEN", "error": "网关凭证校验失败"})
                return False
            acct = (self.headers.get("X-Xiaomi-Authenticated-User") or "").strip()
            if not acct or acct not in {self.pb_server.user_id, self.pb_server.uid_num}:
                if method == "POST":
                    self._drain_small_request_body()
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "errorCode": "IDENTITY_FORBIDDEN", "error": "账号不匹配"})
                return False
            return True
        if not self.pb_server.trusted_proxy:
            if method == "POST":
                self._drain_small_request_body()
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "errorCode": "UNTRUSTED_CHANNEL", "error": "非可信通道禁止调用"})
            return False
        return True

    def _require_companion_device(self, method: str, sub_path: str) -> dict[str, Any] | None:
        if not self._verify_companion_channel_and_origin(method, sub_path):
            return None
        auth_vals = self._header_values("Authorization")
        if len(auth_vals) > 1:
            if method == "POST":
                self._drain_small_request_body()
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "errorCode": "DUPLICATE_HEADER"})
            return None
        raw_auth = auth_vals[0].strip() if auth_vals else ""
        token = ""
        if raw_auth.lower().startswith("bearer "):
            token = raw_auth[7:].strip()
        client_bucket = self._effective_client_ip()
        if not token:
            allowed, retry_after = self.pb_server.companion_auth_limiter.check_allowed(client_bucket)
            if not allowed:
                if method == "POST":
                    self._drain_small_request_body()
                self._send_json(
                    HTTPStatus.TOO_MANY_REQUESTS,
                    {"ok": False, "errorCode": "COMPANION_RATE_LIMITED", "retryAfterSec": retry_after, "error": "认证失败过多，请稍后重试"},
                )
                return None
            self.pb_server.companion_auth_limiter.record_failure(client_bucket)
            if method == "POST":
                self._drain_small_request_body()
            self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "errorCode": "MISSING_COMPANION_TOKEN", "error": "缺少伴侣认证令牌"})
            return None
        try:
            dev = self.pb_server.backend.authenticate_device_token(token)
        except SecurityBoundaryError as exc:
            err_bucket = f"{client_bucket}:{exc.code}"
            allowed, retry_after = self.pb_server.companion_auth_limiter.check_allowed(err_bucket)
            if not allowed:
                if method == "POST":
                    self._drain_small_request_body()
                self._send_json(
                    HTTPStatus.TOO_MANY_REQUESTS,
                    {"ok": False, "errorCode": "COMPANION_RATE_LIMITED", "retryAfterSec": retry_after, "error": "认证失败过多，请稍后重试"},
                )
                return None
            self.pb_server.companion_auth_limiter.record_failure(err_bucket)
            if method == "POST":
                self._drain_small_request_body()
            self._send_json(exc.status, {"ok": False, "errorCode": exc.code, "error": exc.message})
            return None
        return dev

    def _reject_if_companion_bearer_on_admin_route(self, method: str) -> bool:
        if self._is_companion_gateway_request() and self._extract_session_token() is None:
            if method == "POST":
                self._drain_small_request_body()
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "errorCode": "COMPANION_ROUTE_FORBIDDEN", "error": "伴侣令牌无权访问管理端接口"},
            )
            return True
        return False

    def handle_api_get(self, base_prefix: str, sub_path: str, query: str) -> None:
        if sub_path == "/api/health":
            self._send_json(HTTPStatus.OK, {"ok": True, "service": "xiaomi-pcbackup"})
            return
        if sub_path == "/api/select-folder":
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {
                    "ok": False,
                    "deviceScope": "nas",
                    "errorCode": "NAS_SELECT_FOLDER_FORBIDDEN",
                    "error": "NAS 服务端禁止提供本机源目录选择接口，请在 Windows 伴侣客户端本机界面中授权目录",
                },
            )
            return
        if sub_path == "/api/companion/jobs":
            dev = self._require_companion_device("GET", sub_path)
            if dev is None:
                return
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "deviceId": dev["deviceId"],
                    "jobs": self.pb_server.backend.list_jobs_for_device(dev["deviceId"]),
                },
            )
            return
        if sub_path == "/api/jobs/session":
            dev = self._require_companion_device("GET", sub_path)
            if dev is None:
                return
            params = urllib.parse.parse_qs(query)
            job_id = (params.get("jobId") or [""])[0].strip()
            res = self.pb_server.backend.get_resumable_session(
                job_id=job_id,
                auth_device_id=dev["deviceId"],
            )
            self._send_json(HTTPStatus.OK, res)
            return
        if self._reject_if_companion_bearer_on_admin_route("GET"):
            return
        if sub_path == "/api/companion/devices":
            if not self._require_auth(mutate=False):
                return
            self._send_json(
                HTTPStatus.OK,
                {"ok": True, "devices": self.pb_server.backend.list_devices()},
            )
            return
        if sub_path == "/api/status":
            if not self._require_auth(mutate=False):
                return
            self._send_json(HTTPStatus.OK, self._build_full_status_payload())
            return
        if sub_path == "/api/jobs":
            if not self._require_auth(mutate=False):
                return
            params = urllib.parse.parse_qs(query, keep_blank_values=True)
            raw_modes = params.get("mode")
            if raw_modes is not None and len(raw_modes) > 1:
                raise SecurityBoundaryError(
                    "INVALID_MODE",
                    "mode 参数仅支持 light 或 full",
                    int(HTTPStatus.BAD_REQUEST),
                )
            mode = (raw_modes[0] if raw_modes else "").strip()
            if mode == "light":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "jobs": self.pb_server.backend.list_jobs(),
                        "devices": self.pb_server.backend.list_devices(),
                    },
                )
                return
            if mode not in ("", "full"):
                raise SecurityBoundaryError(
                    "INVALID_MODE",
                    "mode 参数仅支持 light 或 full",
                    int(HTTPStatus.BAD_REQUEST),
                )
            self._send_json(HTTPStatus.OK, self._build_full_status_payload())
            return
        if sub_path == "/api/directories":
            if not self._require_auth(mutate=False):
                return
            params = urllib.parse.parse_qs(query)
            parent = params.get("parent", [""])[0]
            self._send_json(
                HTTPStatus.OK,
                {"ok": True, "directories": self.pb_server.backend.sandbox.list_directories(parent)},
            )
            return
        if sub_path == "/api/jobs/browse":
            if not self._require_auth(mutate=False):
                return
            params = urllib.parse.parse_qs(query)
            job_id = (params.get("jobId") or [""])[0].strip()
            rel_dir = (params.get("path") or [""])[0]
            inc_raw = (params.get("includeDeleted") or ["0"])[0].strip().lower()
            include_deleted = inc_raw in ("1", "true", "yes")
            res = self.pb_server.backend.browse_job_files(
                job_id=job_id,
                rel_dir=rel_dir,
                include_deleted=include_deleted,
            )
            self._send_json(HTTPStatus.OK, res)
            return
        if sub_path == "/api/jobs/versions":
            if not self._require_auth(mutate=False):
                return
            params = urllib.parse.parse_qs(query)
            job_id = (params.get("jobId") or [""])[0].strip()
            rel_path = (params.get("relPath") or [""])[0]
            res = self.pb_server.backend.list_file_versions(
                job_id=job_id,
                rel_path=rel_path,
            )
            self._send_json(HTTPStatus.OK, res)
            return
        if sub_path == "/api/jobs/download":
            if not self._require_auth(mutate=False):
                return
            params = urllib.parse.parse_qs(query)
            job_id = (params.get("jobId") or [""])[0].strip()
            rel_path = (params.get("relPath") or [""])[0]
            version_id = (params.get("versionId") or [""])[0].strip() or None
            fd, file_size, download_name = self.pb_server.backend.open_download_file(
                job_id=job_id,
                rel_path=rel_path,
                version_id=version_id,
            )
            try:
                ascii_fallback = re.sub(r'[^A-Za-z0-9._-]', "_", download_name) or "download.bin"
                encoded_name = urllib.parse.quote(download_name, safe="")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(file_size))
                self.send_header("Cache-Control", "private, no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header(
                    "Content-Disposition",
                    f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded_name}',
                )
                self.end_headers()
                if self.command != "HEAD":
                    remaining = file_size
                    while remaining > 0:
                        chunk = os.read(fd, min(PcBackupBackend.STREAM_BUFFER_BYTES, remaining))
                        if not chunk:
                            self.close_connection = True
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
            finally:
                os.close(fd)
            return
        super().handle_api_get(base_prefix, sub_path, query)

    def _build_full_status_payload(self) -> dict[str, Any]:
        pool_ready = self.pb_server.backend.sandbox.is_pool_ready()
        cert_fp, tls_port = self._resolve_lan_tls_cert_info()
        return {
            "ok": True,
            "poolReady": pool_ready,
            "jobs": self.pb_server.backend.list_jobs(),
            "devices": self.pb_server.backend.list_devices(),
            "lanTlsCertSha256": cert_fp,
            "lanTlsPort": tls_port,
            "companionRelease": self._companion_release_info(),
            "directories": (
                self.pb_server.backend.sandbox.list_directories()
                if pool_ready
                else []
            ),
        }

    def handle_api_post(self, base_prefix: str, sub_path: str) -> None:
        if sub_path == "/api/select-folder":
            self._drain_small_request_body()
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {
                    "ok": False,
                    "deviceScope": "nas",
                    "errorCode": "NAS_SELECT_FOLDER_FORBIDDEN",
                    "error": "NAS 服务端禁止实现或代理 /api/select-folder",
                },
            )
            return
        if sub_path == "/api/companion/exchange":
            if not self._verify_companion_channel_and_origin("POST", sub_path):
                return
            client_bucket = self._effective_client_ip()
            allowed, retry_after = self.pb_server.pairing_limiter.check_allowed(client_bucket)
            if not allowed:
                self._drain_small_request_body()
                self._send_json(
                    HTTPStatus.TOO_MANY_REQUESTS,
                    {"ok": False, "errorCode": "PAIRING_RATE_LIMITED", "retryAfterSec": retry_after, "error": "配对请求过于频繁，请稍后重试"},
                )
                return
            body = self._read_json_object(
                max_bytes=16384,
                allowed_keys={"pairCode", "deviceName", "clientVersion", "protocolVersion", "authorizedSources"},
            )
            proto_ver = body.get("protocolVersion", PCBACKUP_PROTOCOL_VERSION)
            if not isinstance(proto_ver, int) or isinstance(proto_ver, bool):
                raise SecurityBoundaryError("INVALID_FIELD_TYPE", "protocolVersion 必须为整数", int(HTTPStatus.BAD_REQUEST))
            try:
                res = self.pb_server.backend.exchange_pairing(
                    pair_code=self._opt_str(body, "pairCode"),
                    device_name=self._opt_str(body, "deviceName"),
                    client_version=self._opt_str(body, "clientVersion", default="0.1.0"),
                    protocol_version=proto_ver,
                    authorized_sources=body.get("authorizedSources"),
                )
            except SecurityBoundaryError as exc:
                if exc.status == int(HTTPStatus.UNAUTHORIZED):
                    self.pb_server.pairing_limiter.record_failure(client_bucket)
                raise
            self.pb_server.pairing_limiter.record_success(client_bucket)
            self._send_json(HTTPStatus.OK, res)
            return
        if sub_path == "/api/companion/heartbeat":
            dev = self._require_companion_device("POST", sub_path)
            if dev is None:
                return
            body = self._read_json_object(
                max_bytes=262144,
                allowed_keys={"deviceName", "clientVersion", "authorizedSources"},
            )
            res = self.pb_server.backend.companion_heartbeat(
                device_id=dev["deviceId"],
                device_name=self._opt_str(body, "deviceName") or None,
                client_version=self._opt_str(body, "clientVersion") or None,
                authorized_sources=body.get("authorizedSources") if "authorizedSources" in body else None,
            )
            self._send_json(HTTPStatus.OK, res)
            return
        if sub_path == "/api/companion/job-state":
            dev = self._require_companion_device("POST", sub_path)
            if dev is None:
                return
            body = self._read_json_object(
                max_bytes=131072,
                allowed_keys={
                    "jobId",
                    "phase",
                    "localPaused",
                    "percent",
                    "transferredBytesText",
                    "lastSyncAt",
                    "commandAck",
                    "reportSummary",
                    "runId",
                },
            )
            local_paused_raw = body.get("localPaused")
            if local_paused_raw is not None and not isinstance(local_paused_raw, bool):
                raise SecurityBoundaryError("INVALID_FIELD_TYPE", "localPaused 必须为布尔值", int(HTTPStatus.BAD_REQUEST))
            pct_raw = body.get("percent")
            if pct_raw is not None and (not isinstance(pct_raw, int) or isinstance(pct_raw, bool)):
                raise SecurityBoundaryError("INVALID_FIELD_TYPE", "percent 必须为整数", int(HTTPStatus.BAD_REQUEST))
            cmd_ack_raw = body.get("commandAck")
            if cmd_ack_raw is not None and not isinstance(cmd_ack_raw, dict):
                raise SecurityBoundaryError("INVALID_FIELD_TYPE", "commandAck 必须为对象", int(HTTPStatus.BAD_REQUEST))
            rep_sum_raw = body.get("reportSummary")
            if rep_sum_raw is not None and not isinstance(rep_sum_raw, dict):
                raise SecurityBoundaryError("INVALID_FIELD_TYPE", "reportSummary 必须为对象", int(HTTPStatus.BAD_REQUEST))
            res = self.pb_server.backend.report_job_state(
                job_id=self._opt_str(body, "jobId"),
                auth_device_id=dev["deviceId"],
                phase=self._opt_str(body, "phase"),
                local_paused=local_paused_raw,
                percent=pct_raw,
                transferred_bytes_text=self._opt_str(body, "transferredBytesText") or None,
                last_sync_at=self._opt_str(body, "lastSyncAt") or None,
                command_ack=cmd_ack_raw,
                report_summary=rep_sum_raw,
                run_id=self._opt_str(body, "runId") or None,
            )
            self._send_json(HTTPStatus.OK, res)
            return
        if sub_path == "/api/jobs/plan":
            auth_device_id: str | None = None
            if self._is_companion_gateway_request():
                dev = self._require_companion_device("POST", sub_path)
                if dev is None:
                    return
                auth_device_id = dev["deviceId"]
            elif not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                max_bytes=10 * 1024 * 1024,
                allowed_keys={"jobId", "files", "mode", "runId", "fullVerify"},
            )
            files = body.get("files")
            if not isinstance(files, list):
                raise SecurityBoundaryError("INVALID_MANIFEST", "files 字段必须为数组", int(HTTPStatus.BAD_REQUEST))
            if "fullVerify" in body:
                full_verify_raw = body["fullVerify"]
                if not isinstance(full_verify_raw, bool):
                    raise SecurityBoundaryError("INVALID_FIELD_TYPE", "fullVerify 必须为布尔值", int(HTTPStatus.BAD_REQUEST))
                full_verify = full_verify_raw
            else:
                full_verify = False
            res = self.pb_server.backend.plan_incremental_sync(
                job_id=self._opt_str(body, "jobId"),
                files=files,
                mode=self._opt_str(body, "mode", default="full"),
                run_id=self._opt_str(body, "runId") or None,
                auth_device_id=auth_device_id,
                full_verify=full_verify,
            )
            self._send_json(HTTPStatus.OK, res)
            return
        if sub_path == "/api/jobs/chunk":
            auth_device_id = None
            if self._is_companion_gateway_request():
                dev = self._require_companion_device("POST", sub_path)
                if dev is None:
                    return
                auth_device_id = dev["deviceId"]
            elif not self._require_auth(mutate=True):
                return
            if not self.pb_server._chunk_decode_slots.acquire(timeout=30.0):
                self._drain_small_request_body()
                raise SecurityBoundaryError(
                    "UPLOAD_QUEUE_BUSY",
                    "大文件分片上传并发已达内存保护上限，请稍后重试",
                    int(HTTPStatus.SERVICE_UNAVAILABLE),
                )
            try:
                body = self._read_json_object(
                    allowed_keys={"jobId", "sessionId", "relPath", "offset", "dataBase64", "chunkSha256", "fileSha256"}
                )
                offset = body.get("offset")
                if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
                    raise SecurityBoundaryError("INVALID_OFFSET", "offset 必须为非负整数", int(HTTPStatus.BAD_REQUEST))
                try:
                    raw_chunk = base64.b64decode(self._opt_str(body, "dataBase64"), validate=True)
                except SecurityBoundaryError:
                    raise
                except Exception as exc:
                    raise SecurityBoundaryError(
                        "INVALID_BASE64",
                        "dataBase64 不是有效的 Base64 编码",
                        int(HTTPStatus.BAD_REQUEST),
                    ) from exc
                del body["dataBase64"]
                res = self.pb_server.backend.upload_chunk(
                    job_id=self._opt_str(body, "jobId"),
                    session_id=self._opt_str(body, "sessionId"),
                    rel_path=body.get("relPath"),
                    offset=offset,
                    chunk_bytes=raw_chunk,
                    chunk_sha256=self._opt_str(body, "chunkSha256") or None,
                    file_sha256=self._opt_str(body, "fileSha256") or None,
                    auth_device_id=auth_device_id,
                )
            finally:
                self.pb_server._chunk_decode_slots.release()
            self._send_json(HTTPStatus.OK, res)
            return
        if sub_path == "/api/jobs/commit":
            auth_device_id = None
            if self._is_companion_gateway_request():
                dev = self._require_companion_device("POST", sub_path)
                if dev is None:
                    return
                auth_device_id = dev["deviceId"]
            elif not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                max_bytes=65536,
                allowed_keys={"jobId", "sessionId", "excludeRelPaths"},
            )
            if "excludeRelPaths" in body:
                raw_excludes = body.get("excludeRelPaths")
                if not isinstance(raw_excludes, list):
                    raise SecurityBoundaryError(
                        "INVALID_EXCLUDE_PATHS",
                        "excludeRelPaths 必须是字符串相对路径数组",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                exclude_rel_paths: list[str] | None = raw_excludes
            else:
                exclude_rel_paths = None
            res = self.pb_server.backend.commit_incremental_sync(
                job_id=self._opt_str(body, "jobId"),
                session_id=self._opt_str(body, "sessionId"),
                exclude_rel_paths=exclude_rel_paths,
                auth_device_id=auth_device_id,
            )
            self._send_json(HTTPStatus.OK, res)
            return
        if self._reject_if_companion_bearer_on_admin_route("POST"):
            return
        if sub_path == "/api/companion/pairings":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(max_bytes=4096, allowed_keys={"nasUrl", "label"})
            cert_fp, tls_port = self._resolve_lan_tls_cert_info()
            if not cert_fp:
                raise SecurityBoundaryError(
                    "LAN_TLS_CERT_UNAVAILABLE",
                    "未检测到 NAS 局域网 HTTPS 证书指纹，无法生成可信配对串",
                    int(HTTPStatus.SERVICE_UNAVAILABLE),
                )
            raw_nas_url = self._opt_str(body, "nasUrl")
            if not raw_nas_url.strip():
                host_hdr = (self.headers.get("Host") or "").strip()
                if not host_hdr or any(ord(c) < 32 or ord(c) == 127 for c in host_hdr):
                    raise SecurityBoundaryError("INVALID_NAS_URL", "请提供有效的 NAS HTTPS 访问地址", int(HTTPStatus.BAD_REQUEST))
                if host_hdr.startswith("["):
                    host_only = host_hdr.split("]", 1)[0] + "]"
                else:
                    host_only = host_hdr.split(":", 1)[0]
                raw_nas_url = f"https://{host_only}:{tls_port}"
            res = self.pb_server.backend.create_pairing(
                nas_url=raw_nas_url,
                cert_sha256=cert_fp,
                label=self._opt_str(body, "label"),
            )
            self._send_json(HTTPStatus.OK, res)
            return
        if sub_path == "/api/companion/devices/revoke":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(max_bytes=4096, allowed_keys={"deviceId"})
            res = self.pb_server.backend.revoke_device(device_id=self._opt_str(body, "deviceId"))
            self._send_json(HTTPStatus.OK, res)
            return
        if sub_path == "/api/directories/mkdir":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(max_bytes=4096, allowed_keys={"parentPath", "name"})
            parent = self._opt_str(body, "parentPath") or self.pb_server.backend.sandbox.default_logical_root
            created = self.pb_server.backend.sandbox.create_subdirectory(
                parent,
                self._opt_str(body, "name"),
            )
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "path": created,
                    "directories": self.pb_server.backend.sandbox.list_directories(parent),
                },
            )
            return
        if sub_path == "/api/jobs":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                max_bytes=8192,
                allowed_keys={"deviceId", "sourceId", "nasTargetPath", "schedule", "retentionPolicy"},
            )
            job = self.pb_server.backend.create_job(
                device_id=self._opt_str(body, "deviceId"),
                source_id=self._opt_str(body, "sourceId"),
                nas_target_path=self._opt_str(body, "nasTargetPath"),
                schedule=self._opt_str(body, "schedule", default="6h"),
                retention_policy=body.get("retentionPolicy") if "retentionPolicy" in body else None,
            )
            self._send_json(HTTPStatus.OK, {"ok": True, "job": job})
            return
        if sub_path == "/api/jobs/retention":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                max_bytes=4096,
                allowed_keys={"jobId", "retentionPolicy"},
            )
            res = self.pb_server.backend.update_job_retention(
                job_id=self._opt_str(body, "jobId"),
                retention_policy=body.get("retentionPolicy"),
            )
            self._send_json(HTTPStatus.OK, res)
            return
        if sub_path == "/api/jobs/restore":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                max_bytes=8192,
                allowed_keys={"jobId", "relPath", "versionId", "targetMode", "targetDir"},
            )
            res = self.pb_server.backend.restore_file_version(
                job_id=self._opt_str(body, "jobId"),
                rel_path=body.get("relPath"),
                version_id=self._opt_str(body, "versionId") or None,
                target_mode=self._opt_str(body, "targetMode", default="original"),
                target_dir=self._opt_str(body, "targetDir") or None,
            )
            self._send_json(HTTPStatus.OK, res)
            return
        if sub_path == "/api/jobs/action":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(max_bytes=4096, allowed_keys={"jobId", "action"})
            job_id_val = self._opt_str(body, "jobId")
            action_val = self._opt_str(body, "action")
            res = self.pb_server.backend.mutate_job(
                job_id=job_id_val,
                action=action_val,
            )
            self._send_json(HTTPStatus.OK, res)
            return
        super().handle_api_post(base_prefix, sub_path)


def _resolve_companion_release_manifest_path(
    cli_path: Path | None,
    env_value: str | None,
    state_dir: Path,
    bundled_manifest: Path | None = None,
) -> Path:
    """Prefer an operator-provisioned manifest to the signed plugin's bundled release."""
    if cli_path is not None:
        return cli_path
    cleaned_env = (env_value or "").strip()
    if cleaned_env:
        return Path(cleaned_env)
    provisioned = state_dir.parent / "companion" / "companion-release.json"
    if bundled_manifest is not None and not provisioned.exists():
        return bundled_manifest
    return provisioned


def run_pcbackup_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Xiaomi NAS First-Party PC Backup Service")
    parser.add_argument("--host", default=os.environ.get("HOST", "").strip() or "127.0.0.1")
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--unix-socket", default=os.environ.get("UNIX_SOCKET", "/run/xiaomi-pcbackup/http.sock").strip())
    parser.add_argument("--socket-group", default=os.environ.get("SOCKET_GROUP", "").strip() or "www-data")
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=Path(os.environ.get("PCBACKUP_DATA", "").strip() or "/data/backup/plugins/pcbackup/state"),
    )
    parser.add_argument(
        "--ui-dir",
        type=Path,
        default=Path(os.environ.get("STATIC_DIR", "").strip() or "/data/plugin/pcbackup/current/ui"),
    )
    parser.add_argument("--pool-mount", type=Path, default=Path(os.environ.get("POOL_MOUNT", "").strip() or "/nas/pool0"))
    parser.add_argument(
        "--user-id",
        default=os.environ.get("PLUG_USER", "").strip() or os.environ.get("NAS_USER_ID", "").strip() or "u10001",
    )
    _raw_na = os.environ.get("NATIVE_ACCESS_FILE", "").strip()
    parser.add_argument("--native-access-file", type=Path, default=None)
    _raw_pt = os.environ.get("GATEWAY_PROXY_TOKEN_FILE", "").strip()
    parser.add_argument("--proxy-token-file", type=Path, default=Path(_raw_pt) if _raw_pt else None)
    parser.add_argument(
        "--companion-release-manifest",
        type=Path,
        default=None,
        help="Path to signed companion-release.json manifest",
    )
    parser.add_argument("--dev", action="store_true")
    args = parser.parse_args(argv)
    if args.port is None:
        raw_port = os.environ.get("PLUG_PORT", "").strip()
        if raw_port:
            try:
                args.port = int(raw_port)
            except ValueError:
                parser.error(f"Invalid PLUG_PORT environment value: {raw_port!r}")
        else:
            args.port = 9303
    if not (0 <= int(args.port) <= 65535):
        parser.error(f"Port out of range (0..65535): {args.port}")
    args.unix_socket = str(args.unix_socket or "").strip()
    os.umask(0o077)

    raw_uid = (args.user_id or "").strip() or "u10001"
    owner_uid = raw_uid if raw_uid.startswith("u") else f"u{raw_uid}"
    effective_na = args.native_access_file if args.native_access_file is not None else (Path(_raw_na) if _raw_na else None)
    effective_release_manifest = _resolve_companion_release_manifest_path(
        args.companion_release_manifest,
        os.environ.get("COMPANION_RELEASE_MANIFEST"),
        args.state_dir,
        args.ui_dir.parent / "companion-release.json",
    )
    admin_users, proxy_token = load_native_access_and_proxy_token(
        native_access_file=effective_na,
        proxy_token_file=args.proxy_token_file,
        owner_uid=owner_uid,
        optional_native_access=(args.native_access_file is None and bool(_raw_na)),
    )

    backend = PcBackupBackend(
        state_dir=args.state_dir,
        pool_mount=args.pool_mount,
        owner_id=owner_uid,
        require_pool_ready=True,
        require_pool_mount=not args.dev,
    )

    with sigterm_shutdown_context() as (stop_requested, register_active_server, dispatched_box):
        if not args.dev and args.unix_socket and hasattr(socket, "AF_UNIX"):
            unix_srv: PcBackupHTTPServer | None = None
            health_srv: PcBackupHTTPServer | None = None
            health_thread: threading.Thread | None = None
            health_started = False
            try:
                unix_srv = PcBackupHTTPServer(
                    args.unix_socket,
                    backend=backend,
                    ui_dir=args.ui_dir,
                    user_id=owner_uid,
                    admin_users=admin_users,
                    dev=False,
                    trusted_proxy=True,
                    proxy_token=None,
                    cgi_proxy_token=proxy_token,
                    socket_group=args.socket_group,
                    require_account_header=bool(admin_users is not None),
                    companion_release_manifest_path=effective_release_manifest,
                )
                health_srv = PcBackupHTTPServer(
                    (args.host, args.port),
                    backend=backend,
                    ui_dir=args.ui_dir,
                    user_id=owner_uid,
                    dev=False,
                    trusted_proxy=False,
                    health_only=True,
                )
                health_thread = threading.Thread(
                    target=health_srv.serve_forever,
                    name="pcbackup-health",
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

        srv: PcBackupHTTPServer | None = None
        try:
            srv = PcBackupHTTPServer(
                (args.host, args.port),
                backend=backend,
                ui_dir=args.ui_dir,
                user_id=owner_uid,
                admin_users=admin_users,
                dev=args.dev,
                trusted_proxy=bool(args.dev),
                proxy_token=None,
                cgi_proxy_token=None,
                companion_release_manifest_path=effective_release_manifest,
            )
            register_active_server(srv)
            if not stop_requested.is_set() or dispatched_box[0]:
                try:
                    srv.serve_forever()
                except KeyboardInterrupt:
                    pass
        finally:
            register_active_server(None)
            if srv is not None:
                srv.server_close()
        return 0

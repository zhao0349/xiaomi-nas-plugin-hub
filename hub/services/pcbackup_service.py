"""First-party zero-trust NAS backend for PC Incremental Backup (`pcbackup`).

Responsibilities (NAS side ONLY):
- Strictly prohibits `/api/select-folder` on the NAS origin (preventing cross-device path footguns).
- Anchors `nasTargetPath` inside the owner's external data pool via `DataPoolSandbox`.
- Implements chunked resumable incremental upload:
  - Manifest diffing: uploads only added/modified files, skips unchanged files automatically,
    and renames PC-deleted files on the NAS target to `<filename>.del` tombstones without destructive loss.
  - Type B completion confirmation: keeps `status="confirming"`, `serverConfirmedCompleted=False` at 100%
    bytes until SHA-256 verification and atomic target replacement succeed on `POST /api/jobs/commit`.
"""

from __future__ import annotations

import argparse
import base64
import copy
import errno
import hashlib
import json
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
from typing import Any, Callable

from .pcbackup_companion import COMPANION_DEFAULT_HOST, COMPANION_DEFAULT_PORT
from ..security import (
    DEFAULT_CSP,
    DataPoolSandbox,
    SecurityBoundaryError,
    ZeroTrustPluginHTTPServer,
    ZeroTrustPluginRequestHandler,
    atomic_write_private_bytes,
    atomic_write_private_json,
    ensure_private_dir,
    load_native_access_and_proxy_token,
    read_private_json,
    read_regular_file_bytes,
    sigterm_shutdown_context,
)


SCHEDULE_LABELS: dict[str, str] = {
    "manual": "仅手动触发增量同步",
    "15m": "每 15 分钟增量同步",
    "1h": "每 1 小时增量同步",
    "6h": "每 6 小时增量同步",
    "24h": "每日凌晨增量同步",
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
RESERVED_PCBACKUP_STAGING_NAMES = frozenset({".pcbackup-staging", PCBACKUP_STAGING_DIRNAME, ".xiaomi-plugin-hub-staging"})
SAFE_STATE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")


class PcBackupBackend:
    """Zero-trust incremental backup engine running on the Xiaomi NAS."""

    MAX_CHUNK_BYTES = 8 * 1024 * 1024
    STREAM_BUFFER_BYTES = 65536
    MAX_STATE_JSON_BYTES = 16 * 1024 * 1024
    MAX_COMMIT_JOURNAL_BYTES = 32 * 1024 * 1024
    CHECKPOINT_FLUSH_BYTES = 16 * 1024 * 1024
    CHECKPOINT_FLUSH_SEC = 5.0
    _COMMIT_JOURNAL_KEYS = (
        "commitStarted",
        "commitGeneration",
        "deletePlan",
        "dirDeletePlan",
        "archivedDeletes",
        "archivedDirDeletes",
        "publishedFiles",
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
        self._lock = threading.RLock()
        self._manifests: dict[str, dict[str, dict[str, Any]]] = {}
        self._tombstones: dict[str, dict[str, Any]] = {}
        self._sessions: dict[str, dict[str, Any]] = {}
        self._session_flush_meta: dict[str, tuple[int, float]] = {}
        self._session_dirty_parts: dict[str, set[Path]] = {}
        self._state = self._load_state()
        if self._reclaim_orphan_staging_locked():
            self._persist_locked()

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

    def _session_staging_dir(self, session_id: str) -> Path:
        if not SAFE_STATE_ID_RE.fullmatch(session_id):
            raise SecurityBoundaryError("SESSION_NOT_FOUND", "同步会话标识格式非法", int(HTTPStatus.BAD_REQUEST))
        target_logical = self._resolve_session_target_logical_locked(session_id)
        if target_logical:
            _, host_target_root = self.sandbox.ensure_host_dir(target_logical)
            res = self._target_session_staging_dir(host_target_root, session_id, create=True)
            assert res is not None
            return res
        return ensure_private_dir(self._pool_staging_root() / session_id, mode=0o700)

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
        return {
            "commitStarted": bool(sess.get("commitStarted", False)),
            "commitGeneration": _safe_int(sess.get("commitGeneration"), None),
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
            "publishedFiles": (
                dict(sess.get("publishedFiles")) if isinstance(sess.get("publishedFiles"), dict) else {}
            ),
        }

    def _manifest_file(self, job_id: str) -> Path:
        if not SAFE_STATE_ID_RE.fullmatch(job_id):
            raise SecurityBoundaryError("JOB_NOT_FOUND", "备份任务标识格式非法", int(HTTPStatus.BAD_REQUEST))
        return self.manifests_dir / f"{job_id}.json"

    def _tombstones_file(self, job_id: str) -> Path:
        if not SAFE_STATE_ID_RE.fullmatch(job_id):
            raise SecurityBoundaryError("JOB_NOT_FOUND", "备份任务标识格式非法", int(HTTPStatus.BAD_REQUEST))
        return self.manifests_dir / f"{job_id}-tombstones.json"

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
        migrated_legacy = False

        if isinstance(loaded, dict) and isinstance(loaded.get("jobs"), list):
            for raw_job in loaded["jobs"]:
                if not isinstance(raw_job, dict) or not SAFE_STATE_ID_RE.fullmatch(str(raw_job.get("id") or "")):
                    continue
                job_copy = dict(raw_job)
                jid = str(job_copy["id"])
                inline_manifest = job_copy.pop("committedManifest", None)
                m_file = self._manifest_file(jid)
                if isinstance(inline_manifest, dict) and inline_manifest and not m_file.exists() and not m_file.is_symlink():
                    self._write_bounded_json(m_file, inline_manifest)
                    self._manifests[jid] = inline_manifest
                    migrated_legacy = True
                else:
                    disk_m = self._read_bounded_json(m_file, default={})
                    self._manifests[jid] = disk_m if isinstance(disk_m, dict) else {}
                disk_tombs = self._read_bounded_json(self._tombstones_file(jid), default={})
                self._tombstones[jid] = self._normalize_tombstones_doc(disk_tombs)
                job_copy.pop("tombstonedPaths", None)
                jobs_out.append(job_copy)

            legacy_sessions = loaded.get("sessions")
            if isinstance(legacy_sessions, dict) and legacy_sessions:
                for sid, sdata in legacy_sessions.items():
                    if isinstance(sdata, dict) and SAFE_STATE_ID_RE.fullmatch(str(sid)):
                        offsets = dict(sdata.get("uploadedOffsets") or {})
                        commit_keys_set = set(self._COMMIT_JOURNAL_KEYS)
                        plan_doc = {
                            k: v for k, v in sdata.items() if k != "uploadedOffsets" and k not in commit_keys_set
                        }
                        self._write_bounded_json(self._session_plan_file(sid), plan_doc)
                        self._write_bounded_json(self._session_offsets_file(sid), offsets)
                        if any(k in sdata for k in self._COMMIT_JOURNAL_KEYS):
                            self._write_commit_journal_json(
                                self._session_commit_file(sid),
                                self._extract_session_commit_doc(sdata),
                            )
                        migrated_legacy = True

        # Load active split sessions from `sessions/`
        jobs_by_id = {str(j["id"]): j for j in jobs_out}
        commit_keys_set = set(self._COMMIT_JOURNAL_KEYS)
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
            elif any(k in plan_doc for k in self._COMMIT_JOURNAL_KEYS):
                extracted = self._extract_session_commit_doc(plan_doc)
                self._write_commit_journal_json(commit_path, extracted)
                stripped_plan = {
                    k: v for k, v in plan_doc.items() if k != "uploadedOffsets" and k not in commit_keys_set
                }
                self._write_bounded_json(plan_path, stripped_plan)
            self._sessions[sid] = plan_doc
            flushed_sum = sum(int(v) for v in offsets_clean.values() if isinstance(v, int))
            self._session_flush_meta[sid] = (flushed_sum, float(self.wall_clock()))

        if isinstance(loaded, dict):
            for m_path in sorted(self.manifests_dir.glob("*.json")):
                if m_path.is_symlink() or not m_path.is_file():
                    continue
                if m_path.name.endswith("-tombstones.json"):
                    m_jid = m_path.name[: -len("-tombstones.json")]
                else:
                    m_jid = m_path.stem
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

        state_obj: dict[str, Any] = {
            "jobs": jobs_out,
            "pendingStagingCleanup": pending_cleanup,
            "pendingStagingTargets": pending_targets,
        }
        if migrated_legacy:
            self._write_bounded_json(self.state_file, state_obj)
        return state_obj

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
    def _public_job_view(job: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": job["id"],
            "pcName": job["pcName"],
            "sourcePath": job["sourcePath"],
            "nasTargetPath": job["nasTargetPath"],
            "schedule": job.get("schedule", "6h"),
            "scheduleLabel": job["scheduleLabel"],
            "addedFiles": _safe_int(job.get("addedFiles", 0), 0) or 0,
            "modifiedFiles": _safe_int(job.get("modifiedFiles", 0), 0) or 0,
            "unchangedFiles": _safe_int(job.get("unchangedFiles", 0), 0) or 0,
            "deletedMarkedFiles": _safe_int(job.get("deletedMarkedFiles", 0), 0) or 0,
            "transferredBytesText": job.get("transferredBytesText", "0 B / 0 B"),
            "percent": _safe_int(job.get("percent", 0), 0) or 0,
            "serverConfirmedCompleted": bool(job.get("serverConfirmedCompleted", False)),
            "status": job.get("status", "queued"),
            "lastSyncAt": job.get("lastSyncAt", "等待首次增量扫描"),
            "manifestGeneration": _safe_int(job.get("manifestGeneration", 0), 0) or 0,
        }

    def list_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            prev_pending = list(self._state.get("pendingStagingCleanup") or [])
            prev_pending_targets = dict(self._state.get("pendingStagingTargets") or {})
            if self._reclaim_orphan_staging_locked():
                try:
                    self._persist_locked()
                except Exception:
                    self._state["pendingStagingCleanup"] = prev_pending
                    self._state["pendingStagingTargets"] = prev_pending_targets
                    raise
            return [self._public_job_view(j) for j in self._state["jobs"]]

    def create_job(
        self,
        *,
        pc_name: str,
        source_path: str,
        nas_target_path: str,
        schedule: str = "6h",
    ) -> dict[str, Any]:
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
        if schedule not in SCHEDULE_LABELS:
            raise SecurityBoundaryError(
                "INVALID_SCHEDULE",
                "无效的备份调度周期",
                int(HTTPStatus.BAD_REQUEST),
            )
        self.sandbox.ensure_pool_ready()
        norm_nas_target, host_target_root = self.sandbox.normalize_logical_and_host_path(nas_target_path)

        with self._lock:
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
                "pcName": cleaned_pc,
                "sourcePath": raw_src,
                "nasTargetPath": norm_nas_target,
                "schedule": schedule,
                "scheduleLabel": SCHEDULE_LABELS[schedule],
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
                "lastSyncAt": "已创建任务 · 等待桌面端提交增量清单",
            }
            self._manifests[job_id] = {}
            self._tombstones[job_id] = {}
            self._state["jobs"].insert(0, job)
            try:
                self._persist_locked()
            except Exception:
                self._state["jobs"] = [j for j in self._state["jobs"] if j["id"] != job_id]
                self._manifests.pop(job_id, None)
                self._tombstones.pop(job_id, None)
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

    def _ensure_no_target_conflict_locked(
        self,
        norm_nas_target: str,
        host_target_root: Path,
        *,
        exclude_job_id: str | None = None,
    ) -> None:
        for other in self._state["jobs"]:
            if exclude_job_id is not None and other.get("id") == exclude_job_id:
                continue
            other_target = str(other.get("nasTargetPath") or "")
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

    EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()

    @classmethod
    def _verify_target_regular_file(
        cls,
        root_dir: Path,
        rel_posix: str,
        expected_size: int,
        expected_sha256: str,
        saved_stat: Any = None,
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
            expected_size > cls.STREAM_BUFFER_BYTES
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

    def _purge_target_staging_if_exists(self, target_logical: str | None, session_id: str) -> bool:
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
        return self._purge_staging_dir_if_exists(target_staging, session_id, remove_empty_parent=True)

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

    def _fsync_dirty_session_parts_locked(self, session_id: str) -> None:
        """Ensure all buffered `.part` bytes for `session_id` hit stable media BEFORE persisting checkpoint offsets."""
        dirty = self._session_dirty_parts.get(session_id)
        if not dirty:
            return
        sync_flags = (
            os.O_RDWR
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        if hasattr(os, "O_BINARY"):
            sync_flags |= getattr(os, "O_BINARY")
        for part_path in sorted(list(dirty), key=str):
            if not part_path.exists() and not part_path.is_symlink():
                dirty.discard(part_path)
                continue
            fd = os.open(part_path, sync_flags)
            try:
                fst = os.fstat(fd)
                if not stat.S_ISREG(fst.st_mode):
                    raise SecurityBoundaryError("NON_REGULAR_STAGING_FILE", "分片暂存目标不是常规文件")
                os.fsync(fd)
            finally:
                os.close(fd)
            dirty.discard(part_path)
        self._session_dirty_parts.pop(session_id, None)

    def _remove_session_artifacts_locked(
        self,
        session_id: str,
        *,
        nas_target_path: str | None = None,
    ) -> None:
        target_logical = self._resolve_session_target_logical_locked(session_id, nas_target_path)
        self._sessions.pop(session_id, None)
        self._session_flush_meta.pop(session_id, None)
        self._session_dirty_parts.pop(session_id, None)
        if SAFE_STATE_ID_RE.fullmatch(session_id):
            cleaned_target = self._purge_target_staging_if_exists(target_logical, session_id)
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
            pending = list(self._state.get("pendingStagingCleanup") or [])
            pending_targets = dict(self._state.get("pendingStagingTargets") or {})
            if cleaned_target and cleaned_on_pool:
                if session_id in pending:
                    self._state["pendingStagingCleanup"] = [s for s in pending if s != session_id]
                if session_id in pending_targets:
                    pending_targets.pop(session_id, None)
                    self._state["pendingStagingTargets"] = pending_targets
            else:
                if session_id not in pending:
                    pending.append(session_id)
                    self._state["pendingStagingCleanup"] = pending
                if target_logical:
                    pending_targets[session_id] = target_logical
                    self._state["pendingStagingTargets"] = pending_targets
            self._session_plan_file(session_id).unlink(missing_ok=True)
            self._session_offsets_file(session_id).unlink(missing_ok=True)
            self._session_commit_file(session_id).unlink(missing_ok=True)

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

    def _reconcile_interrupted_commit_locked(self, job: dict[str, Any], host_target_root: Path) -> None:
        job_id = str(job["id"])
        active_sid = str(job.get("activeSessionId") or "")
        if not active_sid:
            return
        active_sess = self._sessions.get(active_sid)
        if (
            not isinstance(active_sess, dict)
            or active_sess.get("jobId") != job_id
            or not active_sess.get("commitStarted")
        ):
            return
        try:
            sess_staging_dir = self._locate_existing_session_staging_dir(host_target_root, active_sid)
        except SecurityBoundaryError:
            sess_staging_dir = None
        staging_accessible = sess_staging_dir is not None

        target_manifest = active_sess.get("targetManifest") or {}
        delete_plan = active_sess.get("deletePlan") if isinstance(active_sess.get("deletePlan"), dict) else {}
        dir_delete_plan = (
            active_sess.get("dirDeletePlan") if isinstance(active_sess.get("dirDeletePlan"), dict) else {}
        )
        archived_deletes = active_sess.setdefault("archivedDeletes", {})
        archived_dir_deletes = active_sess.setdefault("archivedDirDeletes", {})
        published_files = active_sess.setdefault("publishedFiles", {})
        committed = dict(self._manifests.get(job_id) or {})
        tombs_doc = self._normalize_tombstones_doc(self._tombstones.get(job_id))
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

        for del_rel in active_sess.get("deletedPaths") or []:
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

        for rel in active_sess.get("uploadPaths") or []:
            if not isinstance(rel, str):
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

        if tombs_dirty:
            updated_tombs = {"files": file_tombs, "dirs": dir_tombs}
            self._tombstones[job_id] = updated_tombs
            try:
                self._write_bounded_json(self._tombstones_file(job_id), updated_tombs)
            except (OSError, SecurityBoundaryError):
                pass
        if dirty:
            self._manifests[job_id] = committed
            try:
                self._write_bounded_json(self._manifest_file(job_id), committed)
            except (OSError, SecurityBoundaryError):
                pass
        if sess_dirty and SAFE_STATE_ID_RE.fullmatch(active_sid):
            try:
                self._write_commit_journal_json(
                    self._session_commit_file(active_sid),
                    self._extract_session_commit_doc(active_sess),
                )
            except (OSError, SecurityBoundaryError):
                pass

    def plan_incremental_sync(self, *, job_id: str, files: list[dict[str, Any]]) -> dict[str, Any]:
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

        with self._lock:
            job = self._find_job_locked(job_id)
            if job.get("status") == "paused":
                raise SecurityBoundaryError(
                    "JOB_PAUSED",
                    "备份任务已暂停，请先恢复任务后再生成增量计划",
                    int(HTTPStatus.CONFLICT),
                )
            norm_nas_target, host_target_root = self.sandbox.ensure_host_dir(job["nasTargetPath"])
            self._ensure_no_target_conflict_locked(
                norm_nas_target, host_target_root, exclude_job_id=job_id
            )
            self._reconcile_interrupted_commit_locked(job, host_target_root)
            base_generation = _safe_int(job.get("manifestGeneration", 0), 0) or 0
            committed: dict[str, dict[str, Any]] = dict(self._manifests.get(job_id) or {})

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
                    )
                    is not None
                ):
                    unchanged_paths.append(rel)
                else:
                    modified_paths.append(rel)

            deleted_paths = sorted(rel for rel in committed if rel not in normalized_manifest)
            upload_paths = added_paths + modified_paths
            tombs_doc = self._normalize_tombstones_doc(self._tombstones.get(job_id))
            self._ensure_no_foreign_path_type_conflict(
                host_target_root,
                upload_paths=upload_paths,
                deleted_set=set(deleted_paths),
                committed_manifest=committed,
                file_tombstones=tombs_doc["files"],
                dir_tombstones=tombs_doc["dirs"],
            )
            total_upload_bytes = sum(normalized_manifest[p]["size"] for p in upload_paths)
            self.sandbox.assert_pool_space_available(total_upload_bytes)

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

                job["addedFiles"] = len(added_paths)
                job["modifiedFiles"] = len(modified_paths)
                job["unchangedFiles"] = len(unchanged_paths)
                job["deletedMarkedFiles"] = len(deleted_paths)
                job["serverConfirmedCompleted"] = False
                if total_upload_bytes == 0:
                    job["percent"] = 100
                    job["status"] = "confirming"
                    job["transferredBytesText"] = "0 B / 0 B"
                    job["lastSyncAt"] = "增量比对完成（无新增字节）· 等待提交确认"
                else:
                    job["percent"] = 0
                    job["status"] = "transferring"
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
                self._remove_session_artifacts_locked(stale_sid)
            if list(self._state.get("pendingStagingCleanup") or []) != prev_pending:
                try:
                    self._persist_locked()
                except (OSError, SecurityBoundaryError):
                    pass

            return {
                "ok": True,
                "sessionId": session_id,
                "uploadPaths": upload_paths,
                "unchangedPaths": unchanged_paths,
                "deletedPaths": deleted_paths,
                "totalUploadBytes": total_upload_bytes,
                "job": self._public_job_view(job),
            }

    def upload_chunk(
        self,
        *,
        job_id: str,
        session_id: str,
        rel_path: Any,
        offset: int,
        chunk_bytes: bytes,
    ) -> dict[str, Any]:
        norm_rel = validate_backup_rel_path(rel_path)
        if len(chunk_bytes) > self.MAX_CHUNK_BYTES:
            raise SecurityBoundaryError(
                "CHUNK_TOO_LARGE",
                "单片上传体积超出上限",
                int(HTTPStatus.BAD_REQUEST),
            )

        with self._lock:
            job = self._find_job_locked(job_id)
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
            if int(sess.get("baseGeneration", 0)) != int(job.get("manifestGeneration", 0)) or (
                job.get("activeSessionId") and job.get("activeSessionId") != session_id
            ):
                prev_pending = list(self._state.get("pendingStagingCleanup") or [])
                self._remove_session_artifacts_locked(session_id)
                if list(self._state.get("pendingStagingCleanup") or []) != prev_pending:
                    try:
                        self._persist_locked()
                    except (OSError, SecurityBoundaryError):
                        pass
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
            if norm_rel not in sess["uploadedOffsets"]:
                raise SecurityBoundaryError(
                    "UNPLANNED_FILE",
                    "禁止上传不在本次增量计划中的文件",
                    int(HTTPStatus.FORBIDDEN),
                )
            expected_meta = sess["targetManifest"][norm_rel]
            current_offset = int(sess["uploadedOffsets"][norm_rel])
            if offset != current_offset:
                raise SecurityBoundaryError(
                    "OFFSET_MISMATCH",
                    f"断点偏移量不匹配，服务端当前偏移量为 {current_offset}",
                    int(HTTPStatus.CONFLICT),
                )
            new_offset = current_offset + len(chunk_bytes)
            expected_size_int = int(expected_meta["size"])
            if new_offset > expected_size_int:
                raise SecurityBoundaryError(
                    "FILE_SIZE_OVERFLOW",
                    "分片累计字节数超出清单声明大小",
                    int(HTTPStatus.BAD_REQUEST),
                )
            self.sandbox.assert_pool_space_available(len(chunk_bytes))

            next_transferred = (
                sum(int(v) for k, v in sess["uploadedOffsets"].items() if k != norm_rel) + new_offset
            )
            total = int(sess["totalBytes"])
            now_ts = float(self.wall_clock())
            last_flushed_bytes, last_flushed_at = self._session_flush_meta.get(session_id, (0, 0.0))
            should_flush_flash = (
                total < 65536
                or last_flushed_bytes == 0
                or new_offset >= expected_size_int
                or next_transferred >= total
                or (next_transferred - last_flushed_bytes) >= self.CHECKPOINT_FLUSH_BYTES
                or (now_ts - last_flushed_at) >= self.CHECKPOINT_FLUSH_SEC
            )

            _, host_target_root = self.sandbox.ensure_host_dir(job["nasTargetPath"])
            staging_dir = self._target_session_staging_dir(host_target_root, session_id, create=True)
            assert staging_dir is not None
            part_key = hashlib.sha256(norm_rel.encode("utf-8")).hexdigest()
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
                    dirty_set = self._session_dirty_parts.get(session_id)
                    if dirty_set is not None:
                        dirty_set.discard(part_file)
                else:
                    self._session_dirty_parts.setdefault(session_id, set()).add(part_file)
            finally:
                os.close(fd)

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
                job["lastSyncAt"] = "分块上传已完成 · 等待服务端完整性校验与落盘确认"
            else:
                job["status"] = "transferring"
                job["lastSyncAt"] = f"正在传输增量分块 ({pct}%)…"

            if should_flush_flash:
                # Sync any other dirty `.part` files in this session FIRST before persisting offsets JSON!
                try:
                    self._fsync_dirty_session_parts_locked(session_id)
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
                    if wpath == root_dir and PCBACKUP_STAGING_DIRNAME in dirnames:
                        dirnames.remove(PCBACKUP_STAGING_DIRNAME)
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
    ) -> None:
        owned_tombstone_files: dict[str, list[int]] = {
            str(entry["path"]): list(entry["stat"])
            for entry in file_tombstones.values()
            if isinstance(entry, dict)
            and isinstance(entry.get("path"), str)
            and isinstance(entry.get("stat"), list)
        }
        tracked_dirs: set[str] = set()
        for prev_rel in (
            list(committed_manifest.keys())
            + list(owned_tombstone_files.keys())
            + list(dir_tombstones.keys())
        ):
            prev_parts = PurePosixPath(prev_rel).parts
            for depth in range(1, len(prev_parts)):
                tracked_dirs.add("/".join(prev_parts[:depth]))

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
                    if wpath == root_dir and dname == PCBACKUP_STAGING_DIRNAME:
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
    def _verify_safe_subpath(root_dir: Path, rel_posix: str) -> Path:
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
            if os.name != "nt" and hasattr(os, "fchmod"):
                os.fchmod(wfd, 0o644)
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
        if part_file is not None:
            try:
                part_file.unlink(missing_ok=True)
            except OSError:
                pass

    def commit_incremental_sync(self, *, job_id: str, session_id: str) -> dict[str, Any]:
        with self._lock:
            job = self._find_job_locked(job_id)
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
            if int(sess.get("baseGeneration", 0)) != int(job.get("manifestGeneration", 0)) or (
                job.get("activeSessionId") and job.get("activeSessionId") != session_id
            ):
                prev_pending = list(self._state.get("pendingStagingCleanup") or [])
                self._remove_session_artifacts_locked(session_id)
                if list(self._state.get("pendingStagingCleanup") or []) != prev_pending:
                    try:
                        self._persist_locked()
                    except (OSError, SecurityBoundaryError):
                        pass
                raise SecurityBoundaryError(
                    "STALE_BACKUP_SESSION",
                    "待提交的备份会话所基于的历史清单版本已过期，拒绝覆盖最新清单",
                    int(HTTPStatus.CONFLICT),
                )
            norm_nas_target, host_target_root = self.sandbox.ensure_host_dir(job["nasTargetPath"])
            self._ensure_no_target_conflict_locked(
                norm_nas_target, host_target_root, exclude_job_id=job_id
            )
            self._reconcile_interrupted_commit_locked(job, host_target_root)
            staging_dir = self._locate_existing_session_staging_dir(host_target_root, session_id)
            self._fsync_dirty_session_parts_locked(session_id)

            # 1a. Re-verify all skipped `unchanged` entries still exist on NAS with verified content & stat identity!
            committed_prev = dict(self._manifests.get(job_id) or {})
            verified_nas_stats: dict[str, list[int]] = {}
            upload_set = set(sess["uploadPaths"])
            for rel, meta in sess["targetManifest"].items():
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
            tombs_doc = self._normalize_tombstones_doc(self._tombstones.get(job_id))
            file_tombs: dict[str, dict[str, Any]] = dict(tombs_doc["files"])
            dir_tombs: dict[str, list[int]] = dict(tombs_doc["dirs"])
            next_gen = int(sess.get("commitGeneration") or (int(job.get("manifestGeneration", 0)) + 1))
            delete_plan: dict[str, dict[str, Any]] = (
                dict(sess["deletePlan"]) if isinstance(sess.get("deletePlan"), dict) else {}
            )
            dir_delete_plan: dict[str, dict[str, Any]] = (
                dict(sess["dirDeletePlan"]) if isinstance(sess.get("dirDeletePlan"), dict) else {}
            )
            archived_deletes: dict[str, dict[str, Any]] = sess.setdefault("archivedDeletes", {})
            archived_dir_deletes: dict[str, list[int]] = sess.setdefault("archivedDirDeletes", {})
            published_files: dict[str, list[int]] = sess.setdefault("publishedFiles", {})

            for del_rel in sess["deletedPaths"]:
                self._preflight_verify_no_symlinks(host_target_root, del_rel)

            if not sess.get("commitStarted"):
                delete_plan = {}
                for del_rel in sorted(
                    sess["deletedPaths"],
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
            for del_rel in sess["deletedPaths"]:
                dplan = delete_plan.get(del_rel)
                if not isinstance(dplan, dict) or dplan.get("noop") or del_rel in archived_deletes:
                    continue
                existing_file = self._locate_existing_regular_file_no_symlink(host_target_root, del_rel)
                if self._lstat_file_triple(existing_file) == dplan.get("sourceStat"):
                    archivable_deleted_set.add(del_rel)

            self._ensure_no_foreign_path_type_conflict(
                host_target_root,
                upload_paths=list(sess["uploadPaths"]),
                deleted_set=archivable_deleted_set,
                committed_manifest=committed_prev,
                file_tombstones=file_tombs,
                dir_tombstones=dir_tombs,
            )
            staged_plan: list[tuple[str, Path | None, int, str, bool]] = []
            for rel in sess["uploadPaths"]:
                expected = sess["targetManifest"][rel]
                expected_size = int(expected["size"])
                expected_sha = str(expected["sha256"])
                part_key = hashlib.sha256(rel.encode("utf-8")).hexdigest()
                part_cand = (staging_dir / f"{part_key}.part") if staging_dir is not None else None
                was_published = bool(
                    sess.get("commitStarted")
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
                if int(sess["uploadedOffsets"].get(rel, -1)) != expected_size:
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

            if not sess.get("commitStarted"):
                dir_delete_plan = {}
                for rel, _, _, _, already_published in staged_plan:
                    if not already_published:
                        d_plan = self._plan_dir_tombstone(host_target_root, rel, next_gen)
                        if d_plan is not None:
                            dir_delete_plan[rel] = d_plan
                commit_doc = {
                    "commitStarted": True,
                    "commitGeneration": next_gen,
                    "deletePlan": delete_plan,
                    "dirDeletePlan": dir_delete_plan,
                    "archivedDeletes": archived_deletes,
                    "archivedDirDeletes": archived_dir_deletes,
                    "publishedFiles": published_files,
                }
                self._write_commit_journal_json(self._session_commit_file(session_id), commit_doc)
                sess["commitStarted"] = True
                sess["commitGeneration"] = next_gen
                sess["deletePlan"] = delete_plan
                sess["dirDeletePlan"] = dir_delete_plan

            # 2. Mark PC-deleted files on NAS as non-overwriting `.del` tombstones FIRST so File -> Dir transitions free parent paths
            working_manifest: dict[str, dict[str, Any]] = dict(committed_prev)
            mutated_on_nas = False
            try:
                for del_rel in sorted(
                    sess["deletedPaths"],
                    key=lambda p: (-len(PurePosixPath(p).parts), p),
                ):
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
                        sess["deletePlan"] = delete_plan
                        self._write_commit_journal_json(
                            self._session_commit_file(session_id),
                            self._extract_session_commit_doc(sess),
                        )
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
                            sess["dirDeletePlan"] = dir_delete_plan
                            self._write_commit_journal_json(
                                self._session_commit_file(session_id),
                                self._extract_session_commit_doc(sess),
                            )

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
                            for child_key in [k for k in file_tombs if k.startswith(prefix)]:
                                file_tombs.pop(child_key, None)
                            for child_dir_key in [k for k in dir_tombs if k.startswith(prefix)]:
                                dir_tombs.pop(child_dir_key, None)
                            dir_tombs[dir_tomb_rel] = dir_tomb_stat
                            archived_dir_deletes[dir_tomb_rel] = dir_tomb_stat
                        dest_file = self._verify_safe_subpath(host_target_root, rel)
                        promoted_same_fs = False
                        if (
                            "_stream_atomic_replace" not in self.__dict__
                            and part_file is not None
                            and expected_size > 0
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
                                try:
                                    os.chmod(part_file, 0o644)
                                except OSError:
                                    pass
                                try:
                                    os.replace(part_file, dest_file)
                                    promoted_same_fs = True
                                except OSError as exc:
                                    if exc.errno != errno.EXDEV:
                                        raise
                                    promoted_same_fs = False
                        if not promoted_same_fs:
                            self._stream_atomic_replace(part_file, dest_file, expected_size, expected_sha)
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
                    partial_tombs = {"files": file_tombs, "dirs": dir_tombs}
                    self._manifests[job_id] = working_manifest
                    self._tombstones[job_id] = partial_tombs
                    commit_doc = self._extract_session_commit_doc(sess)
                    for write_fn, target_path, payload in (
                        (self._write_commit_journal_json, self._session_commit_file(session_id), commit_doc),
                        (self._write_bounded_json, self._tombstones_file(job_id), partial_tombs),
                        (self._write_bounded_json, self._manifest_file(job_id), working_manifest),
                    ):
                        try:
                            write_fn(target_path, payload)
                        except (OSError, SecurityBoundaryError):
                            pass
                raise
            updated_tombs_doc = {"files": file_tombs, "dirs": dir_tombs}
            try:
                self._write_bounded_json(self._tombstones_file(job_id), updated_tombs_doc)
            except (OSError, SecurityBoundaryError):
                self._tombstones[job_id] = updated_tombs_doc
                try:
                    self._write_commit_journal_json(
                        self._session_commit_file(session_id),
                        self._extract_session_commit_doc(sess),
                    )
                except (OSError, SecurityBoundaryError):
                    pass
                raise
            self._tombstones[job_id] = updated_tombs_doc

            # 4. Persist per-job committed manifest, finalize Type B `serverConfirmedCompleted = True`, then clean session/staging parts
            target_manifest: dict[str, dict[str, Any]] = {}
            for rel, meta in sess["targetManifest"].items():
                entry = {"size": int(meta["size"]), "sha256": str(meta["sha256"])}
                if rel in verified_nas_stats:
                    entry["nasStat"] = verified_nas_stats[rel]
                target_manifest[rel] = entry
            try:
                self._write_bounded_json(self._manifest_file(job_id), target_manifest)
            except (OSError, SecurityBoundaryError):
                try:
                    self._write_commit_journal_json(
                        self._session_commit_file(session_id),
                        self._extract_session_commit_doc(sess),
                    )
                except (OSError, SecurityBoundaryError):
                    pass
                raise
            self._manifests[job_id] = target_manifest

            prev_job = dict(job)
            new_generation = int(job.get("manifestGeneration", 0)) + 1
            job["manifestGeneration"] = new_generation
            job["activeSessionId"] = None
            job["lastCommittedSessionId"] = session_id
            job["lastCommittedGeneration"] = new_generation

            total = int(sess["totalBytes"])
            job["percent"] = 100
            job["serverConfirmedCompleted"] = True
            job["status"] = "completed"
            job["transferredBytesText"] = f"{format_bytes_human(total)} / {format_bytes_human(total)}"
            job["lastSyncAt"] = "刚刚完成 · 增量落盘与 SHA-256 校验通过"
            try:
                self._persist_locked()
            except Exception:
                job.clear()
                job.update(prev_job)
                raise
            pending_before = list(self._state.get("pendingStagingCleanup") or [])
            self._remove_session_artifacts_locked(session_id)
            if list(self._state.get("pendingStagingCleanup") or []) != pending_before:
                try:
                    self._persist_locked()
                except (OSError, SecurityBoundaryError):
                    pass
            return {
                "ok": True,
                "manifestGeneration": new_generation,
                "job": self._public_job_view(job),
            }

    def mutate_job(self, *, job_id: str, action: str) -> dict[str, Any]:
        if action not in ("pause", "resume", "delete"):
            raise SecurityBoundaryError("INVALID_ACTION", "不支持的任务操作", int(HTTPStatus.BAD_REQUEST))
        with self._lock:
            job = self._find_job_locked(job_id)
            if action == "delete":
                prev_jobs = list(self._state["jobs"])
                prev_pending = list(self._state.get("pendingStagingCleanup") or [])
                job_sids = [s for s, sdoc in self._sessions.items() if sdoc.get("jobId") == job_id]
                self._state["jobs"] = [j for j in prev_jobs if j["id"] != job_id]
                try:
                    self._persist_locked()
                except Exception:
                    self._state["jobs"] = prev_jobs
                    raise
                deleted_target = str(job.get("nasTargetPath") or "")
                for sid in job_sids:
                    self._remove_session_artifacts_locked(sid, nas_target_path=deleted_target)
                self._manifests.pop(job_id, None)
                self._tombstones.pop(job_id, None)
                if SAFE_STATE_ID_RE.fullmatch(job_id):
                    self._manifest_file(job_id).unlink(missing_ok=True)
                    self._tombstones_file(job_id).unlink(missing_ok=True)
                if list(self._state.get("pendingStagingCleanup") or []) != prev_pending:
                    try:
                        self._persist_locked()
                    except (OSError, SecurityBoundaryError):
                        pass
                return {"ok": True, "deletedJobId": job_id}
            prev_job = dict(job)
            if action == "pause":
                for sid, sdoc in self._sessions.items():
                    if sdoc.get("jobId") == job_id:
                        self._fsync_dirty_session_parts_locked(sid)
                        self._write_bounded_json(self._session_offsets_file(sid), sdoc["uploadedOffsets"])
                        transferred = sum(int(v) for v in sdoc["uploadedOffsets"].values())
                        self._session_flush_meta[sid] = (transferred, float(self.wall_clock()))
                job["status"] = "paused"
                job["lastSyncAt"] = "已暂停 · 保留分片断点"
            else:
                active_sid = job.get("activeSessionId")
                active_sess = self._sessions.get(str(active_sid)) if active_sid else None
                if isinstance(active_sess, dict) and active_sess.get("jobId") == job_id:
                    transferred = sum(int(v) for v in active_sess["uploadedOffsets"].values())
                    total = int(active_sess["totalBytes"])
                    if transferred >= total:
                        job["status"] = "confirming"
                        job["lastSyncAt"] = "已恢复 · 等待服务端完整性校验与落盘确认"
                    else:
                        job["status"] = "transferring"
                        job["lastSyncAt"] = f"已恢复增量传输 ({job.get('percent', 0)}%)…"
                elif job.get("serverConfirmedCompleted"):
                    job["status"] = "completed"
                    job["lastSyncAt"] = "已恢复 · 最近一次增量备份已完成"
                else:
                    job["status"] = "queued"
                    job["lastSyncAt"] = "已恢复 · 等待桌面端提交增量清单"
            try:
                self._persist_locked()
            except Exception:
                job.clear()
                job.update(prev_job)
                raise
            return {"ok": True, "job": self._public_job_view(job)}


class PcBackupHTTPServer(ZeroTrustPluginHTTPServer):
    """Zero-trust HTTP/Unix-socket server for NAS-side pcbackup."""

    MAX_CONCURRENT_CHUNK_DECODES = 2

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
    ) -> None:
        self.backend = backend
        self._chunk_decode_slots = threading.BoundedSemaphore(self.MAX_CONCURRENT_CHUNK_DECODES)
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
        )


PCBACKUP_COMPANION_LOOPBACK_ORIGIN = f"http://{COMPANION_DEFAULT_HOST}:{COMPANION_DEFAULT_PORT}"
PCBACKUP_HTML_CSP = (
    "default-src 'self'; img-src 'self' data:; style-src 'self'; "
    f"script-src 'self'; connect-src 'self' {PCBACKUP_COMPANION_LOOPBACK_ORIGIN}; "
    "base-uri 'none'; form-action 'self'"
)


class PcBackupRequestHandler(ZeroTrustPluginRequestHandler):
    max_json_body_bytes = 12 * 1024 * 1024

    def _content_security_policy(self, content_type: str) -> str:
        if content_type.split(";", 1)[0].strip().lower() == "text/html":
            return PCBACKUP_HTML_CSP
        return DEFAULT_CSP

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

    def handle_api_get(self, base_prefix: str, sub_path: str, query: str) -> None:
        if sub_path == "/api/health":
            self._send_json(HTTPStatus.OK, {"ok": True, "service": "xiaomi-pcbackup"})
            return
        if sub_path == "/api/select-folder":
            # Explicitly forbidden on NAS side (docs/HANDOFF.md line 342)
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {
                    "ok": False,
                    "deviceScope": "nas",
                    "errorCode": "NAS_SELECT_FOLDER_FORBIDDEN",
                    "error": "NAS 服务端禁止提供本机源目录选择接口，请连接本机 127.0.0.1:19303 桌面伴侣桥接",
                },
            )
            return
        if sub_path in ("/api/status", "/api/jobs"):
            if not self._require_auth(mutate=False):
                return
            pool_ready = self.pb_server.backend.sandbox.is_pool_ready()
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "poolReady": pool_ready,
                    "jobs": self.pb_server.backend.list_jobs(),
                    "directories": (
                        self.pb_server.backend.sandbox.list_directories()
                        if pool_ready
                        else []
                    ),
                },
            )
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
        super().handle_api_get(base_prefix, sub_path, query)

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
        if sub_path == "/api/directories/mkdir":
            if not self._require_auth(mutate=True, risk_weight=2):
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
            if not self._require_auth(mutate=True, risk_weight=2):
                return
            body = self._read_json_object(
                max_bytes=8192,
                allowed_keys={"pcName", "sourcePath", "nasTargetPath", "schedule"},
            )
            job = self.pb_server.backend.create_job(
                pc_name=self._opt_str(body, "pcName", default="PC-Client"),
                source_path=self._opt_str(body, "sourcePath"),
                nas_target_path=self._opt_str(body, "nasTargetPath"),
                schedule=self._opt_str(body, "schedule", default="6h"),
            )
            self._send_json(HTTPStatus.OK, {"ok": True, "job": job})
            return
        if sub_path == "/api/jobs/plan":
            if not self._require_auth(mutate=True, risk_weight=2):
                return
            body = self._read_json_object(max_bytes=10 * 1024 * 1024, allowed_keys={"jobId", "files"})
            files = body.get("files")
            if not isinstance(files, list):
                raise SecurityBoundaryError("INVALID_MANIFEST", "files 字段必须为数组", int(HTTPStatus.BAD_REQUEST))
            res = self.pb_server.backend.plan_incremental_sync(
                job_id=self._opt_str(body, "jobId"),
                files=files,
            )
            self._send_json(HTTPStatus.OK, res)
            return
        if sub_path == "/api/jobs/chunk":
            if not self._require_auth(mutate=True, risk_weight=0):
                return
            if not self.pb_server._chunk_decode_slots.acquire(timeout=10.0):
                self._drain_small_request_body()
                raise SecurityBoundaryError(
                    "UPLOAD_QUEUE_BUSY",
                    "大文件分片上传并发已达内存保护上限，请稍后重试",
                    int(HTTPStatus.SERVICE_UNAVAILABLE),
                )
            try:
                body = self._read_json_object(
                    allowed_keys={"jobId", "sessionId", "relPath", "offset", "dataBase64"}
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
                )
            finally:
                self.pb_server._chunk_decode_slots.release()
            self._send_json(HTTPStatus.OK, res)
            return
        if sub_path == "/api/jobs/commit":
            if not self._require_auth(mutate=True, risk_weight=2):
                return
            body = self._read_json_object(max_bytes=4096, allowed_keys={"jobId", "sessionId"})
            res = self.pb_server.backend.commit_incremental_sync(
                job_id=self._opt_str(body, "jobId"),
                session_id=self._opt_str(body, "sessionId"),
            )
            self._send_json(HTTPStatus.OK, res)
            return
        if sub_path == "/api/jobs/action":
            if not self._require_auth(mutate=True, risk_weight=0):
                return
            body = self._read_json_object(max_bytes=4096, allowed_keys={"jobId", "action"})
            job_id_val = self._opt_str(body, "jobId")
            action_val = self._opt_str(body, "action")
            if action_val == "delete":
                self.zt_server.risk_controller.evaluate_and_record(
                    source_fingerprint=self._source_fingerprint(),
                    weight=5,
                    destructive=True,
                )
            else:
                self.zt_server.risk_controller.evaluate_and_record(
                    source_fingerprint=self._source_fingerprint(),
                    weight=3,
                    destructive=False,
                )
            res = self.pb_server.backend.mutate_job(
                job_id=job_id_val,
                action=action_val,
            )
            self._send_json(HTTPStatus.OK, res)
            return
        super().handle_api_post(base_prefix, sub_path)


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

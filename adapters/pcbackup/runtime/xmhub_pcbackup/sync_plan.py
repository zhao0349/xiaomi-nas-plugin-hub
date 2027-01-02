"""Resumable session lookup, incremental sync planning, and idempotent chunked upload."""

from __future__ import annotations

import copy
import errno
import hashlib
import os
import secrets
import stat
from http import HTTPStatus
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from hub.security import SecurityBoundaryError

from .constants import (
    PCBACKUP_STAGING_DIRNAME,
    SAFE_STATE_ID_RE,
    SESSION_MAX_AGE_SEC,
    SHA256_HEX_RE,
    format_bytes_human,
    _safe_int,
    validate_backup_rel_path,
)

if TYPE_CHECKING:
    from .backend import PcBackupBackend


class SyncPlanner:
    """Resumable session lookup, incremental sync planning, and idempotent chunked upload."""

    def __init__(self, backend: PcBackupBackend) -> None:
        self._b = backend

    def get_resumable_session(
        self,
        *,
        job_id: str,
        auth_device_id: str | None = None,
    ) -> dict[str, Any]:
        with self._b._job_lock(job_id):
            expired_cleanup: tuple[str, str | None] | None = None
            with self._b._lock:
                job = self._b._find_job_locked(job_id)
                self._b._verify_job_ownership_locked(job, auth_device_id)
                active_sid = str(job.get("activeSessionId") or "")
                if not active_sid:
                    return {"ok": True, "session": None}
                sess = self._b._sessions.get(active_sid)
                if not isinstance(sess, dict) or sess.get("jobId") != job_id:
                    return {"ok": True, "session": None}
                now_ts = int(self._b.wall_clock())
                created_at = _safe_int(sess.get("createdAt"), now_ts) or now_ts
                if not sess.get("commitStarted") and (now_ts - created_at) > SESSION_MAX_AGE_SEC:
                    job["activeSessionId"] = None
                    self._b._persist_locked()
                    resolved_tp = self._b._detach_session_mem_locked(
                        active_sid, nas_target_path=str(job.get("nasTargetPath") or "")
                    )
                    expired_cleanup = (active_sid, resolved_tp)
                else:
                    nas_target_path = str(job["nasTargetPath"])
            if expired_cleanup is not None:
                self._b._finish_session_artifact_cleanup(expired_cleanup[0], expired_cleanup[1])
                return {"ok": True, "session": None}

            host_target_root: Path | None = None
            if self._b.sandbox.is_pool_ready():
                try:
                    _, host_target_root = self._b.sandbox.ensure_host_dir(nas_target_path)
                except SecurityBoundaryError:
                    host_target_root = None
            if host_target_root is None:
                raise SecurityBoundaryError(
                    "DATA_POOL_NOT_READY",
                    "备份目标暂不可用，请稍后重试",
                    int(HTTPStatus.SERVICE_UNAVAILABLE),
                )
            self._b._reconcile_interrupted_commit(job_id, host_target_root)

            with self._b._lock:
                job = self._b._find_job_locked(job_id)
                self._b._verify_job_ownership_locked(job, auth_device_id)
                sess = self._b._sessions.get(active_sid)
                if (
                    str(job.get("activeSessionId") or "") != active_sid
                    or not isinstance(sess, dict)
                    or sess.get("jobId") != job_id
                ):
                    return {"ok": True, "session": None}
                upload_paths_snap = list(sess.get("uploadPaths") or [])
                uploaded_offsets_snap = dict(sess.get("uploadedOffsets") or {})
                target_manifest_snap = sess.get("targetManifest") or {}

            staging_dir = self._b._locate_existing_session_staging_dir(host_target_root, active_sid)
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

            with self._b._lock:
                job = self._b._find_job_locked(job_id)
                self._b._verify_job_ownership_locked(job, auth_device_id)
                sess = self._b._sessions.get(active_sid)
                if (
                    str(job.get("activeSessionId") or "") != active_sid
                    or not isinstance(sess, dict)
                    or sess.get("jobId") != job_id
                ):
                    return {"ok": True, "session": None}
                if offsets_changed:
                    sess["uploadedOffsets"].update(cleaned_offsets)
                    try:
                        self._b._write_bounded_json(self._b._session_offsets_file(active_sid), sess["uploadedOffsets"])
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

        with self._b._job_lock(job_id):
            with self._b._lock:
                job = self._b._find_job_locked(job_id)
                self._b._verify_job_ownership_locked(job, auth_device_id)
                if job.get("status") == "paused":
                    raise SecurityBoundaryError(
                        "JOB_PAUSED",
                        "备份任务已暂停，请先恢复任务后再生成增量计划",
                        int(HTTPStatus.CONFLICT),
                    )
                nas_target_path = str(job["nasTargetPath"])
                other_targets = [
                    str(other.get("nasTargetPath") or "")
                    for other in self._b._state["jobs"]
                    if other.get("id") != job_id
                ]

            with self._b._heavy_io_sem:
                norm_nas_target, host_target_root = self._b.sandbox.ensure_host_dir(nas_target_path)
                self._b._ensure_no_target_conflict_against(norm_nas_target, host_target_root, other_targets)
                self._b._reconcile_interrupted_commit(job_id, host_target_root)

                with self._b._lock:
                    job = self._b._find_job_locked(job_id)
                    self._b._verify_job_ownership_locked(job, auth_device_id)
                    if job.get("status") == "paused":
                        raise SecurityBoundaryError(
                            "JOB_PAUSED",
                            "备份任务已暂停，请先恢复任务后再生成增量计划",
                            int(HTTPStatus.CONFLICT),
                        )
                    base_generation = _safe_int(job.get("manifestGeneration", 0), 0) or 0
                    committed: dict[str, dict[str, Any]] = self._b._manifests.get(job_id) or {}
                    tombs_doc = self._b._normalize_tombstones_doc(self._b._tombstones.get(job_id))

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
                        and self._b._verify_target_regular_file(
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
                self._b._ensure_no_foreign_path_type_conflict(
                    host_target_root,
                    upload_paths=upload_paths,
                    deleted_set=set(deleted_paths),
                    committed_manifest=committed,
                    file_tombstones=tombs_doc["files"],
                    dir_tombstones=tombs_doc["dirs"],
                )
                total_upload_bytes = sum(normalized_manifest[p]["size"] for p in upload_paths)
                self._b.sandbox.assert_pool_space_available(total_upload_bytes)

            stale_cleanup_targets: list[tuple[str, str | None]] = []
            with self._b._lock:
                job = self._b._find_job_locked(job_id)
                self._b._verify_job_ownership_locked(job, auth_device_id)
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
                self._b._ensure_no_target_conflict_locked(
                    norm_nas_target, host_target_root, exclude_job_id=job_id
                )

                session_id = f"sync-{secrets.token_hex(8)}"
                session_dir_path = host_target_root / PCBACKUP_STAGING_DIRNAME / session_id

                stale_sids = [s for s, sdoc in self._b._sessions.items() if sdoc.get("jobId") == job_id]
                prev_job = copy.deepcopy(job)
                prev_pending = list(self._b._state.get("pendingStagingCleanup") or [])
                prev_pending_targets = dict(self._b._state.get("pendingStagingTargets") or {})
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
                    "createdAt": int(self._b.wall_clock()),
                }
                plan_file = self._b._session_plan_file(session_id)
                offsets_file = self._b._session_offsets_file(session_id)
                popped_stale: dict[str, dict[str, Any]] = {}
                try:
                    self._b._write_bounded_json(plan_file, plan_doc)
                    self._b._write_bounded_json(offsets_file, initial_offsets)
                    for stale_sid in stale_sids:
                        popped = self._b._sessions.pop(stale_sid, None)
                        if popped is not None:
                            popped_stale[stale_sid] = popped
                    self._b._sessions[session_id] = {**plan_doc, "uploadedOffsets": initial_offsets}
                    self._b._session_flush_meta[session_id] = (0, float(self._b.wall_clock()))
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
                    self._b._persist_locked()
                except Exception:
                    job.clear()
                    job.update(prev_job)
                    self._b._sessions.pop(session_id, None)
                    self._b._session_flush_meta.pop(session_id, None)
                    self._b._session_dirty_parts.pop(session_id, None)
                    self._b._sessions.update(popped_stale)
                    self._b._state["pendingStagingCleanup"] = prev_pending
                    self._b._state["pendingStagingTargets"] = prev_pending_targets
                    plan_file.unlink(missing_ok=True)
                    offsets_file.unlink(missing_ok=True)
                    raise

                for stale_sid in stale_sids:
                    stale = popped_stale.get(stale_sid) or {}
                    resolved_tp = self._b._detach_session_mem_locked(
                        stale_sid, nas_target_path=str(stale.get("nasTargetPath") or norm_nas_target)
                    )
                    stale_cleanup_targets.append((stale_sid, resolved_tp))
                if cleaned_run_id:
                    overlay = self._b._live_job_overlay.get(job_id)
                    if isinstance(overlay, dict):
                        overlay["runId"] = cleaned_run_id
                job_view = self._b._public_job_view(job)

            for stale_sid, resolved_tp in stale_cleanup_targets:
                self._b._finish_session_artifact_cleanup(stale_sid, resolved_tp)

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
        if len(chunk_bytes) > self._b.MAX_CHUNK_BYTES:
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

        with self._b._job_lock(job_id):
            stale_cleanup_target: str | None = None
            stale_detected = False
            with self._b._lock:
                job = self._b._find_job_locked(job_id)
                self._b._verify_job_ownership_locked(job, auth_device_id)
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
                sess = self._b._sessions.get(session_id)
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
                    stale_cleanup_target = self._b._detach_session_mem_locked(session_id)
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
                                "job": self._b._public_job_view(job),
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
                        last_flushed_bytes, last_flushed_at = self._b._session_flush_meta.get(session_id, (0, 0.0))
                        dirty_parts_snapshot = sorted(
                            list(self._b._session_dirty_parts.get(session_id) or ()), key=str
                        )

            if stale_detected:
                self._b._finish_session_artifact_cleanup(session_id, stale_cleanup_target)
                raise SecurityBoundaryError(
                    "STALE_BACKUP_SESSION",
                    "当前增量备份会话所基于的历史清单版本已过期，请重新生成增量清单",
                    int(HTTPStatus.CONFLICT),
                )

            _, host_target_root = self._b.sandbox.ensure_host_dir(nas_target_path)
            part_key = hashlib.sha256(norm_rel.encode("utf-8")).hexdigest()

            if is_idempotent_replay:
                staging_existing = self._b._locate_existing_session_staging_dir(host_target_root, session_id)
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
                with self._b._lock:
                    job = self._b._find_job_locked(job_id)
                    self._b._verify_job_ownership_locked(job, auth_device_id)
                    return {
                        "ok": True,
                        "relPath": norm_rel,
                        "nextOffset": current_offset,
                        "idempotentReplay": True,
                        "job": self._b._public_job_view(job),
                    }

            self._b.sandbox.assert_pool_space_available(len(chunk_bytes))

            next_transferred = other_offsets_sum + new_offset
            now_ts = float(self._b.wall_clock())
            should_flush_flash = (
                total < 65536
                or last_flushed_bytes == 0
                or new_offset >= expected_size_int
                or next_transferred >= total
                or (next_transferred - last_flushed_bytes) >= self._b.CHECKPOINT_FLUSH_BYTES
                or (now_ts - last_flushed_at) >= self._b.CHECKPOINT_FLUSH_SEC
            )

            staging_dir = self._b._target_session_staging_dir(host_target_root, session_id, create=True)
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
                    synced_other_parts = self._b._fsync_part_paths(other_dirty)

            with self._b._lock:
                job = self._b._find_job_locked(job_id)
                self._b._verify_job_ownership_locked(job, auth_device_id)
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
                sess = self._b._sessions.get(session_id)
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
                    self._b._discard_dirty_parts_locked(session_id, [*synced_other_parts, part_file])
                else:
                    self._b._session_dirty_parts.setdefault(session_id, set()).add(part_file)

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
                        self._b._write_bounded_json(self._b._session_offsets_file(session_id), sess["uploadedOffsets"])
                    except Exception:
                        job.clear()
                        job.update(prev_job)
                        sess["uploadedOffsets"][norm_rel] = current_offset
                        raise
                    try:
                        self._b._persist_locked()
                    except Exception:
                        job.clear()
                        job.update(prev_job)
                        sess["uploadedOffsets"][norm_rel] = current_offset
                        try:
                            self._b._write_bounded_json(self._b._session_offsets_file(session_id), sess["uploadedOffsets"])
                        except (OSError, SecurityBoundaryError):
                            pass
                        raise
                    self._b._session_flush_meta[session_id] = (transferred, now_ts)
                return {
                    "ok": True,
                    "relPath": norm_rel,
                    "nextOffset": new_offset,
                    "idempotentReplay": False,
                    "job": self._b._public_job_view(job),
                }

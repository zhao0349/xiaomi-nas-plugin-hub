"""Atomic incremental sync commit pipeline and manifest delta/snapshot persistence."""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import secrets
import stat
from http import HTTPStatus
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from hub.security import SecurityBoundaryError

from .constants import (
    _pcb_log,
    _safe_int,
    format_bytes_human,
    normalize_retention_policy,
)

if TYPE_CHECKING:
    from .backend import PcBackupBackend


class SyncCommitter:
    """Atomic incremental sync commit pipeline and manifest delta/snapshot persistence."""

    def __init__(self, backend: PcBackupBackend) -> None:
        self._b = backend

    def commit_incremental_sync(
        self,
        *,
        job_id: str,
        session_id: str,
        exclude_rel_paths: list[str] | None = None,
        auth_device_id: str | None = None,
    ) -> dict[str, Any]:
        has_excludes_arg, normalized_excludes = self._b._normalize_exclude_rel_paths(exclude_rel_paths)
        with self._b._job_lock(job_id):
            stale_cleanup_target: str | None = None
            stale_detected = False
            with self._b._lock:
                job = self._b._find_job_locked(job_id)
                self._b._verify_job_ownership_locked(job, auth_device_id)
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
                        "job": self._b._public_job_view(job),
                    }
                if job.get("status") == "paused":
                    raise SecurityBoundaryError(
                        "JOB_PAUSED",
                        "备份任务已暂停，请先恢复任务后再提交增量同步",
                        int(HTTPStatus.CONFLICT),
                    )
                sess = self._b._sessions.get(session_id)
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
                    stale_cleanup_target = self._b._detach_session_mem_locked(session_id)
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
                        for other in self._b._state["jobs"]
                        if other.get("id") != job_id
                    ]

            if stale_detected:
                self._b._finish_session_artifact_cleanup(session_id, stale_cleanup_target)
                raise SecurityBoundaryError(
                    "STALE_BACKUP_SESSION",
                    "待提交的备份会话所基于的历史清单版本已过期，拒绝覆盖最新清单",
                    int(HTTPStatus.CONFLICT),
                )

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
                            "备份任务已暂停，请先恢复任务后再提交增量同步",
                            int(HTTPStatus.CONFLICT),
                        )
                    sess_live = self._b._sessions.get(session_id)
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
                    committed_prev = self._b._manifests.get(job_id) or {}
                    tombs_doc = self._b._normalize_tombstones_doc(self._b._tombstones.get(job_id))
                    retention_policy = normalize_retention_policy(job.get("retentionPolicy"))
                    versioning_active = retention_policy["mode"] != "off"
                    dirty_parts_snapshot = sorted(
                        list(self._b._session_dirty_parts.get(session_id) or ()), key=str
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

                owner_ids = self._b.sandbox.data_owner_ids() if os.name == "posix" and os.geteuid() == 0 else None
                staging_dir = self._b._locate_existing_session_staging_dir(host_target_root, session_id)
                if (
                    staging_dir is None
                    and not sess_work.get("commitStarted")
                    and any(int(effective_target_manifest[rel]["size"]) == 0 for rel in effective_upload_paths)
                ):
                    staging_dir = self._b._target_session_staging_dir(host_target_root, session_id)
                if dirty_parts_snapshot:
                    synced_dirty = self._b._fsync_part_paths(dirty_parts_snapshot)
                    with self._b._lock:
                        self._b._discard_dirty_parts_locked(session_id, synced_dirty)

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
                    cur_stat = self._b._verify_target_regular_file(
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

                for del_rel in sess_work["deletedPaths"]:
                    self._b._preflight_verify_no_symlinks(host_target_root, del_rel)

                if not sess_work.get("commitStarted"):
                    delete_plan = {}
                    for del_rel in sorted(
                        sess_work["deletedPaths"],
                        key=lambda p: (-len(PurePosixPath(p).parts), p),
                    ):
                        src_meta = committed_prev.get(del_rel)
                        existing_file = self._b._locate_existing_regular_file_no_symlink(host_target_root, del_rel)
                        src_size = _safe_int(src_meta.get("size"), None) if isinstance(src_meta, dict) else None
                        src_sha = src_meta.get("sha256") if isinstance(src_meta, dict) else None
                        if existing_file is None or src_size is None or not isinstance(src_sha, str) or not src_sha:
                            delete_plan[del_rel] = {"noop": True}
                            continue
                        verified_src = self._b._verify_target_regular_file(
                            host_target_root,
                            del_rel,
                            src_size,
                            src_sha,
                            src_meta.get("nasStat"),
                        )
                        src_triple = self._b._lstat_file_triple(existing_file)
                        if verified_src is None or src_triple is None:
                            delete_plan[del_rel] = {"noop": True}
                            continue
                        prev_entry = file_tombs.get(del_rel)
                        prev_owned_rel = str(prev_entry["path"]) if isinstance(prev_entry, dict) else ""
                        prev_owned_stat = prev_entry.get("stat") if isinstance(prev_entry, dict) else None
                        default_name = self._b._bounded_tombstone_name(existing_file.name, ".del")
                        default_cand = existing_file.with_name(default_name)
                        default_rel = default_cand.relative_to(host_target_root).as_posix()
                        if default_cand.is_symlink():
                            del_target = existing_file.with_name(
                                self._b._bounded_tombstone_name(
                                    existing_file.name, f".{next_gen}.{secrets.token_hex(4)}.del"
                                )
                            )
                            while del_target.exists() or del_target.is_symlink():
                                del_target = existing_file.with_name(
                                    self._b._bounded_tombstone_name(
                                        existing_file.name, f".{next_gen}.{secrets.token_hex(4)}.del"
                                    )
                                )
                        elif not default_cand.exists() or (
                            prev_owned_rel == default_rel
                            and self._b._lstat_matches_file_tombstone(default_cand, prev_owned_stat)
                        ):
                            del_target = default_cand
                        else:
                            del_target = existing_file.with_name(
                                self._b._bounded_tombstone_name(
                                    existing_file.name, f".{next_gen}.{secrets.token_hex(4)}.del"
                                )
                            )
                            while del_target.exists() or del_target.is_symlink():
                                del_target = existing_file.with_name(
                                    self._b._bounded_tombstone_name(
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
                for del_rel in sess_work["deletedPaths"]:
                    dplan = delete_plan.get(del_rel)
                    if not isinstance(dplan, dict) or dplan.get("noop") or del_rel in archived_deletes:
                        continue
                    existing_file = self._b._locate_existing_regular_file_no_symlink(host_target_root, del_rel)
                    if self._b._lstat_file_triple(existing_file) == dplan.get("sourceStat"):
                        archivable_deleted_set.add(del_rel)

                self._b._ensure_no_foreign_path_type_conflict(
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
                        already_stat = self._b._verify_target_regular_file(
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
                    self._b._preflight_verify_no_symlinks(host_target_root, rel)
                    if expected_size == 0:
                        if part_cand is not None:
                            self._b._write_zero_byte_part_file(part_cand)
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
                        actual_sha = self._b._stream_verify_part_file(part_file, expected_size)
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
                            d_plan = self._b._plan_dir_tombstone(host_target_root, rel, next_gen)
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
                    with self._b._lock:
                        job = self._b._find_job_locked(job_id)
                        self._b._verify_job_ownership_locked(job, auth_device_id)
                        if job.get("status") == "paused":
                            raise SecurityBoundaryError(
                                "JOB_PAUSED",
                                "备份任务已暂停，请先恢复任务后再提交增量同步",
                                int(HTTPStatus.CONFLICT),
                            )
                        sess_live = self._b._sessions.get(session_id)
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
                        self._b._write_commit_journal_json(self._b._session_commit_file(session_id), commit_doc)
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
                    doc = self._b._extract_session_commit_doc(sess_work)
                    with self._b._lock:
                        live = self._b._sessions.get(session_id)
                        if isinstance(live, dict) and live.get("jobId") == job_id:
                            for ck, cv in doc.items():
                                live[ck] = cv
                    self._b._write_commit_journal_json(self._b._session_commit_file(session_id), doc)

                # Use the established NAS account/group policy only for freshly
                # written files; do not recursively chown users' existing trees.
                # 2. Mark PC-deleted files on NAS as non-overwriting `.del` tombstones FIRST so File -> Dir transitions free parent paths
                working_manifest: dict[str, dict[str, Any]] | None = None
                mutated_on_nas = False
                try:
                    for del_rel in sorted(
                        sess_work["deletedPaths"],
                        key=lambda p: (-len(PurePosixPath(p).parts), p),
                    ):
                        if working_manifest is None:
                            working_manifest = dict(committed_prev)
                        dplan = delete_plan.get(del_rel)
                        if not isinstance(dplan, dict) or dplan.get("noop") or del_rel in archived_deletes:
                            working_manifest.pop(del_rel, None)
                            continue
                        existing_file = self._b._locate_existing_regular_file_no_symlink(host_target_root, del_rel)
                        if existing_file is None:
                            working_manifest.pop(del_rel, None)
                            continue
                        if self._b._lstat_file_triple(existing_file) != dplan.get("sourceStat"):
                            continue
                        target_rel = str(dplan["targetRel"])
                        prev_owned_rel = str(dplan.get("prevOwnedRel") or "")
                        prev_owned_stat = dplan.get("prevOwnedStat")
                        del_target = self._b._verify_safe_subpath(host_target_root, target_rel)
                        if (del_target.exists() or del_target.is_symlink()) and not (
                            prev_owned_rel == target_rel
                            and self._b._lstat_matches_file_tombstone(del_target, prev_owned_stat)
                        ):
                            del_target = existing_file.with_name(
                                self._b._bounded_tombstone_name(
                                    existing_file.name, f".{next_gen}.{secrets.token_hex(4)}.del"
                                )
                            )
                            while del_target.exists() or del_target.is_symlink():
                                del_target = existing_file.with_name(
                                    self._b._bounded_tombstone_name(
                                        existing_file.name, f".{next_gen}.{secrets.token_hex(4)}.del"
                                    )
                                )
                            dplan["targetRel"] = del_target.relative_to(host_target_root).as_posix()
                            delete_plan[del_rel] = dplan
                            sess_work["deletePlan"] = delete_plan
                            _sync_live_commit_journal()
                        if versioning_active and not self._b._version_blob_exists(
                            host_target_root, archived_versions.get(del_rel)
                        ):
                            ver_rec = self._b._archive_file_revision_locked(
                                host_target_root,
                                existing_file,
                                rel_path=del_rel,
                                generation=max(0, next_gen - 1),
                                reason="deleted",
                                expected_sha=str(dplan.get("sourceSha256") or "") or None,
                                owner_ids=owner_ids,
                                seq=self._b._next_version_seq_locked(job_id, del_rel, archived_versions),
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
                            old_owned = self._b._locate_existing_regular_file_no_symlink(
                                host_target_root, prev_owned_rel
                            )
                            if old_owned is not None and self._b._lstat_matches_file_tombstone(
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

                            archived_dir = self._b._tombstone_directory_for_file_transition(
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
                            dest_file = self._b._verify_safe_subpath(host_target_root, rel, owner_ids)
                            if versioning_active and not self._b._version_blob_exists(
                                host_target_root, archived_versions.get(rel)
                            ):
                                prev_existing = self._b._locate_existing_regular_file_no_symlink(host_target_root, rel)
                                if prev_existing is not None:
                                    prev_sha = self._b._verified_existing_file_sha(
                                        host_target_root, rel, committed_prev.get(rel)
                                    )
                                    ver_rec = self._b._archive_file_revision_locked(
                                        host_target_root,
                                        prev_existing,
                                        rel_path=rel,
                                        generation=max(0, next_gen - 1),
                                        reason="modified",
                                        expected_sha=prev_sha,
                                        owner_ids=owner_ids,
                                        seq=self._b._next_version_seq_locked(job_id, rel, archived_versions),
                                    )
                                    if ver_rec is not None:
                                        archived_versions[rel] = ver_rec
                                        sess_work["archivedVersions"] = archived_versions
                                        _sync_live_commit_journal()
                            promoted_same_fs = False
                            if (
                                "_stream_atomic_replace" not in self._b.__dict__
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
                                self._b._stream_atomic_replace(part_file, dest_file, expected_size, expected_sha, **copy_options)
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
                            stale_del = self._b._locate_existing_regular_file_no_symlink(
                                host_target_root, str(owned_tomb_entry["path"])
                            )
                            if stale_del is not None and self._b._lstat_matches_file_tombstone(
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
                            self._b._write_bounded_json(self._b._tombstones_file(job_id), partial_tombs)
                            self._b._tombstones[job_id] = partial_tombs
                        except (OSError, SecurityBoundaryError):
                            pass
                        try:
                            self._b._write_manifest_snapshot_locked(job_id, working_manifest)
                            self._b._manifests[job_id] = working_manifest
                        except (OSError, SecurityBoundaryError):
                            pass
                    raise

                updated_tombs_doc = {"files": file_tombs, "dirs": dir_tombs}
                try:
                    if updated_tombs_doc != tombs_doc:
                        self._b._write_bounded_json(self._b._tombstones_file(job_id), updated_tombs_doc)
                        self._b._tombstones[job_id] = updated_tombs_doc
                    self._b._persist_commit_manifest(
                        job_id, committed_prev, effective_target_manifest, verified_nas_stats,
                        upload_set, batch=sess_work.get("mode", "full") == "batch",
                    )
                    # 4b. Merge newly archived revisions, apply retention pruning, and persist versions index
                    if archived_versions or versioning_active:
                        self._b._merge_archived_versions_locked(job_id, archived_versions)
                        if versioning_active:
                            self._b._prune_versions_locked(
                                {"id": job_id, "retentionPolicy": retention_policy},
                                host_target_root,
                            )
                        self._b._persist_versions_index_locked(job_id, host_target_root, owner_ids=owner_ids)
                except (OSError, SecurityBoundaryError):
                    try:
                        _sync_live_commit_journal()
                    except (OSError, SecurityBoundaryError):
                        pass
                    raise

            with self._b._lock:
                job = self._b._find_job_locked(job_id)
                self._b._verify_job_ownership_locked(job, auth_device_id)
                if int(job.get("manifestGeneration", 0)) != base_generation or (
                    job.get("activeSessionId") and job.get("activeSessionId") != session_id
                ):
                    raise SecurityBoundaryError(
                        "STALE_BACKUP_SESSION",
                        "待提交的备份会话所基于的历史清单版本已过期，拒绝覆盖最新清单",
                        int(HTTPStatus.CONFLICT),
                    )
                prev_job = dict(job)
                ver_bytes, ver_count = self._b._compute_versions_totals(self._b._versions.get(job_id) or {})
                job["versionArchiveBytes"] = ver_bytes
                job["versionArchiveCount"] = ver_count
                new_generation = int(job.get("manifestGeneration", 0)) + 1
                job["manifestGeneration"] = new_generation
                job["activeSessionId"] = None
                job["lastCommittedSessionId"] = session_id
                job["lastCommittedGeneration"] = new_generation
                effective_run_id = self._b._live_job_overlay.get(job_id, {}).get("runId") or job.get("runId")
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
                    self._b._persist_locked()
                except Exception:
                    job.clear()
                    job.update(prev_job)
                    raise
                self._b._live_job_overlay.pop(job_id, None)
                resolved_tp = self._b._detach_session_mem_locked(session_id)
                job_view = self._b._public_job_view(job)

            self._b._finish_session_artifact_cleanup(session_id, resolved_tp)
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
                for child in committed_prev:
                    idx = child.find("/")
                    while idx != -1:
                        if child[:idx] in upload_set:
                            delta_remove.append(child)
                            break
                        idx = child.find("/", idx + 1)
            delta_set: dict[str, dict[str, Any]] = {}
            for rel, meta in effective_target_manifest.items():
                entry = {"size": int(meta["size"]), "sha256": str(meta["sha256"])}
                if rel in verified_nas_stats:
                    entry["nasStat"] = verified_nas_stats[rel]
                if committed_prev.get(rel) != entry:
                    delta_set[rel] = entry
            if delta_set or delta_remove:
                projected_count, projected_manifest_bytes = self._b._project_manifest_encoded_meta_locked(
                    job_id, committed_prev, delta_set, delta_remove
                )
                if projected_manifest_bytes > self._b.MAX_STATE_JSON_BYTES:
                    raise SecurityBoundaryError(
                        "MANIFEST_TOO_LARGE",
                        "备份元数据序列化体积超出安全持久化上限",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                delta_record: dict[str, Any] = {
                    "v": 1,
                    "baseSha256": self._b._manifest_base_hash_locked(job_id),
                }
                if delta_set:
                    delta_record["set"] = delta_set
                if delta_remove:
                    delta_record["remove"] = delta_remove
                encoded_delta = (
                    json.dumps(delta_record, ensure_ascii=False, separators=(",", ":")) + "\n"
                ).encode("utf-8")
                cur_delta_bytes = self._b._manifest_delta_bytes.get(job_id, 0)
                cur_delta_entries = self._b._manifest_delta_entries.get(job_id, 0)
                added_entries = len(delta_set) + len(delta_remove)
                should_compact = (
                    (cur_delta_bytes + len(encoded_delta)) > self._b.MANIFEST_DELTA_MAX_BYTES
                    or (cur_delta_entries + added_entries) > self._b.MANIFEST_DELTA_MAX_ENTRIES
                )
                if should_compact:
                    target_manifest = dict(committed_prev)
                    for rem in delta_remove:
                        target_manifest.pop(rem, None)
                    target_manifest.update(delta_set)
                    self._b._write_manifest_snapshot_locked(job_id, target_manifest)
                    self._b._manifests[job_id] = target_manifest
                    self._b._manifest_encoded_meta[job_id] = (projected_count, projected_manifest_bytes)
                else:
                    new_delta_size = self._b._append_manifest_delta_bytes(
                        self._b._manifest_delta_file(job_id), encoded_delta, cur_delta_bytes
                    )
                    live_manifest = self._b._manifests.setdefault(job_id, {})
                    for rem in delta_remove:
                        live_manifest.pop(rem, None)
                    live_manifest.update(delta_set)
                    self._b._manifest_encoded_meta[job_id] = (projected_count, projected_manifest_bytes)
                    self._b._manifest_delta_bytes[job_id] = new_delta_size
                    self._b._manifest_delta_entries[job_id] = cur_delta_entries + added_entries
        else:
            target_manifest: dict[str, dict[str, Any]] = {}
            for rel, meta in effective_target_manifest.items():
                entry = {"size": int(meta["size"]), "sha256": str(meta["sha256"])}
                if rel in verified_nas_stats:
                    entry["nasStat"] = verified_nas_stats[rel]
                target_manifest[rel] = entry
            self._b._write_manifest_snapshot_locked(job_id, target_manifest)
            self._b._manifests[job_id] = target_manifest

"""Backup job creation, target conflict validation, ownership verification, state reporting, and mutations."""

from __future__ import annotations

import copy
import hashlib
import logging
import os
import secrets
import stat
import time
from http import HTTPStatus
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from hub.security import SecurityBoundaryError

from .constants import (
    SAFE_STATE_ID_RE,
    SCHEDULE_LABELS,
    _pcb_log,
    VALID_JOB_PHASES,
    _safe_int,
    validate_retention_policy,
)

if TYPE_CHECKING:
    from .backend import PcBackupBackend


class JobManager:
    """Backup job creation, target conflict validation, ownership verification, state reporting, and mutations."""

    def __init__(self, backend: PcBackupBackend) -> None:
        self._b = backend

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

        with self._b._lock:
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
                devices = self._b._state.get("devices") or {}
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

            self._b.sandbox.ensure_pool_ready()
            norm_nas_target, host_target_root = self._b.sandbox.normalize_logical_and_host_path(nas_target_path)
            self._b._ensure_no_target_conflict_locked(norm_nas_target, host_target_root)
            rel_target_segs = host_target_root.relative_to(self._b.sandbox.data_root).parts
            probe_dir = self._b.sandbox.data_root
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
                norm_nas_target, host_target_root = self._b.sandbox.ensure_host_dir(nas_target_path)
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
            self._b._manifests[job_id] = {}
            self._b._tombstones[job_id] = {}
            self._b._versions[job_id] = {}
            self._b._state["jobs"].insert(0, job)
            try:
                self._b._persist_locked()
            except Exception:
                self._b._state["jobs"] = [j for j in self._b._state["jobs"] if j["id"] != job_id]
                self._b._manifests.pop(job_id, None)
                self._b._tombstones.pop(job_id, None)
                self._b._versions.pop(job_id, None)
                _rollback_target_dirs()
                raise
            return self._b._public_job_view(job)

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
            overlaps = self._b._paths_overlap(norm_nas_target, other_target)
            if not overlaps:
                try:
                    _, other_host = self._b.sandbox.normalize_logical_and_host_path(other_target)
                    overlaps = self._b._host_paths_overlap(host_target_root, other_host)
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
            for other in self._b._state["jobs"]
            if exclude_job_id is None or other.get("id") != exclude_job_id
        ]
        self._b._ensure_no_target_conflict_against(norm_nas_target, host_target_root, other_targets)

    @staticmethod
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
        job = next((j for j in self._b._state["jobs"] if j["id"] == job_id), None)
        if job is None:
            raise SecurityBoundaryError(
                "JOB_NOT_FOUND",
                "找不到指定的 PC 备份任务",
                int(HTTPStatus.NOT_FOUND),
            )
        return job

    def _verify_job_ownership_locked(self, job: dict[str, Any], auth_device_id: str | None) -> None:
        if auth_device_id is None:
            return
        dev = (self._b._state.get("devices") or {}).get(auth_device_id)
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
        with self._b._job_lock(job_id):
            with self._b._lock:
                job = self._b._find_job_locked(job_id)
                self._b._verify_job_ownership_locked(job, auth_device_id)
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
                    overlay = self._b._live_job_overlay.get(job_id)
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
                        return {"ok": True, "job": self._b._public_job_view(job), "ignored": True}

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
                            "updatedAt": int(self._b.wall_clock()),
                        }
                elif not nas_paused and eff_phase not in (
                    "completed",
                    "completed_with_warnings",
                    "failed",
                    "paused",
                ):
                    overlay = self._b._live_job_overlay.get(job_id)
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
                            "updatedAt": int(self._b.wall_clock()),
                        }

            if not nas_paused and eff_phase in ("completed", "completed_with_warnings", "failed"):
                try:
                    self._b._compact_manifest_locked(job_id)
                except (OSError, SecurityBoundaryError):
                    if eff_phase != "failed":
                        raise

            failed_session_cleanup: tuple[str, str | None] | None = None
            with self._b._lock:
                detach_sid: str | None = None
                if not nas_paused and eff_phase == "failed":
                    active_sid = str(job.get("activeSessionId") or "")
                    if active_sid:
                        sess = self._b._sessions.get(active_sid)
                        if (
                            isinstance(sess, dict)
                            and sess.get("jobId") == job_id
                            and not sess.get("commitStarted")
                        ):
                            updates["activeSessionId"] = None
                            detach_sid = active_sid
                if boundary_persist:
                    job.update(updates)
                    self._b._live_job_overlay.pop(job_id, None)
                    try:
                        self._b._persist_locked()
                    except Exception:
                        job.clear()
                        job.update(prev_job)
                        raise
                    if detach_sid is not None:
                        resolved_tp = self._b._detach_session_mem_locked(
                            detach_sid, nas_target_path=str(job.get("nasTargetPath") or "")
                        )
                        failed_session_cleanup = (detach_sid, resolved_tp)
                else:
                    overlay = self._b._live_job_overlay.setdefault(job_id, {})
                    overlay.update(updates)
                if eff_phase in ("completed_with_warnings", "failed"):
                    _pcb_log(
                        logging.ERROR if eff_phase == "failed" else logging.WARNING,
                        "pcbackup_job_terminal",
                        job_id=job_id,
                        status=eff_phase,
                        persist=True,
                    )
                result = {"ok": True, "job": self._b._public_job_view(job)}
            if failed_session_cleanup is not None:
                self._b._finish_session_artifact_cleanup(
                    failed_session_cleanup[0], failed_session_cleanup[1]
                )
            return result

    def mutate_job(self, *, job_id: str, action: str) -> dict[str, Any]:
        if action not in ("pause", "resume", "delete", "trigger", "full_verify"):
            raise SecurityBoundaryError("INVALID_ACTION", "不支持的任务操作", int(HTTPStatus.BAD_REQUEST))
        if action == "delete":
            with self._b._job_lock(job_id):
                with self._b._lock:
                    job = self._b._find_job_locked(job_id)
                    nas_target_path = str(job.get("nasTargetPath") or "")
                intent_path = (
                    self._b._restore_intent_file(job_id)
                    if SAFE_STATE_ID_RE.fullmatch(job_id)
                    else None
                )
                if intent_path is not None and intent_path.is_file() and not intent_path.is_symlink():
                    self._b.sandbox.ensure_pool_ready()
                    _, host_target_root = self._b.sandbox.normalize_logical_and_host_path(nas_target_path)
                    if host_target_root.exists() and not host_target_root.is_symlink() and host_target_root.is_dir():
                        self._b._reconcile_pending_restore(job_id, host_target_root)
                detached_sids: list[tuple[str, str | None]] = []
                with self._b._lock:
                    job = self._b._find_job_locked(job_id)
                    prev_jobs = list(self._b._state["jobs"])
                    job_sids = [s for s, sdoc in self._b._sessions.items() if sdoc.get("jobId") == job_id]
                    self._b._state["jobs"] = [j for j in prev_jobs if j["id"] != job_id]
                    self._b._live_job_overlay.pop(job_id, None)
                    try:
                        self._b._persist_locked()
                    except Exception:
                        self._b._state["jobs"] = prev_jobs
                        raise
                    deleted_target = str(job.get("nasTargetPath") or "")
                    for sid in job_sids:
                        resolved_tp = self._b._detach_session_mem_locked(sid, nas_target_path=deleted_target)
                        detached_sids.append((sid, resolved_tp))
                    self._b._manifests.pop(job_id, None)
                    self._b._manifest_base_hash.pop(job_id, None)
                    self._b._manifest_encoded_meta.pop(job_id, None)
                    self._b._tombstones.pop(job_id, None)
                    self._b._versions.pop(job_id, None)
                with self._b._transfer_guard_lock:
                    self._b._last_transfer_activity_by_job.pop(job_id, None)
                for sid, resolved_tp in detached_sids:
                    self._b._finish_session_artifact_cleanup(sid, resolved_tp, remove_empty_parent=False)
                if SAFE_STATE_ID_RE.fullmatch(job_id):
                    self._b._manifest_file(job_id).unlink(missing_ok=True)
                    self._b._tombstones_file(job_id).unlink(missing_ok=True)
                    self._b._unlink_manifest_delta_locked(job_id)
                return {"ok": True, "deletedJobId": job_id}

        if action == "pause":
            with self._b._job_lock(job_id):
                with self._b._lock:
                    self._b._find_job_locked(job_id)
                    job_dirty_sessions: list[tuple[str, list[Path]]] = [
                        (sid, sorted(list(self._b._session_dirty_parts.get(sid) or ()), key=str))
                        for sid, sdoc in self._b._sessions.items()
                        if sdoc.get("jobId") == job_id
                    ]
                synced_by_sid: list[tuple[str, list[Path]]] = []
                for sid, dirty_parts in job_dirty_sessions:
                    if dirty_parts:
                        synced_by_sid.append((sid, self._b._fsync_part_paths(dirty_parts)))
                with self._b._lock:
                    job = self._b._find_job_locked(job_id)
                    prev_job = copy.deepcopy(job)
                    for sid, synced_parts in synced_by_sid:
                        self._b._discard_dirty_parts_locked(sid, synced_parts)
                    for sid, sdoc in self._b._sessions.items():
                        if sdoc.get("jobId") == job_id:
                            self._b._write_bounded_json(self._b._session_offsets_file(sid), sdoc["uploadedOffsets"])
                            transferred = sum(int(v) for v in sdoc["uploadedOffsets"].values())
                            self._b._session_flush_meta[sid] = (transferred, float(self._b.wall_clock()))
                    job["status"] = "paused"
                    job["phase"] = "paused"
                    job["lastSyncAt"] = "已在 NAS 端暂停 · 保留分片断点"
                    self._b._live_job_overlay.pop(job_id, None)
                    try:
                        self._b._persist_locked()
                    except Exception:
                        job.clear()
                        job.update(prev_job)
                        raise
                    return {"ok": True, "job": self._b._public_job_view(job)}

        with self._b._job_lock(job_id), self._b._lock:
            job = self._b._find_job_locked(job_id)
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
                    dev = (self._b._state.get("devices") or {}).get(did)
                    if not isinstance(dev, dict) or dev.get("revoked"):
                        raise SecurityBoundaryError(
                            "DEVICE_REVOKED",
                            "关联电脑授权已被吊销，请重新配对后操作",
                            int(HTTPStatus.CONFLICT),
                        )
                job["pendingCommand"] = {
                    "id": f"cmd-{secrets.token_hex(6)}",
                    "type": action,
                    "requestedAt": int(self._b.wall_clock()),
                    "status": "dispatched",
                }
                job["lastSyncAt"] = (
                    "已下发完整校验扫描指令 · 等待桌面伴侣确认"
                    if action == "full_verify"
                    else "已下发立即备份指令 · 等待桌面伴侣确认"
                )
            else:
                active_sid = job.get("activeSessionId")
                active_sess = self._b._sessions.get(str(active_sid)) if active_sid else None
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
                self._b._live_job_overlay.pop(job_id, None)
            try:
                self._b._persist_locked()
            except Exception:
                job.clear()
                job.update(prev_job)
                raise
            return {"ok": True, "job": self._b._public_job_view(job)}

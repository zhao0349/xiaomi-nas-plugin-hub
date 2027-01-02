"""Task lifecycle CRUD (create, update, mutate) mixin."""

from __future__ import annotations

from pathlib import Path

import copy
import secrets
from http import HTTPStatus
from typing import Any

from shared.plugin_runtime.errors import SecurityBoundaryError
from .policy import (
    SCHEDULE_INTERVAL_SECONDS,
    VALID_DIRECTIONS,
    VALID_SCHEDULES,
    _normalize_conflict_policy,
    _normalize_rate_limit_kbps,
    _normalize_task_filters,
    normalize_cloud_remote_path,
)


class CloudSyncTaskMixin:
    """Task creation, in-place updates, and state mutations."""

    @staticmethod
    def _validate_expected_identity_args(
        expected_account_id: str | None,
        expected_session_epoch: int | None,
        *,
        require: bool = False,
    ) -> tuple[str | None, int | None]:
        cleaned_acct: str | None = None
        if expected_account_id is None:
            if require:
                raise SecurityBoundaryError(
                    "MISSING_EXPECTED_ACCOUNT",
                    "请求必须携带目标云盘账号标识 expectedAccountId",
                    int(HTTPStatus.BAD_REQUEST),
                )
        else:
            if not isinstance(expected_account_id, str):
                raise SecurityBoundaryError(
                    "INVALID_FIELD_TYPE",
                    "字段 expectedAccountId 必须为字符串",
                    int(HTTPStatus.BAD_REQUEST),
                )
            cleaned_acct = expected_account_id.strip()
            if not cleaned_acct:
                raise SecurityBoundaryError(
                    "MISSING_EXPECTED_ACCOUNT",
                    "字段 expectedAccountId 不能为空",
                    int(HTTPStatus.BAD_REQUEST),
                )
        if expected_session_epoch is None:
            if require:
                raise SecurityBoundaryError(
                    "MISSING_EXPECTED_SESSION_EPOCH",
                    "请求必须携带目标账号会话序号 expectedSessionEpoch",
                    int(HTTPStatus.BAD_REQUEST),
                )
        elif type(expected_session_epoch) is not int or expected_session_epoch < 1:
            raise SecurityBoundaryError(
                "INVALID_FIELD_TYPE",
                "字段 expectedSessionEpoch 必须为正整数",
                int(HTTPStatus.BAD_REQUEST),
            )
        return cleaned_acct, expected_session_epoch

    def _assert_expected_identity_locked(
        self,
        *,
        active_id: str,
        expected_account_id: str | None,
        expected_session_epoch: int | None,
        require: bool,
        action_hint: str,
    ) -> None:
        if require and (not expected_account_id or expected_session_epoch is None):
            raise SecurityBoundaryError(
                "MISSING_EXPECTED_ACCOUNT" if not expected_account_id else "MISSING_EXPECTED_SESSION_EPOCH",
                "请求缺少有效的目标账号或会话身份标识",
                int(HTTPStatus.BAD_REQUEST),
            )
        if expected_account_id is not None and expected_account_id != active_id:
            raise SecurityBoundaryError(
                "ACCOUNT_CHANGED",
                f"当前云盘账号已切换，请刷新页面核对后再{action_hint}",
                int(HTTPStatus.CONFLICT),
            )
        current_epoch = int(self._state.get("sessionEpoch") or 1)
        if expected_session_epoch is not None and expected_session_epoch != current_epoch:
            raise SecurityBoundaryError(
                "ACCOUNT_SESSION_CHANGED",
                f"当前云盘账号会话已更新，请刷新页面核对后再{action_hint}",
                int(HTTPStatus.CONFLICT),
            )

    def create_task(
        self,
        *,
        name: str,
        direction: str,
        nas_path: str,
        cloud_path: str,
        schedule: str = "6h",
        filters: dict[str, Any] | None = None,
        upload_limit_kbps: int = 0,
        download_limit_kbps: int = 0,
        conflict_policy: str = "conflict_copy",
        expected_account_id: str | None = None,
        expected_session_epoch: int | None = None,
        require_expected_identity: bool = False,
    ) -> dict[str, Any]:
        cleaned_expected_acct, checked_expected_epoch = self._validate_expected_identity_args(
            expected_account_id,
            expected_session_epoch,
            require=require_expected_identity,
        )
        if not isinstance(name, str) or any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
            raise SecurityBoundaryError(
                "INVALID_TASK_NAME",
                "同步任务名称长度需在 1 到 120 个字符之间且不得包含控制字符",
                int(HTTPStatus.BAD_REQUEST),
            )
        cleaned_name = name.strip()
        if not cleaned_name or len(cleaned_name) > 120:
            raise SecurityBoundaryError(
                "INVALID_TASK_NAME",
                "同步任务名称长度需在 1 到 120 个字符之间",
                int(HTTPStatus.BAD_REQUEST),
            )
        if direction not in VALID_DIRECTIONS:
            raise SecurityBoundaryError(
                "INVALID_DIRECTION",
                "同步方向仅支持 upload、download 或 bidirectional",
                int(HTTPStatus.BAD_REQUEST),
            )
        if schedule not in VALID_SCHEDULES:
            raise SecurityBoundaryError(
                "INVALID_SCHEDULE",
                "调度周期不在允许列表中",
                int(HTTPStatus.BAD_REQUEST),
            )
        norm_filters = _normalize_task_filters(filters)
        norm_upload_kbps = _normalize_rate_limit_kbps(upload_limit_kbps, field_name="uploadLimitKbps")
        norm_download_kbps = _normalize_rate_limit_kbps(download_limit_kbps, field_name="downloadLimitKbps")
        norm_conflict_policy = _normalize_conflict_policy(conflict_policy)
        self.sandbox.normalize_logical_and_host_path(nas_path)
        norm_cloud_path = normalize_cloud_remote_path(cloud_path)
        self.sandbox.ensure_pool_ready()

        with self._lifecycle_lock, self._lock:
            active_id = self._state.get("activeAccountId")
            if not isinstance(active_id, str) or active_id not in self._state["accounts"]:
                raise SecurityBoundaryError(
                    "ACCOUNT_NOT_CONNECTED",
                    "请先扫码连接云盘账号后再创建任务",
                    int(HTTPStatus.CONFLICT),
                )
            self._assert_expected_identity_locked(
                active_id=active_id,
                expected_account_id=cleaned_expected_acct,
                expected_session_epoch=checked_expected_epoch,
                require=require_expected_identity,
                action_hint="创建任务",
            )
            acct = self._state["accounts"][active_id]
            if acct.get("cleanupPendingArtifacts") or acct.get("schedulerFrozen"):
                raise SecurityBoundaryError(
                    "CLEANUP_INCOMPLETE_LOCKED",
                    "当前账号正在等待继续清理未完成缓存或切换状态，暂不能新增任务",
                    int(HTTPStatus.CONFLICT),
                )
            created_host_dirs: list[Path] = []
            if direction == "upload":
                norm_nas_path, _ = self.sandbox.require_existing_host_dir(nas_path)
            else:
                _, host_target = self.sandbox.normalize_logical_and_host_path(nas_path)
                rel_segs = host_target.relative_to(self.sandbox.data_root).parts
                probe = self.sandbox.data_root
                missing_segs: list[Path] = []
                for seg in rel_segs:
                    probe = probe / seg
                    if not probe.exists() and not probe.is_symlink():
                        missing_segs.append(probe)
                try:
                    norm_nas_path, _ = self.sandbox.ensure_host_dir(nas_path)
                except Exception:
                    for created_dir in reversed(missing_segs):
                        if created_dir.is_dir() and not created_dir.is_symlink():
                            try:
                                created_dir.rmdir()
                            except OSError:
                                pass
                    raise
                created_host_dirs = [d for d in missing_segs if d.is_dir() and not d.is_symlink()]
            task_id = f"{self.provider_id}-task-{secrets.token_hex(6)}"
            now = int(self.wall_clock())
            next_run_at = (
                now + SCHEDULE_INTERVAL_SECONDS[schedule]
                if schedule in SCHEDULE_INTERVAL_SECONDS
                else None
            )
            task = {
                "id": task_id,
                "accountId": active_id,
                "name": cleaned_name,
                "direction": direction,
                "nasPath": norm_nas_path,
                "cloudPath": norm_cloud_path,
                "schedule": schedule,
                "nextRunAt": next_run_at,
                "runSeq": 0,
                "percent": 0,
                "checkpointOffsetBytes": 0,
                "serverConfirmedCompleted": False,
                "hasCompletedHistory": False,
                "status": "queued",
                "lastRunText": "新建任务 · 等待首次调度",
                "partialArtifacts": [],
                "filters": norm_filters,
                "uploadLimitKbps": norm_upload_kbps,
                "downloadLimitKbps": norm_download_kbps,
                "conflictPolicy": norm_conflict_policy,
            }
            acct.setdefault("tasks", []).insert(0, task)
            try:
                self._persist_locked()
            except Exception:
                acct["tasks"] = [t for t in acct["tasks"] if t.get("id") != task_id]
                for created_dir in reversed(created_host_dirs):
                    try:
                        created_dir.rmdir()
                    except OSError:
                        pass
                raise
            return self._public_task_view(task)


    def update_task(
        self,
        *,
        task_id: str,
        name: str | None = None,
        direction: str | None = None,
        nas_path: str | None = None,
        cloud_path: str | None = None,
        schedule: str | None = None,
        filters: dict[str, Any] | None = None,
        upload_limit_kbps: int | None = None,
        download_limit_kbps: int | None = None,
        conflict_policy: str | None = None,
        expected_account_id: str | None = None,
        expected_session_epoch: int | None = None,
        require_expected_identity: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(task_id, str) or not task_id.strip():
            raise SecurityBoundaryError(
                "INVALID_TASK_ID",
                "缺少有效的任务标识 taskId",
                int(HTTPStatus.BAD_REQUEST),
            )
        cleaned_expected_acct, checked_expected_epoch = self._validate_expected_identity_args(
            expected_account_id,
            expected_session_epoch,
            require=require_expected_identity,
        )
        cleaned_name: str | None = None
        if name is not None:
            if not isinstance(name, str) or any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
                raise SecurityBoundaryError(
                    "INVALID_TASK_NAME",
                    "同步任务名称长度需在 1 到 120 个字符之间且不得包含控制字符",
                    int(HTTPStatus.BAD_REQUEST),
                )
            cleaned_name = name.strip()
            if not cleaned_name or len(cleaned_name) > 120:
                raise SecurityBoundaryError(
                    "INVALID_TASK_NAME",
                    "同步任务名称长度需在 1 到 120 个字符之间",
                    int(HTTPStatus.BAD_REQUEST),
                )
        if direction is not None and direction not in VALID_DIRECTIONS:
            raise SecurityBoundaryError(
                "INVALID_DIRECTION",
                "同步方向仅支持 upload、download 或 bidirectional",
                int(HTTPStatus.BAD_REQUEST),
            )
        if schedule is not None and schedule not in VALID_SCHEDULES:
            raise SecurityBoundaryError(
                "INVALID_SCHEDULE",
                "调度周期不在允许列表中",
                int(HTTPStatus.BAD_REQUEST),
            )
        norm_filters = _normalize_task_filters(filters) if filters is not None else None
        norm_upload_kbps = (
            _normalize_rate_limit_kbps(upload_limit_kbps, field_name="uploadLimitKbps")
            if upload_limit_kbps is not None
            else None
        )
        norm_download_kbps = (
            _normalize_rate_limit_kbps(download_limit_kbps, field_name="downloadLimitKbps")
            if download_limit_kbps is not None
            else None
        )
        norm_conflict_policy = (
            _normalize_conflict_policy(conflict_policy)
            if conflict_policy is not None
            else None
        )
        if nas_path is not None:
            self.sandbox.normalize_logical_and_host_path(nas_path)
        norm_cloud_arg = normalize_cloud_remote_path(cloud_path) if cloud_path is not None else None

        with self._lifecycle_lock, self._lock:
            active_id = self._state.get("activeAccountId")
            if not isinstance(active_id, str) or active_id not in self._state["accounts"]:
                raise SecurityBoundaryError(
                    "ACCOUNT_NOT_CONNECTED",
                    "当前无已连接账号",
                    int(HTTPStatus.CONFLICT),
                )
            self._assert_expected_identity_locked(
                active_id=active_id,
                expected_account_id=cleaned_expected_acct,
                expected_session_epoch=checked_expected_epoch,
                require=require_expected_identity,
                action_hint="编辑任务",
            )
            acct = self._state["accounts"][active_id]
            if acct.get("cleanupPendingArtifacts") or acct.get("schedulerFrozen"):
                raise SecurityBoundaryError(
                    "CLEANUP_INCOMPLETE_LOCKED",
                    "当前账号正在等待继续清理未完成缓存或切换状态，暂不能编辑同步任务",
                    int(HTTPStatus.CONFLICT),
                )
            tasks: list[dict[str, Any]] = acct.get("tasks", [])
            task = next((t for t in tasks if t["id"] == task_id and t["accountId"] == active_id), None)
            if task is None:
                raise SecurityBoundaryError(
                    "TASK_NOT_FOUND",
                    "未找到属于当前活跃账号的指定任务",
                    int(HTTPStatus.NOT_FOUND),
                )

            target_direction = direction if direction is not None else str(task["direction"])
            target_nas_raw = nas_path if nas_path is not None else str(task["nasPath"])
            target_cloud = norm_cloud_arg if norm_cloud_arg is not None else str(task["cloudPath"])
            target_schedule = schedule if schedule is not None else str(task["schedule"])

            # Validate/prepare NAS path before pausing/mutating if paths or direction changed
            paths_or_dir_changed = (
                target_direction != str(task["direction"])
                or target_cloud != str(task["cloudPath"])
                or (nas_path is not None and self.sandbox.normalize_logical_and_host_path(target_nas_raw)[0] != str(task["nasPath"]))
            )
            created_host_dirs: list[Path] = []
            if paths_or_dir_changed or nas_path is not None:
                self.sandbox.ensure_pool_ready()
                if target_direction == "upload":
                    target_nas_norm, _ = self.sandbox.require_existing_host_dir(target_nas_raw)
                else:
                    _, host_target = self.sandbox.normalize_logical_and_host_path(target_nas_raw)
                    rel_segs = host_target.relative_to(self.sandbox.data_root).parts
                    probe = self.sandbox.data_root
                    missing_segs: list[Path] = []
                    for seg in rel_segs:
                        probe = probe / seg
                        if not probe.exists() and not probe.is_symlink():
                            missing_segs.append(probe)
                    try:
                        target_nas_norm, _ = self.sandbox.ensure_host_dir(target_nas_raw)
                    except Exception:
                        for created_dir in reversed(missing_segs):
                            if created_dir.is_dir() and not created_dir.is_symlink():
                                try:
                                    created_dir.rmdir()
                                except OSError:
                                    pass
                        raise
                    created_host_dirs = [d for d in missing_segs if d.is_dir() and not d.is_symlink()]
                paths_or_dir_changed = (
                    target_direction != str(task["direction"])
                    or target_cloud != str(task["cloudPath"])
                    or target_nas_norm != str(task["nasPath"])
                )
            else:
                target_nas_norm = str(task["nasPath"])

            # Quiesce active I/O for this task before mutating state
            prev_task = copy.deepcopy(task)
            prev_ckpts = copy.deepcopy(acct.get("checkpoints") or {})
            prev_deferred = list(acct.get("deferredPartialCleanup") or [])
            was_active = str(task.get("status") or "") in ("queued", "transferring", "confirming")
            removed_task_jobs = [
                j for j in self._job_queue if j[1] == active_id and j[2] == task_id
            ]
            task["runSeq"] = int(task.get("runSeq", 0)) + 1
            if was_active:
                task["status"] = "paused"
            self._job_queue = [
                j for j in self._job_queue if not (j[1] == active_id and j[2] == task_id)
            ]
            if not self._wait_for_task_io_quiescence_locked(active_id, task_id):
                task.clear()
                task.update(prev_task)
                for j in removed_task_jobs:
                    if j not in self._job_queue:
                        self._job_queue.append(j)
                self._reconcile_restored_jobs_locked(only_task_id=task_id)
                for created_dir in reversed(created_host_dirs):
                    try:
                        created_dir.rmdir()
                    except OSError:
                        pass
                raise SecurityBoundaryError(
                    "TASK_IO_BUSY",
                    "该任务当前仍有正在读写磁盘的传输句柄未能停止，请稍后重试编辑",
                    int(HTTPStatus.CONFLICT),
                )

            if cleaned_name is not None:
                task["name"] = cleaned_name
            task["direction"] = target_direction
            task["nasPath"] = target_nas_norm
            task["cloudPath"] = target_cloud
            task["schedule"] = target_schedule
            if norm_filters is not None:
                task["filters"] = norm_filters
            if norm_upload_kbps is not None:
                task["uploadLimitKbps"] = norm_upload_kbps
            if norm_download_kbps is not None:
                task["downloadLimitKbps"] = norm_download_kbps
            if norm_conflict_policy is not None:
                task["conflictPolicy"] = norm_conflict_policy

            now = int(self.wall_clock())
            task["nextRunAt"] = (
                now + SCHEDULE_INTERVAL_SECONDS[target_schedule]
                if target_schedule in SCHEDULE_INTERVAL_SECONDS
                else None
            )

            online_removals: list[Path] = []
            if paths_or_dir_changed:
                pool_ready = self.sandbox.is_pool_ready()
                self._reclaim_deferred_partials_locked(acct, pool_ready=pool_ready)
                deferred = list(acct.get("deferredPartialCleanup") or [])
                for raw_p in list(task.get("partialArtifacts") or []):
                    p_obj = Path(raw_p)
                    if self._is_pool_path(p_obj) and not pool_ready:
                        if raw_p not in deferred:
                            deferred.append(raw_p)
                    else:
                        online_removals.append(p_obj)
                acct["deferredPartialCleanup"] = deferred
                task["checkpointOffsetBytes"] = 0
                task["percent"] = 0
                task["serverConfirmedCompleted"] = False
                task["partialArtifacts"] = []
                acct.get("checkpoints", {}).pop(task_id, None)
                self._confirmed_checkpoint_progress.pop((active_id, task_id), None)
                task["status"] = "queued" if was_active else "paused"
                task["lastRunText"] = "任务路径或方向已更新 · 已重置断点等待下次同步"
            else:
                if was_active:
                    task["status"] = "queued"
                    task["lastRunText"] = "任务配置已更新 · 已重新排队继续同步"
                else:
                    task["status"] = str(prev_task.get("status") or "paused")
                    if task["status"] == "paused":
                        task["lastRunText"] = "任务配置已更新 · 已保留断点进度"

            try:
                self._persist_locked()
            except Exception:
                task.clear()
                task.update(prev_task)
                acct["checkpoints"] = prev_ckpts
                acct["deferredPartialCleanup"] = prev_deferred
                for j in removed_task_jobs:
                    if j not in self._job_queue:
                        self._job_queue.append(j)
                self._reconcile_restored_jobs_locked(only_task_id=task_id)
                for created_dir in reversed(created_host_dirs):
                    try:
                        created_dir.rmdir()
                    except OSError:
                        pass
                raise

            if paths_or_dir_changed:
                post_deferred = list(acct.get("deferredPartialCleanup") or [])
                for p_obj in online_removals:
                    try:
                        self._safe_remove_partial_artifact(p_obj, check_exists=True)
                    except OSError:
                        p_str = str(p_obj)
                        if p_str not in post_deferred:
                            post_deferred.append(p_str)
                if post_deferred != list(acct.get("deferredPartialCleanup") or []):
                    acct["deferredPartialCleanup"] = post_deferred
                    try:
                        self._persist_locked()
                    except (OSError, SecurityBoundaryError):
                        pass
                acct_dir = self.state_dir / "accounts" / self._account_storage_slug(active_id)
                for sub_dir_name, pattern in (
                    ("partials", f"{task_id}-*.upload-session.json"),
                    ("manifests", f"{task_id}-*.manifest.json"),
                ):
                    sub_dir = acct_dir / sub_dir_name
                    if sub_dir.is_dir() and not sub_dir.is_symlink():
                        for fp in sub_dir.glob(pattern):
                            try:
                                self._safe_remove_partial_artifact(fp, check_exists=True)
                            except OSError:
                                pass
                try:
                    self._safe_remove_partial_artifact(
                        self._task_baseline_path(active_id, task_id),
                        check_exists=True,
                    )
                except OSError:
                    pass

            if task.get("status") == "queued":
                job_item = (int(self._state["sessionEpoch"]), active_id, task_id, int(task["runSeq"]))
                if job_item not in self._job_queue:
                    self._job_queue.append(job_item)
                self._wake_event.set()
                self._job_cond.notify_all()
            return {"ok": True, "task": self._public_task_view(task)}


    def mutate_task(
        self,
        *,
        task_id: str,
        action: str,
        expected_account_id: str | None = None,
        expected_session_epoch: int | None = None,
        require_expected_identity: bool = False,
    ) -> dict[str, Any]:
        if action not in ("pause", "resume", "run_now", "delete"):
            raise SecurityBoundaryError(
                "INVALID_TASK_ACTION",
                "不支持的任务操作意图",
                int(HTTPStatus.BAD_REQUEST),
            )
        cleaned_expected_acct, checked_expected_epoch = self._validate_expected_identity_args(
            expected_account_id,
            expected_session_epoch,
            require=require_expected_identity,
        )
        if action == "pause":
            with self._lifecycle_lock:
                pausing_key: tuple[str, str] | None = None
                with self._lock:
                    active_id = self._state.get("activeAccountId")
                    if not isinstance(active_id, str) or active_id not in self._state["accounts"]:
                        raise SecurityBoundaryError(
                            "ACCOUNT_NOT_CONNECTED",
                            "当前无已连接账号",
                            int(HTTPStatus.CONFLICT),
                        )
                    self._assert_expected_identity_locked(
                        active_id=active_id,
                        expected_account_id=cleaned_expected_acct,
                        expected_session_epoch=checked_expected_epoch,
                        require=require_expected_identity,
                        action_hint="操作任务",
                    )
                    acct = self._state["accounts"][active_id]
                    if acct.get("cleanupPendingArtifacts") or acct.get("schedulerFrozen"):
                        raise SecurityBoundaryError(
                            "CLEANUP_INCOMPLETE_LOCKED",
                            "当前账号正在等待继续清理未完成缓存或切换状态，暂不能操作同步任务",
                            int(HTTPStatus.CONFLICT),
                        )
                    tasks: list[dict[str, Any]] = acct.get("tasks", [])
                    task = next((t for t in tasks if t["id"] == task_id and t["accountId"] == active_id), None)
                    if task is None:
                        raise SecurityBoundaryError(
                            "TASK_NOT_FOUND",
                            "未找到属于当前活跃账号的指定任务",
                            int(HTTPStatus.NOT_FOUND),
                        )
                    if task.get("serverConfirmedCompleted"):
                        raise SecurityBoundaryError(
                            "TASK_ALREADY_COMPLETED",
                            "已完成同步校验的任务不可暂停",
                            int(HTTPStatus.CONFLICT),
                        )
                    pausing_key = (active_id, task_id)
                    self._pausing_tasks.add(pausing_key)
                try:
                    # With pausing_key set, the worker can no longer advance checkpointOffsetBytes
                    # or start new transfer I/O, while this final flush still commits already-recorded
                    # ledger ops under the active runSeq before fencing.
                    flush_ok = self._flush_active_ledger_unlocked(
                        account_id=pausing_key[0],
                        task_id=task_id,
                        allow_pausing=True,
                    )
                    with self._lock:
                        acct = self._state["accounts"][pausing_key[0]]
                        task = next((t for t in acct.get("tasks", []) if t["id"] == task_id), None)
                        if task is None:
                            raise SecurityBoundaryError(
                                "TASK_NOT_FOUND",
                                "未找到属于当前活跃账号的指定任务",
                                int(HTTPStatus.NOT_FOUND),
                            )
                        if task.get("serverConfirmedCompleted"):
                            raise SecurityBoundaryError(
                                "TASK_ALREADY_COMPLETED",
                                "已完成同步校验的任务不可暂停",
                                int(HTTPStatus.CONFLICT),
                            )
                        prev_task = copy.deepcopy(task)
                        prev_queue = list(self._job_queue)
                        ckpts = acct.setdefault("checkpoints", {})
                        had_ckpt = task_id in ckpts
                        prev_ckpt = copy.deepcopy(ckpts.get(task_id)) if had_ckpt else None
                        if flush_ok:
                            save_offset = int(task.get("checkpointOffsetBytes", 0))
                            save_pct = int(task.get("percent", 0))
                            last_run_text = "已手动暂停 · 断点已保存"
                            self._confirmed_checkpoint_progress[pausing_key] = (
                                int(task.get("runSeq", 0)),
                                save_offset,
                                save_pct,
                            )
                        else:
                            save_offset, save_pct = self._resolve_confirmed_checkpoint_locked(
                                pausing_key[0], task, prev_ckpt
                            )
                            task["checkpointOffsetBytes"] = save_offset
                            task["percent"] = save_pct
                            last_run_text = "已手动暂停 · 账本落盘未确认，断点已回退至上次已保存进度"
                        task.pop("interruptedByRestart", None)
                        task.pop("retryOnSchedule", None)
                        task.pop("scheduleSuspendedOnLogout", None)
                        task.pop("wasQueuedBeforeLogout", None)
                        task["runSeq"] = int(task.get("runSeq", 0)) + 1
                        task["status"] = "paused"
                        task["lastRunText"] = last_run_text
                        self._job_queue = [
                            j for j in self._job_queue if not (j[1] == pausing_key[0] and j[2] == task_id)
                        ]
                        ckpts[task_id] = {
                            "offsetBytes": save_offset,
                            "percent": save_pct,
                            "savedAt": int(self.wall_clock()),
                        }
                        try:
                            self._persist_locked()
                        except Exception:
                            task.clear()
                            task.update(prev_task)
                            self._job_queue = prev_queue
                            if had_ckpt:
                                ckpts[task_id] = prev_ckpt
                            else:
                                ckpts.pop(task_id, None)
                            raise
                        return {"ok": True, "task": self._public_task_view(task)}
                finally:
                    if pausing_key is not None:
                        with self._lock:
                            self._pausing_tasks.discard(pausing_key)
        with self._lifecycle_lock, self._lock:
            active_id = self._state.get("activeAccountId")
            if not isinstance(active_id, str) or active_id not in self._state["accounts"]:
                raise SecurityBoundaryError(
                    "ACCOUNT_NOT_CONNECTED",
                    "当前无已连接账号",
                    int(HTTPStatus.CONFLICT),
                )
            self._assert_expected_identity_locked(
                active_id=active_id,
                expected_account_id=cleaned_expected_acct,
                expected_session_epoch=checked_expected_epoch,
                require=require_expected_identity,
                action_hint="操作任务",
            )
            acct = self._state["accounts"][active_id]
            if acct.get("cleanupPendingArtifacts") or acct.get("schedulerFrozen"):
                raise SecurityBoundaryError(
                    "CLEANUP_INCOMPLETE_LOCKED",
                    "当前账号正在等待继续清理未完成缓存或切换状态，暂不能操作同步任务",
                    int(HTTPStatus.CONFLICT),
                )
            tasks: list[dict[str, Any]] = acct.get("tasks", [])
            task = next((t for t in tasks if t["id"] == task_id and t["accountId"] == active_id), None)
            if task is None:
                raise SecurityBoundaryError(
                    "TASK_NOT_FOUND",
                    "未找到属于当前活跃账号的指定任务",
                    int(HTTPStatus.NOT_FOUND),
                )
            if action == "delete":
                prev_task = copy.deepcopy(task)
                removed_task_jobs = [
                    j for j in self._job_queue if j[1] == active_id and j[2] == task_id
                ]
                task["runSeq"] = int(task.get("runSeq", 0)) + 1
                task["status"] = "paused"
                self._job_queue = [
                    j for j in self._job_queue if not (j[1] == active_id and j[2] == task_id)
                ]
                if not self._wait_for_task_io_quiescence_locked(active_id, task_id):
                    task.clear()
                    task.update(prev_task)
                    for j in removed_task_jobs:
                        if j not in self._job_queue:
                            self._job_queue.append(j)
                    self._reconcile_restored_jobs_locked(only_task_id=task_id)
                    raise SecurityBoundaryError(
                        "TASK_IO_BUSY",
                        "该任务当前仍有正在写入磁盘的传输句柄未能停止，请稍后重试删除",
                        int(HTTPStatus.CONFLICT),
                    )
                acct = self._state["accounts"].get(active_id)
                if not isinstance(acct, dict):
                    return {"ok": True, "deletedTaskId": task_id}
                cur_tasks: list[dict[str, Any]] = acct.get("tasks", [])
                cur_task = next((t for t in cur_tasks if t["id"] == task_id), task)
                prev_tasks = list(cur_tasks)
                prev_ckpts = copy.deepcopy(acct.get("checkpoints") or {})
                prev_deferred = list(acct.get("deferredPartialCleanup") or [])
                pool_ready = self.sandbox.is_pool_ready()
                self._reclaim_deferred_partials_locked(acct, pool_ready=pool_ready)
                deferred = list(acct.get("deferredPartialCleanup") or [])
                online_removals: list[Path] = []
                for raw_p in list(cur_task.get("partialArtifacts") or []):
                    p_obj = Path(raw_p)
                    if self._is_pool_path(p_obj) and not pool_ready:
                        if raw_p not in deferred:
                            deferred.append(raw_p)
                    else:
                        online_removals.append(p_obj)
                acct["deferredPartialCleanup"] = deferred
                acct["tasks"] = [t for t in cur_tasks if t["id"] != task_id]
                acct.get("checkpoints", {}).pop(task_id, None)
                try:
                    self._persist_locked()
                except Exception:
                    cur_task.clear()
                    cur_task.update(prev_task)
                    acct["tasks"] = prev_tasks
                    acct["checkpoints"] = prev_ckpts
                    acct["deferredPartialCleanup"] = prev_deferred
                    for j in removed_task_jobs:
                        if j not in self._job_queue:
                            self._job_queue.append(j)
                    self._reconcile_restored_jobs_locked(only_task_id=task_id)
                    raise
                post_deferred = list(acct.get("deferredPartialCleanup") or [])
                for p_obj in online_removals:
                    try:
                        self._safe_remove_partial_artifact(p_obj, check_exists=True)
                    except OSError:
                        p_str = str(p_obj)
                        if p_str not in post_deferred:
                            post_deferred.append(p_str)
                if post_deferred != list(acct.get("deferredPartialCleanup") or []):
                    acct["deferredPartialCleanup"] = post_deferred
                    try:
                        self._persist_locked()
                    except (OSError, SecurityBoundaryError):
                        pass
                acct_dir = self.state_dir / "accounts" / self._account_storage_slug(active_id)
                cleanup_failures: list[str] = []
                partials_dir = acct_dir / "partials"
                if partials_dir.is_dir() and not partials_dir.is_symlink():
                    for sp in partials_dir.glob(f"{task_id}-*.upload-session.json"):
                        try:
                            self._safe_remove_partial_artifact(sp, check_exists=True)
                        except OSError:
                            cleanup_failures.append(str(sp))
                manifests_dir = acct_dir / "manifests"
                if manifests_dir.is_dir() and not manifests_dir.is_symlink():
                    for mf in manifests_dir.glob(f"{task_id}-*.manifest.json"):
                        try:
                            self._safe_remove_partial_artifact(mf, check_exists=True)
                        except OSError:
                            cleanup_failures.append(str(mf))
                self._discard_task_history_buffer_locked(active_id, task_id)
                for extra_file in (
                    self._task_history_path(active_id, task_id),
                    self._task_baseline_path(active_id, task_id),
                ):
                    if extra_file.exists() or extra_file.is_symlink():
                        try:
                            self._safe_remove_partial_artifact(extra_file, check_exists=True)
                        except OSError:
                            cleanup_failures.append(str(extra_file))
                if cleanup_failures:
                    deferred_after = list(acct.get("deferredPartialCleanup") or [])
                    changed = False
                    for cf in cleanup_failures:
                        if cf not in deferred_after:
                            deferred_after.append(cf)
                            changed = True
                    if changed:
                        acct["deferredPartialCleanup"] = deferred_after
                        try:
                            self._persist_locked()
                        except (OSError, SecurityBoundaryError):
                            pass
                return {"ok": True, "deletedTaskId": task_id}
            if action in ("resume", "run_now"):
                if action == "resume" and task.get("serverConfirmedCompleted"):
                    raise SecurityBoundaryError(
                        "TASK_ALREADY_COMPLETED",
                        "已完成同步校验的任务不可恢复续传，请改用立即运行",
                        int(HTTPStatus.CONFLICT),
                    )
                if action == "resume" and task.get("status") in ("transferring", "confirming"):
                    cur_job_key = (
                        int(self._state["sessionEpoch"]),
                        active_id,
                        task_id,
                        int(task.get("runSeq", 0)),
                    )
                    if self._active_job == cur_job_key or any(j == cur_job_key for j in self._job_queue):
                        return {"ok": True, "task": self._public_task_view(task)}
                prev_task = copy.deepcopy(task)
                ckpts = acct.setdefault("checkpoints", {})
                had_ckpt = task_id in ckpts
                prev_ckpt = copy.deepcopy(ckpts.get(task_id)) if had_ckpt else None
                job_item = self._prepare_task_enqueue_locked(
                    active_id,
                    acct,
                    task,
                    reset_if_completed=(action == "run_now"),
                )
                try:
                    self._persist_locked()
                except Exception:
                    task.clear()
                    task.update(prev_task)
                    if had_ckpt:
                        ckpts[task_id] = prev_ckpt
                    else:
                        ckpts.pop(task_id, None)
                    raise
                self._job_queue.append(job_item)
                self._wake_event.set()
            return {"ok": True, "task": self._public_task_view(task)}

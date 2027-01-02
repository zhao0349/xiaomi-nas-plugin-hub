"""Task conflict checks, deletion, failed-item queries, and queue operations."""

from __future__ import annotations



import collections
import copy
import logging
import os
import re
import sqlite3
import stat
import threading
import uuid
from typing import Any

from hub.security import SecurityBoundaryError

try:
    from hub import log_utils as _mcb_log_utils
except ImportError:  # pragma: no cover - isolated tests
    _mcb_log_utils = None  # type: ignore[assignment]

try:
    from hub.notification_reporter import HubNotificationReporter as _HubNotificationReporter
except ImportError:  # pragma: no cover - isolated tests
    _HubNotificationReporter = None  # type: ignore[assignment]

from xmhub_micloudbackup.rebuild_provider import RebuildUserError, prepare_conflict_actions

from xmhub_micloudbackup.auth import (
    MiCloudError,
)
from xmhub_micloudbackup.gallery import (
    cleanup_stale_staging_dirs,
    purge_staging_parts,
)
from xmhub_micloudbackup.ledger import rebuild_scope
from xmhub_micloudbackup.paths import (
    DRIVE_HISTORY_DIR_NAME,
)








from xmhub_micloudbackup.service_helpers import (
    MAX_REPAIR_ACTIONS,
    VALID_REPAIR_ACTIONS,
    VALID_VERIFY_MODES,
    _is_strict_subpath,
    _keys_overlap,
    _paths_overlap,
    _task_root_paths,
)


class ServiceTaskOpsMixin:
    """Task conflict checks, deletion, failed-item queries, and queue operations."""

    def _staging_cleanup_touches_pending_root(
        self, task: dict[str, Any], logical_path: str
    ) -> bool:
        pending = self._pending_empty_roots(task)
        if not pending:
            return False
        logical_key, host_key = self._resolve_path_keys(logical_path)
        for _, root, _ in pending:
            root_l, root_h = self._resolve_path_keys(root)
            if _keys_overlap(logical_key, root_l) or _keys_overlap(host_key, root_h):
                return True
        return False

    def _assert_not_running_root_change_locked(
        self,
        task_id: str,
        *,
        target_changed: bool,
        priv_changed: bool,
        extra_scope_changed: bool,
    ) -> None:
        """Caller MUST hold self._lock."""
        if not (target_changed or priv_changed or extra_scope_changed):
            return
        with self._queue_cond:
            is_running = (
                self._active_job is not None
                and str(self._active_job.get("taskId") or "") == task_id
            )
        if is_running:
            raise MiCloudError(
                "TASK_RUNNING",
                "任务正在运行，请先停止后再修改目标目录、私密目录或备份范围",
                409,
            )

    def _find_cross_type_dir_conflict_locked(
        self,
        *,
        task_id: str,
        task_type: str,
        target_dir: str,
        private_eff: str,
    ) -> dict[str, Any] | None:
        """Unified exclusivity check: NO two distinct tasks may share or nest any root."""
        _ = task_type
        cand_roots = [p for p in (target_dir, private_eff) if str(p or "").strip()]
        if not cand_roots:
            return None
        cand_keys = [self._resolve_path_keys(p) for p in cand_roots]
        for other_id, other in self._tasks.items():
            if task_id and other_id == task_id:
                continue
            for other_root in _task_root_paths(other):
                ol, oh = self._resolve_path_keys(other_root)
                for cl, ch in cand_keys:
                    if _keys_overlap(cl, ol) or _keys_overlap(ch, oh):
                        return other
        with self._queue_cond:
            active_job = self._active_job
            active_tid = str(active_job.get("taskId") or "") if active_job is not None else ""
            active_roots = tuple(active_job.get("activeRoots") or ()) if active_job is not None else ()
            active_name = str(active_job.get("taskName") or active_tid) if active_job is not None else ""
            active_type = str(active_job.get("taskType") or "gallery") if active_job is not None else "gallery"
        if active_job is not None and (not task_id or active_tid != task_id):
            for other_root in active_roots:
                ol, oh = self._resolve_path_keys(other_root)
                for cl, ch in cand_keys:
                    if _keys_overlap(cl, ol) or _keys_overlap(ch, oh):
                        return {"id": active_tid, "name": active_name, "taskType": active_type}
        return None

    def _assert_no_cross_type_dir_conflict_locked(
        self,
        *,
        task_id: str,
        task_type: str,
        target_dir: str,
        private_eff: str,
    ) -> None:
        conflict = self._find_cross_type_dir_conflict_locked(
            task_id=task_id,
            task_type=task_type,
            target_dir=target_dir,
            private_eff=private_eff,
        )
        if conflict is not None:
            raise MiCloudError(
                "TASK_DIR_CONFLICT",
                f"目标目录或私密目录与任务「{conflict.get('name') or conflict.get('id')}」存在路径重叠，"
                "所有备份任务均须使用互不嵌套的独立目录（不会自动移动或删除历史文件）",
                409,
            )

    def _reserve_repair_root_locked(self, *, task_id: str, logical_root: str) -> None:
        """Keep a repair's actual destination reserved until its job finishes."""
        root_logical, _ = self.sandbox.normalize_logical_and_host_path(logical_root)
        conflict = self._find_cross_type_dir_conflict_locked(
            task_id=task_id, task_type="", target_dir=root_logical, private_eff="",
        )
        if conflict is not None:
            raise MiCloudError(
                "TASK_DIR_CONFLICT",
                f"历史备份路径已被任务「{conflict.get('name') or conflict.get('id')}」占用，已拒绝补拉覆盖（请先拆分冲突目录）",
                409,
            )
        # save_task and cleanup take self._lock before the queue lock. Hold the
        # same locks across validation and registration so no task can acquire
        # a historical destination before the in-flight repair publishes there.
        with self._queue_cond:
            active = self._active_job
            if active is None or str(active.get("taskId") or "") != task_id:
                return
            roots = tuple(active.get("activeRoots") or ())
            if any(
                not self._logical_paths_differ(root, root_logical)
                or _is_strict_subpath(root_logical, root)
                for root in roots
            ):
                return
            active["activeRoots"] = (*roots, root_logical)

    def _compute_task_block_locked(self, task_id: str) -> tuple[str, str]:
        """Derive live blocking state for legacy overlapping configs. Caller MUST hold self._lock."""
        task = self._tasks.get(task_id)
        if not task:
            return "", ""
        if task.get("rebuildReviewRequired"):
            return "REBUILD_REVIEW_REQUIRED", "这是旧版离线样板留下的任务，不能启动或编辑。请保留本地文件并重新创建任务。"
        priv_eff = (
            str(task.get("privateEffectivePath") or "")
            if (task.get("includePrivateAlbum") or task.get("includePrivateNotes"))
            else ""
        )
        conflict = self._find_cross_type_dir_conflict_locked(
            task_id=task_id,
            task_type=str(task.get("taskType") or "gallery"),
            target_dir=str(task.get("targetDir") or ""),
            private_eff=priv_eff,
        )
        if conflict is not None:
            return (
                "TASK_DIR_CONFLICT",
                f"目录与任务「{conflict.get('name') or conflict.get('id')}」存在重叠，已暂停自动与写入型备份；"
                "请修改为互不嵌套的独立目录后自动恢复（不会自动移动或删除历史文件）",
            )
        return "", ""

    def _clear_resolved_block_alerts(self) -> None:
        cleared: list[str] = []
        catchup: list[str] = []
        with self._lock:
            for tid in list(self._blocked_alert_state.keys()):
                task = self._tasks.get(tid)
                if not task:
                    self._blocked_alert_state.pop(tid, None)
                    self._blocked_realtime_tasks.discard(tid)
                    cleared.append(tid)
                    continue
                meta = self._accounts_meta.get(str(task.get("accountId") or ""))
                if (
                    not meta
                    or str(meta.get("status") or "ok") == "auth_expired"
                    or not bool(task.get("enabled", True))
                    or not bool(task.get("realtimeEnabled", False))
                    or bool(task.get("rebuildPending", False))
                ):
                    self._blocked_realtime_tasks.discard(tid)
                bcode, _ = self._compute_task_block_locked(tid)
                if not bcode:
                    self._blocked_alert_state.pop(tid, None)
                    cleared.append(tid)
                    if tid in self._blocked_realtime_tasks:
                        self._blocked_realtime_tasks.discard(tid)
                        catchup.append(tid)
        for tid in cleared:
            self._notify_remove(tid, "sync")
        # A received push that could not enqueue because of directory conflict
        # is still actionable after the user resolves it. Coalesce all such
        # events into one ordinary realtime run; use existing queue deduplication.
        for tid in catchup:
            self._enqueue_realtime_task(tid)

    def _record_auto_trigger_block(self, task_id: str, trigger_type: str, exc: MiCloudError) -> None:
        """Record a deduplicated run/notification when schedule/realtime trigger is blocked."""
        sig = f"{exc.code}:{exc.message}"
        with self._lock:
            task = self._tasks.get(task_id)
            if self._stop_event.is_set() or not task:
                return
            account_id = str(task.get("accountId") or "")
            task_name = str(task.get("name") or "")
            task_type = str(task.get("taskType") or "gallery")
            if account_id not in self._accounts_meta:
                return
            if trigger_type == "realtime" and exc.code == "TASK_DIR_CONFLICT":
                self._blocked_realtime_tasks.add(task_id)
            if self._blocked_alert_state.get(task_id) == sig:
                return
            self._blocked_alert_state[task_id] = sig
            try:
                ledger = self._get_ledger(account_id)
                run_id = f"run_{uuid.uuid4().hex[:12]}"
                ledger.record_run_start(
                    run_id=run_id,
                    task_id=task_id,
                    account_id=account_id,
                    task_name=task_name,
                    trigger_type=trigger_type,
                )
                ledger.record_run_finish(
                    run_id=run_id,
                    status="failed",
                    downloaded_count=0,
                    skipped_count=0,
                    failed_count=0,
                    bytes_transferred=0,
                    message=str(exc),
                )
            except sqlite3.Error:
                pass
        self._notify_terminal(
            task_id,
            task_name,
            "sync",
            trigger_type,
            task_type=task_type,
            status="failed",
            downloaded=0,
            failed=1,
            message=str(exc),
        )

    def _validate_intra_task_private_root(
        self,
        *,
        task_type: str,
        target_dir: str,
        private_effective_path: str,
    ) -> None:
        if not private_effective_path:
            return
        priv_l, priv_h = self._resolve_path_keys(private_effective_path)
        tgt_l, tgt_h = self._resolve_path_keys(target_dir)
        same_or_ancestor = (
            not self._logical_paths_differ(private_effective_path, target_dir)
            or (bool(priv_l) and len(priv_l) <= len(tgt_l) and tgt_l[: len(priv_l)] == priv_l)
            or (bool(priv_h) and len(priv_h) <= len(tgt_h) and tgt_h[: len(priv_h)] == priv_h)
        )
        if same_or_ancestor:
            raise MiCloudError(
                "PRIVATE_DIR_CONFLICT",
                "私密目录不能与主备份目录相同或位于其上级目录，请更换目录位置或名称",
                400,
            )
        if task_type == "note":
            for reserved in (DRIVE_HISTORY_DIR_NAME, "todos"):
                rl, rh = self._resolve_path_keys(f"{target_dir.rstrip('/')}/{reserved}")
                if _keys_overlap(priv_l, rl) or _keys_overlap(priv_h, rh):
                    raise MiCloudError(
                        "PRIVATE_DIR_CONFLICT",
                        f"私密笔记目录不能与主目录内的保留目录（{reserved}）重叠，请更换目录位置或名称",
                        400,
                    )

    def _active_job_dirs_locked(self) -> tuple[str, ...]:
        """Return immutable logical roots of the active job. Caller MUST hold self._lock and self._queue_cond."""
        if self._active_job is None:
            return ()
        snap_roots = self._active_job.get("activeRoots")
        if snap_roots:
            return tuple(str(p) for p in snap_roots if str(p).strip())
        active_task = self._tasks.get(str(self._active_job.get("taskId") or ""))
        if not active_task:
            return ()
        return tuple(_task_root_paths(active_task))

    def _safe_purge_task_staging(
        self,
        target_dir: str,
        private_eff: str,
        *,
        failed_ids: set[str],
        shared_normal: bool,
        shared_private: bool,
        task: dict[str, Any] | None = None,
    ) -> None:
        for logical, is_shared in ((target_dir, shared_normal), (private_eff, shared_private)):
            if not logical or (task is not None and self._staging_cleanup_touches_pending_root(task, logical)):
                continue
            try:
                _, host_dir = self.sandbox.normalize_logical_and_host_path(logical)
                purge_staging_parts(
                    host_dir,
                    item_ids=(failed_ids if is_shared else None),
                    include_active_tmp=(not is_shared),
                )
            except (SecurityBoundaryError, OSError):
                continue

    def _safe_cleanup_stale_staging(
        self, target_dir: str, private_eff: str, *, task: dict[str, Any] | None = None
    ) -> None:
        for logical in (target_dir, private_eff):
            if not logical or (task is not None and self._staging_cleanup_touches_pending_root(task, logical)):
                continue
            try:
                _, host_dir = self.sandbox.normalize_logical_and_host_path(logical)
                cleanup_stale_staging_dirs(host_dir)
            except (SecurityBoundaryError, OSError):
                continue

    def delete_task(self, task_id: str, *, wait_timeout: float = 15.0) -> dict[str, Any]:
        with self._lock:
            if task_id not in self._tasks:
                raise MiCloudError("TASK_NOT_FOUND", "备份任务不存在", 404)
        self.stop_task(task_id)
        if not self._wait_task_idle(task_id, timeout=wait_timeout):
            raise MiCloudError("TASK_STOPPING", "任务正在停止中，请稍后重试", 409)
        target_dir = ""
        private_eff = ""
        failed_ids: set[str] = set()
        shared_normal = False
        shared_private = False
        with self._lock:
            with self._queue_cond:
                if self._active_job is not None and self._active_job["taskId"] == task_id:
                    raise MiCloudError("TASK_STOPPING", "任务正在停止中，请稍后重试", 409)
                self._pending_realtime_tasks.discard(task_id)
                self._queue = collections.deque(j for j in self._queue if j["taskId"] != task_id)
                task = self._tasks.get(task_id)
                active_dirs = self._active_job_dirs_locked()
            if task is None:
                raise MiCloudError("TASK_NOT_FOUND", "备份任务不存在", 404)
            target_dir = str(task.get("targetDir") or "")
            private_eff = (
                str(task.get("privateEffectivePath") or "")
                if (task.get("includePrivateAlbum") or task.get("includePrivateNotes"))
                else ""
            )
            other_dirs: list[str] = []
            for other_id, other in self._tasks.items():
                if other_id == task_id:
                    continue
                ot = str(other.get("targetDir") or "")
                if ot:
                    other_dirs.append(ot)
                if other.get("includePrivateAlbum") or other.get("includePrivateNotes"):
                    op = str(other.get("privateEffectivePath") or "")
                    if op:
                        other_dirs.append(op)
            shared_normal = bool(target_dir) and any(_paths_overlap(target_dir, od) for od in other_dirs)
            shared_private = bool(private_eff) and any(_paths_overlap(private_eff, od) for od in other_dirs)
            purge_target = "" if (target_dir and any(_paths_overlap(target_dir, ad) for ad in active_dirs)) else target_dir
            purge_private = "" if (private_eff and any(_paths_overlap(private_eff, ad) for ad in active_dirs)) else private_eff
            account_id = str(task.get("accountId") or "")
            config_saved = False

            def publish_deletion() -> None:
                nonlocal config_saved
                self._tasks.pop(task_id)
                self._save_config_locked()
                config_saved = True

            try:
                if account_id in self._accounts_meta:
                    ledger = self._get_ledger(account_id)
                    failed_ids = ledger.list_failed_item_ids(task_id)
                    # Only an exclusively owned, normalized saved task can
                    # leave trusted origin evidence. Legacy overlapping tasks
                    # still remain deletable without turning mixed data into
                    # proof of ownership.
                    scope = None
                    if self._find_cross_type_dir_conflict_locked(
                        task_id=task_id, task_type=str(task.get("taskType") or "gallery"),
                        target_dir=target_dir, private_eff=private_eff,
                    ) is None:
                        try:
                            scope = rebuild_scope(task)
                        except ValueError:
                            # Malformed pre-existing task configuration is not
                            # trustworthy rebuild evidence.
                            pass
                    ledger.delete_task_records(
                        task_id, retain_rebuild_scope=scope, keep_existing_source=bool(task.get("rebuildPending")),
                        before_commit=publish_deletion,
                    )
                else:
                    publish_deletion()
            except Exception as exc:
                self._tasks[task_id] = task
                if config_saved:
                    try:
                        self._save_config_locked()
                    except Exception as restore_exc:
                        self._log(logging.ERROR, "task_delete_config_rollback_failed", task_id=task_id,
                                  exc_type=type(restore_exc).__name__)
                        raise MiCloudError(
                            "TASK_DELETE_ROLLBACK_FAILED", "任务删除失败且无法恢复任务配置，请先检查存储状态", 500,
                        ) from restore_exc
                raise MiCloudError(
                    "TASK_DELETE_SAVE_FAILED", "无法保存任务删除及重建证据，任务未删除，请检查存储状态后重试", 500,
                ) from exc
        self._safe_purge_task_staging(
            purge_target,
            purge_private,
            failed_ids=failed_ids,
            shared_normal=shared_normal,
            shared_private=shared_private,
            task=task,
        )
        self._remove_task_notifications(task_id)
        self._clear_resolved_block_alerts()
        self._reconcile_realtime()
        return {"deleted": True}

    def list_failed_items(self, task_id: str, *, offset: int = 0) -> dict[str, Any]:
        if type(offset) is not int or not 0 <= offset <= 2**31 - 1:
            raise MiCloudError("INVALID_REQUEST", "失败项页码参数无效", 400)
        with self._lock:
            task = self._tasks.get(task_id)
            if not task:
                raise MiCloudError("TASK_NOT_FOUND", "备份任务不存在", 404)
            account_id = str(task["accountId"])
        ledger = self._get_ledger(account_id)
        items = ledger.list_failed_items(task_id, include_payload=False, offset=offset)
        total = ledger.count_failed(task_id)
        conflict_count = ledger.count_rebuild_conflicts(task_id)
        next_offset = offset + len(items)
        return {"taskId": task_id, "items": items, "conflictCount": conflict_count,
                "ordinaryCount": max(0, total - conflict_count), "offset": offset,
                "nextOffset": next_offset if items and next_offset < total else None}

    def clear_failed_items(self, task_id: str) -> dict[str, Any]:
        with self._lock:
            task = self._tasks.get(task_id)
            if not task:
                raise MiCloudError("TASK_NOT_FOUND", "备份任务不存在", 404)
            account_id = str(task["accountId"])
            target_dir = str(task.get("targetDir") or "")
            private_eff = (
                str(task.get("privateEffectivePath") or "")
                if (task.get("includePrivateAlbum") or task.get("includePrivateNotes"))
                else ""
            )
            with self._queue_cond:
                active_dirs = self._active_job_dirs_locked()
        purge_target = "" if (target_dir and any(_paths_overlap(target_dir, ad) for ad in active_dirs)) else target_dir
        purge_private = "" if (private_eff and any(_paths_overlap(private_eff, ad) for ad in active_dirs)) else private_eff
        ledger = self._get_ledger(account_id)
        failed_ids = ledger.list_failed_item_ids(task_id, include_conflicts=False)
        removed = ledger.clear_failed_items(task_id)
        if failed_ids and (purge_target or purge_private):
            self._safe_purge_task_staging(
                purge_target,
                purge_private,
                failed_ids=failed_ids,
                shared_normal=True,
                shared_private=True,
                task=task,
            )
        return {"cleared": removed}

    def enqueue_resolve_conflicts(self, task_id: str, actions: Any, default_action: Any = None) -> dict[str, Any]:
        allowed = {"keep_cloud", "keep_local", "keep_both"}
        if actions is None:
            actions = []
        if not isinstance(actions, list) or len(actions) > MAX_REPAIR_ACTIONS:
            raise MiCloudError("REBUILD_INVALID_ACTIONS", "冲突操作参数无效或过多", 400)
        if default_action is not None and (not isinstance(default_action, str) or default_action not in allowed):
            raise MiCloudError("REBUILD_INVALID_ACTIONS", "批量冲突操作无效", 400)
        selected = {}
        for action in actions:
            if not isinstance(action, dict):
                raise MiCloudError("REBUILD_INVALID_ACTIONS", "冲突操作参数无效", 400)
            iid, value = action.get("itemId"), action.get("action")
            if not isinstance(iid, str) or not iid or not isinstance(value, str) or value not in allowed or iid in selected:
                raise MiCloudError("REBUILD_INVALID_ACTIONS", "冲突项或操作无效", 400)
            selected[iid] = value
        with self._lock:
            task = self._tasks.get(task_id)
            if not task:
                raise MiCloudError("TASK_NOT_FOUND", "备份任务不存在", 404)
            if task.get("rebuildPending"):
                raise MiCloudError("REBUILD_PENDING", "请先完成原位重建", 409)
            ledger = self._get_ledger(str(task["accountId"]))
            pending = {row["itemId"]: row for row in ledger.list_rebuild_conflicts(task_id)}
            if not selected.keys() <= pending.keys():
                raise MiCloudError("REBUILD_INVALID_ACTIONS", "冲突项已变化，请刷新后重试", 400)
            if default_action is not None:
                selected = {iid: selected.get(iid, default_action) for iid in pending}
            if not selected or any(value not in pending[iid].get("allowedDecisions", ["keep_local"]) for iid, value in selected.items()):
                raise MiCloudError("REBUILD_INVALID_ACTIONS", "请为冲突项选择适用的处理方式", 400)
            try:
                prepare_conflict_actions(pending, selected)
            except RebuildUserError as exc:
                raise MiCloudError("REBUILD_INVALID_ACTIONS", str(exc), 400) from exc
            return self.enqueue_task(task_id, mode="resolve_conflicts", trigger_type="resolve_conflicts",
                extra={"actions": [{"itemId": iid, "action": action} for iid, action in selected.items()]})

    def open_rebuild_report(self, task_id: str, run_id: str):
        with self._lock:
            task = self._tasks.get(task_id)
            if not task:
                raise MiCloudError("TASK_NOT_FOUND", "备份任务不存在", 404)
            path = self._get_ledger(str(task["accountId"])).get_run_local_only_report(run_id, task_id)
            base = str(task["targetDir"]).rstrip("/") + "/_history/"
            if not isinstance(path, str) or not path.startswith(base) or not re.fullmatch(
                    r"rebuild-local-only-[0-9]{8}-[0-9]{6}\.txt", path[len(base):]):
                raise MiCloudError("REBUILD_REPORT_NOT_FOUND", "文件清单不存在", 404)
            _, host = self.sandbox.normalize_logical_and_host_path(path)
            try:
                st = os.lstat(host)
                if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                    raise MiCloudError("REBUILD_REPORT_NOT_FOUND", "文件清单无法读取", 404)
                fd = os.open(host, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
                try:
                    opened = os.fstat(fd)
                    if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
                            or (opened.st_dev, opened.st_ino) != (st.st_dev, st.st_ino)):
                        raise MiCloudError("REBUILD_REPORT_NOT_FOUND", "文件清单无法读取", 404)
                    stream = os.fdopen(fd, "rb")
                except BaseException:
                    os.close(fd)
                    raise
                return stream, opened.st_size, path[len(base):]
            except OSError as exc:
                raise MiCloudError("REBUILD_REPORT_NOT_FOUND", "文件清单无法读取", 404) from exc

    def get_verify_report(self, task_id: str) -> dict[str, Any]:
        with self._lock:
            task = self._tasks.get(task_id)
            if not task:
                raise MiCloudError("TASK_NOT_FOUND", "备份任务不存在", 404)
            account_id = str(task["accountId"])
        if account_id not in self._accounts_meta:
            return {"taskId": task_id, "report": None}
        report = self._get_ledger(account_id).get_verify_report(task_id, include_items=True)
        return {"taskId": task_id, "report": report}

    def enqueue_verify(self, task_id: str, *, verify_mode: str = "quick") -> dict[str, Any]:
        mode = str(verify_mode or "quick").strip().lower()
        if mode not in VALID_VERIFY_MODES:
            raise MiCloudError("VERIFY_INVALID_MODE", "无效的校验模式（仅支持 quick 或 deep）", 400)
        return self.enqueue_task(task_id, mode="verify", trigger_type="verify", extra={"verifyMode": mode})

    def enqueue_repair(self, task_id: str, actions: list[dict[str, Any]]) -> dict[str, Any]:
        if not isinstance(actions, list) or not actions:
            raise MiCloudError("REPAIR_NO_ACTIONS", "请至少勾选一项要补拉或处理的文件", 400)
        if len(actions) > MAX_REPAIR_ACTIONS:
            raise MiCloudError("REPAIR_TOO_MANY", f"单次补拉最多处理 {MAX_REPAIR_ACTIONS} 项", 400)
        dedup: dict[str, str] = {}
        for entry in actions:
            if not isinstance(entry, dict):
                raise MiCloudError("REPAIR_INVALID_ACTION", "补拉参数格式无效", 400)
            iid = str(entry.get("itemId") or "").strip()
            act = str(entry.get("action") or "").strip().lower()
            if not iid or act not in VALID_REPAIR_ACTIONS:
                raise MiCloudError("REPAIR_INVALID_ACTION", "无效的补拉项或操作类型", 400)
            dedup[iid] = act
        validated = [{"itemId": k, "action": v} for k, v in dedup.items()]
        return self.enqueue_task(task_id, mode="repair", trigger_type="repair", extra={"actions": validated})

    def list_runs(self, *, task_id: str | None = None, limit: int | None = None) -> list[dict[str, Any]]:
        eff_limit = self.get_run_history_limit() if limit is None else max(1, min(int(limit), 200))
        rows: list[dict[str, Any]] = []
        with self._lock:
            account_ids = sorted(self._accounts_meta, reverse=True)
        for aid in account_ids:
            try:
                rows.extend(self._get_ledger(aid).list_runs(task_id=task_id, limit=eff_limit))
            except Exception:
                continue
        # Stable sort keeps account-ID ties and each ledger's rowid-desc order
        # consistent with retention, even for several runs in the same second.
        rows.sort(key=lambda r: r.get("startedAt", 0), reverse=True)
        return rows[:eff_limit]

    # ------------------------------------------------------------------
    # Global Serial Queue & Execution
    # ------------------------------------------------------------------

    def enqueue_task(
        self,
        task_id: str,
        *,
        mode: str = "sync",
        trigger_type: str = "manual",
        extra: dict[str, Any] | None = None,
        retry_failed_only: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise MiCloudError("TASK_NOT_FOUND", "备份任务不存在", 404)
            if task.get("rebuildReviewRequired"):
                raise MiCloudError("REBUILD_REVIEW_REQUIRED", "这是旧版离线样板留下的任务，不能启动或编辑。请保留本地文件并重新创建任务", 409)
            task_name = str(task.get("name") or "")
            task_type = str(task.get("taskType") or "gallery")
            account_id = str(task.get("accountId") or "")
            if account_id not in self._accounts_meta:
                raise MiCloudError(
                    "ACCOUNT_NOT_FOUND",
                    "该任务所属小米账号已移除，请先编辑任务重新绑定账号",
                    404,
                )
            if task.get("rebuildPending"):
                if mode == "retry_failed" and retry_failed_only:
                    return {
                        "queued": False,
                        "skipped": True,
                        "rebuildPending": True,
                        "reason": "rebuild_pending",
                        "taskId": task_id,
                        "mode": "retry_failed",
                    }
                if task.get("lastRunStatus") == "cancelled" and trigger_type in ("schedule", "realtime"):
                    return {"queued": False, "taskId": task_id, "mode": "rebuild_sync", "paused": True}
                if mode in ("sync", "retry_failed"):
                    mode = "rebuild_sync"
                elif mode != "rebuild_sync":
                    raise MiCloudError("REBUILD_PENDING", "请先完成原位重建", 409)
            extra_map = dict(extra or {})
            is_forget_only_repair = mode == "repair" and all(
                str(a.get("action") or "") == "forget" for a in (extra_map.get("actions") or [])
            )
            if mode == "repair":
                ledger = self._get_ledger(account_id)
                if any(ledger.is_rebuild_conflict_pending(task_id, str(a.get("itemId") or ""))
                       for a in extra_map.get("actions") or []):
                    raise MiCloudError("REBUILD_CONFLICT", "请在重建冲突列表中处理该项", 409)
            if mode in ("sync", "retry_failed", "rebuild_sync", "resolve_conflicts") or (mode == "repair" and not is_forget_only_repair):
                priv_eff = (
                    str(task.get("privateEffectivePath") or "")
                    if (task.get("includePrivateAlbum") or task.get("includePrivateNotes"))
                    else ""
                )
                self._assert_no_cross_type_dir_conflict_locked(
                    task_id=task_id,
                    task_type=task_type,
                    target_dir=str(task.get("targetDir") or ""),
                    private_eff=priv_eff,
                )
            with self._queue_cond:
                if self._stop_event.is_set():
                    raise MiCloudError("SERVICE_STOPPING", "服务正在停止，请稍后重试", 503)
                if self._active_job is not None and self._active_job["taskId"] == task_id:
                    return {"queued": False, "alreadyRunning": True, "taskId": task_id}
                for j in self._queue:
                    if j["taskId"] == task_id:
                        return {
                            "queued": False,
                            "alreadyQueued": True,
                            "queuedMode": str(j.get("mode") or "sync"),
                            "taskId": task_id,
                        }
                if mode == "rebuild_sync" and task.get("lastRunStatus") == "cancelled":
                    resumed = dict(task, lastRunStatus="interrupted", lastRunMessage="原位重建待继续")
                    self._persist_task_locked(task_id, resumed, reset_target=False)
                self._queue.append(
                    {
                        "taskId": task_id,
                        "taskName": task_name,
                        "taskType": task_type,
                        "accountId": account_id,
                        "mode": mode,
                        "triggerType": trigger_type,
                        "extra": dict(extra or {}),
                    }
                )
                self._notify_queued(task_id, task_name, mode, task_type)
                self._queue_cond.notify_all()
        return {"queued": True, "taskId": task_id, "mode": mode}

    def stop_task(self, task_id: str) -> dict[str, Any]:
        stopped = False
        removed_modes: list[str] = []
        stopping_rebuild = False
        with self._lock:
            with self._queue_cond:
                self._pending_realtime_tasks.discard(task_id)
                kept: collections.deque[dict[str, Any]] = collections.deque()
                for j in self._queue:
                    if j["taskId"] == task_id:
                        removed_modes.append(str(j.get("mode") or "sync"))
                        stopped = True
                    else:
                        kept.append(j)
                self._queue = kept
                if self._active_job is not None and self._active_job["taskId"] == task_id:
                    self._active_job["cancel"].set()
                    stopping_rebuild = self._active_job["mode"] == "rebuild_sync"
                    stopped = True
            if stopping_rebuild or "rebuild_sync" in removed_modes:
                task = self._tasks.get(task_id)
                if task and task.get("rebuildPending"):
                    task["lastRunStatus"] = "cancelled"
                    task["lastRunMessage"] = "原位重建已停止，重新运行任务可以继续。"
                    self._save_config_locked()
        for rm in removed_modes:
            self._notify_remove(task_id, rm)
        return {"stopped": stopped}

    def run_next_job_sync(self) -> bool:
        """Execute a single queued job synchronously (used by worker thread and tests)."""
        with self._lock:
            with self._queue_cond:
                if self._stop_event.is_set() or not self._queue or self._active_job is not None:
                    return False
                job = self._queue.popleft()
                cancel_ev = threading.Event()
                raw_task = self._tasks.get(str(job["taskId"]))
                task_snapshot = copy.deepcopy(raw_task) if raw_task is not None else None
                active_roots = tuple(_task_root_paths(task_snapshot)) if task_snapshot is not None else ()
                init_phase = (
                    "verifying"
                    if job["mode"] == "verify"
                    else "repairing"
                    if job["mode"] == "repair"
                    else "preparing"
                )
                self._active_job = {
                    "taskId": job["taskId"],
                    "taskName": str(job.get("taskName") or ""),
                    "taskType": str(job.get("taskType") or "gallery"),
                    "accountId": str(job.get("accountId") or ""),
                    "mode": job["mode"],
                    "triggerType": job["triggerType"],
                    "extra": dict(job.get("extra") or {}),
                    "taskSnapshot": task_snapshot,
                    "activeRoots": active_roots,
                    "cancel": cancel_ev,
                    "progress": {
                        "phase": init_phase,
                        "mode": job["mode"],
                        "currentFile": "",
                        "downloaded": 0,
                        "skipped": 0,
                        "failed": 0,
                        "bytes": 0,
                        "processed": 0,
                        "totalItems": None,
                        "percent": None,
                    },
                }
        final_status = "failed"
        followup_tid: str | None = None
        try:
            final_status = self._execute_job(
                job["taskId"],
                job["mode"],
                job["triggerType"],
                cancel_ev,
                extra=job.get("extra") or {},
                task_snapshot=task_snapshot,
            )
        finally:
            with self._queue_cond:
                self._active_job = None
                tid = str(job["taskId"])
                if tid in self._pending_realtime_tasks:
                    self._pending_realtime_tasks.discard(tid)
                    if (
                        not self._stop_event.is_set()
                        and not cancel_ev.is_set()
                        and final_status not in ("cancelled", "auth_expired", "e2ee_required")
                    ):
                        followup_tid = tid
                self._queue_cond.notify_all()
        if followup_tid:
            should_enqueue = False
            with self._lock:
                t = self._tasks.get(followup_tid)
                aid = str(t.get("accountId") or "") if t else ""
                meta = self._accounts_meta.get(aid) if aid else None
                if (
                    t is not None
                    and meta is not None
                    and str(meta.get("status") or "ok") != "auth_expired"
                    and bool(t.get("enabled", True))
                    and bool(t.get("realtimeEnabled", False))
                ):
                    should_enqueue = True
            if should_enqueue:
                try:
                    self.enqueue_task(followup_tid, mode="sync", trigger_type="realtime")
                except MiCloudError as exc:
                    self._record_auto_trigger_block(followup_tid, "realtime", exc)
        return True

    def _update_progress(self, **kwargs: Any) -> None:
        with self._queue_cond:
            if self._active_job is not None:
                self._active_job["progress"].update(kwargs)
                snap = dict(self._active_job["progress"])
                tid = str(self._active_job["taskId"])
                tname = str(self._active_job.get("taskName") or "")
                ttype = str(self._active_job.get("taskType") or "gallery")
                mode = str(self._active_job.get("mode") or "sync")
            else:
                return
        phase = str(snap.get("phase") or "")
        scan_label_map = {
            "gallery": "正在扫描云端相册",
            "recorder": "正在扫描云端录音",
            "drive": "正在扫描云盘目录树",
            "note": "正在扫描云笔记与待办",
            "contact": "正在拉取云端通讯录",
            "sms": "正在扫描云端短信",
            "calllog": "正在拉取云端通话记录",
        }
        scan_label = scan_label_map.get(ttype, "正在扫描云端数据")
        stage_map = {
            "preparing": "正在准备",
            "scanning": scan_label,
            "downloading": "正在下载备份",
            "verifying": "正在校验本地文件",
            "repairing": "正在补拉异常文件",
            "rebuilding": "正在核对本地文件",
            "local_only": "正在整理仅本地文件清单",
            "resolve_conflicts": "正在处理重建冲突",
        }
        cur_file = str(snap.get("currentFile") or "")
        processed = snap.get("processed")
        total = snap.get("totalItems")
        count_part = f"（{processed}/{total}）" if isinstance(total, int) and total > 0 else ""
        if phase == "verifying":
            detail = f"正在校验 {cur_file or '文件'}{count_part}"
        elif phase == "repairing":
            detail = f"正在补拉 {cur_file or '文件'}{count_part}"
        elif phase == "scanning":
            detail = f"{scan_label}{count_part}"
        elif phase in ("rebuilding", "resolve_conflicts", "local_only"):
            detail = f"{stage_map[phase]}{('：' + cur_file) if cur_file else ''}{count_part}"
        else:
            detail = (
                f"{cur_file or stage_map.get(phase, '准备中')}{count_part} · "
                f"新增 {snap.get('downloaded', 0)} / 跳过 {snap.get('skipped', 0)} / 失败 {snap.get('failed', 0)}"
            )
        raw_pct = snap.get("percent")
        pct = float(raw_pct) if isinstance(raw_pct, (int, float)) else None
        self._notify_running(
            tid,
            tname,
            mode,
            task_type=ttype,
            stage=stage_map.get(phase, "执行中"),
            detail=detail,
            percent=pct,
        )

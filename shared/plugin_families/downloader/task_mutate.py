"""Task mutation and bulk action mixin for DownloadBackend."""

from __future__ import annotations

import copy
import logging
import re
from http import HTTPStatus
from typing import Any

from shared.plugin_runtime.security_io import SecurityBoundaryError, atomic_write_private_bytes

from .validation import (
    MAX_BATCH_ITEMS,
    MOTRIX_BTIH_WATCH_PREFIX,
    MOTRIX_FOLLOWUP_WATCH_TTL_SEC,
    PENDING_TAG_PREFIX,
    _dl_log,
    _extract_btih_hex,
    _is_engine_unreachable_exc,
    _path_present,
)


class DownloadTaskMutateMixin:
    """Pause, resume, delete, and bulk task mutations."""

    def mutate_task(
        self,
        *,
        task_id: str,
        action: str,
        delete_with_files: bool = False,
        expected_completed: bool | None = None,
    ) -> dict[str, Any]:
        if action not in ("pause", "resume", "delete", "verify_complete"):
            raise SecurityBoundaryError("INVALID_ACTION", "不支持的下载任务操作", int(HTTPStatus.BAD_REQUEST))

        # Multiple local records may refer to one active engine task. Removing
        # only a record must not report that its shared files were cleaned up.
        skipped_cleanup = {"fileCleanupSkipped": True} if delete_with_files else {}
        with self._lock:
            had_task_before = any(t["id"] == task_id for t in self._state["tasks"])
            pre_state = copy.deepcopy(self._state)
            pre_cleanup_ids: set[str] = set()
            try:
                dirty_active = self._resolve_active_pending_tasks_locked(cleanup_ids=pre_cleanup_ids)
                dirty_cancel = self._reconcile_cancelled_pending_locked(
                    poll_unresolved=False, cleanup_ids=pre_cleanup_ids
                )
                if dirty_active or dirty_cancel:
                    self._persist_locked()
            except Exception:
                self._state = pre_state
                raise
            self._purge_task_artifacts_locked(pre_cleanup_ids)

            task = next((t for t in self._state["tasks"] if t["id"] == task_id), None)
            if task is None:
                if had_task_before and action == "delete":
                    return {"ok": True, "deletedTaskId": task_id, **skipped_cleanup}
                if had_task_before:
                    raise SecurityBoundaryError(
                        "DUPLICATE_DOWNLOAD_TASK",
                        "该下载任务已与队列中既有种子合并",
                        int(HTTPStatus.CONFLICT),
                    )
                raise SecurityBoundaryError("TASK_NOT_FOUND", "下载任务不存在", int(HTTPStatus.NOT_FOUND))
            if (action == "delete" and delete_with_files and expected_completed is not None
                    and expected_completed != bool(task.get("serverConfirmedCompleted"))):
                raise SecurityBoundaryError(
                    "DELETE_SCOPE_CHANGED", "下载状态已变化，请重新确认要清理的文件", int(HTTPStatus.CONFLICT),
                )
            gid = str(task.get("engineGid") or "")
            if gid.startswith(PENDING_TAG_PREFIX):
                resolver = getattr(self.driver, "resolve_pending_gid", None)
                if callable(resolver):
                    if action == "delete":
                        try:
                            resolved_gid = str(resolver(gid) or "")
                        except Exception:
                            resolved_gid = gid
                    else:
                        resolved_gid = str(resolver(gid) or "")
                    if resolved_gid and resolved_gid != gid:
                        if any(
                            t["id"] != task_id and str(t.get("engineGid") or "") == resolved_gid
                            for t in self._state["tasks"]
                        ):
                            dup_prev = copy.deepcopy(self._state)
                            try:
                                self._state["tasks"] = [t for t in self._state["tasks"] if t["id"] != task_id]
                                self._persist_locked()
                                self._bump_task_mutation_locked(task_id, deleted=True)
                            except Exception:
                                self._state = dup_prev
                                raise
                            self._delete_task_artifacts_locked(task_id)
                            if action == "delete":
                                return {"ok": True, "deletedTaskId": task_id, **skipped_cleanup}
                            raise SecurityBoundaryError(
                                "DUPLICATE_DOWNLOAD_TASK",
                                "该下载任务已与队列中既有种子合并",
                                int(HTTPStatus.CONFLICT),
                            )
                        gid_prev = copy.deepcopy(self._state)
                        try:
                            task["engineGid"] = resolved_gid
                            self._persist_locked()
                            self._bump_task_mutation_locked(task_id)
                        except Exception:
                            self._state = gid_prev
                            raise
                        gid = resolved_gid

            if action in ("pause", "resume", "verify_complete") and not gid.startswith(PENDING_TAG_PREFIX):
                resolve_followed = getattr(self.driver, "resolve_followed_task", None)
                task_btih = _extract_btih_hex(str(task.get("sourceUri") or ""))
                if callable(resolve_followed) and task_btih:
                    other_gids = {
                        str(t.get("engineGid") or "")
                        for t in self._state["tasks"]
                        if t["id"] != task_id and str(t.get("engineGid") or "")
                    }
                    new_gid, superseded = resolve_followed(
                        gid,
                        info_hash=task_btih,
                        exclude_task_ids=other_gids,
                    )
                    if new_gid and new_gid != gid:
                        gid_prev = copy.deepcopy(self._state)
                        try:
                            task["engineGid"] = new_gid
                            self._persist_locked()
                            self._bump_task_mutation_locked(task_id)
                        except Exception:
                            self._state = gid_prev
                            raise
                        gid = new_gid
                    for sup_id in superseded:
                        if sup_id and sup_id != gid and sup_id not in other_gids:
                            try:
                                self.driver.apply_action(sup_id, "delete")
                                self._record_engine_list_change_locked({sup_id})
                            except Exception:
                                pass

            if action == "pause":
                if task.get("serverConfirmedCompleted"):
                    raise SecurityBoundaryError(
                        "TASK_ALREADY_COMPLETED",
                        "已完成落盘核验的下载任务不可暂停",
                        int(HTTPStatus.CONFLICT),
                    )
                self.driver.apply_action(gid, "pause")
                prev_state = copy.deepcopy(self._state)
                try:
                    task["category"] = "stopped"
                    task["status"] = "paused"
                    task["downloadSpeedText"] = "0 B/s"
                    task["uploadSpeedText"] = "0 B/s"
                    task["etaText"] = "已手动暂停"
                    self._persist_locked()
                    self._bump_task_mutation_locked(task_id)
                except Exception:
                    self._state = prev_state
                    raise
                return {"ok": True, "task": self._public_task_view(task)}

            if action == "resume":
                self.driver.apply_action(gid, "resume")
                prev_state = copy.deepcopy(self._state)
                try:
                    if not task.get("serverConfirmedCompleted"):
                        task["category"] = "downloading"
                        task["status"] = "confirming" if int(task.get("percent", 0)) >= 100 else "transferring"
                        task["etaText"] = "已恢复传输队列"
                    self._persist_locked()
                    self._bump_task_mutation_locked(task_id)
                except Exception:
                    self._state = prev_state
                    raise
                return {"ok": True, "task": self._public_task_view(task)}

            if action == "verify_complete":
                if task.get("serverConfirmedCompleted"):
                    return {"ok": True, "task": self._public_task_view(task)}
                engine_state = self.driver.query_task_completion(gid)
                prev_task = copy.deepcopy(task)
                try:
                    self._verify_and_finalize_task_locked(task, engine_state)
                    self._persist_locked()
                    self._bump_task_mutation_locked(task_id)
                except Exception:
                    task.clear()
                    task.update(prev_task)
                    if not prev_task.get("serverConfirmedCompleted"):
                        self._delete_task_verified_stats_locked(str(prev_task.get("id") or ""))
                    raise
                return {"ok": True, "task": self._public_task_view(task)}

            # action == "delete"
            fcl_prev = copy.deepcopy(self._state)
            fcl_cleanup_ids: set[str] = set()
            try:
                if self._reconcile_pending_file_cleanup_locked(cleanup_ids=fcl_cleanup_ids):
                    self._persist_locked()
            except Exception:
                self._state = fcl_prev
                raise
            self._purge_task_artifacts_locked(fcl_cleanup_ids)

            other_active_tasks = [t for t in self._state["tasks"] if t["id"] != task_id]
            if not gid.startswith(PENDING_TAG_PREFIX) and any(
                str(t.get("engineGid") or "") == gid for t in other_active_tasks
            ):
                dup_del_prev = copy.deepcopy(self._state)
                try:
                    self._state["tasks"] = other_active_tasks
                    self._persist_locked()
                    self._bump_task_mutation_locked(task_id, deleted=True)
                except Exception:
                    self._state = dup_del_prev
                    raise
                self._delete_task_artifacts_locked(task_id)
                return {"ok": True, "deletedTaskId": task_id, **skipped_cleanup}

            pending_hashes = self._pending_source_hashes(other_active_tasks)
            if gid.startswith(PENDING_TAG_PREFIX) or pending_hashes:
                self._check_cancel_capacity_locked()
                cancelled_list = list(self._state.get("cancelledPending") or [])
                cancel_entry: dict[str, Any] = {
                    "id": task_id,
                    "pendingGid": gid if gid.startswith(PENDING_TAG_PREFIX) else f"{PENDING_TAG_PREFIX}resolved-{task_id}",
                    "savePath": task["savePath"],
                    "name": task["name"],
                    "createdAtNs": int(task.get("createdAtNs") or 0),
                    "preexistingTarget": task.get("preexistingTarget"),
                    "serverConfirmedCompleted": bool(task.get("serverConfirmedCompleted")),
                    "percent": int(task.get("percent") or 0),
                    "deleteWithFiles": bool(delete_with_files),
                    "cancelledAt": int(self.wall_clock()),
                }
                wrote_cleanup_manifest = delete_with_files and not task.get("serverConfirmedCompleted")
                if gid.startswith(PENDING_TAG_PREFIX):
                    if wrote_cleanup_manifest:
                        # Only an unresolved GID needs permission for a first capture.
                        atomic_write_private_bytes(self._task_cleanup_manifest_file(task_id), b'{"capturePending":true}\n')
                else:
                    cancel_entry["resolvedGid"] = gid
                    can_stop = None not in pending_hashes and gid.lower() not in pending_hashes
                    if not task.get("serverConfirmedCompleted") and (wrote_cleanup_manifest or can_stop):
                        try:
                            observed = self.driver.query_task_completion(gid)
                        except KeyError:
                            observed = {"engineMissing": True}
                        if wrote_cleanup_manifest:
                            if expected_completed is False and observed.get("engineCompleted"):
                                raise SecurityBoundaryError("DELETE_SCOPE_CHANGED", "下载引擎已完成，请重新确认", 409)
                            manifest = self._capture_cancel_manifest(task, observed)
                        if can_stop:
                            stopped = self._stopped_cancel_state(gid, observed)
                            if wrote_cleanup_manifest:
                                if expected_completed is False and stopped.get("engineCompleted"):
                                    raise SecurityBoundaryError("DELETE_SCOPE_CHANGED", "下载引擎已完成，请重新确认", 409)
                                manifest = self._narrow_cancel_scope(manifest, stopped)
                        if wrote_cleanup_manifest:
                            try:
                                self._save_task_cleanup_manifest_locked(task_id, manifest)
                            except (OSError, SecurityBoundaryError) as exc:
                                cancel_entry["deleteWithFiles"] = False
                                _dl_log(self.provider_id, logging.WARNING, "cancel_scope_not_saved_files_kept",
                                        persist=True, task_id=task_id, exc_type=type(exc).__name__)
                del_prev = copy.deepcopy(self._state)
                try:
                    self._state["cancelledPending"] = [*cancelled_list, cancel_entry]
                    self._state["tasks"] = other_active_tasks
                    self._persist_locked()
                    self._bump_task_mutation_locked(task_id, deleted=True)
                except Exception:
                    self._state = del_prev
                    if wrote_cleanup_manifest:
                        self._unlink_unused_artifact(self._task_cleanup_manifest_file(task_id))
                    raise
                self._wake_reconciler.set()
                if not delete_with_files:
                    self._delete_task_artifacts_locked(task_id)
                return {"ok": True, "deletedTaskId": task_id, "deferredEngineCancel": True,
                        **({} if cancel_entry["deleteWithFiles"] else skipped_cleanup)}

            task_btih = _extract_btih_hex(str(task.get("sourceUri") or ""))
            other_active_gids = {
                str(t.get("engineGid") or "")
                for t in other_active_tasks
                if str(t.get("engineGid") or "")
            }
            find_related = getattr(self.driver, "find_related_task_ids", None)
            try:
                _, host_save_dir = self.sandbox.normalize_logical_and_host_path(str(task.get("savePath") or ""))
            except Exception:
                host_save_dir = None

            target_engine_ids: list[str]
            if callable(find_related):
                target_engine_ids = [
                    tid
                    for tid in find_related(
                        gid,
                        info_hash=task_btih,
                        source_uri=str(task.get("sourceUri") or ""),
                        host_save_dir=host_save_dir,
                        exclude_task_ids=other_active_gids,
                    )
                    if tid and tid not in other_active_gids
                ]
                if not target_engine_ids and gid and gid not in other_active_gids:
                    target_engine_ids = [gid]
            else:
                target_engine_ids = [gid] if gid else []

            watch_gid = (f"{MOTRIX_BTIH_WATCH_PREFIX}{task_btih}"
                         if self.provider_id == "motrix" and callable(find_related) and task_btih
                         and not task.get("serverConfirmedCompleted") else "")
            if watch_gid:
                # Already under the task lock. Replacing a superseded watch of the
                # same hash consumes no extra slot, but never inherits its files.
                self._check_cancel_capacity_locked(replacing=watch_gid)
                other_watches = [c for c in self._state["cancelledPending"] if c.get("pendingGid") != watch_gid]

            pre_delete_manifest: dict[str, Any] = {}
            if delete_with_files and not task.get("serverConfirmedCompleted"):
                for target_gid in target_engine_ids:
                    try:
                        queried = self._cancel_manifest(task, target_gid)
                        pre_delete_manifest = self._merge_cleanup_manifests(pre_delete_manifest, queried)
                    except Exception as exc:
                        if isinstance(exc, SecurityBoundaryError) or _is_engine_unreachable_exc(exc):
                            raise
                fallback_ih = task_btih or (gid.lower() if re.fullmatch(r"[0-9a-fA-F]{40}", gid) else "")
                if fallback_ih and not pre_delete_manifest.get("infoHash"):
                    pre_delete_manifest = {**pre_delete_manifest, "infoHash": fallback_ih}

            if expected_completed is False and pre_delete_manifest.get("engineCompleted"):
                raise SecurityBoundaryError(
                    "DELETE_SCOPE_CHANGED", "下载引擎已完成，请刷新后重新确认，或取消勾选文件清理",
                    int(HTTPStatus.CONFLICT),
                )

            removed_engine_ids: set[str] = set()
            for target_gid in target_engine_ids:
                self.driver.apply_action(target_gid, "delete")
                removed_engine_ids.add(target_gid)

            defer_to_watch = False
            if callable(find_related) and task_btih:
                try:
                    extra_strays = [sid for sid in find_related("", info_hash=task_btih, exclude_task_ids=other_active_gids)
                                    if sid and sid not in removed_engine_ids and sid not in other_active_gids]
                except Exception:
                    if not watch_gid:
                        raise
                    extra_strays = []
                    defer_to_watch = True
                if extra_strays and watch_gid:
                    # The primary record is gone. A newly materialized BT task cannot
                    # turn that irreversible action into a 409. The durable watcher
                    # must freeze its manifest before applying either file list.
                    defer_to_watch = True
                else:
                    for stray_gid in extra_strays:
                        self.driver.apply_action(stray_gid, "delete")
                        removed_engine_ids.add(stray_gid)

            if removed_engine_ids:
                self._record_engine_list_change_locked(removed_engine_ids)

            del_prev = copy.deepcopy(self._state)
            del_cleanup_ids: set[str] = set()
            had_cm_before = _path_present(self._task_cleanup_manifest_file(task_id))
            try:
                if delete_with_files:
                    if defer_to_watch:
                        self._save_task_cleanup_manifest_locked(task_id, pre_delete_manifest)
                    else:
                        self._enqueue_pending_file_cleanup_locked(task, pre_delete_manifest)
                self._state["tasks"] = other_active_tasks
                if watch_gid:
                    del_cleanup_ids.update(str(c.get("id") or "") for c in self._state["cancelledPending"]
                                           if c.get("pendingGid") == watch_gid)
                    now_watch = int(self.wall_clock())
                    self._state["cancelledPending"] = [*other_watches, {
                        "id": task_id,
                        "pendingGid": watch_gid,
                        "savePath": task["savePath"],
                        "name": task["name"],
                        "createdAtNs": int(task.get("createdAtNs") or 0),
                        "preexistingTarget": task.get("preexistingTarget"),
                        "serverConfirmedCompleted": False,
                        "percent": int(task.get("percent") or 0),
                        "deleteWithFiles": bool(delete_with_files),
                        "watchCleanupPending": defer_to_watch and delete_with_files,
                        "cancelledAt": now_watch,
                        "expiresAt": now_watch + MOTRIX_FOLLOWUP_WATCH_TTL_SEC,
                    }]
                else:
                    self._reconcile_cancelled_pending_locked(poll_unresolved=False, cleanup_ids=del_cleanup_ids)
                self._persist_locked()
                self._bump_task_mutation_locked(task_id, deleted=True)
            except Exception:
                self._state = del_prev
                if not had_cm_before:
                    self._delete_task_cleanup_manifest_locked(task_id)
                raise

            if watch_gid:
                self._wake_reconciler.set()

            _dl_log(
                self.provider_id,
                logging.INFO,
                "download_task_deleted",
                task_id=task_id,
                delete_with_files=bool(delete_with_files),
                engine_targets=len(removed_engine_ids),
            )

            if defer_to_watch:
                self._purge_task_artifacts_locked(del_cleanup_ids)
                return {"ok": True, "deletedTaskId": task_id, "deferredEngineCancel": True,
                        "deferredFileCleanup": bool(delete_with_files)}
            if not delete_with_files:
                del_cleanup_ids.add(task_id)
                self._purge_task_artifacts_locked(del_cleanup_ids)
                return {"ok": True, "deletedTaskId": task_id}

            kept = self._cleanup_task_files_locked(task, pre_delete_manifest)
            if kept is not None:
                prev_fcl = list(self._state.get("pendingFileCleanup") or [])
                self._state["pendingFileCleanup"] = [
                    f for f in prev_fcl if str(f.get("id") or "") != task_id
                ]
                try:
                    self._persist_locked()
                except Exception:
                    self._state["pendingFileCleanup"] = prev_fcl
                    self._purge_task_artifacts_locked(del_cleanup_ids)
                    return {"ok": True, "deletedTaskId": task_id, "deferredFileCleanup": True}
                del_cleanup_ids.add(task_id)
                self._purge_task_artifacts_locked(del_cleanup_ids)
                return {"ok": True, "deletedTaskId": task_id, **({"unverifiedFilesKept": kept} if kept else {})}
            self._purge_task_artifacts_locked(del_cleanup_ids)
            return {"ok": True, "deletedTaskId": task_id, "deferredFileCleanup": True}

    def bulk_mutate_tasks(self, *, task_ids: list[Any], action: str) -> dict[str, Any]:
        if action not in ("pause", "resume"):
            raise SecurityBoundaryError(
                "INVALID_ACTION",
                "批量操作仅支持 pause 或 resume",
                int(HTTPStatus.BAD_REQUEST),
            )
        if not isinstance(task_ids, list) or len(task_ids) == 0:
            raise SecurityBoundaryError("INVALID_BATCH_SIZE", "批量操作的任务列表不能为空", int(HTTPStatus.BAD_REQUEST))
        deduped_ids: list[str] = []
        seen: set[str] = set()
        for raw_id in task_ids:
            if not isinstance(raw_id, str) or not raw_id.strip():
                raise SecurityBoundaryError("INVALID_TASK_ID", "任务标识必须为非空字符串", int(HTTPStatus.BAD_REQUEST))
            tid = raw_id.strip()
            if tid not in seen:
                seen.add(tid)
                deduped_ids.append(tid)
        if len(deduped_ids) > MAX_BATCH_ITEMS:
            raise SecurityBoundaryError(
                "BATCH_LIMIT_EXCEEDED",
                f"单次批量操作最多支持 {MAX_BATCH_ITEMS} 个任务",
                int(HTTPStatus.BAD_REQUEST),
            )
        results: list[dict[str, Any]] = []
        updated_tasks: list[dict[str, Any]] = []
        for tid in deduped_ids:
            try:
                res = self.mutate_task(task_id=tid, action=action)
            except SecurityBoundaryError as exc:
                results.append(
                    {
                        "taskId": tid,
                        "ok": False,
                        "error": exc.message,
                        "errorCode": exc.code,
                    }
                )
            else:
                task_view = res.get("task")
                if isinstance(task_view, dict):
                    updated_tasks.append(task_view)
                results.append({"taskId": tid, "ok": True, **({"task": task_view} if isinstance(task_view, dict) else {})})
        succeeded = sum(1 for r in results if r.get("ok"))
        return {
            "ok": True,
            "action": action,
            "succeededCount": succeeded,
            "failedCount": len(results) - succeeded,
            "tasks": updated_tasks,
            "results": results,
        }

"""Lock-free engine reconciliation, verification, and speed schedule mixin."""

from __future__ import annotations

import copy
import inspect
import logging
import os
import stat
import time
from collections.abc import Callable
from http import HTTPStatus
from pathlib import Path
from typing import Any

from shared.plugin_runtime.security_io import SecurityBoundaryError

from .manifest import (
    _format_bytes_compact,
    _format_speed_compact,
    _is_unmodified_preexisting_entry,
    _verify_engine_manifest_on_disk,
)
from .validation import (
    ENGINE_TASK_ERRORS,
    PENDING_TAG_PREFIX,
    _default_speed_schedule,
    _dl_log,
    _extract_btih_hex,
    _is_engine_unreachable_exc,
    _safe_finite_float,
    _safe_int,
)


class DownloadReconcileMixin:
    """Background & on-demand task reconciliation and weekly speed schedule evaluation."""

    def _verify_and_finalize_task_locked(self, task: dict[str, Any], engine_state: dict[str, Any]) -> None:
        _, host_save_dir = self.sandbox.normalize_logical_and_host_path(task["savePath"])
        if not isinstance(engine_state, dict) or not bool(engine_state.get("engineCompleted")):
            raise SecurityBoundaryError(
                "ENGINE_NOT_COMPLETED",
                "下载引擎尚未完成全部数据分片接收，拒绝标记为已完成",
                int(HTTPStatus.CONFLICT),
            )
        engine_total = _safe_int(engine_state.get("totalBytes"), 0)
        if engine_total <= 0:
            raise SecurityBoundaryError(
                "ENGINE_MANIFEST_INVALID",
                "下载引擎未报告有效的已完成总字节数",
                int(HTTPStatus.CONFLICT),
            )
        verified_total, verified_rel_paths = _verify_engine_manifest_on_disk(
            host_save_dir,
            list(engine_state.get("files") or []),
        )
        if verified_total != engine_total:
            raise SecurityBoundaryError(
                "PAYLOAD_SIZE_MISMATCH",
                f"落盘清单总大小 ({verified_total} B) 与引擎报告总大小 ({engine_total} B) 不一致",
                int(HTTPStatus.CONFLICT),
            )
        expected_sz = int(task.get("expectedBytes") or 0)
        if expected_sz > 0 and verified_total != expected_sz:
            raise SecurityBoundaryError(
                "PAYLOAD_SIZE_MISMATCH",
                f"落盘文件大小 ({verified_total} B) 与预期 ({expected_sz} B) 不一致",
                int(HTTPStatus.CONFLICT),
            )

        save_root = host_save_dir.resolve()
        created_at_ns = int(task.get("createdAtNs") or 0)
        preexisting_entries, snapshot_complete = self._load_task_snapshot_locked(task)
        preexisting = task.get("preexistingTarget")
        verified_file_stats: dict[str, list[int]] = {}
        for rel_verified in verified_rel_paths:
            try:
                lst_item = os.lstat(save_root / Path(rel_verified))
            except OSError as exc:
                raise SecurityBoundaryError(
                    "PAYLOAD_NOT_ON_DISK",
                    "目标文件状态校验失败或已从磁盘移除，拒绝标记为已完成",
                    int(HTTPStatus.CONFLICT),
                ) from exc
            if stat.S_ISLNK(lst_item.st_mode) or not stat.S_ISREG(lst_item.st_mode):
                raise SecurityBoundaryError(
                    "NON_REGULAR_PAYLOAD",
                    "下载落盘目标不是常规文件，拒绝标记为已完成",
                    int(HTTPStatus.CONFLICT),
                )
            if _is_unmodified_preexisting_entry(
                rel_verified,
                lst_item,
                preexisting_entries=preexisting_entries,
                snapshot_complete=snapshot_complete,
                legacy_preexisting_target=preexisting if isinstance(preexisting, dict) else None,
                task_name=str(task.get("name") or ""),
                created_at_ns=created_at_ns,
            ):
                raise SecurityBoundaryError(
                    "PREEXISTING_FILE_UNMODIFIED",
                    "目标路径存在创建任务前的同名旧文件且未被引擎更新，拒绝误判为已完成",
                    int(HTTPStatus.CONFLICT),
                )
            verified_file_stats[rel_verified] = [
                int(lst_item.st_size),
                int(lst_item.st_mtime_ns),
                int(lst_item.st_ino),
            ]

        excluded = []
        for path in engine_state.get("unselectedPaths") or []:
            full = save_root / path
            if full.is_relative_to(save_root) and ".." not in full.parts:
                excluded.append(full.relative_to(save_root).as_posix())
        if not self._save_task_verified_stats_locked(str(task["id"]), verified_file_stats, excluded):
            task["needsLiveExclusions"] = True
        task.pop("verifiedFiles", None)
        task.pop("verifiedFileStats", None)
        task["sizeText"] = _format_bytes_compact(verified_total)
        task["expectedBytes"] = verified_total
        task["totalBytes"] = verified_total
        task["downloadedBytes"] = verified_total
        task["downloadedSizeText"] = _format_bytes_compact(verified_total)
        task["percent"] = 100
        task["serverConfirmedCompleted"] = True
        task["status"] = "completed"
        task["category"] = "completed"
        task["engineStatus"] = str(engine_state.get("status") or "").lower()
        task["downloadSpeedText"] = "0 B/s"
        task["uploadSpeedText"] = _format_speed_compact(max(0, _safe_int(engine_state.get("uploadSpeed"), 0)))
        task["etaText"] = "已完成落盘校验"
        task["peersText"] = ""

    def _resolve_active_pending_tasks_locked(self, *, cleanup_ids: set[str] | None = None) -> bool:
        resolver = getattr(self.driver, "resolve_pending_gid", None)
        if not callable(resolver):
            return False
        seen_resolved_gids: set[str] = {
            str(t.get("engineGid") or "")
            for t in self._state["tasks"]
            if str(t.get("engineGid") or "") and not str(t.get("engineGid") or "").startswith(PENDING_TAG_PREFIX)
        }
        deduped_rev: list[dict[str, Any]] = []
        dirty = False
        tasks_list = self._state["tasks"]
        for idx in range(len(tasks_list) - 1, -1, -1):
            task = tasks_list[idx]
            if task.get("serverConfirmedCompleted"):
                deduped_rev.append(task)
                continue
            gid = str(task.get("engineGid") or "")
            if gid.startswith(PENDING_TAG_PREFIX):
                try:
                    resolved_gid = str(resolver(gid) or "")
                except Exception as exc:
                    if _is_engine_unreachable_exc(exc):
                        deduped_rev.extend(tasks_list[idx::-1])
                        break
                    resolved_gid = gid
                if resolved_gid and resolved_gid != gid:
                    if resolved_gid in seen_resolved_gids:
                        tid = str(task.get("id") or "")
                        if cleanup_ids is not None:
                            if tid:
                                cleanup_ids.add(tid)
                        else:
                            self._delete_task_artifacts_locked(tid)
                        dirty = True
                        continue
                    task["engineGid"] = resolved_gid
                    seen_resolved_gids.add(resolved_gid)
                    dirty = True
            deduped_rev.append(task)
        if dirty:
            deduped_rev.reverse()
            self._state["tasks"] = deduped_rev
        return dirty

    def _bump_task_mutation_locked(self, task_id: str | None = None, *, deleted: bool = False) -> None:
        self._mutation_gen += 1
        if task_id:
            if deleted:
                self._task_mutation_gen.pop(task_id, None)
                self._task_reconcile_seq.pop(task_id, None)
            else:
                self._task_mutation_gen[task_id] = self._mutation_gen

    def _record_engine_list_change_locked(self, removed_engine_ids: set[str] | None = None) -> None:
        self._engine_list_rev += 1
        rev = self._engine_list_rev
        if removed_engine_ids:
            normalized_removed = {str(gid or "").strip() for gid in removed_engine_ids if str(gid or "").strip()}
            for gid in normalized_removed:
                self._recent_deleted_engine_ids.pop(gid, None)
                self._recent_deleted_engine_ids[gid] = rev
            if len(self._recent_deleted_engine_ids) > 256:
                excess = len(self._recent_deleted_engine_ids) - 256
                for old_key in list(self._recent_deleted_engine_ids.keys())[:excess]:
                    self._recent_deleted_engine_ids.pop(old_key, None)
            if isinstance(self._last_prefetched_tasks, list):
                self._last_prefetched_tasks = [
                    item
                    for item in self._last_prefetched_tasks
                    if not (isinstance(item, dict) and str(item.get("id") or "").strip() in normalized_removed)
                ]

    def _filter_recently_deleted_engine_tasks_locked(
        self,
        tasks: list[dict[str, Any]] | None,
        since_rev: int,
    ) -> list[dict[str, Any]] | None:
        if not isinstance(tasks, list) or not self._recent_deleted_engine_ids:
            return tasks
        stale_ids = {
            gid
            for gid, del_rev in self._recent_deleted_engine_ids.items()
            if del_rev > since_rev
        }
        if not stale_ids:
            return tasks
        return [
            item
            for item in tasks
            if not (isinstance(item, dict) and str(item.get("id") or "").strip() in stale_ids)
        ]

    @staticmethod
    def _accepts_kwarg(fn: Callable[..., Any], kwarg_name: str) -> bool:
        try:
            sig = inspect.signature(fn)
        except (TypeError, ValueError):
            return False
        for param in sig.parameters.values():
            if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == kwarg_name:
                return True
        return False

    def _capture_reconcile_snapshot_locked(self) -> dict[str, Any]:
        self._reconcile_seq += 1
        reconcile_seq = self._reconcile_seq
        engine_list_rev = self._engine_list_rev
        tasks = self._state.get("tasks") or []
        all_gids_by_task_id: dict[str, str] = {}
        incomplete_tasks: list[dict[str, Any]] = []
        for t in tasks:
            tid = str(t.get("id") or "")
            gid = str(t.get("engineGid") or "")
            if tid:
                all_gids_by_task_id[tid] = gid
            if t.get("serverConfirmedCompleted"):
                continue
            if not gid:
                continue
            incomplete_tasks.append(
                {
                    "id": tid,
                    "engineGid": gid,
                    "sourceUri": str(t.get("sourceUri") or ""),
                    "savePath": str(t.get("savePath") or ""),
                    "taskGen": self._task_mutation_gen.get(tid, 0),
                }
            )
        return {
            "reconcileSeq": reconcile_seq,
            "engineListRev": engine_list_rev,
            "tasks": incomplete_tasks,
            "allGidsByTaskId": all_gids_by_task_id,
        }

    def _fetch_reconcile_snapshot(
        self,
        snapshot: dict[str, Any],
        *,
        fetch_engine_list: bool = True,
    ) -> dict[str, Any]:
        incomplete_tasks: list[dict[str, Any]] = snapshot["tasks"]
        all_gids_by_task_id: dict[str, str] = dict(snapshot["allGidsByTaskId"])
        resolved_pending_gids: dict[str, str] = {}
        duplicate_pending_task_ids: set[str] = set()
        followed_gid_updates: dict[str, str] = {}
        engine_states_by_task_id: dict[str, dict[str, Any]] = {}
        prefetched_engine_tasks: list[dict[str, Any]] | None = None
        removed_engine_ids: set[str] = set()
        list_failed = False
        engine_unreachable = False

        # Step 1: Resolve any pending-tag GIDs outside self._lock
        resolver = getattr(self.driver, "resolve_pending_gid", None)
        if callable(resolver):
            seen_resolved_gids: set[str] = {
                g
                for g in all_gids_by_task_id.values()
                if g and not g.startswith(PENDING_TAG_PREFIX)
            }
            for snap in reversed(incomplete_tasks):
                gid = snap["engineGid"]
                if not gid.startswith(PENDING_TAG_PREFIX):
                    continue
                tid = snap["id"]
                try:
                    resolved_gid = str(resolver(gid) or "")
                except Exception as exc:
                    if _is_engine_unreachable_exc(exc):
                        engine_unreachable = True
                        break
                    resolved_gid = gid
                if resolved_gid and resolved_gid != gid:
                    resolved_pending_gids[tid] = resolved_gid
                    if resolved_gid in seen_resolved_gids:
                        duplicate_pending_task_ids.add(tid)
                    else:
                        seen_resolved_gids.add(resolved_gid)
                        all_gids_by_task_id[tid] = resolved_gid

        # Step 2: Fetch engine task list once if driver supports list_engine_tasks (e.g. Motrix)
        list_tasks_fn = getattr(self.driver, "list_engine_tasks", None)
        if fetch_engine_list and callable(list_tasks_fn) and not engine_unreachable:
            try:
                raw_listed = list_tasks_fn()
            except Exception as exc:
                list_failed = True
                if _is_engine_unreachable_exc(exc):
                    engine_unreachable = True
            else:
                prefetched_engine_tasks = raw_listed if isinstance(raw_listed, list) else []

        # Step 3: Resolve BT followed tasks using prefetched engine list (zero extra listTasks RPCs)
        resolve_followed = getattr(self.driver, "resolve_followed_task", None)
        resolve_accepts_prefetched = (
            callable(resolve_followed) and self._accepts_kwarg(resolve_followed, "prefetched_tasks")
        )
        active_entries: list[tuple[dict[str, Any], str, str | None]] = []
        for snap in incomplete_tasks:
            tid = snap["id"]
            if tid in duplicate_pending_task_ids:
                continue
            gid = resolved_pending_gids.get(tid, snap["engineGid"])
            if not gid or gid.startswith(PENDING_TAG_PREFIX):
                continue
            task_btih = _extract_btih_hex(snap["sourceUri"])
            other_gids = {
                g
                for otid, g in all_gids_by_task_id.items()
                if otid != tid and g
            }
            if callable(resolve_followed) and task_btih and not engine_unreachable:
                try:
                    rf_kwargs: dict[str, Any] = {
                        "info_hash": task_btih,
                        "exclude_task_ids": other_gids,
                    }
                    if resolve_accepts_prefetched and prefetched_engine_tasks is not None:
                        rf_kwargs["prefetched_tasks"] = prefetched_engine_tasks
                    new_gid, superseded = resolve_followed(gid, **rf_kwargs)
                except Exception as exc:
                    if _is_engine_unreachable_exc(exc):
                        engine_unreachable = True
                        break
                else:
                    if new_gid and new_gid != gid:
                        followed_gid_updates[tid] = new_gid
                        all_gids_by_task_id[tid] = new_gid
                        gid = new_gid
                    for sup_id in superseded:
                        if sup_id and sup_id != gid and sup_id not in other_gids:
                            try:
                                self.driver.apply_action(sup_id, "delete")
                                removed_engine_ids.add(sup_id)
                            except Exception:
                                pass
            active_entries.append((snap, gid, task_btih))

        # Step 4: Batch query active tasks (or fall back to per-task query_task_completion for custom drivers)
        batch_fn = getattr(self.driver, "query_tasks_batch", None)
        batch_accepts_prefetched = (
            callable(batch_fn) and self._accepts_kwarg(batch_fn, "prefetched_tasks")
        )
        if active_entries and not engine_unreachable:
            if callable(batch_fn):
                active_gids = [gid for _, gid, _ in active_entries]
                try:
                    b_kwargs: dict[str, Any] = {}
                    if batch_accepts_prefetched and prefetched_engine_tasks is not None:
                        b_kwargs["prefetched_tasks"] = prefetched_engine_tasks
                    batch_results = batch_fn(active_gids, **b_kwargs)
                except Exception as exc:
                    if _is_engine_unreachable_exc(exc):
                        engine_unreachable = True
                    batch_results = {}
                if isinstance(batch_results, dict):
                    for snap, gid, _ in active_entries:
                        state = batch_results.get(gid)
                        if isinstance(state, dict):
                            engine_states_by_task_id[snap["id"]] = state
            else:
                for snap, gid, _ in active_entries:
                    try:
                        state = self.driver.query_task_completion(gid)
                    except Exception as exc:
                        if _is_engine_unreachable_exc(exc):
                            engine_unreachable = True
                            break
                        continue
                    if isinstance(state, dict):
                        engine_states_by_task_id[snap["id"]] = state

        # Step 5: Fallback followed-task resolution for non-BT tasks absent from engine
        if callable(resolve_followed) and not engine_unreachable:
            for snap, gid, task_btih in active_entries:
                if task_btih:
                    continue
                tid = snap["id"]
                engine_state = engine_states_by_task_id.get(tid)
                if not isinstance(engine_state, dict) or (
                    engine_state.get("status")
                    or engine_state.get("files")
                    or engine_state.get("engineCompleted")
                ):
                    continue
                try:
                    _, host_save_dir = self.sandbox.normalize_logical_and_host_path(snap["savePath"])
                except Exception:
                    host_save_dir = None
                other_gids = {
                    g
                    for otid, g in all_gids_by_task_id.items()
                    if otid != tid and g
                }
                try:
                    rf_kwargs = {
                        "source_uri": snap["sourceUri"],
                        "host_save_dir": host_save_dir,
                        "exclude_task_ids": other_gids,
                    }
                    if resolve_accepts_prefetched and prefetched_engine_tasks is not None:
                        rf_kwargs["prefetched_tasks"] = prefetched_engine_tasks
                    new_gid, _ = resolve_followed(gid, **rf_kwargs)
                except Exception as exc:
                    if _is_engine_unreachable_exc(exc):
                        engine_unreachable = True
                        break
                    continue
                if new_gid and new_gid != gid:
                    followed_gid_updates[tid] = new_gid
                    all_gids_by_task_id[tid] = new_gid
                    try:
                        if callable(batch_fn):
                            b_kwargs = {}
                            if batch_accepts_prefetched and prefetched_engine_tasks is not None:
                                b_kwargs["prefetched_tasks"] = prefetched_engine_tasks
                            re_batch = batch_fn([new_gid], **b_kwargs)
                            re_state = re_batch.get(new_gid) if isinstance(re_batch, dict) else None
                        else:
                            re_state = self.driver.query_task_completion(new_gid)
                    except Exception as exc:
                        if _is_engine_unreachable_exc(exc):
                            engine_unreachable = True
                            break
                        continue
                    if isinstance(re_state, dict):
                        engine_states_by_task_id[tid] = re_state

        if removed_engine_ids and isinstance(prefetched_engine_tasks, list):
            prefetched_engine_tasks = [
                item
                for item in prefetched_engine_tasks
                if not (isinstance(item, dict) and str(item.get("id") or "").strip() in removed_engine_ids)
            ]

        return {
            "resolvedPendingGids": resolved_pending_gids,
            "followedGidUpdates": followed_gid_updates,
            "engineStates": engine_states_by_task_id,
            "prefetchedTasks": prefetched_engine_tasks,
            "removedEngineIds": removed_engine_ids,
            "listFailed": list_failed,
        }

    def _merge_reconcile_snapshot_locked(
        self,
        snapshot: dict[str, Any],
        fetched: dict[str, Any],
        *,
        poll_cancelled: bool = True,
    ) -> None:
        prev_state = copy.deepcopy(self._state)
        prev_task_reconcile_seq = dict(self._task_reconcile_seq)
        newly_verified_ids: list[str] = []
        cleanup_ids: set[str] = set()
        removed_engine_ids: set[str] = set(fetched.get("removedEngineIds") or ())
        snap_seq = int(snapshot.get("reconcileSeq") or 0)
        try:
            dirty = False
            resolved_pending_gids: dict[str, str] = fetched["resolvedPendingGids"]
            if resolved_pending_gids:
                snap_by_id = {s["id"]: s for s in snapshot["tasks"]}
                seen_resolved_gids: set[str] = {
                    str(t.get("engineGid") or "")
                    for t in self._state["tasks"]
                    if str(t.get("engineGid") or "") and not str(t.get("engineGid") or "").startswith(PENDING_TAG_PREFIX)
                }
                deduped_rev: list[dict[str, Any]] = []
                tasks_list = self._state["tasks"]
                for idx in range(len(tasks_list) - 1, -1, -1):
                    task = tasks_list[idx]
                    tid = str(task.get("id") or "")
                    resolved_gid = resolved_pending_gids.get(tid)
                    snap = snap_by_id.get(tid)
                    if (
                        resolved_gid
                        and snap is not None
                        and not task.get("serverConfirmedCompleted")
                        and self._task_mutation_gen.get(tid, 0) == snap["taskGen"]
                        and (not snap_seq or snap_seq >= self._task_reconcile_seq.get(tid, 0))
                        and str(task.get("engineGid") or "") == snap["engineGid"]
                    ):
                        if resolved_gid in seen_resolved_gids:
                            if tid:
                                cleanup_ids.add(tid)
                                self._task_reconcile_seq.pop(tid, None)
                            dirty = True
                            continue
                        task["engineGid"] = resolved_gid
                        seen_resolved_gids.add(resolved_gid)
                        if snap_seq:
                            self._task_reconcile_seq[tid] = snap_seq
                        dirty = True
                    deduped_rev.append(task)
                if dirty:
                    deduped_rev.reverse()
                    self._state["tasks"] = deduped_rev

            if self._reconcile_cancelled_pending_locked(
                poll_unresolved=poll_cancelled,
                cleanup_ids=cleanup_ids,
                removed_engine_ids=removed_engine_ids,
            ):
                dirty = True
            if self._reconcile_pending_file_cleanup_locked(cleanup_ids=cleanup_ids):
                dirty = True

            if removed_engine_ids:
                prev_rev = self._engine_list_rev
                self._record_engine_list_change_locked(removed_engine_ids)
                if int(snapshot.get("engineListRev") or 0) == prev_rev:
                    snapshot["engineListRev"] = self._engine_list_rev
                if isinstance(fetched.get("prefetchedTasks"), list):
                    fetched["prefetchedTasks"] = [
                        item
                        for item in fetched["prefetchedTasks"]
                        if not (isinstance(item, dict) and str(item.get("id") or "").strip() in removed_engine_ids)
                    ]

            tasks_by_id = {str(t.get("id") or ""): t for t in self._state["tasks"]}
            followed_gid_updates: dict[str, str] = fetched["followedGidUpdates"]
            engine_states_by_task_id: dict[str, dict[str, Any]] = fetched["engineStates"]

            for snap in snapshot["tasks"]:
                tid = snap["id"]
                task = tasks_by_id.get(tid)
                if task is None:
                    # Task was concurrently deleted or deduplicated while fetch was in flight.
                    continue
                if self._task_mutation_gen.get(tid, 0) != snap["taskGen"]:
                    # Concurrent mutation (pause/resume/verify/progress) supersedes this in-flight snapshot.
                    continue
                if snap_seq and snap_seq < self._task_reconcile_seq.get(tid, 0):
                    # A newer status reconciliation already merged for this task; reject stale snapshot.
                    continue
                if task.get("serverConfirmedCompleted"):
                    continue

                followed_gid = followed_gid_updates.get(tid)
                if followed_gid and followed_gid != str(task.get("engineGid") or ""):
                    task["engineGid"] = followed_gid
                    if snap_seq:
                        self._task_reconcile_seq[tid] = snap_seq
                    dirty = True

                engine_state = engine_states_by_task_id.get(tid)
                if not isinstance(engine_state, dict):
                    continue
                gid = str(task.get("engineGid") or "")
                task_prev = copy.deepcopy(task)
                try:
                    if engine_state.get("engineMissing") is True:
                        task.update(status="error", engineStatus="missing", etaText="引擎中未找到此任务，请核对下载引擎", downloadSpeedText="--", uploadSpeedText="--")
                        if snap_seq:
                            self._task_reconcile_seq[tid] = snap_seq
                        dirty |= task != task_prev
                        continue
                    if engine_state.get("resolvedGid") and str(engine_state["resolvedGid"]) != gid:
                        task["engineGid"] = str(engine_state["resolvedGid"])
                        dirty = True

                    total_bytes = max(0, _safe_int(engine_state.get("totalBytes"), 0))
                    dl_speed = max(0, _safe_int(engine_state.get("downloadSpeed"), 0))
                    ul_speed = max(0, _safe_int(engine_state.get("uploadSpeed"), 0))
                    engine_done = bool(engine_state.get("engineCompleted"))

                    if total_bytes > 0:
                        task["sizeText"] = _format_bytes_compact(total_bytes)
                        task["totalBytes"] = total_bytes

                    if engine_done:
                        try:
                            self._verify_and_finalize_task_locked(task, engine_state)
                            newly_verified_ids.append(str(task["id"]))
                            if snap_seq:
                                self._task_reconcile_seq[tid] = snap_seq
                            dirty = True
                            continue
                        except SecurityBoundaryError as exc:
                            if exc.code == "STATE_CAPACITY_EXCEEDED":
                                raise
                            # Type B invariant: engine finished receiving pieces, awaiting valid on-disk verification
                            task["percent"] = 100
                            task["downloadedBytes"] = total_bytes
                            task["downloadedSizeText"] = (
                                _format_bytes_compact(total_bytes)
                                if total_bytes > 0
                                else str(task.get("sizeText") or "--")
                            )
                            task["serverConfirmedCompleted"] = False
                            task["status"] = "confirming"
                            task["category"] = "downloading"
                            task["engineStatus"] = str(engine_state.get("status") or "").lower()
                            task["downloadSpeedText"] = "0 B/s"
                            task["uploadSpeedText"] = _format_speed_compact(ul_speed)
                            reason = {
                                "ENGINE_MANIFEST_INVALID": "引擎清单无效",
                                "PAYLOAD_NOT_ON_DISK": "尚未找到可校验的文件",
                                "PAYLOAD_SIZE_MISMATCH": "文件大小不符",
                                "PREEXISTING_FILE_UNMODIFIED": "同名旧文件未更新",
                                "NON_REGULAR_PAYLOAD": "目标不是普通文件或目录",
                                "SANDBOX_VIOLATION": "目标超出保存目录",
                            }.get(exc.code, exc.code)
                            task["etaText"] = f"分片接收完成 · 等待落盘完整性校验（{reason}）"
                            if task["etaText"] != task_prev.get("etaText"):
                                _dl_log(self.provider_id, logging.INFO, "download_verify_pending", persist=True,
                                        task_id=task["id"], stage="verify_disk", error_code=exc.code)
                            if snap_seq:
                                self._task_reconcile_seq[tid] = snap_seq
                            if task != task_prev:
                                dirty = True
                            continue

                    eng_status = str(engine_state.get("status") or "").lower()
                    if "downloadedBytes" in engine_state and total_bytes > 0:
                        dl_bytes = max(0, min(total_bytes, _safe_int(engine_state.get("downloadedBytes"), 0)))
                        pct = min(99, (dl_bytes * 100) // total_bytes)
                    elif "progress" in engine_state:
                        pct = min(
                            99,
                            max(0, int(round(_safe_finite_float(engine_state.get("progress"), 0.0, lo=0.0, hi=1.0) * 100))),
                        )
                        dl_bytes = int(round((pct / 100.0) * total_bytes)) if total_bytes > 0 else 0
                    elif "downloadedBytes" in engine_state or eng_status:
                        dl_bytes = 0
                        pct = 0
                    else:
                        if task != task_prev:
                            dirty = True
                        continue

                    task["percent"] = pct
                    task["downloadedBytes"] = dl_bytes
                    task["downloadedSizeText"] = _format_bytes_compact(dl_bytes)
                    task["engineStatus"] = eng_status
                    task["downloadSpeedText"] = _format_speed_compact(dl_speed)
                    task["uploadSpeedText"] = _format_speed_compact(ul_speed)
                    if eng_status in ENGINE_TASK_ERRORS:
                        task["status"] = "error"
                        task["category"] = "stopped"
                        task["downloadSpeedText"] = "0 B/s"
                        task["etaText"] = ENGINE_TASK_ERRORS[eng_status]
                    elif (
                        "paused" in eng_status or "stopped" in eng_status
                        or (not eng_status and task.get("status") == "paused")
                    ):
                        task["status"] = "paused"
                        task["category"] = "stopped"
                        task["downloadSpeedText"] = "0 B/s"
                        task["etaText"] = "已暂停"
                    else:
                        task["status"] = "transferring"
                        task["category"] = "downloading"
                        if dl_speed > 0 and total_bytes > dl_bytes:
                            rem_sec = max(1, (total_bytes - dl_bytes) // dl_speed)
                            task["etaText"] = f"剩余约 {rem_sec} 秒" if rem_sec < 60 else f"剩余约 {rem_sec // 60} 分钟"
                        else:
                            task["etaText"] = ""
                    if snap_seq:
                        self._task_reconcile_seq[tid] = snap_seq
                    if task != task_prev:
                        dirty = True
                except SecurityBoundaryError as exc:
                    if exc.code == "STATE_CAPACITY_EXCEEDED":
                        raise
                    task.clear()
                    task.update(task_prev)
                    continue
                except Exception:
                    task.clear()
                    task.update(task_prev)
                    continue

            if dirty:
                self._persist_locked()
            elif self._needs_persist_flush:
                try:
                    self._persist_locked()
                except Exception:
                    pass
        except Exception:
            for tid in newly_verified_ids:
                self._delete_task_verified_stats_locked(tid)
            self._state = prev_state
            self._task_reconcile_seq = prev_task_reconcile_seq
            raise
        self._purge_task_artifacts_locked(cleanup_ids)

    def _evaluate_speed_schedule_locked(self) -> tuple[str, int, int]:
        base_dl = int(self._state["downloadLimitMib"])
        base_ul = int(self._state["uploadLimitMib"])
        schedule = self._state.get("speedSchedule")
        if not isinstance(schedule, dict) or not schedule.get("enabled"):
            return "default", base_dl, base_ul
        now_local = time.localtime(self.wall_clock())
        wday = int(now_local.tm_wday)
        hour = int(now_local.tm_hour)
        for win in schedule.get("windows") or []:
            if not isinstance(win, dict):
                continue
            if (
                int(win.get("day", -1)) == wday
                and int(win.get("startHour", -1)) <= hour < int(win.get("endHour", -1))
            ):
                return (
                    "alternative",
                    int(schedule.get("altDownloadLimitMib", base_dl)),
                    int(schedule.get("altUploadLimitMib", base_ul)),
                )
        return "default", base_dl, base_ul

    def _apply_active_speed_schedule_locked(self, *, force: bool = False) -> bool:
        mode, eff_dl, eff_ul = self._evaluate_speed_schedule_locked()
        target_limits = (eff_dl, eff_ul)
        if not force and self._applied_speed_mode == mode and self._applied_speed_limits == target_limits:
            self._speed_schedule_apply_error = None
            return False
        try:
            self.driver.apply_speed_limits(eff_dl, eff_ul)
        except Exception as exc:
            self._speed_schedule_apply_error = (
                exc.message
                if isinstance(exc, SecurityBoundaryError) and exc.message
                else (str(exc) or "定时限速下发下载引擎失败")
            )
            raise
        self._applied_speed_mode = mode
        self._applied_speed_limits = target_limits
        self._speed_schedule_apply_error = None
        return True

    def _speed_schedule_status_fields_locked(self) -> dict[str, Any]:
        base_dl = int(self._state["downloadLimitMib"])
        base_ul = int(self._state["uploadLimitMib"])
        schedule = copy.deepcopy(
            self._state.get("speedSchedule")
            or _default_speed_schedule(base_dl, base_ul)
        )
        target_mode, target_dl, target_ul = self._evaluate_speed_schedule_locked()
        enabled = bool(schedule.get("enabled"))
        if enabled:
            if (
                self._applied_speed_mode in ("default", "alternative")
                and self._applied_speed_limits is not None
            ):
                confirmed_mode: str = self._applied_speed_mode
                confirmed_limits: dict[str, int] | None = {
                    "downloadLimitMib": self._applied_speed_limits[0],
                    "uploadLimitMib": self._applied_speed_limits[1],
                }
            else:
                confirmed_mode = "unknown"
                confirmed_limits = None
            if self._speed_schedule_apply_error:
                sync_status = "error"
            elif (
                confirmed_limits is not None
                and confirmed_mode == target_mode
                and self._applied_speed_limits == (target_dl, target_ul)
            ):
                sync_status = "synced"
            else:
                sync_status = "pending"
        else:
            confirmed_mode = "default"
            confirmed_limits = {
                "downloadLimitMib": base_dl,
                "uploadLimitMib": base_ul,
            }
            sync_status = "error" if self._speed_schedule_apply_error else "synced"
        return {
            "speedSchedule": schedule,
            "activeSpeedMode": confirmed_mode,
            "effectiveSpeedLimits": confirmed_limits,
            "scheduledSpeedMode": target_mode,
            "scheduledSpeedLimits": {
                "downloadLimitMib": target_dl,
                "uploadLimitMib": target_ul,
            },
            "speedScheduleSyncStatus": sync_status,
            "speedScheduleError": self._speed_schedule_apply_error,
        }

    def _reconcile_live_tasks_locked(self, *, poll_cancelled: bool = True) -> list[dict[str, Any]] | None:
        snapshot = self._capture_reconcile_snapshot_locked()
        fetched = self._fetch_reconcile_snapshot(snapshot, fetch_engine_list=bool(snapshot["tasks"]))
        self._merge_reconcile_snapshot_locked(snapshot, fetched, poll_cancelled=poll_cancelled)
        return fetched["prefetchedTasks"]

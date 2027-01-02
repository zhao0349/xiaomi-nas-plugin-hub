"""Task history, managed partial artifact tracking, scheduler tick, IO quiescence, and pool cleanup mixin."""

from __future__ import annotations

from .policy import VALID_DIRECTIONS

import collections
import copy
import errno
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import threading
import time
from http import HTTPStatus
from pathlib import Path
from typing import Any

from shared.plugin_runtime.errors import SecurityBoundaryError
from shared.plugin_runtime.private_io import atomic_write_private_bytes, ensure_private_dir
from .policy import (
    MAX_BACKEND_STATE_JSON_BYTES,
    MAX_TRANSFER_HISTORY_ENTRIES,
    MAX_TRANSFER_HISTORY_JSON_BYTES,
    SCHEDULE_INTERVAL_SECONDS,
    VALID_HISTORY_STATUSES,
    _read_bounded_private_json,
    _write_bounded_private_json,
)


class CloudSyncStorageMixin:
    """Transfer history, partial artifact safety, worker progress coalescing, quiescence, and cleanup."""

    def _task_history_path(self, account_id: str, task_id: str) -> Path:
        acct_slug = self._account_storage_slug(account_id)
        safe_tid = re.sub(r"[^A-Za-z0-9._-]", "_", task_id)
        return self.state_dir / "accounts" / acct_slug / "history" / f"{safe_tid}.history.json"

    def _task_baseline_path(self, account_id: str, task_id: str) -> Path:
        acct_slug = self._account_storage_slug(account_id)
        safe_tid = re.sub(r"[^A-Za-z0-9._-]", "_", task_id)
        return self.state_dir / "accounts" / acct_slug / "baselines" / f"{safe_tid}.baseline.json"

    def _discard_task_history_buffer_locked(self, account_id: str, task_id: str | None = None) -> None:
        if task_id is None:
            keys = [k for k in self._pending_history if k[0] == account_id]
        else:
            keys = [(account_id, task_id)]
        for key in keys:
            self._pending_history.pop(key, None)
            self._pending_history_counts.pop(key, None)

    def _flush_task_history_locked(self, account_id: str, task_id: str) -> None:
        key = (account_id, task_id)
        pending_buf = self._pending_history.pop(key, None)
        self._pending_history_counts.pop(key, None)
        if not pending_buf:
            return
        acct = self._state["accounts"].get(account_id)
        if not isinstance(acct, dict):
            return
        if not any(t.get("id") == task_id for t in acct.get("tasks") or []):
            return
        pending_entries = list(pending_buf)
        hist_path = self._task_history_path(account_id, task_id)
        ensure_private_dir(hist_path.parent, mode=0o700)
        if len(pending_entries) >= MAX_TRANSFER_HISTORY_ENTRIES:
            entries = pending_entries[:MAX_TRANSFER_HISTORY_ENTRIES]
        else:
            loaded = _read_bounded_private_json(
                hist_path, default=None, max_bytes=MAX_BACKEND_STATE_JSON_BYTES
            )
            existing: list[dict[str, Any]] = (
                list(loaded.get("entries") or [])
                if isinstance(loaded, dict) and isinstance(loaded.get("entries"), list)
                else []
            )
            entries = (pending_entries + existing)[:MAX_TRANSFER_HISTORY_ENTRIES]
        payload: dict[str, Any] = {"version": 1, "taskId": task_id, "entries": entries}
        # Rotate/trim oldest entries if serialized payload exceeds bounded history cap
        while len(entries) > 1:
            encoded = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
            if len(encoded) <= MAX_TRANSFER_HISTORY_JSON_BYTES:
                break
            entries = entries[: max(1, (len(entries) * 3) // 4)]
            payload["entries"] = entries
        try:
            _write_bounded_private_json(
                hist_path,
                payload,
                max_bytes=MAX_BACKEND_STATE_JSON_BYTES,
            )
        except (OSError, SecurityBoundaryError):
            pass

    def _flush_all_task_history_locked(self) -> None:
        for account_id, task_id in list(self._pending_history.keys()):
            self._flush_task_history_locked(account_id, task_id)

    def _append_task_history(
        self,
        account_id: str,
        task_id: str,
        *,
        path: str,
        direction: str,
        status: str,
        bytes_count: int,
        reason: str = "",
        flush: bool = False,
    ) -> None:
        if status not in VALID_HISTORY_STATUSES:
            return
        entry = {
            "id": secrets.token_hex(6),
            "timestamp": int(self.wall_clock()),
            "path": str(path)[:1024],
            "direction": direction if direction in VALID_DIRECTIONS else "upload",
            "status": status,
            "bytes": max(0, int(bytes_count)),
            "reason": str(reason or "")[:512],
        }
        with self._lock:
            acct = self._state["accounts"].get(account_id)
            if not isinstance(acct, dict):
                return
            if not any(t.get("id") == task_id for t in acct.get("tasks") or []):
                return
            key = (account_id, task_id)
            buf = self._pending_history.get(key)
            if buf is None:
                buf = collections.deque(maxlen=MAX_TRANSFER_HISTORY_ENTRIES)
                self._pending_history[key] = buf
            buf.appendleft(entry)
            new_count = self._pending_history_counts.get(key, 0) + 1
            self._pending_history_counts[key] = new_count
            if flush or new_count >= MAX_TRANSFER_HISTORY_ENTRIES:
                self._flush_task_history_locked(account_id, task_id)

    def get_task_history(
        self,
        *,
        task_id: str,
        page: int = 1,
        page_size: int = 20,
        status_filter: str = "",
    ) -> dict[str, Any]:
        if not isinstance(task_id, str) or not task_id.strip():
            raise SecurityBoundaryError(
                "INVALID_TASK_ID",
                "缺少有效的任务标识 taskId",
                int(HTTPStatus.BAD_REQUEST),
            )
        if page < 1:
            raise SecurityBoundaryError(
                "INVALID_PAGINATION",
                "页码 page 必须为大于等于 1 的整数",
                int(HTTPStatus.BAD_REQUEST),
            )
        if page_size < 1 or page_size > 100:
            raise SecurityBoundaryError(
                "INVALID_PAGINATION",
                "每页条数 pageSize 必须在 1 到 100 之间",
                int(HTTPStatus.BAD_REQUEST),
            )
        if status_filter and status_filter not in VALID_HISTORY_STATUSES:
            raise SecurityBoundaryError(
                "INVALID_HISTORY_STATUS",
                f"历史状态筛选仅支持 {', '.join(VALID_HISTORY_STATUSES)}",
                int(HTTPStatus.BAD_REQUEST),
            )
        with self._lock:
            active_id = self._state.get("activeAccountId")
            if not isinstance(active_id, str) or active_id not in self._state["accounts"]:
                raise SecurityBoundaryError(
                    "ACCOUNT_NOT_CONNECTED",
                    "当前无已连接账号",
                    int(HTTPStatus.CONFLICT),
                )
            acct = self._state["accounts"][active_id]
            task = next(
                (t for t in acct.get("tasks") or [] if t.get("id") == task_id and t.get("accountId") == active_id),
                None,
            )
            if task is None:
                raise SecurityBoundaryError(
                    "TASK_NOT_FOUND",
                    "未找到属于当前活跃账号的指定任务",
                    int(HTTPStatus.NOT_FOUND),
                )
            self._flush_task_history_locked(active_id, task_id)
            hist_path = self._task_history_path(active_id, task_id)
            loaded = _read_bounded_private_json(
                hist_path, default=None, max_bytes=MAX_BACKEND_STATE_JSON_BYTES
            )
            all_entries: list[dict[str, Any]] = (
                list(loaded.get("entries") or [])
                if isinstance(loaded, dict) and isinstance(loaded.get("entries"), list)
                else []
            )
        if status_filter:
            filtered = [e for e in all_entries if isinstance(e, dict) and e.get("status") == status_filter]
        else:
            filtered = [e for e in all_entries if isinstance(e, dict)]
        total = len(filtered)
        total_pages = max(1, (total + page_size - 1) // page_size)
        start = (page - 1) * page_size
        end = start + page_size
        entries = filtered[start:end]
        return {
            "ok": True,
            "taskId": task_id,
            "entries": entries,
            "page": page,
            "pageSize": page_size,
            "total": total,
            "totalPages": total_pages,
            "hasMore": page < total_pages,
        }


    def create_tracked_partial_artifact(
        self,
        *,
        task_id: str,
        filename: str,
        content: bytes,
        in_nas_dir: bool = False,
    ) -> Path:
        """Record an account-owned incomplete chunk/temp artifact for resumable transfer & clean wipe."""
        safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", filename)[:56]
        if not safe_name:
            raise ValueError("Invalid partial artifact filename")
        name_digest = hashlib.sha1(filename.encode("utf-8")).hexdigest()[:16]
        with self._lifecycle_lock, self._lock:
            active_id = self._state.get("activeAccountId")
            if not isinstance(active_id, str) or active_id not in self._state["accounts"]:
                raise SecurityBoundaryError("ACCOUNT_NOT_CONNECTED", "当前无活跃账号")
            acct = self._state["accounts"][active_id]
            task = next((t for t in acct.get("tasks", []) if t["id"] == task_id), None)
            if task is None:
                raise SecurityBoundaryError("TASK_NOT_FOUND", "找不到属于当前账号的同步任务", int(HTTPStatus.NOT_FOUND))

            acct_slug = self._account_storage_slug(active_id)
            if in_nas_dir:
                _, host_nas = self.sandbox.ensure_host_dir(task["nasPath"])
                part_path = host_nas / f".{self.provider_id}.{acct_slug}.{task_id}.{safe_name}.{name_digest}.part"
            else:
                # Stage non-inline partial payloads on external `/nas/pool0` staging, NEVER `/data` eMMC!
                partials_dir = self.sandbox.ensure_pool_staging_dir(f"{self.provider_id}/{acct_slug}/partials")
                part_path = partials_dir / f"{task_id}-{safe_name}-{name_digest}.part"

            self.sandbox.assert_pool_space_available(len(content))
            atomic_write_private_bytes(part_path, content, mode=0o600)
            recorded = str(part_path)
            prev_partials = list(task.get("partialArtifacts") or [])
            partials = list(prev_partials)
            if recorded not in partials:
                partials.append(recorded)
            task["partialArtifacts"] = partials
            try:
                self._persist_locked()
            except Exception:
                task["partialArtifacts"] = prev_partials
                raise
            return part_path

    def update_worker_progress(
        self,
        *,
        worker_epoch: int,
        account_id: str,
        task_id: str,
        percent: int,
        offset_bytes: int,
        remote_confirmed: bool = False,
        persist: bool = True,
    ) -> bool:
        """Update in-flight transfer progress ONLY if `worker_epoch` matches current active sessionEpoch."""
        with self._lock:
            if worker_epoch != int(self._state["sessionEpoch"]):
                return False
            if self._state.get("activeAccountId") != account_id:
                return False
            acct = self._state["accounts"].get(account_id)
            if not isinstance(acct, dict) or acct.get("schedulerFrozen"):
                return False
            task = next((t for t in acct.get("tasks", []) if t["id"] == task_id), None)
            if task is None:
                return False

            prev_task = copy.deepcopy(task)
            prev_deferred = list(acct.get("deferredPartialCleanup") or [])
            prev_completed = copy.deepcopy(acct.get("completedPaths") or [])
            prev_status = str(task.get("status") or "")
            clamped = max(0, min(100, int(percent)))
            safe_offset = max(0, int(offset_bytes))
            task["percent"] = clamped
            task["checkpointOffsetBytes"] = safe_offset
            if clamped >= 100 and remote_confirmed:
                task["serverConfirmedCompleted"] = True
                task["hasCompletedHistory"] = True
                task["status"] = "completed"
                task["lastRunText"] = "刚刚完成 · 远端完整性校验通过"
                raw_partials = list(task.get("partialArtifacts") or [])
                if raw_partials:
                    pool_ready = self.sandbox.is_pool_ready()
                    deferred = list(acct.get("deferredPartialCleanup") or [])
                    for raw_p in raw_partials:
                        p_obj = Path(raw_p)
                        if self._is_pool_path(p_obj) and not pool_ready:
                            if raw_p not in deferred:
                                deferred.append(raw_p)
                            continue
                        try:
                            self._safe_remove_partial_artifact(p_obj)
                        except OSError:
                            if raw_p not in deferred:
                                deferred.append(raw_p)
                    acct["deferredPartialCleanup"] = deferred
                task["partialArtifacts"] = []
                acct["completedPaths"] = self._collect_completed_paths(acct)
            elif clamped >= 100:
                task["serverConfirmedCompleted"] = False
                task["status"] = "confirming"
                task["lastRunText"] = "分块传输已完成 · 等待远端合并校验"
            else:
                task["serverConfirmedCompleted"] = False
                task["status"] = "transferring"
                task["lastRunText"] = f"同步传输中 · {clamped}%"
            if persist:
                now_ts = float(self.wall_clock())
                run_seq = int(task.get("runSeq", 0))
                meta_key = f"{account_id}:{task_id}"
                prev_flush = self._progress_flush_meta.get(meta_key)
                should_flush = (
                    prev_flush is None
                    or prev_flush[2] != run_seq
                    or prev_status != task["status"]
                    or clamped >= 100
                    or remote_confirmed
                    or abs(safe_offset - prev_flush[0]) >= self.PROGRESS_FLUSH_BYTES
                    or (now_ts - prev_flush[1]) >= self.PROGRESS_FLUSH_SEC
                )
                if should_flush:
                    try:
                        self._persist_locked()
                    except Exception:
                        task.clear()
                        task.update(prev_task)
                        acct["deferredPartialCleanup"] = prev_deferred
                        acct["completedPaths"] = prev_completed
                        raise
                    self._progress_flush_meta[meta_key] = (safe_offset, now_ts, run_seq)
            return True

    def _prepare_task_enqueue_locked(
        self,
        account_id: str,
        acct: dict[str, Any],
        task: dict[str, Any],
        *,
        reset_if_completed: bool,
    ) -> tuple[int, str, str, int]:
        task_id = str(task["id"])
        if reset_if_completed and task.get("serverConfirmedCompleted"):
            task["checkpointOffsetBytes"] = 0
            task["percent"] = 0
            (acct.get("checkpoints") or {}).pop(task_id, None)
        else:
            ckpt = (acct.get("checkpoints") or {}).get(task_id)
            if isinstance(ckpt, dict):
                task["checkpointOffsetBytes"] = int(ckpt.get("offsetBytes", task.get("checkpointOffsetBytes", 0)))

        task.pop("interruptedByRestart", None)
        task.pop("retryOnSchedule", None)
        task["serverConfirmedCompleted"] = False
        task["status"] = "transferring"
        task["runSeq"] = int(task.get("runSeq", 0)) + 1
        offset = int(task.get("checkpointOffsetBytes", 0))
        task["lastRunText"] = (
            f"已从断点 {offset} B 恢复续传" if offset > 0 else "同步任务已启动"
        )
        sched = str(task.get("schedule") or "manual")
        if sched in SCHEDULE_INTERVAL_SECONDS:
            task["nextRunAt"] = int(self.wall_clock()) + SCHEDULE_INTERVAL_SECONDS[sched]

        return (int(self._state["sessionEpoch"]), account_id, task_id, int(task["runSeq"]))

    def tick_scheduler(self) -> list[str]:
        """Evaluate due periodic schedules for the active connected account and dispatch transfers."""
        if self._stop_event.is_set():
            return []
        if not self._lifecycle_lock.acquire(blocking=False):
            return []
        try:
            with self._lock:
                active_id = self._state.get("activeAccountId")
                if not isinstance(active_id, str) or active_id not in self._state["accounts"]:
                    return []
                acct = self._state["accounts"][active_id]
                if acct.get("schedulerFrozen") or acct.get("cleanupPendingArtifacts"):
                    return []
                dirty_reclaim = False
                if self._active_job is None and not self._active_io_handles:
                    dirty_reclaim = self._reclaim_deferred_partials_locked(acct, pool_ready=self.sandbox.is_pool_ready())
                if dirty_reclaim or acct.get("tokenPersistPending"):
                    try:
                        self._persist_locked()
                    except (OSError, SecurityBoundaryError):
                        pass
                if self._state.get("exceptionType") in ("auth_expired", "app_id_invalid") or not acct.get("accessToken"):
                    return []

                now = int(self.wall_clock())
                tasks_snap = copy.deepcopy(acct.get("tasks") or [])
                ckpts_snap = copy.deepcopy(acct.get("checkpoints") or {})
                dirty_schedule = False
                prepared_jobs: list[tuple[int, str, str, int]] = []
                triggered: list[str] = []
                for task in acct.get("tasks", []):
                    sched = str(task.get("schedule") or "manual")
                    if sched not in SCHEDULE_INTERVAL_SECONDS:
                        continue
                    st_cur = task.get("status")
                    if st_cur in ("transferring", "confirming"):
                        continue
                    if st_cur == "paused" and not task.get("interruptedByRestart") and not task.get("retryOnSchedule"):
                        continue
                    next_run = int(task.get("nextRunAt") or 0)
                    if next_run <= 0 or next_run - now > SCHEDULE_INTERVAL_SECONDS[sched]:
                        task["nextRunAt"] = now + SCHEDULE_INTERVAL_SECONDS[sched]
                        dirty_schedule = True
                        continue
                    if now >= next_run:
                        prepared_jobs.append(
                            self._prepare_task_enqueue_locked(active_id, acct, task, reset_if_completed=True)
                        )
                        triggered.append(str(task["id"]))

                if triggered or dirty_schedule:
                    try:
                        self._persist_locked()
                    except Exception:
                        acct["tasks"] = tasks_snap
                        acct["checkpoints"] = ckpts_snap
                        raise
                if prepared_jobs:
                    self._job_queue.extend(prepared_jobs)
                    self._wake_event.set()
                return triggered
        finally:
            self._lifecycle_lock.release()

    def _is_job_live_locked(
        self,
        worker_epoch: int,
        account_id: str,
        task_id: str,
        run_seq: int,
    ) -> bool:
        if self._stop_event.is_set():
            return False
        if account_id in self._pausing_accounts or (account_id, task_id) in self._pausing_tasks:
            return False
        if worker_epoch != int(self._state["sessionEpoch"]) or self._state.get("activeAccountId") != account_id:
            return False
        cur_acct = self._state["accounts"].get(account_id)
        if not isinstance(cur_acct, dict) or cur_acct.get("schedulerFrozen") or cur_acct.get("cleanupPendingArtifacts"):
            return False
        cur_task = next((t for t in cur_acct.get("tasks", []) if t["id"] == task_id), None)
        if cur_task is None or int(cur_task.get("runSeq", 0)) != run_seq:
            return False
        if cur_task.get("status") in ("paused", "completed"):
            return False
        return True

    def _is_job_pausing_flush_allowed_locked(
        self,
        worker_epoch: int,
        account_id: str,
        task_id: str,
        run_seq: int,
    ) -> bool:
        if (
            not self._stop_event.is_set()
            and account_id not in self._pausing_accounts
            and (account_id, task_id) not in self._pausing_tasks
        ):
            return False
        if worker_epoch != int(self._state["sessionEpoch"]) or self._state.get("activeAccountId") != account_id:
            return False
        cur_acct = self._state["accounts"].get(account_id)
        if not isinstance(cur_acct, dict) or cur_acct.get("schedulerFrozen") or cur_acct.get("cleanupPendingArtifacts"):
            return False
        cur_task = next((t for t in cur_acct.get("tasks", []) if t["id"] == task_id), None)
        if cur_task is None or int(cur_task.get("runSeq", 0)) != run_seq:
            return False
        if cur_task.get("status") in ("paused", "completed"):
            return False
        return True

    def _acquire_io_handle_locked(self, account_id: str, task_id: str) -> None:
        self._active_io_handles[account_id] = self._active_io_handles.get(account_id, 0) + 1
        key = (account_id, task_id)
        self._active_task_io_handles[key] = self._active_task_io_handles.get(key, 0) + 1

    def _release_io_handle(self, account_id: str, task_id: str) -> None:
        with self._lock:
            rem_acct = self._active_io_handles.get(account_id, 0) - 1
            if rem_acct > 0:
                self._active_io_handles[account_id] = rem_acct
            else:
                self._active_io_handles.pop(account_id, None)

            key = (account_id, task_id)
            rem_task = self._active_task_io_handles.get(key, 0) - 1
            if rem_task > 0:
                self._active_task_io_handles[key] = rem_task
            else:
                self._active_task_io_handles.pop(key, None)

            self._job_cond.notify_all()

    def _wait_for_account_io_quiescence_locked(self, account_id: str) -> bool:
        if threading.current_thread() is self._worker_thread:
            return self._active_io_handles.get(account_id, 0) == 0
        deadline = time.monotonic() + self._worker_quiesce_timeout_sec
        while self._active_io_handles.get(account_id, 0) > 0:
            rem = deadline - time.monotonic()
            if rem <= 0:
                return False
            self._job_cond.wait(timeout=min(0.1, rem))
        return True

    def _wait_for_task_io_quiescence_locked(self, account_id: str, task_id: str) -> bool:
        key = (account_id, task_id)
        if threading.current_thread() is self._worker_thread:
            return self._active_task_io_handles.get(key, 0) == 0
        deadline = time.monotonic() + self._worker_quiesce_timeout_sec
        while self._active_task_io_handles.get(key, 0) > 0:
            rem = deadline - time.monotonic()
            if rem <= 0:
                return False
            self._job_cond.wait(timeout=min(0.1, rem))
        return True

    def _reconcile_restored_jobs_locked(self, *, only_task_id: str | None = None) -> None:
        active_id = self._state.get("activeAccountId")
        restored_epoch = int(self._state.get("sessionEpoch") or 1)
        if isinstance(active_id, str) and active_id in self._state.get("accounts", {}):
            acct = self._state["accounts"][active_id]
            if (
                isinstance(acct, dict)
                and not acct.get("schedulerFrozen")
                and not acct.get("cleanupPendingArtifacts")
            ):
                live_keys = {(int(j[0]), j[1], j[2], int(j[3])) for j in self._job_queue}
                for task in acct.get("tasks") or []:
                    if (
                        isinstance(task, dict)
                        and task.get("status") in ("transferring", "confirming")
                        and not task.get("serverConfirmedCompleted")
                    ):
                        tid = str(task.get("id") or "")
                        if only_task_id is not None and tid != only_task_id:
                            continue
                        tseq = int(task.get("runSeq", 0))
                        if tid and (restored_epoch, active_id, tid, tseq) not in live_keys:
                            new_seq = tseq + 1
                            task["runSeq"] = new_seq
                            job = (restored_epoch, active_id, tid, new_seq)
                            self._job_queue.append(job)
                            live_keys.add(job)
        if self._job_queue:
            self._wake_event.set()

    def _is_pool_path(self, candidate: Path) -> bool:
        raw_cand = Path(os.path.abspath(os.fspath(candidate)))
        try:
            res_cand = candidate.resolve()
        except OSError:
            res_cand = raw_cand
        for base in (self.sandbox._raw_pool_mount, self.sandbox.pool_mount):
            for cand in (raw_cand, res_cand):
                try:
                    cand.relative_to(base)
                    return True
                except ValueError:
                    pass
        return False

    def _verify_pool_artifact_parent_chain(self, candidate: Path) -> bool:
        """Verify pool artifact sits strictly under `sandbox.data_root` or provider pool staging with zero symlinked parents.

        Returns False when any parent directory is missing (nothing on disk to unlink);
        raises OSError(ELOOP/EACCES) if any component is a symlink or escapes verified pool roots.
        """
        if not self._is_pool_path(candidate):
            return True
        raw_abs = Path(os.path.abspath(os.fspath(candidate)))
        staging_root = self.sandbox.pool_staging_dir(self.provider_id)
        raw_staging_root = (
            self.sandbox._raw_pool_mount
            / ".xiaomi-plugin-hub-staging"
            / self.sandbox.owner_id
            / self.provider_id
        )
        candidate_bases: list[tuple[Path, Path, tuple[Path, ...]]] = [
            (
                self.sandbox.data_root,
                self.sandbox._raw_pool_mount / self.sandbox.owner_id / "data",
                (
                    self.sandbox._raw_pool_mount / self.sandbox.owner_id,
                    self.sandbox._raw_pool_mount / self.sandbox.owner_id / "data",
                    self.sandbox.pool_mount / self.sandbox.owner_id,
                    self.sandbox.data_root,
                ),
            ),
            (
                staging_root,
                raw_staging_root,
                (
                    self.sandbox._raw_pool_mount / ".xiaomi-plugin-hub-staging",
                    self.sandbox._raw_pool_mount / ".xiaomi-plugin-hub-staging" / self.sandbox.owner_id,
                    raw_staging_root,
                    self.sandbox.pool_mount / ".xiaomi-plugin-hub-staging",
                    self.sandbox.pool_mount / ".xiaomi-plugin-hub-staging" / self.sandbox.owner_id,
                    staging_root,
                ),
            ),
        ]
        matched_root: Path | None = None
        matched_bases: tuple[Path, ...] = ()
        rel: Path | None = None
        for canonical_root, raw_root, base_dirs in candidate_bases:
            for probe_root in (canonical_root, raw_root):
                try:
                    rel = raw_abs.relative_to(probe_root)
                    matched_root = canonical_root
                    matched_bases = base_dirs
                    break
                except ValueError:
                    continue
            if rel is not None:
                break
        if rel is None or not rel.parts or matched_root is None:
            raise OSError(errno.EACCES, "Refusing pool artifact outside owner data_root", str(candidate))

        for base_dir in matched_bases:
            try:
                st = os.lstat(base_dir)
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                raise OSError(errno.ELOOP, "Refusing symlinked pool root directory", str(candidate))

        curr = matched_root
        if not curr.exists():
            return False
        for seg in rel.parts[:-1]:
            curr = curr / seg
            try:
                st = os.lstat(curr)
            except FileNotFoundError:
                return False
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                raise OSError(errno.ELOOP, "Refusing symlinked parent directory for pool partial cleanup", str(candidate))

        try:
            resolved_root = matched_root.resolve(strict=True)
            resolved_parent = curr.resolve(strict=True)
            resolved_parent.relative_to(resolved_root)
        except (OSError, ValueError) as exc:
            raise OSError(errno.ELOOP, "Pool partial parent escaped owner data_root", str(candidate)) from exc
        return True

    def _safe_remove_partial_artifact(self, candidate: Path, *, check_exists: bool = False) -> None:
        if not self._verify_pool_artifact_parent_chain(candidate):
            return
        if check_exists:
            try:
                os.lstat(candidate)
            except FileNotFoundError:
                return
        self._artifact_remover(candidate)

    def create_nas_subdirectory(self, *, parent_path: str, name: str) -> tuple[str, list[str]]:
        with self._lock:
            created = self.sandbox.create_subdirectory(parent_path, name)
            dirs = self.sandbox.list_directories(parent_path)
            return created, dirs

    def _remove_managed_dir(self, dir_path: Path) -> None:
        if not (dir_path.exists() and not dir_path.is_symlink()):
            return
        if self._has_custom_artifact_remover:
            try:
                self._artifact_remover(dir_path)
            except IsADirectoryError:
                shutil.rmtree(dir_path)
        else:
            shutil.rmtree(dir_path)

    def _reclaim_deferred_partials_locked(self, acct: dict[str, Any], *, pool_ready: bool) -> bool:
        pending = list(acct.get("deferredPartialCleanup") or [])
        if not pending:
            return False
        remaining: list[str] = []
        dir_candidates: list[Path] = []
        for raw_p in pending:
            if not isinstance(raw_p, str) or not raw_p:
                continue
            p_obj = Path(raw_p)
            if self._is_pool_path(p_obj):
                if not pool_ready:
                    remaining.append(raw_p)
                    continue
                try:
                    if not self._verify_pool_artifact_parent_chain(p_obj):
                        continue
                except OSError:
                    remaining.append(raw_p)
                    continue
            if p_obj.is_dir() and not p_obj.is_symlink():
                dir_candidates.append(p_obj)
                continue
            try:
                self._safe_remove_partial_artifact(p_obj, check_exists=True)
            except OSError:
                remaining.append(raw_p)
        for dir_path in dir_candidates:
            if any(Path(f) == dir_path or dir_path in Path(f).parents for f in remaining):
                remaining.append(str(dir_path))
                continue
            try:
                self._remove_managed_dir(dir_path)
            except OSError:
                remaining.append(str(dir_path))
        if remaining != pending:
            acct["deferredPartialCleanup"] = remaining
            return True
        return False

    def _collect_account_wipe_candidates_locked(
        self,
        account_id: str,
        acct: dict[str, Any],
        *,
        pool_ready: bool | None = None,
    ) -> list[str]:
        if pool_ready is None:
            pool_ready = self.sandbox.is_pool_ready()
        candidate_artifacts: list[str] = list(acct.get("cleanupPendingArtifacts") or [])
        for raw_def in acct.get("deferredPartialCleanup") or []:
            if isinstance(raw_def, str) and raw_def not in candidate_artifacts:
                candidate_artifacts.append(raw_def)
        acct_slug = self._account_storage_slug(account_id)
        part_prefix = f".{self.provider_id}.{acct_slug}."

        for task in acct.get("tasks") or []:
            for p_str in task.get("partialArtifacts") or []:
                if isinstance(p_str, str) and p_str not in candidate_artifacts:
                    candidate_artifacts.append(p_str)
            nas_path_str = task.get("nasPath")
            if pool_ready and isinstance(nas_path_str, str):
                try:
                    _, host_nas = self.sandbox.normalize_logical_and_host_path(nas_path_str)
                    if host_nas.is_dir() and not host_nas.is_symlink():
                        for root_dir, dir_names, file_names in os.walk(host_nas, followlinks=False):
                            dir_names[:] = [
                                d for d in dir_names if not os.path.islink(os.path.join(root_dir, d))
                            ]
                            for fn in file_names:
                                if fn.startswith(part_prefix) and fn.endswith(".part"):
                                    found_p = str(Path(root_dir) / fn)
                                    if found_p not in candidate_artifacts:
                                        candidate_artifacts.append(found_p)
                except SecurityBoundaryError:
                    pass

        acct_dir = self.state_dir / "accounts" / acct_slug
        for managed_file in (
            acct_dir / "checkpoints.json",
            acct_dir / "dir-cache.json",
            acct_dir / "incremental-manifest.json",
            acct_dir / "sync.log",
        ):
            if (managed_file.exists() or managed_file.is_symlink()) and str(managed_file) not in candidate_artifacts:
                candidate_artifacts.append(str(managed_file))
        for sub_dir_name in ("partials", "manifests", "history", "baselines"):
            sub_dir = acct_dir / sub_dir_name
            if sub_dir.is_dir() and not sub_dir.is_symlink():
                for walk_root, dir_names, file_names in os.walk(sub_dir, followlinks=False):
                    kept_dirs: list[str] = []
                    for d_name in dir_names:
                        d_path = Path(walk_root) / d_name
                        if str(d_path) not in candidate_artifacts:
                            candidate_artifacts.append(str(d_path))
                        if not d_path.is_symlink():
                            kept_dirs.append(d_name)
                    dir_names[:] = kept_dirs
                    for f_name in file_names:
                        f_path = Path(walk_root) / f_name
                        if str(f_path) not in candidate_artifacts:
                            candidate_artifacts.append(str(f_path))
        if pool_ready:
            try:
                pool_partials_dir = self.sandbox.verify_existing_pool_staging_dir(
                    f"{self.provider_id}/{acct_slug}/partials"
                )
            except SecurityBoundaryError:
                pool_partials_dir = None
            if pool_partials_dir is not None and pool_partials_dir.is_dir() and not pool_partials_dir.is_symlink():
                for walk_root, dir_names, file_names in os.walk(pool_partials_dir, followlinks=False):
                    kept_dirs: list[str] = []
                    for d_name in dir_names:
                        d_path = Path(walk_root) / d_name
                        if str(d_path) not in candidate_artifacts:
                            candidate_artifacts.append(str(d_path))
                        if not d_path.is_symlink():
                            kept_dirs.append(d_name)
                    dir_names[:] = kept_dirs
                    for f_name in file_names:
                        f_path = Path(walk_root) / f_name
                        if str(f_path) not in candidate_artifacts:
                            candidate_artifacts.append(str(f_path))
        return candidate_artifacts

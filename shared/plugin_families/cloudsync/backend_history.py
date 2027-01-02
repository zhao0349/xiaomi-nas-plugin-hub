"""CloudSyncBackend task history buffering/pagination and tracked partial progress."""

from __future__ import annotations

import copy
import collections
import hashlib
import json
import re
import secrets
from http import HTTPStatus
from pathlib import Path
from typing import Any

from .private_io import (
    _read_bounded_private_json,
    _write_bounded_private_json,
)
from .security_bridge import (
    MAX_TRANSFER_HISTORY_ENTRIES,
    MAX_BACKEND_STATE_JSON_BYTES,
    VALID_DIRECTIONS,
    atomic_write_private_bytes,
    MAX_TRANSFER_HISTORY_JSON_BYTES,
    VALID_HISTORY_STATUSES,
    ensure_private_dir,
    make_security_error,
    security_error_cls,
)


class _CloudSyncHistoryMixin:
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
        except (OSError, security_error_cls()):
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
            raise make_security_error(
                "INVALID_TASK_ID",
                "缺少有效的任务标识 taskId",
                int(HTTPStatus.BAD_REQUEST),
            )
        if page < 1:
            raise make_security_error(
                "INVALID_PAGINATION",
                "页码 page 必须为大于等于 1 的整数",
                int(HTTPStatus.BAD_REQUEST),
            )
        if page_size < 1 or page_size > 100:
            raise make_security_error(
                "INVALID_PAGINATION",
                "每页条数 pageSize 必须在 1 到 100 之间",
                int(HTTPStatus.BAD_REQUEST),
            )
        if status_filter and status_filter not in VALID_HISTORY_STATUSES:
            raise make_security_error(
                "INVALID_HISTORY_STATUS",
                f"历史状态筛选仅支持 {', '.join(VALID_HISTORY_STATUSES)}",
                int(HTTPStatus.BAD_REQUEST),
            )
        with self._lock:
            active_id = self._state.get("activeAccountId")
            if not isinstance(active_id, str) or active_id not in self._state["accounts"]:
                raise make_security_error(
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
                raise make_security_error(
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
                raise make_security_error("ACCOUNT_NOT_CONNECTED", "当前无活跃账号")
            acct = self._state["accounts"][active_id]
            task = next((t for t in acct.get("tasks", []) if t["id"] == task_id), None)
            if task is None:
                raise make_security_error("TASK_NOT_FOUND", "找不到属于当前账号的同步任务", int(HTTPStatus.NOT_FOUND))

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

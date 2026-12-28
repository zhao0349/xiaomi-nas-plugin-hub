"""One ephemeral, explicitly injected rebuild workflow; not enabled in production.

The provider must enumerate a complete read-only cloud snapshot, using a temporary
path allocator, then re-enumerate cloud/evidence before applying the confirmed plan.
Its apply implementation publishes configuration through a callback inside the
ledger transaction, after all filesystem work. No client can inject a provider.
"""
from __future__ import annotations

import copy
import logging
import threading
import time
import uuid
from typing import Any

PREVIEW_TTL = 900
CONFLICTS = ("different", "unknown", "type_conflict")
DECISIONS = ("keep_cloud", "keep_local", "keep_both")


class RebuildWorkflow:
    """One scan/apply slot, kept in memory. Restart always invalidates confirmation."""

    def __init__(self, service: Any, provider: Any, error_type: type[Exception]) -> None:
        self.service = service
        self.provider = provider
        self.error_type = error_type
        self.record: dict[str, Any] | None = None
        self.thread: threading.Thread | None = None

    @property
    def available(self) -> bool:
        return self.provider is not None

    def require_available(self) -> None:
        if not self.available:
            raise self.error_type("REBUILD_UNAVAILABLE", "原位重建尚未正式启用", 409)

    def _identity(self, task: dict[str, Any]) -> tuple[str, int]:
        aid = task["accountId"]
        meta = self.service._accounts_meta.get(aid)
        if meta is None:
            raise self.error_type("REBUILD_CHANGED", "账号已变化，请重新扫描", 409)
        return str(meta.get("userId") or ""), self.service._session_gens.get(aid, 0)

    def overlaps(self, task_id: str, candidate_keys: Any) -> dict[str, Any] | None:
        """Called with service lock held. Only applying holds an exclusive reservation."""
        rec = self.record
        if rec is None or rec["state"] != "applying" or rec["task"]["id"] == task_id:
            return None
        # Keep logical and host keys captured at reservation time. If the
        # requested root gets renamed, its earlier keys remain reserved too.
        def overlap(a: tuple, b: tuple) -> bool:
            if not a or not b:
                return False
            n = min(len(a), len(b))
            return a[:n] == b[:n]
        ol, oh = rec["reservedKeys"]
        if any(overlap(cl, ol) or overlap(ch, oh) for cl, ch in candidate_keys):
            return rec["task"]
        return None

    def busy_for_account(self, aid: str) -> bool:
        rec = self.record
        return bool(rec and rec["state"] in ("scanning", "applying") and rec["task"]["accountId"] == aid)

    def busy(self) -> bool:
        rec = self.record
        return bool(rec and rec["state"] in ("scanning", "applying"))

    def interrupt(self) -> None:
        if self.busy():
            self.record["cancel"].set()

    def _get(self, preview_id: str) -> dict[str, Any]:
        self.require_available()
        rec = self.record
        if rec is None or rec["id"] != preview_id:
            raise self.error_type("REBUILD_PREVIEW_EXPIRED", "重建预览不存在或已失效，请重新扫描", 409)
        if rec["state"] == "ready" and time.monotonic() >= rec["deadline"]:
            rec["state"] = "expired"
            rec.pop("plan", None)
        return rec

    def _check(self, rec: dict[str, Any], logical_root: str) -> None:
        svc = self.service
        with svc._lock:
            task = rec["task"]
            if rec["cancel"].is_set() or svc._stop_event.is_set():
                raise self.error_type("REBUILD_CANCELLED", "已取消原位重建", 409)
            if (self.record is not rec or self._identity(task) != rec["identity"]
                    or logical_root != task["targetDir"]
                    or svc._resolve_path_keys(logical_root) != rec["rootKeys"]):
                raise self.error_type("REBUILD_CHANGED", "账号或目标目录已变化，请重新扫描", 409)
            svc._assert_no_cross_type_dir_conflict_locked(
                task_id=task["id"], task_type=task["taskType"], target_dir=logical_root, private_eff="",
            )

    @staticmethod
    def _allowed(item: Any) -> list[str]:
        if item.status == "different":
            return list(DECISIONS)
        if item.status in ("unknown", "type_conflict") and item.local is not None:
            return ["keep_local"]
        return []

    @staticmethod
    def _issue_reason(issue: Any, plan: Any) -> str:
        reason = str(issue.reason)
        if reason.startswith(("cannot inspect:", "cannot enumerate:")):
            return reason.split(":")[0] + "：请检查目录权限或文件状态"
        host_root = str(getattr(plan, "host_root", ""))
        return reason.replace(host_root, plan.logical_root) if host_root else reason

    def _view(self, rec: dict[str, Any]) -> dict[str, Any]:
        view = {"previewId": rec["id"], "state": rec["state"]}
        if "expiresAt" in rec:
            view["expiresAt"] = rec["expiresAt"]
        if "error" in rec:
            view.update(rec["error"])
        if rec["state"] == "completed":
            view.update(taskId=rec["task"]["id"], retainedCount=rec["retainedCount"], verifiedCount=rec["verifiedCount"])
        if rec["state"] == "ready":
            plan = rec["plan"]
            view.update(
                complete=plan.complete,
                evidenceStatus="same_task_archive" if plan.evidence else "none",
                entries=[{"relPath": item.rel_path, "status": item.status, "reason": item.reason,
                          "hasLocal": item.local is not None,
                          "allowedDecisions": self._allowed(item)}
                         for item in plan.entries],
                issues=[{"relPath": issue.rel_path, "reason": self._issue_reason(issue, plan)} for issue in plan.issues],
            )
        return view

    def status(self, preview_id: str) -> dict[str, Any]:
        with self.service._lock:
            return self._view(self._get(preview_id))

    def _launch(self, fn: Any) -> None:
        self.thread = threading.Thread(target=fn, daemon=True, name="mcb-rebuild")
        self.thread.start()

    def preview(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.require_available()
        svc = self.service
        with svc._lock:
            if svc._stop_event.is_set() or self.busy():
                raise self.error_type("REBUILD_BUSY", "已有原位重建工作或服务正在停止", 409)
            with svc._queue_cond:
                if svc._active_job is not None or svc._queue:
                    raise self.error_type("REBUILD_BUSY", "请等待现有备份任务完成后重试", 409)
            task = svc.save_task(payload, _rebuild_draft_id=f"task_{uuid.uuid4().hex[:10]}")
            rec = {"id": uuid.uuid4().hex, "state": "scanning", "task": task,
                   "identity": self._identity(task), "rootKeys": svc._resolve_path_keys(task["targetDir"]),
                   "cancel": threading.Event()}
            self.record = rec

            def scan() -> None:
                try:
                    plan = self.provider.preview(copy.deepcopy(task), cancel=rec["cancel"],
                                                 check_ownership=lambda root: self._check(rec, root))
                    with svc._lock:
                        self._check(rec, plan.logical_root)
                        rec.update(state="ready", plan=plan, deadline=time.monotonic() + PREVIEW_TTL,
                                   expiresAt=int(time.time()) + PREVIEW_TTL)
                        with svc._queue_cond:
                            svc._queue_cond.notify_all()
                except Exception as exc:
                    self._failed(rec, exc)

            self._launch(scan)
            return self._view(rec)

    def _failed(self, rec: dict[str, Any], exc: Exception) -> None:
        with self.service._lock:
            # Never report cancellation as proof that previously written data was rolled back.
            was_scanning = rec["state"] == "scanning"
            rec["state"] = "cancelled" if rec["cancel"].is_set() else "failed"
            code = "REBUILD_CANCELLED" if rec["cancel"].is_set() else getattr(exc, "code", "")
            messages = {
                "REBUILD_CANCELLED": "原位重建已取消。",
                "REBUILD_CHANGED": "账号、云端清单、旧账本或目标目录已变化，请重新扫描。",
                "TASK_DIR_CONFLICT": "目标目录已被其他任务占用，请解除冲突后重新扫描。",
                "REBUILD_INCOMPLETE": "云端清单或本地目录无法完整读取，请检查后重新扫描。",
            }
            if code not in messages:
                code = "REBUILD_INCOMPLETE" if was_scanning else "REBUILD_FAILED"
            message = messages.get(code, "原位重建未完成，请重新扫描。")
            if not was_scanning:
                message += "已成功写入的文件可能保留。"
            rec["error"] = {"errorCode": code, "error": message}
            rec.pop("plan", None)
        with self.service._queue_cond:
            self.service._queue_cond.notify_all()
        self.service._log(logging.WARNING, "rebuild_not_completed", exc_type=type(exc).__name__)

    def confirm(self, preview_id: str, decisions: Any) -> dict[str, Any]:
        svc = self.service
        with svc._lock:
            rec = self._get(preview_id)
            if rec["state"] != "ready":
                raise self.error_type("REBUILD_PREVIEW_EXPIRED", "预览当前不可确认，请重新扫描", 409)
            plan = rec["plan"]
            if not plan.complete:
                raise self.error_type("REBUILD_INCOMPLETE", "存在未完成或无法核实的扫描", 409)
            if not isinstance(decisions, dict) or any(not isinstance(v, str) or v not in DECISIONS for v in decisions.values()):
                raise self.error_type("REBUILD_INVALID_DECISIONS", "请明确选择冲突处理方式", 400)
            conflicts = {entry.rel_path: self._allowed(entry) for entry in plan.entries if entry.status in CONFLICTS}
            if set(decisions) - (set(conflicts) | {"*"}) or any(
                    decisions.get(path, decisions.get("*")) not in allowed for path, allowed in conflicts.items()):
                raise self.error_type("REBUILD_INVALID_DECISIONS", "请明确选择各冲突的处理方式", 400)
            self._check(rec, plan.logical_root)
            with svc._queue_cond:
                if svc._active_job is not None or svc._queue:
                    raise self.error_type("REBUILD_BUSY", "请等待现有备份任务结束再确认", 409)
            rec.update(state="applying", reservedKeys=rec["rootKeys"])
            task = rec["task"]
            decision_copy = dict(decisions)

            def apply() -> None:
                config_saved = False

                def publish_config(retained: tuple[str, ...]) -> None:
                    nonlocal config_saved
                    # Provider calls only after filesystem verification, inside ledger transaction.
                    with svc._lock:
                        self._check(rec, plan.logical_root)
                        if config_saved or task["id"] in svc._tasks:
                            raise self.error_type("REBUILD_CHANGED", "任务 ID 已占用", 409)
                        next_task = copy.deepcopy(task)
                        # Future normal sync cannot silently overwrite retained conflicts.
                        # This is an offline acceptance object, not a production task.
                        # Until ordinary sync consumes retained decisions, every
                        # sample remains non-runnable, including after restart.
                        next_task.update(enabled=False, schedule="manual",
                                         realtimeEnabled=False, rebuildReviewRequired=True)
                        svc._persist_task_locked(task["id"], next_task, reset_target=False)
                        config_saved = True

                try:
                    self._check(rec, plan.logical_root)
                    result = self.provider.apply(copy.deepcopy(task), plan, decision_copy, cancel=rec["cancel"],
                                                 check_ownership=lambda root: self._check(rec, root),
                                                 publish_config=publish_config, commit_lock=svc._lock)
                    with svc._lock:
                        if not config_saved:
                            raise RuntimeError("Provider did not publish the ledger-backed task")
                        rec.update(state="completed", retainedCount=len(result.retained), verifiedCount=len(result.verified))
                        rec.pop("plan", None)
                        with svc._queue_cond:
                            svc._queue_cond.notify_all()
                except Exception as exc:
                    with svc._lock:
                        if config_saved:
                            svc._tasks.pop(task["id"], None)
                            try:
                                svc._save_config_locked()
                            except Exception as rollback_exc:
                                svc._log(logging.ERROR, "rebuild_config_rollback_failed",
                                         exc_type=type(rollback_exc).__name__, persist=True)
                    self._failed(rec, exc)
            self._launch(apply)
            return self._view(rec)

    def cancel(self, preview_id: str) -> dict[str, Any]:
        with self.service._lock:
            rec = self._get(preview_id)
            if rec["state"] in ("scanning", "applying"):
                rec["cancel"].set()
            elif rec["state"] == "ready":
                rec["state"] = "cancelled"
                rec.pop("plan", None)
            return self._view(rec)

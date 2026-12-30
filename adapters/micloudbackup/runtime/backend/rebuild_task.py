"""Single in-place rebuild slot: read-only preview, confirmation and atomic task activation."""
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
            raise self.error_type("REBUILD_UNAVAILABLE", "当前服务不支持原位重建", 409)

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
        if any(overlap(cl, ol) or overlap(ch, oh) for cl, ch in candidate_keys
               for ol, oh in rec["reservedKeys"].values()):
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
                    or logical_root not in rec["rootKeys"]
                    or any(svc._resolve_path_keys(root) != keys for root, keys in rec["rootKeys"].items())):
                raise self.error_type("REBUILD_CHANGED", "账号或目标目录已变化，请重新扫描", 409)
            svc._assert_no_cross_type_dir_conflict_locked(
                task_id=task["id"], task_type=task["taskType"], target_dir=task["targetDir"], private_eff=task.get("privateEffectivePath") or "",
            )

    @staticmethod
    def _allowed(item: Any) -> list[str]:
        if item.status == "different":
            return list(DECISIONS)
        if item.status == "type_conflict" or (item.status == "unknown" and item.local is not None):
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
            entries, issues = [], []
            links = plan.linked_copies() if hasattr(plan, "linked_copies") else {}
            for rp in getattr(plan, "roots", (plan,)):
                private = rp.logical_root != plan.logical_root
                for e in rp.entries:
                    reason = e.reason
                    if (getattr(plan, "context", None) and e.cloud and
                            plan.context.snapshot.item_metadata.get(e.cloud.item_id, {}).get("generated")):
                        reason = "根据本次云端数据生成的文件内容比较，并非云端文件 SHA-1。" + reason
                    key = rp.logical_root + "/" + e.rel_path if private else e.rel_path
                    entries.append({"decisionKey": key, **({"copyWith": links[key]} if key in links else {}),
                                    "private": private, "relPath": e.rel_path, "status": e.status,
                                    "reason": reason, "hasLocal": e.local is not None,
                                    "allowedDecisions": self._allowed(e)})
                issues.extend({"relPath": issue.rel_path, "private": private, "reason": self._issue_reason(issue, rp)}
                              for issue in rp.issues)
            view.update(complete=plan.complete, evidenceStatus="same_task_archive" if plan.evidence else "none",
                        entries=entries, issues=issues)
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
                   "identity": self._identity(task), "rootKeys": {r: svc._resolve_path_keys(r) for r in (task["targetDir"], task.get("privateEffectivePath")) if r},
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
            code = getattr(exc, "code", "")
            if rec["cancel"].is_set() and code != "REBUILD_CONFIG_ROLLBACK_FAILED":
                code = "REBUILD_CANCELLED"
            rec["state"] = "cancelled" if code == "REBUILD_CANCELLED" else "failed"
            messages = {
                "REBUILD_CANCELLED": "原位重建已取消。",
                "REBUILD_CONFIG_ROLLBACK_FAILED": "重建未提交，磁盘上的任务配置可能残留。请勿重复创建；先检查配置目录是否可写，重启插件并核对任务列表。",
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

    def _resolve_decisions(self, plan: Any, decisions: Any, groups: Any) -> dict[str, str]:
        invalid = self.error_type("REBUILD_INVALID_DECISIONS", "请明确选择各冲突允许的处理方式", 400)
        if not isinstance(decisions, dict) or not isinstance(groups, (dict, type(None))):
            raise invalid
        conflicts = {}
        allowed_groups = {}
        for root in getattr(plan, "roots", (plan,)):
            for entry in root.entries:
                if entry.status not in CONFLICTS:
                    continue
                key = entry.rel_path if root.logical_root == plan.logical_root else root.logical_root + "/" + entry.rel_path
                allowed = self._allowed(entry)
                group = entry.status + ":" + ",".join(allowed)
                conflicts[key] = group
                allowed_groups[group] = allowed
        if (any(key not in allowed_groups or choice not in allowed_groups[key] for key, choice in (groups or {}).items())
                or set(decisions) - set(conflicts) - ({"*"} if groups is None else set())
                or any(choice not in DECISIONS for choice in decisions.values())):
            raise invalid
        choices = {key: decisions.get(key, decisions.get("*") if groups is None else groups.get(group))
                   for key, group in conflicts.items()}
        links = plan.linked_copies() if hasattr(plan, "linked_copies") else {}
        for key, primary in links.items():
            if key in conflicts and choices.get(primary) == "keep_both":
                if key in decisions and decisions[key] != "keep_both":
                    raise self.error_type("REBUILD_INVALID_DECISIONS", "附属文件须随主文件保留副本，请检查单项选择", 400)
                choices[key] = "keep_both"
        if any(choice not in allowed_groups[conflicts[key]] for key, choice in choices.items()):
            raise invalid
        return choices

    def confirm(self, preview_id: str, decisions: Any, group_defaults: Any = None) -> dict[str, Any]:
        svc = self.service
        with svc._lock:
            rec = self._get(preview_id)
            if rec["state"] != "ready":
                raise self.error_type("REBUILD_PREVIEW_EXPIRED", "预览当前不可确认，请重新扫描", 409)
            plan = rec["plan"]
            if not plan.complete:
                raise self.error_type("REBUILD_INCOMPLETE", "存在未完成或无法核实的扫描", 409)
            resolved = self._resolve_decisions(plan, decisions, group_defaults)
            self._check(rec, plan.logical_root)
            with svc._queue_cond:
                if svc._active_job is not None or svc._queue:
                    raise self.error_type("REBUILD_BUSY", "请等待现有备份任务结束再确认", 409)
            rec.update(state="applying", reservedKeys=rec["rootKeys"])
            task = rec["task"]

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
                        next_task["rebuildCommittedTask"] = True
                        svc._persist_task_locked(task["id"], next_task, reset_target=False)
                        config_saved = True

                try:
                    self._check(rec, plan.logical_root)
                    result = self.provider.apply(copy.deepcopy(task), plan, resolved, cancel=rec["cancel"],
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
                                exc = self.error_type("REBUILD_CONFIG_ROLLBACK_FAILED", "配置回滚失败", 500)
                                svc._log(logging.ERROR, "rebuild_config_rollback_failed",
                                         exc_type=type(rollback_exc).__name__, persist=True)
                    self._failed(rec, exc)
                    return
                svc._reconcile_realtime()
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

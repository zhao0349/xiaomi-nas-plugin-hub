"""Batch update orchestration, notifications, and boot reconciliation for UpdateCenter."""

from __future__ import annotations

import copy
import logging
import secrets
import threading
from typing import Any

from . import log_utils
from .installer import HubError
from .manifest import PLUGIN_ID_RE, compare_semver
from .market_sources import OFFICIAL
from .operations import OperationConflictError
from .security import SecurityBoundaryError
from .version import parse_version

ACTIVE_BATCH_STATUSES = frozenset({"running", "waiting_hub_restart"})
TERMINAL_BATCH_STATUSES = frozenset({"completed", "cancelled", "failed"})
HUB_WATCH_INTERVAL_SEC = 1.5
MAX_BATCH_TARGETS = 64


def _validate_target_key(target_key: str) -> tuple[str, str]:
    """Validate and parse target key into (target_type, target_id)."""
    if not isinstance(target_key, str):
        raise HubError("更新目标标识无效。", code="INVALID_REQUEST", status_code=400)
    cleaned = target_key.strip()
    if cleaned == "hub":
        return "hub", "hub"
    if cleaned.startswith("plugin:"):
        pid = cleaned.removeprefix("plugin:")
        if PLUGIN_ID_RE.fullmatch(pid):
            return "plugin", pid
    raise HubError("更新目标标识无效。", code="INVALID_REQUEST", status_code=400)


def _canonical_target_key(target_key: str) -> tuple[str, str, str]:
    """Validate target key and return (target_type, target_id, canonical_key)."""
    target_type, target_id = _validate_target_key(target_key)
    canonical_key = "hub" if target_type == "hub" else f"plugin:{target_id}"
    return target_type, target_id, canonical_key


def _safe_compare_semver(left: str, right: str) -> int | None:
    try:
        return compare_semver(left, right)
    except ValueError:
        return None


def _safe_compare_hub(left: str, right: str) -> int | None:
    try:
        lv = parse_version(left)
        rv = parse_version(right)
        return -1 if lv < rv else (1 if lv > rv else 0)
    except ValueError:
        return None


def has_active_batch(self) -> bool:
    with self._lock:
        return bool(self._batch and self._batch.get("status") in ACTIVE_BATCH_STATUSES)

def _batch_notification_id(self, batch_id: str) -> str:
    return f"hub:batch-update:{batch_id}"

def _push_batch_notification(self, batch: dict[str, Any] | None) -> None:
    if self.notification_center is None or batch is None:
        return
    batch_id = str(batch["batchId"])
    items: list[dict[str, Any]] = batch.get("items") or []
    total = len(items)
    done_count = sum(1 for it in items if it.get("status") == "succeeded")
    failed_count = sum(1 for it in items if it.get("status") in ("failed", "interrupted"))
    cancelled_count = sum(1 for it in items if it.get("status") == "cancelled")
    skipped_count = sum(1 for it in items if it.get("status") == "skipped")
    b_status = str(batch.get("status") or "running")
    active_item = next(
        (it for it in items if it.get("status") in ("running", "waiting_restart")),
        None,
    )

    if b_status in ACTIVE_BATCH_STATUSES:
        notif_status = "running"
        if b_status == "waiting_hub_restart":
            title = f"批量更新（{done_count + 1}/{total}）：Hub 本体"
            stage = "正在更新 Hub 本体"
            remaining = sum(1 for it in items if it.get("status") == "queued")
            detail = (
                f"升级期间面板会短暂重连，重启后自动续跑剩余 {remaining} 款插件。"
                if remaining > 0
                else "升级期间面板会短暂重连，完成后自动恢复。"
            )
            progress_mode = "indeterminate"
            percent: float | None = None
        elif active_item is not None:
            idx = items.index(active_item) + 1
            name = str(active_item.get("name") or active_item.get("targetId"))
            title = f"批量更新（{idx}/{total}）：{name}"
            stage = str(active_item.get("stage") or "正在更新")
            detail = str(active_item.get("detail") or "")
            item_pct = active_item.get("percent")
            if isinstance(item_pct, (int, float)) and not isinstance(item_pct, bool):
                overall = ((done_count + failed_count + max(0.0, min(100.0, float(item_pct))) / 100.0) / max(1, total)) * 100.0
                progress_mode = "determinate"
                percent = round(min(99.0, overall), 1)
            else:
                overall = ((done_count + failed_count) / max(1, total)) * 100.0
                if overall > 0:
                    progress_mode = "determinate"
                    percent = round(min(99.0, overall), 1)
                else:
                    progress_mode = "indeterminate"
                    percent = None
        else:
            title = f"批量更新（{done_count}/{total}）"
            stage = "准备更新队列"
            detail = ""
            progress_mode = "indeterminate"
            percent = None

        action_kind = "hub_cancel_batch_update" if not batch.get("cancelRequested") else None
        action_target = batch_id if action_kind else None
        error = None
    else:
        progress_mode = "indeterminate"
        percent = None
        action_kind = None
        action_target = None
        has_interrupted = any(it.get("status") == "interrupted" for it in items)
        if has_interrupted:
            notif_status = "interrupted"
            title = f"批量更新已中断（成功 {done_count}/{total}）"
            stage = "服务重启中断"
            detail = "请刷新确认当前插件状态后按需重试。"
            error = "服务重启导致批量更新中断"
            action_kind = "hub_open_update_center"
            action_target = batch_id
        elif failed_count > 0:
            notif_status = "failed"
            title = f"批量更新完成（成功 {done_count}，失败 {failed_count}）"
            parts = [f"成功 {done_count} 项", f"失败 {failed_count} 项"]
            if skipped_count:
                parts.append(f"跳过 {skipped_count} 项")
            if cancelled_count:
                parts.append(f"取消 {cancelled_count} 项")
            stage = "部分更新未完成"
            detail = "；".join(parts)
            first_err = next((it.get("error") for it in items if it.get("error")), None)
            error = str(first_err) if first_err else detail
            action_kind = "hub_open_update_center"
            action_target = batch_id
        elif b_status == "cancelled":
            notif_status = "succeeded"
            title = f"批量更新已取消（成功 {done_count}，已取消 {cancelled_count}）"
            stage = "已取消剩余更新"
            detail = f"已安全完成 {done_count} 项，已取消 {cancelled_count} 项。"
            error = None
        else:
            notif_status = "succeeded"
            title = f"批量更新已完成（共 {done_count} 项）"
            stage = "已完成"
            detail = f"全部 {done_count} 项组件已更新至目标版本。"
            error = None

    payload: dict[str, Any] = {
        "id": self._batch_notification_id(batch_id),
        "ownerLabel": "插件中心",
        "title": title,
        "status": notif_status,
        "stage": stage,
        "progressMode": progress_mode,
        "percent": percent,
        "detail": detail,
        "error": error,
        "actionKind": action_kind,
        "actionTarget": action_target,
        "testId": "hub-batch-update-notification",
    }
    try:
        self.notification_center.upsert_hub_notification(payload)
    except Exception:
        pass

def start_batch(self, targets: list[str]) -> dict[str, Any]:
    if not isinstance(targets, list) or not targets:
        raise HubError("请至少选择一项要更新的组件。", code="INVALID_REQUEST", status_code=400)
    if len(targets) > MAX_BATCH_TARGETS:
        raise HubError("单次批量更新目标数量超出上限。", code="INVALID_REQUEST", status_code=400)

    deduped: list[str] = []
    seen: set[str] = set()
    for raw in targets:
        if not isinstance(raw, str):
            raise HubError("批量更新目标格式无效。", code="INVALID_REQUEST", status_code=400)
        key = raw.strip()
        _validate_target_key(key)
        if key not in seen:
            seen.add(key)
            deduped.append(key)

    with self._lock:
        if self._batch and self._batch.get("status") in ACTIVE_BATCH_STATUSES:
            raise HubError("已有批量更新任务正在进行中。", code="OPERATION_IN_PROGRESS", status_code=409)

    # Check active host lifecycle operations or Hub update in progress.
    active_ops = [
        op for op in self.operation_coordinator.list_operations()
        if isinstance(op, dict) and op.get("operationStatus") in ("queued", "running")
    ]
    if active_ops:
        raise HubError("存在冲突的插件操作正在进行，请等待当前任务完成。", code="OPERATION_IN_PROGRESS", status_code=409)
    try:
        if self.hub_updater.status().get("status") == "installing":
            raise HubError("Hub 更新正在进行中。", code="OPERATION_IN_PROGRESS", status_code=409)
    except SecurityBoundaryError as exc:
        raise HubError(exc.message, code=exc.code, status_code=exc.status) from exc

    snap = self.snapshot(trigger_background_refresh=False)
    hub_item = snap["hub"]
    plugins_by_key = {p["targetKey"]: p for p in snap["plugins"]}

    includes_hub = "hub" in seen
    hub_target_ver: str | None = None
    hub_manifest_sha: str | None = None
    if includes_hub:
        if not hub_item["hasUpdate"] or hub_item["ignored"] or not hub_item["eligible"]:
            reason = hub_item.get("ineligibleReason") or (
                "Hub 更新已被忽略。" if hub_item["ignored"] else "当前没有可安装的 Hub 更新。"
            )
            raise HubError(reason, code="UPDATE_NOT_ELIGIBLE", status_code=409)
        hub_raw = self.hub_updater.cached_release_status(start_background_refresh=False, skip_refresh=True)
        hub_manifest_sha = hub_raw.get("manifestSha256")
        hub_target_ver = hub_raw.get("latestVersion")
        if not hub_manifest_sha or not hub_target_ver:
            raise HubError("请先重新检查 Hub 更新后再发起批量更新。", code="UPDATE_CHECK_REQUIRED", status_code=409)

    ordered_items: list[dict[str, Any]] = []
    if includes_hub and hub_target_ver:
        ordered_items.append(
            {
                "targetKey": "hub",
                "targetType": "hub",
                "targetId": "hub",
                "name": "Hub 本体",
                "sourceId": OFFICIAL,
                "sourceName": "内置第一方源",
                "fromVersion": self._hub_version(),
                "toVersion": str(hub_target_ver),
                "status": "queued",
                "stage": "等待更新",
                "detail": "",
                "percent": None,
                "progressMode": "indeterminate",
                "errorCode": None,
                "error": None,
                "operationId": None,
            }
        )

    for key in deduped:
        if key == "hub":
            continue
        p_item = plugins_by_key.get(key)
        if not p_item:
            raise HubError(f"未找到可更新插件：{key}", code="PLUGIN_NOT_FOUND", status_code=404)
        if not p_item["hasUpdate"] or p_item["ignored"] or not p_item["eligible"]:
            reason = p_item.get("ineligibleReason") or (
                f"插件「{p_item['name']}」的更新已被忽略。"
                if p_item["ignored"]
                else f"插件「{p_item['name']}」当前没有可用更新。"
            )
            raise HubError(reason, code="UPDATE_NOT_ELIGIBLE", status_code=409)
        if p_item.get("requiresHubUpgrade") and not includes_hub:
            raise HubError(
                f"插件「{p_item['name']}」需要新版 Hub（{hub_item.get('latestVersion') or ''}），请一并勾选 Hub 更新。",
                code="PLUGIN_INCOMPATIBLE",
                status_code=409,
            )
        ordered_items.append(
            {
                "targetKey": key,
                "targetType": "plugin",
                "targetId": p_item["id"],
                "name": p_item["name"],
                "sourceId": p_item["sourceId"],
                "sourceName": p_item["sourceName"],
                "fromVersion": p_item["installedVersion"],
                "toVersion": p_item["latestVersion"],
                "status": "queued",
                "stage": "排队中",
                "detail": "",
                "percent": None,
                "progressMode": "indeterminate",
                "errorCode": None,
                "error": None,
                "operationId": None,
            }
        )

    now = int(self.wall_clock())
    batch_id = f"batch-{secrets.token_hex(6)}"
    batch: dict[str, Any] = {
        "batchId": batch_id,
        "status": "waiting_hub_restart" if includes_hub else "running",
        "createdAt": now,
        "updatedAt": now,
        "finishedAt": None,
        "cancelRequested": False,
        "currentTarget": ordered_items[0]["targetKey"],
        "hubFromVersion": self._hub_version() if includes_hub else None,
        "hubTargetVersion": str(hub_target_ver) if includes_hub and hub_target_ver else None,
        "items": ordered_items,
    }
    with self._lock:
        if self._batch and self._batch.get("status") in ACTIVE_BATCH_STATUSES:
            raise HubError("已有批量更新任务正在进行中。", code="OPERATION_IN_PROGRESS", status_code=409)
        self._batch = batch
        if includes_hub:
            ordered_items[0]["status"] = "running"
            ordered_items[0]["stage"] = "正在启动 Hub 更新服务"
        self._persist_batch_locked()
        batch_snapshot = copy.deepcopy(self._batch)

    self._push_batch_notification(batch_snapshot)

    if includes_hub and hub_target_ver and hub_manifest_sha:
        if self.auto_updater is not None:
            try:
                self.auto_updater.clear_pause("hub")
            except Exception:
                pass
        try:
            self.hub_updater.install_for_batch(str(hub_target_ver), str(hub_manifest_sha))
        except SecurityBoundaryError as exc:
            self._fail_hub_batch(batch_id, exc.message, error_code=exc.code)
            raise HubError(exc.message, code=exc.code, status_code=exc.status) from exc
        self._start_hub_watch(batch_id)
    else:
        self._start_plugin_queue_thread(batch_id)

    return {
        "batch": self._current_batch_copy(),
        **self.snapshot(trigger_background_refresh=False),
    }

def _current_batch_copy(self) -> dict[str, Any] | None:
    with self._lock:
        return copy.deepcopy(self._batch)

def _fail_hub_batch(self, batch_id: str, message: str, *, error_code: str = "UPDATE_FAILED") -> None:
    now = int(self.wall_clock())
    with self._lock:
        batch = self._batch
        if not batch or batch.get("batchId") != batch_id:
            return
        for item in batch["items"]:
            if item["targetType"] == "hub":
                item["status"] = "failed"
                item["stage"] = "更新失败"
                item["detail"] = message
                item["errorCode"] = error_code
                item["error"] = message
            elif item["status"] == "queued":
                item["status"] = "skipped"
                item["stage"] = "已跳过"
                item["detail"] = "Hub 更新失败，已中止后续插件更新"
                item["error"] = "Hub 更新失败，已中止后续插件更新"
        batch["status"] = "failed"
        batch["currentTarget"] = None
        batch["updatedAt"] = now
        batch["finishedAt"] = now
        self._persist_batch_locked()
        snap = copy.deepcopy(batch)
    self._push_batch_notification(snap)

def _start_hub_watch(self, batch_id: str) -> None:
    with self._lock:
        if (
            self._hub_watch_thread is not None
            and self._hub_watch_thread.is_alive()
            and self._hub_watch_batch_id == batch_id
        ):
            return

        def _watch() -> None:
            while not self._stop_event.wait(self._hub_watch_interval_sec):
                with self._lock:
                    batch = self._batch
                    if (
                        not batch
                        or batch.get("batchId") != batch_id
                        or batch.get("status") != "waiting_hub_restart"
                    ):
                        return
                try:
                    st = self.hub_updater.status()
                except SecurityBoundaryError:
                    continue
                cur_status = str(st.get("status") or "")
                if cur_status == "failed":
                    self._fail_hub_batch(
                        batch_id,
                        str(st.get("message") or "Hub 更新失败，已中止后续插件更新"),
                    )
                    return
                if cur_status == "succeeded":
                    # If the running process wasn't restarted yet (e.g. unit test), let boot reconciliation handle it.
                    return

        t = threading.Thread(target=_watch, name=f"hub-batch-watch-{batch_id[-6:]}", daemon=True)
        self._hub_watch_batch_id = batch_id
        self._hub_watch_thread = t
        t.start()

def _start_plugin_queue_thread(self, batch_id: str) -> None:
    with self._lock:
        if (
            self._worker_thread is not None
            and self._worker_thread.is_alive()
            and self._worker_batch_id == batch_id
        ):
            return
        t = threading.Thread(
            target=self._run_plugin_queue,
            args=(batch_id,),
            name=f"hub-batch-{batch_id[-6:]}",
            daemon=True,
        )
        self._worker_batch_id = batch_id
        self._worker_thread = t
        t.start()

def _finalize_plugin_queue(self, batch_id: str) -> None:
    now = int(self.wall_clock())
    with self._lock:
        batch = self._batch
        if not batch or batch.get("batchId") != batch_id:
            return
        items = batch["items"]
        has_cancelled = any(it.get("status") == "cancelled" for it in items)
        has_failed = any(it.get("status") in ("failed", "interrupted") for it in items)
        has_succeeded = any(it.get("status") == "succeeded" for it in items)
        if has_cancelled:
            batch["status"] = "cancelled"
        elif has_failed and not has_succeeded:
            batch["status"] = "failed"
        else:
            batch["status"] = "completed"
        batch["currentTarget"] = None
        batch["updatedAt"] = now
        batch["finishedAt"] = now
        self._persist_batch_locked()
        snap = copy.deepcopy(batch)
    self._push_batch_notification(snap)

def _run_plugin_queue(self, batch_id: str) -> None:
    while not self._stop_event.is_set():
        with self._lock:
            batch = self._batch
            if not batch or batch.get("batchId") != batch_id or batch.get("status") != "running":
                return
            if batch.get("cancelRequested"):
                for it in batch["items"]:
                    if it.get("status") == "queued":
                        it["status"] = "cancelled"
                        it["stage"] = "已取消"
                        it["detail"] = "用户取消了剩余更新"
                break
            next_item = next((it for it in batch["items"] if it.get("status") == "queued"), None)
            if next_item is None:
                break
            pid = str(next_item["targetId"])
            name = str(next_item["name"])
            source_id = str(next_item["sourceId"])
            target_ver = str(next_item["toVersion"])
            now = int(self.wall_clock())
            next_item["status"] = "running"
            next_item["stage"] = "准备下载" if self.online_catalog else "正在安装"
            next_item["detail"] = ""
            next_item["percent"] = 0.0 if self.online_catalog else None
            next_item["progressMode"] = "determinate" if self.online_catalog else "indeterminate"
            batch["currentTarget"] = next_item["targetKey"]
            batch["updatedAt"] = now
            self._persist_batch_locked()
            snap = copy.deepcopy(batch)

        self._push_batch_notification(snap)

        def _progress_cb(
            op_id: str,
            *,
            stage: str | None = None,
            progress_mode: str | None = None,
            percent: float | None = None,
            detail: str | None = None,
            _pid: str = pid,
        ) -> None:
            self.operation_coordinator.update_progress(
                op_id,
                stage=stage,
                progress_mode=progress_mode,
                percent=percent,
                detail=detail,
            )
            with self._lock:
                cur_batch = self._batch
                if not cur_batch or cur_batch.get("batchId") != batch_id:
                    return
                cur_item = next(
                    (it for it in cur_batch["items"] if it.get("targetKey") == f"plugin:{_pid}"),
                    None,
                )
                if cur_item is None or cur_item.get("status") != "running":
                    return
                if op_id:
                    cur_item["operationId"] = op_id
                if stage is not None:
                    stage_map = {
                        "queued": "排队中",
                        "downloading": "正在下载",
                        "installing": "正在安装",
                    }
                    cur_item["stage"] = stage_map.get(stage, stage)
                if progress_mode is not None:
                    cur_item["progressMode"] = progress_mode
                if progress_mode == "indeterminate":
                    cur_item["percent"] = None
                elif percent is not None:
                    cur_item["percent"] = round(max(0.0, min(100.0, float(percent))), 1)
                if detail is not None:
                    cur_item["detail"] = detail
                cur_batch["updatedAt"] = int(self.wall_clock())
                notif_snap = copy.deepcopy(cur_batch)
            self._push_batch_notification(notif_snap)

        def _runner(
            op_id: str,
            *,
            _pid: str = pid,
            _src: str = source_id,
        ) -> dict[str, Any]:
            with self._lock:
                cur_batch = self._batch
                if cur_batch and cur_batch.get("batchId") == batch_id:
                    cur_item = next(
                        (it for it in cur_batch["items"] if it.get("targetKey") == f"plugin:{_pid}"),
                        None,
                    )
                    if cur_item is not None:
                        cur_item["operationId"] = op_id
            with self._acquire_deploy_lock():
                if self.online_catalog:
                    return self.distribution.install_online(
                        _pid,
                        clean_mode="none",
                        source_id=_src,
                        operation_id=op_id,
                        progress=_progress_cb,
                    )
                return self.installer.install(_pid, clean_mode="none")

        try:
            _status_code, op_res = self.operation_coordinator.run_operation(
                kind="plugin_install",
                target=pid,
                resource_key=f"plugin:{pid}",
                lock_scopes=[f"plugin:{pid}", "host:lifecycle"],
                title=f"批量更新插件 {name}",
                initial_stage="queued" if self.online_catalog else "installing",
                runner_fn=_runner,
                wait_timeout_sec=None,
                suppress_notification=True,
            )
        except (HubError, SecurityBoundaryError) as exc:
            err_code = str(getattr(exc, "code", None) or "PLUGIN_INSTALL_FAILED")
            if err_code == "INSTALL_CANCELLED":
                with self._lock:
                    cur_batch = self._batch
                    if cur_batch and cur_batch.get("batchId") == batch_id:
                        for it in cur_batch["items"]:
                            if it.get("targetKey") == f"plugin:{pid}":
                                it["status"] = "cancelled"
                                it["stage"] = "已取消"
                                it["detail"] = "已取消下载"
                                it["percent"] = None
                                it["progressMode"] = "indeterminate"
                                it["operationId"] = None
                            elif it.get("status") == "queued":
                                it["status"] = "cancelled"
                                it["stage"] = "已取消"
                                it["detail"] = "用户取消了剩余更新"
                        cur_batch["updatedAt"] = int(self.wall_clock())
                        self._persist_batch_locked()
                break
            with self._lock:
                cur_batch = self._batch
                if cur_batch and cur_batch.get("batchId") == batch_id:
                    cur_item = next(
                        (it for it in cur_batch["items"] if it.get("targetKey") == f"plugin:{pid}"),
                        None,
                    )
                    if cur_item is not None:
                        cur_item["status"] = "failed"
                        cur_item["stage"] = "更新失败"
                        cur_item["detail"] = str(exc)
                        cur_item["errorCode"] = err_code
                        cur_item["error"] = str(exc)
                        cur_item["percent"] = None
                        cur_item["progressMode"] = "indeterminate"
                        cur_item["operationId"] = None
                    cur_batch["updatedAt"] = int(self.wall_clock())
                    self._persist_batch_locked()
                    snap = copy.deepcopy(cur_batch)
                else:
                    snap = None
            self._push_batch_notification(snap)
        except OperationConflictError as exc:
            with self._lock:
                cur_batch = self._batch
                if cur_batch and cur_batch.get("batchId") == batch_id:
                    cur_item = next(
                        (it for it in cur_batch["items"] if it.get("targetKey") == f"plugin:{pid}"),
                        None,
                    )
                    if cur_item is not None:
                        cur_item["status"] = "failed"
                        cur_item["stage"] = "更新失败"
                        cur_item["detail"] = exc.message
                        cur_item["errorCode"] = exc.code
                        cur_item["error"] = exc.message
                        cur_item["percent"] = None
                        cur_item["progressMode"] = "indeterminate"
                        cur_item["operationId"] = None
                    cur_batch["updatedAt"] = int(self.wall_clock())
                    self._persist_batch_locked()
                    snap = copy.deepcopy(cur_batch)
                else:
                    snap = None
            self._push_batch_notification(snap)
        except Exception as exc:
            with self._lock:
                cur_batch = self._batch
                if cur_batch and cur_batch.get("batchId") == batch_id:
                    cur_item = next(
                        (it for it in cur_batch["items"] if it.get("targetKey") == f"plugin:{pid}"),
                        None,
                    )
                    if cur_item is not None:
                        msg = str(exc) or "插件更新失败"
                        cur_item["status"] = "failed"
                        cur_item["stage"] = "更新失败"
                        cur_item["detail"] = msg
                        cur_item["errorCode"] = "PLUGIN_INSTALL_FAILED"
                        cur_item["error"] = msg
                        cur_item["percent"] = None
                        cur_item["progressMode"] = "indeterminate"
                        cur_item["operationId"] = None
                    cur_batch["updatedAt"] = int(self.wall_clock())
                    self._persist_batch_locked()
                    snap = copy.deepcopy(cur_batch)
                else:
                    snap = None
            self._push_batch_notification(snap)
        else:
            raw_ver = op_res.get("version") if isinstance(op_res, dict) else None
            installed_ver = raw_ver.strip() if isinstance(raw_ver, str) and raw_ver.strip() else target_ver
            if self.auto_updater is not None:
                try:
                    self.auto_updater.clear_pause(f"plugin:{pid}")
                except Exception:
                    pass
            self.on_plugin_installed(pid, installed_ver)
            with self._lock:
                cur_batch = self._batch
                if cur_batch and cur_batch.get("batchId") == batch_id:
                    cur_item = next(
                        (it for it in cur_batch["items"] if it.get("targetKey") == f"plugin:{pid}"),
                        None,
                    )
                    if cur_item is not None:
                        cur_item["status"] = "succeeded"
                        cur_item["stage"] = "已完成"
                        cur_item["toVersion"] = installed_ver
                        cur_item["detail"] = f"已更新至 {installed_ver}"
                        cur_item["percent"] = 100.0
                        cur_item["progressMode"] = "determinate"
                        cur_item["operationId"] = None
                    cur_batch["updatedAt"] = int(self.wall_clock())
                    self._persist_batch_locked()
                    snap = copy.deepcopy(cur_batch)
                else:
                    snap = None
            self._push_batch_notification(snap)

    if not self._stop_event.is_set():
        self._finalize_plugin_queue(batch_id)

def cancel_batch(self) -> dict[str, Any]:
    active_op_id: str | None = None
    with self._lock:
        batch = self._batch
        if not batch or batch.get("status") not in ACTIVE_BATCH_STATUSES:
            return {
                "batch": copy.deepcopy(batch),
                **self.snapshot(trigger_background_refresh=False),
            }
        batch["cancelRequested"] = True
        for it in batch["items"]:
            if it.get("status") == "queued":
                it["status"] = "cancelled"
                it["stage"] = "已取消"
                it["detail"] = "用户取消了剩余更新"
            elif it.get("status") == "running" and it.get("targetType") == "plugin":
                op_id = it.get("operationId")
                if isinstance(op_id, str) and op_id:
                    active_op_id = op_id
        batch["updatedAt"] = int(self.wall_clock())
        self._persist_batch_locked()
        snap = copy.deepcopy(batch)

    if active_op_id and self.online_catalog:
        try:
            self.distribution.cancel(active_op_id)
        except HubError:
            # Already past download phase; let current plugin finish safely.
            pass

    self._push_batch_notification(snap)
    return {
        "batch": self._current_batch_copy(),
        **self.snapshot(trigger_background_refresh=False),
    }

def reconcile_on_boot(self) -> None:
    """Resume queued plugin updates after a Hub upgrade restart, or mark aborted batches."""
    with self._lock:
        batch = self._batch
        if not batch:
            return
        b_status = str(batch.get("status") or "")
        if b_status not in ACTIVE_BATCH_STATUSES:
            return
        batch_id = str(batch["batchId"])

    if b_status == "waiting_hub_restart":
        target_hub_ver = str(batch.get("hubTargetVersion") or "")
        cmp = _safe_compare_hub(self._hub_version(), target_hub_ver) if target_hub_ver else 0
        if cmp is not None and cmp >= 0:
            now = int(self.wall_clock())
            resume_queue = False
            with self._lock:
                cur = self._batch
                if not cur or cur.get("batchId") != batch_id:
                    return
                for it in cur["items"]:
                    if it.get("targetType") == "hub":
                        it["status"] = "succeeded"
                        it["stage"] = "已完成"
                        it["detail"] = f"已更新至 {self._hub_version()}"
                has_queued = any(it.get("status") == "queued" for it in cur["items"])
                if has_queued and not cur.get("cancelRequested"):
                    cur["status"] = "running"
                    cur["updatedAt"] = now
                    resume_queue = True
                else:
                    if cur.get("cancelRequested"):
                        for it in cur["items"]:
                            if it.get("status") == "queued":
                                it["status"] = "cancelled"
                                it["stage"] = "已取消"
                                it["detail"] = "用户取消了剩余更新"
                    has_cancelled = any(it.get("status") == "cancelled" for it in cur["items"])
                    cur["status"] = "cancelled" if has_cancelled else "completed"
                    cur["currentTarget"] = None
                    cur["updatedAt"] = now
                    cur["finishedAt"] = now
                self._persist_batch_locked()
                snap = copy.deepcopy(cur)
            self._push_batch_notification(snap)
            if resume_queue:
                log_utils.log_event(
                    self._logger,
                    logging.INFO,
                    "batch_update_resumed_after_hub_upgrade",
                    batch_id=batch_id,
                    hub_version=self._hub_version(),
                    persist=True,
                )
                self._start_plugin_queue_thread(batch_id)
            return

        try:
            hub_status = self.hub_updater.status()
        except SecurityBoundaryError:
            hub_status = {"status": "failed", "message": "无法查询 Hub 更新服务状态"}
        if hub_status.get("status") == "installing":
            self._start_hub_watch(batch_id)
            return
        self._fail_hub_batch(
            batch_id,
            str(hub_status.get("message") or "Hub 更新未完成，已中止后续插件更新"),
        )
        return

    # Previously running pure-plugin batch was interrupted by a Hub restart.
    now = int(self.wall_clock())
    with self._lock:
        cur = self._batch
        if not cur or cur.get("batchId") != batch_id:
            return
        for it in cur["items"]:
            if it.get("status") == "running":
                it["status"] = "interrupted"
                it["stage"] = "服务重启中断"
                it["detail"] = "服务重启导致更新中断，请刷新确认当前状态"
                it["errorCode"] = "INTERRUPTED_BY_RESTART"
                it["error"] = "服务重启导致更新中断，请刷新确认当前状态"
                it["percent"] = None
                it["progressMode"] = "indeterminate"
            elif it.get("status") == "queued":
                it["status"] = "cancelled"
                it["stage"] = "已取消"
                it["detail"] = "批次因服务重启中止"
        cur["status"] = "failed"
        cur["currentTarget"] = None
        cur["updatedAt"] = now
        cur["finishedAt"] = now
        self._persist_batch_locked()
        snap = copy.deepcopy(cur)
    self._push_batch_notification(snap)

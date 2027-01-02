"""Tracked asynchronous Docker operations and notification reporting."""

from __future__ import annotations

import re
from hub.operations import ACTIVE_OP_STATUSES, build_operation_public_view
from .cli_errors import HostPrivilegeConfirmationRequired
from .upgrade_engine import ContainerUpgradeConfirmationRequired

import copy
import secrets
import threading
from http import HTTPStatus
from typing import TYPE_CHECKING, Any
from collections.abc import Callable

from hub.operations import (
    save_operation_state_snapshot,
)
from hub.security import SecurityBoundaryError

from .cli_errors import (
    MAX_RETAINED_OPERATIONS,
    OPERATION_ID_RE,
    OVERVIEW_FINISHED_WINDOW_MS,
)

if TYPE_CHECKING:
    from .backend import DockerCtlBackend


class DockerOperationService:
    """Manage tracked async Docker operations and notifications."""

    _DOCKER_NOTIF_TEST_IDS: dict[str, str] = {
        "pull_image": "docker-pull-operation-card",
        "container_upgrade": "docker-container-upgrade-operation-card",
        "compose_engine_install": "docker-compose-engine-operation-card",
        "compose_up": "docker-compose-up-operation-card",
        "compose_pull": "docker-compose-pull-operation-card",
        "compose_down": "docker-compose-down-operation-card",
    }

    def __init__(self, backend: DockerCtlBackend) -> None:
        self._backend = backend

    def _report_operation_notification(self, op_view: dict[str, Any] | None) -> None:
        if not op_view:
            return
        self._backend._notifier.report_operation(
            op_view,
            id_prefix="dockerctl:op",
            test_id_map=self._DOCKER_NOTIF_TEST_IDS,
        )

    def _remove_operation_notification(self, op_id: str) -> None:
        safe_op_id = re.sub(r"[^A-Za-z0-9:._-]", "_", str(op_id or ""))
        self._backend._notifier.remove(f"dockerctl:op:{safe_op_id}"[:96])

    @staticmethod
    def _compact_operation_result(result: dict[str, Any]) -> dict[str, Any]:
        compact = copy.deepcopy(result)
        compact.pop("images", None)
        compact.pop("composeStacks", None)
        compact.pop("containers", None)
        return compact

    @staticmethod
    def _default_operation_meta(kind: str, target: str) -> tuple[str, str, str]:
        if kind == "pull_image":
            return f"docker:pull:{target}", f"拉取镜像 {target}", "连接镜像仓库"
        if kind == "container_upgrade":
            return f"docker:upgrade:{target}", f"升级容器 {target}", "校验容器与镜像"
        if kind == "compose_engine_install":
            return "docker:compose-engine", "安装受管 Compose 引擎", "校验下载地址与目录"
        if kind == "compose_up":
            return f"docker:compose:{target}", f"部署 Compose 栈 {target}", "校验 Compose 配置"
        if kind == "compose_pull":
            return f"docker:compose:{target}", f"拉取并更新 Compose 栈 {target}", "校验 Compose 配置"
        if kind == "compose_down":
            return f"docker:compose:{target}", f"清理 Compose 栈 {target}", "准备停止并清理容器与网络"
        return f"docker:{kind}:{target}", target or kind, "准备执行"

    @staticmethod
    def _public_operation_view(
        op: dict[str, Any],
        *,
        include_result: bool = False,
    ) -> dict[str, Any]:
        return build_operation_public_view(op, include_result=include_result)

    def _persist_operations_locked(self) -> None:
        try:
            save_operation_state_snapshot(
                self._backend.operations_state_file,
                [self._backend._operations[oid] for oid in self._backend._op_order if oid in self._backend._operations],
                max_records=MAX_RETAINED_OPERATIONS,
            )
        except OSError:
            pass

    def _prune_operations_locked(self) -> None:
        finished_ids = [
            oid
            for oid in self._backend._op_order
            if oid in self._backend._operations and self._backend._operations[oid]["status"] not in ACTIVE_OP_STATUSES
        ]
        while len(finished_ids) > MAX_RETAINED_OPERATIONS:
            drop_id = finished_ids.pop(0)
            self._backend._operations.pop(drop_id, None)
            self._backend._op_events.pop(drop_id, None)
            self._backend._op_order = [oid for oid in self._backend._op_order if oid != drop_id]

    def _create_operation(self, *, kind: str, target: str) -> tuple[str, threading.Event]:
        op_id = f"dk-op-{secrets.token_hex(6)}"
        done_ev = threading.Event()
        now_ms = int(self._backend.wall_clock() * 1000)
        resource_key, title, initial_stage = self._default_operation_meta(kind, target)
        record = {
            "operationId": op_id,
            "kind": kind,
            "target": target,
            "resourceKey": resource_key,
            "title": title,
            "status": "running",
            "stage": initial_stage,
            "progressMode": "indeterminate",
            "percent": None,
            "detail": initial_stage,
            "startedAtMs": now_ms,
            "updatedAtMs": now_ms,
            "finishedAtMs": None,
            "result": None,
            "errorCode": None,
            "errorMessage": None,
            "errorStatus": None,
            "errorDetails": None,
        }
        with self._backend._ops_lock:
            self._backend._operations[op_id] = record
            self._backend._op_order.append(op_id)
            self._backend._op_events[op_id] = done_ev
            self._prune_operations_locked()
            self._persist_operations_locked()
            view = self._public_operation_view(record, include_result=False)
            self._report_operation_notification(view)
        self._backend.invalidate_overview_cache()
        return op_id, done_ev

    def _update_operation_progress(
        self,
        op_id: str | None,
        *,
        stage: str | None = None,
        progress_mode: str | None = None,
        percent: float | None = None,
        detail: str | None = None,
    ) -> None:
        if not op_id:
            return
        now_ms = int(self._backend.wall_clock() * 1000)
        view: dict[str, Any] | None = None
        with self._backend._ops_lock:
            op = self._backend._operations.get(op_id)
            if op is None or op["status"] not in ACTIVE_OP_STATUSES:
                return
            if stage is not None:
                op["stage"] = stage
            if progress_mode is not None:
                op["progressMode"] = progress_mode
            if progress_mode == "indeterminate":
                op["percent"] = None
            elif percent is not None:
                op["percent"] = round(max(0.0, min(100.0, float(percent))), 1)
            if detail is not None:
                op["detail"] = detail
            op["updatedAtMs"] = now_ms
            view = self._public_operation_view(op, include_result=False)
            self._report_operation_notification(view)

    def _find_active_operation(
        self,
        *,
        kinds: tuple[str, ...],
        exclude_op_id: str | None = None,
    ) -> dict[str, Any] | None:
        with self._backend._ops_lock:
            for oid in reversed(self._backend._op_order):
                if exclude_op_id and oid == exclude_op_id:
                    continue
                op = self._backend._operations.get(oid)
                if op is None:
                    continue
                if op["status"] in ACTIVE_OP_STATUSES and op["kind"] in kinds:
                    return self._public_operation_view(op, include_result=False)
        return None

    def _finish_operation_success(self, op_id: str, result: dict[str, Any]) -> None:
        now_ms = int(self._backend.wall_clock() * 1000)
        compact_result = self._compact_operation_result(result)
        view: dict[str, Any] | None = None
        with self._backend._ops_lock:
            op = self._backend._operations.get(op_id)
            ev = self._backend._op_events.get(op_id)
            if op is not None:
                op["status"] = "succeeded"
                op["stage"] = "已完成"
                if op.get("progressMode") == "determinate":
                    op["percent"] = 100.0
                op["updatedAtMs"] = now_ms
                op["finishedAtMs"] = now_ms
                op["result"] = compact_result
                self._persist_operations_locked()
                view = self._public_operation_view(op, include_result=False)
                self._report_operation_notification(view)
            if ev is not None:
                ev.set()
        self._backend.invalidate_overview_cache()

    def _finish_operation_error(self, op_id: str, exc: Exception) -> None:
        now_ms = int(self._backend.wall_clock() * 1000)
        needs_confirm = isinstance(
            exc,
            (HostPrivilegeConfirmationRequired, ContainerUpgradeConfirmationRequired),
        )
        view: dict[str, Any] | None = None
        with self._backend._ops_lock:
            op = self._backend._operations.get(op_id)
            ev = self._backend._op_events.get(op_id)
            if op is not None:
                op["status"] = "failed"
                op["stage"] = "执行失败"
                op["progressMode"] = "indeterminate"
                op["percent"] = None
                op["updatedAtMs"] = now_ms
                op["finishedAtMs"] = now_ms
                if needs_confirm:
                    op["errorCode"] = exc.code
                    op["errorMessage"] = exc.message
                    op["errorStatus"] = int(exc.status)
                    op["errorDetails"] = exc.to_details()
                elif isinstance(exc, SecurityBoundaryError):
                    op["errorCode"] = exc.code
                    op["errorMessage"] = exc.message
                    op["errorStatus"] = int(exc.status)
                    op["errorDetails"] = None
                else:
                    op["errorCode"] = "INTERNAL_ERROR"
                    op["errorMessage"] = "后台执行失败，请检查 Docker 服务状态后重试"
                    op["errorStatus"] = int(HTTPStatus.INTERNAL_SERVER_ERROR)
                    op["errorDetails"] = None
                self._persist_operations_locked()
                if needs_confirm:
                    self._remove_operation_notification(op_id)
                else:
                    view = self._public_operation_view(op, include_result=False)
                    self._report_operation_notification(view)
            if ev is not None:
                ev.set()
        self._backend.invalidate_overview_cache()

    def get_operation(self, operation_id: str) -> dict[str, Any]:
        cleaned = (operation_id or "").strip()
        if not OPERATION_ID_RE.fullmatch(cleaned):
            raise SecurityBoundaryError(
                "INVALID_OPERATION_ID",
                "操作标识格式非法",
                int(HTTPStatus.BAD_REQUEST),
            )
        with self._backend._ops_lock:
            op = self._backend._operations.get(cleaned)
            if op is None:
                raise SecurityBoundaryError(
                    "OPERATION_NOT_FOUND",
                    "未找到对应的后台操作记录或记录已过期",
                    int(HTTPStatus.NOT_FOUND),
                )
            return {"ok": True, **self._public_operation_view(op, include_result=True)}

    def list_operations(self, *, overview_only: bool = False) -> list[dict[str, Any]]:
        with self._backend._ops_lock:
            operations = (self._backend._operations[oid] for oid in reversed(self._backend._op_order) if oid in self._backend._operations)
            if overview_only:
                now_ms = int(self._backend.wall_clock() * 1000)
                cutoff_ms = now_ms - OVERVIEW_FINISHED_WINDOW_MS
                operations = (
                    op for op in operations
                    if op["status"] in ACTIVE_OP_STATUSES or op["status"] == "interrupted"
                    or cutoff_ms <= (op.get("finishedAtMs") or op["updatedAtMs"]) <= now_ms
                )
            return [self._public_operation_view(op) for op in operations]

    def _run_tracked_operation(
        self,
        *,
        kind: str,
        target: str,
        wait_timeout_sec: float | None,
        runner_fn: Callable[[str], dict[str, Any]],
        release_slot: Callable[[], None],
    ) -> tuple[int, dict[str, Any]]:
        op_id = None
        th = None
        try:
            op_id, done_ev = self._create_operation(kind=kind, target=target)
            sync_result_box: list[dict[str, Any] | None] = [None]
            sync_exc_box: list[Exception | None] = [None]

            def _worker() -> None:
                try:
                    # A caller can retry as soon as it observes the terminal status.
                    try:
                        res = runner_fn(op_id)
                    finally:
                        release_slot()
                except Exception as exc:
                    sync_exc_box[0] = exc
                    self._finish_operation_error(op_id, exc)
                else:
                    sync_result_box[0] = res
                    self._finish_operation_success(op_id, res)
                finally:
                    with self._backend._ops_lock:
                        self._backend._op_threads.discard(threading.current_thread())

            th = threading.Thread(target=_worker, name=f"dockerctl-op-{op_id}", daemon=True)
            with self._backend._ops_lock:
                self._backend._op_threads.add(th)
            th.start()
        except Exception as exc:
            release_slot()
            if th is not None:
                with self._backend._ops_lock:
                    self._backend._op_threads.discard(th)
            if op_id is not None:
                self._finish_operation_error(op_id, exc)
            raise

        wait_sec = (
            self._backend.http_long_op_wait_sec
            if wait_timeout_sec is None
            else max(0.0, min(self._backend.http_long_op_wait_sec, float(wait_timeout_sec)))
        )
        if done_ev.wait(timeout=wait_sec):
            th.join(timeout=1.0)
            exc_obj = sync_exc_box[0]
            if exc_obj is not None:
                raise exc_obj
            sync_result = sync_result_box[0]
            assert isinstance(sync_result, dict)
            return int(HTTPStatus.OK), copy.deepcopy(sync_result)

        with self._backend._ops_lock:
            op = self._backend._operations.get(op_id)
            accepted_view = (
                self._public_operation_view(op, include_result=False)
                if op is not None
                else {"operationId": op_id, "operationStatus": "running", "kind": kind, "target": target}
            )
        return int(HTTPStatus.ACCEPTED), {"ok": True, "accepted": True, **accepted_view}

"""Docker single-container in-place upgrade and interrupted recovery."""

from __future__ import annotations

import logging
import math
from collections.abc import Mapping
from hub.download_labels import MANAGED_CONTAINER_LABEL_KEY
from hub.operations import ACTIVE_OP_STATUSES
from hub.security import atomic_write_private_json, ensure_private_dir, read_private_json
from .cli_errors import (
    ALLOWED_CAPS,
    DANGEROUS_CAPS,
    HOST_AFFECTING_BIND_MODES,
    IMAGE_REF_RE,
    _ContainerInspectResult,
    _DOCKER_PS_STATES,
    _parse_docker_names,
)
from .compose_paths import _HostPrivilegeFindingsCollector, _is_high_risk_host_mount
from .upgrade_engine import DockerEngineClient

import secrets
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hub.operations import OperationConflictError
from hub.security import SecurityBoundaryError

from .cli_errors import (
    _dk_log,
    _matches_upgrade_state,
    _upgrade_state_name,
    is_protected_container_name,
)
from .upgrade_engine import (
    BACKUP_NAME_MARKER,
    UPGRADE_TX_ID_RE,
    UPGRADE_VOLUME_NON_ROLLBACK_WARNING,
    ContainerUpgradeConfirmationRequired,
    DockerEngineApiError,
    build_recreate_spec,
    classify_engine_api_error,
    collect_container_upgrade_risk_findings,
    compute_healthcheck_timeout_sec,
)

if TYPE_CHECKING:
    from .backend import DockerCtlBackend


class DockerUpgradeService:
    """Orchestrate single-container upgrades and recovery."""

    def __init__(self, backend: DockerCtlBackend) -> None:
        self._backend = backend

    def _container_upgrade_tx_path(self, tx_id: str) -> Path:
        cleaned = (tx_id or "").strip()
        if not UPGRADE_TX_ID_RE.fullmatch(cleaned):
            raise SecurityBoundaryError(
                "INVALID_TRANSACTION_ID",
                "容器升级事务标识格式非法",
                int(HTTPStatus.BAD_REQUEST),
            )
        return self._backend.container_upgrades_dir / f"{cleaned}.json"

    def _save_container_upgrade_tx(self, record: dict[str, Any]) -> None:
        ensure_private_dir(self._backend.container_upgrades_dir, mode=0o700)
        tx_path = self._container_upgrade_tx_path(str(record.get("transactionId") or ""))
        payload = {**record, "updatedAtMs": int(self._backend.wall_clock() * 1000)}
        atomic_write_private_json(tx_path, payload, mode=0o600)

    def _delete_container_upgrade_tx(self, tx_id: str) -> None:
        tx_path = self._container_upgrade_tx_path(tx_id)
        try:
            if tx_path.is_symlink():
                return
            tx_path.unlink(missing_ok=True)
        except OSError:
            pass

    def _load_all_container_upgrade_txs(self) -> list[dict[str, Any]]:
        if not self._backend.container_upgrades_dir.is_dir() or self._backend.container_upgrades_dir.is_symlink():
            return []
        records: list[dict[str, Any]] = []
        for child in sorted(self._backend.container_upgrades_dir.iterdir(), key=lambda p: p.name):
            try:
                if child.is_symlink() or not child.is_file():
                    continue
                if child.suffix != ".json" or not UPGRADE_TX_ID_RE.fullmatch(child.stem):
                    continue
                data = read_private_json(child, default=None)
                if isinstance(data, dict) and data.get("transactionId") == child.stem:
                    records.append(data)
            except (OSError, SecurityBoundaryError):
                continue
        return records

    @staticmethod
    def _try_inspect_container(engine: DockerEngineClient, ref: str) -> dict[str, Any] | None:
        cleaned = (ref or "").strip().lstrip("/")
        if not cleaned:
            return None
        try:
            return engine.inspect_container(cleaned)
        except DockerEngineApiError as exc:
            if exc.status == int(HTTPStatus.NOT_FOUND):
                return None
            raise classify_engine_api_error(exc, "CONTAINER_INSPECT_FAILED") from exc

    def list_pending_container_upgrades(
        self,
        container_rows: list[dict[str, Any]] | None = None,
        container_inspect: Mapping[str, dict[str, Any]] | _ContainerInspectResult | None = None,
    ) -> list[dict[str, Any]]:
        records = self._load_all_container_upgrade_txs()
        if not records:
            return []
        with self._backend._ops_lock:
            active_op_ids = {
                oid for oid, op in self._backend._operations.items() if op.get("status") in ACTIVE_OP_STATUSES
            }
        # Only skip engine.inspect_container when ps actually returned rows; an empty ps
        # list falls back to direct engine inspection so pending-upgrade recovery tests
        # with empty CLI stubs (and edge cases with stale transactions) remain accurate.
        use_snapshot = bool(container_rows)
        inspect_map = (
            container_inspect.items
            if isinstance(container_inspect, _ContainerInspectResult)
            else container_inspect
        )
        rows_by_id: dict[str, dict[str, Any]] = {}
        rows_by_name: dict[str, dict[str, Any]] = {}
        if use_snapshot and container_rows:
            for row in container_rows:
                if not isinstance(row, dict):
                    continue
                cid = str(row.get("ID") or "").strip()
                if cid:
                    rows_by_id[cid] = row
                for alias in _parse_docker_names(row.get("Names")):
                    rows_by_name.setdefault(alias, row)
        engine = None if use_snapshot else self._backend._get_engine_client()
        pending: list[dict[str, Any]] = []
        for tx in records:
            op_id = str(tx.get("operationId") or "").strip()
            if op_id and op_id in active_op_ids:
                continue
            tx_id = str(tx.get("transactionId") or "").strip()
            container_name = str(tx.get("containerName") or "").strip()
            orig_id = str(tx.get("originalContainerId") or "").strip()
            backup_name = str(tx.get("backupContainerName") or "").strip()
            new_id = str(tx.get("newContainerId") or "").strip()

            inspect_unknown = False
            if use_snapshot:
                orig_row = rows_by_id.get(orig_id) if orig_id else (rows_by_name.get(backup_name) if backup_name else None)
                new_row = rows_by_id.get(new_id) if new_id else None
                backup_exists = orig_row is not None
                new_exists = new_row is not None
                if not new_exists:
                    new_state = "unknown"
                else:
                    inspected_new = (inspect_map or {}).get(new_id) if new_id else None
                    if isinstance(inspected_new, dict) and isinstance(inspected_new.get("state"), dict):
                        new_state = _upgrade_state_name(inspected_new["state"])
                    else:
                        raw_ps_state = str((new_row or {}).get("State") or "").strip().lower()
                        new_state = raw_ps_state if raw_ps_state in _DOCKER_PS_STATES else "unknown"
            else:
                assert engine is not None
                try:
                    backup_info = self._try_inspect_container(engine, orig_id)
                    new_info = self._try_inspect_container(engine, new_id)
                except SecurityBoundaryError:
                    # A read-only snapshot must not abort the overview or authorize recovery.
                    backup_info = new_info = None
                    inspect_unknown = True
                if backup_info is not None and str(backup_info.get("Id") or "").strip() != orig_id:
                    backup_info = None
                if new_info is not None and str(new_info.get("Id") or "").strip() != new_id:
                    new_info = None
                backup_exists = backup_info is not None
                new_exists = new_info is not None
                new_state = _upgrade_state_name((new_info or {}).get("State"))
            pending.append(
                {
                    "transactionId": tx_id,
                    "containerName": container_name,
                    "originalImage": str(tx.get("originalImage") or ""),
                    "targetImage": str(tx.get("targetImage") or ""),
                    "backupContainerName": backup_name,
                    "originalContainerId": orig_id,
                    "newContainerId": new_id,
                    "wasRunning": bool(tx.get("wasRunning")),
                    "stage": str(tx.get("stage") or "unknown"),
                    "updatedAtMs": int(tx.get("updatedAtMs") or 0),
                    "inspectUnknown": inspect_unknown,
                    "backupExists": backup_exists,
                    "newContainerExists": new_exists,
                    "newContainerRunning": new_state == "running",
                    "newContainerState": new_state,
                    "canRollback": backup_exists,
                    "canFinalize": new_exists and (not backup_exists or new_state not in ("unknown", "removing")),
                    "lastError": str(tx.get("lastError") or ""),
                }
            )
        return pending

    def _prepare_container_upgrade(
        self,
        *,
        container_id: str,
        target_image: str = "",
        confirm_high_risk_upgrade: bool = False,
    ) -> dict[str, Any]:
        cleaned_ref = self._backend._container_service._validate_container_ref(container_id)
        engine = self._backend._get_engine_client()
        try:
            old_inspect = engine.inspect_container(cleaned_ref)
        except DockerEngineApiError as exc:
            raise classify_engine_api_error(exc, "CONTAINER_INSPECT_FAILED") from exc

        container_name = str(old_inspect.get("Name") or "").strip().lstrip("/") or cleaned_ref
        old_cid = str(old_inspect.get("Id") or "").strip()
        old_cfg = old_inspect.get("Config") or {}
        if (old_inspect.get("HostConfig") or {}).get("AutoRemove") is True:
            raise SecurityBoundaryError("AUTO_REMOVE_CONTAINER_UNSUPPORTED",
                "自动删除容器无法保留旧实例进行升级回滚", int(HTTPStatus.CONFLICT))
        labels = old_cfg.get("Labels") if isinstance(old_cfg.get("Labels"), dict) else {}

        if is_protected_container_name(container_name) or is_protected_container_name(cleaned_ref):
            raise SecurityBoundaryError(
                "PROTECTED_CONTAINER",
                "系统核心守护容器 miot_central 受保护，禁止单容器重建升级",
                int(HTTPStatus.FORBIDDEN),
            )
        managed_hub = (
            str(labels.get(MANAGED_CONTAINER_LABEL_KEY) or "").strip().lower() == "true"
            or str(labels.get("io.xiaomi.pluginhub.managed") or "").strip().lower() == "true"
        )
        if managed_hub:
            raise SecurityBoundaryError(
                "MANAGED_PLUGIN_CONTAINER",
                f"容器 {container_name} 由插件托管，请前往对应插件工作台管理或升级",
                int(HTTPStatus.FORBIDDEN),
            )
        if BACKUP_NAME_MARKER in container_name:
            raise SecurityBoundaryError(
                "UPGRADE_BACKUP_CONTAINER",
                f"容器 {container_name} 为升级备份残留容器，请通过顶部「未完成升级恢复」横幅处理",
                int(HTTPStatus.CONFLICT),
            )
        compose_project = str(labels.get("com.docker.compose.project") or "").strip()
        if compose_project:
            raise SecurityBoundaryError(
                "COMPOSE_CONTAINER_UNSUPPORTED",
                f"容器 {container_name} 属于 Compose 编排栈「{compose_project}」，请在「Compose 编排」页更新",
                int(HTTPStatus.CONFLICT),
            )
        if any(
            str(tx.get("containerName") or "") == container_name
            or str(tx.get("originalContainerId") or "") == old_cid
            for tx in self._load_all_container_upgrade_txs()
        ):
            raise SecurityBoundaryError(
                "UPGRADE_PENDING_RECOVERY",
                f"容器 {container_name} 存在未完成的升级事务记录，请先在顶部恢复横幅中选择回滚或确认完成",
                int(HTTPStatus.CONFLICT),
            )

        resolved_image = (target_image or "").strip() or str(old_cfg.get("Image") or "").strip()
        if not resolved_image or not IMAGE_REF_RE.fullmatch(resolved_image) or resolved_image.startswith("-"):
            raise SecurityBoundaryError(
                "INVALID_IMAGE_REF",
                "目标镜像名称或标签格式非法",
                int(HTTPStatus.BAD_REQUEST),
            )

        collector = _HostPrivilegeFindingsCollector()
        findings = collect_container_upgrade_risk_findings(
            old_inspect,
            collector=collector,
            is_high_risk_host_mount_fn=_is_high_risk_host_mount,
            allowed_caps=ALLOWED_CAPS,
            dangerous_caps=DANGEROUS_CAPS,
            host_affecting_bind_modes=HOST_AFFECTING_BIND_MODES,
            owner_id=self._backend.sandbox.owner_id,
        )
        if findings and not confirm_high_risk_upgrade:
            raise ContainerUpgradeConfirmationRequired(
                f"容器 {container_name} 当前启用了宿主级高权限能力或敏感宿主机挂载，请核对风险并确认后继续升级",
                container_id=old_cid[:12] if len(old_cid) > 12 else old_cid,
                container_name=container_name,
                target_image=resolved_image,
                findings=findings,
            )

        return {
            "containerName": container_name,
            "oldCid": old_cid,
            "oldImage": str(old_cfg.get("Image") or ""),
            "targetImage": resolved_image,
            "oldInspect": old_inspect,
        }

    def upgrade_container(
        self,
        *,
        container_id: str,
        target_image: str = "",
        confirm_high_risk_upgrade: bool = False,
        force_recreate: bool = False,
        _operation_id: str | None = None,
        _semaphore_held: bool = False,
        _prepared: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        prep = (
            _prepared
            if _prepared is not None
            else self._prepare_container_upgrade(
                container_id=container_id,
                target_image=target_image,
                confirm_high_risk_upgrade=confirm_high_risk_upgrade,
            )
        )
        container_name = prep["containerName"]
        old_cid = prep["oldCid"]
        old_image = prep["oldImage"]
        resolved_image = prep["targetImage"]

        if not _semaphore_held and not self._backend._pull_semaphore.acquire(timeout=0.01):
            active_view = self._backend._operation_service._find_active_operation(kinds=("pull_image", "compose_up", "container_upgrade"))
            raise OperationConflictError(
                "PULL_IN_PROGRESS",
                "当前已有镜像拉取、容器升级或编排部署任务正在占用网络与存储带宽，请等待其完成后再试",
                int(HTTPStatus.TOO_MANY_REQUESTS),
                active_operation=active_view,
            )

        op_id = _operation_id
        owns_op = False
        engine = self._backend._get_engine_client()
        tx_id = f"dk-upg-{secrets.token_hex(6)}"
        tx_record: dict[str, Any] | None = None

        try:
            if op_id is None:
                op_id, _ = self._backend._operation_service._create_operation(kind="container_upgrade", target=container_name)
                owns_op = True
            try:
                norm_ref = self._backend._image_service._pull_docker_image_with_progress(resolved_image, op_id)

                self._backend._operation_service._update_operation_progress(
                    op_id,
                    stage="比对新旧镜像摘要",
                    progress_mode="indeterminate",
                    detail=f"正在核对 {resolved_image} 镜像摘要",
                )
                try:
                    new_img_inspect = engine.inspect_image(resolved_image)
                except DockerEngineApiError as exc:
                    raise classify_engine_api_error(exc, "IMAGE_INSPECT_FAILED") from exc
                new_image_id = str(new_img_inspect.get("Id") or "").strip()

                try:
                    old_inspect = engine.inspect_container(old_cid)
                except DockerEngineApiError as exc:
                    raise classify_engine_api_error(exc, "CONTAINER_INSPECT_FAILED") from exc
                old_image_id = str(old_inspect.get("Image") or "").strip()

                if new_image_id and old_image_id and new_image_id == old_image_id and not force_recreate:
                    summary = f"容器 {container_name} 已运行目标最新镜像，无需重建。"
                    self._backend._operation_service._update_operation_progress(
                        op_id,
                        stage="镜像已是最新",
                        progress_mode="determinate",
                        percent=100.0,
                        detail=summary,
                    )
                    res = {
                        "ok": True,
                        "containerName": container_name,
                        "oldContainerId": old_cid,
                        "newContainerId": old_cid,
                        "oldImage": old_image,
                        "targetImage": resolved_image,
                        "pulledImage": norm_ref,
                        "oldImageId": old_image_id,
                        "newImageId": new_image_id,
                        "upToDate": True,
                        "recreated": False,
                        "oldImageRetained": True,
                        "healthVerificationMode": "up_to_date",
                        "healthVerificationSummary": summary,
                        "containers": self._backend.list_containers(),
                        "operationId": op_id,
                        "operationStatus": "succeeded",
                    }
                    if owns_op:
                        self._backend._operation_service._finish_operation_success(op_id, res)
                    return res

                old_img_inspect: dict[str, Any] | None = None
                if old_image_id:
                    try:
                        old_img_inspect = engine.inspect_image(old_image_id)
                    except (DockerEngineApiError, SecurityBoundaryError):
                        old_img_inspect = None

                create_body, extra_networks = build_recreate_spec(old_inspect, old_img_inspect, resolved_image)
                old_state = old_inspect.get("State")
                was_running = _matches_upgrade_state(old_state, running=True)
                if not was_running and not _matches_upgrade_state(old_state, running=False):
                    raise SecurityBoundaryError("CONTAINER_STATE_CONFLICT",
                        "原容器不处于正常运行或停止状态，未执行重建；请确认容器状态后重试", int(HTTPStatus.CONFLICT))
                backup_name = f"{container_name}{BACKUP_NAME_MARKER}{(old_cid[:6] or tx_id[-6:])}"
                tx_record = {
                    "transactionId": tx_id,
                    "operationId": op_id,
                    "containerName": container_name,
                    "backupContainerName": backup_name,
                    "originalContainerId": old_cid,
                    "newContainerId": "",
                    "originalImage": old_image,
                    "targetImage": resolved_image,
                    "oldImageId": old_image_id,
                    "newImageId": new_image_id,
                    "wasRunning": was_running,
                    "stoppedOld": False,
                    "renamedOld": False,
                    "stage": "prepared",
                    "lastError": "",
                }
                self._save_container_upgrade_tx(tx_record)

                mutation_attempted = False
                try:
                    if was_running:
                        self._backend._operation_service._update_operation_progress(
                            op_id,
                            stage="停止旧容器",
                            progress_mode="determinate",
                            percent=35.0,
                            detail=f"正在停止 {container_name} 以保留卷数据一致性",
                        )
                        mutation_attempted = True
                        engine.stop_container(old_cid, timeout_sec=15)
                        tx_record["stoppedOld"] = True
                        tx_record["stage"] = "old_stopped"
                        self._save_container_upgrade_tx(tx_record)

                    self._backend._operation_service._update_operation_progress(
                        op_id,
                        stage="备份重命名旧容器",
                        progress_mode="determinate",
                        percent=45.0,
                        detail=f"将旧容器重命名为 {backup_name}",
                    )
                    mutation_attempted = True
                    engine.rename_container(old_cid, backup_name)
                    tx_record["renamedOld"] = True
                    tx_record["stage"] = "old_renamed"
                    self._save_container_upgrade_tx(tx_record)

                    self._backend._operation_service._update_operation_progress(
                        op_id,
                        stage="按原配置重建新容器",
                        progress_mode="determinate",
                        percent=55.0,
                        detail=f"基于 {resolved_image} 创建新容器 {container_name}",
                    )
                    new_cid = engine.create_container(container_name, create_body)
                    tx_record["newContainerId"] = new_cid
                    tx_record["stage"] = "new_created"
                    self._save_container_upgrade_tx(tx_record)

                    for net_name, ep_cfg in extra_networks:
                        engine.connect_network(net_name, new_cid, ep_cfg)

                    if was_running:
                        self._backend._operation_service._update_operation_progress(
                            op_id,
                            stage="启动新容器",
                            progress_mode="determinate",
                            percent=62.0,
                            detail=f"正在启动新容器 {container_name}",
                        )
                        engine.start_container(new_cid)
                        tx_record["stage"] = "new_started"
                        self._save_container_upgrade_tx(tx_record)

                        new_inspect = engine.inspect_container(new_cid)
                        has_hc, wait_budget = compute_healthcheck_timeout_sec(new_inspect)
                        if not has_hc:
                            wait_budget = self._backend._no_healthcheck_stability_sec
                        tx_record["stage"] = "verifying"
                        self._save_container_upgrade_tx(tx_record)

                        wait_start = self._backend.monotonic_clock()
                        while True:
                            cur_inspect = engine.inspect_container(new_cid)
                            cur_state = cur_inspect.get("State") or {}
                            is_oom = bool(cur_state.get("OOMKilled"))
                            restart_count = int(cur_inspect.get("RestartCount") or cur_state.get("RestartCount") or 0)
                            exit_code = int(cur_state.get("ExitCode") or 0)
                            if is_oom or restart_count > 0 or not _matches_upgrade_state(cur_state, running=True):
                                detail = (
                                    "新容器触发 OOM 内存溢出被终止"
                                    if is_oom
                                    else f"新容器不再正常运行（status={cur_state.get('Status')}, exitCode={exit_code}, restartCount={restart_count}）"
                                )
                                raise SecurityBoundaryError(
                                    "NEW_CONTAINER_UNHEALTHY",
                                    detail,
                                    int(HTTPStatus.BAD_GATEWAY),
                                )
                            elapsed = max(0.0, self._backend.monotonic_clock() - wait_start)
                            if has_hc:
                                health_obj = cur_state.get("Health")
                                health_status = str((health_obj or {}).get("Status") or "").strip().lower()
                                if health_status == "healthy":
                                    break
                                if health_status == "unhealthy":
                                    raise SecurityBoundaryError(
                                        "NEW_CONTAINER_UNHEALTHY",
                                        "新容器 HEALTHCHECK 状态报告为 unhealthy",
                                        int(HTTPStatus.BAD_GATEWAY),
                                    )
                                if elapsed >= wait_budget:
                                    raise SecurityBoundaryError(
                                        "NEW_CONTAINER_HEALTH_TIMEOUT",
                                        f"等待新容器 HEALTHCHECK 健康就绪超时（{int(wait_budget)} 秒内仍为 {health_status or 'starting'}）",
                                        int(HTTPStatus.GATEWAY_TIMEOUT),
                                    )
                                remaining = max(0, math.ceil(wait_budget - elapsed))
                                pct = 65.0 + min(30.0, (elapsed / max(1.0, wait_budget)) * 30.0)
                                self._backend._operation_service._update_operation_progress(
                                    op_id,
                                    stage="等待 HEALTHCHECK 健康就绪",
                                    progress_mode="determinate",
                                    percent=pct,
                                    detail=f"当前健康状态：{health_status or 'starting'}（剩余上限 {remaining} 秒）",
                                )
                            else:
                                if elapsed >= wait_budget:
                                    break
                                remaining = max(0, math.ceil(wait_budget - elapsed))
                                pct = 65.0 + min(30.0, (elapsed / max(1.0, wait_budget)) * 30.0)
                                self._backend._operation_service._update_operation_progress(
                                    op_id,
                                    stage="核验进程稳定运行",
                                    progress_mode="determinate",
                                    percent=pct,
                                    detail=f"该镜像未定义 HEALTHCHECK，正在观测 15 秒运行稳定性（剩余 {remaining} 秒）",
                                )
                            sleep_slice = min(self._backend._upgrade_poll_interval_sec, max(0.001, wait_budget - elapsed))
                            self._backend._sleep_fn(sleep_slice)

                        if has_hc:
                            health_mode = "healthcheck"
                            health_summary = (
                                f"容器 {container_name} 已通过 HEALTHCHECK 健康检查，旧备份容器已清理（旧镜像已保留）。"
                            )
                        else:
                            health_mode = "running_stability_15s"
                            health_summary = (
                                f"容器 {container_name} 升级完成：该镜像未定义 HEALTHCHECK，"
                                "已按 15 秒稳定运行核验通过（非应用层健康检查），旧备份容器已清理（旧镜像已保留）。"
                            )
                    else:
                        if not _matches_upgrade_state(engine.inspect_container(new_cid).get("State"), running=False):
                            raise SecurityBoundaryError("NEW_CONTAINER_STATE_CHANGED",
                                "重建后的容器未保持停止状态", int(HTTPStatus.CONFLICT))
                        health_mode = "stopped_recreated"
                        health_summary = (
                            f"容器 {container_name} 升级前处于停止状态，已按新镜像原地重建并保持停止，"
                            "旧备份容器已清理（旧镜像已保留）。"
                        )
                except Exception as mut_exc:
                    mutated = bool(
                        tx_record
                        and (tx_record.get("stoppedOld") or tx_record.get("renamedOld") or tx_record.get("newContainerId"))
                    )
                    if not mutated:
                        if tx_record is not None:
                            try:
                                current = self._try_inspect_container(engine, old_cid) if mutation_attempted else None
                            except SecurityBoundaryError:
                                current = None  # Unknown postcondition; retain the transaction below.
                            confirmed_unchanged = current is not None and (
                                str(current.get("Id") or "").strip() == old_cid
                                and str(current.get("Name") or "").lstrip("/") == container_name
                                and _matches_upgrade_state(current.get("State"), running=was_running)
                            )
                            if mutation_attempted and not confirmed_unchanged:
                                # A timed-out response is not a failed operation.
                                # Retain the transaction for explicit recovery.
                                raise SecurityBoundaryError(
                                    "CONTAINER_UPGRADE_RECOVERY_REQUIRED",
                                    "容器变更结果尚未确认，请通过未完成升级恢复入口处理", int(HTTPStatus.CONFLICT),
                                ) from mut_exc
                            self._delete_container_upgrade_tx(tx_id)
                        if isinstance(mut_exc, DockerEngineApiError):
                            raise classify_engine_api_error(mut_exc, "CONTAINER_UPGRADE_FAILED") from mut_exc
                        raise
                    reason_text = (
                        mut_exc.message
                        if isinstance(mut_exc, (SecurityBoundaryError, DockerEngineApiError))
                        else str(mut_exc) or type(mut_exc).__name__
                    )
                    self._backend._operation_service._update_operation_progress(
                        op_id,
                        stage="核验失败，正在自动回滚",
                        progress_mode="indeterminate",
                        detail=f"正在回滚容器 {container_name}：{reason_text}",
                    )
                    tx_record["stage"] = "rolling_back"
                    tx_record["lastError"] = reason_text
                    self._save_container_upgrade_tx(tx_record)
                    try:
                        self._apply_upgrade_recovery(engine, tx_record, "rollback")
                    except Exception as rb_exc:
                        rb_text = (
                            rb_exc.message
                            if isinstance(rb_exc, (SecurityBoundaryError, DockerEngineApiError))
                            else str(rb_exc) or type(rb_exc).__name__
                        )
                        tx_record["stage"] = "rollback_failed"
                        tx_record["lastError"] = f"升级失败：{reason_text}；自动回滚失败：{rb_text}"
                        self._save_container_upgrade_tx(tx_record)
                        _dk_log(
                            logging.ERROR,
                            "container_upgrade_rollback_failed",
                            container=container_name,
                            error=rb_text,
                            persist=True,
                        )
                        raise SecurityBoundaryError(
                            "CONTAINER_UPGRADE_ROLLBACK_FAILED",
                            f"容器 {container_name} 升级失败（{reason_text}），且自动回滚未完全成功（{rb_text}）。请使用顶部「未完成升级恢复」横幅手动处理。",
                            int(HTTPStatus.INTERNAL_SERVER_ERROR),
                        ) from rb_exc

                    self._delete_container_upgrade_tx(tx_id)
                    _dk_log(
                        logging.WARNING,
                        "container_upgrade_rolled_back",
                        container=container_name,
                        reason=reason_text,
                        persist=True,
                    )
                    raise SecurityBoundaryError(
                        "CONTAINER_UPGRADE_ROLLED_BACK",
                        f"容器 {container_name} 升级失败（{reason_text}），已自动回滚并恢复原容器与旧镜像（{UPGRADE_VOLUME_NON_ROLLBACK_WARNING}）",
                        int(HTTPStatus.BAD_GATEWAY),
                    ) from mut_exc

                self._backend._operation_service._update_operation_progress(
                    op_id,
                    stage="清理旧备份容器",
                    progress_mode="determinate",
                    percent=97.0,
                    detail=f"正在移除备份容器 {backup_name}（保留旧镜像）",
                )
                try:
                    engine.remove_container(old_cid, force=True)
                except DockerEngineApiError as exc:
                    if exc.status != int(HTTPStatus.NOT_FOUND):
                        raise classify_engine_api_error(exc, "BACKUP_CLEANUP_FAILED") from exc
                self._delete_container_upgrade_tx(tx_id)

                self._backend._operation_service._update_operation_progress(
                    op_id,
                    stage="升级完成",
                    progress_mode="determinate",
                    percent=100.0,
                    detail=health_summary,
                )
                res = {
                    "ok": True,
                    "containerName": container_name,
                    "oldContainerId": old_cid,
                    "newContainerId": new_cid,
                    "oldImage": old_image,
                    "targetImage": resolved_image,
                    "pulledImage": norm_ref,
                    "oldImageId": old_image_id,
                    "newImageId": new_image_id,
                    "upToDate": False,
                    "recreated": True,
                    "oldImageRetained": True,
                    "healthVerificationMode": health_mode,
                    "healthVerificationSummary": health_summary,
                    "containers": self._backend.list_containers(),
                    "operationId": op_id,
                    "operationStatus": "succeeded",
                }
                if owns_op:
                    self._backend._operation_service._finish_operation_success(op_id, res)
                _dk_log(
                    logging.INFO,
                    "container_upgrade_ok",
                    container=container_name,
                    target_image=resolved_image,
                    verification=health_mode,
                    persist=True,
                )
                return res
            except Exception as exc:
                _dk_log(
                    logging.ERROR,
                    "container_upgrade_failed",
                    container=container_name,
                    target_image=resolved_image,
                    error_code=getattr(exc, "code", None),
                    exc_type=type(exc).__name__,
                )
                if owns_op and op_id is not None:
                    self._backend._operation_service._finish_operation_error(op_id, exc)
                raise
        finally:
            if not _semaphore_held:
                self._backend._pull_semaphore.release()

    def start_container_upgrade_operation(
        self,
        *,
        container_id: str,
        target_image: str = "",
        confirm_high_risk_upgrade: bool = False,
        force_recreate: bool = False,
        wait_timeout_sec: float | None = None,
    ) -> tuple[int, dict[str, Any]]:
        prep = self._prepare_container_upgrade(
            container_id=container_id,
            target_image=target_image,
            confirm_high_risk_upgrade=confirm_high_risk_upgrade,
        )
        container_name = prep["containerName"]
        if not self._backend._pull_semaphore.acquire(timeout=0.01):
            active_view = self._backend._operation_service._find_active_operation(kinds=("pull_image", "compose_up", "container_upgrade"))
            raise OperationConflictError(
                "PULL_IN_PROGRESS",
                "当前已有镜像拉取、容器升级或编排部署任务正在占用网络与存储带宽，请等待其完成后再试",
                int(HTTPStatus.TOO_MANY_REQUESTS),
                active_operation=active_view,
            )
        return self._backend._operation_service._run_tracked_operation(
            kind="container_upgrade",
            target=container_name,
            wait_timeout_sec=wait_timeout_sec,
            release_slot=self._backend._pull_semaphore.release,
            runner_fn=lambda op_id: self.upgrade_container(
                container_id=container_name,
                target_image=prep["targetImage"],
                confirm_high_risk_upgrade=confirm_high_risk_upgrade,
                force_recreate=force_recreate,
                _operation_id=op_id,
                _semaphore_held=True,
                _prepared=prep,
            ),
        )

    def recover_container_upgrade(
        self,
        *,
        transaction_id: str,
        action: str,
        confirmed_state: str = "",
    ) -> dict[str, Any]:
        cleaned_action = (action or "").strip().lower()
        if cleaned_action not in ("rollback", "finalize"):
            raise SecurityBoundaryError(
                "INVALID_RECOVERY_ACTION",
                "恢复动作仅支持 rollback 或 finalize",
                int(HTTPStatus.BAD_REQUEST),
            )
        tx_path = self._container_upgrade_tx_path(transaction_id)
        # Reserve the transaction before reading it. Never hold _ops_lock over
        # Docker calls; independent transactions and status queries stay live.
        with self._backend._ops_lock:
            if tx_path.stem in self._backend._recovering_upgrade_ids:
                raise SecurityBoundaryError("UPGRADE_OPERATION_ACTIVE", "该升级事务正在恢复中", int(HTTPStatus.CONFLICT))
            self._backend._recovering_upgrade_ids.add(tx_path.stem)
        try:
            return self._recover_container_upgrade(tx_path, cleaned_action, confirmed_state)
        finally:
            with self._backend._ops_lock:
                self._backend._recovering_upgrade_ids.discard(tx_path.stem)

    def _recover_container_upgrade(self, tx_path: Path, action: str, confirmed_state: str) -> dict[str, Any]:
        tx = read_private_json(tx_path, default=None) if tx_path.is_file() and not tx_path.is_symlink() else None
        if not isinstance(tx, dict) or tx.get("transactionId") != tx_path.stem:
            raise SecurityBoundaryError(
                "UPGRADE_TRANSACTION_NOT_FOUND",
                "未找到对应的待恢复升级事务记录",
                int(HTTPStatus.NOT_FOUND),
            )
        op_id = str(tx.get("operationId") or "").strip()
        if op_id:
            with self._backend._ops_lock:
                op = self._backend._operations.get(op_id)
                if op is not None and op.get("status") in ACTIVE_OP_STATUSES:
                    raise SecurityBoundaryError(
                        "UPGRADE_OPERATION_ACTIVE",
                        "该升级任务当前仍在运行中，请等待其结束后再执行恢复",
                        int(HTTPStatus.CONFLICT),
                    )

        try:
            self._apply_upgrade_recovery(self._backend._get_engine_client(), tx, action, confirmed_state)
            self._delete_container_upgrade_tx(tx_path.stem)
        finally:
            self._backend.invalidate_overview_cache()
        container_name = str(tx.get("containerName") or "").strip()
        _dk_log(logging.INFO, "container_upgrade_recovered_" + action, container=container_name, persist=True)
        result = {"ok": True, "transactionId": tx_path.stem, "action": action, "containerName": container_name}
        # Recovery is committed. A failed snapshot is neither a failed action nor an empty list.
        for field, refresh in (("pendingContainerUpgrades", self.list_pending_container_upgrades),
                               ("containers", self._backend.list_containers)):
            try:
                result[field] = refresh()
            except (SecurityBoundaryError, OSError):
                _dk_log(logging.WARNING, "container_upgrade_recovery_refresh_failed", field=field)
        return result

    def _apply_upgrade_recovery(self, engine: DockerEngineClient, tx: dict[str, Any], action: str,
                                confirmed_state: str = "") -> None:
        container_name = str(tx.get("containerName") or "").strip()
        orig_id = str(tx.get("originalContainerId") or "").strip()
        backup_name = str(tx.get("backupContainerName") or "").strip()
        new_id = str(tx.get("newContainerId") or "").strip()
        was_running = bool(tx.get("wasRunning"))

        backup_info = self._try_inspect_container(engine, orig_id)
        new_info = self._try_inspect_container(engine, new_id) if new_id else None
        backup_changed = backup_info is not None and (
            backup_info.get("Id") != orig_id or
            str(backup_info.get("Name") or "").lstrip("/") not in {container_name, backup_name}
        )
        replacement_changed = new_info is not None and (
            new_info.get("Id") != new_id or
            str(new_info.get("Name") or "").lstrip("/") != container_name or new_id == orig_id
        )
        if backup_changed or replacement_changed:
            raise SecurityBoundaryError("RECOVERY_CONTAINER_CONFLICT",
                "容器身份或名称已变更，升级事务已保留", int(HTTPStatus.CONFLICT))
        # A name may now belong to an independent container. A missing or
        # uncommitted ID does not authorize removing that container.
        occupant = self._try_inspect_container(engine, container_name)
        if occupant is not None and occupant.get("Id") not in {orig_id, new_id}:
            raise SecurityBoundaryError("RECOVERY_CONTAINER_CONFLICT",
                "恢复目标名称已被其他容器占用，请先手动处理，升级事务已保留", int(HTTPStatus.CONFLICT))

        if action == "rollback":
            if backup_info is None:
                raise SecurityBoundaryError(
                    "BACKUP_CONTAINER_MISSING",
                    "未检测到原备份容器，无法自动回滚；若新容器正常，请选择「确认保留新容器并清理备份」",
                    int(HTTPStatus.CONFLICT),
                )
            if new_info is not None:
                try:
                    engine.stop_container(new_id, timeout_sec=5)
                except (DockerEngineApiError, SecurityBoundaryError):
                    pass  # force-remove the verified replacement, never the occupant by name
                try:
                    engine.remove_container(new_id, force=True)
                except DockerEngineApiError as exc:
                    if exc.status != int(HTTPStatus.NOT_FOUND):
                        raise classify_engine_api_error(exc, "RECOVER_ROLLBACK_FAILED") from exc
            # Inspect actual state, not the last acknowledged mutation: Docker
            # can rename the old container and then lose its response.
            try:
                if str(backup_info["Name"]).lstrip("/") != container_name:
                    engine.rename_container(orig_id, container_name)
                if bool((backup_info.get("State") or {}).get("Running")) != was_running:
                    if was_running:
                        engine.start_container(orig_id)
                    else:
                        engine.stop_container(orig_id, timeout_sec=5)
            except DockerEngineApiError as exc:
                raise classify_engine_api_error(exc, "RECOVER_ROLLBACK_FAILED") from exc
            restored = self._try_inspect_container(engine, orig_id)
            if (not restored or restored.get("Id") != orig_id or
                    str(restored.get("Name") or "").lstrip("/") != container_name or
                    not _matches_upgrade_state(restored.get("State"), running=was_running)):
                raise SecurityBoundaryError("RECOVER_ROLLBACK_FAILED",
                    "未能确认原容器的名称与运行状态，升级事务已保留", int(HTTPStatus.CONFLICT))
        else:
            if new_info is None or not occupant or occupant.get("Id") != new_id:
                raise SecurityBoundaryError(
                    "NEW_CONTAINER_MISSING",
                    "未检测到重建后的新容器，请选择「回滚到旧容器」以恢复原服务",
                    int(HTTPStatus.CONFLICT),
                )
            if backup_info is not None:
                state = occupant.get("State")
                status = _upgrade_state_name(state)
                if not _matches_upgrade_state(state, running=was_running) and (
                    status in ("unknown", "removing") or confirmed_state != status
                ):
                    raise SecurityBoundaryError("RECOVERY_STATE_CHANGED",
                        "新容器与升级前状态不符，已保留旧备份；请刷新并核对新容器状态", int(HTTPStatus.CONFLICT))
                try:
                    engine.remove_container(orig_id, force=True)
                except DockerEngineApiError as exc:
                    if exc.status != int(HTTPStatus.NOT_FOUND):
                        raise classify_engine_api_error(exc, "RECOVER_FINALIZE_FAILED") from exc

"""Docker Compose stack inventory, inspection, lifecycle actions, pull, and down."""

from __future__ import annotations

import logging
import secrets
from contextlib import nullcontext
from hub.security import atomic_write_private_bytes
from .cli_errors import is_protected_container_name
from .compose_audit import audit_and_rewrite_compose_yaml

import json
import os
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hub.operations import OperationConflictError
from hub.security import SecurityBoundaryError

from .cli_errors import (
    _dk_log,
    classify_docker_cli_error,
)
from .compose_parser import (
    COMPOSE_ACTION_ALLOWED,
    format_compose_env_entries,
    read_compose_env_file,
)

if TYPE_CHECKING:
    from .backend import DockerCtlBackend


class DockerComposeService:
    """Inspect and operate existing Docker Compose stacks."""

    def __init__(self, backend: DockerCtlBackend) -> None:
        self._backend = backend

    @staticmethod
    def _summarize_stack_containers(
        stack_name: str,
        containers_snapshot: list[dict[str, Any]],
    ) -> tuple[str, int, int, list[dict[str, Any]]]:
        target_key = stack_name.strip().lower()
        linked: list[dict[str, Any]] = []
        running_count = 0
        for item in containers_snapshot:
            if not isinstance(item, dict):
                continue
            proj = str(item.get("composeProject") or "").strip().lower()
            if proj != target_key:
                continue
            state = str(item.get("state") or "exited").strip().lower()
            if state == "running":
                running_count += 1
            linked.append(
                {
                    "id": str(item.get("id") or ""),
                    "name": str(item.get("name") or ""),
                    "image": str(item.get("image") or ""),
                    "state": state,
                    "statusText": str(item.get("statusText") or item.get("status") or ""),
                    "ports": str(item.get("ports") or "-"),
                }
            )
        total_count = len(linked)
        if total_count == 0:
            status = "empty"
        elif running_count == total_count:
            status = "running"
        elif running_count > 0:
            status = "partial"
        else:
            status = "stopped"
        return status, running_count, total_count, linked

    @staticmethod
    def _count_compose_services(compose_file: Path) -> int:
        try:
            raw = compose_file.read_text(encoding="utf-8")
            parsed = json.loads(raw)
            if isinstance(parsed, dict) and isinstance(parsed.get("services"), dict):
                return len(parsed["services"])
        except (OSError, ValueError):
            pass
        return 0

    def list_compose_stacks(
        self,
        containers_snapshot: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        stacks: list[dict[str, Any]] = []
        if not self._backend.compose_dir.is_dir():
            return stacks
        live_containers = self._backend._container_service._safe_containers_snapshot(containers_snapshot)
        for child in sorted(self._backend.compose_dir.iterdir(), key=lambda p: p.name):
            with self._backend._get_stack_meta_lock(child.name):
                try:
                    if not child.is_dir() or child.is_symlink():
                        continue
                    yml = child / "compose.yaml"
                    candidate_yml = child / "compose.candidate.yaml"
                    uncommitted = child / ".uncommitted"
                    env_file = child / ".env"
                    if (
                        yml.is_file()
                        and not yml.is_symlink()
                        and not uncommitted.exists()
                        and not uncommitted.is_symlink()
                    ):
                        status, running_count, total_count, linked = self._summarize_stack_containers(
                            child.name, live_containers
                        )
                        env_count = 0
                        if env_file.is_file() and not env_file.is_symlink():
                            try:
                                env_count = len(read_compose_env_file(env_file))
                            except SecurityBoundaryError:
                                env_count = 0
                        entry: dict[str, Any] = {
                            "name": child.name,
                            "updatedAt": int(yml.stat().st_mtime),
                            "status": status,
                            "serviceCount": self._count_compose_services(yml),
                            "runningCount": running_count,
                            "totalCount": total_count,
                            "hasEnv": env_count > 0,
                            "envCount": env_count,
                            "containers": linked,
                        }
                        if candidate_yml.is_file() and not candidate_yml.is_symlink():
                            entry["pendingUpdate"] = True
                        stacks.append(entry)
                except FileNotFoundError:
                    continue
        return stacks

    def list_unconfirmed_compose_deployments(self) -> list[dict[str, Any]]:
        pending: list[dict[str, Any]] = []
        if not self._backend.compose_dir.is_dir():
            return pending
        for child in sorted(self._backend.compose_dir.iterdir(), key=lambda p: p.name):
            with self._backend._get_stack_meta_lock(child.name):
                try:
                    if not child.is_dir() or child.is_symlink():
                        continue
                    yml = child / "compose.yaml"
                    candidate_yml = child / "compose.candidate.yaml"
                    uncommitted = child / ".uncommitted"
                    has_candidate = candidate_yml.is_file() and not candidate_yml.is_symlink()
                    has_uncommitted = uncommitted.exists() and not uncommitted.is_symlink()
                    if has_candidate or has_uncommitted:
                        is_update = (
                            yml.is_file()
                            and not yml.is_symlink()
                            and not has_uncommitted
                        )
                        ts_path = candidate_yml if has_candidate else uncommitted
                        pending.append(
                            {
                                "name": child.name,
                                "kind": "update" if is_update else "create",
                                "updatedAt": int(ts_path.stat().st_mtime),
                            }
                        )
                except FileNotFoundError:
                    continue
        return pending

    def get_compose_stack(
        self,
        *,
        stack_name: str,
        reveal_env: bool = False,
    ) -> dict[str, Any]:
        cleaned_stack = self._backend._compose_deploy_service._validate_stack_name(stack_name)
        stack_dir = self._backend.compose_dir / cleaned_stack
        with self._backend._get_stack_meta_lock(cleaned_stack):
            if stack_dir.is_symlink():
                raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "编排栈目录包含非法符号链接")
            compose_file = stack_dir / "compose.yaml"
            source_file = stack_dir / "compose.source.yaml"
            candidate_file = stack_dir / "compose.candidate.yaml"
            source_candidate_file = stack_dir / "compose.source.candidate.yaml"
            env_file = stack_dir / ".env"
            uncommitted_marker = stack_dir / ".uncommitted"
            if any(
                p.is_symlink()
                for p in (
                    compose_file,
                    source_file,
                    candidate_file,
                    source_candidate_file,
                    env_file,
                    uncommitted_marker,
                )
            ):
                raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "编排栈目录包含非法符号链接")
            if not stack_dir.is_dir() or not compose_file.is_file() or uncommitted_marker.exists():
                raise SecurityBoundaryError(
                    "COMPOSE_STACK_NOT_FOUND",
                    f"未找到已提交的 Compose 编排栈：{cleaned_stack}",
                    int(HTTPStatus.NOT_FOUND),
                )
            has_source = source_file.is_file()
            yaml_content = (source_file if has_source else compose_file).read_text(encoding="utf-8")
            pending_update = candidate_file.is_file()
            candidate_yaml: str | None = None
            if pending_update:
                cand_src = source_candidate_file if source_candidate_file.is_file() else candidate_file
                try:
                    candidate_yaml = cand_src.read_text(encoding="utf-8")
                except OSError:
                    candidate_yaml = None
            env_map = read_compose_env_file(env_file) if env_file.is_file() else {}
            updated_at = int(compose_file.stat().st_mtime)
            service_count = self._count_compose_services(compose_file)

        live_containers = self._backend._container_service._safe_containers_snapshot()
        status, running_count, total_count, linked = self._summarize_stack_containers(cleaned_stack, live_containers)
        stack_summary: dict[str, Any] = {
            "name": cleaned_stack,
            "updatedAt": updated_at,
            "status": status,
            "serviceCount": service_count,
            "runningCount": running_count,
            "totalCount": total_count,
            "hasEnv": len(env_map) > 0,
            "envCount": len(env_map),
            "containers": linked,
        }
        if pending_update:
            stack_summary["pendingUpdate"] = True

        payload: dict[str, Any] = {
            "ok": True,
            "stack": stack_summary,
            "yaml": yaml_content,
            "hasSourceYaml": has_source,
            "pendingUpdate": pending_update,
            "env": format_compose_env_entries(env_map, reveal=reveal_env),
        }
        if candidate_yaml is not None:
            payload["candidateYaml"] = candidate_yaml
        return payload

    def compose_stack_action(
        self,
        *,
        stack_name: str,
        action: str,
    ) -> dict[str, Any]:
        cleaned_stack = self._backend._compose_deploy_service._validate_stack_name(stack_name)
        cleaned_action = (action or "").strip().lower()
        if cleaned_action not in COMPOSE_ACTION_ALLOWED:
            raise SecurityBoundaryError(
                "INVALID_COMPOSE_ACTION",
                "Compose 操作仅支持 start、stop 或 restart",
                int(HTTPStatus.BAD_REQUEST),
            )
        with self._backend._get_stack_lock(cleaned_stack):
            stack_dir = self._backend.compose_dir / cleaned_stack
            compose_file = stack_dir / "compose.yaml"
            uncommitted_marker = stack_dir / ".uncommitted"
            if stack_dir.is_symlink() or compose_file.is_symlink() or uncommitted_marker.is_symlink():
                raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "编排栈目录包含非法符号链接")
            if not stack_dir.is_dir() or not compose_file.is_file() or uncommitted_marker.exists():
                raise SecurityBoundaryError(
                    "COMPOSE_STACK_NOT_FOUND",
                    f"未找到已提交的 Compose 编排栈：{cleaned_stack}",
                    int(HTTPStatus.NOT_FOUND),
                )
            _, compose_cmd_prefix, managed_engine = self._backend._compose_deploy_service._require_compose_engine()
            with self._backend._compose_engine_lock if managed_engine else nullcontext():
                if managed_engine:
                    trusted, _, reason, _, _ = self._backend._compose_engine_service._verify_managed_compose_binary()
                    if not trusted:
                        raise SecurityBoundaryError("COMPOSE_ENGINE_UNTRUSTED", reason, int(HTTPStatus.FORBIDDEN))
                rc, _, err = self._backend.cmd_runner(
                    [*compose_cmd_prefix, "-f", str(compose_file), "-p", cleaned_stack, cleaned_action],
                    90.0,
                )
            if rc != 0:
                raise classify_docker_cli_error(err, "COMPOSE_ACTION_FAILED")
            self._backend.invalidate_overview_cache()
        containers = self._backend._container_service._safe_containers_snapshot()
        stacks = self.list_compose_stacks(containers_snapshot=containers)
        _dk_log(logging.INFO, "compose_action_ok", stack=cleaned_stack, action=cleaned_action, persist=True)
        return {
            "ok": True,
            "stackName": cleaned_stack,
            "action": cleaned_action,
            "composeStacks": stacks,
            "containers": containers,
        }

    def _read_saved_stack_inputs(self, cleaned_stack: str) -> tuple[str, dict[str, str]]:
        stack_dir = self._backend.compose_dir / cleaned_stack
        with self._backend._get_stack_meta_lock(cleaned_stack):
            compose_file = stack_dir / "compose.yaml"
            source_file = stack_dir / "compose.source.yaml"
            env_file = stack_dir / ".env"
            uncommitted_marker = stack_dir / ".uncommitted"
            if any(p.is_symlink() for p in (stack_dir, compose_file, source_file, env_file, uncommitted_marker)):
                raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "编排栈目录包含非法符号链接")
            if not stack_dir.is_dir() or not compose_file.is_file() or uncommitted_marker.exists():
                raise SecurityBoundaryError(
                    "COMPOSE_STACK_NOT_FOUND",
                    f"未找到已提交的 Compose 编排栈：{cleaned_stack}",
                    int(HTTPStatus.NOT_FOUND),
                )
            yaml_text = (source_file if source_file.is_file() else compose_file).read_text(encoding="utf-8")
            env_map = read_compose_env_file(env_file) if env_file.is_file() else {}
            return yaml_text, env_map

    def pull_compose_stack(
        self,
        *,
        stack_name: str,
        confirm_host_privilege: bool = False,
        _operation_id: str | None = None,
        _semaphore_held: bool = False,
        _preaudited: tuple[str, list[str], list[dict[str, Any]], bool, str, dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        cleaned_stack = self._backend._compose_deploy_service._validate_stack_name(stack_name)
        if _preaudited is not None:
            pre_safe, raw_pending, raw_findings, pre_allow_priv, yaml_text, env_map = _preaudited
            pre_pending = list(raw_pending)
            pre_findings = list(raw_findings)
        else:
            yaml_text, env_map = self._read_saved_stack_inputs(cleaned_stack)
            pre_safe, pre_pending, pre_findings, pre_allow_priv = self._backend._compose_deploy_service._audit_compose_for_deploy(
                stack_name=cleaned_stack,
                yaml_text=yaml_text,
                confirm_host_privilege=confirm_host_privilege,
                env_vars=env_map,
                action_kind="compose_pull",
            )

        with self._backend._get_stack_lock(cleaned_stack):
            if not _semaphore_held and not self._backend._pull_semaphore.acquire(timeout=0.01):
                active_view = self._backend._operation_service._find_active_operation(
                    kinds=("pull_image", "compose_up", "compose_pull", "compose_down", "container_upgrade")
                )
                raise OperationConflictError(
                    "PULL_IN_PROGRESS",
                    "当前已有镜像拉取、容器升级或编排任务正在占用网络与存储带宽，请等待其完成后再试",
                    int(HTTPStatus.TOO_MANY_REQUESTS),
                    active_operation=active_view,
                )

            op_id = _operation_id
            owns_op = False
            try:
                if op_id is None:
                    op_id, _ = self._backend._operation_service._create_operation(kind="compose_pull", target=cleaned_stack)
                    owns_op = True
            except Exception:
                if not _semaphore_held:
                    self._backend._pull_semaphore.release()
                raise

            try:
                self._backend._operation_service._update_operation_progress(
                    op_id,
                    stage="校验 Compose 配置与安全策略",
                    progress_mode="indeterminate",
                    detail=f"编排栈：{cleaned_stack}",
                )
                live_host_priv = self._backend.is_host_privilege_enabled()
                if pre_safe is not None and live_host_priv == pre_allow_priv and not pre_findings:
                    safe_yaml = pre_safe
                    pending_host_dirs = list(pre_pending)
                    host_priv_findings: list[dict[str, Any]] = []
                else:
                    safe_yaml, pending_host_dirs, host_priv_findings, live_host_priv = (
                        self._backend._compose_deploy_service._audit_compose_for_deploy(
                            stack_name=cleaned_stack,
                            yaml_text=yaml_text,
                            confirm_host_privilege=confirm_host_privilege,
                            env_vars=env_map,
                            action_kind="compose_pull",
                        )
                    )
                self._backend._compose_deploy_service._verify_compose_volume_ownership(
                    cleaned_stack,
                    json.loads(safe_yaml),
                    allow_host_privilege=live_host_priv,
                )

                stack_dir = self._backend.compose_dir / cleaned_stack
                compose_file = stack_dir / "compose.yaml"
                attempt_file = stack_dir / f".compose.pull.{secrets.token_hex(6)}.yaml"
                try:
                    with self._backend._get_stack_meta_lock(cleaned_stack):
                        if stack_dir.is_symlink() or compose_file.is_symlink() or attempt_file.is_symlink():
                            raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "编排栈目录包含非法符号链接")
                        for logical_dir in pending_host_dirs:
                            self._backend.sandbox.ensure_host_dir(logical_dir, validate_new_segments=False)
                        atomic_write_private_bytes(attempt_file, safe_yaml.encode("utf-8"), mode=0o600)

                    _, compose_cmd_prefix, managed_engine = self._backend._compose_deploy_service._require_compose_engine()
                    with self._backend._compose_engine_lock if managed_engine else nullcontext():
                        if managed_engine:
                            trusted, _, reason, _, _ = self._backend._compose_engine_service._verify_managed_compose_binary()
                            if not trusted:
                                raise SecurityBoundaryError("COMPOSE_ENGINE_UNTRUSTED", reason, int(HTTPStatus.FORBIDDEN))
                        if live_host_priv and not self._backend.is_host_privilege_enabled():
                            if host_priv_findings:
                                raise SecurityBoundaryError("HOST_PRIVILEGE_REQUIRED", "拉取更新前宿主级权限已撤销", 403)
                            audit_and_rewrite_compose_yaml(
                                yaml_text,
                                self._backend.sandbox,
                                stack_name=cleaned_stack,
                                create_host_dirs=False,
                                allow_host_privilege=False,
                                targets_include_protected_container=self._backend._container_service._targets_include_protected_container,
                                env_vars=env_map,
                            )
                            self._backend._compose_deploy_service._verify_compose_volume_ownership(cleaned_stack, json.loads(safe_yaml))

                        self._backend._operation_service._update_operation_progress(
                            op_id,
                            stage="拉取编排镜像",
                            progress_mode="indeterminate",
                            detail=f"正在执行 {cleaned_stack} compose pull",
                        )
                        rc_pull, _, err_pull = self._backend.cmd_runner(
                            [*compose_cmd_prefix, "-f", str(attempt_file), "-p", cleaned_stack, "pull"],
                            300.0,
                        )
                        if rc_pull != 0:
                            raise classify_docker_cli_error(err_pull, "COMPOSE_PULL_FAILED")

                        if live_host_priv and not self._backend.is_host_privilege_enabled() and host_priv_findings:
                            raise SecurityBoundaryError("HOST_PRIVILEGE_REQUIRED", "重建部署前宿主级权限已撤销", 403)

                        self._backend._operation_service._update_operation_progress(
                            op_id,
                            stage="重建并启动编排容器",
                            progress_mode="indeterminate",
                            detail=f"正在执行 {cleaned_stack} compose up -d",
                        )
                        rc_up, _, err_up = self._backend.cmd_runner(
                            [*compose_cmd_prefix, "-f", str(attempt_file), "-p", cleaned_stack, "up", "-d"],
                            180.0,
                        )
                        if rc_up != 0:
                            raise classify_docker_cli_error(err_up, "COMPOSE_DEPLOY_FAILED")

                    with self._backend._get_stack_meta_lock(cleaned_stack):
                        os.replace(attempt_file, compose_file)
                finally:
                    if not attempt_file.is_symlink():
                        attempt_file.unlink(missing_ok=True)

                containers = self._backend._container_service._safe_containers_snapshot()
                stacks = self.list_compose_stacks(containers_snapshot=containers)
                res = {
                    "ok": True,
                    "stackName": cleaned_stack,
                    "composeStacks": stacks,
                    "containers": containers,
                    "operationId": op_id,
                    "operationStatus": "succeeded",
                }
                if owns_op:
                    self._backend._operation_service._finish_operation_success(op_id, res)
                _dk_log(
                    logging.INFO,
                    "compose_pull_ok",
                    stack=cleaned_stack,
                    host_privilege=bool(host_priv_findings),
                    persist=True,
                )
                return res
            except Exception as exc:
                _dk_log(
                    logging.ERROR,
                    "compose_pull_failed",
                    stack=cleaned_stack,
                    error_code=getattr(exc, "code", None),
                    exc_type=type(exc).__name__,
                    persist=True,
                )
                if owns_op and op_id is not None:
                    self._backend._operation_service._finish_operation_error(op_id, exc)
                raise
            finally:
                if not _semaphore_held:
                    self._backend._pull_semaphore.release()

    def start_compose_pull_operation(
        self,
        *,
        stack_name: str,
        confirm_host_privilege: bool = False,
        wait_timeout_sec: float | None = None,
    ) -> tuple[int, dict[str, Any]]:
        cleaned_stack = self._backend._compose_deploy_service._validate_stack_name(stack_name)
        yaml_text, env_map = self._read_saved_stack_inputs(cleaned_stack)
        safe_yaml, pending_host_dirs, findings, allow_priv = self._backend._compose_deploy_service._audit_compose_for_deploy(
            stack_name=cleaned_stack,
            yaml_text=yaml_text,
            confirm_host_privilege=confirm_host_privilege,
            env_vars=env_map,
            action_kind="compose_pull",
        )
        if not self._backend._pull_semaphore.acquire(timeout=0.01):
            active_view = self._backend._operation_service._find_active_operation(
                kinds=("pull_image", "compose_up", "compose_pull", "compose_down", "container_upgrade")
            )
            raise OperationConflictError(
                "PULL_IN_PROGRESS",
                "当前已有镜像拉取、容器升级或编排任务正在占用网络与存储带宽，请等待其完成后再试",
                int(HTTPStatus.TOO_MANY_REQUESTS),
                active_operation=active_view,
            )
        return self._backend._operation_service._run_tracked_operation(
            kind="compose_pull",
            target=cleaned_stack,
            wait_timeout_sec=wait_timeout_sec,
            release_slot=self._backend._pull_semaphore.release,
            runner_fn=lambda op_id: self.pull_compose_stack(
                stack_name=cleaned_stack,
                confirm_host_privilege=confirm_host_privilege,
                _operation_id=op_id,
                _semaphore_held=True,
                _preaudited=(safe_yaml, pending_host_dirs, findings, allow_priv, yaml_text, env_map),
            ),
        )

    def down_compose_stack(
        self,
        *,
        stack_name: str,
        remove_config: bool = False,
        _operation_id: str | None = None,
        _semaphore_held: bool = False,
    ) -> dict[str, Any]:
        cleaned_stack = self._backend._compose_deploy_service._validate_stack_name(stack_name)
        with self._backend._get_stack_lock(cleaned_stack):
            if not _semaphore_held and not self._backend._pull_semaphore.acquire(timeout=0.01):
                active_view = self._backend._operation_service._find_active_operation(
                    kinds=("pull_image", "compose_up", "compose_pull", "compose_down", "container_upgrade")
                )
                raise OperationConflictError(
                    "PULL_IN_PROGRESS",
                    "当前已有镜像拉取、容器升级或编排任务正在占用网络与存储带宽，请等待其完成后再试",
                    int(HTTPStatus.TOO_MANY_REQUESTS),
                    active_operation=active_view,
                )

            op_id = _operation_id
            owns_op = False
            try:
                if op_id is None:
                    op_id, _ = self._backend._operation_service._create_operation(kind="compose_down", target=cleaned_stack)
                    owns_op = True
            except Exception:
                if not _semaphore_held:
                    self._backend._pull_semaphore.release()
                raise

            try:
                stack_dir = self._backend.compose_dir / cleaned_stack
                compose_file = stack_dir / "compose.yaml"
                uncommitted_marker = stack_dir / ".uncommitted"
                if stack_dir.is_symlink() or compose_file.is_symlink() or uncommitted_marker.is_symlink():
                    raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "编排栈目录包含非法符号链接")
                if not stack_dir.is_dir() or not compose_file.is_file() or uncommitted_marker.exists():
                    raise SecurityBoundaryError(
                        "COMPOSE_STACK_NOT_FOUND",
                        f"未找到已提交的 Compose 编排栈：{cleaned_stack}",
                        int(HTTPStatus.NOT_FOUND),
                    )

                # Defense-in-depth: never allow compose down to touch protected system container miot_central
                current_containers = self._backend._container_service._safe_containers_snapshot()
                for c in current_containers:
                    if (
                        str(c.get("composeProject") or "").strip().lower() == cleaned_stack
                        and (c.get("protectedSystem") or is_protected_container_name(str(c.get("name") or "")))
                    ):
                        raise SecurityBoundaryError(
                            "PROTECTED_CONTAINER",
                            "禁止清理包含系统核心容器 miot_central 的编排栈",
                            int(HTTPStatus.FORBIDDEN),
                        )

                _, compose_cmd_prefix, managed_engine = self._backend._compose_deploy_service._require_compose_engine()
                with self._backend._compose_engine_lock if managed_engine else nullcontext():
                    if managed_engine:
                        trusted, _, reason, _, _ = self._backend._compose_engine_service._verify_managed_compose_binary()
                        if not trusted:
                            raise SecurityBoundaryError("COMPOSE_ENGINE_UNTRUSTED", reason, int(HTTPStatus.FORBIDDEN))
                    self._backend._operation_service._update_operation_progress(
                        op_id,
                        stage="停止并清理编排容器与网络",
                        progress_mode="indeterminate",
                        detail=f"正在执行 {cleaned_stack} compose down（保留持久化数据卷）",
                    )
                    # Guardrail: NEVER pass --volumes or -v to compose down.
                    rc, _, err = self._backend.cmd_runner(
                        [*compose_cmd_prefix, "-f", str(compose_file), "-p", cleaned_stack, "down", "--remove-orphans"],
                        120.0,
                    )
                if rc != 0:
                    raise classify_docker_cli_error(err, "COMPOSE_DOWN_FAILED")

                if remove_config:
                    self._backend._operation_service._update_operation_progress(
                        op_id,
                        stage="移除编排栈托管配置",
                        progress_mode="indeterminate",
                        detail=f"正在移除 {cleaned_stack} 的本地编排文件与 .env",
                    )
                    with self._backend._get_stack_meta_lock(cleaned_stack):
                        known_files = (
                            "compose.yaml",
                            "compose.source.yaml",
                            ".env",
                            "compose.candidate.yaml",
                            "compose.source.candidate.yaml",
                            ".env.candidate",
                            ".uncommitted",
                        )
                        for fname in known_files:
                            fpath = stack_dir / fname
                            if fpath.is_symlink():
                                raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "编排栈目录包含非法符号链接")
                            fpath.unlink(missing_ok=True)
                        for pattern in (".compose.attempt.*.yaml", ".compose.source.attempt.*.yaml", ".compose.pull.*.yaml", ".env.attempt.*"):
                            for stale in stack_dir.glob(pattern):
                                if not stale.is_symlink():
                                    stale.unlink(missing_ok=True)
                        try:
                            stack_dir.rmdir()
                        except OSError:
                            pass

                containers = self._backend._container_service._safe_containers_snapshot()
                stacks = self.list_compose_stacks(containers_snapshot=containers)
                res = {
                    "ok": True,
                    "stackName": cleaned_stack,
                    "removedConfig": bool(remove_config),
                    "composeStacks": stacks,
                    "containers": containers,
                    "operationId": op_id,
                    "operationStatus": "succeeded",
                }
                if owns_op:
                    self._backend._operation_service._finish_operation_success(op_id, res)
                _dk_log(
                    logging.INFO,
                    "compose_down_ok",
                    stack=cleaned_stack,
                    remove_config=bool(remove_config),
                    persist=True,
                )
                return res
            except Exception as exc:
                _dk_log(
                    logging.ERROR,
                    "compose_down_failed",
                    stack=cleaned_stack,
                    error_code=getattr(exc, "code", None),
                    exc_type=type(exc).__name__,
                    persist=True,
                )
                if owns_op and op_id is not None:
                    self._backend._operation_service._finish_operation_error(op_id, exc)
                raise
            finally:
                if not _semaphore_held:
                    self._backend._pull_semaphore.release()

    def start_compose_down_operation(
        self,
        *,
        stack_name: str,
        remove_config: bool = False,
        wait_timeout_sec: float | None = None,
    ) -> tuple[int, dict[str, Any]]:
        cleaned_stack = self._backend._compose_deploy_service._validate_stack_name(stack_name)
        stack_dir = self._backend.compose_dir / cleaned_stack
        compose_file = stack_dir / "compose.yaml"
        uncommitted_marker = stack_dir / ".uncommitted"
        if stack_dir.is_symlink() or compose_file.is_symlink() or uncommitted_marker.is_symlink():
            raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "编排栈目录包含非法符号链接")
        if not stack_dir.is_dir() or not compose_file.is_file() or uncommitted_marker.exists():
            raise SecurityBoundaryError(
                "COMPOSE_STACK_NOT_FOUND",
                f"未找到已提交的 Compose 编排栈：{cleaned_stack}",
                int(HTTPStatus.NOT_FOUND),
            )
        if not self._backend._pull_semaphore.acquire(timeout=0.01):
            active_view = self._backend._operation_service._find_active_operation(
                kinds=("pull_image", "compose_up", "compose_pull", "compose_down", "container_upgrade")
            )
            raise OperationConflictError(
                "PULL_IN_PROGRESS",
                "当前已有镜像拉取、容器升级或编排任务正在占用网络与存储带宽，请等待其完成后再试",
                int(HTTPStatus.TOO_MANY_REQUESTS),
                active_operation=active_view,
            )
        return self._backend._operation_service._run_tracked_operation(
            kind="compose_down",
            target=cleaned_stack,
            wait_timeout_sec=wait_timeout_sec,
            release_slot=self._backend._pull_semaphore.release,
            runner_fn=lambda op_id: self.down_compose_stack(
                stack_name=cleaned_stack,
                remove_config=remove_config,
                _operation_id=op_id,
                _semaphore_held=True,
            ),
        )

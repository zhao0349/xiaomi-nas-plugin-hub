"""Standalone single-container operations and HTTP route dispatch for Docker Console."""

from __future__ import annotations

import logging
import secrets
from http import HTTPStatus
from typing import Any

from .standalone_spec import (
    BACKUP_NAME_MARKER,
    assert_standalone_container_scope,
    extract_exportable_container_config,
    validate_and_build_standalone_spec,
    validate_resource_limits,
)


class StandaloneContainerController:
    """Plugin-owned controller for standalone container limits, config export, create, and recreate."""

    def __init__(self, backend: Any, hooks: dict[str, Any]) -> None:
        self.backend = backend
        self.hooks = hooks

    def update_container_resources(
        self,
        *,
        container_id: str,
        cpu_limit_cores: float | int | None = None,
        memory_limit_bytes: int | float | None = None,
    ) -> dict[str, Any]:
        sec_err = self.hooks["security_error"]
        target = self.backend._validate_container_ref(container_id)
        if self.backend._targets_include_protected_container([target]):
            raise sec_err(
                "PROTECTED_CONTAINER",
                "系统核心容器 miot_central 禁止修改实时 CPU 或内存限制",
                int(HTTPStatus.FORBIDDEN),
            )
        norm_cpu, norm_mem = validate_resource_limits(
            cpu_limit_cores,
            memory_limit_bytes,
            require_at_least_one=True,
            security_error=sec_err,
        )
        cmd = [self.backend.docker_bin, "update"]
        if norm_cpu is not None:
            cpu_arg = "0" if norm_cpu == 0 else f"{norm_cpu:g}"
            cmd.append(f"--cpus={cpu_arg}")
        if norm_mem is not None:
            if norm_mem == 0:
                cmd.extend(["--memory=0", "--memory-swap=0"])
            else:
                cmd.extend([f"--memory={norm_mem}", f"--memory-swap={norm_mem}"])
        cmd.append(target)
        try:
            rc, _, err = self.backend.cmd_runner(cmd, 15.0)
            if rc != 0:
                raise self.hooks["classify_docker_cli_error"](err)
            self.hooks["log"](
                logging.INFO,
                "container_resources_updated",
                target=target,
                cpu_limit_cores=norm_cpu,
                memory_limit_bytes=norm_mem,
            )
            return {
                "ok": True,
                "containerId": target,
                "cpuLimitCores": norm_cpu if norm_cpu is not None else 0,
                "memoryLimitBytes": norm_mem if norm_mem is not None else 0,
                "containers": self.backend.list_containers(),
            }
        finally:
            self.backend.invalidate_overview_cache()

    def create_standalone_container(
        self,
        *,
        name: str,
        image: str,
        ports: Any = None,
        mounts: Any = None,
        env: Any = None,
        network: str = "bridge",
        restart_policy: str = "unless-stopped",
        cpu_limit_cores: float | int | None = None,
        memory_limit_bytes: int | float | None = None,
        start: bool = True,
        privileged: bool = False,
        devices: Any = None,
        confirm_host_privilege: bool = False,
    ) -> dict[str, Any]:
        engine_err = self.hooks["docker_engine_api_error"]
        sec_err = self.hooks["security_error"]
        classify_engine = self.hooks["classify_engine_api_error"]

        clean_name, create_body, used_host_priv = validate_and_build_standalone_spec(
            self.backend,
            self.hooks,
            name=name,
            image=image,
            ports=ports,
            mounts=mounts,
            env=env,
            network=network,
            restart_policy=restart_policy,
            cpu_limit_cores=cpu_limit_cores,
            memory_limit_bytes=memory_limit_bytes,
            privileged=privileged,
            devices=devices,
            confirm_host_privilege=confirm_host_privilege,
            action_kind="container_create",
        )
        engine = self.backend._get_engine_client()
        try:
            new_cid = engine.create_container(clean_name, create_body)
        except engine_err as exc:
            raise classify_engine(exc, "CONTAINER_CREATE_FAILED") from exc

        if start:
            try:
                engine.start_container(new_cid)
            except engine_err as exc:
                try:
                    engine.remove_container(new_cid, force=True)
                except (engine_err, sec_err):
                    pass
                raise classify_engine(exc, "CONTAINER_START_FAILED") from exc

        try:
            self.hooks["log"](
                logging.INFO,
                "standalone_container_created",
                name=clean_name,
                image=create_body["Image"],
                started=bool(start),
                host_privilege=used_host_priv,
                persist=True,
            )
            return {
                "ok": True,
                "containerId": new_cid[:12] if len(new_cid) > 12 else new_cid,
                "fullContainerId": new_cid,
                "name": clean_name,
                "image": create_body["Image"],
                "started": bool(start),
                "containers": self.backend.list_containers(),
            }
        finally:
            self.backend.invalidate_overview_cache()

    def get_container_config(self, *, container_id: str) -> dict[str, Any]:
        engine_err = self.hooks["docker_engine_api_error"]
        sec_err = self.hooks["security_error"]
        classify_engine = self.hooks["classify_engine_api_error"]

        cleaned_ref = self.backend._validate_container_ref(container_id)
        engine = self.backend._get_engine_client()
        try:
            inspect_data = engine.inspect_container(cleaned_ref)
        except engine_err as exc:
            raise classify_engine(exc, "CONTAINER_INSPECT_FAILED") from exc

        container_name, old_cid = assert_standalone_container_scope(
            inspect_data,
            cleaned_ref,
            hooks=self.hooks,
            action_label="导出或编辑配置",
        )
        img_id = str(inspect_data.get("Image") or "").strip()
        img_inspect: dict[str, Any] | None = None
        if img_id:
            try:
                img_inspect = engine.inspect_image(img_id)
            except (engine_err, sec_err):
                img_inspect = None

        config = extract_exportable_container_config(inspect_data, img_inspect)
        return {
            "ok": True,
            "containerId": old_cid[:12] if len(old_cid) > 12 else old_cid,
            "containerName": container_name,
            "config": config,
        }

    def recreate_standalone_container(
        self,
        *,
        container_id: str,
        name: str = "",
        image: str = "",
        ports: Any = None,
        mounts: Any = None,
        env: Any = None,
        network: str = "",
        restart_policy: str = "",
        cpu_limit_cores: float | int | None = None,
        memory_limit_bytes: int | float | None = None,
        privileged: bool = False,
        devices: Any = None,
        confirm_host_privilege: bool = False,
    ) -> dict[str, Any]:
        engine_err = self.hooks["docker_engine_api_error"]
        sec_err = self.hooks["security_error"]
        classify_engine = self.hooks["classify_engine_api_error"]
        matches_state = self.hooks["matches_upgrade_state"]
        build_recreate = self.hooks["build_recreate_spec"]
        hc_timeout = self.hooks["compute_healthcheck_timeout_sec"]
        vol_warning = self.hooks["upgrade_volume_non_rollback_warning"]

        cleaned_ref = self.backend._validate_container_ref(container_id)
        engine = self.backend._get_engine_client()
        try:
            old_inspect = engine.inspect_container(cleaned_ref)
        except engine_err as exc:
            raise classify_engine(exc, "CONTAINER_INSPECT_FAILED") from exc

        old_name, old_cid = assert_standalone_container_scope(
            old_inspect,
            cleaned_ref,
            hooks=self.hooks,
            action_label="单容器编辑重建",
        )
        if (old_inspect.get("HostConfig") or {}).get("AutoRemove") is True:
            raise sec_err(
                "AUTO_REMOVE_CONTAINER_UNSUPPORTED",
                "自动删除容器无法保留旧实例进行安全编辑回滚",
                int(HTTPStatus.CONFLICT),
            )
        if any(
            str(tx.get("containerName") or "") == old_name or str(tx.get("originalContainerId") or "") == old_cid
            for tx in self.backend._load_all_container_upgrade_txs()
        ):
            raise sec_err(
                "UPGRADE_PENDING_RECOVERY",
                f"容器 {old_name} 存在未完成的升级事务记录，请先在顶部恢复横幅中选择回滚或确认完成",
                int(HTTPStatus.CONFLICT),
            )

        old_cfg = old_inspect.get("Config") or {}
        old_hc = old_inspect.get("HostConfig") or {}
        old_image_id = str(old_inspect.get("Image") or "").strip()
        old_img_inspect: dict[str, Any] | None = None
        if old_image_id:
            try:
                old_img_inspect = engine.inspect_image(old_image_id)
            except (engine_err, sec_err):
                old_img_inspect = None

        target_name_raw = (name or "").strip() or old_name
        target_image_raw = (image or "").strip() or str(old_cfg.get("Image") or "").strip()
        target_network = (network or "").strip() or str(old_hc.get("NetworkMode") or "bridge").strip() or "bridge"
        target_policy = (
            (restart_policy or "").strip()
            or str((old_hc.get("RestartPolicy") or {}).get("Name") or "no").strip()
            or "no"
        )

        base_body, extra_networks = build_recreate(old_inspect, old_img_inspect, target_image_raw)
        clean_name, create_body, _used_host_priv = validate_and_build_standalone_spec(
            self.backend,
            self.hooks,
            name=target_name_raw,
            image=target_image_raw,
            ports=ports,
            mounts=mounts,
            env=env,
            network=target_network,
            restart_policy=target_policy,
            cpu_limit_cores=cpu_limit_cores,
            memory_limit_bytes=memory_limit_bytes,
            privileged=privileged,
            devices=devices,
            confirm_host_privilege=confirm_host_privilege,
            action_kind="container_recreate",
            base_body=base_body,
        )

        old_state = old_inspect.get("State")
        was_running = matches_state(old_state, running=True)
        if not was_running and not matches_state(old_state, running=False):
            raise sec_err(
                "CONTAINER_STATE_CONFLICT",
                "原容器不处于正常运行或停止状态，未执行编辑重建",
                int(HTTPStatus.CONFLICT),
            )

        backup_name = f"{old_name}{BACKUP_NAME_MARKER}{(old_cid[:6] or secrets.token_hex(3))}"
        stopped_old = False
        renamed_old = False
        new_cid = ""

        try:
            if was_running:
                engine.stop_container(old_cid, timeout_sec=15)
                stopped_old = True
            engine.rename_container(old_cid, backup_name)
            renamed_old = True

            new_cid = engine.create_container(clean_name, create_body)
            old_primary_net = str(old_hc.get("NetworkMode") or "bridge").strip() or "bridge"
            if target_network == old_primary_net and target_network not in ("host", "none"):
                for net_name, ep_cfg in extra_networks:
                    engine.connect_network(net_name, new_cid, ep_cfg)

            if was_running:
                engine.start_container(new_cid)
                new_inspect = engine.inspect_container(new_cid)
                has_hc, wait_budget = hc_timeout(new_inspect)
                if not has_hc:
                    wait_budget = self.backend._no_healthcheck_stability_sec
                wait_start = self.backend.monotonic_clock()
                while True:
                    cur_inspect = engine.inspect_container(new_cid)
                    cur_state = cur_inspect.get("State") or {}
                    is_oom = bool(cur_state.get("OOMKilled"))
                    restart_count = int(cur_inspect.get("RestartCount") or cur_state.get("RestartCount") or 0)
                    exit_code = int(cur_state.get("ExitCode") or 0)
                    if is_oom or restart_count > 0 or not matches_state(cur_state, running=True):
                        detail = (
                            "重建容器触发 OOM 内存溢出被终止"
                            if is_oom
                            else f"重建容器不再正常运行（status={cur_state.get('Status')}, exitCode={exit_code}, restartCount={restart_count}）"
                        )
                        raise sec_err("NEW_CONTAINER_UNHEALTHY", detail, int(HTTPStatus.BAD_GATEWAY))
                    elapsed = max(0.0, self.backend.monotonic_clock() - wait_start)
                    if has_hc:
                        health_status = str((cur_state.get("Health") or {}).get("Status") or "").strip().lower()
                        if health_status == "healthy":
                            break
                        if health_status == "unhealthy":
                            raise sec_err(
                                "NEW_CONTAINER_UNHEALTHY",
                                "重建容器 HEALTHCHECK 状态报告为 unhealthy",
                                int(HTTPStatus.BAD_GATEWAY),
                            )
                        if elapsed >= wait_budget:
                            raise sec_err(
                                "NEW_CONTAINER_HEALTH_TIMEOUT",
                                f"等待重建容器 HEALTHCHECK 健康就绪超时（{int(wait_budget)} 秒内仍为 {health_status or 'starting'}）",
                                int(HTTPStatus.GATEWAY_TIMEOUT),
                            )
                    else:
                        if elapsed >= wait_budget:
                            break
                    sleep_slice = min(self.backend._upgrade_poll_interval_sec, max(0.001, wait_budget - elapsed))
                    self.backend._sleep_fn(sleep_slice)
                health_mode = "healthcheck" if has_hc else "running_stability_15s"
                health_summary = (
                    f"容器 {clean_name} 编辑重建并通过 HEALTHCHECK 健康核验，旧备份容器已清理。"
                    if has_hc
                    else f"容器 {clean_name} 编辑重建完成：已通过运行稳定性核验，旧备份容器已清理。"
                )
            else:
                health_mode = "stopped_recreated"
                health_summary = f"容器 {clean_name} 编辑前处于停止状态，已按新配置重建并保持停止。"
        except Exception as mut_exc:
            mutated = stopped_old or renamed_old or bool(new_cid)
            if not mutated:
                if isinstance(mut_exc, engine_err):
                    raise classify_engine(mut_exc, "CONTAINER_RECREATE_FAILED") from mut_exc
                raise
            reason_text = (
                mut_exc.message
                if isinstance(mut_exc, (sec_err, engine_err))
                else str(mut_exc) or type(mut_exc).__name__
            )
            if new_cid:
                try:
                    engine.remove_container(new_cid, force=True)
                except (engine_err, sec_err):
                    pass
            if renamed_old:
                try:
                    engine.rename_container(old_cid, old_name)
                except (engine_err, sec_err):
                    pass
            if was_running and stopped_old:
                try:
                    engine.start_container(old_cid)
                except (engine_err, sec_err):
                    pass
            self.backend.invalidate_overview_cache()
            self.hooks["log"](
                logging.WARNING,
                "standalone_container_recreate_rolled_back",
                container=old_name,
                reason=reason_text,
                persist=True,
            )
            raise sec_err(
                "CONTAINER_RECREATE_ROLLED_BACK",
                f"容器 {old_name} 编辑重建失败（{reason_text}），已使用 v=0 清理失败实例并自动回滚至原容器（{vol_warning}）",
                int(HTTPStatus.BAD_GATEWAY),
            ) from mut_exc

        try:
            engine.remove_container(old_cid, force=True)
        except engine_err:
            pass

        try:
            self.hooks["log"](
                logging.INFO,
                "standalone_container_recreated",
                old_name=old_name,
                new_name=clean_name,
                old_id=old_cid[:12],
                new_id=new_cid[:12],
                persist=True,
            )
            return {
                "ok": True,
                "containerName": clean_name,
                "oldContainerId": old_cid[:12] if len(old_cid) > 12 else old_cid,
                "newContainerId": new_cid[:12] if len(new_cid) > 12 else new_cid,
                "recreated": True,
                "healthVerificationMode": health_mode,
                "healthVerificationSummary": health_summary,
                "containers": self.backend.list_containers(),
            }
        finally:
            self.backend.invalidate_overview_cache()

    def handle_api_get(self, handler: Any, sub_path: str, params: dict[str, list[str]]) -> bool:
        if sub_path != "/api/containers/config":
            return False
        if not handler._require_auth(mutate=False):
            return True
        cid = params.get("id", [""])[0]
        handler._send_json(HTTPStatus.OK, self.get_container_config(container_id=cid))
        return True

    def handle_api_post(self, handler: Any, sub_path: str) -> bool:
        hp_confirm_err = self.hooks["host_privilege_confirm_error"]
        if sub_path == "/api/containers/resources":
            if not handler._require_auth(mutate=True):
                return True
            body = handler._read_json_object(
                max_bytes=4096,
                allowed_keys={"id", "cpuLimitCores", "memoryLimitBytes"},
            )
            res = self.update_container_resources(
                container_id=handler._req_str(body, "id", default=""),
                cpu_limit_cores=body.get("cpuLimitCores"),
                memory_limit_bytes=body.get("memoryLimitBytes"),
            )
            handler._send_json(HTTPStatus.OK, res)
            return True

        if sub_path == "/api/containers/create":
            if not handler._require_auth(mutate=True):
                return True
            body = handler._read_json_object(
                max_bytes=65536,
                allowed_keys={
                    "name",
                    "image",
                    "ports",
                    "mounts",
                    "env",
                    "network",
                    "restartPolicy",
                    "cpuLimitCores",
                    "memoryLimitBytes",
                    "start",
                    "privileged",
                    "devices",
                    "confirmHostPrivilege",
                },
            )
            try:
                res = self.create_standalone_container(
                    name=handler._req_str(body, "name", default=""),
                    image=handler._req_str(body, "image", default=""),
                    ports=body.get("ports"),
                    mounts=body.get("mounts"),
                    env=body.get("env"),
                    network=handler._req_str(body, "network", default="bridge"),
                    restart_policy=handler._req_str(body, "restartPolicy", default="unless-stopped"),
                    cpu_limit_cores=body.get("cpuLimitCores"),
                    memory_limit_bytes=body.get("memoryLimitBytes"),
                    start=handler._opt_bool(body, "start", default=True),
                    privileged=handler._opt_bool(body, "privileged", default=False),
                    devices=body.get("devices"),
                    confirm_host_privilege=handler._opt_bool(body, "confirmHostPrivilege", default=False),
                )
            except hp_confirm_err as exc:
                handler._send_json(exc.status, exc.to_payload())
                return True
            handler._send_json(HTTPStatus.OK, res)
            return True

        if sub_path == "/api/containers/recreate":
            if not handler._require_auth(mutate=True):
                return True
            body = handler._read_json_object(
                max_bytes=65536,
                allowed_keys={
                    "id",
                    "name",
                    "image",
                    "ports",
                    "mounts",
                    "env",
                    "network",
                    "restartPolicy",
                    "cpuLimitCores",
                    "memoryLimitBytes",
                    "privileged",
                    "devices",
                    "confirmHostPrivilege",
                },
            )
            try:
                res = self.recreate_standalone_container(
                    container_id=handler._req_str(body, "id", default=""),
                    name=handler._req_str(body, "name", default=""),
                    image=handler._req_str(body, "image", default=""),
                    ports=body.get("ports"),
                    mounts=body.get("mounts"),
                    env=body.get("env"),
                    network=handler._req_str(body, "network", default=""),
                    restart_policy=handler._req_str(body, "restartPolicy", default=""),
                    cpu_limit_cores=body.get("cpuLimitCores"),
                    memory_limit_bytes=body.get("memoryLimitBytes"),
                    privileged=handler._opt_bool(body, "privileged", default=False),
                    devices=body.get("devices"),
                    confirm_host_privilege=handler._opt_bool(body, "confirmHostPrivilege", default=False),
                )
            except hp_confirm_err as exc:
                handler._send_json(exc.status, exc.to_payload())
                return True
            handler._send_json(HTTPStatus.OK, res)
            return True

        return False

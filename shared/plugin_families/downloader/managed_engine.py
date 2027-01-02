"""Managed Docker container deployment, lifecycle actions, and bridge NAT control."""

from __future__ import annotations

import logging
import os
import re
import secrets
import stat
import time
from http import HTTPStatus
from pathlib import Path
from typing import Any

from shared.plugin_runtime.download_labels import (
    MANAGED_CONTAINER_LABEL_KEY,
    MANAGED_PROVIDER_LABEL_KEY,
)
from shared.plugin_runtime.operations import (
    DockerPullProgressParser,
    OperationConflictError,
    run_streaming_command,
)
from shared.plugin_runtime.security_io import (
    SecurityBoundaryError,
    atomic_write_private_bytes,
    ensure_private_dir,
    read_regular_file_bytes,
    resolve_data_owner_ids,
)

from .validation import (
    MANAGED_IDLE_IO_LABEL_KEY,
    MANAGED_IDLE_IO_PROFILE_VERSION,
    MIN_DATA_PARTITION_FREE_BYTES,
    _atomic_write_json_0600_fsync,
    _default_sys_cmd_runner,
    _dl_log,
    _path_present,
    validate_engine_image_ref,
    validate_rfc1918_bridge_cidr,
)


class DownloadManagedEngineMixin:
    """Managed container deployment, start/stop/restart/uninstall, and bridge NAT."""

    @staticmethod
    def _set_engine_config_owner(cfg_dir: Path, owner_ids: tuple[int, int]) -> None:
        # The previous engine UID owns private tokens, databases and saved sessions.
        # Walk only the stopped engine's config mount, never its downloads mount.
        for _, _, files, dir_fd in os.fwalk(cfg_dir, topdown=False):
            for name in files:
                st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                if stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and (st.st_uid, st.st_gid) != owner_ids:
                    os.chown(name, *owner_ids, dir_fd=dir_fd, follow_symlinks=False)
            st = os.fstat(dir_fd)
            if (st.st_uid, st.st_gid) != owner_ids:
                os.fchown(dir_fd, *owner_ids)


    def _build_managed_run_argv(
        self,
        *,
        image_ref: str,
        host_data_root: Path,
        config_dir: Path,
        owner_ids: tuple[int, int] | None = None,
    ) -> list[str]:
        spec = self._engine_spec()
        data_posix = host_data_root.as_posix()
        cfg_posix = config_dir.as_posix()
        if "/bak" in f"{data_posix}/" or "/bak" in f"{cfg_posix}/":
            raise SecurityBoundaryError(
                "FORBIDDEN_BAK_MOUNT",
                "严禁挂载或访问 /nas/pool0/<owner>/bak 目录",
                int(HTTPStatus.FORBIDDEN),
            )
        argv: list[str] = [
            self.docker_bin,
            "run",
            "-d",
            "--name",
            str(spec["containerName"]),
            "--restart",
            "unless-stopped",
            "--network",
            "bridge",
            "-p",
            str(spec["loopbackBind"]),
            "--security-opt",
            "no-new-privileges:true",
            "--cap-drop",
            "ALL",
            "--memory",
            str(spec["memoryLimit"]),
            "--pids-limit",
            str(spec["pidsLimit"]),
            "--label",
            f"{MANAGED_CONTAINER_LABEL_KEY}=true",
            "--label",
            f"{MANAGED_PROVIDER_LABEL_KEY}={self.provider_id}",
            "--label",
            f"{MANAGED_IDLE_IO_LABEL_KEY}={MANAGED_IDLE_IO_PROFILE_VERSION}",
        ]
        if owner_ids is not None and spec.get("matchHostDataOwner"):
            argv.extend(["--user", f"{owner_ids[0]}:{owner_ids[1]}"])
        if spec["readOnly"]:
            argv.append("--read-only")
        if spec["tmpfs"]:
            argv.extend(["--tmpfs", str(spec["tmpfs"])])
        for cap in spec["capAdd"]:
            argv.extend(["--cap-add", str(cap)])
        for env_kv in spec["extraEnv"]:
            argv.extend(["-e", str(env_kv)])
        owner_env_fn = spec.get("ownerEnvArgs")
        if owner_ids is not None and callable(owner_env_fn):
            argv.extend(owner_env_fn(owner_ids))
        mount_target = str(spec.get("configMountTarget") or "/config")
        download_target = str(spec.get("downloadMountTarget") or "/downloads")
        argv.extend(
            [
                "-v",
                f"{data_posix}:{download_target}",
                "-v",
                f"{cfg_posix}:{mount_target}",
                image_ref,
            ]
        )
        return argv

    def _resolve_deploy_image(self, *, image_ref: str = "", mirror_prefix: str = "") -> str:
        spec = self._engine_spec()
        base_image = (image_ref or "").strip() or str(spec["defaultImage"])
        prefix = (mirror_prefix or "").strip().strip("/")
        if prefix:
            if "://" in prefix or any(ord(c) <= 32 for c in prefix) or prefix.startswith("-"):
                raise SecurityBoundaryError(
                    "INVALID_IMAGE_REF",
                    "镜像加速前缀格式非法（仅允许域名与路径前缀，不含协议头与空格）",
                    int(HTTPStatus.BAD_REQUEST),
                )
            combined = f"{prefix}/{base_image.lstrip('/')}"
        else:
            combined = base_image
        return validate_engine_image_ref(combined)

    def deploy_managed_engine(
        self,
        *,
        image_ref: str = "",
        mirror_prefix: str = "",
        _operation_id: str | None = None,
        _lock_held: bool = False,
    ) -> dict[str, Any]:
        final_image = self._resolve_deploy_image(image_ref=image_ref, mirror_prefix=mirror_prefix)
        spec = self._engine_spec()
        cname = str(spec["containerName"])
        if not _lock_held:
            acquired = self._engine_mutation_lock.acquire(blocking=False)
            if not acquired:
                active_view = self._find_active_engine_operation()
                raise OperationConflictError(
                    "ENGINE_OP_BUSY",
                    "当前已有下载引擎部署或生命周期任务正在执行，请稍后再试",
                    int(HTTPStatus.TOO_MANY_REQUESTS),
                    active_operation=active_view,
                )

        op_id = _operation_id
        owns_op = False
        try:
            if op_id is None:
                op_id, _ = self._create_engine_operation(kind="engine_deploy", target=final_image)
                owns_op = True
        except Exception:
            if not _lock_held:
                self._engine_mutation_lock.release()
            raise

        try:
            self._update_engine_operation_progress(
                op_id,
                stage="校验 /data 空间与数据池",
                progress_mode="indeterminate",
                detail=f"正在检查 /data 可用空间（最低 {MIN_DATA_PARTITION_FREE_BYTES // (1024 * 1024)} MiB）与数据池挂载",
            )
            # 1. Enforce /data >= 768 MiB free space threshold BEFORE pulling image
            disk = self._probe_data_partition_space()
            if not disk["available"] or not disk["sufficient"]:
                raise SecurityBoundaryError(
                    "INSUFFICIENT_DATA_SPACE",
                    f"/data 分区可用空间不足（当前 {disk['freeMiB']} MiB，低于最低门槛 {disk['minRequiredMiB']} MiB），已阻断镜像拉取以保护内置 eMMC。",
                    int(HTTPStatus.INSUFFICIENT_STORAGE),
                )

            # 2. Enforce data pool readiness and strictly scoped mounts (never bak/)
            self._update_engine_operation_progress(
                op_id,
                stage="准备受管配置目录",
                progress_mode="indeterminate",
                detail=f"配置目录：{self.engine_config_dir}",
            )
            self.sandbox.ensure_pool_ready()
            host_data_root = self.sandbox.data_root
            if self.engine_config_dir.is_symlink():
                raise SecurityBoundaryError(
                    "SYMLINK_FORBIDDEN",
                    "受管下载引擎配置目录不能为符号链接",
                    int(HTTPStatus.BAD_REQUEST),
                )
            owner_ids = resolve_data_owner_ids(host_data_root)
            if os.name == "posix" and owner_ids is None:
                raise SecurityBoundaryError(
                    "DATA_POOL_OWNER_UNKNOWN",
                    "无法解析机主账户及数据目录属组，请检查数据池后再部署下载引擎",
                    int(HTTPStatus.CONFLICT),
                )

            # 3. Refuse touching any pre-existing container lacking ownership labels
            existing = self._inspect_managed_container()
            if existing["exists"] and not existing["ownershipVerified"]:
                raise SecurityBoundaryError(
                    "UNMANAGED_CONTAINER_CONFLICT",
                    f"检测到同名外部容器 {cname} 缺少受管所有权标签，已拒绝覆盖或接管外部自建容器。",
                    int(HTTPStatus.CONFLICT),
                )

            # 4. Pull target image (shell=False, fixed argv)
            parser = DockerPullProgressParser()
            last_emit = [0.0]

            def _on_pull_chunk(stream_name: str, chunk: str) -> None:
                snap = parser.feed_text(chunk, stream=stream_name)
                if snap is None:
                    return
                now_mono = time.monotonic()
                if now_mono - last_emit[0] < 0.2:
                    return
                last_emit[0] = now_mono
                self._update_engine_operation_progress(
                    op_id,
                    stage=snap["stage"],
                    progress_mode=snap["progressMode"],
                    percent=snap["percent"],
                    detail=snap["detail"],
                )

            self._update_engine_operation_progress(
                op_id,
                stage="拉取受管引擎镜像",
                progress_mode="indeterminate",
                detail=f"目标镜像：{final_image}",
            )
            if self.cmd_runner is _default_sys_cmd_runner:
                p_rc, p_out, p_err = run_streaming_command(
                    [self.docker_bin, "pull", final_image],
                    600.0,
                    on_output_chunk=_on_pull_chunk,
                    missing_bin_code="DOCKER_BIN_MISSING",
                    missing_bin_message="未找到宿主机 Docker 客户端二进制或守护进程尚未就绪",
                    timeout_code="ENGINE_IMAGE_PULL_TIMEOUT",
                    timeout_message="拉取下载引擎镜像超时，请检查网络或配置镜像加速前缀后重试",
                )
            else:
                p_rc, p_out, p_err = self.cmd_runner([self.docker_bin, "pull", final_image], 600.0)
                if p_out:
                    parser.feed_text(p_out, stream="stdout")
                if p_err:
                    parser.feed_text(p_err, stream="stderr")
            final_snap = parser.flush() or parser.snapshot()
            if final_snap["progressMode"] == "determinate":
                self._update_engine_operation_progress(
                    op_id,
                    stage=final_snap["stage"],
                    progress_mode=final_snap["progressMode"],
                    percent=final_snap["percent"],
                    detail=final_snap["detail"],
                )
            if p_rc != 0:
                detail = (p_err or p_out or "").strip()[:220]
                raise SecurityBoundaryError(
                    "ENGINE_IMAGE_PULL_FAILED",
                    f"拉取镜像 {final_image} 失败{f': {detail}' if detail else ''}",
                    int(HTTPStatus.BAD_GATEWAY),
                )

            # 5. Replace prior owned container cleanly (preserving /downloads and /config)
            self._update_engine_operation_progress(
                op_id,
                stage="创建并启动受管容器",
                progress_mode="indeterminate",
                detail=f"正在启动受管容器 {cname}",
            )
            cfg_mode = int(spec.get("configDirMode", 0o755))
            cfg_dir = ensure_private_dir(self.engine_config_dir, mode=cfg_mode)
            run_argv = self._build_managed_run_argv(
                image_ref=final_image,
                host_data_root=host_data_root,
                config_dir=cfg_dir,
                owner_ids=owner_ids,
            )
            def inspect(ref: str) -> dict[str, Any]:
                seen = self._inspect_managed_container(ref)
                if not seen["exists"]:
                    error = seen.get("inspectError", "").lower()
                    if "no such object" not in error and "no such container" not in error:
                        raise SecurityBoundaryError("ENGINE_RECOVERY_REQUIRED", f"无法确认容器 {ref} 的状态，已停止部署。", 409)
                elif not seen.get("id") or not seen.get("name"):
                    raise SecurityBoundaryError("ENGINE_RECOVERY_REQUIRED", "Docker 未返回可核验的容器身份。", 409)
                return seen

            def docker(*args: str, timeout: float = 30) -> str:
                rc, stdout, err = self.cmd_runner([self.docker_bin, *args], timeout)
                if rc:
                    raise SecurityBoundaryError("ENGINE_DEPLOY_FAILED", f"Docker {args[0]} 失败: {err.strip()[:200]}", 502)
                return stdout.strip()

            # Names may be reused while pulling; mutate a previously verified ID only.
            current = inspect(cname)
            old_id = existing.get("id") or ""
            if (current["exists"] != existing["exists"] or old_id != current.get("id", "")
                    or (current["exists"] and not current["ownershipVerified"])):
                raise SecurityBoundaryError("UNMANAGED_CONTAINER_CONFLICT", "拉取期间同名容器已变化，请刷新后重试。", 409)
            def state_matches(seen: dict[str, Any], running: bool) -> bool:
                return (seen["running"] is running
                        and seen["status"] in (("running",) if running else ("created", "exited")))

            was_running = current["running"]
            if old_id and not state_matches(current, was_running):
                raise SecurityBoundaryError("ENGINE_STATE_CONFLICT",
                    "旧容器不处于正常运行或停止状态，未执行替换；请先确认容器状态。", 409)
            attempt = secrets.token_hex(12)
            backup_name = f"{cname}-previous-{attempt}" if old_id else ""
            attempt_label = "io.xiaomi.pluginhub.deploy-attempt"
            run_argv[2:2] = ["--label", f"{attempt_label}={attempt}"]
            prior_config_owner = None
            old_meta = (read_regular_file_bytes(self.managed_engine_meta_file)
                        if _path_present(self.managed_engine_meta_file) else None)
            metadata_attempted = False
            candidate_id = ""
            def candidate_matches(seen: dict[str, Any]) -> bool:
                return bool(seen.get("ownershipVerified") and seen.get("labels", {}).get(attempt_label) == attempt
                            and (not candidate_id or seen["id"] == candidate_id))

            def confirm_candidate() -> None:
                seen = inspect(cname)
                if not candidate_id or not candidate_matches(seen) or not state_matches(seen, True):
                    raise SecurityBoundaryError("ENGINE_DEPLOY_FAILED", "新容器身份或运行状态未通过确认。", 502)

            try:
                if was_running:
                    docker("stop", old_id)
                sync_fn = spec.get("syncConfigBeforeRun")
                if callable(sync_fn):
                    sync_fn(cfg_dir, self.state_dir, self.driver)
                if owner_ids is not None and hasattr(os, "geteuid") and os.geteuid() == 0:
                    if old_id:
                        st = cfg_dir.stat()
                        prior_config_owner = (st.st_uid, st.st_gid)
                    self._set_engine_config_owner(cfg_dir, owner_ids)
                if old_id:
                    docker("rename", old_id, backup_name)
                run_output = docker(*run_argv[1:], timeout=60)
                candidate_id = next((line for line in reversed(run_output.splitlines())
                                     if re.fullmatch(r"[0-9a-f]{12,64}", line)), "")
                confirm_candidate()
                self._update_engine_operation_progress(
                    op_id, stage="核验运行状态", progress_mode="indeterminate",
                    detail=f"正在写入元数据并核验 {cname} 状态",
                )
                metadata_attempted = True
                _atomic_write_json_0600_fsync(self.managed_engine_meta_file, {
                    "providerId": self.provider_id, "containerName": cname, "image": final_image,
                    "loopbackBind": spec["loopbackBind"], "configDir": str(cfg_dir),
                    "dataRoot": str(host_data_root), "deployedAtMs": int(self.wall_clock() * 1000),
                })
                status_payload = self.get_managed_engine_status()
                status_engine = status_payload["managedEngine"]
                if not (status_engine["metadataPresent"] and state_matches(status_engine, True) and status_engine["ownershipVerified"]):
                    raise SecurityBoundaryError("ENGINE_DEPLOY_FAILED", "新引擎最终状态未通过确认。", 502)
                confirm_candidate()
            except Exception:
                try:
                    if metadata_attempted:
                        if old_meta is None:
                            self.managed_engine_meta_file.unlink(missing_ok=True)
                        elif (not _path_present(self.managed_engine_meta_file)
                              or read_regular_file_bytes(self.managed_engine_meta_file) != old_meta):
                            atomic_write_private_bytes(self.managed_engine_meta_file, old_meta, mode=0o600)
                    candidate = inspect(candidate_id or cname)
                    if candidate_matches(candidate):
                        docker("rm", "-f", candidate["id"])
                    if old_id:
                        old = inspect(old_id)
                        if not old.get("ownershipVerified") or old["name"] not in (cname, backup_name):
                            raise RuntimeError("无法确认旧容器位置")
                        if old["name"] == backup_name:
                            docker("rename", old_id, cname)  # occupied names fail without replacing anything
                        if prior_config_owner is not None:
                            self._set_engine_config_owner(cfg_dir, prior_config_owner)
                        if was_running and not old["running"]:
                            docker("start", old_id)
                        restored = inspect(cname)
                        if restored.get("id") != old_id or not state_matches(restored, was_running):
                            raise RuntimeError("旧容器未恢复原运行状态")
                except Exception as recovery_exc:
                    hint = f"旧容器 ID {old_id}，预留名称 {backup_name}。" if old_id else ""
                    raise SecurityBoundaryError("ENGINE_RECOVERY_REQUIRED",
                        f"部署失败，无法确认已恢复。{hint}请查看受管容器状态。", 409) from recovery_exc
                raise

            engine_label = "qBittorrent" if self.provider_id == "qbittorrent" else "Motrix"
            self._update_engine_operation_progress(
                op_id,
                detail=f"受管 {engine_label} 引擎容器（{cname}）已部署并启动",
            )
            res = {
                "ok": True,
                "operationId": op_id,
                "operationStatus": "succeeded",
                "image": final_image,
                "engineStatus": status_payload,
            }
            if backup_name:
                rc, _, _ = self.cmd_runner([self.docker_bin, "rm", old_id], 30.0)
                if rc:
                    res["retainedPreviousContainer"] = backup_name
            if owns_op:
                self._finish_engine_operation_success(op_id, res)
            _dl_log(self.provider_id, logging.INFO, "engine_deploy_ok", image=final_image, container=cname, persist=True)
            return res
        except Exception as exc:
            _dl_log(
                self.provider_id,
                logging.ERROR,
                "engine_deploy_failed",
                image=final_image,
                container=cname,
                error_code=getattr(exc, "code", None),
                exc_type=type(exc).__name__,
                persist=True,
            )
            if owns_op and op_id is not None:
                self._finish_engine_operation_error(op_id, exc)
            raise
        finally:
            if not _lock_held:
                self._engine_mutation_lock.release()

    def start_engine_deploy_operation(
        self,
        *,
        image_ref: str = "",
        mirror_prefix: str = "",
        wait_timeout_sec: float | None = None,
    ) -> tuple[int, dict[str, Any]]:
        final_image = self._resolve_deploy_image(image_ref=image_ref, mirror_prefix=mirror_prefix)
        if not self._engine_mutation_lock.acquire(blocking=False):
            active_view = self._find_active_engine_operation()
            raise OperationConflictError(
                "ENGINE_OP_BUSY",
                "当前已有下载引擎部署或生命周期任务正在执行，请稍后再试",
                int(HTTPStatus.TOO_MANY_REQUESTS),
                active_operation=active_view,
            )
        return self._run_tracked_engine_operation(
            kind="engine_deploy",
            target=final_image,
            wait_timeout_sec=wait_timeout_sec,
            on_finally=self._engine_mutation_lock.release,
            runner_fn=lambda op_id: self.deploy_managed_engine(
                image_ref=final_image,
                _operation_id=op_id,
                _lock_held=True,
            ),
        )

    def managed_engine_action(self, *, action: str) -> dict[str, Any]:
        cleaned = (action or "").strip().lower()
        if cleaned not in ("start", "stop"):
            raise SecurityBoundaryError(
                "INVALID_ENGINE_ACTION",
                "仅支持 start 或 stop 操作",
                int(HTTPStatus.BAD_REQUEST),
            )
        spec = self._engine_spec()
        cname = str(spec["containerName"])
        acquired = self._engine_mutation_lock.acquire(blocking=False)
        if not acquired:
            raise OperationConflictError(
                "ENGINE_OP_BUSY",
                "当前已有下载引擎操作正在执行，请稍后再试",
                int(HTTPStatus.TOO_MANY_REQUESTS),
                active_operation=self._find_active_engine_operation(),
            )
        try:
            existing = self._inspect_managed_container()
            if not existing["exists"]:
                raise SecurityBoundaryError(
                    "ENGINE_NOT_INSTALLED",
                    "当前尚未部署受管下载引擎容器",
                    int(HTTPStatus.CONFLICT),
                )
            if not existing["ownershipVerified"]:
                raise SecurityBoundaryError(
                    "CONTAINER_NOT_MANAGED",
                    f"容器 {cname} 缺少受管所有权标签，已拒绝执行 {cleaned} 以防误操作外部自建容器",
                    int(HTTPStatus.FORBIDDEN),
                )
            rc, _, err = self.cmd_runner([self.docker_bin, cleaned, cname], 30.0)
            if rc != 0:
                _dl_log(self.provider_id, logging.ERROR, "engine_action_failed", action=cleaned, container=cname, rc=rc, persist=True)
                raise SecurityBoundaryError(
                    "ENGINE_ACTION_FAILED",
                    f"执行容器 {cleaned} 失败: {(err or '').strip()[:200]}",
                    int(HTTPStatus.INTERNAL_SERVER_ERROR),
                )
            _dl_log(self.provider_id, logging.INFO, "engine_action_ok", action=cleaned, container=cname, persist=True)
            return {
                "ok": True,
                "action": cleaned,
                "engineStatus": self.get_managed_engine_status(),
            }
        finally:
            self._engine_mutation_lock.release()

    def uninstall_managed_engine(self) -> dict[str, Any]:
        spec = self._engine_spec()
        cname = str(spec["containerName"])
        acquired = self._engine_mutation_lock.acquire(blocking=False)
        if not acquired:
            raise OperationConflictError(
                "ENGINE_OP_BUSY",
                "当前已有下载引擎操作正在执行，请稍后再试",
                int(HTTPStatus.TOO_MANY_REQUESTS),
                active_operation=self._find_active_engine_operation(),
            )
        try:
            existing = self._inspect_managed_container()
            has_meta = self.managed_engine_meta_file.is_file() and not self.managed_engine_meta_file.is_symlink()
            if existing["exists"] and not existing["ownershipVerified"]:
                raise SecurityBoundaryError(
                    "CONTAINER_NOT_MANAGED",
                    f"检测到外部同名容器 {cname} 缺少受管所有权标签，已拒绝卸载以防误删用户自建容器",
                    int(HTTPStatus.FORBIDDEN),
                )
            if not existing["exists"] and not has_meta:
                raise SecurityBoundaryError(
                    "ENGINE_NOT_INSTALLED",
                    "当前未安装由本插件受管的下载引擎容器",
                    int(HTTPStatus.CONFLICT),
                )
            if existing["exists"]:
                rc, _, err = self.cmd_runner([self.docker_bin, "rm", "-f", cname], 30.0)
                if rc != 0:
                    _dl_log(self.provider_id, logging.ERROR, "engine_uninstall_failed", container=cname, rc=rc, persist=True)
                    raise SecurityBoundaryError(
                        "ENGINE_UNINSTALL_FAILED",
                        f"卸载受管容器失败: {(err or '').strip()[:200]}",
                        int(HTTPStatus.INTERNAL_SERVER_ERROR),
                    )
            if has_meta:
                self.managed_engine_meta_file.unlink(missing_ok=True)
            _dl_log(self.provider_id, logging.INFO, "engine_uninstall_ok", container=cname, persist=True)
            return {
                "ok": True,
                "removed": True,
                "preservedDataRoot": self.sandbox.default_logical_root,
                "preservedConfigDir": str(self.engine_config_dir),
                "engineStatus": self.get_managed_engine_status(),
            }
        finally:
            self._engine_mutation_lock.release()

    def set_bridge_nat_enabled(self, *, enabled: bool, confirm_nat_mutation: bool) -> dict[str, Any]:
        if not isinstance(enabled, bool):
            raise SecurityBoundaryError(
                "INVALID_BOOLEAN",
                "字段 enabled 必须为布尔值",
                int(HTTPStatus.BAD_REQUEST),
            )
        if confirm_nat_mutation is not True:
            raise SecurityBoundaryError(
                "NAT_CONFIRMATION_REQUIRED",
                "修改宿主机 docker0 出网 NAT 规则必须经过机主显式二次确认（confirmNatMutation=true）",
                int(HTTPStatus.BAD_REQUEST),
            )
        acquired = self._engine_mutation_lock.acquire(blocking=False)
        if not acquired:
            raise OperationConflictError(
                "ENGINE_OP_BUSY",
                "当前已有引擎或网络配置任务正在执行，请稍后再试",
                int(HTTPStatus.TOO_MANY_REQUESTS),
                active_operation=self._find_active_engine_operation(),
            )
        try:
            persisted = self._read_nat_persisted_state() or {}
            previous = persisted.get("docker0Cidr") if persisted.get("enabled") else None
            cidr = self._detect_docker0_cidr() if enabled or not previous else previous
            if enabled and previous and cidr and previous != cidr:
                raise SecurityBoundaryError("BRIDGE_CIDR_CHANGED", "docker0 网段已更改，请先撤销旧规则再启用。", 409)
            if not cidr:
                raise SecurityBoundaryError(
                    "BRIDGE_CIDR_UNAVAILABLE",
                    "未能探测到合法的 RFC1918 docker0 网段，已中止 NAT 规则变更",
                    int(HTTPStatus.CONFLICT),
                )
            validated_cidr = validate_rfc1918_bridge_cidr(cidr)
            rule_spec = ["-s", validated_cidr, "!", "-o", "docker0", "-j", "MASQUERADE"]
            if enabled:
                chk_rc, _, _ = self.cmd_runner(
                    [self.iptables_bin, "-t", "nat", "-C", "POSTROUTING", *rule_spec],
                    10.0,
                )
                if chk_rc not in (0, 1):
                    raise SecurityBoundaryError("BRIDGE_NAT_CHECK_FAILED", "无法确认 docker0 NAT 规则状态", 503)
                if chk_rc == 1:
                    add_rc, _, add_err = self.cmd_runner(
                        [self.iptables_bin, "-t", "nat", "-A", "POSTROUTING", *rule_spec],
                        10.0,
                    )
                    if add_rc != 0:
                        raise SecurityBoundaryError(
                            "BRIDGE_NAT_APPLY_FAILED",
                            f"写入 docker0 POSTROUTING MASQUERADE 规则失败: {(add_err or '').strip()[:200]}",
                            int(HTTPStatus.INTERNAL_SERVER_ERROR),
                        )
            else:
                for _ in range(8):
                    chk_rc, _, _ = self.cmd_runner(
                        [self.iptables_bin, "-t", "nat", "-C", "POSTROUTING", *rule_spec],
                        10.0,
                    )
                    if chk_rc == 1:
                        break
                    if chk_rc != 0:
                        raise SecurityBoundaryError("BRIDGE_NAT_CHECK_FAILED", "无法确认 docker0 NAT 规则状态", 503)
                    del_rc, _, del_err = self.cmd_runner(
                        [self.iptables_bin, "-t", "nat", "-D", "POSTROUTING", *rule_spec],
                        10.0,
                    )
                    if del_rc != 0:
                        raise SecurityBoundaryError(
                            "BRIDGE_NAT_REVOKE_FAILED",
                            f"撤销 docker0 POSTROUTING MASQUERADE 规则失败: {(del_err or '').strip()[:200]}",
                            int(HTTPStatus.INTERNAL_SERVER_ERROR),
                        )
                else:
                    chk_rc, _, _ = self.cmd_runner(
                        [self.iptables_bin, "-t", "nat", "-C", "POSTROUTING", *rule_spec], 10.0)
                    if chk_rc != 1:
                        raise SecurityBoundaryError("BRIDGE_NAT_REVOKE_FAILED", "未能确认 docker0 NAT 规则已全部撤销", 409)
            try:
                _atomic_write_json_0600_fsync(
                    self.nat_state_file,
                    {
                        "enabled": bool(enabled),
                        "docker0Cidr": validated_cidr,
                        "updatedBy": self.provider_id,
                        "updatedAtMs": int(self.wall_clock() * 1000),
                    },
                )
            except OSError as exc:
                raise SecurityBoundaryError("BRIDGE_NAT_STATE_SAVE_FAILED",
                    "本机 NAT 规则已变更，但状态记录写入失败。请检查存储，并刷新查看实际规则。", 503) from exc
            _dl_log(self.provider_id, logging.INFO, "bridge_nat_updated", enabled=bool(enabled), persist=True)
            return {
                "ok": True,
                "enabled": bool(enabled),
                "docker0Cidr": validated_cidr,
                "bridgeNat": self.probe_bridge_nat_preflight(),
            }
        finally:
            self._engine_mutation_lock.release()

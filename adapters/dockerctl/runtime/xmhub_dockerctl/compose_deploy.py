"""Docker Compose stack validation, volume ownership checks, and deployment."""

from __future__ import annotations

import logging
import secrets
from contextlib import nullcontext
from hub.security import atomic_write_private_bytes, ensure_private_dir
from .compose_parser import _unescape_compose_dollars
from .compose_paths import _assert_not_protected_host_path

import json
import os
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hub.operations import OperationConflictError
from hub.security import SecurityBoundaryError

from .cli_errors import (
    HOST_PRIVILEGE_BOUNDARY_WARNING,
    STACK_NAME_RE,
    HostPrivilegeConfirmationRequired,
    _dk_log,
    classify_docker_cli_error,
)
from .compose_audit import audit_and_rewrite_compose_yaml
from .compose_parser import (
    read_compose_env_file,
    serialize_compose_env,
    validate_compose_env_map,
)

if TYPE_CHECKING:
    from .backend import DockerCtlBackend


class DockerComposeDeployService:
    """Audit and deploy Docker Compose stacks."""

    def __init__(self, backend: DockerCtlBackend) -> None:
        self._backend = backend

    def _volume_cfg_declares_host_privilege(self, v_cfg: dict[str, Any]) -> bool:
        drv = str(v_cfg.get("driver") or "").strip().lower()
        if drv and drv != "local":
            return True
        drv_opts = v_cfg.get("driver_opts")
        if not isinstance(drv_opts, dict) or not drv_opts:
            return False
        if set(drv_opts.keys()) - {"type", "o", "device"}:
            return True
        opt_type = drv_opts.get("type")
        if opt_type is not None and (not isinstance(opt_type, str) or opt_type.strip().lower() != "none"):
            return True
        opt_o = drv_opts.get("o")
        if opt_o is not None:
            if not isinstance(opt_o, str) or not opt_o.strip():
                return True
            toks = [tok.strip().lower() for tok in opt_o.split(",") if tok.strip()]
            if not toks or "bind" not in toks or any(tok not in ("bind", "ro", "rw") for tok in toks):
                return True
        raw_dev = drv_opts.get("device")
        if not isinstance(raw_dev, str) or not raw_dev.strip():
            return True
        try:
            # The auditor already rewrote an ordinary device to its physical data-pool path.
            device = Path(_unescape_compose_dollars(raw_dev))
            relative = device.relative_to(self._backend.sandbox.data_root)
            self._backend.sandbox.normalize_logical_and_host_path(
                (Path(self._backend.sandbox.default_logical_root) / relative).as_posix()
            )
        except (ValueError, SecurityBoundaryError):
            return True
        return False

    def _verify_compose_volume_ownership(
        self,
        stack_name: str,
        safe_doc: dict[str, Any],
        *,
        allow_host_privilege: bool = False,
    ) -> None:
        top_vols = safe_doc.get("volumes")
        if not isinstance(top_vols, dict) or not top_vols:
            return
        for _alias, v_cfg in top_vols.items():
            if not isinstance(v_cfg, dict):
                continue
            is_external = bool(v_cfg.get("external"))
            expected_managed_name = f"xmhub_{stack_name}_{_alias}"
            vol_name = str(v_cfg.get("name") or (_alias if is_external else "")).strip()
            if not vol_name:
                continue
            is_external_or_custom = is_external or (vol_name != expected_managed_name)
            rc, out, err = self._backend.cmd_runner(
                [self._backend.docker_bin, "volume", "inspect", "--format", "{{json .}}", vol_name],
                15.0,
            )
            if rc != 0:
                diag = f"{err}\n{out}".lower()
                if "no such volume" in diag or "not found" in diag:
                    continue
                raise classify_docker_cli_error(err or out, "VOLUME_INSPECT_FAILED")
            try:
                parsed = json.loads(out.strip())
                vol_info = parsed[0] if isinstance(parsed, list) and parsed else parsed
            except (json.JSONDecodeError, IndexError, TypeError) as exc:
                raise SecurityBoundaryError(
                    "UNOWNED_DOCKER_VOLUME",
                    f"无法核实已有 Docker 卷 ({vol_name}) 的归属元数据，已拒绝挂载",
                ) from exc
            if not isinstance(vol_info, dict):
                raise SecurityBoundaryError(
                    "UNOWNED_DOCKER_VOLUME",
                    f"Docker 卷 ({vol_name}) 元数据异常，已拒绝挂载",
                )
            opts = vol_info.get("Options") if isinstance(vol_info.get("Options"), dict) else {}
            if allow_host_privilege and is_external_or_custom:
                if opts and isinstance(opts.get("device"), str) and opts["device"].strip():
                    _assert_not_protected_host_path(
                        opts["device"],
                        self._backend.sandbox,
                        allow_host_privilege=True,
                    )
                continue
            labels = vol_info.get("Labels") if isinstance(vol_info.get("Labels"), dict) else {}
            if (
                labels.get("io.xiaomi.pluginhub.managed") != "true"
                or labels.get("io.xiaomi.pluginhub.stack") != stack_name
                or labels.get("io.xiaomi.pluginhub.owner") != self._backend.sandbox.owner_id
            ):
                raise SecurityBoundaryError(
                    "UNOWNED_DOCKER_VOLUME",
                    f"Docker 命名卷 {vol_name} 已存在但不归属当前编排栈 ({stack_name})，拒绝跨项目挂载",
                )
            if allow_host_privilege and self._volume_cfg_declares_host_privilege(v_cfg):
                if opts and isinstance(opts.get("device"), str) and opts["device"].strip():
                    _assert_not_protected_host_path(
                        opts["device"],
                        self._backend.sandbox,
                        allow_host_privilege=True,
                    )
                continue
            if vol_info.get("Driver", "local") != "local" or set(opts) - {"type", "o", "device"}:
                raise SecurityBoundaryError(
                    "SYSTEM_MOUNT_DENIED",
                    f"已有命名卷 {vol_name} 的驱动或挂载选项超出普通模式范围",
                )
            if opts:
                opt_type = opts.get("type")
                if opt_type is not None and (
                    not isinstance(opt_type, str) or opt_type.strip().lower() != "none"
                ):
                    raise SecurityBoundaryError(
                        "SYSTEM_MOUNT_DENIED",
                        f"已有命名卷 {vol_name} 的 driver_opts.type 不符合安全基线",
                    )
                opt_o = opts.get("o")
                if opt_o is not None:
                    if not isinstance(opt_o, str) or not opt_o.strip():
                        raise SecurityBoundaryError(
                            "SYSTEM_MOUNT_DENIED",
                            f"已有命名卷 {vol_name} 的 driver_opts.o 参数非法",
                        )
                    o_tokens = [tok.strip().lower() for tok in opt_o.split(",") if tok.strip()]
                    if not o_tokens or "bind" not in o_tokens or any(
                        tok not in ("bind", "ro", "rw") for tok in o_tokens
                    ):
                        raise SecurityBoundaryError(
                            "SYSTEM_MOUNT_DENIED",
                            f"已有命名卷 {vol_name} 包含高危挂载选项",
                        )
                if "device" in opts:
                    dev_raw = opts.get("device")
                    if (
                        not isinstance(dev_raw, str)
                        or not dev_raw.strip()
                        or any(ord(c) < 32 or ord(c) == 127 for c in dev_raw)
                    ):
                        raise SecurityBoundaryError(
                            "SYSTEM_MOUNT_DENIED",
                            f"已有命名卷 {vol_name} 的 device 路径无效",
                        )
                    dev_str = dev_raw
                    _assert_not_protected_host_path(
                        dev_str,
                        self._backend.sandbox,
                        allow_host_privilege=False,
                    )
                    try:
                        dev_check_input = dev_str
                        if not dev_str.startswith("/nas/pool0/"):
                            if "\x00" in dev_str or "\\" in dev_str or not dev_str.startswith("/"):
                                raise SecurityBoundaryError("SYSTEM_MOUNT_DENIED", "路径格式非法")
                            raw_parts = [seg for seg in dev_str.split("/") if seg != ""]
                            if any(seg in (".", "..") for seg in raw_parts):
                                raise SecurityBoundaryError("SYSTEM_MOUNT_DENIED", "禁止包含路径穿越段")
                            cand_path = Path("/" + "/".join(raw_parts))
                            rel_host: Path | None = None
                            for root_cand in (
                                self._backend.sandbox.data_root,
                                self._backend.sandbox._raw_pool_mount / self._backend.sandbox.owner_id / "data",
                            ):
                                try:
                                    rel_host = cand_path.relative_to(root_cand)
                                    break
                                except ValueError:
                                    continue
                            if rel_host is not None:
                                rel_posix = rel_host.as_posix()
                                dev_check_input = (
                                    self._backend.sandbox.default_logical_root
                                    if rel_posix == "."
                                    else f"{self._backend.sandbox.default_logical_root}/{rel_posix}"
                                )
                        self._backend.sandbox.normalize_logical_and_host_path(dev_check_input)
                    except SecurityBoundaryError as exc:
                        raise SecurityBoundaryError(
                            "SYSTEM_MOUNT_DENIED",
                            f"已有命名卷 {vol_name} 的底层挂载路径越出当前机主数据池",
                        ) from exc
                elif opt_type is not None or opt_o is not None:
                    raise SecurityBoundaryError(
                        "SYSTEM_MOUNT_DENIED",
                        f"已有命名卷 {vol_name} 缺少安全的 device 数据池约束",
                    )

    @staticmethod
    def _validate_stack_name(stack_name: str) -> str:
        cleaned_stack = (stack_name or "").strip().lower()
        if not STACK_NAME_RE.fullmatch(cleaned_stack):
            raise SecurityBoundaryError(
                "INVALID_STACK_NAME",
                "Compose 编排栈名称仅允许小写字母、数字、连字符和下划线（2~64 字符）",
                int(HTTPStatus.BAD_REQUEST),
            )
        return cleaned_stack

    def _load_existing_stack_env(self, stack_name: str) -> dict[str, str]:
        stack_path = self._backend.compose_dir / stack_name
        if not stack_path.is_dir() or stack_path.is_symlink():
            return {}
        return read_compose_env_file(stack_path / ".env")

    def _require_compose_engine(self) -> tuple[dict[str, Any], list[str], bool]:
        self._backend._invalidate_compose_probe_cache()
        engine_payload, compose_cmd_prefix, native_probe_err = self._backend._compose_engine_service._probe_compose_engine()
        if compose_cmd_prefix is None:
            if engine_payload.get("managedInstalled") and not engine_payload.get("managedTrusted", True):
                raise SecurityBoundaryError(
                    "COMPOSE_ENGINE_UNTRUSTED",
                    str(
                        engine_payload.get("managedUntrustedReason")
                        or "当前受管 Compose 二进制未通过可信摘要校验，已禁止执行编排操作"
                    ),
                    int(HTTPStatus.FORBIDDEN),
                )
            classified = classify_docker_cli_error(native_probe_err, "__UNCLASSIFIED__")
            if classified.code != "__UNCLASSIFIED__":
                raise classified
            raise SecurityBoundaryError(
                "COMPOSE_ENGINE_MISSING",
                "当前设备未检测到可用的 Docker Compose 引擎，请先在「Compose 编排」页安装受管 Compose 引擎后再操作。",
                int(HTTPStatus.CONFLICT),
            )
        return engine_payload, compose_cmd_prefix, engine_payload["source"] == "managed_binary"

    @staticmethod
    def _build_compose_confirm_error(
        *,
        stack_name: str,
        findings: list[dict[str, Any]],
        action_kind: str = "compose_up",
    ) -> HostPrivilegeConfirmationRequired:
        return HostPrivilegeConfirmationRequired(
            f"Compose 编排栈 {stack_name} 使用了超出普通模式边界的宿主级能力，请核对风险清单并明确确认后再继续",
            findings=findings,
            warning=HOST_PRIVILEGE_BOUNDARY_WARNING,
            action_kind=action_kind,
            extra={"stackName": stack_name},
        )

    def _audit_compose_for_deploy(
        self,
        *,
        stack_name: str,
        yaml_text: str,
        confirm_host_privilege: bool,
        env_vars: dict[str, str] | None = None,
        action_kind: str = "compose_up",
    ) -> tuple[str, list[str], list[dict[str, Any]], bool]:
        allow_priv = self._backend.is_host_privilege_enabled()
        pending_host_dirs: list[str] = []
        findings: list[dict[str, Any]] = []
        resolved_env = {} if env_vars is None else dict(env_vars)
        try:
            safe_yaml = audit_and_rewrite_compose_yaml(
                yaml_text,
                self._backend.sandbox,
                stack_name=stack_name,
                create_host_dirs=False,
                out_pending_dirs=pending_host_dirs,
                allow_host_privilege=allow_priv,
                out_host_privilege_findings=findings,
                targets_include_protected_container=self._backend._container_service._targets_include_protected_container,
                env_vars=resolved_env,
            )
        except SecurityBoundaryError as exc:
            _dk_log(logging.WARNING, "compose_audit_rejected", stack=stack_name, error_code=exc.code)
            raise
        if findings and not confirm_host_privilege:
            _dk_log(logging.WARNING, "compose_audit_rejected", stack=stack_name, error_code="HOST_PRIVILEGE_CONFIRM_REQUIRED")
            raise self._build_compose_confirm_error(
                stack_name=stack_name,
                findings=findings,
                action_kind=action_kind,
            )
        return safe_yaml, pending_host_dirs, findings, allow_priv

    def deploy_compose_stack(
        self,
        *,
        stack_name: str,
        yaml_text: str,
        env_vars: Any = None,
        confirm_host_privilege: bool = False,
        _operation_id: str | None = None,
        _semaphore_held: bool = False,
        _preaudited: tuple[str, list[str], list[dict[str, Any]], bool] | None = None,
    ) -> dict[str, Any]:
        cleaned_stack = self._validate_stack_name(stack_name)
        existing_env = self._load_existing_stack_env(cleaned_stack)
        resolved_env = validate_compose_env_map(env_vars, existing_env=existing_env)

        pre_safe: str | None = None
        pre_pending: list[str] = []
        pre_findings: list[dict[str, Any]] = []
        pre_allow_priv: bool | None = None
        if _preaudited is not None:
            pre_safe, raw_pending, raw_findings, pre_allow_priv = _preaudited
            pre_pending = list(raw_pending)
            pre_findings = list(raw_findings)
        else:
            pre_safe, pre_pending, pre_findings, pre_allow_priv = self._audit_compose_for_deploy(
                stack_name=cleaned_stack,
                yaml_text=yaml_text,
                confirm_host_privilege=confirm_host_privilege,
                env_vars=resolved_env,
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
                    op_id, _ = self._backend._operation_service._create_operation(kind="compose_up", target=cleaned_stack)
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
                if (
                    pre_safe is not None
                    and live_host_priv == pre_allow_priv
                    and not pre_findings
                ):
                    safe_yaml = pre_safe
                    pending_host_dirs = list(pre_pending)
                    host_priv_findings: list[dict[str, Any]] = []
                else:
                    safe_yaml, pending_host_dirs, host_priv_findings, live_host_priv = (
                        self._audit_compose_for_deploy(
                            stack_name=cleaned_stack,
                            yaml_text=yaml_text,
                            confirm_host_privilege=confirm_host_privilege,
                            env_vars=resolved_env,
                        )
                    )

                self._verify_compose_volume_ownership(
                    cleaned_stack,
                    json.loads(safe_yaml),
                    allow_host_privilege=live_host_priv,
                )

                created_bind_dirs: list[Path] = []
                stack_path = self._backend.compose_dir / cleaned_stack
                stack_existed_before = stack_path.exists() or stack_path.is_symlink()
                stack_dir: Path | None = None
                compose_file = stack_path / "compose.yaml"
                source_file = stack_path / "compose.source.yaml"
                env_file = stack_path / ".env"
                candidate_file = stack_path / "compose.candidate.yaml"
                source_candidate_file = stack_path / "compose.source.candidate.yaml"
                env_candidate_file = stack_path / ".env.candidate"
                uncommitted_marker = stack_path / ".uncommitted"
                attempt_file: Path | None = None
                source_attempt_file: Path | None = None
                env_attempt_file: Path | None = None
                had_prior_candidate = False
                had_prior_uncommitted = False
                is_committed_prior = False
                compose_up_succeeded = False

                def _rollback_compose() -> None:
                    if stack_dir is not None:
                        for af in (attempt_file, source_attempt_file, env_attempt_file):
                            if af is not None and not af.is_symlink():
                                af.unlink(missing_ok=True)
                        if not had_prior_candidate:
                            for cf in (candidate_file, source_candidate_file, env_candidate_file):
                                if not cf.is_symlink():
                                    cf.unlink(missing_ok=True)
                        if not is_committed_prior:
                            for committed_f in (compose_file, source_file, env_file):
                                if not committed_f.is_symlink():
                                    committed_f.unlink(missing_ok=True)
                            if not had_prior_uncommitted and not uncommitted_marker.is_symlink():
                                uncommitted_marker.unlink(missing_ok=True)
                            if not stack_existed_before or not any(stack_dir.iterdir()):
                                try:
                                    stack_dir.rmdir()
                                except OSError:
                                    pass
                    for created_dir in reversed(created_bind_dirs):
                        try:
                            created_dir.rmdir()
                        except OSError:
                            pass

                try:
                    self._backend._operation_service._update_operation_progress(
                        op_id,
                        stage="准备编排目录与候选配置",
                        progress_mode="indeterminate",
                        detail=f"写入 {cleaned_stack} 候选编排配置",
                    )
                    with self._backend._get_stack_meta_lock(cleaned_stack):
                        for logical_dir in pending_host_dirs:
                            _, host_target = self._backend.sandbox.normalize_logical_and_host_path(logical_dir)
                            rel_segs = host_target.relative_to(self._backend.sandbox.data_root).parts
                            probe = self._backend.sandbox.data_root
                            for seg in rel_segs:
                                probe = probe / seg
                                if not probe.exists() and not probe.is_symlink() and probe not in created_bind_dirs:
                                    created_bind_dirs.append(probe)
                            self._backend.sandbox.ensure_host_dir(logical_dir, validate_new_segments=False)

                        stack_dir = ensure_private_dir(stack_path, mode=0o700)
                        compose_file = stack_dir / "compose.yaml"
                        source_file = stack_dir / "compose.source.yaml"
                        env_file = stack_dir / ".env"
                        candidate_file = stack_dir / "compose.candidate.yaml"
                        source_candidate_file = stack_dir / "compose.source.candidate.yaml"
                        env_candidate_file = stack_dir / ".env.candidate"
                        uncommitted_marker = stack_dir / ".uncommitted"
                        if any(
                            p.is_symlink()
                            for p in (
                                compose_file,
                                source_file,
                                env_file,
                                candidate_file,
                                source_candidate_file,
                                env_candidate_file,
                                uncommitted_marker,
                            )
                        ):
                            raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "编排栈目录包含非法符号链接")
                        had_prior_candidate = candidate_file.exists()
                        had_prior_uncommitted = uncommitted_marker.exists()
                        is_committed_prior = compose_file.is_file() and not had_prior_uncommitted
                        if not is_committed_prior and not had_prior_uncommitted:
                            atomic_write_private_bytes(uncommitted_marker, b"pending\n", mode=0o600)

                        if had_prior_candidate:
                            token = secrets.token_hex(6)
                            attempt_file = stack_dir / f".compose.attempt.{token}.yaml"
                            source_attempt_file = stack_dir / f".compose.source.attempt.{token}.yaml"
                            env_attempt_file = stack_dir / f".env.attempt.{token}"
                            if any(p.is_symlink() for p in (attempt_file, source_attempt_file, env_attempt_file)):
                                raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "编排栈目录包含非法符号链接")
                        else:
                            attempt_file = candidate_file
                            source_attempt_file = source_candidate_file
                            env_attempt_file = env_candidate_file

                        atomic_write_private_bytes(attempt_file, safe_yaml.encode("utf-8"), mode=0o600)
                        atomic_write_private_bytes(
                            source_attempt_file,
                            (yaml_text if yaml_text.endswith("\n") else yaml_text + "\n").encode("utf-8"),
                            mode=0o600,
                        )
                        if resolved_env:
                            atomic_write_private_bytes(
                                env_attempt_file,
                                serialize_compose_env(resolved_env),
                                mode=0o600,
                            )
                        else:
                            if not env_attempt_file.is_symlink():
                                env_attempt_file.unlink(missing_ok=True)
                            env_attempt_file = None

                    _, compose_cmd_prefix, managed_engine = self._require_compose_engine()
                    with self._backend._compose_engine_lock if managed_engine else nullcontext():
                        if managed_engine:
                            trusted, _, reason, _, _ = self._backend._compose_engine_service._verify_managed_compose_binary()
                            if not trusted:
                                raise SecurityBoundaryError("COMPOSE_ENGINE_UNTRUSTED", reason, int(HTTPStatus.FORBIDDEN))
                        if live_host_priv and not self._backend.is_host_privilege_enabled():
                            if host_priv_findings:
                                raise SecurityBoundaryError(
                                    "HOST_PRIVILEGE_REQUIRED", "部署前宿主级权限已撤销", 403,
                                )
                            audit_and_rewrite_compose_yaml(
                                yaml_text,
                                self._backend.sandbox,
                                stack_name=cleaned_stack,
                                create_host_dirs=False,
                                allow_host_privilege=False,
                                targets_include_protected_container=self._backend._container_service._targets_include_protected_container,
                                env_vars=resolved_env,
                            )
                            self._verify_compose_volume_ownership(cleaned_stack, json.loads(safe_yaml))
                        self._backend._operation_service._update_operation_progress(
                            op_id,
                            stage="启动编排容器",
                            progress_mode="indeterminate",
                            detail=f"正在执行 {cleaned_stack} compose up -d",
                        )
                        rc, _, err = self._backend.cmd_runner(
                            [*compose_cmd_prefix, "-f", str(attempt_file), "-p", cleaned_stack, "up", "-d"],
                            180.0,
                        )
                    if rc != 0:
                        raise classify_docker_cli_error(err, "COMPOSE_DEPLOY_FAILED")
                    self._backend._operation_service._update_operation_progress(
                        op_id,
                        stage="提交正式配置",
                        progress_mode="indeterminate",
                        detail=f"正在提交 {cleaned_stack} 正式配置",
                    )
                    with self._backend._get_stack_meta_lock(cleaned_stack):
                        compose_up_succeeded = True
                        try:
                            os.replace(attempt_file, compose_file)
                            if source_attempt_file is not None and source_attempt_file.is_file():
                                os.replace(source_attempt_file, source_file)
                            if env_attempt_file is not None and env_attempt_file.is_file():
                                os.replace(env_attempt_file, env_file)
                            elif not resolved_env and not env_file.is_symlink():
                                env_file.unlink(missing_ok=True)
                            if os.name == "nt":
                                for f_perm in (compose_file, source_file, env_file):
                                    if f_perm.is_file():
                                        try:
                                            os.chmod(f_perm, 0o600)
                                        except OSError:
                                            pass
                            if attempt_file != candidate_file:
                                for cf in (candidate_file, source_candidate_file, env_candidate_file):
                                    if not cf.is_symlink():
                                        cf.unlink(missing_ok=True)
                            if not uncommitted_marker.is_symlink():
                                uncommitted_marker.unlink(missing_ok=True)
                            for pattern in (".compose.attempt.*.yaml", ".compose.source.attempt.*.yaml", ".env.attempt.*"):
                                for stale in stack_dir.glob(pattern):
                                    if not stale.is_symlink():
                                        stale.unlink(missing_ok=True)
                        except OSError as exc:
                            if attempt_file != candidate_file and attempt_file.is_file() and not candidate_file.is_symlink():
                                try:
                                    os.replace(attempt_file, candidate_file)
                                except OSError:
                                    pass
                            if (
                                source_attempt_file is not None
                                and source_attempt_file != source_candidate_file
                                and source_attempt_file.is_file()
                                and not source_candidate_file.is_symlink()
                            ):
                                try:
                                    os.replace(source_attempt_file, source_candidate_file)
                                except OSError:
                                    pass
                            if (
                                env_attempt_file is not None
                                and env_attempt_file != env_candidate_file
                                and env_attempt_file.is_file()
                                and not env_candidate_file.is_symlink()
                            ):
                                try:
                                    os.replace(env_attempt_file, env_candidate_file)
                                except OSError:
                                    pass
                            raise SecurityBoundaryError(
                                "COMPOSE_COMMIT_FAILED",
                                "Compose 已在 Docker 引擎启动，但本地提交正式配置失败（已保留候选配置以便核对或重试）",
                                int(HTTPStatus.INTERNAL_SERVER_ERROR),
                            ) from exc
                except Exception:
                    if not compose_up_succeeded:
                        try:
                            with self._backend._get_stack_meta_lock(cleaned_stack):
                                _rollback_compose()
                        except (OSError, SecurityBoundaryError):
                            pass
                    raise
                self._backend._operation_service._update_operation_progress(
                    op_id,
                    detail=f"Compose 编排栈 {cleaned_stack} 已部署并提交正式配置",
                )
                res = {
                    "ok": True,
                    "stackName": cleaned_stack,
                    "composeStacks": self._backend.list_compose_stacks(),
                    "operationId": op_id,
                    "operationStatus": "succeeded",
                }
                if owns_op:
                    self._backend._operation_service._finish_operation_success(op_id, res)
                _dk_log(
                    logging.INFO,
                    "compose_deploy_ok",
                    stack=cleaned_stack,
                    host_privilege=bool(host_priv_findings),
                    persist=True,
                )
                return res
            except Exception as exc:
                _dk_log(
                    logging.ERROR,
                    "compose_deploy_failed",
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

    def start_compose_deploy_operation(
        self,
        *,
        stack_name: str,
        yaml_text: str,
        env_vars: Any = None,
        confirm_host_privilege: bool = False,
        wait_timeout_sec: float | None = None,
    ) -> tuple[int, dict[str, Any]]:
        cleaned_stack = self._validate_stack_name(stack_name)
        existing_env = self._load_existing_stack_env(cleaned_stack)
        resolved_env = validate_compose_env_map(env_vars, existing_env=existing_env)
        safe_yaml, pending_host_dirs, findings, allow_priv = self._audit_compose_for_deploy(
            stack_name=cleaned_stack,
            yaml_text=yaml_text,
            confirm_host_privilege=confirm_host_privilege,
            env_vars=resolved_env,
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
            kind="compose_up",
            target=cleaned_stack,
            wait_timeout_sec=wait_timeout_sec,
            release_slot=self._backend._pull_semaphore.release,
            runner_fn=lambda op_id: self.deploy_compose_stack(
                stack_name=cleaned_stack,
                yaml_text=yaml_text,
                env_vars=resolved_env,
                confirm_host_privilege=confirm_host_privilege,
                _operation_id=op_id,
                _semaphore_held=True,
                _preaudited=(safe_yaml, pending_host_dirs, findings, allow_priv),
            ),
        )

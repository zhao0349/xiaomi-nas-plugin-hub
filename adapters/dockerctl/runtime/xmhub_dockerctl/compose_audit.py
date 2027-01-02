"""Compose document security auditor and canonical YAML rewriter."""

from __future__ import annotations

import re
from collections.abc import Callable
from .cli_errors import CONTAINER_ID_OR_NAME_RE, IMAGE_REF_RE, STACK_NAME_RE, VALID_RESTART_POLICIES

import json
from http import HTTPStatus
from typing import Any

from hub.security import DataPoolSandbox, SecurityBoundaryError

from .cli_errors import (
    ALLOWED_CAPS,
    CAP_IDENTIFIER_RE,
    DANGEROUS_CAPS,
    NAMED_VOLUME_RE,
    is_protected_container_name,
)
from .compose_parser import (
    _escape_compose_dollars,
    _parse_strict_yaml_bool,
    _reject_compose_interpolation,
    _resolve_compose_env_interpolation,
    _unescape_compose_dollars,
    parse_compose_document,
)
from .compose_paths import (
    _HostPrivilegeFindingsCollector,
    _assert_no_control_chars,
    _assert_not_protected_host_path,
    _audit_and_rewrite_service_volume,
    _audit_service_environment,
    _audit_service_tmpfs_entry,
    _is_high_risk_host_mount,
    _protected_parent_exposure_note,
)

ALLOWED_COMPOSE_TOP_KEYS = {"name", "version", "services", "volumes", "networks"}
DENIED_SERVICE_SECURITY_KEYS = {
    "privileged",
    "network_mode",
    "pid",
    "ipc",
    "uts",
    "userns_mode",
    "cap_add",
    "devices",
    "security_opt",
}
ALLOWED_COMPOSE_SERVICE_KEYS = {
    "image",
    "container_name",
    "restart",
    "ports",
    "environment",
    "volumes",
    "networks",
    "command",
    "entrypoint",
    "working_dir",
    "user",
    "labels",
    "depends_on",
    "healthcheck",
    "expose",
    "tmpfs",
    "read_only",
    "logging",
    "cap_drop",
}
HOST_PRIVILEGE_EXTRA_SAFE_SERVICE_KEYS = frozenset(
    {
        "dns",
        "dns_search",
        "extra_hosts",
        "hostname",
        "domainname",
        "mac_address",
        "shm_size",
        "ulimits",
        "stop_grace_period",
        "stop_signal",
        "stdin_open",
        "tty",
        "init",
        "mem_limit",
        "cpus",
        "pids_limit",
    }
)
ALLOWED_HOST_PRIVILEGE_NET_DRIVERS = frozenset(
    {"bridge", "none", "macvlan", "ipvlan", "host", "overlay"}
)

def _audit_compose_top_volumes(
    top_vols: Any,
    *,
    effective_stack: str,
    sandbox: DataPoolSandbox,
    pending_host_dirs: list[str],
    declared_named_volumes: set[str],
    allow_host_privilege: bool,
    findings: _HostPrivilegeFindingsCollector,
) -> dict[str, Any]:
    if not isinstance(top_vols, dict):
        raise SecurityBoundaryError("INVALID_COMPOSE_YAML", "顶层 volumes 必须为映射对象", int(HTTPStatus.BAD_REQUEST))
    clean_top_vols: dict[str, Any] = {}
    for v_name, v_cfg in top_vols.items():
        if not NAMED_VOLUME_RE.fullmatch(str(v_name)):
            raise SecurityBoundaryError("INVALID_VOLUME_SPEC", f"命名卷名称非法: {v_name}", int(HTTPStatus.BAD_REQUEST))
        clean_v_cfg: dict[str, Any] = {}
        user_labels: dict[str, str] = {}
        is_external = False
        has_custom_name = False
        if v_cfg is not None:
            if not isinstance(v_cfg, dict):
                raise SecurityBoundaryError("INVALID_VOLUME_SPEC", "命名卷配置必须为空或对象", int(HTTPStatus.BAD_REQUEST))
            raw_ext = v_cfg.get("external")
            if raw_ext is not None:
                is_external = _parse_strict_yaml_bool(raw_ext, field_name=f"volumes.{v_name}.external")
            if is_external and not allow_host_privilege:
                raise SecurityBoundaryError(
                    "EXTERNAL_VOLUME_DENIED",
                    f"禁止挂载外部已有 Docker 命名卷 ({v_name})",
                )
            if "name" in v_cfg and v_cfg["name"] is not None:
                if not allow_host_privilege:
                    raise SecurityBoundaryError(
                        "EXTERNAL_VOLUME_DENIED",
                        f"禁止为命名卷 ({v_name}) 指定全局卷名，防止跨编排栈越权引用已有卷",
                    )
                raw_vname = v_cfg["name"]
                if not isinstance(raw_vname, str) or not NAMED_VOLUME_RE.fullmatch(raw_vname.strip()):
                    raise SecurityBoundaryError("INVALID_VOLUME_SPEC", f"命名卷 {v_name}.name 格式非法", int(HTTPStatus.BAD_REQUEST))
                has_custom_name = True
                clean_v_cfg["name"] = raw_vname.strip()
            allowed_v_keys = (
                {"driver", "driver_opts", "labels", "external", "name"}
                if allow_host_privilege
                else {"driver", "driver_opts", "labels", "external"}
            )
            unknown_vol_keys = set(v_cfg.keys()) - allowed_v_keys
            if unknown_vol_keys:
                raise SecurityBoundaryError(
                    "INVALID_VOLUME_SPEC",
                    f"命名卷 {v_name} 包含不允许的配置项: {', '.join(sorted(unknown_vol_keys))}",
                    int(HTTPStatus.BAD_REQUEST),
                )
            if is_external:
                clean_v_cfg["external"] = True
                findings.add(
                    "external_resources",
                    f"volumes.{v_name}: external=true"
                    + (f" (name={clean_v_cfg['name']})" if has_custom_name else ""),
                    high_risk=False,
                )
            elif has_custom_name:
                findings.add(
                    "external_resources",
                    f"volumes.{v_name}: 全局卷名 {clean_v_cfg['name']}",
                    high_risk=False,
                )

            if "driver" in v_cfg and v_cfg["driver"] is not None:
                if not isinstance(v_cfg["driver"], str) or not v_cfg["driver"].strip():
                    raise SecurityBoundaryError("INVALID_VOLUME_SPEC", f"命名卷 {v_name} 的 driver 格式非法", int(HTTPStatus.BAD_REQUEST))
                drv = v_cfg["driver"].strip().lower()
                if drv != "local":
                    if not allow_host_privilege:
                        raise SecurityBoundaryError(
                            "INVALID_VOLUME_SPEC",
                            f"命名卷 {v_name} 仅允许使用 local 驱动",
                        )
                    _assert_no_control_chars(drv, field_name=f"volumes.{v_name}.driver")
                    findings.add("external_resources", f"volumes.{v_name}: driver={drv}", high_risk=False)
                clean_v_cfg["driver"] = drv

            # Block host-path smuggling via local volume `driver_opts: {o: bind, device: /etc}`
            drv_opts = v_cfg.get("driver_opts")
            if drv_opts is not None:
                if not isinstance(drv_opts, dict):
                    raise SecurityBoundaryError("INVALID_VOLUME_SPEC", "driver_opts 必须为映射对象", int(HTTPStatus.BAD_REQUEST))
                unknown_opt_keys = set(drv_opts.keys()) - {"type", "o", "device"}
                if unknown_opt_keys:
                    if not allow_host_privilege:
                        raise SecurityBoundaryError(
                            "SYSTEM_MOUNT_DENIED",
                            f"命名卷 {v_name} 包含不允许的 driver_opts 参数",
                        )
                    _assert_no_control_chars(drv_opts, field_name=f"volumes.{v_name}.driver_opts")
                    findings.add(
                        "external_resources",
                        f"volumes.{v_name}: driver_opts={','.join(sorted(str(k) for k in drv_opts))}",
                        high_risk=False,
                    )
                if drv_opts and (not unknown_opt_keys or allow_host_privilege):
                    opt_type = drv_opts.get("type")
                    if opt_type is not None and (
                        not isinstance(opt_type, str) or opt_type.strip().lower() != "none"
                    ):
                        if not allow_host_privilege:
                            raise SecurityBoundaryError(
                                "SYSTEM_MOUNT_DENIED",
                                "命名卷 driver_opts.type 仅允许为 none",
                            )
                        _assert_no_control_chars(opt_type, field_name=f"volumes.{v_name}.driver_opts.type")
                        findings.add(
                            "external_resources",
                            f"volumes.{v_name}.driver_opts.type={opt_type}",
                            high_risk=False,
                        )
                    opt_o = drv_opts.get("o")
                    norm_o_tokens: list[str] | None = None
                    if opt_o is not None:
                        if not isinstance(opt_o, str) or not opt_o.strip():
                            raise SecurityBoundaryError(
                                "SYSTEM_MOUNT_DENIED",
                                "命名卷 driver_opts.o 参数无效",
                            )
                        norm_o_tokens = [tok.strip().lower() for tok in opt_o.split(",") if tok.strip()]
                        non_std_o = not norm_o_tokens or "bind" not in norm_o_tokens or any(
                            tok not in ("bind", "ro", "rw") for tok in norm_o_tokens
                        )
                        if non_std_o:
                            if not allow_host_privilege:
                                raise SecurityBoundaryError(
                                    "SYSTEM_MOUNT_DENIED",
                                    "命名卷 driver_opts.o 仅允许安全的 bind / ro / rw 挂载参数",
                                )
                            findings.add(
                                "external_resources",
                                f"volumes.{v_name}.driver_opts.o={','.join(norm_o_tokens)}",
                                high_risk=False,
                            )
                    raw_dev = drv_opts.get("device")
                    if raw_dev is not None or not allow_host_privilege:
                        if not isinstance(raw_dev, str) or not raw_dev.strip():
                            raise SecurityBoundaryError(
                                "SYSTEM_MOUNT_DENIED",
                                "禁止声明未限定合法数据池 device 路径的 driver_opts",
                            )
                        unescaped_dev = _unescape_compose_dollars(raw_dev)
                        try:
                            norm_dev, host_dev = sandbox.normalize_logical_and_host_path(unescaped_dev)
                            pending_host_dirs.append(norm_dev)
                            clean_drv_opts: dict[str, Any] = {
                                **({k: str(v) for k, v in drv_opts.items() if k not in ("device",)} if allow_host_privilege else {}),
                                "device": _escape_compose_dollars(host_dev.as_posix()),
                            }
                        except SecurityBoundaryError as exc:
                            resolved_paths: set[str] = set()
                            norm_dev_host = _assert_not_protected_host_path(
                                unescaped_dev,
                                sandbox,
                                allow_host_privilege=allow_host_privilege,
                                resolved_paths=resolved_paths,
                            )
                            if not allow_host_privilege:
                                raise SecurityBoundaryError(
                                    "SYSTEM_MOUNT_DENIED",
                                    "禁止通过命名卷 driver_opts 绑定数据池之外的宿主机目录",
                                ) from exc
                            note = next((note for p in sorted(resolved_paths | {norm_dev_host}) if (note := _protected_parent_exposure_note(p))), "")
                            findings.add(
                                "host_bind_mounts",
                                f"volumes.{v_name}.driver_opts.device: {norm_dev_host}{note}",
                                high_risk=any(_is_high_risk_host_mount(
                                    path,
                                    owner_id=sandbox.owner_id,
                                ) for path in resolved_paths | {norm_dev_host}),
                            )
                            clean_drv_opts = {
                                **{k: str(v) for k, v in drv_opts.items()},
                                "device": _escape_compose_dollars(norm_dev_host),
                            }
                        if not allow_host_privilege:
                            if opt_type is not None:
                                clean_drv_opts["type"] = "none"
                            if norm_o_tokens is not None:
                                clean_drv_opts["o"] = ",".join(norm_o_tokens)
                        clean_v_cfg["driver_opts"] = clean_drv_opts
                    else:
                        _assert_no_control_chars(drv_opts, field_name=f"volumes.{v_name}.driver_opts")
                        findings.add("external_resources", f"volumes.{v_name}: driver_opts 未指定数据池 device")
                        clean_v_cfg["driver_opts"] = dict(drv_opts)

            raw_labels = v_cfg.get("labels")
            if raw_labels is not None:
                if not isinstance(raw_labels, dict):
                    raise SecurityBoundaryError("INVALID_VOLUME_SPEC", "命名卷 labels 必须为映射对象", int(HTTPStatus.BAD_REQUEST))
                for lk, lv in raw_labels.items():
                    lk_str = str(lk)
                    if not lk_str.startswith("io.xiaomi.pluginhub."):
                        user_labels[lk_str] = str(lv)

        if not is_external and not has_custom_name:
            clean_v_cfg["name"] = f"xmhub_{effective_stack}_{v_name}"
            clean_v_cfg["labels"] = {
                **user_labels,
                "io.xiaomi.pluginhub.managed": "true",
                "io.xiaomi.pluginhub.stack": effective_stack,
                "io.xiaomi.pluginhub.owner": sandbox.owner_id,
            }
        elif user_labels and not is_external:
            clean_v_cfg["labels"] = user_labels
        declared_named_volumes.add(v_name)
        clean_top_vols[v_name] = clean_v_cfg
    return clean_top_vols


def _audit_compose_top_networks(
    top_nets: Any,
    *,
    allow_host_privilege: bool,
    findings: _HostPrivilegeFindingsCollector,
) -> dict[str, Any]:
    if not isinstance(top_nets, dict):
        raise SecurityBoundaryError("INVALID_COMPOSE_YAML", "顶层 networks 必须为映射对象", int(HTTPStatus.BAD_REQUEST))
    clean_top_nets: dict[str, Any] = {}
    for n_name, n_cfg in top_nets.items():
        if not NAMED_VOLUME_RE.fullmatch(str(n_name)):
            raise SecurityBoundaryError("INVALID_COMPOSE_YAML", f"网络名称非法: {n_name}", int(HTTPStatus.BAD_REQUEST))
        if n_cfg is None:
            clean_top_nets[n_name] = {}
            continue
        if not isinstance(n_cfg, dict):
            raise SecurityBoundaryError("INVALID_COMPOSE_YAML", "网络配置必须为空或对象", int(HTTPStatus.BAD_REQUEST))

        is_external = False
        if "external" in n_cfg and n_cfg["external"] is not None:
            is_external = _parse_strict_yaml_bool(n_cfg["external"], field_name=f"networks.{n_name}.external")
        if is_external and not allow_host_privilege:
            raise SecurityBoundaryError("HOST_NAMESPACE_DENIED", f"禁止引用外部已有 Docker 网络 ({n_name})")

        has_custom_name = "name" in n_cfg and n_cfg["name"] is not None
        if has_custom_name and not allow_host_privilege:
            raise SecurityBoundaryError("HOST_NAMESPACE_DENIED", f"禁止自定义全局 Docker 网络名称 ({n_name})")

        allowed_net_keys = {
            "driver",
            "driver_opts",
            "internal",
            "attachable",
            "enable_ipv6",
            "ipam",
            "labels",
            "external",
        }
        if allow_host_privilege:
            allowed_net_keys |= {"name"}
        unknown_net_keys = set(n_cfg.keys()) - allowed_net_keys
        if unknown_net_keys:
            raise SecurityBoundaryError(
                "UNSUPPORTED_COMPOSE_FIELD",
                f"网络 {n_name} 包含不允许的配置项: {', '.join(sorted(unknown_net_keys))}",
                int(HTTPStatus.BAD_REQUEST),
            )
        clean_net = dict(n_cfg)
        _assert_no_control_chars(clean_net, field_name=f"networks.{n_name}")

        if is_external:
            clean_net["external"] = True
            findings.add(
                "external_resources",
                f"networks.{n_name}: external=true"
                + (f" (name={clean_net['name']})" if has_custom_name else ""),
                high_risk=str(clean_net.get("name") or "").strip().lower() == "host",
            )
        else:
            clean_net.pop("external", None)
            if has_custom_name:
                findings.add(
                    "external_resources",
                    f"networks.{n_name}: 全局网络名 {clean_net['name']}",
                    high_risk=str(clean_net.get("name") or "").strip().lower() == "host",
                )

        if "driver" in clean_net and clean_net["driver"] is not None:
            if not isinstance(clean_net["driver"], str):
                raise SecurityBoundaryError(
                    "INVALID_COMPOSE_YAML",
                    f"网络 {n_name} 的 driver 必须为字符串",
                    int(HTTPStatus.BAD_REQUEST),
                )
            net_drv = clean_net["driver"].strip().lower()
            allowed_drivers = (
                ALLOWED_HOST_PRIVILEGE_NET_DRIVERS if allow_host_privilege else frozenset({"bridge", "none"})
            )
            if net_drv not in allowed_drivers:
                raise SecurityBoundaryError(
                    "HOST_NAMESPACE_DENIED",
                    f"安全基线禁止在 networks 中声明 {net_drv or '(空)'} 网络驱动",
                )
            if net_drv not in ("bridge", "none"):
                findings.add(
                    "external_resources",
                    f"networks.{n_name}: driver={net_drv}",
                    high_risk=(net_drv == "host"),
                )
            clean_net["driver"] = net_drv

        if "driver_opts" in clean_net and clean_net["driver_opts"] is not None:
            if not isinstance(clean_net["driver_opts"], dict):
                raise SecurityBoundaryError(
                    "INVALID_COMPOSE_YAML",
                    f"网络 {n_name} 的 driver_opts 必须为映射对象",
                    int(HTTPStatus.BAD_REQUEST),
                )
            for opt_k, opt_v in clean_net["driver_opts"].items():
                k_low = str(opt_k).strip().lower()
                if k_low in ("parent", "com.docker.network.bridge.host_binding_ipv4"):
                    if not allow_host_privilege:
                        raise SecurityBoundaryError(
                            "HOST_NAMESPACE_DENIED",
                            f"安全基线禁止在网络 driver_opts 中配置宿主机绑定参数 ({opt_k})",
                        )
                    findings.add(
                        "external_resources",
                        f"networks.{n_name}.driver_opts: {opt_k}={opt_v}",
                        high_risk=False,
                    )
        clean_top_nets[n_name] = clean_net
    return clean_top_nets


def _audit_service_host_privilege_fields(
    svc_name: str,
    svc_cfg: dict[str, Any],
    *,
    sandbox: DataPoolSandbox,
    allow_host_privilege: bool,
    findings: _HostPrivilegeFindingsCollector,
    container_refs: list[str],
) -> tuple[bool | None, list[str] | None, list[str] | None]:
    priv_enabled: bool | None = None
    if "privileged" in svc_cfg and svc_cfg.get("privileged") is not None:
        priv_val = svc_cfg.get("privileged")
        if isinstance(priv_val, str) and priv_val.strip() in ("0", "1"):
            priv_val = priv_val.strip() == "1"
        if _parse_strict_yaml_bool(priv_val, field_name=f"{svc_name}.privileged"):
            if not allow_host_privilege:
                raise SecurityBoundaryError(
                    "PRIVILEGED_CONTAINER_DENIED",
                    "安全基线禁止部署 privileged: true 特权容器",
                )
            priv_enabled = True
            findings.add("privileged", f"{svc_name}: privileged: true", high_risk=True)

    for ns_key in ("network_mode", "pid", "ipc", "uts", "userns_mode"):
        if ns_key in svc_cfg:
            raw_ns = svc_cfg.get(ns_key)
            if not isinstance(raw_ns, str) or any(ord(c) < 32 or ord(c) == 127 for c in raw_ns):
                raise SecurityBoundaryError("HOST_NAMESPACE_DENIED", f"{ns_key} 参数格式无效")
            ns_val = raw_ns.strip().lower()
            if not allow_host_privilege:
                if ns_val == "host" or ns_val.startswith("host:") or ns_val.startswith("container:"):
                    raise SecurityBoundaryError(
                        "HOST_NAMESPACE_DENIED",
                        f"安全基线禁止容器配置 {ns_key}: {ns_val}",
                    )
                raise SecurityBoundaryError(
                    "HOST_NAMESPACE_DENIED",
                    f"安全基线禁止自定义命名空间模式 ({ns_key})",
                )
            if not ns_val:
                raise SecurityBoundaryError("INVALID_COMPOSE_YAML", f"{svc_name}.{ns_key} 不能为空", int(HTTPStatus.BAD_REQUEST))
            if ns_val.startswith("container:"):
                target_ctr = ns_val.split(":", 1)[1].strip()
                container_refs.append(target_ctr)
                if is_protected_container_name(target_ctr):
                    raise SecurityBoundaryError(
                        "PROTECTED_CONTAINER",
                        "禁止加入受保护系统核心容器 miot_central 的命名空间",
                    )
            if not (ns_key == "network_mode" and ns_val in ("bridge", "none", "default")):
                is_high = ns_val == "host" or ns_val.startswith("host:") or ns_val.startswith("container:") or ns_key != "network_mode"
                findings.add("host_namespace", f"{svc_name}: {ns_key}: {raw_ns.strip()}", high_risk=is_high)

    if "devices" in svc_cfg:
        if not allow_host_privilege:
            raise SecurityBoundaryError(
                "HOST_DEVICE_DENIED",
                "安全基线禁止直接透传宿主机硬件设备节点 (devices)",
            )
        raw_devs = svc_cfg.get("devices")
        if not isinstance(raw_devs, list) or not raw_devs:
            raise SecurityBoundaryError("INVALID_COMPOSE_YAML", f"{svc_name}.devices 必须为非空列表", int(HTTPStatus.BAD_REQUEST))
        for dev_entry in raw_devs:
            if not isinstance(dev_entry, str) or not dev_entry.strip():
                raise SecurityBoundaryError("INVALID_COMPOSE_YAML", f"{svc_name}.devices 条目必须为非空字符串", int(HTTPStatus.BAD_REQUEST))
            _assert_no_control_chars(dev_entry, field_name=f"services.{svc_name}.devices")
            host_dev_part = _unescape_compose_dollars(dev_entry.strip().split(":", 1)[0])
            _assert_not_protected_host_path(host_dev_part, sandbox, allow_host_privilege=True)
            if ".." in host_dev_part.split("/"):
                raise SecurityBoundaryError("INVALID_VOLUME_SPEC", "设备源路径不能包含 .. 段", int(HTTPStatus.BAD_REQUEST))
            findings.add("host_devices", f"{svc_name}: {dev_entry.strip()}", high_risk=True)

    if "volumes_from" in svc_cfg:
        if not allow_host_privilege:
            raise SecurityBoundaryError(
                "SYSTEM_MOUNT_DENIED",
                "安全基线禁止通过 volumes_from 继承其他容器挂载卷",
            )
        raw_vf = svc_cfg.get("volumes_from")
        if not isinstance(raw_vf, list) or not raw_vf:
            raise SecurityBoundaryError("INVALID_COMPOSE_YAML", f"{svc_name}.volumes_from 必须为非空列表", int(HTTPStatus.BAD_REQUEST))
        for vf_item in raw_vf:
            if not isinstance(vf_item, str) or not vf_item.strip():
                raise SecurityBoundaryError("INVALID_COMPOSE_YAML", f"{svc_name}.volumes_from 条目非法", int(HTTPStatus.BAD_REQUEST))
            _assert_no_control_chars(vf_item, field_name=f"services.{svc_name}.volumes_from")
            ref_ctr = vf_item.strip().removeprefix("container:").split(":", 1)[0]
            if vf_item.strip().startswith("container:"):
                container_refs.append(ref_ctr)
            if is_protected_container_name(ref_ctr):
                raise SecurityBoundaryError("PROTECTED_CONTAINER", "禁止通过 volumes_from 继承 miot_central 挂载卷")
            findings.add("external_resources", f"{svc_name}: volumes_from {vf_item.strip()}", high_risk=True)

    clean_sec_opts: list[str] | None = None
    if "security_opt" in svc_cfg:
        sec_opts = svc_cfg.get("security_opt")
        if not isinstance(sec_opts, list):
            raise SecurityBoundaryError("SECURITY_OPT_DOWNGRADE_DENIED", "security_opt 必须为字符串列表")
        clean_sec_opts = []
        for opt in sec_opts:
            if not isinstance(opt, str):
                raise SecurityBoundaryError("SECURITY_OPT_DOWNGRADE_DENIED", "security_opt 条目必须为字符串")
            _assert_no_control_chars(opt, field_name=f"services.{svc_name}.security_opt")
            opt_norm = opt.strip().lower().replace(" ", "")
            if opt_norm in ("no-new-privileges:true", "no-new-privileges=true"):
                clean_sec_opts.append("no-new-privileges:true")
            elif not allow_host_privilege:
                raise SecurityBoundaryError(
                    "SECURITY_OPT_DOWNGRADE_DENIED",
                    "安全基线禁止降级或自定义容器 seccomp / apparmor / no-new-privileges 隔离策略",
                )
            else:
                clean_sec_opts.append(opt.strip())
                findings.add(
                    "kernel_capabilities_and_security",
                    f"{svc_name}: security_opt={opt.strip()}",
                    high_risk=True,
                )

    clean_caps: list[str] | None = None
    if "cap_add" in svc_cfg:
        raw_caps = svc_cfg.get("cap_add")
        if not isinstance(raw_caps, list):
            raise SecurityBoundaryError("DANGEROUS_CAPABILITY_DENIED", "cap_add 必须为能力列表")
        clean_caps = []
        for cap in raw_caps:
            if not isinstance(cap, str):
                raise SecurityBoundaryError("DANGEROUS_CAPABILITY_DENIED", "cap_add 条目必须为字面量能力名称")
            norm_cap = cap.strip().upper().removeprefix("CAP_")
            if not CAP_IDENTIFIER_RE.fullmatch(norm_cap):
                raise SecurityBoundaryError(
                    "DANGEROUS_CAPABILITY_DENIED",
                    f"安全基线禁止授予非法或特权内核能力 {norm_cap or cap!r}",
                )
            if norm_cap not in ALLOWED_CAPS:
                if not allow_host_privilege:
                    raise SecurityBoundaryError(
                        "DANGEROUS_CAPABILITY_DENIED",
                        f"安全基线禁止授予高危、特权或非白名单内核能力 {norm_cap or cap!r}",
                    )
                findings.add(
                    "kernel_capabilities_and_security",
                    f"{svc_name}: cap_add={norm_cap}",
                    high_risk=(norm_cap in DANGEROUS_CAPS),
                )
            clean_caps.append(norm_cap)

    if allow_host_privilege:
        for k_sec in ("sysctls", "group_add", "device_cgroup_rules"):
            if k_sec in svc_cfg and svc_cfg[k_sec] is not None:
                val = svc_cfg[k_sec]
                if not isinstance(val, (list, dict)):
                    raise SecurityBoundaryError("INVALID_COMPOSE_YAML", f"{svc_name}.{k_sec} 类型非法", int(HTTPStatus.BAD_REQUEST))
                _assert_no_control_chars(val, field_name=f"services.{svc_name}.{k_sec}")
                summary_val = (
                    ", ".join(f"{k}={v}" for k, v in val.items())
                    if isinstance(val, dict)
                    else ", ".join(str(x) for x in val)
                )
                findings.add(
                    "kernel_capabilities_and_security",
                    f"{svc_name}: {k_sec} ({summary_val})",
                    high_risk=True,
                )

    return priv_enabled, clean_sec_opts, clean_caps


def audit_and_rewrite_compose_yaml(
    yaml_text: str,
    sandbox: DataPoolSandbox,
    *,
    stack_name: str | None = None,
    create_host_dirs: bool = True,
    out_pending_dirs: list[str] | None = None,
    allow_host_privilege: bool = False,
    out_host_privilege_findings: list[dict[str, Any]] | None = None,
    targets_include_protected_container: Callable[[list[str]], bool] | None = None,
    env_vars: dict[str, str] | None = None,
) -> str:
    """Parse Compose YAML/JSON into an AST, enforce host boundaries, and emit canonical JSON."""
    doc = parse_compose_document(yaml_text)
    if env_vars is not None:
        doc = _resolve_compose_env_interpolation(doc, env_vars)
    else:
        _reject_compose_interpolation(doc)

    unexpected_top = set(doc.keys()) - ALLOWED_COMPOSE_TOP_KEYS
    if unexpected_top:
        raise SecurityBoundaryError(
            "UNSUPPORTED_COMPOSE_FIELD",
            f"Compose 顶层包含不允许的指令段: {', '.join(sorted(unexpected_top))}",
            int(HTTPStatus.BAD_REQUEST),
        )

    services = doc.get("services")
    if not isinstance(services, dict) or not services or len(services) > 32:
        raise SecurityBoundaryError(
            "INVALID_COMPOSE_YAML",
            "Compose 必须定义 1 到 32 个 services 服务项",
            int(HTTPStatus.BAD_REQUEST),
        )

    sanitized_doc: dict[str, Any] = {}
    if "name" in doc:
        if not isinstance(doc["name"], str) or not STACK_NAME_RE.fullmatch(doc["name"].strip().lower()):
            raise SecurityBoundaryError("INVALID_STACK_NAME", "Compose name 字段格式非法", int(HTTPStatus.BAD_REQUEST))
        doc_stack_name = doc["name"].strip().lower()
        if stack_name is not None and doc_stack_name != stack_name:
            raise SecurityBoundaryError(
                "INVALID_STACK_NAME",
                "Compose 顶层 name 必须与目标编排栈名称一致",
                int(HTTPStatus.BAD_REQUEST),
            )
        sanitized_doc["name"] = doc_stack_name
    elif stack_name is not None:
        sanitized_doc["name"] = stack_name

    effective_stack = stack_name or sanitized_doc.get("name") or "default"

    declared_named_volumes: set[str] = set()
    pending_host_dirs: list[str] = []
    findings = _HostPrivilegeFindingsCollector()
    if "volumes" in doc and doc["volumes"] is not None:
        sanitized_doc["volumes"] = _audit_compose_top_volumes(
            doc["volumes"],
            effective_stack=effective_stack,
            sandbox=sandbox,
            pending_host_dirs=pending_host_dirs,
            declared_named_volumes=declared_named_volumes,
            allow_host_privilege=allow_host_privilege,
            findings=findings,
        )

    if "networks" in doc and doc["networks"] is not None:
        sanitized_doc["networks"] = _audit_compose_top_networks(
            doc["networks"],
            allow_host_privilege=allow_host_privilege,
            findings=findings,
        )

    clean_services: dict[str, Any] = {}
    container_refs: list[str] = []
    for svc_name, svc_cfg in services.items():
        if not CONTAINER_ID_OR_NAME_RE.fullmatch(str(svc_name)) or not isinstance(svc_cfg, dict):
            raise SecurityBoundaryError(
                "INVALID_COMPOSE_YAML",
                f"服务定义非法: {svc_name}",
                int(HTTPStatus.BAD_REQUEST),
            )

        priv_enabled, clean_sec_opts, clean_caps = _audit_service_host_privilege_fields(
            svc_name,
            svc_cfg,
            sandbox=sandbox,
            allow_host_privilege=allow_host_privilege,
            findings=findings,
            container_refs=container_refs,
        )

        # Strict service-level key allowlist (always blocks env_file, build, runtime, cgroup_parent, etc.)
        allowed_svc_keys = ALLOWED_COMPOSE_SERVICE_KEYS | {"cap_add", "security_opt", "privileged"}
        if allow_host_privilege:
            allowed_svc_keys = (
                allowed_svc_keys
                | {"network_mode", "pid", "ipc", "uts", "userns_mode", "devices", "volumes_from", "sysctls", "group_add", "device_cgroup_rules"}
                | HOST_PRIVILEGE_EXTRA_SAFE_SERVICE_KEYS
            )
        unknown_svc_keys = set(svc_cfg.keys()) - allowed_svc_keys
        if unknown_svc_keys:
            raise SecurityBoundaryError(
                "UNSUPPORTED_COMPOSE_FIELD",
                f"服务 {svc_name} 包含不允许的编排字段: {', '.join(sorted(unknown_svc_keys))}",
                int(HTTPStatus.BAD_REQUEST),
            )

        raw_img = svc_cfg.get("image")
        if not isinstance(raw_img, str):
            raise SecurityBoundaryError(
                "INVALID_IMAGE_REF",
                f"服务 {svc_name} 必须指定字符串类型的镜像引用 (image)",
                int(HTTPStatus.BAD_REQUEST),
            )
        img_val = raw_img.strip()
        if not IMAGE_REF_RE.fullmatch(img_val) or img_val.startswith("-"):
            raise SecurityBoundaryError(
                "INVALID_IMAGE_REF",
                f"服务 {svc_name} 必须指定合法的镜像引用 (image)",
                int(HTTPStatus.BAD_REQUEST),
            )

        clean_svc: dict[str, Any] = dict(svc_cfg)
        if allow_host_privilege:
            for extra_k in HOST_PRIVILEGE_EXTRA_SAFE_SERVICE_KEYS:
                if extra_k in clean_svc and clean_svc[extra_k] is not None:
                    _assert_no_control_chars(clean_svc[extra_k], field_name=f"services.{svc_name}.{extra_k}")
        if priv_enabled:
            clean_svc["privileged"] = True
        else:
            clean_svc.pop("privileged", None)
        clean_svc["image"] = img_val
        if clean_sec_opts is not None:
            clean_svc["security_opt"] = clean_sec_opts
        if clean_caps is not None:
            clean_svc["cap_add"] = clean_caps

        if "container_name" in clean_svc:
            raw_cname = clean_svc["container_name"]
            if not isinstance(raw_cname, str):
                raise SecurityBoundaryError(
                    "INVALID_CONTAINER_REF",
                    "container_name 必须为字符串",
                    int(HTTPStatus.BAD_REQUEST),
                )
            cname = raw_cname.strip()
            if is_protected_container_name(cname):
                raise SecurityBoundaryError(
                    "PROTECTED_CONTAINER",
                    "禁止使用受保护系统核心容器名称 miot_central",
                )
            if not CONTAINER_ID_OR_NAME_RE.fullmatch(cname):
                raise SecurityBoundaryError("INVALID_CONTAINER_REF", "container_name 格式非法", int(HTTPStatus.BAD_REQUEST))
            clean_svc["container_name"] = cname

        if "restart" in clean_svc:
            r_raw = clean_svc["restart"]
            if r_raw is False:
                r_str = "no"
            elif isinstance(r_raw, str):
                r_str = r_raw.strip()
            else:
                raise SecurityBoundaryError(
                    "INVALID_RESTART_POLICY",
                    f"服务 {svc_name} 的 restart 策略不合法",
                    int(HTTPStatus.BAD_REQUEST),
                )
            if r_str not in VALID_RESTART_POLICIES:
                raise SecurityBoundaryError(
                    "INVALID_RESTART_POLICY",
                    f"服务 {svc_name} 的 restart 策略不合法",
                    int(HTTPStatus.BAD_REQUEST),
                )
            clean_svc["restart"] = r_str

        if "read_only" in clean_svc:
            clean_svc["read_only"] = _parse_strict_yaml_bool(
                clean_svc["read_only"],
                field_name=f"services.{svc_name}.read_only",
            )

        if "tmpfs" in clean_svc:
            raw_tmpfs = clean_svc["tmpfs"]
            if raw_tmpfs is None:
                raise SecurityBoundaryError(
                    "INVALID_VOLUME_SPEC",
                    f"服务 {svc_name} 的 tmpfs 不能为空",
                    int(HTTPStatus.BAD_REQUEST),
                )
            if isinstance(raw_tmpfs, str):
                clean_svc["tmpfs"] = _audit_service_tmpfs_entry(raw_tmpfs, svc_name=svc_name)
            elif isinstance(raw_tmpfs, list):
                clean_svc["tmpfs"] = [
                    _audit_service_tmpfs_entry(item, svc_name=svc_name)
                    for item in raw_tmpfs
                ]
            else:
                raise SecurityBoundaryError(
                    "INVALID_VOLUME_SPEC",
                    f"服务 {svc_name} 的 tmpfs 必须为字符串或字符串列表",
                    int(HTTPStatus.BAD_REQUEST),
                )

        if "logging" in clean_svc:
            raw_log = clean_svc["logging"]
            if not isinstance(raw_log, dict):
                raise SecurityBoundaryError(
                    "INVALID_LOGGING_CONFIG",
                    f"服务 {svc_name} 的 logging 配置必须为对象映射",
                    int(HTTPStatus.BAD_REQUEST),
                )
            unknown_log_keys = set(raw_log.keys()) - {"driver", "options"}
            if unknown_log_keys:
                raise SecurityBoundaryError(
                    "INVALID_LOGGING_CONFIG",
                    f"服务 {svc_name} 的 logging 包含不允许字段: {', '.join(sorted(unknown_log_keys))}",
                    int(HTTPStatus.BAD_REQUEST),
                )
            raw_driver = raw_log.get("driver", "json-file")
            if not isinstance(raw_driver, str):
                raise SecurityBoundaryError(
                    "INVALID_LOGGING_CONFIG",
                    f"服务 {svc_name} 的 logging.driver 必须为字符串",
                    int(HTTPStatus.BAD_REQUEST),
                )
            log_driver = raw_driver.strip()
            if log_driver not in {"json-file", "local", "none"}:
                raise SecurityBoundaryError(
                    "UNSAFE_LOGGING_DRIVER_DENIED",
                    f"安全基线禁止使用外部或非常规日志驱动 {log_driver!r}（仅允许 json-file / local / none）",
                )
            clean_log: dict[str, Any] = {"driver": log_driver}
            if "options" in raw_log and raw_log["options"] is not None:
                raw_opts = raw_log["options"]
                if not isinstance(raw_opts, dict):
                    raise SecurityBoundaryError(
                        "INVALID_LOGGING_CONFIG",
                        f"服务 {svc_name} 的 logging.options 必须为键值映射",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                if log_driver == "none" and raw_opts:
                    raise SecurityBoundaryError(
                        "INVALID_LOGGING_CONFIG",
                        f"服务 {svc_name} 的 logging.driver 为 none 时不允许配置 options",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                allowed_log_opts = {"max-size", "max-file", "compress"}
                bad_log_opts = set(raw_opts.keys()) - allowed_log_opts
                if bad_log_opts:
                    raise SecurityBoundaryError(
                        "UNSAFE_LOGGING_OPTION_DENIED",
                        f"服务 {svc_name} 的 logging.options 包含不允许选项: {', '.join(sorted(bad_log_opts))}",
                    )
                clean_log_opts: dict[str, Any] = {}
                for opt_k, opt_v in raw_opts.items():
                    if opt_k == "max-size":
                        if not isinstance(opt_v, str) or not re.fullmatch(
                            r"[1-9][0-9]{0,8}(?:[kKmMgG][bB]?)?", opt_v.strip()
                        ):
                            raise SecurityBoundaryError(
                                "INVALID_LOGGING_CONFIG",
                                f"服务 {svc_name} 的 logging.options.max-size 格式非法",
                                int(HTTPStatus.BAD_REQUEST),
                            )
                        clean_log_opts["max-size"] = opt_v.strip()
                    elif opt_k == "max-file":
                        if isinstance(opt_v, bool):
                            raise SecurityBoundaryError(
                                "INVALID_LOGGING_CONFIG",
                                f"服务 {svc_name} 的 logging.options.max-file 格式非法",
                                int(HTTPStatus.BAD_REQUEST),
                            )
                        if isinstance(opt_v, int):
                            mf_int = opt_v
                        elif isinstance(opt_v, str) and re.fullmatch(r"[1-9][0-9]{0,2}", opt_v.strip()):
                            mf_int = int(opt_v.strip())
                        else:
                            raise SecurityBoundaryError(
                                "INVALID_LOGGING_CONFIG",
                                f"服务 {svc_name} 的 logging.options.max-file 格式非法",
                                int(HTTPStatus.BAD_REQUEST),
                            )
                        if not (1 <= mf_int <= 100):
                            raise SecurityBoundaryError(
                                "INVALID_LOGGING_CONFIG",
                                f"服务 {svc_name} 的 logging.options.max-file 超出允许范围 (1..100)",
                                int(HTTPStatus.BAD_REQUEST),
                            )
                        clean_log_opts["max-file"] = str(mf_int)
                    elif opt_k == "compress":
                        if isinstance(opt_v, bool):
                            clean_log_opts["compress"] = "true" if opt_v else "false"
                        elif isinstance(opt_v, str) and opt_v.strip().lower() in ("true", "false"):
                            clean_log_opts["compress"] = opt_v.strip().lower()
                        else:
                            raise SecurityBoundaryError(
                                "INVALID_LOGGING_CONFIG",
                                f"服务 {svc_name} 的 logging.options.compress 必须为布尔值",
                                int(HTTPStatus.BAD_REQUEST),
                            )
                clean_log["options"] = clean_log_opts
            clean_svc["logging"] = clean_log

        if "environment" in clean_svc:
            audited_env = _audit_service_environment(
                clean_svc["environment"],
                svc_name=svc_name,
            )
            if audited_env is None:
                clean_svc.pop("environment", None)
            else:
                clean_svc["environment"] = audited_env

        if "volumes" in clean_svc and clean_svc["volumes"] is not None:
            raw_vols = clean_svc["volumes"]
            if not isinstance(raw_vols, list):
                raise SecurityBoundaryError("INVALID_VOLUME_SPEC", "服务 volumes 必须为列表", int(HTTPStatus.BAD_REQUEST))
            clean_svc["volumes"] = [
                _audit_and_rewrite_service_volume(
                    v,
                    declared_named_volumes,
                    sandbox,
                    pending_host_dirs,
                    svc_name=svc_name,
                    allow_host_privilege=allow_host_privilege,
                    findings=findings,
                )
                for v in raw_vols
            ]

        clean_services[svc_name] = clean_svc

    if container_refs and targets_include_protected_container and targets_include_protected_container(container_refs):
        raise SecurityBoundaryError("PROTECTED_CONTAINER", "禁止引用受保护系统容器的命名空间或挂载卷")

    if out_pending_dirs is not None:
        out_pending_dirs.extend(pending_host_dirs)
    if out_host_privilege_findings is not None:
        out_host_privilege_findings.extend(findings.to_list())
    if create_host_dirs:
        for logical_dir in pending_host_dirs:
            sandbox.ensure_host_dir(logical_dir, validate_new_segments=False)

    sanitized_doc["services"] = clean_services
    output_doc = _escape_compose_dollars(sanitized_doc) if env_vars is not None else sanitized_doc
    return json.dumps(output_doc, ensure_ascii=False, indent=2) + "\n"

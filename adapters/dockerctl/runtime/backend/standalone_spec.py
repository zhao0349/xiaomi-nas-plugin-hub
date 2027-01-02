"""Validation, spec building, and sanitized config export for standalone Docker containers."""

from __future__ import annotations

import copy
import ipaddress
import math
import posixpath
import re
from http import HTTPStatus
from typing import Any

MIN_MEMORY_LIMIT_BYTES = 16 * 1024 * 1024
MAX_MEMORY_LIMIT_BYTES = 1024 * 1024 * 1024 * 1024
MIN_CPU_LIMIT_CORES = 0.05
MAX_CPU_LIMIT_CORES = 128.0
ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
DEVICE_SPEC_RE = re.compile(r"^(/[^:\x00-\x1f\x7f]+):(/[^:\x00-\x1f\x7f]+)(?::([rwm]{1,3}))?$")
VALID_RESTART_POLICIES = ("no", "always", "unless-stopped", "on-failure")
CONTAINER_ID_OR_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
IMAGE_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]{1,255}$")
NAMED_VOLUME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
BACKUP_NAME_MARKER = "-upgrade-bak-"
MANAGED_CONTAINER_LABEL_KEY = "com.xiaomi-nas-plugin-hub.managed"


def validate_resource_limits(
    cpu_limit_cores: float | int | None,
    memory_limit_bytes: int | float | None,
    *,
    require_at_least_one: bool = False,
    security_error: type[Exception],
) -> tuple[float | None, int | None]:
    if require_at_least_one and cpu_limit_cores is None and memory_limit_bytes is None:
        raise security_error(
            "INVALID_RESOURCE_LIMIT",
            "请至少指定一项 CPU 或内存限制参数（传入 0 表示取消对应限制）",
            int(HTTPStatus.BAD_REQUEST),
        )
    norm_cpu: float | None = None
    if cpu_limit_cores is not None:
        if isinstance(cpu_limit_cores, bool) or not isinstance(cpu_limit_cores, (int, float)):
            raise security_error(
                "INVALID_RESOURCE_LIMIT",
                "CPU 核数限制必须为数字（0 表示不限制）",
                int(HTTPStatus.BAD_REQUEST),
            )
        cpu_val = float(cpu_limit_cores)
        if not math.isfinite(cpu_val) or cpu_val < 0:
            raise security_error(
                "INVALID_RESOURCE_LIMIT",
                "CPU 核数限制不能为负数或非有限数值",
                int(HTTPStatus.BAD_REQUEST),
            )
        if cpu_val == 0:
            norm_cpu = 0.0
        elif cpu_val < MIN_CPU_LIMIT_CORES or cpu_val > MAX_CPU_LIMIT_CORES:
            raise security_error(
                "INVALID_RESOURCE_LIMIT",
                f"CPU 核数限制须在 {MIN_CPU_LIMIT_CORES} 至 {int(MAX_CPU_LIMIT_CORES)} 核之间，或传 0 取消限制",
                int(HTTPStatus.BAD_REQUEST),
            )
        else:
            norm_cpu = round(cpu_val, 4)

    norm_mem: int | None = None
    if memory_limit_bytes is not None:
        if isinstance(memory_limit_bytes, bool) or not isinstance(memory_limit_bytes, (int, float)):
            raise security_error(
                "INVALID_RESOURCE_LIMIT",
                "内存限制必须为字节整数（0 表示不限制）",
                int(HTTPStatus.BAD_REQUEST),
            )
        mem_float = float(memory_limit_bytes)
        if not math.isfinite(mem_float) or mem_float < 0 or mem_float != math.floor(mem_float):
            raise security_error(
                "INVALID_RESOURCE_LIMIT",
                "内存限制必须为非负整数（单位：字节，0 表示不限制）",
                int(HTTPStatus.BAD_REQUEST),
            )
        mem_val = int(mem_float)
        if mem_val == 0:
            norm_mem = 0
        elif mem_val < MIN_MEMORY_LIMIT_BYTES or mem_val > MAX_MEMORY_LIMIT_BYTES:
            raise security_error(
                "INVALID_RESOURCE_LIMIT",
                "内存限制最小为 16 MiB（16777216 字节），最大 1 TiB，或传 0 取消限制",
                int(HTTPStatus.BAD_REQUEST),
            )
        else:
            norm_mem = mem_val

    return norm_cpu, norm_mem


def validate_standalone_container_name(raw_name: str, *, hooks: dict[str, Any]) -> str:
    sec_err = hooks["security_error"]
    name = str(raw_name or "").strip().lstrip("/")
    if not name or not CONTAINER_ID_OR_NAME_RE.fullmatch(name):
        raise sec_err(
            "INVALID_CONTAINER_NAME",
            "容器名称仅允许字母、数字、点、下划线和连字符，且须以字母或数字开头（1–128 字符）",
            int(HTTPStatus.BAD_REQUEST),
        )
    if hooks["is_protected_container_name"](name):
        raise sec_err(
            "PROTECTED_CONTAINER",
            "禁止使用受保护的系统核心容器名 miot_central",
            int(HTTPStatus.FORBIDDEN),
        )
    if BACKUP_NAME_MARKER in name:
        raise sec_err(
            "INVALID_CONTAINER_NAME",
            "容器名称不能包含系统保留升级备份标记",
            int(HTTPStatus.BAD_REQUEST),
        )
    return name


def validate_standalone_image_ref(raw_image: str, *, hooks: dict[str, Any]) -> str:
    sec_err = hooks["security_error"]
    image = str(raw_image or "").strip()
    if not image or image.startswith("-") or not IMAGE_REF_RE.fullmatch(image):
        raise sec_err(
            "INVALID_IMAGE_REF",
            "镜像名称或标签格式非法",
            int(HTTPStatus.BAD_REQUEST),
        )
    return image


def validate_and_build_standalone_spec(
    backend: Any,
    hooks: dict[str, Any],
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
    privileged: bool = False,
    devices: Any = None,
    confirm_host_privilege: bool = False,
    action_kind: str = "container_create",
    base_body: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any], bool]:
    """Validate standalone container inputs and build a Docker Engine v1.41 create payload."""
    sec_err = hooks["security_error"]
    hp_confirm_err = hooks["host_privilege_confirm_error"]
    is_protected = hooks["is_protected_container_name"]
    assert_not_protected_path = hooks["assert_not_protected_host_path"]
    is_high_risk_mount = hooks["is_high_risk_host_mount"]
    exposure_note = hooks["protected_parent_exposure_note"]

    clean_name = validate_standalone_container_name(name, hooks=hooks)
    clean_image = validate_standalone_image_ref(image, hooks=hooks)

    clean_policy = str(restart_policy or "no").strip() or "no"
    if clean_policy not in VALID_RESTART_POLICIES:
        raise sec_err(
            "INVALID_RESTART_POLICY",
            "重启策略仅允许 no / always / unless-stopped / on-failure",
            int(HTTPStatus.BAD_REQUEST),
        )

    norm_cpu, norm_mem = validate_resource_limits(
        cpu_limit_cores,
        memory_limit_bytes,
        require_at_least_one=False,
        security_error=sec_err,
    )

    host_priv_enabled = backend.host_privilege.is_enabled()
    collector = hooks["new_findings_collector"]()

    clean_net = str(network or "bridge").strip() or "bridge"
    if clean_net.lower().startswith("container:"):
        target_net_ref = clean_net.split(":", 1)[1].strip()
        if is_protected(target_net_ref):
            raise sec_err(
                "PROTECTED_CONTAINER",
                "禁止接入系统核心容器 miot_central 的网络命名空间",
                int(HTTPStatus.FORBIDDEN),
            )
        raise sec_err(
            "INVALID_NETWORK_MODE",
            "单容器向导不支持共享其他容器网络命名空间",
            int(HTTPStatus.BAD_REQUEST),
        )
    if clean_net == "host":
        if not host_priv_enabled:
            raise sec_err(
                "HOST_NETWORK_DENIED",
                "普通模式下禁止使用 host 宿主机网络模式，请改用 bridge 或先开启宿主级权限模式",
                int(HTTPStatus.FORBIDDEN),
            )
        collector.add("host_namespaces", f"{clean_name}: network_mode=host（直接使用宿主机网络栈）", high_risk=True)
    elif clean_net not in ("bridge", "none", "default") and not NAMED_VOLUME_RE.fullmatch(clean_net):
        raise sec_err(
            "INVALID_NETWORK_MODE",
            f"网络名称格式非法: {clean_net}",
            int(HTTPStatus.BAD_REQUEST),
        )

    if not isinstance(privileged, bool):
        raise sec_err("INVALID_FIELD_TYPE", "字段 privileged 必须为布尔值", int(HTTPStatus.BAD_REQUEST))
    if privileged:
        if not host_priv_enabled:
            raise sec_err(
                "PRIVILEGED_CONTAINER_DENIED",
                "普通模式下禁止创建特权容器（privileged=true），请先在 root SSH 批准宿主级权限模式",
                int(HTTPStatus.FORBIDDEN),
            )
        collector.add("privileged", f"{clean_name}: privileged=true（授予宿主机内核级特权模式）", high_risk=True)

    engine_devices: list[dict[str, str]] = []
    if devices is not None:
        if not isinstance(devices, list):
            raise sec_err("INVALID_FIELD_TYPE", "字段 devices 必须为数组", int(HTTPStatus.BAD_REQUEST))
        if len(devices) > 32:
            raise sec_err("INVALID_DEVICE_SPEC", "设备直通数量不能超过 32 项", int(HTTPStatus.BAD_REQUEST))
        if devices and not host_priv_enabled:
            raise sec_err(
                "DEVICE_PASSTHROUGH_DENIED",
                "普通模式下禁止宿主机硬件设备直通，请先开启宿主级权限模式",
                int(HTTPStatus.FORBIDDEN),
            )
        for raw_dev in devices:
            if not isinstance(raw_dev, str):
                raise sec_err("INVALID_DEVICE_SPEC", "设备直通项必须为字符串", int(HTTPStatus.BAD_REQUEST))
            m = DEVICE_SPEC_RE.fullmatch(raw_dev.strip())
            if not m:
                raise sec_err(
                    "INVALID_DEVICE_SPEC",
                    f"设备直通格式非法（应为 /dev/xxx:/dev/xxx[:rwm]）: {raw_dev}",
                    int(HTTPStatus.BAD_REQUEST),
                )
            host_dev, cont_dev, perms = m.group(1), m.group(2), m.group(3) or "rwm"
            assert_not_protected_path(host_dev, backend.sandbox, allow_host_privilege=True)
            engine_devices.append(
                {"PathOnHost": host_dev, "PathInContainer": cont_dev, "CgroupPermissions": perms}
            )
            collector.add("devices", f"{clean_name}: {host_dev} -> {cont_dev} ({perms})", high_risk=True)

    exposed_ports: dict[str, dict[str, Any]] = {}
    port_bindings: dict[str, list[dict[str, str]]] = {}
    if ports is not None:
        if not isinstance(ports, list):
            raise sec_err("INVALID_FIELD_TYPE", "字段 ports 必须为数组", int(HTTPStatus.BAD_REQUEST))
        if len(ports) > 64:
            raise sec_err("INVALID_PORT_SPEC", "端口映射数量不能超过 64 项", int(HTTPStatus.BAD_REQUEST))
        for item in ports:
            if not isinstance(item, dict):
                raise sec_err("INVALID_PORT_SPEC", "端口映射项必须为对象", int(HTTPStatus.BAD_REQUEST))
            raw_cport = item.get("containerPort")
            if isinstance(raw_cport, bool) or not isinstance(raw_cport, int) or not (1 <= raw_cport <= 65535):
                raise sec_err(
                    "INVALID_PORT_SPEC",
                    "容器端口（containerPort）必须为 1–65535 之间的整数",
                    int(HTTPStatus.BAD_REQUEST),
                )
            proto = str(item.get("protocol") or "tcp").strip().lower()
            if proto not in ("tcp", "udp"):
                raise sec_err("INVALID_PORT_SPEC", "端口协议仅允许 tcp 或 udp", int(HTTPStatus.BAD_REQUEST))
            raw_hport = item.get("hostPort")
            host_port_str = ""
            if raw_hport is not None and raw_hport != "":
                if isinstance(raw_hport, bool) or not isinstance(raw_hport, int) or not (1 <= raw_hport <= 65535):
                    raise sec_err(
                        "INVALID_PORT_SPEC",
                        "宿主机端口（hostPort）必须为 1–65535 之间的整数或留空",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                host_port_str = str(raw_hport)
            host_ip = str(item.get("hostIp") or "").strip()
            if host_ip:
                try:
                    ipaddress.ip_address(host_ip)
                except ValueError as exc:
                    raise sec_err(
                        "INVALID_PORT_SPEC",
                        f"宿主机监听地址格式非法: {host_ip}",
                        int(HTTPStatus.BAD_REQUEST),
                    ) from exc
            key = f"{raw_cport}/{proto}"
            exposed_ports[key] = {}
            if clean_net != "host":
                binding: dict[str, str] = {"HostPort": host_port_str}
                if host_ip:
                    binding["HostIp"] = host_ip
                port_bindings.setdefault(key, []).append(binding)

    env_list: list[str] = []
    if env is not None:
        if not isinstance(env, list):
            raise sec_err("INVALID_FIELD_TYPE", "字段 env 必须为数组", int(HTTPStatus.BAD_REQUEST))
        if len(env) > 256:
            raise sec_err("INVALID_ENV_SPEC", "环境变量数量不能超过 256 项", int(HTTPStatus.BAD_REQUEST))
        for item in env:
            if isinstance(item, dict):
                ekey = str(item.get("key") or "").strip()
                eval_raw = item.get("value")
                eval_str = "" if eval_raw is None else str(eval_raw)
            elif isinstance(item, str) and "=" in item:
                ekey, eval_str = item.split("=", 1)
                ekey = ekey.strip()
            else:
                raise sec_err(
                    "INVALID_ENV_SPEC",
                    "环境变量项须为 {key, value} 对象或 KEY=VALUE 字符串",
                    int(HTTPStatus.BAD_REQUEST),
                )
            if not ekey or not ENV_KEY_RE.fullmatch(ekey):
                raise sec_err("INVALID_ENV_SPEC", f"环境变量名称非法: {ekey}", int(HTTPStatus.BAD_REQUEST))
            if "\x00" in eval_str:
                raise sec_err("INVALID_ENV_SPEC", f"环境变量 {ekey} 包含非法 NUL 字符", int(HTTPStatus.BAD_REQUEST))
            env_list.append(f"{ekey}={eval_str}")

    engine_mounts: list[dict[str, Any]] = []
    seen_targets: set[str] = set()
    if mounts is not None:
        if not isinstance(mounts, list):
            raise sec_err("INVALID_FIELD_TYPE", "字段 mounts 必须为数组", int(HTTPStatus.BAD_REQUEST))
        if len(mounts) > 64:
            raise sec_err("INVALID_VOLUME_SPEC", "挂载条目数量不能超过 64 项", int(HTTPStatus.BAD_REQUEST))
        for item in mounts:
            if not isinstance(item, dict):
                raise sec_err("INVALID_VOLUME_SPEC", "挂载项必须为对象", int(HTTPStatus.BAD_REQUEST))
            m_type = str(item.get("type") or "bind").strip().lower()
            if m_type not in ("bind", "volume"):
                raise sec_err("INVALID_VOLUME_SPEC", "挂载类型仅支持 bind 或 volume", int(HTTPStatus.BAD_REQUEST))
            raw_source = item.get("source")
            raw_target = item.get("target")
            read_only = item.get("readOnly", False)
            if not isinstance(read_only, bool):
                raise sec_err("INVALID_FIELD_TYPE", "挂载 readOnly 必须为布尔值", int(HTTPStatus.BAD_REQUEST))
            if not isinstance(raw_target, str) or not raw_target.strip() or not raw_target.startswith("/") or any(
                ord(c) < 32 or ord(c) == 127 for c in raw_target
            ):
                raise sec_err(
                    "INVALID_VOLUME_SPEC",
                    "容器内挂载目标路径必须为合法 POSIX 绝对路径",
                    int(HTTPStatus.BAD_REQUEST),
                )
            norm_target = posixpath.normpath(raw_target.strip())
            if norm_target in seen_targets:
                raise sec_err("INVALID_VOLUME_SPEC", f"容器内挂载目标路径重复: {norm_target}", int(HTTPStatus.BAD_REQUEST))
            seen_targets.add(norm_target)

            if m_type == "volume":
                vol_name = str(raw_source or "").strip()
                if not vol_name or not NAMED_VOLUME_RE.fullmatch(vol_name):
                    raise sec_err("INVALID_VOLUME_SPEC", f"命名卷名称格式非法: {vol_name}", int(HTTPStatus.BAD_REQUEST))
                engine_mounts.append(
                    {"Type": "volume", "Source": vol_name, "Target": norm_target, "ReadOnly": read_only}
                )
            else:
                if not isinstance(raw_source, str) or not raw_source.strip():
                    raise sec_err(
                        "INVALID_VOLUME_SPEC",
                        "宿主机绑定挂载必须提供有效的 source 路径",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                resolved_paths: set[str] = set()
                norm_host = assert_not_protected_path(
                    raw_source.strip(),
                    backend.sandbox,
                    allow_host_privilege=host_priv_enabled,
                    resolved_paths=resolved_paths,
                )
                try:
                    _norm_logical, host_resolved = backend.sandbox.normalize_logical_and_host_path(raw_source.strip())
                    bind_source = host_resolved.as_posix()
                except sec_err as exc:
                    if not host_priv_enabled:
                        raise sec_err(
                            "SYSTEM_MOUNT_DENIED",
                            f"普通模式下禁止挂载数据池目录之外的宿主机路径: {exc.message}",
                            int(HTTPStatus.FORBIDDEN),
                        ) from exc
                    bind_source = norm_host
                    note = next(
                        (n for p in sorted(resolved_paths | {norm_host}) if (n := exposure_note(p))),
                        "",
                    )
                    collector.add(
                        "host_bind_mounts",
                        f"{clean_name}: {norm_host} -> {norm_target}{':ro' if read_only else ''}{note}",
                        high_risk=any(
                            is_high_risk_mount(path, owner_id=backend.sandbox.owner_id)
                            for path in resolved_paths | {norm_host}
                        ),
                    )
                engine_mounts.append(
                    {
                        "Type": "bind",
                        "Source": bind_source,
                        "Target": norm_target,
                        "ReadOnly": read_only,
                        "BindOptions": {"CreateMountpoint": False},
                    }
                )

    findings = collector.to_list()
    if findings:
        if not confirm_host_privilege:
            raise hp_confirm_err(
                f"容器 {clean_name} 包含宿主级高权限配置，请核对风险列表并确认后继续",
                findings=findings,
                action_kind=action_kind,
                extra={"containerName": clean_name},
            )
        if not backend.host_privilege.is_enabled():
            raise sec_err(
                "HOST_PRIVILEGE_REQUIRED",
                "执行前宿主级权限模式已撤销或未启用，已中止操作",
                int(HTTPStatus.FORBIDDEN),
            )

    create_body: dict[str, Any] = copy.deepcopy(base_body) if isinstance(base_body, dict) else {}
    create_body["Image"] = clean_image
    if env is not None:
        if env_list:
            create_body["Env"] = env_list
        else:
            create_body.pop("Env", None)
    if ports is not None:
        if exposed_ports and clean_net != "host":
            create_body["ExposedPorts"] = exposed_ports
        else:
            create_body.pop("ExposedPorts", None)

    host_cfg = create_body.get("HostConfig")
    if not isinstance(host_cfg, dict):
        host_cfg = {}
        create_body["HostConfig"] = host_cfg
    host_cfg["RestartPolicy"] = {"Name": clean_policy, "MaximumRetryCount": 0}
    host_cfg["NetworkMode"] = clean_net
    host_cfg["Privileged"] = privileged
    if ports is not None:
        if port_bindings and clean_net != "host":
            host_cfg["PortBindings"] = port_bindings
        else:
            host_cfg.pop("PortBindings", None)
    if mounts is not None:
        host_cfg.pop("Binds", None)
        if engine_mounts:
            host_cfg["Mounts"] = engine_mounts
        else:
            host_cfg.pop("Mounts", None)
    if devices is not None:
        if engine_devices:
            host_cfg["Devices"] = engine_devices
        else:
            host_cfg.pop("Devices", None)
    if norm_cpu is not None:
        host_cfg["NanoCpus"] = int(round(norm_cpu * 1_000_000_000)) if norm_cpu > 0 else 0
    if norm_mem is not None:
        host_cfg["Memory"] = norm_mem
        host_cfg["MemorySwap"] = norm_mem if norm_mem > 0 else 0

    if clean_net in ("host", "none"):
        create_body.pop("NetworkingConfig", None)
    elif clean_net not in ("bridge", "default"):
        create_body["NetworkingConfig"] = {"EndpointsConfig": {clean_net: {}}}

    return clean_name, create_body, bool(findings)


def assert_standalone_container_scope(
    old_inspect: dict[str, Any],
    cleaned_ref: str,
    *,
    hooks: dict[str, Any],
    action_label: str = "编辑重建",
) -> tuple[str, str]:
    sec_err = hooks["security_error"]
    is_protected = hooks["is_protected_container_name"]
    container_name = str(old_inspect.get("Name") or "").strip().lstrip("/") or cleaned_ref
    old_cid = str(old_inspect.get("Id") or "").strip()
    old_cfg = old_inspect.get("Config") or {}
    labels = old_cfg.get("Labels") if isinstance(old_cfg.get("Labels"), dict) else {}

    if is_protected(container_name) or is_protected(cleaned_ref):
        raise sec_err(
            "PROTECTED_CONTAINER",
            f"系统核心守护容器 miot_central 受保护，禁止{action_label}",
            int(HTTPStatus.FORBIDDEN),
        )
    managed_hub = (
        str(labels.get(MANAGED_CONTAINER_LABEL_KEY) or "").strip().lower() == "true"
        or str(labels.get("io.xiaomi.pluginhub.managed") or "").strip().lower() == "true"
    )
    if managed_hub:
        raise sec_err(
            "MANAGED_PLUGIN_CONTAINER",
            f"容器 {container_name} 由插件托管，请前往对应插件工作台管理",
            int(HTTPStatus.FORBIDDEN),
        )
    if BACKUP_NAME_MARKER in container_name:
        raise sec_err(
            "UPGRADE_BACKUP_CONTAINER",
            f"容器 {container_name} 为升级备份残留容器，请通过顶部「未完成升级恢复」横幅处理",
            int(HTTPStatus.CONFLICT),
        )
    compose_project = str(labels.get("com.docker.compose.project") or "").strip()
    if compose_project:
        raise sec_err(
            "COMPOSE_CONTAINER_UNSUPPORTED",
            f"容器 {container_name} 属于 Compose 编排栈「{compose_project}」，请在「Compose 编排」页管理",
            int(HTTPStatus.CONFLICT),
        )
    return container_name, old_cid


def extract_exportable_container_config(
    inspect_data: dict[str, Any],
    image_inspect: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Extract a sanitized, exportable single-container config free of ephemeral runtime IDs."""
    cfg = inspect_data.get("Config") if isinstance(inspect_data.get("Config"), dict) else {}
    hc = inspect_data.get("HostConfig") if isinstance(inspect_data.get("HostConfig"), dict) else {}
    img_cfg = (
        image_inspect.get("Config")
        if isinstance(image_inspect, dict) and isinstance(image_inspect.get("Config"), dict)
        else None
    )

    name = str(inspect_data.get("Name") or "").strip().lstrip("/")
    image = str(cfg.get("Image") or "").strip()
    raw_policy = str((hc.get("RestartPolicy") or {}).get("Name") or "no").strip()
    restart_policy = raw_policy if raw_policy in VALID_RESTART_POLICIES else "no"
    raw_net = str(hc.get("NetworkMode") or "bridge").strip() or "bridge"
    network = "bridge" if raw_net == "default" else raw_net

    ports: list[dict[str, Any]] = []
    raw_bindings = hc.get("PortBindings")
    if isinstance(raw_bindings, dict):
        for key, entries in sorted(raw_bindings.items()):
            parts = str(key).split("/", 1)
            try:
                cport = int(parts[0])
            except ValueError:
                continue
            proto = parts[1].lower() if len(parts) > 1 and parts[1].lower() in ("tcp", "udp") else "tcp"
            if isinstance(entries, list) and entries:
                for b in entries:
                    if not isinstance(b, dict):
                        continue
                    hport_raw = str(b.get("HostPort") or "").strip()
                    hport: int | None = None
                    if hport_raw:
                        try:
                            hport = int(hport_raw)
                        except ValueError:
                            hport = None
                    hip = str(b.get("HostIp") or "").strip()
                    entry: dict[str, Any] = {"containerPort": cport, "protocol": proto}
                    if hport is not None:
                        entry["hostPort"] = hport
                    if hip and hip not in ("0.0.0.0", "::"):
                        entry["hostIp"] = hip
                    ports.append(entry)
            else:
                ports.append({"containerPort": cport, "protocol": proto})

    mounts: list[dict[str, Any]] = []
    seen_targets: set[str] = set()
    raw_hc_mounts = hc.get("Mounts")
    if isinstance(raw_hc_mounts, list):
        for m in raw_hc_mounts:
            if not isinstance(m, dict):
                continue
            m_type = str(m.get("Type") or "").strip().lower()
            src = str(m.get("Source") or "").strip()
            tgt = str(m.get("Target") or "").strip()
            if m_type not in ("bind", "volume") or not src or not tgt or tgt in seen_targets:
                continue
            seen_targets.add(tgt)
            mounts.append({"type": m_type, "source": src, "target": tgt, "readOnly": bool(m.get("ReadOnly"))})
    raw_binds = hc.get("Binds")
    if isinstance(raw_binds, list):
        for raw_bind in raw_binds:
            if not isinstance(raw_bind, str):
                continue
            b_parts = raw_bind.split(":")
            if len(b_parts) < 2:
                continue
            src, tgt = b_parts[0].strip(), b_parts[1].strip()
            if not src or not tgt or tgt in seen_targets:
                continue
            opts = [tok.strip().lower() for tok in ":".join(b_parts[2:]).split(",") if tok.strip()] if len(b_parts) >= 3 else []
            m_type = "bind" if src.startswith("/") else "volume"
            seen_targets.add(tgt)
            mounts.append({"type": m_type, "source": src, "target": tgt, "readOnly": "ro" in opts})

    env_out: list[dict[str, str]] = []
    img_env_set = set(str(e) for e in (img_cfg.get("Env") or []) if isinstance(e, str)) if img_cfg else set()
    for raw_e in cfg.get("Env") or []:
        if not isinstance(raw_e, str) or "=" not in raw_e:
            continue
        if img_env_set and raw_e in img_env_set:
            continue
        ek, ev = raw_e.split("=", 1)
        if ek:
            env_out.append({"key": ek, "value": ev})

    raw_nano = hc.get("NanoCpus")
    cpu_cores = (
        round(float(raw_nano) / 1_000_000_000.0, 4)
        if isinstance(raw_nano, (int, float)) and not isinstance(raw_nano, bool) and raw_nano > 0
        else 0
    )
    raw_mem = hc.get("Memory")
    mem_bytes = (
        int(raw_mem)
        if isinstance(raw_mem, (int, float)) and not isinstance(raw_mem, bool) and raw_mem > 0
        else 0
    )

    devices_out: list[str] = []
    for dev in hc.get("Devices") or []:
        if isinstance(dev, dict):
            hp = str(dev.get("PathOnHost") or "").strip()
            cp = str(dev.get("PathInContainer") or "").strip()
            perms = str(dev.get("CgroupPermissions") or "rwm").strip() or "rwm"
            if hp and cp:
                devices_out.append(f"{hp}:{cp}:{perms}")

    return {
        "schemaVersion": 1,
        "kind": "dockerctl.container-config",
        "name": name,
        "image": image,
        "restartPolicy": restart_policy,
        "network": network,
        "ports": ports,
        "mounts": mounts,
        "env": env_out,
        "cpuLimitCores": cpu_cores,
        "memoryLimitBytes": mem_bytes,
        "privileged": bool(hc.get("Privileged")),
        "devices": devices_out,
    }

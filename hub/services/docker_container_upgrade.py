"""Docker Engine Unix socket client, lossless recreate builder, and healthcheck verifier."""

from __future__ import annotations

import copy
import http.client
import json
import posixpath
import re
import socket
import urllib.parse
from http import HTTPStatus
from pathlib import Path
from typing import Any
from collections.abc import Callable, Collection

from ..security import SecurityBoundaryError

DOCKER_ENGINE_API_VERSION = "v1.41"
DEFAULT_DOCKER_SOCKET_CANDIDATES: tuple[str, ...] = ("/var/run/docker.sock", "/run/docker.sock")
HEALTHCHECK_WAIT_MIN_SEC = 60.0
HEALTHCHECK_WAIT_MAX_SEC = 600.0
NO_HEALTHCHECK_STABILITY_SEC = 15.0
UPGRADE_POLL_INTERVAL_SEC = 1.0
BACKUP_NAME_MARKER = "-upgrade-bak-"
UPGRADE_TX_ID_RE = re.compile(r"^dk-upg-[0-9a-f]{12}$")

UPGRADE_VOLUME_NON_ROLLBACK_WARNING = (
    "注意：升级失败回滚仅恢复原容器与旧镜像，不会回滚新容器在启动期间对挂载卷（Volume / Bind Mount）"
    "或数据库已写入的数据变更。建议先备份重要数据后再升级。"
)
HIGH_RISK_UPGRADE_WARNING = (
    "检测到该容器当前启用了宿主级高权限能力（如 Docker Socket、特权模式、宿主机命名空间或敏感路径挂载）。"
    "原地升级将沿用现有容器配置，不会更改或收敛这些权限；请核对以下风险项并确认继续。"
)


class DockerEngineApiError(RuntimeError):
    """HTTP error returned by the Docker Engine Unix socket API."""

    def __init__(self, status: int, message: str, path: str) -> None:
        super().__init__(message or f"Docker Engine API error ({status})")
        self.status = int(status)
        self.message = str(message or "")
        self.path = str(path or "")


class ContainerUpgradeConfirmationRequired(SecurityBoundaryError):
    """409 confirmation prompt carrying container high-risk capabilities and non-rollback warning."""

    def __init__(
        self,
        message: str,
        *,
        container_id: str,
        container_name: str,
        target_image: str,
        findings: list[dict[str, Any]],
        warning: str = HIGH_RISK_UPGRADE_WARNING,
        volume_warning: str = UPGRADE_VOLUME_NON_ROLLBACK_WARNING,
    ) -> None:
        super().__init__(
            "UPGRADE_HIGH_RISK_CONFIRM_REQUIRED",
            message,
            int(HTTPStatus.CONFLICT),
        )
        self.container_id = container_id
        self.container_name = container_name
        self.target_image = target_image
        self.findings = copy.deepcopy(findings)
        self.warning = warning
        self.volume_warning = volume_warning

    def to_details(self) -> dict[str, Any]:
        return {
            "containerId": self.container_id,
            "containerName": self.container_name,
            "targetImage": self.target_image,
            "findings": copy.deepcopy(self.findings),
            "warning": self.warning,
            "volumeWarning": self.volume_warning,
        }

    def to_payload(self) -> dict[str, Any]:
        return {
            "ok": False,
            "errorCode": self.code,
            "error": self.message,
            **self.to_details(),
        }


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: str, timeout: float = 30.0) -> None:
        super().__init__("localhost", timeout=timeout)
        self.socket_path = socket_path

    def connect(self) -> None:
        af_unix = getattr(socket, "AF_UNIX", None)
        if af_unix is None:
            raise OSError("AF_UNIX socket is unavailable on this platform")
        sock = socket.socket(af_unix, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect(self.socket_path)
        except Exception:
            sock.close()
            raise
        self.sock = sock


def classify_engine_api_error(
    exc: DockerEngineApiError,
    default_code: str = "DOCKER_ENGINE_ERROR",
) -> SecurityBoundaryError:
    low = (exc.message or "").lower()
    if exc.status == int(HTTPStatus.NOT_FOUND):
        if "/images/" in exc.path or "no such image" in low:
            return SecurityBoundaryError(
                "IMAGE_NOT_FOUND",
                "本地未找到目标镜像，请确认镜像名称与标签是否正确",
                int(HTTPStatus.NOT_FOUND),
            )
        if "/networks/" in exc.path or "network" in low and "not found" in low:
            return SecurityBoundaryError(
                "NETWORK_NOT_FOUND",
                "未找到原容器关联的 Docker 网络",
                int(HTTPStatus.NOT_FOUND),
            )
        return SecurityBoundaryError(
            "CONTAINER_NOT_FOUND",
            "未找到目标容器，可能已被外部删除或重命名",
            int(HTTPStatus.NOT_FOUND),
        )
    if "address already in use" in low or "port is already allocated" in low or "bind:" in low:
        return SecurityBoundaryError(
            "PORT_CONFLICT",
            "容器端口已被宿主机其他服务占用，请确认端口未被占用后重试",
            int(HTTPStatus.CONFLICT),
        )
    if exc.status == int(HTTPStatus.CONFLICT) and (
        "already in use" in low or "conflict" in low and "name" in low
    ):
        return SecurityBoundaryError(
            "CONTAINER_NAME_CONFLICT",
            "目标容器名称或备份名称已存在冲突，请先清理冲突容器或重试",
            int(HTTPStatus.CONFLICT),
        )
    if "permission denied" in low:
        return SecurityBoundaryError(
            "MOUNT_PERMISSION_DENIED",
            "容器挂载目录或守护进程权限受限，请检查路径权限",
            int(HTTPStatus.FORBIDDEN),
        )
    if "error gathering device information" in low or "no such file or directory" in low:
        return SecurityBoundaryError(
            "CONTAINER_DEPENDENCY_MISSING",
            f"原容器依赖的宿主机设备或挂载路径不存在：{exc.message}" if exc.message else "原容器依赖的宿主机设备或路径不存在",
            int(HTTPStatus.CONFLICT),
        )
    status = exc.status if 400 <= exc.status < 600 else int(HTTPStatus.BAD_GATEWAY)
    msg = f"Docker 引擎操作失败：{exc.message}" if exc.message else "Docker 引擎拒绝了该操作"
    return SecurityBoundaryError(default_code, msg, status)


class DockerEngineClient:
    """Thin Docker Engine Unix socket client (API v1.41) with injectable transport for tests."""

    def __init__(
        self,
        socket_path: str | Path | None = None,
        *,
        socket_candidates: tuple[str, ...] = DEFAULT_DOCKER_SOCKET_CANDIDATES,
        api_version: str = DOCKER_ENGINE_API_VERSION,
        timeout_sec: float = 30.0,
    ) -> None:
        self._explicit_socket_path = str(socket_path) if socket_path is not None else None
        self.socket_candidates = tuple(socket_candidates)
        self.api_version = api_version.strip("/") or DOCKER_ENGINE_API_VERSION
        self.timeout_sec = float(timeout_sec)

    def _resolve_socket_path(self) -> str:
        if self._explicit_socket_path is not None:
            return self._explicit_socket_path
        for candidate in self.socket_candidates:
            if Path(candidate).exists():
                return candidate
        raise SecurityBoundaryError(
            "DAEMON_UNAVAILABLE",
            "未检测到 Docker Engine Socket，请确认 Docker 守护进程运行正常",
            int(HTTPStatus.SERVICE_UNAVAILABLE),
        )

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        accepted_statuses: tuple[int, ...] = (200,),
        timeout_sec: float | None = None,
    ) -> Any:
        sock_path = self._resolve_socket_path()
        effective_timeout = self.timeout_sec if timeout_sec is None else float(timeout_sec)
        full_path = f"/{self.api_version}{path}"
        payload_bytes: bytes | None = None
        headers: dict[str, str] = {"Accept": "application/json"}
        if body is not None:
            payload_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"

        conn = _UnixHTTPConnection(sock_path, timeout=effective_timeout)
        try:
            conn.request(method, full_path, body=payload_bytes, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
        except TimeoutError as exc:
            raise SecurityBoundaryError(
                "DAEMON_TIMEOUT",
                "等待 Docker 守护进程响应超时，请稍后重试",
                int(HTTPStatus.GATEWAY_TIMEOUT),
            ) from exc
        except (OSError, http.client.HTTPException) as exc:
            raise SecurityBoundaryError(
                "DAEMON_UNAVAILABLE",
                "当前无法连接 Docker Engine Socket，请确认 Docker 服务运行正常",
                int(HTTPStatus.SERVICE_UNAVAILABLE),
            ) from exc
        finally:
            conn.close()

        parsed: Any = None
        if raw:
            try:
                parsed = json.loads(raw.decode("utf-8", errors="replace"))
            except ValueError:
                parsed = None

        if resp.status not in accepted_statuses:
            msg = ""
            if isinstance(parsed, dict) and isinstance(parsed.get("message"), str):
                msg = parsed["message"].strip()
            elif raw:
                msg = raw.decode("utf-8", errors="replace").strip()[:300]
            raise DockerEngineApiError(resp.status, msg, path)
        return parsed

    def inspect_container(self, ref: str) -> dict[str, Any]:
        quoted = urllib.parse.quote(ref.strip().lstrip("/"), safe="")
        data = self._request_json("GET", f"/containers/{quoted}/json", accepted_statuses=(200,))
        if not isinstance(data, dict):
            raise DockerEngineApiError(502, "Invalid container inspect payload", f"/containers/{quoted}/json")
        return data

    def inspect_image(self, ref: str) -> dict[str, Any]:
        quoted = urllib.parse.quote(ref.strip(), safe="")
        data = self._request_json("GET", f"/images/{quoted}/json", accepted_statuses=(200,))
        if not isinstance(data, dict):
            raise DockerEngineApiError(502, "Invalid image inspect payload", f"/images/{quoted}/json")
        return data

    def stop_container(self, cid: str, timeout_sec: int = 15) -> None:
        quoted = urllib.parse.quote(cid.strip(), safe="")
        wait_s = max(1, int(timeout_sec))
        self._request_json(
            "POST",
            f"/containers/{quoted}/stop?t={wait_s}",
            accepted_statuses=(204, 304),
            timeout_sec=max(self.timeout_sec, float(wait_s) + 15.0),
        )

    def rename_container(self, cid: str, new_name: str) -> None:
        quoted = urllib.parse.quote(cid.strip(), safe="")
        name_q = urllib.parse.quote(new_name.strip().lstrip("/"), safe="")
        self._request_json(
            "POST",
            f"/containers/{quoted}/rename?name={name_q}",
            accepted_statuses=(204,),
        )

    def create_container(self, name: str, body: dict[str, Any]) -> str:
        name_q = urllib.parse.quote(name.strip().lstrip("/"), safe="")
        data = self._request_json(
            "POST",
            f"/containers/create?name={name_q}",
            body=body,
            accepted_statuses=(201,),
        )
        new_id = str((data or {}).get("Id") or "").strip()
        if not new_id:
            raise DockerEngineApiError(502, "Docker create returned empty container Id", "/containers/create")
        return new_id

    def connect_network(self, network: str, container_id: str, endpoint_config: dict[str, Any]) -> None:
        net_q = urllib.parse.quote(network.strip(), safe="")
        payload: dict[str, Any] = {"Container": container_id}
        if endpoint_config:
            payload["EndpointConfig"] = endpoint_config
        self._request_json(
            "POST",
            f"/networks/{net_q}/connect",
            body=payload,
            accepted_statuses=(200, 204),
        )

    def start_container(self, cid: str) -> None:
        quoted = urllib.parse.quote(cid.strip(), safe="")
        self._request_json(
            "POST",
            f"/containers/{quoted}/start",
            accepted_statuses=(204, 304),
        )

    def remove_container(self, cid: str, *, force: bool = True) -> None:
        # Always pass v=0 so anonymous/named volumes are never deleted during upgrade or rollback.
        quoted = urllib.parse.quote(cid.strip(), safe="")
        force_q = "1" if force else "0"
        self._request_json(
            "DELETE",
            f"/containers/{quoted}?force={force_q}&v=0",
            accepted_statuses=(204,),
        )


def _split_bind_spec(raw_bind: str) -> tuple[str, str, list[str]]:
    """Split a Docker Bind string (`src:dst[:opts]`) without mutating bind semantics."""
    text = str(raw_bind or "").strip()
    parts = text.split(":")
    if len(parts) < 2:
        return text, "", []
    src = parts[0].strip()
    dst = parts[1].strip()
    opts = [tok.strip() for tok in ":".join(parts[2:]).split(",") if tok.strip()] if len(parts) >= 3 else []
    return src, dst, opts


def collect_container_upgrade_risk_findings(
    container_inspect: dict[str, Any],
    *,
    collector: Any,
    is_high_risk_host_mount_fn: Callable[..., bool],
    allowed_caps: Collection[str],
    dangerous_caps: Collection[str],
    host_affecting_bind_modes: Collection[str],
    owner_id: str,
) -> list[dict[str, Any]]:
    """Inspect an existing container's HostConfig for host-privileged capabilities."""
    hc = container_inspect.get("HostConfig")
    if not isinstance(hc, dict):
        return []

    if hc.get("Privileged") is True:
        collector.add(
            "privileged",
            "privileged=true（容器保留宿主机内核级特权模式）",
            high_risk=True,
        )

    ns_checks = (
        ("NetworkMode", "network_mode=host"),
        ("PidMode", "pid=host"),
        ("IpcMode", "ipc=host"),
        ("UTSMode", "uts=host"),
        ("UsernsMode", "userns_mode=host"),
    )
    for field_name, label in ns_checks:
        val = str(hc.get(field_name) or "").strip()
        if val == "host" or val.startswith("host:"):
            collector.add("host_namespace", label, high_risk=True)

    devices = hc.get("Devices")
    if isinstance(devices, list):
        for dev in devices:
            if isinstance(dev, dict):
                host_dev = str(dev.get("PathOnHost") or "").strip()
                c_dev = str(dev.get("PathInContainer") or "").strip()
                perm = str(dev.get("CgroupPermissions") or "").strip()
                desc = f"{host_dev}:{c_dev}" if c_dev else host_dev
                if perm:
                    desc = f"{desc}:{perm}"
                if desc:
                    collector.add("host_devices", f"设备直通 {desc}", high_risk=True)
            elif isinstance(dev, str) and dev.strip():
                collector.add("host_devices", f"设备直通 {dev.strip()}", high_risk=True)

    allowed_set = {str(c).upper() for c in allowed_caps}
    dangerous_set = {str(c).upper() for c in dangerous_caps}
    cap_add = hc.get("CapAdd")
    if isinstance(cap_add, list):
        for raw_cap in cap_add:
            cap_str = str(raw_cap or "").strip()
            norm_cap = cap_str.upper().removeprefix("CAP_")
            if not norm_cap:
                continue
            if norm_cap in dangerous_set or norm_cap not in allowed_set:
                collector.add(
                    "kernel_capabilities_and_security",
                    f"保留内核能力 CapAdd={cap_str}",
                    high_risk=True,
                )

    sec_opt = hc.get("SecurityOpt")
    if isinstance(sec_opt, list):
        for raw_opt in sec_opt:
            opt = str(raw_opt or "").strip()
            low_opt = opt.lower()
            if "unconfined" in low_opt or "label=disable" in low_opt or "label:disable" in low_opt:
                collector.add(
                    "kernel_capabilities_and_security",
                    f"放宽安全策略 SecurityOpt={opt}",
                    high_risk=True,
                )

    binds = hc.get("Binds")
    if isinstance(binds, list):
        for raw_bind in binds:
            if not isinstance(raw_bind, str):
                continue
            src, _dst, mode_tokens = _split_bind_spec(raw_bind)
            if not src.startswith("/"):
                continue
            norm_src = posixpath.normpath(src)
            if is_high_risk_host_mount_fn(norm_src, mode_tokens=mode_tokens, owner_id=owner_id):
                collector.add("host_bind_mounts", f"宿主机路径挂载：{raw_bind}", high_risk=True)

    hc_mounts = hc.get("Mounts")
    if isinstance(hc_mounts, list):
        for m in hc_mounts:
            if not isinstance(m, dict) or str(m.get("Type") or "").lower() != "bind":
                continue
            src = str(m.get("Source") or "").strip()
            dst = str(m.get("Target") or "").strip()
            if not src.startswith("/"):
                continue
            norm_src = posixpath.normpath(src)
            bind_opts = m.get("BindOptions") if isinstance(m.get("BindOptions"), dict) else {}
            prop = str(bind_opts.get("Propagation") or "").strip()
            mode_tokens = [prop] if prop and prop in host_affecting_bind_modes else []
            if is_high_risk_host_mount_fn(norm_src, mode_tokens=mode_tokens, owner_id=owner_id):
                label = f"{src} -> {dst}" if dst else src
                collector.add("host_bind_mounts", f"宿主机路径挂载：{label}", high_risk=True)

    return collector.to_list()


def _sanitize_endpoint_config(raw_ep: Any, *, old_id: str, old_short: str) -> dict[str, Any]:
    """Keep user-configured network endpoint settings while stripping container-specific state."""
    if not isinstance(raw_ep, dict):
        return {}
    cleaned: dict[str, Any] = {}

    raw_ipam = raw_ep.get("IPAMConfig")
    if isinstance(raw_ipam, dict):
        ipam: dict[str, Any] = {}
        for key in ("IPv4Address", "IPv6Address"):
            val = str(raw_ipam.get(key) or "").strip()
            if val:
                ipam[key] = val
        local_ips = raw_ipam.get("LinkLocalIPs")
        if isinstance(local_ips, list) and local_ips:
            ipam["LinkLocalIPs"] = [str(ip) for ip in local_ips if str(ip).strip()]
        if ipam:
            cleaned["IPAMConfig"] = ipam

    raw_links = raw_ep.get("Links")
    if isinstance(raw_links, list) and raw_links:
        cleaned["Links"] = copy.deepcopy(raw_links)

    raw_aliases = raw_ep.get("Aliases")
    if isinstance(raw_aliases, list):
        aliases = [
            str(alias)
            for alias in raw_aliases
            if str(alias).strip() and str(alias) not in (old_id, old_short)
        ]
        if aliases:
            cleaned["Aliases"] = aliases

    raw_driver_opts = raw_ep.get("DriverOpts")
    if isinstance(raw_driver_opts, dict) and raw_driver_opts:
        cleaned["DriverOpts"] = copy.deepcopy(raw_driver_opts)

    return cleaned


def _resolve_primary_network(
    net_mode: str,
    networks_map: dict[str, Any],
) -> tuple[str | None, list[str]]:
    if not networks_map:
        return None, []
    names = list(networks_map.keys())
    primary: str | None = None
    if net_mode in networks_map:
        primary = net_mode
    elif net_mode == "default" and "bridge" in networks_map:
        primary = "bridge"
    else:
        for net_name, net_cfg in networks_map.items():
            if isinstance(net_cfg, dict) and str(net_cfg.get("NetworkID") or "") == net_mode:
                primary = net_name
                break
    if primary is None:
        primary = names[0]
    others = [name for name in names if name != primary]
    return primary, others


def build_recreate_spec(
    old_inspect: dict[str, Any],
    old_image_inspect: dict[str, Any] | None,
    target_image_ref: str,
) -> tuple[dict[str, Any], list[tuple[str, dict[str, Any]]]]:
    """Build a Docker Engine v1.41 `/containers/create` payload plus extra networks to connect."""
    old_id = str(old_inspect.get("Id") or "").strip()
    old_short = old_id[:12]
    old_cfg = copy.deepcopy(old_inspect.get("Config") or {})
    host_cfg = copy.deepcopy(old_inspect.get("HostConfig") or {})
    old_img_cfg = (
        copy.deepcopy(old_image_inspect.get("Config") or {})
        if isinstance(old_image_inspect, dict)
        else None
    )

    net_mode = str(host_cfg.get("NetworkMode") or "default").strip() or "default"
    is_container_net = net_mode.startswith("container:")
    is_shared_net = net_mode == "host" or is_container_net

    create_body: dict[str, Any] = {"Image": target_image_ref}

    for bool_key in (
        "AttachStdin",
        "AttachStdout",
        "AttachStderr",
        "Tty",
        "OpenStdin",
        "StdinOnce",
        "NetworkDisabled",
        "ArgsEscaped",
    ):
        if bool_key in old_cfg and old_cfg[bool_key] is not None:
            create_body[bool_key] = copy.deepcopy(old_cfg[bool_key])

    if not is_shared_net:
        hostname = str(old_cfg.get("Hostname") or "").strip()
        if hostname and hostname != old_short:
            create_body["Hostname"] = hostname
        domainname = str(old_cfg.get("Domainname") or "").strip()
        if domainname:
            create_body["Domainname"] = domainname
        if net_mode != "none":
            mac = str(old_cfg.get("MacAddress") or "").strip()
            if mac:
                create_body["MacAddress"] = mac

    for override_key in (
        "User",
        "WorkingDir",
        "Entrypoint",
        "Cmd",
        "Healthcheck",
        "StopSignal",
        "StopTimeout",
        "Shell",
    ):
        val = old_cfg.get(override_key)
        if val is None:
            continue
        if old_img_cfg is None or val != old_img_cfg.get(override_key):
            create_body[override_key] = copy.deepcopy(val)

    old_env = old_cfg.get("Env")
    if isinstance(old_env, list):
        if old_img_cfg is None:
            if old_env:
                create_body["Env"] = copy.deepcopy(old_env)
        else:
            img_env_set = set(str(e) for e in (old_img_cfg.get("Env") or []) if isinstance(e, str))
            kept_env = [str(e) for e in old_env if isinstance(e, str) and e not in img_env_set]
            if kept_env:
                create_body["Env"] = kept_env

    old_labels = old_cfg.get("Labels")
    if isinstance(old_labels, dict):
        if old_img_cfg is None:
            if old_labels:
                create_body["Labels"] = copy.deepcopy(old_labels)
        else:
            img_labels = old_img_cfg.get("Labels") or {}
            kept_labels = {
                str(k): str(v)
                for k, v in old_labels.items()
                if k not in img_labels or img_labels.get(k) != v
            }
            if kept_labels:
                create_body["Labels"] = kept_labels

    if not is_container_net:
        exposed: dict[str, Any] = {}
        old_exposed = old_cfg.get("ExposedPorts")
        img_exposed = (old_img_cfg.get("ExposedPorts") or {}) if old_img_cfg is not None else {}
        if isinstance(old_exposed, dict):
            for port_key, port_val in old_exposed.items():
                if old_img_cfg is None or port_key not in img_exposed:
                    exposed[str(port_key)] = copy.deepcopy(port_val) if isinstance(port_val, dict) else {}
        port_bindings = host_cfg.get("PortBindings")
        if isinstance(port_bindings, dict):
            for port_key in port_bindings:
                exposed.setdefault(str(port_key), {})
        if exposed:
            create_body["ExposedPorts"] = exposed

    old_volumes = old_cfg.get("Volumes")
    if isinstance(old_volumes, dict):
        img_volumes = (old_img_cfg.get("Volumes") or {}) if old_img_cfg is not None else {}
        kept_volumes = {
            str(k): (copy.deepcopy(v) if isinstance(v, dict) else {})
            for k, v in old_volumes.items()
            if old_img_cfg is None or k not in img_volumes
        }
        if kept_volumes:
            create_body["Volumes"] = kept_volumes

    # Ensure existing anonymous/auto-created named volumes remain attached to the recreated container.
    declared_targets: set[str] = set()
    existing_binds = list(host_cfg.get("Binds")) if isinstance(host_cfg.get("Binds"), list) else []
    for raw_bind in existing_binds:
        if isinstance(raw_bind, str):
            _src, dst, _opts = _split_bind_spec(raw_bind)
            if dst:
                declared_targets.add(posixpath.normpath(dst))
    existing_hc_mounts = host_cfg.get("Mounts")
    if isinstance(existing_hc_mounts, list):
        for m in existing_hc_mounts:
            if isinstance(m, dict):
                tgt = str(m.get("Target") or "").strip()
                if tgt:
                    declared_targets.add(posixpath.normpath(tgt))

    top_mounts = old_inspect.get("Mounts")
    if isinstance(top_mounts, list):
        for m in top_mounts:
            if not isinstance(m, dict) or str(m.get("Type") or "").lower() != "volume":
                continue
            vol_name = str(m.get("Name") or "").strip()
            dst = str(m.get("Destination") or "").strip()
            if not vol_name or not dst:
                continue
            norm_dst = posixpath.normpath(dst)
            if norm_dst in declared_targets:
                continue
            ro_suffix = ":ro" if m.get("RW") is False else ""
            existing_binds.append(f"{vol_name}:{dst}{ro_suffix}")
            declared_targets.add(norm_dst)

    if existing_binds or host_cfg.get("Binds") is not None:
        host_cfg["Binds"] = existing_binds

    create_body["HostConfig"] = host_cfg

    extra_networks: list[tuple[str, dict[str, Any]]] = []
    if net_mode not in ("host", "none") and not is_container_net:
        networks_map = (old_inspect.get("NetworkSettings") or {}).get("Networks")
        if isinstance(networks_map, dict) and networks_map:
            primary_net, other_nets = _resolve_primary_network(net_mode, networks_map)
            if primary_net is not None:
                primary_ep = _sanitize_endpoint_config(
                    networks_map.get(primary_net),
                    old_id=old_id,
                    old_short=old_short,
                )
                create_body["NetworkingConfig"] = {"EndpointsConfig": {primary_net: primary_ep}}
                for extra_net in other_nets:
                    extra_ep = _sanitize_endpoint_config(
                        networks_map.get(extra_net),
                        old_id=old_id,
                        old_short=old_short,
                    )
                    extra_networks.append((extra_net, extra_ep))

    return create_body, extra_networks


def compute_healthcheck_timeout_sec(container_inspect: dict[str, Any]) -> tuple[bool, float]:
    """Return `(has_healthcheck, wait_budget_sec)` clamped cleanly for HEALTHCHECK vs fallback."""
    cfg = container_inspect.get("Config") or {}
    hc = cfg.get("Healthcheck")
    if not isinstance(hc, dict):
        return False, NO_HEALTHCHECK_STABILITY_SEC
    test_cmd = hc.get("Test")
    if not isinstance(test_cmd, list) or not test_cmd or str(test_cmd[0]).upper() == "NONE":
        return False, NO_HEALTHCHECK_STABILITY_SEC

    start_ns = float(hc.get("StartPeriod") or 0)
    interval_ns = float(hc.get("Interval") or 0)
    retries_raw = hc.get("Retries")
    retries = int(retries_raw) if isinstance(retries_raw, int) and retries_raw > 0 else 3

    start_sec = max(0.0, start_ns / 1_000_000_000.0)
    interval_sec = (interval_ns / 1_000_000_000.0) if interval_ns > 0 else 30.0
    budget = max(HEALTHCHECK_WAIT_MIN_SEC, min(HEALTHCHECK_WAIT_MAX_SEC, start_sec + interval_sec * retries))
    return True, budget


def _upgrade_state_name(state: Any) -> str:
    if isinstance(state, dict):
        status = state.get("Status")
        # Docker marks a container dead before its removal finishes.
        if status == "removing":
            return status
        for flag in ("Dead", "Restarting", "Paused"):
            if state.get(flag):
                return flag.lower()
        if status in ("paused", "restarting", "dead"):
            return status
        if status in ("running", "created", "exited") and state.get("Running") is (status == "running"):
            return status
    return "unknown"


def _matches_upgrade_state(state: Any, *, running: bool) -> bool:
    return _upgrade_state_name(state) in (("running",) if running else ("created", "exited"))


def classify_docker_cli_error(stderr: str, default_code: str = "DOCKER_COMMAND_FAILED") -> SecurityBoundaryError:
    low = (stderr or "").lower()
    if "address already in use" in low or "port is already allocated" in low or "bind:" in low:
        return SecurityBoundaryError(
            "PORT_CONFLICT",
            "容器端口已被宿主机其他服务占用，请更换宿主机映射端口",
            int(HTTPStatus.CONFLICT),
        )
    if "timeout" in low or "deadline exceeded" in low or "tls handshake timeout" in low:
        return SecurityBoundaryError(
            "PULL_TIMEOUT",
            "拉取镜像或连接仓库超时，请检查网络或镜像源设置",
            int(HTTPStatus.GATEWAY_TIMEOUT),
        )
    if "manifest unknown" in low or "repository does not exist" in low or "not found" in low and "pull" in low:
        return SecurityBoundaryError(
            "IMAGE_NOT_FOUND",
            "远端仓库中未找到指定镜像或标签",
            int(HTTPStatus.NOT_FOUND),
        )
    if "permission denied" in low and ("mount" in low or "volume" in low or "mkdir" in low):
        return SecurityBoundaryError(
            "MOUNT_PERMISSION_DENIED",
            "挂载目录权限受限，请确认目录位于机主数据池且具备读写权限",
            int(HTTPStatus.FORBIDDEN),
        )
    if "is running" in low or "image is being used" in low or "volume is in use" in low:
        return SecurityBoundaryError(
            "CONTAINER_IN_USE",
            "目标资源正在被运行中的容器占用，请先停止关联容器",
            int(HTTPStatus.CONFLICT),
        )
    if "cannot connect to the docker daemon" in low or "is the docker daemon running" in low:
        return SecurityBoundaryError(
            "DAEMON_UNAVAILABLE",
            "当前无法连接 Docker 守护进程，请稍后重试",
            int(HTTPStatus.SERVICE_UNAVAILABLE),
        )
    return SecurityBoundaryError(
        default_code,
        "Docker 引擎拒绝了该操作，请检查配置参数后重试",
        int(HTTPStatus.BAD_REQUEST),
    )


def _parse_docker_names(raw_names: Any) -> list[str]:
    return [
        part.strip().lstrip("/")
        for part in str(raw_names or "").split(",")
        if part.strip().lstrip("/")
    ]


def _strip_docker_io_prefix(repo: str) -> str:
    head, sep, tail = repo.partition("/")
    if not sep:
        return repo
    if head == "docker.io":
        sub_head, sub_sep, sub_tail = tail.partition("/")
        if sub_sep and sub_head == "library":
            return sub_tail
        return tail
    if head == "library" and "/" not in tail:
        return tail
    return repo


def _normalize_image_ref_key(cleaned_ref: str) -> str:
    no_digest = cleaned_ref.split("@", 1)[0]
    short_base = _strip_docker_io_prefix(no_digest)
    if "@" in cleaned_ref and ":" not in short_base.split("/")[-1]:
        return f"{short_base}:<none>"
    return short_base if ":" in short_base.split("/")[-1] else f"{short_base}:latest"


def is_protected_container_name(name: str) -> bool:
    return any(n.lower() == "miot_central" for n in _parse_docker_names(name))

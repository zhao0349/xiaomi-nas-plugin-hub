"""Read-only Docker Unix socket container discovery for custom Web app suggestions."""

from __future__ import annotations

import http.client
import os
import socket
import stat
import urllib.parse
from collections.abc import Callable, Collection, Iterable, Mapping
from pathlib import Path
from typing import Any

from .web_apps_icons import (
    DEFAULT_DOCKER_SOCKET_CANDIDATES,
    DOCKER_ENGINE_API_VERSION,
    HUB_RESERVED_PORTS,
    WEB_APP_PRESETS,
    _match_preset,
)
from .web_apps_probe import _read_bounded_http_response

class _DockerUnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: str, timeout: float = 3.0) -> None:
        super().__init__("localhost", timeout=timeout)
        self.socket_path = socket_path

    def connect(self) -> None:
        af_unix = getattr(socket, "AF_UNIX", None)
        if af_unix is None:
            raise OSError("AF_UNIX unavailable")
        sock = socket.socket(af_unix, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect(self.socket_path)
        except Exception:
            sock.close()
            raise
        self.sock = sock


def _default_docker_api_get(socket_path: str, api_path: str, timeout: float = 3.0) -> Any:
    import json

    conn = _DockerUnixHTTPConnection(socket_path, timeout=timeout)
    try:
        conn.request("GET", api_path, headers={"Host": "docker", "Connection": "close"})
        resp = conn.getresponse()
        raw, truncated = _read_bounded_http_response(resp, 4 * 1024 * 1024)
        if resp.status != 200 or truncated:
            raise RuntimeError(f"Docker API returned status {resp.status}")
        return json.loads(raw.decode("utf-8"))
    finally:
        conn.close()


def _resolve_docker_socket(candidates: tuple[str, ...] = DEFAULT_DOCKER_SOCKET_CANDIDATES) -> str | None:
    if not hasattr(socket, "AF_UNIX"):
        return None
    for cand in candidates:
        p = Path(cand)
        try:
            st = os.lstat(p)
        except OSError:
            continue
        if stat.S_ISSOCK(st.st_mode):
            return str(p)
    return None


def _is_protected_or_managed_container(name: str, labels: Mapping[str, Any]) -> bool:
    clean_name = name.lstrip("/").strip().lower()
    if clean_name == "miot_central":
        return True
    if str(labels.get("com.xiaomi-nas-plugin-hub.managed") or "").strip().lower() == "true":
        return True
    if str(labels.get("io.xiaomi.pluginhub.managed") or "").strip().lower() == "true":
        return True
    return False


def discover_docker_candidates(
    *,
    existing_apps: Iterable[Mapping[str, Any]] = (),
    reserved_ports: Collection[int] = HUB_RESERVED_PORTS,
    socket_candidates: tuple[str, ...] = DEFAULT_DOCKER_SOCKET_CANDIDATES,
    docker_get: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """Read-only Docker Engine v1.41 container discovery (standalone & Compose)."""
    presets_public = [
        {
            "id": p["id"],
            "label": p["label"],
            "scheme": p["scheme"],
            "defaultPort": p["defaultPort"],
            "entryPath": p["entryPath"],
            "tlsInsecure": p["tlsInsecure"],
            "recommendedMode": p["recommendedMode"],
            "sendForwardedPrefix": p["sendForwardedPrefix"],
            "summary": p["summary"],
            "note": p["note"],
        }
        for p in WEB_APP_PRESETS
    ]

    if docker_get is None:
        sock_path = _resolve_docker_socket(socket_candidates)
        if sock_path is None:
            return {
                "available": False,
                "reason": "未检测到 /var/run/docker.sock，仍可手动填写本机回环端口创建卡片。",
                "candidates": [],
                "presets": presets_public,
            }

        def fetch(api_path: str) -> Any:
            return _default_docker_api_get(sock_path, api_path, timeout=3.0)
    else:
        fetch = docker_get

    try:
        raw_containers = fetch(f"/{DOCKER_ENGINE_API_VERSION}/containers/json?all=1")
    except Exception as exc:
        return {
            "available": False,
            "reason": f"连接 Docker 引擎失败（{type(exc).__name__}），仍可手动填写端口。",
            "candidates": [],
            "presets": presets_public,
        }

    if not isinstance(raw_containers, list):
        return {
            "available": False,
            "reason": "Docker 容器列表响应无效",
            "candidates": [],
            "presets": presets_public,
        }

    reserved = set(reserved_ports)
    existing_by_port: dict[int, str] = {}
    existing_by_container: dict[str, str] = {}
    for card in existing_apps:
        target = card.get("target") if isinstance(card.get("target"), Mapping) else {}
        c_port = target.get("port")
        if isinstance(c_port, int):
            existing_by_port[c_port] = str(card.get("key") or "")
        cont = card.get("container") if isinstance(card.get("container"), Mapping) else {}
        c_name = str(cont.get("name") or "").strip().lower()
        if c_name:
            existing_by_container[c_name] = str(card.get("key") or "")

    candidates: list[dict[str, Any]] = []
    host_inspect_count = 0

    for item in raw_containers:
        if not isinstance(item, Mapping):
            continue
        cid = str(item.get("Id") or "").strip()
        names = item.get("Names") if isinstance(item.get("Names"), list) else []
        raw_name = str(names[0] if names else cid[:12]).lstrip("/").strip()
        labels = item.get("Labels") if isinstance(item.get("Labels"), Mapping) else {}
        if not raw_name or _is_protected_or_managed_container(raw_name, labels):
            continue

        image = str(item.get("Image") or "").strip()
        state = str(item.get("State") or "").strip().lower() or "unknown"
        status_text = str(item.get("Status") or state).strip()
        compose_project = str(labels.get("com.docker.compose.project") or "").strip() or None
        compose_service = str(labels.get("com.docker.compose.service") or "").strip() or None
        preset = _match_preset(image, raw_name)

        host_cfg = item.get("HostConfig") if isinstance(item.get("HostConfig"), Mapping) else {}
        net_mode = str(host_cfg.get("NetworkMode") or "").strip().lower()
        net_settings = item.get("NetworkSettings") if isinstance(item.get("NetworkSettings"), Mapping) else {}
        networks_map = net_settings.get("Networks") if isinstance(net_settings.get("Networks"), Mapping) else {}
        is_host_network = net_mode == "host" or "host" in networks_map

        tcp_ports: list[int] = []
        raw_ports = item.get("Ports") if isinstance(item.get("Ports"), list) else []
        for p_item in raw_ports:
            if not isinstance(p_item, Mapping):
                continue
            if str(p_item.get("Type") or "tcp").lower() != "tcp":
                continue
            pub_port = p_item.get("PublicPort")
            if type(pub_port) is int and 1024 <= pub_port <= 65535 and pub_port not in reserved:
                if pub_port not in tcp_ports:
                    tcp_ports.append(pub_port)

        if not tcp_ports and is_host_network and cid and host_inspect_count < 24:
            host_inspect_count += 1
            try:
                detail = fetch(f"/{DOCKER_ENGINE_API_VERSION}/containers/{urllib.parse.quote(cid, safe='')}/json")
                cfg = detail.get("Config") if isinstance(detail, Mapping) else {}
                exposed = cfg.get("ExposedPorts") if isinstance(cfg, Mapping) else {}
                if isinstance(exposed, Mapping):
                    for spec in exposed:
                        port_part, _, proto = str(spec).partition("/")
                        if proto.lower() in ("", "tcp") and port_part.isdigit():
                            num = int(port_part)
                            if 1024 <= num <= 65535 and num not in reserved and num not in tcp_ports:
                                tcp_ports.append(num)
            except Exception:
                pass

        if not tcp_ports and is_host_network and preset:
            p_def = int(preset["defaultPort"])
            if 1024 <= p_def <= 65535 and p_def not in reserved:
                tcp_ports.append(p_def)

        suggested_port = tcp_ports[0] if tcp_ports else None
        if preset and int(preset["defaultPort"]) in tcp_ports:
            suggested_port = int(preset["defaultPort"])

        linked_key = existing_by_container.get(raw_name.lower())
        if not linked_key and suggested_port is not None:
            linked_key = existing_by_port.get(suggested_port)

        candidates.append({
            "containerId": cid[:12],
            "name": raw_name,
            "image": image,
            "state": state,
            "status": status_text,
            "networkMode": "host" if is_host_network else (net_mode or "bridge"),
            "composeProject": compose_project,
            "composeService": compose_service,
            "ports": sorted(tcp_ports),
            "suggestedPort": suggested_port,
            "suggestedScheme": preset["scheme"] if preset else "http",
            "suggestedEntryPath": preset["entryPath"] if preset else "/",
            "suggestedOpenMode": preset["recommendedMode"] if preset else "proxy_direct",
            "suggestedTlsInsecure": bool(preset["tlsInsecure"]) if preset else False,
            "suggestedSendForwardedPrefix": bool(preset["sendForwardedPrefix"]) if preset else False,
            "presetId": preset["id"] if preset else None,
            "presetLabel": preset["label"] if preset else None,
            "presetNote": preset["note"] if preset else None,
            "alreadyLinkedKey": linked_key,
        })

    candidates.sort(key=lambda c: (0 if c["state"] == "running" else 1, c["name"].lower()))
    return {
        "available": True,
        "reason": None,
        "candidates": candidates,
        "presets": presets_public,
    }

"""Shared Hub native entry paths, Unix socket transport, and projection helpers (leaf module)."""

from __future__ import annotations

import http.client
import re
import socket
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote

from .manifest import (
    PLUGIN_ID_RE,
    RESERVED_FIRST_PARTY_PROJECTION_KEYS,
    resolve_manifest_bridge,
)

BASE = PurePosixPath("/data/plugin/plugin-hub")
ACCESS_FILE = Path(BASE / "native-access.json")


def hub_log_dir(root: Path = Path("/")) -> Path:
    resolved = Path(root)
    if resolved == Path("/"):
        return Path(BASE / "logs")
    return resolved / "data" / "plugin" / "plugin-hub" / "logs"


def hub_log_settings_path(root: Path = Path("/")) -> Path:
    """One Hub-owned setting, passed explicitly to managed loggers."""
    return hub_log_dir(root).parent / "security" / "log-settings.json"


PROXY_TOKEN_FILE = Path(BASE / "gateway-proxy-token")
TRUSTED_PUBLIC_KEY_FILE = "trusted-repository-public.pem"
TRUSTED_PUBLIC_KEY = Path(BASE / TRUSTED_PUBLIC_KEY_FILE)
HUB_CLEAN_SECURITY_FILES = (
    "developer-mode.json",
    "lan-auth.json",
    "revoked-sessions.json",
    "trusted-login-sources.json",
    "log-settings.json",
    "risk-freeze.json",
)
HUB_SESSION_SIGNING_KEY_FILE = "session-signing.key"
SOCKET = "/run/xiaomi-plugin-hub/http.sock"
SOURCE = Path(__file__).resolve().parents[1]

# RP05's plugin_control HTTP handler accepts only alphanumeric plugin keys.
NATIVE_PROJECTION_PREFIX = "xmhub"
NATIVE_PROJECTION_FILE = Path(BASE / "native-projections.json")
PROJECTION_KEY_TO_APP_ID: dict[str, str] = {
    proj_key: app_id for app_id, proj_key in RESERVED_FIRST_PARTY_PROJECTION_KEYS.items()
}

EXTERNAL_PROJECTION_PATTERN = r"xmhubapp[0-9]+"
WEB_APP_PROJECTION_PATTERN = r"xmhubweb[0-9]+"
WEBAPP_PROXY_SOCKET = "/run/xiaomi-plugin-hub/webapp-proxy.sock"


def socket_bridge_enabled(manifest: Mapping[str, Any]) -> bool:
    pid = manifest.get("id")
    if not isinstance(pid, str) or not PLUGIN_ID_RE.fullmatch(pid):
        return False
    if manifest.get("firstPartySocketBridge") is True:
        return True
    return manifest.get("entry") == {"type": "unix-http"}


def plugin_socket_path(app_id: str, manifest: Mapping[str, Any] | None = None) -> str:
    if not PLUGIN_ID_RE.fullmatch(app_id):
        raise ValueError("Invalid plugin ID for Unix socket")
    sock = resolve_manifest_bridge(manifest, app_id=app_id)["socketPath"]
    if not sock:
        raise ValueError("Invalid plugin ID for Unix socket")
    return sock


def plugin_projection_key(app_id: str, manifest: Mapping[str, Any] | None = None) -> str | None:
    if manifest and manifest.get("id") and manifest.get("id") != app_id:
        return None
    return resolve_manifest_bridge(manifest, app_id=app_id)["projectionKey"]


def build_plugin_projection_descriptor(manifest: Mapping[str, Any]) -> dict[str, Any]:
    app_id = str(manifest.get("id") or "").strip()
    bridge_cfg = resolve_manifest_bridge(manifest, app_id=app_id)
    proj_key = bridge_cfg["projectionKey"]
    proj_id = bridge_cfg["projectionId"] if bridge_cfg["projectionId"] is not None else manifest.get("pluginId")
    if not proj_key or proj_id is None:
        raise ValueError(f"Unsupported projection plugin id: {app_id!r}")
    name = str(manifest.get("name") or app_id).strip()[:40] or app_id
    version = str(manifest.get("version") or "1.0.0").strip()[:40] or "1.0.0"
    paths_obj = manifest.get("paths") if isinstance(manifest.get("paths"), Mapping) else {}
    icon_name = str(paths_obj.get("iconName") or f"{app_id}.icon").strip() or f"{app_id}.icon"
    port_raw = manifest.get("port")
    port_str = str(port_raw) if isinstance(port_raw, int) and not isinstance(port_raw, bool) else "0"
    reg_obj = manifest.get("registry") if isinstance(manifest.get("registry"), Mapping) else {}
    reg_info = reg_obj.get("info") if isinstance(reg_obj.get("info"), Mapping) else {}
    reg_frontend = reg_obj.get("frontend") if isinstance(reg_obj.get("frontend"), Mapping) else {}
    desc_text = str(
        manifest.get("summary") or reg_info.get("desc") or reg_frontend.get("desc") or name
    ).strip()
    raw_tags = reg_info.get("tags") if isinstance(reg_info.get("tags"), list) else []
    tags = [str(t).strip()[:32] for t in raw_tags if isinstance(t, str) and t.strip()]
    if "community" not in tags:
        tags.append("community")
    return {
        "status": "running",
        "install": True,
        "enable": True,
        "upgrade": False,
        "icon": f"/icon/{icon_name}?v={quote(version)}",
        "frontend": {
            "title": name,
            "desc": desc_text[:120],
            "type": "url",
            "permission": ["admin"],
            "dev_type": [1, 2, 3, 4],
            "url": [{"dev_type": [1, 2, 3, 4], "url": "/index.html#/"}],
            "sortid": proj_id,
            "widget": [],
        },
        "info": {
            "plugin": proj_key,
            "name": name,
            "id": proj_id,
            "version": version,
            "tags": tags,
            "desc": desc_text[:200],
            "developer": manifest.get("extension", {}).get("author", "Xiaomi NAS Plugin Hub"),
            "publisher": "community",
            "system": False,
            "port": port_str,
            "type": "standard",
            "ext": {"admin": True, **({"packageId": app_id} if manifest.get("entry") else {})},
        },
    }


class UnixConnection(http.client.HTTPConnection):
    def __init__(self, host: str, timeout: float = 60, socket_path: str = SOCKET):
        super().__init__(host, timeout=timeout)
        self.socket_path = socket_path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.socket_path)


def _norm_uid(value: str | None) -> str:
    cleaned = (value or "").strip()
    if re.fullmatch(r"u?[0-9]+", cleaned):
        return f"u{cleaned.lstrip('u')}"
    return cleaned

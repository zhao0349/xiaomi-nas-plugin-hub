"""Leaf path, log directory, and native projection constants/helpers shared across Hub core."""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath
from typing import Any, Mapping
from urllib.parse import quote

from .manifest import PLUGIN_ID_RE

BASE = PurePosixPath("/data/plugin/plugin-hub")
TRUSTED_PUBLIC_KEY_FILE = "trusted-repository-public.pem"
NATIVE_PROJECTION_PREFIX = "xmhub"
NATIVE_PROJECTION_FILE = Path(BASE / "native-projections.json")
EXTERNAL_PROJECTION_PATTERN = r"xmhubapp[0-9]+"
WEB_APP_PROJECTION_PATTERN = r"xmhubweb[0-9]+"
WEBAPP_PROXY_SOCKET = "/run/xiaomi-plugin-hub/webapp-proxy.sock"


def hub_log_dir(root: Path = Path("/")) -> Path:
    resolved = Path(root)
    if resolved == Path("/"):
        return Path(BASE / "logs")
    return resolved / "data" / "plugin" / "plugin-hub" / "logs"


def hub_log_settings_path(root: Path = Path("/")) -> Path:
    """One Hub-owned setting, passed explicitly to managed loggers."""
    return hub_log_dir(root).parent / "security" / "log-settings.json"


# Existing first-party packages retain their original socket, session and native identities.
MANAGED_APP_BRIDGES: dict[str, tuple[str, str, tuple[str, str], str]] = {
    "nvr": ("nvr", "/run/xiaomi-nvr/http.sock", ("HTTP_X_NVR_SESSION", "X-Nvr-Session"), "xiaomi_nvr_session"),
    "devicemanager": (
        "devicemanager",
        "/run/xiaomi-device-manager/http.sock",
        ("HTTP_X_DEVICEMANAGER_SESSION", "X-DeviceManager-Session"),
        "xiaomi_devicemanager_session",
    ),
    "dockerctl": (
        "dockerctl",
        "/run/xiaomi-dockerctl/http.sock",
        ("HTTP_X_DOCKERCTL_SESSION", "X-Dockerctl-Session"),
        "xiaomi_dockerctl_session",
    ),
    "pcbackup": (
        "pcbackup",
        "/run/xiaomi-pcbackup/http.sock",
        ("HTTP_X_PCBACKUP_SESSION", "X-Pcbackup-Session"),
        "xiaomi_pcbackup_session",
    ),
    "motrix": (
        "motrix",
        "/run/xiaomi-motrix/http.sock",
        ("HTTP_X_MOTRIX_SESSION", "X-Motrix-Session"),
        "xiaomi_motrix_session",
    ),
    "webdav": (
        "webdav",
        "/run/xiaomi-webdav/http.sock",
        ("HTTP_X_WEBDAV_SESSION", "X-Webdav-Session"),
        "xiaomi_webdav_session",
    ),
    "qbittorrent": (
        "qbittorrent",
        "/run/xiaomi-qbittorrent/http.sock",
        ("HTTP_X_QBITTORRENT_SESSION", "X-Qbittorrent-Session"),
        "xiaomi_qbittorrent_session",
    ),
    "115sync": (
        "115sync",
        "/run/xiaomi-115-sync/http.sock",
        ("HTTP_X_115SYNC_SESSION", "X-115sync-Session"),
        "xiaomi_115sync_session",
    ),
    "aliyundrivesync": (
        "aliyundrivesync",
        "/run/xiaomi-aliyundrive-sync/http.sock",
        ("HTTP_X_ALIYUNDRIVESYNC_SESSION", "X-Aliyundrivesync-Session"),
        "xiaomi_aliyundrivesync_session",
    ),
}

MANAGED_APP_PROJECTION_KEYS: dict[str, str] = {
    app_id: f"{NATIVE_PROJECTION_PREFIX}{app_id}" for app_id in MANAGED_APP_BRIDGES
}
PROJECTION_KEY_TO_APP_ID: dict[str, str] = {
    proj_key: app_id for app_id, proj_key in MANAGED_APP_PROJECTION_KEYS.items()
}
MANAGED_APP_PROJECTION_IDS: dict[str, int] = {
    "nvr": 11109,
    "devicemanager": 11101,
    "dockerctl": 11102,
    "pcbackup": 11103,
    "motrix": 11104,
    "webdav": 11105,
    "qbittorrent": 11106,
    "115sync": 11107,
    "aliyundrivesync": 11108,
}


def socket_bridge_enabled(manifest: Mapping[str, Any]) -> bool:
    pid = manifest.get("id")
    if not isinstance(pid, str) or not PLUGIN_ID_RE.fullmatch(pid):
        return False
    if pid in MANAGED_APP_BRIDGES:
        return manifest.get("firstPartySocketBridge") is True
    return manifest.get("entry") == {"type": "unix-http"}


def plugin_socket_path(app_id: str) -> str:
    if app_id in MANAGED_APP_BRIDGES:
        return MANAGED_APP_BRIDGES[app_id][1]
    if not PLUGIN_ID_RE.fullmatch(app_id):
        raise ValueError("Invalid plugin ID for Unix socket")
    return f"/run/xmhub-{app_id}/http.sock"


def plugin_projection_key(app_id: str, manifest: Mapping[str, Any] | None = None) -> str | None:
    if manifest and manifest.get("entry") == {"type": "unix-http"} and manifest.get("id") == app_id:
        numeric_id = manifest.get("pluginId")
        if type(numeric_id) is int and numeric_id > 0:
            return f"xmhubapp{numeric_id}"
    return MANAGED_APP_PROJECTION_KEYS.get(app_id)


def build_plugin_projection_descriptor(manifest: Mapping[str, Any]) -> dict[str, Any]:
    app_id = str(manifest.get("id") or "").strip()
    proj_key = plugin_projection_key(app_id, manifest)
    proj_id = MANAGED_APP_PROJECTION_IDS.get(app_id, manifest.get("pluginId"))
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


def _norm_uid(value: str | None) -> str:
    cleaned = (value or "").strip()
    if re.fullmatch(r"u?[0-9]+", cleaned):
        return f"u{cleaned.lstrip('u')}"
    return cleaned

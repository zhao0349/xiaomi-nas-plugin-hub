"""Registry-driven plugin backend loader and walkthrough catalog fixture builder."""

from __future__ import annotations

import importlib
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

from hub.installer import HubInstaller
from hub.manifest import CATEGORY_LABELS
from hub.registry import atomic_write_json
from hub.signing import ensure_signing_key, pack_deterministic_zip, sha256_digest, sign_detached

REPO_ROOT = Path(__file__).resolve().parents[2]

# Declarative backend registry replacing hardcoded top-level hub.services.* imports
# and ad-hoc adapter runtime script loading.
PLUGIN_BACKEND_REGISTRY: dict[str, tuple[str, str]] = {
    "devicemanager": ("file", "adapters/devicemanager/runtime/server.py"),
    "cloudsync": ("module", "hub.services.cloudsync_service"),
    "dockerctl": ("module", "adapters.dockerctl.runtime.xmhub_dockerctl"),
    "download": ("module", "hub.services.download_service"),
    "nvr": ("module", "adapters.nvr.runtime.xmhub_nvr"),
    "pcbackup": ("module", "adapters.pcbackup.runtime.xmhub_pcbackup"),
    "webdav": ("module", "adapters.webdav.runtime.xmhub_webdav"),
}


def load_plugin_backend_module(backend_key: str) -> Any:
    """Dynamically load a plugin backend module by registry key."""
    if backend_key not in PLUGIN_BACKEND_REGISTRY:
        raise KeyError(f"Unknown UI smoke plugin backend key: {backend_key!r}")
    kind, target = PLUGIN_BACKEND_REGISTRY[backend_key]
    if kind == "module":
        return importlib.import_module(target)
    mod_name = f"ui_smoke_plugin_{backend_key}"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(mod_name, REPO_ROOT / target)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def build_walkthrough_fixture(root: Path) -> HubInstaller:
    priv_pem, pub_pem = root / "keys" / "repo-private.pem", root / "keys" / "repo-public.pem"
    ensure_signing_key(priv_pem, pub_pem, create=True)
    catalog_dir = root / "catalog"
    (catalog_dir / "icons").mkdir(parents=True, exist_ok=True)
    (catalog_dir / "packages").mkdir(parents=True, exist_ok=True)

    plugins = [
        ("devicemanager", "设备管家", "monitoring", "1.0.0-hub.1", 11001, 18080, "系统遥测、24h 趋势与 UPS 守护"),
        ("dockerctl", "Docker 容器管理", "container", "1.0.0-hub.1", 11003, 9302, "容器启停、镜像排序与 Compose 编排"),
        ("pcbackup", "PC 增量备份", "backup", "1.6.5-hub.1", 11004, 9303, "电脑文件夹分片断点增量备份"),
        ("qbittorrent", "qBittorrent 下载器", "download", "4.6.5-hub.1", 11005, 9304, "BT / 磁力种子高速下载与限速"),
        ("motrix", "Motrix 全能下载", "download", "0.3.30-hub.1", 11006, 18000, "HTTP / BT 多线程下载"),
        ("webdav", "WebDAV 文件桥接", "files", "1.1.0-hub.1", 11007, 9305, "HTTPS 文件共享与双向定时同步"),
        ("115sync", "115 网盘同步", "backup", "1.2.0-hub.1", 11008, 9306, "App ID 先验后存与按账号隔离同步"),
        ("aliyundrivesync", "阿里云盘同步", "backup", "1.2.0-hub.1", 11009, 9307, "OpenAPI 扫码登录与目录增量同步"),
        ("nvr", "摄像头录像", "media", "0.1.0-rc1", 11010, 18124, "管理 RTSP 摄像头、录像存储与回放"),
    ]
    pkg_entries: list[dict[str, Any]] = []
    manifests: dict[str, dict[str, Any]] = {}
    for pid, name, cat, ver, app_id, port, summary in plugins:
        icon_rel = f"icons/{pid}.png"
        icon_bytes = (REPO_ROOT / "adapters" / pid / "assets" / f"{pid}.png").read_bytes()
        (catalog_dir / icon_rel).write_bytes(icon_bytes)
        st = root / "staging" / pid
        for sub in ("runtime", "ui", "config"):
            (st / sub).mkdir(parents=True, exist_ok=True)
        (st / "runtime" / "server.py").write_text("# stub\n", encoding="utf-8")
        (st / "ui" / "index.html").write_text("<!doctype html><title>stub</title>", encoding="utf-8")
        (st / "icon").write_bytes(icon_bytes)
        (st / "config" / f"xiaomi-{pid}.service").write_text("[Unit]\nDescription=stub\n", encoding="utf-8")
        (st / "config" / f"xiaomi-{pid}.conf").write_text("# stub\n", encoding="utf-8")
        man = {"schemaVersion": 1, "id": pid, "name": name, "version": ver, "pluginId": app_id, "port": port, "firstPartySocketBridge": True, "paths": {"releaseRoot": f"/data/plugin/xiaomi-{pid}", "uiKey": pid, "iconName": f"{pid}.icon"}, "service": f"xiaomi-{pid}.service", "nginx": f"xiaomi-{pid}.conf", "healthPath": "/healthz", "registry": {"status": "running", "info": {"id": app_id, "name": name, "version": ver}, "frontend": {"title": name, "url": f"/plugin/{{uid}}/{pid}/"}}}
        manifests[pid] = man
        (st / "manifest.json").write_text(json.dumps(man, ensure_ascii=False), encoding="utf-8")
        zip_rel = f"packages/{pid}-{ver}.zip"
        zp = catalog_dir / zip_rel
        pack_deterministic_zip(st, zp)
        sign_detached(zp, priv_pem, catalog_dir / f"{zip_rel}.sig")
        pkg_entries.append({"id": pid, "name": name, "version": ver, "pluginId": app_id, "port": port, "category": cat, "summary": summary, "firstPartySocketBridge": True, "bundle": zip_rel, "signature": f"{zip_rel}.sig", "sha256": sha256_digest(zp), "size": zp.stat().st_size, "icon": icon_rel})

    cat_file = catalog_dir / "catalog.json"
    cat_file.write_text(json.dumps({"schemaVersion": 1, "name": "Xiaomi NAS Plugin Hub", "generatedAt": "2026-11-13T00:00:00Z", "categories": [{"id": k, "label": v} for k, v in CATEGORY_LABELS.items()], "packages": pkg_entries}, ensure_ascii=False), encoding="utf-8")
    sign_detached(cat_file, priv_pem, catalog_dir / "catalog.json.sig")

    nas_root = root / "nas_root"
    state_dir = nas_root / "data/plugin/plugin-hub/state"
    state_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_json(nas_root / "data/plugin/u10001.list", {
        "xunlei": {"status": "running", "install": True, "enable": True, "info": {"id": 1001, "name": "迅雷下载", "version": "3.18.2", "system": True}},
        "baidunetdisk": {"status": "running", "install": True, "enable": True, "info": {"id": 1002, "name": "百度网盘", "version": "2.4.0", "system": False}},
        "uninstalled_official": {"status": "not_installed", "install": False, "info": {"id": 1003, "name": "未装官方插件", "version": "1.0.0"}},
        "devicemanager": {"status": "running", "info": {"id": 11001, "name": "设备管家", "version": "1.0.0-hub.1"}},
        "dockerctl": {"status": "running", "info": {"id": 11003, "name": "Docker 容器管理", "version": "1.0.0-hub.1"}},
        "pcbackup": {"status": "running", "info": {"id": 11004, "name": "PC 增量备份", "version": "1.6.4-hub.1"}},
        "qbittorrent": {"status": "running", "info": {"id": 11005, "name": "qBittorrent 下载器", "version": "4.6.6-test.1"}},
        "motrix": {"status": "running", "info": {"id": 11006, "name": "Motrix 全能下载", "version": "0.3.30"}},
        "nvr": {"status": "running", "info": {"id": 11010, "name": "摄像头录像", "version": "0.1.0-rc1"}},
    })
    for pid, ver in (("devicemanager", "1.0.0-hub.1"), ("dockerctl", "1.0.0-hub.1"), ("pcbackup", "1.6.4-hub.1"), ("qbittorrent", "4.6.6-test.1"), ("webdav", "1.1.0-hub.1"), ("nvr", "0.1.0-rc1")):
        m = json.loads(json.dumps(manifests[pid])); m["version"] = ver
        atomic_write_json(state_dir / f"{pid}.json", {"id": pid, "managed": True, "userId": "u10001", "version": ver, "manifest": m})
    return HubInstaller(catalog_dir=catalog_dir, public_key=pub_pem, user_id="u10001", root=nas_root, execute_system=False)

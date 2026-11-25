"""Shared offline test fixtures and helpers for Xiaomi NAS Plugin Hub tests."""

from __future__ import annotations

import http.client
import json
import socket
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.request import HTTPHandler, Request

from hub.manifest import validate_manifest
from hub.signing import ensure_signing_key, pack_deterministic_zip, sha256_digest, sign_detached

REPO_ROOT = Path(__file__).resolve().parents[1]


class UnixHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection subclass connecting to an AF_UNIX socket."""

    def __init__(self, sock_path: Path, host: str = "localhost", timeout: float = 5.0) -> None:
        super().__init__(host, timeout=timeout)
        self._sock_path = sock_path

    def connect(self) -> None:
        af_unix = getattr(socket, "AF_UNIX")
        sock = socket.socket(af_unix, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(str(self._sock_path))
        self.sock = sock


class UnixHTTPHandler(HTTPHandler):
    """urllib handler routing HTTP requests over an AF_UNIX socket."""

    def __init__(self, sock_path: Path) -> None:
        super().__init__()
        self._sock_path = sock_path

    def http_open(self, req: Request):
        return self.do_open(
            lambda host, timeout=5.0, **kwargs: UnixHTTPConnection(
                self._sock_path, host=host, timeout=timeout
            ),
            req,
        )


class FakeClock:
    """Deterministic monotonic + wall-clock test helper."""

    def __init__(self, boottime: float = 100.0, walltime: float = 1700000000.0) -> None:
        self.boottime = boottime
        self.walltime = walltime

    def advance(self, sec: float) -> None:
        self.boottime += sec
        self.walltime += sec

    def __call__(self) -> float:
        return self.boottime

    def wall(self) -> float:
        return self.walltime


def json_request(
    open_fn: Any,
    url: str,
    payload: Any = None,
    *,
    headers: dict[str, str] | None = None,
    method: str | None = None,
    timeout: float = 5.0,
) -> tuple[int, dict[str, Any], Any]:
    """Send a JSON HTTP request via urllib opener/urlopen and decode status, body, and headers."""
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req_hdrs = dict(headers or {})
    if data is not None:
        req_hdrs.setdefault("Content-Type", "application/json")
    req = Request(url, data=data, headers=req_hdrs, method=method or ("POST" if data is not None else "GET"))
    try:
        with open_fn(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw) if raw else {}, dict(resp.headers)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        code = exc.code
        hdrs = dict(exc.headers)
        exc.close()
        try:
            body = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            body = {"raw": raw}
        return code, body, hdrs


def create_fake_minas_checkout(base: Path) -> Path:
    """Create a minimal fake minas_plugin checkout covering dockerctl, pcbackup, and motrix."""
    minas = base / "minas-fixture"

    dockerctl = minas / "xiaomi-nas-plugin-dockerctl"
    (dockerctl / "src" / "files").mkdir(parents=True, exist_ok=True)
    (dockerctl / "src" / "ui").mkdir(parents=True, exist_ok=True)
    (dockerctl / "scripts").mkdir(parents=True, exist_ok=True)
    (dockerctl / "src" / "files" / "httpd.py").write_text("#!/usr/bin/env python3\n# dockerctl\n", encoding="utf-8")
    (dockerctl / "src" / "files" / "server.sh").write_text("#!/bin/sh\necho dockerctl\n", encoding="utf-8")
    (dockerctl / "scripts" / "skopeo-container").write_text("#!/bin/sh\necho skopeo\n", encoding="utf-8")
    (dockerctl / "src" / "ui" / "index.html").write_text("<html>dockerctl</html>\n", encoding="utf-8")
    (dockerctl / "src" / "ui" / "app.js").write_text("console.log('dockerctl');\n", encoding="utf-8")
    (dockerctl / "src" / "ui" / "style.css").write_text("body{}\n", encoding="utf-8")
    (dockerctl / "src" / "ui" / "config").write_text("{}\n", encoding="utf-8")
    (dockerctl / "src" / "ui" / "dockerctl.cgi").write_text("#!/bin/sh\necho cgi\n", encoding="utf-8")
    (dockerctl / "src" / "ui" / "icon.png").write_bytes(b"\x89PNG\r\n\x1a\n")

    pcbackup = minas / "xiaomi-nas-plugin-pcbackup"
    (pcbackup / "src" / "files").mkdir(parents=True, exist_ok=True)
    (pcbackup / "src" / "ui").mkdir(parents=True, exist_ok=True)
    (pcbackup / "src" / "files" / "httpd.py").write_text("#!/usr/bin/env python3\n# pcbackup\n", encoding="utf-8")
    (pcbackup / "src" / "files" / "server.sh").write_text("#!/bin/sh\necho pcbackup\n", encoding="utf-8")
    (pcbackup / "src" / "ui" / "index.html").write_text("<html>pcbackup</html>\n", encoding="utf-8")
    (pcbackup / "src" / "ui" / "app.js").write_text("console.log('pcbackup');\n", encoding="utf-8")
    (pcbackup / "src" / "ui" / "style.css").write_text("body{}\n", encoding="utf-8")
    (pcbackup / "src" / "ui" / "config").write_text('{"name":"pcbackup"}\n', encoding="utf-8")
    (pcbackup / "src" / "ui" / "pcbackup.cgi").write_text("#!/bin/sh\necho cgi\n", encoding="utf-8")
    (pcbackup / "src" / "ui" / "icon.png").write_bytes(b"\x89PNG\r\n\x1a\n")

    motrix = minas / "xiaomi-nas-plugin-motrix"
    (motrix / "src" / "files").mkdir(parents=True, exist_ok=True)
    (motrix / "src" / "ui" / "assets").mkdir(parents=True, exist_ok=True)
    (motrix / "deploy").mkdir(parents=True, exist_ok=True)
    (motrix / "scripts").mkdir(parents=True, exist_ok=True)
    (motrix / "licenses").mkdir(parents=True, exist_ok=True)
    (motrix / "src" / "files" / "web_proxy.py").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    (motrix / "deploy" / "ensure-egress.sh").write_text("#!/bin/sh\necho egress\n", encoding="utf-8")
    (motrix / "deploy" / "patch-web-assets.py").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    (motrix / "scripts" / "control").write_text("#!/bin/sh\necho control\n", encoding="utf-8")
    (motrix / "licenses" / "LICENSE").write_text("MIT\n", encoding="utf-8")
    (motrix / "src" / "ui" / "index.html").write_text("<html><body>motrix</body></html>\n", encoding="utf-8")
    (motrix / "src" / "ui" / "assets" / "window-chrome-CZCTzY6z.js").write_text("console.log('motrix');\n", encoding="utf-8")
    (motrix / "src" / "ui" / "config").write_text('{"title":"Motrix 下载"}\n', encoding="utf-8")
    (motrix / "src" / "ui" / "motrix.cgi").write_text("#!/bin/sh\necho cgi\n", encoding="utf-8")
    (motrix / "src" / "ui" / "icon.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    return minas


def create_fake_market_checkout(base: Path) -> Path:
    """Create a minimal fake xiaomi-nas-plugin-market checkout covering webdav, qbittorrent, 115sync, and aliyundrivesync."""
    market = base / "market-fixture"

    webdav = market / "projects" / "xiaomi-webdav-plugin"
    for rel in ("vendor", "scripts", "web/assets", "licenses", "deploy"):
        (webdav / rel).mkdir(parents=True, exist_ok=True)
    for fname in ("server.py", "engine.py", "access.py", "multi_dav.py", "compatibility.py"):
        (webdav / fname).write_text(f"#!/usr/bin/env python3\n# {fname}\n", encoding="utf-8")
    (webdav / "vendor" / "wsgidav.py").write_text("# vendor\n", encoding="utf-8")
    (webdav / "vendor-integrity.json").write_text("{}\n", encoding="utf-8")
    (webdav / "scripts" / "check_after_upgrade.py").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    (webdav / "requirements-dav.txt").write_text("wsgidav==4.3.5\n", encoding="utf-8")
    (webdav / "web" / "index.html").write_text("<html>webdav</html>\n", encoding="utf-8")
    (webdav / "web" / "assets" / "webdav.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (webdav / "licenses" / "RCLONE-COPYING").write_text("MIT\n", encoding="utf-8")
    (webdav / "README.md").write_text("# webdav\n", encoding="utf-8")
    (webdav / "deploy" / "xiaomi-webdav.service").write_text(
        "[Unit]\nDescription=Xiaomi WebDAV\n[Service]\nEnvironment=NAS_USER_ID=__NAS_USER_ID__\nExecStart=/usr/bin/python3 /data/plugin/webdav/current/server.py\n",
        encoding="utf-8",
    )
    (webdav / "deploy" / "xiaomi-webdav.nginx.conf").write_text(
        "location ~ ^/plugin/[^/]+/webdav/(.*)$ {\n    proxy_pass http://127.0.0.1:18120/$1$is_args$args;\n}\n",
        encoding="utf-8",
    )

    qb = market / "projects" / "xiaomi-qbittorrent-plugin"
    for rel in ("web/assets", "licenses", "deploy"):
        (qb / rel).mkdir(parents=True, exist_ok=True)
    (qb / "server.py").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    (qb / "engine.py").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    (qb / "web" / "index.html").write_text("<html>qbittorrent</html>\n", encoding="utf-8")
    (qb / "web" / "assets" / "qb.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (qb / "licenses" / "QBITTORRENT-COPYING").write_text("GPL-2.0\n", encoding="utf-8")
    (qb / "README.md").write_text("# qb\n", encoding="utf-8")
    (qb / "deploy" / "xiaomi-qbittorrent.service").write_text(
        "[Unit]\nDescription=Xiaomi qBittorrent\n[Service]\nEnvironment=NAS_USER_ID=__NAS_USER_ID__\nExecStart=/usr/bin/python3 /data/plugin/qbittorrent/current/server.py\n",
        encoding="utf-8",
    )
    (qb / "deploy" / "xiaomi-qbittorrent.nginx.conf").write_text(
        "location ~ ^/plugin/[^/]+/qbittorrent/(.*)$ {\n    proxy_pass http://127.0.0.1:18122/$1$is_args$args;\n}\n",
        encoding="utf-8",
    )

    sync115 = market / "projects" / "xiaomi-115-sync-plugin"
    for rel in ("web/assets", "deploy"):
        (sync115 / rel).mkdir(parents=True, exist_ok=True)
    (sync115 / "server.py").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    (sync115 / "requirements.txt").write_text("requests>=2.31.0\n", encoding="utf-8")
    (sync115 / "web" / "index.html").write_text("<html>115sync</html>\n", encoding="utf-8")
    (sync115 / "web" / "assets" / "115-sync-icon.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (sync115 / "deploy" / "xiaomi-115-sync.service").write_text(
        "[Unit]\nDescription=Xiaomi 115 Sync\n[Service]\nExecStart=/usr/bin/python3 /data/plugin/115-sync/current/server.py\n",
        encoding="utf-8",
    )
    (sync115 / "deploy" / "xiaomi-115-sync.nginx.conf").write_text(
        "location ~ ^/plugin/[^/]+/115sync/(.*)$ {\n    alias /home/__NAS_USER_ID__/plugin/115sync/src/ui/$1;\n}\n",
        encoding="utf-8",
    )

    aliyun = market / "projects" / "xiaomi-aliyundrive-sync-plugin"
    for rel in ("web/assets", "deploy"):
        (aliyun / rel).mkdir(parents=True, exist_ok=True)
    (aliyun / "server.py").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    (aliyun / "web" / "index.html").write_text("<html>aliyundrivesync</html>\n", encoding="utf-8")
    (aliyun / "web" / "assets" / "aliyundrive-icon.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (aliyun / "deploy" / "xiaomi-aliyundrive-sync.service").write_text(
        "[Unit]\nDescription=Xiaomi Aliyun Drive Sync\n[Service]\nExecStart=/usr/bin/python3 /data/plugin/aliyundrive-sync/current/server.py\n",
        encoding="utf-8",
    )
    (aliyun / "deploy" / "xiaomi-aliyundrive-sync.nginx.conf").write_text(
        "location ~ ^/plugin/[^/]+/aliyundrivesync/(.*)$ {\n    alias /home/__NAS_USER_ID__/plugin/aliyundrivesync/src/ui/$1;\n}\n",
        encoding="utf-8",
    )
    return market


def build_sample_catalog(
    work_dir: Path,
    plugin_id: str = "demoapp",
    version: str = "0.1.0",
    numeric_id: int = 12001,
    port: int = 19001,
) -> tuple[Path, Path]:
    """Build a standalone signed catalog containing a minimal demo bundle."""
    key_path = work_dir / "keys" / "test-signing.pem"
    catalog_dir = work_dir / "catalog"
    pub_key = catalog_dir / "repository-public.pem"
    ensure_signing_key(key_path, pub_key, create=True)

    src_bundle = work_dir / f"src-{plugin_id}-{version}"
    (src_bundle / "runtime").mkdir(parents=True, exist_ok=True)
    (src_bundle / "ui").mkdir(parents=True, exist_ok=True)
    (src_bundle / "config").mkdir(parents=True, exist_ok=True)
    (src_bundle / "runtime" / "server.py").write_text(f"# {plugin_id} {version}\n", encoding="utf-8")
    (src_bundle / "ui" / "index.html").write_text(f"<h1>{plugin_id} {version}</h1>\n", encoding="utf-8")
    (src_bundle / "icon").write_bytes(b"\x89PNG\r\n\x1a\n")
    service_name = f"xiaomi-{plugin_id}.service"
    nginx_name = f"xiaomi-{plugin_id}.conf"
    (src_bundle / "config" / service_name).write_text("[Service]\nEnvironment=NAS_USER=__NAS_USER_ID__\n", encoding="utf-8")
    (src_bundle / "config" / nginx_name).write_text("# user=__NAS_USER_ID__ uid=__NAS_UID__\n", encoding="utf-8")

    manifest = {
        "schemaVersion": 1,
        "id": plugin_id,
        "name": "示例插件",
        "version": version,
        "pluginId": numeric_id,
        "port": port,
        "paths": {"releaseRoot": f"/data/plugin/{plugin_id}", "uiKey": plugin_id, "iconName": f"{plugin_id}.icon"},
        "service": service_name,
        "nginx": nginx_name,
        "healthPath": "/healthz",
        "registry": {"icon": f"/icon/{plugin_id}.icon", "frontend": {"title": "示例插件", "type": "url", "sortid": numeric_id}, "info": {"tags": ["tool"], "publisher": "community"}},
    }
    validate_manifest(manifest)
    (src_bundle / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    bundle_rel = f"bundles/{plugin_id}-{version}.bundle.zip"
    sig_rel = f"{bundle_rel}.sig"
    icon_rel = f"icons/{plugin_id}.png"
    bundle_file = catalog_dir / bundle_rel
    sig_file = catalog_dir / sig_rel
    icon_file = catalog_dir / icon_rel
    icon_file.parent.mkdir(parents=True, exist_ok=True)
    icon_file.write_bytes(b"\x89PNG\r\n\x1a\n")
    pack_deterministic_zip(src_bundle, bundle_file)
    sign_detached(bundle_file, key_path, sig_file)

    catalog = {
        "schemaVersion": 1,
        "name": "测试插件目录",
        "generatedAt": 1762420000,
        "packages": [{"id": plugin_id, "name": "示例插件", "version": version, "summary": "离线隔离验证包", "bundle": bundle_rel, "signature": sig_rel, "sha256": sha256_digest(bundle_file), "icon": icon_rel, "channel": "stable"}],
    }
    catalog_path = catalog_dir / "catalog.json"
    catalog_path.write_text(json.dumps(catalog, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    sign_detached(catalog_path, key_path, catalog_dir / "catalog.json.sig")
    return catalog_dir, pub_key

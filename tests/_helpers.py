"""Shared offline test fixtures and helpers for Xiaomi NAS Plugin Hub tests."""

from __future__ import annotations

import atexit
import contextlib
import http.client
import json
import os
import shutil
import socket
import stat
import tempfile
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from functools import cache
from pathlib import Path
from socketserver import BaseServer
from typing import Any
from urllib.request import HTTPHandler, Request

from hub.manifest import validate_manifest
from hub.signing import ensure_signing_key, pack_deterministic_zip, sha256_digest, sign_detached

REPO_ROOT = Path(__file__).resolve().parents[1]


def start_test_server(server: BaseServer) -> None:
    # shutdown() waits for the serve_forever poll, which defaults to half a second.
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()


def _mark_tree_files_read_only(root: Path) -> None:
    """Prevent accidental in-place writes to process-cached catalog fixtures on POSIX."""
    if os.name != "posix":
        return
    for path in root.rglob("*"):
        if path.is_file() and not path.is_symlink():
            path.chmod(path.stat().st_mode & ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))


def _ensure_tree_files_writable(root: Path) -> None:
    """Restore owner write permission on copied catalog files so tests can tamper safely."""
    if os.name != "posix":
        return
    for path in root.rglob("*"):
        if path.is_file() and not path.is_symlink():
            path.chmod(path.stat().st_mode | stat.S_IWUSR)


@cache
def full_catalog_fixture() -> tuple[Path, Path, Path]:
    """Build the read-only offline catalog once per test process. Copy it before tampering."""
    from scripts.build_catalog import build_catalog

    temp = tempfile.TemporaryDirectory()
    atexit.register(temp.cleanup)
    base = Path(temp.name)
    catalog = base / "catalog"
    signing_key = base / "keys" / "signing.pem"
    build_catalog(catalog, signing_key, create_key=True, allow_missing_rclone=True,
                  allow_missing_mibee_nvr=True, allow_missing_songloft=True)
    _mark_tree_files_read_only(catalog)
    return catalog, catalog / "repository-public.pem", signing_key


@cache
def full_declarative_catalog_fixture(release_tag: str | None = "plugins-v2") -> tuple[Path, Path, Path]:
    """Build the read-only offline declarative catalog once per test process, sharing full_catalog_fixture()'s key."""
    from hub.manifest import MANIFEST_FORMAT_DECLARATIVE
    from scripts.build_catalog import build_catalog

    _, _, signing_key = full_catalog_fixture()
    temp = tempfile.TemporaryDirectory()
    atexit.register(temp.cleanup)
    base = Path(temp.name)
    catalog = base / "catalog-declarative"
    build_catalog(
        catalog,
        signing_key,
        create_key=False,
        release_tag=release_tag,
        allow_missing_rclone=True,
        allow_missing_mibee_nvr=True,
        allow_missing_songloft=True,
        manifest_format=MANIFEST_FORMAT_DECLARATIVE,
    )
    _mark_tree_files_read_only(catalog)
    return catalog, catalog / "repository-public.pem", signing_key


def copy_catalog_fixture(src: Path, dest: Path) -> Path:
    """Copy a cached read-only catalog directory into an isolated writable directory before tampering."""
    shutil.copytree(src, dest)
    _ensure_tree_files_writable(dest)
    return dest


@contextlib.contextmanager
def isolated_catalog_copy(src: Path) -> Iterator[Path]:
    """Yield a writable copy of a cached catalog directory inside a temporary directory."""
    with tempfile.TemporaryDirectory() as tmp:
        yield copy_catalog_fixture(src, Path(tmp) / "catalog")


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


def build_sample_catalog(
    work_dir: Path,
    plugin_id: str = "demoapp",
    version: str = "0.1.0",
    numeric_id: int = 12001,
    port: int = 19001,
    *,
    signing_key: Path | None = None,
    first_party_socket_bridge: bool = False,
    data_version: int | None = None,
    min_data_version: int | None = None,
) -> tuple[Path, Path, str]:
    """Return a signed single-plugin catalog, an external trust anchor, and its fingerprint."""
    key_path = signing_key or work_dir / "keys" / "test-signing.pem"
    catalog_dir = work_dir / "catalog"
    pub_key = work_dir / "keys" / "public.pem"
    fingerprint = ensure_signing_key(key_path, pub_key, create=True)
    catalog_dir.mkdir(parents=True, exist_ok=True)
    (catalog_dir / "repository-public.pem").write_bytes(pub_key.read_bytes())
    (catalog_dir / "repository-public.sha256").write_text(fingerprint + "\n", encoding="ascii")

    src_bundle = work_dir / f"src-{plugin_id}-{version}"
    (src_bundle / "runtime").mkdir(parents=True, exist_ok=True)
    (src_bundle / "ui").mkdir(parents=True, exist_ok=True)
    (src_bundle / "config").mkdir(parents=True, exist_ok=True)
    (src_bundle / "runtime" / "server.py").write_text(f"# {plugin_id} {version}\n", encoding="utf-8")
    (src_bundle / "ui" / "index.html").write_text(f"<h1>{plugin_id} {version}</h1>\n", encoding="utf-8")
    icon_bytes = (REPO_ROOT / "adapters/devicemanager/assets/devicemanager.png").read_bytes()
    (src_bundle / "icon").write_bytes(icon_bytes)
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
    if first_party_socket_bridge:
        manifest["firstPartySocketBridge"] = True
    if data_version is not None:
        manifest["dataVersion"] = data_version
    if min_data_version is not None:
        manifest["minDataVersion"] = min_data_version
    validate_manifest(manifest)
    (src_bundle / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    bundle_rel = f"bundles/{plugin_id}-{version}.bundle.zip"
    sig_rel = f"{bundle_rel}.sig"
    icon_rel = f"icons/{plugin_id}.png"
    bundle_file = catalog_dir / bundle_rel
    sig_file = catalog_dir / sig_rel
    icon_file = catalog_dir / icon_rel
    icon_file.parent.mkdir(parents=True, exist_ok=True)
    icon_file.write_bytes(icon_bytes)
    pack_deterministic_zip(src_bundle, bundle_file)
    sign_detached(bundle_file, key_path, sig_file)

    catalog = {
        "schemaVersion": 1,
        "name": "测试插件目录",
        "generatedAt": 1762420000,
        "packages": [{
            "id": plugin_id, "name": "示例插件", "version": version, "summary": "离线隔离验证包",
            "category": "files", "navigation": {"entryPath": f"/plugin/u10001/{plugin_id}/index.html#/"},
            "bundle": bundle_rel, "signature": sig_rel, "sha256": sha256_digest(bundle_file),
            "icon": icon_rel, "channel": "stable",
        }],
    }
    if first_party_socket_bridge:
        catalog["packages"][0]["firstPartySocketBridge"] = True
    if data_version is not None:
        catalog["packages"][0]["dataVersion"] = data_version
    if min_data_version is not None:
        catalog["packages"][0]["minDataVersion"] = min_data_version
    catalog_path = catalog_dir / "catalog.json"
    catalog_path.write_text(json.dumps(catalog, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    sign_detached(catalog_path, key_path, catalog_dir / "catalog.json.sig")
    checksums = "".join(
        f"{sha256_digest(p)}  {p.relative_to(catalog_dir).as_posix()}\n"
        for p in sorted(catalog_dir.rglob("*")) if p.is_file()
    )
    (catalog_dir / "SHA256SUMS.txt").write_text(checksums, encoding="ascii")
    return catalog_dir, pub_key, fingerprint


def snapshot_tree(root: Path) -> dict[str, bytes | None]:
    snap: dict[str, bytes | None] = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        snap[rel] = p.read_bytes() if (p.is_file() and not p.is_symlink()) else None
    return snap

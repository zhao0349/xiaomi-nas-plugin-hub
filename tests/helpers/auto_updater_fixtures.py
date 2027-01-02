"""Tests for smart idle auto-update engine, release/catalog policy flags, and plugin /healthz contract."""

from __future__ import annotations

from contextlib import closing
import hashlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from hub import auto_updater as auto_mod
from hub import diagnostics as diag_mod
from hub import distribution as dist_mod
from hub import stable_release, updater
from hub.auto_updater import AutoUpdater, HostLoadSampler, IdleProfile, probe_plugin_healthz
from hub.deploy import deploy_install
from hub.installer import HubError, HubInstaller
from hub.manifest import load_verified_catalog, validate_manifest
from hub.notification_reporter import HubNotificationReporter
from hub.operations import HubOperationCoordinator
from hub.security import ZeroTrustPluginHTTPServer, ZeroTrustPluginRequestHandler
from hub.server import HubRequestHandler, HubWebServer
from hub.services.cloudsync_service import CloudSyncBackend
from adapters.dockerctl.runtime.xmhub_dockerctl import DockerCtlBackend
from hub.services.download_service import DownloadBackend
from adapters.nvr.runtime.xmhub_nvr import NvrHTTPServer
from adapters.pcbackup.runtime.xmhub_pcbackup import PcBackupBackend, PcBackupHTTPServer
from adapters.webdav.runtime.xmhub_webdav import WebdavBackend
from hub.signing import ensure_signing_key, pack_deterministic_zip, sha256_digest, sign_detached
from hub.version import HUB_VERSION, parse_version
from plugin_sdk import runtime as sdk_runtime
from scripts import prepare_catalog_branch, publish_signed_release
from scripts.build_bootstrap import BOOTSTRAP_PATHS, build_archive
from tests._helpers import (
    FakeClock,
    REPO_ROOT,
    UnixHTTPHandler,
    build_sample_catalog,
    json_request,
    start_test_server,
)


def _load_dm_module():
    path = REPO_ROOT / "adapters" / "devicemanager" / "runtime" / "server.py"
    import importlib.util

    spec = importlib.util.spec_from_file_location("test_dm_auto_update_mod", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["test_dm_auto_update_mod"] = mod
    spec.loader.exec_module(mod)
    return mod


def _sample_icon_bytes() -> bytes:
    return (REPO_ROOT / "adapters/devicemanager/assets/devicemanager.png").read_bytes()


def _build_plugin_release(
    work: Path,
    key_path: Path,
    *,
    plugin_id: str,
    name: str,
    version: str,
    numeric_id: int,
    port: int,
    data_version: int | None = None,
    min_data_version: int | None = None,
    min_hub_version: str | None = None,
    auto_update: bool | None = None,
    suppress_update: bool | None = None,
    extension: dict | None = None,
    include_signer_pem: Path | None = None,
) -> tuple[Path, dict, bytes]:
    src = work / f"src-{plugin_id}-{version}"
    (src / "runtime").mkdir(parents=True, exist_ok=True)
    (src / "ui").mkdir(parents=True, exist_ok=True)
    (src / "config").mkdir(parents=True, exist_ok=True)
    (src / "runtime" / "server.py").write_text(f"# {plugin_id} {version}\n", encoding="utf-8")
    (src / "ui" / "index.html").write_text(f"<h1>{name} {version}</h1>\n", encoding="utf-8")
    icon_bytes = _sample_icon_bytes()
    (src / "icon").write_bytes(icon_bytes)
    service_name = f"xiaomi-{plugin_id}.service"
    nginx_name = f"xiaomi-{plugin_id}.conf"
    (src / "config" / service_name).write_text("[Service]\nEnvironment=NAS_USER=__NAS_USER_ID__\n", encoding="utf-8")
    (src / "config" / nginx_name).write_text("# user=__NAS_USER_ID__ uid=__NAS_UID__\n", encoding="utf-8")

    manifest: dict = {
        "schemaVersion": 1,
        "id": plugin_id,
        "name": name,
        "version": version,
        "summary": f"{name} v{version}",
        "category": "files",
        "pluginId": numeric_id,
        "port": port,
        "paths": {"releaseRoot": f"/data/plugin/{plugin_id}", "uiKey": plugin_id, "iconName": f"{plugin_id}.icon"},
        "service": service_name,
        "nginx": nginx_name,
        "healthPath": "/healthz",
        "registry": {
            "icon": f"/icon/{plugin_id}.icon",
            "frontend": {"title": name, "type": "url", "sortid": numeric_id},
            "info": {"tags": ["tool"], "publisher": "community"},
        },
    }
    if data_version is not None:
        manifest["dataVersion"] = data_version
    if min_data_version is not None:
        manifest["minDataVersion"] = min_data_version
    if min_hub_version is not None or extension is not None:
        manifest["entry"] = {"type": "unix-http"}
        manifest["extension"] = extension or {
            "author": "Tester",
            "source": "https://example.com/" + plugin_id,
            "license": "MIT",
            "minHubVersion": min_hub_version or HUB_VERSION,
            "architecture": "any",
        }
    if auto_update is not None:
        manifest["autoUpdate"] = auto_update
    if suppress_update is not None:
        manifest["suppressUpdate"] = suppress_update
    validate_manifest(manifest)
    (src / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    bundles_dir = work / "built-bundles"
    bundles_dir.mkdir(parents=True, exist_ok=True)
    bundle_zip = bundles_dir / f"{plugin_id}-{version}.bundle.zip"
    bundle_sig = bundles_dir / f"{plugin_id}-{version}.bundle.zip.sig"
    pack_deterministic_zip(src, bundle_zip)
    sign_detached(bundle_zip, key_path, bundle_sig)

    mihub_name = f"{plugin_id}-{version}.mihub"
    mihub_path = bundles_dir / mihub_name
    with zipfile.ZipFile(mihub_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.write(bundle_zip, "package.zip")
        zf.write(bundle_sig, "package.sig")
        if include_signer_pem is not None:
            zf.write(include_signer_pem, "signer.pem")

    tag = f"plugin-{plugin_id}-v{version}"
    entry = prepare_catalog_branch.package_entry(
        manifest,
        tag=tag,
        asset_size=mihub_path.stat().st_size,
        bundle_sha256=sha256_digest(bundle_zip),
        icon_sha256=hashlib.sha256(icon_bytes).hexdigest(),
        channel="stable",
    )
    return mihub_path, entry, icon_bytes


def _write_signed_repo_catalog(
    catalog_dir: Path,
    key_path: Path,
    pub_key: Path,
    packages: list[dict],
    icons: dict[str, bytes],
    *,
    bundles_dir: Path | None = None,
    generated_at: int = 1762420000,
) -> None:
    catalog_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(pub_key, catalog_dir / "repository-public.pem")
    icons_dir = catalog_dir / "icons"
    icons_dir.mkdir(parents=True, exist_ok=True)
    for pid, raw in icons.items():
        (icons_dir / f"{pid}.png").write_bytes(raw)
    if bundles_dir is not None and bundles_dir.is_dir():
        dest_bundles = catalog_dir / "bundles"
        dest_bundles.mkdir(parents=True, exist_ok=True)
        for p in bundles_dir.iterdir():
            if p.name.endswith(".bundle.zip") or p.name.endswith(".bundle.zip.sig"):
                shutil.copyfile(p, dest_bundles / p.name)
    doc = {
        "schemaVersion": 1,
        "name": "测试软件源",
        "generatedAt": generated_at,
        "packages": packages,
    }
    cat_file = catalog_dir / "catalog.json"
    cat_file.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    sign_detached(cat_file, key_path, catalog_dir / "catalog.json.sig")

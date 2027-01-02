"""Security, sanitization, size-budget, enrichment, and parity tests for hub.diagnostics."""

from __future__ import annotations

import base64
import hashlib
import http.client
import http.cookiejar
import http.server
import json
import os
import re
import socket
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hub import cli as hub_cli
from hub import deploy as deploy_mod
from hub import diagnostics as diag_mod
from hub import download_bridge as dl_bridge_mod
from hub.developer_mode import DeveloperModeStore
from hub.installer import HubInstaller
from hub.server import HubWebServer
from hub.signing import ensure_signing_key, sign_detached
from hub.version import HUB_VERSION
from tests._helpers import build_sample_catalog, json_request, snapshot_tree, start_test_server


def _jlog(msg: str, *, priority: str = "6", ts: str = "1762420000123456") -> str:
    return json.dumps(
        {
            "__REALTIME_TIMESTAMP": ts,
            "PRIORITY": priority,
            "MESSAGE": msg,
        },
        ensure_ascii=False,
    )


def _make_signed_third_party_source(work_dir: Path, *, plugin_id: str = "quicknote", version: str = "0.2.5") -> tuple[dict, str]:
    priv = work_dir / "tp-priv.pem"
    pub = work_dir / "tp-pub.pem"
    fp = ensure_signing_key(priv, pub, create=True)
    pem_text = pub.read_text(encoding="ascii")
    cat_obj = {
        "schemaVersion": 1,
        "generatedAt": 1765001234,
        "name": "社区第三方源",
        "packages": [
            {
                "id": plugin_id,
                "name": "NAS 便笺",
                "version": version,
                "category": "files",
                "summary": "轻量便笺",
                "releaseTag": f"v{version}",
                "assetName": f"{plugin_id}-{version}.mihub",
                "assetSize": 1024,
                "sha256": "a" * 64,
                "iconSha256": "b" * 64,
                "bundle": f"bundles/{plugin_id}-{version}.mihub",
                "signature": f"bundles/{plugin_id}-{version}.mihub.sig",
                "icon": f"icons/{plugin_id}.png",
            }
        ],
    }
    cat_bytes = json.dumps(cat_obj, ensure_ascii=False, indent=2).encode("utf-8")
    cat_file = work_dir / "tp-catalog.json"
    sig_file = work_dir / "tp-catalog.json.sig"
    cat_file.write_bytes(cat_bytes)
    sign_detached(cat_file, priv, sig_file)
    sig_bytes = sig_file.read_bytes()
    url = "https://example.invalid/quicknote/catalog.json"
    sid = hashlib.sha256(f"{url}\n{fp}".encode("utf-8")).hexdigest()
    sub = {
        "id": sid,
        "name": "社区第三方源",
        "url": url,
        "fingerprint": fp,
        "pem": pem_text,
        "enabled": True,
    }
    cache_blob = [
        base64.b64encode(cat_bytes).decode("ascii"),
        base64.b64encode(sig_bytes).decode("ascii"),
    ]
    return sub, json.dumps(cache_blob)


def _write_managed_state(
    root: Path,
    *,
    plugin_id: str,
    name: str,
    version: str,
    plugin_num_id: int,
    port: int,
    service: str,
    nginx: str,
    entry_unix_http: bool = False,
    first_party_bridge: bool = False,
    native_projected: bool = False,
    source_id: str = "official",
    source_name: str = "内置第一方源",
    signer_fp: str | None = None,
) -> None:
    state_dir = root / "data/plugin/plugin-hub/state"
    state_dir.mkdir(parents=True, exist_ok=True)
    manifest: dict = {
        "schemaVersion": 1,
        "id": plugin_id,
        "name": name,
        "version": version,
        "pluginId": plugin_num_id,
        "port": port,
        "paths": {
            "releaseRoot": f"/data/plugin/{plugin_id}",
            "uiKey": plugin_id,
            "iconName": f"{plugin_id}.icon",
        },
        "service": service,
        "nginx": nginx,
        "healthPath": "/healthz",
        "registry": {"info": {}},
    }
    if first_party_bridge:
        manifest["firstPartySocketBridge"] = True
    if entry_unix_http:
        manifest["entry"] = {"type": "unix-http"}
        manifest["extension"] = {
            "author": "Community",
            "source": "https://example.invalid/plugin",
            "license": "GPL-3.0-only",
            "minHubVersion": "1.3.2",
            "architecture": "linux-arm64",
        }
    payload = {
        "managed": True,
        "userId": "u10001",
        "installedAt": 1765000000,
        "sourceId": source_id,
        "sourceName": source_name,
        "signerFingerprint": signer_fp,
        "nativeProjected": native_projected,
        "manifest": manifest,
    }
    (state_dir / f"{plugin_id}.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


class _AfUnixHealthHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:
        return

    def do_GET(self) -> None:
        if self.path == "/healthz":
            body = json.dumps(
                {
                    "ok": True,
                    "deferUpdate": True,
                    "deferReason": "正在处理 /nas/pool0/u10001/data/private-clip.mp4 转码",
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()


class HubDiagnosticsTestBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls._work = Path(cls._tmp.name)
        cls._cat_dir, cls._pub_key, cls._fp = build_sample_catalog(
            cls._work, version="1.0.0", plugin_id="dockerctl"
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def _prepare_nas_with_secrets(self, root: Path, *, plant_corrupt_lan_auth: bool = True) -> dict[str, str]:
        deploy_mod.deploy_install(
            user_id="u10001",
            catalog_dir=self._cat_dir,
            root=root,
            public_key_sha256=self._fp,
            initial_password_reader=lambda: "test-password-for-diag-api",
        )
        hub_base = root / "data/plugin/plugin-hub"
        anchor = hub_base / "trusted-repository-public.pem"
        inst = HubInstaller(
            catalog_dir=self._cat_dir,
            public_key=anchor,
            user_id="u10001",
            root=root,
            execute_system=False,
        )
        inst.install("dockerctl")

        secrets_planted = {
            "proxy_token": "SENTINEL_GATEWAY_PROXY_TOKEN_ABCDEF",
            "session_key": "SENTINEL_SESSION_SIGNING_MATERIAL",
            "lan_hash": "SENTINEL_LAN_PASSWORD_HASH_XYZ",
            "plugin_cookie": "SENTINEL_115_COOKIE_SECRET",
            "pool_file": "private-tax-2026-statement.pdf",
        }
        (hub_base / "gateway-proxy-token").write_text(secrets_planted["proxy_token"], encoding="utf-8")
        (hub_base / "session-signing.key").write_text(secrets_planted["session_key"], encoding="utf-8")
        sec_dir = hub_base / "security"
        sec_dir.mkdir(parents=True, exist_ok=True)
        if plant_corrupt_lan_auth:
            (sec_dir / "lan-auth.json").write_text(
                json.dumps({"passwordHash": secrets_planted["lan_hash"]}),
                encoding="utf-8",
            )
        dev_pending_status = DeveloperModeStore(sec_dir)._apply_transition("request")
        secrets_planted["dev_pending_code"] = str(dev_pending_status["pendingCode"])

        with tempfile.TemporaryDirectory() as tp_tmp:
            sub, cache_text = _make_signed_third_party_source(Path(tp_tmp))
            pem_lines = [line.strip() for line in sub["pem"].splitlines() if line.strip() and "BEGIN" not in line and "END" not in line]
            secrets_planted["source_pem_body"] = pem_lines[0]
            ms_dir = hub_base / "market-sources"
            ms_dir.mkdir(parents=True, exist_ok=True)
            (ms_dir / "subscriptions.json").write_text(json.dumps([sub]), encoding="utf-8")
            (ms_dir / f"{sub['id']}.json").write_text(cache_text, encoding="utf-8")

        cfg_dir = root / "data/backup/plugins/115sync/state"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / "secrets.json").write_text(
            json.dumps({"cookie": secrets_planted["plugin_cookie"]}),
            encoding="utf-8",
        )
        pool_file = root / "nas/pool0/u10001/data" / secrets_planted["pool_file"]
        pool_file.parent.mkdir(parents=True, exist_ok=True)
        pool_file.write_text("sensitive pdf bytes", encoding="utf-8")
        return secrets_planted

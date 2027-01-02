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
from shared.plugin_runtime import download_bridge as dl_bridge_mod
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


class HubDiagnosticsTest(unittest.TestCase):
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

    def test_planted_secrets_excluded_and_default_logs_off_and_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            root = work / "nas"
            root.mkdir()
            planted = self._prepare_nas_with_secrets(root)
            before = snapshot_tree(root)

            called_units: list[str] = []

            def _unexpected_runner(unit: str, *_a):
                called_units.append(unit)
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            report = diag_mod.collect_diagnostics(
                root=root,
                catalog_dir=root / "data/plugin/plugin-hub/catalog",
                public_key=root / "data/plugin/plugin-hub/trusted-repository-public.pem",
                user_id="u10001",
                include_logs=False,
                log_runner=_unexpected_runner,
            )
            after = snapshot_tree(root)
            self.assertEqual(before, after)
            self.assertEqual(called_units, [])
            self.assertEqual(report["schemaVersion"], 2)
            self.assertEqual(report["options"]["windowMinutes"], 60)
            self.assertFalse(report["options"]["includeLogs"])
            self.assertFalse(report["logs"]["enabled"])
            self.assertEqual(report["sectionStatus"]["logs"], "skipped")
            self.assertEqual(report["hub"]["version"], HUB_VERSION)
            self.assertEqual(report["hub"]["trustAnchor"]["sha256"], self._fp)
            self.assertTrue(report["hub"]["filesPresence"]["poolHotplugHook"])
            self.assertEqual(
                report["hub"]["dockerMountGuard"],
                {"status": "not_run", "restartAttempted": False},
            )
            self.assertEqual(report["hub"]["developerMode"]["state"], "PENDING")
            self.assertFalse(report["hub"]["developerMode"]["enabled"])
            self.assertEqual(report["hub"]["services"]["hub"]["activeState"], "unknown")
            self.assertEqual(report["hub"]["dependencyServices"]["nginx"]["unit"], "nginx.service")
            self.assertGreaterEqual(len(report["hub"]["marketSources"]), 2)
            self.assertTrue(all("pem" not in src for src in report["hub"]["marketSources"]))

            serialized = json.dumps(report, ensure_ascii=False)
            self.assertLessEqual(len(serialized.encode("utf-8")), diag_mod.MAX_DIAGNOSTICS_BYTES)
            for label, secret_val in planted.items():
                self.assertNotIn(secret_val, serialized, f"Leaked {label}")
            self.assertNotIn("sshApproveCommand", serialized)
            self.assertNotIn("pendingCode", serialized)

            # Verify read-only even on a completely blank root via CLI (zero directories created!)
            virgin_root = work / "virgin-nas"
            virgin_root.mkdir()
            before_virgin = snapshot_tree(virgin_root)
            with patch("sys.stdout") as mock_out:
                rc = hub_cli.main(
                    [
                        "--catalog-dir",
                        str(virgin_root / "data/plugin/plugin-hub/catalog"),
                        "--public-key",
                        str(virgin_root / "data/plugin/plugin-hub/trusted-repository-public.pem"),
                        "--user-id",
                        "u10001",
                        "--root",
                        str(virgin_root),
                        "--no-system",
                        "diagnostics",
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertEqual(before_virgin, snapshot_tree(virgin_root))
            self.assertFalse((virgin_root / "data").exists())
            self.assertTrue(mock_out.write.called)

    def test_micloud_credential_fields_share_emit_and_export_redaction(self) -> None:
        from shared.plugin_runtime.log_utils import redact_secrets

        fields = ("serviceToken=fixture_alpha ssecurity=fixture_beta passToken=fixture_gamma "
                  "trust_device_auth_token=fixture_delta lanPassword=fixture_epsilon "
                  "account.serviceToken=fixture_zeta sessionToken=fixture_session "
                  "SessionToken=fixture_capital idToken=fixture_id csrfToken=fixture_csrf "
                  "cookieToken=fixture_cookie vendorSessionToken=fixture_vendor "
                  "max_tokens=123 token_count=4 tokenCounter=2 appKeyVersion=1")
        for cleaned in (redact_secrets(fields), diag_mod.sanitize_log_message(fields, max_chars=None)[0]):
            self.assertNotIn("fixture_", cleaned)
            self.assertIn("max_tokens=123", cleaned)
            self.assertIn("token_count=4", cleaned)
            self.assertIn("tokenCounter=2 appKeyVersion=1", cleaned)
        self.assertNotIn("fixture_key", redact_secrets("private_key=fixture_key"))
        self.assertIsNone(diag_mod.sanitize_log_message("private_key=fixture_key")[0])
        for line in ('{"serviceToken":"fixture_alpha","ssecurity":"fixture_beta"}',
                     '{"sessionToken":"fixture_session","stage":"safe"}',
                     '{"raw_cookie":"a=fixture_alpha;b=fixture_beta","stage":"safe"}',
                     'Cookie: arbitrary=fixture_alpha; second=fixture_beta',
                     'Set-Cookie: alias=fixture_alpha; second=fixture_beta'):
            self.assertIsNone(diag_mod.sanitize_log_message(line)[0])
            self.assertNotIn("fixture_", redact_secrets(line))
        for line in ("raw_cookie=a=fixture_alpha;b=fixture_beta",
                     "upstream.set-cookie:a=fixture_alpha;b=fixture_beta"):
            sanitized, reason = diag_mod.sanitize_log_message(line, max_chars=None)
            self.assertIsNone(reason)
            self.assertNotIn("fixture_", sanitized)
        # The export helper must not inherit the writer's 16 KiB input cap:
        # both a late credential and the useful tail have to be handled.
        long = "x" * 20000 + " serviceToken=fixture_late completed"
        clean, reason = diag_mod.sanitize_log_message(long, max_chars=None)
        self.assertIsNone(reason)
        self.assertTrue(clean.endswith("serviceToken=[REDACTED] completed"))
        self.assertGreater(len(clean), 20000)

    def test_malicious_log_redaction_dropping_and_non_managed_unit_exclusion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nas"
            root.mkdir()
            self._prepare_nas_with_secrets(root)

            # Register valid nvr, songloft (unix-http external), and community quicknote plugins
            _write_managed_state(
                root,
                plugin_id="nvr",
                name="摄像头录像",
                version="0.1.1",
                plugin_num_id=11005,
                port=18124,
                service="xiaomi-nvr.service",
                nginx="xiaomi-nvr.conf",
                first_party_bridge=True,
                native_projected=True,
                signer_fp=self._fp,
            )
            _write_managed_state(
                root,
                plugin_id="songloft",
                name="小爱点歌台",
                version="0.1.8",
                plugin_num_id=11006,
                port=18127,
                service="xmhub-songloft.service",
                nginx="xmhub-songloft.conf",
                entry_unix_http=True,
                native_projected=True,
                signer_fp=self._fp,
            )
            _write_managed_state(
                root,
                plugin_id="quicknote",
                name="NAS 便笺",
                version="0.2.0",
                plugin_num_id=59013,
                port=19883,
                service="xmhub-quicknote.service",
                nginx="xmhub-quicknote.conf",
                entry_unix_http=True,
                native_projected=True,
                source_id="manual",
                source_name="手动安装",
                signer_fp=None,
            )
            (root / "data/plugin/plugin-hub/native-projections.json").write_text(
                json.dumps({"xmhubnvr": {"id": 11109}, "xmhubapp11006": {"id": 11006}, "xmhubapp59013": {"id": 59013}}),
                encoding="utf-8",
            )

            # Inject a tampered non-managed unit name in a state file to prove unit allowlist still blocks it
            evil_state = root / "data/plugin/plugin-hub/state/evilapp.json"
            evil_state.write_text(
                json.dumps(
                    {
                        "managed": True,
                        "userId": "u10001",
                        "manifest": {
                            "schemaVersion": 1,
                            "id": "evilapp",
                            "name": "Evil",
                            "version": "1.0.0",
                            "pluginId": 99999,
                            "port": 19999,
                            "paths": {"releaseRoot": "/data/plugin/evilapp", "uiKey": "evilapp", "iconName": "evil.icon"},
                            "service": "sshd.service",
                            "nginx": "xiaomi-evil.conf",
                            "healthPath": "/healthz",
                            "registry": {"info": {}},
                        },
                    }
                ),
                encoding="utf-8",
            )

            inspected_units: list[str] = []

            def _mock_svc(unit: str) -> str:
                inspected_units.append(unit)
                return "active"

            queried_units: list[str] = []

            def _mock_journal(unit: str, _win: int, _to: float):
                queried_units.append(unit)
                lines = [
                    _jlog("-----BEGIN " + "EC PRIVATE KEY----- SECRET_PEM_DATA"),
                    _jlog("Cookie: xiaomi_plugin_hub_session=TOPSECRET_SESSION_VAL"),
                    _jlog("Authorization: Bearer TOPSECRET_BEARER_TOKEN"),
                    _jlog("Header dump X-Hub-Session: TOPSECRET_HUB_HDR"),
                    _jlog("header X-Nvr-Session: NVR_PRIVATE_FIXTURE"),
                    _jlog("header X-Songloft-Session: SONGLOFT_PRIVATE_FIXTURE"),
                    _jlog("grant xiaomi_nvr_media_session=NVR_PRIVATE_FIXTURE"),
                    _jlog("connection rtsps://owner:NVR_PRIVATE_FIXTURE@camera.invalid/video"),
                    _jlog("Env ADMIN_TOKEN=TOPSECRET_ENV_VAL"),
                    _jlog(json.dumps({"access_token": "PRIVATE_LOG_FIXTURE"})),
                    _jlog("binary garbage \x00\x01\x02\x03\x04\x05\x06\x07"),
                    _jlog("sync failed url=https://admin:SecretPass123@nas.lan:8443/upload?token=LeakQuery99"),
                    _jlog("read error at /nas/pool0/u10001/data/private-photo-2026.jpg token=SecretInlineVal"),
                    _jlog("backup scan /nas/pool1/u10001/media/private-archive-2026.mkv"),
                    _jlog("Traceback (most recent call last): ValueError: benign python stderr", priority="6"),
                    _jlog("ui notice <script>alert(1)</script> benign error", priority="3"),
                ]
                return SimpleNamespace(returncode=0, stdout="\n".join(lines), stderr="")

            report = diag_mod.collect_diagnostics(
                root=root,
                catalog_dir=root / "data/plugin/plugin-hub/catalog",
                public_key=root / "data/plugin/plugin-hub/trusted-repository-public.pem",
                user_id="u10001",
                include_logs=True,
                log_runner=_mock_journal,
                service_inspector=_mock_svc,
            )
            self.assertNotIn("sshd.service", inspected_units)
            self.assertNotIn("sshd.service", queried_units)
            self.assertEqual(
                queried_units,
                [
                    "xiaomi-plugin-hub.service",
                    "xiaomi-plugin-hub-restore.service",
                    "syslog:xiaomi-plugin-hub-restore",
                    "xiaomi-plugin-hub-update.service",
                    "xiaomi-dockerctl.service",
                    "xiaomi-nvr.service",
                    "xmhub-quicknote.service",
                    "xmhub-songloft.service",
                ],
            )
            pkg_by_id = {p["id"]: p for p in report["plugins"]["packages"]}
            self.assertEqual(pkg_by_id["evilapp"]["serviceStatus"]["allowed"], False)
            self.assertEqual(pkg_by_id["songloft"]["nativeProjected"], True)
            self.assertEqual(pkg_by_id["songloft"]["nativeProjectionKey"], "xmhubapp11006")
            self.assertEqual(pkg_by_id["quicknote"]["nativeProjected"], True)
            self.assertEqual(pkg_by_id["quicknote"]["nativeProjectionKey"], "xmhubapp59013")
            self.assertEqual(pkg_by_id["quicknote"]["signatureStatus"], "unsigned")
            self.assertEqual(pkg_by_id["nvr"]["unixSocket"]["proxyUser"], "www-data")
            self.assertEqual(pkg_by_id["songloft"]["unixSocket"]["proxyUser"], "root")
            self.assertEqual(pkg_by_id["quicknote"]["unixSocket"]["proxyUser"], "root")
            self.assertEqual(report["hub"]["unixSocket"]["proxyUser"], "www-data")
            self.assertEqual(
                report["hub"]["nativeProjectionKeys"],
                ["xmhubapp11006", "xmhubapp59013", "xmhubnvr"],
            )
            self.assertGreater(report["logs"]["droppedUnsafeCount"], 0)
            serialized = json.dumps(report, ensure_ascii=False)
            for forbidden in (
                "SECRET_PEM_DATA",
                "TOPSECRET_SESSION_VAL",
                "TOPSECRET_BEARER_TOKEN",
                "TOPSECRET_HUB_HDR",
                "NVR_PRIVATE_FIXTURE",
                "SONGLOFT_PRIVATE_FIXTURE",
                "TOPSECRET_ENV_VAL",
                "PRIVATE_LOG_FIXTURE",
                "SecretPass123",
                "LeakQuery99",
                "private-photo-2026.jpg",
                "private-archive-2026.mkv",
                "SecretInlineVal",
            ):
                self.assertNotIn(forbidden, serialized)
            self.assertIn("Traceback (most recent call last): ValueError: benign python stderr", serialized)
            self.assertIn("/nas/pool0/[REDACTED_USER_PATH]", serialized)
            self.assertIn("/nas/pool1/[REDACTED_USER_PATH]", serialized)
            self.assertIn("https://[REDACTED]@nas.lan:8443/upload?[REDACTED]", serialized)
            self.assertIn("<script>alert(1)</script>", serialized)

    def test_enrichment_sources_operations_autoupdate_systemctl_socket_and_healthz(self) -> None:
        # 1. systemctl show parser handles [not set], UINT64_MAX sentinel, exit codes, and restart counts
        parsed_sys = diag_mod._parse_systemctl_show_output(
            "\n".join(
                [
                    "Id=xiaomi-plugin-hub.service",
                    "LoadState=loaded",
                    "ActiveState=active",
                    "SubState=running",
                    "Result=success",
                    "ExecMainStatus=0",
                    "NRestarts=1",
                    "MemoryCurrent=41943040",
                    "",
                    "Id=xiaomi-nvr.service",
                    "LoadState=loaded",
                    "ActiveState=failed",
                    "SubState=failed",
                    "Result=exit-code",
                    "ExecMainStatus=209",
                    "NRestarts=4",
                    "MemoryCurrent=18446744073709551615",
                    "",
                    "Id=docker.service",
                    "LoadState=not-found",
                    "ActiveState=inactive",
                    "SubState=dead",
                    "Result=success",
                    "ExecMainStatus=0",
                    "NRestarts=0",
                    "MemoryCurrent=[not set]",
                ]
            ),
            ["xiaomi-plugin-hub.service", "xiaomi-nvr.service", "docker.service"],
        )
        self.assertEqual(parsed_sys["xiaomi-plugin-hub.service"]["memoryCurrentBytes"], 41943040)
        self.assertEqual(parsed_sys["xiaomi-nvr.service"]["execMainStatus"], 209)
        self.assertEqual(parsed_sys["xiaomi-nvr.service"]["nRestarts"], 4)
        self.assertIsNone(parsed_sys["xiaomi-nvr.service"]["memoryCurrentBytes"])
        self.assertIsNone(parsed_sys["docker.service"]["memoryCurrentBytes"])
        self.assertEqual(parsed_sys["docker.service"]["loadState"], "not-found")

        # 2. Direct AF_UNIX socket inspection & /healthz prober (including deferReason redaction)
        if hasattr(socket, "AF_UNIX"):
            with tempfile.TemporaryDirectory() as sock_tmp:
                sock_root = Path(sock_tmp)
                sock_dir = sock_root / "run/xiaomi-nvr"
                sock_dir.mkdir(parents=True, exist_ok=True)
                os.chmod(sock_dir, 0o755)
                sock_file = sock_dir / "http.sock"
                srv = socketserver.ThreadingUnixStreamServer(str(sock_file), _AfUnixHealthHandler)
                os.chmod(sock_file, 0o666)
                t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
                t.start()
                try:
                    sock_meta = diag_mod._inspect_unix_socket(sock_root, "/run/xiaomi-nvr/http.sock")
                    self.assertTrue(sock_meta["present"])
                    self.assertTrue(sock_meta["proxyAccessible"])
                    hz = diag_mod._default_healthz_prober(str(sock_file), "/healthz", 1.0)
                    self.assertEqual(hz["status"], "ok")
                    self.assertTrue(hz["reachable"])
                    self.assertEqual(hz["httpStatus"], 200)
                    self.assertTrue(hz["deferUpdate"])
                    self.assertIn("/nas/pool0/[REDACTED_USER_PATH]", hz["deferReason"])
                    self.assertNotIn("private-clip.mp4", hz["deferReason"])

                    # SDK unix-http sockets are 0600 by design and only reached by the root gateway.
                    os.chmod(sock_dir, 0o700)
                    os.chmod(sock_file, 0o600)
                    www_meta = diag_mod._inspect_unix_socket(sock_root, "/run/xiaomi-nvr/http.sock")
                    self.assertEqual(www_meta["proxyUser"], "www-data")
                    self.assertFalse(www_meta["proxyAccessible"])
                    root_meta = diag_mod._inspect_unix_socket(
                        sock_root, "/run/xiaomi-nvr/http.sock", proxy_user="root"
                    )
                    self.assertEqual(root_meta["proxyUser"], "root")
                    self.assertEqual(root_meta["mode"], "0600")
                    self.assertTrue(root_meta["proxyAccessible"])
                finally:
                    srv.shutdown()
                    srv.server_close()

                missing_hz = diag_mod._default_healthz_prober(str(sock_dir / "absent.sock"), "/healthz", 1.0)
                self.assertEqual(missing_hz["status"], "socket_missing")
                self.assertFalse(missing_hz["reachable"])

        # 3. Full collect_diagnostics enrichment: update, autoUpdate, operations, marketSources, retained watermark, healthz
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nas"
            root.mkdir()
            self._prepare_nas_with_secrets(root, plant_corrupt_lan_auth=False)
            hub_base = root / "data/plugin/plugin-hub"

            # Enable developer mode cleanly and install third-party plugin matching subscriptions.json
            sec_dir = hub_base / "security"
            (sec_dir / "developer-mode.json").write_text(
                json.dumps(
                    {
                        "state": "ENABLED",
                        "enabledAtMs": 1765000000000,
                        "expiresAtMs": None,
                        "enabledVia": "ssh_approve",
                        "updatedAtMs": 1765000000000,
                    }
                ),
                encoding="utf-8",
            )
            os.chmod(sec_dir / "developer-mode.json", 0o600)

            subs = json.loads((hub_base / "market-sources/subscriptions.json").read_text(encoding="utf-8"))
            tp_sub = subs[0]
            _write_managed_state(
                root,
                plugin_id="quicknote",
                name="NAS 便笺",
                version="0.2.0",
                plugin_num_id=59013,
                port=19883,
                service="xmhub-quicknote.service",
                nginx="xmhub-quicknote.conf",
                entry_unix_http=True,
                native_projected=False,
                source_id=tp_sub["id"],
                source_name=tp_sub["name"],
                signer_fp=tp_sub["fingerprint"],
            )
            retained_dir = hub_base / "retained-data"
            retained_dir.mkdir(parents=True, exist_ok=True)
            (retained_dir / "quicknote.json").write_text(
                json.dumps({"schemaVersion": 1, "id": "quicknote", "userId": "u10001", "dataVersion": 3, "dataVersionExplicit": True}),
                encoding="utf-8",
            )

            update_dir = hub_base / "update"
            update_dir.mkdir(parents=True, exist_ok=True)
            (update_dir / "status.json").write_text(
                json.dumps(
                    {
                        "status": "failed",
                        "latestVersion": "1.3.5",
                        "message": "下载失败 url=https://user:SecretToken99@mirror.invalid/a.tar.gz?token=Leak",
                    }
                ),
                encoding="utf-8",
            )
            (update_dir / "auto-update-config.json").write_text(
                json.dumps({"autoUpdateHub": True, "autoUpdatePlugins": True, "includeThirdPartySources": True}),
                encoding="utf-8",
            )
            (update_dir / "auto-update-state.json").write_text(
                json.dumps(
                    {
                        "totalSampleHours": 52,
                        "lastCheckAt": 1765001000,
                        "nextCheckAt": 1765044200,
                        "failures": {
                            "plugin:quicknote": {
                                "targetName": "NAS 便笺",
                                "version": "0.2.5",
                                "count": 3,
                                "errorCode": "PLUGIN_INCOMPATIBLE",
                                "reason": "读取 /nas/pool0/u10001/data/secret-notes.txt 失败",
                                "paused": True,
                                "pausedAt": 1765000900,
                            }
                        },
                        "history": [
                            {
                                "timestamp": 1765000900,
                                "targetType": "plugin",
                                "targetId": "quicknote",
                                "targetName": "NAS 便笺",
                                "fromVersion": "0.2.0",
                                "toVersion": "0.2.5",
                                "status": "failed",
                                "reason": "Authorization: Bearer SECRET_AUTO_HIST_TOKEN",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            ops_records = [
                {
                    "operationId": f"op-{i}",
                    "kind": "plugin_install",
                    "target": "quicknote" if i == 11 else "dockerctl",
                    "operationStatus": "failed" if i == 11 else "succeeded",
                    "stage": "installing",
                    "errorCode": "INSTALL_FAILED" if i == 11 else None,
                    "error": "失败 path=/nas/pool0/u10001/data/private-doc.pdf" if i == 11 else None,
                    "startedAtMs": 1000 + i,
                    "updatedAtMs": 2000 + i,
                    "finishedAtMs": 2500 + i,
                }
                for i in range(12)
            ]
            (sec_dir / "operations-state.json").write_text(
                json.dumps({"version": 1, "operations": ops_records}),
                encoding="utf-8",
            )

            def _mock_svc(unit: str) -> dict:
                if unit == "xmhub-quicknote.service":
                    return {
                        "activeState": "failed",
                        "subState": "failed",
                        "result": "exit-code",
                        "execMainStatus": 209,
                        "nRestarts": 2,
                    }
                return {"activeState": "active", "subState": "running", "result": "success", "execMainStatus": 0}

            def _mock_hz(sock: str, _path: str, _to: float) -> dict:
                if "quicknote" in sock:
                    raise TimeoutError("timed out")
                return {
                    "status": "ok",
                    "reachable": True,
                    "httpStatus": 200,
                    "latencyMs": 4,
                    "deferUpdate": True,
                    "deferReason": "正在导出 /nas/pool0/u10001/data/export.zip",
                }

            report = diag_mod.collect_diagnostics(
                root=root,
                catalog_dir=hub_base / "catalog",
                public_key=hub_base / "trusted-repository-public.pem",
                user_id="u10001",
                include_logs=False,
                service_inspector=_mock_svc,
                healthz_prober=_mock_hz,
            )

            self.assertEqual(report["hub"]["developerMode"]["state"], "ENABLED")
            self.assertTrue(report["hub"]["developerMode"]["enabled"])
            self.assertEqual(report["hub"]["update"]["status"], "failed")
            self.assertNotIn("SecretToken99", report["hub"]["update"]["message"])
            self.assertIn("https://[REDACTED]@mirror.invalid/a.tar.gz?[REDACTED]", report["hub"]["update"]["message"])

            self.assertEqual(len(report["hub"]["recentOperations"]), 10)
            self.assertEqual(report["hub"]["recentOperations"][0]["operationId"], "op-11")
            self.assertIn("/nas/pool0/[REDACTED_USER_PATH]", report["hub"]["recentOperations"][0]["error"])
            self.assertNotIn("private-doc.pdf", report["hub"]["recentOperations"][0]["error"])

            au = report["hub"]["autoUpdate"]
            self.assertEqual(au["pausedCount"], 1)
            self.assertNotIn("secret-notes.txt", au["pausedTargets"][0]["reason"])
            self.assertEqual(au["recentHistory"][0]["reason"], "[REDACTED]")

            tp_diag = [s for s in report["hub"]["marketSources"] if s["id"] == tp_sub["id"]][0]
            self.assertTrue(tp_diag["cachePresent"])
            self.assertTrue(tp_diag["cacheVerified"])
            self.assertEqual(tp_diag["cachedPackageCount"], 1)
            self.assertEqual(tp_diag["cachedGeneratedAt"], 1765001234)
            self.assertNotIn("pem", tp_diag)

            pkg_by_id = {p["id"]: p for p in report["plugins"]["packages"]}
            qn = pkg_by_id["quicknote"]
            self.assertEqual(qn["catalogVersion"], "0.2.5")
            self.assertEqual(qn["storedDataVersion"], 3)
            self.assertEqual(qn["serviceStatus"]["execMainStatus"], 209)
            self.assertEqual(qn["healthz"]["status"], "error")
            self.assertFalse(qn["healthz"]["reachable"])
            self.assertEqual(report["plugins"]["unhealthyCount"], 1)
            self.assertIn("/nas/pool0/[REDACTED_USER_PATH]", report["hub"]["healthz"]["deferReason"])
            self.assertNotIn("export.zip", report["hub"]["healthz"]["deferReason"])

    def test_scoped_collection_reads_only_owned_state_unit_and_logs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            logs = root / "data/plugin/plugin-hub/logs"
            logs.mkdir(parents=True)
            for i, (pid, unit) in enumerate((("nvr", "xiaomi-nvr.service"), ("quicknote", "xmhub-quicknote.service"))):
                _write_managed_state(root, plugin_id=pid, name=pid, version="1.2.3", plugin_num_id=59071+i,
                                     port=18871+i, service=unit, nginx=f"{pid}.conf")
            (logs / "nvr.log").write_text("nvr-warning", encoding="utf-8")
            (logs / "quicknote.log").write_text("private-file", encoding="utf-8")
            (logs / "hub.log").write_text("other-scope", encoding="utf-8")
            state_reader = diag_mod.read_regular_file_bytes
            for pid, enabled in (("quicknote", True), ("nvr", True), ("nvr", False)):
                unit = "xiaomi-nvr.service" if pid == "nvr" else "xmhub-quicknote.service"
                with (
                    self.subTest(pid=pid, enabled=enabled),
                    patch.object(diag_mod, "read_regular_file_bytes", wraps=state_reader) as read_state,
                    patch.object(diag_mod, "_read_tail_regular_file", wraps=diag_mod._read_tail_regular_file) as read_tail,
                    patch.object(diag_mod, "_read_os_release_allowlist", side_effect=AssertionError),
                    patch.object(diag_mod, "_read_market_sources_readonly", side_effect=AssertionError),
                    patch.object(Path, "glob", side_effect=AssertionError),
                ):
                    inspected, queried = [], []
                    def journal(target, *_):
                        queried.append(target)
                        return SimpleNamespace(returncode=0, stdout=_jlog("event=test token=private-sentinel"))
                    report = diag_mod.collect_diagnostics(root=root, plugin_id=pid, include_logs=enabled,
                                service_inspector=lambda u: inspected.append(u) or "active", log_runner=journal)
                    self.assertEqual([c.args[0].name for c in read_state.call_args_list], [pid + ".json"])
                    self.assertEqual([c.args[0].name for c in read_tail.call_args_list],
                                     ["nvr.log"] if pid == "nvr" and enabled else [])
                    self.assertEqual((inspected, queried), ([unit], [unit] if enabled else []))
                    self.assertEqual(report["scope"], {"pluginId": pid})
                    self.assertEqual(report["hub"], {"version": HUB_VERSION})
                    self.assertEqual([p["id"] for p in report["plugins"]["packages"]], [pid])
                    for forbidden in ("host", "preflight"):
                        self.assertNotIn(forbidden, report)
                    for marker in ("private-file", "private-sentinel", "other-scope"):
                        self.assertNotIn(marker, json.dumps(report))
            for invalid in ("", "../other", 3, []):
                with self.assertRaises(ValueError):
                    diag_mod.collect_diagnostics(root=root, plugin_id=invalid)
            with self.assertRaises(diag_mod.DiagnosticPluginNotFound):
                diag_mod.collect_diagnostics(root=root, plugin_id="nvr", user_id="u20001")
            state_path = root / "data/plugin/plugin-hub/state/quicknote.json"
            data = json.loads(state_path.read_text())
            data["manifest"]["service"] = "xiaomi-plugin-hub.service"
            state_path.write_text(json.dumps(data))
            # A different, even otherwise allowlisted unit must never be queried for this ID.
            with patch.object(diag_mod, "_collect_persistent_logs", side_effect=AssertionError):
                report = diag_mod.collect_diagnostics(
                    root=root, plugin_id="quicknote", include_logs=True,
                    service_inspector=lambda *_: self.fail("unowned service query"),
                    log_runner=lambda *_: self.fail("unowned journal query"),
                )
            self.assertFalse(report["plugins"]["packages"][0]["serviceStatus"]["allowed"])
            self.assertEqual(report["logs"]["omittedUnits"], [{"unit": "xiaomi-plugin-hub.service",
                                                               "reason": "unsupported_service_unit"}])

    def test_scoped_nonstandard_service_installed_via_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalog, key, _ = build_sample_catalog(root / "source", plugin_id="demoapp")
            installer = HubInstaller(catalog, key, user_id="10001", root=root / "nas", execute_system=False)
            installer.install("demoapp")
            for enabled in (False, True):
                report = diag_mod.collect_diagnostics(
                    installer=installer, plugin_id="demoapp", include_logs=enabled,
                    service_inspector=lambda *_: self.fail("unsupported service query"),
                    log_runner=lambda *_: self.fail("unsupported journal query"),
                )
                pkg = report["plugins"]["packages"][0]
                self.assertEqual((pkg["id"], pkg["installedVersion"], pkg["status"]),
                                 ("demoapp", "0.1.0", "installed"))
                self.assertEqual(pkg["service"], "xiaomi-demoapp.service")
                self.assertFalse(pkg["serviceStatus"]["allowed"])
                self.assertEqual(report["logs"]["unitsQueried"], [])
                self.assertEqual(report["logs"]["persistentFilesRead"], [])
                self.assertEqual(report["logs"]["omittedUnits"], [
                    {"unit": "xiaomi-demoapp.service", "reason": "unsupported_service_unit"}
                ] if enabled else [])
                self.assertEqual(report["sectionStatus"]["logs"], "degraded" if enabled else "skipped")

    def test_journal_fetch_lookahead_counts_raw_rows_before_filtering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for full, limit_name in ((False, "MAX_LOG_FETCH_ENTRIES_PER_UNIT"), (True, "MAX_FULL_LOG_FETCH_ENTRIES_PER_UNIT")):
                for count in (2, 3):
                    rows = [_jlog("first"), _jlog("Cookie: private-sentinel"), _jlog("last")][-count:]
                    def fake_journal(cmd, _end):
                        self.assertEqual(cmd[cmd.index("-n") + 1], "3")
                        yield "\n".join(reversed(rows) if "--reverse" in cmd else rows).encode()
                    with patch.object(diag_mod, limit_name, 2), patch.object(diag_mod, "_journal_output_chunks", fake_journal):
                        report = diag_mod._finish_diagnostics(
                            {"sectionStatus": {}}, root, "2026-01-01T00:00:00Z",
                            ["xmhub-quicknote.service"], include_logs=True, window_minutes=60,
                            full_logs=full, eff_execute=True, log_runner=None, plugin_id="quicknote",
                        )
                    self.assertEqual(report["truncated"], count == 3)
                    self.assertEqual("per_unit_fetch_limit_reached" in report["truncationReasons"], count == 3)
                    self.assertEqual([e["message"] for e in report["logs"]["entries"]], ["last"])
                    self.assertEqual(report["logs"]["droppedUnsafeCount"], 1)

            # A Unicode line separator within a valid JSON MESSAGE must not be counted
            # as an extra row or cause one of the two actual entries to be dropped.
            raw = "\n".join([_jlog("first"), _jlog("second\u2028message")]) + "\n"
            with patch.object(diag_mod, "MAX_LOG_FETCH_ENTRIES_PER_UNIT", 2):
                report = diag_mod._finish_diagnostics(
                    {"sectionStatus": {}}, root, "2026-01-01T00:00:00Z", ["xmhub-quicknote.service"],
                    include_logs=True, window_minutes=60, full_logs=False, eff_execute=False,
                    log_runner=lambda *_: SimpleNamespace(returncode=0, stdout=raw), plugin_id="quicknote",
                )
            self.assertFalse(report["truncated"])
            self.assertEqual([e["message"] for e in report["logs"]["entries"]], ["first", "second message"])

    def test_default_log_byte_budget_keeps_latest_complete_rows_in_time_order(self) -> None:
        rows = [(_jlog(msg) + "\n").encode() for msg in ("oldest", "最近一次正常记录", "故障")]

        def fake_journal(cmd, _end):
            for row in reversed(rows) if "--reverse" in cmd else rows:
                yield row[:7]
                yield row[7:]

        total = sum(map(len, rows))
        for limit, expected, reason in (
            (total, rows, ""),
            (total - 1, rows[1:], "byte_limit"),
            (len(rows[-1]) - 1, [], "byte_limit"),
        ):
            with self.subTest(limit=limit), patch.object(diag_mod, "_journal_output_chunks", fake_journal), \
                    patch.object(diag_mod, "MAX_DIAGNOSTICS_BYTES", limit):
                proc = diag_mod._default_log_runner("xiaomi-plugin-hub.service", 60, 1.0)
                self.assertEqual(proc.stdout.encode(), b"".join(expected))
                self.assertEqual(proc.stderr, reason)

    def test_default_log_runner_flags_and_boot_restore_window(self) -> None:
        recorded_cmds: list[list[str]] = []

        def _fake_chunks(cmd, _end):
            recorded_cmds.append(list(cmd))
            yield b""

        with patch.object(diag_mod, "_journal_output_chunks", side_effect=_fake_chunks):
            diag_mod._default_log_runner("xiaomi-plugin-hub.service", 120, 2.0)
            diag_mod._default_log_runner("xiaomi-plugin-hub-restore.service", 120, 2.0)
            diag_mod._default_log_runner(diag_mod.BOOT_RESTORE_SYSLOG_TARGET, 120, 2.0)
            diag_mod._default_log_runner("xmhub-songloft.service", 120, 2.0)

        self.assertIn("--since=-120m", recorded_cmds[0])
        self.assertFalse(any(arg.startswith("--priority") for arg in recorded_cmds[0]))
        self.assertIn("-b", recorded_cmds[1])
        self.assertIn("--unit=xiaomi-plugin-hub-restore.service", recorded_cmds[1])
        self.assertNotIn("--since=-120m", recorded_cmds[1])
        self.assertIn("-b", recorded_cmds[2])
        self.assertIn("--identifier=xiaomi-plugin-hub-restore", recorded_cmds[2])
        self.assertIn("--unit=xmhub-songloft.service", recorded_cmds[3])
        self.assertIn("--since=-120m", recorded_cmds[3])

        with self.assertRaises(ValueError):
            diag_mod._default_log_runner("sshd.service", 60, 2.0)
        with self.assertRaises(ValueError):
            diag_mod._default_log_runner("nginx.service", 60, 2.0)

    def test_oversized_logs_timeout_permission_and_corrupted_components_degrade_within_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nas"
            root.mkdir()
            self._prepare_nas_with_secrets(root)
            # Corrupt native-projections.json and remove trusted anchor to test partial degradation
            (root / "data/plugin/plugin-hub/native-projections.json").write_text("{broken", encoding="utf-8")
            (root / "data/plugin/plugin-hub/trusted-repository-public.pem").unlink()

            call_idx = 0

            def _mixed_runner(unit: str, _win: int, _to: float):
                nonlocal call_idx
                call_idx += 1
                if call_idx == 1:
                    raise subprocess.TimeoutExpired(cmd=["journalctl", unit], timeout=2.5)
                if call_idx == 2:
                    raise PermissionError("journald denied")
                huge_msg = "E" * 400
                return SimpleNamespace(
                    returncode=0,
                    stdout="\n".join(_jlog(f"unit={unit} idx={i} {huge_msg}") for i in range(60)),
                    stderr="",
                )

            with patch.object(diag_mod, "MAX_DIAGNOSTICS_BYTES", 8192):
                report = diag_mod.collect_diagnostics(
                    root=root,
                    catalog_dir=root / "data/plugin/plugin-hub/catalog",
                    public_key=root / "data/plugin/plugin-hub/trusted-repository-public.pem",
                    user_id="u10001",
                    include_logs=True,
                    log_runner=_mixed_runner,
                )
            encoded = (json.dumps(report, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            self.assertLessEqual(len(encoded), 8192)
            self.assertTrue(report["truncated"])
            self.assertEqual(report["sectionStatus"]["hub"], "degraded")
            self.assertEqual(report["sectionStatus"]["plugins"], "degraded")
            self.assertEqual(report["sectionStatus"]["logs"], "degraded")
            self.assertEqual(report["plugins"]["packages"][0]["id"], "dockerctl")
            self.assertEqual(
                {o["reason"] for o in report["logs"]["omittedUnits"]},
                {"timeout", "permission_denied"},
            )

    def test_cli_output_and_web_api_contract_parity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            root = work / "nas"
            root.mkdir()
            self._prepare_nas_with_secrets(root, plant_corrupt_lan_auth=False)
            hub_base = root / "data/plugin/plugin-hub"
            anchor = hub_base / "trusted-repository-public.pem"
            inst = HubInstaller(
                catalog_dir=hub_base / "catalog",
                public_key=anchor,
                user_id="u10001",
                root=root,
                execute_system=False,
            )

            out_file = work / "cli-diag.json"
            rc = hub_cli.main(
                [
                    "--user-id",
                    "u10001",
                    "--root",
                    str(root),
                    "--no-system",
                    "diagnostics",
                    "--window-minutes",
                    "180",
                    "--output",
                    str(out_file),
                ]
            )
            self.assertEqual(rc, 0)
            self.assertTrue(out_file.is_file())
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(out_file.stat().st_mode), 0o600)
            cli_report = json.loads(out_file.read_text(encoding="utf-8"))
            self.assertEqual(cli_report["schemaVersion"], 2)
            self.assertEqual(cli_report["options"]["windowMinutes"], 180)

            with self.assertRaises(SystemExit) as bad_cli:
                hub_cli.main(["--user-id", "u10001", "diagnostics", "--window-minutes", "2"])
            self.assertEqual(bad_cli.exception.code, 2)

            srv = HubWebServer(
                ("127.0.0.1", 0),
                installer=inst,
                trusted_proxy=False,
            )
            start_test_server(srv)
            try:
                base = f"http://127.0.0.1:{srv.server_address[1]}"
                opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())).open
                # Unauthenticated rejected
                st_unauth, _, _ = json_request(opener, f"{base}/api/diagnostics")
                self.assertEqual(st_unauth, 401)

                st_login, auth, _ = json_request(
                    opener,
                    f"{base}/api/auth/login",
                    {"userId": "u10001", "password": "test-password-for-diag-api"},
                )
                self.assertEqual(st_login, 200)
                headers = {"X-Hub-Session": auth["sessionToken"]}

                # Disallowed query parameter & invalid windowMinutes rejected
                st_bad_q, bad_q_body, _ = json_request(opener, f"{base}/api/diagnostics?unit=sshd.service", headers=headers)
                self.assertEqual(st_bad_q, 400)
                self.assertEqual(bad_q_body["errorCode"], "INVALID_REQUEST")

                for bad_win in ("2", "181", "abc", ""):
                    st_w, w_body, _ = json_request(
                        opener,
                        f"{base}/api/diagnostics?includeLogs=1&windowMinutes={bad_win}",
                        headers=headers,
                    )
                    self.assertEqual(st_w, 400)
                    self.assertEqual(w_body["errorCode"], "INVALID_REQUEST")

                st_ok, api_body, ok_hdrs = json_request(
                    opener,
                    f"{base}/api/diagnostics?includeLogs=0&windowMinutes=180",
                    headers=headers,
                )
                self.assertEqual(st_ok, 200)
                self.assertEqual(ok_hdrs.get("Cache-Control"), "no-store")
                self.assertTrue(api_body["ok"])
                self.assertTrue(api_body["filename"].endswith(".json"))
                api_report = api_body["diagnostics"]
                self.assertEqual(set(cli_report.keys()), set(api_report.keys()))
                self.assertEqual(cli_report["options"], api_report["options"])
                self.assertEqual(cli_report["sectionStatus"], api_report["sectionStatus"])
                self.assertEqual(cli_report["hub"]["trustAnchor"], api_report["hub"]["trustAnchor"])
                self.assertEqual(cli_report["hub"]["services"], api_report["hub"]["services"])
                self.assertEqual(cli_report["plugins"], api_report["plugins"])
            finally:
                srv.shutdown()
                srv.server_close()

    def test_micloud_login_diagnostics_keep_only_safe_stage_facts(self) -> None:
        import email.message
        import email.utils
        import io
        import logging
        import time

        from shared.plugin_runtime import log_utils
        from tests.test_micloudbackup_backend import auth, mcb_app, service, DataPoolSandbox

        private_marker = "SYNTHETIC_NEVER_LOG_VALUE"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nas"
            root.mkdir()
            self._prepare_nas_with_secrets(root, plant_corrupt_lan_auth=False)
            hub_base = root / "data/plugin/plugin-hub"
            stream = io.StringIO()
            logger = log_utils.configure_service_logger(
                "micloudbackup", root=root, log_dir=hub_base / "logs",
                stream=stream, level=logging.INFO, dedup_window_sec=0.0,
            )
            self.addCleanup(log_utils._close_handlers, logger)
            date_headers = email.message.Message()
            date_headers["Date"] = email.utils.formatdate(time.time() + 120, usegmt=True)
            date_headers["Set-Cookie"] = f"fixture={private_marker}"
            auth.log_login_stage(
                logger, mode="qr", stage="poll", outcome="waiting", http=401,
                mi_code="70016", headers=date_headers, identity_present=False,
                challenge_present=True, raw_response=private_marker, flow_id=private_marker,
                qr_present=private_marker,  # non-boolean values are never logged
            )
            auth.log_login_stage(
                logger, mode="password", stage="submit", outcome="failed",
                mi_code=private_marker, err_code=private_marker, http=private_marker,
                state_header_present=False,
            )
            # Exercise a real MiCloudClient's forced login renewal with only offline responses.
            def _http(url: str, **_kw):
                if "/api/user/login" in url:
                    return 200, date_headers, b'{"code":70016,"data":{}}'
                return 401, date_headers, b"{}"

            mc = auth.MiCloudClient(
                {"loginMethod": "qr", "userId": "100", "deviceId": "fixture-device",
                 "accountCookies": {"passToken": private_marker}},
                http_fn=_http, logger=logger,
            )
            self.assertFalse(mc.silent_renew(force=True)["ok"])

            # The service/WSGI paths should retain fixed failure stages while excluding
            # both the request data and even a hostile unexpected exception message.
            class _FailingClient:
                def silent_renew(self, *, force=False):
                    return {"ok": False, "reason": private_marker}

            pool = root / "nas" / "pool0"
            (pool / "u100" / "data").mkdir(parents=True)
            svc = service.MiCloudBackupService(
                root / "fixture-state",
                DataPoolSandbox(pool, "u100", require_ready=True, require_mount=False),
                logger=logger,
                qr_manager=SimpleNamespace(close=lambda: None),
                password_manager=SimpleNamespace(close=lambda: None),
                client_factory=lambda *_a: _FailingClient(),
                start_scheduler=False, start_realtime=False,
            )
            try:
                with self.assertRaises(auth.MiCloudError) as err:
                    svc._finalize_login(
                        {"loginMethod": "qr", "userId": "100",
                         "accountCookies": {"passToken": private_marker}}, None,
                    )
                self.assertEqual(err.exception.code, "AUTH_RENEW_FAILED")

                def _bad_login(_payload):
                    raise RuntimeError(private_marker + " https://example.invalid/?ticket=fixture")

                def _known_failure(_payload):
                    raise auth.MiCloudError("LOGIN_FAILED", private_marker, 401)

                for func, status in ((_bad_login, "500"), (_known_failure, "401")):
                    logger.setLevel(logging.ERROR if status == "500" else logging.INFO)
                    svc.password_login_start = func
                    body = json.dumps({"account": private_marker, "password": private_marker,
                                       "flowId": private_marker}).encode("utf-8")
                    response = []
                    app = mcb_app.create_application(svc)
                    app({
                        "REMOTE_USER": svc.sandbox.owner_id,
                        "PATH_INFO": "/api/accounts/login-password/start",
                        "REQUEST_METHOD": "POST", "QUERY_STRING": f"secret={private_marker}",
                        "CONTENT_TYPE": "application/json", "CONTENT_LENGTH": str(len(body)),
                        "wsgi.input": io.BytesIO(body),
                    }, lambda stat, _hdrs: response.append(stat))
                    self.assertTrue(response[0].startswith(status))
            finally:
                svc.close()

            # Both real output handlers apply redaction. Diagnostics performs its own
            # second pass; verify the non-secret labels survive it unchanged.
            journal = stream.getvalue()
            self.assertNotIn(private_marker, journal)
            self.assertNotIn("fixture-device", journal)
            self.assertNotIn("https://", journal)
            self.assertNotIn("Traceback", journal)
            self.assertRegex(journal, r"server_clock_delta_sec=11[89]|server_clock_delta_sec=12[01]")
            for line in journal.splitlines():
                cleaned, reason = diag_mod.sanitize_log_message(line)
                self.assertIsNone(reason)
                self.assertIsNotNone(cleaned)
            for handler in logger.handlers:
                handler.flush()
            report = diag_mod.collect_diagnostics(
                root=root, catalog_dir=hub_base / "catalog",
                public_key=hub_base / "trusted-repository-public.pem",
                user_id="u10001", include_logs=True,
                log_runner=lambda *_a: SimpleNamespace(returncode=0, stdout="", stderr=""),
            )
            entries = [e for e in report["logs"]["persistentEntries"] if e["service"] == "micloudbackup"]
            api_priorities = {
                e["message"].split("err_code=")[-1]: e["priority"]
                for e in entries if "stage=api_start " in e["message"]
            }
            self.assertEqual(api_priorities, {"LOGIN_FAILED": "4", "INTERNAL_ERROR": "3"})
            exported = "\n".join(e["message"] for e in entries)
            self.assertIn("mode=qr stage=poll outcome=waiting http_status=401 mi_code=70016", exported)
            self.assertIn("identity_present=false challenge_present=true", exported)
            self.assertIn("mode=qr stage=renew_pc outcome=failed http_status=401", exported)
            self.assertIn("mode=qr stage=cloud_renew outcome=failed err_code=AUTH_RENEW_FAILED", exported)
            self.assertIn("mode=password stage=api_start outcome=failed http_status=401 err_code=LOGIN_FAILED", exported)
            self.assertIn("mode=password stage=api_start outcome=failed http_status=500 err_code=INTERNAL_ERROR", exported)
            self.assertIn("err_code=OTHER_ERROR", exported)
            self.assertNotIn(private_marker, exported)
            self.assertNotIn("https://", exported)
            self.assertNotIn("flowId", exported)
            self.assertNotIn("[REDACTED]", exported)

    def test_micloud_password_identity_diagnostics(self) -> None:
        import io
        import logging
        from urllib.parse import urlsplit

        from shared.plugin_runtime import log_utils
        from tests.test_micloudbackup_backend import auth

        stream = io.StringIO()
        logger = log_utils.configure_service_logger(
            "micloudbackup", stream=stream, level=logging.INFO,
            enable_persistent=False, dedup_window_sec=0.0,
        )
        self.addCleanup(log_utils._close_handlers, logger)
        marker = "SYNTHETIC_PRIVATE_VALUE"
        direct = False
        failure = ""

        def http(url, **_kw):
            path = urlsplit(url).path
            status = 200
            if path == "/pass/serviceLogin":
                body = {"qs": marker, "callback": marker, "_sign": marker}
            elif path == "/pass/serviceLoginAuth2":
                body = (
                    {"code": 0, "userId": marker, "passToken": marker}
                    if direct else {"notificationUrl": f"/fe/service/identity/authStart?ticket={marker}"}
                )
            elif path == "/identity/list":
                if failure == "list_timeout":
                    raise TimeoutError(marker)
                if failure == "list":
                    status = 503
                body = {"flag": 4, "code": 0, "data": marker}
            elif path == "/identity/auth/verifyPhone":
                body = {"maskedPhone": marker}
            elif path == "/identity/auth/sendPhoneTicket":
                if failure == "send_invalid":
                    return 200, {}, marker.encode()
                body = {"code": 70016 if failure == "send" else 0, "desc": marker}
            else:
                self.fail(f"unexpected HTTP fixture path: {path}")
            return status, {"Set-Cookie": f"fixture={marker}"}, json.dumps(body).encode()

        mgr = auth.PasswordLoginManager(http_fn=http, on_completed=lambda *_: {}, logger=logger)
        challenge = mgr.start(f"{marker}@example.invalid", marker)
        self.assertEqual(challenge["status"], "twofa_required")
        journal = stream.getvalue()
        self.assertIn("stage=submit outcome=challenge", journal)
        self.assertIn("challenge_present=true identity_present=false", journal)
        self.assertIn("stage=identity_list outcome=ok http_status=200 mi_code=0", journal)
        self.assertIn("stage=identity_send outcome=ok http_status=200 mi_code=0", journal)
        for failure, code, logged in (
            ("list", "LOGIN_RESPONSE_INVALID", "stage=identity_list outcome=failed http_status=503"),
            ("list_timeout", "NETWORK_ERROR", "stage=identity_list outcome=started"),
            ("send", "LOGIN_2FA_SEND_FAILED", "stage=identity_send outcome=failed http_status=200 mi_code=70016"),
            ("send_invalid", "LOGIN_RESPONSE_INVALID", "stage=identity_send outcome=started"),
        ):
            with self.subTest(failure=failure):
                stream.truncate(0)
                stream.seek(0)
                with self.assertRaises(auth.MiCloudError) as err:
                    mgr.start(f"{marker}@example.invalid", marker)
                self.assertEqual(err.exception.code, code)
                self.assertIn(logged, stream.getvalue())
                self.assertNotIn(marker, stream.getvalue())
        stream.truncate(0)
        stream.seek(0)
        direct = True
        self.assertEqual(mgr.start(f"{marker}@example.invalid", marker)["status"], "completed")
        self.assertIn("stage=submit outcome=ok", stream.getvalue())
        self.assertIn("challenge_present=false identity_present=true", stream.getvalue())
        self.assertNotIn(marker, journal + stream.getvalue())

    def test_micloud_password_identity_methods_code2_and_trust_device(self) -> None:
        import io
        import logging
        from urllib.parse import urlsplit

        from shared.plugin_runtime import log_utils
        from tests.test_micloudbackup_backend import auth

        stream = io.StringIO()
        logger = log_utils.configure_service_logger(
            "micloudbackup", stream=stream, level=logging.INFO,
            enable_persistent=False, dedup_window_sec=0.0,
        )
        self.addCleanup(log_utils._close_handlers, logger)
        secret = "SYNTHETIC_PRIVATE_VALUE"
        otp = 654321
        for methods, expected_selected, offered, known, unknown, malformed, send_code, auto_send in (
            ({"code": 2, "options": [33554432, 4, 8]}, 33554432, "4,8,33554432", 3, 0, False, 0, False),
            ({"code": 2, "flag": 4, "options": [4, 32, 32]}, 4, "4,32", 1, 1, False, 20024, True),
            ({"code": 2, "options": [32, 8]}, 8, "8,32", 1, 1, False, 0, True),
            ({"code": 2, "options": [4, otp]}, 4, "4", 1, 1, False, 0, True),
            ({"code": 2, "options": [32]}, None, "32", 0, 1, False, 0, False),
            ({"code": 2, "flag": secret, "options": [4]}, None, "4", 1, 0, True, 0, False),
            ({"code": 2, "flag": True, "options": [4]}, None, "4", 1, 0, True, 0, False),
            ({"code": 2, "flag": 4, "options": [4, otp, secret, {"deviceId": secret}]}, None, "4", 1, 1, True, 0, False),
            ({"code": 2, "options": [4] * 25}, None, "none", 0, 0, True, 0, False),
        ):
            with self.subTest(methods=methods):
                stream.truncate(0)
                stream.seek(0)
                calls = []
                completed = []

                def http(url, **_kw):
                    path = urlsplit(url).path
                    calls.append(path)
                    if path == "/pass/serviceLogin":
                        body = {"qs": secret, "callback": secret, "_sign": secret}
                    elif path == "/pass/serviceLoginAuth2":
                        body = {"notificationUrl": f"/fe/service/identity/authStart?ticket={secret}"}
                    elif path == "/identity/list":
                        body = {"deviceId": secret, "data": secret, **methods}
                    elif path == "/identity/auth/deviceAuth":
                        body = {
                            "code": 0,
                            "type": "code",
                            "pushUrl": "https://account.xiaomi.com/identity/auth/pushCode",
                            "devices": [secret],
                        }
                    elif path == "/identity/auth/verifyPhone":
                        body = {"code": 0, "maskedPhone": secret}
                    elif path == "/identity/auth/verifyEmail":
                        body = {"code": 0, "maskedEmail": secret}
                    elif path == "/identity/auth/pushCode":
                        body = {"code": send_code, "desc": secret}
                    elif path in ("/identity/auth/sendPhoneTicket", "/identity/auth/sendEmailTicket"):
                        body = {"code": send_code, "ticket": secret, "desc": secret}
                    else:
                        self.fail(f"Unexpected fixture path: {path}")
                    return 200, {"Set-Cookie": f"fixture={secret}"}, json.dumps(body).encode()

                mgr = auth.PasswordLoginManager(
                    http_fn=http, logger=logger, on_completed=lambda *_: completed.append(True)
                )
                if expected_selected is None or send_code:
                    with self.assertRaises(auth.MiCloudError) as err:
                        mgr.start(f"{secret}@example.invalid", secret)
                    self.assertEqual(
                        err.exception.code,
                        "LOGIN_2FA_UNSUPPORTED" if expected_selected is None else "LOGIN_2FA_SEND_FAILED",
                    )
                    self.assertNotIn(secret, err.exception.message)
                else:
                    challenge = mgr.start(f"{secret}@example.invalid", secret)
                    self.assertEqual(challenge["status"], "twofa_required")
                    self.assertEqual(challenge["challengeSent"], auto_send)
                self.assertFalse(completed)

                journal = stream.getvalue()
                result = next(
                    line for line in journal.splitlines()
                    if "stage=identity_list outcome=started" not in line and "stage=identity_list" in line
                )
                self.assertIn(f"identity_options={offered}", result)
                self.assertIn(f"identity_known_count={known}", result)
                self.assertIn(f"identity_unknown_count={unknown}", result)
                self.assertIn(f"identity_malformed={str(malformed).lower()}", result)
                self.assertIn(f"identity_selected={expected_selected if expected_selected is not None else 'none'}", result)
                if expected_selected is None:
                    self.assertEqual(calls[-1], "/identity/list")
                    self.assertNotIn("stage=identity_send", journal)
                elif not auto_send:
                    self.assertIn("stage=identity_preflight outcome=ok http_status=200 mi_code=0", journal)
                    self.assertNotIn("stage=identity_send", journal)
                else:
                    self.assertIn("stage=identity_preflight outcome=ok http_status=200 mi_code=0", journal)
                    send_line = next(
                        line for line in journal.splitlines()
                        if "stage=identity_send" in line and "outcome=started" not in line
                    )
                    self.assertIn(f"mi_code={send_code}", send_line)
                    self.assertIn(f"identity_selected={expected_selected}", send_line)
                self.assertNotIn(secret, journal)
                self.assertNotIn(str(otp), journal)
                self.assertNotIn("ticket=", journal)
                self.assertNotIn("https://", journal)

        # Untrusted pushUrl on deviceAuth preflight MUST log outcome=failed (never outcome=ok)
        stream.truncate(0)
        stream.seek(0)

        def http_bad_push(url, **_kw):
            path = urlsplit(url).path
            if path == "/pass/serviceLogin":
                body = {"qs": secret, "callback": secret, "_sign": secret}
            elif path == "/pass/serviceLoginAuth2":
                body = {"notificationUrl": "/fe/service/identity/authStart"}
            elif path == "/identity/list":
                body = {"code": 2, "options": [33554432]}
            elif path == "/identity/auth/deviceAuth":
                body = {"code": 0, "type": "code", "pushUrl": f"https://evil.example/{secret}"}
            else:
                self.fail(f"Unexpected path: {path}")
            return 200, {}, json.dumps(body).encode()

        mgr_bad = auth.PasswordLoginManager(
            http_fn=http_bad_push, logger=logger, on_completed=lambda *_: self.fail("unexpected login")
        )
        with self.assertRaises(auth.MiCloudError) as err:
            mgr_bad.start(f"{secret}@example.invalid", secret)
        self.assertEqual(err.exception.code, "UNTRUSTED_ENDPOINT")
        bad_journal = stream.getvalue()
        self.assertIn(
            "stage=identity_preflight outcome=failed http_status=200 mi_code=0",
            bad_journal,
        )
        self.assertIn("err_code=UNTRUSTED_ENDPOINT", bad_journal)
        self.assertIn("identity_selected=33554432", bad_journal)
        self.assertNotIn("stage=identity_preflight outcome=ok", bad_journal)
        self.assertNotIn(secret, bad_journal)
        self.assertNotIn("https://", bad_journal)

    def test_persistent_logs_collection_redaction_symlinks_and_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            root = work / "nas"
            root.mkdir()
            self._prepare_nas_with_secrets(root, plant_corrupt_lan_auth=False)
            # Deployment normally exits after these lifecycle events. The
            # in-process fixture must flush the batched logger before testing
            # the persisted log reader (and before planting its crafted files).
            for service_id in ("hub-deploy", "hub"):
                for handler in deploy_mod.log_utils.get_service_logger(service_id).handlers:
                    handler.flush()
            hub_base = root / "data/plugin/plugin-hub"
            logs_dir = hub_base / "logs"
            logs_dir.mkdir(parents=True, exist_ok=True)

            # Create chronological .log.1 and .log plus unsafe lines that emit-time redaction would miss if hand-edited
            (logs_dir / "hub.log.1").write_text(
                "2026-12-10T01:00:00Z [INFO] [hub] event=service_started version=1.0.0\n",
                encoding="utf-8",
            )
            (logs_dir / "hub.log").write_text(
                "\n".join(
                    [
                        "2026-12-10T02:00:00Z [ERROR] [hub] event=fail path=/nas/pool0/u10001/data/private-tax.pdf",
                        "2026-12-10T02:01:00Z [WARNING] [hub] rtsps://owner:CamPass@camera.invalid/stream1",
                        "2026-12-10T02:02:00Z [WARNING] [hub] Cookie: xiaomi_plugin_hub_session=LEAK_COOKIE",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            # Non-allowlisted file must never be read
            (logs_dir / "random.log").write_text("SHOULD_NOT_BE_READ\n", encoding="utf-8")
            # Symlinked allowlisted log must be refused cleanly
            if hasattr(os, "symlink"):
                outside = work / "outside-secret.txt"
                outside.write_text("OUTSIDE_SECRET_LINE\n", encoding="utf-8")
                (logs_dir / "dockerctl.log").symlink_to(outside)

            # Off by default -> persistent fields remain empty
            off_report = diag_mod.collect_diagnostics(
                root=root,
                catalog_dir=hub_base / "catalog",
                public_key=hub_base / "trusted-repository-public.pem",
                user_id="u10001",
                include_logs=False,
            )
            self.assertEqual(off_report["logs"]["persistentFilesRead"], [])
            self.assertEqual(off_report["logs"]["persistentEntries"], [])
            self.assertEqual(off_report["logs"]["persistentOmittedFiles"], [])

            on_report = diag_mod.collect_diagnostics(
                root=root,
                catalog_dir=hub_base / "catalog",
                public_key=hub_base / "trusted-repository-public.pem",
                user_id="u10001",
                include_logs=True,
                log_runner=lambda *_a: SimpleNamespace(returncode=0, stdout="", stderr=""),
            )
            self.assertEqual(on_report["logs"]["persistentFilesRead"], ["hub.log.1", "hub.log", "hub-deploy.log"])
            hub_entries = [e for e in on_report["logs"]["persistentEntries"] if e["service"] == "hub"]
            self.assertEqual(
                [e["file"] for e in hub_entries],
                ["hub.log.1", "hub.log"],
            )
            self.assertIn("/nas/pool0/[REDACTED_USER_PATH]", hub_entries[1]["message"])
            self.assertGreaterEqual(on_report["logs"]["droppedUnsafeCount"], 2)
            serialized = json.dumps(on_report, ensure_ascii=False)
            for forbidden in ("private-tax.pdf", "CamPass", "LEAK_COOKIE", "SHOULD_NOT_BE_READ", "OUTSIDE_SECRET_LINE"):
                self.assertNotIn(forbidden, serialized)
            if hasattr(os, "symlink"):
                self.assertEqual(on_report["sectionStatus"]["logs"], "degraded")
                self.assertIn({"file": "dockerctl.log", "reason": "unsafe_symlink"}, on_report["logs"]["persistentOmittedFiles"])

            # Budget check: oversized persistentEntries are trimmed within MAX_DIAGNOSTICS_BYTES
            (logs_dir / "webdav.log").write_text(
                "\n".join(f"2026-12-10T02:{i % 60:02d}:00Z [WARNING] [webdav] idx={i} " + ("X" * 200) for i in range(40))
                + "\n",
                encoding="utf-8",
            )
            with patch.object(diag_mod, "MAX_DIAGNOSTICS_BYTES", 8192):
                budget_report = diag_mod.collect_diagnostics(
                    root=root,
                    catalog_dir=hub_base / "catalog",
                    public_key=hub_base / "trusted-repository-public.pem",
                    user_id="u10001",
                    include_logs=True,
                    log_runner=lambda *_a: SimpleNamespace(returncode=0, stdout="", stderr=""),
                )
            encoded = (json.dumps(budget_report, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            self.assertLessEqual(len(encoded), 8192)
            self.assertTrue(budget_report["truncated"])

    def test_pool_hotplug_presence_and_docker_mount_guard_diagnostics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nas"
            root.mkdir()
            self._prepare_nas_with_secrets(root, plant_corrupt_lan_auth=False)
            hub_base = root / "data/plugin/plugin-hub"
            hotplug = root / "etc/syshotplug/pool/50.xiaomi-plugin-hub"
            hotplug.parent.mkdir(parents=True, exist_ok=True)
            hotplug.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

            guard_state = root / "run/xiaomi-plugin-hub-docker-mount-guard.json"
            guard_state.parent.mkdir(parents=True, exist_ok=True)
            guard_state.write_text(
                json.dumps(
                    {
                        "status": "restart_failed",
                        "dataRootScope": "nas_pool",
                        "dataRootSource": "uci",
                        "dataRootDisplay": "/nas/pool0/u10001/docker_data",
                        "reportedContainers": 0,
                        "poolContainerCount": 2,
                        "tmpfsDbNames": ["metadata.db"],
                        "persistentDbNames": [],
                        "restartAttempted": True,
                        "restartSucceeded": False,
                        "bridgeNatReplayed": False,
                        "checkedAt": 1733800000,
                        "detail": "failed on /nas/pool0/u10001/docker_data",
                    }
                ),
                encoding="utf-8",
            )
            report = diag_mod.collect_diagnostics(
                root=root,
                catalog_dir=hub_base / "catalog",
                public_key=hub_base / "trusted-repository-public.pem",
                user_id="u10001",
                include_logs=False,
            )
            self.assertTrue(report["hub"]["filesPresence"]["poolHotplugHook"])
            self.assertEqual(report["sectionStatus"]["hub"], "degraded")
            guard = report["hub"]["dockerMountGuard"]
            self.assertEqual(guard["status"], "restart_failed")
            self.assertTrue(guard["restartAttempted"])
            self.assertEqual(guard["dataRootDisplay"], "/nas/pool0/[REDACTED_USER_PATH]")
            self.assertNotIn("u10001", json.dumps(guard, ensure_ascii=False))

            # Symlinked hotplug hook must be reported False
            orig_is_symlink = Path.is_symlink
            with patch.object(
                Path,
                "is_symlink",
                autospec=True,
                side_effect=lambda p: True if p == hotplug else orig_is_symlink(p),
            ):
                sym_report = diag_mod.collect_diagnostics(
                    root=root,
                    catalog_dir=hub_base / "catalog",
                    public_key=hub_base / "trusted-repository-public.pem",
                    user_id="u10001",
                    include_logs=False,
                )
            self.assertFalse(sym_report["hub"]["filesPresence"]["poolHotplugHook"])

            # Missing hotplug hook must also report False
            hotplug.unlink()
            missing_report = diag_mod.collect_diagnostics(
                root=root,
                catalog_dir=hub_base / "catalog",
                public_key=hub_base / "trusted-repository-public.pem",
                user_id="u10001",
                include_logs=False,
            )
            self.assertFalse(missing_report["hub"]["filesPresence"]["poolHotplugHook"])

    def test_dynamic_log_waterfilling_and_full_logs_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nas"
            root.mkdir()
            self._prepare_nas_with_secrets(root, plant_corrupt_lan_auth=False)
            hub_base = root / "data/plugin/plugin-hub"
            logs_dir = hub_base / "logs"
            logs_dir.mkdir(parents=True, exist_ok=True)
            _write_managed_state(
                root,
                plugin_id="nvr",
                name="摄像头录像",
                version="0.1.1",
                plugin_num_id=11005,
                port=18124,
                service="xiaomi-nvr.service",
                nginx="xiaomi-nvr.conf",
                first_party_bridge=True,
                native_projected=True,
                signer_fp=self._fp,
            )

            # 1) Total < 512 KiB: heavy unit (>40 journald lines) + heavy persistent (>25 lines)
            # must be exported 100% alongside quiet units with zero truncation.
            (logs_dir / "nvr.log").write_text(
                "\n".join(f"2026-12-10T01:{i % 60:02d}:00Z [WARNING] [nvr] persist_idx={i}" for i in range(45))
                + "\n",
                encoding="utf-8",
            )
            (logs_dir / "hub.log").write_text(
                "2026-12-10T01:00:00Z [INFO] [hub] event=quiet_boot\n",
                encoding="utf-8",
            )

            def _under_budget_runner(unit: str, _win: int, _to: float):
                if unit == "xiaomi-nvr.service":
                    return SimpleNamespace(
                        returncode=0,
                        stdout="\n".join(_jlog(f"nvr_line={i}") for i in range(85)),
                        stderr="",
                    )
                if unit == "xiaomi-plugin-hub.service":
                    return SimpleNamespace(returncode=0, stdout=_jlog("hub_quiet"), stderr="")
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            under_report = diag_mod.collect_diagnostics(
                root=root,
                catalog_dir=hub_base / "catalog",
                public_key=hub_base / "trusted-repository-public.pem",
                user_id="u10001",
                include_logs=True,
                log_runner=_under_budget_runner,
            )
            self.assertFalse(under_report["truncated"])
            self.assertEqual(
                len([e for e in under_report["logs"]["entries"] if e["unit"] == "xiaomi-nvr.service"]),
                85,
            )
            self.assertEqual(
                len([e for e in under_report["logs"]["persistentEntries"] if e["service"] == "nvr"]),
                45,
            )

            # 2) Tight budget: quiet units preserved 100%, heavy unit gets all remaining surplus,
            # keeping newest entries.
            def _skewed_runner(unit: str, _win: int, _to: float):
                if unit == "xiaomi-nvr.service":
                    return SimpleNamespace(
                        returncode=0,
                        stdout="\n".join(_jlog(f"heavy_{i:03d} " + ("H" * 180)) for i in range(60)),
                        stderr="",
                    )
                if unit in ("xiaomi-plugin-hub.service", "xiaomi-dockerctl.service"):
                    return SimpleNamespace(returncode=0, stdout=_jlog(f"quiet_{unit}"), stderr="")
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            with patch.object(diag_mod, "MAX_DIAGNOSTICS_BYTES", 20480):
                skewed_report = diag_mod.collect_diagnostics(
                    root=root,
                    catalog_dir=hub_base / "catalog",
                    public_key=hub_base / "trusted-repository-public.pem",
                    user_id="u10001",
                    include_logs=True,
                    log_runner=_skewed_runner,
                )
            self.assertLessEqual(
                len((json.dumps(skewed_report, ensure_ascii=False, indent=2) + "\n").encode("utf-8")),
                20480,
            )
            self.assertTrue(skewed_report["truncated"])
            self.assertIn("log_budget_dynamic_trimmed", skewed_report["truncationReasons"])
            hub_j = [e for e in skewed_report["logs"]["entries"] if e["unit"] == "xiaomi-plugin-hub.service"]
            dk_j = [e for e in skewed_report["logs"]["entries"] if e["unit"] == "xiaomi-dockerctl.service"]
            nvr_j = [e for e in skewed_report["logs"]["entries"] if e["unit"] == "xiaomi-nvr.service"]
            self.assertEqual(len(hub_j), 1)
            self.assertEqual(len(dk_j), 1)
            self.assertGreater(len(nvr_j), 10)
            self.assertLess(len(nvr_j), 60)
            self.assertIn("heavy_059", nvr_j[-1]["message"])

            # 3) Multiple heavy units each receive a guaranteed minimum byte floor, and
            # 70%/30% pool budgets spill over in both directions.
            def _two_heavy_runner(unit: str, _win: int, _to: float):
                if unit in ("xiaomi-nvr.service", "xiaomi-dockerctl.service"):
                    return SimpleNamespace(
                        returncode=0,
                        stdout="\n".join(_jlog(f"{unit}_{i:03d} " + ("M" * 150)) for i in range(45)),
                        stderr="",
                    )
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            with patch.object(diag_mod, "MAX_DIAGNOSTICS_BYTES", 20480):
                multi_report = diag_mod.collect_diagnostics(
                    root=root,
                    catalog_dir=hub_base / "catalog",
                    public_key=hub_base / "trusted-repository-public.pem",
                    user_id="u10001",
                    include_logs=True,
                    log_runner=_two_heavy_runner,
                )
            nvr_cnt = len([e for e in multi_report["logs"]["entries"] if e["unit"] == "xiaomi-nvr.service"])
            dk_cnt = len([e for e in multi_report["logs"]["entries"] if e["unit"] == "xiaomi-dockerctl.service"])
            self.assertGreaterEqual(nvr_cnt, 8)
            self.assertGreaterEqual(dk_cnt, 8)
            self.assertLessEqual(abs(nvr_cnt - dk_cnt), 2)
            self.assertLess(nvr_cnt, 45)
            self.assertLess(dk_cnt, 45)

            # 3b) Bidirectional 70%/30% spillover between journald and persistentEntries:
            saved_logs = {p.name: p.read_text(encoding="utf-8") for p in logs_dir.iterdir() if p.is_file()}
            try:
                # Persistent -> Journald spillover when persistent logs are absent
                for p in list(logs_dir.iterdir()):
                    if p.is_file():
                        p.unlink()
                with patch.object(diag_mod, "MAX_DIAGNOSTICS_BYTES", 18432):
                    j_spill = diag_mod.collect_diagnostics(
                        root=root,
                        catalog_dir=hub_base / "catalog",
                        public_key=hub_base / "trusted-repository-public.pem",
                        user_id="u10001",
                        include_logs=True,
                        log_runner=_skewed_runner,
                    )
                self.assertEqual(j_spill["logs"]["persistentEntries"], [])
                j_base = json.loads(json.dumps(j_spill))
                j_base["logs"]["entries"] = []
                j_base["logs"]["persistentEntries"] = []
                j_budget = 18432 - diag_mod._utf8_json_bytes(j_base)
                j_used = sum(diag_mod._indented_entry_bytes(it) for it in j_spill["logs"]["entries"])
                self.assertGreater(j_used, int(j_budget * diag_mod.JOURNAL_LOG_BASE_RATIO))

                # Journald -> Persistent spillover when journald entries are absent
                (logs_dir / "nvr.log").write_text(
                    "\n".join(
                        f"2026-12-10T01:{i % 60:02d}:00Z [WARNING] [nvr] p_heavy_{i:03d} " + ("P" * 160)
                        for i in range(50)
                    )
                    + "\n",
                    encoding="utf-8",
                )
                with patch.object(diag_mod, "MAX_DIAGNOSTICS_BYTES", 18432):
                    p_spill = diag_mod.collect_diagnostics(
                        root=root,
                        catalog_dir=hub_base / "catalog",
                        public_key=hub_base / "trusted-repository-public.pem",
                        user_id="u10001",
                        include_logs=True,
                        log_runner=lambda *_a: SimpleNamespace(returncode=0, stdout="", stderr=""),
                    )
                self.assertEqual(p_spill["logs"]["entries"], [])
                self.assertTrue(p_spill["truncated"])
                self.assertLess(len(p_spill["logs"]["persistentEntries"]), 50)
                self.assertIn("p_heavy_049", p_spill["logs"]["persistentEntries"][-1]["message"])
                p_base = json.loads(json.dumps(p_spill))
                p_base["logs"]["entries"] = []
                p_base["logs"]["persistentEntries"] = []
                p_budget = 18432 - diag_mod._utf8_json_bytes(p_base)
                p_used = sum(diag_mod._indented_entry_bytes(it) for it in p_spill["logs"]["persistentEntries"])
                p_base_cap = p_budget - int(p_budget * diag_mod.JOURNAL_LOG_BASE_RATIO)
                self.assertGreater(p_used, p_base_cap)
            finally:
                for p in list(logs_dir.iterdir()):
                    if p.is_file():
                        p.unlink()
                for fname, content in saved_logs.items():
                    (logs_dir / fname).write_text(content, encoding="utf-8")

            # 4) full_logs=True exports beyond 512 KiB while still redacting secrets/pool paths,
            # and honors MAX_FULL_DIAGNOSTICS_BYTES OOM safety cap.
            big_lines = [
                _jlog(f"full_idx={i:04d} " + ("L" * 220) + f" /nas/pool0/u10001/data/secret-{i}.txt")
                for i in range(1800)
            ]
            big_lines.append(_jlog("rtsp://admin:CamSecret@10.0.0.5/stream1"))
            big_stdout = "\n".join(big_lines)
            full_report = diag_mod.collect_diagnostics(
                root=root,
                catalog_dir=hub_base / "catalog",
                public_key=hub_base / "trusted-repository-public.pem",
                user_id="u10001",
                include_logs=True,
                full_logs=True,
                log_runner=lambda u, *_a: SimpleNamespace(
                    returncode=0,
                    stdout=big_stdout if u == "xiaomi-nvr.service" else "",
                    stderr="",
                ),
            )
            full_encoded = (json.dumps(full_report, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            self.assertGreater(len(full_encoded), diag_mod.MAX_DIAGNOSTICS_BYTES)
            self.assertTrue(full_report["options"]["fullLogs"])
            self.assertEqual(full_report["options"]["maxBytes"], diag_mod.MAX_FULL_DIAGNOSTICS_BYTES)
            self.assertFalse(full_report["truncated"])
            self.assertEqual(
                len([e for e in full_report["logs"]["entries"] if e["unit"] == "xiaomi-nvr.service"]),
                1800,
            )
            self.assertNotIn("secret-1799.txt", full_encoded.decode("utf-8"))
            self.assertNotIn("CamSecret", full_encoded.decode("utf-8"))

            with patch.object(diag_mod, "MAX_FULL_DIAGNOSTICS_BYTES", 14336):
                oom_capped = diag_mod.collect_diagnostics(
                    root=root,
                    catalog_dir=hub_base / "catalog",
                    public_key=hub_base / "trusted-repository-public.pem",
                    user_id="u10001",
                    include_logs=True,
                    full_logs=True,
                    log_runner=lambda u, *_a: SimpleNamespace(
                        returncode=0,
                        stdout=big_stdout if u == "xiaomi-nvr.service" else "",
                        stderr="",
                    ),
                )
            self.assertLessEqual(
                len((json.dumps(oom_capped, ensure_ascii=False, indent=2) + "\n").encode("utf-8")),
                14336,
            )
            self.assertIn("full_log_budget_16mib_trimmed", oom_capped["truncationReasons"])

    def test_diagnostics_download_and_prepare_download_channels(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            root = work / "nas"
            root.mkdir()
            self._prepare_nas_with_secrets(root, plant_corrupt_lan_auth=False)
            hub_base = root / "data/plugin/plugin-hub"
            anchor = hub_base / "trusted-repository-public.pem"
            inst = HubInstaller(
                catalog_dir=hub_base / "catalog",
                public_key=anchor,
                user_id="u10001",
                root=root,
                execute_system=False,
            )

            # 1) LAN direct server: zero /nas/pool0 mutation, direct streaming download enabled
            pool_before = snapshot_tree(root / "nas/pool0")
            lan_srv = HubWebServer(("127.0.0.1", 0), installer=inst, trusted_proxy=False)
            start_test_server(lan_srv)
            try:
                lan_base = f"http://127.0.0.1:{lan_srv.server_address[1]}"
                opener = urllib.request.build_opener(
                    urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
                ).open
                _, auth, _ = json_request(
                    opener,
                    f"{lan_base}/api/auth/login",
                    {"userId": "u10001", "password": "test-password-for-diag-api"},
                )
                lan_hdrs = {"X-Hub-Session": auth["sessionToken"], "X-CSRF-Token": auth["csrfToken"]}

                for query, expected in (("pluginId=dockerctl", 200), ("pluginId=unknown", 404),
                                        ("pluginId=", 400), ("pluginId=nvr&pluginId=dockerctl", 400)):
                    st, body, _ = json_request(opener, f"{lan_base}/api/diagnostics?{query}", headers=lan_hdrs)
                    self.assertEqual(st, expected)
                    if st == 200:
                        self.assertEqual(body["diagnostics"]["scope"], {"pluginId": "dockerctl"})
                        self.assertIn("dockerctl", body["filename"])
                for invalid in (None, "", 1):
                    st, _, _ = json_request(opener, f"{lan_base}/api/diagnostics/prepare-download",
                                            {"pluginId": invalid}, headers=lan_hdrs)
                    self.assertEqual(st, 400)
                st, prepared, _ = json_request(opener, f"{lan_base}/api/diagnostics/prepare-download",
                                                {"pluginId": "dockerctl"}, headers=lan_hdrs)
                self.assertEqual(st, 200)
                url = prepared["browserDownloadUrl"]
                self.assertIn("pluginId=dockerctl", url)
                dl = urllib.request.Request(f"{lan_base}/{url}", headers=lan_hdrs)
                with opener(dl, timeout=5) as resp:
                    scoped = json.load(resp)
                self.assertEqual(scoped["scope"], {"pluginId": "dockerctl"})
                self.assertNotIn("host", scoped)
                cli_output = work / "plugin-only.json"
                self.assertEqual(hub_cli.main(["--user-id", "10001", "--root", str(root), "--no-system", "diagnostics",
                                               "--plugin-id", "dockerctl", "--output", str(cli_output)]), 0)
                self.assertEqual(json.loads(cli_output.read_text())["scope"], scoped["scope"])

                st_diag, diag_body, _ = json_request(
                    opener, f"{lan_base}/api/diagnostics?includeLogs=0", headers=lan_hdrs
                )
                self.assertEqual(st_diag, 200)
                self.assertEqual(
                    diag_body["downloadBridge"],
                    {"androidNormalDownload": False, "windowsMicroApp": False, "browserHttp": True},
                )

                req = urllib.request.Request(f"{lan_base}/api/diagnostics/download?includeLogs=0", headers=lan_hdrs)
                with opener(req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    cd = resp.headers.get("Content-Disposition") or ""
                    self.assertIn("attachment", cd)
                    self.assertIn(".json", cd)
                    dl_json = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(dl_json["options"]["fullLogs"])
                self.assertEqual(snapshot_tree(root / "nas/pool0"), pool_before)
                self.assertFalse((root / "nas/pool0/u10001/data/PluginHub-Exports").exists())

                st_prep, prep_body, _ = json_request(
                    opener,
                    f"{lan_base}/api/diagnostics/prepare-download",
                    {"includeLogs": False, "windowMinutes": 60},
                    headers=lan_hdrs,
                )
                self.assertEqual(st_prep, 200)
                self.assertEqual(prep_body["fileServicePath"], "")
                self.assertEqual(prep_body["browserDownloadUrl"], "api/diagnostics/download?includeLogs=0")
                self.assertEqual(snapshot_tree(root / "nas/pool0"), pool_before)
                self.assertFalse((root / "nas/pool0/u10001/data/PluginHub-Exports").exists())
            finally:
                lan_srv.shutdown()
                lan_srv.server_close()

            # 2) App proxy server: blocks direct download (403), stages into PluginHub-Exports/diagnostics/
            proxy_pool_mount = work / "proxy-pool0"
            proxy_srv = HubWebServer(
                ("127.0.0.1", 0),
                installer=inst,
                trusted_proxy=True,
                cgi_proxy_token="proxy-secret-token-1234",
                pool_mount=proxy_pool_mount,
            )
            start_test_server(proxy_srv)
            try:
                addr = proxy_srv.server_address
                proxy_hdrs = {
                    "X-Xiaomi-Proxy-Token": "proxy-secret-token-1234",
                    "X-Xiaomi-Authenticated-User": "u10001",
                }
                conn = http.client.HTTPConnection(*addr, timeout=5)
                try:
                    conn.request("GET", "/", headers=proxy_hdrs)
                    html = conn.getresponse().read()
                    sess_tok = re.search(rb'name="session-token" content="([^"]+)', html)[1].decode()
                    csrf_tok = re.search(rb'name="csrf-token" content="([^"]+)', html)[1].decode()
                    authed = {**proxy_hdrs, "X-Hub-Session": sess_tok, "X-CSRF-Token": csrf_tok}

                    conn.request("GET", "/api/diagnostics?includeLogs=0", headers=authed)
                    r_diag = conn.getresponse()
                    diag_json = json.loads(r_diag.read())
                    self.assertEqual(r_diag.status, 200)
                    self.assertEqual(
                        diag_json["downloadBridge"],
                        {"androidNormalDownload": True, "windowsMicroApp": True, "browserHttp": False},
                    )

                    conn.request("GET", "/api/diagnostics/download?includeLogs=0", headers=authed)
                    r_dl = conn.getresponse()
                    dl_err = json.loads(r_dl.read())
                    self.assertEqual(r_dl.status, 403)
                    self.assertEqual(dl_err["errorCode"], "CLIENT_DOWNLOAD_BRIDGE_REQUIRED")

                    # A duplicate scope is ambiguous and must fail rather than falling
                    # through to a whole-device export or staging a file.
                    ambiguous = b'{"pluginId":"dockerctl","pluginId":null}'
                    conn.request("POST", "/api/diagnostics/prepare-download", body=ambiguous,
                                 headers={**authed, "Content-Type": "application/json"})
                    r_ambiguous = conn.getresponse()
                    self.assertEqual(r_ambiguous.status, 400)
                    self.assertEqual(json.loads(r_ambiguous.read())["errorCode"], "INVALID_REQUEST")
                    self.assertFalse(proxy_pool_mount.exists())

                    # Pool missing -> 503 DATA_POOL_NOT_READY and zero directory auto-creation
                    payload_bytes = json.dumps({"includeLogs": False, "windowMinutes": 60}).encode()
                    conn.request(
                        "POST",
                        "/api/diagnostics/prepare-download",
                        body=payload_bytes,
                        headers={**authed, "Content-Type": "application/json", "Content-Length": str(len(payload_bytes))},
                    )
                    r_missing = conn.getresponse()
                    missing_json = json.loads(r_missing.read())
                    self.assertEqual(r_missing.status, 503)
                    self.assertEqual(missing_json["errorCode"], "DATA_POOL_NOT_READY")
                    self.assertFalse(proxy_pool_mount.exists())

                    # Pool mounted -> stages file atomically and honors bounded retention cleanup
                    data_root = proxy_pool_mount / "u10001/data"
                    data_root.mkdir(parents=True)
                    diag_export_dir = data_root / "PluginHub-Exports" / "diagnostics"
                    diag_export_dir.mkdir(parents=True)
                    stale_old = diag_export_dir / "old-expired.json"
                    stale_old.write_text("{}", encoding="utf-8")
                    old_ts = 1_000_000.0
                    os.utime(stale_old, (old_ts, old_ts))
                    keep_other = diag_export_dir / "readme.txt"
                    keep_other.write_text("do not delete", encoding="utf-8")
                    for idx in range(12):
                        p = diag_export_dir / f"hist-{idx:02d}.json"
                        p.write_text("{}", encoding="utf-8")
                        now_ts = os.path.getmtime(p) - (20 - idx)
                        os.utime(p, (now_ts, now_ts))

                    conn.request(
                        "POST",
                        "/api/diagnostics/prepare-download",
                        body=payload_bytes,
                        headers={**authed, "Content-Type": "application/json", "Content-Length": str(len(payload_bytes))},
                    )
                    r_ok = conn.getresponse()
                    ok_json = json.loads(r_ok.read())
                    self.assertEqual(r_ok.status, 200, ok_json)
                    self.assertTrue(ok_json["fileServicePath"].startswith("/pool0/data/PluginHub-Exports/diagnostics/"))
                    staged_path = diag_export_dir / ok_json["filename"]
                    self.assertTrue(staged_path.is_file())
                    self.assertTrue(json.loads(staged_path.read_text(encoding="utf-8"))["options"]["fullLogs"])
                    self.assertFalse(stale_old.exists())
                    self.assertTrue(keep_other.exists())
                    remaining_jsons = list(diag_export_dir.glob("*.json"))
                    self.assertLessEqual(len(remaining_jsons), dl_bridge_mod.DEFAULT_MAX_RETAINED_FILES)

                    # The app's native-download branch stages the selected plugin only.
                    scoped_bytes = json.dumps({"includeLogs": True, "pluginId": "dockerctl"}).encode()
                    conn.request("POST", "/api/diagnostics/prepare-download", body=scoped_bytes,
                                 headers={**authed, "Content-Type": "application/json"})
                    r_scoped = conn.getresponse()
                    scoped_json = json.loads(r_scoped.read())
                    self.assertEqual(r_scoped.status, 200, scoped_json)
                    staged_scoped = json.loads((diag_export_dir / scoped_json["filename"]).read_text(encoding="utf-8"))
                    self.assertEqual(staged_scoped["scope"], {"pluginId": "dockerctl"})
                    self.assertTrue(staged_scoped["options"]["fullLogs"])
                    self.assertTrue(staged_scoped["logs"]["enabled"])
                    self.assertNotIn("host", staged_scoped)
                    self.assertEqual([p["id"] for p in staged_scoped["plugins"]["packages"]], ["dockerctl"])
                    self.assertTrue(set(staged_scoped["logs"]["persistentFilesRead"]) <=
                                    {"dockerctl.log", "dockerctl.log.1"})
                finally:
                    conn.close()
            finally:
                proxy_srv.shutdown()
                proxy_srv.server_close()


if __name__ == "__main__":
    unittest.main()

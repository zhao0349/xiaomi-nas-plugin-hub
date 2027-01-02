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


from tests.helpers.diagnostics_fixtures import (
    HubDiagnosticsTestBase,
    _AfUnixHealthHandler,
    _jlog,
    _make_signed_third_party_source,
    _write_managed_state,
)


class HubDiagnosticsTest(HubDiagnosticsTestBase):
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
        from hub.log_utils import redact_secrets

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


if __name__ == "__main__":
    unittest.main()

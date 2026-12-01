"""Security, sanitization, size-budget, degradation, and parity tests for hub.diagnostics."""

from __future__ import annotations

import http.cookiejar
import json
import os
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
from hub.installer import HubInstaller
from hub.server import HubWebServer
from tests._helpers import json_request
from tests.test_hub_deploy import _build_full_signed_catalog, _snapshot_tree


def _jlog(msg: str, *, priority: str = "3", ts: str = "1762420000123456") -> str:
    return json.dumps(
        {
            "__REALTIME_TIMESTAMP": ts,
            "PRIORITY": priority,
            "MESSAGE": msg,
        },
        ensure_ascii=False,
    )


class HubDiagnosticsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls._work = Path(cls._tmp.name)
        cls._cat_dir, cls._pub_key, cls._fp = _build_full_signed_catalog(
            cls._work, name_prefix="diag", version="1.0.0", plugin_id="dockerctl"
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
            catalog_dir=hub_base / "catalog",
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
        if plant_corrupt_lan_auth:
            (hub_base / "security/lan-auth.json").parent.mkdir(parents=True, exist_ok=True)
            (hub_base / "security/lan-auth.json").write_text(
                json.dumps({"passwordHash": secrets_planted["lan_hash"]}),
                encoding="utf-8",
            )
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
            before = _snapshot_tree(root)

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
            after = _snapshot_tree(root)
            self.assertEqual(before, after)
            self.assertEqual(called_units, [])
            self.assertEqual(report["schemaVersion"], 1)
            self.assertFalse(report["options"]["includeLogs"])
            self.assertFalse(report["logs"]["enabled"])
            self.assertEqual(report["sectionStatus"]["logs"], "skipped")
            self.assertEqual(report["hub"]["trustAnchor"]["sha256"], self._fp)

            serialized = json.dumps(report, ensure_ascii=False)
            self.assertLessEqual(len(serialized.encode("utf-8")), diag_mod.MAX_DIAGNOSTICS_BYTES)
            for label, secret_val in planted.items():
                self.assertNotIn(secret_val, serialized, f"Leaked {label}")

            # Verify read-only even on a completely blank root via CLI (zero directories created!)
            virgin_root = work / "virgin-nas"
            virgin_root.mkdir()
            before_virgin = _snapshot_tree(virgin_root)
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
            self.assertEqual(before_virgin, _snapshot_tree(virgin_root))
            self.assertFalse((virgin_root / "data").exists())
            self.assertTrue(mock_out.write.called)

    def test_malicious_log_redaction_dropping_and_non_managed_unit_exclusion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nas"
            root.mkdir()
            self._prepare_nas_with_secrets(root)

            # Inject a tampered non-managed unit name in an invalid state file to prove unit allowlist still blocks it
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

            queried_units: list[str] = []

            def _mock_journal(unit: str, _win: int, _to: float):
                queried_units.append(unit)
                lines = [
                    _jlog("-----BEGIN " + "EC PRIVATE KEY----- SECRET_PEM_DATA"),
                    _jlog("Cookie: xiaomi_plugin_hub_session=TOPSECRET_SESSION_VAL"),
                    _jlog("Authorization: Bearer TOPSECRET_BEARER_TOKEN"),
                    _jlog("Header dump X-Hub-Session: TOPSECRET_HUB_HDR"),
                    _jlog("header X-Nvr-Session: NVR_PRIVATE_FIXTURE"),
                    _jlog("grant xiaomi_nvr_media_session=NVR_PRIVATE_FIXTURE"),
                    _jlog("connection rtsps://owner:NVR_PRIVATE_FIXTURE@camera.invalid/video"),
                    _jlog("Env ADMIN_TOKEN=TOPSECRET_ENV_VAL"),
                    _jlog(json.dumps({"access_token": "PRIVATE_LOG_FIXTURE"})),
                    _jlog("binary garbage \x00\x01\x02\x03\x04\x05\x06\x07"),
                    _jlog("sync failed url=https://admin:SecretPass123@nas.lan:8443/upload?token=LeakQuery99"),
                    _jlog("read error at /nas/pool0/u10001/data/private-photo-2026.jpg token=SecretInlineVal"),
                    _jlog("backup scan /nas/pool1/u10001/media/private-archive-2026.mkv"),
                    _jlog("ui notice <script>alert(1)</script> benign error"),
                ]
                return SimpleNamespace(returncode=0, stdout="\n".join(lines), stderr="")

            report = diag_mod.collect_diagnostics(
                root=root,
                catalog_dir=root / "data/plugin/plugin-hub/catalog",
                public_key=root / "data/plugin/plugin-hub/trusted-repository-public.pem",
                user_id="u10001",
                include_logs=True,
                log_runner=_mock_journal,
            )
            self.assertNotIn("sshd.service", queried_units)
            self.assertEqual(
                queried_units,
                ["xiaomi-plugin-hub.service", "xiaomi-plugin-hub-restore.service", "xiaomi-dockerctl.service"],
            )
            self.assertGreater(report["logs"]["droppedUnsafeCount"], 0)
            serialized = json.dumps(report, ensure_ascii=False)
            for forbidden in (
                "SECRET_PEM_DATA",
                "TOPSECRET_SESSION_VAL",
                "TOPSECRET_BEARER_TOKEN",
                "TOPSECRET_HUB_HDR",
                "NVR_PRIVATE_FIXTURE",
                "TOPSECRET_ENV_VAL",
                "PRIVATE_LOG_FIXTURE",
                "SecretPass123",
                "LeakQuery99",
                "private-photo-2026.jpg",
                "private-archive-2026.mkv",
                "SecretInlineVal",
            ):
                self.assertNotIn(forbidden, serialized)
            self.assertIn("/nas/pool0/[REDACTED_USER_PATH]", serialized)
            self.assertIn("/nas/pool1/[REDACTED_USER_PATH]", serialized)
            self.assertIn("https://[REDACTED]@nas.lan:8443/upload?[REDACTED]", serialized)
            self.assertIn("<script>alert(1)</script>", serialized)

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
                # Emit many max-length entries to exercise budget checks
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
                    "--output",
                    str(out_file),
                ]
            )
            self.assertEqual(rc, 0)
            self.assertTrue(out_file.is_file())
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(out_file.stat().st_mode), 0o600)
            cli_report = json.loads(out_file.read_text(encoding="utf-8"))

            srv = HubWebServer(
                ("127.0.0.1", 0),
                installer=inst,
                dev=False,
                trusted_proxy=False,
            )
            threading.Thread(target=srv.serve_forever, daemon=True).start()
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

                # Disallowed query parameter rejected
                st_bad_q, bad_q_body, _ = json_request(opener, f"{base}/api/diagnostics?unit=sshd.service", headers=headers)
                self.assertEqual(st_bad_q, 400)
                self.assertEqual(bad_q_body["errorCode"], "INVALID_REQUEST")

                st_ok, api_body, ok_hdrs = json_request(opener, f"{base}/api/diagnostics?includeLogs=0", headers=headers)
                self.assertEqual(st_ok, 200)
                self.assertEqual(ok_hdrs.get("Cache-Control"), "no-store")
                self.assertTrue(api_body["ok"])
                self.assertTrue(api_body["filename"].endswith(".json"))
                api_report = api_body["diagnostics"]
                self.assertEqual(set(cli_report.keys()), set(api_report.keys()))
                self.assertEqual(cli_report["options"], api_report["options"])
                self.assertEqual(cli_report["sectionStatus"], api_report["sectionStatus"])
                self.assertEqual(cli_report["hub"]["trustAnchor"], api_report["hub"]["trustAnchor"])
                self.assertEqual(cli_report["plugins"], api_report["plugins"])
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()

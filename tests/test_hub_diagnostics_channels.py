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


class HubDiagnosticsChannelsTest(HubDiagnosticsTestBase):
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

        from hub import log_utils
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

        from hub import log_utils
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

        from hub import log_utils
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

"""Native-entry gateway, bridge isolation, boot restore, and packaging checks."""

from __future__ import annotations

import base64
import io
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import unittest
import urllib.request
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import hub.installer as installer_mod
from adapters.devicemanager.runtime.server import DeviceManagerRequestHandler
from hub.installer import HubInstaller
from hub.native_entry import (
    _is_valid_gateway_token,
    _sanitize_forwarded_query,
    build_plugin_projection_descriptor,
    cgi_main,
    install,
    main as native_entry_main,
    page_request,
    render_nginx,
    withdraw,
)
from hub.security import LanAuthManager, load_native_access_and_proxy_token, load_or_create_plugin_secret
from hub.server import HubRequestHandler, HubWebServer
from plugin_sdk.runtime import Request, UnixServer, plugin_application
from scripts.build_catalog import build_catalog
from scripts.verify_release import VerificationError, verify_release_catalog
from tests._helpers import REPO_ROOT, build_sample_catalog, json_request, start_test_server


from tests.test_native_entry import _write_bridge_state


class NativeEntryGatewayTest(unittest.TestCase):
    @unittest.skipUnless(hasattr(socket, 'AF_UNIX'), 'the installed plugin uses a Unix socket')
    @unittest.skipUnless(os.name == "posix", "POSIX boot restore helper")
    def test_route_body_limits_and_dockerctl_timeout_alignment(self) -> None:
        hub_conf = (REPO_ROOT / "adapters" / "hub-store" / "xiaomi-plugin-hub.conf").read_text(encoding="utf-8")
        self.assertIn("proxy_read_timeout 90s;", hub_conf)
        self.assertIn("fastcgi_read_timeout 90s;", render_nginx("u10001"))

        access = {"user_id": "u10001", "allowed_users": ["u10001"]}
        with tempfile.TemporaryDirectory() as tmp, patch("hub.native_entry.UnixConnection") as conn:
            state_dir = Path(tmp)
            _write_bridge_state(state_dir, "pcbackup")
            _write_bridge_state(state_dir, "dockerctl")
            _write_bridge_state(state_dir, "nvr", native_projected=True)
            resp = conn.return_value.getresponse.return_value
            resp.status = 200
            resp.getheaders.return_value = [("Content-Type", "application/json")]
            resp.read.return_value = b'{"ok":true}'

            nvr_png = b"\x89PNG\r\n\x1a\n" + (b"X" * 70000)
            st_snap, _, _ = page_request(
                {
                    "USER": "u10001",
                    "REQUEST_URI": "/plugin/10001/xmhubnvr/api/snapshots/prepare-download?filename=cam1.png",
                    "REQUEST_METHOD": "POST",
                    "CONTENT_TYPE": "image/png",
                    "CONTENT_LENGTH": str(len(nvr_png)),
                },
                io.BytesIO(nvr_png),
                access,
                state_dir,
            )
            self.assertEqual(st_snap, 200)
            self.assertEqual(
                conn.return_value.request.call_args.args[1],
                "/plugin/u10001/nvr/api/snapshots/prepare-download?filename=cam1.png",
            )
            self.assertEqual(conn.return_value.request.call_args.args[2], nvr_png)
            conn.reset_mock()

            st_snap_413, _, _ = page_request(
                {
                    "USER": "u10001",
                    "REQUEST_URI": "/plugin/10001/xmhubnvr/api/snapshots/prepare-download?filename=cam1.png",
                    "REQUEST_METHOD": "POST",
                    "CONTENT_TYPE": "image/png",
                    "CONTENT_LENGTH": str(8 * 1024 * 1024 + 1),
                },
                io.BytesIO(),
                access,
                state_dir,
            )
            self.assertEqual(st_snap_413, 413)
            conn.assert_not_called()

            chunk_payload = json.dumps({"dataBase64": base64.b64encode(b"X" * 65536).decode("ascii")}).encode("utf-8")
            st_chunk, _, _ = page_request(
                {"USER": "u10001", "REQUEST_URI": "/plugin/10001/pluginhub/apps/pcbackup/api/jobs/chunk", "REQUEST_METHOD": "POST", "CONTENT_LENGTH": str(len(chunk_payload))},
                io.BytesIO(chunk_payload),
                access,
                state_dir,
            )
            self.assertEqual(st_chunk, 200)

            conn.reset_mock()
            st_413, _, _ = page_request(
                {"USER": "u10001", "REQUEST_URI": "/plugin/10001/pluginhub/apps/pcbackup/api/jobs", "REQUEST_METHOD": "POST", "CONTENT_LENGTH": str(len(chunk_payload))},
                io.BytesIO(chunk_payload),
                access,
                state_dir,
            )
            self.assertEqual(st_413, 413)
            conn.assert_not_called()

            for uri, method, body, timeout_s in (
                ("/plugin/10001/pluginhub/apps/dockerctl/api/compose/up", "POST", b"x" * (96 * 1024), 75),
                ("/plugin/10001/pluginhub/apps/dockerctl/api/containers/upgrade", "POST", b'{"id":"portainer"}', 75),
                ("/plugin/10001/pluginhub/apps/dockerctl/api/operations?id=dk-op-1", "GET", b"", 60),
            ):
                st, _, _ = page_request(
                    {"USER": "u10001", "REQUEST_URI": uri, "REQUEST_METHOD": method, **({"CONTENT_LENGTH": str(len(body))} if body else {})},
                    io.BytesIO(body),
                    access,
                    state_dir,
                )
                self.assertEqual(st, 200)
                self.assertEqual(conn.call_args.kwargs["timeout"], timeout_s)

    def test_gateway_origin_framing_and_stderr_redaction(self) -> None:
        access = {"user_id": "u10001", "allowed_users": ["u10001"]}
        with tempfile.TemporaryDirectory() as tmp, patch("hub.native_entry.UnixConnection") as conn:
            root = Path(tmp)
            state_dir = root / "state"
            _write_bridge_state(state_dir, "devicemanager")
            dm_tok = root / "data" / "plugin" / "xiaomi-device-manager" / "gateway-proxy-token"
            dm_tok.parent.mkdir(parents=True, exist_ok=True)
            dm_tok.write_text("dm-plugin-proxy-token-secret-2026\n", encoding="utf-8")

            with self.subTest("malformed_uri_framing_and_unsafe_origin_400_403"):
                for bad_env, body, expected_status in (
                    ({"REQUEST_METHOD": "GET", "REQUEST_URI": "http://[::1/bad"}, b"", 400),
                    ({"REQUEST_METHOD": "GET", "REQUEST_URI": "/plugin/10001/pluginhub/api/status", "CONTENT_LENGTH": "2"}, b"{}", 400),
                    ({"REQUEST_METHOD": "POST", "REQUEST_URI": "/plugin/10001/pluginhub/api/install", "CONTENT_LENGTH": "+2"}, b"{}", 400),
                    ({"REQUEST_METHOD": "POST", "REQUEST_URI": "/plugin/10001/pluginhub/api/install", "HTTP_TRANSFER_ENCODING": "chunked"}, b"0\r\n\r\n", 400),
                    ({"REQUEST_METHOD": "POST", "REQUEST_URI": "/plugin/10001/pluginhub/api/install", "CONTENT_LENGTH": "10"}, b"short", 400),
                    ({"REQUEST_METHOD": "POST", "REQUEST_URI": "/plugin/10001/pluginhub/api/install", "CONTENT_LENGTH": "2", "HTTP_HOST": "192.168.31.10:8443", "HTTP_ORIGIN": "https://evil.example", "HTTP_SEC_FETCH_SITE": "cross-site"}, b"{}", 403),
                    ({"REQUEST_METHOD": "POST", "REQUEST_URI": "/plugin/10001/pluginhub/api/install", "CONTENT_LENGTH": "2", "HTTP_HOST": "192.168.31.10:8443", "HTTP_ORIGIN": "http://[::1"}, b"{}", 403),
                ):
                    st, _, _ = page_request({"USER": "u10001", **bad_env}, io.BytesIO(body), access, state_dir)
                    self.assertEqual(st, expected_status, msg=bad_env)

            with self.subTest("stderr_redacts_session_and_query_secrets"):
                err_buf = io.StringIO()
                with patch("sys.stderr", err_buf):
                    st_log, _, _ = page_request(
                        {
                            "USER": "u10001",
                            "REQUEST_METHOD": "POST",
                            "REQUEST_URI": "/plugin/10001/pluginhub/api/install",
                            "CONTENT_LENGTH": "2",
                            "HTTP_HOST": "192.168.31.10:8443",
                            "HTTP_ORIGIN": "https://evil.example/tok?secret=123",
                            "HTTP_X_HUB_SESSION": "super-secret-session",
                        },
                        io.BytesIO(b"{}"),
                        access,
                        state_dir,
                    )
                self.assertEqual(st_log, 403)
                self.assertNotIn("super-secret-session", err_buf.getvalue())
                self.assertNotIn("secret=123", err_buf.getvalue())

            with self.subTest("app_proxy_allows_file_null_while_lan_direct_denies"):
                resp = conn.return_value.getresponse.return_value
                resp.status = 200
                resp.getheaders.return_value = [("Content-Type", "application/json")]
                resp.read.return_value = b'{"ok":true}'
                for origin in ("file://", "null"):
                    st_app, _, _ = page_request(
                        {"USER": "u10001", "REQUEST_METHOD": "POST", "REQUEST_URI": "/plugin/10001/pluginhub/api/install", "CONTENT_LENGTH": "2", "HTTP_HOST": "192.168.31.10:8443", "HTTP_ORIGIN": origin, "HTTP_SEC_FETCH_SITE": "cross-site"},
                        io.BytesIO(b"{}"),
                        access,
                        state_dir,
                    )
                    self.assertEqual(st_app, 200)
                    st_lan, _, body_lan = page_request(
                        {"USER": "u10001", "REQUEST_METHOD": "POST", "REQUEST_URI": "/plugin/10001/pluginhub/apps/devicemanager/api/ups/policy", "CONTENT_LENGTH": "2", "HTTP_HOST": "192.168.31.10:8443", "HTTP_ORIGIN": origin, "HTTP_SEC_FETCH_SITE": "cross-site"},
                        io.BytesIO(b"{}"),
                        access,
                        state_dir,
                        nas_root=root,
                        lan_market_prefix="/plugin/10001/pluginhub",
                        proxy_token="hub-proxy-tok",
                    )
                    self.assertEqual(st_lan, 403)
                    self.assertEqual(json.loads(body_lan.decode("utf-8"))["errorCode"], "CROSS_ORIGIN_DENIED")

    def test_cgi_main_fail_closed_crlf_strip_and_gateway_token_validation(self) -> None:
        access = {"user_id": "u10001", "allowed_users": ["u10001"]}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            acc_file = root / "native-access.json"
            tok_file = root / "gateway-proxy-token"
            acc_file.write_text("[]", encoding="utf-8")
            tok_file.write_text("gw-secret-token-value-123456\n", encoding="utf-8")
            out_503 = io.BytesIO()
            with (
                patch("hub.native_entry.ACCESS_FILE", acc_file),
                patch("hub.native_entry.PROXY_TOKEN_FILE", tok_file),
                patch("sys.stdout", SimpleNamespace(buffer=out_503)),
                patch("sys.stdin", SimpleNamespace(buffer=io.BytesIO())),
            ):
                cgi_main()
            self.assertIn(b"Status: 503", out_503.getvalue())

            acc_file.write_text(json.dumps(access), encoding="utf-8")
            out_timeout = io.BytesIO()
            with (
                patch("hub.native_entry.ACCESS_FILE", acc_file),
                patch("hub.native_entry.PROXY_TOKEN_FILE", tok_file),
                patch("hub.native_entry.page_request", side_effect=TimeoutError()),
                patch("sys.stdout", SimpleNamespace(buffer=out_timeout)),
            ):
                cgi_main()
            self.assertIn(b"Status: 504", out_timeout.getvalue())

            out_crlf = io.BytesIO()
            with (
                patch("hub.native_entry.ACCESS_FILE", acc_file),
                patch("hub.native_entry.PROXY_TOKEN_FILE", tok_file),
                patch("hub.native_entry.page_request", return_value=(200, [("Content-Type", "application/json"), ("X-Bad", "a\r\nb")], b"{}")),
                patch("sys.stdout", SimpleNamespace(buffer=out_crlf)),
            ):
                cgi_main()
            self.assertNotIn("X-Bad", out_crlf.getvalue().decode("utf-8"))

            self.assertTrue(_is_valid_gateway_token("gateway-secret-token-2026-ok"))
            self.assertFalse(_is_valid_gateway_token("gateway-token\nwith-newline"))
            tok_file.write_text("bad\ntoken-with-newline-123456", encoding="utf-8")
            with self.assertRaises(SystemExit):
                load_native_access_and_proxy_token(native_access_file=acc_file, proxy_token_file=tok_file, owner_uid="u10001")

    def test_hub_handler_channel_identity_and_hub_bridge_js(self) -> None:
        handler = object.__new__(HubRequestHandler)
        handler.path = "/plugin/u10001/pluginhub/index.html"
        handler.server = SimpleNamespace(
            user_id="u10001", uid_num="10001", admin_users={"u10001"},
            trusted_proxy=True, proxy_token=None, cgi_proxy_token=None, require_account_header=True,
        )
        for headers, denied in (
            ({"X-Xiaomi-Authenticated-User": "u10001"}, True),
            ({"X-Xiaomi-Client-DN": "CN=nas.10001.client", "X-Xiaomi-Client-Verify": "SUCCESS"}, False),
        ):
            handler.headers = headers
            self.assertEqual(handler._has_conflicting_client_identity(), denied)

        handler.server.cgi_proxy_token = "gw-shared-proxy-token-2026"
        handler.headers = {"X-Xiaomi-Authenticated-User": "u10001", "X-Xiaomi-Proxy-Token": "wrong"}
        self.assertTrue(handler._has_conflicting_client_identity())
        handler.headers = {"X-Xiaomi-Authenticated-User": "u10001", "X-Xiaomi-Proxy-Token": "gw-shared-proxy-token-2026"}
        self.assertFalse(handler._has_conflicting_client_identity())

        subprocess.run(["node", "tests/hub_bridge.cjs"], check=True, capture_output=True, text=True)

    def test_per_plugin_gateway_token_isolation_and_fail_closed_missing_token(self) -> None:
        for pid in ("115sync", "aliyundrivesync", "dockerctl", "motrix", "nvr", "pcbackup", "qbittorrent", "webdav"):
            srv_src = (REPO_ROOT / "adapters" / pid / "runtime" / "server.py").read_text(encoding="utf-8")
            self.assertNotIn("plugin-hub/", srv_src, msg=pid)
            self.assertIn("_vendor", srv_src, msg=pid)

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            cat_dir = work / "catalog"
            signing_key = work / "keys" / "repo.pem"
            build_catalog(output_dir=cat_dir, signing_key=signing_key, create_key=True, plugin_ids=["devicemanager"])
            self.assertTrue(verify_release_catalog(cat_dir, repo_root=None)["ok"])

            nas_root = work / "nas-root"
            (nas_root / "data" / "plugin").mkdir(parents=True)
            install("u10001", nas_root, cat_dir)
            hub_base = nas_root / "data" / "plugin" / "plugin-hub"
            hub_token = (hub_base / "gateway-proxy-token").read_text(encoding="utf-8").strip()

            inst = HubInstaller(catalog_dir=cat_dir, public_key=cat_dir / "repository-public.pem", user_id="u10001", root=nas_root, execute_system=False)
            inst.install("devicemanager")
            dm_base = nas_root / "data" / "plugin" / "xiaomi-device-manager"
            dm_token = (dm_base / "gateway-proxy-token").read_text(encoding="utf-8").strip()
            self.assertNotEqual(dm_token, hub_token)

            access = {"user_id": "u10001", "allowed_users": ["u10001"]}
            with patch("hub.native_entry.UnixConnection") as conn:
                resp = conn.return_value.getresponse.return_value
                resp.status = 200
                resp.getheaders.return_value = [("Content-Type", "application/json")]
                resp.read.return_value = b'{"ok":true}'
                st_ok, _, _ = page_request(
                    {"USER": "u10001", "REQUEST_URI": "/plugin/10001/pluginhub/apps/devicemanager/api/status", "REQUEST_METHOD": "GET"},
                    io.BytesIO(), access, state_dir=hub_base / "state", proxy_token=hub_token,
                )
            self.assertEqual(st_ok, 200)
            self.assertEqual(conn.return_value.request.call_args.args[3]["X-Xiaomi-Proxy-Token"], dm_token)

            dm_h = object.__new__(DeviceManagerRequestHandler)
            dm_h.path = "/plugin/u10001/devicemanager/api/live"
            dm_h.server = SimpleNamespace(user_id="u10001", uid_num="10001", admin_users={"u10001"}, dev=False, trusted_proxy=True, proxy_token=None, cgi_proxy_token=dm_token)
            dm_h.headers = {"X-Xiaomi-Authenticated-User": "u10001", "X-Xiaomi-Proxy-Token": hub_token}
            self.assertTrue(dm_h._has_conflicting_client_identity())

            (dm_base / "gateway-proxy-token").unlink()
            (dm_base / "native-access.json").unlink()
            st_miss, _, body_miss = page_request(
                {"USER": "u10001", "REQUEST_URI": "/plugin/10001/pluginhub/apps/devicemanager/api/status", "REQUEST_METHOD": "GET"},
                io.BytesIO(), access, state_dir=hub_base / "state", proxy_token=hub_token,
            )
            self.assertEqual(st_miss, 503)
            self.assertEqual(json.loads(body_miss.decode("utf-8"))["errorCode"], "PLUGIN_GATEWAY_TOKEN_MISSING")
            self.assertIn("PLUGIN_GATEWAY_TOKEN_MISSING", (REPO_ROOT / "hub/web/app.js").read_text(encoding="utf-8"))

    def test_vendor_modules_standalone_packaging_and_release_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            signing_key = work / "keys" / "repo.pem"
            adapters_v = work / "adapters_v"
            adapter_copy = adapters_v / "dockerctl"
            shutil.copytree(REPO_ROOT / "adapters" / "dockerctl", adapter_copy)
            spec = json.loads((adapter_copy / "spec.json").read_text(encoding="utf-8"))
            v_cat = work / "vcat"
            v_info = build_catalog(output_dir=v_cat, signing_key=signing_key, create_key=True, adapters_root=adapters_v, plugin_ids=["dockerctl"])
            self.assertTrue(verify_release_catalog(v_cat, repo_root=None)["ok"])
            extract_v = work / "extracted-v"
            with zipfile.ZipFile(v_cat / v_info["catalog"]["packages"][0]["bundle"]) as zf:
                zf.extractall(extract_v)
            help_proc = subprocess.run([sys.executable, str(extract_v / "runtime/server.py"), "--help"], cwd=str(work), capture_output=True, text=True, check=False)
            self.assertEqual(help_proc.returncode, 0, msg=help_proc.stderr)

            # Import the *packaged* logger outside the Hub repository. Without
            # the explicit opt-in it must ignore even a host-shaped decoy.
            simulated = work / "standalone-root"
            logs = simulated / "data/plugin/plugin-hub/logs"
            decoy = logs.parent / "security/log-settings.json"
            decoy.parent.mkdir(parents=True)
            decoy.write_text('{"level":"CRITICAL","maxFileMiB":8}', encoding="utf-8")
            explicit = work / "author-settings.json"
            explicit.write_text('{"level":"DEBUG","maxFileMiB":3}', encoding="utf-8")
            code = (
                "import sys; from pathlib import Path; sys.path.insert(0,sys.argv[1]); "
                "from hub.log_utils import configure_service_logger, SafePersistentRotatingHandler; "
                "l=configure_service_logger('dockerctl',root=Path(sys.argv[2])); "
                "h=next(h for h in l.handlers if isinstance(h,SafePersistentRotatingHandler)); "
                "print(l.level,h.max_bytes)"
            )
            env = {**os.environ, "XMHUB_LOG_DIR": str(logs), "XMHUB_LOG_LEVEL": "",
                   "XMHUB_LOG_SETTINGS_FILE": ""}
            args = [sys.executable, "-B", "-c", code, str(extract_v / "runtime/_vendor"), str(simulated)]
            for config, expected in (("", "20 1048576"), (str(explicit), "10 3145728")):
                env["XMHUB_LOG_SETTINGS_FILE"] = config
                proc = subprocess.run(args, cwd=work, env=env, capture_output=True, text=True, check=True)
                self.assertEqual(proc.stdout.strip(), expected)

            # verify_release blocks missing security.py and plugin-hub/ coupling
            (adapters_v / "dockerctl" / "spec.json").write_text(json.dumps({**spec, "vendorModules": ["hub/services/dockerctl_service.py"]}), encoding="utf-8")
            inc_cat = work / "inc_cat"
            build_catalog(output_dir=inc_cat, signing_key=signing_key, adapters_root=adapters_v, plugin_ids=["dockerctl"])
            with self.assertRaisesRegex(VerificationError, "missing runtime/_vendor/hub/security.py"):
                verify_release_catalog(inc_cat, repo_root=None)

    def test_boot_unit_contracts_and_restore_write_ahead_recovery(self) -> None:
        hub_unit = (REPO_ROOT / "adapters/hub-store/xiaomi-plugin-hub.service").read_text(encoding="utf-8")
        restore_unit = (REPO_ROOT / "adapters/hub-restore/xiaomi-plugin-hub-restore.service").read_text(encoding="utf-8")
        self.assertIn("Environment=PUBLIC_KEY=/data/plugin/plugin-hub/trusted-repository-public.pem", hub_unit)
        for text in (hub_unit, restore_unit):
            self.assertIn("RequiresMountsFor=/data", text)
            self.assertNotIn("Group=www-data", text)
        self.assertIn("ConditionPathExists=/data/plugin/plugin-hub/current", restore_unit)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nas_root = root / "nas"
            catalog = root / "catalog"
            catalog.mkdir()
            (catalog / "catalog.json").write_text("{}", encoding="utf-8")
            (catalog / "repository-public.pem").write_text("dummy", encoding="utf-8")
            install("u10001", nas_root, catalog)

            target_svc = root / "demo.service"
            payload = b"[Unit]\nDescription=Demo\n"
            installer_mod._atomic_write_file_bytes(target_svc, payload, mode=0o644)
            self.assertEqual(target_svc.read_bytes(), payload)

            inst = HubInstaller(catalog_dir=catalog, public_key=catalog / "repository-public.pem", user_id="u10001", root=nas_root, execute_system=True)
            dm_base = nas_root / "data/plugin/xiaomi-device-manager"
            dm_base.mkdir(parents=True, exist_ok=True)
            state_file = inst.state_dir / "devicemanager.json"
            state_file.write_text(
                json.dumps({
                    "managed": True,
                    "userId": "u10001",
                    "manifest": {
                        "schemaVersion": 1, "id": "devicemanager", "name": "Device Manager", "version": "1.0.0",
                        "pluginId": 9001, "port": 18991, "service": "xiaomi-device-manager.service",
                        "nginx": "xiaomi-device-manager.conf", "healthPath": "/api/health", "firstPartySocketBridge": True,
                        "paths": {"releaseRoot": "/data/plugin/xiaomi-device-manager", "uiKey": "devicemanager", "iconName": "devicemanager.icon"},
                        "registry": {"info": {"name": "Device Manager", "version": "1.0.0"}},
                    },
                }),
                encoding="utf-8",
            )

            with (
                patch.object(installer_mod, "atomic_write_json", side_effect=OSError(28, "ENOSPC")),
                patch("hub.installer.subprocess.run", return_value=SimpleNamespace(returncode=0, stdout="", stderr="")) as mock_enospc,
            ):
                res_enospc = inst.restore_managed()
            self.assertFalse(res_enospc["ok"])
            self.assertFalse((dm_base / "gateway-proxy-token").exists())
            self.assertNotIn(
                ["systemctl", "restart", "xiaomi-device-manager.service"],
                [c.args[0] for c in mock_enospc.call_args_list],
            )

            with patch("hub.installer.subprocess.run", return_value=SimpleNamespace(returncode=1, stdout="", stderr="restart failed")):
                res_fail = inst.restore_managed()
            self.assertFalse(res_fail["ok"])
            self.assertTrue((dm_base / "gateway-proxy-token").is_file())

            with patch("hub.installer.subprocess.run", return_value=SimpleNamespace(returncode=0, stdout="", stderr="")) as mock_ok:
                res_ok = inst.restore_managed()
            self.assertTrue(res_ok["ok"])
            self.assertNotIn("pendingBridgeRestart", json.loads(state_file.read_text(encoding="utf-8")))
            self.assertIn(["systemctl", "--no-block", "restart", "xiaomi-device-manager.service"], [c.args[0] for c in mock_ok.call_args_list])

            (inst.state_dir / "bad.json").write_text("{corrupt", encoding="utf-8")
            with patch("hub.installer.subprocess.run", return_value=SimpleNamespace(returncode=0, stdout="", stderr="")):
                res_partial = inst.restore_managed()
            self.assertFalse(res_partial["ok"])
            self.assertEqual(res_partial["restored"], ["devicemanager"])

    def test_restore_managed_opt_in_docker0_nat_replay_rfc1918_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nas_root = root / "nas"
            catalog = root / "catalog"
            catalog.mkdir()
            (catalog / "catalog.json").write_text("{}", encoding="utf-8")
            (catalog / "repository-public.pem").write_text("dummy", encoding="utf-8")
            install("u10001", nas_root, catalog)
            inst = HubInstaller(catalog_dir=catalog, public_key=catalog / "repository-public.pem", user_id="u10001", root=nas_root, execute_system=True)

            nat_state = nas_root / "data/plugin/xiaomi-docker-bridge-nat.json"
            nat_state.write_text(json.dumps({"enabled": True, "docker0Cidr": "172.17.0.0/16"}), encoding="utf-8")
            def _nat_runner(cmd, **_kw):
                if cmd[:4] == ["/usr/sbin/iptables", "-t", "nat", "-C"]:
                    return SimpleNamespace(returncode=1, stdout="", stderr="")
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            with patch("hub.installer.subprocess.run", side_effect=_nat_runner) as mock_nat:
                self.assertTrue(inst.restore_managed()["ok"])
            nat_cmds = [c.args[0] for c in mock_nat.call_args_list]
            self.assertIn(["/usr/sbin/iptables", "-t", "nat", "-A", "POSTROUTING", "-s", "172.17.0.0/16", "!", "-o", "docker0", "-j", "MASQUERADE"], nat_cmds)
            with patch("hub.installer.subprocess.run", return_value=SimpleNamespace(returncode=1, stdout="", stderr="")):
                self.assertFalse(inst._replay_persisted_bridge_nat())

            nat_state.write_text(json.dumps({"enabled": True, "docker0Cidr": "8.8.8.0/24"}), encoding="utf-8")
            with patch("hub.installer.subprocess.run", return_value=SimpleNamespace(returncode=0, stdout="", stderr="")) as mock_pub:
                self.assertTrue(inst.restore_managed()["ok"])
            self.assertFalse(any("/usr/sbin/iptables" in c.args[0][0] for c in mock_pub.call_args_list))

    def test_reinstall_after_withdraw_rebuilds_native_projections(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nas_root = root / "nas"
            catalog = root / "catalog"
            (catalog / "icons").mkdir(parents=True)
            package = {"id": "devicemanager", "name": "Device Manager", "icon": "icons/devicemanager.png", "firstPartySocketBridge": True}
            (catalog / "catalog.json").write_text(json.dumps({"packages": [package]}), encoding="utf-8")
            (catalog / "repository-public.pem").write_text("dummy", encoding="utf-8")
            (catalog / "icons" / "devicemanager.png").write_bytes(b"\x89PNG\r\n\x1a\nICON")

            install("u10001", nas_root, catalog)
            hub_base = nas_root / "data/plugin/plugin-hub"
            native = json.loads((hub_base / "native-entry.json").read_text(encoding="utf-8"))
            self.assertEqual([(app["id"], app["plugin"]) for app in native["desktopLaunchers"]], [(11101, "xmhubdevicemanager")])
            self.assertEqual(json.loads((hub_base / "native-projections.json").read_text(encoding="utf-8")), {})
            inst = HubInstaller(
                catalog_dir=catalog,
                public_key=catalog / "repository-public.pem",
                user_id="u10001",
                root=nas_root,
                execute_system=False,
            )
            state_file = inst.state_dir / "devicemanager.json"
            state_file.write_text(
                json.dumps({
                    "managed": True,
                    "userId": "u10001",
                    "manifest": {
                        "schemaVersion": 1, "id": "devicemanager", "name": "Device Manager", "version": "1.0.0",
                        "pluginId": 9001, "port": 18991, "service": "xiaomi-device-manager.service",
                        "nginx": "xiaomi-device-manager.conf", "healthPath": "/api/health", "firstPartySocketBridge": True,
                        "paths": {"releaseRoot": "/data/plugin/xiaomi-device-manager", "uiKey": "devicemanager", "iconName": "devicemanager.icon"},
                        "registry": {"info": {"name": "Device Manager", "version": "1.0.0"}},
                    },
                }),
                encoding="utf-8",
            )
            inst.set_native_projection("devicemanager", enabled=True)
            proj_path = nas_root / "data/plugin/plugin-hub/native-projections.json"
            icon_path = nas_root / "data/plugin/www/icon/devicemanager.icon"
            self.assertIn("xmhubdevicemanager", json.loads(proj_path.read_text(encoding="utf-8")))
            self.assertTrue(icon_path.is_file())

            withdraw(nas_root)
            self.assertFalse(proj_path.exists())
            self.assertTrue(json.loads(state_file.read_text(encoding="utf-8"))["nativeProjected"])

            # After Hub withdraw removes native-access.json, boot restore must not write managed plugins back to .list.
            reg_path = nas_root / "data/plugin/u10001.list"
            reg_path.parent.mkdir(parents=True, exist_ok=True)
            official_entry = {"status": "running", "info": {"plugin": "baidupan", "id": 1, "port": "9000"}}
            reg_path.write_text(json.dumps({"baidupan": official_entry}), encoding="utf-8")
            self.assertFalse(inst.community_only)
            res_restore = inst.restore_managed()
            self.assertTrue(res_restore["ok"])
            self.assertIn("devicemanager", res_restore["restored"])
            self.assertEqual(set(json.loads(reg_path.read_text(encoding="utf-8"))), {"baidupan"})

            reg_path.write_text(
                json.dumps({
                    "baidupan": official_entry,
                    "devicemanager": {"status": "running", "info": {"plugin": "devicemanager", "id": 9001, "port": "18991"}},
                }),
                encoding="utf-8",
            )
            self.assertTrue(inst.restore_managed()["ok"])
            self.assertEqual(set(json.loads(reg_path.read_text(encoding="utf-8"))), {"baidupan"})

            icon_path.unlink()

            install("u10001", nas_root, catalog)
            rebuilt = json.loads(proj_path.read_text(encoding="utf-8"))
            self.assertIn("xmhubdevicemanager", rebuilt)
            self.assertEqual(rebuilt["xmhubdevicemanager"]["icon"], "/icon/devicemanager.icon?v=1.0.0")
            self.assertEqual(icon_path.read_bytes(), b"\x89PNG\r\n\x1a\nICON")

            orig_is_symlink = Path.is_symlink
            with patch.object(
                Path,
                "is_symlink",
                autospec=True,
                side_effect=lambda s: True if s == inst.state_dir else orig_is_symlink(s),
            ):
                with self.assertRaisesRegex(RuntimeError, "Refusing symlink Hub state directory"):
                    install("u10001", nas_root, catalog)

    def test_cli_rejects_non_withdraw_invocation_even_with_trust_anchor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nas_root = root / "nas"
            nas_root.mkdir()
            catalog = root / "catalog"
            catalog.mkdir()
            (catalog / "catalog.json").write_text("{}", encoding="utf-8")
            (catalog / "repository-public.pem").write_text("dummy", encoding="utf-8")

            svc_path = nas_root / "etc/systemd/system/xiaomi-plugin-hub.service"
            entry_path = nas_root / "data/plugin/plugin-hub/native-entry.json"
            cli_cases = [
                ["hub.native_entry", "--root", str(nas_root)],
                ["hub.native_entry", "--user-id", "u10001", "--catalog", str(catalog), "--root", str(nas_root)],
            ]

            for cli_argv in cli_cases:
                with self.assertRaises(SystemExit) as cm_missing:
                    with patch.object(sys, "argv", cli_argv), patch("sys.stderr", io.StringIO()):
                        native_entry_main()
                self.assertEqual(cm_missing.exception.code, 2)
                self.assertFalse(svc_path.exists())
                self.assertFalse(entry_path.exists())

            anchor = nas_root / "data/plugin/plugin-hub/trusted-repository-public.pem"
            anchor.parent.mkdir(parents=True, exist_ok=True)
            anchor.write_text("PINNED-PEM", encoding="utf-8")
            installed_catalog_json = nas_root / "data/plugin/plugin-hub/catalog/catalog.json"
            installed_catalog_json.parent.mkdir(parents=True, exist_ok=True)
            installed_catalog_json.write_text('{"installed": true}', encoding="utf-8")

            for cli_argv in cli_cases:
                with self.assertRaises(SystemExit) as cm_pinned:
                    with patch.object(sys, "argv", cli_argv), patch("sys.stderr", io.StringIO()):
                        native_entry_main()
                self.assertEqual(cm_pinned.exception.code, 2)
                self.assertFalse(svc_path.exists())
                self.assertFalse(entry_path.exists())
                self.assertEqual(installed_catalog_json.read_text(encoding="utf-8"), '{"installed": true}')

    def test_load_bridged_app_runtime_rejects_invalid_app_id(self) -> None:
        from hub.native_entry import _load_bridged_app_runtime, _resolve_plugin_proxy_token_file

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "data/plugin/plugin-hub/state"
            state_dir.mkdir(parents=True)
            for bad_id in ("../secret", "bad/id", "BAD_ID"):
                manifest, token, err = _load_bridged_app_runtime(bad_id, "u10001", state_dir, {})
                self.assertIsNone(manifest)
                self.assertIsNone(token)
                self.assertEqual(err, (404, [], b"Plugin is not installed"))
            self.assertIsNone(_resolve_plugin_proxy_token_file(state_dir, "/etc/passwd"))
            self.assertEqual(
                _resolve_plugin_proxy_token_file(state_dir, "/data/plugin/nvr"),
                Path(tmp) / "data" / "plugin" / "nvr" / "gateway-proxy-token",
            )

    def test_withdraw_preserves_pool_hotplug_when_plugins_remain_and_repair_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nas"
            catalog = Path(tmp) / "catalog"
            catalog.mkdir()
            (catalog / "catalog.json").write_text("{}", encoding="utf-8")
            (catalog / "repository-public.pem").write_text("PUB", encoding="utf-8")

            install("u10001", root, catalog)
            hotplug_path = root / "etc/syshotplug/pool/50.xiaomi-plugin-hub"
            self.assertTrue(hotplug_path.is_file())

            state_dir = root / "data/plugin/plugin-hub/state"
            state_dir.mkdir(parents=True, exist_ok=True)
            (state_dir / "demo.json").write_text('{"managed": true}', encoding="utf-8")

            withdraw(root)
            self.assertTrue(hotplug_path.is_file())
            self.assertTrue((root / "etc/cron.d/xiaomi-plugin-hub-restore").is_file())

            # Repair against an older runtime missing adapters/hub-restore/50.xiaomi-plugin-hub still restores it.
            old_runtime = root / "data/plugin/plugin-hub/current"
            (old_runtime / "adapters/hub-restore/50.xiaomi-plugin-hub").unlink()
            hotplug_path.unlink()
            install("u10001", root, catalog, source_root=old_runtime)
            self.assertTrue(hotplug_path.is_file())
            self.assertNotIn(b"\r\n", hotplug_path.read_bytes())

    def test_page_request_injects_favicon_fallback_and_sdk_serves_svg_mime(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            owner, pid, token = "u10001", "ext-note", "a" * 32
            state_dir = root / "data/plugin/plugin-hub/state"
            state_dir.mkdir(parents=True)
            ui_dir = root / "ui"
            ui_dir.mkdir()
            (ui_dir / "icon.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'></svg>", encoding="utf-8")
            (ui_dir / "icon.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            manifest = {"id": pid, "pluginId": 20489, "entry": {"type": "unix-http"}}
            (state_dir / f"{pid}.json").write_text(
                json.dumps({"managed": True, "userId": owner, "manifest": manifest}),
                encoding="utf-8",
            )
            plugin_root = root / "data/plugin" / pid
            plugin_root.mkdir(parents=True)
            (plugin_root / "gateway-proxy-token").write_text(token, encoding="utf-8")
            access = {"user_id": owner, "allowed_users": [owner]}

            with patch("hub.native_entry.UnixConnection") as conn:
                resp = conn.return_value.getresponse.return_value
                resp.status = 200
                resp.getheaders.return_value = [("Content-Type", "text/html; charset=utf-8")]
                resp.read.return_value = b"<!doctype html><html><head><title>Ext</title></head><body>ok</body></html>"

                st_native, _, body_native = page_request(
                    {"USER": owner, "REQUEST_URI": f"/plugin/10001/pluginhub/apps/{pid}/index.html", "REQUEST_METHOD": "GET"},
                    io.BytesIO(), access, state_dir=state_dir, nas_root=root, proxy_token="b" * 32,
                )
                self.assertEqual(st_native, 200)
                self.assertIn(
                    f'<link rel="icon" type="image/png" href="/plugin/10001/pluginhub/catalog/installed-icons/{pid}.png" />'.encode("utf-8"),
                    body_native,
                )

                st_lan, _, body_lan = page_request(
                    {"USER": owner, "REQUEST_URI": f"/plugin/10001/pluginhub/apps/{pid}/index.html", "REQUEST_METHOD": "GET"},
                    io.BytesIO(), access, state_dir=state_dir, nas_root=root, proxy_token="b" * 32, lan_market_prefix="",
                )
                self.assertEqual(st_lan, 200)
                self.assertIn(
                    f'<link rel="icon" type="image/png" href="/catalog/installed-icons/{pid}.png" />'.encode("utf-8"),
                    body_lan,
                )

                resp.read.return_value = b'<!doctype html><html><head><link rel="icon" type="image/svg+xml" href="./icon.svg" /></head><body>ok</body></html>'
                st_keep, _, body_keep = page_request(
                    {"USER": owner, "REQUEST_URI": f"/plugin/10001/pluginhub/apps/{pid}/index.html", "REQUEST_METHOD": "GET"},
                    io.BytesIO(), access, state_dir=state_dir, nas_root=root, proxy_token="b" * 32, lan_market_prefix="",
                )
                self.assertEqual(st_keep, 200)
                self.assertEqual(body_keep.count(b'rel="icon"'), 1)
                self.assertNotIn(b"/catalog/installed-icons/", body_keep)

                resp.read.return_value = b'<!doctype html><html><head><LINK REL="SHORTCUT ICON" href="./fav.ico"></head><body>ok</body></html>'
                st_shortcut, _, body_shortcut = page_request(
                    {"USER": owner, "REQUEST_URI": f"/plugin/10001/pluginhub/apps/{pid}/index.html", "REQUEST_METHOD": "GET"},
                    io.BytesIO(), access, state_dir=state_dir, nas_root=root, proxy_token="b" * 32, lan_market_prefix="",
                )
                self.assertEqual(st_shortcut, 200)
                self.assertNotIn(b"/catalog/installed-icons/", body_shortcut)

                resp.read.return_value = (
                    b'<!doctype html><html><head><link rel="apple-touch-icon" href="./touch.png">'
                    b'<!-- </header> --></head><body>ok</body></html>'
                )
                st_apple, _, body_apple = page_request(
                    {"USER": owner, "REQUEST_URI": f"/plugin/10001/pluginhub/apps/{pid}/index.html", "REQUEST_METHOD": "GET"},
                    io.BytesIO(), access, state_dir=state_dir, nas_root=root, proxy_token="b" * 32, lan_market_prefix="",
                )
                self.assertEqual(st_apple, 200)
                self.assertIn(
                    f'<link rel="icon" type="image/png" href="/catalog/installed-icons/{pid}.png" />\n</head>'.encode("utf-8"),
                    body_apple,
                )

                resp.read.return_value = b'<html><head><link rel="' + b' icon ' * 4000 + b'></head></html>'
                st_redos, _, body_redos = page_request(
                    {"USER": owner, "REQUEST_URI": f"/plugin/10001/pluginhub/apps/{pid}/index.html", "REQUEST_METHOD": "GET"},
                    io.BytesIO(), access, state_dir=state_dir, nas_root=root, proxy_token="b" * 32, lan_market_prefix="",
                )
                self.assertEqual(st_redos, 200)
                self.assertIn(
                    f'<link rel="icon" type="image/png" href="/catalog/installed-icons/{pid}.png" />\n</head>'.encode("utf-8"),
                    body_redos,
                )

            wsgi_app = plugin_application(pid, owner, token, ui_dir, None)
            captured_headers: list[tuple[str, str]] = []
            def start_resp(_status: str, hdrs: list[tuple[str, str]], _exc: object = None) -> None:
                captured_headers[:] = hdrs

            svg_env = {
                "PATH_INFO": f"/plugin/{owner}/{pid}/icon.svg",
                "REQUEST_METHOD": "GET",
                "HTTP_X_XIAOMI_AUTHENTICATED_USER": owner,
                "HTTP_X_XIAOMI_PROXY_TOKEN": token,
            }
            svg_wrap = wsgi_app(svg_env, start_resp)
            list(svg_wrap)
            svg_wrap.close()
            self.assertEqual(dict(captured_headers)["Content-Type"], "image/svg+xml")

            png_env = {**svg_env, "PATH_INFO": f"/plugin/{owner}/{pid}/icon.png"}
            png_wrap = wsgi_app(png_env, start_resp)
            list(png_wrap)
            png_wrap.close()
            self.assertEqual(dict(captured_headers)["Content-Type"], "image/png")


if __name__ == "__main__":
    unittest.main()

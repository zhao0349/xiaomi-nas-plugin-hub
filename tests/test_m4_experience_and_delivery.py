"""Offline verification for M4 unified navigation/categories/status, HubWebServer, and release verifier."""

from __future__ import annotations

import http.client
import json
import os
import re
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

from hub.installer import HubInstaller
from hub.manifest import compare_semver
from hub.server import HubRequestHandler, HubUnixWebServer, HubWebServer, prepare_unix_socket_path, resolve_socket_gid
from scripts.build_catalog import ALL_PLUGIN_IDS, build_catalog
from scripts.verify_release import VerificationError, verify_release_catalog
from tests.test_market_plugins import _create_fake_market_checkout
from tests.test_motrix_adapter import _create_fake_minas_checkout, _legacy_adapters


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, sock_path: Path, host: str = "localhost", timeout: float = 5.0) -> None:
        super().__init__(host, timeout=timeout)
        self._sock_path = sock_path

    def connect(self) -> None:
        af_unix = getattr(socket, "AF_UNIX")
        sock = socket.socket(af_unix, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(str(self._sock_path))
        self.sock = sock


class _UnixHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, sock_path: Path) -> None:
        super().__init__()
        self._sock_path = sock_path

    def http_open(self, req: urllib.request.Request) -> Any:
        return self.do_open(
            lambda host, timeout=5.0, **kwargs: _UnixHTTPConnection(
                self._sock_path, host=host, timeout=timeout
            ),
            req,
        )


class M4ExperienceAndDeliveryTest(unittest.TestCase):
    def test_rejected_post_reads_request_body_once_before_response(self) -> None:
        for reason, status in (("identity", 403), ("session", 401), ("csrf", 403)):
            with self.subTest(reason=reason):
                handler = object.__new__(HubRequestHandler)
                handler.path = "/plugin/u10001/pluginhub/api/install"
                handler.headers = {"Content-Length": "2"}
                handler.rfile = Mock()
                handler.rfile.read.return_value = b"{}"
                handler._has_conflicting_client_identity = Mock(return_value=reason == "identity")
                handler._verify_session = Mock(
                    return_value={"csrf": "expected"} if reason == "csrf" else None
                )
                handler._send_json = Mock(
                    side_effect=lambda *_: handler.rfile.read.assert_called_once_with(2)
                )

                handler.do_POST()

                handler.rfile.read.assert_called_once_with(2)
                self.assertEqual(handler._send_json.call_count, 1)
                self.assertEqual(handler._send_json.call_args.args[0], status)

    def test_catalog_status_unifies_categories_navigation_status_and_official_coexistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            minas = _create_fake_minas_checkout(work)
            market = _create_fake_market_checkout(work)
            catalog_dir = work / "catalog"
            key_file = work / "keys" / "signing.pem"
            build_catalog(
                minas_dir=minas,
                market_dir=market,
                output_dir=catalog_dir,
                signing_key=key_file,
                create_key=True,
                allow_unverified_source=True,
            )

            nas_root = work / "nas-root"
            reg_path = nas_root / "data/plugin/u10001.list"
            reg_path.parent.mkdir(parents=True, exist_ok=True)
            reg_path.write_text(
                json.dumps(
                    {
                        "baidupan": {
                            "status": "running",
                            "info": {"plugin": "baidupan", "name": "百度网盘", "id": 1, "port": "9000"},
                        },
                        "xunlei": {
                            "status": "running",
                            "info": {"plugin": "xunlei", "name": "迅雷下载", "id": 2, "port": "9001"},
                        },
                        "webdav": {
                            "status": "running",
                            "info": {
                                "plugin": "webdav",
                                "name": "WebDAV 文件桥",
                                "id": 11003,
                                "version": "0.1.9",
                                "port": "18120",
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )

            installer = HubInstaller(
                catalog_dir=catalog_dir,
                public_key=catalog_dir / "repository-public.pem",
                user_id="u10001",
                root=nas_root,
                execute_system=False,
            )
            installer.install("devicemanager")
            installer.install("dockerctl")
            installer.install("pcbackup")

            # Simulate an older managed version for dockerctl to test update_available status
            docker_state_path = installer.state_dir / "dockerctl.json"
            docker_state = json.loads(docker_state_path.read_text(encoding="utf-8"))
            docker_state["manifest"]["version"] = "0.9.0-hub.1"
            docker_state_path.write_text(json.dumps(docker_state), encoding="utf-8")

            # Simulate a newer installed version (2.0.0) than catalog (1.6.4-hub.1) to verify rollback_available
            pcbackup_state_path = installer.state_dir / "pcbackup.json"
            pcbackup_state = json.loads(pcbackup_state_path.read_text(encoding="utf-8"))
            pcbackup_state["manifest"]["version"] = "2.0.0"
            pcbackup_state_path.write_text(json.dumps(pcbackup_state), encoding="utf-8")

            # Verify SemVer pre-release ordering (dot-separated identifiers only, ASCII lexical for non-numeric)
            self.assertEqual(compare_semver("1.0.0", "2.0.0"), -1)
            self.assertEqual(compare_semver("2.0.0", "1.0.0"), 1)
            self.assertEqual(compare_semver("0.2.0-rc1", "0.2.0-rc5"), -1)
            self.assertEqual(compare_semver("0.2.0-rc5", "0.2.0"), -1)
            self.assertEqual(compare_semver("0.2.0", "0.2.0-rc5"), 1)
            self.assertEqual(compare_semver("1.0.0-rc10", "1.0.0-rc2"), -1)
            self.assertEqual(compare_semver("1.0.0-rc2", "1.0.0-rc10"), 1)
            self.assertNotEqual(compare_semver("1.0.0-rc1", "1.0.0-rc.1"), 0)
            self.assertEqual(compare_semver("1.0.0-rc1", "1.0.0-rc.1"), 1)
            self.assertEqual(compare_semver("1.0.0-rc.2", "1.0.0-rc.10"), -1)

            status = installer.catalog_status()
            self.assertEqual(
                [c["id"] for c in status["categories"]],
                ["monitoring", "container", "backup", "download", "files"],
            )
            official_ids = [app["id"] for app in status["officialApps"]]
            self.assertEqual(official_ids, ["baidupan", "xunlei"])

            by_id = {pkg["id"]: pkg for pkg in status["packages"]}
            self.assertEqual(set(by_id.keys()), set(ALL_PLUGIN_IDS))
            self.assertEqual(by_id["devicemanager"]["status"], "installed")
            self.assertEqual(by_id["devicemanager"]["entryUrl"], "/plugin/10001/devicemanager/")
            self.assertEqual(by_id["dockerctl"]["status"], "update_available")
            self.assertEqual(by_id["dockerctl"]["installedVersion"], "0.9.0-hub.1")
            self.assertEqual(by_id["pcbackup"]["status"], "rollback_available")
            self.assertEqual(by_id["pcbackup"]["statusLabel"], "可回退")
            self.assertEqual(by_id["pcbackup"]["installedVersion"], "2.0.0")
            self.assertEqual(by_id["webdav"]["status"], "external")
            self.assertEqual(by_id["motrix"]["status"], "not_installed")
            self.assertEqual(by_id["motrix"]["category"], "download")

            installer.registry.remove_plugin("devicemanager")
            refreshed = installer.catalog_status()
            removed = next(p for p in refreshed["packages"] if p["id"] == "devicemanager")
            self.assertEqual(removed["status"], "entry_missing")
            self.assertIsNone(removed["entryUrl"])
            self.assertTrue(removed["managed"])

    def test_hub_web_server_auth_csrf_install_uninstall_and_responsive_assets(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        hub_service = (repo_root / "adapters" / "hub-store" / "xiaomi-plugin-hub.service").read_text(
            encoding="utf-8"
        )
        hub_nginx = (repo_root / "adapters" / "hub-store" / "xiaomi-plugin-hub.conf").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("Group=www-data", hub_service)
        self.assertIn("RuntimeDirectoryMode=0750", hub_service)
        self.assertIn("UMask=0077", hub_service)
        self.assertIn("Environment=SOCKET_GROUP=www-data", hub_service)
        self.assertIn("--unix-socket /run/xiaomi-plugin-hub/http.sock --socket-group www-data", hub_service)
        self.assertIn(
            "proxy_pass http://unix:/run/xiaomi-plugin-hub/http.sock:/plugin/__NAS_USER_ID__/pluginhub/$1$is_args$args;",
            hub_nginx,
        )

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            minas = _create_fake_minas_checkout(work)
            catalog_dir = work / "catalog"
            key_file = work / "keys" / "signing.pem"
            build_catalog(
                minas_dir=minas,
                output_dir=catalog_dir,
                signing_key=key_file,
                create_key=True,
                allow_unverified_source=True,
                plugin_ids=["devicemanager"],
            )

            nas_root = work / "nas-root"
            reg_path = nas_root / "data/plugin/u10001.list"
            reg_path.parent.mkdir(parents=True, exist_ok=True)
            reg_path.write_text(
                json.dumps(
                    {
                        "baidupan": {"status": "running", "info": {"plugin": "baidupan", "id": 1, "port": "9000"}},
                    }
                ),
                encoding="utf-8",
            )

            installer = HubInstaller(
                catalog_dir=catalog_dir,
                public_key=catalog_dir / "repository-public.pem",
                user_id="u10001",
                root=nas_root,
                execute_system=False,
            )

            # 0. Verify raw TCP listener only serves anonymous /healthz and blocks unauthenticated or forged-header session requests
            tcp_health_srv = HubWebServer(
                ("127.0.0.1", 0),
                installer=installer,
                admin_secret="unit-test-secret-token-with-sufficient-length",
                dev=False,
            )
            tcp_port = tcp_health_srv.server_address[1]
            tcp_base = f"http://127.0.0.1:{tcp_port}"
            tcp_thread = threading.Thread(target=tcp_health_srv.serve_forever, daemon=True)
            tcp_thread.start()
            try:
                with urllib.request.urlopen(f"{tcp_base}/healthz", timeout=5) as resp_tcp_h:
                    self.assertEqual(resp_tcp_h.status, 200)
                for local_headers in (
                    {},
                    {"X-Real-IP": "127.0.0.1"},
                    {"X-Real-IP": "::1"},
                ):
                    with self.assertRaises(urllib.error.HTTPError) as ctx_tcp_401:
                        urllib.request.urlopen(
                            urllib.request.Request(f"{tcp_base}/api/catalog", headers=local_headers),
                            timeout=5,
                        )
                    self.assertEqual(ctx_tcp_401.exception.code, 401)
                    ctx_tcp_401.exception.close()
                    with urllib.request.urlopen(
                        urllib.request.Request(f"{tcp_base}/", headers=local_headers),
                        timeout=5,
                    ) as resp_shell:
                        self.assertEqual(resp_shell.status, 200)
                        self.assertIsNone(resp_shell.headers.get("Set-Cookie"))
                        shell_html = resp_shell.read().decode("utf-8")
                        self.assertIn('<meta name="csrf-token" content=""', shell_html)
                        self.assertIn('<meta name="session-token" content=""', shell_html)
                with self.assertRaises(urllib.error.HTTPError) as ctx_tcp_forged:
                    urllib.request.urlopen(
                        urllib.request.Request(
                            f"{tcp_base}/",
                            headers={
                                "X-Real-IP": "127.0.0.1",
                                "X-Xiaomi-Client-Verify": "SUCCESS",
                                "X-Xiaomi-Client-DN": "CN=nas.10001.client",
                            },
                        ),
                        timeout=5,
                    )
                self.assertEqual(ctx_tcp_forged.exception.code, 403)
                ctx_tcp_forged.exception.close()
            finally:
                tcp_health_srv.shutdown()
                tcp_health_srv.server_close()

            # Start production management entry (permission-isolated Unix socket where AF_UNIX is supported)
            if hasattr(socket, "AF_UNIX"):
                shared_run = work / "run"
                shared_run.mkdir(parents=True, exist_ok=True)
                os.chmod(shared_run, 0o755)
                sock_path = shared_run / "xiaomi-plugin-hub" / "http.sock"
                worker_gid = os.getegid()
                server: HubWebServer = HubUnixWebServer(
                    sock_path,
                    installer=installer,
                    admin_secret="unit-test-secret-token-with-sufficient-length",
                    dev=False,
                    socket_group=worker_gid,
                )
                self.assertEqual(stat.S_IMODE(shared_run.stat().st_mode), 0o755)
                self.assertEqual(stat.S_IMODE(sock_path.parent.stat().st_mode), 0o750)
                self.assertEqual(stat.S_IMODE(sock_path.stat().st_mode), 0o660)
                self.assertEqual(sock_path.stat().st_gid, worker_gid)
                base_url = "http://localhost"
                opener = urllib.request.build_opener(_UnixHTTPHandler(sock_path))
                open_url = opener.open
            else:
                server = HubWebServer(
                    ("127.0.0.1", 0),
                    installer=installer,
                    admin_secret="unit-test-secret-token-with-sufficient-length",
                    dev=False,
                    trusted_proxy=True,
                )
                port = server.server_address[1]
                base_url = f"http://127.0.0.1:{port}"
                open_url = urllib.request.urlopen

            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                # 1. Health endpoint works without session on production entry
                with open_url(f"{base_url}/healthz", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    health = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(health["ok"])

                # 2. Protected API endpoints reject requests without certificate/session identity (even with loopback X-Real-IP) with 401, while index HTML shell issues no session
                for unauth_url, unauth_headers in (
                    (f"{base_url}/api/catalog", {}),
                    (f"{base_url}/api/catalog", {"X-Real-IP": "127.0.0.1"}),
                    (f"{base_url}/api/status", {"X-Real-IP": "127.0.0.1"}),
                    (f"{base_url}/plugin/u10001/pluginhub/api/catalog", {"X-Real-IP": "192.168.31.88"}),
                ):
                    with self.assertRaises(urllib.error.HTTPError) as ctx401:
                        open_url(
                            urllib.request.Request(unauth_url, headers=unauth_headers),
                            timeout=5,
                        )
                    self.assertEqual(ctx401.exception.code, 401)
                    ctx401.exception.close()

                for shell_url, shell_headers in (
                    (f"{base_url}/", {}),
                    (f"{base_url}/", {"X-Real-IP": "127.0.0.1"}),
                    (f"{base_url}/plugin/u10001/pluginhub/index.html", {"X-Real-IP": "127.0.0.1"}),
                    (f"{base_url}/plugin/u10001/pluginhub/index.html", {"X-Real-IP": "192.168.31.88"}),
                ):
                    with open_url(
                        urllib.request.Request(shell_url, headers=shell_headers),
                        timeout=5,
                    ) as resp_unauth_idx:
                        self.assertEqual(resp_unauth_idx.status, 200)
                        self.assertIsNone(resp_unauth_idx.headers.get("Set-Cookie"))
                        unauth_html = resp_unauth_idx.read().decode("utf-8")
                        self.assertIn('<meta name="csrf-token" content=""', unauth_html)
                        self.assertIn('<meta name="session-token" content=""', unauth_html)

                # 2b. Reject valid client cert belonging to another user, missing DN, non-admin role, or other user URL prefix
                for bad_url, bad_headers in (
                    (
                        f"{base_url}/",
                        {
                            "X-Real-IP": "192.168.31.99",
                            "X-Xiaomi-Client-Verify": "SUCCESS",
                            "X-Xiaomi-Client-DN": "CN=another-user",
                        },
                    ),
                    (
                        f"{base_url}/",
                        {
                            "X-Real-IP": "192.168.31.99",
                            "X-Xiaomi-Client-Verify": "SUCCESS",
                            "X-Xiaomi-Client-DN": "CN=nas.10002.phone",
                        },
                    ),
                    (
                        f"{base_url}/",
                        {
                            "X-Real-IP": "192.168.31.99",
                            "X-Xiaomi-Client-Verify": "SUCCESS",
                        },
                    ),
                    (
                        f"{base_url}/",
                        {
                            "X-Real-IP": "192.168.31.99",
                            "X-Xiaomi-Client-Verify": "SUCCESS",
                            "X-Xiaomi-Client-DN": "CN=nas.10001.client,OU=guest",
                        },
                    ),
                    (
                        f"{base_url}/plugin/u10002/pluginhub/index.html",
                        {
                            "X-Real-IP": "192.168.31.99",
                            "X-Xiaomi-Client-Verify": "SUCCESS",
                            "X-Xiaomi-Client-DN": "CN=nas.10001.client",
                        },
                    ),
                ):
                    with self.assertRaises(urllib.error.HTTPError) as ctx_forbid:
                        open_url(
                            urllib.request.Request(bad_url, headers=bad_headers),
                            timeout=5,
                        )
                    self.assertEqual(ctx_forbid.exception.code, 403)
                    ctx_forbid.exception.close()

                # 3. Index page issues session & CSRF token for verified admin user and serves responsive CSS
                req_index = urllib.request.Request(
                    f"{base_url}/plugin/u10001/pluginhub/index.html",
                    headers={
                        "X-Real-IP": "192.168.31.88",
                        "X-Xiaomi-Client-Verify": "SUCCESS",
                        "X-Xiaomi-Client-DN": "CN=nas.10001.client",
                    },
                )
                with open_url(req_index, timeout=5) as resp_idx:
                    html = resp_idx.read().decode("utf-8")
                csrf_match = re.search(r'<meta name="csrf-token" content="([^"]+)"', html)
                sess_match = re.search(r'<meta name="session-token" content="([^"]+)"', html)
                self.assertIsNotNone(csrf_match)
                self.assertIsNotNone(sess_match)
                csrf_token = csrf_match.group(1)  # type: ignore[union-attr]
                session_token = sess_match.group(1)  # type: ignore[union-attr]

                # 3a. Non-trailing-slash entry redirects with 302 preserving query string
                class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
                    def redirect_request(self, req, fp, code, msg, headers, newurl):
                        return None

                if hasattr(socket, "AF_UNIX"):
                    no_redirect_opener = urllib.request.build_opener(_UnixHTTPHandler(sock_path), NoRedirectHandler)
                else:
                    no_redirect_opener = urllib.request.build_opener(NoRedirectHandler)
                req_no_slash = urllib.request.Request(
                    f"{base_url}/plugin/u10001/pluginhub?channel=stable",
                    headers={
                        "X-Real-IP": "192.168.31.88",
                        "X-Xiaomi-Client-Verify": "SUCCESS",
                        "X-Xiaomi-Client-DN": "CN=nas.10001.client",
                    },
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx302:
                    no_redirect_opener.open(req_no_slash, timeout=5)
                self.assertEqual(ctx302.exception.code, 302)
                self.assertEqual(
                    ctx302.exception.headers.get("Location"),
                    "/plugin/u10001/pluginhub/?channel=stable",
                )
                ctx302.exception.close()

                with open_url(f"{base_url}/plugin/u10001/pluginhub/styles.css", timeout=5) as resp_css:
                    css_text = resp_css.read().decode("utf-8")
                    self.assertIn("@media (max-width: 640px)", css_text)
                    self.assertEqual(resp_css.headers.get("Cache-Control"), "no-store")

                for asset_rel, expected_snippet in (
                    ("theme-init.js", "data-theme"),
                    ("navigation.js", "basePrefix"),
                    ("assets/hub-store.js", "openManagedPlugin"),
                ):
                    with open_url(f"{base_url}/plugin/u10001/pluginhub/{asset_rel}", timeout=5) as resp_asset:
                        self.assertEqual(resp_asset.status, 200)
                        self.assertEqual(resp_asset.headers.get("Cache-Control"), "no-store")
                        self.assertIn("script-src 'self'", resp_asset.headers.get("Content-Security-Policy", ""))
                        self.assertIn(expected_snippet, resp_asset.read().decode("utf-8"))

                # 4. POST /api/install without CSRF token is rejected with 403
                bad_post = urllib.request.Request(
                    f"{base_url}/api/install",
                    data=json.dumps({"id": "devicemanager"}).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "X-Hub-Session": session_token,
                    },
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx403:
                    open_url(bad_post, timeout=5)
                self.assertEqual(ctx403.exception.code, 403)
                ctx403.exception.close()

                # 5. POST /api/install with valid session + CSRF installs devicemanager
                good_post = urllib.request.Request(
                    f"{base_url}/api/install",
                    data=json.dumps({"id": "devicemanager"}).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "X-Hub-Session": session_token,
                        "X-CSRF-Token": csrf_token,
                    },
                    method="POST",
                )
                with open_url(good_post, timeout=5) as resp_inst:
                    inst_body = json.loads(resp_inst.read().decode("utf-8"))
                    self.assertTrue(inst_body["ok"])

                # 6. GET /api/catalog reflects installed state
                req_cat = urllib.request.Request(
                    f"{base_url}/api/catalog",
                    headers={"X-Hub-Session": session_token},
                )
                with open_url(req_cat, timeout=5) as resp_cat:
                    cat_body = json.loads(resp_cat.read().decode("utf-8"))
                    self.assertEqual(cat_body["catalog"]["packages"][0]["status"], "installed")

                self._send_and_verify_uninstall(open_url, base_url, session_token, csrf_token)
            finally:
                server.shutdown()
                server.server_close()

    def _send_and_verify_uninstall(
        self,
        open_url: Any,
        base_url: str,
        session_token: str,
        csrf_token: str,
    ) -> None:
        uninst_post = urllib.request.Request(
            f"{base_url}/api/uninstall",
            data=json.dumps({"id": "devicemanager"}).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "X-Hub-Session": session_token,
                "X-CSRF-Token": csrf_token,
            },
            method="POST",
        )
        with open_url(uninst_post, timeout=5) as resp_uninst:
            uninst_body = json.loads(resp_uninst.read().decode("utf-8"))
            self.assertTrue(uninst_body["ok"])

    def test_unix_socket_preserves_shared_dirs_rejects_regular_files_and_grants_proxy_group_access(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            os.chmod(work, 0o755)
            shared_run = work / "run"
            shared_run.mkdir(parents=True, exist_ok=True)
            os.chmod(shared_run, 0o755)

            # 1. Existing shared parent directory permissions are never modified
            real_chmod = os.chmod
            chmod_targets: list[Path] = []

            def _record_chmod(target: Any, mode: int, *args: Any, **kwargs: Any) -> None:
                chmod_targets.append(Path(target))
                real_chmod(target, mode, *args, **kwargs)

            with patch("hub.server.os.chmod", side_effect=_record_chmod):
                prepare_unix_socket_path(shared_run / "plugin.sock")
            self.assertNotIn(shared_run, chmod_targets)
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(shared_run.stat().st_mode), 0o755)

            # Only newly created subdirectories receive 0750; existing ancestors stay untouched
            chmod_targets.clear()
            nested_sock = shared_run / "new-hub-dir" / "http.sock"
            with patch("hub.server.os.chmod", side_effect=_record_chmod):
                prepare_unix_socket_path(nested_sock)
            self.assertNotIn(shared_run, chmod_targets)
            self.assertIn(nested_sock.parent, chmod_targets)
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(shared_run.stat().st_mode), 0o755)
                self.assertEqual(stat.S_IMODE(nested_sock.parent.stat().st_mode), 0o750)

            # 2. Regular files and directories at socket_path raise FileExistsError and are preserved
            regular_file = shared_run / "important.conf"
            regular_file.write_text("do-not-delete\n", encoding="utf-8")
            with self.assertRaises(FileExistsError):
                prepare_unix_socket_path(regular_file)
            self.assertTrue(regular_file.is_file())
            self.assertEqual(regular_file.read_text(encoding="utf-8"), "do-not-delete\n")

            existing_dir = shared_run / "sub-dir"
            existing_dir.mkdir()
            with self.assertRaises(FileExistsError):
                prepare_unix_socket_path(existing_dir)
            self.assertTrue(existing_dir.is_dir())

            if hasattr(socket, "AF_UNIX"):
                minas = _create_fake_minas_checkout(work)
                catalog_dir = work / "catalog"
                key_file = work / "keys" / "signing.pem"
                build_catalog(
                    minas_dir=minas,
                    adapters_root=_legacy_adapters(work),
                    output_dir=catalog_dir,
                    signing_key=key_file,
                    create_key=True,
                    allow_unverified_source=True,
                    plugin_ids=["devicemanager", "motrix"],
                )
                nas_root = work / "nas-root"
                installer = HubInstaller(
                    catalog_dir=catalog_dir,
                    public_key=catalog_dir / "repository-public.pem",
                    user_id="u10001",
                    root=nas_root,
                    execute_system=False,
                )

                # Confirm HubUnixWebServer also preserves regular_file on init failure (server_close does not unlink it)
                with self.assertRaises(FileExistsError):
                    HubUnixWebServer(
                        regular_file,
                        installer=installer,
                        admin_secret="unit-test-secret-token-with-sufficient-length",
                    )
                self.assertTrue(regular_file.is_file())
                self.assertEqual(regular_file.read_text(encoding="utf-8"), "do-not-delete\n")

                # Stale S_ISSOCK socket is cleaned up and rebound cleanly
                stale_sock_path = shared_run / "new-hub-dir" / "stale.sock"
                stale_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    stale_sock.bind(str(stale_sock_path))
                finally:
                    stale_sock.close()
                self.assertTrue(stat.S_ISSOCK(os.lstat(stale_sock_path).st_mode))

                import grp

                target_group = "www-data" if os.geteuid() == 0 else grp.getgrgid(os.getegid()).gr_name
                expected_gid = resolve_socket_gid(target_group)
                proxy_sock_path = shared_run / "hub-proxy" / "http.sock"
                prepare_unix_socket_path(stale_sock_path, socket_group=target_group)
                self.assertFalse(stale_sock_path.exists())

                srv = HubUnixWebServer(
                    proxy_sock_path,
                    installer=installer,
                    admin_secret="unit-test-secret-token-with-sufficient-length",
                    dev=False,
                    socket_group=target_group,
                )
                thread = threading.Thread(target=srv.serve_forever, daemon=True)
                thread.start()
                try:
                    self.assertEqual(stat.S_IMODE(shared_run.stat().st_mode), 0o755)
                    self.assertEqual(stat.S_IMODE(proxy_sock_path.parent.stat().st_mode), 0o750)
                    self.assertEqual(stat.S_IMODE(proxy_sock_path.stat().st_mode), 0o660)
                    self.assertEqual(proxy_sock_path.parent.stat().st_gid, expected_gid)
                    self.assertEqual(proxy_sock_path.stat().st_gid, expected_gid)

                    # Offline verification using the target proxy worker identity (www-data when root):
                    # 1. Proxy worker can connect to the Unix socket and install a plugin via Web API
                    # 2. Installed systemd unit and managed state cannot be modified by the proxy group
                    probe_code = (
                        "import http.client, json, re, socket, sys\n"
                        "def req(sock_path, method, path, headers=None, body=None):\n"
                        "    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)\n"
                        "    s.settimeout(5)\n"
                        "    s.connect(sock_path)\n"
                        "    c = http.client.HTTPConnection('localhost', timeout=5)\n"
                        "    c.sock = s\n"
                        "    c.request(method, path, body=body, headers=headers or {})\n"
                        "    r = c.getresponse()\n"
                        "    data = r.read().decode('utf-8')\n"
                        "    c.close()\n"
                        "    return r.status, data\n"
                        "status, html = req(sys.argv[1], 'GET', '/plugin/u10001/pluginhub/index.html', {\n"
                        "    'X-Xiaomi-Client-Verify': 'SUCCESS',\n"
                        "    'X-Xiaomi-Client-DN': 'CN=nas.10001.client'\n"
                        "})\n"
                        "assert status == 200, status\n"
                        "sess = re.search(r'<meta name=\"session-token\" content=\"([^\"]+)\"', html).group(1)\n"
                        "csrf = re.search(r'<meta name=\"csrf-token\" content=\"([^\"]+)\"', html).group(1)\n"
                        "istatus, ibody = req(sys.argv[1], 'POST', '/plugin/u10001/pluginhub/api/install', {\n"
                        "    'Content-Type': 'application/json',\n"
                        "    'X-Hub-Session': sess,\n"
                        "    'X-CSRF-Token': csrf\n"
                        "}, json.dumps({'id': sys.argv[2]}).encode('utf-8'))\n"
                        "assert istatus == 200 and json.loads(ibody)['ok'], ibody\n"
                        "print(istatus)\n"
                    )
                    run_kwargs: dict[str, Any] = {}
                    if os.geteuid() == 0:
                        run_kwargs = {
                            "user": "www-data",
                            "group": "www-data",
                            "extra_groups": [],
                        }
                    for pkg_to_install in ("devicemanager", "motrix"):
                        worker_proc = subprocess.run(
                            [sys.executable, "-c", probe_code, str(proxy_sock_path), pkg_to_install],
                            capture_output=True,
                            text=True,
                            check=True,
                            **run_kwargs,
                        )
                        self.assertEqual(worker_proc.stdout.strip(), "200")

                    installed_unit = nas_root / "etc/systemd/system/xiaomi-device-manager.service"
                    motrix_unit = nas_root / "etc/systemd/system/motrix-web-proxy.service"
                    installed_state = nas_root / "data/plugin/plugin-hub/state/devicemanager.json"
                    ws_ticket_file = nas_root / "data/backup/plugins/motrix/ws-ticket"
                    operator_token_file = nas_root / "data/motrix-server/data/operator-token"
                    motrix_nginx = nas_root / "etc/nginx/conf.d/luci/xiaomi-motrix.conf"
                    motrix_launcher = nas_root / "data/plugin/motrix/current/launch_web_proxy.py"

                    self.assertEqual(stat.S_IMODE(installed_unit.stat().st_mode), 0o644)
                    self.assertEqual(stat.S_IMODE(motrix_unit.stat().st_mode), 0o644)
                    self.assertEqual(stat.S_IMODE(installed_state.parent.stat().st_mode), 0o700)
                    self.assertEqual(stat.S_IMODE(installed_state.stat().st_mode), 0o600)
                    self.assertEqual(stat.S_IMODE(ws_ticket_file.parent.stat().st_mode), 0o750)
                    self.assertEqual(stat.S_IMODE(ws_ticket_file.stat().st_mode), 0o640)
                    self.assertEqual(stat.S_IMODE(motrix_nginx.stat().st_mode), 0o600)

                    ws_ticket = ws_ticket_file.read_text(encoding="ascii").strip()
                    operator_token = operator_token_file.read_text(encoding="utf-8").strip()
                    motrix_unit_text = motrix_unit.read_text(encoding="utf-8")
                    self.assertNotIn(ws_ticket, motrix_unit_text)
                    self.assertNotIn(operator_token, motrix_unit_text)
                    self.assertIn("--ticket-file /data/backup/plugins/motrix/ws-ticket", motrix_unit_text)

                    launcher_env = dict(os.environ, HUB_TEST_DUMP_PROXY_ARGV="1")
                    launcher_kwargs: dict[str, Any] = {}
                    if os.geteuid() == 0:
                        launcher_kwargs = {"user": 10001, "group": 10001, "extra_groups": []}
                    launcher_proc = subprocess.run(
                        [
                            sys.executable,
                            str(motrix_launcher),
                            "--unix-socket",
                            "/run/motrix-web-proxy/proxy.sock",
                            "--prefix-base",
                            "/plugin/10001/motrix/api",
                            "--ticket-file",
                            str(ws_ticket_file),
                            "--public-origin",
                            "http://127.0.0.1:8080",
                        ],
                        capture_output=True,
                        text=True,
                        check=True,
                        env=launcher_env,
                        **launcher_kwargs,
                    )
                    self.assertEqual(
                        json.loads(launcher_proc.stdout.strip()),
                        [
                            "--unix-socket",
                            "/run/motrix-web-proxy/proxy.sock",
                            "--prefix",
                            f"/plugin/10001/motrix/api/{ws_ticket}",
                            "--public-origin",
                            "http://127.0.0.1:8080",
                        ],
                    )

                    if os.geteuid() == 0:
                        import pwd

                        self.assertEqual(installed_unit.stat().st_gid, 0)
                        self.assertEqual(motrix_unit.stat().st_gid, 0)
                        self.assertEqual(installed_state.parent.stat().st_gid, 0)
                        self.assertEqual(installed_state.stat().st_gid, 0)
                        self.assertEqual(ws_ticket_file.parent.stat().st_uid, 0)
                        self.assertEqual(ws_ticket_file.parent.stat().st_gid, 10001)
                        self.assertEqual(ws_ticket_file.stat().st_uid, 0)
                        self.assertEqual(ws_ticket_file.stat().st_gid, 10001)

                        # Verify Motrix service identity (10001:10001) can read ws-ticket but CANNOT modify, unlink, or replace it
                        svc_read = subprocess.run(
                            [
                                sys.executable,
                                "-c",
                                "import pathlib, sys; print(pathlib.Path(sys.argv[1]).read_text().strip())",
                                str(ws_ticket_file),
                            ],
                            capture_output=True,
                            text=True,
                            check=True,
                            user=10001,
                            group=10001,
                            extra_groups=[],
                        )
                        self.assertEqual(svc_read.stdout.strip(), ws_ticket)

                        for tamper_code in (
                            "import pathlib, sys; pathlib.Path(sys.argv[1]).write_text('tamper')",
                            "import pathlib, sys; pathlib.Path(sys.argv[1]).unlink()",
                            "import pathlib, sys; (pathlib.Path(sys.argv[1]).parent / 'injected').write_text('x')",
                            "import os, pathlib, sys; os.symlink('/etc/passwd', pathlib.Path(sys.argv[1]).parent / 'evil.lnk')",
                        ):
                            svc_tamper = subprocess.run(
                                [sys.executable, "-c", tamper_code, str(ws_ticket_file)],
                                capture_output=True,
                                text=True,
                                check=False,
                                user=10001,
                                group=10001,
                                extra_groups=[],
                            )
                            self.assertNotEqual(svc_tamper.returncode, 0)
                            self.assertIn("PermissionError", svc_tamper.stderr)

                        # Verify www-data cannot read secret ticket/nginx files
                        for secret_path in (ws_ticket_file, motrix_nginx):
                            read_attempt = subprocess.run(
                                [
                                    sys.executable,
                                    "-c",
                                    "import pathlib, sys; pathlib.Path(sys.argv[1]).read_text()",
                                    str(secret_path),
                                ],
                                capture_output=True,
                                text=True,
                                check=False,
                                user="www-data",
                                group="www-data",
                                extra_groups=[],
                            )
                            self.assertNotEqual(read_attempt.returncode, 0)
                            self.assertIn("PermissionError", read_attempt.stderr)

                        # Verify www-data proxy group cannot modify or replace the installed systemd units or managed state
                        for protected_path in (
                            installed_unit,
                            motrix_unit,
                            installed_state,
                            installed_state.parent / "injected.json",
                        ):
                            write_attempt = subprocess.run(
                                [
                                    sys.executable,
                                    "-c",
                                    "import pathlib, sys; pathlib.Path(sys.argv[1]).write_text('tamper')",
                                    str(protected_path),
                                ],
                                capture_output=True,
                                text=True,
                                check=False,
                                user="www-data",
                                group="www-data",
                                extra_groups=[],
                            )
                            self.assertNotEqual(write_attempt.returncode, 0)
                            self.assertIn("PermissionError", write_attempt.stderr)

                        nobody_pw = pwd.getpwnam("nobody")
                        unpriv_proc = subprocess.run(
                            [sys.executable, "-c", probe_code, str(proxy_sock_path), "devicemanager"],
                            capture_output=True,
                            text=True,
                            check=False,
                            user=nobody_pw.pw_uid,
                            group=nobody_pw.pw_gid,
                            extra_groups=[],
                        )
                        self.assertNotEqual(unpriv_proc.returncode, 0)
                        self.assertIn("PermissionError", unpriv_proc.stderr)
                finally:
                    srv.shutdown()
                    srv.server_close()

    def test_verify_release_validates_checksums_signatures_and_blocks_tampering_or_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            minas = _create_fake_minas_checkout(work)
            market = _create_fake_market_checkout(work)
            catalog_dir = work / "catalog"
            key_file = work / "keys" / "signing.pem"
            build_catalog(
                minas_dir=minas,
                market_dir=market,
                output_dir=catalog_dir,
                signing_key=key_file,
                create_key=True,
                allow_unverified_source=True,
            )

            report = verify_release_catalog(catalog_dir=catalog_dir, repo_root=None)
            self.assertTrue(report["ok"])
            self.assertEqual(report["packageCount"], 8)
            self.assertTrue((catalog_dir / "verification.json").is_file())

            # Tamper with an icon file and confirm verify_release_catalog rejects it
            icon_file = catalog_dir / "icons" / "devicemanager.png"
            orig_bytes = icon_file.read_bytes()
            icon_file.write_bytes(orig_bytes + b"tampered")
            with self.assertRaises(VerificationError) as ctx_tamper:
                verify_release_catalog(catalog_dir=catalog_dir, repo_root=None)
            self.assertIn("Checksum mismatch", str(ctx_tamper.exception))
            icon_file.write_bytes(orig_bytes)

            # Inject a private key marker into a scanned repo directory and confirm rejection
            fake_repo = work / "fake-repo"
            fake_repo.mkdir(parents=True, exist_ok=True)
            (fake_repo / "leaked.txt").write_bytes(
                b"-----BEGIN " + b"EC PRIVATE KEY-----\nsecret\n"
            )
            with self.assertRaises(VerificationError) as ctx_secret:
                verify_release_catalog(catalog_dir=catalog_dir, repo_root=fake_repo)
            self.assertIn("private_key", str(ctx_secret.exception))



    def test_direct_lan_admin_auth_login_and_logout_with_whitelist_and_csrf(self) -> None:
        import http.cookiejar

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            minas = _create_fake_minas_checkout(work)
            catalog_dir = work / "catalog"
            key_file = work / "keys" / "signing.pem"
            build_catalog(
                minas_dir=minas,
                output_dir=catalog_dir,
                signing_key=key_file,
                create_key=True,
                allow_unverified_source=True,
                plugin_ids=["devicemanager"],
            )
            nas_root = work / "nas-root"
            (nas_root / "data" / "plugin").mkdir(parents=True, exist_ok=True)
            installer = HubInstaller(
                catalog_dir=catalog_dir,
                public_key=catalog_dir / "repository-public.pem",
                user_id="u10001",
                root=nas_root,
                execute_system=False,
            )
            # Default production TCP configuration (dev=False, no trusted_proxy override)
            server = HubWebServer(
                ("127.0.0.1", 0),
                installer=installer,
                dev=False,
                admin_users={"u10001"},
                admin_secret="lan-secret-token-999",
            )
            self.assertFalse(server.trusted_proxy)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{port}"
            cookie_jar = http.cookiejar.CookieJar()
            opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cookie_jar))
            try:
                # 1. First open unauthenticated index page -> loads 200 HTML shell with empty tokens so React login form renders
                with opener.open(f"{base_url}/plugin/u10001/pluginhub", timeout=5) as resp_shell:
                    self.assertEqual(resp_shell.status, 200)
                    shell_html = resp_shell.read().decode("utf-8")
                    self.assertIn('<meta name="csrf-token" content=""', shell_html)
                    self.assertIn('<meta name="session-token" content=""', shell_html)

                # Unauthenticated /api/catalog returns 401 to trigger login view
                with self.assertRaises(urllib.error.HTTPError) as ctx401:
                    opener.open(f"{base_url}/plugin/u10001/pluginhub/api/catalog", timeout=5)
                self.assertEqual(ctx401.exception.code, 401)
                ctx401.exception.close()

                # 2. Non-whitelisted account is rejected with 403
                req_bad_user = urllib.request.Request(
                    f"{base_url}/plugin/u10001/pluginhub/api/auth/login",
                    data=json.dumps({"userId": "u10002", "token": "lan-secret-token-999"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx403:
                    opener.open(req_bad_user, timeout=5)
                self.assertEqual(ctx403.exception.code, 403)
                ctx403.exception.close()

                # 3. Wrong secret is rejected with 401
                req_bad_token = urllib.request.Request(
                    f"{base_url}/plugin/u10001/pluginhub/api/auth/login",
                    data=json.dumps({"userId": "u10001", "token": "wrong-token"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_bad_tok:
                    opener.open(req_bad_token, timeout=5)
                self.assertEqual(ctx_bad_tok.exception.code, 401)
                ctx_bad_tok.exception.close()

                # 4. Valid whitelisted user + admin_secret succeeds and issues session + CSRF
                req_login = urllib.request.Request(
                    f"{base_url}/plugin/u10001/pluginhub/api/auth/login",
                    data=json.dumps({"userId": "u10001", "token": "lan-secret-token-999"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with opener.open(req_login, timeout=5) as resp_login:
                    self.assertEqual(resp_login.status, 200)
                    self.assertIn("; Secure", resp_login.headers.get("Set-Cookie", ""))
                    login_data = json.loads(resp_login.read().decode("utf-8"))
                    self.assertTrue(login_data["ok"])
                    csrf_token = login_data["csrfToken"]
                    session_token = login_data["sessionToken"]

                # 5. Subsequent index.html and /api/catalog succeed on default production TCP using issued session
                req_idx = urllib.request.Request(
                    f"{base_url}/plugin/u10001/pluginhub/index.html",
                    headers={"X-Hub-Session": session_token},
                )
                with opener.open(req_idx, timeout=5) as resp_idx:
                    self.assertEqual(resp_idx.status, 200)
                    authed_html = resp_idx.read().decode("utf-8")
                    self.assertIn(f'<meta name="csrf-token" content="{csrf_token}"', authed_html)
                    self.assertIn(f'<meta name="session-token" content="{session_token}"', authed_html)

                req_cat = urllib.request.Request(
                    f"{base_url}/plugin/u10001/pluginhub/api/catalog",
                    headers={"X-Hub-Session": session_token},
                )
                with opener.open(req_cat, timeout=5) as resp_cat:
                    self.assertEqual(resp_cat.status, 200)
                    cat_payload = json.loads(resp_cat.read().decode("utf-8"))
                    self.assertEqual(cat_payload["catalog"]["packages"][0]["status"], "not_installed")

                # 6. Execute CSRF-protected install and uninstall mutations on default production TCP
                req_install = urllib.request.Request(
                    f"{base_url}/plugin/u10001/pluginhub/api/install",
                    data=json.dumps({"id": "devicemanager"}).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "X-Hub-Session": session_token,
                        "X-CSRF-Token": csrf_token,
                    },
                    method="POST",
                )
                with opener.open(req_install, timeout=5) as resp_inst:
                    self.assertEqual(resp_inst.status, 200)
                    self.assertTrue(json.loads(resp_inst.read().decode("utf-8"))["ok"])

                self._send_and_verify_uninstall(
                    opener.open,
                    f"{base_url}/plugin/u10001/pluginhub",
                    session_token,
                    csrf_token,
                )

                # 7. Logout without CSRF is rejected with 403, logout with CSRF succeeds and invalidates session
                req_logout_no_csrf = urllib.request.Request(
                    f"{base_url}/plugin/u10001/pluginhub/api/auth/logout",
                    data=b"{}",
                    headers={"Content-Type": "application/json", "X-Hub-Session": session_token},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_logout_403:
                    opener.open(req_logout_no_csrf, timeout=5)
                self.assertEqual(ctx_logout_403.exception.code, 403)
                ctx_logout_403.exception.close()

                expired_revoked = "1.u10001.deadbeef.expiredsig"
                server.revocation_store.revoke(expired_revoked, 1)
                req_logout = urllib.request.Request(
                    f"{base_url}/plugin/u10001/pluginhub/api/auth/logout",
                    data=b"{}",
                    headers={
                        "Content-Type": "application/json",
                        "X-Hub-Session": session_token,
                        "X-CSRF-Token": csrf_token,
                    },
                    method="POST",
                )
                with opener.open(req_logout, timeout=5) as resp_logout:
                    self.assertEqual(resp_logout.status, 200)
                    self.assertIn("; Secure", resp_logout.headers.get("Set-Cookie", ""))
                self.assertFalse(server.revocation_store.is_revoked(expired_revoked))
                self.assertTrue(server.revocation_store.is_revoked(session_token))

                with self.assertRaises(urllib.error.HTTPError) as ctx_after_logout:
                    opener.open(
                        urllib.request.Request(
                            f"{base_url}/plugin/u10001/pluginhub/api/catalog",
                            headers={"X-Hub-Session": session_token},
                        ),
                        timeout=5,
                    )
                self.assertEqual(ctx_after_logout.exception.code, 401)
                ctx_after_logout.exception.close()
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()

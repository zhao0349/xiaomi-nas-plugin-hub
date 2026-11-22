"""Exercise the installed M5c services through their production Unix-socket entry points."""

from contextlib import contextmanager
import http.client
import io
import json
import os
from pathlib import Path
import re
import shlex
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
import zipfile

from hub.installer import HubInstaller
from hub.native_entry import MANAGED_APP_BRIDGES, page_request
from hub.server import HubWebServer
from hub.services.cloudsync_service import CloudProviderError, CloudSyncBackend, CloudSyncHTTPServer
from hub.services.dockerctl_service import DockerCtlBackend, DockerCtlHTTPServer
from hub.services.download_service import DownloadBackend, DownloadHTTPServer
from hub.services.pcbackup_service import PcBackupBackend, PcBackupHTTPServer
from hub.services.webdav_service import WebdavBackend, WebdavHTTPServer
from scripts.build_catalog import build_catalog
from scripts.verify_release import verify_release_catalog
from tests.test_market_plugins import _create_fake_market_checkout, _create_fake_minas_checkout

REPO_ROOT = Path(__file__).resolve().parents[1]
M5C_PLUGIN_IDS = (
    "dockerctl",
    "pcbackup",
    "webdav",
    "qbittorrent",
    "motrix",
    "115sync",
    "aliyundrivesync",
)


def request(port, path, headers=None, payload=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET" if payload is None else "POST", path, payload, headers=headers or {})
        response = conn.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        conn.close()


@contextmanager
def installed_service(installer, work, pid):
    state = json.loads((installer.state_dir / f"{pid}.json").read_text())
    manifest = state["manifest"]
    assert manifest["firstPartySocketBridge"] is True
    release = installer.root / manifest["paths"]["releaseRoot"].lstrip("/")
    unit = (installer.root / "etc/systemd/system" / manifest["service"]).read_text()
    cmd = shlex.split(re.search(r"^ExecStart=(.+)$", unit, re.M)[1])
    cmd = [arg.replace(manifest["paths"]["releaseRoot"], str(release)) for arg in cmd]
    sock = str(work / pid / "http.sock")
    ui, expected_sock, session_header, cookie = MANAGED_APP_BRIDGES[pid]
    assert cmd[cmd.index("--unix-socket") + 1] == expected_sock
    assert int(cmd[cmd.index("--port") + 1]) == manifest["port"]
    cmd[cmd.index("--unix-socket") + 1] = sock
    cmd[cmd.index("--socket-group") + 1] = str(os.getgid())
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        probe_port = reservation.getsockname()[1]
    cmd[cmd.index("--port") + 1] = str(probe_port)
    cmd.extend(["--state-dir", str(work / pid / "state"), "--pool-mount", str(work / "pool")])
    if pid == "dockerctl":
        cmd.extend(["--compose-dir", str(work / pid / "compose")])
    env = os.environ.copy()
    for key, value in re.findall(r"^Environment=(\w+)=(.+)$", unit, re.M):
        env[key] = value.replace(manifest["paths"]["releaseRoot"], str(release))
    with subprocess.Popen([sys.executable, "-I", *cmd[1:]], env=env, cwd=work,
                          stderr=subprocess.PIPE, text=True) as child:
        try:
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                if child.poll() is not None:
                    raise AssertionError(child.stderr.read())
                try:
                    if request(probe_port, "/healthz")[0] == 200:
                        break
                except OSError:
                    time.sleep(0.05)
            assert request(probe_port, "/api/tasks")[0] == 403
            with patch.dict(MANAGED_APP_BRIDGES, {pid: (ui, sock, session_header, cookie)}):
                yield
        finally:
            child.terminate()
            child.wait(timeout=10)


@unittest.skipUnless(os.name == "posix", "production services require Unix sockets and permissions")
class PackagedBackendTest(unittest.TestCase):
    def test_installed_services_through_native_and_lan_market(self):
        reads = {"dockerctl": "catalog", "pcbackup": "jobs", "motrix": "tasks",
                 "qbittorrent": "tasks", "115sync": "tasks", "aliyundrivesync": "tasks", "webdav": "tasks"}
        writes = {"dockerctl": "containers/action", "pcbackup": "jobs", "motrix": "tasks",
                  "qbittorrent": "tasks", "115sync": "tasks", "aliyundrivesync": "tasks", "webdav": "tasks"}
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            catalog = work / "catalog"
            build_catalog(minas_dir=_create_fake_minas_checkout(work), market_dir=_create_fake_market_checkout(work),
                          output_dir=catalog, signing_key=work / "signing.pem", create_key=True,
                          allow_unverified_source=True)
            self.assertEqual(verify_release_catalog(catalog, repo_root=None)["packageCount"], 8)
            installer = HubInstaller(catalog, catalog / "repository-public.pem", user_id="u10001",
                                     root=work / "nas", execute_system=False)
            access = {"user_id": installer.user_id, "allowed_users": [installer.user_id]}
            (installer.hub_root / "native-access.json").write_text(json.dumps(access))
            with HubWebServer(("127.0.0.1", 0), installer, "test-owner-password") as market:
                thread = threading.Thread(target=market.serve_forever)
                thread.start()
                try:
                    port = market.server_port
                    prefix = "/plugin/u10001/pluginhub"
                    login = request(port, "/api/auth/login", {"Content-Type": "application/json"},
                                    json.dumps({"userId": installer.user_id, "token": "test-owner-password"}))
                    self.assertEqual(login[0], 200)
                    self.assertIn("Path=/;", login[1]["Set-Cookie"])
                    hub_cookie = login[1]["Set-Cookie"].split(";", 1)[0]
                    for pid, read in reads.items():
                        with self.subTest(plugin=pid):
                            installer.install(pid)
                            with installed_service(installer, work, pid):
                                self.check_routes(installer, access, port, prefix, hub_cookie, pid, read, writes[pid])
                                root_catalog = request(port, "/api/catalog", {"Cookie": hub_cookie})
                                self.assertEqual(root_catalog[0], 200)
                                pkg = next(p for p in json.loads(root_catalog[2])["catalog"]["packages"] if p["id"] == pid)
                                self.assertEqual(pkg["entryUrl"], f"/apps/{pid}/index.html#/")
                                status, _, html = request(port, pkg["entryUrl"].split("#")[0], {"Cookie": hub_cookie})
                                self.assertEqual(status, 200)
                                self.assertIn(b'name="plugin-market-path" content="/"', html)
                finally:
                    market.shutdown()
                    thread.join()

    def check_routes(self, installer, access, port, prefix, hub_cookie, pid, read, write_path):
        app = f"{prefix}/apps/{pid}"
        status, _, html = page_request(
            {"USER": installer.user_id, "REQUEST_URI": app + "/index.html"},
            io.BytesIO(), access, installer.state_dir, nas_root=installer.root)
        self.assertEqual(status, 200, html)
        self.assertIn(app.encode(), html)
        self.assertIn(b"m5c-ui-engine", html)
        self.assertIn(f"assets/{pid}.js".encode(), html)
        for asset_rel in (f"assets/{pid}.js", "styles.css", "theme-init.js"):
            st_asset, _, asset_bytes = page_request(
                {"USER": installer.user_id, "REQUEST_URI": f"{app}/{asset_rel}"},
                io.BytesIO(), access, installer.state_dir, nas_root=installer.root)
            self.assertEqual(st_asset, 200, f"Native asset {asset_rel} failed for {pid}")
            self.assertGreater(len(asset_bytes), 0)
            if asset_rel.startswith("assets/"):
                self.assertIn(f'pluginId:"{pid}"'.encode(), asset_bytes)
        status, _, body = page_request({"USER": installer.user_id, "REQUEST_URI": f"{app}/api/{read}"},
                                       io.BytesIO(), access, installer.state_dir, nas_root=installer.root)
        self.assertEqual(status, 200, body)

        self.assertEqual(request(port, app + "/index.html")[0], 401)
        self.assertEqual(request(port, f"{app}/assets/{pid}.js")[0], 401)
        status, hdr, html = request(port, app + "/index.html", {"Cookie": hub_cookie})
        self.assertEqual(status, 200, html)
        self.assertIn(app.encode(), html)
        self.assertIn(b"m5c-ui-engine", html)
        self.assertIn(f"assets/{pid}.js".encode(), html)
        self.assertIn(f"Path={app}/", hdr["Set-Cookie"])
        for asset_rel in (f"assets/{pid}.js", "styles.css", "theme-init.js"):
            st_asset, _, asset_bytes = request(
                port, f"{app}/{asset_rel}", {"Cookie": hub_cookie}
            )
            self.assertEqual(st_asset, 200, f"LAN asset {asset_rel} failed for {pid}")
            if asset_rel.startswith("assets/"):
                self.assertIn(f'pluginId:"{pid}"'.encode(), asset_bytes)
        auth = {"Cookie": hub_cookie + "; " + hdr["Set-Cookie"].split(";", 1)[0],
                "Content-Type": "application/json"}
        self.assertEqual(request(port, f"{app}/api/{read}", auth)[0], 200)
        write = f"{app}/api/{write_path}"
        self.assertEqual(request(port, write, auth, "{")[0], 403)
        auth["X-CSRF-Token"] = re.search(rb'name="csrf-token" content="([^"]+)"', html)[1].decode()
        self.assertEqual(request(port, write, auth, "{")[0], 400)
        # A LAN-issued child session must fail on the firmware channel.
        native = {"USER": installer.user_id, "REQUEST_URI": write, "REQUEST_METHOD": "POST",
                  "HTTP_COOKIE": auth["Cookie"], "HTTP_X_CSRF_TOKEN": auth["X-CSRF-Token"],
                  "CONTENT_TYPE": "application/json", "CONTENT_LENGTH": "1"}
        self.assertEqual(page_request(native, io.BytesIO(b"{"), access,
                                      installer.state_dir, nas_root=installer.root)[0], 401)


class _LoopbackCloudGateway:
    def verify_and_start_device_auth(self, provider_id: str, app_id: str) -> dict[str, str | int]:
        if not app_id or "invalid" in app_id:
            raise CloudProviderError("invalid_app_id", "invalid app id")
        return {
            "qrCodeToken": f"{provider_id}-tok-1",
            "qrUrl": f"https://example.invalid/qr/{provider_id}",
            "expiresInSec": 300,
        }

    def poll_device_auth(self, provider_id: str, app_id: str, qr_code_token: str) -> dict[str, str]:
        return {"status": "pending"}

    def probe_account_health(self, provider_id: str, app_id: str, access_token: str) -> dict[str, bool]:
        return {"ok": True}


class PackagedM5cClosuresTest(unittest.TestCase):
    def test_catalog_bundles_include_independent_m5c_ui_closures_and_pass_release_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            catalog = work / "catalog"
            build_catalog(
                minas_dir=_create_fake_minas_checkout(work),
                market_dir=_create_fake_market_checkout(work),
                output_dir=catalog,
                signing_key=work / "signing.pem",
                create_key=True,
                allow_unverified_source=True,
            )
            verified = verify_release_catalog(catalog, repo_root=REPO_ROOT)
            self.assertEqual(verified["packageCount"], 8)
            catalog_doc = json.loads((catalog / "catalog.json").read_text(encoding="utf-8"))
            by_id = {pkg["id"]: pkg for pkg in catalog_doc["packages"]}
            for pid in M5C_PLUGIN_IDS:
                with self.subTest(plugin=pid):
                    bundle_path = catalog / by_id[pid]["bundle"]
                    with zipfile.ZipFile(bundle_path, "r") as zf:
                        names = set(zf.namelist())
                    for expected_rel in (
                        "ui/index.html",
                        "ui/styles.css",
                        "ui/theme-init.js",
                        f"ui/assets/{pid}.js",
                    ):
                        self.assertIn(expected_rel, names, f"{pid} zip missing {expected_rel}")

    def test_live_servers_serve_built_ui_closures_with_csp_and_csrf_enforced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            pool_mount = work / "pool"
            (pool_mount / "u10001" / "data" / "Photos").mkdir(parents=True, exist_ok=True)

            def fake_docker_cmd(argv: list[str], _timeout: float) -> tuple[int, str, str]:
                if len(argv) > 1 and argv[1] == "ps":
                    return 0, "", ""
                if len(argv) > 1 and argv[1] == "images":
                    return 0, "", ""
                return 0, "", ""

            cloud_gw = _LoopbackCloudGateway()
            servers: list[tuple[str, object, str, str, str]] = [
                (
                    "dockerctl",
                    DockerCtlHTTPServer(
                        ("127.0.0.1", 0),
                        backend=DockerCtlBackend(
                            state_dir=work / "dk-state",
                            compose_dir=work / "dk-compose",
                            pool_mount=pool_mount,
                            owner_id="u10001",
                            cmd_runner=fake_docker_cmd,
                        ),
                        ui_dir=REPO_ROOT / "adapters" / "dockerctl" / "ui",
                        user_id="u10001",
                        dev=False,
                        trusted_proxy=True,
                    ),
                    "X-Dockerctl-Session",
                    "/api/overview",
                    "/api/containers/action",
                ),
                (
                    "pcbackup",
                    PcBackupHTTPServer(
                        ("127.0.0.1", 0),
                        backend=PcBackupBackend(
                            state_dir=work / "pcb-state",
                            pool_mount=pool_mount,
                            owner_id="u10001",
                        ),
                        ui_dir=REPO_ROOT / "adapters" / "pcbackup" / "ui",
                        user_id="u10001",
                        dev=False,
                        trusted_proxy=True,
                    ),
                    "X-Pcbackup-Session",
                    "/api/status",
                    "/api/jobs",
                ),
                (
                    "webdav",
                    WebdavHTTPServer(
                        ("127.0.0.1", 0),
                        backend=WebdavBackend(
                            state_dir=work / "wd-state",
                            pool_mount=pool_mount,
                            owner_id="u10001",
                        ),
                        ui_dir=REPO_ROOT / "adapters" / "webdav" / "ui",
                        user_id="u10001",
                        dev=False,
                        trusted_proxy=True,
                    ),
                    "X-Webdav-Session",
                    "/api/status",
                    "/api/tasks",
                ),
                (
                    "qbittorrent",
                    DownloadHTTPServer(
                        ("127.0.0.1", 0),
                        backend=DownloadBackend(
                            provider_id="qbittorrent",
                            state_dir=work / "qb-state",
                            pool_mount=pool_mount,
                            owner_id="u10001",
                        ),
                        ui_dir=REPO_ROOT / "adapters" / "qbittorrent" / "ui",
                        user_id="u10001",
                        dev=False,
                        trusted_proxy=True,
                    ),
                    "X-Qbittorrent-Session",
                    "/api/status?filter=all",
                    "/api/tasks",
                ),
                (
                    "motrix",
                    DownloadHTTPServer(
                        ("127.0.0.1", 0),
                        backend=DownloadBackend(
                            provider_id="motrix",
                            state_dir=work / "mx-state",
                            pool_mount=pool_mount,
                            owner_id="u10001",
                        ),
                        ui_dir=REPO_ROOT / "adapters" / "motrix" / "ui",
                        user_id="u10001",
                        dev=False,
                        trusted_proxy=True,
                    ),
                    "X-Motrix-Session",
                    "/api/status?filter=all",
                    "/api/tasks",
                ),
                (
                    "115sync",
                    CloudSyncHTTPServer(
                        ("127.0.0.1", 0),
                        backend=CloudSyncBackend(
                            provider_id="115sync",
                            state_dir=work / "115-state",
                            pool_mount=pool_mount,
                            owner_id="u10001",
                            gateway=cloud_gw,
                        ),
                        ui_dir=REPO_ROOT / "adapters" / "115sync" / "ui",
                        user_id="u10001",
                        dev=False,
                        trusted_proxy=True,
                    ),
                    "X-115sync-Session",
                    "/api/status",
                    "/api/appid/verify",
                ),
                (
                    "aliyundrivesync",
                    CloudSyncHTTPServer(
                        ("127.0.0.1", 0),
                        backend=CloudSyncBackend(
                            provider_id="aliyundrivesync",
                            state_dir=work / "ali-state",
                            pool_mount=pool_mount,
                            owner_id="u10001",
                            gateway=cloud_gw,
                        ),
                        ui_dir=REPO_ROOT / "adapters" / "aliyundrivesync" / "ui",
                        user_id="u10001",
                        dev=False,
                        trusted_proxy=True,
                    ),
                    "X-Aliyundrivesync-Session",
                    "/api/status",
                    "/api/appid/verify",
                ),
            ]
            threads = []
            for _pid, srv, _hdr, _r, _w in servers:
                th = threading.Thread(target=srv.serve_forever, daemon=True)  # type: ignore[attr-defined]
                th.start()
                threads.append(th)

            try:
                mtls_hdrs = {
                    "X-Xiaomi-Client-Verify": "SUCCESS",
                    "X-Xiaomi-Client-DN": "CN=u10001",
                }
                for pid, srv, sess_hdr, read_ep, write_ep in servers:
                    with self.subTest(plugin=pid):
                        srv_port = srv.server_address[1]  # type: ignore[attr-defined]
                        base = f"/plugin/u10001/{pid}"
                        idx_unauth, _, _ = request(srv_port, f"{base}/index.html")
                        self.assertEqual(idx_unauth, 401)

                        idx_st, idx_hdrs, idx_raw = request(srv_port, f"{base}/index.html", mtls_hdrs)
                        self.assertEqual(idx_st, 200, idx_raw)
                        hdr_lower = {k.lower(): v for k, v in idx_hdrs.items()}
                        self.assertIn("script-src 'self'", hdr_lower.get("content-security-policy", ""))
                        html = idx_raw.decode("utf-8")
                        self.assertNotIn("__CSRF_TOKEN__", html)
                        self.assertNotIn("__SESSION_TOKEN__", html)
                        self.assertNotIn("__COMMUNITY_BASE_PATH__", html)
                        self.assertNotIn("__PLUGIN_MARKET_PATH__", html)
                        self.assertIn(f'name="plugin-base-path" content="{base}"', html)
                        self.assertIn('name="plugin-market-path" content="/plugin/10001/pluginhub/"', html)
                        csrf = re.search(r'name="csrf-token" content="([^"]+)"', html)[1]
                        sess_tok = re.search(r'name="session-token" content="([^"]+)"', html)[1]

                        for rel in (f"assets/{pid}.js", "styles.css", "theme-init.js"):
                            st_a, _, raw_a = request(srv_port, f"{base}/{rel}", mtls_hdrs)
                            self.assertEqual(st_a, 200, f"Failed static {rel} on {pid}")
                            if rel.startswith("assets/"):
                                self.assertIn(f'pluginId:"{pid}"'.encode(), raw_a)

                        unauth_st, _, _ = request(srv_port, f"{base}{read_ep}")
                        self.assertEqual(unauth_st, 401)

                        auth_hdrs = {
                            **mtls_hdrs,
                            sess_hdr: sess_tok,
                            "Content-Type": "application/json",
                        }
                        rd_st, _, rd_raw = request(srv_port, f"{base}{read_ep}", auth_hdrs)
                        self.assertEqual(rd_st, 200, rd_raw)
                        self.assertTrue(json.loads(rd_raw.decode("utf-8")).get("ok"))

                        no_csrf_st, _, _ = request(srv_port, f"{base}{write_ep}", auth_hdrs, "{}")
                        self.assertEqual(no_csrf_st, 403)

                        with_csrf_st, _, _ = request(
                            srv_port,
                            f"{base}{write_ep}",
                            {**auth_hdrs, "X-CSRF-Token": csrf},
                            "{}",
                        )
                        self.assertIn(with_csrf_st, (200, 400))
            finally:
                for _pid, srv, _hdr, _r, _w in servers:
                    srv.shutdown()  # type: ignore[attr-defined]
                    srv.server_close()  # type: ignore[attr-defined]
                for th in threads:
                    th.join(timeout=5)


    def test_spoofed_or_duplicate_lan_proxy_token_headers_are_rejected(self) -> None:
        from hub.services.dockerctl_service import DockerCtlBackend, DockerCtlHTTPServer

        def raw_request(port: int, path: str, header_lines: list[tuple[str, str]]) -> int:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.putrequest("GET", path)
                for k, v in header_lines:
                    conn.putheader(k, v)
                conn.endheaders()
                resp = conn.getresponse()
                resp.read()
                return resp.status
            finally:
                conn.close()

        with tempfile.TemporaryDirectory(prefix="lan-proxy-hdr-test-") as td:
            tmp = Path(td)
            pool = tmp / "pool0"
            (pool / "u10001" / "data").mkdir(parents=True, exist_ok=True)
            backend = DockerCtlBackend(
                state_dir=tmp / "state",
                compose_dir=tmp / "compose",
                pool_mount=pool,
                owner_id="u10001",
                cmd_runner=lambda argv, timeout=5.0: (0, "", ""),
                require_pool_ready=False,
            )
            valid_tok = "lan-proxy-secret-token-2026-valid-abcdef"
            srv = DockerCtlHTTPServer(
                ("127.0.0.1", 0),
                backend=backend,
                ui_dir=REPO_ROOT / "adapters" / "dockerctl" / "ui",
                user_id="u10001",
                trusted_proxy=True,
                cgi_proxy_token=valid_tok,
                dev=False,
            )
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                port = srv.server_address[1]
                base = "/plugin/u10001/dockerctl/index.html"
                self.assertEqual(
                    raw_request(port, base, [("X-Xiaomi-LAN-Proxy-Token", valid_tok)]),
                    403,
                )
                self.assertEqual(
                    raw_request(
                        port,
                        base,
                        [
                            ("X-Xiaomi-LAN-Proxy-Token", valid_tok),
                            ("X-Xiaomi-Client-Verify", "SUCCESS"),
                            ("X-Xiaomi-Client-DN", "CN=u10001"),
                        ],
                    ),
                    403,
                )
                self.assertEqual(
                    raw_request(
                        port,
                        base,
                        [
                            ("X-Xiaomi-Authenticated-User", "u10001"),
                            ("X-Xiaomi-LAN-Proxy-Token", valid_tok),
                            ("X-Xiaomi-LAN-Proxy-Token", "evil-duplicate-token"),
                        ],
                    ),
                    403,
                )
                self.assertEqual(
                    raw_request(
                        port,
                        base,
                        [
                            ("X-Xiaomi-Authenticated-User", "u10001"),
                            ("X-Xiaomi-LAN-Proxy-Token", valid_tok),
                        ],
                    ),
                    200,
                )
            finally:
                srv.shutdown()
                srv.server_close()
                th.join(timeout=5)

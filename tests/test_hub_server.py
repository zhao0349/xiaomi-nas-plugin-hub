"""Hub HTTP server core transport, Unix socket isolation, proxy, and live UI closure tests."""

from __future__ import annotations

from contextlib import ExitStack, closing
import base64
import hashlib
import http.client
import http.cookiejar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
import re
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

from hub.installer import HubInstaller
from hub.native_entry import page_request
from hub.notification_reporter import HubNotificationReporter
from hub.security import (
    ZeroTrustPluginHTTPServer,
    ZeroTrustPluginRequestHandler,
    load_native_access_and_proxy_token,
)
from hub.server import (
    HubRequestHandler,
    HubUnixWebServer,
    HubWebServer,
    create_lan_ssl_context,
    ensure_lan_tls_certificate,
    prepare_unix_socket_path,
    resolve_socket_gid,
)
from hub.services import cloudsync_service, download_service, webdav_service
from hub.services.cloudsync_service import CloudSyncBackend, CloudSyncHTTPServer
from adapters.dockerctl.runtime.xmhub_dockerctl import DockerCtlBackend, DockerCtlHTTPServer, http_server as dk_http
from hub.services.download_service import DownloadBackend, DownloadHTTPServer
from hub.services.pcbackup_service import PcBackupBackend, PcBackupHTTPServer
from hub.services.webdav_service import WebdavBackend, WebdavHTTPServer
from tests._helpers import (
    REPO_ROOT,
    full_catalog_fixture,
    json_request,
    start_test_server,
)
from tests.helpers.hub_core_fixtures import (
    LoopbackCloudGateway as _LoopbackCloudGateway,
    SlowGateHandler as _SlowGateHandler,
    installed_service as _installed_service,
    raw_http_get as _raw_http_get,
    start_managed_plugin_server,
)


class HubServerTest(unittest.TestCase):
    _full_catalog_dir: Path
    _full_pub_key: Path
    _start_managed_plugin_server = staticmethod(start_managed_plugin_server)

    @classmethod
    def setUpClass(cls) -> None:
        cls._full_catalog_dir, cls._full_pub_key, _ = full_catalog_fixture()

    def test_lan_nvr_media_range_live_stream_and_websocket(self):
        release = threading.Event()
        seen = []
        server_frame = bytes.fromhex("82020503")
        client_frame = bytes.fromhex("82810102030404")

        class Peer(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_HEAD(self):
                self.do_GET()

            def do_GET(self):
                seen.append(dict(self.headers))
                if self.path.endswith("/ws"):
                    key = self.headers["Sec-WebSocket-Key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
                    self.send_response(101)
                    self.send_header("Upgrade", "websocket")
                    self.send_header("Connection", "Upgrade")
                    self.send_header("Sec-WebSocket-Accept", base64.b64encode(hashlib.sha1(key.encode()).digest()).decode())
                    self.end_headers()
                    self.wfile.write(server_frame)
                    if self.rfile.read(len(client_frame)) == client_frame:
                        self.wfile.write(bytes.fromhex("820103"))
                elif self.path.endswith("/flv"):
                    self.send_response(200)
                    self.send_header("Content-Length", "6")
                    self.end_headers()
                    self.wfile.write(b"FLV")
                    release.wait(5)
                    self.wfile.write(b"END")
                else:
                    partial = self.headers.get("Range") == "bytes=2-4"
                    self.send_response(206 if partial else 416)
                    self.send_header("Content-Range", "bytes 2-4/10" if partial else "bytes */10")
                    self.send_header("Content-Length", "3" if partial else "0")
                    self.end_headers()
                    if partial and self.command == "GET":
                        self.wfile.write(b"234")
                self.close_connection = True

        with tempfile.TemporaryDirectory() as tmp:
            installer = HubInstaller(self._full_catalog_dir, self._full_pub_key, "u10001", root=Path(tmp), execute_system=False)
            installer.install("nvr")
            with (ThreadingHTTPServer(("127.0.0.1", 0), Peer) as peer,
                  HubWebServer(("127.0.0.1", 0), installer=installer, trusted_proxy=False, request_timeout_sec=1) as hub):
                for server in (peer, hub):
                    start_test_server(server)
                try:
                    hub.lan_auth.reset_password("local-recordings-fixture")
                    port = hub.server_address[1]
                    base = f"http://127.0.0.1:{port}"
                    _, auth, _ = json_request(urllib.request.urlopen, base + "/api/auth/login",
                                               {"userId": "u10001", "password": "local-recordings-fixture"})
                    headers = {"X-Hub-Session": auth["sessionToken"]}
                    def connect(*args, **kwargs):
                        return http.client.HTTPConnection(*peer.server_address, timeout=4)
                    media = "/apps/nvr/media/"
                    with patch("hub.server.UnixConnection", side_effect=connect):
                        with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=4)) as client:
                            client.request("GET", media + "recordings/rec/file")
                            self.assertEqual(client.getresponse().status, 403)
                        for method, value, expected in (("HEAD", "bytes=2-4", 206), ("GET", "bytes=2-4", 206),
                                                        ("GET", "bytes=20-", 416)):
                            with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=4)) as client:
                                client.request(method, media + "recordings/rec/file", headers={**headers, "Range": value})
                                res = client.getresponse()
                                self.assertEqual(res.status, expected)
                                self.assertEqual(res.getheader("Content-Range"), "bytes 2-4/10" if expected == 206 else "bytes */10")
                                self.assertEqual(res.read(), b"234" if method == "GET" and expected == 206 else b"")
                        self.assertNotIn("X-Hub-Session", seen[-1])
                        self.assertIn("X-Xiaomi-LAN-Proxy-Token", seen[-1])
                        with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=3)) as client:
                            client.request("GET", media + "live/c/flv", headers=headers)
                            res = client.getresponse()
                            self.assertEqual(res.read(3), b"FLV")  # producer has not finished
                            release.set()
                            self.assertEqual(res.read(), b"END")
                        with socket.create_connection(("127.0.0.1", port), timeout=3) as sock, sock.makefile("rb") as stream:
                            request = (f"GET {media}live/c/ws HTTP/1.1\r\nHost: localhost\r\n"
                                       f"X-Hub-Session: {auth['sessionToken']}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                                       "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n\r\n")
                            sock.sendall(request.encode())
                            self.assertTrue(stream.readline().startswith(b"HTTP/1.1 101"))
                            while stream.readline() not in (b"\r\n", b""):
                                pass
                            self.assertEqual(stream.read(len(server_frame)), server_frame)
                            time.sleep(1.2)  # a receiving viewer need not send a heartbeat every HTTP read timeout
                            sock.sendall(client_frame)
                            self.assertEqual(stream.read(3), bytes.fromhex("820103"))
                finally:
                    release.set()
                    hub.shutdown()
                    peer.shutdown()


    def test_health_only_hub_server_isolates_api_routes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            inst = HubInstaller(self._full_catalog_dir, self._full_pub_key, "u10001", root=Path(tmp) / "nas", execute_system=False)
            health_hub = HubWebServer(("127.0.0.1", 0), installer=inst, trusted_proxy=False, health_only=True)
            start_test_server(health_hub)
            try:
                self.assertEqual(_raw_http_get(health_hub.server_address[1], "/healthz", []), 200)
                self.assertEqual(_raw_http_get(health_hub.server_address[1], "/api/catalog", []), 403)
            finally:
                health_hub.shutdown()
                health_hub.server_close()


    def test_zero_trust_server_concurrency_503_and_malformed_http_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            zt_ui = work / "zt-ui"
            zt_ui.mkdir()
            (zt_ui / "index.html").write_text("__CSRF_TOKEN__ __SESSION_TOKEN__", encoding="utf-8")
            _SlowGateHandler.gate_entered.clear()
            _SlowGateHandler.release_gate.clear()
            _SlowGateHandler.active_count = 0
            zt_srv = ZeroTrustPluginHTTPServer(
                ("127.0.0.1", 0), _SlowGateHandler, plugin_id="gate", ui_key="gate",
                cookie_name="gate_c", session_header_name="X-Gate-S", state_dir=work / "zt-state",
                ui_dir=zt_ui, user_id="u10001", dev=False, trusted_proxy=True, proxy_token="zt-tok",
                max_concurrent_requests=2, slot_acquire_timeout_sec=0.15,
            )
            start_test_server(zt_srv)
            try:
                port = zt_srv.server_address[1]
                ws = [threading.Thread(target=_raw_http_get, args=(port, "/plugin/10001/gate/api/hold", []), daemon=True) for _ in range(2)]
                for w in ws:
                    w.start()
                self.assertTrue(_SlowGateHandler.gate_entered.wait(timeout=3.0))
                self.assertEqual(_raw_http_get(port, "/healthz", []), 503)
                _SlowGateHandler.release_gate.set()
                for w in ws:
                    w.join(timeout=3.0)
                self.assertEqual(_raw_http_get(port, "/healthz", []), 200)

                with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                    sock.sendall(f"GET http://[::1/bad HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n".encode("ascii"))
                    r = http.client.HTTPResponse(sock)
                    r.begin()
                    self.assertEqual((r.status, json.loads(r.read().decode("utf-8"))["errorCode"]), (400, "INVALID_URL"))
                self.assertEqual(_raw_http_get(port, "/plugin/10001/gate/evil%00.js", []), 404)
                self.assertEqual(_raw_http_get(port, "/plugin/10001/gate/api/ping", [("Cookie", "bad=1; $Port")]), 401)
            finally:
                _SlowGateHandler.release_gate.set()
                zt_srv.shutdown()
                zt_srv.server_close()


    def test_rejected_hub_post_drains_body_and_tcp_cli_disables_trusted_proxy(self) -> None:
        for reason, expected in (("identity", 403), ("session", 401), ("csrf", 403)):
            with self.subTest(reason=reason):
                h = object.__new__(HubRequestHandler)
                h.path, h.headers = "/plugin/u10001/pluginhub/api/install", {"Content-Length": "2"}
                h.rfile = Mock()
                h.rfile.read.return_value = b"{}"
                h._has_conflicting_client_identity = Mock(return_value=reason == "identity")
                h._verify_session = Mock(return_value={"csrf": "exp"} if reason == "csrf" else None)
                h._send_json = Mock(side_effect=lambda *_: h.rfile.read.assert_called_once_with(2))
                h.do_POST()
                self.assertEqual(h._send_json.call_args.args[0], expected)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ui_dir, pool_dir = root / "ui", root / "pool0"
            ui_dir.mkdir(); (ui_dir / "index.html").write_text("<html></html>", encoding="utf-8")
            (pool_dir / "u10001/data").mkdir(parents=True)
            na_file, pt_file = root / "native-access.json", root / "gateway-proxy-token"
            na_file.write_text('{"user_id":"u10001","allowed_users":["u10001"]}', encoding="utf-8")
            pt_file.write_text("gateway-secret-token-2026-abcdef\n", encoding="utf-8")
            self.assertEqual(load_native_access_and_proxy_token(native_access_file=na_file, proxy_token_file=pt_file, owner_uid="u10001"), ({"u10001"}, "gateway-secret-token-2026-abcdef"))

            for mod, cls_name, runner in (
                (dk_http, "DockerCtlHTTPServer", lambda: dk_http.run_dockerctl_cli(["--host", "127.0.0.1", "--port", "0", "--unix-socket", "", "--user-id", "u10001", "--ui-dir", str(ui_dir), "--state-dir", str(root / "dk"), "--compose-dir", str(root / "dkc"), "--pool-mount", str(pool_dir), "--native-access-file", str(na_file), "--proxy-token-file", str(pt_file)])),
                (webdav_service, "WebdavHTTPServer", lambda: webdav_service.run_webdav_cli(["--host", "127.0.0.1", "--port", "0", "--unix-socket", "", "--user-id", "u10001", "--ui-dir", str(ui_dir), "--state-dir", str(root / "wd"), "--pool-mount", str(pool_dir), "--native-access-file", str(na_file), "--proxy-token-file", str(pt_file)])),
                (download_service, "DownloadHTTPServer", lambda: download_service.run_download_cli("qbittorrent", 19305, "/run/qb.sock", ["--host", "127.0.0.1", "--port", "0", "--unix-socket", "", "--user-id", "u10001", "--ui-dir", str(ui_dir), "--state-dir", str(root / "qb"), "--pool-mount", str(pool_dir), "--native-access-file", str(na_file), "--proxy-token-file", str(pt_file)])),
                (cloudsync_service, "CloudSyncHTTPServer", lambda: cloudsync_service.run_cloudsync_cli("115sync", 19306, "/run/115.sock", ["--host", "127.0.0.1", "--port", "0", "--unix-socket", "", "--user-id", "u10001", "--ui-dir", str(ui_dir), "--state-dir", str(root / "115"), "--pool-mount", str(pool_dir), "--native-access-file", str(na_file), "--proxy-token-file", str(pt_file)])),
            ):
                with self.subTest(service=cls_name):
                    captured: list[Any] = []
                    orig_cls = getattr(mod, cls_name)
                    class _Cap(orig_cls):
                        def serve_forever(self, poll_interval: float = 0.5) -> None:
                            captured.append(self)
                            raise KeyboardInterrupt
                    with patch.object(mod, cls_name, _Cap), patch("os.path.ismount", return_value=True):
                        self.assertEqual(runner(), 0)
                    self.assertFalse(captured[0].trusted_proxy)
                    self.assertIsNone(captured[0].cgi_proxy_token)
                    captured[0].server_close()


    def test_unix_socket_preserves_shared_dirs_rejects_regular_files_and_grants_proxy_group_access(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            os.chmod(work, 0o755)
            shared_run = work / "run"
            shared_run.mkdir(parents=True, exist_ok=True)
            os.chmod(shared_run, 0o755)

            real_chmod = os.chmod
            chmod_targets: list[Path] = []
            def _rec_chmod(target: Any, mode: int, *args: Any, **kwargs: Any) -> None:
                chmod_targets.append(Path(target))
                real_chmod(target, mode, *args, **kwargs)

            with patch("hub.server.os.chmod", side_effect=_rec_chmod):
                prepare_unix_socket_path(shared_run / "new-hub-dir" / "http.sock")
            self.assertNotIn(shared_run, chmod_targets)
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(shared_run.stat().st_mode), 0o755)

            regular_file = shared_run / "important.conf"
            regular_file.write_text("do-not-delete\n", encoding="utf-8")
            with self.assertRaises(FileExistsError):
                prepare_unix_socket_path(regular_file)
            self.assertEqual(regular_file.read_text(encoding="utf-8"), "do-not-delete\n")

            if hasattr(socket, "AF_UNIX"):
                import grp
                nas_root = work / "nas-root"
                inst = HubInstaller(self._full_catalog_dir, self._full_pub_key, user_id="u10001", root=nas_root, execute_system=False)
                with self.assertRaises(FileExistsError):
                    HubUnixWebServer(regular_file, installer=inst)
                target_group = "www-data" if os.geteuid() == 0 else grp.getgrgid(os.getegid()).gr_name
                expected_gid = resolve_socket_gid(target_group)
                proxy_sock = shared_run / "hub-proxy" / "http.sock"
                srv = HubUnixWebServer(proxy_sock, installer=inst, socket_group=target_group)
                start_test_server(srv)
                try:
                    self.assertEqual(stat.S_IMODE(proxy_sock.stat().st_mode), 0o660)
                    self.assertEqual(proxy_sock.stat().st_gid, expected_gid)
                    probe_code = (
                        "import http.client, json, re, socket, sys\n"
                        "def req(sp, m, p, h=None, b=None):\n"
                        "    s=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM); s.settimeout(5); s.connect(sp)\n"
                        "    c=http.client.HTTPConnection('localhost',timeout=5); c.sock=s; c.request(m,p,body=b,headers=h or {})\n"
                        "    r=c.getresponse(); d=r.read().decode('utf-8'); c.close(); return r.status, d\n"
                        "st, html = req(sys.argv[1],'GET','/plugin/u10001/pluginhub/index.html',{'X-Xiaomi-Client-Verify':'SUCCESS','X-Xiaomi-Client-DN':'CN=nas.10001.client'})\n"
                        "sess=re.search(r'<meta name=\"session-token\" content=\"([^\"]+)\"',html).group(1)\n"
                        "csrf=re.search(r'<meta name=\"csrf-token\" content=\"([^\"]+)\"',html).group(1)\n"
                        "ist, ib = req(sys.argv[1],'POST','/plugin/u10001/pluginhub/api/install',{'Content-Type':'application/json','X-Hub-Session':sess,'X-CSRF-Token':csrf},json.dumps({'id':sys.argv[2]}).encode())\n"
                        "assert ist==200 and json.loads(ib)['ok']; print(ist)\n"
                    )
                    kw: dict[str, Any] = {"user": "www-data", "group": "www-data", "extra_groups": []} if os.geteuid() == 0 else {}
                    for pkg in ("devicemanager", "motrix"):
                        p_res = subprocess.run([sys.executable, "-c", probe_code, str(proxy_sock), pkg], capture_output=True, text=True, check=True, **kw)
                        self.assertEqual(p_res.stdout.strip(), "200")
                    motrix_tok = (nas_root / "data/plugin/motrix/gateway-proxy-token").read_text(encoding="utf-8").strip()
                    self.assertNotIn(motrix_tok, (nas_root / "etc/systemd/system/motrix-web-proxy.service").read_text(encoding="utf-8"))
                    if os.geteuid() == 0:
                        import pwd
                        for prot in (nas_root / "data/plugin/motrix/gateway-proxy-token", nas_root / "data/plugin/plugin-hub/state/motrix.json", nas_root / "etc/systemd/system/motrix-web-proxy.service"):
                            wa = subprocess.run([sys.executable, "-c", "import pathlib, sys; pathlib.Path(sys.argv[1]).write_text('x')", str(prot)], capture_output=True, text=True, check=False, user="www-data", group="www-data", extra_groups=[])
                            self.assertNotEqual(wa.returncode, 0)
                            self.assertIn("PermissionError", wa.stderr)
                        nb = pwd.getpwnam("nobody")
                        unp = subprocess.run([sys.executable, "-c", probe_code, str(proxy_sock), "devicemanager"], capture_output=True, text=True, check=False, user=nb.pw_uid, group=nb.pw_gid, extra_groups=[])
                        self.assertNotEqual(unp.returncode, 0)
                finally:
                    srv.shutdown(); srv.server_close()


    def test_packaged_services_live_ui_closures_native_and_lan_proxy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            pool_mount = work / "pool"
            (pool_mount / "u10001/data/Photos").mkdir(parents=True, exist_ok=True)
            cloud_gw = _LoopbackCloudGateway()

            with self.subTest("in_process_session_token_plugins_ui_closures"), ExitStack() as stack:
                servers = [
                    ("dockerctl", self._start_managed_plugin_server(stack, make_reporter=lambda: HubNotificationReporter("dockerctl", "Docker 控制台", enabled=False), make_backend=lambda rep: DockerCtlBackend(state_dir=work / "dk-st", compose_dir=work / "dk-cp", pool_mount=pool_mount, owner_id="u10001", cmd_runner=lambda a, _t=5.0: (0, "", ""), notification_reporter=rep), make_server=lambda be: DockerCtlHTTPServer(("127.0.0.1", 0), backend=be, ui_dir=REPO_ROOT / "adapters/dockerctl/ui", user_id="u10001", dev=False, trusted_proxy=True)), "X-Dockerctl-Session", "/api/overview", "/api/containers/action"),
                    ("pcbackup", self._start_managed_plugin_server(stack, make_backend=lambda _rep: PcBackupBackend(state_dir=work / "pcb-st", pool_mount=pool_mount, owner_id="u10001"), make_server=lambda be: PcBackupHTTPServer(("127.0.0.1", 0), backend=be, ui_dir=REPO_ROOT / "adapters/pcbackup/ui", user_id="u10001", dev=False, trusted_proxy=True)), "X-Pcbackup-Session", "/api/status", "/api/jobs"),
                    ("webdav", self._start_managed_plugin_server(stack, make_backend=lambda _rep: WebdavBackend(state_dir=work / "wd-st", pool_mount=pool_mount, owner_id="u10001"), make_server=lambda be: WebdavHTTPServer(("127.0.0.1", 0), backend=be, ui_dir=REPO_ROOT / "adapters/webdav/ui", user_id="u10001", dev=False, trusted_proxy=True)), "X-Webdav-Session", "/api/status", "/api/tasks"),
                    ("qbittorrent", self._start_managed_plugin_server(stack, make_reporter=lambda: HubNotificationReporter("qbittorrent", "qBittorrent", enabled=False), make_backend=lambda rep: DownloadBackend(provider_id="qbittorrent", state_dir=work / "qb-st", pool_mount=pool_mount, owner_id="u10001", notification_reporter=rep), make_server=lambda be: DownloadHTTPServer(("127.0.0.1", 0), backend=be, ui_dir=REPO_ROOT / "adapters/qbittorrent/ui", user_id="u10001", dev=False, trusted_proxy=True)), "X-Qbittorrent-Session", "/api/status?filter=all", "/api/tasks"),
                    ("motrix", self._start_managed_plugin_server(stack, make_reporter=lambda: HubNotificationReporter("motrix", "Motrix", enabled=False), make_backend=lambda rep: DownloadBackend(provider_id="motrix", state_dir=work / "mx-st", pool_mount=pool_mount, owner_id="u10001", notification_reporter=rep), make_server=lambda be: DownloadHTTPServer(("127.0.0.1", 0), backend=be, ui_dir=REPO_ROOT / "adapters/motrix/ui", user_id="u10001", dev=False, trusted_proxy=True)), "X-Motrix-Session", "/api/status?filter=all", "/api/tasks"),
                    ("115sync", self._start_managed_plugin_server(stack, make_backend=lambda _rep: CloudSyncBackend(provider_id="115sync", state_dir=work / "115-st", pool_mount=pool_mount, owner_id="u10001", gateway=cloud_gw), make_server=lambda be: CloudSyncHTTPServer(("127.0.0.1", 0), backend=be, ui_dir=REPO_ROOT / "adapters/115sync/ui", user_id="u10001", dev=False, trusted_proxy=True)), "X-115sync-Session", "/api/status", "/api/appid/verify"),
                    ("aliyundrivesync", self._start_managed_plugin_server(stack, make_backend=lambda _rep: CloudSyncBackend(provider_id="aliyundrivesync", state_dir=work / "ali-st", pool_mount=pool_mount, owner_id="u10001", gateway=cloud_gw), make_server=lambda be: CloudSyncHTTPServer(("127.0.0.1", 0), backend=be, ui_dir=REPO_ROOT / "adapters/aliyundrivesync/ui", user_id="u10001", dev=False, trusted_proxy=True)), "X-Aliyundrivesync-Session", "/api/status", "/api/appid/verify"),
                ]
                mtls = {"X-Xiaomi-Client-Verify": "SUCCESS", "X-Xiaomi-Client-DN": "CN=u10001"}
                for pid, s, sess_hdr, read_ep, write_ep in servers:
                    p = s.server_address[1]
                    base = f"http://127.0.0.1:{p}/plugin/u10001/{pid}"
                    with urllib.request.urlopen(urllib.request.Request(f"{base}/index.html", headers=mtls), timeout=5) as r:
                        self.assertIn("script-src 'self'", r.headers.get("Content-Security-Policy", ""))
                        html = r.read().decode("utf-8")
                    csrf = re.search(r'name="csrf-token" content="([^"]+)"', html).group(1)  # type: ignore[union-attr]
                    sess = re.search(r'name="session-token" content="([^"]+)"', html).group(1)  # type: ignore[union-attr]
                    st_r, doc_r, _ = json_request(urllib.request.urlopen, f"{base}{read_ep}", headers={**mtls, sess_hdr: sess})
                    self.assertEqual((st_r, doc_r["ok"]), (200, True))
                    self.assertEqual(json_request(urllib.request.urlopen, f"{base}{write_ep}", {}, headers={**mtls, sess_hdr: sess})[0], 403)
                    self.assertEqual(json_request(urllib.request.urlopen, f"{base}{write_ep}", {}, headers={**mtls, sess_hdr: sess, "X-CSRF-Token": csrf})[0], 400, pid)

            if os.name == "posix":
                with self.subTest("posix_installed_services_cgi_and_lan_cookie_proxy"):
                    reads = {"dockerctl": "operations", "pcbackup": "jobs", "motrix": "tasks", "qbittorrent": "tasks", "115sync": "tasks", "aliyundrivesync": "tasks", "webdav": "tasks"}
                    writes = {"dockerctl": "containers/action", "pcbackup": "jobs", "motrix": "tasks", "qbittorrent": "tasks", "115sync": "tasks", "aliyundrivesync": "tasks", "webdav": "tasks"}
                    inst = HubInstaller(self._full_catalog_dir, self._full_pub_key, user_id="u10001", root=work / "nas", execute_system=False)
                    access = {"user_id": "u10001", "allowed_users": ["u10001"]}
                    inst.hub_root.mkdir(parents=True, exist_ok=True)
                    (inst.hub_root / "native-access.json").write_text(json.dumps(access), encoding="utf-8")
                    with HubWebServer(("127.0.0.1", 0), inst) as market:
                        market.lan_auth.reset_password("test-owner-password")
                        start_test_server(market)
                        try:
                            mport = market.server_address[1]
                            _, _, lhdrs = json_request(urllib.request.urlopen, f"http://127.0.0.1:{mport}/api/auth/login", {"userId": "u10001", "password": "test-owner-password"})
                            hub_cookie = lhdrs["Set-Cookie"].split(";", 1)[0]
                            for pid, read in reads.items():
                                inst.install(pid)
                                with _installed_service(inst, work, pid):
                                    app = f"/plugin/u10001/pluginhub/apps/{pid}"
                                    st_c, _, _ = page_request({"USER": "u10001", "REQUEST_URI": f"{app}/api/{read}"}, io.BytesIO(), access, inst.state_dir, nas_root=inst.root)
                                    self.assertEqual(st_c, 200)
                                    self.assertEqual(_raw_http_get(mport, f"{app}/index.html", []), 401)
                                    with urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{mport}{app}/index.html", headers={"Cookie": hub_cookie}), timeout=5) as r_app:
                                        l_html = r_app.read().decode("utf-8")
                                        c_cookie = f"{hub_cookie}; {r_app.headers['Set-Cookie'].split(';', 1)[0]}"
                                        c_csrf = re.search(r'name="csrf-token" content="([^"]+)"', l_html).group(1)  # type: ignore[union-attr]
                                    api = f"http://127.0.0.1:{mport}{app}/api"
                                    headers = {"Cookie": c_cookie, "X-CSRF-Token": c_csrf}
                                    self.assertEqual(json_request(urllib.request.urlopen, f"{api}/{writes[pid]}", {}, headers=headers)[0], 400, pid)
                                    if pid == "webdav":
                                        status, created, _ = json_request(urllib.request.urlopen, f"{api}/connections", {"name": "Hub Proxy DAV", "url": "https://dav.example.com/backup"}, headers=headers)
                                        self.assertEqual(status, 200)
                                        conn_id = created["connection"]["id"]
                                        status, after, _ = json_request(urllib.request.urlopen, f"{api}/status", headers=headers)
                                        self.assertEqual(status, 200)
                                        self.assertTrue(any(c["id"] == conn_id and c["name"] == "Hub Proxy DAV" for c in after["connections"]))
                                        status, deleted, _ = json_request(urllib.request.urlopen, f"{api}/connections/delete", {"id": conn_id}, headers=headers)
                                        self.assertEqual((status, deleted["deletedConnectionId"]), (200, conn_id))
                                    self.assertEqual(page_request({"USER": "u10001", "REQUEST_URI": f"{app}/api/{writes[pid]}", "REQUEST_METHOD": "POST", "HTTP_COOKIE": c_cookie, "HTTP_X_CSRF_TOKEN": c_csrf, "CONTENT_LENGTH": "2"}, io.BytesIO(b"{}"), access, inst.state_dir, nas_root=inst.root)[0], 401)
                        finally:
                            market.shutdown()


    def test_hub_http_native_projection_plugin_info_and_clear_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            nas_root = work / "nas"
            inst = HubInstaller(self._full_catalog_dir, self._full_pub_key, user_id="u10001", root=nas_root, execute_system=False)
            inst.install("dockerctl")
            pc_dir = nas_root / "data/backup/plugins/dockerctl/state/cache"
            pc_dir.mkdir(parents=True, exist_ok=True)
            (pc_dir / "c.tmp").write_bytes(b"Z" * 256)

            srv = HubWebServer(("127.0.0.1", 0), installer=inst, trusted_proxy=False)
            srv.lan_auth.reset_password("test-owner-password")
            start_test_server(srv)
            try:
                base = f"http://127.0.0.1:{srv.server_address[1]}"
                opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())).open
                _, auth, _ = json_request(opener, f"{base}/api/auth/login", {"userId": "u10001", "password": "test-owner-password"})
                hdrs = {"X-Hub-Session": auth["sessionToken"], "X-CSRF-Token": auth["csrfToken"]}

                st_i, b_i, _ = json_request(opener, f"{base}/api/plugin/info?id=dockerctl", headers={"X-Hub-Session": auth["sessionToken"]})
                self.assertEqual((st_i, b_i["ok"], b_i["plugin"]["storage"]["cacheBytes"]), (200, True, 256))

                self.assertEqual(json_request(opener, f"{base}/api/native-projection", {"id": "dockerctl", "enabled": True}, headers={"X-Hub-Session": auth["sessionToken"]})[0], 403)
                st_p, b_p, _ = json_request(opener, f"{base}/api/native-projection", {"id": "dockerctl", "enabled": True}, headers=hdrs)
                self.assertEqual((st_p, b_p["nativeProjected"], b_p["nativeProjectionKey"]), (200, True, "xmhubdockerctl"))

                st_c, b_c, _ = json_request(opener, f"{base}/api/plugin/clear-cache", {"id": "dockerctl"}, headers=hdrs)
                self.assertEqual((st_c, b_c["freedBytes"], b_c["plugin"]["storage"]["cacheBytes"]), (200, 256, 0))
            finally:
                srv.shutdown()
                srv.server_close()


    def test_http_response_splitting_and_static_path_guards(self) -> None:
        from hub.nvr_transport import relay as relay_nvr_media

        zt = ZeroTrustPluginRequestHandler.__new__(ZeroTrustPluginRequestHandler)
        zt.send_response = lambda *_a: None  # type: ignore[method-assign]
        zt.send_header = lambda *_a: None  # type: ignore[method-assign]
        zt.end_headers = lambda: None  # type: ignore[method-assign]
        zt.wfile = io.BytesIO()
        with self.assertRaises(ValueError):
            zt._send_bytes(200, b"ok", "text/plain\r\nX-Bad: 1")
        with self.assertRaises(ValueError):
            zt._send_bytes(200, b"ok", "text/plain", {"X-Test": "a\nb"})

        hub_h = HubRequestHandler.__new__(HubRequestHandler)
        hub_h.send_response = lambda *_a: None  # type: ignore[method-assign]
        hub_h.send_header = lambda *_a: None  # type: ignore[method-assign]
        hub_h.end_headers = lambda: None  # type: ignore[method-assign]
        hub_h.wfile = io.BytesIO()
        with self.assertRaises(ValueError):
            hub_h._send_bytes(200, b"ok", "text/plain\nEvil: 1")
        with self.assertRaises(ValueError):
            hub_h._send_bytes(200, b"ok", "text/plain", {"X-Test\r\nBad": "v"})

        with tempfile.TemporaryDirectory() as tmp:
            base_dir = Path(tmp) / "static"
            base_dir.mkdir()
            (base_dir / "ok.js").write_text("console.log(1);", encoding="utf-8")
            (Path(tmp) / "outside.txt").write_text("secret", encoding="utf-8")
            self.assertEqual(hub_h._resolve_static(base_dir, "ok.js"), (base_dir / "ok.js").resolve())
            self.assertIsNone(hub_h._resolve_static(base_dir, "../outside.txt"))
            self.assertIsNone(hub_h._resolve_static(base_dir, "%2e%2e/outside.txt"))

        relayed_headers: list[tuple[str, str]] = []

        class _FakeResp:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *_a): return False
            def getheaders(self):
                return [("Content-Type", "video/mp4"), ("Content-Length", "2\r\nX-Evil: 1"), ("X-Stream-Quality", "hd")]
            def read1(self, _n):
                if not hasattr(self, "_done"):
                    self._done = True
                    return b"ok"
                return b""

        class _FakeConn:
            sock = object()
            requests: list[tuple[Any, ...]] = []
            def request(self, *a, **k): self.requests.append(a)
            def getresponse(self): return _FakeResp()
            def close(self): pass

        fake_handler = HubRequestHandler.__new__(HubRequestHandler)
        fake_handler.command = "GET"
        fake_handler.headers = http.client.HTTPMessage()
        fake_handler.send_response = lambda *_a: None  # type: ignore[method-assign]
        fake_handler.send_header = lambda k, v: relayed_headers.append((k, v))  # type: ignore[method-assign]
        errors_sent: list[int] = []
        fake_handler.send_error = lambda code, *_a: errors_sent.append(code)  # type: ignore[method-assign]
        fake_handler.end_headers = lambda: None  # type: ignore[method-assign]
        fake_handler.wfile = io.BytesIO()
        conn = _FakeConn()
        relay_nvr_media(fake_handler, conn, "/apps/nvr/media/seg.ts", {})
        self.assertIn(("Content-Type", "video/mp4"), relayed_headers)
        self.assertIn(("X-Stream-Quality", "hd"), relayed_headers)
        self.assertFalse(any("X-Evil" in v or "\r" in v or "\n" in v for _, v in relayed_headers))
        for bad_target in ("//evil.example/x", "http://evil.example/x", "/apps/nvr/media/a\r\nb", "/apps\\nvr"):
            before_count = len(conn.requests)
            relay_nvr_media(fake_handler, conn, bad_target, {})
            self.assertEqual(len(conn.requests), before_count)
        self.assertEqual(errors_sent, [400, 400, 400, 400])


    def test_pcbackup_lan_plan_upstream_timeout_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            cert, key = work / "lan.pem", work / "lan.key"
            ensure_lan_tls_certificate(cert, key, extra_sans=["IP:127.0.0.1"])
            inst = HubInstaller(
                self._full_catalog_dir,
                self._full_pub_key,
                "u10001",
                root=work / "nas",
                execute_system=False,
            )
            inst.install("pcbackup")

            seen_calls: list[tuple[str, str, float]] = []

            class _SlowBudgetUnixConnection:
                def __init__(self, host: str, timeout: float = 60, socket_path: str = "") -> None:
                    self.host = host
                    self.timeout = float(timeout)
                    self.socket_path = socket_path

                def request(
                    self,
                    method: str,
                    uri: str,
                    body: Any = None,
                    headers: dict[str, str] | None = None,
                ) -> None:
                    seen_calls.append((method, uri, self.timeout))

                def getresponse(self) -> Any:
                    if self.timeout < 90.0:
                        raise TimeoutError(f"simulated 90s upstream exceeded timeout={self.timeout}")
                    resp = Mock()
                    resp.status = 200
                    resp.getheaders.return_value = [("Content-Type", "application/json")]
                    resp.read.return_value = json.dumps(
                        {"ok": True, "sessionId": "s-lan-budget", "uploadPaths": [], "unchangedPaths": []}
                    ).encode("utf-8")
                    return resp

                def close(self) -> None:
                    pass

            with patch("hub.native_entry.UnixConnection", _SlowBudgetUnixConnection), HubWebServer(
                ("127.0.0.1", 0),
                inst,
                trusted_proxy=False,
                ssl_context=create_lan_ssl_context(cert, key),
                cgi_proxy_token="lan-pcbackup-proxy-token-0123456789",
            ) as lan_srv:
                start_test_server(lan_srv)
                try:
                    origin = f"https://127.0.0.1:{lan_srv.server_port}"
                    opener = urllib.request.build_opener(
                        urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=str(cert)))
                    ).open
                    bearer = {"Authorization": "Bearer test-companion-device-token"}

                    st_plan, plan_doc, _ = json_request(
                        opener,
                        f"{origin}/apps/pcbackup/api/jobs/plan",
                        {"jobId": "job-1", "files": [], "mode": "batch", "runId": "r-1", "fullVerify": True},
                        headers=bearer,
                    )
                    self.assertEqual(st_plan, 200)
                    self.assertTrue(plan_doc.get("ok"))
                    self.assertEqual(plan_doc.get("sessionId"), "s-lan-budget")

                    st_jobs, jobs_doc, _ = json_request(
                        opener,
                        f"{origin}/apps/pcbackup/api/companion/jobs",
                        headers=bearer,
                    )
                    self.assertEqual(st_jobs, 503)
                    self.assertEqual(jobs_doc.get("errorCode"), "PLUGIN_UNAVAILABLE")

                    st_commit, commit_doc, _ = json_request(
                        opener,
                        f"{origin}/apps/pcbackup/api/jobs/commit",
                        {"jobId": "job-1", "sessionId": "s-lan-budget"},
                        headers=bearer,
                    )
                    self.assertEqual(st_commit, 503)
                    self.assertEqual(commit_doc.get("errorCode"), "PLUGIN_UNAVAILABLE")
                finally:
                    lan_srv.shutdown()
                    lan_srv.server_close()

            self.assertEqual(
                [(m, u.split("/")[-1], t) for m, u, t in seen_calls],
                [
                    ("POST", "plan", 300.0),
                    ("GET", "jobs", 60.0),
                    ("POST", "commit", 60.0),
                ],
            )



if __name__ == "__main__":
    unittest.main()

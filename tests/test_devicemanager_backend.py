"""HTTP, Unix-socket, auth, CSRF, and security boundary unit tests for Device Manager."""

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
import unittest
from email.message import Message
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, build_opener, urlopen

from tests.helpers.devicemanager_backend_fixtures import REPO_ROOT, UnixHTTPHandler, dm, start_test_server


class DeviceManagerBackendTest(unittest.TestCase):
    def test_rejected_post_reads_request_body_once_before_response(self) -> None:
        for reason, status in (("identity", 403), ("session", 401), ("csrf", 403)):
            with self.subTest(reason=reason):
                handler = object.__new__(dm.DeviceManagerRequestHandler)
                handler.path = "/plugin/u10001/devicemanager/api/ups/policy"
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
                self.assertEqual(handler._send_json.call_args.args[0], status)

    def test_static_ui_systemd_and_nginx_contracts(self) -> None:
        ui_dir = REPO_ROOT / "adapters" / "devicemanager" / "ui"
        index_html = (ui_dir / "index.html").read_text(encoding="utf-8")
        self.assertIn('name="dm-ui-engine" content="react-hyperglass"', index_html)
        self.assertIn("./assets/devicemanager.js", index_html)
        self.assertNotIn("app.js", index_html)
        self.assertNotIn("standalone.js", index_html)
        service_unit = (REPO_ROOT / "adapters/devicemanager/xiaomi-device-manager.service").read_text(encoding="utf-8")
        nginx_conf = (REPO_ROOT / "adapters/devicemanager/xiaomi-device-manager.conf").read_text(encoding="utf-8")
        self.assertNotIn("Group=www-data", service_unit)
        self.assertIn("--unix-socket /run/xiaomi-device-manager/http.sock --socket-group www-data", service_unit)
        self.assertIn("proxy_pass http://unix:/run/xiaomi-device-manager/http.sock;", nginx_conf)

    def test_existing_session_key_does_not_skip_state_directory_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            state.mkdir()
            key = state / "session.key"
            key.write_bytes(b"local-test-key" * 3)
            state.chmod(0o755)
            backend = dm.DeviceMonitorBackend(state_dir=state, pool_mount=Path(tmp) / "pool")
            # Bind is unrelated to startup permissions; no listener is needed.
            with patch.object(dm.ThreadingHTTPServer, "__init__", return_value=None):
                dm.DeviceManagerHTTPServer(("127.0.0.1", 0), backend=backend, ui_dir=Path(tmp), dev=False)
            self.assertEqual(stat.S_IMODE(state.stat().st_mode), 0o700)
            self.assertEqual(key.read_bytes(), b"local-test-key" * 3)

    def test_health_only_server_and_corrupt_session_key_fail_closed(self) -> None:
        ui_dir = REPO_ROOT / "adapters" / "devicemanager" / "ui"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            backend = dm.DeviceMonitorBackend(state_dir=root / "state", pool_mount=root / "pool0", cmd_runner=lambda cmd, timeout=5.0: (1, "", "offline"))
            backend.sample_live_snapshot()

            h_srv = dm.DeviceManagerHTTPServer(("127.0.0.1", 0), backend=backend, ui_dir=ui_dir, dev=False, health_only=True)
            h_port = h_srv.server_address[1]
            start_test_server(h_srv)
            try:
                self.assertEqual(h_srv.secret_key, b"")
                with urlopen(f"http://127.0.0.1:{h_port}/plugin/u10001/devicemanager/healthz", timeout=5) as r:
                    self.assertEqual(r.status, 200)
                with self.assertRaises(HTTPError) as ctx_forged:
                    urlopen(Request(f"http://127.0.0.1:{h_port}/plugin/u10001/devicemanager/index.html", headers={"X-Xiaomi-Client-Verify": "SUCCESS", "X-Xiaomi-Client-DN": "CN=nas.10001.client"}), timeout=5)
                self.assertEqual(ctx_forged.exception.code, 403)
                ctx_forged.exception.close()
            finally:
                h_srv.shutdown()
                h_srv.server_close()

            corrupt_k = root / "bad.key"
            corrupt_k.write_bytes(b"short")
            with self.assertRaises(OSError):
                dm.DeviceManagerHTTPServer._load_or_create_secret(corrupt_k)

    def test_main_http_routes_mtls_csrf_stale_seq_origin_and_mime_fallback(self) -> None:
        ui_dir = REPO_ROOT / "adapters" / "devicemanager" / "ui"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            backend = dm.DeviceMonitorBackend(state_dir=root / "state", pool_mount=root / "pool0", cmd_runner=lambda cmd, timeout=5.0: (1, "", "offline"))
            backend.sample_live_snapshot()

            if hasattr(socket, "AF_UNIX"):
                sock_path = root / "run" / "xiaomi-device-manager" / "http.sock"
                server: dm.DeviceManagerHTTPServer = dm.DeviceManagerUnixHTTPServer(sock_path, backend=backend, ui_dir=ui_dir, dev=False, socket_group=os.getegid())
                host_base, open_url = "http://localhost", build_opener(UnixHTTPHandler(sock_path)).open
            else:
                server = dm.DeviceManagerHTTPServer(("127.0.0.1", 0), backend=backend, ui_dir=ui_dir, dev=False, trusted_proxy=True)
                host_base, open_url = f"http://127.0.0.1:{server.server_address[1]}", urlopen

            start_test_server(server)
            try:
                base = f"{host_base}/plugin/u10001/devicemanager"
                with open_url(f"{base}/healthz", timeout=5) as r:
                    self.assertNotIn("cpu", json.loads(r.read().decode("utf-8")))

                for bad_url, bad_hdrs, expected in (
                    (f"{base}/api/live", {}, 401),
                    (f"{base}/api/ups/watch?mode=ADAPTER", {}, 401),
                    (f"{base}/index.html", {"X-Real-IP": "127.0.0.1"}, 401),
                    (f"{base}/index.html", {"X-Xiaomi-Client-Verify": "SUCCESS", "X-Xiaomi-Client-DN": "CN=nas.10002.phone"}, 403),
                    (f"{base}/index.html", {"X-Xiaomi-Client-Verify": "SUCCESS", "X-Xiaomi-Client-DN": "CN=nas.10001.client,OU=guest"}, 403),
                    (f"{host_base}/plugin/u10002/devicemanager/index.html", {"X-Xiaomi-Client-Verify": "SUCCESS", "X-Xiaomi-Client-DN": "CN=nas.10001.client"}, 403),
                ):
                    with self.assertRaises(HTTPError) as ctx:
                        open_url(Request(bad_url, headers=bad_hdrs), timeout=5)
                    self.assertEqual(ctx.exception.code, expected)
                    ctx.exception.close()

                mtls = {"X-Real-IP": "192.168.31.88", "X-Xiaomi-Client-Verify": "SUCCESS", "X-Xiaomi-Client-DN": "CN=nas.10001.client"}
                with open_url(Request(f"{base}/index.html", headers=mtls), timeout=5) as r:
                    html = r.read().decode("utf-8")
                    self.assertIn("xiaomi_devicemanager_session=", r.headers.get("Set-Cookie", ""))
                csrf_tok = re.search(r'<meta name="csrf-token" content="([^"]+)"', html).group(1)  # type: ignore[union-attr]
                sess_tok = re.search(r'<meta name="session-token" content="([^"]+)"', html).group(1)  # type: ignore[union-attr]

                with open_url(Request(f"{base}/api/ups/watch", headers={"X-DeviceManager-Session": sess_tok}), timeout=5) as r:
                    observed = json.load(r)
                    self.assertTrue(observed["ok"])
                    self.assertIsInstance(observed["sampledAtMs"], int)
                    first_sample = observed["ups"]
                    later_sample = backend.ups.snapshot()
                    first_age = first_sample.pop("sampleAgeMs")
                    later_age = later_sample.pop("sampleAgeMs")
                    self.assertEqual(first_sample, later_sample)
                    self.assertGreaterEqual(later_age, first_age)

                with open_url(Request(f"{base}/api/live", headers={"X-DeviceManager-Session": sess_tok}), timeout=5) as r:
                    self.assertTrue(json.loads(r.read().decode("utf-8"))["ok"])

                with self.assertRaises(HTTPError) as ctx_post:
                    open_url(Request(f"{base}/api/ups/policy", data=b"{}", headers={"X-DeviceManager-Session": sess_tok, "X-CSRF-Token": "bad"}, method="POST"), timeout=5)
                self.assertEqual(ctx_post.exception.code, 403)
                ctx_post.exception.close()

                with open_url(Request(f"{base}/api/ups/policy", data=json.dumps({"enabled": True, "clientId": "c1", "clientSeq": 2}).encode("utf-8"), headers={"Content-Type": "application/json", "X-DeviceManager-Session": sess_tok, "X-CSRF-Token": csrf_tok}, method="POST"), timeout=5) as r:
                    self.assertTrue(json.loads(r.read().decode("utf-8"))["applied"])

                with self.assertRaises(HTTPError) as ctx_409:
                    open_url(Request(f"{base}/api/ups/policy", data=json.dumps({"enabled": False, "clientId": "c1", "clientSeq": 1}).encode("utf-8"), headers={"Content-Type": "application/json", "X-DeviceManager-Session": sess_tok, "X-CSRF-Token": csrf_tok}, method="POST"), timeout=5)
                self.assertEqual(ctx_409.exception.code, 409)
                ctx_409.exception.close()

                # app_proxy permits file:// Origin with valid CSRF
                with open_url(Request(f"{base}/api/ups/policy", data=json.dumps({"enabled": False}).encode("utf-8"), headers={**mtls, "Origin": "file://", "Sec-Fetch-Site": "cross-site", "Content-Type": "application/json", "X-DeviceManager-Session": sess_tok, "X-CSRF-Token": csrf_tok}, method="POST"), timeout=5) as r_app:
                    self.assertTrue(json.loads(r_app.read().decode("utf-8"))["ok"])

                # Static MIME fallback keeps JS/CSS explicit under nosniff
                with patch.object(dm.mimetypes, "guess_type", return_value=(None, None)):
                    with open_url(Request(f"{base}/styles.css"), timeout=5) as r_css:
                        self.assertEqual(r_css.headers.get("Content-Type"), "text/css; charset=utf-8")
                        self.assertEqual(r_css.headers.get("X-Content-Type-Options"), "nosniff")
            finally:
                server.shutdown()
                server.server_close()

    def test_lan_proxy_trailing_slash_redirect_and_strict_origin_rejection(self) -> None:
        ui_dir = REPO_ROOT / "adapters" / "devicemanager" / "ui"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            backend = dm.DeviceMonitorBackend(state_dir=root / "state", pool_mount=root / "pool0", cmd_runner=lambda cmd, timeout=5.0: (1, "", "offline"))
            backend.sample_live_snapshot()
            lan_srv = dm.DeviceManagerHTTPServer(("127.0.0.1", 0), backend=backend, ui_dir=ui_dir, dev=False, user_id="u10001", trusted_proxy=True, cgi_proxy_token="dm-lan-tok")
            lport = lan_srv.server_address[1]
            start_test_server(lan_srv)
            try:
                lan_hdrs = {"X-Xiaomi-Authenticated-User": "u10001", "X-Xiaomi-LAN-Proxy-Token": "dm-lan-tok"}
                conn = http.client.HTTPConnection("127.0.0.1", lport, timeout=5)
                try:
                    conn.request("GET", "/plugin/10001/devicemanager?tab=ups", headers=lan_hdrs)
                    r302 = conn.getresponse()
                    r302.read()
                    self.assertEqual((r302.status, r302.getheader("Location")), (302, "/plugin/10001/devicemanager/?tab=ups"))

                    conn.request("GET", "/plugin/10001/devicemanager/index.html", headers=lan_hdrs)
                    lhtml = conn.getresponse().read().decode("utf-8")
                    l_csrf = re.search(r'<meta name="csrf-token" content="([^"]+)"', lhtml).group(1)  # type: ignore[union-attr]
                    l_sess = re.search(r'<meta name="session-token" content="([^"]+)"', lhtml).group(1)  # type: ignore[union-attr]

                    conn.request("POST", "/plugin/10001/devicemanager/api/ups/policy", body=b"{}", headers={**lan_hdrs, "Origin": "file://", "X-DeviceManager-Session": l_sess, "X-CSRF-Token": l_csrf})
                    r_origin = conn.getresponse()
                    r_origin.read()
                    self.assertEqual(r_origin.status, 403)
                finally:
                    conn.close()
            finally:
                lan_srv.shutdown()
                lan_srv.server_close()

    def test_proxy_token_binding_and_cgi_token_enforcement(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            backend = dm.DeviceMonitorBackend(state_dir=root / "state", pool_mount=root / "pool0", cmd_runner=lambda cmd, timeout=5.0: (1, "", ""))
            ui_dir = root / "ui"
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text("__CSRF_TOKEN__ __SESSION_TOKEN__", encoding="utf-8")

            # Dual-channel Unix semantics: cgi_proxy_token + proxy_token=None
            srv = dm.DeviceManagerHTTPServer(("127.0.0.1", 0), backend=backend, ui_dir=ui_dir, dev=False, user_id="u10001", admin_users={"u10001"}, trusted_proxy=True, proxy_token=None, cgi_proxy_token="dm-cgi-tok")
            try:
                base_h = dm.DeviceManagerRequestHandler.__new__(dm.DeviceManagerRequestHandler)
                base_h.server, base_h.path, base_h.headers = srv, "/plugin/10001/devicemanager/api/live", Message()
                app_tok, _ = base_h._issue_session()
                for hdrs, expected_proxy, expected_sess in (
                    ({"X-Xiaomi-Authenticated-User": "u10001", "X-DeviceManager-Session": app_tok}, False, False),
                    ({"X-Xiaomi-Authenticated-User": "u10001", "X-Xiaomi-Proxy-Token": "wrong", "X-DeviceManager-Session": app_tok}, False, False),
                    ({"X-Xiaomi-Authenticated-User": "u10001", "X-Xiaomi-Proxy-Token": "dm-cgi-tok", "X-DeviceManager-Session": app_tok}, True, True),
                    ({"X-Xiaomi-Client-Verify": "SUCCESS", "X-Xiaomi-Client-DN": "CN=nas.10001.client", "X-DeviceManager-Session": app_tok}, True, True),
                ):
                    h = dm.DeviceManagerRequestHandler.__new__(dm.DeviceManagerRequestHandler)
                    h.server, h.path = srv, "/plugin/10001/devicemanager/api/live"
                    msg = Message()
                    for k, v in hdrs.items():
                        msg[k] = v
                    h.headers = msg
                    self.assertEqual(h._is_trusted_proxy(), expected_proxy, msg=hdrs)
                    self.assertEqual(h._verify_session() is not None, expected_sess, msg=hdrs)
            finally:
                srv.server_close()

            # Optional NATIVE_ACCESS_FILE missing still boots cleanly without requiring account header
            captured: list[dm.DeviceManagerHTTPServer] = []
            class _CapturingDM(dm.DeviceManagerHTTPServer):
                def serve_forever(self, poll_interval: float = 0.5) -> None:
                    captured.append(self)
                    raise KeyboardInterrupt
            with patch.dict("os.environ", {"NATIVE_ACCESS_FILE": str(root / "missing-na.json")}, clear=False), patch.object(dm, "DeviceManagerHTTPServer", _CapturingDM):
                rc = dm.main(["--host", "127.0.0.1", "--port", "0", "--unix-socket", "", "--user-id", "u10001", "--ui-dir", str(ui_dir), "--state-dir", str(root / "s2"), "--pool-mount", str(root / "pool0")])
            self.assertEqual(rc, 0)
            self.assertFalse(captured[0].require_account_header)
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
            def _record_chmod(target: Any, mode: int, *args: Any, **kwargs: Any) -> None:
                chmod_targets.append(Path(target))
                real_chmod(target, mode, *args, **kwargs)

            with patch.object(dm.os, "chmod", side_effect=_record_chmod):
                dm.prepare_unix_socket_path(shared_run / "new-dm-dir" / "http.sock")
            self.assertNotIn(shared_run, chmod_targets)
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(shared_run.stat().st_mode), 0o755)

            regular_file = shared_run / "important.conf"
            regular_file.write_text("do-not-delete\n", encoding="utf-8")
            with self.assertRaises(FileExistsError):
                dm.prepare_unix_socket_path(regular_file)
            self.assertEqual(regular_file.read_text(encoding="utf-8"), "do-not-delete\n")

            if hasattr(socket, "AF_UNIX"):
                import grp
                ui_dir = REPO_ROOT / "adapters" / "devicemanager" / "ui"
                state_dir = work / "state"
                backend = dm.DeviceMonitorBackend(
                    state_dir=state_dir,
                    pool_mount=work / "pool0",
                    cmd_runner=lambda cmd, timeout=5.0: (
                        (0, "UPS\n", "") if cmd == ["uci", "-q", "get", "system.ups.state"] else (1, "", "offline")
                    ),
                    shutdown_executor=lambda: self.fail("must not poweroff"),
                )
                backend.ups.set_policy(True)
                backend.ups.tick()
                backend.record_history_point()
                self.assertTrue(backend.flush_history(force=True))
                target_group = "www-data" if os.geteuid() == 0 else grp.getgrgid(os.getegid()).gr_name
                expected_gid = dm.resolve_socket_gid(target_group)
                proxy_sock = shared_run / "dm-proxy" / "http.sock"
                srv = dm.DeviceManagerUnixHTTPServer(proxy_sock, backend=backend, ui_dir=ui_dir, dev=False, socket_group=target_group)
                start_test_server(srv)
                try:
                    self.assertEqual(stat.S_IMODE(proxy_sock.stat().st_mode), 0o660)
                    self.assertEqual(proxy_sock.stat().st_gid, expected_gid)
                    self.assertEqual(stat.S_IMODE(state_dir.stat().st_mode), 0o700)
                    for name in ("config.json", "ups-timer.json", "history.json", "session.key"):
                        self.assertEqual(stat.S_IMODE((state_dir / name).stat().st_mode), 0o600)

                    probe_code = (
                        "import http.client, socket, sys\n"
                        "s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); s.settimeout(5); s.connect(sys.argv[1])\n"
                        "c = http.client.HTTPConnection('localhost', timeout=5); c.sock = s\n"
                        "c.request('GET', '/plugin/u10001/devicemanager/index.html', headers={'X-Xiaomi-Client-Verify':'SUCCESS','X-Xiaomi-Client-DN':'CN=nas.10001.client'})\n"
                        "print(c.getresponse().status)\n"
                    )
                    kw: dict[str, Any] = {"user": "www-data", "group": "www-data", "extra_groups": []} if os.geteuid() == 0 else {}
                    proc = subprocess.run([sys.executable, "-c", probe_code, str(proxy_sock)], capture_output=True, text=True, check=True, **kw)
                    self.assertEqual(proc.stdout.strip(), "200")
                    if os.geteuid() == 0:
                        import pwd
                        for name in ("config.json", "ups-timer.json", "history.json", "session.key"):
                            tamper_p = subprocess.run(
                                [sys.executable, "-c", "import pathlib, sys; pathlib.Path(sys.argv[1]).unlink()", str(state_dir / name)],
                                capture_output=True, text=True, check=False, user="www-data", group="www-data", extra_groups=[],
                            )
                            self.assertNotEqual(tamper_p.returncode, 0)
                            self.assertIn("PermissionError", tamper_p.stderr)
                        nb = pwd.getpwnam("nobody")
                        fail_p = subprocess.run([sys.executable, "-c", probe_code, str(proxy_sock)], capture_output=True, text=True, check=False, user=nb.pw_uid, group=nb.pw_gid, extra_groups=[])
                        self.assertNotEqual(fail_p.returncode, 0)
                finally:
                    srv.shutdown()
                    srv.server_close()

    def test_send_bytes_rejects_crlf_headers(self) -> None:
        handler = dm.DeviceManagerRequestHandler.__new__(dm.DeviceManagerRequestHandler)
        handler.send_response = lambda *_a: None  # type: ignore[method-assign]
        handler.send_header = lambda *_a: None  # type: ignore[method-assign]
        handler.end_headers = lambda: None  # type: ignore[method-assign]
        handler.wfile = open(os.devnull, "wb")  # type: ignore[assignment]
        try:
            with self.assertRaises(ValueError):
                handler._send_bytes(200, b"ok", "text/plain\r\nX-Injected: 1")
            with self.assertRaises(ValueError):
                handler._send_bytes(200, b"ok", "text/plain", {"X-Test": "ok\nEvil: 1"})
        finally:
            handler.wfile.close()

    def test_smart_and_alert_http_endpoints_auth_csrf_and_validation(self) -> None:
        ui_dir = REPO_ROOT / "adapters" / "devicemanager" / "ui"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lsblk_json = json.dumps({
                "blockdevices": [
                    {"name": "sda", "type": "disk", "model": "WDC", "tran": "sata"},
                    {"name": "sdb", "type": "disk", "model": "ST4000", "tran": "sata"},
                ]
            })

            def _runner(cmd: list[str], timeout: float = 10.0) -> tuple[int, str, str]:
                if cmd[0] == "lsblk":
                    return (0, lsblk_json, "")
                if "-n" in cmd and ("standby,0,2" in cmd or "standby,0" in cmd):
                    if cmd[-1] == "/dev/sdb":
                        return (2, json.dumps({"power_mode": {"name": "STANDBY"}}), "")
                    return (0, json.dumps({"power_mode": {"name": "ACTIVE or IDLE"}}), "")
                if "-t" in cmd or "-X" in cmd:
                    return (0, "ok\n", "")
                return (1, "", "offline")

            backend = dm.DeviceMonitorBackend(
                state_dir=root / "state",
                pool_mount=root / "pool0",
                cmd_runner=_runner,
            )
            backend.sample_live_snapshot()
            server = dm.DeviceManagerHTTPServer(
                ("127.0.0.1", 0),
                backend=backend,
                ui_dir=ui_dir,
                dev=False,
                trusted_proxy=True,
            )
            port = server.server_address[1]
            start_test_server(server)
            try:
                base = f"http://127.0.0.1:{port}/plugin/u10001/devicemanager"
                mtls = {
                    "X-Real-IP": "192.168.31.88",
                    "X-Xiaomi-Client-Verify": "SUCCESS",
                    "X-Xiaomi-Client-DN": "CN=nas.10001.client",
                }

                # Unauthenticated POST must return 401
                for ep in ("/api/smart/test", "/api/smart/schedule", "/api/alerts/rules"):
                    with self.assertRaises(HTTPError) as ctx_401:
                        urlopen(Request(f"{base}{ep}", data=b"{}", method="POST"), timeout=5)
                    self.assertEqual(ctx_401.exception.code, 401)
                    ctx_401.exception.close()

                with urlopen(Request(f"{base}/index.html", headers=mtls), timeout=5) as r:
                    html = r.read().decode("utf-8")
                csrf_tok = re.search(r'<meta name="csrf-token" content="([^"]+)"', html).group(1)  # type: ignore[union-attr]
                sess_tok = re.search(r'<meta name="session-token" content="([^"]+)"', html).group(1)  # type: ignore[union-attr]
                auth_hdrs = {
                    "Content-Type": "application/json",
                    "X-DeviceManager-Session": sess_tok,
                    "X-CSRF-Token": csrf_tok,
                }

                # Bad CSRF returns 403
                with self.assertRaises(HTTPError) as ctx_csrf:
                    urlopen(Request(
                        f"{base}/api/smart/test",
                        data=json.dumps({"device": "sda", "action": "short"}).encode("utf-8"),
                        headers={"Content-Type": "application/json", "X-DeviceManager-Session": sess_tok, "X-CSRF-Token": "wrong"},
                        method="POST",
                    ), timeout=5)
                self.assertEqual(ctx_csrf.exception.code, 403)
                ctx_csrf.exception.close()

                # Invalid device names rejected with 400
                for bad_dev in ("../sda", "sda1", "sdc"):
                    with self.assertRaises(HTTPError) as ctx_bad:
                        urlopen(Request(
                            f"{base}/api/smart/test",
                            data=json.dumps({"device": bad_dev, "action": "short"}).encode("utf-8"),
                            headers=auth_hdrs,
                            method="POST",
                        ), timeout=5)
                    self.assertEqual(ctx_bad.exception.code, 400)
                    ctx_bad.exception.close()

                # Standby drive without confirmWake returns 409 STANDBY_CONFIRM_REQUIRED
                with self.assertRaises(HTTPError) as ctx_standby:
                    urlopen(Request(
                        f"{base}/api/smart/test",
                        data=json.dumps({"device": "sdb", "action": "short"}).encode("utf-8"),
                        headers=auth_hdrs,
                        method="POST",
                    ), timeout=5)
                self.assertEqual(ctx_standby.exception.code, 409)
                standby_body = json.loads(ctx_standby.exception.read().decode("utf-8"))
                self.assertEqual(standby_body.get("errorCode"), "STANDBY_CONFIRM_REQUIRED")
                ctx_standby.exception.close()

                # Confirm wake succeeds; concurrent test returns 409 SMART_TEST_CONFLICT; abort succeeds
                with urlopen(Request(
                    f"{base}/api/smart/test",
                    data=json.dumps({"device": "sdb", "action": "short", "confirmWake": True}).encode("utf-8"),
                    headers=auth_hdrs,
                    method="POST",
                ), timeout=5) as r_ok:
                    res = json.loads(r_ok.read().decode("utf-8"))
                    self.assertTrue(res["ok"])
                    self.assertEqual(res["result"]["test"]["device"], "/dev/sdb")

                with self.assertRaises(HTTPError) as ctx_conflict:
                    urlopen(Request(
                        f"{base}/api/smart/test",
                        data=json.dumps({"device": "sdb", "action": "long", "confirmWake": True}).encode("utf-8"),
                        headers=auth_hdrs,
                        method="POST",
                    ), timeout=5)
                self.assertEqual(ctx_conflict.exception.code, 409)
                self.assertEqual(json.loads(ctx_conflict.exception.read().decode("utf-8")).get("errorCode"), "SMART_TEST_CONFLICT")
                ctx_conflict.exception.close()

                with urlopen(Request(
                    f"{base}/api/smart/test",
                    data=json.dumps({"device": "sdb", "action": "abort"}).encode("utf-8"),
                    headers=auth_hdrs,
                    method="POST",
                ), timeout=5) as r_abort:
                    self.assertTrue(json.loads(r_abort.read().decode("utf-8"))["ok"])

                # Schedule update persists and appears in /api/details and /api/live
                with urlopen(Request(
                    f"{base}/api/smart/schedule",
                    data=json.dumps({
                        "skipStandby": True,
                        "devices": [],
                        "quick": {"enabled": True, "frequency": "weekly", "dayOfWeek": 6, "dayOfMonth": 1, "hour": 3, "minute": 15},
                        "extended": {"enabled": False, "frequency": "monthly", "dayOfWeek": 6, "dayOfMonth": 1, "hour": 4, "minute": 0},
                    }).encode("utf-8"),
                    headers=auth_hdrs,
                    method="POST",
                ), timeout=5) as r_sched:
                    sched_res = json.loads(r_sched.read().decode("utf-8"))
                    self.assertTrue(sched_res["ok"])
                    self.assertTrue(sched_res["schedule"]["quick"]["enabled"])

                # Alert rules validation rejects bad webhook URL and accepts valid payload
                valid_rules_body = {
                    "cooldownSec": 300,
                    "webhook": {"enabled": False, "url": ""},
                    "rules": {
                        "driveTemp": {"enabled": True, "warn": 52, "critical": 60},
                        "sensorTemp": {"enabled": True, "warn": 80, "critical": 90},
                        "badSectors": {"enabled": True, "warn": 1, "critical": 10},
                        "smartHealth": {"enabled": True},
                        "storageUsage": {"enabled": True, "warn": 85, "critical": 95},
                    },
                }
                with self.assertRaises(HTTPError) as ctx_rules_bad:
                    urlopen(Request(
                        f"{base}/api/alerts/rules",
                        data=json.dumps({**valid_rules_body, "webhook": {"enabled": True, "url": "ftp://bad.local/hook"}}).encode("utf-8"),
                        headers=auth_hdrs,
                        method="POST",
                    ), timeout=5)
                self.assertEqual(ctx_rules_bad.exception.code, 400)
                ctx_rules_bad.exception.close()

                with urlopen(Request(
                    f"{base}/api/alerts/rules",
                    data=json.dumps(valid_rules_body).encode("utf-8"),
                    headers=auth_hdrs,
                    method="POST",
                ), timeout=5) as r_rules:
                    rules_res = json.loads(r_rules.read().decode("utf-8"))
                    self.assertTrue(rules_res["ok"])
                    self.assertEqual(rules_res["alerts"]["rules"]["rules"]["driveTemp"]["warn"], 52)

                # Verify /api/live and /api/details expose the new summaries and payloads
                with urlopen(Request(f"{base}/api/live", headers={"X-DeviceManager-Session": sess_tok}), timeout=5) as r_live:
                    live_payload = json.loads(r_live.read().decode("utf-8"))
                    self.assertIn("alertSummary", live_payload)
                    self.assertIn("smartTestSummary", live_payload)
                    self.assertEqual(live_payload["smartTestSummary"]["activeCount"], 0)

                with urlopen(Request(f"{base}/api/details", headers={"X-DeviceManager-Session": sess_tok}), timeout=5) as r_det:
                    det_payload = json.loads(r_det.read().decode("utf-8"))
                    self.assertIn("smartTests", det_payload)
                    self.assertIn("alerts", det_payload)
                    self.assertEqual(det_payload["alerts"]["rules"]["rules"]["driveTemp"]["warn"], 52)
            finally:
                server.shutdown()
                server.server_close()
                backend.close()

    def test_vendors_hub_security_and_preserves_oserror_file_boundaries(self) -> None:
        spec_path = REPO_ROOT / "adapters" / "devicemanager" / "spec.json"
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        self.assertIn("hub/security.py", spec.get("vendorModules", []))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real_dir = root / "real_dir"
            real_dir.mkdir()
            symlink_dir = root / "symlink_dir"
            symlink_dir.symlink_to(real_dir, target_is_directory=True)
            with self.assertRaises(OSError):
                dm._ensure_private_dir(symlink_dir)

            blocking_file = root / "not_a_dir"
            blocking_file.write_text("x", encoding="utf-8")
            with self.assertRaises(OSError):
                dm._ensure_private_dir(blocking_file)

            regular = root / "state.json"
            regular.write_bytes(b"0123456789")
            self.assertEqual(dm._read_regular_file_bytes(regular, max_bytes=16), b"0123456789")
            with self.assertRaises(OSError):
                dm._read_regular_file_bytes(regular, max_bytes=4)

            symlink_file = root / "state_link.json"
            symlink_file.symlink_to(regular)
            with self.assertRaises(OSError):
                dm._read_regular_file_bytes(symlink_file, max_bytes=16)

            if os.name != "nt":
                hardlink_file = root / "state_hardlink.json"
                os.link(regular, hardlink_file)
                with self.assertRaises(OSError):
                    dm._read_regular_file_bytes(hardlink_file, max_bytes=16)


if __name__ == "__main__":
    unittest.main()

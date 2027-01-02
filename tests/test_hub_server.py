"""Consolidated Hub HTTP server, LAN TLS, auth, proxy isolation, and live UI closure tests."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack, closing, contextmanager
import base64
import hashlib
import http.client
import http.cookiejar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import logging
import os
import re
import shlex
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

from hub import deploy as deploy_mod
from shared.plugin_runtime import log_utils
from hub.deploy import _deploy_lock
from hub.installer import HubError, HubInstaller
from hub.native_entry import hub_log_settings_path, page_request, plugin_socket_path
from shared.plugin_runtime.notification_reporter import HubNotificationReporter
from hub.lan_auth import (
    BoundedRevocationStore,
    LanAuthManager,
    LoginRateLimiter,
)
from shared.plugin_runtime.security import (
    DataPoolSandbox,
    SecurityBoundaryError,
    ZeroTrustPluginHTTPServer,
    ZeroTrustPluginRequestHandler,
    atomic_write_private_json,
    load_native_access_and_proxy_token,
    read_private_json,
    read_regular_file_bytes,
)
from hub.server import (
    DEFAULT_LAN_TLS_HOST,
    DEFAULT_LAN_TLS_PORT,
    HubRequestHandler,
    HubUnixWebServer,
    HubWebServer,
    create_lan_ssl_context,
    ensure_lan_tls_certificate,
    prepare_unix_socket_path,
    resolve_socket_gid,
)
from hub.services import cloudsync_service, dockerctl_service, download_service, webdav_service
from hub.services.cloudsync_service import CloudProviderError, CloudSyncBackend, CloudSyncHTTPServer
from hub.services.dockerctl_service import DockerCtlBackend, DockerCtlHTTPServer
from hub.services.download_service import DownloadBackend, DownloadHTTPServer
from hub.services.pcbackup_service import PcBackupBackend, PcBackupHTTPServer
from hub.services.webdav_service import WebdavBackend, WebdavHTTPServer
from hub.version import HUB_VERSION
from tests._helpers import (
    build_sample_catalog,
    full_catalog_fixture,
    start_test_server,
    FakeClock,
    REPO_ROOT,
    json_request,
)


def _raw_http_get(port: int, path: str, header_lines: list[tuple[str, str]]) -> int:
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


class _SlowGateHandler(ZeroTrustPluginRequestHandler):
    gate_entered = threading.Event()
    release_gate = threading.Event()
    active_count = 0
    count_lock = threading.Lock()

    def handle_api_get(self, base_prefix: str, sub_path: str, query: str) -> None:
        if sub_path == "/api/ping":
            if self._require_auth() is not None:
                self._send_json(200, {"ok": True})
            return
        if sub_path == "/api/hold":
            with _SlowGateHandler.count_lock:
                _SlowGateHandler.active_count += 1
                if _SlowGateHandler.active_count >= 2:
                    _SlowGateHandler.gate_entered.set()
            _SlowGateHandler.release_gate.wait(timeout=5.0)
            self._send_json(200, {"ok": True})
            return
        super().handle_api_get(base_prefix, sub_path, query)


class _LoopbackCloudGateway:
    def verify_and_start_device_auth(self, provider_id: str, app_id: str) -> dict[str, str | int]:
        if not app_id or "invalid" in app_id:
            raise CloudProviderError("invalid_app_id", "invalid app id")
        return {"qrCodeToken": f"{provider_id}-tok-1", "qrUrl": f"https://example.invalid/qr/{provider_id}", "expiresInSec": 300}

    def poll_device_auth(self, provider_id: str, app_id: str, qr_code_token: str) -> dict[str, str]:
        return {"status": "pending"}

    def probe_account_health(self, provider_id: str, app_id: str, access_token: str) -> dict[str, bool]:
        return {"ok": True}


@contextmanager
def _installed_service(installer: HubInstaller, work: Path, pid: str):
    state = json.loads((installer.state_dir / f"{pid}.json").read_text(encoding="utf-8"))
    manifest = state["manifest"]
    release = installer.root / manifest["paths"]["releaseRoot"].lstrip("/")
    unit = (installer.root / "etc/systemd/system" / manifest["service"]).read_text(encoding="utf-8")
    cmd = shlex.split(re.search(r"^ExecStart=(.+)$", unit, re.M)[1])  # type: ignore[index]
    cmd = [arg.replace(manifest["paths"]["releaseRoot"], str(release)) for arg in cmd]
    sock = str(work / pid / "http.sock")
    cmd[cmd.index("--unix-socket") + 1] = sock
    cmd[cmd.index("--socket-group") + 1] = str(os.getgid())
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        probe_port = reservation.getsockname()[1]
    if "--port" in cmd:
        cmd[cmd.index("--port") + 1] = str(probe_port)
    else:
        cmd.extend(["--port", str(probe_port)])
    cmd.extend(["--state-dir", str(work / pid / "state"), "--pool-mount", str(work / "pool")])
    if pid == "dockerctl":
        cmd.extend(["--compose-dir", str(work / pid / "compose")])
    env = os.environ.copy()
    for key, value in re.findall(r"^Environment=(\w+)=(.+)$", unit, re.M):
        env[key] = value.replace(manifest["paths"]["releaseRoot"], str(release))
    with subprocess.Popen([sys.executable, "-I", *cmd[1:]], env=env, cwd=work, stderr=subprocess.PIPE, text=True) as child:
        try:
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                if child.poll() is not None:
                    raise AssertionError(child.stderr.read() if child.stderr else "exited")
                try:
                    if _raw_http_get(probe_port, "/healthz", []) == 200:
                        break
                except OSError:
                    time.sleep(0.05)
            orig_sock_path = plugin_socket_path
            def _patched_sock_path(app_id: str, app_manifest=None) -> str:
                return sock if app_id == pid else orig_sock_path(app_id, app_manifest)
            with (
                patch("hub.native_entry.plugin_socket_path", side_effect=_patched_sock_path),
                patch("hub.server.plugin_socket_path", side_effect=_patched_sock_path),
            ):
                yield
        finally:
            child.terminate()
            child.wait(timeout=10)


class HubServerTest(unittest.TestCase):
    _full_catalog_dir: Path
    _full_pub_key: Path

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

    @classmethod
    def setUpClass(cls) -> None:
        cls._full_catalog_dir, cls._full_pub_key, _ = full_catalog_fixture()

    def test_data_pool_sandbox_paths_spaces_mount_readiness_and_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "nas/pool0"
            (pool / "u10001/data/FamilyPhotos").mkdir(parents=True)
            (pool / "u10001/bak/ReplicaSet").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount=pool, owner_id="u10001")

            self.assertEqual(sandbox.list_directories(), ["/nas/pool0/u10001/data", "/nas/pool0/u10001/data/FamilyPhotos"])
            logical, host_path = sandbox.normalize_logical_and_host_path("/nas/pool0/10001/data/CustomVault")
            self.assertEqual(logical, "/nas/pool0/u10001/data/CustomVault")
            self.assertTrue(str(host_path).startswith(str(sandbox.data_root)))

            # /bak RAID1 dir, traversal, control chars, and whitespace segments denied
            for bad in (
                "/nas/pool0/u10001/bak/ReplicaSet", "/etc/passwd", "/nas/pool0/u10001/data/../../../etc/shadow",
                "/nas/pool0/u10002/data/Photos", r"D:\Work", "/nas/pool0/u10001/data/bad\x00n",
                "/nas/pool0/u10001/data/bad\x7fdir", " /nas/pool0/u10001/data/Photos", "/nas/pool0/u10001/data/   ",
            ):
                with self.assertRaises(SecurityBoundaryError, msg=bad):
                    sandbox.normalize_logical_and_host_path(bad)

            # Cross-platform valid folder names succeed while Windows/Linux invalid names fail closed
            for ok_sub in ("My Photos", "Config", "NULL", "COM10", "v1.0", "NUL 2", "中" * 85):
                created_ok = sandbox.create_subdirectory("/nas/pool0/u10001/data", ok_sub)
                self.assertEqual(created_ok, f"/nas/pool0/u10001/data/{ok_sub}")
            for bad_sub in (
                "",
                "   ",
                ".",
                "..",
                ".hidden",
                "/sub",
                r"a\b",
                "bad\x7fsub",
                " Photos",
                "Photos ",
                "foo.",
                "a<b",
                "a>b",
                "a:b",
                'a"b',
                "a|b",
                "a?b",
                "a*b",
                "NUL",
                "nul.txt",
                "CON",
                "con.log",
                "PRN",
                "AUX",
                "CON .bak",
                "COM0",
                "COM1",
                "LPT9",
                "COM¹",
                "LPT³",
                "bad\u200bname",
                "bad\u202ename",
                "\ufeffbom",
                "bad\u0085ctl",
                "a" * 121,
                "中" * 86,
            ):
                with self.assertRaises(SecurityBoundaryError, msg=repr(bad_sub)) as ctx_bad_sub:
                    sandbox.create_subdirectory("/nas/pool0/u10001/data", bad_sub)
                self.assertEqual((ctx_bad_sub.exception.code, ctx_bad_sub.exception.status), ("INVALID_SUBFOLDER_NAME", 400))

            for internal_sub in (".xiaomi-plugin-hub-staging", ".xiaomi-pcbackup-staging"):
                with self.assertRaises(SecurityBoundaryError, msg=internal_sub) as ctx_int:
                    sandbox.create_subdirectory("/nas/pool0/u10001/data", internal_sub)
                self.assertEqual((ctx_int.exception.code, ctx_int.exception.status), ("RESERVED_INTERNAL_DIR_DENIED", 400))

            # Case-insensitive sibling conflict rejected while exact existing directory stays idempotent
            with self.assertRaises(SecurityBoundaryError) as ctx_case:
                sandbox.create_subdirectory("/nas/pool0/u10001/data", "familyphotos")
            self.assertEqual((ctx_case.exception.code, ctx_case.exception.status), ("SUBFOLDER_CASE_CONFLICT", 409))
            self.assertEqual(sandbox.create_subdirectory("/nas/pool0/u10001/data", "FamilyPhotos"), "/nas/pool0/u10001/data/FamilyPhotos")

            # ensure_host_dir validates new segments atomically, keeps legacy dirs working, and allows Docker opt-out
            with self.assertRaises(SecurityBoundaryError) as ctx_atomic:
                sandbox.ensure_host_dir("/nas/pool0/u10001/data/ValidNew/NUL")
            self.assertEqual((ctx_atomic.exception.code, ctx_atomic.exception.status), ("INVALID_SUBFOLDER_NAME", 400))
            self.assertFalse((pool / "u10001/data/ValidNew").exists())
            (pool / "u10001/data/ LegacySpace").mkdir()
            self.assertEqual(
                sandbox.ensure_host_dir("/nas/pool0/u10001/data/ LegacySpace")[0],
                "/nas/pool0/u10001/data/ LegacySpace",
            )
            self.assertEqual(
                sandbox.ensure_host_dir("/nas/pool0/u10001/data/app/.config", validate_new_segments=False)[0],
                "/nas/pool0/u10001/data/app/.config",
            )

            # Simulate Windows device-name resolution & NTFS case-folding guards
            with patch.object(os, "name", "nt"):
                with self.assertRaises(SecurityBoundaryError) as ctx_nt_nul:
                    sandbox.normalize_logical_and_host_path("/nas/pool0/u10001/data/NUL")
                self.assertEqual((ctx_nt_nul.exception.code, ctx_nt_nul.exception.status), ("INVALID_SUBFOLDER_NAME", 400))

            orig_resolve, orig_lstat = Path.resolve, os.lstat

            def _ntfs_fold_resolve(path_self: Path, strict: bool = False) -> Path:
                if path_self.name == "familyphotos":
                    return orig_resolve(path_self.with_name("FamilyPhotos"), strict=strict)
                return orig_resolve(path_self, strict=strict)

            def _ntfs_fold_lstat(path_arg: Any, *args: Any, **kwargs: Any) -> os.stat_result:
                p_arg = Path(os.fspath(path_arg))
                if p_arg.name == "familyphotos":
                    return orig_lstat(p_arg.with_name("FamilyPhotos"), *args, **kwargs)
                return orig_lstat(path_arg, *args, **kwargs)

            with patch.object(Path, "resolve", _ntfs_fold_resolve), patch("os.lstat", side_effect=_ntfs_fold_lstat):
                with self.assertRaises(SecurityBoundaryError) as ctx_ntfs_case:
                    sandbox.ensure_host_dir("/nas/pool0/u10001/data/familyphotos")
                self.assertEqual((ctx_ntfs_case.exception.code, ctx_ntfs_case.exception.status), ("SUBFOLDER_CASE_CONFLICT", 409))

            # Pool readiness / mount checks fail closed without creating dirs
            strict_missing = DataPoolSandbox(pool_mount=root / "absent-pool", owner_id="u10001", require_ready=True)
            with self.assertRaises(SecurityBoundaryError) as ctx_m:
                strict_missing.ensure_host_dir("/nas/pool0/u10001/data/Photos")
            self.assertEqual((ctx_m.exception.code, ctx_m.exception.status), ("DATA_POOL_NOT_READY", 503))

            unmounted_stub = root / "unmounted-stub"
            unmounted_stub.mkdir()
            with self.assertRaises(SecurityBoundaryError) as ctx_u:
                DataPoolSandbox(pool_mount=unmounted_stub, owner_id="u10001", require_ready=True, require_mount=True, mount_checker=lambda _: False).ensure_host_dir("/nas/pool0/u10001/data/Photos")
            self.assertEqual(ctx_u.exception.code, "DATA_POOL_NOT_READY")

            with self.assertRaises(SecurityBoundaryError) as ctx_s:
                sandbox.require_existing_host_dir("/nas/pool0/u10001/data/RenamedAway")
            self.assertEqual((ctx_s.exception.code, ctx_s.exception.status), ("SOURCE_DIR_MISSING", 409))

            outside = root / "outside"
            outside.mkdir()
            try:
                (pool / "u10001/data/SymDir").symlink_to(outside, target_is_directory=True)
                can_symlink = True
            except OSError:
                can_symlink = False
            if can_symlink:
                self.assertNotIn("/nas/pool0/u10001/data/SymDir", sandbox.list_directories())

    def test_private_json_io_permissions_corrupted_fail_closed_and_symlink_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / "priv/config.json"
            atomic_write_private_json(cfg, {"ok": True})
            self.assertEqual(json.loads(read_regular_file_bytes(cfg).decode("utf-8")), {"ok": True})
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(cfg.stat().st_mode), 0o600)

            for raw_bad in (b"{broken", b"\xff\xfe{}"):
                bf = root / "bad.json"
                bf.write_bytes(raw_bad)
                with self.assertRaises(SecurityBoundaryError) as ctx_j:
                    read_private_json(bf)
                self.assertEqual(ctx_j.exception.code, "CORRUPTED_STATE_JSON")

            sym_file = root / "priv/sym.json"
            try:
                sym_file.symlink_to(cfg)
                can_symlink = True
            except OSError:
                can_symlink = False
            if can_symlink:
                with self.assertRaises(SecurityBoundaryError):
                    read_regular_file_bytes(sym_file)

    def test_lan_auth_custom_password_persistence_spaces_and_pbkdf2_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            boot_secret = "bootstrap-secret-token-long-enough"
            nas_root = Path(tmp) / "nas"
            inst = HubInstaller(self._full_catalog_dir, self._full_pub_key, "u10001", root=nas_root, execute_system=False)
            srv1 = HubWebServer(("127.0.0.1", 0), installer=inst, trusted_proxy=False, session_signing_key=b"fixed-32-byte-session-signing-key!!")
            try:
                srv1.lan_auth.reset_password("  OwnerPass#2026!  ")
                srv1.revocation_store.revoke("rev-jti-1", 2_000_000_000)
            finally:
                srv1.server_close()

            inst2 = HubInstaller(self._full_catalog_dir, self._full_pub_key, "u10001", root=nas_root, execute_system=False)
            self.assertEqual(inst2.restore_managed()["restored"], [])
            srv2 = HubWebServer(("127.0.0.1", 0), installer=inst2, trusted_proxy=False, session_signing_key=b"fixed-32-byte-session-signing-key!!")
            try:
                self.assertFalse(srv2.lan_auth.authenticate_login(boot_secret)[0])
                self.assertFalse(srv2.lan_auth.authenticate_login("OwnerPass#2026!")[0])
                self.assertTrue(srv2.lan_auth.authenticate_login("  OwnerPass#2026!  ")[0])
                self.assertTrue(srv2.revocation_store.is_revoked("rev-jti-1"))

                active, peak, lock = 0, 0, threading.Lock()
                orig_pbkdf2 = hashlib.pbkdf2_hmac
                def _tracked(*a: Any, **kw: Any) -> bytes:
                    nonlocal active, peak
                    with lock:
                        active += 1
                        peak = max(peak, active)
                    try:
                        time.sleep(0.03)
                        return orig_pbkdf2(*a, **kw)
                    finally:
                        with lock:
                            active -= 1
                with patch("hub.lan_auth.hashlib.pbkdf2_hmac", side_effect=_tracked):
                    ts = [threading.Thread(target=lambda: srv2.lan_auth.authenticate_login("  OwnerPass#2026!  "), daemon=True) for _ in range(6)]
                    for t in ts:
                        t.start()
                    for t in ts:
                        t.join(timeout=5.0)
                self.assertLessEqual(peak, LanAuthManager.MAX_CONCURRENT_PBKDF2)
            finally:
                srv2.server_close()

    def test_invalid_password_record_requires_setup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            auth_f = Path(tmp) / "lan-auth.json"
            init_mgr = LanAuthManager(auth_f)
            init_mgr.reset_password("  OwnerPass#2026!  ")
            record = json.loads(auth_f.read_text(encoding="utf-8"))
            damaged_hash = ("1" if record["passwordHashHex"][0] == "0" else "0") + record["passwordHashHex"][1:]
            for bad_doc in (
                json.dumps({**record, "unexpectedLegacyField": True}).encode("utf-8"),
                json.dumps({**record, "passwordHashHex": damaged_hash}).encode("utf-8"),
                json.dumps({"passwordHashHex": "aa" * 32, "passwordSaltHex": None}).encode("utf-8"),
                json.dumps({"sessionEpoch": 0}).encode("utf-8"),
                b"{truncated",
            ):
                auth_f.write_bytes(bad_doc)
                mgr = LanAuthManager(auth_f)
                self.assertEqual(mgr.authenticate_login("  OwnerPass#2026!  "), (False, "PASSWORD_RESET_REQUIRED"))
            del record["recordSha256"]
            auth_f.write_text(json.dumps(record), encoding="utf-8")
            self.assertTrue(LanAuthManager(auth_f).authenticate_login("  OwnerPass#2026!  ")[0])
            with patch("hub.lan_auth.read_regular_file_bytes", side_effect=PermissionError):
                with self.assertRaises(SecurityBoundaryError) as denied:
                    LanAuthManager(auth_f)
                self.assertEqual(denied.exception.code, "AUTH_CONFIG_UNAVAILABLE")

    def test_missing_and_damaged_password_only_allow_lan_setup_until_saved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            inst = HubInstaller(self._full_catalog_dir, self._full_pub_key, "u10001", root=Path(tmp), execute_system=False)
            with HubWebServer(("127.0.0.1", 0), inst, trusted_proxy=False) as srv:
                start_test_server(srv)
                base = f"http://127.0.0.1:{srv.server_port}"
                password = "first-local-owner-password"
                previous_headers = {}
                try:
                    for source in ("missing", "damaged"):
                        if source == "damaged":
                            (inst.security_state_dir / "lan-auth.json").write_bytes(b"{invalid")
                        with urllib.request.urlopen(base, timeout=5) as response:
                            html = response.read().decode("utf-8")
                        setup = {
                            "X-Hub-Session": re.search(r'name="session-token" content="([^"]+)"', html)[1],
                            "X-CSRF-Token": re.search(r'name="csrf-token" content="([^"]+)"', html)[1],
                        }
                        def call(path, body=None, headers=setup):
                            return json_request(urllib.request.urlopen, base + path, body, headers=headers)

                        self.assertEqual(call("/api/catalog")[1]["errorCode"], "PASSWORD_RESET_REQUIRED")
                        self.assertEqual(call("/api/install", {"id": "devicemanager"})[0], 403)
                        self.assertEqual(call("/apps/pcbackup/api/status")[0], 403)
                        reset = {"newPassword": password, "confirmPassword": password}
                        self.assertEqual(call("/api/auth/password", reset, {"X-Hub-Session": setup["X-Hub-Session"]})[0], 403)
                        self.assertEqual(call("/api/auth/password", {**reset, "confirmPassword": "different"})[0], 400)
                        with patch("hub.lan_auth.atomic_write_private_json", side_effect=OSError("ENOSPC")):
                            self.assertEqual(call("/api/auth/password", reset)[0], 503)
                        self.assertEqual(call("/api/catalog")[0], 403)
                        status, access, _ = call("/api/auth/password", reset)
                        self.assertEqual(status, 200)
                        self.assertEqual(call("/api/auth/password", reset)[0], 401)
                        self.assertEqual(call("/api/catalog", headers=previous_headers)[0], 401)
                        previous_headers = {"X-Hub-Session": access["sessionToken"], "X-CSRF-Token": access["csrfToken"]}
                        self.assertEqual(call("/api/catalog", headers=previous_headers)[0], 200)
                finally:
                    srv.shutdown()

    def test_auth_security_refreshes_from_disk_after_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            valid_file = work / "valid-lan-auth.json"
            LanAuthManager(valid_file).reset_password("backup-owner-pass-2026")
            valid_bytes = valid_file.read_bytes()

            inst = HubInstaller(self._full_catalog_dir, self._full_pub_key, "u10001", root=work / "nas", execute_system=False)
            auth_file = inst.security_state_dir / "lan-auth.json"
            auth_file.parent.mkdir(parents=True, exist_ok=True)
            auth_file.write_bytes(b"{invalid")
            if os.name == "posix":
                os.chmod(auth_file, 0o600)

            app_srv = HubWebServer(
                ("127.0.0.1", 0),
                installer=inst,
                admin_users={"u10001"},
                trusted_proxy=True,
                cgi_proxy_token="hub-cgi-tok",
            )
            start_test_server(app_srv)
            try:
                base = f"http://127.0.0.1:{app_srv.server_address[1]}/plugin/u10001/pluginhub"
                app_hdrs = {"X-Xiaomi-Authenticated-User": "u10001", "X-Xiaomi-Proxy-Token": "hub-cgi-tok"}

                def _fetch_session() -> str:
                    with urllib.request.urlopen(
                        urllib.request.Request(f"{base}/index.html", headers=app_hdrs),
                        timeout=5,
                    ) as resp:
                        html = resp.read().decode("utf-8")
                    match = re.search(r'name="session-token" content="([^"]+)"', html)
                    self.assertIsNotNone(match)
                    return match.group(1)  # type: ignore[union-attr]

                sess = _fetch_session()
                st_bad, doc_bad, _ = json_request(
                    urllib.request.urlopen,
                    f"{base}/api/auth/security",
                    headers={**app_hdrs, "X-Hub-Session": sess},
                )
                self.assertEqual(st_bad, 200)
                self.assertEqual(doc_bad["ok"], True)
                self.assertEqual(doc_bad["customPasswordConfigured"], False)
                self.assertEqual(doc_bad["corrupted"], True)
                self.assertNotIn("sessionToken", doc_bad)

                auth_file.write_bytes(valid_bytes)
                if os.name == "posix":
                    os.chmod(auth_file, 0o600)
                st_ok, doc_ok, ok_hdrs = json_request(
                    urllib.request.urlopen,
                    f"{base}/api/auth/security",
                    headers={**app_hdrs, "X-Hub-Session": sess},
                )
                self.assertEqual(st_ok, 200)
                self.assertEqual(doc_ok["ok"], True)
                self.assertEqual(doc_ok["customPasswordConfigured"], True)
                self.assertNotIn("corrupted", doc_ok)
                rotated_sess = doc_ok.get("sessionToken")
                rotated_csrf = doc_ok.get("csrfToken")
                self.assertTrue(isinstance(rotated_sess, str) and bool(rotated_sess))
                self.assertTrue(isinstance(rotated_csrf, str) and bool(rotated_csrf))
                self.assertNotEqual(rotated_sess, sess)
                self.assertIn("Set-Cookie", ok_hdrs)

                self.assertEqual(
                    json_request(
                        urllib.request.urlopen,
                        f"{base}/api/catalog",
                        headers={**app_hdrs, "X-Hub-Session": sess},
                    )[0],
                    401,
                )
                self.assertEqual(
                    json_request(
                        urllib.request.urlopen,
                        f"{base}/api/catalog",
                        headers={**app_hdrs, "X-Hub-Session": rotated_sess},
                    )[0],
                    200,
                )

                with patch("hub.lan_auth.read_regular_file_bytes", side_effect=PermissionError):
                    st_err, doc_err, _ = json_request(
                        urllib.request.urlopen,
                        f"{base}/api/auth/security",
                        headers={**app_hdrs, "X-Hub-Session": rotated_sess},
                    )
                self.assertEqual((st_err, doc_err.get("errorCode")), (503, "AUTH_CONFIG_UNAVAILABLE"))

                # LAN direct sessions must NOT auto-rotate when lan-auth.json changes on disk.
                lan_srv = HubWebServer(("127.0.0.1", 0), installer=inst, admin_users={"u10001"}, trusted_proxy=False)
                start_test_server(lan_srv)
                try:
                    lbase = f"http://127.0.0.1:{lan_srv.server_address[1]}/plugin/u10001/pluginhub"
                    st_login, lan_auth, _ = json_request(
                        urllib.request.urlopen,
                        f"{lbase}/api/auth/login",
                        {"userId": "u10001", "password": "backup-owner-pass-2026"},
                    )
                    self.assertEqual(st_login, 200)
                    alt_file = work / "alt-lan-auth.json"
                    LanAuthManager(alt_file).reset_password("rotated-owner-pass-2026")
                    auth_file.write_bytes(alt_file.read_bytes())
                    if os.name == "posix":
                        os.chmod(auth_file, 0o600)
                    st_lan, doc_lan, hdrs_lan = json_request(
                        urllib.request.urlopen,
                        f"{lbase}/api/auth/security",
                        headers={"X-Hub-Session": lan_auth["sessionToken"]},
                    )
                    self.assertEqual(st_lan, 200)
                    self.assertEqual(doc_lan, {"ok": True, "customPasswordConfigured": True})
                    self.assertNotIn("sessionToken", doc_lan)
                    self.assertNotIn("csrfToken", doc_lan)
                    self.assertIsNone(hdrs_lan.get("Set-Cookie"))
                finally:
                    lan_srv.shutdown()
                    lan_srv.server_close()
            finally:
                app_srv.shutdown()
                app_srv.server_close()

    def test_bounded_revocation_store_overflow_epoch_and_persist_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clock = FakeClock(boottime=600.0)
            store = BoundedRevocationStore(max_entries=3, backing_file=Path(tmp) / "rev.json", wall_clock=clock.wall)
            for idx in range(4):
                store.revoke(f"t-{idx}", 2_000_000_000 + idx)
            self.assertEqual(store.epoch, 1)
            with patch("hub.lan_auth.atomic_write_private_json", side_effect=OSError("ENOSPC")):
                with self.assertRaises(SecurityBoundaryError) as ctx_r:
                    store.revoke("t-fail", 2_000_000_100)
                self.assertEqual((ctx_r.exception.code, ctx_r.exception.status), ("REVOCATION_PERSIST_FAILED", 503))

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

    def test_login_rate_limiter_ignores_missing_password_and_uses_peer_address(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            inst = HubInstaller(self._full_catalog_dir, self._full_pub_key, "u10001", root=Path(tmp) / "nas", execute_system=False)
            secret = "rate-limiter-password-2026"
            lan_srv = HubWebServer(("127.0.0.1", 0), installer=inst, trusted_proxy=False)
            lan_srv.login_limiter = LoginRateLimiter(max_failures=5, window_sec=60.0, clock=FakeClock(1000.0))
            start_test_server(lan_srv)
            try:
                base = f"http://127.0.0.1:{lan_srv.server_address[1]}"
                self.assertEqual(json_request(urllib.request.urlopen, f"{base}/api/auth/login", {"userId": "u10001", "password": secret, "extra": 1})[0], 400)
                for _ in range(6):
                    self.assertEqual(json_request(urllib.request.urlopen, f"{base}/api/auth/login", {"userId": "u10001", "password": secret})[0], 403)
                lan_srv.lan_auth.reset_password(secret)
                self.assertEqual(json_request(urllib.request.urlopen, f"{base}/api/auth/login", {"userId": "u10001", "password": secret})[0], 200)
                for _ in range(5):
                    self.assertEqual(json_request(urllib.request.urlopen, f"{base}/api/auth/login", {"userId": "u10001", "password": "wrong"}, headers={"X-Real-IP": "192.168.31.88"})[0], 401)
                self.assertEqual(json_request(urllib.request.urlopen, f"{base}/api/auth/login", {"userId": "u10001", "password": secret}, headers={"X-Real-IP": "10.99.88.77"})[0], 429)
            finally:
                lan_srv.shutdown()
                lan_srv.server_close()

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
                (dockerctl_service, "DockerCtlHTTPServer", lambda: dockerctl_service.run_dockerctl_cli(["--host", "127.0.0.1", "--port", "0", "--unix-socket", "", "--user-id", "u10001", "--ui-dir", str(ui_dir), "--state-dir", str(root / "dk"), "--compose-dir", str(root / "dkc"), "--pool-mount", str(pool_dir), "--native-access-file", str(na_file), "--proxy-token-file", str(pt_file)])),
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

    def test_log_settings_owner_auth_validation_and_restart_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inst = HubInstaller(self._full_catalog_dir, self._full_pub_key, "u10001", root=root, execute_system=False)
            srv = HubWebServer(("127.0.0.1", 0), installer=inst, admin_users={"u10001"})
            secret = "owner-log-settings-password"
            srv.lan_auth.reset_password(secret)
            start_test_server(srv)
            try:
                base = f"http://127.0.0.1:{srv.server_address[1]}/plugin/u10001/pluginhub"
                opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())).open
                url = f"{base}/api/log-settings"
                self.assertEqual(json_request(opener, url)[0], 401)
                status, auth, _ = json_request(
                    opener, f"{base}/api/auth/login", {"userId": "u10001", "password": secret})
                self.assertEqual(status, 200)
                headers = {"X-Hub-Session": auth["sessionToken"], "X-CSRF-Token": auth["csrfToken"]}
                self.assertEqual(json_request(opener, url, headers=headers)[1]["settings"],
                                 {"level": "INFO", "maxFileMiB": 1})
                updated = {"level": "DEBUG", "maxFileMiB": 3}
                self.assertEqual(json_request(opener, url, updated, headers={"X-Hub-Session": auth["sessionToken"]})[0], 403)
                for invalid in (
                    {"level": "TRACE", "maxFileMiB": 1}, {"level": "DEBUG", "maxFileMiB": True},
                    {"level": "DEBUG", "maxFileMiB": 9}, {"level": "DEBUG", "maxFileMiB": 1, "path": "/tmp"},
                ):
                    self.assertEqual(json_request(opener, url, invalid, headers=headers)[0], 400)
                self.assertFalse(hub_log_settings_path(root).exists())
                status, payload, _ = json_request(opener, url, updated, headers=headers)
                self.assertEqual(status, 200)
                self.assertEqual(payload["settings"], updated)
                self.assertEqual(srv.logger.level, logging.DEBUG)
                self.assertEqual(payload["limits"], {"minFileMiB": 1, "maxFileMiB": 8})
                self.assertEqual(json_request(opener, url, headers=headers)[1]["settings"], updated)
                self.assertEqual(log_utils.read_log_settings(hub_log_settings_path(root), strict=True), updated)
                if os.name == "posix":
                    self.assertEqual(hub_log_settings_path(root).stat().st_mode & 0o777, 0o600)
            finally:
                srv.shutdown()
                srv.server_close()
            restored = log_utils.configure_service_logger(
                "hub", root=root, default_log_dir=root / "data/plugin/plugin-hub/logs",
                settings_path=hub_log_settings_path(root))
            self.assertEqual(restored.level, logging.DEBUG)
            log_utils._close_handlers(restored)

    def test_hub_web_server_lan_login_csrf_revocation_and_app_proxy_origin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            nas_root = Path(tmp) / "nas-root"
            inst = HubInstaller(self._full_catalog_dir, self._full_pub_key, "u10001", root=nas_root, execute_system=False)
            secret = "owner-password-999-long"
            lan_srv = HubWebServer(("127.0.0.1", 0), installer=inst, admin_users={"u10001"})
            lan_srv.lan_auth.reset_password(secret)
            app_srv = HubWebServer(("127.0.0.1", 0), installer=inst, admin_users={"u10001"}, trusted_proxy=True, cgi_proxy_token="hub-cgi-tok")
            start_test_server(lan_srv)
            start_test_server(app_srv)
            try:
                with self.subTest("lan_login_csrf_install_uninstall_and_logout_revocation"):
                    lbase = f"http://127.0.0.1:{lan_srv.server_address[1]}/plugin/u10001/pluginhub"
                    open_fn = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())).open
                    self.assertEqual(json_request(open_fn, f"{lbase}/api/catalog")[0], 401)
                    self.assertEqual(json_request(open_fn, f"{lbase}/api/hub-update")[0], 401)
                    self.assertEqual(json_request(open_fn, f"{lbase}/api/auth/login", {"userId": "u10001", "token": secret})[0], 400)
                    self.assertEqual(json_request(open_fn, f"{lbase}/api/auth/login", {"userId": "u10002", "password": secret})[0], 403)
                    self.assertEqual(json_request(open_fn, f"{lbase}/api/auth/login", {"userId": "u10001", "password": secret}, headers={"Origin": "file://", "Sec-Fetch-Site": "cross-site"})[0], 403)
                    st_l, auth, l_hdrs = json_request(open_fn, f"{lbase}/api/auth/login", {"userId": "u10001", "password": secret})
                    self.assertEqual(st_l, 200)
                    self.assertIn("; Secure", l_hdrs.get("Set-Cookie", ""))
                    hdrs = {"X-Hub-Session": auth["sessionToken"], "X-CSRF-Token": auth["csrfToken"]}
                    update_url = f"{lbase}/api/hub-update"
                    self.assertEqual(json_request(open_fn, update_url, headers=hdrs)[1]["currentVersion"], HUB_VERSION)
                    self.assertEqual(json_request(open_fn, f"{update_url}/check", {}, headers=hdrs)[0], 404)
                    self.assertEqual(json_request(open_fn, f"{update_url}/install", {"version": "99.0.0"}, headers=hdrs)[0], 404)
                    self.assertEqual(json_request(open_fn, f"{lbase}/api/install", {"id": "devicemanager"}, headers={"X-Hub-Session": auth["sessionToken"]})[0], 403)
                    with _deploy_lock(nas_root):
                        status, conflict, _ = json_request(open_fn, f"{lbase}/api/install", {"id": "devicemanager"}, headers=hdrs)
                        self.assertEqual((status, conflict["errorCode"]), (409, "DEPLOY_LOCKED"))
                    self.assertEqual(json_request(open_fn, f"{lbase}/api/install", {"id": "devicemanager"}, headers=hdrs)[0], 200)
                    self.assertEqual(json_request(open_fn, f"{lbase}/api/uninstall", {"id": "devicemanager"}, headers=hdrs)[0], 200)
                    anchor = inst.hub_root / "trusted-repository-public.pem"
                    anchor.write_bytes(self._full_pub_key.read_bytes())
                    with (
                        patch("hub.updater._stable_release", return_value=({"version": "99.0.0"}, "fixture", "d" * 64)),
                        patch.object(lan_srv.hub_updater, "_start_update_service") as start,
                        patch.object(lan_srv.hub_updater, "_update_unit_active", side_effect=lambda: start.called),
                    ):
                        check_st, check_doc, _ = json_request(open_fn, f"{lbase}/api/updates/check", {"target": "hub"}, headers=hdrs)
                        self.assertEqual((check_st, check_doc["checkOutcome"]["kind"]), (200, "update_available"))
                        self.assertEqual(json_request(open_fn, f"{lbase}/api/updates/batch/start", {"targets": ["hub"]}, headers={"X-Hub-Session": auth["sessionToken"]})[0], 403)
                        self.assertEqual(json_request(open_fn, f"{lbase}/api/updates/batch/start", {"targets": ["hub"], "url": "other"}, headers=hdrs)[0], 400)
                        start.assert_not_called()
                        status, batch_doc, _ = json_request(open_fn, f"{lbase}/api/updates/batch/start", {"targets": ["hub"]}, headers=hdrs)
                        self.assertEqual((status, batch_doc["batch"]["status"], batch_doc["hub"]["status"]), (202, "waiting_hub_restart", "installing"))
                        start.assert_called_once_with()
                        assert lan_srv.update_center is not None
                        lan_srv.update_center.stop()
                    lan_srv.revocation_store.revoke("1.u10001.exp", 1)
                    self.assertEqual(json_request(open_fn, f"{lbase}/api/auth/logout", {}, headers=hdrs)[0], 200)
                    self.assertTrue(lan_srv.revocation_store.is_revoked(auth["sessionToken"]))
                    self.assertEqual(json_request(open_fn, f"{lbase}/api/catalog", headers={"X-Hub-Session": auth["sessionToken"]})[0], 401)

                with self.subTest("app_proxy_permits_file_origin_with_csrf"):
                    ahport = app_srv.server_address[1]
                    conn = http.client.HTTPConnection("127.0.0.1", ahport, timeout=5)
                    try:
                        app_hdrs = {"X-Xiaomi-Authenticated-User": "u10001", "X-Xiaomi-Proxy-Token": "hub-cgi-tok"}
                        conn.request("GET", "/plugin/10001/pluginhub/index.html", headers=app_hdrs)
                        ah_resp = conn.getresponse()
                        ah_csp = ah_resp.getheader("Content-Security-Policy", "")
                        self.assertIn("media-src 'self' blob:", ah_csp)
                        self.assertIn("script-src 'self'", ah_csp)
                        ah_html = ah_resp.read().decode("utf-8")
                        ah_csrf = re.search(r'name="csrf-token" content="([^"]+)"', ah_html).group(1)  # type: ignore[union-attr]
                        ah_sess = re.search(r'name="session-token" content="([^"]+)"', ah_html).group(1)  # type: ignore[union-attr]
                        conn.request("POST", "/plugin/10001/pluginhub/api/auth/logout", body=b"{}", headers={**app_hdrs, "Host": f"127.0.0.1:{ahport}", "Origin": "file://", "Sec-Fetch-Site": "cross-site", "Content-Type": "application/json", "X-Hub-Session": ah_sess, "X-CSRF-Token": ah_csrf})
                        self.assertEqual(conn.getresponse().status, 200)
                    finally:
                        conn.close()
            finally:
                lan_srv.shutdown(); lan_srv.server_close()
                app_srv.shutdown(); app_srv.server_close()

    @staticmethod
    def _start_managed_plugin_server(
        stack: ExitStack,
        *,
        make_backend: Callable[[Any], Any],
        make_server: Callable[[Any], Any],
        make_reporter: Callable[[], Any] | None = None,
        starter: Callable[[Any], Any] = start_test_server,
    ) -> Any:
        reporter = None
        if make_reporter is not None:
            reporter = make_reporter()
            stack.callback(reporter.close, timeout=2.0)
        backend = make_backend(reporter)
        close_fn = getattr(backend, "close", None)
        if callable(close_fn):
            stack.callback(close_fn)
        server = make_server(backend)
        stack.callback(server.server_close)
        starter(server)
        stack.callback(server.shutdown)
        return server

    def test_managed_plugin_server_cleanup_on_startup_and_close_failures(self) -> None:
        class _FakeReporter:
            def __init__(self, label: str, events: list[str]) -> None:
                self.label = label
                self.events = events

            def close(self, timeout: float = 2.0) -> None:
                self.events.append(f"{self.label}.reporter_close")

        class _FakeBackend:
            def __init__(self, label: str, events: list[str], *, fail_close: bool = False) -> None:
                self.label = label
                self.events = events
                self.fail_close = fail_close

            def close(self) -> None:
                self.events.append(f"{self.label}.backend_close")
                if self.fail_close:
                    raise RuntimeError(f"{self.label} backend close failure")

        class _FakeServer:
            def __init__(self, label: str, events: list[str], *, fail_shutdown: bool = False) -> None:
                self.label = label
                self.events = events
                self.fail_shutdown = fail_shutdown

            def shutdown(self) -> None:
                self.events.append(f"{self.label}.shutdown")
                if self.fail_shutdown:
                    raise RuntimeError(f"{self.label} shutdown failure")

            def server_close(self) -> None:
                self.events.append(f"{self.label}.server_close")

        events_partial: list[str] = []
        with self.assertRaisesRegex(RuntimeError, "b start failure"):
            with ExitStack() as stack:
                self._start_managed_plugin_server(
                    stack,
                    make_reporter=lambda: _FakeReporter("a", events_partial),
                    make_backend=lambda _rep: _FakeBackend("a", events_partial),
                    make_server=lambda _be: _FakeServer("a", events_partial),
                    starter=lambda _srv: None,
                )

                def _fail_start(_srv: Any) -> None:
                    raise RuntimeError("b start failure")

                self._start_managed_plugin_server(
                    stack,
                    make_reporter=lambda: _FakeReporter("b", events_partial),
                    make_backend=lambda _rep: _FakeBackend("b", events_partial),
                    make_server=lambda _be: _FakeServer("b", events_partial),
                    starter=_fail_start,
                )
        self.assertEqual(
            events_partial,
            [
                "b.server_close",
                "b.backend_close",
                "b.reporter_close",
                "a.shutdown",
                "a.server_close",
                "a.backend_close",
                "a.reporter_close",
            ],
        )

        events_close: list[str] = []
        with self.assertRaises(RuntimeError):
            with ExitStack() as stack:
                self._start_managed_plugin_server(
                    stack,
                    make_reporter=lambda: _FakeReporter("a", events_close),
                    make_backend=lambda _rep: _FakeBackend("a", events_close),
                    make_server=lambda _be: _FakeServer("a", events_close),
                    starter=lambda _srv: None,
                )
                self._start_managed_plugin_server(
                    stack,
                    make_reporter=lambda: _FakeReporter("b", events_close),
                    make_backend=lambda _rep: _FakeBackend("b", events_close, fail_close=True),
                    make_server=lambda _be: _FakeServer("b", events_close, fail_shutdown=True),
                    starter=lambda _srv: None,
                )
        self.assertEqual(
            events_close,
            [
                "b.shutdown",
                "b.server_close",
                "b.backend_close",
                "b.reporter_close",
                "a.shutdown",
                "a.server_close",
                "a.backend_close",
                "a.reporter_close",
            ],
        )

    def test_dockerctl_lan_proxy_token_rejects_spoofed_and_duplicate_headers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            root = Path(tmp)
            pool_dir = root / "pool0"
            (pool_dir / "u10001/data").mkdir(parents=True)
            dk_srv = self._start_managed_plugin_server(
                stack,
                make_reporter=lambda: HubNotificationReporter("dockerctl", "Docker 控制台", enabled=False),
                make_backend=lambda rep: DockerCtlBackend(state_dir=root / "dk-s", compose_dir=root / "dk-c", pool_mount=pool_dir, owner_id="u10001", cmd_runner=lambda a, _t=5.0: (0, "", ""), require_pool_ready=False, notification_reporter=rep),
                make_server=lambda be: DockerCtlHTTPServer(
                    ("127.0.0.1", 0),
                    backend=be,
                    ui_dir=REPO_ROOT / "adapters/dockerctl/ui", user_id="u10001", trusted_proxy=True, cgi_proxy_token="valid-lan-tok-2026", dev=False,
                ),
            )
            p = dk_srv.server_address[1]
            base_p = "/plugin/u10001/dockerctl/index.html"
            self.assertEqual(_raw_http_get(p, base_p, [("X-Xiaomi-LAN-Proxy-Token", "valid-lan-tok-2026")]), 403)
            self.assertEqual(_raw_http_get(p, base_p, [("X-Xiaomi-Authenticated-User", "u10001"), ("X-Xiaomi-LAN-Proxy-Token", "valid-lan-tok-2026"), ("X-Xiaomi-LAN-Proxy-Token", "evil")]), 403)
            self.assertEqual(_raw_http_get(p, base_p, [("X-Xiaomi-Authenticated-User", "u10001"), ("X-Xiaomi-LAN-Proxy-Token", "valid-lan-tok-2026")]), 200)

    def test_https_lan_listener_cert_lifecycle_and_shared_security_state(self) -> None:
        unit_text = (REPO_ROOT / "adapters/hub-store/xiaomi-plugin-hub.service").read_text(encoding="utf-8")
        self.assertEqual((DEFAULT_LAN_TLS_HOST, DEFAULT_LAN_TLS_PORT), ("0.0.0.0", 18443))
        self.assertIn("Environment=LAN_TLS_PORT=18443", unit_text)

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            cert_path, key_path = work / "tls/lan-cert.pem", work / "tls/lan-key.pem"
            ensure_lan_tls_certificate(cert_path, key_path, extra_sans=["IP:192.168.50.10", "DNS:nas.lan"])
            c_bytes, k_bytes = cert_path.read_bytes(), key_path.read_bytes()
            if os.name == "posix":
                key_path.chmod(0o640)
                ensure_lan_tls_certificate(cert_path, key_path)
                self.assertEqual(key_path.stat().st_mode & 0o777, 0o640)  # explicitly managed elsewhere
                ensure_lan_tls_certificate(cert_path, key_path, managed_key=True)
                self.assertEqual(key_path.stat().st_mode & 0o777, 0o600)
            ensure_lan_tls_certificate(cert_path, key_path)
            self.assertEqual((cert_path.read_bytes(), key_path.read_bytes()), (c_bytes, k_bytes))
            key_path.unlink()
            with self.assertRaises(RuntimeError):
                ensure_lan_tls_certificate(cert_path, key_path)

            cert_path.unlink()
            ensure_lan_tls_certificate(cert_path, key_path)
            ssl_ctx = create_lan_ssl_context(cert_path, key_path)
            inst = HubInstaller(self._full_catalog_dir, self._full_pub_key, "u10001", root=work / "nas", execute_system=False)
            secret = "test-admin-secret-for-lan-https-12345"
            primary_srv = HubWebServer(("127.0.0.1", 0), installer=inst, trusted_proxy=True, proxy_token="proxy-tok")
            primary_srv.lan_auth.reset_password(secret)
            tls_srv = HubWebServer(("127.0.0.1", 0), installer=inst, trusted_proxy=False, ssl_context=ssl_ctx, shared_security_from=primary_srv)
            start_test_server(tls_srv)
            try:
                port = tls_srv.server_address[1]
                client_ctx = ssl.create_default_context(cafile=str(cert_path))
                client_ctx.check_hostname = False
                conn = http.client.HTTPSConnection("127.0.0.1", port, context=client_ctx, timeout=5)
                try:
                    conn.request("POST", "/api/auth/login", body=json.dumps({"userId": "u10001", "password": secret}).encode("utf-8"), headers={"Host": f"127.0.0.1:{port}", "Origin": f"https://127.0.0.1:{port}", "Content-Type": "application/json"})
                    r_login = conn.getresponse()
                    doc = json.loads(r_login.read().decode("utf-8"))
                    self.assertIn("Secure", r_login.getheader("Set-Cookie") or "")
                    sess = doc["sessionToken"]
                    conn.request("GET", "/api/catalog", headers={"Host": f"127.0.0.1:{port}", "X-Hub-Session": sess})
                    self.assertEqual(conn.getresponse().status, 200)
                    primary_srv.revocation_store.revoke(sess, int(time.time()) + 3600)
                    conn.request("GET", "/api/catalog", headers={"Host": f"127.0.0.1:{port}", "X-Hub-Session": sess})
                    self.assertEqual(conn.getresponse().status, 401)
                finally:
                    conn.close()
            finally:
                tls_srv.shutdown(); tls_srv.server_close(); primary_srv.server_close()

    @unittest.skipUnless(os.name == "posix", "installed Device Manager uses a Unix socket")
    def test_paired_windows_ups_read_over_lan_https(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            cert, key = work / "lan.pem", work / "lan.key"
            ensure_lan_tls_certificate(cert, key, extra_sans=["IP:127.0.0.1"])
            opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=str(cert))))
            inst = HubInstaller(self._full_catalog_dir, self._full_pub_key, "u10001", root=work / "nas", execute_system=False)
            inst.install("devicemanager")
            access = {"user_id": "u10001", "allowed_users": ["u10001"]}
            inst.hub_root.mkdir(parents=True, exist_ok=True)
            (inst.hub_root / "native-access.json").write_text(json.dumps(access), encoding="utf-8")
            native = "/plugin/u10001/pluginhub/apps/devicemanager/"
            secret = "test-ups-lan-owner-password"
            with _installed_service(inst, work, "devicemanager"), HubWebServer(
                ("127.0.0.1", 0), inst, trusted_proxy=False, ssl_context=create_lan_ssl_context(cert, key)
            ) as market:
                market.lan_auth.reset_password(secret)
                start_test_server(market)
                try:
                    origin = f"https://127.0.0.1:{market.server_port}"
                    sample = origin + "/api/ups-monitor/sample"
                    api = origin + "/apps/devicemanager/api/ups/pairing"
                    _, _, login = json_request(opener.open, origin + "/api/auth/login", {"userId": "u10001", "password": secret})
                    cookie = login["Set-Cookie"].split(";", 1)[0]
                    with opener.open(urllib.request.Request(origin + "/apps/devicemanager/index.html", headers={"Cookie": cookie})) as resp:
                        cookie += "; " + resp.headers["Set-Cookie"].split(";", 1)[0]
                        csrf = re.search(rb'name="csrf-token" content="([^"]+)"', resp.read())[1].decode()
                    admin = {"Cookie": cookie, "X-CSRF-Token": csrf, "Origin": origin}
                    identifier = "ab" * 16
                    pair = {"action": "authorize", "clientId": identifier}
                    self.assertFalse(json_request(opener.open, api, headers=admin)[1]["paired"])
                    self.assertEqual(json_request(opener.open, api, pair, headers={"Cookie": cookie})[0], 403)
                    self.assertEqual(json_request(opener.open, api, pair, headers=admin)[1]["origin"], origin)
                    status, html_headers, html = page_request({"USER": "u10001", "REQUEST_URI": native + "index.html"},
                                                               io.BytesIO(), access, inst.state_dir, nas_root=inst.root)
                    self.assertEqual(status, 200)
                    self.assertIn(origin, dict(html_headers)["Content-Security-Policy"])
                    session = re.search(rb'name="session-token" content="([^"]+)"', html)[1].decode()
                    def ticket(client_id):
                        status, _, body = page_request({
                            "USER": "u10001", "REQUEST_URI": native + "api/ups/monitor-ticket?clientId=" + client_id,
                            "HTTP_X_DEVICEMANAGER_SESSION": session,
                        }, io.BytesIO(), access, inst.state_dir, nas_root=inst.root)
                        return status, json.loads(body)
                    self.assertEqual(ticket("00" * 16)[0], 403)
                    granted = ticket(identifier)[1]
                    host = {"Origin": "null", "X-UPS-Monitor-Key": granted["key"]}
                    preflight = {"Origin": "null", "Access-Control-Request-Method": "GET", "Access-Control-Request-Headers": "x-ups-monitor-key"}
                    status, _, hints = json_request(opener.open, sample, headers=preflight, method="OPTIONS")
                    self.assertEqual((status, hints.get("Access-Control-Allow-Origin")), (204, "null"))
                    self.assertNotIn("Access-Control-Allow-Credentials", hints)
                    self.assertEqual(json_request(opener.open, sample, headers=admin)[0], 403)
                    status, observation, _ = json_request(opener.open, sample, headers=host)
                    self.assertEqual((status, set(observation)), (200, {"ok", "sampledAtMs", "ups"}))
                    self.assertEqual(json_request(opener.open, origin + "/api/catalog", headers=host)[0], 401)
                    self.assertEqual(json_request(opener.open, api, pair, headers=admin)[0], 200)
                    self.assertEqual(json_request(opener.open, sample, headers=host)[0], 401)
                    host["X-UPS-Monitor-Key"] = ticket(identifier)[1]["key"]
                    self.assertEqual(json_request(opener.open, api, {"action": "revoke"}, headers=admin)[0], 200)
                    self.assertEqual(json_request(opener.open, sample, headers=host)[0], 401)
                finally:
                    market.shutdown()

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

    def test_hub_operation_coordinator_resource_locks_async_202_and_restart_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            nas_root = work / "nas"
            inst = HubInstaller(self._full_catalog_dir, self._full_pub_key, user_id="u10001", root=nas_root, execute_system=False)
            inst.install("dockerctl")
            pc_dir = nas_root / "data/backup/plugins/dockerctl/state/cache"
            pc_dir.mkdir(parents=True, exist_ok=True)
            (pc_dir / "c.tmp").write_bytes(b"C" * 128)

            entered = threading.Event()
            release = threading.Event()
            orig_install = inst.install

            def gated_install(pkg_id: str, clean_mode: str = "none") -> dict[str, Any]:
                if pkg_id == "devicemanager":
                    entered.set()
                    release.wait(timeout=5.0)
                return orig_install(pkg_id, clean_mode=clean_mode)

            srv = HubWebServer(("127.0.0.1", 0), installer=inst, trusted_proxy=False, state_dir=work / "hub_state")
            srv.lan_auth.reset_password("test-owner-password")
            start_test_server(srv)
            try:
                base = f"http://127.0.0.1:{srv.server_address[1]}"
                opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())).open
                _, auth, _ = json_request(opener, f"{base}/api/auth/login", {"userId": "u10001", "password": "test-owner-password"})
                get_hdrs = {"X-Hub-Session": auth["sessionToken"]}
                post_hdrs = {**get_hdrs, "X-CSRF-Token": auth["csrfToken"]}

                with patch.object(inst, "install", side_effect=gated_install):
                    st1, b1, _ = json_request(opener, f"{base}/api/install", {"id": "devicemanager", "waitTimeoutSec": 0.05}, headers=post_hdrs)
                    self.assertEqual((st1, b1["accepted"], b1["operationStatus"], b1["kind"]), (202, True, "running", "plugin_install"))
                    self.assertTrue(entered.wait(timeout=2.0))

                    # GET /api/catalog & GET /api/operations expose active operation
                    _, cat_doc, _ = json_request(opener, f"{base}/api/catalog", headers=get_hdrs)
                    _, ops_doc, _ = json_request(opener, f"{base}/api/operations", headers=get_hdrs)
                    self.assertTrue(any(o["operationId"] == b1["operationId"] for o in cat_doc["operations"]))
                    self.assertEqual(cat_doc["operations"], ops_doc["operations"])

                    # Non-conflicting clear-cache on another plugin must NOT be blocked by global lock
                    st_cc, b_cc, _ = json_request(opener, f"{base}/api/plugin/clear-cache", {"id": "dockerctl", "waitTimeoutSec": 1.0}, headers=post_hdrs)
                    self.assertEqual((st_cc, b_cc["ok"], b_cc["freedBytes"]), (200, True, 128))

                    # Conflicting lifecycle install on another plugin returns 409 + activeOperation
                    st_cf, b_cf, _ = json_request(opener, f"{base}/api/install", {"id": "115sync", "waitTimeoutSec": 0.05}, headers=post_hdrs)
                    self.assertEqual((st_cf, b_cf["errorCode"], b_cf["activeOperation"]["operationId"]), (409, "OPERATION_IN_PROGRESS", b1["operationId"]))

                    release.set()
                    deadline = time.monotonic() + 3.0
                    while time.monotonic() < deadline:
                        _, op_detail, _ = json_request(opener, f"{base}/api/operations?id={b1['operationId']}", headers=get_hdrs)
                        if op_detail.get("operationStatus") == "succeeded":
                            break
                        time.sleep(0.02)
                    self.assertEqual(op_detail.get("operationStatus"), "succeeded")

                    # Async failure paths sanitize raw HubError & RuntimeError consistently with sync path
                    def slow_hub_fail(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
                        time.sleep(0.06)
                        raise HubError("systemctl restart foo failed: /data/secret/key")

                    def slow_runtime_fail(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
                        time.sleep(0.06)
                        raise RuntimeError("internal boom /etc/shadow")

                    def slow_passthrough_fail(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
                        time.sleep(0.06)
                        raise HubError("容器已存在", code="ENGINE_CONTAINER_EXISTS", status_code=409)

                    def _poll_failed_op(op_id: str) -> dict[str, Any]:
                        end_at = time.monotonic() + 3.0
                        while time.monotonic() < end_at:
                            _, detail_doc, _ = json_request(opener, f"{base}/api/operations?id={op_id}", headers=get_hdrs)
                            if detail_doc.get("operationStatus") == "failed":
                                return detail_doc
                            time.sleep(0.02)
                        self.fail(f"Timed out waiting for operation {op_id} to fail")

                    with patch.object(inst, "install", side_effect=slow_hub_fail):
                        st_fh, b_fh, _ = json_request(opener, f"{base}/api/install", {"id": "devicemanager", "waitTimeoutSec": 0}, headers=post_hdrs)
                        self.assertEqual((st_fh, b_fh["accepted"]), (202, True))
                        failed_hub = _poll_failed_op(b_fh["operationId"])
                        self.assertEqual(
                            (failed_hub["errorCode"], failed_hub["error"], failed_hub.get("errorStatus")),
                            ("PLUGIN_OPERATION_FAILED", "插件操作未完成，请检查宿主机服务状态后重试", 400),
                        )

                    with patch.object(inst, "install", side_effect=slow_runtime_fail):
                        st_fr, b_fr, _ = json_request(opener, f"{base}/api/install", {"id": "devicemanager", "waitTimeoutSec": 0}, headers=post_hdrs)
                        self.assertEqual((st_fr, b_fr["accepted"]), (202, True))
                        failed_rt = _poll_failed_op(b_fr["operationId"])
                        self.assertEqual(
                            (failed_rt["errorCode"], failed_rt["error"], failed_rt.get("errorStatus")),
                            ("INTERNAL_ERROR", "插件操作执行异常，请稍后重试", 500),
                        )

                    with patch.object(inst, "uninstall", side_effect=slow_passthrough_fail):
                        st_fp, b_fp, _ = json_request(opener, f"{base}/api/uninstall", {"id": "dockerctl", "waitTimeoutSec": 0}, headers=post_hdrs)
                        self.assertEqual((st_fp, b_fp["accepted"]), (202, True))
                        failed_pt = _poll_failed_op(b_fp["operationId"])
                        self.assertEqual(
                            (failed_pt["errorCode"], failed_pt["error"], failed_pt.get("errorStatus")),
                            ("ENGINE_CONTAINER_EXISTS", "容器已存在", 409),
                        )

                    persisted_ops_text = (work / "hub_state" / "operations-state.json").read_text(encoding="utf-8")
                    self.assertNotIn("/data/secret", persisted_ops_text)
                    self.assertNotIn("systemctl", persisted_ops_text)
                    self.assertNotIn("/etc/shadow", persisted_ops_text)
            finally:
                release.set()
                srv.shutdown()
                srv.server_close()

            # Restart recovery reconciles running record -> interrupted
            rec_state = work / "hub_state_reconcile"
            rec_state.mkdir(parents=True)
            atomic_write_private_json(
                rec_state / "operations-state.json",
                {
                    "version": 1,
                    "operations": [
                        {
                            "operationId": "hub-op-123456abcdef",
                            "kind": "plugin_install",
                            "target": "dockerctl",
                            "resourceKey": "plugin:dockerctl",
                            "title": "安装 / 更新插件 dockerctl",
                            "operationStatus": "running",
                            "stage": "部署插件",
                            "progressMode": "indeterminate",
                            "startedAtMs": 1000,
                            "updatedAtMs": 2000,
                        }
                    ],
                },
                mode=0o600,
            )
            srv_rec = HubWebServer(("127.0.0.1", 0), installer=inst, trusted_proxy=False, state_dir=rec_state)
            try:
                ops_rec = srv_rec.operation_coordinator.list_operations()
                self.assertEqual(len(ops_rec), 1)
                self.assertEqual((ops_rec[0]["operationStatus"], ops_rec[0]["errorCode"]), ("interrupted", "INTERRUPTED_BY_RESTART"))
            finally:
                srv_rec.server_close()

    def test_http_response_splitting_and_static_path_guards(self) -> None:
        from shared.plugin_runtime.media_relay import relay as relay_nvr_media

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


class HubServerLoggingTest(unittest.TestCase):
    """Verify HubWebServer structured logging & redaction without requiring PIL full catalog."""

    def test_4xx_and_unhandled_500_logging_redacts_secrets_and_queries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            root = work / "nas"
            root.mkdir()
            cat_dir, _pub, fp = build_sample_catalog(work / "sample", version="1.0.0", plugin_id="dockerctl")
            deploy_mod.deploy_install(
                user_id="u10001",
                catalog_dir=cat_dir,
                root=root,
                public_key_sha256=fp,
                initial_password_reader=lambda: "HubLogTestPassword99!",
            )
            hub_base = root / "data/plugin/plugin-hub"
            inst = HubInstaller(
                catalog_dir=hub_base / "catalog",
                public_key=hub_base / "trusted-repository-public.pem",
                user_id="u10001",
                root=root,
                execute_system=False,
            )
            stream = io.StringIO()
            logger = log_utils.configure_service_logger(
                "hub",
                log_dir=hub_base / "logs",
                root=root,
                stream=stream,
                level="INFO",
            )
            self.addCleanup(log_utils._close_handlers, logger)

            srv = HubWebServer(("127.0.0.1", 0), installer=inst, trusted_proxy=False)
            srv.logger = logger
            start_test_server(srv)
            try:
                base = f"http://127.0.0.1:{srv.server_address[1]}"
                opener = urllib.request.build_opener(
                    urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
                ).open

                # 1. Failed login & 4xx API query must strip query params and never log submitted password
                st_bad_pw, _, _ = json_request(
                    opener,
                    f"{base}/api/auth/login",
                    {"userId": "u10001", "password": "SubmittedBadPassword88!"},
                )
                self.assertEqual(st_bad_pw, 401)

                st_401, _, _ = json_request(
                    opener,
                    f"{base}/api/diagnostics?secret=QuerySecretToken99",
                )
                self.assertEqual(st_401, 401)

                # 2. Unhandled GET exception emits redacted ERROR traceback to stderr and concise summary to hub.log
                with patch.object(
                    HubRequestHandler,
                    "_dispatch_get",
                    side_effect=RuntimeError("crash token=CrashSecretXYZ"),
                ):
                    st_500, body_500, _ = json_request(opener, f"{base}/api/catalog?token=UrlQueryLeak77")
                self.assertEqual(st_500, 500)
                self.assertEqual(body_500.get("errorCode"), "INTERNAL_ERROR")

                # 3. Root /favicon.ico returns Hub PNG icon cleanly (no 404 in browser log)
                with opener(urllib.request.Request(f"{base}/favicon.ico"), timeout=5) as fav_resp:
                    self.assertEqual(fav_resp.status, 200)
                    self.assertEqual(fav_resp.headers.get("Content-Type"), "image/png")
                    self.assertEqual(fav_resp.read(), (REPO_ROOT / "hub/web/icon.png").read_bytes())
            finally:
                srv.shutdown()
                srv.server_close()

            stderr_out = stream.getvalue()
            for handler in logger.handlers:
                handler.flush()
            hub_log = (hub_base / "logs/hub.log").read_text(encoding="utf-8")
            combined = stderr_out + "\n" + hub_log
            for secret in ("HubLogTestPassword99!", "SubmittedBadPassword88!", "QuerySecretToken99", "CrashSecretXYZ", "UrlQueryLeak77"):
                self.assertNotIn(secret, combined)
            self.assertIn("event=http_api_error method=GET path=/api/diagnostics status=401", stderr_out)
            self.assertIn("event=http_unhandled_exception method=GET path=/api/catalog", hub_log)
            self.assertIn("[ERROR] [hub] event=http_unhandled_exception", hub_log)

    def test_plugin_service_control_routes_auth_validation_and_locking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            root = work / "nas"
            root.mkdir()
            cat_dir, _pub, fp = build_sample_catalog(work / "sample", version="1.0.0", plugin_id="dockerctl")
            deploy_mod.deploy_install(
                user_id="u10001",
                catalog_dir=cat_dir,
                root=root,
                public_key_sha256=fp,
                initial_password_reader=lambda: "HubServiceCtrlPass99!",
            )
            hub_base = root / "data/plugin/plugin-hub"
            inst = HubInstaller(
                catalog_dir=cat_dir,
                public_key=hub_base / "trusted-repository-public.pem",
                user_id="u10001",
                root=root,
                execute_system=False,
            )
            self.assertTrue(inst.install("dockerctl")["ok"])
            # Register an external (unmanaged) plugin in the registry
            ext_manifest = json.loads((inst.state_dir / "dockerctl.json").read_text(encoding="utf-8"))["manifest"]
            ext_manifest["id"] = "extapp"
            ext_manifest["pluginId"] = 11099
            ext_manifest["port"] = 18999
            ext_manifest["name"] = "External App"
            ext_manifest["paths"]["uiKey"] = "extapp"
            inst.registry.publish_plugin(ext_manifest, "u10001", remove=False, expected=None)

            srv = HubWebServer(("127.0.0.1", 0), installer=inst, trusted_proxy=False)
            start_test_server(srv)
            try:
                base = f"http://127.0.0.1:{srv.server_address[1]}"
                opener = urllib.request.build_opener(
                    urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
                ).open

                # 1. Unauthenticated requests rejected with 401
                for ep in ("/api/plugin/start", "/api/plugin/stop", "/api/plugin/restart"):
                    st_unauth, _, _ = json_request(opener, f"{base}{ep}", {"id": "dockerctl"})
                    self.assertEqual(st_unauth, 401)

                # Login to obtain session + CSRF token
                st_login, login_body, _ = json_request(
                    opener,
                    f"{base}/api/auth/login",
                    {"userId": "u10001", "password": "HubServiceCtrlPass99!"},
                )
                self.assertEqual(st_login, 200)
                csrf = login_body["csrfToken"]
                headers = {
                    "X-Hub-Session": login_body["sessionToken"],
                    "X-CSRF-Token": csrf,
                }

                # 2. Strict JSON validation rejects unknown keys and bad plugin IDs
                st_extra, _, _ = json_request(
                    opener, f"{base}/api/plugin/start", {"id": "dockerctl", "extra": True}, headers=headers
                )
                self.assertEqual(st_extra, 400)
                st_bad_id, body_bad_id, _ = json_request(
                    opener, f"{base}/api/plugin/restart", {"id": "../etc/passwd"}, headers=headers
                )
                self.assertEqual(st_bad_id, 400)
                self.assertEqual(body_bad_id.get("errorCode"), "INVALID_PLUGIN_ID")

                # 3. Unknown and external plugins rejected with PLUGIN_NOT_MANAGED
                for bad_pkg in ("unknownpkg", "extapp"):
                    st_unm, body_unm, _ = json_request(
                        opener, f"{base}/api/plugin/stop", {"id": bad_pkg}, headers=headers
                    )
                    self.assertEqual(st_unm, 400)
                    self.assertEqual(body_unm.get("errorCode"), "PLUGIN_NOT_MANAGED")

                # 4. Managed plugin start/stop/restart succeed and return refreshed serviceStatus
                mock_state = {"val": "active"}

                def fake_control(pkg_id: str, action: str) -> dict[str, Any]:
                    self.assertEqual(pkg_id, "dockerctl")
                    mock_state["val"] = "inactive" if action == "stop" else "active"
                    return {
                        "ok": True,
                        "id": pkg_id,
                        "action": action,
                        "service": "xiaomi-dockerctl.service",
                        "serviceStatus": mock_state["val"],
                    }

                with patch.object(inst, "control_plugin_service", side_effect=fake_control):
                    st_stop, body_stop, _ = json_request(
                        opener, f"{base}/api/plugin/stop", {"id": "dockerctl"}, headers=headers
                    )
                    self.assertEqual(st_stop, 200)
                    self.assertEqual(body_stop.get("serviceStatus"), "inactive")

                    st_start, body_start, _ = json_request(
                        opener, f"{base}/api/plugin/start", {"id": "dockerctl"}, headers=headers
                    )
                    self.assertEqual(st_start, 200)
                    self.assertEqual(body_start.get("serviceStatus"), "active")

                    st_restart, body_restart, _ = json_request(
                        opener, f"{base}/api/plugin/restart", {"id": "dockerctl"}, headers=headers
                    )
                    self.assertEqual(st_restart, 200)
                    self.assertEqual(body_restart.get("serviceStatus"), "active")

                # 5. Per-plugin lock blocks concurrent service control while another op holds plugin:dockerctl
                started_evt = threading.Event()
                release_evt = threading.Event()

                def slow_control(pkg_id: str, action: str) -> dict[str, Any]:
                    started_evt.set()
                    release_evt.wait(timeout=5.0)
                    return {
                        "ok": True,
                        "id": pkg_id,
                        "action": action,
                        "service": "xiaomi-dockerctl.service",
                        "serviceStatus": "active",
                    }

                with patch.object(inst, "control_plugin_service", side_effect=slow_control):
                    st_async, body_async, _ = json_request(
                        opener,
                        f"{base}/api/plugin/restart",
                        {"id": "dockerctl", "waitTimeoutSec": 0.05},
                        headers=headers,
                    )
                    self.assertEqual(st_async, 202)
                    self.assertTrue(body_async.get("accepted"))
                    self.assertTrue(started_evt.wait(timeout=2.0))
                    st_conflict, body_conflict, _ = json_request(
                        opener,
                        f"{base}/api/plugin/stop",
                        {"id": "dockerctl"},
                        headers=headers,
                    )
                    self.assertEqual(st_conflict, 409)
                    self.assertEqual(body_conflict.get("errorCode"), "OPERATION_IN_PROGRESS")
                    release_evt.set()
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()

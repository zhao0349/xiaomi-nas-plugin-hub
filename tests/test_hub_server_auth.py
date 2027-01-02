"""Hub HTTP server authentication, security boundary, LAN TLS, and rate-limiting tests."""

from __future__ import annotations

from contextlib import ExitStack
import hashlib
import http.client
import http.cookiejar
import io
import json
import os
import re
import ssl
import stat
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from typing import Any
from unittest.mock import patch

from hub.deploy import _deploy_lock
from hub.installer import HubInstaller
from hub.native_entry import page_request
from hub.notification_reporter import HubNotificationReporter
from hub.security import (
    BoundedRevocationStore,
    DataPoolSandbox,
    LanAuthManager,
    LoginRateLimiter,
    SecurityBoundaryError,
    atomic_write_private_json,
    read_private_json,
    read_regular_file_bytes,
)
from hub.server import (
    DEFAULT_LAN_TLS_HOST,
    DEFAULT_LAN_TLS_PORT,
    HubWebServer,
    create_lan_ssl_context,
    ensure_lan_tls_certificate,
)
from adapters.dockerctl.runtime.xmhub_dockerctl import DockerCtlBackend, DockerCtlHTTPServer
from hub.version import HUB_VERSION
from tests._helpers import (
    FakeClock,
    REPO_ROOT,
    full_catalog_fixture,
    json_request,
    start_test_server,
)
from tests.helpers.hub_core_fixtures import (
    installed_service as _installed_service,
    raw_http_get as _raw_http_get,
    start_managed_plugin_server,
)


class HubServerAuthTest(unittest.TestCase):
    _full_catalog_dir: Path
    _full_pub_key: Path
    _start_managed_plugin_server = staticmethod(start_managed_plugin_server)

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
                with patch("hub.security.hashlib.pbkdf2_hmac", side_effect=_tracked):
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
            with patch("hub.security.read_regular_file_bytes", side_effect=PermissionError):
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
                        with patch("hub.security.atomic_write_private_json", side_effect=OSError("ENOSPC")):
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

                with patch("hub.security.read_regular_file_bytes", side_effect=PermissionError):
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
            with patch("hub.security.atomic_write_private_json", side_effect=OSError("ENOSPC")):
                with self.assertRaises(SecurityBoundaryError) as ctx_r:
                    store.revoke("t-fail", 2_000_000_100)
                self.assertEqual((ctx_r.exception.code, ctx_r.exception.status), ("REVOCATION_PERSIST_FAILED", 503))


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



if __name__ == "__main__":
    unittest.main()

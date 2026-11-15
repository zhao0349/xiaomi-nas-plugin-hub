"""Verification suite for docs/SECURITY_ARCHITECTURE.md zero-trust backend primitives."""

from __future__ import annotations

import http.cookiejar
import json
import os
import stat
import tempfile
import threading
import unittest
import unittest.mock
import urllib.error
import urllib.request
from pathlib import Path

import adapters.devicemanager.runtime.server as dm_server
from hub.installer import HubInstaller
from hub.security import (
    BoundedRevocationStore,
    DataPoolSandbox,
    GraduatedRiskController,
    LanAuthManager,
    LoginRateLimiter,
    SecurityBoundaryError,
    ZeroTrustPluginHTTPServer,
    ZeroTrustPluginRequestHandler,
    atomic_write_private_json,
    compute_totp_code,
    read_regular_file_bytes,
)
from hub.server import HubWebServer
from scripts.build_catalog import build_catalog
from tests.test_motrix_adapter import _create_fake_minas_checkout


class FakeMonotonicClock:
    def __init__(self, initial: float = 1000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class SecurityBaselineTest(unittest.TestCase):
    def test_data_pool_sandbox_anchors_owner_paths_and_blocks_system_and_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pool_mount = Path(tmp) / "nas" / "pool0"
            sandbox = DataPoolSandbox(pool_mount=pool_mount, owner_id="u10001")

            # Read-only directory listing must NOT create directories on disk when absent
            self.assertEqual(sandbox.list_directories(), [])
            self.assertFalse(pool_mount.exists())

            # Simulate real Xiaomi NAS pool layout: <owner>/data (user folders) and <owner>/bak (firmware RAID1)
            user_folder = pool_mount / "u10001" / "data" / "FamilyPhotos"
            bak_folder = pool_mount / "u10001" / "bak" / "ReplicaSet"
            user_folder.mkdir(parents=True)
            bak_folder.mkdir(parents=True)

            listed = sandbox.list_directories()
            self.assertEqual(
                listed,
                ["/nas/pool0/u10001/data", "/nas/pool0/u10001/data/FamilyPhotos"],
            )
            # Ensure no preset folders were injected into <owner> or <owner>/data
            self.assertEqual([p.name for p in (pool_mount / "u10001" / "data").iterdir()], ["FamilyPhotos"])

            logical, host_path = sandbox.normalize_logical_and_host_path("/nas/pool0/u10001/data/FamilyPhotos/2026")
            self.assertEqual(logical, "/nas/pool0/u10001/data/FamilyPhotos/2026")
            self.assertTrue(str(host_path).startswith(str(sandbox.data_root)))

            explicit_logical, _ = sandbox.normalize_logical_and_host_path(
                "/nas/pool0/10001/data/CustomVault"
            )
            self.assertEqual(explicit_logical, "/nas/pool0/u10001/data/CustomVault")

            docs_root = sandbox.create_subdirectory("/nas/pool0/u10001/data", "Documents")
            created = sandbox.create_subdirectory(docs_root, "Tax2026")
            self.assertEqual(created, "/nas/pool0/u10001/data/Documents/Tax2026")
            self.assertIn(
                "/nas/pool0/u10001/data/Documents/Tax2026",
                sandbox.list_directories("/nas/pool0/u10001/data/Documents"),
            )

            # Firmware RAID1 dynamic backup directory (/nas/pool0/<owner>/bak) must be explicitly denied
            for bak_path in ("/nas/pool0/u10001/bak", "/nas/pool0/u10001/bak/ReplicaSet", "/nas/pool0/10001/bak"):
                with self.assertRaises(SecurityBoundaryError) as ctx_bak:
                    sandbox.normalize_logical_and_host_path(bak_path)
                self.assertEqual(ctx_bak.exception.code, "FIRMWARE_BACKUP_DIR_DENIED")

            forbidden_inputs = [
                "/etc/passwd",
                "/root/.ssh",
                "/var/run/docker.sock",
                "/data/plugin/plugin-hub",
                "/data/docker/volumes",
                "/nas/pool0/u10001/data/../../../etc/shadow",
                "/nas/pool0/u10001",
                "/nas/pool0/u10001/OutsideData",
                "/MiShare/Photos",
                "/nas/pool0/u10002/data/Photos",
                r"D:\Workspace\StudioProjects",
                "/nas/pool0/u10001/data/bad\x00name",
            ]
            for bad_path in forbidden_inputs:
                with self.subTest(bad_path=bad_path):
                    with self.assertRaises(SecurityBoundaryError):
                        sandbox.normalize_logical_and_host_path(bad_path)

            # Pool readiness & mount verification (`require_ready=True`, `require_mount=True`)
            missing_pool = Path(tmp) / "uncreated-pool0"
            strict_missing = DataPoolSandbox(pool_mount=missing_pool, owner_id="u10001", require_ready=True)
            self.assertEqual(strict_missing.list_directories(), [])
            self.assertFalse(missing_pool.exists())
            with self.assertRaises(SecurityBoundaryError) as ctx_missing:
                strict_missing.ensure_host_dir("/nas/pool0/u10001/data/Photos")
            self.assertEqual(ctx_missing.exception.code, "DATA_POOL_NOT_READY")
            self.assertEqual(ctx_missing.exception.status, 503)
            self.assertFalse(missing_pool.exists())

            unmounted_stub = Path(tmp) / "unmounted-stub"
            unmounted_stub.mkdir()
            strict_unmounted = DataPoolSandbox(
                pool_mount=unmounted_stub,
                owner_id="u10001",
                require_ready=True,
                require_mount=True,
                mount_checker=lambda _p: False,
            )
            with self.assertRaises(SecurityBoundaryError) as ctx_unmounted:
                strict_unmounted.ensure_host_dir("/nas/pool0/u10001/data/Photos")
            self.assertEqual(ctx_unmounted.exception.code, "DATA_POOL_NOT_READY")
            self.assertEqual(ctx_unmounted.exception.status, 503)
            self.assertEqual(list(unmounted_stub.iterdir()), [])

            # Require existing host directory rejects missing/renamed source without creating empty folder
            with self.assertRaises(SecurityBoundaryError) as ctx_src_missing:
                sandbox.require_existing_host_dir("/nas/pool0/u10001/data/RenamedAway")
            self.assertEqual(ctx_src_missing.exception.code, "SOURCE_DIR_MISSING")
            self.assertEqual(ctx_src_missing.exception.status, 409)
            self.assertFalse((pool_mount / "u10001" / "data" / "RenamedAway").exists())

            # Root components `<pool>/<owner>` and `<pool>/<owner>/data` themselves must NOT be symlinks
            sym_pool = Path(tmp) / "symlink-root-pool0"
            (sym_pool / "u10002" / "data" / "Secret").mkdir(parents=True)
            (sym_pool / "u10001" / "bak").mkdir(parents=True)
            can_symlink = True
            try:
                (sym_pool / "u10001" / "data").symlink_to(sym_pool / "u10002" / "data", target_is_directory=True)
            except OSError:
                can_symlink = False
            if can_symlink:
                sym_data_sb = DataPoolSandbox(pool_mount=sym_pool, owner_id="u10001", require_ready=True)
                with self.assertRaises(SecurityBoundaryError) as ctx_sym_data:
                    sym_data_sb.normalize_logical_and_host_path("/nas/pool0/u10001/data/Secret")
                self.assertEqual(ctx_sym_data.exception.code, "SYMLINK_ESCAPE_DENIED")
                with self.assertRaises(SecurityBoundaryError) as ctx_sym_ready:
                    sym_data_sb.ensure_host_dir("/nas/pool0/u10001/data/NewDir")
                self.assertEqual(ctx_sym_ready.exception.code, "SYMLINK_ESCAPE_DENIED")
                self.assertFalse((sym_pool / "u10002" / "data" / "NewDir").exists())

                sym_owner_pool = Path(tmp) / "symlink-owner-pool0"
                (sym_owner_pool / "u10002" / "data").mkdir(parents=True)
                (sym_owner_pool / "u10001").symlink_to(sym_owner_pool / "u10002", target_is_directory=True)
                sym_owner_sb = DataPoolSandbox(pool_mount=sym_owner_pool, owner_id="u10001", require_ready=True)
                with self.assertRaises(SecurityBoundaryError) as ctx_sym_owner:
                    sym_owner_sb.normalize_logical_and_host_path("/nas/pool0/u10001/data")
                self.assertEqual(ctx_sym_owner.exception.code, "SYMLINK_ESCAPE_DENIED")

    def test_descriptor_safe_file_io_blocks_symlinks_and_writes_0600(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "private-state"
            cfg = state_dir / "config.json"
            atomic_write_private_json(cfg, {"ok": True, "mode": "strict"})
            raw = read_regular_file_bytes(cfg)
            self.assertEqual(json.loads(raw.decode("utf-8"))["mode"], "strict")
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(state_dir.stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(cfg.stat().st_mode), 0o600)

            outside = Path(tmp) / "outside.txt"
            outside.write_text("secret-outside", encoding="utf-8")
            link_path = state_dir / "symlink-config.json"
            try:
                link_path.symlink_to(outside)
            except OSError:
                self.skipTest("Symlink creation requires elevated privileges on this Windows host")

            with self.assertRaises(SecurityBoundaryError):
                read_regular_file_bytes(link_path)
            with self.assertRaises(SecurityBoundaryError):
                atomic_write_private_json(link_path, {"overwrite": False})

    def test_uac_optional_totp_respects_unconfigured_choice_and_blocks_silent_downgrade(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            auth_file = Path(tmp) / "state" / "lan-auth.json"
            clock = FakeMonotonicClock(initial=1_760_000_000.0)
            mgr = LanAuthManager(
                auth_file=auth_file,
                bootstrap_secret="bootstrap-admin-secret-token-long-enough",
                wall_clock=clock,
            )

            # 1. Default unconfigured MFA: owner chooses convenience -> never held hostage
            status_initial = mgr.public_status()
            self.assertFalse(status_initial["totpEnabled"])
            self.assertEqual(status_initial["securityPosture"], "password_only_informed_choice")
            ok, aal, err = mgr.authenticate_login("bootstrap-admin-secret-token-long-enough")
            self.assertTrue(ok)
            self.assertEqual(aal, "aal1")
            self.assertEqual(err, "")
            step_up_res = mgr.verify_step_up(
                candidate_secret="bootstrap-admin-secret-token-long-enough"
            )
            self.assertTrue(step_up_res["verified"])

            # 2. Begin TOTP enrollment -> only in memory until verified
            secret_b32 = mgr.begin_totp_enrollment(
                current_secret="bootstrap-admin-secret-token-long-enough"
            )
            self.assertFalse(mgr.public_status()["totpEnabled"])
            with self.assertRaises(SecurityBoundaryError):
                mgr.confirm_totp_enrollment(code="000000")
            self.assertFalse(mgr.public_status()["totpEnabled"])

            # 3. Confirm valid TOTP -> strict anti-silent-downgrade kicks in
            valid_code_1 = compute_totp_code(secret_b32, for_time=int(clock()))
            mgr.confirm_totp_enrollment(code=valid_code_1)
            self.assertTrue(mgr.public_status()["totpEnabled"])

            # Replay of same 30s TOTP step is rejected
            ok_replay, _, err_replay = mgr.authenticate_login(
                "bootstrap-admin-secret-token-long-enough", valid_code_1
            )
            self.assertFalse(ok_replay)
            self.assertEqual(err_replay, "INVALID_TOTP_CODE")

            # Password-only login or password-only disable MUST be rejected (anti-silent-downgrade)
            ok_pw_only, _, err_pw_only = mgr.authenticate_login(
                "bootstrap-admin-secret-token-long-enough"
            )
            self.assertFalse(ok_pw_only)
            self.assertEqual(err_pw_only, "MFA_TOTP_REQUIRED")
            with self.assertRaises(SecurityBoundaryError) as ctx_downgrade:
                mgr.disable_totp(
                    current_secret="bootstrap-admin-secret-token-long-enough",
                    totp_code="",
                )
            self.assertEqual(ctx_downgrade.exception.code, "MFA_STEP_UP_REQUIRED")

            # Advance clock to next TOTP window -> login & explicit disable with valid TOTP succeed
            clock.advance(31.0)
            valid_code_2 = compute_totp_code(secret_b32, for_time=int(clock()))
            ok_aal2, aal2, _ = mgr.authenticate_login(
                "bootstrap-admin-secret-token-long-enough", valid_code_2
            )
            self.assertTrue(ok_aal2)
            self.assertEqual(aal2, "aal2")

            clock.advance(31.0)
            valid_code_3 = compute_totp_code(secret_b32, for_time=int(clock()))
            mgr.disable_totp(
                current_secret="bootstrap-admin-secret-token-long-enough",
                totp_code=valid_code_3,
            )
            self.assertFalse(mgr.public_status()["totpEnabled"])

    def test_graduated_risk_controller_zero_weight_reads_cooldown_and_extreme_freeze(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            freeze_file = Path(tmp) / "state" / "risk-freeze.json"
            clock = FakeMonotonicClock(initial=500.0)
            ctrl = GraduatedRiskController(
                freeze_file=freeze_file,
                window_sec=60.0,
                cooldown_score_threshold=15,
                cooldown_sec=20.0,
                freeze_score_threshold=30,
                min_auth_anomalies=2,
                clock=clock,
            )

            # 1. Read-only multi-IP/multi-browser polling NEVER accumulates risk score
            for idx in range(50):
                ctrl.evaluate_and_record(
                    source_fingerprint=f"192.168.1.{idx}|Browser-{idx}",
                    weight=0,
                    destructive=False,
                )
            self.assertFalse(ctrl.is_suspended())

            # 2. Single-source burst triggers Tier-1 short cooldown (429), NOT root lockfile
            ctrl.evaluate_and_record(source_fingerprint="192.168.1.10|Edge", weight=8, destructive=True)
            with self.assertRaises(SecurityBoundaryError) as ctx_cd:
                ctrl.evaluate_and_record(
                    source_fingerprint="192.168.1.10|Edge", weight=8, destructive=True
                )
            self.assertEqual(ctx_cd.exception.code, "RISK_COOLDOWN_ACTIVE")
            self.assertEqual(ctx_cd.exception.status, 429)
            self.assertFalse(ctrl.is_suspended())

            # Cooldown recovers automatically without SSH intervention
            clock.advance(25.0)
            ctrl.evaluate_and_record(source_fingerprint="192.168.1.10|Edge", weight=2, destructive=False)

            # 3. Extreme cross-source destructive burst + auth anomalies triggers Tier-2 0600 freeze
            clock.advance(70.0)
            ctrl.record_authenticated_anomaly("192.168.1.10|Edge")
            ctrl.record_authenticated_anomaly("192.168.1.99|Rogue")
            ctrl.evaluate_and_record(source_fingerprint="192.168.1.10|Edge", weight=14, destructive=True)
            with self.assertRaises(SecurityBoundaryError) as ctx_freeze:
                ctrl.evaluate_and_record(
                    source_fingerprint="192.168.1.99|Rogue", weight=18, destructive=True
                )
            self.assertEqual(ctx_freeze.exception.code, "RISK_CIRCUIT_BREAKER_SUSPENDED")
            self.assertEqual(ctx_freeze.exception.status, 423)
            self.assertTrue(ctrl.is_suspended())

            # Non-destructive / read-only calls remain unaffected even during freeze!
            ctrl.evaluate_and_record(source_fingerprint="192.168.1.10|Edge", weight=0, destructive=False)

            # Simulate owner OOB root SSH recovery: setting suspended=false restores mutations immediately
            atomic_write_private_json(freeze_file, {"suspended": False})
            self.assertFalse(ctrl.is_suspended())
            clock.advance(65.0)
            ctrl.evaluate_and_record(source_fingerprint="192.168.1.10|Edge", weight=5, destructive=True)

    def test_graduated_risk_controller_default_production_thresholds_and_real_route_weights(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Case 1: Attacker uses max real route weight=8, hits default cooldown=60, waits 31s, and continues -> reaches freeze=100!
            freeze_file_a = Path(tmp) / "state-a" / "risk-freeze.json"
            clock_a = FakeMonotonicClock(initial=1000.0)
            ctrl_a = GraduatedRiskController(
                freeze_file=freeze_file_a,
                clock=clock_a,
                wall_clock=clock_a,
            )
            for _ in range(3):
                ctrl_a.record_authenticated_anomaly("192.168.1.50|RogueClient")

            # Requests 1..7 (weight=8 -> score 56 < 60): allowed
            for idx in range(7):
                src = "192.168.1.10|OwnerPC" if idx % 2 == 0 else "192.168.1.50|RogueClient"
                ctrl_a.evaluate_and_record(source_fingerprint=src, weight=8, destructive=True)
            # Request 8 (score 64 >= 60): triggers Tier-1 cooldown (429), while preserving _extreme_events!
            with self.assertRaises(SecurityBoundaryError) as ctx_cd:
                ctrl_a.evaluate_and_record(
                    source_fingerprint="192.168.1.50|RogueClient", weight=8, destructive=True
                )
            self.assertEqual(ctx_cd.exception.code, "RISK_COOLDOWN_ACTIVE")
            self.assertFalse(ctrl_a.is_suspended())

            # Attacker waits 31s for Tier-1 cooldown to expire and resumes weight=8 destructive calls
            clock_a.advance(31.0)
            for _ in range(4):
                ctrl_a.evaluate_and_record(
                    source_fingerprint="192.168.1.50|RogueClient", weight=8, destructive=True
                )
            # 13th destructive call (13 * 8 = 104 >= 100) triggers Tier-2 persistent freeze (423)!
            with self.assertRaises(SecurityBoundaryError) as ctx_frz_a:
                ctrl_a.evaluate_and_record(
                    source_fingerprint="192.168.1.10|OwnerPC", weight=8, destructive=True
                )
            self.assertEqual(ctx_frz_a.exception.code, "RISK_CIRCUIT_BREAKER_SUSPENDED")
            self.assertEqual(ctx_frz_a.exception.status, 423)
            self.assertTrue(ctrl_a.is_suspended())

            # Case 2: Attacker blasts weight=5 destructive calls continuously without waiting out cooldown -> escalates 429 -> 423!
            freeze_file_b = Path(tmp) / "state-b" / "risk-freeze.json"
            clock_b = FakeMonotonicClock(initial=2000.0)
            ctrl_b = GraduatedRiskController(
                freeze_file=freeze_file_b,
                clock=clock_b,
                wall_clock=clock_b,
            )
            for _ in range(3):
                ctrl_b.record_authenticated_anomaly("192.168.1.77|Bot")

            for idx in range(11):
                src = "192.168.1.10|OwnerPC" if idx % 2 == 0 else "192.168.1.77|Bot"
                ctrl_b.evaluate_and_record(source_fingerprint=src, weight=5, destructive=True)
            # Calls 12..19 (score 60..95) return 429 cooldown
            for idx in range(11, 19):
                src = "192.168.1.10|OwnerPC" if idx % 2 == 0 else "192.168.1.77|Bot"
                with self.assertRaises(SecurityBoundaryError) as ctx_mid:
                    ctrl_b.evaluate_and_record(source_fingerprint=src, weight=5, destructive=True)
                self.assertEqual(ctx_mid.exception.code, "RISK_COOLDOWN_ACTIVE")
            # 20th call (20 * 5 = 100 >= 100) escalates to Tier-2 423 freeze!
            with self.assertRaises(SecurityBoundaryError) as ctx_frz_b:
                ctrl_b.evaluate_and_record(
                    source_fingerprint="192.168.1.77|Bot", weight=5, destructive=True
                )
            self.assertEqual(ctx_frz_b.exception.code, "RISK_CIRCUIT_BREAKER_SUSPENDED")
            self.assertTrue(ctrl_b.is_suspended())

    def test_health_only_tcp_isolation_and_login_rate_limiting_on_servers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            minas = _create_fake_minas_checkout(work)
            catalog_dir = work / "catalog"
            build_catalog(
                minas_dir=minas,
                output_dir=catalog_dir,
                signing_key=work / "keys" / "test-cap.pem",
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

            # 1. HubWebServer in health_only=True mode ONLY serves /healthz
            health_hub = HubWebServer(
                ("127.0.0.1", 0),
                installer=installer,
                admin_secret="unit-test-secret-token-with-sufficient-length",
                dev=False,
                trusted_proxy=False,
                health_only=True,
            )
            t_health = threading.Thread(target=health_hub.serve_forever, daemon=True)
            t_health.start()
            try:
                base_h = f"http://127.0.0.1:{health_hub.server_address[1]}"
                with urllib.request.urlopen(f"{base_h}/healthz", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                for blocked_url in (f"{base_h}/", f"{base_h}/api/catalog"):
                    with self.assertRaises(urllib.error.HTTPError) as ctx_get:
                        urllib.request.urlopen(blocked_url, timeout=5)
                    self.assertEqual(ctx_get.exception.code, 403)
                    ctx_get.exception.close()
                login_req = urllib.request.Request(
                    f"{base_h}/api/auth/login",
                    data=json.dumps({"userId": "u10001", "token": "unit-test-secret-token-with-sufficient-length"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_post:
                    urllib.request.urlopen(login_req, timeout=5)
                self.assertEqual(ctx_post.exception.code, 403)
                ctx_post.exception.close()
            finally:
                health_hub.shutdown()
                health_hub.server_close()

            # 2. DeviceManagerHTTPServer in health_only=True mode ONLY serves /healthz
            dm_backend = dm_server.DeviceMonitorBackend(
                state_dir=work / "dm-state",
                pool_mount=work / "pool0",
                cmd_runner=lambda cmd, timeout=5.0: (1, "", ""),
            )
            dm_health = dm_server.DeviceManagerHTTPServer(
                ("127.0.0.1", 0),
                backend=dm_backend,
                ui_dir=work / "dm-ui",
                dev=False,
                trusted_proxy=False,
                health_only=True,
            )
            t_dm = threading.Thread(target=dm_health.serve_forever, daemon=True)
            t_dm.start()
            try:
                dm_base = f"http://127.0.0.1:{dm_health.server_address[1]}"
                with urllib.request.urlopen(f"{dm_base}/healthz", timeout=5) as resp_dm:
                    self.assertEqual(resp_dm.status, 200)
                with self.assertRaises(urllib.error.HTTPError) as ctx_dm_live:
                    urllib.request.urlopen(f"{dm_base}/api/live", timeout=5)
                self.assertEqual(ctx_dm_live.exception.code, 403)
                ctx_dm_live.exception.close()
            finally:
                dm_health.shutdown()
                dm_health.server_close()

            # 3. Direct LAN login rate limiting & cross-origin Sec-Fetch-Site rejection
            lan_hub = HubWebServer(
                ("127.0.0.1", 0),
                installer=installer,
                admin_secret="unit-test-secret-token-with-sufficient-length",
                dev=False,
                trusted_proxy=False,
            )
            t_lan = threading.Thread(target=lan_hub.serve_forever, daemon=True)
            t_lan.start()
            try:
                lan_base = f"http://127.0.0.1:{lan_hub.server_address[1]}"
                jar = http.cookiejar.CookieJar()
                opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

                # Valid login first, then verify cross-site Sec-Fetch-Site is rejected even with valid CSRF
                ok_req = urllib.request.Request(
                    f"{lan_base}/api/auth/login",
                    data=json.dumps(
                        {"userId": "u10001", "token": "unit-test-secret-token-with-sufficient-length"}
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with opener.open(ok_req, timeout=5) as resp_ok:
                    login_payload = json.loads(resp_ok.read().decode("utf-8"))
                sess_tok = login_payload["sessionToken"]
                csrf = login_payload["csrfToken"]

                cross_site_req = urllib.request.Request(
                    f"{lan_base}/api/install",
                    data=json.dumps({"id": "devicemanager"}).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "X-Hub-Session": sess_tok,
                        "X-CSRF-Token": csrf,
                        "Sec-Fetch-Site": "cross-site",
                    },
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_cs:
                    opener.open(cross_site_req, timeout=5)
                self.assertEqual(ctx_cs.exception.code, 403)
                ctx_cs.exception.close()

                # Trigger brute-force rate limit (5 failed attempts -> 429)
                for _ in range(5):
                    bad_req = urllib.request.Request(
                        f"{lan_base}/api/auth/login",
                        data=json.dumps({"userId": "u10001", "token": "wrong-secret"}).encode("utf-8"),
                        headers={"Content-Type": "application/json", "X-Real-IP": "192.168.31.88"},
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx_bad:
                        urllib.request.urlopen(bad_req, timeout=5)
                    self.assertEqual(ctx_bad.exception.code, 401)
                    ctx_bad.exception.close()

                sixth_req = urllib.request.Request(
                    f"{lan_base}/api/auth/login",
                    data=json.dumps({"userId": "u10001", "token": "wrong-secret"}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "X-Real-IP": "192.168.31.88"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_429:
                    urllib.request.urlopen(sixth_req, timeout=5)
                self.assertEqual(ctx_429.exception.code, 429)
                ctx_429.exception.close()

                # Direct LAN listener (`trusted_proxy=False`) MUST ignore spoofed `X-Real-IP` rotation
                # and continue enforcing 429 against the real peer socket address!
                spoofed_ip_req = urllib.request.Request(
                    f"{lan_base}/api/auth/login",
                    data=json.dumps(
                        {"userId": "u10001", "token": "unit-test-secret-token-with-sufficient-length"}
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json", "X-Real-IP": "10.99.88.77"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_spoof_429:
                    urllib.request.urlopen(spoofed_ip_req, timeout=5)
                self.assertEqual(ctx_spoof_429.exception.code, 429)
                ctx_spoof_429.exception.close()
            finally:
                lan_hub.shutdown()
                lan_hub.server_close()

    def test_bounded_revocation_and_zero_trust_base_server_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "zt-state"
            ui_dir = Path(tmp) / "zt-ui"
            ui_dir.mkdir(parents=True)
            (ui_dir / "index.html").write_text(
                '<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">',
                encoding="utf-8",
            )
            store = BoundedRevocationStore(max_entries=3, backing_file=state_dir / "rev.json")
            for idx in range(5):
                store.revoke(f"tok-{idx}", 2_000_000_000 + idx)
            self.assertFalse(store.is_revoked("tok-0"))
            self.assertTrue(store.is_revoked("tok-4"))

            class DemoHandler(ZeroTrustPluginRequestHandler):
                def handle_api_get(self, base_prefix: str, sub_path: str, query: str) -> None:
                    if sub_path == "/api/ping":
                        if not self._require_auth(mutate=False):
                            return
                        self._send_json(200, {"ok": True, "pong": True})
                        return
                    super().handle_api_get(base_prefix, sub_path, query)

                def handle_api_post(self, base_prefix: str, sub_path: str) -> None:
                    if sub_path == "/api/echo":
                        if not self._require_auth(mutate=True):
                            return
                        data = self._read_json_object(allowed_keys={"msg"})
                        self._send_json(200, {"ok": True, "msg": data.get("msg")})
                        return
                    super().handle_api_post(base_prefix, sub_path)

            srv = ZeroTrustPluginHTTPServer(
                ("127.0.0.1", 0),
                DemoHandler,
                plugin_id="demo",
                ui_key="demo",
                cookie_name="xiaomi_demo_session",
                session_header_name="X-Demo-Session",
                state_dir=state_dir,
                ui_dir=ui_dir,
                user_id="u10001",
                trusted_proxy=True,
            )
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{srv.server_address[1]}/plugin/u10001/demo"
                jar = http.cookiejar.CookieJar()
                opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
                idx_req = urllib.request.Request(
                    f"{base}/index.html",
                    headers={
                        "X-Xiaomi-Client-Verify": "SUCCESS",
                        "X-Xiaomi-Client-DN": "CN=nas.10001.mobile",
                    },
                )
                with opener.open(idx_req, timeout=5) as r_idx:
                    html = r_idx.read().decode("utf-8")
                csrf = html.split('name="csrf" content="')[1].split('"')[0]
                demo_sess = html.split('name="sess" content="')[1].split('"')[0]

                echo_req = urllib.request.Request(
                    f"{base}/api/echo",
                    data=json.dumps({"msg": "hello"}).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "X-Demo-Session": demo_sess,
                        "X-CSRF-Token": csrf,
                    },
                    method="POST",
                )
                with opener.open(echo_req, timeout=5) as r_echo:
                    self.assertEqual(json.loads(r_echo.read().decode("utf-8"))["msg"], "hello")

                # Extra unexpected JSON field is rejected with 400
                extra_req = urllib.request.Request(
                    f"{base}/api/echo",
                    data=json.dumps({"msg": "hi", "shell": "rm -rf /"}).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "X-Demo-Session": demo_sess,
                        "X-CSRF-Token": csrf,
                    },
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_extra:
                    opener.open(extra_req, timeout=5)
                self.assertEqual(ctx_extra.exception.code, 400)
                ctx_extra.exception.close()
            finally:
                srv.shutdown()
                srv.server_close()

    def test_hub_server_persists_password_totp_revocations_and_freeze_across_restarts_outside_restore_scan(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            minas_dir = _create_fake_minas_checkout(root / "minas")
            catalog_dir = root / "catalog"
            signing_key = root / "keys" / "repo-private.pem"
            build_catalog(
                minas_dir=minas_dir,
                output_dir=catalog_dir,
                signing_key=signing_key,
                create_key=True,
                allow_unverified_source=True,
            )
            pub_key = catalog_dir / "repository-public.pem"
            nas_root = root / "nas-root"
            bootstrap_secret = "initial-bootstrap-secret-token-long-enough"
            signing_material = b"fixed-32-byte-session-signing-key!!"

            installer1 = HubInstaller(
                catalog_dir=catalog_dir,
                public_key=pub_key,
                user_id="u10001",
                root=nas_root,
                execute_system=False,
            )
            srv1 = HubWebServer(
                ("127.0.0.1", 0),
                installer=installer1,
                admin_secret=bootstrap_secret,
                dev=False,
                trusted_proxy=False,
                session_signing_key=signing_material,
            )
            try:
                self.assertEqual(srv1.state_dir, installer1.security_state_dir)
                self.assertNotEqual(srv1.state_dir, installer1.state_dir)
                srv1.lan_auth.set_custom_password(
                    current_secret=bootstrap_secret,
                    new_password="NewCustomOwnerPass#2026!",
                )
                totp_secret = srv1.lan_auth.begin_totp_enrollment(
                    current_secret="NewCustomOwnerPass#2026!"
                )
                code_step_10 = compute_totp_code(totp_secret, for_time=300)
                with unittest.mock.patch.object(srv1.lan_auth, "wall_clock", return_value=300.0):
                    srv1.lan_auth.confirm_totp_enrollment(code=code_step_10)
                srv1.revocation_store.revoke("revoked-jti-001", 2_000_000_000)
                for src_idx in range(3):
                    srv1.risk_controller.record_authenticated_anomaly(f"src-{src_idx}")
                    for _ in range(5):
                        try:
                            srv1.risk_controller.evaluate_and_record(
                                source_fingerprint=f"src-{src_idx}",
                                weight=8,
                                destructive=True,
                            )
                        except SecurityBoundaryError:
                            pass
                self.assertTrue((installer1.security_state_dir / "risk-freeze.json").is_file())
            finally:
                srv1.server_close()

            # Reconstruct fresh HubInstaller & HubWebServer without explicit `state_dir` (exact production path)
            installer2 = HubInstaller(
                catalog_dir=catalog_dir,
                public_key=pub_key,
                user_id="u10001",
                root=nas_root,
                execute_system=False,
            )
            # `restore_managed()` scans `state/*.json` for plugin manifests and MUST NOT choke on `security/*.json`
            self.assertEqual(installer2.restore_managed()["restored"], [])

            srv2 = HubWebServer(
                ("127.0.0.1", 0),
                installer=installer2,
                admin_secret=bootstrap_secret,
                dev=False,
                trusted_proxy=False,
                session_signing_key=signing_material,
            )
            try:
                self.assertTrue(srv2.lan_auth.public_status()["totpEnabled"])
                self.assertTrue(srv2.lan_auth.public_status()["customPasswordConfigured"])
                # Initial bootstrap password MUST no longer authenticate after restart!
                ok_boot, _, err_boot = srv2.lan_auth.authenticate_login(bootstrap_secret)
                self.assertFalse(ok_boot)
                self.assertEqual(err_boot, "INVALID_CREDENTIALS")
                # Custom password WITHOUT TOTP MUST be rejected!
                ok_nototp, _, err_nototp = srv2.lan_auth.authenticate_login("NewCustomOwnerPass#2026!")
                self.assertFalse(ok_nototp)
                self.assertEqual(err_nototp, "MFA_TOTP_REQUIRED")
                # Custom password + valid next-step TOTP succeeds
                with unittest.mock.patch.object(srv2.lan_auth, "wall_clock", return_value=360.0):
                    ok_valid, aal, _ = srv2.lan_auth.authenticate_login(
                        "NewCustomOwnerPass#2026!",
                        compute_totp_code(totp_secret, for_time=360),
                    )
                    self.assertTrue(ok_valid)
                    self.assertEqual(aal, "aal2")
                # Revoked token and persistent freeze state survive restart
                self.assertTrue(srv2.revocation_store.is_revoked("revoked-jti-001"))
                self.assertTrue(srv2.risk_controller.is_suspended())
            finally:
                srv2.server_close()

    def test_corrupted_existing_lan_auth_config_fails_closed_without_disabling_mfa(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            auth_file = Path(tmp) / "lan-auth.json"
            clock = FakeMonotonicClock(600.0)
            mgr1 = LanAuthManager(auth_file, bootstrap_secret="init-bootstrap-secret-2026", wall_clock=clock)
            totp_b32 = mgr1.begin_totp_enrollment(current_secret="init-bootstrap-secret-2026")
            mgr1.confirm_totp_enrollment(code=compute_totp_code(totp_b32, for_time=600))
            self.assertTrue(auth_file.is_file())

            # Truncate / corrupt the existing auth config file on disk
            auth_file.write_bytes(b"{truncated")

            mgr_corrupted = LanAuthManager(auth_file, bootstrap_secret="init-bootstrap-secret-2026", wall_clock=clock)
            ok, _, err_code = mgr_corrupted.authenticate_login("init-bootstrap-secret-2026")
            self.assertFalse(ok)
            self.assertEqual(err_code, "AUTH_CONFIG_CORRUPTED")
            self.assertTrue(mgr_corrupted.public_status().get("corrupted"))
            with self.assertRaises(SecurityBoundaryError) as ctx:
                mgr_corrupted.verify_step_up(candidate_secret="init-bootstrap-secret-2026")
            self.assertEqual(ctx.exception.code, "AUTH_CONFIG_CORRUPTED")
            self.assertEqual(ctx.exception.status, 503)

            # Schema-corrupted JSON (`totpEnabled: true` without `totpSecretB32`) ALSO fails closed
            atomic_write_private_json(auth_file, {"totpEnabled": True, "totpSecretB32": ""}, mode=0o600)
            mgr_schema_bad = LanAuthManager(auth_file, bootstrap_secret="init-bootstrap-secret-2026", wall_clock=clock)
            ok2, _, err_code2 = mgr_schema_bad.authenticate_login("init-bootstrap-secret-2026")
            self.assertFalse(ok2)
            self.assertEqual(err_code2, "AUTH_CONFIG_CORRUPTED")

            # Existing auth JSON missing both passwordHashHex and passwordSaltHex keys MUST also fail closed
            # rather than treating missing schema fields as "unconfigured bootstrap password"
            atomic_write_private_json(
                auth_file,
                {"totpEnabled": False, "totpSecretB32": None, "lastUsedTotpStep": None},
                mode=0o600,
            )
            mgr_missing_pw_keys = LanAuthManager(
                auth_file, bootstrap_secret="init-bootstrap-secret-2026", wall_clock=clock
            )
            ok3, _, err_code3 = mgr_missing_pw_keys.authenticate_login("init-bootstrap-secret-2026")
            self.assertFalse(ok3)
            self.assertEqual(err_code3, "AUTH_CONFIG_CORRUPTED")

            # Corrupted or schema-incomplete risk-freeze.json fails closed (`is_suspended() == True`)
            freeze_file = Path(tmp) / "risk-freeze.json"
            freeze_file.write_bytes(b"{corrupt-freeze")
            os.chmod(freeze_file, 0o600)
            ctrl_corrupt = GraduatedRiskController(freeze_file=freeze_file, clock=clock, wall_clock=clock)
            self.assertTrue(ctrl_corrupt.is_suspended())
            atomic_write_private_json(freeze_file, {}, mode=0o600)
            self.assertTrue(ctrl_corrupt.is_suspended())

            # Revocation persistence failure raises 503 REVOCATION_PERSIST_FAILED, and corrupt file fails closed
            rev_file = Path(tmp) / "revocations.json"
            rev_store = BoundedRevocationStore(backing_file=rev_file, wall_clock=clock)
            with unittest.mock.patch(
                "hub.security.atomic_write_private_json", side_effect=OSError("ENOSPC")
            ):
                with self.assertRaises(SecurityBoundaryError) as ctx_rev:
                    rev_store.revoke("tok-persist-fail", 999999)
                self.assertEqual(ctx_rev.exception.code, "REVOCATION_PERSIST_FAILED")
                self.assertEqual(ctx_rev.exception.status, 503)
            # In-memory revocation remains enforced even when disk persist failed
            self.assertTrue(rev_store.is_revoked("tok-persist-fail"))

            rev_file.write_bytes(b"{broken-revocations")
            os.chmod(rev_file, 0o600)
            rev_corrupt = BoundedRevocationStore(backing_file=rev_file, wall_clock=clock)
            self.assertTrue(rev_corrupt.is_revoked("any-session-token"))

    def test_self_audit_sandbox_auth_persistence_and_identity_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clock = FakeMonotonicClock(1200.0)

            # 1. DataPoolSandbox.create_subdirectory blocks symlinked/non-dir pool mount & intermediate symlinks
            bad_pool_file = root / "not-a-dir-pool"
            bad_pool_file.write_text("file", encoding="utf-8")
            sb_bad_mount = DataPoolSandbox(pool_mount=bad_pool_file, owner_id="u10001")
            with self.assertRaises(SecurityBoundaryError) as ctx_mount:
                sb_bad_mount.create_subdirectory("/nas/pool0/u10001/data", "SubA")
            self.assertEqual(ctx_mount.exception.code, "SYMLINK_ESCAPE_DENIED")

            real_pool = root / "real-pool0"
            (real_pool / "u10001" / "data").mkdir(parents=True)
            (real_pool / "outside-target").mkdir(parents=True)
            can_symlink = True
            try:
                (real_pool / "u10001" / "data" / "EscapeDir").symlink_to(
                    real_pool / "outside-target", target_is_directory=True
                )
            except OSError:
                can_symlink = False
            if can_symlink:
                sb_sym = DataPoolSandbox(pool_mount=real_pool, owner_id="u10001")
                with self.assertRaises(SecurityBoundaryError) as ctx_esc:
                    sb_sym.create_subdirectory("/nas/pool0/u10001/data/EscapeDir", "Nested")
                self.assertEqual(ctx_esc.exception.code, "SYMLINK_ESCAPE_DENIED")
                self.assertFalse((real_pool / "outside-target" / "Nested").exists())

            # 2. LanAuthManager._persist_locked rolls back password, TOTP confirm/disable, and TOTP step replay
            auth_file = root / "lan-auth-rollback.json"
            mgr = LanAuthManager(auth_file, bootstrap_secret="init-bootstrap-secret-2026", wall_clock=clock)
            pending_b32 = mgr.begin_totp_enrollment(current_secret="init-bootstrap-secret-2026")
            valid_code = compute_totp_code(pending_b32, for_time=1200)
            with unittest.mock.patch("hub.security.atomic_write_private_json", side_effect=OSError("ENOSPC")):
                with self.assertRaises(SecurityBoundaryError) as ctx_pw:
                    mgr.set_custom_password(
                        current_secret="init-bootstrap-secret-2026",
                        new_password="ChangedCustomPass#2026!",
                    )
                self.assertEqual(ctx_pw.exception.code, "AUTH_PERSIST_FAILED")
                self.assertEqual(ctx_pw.exception.status, 503)
                with self.assertRaises(SecurityBoundaryError) as ctx_totp:
                    mgr.confirm_totp_enrollment(code=valid_code)
                self.assertEqual(ctx_totp.exception.code, "AUTH_PERSIST_FAILED")
            self.assertFalse(mgr.public_status()["customPasswordConfigured"])
            self.assertFalse(mgr.public_status()["totpEnabled"])
            ok_boot, aal_boot, _ = mgr.authenticate_login("init-bootstrap-secret-2026")
            self.assertTrue(ok_boot)
            self.assertEqual(aal_boot, "aal1")

            mgr.confirm_totp_enrollment(code=valid_code)
            clock.advance(60.0)
            next_code = compute_totp_code(pending_b32, for_time=1260)
            with unittest.mock.patch("hub.security.atomic_write_private_json", side_effect=OSError("ENOSPC")):
                with self.assertRaises(SecurityBoundaryError) as ctx_dis:
                    mgr.disable_totp(current_secret="init-bootstrap-secret-2026", totp_code=next_code)
                self.assertEqual(ctx_dis.exception.code, "AUTH_PERSIST_FAILED")
                ok_replay_fail, _, err_replay_fail = mgr.authenticate_login("init-bootstrap-secret-2026", next_code)
                self.assertFalse(ok_replay_fail)
                self.assertEqual(err_replay_fail, "AUTH_PERSIST_FAILED")
            self.assertTrue(mgr.public_status()["totpEnabled"])
            ok_after, aal_after, _ = mgr.authenticate_login("init-bootstrap-secret-2026", next_code)
            self.assertTrue(ok_after)
            self.assertEqual(aal_after, "aal2")

            # 3. ZeroTrustPluginRequestHandler rejects empty/mismatched X-Xiaomi-Authenticated-User and honors risk_weight=0
            zt_ui = root / "zt-ui"
            zt_ui.mkdir()
            (zt_ui / "index.html").write_text("<html>__CSRF_TOKEN__ __SESSION_TOKEN__</html>", encoding="utf-8")

            class ProbePluginHandler(ZeroTrustPluginRequestHandler):
                def handle_api_get(self, base_prefix: str, sub_path: str, query: str) -> None:
                    if sub_path == "/api/ping":
                        if not self._require_auth(mutate=False):
                            return
                        self._send_json(200, {"ok": True})
                        return
                    super().handle_api_get(base_prefix, sub_path, query)

                def handle_api_post(self, base_prefix: str, sub_path: str) -> None:
                    if sub_path == "/api/zero-weight":
                        if not self._require_auth(mutate=True, risk_weight=0):
                            return
                        self._drain_small_request_body()
                        self._send_json(200, {"ok": True})
                        return
                    super().handle_api_post(base_prefix, sub_path)

            zt_srv = ZeroTrustPluginHTTPServer(
                ("127.0.0.1", 0),
                ProbePluginHandler,
                plugin_id="probe",
                ui_key="probe",
                cookie_name="xiaomi_probe_session",
                session_header_name="X-Probe-Session",
                state_dir=root / "zt-state",
                ui_dir=zt_ui,
                user_id="u10001",
                dev=False,
                trusted_proxy=True,
                proxy_token="proxy-tok-1",
                require_account_header=False,
            )
            t_zt = threading.Thread(target=zt_srv.serve_forever, daemon=True)
            t_zt.start()
            try:
                zt_base = f"http://127.0.0.1:{zt_srv.server_address[1]}/plugin/10001/probe"
                trusted_mtls = {
                    "X-Xiaomi-Proxy-Token": "proxy-tok-1",
                    "X-Xiaomi-Client-Verify": "SUCCESS",
                    "X-Xiaomi-Client-DN": "CN=nas.10001.client",
                }
                for bad_acct in ("", "   ", "u10002"):
                    req_bad = urllib.request.Request(
                        f"{zt_base}/api/ping",
                        headers={**trusted_mtls, "X-Xiaomi-Authenticated-User": bad_acct},
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx_id:
                        urllib.request.urlopen(req_bad, timeout=5)
                    self.assertEqual(ctx_id.exception.code, 403)
                    ctx_id.exception.close()

                # Bootstrap session via index.html with valid matching account header, then call risk_weight=0 POST
                jar = http.cookiejar.CookieJar()
                opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
                idx_req = urllib.request.Request(
                    f"{zt_base}/index.html",
                    headers={**trusted_mtls, "X-Xiaomi-Authenticated-User": "u10001"},
                )
                with opener.open(idx_req, timeout=5) as resp_idx:
                    idx_html = resp_idx.read().decode("utf-8")
                csrf_tok, sess_tok = idx_html.replace("<html>", "").replace("</html>", "").split(" ", 1)
                with unittest.mock.patch.object(
                    zt_srv.risk_controller,
                    "evaluate_and_record",
                    side_effect=AssertionError("risk_weight=0 must skip evaluate_and_record"),
                ):
                    post_req = urllib.request.Request(
                        f"{zt_base}/api/zero-weight",
                        data=b"{}",
                        headers={
                            **trusted_mtls,
                            "X-Xiaomi-Authenticated-User": "u10001",
                            "X-Probe-Session": sess_tok,
                            "X-CSRF-Token": csrf_tok,
                            "Content-Type": "application/json",
                        },
                        method="POST",
                    )
                    with opener.open(post_req, timeout=5) as resp_post:
                        self.assertEqual(json.loads(resp_post.read().decode("utf-8"))["ok"], True)
            finally:
                zt_srv.shutdown()
                zt_srv.server_close()

            # 4. HubRequestHandler enforces empty account-header rejection & strict string JSON login fields
            minas = _create_fake_minas_checkout(root)
            cat_dir = root / "hub-cat"
            build_catalog(
                minas_dir=minas,
                output_dir=cat_dir,
                signing_key=root / "keys" / "hub.pem",
                create_key=True,
                allow_unverified_source=True,
                plugin_ids=["devicemanager"],
            )
            nas_root = root / "hub-nas"
            (nas_root / "data" / "plugin").mkdir(parents=True, exist_ok=True)
            hub_inst = HubInstaller(
                catalog_dir=cat_dir,
                public_key=cat_dir / "repository-public.pem",
                user_id="u10001",
                root=nas_root,
                execute_system=False,
            )
            hub_srv = HubWebServer(
                ("127.0.0.1", 0),
                installer=hub_inst,
                admin_secret="unit-test-secret-token-with-sufficient-length",
                dev=False,
                trusted_proxy=True,
                proxy_token="hub-proxy-tok",
            )
            t_hub = threading.Thread(target=hub_srv.serve_forever, daemon=True)
            t_hub.start()
            try:
                hub_base = f"http://127.0.0.1:{hub_srv.server_address[1]}"
                bad_hdr_req = urllib.request.Request(
                    f"{hub_base}/plugin/10001/pluginhub/api/status",
                    headers={
                        "X-Xiaomi-Proxy-Token": "hub-proxy-tok",
                        "X-Xiaomi-Client-Verify": "SUCCESS",
                        "X-Xiaomi-Client-DN": "CN=nas.10001.client",
                        "X-Xiaomi-Authenticated-User": "",
                    },
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_hub_id:
                    urllib.request.urlopen(bad_hdr_req, timeout=5)
                self.assertEqual(ctx_hub_id.exception.code, 403)
                ctx_hub_id.exception.close()

                non_str_login = urllib.request.Request(
                    f"{hub_base}/api/auth/login",
                    data=json.dumps({"userId": ["u10001"], "token": 12345}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_bad_login:
                    urllib.request.urlopen(non_str_login, timeout=5)
                self.assertEqual(ctx_bad_login.exception.code, 400)
                ctx_bad_login.exception.close()
            finally:
                hub_srv.shutdown()
                hub_srv.server_close()


if __name__ == "__main__":
    unittest.main()

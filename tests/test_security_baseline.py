"""Verification suite for docs/SECURITY_ARCHITECTURE.md zero-trust backend primitives."""

from __future__ import annotations

import http.client
import http.cookiejar
import json
import os
import socket
import stat
import tempfile
import threading
import unittest
import unittest.mock
import urllib.error
import urllib.request
from pathlib import Path

import adapters.devicemanager.runtime.server as dm_server
import hub.server as hub_server_mod
from hub.installer import HubError, HubInstaller
from hub.registry import RegistryError, atomic_write_json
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
            # Overflow bumps epoch rather than resurrecting earlier unexpired revoked tokens
            self.assertEqual(store.epoch, 1)
            self.assertTrue(store.is_revoked("tok-0"))
            self.assertTrue(store.is_revoked("tok-4"))
            self.assertFalse(store.is_revoked("2000000005.u10001.app_proxy.aal1.1.fresh.sig"))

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

    def test_totp_same_step_rotation_http_malformed_inputs_sanitized_hub_errors_and_registry_atomic_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clock = FakeMonotonicClock(1_760_001_200.0)  # step 58666706 + 40 -> clean step

            # 1. Same-step TOTP rotation succeeds without waiting 30s, keeps monotonic step, and rolls back cleanly
            auth_file = root / "security" / "lan-auth.json"
            mgr = LanAuthManager(auth_file, bootstrap_secret="boot-secret-2026-long", wall_clock=clock)
            secret_1 = mgr.begin_totp_enrollment(current_secret="boot-secret-2026-long")
            code_1 = compute_totp_code(secret_1, for_time=int(clock()))
            mgr.confirm_totp_enrollment(code=code_1)

            clock.advance(60.0)
            step_rot = int(clock()) // 30
            code_1_rot = compute_totp_code(secret_1, for_time=int(clock()))
            secret_2 = mgr.begin_totp_enrollment(
                current_secret="boot-secret-2026-long",
                totp_code=code_1_rot,
            )
            code_2_same_step = compute_totp_code(secret_2, for_time=int(clock()))
            with unittest.mock.patch("hub.security.atomic_write_private_json", side_effect=OSError("disk full")):
                with self.assertRaises(SecurityBoundaryError) as ctx_rot_fail:
                    mgr.confirm_totp_enrollment(code=code_2_same_step)
                self.assertEqual(ctx_rot_fail.exception.code, "AUTH_PERSIST_FAILED")
            # Rollback preserves original active secret_1 and pending secret_2
            mgr.confirm_totp_enrollment(code=code_2_same_step)
            self.assertEqual(json.loads(auth_file.read_text(encoding="utf-8"))["lastUsedTotpStep"], step_rot)
            # Replay of code_2 within the same step is rejected; next step succeeds
            ok_replay, _, _ = mgr.authenticate_login("boot-secret-2026-long", code_2_same_step)
            self.assertFalse(ok_replay)
            # Rotating via delta=-1 when lastUsedTotpStep is ahead MUST NOT regress lastUsedTotpStep
            code_2_prev = compute_totp_code(secret_2, for_time=(step_rot - 1) * 30)
            clock.advance(30.0)
            code_2_next = compute_totp_code(secret_2, for_time=int(clock()))
            secret_3 = mgr.begin_totp_enrollment(
                current_secret="boot-secret-2026-long",
                totp_code=code_2_next,
            )
            # At step_rot + 1, confirm secret_3 with delta=-1 (step_rot < lastUsedTotpStep == step_rot + 1)
            code_3_delta_minus_1 = compute_totp_code(secret_3, for_time=step_rot * 30)
            self.assertNotEqual(code_2_prev, "")
            mgr.confirm_totp_enrollment(code=code_3_delta_minus_1)
            self.assertEqual(json.loads(auth_file.read_text(encoding="utf-8"))["lastUsedTotpStep"], step_rot + 1)

            # 2. DataPoolSandbox.list_directories skips symlinks and tolerates TOCTOU OSError/swap
            pool_mount = root / "pool0"
            good_dir = pool_mount / "u10001" / "data" / "Media"
            outside_dir = root / "outside-secret"
            good_dir.mkdir(parents=True)
            outside_dir.mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount=pool_mount, owner_id="u10001")
            can_symlink = True
            try:
                (pool_mount / "u10001" / "data" / "SymLinkDir").symlink_to(outside_dir, target_is_directory=True)
            except OSError:
                can_symlink = False
            self.assertEqual(
                sandbox.list_directories(),
                ["/nas/pool0/u10001/data", "/nas/pool0/u10001/data/Media"],
            )
            real_lstat = os.lstat
            lstat_calls = {"count": 0}

            def flaky_lstat(path_arg: os.PathLike[str] | str, *args: object, **kwargs: object) -> os.stat_result:
                res = real_lstat(path_arg, *args, **kwargs)
                if Path(path_arg) == good_dir:
                    lstat_calls["count"] += 1
                    if lstat_calls["count"] == 2:
                        raise FileNotFoundError("vanished during TOCTOU race")
                return res

            with unittest.mock.patch("hub.security.os.lstat", side_effect=flaky_lstat):
                self.assertEqual(sandbox.list_directories(), ["/nas/pool0/u10001/data"])

            # 3. ZeroTrustPluginRequestHandler handles malformed URL, CookieError, %00, and empty Host + Origin
            zt_ui = root / "zt-ui-2"
            zt_ui.mkdir()
            (zt_ui / "index.html").write_text("<html>__CSRF_TOKEN__ __SESSION_TOKEN__</html>", encoding="utf-8")

            class ProbeHandler2(ZeroTrustPluginRequestHandler):
                def handle_api_get(self, base_prefix: str, sub_path: str, query: str) -> None:
                    if sub_path == "/api/ping":
                        if not self._require_auth(mutate=False):
                            return
                        self._send_json(200, {"ok": True})
                        return
                    super().handle_api_get(base_prefix, sub_path, query)

                def handle_api_post(self, base_prefix: str, sub_path: str) -> None:
                    if sub_path == "/api/ok":
                        if not self._require_auth(mutate=True):
                            return
                        self._drain_small_request_body()
                        self._send_json(200, {"ok": True})
                        return
                    super().handle_api_post(base_prefix, sub_path)

            zt_srv = ZeroTrustPluginHTTPServer(
                ("127.0.0.1", 0),
                ProbeHandler2,
                plugin_id="probe",
                ui_key="probe",
                cookie_name="xiaomi_probe_session",
                session_header_name="X-Probe-Session",
                state_dir=root / "zt-state-2",
                ui_dir=zt_ui,
                user_id="u10001",
                dev=False,
                trusted_proxy=True,
                proxy_token="proxy-tok-2",
            )
            t_zt = threading.Thread(target=zt_srv.serve_forever, daemon=True)
            t_zt.start()
            try:
                port = zt_srv.server_address[1]
                mtls_hdrs = {
                    "X-Xiaomi-Proxy-Token": "proxy-tok-2",
                    "X-Xiaomi-Client-Verify": "SUCCESS",
                    "X-Xiaomi-Client-DN": "CN=nas.10001.client",
                    "X-Xiaomi-Authenticated-User": "u10001",
                }
                with urllib.request.urlopen(
                    urllib.request.Request(f"http://127.0.0.1:{port}/plugin/10001/probe/index.html", headers=mtls_hdrs),
                    timeout=5,
                ) as resp_idx:
                    zt_csrf, zt_sess = resp_idx.read().decode("utf-8").replace("<html>", "").replace("</html>", "").split(" ", 1)

                for method, req_target in (("GET", "http://[::1/bad"), ("POST", "http://[::1/bad")):
                    req_lines = [
                        f"{method} {req_target} HTTP/1.1",
                        f"Host: 127.0.0.1:{port}",
                        "Connection: close",
                    ]
                    body_bytes = b"{}" if method == "POST" else b""
                    if method == "POST":
                        req_lines.append(f"Content-Length: {len(body_bytes)}")
                    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                        sock.sendall(("\r\n".join(req_lines) + "\r\n\r\n").encode("ascii") + body_bytes)
                        resp = http.client.HTTPResponse(sock)
                        resp.begin()
                        self.assertEqual(resp.status, 400)
                        self.assertEqual(json.loads(resp.read().decode("utf-8"))["errorCode"], "INVALID_URL")

                # Null byte in static path -> 404 (not 500)
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request("GET", "/plugin/10001/probe/evil%00.js", headers={**mtls_hdrs, "X-Probe-Session": zt_sess})
                    resp_null = conn.getresponse()
                    self.assertEqual(resp_null.status, 404)
                    resp_null.read()
                finally:
                    conn.close()

                # Malformed Cookie header (CookieError) -> 401 (no unhandled exception)
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request("GET", "/plugin/10001/probe/api/ping", headers={"Cookie": "bad=1; $Port"})
                    resp_cookie = conn.getresponse()
                    self.assertEqual(resp_cookie.status, 401)
                    resp_cookie.read()
                finally:
                    conn.close()

                # Empty Host + Origin on POST mutation -> 403 CROSS_ORIGIN_DENIED
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.putrequest("POST", "/plugin/10001/probe/api/ok", skip_host=True)
                    conn.putheader("Host", "")
                    conn.putheader("Origin", f"http://127.0.0.1:{port}")
                    conn.putheader("Content-Type", "application/json")
                    conn.putheader("Content-Length", "2")
                    conn.putheader("X-Probe-Session", zt_sess)
                    conn.putheader("X-CSRF-Token", zt_csrf)
                    for hk, hv in mtls_hdrs.items():
                        conn.putheader(hk, hv)
                    conn.endheaders(b"{}")
                    resp_empty_host = conn.getresponse()
                    self.assertEqual(resp_empty_host.status, 403)
                    self.assertEqual(json.loads(resp_empty_host.read().decode("utf-8"))["errorCode"], "CROSS_ORIGIN_DENIED")
                finally:
                    conn.close()
            finally:
                zt_srv.shutdown()
                zt_srv.server_close()

            # 4. HubRequestHandler enforces login Origin/empty-Host, CookieError, INVALID_URL, %00, and sanitized HubErrors
            minas = _create_fake_minas_checkout(root)
            cat_dir = root / "hub-cat-2"
            build_catalog(
                minas_dir=minas,
                output_dir=cat_dir,
                signing_key=root / "keys" / "hub2.pem",
                create_key=True,
                allow_unverified_source=True,
                plugin_ids=["devicemanager"],
            )
            nas_root = root / "hub-nas-2"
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
                trusted_proxy=False,
            )
            t_hub = threading.Thread(target=hub_srv.serve_forever, daemon=True)
            t_hub.start()
            try:
                hport = hub_srv.server_address[1]
                # Cross-origin & malformed Origin on /api/auth/login -> 403 CROSS_ORIGIN_DENIED
                for bad_origin, hdr_host in (
                    ("https://evil.example", f"127.0.0.1:{hport}"),
                    ("http://[::1", f"127.0.0.1:{hport}"),
                    (f"http://127.0.0.1:{hport}", ""),
                ):
                    conn = http.client.HTTPConnection("127.0.0.1", hport, timeout=5)
                    try:
                        conn.putrequest("POST", "/api/auth/login", skip_host=True)
                        conn.putheader("Host", hdr_host)
                        conn.putheader("Origin", bad_origin)
                        conn.putheader("Content-Type", "application/json")
                        payload_b = json.dumps({"userId": "u10001", "token": "unit-test-secret-token-with-sufficient-length"}).encode("utf-8")
                        conn.putheader("Content-Length", str(len(payload_b)))
                        conn.endheaders(payload_b)
                        r_orig = conn.getresponse()
                        self.assertEqual(r_orig.status, 403)
                        self.assertEqual(json.loads(r_orig.read().decode("utf-8"))["errorCode"], "CROSS_ORIGIN_DENIED")
                    finally:
                        conn.close()

                # Malformed URL, %00 static, and CookieError
                for method, path_arg in (("GET", "http://[::1/bad"), ("POST", "http://[::1/bad")):
                    req_lines = [
                        f"{method} {path_arg} HTTP/1.1",
                        f"Host: 127.0.0.1:{hport}",
                        "Connection: close",
                    ]
                    body_bytes = b"{}" if method == "POST" else b""
                    if method == "POST":
                        req_lines.append(f"Content-Length: {len(body_bytes)}")
                    with socket.create_connection(("127.0.0.1", hport), timeout=5) as sock:
                        sock.sendall(("\r\n".join(req_lines) + "\r\n\r\n").encode("ascii") + body_bytes)
                        r_url = http.client.HTTPResponse(sock)
                        r_url.begin()
                        self.assertEqual(r_url.status, 400)
                        self.assertEqual(json.loads(r_url.read().decode("utf-8"))["errorCode"], "INVALID_URL")

                conn = http.client.HTTPConnection("127.0.0.1", hport, timeout=5)
                try:
                    conn.request("GET", "/assets/hub-store%00.js")
                    r_null = conn.getresponse()
                    self.assertEqual(r_null.status, 404)
                    r_null.read()
                finally:
                    conn.close()

                conn = http.client.HTTPConnection("127.0.0.1", hport, timeout=5)
                try:
                    conn.request("GET", "/api/catalog", headers={"Cookie": "bad=1; $Port"})
                    r_cook = conn.getresponse()
                    self.assertEqual(r_cook.status, 401)
                    r_cook.read()
                finally:
                    conn.close()

                # Login legitimately via LAN direct endpoint to test sanitized HubError responses
                login_req = urllib.request.Request(
                    f"http://127.0.0.1:{hport}/api/auth/login",
                    data=json.dumps({"userId": "u10001", "token": "unit-test-secret-token-with-sufficient-length"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(login_req, timeout=5) as r_log:
                    auth_data = json.loads(r_log.read().decode("utf-8"))
                hub_hdrs = {
                    "Content-Type": "application/json",
                    "X-Hub-Session": auth_data["sessionToken"],
                    "X-CSRF-Token": auth_data["csrfToken"],
                }

                with unittest.mock.patch.object(hub_inst, "catalog_status", side_effect=HubError("SECRET_INTERNAL_CATALOG_DIAG")):
                    with self.assertRaises(urllib.error.HTTPError) as ctx_cat:
                        urllib.request.urlopen(
                            urllib.request.Request(f"http://127.0.0.1:{hport}/api/catalog", headers={"X-Hub-Session": auth_data["sessionToken"]}),
                            timeout=5,
                        )
                    self.assertEqual(ctx_cat.exception.code, 500)
                    cat_raw = ctx_cat.exception.read().decode("utf-8")
                    ctx_cat.exception.close()
                    self.assertEqual(json.loads(cat_raw)["errorCode"], "CATALOG_LOAD_FAILED")
                    self.assertNotIn("SECRET_INTERNAL_CATALOG_DIAG", cat_raw)

                with self.assertRaises(urllib.error.HTTPError) as ctx_bad_req:
                    urllib.request.urlopen(
                        urllib.request.Request(f"http://127.0.0.1:{hport}/api/install", data=b"{}", headers=hub_hdrs, method="POST"),
                        timeout=5,
                    )
                self.assertEqual(ctx_bad_req.exception.code, 400)
                self.assertEqual(json.loads(ctx_bad_req.exception.read().decode("utf-8"))["errorCode"], "INVALID_REQUEST")
                ctx_bad_req.exception.close()

                self.assertTrue(hub_server_mod.MUTATION_LOCK.acquire(blocking=False))
                try:
                    with self.assertRaises(urllib.error.HTTPError) as ctx_busy:
                        urllib.request.urlopen(
                            urllib.request.Request(
                                f"http://127.0.0.1:{hport}/api/install",
                                data=json.dumps({"id": "devicemanager"}).encode("utf-8"),
                                headers=hub_hdrs,
                                method="POST",
                            ),
                            timeout=5,
                        )
                    self.assertEqual(ctx_busy.exception.code, 409)
                    self.assertEqual(json.loads(ctx_busy.exception.read().decode("utf-8"))["errorCode"], "OPERATION_IN_PROGRESS")
                    ctx_busy.exception.close()
                finally:
                    hub_server_mod.MUTATION_LOCK.release()

                with unittest.mock.patch.object(hub_inst, "install", side_effect=HubError("Package not found in catalog: nonexistent")):
                    with self.assertRaises(urllib.error.HTTPError) as ctx_na:
                        urllib.request.urlopen(
                            urllib.request.Request(
                                f"http://127.0.0.1:{hport}/api/install",
                                data=json.dumps({"id": "nonexistent"}).encode("utf-8"),
                                headers=hub_hdrs,
                                method="POST",
                            ),
                            timeout=5,
                        )
                    self.assertEqual(ctx_na.exception.code, 400)
                    na_raw = ctx_na.exception.read().decode("utf-8")
                    ctx_na.exception.close()
                    self.assertEqual(json.loads(na_raw)["errorCode"], "PLUGIN_NOT_AVAILABLE")

                with unittest.mock.patch.object(hub_inst, "uninstall", side_effect=HubError("systemctl stderr /secret/unit/leak")):
                    with self.assertRaises(urllib.error.HTTPError) as ctx_op:
                        urllib.request.urlopen(
                            urllib.request.Request(
                                f"http://127.0.0.1:{hport}/api/uninstall",
                                data=json.dumps({"id": "devicemanager"}).encode("utf-8"),
                                headers=hub_hdrs,
                                method="POST",
                            ),
                            timeout=5,
                        )
                    self.assertEqual(ctx_op.exception.code, 400)
                    op_raw = ctx_op.exception.read().decode("utf-8")
                    ctx_op.exception.close()
                    self.assertEqual(json.loads(op_raw)["errorCode"], "PLUGIN_OPERATION_FAILED")
                    self.assertNotIn("/secret/unit/leak", op_raw)
            finally:
                hub_srv.shutdown()
                hub_srv.server_close()

            # 5. hub.registry.atomic_write_json refuses directories/symlinks and leaves no leftover temp files
            reg_dir = root / "reg-atomic"
            reg_target = reg_dir / "demo.json"
            atomic_write_json(reg_target, {"ok": 1})
            self.assertEqual(json.loads(reg_target.read_text(encoding="utf-8")), {"ok": 1})
            self.assertEqual([p.name for p in reg_dir.iterdir()], ["demo.json"])
            with self.assertRaises(RegistryError):
                atomic_write_json(reg_dir, {"bad": True})
            if can_symlink:
                outside_reg = root / "outside-reg.json"
                outside_reg.write_text('{"keep":true}\n', encoding="utf-8")
                sym_reg = reg_dir / "sym.json"
                sym_reg.symlink_to(outside_reg)
                with self.assertRaises(RegistryError):
                    atomic_write_json(sym_reg, {"pwned": True})
                self.assertEqual(outside_reg.read_text(encoding="utf-8"), '{"keep":true}\n')

    def test_hub_password_and_http_login_preserve_boundary_spaces(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            minas = _create_fake_minas_checkout(root)
            cat_dir = root / "hub-cat-pw-spaces"
            build_catalog(
                minas_dir=minas,
                output_dir=cat_dir,
                signing_key=root / "keys" / "hub-spaces.pem",
                create_key=True,
                allow_unverified_source=True,
                plugin_ids=["devicemanager"],
            )
            nas_root = root / "hub-nas-pw-spaces"
            (nas_root / "data" / "plugin").mkdir(parents=True, exist_ok=True)
            hub_inst = HubInstaller(
                catalog_dir=cat_dir,
                public_key=cat_dir / "repository-public.pem",
                user_id="u10001",
                root=nas_root,
                execute_system=False,
            )
            boot_secret = "bootstrap-secret-token-long-enough"
            hub_srv = HubWebServer(
                ("127.0.0.1", 0),
                installer=hub_inst,
                admin_secret=boot_secret,
                dev=False,
                trusted_proxy=False,
            )
            t_hub = threading.Thread(target=hub_srv.serve_forever, daemon=True)
            t_hub.start()
            try:
                hport = hub_srv.server_address[1]
                base = f"http://127.0.0.1:{hport}"

                # 1. Login with bootstrap secret
                boot_req = urllib.request.Request(
                    f"{base}/api/auth/login",
                    data=json.dumps({"userId": "u10001", "token": boot_secret}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(boot_req, timeout=5) as r_boot:
                    boot_auth = json.loads(r_boot.read().decode("utf-8"))
                hdrs = {
                    "Content-Type": "application/json",
                    "X-Hub-Session": boot_auth["sessionToken"],
                    "X-CSRF-Token": boot_auth["csrfToken"],
                }

                # 2. Whitespace-only password is still rejected as WEAK_PASSWORD
                with self.assertRaises(urllib.error.HTTPError) as ctx_ws:
                    urllib.request.urlopen(
                        urllib.request.Request(
                            f"{base}/api/auth/password",
                            data=json.dumps({"currentToken": boot_secret, "newPassword": " " * 16}).encode("utf-8"),
                            headers=hdrs,
                            method="POST",
                        ),
                        timeout=5,
                    )
                self.assertEqual(ctx_ws.exception.code, 400)
                self.assertEqual(json.loads(ctx_ws.exception.read().decode("utf-8"))["errorCode"], "WEAK_PASSWORD")
                ctx_ws.exception.close()

                # 3. Set valid custom password with leading and trailing spaces
                spaced_pw = "  OwnerPass#2026!  "
                set_req = urllib.request.Request(
                    f"{base}/api/auth/password",
                    data=json.dumps({"currentToken": boot_secret, "newPassword": spaced_pw}).encode("utf-8"),
                    headers=hdrs,
                    method="POST",
                )
                with urllib.request.urlopen(set_req, timeout=5) as r_set:
                    self.assertTrue(json.loads(r_set.read().decode("utf-8"))["customPasswordConfigured"])

                # 4. Stripped version MUST fail; verbatim password with boundary spaces MUST succeed!
                with self.assertRaises(urllib.error.HTTPError) as ctx_stripped:
                    urllib.request.urlopen(
                        urllib.request.Request(
                            f"{base}/api/auth/login",
                            data=json.dumps({"userId": "u10001", "token": spaced_pw.strip()}).encode("utf-8"),
                            headers={"Content-Type": "application/json"},
                            method="POST",
                        ),
                        timeout=5,
                    )
                self.assertEqual(ctx_stripped.exception.code, 401)
                self.assertEqual(
                    json.loads(ctx_stripped.exception.read().decode("utf-8"))["errorCode"],
                    "INVALID_CREDENTIALS",
                )
                ctx_stripped.exception.close()

                spaced_req = urllib.request.Request(
                    f"{base}/api/auth/login",
                    data=json.dumps({"userId": " u10001 ", "token": spaced_pw}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(spaced_req, timeout=5) as r_spaced:
                    spaced_auth = json.loads(r_spaced.read().decode("utf-8"))
                self.assertTrue(spaced_auth["ok"])
                self.assertEqual(spaced_auth["userId"], "u10001")
                self.assertTrue(spaced_auth["sessionToken"])
            finally:
                hub_srv.shutdown()
                hub_srv.server_close()

    def test_data_pool_sandbox_preserves_valid_boundary_spaces_and_rejects_whitespace_segments(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pool_mount = Path(tmp) / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount=pool_mount, owner_id="u10001")

            # Normalize preserves leading/trailing spaces inside segment names
            norm_lead, _ = sandbox.normalize_logical_and_host_path("/nas/pool0/u10001/data/ Photos")
            self.assertEqual(norm_lead, "/nas/pool0/u10001/data/ Photos")
            norm_trail, _ = sandbox.normalize_logical_and_host_path("/nas/pool0/u10001/data/Archive ")
            self.assertEqual(norm_trail, "/nas/pool0/u10001/data/Archive ")

            # Reject leading space before `/`, whitespace-only segments, and invalid subfolder names
            for bad_path in (
                " /nas/pool0/u10001/data/Photos",
                "/nas/pool0/u10001/data/   ",
                "/nas/pool0/u10001/data/ /Nested",
            ):
                with self.assertRaises(SecurityBoundaryError):
                    sandbox.normalize_logical_and_host_path(bad_path)

            for bad_sub in ("", "   ", ".", "..", "/sub", "sub/", r"a\b"):
                with self.assertRaises(SecurityBoundaryError) as ctx_sub:
                    sandbox.create_subdirectory("/nas/pool0/u10001/data", bad_sub)
                self.assertEqual(ctx_sub.exception.code, "INVALID_SUBFOLDER_NAME")

            with self.assertRaises(SecurityBoundaryError):
                sandbox.list_directories("   ")

            # Leading space works identically on Windows & Linux disks
            lead_dir = sandbox.create_subdirectory("/nas/pool0/u10001/data", " Photos")
            self.assertEqual(lead_dir, "/nas/pool0/u10001/data/ Photos")
            lead_child = sandbox.create_subdirectory(lead_dir, " 2026")
            self.assertEqual(lead_child, "/nas/pool0/u10001/data/ Photos/ 2026")
            self.assertIn("/nas/pool0/u10001/data/ Photos/ 2026", sandbox.list_directories(lead_dir))

            # Trailing space coexistence on disk (POSIX filesystems preserve trailing space; Win32 strips trailing space)
            if os.name != "nt":
                plain = sandbox.create_subdirectory("/nas/pool0/u10001/data", "Archive")
                spaced = sandbox.create_subdirectory("/nas/pool0/u10001/data", "Archive ")
                self.assertEqual(plain, "/nas/pool0/u10001/data/Archive")
                self.assertEqual(spaced, "/nas/pool0/u10001/data/Archive ")
                nested_spaced = sandbox.create_subdirectory(spaced, "2026 ")
                self.assertEqual(nested_spaced, "/nas/pool0/u10001/data/Archive /2026 ")
                self.assertEqual(
                    sandbox.list_directories("/nas/pool0/u10001/data/Archive "),
                    ["/nas/pool0/u10001/data/Archive ", "/nas/pool0/u10001/data/Archive /2026 "],
                )
                self.assertEqual(
                    sandbox.list_directories("/nas/pool0/u10001/data/Archive"),
                    ["/nas/pool0/u10001/data/Archive"],
                )

    def test_hub_login_rate_limiter_excludes_totp_prompt_and_server_storage_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            minas = _create_fake_minas_checkout(root)
            cat_dir = root / "hub-cat-limiter"
            build_catalog(
                minas_dir=minas,
                output_dir=cat_dir,
                signing_key=root / "keys" / "hub-lim.pem",
                create_key=True,
                allow_unverified_source=True,
                plugin_ids=["devicemanager"],
            )
            nas_root = root / "hub-nas-limiter"
            (nas_root / "data" / "plugin").mkdir(parents=True, exist_ok=True)
            hub_inst = HubInstaller(
                catalog_dir=cat_dir,
                public_key=cat_dir / "repository-public.pem",
                user_id="u10001",
                root=nas_root,
                execute_system=False,
            )
            boot_secret = "bootstrap-secret-token-limiter-2026"
            fake_clock = FakeMonotonicClock(1_000.0)
            hub_srv = HubWebServer(
                ("127.0.0.1", 0),
                installer=hub_inst,
                admin_secret=boot_secret,
                dev=False,
                trusted_proxy=False,
            )
            hub_srv.login_limiter = LoginRateLimiter(max_failures=5, window_sec=60.0, clock=fake_clock)
            t_hub = threading.Thread(target=hub_srv.serve_forever, daemon=True)
            t_hub.start()
            try:
                hport = hub_srv.server_address[1]
                base = f"http://127.0.0.1:{hport}"

                def post_login(payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
                    req = urllib.request.Request(
                        f"{base}/api/auth/login",
                        data=json.dumps(payload).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    try:
                        with urllib.request.urlopen(req, timeout=5) as resp:
                            return resp.status, json.loads(resp.read().decode("utf-8"))
                    except urllib.error.HTTPError as exc:
                        body = json.loads(exc.read().decode("utf-8"))
                        exc.close()
                        return exc.code, body

                # Enroll TOTP using step-up bootstrap login
                st0, _auth0 = post_login({"userId": "u10001", "token": boot_secret})
                self.assertEqual(st0, 200)
                secret_b32 = hub_srv.lan_auth.begin_totp_enrollment(current_secret=boot_secret)
                step0 = 50_000_000
                hub_srv.lan_auth.wall_clock = lambda: float(step0 * 30 + 5)  # type: ignore[method-assign]
                hub_srv.lan_auth.confirm_totp_enrollment(code=compute_totp_code(secret_b32, for_time=step0 * 30))

                # 1. Exhaust 4 of 5 allowed failures with wrong passwords -> 5th request WITHOUT TOTP gets MFA_TOTP_REQUIRED (NOT 429),
                #    and subsequent request WITH valid TOTP succeeds cleanly!
                for _ in range(4):
                    st_bad, body_bad = post_login({"userId": "u10001", "token": "wrong-password-12345"})
                    self.assertEqual(st_bad, 401)
                    self.assertEqual(body_bad["errorCode"], "INVALID_CREDENTIALS")

                st_prompt, body_prompt = post_login({"userId": "u10001", "token": boot_secret})
                self.assertEqual(st_prompt, 401)
                self.assertEqual(body_prompt["errorCode"], "MFA_TOTP_REQUIRED")

                # Repeated TOTP prompt without TOTP code also MUST NOT trip rate limit!
                st_prompt2, body_prompt2 = post_login({"userId": "u10001", "token": boot_secret})
                self.assertEqual(st_prompt2, 401)
                self.assertEqual(body_prompt2["errorCode"], "MFA_TOTP_REQUIRED")

                step1 = step0 + 1
                hub_srv.lan_auth.wall_clock = lambda: float(step1 * 30 + 5)  # type: ignore[method-assign]
                st_ok, body_ok = post_login(
                    {
                        "userId": "u10001",
                        "token": boot_secret,
                        "totpCode": compute_totp_code(secret_b32, for_time=step1 * 30),
                    }
                )
                self.assertEqual(st_ok, 200)
                self.assertTrue(body_ok["ok"])
                self.assertEqual(body_ok["assurance"], "aal2")

                # 2. Repeated AUTH_PERSIST_FAILED (e.g. disk full while persisting TOTP replay watermark) MUST NOT trip rate limit!
                step2 = step1 + 1
                hub_srv.lan_auth.wall_clock = lambda: float(step2 * 30 + 5)  # type: ignore[method-assign]
                valid_code2 = compute_totp_code(secret_b32, for_time=step2 * 30)
                with unittest.mock.patch(
                    "hub.security.atomic_write_private_json",
                    side_effect=OSError("disk full"),
                ):
                    for _ in range(6):
                        st_pf, body_pf = post_login(
                            {"userId": "u10001", "token": boot_secret, "totpCode": valid_code2}
                        )
                        self.assertEqual(st_pf, 503)
                        self.assertEqual(body_pf["errorCode"], "AUTH_PERSIST_FAILED")

                # Once storage recovers, valid login succeeds immediately without 429
                st_rec, body_rec = post_login(
                    {"userId": "u10001", "token": boot_secret, "totpCode": valid_code2}
                )
                self.assertEqual(st_rec, 200)
                self.assertTrue(body_rec["ok"])

                # 3. Repeated AUTH_CONFIG_CORRUPTED MUST NOT trip rate limit either
                prev_corrupt = hub_srv.lan_auth._corrupted_reason
                hub_srv.lan_auth._corrupted_reason = "corrupted test state"
                try:
                    for _ in range(6):
                        st_cor, body_cor = post_login({"userId": "u10001", "token": boot_secret})
                        self.assertEqual(st_cor, 503)
                        self.assertEqual(body_cor["errorCode"], "AUTH_CONFIG_CORRUPTED")
                finally:
                    hub_srv.lan_auth._corrupted_reason = prev_corrupt

                # 4. 5 actual INVALID_TOTP_CODE attempts STILL trigger 429 LOGIN_RATE_LIMITED
                for _ in range(5):
                    st_bad_totp, body_bad_totp = post_login(
                        {"userId": "u10001", "token": boot_secret, "totpCode": "000000"}
                    )
                    self.assertEqual(st_bad_totp, 401)
                    self.assertEqual(body_bad_totp["errorCode"], "INVALID_TOTP_CODE")

                st_limited, body_limited = post_login(
                    {"userId": "u10001", "token": boot_secret, "totpCode": "000000"}
                )
                self.assertEqual(st_limited, 429)
                self.assertEqual(body_limited["errorCode"], "LOGIN_RATE_LIMITED")
            finally:
                hub_srv.shutdown()
                hub_srv.server_close()

    def test_round3_del_control_char_and_corrupted_json_fail_closed(self) -> None:
        from hub.security import read_private_json

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount=pool_mount, owner_id="u10001")

            with self.assertRaises(SecurityBoundaryError):
                sandbox.normalize_logical_and_host_path("/nas/pool0/u10001/data/bad\x7fdir")
            with self.assertRaises(SecurityBoundaryError) as ctx_sub:
                sandbox.create_subdirectory("/nas/pool0/u10001/data", "bad\x7fsub")
            self.assertEqual(ctx_sub.exception.code, "INVALID_SUBFOLDER_NAME")

            bad_json = root / "corrupt.json"
            bad_json.write_bytes(b"{broken-json")
            with self.assertRaises(SecurityBoundaryError) as ctx_json:
                read_private_json(bad_json)
            self.assertEqual(ctx_json.exception.code, "CORRUPTED_STATE_JSON")
            self.assertEqual(ctx_json.exception.status, 500)

            bad_utf8 = root / "bad-utf8.json"
            bad_utf8.write_bytes(b"\xff\xfe{}")
            with self.assertRaises(SecurityBoundaryError) as ctx_utf8:
                read_private_json(bad_utf8)
            self.assertEqual(ctx_utf8.exception.code, "CORRUPTED_STATE_JSON")

    def test_zero_trust_and_hub_bind_account_header_to_proxy_token_while_allowing_mtls(self) -> None:
        from hub.security import ZeroTrustPluginHTTPServer, ZeroTrustPluginRequestHandler, load_native_access_and_proxy_token

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ui_dir = root / "zt-ui"
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text("<html>__CSRF_TOKEN__ __SESSION_TOKEN__</html>", encoding="utf-8")

            # 1. load_native_access_and_proxy_token loads sibling gateway-proxy-token automatically and rejects symlinks
            na_dir = root / "plugin-hub"
            na_dir.mkdir()
            na_file = na_dir / "native-access.json"
            na_file.write_text(json.dumps({"user_id": "u10001", "allowed_users": ["u10001"]}), encoding="utf-8")
            admins_none, tok_none = load_native_access_and_proxy_token(
                native_access_file=na_file,
                proxy_token_file=None,
                owner_uid="u10001",
            )
            self.assertEqual(admins_none, {"u10001"})
            self.assertIsNone(tok_none)

            pt_file = na_dir / "gateway-proxy-token"
            pt_file.write_text("gateway-secret-token-2026-abcdef\n", encoding="utf-8")
            admins_ok, tok_ok = load_native_access_and_proxy_token(
                native_access_file=na_file,
                proxy_token_file=None,
                owner_uid="u10001",
            )
            self.assertEqual(admins_ok, {"u10001"})
            self.assertEqual(tok_ok, "gateway-secret-token-2026-abcdef")

            class PingHandler(ZeroTrustPluginRequestHandler):
                def handle_api_get(self, base_prefix: str, sub_path: str, query: str) -> None:
                    if sub_path == "/api/ping":
                        if not self._require_auth(mutate=False):
                            return
                        self._send_json(200, {"ok": True, "secret": "data"})
                        return
                    super().handle_api_get(base_prefix, sub_path, query)

            # 2. ZeroTrustPluginHTTPServer with proxy_token=None & require_account_header=True
            #    blocks forged X-Xiaomi-Authenticated-User on both /index.html and /api/ping while allowing mTLS.
            srv_no_tok = ZeroTrustPluginHTTPServer(
                ("127.0.0.1", 0),
                PingHandler,
                plugin_id="probe",
                ui_key="probe",
                cookie_name="xiaomi_probe_session",
                session_header_name="X-Probe-Session",
                state_dir=root / "zt-state-none",
                ui_dir=ui_dir,
                user_id="u10001",
                dev=False,
                trusted_proxy=True,
                proxy_token=None,
                require_account_header=True,
            )
            t_zt1 = threading.Thread(target=srv_no_tok.serve_forever, daemon=True)
            t_zt1.start()
            try:
                base1 = f"http://127.0.0.1:{srv_no_tok.server_address[1]}/plugin/10001/probe"
                for ep in ("/index.html", "/api/ping"):
                    with self.assertRaises(urllib.error.HTTPError) as ctx_forged:
                        urllib.request.urlopen(
                            urllib.request.Request(
                                f"{base1}{ep}",
                                headers={"X-Xiaomi-Authenticated-User": "u10001", "X-Xiaomi-Client-Verify": "NONE"},
                            ),
                            timeout=5,
                        )
                    self.assertEqual(ctx_forged.exception.code, 403)
                    ctx_forged.exception.close()

                with urllib.request.urlopen(
                    urllib.request.Request(
                        f"{base1}/api/ping",
                        headers={"X-Xiaomi-Client-Verify": "SUCCESS", "X-Xiaomi-Client-DN": "CN=nas.10001.client"},
                    ),
                    timeout=5,
                ) as r_mtls:
                    self.assertEqual(json.loads(r_mtls.read().decode("utf-8")), {"ok": True, "secret": "data"})
            finally:
                srv_no_tok.shutdown()
                srv_no_tok.server_close()

            # 3. HubWebServer with cgi_proxy_token (Unix dual-channel semantics) & require_account_header=True
            minas = _create_fake_minas_checkout(root)
            cat_dir = root / "hub-cat-gw"
            build_catalog(
                minas_dir=minas,
                output_dir=cat_dir,
                signing_key=root / "keys" / "hub-gw.pem",
                create_key=True,
                allow_unverified_source=True,
                plugin_ids=["devicemanager"],
            )
            nas_root = root / "hub-nas-gw"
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
                proxy_token=None,
                cgi_proxy_token=tok_ok,
                require_account_header=True,
            )
            t_hub = threading.Thread(target=hub_srv.serve_forever, daemon=True)
            t_hub.start()
            try:
                hbase = f"http://127.0.0.1:{hub_srv.server_address[1]}/plugin/10001/pluginhub"
                for bad_hdrs in (
                    {"X-Xiaomi-Authenticated-User": "u10001"},
                    {"X-Xiaomi-Authenticated-User": "u10001", "X-Xiaomi-Proxy-Token": "wrong"},
                ):
                    with self.assertRaises(urllib.error.HTTPError) as ctx_h:
                        urllib.request.urlopen(urllib.request.Request(f"{hbase}/index.html", headers=bad_hdrs), timeout=5)
                    self.assertEqual(ctx_h.exception.code, 403)
                    ctx_h.exception.close()

                with urllib.request.urlopen(
                    urllib.request.Request(
                        f"{hbase}/index.html",
                        headers={"X-Xiaomi-Authenticated-User": "u10001", "X-Xiaomi-Proxy-Token": tok_ok},
                    ),
                    timeout=5,
                ) as r_hub_cgi:
                    self.assertEqual(r_hub_cgi.status, 200)
                    self.assertIn("Set-Cookie", r_hub_cgi.headers)

                with urllib.request.urlopen(
                    urllib.request.Request(
                        f"{hbase}/index.html",
                        headers={"X-Xiaomi-Client-Verify": "SUCCESS", "X-Xiaomi-Client-DN": "CN=nas.10001.client"},
                    ),
                    timeout=5,
                ) as r_hub_mtls:
                    self.assertEqual(r_hub_mtls.status, 200)
                    self.assertIn("Set-Cookie", r_hub_mtls.headers)

                # Nginx LAN HTTPS without client cert sends `X-Xiaomi-Client-Verify: NONE` (no DN/account/token):
                # Hub MUST render LAN login HTML (200) & reject unauthenticated API with 401 (NOT 403).
                with urllib.request.urlopen(
                    urllib.request.Request(
                        f"{hbase}/index.html",
                        headers={"X-Xiaomi-Client-Verify": "NONE"},
                    ),
                    timeout=5,
                ) as r_hub_none:
                    self.assertEqual(r_hub_none.status, 200)
                    self.assertIn(b'<meta name="session-token" content=""', r_hub_none.read())

                with self.assertRaises(urllib.error.HTTPError) as ctx_hub_api_none:
                    urllib.request.urlopen(
                        urllib.request.Request(
                            f"{hbase}/api/catalog",
                            headers={"X-Xiaomi-Client-Verify": "NONE"},
                        ),
                        timeout=5,
                    )
                self.assertEqual(ctx_hub_api_none.exception.code, 401)
                ctx_hub_api_none.exception.close()

                # Valid gateway proxy headers + X-Xiaomi-Client-Verify: NONE succeed 200, while FAILED or NONE+DN fail 403
                with urllib.request.urlopen(
                    urllib.request.Request(
                        f"{hbase}/index.html",
                        headers={
                            "X-Xiaomi-Authenticated-User": "u10001",
                            "X-Xiaomi-Proxy-Token": tok_ok,
                            "X-Xiaomi-Client-Verify": "NONE",
                        },
                    ),
                    timeout=5,
                ) as r_hub_gw_none:
                    self.assertEqual(r_hub_gw_none.status, 200)

                for bad_mtls_hdrs in (
                    {"X-Xiaomi-Client-Verify": "FAILED:self signed certificate"},
                    {"X-Xiaomi-Client-Verify": "NONE", "X-Xiaomi-Client-DN": "CN=nas.10001.client"},
                    {"X-Xiaomi-Client-Verify": "NONE", "X-Xiaomi-Client-Role": "admin"},
                ):
                    with self.assertRaises(urllib.error.HTTPError) as ctx_bad_mtls:
                        urllib.request.urlopen(
                            urllib.request.Request(f"{hbase}/index.html", headers=bad_mtls_hdrs),
                            timeout=5,
                        )
                    self.assertEqual(ctx_bad_mtls.exception.code, 403)
                    ctx_bad_mtls.exception.close()
            finally:
                hub_srv.shutdown()
                hub_srv.server_close()

            # 4. Channel proxy_token on TCP servers MUST NOT be bypassed by omitting X-Xiaomi-Proxy-Token
            zt_tcp_tok = ZeroTrustPluginHTTPServer(
                ("127.0.0.1", 0),
                PingHandler,
                plugin_id="probe",
                ui_key="probe",
                cookie_name="xiaomi_probe_session",
                session_header_name="X-Probe-Session",
                state_dir=root / "zt-state-tcptok",
                ui_dir=ui_dir,
                user_id="u10001",
                dev=False,
                proxy_token="zt-tcp-channel-secret-2026",
            )
            t_zt_tcp = threading.Thread(target=zt_tcp_tok.serve_forever, daemon=True)
            t_zt_tcp.start()
            try:
                base_zt_tcp = f"http://127.0.0.1:{zt_tcp_tok.server_address[1]}/plugin/10001/probe"
                with self.assertRaises(urllib.error.HTTPError) as ctx_zt_omit:
                    urllib.request.urlopen(
                        urllib.request.Request(
                            f"{base_zt_tcp}/api/ping",
                            headers={"X-Xiaomi-Client-Verify": "SUCCESS", "X-Xiaomi-Client-DN": "CN=nas.10001.client"},
                        ),
                        timeout=5,
                    )
                self.assertEqual(ctx_zt_omit.exception.code, 403)
                ctx_zt_omit.exception.close()

                with urllib.request.urlopen(
                    urllib.request.Request(
                        f"{base_zt_tcp}/api/ping",
                        headers={
                            "X-Xiaomi-Proxy-Token": "zt-tcp-channel-secret-2026",
                            "X-Xiaomi-Client-Verify": "SUCCESS",
                            "X-Xiaomi-Client-DN": "CN=nas.10001.client",
                        },
                    ),
                    timeout=5,
                ) as r_zt_ok:
                    self.assertEqual(json.loads(r_zt_ok.read().decode("utf-8"))["ok"], True)
            finally:
                zt_tcp_tok.shutdown()
                zt_tcp_tok.server_close()

            hub_tcp_tok = HubWebServer(
                ("127.0.0.1", 0),
                installer=hub_inst,
                admin_secret="unit-test-secret-token-with-sufficient-length",
                dev=False,
                proxy_token="hub-tcp-channel-secret-2026",
            )
            t_hub_tok = threading.Thread(target=hub_tcp_tok.serve_forever, daemon=True)
            t_hub_tok.start()
            try:
                hbase_tok = f"http://127.0.0.1:{hub_tcp_tok.server_address[1]}/plugin/10001/pluginhub"
                with self.assertRaises(urllib.error.HTTPError) as ctx_hub_omit:
                    urllib.request.urlopen(
                        urllib.request.Request(
                            f"{hbase_tok}/index.html",
                            headers={"X-Xiaomi-Client-Verify": "SUCCESS", "X-Xiaomi-Client-DN": "CN=nas.10001.client"},
                        ),
                        timeout=5,
                    )
                self.assertEqual(ctx_hub_omit.exception.code, 403)
                ctx_hub_omit.exception.close()
            finally:
                hub_tcp_tok.shutdown()
                hub_tcp_tok.server_close()

    def test_cli_tcp_fallback_stays_untrusted_lan_direct_even_with_gateway_proxy_token_on_disk(self) -> None:
        import urllib.error
        import urllib.request
        from adapters.devicemanager.runtime import server as dm_server
        from hub import server as hub_server_mod
        from hub.services import (
            cloudsync_service,
            dockerctl_service,
            download_service,
            pcbackup_service,
            webdav_service,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            na_dir = root / "plugin-hub"
            na_dir.mkdir(parents=True)
            na_file = na_dir / "native-access.json"
            na_file.write_text(json.dumps({"user_id": "u10001", "allowed_users": ["u10001"]}), encoding="utf-8")
            pt_file = na_dir / "gateway-proxy-token"
            pt_file.write_text("gateway-secret-token-2026-abcdef\n", encoding="utf-8")
            admin_file = na_dir / "admin-token"
            admin_file.write_text("lan-admin-secret-token-2026-xyz", encoding="utf-8")
            (na_dir / "session-signing.key").write_bytes(b"s" * 32)

            minas = _create_fake_minas_checkout(root)
            cat_dir = root / "cat"
            build_catalog(
                minas_dir=minas,
                output_dir=cat_dir,
                signing_key=root / "keys" / "cat.pem",
                create_key=True,
                allow_unverified_source=True,
                plugin_ids=["devicemanager"],
            )
            nas_root = root / "nas-root"
            (nas_root / "data" / "plugin").mkdir(parents=True, exist_ok=True)
            ui_dir = root / "ui"
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text("<html></html>", encoding="utf-8")
            pool_dir = root / "pool0"
            (pool_dir / "u10001" / "data").mkdir(parents=True, exist_ok=True)

            # 1. Hub CLI TCP fallback (`--unix-socket ""`) with native-access + gateway-proxy-token on disk
            #    MUST start with trusted_proxy=False, block forged headers (403), resist X-Real-IP rotation (429),
            #    and stamp successful login tokens with channel == "lan_direct".
            captured_hub: list[hub_server_mod.HubWebServer] = []
            ready_ev = threading.Event()
            rc_box: list[int] = []
            orig_hub_serve = hub_server_mod.HubWebServer.serve_forever

            def hook_hub_serve(srv_self: hub_server_mod.HubWebServer, poll_interval: float = 0.05) -> None:
                captured_hub.append(srv_self)
                ready_ev.set()
                orig_hub_serve(srv_self, poll_interval=poll_interval)

            def run_hub_cli() -> None:
                rc = hub_server_mod.main(
                    [
                        "--host",
                        "127.0.0.1",
                        "--port",
                        "0",
                        "--unix-socket",
                        "",
                        "--user-id",
                        "u10001",
                        "--catalog-dir",
                        str(cat_dir),
                        "--public-key",
                        str(cat_dir / "repository-public.pem"),
                        "--root",
                        str(nas_root),
                        "--admin-token-file",
                        str(admin_file),
                        "--native-access-file",
                        str(na_file),
                        "--proxy-token-file",
                        str(pt_file),
                    ]
                )
                rc_box.append(rc)

            with unittest.mock.patch.object(hub_server_mod.HubWebServer, "serve_forever", hook_hub_serve):
                t_main = threading.Thread(target=run_hub_cli, daemon=True)
                t_main.start()
                self.assertTrue(ready_ev.wait(timeout=5.0))
                hub_srv = captured_hub[0]
                try:
                    self.assertFalse(hub_srv.trusted_proxy)
                    self.assertIsNone(hub_srv.proxy_token)
                    self.assertIsNone(hub_srv.cgi_proxy_token)
                    base = f"http://127.0.0.1:{hub_srv.server_address[1]}"

                    with self.assertRaises(urllib.error.HTTPError) as ctx_mtls:
                        urllib.request.urlopen(
                            urllib.request.Request(
                                f"{base}/plugin/10001/pluginhub/index.html",
                                headers={"X-Xiaomi-Client-Verify": "SUCCESS", "X-Xiaomi-Client-DN": "CN=nas.10001.client"},
                            ),
                            timeout=5,
                        )
                    self.assertEqual(ctx_mtls.exception.code, 403)
                    ctx_mtls.exception.close()

                    # Valid LAN login emits channel="lan_direct"
                    login_ok = urllib.request.Request(
                        f"{base}/api/auth/login",
                        data=json.dumps({"userId": "u10001", "token": "lan-admin-secret-token-2026-xyz"}).encode("utf-8"),
                        headers={"Content-Type": "application/json", "X-Real-IP": "10.0.0.99"},
                        method="POST",
                    )
                    with urllib.request.urlopen(login_ok, timeout=5) as resp_ok:
                        login_data = json.loads(resp_ok.read().decode("utf-8"))
                    self.assertTrue(login_data["ok"])
                    self.assertEqual(login_data["sessionToken"].split(".")[2], "lan_direct")

                    # Repeated failed logins rotating X-Real-IP MUST still trigger 429 on real peer IP
                    saw_429 = False
                    for idx in range(8):
                        req_fail = urllib.request.Request(
                            f"{base}/api/auth/login",
                            data=json.dumps({"userId": "u10001", "token": f"wrong-password-{idx}"}).encode("utf-8"),
                            headers={"Content-Type": "application/json", "X-Real-IP": f"10.0.0.{10 + idx}"},
                            method="POST",
                        )
                        with self.assertRaises(urllib.error.HTTPError) as ctx_fail:
                            urllib.request.urlopen(req_fail, timeout=5)
                        if ctx_fail.exception.code == 429:
                            saw_429 = True
                            ctx_fail.exception.close()
                            break
                        self.assertEqual(ctx_fail.exception.code, 401)
                        ctx_fail.exception.close()
                    self.assertTrue(saw_429)
                finally:
                    hub_srv.shutdown()
                    t_main.join(timeout=5.0)
            self.assertEqual(rc_box, [0])

            # 2. DeviceManager + 5 M5c service CLIs TCP fallback MUST also force trusted_proxy=False and token=None
            service_checks = [
                (
                    dm_server,
                    "DeviceManagerHTTPServer",
                    lambda: dm_server.main(
                        [
                            "--host", "127.0.0.1", "--port", "0", "--unix-socket", "",
                            "--user-id", "u10001", "--ui-dir", str(ui_dir),
                            "--state-dir", str(root / "st-dm"), "--pool-mount", str(pool_dir),
                            "--native-access-file", str(na_file), "--proxy-token-file", str(pt_file),
                        ]
                    ),
                ),
                (
                    dockerctl_service,
                    "DockerCtlHTTPServer",
                    lambda: dockerctl_service.run_dockerctl_cli(
                        [
                            "--host", "127.0.0.1", "--port", "0", "--unix-socket", "",
                            "--user-id", "u10001", "--ui-dir", str(ui_dir),
                            "--state-dir", str(root / "st-dk"), "--compose-dir", str(root / "compose-dk"),
                            "--pool-mount", str(pool_dir),
                            "--native-access-file", str(na_file), "--proxy-token-file", str(pt_file),
                        ]
                    ),
                ),
                (
                    pcbackup_service,
                    "PcBackupHTTPServer",
                    lambda: pcbackup_service.run_pcbackup_cli(
                        [
                            "--host", "127.0.0.1", "--port", "0", "--unix-socket", "",
                            "--user-id", "u10001", "--ui-dir", str(ui_dir),
                            "--state-dir", str(root / "st-pc"), "--pool-mount", str(pool_dir),
                            "--native-access-file", str(na_file), "--proxy-token-file", str(pt_file),
                        ]
                    ),
                ),
                (
                    webdav_service,
                    "WebdavHTTPServer",
                    lambda: webdav_service.run_webdav_cli(
                        [
                            "--host", "127.0.0.1", "--port", "0", "--unix-socket", "",
                            "--user-id", "u10001", "--ui-dir", str(ui_dir),
                            "--state-dir", str(root / "st-wd"), "--pool-mount", str(pool_dir),
                            "--native-access-file", str(na_file), "--proxy-token-file", str(pt_file),
                        ]
                    ),
                ),
                (
                    download_service,
                    "DownloadHTTPServer",
                    lambda: download_service.run_download_cli(
                        "qbittorrent",
                        19305,
                        "/run/xiaomi-qbittorrent/http.sock",
                        [
                            "--host", "127.0.0.1", "--port", "0", "--unix-socket", "",
                            "--user-id", "u10001", "--ui-dir", str(ui_dir),
                            "--state-dir", str(root / "st-qb"), "--pool-mount", str(pool_dir),
                            "--native-access-file", str(na_file), "--proxy-token-file", str(pt_file),
                        ],
                    ),
                ),
                (
                    cloudsync_service,
                    "CloudSyncHTTPServer",
                    lambda: cloudsync_service.run_cloudsync_cli(
                        "115sync",
                        19306,
                        "/run/xiaomi-115-sync/http.sock",
                        [
                            "--host", "127.0.0.1", "--port", "0", "--unix-socket", "",
                            "--user-id", "u10001", "--ui-dir", str(ui_dir),
                            "--state-dir", str(root / "st-115"), "--pool-mount", str(pool_dir),
                            "--native-access-file", str(na_file), "--proxy-token-file", str(pt_file),
                        ],
                    ),
                ),
            ]
            for mod, cls_name, runner in service_checks:
                captured = []
                orig_cls = getattr(mod, cls_name)

                class CapturingSrv(orig_cls):
                    def serve_forever(self, poll_interval: float = 0.5) -> None:
                        captured.append(self)
                        raise KeyboardInterrupt

                with (
                    unittest.mock.patch.object(mod, cls_name, CapturingSrv),
                    unittest.mock.patch("os.path.ismount", return_value=True),
                ):
                    self.assertEqual(runner(), 0)
                self.assertEqual(len(captured), 1)
                srv_obj = captured[0]
                try:
                    self.assertFalse(srv_obj.trusted_proxy, msg=f"{cls_name} TCP fallback must disable trusted_proxy")
                    self.assertIsNone(srv_obj.proxy_token, msg=f"{cls_name} TCP fallback must not bind proxy_token")
                    self.assertIsNone(srv_obj.cgi_proxy_token, msg=f"{cls_name} TCP fallback must not bind cgi_proxy_token")
                finally:
                    srv_obj.server_close()

    def test_cookie_error_tolerance_uid_normalization_and_sandbox_mkdir_containment(self) -> None:
        from hub.security import DataPoolSandbox, ZeroTrustPluginHTTPServer, ZeroTrustPluginRequestHandler
        from hub.server import HubWebServer
        from hub.installer import HubInstaller
        from scripts.build_catalog import build_catalog
        from tests.test_motrix_adapter import _create_fake_minas_checkout

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            (pool / "u10001" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool, "u10001")
            with self.assertRaises(SecurityBoundaryError):
                sandbox._mkdir_segments_below_pool(pool / "u10001" / "bak" / "secret")

            ui_dir = root / "ui"
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text("<html>__CSRF_TOKEN__ __SESSION_TOKEN__</html>", encoding="utf-8")

            class _Ping(ZeroTrustPluginRequestHandler):
                def handle_api_get(self, base_prefix: str, sub_path: str, query: str) -> None:
                    if sub_path == "/api/ping":
                        if not self._require_auth(mutate=False):
                            return
                        self._send_json(200, {"ok": True})
                        return
                    super().handle_api_get(base_prefix, sub_path, query)

            srv = ZeroTrustPluginHTTPServer(
                ("127.0.0.1", 0),
                _Ping,
                plugin_id="probe",
                ui_key="probe",
                cookie_name="xiaomi_probe_session",
                session_header_name="X-Probe-Session",
                state_dir=root / "zt-st",
                ui_dir=ui_dir,
                user_id="u10001",
                admin_users={"u10001"},
                dev=False,
                trusted_proxy=True,
                cgi_proxy_token="gw-cgi-token-long-enough-2026",
            )
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{srv.server_address[1]}/plugin/10001/probe"
                with urllib.request.urlopen(
                    urllib.request.Request(
                        f"{base}/index.html",
                        headers={
                            "X-Xiaomi-Authenticated-User": "10001",
                            "X-Xiaomi-Proxy-Token": "gw-cgi-token-long-enough-2026",
                        },
                    ),
                    timeout=5,
                ) as idx_resp:
                    raw_cookie = idx_resp.headers.get("Set-Cookie", "")
                    sess_kv = raw_cookie.split(";", 1)[0]
                with urllib.request.urlopen(
                    urllib.request.Request(
                        f"{base}/api/ping",
                        headers={
                            "Cookie": f"bad=1; $Port; {sess_kv}",
                            "X-Xiaomi-Authenticated-User": "10001",
                            "X-Xiaomi-Proxy-Token": "gw-cgi-token-long-enough-2026",
                        },
                    ),
                    timeout=5,
                ) as api_resp:
                    self.assertEqual(json.loads(api_resp.read().decode("utf-8")), {"ok": True})
            finally:
                srv.shutdown()
                srv.server_close()

            minas = _create_fake_minas_checkout(root)
            cat_dir = root / "cat"
            build_catalog(
                minas_dir=minas,
                output_dir=cat_dir,
                signing_key=root / "keys" / "cat.pem",
                create_key=True,
                allow_unverified_source=True,
                plugin_ids=["devicemanager"],
            )
            nas_root = root / "nas-root"
            (nas_root / "data" / "plugin").mkdir(parents=True, exist_ok=True)
            hub_srv = HubWebServer(
                ("127.0.0.1", 0),
                installer=HubInstaller(cat_dir, cat_dir / "repository-public.pem", "u10001", root=nas_root, execute_system=False),
                admin_secret="lan-secret-token-2026-abc",
                dev=False,
                admin_users={"u10001"},
            )
            ht = threading.Thread(target=hub_srv.serve_forever, daemon=True)
            ht.start()
            try:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{hub_srv.server_address[1]}/plugin/10001/pluginhub/api/auth/login",
                    data=json.dumps({"userId": "10001", "token": "lan-secret-token-2026-abc"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as login_resp:
                    login_doc = json.loads(login_resp.read().decode("utf-8"))
                    self.assertTrue(login_doc["ok"])
            finally:
                hub_srv.shutdown()
                hub_srv.server_close()

    def test_round2_audit_totp_rate_limit_session_epoch_aal_and_secret_fail_closed(self) -> None:
        from hub.security import load_or_create_plugin_secret

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. load_or_create_plugin_secret fails closed on truncated/empty secret file
            trunc_key = root / "session-signing.key"
            trunc_key.write_bytes(b"short")
            with self.assertRaises(SecurityBoundaryError) as ctx_key:
                load_or_create_plugin_secret(trunc_key)
            self.assertEqual(ctx_key.exception.code, "CORRUPTED_SECRET_KEY")
            self.assertEqual(trunc_key.read_bytes(), b"short")

            # 2. LanAuthManager sessionEpoch + HubWebServer aal2/epoch enforcement & totp/password rate limiting
            minas = _create_fake_minas_checkout(root)
            cat_dir = root / "hub-cat"
            build_catalog(
                minas_dir=minas,
                output_dir=cat_dir,
                signing_key=root / "keys" / "r2.pem",
                create_key=True,
                allow_unverified_source=True,
                plugin_ids=["devicemanager"],
            )
            nas_root = root / "nas-root"
            (nas_root / "data" / "plugin").mkdir(parents=True, exist_ok=True)
            hub_inst = HubInstaller(
                catalog_dir=cat_dir,
                public_key=cat_dir / "repository-public.pem",
                user_id="u10001",
                root=nas_root,
                execute_system=False,
            )
            boot_secret = "bootstrap-secret-r2-audit-2026"
            fake_clock = FakeMonotonicClock(1000.0)
            hub_srv = HubWebServer(
                ("127.0.0.1", 0),
                installer=hub_inst,
                admin_secret=boot_secret,
                dev=False,
                trusted_proxy=False,
            )
            hub_srv.login_limiter = LoginRateLimiter(max_failures=3, window_sec=60.0, clock=fake_clock)
            t_hub = threading.Thread(target=hub_srv.serve_forever, daemon=True)
            t_hub.start()
            try:
                base = f"http://127.0.0.1:{hub_srv.server_address[1]}"

                def call_api(path: str, payload: dict[str, Any], hdrs: dict[str, str] | None = None) -> tuple[int, dict[str, Any]]:
                    req = urllib.request.Request(
                        f"{base}{path}",
                        data=json.dumps(payload).encode("utf-8"),
                        headers={"Content-Type": "application/json", **(hdrs or {})},
                        method="POST",
                    )
                    try:
                        with urllib.request.urlopen(req, timeout=5) as resp:
                            return resp.status, json.loads(resp.read().decode("utf-8"))
                    except urllib.error.HTTPError as exc:
                        body = json.loads(exc.read().decode("utf-8"))
                        exc.close()
                        return exc.code, body

                st_l1, body_l1 = call_api("/api/auth/login", {"userId": "u10001", "token": boot_secret})
                self.assertEqual(st_l1, 200)
                tok_1 = body_l1["sessionToken"]
                csrf_1 = body_l1["csrfToken"]

                # Second concurrent session before password change
                st_l2, body_l2 = call_api("/api/auth/login", {"userId": "u10001", "token": boot_secret})
                self.assertEqual(st_l2, 200)
                tok_2 = body_l2["sessionToken"]

                # Changing password invalidates BOTH prior tokens (sessionEpoch bumped) and returns rotated token
                st_pw, body_pw = call_api(
                    "/api/auth/password",
                    {"currentToken": boot_secret, "newPassword": "UpdatedOwnerPass#2026"},
                    {"X-Hub-Session": tok_1, "X-CSRF-Token": csrf_1},
                )
                self.assertEqual(st_pw, 200)
                tok_after_pw = body_pw["sessionToken"]
                csrf_after_pw = body_pw["csrfToken"]
                self.assertNotEqual(tok_after_pw, tok_1)

                for old_tok in (tok_1, tok_2):
                    with self.assertRaises(urllib.error.HTTPError) as ctx_old:
                        urllib.request.urlopen(
                            urllib.request.Request(f"{base}/api/status", headers={"X-Hub-Session": old_tok}),
                            timeout=5,
                        )
                    self.assertEqual(ctx_old.exception.code, 401)
                    ctx_old.exception.close()

                # New token works; enable TOTP on session 1 while an extra aal1 session exists
                _, extra_aal1 = call_api(
                    "/api/auth/login",
                    {"userId": "u10001", "token": "UpdatedOwnerPass#2026"},
                )
                st_setup, body_setup = call_api(
                    "/api/auth/totp/setup",
                    {"currentToken": "UpdatedOwnerPass#2026"},
                    {"X-Hub-Session": tok_after_pw, "X-CSRF-Token": csrf_after_pw},
                )
                self.assertEqual(st_setup, 200)
                totp_b32 = body_setup["totpSecretB32"]

                step0 = 55_000_000
                hub_srv.lan_auth.wall_clock = lambda: float(step0 * 30 + 5)  # type: ignore[method-assign]
                # Brute-force wrong TOTP codes on /api/auth/totp/confirm triggers 429 + anomaly tracking
                for _ in range(3):
                    st_bad_c, body_bad_c = call_api(
                        "/api/auth/totp/confirm",
                        {"totpCode": "000000"},
                        {"X-Hub-Session": tok_after_pw, "X-CSRF-Token": csrf_after_pw},
                    )
                    self.assertEqual(st_bad_c, 400)
                    self.assertEqual(body_bad_c["errorCode"], "INVALID_TOTP_CODE")
                st_lim_c, body_lim_c = call_api(
                    "/api/auth/totp/confirm",
                    {"totpCode": "000000"},
                    {"X-Hub-Session": tok_after_pw, "X-CSRF-Token": csrf_after_pw},
                )
                self.assertEqual(st_lim_c, 429)
                self.assertEqual(body_lim_c["errorCode"], "LOGIN_RATE_LIMITED")

                # Advance monotonic clock past cooldown -> confirm valid TOTP succeeds & invalidates prior aal1 sessions
                fake_clock.advance(40.0)
                st_conf, body_conf = call_api(
                    "/api/auth/totp/confirm",
                    {"totpCode": compute_totp_code(totp_b32, for_time=step0 * 30)},
                    {"X-Hub-Session": tok_after_pw, "X-CSRF-Token": csrf_after_pw},
                )
                self.assertEqual(st_conf, 200)
                self.assertTrue(body_conf["totpEnabled"])
                tok_aal2 = body_conf["sessionToken"]
                csrf_aal2 = body_conf["csrfToken"]

                for stale_tok in (tok_after_pw, extra_aal1["sessionToken"]):
                    with self.assertRaises(urllib.error.HTTPError) as ctx_stale:
                        urllib.request.urlopen(
                            urllib.request.Request(f"{base}/api/status", headers={"X-Hub-Session": stale_tok}),
                            timeout=5,
                        )
                    self.assertEqual(ctx_stale.exception.code, 401)
                    ctx_stale.exception.close()

                # New aal2 session works; even if an attacker somehow forged an aal1 token with current epoch, it is rejected
                with urllib.request.urlopen(
                    urllib.request.Request(f"{base}/api/status", headers={"X-Hub-Session": tok_aal2}),
                    timeout=5,
                ) as r_ok:
                    self.assertEqual(r_ok.status, 200)

                epoch_now = hub_srv.lan_auth.session_epoch
                forged_body = f"{2_000_000_000}.u10001.lan_direct.aal1.{epoch_now}.nonce123"
                import hmac as _hmac, hashlib as _hashlib
                forged_sig = _hmac.new(hub_srv.secret_key, forged_body.encode("ascii"), _hashlib.sha256).hexdigest()
                with self.assertRaises(urllib.error.HTTPError) as ctx_aal1:
                    urllib.request.urlopen(
                        urllib.request.Request(f"{base}/api/status", headers={"X-Hub-Session": f"{forged_body}.{forged_sig}"}),
                        timeout=5,
                    )
                self.assertEqual(ctx_aal1.exception.code, 401)
                ctx_aal1.exception.close()

                # Disable TOTP in next window invalidates tok_aal2 and rotates to new aal1 token
                step1 = step0 + 1
                hub_srv.lan_auth.wall_clock = lambda: float(step1 * 30 + 5)  # type: ignore[method-assign]
                st_dis, body_dis = call_api(
                    "/api/auth/totp/disable",
                    {
                        "currentToken": "UpdatedOwnerPass#2026",
                        "totpCode": compute_totp_code(totp_b32, for_time=step1 * 30),
                    },
                    {"X-Hub-Session": tok_aal2, "X-CSRF-Token": csrf_aal2},
                )
                self.assertEqual(st_dis, 200)
                self.assertFalse(body_dis["totpEnabled"])
                with self.assertRaises(urllib.error.HTTPError) as ctx_old_aal2:
                    urllib.request.urlopen(
                        urllib.request.Request(f"{base}/api/status", headers={"X-Hub-Session": tok_aal2}),
                        timeout=5,
                    )
                self.assertEqual(ctx_old_aal2.exception.code, 401)
                ctx_old_aal2.exception.close()
                with urllib.request.urlopen(
                    urllib.request.Request(f"{base}/api/status", headers={"X-Hub-Session": body_dis["sessionToken"]}),
                    timeout=5,
                ) as r_after_dis:
                    self.assertEqual(r_after_dis.status, 200)
            finally:
                hub_srv.shutdown()
                hub_srv.server_close()

            # 3. CLI deferred PORT/PLUG_PORT parsing & whitespace UNIX_SOCKET handling
            from hub.services import cloudsync_service, download_service, pcbackup_service
            ui_dir = root / "cli-ui"
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text("<html></html>", encoding="utf-8")
            pool_dir = root / "cli-pool0"
            (pool_dir / "u10001" / "data").mkdir(parents=True)

            with unittest.mock.patch.dict("os.environ", {"PORT": "not-a-number", "PLUG_PORT": "not-a-number", "UNIX_SOCKET": "   "}, clear=False):
                for cli_fn, extra_args in (
                    (hub_server_mod.main, ["--host", "127.0.0.1", "--port", "0", "--dev", "--user-id", "u10001", "--catalog-dir", str(cat_dir), "--public-key", str(cat_dir / "repository-public.pem"), "--root", str(nas_root)]),
                    (dm_server.main, ["--host", "127.0.0.1", "--port", "0", "--user-id", "u10001", "--ui-dir", str(ui_dir), "--state-dir", str(root / "dm-st"), "--pool-mount", str(pool_dir)]),
                    (pcbackup_service.run_pcbackup_cli, ["--host", "127.0.0.1", "--port", "0", "--user-id", "u10001", "--ui-dir", str(ui_dir), "--state-dir", str(root / "pc-st"), "--pool-mount", str(pool_dir)]),
                    (lambda av: download_service.run_download_cli("motrix", 19304, "/run/xiaomi-motrix/http.sock", av), ["--host", "127.0.0.1", "--port", "0", "--user-id", "u10001", "--ui-dir", str(ui_dir), "--state-dir", str(root / "dl-st"), "--pool-mount", str(pool_dir)]),
                    (lambda av: cloudsync_service.run_cloudsync_cli("115sync", 19306, "/run/xiaomi-115-sync/http.sock", av), ["--host", "127.0.0.1", "--port", "0", "--user-id", "u10001", "--ui-dir", str(ui_dir), "--state-dir", str(root / "cs-st"), "--pool-mount", str(pool_dir)]),
                ):
                    with unittest.mock.patch("os.path.ismount", return_value=True):
                        with unittest.mock.patch("socketserver.TCPServer.serve_forever", side_effect=KeyboardInterrupt):
                            self.assertEqual(cli_fn(extra_args), 0)

    def test_hub_and_devicemanager_drain_small_body_sets_timeout_and_closes_oversized(self) -> None:
        import http.client
        import socket
        import threading
        from adapters.devicemanager.runtime import server as dm_server
        from hub import server as hub_server_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            minas = _create_fake_minas_checkout(root)
            cat_dir = root / "cat"
            build_catalog(
                minas_dir=minas,
                output_dir=cat_dir,
                signing_key=root / "keys" / "r.pem",
                create_key=True,
                allow_unverified_source=True,
                plugin_ids=["devicemanager"],
            )
            nas_root = root / "nas"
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
                admin_secret="drain-test-secret-token-2026",
                dev=False,
                trusted_proxy=False,
            )
            t_hub = threading.Thread(target=hub_srv.serve_forever, daemon=True)
            t_hub.start()
            try:
                port = hub_srv.server_address[1]
                # 1. Slow client declaring Content-Length: 4096 without sending body must time out in ~0.5s rather than blocking worker forever
                with socket.create_connection(("127.0.0.1", port), timeout=3.0) as sock:
                    sock.sendall(
                        f"POST /api/auth/login HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nOrigin: http://evil.example\r\nContent-Length: 4096\r\n\r\n".encode("ascii")
                    )
                    resp_bytes = sock.recv(4096)
                self.assertIn(b"403", resp_bytes)

                # 2. Oversized login body (e.g., 5000 B > 4096 B) is drained up to 65536 B and returns 400 cleanly
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3.0)
                try:
                    conn.request(
                        "POST",
                        "/api/auth/login",
                        body=b"x" * 5000,
                        headers={"Host": f"127.0.0.1:{port}", "Content-Type": "application/json"},
                    )
                    r_big = conn.getresponse()
                    self.assertEqual(r_big.status, 400)
                finally:
                    conn.close()
            finally:
                hub_srv.shutdown()
                hub_srv.server_close()

            # 3. Direct _drain_small_request_body socket timeout restoration on both HubRequestHandler & DeviceManagerRequestHandler
            timeout_calls: list[float | None] = []

            class _FakeConn:
                def gettimeout(self) -> float:
                    return 30.0

                def settimeout(self, val: float | None) -> None:
                    timeout_calls.append(val)

            class _FakeRfile:
                def read(self, _n: int) -> bytes:
                    raise TimeoutError("simulated stall")

            for handler_cls in (hub_server_mod.HubRequestHandler, dm_server.DeviceManagerRequestHandler):
                timeout_calls.clear()
                fake_handler = handler_cls.__new__(handler_cls)
                fake_handler.headers = {"Content-Length": "1024"}  # type: ignore[assignment]
                fake_handler.connection = _FakeConn()  # type: ignore[assignment]
                fake_handler.rfile = _FakeRfile()  # type: ignore[assignment]
                fake_handler._drain_small_request_body()
                self.assertEqual(timeout_calls, [0.5, 30.0])

    def test_round1_audit_hub_channel_auth_risk_and_control_char_hardening(self) -> None:
        import os
        import re
        import socket
        import tempfile
        import threading
        import urllib.error
        import urllib.request
        from unittest import mock
        from hub import server as hub_server_mod
        from hub.installer import HubInstaller
        from hub.security import DataPoolSandbox, ZeroTrustPluginHTTPServer, ZeroTrustPluginRequestHandler, extract_cookie_value
        from scripts.build_catalog import build_catalog

        # 1. extract_cookie_value rejects control characters and semicolons
        self.assertIsNone(extract_cookie_value("sess=abc\r\nSet-Cookie:x=1", "sess"))
        self.assertIsNone(extract_cookie_value('sess="abc;evil"', "sess"))
        self.assertEqual(extract_cookie_value('sess="good-tok-123"', "sess"), "good-tok-123")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            minas = _create_fake_minas_checkout(root)
            cat_dir = root / "cat"
            build_catalog(
                minas_dir=minas,
                output_dir=cat_dir,
                signing_key=root / "keys" / "hub.pem",
                create_key=True,
                allow_unverified_source=True,
                plugin_ids=["devicemanager"],
            )
            nas_root = root / "nas-root"
            (nas_root / "data" / "plugin").mkdir(parents=True, exist_ok=True)
            inst = HubInstaller(
                catalog_dir=cat_dir,
                public_key=cat_dir / "repository-public.pem",
                user_id="u10001",
                root=nas_root,
                execute_system=False,
            )
            admin_secret = "unit-test-admin-secret-token-2026"
            hub_srv = hub_server_mod.HubWebServer(
                ("127.0.0.1", 0),
                installer=inst,
                admin_secret=admin_secret,
                dev=False,
                trusted_proxy=True,
                proxy_token="gw-shared-proxy-tok",
            )
            t_hub = threading.Thread(target=hub_srv.serve_forever, daemon=True)
            t_hub.start()
            try:
                port = hub_srv.server_address[1]
                base = f"http://127.0.0.1:{port}/plugin/10001/pluginhub"

                # Proxy-issued session (channel=app_proxy) MUST NOT work without valid X-Xiaomi-Proxy-Token
                with urllib.request.urlopen(
                    urllib.request.Request(
                        f"{base}/index.html",
                        headers={
                            "X-Xiaomi-Proxy-Token": "gw-shared-proxy-tok",
                            "X-Xiaomi-Client-Verify": "SUCCESS",
                            "X-Xiaomi-Client-DN": "CN=nas.10001.client",
                        },
                    ),
                    timeout=5,
                ) as r_proxy_idx:
                    html_proxy = r_proxy_idx.read().decode("utf-8")
                proxy_sess = re.search(r'<meta name="session-token" content="([^"]+)"', html_proxy).group(1)  # type: ignore[union-attr]
                with self.assertRaises(urllib.error.HTTPError) as ctx_proxy_reuse:
                    urllib.request.urlopen(
                        urllib.request.Request(f"{base}/api/catalog", headers={"X-Hub-Session": proxy_sess}),
                        timeout=5,
                    )
                self.assertEqual(ctx_proxy_reuse.exception.code, 401)
                ctx_proxy_reuse.exception.close()

                # LAN login issues channel=lan_direct even when server has proxy_token configured,
                # works without X-Xiaomi-Proxy-Token, fails on conflicting proxy headers, and password/TOTP use destructive risk gating.
                with urllib.request.urlopen(
                    urllib.request.Request(
                        f"{base}/api/auth/login",
                        data=json.dumps({"userId": "u10001", "token": admin_secret}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    ),
                    timeout=5,
                ) as r_login:
                    login_doc = json.loads(r_login.read().decode("utf-8"))
                lan_sess = login_doc["sessionToken"]
                lan_csrf = login_doc["csrfToken"]

                with urllib.request.urlopen(
                    urllib.request.Request(f"{base}/api/catalog", headers={"X-Hub-Session": lan_sess}),
                    timeout=5,
                ) as r_cat:
                    self.assertTrue(json.loads(r_cat.read().decode("utf-8"))["ok"])

                with self.assertRaises(urllib.error.HTTPError) as ctx_conflict:
                    urllib.request.urlopen(
                        urllib.request.Request(
                            f"{base}/api/catalog",
                            headers={"X-Hub-Session": lan_sess, "X-Xiaomi-Authenticated-User": "u10001"},
                        ),
                        timeout=5,
                    )
                self.assertEqual(ctx_conflict.exception.code, 403)
                ctx_conflict.exception.close()

                with mock.patch.object(hub_srv.risk_controller, "evaluate_and_record", wraps=hub_srv.risk_controller.evaluate_and_record) as risk_spy:
                    new_secret = "rotated-admin-secret-token-2026"
                    with urllib.request.urlopen(
                        urllib.request.Request(
                            f"{base}/api/auth/password",
                            data=json.dumps({"currentToken": admin_secret, "newPassword": new_secret}).encode("utf-8"),
                            headers={
                                "Content-Type": "application/json",
                                "X-Hub-Session": lan_sess,
                                "X-CSRF-Token": lan_csrf,
                            },
                            method="POST",
                        ),
                        timeout=5,
                    ) as r_pw:
                        pw_doc = json.loads(r_pw.read().decode("utf-8"))
                    self.assertTrue(pw_doc["ok"])
                    risk_spy.assert_called_once()
                    self.assertTrue(risk_spy.call_args.kwargs["destructive"])
                    self.assertEqual(risk_spy.call_args.kwargs["weight"], 3)

                rotated_sess = pw_doc["sessionToken"]
                with urllib.request.urlopen(
                    urllib.request.Request(f"{base}/api/catalog", headers={"X-Hub-Session": rotated_sess}),
                    timeout=5,
                ) as r_cat2:
                    self.assertTrue(json.loads(r_cat2.read().decode("utf-8"))["ok"])

                # Control character in HTTP request target returns 400 INVALID_URL
                with socket.create_connection(("127.0.0.1", port), timeout=3.0) as s_ctrl:
                    s_ctrl.sendall(f"GET /plugin/10001/pluginhub\x7f?x=1 HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode("latin-1"))
                    resp_ctrl = http.client.HTTPResponse(s_ctrl)
                    resp_ctrl.begin()
                    self.assertEqual(resp_ctrl.status, 400)
                    self.assertEqual(json.loads(resp_ctrl.read().decode("utf-8"))["errorCode"], "INVALID_URL")

                # Unhandled exception inside do_GET returns JSON 500 INTERNAL_ERROR
                with mock.patch.object(inst, "catalog_status", side_effect=RuntimeError("boom")):
                    with self.assertRaises(urllib.error.HTTPError) as ctx_500:
                        urllib.request.urlopen(
                            urllib.request.Request(f"{base}/api/catalog", headers={"X-Hub-Session": rotated_sess}),
                            timeout=5,
                        )
                    self.assertEqual(ctx_500.exception.code, 500)
                    self.assertEqual(json.loads(ctx_500.exception.read().decode("utf-8"))["errorCode"], "INTERNAL_ERROR")
                    ctx_500.exception.close()
            finally:
                hub_srv.shutdown()
                hub_srv.server_close()

            # 2. ZeroTrustPluginRequestHandler also returns 400 on control-char URL and 500 JSON on unhandled error
            ui_dir = root / "zt-ui"
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text("<html></html>", encoding="utf-8")

            class BoomHandler(ZeroTrustPluginRequestHandler):
                def handle_api_get(self, base_prefix: str, sub_path: str, query: str) -> None:
                    raise RuntimeError("unexpected zt failure")

            zt_srv = ZeroTrustPluginHTTPServer(
                ("127.0.0.1", 0),
                BoomHandler,
                plugin_id="boom",
                ui_key="boom",
                cookie_name="xiaomi_boom_session",
                session_header_name="X-Boom-Session",
                state_dir=root / "zt-state",
                ui_dir=ui_dir,
                user_id="u10001",
                dev=True,
            )
            threading.Thread(target=zt_srv.serve_forever, daemon=True).start()
            try:
                zt_port = zt_srv.server_address[1]
                with socket.create_connection(("127.0.0.1", zt_port), timeout=3.0) as s_zt_ctrl:
                    s_zt_ctrl.sendall(f"GET /plugin/10001/boom\x7f HTTP/1.1\r\nHost: 127.0.0.1:{zt_port}\r\n\r\n".encode("latin-1"))
                    r_zt_ctrl = http.client.HTTPResponse(s_zt_ctrl)
                    r_zt_ctrl.begin()
                    self.assertEqual(r_zt_ctrl.status, 400)
                    self.assertEqual(json.loads(r_zt_ctrl.read().decode("utf-8"))["errorCode"], "INVALID_URL")

                with self.assertRaises(urllib.error.HTTPError) as ctx_zt_500:
                    urllib.request.urlopen(f"http://127.0.0.1:{zt_port}/plugin/10001/boom/api/ping", timeout=5)
                self.assertEqual(ctx_zt_500.exception.code, 500)
                self.assertEqual(json.loads(ctx_zt_500.exception.read().decode("utf-8"))["errorCode"], "INTERNAL_ERROR")
                ctx_zt_500.exception.close()
            finally:
                zt_srv.shutdown()
                zt_srv.server_close()

            # 3. DataPoolSandbox creates user subdirectories as 0755 under umask 0077 and rejects symlinked pool_mount parent
            if os.name != "nt":
                pool_mount = root / "pool-umask"
                (pool_mount / "u10001" / "data").mkdir(parents=True)
                sbx = DataPoolSandbox(pool_mount=pool_mount, owner_id="u10001", require_ready=True)
                prev_umask = os.umask(0o077)
                try:
                    sub = sbx.create_subdirectory("/nas/pool0/u10001/data", "FreshDir")
                finally:
                    os.umask(prev_umask)
                self.assertEqual(sub, "/nas/pool0/u10001/data/FreshDir")
                self.assertEqual((pool_mount / "u10001" / "data" / "FreshDir").stat().st_mode & 0o777, 0o755)

            real_parent = root / "real-parent"
            real_parent.mkdir()
            sym_parent = root / "sym-parent"
            try:
                sym_parent.symlink_to(real_parent, target_is_directory=True)
                can_symlink = True
            except OSError:
                can_symlink = False
            if can_symlink:
                sbx_bad = DataPoolSandbox(pool_mount=sym_parent / "pool0", owner_id="u10001", require_ready=False)
                with self.assertRaises(SecurityBoundaryError) as ctx_sym_anc:
                    sbx_bad.create_subdirectory("/nas/pool0/u10001/data", "Sub")
                self.assertEqual(ctx_sym_anc.exception.code, "SYMLINK_ESCAPE_DENIED")

            # 4. prepare_unix_socket_path rejects symlinked sock_dir even inside RUNTIME_DIRECTORY before chmod/chown
            from hub.security import prepare_unix_socket_path

            victim_dir = root / "sock-target"
            victim_dir.mkdir()
            if os.name != "nt":
                os.chmod(victim_dir, 0o755)
            sym_sock_dir = root / "sock-symlink"
            try:
                sym_sock_dir.symlink_to(victim_dir, target_is_directory=True)
                can_sym_sock = True
            except OSError:
                can_sym_sock = False
            if can_sym_sock:
                with (
                    unittest.mock.patch.dict("os.environ", {"RUNTIME_DIRECTORY": str(sym_sock_dir)}, clear=False),
                    unittest.mock.patch("hub.security.os.chmod") as chmod_spy,
                ):
                    with self.assertRaises(NotADirectoryError):
                        prepare_unix_socket_path(sym_sock_dir / "http.sock")
                chmod_spy.assert_not_called()
                if os.name != "nt":
                    self.assertEqual(stat.S_IMODE(victim_dir.stat().st_mode), 0o755)

    def test_round4_audit_http_framing_index_bypass_revocation_dn_and_sigterm(self) -> None:
        import signal
        from hub.security import (
            ensure_private_dir,
            is_authorized_admin_dn,
            load_native_access_and_proxy_token,
            prepare_unix_socket_path,
            sigterm_shutdown_context,
        )

        # 1. RDN-aware is_authorized_admin_dn: rejects multi-CN spoofing, hyphen prefix, and escaped non-admin OU
        self.assertTrue(is_authorized_admin_dn("CN=nas.10001.client,OU=owner", "u10001"))
        self.assertFalse(is_authorized_admin_dn("CN=nas.10001.client,CN=evil", "u10001"))
        self.assertFalse(is_authorized_admin_dn("CN=nas.10001-evil", "u10001"))
        self.assertFalse(is_authorized_admin_dn("CN=nas.10001.client,OU=g\\75est", "u10001"))
        self.assertFalse(is_authorized_admin_dn('CN=nas.10001.client,ROLE="readonly"', "u10001"))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 2. ensure_private_dir raises SecurityBoundaryError on NotADirectoryError; strict native-access schema
            blocker = root / "not-a-dir"
            blocker.write_text("file", encoding="utf-8")
            with self.assertRaises(SecurityBoundaryError) as ctx_ndir:
                ensure_private_dir(blocker / "child")
            self.assertEqual(ctx_ndir.exception.code, "INVALID_STATE_DIRECTORY")

            bad_na = root / "bad-na.json"
            bad_na.write_text(json.dumps({"user_id": 10001, "allowed_users": ["u10001"]}), encoding="utf-8")
            with self.assertRaises(SystemExit):
                load_native_access_and_proxy_token(native_access_file=bad_na, proxy_token_file=None, owner_uid="u10001")
            bad_na.write_text(json.dumps({"user_id": "u10001", "allowed_users": [10001]}), encoding="utf-8")
            with self.assertRaises(SystemExit):
                load_native_access_and_proxy_token(native_access_file=bad_na, proxy_token_file=None, owner_uid="u10001")

            # 3. LoginRateLimiter expired/non-cooldown-first eviction & BoundedRevocationStore corrupt persistence
            clock = FakeMonotonicClock(1000.0)
            limiter = LoginRateLimiter(max_failures=2, window_sec=30.0, cooldown_sec=60.0, max_buckets=3, clock=clock)
            limiter.record_failure("attacker")
            self.assertGreater(limiter.record_failure("attacker"), 0)
            clock.advance(40.0)
            limiter.record_failure("stale-user")
            clock.advance(40.0)
            # Only "attacker" is in active cooldown (80s elapsed vs 60s? Wait: cooldown was 1000+60=1060; reset window)
            limiter2 = LoginRateLimiter(max_failures=2, window_sec=10.0, cooldown_sec=120.0, max_buckets=3, clock=clock)
            limiter2.record_failure("hot-attacker")
            limiter2.record_failure("hot-attacker")
            limiter2.record_failure("expired-1")
            clock.advance(15.0)  # expired-1 window expired; hot-attacker still has >100s cooldown left
            limiter2.record_failure("fresh-a")
            limiter2.record_failure("fresh-b")
            self.assertFalse(limiter2.check_allowed("hot-attacker")[0])

            corrupt_rev = root / "corrupt-rev.json"
            corrupt_rev.write_text('{"tok-ok": 9999999999, "bad": "not-int"}', encoding="utf-8")
            rev_corrupt = BoundedRevocationStore(backing_file=corrupt_rev)
            self.assertEqual(rev_corrupt._entries, {})
            self.assertTrue(rev_corrupt.is_revoked("tok-ok"))
            with self.assertRaises(SecurityBoundaryError) as ctx_rc:
                rev_corrupt.revoke("tok-new", 9999999999)
            self.assertEqual(ctx_rc.exception.code, "REVOCATION_STORE_CORRUPTED")
            self.assertEqual(ctx_rc.exception.status, 503)
            self.assertIn('"bad": "not-int"', corrupt_rev.read_text(encoding="utf-8"))

            # 4. GraduatedRiskController freeze write failure preserves state without clearing buffers
            freeze_file = root / "risk-freeze.json"
            ctrl = GraduatedRiskController(
                freeze_file=freeze_file,
                cooldown_score_threshold=100,
                freeze_score_threshold=20,
                min_auth_anomalies=2,
                clock=clock,
                wall_clock=clock,
            )
            ctrl.record_authenticated_anomaly("ip-1|ua")
            ctrl.record_authenticated_anomaly("ip-2|ua")
            ctrl.evaluate_and_record(source_fingerprint="ip-1|ua", weight=10, destructive=True)
            with unittest.mock.patch("hub.security.atomic_write_private_json", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    ctrl.evaluate_and_record(source_fingerprint="ip-2|ua", weight=12, destructive=True)
            self.assertTrue(len(ctrl._extreme_events) >= 2)
            self.assertTrue(len(ctrl._anomalies) >= 2)

            # 5. prepare_unix_socket_path whitespace socket_group -> 0o700; health_only skips disk files
            ws_sock = root / "ws-priv" / "http.sock"
            prepare_unix_socket_path(ws_sock, socket_group="   ")
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(ws_sock.parent.stat().st_mode), 0o700)

            health_state = root / "health-only-state"
            health_state.mkdir()
            (health_state / "revoked-sessions.json").write_text("{corrupt", encoding="utf-8")
            (health_state / "risk-freeze.json").write_text("{corrupt", encoding="utf-8")
            ui_dir = root / "ui"
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text("<html>__CSRF_TOKEN__ __SESSION_TOKEN__</html>", encoding="utf-8")
            zt_health = ZeroTrustPluginHTTPServer(
                ("127.0.0.1", 0),
                ZeroTrustPluginRequestHandler,
                plugin_id="hprobe",
                ui_key="hprobe",
                cookie_name="xiaomi_hprobe_session",
                session_header_name="X-Hprobe-Session",
                state_dir=health_state,
                ui_dir=ui_dir,
                health_only=True,
            )
            try:
                self.assertEqual(zt_health.secret_key, b"")
                self.assertFalse((health_state / "session.key").exists())
            finally:
                zt_health.server_close()

            # 6. index.html static bypass & HTTP framing / RecursionError hardening on ZT and Hub servers
            class _R4EchoHandler(ZeroTrustPluginRequestHandler):
                def handle_api_post(self, base_prefix: str, sub_path: str) -> None:
                    if sub_path == "/api/x":
                        if not self._require_auth(mutate=True):
                            return
                        body = self._read_json_object()
                        self._send_json(200, {"ok": True, "echo": body})
                        return
                    super().handle_api_post(base_prefix, sub_path)

            zt_srv = ZeroTrustPluginHTTPServer(
                ("127.0.0.1", 0),
                _R4EchoHandler,
                plugin_id="r4probe",
                ui_key="r4probe",
                cookie_name="xiaomi_r4probe_session",
                session_header_name="X-R4probe-Session",
                state_dir=root / "zt-r4-state",
                ui_dir=ui_dir,
                user_id="u10001",
                dev=True,
            )
            threading.Thread(target=zt_srv.serve_forever, daemon=True).start()
            try:
                zp = zt_srv.server_address[1]
                for bypass_path in (
                    "/plugin/u10001/r4probe/%69ndex.html",
                    "/plugin/u10001/r4probe/./index.html",
                    "/plugin/u10001/r4probe//index.html",
                ):
                    conn = http.client.HTTPConnection("127.0.0.1", zp, timeout=5)
                    try:
                        conn.request("GET", bypass_path)
                        r_bp = conn.getresponse()
                        self.assertEqual(r_bp.status, 404, msg=bypass_path)
                        self.assertNotIn("__SESSION_TOKEN__", r_bp.read().decode("utf-8"))
                    finally:
                        conn.close()

                # Bootstrap session/csrf from index.html
                with urllib.request.urlopen(f"http://127.0.0.1:{zp}/plugin/u10001/r4probe/index.html", timeout=5) as r_idx:
                    zt_csrf, zt_sess = r_idx.read().decode("utf-8").replace("<html>", "").replace("</html>", "").split(" ", 1)

                # TE, dup CL, signed CL, duplicate Host, RecursionError JSON
                bad_raw_reqs = [
                    (f"POST /plugin/u10001/r4probe/api/x HTTP/1.1\r\nHost: 127.0.0.1:{zp}\r\nX-R4probe-Session: {zt_sess}\r\nX-CSRF-Token: {zt_csrf}\r\nTransfer-Encoding: chunked\r\nContent-Length: 2\r\n\r\n{{}}", 400),
                    (f"POST /plugin/u10001/r4probe/api/x HTTP/1.1\r\nHost: 127.0.0.1:{zp}\r\nX-R4probe-Session: {zt_sess}\r\nX-CSRF-Token: {zt_csrf}\r\nContent-Length: 2\r\nContent-Length: 2\r\n\r\n{{}}", 400),
                    (f"POST /plugin/u10001/r4probe/api/x HTTP/1.1\r\nHost: 127.0.0.1:{zp}\r\nX-R4probe-Session: {zt_sess}\r\nX-CSRF-Token: {zt_csrf}\r\nContent-Length: +2\r\n\r\n{{}}", 400),
                    (f"POST /plugin/u10001/r4probe/api/x HTTP/1.1\r\nHost: 127.0.0.1:{zp}\r\nHost: 127.0.0.1:{zp}\r\nX-R4probe-Session: {zt_sess}\r\nX-CSRF-Token: {zt_csrf}\r\nContent-Length: 2\r\n\r\n{{}}", 403),
                ]
                for raw_req, expected_st in bad_raw_reqs:
                    with socket.create_connection(("127.0.0.1", zp), timeout=5) as s_bad:
                        s_bad.sendall(raw_req.encode("ascii"))
                        resp_bad = http.client.HTTPResponse(s_bad)
                        resp_bad.begin()
                        self.assertEqual(resp_bad.status, expected_st)
                        resp_bad.read()

                with unittest.mock.patch("hub.security.json.loads", side_effect=RecursionError("max depth")):
                    conn = http.client.HTTPConnection("127.0.0.1", zp, timeout=5)
                    try:
                        conn.request(
                            "POST",
                            "/plugin/u10001/r4probe/api/x",
                            body=b"{}",
                            headers={
                                "Content-Type": "application/json",
                                "X-R4probe-Session": zt_sess,
                                "X-CSRF-Token": zt_csrf,
                            },
                        )
                        r_rec = conn.getresponse()
                        self.assertEqual(r_rec.status, 400)
                        rec_raw = r_rec.read().decode("utf-8")
                    finally:
                        conn.close()
                self.assertEqual(json.loads(rec_raw)["errorCode"], "INVALID_JSON")
            finally:
                zt_srv.shutdown()
                zt_srv.server_close()

            # 7. HubRequestHandler index.html bypass + HubWebServer health_only + sigterm_shutdown_context live shutdown
            minas = _create_fake_minas_checkout(root)
            cat_dir = root / "r4-cat"
            build_catalog(
                minas_dir=minas,
                output_dir=cat_dir,
                signing_key=root / "keys" / "r4.pem",
                create_key=True,
                allow_unverified_source=True,
                plugin_ids=["devicemanager"],
            )
            nas_root = root / "r4-nas"
            (nas_root / "data" / "plugin").mkdir(parents=True, exist_ok=True)
            inst_r4 = HubInstaller(
                catalog_dir=cat_dir,
                public_key=cat_dir / "repository-public.pem",
                user_id="u10001",
                root=nas_root,
                execute_system=False,
            )
            hub_r4 = HubWebServer(
                ("127.0.0.1", 0),
                installer=inst_r4,
                admin_secret="r4-unit-test-secret-token-long-enough",
                dev=True,
            )
            threading.Thread(target=hub_r4.serve_forever, daemon=True).start()
            try:
                hp = hub_r4.server_address[1]
                for hub_bypass in ("/plugin/u10001/pluginhub/%69ndex.html", "/plugin/u10001/pluginhub/./index.html"):
                    conn = http.client.HTTPConnection("127.0.0.1", hp, timeout=5)
                    try:
                        conn.request("GET", hub_bypass)
                        r_hb = conn.getresponse()
                        self.assertEqual(r_hb.status, 404, msg=hub_bypass)
                        r_hb.read()
                    finally:
                        conn.close()
            finally:
                hub_r4.shutdown()
                hub_r4.server_close()

            if hasattr(signal, "SIGTERM") and threading.current_thread() is threading.main_thread():
                srv_sig = HubWebServer(
                    ("127.0.0.1", 0),
                    installer=inst_r4,
                    admin_secret="r4-unit-test-secret-token-long-enough",
                    dev=False,
                    health_only=True,
                )
                with sigterm_shutdown_context() as (stop_ev, reg_fn, disp_box):
                    reg_fn(srv_sig)
                    t_sig = threading.Timer(0.15, lambda: signal.raise_signal(signal.SIGTERM))
                    t_sig.start()
                    try:
                        srv_sig.serve_forever(poll_interval=0.05)
                    finally:
                        reg_fn(None)
                        t_sig.cancel()
                        srv_sig.server_close()
                self.assertTrue(stop_ev.is_set())
                self.assertTrue(disp_box[0])

    def test_pr30_p2_1_atomic_login_limiter_lockfree_pbkdf2_and_totp_clock_rollback(self) -> None:
        import hashlib
        import time

        # 1. Atomic LoginRateLimiter prevents parallel barrier bypass & enforces global failure budget
        limiter = LoginRateLimiter(max_failures=5, window_sec=60.0, cooldown_sec=30.0, global_max_failures=20)
        barrier = threading.Barrier(20)
        admitted: list[int] = []
        admitted_lock = threading.Lock()

        def _worker() -> None:
            barrier.wait(timeout=5.0)
            ok, _retry, rid = limiter.try_acquire("192.168.1.50")
            if ok:
                with admitted_lock:
                    admitted.append(rid)
                time.sleep(0.02)
                limiter.commit_failure("192.168.1.50", rid)

        threads = [threading.Thread(target=_worker) for _ in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)
        self.assertLessEqual(len(admitted), 5)
        self.assertEqual(len(admitted), 5)
        self.assertFalse(limiter.try_acquire("192.168.1.50")[0])

        # Global failure budget across 20 distinct SLAAC IPv6 addresses blocks the 21st new IP
        g_limiter = LoginRateLimiter(max_failures=5, window_sec=60.0, cooldown_sec=30.0, global_max_failures=20)
        for idx in range(20):
            ok_g, _, rid_g = g_limiter.try_acquire(f"2001:db8::{idx:x}")
            self.assertTrue(ok_g)
            g_limiter.commit_failure(f"2001:db8::{idx:x}", rid_g)
        ok_21, retry_21, _ = g_limiter.try_acquire("2001:db8::ff")
        self.assertFalse(ok_21)
        self.assertGreater(retry_21, 0)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            minas = _create_fake_minas_checkout(root / "minas")
            cat_dir = root / "cat"
            build_catalog(
                minas_dir=minas,
                output_dir=cat_dir,
                signing_key=root / "repo.pem",
                create_key=True,
                allow_unverified_source=True,
                plugin_ids=["devicemanager"],
            )
            nas_root = root / "nas"
            (nas_root / "data" / "plugin").mkdir(parents=True, exist_ok=True)
            inst = HubInstaller(
                catalog_dir=cat_dir,
                public_key=cat_dir / "repository-public.pem",
                user_id="u10001",
                root=nas_root,
                execute_system=False,
            )
            srv = HubWebServer(
                ("127.0.0.1", 0),
                installer=inst,
                admin_secret="init-boot-secret-2026-long",
                dev=False,
                trusted_proxy=False,
            )
            try:
                # 2. Slow PBKDF2 login MUST NOT block `session_guard_snapshot()`
                srv.lan_auth.set_custom_password(
                    current_secret="init-boot-secret-2026-long",
                    new_password="OwnerCustomPass#2026!",
                )
                pbkdf2_entered = threading.Event()
                pbkdf2_release = threading.Event()
                orig_pbkdf2 = hashlib.pbkdf2_hmac

                def _slow_pbkdf2(hash_name: str, password: bytes, salt: bytes, iterations: int) -> bytes:
                    pbkdf2_entered.set()
                    pbkdf2_release.wait(timeout=5.0)
                    return orig_pbkdf2(hash_name, password, salt, iterations)

                with unittest.mock.patch("hub.security.hashlib.pbkdf2_hmac", side_effect=_slow_pbkdf2):
                    login_res: list[tuple[bool, str, str]] = []
                    t_login = threading.Thread(
                        target=lambda: login_res.append(srv.lan_auth.authenticate_login("OwnerCustomPass#2026!"))
                    )
                    t_login.start()
                    self.assertTrue(pbkdf2_entered.wait(timeout=3.0))
                    t0 = time.monotonic()
                    snap = srv.lan_auth.session_guard_snapshot()
                    elapsed = time.monotonic() - t0
                    self.assertEqual(snap[0], False)
                    self.assertLess(elapsed, 0.05)
                    pbkdf2_release.set()
                    t_login.join(timeout=5.0)
                    self.assertEqual(login_res[0], (True, "aal1", ""))

                # 3. HTTP `/api/auth/login` barrier concurrency with 20 threads: at most max_failures reach authenticate_login
                srv.login_concurrency_guard = threading.BoundedSemaphore(20)
                auth_calls = [0]
                auth_lock = threading.Lock()
                orig_auth_login = srv.lan_auth.authenticate_login

                def _counting_auth(secret: str, totp: str | None = None) -> tuple[bool, str, str]:
                    with auth_lock:
                        auth_calls[0] += 1
                    time.sleep(0.03)
                    return orig_auth_login(secret, totp)

                threading.Thread(target=srv.serve_forever, daemon=True).start()
                port = srv.server_address[1]
                http_barrier = threading.Barrier(20)
                statuses: list[int] = []
                st_lock = threading.Lock()

                def _post_wrong() -> None:
                    http_barrier.wait(timeout=5.0)
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/auth/login",
                        data=json.dumps({"userId": "u10001", "token": "wrong-pass-attempt"}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    try:
                        with urllib.request.urlopen(req, timeout=5) as r:
                            code = r.status
                    except urllib.error.HTTPError as exc:
                        code = exc.code
                        exc.close()
                    with st_lock:
                        statuses.append(code)

                with unittest.mock.patch.object(srv.lan_auth, "authenticate_login", side_effect=_counting_auth):
                    http_threads = [threading.Thread(target=_post_wrong) for _ in range(20)]
                    for ht in http_threads:
                        ht.start()
                    for ht in http_threads:
                        ht.join(timeout=10.0)
                self.assertLessEqual(auth_calls[0], 5)
                self.assertEqual(statuses.count(429), 15)
                self.assertEqual(statuses.count(401), 5)

                # 4. TOTP clock-rollback guard: future `lastUsedTotpStep` does not permanently lock out TOTP
                totp_b32 = srv.lan_auth.begin_totp_enrollment(current_secret="OwnerCustomPass#2026!")
                base_step = 60_000_000
                with unittest.mock.patch.object(srv.lan_auth, "wall_clock", return_value=float(base_step * 30 + 5)):
                    srv.lan_auth.confirm_totp_enrollment(
                        code=compute_totp_code(totp_b32, for_time=base_step * 30)
                    )
                # Poison lastUsedTotpStep far in the future (simulating SYS_TIME jump + subsequent rollback)
                with srv.lan_auth._lock:
                    prev_st = dict(srv.lan_auth._state)
                    srv.lan_auth._state["lastUsedTotpStep"] = base_step + 10_000
                    srv.lan_auth._persist_locked(prev_st)

                next_step = base_step + 2
                with unittest.mock.patch.object(srv.lan_auth, "wall_clock", return_value=float(next_step * 30 + 5)):
                    ok_rb, aal_rb, err_rb = srv.lan_auth.authenticate_login(
                        "OwnerCustomPass#2026!",
                        compute_totp_code(totp_b32, for_time=next_step * 30),
                    )
                    self.assertTrue(ok_rb, msg=err_rb)
                    self.assertEqual(aal_rb, "aal2")
                    self.assertEqual(srv.lan_auth._state["lastUsedTotpStep"], next_step)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_pr30_p3_1_revocation_overflow_bumps_epoch_across_all_channels_never_resurrects(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            minas = _create_fake_minas_checkout(root / "minas")
            cat_dir = root / "cat"
            build_catalog(
                minas_dir=minas,
                output_dir=cat_dir,
                signing_key=root / "repo.pem",
                create_key=True,
                allow_unverified_source=True,
                plugin_ids=["devicemanager"],
            )
            nas_root = root / "nas"
            (nas_root / "data" / "plugin").mkdir(parents=True, exist_ok=True)
            inst = HubInstaller(
                catalog_dir=cat_dir,
                public_key=cat_dir / "repository-public.pem",
                user_id="u10001",
                root=nas_root,
                execute_system=False,
            )
            boot_secret = "init-boot-secret-2026-long"
            signing_mat = b"fixed-signing-key-for-p3-1-test!"
            srv = HubWebServer(
                ("127.0.0.1", 0),
                installer=inst,
                admin_secret=boot_secret,
                dev=False,
                trusted_proxy=True,
                proxy_token="gw-p3-1-token-2026-long",
                session_signing_key=signing_mat,
            )
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                port = srv.server_address[1]
                # Issue an app_proxy token (epoch 0) and a lan_direct token (epoch 0)
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request(
                        "GET",
                        "/plugin/u10001/pluginhub/index.html",
                        headers={
                            "X-Xiaomi-Proxy-Token": "gw-p3-1-token-2026-long",
                            "X-Xiaomi-Client-Verify": "SUCCESS",
                            "X-Xiaomi-Client-DN": "CN=nas.10001.mobile",
                        },
                    )
                    r_idx = conn.getresponse()
                    self.assertEqual(r_idx.status, 200)
                    html = r_idx.read().decode("utf-8")
                finally:
                    conn.close()
                app_tok_0 = html.split('name="session-token" content="')[1].split('"')[0]

                req_login = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/auth/login",
                    data=json.dumps({"userId": "u10001", "token": boot_secret}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req_login, timeout=5) as r_lan:
                    lan_tok_0 = json.loads(r_lan.read().decode("utf-8"))["sessionToken"]

                # Revoke 1,025 distinct unexpired tokens (starting with app_tok_0)
                future_exp = int(srv.revocation_store.wall_clock()) + 86400
                srv.revocation_store.revoke(app_tok_0, future_exp)
                for idx in range(1, 1025):
                    srv.revocation_store.revoke(
                        f"{future_exp}.u10001.app_proxy.aal1.0.nonce{idx}.sig",
                        future_exp,
                    )

                # Epoch bumped to 1 on both revocation_store and lan_auth; earliest revoked token stays rejected
                self.assertEqual(srv.revocation_store.epoch, 1)
                self.assertEqual(srv.lan_auth.session_epoch, 1)
                self.assertTrue(srv.revocation_store.is_revoked(app_tok_0))
                self.assertTrue(srv.revocation_store.is_revoked(lan_tok_0))

                # Both app_tok_0 and lan_tok_0 are rejected with 401 on HTTP requests (even with valid proxy/mTLS headers)
                for hdrs in (
                    {
                        "X-Xiaomi-Proxy-Token": "gw-p3-1-token-2026-long",
                        "X-Xiaomi-Client-Verify": "SUCCESS",
                        "X-Xiaomi-Client-DN": "CN=nas.10001.mobile",
                        "X-Hub-Session": app_tok_0,
                    },
                    {"X-Hub-Session": lan_tok_0},
                ):
                    with self.assertRaises(urllib.error.HTTPError) as ctx_401:
                        urllib.request.urlopen(
                            urllib.request.Request(f"http://127.0.0.1:{port}/api/catalog", headers=hdrs),
                            timeout=5,
                        )
                    code = ctx_401.exception.code
                    ctx_401.exception.close()
                    self.assertEqual(code, 401)
            finally:
                srv.shutdown()
                srv.server_close()

            # Restarting HubWebServer preserves the bumped revocation epoch across restarts
            srv2 = HubWebServer(
                ("127.0.0.1", 0),
                installer=inst,
                admin_secret=boot_secret,
                dev=False,
                trusted_proxy=True,
                proxy_token="gw-p3-1-token-2026-long",
                session_signing_key=signing_mat,
            )
            try:
                self.assertEqual(srv2.revocation_store.epoch, 1)
                self.assertEqual(srv2.lan_auth.session_epoch, 1)
                self.assertTrue(srv2.revocation_store.is_revoked(app_tok_0))
                self.assertTrue(srv2.revocation_store.is_revoked(lan_tok_0))
            finally:
                srv2.server_close()

    def test_pr30_r2_n1_single_epoch_source_reset_recovery_and_overflow_rollback(self) -> None:
        import http.client
        import json
        import tempfile
        import threading
        import unittest.mock
        import urllib.request
        from hub.installer import HubInstaller
        from hub.security import SecurityBoundaryError, atomic_write_private_json
        from hub.server import HubWebServer
        from scripts.build_catalog import build_catalog

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            minas = _create_fake_minas_checkout(root / "minas")
            cat_dir = root / "cat"
            build_catalog(
                minas_dir=minas,
                output_dir=cat_dir,
                signing_key=root / "repo.pem",
                create_key=True,
                allow_unverified_source=True,
                plugin_ids=["devicemanager"],
            )
            nas_root = root / "nas"
            (nas_root / "data" / "plugin").mkdir(parents=True, exist_ok=True)
            inst = HubInstaller(
                catalog_dir=cat_dir,
                public_key=cat_dir / "repository-public.pem",
                user_id="u10001",
                root=nas_root,
                execute_system=False,
            )
            boot_secret = "init-boot-secret-2026-long"
            signing_mat = b"fixed-signing-key-for-n1-test!!"

            # 1. Legacy revoked-sessions.json carrying __epoch__=3 while lan-auth.json is freshly reset (0):
            #    HubWebServer reconciles lan_auth epoch to 3, strips __epoch__, and both LAN & app_proxy pass /api/status.
            rev_file = inst.security_state_dir / "revoked-sessions.json"
            inst.security_state_dir.mkdir(parents=True, exist_ok=True)
            atomic_write_private_json(rev_file, {"__epoch__": 3}, mode=0o600)

            srv = HubWebServer(
                ("127.0.0.1", 0),
                installer=inst,
                admin_secret=boot_secret,
                dev=False,
                trusted_proxy=True,
                proxy_token="gw-n1-token-2026-long",
                session_signing_key=signing_mat,
            )
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                self.assertEqual(srv.lan_auth.session_epoch, 3)
                self.assertEqual(srv.revocation_store.epoch, 3)
                rev_disk = json.loads(rev_file.read_text(encoding="utf-8"))
                self.assertNotIn("__epoch__", rev_disk)

                port = srv.server_address[1]
                # Issue app_proxy token and verify /api/status -> 200
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request(
                        "GET",
                        "/plugin/u10001/pluginhub/index.html",
                        headers={
                            "X-Xiaomi-Proxy-Token": "gw-n1-token-2026-long",
                            "X-Xiaomi-Client-Verify": "SUCCESS",
                            "X-Xiaomi-Client-DN": "CN=nas.10001.mobile",
                        },
                    )
                    html = conn.getresponse().read().decode("utf-8")
                finally:
                    conn.close()
                app_tok = html.split('name="session-token" content="')[1].split('"')[0]
                with urllib.request.urlopen(
                    urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/status",
                        headers={
                            "X-Xiaomi-Proxy-Token": "gw-n1-token-2026-long",
                            "X-Xiaomi-Client-Verify": "SUCCESS",
                            "X-Xiaomi-Client-DN": "CN=nas.10001.mobile",
                            "X-Hub-Session": app_tok,
                        },
                    ),
                    timeout=5,
                ) as r_app_st:
                    self.assertEqual(r_app_st.status, 200)

                # Login via LAN and verify /api/status -> 200
                req_login = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/auth/login",
                    data=json.dumps({"userId": "u10001", "token": boot_secret}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req_login, timeout=5) as r_lan:
                    lan_tok = json.loads(r_lan.read().decode("utf-8"))["sessionToken"]
                with urllib.request.urlopen(
                    urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/status",
                        headers={"X-Hub-Session": lan_tok},
                    ),
                    timeout=5,
                ) as r_lan_st:
                    self.assertEqual(r_lan_st.status, 200)
            finally:
                srv.shutdown()
                srv.server_close()

            # Deleting lan-auth.json now resets sessionEpoch cleanly to 0 with no competing __epoch__
            (inst.security_state_dir / "lan-auth.json").unlink()
            srv_reset = HubWebServer(
                ("127.0.0.1", 0),
                installer=inst,
                admin_secret=boot_secret,
                dev=False,
                trusted_proxy=True,
                proxy_token="gw-n1-token-2026-long",
                session_signing_key=signing_mat,
            )
            threading.Thread(target=srv_reset.serve_forever, daemon=True).start()
            try:
                self.assertEqual(srv_reset.lan_auth.session_epoch, 0)
                self.assertEqual(srv_reset.revocation_store.epoch, 0)
                rport = srv_reset.server_address[1]

                # 2. Seed 1,023 entries, revoke the 1,024th via API, then simulate bump_session_epoch failing on 1,025th
                future_exp = int(srv_reset.revocation_store.wall_clock()) + 86400
                first_tok = f"{future_exp}.u10001.app_proxy.aal1.0.nonce0.sig"
                with srv_reset.revocation_store._lock:
                    for idx in range(1, 1024):
                        srv_reset.revocation_store._entries[
                            srv_reset.revocation_store._digest(
                                f"{future_exp}.u10001.app_proxy.aal1.0.nonce{idx}.sig"
                            )
                        ] = future_exp
                    srv_reset.revocation_store._persist_locked()
                srv_reset.revocation_store.revoke(first_tok, future_exp)
                with unittest.mock.patch.object(
                    srv_reset.lan_auth,
                    "bump_session_epoch",
                    side_effect=SecurityBoundaryError("AUTH_PERSIST_FAILED", "disk full", 503),
                ):
                    with self.assertRaises(SecurityBoundaryError) as ctx_err:
                        srv_reset.revocation_store.revoke(
                            f"{future_exp}.u10001.app_proxy.aal1.0.nonce1024.sig",
                            future_exp,
                        )
                    self.assertEqual(ctx_err.exception.code, "REVOCATION_PERSIST_FAILED")

                # Existing 1,024 revoked tokens stay revoked & epoch stays 0; new sessions remain valid
                self.assertTrue(srv_reset.revocation_store.is_revoked(first_tok))
                self.assertEqual(srv_reset.lan_auth.session_epoch, 0)
                self.assertEqual(srv_reset.revocation_store.epoch, 0)
                req_ok = urllib.request.Request(
                    f"http://127.0.0.1:{rport}/api/auth/login",
                    data=json.dumps({"userId": "u10001", "token": boot_secret}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req_ok, timeout=5) as r_ok:
                    fresh_tok = json.loads(r_ok.read().decode("utf-8"))["sessionToken"]
                with urllib.request.urlopen(
                    urllib.request.Request(
                        f"http://127.0.0.1:{rport}/api/status",
                        headers={"X-Hub-Session": fresh_tok},
                    ),
                    timeout=5,
                ) as r_ok_st:
                    self.assertEqual(r_ok_st.status, 200)
            finally:
                srv_reset.shutdown()
                srv_reset.server_close()

    def test_pr30_r2_n2_total_body_deadline_and_slow_body_does_not_starve_login_semaphore(self) -> None:
        import json
        import socket
        import tempfile
        import threading
        import time
        import urllib.request
        from adapters.devicemanager.runtime import server as dm_server
        from hub.installer import HubError, HubInstaller
        from hub.security import SecurityBoundaryError, ZeroTrustPluginRequestHandler
        from hub.server import HubRequestHandler, HubWebServer
        from hub.services.pcbackup_companion import PcBackupCompanionRequestHandler
        from scripts.build_catalog import build_catalog

        class _TrickleConn:
            def gettimeout(self) -> float | None:
                return 30.0

            def settimeout(self, _val: float | None) -> None:
                return

        class _TrickleRfile:
            def read1(self, _n: int) -> bytes:
                time.sleep(0.5)
                return b"x"

            def read(self, _n: int) -> bytes:
                time.sleep(0.5)
                return b"x"

        # 1. All 4 handlers enforce total monotonic deadline across trickle 1-byte reads (~1.2s -> <= 2.5s)
        for handler_cls, exc_cls in (
            (HubRequestHandler, HubError),
            (ZeroTrustPluginRequestHandler, SecurityBoundaryError),
            (dm_server.DeviceManagerRequestHandler, ValueError),
            (PcBackupCompanionRequestHandler, ValueError),
        ):
            h = handler_cls.__new__(handler_cls)
            h.connection = _TrickleConn()  # type: ignore[assignment]
            h.rfile = _TrickleRfile()  # type: ignore[assignment]
            h.close_connection = False
            t0 = time.monotonic()
            with self.assertRaises(exc_cls):
                h._read_exact_body(10, timeout_sec=1.2)
            elapsed = time.monotonic() - t0
            self.assertGreaterEqual(elapsed, 1.0)
            self.assertLess(elapsed, 3.0)
            self.assertTrue(h.close_connection)

        # 2. Two slowloris connections stalling in _read_exact_body MUST NOT consume login_concurrency_guard (2)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            minas = _create_fake_minas_checkout(root / "minas")
            cat_dir = root / "cat"
            build_catalog(
                minas_dir=minas,
                output_dir=cat_dir,
                signing_key=root / "repo.pem",
                create_key=True,
                allow_unverified_source=True,
                plugin_ids=["devicemanager"],
            )
            nas_root = root / "nas"
            (nas_root / "data" / "plugin").mkdir(parents=True, exist_ok=True)
            inst = HubInstaller(
                catalog_dir=cat_dir,
                public_key=cat_dir / "repository-public.pem",
                user_id="u10001",
                root=nas_root,
                execute_system=False,
            )
            boot_secret = "init-boot-secret-2026-long"
            srv = HubWebServer(
                ("127.0.0.1", 0),
                installer=inst,
                admin_secret=boot_secret,
                dev=False,
                trusted_proxy=False,
            )
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            slow_sockets: list[socket.socket] = []
            try:
                port = srv.server_address[1]
                for _ in range(2):
                    s = socket.create_connection(("127.0.0.1", port), timeout=5.0)
                    slow_sockets.append(s)
                    s.sendall(
                        (
                            f"POST /api/auth/login HTTP/1.1\r\n"
                            f"Host: 127.0.0.1:{port}\r\n"
                            f"Content-Type: application/json\r\n"
                            f"Content-Length: 512\r\n\r\n"
                            '{"'
                        ).encode("ascii")
                    )
                time.sleep(0.15)
                # While both slow sockets remain connected & stalled mid-body, a 3rd valid login succeeds (200, NOT 429)
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/auth/login",
                    data=json.dumps({"userId": "u10001", "token": boot_secret}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertTrue(json.loads(resp.read().decode("utf-8"))["ok"])
            finally:
                for s in slow_sockets:
                    try:
                        s.close()
                    except OSError:
                        pass
                srv.shutdown()
                srv.server_close()

    def test_pr30_r2_n4_trusted_login_source_survives_global_cooldown_and_reports_scope(self) -> None:
        import json
        import os
        import stat
        import tempfile
        import threading
        import urllib.error
        import urllib.request
        from hub.installer import HubInstaller
        from hub.security import LoginRateLimiter
        from hub.server import HubWebServer
        from scripts.build_catalog import build_catalog

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            trust_file = root / "trusted-login-sources.json"
            wall = [1_700_000_000.0]
            mono = [100.0]
            limiter = LoginRateLimiter(
                max_failures=5,
                window_sec=60.0,
                cooldown_sec=30.0,
                global_max_failures=20,
                trusted_sources_file=trust_file,
                trusted_source_ttl_sec=3600.0,
                clock=lambda: mono[0],
                wall_clock=lambda: wall[0],
            )
            ok_own, _, rid_own = limiter.try_acquire("192.168.1.10", source_fingerprint="192.168.1.10|OwnerUA")
            self.assertTrue(ok_own)
            limiter.record_success("192.168.1.10", rid_own, source_fingerprint="192.168.1.10|OwnerUA")
            self.assertTrue(trust_file.is_file())
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(trust_file.stat().st_mode), 0o600)
            self.assertNotIn("OwnerUA", trust_file.read_text(encoding="utf-8"))

            # Saturate global failure budget from 20 SLAAC IPv6 attackers
            for idx in range(20):
                ok_a, _, rid_a, sc_a = limiter.try_acquire_scoped(
                    f"2001:db8::{idx:x}",
                    source_fingerprint=f"2001:db8::{idx:x}|EvilUA",
                )
                self.assertTrue(ok_a)
                self.assertEqual(sc_a, "")
                limiter.commit_failure(f"2001:db8::{idx:x}", rid_a)

            # Untrusted new source is blocked with scope='global'
            ok_u, retry_u, _, sc_u = limiter.try_acquire_scoped(
                "2001:db8::ff",
                source_fingerprint="2001:db8::ff|EvilUA",
            )
            self.assertFalse(ok_u)
            self.assertGreater(retry_u, 0)
            self.assertEqual(sc_u, "global")

            # Same IP with DIFFERENT User-Agent is NOT trusted -> blocked with scope='global'
            ok_diff_ua, _, _, sc_diff_ua = limiter.try_acquire_scoped(
                "192.168.1.10",
                source_fingerprint="192.168.1.10|EvilUA",
            )
            self.assertFalse(ok_diff_ua)
            self.assertEqual(sc_diff_ua, "global")

            # Previously successful OwnerUA survives global cooldown, yet remains bounded by max_failures=5 (scope='source')
            for _ in range(5):
                ok_t, _, rid_t, _ = limiter.try_acquire_scoped(
                    "192.168.1.10",
                    source_fingerprint="192.168.1.10|OwnerUA",
                )
                self.assertTrue(ok_t)
                limiter.commit_failure("192.168.1.10", rid_t)
            ok_t6, _, _, sc_t6 = limiter.try_acquire_scoped(
                "192.168.1.10",
                source_fingerprint="192.168.1.10|OwnerUA",
            )
            self.assertFalse(ok_t6)
            self.assertEqual(sc_t6, "source")

            # Restart preserves trusted source before TTL expiry; expires cleanly after TTL
            limiter2 = LoginRateLimiter(
                max_failures=5,
                window_sec=60.0,
                cooldown_sec=30.0,
                global_max_failures=20,
                trusted_sources_file=trust_file,
                trusted_source_ttl_sec=3600.0,
                clock=lambda: mono[0],
                wall_clock=lambda: wall[0],
            )
            for idx in range(20):
                _, _, rid_b = limiter2.try_acquire(f"2001:db9::{idx:x}", source_fingerprint=f"2001:db9::{idx:x}|EvilUA")
                limiter2.commit_failure(f"2001:db9::{idx:x}", rid_b)
            self.assertTrue(
                limiter2.try_acquire_scoped("192.168.1.10", source_fingerprint="192.168.1.10|OwnerUA")[0]
            )
            wall[0] += 4000.0
            ok_exp, _, _, sc_exp = limiter2.try_acquire_scoped(
                "192.168.1.10",
                source_fingerprint="192.168.1.10|OwnerUA",
            )
            self.assertFalse(ok_exp)
            self.assertEqual(sc_exp, "global")

            # HTTP HubWebServer E2E: untrusted UA receives rateLimitScope='global' + App hint while OwnerUA succeeds
            minas = _create_fake_minas_checkout(root / "minas")
            cat_dir = root / "cat"
            build_catalog(
                minas_dir=minas,
                output_dir=cat_dir,
                signing_key=root / "repo.pem",
                create_key=True,
                allow_unverified_source=True,
                plugin_ids=["devicemanager"],
            )
            nas_root = root / "nas"
            (nas_root / "data" / "plugin").mkdir(parents=True, exist_ok=True)
            inst = HubInstaller(
                catalog_dir=cat_dir,
                public_key=cat_dir / "repository-public.pem",
                user_id="u10001",
                root=nas_root,
                execute_system=False,
            )
            boot_secret = "init-boot-secret-2026-long"
            srv = HubWebServer(
                ("127.0.0.1", 0),
                installer=inst,
                admin_secret=boot_secret,
                dev=False,
                trusted_proxy=False,
            )
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                port = srv.server_address[1]
                req_owner = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/auth/login",
                    data=json.dumps({"userId": "u10001", "token": boot_secret}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "User-Agent": "OwnerUA/1.0"},
                    method="POST",
                )
                with urllib.request.urlopen(req_owner, timeout=5) as r_own:
                    self.assertEqual(r_own.status, 200)
                self.assertTrue((inst.security_state_dir / "trusted-login-sources.json").is_file())

                for idx in range(20):
                    _, _, rid_g = srv.login_limiter.try_acquire(
                        f"2001:db8:2::{idx:x}",
                        source_fingerprint=f"2001:db8:2::{idx:x}|AttackerUA/1.0",
                    )
                    srv.login_limiter.commit_failure(f"2001:db8:2::{idx:x}", rid_g)

                req_att = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/auth/login",
                    data=json.dumps({"userId": "u10001", "token": boot_secret}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "User-Agent": "AttackerUA/1.0"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_att:
                    urllib.request.urlopen(req_att, timeout=5)
                self.assertEqual(ctx_att.exception.code, 429)
                att_body = json.loads(ctx_att.exception.read().decode("utf-8"))
                ctx_att.exception.close()
                self.assertEqual(att_body["errorCode"], "LOGIN_RATE_LIMITED")
                self.assertEqual(att_body["rateLimitScope"], "global")
                self.assertIn("小米", att_body["error"])

                # OwnerUA/1.0 STILL succeeds via HTTP despite active global cooldown
                with urllib.request.urlopen(req_owner, timeout=5) as r_own2:
                    self.assertEqual(r_own2.status, 200)
            finally:
                srv.shutdown()
                srv.server_close()



    def test_pr30_audit_non_ascii_tokens_dual_proxy_tokens_release_bypass_and_channel_rotation(
        self,
    ) -> None:
        import re
        import time
        from http import HTTPStatus
        from hub.services.pcbackup_companion import PcBackupCompanionServer
        from hub.signing import ensure_signing_key, sign_detached

        # 1. LoginRateLimiter.release_reservation must discard _trusted_bypass_rids
        fake_now = [1000.0]
        limiter = LoginRateLimiter(
            max_failures=2,
            window_sec=60,
            cooldown_sec=30,
            global_max_failures=2,
            clock=lambda: fake_now[0],
            wall_clock=lambda: fake_now[0],
        )
        limiter.record_success("10.0.0.1", source_fingerprint="10.0.0.1|OwnerUA")
        for idx in range(limiter.global_max_failures):
            _, _, r_bad = limiter.try_acquire(f"10.0.0.{idx + 10}", source_fingerprint=f"10.0.0.{idx + 10}|BadUA")
            limiter.commit_failure(f"10.0.0.{idx + 10}", r_bad)
        allowed, _, res_bypass, _ = limiter.try_acquire_scoped(
            "10.0.0.1",
            source_fingerprint="10.0.0.1|OwnerUA",
        )
        self.assertTrue(allowed)
        self.assertIn(res_bypass, limiter._trusted_bypass_rids)
        limiter.release_reservation("10.0.0.1", res_bypass)
        self.assertNotIn(res_bypass, limiter._trusted_bypass_rids)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cat_dir = root / "catalog"
            cat_dir.mkdir(parents=True)
            key_path = root / "signing.pem"
            pub_key = cat_dir / "repository-public.pem"
            ensure_signing_key(key_path, pub_key, create=True)
            cat_doc = {"schemaVersion": 1, "name": "test", "generatedAt": 1762420000, "packages": []}
            (cat_dir / "catalog.json").write_text(json.dumps(cat_doc), encoding="utf-8")
            sign_detached(cat_dir / "catalog.json", key_path, cat_dir / "catalog.json.sig")
            nas_root = root / "nas-root"
            inst = HubInstaller(
                catalog_dir=cat_dir,
                public_key=pub_key,
                user_id="u10001",
                root=nas_root,
                execute_system=False,
            )

            # 2. HubWebServer: distinct proxy_token & cgi_proxy_token + non-ASCII headers return 401/403 (never 500)
            boot_secret = "init-boot-secret-2026-long"
            hub_srv = HubWebServer(
                ("127.0.0.1", 0),
                installer=inst,
                admin_secret=boot_secret,
                dev=False,
                trusted_proxy=True,
                proxy_token="tcp-proxy-token-long-2026",
                cgi_proxy_token="cgi-proxy-token-long-2026",
                admin_users={"u10001"},
            )
            threading.Thread(target=hub_srv.serve_forever, daemon=True).start()
            try:
                port = hub_srv.server_address[1]
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request(
                        "GET",
                        "/plugin/10001/pluginhub/api/catalog",
                        headers={
                            "X-Xiaomi-Authenticated-User": "u10001",
                            "X-Xiaomi-Proxy-Token": "cgi-proxy-token-long-2026",
                        },
                    )
                    r_cgi = conn.getresponse()
                    r_cgi.read()
                    self.assertEqual(r_cgi.status, 401)
                    conn.request(
                        "GET",
                        "/plugin/10001/pluginhub/index.html",
                        headers={
                            "X-Xiaomi-Authenticated-User": "u10001",
                            "X-Xiaomi-Proxy-Token": "cgi-proxy-token-long-2026",
                        },
                    )
                    r_idx = conn.getresponse()
                    idx_html = r_idx.read().decode("utf-8")
                    self.assertEqual(r_idx.status, 200)
                    # Cross-channel token confusion rejected
                    conn.request(
                        "GET",
                        "/plugin/10001/pluginhub/index.html",
                        headers={
                            "X-Xiaomi-Authenticated-User": "u10001",
                            "X-Xiaomi-Proxy-Token": "tcp-proxy-token-long-2026",
                        },
                    )
                    r_cross = conn.getresponse()
                    r_cross.read()
                    self.assertEqual(r_cross.status, 403)
                finally:
                    conn.close()

                m_sess = re.search(r'name="session-token" content="([^"]+)"', idx_html)
                m_csrf = re.search(r'name="csrf-token" content="([^"]+)"', idx_html)
                self.assertIsNotNone(m_sess)
                self.assertIsNotNone(m_csrf)
                assert m_sess and m_csrf
                app_sess = m_sess.group(1)
                app_csrf = m_csrf.group(1)

                bad_non_ascii_tok = (
                    f"{int(time.time()) + 3600}.u10001.lan_direct.aal1."
                    f"{hub_srv.lan_auth.session_epoch}.caf\xe9.deadbeef"
                )
                with socket.create_connection(("127.0.0.1", port), timeout=5) as s_bad:
                    s_bad.sendall(
                        (
                            f"GET /plugin/10001/pluginhub/api/catalog HTTP/1.1\r\n"
                            f"Host: 127.0.0.1:{port}\r\n"
                            f"X-Hub-Session: {bad_non_ascii_tok}\r\n\r\n"
                        ).encode("latin-1")
                    )
                    resp_bad = http.client.HTTPResponse(s_bad)
                    resp_bad.begin()
                    resp_bad.read()
                    self.assertEqual(resp_bad.status, 401)

                with socket.create_connection(("127.0.0.1", port), timeout=5) as s_csrf:
                    s_csrf.sendall(
                        (
                            f"POST /plugin/10001/pluginhub/api/install HTTP/1.1\r\n"
                            f"Host: 127.0.0.1:{port}\r\n"
                            f"X-Xiaomi-Authenticated-User: u10001\r\n"
                            f"X-Xiaomi-Proxy-Token: cgi-proxy-token-long-2026\r\n"
                            f"X-Hub-Session: {app_sess}\r\n"
                            f"X-CSRF-Token: caf\xe9\r\n"
                            f"Content-Type: application/json\r\nContent-Length: 2\r\n\r\n{{}}"
                        ).encode("latin-1")
                    )
                    resp_csrf = http.client.HTTPResponse(s_csrf)
                    resp_csrf.begin()
                    resp_csrf.read()
                    self.assertEqual(resp_csrf.status, 403)

                with socket.create_connection(("127.0.0.1", port), timeout=5) as s_px:
                    s_px.sendall(
                        (
                            f"GET /plugin/10001/pluginhub/index.html HTTP/1.1\r\n"
                            f"Host: 127.0.0.1:{port}\r\n"
                            f"X-Xiaomi-Proxy-Token: caf\xe9\r\n\r\n"
                        ).encode("latin-1")
                    )
                    resp_px = http.client.HTTPResponse(s_px)
                    resp_px.begin()
                    resp_px.read()
                    self.assertEqual(resp_px.status, 403)

                # App proxy session rotation on /api/auth/password returns a valid rotated app_proxy session
                conn2 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn2.request(
                        "POST",
                        "/plugin/10001/pluginhub/api/auth/password",
                        body=json.dumps(
                            {"currentToken": boot_secret, "newPassword": "AppRotatedPass#2026"}
                        ).encode("utf-8"),
                        headers={
                            "Host": f"127.0.0.1:{port}",
                            "Origin": f"http://127.0.0.1:{port}",
                            "Content-Type": "application/json",
                            "X-Xiaomi-Authenticated-User": "u10001",
                            "X-Xiaomi-Proxy-Token": "cgi-proxy-token-long-2026",
                            "X-Hub-Session": app_sess,
                            "X-CSRF-Token": app_csrf,
                        },
                    )
                    r_pw = conn2.getresponse()
                    pw_body = json.loads(r_pw.read().decode("utf-8"))
                    self.assertEqual(r_pw.status, 200)
                    self.assertIn("sessionToken", pw_body)
                    self.assertEqual(pw_body["sessionToken"].split(".")[2], "app_proxy")
                    conn2.request(
                        "GET",
                        "/plugin/10001/pluginhub/api/catalog",
                        headers={
                            "X-Xiaomi-Authenticated-User": "u10001",
                            "X-Xiaomi-Proxy-Token": "cgi-proxy-token-long-2026",
                            "X-Hub-Session": pw_body["sessionToken"],
                        },
                    )
                    r_cat = conn2.getresponse()
                    r_cat.read()
                    self.assertEqual(r_cat.status, 200)
                finally:
                    conn2.close()
            finally:
                hub_srv.shutdown()
                hub_srv.server_close()

            # 3. ZeroTrustPluginHTTPServer: distinct proxy_token & cgi_proxy_token + non-ASCII headers
            zt_ui = root / "zt-ui"
            zt_ui.mkdir()
            (zt_ui / "index.html").write_text("__CSRF_TOKEN__ __SESSION_TOKEN__", encoding="utf-8")

            class _ZtHandler(ZeroTrustPluginRequestHandler):
                def handle_api_get(self, base_prefix: str, sub_path: str, query: str) -> None:
                    if sub_path == "/api/ping":
                        if not self._require_auth(mutate=False):
                            return
                        self._send_json(200, {"ok": True})
                        return
                    super().handle_api_get(base_prefix, sub_path, query)

                def handle_api_post(self, base_prefix: str, sub_path: str) -> None:
                    if sub_path == "/api/ping":
                        if not self._require_auth(mutate=True):
                            return
                        self._drain_small_request_body()
                        self._send_json(200, {"ok": True})
                        return
                    super().handle_api_post(base_prefix, sub_path)

            zt_srv = ZeroTrustPluginHTTPServer(
                ("127.0.0.1", 0),
                _ZtHandler,
                plugin_id="ztprobe",
                ui_key="ztprobe",
                cookie_name="ztprobe_session",
                session_header_name="X-Ztprobe-Session",
                user_id="u10001",
                state_dir=root / "zt-state",
                ui_dir=zt_ui,
                dev=False,
                trusted_proxy=True,
                proxy_token="zt-tcp-proxy-token-2026",
                cgi_proxy_token="zt-cgi-proxy-token-2026",
                admin_users={"u10001"},
            )
            threading.Thread(target=zt_srv.serve_forever, daemon=True).start()
            try:
                zport = zt_srv.server_address[1]
                conn_z = http.client.HTTPConnection("127.0.0.1", zport, timeout=5)
                try:
                    conn_z.request(
                        "GET",
                        "/plugin/10001/ztprobe/index.html",
                        headers={
                            "X-Xiaomi-Authenticated-User": "u10001",
                            "X-Xiaomi-Proxy-Token": "zt-cgi-proxy-token-2026",
                        },
                    )
                    rz = conn_z.getresponse()
                    zt_csrf, zt_sess = rz.read().decode("utf-8").split(" ", 1)
                    self.assertEqual(rz.status, 200)
                    conn_z.request(
                        "GET",
                        "/plugin/10001/ztprobe/api/ping",
                        headers={
                            "X-Xiaomi-Authenticated-User": "u10001",
                            "X-Xiaomi-Proxy-Token": "zt-cgi-proxy-token-2026",
                            "X-Ztprobe-Session": zt_sess,
                        },
                    )
                    rz_api = conn_z.getresponse()
                    rz_api.read()
                    self.assertEqual(rz_api.status, 200)
                finally:
                    conn_z.close()

                bad_zt_tok = (
                    f"{int(time.time()) + 3600}.u10001.app_proxy.aal1."
                    f"{zt_srv.revocations.epoch}.caf\xe9.deadbeef"
                )
                with socket.create_connection(("127.0.0.1", zport), timeout=5) as sz_tok:
                    sz_tok.sendall(
                        (
                            f"GET /plugin/10001/ztprobe/index.html HTTP/1.1\r\n"
                            f"Host: 127.0.0.1:{zport}\r\n"
                            f"X-Ztprobe-Session: {bad_zt_tok}\r\n\r\n"
                        ).encode("latin-1")
                    )
                    rz_tok = http.client.HTTPResponse(sz_tok)
                    rz_tok.begin()
                    rz_tok.read()
                    self.assertEqual(rz_tok.status, 401)

                with socket.create_connection(("127.0.0.1", zport), timeout=5) as sz_csrf:
                    sz_csrf.sendall(
                        (
                            f"POST /plugin/10001/ztprobe/api/ping HTTP/1.1\r\n"
                            f"Host: 127.0.0.1:{zport}\r\n"
                            f"X-Xiaomi-Authenticated-User: u10001\r\n"
                            f"X-Xiaomi-Proxy-Token: zt-cgi-proxy-token-2026\r\n"
                            f"X-Ztprobe-Session: {zt_sess}\r\n"
                            f"X-CSRF-Token: caf\xe9\r\n"
                            f"Content-Length: 2\r\n\r\n{{}}"
                        ).encode("latin-1")
                    )
                    rz_csrf = http.client.HTTPResponse(sz_csrf)
                    rz_csrf.begin()
                    rz_csrf.read()
                    self.assertEqual(rz_csrf.status, 403)
            finally:
                zt_srv.shutdown()
                zt_srv.server_close()

            # 4. PcBackupCompanionServer: non-ASCII companion token returns 403 cleanly
            comp_srv = PcBackupCompanionServer(
                ("127.0.0.1", 0),
                companion_token="companion-secret-token-2026",
                allowed_origins={"http://127.0.0.1:18119"},
            )
            threading.Thread(target=comp_srv.serve_forever, daemon=True).start()
            try:
                cport = comp_srv.server_address[1]
                with socket.create_connection(("127.0.0.1", cport), timeout=5) as sc:
                    sc.sendall(
                        (
                            f"POST /api/select-folder HTTP/1.1\r\n"
                            f"Host: 127.0.0.1:{cport}\r\n"
                            f"Origin: http://127.0.0.1:18119\r\n"
                            f"X-PCBackup-Companion-Token: caf\xe9\r\n"
                            f"Content-Length: 2\r\n\r\n{{}}"
                        ).encode("latin-1")
                    )
                    rc = http.client.HTTPResponse(sc)
                    rc.begin()
                    comp_err = json.loads(rc.read().decode("utf-8"))
                    self.assertEqual(rc.status, 403)
                    self.assertEqual(comp_err["errorCode"], "INVALID_COMPANION_TOKEN")
            finally:
                comp_srv.shutdown()
                comp_srv.server_close()

    def test_is_trusted_proxy_enforces_cgi_proxy_token_when_proxy_token_is_none(self) -> None:
        from email.message import Message
        from hub.signing import ensure_signing_key, sign_detached

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cat_dir = root / "catalog"
            cat_dir.mkdir(parents=True)
            key_path = root / "signing.pem"
            pub_key = cat_dir / "repository-public.pem"
            ensure_signing_key(key_path, pub_key, create=True)
            cat_doc = {"schemaVersion": 1, "name": "test", "generatedAt": 1762420000, "packages": []}
            (cat_dir / "catalog.json").write_text(json.dumps(cat_doc), encoding="utf-8")
            sign_detached(cat_dir / "catalog.json", key_path, cat_dir / "catalog.json.sig")
            inst = HubInstaller(
                catalog_dir=cat_dir,
                public_key=pub_key,
                user_id="u10001",
                root=root / "nas",
                execute_system=False,
            )
            hub_srv = hub_server_mod.HubWebServer(
                ("127.0.0.1", 0),
                installer=inst,
                admin_secret="unit-test-secret-token-long-2026",
                dev=False,
                trusted_proxy=True,
                proxy_token=None,
                cgi_proxy_token="unix-cgi-secret-token-2026",
            )
            zt_ui = root / "zt-ui"
            zt_ui.mkdir()
            (zt_ui / "index.html").write_text("__CSRF_TOKEN__ __SESSION_TOKEN__", encoding="utf-8")
            zt_srv = ZeroTrustPluginHTTPServer(
                ("127.0.0.1", 0),
                ZeroTrustPluginRequestHandler,
                plugin_id="ztprobe",
                ui_key="ztprobe",
                cookie_name="ztprobe_session",
                session_header_name="X-Ztprobe-Session",
                user_id="u10001",
                state_dir=root / "zt-state",
                ui_dir=zt_ui,
                dev=False,
                trusted_proxy=True,
                proxy_token=None,
                cgi_proxy_token="zt-unix-cgi-secret-token-2026",
            )
            try:
                for cls, srv_obj, valid_cgi in (
                    (hub_server_mod.HubRequestHandler, hub_srv, "unix-cgi-secret-token-2026"),
                    (ZeroTrustPluginRequestHandler, zt_srv, "zt-unix-cgi-secret-token-2026"),
                ):
                    for hdrs, expected_ok in (
                        ({"X-Xiaomi-Authenticated-User": "u10001"}, False),
                        ({"X-Xiaomi-Authenticated-User": "u10001", "X-Xiaomi-Proxy-Token": "wrong"}, False),
                        ({"X-Xiaomi-Authenticated-User": "u10001", "X-Xiaomi-Proxy-Token": valid_cgi}, True),
                        ({}, True),
                    ):
                        h = cls.__new__(cls)
                        h.server = srv_obj
                        msg = Message()
                        for k, v in hdrs.items():
                            msg[k] = v
                        h.headers = msg
                        self.assertEqual(h._is_trusted_proxy(), expected_ok, msg=(cls.__name__, hdrs))
            finally:
                hub_srv.server_close()
                zt_srv.server_close()


    def test_gemini_r2_catalog_icons_traversal_blocked(self) -> None:
        import urllib.error
        import urllib.request
        from hub import server as hub_server_mod

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cat_dir = root / "catalog"
            icons_dir = cat_dir / "icons"
            icons_dir.mkdir(parents=True)
            (cat_dir / "catalog.json").write_text('{"secret":"catalog"}\n', encoding="utf-8")
            (cat_dir / "repository-public.pem").write_text("PUBLIC-KEY\n", encoding="utf-8")
            (icons_dir / "demo.svg").write_text("<svg/>", encoding="utf-8")
            pub_key = cat_dir / "repository-public.pem"

            installer = HubInstaller(
                catalog_dir=cat_dir,
                public_key=pub_key,
                user_id="u10001",
                root=root / "nas-root",
                execute_system=False,
            )
            srv = hub_server_mod.HubWebServer(
                ("127.0.0.1", 0),
                installer=installer,
                admin_secret="test-secret-0123456789",
                dev=False,
                trusted_proxy=False,
                state_dir=root / "hub-state",
            )
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                # Valid icon under /catalog/icons/ succeeds
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/catalog/icons/demo.svg", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.read(), b"<svg/>")

                # Encoded path traversal escaping catalog/icons/ into catalog_dir MUST return 404
                for bad_path in (
                    "/catalog/icons/..%2Fcatalog.json",
                    "/catalog/icons/..%2Frepository-public.pem",
                    "/catalog/icons/%2e%2e%2fcatalog.json",
                ):
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(f"http://127.0.0.1:{port}{bad_path}", timeout=5)
                    self.assertEqual(ctx.exception.code, 404, msg=bad_path)
                    ctx.exception.close()
            finally:
                srv.shutdown()
                srv.server_close()
                t.join(timeout=2)


    def test_validate_rel_posix_path_and_extract_verified_bundle_block_zip_slip_and_forged_size(self) -> None:
        import struct
        import zipfile
        from hub.signing import SignatureError, extract_verified_bundle, validate_rel_posix_path

        # 1. Backslash traversal, Windows drive letters, NUL/control chars must all fail
        for bad_member in (
            "..\\..\\evil.txt",
            "sub\\..\\..\\evil.txt",
            "C:evil.txt",
            "C:/evil.txt",
            "dir/file\x00.txt",
            "dir/file\n.txt",
            "/etc/passwd",
            "../escape.txt",
            "",
        ):
            with self.assertRaises(SignatureError, msg=f"Expected rejection for {bad_member!r}"):
                validate_rel_posix_path(bad_member)

        # Valid POSIX relative path succeeds
        self.assertEqual(validate_rel_posix_path("runtime/server.py").as_posix(), "runtime/server.py")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 2. Forged ZIP header file_size (zip bomb): actual decompressed stream exceeds limit
            bomb_zip = root / "forged.zip"
            payload = b"A" * 16384
            with zipfile.ZipFile(bomb_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
                zf.writestr("runtime/data.bin", payload)
            raw_zip = bytearray(bomb_zip.read_bytes())
            # Tamper local header and central directory uncompressed size (16384 -> 10) while keeping compressed stream & CRC intact
            orig_le = struct.pack("<I", len(payload))
            forged_le = struct.pack("<I", 10)
            self.assertEqual(raw_zip.count(orig_le), 2)
            raw_zip = bytearray(bytes(raw_zip).replace(orig_le, forged_le))
            bomb_zip.write_bytes(raw_zip)

            stage_bomb = root / "stage-bomb"
            with self.assertRaises(SignatureError):
                extract_verified_bundle(bomb_zip, stage_bomb, max_expanded_bytes=4096)
            self.assertFalse((stage_bomb / "runtime" / "data.bin").exists())

            stage_mismatch = root / "stage-mismatch"
            with self.assertRaises(SignatureError):
                extract_verified_bundle(bomb_zip, stage_mismatch, max_expanded_bytes=32768)
            self.assertFalse((stage_mismatch / "runtime" / "data.bin").exists())

            # 3. Normal extraction preserves file content and executable permissions
            ok_zip = root / "ok.zip"
            with zipfile.ZipFile(ok_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zi = zipfile.ZipInfo("runtime/run.sh")
                zi.external_attr = (0o100755 & 0xFFFF) << 16
                zf.writestr(zi, b"#!/bin/sh\necho ok\n")
                zf.writestr("manifest.json", b'{"id":"demo"}\n')
            stage_ok = root / "stage-ok"
            extract_verified_bundle(ok_zip, stage_ok, max_expanded_bytes=4096)
            self.assertEqual((stage_ok / "manifest.json").read_bytes(), b'{"id":"demo"}\n')
            if os.name != "nt":
                self.assertEqual(os.stat(stage_ok / "runtime" / "run.sh").st_mode & 0o777, 0o755)

    def test_app_proxy_allows_native_app_host_origin_while_lan_channels_stay_strict(self) -> None:
        from hub.installer import HubInstaller
        from hub.security import ZeroTrustPluginHTTPServer, ZeroTrustPluginRequestHandler
        from hub.server import HubWebServer
        from scripts.build_catalog import build_catalog
        from tests.test_motrix_adapter import _create_fake_minas_checkout

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            zt_ui = root / "zt-ui"
            zt_ui.mkdir()
            (zt_ui / "index.html").write_text("__CSRF_TOKEN__ __SESSION_TOKEN__", encoding="utf-8")

            class _OriginProbeHandler(ZeroTrustPluginRequestHandler):
                def handle_api_post(self, base_prefix: str, sub_path: str) -> None:
                    if sub_path == "/api/ok":
                        if not self._require_auth(mutate=True):
                            return
                        self._drain_small_request_body()
                        self._send_json(200, {"ok": True})
                        return
                    super().handle_api_post(base_prefix, sub_path)

            zt_srv = ZeroTrustPluginHTTPServer(
                ("127.0.0.1", 0),
                _OriginProbeHandler,
                plugin_id="probe",
                ui_key="probe",
                cookie_name="probe_session",
                session_header_name="X-Probe-Session",
                user_id="u10001",
                state_dir=root / "zt-state",
                ui_dir=zt_ui,
                dev=False,
                trusted_proxy=True,
                cgi_proxy_token="zt-origin-cgi-token-2026",
                admin_users={"u10001"},
            )
            threading.Thread(target=zt_srv.serve_forever, daemon=True).start()
            try:
                zport = zt_srv.server_address[1]
                app_hdrs = {
                    "X-Xiaomi-Authenticated-User": "u10001",
                    "X-Xiaomi-Proxy-Token": "zt-origin-cgi-token-2026",
                }
                with urllib.request.urlopen(
                    urllib.request.Request(f"http://127.0.0.1:{zport}/plugin/10001/probe/index.html", headers=app_hdrs),
                    timeout=5,
                ) as r_idx:
                    app_csrf, app_sess = r_idx.read().decode("utf-8").split(" ", 1)

                conn = http.client.HTTPConnection("127.0.0.1", zport, timeout=5)
                try:
                    for origin_val in ("file://", "null"):
                        conn.request(
                            "POST",
                            "/plugin/10001/probe/api/ok",
                            body=b"{}",
                            headers={
                                **app_hdrs,
                                "Host": f"127.0.0.1:{zport}",
                                "Origin": origin_val,
                                "Sec-Fetch-Site": "cross-site",
                                "Content-Type": "application/json",
                                "X-Probe-Session": app_sess,
                                "X-CSRF-Token": app_csrf,
                            },
                        )
                        r_ok = conn.getresponse()
                        r_ok.read()
                        self.assertEqual(r_ok.status, 200)

                        conn.request(
                            "POST",
                            "/plugin/10001/probe/api/ok",
                            body=b"{}",
                            headers={
                                **app_hdrs,
                                "Host": f"127.0.0.1:{zport}",
                                "Origin": origin_val,
                                "Sec-Fetch-Site": "cross-site",
                                "Content-Type": "application/json",
                                "X-Probe-Session": app_sess,
                                "X-CSRF-Token": "bad-csrf",
                            },
                        )
                        r_bad_csrf = conn.getresponse()
                        r_bad_csrf.read()
                        self.assertEqual(r_bad_csrf.status, 403)

                    conn.request(
                        "POST",
                        "/plugin/10001/probe/api/ok",
                        body=b"{}",
                        headers={
                            **app_hdrs,
                            "Host": f"127.0.0.1:{zport}",
                            "Origin": "https://evil.example",
                            "Sec-Fetch-Site": "cross-site",
                            "Content-Type": "application/json",
                            "X-Probe-Session": app_sess,
                            "X-CSRF-Token": app_csrf,
                        },
                    )
                    r_evil = conn.getresponse()
                    self.assertEqual(r_evil.status, 403)
                    self.assertEqual(json.loads(r_evil.read().decode("utf-8"))["errorCode"], "CROSS_ORIGIN_DENIED")

                    lan_hdrs = {
                        "X-Xiaomi-Authenticated-User": "u10001",
                        "X-Xiaomi-LAN-Proxy-Token": "zt-origin-cgi-token-2026",
                    }
                    conn.request("GET", "/plugin/10001/probe/index.html", headers=lan_hdrs)
                    r_lidx = conn.getresponse()
                    lan_csrf, lan_sess = r_lidx.read().decode("utf-8").split(" ", 1)
                    for bad_origin, bad_sec in (("file://", "cross-site"), ("null", ""), (f"http://127.0.0.1:{zport}", "cross-site")):
                        conn.request(
                            "POST",
                            "/plugin/10001/probe/api/ok",
                            body=b"{}",
                            headers={
                                **lan_hdrs,
                                "Host": f"127.0.0.1:{zport}",
                                "Origin": bad_origin,
                                **({"Sec-Fetch-Site": bad_sec} if bad_sec else {}),
                                "Content-Type": "application/json",
                                "X-Probe-Session": lan_sess,
                                "X-CSRF-Token": lan_csrf,
                            },
                        )
                        r_lbad = conn.getresponse()
                        self.assertEqual(r_lbad.status, 403)
                        self.assertEqual(json.loads(r_lbad.read().decode("utf-8"))["errorCode"], "CROSS_ORIGIN_DENIED")
                finally:
                    conn.close()
            finally:
                zt_srv.shutdown()
                zt_srv.server_close()

            # Verify HubRequestHandler: app_proxy allows file:// + cross-site while lan_direct rejects file:// / null
            minas = _create_fake_minas_checkout(root)
            cat_dir = root / "hub-cat-origin"
            build_catalog(
                minas_dir=minas,
                output_dir=cat_dir,
                signing_key=root / "keys" / "hub-orig.pem",
                create_key=True,
                allow_unverified_source=True,
                plugin_ids=["devicemanager"],
            )
            nas_root = root / "hub-nas-origin"
            (nas_root / "data" / "plugin").mkdir(parents=True, exist_ok=True)
            hub_inst = HubInstaller(
                catalog_dir=cat_dir,
                public_key=cat_dir / "repository-public.pem",
                user_id="u10001",
                root=nas_root,
                execute_system=False,
            )
            secret = "unit-test-secret-token-with-sufficient-length"
            app_hub = HubWebServer(
                ("127.0.0.1", 0),
                installer=hub_inst,
                admin_secret=secret,
                dev=False,
                trusted_proxy=True,
                cgi_proxy_token="hub-orig-cgi-secret-2026",
                admin_users={"u10001"},
            )
            lan_hub = HubWebServer(
                ("127.0.0.1", 0),
                installer=hub_inst,
                admin_secret=secret,
                dev=False,
                trusted_proxy=False,
            )
            threading.Thread(target=app_hub.serve_forever, daemon=True).start()
            threading.Thread(target=lan_hub.serve_forever, daemon=True).start()
            try:
                ahport = app_hub.server_address[1]
                lhport = lan_hub.server_address[1]
                conn_a = http.client.HTTPConnection("127.0.0.1", ahport, timeout=5)
                conn_l = http.client.HTTPConnection("127.0.0.1", lhport, timeout=5)
                try:
                    hub_proxy_hdrs = {
                        "X-Xiaomi-Authenticated-User": "u10001",
                        "X-Xiaomi-Proxy-Token": "hub-orig-cgi-secret-2026",
                    }
                    conn_a.request("GET", "/plugin/10001/pluginhub/index.html", headers=hub_proxy_hdrs)
                    r_ah = conn_a.getresponse()
                    ah_html = r_ah.read().decode("utf-8")
                    ah_csrf = ah_html.split('name="csrf-token" content="')[1].split('"')[0]
                    ah_sess = ah_html.split('name="session-token" content="')[1].split('"')[0]
                    conn_a.request(
                        "POST",
                        "/plugin/10001/pluginhub/api/auth/logout",
                        body=b"{}",
                        headers={
                            **hub_proxy_hdrs,
                            "Host": f"127.0.0.1:{ahport}",
                            "Origin": "file://",
                            "Sec-Fetch-Site": "cross-site",
                            "Content-Type": "application/json",
                            "X-Hub-Session": ah_sess,
                            "X-CSRF-Token": ah_csrf,
                        },
                    )
                    r_aok = conn_a.getresponse()
                    r_aok.read()
                    self.assertEqual(r_aok.status, 200)

                    for bad_org in ("file://", "null"):
                        conn_l.request(
                            "POST",
                            "/api/auth/login",
                            body=json.dumps({"userId": "u10001", "token": secret}).encode("utf-8"),
                            headers={
                                "Host": f"127.0.0.1:{lhport}",
                                "Origin": bad_org,
                                "Sec-Fetch-Site": "cross-site",
                                "Content-Type": "application/json",
                            },
                        )
                        r_lforb = conn_l.getresponse()
                        self.assertEqual(r_lforb.status, 403)
                        self.assertEqual(json.loads(r_lforb.read().decode("utf-8"))["errorCode"], "CROSS_ORIGIN_DENIED")
                finally:
                    conn_a.close()
                    conn_l.close()
            finally:
                app_hub.shutdown()
                app_hub.server_close()
                lan_hub.shutdown()
                lan_hub.server_close()


if __name__ == "__main__":
    unittest.main()

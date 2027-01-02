"""Tests for smart idle auto-update engine, release/catalog policy flags, and plugin /healthz contract."""

from __future__ import annotations

from contextlib import closing
import hashlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from hub import auto_updater as auto_mod
from hub import diagnostics as diag_mod
from hub import distribution as dist_mod
from hub import stable_release, updater
from hub.auto_updater import AutoUpdater, HostLoadSampler, IdleProfile, probe_plugin_healthz
from hub.deploy import deploy_install
from hub.installer import HubError, HubInstaller
from hub.manifest import load_verified_catalog, validate_manifest
from hub.notification_reporter import HubNotificationReporter
from hub.operations import HubOperationCoordinator
from hub.security import ZeroTrustPluginHTTPServer, ZeroTrustPluginRequestHandler
from hub.server import HubRequestHandler, HubWebServer
from hub.services.cloudsync_service import CloudSyncBackend
from adapters.dockerctl.runtime.xmhub_dockerctl import DockerCtlBackend
from hub.services.download_service import DownloadBackend
from adapters.nvr.runtime.xmhub_nvr import NvrHTTPServer
from adapters.pcbackup.runtime.xmhub_pcbackup import PcBackupBackend, PcBackupHTTPServer
from adapters.webdav.runtime.xmhub_webdav import WebdavBackend
from hub.signing import ensure_signing_key, pack_deterministic_zip, sha256_digest, sign_detached
from hub.version import HUB_VERSION, parse_version
from plugin_sdk import runtime as sdk_runtime
from scripts import prepare_catalog_branch, publish_signed_release
from scripts.build_bootstrap import BOOTSTRAP_PATHS, build_archive
from tests._helpers import (
    FakeClock,
    REPO_ROOT,
    UnixHTTPHandler,
    build_sample_catalog,
    json_request,
    start_test_server,
)


from tests.helpers.auto_updater_fixtures import (
    _build_plugin_release,
    _load_dm_module,
    _sample_icon_bytes,
    _write_signed_repo_catalog,
)


class AutoUpdaterSchedulingTests(unittest.TestCase):
    def _make_harness(
        self,
        work: Path,
        *,
        initial_plugins: list[str] = (),
        clock: FakeClock | None = None,
        online_catalog: bool = False,
        health_prober=None,
    ):
        clk = clock or FakeClock(boottime=1000.0, walltime=1770026400.0)  # compute local time in setup
        priv, pub = work / "keys/sign.pem", work / "keys/pub.pem"
        ensure_signing_key(priv, pub, create=True)
        specs = {
            "alpha": (12101, 19101),
            "beta": (12102, 19102),
            "gamma": (12103, 19103),
            "delta": (12104, 19104),
        }
        icons: dict[str, bytes] = {}
        packages: list[dict] = []
        for pid in initial_plugins:
            num_id, port = specs[pid]
            _m, entry, icon = _build_plugin_release(
                work, priv, plugin_id=pid, name=pid.title(), version="1.0.0", numeric_id=num_id, port=port
            )
            packages.append(entry)
            icons[pid] = icon
        if not packages:
            _m, entry, icon = _build_plugin_release(
                work, priv, plugin_id="alpha", name="Alpha", version="1.0.0", numeric_id=12101, port=19101
            )
            packages.append(entry)
            icons["alpha"] = icon

        cat_dir = work / "catalog"
        _write_signed_repo_catalog(cat_dir, priv, pub, packages, icons, bundles_dir=work / "built-bundles")
        root = work / "nas"
        root.mkdir(parents=True, exist_ok=True)
        inst = HubInstaller(cat_dir, pub, "u10001", root=root, execute_system=False)
        for pid in initial_plugins:
            inst.install(pid)

        hub_updater = Mock()
        hub_updater.status.return_value = {"currentVersion": HUB_VERSION, "status": "idle"}
        hub_updater.inspect_release.return_value = None
        dist = dist_mod.PluginDistribution(inst, server=False)
        ops = HubOperationCoordinator()
        prober = health_prober or (
            lambda pid: {"reachable": False, "deferUpdate": False, "deferReason": "", "lastUserActivityAt": None}
        )
        au = AutoUpdater(
            installer=inst,
            hub_updater=hub_updater,
            distribution=dist,
            operation_coordinator=ops,
            online_catalog=online_catalog,
            wall_clock=clk.wall,
            monotonic_clock=clk,
            local_time_fn=time.gmtime,
            rand_uniform=lambda a, _b: float(a),
            load_sampler=Mock(
                sample=Mock(return_value={"cpuPct": 5.0, "diskKBps": 10.0, "netKBps": 10.0}),
                proc_available=Mock(return_value=True),
            ),
            plugin_health_prober=prober,
            deploy_lock_factory=lambda _r: closing(open(os.devnull, "rb")),
        )
        return clk, priv, pub, cat_dir, inst, hub_updater, dist, au

    def test_window_wait_no_network_polling_and_48h_starvation_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            # 2026-02-01 10:00:00 UTC -> outside default 02:00-05:00 window.
            t_10am = 1769940000.0
            clk = FakeClock(boottime=100.0, walltime=t_10am)
            clk, priv, pub, cat_dir, inst, hub_updater, dist, au = self._make_harness(
                work, initial_plugins=["alpha"], clock=clk, online_catalog=True
            )
            # Disabled by default.
            self.assertFalse(au.get_config()["autoUpdateHub"])
            au.run_once()
            hub_updater.inspect_release.assert_not_called()

            # Enable Hub auto-update; initial check delay uses rand_uniform lower bound (60s).
            au.update_config({"autoUpdateHub": True})
            major, minor, patch_ver = parse_version(HUB_VERSION)
            target_ver = f"{major}.{minor}.{patch_ver + 1}"
            hub_updater.inspect_release.return_value = {
                "version": target_ver,
                "digest": "d" * 64,
                "hasUpdate": True,
                "autoUpdateAllowed": True,
                "suppressed": False,
            }

            clk.advance(60.0)
            au.run_once()
            self.assertEqual(hub_updater.inspect_release.call_count, 1)
            hub_updater.install_from_auto.assert_not_called()
            self.assertEqual(au.status()["history"][0]["status"], "deferred")

            # Subsequent 60s ticks outside quiet window MUST NOT re-call inspect_release().
            for _ in range(5):
                clk.advance(60.0)
                au.run_once()
            self.assertEqual(hub_updater.inspect_release.call_count, 1)
            hub_updater.install_from_auto.assert_not_called()

            # Advance 49 hours while still at 11:00 UTC (outside quiet window), user inactive -> 48h starvation fallback triggers!
            clk.advance(49 * 3600.0)
            au.run_once()
            # First idle tick outside/starved arms execution jitter (60s).
            hub_updater.install_from_auto.assert_not_called()
            clk.advance(60.0)
            au.run_once()
            hub_updater.install_from_auto.assert_called_once_with(target_ver, "d" * 64)

    def test_hub_first_ordering_and_startup_reconciliation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            # 2026-02-01 02:30:00 UTC -> inside quiet window (02:00-05:00).
            clk = FakeClock(boottime=100.0, walltime=1769913000.0)
            clk, priv, pub, cat_dir, inst, hub_updater, dist, au = self._make_harness(
                work, initial_plugins=["alpha"], clock=clk, online_catalog=False
            )
            au.update_config({"autoUpdateHub": True, "autoUpdatePlugins": True})
            major, minor, patch_ver = parse_version(HUB_VERSION)
            target_ver = f"{major}.{minor}.{patch_ver + 1}"
            hub_updater.inspect_release.return_value = {
                "version": target_ver,
                "digest": "e" * 64,
                "hasUpdate": True,
                "autoUpdateAllowed": True,
                "suppressed": False,
            }
            # Also publish newer alpha 1.1.0 locally.
            _m_a2, entry_a2, icon_a = _build_plugin_release(
                work, priv, plugin_id="alpha", name="Alpha", version="1.1.0", numeric_id=12101, port=19101
            )
            _write_signed_repo_catalog(cat_dir, priv, pub, [entry_a2], {"alpha": icon_a}, bundles_dir=work / "built-bundles")

            clk.advance(60.0)
            au.run_once()  # discovers Hub update and sets jitter (60s)
            clk.advance(60.0)
            au.run_once()  # executes Hub update and stops before plugin updates!
            hub_updater.install_from_auto.assert_called_once()
            self.assertEqual(inst.installed()["alpha"], "1.0.0")

            # Startup reconciliation: if HUB_VERSION >= target_ver -> records succeeded.
            with patch.object(auto_mod, "HUB_VERSION", target_ver):
                au_ok = AutoUpdater(
                    installer=inst,
                    hub_updater=hub_updater,
                    distribution=dist,
                    operation_coordinator=HubOperationCoordinator(),
                    online_catalog=False,
                    wall_clock=clk.wall,
                    monotonic_clock=clk,
                    local_time_fn=time.gmtime,
                )
            self.assertEqual(au_ok.status()["history"][0]["status"], "succeeded")

            # Startup reconciliation failure case: re-seed pendingAutoHub when HUB_VERSION stayed old -> records failed.
            with au._lock:
                au._state["pendingAutoHub"] = {"fromVersion": HUB_VERSION, "toVersion": target_ver, "startedAt": 100}
                au._persist_state_locked()
            hub_updater.status.return_value = {"currentVersion": HUB_VERSION, "status": "failed", "message": "下载超时"}
            au_fail = AutoUpdater(
                installer=inst,
                hub_updater=hub_updater,
                distribution=dist,
                operation_coordinator=HubOperationCoordinator(),
                online_catalog=False,
                wall_clock=clk.wall,
                monotonic_clock=clk,
                local_time_fn=time.gmtime,
            )
            self.assertEqual(au_fail.status()["history"][0]["status"], "failed")
            self.assertIn("下载超时", au_fail.status()["history"][0]["reason"])

    def test_plugin_serial_deferral_compat_skip_and_backoff_pause(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            clk = FakeClock(boottime=100.0, walltime=1769913000.0)  # 02:30 UTC
            probe_map = {
                "alpha": {"reachable": True, "deferUpdate": True, "deferReason": "正在同步", "lastUserActivityAt": None},
                "beta": {"reachable": True, "deferUpdate": False, "deferReason": "", "lastUserActivityAt": None},
            }
            clk, priv, pub, cat_dir, inst, hub_updater, dist, au = self._make_harness(
                work,
                initial_plugins=["alpha", "beta"],
                clock=clk,
                online_catalog=False,
                health_prober=lambda pid: dict(probe_map.get(pid, {})),
            )

            _m_a2, entry_a2, icon_a = _build_plugin_release(
                work, priv, plugin_id="alpha", name="Alpha", version="1.1.0", numeric_id=12101, port=19101
            )
            _m_b2, entry_b2, icon_b = _build_plugin_release(
                work, priv, plugin_id="beta", name="Beta", version="1.1.0", numeric_id=12102, port=19102
            )
            _write_signed_repo_catalog(
                cat_dir,
                priv,
                pub,
                [entry_a2, entry_b2],
                {"alpha": icon_a, "beta": icon_b},
                bundles_dir=work / "built-bundles",
            )

            # alpha is deferred by /healthz while beta still updates in the same pass.
            au.update_config({"autoUpdatePlugins": True})
            clk.advance(60.0)
            au.run_once()  # sets jitter 60s
            clk.advance(60.0)
            au.run_once()
            self.assertEqual(inst.installed()["beta"], "1.1.0")
            self.assertEqual(inst.installed()["alpha"], "1.0.0")

            # Wait 5-min PLUGIN_DEFER_RETRY_SEC and turn alpha idle -> alpha updates cleanly.
            probe_map["alpha"]["deferUpdate"] = False
            probe_map["alpha"]["deferReason"] = ""
            clk.advance(auto_mod.PLUGIN_DEFER_RETRY_SEC)
            au.run_once()
            self.assertEqual(inst.installed()["alpha"], "1.1.0")

            # Test dataVersion incompatibility skip without auto-cleaning, and 3-failure pause + clear_pause.
            _m_a3, entry_a3, _ = _build_plugin_release(
                work, priv, plugin_id="alpha", name="Alpha", version="2.0.0", numeric_id=12101, port=19101,
                data_version=2, min_data_version=2,
            )
            _m_b3, entry_b3, _ = _build_plugin_release(
                work, priv, plugin_id="beta", name="Beta", version="1.2.0", numeric_id=12102, port=19102
            )
            _write_signed_repo_catalog(
                cat_dir,
                priv,
                pub,
                [entry_a3, entry_b3],
                {"alpha": icon_a, "beta": icon_b},
                bundles_dir=work / "built-bundles",
            )
            with patch.object(inst, "install", side_effect=HubError("临时网络错误", code="PLUGIN_DOWNLOAD_FAILED", status_code=502)):
                # Attempt 1 at ~02:36 UTC, Attempt 2 after 1h backoff (~03:37 UTC), Attempt 3 next night at ~02:37 UTC.
                for wait_sec in (0.0, 3600.0, 23 * 3600.0):
                    clk.advance(wait_sec)
                    if wait_sec == 0.0:
                        with au._lock:
                            au._state["nextCheckAt"] = int(clk.wall())
                    au.run_once()
                    clk.advance(60.0)
                    au.run_once()

            self.assertEqual(inst.installed()["alpha"], "1.1.0")  # never auto-cleaned
            paused = au.status()["pausedTargets"]
            self.assertEqual(len(paused), 1)
            self.assertEqual(paused[0]["targetKey"], "plugin:beta")
            self.assertEqual(paused[0]["version"], "1.2.0")

            au.clear_pause("plugin:beta")
            self.assertEqual(au.status()["pausedTargets"], [])

    def test_online_catalog_third_party_opt_in_and_policy_filters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            clk = FakeClock(boottime=100.0, walltime=1769913000.0)  # 02:30 UTC
            clk, priv, pub, _cat, inst, _hu, dist, au = self._make_harness(
                work,
                initial_plugins=["alpha", "beta", "gamma", "delta"],
                clock=clk,
                online_catalog=True,
            )
            official_fp = inst._key_fingerprint(pub)
            third_priv, third_pub = work / "keys/tp.pem", work / "keys/tp.pub"
            tp_fp = ensure_signing_key(third_priv, third_pub, create=True)

            # Bind gamma to trusted third-party source 'thirdparty-1'.
            gamma_state_file = inst.state_dir / "gamma.json"
            gamma_state = json.loads(gamma_state_file.read_text(encoding="utf-8"))
            gamma_state["sourceId"] = "thirdparty-1"
            gamma_state["sourceName"] = "第三方源"
            gamma_state["signerFingerprint"] = tp_fp
            gamma_state_file.write_text(json.dumps(gamma_state), encoding="utf-8")

            _m_a, pkg_a, _ = _build_plugin_release(
                work, priv, plugin_id="alpha", name="Alpha", version="1.1.0", numeric_id=12101, port=19101, auto_update=False
            )
            _m_b, pkg_b, _ = _build_plugin_release(
                work, priv, plugin_id="beta", name="Beta", version="1.1.0", numeric_id=12102, port=19102, suppress_update=True
            )
            _m_g, pkg_g, _ = _build_plugin_release(
                work, third_priv, plugin_id="gamma", name="Gamma", version="1.1.0", numeric_id=12103, port=19103
            )
            _m_d, pkg_d, _ = _build_plugin_release(
                work, priv, plugin_id="delta", name="Delta", version="1.1.0", numeric_id=12104, port=19104, min_hub_version="99.0.0"
            )
            catalog_packages = [
                {**pkg_a, "sourceId": "official", "sourceName": "内置第一方源", "sourceFingerprint": official_fp},
                {**pkg_b, "sourceId": "official", "sourceName": "内置第一方源", "sourceFingerprint": official_fp},
                {**pkg_g, "sourceId": "thirdparty-1", "sourceName": "第三方源", "sourceFingerprint": tp_fp},
                {**pkg_d, "sourceId": "official", "sourceName": "内置第一方源", "sourceFingerprint": official_fp},
            ]

            au.update_config({"autoUpdatePlugins": True, "includeThirdPartySources": False})
            with patch.object(dist, "catalog", return_value=({"packages": catalog_packages}, None)), \
                    patch.object(dist, "install_online", return_value={"ok": True, "version": "1.1.0"}) as mock_install:
                clk.advance(60.0)
                au.run_once()
                # All official candidates were skipped (autoUpdate=False, suppressUpdate=True, minHubVersion=99.0.0);
                # gamma was excluded because includeThirdPartySources=False.
                mock_install.assert_not_called()
                hist = au.status()["history"]
                skipped_ids = {h["targetId"]: h["status"] for h in hist}
                self.assertEqual(skipped_ids.get("alpha"), "skipped")
                self.assertEqual(skipped_ids.get("delta"), "skipped")
                self.assertNotIn("beta", skipped_ids)
                self.assertNotIn("gamma", skipped_ids)

                # Now opt in to third-party sources -> gamma becomes eligible and updates!
                with au._lock:
                    au._state["nextCheckAt"] = int(clk.wall())
                au.update_config({"includeThirdPartySources": True})
                au.run_once()  # discovers gamma, arms 60s jitter
                clk.advance(60.0)
                au.run_once()
                mock_install.assert_called_once()
                self.assertEqual(mock_install.call_args.args[0], "gamma")
                self.assertEqual(mock_install.call_args.kwargs["source_id"], "thirdparty-1")

    def test_profile_learns_user_activity_from_plugin_healthz(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            clk = FakeClock(boottime=100.0, walltime=1769940000.0)  # 10:00 UTC
            probe_fn = Mock(
                side_effect=lambda pid: {
                    "reachable": True,
                    "deferUpdate": False,
                    "deferReason": "",
                    "lastUserActivityAt": clk.wall(),
                }
            )
            clk, _priv, _pub, _cat, _inst, _hu, _dist, au = self._make_harness(
                work, initial_plugins=["alpha"], clock=clk, health_prober=probe_fn
            )
            au.run_once()
            self.assertGreater(au._state["hourlyBuckets"][10]["activityScore"], 0.9)
            probe_fn.assert_called_once_with("alpha")


class HubAutoUpdateHTTPAndDiagnosticsTests(unittest.TestCase):
    def test_http_api_auth_csrf_validation_persistence_and_diagnostics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            root = work / "nas"
            root.mkdir()
            cat_dir, pub_key, _fp = build_sample_catalog(work / "repo", plugin_id="dockerctl", version="1.0.0")
            deploy_install(
                user_id="u10001",
                catalog_dir=cat_dir,
                trusted_public_key=pub_key,
                root=root,
                initial_password_reader=lambda: "http-auto-update-pass",
            )
            hub_base = root / "data/plugin/plugin-hub"
            installer = HubInstaller(
                hub_base / "catalog",
                hub_base / "trusted-repository-public.pem",
                "u10001",
                root=root,
                execute_system=False,
            )

            with HubWebServer(("127.0.0.1", 0), installer=installer, trusted_proxy=False) as srv:
                start_test_server(srv)
                try:
                    base = f"http://127.0.0.1:{srv.server_port}"
                    _, auth, _ = json_request(
                        urllib.request.urlopen,
                        base + "/api/auth/login",
                        {"userId": "u10001", "password": "http-auto-update-pass"},
                    )
                    sess_hdrs = {"X-Hub-Session": auth["sessionToken"]}
                    mut_hdrs = {**sess_hdrs, "X-CSRF-Token": auth["csrfToken"]}

                    # Retired GET /api/hub-update/auto returns 404; POST still requires auth
                    st_get_retired, _, _ = json_request(
                        urllib.request.urlopen,
                        base + "/api/hub-update/auto",
                        headers=sess_hdrs,
                    )
                    self.assertEqual(st_get_retired, 404)
                    st401, _, _ = json_request(
                        urllib.request.urlopen,
                        base + "/api/hub-update/auto",
                        {"autoUpdateHub": True},
                    )
                    self.assertEqual(st401, 401)

                    # Default state via GET /api/updates
                    st_get, doc_get, _ = json_request(urllib.request.urlopen, base + "/api/updates", headers=sess_hdrs)
                    self.assertEqual((st_get, doc_get["ok"]), (200, True))
                    self.assertFalse(doc_get["auto"]["config"]["autoUpdateHub"])

                    # POST requires CSRF
                    st403, _, _ = json_request(
                        urllib.request.urlopen,
                        base + "/api/hub-update/auto",
                        {"autoUpdateHub": True},
                        headers=sess_hdrs,
                    )
                    self.assertEqual(st403, 403)

                    # Strict validation rejects unknown keys & non-bool
                    for bad_body in ({"unknown": True}, {"autoUpdateHub": "yes"}, {}):
                        st400, _, _ = json_request(
                            urllib.request.urlopen,
                            base + "/api/hub-update/auto",
                            bad_body,
                            headers=mut_hdrs,
                        )
                        self.assertEqual(st400, 400)

                    # Valid update persists
                    st_ok, doc_ok, _ = json_request(
                        urllib.request.urlopen,
                        base + "/api/hub-update/auto",
                        {"autoUpdateHub": True, "autoUpdatePlugins": True, "includeThirdPartySources": True},
                        headers=mut_hdrs,
                    )
                    self.assertEqual(st_ok, 200)
                    self.assertEqual(
                        doc_ok["config"],
                        {"autoUpdateHub": True, "autoUpdatePlugins": True, "includeThirdPartySources": True},
                    )

                    # Manual check clears Hub pause state
                    assert srv.auto_updater is not None
                    with srv.auto_updater._lock:
                        srv.auto_updater._state["failures"]["hub"] = {
                            "version": "9.9.9",
                            "paused": True,
                            "reason": "test",
                        }
                    with patch.object(srv.hub_updater, "check", return_value={"currentVersion": HUB_VERSION, "status": "up_to_date"}):
                        st_chk, _, _ = json_request(
                            urllib.request.urlopen,
                            base + "/api/updates/check",
                            {"target": "hub"},
                            headers=mut_hdrs,
                        )
                        self.assertEqual(st_chk, 200)
                    self.assertEqual(srv.auto_updater.status()["pausedTargets"], [])
                finally:
                    srv.shutdown()

            # Restarted HubWebServer reloads persisted auto-update settings, and diagnostics summarizes them safely.
            with HubWebServer(("127.0.0.1", 0), installer=installer, trusted_proxy=False) as srv2:
                assert srv2.auto_updater is not None
                self.assertEqual(
                    srv2.auto_updater.get_config(),
                    {"autoUpdateHub": True, "autoUpdatePlugins": True, "includeThirdPartySources": True},
                )
            diag = diag_mod.collect_diagnostics(
                root=root,
                catalog_dir=hub_base / "catalog",
                public_key=hub_base / "trusted-repository-public.pem",
                user_id="u10001",
                include_logs=False,
            )
            au_diag = diag["hub"].get("autoUpdate")
            self.assertIsInstance(au_diag, dict)
            self.assertEqual(
                (au_diag["autoUpdateHub"], au_diag["autoUpdatePlugins"], au_diag["includeThirdPartySources"]),
                (True, True, True),
            )

    def test_bare_request_handler_without_server_handles_get_and_post(self) -> None:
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

        h_get = object.__new__(HubRequestHandler)
        h_get.path, h_get.headers = "/plugin/u10001/pluginhub/api/status", {}
        h_get._has_conflicting_client_identity = Mock(return_value=True)
        h_get._send_json = Mock()
        h_get.do_GET()
        self.assertEqual(h_get._send_json.call_args.args[0], 403)


if __name__ == "__main__":
    unittest.main()

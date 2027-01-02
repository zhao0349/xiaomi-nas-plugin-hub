"""Tests for unified UpdateCenter: TTL checks, ignore rules, single-plugin checks, and resumable batch updates."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

from hub import update_center as uc_mod
from hub.auto_updater import AutoUpdater
from hub.deploy import deploy_install
from hub.installer import HubError, HubInstaller
from hub.market_sources import OFFICIAL, Source
from hub.notifications import NotificationCenter
from hub.operations import HubOperationCoordinator
from hub.server import HubWebServer
from hub.update_center import UpdateCenter
from hub.updater import HubUpdateError
from hub.version import HUB_VERSION
from tests._helpers import build_sample_catalog, json_request, start_test_server
import urllib.request


from tests.helpers.update_center_fixtures import (
    UpdateCenterTestBase,
    _FakeDistribution,
    _FakeHubUpdater,
    _FakeInstaller,
    _FakeSources,
    _bump_patch,
)


class UpdateCenterTest(UpdateCenterTestBase):
    def test_ignore_rules_version_supersede_manual_install_and_uninstall(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, installer, hub_updater, dist, _notif, _ops, uc = self._make_env(tmp)
            next_hub = _bump_patch(HUB_VERSION)
            next_hub_2 = _bump_patch(HUB_VERSION, 2)
            hub_updater.latest_version = next_hub
            hub_updater.status_val = "available"

            snap = uc.snapshot()
            self.assertEqual(snap["badgeCount"], 3)

            # Ignore specific version for nvr and permanent ignore for webdav + hub
            snap = uc.set_ignore("plugin:nvr", "version", "1.2.0")
            self.assertEqual(snap["badgeCount"], 2)
            nvr_item = next(p for p in snap["plugins"] if p["id"] == "nvr")
            self.assertTrue(nvr_item["ignored"])
            self.assertEqual(nvr_item["ignoreRule"]["mode"], "version")

            snap = uc.set_ignore("plugin:webdav", "all")
            self.assertEqual(snap["badgeCount"], 1)

            # check_all skips permanently ignored third-party source
            dist.refresh_calls.clear()
            uc.check_all()
            self.assertIn(OFFICIAL, dist.refresh_calls)
            self.assertNotIn("third", dist.refresh_calls)

            # Higher version automatically supersedes version ignore
            dist.packages[0]["version"] = "1.3.0"
            snap = uc.snapshot()
            nvr_item = next(p for p in snap["plugins"] if p["id"] == "nvr")
            self.assertFalse(nvr_item["ignored"])
            self.assertIsNone(nvr_item["ignoreRule"])
            self.assertEqual(snap["badgeCount"], 2)

            # Hub version ignore superseded by higher Hub version
            uc.set_ignore("hub", "version", next_hub)
            self.assertEqual(uc.snapshot()["badgeCount"], 1)
            hub_updater.latest_version = next_hub_2
            snap = uc.snapshot()
            self.assertFalse(snap["hub"]["ignored"])
            self.assertIsNone(snap["hub"]["ignoreRule"])
            self.assertEqual(snap["badgeCount"], 2)

            # Manual install clears version ignore >= target, preserves permanent ignore
            uc.set_ignore("plugin:nvr", "version", "1.3.0")
            uc.on_plugin_installed("nvr", "1.3.0")
            self.assertIsNone(uc.get_ignore_rules().get("plugin:nvr"))

            uc.set_ignore("plugin:webdav", "all")
            uc.on_plugin_installed("webdav", "2.5.0")
            self.assertEqual(uc.get_ignore_rules()["plugin:webdav"]["mode"], "all")

            # Uninstall clears permanent ignore
            uc.on_plugin_uninstalled("webdav")
            self.assertNotIn("plugin:webdav", uc.get_ignore_rules())

            # AutoUpdater skips ignored Hub and plugin targets and defers during active batch
            au = AutoUpdater(
                installer=installer,
                hub_updater=hub_updater,
                distribution=dist,
                operation_coordinator=_ops,
                online_catalog=True,
                update_center=uc,
            )
            uc.set_ignore("hub", "all")
            hub_updater.check_calls = 0
            self.assertEqual(au._evaluate_hub_update(now=time.time(), sample=None), (False, False))
            self.assertEqual(hub_updater.check_calls, 0)

            uc.set_ignore("plugin:nvr", "version", "1.3.0")
            cands, _ = au._eligible_plugin_candidates(include_third_party=True, now=time.time())
            self.assertFalse(any(c["id"] == "nvr" for c in cands))
            uc.stop()

    def test_single_plugin_check_permanent_and_version_ignore_semantics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, _installer, _hub_updater, dist, _notif, _ops, uc = self._make_env(tmp)

            # Permanent ignore blocks check without clearPermanentIgnore=True
            uc.set_ignore("plugin:nvr", "all")
            with self.assertRaises(HubError) as ctx:
                uc.check_target("plugin:nvr", clear_permanent_ignore=False)
            self.assertEqual(ctx.exception.code, "PERMANENT_IGNORE_ACTIVE")
            self.assertEqual(ctx.exception.status_code, 409)

            res = uc.check_target("plugin:nvr", clear_permanent_ignore=True)
            self.assertNotIn("plugin:nvr", uc.get_ignore_rules())
            self.assertEqual(res["checkOutcome"]["kind"], "update_available")
            self.assertEqual(res["checkOutcome"]["latestVersion"], "1.2.0")
            self.assertIn(OFFICIAL, dist.refresh_calls)

            # Version ignore reports ignored_version toast payload when latest still matches
            uc.set_ignore("plugin:nvr", "version", "1.2.0")
            res = uc.check_target("plugin:nvr")
            self.assertEqual(res["checkOutcome"]["kind"], "ignored_version")
            self.assertEqual(res["checkOutcome"]["message"], "最新版本为 1.2.0，已配置为忽略该版本")

            # New higher version clears old ignore automatically
            dist.packages[0]["version"] = "1.2.5"
            res = uc.check_target("plugin:nvr")
            self.assertEqual(res["checkOutcome"]["kind"], "update_available")
            self.assertEqual(res["checkOutcome"]["latestVersion"], "1.2.5")
            self.assertNotIn("plugin:nvr", uc.get_ignore_rules())
            uc.stop()

    def test_batch_plugins_aggregate_notification_and_continue_on_single_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, _installer, _hub_updater, dist, notif, _ops, uc = self._make_env(tmp)

            def _handler(pid, _src, op_id, progress, _ev):
                if pid == "nvr":
                    if progress:
                        progress(op_id, stage="downloading", progress_mode="determinate", percent=40, detail="下载 NVR")
                    raise HubError("网络中断", code="PLUGIN_DOWNLOAD_FAILED", status_code=502)
                if progress:
                    progress(op_id, stage="downloading", progress_mode="determinate", percent=80, detail="下载 WebDAV")
                return {"ok": True, "id": pid, "version": "2.0.0"}

            dist.install_handler = _handler
            res = uc.start_batch(["plugin:nvr", "plugin:webdav"])
            self.assertEqual(res["batch"]["status"], "running")

            batch = self._wait_batch_terminal(uc)
            self.assertEqual(batch["status"], "completed")
            by_key = {it["targetKey"]: it for it in batch["items"]}
            self.assertEqual(by_key["plugin:nvr"]["status"], "failed")
            self.assertEqual(by_key["plugin:webdav"]["status"], "succeeded")

            # Only one aggregate notification, no separate hub:op:* notifications
            visible = notif.list_visible()
            self.assertEqual(len(visible), 1)
            self.assertTrue(visible[0]["id"].startswith("hub:batch-update:"))
            self.assertEqual(visible[0]["status"], "failed")
            self.assertEqual(visible[0]["actionKind"], "hub_open_update_center")
            self.assertEqual(visible[0]["actionTarget"], batch["batchId"])
            self.assertIn("成功 1", visible[0]["title"])
            self.assertIn("失败 1", visible[0]["title"])
            uc.stop()

    def test_batch_hub_first_cross_restart_resume_and_min_hub_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target_hub = _bump_patch(HUB_VERSION)
            packages = [
                {
                    "id": "nvr",
                    "name": "NVR 录像",
                    "version": "1.2.0",
                    "pluginId": 1001,
                    "port": 18124,
                    "category": "media",
                    "sourceId": OFFICIAL,
                    "sourceName": "内置第一方源",
                    "sourceFingerprint": "fp-official",
                    "extension": {
                        "author": "test",
                        "source": "https://example.com",
                        "license": "GPL-3.0-only",
                        "minHubVersion": target_hub,
                        "architecture": "any",
                    },
                },
            ]
            hub_root, installer, hub_updater, dist, notif, ops, uc = self._make_env(tmp, packages=packages)
            hub_updater.latest_version = target_hub
            hub_updater.status_val = "available"

            # Selecting plugin requiring newer Hub WITHOUT Hub must fail
            with self.assertRaises(HubError) as ctx:
                uc.start_batch(["plugin:nvr"])
            self.assertEqual(ctx.exception.code, "PLUGIN_INCOMPATIBLE")

            # Selecting Hub + plugin queues Hub first and persists waiting_hub_restart
            res = uc.start_batch(["plugin:nvr", "hub"])
            self.assertEqual(res["batch"]["status"], "waiting_hub_restart")
            self.assertEqual([it["targetKey"] for it in res["batch"]["items"]], ["hub", "plugin:nvr"])
            self.assertEqual(hub_updater.install_calls, [(target_hub, "a" * 64)])
            uc.stop()

            # Simulate Hub process restart on target_hub version
            notif2 = NotificationCenter(state_file=hub_root / "notifications-state.json")
            ops2 = HubOperationCoordinator(state_file=hub_root / "operations-state.json", on_change=notif2.sync_hub_operation)
            hub_updater2 = _FakeHubUpdater(target_hub)
            uc2 = UpdateCenter(
                installer=installer,
                hub_updater=hub_updater2,
                distribution=dist,
                operation_coordinator=ops2,
                notification_center=notif2,
                online_catalog=True,
                deploy_lock_factory=lambda _root: nullcontext(),
                hub_watch_interval_sec=0.05,
            )
            with patch.object(uc_mod, "HUB_VERSION", target_hub):
                uc2.reconcile_on_boot()
                batch = self._wait_batch_terminal(uc2)
            self.assertEqual(batch["status"], "completed")
            by_key = {it["targetKey"]: it for it in batch["items"]}
            self.assertEqual(by_key["hub"]["status"], "succeeded")
            self.assertEqual(by_key["plugin:nvr"]["status"], "succeeded")
            uc2.stop()

    def test_batch_hub_failure_aborts_remaining_plugins(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target_hub = _bump_patch(HUB_VERSION)
            _, _installer, hub_updater, dist, notif, _ops, uc = self._make_env(tmp)
            hub_updater.latest_version = target_hub
            hub_updater.status_val = "available"
            hub_updater.fail_install_exc = HubUpdateError("UPDATE_SERVICE_UNAVAILABLE", "更新服务不可用", 503)

            with self.assertRaises(HubError):
                uc.start_batch(["hub", "plugin:nvr"])

            batch = uc.snapshot()["batch"]
            self.assertEqual(batch["status"], "failed")
            by_key = {it["targetKey"]: it for it in batch["items"]}
            self.assertEqual(by_key["hub"]["status"], "failed")
            self.assertEqual(by_key["plugin:nvr"]["status"], "skipped")
            self.assertEqual(dist.install_calls, [])
            self.assertEqual(notif.list_visible()[0]["status"], "failed")
            uc.stop()

    def test_batch_cancel_during_download_and_queued_items(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, _installer, _hub_updater, dist, _notif, _ops, uc = self._make_env(tmp)
            started = threading.Event()

            def _blocking_download(pid, _src, op_id, progress, cancel_ev):
                started.set()
                if progress:
                    progress(op_id, stage="downloading", progress_mode="determinate", percent=25, detail="下载中")
                if cancel_ev.wait(timeout=3.0):
                    raise HubError("已取消安装。", code="INSTALL_CANCELLED", status_code=409)
                return {"ok": True, "id": pid, "version": "1.2.0"}

            dist.install_handler = _blocking_download
            uc.start_batch(["plugin:nvr", "plugin:webdav"])
            self.assertTrue(started.wait(timeout=3.0))
            time.sleep(0.05)

            uc.cancel_batch()
            batch = self._wait_batch_terminal(uc)
            self.assertEqual(batch["status"], "cancelled")
            by_key = {it["targetKey"]: it for it in batch["items"]}
            self.assertEqual(by_key["plugin:nvr"]["status"], "cancelled")
            self.assertEqual(by_key["plugin:webdav"]["status"], "cancelled")
            uc.stop()

    def test_http_updates_routes_auth_csrf_ignore_check_and_batch(self) -> None:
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
                initial_password_reader=lambda: "http-update-center-pass",
            )
            hub_base = root / "data/plugin/plugin-hub"
            installer = HubInstaller(
                hub_base / "catalog",
                hub_base / "trusted-repository-public.pem",
                "u10001",
                root=root,
                execute_system=False,
            )
            # Install dockerctl 1.0.0 via the offline repo catalog fixture into the same root
            offline_installer = HubInstaller(
                cat_dir,
                pub_key,
                "u10001",
                root=root,
                execute_system=False,
            )
            offline_installer.install("dockerctl", clean_mode="none")
            with HubWebServer(("127.0.0.1", 0), installer=installer, trusted_proxy=False) as srv:
                start_test_server(srv)
                try:
                    base = f"http://127.0.0.1:{srv.server_port}"
                    st_u401, _, _ = json_request(urllib.request.urlopen, base + "/api/updates")
                    self.assertEqual(st_u401, 401)
                    st_c401, _, _ = json_request(urllib.request.urlopen, base + "/api/updates/check", {})
                    self.assertEqual(st_c401, 401)

                    _, auth, _ = json_request(
                        urllib.request.urlopen,
                        base + "/api/auth/login",
                        {"userId": "u10001", "password": "http-update-center-pass"},
                    )
                    sess_hdrs = {"X-Hub-Session": auth["sessionToken"]}
                    mut_hdrs = {**sess_hdrs, "X-CSRF-Token": auth["csrfToken"]}

                    # A failed update-service probe must not hide the signed plugin catalog.
                    with (patch.object(srv.distribution, "_start_catalog_refresh", return_value=False),
                          patch.object(srv.hub_updater, "_update_unit_active", side_effect=OSError("systemd unavailable"))):
                        cat_status, catalog, _ = json_request(urllib.request.urlopen, base + "/api/catalog", headers=sess_hdrs)
                        self.assertEqual(cat_status, 200, catalog)
                        self.assertEqual([(p["id"], p["marketPackageAvailable"]) for p in catalog["catalog"]["packages"]],
                                         [("dockerctl", True)])
                        update_status, update, _ = json_request(urllib.request.urlopen, base + "/api/hub-update", headers=sess_hdrs)
                        self.assertEqual((update_status, update["errorCode"]), (503, "UPDATE_SERVICE_UNAVAILABLE"))

                    # Missing CSRF rejected on /api/updates/ignore
                    st403, _, _ = json_request(
                        urllib.request.urlopen,
                        base + "/api/updates/ignore",
                        {"target": "plugin:dockerctl", "mode": "all"},
                        headers=sess_hdrs,
                    )
                    self.assertEqual(st403, 403)

                    assert srv.update_center is not None
                    fake_pkg = {
                        "id": "dockerctl",
                        "name": "Docker 控制台",
                        "version": "1.0.1",
                        "pluginId": 9302,
                        "port": 9302,
                        "category": "container",
                        "categoryLabel": "容器服务",
                        "sourceId": OFFICIAL,
                        "sourceName": "内置第一方源",
                        "sourceFingerprint": installer._key_fingerprint(installer.public_key),
                        "icon": "icons/dockerctl.png",
                    }
                    # Patch catalog_status & online source views to expose 1.0.1 cleanly without Pillow
                    orig_catalog_status = installer.catalog_status

                    def _patched_catalog_status(**kwargs):
                        cat_doc = orig_catalog_status(**kwargs)
                        for p in cat_doc["packages"]:
                            if p["id"] == "dockerctl":
                                p["version"] = "1.0.1"
                        return cat_doc

                    with (
                        patch.object(srv.update_center, "_raw_catalog_packages", return_value=({"dockerctl": fake_pkg}, None, False)),
                        patch.object(srv.distribution, "refresh_source_by_id", return_value=({"packages": [fake_pkg]}, None)) as mock_refresh_src,
                        patch.object(srv.hub_updater, "check", return_value={"currentVersion": HUB_VERSION, "status": "up_to_date"}) as mock_hub_check,
                    ):
                        # GET on mutation endpoints must return 404 and never mutate state
                        st_get_chk, _, _ = json_request(
                            urllib.request.urlopen, base + "/api/updates/check", headers=mut_hdrs
                        )
                        self.assertEqual(st_get_chk, 404)
                        st_get_cancel, _, _ = json_request(
                            urllib.request.urlopen, base + "/api/updates/batch/cancel", headers=mut_hdrs
                        )
                        self.assertEqual(st_get_cancel, 404)
                        mock_refresh_src.assert_not_called()
                        mock_hub_check.assert_not_called()

                        # Ignore version 1.0.1 and verify /api/updates badgeCount drops and /api/catalog hides update
                        st_ign, doc_ign, _ = json_request(
                            urllib.request.urlopen,
                            base + "/api/updates/ignore",
                            {"target": "plugin:dockerctl", "mode": "version", "version": "1.0.1"},
                            headers=mut_hdrs,
                        )
                        self.assertEqual(st_ign, 200)
                        self.assertEqual(doc_ign["badgeCount"], 0)
                        dk_item = next(p for p in doc_ign["plugins"] if p["id"] == "dockerctl")
                        self.assertTrue(dk_item["ignored"])

                        with patch.object(
                            installer,
                            "catalog_status",
                            side_effect=lambda **kw: orig_catalog_status(
                                **{
                                    **kw,
                                    "verified_catalog": {
                                        "schemaVersion": 1,
                                        "packages": [fake_pkg],
                                    },
                                }
                            ),
                        ):
                            st_cat, doc_cat, _ = json_request(
                                urllib.request.urlopen, base + "/api/catalog", headers=sess_hdrs
                            )
                            self.assertEqual(st_cat, 200)
                            dk_cat = next(p for p in doc_cat["catalog"]["packages"] if p["id"] == "dockerctl")
                            self.assertEqual(dk_cat["status"], "installed")
                            self.assertTrue(dk_cat["updateIgnored"])

                        # Single check on version-ignored plugin returns ignored_version
                        st_chk_v, doc_chk_v, _ = json_request(
                            urllib.request.urlopen,
                            base + "/api/updates/check",
                            {"target": "plugin:dockerctl"},
                            headers=mut_hdrs,
                        )
                        self.assertEqual(st_chk_v, 200)
                        self.assertEqual(doc_chk_v["checkOutcome"]["kind"], "ignored_version")

                        # Permanent ignore blocks check without clearPermanentIgnore=True
                        json_request(
                            urllib.request.urlopen,
                            base + "/api/updates/ignore",
                            {"target": "plugin:dockerctl", "mode": "all"},
                            headers=mut_hdrs,
                        )
                        st_blk, doc_blk, _ = json_request(
                            urllib.request.urlopen,
                            base + "/api/updates/check",
                            {"target": "plugin:dockerctl"},
                            headers=mut_hdrs,
                        )
                        self.assertEqual(st_blk, 409)
                        self.assertEqual(doc_blk["errorCode"], "PERMANENT_IGNORE_ACTIVE")

                        st_clr, doc_clr, _ = json_request(
                            urllib.request.urlopen,
                            base + "/api/updates/check",
                            {"target": "plugin:dockerctl", "clearPermanentIgnore": True},
                            headers=mut_hdrs,
                        )
                        self.assertEqual(st_clr, 200)
                        self.assertEqual(doc_clr["checkOutcome"]["kind"], "update_available")
                        self.assertEqual(doc_clr["badgeCount"], 1)

                        # Batch start & cancel
                        started = threading.Event()
                        release = threading.Event()

                        def _slow_install_online(_pid, **_kw):
                            started.set()
                            release.wait(timeout=2.0)
                            return {"ok": True, "id": "dockerctl", "version": "1.0.1"}

                        with patch.object(srv.distribution, "install_online", side_effect=_slow_install_online):
                            st_bs, doc_bs, _ = json_request(
                                urllib.request.urlopen,
                                base + "/api/updates/batch/start",
                                {"targets": ["plugin:dockerctl"]},
                                headers=mut_hdrs,
                            )
                            self.assertEqual(st_bs, 202)
                            self.assertEqual(doc_bs["batch"]["status"], "running")
                            self.assertTrue(started.wait(timeout=2.0))

                            # Reverse mutual exclusion while batch is active
                            for path, payload in (
                                ("/api/install", {"id": "dockerctl"}),
                                ("/api/uninstall", {"id": "dockerctl"}),
                            ):
                                st_cf, doc_cf, _ = json_request(
                                    urllib.request.urlopen,
                                    base + path,
                                    payload,
                                    headers=mut_hdrs,
                                )
                                self.assertEqual(st_cf, 409, path)
                                self.assertEqual(doc_cf["errorCode"], "OPERATION_IN_PROGRESS", path)

                            st_bc, doc_bc, _ = json_request(
                                urllib.request.urlopen,
                                base + "/api/updates/batch/cancel",
                                {},
                                headers=mut_hdrs,
                            )
                            self.assertEqual(st_bc, 200)
                            self.assertTrue(doc_bc["batch"]["cancelRequested"])
                            release.set()
                            srv.update_center._worker_thread.join(timeout=2.0)

                        # Legacy /api/hub-update/install has been retired
                        st_legacy, _, _ = json_request(
                            urllib.request.urlopen,
                            base + "/api/hub-update/install",
                            {"version": "9.9.9"},
                            headers=mut_hdrs,
                        )
                        self.assertEqual(st_legacy, 404)
                finally:
                    srv.shutdown()


if __name__ == "__main__":
    unittest.main()

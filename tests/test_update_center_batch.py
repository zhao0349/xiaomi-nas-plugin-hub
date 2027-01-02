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


class UpdateCenterBatchEdgeTest(UpdateCenterTestBase):
    def test_eligibility_with_target_hub_version_checks_arch_signer_and_data_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            root = work / "nas"
            root.mkdir()
            cat_dir, pub_key, fp = build_sample_catalog(work / "repo", plugin_id="demoext", version="1.0.0")
            deploy_install(
                user_id="u10001",
                catalog_dir=cat_dir,
                trusted_public_key=pub_key,
                root=root,
                initial_password_reader=lambda: "compat-test-pass",
            )
            hub_base = root / "data/plugin/plugin-hub"
            installer = HubInstaller(
                hub_base / "catalog",
                hub_base / "trusted-repository-public.pem",
                "u10001",
                root=root,
                execute_system=False,
            )
            offline_installer = HubInstaller(cat_dir, pub_key, "u10001", root=root, execute_system=False)
            offline_installer.install("demoext", clean_mode="none")

            target_hub = _bump_patch(HUB_VERSION)
            hub_updater = _FakeHubUpdater(HUB_VERSION)
            hub_updater.latest_version = target_hub
            hub_updater.status_val = "available"
            notif = NotificationCenter(state_file=hub_base / "notifications-state.json")
            ops = HubOperationCoordinator(state_file=hub_base / "operations-state.json", on_change=notif.sync_hub_operation)
            dist = _FakeDistribution([], [
                Source(OFFICIAL, "内置第一方源", "https://example.com/official/catalog.json", fp, enabled=True),
            ])
            uc = UpdateCenter(
                installer=installer,
                hub_updater=hub_updater,
                distribution=dist,
                operation_coordinator=ops,
                notification_center=notif,
                online_catalog=True,
                deploy_lock_factory=lambda _root: nullcontext(),
                hub_watch_interval_sec=0.05,
            )
            base_pkg = {
                "id": "demoext",
                "name": "示例扩展",
                "version": "1.0.1",
                "pluginId": 12001,
                "port": 19001,
                "category": "container",
                "categoryLabel": "容器服务",
                "sourceId": OFFICIAL,
                "sourceName": "内置第一方源",
                "sourceFingerprint": fp,
                "extension": {
                    "author": "test",
                    "source": "https://example.com",
                    "license": "GPL-3.0-only",
                    "minHubVersion": target_hub,
                    "architecture": "any",
                },
            }
            try:
                with patch.object(uc, "_raw_catalog_packages", return_value=({"demoext": base_pkg}, None, False)):
                    item = next(p for p in uc.snapshot()["plugins"] if p["id"] == "demoext")
                    self.assertTrue(item["eligible"])
                    self.assertTrue(item["requiresHubUpgrade"])

                bad_data_pkg = {**base_pkg, "dataVersion": 3, "minDataVersion": 3}
                with patch.object(uc, "_raw_catalog_packages", return_value=({"demoext": bad_data_pkg}, None, False)):
                    item = next(p for p in uc.snapshot()["plugins"] if p["id"] == "demoext")
                    self.assertFalse(item["eligible"])
                    self.assertIn("数据版本", item["ineligibleReason"])

                bad_signer_pkg = {**base_pkg, "sourceFingerprint": "f" * 64}
                with patch.object(uc, "_raw_catalog_packages", return_value=({"demoext": bad_signer_pkg}, None, False)):
                    item = next(p for p in uc.snapshot()["plugins"] if p["id"] == "demoext")
                    self.assertFalse(item["eligible"])
                    self.assertIn("签名", item["ineligibleReason"])

                arm_only_pkg = {
                    **base_pkg,
                    "extension": {**base_pkg["extension"], "architecture": "linux-arm64"},
                }
                installer.execute_system = True
                try:
                    with (
                        patch("sys.platform", "win32"),
                        patch.object(uc, "_raw_catalog_packages", return_value=({"demoext": arm_only_pkg}, None, False)),
                    ):
                        item = next(p for p in uc.snapshot()["plugins"] if p["id"] == "demoext")
                        self.assertFalse(item["eligible"])
                        self.assertIn("Linux ARM64", item["ineligibleReason"])
                finally:
                    installer.execute_system = False
            finally:
                uc.stop()

    def test_start_batch_concurrent_requests_prevent_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, _installer, _hub_updater, _dist, _notif, _ops, uc = self._make_env(tmp)
            orig_snapshot = uc.snapshot
            barrier = threading.Barrier(2)
            gate_lock = threading.Lock()
            entered = 0

            def _synchronized_snapshot(*args, **kwargs):
                nonlocal entered
                should_wait = False
                with gate_lock:
                    if entered < 2:
                        entered += 1
                        should_wait = True
                if should_wait:
                    barrier.wait(timeout=3.0)
                return orig_snapshot(*args, **kwargs)

            results: list[dict | Exception] = []
            res_lock = threading.Lock()

            def _worker() -> None:
                try:
                    out = uc.start_batch(["plugin:nvr"])
                    with res_lock:
                        results.append(out)
                except Exception as exc:  # noqa: BLE001
                    with res_lock:
                        results.append(exc)

            try:
                with patch.object(uc, "snapshot", side_effect=_synchronized_snapshot):
                    t1 = threading.Thread(target=_worker)
                    t2 = threading.Thread(target=_worker)
                    t1.start()
                    t2.start()
                    t1.join(timeout=5.0)
                    t2.join(timeout=5.0)

                ok_results = [r for r in results if isinstance(r, dict)]
                err_results = [r for r in results if isinstance(r, HubError)]
                self.assertEqual(len(ok_results), 1)
                self.assertEqual(len(err_results), 1)
                self.assertEqual(err_results[0].code, "OPERATION_IN_PROGRESS")
                self.assertEqual(err_results[0].status_code, 409)

                batch = self._wait_batch_terminal(uc)
                self.assertEqual(batch["status"], "completed")
            finally:
                uc.stop()

    def test_target_key_normalization_hub_installing_check_and_hub_only_cancel_on_boot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hub_root, installer, hub_updater, dist, notif, ops, uc = self._make_env(tmp)
            try:
                # 6.1 target_key normalization
                uc.set_ignore(" plugin:nvr ", "all")
                self.assertIn("plugin:nvr", uc.get_ignore_rules())
                self.assertNotIn(" plugin:nvr ", uc.get_ignore_rules())
                self.assertTrue(uc.is_ignored(" plugin:nvr ", "1.2.0"))
                chk = uc.check_target(" plugin:nvr ", clear_permanent_ignore=True)
                self.assertEqual(chk["checkOutcome"]["targetKey"], "plugin:nvr")
                self.assertNotIn("plugin:nvr", uc.get_ignore_rules())

                # 6.2 Hub installing single-check outcome
                hub_updater.status_val = "installing"
                hub_updater.message = ""
                inst_res = uc.check_target("hub")
                self.assertEqual(inst_res["checkOutcome"]["kind"], "installing")
                self.assertEqual(inst_res["checkOutcome"]["message"], "Hub 更新正在进行中")

                # 6.3 Hub-only batch cancelled during restart converges to completed after upgrade succeeds
                target_hub = _bump_patch(HUB_VERSION)
                hub_updater.status_val = "available"
                hub_updater.latest_version = target_hub
                res = uc.start_batch(["hub"])
                self.assertEqual(res["batch"]["status"], "waiting_hub_restart")
                uc.cancel_batch()
            finally:
                uc.stop()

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
            try:
                with patch.object(uc_mod, "HUB_VERSION", target_hub):
                    uc2.reconcile_on_boot()
                batch = uc2.snapshot()["batch"]
                self.assertEqual(batch["status"], "completed")
                self.assertEqual(batch["items"][0]["status"], "succeeded")
                visible = notif2.list_visible()
                self.assertEqual(len(visible), 1)
                self.assertNotIn("已取消", visible[0]["title"])
            finally:
                uc2.stop()

    def test_batch_uses_actual_installed_version_for_item_and_ignore_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, _installer, _hub_updater, dist, _notif, _ops, uc = self._make_env(tmp)

            def _install_newer(pid, _src, _op_id, _progress, _ev):
                uc.set_ignore(f"plugin:{pid}", "version", "1.2.1")
                return {"ok": True, "id": pid, "version": "1.2.1"}

            dist.install_handler = _install_newer
            try:
                uc.start_batch(["plugin:nvr"])
                batch = self._wait_batch_terminal(uc)
                self.assertEqual(batch["status"], "completed")
                item = batch["items"][0]
                self.assertEqual(item["toVersion"], "1.2.1")
                self.assertEqual(item["detail"], "已更新至 1.2.1")
                self.assertNotIn("plugin:nvr", uc.get_ignore_rules())
            finally:
                uc.stop()

    def test_check_target_uses_refresh_source_return_value_without_snapshots_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, _installer, _hub_updater, dist, _notif, _ops, uc = self._make_env(tmp)
            try:
                with patch.object(dist, "refresh_source_by_id", return_value=({"packages": []}, "源拉取失败")):
                    res = uc.check_target("plugin:nvr")
                self.assertEqual(res["checkOutcome"]["kind"], "failed")
                self.assertEqual(res["checkOutcome"]["message"], "源拉取失败")
                self.assertEqual(dist.sources.snapshots, {})
            finally:
                uc.stop()

    def test_auto_updater_clears_version_ignore_immediately_on_plugin_success(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hub_root, installer, hub_updater, dist, _notif, ops, uc = self._make_env(tmp)
            au = AutoUpdater(
                installer=installer,
                hub_updater=hub_updater,
                distribution=dist,
                operation_coordinator=ops,
                online_catalog=True,
                deploy_lock_factory=lambda _root: nullcontext(),
                plugin_health_prober=lambda _pid: {"deferUpdate": False, "lastUserActivityAt": None},
                update_center=uc,
            )

            def _install_newer(pid, _src, _op_id, _progress, _ev):
                uc.set_ignore(f"plugin:{pid}", "version", "1.2.1")
                return {"ok": True, "id": pid, "version": "1.2.1"}

            dist.install_handler = _install_newer
            au._state["pendingExecutionNotBefore"] = 0
            try:
                with patch.object(au, "_current_idle_evaluation", return_value=(True, "", 0.0)):
                    au._evaluate_plugin_updates(now=time.time(), sample=None, include_third_party=True)
                self.assertNotIn("plugin:nvr", uc.get_ignore_rules())
                persisted = json.loads((hub_root / "update" / "update-ignores.json").read_text(encoding="utf-8"))
                self.assertNotIn("plugin:nvr", persisted.get("rules", {}))
            finally:
                uc.stop()


if __name__ == "__main__":
    unittest.main()

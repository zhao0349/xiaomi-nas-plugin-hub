"""Background rebuild lifecycle with the real task queue and synthetic recordings."""
from __future__ import annotations

import socket
import threading
import unittest
from contextlib import ExitStack
from unittest import mock

from tests.test_micloudbackup_rebuild_production_flow import RebuildWsgiMixin, RecorderCloud
from tests.test_micloudbackup_backend import _isolated_micloud_fixture, mcb_app, service


class RebuildTaskTests(RebuildWsgiMixin, unittest.TestCase):
    def fixture(self):
        resources = ExitStack()
        self.addCleanup(resources.close)
        resources.enter_context(mock.patch.object(socket.socket, "connect", side_effect=AssertionError("offline only")))
        resources.enter_context(mock.patch.object(socket.socket, "connect_ex", side_effect=AssertionError("offline only")))
        self.cloud = RecorderCloud()
        self.svc, _, data, self.aid = resources.enter_context(_isolated_micloud_fixture(lambda *_: self.cloud))
        self.app = mcb_app.create_application(self.svc)
        payload = {"name": "合成归档", "accountId": self.aid, "taskType": "recorder",
                   "targetDir": "/nas/pool0/u100/data/archive", "schedule": "manual", "dirPreset": "flat",
                   "selectedCategories": ["recorder"], "metadataSidecar": False, "audioTagBackfillMp3": False}
        root = data / "archive"
        root.mkdir()
        return payload, root

    def test_task_immediately_owns_directory_and_cancel_resumes_without_overwrite(self):
        task, root = self.fixture()
        original = root / "memo.m4a"
        original.write_bytes(self.cloud.contents)
        initial = self.request("tasks/rebuild/start", task)
        tid = initial["taskId"]
        self.assertTrue(self.task_view(tid)["rebuildPending"])
        self.assertEqual(self.request("tasks/save", {**task, "targetDir": task["targetDir"] + "/child"},
                                      status=409)["errorCode"], "TASK_DIR_CONFLICT")
        self.assertTrue(self.request("tasks/stop", {"taskId": tid})["stopped"])
        self.assertFalse(self.svc.run_next_job_sync())
        self.assertTrue(self.task_view(tid)["rebuildPending"])
        # Automatic triggers use this same enqueue boundary. A stopped rebuild
        # must not silently restart from schedule or a cloud change notification.
        for trigger in ("schedule", "realtime"):
            self.assertFalse(self.svc.enqueue_task(tid, mode="sync", trigger_type=trigger)["queued"])
        self.assertFalse(self.svc.run_next_job_sync())
        self.request("tasks/run", {"taskId": tid})
        self.cloud.resume_listing.clear()
        worker = threading.Thread(target=self.svc.run_next_job_sync)
        worker.start()
        try:
            self.assertTrue(self.cloud.listing.wait(3))
            self.assertTrue(self.svc.defer_update()[0])
            self.assertTrue(self.request("tasks/stop", {"taskId": tid})["stopped"])
        finally:
            self.cloud.resume_listing.set()
            worker.join(10)
        self.assertFalse(worker.is_alive())
        self.assertTrue(self.task_view(tid)["rebuildPending"])
        self.assertEqual(original.read_bytes(), self.cloud.contents)
        self.svc._save_secrets_locked()
        self.assertTrue(self.svc.close())
        restarted = service.MiCloudBackupService(self.svc.state_dir, self.svc.sandbox,
            client_factory=lambda *_: self.cloud, start_scheduler=False, start_realtime=False)
        self.addCleanup(restarted.close)
        self.svc, self.app = restarted, mcb_app.create_application(restarted)
        self.assertFalse(self.svc.run_next_job_sync())
        self.assertTrue(self.task_view(tid)["rebuildPending"])
        for trigger in ("schedule", "realtime"):
            self.assertFalse(self.svc.enqueue_task(tid, mode="sync", trigger_type=trigger)["queued"])
        queued = self.request("tasks/run", {"taskId": tid})
        self.assertEqual(queued["mode"], "rebuild_sync")
        completed = self.wait_run(tid, "succeeded")
        self.assertFalse(self.task_view(tid).get("rebuildPending"))
        self.assertFalse(completed.get("localOnlyReportPath"))
        self.assertEqual(list(root.glob("_history/rebuild-local-only-*.txt")), [])
        self.assertEqual(self.cloud.downloads, 0)

    def test_explicit_stop_remains_paused_when_service_shuts_down_before_worker_returns(self):
        task, root = self.fixture()
        (root / "memo.m4a").write_bytes(self.cloud.contents)
        tid = self.request("tasks/rebuild/start", task)["taskId"]
        self.cloud.resume_listing.clear()
        worker = threading.Thread(target=self.svc.run_next_job_sync)
        worker.start()
        try:
            self.assertTrue(self.cloud.listing.wait(3))
            self.assertTrue(self.request("tasks/stop", {"taskId": tid})["stopped"])
            # The provider has not returned yet when normal service shutdown begins.
            self.svc.begin_shutdown()
        finally:
            self.cloud.resume_listing.set()
            worker.join(10)
        self.assertFalse(worker.is_alive())
        self.svc._save_secrets_locked()
        self.assertTrue(self.svc.close())
        restarted = service.MiCloudBackupService(self.svc.state_dir, self.svc.sandbox,
            client_factory=lambda *_: self.cloud, start_scheduler=False, start_realtime=False)
        self.addCleanup(restarted.close)
        self.svc, self.app = restarted, mcb_app.create_application(restarted)
        self.assertTrue(self.task_view(tid)["rebuildPending"])
        self.assertFalse(self.svc.run_next_job_sync())
        self.assertTrue(self.request("tasks/run", {"taskId": tid})["queued"])
        self.wait_run(tid, "succeeded")
        self.assertEqual(self.cloud.downloads, 0)

    def test_batch_conflict_strategy_and_item_overrides_survive_ordinary_sync(self):
        task, root = self.fixture()
        self.cloud.items.update(r2="second.m4a", r3="third.m4a")
        local = b"locally changed recording"
        for name in self.cloud.items.values():
            (root / name).write_bytes(local)
        tid, _ = self.start_rebuild(task, "partial")
        conflicts = {row["itemId"]: row for row in self.conflicts(tid)}
        self.assertEqual(set(conflicts), set(self.cloud.items))
        self.assertFalse(self.task_view(tid).get("rebuildPending"))
        self.assertTrue(all((root / name).read_bytes() == local for name in self.cloud.items.values()))
        self.assertEqual(self.cloud.downloads, 0)

        # Ordinary sync and failed-list clear must leave unresolved choices alone.
        self.request("tasks/run", {"taskId": tid})
        self.wait_run(tid, "partial", "failed", "succeeded")
        self.request("tasks/clear-failed", {"taskId": tid})
        self.assertEqual({x["itemId"] for x in self.conflicts(tid)}, set(self.cloud.items))
        self.assertTrue(all((root / name).read_bytes() == local for name in self.cloud.items.values()))

        # A single default with two per-item overrides resolves all three cases.
        self.request("tasks/resolve-conflicts", {"taskId": tid, "defaultAction": "keep_local", "actions": [
            {"itemId": "r2", "action": "keep_both"}, {"itemId": "r3", "action": "keep_cloud"},
        ]})
        self.wait_run(tid, "succeeded")
        self.assertFalse(self.conflicts(tid))
        book = self.svc._get_ledger(self.aid)
        row = book.get_synced_item(tid, "r2")
        copy = root / row["relPath"]
        self.assertNotEqual(copy, root / "second.m4a")
        self.assertEqual(copy.read_bytes(), self.cloud.contents)
        self.assertIn(local, [p.read_bytes() for p in (root / "_history").rglob("*") if p.is_file()])

        def originals():
            return [(root / name).read_bytes() for name in self.cloud.items.values()]
        self.assertEqual(originals(), [local, local, self.cloud.contents])
        before = self.cloud.downloads
        self.request("tasks/run", {"taskId": tid})
        self.wait_run(tid, "succeeded", "partial")
        self.assertEqual(self.cloud.downloads, before)
        self.assertEqual(originals(), [local, local, self.cloud.contents])
        self.assertEqual(copy.read_bytes(), self.cloud.contents)

    def test_changed_version_explains_why_an_accepted_decision_needs_confirmation_again(self):
        task, root = self.fixture()
        local = root / "memo.m4a"
        local.write_bytes(b"original recording")
        tid = self.rebuild(task)
        decision = {"taskId": tid, "defaultAction": "keep_cloud"}
        self.request("tasks/resolve-conflicts", decision)
        self.cloud.contents += b"new cloud revision"
        run = self.wait_run(tid, "failed")
        self.assertIn("刷新失败列表后重新选择", run["message"])
        self.assertEqual(local.read_bytes(), b"original recording")
        self.assertEqual(self.cloud.downloads, 0)
        self.request("tasks/resolve-conflicts", decision)
        self.wait_run(tid, "succeeded")
        self.assertEqual(local.read_bytes(), self.cloud.contents)

    def test_detached_task_retains_ownership_after_restart(self):
        task, root = self.fixture()
        original = root / "memo.m4a"
        original.write_bytes(self.cloud.contents)
        tid = self.request("tasks/rebuild/start", task)["taskId"]
        self.request("tasks/stop", {"taskId": tid})
        self.svc._accounts_meta["replacement"] = {"userId": "200", "nickname": "other", "status": "ok"}
        self.svc.delete_account(self.aid, delete_tasks=False)
        self.assertTrue(self.svc.close())
        restarted = service.MiCloudBackupService(self.svc.state_dir, self.svc.sandbox,
            start_scheduler=False, start_realtime=False)
        self.addCleanup(restarted.close)
        self.svc, self.app = restarted, mcb_app.create_application(restarted)
        self.assertFalse(self.task_view(tid)["enabled"])
        self.assertEqual(self.request("tasks/save", {**task, "accountId": "replacement", "targetDir": task["targetDir"] + "/child"},
                                      status=409)["errorCode"], "TASK_DIR_CONFLICT")
        self.assertEqual(original.read_bytes(), self.cloud.contents)
        replacement = {**task, "id": tid, "accountId": "replacement"}
        self.assertEqual(self.request("tasks/save", replacement, status=409)["errorCode"], "TASK_DIR_NOT_EMPTY")
        rebound = self.request("tasks/save", {**replacement, "targetDir": task["targetDir"] + "-new"})["task"]
        self.assertEqual(rebound["accountId"], "replacement")
        self.assertFalse(rebound["rebuildPending"])

    def test_realtime_trigger_skips_rebuild_pending_task_while_running_sibling_task(self):
        _, root = self.fixture()
        (root / "memo.m4a").write_bytes(self.cloud.contents)
        gallery = {
            "name": "相册重建",
            "accountId": self.aid,
            "taskType": "gallery",
            "targetDir": "/nas/pool0/u100/data/archive",
            "schedule": "manual",
            "dirPreset": "ym_flat",
            "selectedAlbumIds": ["album"],
            "realtimeEnabled": True,
        }
        pending_id = self.request("tasks/rebuild/start", gallery)["taskId"]
        self.assertTrue(self.request("tasks/stop", {"taskId": pending_id})["stopped"])
        sibling_dir = root.parent / "sibling"
        sibling_dir.mkdir()
        sibling_id = self.request("tasks/save", {
            **gallery,
            "name": "常规相册",
            "targetDir": "/nas/pool0/u100/data/sibling",
        })["task"]["id"]
        self.assertTrue(self.svc._tasks[pending_id]["realtimeEnabled"])
        self.assertTrue(self.svc._tasks[sibling_id]["realtimeEnabled"])
        with mock.patch.object(self.svc, "_record_auto_trigger_block") as blocked:
            self.svc._handle_realtime_trigger(self.aid, frozenset({"micloud.gallery.sync"}))
            self.svc._enqueue_realtime_task(pending_id)
            blocked.assert_not_called()
        with self.svc._queue_cond:
            queued_ids = [j["taskId"] for j in self.svc._queue]
        self.assertIn(sibling_id, queued_ids)
        self.assertNotIn(pending_id, queued_ids)

        notif = self.svc._notif_id("x" * 120, "local_only")
        self.assertLessEqual(len(notif), 96)
        self.assertTrue(notif.endswith(":local-only"))

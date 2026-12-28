"""Gate and lifecycle tests for the injected offline-only rebuild provider."""
from __future__ import annotations

import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from tests.test_micloudbackup_backend import _isolated_micloud_fixture, mcb_app, auth, service


class FixtureProvider:
    def __init__(self):
        self.apply_calls = 0
        self.fail_commit = False
        self.applying = threading.Event()
        self.resume = threading.Event()
        self.resume.set()

    def preview(self, task, *, cancel, check_ownership):
        check_ownership(task["targetDir"])
        return SimpleNamespace(logical_root=task["targetDir"], complete=True, entries=(), issues=(), evidence=())

    def apply(self, task, plan, decisions, *, cancel, check_ownership, publish_config, commit_lock):
        self.apply_calls += 1
        self.applying.set()
        if not self.resume.wait(5):
            raise RuntimeError("fixture timed out")
        check_ownership(task["targetDir"])
        with commit_lock:
            publish_config(())
            if self.fail_commit:
                raise RuntimeError("fixture transaction failure")
        return SimpleNamespace(retained=(), verified=())


class RebuildTaskTests(unittest.TestCase):
    @staticmethod
    def _payload(aid):
        return {"name": "合成归档", "accountId": aid, "taskType": "drive", "driveScope": "all",
                "targetDir": "/nas/pool0/u100/data/archive", "schedule": "daily", "enabled": True}

    def _wait(self, svc, pid, expected):
        svc.rebuild.thread.join(timeout=5)
        state = mcb_app._dispatch_get(svc, "/api/tasks/rebuild/status", {"previewId": pid})
        self.assertEqual(state["state"], expected)
        return state

    def _preview(self, svc, payload):
        response = mcb_app._dispatch_post(svc, "/api/tasks/rebuild/preview", {"task": payload})
        pid = response["previewId"]
        self.assertTrue(self._wait(svc, pid, "ready")["complete"])
        return pid

    def test_normal_save_still_empty_and_default_capability_off(self):
        with _isolated_micloud_fixture(Mock) as (svc, _, data, aid):
            payload = self._payload(aid)
            root = data / "archive"
            root.mkdir()
            (root / "old.txt").write_text("kept")
            self.assertFalse(svc.get_tasks_state()["inPlaceRebuildAvailable"])
            with self.assertRaises(auth.MiCloudError):
                mcb_app._dispatch_post(svc, "/api/tasks/save", {**payload, "_rebuild_draft_id": "ignored"})
            with self.assertRaises(auth.MiCloudError) as got:
                mcb_app._dispatch_post(svc, "/api/tasks/rebuild/preview", {"task": payload})
            self.assertEqual(got.exception.code, "REBUILD_UNAVAILABLE")
            self.assertFalse(svc._tasks)
            self.assertEqual((root / "old.txt").read_text(), "kept")

    def test_preview_no_config_write_then_exclusive_confirmation_disabled_task(self):
        provider = FixtureProvider()
        with _isolated_micloud_fixture(Mock, rebuild_provider=provider) as (svc, _, data, aid):
            payload = self._payload(aid)
            root = data / "archive"
            root.mkdir()
            (root / "old.txt").write_text("kept")
            before = svc._config_path.read_bytes() if svc._config_path.exists() else None
            pid = self._preview(svc, payload)
            self.assertEqual(before, svc._config_path.read_bytes() if svc._config_path.exists() else None)
            self.assertFalse(svc._tasks)
            self.assertEqual(provider.apply_calls, 0)
            provider.resume.clear()
            try:
                mcb_app._dispatch_post(svc, "/api/tasks/rebuild/confirm", {"previewId": pid, "decisions": {}})
                self.assertTrue(provider.applying.wait(3))
                with self.assertRaises(auth.MiCloudError) as got:
                    svc.save_task({**payload, "taskType": "recorder", "targetDir": payload["targetDir"] + "/new"})
                self.assertEqual(got.exception.code, "TASK_DIR_CONFLICT")
                with self.assertRaises(auth.MiCloudError):
                    svc.delete_account(aid)
                with self.assertRaises(auth.MiCloudError):
                    svc.rebuild.confirm(pid, {})
                self.assertTrue(svc.defer_update()[0])
            finally:
                provider.resume.set()
            completed = self._wait(svc, pid, "completed")
            task = svc._tasks[completed["taskId"]]
            self.assertFalse(task["enabled"])
            self.assertEqual(task["schedule"], "manual")
            with self.assertRaises(auth.MiCloudError):
                svc.enqueue_task(task["id"])
            with self.assertRaises(auth.MiCloudError):
                svc.save_task({**payload, "id": task["id"]})
            self.assertEqual((root / "old.txt").read_text(), "kept")
            self.assertTrue(svc.close())
            restarted = service.MiCloudBackupService(
                svc.state_dir, svc.sandbox, start_realtime=False, start_scheduler=False,
            )
            try:
                self.assertFalse(restarted.get_tasks_state()["inPlaceRebuildAvailable"])
                self.assertTrue(restarted._tasks[task["id"]]["rebuildReviewRequired"])
                with self.assertRaises(auth.MiCloudError):
                    restarted.enqueue_task(task["id"])
            finally:
                restarted.close()

    def test_new_directory_claim_or_expired_preview_refuses_confirmation(self):
        provider = FixtureProvider()
        with _isolated_micloud_fixture(Mock, rebuild_provider=provider) as (svc, _, data, aid):
            payload = self._payload(aid)
            pid = self._preview(svc, payload)
            saved = svc.save_task({**payload, "name": "other", "targetDir": payload["targetDir"] + "/child"})
            with self.assertRaises(auth.MiCloudError) as got:
                svc.rebuild.confirm(pid, {})
            self.assertEqual(got.exception.code, "TASK_DIR_CONFLICT")
            svc.delete_task(saved["task"]["id"])
            svc.rebuild.record["deadline"] = 0
            with self.assertRaises(auth.MiCloudError) as got:
                svc.rebuild.confirm(pid, {})
            self.assertEqual(got.exception.code, "REBUILD_PREVIEW_EXPIRED")
            self.assertEqual(provider.apply_calls, 0)

    def test_cancel_and_failed_config_transaction_do_not_leave_published_task(self):
        provider = FixtureProvider()
        with _isolated_micloud_fixture(Mock, rebuild_provider=provider) as (svc, _, _, aid):
            payload = self._payload(aid)
            pid = self._preview(svc, payload)
            self.assertEqual(svc.rebuild.cancel(pid)["state"], "cancelled")
            with self.assertRaises(auth.MiCloudError):
                svc.rebuild.confirm(pid, {})
            pid = self._preview(svc, payload)
            provider.fail_commit = True
            svc.rebuild.confirm(pid, {})
            self._wait(svc, pid, "failed")
            self.assertFalse(svc._tasks)
            self.assertEqual(provider.apply_calls, 1)

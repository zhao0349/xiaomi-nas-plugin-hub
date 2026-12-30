"""Production activation and reservation lifecycle, with a controllable cloud boundary."""
from __future__ import annotations

import json
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.test_micloudbackup_rebuild_production_flow import RebuildWsgiMixin

from tests.test_micloudbackup_backend import _isolated_micloud_fixture, mcb_app, auth, service


class FixtureProvider:
    def __init__(self):
        self.entries = ()
        self.apply_calls = 0
        self.fail_commit = False
        self.applying = threading.Event()
        self.resume = threading.Event()
        self.resume.set()

    def preview(self, task, *, cancel, check_ownership):
        check_ownership(task["targetDir"])
        return SimpleNamespace(logical_root=task["targetDir"], complete=True, entries=self.entries, issues=(), evidence=())

    def apply(self, task, plan, decisions, *, cancel, check_ownership, publish_config, commit_lock):
        self.applied_decisions = decisions
        self.apply_calls += 1
        self.applying.set()
        if not self.resume.wait(5):
            raise RuntimeError("fixture timed out")
        check_ownership(task["targetDir"])
        with commit_lock:
            if self.fail_commit:
                publish_config(())
                raise RuntimeError("fixture transaction failure")
            self.book.commit_rebuild(task["id"], synced_items=[], before_commit=lambda: publish_config(()))
        return SimpleNamespace(retained=(), verified=())


class RebuildTaskTests(RebuildWsgiMixin, unittest.TestCase):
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
        if isinstance(svc.rebuild.provider, FixtureProvider):
            svc.rebuild.provider.book = svc._get_ledger(payload["accountId"])
        response = mcb_app._dispatch_post(svc, "/api/tasks/rebuild/preview", {"task": payload})
        pid = response["previewId"]
        self.assertTrue(self._wait(svc, pid, "ready")["complete"])
        return pid

    def test_default_production_rebuild_does_not_relax_normal_create(self):
        with _isolated_micloud_fixture(Mock) as (svc, _, data, aid):
            payload = self._payload(aid)
            root = data / "archive"
            root.mkdir()
            (root / "old.txt").write_text("kept")
            self.assertTrue(svc.get_tasks_state()["inPlaceRebuildAvailable"])
            with self.assertRaises(auth.MiCloudError):
                mcb_app._dispatch_post(svc, "/api/tasks/save", {**payload, "_rebuild_draft_id": "ignored"})
            self.assertFalse(svc._tasks)
            self.assertEqual((root / "old.txt").read_text(), "kept")

    def test_preview_no_config_write_then_exclusive_normal_scheduled_task(self):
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
            self.assertTrue(task["enabled"])
            self.assertEqual(task["schedule"], "daily")
            self.assertTrue(svc._get_ledger(aid).get_rebuild_committed(task["id"]))
            self.assertEqual((root / "old.txt").read_text(), "kept")
            self.assertTrue(svc.close())
            restarted = service.MiCloudBackupService(
                svc.state_dir, svc.sandbox, start_realtime=False, start_scheduler=False,
            )
            try:
                self.assertTrue(restarted.get_tasks_state()["inPlaceRebuildAvailable"])
                self.assertEqual(restarted._tasks[task["id"]]["schedule"], "daily")
                restarted.enqueue_task(task["id"])
            finally:
                restarted.close()

    def _rebuild_then_detach(self, svc, data, aid):
        root = data / "archive"
        root.mkdir()
        (root / "old.txt").write_text("kept")
        svc._accounts_meta["replacement"] = {"userId": "200", "nickname": "other", "status": "ok"}
        pid = self._preview(svc, self._payload(aid))
        svc.rebuild.confirm(pid, {})
        tid = self._wait(svc, pid, "completed")["taskId"]
        self.assertTrue(svc._get_ledger(aid).get_rebuild_committed(tid))
        svc.delete_account(aid, delete_tasks=False)
        return tid

    def test_retained_rebuilt_task_survives_restart_without_an_account_ledger(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy), _isolated_micloud_fixture(
                Mock, rebuild_provider=FixtureProvider(),
            ) as (svc, _, data, aid):
                tid = self._rebuild_then_detach(svc, data, aid)
                if legacy:  # Older configs kept the marker even after explicit detachment.
                    svc._tasks[tid]["rebuildCommittedTask"] = True
                    svc._save_config_locked()
                self.assertTrue(svc.close())
                restarted = service.MiCloudBackupService(svc.state_dir, svc.sandbox,
                                                          start_realtime=False, start_scheduler=False)
                try:
                    self.assertFalse(restarted._tasks[tid]["enabled"])
                    if not legacy:
                        self.assertNotIn("rebuildCommittedTask", restarted._tasks[tid])
                    with self.assertRaises(auth.MiCloudError) as got:
                        restarted.save_task(self._payload("replacement"))
                    self.assertEqual(got.exception.code, "TASK_DIR_CONFLICT")
                    self.assertFalse((restarted._ledgers_dir / f"{aid}.db").exists())
                    self.assertEqual((data / "archive" / "old.txt").read_text(), "kept")
                finally:
                    restarted.close()

    def test_rebind_retained_rebuilt_task_survives_restart_with_new_account(self):
        with _isolated_micloud_fixture(Mock, rebuild_provider=FixtureProvider()) as (svc, _, data, aid):
            tid = self._rebuild_then_detach(svc, data, aid)
            # A retained legacy task can also be edited before a restart.
            svc._tasks[tid]["rebuildCommittedTask"] = True
            payload = {**self._payload("replacement"), "id": tid}
            with self.assertRaises(auth.MiCloudError) as got:
                svc.save_task(payload)
            self.assertEqual(got.exception.code, "TASK_DIR_NOT_EMPTY")
            new_root = payload["targetDir"] + "-other"
            svc.save_task({**payload, "targetDir": new_root})
            self.assertTrue(svc.close())
            restarted = service.MiCloudBackupService(svc.state_dir, svc.sandbox,
                                                      start_realtime=False, start_scheduler=False)
            try:
                self.assertEqual(restarted._tasks[tid]["targetDir"], new_root)
                self.assertEqual(restarted._tasks[tid]["accountId"], "replacement")
                self.assertTrue(restarted.enqueue_task(tid)["queued"])
                self.assertFalse(restarted._get_ledger("replacement").get_rebuild_committed(tid))
                self.assertEqual((data / "archive" / "old.txt").read_text(), "kept")
            finally:
                restarted.close()

    def test_interrupted_config_without_sqlite_receipt_never_starts(self):
        with _isolated_micloud_fixture(Mock) as (svc, _, data, aid):
            saved = svc.save_task(self._payload(aid))["task"]["id"]
            with svc._lock:
                svc._tasks[saved]["rebuildCommittedTask"] = True
                svc._save_config_locked()
            self.assertTrue(svc.close())
            restarted = service.MiCloudBackupService(svc.state_dir, svc.sandbox,
                                                      start_realtime=False, start_scheduler=False)
            try:
                self.assertNotIn(saved, restarted._tasks)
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

    def test_two_large_batch_groups_and_sparse_overrides_fit_in_one_confirm(self):
        provider = FixtureProvider()
        provider.entries = tuple(SimpleNamespace(rel_path="照片归档/" * 5 + str(i), reason="", cloud=None, local=True,
                                                  status="different" if i % 2 else "unknown") for i in range(2400))
        with _isolated_micloud_fixture(Mock, rebuild_provider=provider) as (svc, _, _, aid):
            self.app = mcb_app.create_application(svc)
            pid = self._preview(svc, self._payload(aid))
            paths = [e.rel_path for e in provider.entries]
            defaults = {"different:keep_cloud,keep_local,keep_both": "keep_both", "unknown:keep_local": "keep_local"}
            payload = {"previewId": pid, "decisions": {paths[1]: "keep_cloud"}, "groupDefaults": defaults}
            # The old single wildcard requires long per-path exceptions in at least one group.
            old = {k: "keep_local" for k in paths[::2]}
            self.request("tasks/rebuild/confirm", {"previewId": pid, "decisions": {"*": "keep_both", **old}}, status=413)
            self.request("tasks/rebuild/confirm", {**payload, "groupDefaults": {**defaults, "unknown:keep_local": "keep_cloud"}}, status=400)
            self.assertEqual(self.request("tasks/rebuild/status", previewId=pid)["state"], "ready")
            self.request("tasks/rebuild/confirm", payload)
            self._wait(svc, pid, "completed")
            self.assertEqual(provider.applied_decisions, {path: ("keep_cloud" if i == 1 else "keep_both" if i % 2 else "keep_local")
                                                         for i, path in enumerate(paths)})

    def test_failed_config_rollback_reports_recovery_before_retry(self):
        provider = FixtureProvider()
        provider.fail_commit = True
        with _isolated_micloud_fixture(Mock, rebuild_provider=provider) as (svc, _, _, aid):
            pid = self._preview(svc, self._payload(aid))
            save = svc._save_config_locked

            def fail_removal():
                if not svc._tasks:
                    raise OSError("cannot save rollback")
                save()

            with patch.object(svc, "_save_config_locked", fail_removal):
                svc.rebuild.confirm(pid, {})
                failed = self._wait(svc, pid, "failed")
            self.assertEqual(failed["errorCode"], "REBUILD_CONFIG_ROLLBACK_FAILED")
            self.assertIn("请勿重复创建", failed["error"])
            self.assertFalse(svc.get_tasks_state()["tasks"])
            self.assertTrue(json.loads(svc._config_path.read_text())["tasks"])
            self.assertTrue(svc.close())
            restarted = service.MiCloudBackupService(svc.state_dir, svc.sandbox, start_realtime=False, start_scheduler=False)
            try:
                self.assertFalse(restarted.get_tasks_state()["tasks"])
                self.assertFalse(json.loads(restarted._config_path.read_text())["tasks"])
            finally:
                restarted.close()

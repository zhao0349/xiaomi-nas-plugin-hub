"""Exercise the installed app's rebuild and ordinary sync paths; fake only cloud I/O."""
from contextlib import ExitStack
import hashlib
import io
import json
import socket
import threading
import unittest
from unittest import mock
from urllib.parse import urlencode

from tests.test_micloudbackup_backend import _isolated_micloud_fixture, mcb_app, service


class RecorderCloud:
    def __init__(self):
        self.contents = b"synthetic recording for rebuild\n"
        self.items = {"r1": "memo.m4a"}
        self.fail_list = False
        self.list_calls = 0
        self.downloads = 0
        self.listing = threading.Event()
        self.resume_listing = threading.Event()
        self.resume_listing.set()

    def get_json(self, path, **_kwargs):
        if path.startswith("/sfs/ns/recorder/dir/0/list?"):
            self.list_calls += 1
            self.listing.set()
            if not self.resume_listing.wait(5):
                raise AssertionError("offline fixture timed out")
            if self.fail_list:
                return 503, {}
            return 200, {"code": 0, "data": {"list": [{
                "id": iid, "name": name + "_30_0_1796866300000_1796866335000",
                "sha1": hashlib.sha1(self.contents).hexdigest(), "size": len(self.contents), "ver": "1",
            } for iid, name in self.items.items()]}}
        if any(path.startswith(f"/sfs/ns/recorder/file/{iid}/block/storage?") for iid in self.items):
            return 200, {"code": 0, "data": {"kss": {"blocks": [{
                "urls": ["mock://recording"], "size": len(self.contents),
                "sha1": hashlib.sha1(self.contents).hexdigest(),
            }]}}}
        raise AssertionError(f"unexpected cloud request: {path.split('?')[0]}")

    def open_download_stream(self, url, **_kwargs):
        if url != "mock://recording":
            raise AssertionError("Unexpected offline stream")
        self.downloads += 1
        return io.BytesIO(self.contents)

    def send_auto_renewal(self):
        return True

    def close(self):
        pass


class RebuildWsgiMixin:
    def request(self, route, body=None, *, status=200, raw=False, **query):
        buf = json.dumps(body).encode() if body is not None else b""
        seen = []
        chunks = self.app({"REMOTE_USER": "u100", "PATH_INFO": "/api/" + route,
                           "REQUEST_METHOD": "POST" if body is not None else "GET",
                           "CONTENT_TYPE": "application/json", "CONTENT_LENGTH": str(len(buf)),
                           "wsgi.input": io.BytesIO(buf), "QUERY_STRING": urlencode(query)},
                          lambda text, headers: seen.append(int(text.split()[0])))
        try:
            reply_bytes = b"".join(chunks)
        finally:
            close = getattr(chunks, "close", None)
            if close:
                close()
        reply = reply_bytes if raw else json.loads(reply_bytes)
        self.assertEqual(seen, [status], reply)
        return reply

    def wait_run(self, task_id, *states):
        self.assertTrue(self.svc.run_next_job_sync())
        run = self.svc.list_runs(task_id=task_id, limit=1)[0]
        if states:
            self.assertIn(run["status"], states, run)
        return run

    def task_view(self, tid):
        return next(t for t in self.request("tasks")["tasks"] if t["id"] == tid)

    def start_rebuild(self, payload, *states):
        started = self.request("tasks/rebuild/start", payload)
        tid = started["taskId"]
        self.assertTrue(started["queued"])
        self.assertEqual(started["mode"], "rebuild_sync")
        self.assertTrue(self.task_view(tid)["rebuildPending"])
        run = self.wait_run(tid, *(states or ("succeeded", "partial")))
        return tid, run

    def conflicts(self, tid):
        return [item for item in self.request("tasks/failed", taskId=tid)["items"] if item.get("isRebuildConflict")]

    def resolve(self, tid, action, overrides=None):
        actions = [dict(itemId=item["itemId"], action=(overrides or {}).get(item["itemId"], action))
                   for item in self.conflicts(tid)]
        if actions:
            self.request("tasks/resolve-conflicts", {"taskId": tid, "actions": actions})
            self.wait_run(tid, "succeeded", "partial")
        return tid

    def rebuild(self, payload, action=None):
        tid, _ = self.start_rebuild(payload)
        if action:
            self.resolve(tid, action)
        return tid


class ProductionRebuildFlow(RebuildWsgiMixin, unittest.TestCase):
    def setUp(self):
        resources = ExitStack()
        self.addCleanup(resources.close)
        self.cloud = RecorderCloud()
        resources.enter_context(mock.patch.object(socket.socket, "connect", side_effect=AssertionError("offline only")))
        resources.enter_context(mock.patch.object(socket.socket, "connect_ex", side_effect=AssertionError("offline only")))
        self.svc, _, self.data, aid = resources.enter_context(_isolated_micloud_fixture(lambda *_: self.cloud))
        self.app = mcb_app.create_application(self.svc)
        self.task = {"name": "录音归档", "accountId": aid, "taskType": "recorder",
                     "targetDir": "/nas/pool0/u100/data/archive", "dirPreset": "flat",
                     "selectedCategories": ["recorder"], "enabled": True, "schedule": "6h",
                     "metadataSidecar": False, "audioTagBackfillMp3": False}
        self.root = self.data / "archive"
        self.root.mkdir()
        (self.root / "memo.m4a").write_bytes(self.cloud.contents)
        (self.root / "user.txt").write_bytes(b"not from Xiaomi")

    def test_http_start_background_report_and_next_normal_backup(self):
        self.assertEqual(self.request("tasks/save", {**self.task, "allowRebuild": True}, status=409)["errorCode"],
                         "TASK_DIR_NOT_EMPTY")
        self.assertTrue(self.request("tasks")["inPlaceRebuildAvailable"])
        notices = {}
        notifier = mock.Mock()
        notifier.upsert.side_effect = lambda key, **fields: notices.update({key: fields})
        notifier.remove.side_effect = lambda key: notices.pop(key, None)
        self.svc._notifier = notifier
        # Queue activation must be immediate and must not do any cloud or file scan.
        self.cloud.resume_listing.clear()
        started = self.request("tasks/rebuild/start", self.task)
        tid = started["taskId"]
        self.assertEqual(self.cloud.list_calls, 0)
        self.assertTrue(started["queued"])
        task = self.task_view(tid)
        self.assertTrue(task["rebuildPending"])
        self.assertEqual((task["enabled"], task["schedule"]), (True, "6h"))
        self.assertFalse(task.get("blockedCode"))
        worker = threading.Thread(target=self.svc.run_next_job_sync)
        worker.start()
        try:
            self.assertTrue(self.cloud.listing.wait(3))
            view = self.task_view(tid)
            self.assertTrue(view["progress"], view)
            self.assertEqual(self.request("tasks")["queue"]["activeTaskId"], tid)
        finally:
            self.cloud.resume_listing.set()
            worker.join(10)
        self.assertFalse(worker.is_alive())
        self.assertFalse(self.task_view(tid).get("rebuildPending"))
        run = self.svc.list_runs(task_id=tid, limit=1)[0]
        self.assertEqual(run["status"], "succeeded", run)
        report = run["localOnlyReportPath"]
        self.assertTrue(report.startswith(self.task["targetDir"] + "/_history/rebuild-local-only-"), report)
        self.assertEqual(self.request("tasks/rebuild-report", raw=True, taskId=tid, runId=run["runId"]).decode().splitlines(),
                         [self.task["targetDir"] + "/user.txt"])
        row = self.svc._get_ledger(self.task["accountId"]).get_synced_item(tid, "r1")
        self.assertEqual(row["diskSha1"], hashlib.sha1(self.cloud.contents).hexdigest())
        before = self.cloud.list_calls
        self.request("tasks/run", {"taskId": tid})
        run = self.wait_run(tid, "succeeded")
        self.assertEqual(run["downloadedCount"], 0, run)
        self.assertGreater(self.cloud.list_calls, before)
        self.assertEqual((self.root / "user.txt").read_bytes(), b"not from Xiaomi")
        self.assertEqual((self.root / "memo.m4a").read_bytes(), self.cloud.contents)

        self.assertTrue(any(report in n.get("detail", "") for n in notices.values()))
        self.request("tasks/delete", {"taskId": tid})
        self.assertFalse(notices)
        self.assertEqual((self.root / "user.txt").read_bytes(), b"not from Xiaomi")

    def test_save_and_rebuild_never_turn_invalid_limits_into_valid_settings(self):
        for task_type, key, bad_values, error in (
            ("contact", "contactSnapshotRetention", (1.5, -1, 366), "TASK_INVALID_RETENTION"),
            ("recorder", "speedLimitKBps", (0.5, 100.75, True, 1048577), "TASK_INVALID_SPEED"),
        ):
            for value in bad_values:
                task = {**self.task, "taskType": task_type, key: value}
                for route in ("tasks/save", "tasks/rebuild/start"):
                    with self.subTest(route=route, option=key, value=value):
                        self.assertEqual(self.request(route, task, status=400)["errorCode"], error)
        self.assertFalse(self.request("tasks")["tasks"])
        self.task["speedLimitKBps"] = 513
        tid, _ = self.start_rebuild(self.task)
        self.assertEqual(self.task_view(tid)["speedLimitKBps"], 513)
        self.request("tasks/save", {**self.task, "id": tid, "speedLimitKBps": 0})
        self.assertEqual(self.task_view(tid)["speedLimitKBps"], 0)

    def test_incomplete_cloud_scan_retains_task_and_restarts_in_rebuild_mode(self):
        self.cloud.fail_list = True
        tid, _ = self.start_rebuild(self.task, "failed", "partial")
        self.assertTrue(self.task_view(tid)["rebuildPending"])
        self.assertEqual((self.root / "memo.m4a").read_bytes(), self.cloud.contents)
        self.assertEqual((self.root / "user.txt").read_bytes(), b"not from Xiaomi")
        self.svc._save_secrets_locked()
        self.assertTrue(self.svc.close())
        reopened = service.MiCloudBackupService(self.svc.state_dir, self.svc.sandbox,
            client_factory=lambda *_: self.cloud, start_scheduler=False, start_realtime=False)
        self.addCleanup(reopened.close)
        self.svc, self.app = reopened, mcb_app.create_application(reopened)
        self.cloud.fail_list = False
        self.assertIn(tid, self.request("tasks")["queue"]["queuedTaskIds"])
        run = self.request("tasks/run", {"taskId": tid})
        self.assertEqual(run.get("queuedMode", run.get("mode")), "rebuild_sync")
        self.wait_run(tid, "succeeded")
        self.assertFalse(self.task_view(tid).get("rebuildPending"))

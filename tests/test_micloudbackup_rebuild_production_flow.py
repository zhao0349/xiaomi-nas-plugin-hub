"""Exercise the installed app's rebuild and ordinary sync paths; fake only cloud I/O."""
from contextlib import ExitStack
import hashlib
import io
import json
import socket
import unittest
from unittest import mock
from urllib.parse import urlencode

from tests.test_micloudbackup_backend import _isolated_micloud_fixture, mcb_app


class RecorderCloud:
    def __init__(self):
        self.contents = b"synthetic recording for rebuild\n"
        self.fail_list = False
        self.list_calls = 0

    def get_json(self, path, **_kwargs):
        if path.startswith("/sfs/ns/recorder/dir/0/list?"):
            self.list_calls += 1
            if self.fail_list:
                return 503, {}
            return 200, {"code": 0, "data": {"list": [{
                "id": "r1", "name": "memo.m4a_30_0_1796866300000_1796866335000",
                "sha1": hashlib.sha1(self.contents).hexdigest(), "size": len(self.contents), "ver": "1",
            }]}}
        raise AssertionError(f"unexpected cloud request: {path.split('?')[0]}")

    def send_auto_renewal(self):
        return True

    def close(self):
        pass


class RebuildWsgiMixin:
    def request(self, route, body=None, *, status=200, **query):
        buf = json.dumps(body).encode() if body is not None else b""
        seen = []
        chunks = self.app({"REMOTE_USER": "u100", "PATH_INFO": "/api/" + route,
                           "REQUEST_METHOD": "POST" if body is not None else "GET",
                           "CONTENT_TYPE": "application/json", "CONTENT_LENGTH": str(len(buf)),
                           "wsgi.input": io.BytesIO(buf), "QUERY_STRING": urlencode(query)},
                          lambda text, headers: seen.append(int(text.split()[0])))
        reply = json.loads(b"".join(chunks))
        self.assertEqual(seen, [status], reply)
        return reply

    def wait(self, preview_id, state):
        self.svc.rebuild.thread.join(timeout=10)
        result = self.request("tasks/rebuild/status", previewId=preview_id)
        self.assertEqual(result["state"], state, result)
        return result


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

    def preview(self):
        return self.request("tasks/rebuild/preview", {"task": self.task})["previewId"]

    def test_http_preview_commit_and_next_normal_backup(self):
        self.assertEqual(self.request("tasks/save", {**self.task, "allowRebuild": True}, status=409)["errorCode"],
                         "TASK_DIR_NOT_EMPTY")
        self.assertTrue(self.request("tasks")["inPlaceRebuildAvailable"])
        preview = self.preview()
        result = self.wait(preview, "ready")
        self.assertTrue(result["complete"])
        self.assertEqual({e["relPath"]: e["status"] for e in result["entries"]},
                         {"memo.m4a": "identical", "user.txt": "local_only"})
        self.assertEqual(self.request("tasks")["tasks"], [])
        self.request("tasks/rebuild/confirm", {"previewId": preview, "decisions": {}})
        tid = self.wait(preview, "completed")["taskId"]
        task, = self.request("tasks")["tasks"]
        self.assertEqual((task["id"], task["enabled"], task["schedule"]), (tid, True, "6h"))
        self.assertFalse(task.get("blockedCode"))
        row = self.svc._get_ledger(self.task["accountId"]).get_synced_item(tid, "r1")
        self.assertEqual(row["diskSha1"], hashlib.sha1(self.cloud.contents).hexdigest())
        before = self.cloud.list_calls
        self.request("tasks/run", {"taskId": tid})
        self.assertTrue(self.svc.run_next_job_sync())
        run = self.svc.list_runs(task_id=tid, limit=1)[0]
        self.assertEqual(run["status"], "succeeded", run)
        self.assertEqual(run["downloadedCount"], 0, run)
        self.assertGreater(self.cloud.list_calls, before)
        self.assertEqual((self.root / "user.txt").read_bytes(), b"not from Xiaomi")
        self.assertEqual((self.root / "memo.m4a").read_bytes(), self.cloud.contents)

    def test_save_and_rebuild_never_turn_invalid_limits_into_valid_settings(self):
        for task_type, key, bad_values, error in (
            ("contact", "contactSnapshotRetention", (1.5, -1, 366), "TASK_INVALID_RETENTION"),
            ("recorder", "speedLimitKBps", (0.5, 100.75, True, 1048577), "TASK_INVALID_SPEED"),
        ):
            for value in bad_values:
                task = {**self.task, "taskType": task_type, key: value}
                for route, body in (("tasks/save", task), ("tasks/rebuild/preview", {"task": task})):
                    with self.subTest(route=route, option=key, value=value):
                        self.assertEqual(self.request(route, body, status=400)["errorCode"], error)
        self.assertFalse(self.request("tasks")["tasks"])
        # 512 is the UI steppers' increment, not a protocol granularity.
        self.task["speedLimitKBps"] = 513
        preview = self.preview()
        self.wait(preview, "ready")
        self.request("tasks/rebuild/confirm", {"previewId": preview, "decisions": {}})
        self.wait(preview, "completed")
        saved, = self.request("tasks")["tasks"]
        self.assertEqual(saved["speedLimitKBps"], 513)
        self.request("tasks/save", {**self.task, "id": saved["id"], "speedLimitKBps": 0})
        updated, = self.request("tasks")["tasks"]
        self.assertEqual(updated["speedLimitKBps"], 0)

    def test_cloud_failure_does_not_create_task_or_modify_backup(self):
        self.cloud.fail_list = True
        self.wait(self.preview(), "failed")
        self.assertEqual(self.request("tasks")["tasks"], [])
        self.assertEqual((self.root / "memo.m4a").read_bytes(), self.cloud.contents)
        self.assertEqual((self.root / "user.txt").read_bytes(), b"not from Xiaomi")

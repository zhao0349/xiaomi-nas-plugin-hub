#!/usr/bin/env python3
"""Run the real rebuild HTTP/service/ledger flow entirely on synthetic offline data.

No server, socket, real cloud adapter, system-owned path, or account is used.
Run from the Hub source tree: python -B scripts/demo_micloud_rebuild.py
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import time
import unittest
from unittest import mock
from urllib.parse import urlencode

# This is a standalone process, not a way to attach an offline provider to
# an installed service. Refuse a managed runtime environment.
if os.environ.get("XMHUB_PLUGIN_ID"):
    raise SystemExit("请在独立开发环境运行离线样板，不要在安装后的插件服务内执行。")

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "adapters" / "micloudbackup" / "runtime" / "backend"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(BACKEND))

from app import create_application
from hub.security import DataPoolSandbox
import rebuild
from rebuild import CloudEntry, STREAM_CHUNK_BYTES
from rebuild_provider import ManifestSnapshot, OfflineRebuildProvider
from service import MiCloudBackupService


def sha1(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


class RepeatingSource:
    """Generate a large item without creating an equally large bytes object."""

    def __init__(self, byte: bytes, size: int):
        assert len(byte) == 1
        self.byte = byte
        self.remaining = size
        self.requests = []

    def read(self, n: int = -1) -> bytes:
        self.requests.append(n)
        if n < 0 or n > STREAM_CHUNK_BYTES:
            raise AssertionError("Rebuild must read a bounded chunk")
        count = min(n, self.remaining)
        self.remaining -= count
        return self.byte * count

    def digest(self) -> str:
        digest = hashlib.sha1()
        remaining = self.remaining
        while remaining:
            size = min(remaining, STREAM_CHUNK_BYTES)
            digest.update(self.byte * size)
            remaining -= size
        return digest.hexdigest()


def disk_sha1(path: Path) -> str:
    with path.open("rb") as f:
        digest = hashlib.sha1()
        while chunk := f.read(STREAM_CHUNK_BYTES):
            digest.update(chunk)
        return digest.hexdigest()


class SyntheticCloud:
    """Only server-injected manifest & bounded stream functions are available."""

    def __init__(self):
        self.entries: dict[str, CloudEntry] = {}
        self.sources: dict[str, tuple[bytes, int | None]] = {}
        self.metadata: dict[str, dict] = {}
        self.complete = True
        self.fetches: list[str] = []
        self.read_requests: list[int] = []

    def file(self, item: str, path: str, data: bytes, *, digest_known: bool = True):
        self.sources[item] = (data, None)
        self.entries[item] = CloudEntry(item, path, size=len(data), sha1=sha1(data) if digest_known else None)
        self.metadata[item] = {"albumId": "recorder", "dateTakenMs": 0, "mediaType": "audio"}

    def large(self, item: str, path: str, *, size: int):
        source = RepeatingSource(b"x", size)
        self.sources[item] = (b"x", size)
        self.entries[item] = CloudEntry(item, path, size=size, sha1=source.digest())
        self.metadata[item] = {"albumId": "recorder", "dateTakenMs": 0, "mediaType": "audio"}

    def manifest(self, task, *, drive_segments=()):
        # Do not infer identity or layout from a filename here. This fixture
        # acts only as a known synthetic, complete cloud listing.
        return ManifestSnapshot(tuple(self.entries.values()), self.complete, self.metadata, ())

    @contextlib.contextmanager
    def fetch(self, task, entry, *, metadata, cancel):
        assert not cancel.is_set()
        self.fetches.append(entry.item_id)
        data, size = self.sources[entry.item_id]
        if size is None:
            with io.BytesIO(data) as source:
                yield source
        else:
            source = RepeatingSource(data, size)
            try:
                yield source
            finally:
                self.read_requests.extend(source.requests)


class OfflineFlow(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="micloud-rebuild-demo-")))
        self.pool = root / "pool"
        self.data = self.pool / "u100" / "data"
        self.backup = self.data / "backup"
        self.backup.mkdir(parents=True)
        self.state_dir = root / "state"
        self.cloud = SyntheticCloud()
        self.prepare_download = None
        self.task = {
            "name": "离线录音备份",
            "accountId": "fixture",
            "taskType": "recorder",
            "targetDir": "/nas/pool0/u100/data/backup",
            "dirPreset": "flat",
            "audioTagBackfillMp3": True,
            "selectedCategories": ["recorder"],
            "schedule": "manual",
            "enabled": False,
        }
        self.enterContext(mock.patch.object(socket.socket, "connect", side_effect=AssertionError("Offline fixture must not connect")))
        self.enterContext(mock.patch.object(socket.socket, "connect_ex", side_effect=AssertionError("Offline fixture must not connect")))
        self.enterContext(mock.patch.object(socket, "create_connection", side_effect=AssertionError("Offline fixture must not connect")))
        self.sandbox = DataPoolSandbox(self.pool, "u100", require_ready=True, require_mount=False)
        self.open_service()

    def open_service(self):
        def forbidden_client(*_args, **_kwargs):
            raise AssertionError("No real Xiaomi Cloud client may be constructed in the fixture")
        self.svc = MiCloudBackupService(self.state_dir, self.sandbox, client_factory=forbidden_client,
                                        start_scheduler=False, start_realtime=False)
        self.addCleanup(self.svc.close)
        self.svc._accounts_meta["fixture"] = {"userId": "100", "nickname": "合成账号", "status": "ok"}
        self.svc._sessions["fixture"] = {"userId": "100", "deviceId": "fixture", "cloudCookies": {"serviceToken": "fixture"}}
        # Opening an existing ledger can repair an interrupted run or migrate
        # its schema. Do this before measuring the preview's read-only behavior.
        self.svc._get_ledger("fixture")
        self.app = create_application(self.svc)

    def restart_fixture(self):
        self.assertTrue(self.svc.close())
        self.open_service()
        self.enable_fixture_provider()

    def request(self, route: str, body=None, *, query=None, expected=None):
        payload = json.dumps(body or {}, ensure_ascii=False).encode("utf-8")
        status = []
        environ = {
            "REMOTE_USER": "u100",
            "REQUEST_METHOD": "GET" if body is None else "POST",
            "PATH_INFO": route,
            "QUERY_STRING": urlencode(query or {}),
            "CONTENT_TYPE": "application/json",
            "CONTENT_LENGTH": str(len(payload)),
            "wsgi.input": io.BytesIO(payload),
        }
        response = self.app(environ, lambda value, _: status.append(int(value.split()[0])))
        result = json.loads(b"".join(response))
        if expected is None:
            self.assertEqual(status, [200], result)
            self.assertTrue(result["ok"], result)
        else:
            self.assertIn(status[0], expected, result)
            self.assertFalse(result["ok"], result)
        return result

    def enable_fixture_provider(self):
        self.assertFalse(self.request("/api/tasks")["inPlaceRebuildAvailable"])
        self.request("/api/tasks/rebuild/preview", {"task": self.task}, expected={409})
        self.svc.rebuild.provider = OfflineRebuildProvider(
            self.svc.sandbox, get_ledger=self.svc._get_ledger,
            manifest=self.cloud.manifest, fetch=self.cloud.fetch,
            prepare_download=self.prepare_download,
        )
        self.assertTrue(self.request("/api/tasks")["inPlaceRebuildAvailable"])

    def write(self, name, content):
        p = self.backup / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)
        return p

    def snapshot(self):
        return {p.relative_to(self.backup).as_posix(): disk_sha1(p) for p in self.backup.rglob("*") if p.is_file()}

    def state_snapshot(self, *account_ids):
        config = self.state_dir / "config.json"
        books = {}
        for account in account_ids:
            book = self.svc._get_ledger(account)
            with book._lock:
                books[account] = hashlib.sha256("\n".join(book._conn.iterdump()).encode()).hexdigest()
        return (config.read_bytes() if config.exists() else None, books)

    def wait(self, preview_id, wanted):
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            data = self.request("/api/tasks/rebuild/status", query={"previewId": preview_id})
            if data["state"] in wanted:
                return data
            if data["state"] in ("ready", "failed", "cancelled", "completed", "expired"):
                self.fail(f"Unexpected rebuild result: {data}")
            time.sleep(0.01)
        self.fail("Offline rebuild timed out")

    def preview(self, task=None):
        response = self.request("/api/tasks/rebuild/preview", {"task": task or self.task})
        return self.wait(response["previewId"], {"ready"})

    def confirm(self, preview, decisions, wanted="completed"):
        self.request("/api/tasks/rebuild/confirm", {"previewId": preview["previewId"], "decisions": decisions})
        return self.wait(preview["previewId"], {wanted})

    def cancel_preview(self, preview):
        self.request("/api/tasks/rebuild/cancel", {"previewId": preview["previewId"]})
        self.wait(preview["previewId"], {"cancelled"})

    def seed_old_backup(self):
        # Create the actual old task through the ordinary HTTP route while the
        # directory is empty. Inject verified synthetic rows as a stand-in for
        # previously successful backup downloads. Then use the actual delete
        # route so any evidence must survive real task deletion.
        old_id = self.request("/api/tasks/save", self.task)["task"]["id"]
        book = self.svc._get_ledger("fixture")
        raw, tagged = b"synthetic-source-recording", b"synthetic-source-recording+local-tag"
        self.cloud.file("tagged", "补写标签.mp3", raw)
        self.cloud.file("same", "未修改.mp3", b"unchanged")
        for item, filename, cloud_bytes, disk_bytes in (
            ("tagged", "补写标签.mp3", raw, tagged),
            ("same", "未修改.mp3", b"unchanged", b"unchanged"),
        ):
            self.write(filename, disk_bytes)
            book.record_synced_item(task_id=old_id, item_id=item, album_id="recorder",
                                    is_shared=False, file_name=filename, rel_path=filename,
                                    size_bytes=len(disk_bytes), sha1=sha1(cloud_bytes),
                                    disk_sha1=sha1(disk_bytes), date_taken_ms=0)
        self.request("/api/tasks/delete", {"taskId": old_id})
        self.assertEqual(book.iter_synced_items(old_id), [])
        self.assertEqual(self.request("/api/tasks")["tasks"], [])
        return raw, tagged

    @staticmethod
    def entries(preview):
        return {row["relPath"]: row for row in preview["entries"]}

    def test_old_evidence_three_choices_and_large_bounded_stream(self):
        """Scanning is read-only; the new book contains only verified results."""
        self.enable_fixture_provider()
        raw, tagged = self.seed_old_backup()
        self.restart_fixture()  # evidence must survive reopening the real SQLite store
        for item, name in (("cloud", "保留云端.mp3"), ("local", "保留本地.mp3"), ("both", "保留两者.mp3")):
            self.write(name, ("old-" + item).encode())
            self.cloud.file(item, name, ("cloud-" + item).encode())
        self.write("本地独有.txt", b"private-local-fixture")
        self.cloud.large("large", "大文件.mp3", size=4 * STREAM_CHUNK_BYTES + 17)
        before = self.snapshot()
        self.request("/api/tasks/save", self.task, expected={400, 409})
        # Same item ID and path but incompatible selection cannot reuse old
        # evidence. Even in this intentionally identical fake manifest, the
        # backfilled file must remain a conflict.
        mismatch = self.preview(dict(self.task, selectedCategories=["fm"]))
        self.assertEqual(self.entries(mismatch)["补写标签.mp3"]["status"], "different")
        self.cancel_preview(mismatch)
        self.svc._accounts_meta["other-fixture"] = {"userId": "101", "nickname": "另一合成账号", "status": "ok"}
        self.svc._sessions["other-fixture"] = {"userId": "101", "deviceId": "fixture", "cloudCookies": {"serviceToken": "fixture"}}
        self.svc._get_ledger("other-fixture")
        state_before = self.state_snapshot("fixture", "other-fixture")
        other = self.preview(dict(self.task, accountId="other-fixture"))
        self.assertEqual(self.entries(other)["补写标签.mp3"]["status"], "different")
        self.cancel_preview(other)
        preview = self.preview()
        states = self.entries(preview)
        self.assertTrue(preview["complete"], preview)
        self.assertEqual(states["补写标签.mp3"]["status"], "identical")
        self.assertEqual(states["未修改.mp3"]["status"], "identical")
        self.assertEqual(states["本地独有.txt"]["status"], "local_only")
        self.assertEqual(states["大文件.mp3"]["status"], "cloud_only")
        self.assertEqual(before, self.snapshot())
        self.assertEqual(state_before, self.state_snapshot("fixture", "other-fixture"))
        self.assertEqual(self.request("/api/tasks")["tasks"], [])
        self.assertEqual(self.cloud.fetches, [])
        result = self.confirm(preview, {"*": "keep_both", "保留云端.mp3": "keep_cloud", "保留本地.mp3": "keep_local"})
        tid = result["taskId"]
        tasks = self.request("/api/tasks")["tasks"]
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["id"], tid)
        self.assertFalse(tasks[0]["enabled"])
        self.request("/api/tasks/run", {"taskId": tid}, expected={400, 409})
        self.assertEqual((self.backup / "补写标签.mp3").read_bytes(), tagged)
        self.assertEqual((self.backup / "保留云端.mp3").read_bytes(), b"cloud-cloud")
        self.assertEqual((self.backup / "保留本地.mp3").read_bytes(), b"old-local")
        self.assertEqual((self.backup / "保留两者.mp3").read_bytes(), b"old-both")
        self.assertEqual((self.backup / "本地独有.txt").read_bytes(), b"private-local-fixture")
        self.assertEqual(disk_sha1(self.backup / "大文件.mp3"), self.cloud.entries["large"].sha1)
        self.assertGreater(len(self.cloud.read_requests), 2)
        self.assertTrue(all(0 <= n <= STREAM_CHUNK_BYTES for n in self.cloud.read_requests))
        rows = {r["itemId"]: r for r in self.svc._get_ledger("fixture").iter_synced_items(tid)}
        self.assertNotIn("local", rows)
        self.assertEqual(rows["tagged"]["sha1"], sha1(raw))
        self.assertEqual(rows["tagged"]["diskSha1"], sha1(tagged))
        self.assertEqual((self.backup / rows["both"]["relPath"]).read_bytes(), b"cloud-both")
        self.assertNotIn("tagged", self.cloud.fetches)
        self.assertNotIn("same", self.cloud.fetches)
        self.assertNotIn("local", self.cloud.fetches)
        self.assertIn(sha1(b"old-cloud"), self.snapshot().values())  # old content protected

    def test_drift_incomplete_and_unknown_are_not_verified(self):
        self.enable_fixture_provider()
        self.cloud.file("item", "same.mp3", b"cloud")
        owner_id = self.request("/api/tasks/save", self.task)["task"]["id"]
        self.request("/api/tasks/rebuild/preview", {"task": self.task}, expected={400, 409})
        self.request("/api/tasks/delete", {"taskId": owner_id})
        self.write("same.mp3", b"local")
        preview = self.preview()
        self.write("same.mp3", b"changed after scan")
        self.confirm(preview, {"*": "keep_cloud"}, wanted="failed")
        self.assertEqual((self.backup / "same.mp3").read_bytes(), b"changed after scan")
        self.assertEqual(self.cloud.fetches, [])
        self.assertEqual(self.request("/api/tasks")["tasks"], [])
        preview = self.preview()
        self.cloud.file("item", "same.mp3", b"changed cloud version")
        self.confirm(preview, {"*": "keep_cloud"}, wanted="failed")
        self.assertEqual((self.backup / "same.mp3").read_bytes(), b"changed after scan")
        self.assertEqual(self.cloud.fetches, [])
        self.cloud.complete = False
        incomplete = self.preview()
        self.assertFalse(incomplete["complete"])
        self.request("/api/tasks/rebuild/confirm", {"previewId": incomplete["previewId"], "decisions": {"*": "keep_cloud"}}, expected={400, 409})
        self.cancel_preview(incomplete)
        self.cloud.complete = True
        self.cloud.entries.clear()
        self.cloud.sources.clear()
        self.cloud.metadata.clear()
        self.cloud.file("structured", "archive.json", b'{"example": 1}', digest_known=False)
        self.write("archive.json", b'{"example": 2}')
        structured = self.preview(dict(self.task, taskType="contact", name="合成结构化归档"))
        self.assertEqual(self.entries(structured)["archive.json"]["status"], "unknown")
        self.assertNotEqual(self.entries(structured)["archive.json"]["status"], "identical")
        self.cancel_preview(structured)
        self.assertEqual(self.request("/api/tasks")["tasks"], [])

    def test_bad_stream_and_unreadable_local_never_enter_ledger(self):
        self.enable_fixture_provider()
        self.write("conflict.mp3", b"old")
        self.cloud.file("conflict", "conflict.mp3", b"cloud")
        actual_inspect = rebuild._inspect
        def unreadable(path, rel, **kwargs):
            if rel == "conflict.mp3":
                raise PermissionError("synthetic unreadable file")
            return actual_inspect(path, rel, **kwargs)
        with mock.patch.object(rebuild, "_inspect", side_effect=unreadable):
            preview = self.preview()
        self.assertFalse(preview["complete"])
        self.assertTrue(preview["issues"])
        self.request("/api/tasks/rebuild/confirm", {"previewId": preview["previewId"], "decisions": {"*": "keep_cloud"}}, expected={400, 409})
        self.cancel_preview(preview)
        preview = self.preview()
        task_id = self.svc.rebuild.record["task"]["id"]
        self.cloud.sources["conflict"] = (b"wrong", None)
        self.confirm(preview, {"*": "keep_cloud"}, wanted="failed")
        self.assertEqual((self.backup / "conflict.mp3").read_bytes(), b"old")
        self.assertEqual(self.svc._get_ledger("fixture").iter_synced_items(task_id), [])
        self.assertEqual(self.request("/api/tasks")["tasks"], [])

    def test_ledger_publication_failure_then_retry(self):
        # A synthetic metadata adjustment after verification changes the final
        # disk digest. The retry must recognize the same transformed output,
        # not keep creating new copies or treat its disk SHA1 as the cloud SHA1.
        def add_synthetic_tag(task, entry, target, *, metadata, cancel):
            self.assertFalse(cancel.is_set())
            with target.open("ab") as stream:
                stream.write(b"+fixture-tag")
        self.prepare_download = add_synthetic_tag
        self.enable_fixture_provider()
        self.write("conflict.mp3", b"old")
        self.cloud.file("conflict", "conflict.mp3", b"cloud")
        preview = self.preview()
        # Config persistence is invoked inside the coordinated ledger commit.
        # Inject an ordinary failure there, then remove it and re-plan using
        # the actual resulting disk state. Only the temporary fixture changes.
        failed_task_id = self.svc.rebuild.record["task"]["id"]
        with mock.patch.object(self.svc, "_save_config_locked", side_effect=OSError("synthetic persistence failure")):
            self.confirm(preview, {"*": "keep_both"}, wanted="failed")
        self.assertEqual(self.request("/api/tasks")["tasks"], [])
        self.assertEqual(self.svc._get_ledger("fixture").iter_synced_items(failed_task_id), [])
        self.restart_fixture()
        self.assertEqual(self.request("/api/tasks")["tasks"], [])
        self.assertEqual(self.svc._get_ledger("fixture").iter_synced_items(failed_task_id), [])
        self.assertEqual((self.backup / "conflict.mp3").read_bytes(), b"old")
        first = self.snapshot()
        self.assertEqual(sum(v == sha1(b"cloud+fixture-tag") for v in first.values()), 1)
        again = self.preview()
        result = self.confirm(again, {"*": "keep_both"})
        self.assertEqual(self.snapshot(), first)
        rows = self.svc._get_ledger("fixture").iter_synced_items(result["taskId"])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["sha1"], sha1(b"cloud"))
        self.assertEqual(rows[0]["diskSha1"], sha1(b"cloud+fixture-tag"))
        self.assertEqual((self.backup / rows[0]["relPath"]).read_bytes(), b"cloud+fixture-tag")


if __name__ == "__main__":
    unittest.main(verbosity=2)

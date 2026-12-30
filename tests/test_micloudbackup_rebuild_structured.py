"""Structured original-location recovery through real exporters; no cloud sessions or NAS."""
from __future__ import annotations

import hashlib
import io
import itertools
import json
import sys
import threading
import unittest
from unittest import mock
from urllib.parse import urlsplit

from tests.test_micloudbackup_rebuild_production_flow import RebuildWsgiMixin
from tests.test_micloudbackup_structured import _StructuredClient, fixture

with mock.patch.object(sys, "path", [str(fixture.BACKEND_DIR), *sys.path]):
    import rebuild_structured


class _Client(_StructuredClient):
    """Synthetic endpoints, with the real pagination/normalization/rendering code above them."""
    contacts_complete = True
    attachment_requests = 0
    include_digest = True
    include_other_attachment = False
    image = b"\x89PNG\r\n\x1a\nsynthetic-image"

    def get_json(self, path, **kw):
        p = urlsplit(path).path
        if p == "/contacts/initdata":
            if not self.contacts_complete:
                return 200, {"code": 10016}
            data = {"lastPage": True, "syncTag": "1", "syncIgnoreTag": "1",
                    "group": [], "content": {"c": {"id": "c", "content": {"displayName": "测试"}}}}
        elif p == "/note/full/page":
            data = {"lastPage": True, "syncTag": "r", "folders": [], "entries": [{"id": "n", "folderId": "0"}]}
        elif p == "/note/full/folder":
            data = {"lastPage": True, "syncTag": "p", "entries": [{"id": "p", "folderId": "2"}]}
        elif p.rstrip("/") in ("/note/note/n", "/note/note/p"):
            private = p.rstrip("/").endswith("/p")
            entry = {"id": "p" if private else "n", "subject": "私密" if private else "笔记",
                     "content": "<text>literal attachments/attachment.png</text>", "folderId": "2" if private else "0",
                     "createDate": 1700000000000, "modifyDate": 1700000020000}
            if private:
                entry["setting"] = {"data": [{"fileId": "attachment", "mimeType": "image/png",
                                               "digest": hashlib.sha1(self.image).hexdigest() if self.include_digest else ""}]}
                if self.include_other_attachment:
                    entry["setting"]["data"].append({"fileId": "other", "mimeType": "image/png",
                                                     "digest": hashlib.sha1(self.image).hexdigest()})
            data = {"entry": entry}
        elif p == "/file/full/v2":
            self.attachment_requests += 1
            return 200, {"code": 10016}
        else:
            return super().get_json(path, **kw)
        return 200, {"code": 0, "data": data}

    def open_session_stream(self, path, **kw):
        return self.open_download_stream(path, **kw)

    def open_download_stream(self, path, **kw):
        if "/contacts/export" in path:
            return io.BytesIO(b"BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Example\r\nEND:VCARD\r\n")
        if "/file/full" in path:
            return io.BytesIO(self.image)
        raise AssertionError(path)


class StructuredRebuildTest(RebuildWsgiMixin, unittest.TestCase):
    def setUp(self):
        self.client = _Client()
        ctx = fixture._isolated_micloud_fixture(lambda *_: self.client)
        self.svc, _, self.data, self.aid = ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)
        self.app = fixture.mcb_app.create_application(self.svc)
        self.cancel = threading.Event()
        self.task = {"id": "rebuild", "accountId": self.aid, "targetDir": "/nas/pool0/u100/data/archive",
                     "targetDirPendingEmptyCheck": True, "privateDirPendingEmptyCheck": True,
                     "includeTodo": False, "smsLookupContacts": False, "calllogLookupContacts": False}
        self.archive = self.data / "archive"
        self.archive.mkdir()
        (self.archive / "user.txt").write_text("unchanged")

    def source(self, kind, *, evidence=(), **opts):
        return rebuild_structured.build_source(self.svc, {**self.task, "taskType": kind, **opts},
                                               drive_segments=(), evidence=evidence, cancel=self.cancel)

    def content(self, source):
        result = {}
        for entry in source.snapshot.entries:
            with source.fetch(entry, metadata={}, cancel=self.cancel) as f:
                data = f.read()
            self.assertEqual((entry.sha1, entry.size), (hashlib.sha1(data).hexdigest(), len(data)))
            result[entry.item_id] = (entry.rel_path, data)
        return result

    def test_contacts_sms_and_calllog_render_real_canonical_outputs_without_touching_destination(self):
        self.client.threads["t1"] = [{"id": "m1", "address": "10086", "body": "云端短信"}]
        self.assertEqual(set(self.svc._tasks), set())
        for kind, master, secondary, rows_key in (
            ("contact", "contact:json", "contact:vcf", "contacts"),
            ("sms", "sms:json", "sms:csv", "messages"),
            ("calllog", "calllog:json", "calllog:csv", "records"),
        ):
            with self.subTest(kind=kind):
                with mock.patch.object(fixture.ledger, "time") as clock:
                    clock.time.return_value = 1700000000
                    source = self.source(kind, smsExportMarkdown=True, smsExportCsv=True)
                try:
                    outputs = self.content(source)
                    self.assertTrue(json.loads(outputs[master][1])[rows_key])
                    self.assertIn(secondary, outputs)
                    self.assertFalse(any(path.startswith("snapshots/") for path, _ in outputs.values()))
                    if kind == "sms":
                        self.assertTrue(any(k.startswith("sms_conv:") for k in outputs))
                    # Fresh pull during confirmation proves that rendered content and names are stable.
                    # Ledger writes crossing a second boundary must not change the manifest order.
                    with mock.patch.object(fixture.ledger, "time") as clock:
                        clock.time.side_effect = itertools.count(1700000000)
                        again = self.source(kind, smsExportMarkdown=True, smsExportCsv=True)
                    try:
                        self.assertEqual(again.snapshot, source.snapshot)
                    finally:
                        again.close()
                finally:
                    source.close()
                self.assertEqual(list(self.archive.iterdir()), [self.archive / "user.txt"])
                self.assertEqual(list(self.svc.sandbox.pool_staging_dir("micloudbackup/rebuild").iterdir()), [])
        self.assertFalse(self.svc._tasks)
        self.assertFalse(self.svc._ledgers)

    def test_note_private_root_attachment_and_archived_stem(self):
        private = "/nas/pool0/u100/data/private"
        hash0 = "a" * 40
        old = {"itemId": "note_md:p", "albumId": "2", "relPath": "旧标题.md", "fileName": "旧标题.md",
               "private": True, "logicalRoot": private, "isShared": False, "sha1": hash0, "diskSha1": hash0,
               "sizeBytes": 42, "dateTakenMs": 0}
        stale = {**old, "itemId": "note_md:gone", "fileName": "gone.md", "relPath": "gone.md"}
        source = self.source("note", evidence=(old, stale), includePrivateNotes=True, privateEffectivePath=private)
        try:
            outputs = self.content(source)
            self.assertIn("note_md:n", outputs)
            self.assertEqual(outputs["note_md:p"][0], "旧标题.md")
            self.assertEqual(outputs["note_json:p"][0], "旧标题.json")
            self.assertNotIn("note_md:gone", outputs)
            self.assertEqual(outputs["note_att:p:attachment"][1], self.client.image)
            self.assertFalse((self.data / "private").exists())
        finally:
            source.close()

    def test_private_attachment_keep_both_links_cloud_markdown_on_commit_and_next_sync(self):
        self._private_attachment_decision("keep_both")

    def test_private_attachment_keep_local_preserves_verified_markdown_through_sync_and_repair(self):
        self._private_attachment_decision("keep_local")

    def _private_attachment_decision(self, action):
        self.client.include_other_attachment = True
        private = self.data / "private"
        private.mkdir()
        opts = {"name": "笔记", "accountId": self.aid, "targetDir": self.task["targetDir"], "taskType": "note",
                "includeTodo": False, "includePrivateNotes": True, "privateNotesConfirmed": True,
                "privateParentPath": "/nas/pool0/u100/data", "privateFolderName": "private",
                "privateHideDot": False, "schedule": "manual"}
        source = self.source("note", includePrivateNotes=True, privateEffectivePath="/nas/pool0/u100/data/private")
        try:
            artifacts = self.content(source)
            md_rel, original_md = artifacts["note_md:p"]
            att_rel, _ = artifacts["note_att:p:attachment"]
        finally:
            source.close()
        md = private / md_rel
        md.write_bytes(original_md)
        att = private / att_rel
        att.parent.mkdir()
        att.write_bytes(b"local image")
        pid = self.request("tasks/rebuild/preview", {"task": opts})["previewId"]
        self.wait(pid, "ready")
        self.request("tasks/rebuild/confirm", {"previewId": pid, "decisions": {"*": action}})
        tid = self.wait(pid, "completed")["taskId"]
        book = self.svc._get_ledger(self.aid)
        m = book.get_synced_item(tid, "note_md:p")
        a = book.get_synced_item(tid, "note_att:p:attachment")
        if action == "keep_both":
            copy_name = a["fileName"]
            self.assertNotEqual(copy_name, att.name)
        else:
            self.assertIsNone(a)
        cloud_md = private / m["fileName"]
        self.assertNotEqual(cloud_md, md)
        def verify():
            if action == "keep_both":
                self.assertEqual((private / "attachments" / copy_name).read_bytes(), self.client.image)
            self.assertEqual(md.read_bytes(), original_md)
            self.assertEqual(att.read_bytes(), b"local image")
            current = book.get_synced_item(tid, "note_md:p")
            self.assertEqual(current["sha1"], hashlib.sha1(original_md).hexdigest())
            self.assertEqual(current["diskSha1"], hashlib.sha1(cloud_md.read_bytes()).hexdigest())
            content = cloud_md.read_text(encoding="utf-8")
            if action == "keep_both":
                self.assertIn(f"](attachments/{copy_name})", content)
            self.assertNotIn("](attachments/attachment.png)", content)
            self.assertIn("](attachments/other.png)", content)
            self.assertIn("literal attachments/attachment.png", content)
        verify()
        self.request("tasks/run", {"taskId": tid})
        self.assertTrue(self.svc.run_next_job_sync())
        run = self.svc.list_runs(task_id=tid, limit=1)[0]
        self.assertEqual(run["status"], "succeeded", run)
        verify()
        cloud_md.unlink()
        self.request("tasks/verify", {"taskId": tid, "mode": "deep"})
        self.assertTrue(self.svc.run_next_job_sync())
        self.request("tasks/repair", {"taskId": tid, "actions": [{"itemId": "note_md:p", "action": "redownload"}]})
        self.assertTrue(self.svc.run_next_job_sync())
        run = self.svc.list_runs(task_id=tid, limit=1)[0]
        self.assertEqual(run["status"], "succeeded", run)
        verify()

    def test_shared_attachment_has_distinct_note_owners_after_confirmation_and_normal_sync(self):
        get_json = self.client.get_json
        ids = ["m", "n"]
        def fetch(path, **kwargs):
            endpoint = urlsplit(path).path.rstrip("/")
            if endpoint == "/note/full/page":
                return 200, {"code": 0, "data": {"lastPage": True, "folders": [],
                            "entries": [{"id": nid, "folderId": "0"} for nid in ids]}}
            if endpoint in ("/note/note/m", "/note/note/n"):
                nid = endpoint.split("/")[-1]
                return 200, {"code": 0, "data": {"entry": {"id": nid, "folderId": "0", "subject": nid,
                            "content": "fixture", "setting": {"data": [{"fileId": "shared", "mimeType": "image/png",
                            "digest": hashlib.sha1(self.client.image).hexdigest()}]}}}}
            return get_json(path, **kwargs)
        self.client.get_json = fetch
        task = {"taskType": "note", "name": "笔记", "accountId": self.aid, "targetDir": self.task["targetDir"],
                "includeTodo": False, "schedule": "manual"}
        pid = self.request("tasks/rebuild/preview", {"task": task})["previewId"]
        self.assertTrue(self.wait(pid, "ready")["complete"])
        ids.reverse()  # Pagination order is not a change of cloud content or ownership.
        self.request("tasks/rebuild/confirm", {"previewId": pid, "decisions": {}})
        tid = self.wait(pid, "completed")["taskId"]
        book = self.svc._get_ledger(self.aid)
        def verify():
            paths = []
            for nid in ids:
                att = book.get_synced_item(tid, f"note_att:{nid}:shared")
                md = self.archive / book.get_synced_item(tid, f"note_md:{nid}")["relPath"]
                path = self.archive / att["relPath"]
                self.assertEqual(path.read_bytes(), self.client.image)
                self.assertIn(f"]({path.relative_to(md.parent).as_posix()})", md.read_text(encoding="utf-8"))
                paths.append(path)
            self.assertNotEqual(*paths)
            self.assertIn("shared.png", [p.name for p in paths])
            return paths
        original = verify()
        next(path for path in original if path.name != "shared.png").unlink()
        self.request("tasks/run", {"taskId": tid})
        self.assertTrue(self.svc.run_next_job_sync())
        run = self.svc.list_runs(task_id=tid, limit=1)[0]
        self.assertEqual(run["status"], "succeeded", run)
        self.assertEqual(verify(), original)

    def test_wsgi_contact_sms_calllog_adopt_generated_outputs_then_run_normal_backup(self):
        self.client.threads["t1"] = [{"id": "m1", "address": "10086", "body": "短信测试"}]
        for kind in ("contact", "sms", "calllog"):
            with self.subTest(kind=kind):
                target = self.data / kind
                target.mkdir()
                local_only = target / "personal.txt"
                local_only.write_bytes(b"local only")
                task = {**self.task, "taskType": kind, "targetDir": f"/nas/pool0/u100/data/{kind}",
                        "name": kind, "schedule": "manual", "smsExportMarkdown": True,
                        "smsExportCsv": True, "calllogExportCsv": True}
                src = self.source(kind, **{k:v for k,v in task.items() if k != "taskType"})
                try:
                    outputs = self.content(src)
                finally:
                    src.close()
                for rel, data in outputs.values():
                    dst = target / rel
                    dst.parent.mkdir(exist_ok=True)
                    dst.write_bytes(data)
                task.pop("id")
                pid = self.request("tasks/rebuild/preview", {"task": task})["previewId"]
                entries = self.wait(pid, "ready")["entries"]
                self.assertEqual(next(e["status"] for e in entries if e["relPath"]=="personal.txt"), "local_only")
                adopted = [e for e in entries if e["relPath"] in {p for p,_ in outputs.values()}]
                self.assertEqual(len(adopted), len(outputs))
                self.assertTrue(all(e["status"] == "identical" and "并非云端文件" in e["reason"] for e in adopted))
                self.request("tasks/rebuild/confirm", {"previewId": pid, "decisions": {}})
                tid = self.wait(pid, "completed")["taskId"]
                self.request("tasks/run", {"taskId": tid})
                self.assertTrue(self.svc.run_next_job_sync())
                run = self.svc.list_runs(task_id=tid, limit=1)[0]
                self.assertEqual(run["status"], "succeeded", run)
                self.assertEqual(run["downloadedCount"], 0, run)
                book = self.svc._get_ledger(self.aid)
                for item_id, (rel, data) in outputs.items():
                    self.assertEqual((target / rel).read_bytes(), data)
                    self.assertEqual(book.get_synced_item(tid, item_id)["diskSha1"], hashlib.sha1(data).hexdigest())
                self.assertEqual(local_only.read_bytes(), b"local only")

    def test_only_current_attachment_digest_can_skip_network(self):
        private = self.data / "private"
        (private / "attachments").mkdir(parents=True)
        original = private / "attachments/attachment.png"
        original.write_bytes(self.client.image)
        opts = {"includePrivateNotes": True, "privateEffectivePath": "/nas/pool0/u100/data/private"}
        for digest_available, expected_fetch in ((True, 0), (False, 1)):
            self.client.include_digest = digest_available
            before = self.client.attachment_requests
            source = self.source("note", **opts)
            try:
                self.assertEqual(self.content(source)["note_att:p:attachment"][1], self.client.image)
            finally:
                source.close()
            self.assertEqual(self.client.attachment_requests - before, expected_fetch)
        self.assertEqual(original.read_bytes(), self.client.image)

    def test_failed_pagination_fallback_and_cancel_discard_cloud_candidate(self):
        self.client.contacts_complete = False
        with self.assertRaises(Exception) as incomplete:
            self.source("contact")
        self.assertIn(incomplete.exception.code, ("PAGINATION_INCOMPLETE", "CONTACT_INITDATA_FAILED"))
        self.client.overrides["/phonecall/full"] = {"lastPage": False, "entries": []}
        with self.assertRaises(Exception):
            self.source("calllog")
        self.cancel.set()
        with self.assertRaisesRegex(rebuild_structured.RebuildError, "取消"):
            self.source("sms")
        self.assertEqual(list(self.svc.sandbox.pool_staging_dir("micloudbackup/rebuild").iterdir()), [])
        self.assertEqual(list(self.archive.iterdir()), [self.archive / "user.txt"])

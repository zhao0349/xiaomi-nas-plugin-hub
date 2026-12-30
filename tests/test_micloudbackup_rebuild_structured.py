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

if __package__:
    from .test_micloudbackup_structured import _StructuredClient, fixture
else:  # unittest discover -s tests
    from test_micloudbackup_structured import _StructuredClient, fixture
from tests.test_micloudbackup_rebuild_production_flow import RebuildWsgiMixin

with mock.patch.object(sys, "path", [str(fixture.BACKEND_DIR), *sys.path]):
    import rebuild_structured


class _Client(_StructuredClient):
    """Synthetic endpoints, with the real pagination/normalization/rendering code above them."""
    contacts_complete = True
    attachment_requests = 0
    include_digest = True
    include_other_attachment = False
    include_avatar = False
    image = b"\x89PNG\r\n\x1a\nsynthetic-image"

    def get_json(self, path, **kw):
        p = urlsplit(path).path
        if p == "/contacts/initdata":
            if not self.contacts_complete:
                return 200, {"code": 10016}
            data = {"lastPage": True, "syncTag": "1", "syncIgnoreTag": "1",
                    "group": [], "content": {"c": {"id": "c", "content": {"displayName": "测试"}}}}
            if self.include_avatar:
                data["content"]["c"]["content"]["photo"] = [{"type": "photo", "value": "avatar"}]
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

    def test_private_attachment_and_linked_markdown_can_be_resolved_per_item(self):
        for attachment in ("keep_local", "keep_both"):
            for markdown in ("keep_local", "keep_cloud", "keep_both"):
                with self.subTest(attachment=attachment, markdown=markdown):
                    self._private_attachment_decision(attachment, markdown, per_item=True)

    def test_retaining_markdown_does_not_require_resolving_attachment(self):
        self._private_attachment_decision("keep_both", "keep_local", per_item=True, note_first=True)

    def _private_attachment_decision(self, action, md_action="keep_both", *, per_item=False, note_first=False):
        self.client.include_other_attachment = True
        suffix = (action + md_action) if per_item else ""
        private = self.data / ("private" + suffix)
        private.mkdir()
        target = self.task["targetDir"] + suffix
        (self.data / ("archive" + suffix)).mkdir(exist_ok=True)
        opts = {"name": "笔记", "accountId": self.aid, "targetDir": target, "taskType": "note",
                "includeTodo": False, "includePrivateNotes": True, "privateNotesConfirmed": True,
                "privateParentPath": "/nas/pool0/u100/data", "privateFolderName": private.name,
                "privateHideDot": False, "schedule": "manual"}
        source = self.source("note", targetDir=target, includePrivateNotes=True,
                             privateEffectivePath="/nas/pool0/u100/data/" + private.name)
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
        if per_item:
            tid, _ = self.start_rebuild(opts, "partial")
            pending = {row["itemId"]: row for row in self.conflicts(tid)}
            self.assertEqual(set(pending), {"note_att:p:attachment", "note_md:p"})
            self.assertIn("note_att:p:attachment", pending["note_md:p"]["dependsOnItemIds"])
            refused = self.request("tasks/resolve-conflicts", {"taskId": tid, "actions": [
                {"itemId": "note_md:p", "action": "keep_cloud"},
            ]}, status=400)
            self.assertIn("附件", refused["error"])
            self.assertFalse(self.svc.run_next_job_sync())
            selections = [("note_att:p:attachment", action), ("note_md:p", md_action)]
            if note_first:
                selections.reverse()
            for item, choice in selections:
                self.assertIn(item, {row["itemId"] for row in self.conflicts(tid)})
                self.request("tasks/resolve-conflicts", {"taskId": tid, "actions": [
                    {"itemId": item, "action": choice},
                ]})
                self.wait_run(tid, "succeeded")
            self.assertFalse(self.conflicts(tid))
        else:
            tid, _ = self.start_rebuild(opts, "partial")
            self.resolve(tid, action, overrides={"note_md:p": md_action})
        book = self.svc._get_ledger(self.aid)
        m = book.get_synced_item(tid, "note_md:p")
        a = book.get_synced_item(tid, "note_att:p:attachment")
        if action == "keep_both":
            copy_name = a["fileName"]
            self.assertNotEqual(copy_name, att.name)
        else:
            self.assertIsNone(a)
        cloud_md = private / m["fileName"] if m else None
        def verify():
            if action == "keep_both":
                self.assertEqual((private / "attachments" / copy_name).read_bytes(), self.client.image)
            if md_action != "keep_cloud":
                self.assertEqual(md.read_bytes(), original_md)
            self.assertEqual(att.read_bytes(), b"local image")
            current = book.get_synced_item(tid, "note_md:p")
            if md_action != "keep_cloud":
                self.assertEqual(book.get_rebuild_decision(tid, "note_md:p")["action"], md_action)
            if md_action == "keep_local":
                self.assertIsNone(current)
                self.assertEqual(list(private.glob("*.md")), [md])
                return
            self.assertEqual(cloud_md == md, md_action == "keep_cloud")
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
        if per_item:
            return
        cloud_md.unlink()
        self.request("tasks/verify", {"taskId": tid, "mode": "deep"})
        self.assertTrue(self.svc.run_next_job_sync())
        self.request("tasks/repair", {"taskId": tid, "actions": [{"itemId": "note_md:p", "action": "redownload"}]})
        self.assertTrue(self.svc.run_next_job_sync())
        run = self.svc.list_runs(task_id=tid, limit=1)[0]
        self.assertEqual(run["status"], "succeeded", run)
        verify()

        if action == "keep_both":
            # Same size (would pass the ordinary quick-reuse check), different bytes.
            copy = private / "attachments" / copy_name
            edited = b"X" * len(self.client.image)
            copy.write_bytes(edited)
            self.request("tasks/run", {"taskId": tid})
            self.assertTrue(self.svc.run_next_job_sync())
            self.assertIn((a["itemId"], "REBUILD_COPY_CHANGED"),
                          [(f["itemId"], f["errorCode"]) for f in book.list_failed_items(tid)])
            self.assertEqual(copy.read_bytes(), edited)
            self.assertIn(f"](attachments/{copy_name})", cloud_md.read_text(encoding="utf-8"))
            self.assertIn("note_md:p", book.list_failed_item_ids(tid))
            self.assertEqual(book.get_synced_item(tid, a["itemId"])["diskSha1"], a["diskSha1"])
            self.request("tasks/verify", {"taskId": tid, "mode": "deep"})
            self.assertTrue(self.svc.run_next_job_sync())
            self.request("tasks/repair", {"taskId": tid, "actions": [{"itemId": a["itemId"], "action": "overwrite"}]})
            self.assertTrue(self.svc.run_next_job_sync())
            verify()  # No intervening ordinary sync: repairing the attachment restores the whole note.
            self.assertNotIn("note_md:p", book.list_failed_item_ids(tid))

    def test_legacy_attachment_cannot_claim_or_materialize_a_reserved_name(self):
        from notes import MiCloudError, download_note_attachment
        target = self.archive / "reserved.png"
        for contents in (None, self.client.image):
            with self.subTest(contents=contents):
                if contents is not None:
                    target.write_bytes(contents)
                with self.assertRaises(MiCloudError) as caught:
                    download_note_attachment(self.client, file_id="new-photo", mime_type="image/png", digest="",
                        micloud_keys={}, sandbox=self.svc.sandbox, dest_dir=self.archive,
                        dest_logical_dir=self.task["targetDir"], final_filename=target.name, path_allowed=lambda p: p != target)
                self.assertEqual(caught.exception.code, "TARGET_NAME_CONFLICT")
                self.assertEqual(target.read_bytes() if target.exists() else None, contents)

    def test_avatar_does_not_overwrite_an_edit_made_during_cloud_refresh(self):
        self.client.include_avatar = True
        source = self.source("contact")
        try:
            rel, _ = self.content(source)["contact_avatar:avatar"]
        finally:
            source.close()
        original = self.archive / rel
        original.parent.mkdir()
        original.write_bytes(b"original avatar")
        task = dict(name="联系人", taskType="contact", accountId=self.aid, targetDir=self.task["targetDir"], schedule="manual")
        tid = self.rebuild(task, "keep_both")
        book = self.svc._get_ledger(self.aid)
        row = book.get_synced_item(tid, "contact_avatar:avatar")
        copy = self.archive / row["relPath"]
        stream = self.client.open_session_stream
        def edit_during_download(path, **kw):
            if "/file/full" in path:
                copy.write_bytes(b"edited during download")
            return stream(path, **kw)
        self.client.open_session_stream = edit_during_download
        self.client.image += b"new cloud version"
        self.request("tasks/run", {"taskId": tid})
        self.assertTrue(self.svc.run_next_job_sync())
        self.assertIn((row["itemId"], "REBUILD_COPY_CHANGED"),
                      [(f["itemId"], f["errorCode"]) for f in book.list_failed_items(tid)])
        self.assertEqual(copy.read_bytes(), b"edited during download")
        self.assertEqual(original.read_bytes(), b"original avatar")
        self.assertEqual(book.get_synced_item(tid, row["itemId"])["diskSha1"], row["diskSha1"])

    def test_adopted_avatar_preserves_local_edit_even_without_a_retention_decision(self):
        self.client.include_avatar = True
        src = self.source("contact")
        try:
            rel, image = self.content(src)["contact_avatar:avatar"]
        finally:
            src.close()
        avatar = self.archive / rel
        avatar.parent.mkdir()
        avatar.write_bytes(image)
        task = dict(name="联系人", taskType="contact", accountId=self.aid, targetDir=self.task["targetDir"], schedule="manual")
        tid = self.rebuild(task)
        self.assertEqual(self._job("run", tid)["downloadedCount"], 0)
        avatar.write_bytes(image[:-1] + b"!")
        self.assertEqual(self._job("run", tid)["status"], "partial")
        self.assertEqual(avatar.read_bytes(), image[:-1] + b"!")
        book = self.svc._get_ledger(self.aid)
        self.assertEqual([(f["itemId"], f["errorCode"]) for f in book.list_failed_items(tid)],
                         [("contact_avatar:avatar", "REBUILD_COPY_CHANGED")])

    def test_pinned_note_paths_survive_moves_and_one_moved_attachment_does_not_abort_other_notes(self):
        fetch = self.client.get_json
        moved = False
        def cloud(path, **kw):
            endpoint = urlsplit(path).path.rstrip("/")
            ids = ["blocked", "pinned", "later"]
            if endpoint == "/note/full/page":
                return 200, {"code": 0, "data": {"lastPage": True,
                    "folders": [{"id": "8", "subject": "Old"}, {"id": "9", "subject": "New"}],
                    "entries": [{"id": n, "folderId": "9" if moved else "8"} for n in ids]}}
            if endpoint.startswith("/note/note/"):
                nid = endpoint.split("/")[-1]
                e = {"id": nid, "subject": nid, "content": "new text" if moved else "old text",
                     "folderId": "9" if moved else "8"}
                if nid == "blocked" or (nid == "pinned" and moved):
                    e["setting"] = {"data": [{"fileId": nid, "mimeType": "image/png",
                                              "digest": hashlib.sha1(self.client.image).hexdigest()}]}
                return 200, {"code": 0, "data": {"entry": e}}
            return fetch(path, **kw)
        self.client.get_json = cloud
        source = self.source("note")
        try:
            outputs = self.content(source)
        finally:
            source.close()
        for iid in ["note_att:blocked:blocked", "note_md:pinned"]:
            local = self.archive / outputs[iid][0]
            local.parent.mkdir(parents=True, exist_ok=True)
            local.write_bytes(b"local original")
        task = dict(name="notes", taskType="note", accountId=self.aid, targetDir=self.task["targetDir"],
                    schedule="manual", includeTodo=False)
        tid = self.rebuild(task, "keep_both")
        book = self.svc._get_ledger(self.aid)
        def stored(iid):
            return self.archive / book.get_synced_item(tid, iid)["relPath"]
        moved = True
        self.assertEqual(self._job("run", tid)["status"], "partial")
        self.assertIn(("note_att:blocked:blocked", "REBUILD_COPY_MOVED"),
                      [(f["itemId"], f["errorCode"]) for f in book.list_failed_items(tid)])
        self.assertIn("new text", stored("note_md:later").read_text())
        md = stored("note_md:pinned")
        att = stored("note_att:pinned:pinned")
        self.assertEqual((md.parent.name, att.parent.parent.name), ("Old", "New"))
        for stage in ("sync", "repair"):
            with self.subTest(stage=stage):
                if stage == "repair":
                    md.unlink()
                    self._job("verify", tid, mode="deep")
                    self.assertEqual(self._job("repair", tid,
                        actions=[{"itemId": "note_md:pinned", "action": "redownload"}])["status"], "succeeded")
                self.assertIn("](../New/attachments/pinned.png)", md.read_text())
                self.assertEqual((md.parent / "../New/attachments/pinned.png").read_bytes(), self.client.image)
                self.assertEqual((self.archive / outputs["note_md:pinned"][0]).read_bytes(), b"local original")

    def test_shared_attachment_has_distinct_note_owners_after_confirmation_and_normal_sync(self):
        get_json = self.client.get_json
        ids = ["m", "n"]
        folder_id = "0"
        reserved = self.archive / "Other/attachments/shared.png"
        reserved.parent.mkdir(parents=True)
        reserved.write_bytes(self.client.image)
        def fetch(path, **kwargs):
            endpoint = urlsplit(path).path.rstrip("/")
            if endpoint == "/note/full/page":
                return 200, {"code": 0, "data": {"lastPage": True, "folders": [{"id": "20", "subject": "Other"}],
                            "entries": [{"id": nid, "folderId": folder_id} for nid in ids]}}
            if endpoint in ("/note/note/m", "/note/note/n"):
                nid = endpoint.split("/")[-1]
                return 200, {"code": 0, "data": {"entry": {"id": nid, "folderId": folder_id, "subject": nid,
                            "content": "fixture", "setting": {"data": [{"fileId": "shared", "mimeType": "image/png",
                            "digest": hashlib.sha1(self.client.image).hexdigest()}]}}}}
            return get_json(path, **kwargs)
        self.client.get_json = fetch
        task = {"taskType": "note", "name": "笔记", "accountId": self.aid, "targetDir": self.task["targetDir"],
                "includeTodo": False, "schedule": "manual"}
        tid = self.rebuild(task)
        ids.reverse()  # Pagination order is not a change of cloud content or ownership.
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

        # A folder move may reuse the old bytes, but cannot adopt a foreign file
        # in the new folder just because it contains the same image.
        folder_id = "20"
        self.request("tasks/run", {"taskId": tid})
        self.assertTrue(self.svc.run_next_job_sync())
        self.assertEqual(reserved.read_bytes(), self.client.image)
        self.assertIn("TARGET_NAME_CONFLICT", [f["errorCode"] for f in book.list_failed_items(tid)])
        for nid in ids:
            self.assertNotEqual(self.archive / book.get_synced_item(tid, f"note_att:{nid}:shared")["relPath"], reserved)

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
                tid, run = self.start_rebuild(task, "succeeded")
                self.assertEqual(run["downloadedCount"], 0, run)
                self.assertFalse(self.conflicts(tid))
                report = self.request("tasks/rebuild-report", raw=True, taskId=tid, runId=run["runId"])
                self.assertEqual(report.decode().splitlines(), [task["targetDir"] + "/personal.txt"])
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

    def _rebuild_archive(self, kind, local_files, action, **opts):
        target = self.data / kind
        target.mkdir()
        for name, data in local_files.items():
            (target / name).write_bytes(data)
        task = {k: v for k, v in self.task.items() if k != "id"}
        task.update(name=kind, taskType=kind, targetDir=f"/nas/pool0/u100/data/{kind}", schedule="manual", **opts)
        return target, self.rebuild(task, action)

    def _job(self, route, tid, **params):
        self.request("tasks/" + route, {"taskId": tid, **params})
        self.assertTrue(self.svc.run_next_job_sync())
        return self.svc.list_runs(task_id=tid, limit=1)[0]

    def test_identical_note_json_local_edit_survives_normal_sync(self):
        src = self.source("note", noteArchiveHistory=False)
        try:
            rel, original = self.content(src)["note_json:n"]
        finally:
            src.close()
        path = self.archive / rel
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(original)
        task = {k:v for k,v in self.task.items() if k != "id"}
        task.update(name="notes", taskType="note", schedule="manual", noteArchiveHistory=False)
        tid = self.rebuild(task)
        self.assertEqual(self.svc._get_ledger(self.aid).get_synced_item(tid, "note_json:n")["diskSha1"],
                         hashlib.sha1(original).hexdigest())
        edited = json.dumps(dict(json.loads(original), subject="本地标注"), ensure_ascii=False).encode()
        path.write_bytes(edited)
        self.assertEqual(self._job("run", tid)["status"], "partial")
        self.assertEqual(path.read_bytes(), edited)
        book = self.svc._get_ledger(self.aid)
        self.assertIn(("note_json:n", "REBUILD_COPY_CHANGED"), [(e["itemId"], e["errorCode"]) for e in book.list_failed_items(tid)])

    def test_rollback_of_verified_master_never_shrinks_history_or_supplies_csv_repair(self):
        for kind, key in (("sms", "messages"), ("calllog", "records")):
            with self.subTest(kind=kind):
                rows = [{"id": str(i), "number": "1000" + str(i), "address": "1000" + str(i),
                         "body": "消息" + str(i), "type":"incoming"} for i in range(3)]
                if kind == "sms":
                    self.client.threads["t1"] = rows
                else:
                    self.client.calls = rows
                src = self.source(kind)
                try:
                    name, three = self.content(src)[kind + ":json"]
                finally:
                    src.close()
                target, tid = self._rebuild_archive(kind, {name: three}, "keep_cloud", smsExportMarkdown=False)
                master = target / name
                csv = target / f"{kind}_archive.csv"
                json_id, csv_id = kind + ":json", kind + ":csv"
                old_csv = csv.read_bytes()
                rows.pop()
                restored = json.loads(three)
                restored[key] = [r for r in restored[key] if r["id"] != "2"]
                restored["count"] = len(restored[key])
                master.write_text(json.dumps(restored))
                self.assertEqual(self._job("run", tid)["status"], "failed")
                self.assertEqual(csv.read_bytes(), old_csv)
                csv.unlink()
                self._job("verify", tid, mode="deep")
                csv_action = {"itemId": csv_id, "action":"redownload"}
                master_action = {"itemId": json_id, "action":"overwrite"}
                self.assertEqual(self._job("repair", tid, actions=[csv_action])["status"], "failed")
                self.assertFalse(csv.exists())
                # A copy of cloud data is not a commit of the master.
                self.assertEqual(self._job("repair", tid, actions=[dict(master_action, action="copy"), csv_action])["status"], "partial")
                self.assertFalse(csv.exists())
                self.assertEqual(self._job("repair", tid, actions=[csv_action, master_action])["status"], "succeeded")
                self.assertEqual({r["id"] for r in json.loads(master.read_bytes())[key]}, {"0","1"})
                text = csv.read_text(encoding="utf-8-sig")
                self.assertEqual({n for n in ("10000","10001","10002") if n in text}, {"10000","10001"})
                self.assertEqual(self._job("verify", tid, mode="deep")["status"], "succeeded")
                # Restoring only the master must not silently bless an older, physically intact CSV.
                rows.append({"id":"3","number":"10003","address":"10003","type":"incoming","body":"新消息"})
                master.write_text(json.dumps({key:[], "count":0}))
                self.assertEqual(self._job("repair", tid, actions=[master_action])["status"], "succeeded")
                self.assertNotIn("10003", csv.read_text(encoding="utf-8-sig"))
                self._job("verify", tid, mode="deep")
                report = self.svc.get_verify_report(tid)["report"]
                self.assertEqual([r["itemId"] for r in report["items"]], [csv_id])
                self.assertIn("主归档", report["items"][0]["error"])
                self.assertEqual(self._job("run", tid)["status"], "succeeded")
                self.assertIn("10003", csv.read_text(encoding="utf-8-sig"))
                self.assertEqual(self._job("verify", tid, mode="deep")["status"], "succeeded")

    def test_retained_master_prevents_cloud_deletion_from_erasing_derived_history(self):
        for kind, key in (("sms", "messages"), ("calllog", "records")):
            with self.subTest(kind=kind):
                rows = ([{"id": "one", "address": "10086", "body": "first"},
                         {"id": "two", "address": "10086", "body": "second"}] if kind == "sms" else
                        [{"id": "one", "number": "10086", "type": "incoming"},
                         {"id": "two", "number": "10010", "type": "outgoing"}])
                if kind == "sms":
                    self.client.threads["t1"] = rows
                else:
                    self.client.calls = rows
                target, tid = self._rebuild_archive(kind, {f"{kind}_archive.json": json.dumps({key: []}).encode()},
                                                    "keep_local", smsExportMarkdown=True)
                files = [target / f"{kind}_archive.csv", *target.glob("conversations/*.md")]
                self.assertEqual(len(files), 2 if kind == "sms" else 1)
                originals = [f.read_bytes() for f in files]
                del rows[0]
                self.assertEqual(self._job("run", tid)["status"], "failed")
                self.assertEqual([f.read_bytes() for f in files], originals)
                self.assertEqual(self.svc._get_ledger(self.aid).list_failed_items(tid)[0]["errorCode"],
                                 "REBUILD_LOCAL_RETAINED")

    def test_structured_copy_upgrades_but_local_edit_is_not_overwritten(self):
        target, tid = self._rebuild_archive("calllog", {"calllog_archive.csv": b"local csv"}, "keep_both")
        ledger = self.svc._get_ledger(self.aid)
        row = lambda: ledger.get_synced_item(tid, "calllog:csv")
        copy = target / row()["relPath"]
        original = copy.read_bytes()
        self.client.calls.append({"id": "second", "number": "10010", "type": "outgoing"})
        self.assertEqual(self._job("run", tid)["status"], "succeeded")
        self.assertNotEqual(copy.read_bytes(), original)
        previous = row()["diskSha1"]
        copy.write_bytes(b"manually edited copy")
        self.assertEqual(self._job("run", tid)["status"], "partial")
        self.assertEqual((copy.read_bytes(), row()["diskSha1"]), (b"manually edited copy", previous))
        self.assertEqual((target / "calllog_archive.csv").read_bytes(), b"local csv")
        self.assertEqual(ledger.list_failed_items(tid)[0]["errorCode"], "REBUILD_COPY_CHANGED")

    def test_forgotten_master_copy_repair_only_touches_actual_path(self):
        for kind in ("sms", "calllog"):
            with self.subTest(kind=kind):
                name, iid = f"{kind}_archive.json", f"{kind}:json"
                target, tid = self._rebuild_archive(kind, {name: b"user original"}, "keep_both",
                                                    smsExportMarkdown=False, smsExportCsv=False, calllogExportCsv=False)
                ledger = self.svc._get_ledger(self.aid)
                rel = ledger.get_synced_item(tid, iid)["relPath"]
                copy = target / rel
                initial = copy.read_bytes()
                if kind == "sms":
                    self.client.threads["t1"].append({"id": "new", "address": "10010", "body": "new message"})
                else:
                    self.client.calls.append({"id": "new", "number": "10010", "type": "outgoing"})
                self.assertEqual(self._job("run", tid)["status"], "succeeded")
                cloud = copy.read_bytes()
                self.assertNotEqual(initial, cloud)
                for contents in (b"damaged copy", initial, None):
                    if contents is None:
                        copy.unlink()
                    else:
                        copy.write_bytes(contents)
                    self._job("verify", tid, mode="deep")
                    self.assertEqual(self._job("repair", tid, actions=[{"itemId": iid, "action": "forget"}])["status"],
                                     "succeeded")
                    self._job("verify", tid, mode="deep")
                    items = self.svc.get_verify_report(tid)["report"]["items"]
                    self.assertEqual([(e["relPath"], e["status"]) for e in items],
                                     [(rel, "missing" if contents is None else "sha1_mismatch")])
                    action = "redownload" if contents is None else "overwrite"
                    self.assertEqual(self._job("repair", tid, actions=[{"itemId": iid, "action": action}])["status"],
                                     "succeeded")
                    self.assertEqual((copy.read_bytes(), (target / name).read_bytes()), (cloud, b"user original"))
                    self.assertEqual(ledger.get_synced_item(tid, iid)["relPath"], rel)
                self.assertTrue(any(f.read_bytes() == b"damaged copy" for f in (target / "_history").rglob("*")
                                    if f.is_file()))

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

"""Drive rebuild manifest/download contracts and ordinary-sync continuation; only synthetic cloud responses."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from hub.security import DataPoolSandbox

from tests import test_micloudbackup_backend as fixture

backend = fixture.BACKEND_DIR
with patch.object(sys, "path", [str(backend), *sys.path]):
    import rebuild as planner
    import rebuild_drive as source

ROOT = "/nas/pool0/u100/data/backup"


def folder(id_, name, parent="0", **kw):
    return dict(id=id_, type="folder", name=name, parentId=parent, **kw)


def file(id_, name, parent="0", **kw):
    return dict(id=id_, type="file", name=name, parentId=parent, size=0, **kw)


def digest(b):
    return hashlib.sha1(b).hexdigest()


def stats():
    return {"downloaded": 0, "skipped": 0, "failed": 0, "bytes": 0}


def decision(iid, rel, action="keep_local", actual="", content=b"version one", album="album"):
    return dict(itemId=iid, albumId=album, relPath=rel, action=action, actualPath=actual, cloudSha1=digest(content))


def verified(iid, rel, content=b"version one", album="album"):
    return dict(itemId=iid, albumId=album, relPath=rel, fileName=rel.split("/")[-1], sizeBytes=len(content),
                sha1=digest(content), diskSha1=digest(content))


def seed_resolved_rebuild(book, task_id, *, synced_items, decisions=(), scope=None):
    """Populate a real ledger with verified output/choices from an earlier background run."""
    rows = {row["itemId"]: row for row in synced_items}
    book.mark_rebuild_started(task_id)
    for choice in decisions:
        iid = choice["itemId"]
        if iid.startswith("local:"):
            book.record_rebuild_local_only_batch(task_id, [(iid, choice["albumId"], choice["relPath"])])
            continue
        book.record_rebuild_conflict(
            task_id, iid, choice["albumId"], False, choice["relPath"].rsplit("/", 1)[-1],
            choice["relPath"], "REBUILD_CONFLICT", "synthetic fixture", "{}", choice["cloudSha1"])
        action = choice["action"]
        row = rows.pop(iid, None)
        book.resolve_rebuild_conflicts(task_id, [dict(
            item_id=iid, action=action, actual_path=choice.get("actualPath", ""),
            cloud_sha1=choice["cloudSha1"], synced_row=row,
            disk_sha1=choice["cloudSha1"] if choice.get("generated") and action != "keep_local" else "",
        )])
    for row in rows.values():
        book.record_synced_item(task_id=task_id, item_id=row["itemId"], album_id=row["albumId"],
            is_shared=row.get("isShared", False), file_name=row["fileName"], rel_path=row["relPath"],
            size_bytes=row["sizeBytes"], sha1=row["sha1"], disk_sha1=row["diskSha1"],
            date_taken_ms=row.get("dateTakenMs", 0))
    book.commit_rebuild_manifest(task_id, scope=scope)


class DriveRebuildTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.pool = Path(tmp.name) / "pool0"
        self.backup = self.pool / "u100/data/rebuild"
        self.backup.mkdir(parents=True)
        self.task = {"id": "new", "accountId": "account", "taskType": "drive",
                     "targetDir": "/nas/pool0/u100/data/rebuild", "driveScope": "all"}
        self.service = Mock()
        self.service.sandbox = DataPoolSandbox(self.pool, "u100", require_mount=False)
        self.client = self.service._get_client.return_value
        self.pages = {}
        self.tokens = []

        def get_json(path):
            self.assertEqual(urlsplit(path).path, "/drive/v2/user/records/sync")
            token, = parse_qs(urlsplit(path).query, keep_blank_values=True)["syncToken"]
            self.tokens.append(token)
            return 200, {"code": 0, "data": self.pages[token]}
        self.client.get_json.side_effect = get_json
        self.cancel = threading.Event()

    def scan(self, **kw):
        return source.build_source(self.service, self.task, evidence=kw.get("evidence", ()),
                                   drive_segments=kw.get("segments", ()), cancel=self.cancel)

    def inventory(self, *rows):
        self.pages = {
            "": {"list": list(rows), "hasMore": False, "syncToken": "next"},
            "next": {"list": [], "hasMore": False, "syncToken": "next"},
        }

    def test_paged_scoped_full_tree_sibling_ids_and_stable_ownership(self):
        self.task.update(driveScope="selected", selectedDriveFolderIds=["b"], includeDriveRootFiles=True)
        self.pages = {
            "": {"list": [folder("a", "A"), folder("b", "a"), file("top", "top.txt")],
                 "hasMore": True, "syncToken": "p2"},
            "p2": {"list": [file("1", "same", "a"), file("2", "same", "b"),
                            folder("empty", "empty", "b"), folder("hidden", "x", "b", privacyStatus="PRIVATE"),
                            file("secret", "content", "hidden")], "hasMore": False, "syncToken": "end"}
        }
        with patch.object(source, "download_drive_file", side_effect=AssertionError("preview fetched content")):
            snap = self.scan().snapshot
            self.assertTrue(snap.complete)
            by_id = {r.item_id: r for r in snap.entries}
            self.assertEqual(set(by_id), {"top", "2", "b", "empty"})
            self.assertNotEqual(by_id["b"].rel_path.casefold(), "a")
            self.assertEqual(by_id["2"].rel_path, by_id["b"].rel_path + "/same")
            self.assertEqual(by_id["empty"].kind, "directory")
            self.assertEqual(snap.item_metadata["2"]["parentId"], "b")
            self.assertEqual(snap.item_metadata["2"]["albumId"], "b")
            self.pages[""]["list"].remove(folder("a", "A"))
            self.pages["p2"]["list"].remove(file("1", "same", "a"))
            self.task["includeDriveRootFiles"] = False
            now = self.scan(segments=snap.drive_segments).snapshot
            self.assertTrue(now.complete)
            self.assertEqual({r.item_id: r.rel_path for r in now.entries},
                             {k: v.rel_path for k, v in by_id.items() if k != "top"})
        self.assertEqual(self.tokens, ["", "p2", "", "p2"])
        self.service._micloud_key_map.assert_not_called()

    def test_legacy_file_owner_precedes_new_colliding_folder(self):
        self.inventory(file("old", "Movies"), folder("new", "movies"))
        snap = self.scan(evidence=[planner.LedgerEvidence("old", "", "", 0, "Movies")]).snapshot
        by_id = {r.item_id: r.rel_path for r in snap.entries}
        self.assertEqual(by_id["old"], "Movies")
        self.assertNotEqual(by_id["new"].casefold(), "movies")

    def test_incomplete_trees_do_not_authorize_rebuild(self):
        for nodes in [[file("f", "lost", "unknown")], [folder("d", "cycle", "d")],
                      [{"id": "f", "type": "alien"}]]:
            with self.subTest(nodes=nodes):
                self.inventory(*nodes)
                self.assertFalse(self.scan().snapshot.complete)
        self.pages = {"": {"list": []}}
        self.assertFalse(self.scan().snapshot.complete)
        self.pages = {"": {"list": [], "hasMore": True, "syncToken": "test"},
                      "test": {"list": [], "hasMore": True, "syncToken": "test"}}
        self.assertFalse(self.scan().snapshot.complete)

    def test_missing_size_is_never_an_empty_cloud_digest(self):
        self.inventory({"id": "unknown", "name": "photo.jpg", "type": "file"}, file("zero", "empty"))
        by_id = {r.item_id: r for r in self.scan().snapshot.entries}
        self.assertIsNone(by_id["unknown"].size)
        self.assertFalse(by_id["unknown"].sha1)
        self.assertEqual((by_id["zero"].size, by_id["zero"].sha1), (0, hashlib.sha1(b"").hexdigest()))

    def test_fetch_uses_real_zero_byte_downloader_on_private_pool_and_cleans(self):
        self.inventory(file("z", "empty.bin"))
        drive = self.scan()
        entry, = drive.snapshot.entries
        with drive.fetch(entry, metadata=drive.snapshot.item_metadata["z"], cancel=self.cancel) as fp:
            scratch = Path(fp.name)
            self.assertTrue(scratch.is_relative_to(self.pool / ".xiaomi-plugin-hub-staging"))
            self.assertFalse(scratch.is_relative_to(self.backup))
            self.assertEqual(fp.read(4096), b"")
        self.assertFalse(scratch.parent.exists())
        self.assertEqual(list(self.backup.iterdir()), [])

    def test_production_routes_keep_both_survives_normal_drive_sync(self):
        # No injected rebuild provider: use the default HTTP task path, SQLite and
        # a genuine zero-byte cloud download. Only the listing endpoint is fake.
        self.inventory(folder("d", "归档"), file("z", "document.txt", "d"))
        mod = fixture
        with patch.object(sys, "path", [str(backend), *sys.path]), mod._isolated_micloud_fixture(
                lambda *_: self.client) as (svc, _, data, account):
            task = dict(self.task, accountId=account, name="重建云盘", enabled=True, schedule="manual")
            task.pop("id")
            user_dir = data / "rebuild/归档"
            user_dir.mkdir(parents=True)
            original = user_dir / "document.txt"
            original.write_bytes(b"preserve this local file")
            post = lambda route, body: mod.mcb_app._dispatch_post(svc, "/api/tasks/" + route, body)

            started = post("rebuild/start", task)
            tid = started["taskId"]
            self.assertTrue(started["queued"])
            self.assertTrue(svc.run_next_job_sync())
            self.assertEqual(original.read_bytes(), b"preserve this local file")
            failed = svc.list_failed_items(tid)["items"]
            self.assertIn("z", {item["itemId"] for item in failed if item.get("isRebuildConflict")})
            post("resolve-conflicts", {"taskId": tid, "actions": [{"itemId": "z", "action": "keep_both"}]})
            self.assertTrue(svc.run_next_job_sync())
            book = svc._get_ledger(account)
            rel = book.get_synced_item(tid, "z")["relPath"]
            self.assertNotEqual(rel, "归档/document.txt")
            copy_path = data / "rebuild" / rel
            self.assertEqual(copy_path.read_bytes(), b"")
            post("run", {"taskId": tid})
            self.assertTrue(svc.run_next_job_sync())
            run = svc.list_runs(task_id=tid, limit=1)[0]
            self.assertEqual(run["status"], "succeeded", run)
            self.assertEqual(run["downloadedCount"], 0, run)
            self.assertEqual(book.get_synced_item(tid, "z")["relPath"], rel)
            self.assertEqual({p.name for p in user_dir.iterdir()}, {original.name, copy_path.name})
            self.assertEqual(original.read_bytes(), b"preserve this local file")

    def test_moved_cloud_item_updates_copy_in_its_original_parent_after_restart(self):
        # After a keep-both decision, moving the cloud item does not move the
        # user's local copy. The same basename in the new parent is unrelated.
        v1 = b"cloud v1"
        node = dict(file("f", "report.txt", "a"), size=len(v1), sha1=hashlib.sha1(v1).hexdigest())
        parents = [folder("a", "Old"), folder("b", "New")]
        self.inventory(*parents, node)
        mod = fixture

        def transfer(_client, *, dest_dir, final_filename, expected_sha1, **_):
            self.assertEqual(expected_sha1, node["sha1"])
            (dest_dir / final_filename).write_bytes(v1)

        with patch.object(sys, "path", [str(backend), *sys.path]), mod._isolated_micloud_fixture(
                lambda *_: self.client, retry_backoff_sec=0) as (svc, _, data, account):
            original = data / "rebuild/Old/report.txt"
            original.parent.mkdir(parents=True)
            original.write_bytes(b"user original")
            task = dict(self.task, accountId=account, name="folder move", schedule="manual",
                        enabled=True, driveSyncMode="strict")
            task.pop("id")
            post = lambda route, body: mod.mcb_app._dispatch_post(svc, "/api/tasks/" + route, body)
            with patch("rebuild_drive.download_drive_file", side_effect=transfer):
                tid = post("rebuild/start", task)["taskId"]
                self.assertTrue(svc.run_next_job_sync())
                post("resolve-conflicts", {"taskId": tid, "actions": [{"itemId": "f", "action": "keep_both"}]})
                self.assertTrue(svc.run_next_job_sync())
            rel = svc._get_ledger(account).get_synced_item(tid, "f")["relPath"]
            copy_path = data / "rebuild" / rel
            self.assertEqual(copy_path.read_bytes(), v1)
            post("run", {"taskId": tid})
            self.assertTrue(svc.run_next_job_sync())
            self.assertEqual(svc.list_runs(task_id=tid, limit=1)[0]["status"], "succeeded")
            svc._save_secrets_locked()
            self.assertTrue(svc.close())
            reopened = mod.service.MiCloudBackupService(svc.state_dir, svc.sandbox,
                client_factory=lambda *_: self.client, start_scheduler=False, start_realtime=False,
                retry_backoff_sec=0)
            try:
                changes = [file("f", "report.txt", "b"), file("other", copy_path.name, "b")]
                self.pages["next"] = {"list": changes, "hasMore": False, "syncToken": "v2"}
                reopened.enqueue_task(tid)
                self.assertTrue(reopened.run_next_job_sync())
                run = reopened.list_runs(task_id=tid, limit=1)[0]
                self.assertEqual(self.tokens[-1], "next")  # persisted cursor; delta has no folder nodes
                self.assertEqual(run["status"], "succeeded", run)
                book = reopened._get_ledger(account)
                self.assertEqual(book.get_synced_item(tid, "f")["relPath"], rel)
                self.assertEqual(book.get_synced_item(tid, "other")["relPath"], "New/" + copy_path.name)
                self.assertEqual(copy_path.read_bytes(), b"")
                self.assertEqual((data / "rebuild/New" / copy_path.name).read_bytes(), b"")
                self.assertEqual(original.read_bytes(), b"user original")
            finally:
                reopened.close()


class ContinuedRebuildTest(unittest.TestCase):
    def test_normal_drive_update_keeps_edited_rebuild_copy_and_original(self):
        for mode in ("strict", "smart", "append_only"):
            with self.subTest(mode=mode), fixture._isolated_micloud_fixture(None) as (svc, _, data, aid):
                task = dict(id="t", accountId=aid, taskType="drive", targetDir=ROOT, driveSyncMode=mode)
                book = svc._get_ledger(aid)
                rel = "folder/cloud-copy"
                disk = b"verified disk bytes"
                seed_resolved_rebuild(book, "t", scope=fixture.ledger.rebuild_scope(task),
                    synced_items=[dict(verified("f", rel), diskSha1=digest(disk))],
                    decisions=[decision("f", "folder/original", "keep_both", rel)])
                svc._ledgers.pop(aid).close()
                book = svc._get_ledger(aid)
                folder_dir = data / "backup/folder"
                folder_dir.mkdir(parents=True)
                original, copy = folder_dir / "original", folder_dir / "cloud-copy"
                original.write_bytes(b"local original")
                copy.write_bytes(b"user edited the copy")

                def sync():
                    result = stats()
                    # A genuine zero-byte cloud version exercises publishing without a network client.
                    svc._process_single_drive_file(task=task, client=None, ledger=book, micloud_keys={},
                        item={"id": "f", "parentId": "folder-id", "size": 0, "sha1": digest(b"")},
                        rel_segs=("folder", "original"), top_folder_id="folder-id",
                        cancel_event=threading.Event(), stats=result)
                    return result

                self.assertEqual(sync()["failed"], 1)
                self.assertEqual(book.list_failed_items("t")[0]["errorCode"], "REBUILD_COPY_CHANGED")
                self.assertEqual(book.get_synced_item("t", "f")["diskSha1"], digest(disk))
                self.assertEqual(copy.read_bytes(), b"user edited the copy")
                self.assertEqual(original.read_bytes(), b"local original")

                # The same cloud version can still replace the previously verified disk bytes.
                copy.write_bytes(disk)
                self.assertEqual(sync()["downloaded"], 1)
                self.assertEqual(copy.read_bytes(), b"")
                self.assertEqual(original.read_bytes(), b"local original")
                self.assertEqual(book.get_synced_item("t", "f")["relPath"], rel)
                self.assertEqual(book.list_failed_items("t"), [])

    def test_drive_failed_copy_can_retry_after_user_restores_verified_bytes(self):
        client = mock.Mock()
        node = dict(id="f", type="file", name="original", parentId="0", size=0, sha1=digest(b""))
        client.get_json.return_value = (200, {"code": 0, "data": {"list": [node], "hasMore": False, "syncToken": "next"}})
        with fixture._isolated_micloud_fixture(lambda *_: client) as (svc, _, data, aid):
            tid = svc.save_task(dict(accountId=aid, name="drive", taskType="drive", targetDir=ROOT,
                driveScope="all", driveSyncMode="strict", schedule="manual"))["task"]["id"]
            task, book = svc._tasks[tid], svc._get_ledger(aid)
            svc._prepare_pending_root_for_write(task, ROOT)
            root = data / "backup"
            root.mkdir(exist_ok=True)
            original, copy = root / "original", root / "copy"
            original.write_bytes(b"retain me")
            copy.write_bytes(b"edited locally")
            seed_resolved_rebuild(book, tid, scope=fixture.ledger.rebuild_scope(task), synced_items=[verified("f", "copy")],
                decisions=[decision("f", "original", "keep_both", "copy")])

            def run(mode, status):
                svc.enqueue_task(tid, mode=mode)
                self.assertTrue(svc.run_next_job_sync())
                completed = svc.list_runs(task_id=tid, limit=1)[0]
                self.assertEqual(completed["status"], status, completed)
                self.assertEqual(original.read_bytes(), b"retain me")

            run("sync", "failed")
            self.assertEqual(book.list_failed_items(tid)[0]["errorCode"], "REBUILD_COPY_CHANGED")
            run("retry_failed", "failed")
            self.assertEqual(copy.read_bytes(), b"edited locally")
            self.assertTrue(book.list_failed_items(tid))

            copy.write_bytes(b"version one")
            run("retry_failed", "succeeded")
            self.assertEqual(copy.read_bytes(), b"")
            self.assertEqual(book.get_synced_item(tid, "f")["relPath"], "copy")
            self.assertEqual(book.list_failed_items(tid), [])

    def test_sparse_drive_delta_rechecks_full_inventory_without_publishing_a_fake_empty_file(self):
        client, calls, pages = mock.Mock(), [], {}

        def listing(url):
            token = url.split("syncToken=", 1)[1]
            calls.append(token)
            nodes, cursor = pages[token]
            return 200, {"code": 0, "data": {"list": nodes, "hasMore": False, "syncToken": cursor}}

        client.get_json.side_effect = listing
        with fixture._isolated_micloud_fixture(lambda *_: client) as (svc, _, data, aid):
            tid = svc.save_task(dict(accountId=aid, name="drive", taskType="drive", targetDir=ROOT,
                driveScope="all", driveSyncMode="strict", schedule="manual"))["task"]["id"]
            task, book = svc._tasks[tid], svc._get_ledger(aid)
            svc._prepare_pending_root_for_write(task, ROOT)
            root = data / "backup"
            root.mkdir(exist_ok=True)
            (root / "local").write_bytes(b"retain me")
            (root / "copy").write_bytes(b"version one")
            seed_resolved_rebuild(book, tid, scope=fixture.ledger.rebuild_scope(task), synced_items=[verified("f", "copy")],
                decisions=[decision("f", "local", "keep_both", "copy")])

            def sync(status, cursor, expected):
                svc.enqueue_task(tid)
                self.assertTrue(svc.run_next_job_sync())
                run = svc.list_runs(task_id=tid, limit=1)[0]
                self.assertEqual(run["status"], status, run)
                self.assertEqual(book.get_cursor(tid, "__drive_sync__"), cursor)
                self.assertEqual((root / "copy").read_bytes(), expected)
                self.assertEqual((root / "local").read_bytes(), b"retain me")

            sparse = {"id": "f", "type": "file", "name": "renamed", "parentId": "0"}
            pages[""] = ([sparse], "first")
            sync("failed", "0", b"version one")
            self.assertEqual(book.list_drive_nodes(tid), [])
            pages[""] = ([dict(sparse, sha1=digest(b"version one"))], "first")
            sync("succeeded", "first", b"version one")  # Known content hash, no size.
            pages["first"], pages[""] = ([sparse], "bad-delta"), ([sparse], "bad-full")
            sync("failed", "first", b"version one")
            self.assertEqual(calls[-2:], ["first", ""])
            # A sparse rename event is harmless once a full listing confirms the new size.
            pages[""] = ([dict(sparse, size=0), dict(id="dir", type="folder", name="folder"),
                          dict(id="gone", type="file", status="deleted")], "resolved")
            sync("succeeded", "resolved", b"")
            self.assertEqual(calls[-2:], ["first", ""])

    def test_retained_gallery_version_changes_report_conflict_even_on_next_normal_run(self):
        with fixture._isolated_micloud_fixture(lambda *_: self.fail("unauthorized cloud access")) as (svc, _, data, aid):
            task = dict(accountId=aid, taskType="gallery", targetDir=ROOT, id="t")
            book = svc._get_ledger(aid)
            seed_resolved_rebuild(book, "t", synced_items=[], decisions=[decision("a", "相册/x.jpg")],
                                  scope=fixture.ledger.rebuild_scope(task))
            dst = data / "backup" / "相册" / "x.jpg"
            dst.parent.mkdir(parents=True)
            dst.write_bytes(b"owner original")
            with mock.patch.object(fixture.service, "download_and_decrypt_item", side_effect=AssertionError("must not download")):
                for cloud_sha, failed in ((None, 0), (digest(b"version one"), 0), (digest(b"version two"), 1),
                                          (None, 1), ("unknown", 1), (digest(b"version two"), 1), (digest(b"version one"), 0)):
                    result = stats()
                    svc._process_single_item(task=task, client=None, ledger=book, gallery_keys={}, album_names={},
                        item={"id": "a", "fileName": "x.jpg", "sha1": cloud_sha}, album_id="album", is_shared=False,
                        cancel_event=threading.Event(), stats=result)
                    self.assertEqual(result["failed"], failed)
                    self.assertEqual(result["skipped"], 1 - failed)
                    self.assertIsNone(book.get_synced_item("t", "a"))
                    self.assertEqual(dst.read_bytes(), b"owner original")
                    self.assertEqual([r["errorCode"] for r in book.list_failed_items("t")],
                                     ["REBUILD_LOCAL_RETAINED"] if failed else [])

    def test_normal_recording_replaces_only_verified_rebuild_copy_on_cloud_update(self):
        with fixture._isolated_micloud_fixture(lambda *_: self.fail("unauthorized cloud access")) as (svc, _, data, aid):
            task = dict(accountId=aid, taskType="recorder", targetDir=ROOT, id="t", dirPreset="flat")
            book = svc._get_ledger(aid)
            copy = "new/cloud.mp3"
            seed_resolved_rebuild(book, "t", synced_items=[verified("a", copy, album="recorder")],
                decisions=[decision("a", "new/original.mp3", "keep_both", copy, album="recorder")],
                scope=fixture.ledger.rebuild_scope(task))
            root = data / "backup"
            (root / "new").mkdir(parents=True)
            original = root / "new" / "original.mp3"
            original.write_bytes(b"retained")
            (root / copy).write_bytes(b"version one")

            def download(_c, item, **opts):
                self.assertEqual(opts["force_target_path"], root / copy)
                self.assertEqual(opts["ensure_dest_dir"](), (root / copy).parent)
                self.assertTrue(opts["path_allowed"](root / copy))
                self.assertFalse(opts["path_allowed"](original))
                opts["force_target_path"].write_bytes(b"version two")
                return dict(status="downloaded", fileName="cloud.mp3", fileSize=11, bytes=11, sha1=item["sha1"])

            with mock.patch.object(fixture.service, "download_and_decrypt_recording", side_effect=download) as dl:
                for _n in range(2):
                    svc._process_single_recording(task=task, client=None, ledger=book, micloud_keys={}, item={
                        "id": "a", "fileName": "renamed.mp3", "sha1": digest(b"version two"), "category": "recorder"},
                        cancel_event=threading.Event(), stats=stats())
                self.assertEqual(dl.call_count, 1)
            self.assertEqual(original.read_bytes(), b"retained")
            self.assertEqual(book.get_synced_item("t", "a")["relPath"], copy)

    def test_structured_master_reads_and_writes_actual_copy_not_local_original(self):
        with fixture._isolated_micloud_fixture(lambda *_: self.fail("unauthorized cloud access")) as (svc, _, data, aid):
            task = dict(accountId=aid, taskType="calllog", targetDir=ROOT, id="t", calllogLookupContacts=False, calllogExportCsv=False)
            book = svc._get_ledger(aid)
            old = b'{"count":0,"records":[]}'
            copy = "calllog_rebuild.json"
            seed_resolved_rebuild(book, "t", synced_items=[verified("calllog:json", copy, old, album="calllog")],
                decisions=[decision("calllog:json", "calllog_archive.json", "keep_both", copy, old, album="calllog")],
                scope=fixture.ledger.rebuild_scope(task))
            root = data / "backup"
            root.mkdir()
            (root / copy).write_bytes(old)
            (root / "calllog_archive.json").write_text("NOT JSON")
            with mock.patch.object(fixture.service, "list_calllogs", return_value=[]):
                svc._execute_calllog_sync(task=task, client=None, ledger=book, micloud_keys={}, cancel_event=threading.Event(), stats=stats())
            self.assertEqual((root / "calllog_archive.json").read_text(), "NOT JSON")
            self.assertEqual(json.loads((root / copy).read_bytes())["records"], [])
            self.assertEqual(book.get_synced_item("t", "calllog:json")["relPath"], copy)

    def test_foreign_structured_path_cannot_be_adopted_by_future_item(self):
        with fixture._isolated_micloud_fixture(lambda *_: self.fail("unauthorized cloud access")) as (svc, _, data, aid):
            task = dict(accountId=aid, taskType="contact", targetDir=ROOT, id="t")
            book = svc._get_ledger(aid)
            seed_resolved_rebuild(book, "t", synced_items=[], decisions=[decision("local:foreign", "contacts_latest.json", album="local")],
                                  scope=fixture.ledger.rebuild_scope(task))
            root = data / "backup"
            root.mkdir()
            (root / "contacts_latest.json").write_bytes(b"foreign")
            result = stats()
            changed = svc._write_versioned_structured_file(task_id="t", ledger=book, item_id="contact:json", album_id="contact",
                root_logical=ROOT, rel_path="contacts_latest.json", is_absolute_rel=False, file_name="contacts_latest.json",
                data=b"cloud", media_type="document", mime_type="application/json", mtime_ms=0, archive_history=False,
                cancel_event=threading.Event(), stats=result)
            self.assertFalse(changed)
            self.assertEqual(result["failed"], 1)
            self.assertIsNone(book.get_synced_item("t", "contact:json"))
            self.assertEqual((root / "contacts_latest.json").read_bytes(), b"foreign")

    def test_sidecar_only_copy_updates_with_already_synced_primary(self):
        render_xmp_sidecar = fixture.xmp.render_xmp_sidecar
        with fixture._isolated_micloud_fixture(lambda *_: self.fail("must not download")) as (svc, _, data, aid):
            task = dict(accountId=aid, taskType="gallery", targetDir=ROOT, id="t", xmpSidecar=True)
            book = svc._get_ledger(aid)
            item = {"id": "a", "fileName": "photo.jpg", "sha1": digest(b"version one"), "geoInfo": {"address": "new"}}
            old = render_xmp_sidecar({**item, "geoInfo": {"address": "old"}}, album_name="album")
            actual = "photo.rebuild.xmp"
            side = decision("sidecar:a", "photo.jpg.xmp", "keep_both", actual, old)
            seed_resolved_rebuild(book, "t", scope=fixture.ledger.rebuild_scope(task), synced_items=[verified("a", "photo.jpg")],
                                  decisions=[dict(side, generated=True)])
            root = data / "backup"
            root.mkdir()
            (root / "photo.jpg").write_bytes(b"version one")
            (root / "photo.jpg.xmp").write_bytes(b"retained")
            (root / actual).write_bytes(old)
            with mock.patch.object(fixture.service, "download_and_decrypt_item", side_effect=AssertionError("must not download")):
                svc._process_single_item(task=task, client=None, ledger=book, gallery_keys={}, album_names={"album": "album"},
                    item=item, album_id="album", is_shared=False, cancel_event=threading.Event(), stats=stats())
            self.assertEqual((root / actual).read_bytes(), render_xmp_sidecar(item, album_name="album"))
            self.assertEqual((root / "photo.jpg.xmp").read_bytes(), b"retained")
            self.assertIsNone(book.get_synced_item("t", "sidecar:a"))

            item["geoInfo"] = {"address": "changed again"}
            mkstemp = tempfile.mkstemp

            def edit_while_staging(*args, **kwargs):
                (root / actual).write_bytes(b"edited before publication")
                return mkstemp(*args, **kwargs)

            result = stats()
            with mock.patch.object(tempfile, "mkstemp", side_effect=edit_while_staging):
                svc._process_single_item(task=task, client=None, ledger=book, gallery_keys={}, album_names={"album": "album"},
                    item=item, album_id="album", is_shared=False, cancel_event=threading.Event(), stats=result)
            self.assertEqual(result["failed"], 1)
            self.assertEqual((root / actual).read_bytes(), b"edited before publication")
            self.assertEqual(book.list_failed_items("t")[0]["errorCode"], "REBUILD_COPY_CHANGED")

    def test_later_foreign_contact_snapshot_not_opened_or_pruned(self):
        import contacts
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for suffix in ("vcf", "json"):
                (root / f"contacts_20260101_010101.{suffix}").write_bytes(b"foreign")
            preserve = lambda path: True
            with mock.patch.object(contacts, "_is_valid_snapshot_pair", side_effect=AssertionError("protected files not read")):
                self.assertEqual(contacts.inspect_contact_snapshots(root, exclude=preserve), ([], []))
                self.assertEqual(contacts.prune_contact_snapshots(root, 1, preserve=preserve), 0)
            self.assertEqual(len(list(root.iterdir())), 2)

    def test_retry_failed_only_skips_task_after_transition_to_rebuild_pending_and_preserves_cancelled(self):
        mcb_app = fixture.mcb_app

        with fixture._isolated_micloud_fixture(lambda *_: self.fail("must not hit cloud")) as (svc, _, _, aid):
            tid = svc.save_task(dict(
                accountId=aid,
                name="gallery-retry-guard",
                taskType="gallery",
                selectedAlbumIds=["album_1"],
                targetDir=ROOT,
                schedule="manual",
            ))["task"]["id"]
            book = svc._get_ledger(aid)
            book.record_failed_item(
                task_id=tid,
                item_id="ordinary_1",
                album_id="album_1",
                is_shared=False,
                file_name="IMG_0001.jpg",
                error_code="NETWORK_ERROR",
                error_message="temporary",
                attempts=1,
                item_json="{}",
            )

            # Before transitioning to rebuildPending, retryFailedOnly enqueues retry_failed normally.
            res_ok = mcb_app._dispatch_post(svc, "/api/tasks/retry-failed", {"taskId": tid, "retryFailedOnly": True})
            self.assertEqual(res_ok, {"queued": True, "taskId": tid, "mode": "retry_failed"})
            self.assertEqual(len(svc._queue), 1)
            self.assertEqual(svc._queue[0]["mode"], "retry_failed")
            svc.stop_task(tid)
            self.assertEqual(len(svc._queue), 0)

            # Transition the task to rebuildPending with a cancelled rebuild state.
            with svc._lock:
                updated = dict(
                    svc._tasks[tid],
                    rebuildPending=True,
                    lastRunStatus="cancelled",
                    lastRunMessage="原位重建已取消",
                )
                svc._persist_task_locked(tid, updated, reset_target=False)

            res_skip = mcb_app._dispatch_post(svc, "/api/tasks/retry-failed", {"taskId": tid, "retryFailedOnly": True})
            self.assertEqual(res_skip["queued"], False)
            self.assertEqual(res_skip["skipped"], True)
            self.assertEqual(res_skip["rebuildPending"], True)
            self.assertEqual(res_skip["reason"], "rebuild_pending")
            self.assertEqual(res_skip["mode"], "retry_failed")
            self.assertEqual(len(svc._queue), 0)
            self.assertEqual(svc._tasks[tid]["lastRunStatus"], "cancelled")
            self.assertEqual(svc._tasks[tid]["lastRunMessage"], "原位重建已取消")

            # Existing default behavior (without retryFailedOnly) remains backwards-compatible.
            res_legacy = mcb_app._dispatch_post(svc, "/api/tasks/retry-failed", {"taskId": tid})
            self.assertEqual(res_legacy, {"queued": True, "taskId": tid, "mode": "rebuild_sync"})
            self.assertEqual(len(svc._queue), 1)
            self.assertEqual(svc._queue[0]["mode"], "rebuild_sync")

"""The next ordinary sync (not just the apply response) must honour rebuild choices."""
from __future__ import annotations

import hashlib
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

if __package__:
    from . import test_micloudbackup_backend as f
else:
    import test_micloudbackup_backend as f

ROOT = "/nas/pool0/u100/data/backup"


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
            book.record_rebuild_local_only(task_id, iid, choice["albumId"], choice["relPath"])
            continue
        book.record_rebuild_conflict(
            task_id, iid, choice["albumId"], False, choice["relPath"].rsplit("/", 1)[-1],
            choice["relPath"], "REBUILD_CONFLICT", "synthetic fixture", "{}", choice["cloudSha1"])
        action = choice["action"]
        row = rows.pop(iid, None)
        book.resolve_rebuild_conflict(task_id, iid, action, actual_path=choice.get("actualPath", ""),
            cloud_sha1=choice["cloudSha1"], synced_row=row,
            disk_sha1=choice["cloudSha1"] if choice.get("generated") and action != "keep_local" else "")
    for row in rows.values():
        book.record_synced_item(task_id=task_id, item_id=row["itemId"], album_id=row["albumId"],
            is_shared=row.get("isShared", False), file_name=row["fileName"], rel_path=row["relPath"],
            size_bytes=row["sizeBytes"], sha1=row["sha1"], disk_sha1=row["diskSha1"],
            date_taken_ms=row.get("dateTakenMs", 0))
    book.commit_rebuild_manifest(task_id, scope=scope)


class ContinuedRebuildTest(unittest.TestCase):
    def test_normal_drive_update_keeps_edited_rebuild_copy_and_original(self):
        for mode in ("strict", "smart", "append_only"):
            with self.subTest(mode=mode), f._isolated_micloud_fixture(None) as (svc, _, data, aid):
                task = dict(id="t", accountId=aid, taskType="drive", targetDir=ROOT, driveSyncMode=mode)
                book = svc._get_ledger(aid)
                rel = "folder/cloud-copy"
                disk = b"verified disk bytes"
                seed_resolved_rebuild(book, "t", scope=f.ledger.rebuild_scope(task),
                    synced_items=[dict(verified("f", rel), diskSha1=digest(disk))],
                    decisions=[decision("f", "folder/original", "keep_both", rel)])
                svc._ledgers.pop(aid).close()
                book = svc._get_ledger(aid)
                folder = data / "backup/folder"
                folder.mkdir(parents=True)
                original, copy = folder / "original", folder / "cloud-copy"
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
        client.get_json.return_value = (200, {"code":0, "data":{"list":[node], "hasMore":False, "syncToken":"next"}})
        with f._isolated_micloud_fixture(lambda *_: client) as (svc, _, data, aid):
            tid = svc.save_task(dict(accountId=aid, name="drive", taskType="drive", targetDir=ROOT,
                driveScope="all", driveSyncMode="strict", schedule="manual"))["task"]["id"]
            task, book = svc._tasks[tid], svc._get_ledger(aid)
            svc._prepare_pending_root_for_write(task, ROOT)
            root = data/"backup"
            root.mkdir(exist_ok=True)
            original, copy = root/"original", root/"copy"
            original.write_bytes(b"retain me")
            copy.write_bytes(b"edited locally")
            seed_resolved_rebuild(book, tid, scope=f.ledger.rebuild_scope(task), synced_items=[verified("f", "copy")],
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
        with f._isolated_micloud_fixture(lambda *_: client) as (svc, _, data, aid):
            tid = svc.save_task(dict(accountId=aid, name="drive", taskType="drive", targetDir=ROOT,
                driveScope="all", driveSyncMode="strict", schedule="manual"))["task"]["id"]
            task, book = svc._tasks[tid], svc._get_ledger(aid)
            svc._prepare_pending_root_for_write(task, ROOT)
            root = data / "backup"
            root.mkdir(exist_ok=True)
            (root / "local").write_bytes(b"retain me")
            (root / "copy").write_bytes(b"version one")
            seed_resolved_rebuild(book, tid, scope=f.ledger.rebuild_scope(task), synced_items=[verified("f", "copy")],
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
        with f._isolated_micloud_fixture(lambda *_: self.fail("unauthorized cloud access")) as (svc, _, data, aid):
            task = dict(accountId=aid, taskType="gallery", targetDir=ROOT, id="t")
            book = svc._get_ledger(aid)
            seed_resolved_rebuild(book, "t", synced_items=[], decisions=[decision("a","相册/x.jpg")], scope=f.ledger.rebuild_scope(task))
            dst = data / "backup" / "相册" / "x.jpg"; dst.parent.mkdir(parents=True); dst.write_bytes(b"owner original")
            with mock.patch.object(f.service,"download_and_decrypt_item",side_effect=AssertionError("must not download")):
                for cloud_sha, failed in ((None,0), (digest(b"version one"),0), (digest(b"version two"),1),
                                          (None,1), ("unknown",1), (digest(b"version two"),1), (digest(b"version one"),0)):
                    result = stats()
                    svc._process_single_item(task=task, client=None, ledger=book, gallery_keys={}, album_names={},
                        item={"id":"a","fileName":"x.jpg","sha1":cloud_sha}, album_id="album", is_shared=False,
                        cancel_event=threading.Event(), stats=result)
                    self.assertEqual(result["failed"], failed)
                    self.assertEqual(result["skipped"], 1-failed)
                    self.assertFalse(book.is_item_synced("t","a"))
                    self.assertEqual(dst.read_bytes(),b"owner original")
                    self.assertEqual([r["errorCode"] for r in book.list_failed_items("t")],
                                     ["REBUILD_LOCAL_RETAINED"] if failed else [])

    def test_normal_recording_replaces_only_verified_rebuild_copy_on_cloud_update(self):
        with f._isolated_micloud_fixture(lambda *_: self.fail("unauthorized cloud access")) as (svc, _, data, aid):
            task = dict(accountId=aid, taskType="recorder", targetDir=ROOT, id="t", dirPreset="flat")
            book = svc._get_ledger(aid)
            copy = "new/cloud.mp3"
            seed_resolved_rebuild(book, "t", synced_items=[verified("a",copy,album="recorder")],
                decisions=[decision("a","new/original.mp3","keep_both",copy,album="recorder")],
                scope=f.ledger.rebuild_scope(task))
            root = data/"backup"; (root/"new").mkdir(parents=True); original=root/"new"/"original.mp3"
            original.write_bytes(b"retained"); (root/copy).write_bytes(b"version one")
            def download(_c,item,**opts):
                self.assertEqual(opts["force_target_path"],root/copy)
                self.assertEqual(opts["ensure_dest_dir"](),(root/copy).parent)
                self.assertTrue(opts["path_allowed"](root/copy))
                self.assertFalse(opts["path_allowed"](original))
                opts["force_target_path"].write_bytes(b"version two")
                return dict(status="downloaded",fileName="cloud.mp3",fileSize=11,bytes=11,sha1=item["sha1"])
            with mock.patch.object(f.service,"download_and_decrypt_recording",side_effect=download) as dl:
                for _n in range(2):
                    svc._process_single_recording(task=task,client=None,ledger=book,micloud_keys={},item={
                        "id":"a","fileName":"renamed.mp3","sha1":digest(b"version two"),"category":"recorder"},
                        cancel_event=threading.Event(),stats=stats())
                self.assertEqual(dl.call_count,1)
            self.assertEqual(original.read_bytes(),b"retained")
            self.assertEqual(book.get_synced_item("t","a")["relPath"],copy)

    def test_structured_master_reads_and_writes_actual_copy_not_local_original(self):
        with f._isolated_micloud_fixture(lambda *_: self.fail("unauthorized cloud access")) as (svc, _, data, aid):
            task=dict(accountId=aid,taskType="calllog",targetDir=ROOT,id="t",calllogLookupContacts=False,calllogExportCsv=False)
            book=svc._get_ledger(aid)
            old=b'{"count":0,"records":[]}'
            copy="calllog_rebuild.json"
            seed_resolved_rebuild(book, "t",synced_items=[verified("calllog:json",copy,old,album="calllog")],
                decisions=[decision("calllog:json","calllog_archive.json","keep_both",copy,old,album="calllog")],
                scope=f.ledger.rebuild_scope(task))
            root=data/"backup"; root.mkdir(); (root/copy).write_bytes(old); (root/"calllog_archive.json").write_text("NOT JSON")
            with mock.patch.object(f.service,"list_calllogs",return_value=[]):
                svc._execute_calllog_sync(task=task,client=None,ledger=book,micloud_keys={},cancel_event=threading.Event(),stats=stats())
            self.assertEqual((root/"calllog_archive.json").read_text(),"NOT JSON")
            self.assertEqual(json.loads((root/copy).read_bytes())["records"],[])
            self.assertEqual(book.get_synced_item("t","calllog:json")["relPath"],copy)

    def test_foreign_structured_path_cannot_be_adopted_by_future_item(self):
        with f._isolated_micloud_fixture(lambda *_: self.fail("unauthorized cloud access")) as (svc, _, data, aid):
            task=dict(accountId=aid,taskType="contact",targetDir=ROOT,id="t")
            book=svc._get_ledger(aid)
            seed_resolved_rebuild(book, "t",synced_items=[],decisions=[decision("local:foreign","contacts_latest.json",album="local")],
                                scope=f.ledger.rebuild_scope(task))
            root=data/"backup";root.mkdir();(root/"contacts_latest.json").write_bytes(b"foreign")
            result=stats()
            changed=svc._write_versioned_structured_file(task_id="t",ledger=book,item_id="contact:json",album_id="contact",
                root_logical=ROOT,rel_path="contacts_latest.json",is_absolute_rel=False,file_name="contacts_latest.json",
                data=b"cloud",media_type="document",mime_type="application/json",mtime_ms=0,archive_history=False,
                cancel_event=threading.Event(),stats=result)
            self.assertFalse(changed);self.assertEqual(result["failed"],1)
            self.assertFalse(book.is_item_synced("t","contact:json"))
            self.assertEqual((root/"contacts_latest.json").read_bytes(),b"foreign")

    def test_sidecar_only_copy_updates_with_already_synced_primary(self):
        render_xmp_sidecar = f.xmp.render_xmp_sidecar
        with f._isolated_micloud_fixture(lambda *_: self.fail("must not download")) as (svc, _, data, aid):
            task = dict(accountId=aid, taskType="gallery", targetDir=ROOT, id="t", xmpSidecar=True)
            book = svc._get_ledger(aid)
            item = {"id":"a", "fileName":"photo.jpg", "sha1":digest(b"version one"), "geoInfo":{"address":"new"}}
            old = render_xmp_sidecar({**item, "geoInfo":{"address":"old"}}, album_name="album")
            actual = "photo.rebuild.xmp"
            side = decision("sidecar:a", "photo.jpg.xmp", "keep_both", actual, old)
            seed_resolved_rebuild(book, "t",scope=f.ledger.rebuild_scope(task),synced_items=[verified("a","photo.jpg")],
                                decisions=[dict(side,generated=True)])
            root=data/"backup";root.mkdir();(root/"photo.jpg").write_bytes(b"version one");(root/"photo.jpg.xmp").write_bytes(b"retained");(root/actual).write_bytes(old)
            with mock.patch.object(f.service,"download_and_decrypt_item",side_effect=AssertionError("must not download")):
                svc._process_single_item(task=task,client=None,ledger=book,gallery_keys={},album_names={"album":"album"},
                    item=item,album_id="album",is_shared=False,cancel_event=threading.Event(),stats=stats())
            self.assertEqual((root/actual).read_bytes(), render_xmp_sidecar(item, album_name="album"))
            self.assertEqual((root/"photo.jpg.xmp").read_bytes(),b"retained")
            self.assertFalse(book.is_item_synced("t", "sidecar:a"))

            item["geoInfo"] = {"address": "changed again"}
            mkstemp = tempfile.mkstemp
            def edit_while_staging(*args, **kwargs):
                (root/actual).write_bytes(b"edited before publication")
                return mkstemp(*args, **kwargs)
            result = stats()
            with mock.patch.object(tempfile, "mkstemp", side_effect=edit_while_staging):
                svc._process_single_item(task=task, client=None, ledger=book, gallery_keys={}, album_names={"album":"album"},
                    item=item, album_id="album", is_shared=False, cancel_event=threading.Event(), stats=result)
            self.assertEqual(result["failed"], 1)
            self.assertEqual((root/actual).read_bytes(), b"edited before publication")
            self.assertEqual(book.list_failed_items("t")[0]["errorCode"], "REBUILD_COPY_CHANGED")

    def test_later_foreign_contact_snapshot_not_opened_or_pruned(self):
        import contacts
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            for suffix in ("vcf","json"):
                (root/f"contacts_20260101_010101.{suffix}").write_bytes(b"foreign")
            preserve=lambda path: True
            with mock.patch.object(contacts, "_is_valid_snapshot_pair", side_effect=AssertionError("protected files not read")):
                self.assertEqual(contacts.inspect_contact_snapshots(root, exclude=preserve),([],[]))
                self.assertEqual(contacts.prune_contact_snapshots(root, 1, preserve=preserve),0)
            self.assertEqual(len(list(root.iterdir())),2)

    def test_retry_failed_only_skips_task_after_transition_to_rebuild_pending_and_preserves_cancelled(self):
        mcb_app = f.mcb_app

        with f._isolated_micloud_fixture(lambda *_: self.fail("must not hit cloud")) as (svc, _, _, aid):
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

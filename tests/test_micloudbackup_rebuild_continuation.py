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


class ContinuedRebuildTest(unittest.TestCase):
    def test_receipt_decisions_and_verified_rows_rollback_together_and_survive_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "book.db"
            book = f.ledger.AccountLedger(path)
            scope = f.ledger.rebuild_scope(dict(accountId="me", taskType="gallery", targetDir=ROOT))
            def publish():
                raise OSError("config failed")
            args = dict(scope=scope, synced_items=[verified("a","cloud.jpg")],
                        decisions=[decision("a", "Photo.jpg", "keep_both", "cloud.jpg"),
                                   decision("b", "foreign")])
            with self.assertRaises(OSError):
                book.commit_rebuild("t", before_commit=publish, **args)
            self.assertFalse(book.get_rebuild_committed("t"))
            self.assertIsNone(book.get_rebuild_decision("t","a"))
            book.commit_rebuild("t", **args)
            book.close()
            book = f.ledger.AccountLedger(path)
            self.addCleanup(book.close)
            self.assertTrue(book.get_rebuild_committed("t"))
            self.assertTrue(book.is_rebuild_path_retained("t","PHOTO.JPG."))
            self.assertTrue(book.is_rebuild_path_retained("t","foreign/blocked/file"))
            self.assertTrue(book.is_rebuild_path_retained("t","cloud.jpg", item_id="other"))
            self.assertFalse(book.is_rebuild_path_retained("t","cloud.jpg", item_id="a"))
            self.assertEqual(book.get_rebuild_decision("t","a")["actualPath"], "cloud.jpg")
            self.assertFalse(book.is_item_synced("t", "b"))
            book.delete_task_records("t", retain_rebuild_scope=scope)
            self.assertFalse(book.get_rebuild_committed("t"))
            self.assertIsNone(book.get_rebuild_decision("t","a"))
            self.assertEqual([r["itemId"] for r in book.get_rebuild_evidence(scope)], ["a"])
            book.commit_rebuild("empty", synced_items=())
            self.assertTrue(book.get_rebuild_committed("empty"))

    def test_retained_gallery_version_changes_report_conflict_even_on_next_normal_run(self):
        with f._isolated_micloud_fixture(lambda *_: self.fail("unauthorized cloud access")) as (svc, _, data, aid):
            task = dict(accountId=aid, taskType="gallery", targetDir=ROOT, id="t")
            book = svc._get_ledger(aid)
            book.commit_rebuild("t", synced_items=[], decisions=[decision("a","相册/x.jpg")], scope=f.ledger.rebuild_scope(task))
            dst = data / "backup" / "相册" / "x.jpg"; dst.parent.mkdir(parents=True); dst.write_bytes(b"owner original")
            with mock.patch.object(f.service,"download_and_decrypt_item",side_effect=AssertionError("must not download")):
                for raw,failed in [(b"version one",0),(b"version two",1)]:
                    result = stats()
                    svc._process_single_item(task=task, client=None, ledger=book, gallery_keys={}, album_names={},
                        item={"id":"a","fileName":"x.jpg","sha1":digest(raw)}, album_id="album", is_shared=False,
                        cancel_event=threading.Event(), stats=result)
                    self.assertEqual(result["failed"], failed)
                    self.assertEqual(result["skipped"], 1-failed)
                    self.assertFalse(book.is_item_synced("t","a"))
                    self.assertEqual(dst.read_bytes(),b"owner original")
                self.assertEqual(book.list_failed_items("t")[0]["errorCode"],"REBUILD_LOCAL_RETAINED")

    def test_normal_recording_replaces_only_verified_rebuild_copy_on_cloud_update(self):
        with f._isolated_micloud_fixture(lambda *_: self.fail("unauthorized cloud access")) as (svc, _, data, aid):
            task = dict(accountId=aid, taskType="recorder", targetDir=ROOT, id="t", dirPreset="flat")
            book = svc._get_ledger(aid)
            copy = "new/cloud.mp3"
            book.commit_rebuild("t", synced_items=[verified("a",copy,album="recorder")],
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
            book.commit_rebuild("t",synced_items=[verified("calllog:json",copy,old,album="calllog")],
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
            book.commit_rebuild("t",synced_items=[],decisions=[decision("local:foreign","contacts_latest.json",album="local")],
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
            book.commit_rebuild("t",scope=f.ledger.rebuild_scope(task),synced_items=[verified("a","photo.jpg")],
                                decisions=[dict(side,generated=True)])
            root=data/"backup";root.mkdir();(root/"photo.jpg.xmp").write_bytes(b"retained");(root/actual).write_bytes(old)
            with mock.patch.object(f.service,"download_and_decrypt_item",side_effect=AssertionError("must not download")):
                svc._process_single_item(task=task,client=None,ledger=book,gallery_keys={},album_names={"album":"album"},
                    item=item,album_id="album",is_shared=False,cancel_event=threading.Event(),stats=stats())
            self.assertEqual((root/actual).read_bytes(), render_xmp_sidecar(item, album_name="album"))
            self.assertEqual((root/"photo.jpg.xmp").read_bytes(),b"retained")
            self.assertFalse(book.is_item_synced("t", "sidecar:a"))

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

    def test_conflicting_generated_and_retained_paths_rollback_regardless_of_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            book=f.ledger.AccountLedger(Path(tmp)/"book.db");self.addCleanup(book.close)
            generated=dict(decision("sidecar:a","dir/original","keep_both","dir/cloud.xmp"),generated=True)
            retained=decision("local:owned","dir/CLOUD.XMP")
            for choices in ([generated,retained], [retained,generated]):
                with self.assertRaises(ValueError):
                    book.commit_rebuild("t",synced_items=[],decisions=choices)
                self.assertFalse(book.get_rebuild_committed("t"))

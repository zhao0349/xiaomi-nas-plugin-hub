"""Offline evidence lifecycle tests using the actual task service and SQLite database."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

if __package__:
    from . import test_micloudbackup_backend as fixture
else:
    import test_micloudbackup_backend as fixture

ledger = fixture.ledger
service = fixture.service
ROOT = "/nas/pool0/u100/data/backup"


def sha(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


def gallery_task(**changes):
    return {"accountId": "fixture", "taskType": "gallery", "targetDir": ROOT,
            "selectedAlbumIds": ["album"], "dirPreset": "album_flat", "exifBackfillJpeg": True,
            **changes}


def record(book, tid, item, rel, *, album="album", cloud=b"remote", disk=b"modified disk"):
    book.record_synced_item(task_id=tid, item_id=item, album_id=album, is_shared=False,
                            file_name=rel.rsplit("/", 1)[-1], rel_path=rel, size_bytes=len(disk),
                            sha1=sha(cloud), disk_sha1=sha(disk), media_type="image",
                            mime_type="image/jpeg", date_taken_ms=1234)


class RetiredRebuildEvidenceTest(unittest.TestCase):
    def test_task_delete_retains_only_same_scope_evidence_and_keeps_normal_guard(self):
        def no_cloud(*args):
            raise AssertionError("cloud client must not be created")

        with fixture._isolated_micloud_fixture(no_cloud) as (svc, root, data, aid):
            payload = gallery_task(accountId=aid, name="相册")
            tid = svc.save_task(payload)["task"]["id"]
            scope = ledger.rebuild_scope(svc._tasks[tid])
            target = data / "backup"
            target.mkdir()
            (target / "photo.jpg").write_bytes(b"modified disk")
            book = svc._get_ledger(aid)
            record(book, tid, "photo", "photo.jpg")
            record(book, tid, "deleted", "deleted.jpg")
            book.mark_items_cloud_deleted(tid, ["deleted"])
            book.set_cursor(tid, "album", "old-cursor")
            book.record_failed_item(task_id=tid, item_id="broken", album_id="album", is_shared=False,
                                    file_name="broken.jpg", error_code="fixture", error_message="fixture",
                                    attempts=1, item_json='{"payload":"must not survive task deletion"}')

            self.assertEqual(svc.delete_task(tid), {"deleted": True})
            self.assertEqual((target / "photo.jpg").read_bytes(), b"modified disk")
            self.assertEqual(book.count_synced(tid), 0)
            self.assertFalse(book.find_known_disk_sha1s("photo"))
            self.assertEqual(book.get_cursor(tid, "album"), "0")
            self.assertEqual(book.list_failed_items(tid), [])
            evidence = book.get_rebuild_evidence(scope)
            self.assertEqual([(row["itemId"], row["relPath"], row["sha1"], row["diskSha1"], row["sizeBytes"])
                              for row in evidence], [("photo", "photo.jpg", sha(b"remote"), sha(b"modified disk"), 13)])
            # Schedule/name changes do not change output identity; scope, roots and layout do.
            self.assertEqual(book.get_rebuild_evidence(ledger.rebuild_scope(gallery_task(
                accountId=aid, name="Renamed", schedule="daily"))), evidence)
            for variant in (dict(accountId="other"), dict(taskType="drive"), dict(targetDir=ROOT + "2"),
                            dict(targetDir=ROOT.upper()), dict(dirPreset="ym_flat"), dict(exifBackfillJpeg=False),
                            dict(selectedAlbumIds=["different"])):
                self.assertEqual(book.get_rebuild_evidence(ledger.rebuild_scope(gallery_task(**variant))), [])
            with self.assertRaises(service.MiCloudError) as rejected:
                svc.save_task(payload)
            self.assertEqual(rejected.exception.code, "TASK_DIR_NOT_EMPTY")
            # The evidence is persistent, not an in-memory task tombstone.
            reopened = ledger.AccountLedger(book.db_path)
            try:
                self.assertEqual(reopened.get_rebuild_evidence(scope), evidence)
                self.assertEqual(reopened.journal_mode(), "delete")
            finally:
                reopened.close()
            db = book.db_path
            svc.delete_account(aid)
            self.assertFalse(db.exists())

    def test_delete_config_failure_rolls_back_evidence_and_old_ledger(self):
        with fixture._isolated_micloud_fixture(lambda *_: None) as (svc, _, data, aid):
            task_id = svc.save_task(gallery_task(accountId=aid, name="Fixture"))["task"]["id"]
            scope = ledger.rebuild_scope(svc._tasks[task_id])
            book = svc._get_ledger(aid)
            record(book, task_id, "current", "current.jpg")
            config_before = svc._config_path.read_bytes()
            # A prior retired snapshot must also survive rollback.
            record(book, "earlier", "prior", "prior.jpg")
            book.delete_task_records("earlier", retain_rebuild_scope=scope)
            with mock.patch.object(svc, "_save_config_locked", side_effect=OSError("fixture write failed")):
                with self.assertRaises(service.MiCloudError) as failed:
                    svc.delete_task(task_id)
            self.assertEqual(failed.exception.code, "TASK_DELETE_SAVE_FAILED")
            self.assertIn(task_id, svc._tasks)
            self.assertEqual(svc._config_path.read_bytes(), config_before)
            self.assertTrue(book.is_item_synced(task_id, "current"))
            self.assertEqual([r["itemId"] for r in book.get_rebuild_evidence(scope)], ["prior"])
            svc.delete_task(task_id)
            self.assertEqual([r["itemId"] for r in book.get_rebuild_evidence(scope)], ["current"])

    def test_private_history_never_promoted_to_new_root_or_main(self):
        with tempfile.TemporaryDirectory() as tmp:
            book = ledger.AccountLedger(Path(tmp) / "fixture.sqlite3")
            self.addCleanup(book.close)
            private = ROOT + "/.private"
            scope = ledger.rebuild_scope(gallery_task(includePrivateAlbum=True, privateEffectivePath=private))
            record(book, "old", "current", private + "/secret.jpg", album="1000")
            record(book, "old", "old_private", ROOT + "/old_private/secret.jpg", album="1000")
            record(book, "old", "outside", ROOT + "2/outside.jpg")
            record(book, "old", "wrong_owner", ".PRIVATE/secret.jpg")
            record(book, "old", "normal", "normal.jpg")
            book.delete_task_records("old", retain_rebuild_scope=scope)
            self.assertEqual([r["itemId"] for r in book.get_rebuild_evidence(scope)], ["normal"])
            self.assertEqual([(r["itemId"], r["relPath"]) for r in book.get_rebuild_evidence(scope, private)],
                             [("current", "secret.jpg")])
            self.assertEqual(book.get_rebuild_evidence(scope, ROOT + "/old_private"), [])
            changed = ledger.rebuild_scope(gallery_task(includePrivateAlbum=True, privateEffectivePath=ROOT + "/new_private"))
            self.assertEqual(book.get_rebuild_evidence(changed), [])

    def test_legacy_schema_does_not_invent_transformed_disk_sha1(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "legacy.sqlite3"
            with sqlite3.connect(path) as conn:
                conn.execute("""CREATE TABLE synced_items (task_id TEXT NOT NULL, item_id TEXT NOT NULL,
                    album_id TEXT NOT NULL, is_shared INTEGER NOT NULL DEFAULT 0, file_name TEXT NOT NULL,
                    rel_path TEXT NOT NULL, size_bytes INTEGER NOT NULL, sha1 TEXT NOT NULL,
                    date_taken_ms INTEGER NOT NULL, synced_at INTEGER NOT NULL, PRIMARY KEY(task_id,item_id))""")
                conn.execute("INSERT INTO synced_items VALUES ('legacy','item','album',0,'photo.jpg','photo.jpg',?, ?,0,0)",
                             (len(b"legacy"), sha(b"legacy")))
            book = ledger.AccountLedger(path)
            self.addCleanup(book.close)
            scope = ledger.rebuild_scope(gallery_task())
            self.assertEqual(book.get_synced_item("legacy", "item")["diskSha1"], "")
            self.assertEqual(book.get_rebuild_evidence(scope), [])
            book.delete_task_records("legacy", retain_rebuild_scope=scope)
            self.assertEqual(book.get_rebuild_evidence(scope), [])
            record(book, "fresh", "item", "photo.jpg")
            book.delete_task_records("fresh", retain_rebuild_scope=scope)
            self.assertEqual([r["diskSha1"] for r in book.get_rebuild_evidence(scope)], [sha(b"modified disk")])

    def test_verified_rows_and_drive_reservations_commit_or_rollback_together(self):
        with tempfile.TemporaryDirectory() as tmp:
            book = ledger.AccountLedger(Path(tmp) / "fixture.sqlite3")
            self.addCleanup(book.close)
            scope = ledger.rebuild_scope(gallery_task(taskType="drive"))
            record(book, "old", "file", "folder/file.bin", album="folder", cloud=b"actual", disk=b"actual")
            book.set_cursor("old", "drive", "stale")
            old_segments = [("root", "folder", "folder", "folder"), ("folder", "file", "file.bin", "file.bin")]
            book.reserve_drive_path_segments("old", old_segments)
            book.delete_task_records("old", retain_rebuild_scope=scope)
            self.assertEqual(book.get_rebuild_drive_segments(scope), sorted(old_segments))
            evidence = book.get_rebuild_evidence(scope)
            verified = dict(evidence[0], relPath="folder/file_copy.bin", fileName="file_copy.bin")
            new_segments = [old_segments[0], ("folder", "file", "file.bin", "file_copy.bin")]
            with self.assertRaisesRegex(ValueError, "conflicting rebuilt Drive"):
                book.commit_rebuild("new", synced_items=[verified], scope=scope,
                                    drive_segments=[*new_segments, ("folder", "different", "file_copy.bin", "FILE_COPY.BIN")])
            self.assertEqual(book.count_synced("new"), 0)
            self.assertEqual(book.list_drive_path_segments("new"), [])
            self.assertEqual(book.get_rebuild_evidence(scope), evidence)

            def fail():
                raise OSError("configuration write failed")

            with self.assertRaises(OSError):
                book.commit_rebuild("new", synced_items=[verified], scope=scope,
                                    drive_segments=new_segments, before_commit=fail)
            self.assertEqual(book.count_synced("new"), 0)
            self.assertEqual(book.list_drive_path_segments("new"), [])
            self.assertEqual(book.get_rebuild_drive_segments(scope), sorted(old_segments))
            book.commit_rebuild("new", synced_items=[verified], scope=scope, drive_segments=new_segments)
            self.assertEqual(book.get_synced_item("new", "file")["relPath"], "folder/file_copy.bin")
            self.assertEqual(book.list_drive_path_segments("new"), sorted(new_segments))
            self.assertEqual(book.get_cursor("new", "drive"), "0")
            self.assertEqual(book.get_rebuild_evidence(scope), [])
            self.assertEqual(book.get_rebuild_drive_segments(scope), [])

    def test_duplicate_or_unverified_rows_fail_without_partial_batch(self):
        with tempfile.TemporaryDirectory() as tmp:
            book = ledger.AccountLedger(Path(tmp) / "fixture.sqlite3")
            self.addCleanup(book.close)
            scope = ledger.rebuild_scope(gallery_task())
            row = {"itemId": "a", "albumId": "album", "fileName": "a.jpg", "relPath": "a.jpg",
                   "sizeBytes": 3, "sha1": sha(b"abc"), "diskSha1": sha(b"abc")}
            for invalid in (dict(row, itemId="b", fileName="A.JPG", relPath="A.JPG"),
                            dict(row, itemId="b", fileName="b.jpg", relPath="b.jpg", sha1=""),
                            dict(row, itemId="b", relPath="../b.jpg", fileName="b.jpg")):
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    book.commit_rebuild("new", synced_items=iter((row, invalid)), scope=scope)
                self.assertEqual(book.count_synced("new"), 0)


if __name__ == "__main__":
    unittest.main()

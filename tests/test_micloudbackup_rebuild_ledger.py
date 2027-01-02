"""Offline evidence lifecycle tests using the actual task service and SQLite database."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import time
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
            # Cancelled replacement merges any verified progress without discarding prior proof.
            replacement = svc.start_rebuild(payload)["taskId"]
            record(book, replacement, "partial", "partial.jpg")
            svc.stop_task(replacement)
            svc.delete_task(replacement)
            merged_evidence = book.get_rebuild_evidence(scope)
            self.assertEqual([row["itemId"] for row in merged_evidence], ["partial", "photo"])
            self.assertEqual(next(row for row in merged_evidence if row["itemId"] == "photo"), evidence[0])
            self.assertIsNone(book.get_synced_item(replacement, "partial"))
            # The evidence is persistent, not an in-memory task tombstone.
            reopened = ledger.AccountLedger(book.db_path)
            try:
                self.assertEqual(reopened.get_rebuild_evidence(scope), merged_evidence)
                self.assertEqual(reopened.journal_mode(), "delete")
            finally:
                reopened.close()
            db = book.db_path
            svc.delete_account(aid)
            self.assertFalse(db.exists())

    def test_empty_keep_existing_does_not_create_tombstone_and_different_binding_is_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            book = ledger.AccountLedger(Path(tmp) / "fixture.sqlite3")
            self.addCleanup(book.close)
            scope = ledger.rebuild_scope(gallery_task())
            book.delete_task_records("empty_pending", retain_rebuild_scope=scope, keep_existing_source=True)
            row = book._conn.execute(
                "SELECT 1 FROM rebuild_sources WHERE source_key = ?", (scope.source_key,)
            ).fetchone()
            self.assertIsNone(row)

            # Existing snapshot with a different binding must not be overwritten.
            record(book, "orig", "kept", "kept.jpg")
            book.delete_task_records("orig", retain_rebuild_scope=scope)
            other_scope = ledger.rebuild_scope(gallery_task(dirPreset="ym_flat"))
            self.assertEqual(other_scope.source_key, scope.source_key)
            self.assertNotEqual(other_scope.binding, scope.binding)
            record(book, "cand", "new_item", "new.jpg")
            book.delete_task_records("cand", retain_rebuild_scope=other_scope, keep_existing_source=True)
            self.assertEqual([r["itemId"] for r in book.get_rebuild_evidence(scope)], ["kept"])
            self.assertEqual(book.get_rebuild_evidence(other_scope), [])

    def test_drive_keep_existing_merges_segments_without_slot_collision(self):
        with tempfile.TemporaryDirectory() as tmp:
            book = ledger.AccountLedger(Path(tmp) / "fixture.sqlite3")
            self.addCleanup(book.close)
            task = {
                "accountId": "a1",
                "taskType": "drive",
                "targetDir": ROOT,
                "dirPreset": "flat",
                "driveFolderId": "0",
                "driveFolderPath": "",
            }
            scope = ledger.rebuild_scope(task)
            book.reserve_drive_path_segments("t1", [("0", "n1", "docs", "Docs")])
            book.delete_task_records("t1", retain_rebuild_scope=scope)

            book.reserve_drive_path_segments("t2", [
                ("0", "n2", "docs", "docs"),     # collides with n1's slot (case-insensitive)
                ("0", "n3", "notes", "Notes"),   # new non-conflicting segment
            ])
            book.delete_task_records("t2", retain_rebuild_scope=scope, keep_existing_source=True)
            self.assertEqual(
                book.get_rebuild_drive_segments(scope),
                [("0", "n1", "docs", "Docs"), ("0", "n3", "notes", "Notes")],
            )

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
            self.assertIsNotNone(book.get_synced_item(task_id, "current"))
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

    def test_background_receipt_and_manifest_preserve_partial_rows_on_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            book = ledger.AccountLedger(Path(tmp) / "fixture.sqlite3")
            self.addCleanup(book.close)
            scope = ledger.rebuild_scope(gallery_task(taskType="drive"))
            record(book, "old", "file", "folder/file.bin", album="folder", cloud=b"actual", disk=b"actual")
            book.set_cursor("old", "drive", "stale")
            old_segments = [("root", "folder", "folder", "folder"), ("folder", "file", "file.bin", "file.bin")]
            book.reserve_drive_path_segments("old", old_segments)
            book.delete_task_records("old", retain_rebuild_scope=scope)
            evidence = book.get_rebuild_evidence(scope)
            book.reserve_drive_path_segments("abandoned", old_segments[:1])
            book.delete_task_records("abandoned", retain_rebuild_scope=scope, keep_existing_source=True)
            self.assertEqual(book.get_rebuild_drive_segments(scope), sorted(old_segments))
            self.assertEqual(book.get_rebuild_evidence(scope), evidence)

            def fail():
                raise OSError("configuration write failed")

            with self.assertRaises(OSError):
                book.mark_rebuild_started("new", before_commit=fail)
            self.assertFalse(book.get_rebuild_committed("new"))
            book.mark_rebuild_started("new")
            self.assertTrue(book.get_rebuild_committed("new"))
            record(book, "new", "file", "folder/file_copy.bin", album="folder", cloud=b"actual", disk=b"actual")
            new_segments = [old_segments[0], ("folder", "file", "file.bin", "file_copy.bin")]
            nodes = [{"id": "folder", "type": "folder", "name": "folder"},
                     {"id": "file", "parentId": "folder", "type": "file", "name": "file.bin"}]
            with self.assertRaisesRegex(ValueError, "conflicting Drive"):
                book.commit_rebuild_manifest("new", scope=scope, drive_nodes=nodes, drive_cursor=("drive", "fresh"),
                    drive_segments=[*new_segments, ("folder", "different", "file_copy.bin", "FILE_COPY.BIN")])
            self.assertIsNotNone(book.get_synced_item("new", "file"))
            self.assertEqual(book.get_cursor("new", "drive"), "0")
            self.assertEqual(book.list_drive_nodes("new"), [])
            self.assertEqual(book.list_drive_path_segments("new"), [])
            self.assertEqual(book.get_rebuild_evidence(scope), evidence)
            self.assertEqual(book.get_rebuild_drive_segments(scope), sorted(old_segments))

            with self.assertRaisesRegex(ValueError, "complete node snapshot"):
                book.commit_rebuild_manifest("new", scope=scope, drive_cursor=("drive", "fresh"))
            book.commit_rebuild_manifest("new", scope=scope, drive_segments=new_segments,
                drive_nodes=nodes, drive_cursor=("drive", "fresh"))
            self.assertEqual(book.get_synced_item("new", "file")["relPath"], "folder/file_copy.bin")
            self.assertEqual(book.list_drive_path_segments("new"), sorted(new_segments))
            self.assertEqual(book.get_cursor("new", "drive"), "fresh")
            self.assertEqual({r["id"] for r in book.list_drive_nodes("new")}, {"folder", "file"})
            self.assertEqual(book.get_rebuild_evidence(scope), [])
            self.assertEqual(book.get_rebuild_drive_segments(scope), [])

    def test_pending_conflicts_survive_restart_and_ordinary_failure_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fixture.sqlite3"
            book = ledger.AccountLedger(path)
            self.addCleanup(book.close)
            book.mark_rebuild_started("new")
            book.record_rebuild_conflict("new", "pending", "album", False, "photo.jpg", "photo.jpg",
                "REBUILD_CONFLICT", "fixture disagreement", '{"source":"fixture"}', sha(b"cloud"))
            book.record_failed_item(task_id="new", item_id="ordinary", album_id="album", is_shared=False,
                file_name="ordinary.jpg", error_code="HTTP_ERROR", error_message="fixture", attempts=1, item_json="{}")
            book.record_failed_item(task_id="new", item_id="pending", album_id="album", is_shared=False,
                file_name="photo.jpg", error_code="NETWORK_ERROR", error_message="fixture", attempts=1, item_json="{}")
            book.remove_failed_item("new", "pending")
            # Even a newer ordinary failure must not displace a pending choice from page one.
            self.assertEqual(book.count_rebuild_conflicts("new"), 1)
            self.assertEqual([r["itemId"] for offset in (0, 1) for r in
                              book.list_failed_items("new", limit=1, offset=offset)], ["pending", "ordinary"])
            self.assertEqual(book.list_failed_items("new", limit=1, offset=2), [])
            self.assertEqual(book.list_failed_item_ids("new", include_conflicts=False), {"ordinary"})
            self.assertEqual([r["itemId"] for r in book.list_failed_items("new", include_conflicts=False)], ["ordinary"])
            self.assertEqual(book.clear_failed_items("new"), 1)
            with self.assertRaisesRegex(ValueError, "unresolved rebuild conflict"):
                record(book, "new", "pending", "alternate.jpg")
            reopened = ledger.AccountLedger(path)
            self.addCleanup(reopened.close)
            self.assertTrue(reopened.is_rebuild_conflict_pending("new", "pending"))
            self.assertTrue(reopened.is_rebuild_path_retained("new", "PHOTO.JPG", item_id="pending"))
            row, = reopened.list_rebuild_conflicts("new")
            self.assertEqual((row["errorCode"], json.loads(row["itemJson"])),
                             ("REBUILD_CONFLICT", {"source": "fixture"}))
            self.assertCountEqual(row["allowedDecisions"], ["keep_cloud", "keep_local", "keep_both"])
            # A newer cloud version may require confirmation, but the original
            # protection cannot silently move to a different path.
            self.assertFalse(reopened.record_rebuild_conflict("new", "pending", "album", False,
                "moved.jpg", "moved.jpg", "REBUILD_CONFLICT", "fixture", "{}", sha(b"newer"), refresh_pending=True))
            self.assertTrue(reopened.record_rebuild_conflict("new", "pending", "album", False,
                "photo.jpg", "photo.jpg", "REBUILD_CONFLICT", "new version", '{"source":"newer"}',
                sha(b"newer"), refresh_pending=True))
            self.assertTrue(reopened.is_rebuild_path_retained("new", "PHOTO.JPG"))
            self.assertEqual(reopened.get_rebuild_decision("new", "pending")["cloudSha1"], sha(b"newer"))
            self.assertEqual(json.loads(reopened.list_rebuild_conflicts("new")[0]["itemJson"]), {"source": "newer"})
            # Explicitly unavailable decisions must not invent a keep-local option.
            reopened.record_rebuild_conflict("new", "unavailable", "album", False, "missing.jpg", "missing.jpg",
                "REBUILD_UNKNOWN_DIGEST", "fixture", '{"allowedActions":[]}')
            unavailable = next(r for r in reopened.list_rebuild_conflicts("new") if r["itemId"] == "unavailable")
            self.assertEqual(unavailable["allowedDecisions"], [])
            with self.assertRaisesRegex(ValueError, "permitted decision"):
                reopened.resolve_rebuild_conflicts("new", [{"item_id": "unavailable", "action": "keep_local"}])

    def test_conflict_resolution_atomically_claims_only_verified_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            book = ledger.AccountLedger(Path(tmp) / "fixture.sqlite3")
            self.addCleanup(book.close)
            for item in ("local", "cloud", "copy", "type"):
                kind = "REBUILD_TYPE_CONFLICT" if item == "type" else "REBUILD_CONFLICT"
                book.record_rebuild_conflict("t", item, "album", False, item + ".jpg", item + ".jpg", kind,
                                             "fixture", "{}", sha(b"cloud"))
            row = dict(itemId="copy", albumId="album", fileName="copy-cloud.jpg", relPath="copy-cloud.jpg",
                       sizeBytes=5, sha1=sha(b"cloud"), diskSha1=sha(b"cloud"))
            with self.assertRaises(ValueError):
                book.resolve_rebuild_conflicts("t", [dict(item_id="copy", action="keep_both", synced_row=dict(row, diskSha1=""))])
            with self.assertRaisesRegex(ValueError, "belongs to another choice"):
                book.resolve_rebuild_conflicts("t", [dict(item_id="copy", action="keep_both",
                    synced_row=dict(row, fileName="CLOUD.JPG", relPath="CLOUD.JPG"))])
            self.assertTrue(book.is_rebuild_conflict_pending("t", "copy"))
            self.assertIsNone(book.get_synced_item("t", "copy"))
            self.assertEqual(book.count_failed("t"), 4)
            # If a related companion's verified output fails, the whole group
            # remains pending rather than publishing a disconnected primary row.
            book.record_rebuild_conflict("t", "sidecar:copy", "album", False, "copy.jpg.xmp", "copy.jpg.xmp",
                                         "REBUILD_CONFLICT", "fixture", "{}")
            with self.assertRaisesRegex(ValueError, "verified companion digest"):
                book.resolve_rebuild_conflicts("t", [dict(item_id="copy", action="keep_both", synced_row=row),
                    dict(item_id="sidecar:copy", action="keep_both", actual_path="copy-cloud.jpg.xmp", disk_sha1="")])
            self.assertIsNone(book.get_synced_item("t", "copy"))
            self.assertTrue(book.is_rebuild_conflict_pending("t", "copy"))
            self.assertTrue(book.is_rebuild_conflict_pending("t", "sidecar:copy"))
            with self.assertRaisesRegex(ValueError, "permitted decision"):
                book.resolve_rebuild_conflicts("t", [{"item_id": "type", "action": "keep_cloud"}])
            book.resolve_rebuild_conflicts("t", [
                {"item_id": "type", "action": "keep_local"},
                {"item_id": "local", "action": "keep_local"},
                {"item_id": "cloud", "action": "keep_cloud",
                 "synced_row": dict(row, itemId="cloud", relPath="cloud.jpg", fileName="cloud.jpg")},
            ])
            book.resolve_rebuild_conflicts("t", [dict(item_id="copy", action="keep_both", synced_row=row),
                dict(item_id="sidecar:copy", action="keep_both", actual_path="copy-cloud.jpg.xmp", disk_sha1=sha(b"generated"))])
            self.assertEqual(book.count_failed("t"), 0)
            self.assertEqual(book.get_rebuild_decision("t", "sidecar:copy")["actualPath"], "copy-cloud.jpg.xmp")
            self.assertIsNone(book.get_synced_item("t", "local"))
            self.assertTrue(book.is_rebuild_path_retained("t", "local.jpg"))
            self.assertIsNone(book.get_rebuild_decision("t", "cloud"))
            self.assertEqual(book.get_synced_item("t", "cloud")["relPath"], "cloud.jpg")
            self.assertEqual(book.get_synced_item("t", "copy")["relPath"], "copy-cloud.jpg")
            self.assertEqual(book.get_rebuild_decision("t", "copy")["actualPath"], "copy-cloud.jpg")
            self.assertTrue(book.is_rebuild_path_retained("t", "copy.jpg"))
            self.assertTrue(book.is_rebuild_path_retained("t", "copy-cloud.jpg", item_id="another"))
            self.assertFalse(book.is_rebuild_path_retained("t", "copy-cloud.jpg", item_id="copy"))
            # A resumed first pass must not replace a completed decision.
            self.assertFalse(book.record_rebuild_conflict("t", "copy", "album", False, "copy.jpg", "copy.jpg",
                "REBUILD_CONFLICT", "fixture", "{}", sha(b"other")))
            self.assertEqual(book.get_rebuild_decision("t", "copy")["action"], "keep_both")

    def test_local_only_and_companion_choices_protect_future_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            book = ledger.AccountLedger(Path(tmp) / "fixture.sqlite3")
            self.addCleanup(book.close)
            book.record_rebuild_local_only_batch("t", [("local:fixture", "local", "foreign.jpg")])
            self.assertTrue(book.is_rebuild_path_retained("t", "foreign.jpg"))
            book.record_rebuild_verified_batch("t", sidecars=[{"item_id": "sidecar:one", "rel_path": "one.xmp", "disk_sha1": sha(b"generated")}])
            self.assertTrue(book.is_rebuild_path_retained("t", "one.xmp", item_id="another"))
            self.assertFalse(book.is_rebuild_path_retained("t", "one.xmp", item_id="sidecar:one"))
            book.record_rebuild_conflict("t", "sidecar:two", "album", False, "two.xmp", "two.xmp",
                                         "REBUILD_CONFLICT", "fixture", "{}", sha(b"generated"))
            book.resolve_rebuild_conflicts("t", [dict(item_id="sidecar:two", action="keep_both", actual_path="two-cloud.xmp",
                                           disk_sha1=sha(b"generated"))])
            self.assertTrue(book.is_rebuild_path_retained("t", "two.xmp"))
            self.assertEqual(book.get_rebuild_decision("t", "sidecar:two")["actualPath"], "two-cloud.xmp")
            self.assertIsNone(book.get_synced_item("t", "sidecar:two"))

    def test_report_path_migrates_and_belongs_to_the_recorded_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "legacy.sqlite3"
            with sqlite3.connect(path) as conn:
                conn.execute("""CREATE TABLE sync_runs (run_id TEXT PRIMARY KEY, task_id TEXT NOT NULL,
                    account_id TEXT NOT NULL, task_name TEXT NOT NULL, trigger_type TEXT NOT NULL,
                    status TEXT NOT NULL, started_at INTEGER NOT NULL, finished_at INTEGER,
                    downloaded_count INTEGER NOT NULL DEFAULT 0, skipped_count INTEGER NOT NULL DEFAULT 0,
                    failed_count INTEGER NOT NULL DEFAULT 0, bytes_transferred INTEGER NOT NULL DEFAULT 0,
                    message TEXT NOT NULL DEFAULT '')""")
                conn.execute("INSERT INTO sync_runs (run_id,task_id,account_id,task_name,trigger_type,status,started_at)"
                             " VALUES ('old','task','fixture','task','manual','succeeded',1)")
            book = ledger.AccountLedger(path)
            self.addCleanup(book.close)
            self.assertIsNone(book.list_runs()[0]["localOnlyReportPath"])
            book.record_run_start(run_id="new", task_id="task", account_id="fixture", task_name="fixture",
                                  trigger_type="rebuild_sync")
            path_value = ROOT + "/_history/rebuild-local-only-20261230-120000.txt"
            for invalid in (ROOT + "/unrelated.txt", ROOT + "/_history/other.txt", "relative/_history/rebuild-local-only-20261230-120000.txt"):
                with self.assertRaises(ValueError):
                    book.set_run_local_only_report("new", invalid)
            book.set_run_local_only_report("new", path_value)
            self.assertEqual(book.get_run_local_only_report("new", "task"), path_value)
            self.assertIsNone(book.get_run_local_only_report("new", "other"))
            self.assertEqual(book.list_runs()[0]["localOnlyReportPath"], path_value)

    def test_bulk_rebuild_decisions_and_batch_write_guards(self):
        with tempfile.TemporaryDirectory() as tmp:
            book = ledger.AccountLedger(Path(tmp) / "fixture.sqlite3")
            self.addCleanup(book.close)
            self.assertEqual(book.journal_mode(), "delete")

            # Batch conflict recording with in-batch duplicate and refresh.
            c1 = dict(
                item_id="c1", album_id="album", is_shared=False, file_name="c1.jpg",
                rel_path="c1.jpg", error_code="REBUILD_CONFLICT", error_message="diff",
                item_json='{"itemId":"c1"}', cloud_sha1=sha(b"c1"),
            )
            c2 = dict(
                item_id="c2", album_id="album", is_shared=False, file_name="c2.jpg",
                rel_path="c2.jpg", error_code="REBUILD_CONFLICT", error_message="diff",
                item_json='{"itemId":"c2"}', cloud_sha1=sha(b"c2"),
            )
            self.assertEqual(book.record_rebuild_conflicts_batch("t", [c1, c2, c1]), [True, True, True])
            self.assertEqual(len(book.list_rebuild_conflicts("t")), 2)

            # Batch verified write must roll back completely if any item has a pending conflict.
            with self.assertRaisesRegex(ValueError, "unresolved rebuild conflict"):
                book.record_rebuild_verified_batch(
                    "t",
                    drive_segments=[("root", "n1", "ok.jpg", "ok.jpg")],
                    synced_items=[
                        dict(item_id="ok", album_id="album", is_shared=False, file_name="ok.jpg",
                             rel_path="ok.jpg", size_bytes=2, sha1=sha(b"ok"), disk_sha1=sha(b"ok"),
                             media_type="image", mime_type="image/jpeg", date_taken_ms=0),
                        dict(item_id="c1", album_id="album", is_shared=False, file_name="c1.jpg",
                             rel_path="c1.jpg", size_bytes=2, sha1=sha(b"c1"), disk_sha1=sha(b"c1"),
                             media_type="image", mime_type="image/jpeg", date_taken_ms=0),
                    ],
                    sidecars=[dict(item_id="sidecar:ok", rel_path="ok.jpg.xmp", disk_sha1=sha(b"xmp"))],
                )
            self.assertEqual(book.count_synced("t"), 0)
            self.assertEqual(book.list_drive_path_segments("t"), [])
            self.assertIsNone(book.get_rebuild_decision("t", "sidecar:ok"))

            # Valid verified batch commits Drive segments, synced items, and retry sidecar atomically.
            book.record_failed_item(
                task_id="t", item_id="retry1", album_id="album", is_shared=False,
                file_name="retry1.jpg", error_code="REBUILD_SOURCE_METADATA_INCOMPLETE",
                error_message="incomplete", attempts=1, item_json='{"id":"retry1"}',
            )
            book.record_rebuild_verified_batch(
                "t",
                drive_segments=[("root", "ok", "ok.jpg", "ok.jpg")],
                synced_items=[
                    dict(item_id="ok", album_id="album", is_shared=False, file_name="ok.jpg",
                         rel_path="ok.jpg", size_bytes=2, sha1=sha(b"ok"), disk_sha1=sha(b"ok"),
                         media_type="image", mime_type="image/jpeg", date_taken_ms=0),
                    dict(item_id="retry1", album_id="album", is_shared=False, file_name="retry1.jpg",
                         rel_path="retry1.jpg", size_bytes=2, sha1=sha(b"r1"), disk_sha1=sha(b"r1"),
                         media_type="image", mime_type="image/jpeg", date_taken_ms=0,
                         pending_sidecar="retry1.jpg.xmp"),
                ],
                sidecars=[
                    dict(item_id="sidecar:ok", rel_path="ok.jpg.xmp", disk_sha1=sha(b"xmp")),
                    dict(item_id="sidecar:retry1", rel_path="retry1.jpg.xmp", disk_sha1=sha(b"rxmp"),
                         finish_retry=True),
                ],
            )
            self.assertEqual(book.count_synced("t"), 2)
            self.assertEqual(book.list_drive_path_segments("t"), [("root", "ok", "ok.jpg", "ok.jpg")])
            self.assertFalse(book.has_failed_item("t", "retry1", "REBUILD_SIDECAR_PENDING"))

            # Batch local-only skips existing path owners and in-batch collisions.
            book.record_rebuild_local_only_batch("t", [
                ("local:1", "local", "c1.jpg"),  # collides with pending_conflict c1
                ("local:2", "local", "extra.jpg"),
                ("local:3", "local", "EXTRA.JPG"),  # case-insensitive collision within batch
            ])
            decisions = book.list_rebuild_decisions("t")
            self.assertEqual(decisions["c1"]["action"], "pending_conflict")
            self.assertEqual(decisions["sidecar:ok"]["action"], "track_sidecar")
            self.assertEqual(decisions["local:2"]["action"], "keep_local")
            self.assertNotIn("local:1", decisions)
            self.assertNotIn("local:3", decisions)

            # list_synced_item_paths(exclude_pending_conflicts=True) omits synced rows that
            # also have a pending_conflict row, without loading unrelated keep_local decisions.
            book.record_synced_item(
                task_id="t", item_id="stale_pending", album_id="a", is_shared=False,
                file_name="stale.jpg", rel_path="stale.jpg", size_bytes=1,
                sha1=sha(b"stale"), disk_sha1=sha(b"stale"), date_taken_ms=0,
            )
            book._conn.execute(
                "INSERT INTO rebuild_choices VALUES (?,?,?,?,?,?,?,?)",
                ("t", "stale_pending", "pending_conflict", "stale.jpg",
                 book._choice_path_key("stale.jpg"), "", "", sha(b"stale")),
            )
            book._conn.commit()
            all_paths = dict(book.list_synced_item_paths("t"))
            self.assertIn("ok", all_paths)
            self.assertIn("stale_pending", all_paths)
            non_pending_paths = dict(book.list_synced_item_paths("t", exclude_pending_conflicts=True))
            self.assertIn("ok", non_pending_paths)
            self.assertNotIn("stale_pending", non_pending_paths)

    def test_batch_rebuild_writes_benchmark_under_delete_journal(self):
        with tempfile.TemporaryDirectory() as tmp:
            book = ledger.AccountLedger(Path(tmp) / "bench.sqlite3")
            self.addCleanup(book.close)
            self.assertEqual(book.journal_mode(), "delete")

            count = 1000
            chunk_size = 250
            digest_hex = sha(b"benchmark-payload")
            synced_rows = [
                dict(
                    item_id=f"item:{i}", album_id="album", is_shared=False,
                    file_name=f"img_{i:04d}.jpg", rel_path=f"img_{i:04d}.jpg",
                    size_bytes=1234, sha1=digest_hex, disk_sha1=digest_hex,
                    media_type="image", mime_type="image/jpeg", date_taken_ms=1700000000000 + i,
                )
                for i in range(count)
            ]
            sidecar_rows = [
                dict(item_id=f"sidecar:item:{i}", rel_path=f"img_{i:04d}.jpg.xmp", disk_sha1=digest_hex)
                for i in range(count)
            ]
            local_only_rows = [
                (f"local:{i:04d}", "local", f"local_{i:04d}.jpg")
                for i in range(count)
            ]

            commits = 0
            def trace(sql: str) -> None:
                nonlocal commits
                if sql.strip().upper().startswith("COMMIT"):
                    commits += 1

            book._conn.set_trace_callback(trace)
            started = time.perf_counter()
            try:
                for start in range(0, count, chunk_size):
                    book.record_rebuild_verified_batch(
                        "bench",
                        synced_items=synced_rows[start : start + chunk_size],
                        sidecars=sidecar_rows[start : start + chunk_size],
                    )
                for start in range(0, count, chunk_size):
                    book.record_rebuild_local_only_batch(
                        "bench",
                        local_only_rows[start : start + chunk_size],
                    )
            finally:
                book._conn.set_trace_callback(None)
            elapsed_ms = (time.perf_counter() - started) * 1000.0

            self.assertEqual(book.count_synced("bench"), count)
            self.assertEqual(len(book.list_rebuild_decisions("bench")), count * 2)
            # 4 verified chunks + 4 local-only chunks = 8 commits (not 3,000).
            self.assertEqual(commits, (count // chunk_size) * 2)
            self.assertLess(elapsed_ms, 500.0, f"batched DELETE-journal benchmark took {elapsed_ms:.1f}ms")


if __name__ == "__main__":
    unittest.main()

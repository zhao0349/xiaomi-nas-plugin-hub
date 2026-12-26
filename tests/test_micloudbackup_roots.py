"""Offline regression tests for MiCloudBackup directory ownership and migration."""
from __future__ import annotations

import errno
import hashlib
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from tests import test_micloudbackup_backend as fixture


service = fixture.service
auth = fixture.auth
DataPoolSandbox = fixture.DataPoolSandbox

ROOT = "/nas/pool0/u100/data"
TASK_TYPES = {
    "gallery": {"selectedAlbumIds": ["1"]},
    "recorder": {"selectedCategories": ["recorder"]},
    "drive": {"driveScope": "all"},
    "note": {"includeTodo": False},
    "contact": {},
    "sms": {},
    "calllog": {},
}


class DirectoryOwnershipTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        pool = root / "pool0"
        self.data = pool / "u100" / "data"
        self.data.mkdir(parents=True)
        self.svc = service.MiCloudBackupService(
            root / "state", DataPoolSandbox(pool, "u100", require_ready=True, require_mount=False),
            client_factory=lambda *_: self.fail("no live client expected"),
            start_scheduler=False, start_realtime=False,
        )
        self.addCleanup(self.svc.close)
        self.aid = "fixture_account"
        self.svc._accounts_meta[self.aid] = {"userId": "100", "nickname": "fixture", "status": "ok"}
        self.svc._sessions[self.aid] = {"userId": "100", "deviceId": "fixture", "cloudCookies": {"serviceToken": "fixture"}}
        self.book = self.svc._get_ledger(self.aid)

    def save(self, kind: str, directory: str, *, tid: str = "", **extra):
        return self.svc.save_task({
            **({"id": tid} if tid else {}),
            "name": kind, "accountId": self.aid, "taskType": kind,
            "targetDir": f"{ROOT}/{directory}", "schedule": "manual",
            **TASK_TYPES[kind], **extra,
        })["task"]

    def record(self, tid: str, *, item_id="fixture", album_id="1", rel_path="file.txt") -> None:
        self.book.record_synced_item(
            task_id=tid, item_id=item_id, album_id=album_id, is_shared=False,
            file_name=Path(rel_path).name, rel_path=rel_path, size_bytes=7,
            sha1=hashlib.sha1(b"fixture").hexdigest(), media_type="file", date_taken_ms=0,
        )

    def test_physical_root_migration_not_equated_by_smb_key(self) -> None:
        for kind in TASK_TYPES:
            with self.subTest(kind=kind):
                old, new = kind + "_root", kind.upper() + "_ROOT"
                (self.data / old).mkdir()
                (self.data / new).mkdir(exist_ok=True)
                if (self.data / old).samefile(self.data / new):
                    self.skipTest("fixture filesystem has no distinct case-variant directories")
                # First claim an empty root. Populate both afterwards to emulate
                # a real existing task plus unrelated data in the destination.
                tid = self.save(kind, old)["id"]
                self.record(tid)
                foreign = self.data / new / "foreign"
                foreign.write_bytes(b"unowned")
                with self.assertRaises(service.MiCloudError) as exc:
                    self.save(kind, new, tid=tid)
                self.assertEqual(exc.exception.code, "TASK_DIR_NOT_EMPTY")
                self.assertEqual(self.svc._tasks[tid]["targetDir"], f"{ROOT}/{old}")
                self.assertIsNotNone(self.book.get_synced_item(tid, "fixture"))
                self.assertEqual(foreign.read_bytes(), b"unowned")

    def test_reset_failure_rolls_back_before_any_new_task_root(self) -> None:
        # A real SQLite error after cursor deletion checks transactional rollback,
        # not just a mocked exception before the first mutation.
        for kind in TASK_TYPES:
            with self.subTest(kind=kind):
                old = kind + "_reset_old"
                tid = self.save(kind, old)["id"]
                self.record(tid)
                self.book.set_cursor(tid, "1", "old_cursor")
                with self.book._lock, self.book._conn:
                    self.book._conn.execute(
                        "CREATE TEMP TRIGGER fail_reset BEFORE DELETE ON synced_items "
                        "BEGIN SELECT RAISE(ABORT,'fixture reset fault'); END"
                    )
                try:
                    with self.assertRaises(service.MiCloudError) as exc:
                        self.save(kind, kind + "_reset_new", tid=tid)
                    self.assertEqual(exc.exception.code, "TASK_TARGET_RESET_FAILED")
                    self.assertEqual(self.svc._tasks[tid]["targetDir"], f"{ROOT}/{old}")
                    self.assertEqual(self.book.get_cursor(tid, "1"), "old_cursor")
                    self.assertIsNotNone(self.book.get_synced_item(tid, "fixture"))
                finally:
                    with self.book._lock, self.book._conn:
                        self.book._conn.execute("DROP TRIGGER fail_reset")

    def test_config_save_failure_preserves_migration_source_and_ledger(self) -> None:
        for kind in TASK_TYPES:
            with self.subTest(kind=kind):
                old = kind + "_config_old"
                tid = self.save(kind, old)["id"]
                self.record(tid)
                self.book.set_cursor(tid, "1", "old_cursor")
                before = self.svc._config_path.read_bytes()
                previous_task = dict(self.svc._tasks[tid])
                with mock.patch.object(
                    self.svc, "_save_config_locked", side_effect=OSError(errno.EIO, "fixture config write error"),
                ):
                    with self.assertRaises(service.MiCloudError) as exc:
                        self.save(kind, kind + "_config_new", tid=tid)
                self.assertEqual(exc.exception.code, "TASK_TARGET_CONFIG_SAVE_FAILED")
                self.assertEqual(self.svc._config_path.read_bytes(), before)
                self.assertEqual(self.svc._tasks[tid], previous_task)
                self.assertEqual(self.book.get_cursor(tid, "1"), "old_cursor")
                self.assertIsNotNone(self.book.get_synced_item(tid, "fixture"))

    def test_commit_failure_restores_config_and_ledger(self) -> None:
        tid = self.save("drive", "commit_old")["id"]
        self.record(tid)
        self.book.set_cursor(tid, "1", "old_cursor")
        previous_task = dict(self.svc._tasks[tid])
        before = self.svc._config_path.read_bytes()
        # Deferred FK violation aborts the actual SQLite commit, after JSON
        # publication, exercising the compensating old-config restore.
        with self.book._lock:
            self.book._conn.executescript(
                "PRAGMA foreign_keys=ON;"
                "CREATE TEMP TABLE fixture_parent(id INTEGER PRIMARY KEY);"
                "CREATE TEMP TABLE fixture_child(parent_id INTEGER REFERENCES fixture_parent(id) "
                "DEFERRABLE INITIALLY DEFERRED);"
                "CREATE TEMP TRIGGER fail_commit AFTER DELETE ON synced_items "
                "BEGIN INSERT INTO fixture_child VALUES(1); END;"
            )
        try:
            with self.assertRaises(service.MiCloudError) as exc:
                self.save("drive", "commit_new", tid=tid)
            self.assertEqual(exc.exception.code, "TASK_TARGET_RESET_FAILED")
            self.assertEqual(self.svc._config_path.read_bytes(), before)
            self.assertEqual(self.svc._tasks[tid], previous_task)
            self.assertEqual(self.book.get_cursor(tid, "1"), "old_cursor")
            self.assertIsNotNone(self.book.get_synced_item(tid, "fixture"))
        finally:
            with self.book._lock, self.book._conn:
                self.book._conn.execute("DROP TRIGGER fail_commit")

    def test_private_historical_root_exact_not_ancestor(self) -> None:
        private = {
            "includePrivateNotes": True, "privateNotesConfirmed": True,
            "privateParentPath": f"{ROOT}/outside/ancestor",
            "privateFolderName": "old", "privateHideDot": False,
        }
        tid = self.save("note", "normal", **private)["id"]
        old = self.data / "outside" / "ancestor" / "old" / "attachments"
        old.mkdir(parents=True)
        (old / "fixture.jpg").write_bytes(b"fixture")
        self.record(
            tid, item_id="note_att:note:attachment", album_id="2",
            rel_path=f"{ROOT}/outside/ancestor/old/attachments/fixture.jpg",
        )
        self.save("note", "normal", tid=tid)
        # A legitimate re-enable of the same task's actual historical root
        # is not a new takeover, even if only the attachment row remains.
        self.save("note", "normal", tid=tid, **private)
        foreign = old.parent.parent / "foreign"
        foreign.write_bytes(b"unowned")
        with self.assertRaises(service.MiCloudError) as exc:
            self.save(
                "note", "normal", tid=tid, **{
                    **private, "privateParentPath": f"{ROOT}/outside",
                    "privateFolderName": "ancestor",
                },
            )
        self.assertEqual(exc.exception.code, "TASK_DIR_NOT_EMPTY")
        self.assertEqual(foreign.read_bytes(), b"unowned")
        self.assertEqual(self.svc._tasks[tid]["privateEffectivePath"], f"{ROOT}/outside/ancestor/old")

    def test_removed_account_rebind_is_new_ownership(self) -> None:
        tid = self.save("contact", "rebind")["id"]
        target = self.data / "rebind"
        target.mkdir()
        (target / "contacts_latest.vcf").write_bytes(b"old account content")
        new_aid = "fixture_rebound"
        self.svc._accounts_meta[new_aid] = {"userId": "200", "nickname": "fixture", "status": "ok"}
        self.svc._sessions[new_aid] = {"userId": "200", "deviceId": "fixture", "cloudCookies": {}}
        del self.svc._accounts_meta[self.aid]
        with self.assertRaises(service.MiCloudError) as exc:
            self.save("contact", "rebind", tid=tid, accountId=new_aid)
        self.assertEqual(exc.exception.code, "TASK_DIR_NOT_EMPTY")
        self.assertEqual(self.svc._tasks[tid]["accountId"], self.aid)
        self.assertEqual((target / "contacts_latest.vcf").read_bytes(), b"old account content")

    def test_running_scope_edit_and_historical_repair_root_reservation(self) -> None:
        # The real queue runner snapshots tasks and publishes activeRoots; pausing
        # execution lets us exercise config saves concurrently without network IO.
        for kind, extra in (
            ("gallery", {"selectedAlbumIds": ["2"]}),
            ("recorder", {"selectedCategories": ["app"]}),
        ):
            with self.subTest(kind=kind):
                tid = self.save(kind, kind + "_running")["id"]
                entered, release = threading.Event(), threading.Event()

                def pause(*_args, **_kwargs):
                    entered.set()
                    if not release.wait(5):
                        raise AssertionError("fixture execution timed out")
                    return "succeeded"

                self.svc.enqueue_task(tid)
                with mock.patch.object(self.svc, "_execute_job", side_effect=pause):
                    worker = threading.Thread(target=self.svc.run_next_job_sync, daemon=True)
                    worker.start()
                    try:
                        self.assertTrue(entered.wait(5))
                        with self.assertRaises(service.MiCloudError) as exc:
                            self.save(kind, kind + "_running", tid=tid, **extra)
                        self.assertEqual(exc.exception.code, "TASK_RUNNING")
                    finally:
                        release.set()
                        worker.join(5)
                self.assertFalse(worker.is_alive())

        # Exercise the full historical repair entry. The downloader is gated
        # only after real path validation and must not race a new task claim.
        tid = self.save("gallery", "main")["id"]
        self.record(
            tid, item_id="historical", album_id="1000",
            rel_path=f"{ROOT}/former/.private/secret.jpg",
        )
        entered, release = threading.Event(), threading.Event()
        content = b"historical"

        class FakeClient:
            def send_auto_renewal(self):
                return True

            def get_json(self, _path, **_kwargs):
                return 200, {"code": 0, "data": {"albums": [], "isLastPage": True}}

        def gate(*_args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise AssertionError("fixture repair timed out")
            path = kwargs["force_target_path"]
            kwargs["ensure_dest_dir"]()
            path.write_bytes(content)
            digest = hashlib.sha1(content).hexdigest()
            return {
                "status": "downloaded", "path": path, "fileName": path.name,
                "fileSize": len(content), "bytes": len(content), "sha1": digest, "diskSha1": digest,
            }

        self.svc.enqueue_repair(tid, [{"itemId": "historical", "action": "overwrite"}])
        with mock.patch.object(self.svc, "_get_client", return_value=FakeClient()), mock.patch.object(
            service, "download_and_decrypt_item", side_effect=gate,
        ):
            worker = threading.Thread(target=self.svc.run_next_job_sync, daemon=True)
            worker.start()
            try:
                self.assertTrue(entered.wait(5))
                self.assertIn(f"{ROOT}/former/.private", self.svc._active_job["activeRoots"])
                with self.assertRaises(service.MiCloudError) as exc:
                    self.save("drive", "former/.private")
                self.assertEqual(exc.exception.code, "TASK_DIR_CONFLICT")
            finally:
                release.set()
                worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual((self.data / "former" / ".private" / "secret.jpg").read_bytes(), content)
        self.assertEqual(self.svc.list_runs(task_id=tid, limit=1)[0]["status"], "succeeded")


if __name__ == "__main__":
    unittest.main()

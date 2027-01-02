"""Offline regressions for MiCloudBackup directory ownership, task lifecycle and first-use recovery."""
from __future__ import annotations

import errno
import hashlib
import json
import os
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from unittest import mock

if __package__:
    from . import test_micloudbackup_backend as fixture
else:  # unittest discover -s tests
    import test_micloudbackup_backend as fixture

from xmhub_micloudbackup import structured_io

service = fixture.service
auth = fixture.auth
gallery = fixture.gallery
recorder = fixture.recorder
_isolated_micloud_fixture = fixture._isolated_micloud_fixture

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
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.svc, _, self.data, self.aid = stack.enter_context(
            fixture._isolated_micloud_fixture(lambda *_: self.fail("no live client expected"), aid="fixture_account")
        )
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
            ("sms", {"smsIncludeLocked": False}),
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


class _Client:
    def send_auto_renewal(self) -> bool:
        return True


class MiCloudBackupPendingRootsTest(unittest.TestCase):
    def setUp(self) -> None:
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.svc, self.root, self.data, self.aid = stack.enter_context(
            _isolated_micloud_fixture(lambda *_: _Client(), retry_backoff_sec=0)
        )
        self.sandbox = self.svc.sandbox
        self.ledger = self.svc._get_ledger(self.aid)

    def _logical(self, relative: str) -> str:
        return f"{self.sandbox.default_logical_root}/{relative}"

    def _task(self, kind: str, dest: str, **options: Any) -> str:
        return self.svc.save_task({
            "name": dest,
            "accountId": self.aid,
            "taskType": kind,
            "targetDir": self._logical(dest),
            "schedule": "manual",
            **options,
        })["task"]["id"]

    def _run(self, tid: str, mode: str = "sync", *, actions: list[dict[str, str]] | None = None) -> dict[str, Any]:
        if mode == "verify":
            self.svc.enqueue_verify(tid, verify_mode="deep")
        elif mode == "repair":
            self.svc.enqueue_repair(tid, actions or [])
        else:
            self.svc.enqueue_task(tid, mode=mode, trigger_type="manual")
        self.assertTrue(self.svc.run_next_job_sync())
        return self.svc.list_runs(task_id=tid, limit=1)[0]

    def test_new_nonempty_archive_cannot_be_initialized_by_retry_or_repair(self) -> None:
        for kind in ("sms", "calllog"):
            with self.subTest(task_type=kind), ExitStack() as stack:
                tid = self._task(kind, kind, smsIncludeLocked=False, smsLookupContacts=False, calllogLookupContacts=False)
                dest = self.data / kind
                dest.mkdir()
                csv_path = dest / f"{kind}_archive.csv"
                csv_path.write_bytes(b"ordinary local file")
                if kind == "sms":
                    stack.enter_context(mock.patch.object(service, "list_sms_threads", return_value=[{"threadId": "thread"}]))
                    stack.enter_context(mock.patch.object(service, "list_thread_messages", return_value=[
                        {"id": "message", "threadId": "thread", "address": "example", "body": "new", "folder": 0}
                    ]))
                else:
                    stack.enter_context(mock.patch.object(service, "list_calllogs", return_value=[
                        {"id": "call", "number": "example", "type": "incoming", "duration": 2, "date": 1}
                    ]))
                for mode in ("sync", "retry_failed"):
                    report = self._run(tid, mode)
                    self.assertEqual(report["status"], "failed")
                    self.assertIn("非空", report["message"])
                # An uninitialized target is not an existing archive to recover.
                # Even an explicit API repair must not authorize adopting this root.
                self._run(tid, "verify")
                issues = self.svc.get_verify_report(tid)["report"]["items"]
                self.assertNotIn(f"{kind}:json", {issue["itemId"] for issue in issues})
                self.assertEqual(self._run(tid, "repair", actions=[
                    {"itemId": f"{kind}:json", "action": "redownload"}
                ])["status"], "failed")
                self.assertEqual(csv_path.read_bytes(), b"ordinary local file")
                self.assertFalse((dest / f"{kind}_archive.json").exists())
                self.assertEqual(self.ledger.count_synced(tid), 0)
                self.assertTrue(self.svc._tasks[tid]["targetDirPendingEmptyCheck"])

    def test_metadata_failure_before_first_local_write_keeps_root_pending(self) -> None:
        tid = self._task("recorder", "recordings", selectedCategories=["recorder"])
        recording = {
            "id": "recording", "title": "fixture", "fileName": "fixture.mp3",
            "category": "recorder", "size": 10, "sha1": "a" * 40, "recordedAtMs": 1,
        }
        with mock.patch.object(service, "list_recordings_ex", return_value=([recording], False)), mock.patch.object(
            recorder, "fetch_recorder_storage_meta", side_effect=service.MiCloudError("FIXTURE_META", "unavailable", 502)
        ):
            self.assertEqual(self._run(tid)["status"], "failed")
            self.assertFalse((self.data / "recordings").exists())
            self.assertTrue(self.svc._tasks[tid]["targetDirPendingEmptyCheck"])
            (self.data / "recordings").mkdir()
            foreign = self.data / "recordings" / "example.txt"
            foreign.write_bytes(b"user file")
            self.assertEqual(self._run(tid, "retry_failed")["status"], "failed")
            self.assertEqual(foreign.read_bytes(), b"user file")
            self.assertTrue(self.svc._tasks[tid]["targetDirPendingEmptyCheck"])

    def test_failed_first_write_can_resume_after_plugin_created_subdirectory(self) -> None:
        tid = self._task("note", "notes", includeTodo=True)
        with mock.patch.object(service, "list_notes_and_folders", return_value=([], {})), mock.patch.object(
            service, "list_todos", return_value=[{"id": "todo", "title": "backup"}]
        ):
            with mock.patch.object(structured_io, "_publish_verified_file", side_effect=OSError(errno.ENOSPC, "No space left")):
                self.assertEqual(self._run(tid)["status"], "failed")
            self.assertEqual(self.ledger.count_synced(tid), 0)
            self.assertTrue((self.data / "notes" / "todos").is_dir())
            self.assertFalse(self.svc._tasks[tid]["targetDirPendingEmptyCheck"])
            cfg = json.loads(self.svc._config_path.read_text(encoding="utf-8"))
            self.assertFalse(cfg["tasks"][tid]["targetDirPendingEmptyCheck"])
            self.assertEqual(self._run(tid)["status"], "succeeded")
            self.assertEqual(self.ledger.count_synced(tid), 2)

    def test_external_private_root_and_normal_root_are_initialized_independently(self) -> None:
        tid = self._task(
            "note", "normal",
            includeTodo=False,
            includePrivateNotes=True,
            privateNotesConfirmed=True,
            privateParentPath=self._logical("private_parent"),
            privateFolderName="secret",
            privateHideDot=False,
        )
        normal_item = {"id": "normal_note", "folderId": "0", "subject": "Normal", "content": "regular"}
        private_item = {"id": "private_note", "folderId": service.PRIVATE_NOTE_FOLDER_ID, "subject": "Private", "content": "private"}
        regular_entries: list[dict[str, Any]] = []
        with mock.patch.object(service, "list_notes_and_folders", side_effect=lambda *_, **__: (regular_entries, {})), mock.patch.object(
            service, "list_private_notes", return_value=[private_item]
        ), mock.patch.object(
            service, "fetch_note_detail", side_effect=lambda _, nid: private_item if nid == "private_note" else normal_item
        ):
            self.assertEqual(self._run(tid)["status"], "succeeded")
            task = self.svc._tasks[tid]
            self.assertTrue(task["targetDirPendingEmptyCheck"])
            self.assertFalse(task["privateDirPendingEmptyCheck"])
            self.assertFalse((self.data / "normal").exists())
            self.assertTrue((self.data / "private_parent" / "secret").is_dir())
            (self.data / "normal").mkdir()
            foreign = self.data / "normal" / "ordinary.txt"
            foreign.write_bytes(b"keep local")
            regular_entries.append(normal_item)
            self.assertEqual(self._run(tid)["status"], "failed")
            self.assertTrue(self.svc._tasks[tid]["targetDirPendingEmptyCheck"])
            self.assertEqual(foreign.read_bytes(), b"keep local")
            self.assertIsNone(self.ledger.get_synced_item(tid, "note_md:normal_note"))

    def test_nested_private_root_consumes_both_pending_ancestors(self) -> None:
        tid = self._task(
            "note", "notes",
            includeTodo=False,
            includePrivateNotes=True,
            privateNotesConfirmed=True,
            privateParentPath=self._logical("notes"),
            privateFolderName="secret",
            privateHideDot=False,
        )
        private_item = {"id": "private", "folderId": service.PRIVATE_NOTE_FOLDER_ID, "subject": "Private", "content": "private"}
        with mock.patch.object(service, "list_notes_and_folders", return_value=([], {})), mock.patch.object(
            service, "list_private_notes", return_value=[private_item]
        ), mock.patch.object(service, "fetch_note_detail", return_value=private_item):
            self.assertEqual(self._run(tid)["status"], "succeeded")
        self.assertFalse(self.svc._tasks[tid]["targetDirPendingEmptyCheck"])
        self.assertFalse(self.svc._tasks[tid]["privateDirPendingEmptyCheck"])
        self.assertTrue((self.data / "notes" / "secret").is_dir())

    def test_case_distinct_historical_private_repair_keeps_new_root_pending(self) -> None:
        tid = self._task(
            "gallery", "main", selectedAlbumIds=["1"], includePrivateAlbum=True,
            privateAlbumConfirmed=True, privateParentPath=self._logical("former"),
            privateFolderName="Private", privateHideDot=True,
        )
        old_root = self.data / "former" / ".private"
        old_root.mkdir(parents=True)
        pending_root = self.data / "former" / ".Private"
        if pending_root.exists():
            self.skipTest("requires distinct case-sensitive paths")
        old_file = old_root / "secret.jpg"
        old_file.write_bytes(b"old content")
        content = b"historical repair"
        digest = hashlib.sha1(content).hexdigest()
        self.ledger.record_synced_item(
            task_id=tid, item_id="historical", album_id=service.PRIVATE_ALBUM_ID,
            is_shared=False, file_name=old_file.name, rel_path=self._logical("former/.private/secret.jpg"),
            size_bytes=len(content), sha1=digest, media_type="image", date_taken_ms=0,
        )
        client = _Client()
        client.get_json = lambda *_a, **_kw: (200, {"code": 0, "data": {"albums": [], "isLastPage": True}})

        def download(*_args, **kwargs):
            path = kwargs["force_target_path"]
            kwargs["ensure_dest_dir"]()
            path.write_bytes(content)
            return {"status": "downloaded", "path": path, "fileName": path.name,
                    "fileSize": len(content), "bytes": len(content), "sha1": digest, "diskSha1": digest}

        with mock.patch.object(self.svc, "_get_client", return_value=client), mock.patch.object(
            service, "download_and_decrypt_item", side_effect=download,
        ):
            self.assertEqual(self._run(tid, "repair", actions=[
                {"itemId": "historical", "action": "overwrite"},
            ])["status"], "succeeded")
        self.assertEqual(old_file.read_bytes(), content)
        self.assertFalse(pending_root.exists())
        self.assertTrue(self.svc._tasks[tid]["privateDirPendingEmptyCheck"])
        saved = json.loads(self.svc._config_path.read_text(encoding="utf-8"))
        self.assertTrue(saved["tasks"][tid]["privateDirPendingEmptyCheck"])

    def test_physical_identity_distinguishes_absence_from_io_error(self) -> None:
        not_a_dir = self.data / "ordinary"
        not_a_dir.write_bytes(b"ordinary file")
        self.assertFalse(service._samefile_if_present(not_a_dir / "child", self.data))
        # An actual stat error is not evidence that two paths are unrelated.
        with mock.patch.object(os.path, "samefile", side_effect=OSError(errno.EIO, "fixture I/O error")):
            with self.assertRaises(OSError) as exc:
                service._samefile_if_present(not_a_dir, self.data)
        self.assertEqual(exc.exception.errno, errno.EIO)

    def test_pending_root_staging_files_are_not_claimed_or_purged(self) -> None:
        tid = self._task("contact", "unaccepted")
        dest = self.data / "unaccepted" / gallery.TEMP_STAGING_DIR_NAME
        dest.mkdir(parents=True)
        foreign = dest / "avatar.0.part"
        foreign.write_bytes(b"user retained part")
        os.utime(foreign, (1, 1))
        self.ledger.record_failed_item(
            task_id=tid, item_id="avatar", album_id="contact", is_shared=False,
            file_name="avatar.png", error_code="fixture", error_message="fixture",
            attempts=1, item_json="{}",
        )
        self.svc.clear_failed_items(tid)
        self.assertEqual(foreign.read_bytes(), b"user retained part")
        self.svc.delete_task(tid)
        self.assertEqual(foreign.read_bytes(), b"user retained part")

    @unittest.skipUnless(hasattr(os, "mkfifo") and hasattr(os, "O_NONBLOCK"), "requires POSIX FIFO")
    def test_regular_read_rejects_fifo_without_waiting_for_a_writer(self) -> None:
        regular = self.data / "regular.txt"
        regular.write_bytes(b"fixture")
        fifo = self.data / "fifo"
        os.mkfifo(fifo)
        unsafe = service.MiCloudError("STRUCTURED_TARGET_UNSAFE", "fixture unsafe file", 400)
        original_open = os.open

        def guarded_open(path, flags, *args, **kwargs):
            # If the implementation ever tries opening the real FIFO, don't
            # let a regression in its nonblocking flag hang the test runner.
            if os.fspath(path) == os.fspath(fifo):
                self.assertTrue(flags & os.O_NONBLOCK)
            return original_open(path, flags, *args, **kwargs)

        with mock.patch.object(os, "open", side_effect=guarded_open):
            with self.assertRaises(service.MiCloudError) as exc:
                with structured_io.open_regular_read(fifo, unsafe_error=unsafe):
                    self.fail("FIFO must not be exposed as a regular read stream")
        self.assertEqual(exc.exception.code, "STRUCTURED_TARGET_UNSAFE")
        with structured_io.open_regular_read(regular, unsafe_error=unsafe) as opened:
            self.assertIsNotNone(opened)
            reader, stat_result = opened
            self.assertEqual(reader.read(), b"fixture")
            self.assertEqual(stat_result.st_size, len(b"fixture"))

if __name__ == "__main__":
    unittest.main()

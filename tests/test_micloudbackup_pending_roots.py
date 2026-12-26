"""Offline recovery and first-use destination checks for Xiaomi Cloud Backup."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from unittest import mock

from tests.test_micloudbackup_backend import DataPoolSandbox, gallery, recorder, service
import structured_io


class _Client:
    def send_auto_renewal(self) -> bool:
        return True


class MiCloudBackupPendingRootsTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root / "pool0" / "u100" / "data"
        self.data.mkdir(parents=True)
        self.sandbox = DataPoolSandbox(self.root / "pool0", "u100", require_ready=True, require_mount=False)
        self.svc = service.MiCloudBackupService(
            self.root / "state",
            self.sandbox,
            client_factory=lambda *_: _Client(),
            start_scheduler=False,
            start_realtime=False,
            retry_backoff_sec=0,
        )
        self.addCleanup(self.svc.close)
        self.aid = "fixture"
        self.svc._accounts_meta[self.aid] = {"userId": "100", "nickname": "fixture", "status": "ok"}
        self.svc._sessions[self.aid] = {"userId": "100", "deviceId": "fixture", "cloudCookies": {"serviceToken": "fixture"}}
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

    def test_smb_equivalent_historical_root_does_not_consume_new_physical_root(self) -> None:
        tid = self._task("note", "new-root", includeTodo=False)
        old_root = self.data / "NEW-ROOT"
        old_root.mkdir()
        if (self.data / "new-root").exists():
            self.skipTest("requires distinct case-sensitive paths")
        task = dict(self.svc._tasks[tid])
        self.svc._prepare_pending_root_for_write(task, self._logical("NEW-ROOT/old.json"))
        self.assertTrue(self.svc._tasks[tid]["targetDirPendingEmptyCheck"])
        self.assertTrue(task["targetDirPendingEmptyCheck"])

    def test_historical_root_samefile_handles_nondirectory_race_but_not_io_error(self) -> None:
        tid = self._task("note", "new-root", includeTodo=False)
        old_parent = self.data / "former"
        old_parent.mkdir()
        task = dict(self.svc._tasks[tid])
        dest = self._logical("former/child/old.json")
        normalize = self.sandbox.normalize_logical_and_host_path

        def replace_parent_after_path_resolution(logical_path):
            result = normalize(logical_path)
            if logical_path == task["targetDir"] and old_parent.is_dir():
                old_parent.rmdir()
                old_parent.write_bytes(b"not a directory anymore")
            return result

        # Simulate the parent being replaced after sandbox normalization but
        # before samefile. Failure to stat the unrelated historical path is
        # not evidence that it belongs to the pending new root.
        with mock.patch.object(self.sandbox, "normalize_logical_and_host_path", side_effect=replace_parent_after_path_resolution):
            self.svc._prepare_pending_root_for_write(task, dest)
        self.assertTrue(self.svc._tasks[tid]["targetDirPendingEmptyCheck"])
        self.assertTrue(task["targetDirPendingEmptyCheck"])

        # Genuine filesystem errors must not be hidden by the alias probe.
        old_parent.unlink()
        old_parent.mkdir()
        with mock.patch.object(service.os.path, "samefile", side_effect=OSError(errno.EIO, "fixture I/O error")):
            with self.assertRaises(OSError) as exc:
                self.svc._prepare_pending_root_for_write(task, dest)
        self.assertEqual(exc.exception.errno, errno.EIO)
        self.assertTrue(self.svc._tasks[tid]["targetDirPendingEmptyCheck"])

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
    def test_opened_file_is_rechecked_and_never_waits_for_fifo_writer(self) -> None:
        regular = self.data / "regular.txt"
        regular.write_bytes(b"fixture")
        fifo = self.data / "fifo"
        os.mkfifo(fifo)
        # Simulate the opened path changing type after its initial lstat. The
        # returned FD is nonblocking regardless of the code under test so that a
        # regression cannot hang the test process.
        original_open = os.open
        opened: list[int] = []

        def changed_open(path: str, flags: int, *args: Any, **kwargs: Any) -> int:
            if path == os.fspath(regular):
                self.assertTrue(flags & os.O_NONBLOCK)
                fd = original_open(fifo, os.O_RDONLY | os.O_NONBLOCK)
                opened.append(fd)
                return fd
            return original_open(path, flags, *args, **kwargs)

        with mock.patch.object(os, "open", side_effect=changed_open):
            with self.assertRaises(service.MiCloudError) as result:
                self.svc._inspect_existing_structured_file(regular)
        self.assertEqual(result.exception.code, "STRUCTURED_TARGET_UNSAFE")
        self.assertEqual(len(opened), 1)
        with self.assertRaises(OSError) as closed:
            os.fstat(opened[0])
        self.assertEqual(closed.exception.errno, errno.EBADF)
        self.assertEqual(
            self.svc._inspect_existing_structured_file(regular),
            (True, hashlib.sha1(b"fixture").hexdigest()),
        )

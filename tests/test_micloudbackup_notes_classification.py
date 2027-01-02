"""Notes classification isolation, collisions, case renames, and cross-type directory isolation."""

from __future__ import annotations

import contextlib
import email.message
import errno
import hashlib
import io
import json
import os
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import unittest
import urllib.error
import urllib.parse
import urllib.request
import zlib
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from unittest import mock

from tests._helpers import FakeNotifier
from tests._micloud_fixtures import (
    BACKEND_DIR,
    REPO_ROOT,
    BaseFakeMiCloudClient,
    DataPoolSandbox,
    MiCloudTestCase,
    SecurityBoundaryError,
    _FakeMiCloudClient,
    _encrypt_record_key_be,
    _fast_sqlite_ledgers,
    _isolated_micloud_fixture,
    _make_fake_response,
    audio_meta,
    auth,
    crypto_openssl,
    e2ee,
    exif,
    gallery,
    ledger,
    mcb_app,
    mipush,
    paths,
    recorder,
    service,
    xiaomi_auth,
    xmp,
)




class MiCloudBackupNotesClassificationTest(MiCloudTestCase):

    def test_note_classification_isolation_collisions_history_moves_and_device_names(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            data_dir = pool / "u100" / "data"
            data_dir.mkdir(parents=True)
            sandbox = DataPoolSandbox(pool, "u100", require_ready=True, require_mount=False)
            png_bytes = b"\x89PNG\r\n\x1a\n" + b"move-att" * 4
            png_sha = hashlib.sha1(png_bytes).hexdigest()

            state = {
                "n_reclass_fid": "10",
                "np_same_fid": "2",
                "n_move_fid": "10",
                "n_rev": 1,
                "include_unknown": False,
                "reverse_list": False,
            }

            class _Client:
                def send_auto_renewal(self) -> bool:
                    return True

                def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                    if path.startswith("/note/full/page"):
                        entries = [
                            {"id": "100123456", "folderId": "10", "status": "normal"},
                            {"id": "200123456", "folderId": "10", "status": "normal"},
                            {"id": "n_move", "folderId": state["n_move_fid"], "status": "normal"},
                            {"id": "n_con", "folderId": "f_con", "status": "normal"},
                            {"id": "n_zw", "folderId": "f_zw", "status": "normal"},
                        ]
                        if state["n_reclass_fid"] == "10":
                            entries.append({"id": "n_reclass", "folderId": "10", "status": "normal"})
                        if state["include_unknown"]:
                            entries.append({"id": "n_unk", "folderId": "10", "status": "normal"})
                        if state["reverse_list"]:
                            entries.reverse()
                        return 200, {
                            "code": 0,
                            "data": {
                                "lastPage": True,
                                "syncTag": "s1",
                                "folders": [
                                    {"id": "10", "subject": "家庭", "status": "normal"},
                                    {"id": "20", "subject": "家庭", "status": "normal"},
                                    {"id": "f_con", "subject": "CON.abc", "status": "normal"},
                                    {"id": "f_zw", "subject": "工作\u200b", "status": "normal"},
                                ],
                                "entries": entries,
                            },
                        }
                    if path.startswith("/note/full/folder"):
                        return 200, {
                            "code": 0,
                            "data": {
                                "lastPage": True,
                                "lastNoteId": "np_same",
                                "entries": [{"id": "np_same", "folderId": "2", "status": "normal"}],
                            },
                        }
                    if path.startswith("/note/note/100123456/"):
                        return 200, {"code": 0, "data": {"entry": {"id": "100123456", "folderId": "10", "subject": "同名笔记", "content": f"alpha-v{state['n_rev']}"}}}
                    if path.startswith("/note/note/200123456/"):
                        return 200, {"code": 0, "data": {"entry": {"id": "200123456", "folderId": "20", "subject": "同名笔记", "content": "beta"}}}
                    if path.startswith("/note/note/np_same/"):
                        return 200, {"code": 0, "data": {"entry": {"id": "np_same", "folderId": state["np_same_fid"], "subject": "私密内容", "content": "top-secret"}}}
                    if path.startswith("/note/note/n_reclass/"):
                        return 200, {"code": 0, "data": {"entry": {"id": "n_reclass", "folderId": state["n_reclass_fid"], "subject": "迁移笔记", "content": f"reclass-{state['n_reclass_fid']}"}}}
                    if path.startswith("/note/note/n_unk/"):
                        return 200, {"code": 0, "data": {"entry": {"id": "n_unk", "subject": "缺分类", "content": "x"}}}
                    if path.startswith("/note/note/n_move/"):
                        return 200, {
                            "code": 0,
                            "data": {
                                "entry": {
                                    "id": "n_move",
                                    "folderId": state["n_move_fid"],
                                    "subject": "移动带附件",
                                    "content": "<text>图</text><img fileid=\"att_m\"/>",
                                    "setting": {"data": [{"fileId": "att_m", "mimeType": "image/png", "digest": png_sha}]},
                                }
                            },
                        }
                    if path.startswith("/note/note/n_con/"):
                        return 200, {
                            "code": 0,
                            "data": {
                                "entry": {
                                    "id": "n_con",
                                    "folderId": "f_con",
                                    "subject": "设备名",
                                    "content": "<text>x</text><img fileid=\"att_c\"/>",
                                    "setting": {"data": [{"fileId": "att_c", "mimeType": "image/png", "digest": png_sha}]},
                                }
                            },
                        }
                    if path.startswith("/note/note/n_zw/"):
                        return 200, {
                            "code": 0,
                            "data": {
                                "entry": {
                                    "id": "n_zw",
                                    "folderId": "f_zw",
                                    "subject": "零宽",
                                    "content": "<text>z</text><img fileid=\"att_z\"/>",
                                    "setting": {"data": [{"fileId": "att_z", "mimeType": "image/png", "digest": png_sha}]},
                                }
                            },
                        }
                    if path.startswith("/file/full/v2"):
                        return 200, {
                            "code": 0,
                            "data": {"kss": {"secure_key": "", "blocks": [{"sha1": png_sha, "urls": ["https://example.invalid/a.png"]}]}},
                        }
                    return 404, {"code": 404}

                def open_download_stream(self, _url: str, **_kw: Any) -> Any:
                    return io.BytesIO(png_bytes)

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda *_a: _Client(),  # type: ignore[arg-type,return-value]
                start_scheduler=False,
                start_realtime=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = "acct_n2"
                svc._accounts_meta[aid] = {"userId": "100", "nickname": "N2", "status": "ok"}
                svc._sessions[aid] = {"userId": "100", "deviceId": "d", "cloudCookies": {"serviceToken": "s"}}

                # Item 16: reject string "false" for private flags
                with self.assertRaises(service.MiCloudError) as ctx_bool:
                    svc.save_task(
                        {
                            "name": "非法布尔",
                            "accountId": aid,
                            "taskType": "note",
                            "targetDir": "/nas/pool0/u100/data/notes_x",
                            "includePrivateNotes": "false",
                            "privateNotesConfirmed": "false",
                        }
                    )
                self.assertEqual(ctx_bool.exception.code, "TASK_INVALID_PARAM")

                # Item 4: intra-task private root equal/ancestor or reserved _history/todos rejected
                for bad_parent, bad_name, hide in (
                    ("/nas/pool0/u100/data", "notes_main", False),
                    ("/nas/pool0/u100/data/notes_main", "todos", False),
                    ("/nas/pool0/u100/data/notes_main", "_history", False),
                ):
                    with self.assertRaises(service.MiCloudError) as ctx_ip:
                        svc.save_task(
                            {
                                "name": "自冲突",
                                "accountId": aid,
                                "taskType": "note",
                                "targetDir": "/nas/pool0/u100/data/notes_main",
                                "includePrivateNotes": True,
                                "privateNotesConfirmed": True,
                                "privateParentPath": bad_parent,
                                "privateFolderName": bad_name,
                                "privateHideDot": hide,
                            }
                        )
                    self.assertEqual(ctx_ip.exception.code, "PRIVATE_DIR_CONFLICT")

                # Item 4: non-hidden private folder "家庭" inside targetDir + two same-named regular folders
                tid = svc.save_task(
                    {
                        "name": "笔记全隔离",
                        "accountId": aid,
                        "taskType": "note",
                        "targetDir": "/nas/pool0/u100/data/notes_main",
                        "includeTodo": False,
                        "noteArchiveHistory": True,
                        "includePrivateNotes": True,
                        "privateNotesConfirmed": True,
                        "privateParentPath": "/nas/pool0/u100/data/notes_main",
                        "privateFolderName": "家庭",
                        "privateHideDot": False,
                        "schedule": "manual",
                    }
                )["task"]["id"]
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                nroot = data_dir / "notes_main"
                book = svc._get_ledger(aid)
                r10 = book.get_synced_item(tid, "note_md:100123456")
                r20 = book.get_synced_item(tid, "note_md:200123456")
                rp = book.get_synced_item(tid, "note_md:np_same")
                self.assertIsNotNone(r10)
                self.assertIsNotNone(r20)
                self.assertIsNotNone(rp)
                dirs = {
                    Path(r10["relPath"]).parts[0],  # type: ignore[index]
                    Path(r20["relPath"]).parts[0],  # type: ignore[index]
                    Path(rp["relPath"]).name if not str(rp["relPath"]).startswith("/") else Path(str(rp["relPath"])).parent.name,  # type: ignore[index]
                }
                self.assertEqual(len(dirs), 3, f"expected 3 isolated folders, got {dirs}")

                # Item 13: moving note from folder 10 -> 20 materializes attachment in new folder
                state["n_move_fid"] = "20"
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                moved_md = book.get_synced_item(tid, "note_md:n_move")
                moved_att = book.get_synced_item(tid, "note_att:n_move:att_m")
                self.assertIsNotNone(moved_md)
                self.assertIsNotNone(moved_att)
                self.assertEqual(
                    Path(str(moved_md["relPath"])).parent,  # type: ignore[index]
                    Path(str(moved_att["relPath"])).parent.parent,  # type: ignore[index]
                )
                self.assertEqual((nroot / str(moved_att["relPath"])).read_bytes(), png_bytes)  # type: ignore[index]

                # D1: CON.abc & 工作\u200b sync -> delete attachment -> repair(redownload) succeeds
                for att_id in ("note_att:n_con:att_c", "note_att:n_zw:att_z"):
                    arow = book.get_synced_item(tid, att_id)
                    self.assertIsNotNone(arow)
                    apath = nroot / str(arow["relPath"])  # type: ignore[index]
                    self.assertTrue(apath.is_file())
                    for seg in Path(str(arow["relPath"])).parts:  # type: ignore[index]
                        self.assertNotEqual(seg.split(".", 1)[0].upper(), "CON")
                        self.assertNotIn("\u200b", seg)
                    apath.unlink()
                    apath.parent.rmdir()
                    svc.enqueue_repair(tid, [{"itemId": att_id, "action": "redownload"}])
                    self.assertTrue(svc.run_next_job_sync())
                    self.assertEqual(svc.list_runs(task_id=tid, limit=1)[0]["status"], "succeeded")
                    self.assertEqual(apath.read_bytes(), png_bytes)

                # Item 6: _history replaced by regular file fails item & keeps old version A intact
                old_alpha_path = nroot / str(r10["relPath"])  # type: ignore[index]
                old_alpha_text = old_alpha_path.read_text(encoding="utf-8")
                hist_blocker = nroot / paths.DRIVE_HISTORY_DIR_NAME
                hist_blocker.write_text("not-a-dir", encoding="utf-8")
                state["n_rev"] = 2
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.list_runs(task_id=tid, limit=1)[0]["status"], "partial")
                self.assertEqual(old_alpha_path.read_text(encoding="utf-8"), old_alpha_text)
                hist_blocker.unlink()

                # Item 16: running note task rejects includeTodo toggle with 409; idle toggle preserves ledger
                with svc._queue_cond:
                    svc._active_job = {"taskId": tid, "accountId": aid, "cancel": threading.Event(), "progress": {}}
                try:
                    with self.assertRaises(service.MiCloudError) as ctx_run:
                        svc.save_task(
                            {
                                "id": tid,
                                "name": "笔记全隔离",
                                "accountId": aid,
                                "taskType": "note",
                                "targetDir": "/nas/pool0/u100/data/notes_main",
                                "includeTodo": True,
                                "includePrivateNotes": True,
                                "privateParentPath": "/nas/pool0/u100/data/notes_main",
                                "privateFolderName": "家庭",
                                "privateHideDot": False,
                            }
                        )
                    self.assertEqual(ctx_run.exception.code, "TASK_RUNNING")
                finally:
                    with svc._queue_cond:
                        svc._active_job = None
                before_cnt = book.count_synced(tid)
                t_off = svc.save_task(
                    {
                        "id": tid,
                        "name": "笔记全隔离",
                        "accountId": aid,
                        "taskType": "note",
                        "targetDir": "/nas/pool0/u100/data/notes_main",
                        "includeTodo": True,
                        "includePrivateNotes": False,
                    }
                )
                self.assertFalse(t_off["cursorReset"])
                self.assertEqual(book.count_synced(tid), before_cnt)

                # Item 3: note moved regular -> private while disabled is skipped on sync & rejected on repair
                reclass_row = book.get_synced_item(tid, "note_md:n_reclass")
                self.assertIsNotNone(reclass_row)
                reclass_path = nroot / str(reclass_row["relPath"])  # type: ignore[index]
                orig_reclass_text = reclass_path.read_text(encoding="utf-8")
                state["n_reclass_fid"] = "2"
                state["include_unknown"] = True
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(reclass_path.read_text(encoding="utf-8"), orig_reclass_text)
                self.assertTrue(any(it["itemId"] == "note:n_unk" for it in svc.list_failed_items(tid)["items"]))
                reclass_path.unlink()
                svc.enqueue_repair(tid, [{"itemId": "note_md:n_reclass", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.list_runs(task_id=tid, limit=1)[0]["status"], "failed")
                self.assertFalse(reclass_path.exists())
                # Also private -> regular repair rejected with NOTE_SCOPE_CHANGED
                np_same_rel = str(rp["relPath"])  # type: ignore[index]
                np_same_host = data_dir / np_same_rel.removeprefix("/nas/pool0/u100/data/")
                np_same_host.unlink()
                svc.enqueue_verify(tid, verify_mode="quick")
                self.assertTrue(svc.run_next_job_sync())
                state["np_same_fid"] = "10"
                svc.enqueue_repair(tid, [{"itemId": "note_md:np_same", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.list_runs(task_id=tid, limit=1)[0]["status"], "failed")
                np_rep_items = [it for it in svc.get_verify_report(tid)["report"]["items"] if it["itemId"] == "note_md:np_same"]
                self.assertEqual(len(np_rep_items), 1)
                self.assertIn("NOTE_SCOPE_CHANGED", np_rep_items[0].get("error", ""))
                self.assertFalse(np_same_host.exists())
                state["np_same_fid"] = "2"
                state["n_reclass_fid"] = "10"
            finally:
                svc.close()

        # Item 5: Two same-title notes with same last-6-digits in SAME folder, both orders
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            (pool / "u100" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool, "u100", require_ready=True, require_mount=False)
            order = {"rev": False}

            class _CollClient:
                def send_auto_renewal(self) -> bool:
                    return True

                def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                    if path.startswith("/note/full/page"):
                        es = [
                            {"id": "100123456", "folderId": "0", "status": "normal"},
                            {"id": "200123456", "folderId": "0", "status": "normal"},
                        ]
                        if order["rev"]:
                            es.reverse()
                        return 200, {"code": 0, "data": {"lastPage": True, "syncTag": "1", "folders": [], "entries": es}}
                    if path.startswith("/note/note/100123456/"):
                        return 200, {"code": 0, "data": {"entry": {"id": "100123456", "folderId": "0", "subject": "重复标题", "content": "one"}}}
                    if path.startswith("/note/note/200123456/"):
                        return 200, {"code": 0, "data": {"entry": {"id": "200123456", "folderId": "0", "subject": "重复标题", "content": "two"}}}
                    return 404, {"code": 404}

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda *_a: _CollClient(),  # type: ignore[arg-type,return-value]
                start_scheduler=False,
                start_realtime=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = "acct_c5"
                svc._accounts_meta[aid] = {"userId": "100", "nickname": "C5", "status": "ok"}
                svc._sessions[aid] = {"userId": "100", "deviceId": "d", "cloudCookies": {"serviceToken": "s"}}
                tid = svc.save_task(
                    {
                        "name": "同名笔记",
                        "accountId": aid,
                        "taskType": "note",
                        "targetDir": "/nas/pool0/u100/data/same_notes",
                        "includeTodo": False,
                        "noteArchiveHistory": False,
                        "schedule": "manual",
                    }
                )["task"]["id"]
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                book = svc._get_ledger(aid)
                p1 = book.get_synced_item(tid, "note_md:100123456")["relPath"]  # type: ignore[index]
                p2 = book.get_synced_item(tid, "note_md:200123456")["relPath"]  # type: ignore[index]
                self.assertNotEqual(p1, p2)
                order["rev"] = True
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(book.get_synced_item(tid, "note_md:100123456")["relPath"], p1)  # type: ignore[index]
                self.assertEqual(book.get_synced_item(tid, "note_md:200123456")["relPath"], p2)  # type: ignore[index]
            finally:
                svc.close()

    def test_shared_legacy_repair_and_note_case_rename(self) -> None:
        # Reviewer A #13 & #15: shared legacy note path refuses overwrite/redownload; note_att copy keeps verify anomaly
        # Reviewer A #14: folder A -> a rename materializes attachment via single-fd read and updates ledger
        att_bytes = b"\x89PNG\r\n\x1a\natt-round4"
        att_sha = hashlib.sha1(att_bytes).hexdigest()
        av_a = b"\xff\xd8\xff\xe0avatar-A"
        av_b = b"\xff\xd8\xff\xe0avatar-B-kept"
        note_state = {"folder_name": "A"}

        class _NoteClient:
            def send_auto_renewal(self) -> bool:
                return True

            def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                if path.startswith("/note/full/page"):
                    return 200, {
                        "code": 0,
                        "data": {
                            "lastPage": True,
                            "syncTag": "nt_r4",
                            "folders": [{"id": "4", "subject": note_state["folder_name"], "status": "normal"}],
                            "entries": [{"id": "nMove", "folderId": "4", "status": "normal", "subject": "MoveNote"}],
                        },
                    }
                if path.startswith("/note/note/nMove/"):
                    return 200, {"code": 0, "data": {"entry": {"id": "nMove", "folderId": "4", "subject": "MoveNote", "content": "move-body", "setting": {"data": [{"fileId": "attMove", "mimeType": "image/png", "digest": att_sha}]}}}}
                if path.startswith("/note/note/nA/") or path.startswith("/note/note/nB/"):
                    nid = "nA" if "nA" in path else "nB"
                    return 200, {"code": 0, "data": {"entry": {"id": nid, "folderId": "0", "subject": "Same", "content": f"body-{nid}", "setting": {"data": [{"fileId": "attR4", "mimeType": "image/png", "digest": att_sha}]}}}}
                if path.startswith("/file/full/v2"):
                    return 200, {"code": 0, "data": {"kss": {"secure_key": "", "blocks": [{"sha1": att_sha, "urls": ["https://example.invalid/att.png"]}]}}}
                return 404, {"code": 404}

            def open_download_stream(self, _url: str, **_kw: Any) -> Any:
                return io.BytesIO(att_bytes)

            def open_session_stream(self, path_and_query: str, **_kw: Any) -> Any:
                if "av_shared_a" in path_and_query:
                    return io.BytesIO(av_a)
                if "av_shared_b" in path_and_query:
                    return io.BytesIO(av_b)
                raise auth.MiCloudError("HTTP_NOT_FOUND", "404", 404)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            data_dir = pool / "u100" / "data"
            data_dir.mkdir(parents=True)
            sandbox = DataPoolSandbox(pool, "u100", require_ready=True, require_mount=False)
            svc = service.MiCloudBackupService(root / "state", sandbox, client_factory=lambda *_a: _NoteClient(), start_scheduler=False, start_realtime=False, retry_backoff_sec=0.0)  # type: ignore[arg-type,return-value]
            try:
                aid = "acct_nr4"
                svc._accounts_meta[aid] = {"userId": "100", "nickname": "nr4", "status": "ok"}
                svc._sessions[aid] = {"userId": "100", "deviceId": "d", "cloudCookies": {"serviceToken": "s"}}
                tid = svc.save_task({"name": "nr4", "accountId": aid, "taskType": "note", "targetDir": "/nas/pool0/u100/data/nr4", "includeTodo": False, "schedule": "manual"})["task"]["id"]
                # Already-initialized legacy path claims, not a new unchecked root.
                svc._tasks[tid].pop("targetDirPendingEmptyCheck", None)
                lgr = svc._get_ledger(aid)
                shared_dir = data_dir / "nr4" / "未分类"
                (shared_dir / "attachments").mkdir(parents=True)
                shared_json = shared_dir / "Same.json"
                shared_json.write_bytes(b'{"owner":"B"}')
                for nid in ("nA", "nB"):
                    lgr.record_synced_item(task_id=tid, item_id=f"note_json:{nid}", album_id="0", is_shared=False, file_name="Same.json", rel_path="未分类/Same.json", size_bytes=len(b'{"owner":"B"}'), sha1=hashlib.sha1(b'{"owner":"B"}').hexdigest(), media_type="document", date_taken_ms=0)
                svc.enqueue_repair(tid, [{"itemId": "note_json:nA", "action": "overwrite"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(shared_json.read_bytes(), b'{"owner":"B"}')
                self.assertEqual(svc.list_runs(task_id=tid, limit=1)[0]["failedCount"], 1)

                # Attachment copy keeps canonical anomaly & original file untouched
                att_file = shared_dir / "attachments" / "attR4.png"
                att_file.write_bytes(b"corrupt")
                lgr.record_synced_item(task_id=tid, item_id="note_att:nA:attR4", album_id="0", is_shared=False, file_name="attR4.png", rel_path="未分类/attachments/attR4.png", size_bytes=len(att_bytes), sha1=att_sha, disk_sha1=att_sha, media_type="attachment", mime_type="image/png", date_taken_ms=0)
                svc.enqueue_verify(tid, verify_mode="deep")
                self.assertTrue(svc.run_next_job_sync())
                svc.enqueue_repair(tid, [{"itemId": "note_att:nA:attR4", "action": "copy"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(att_file.read_bytes(), b"corrupt")
                rep = svc.get_verify_report(tid)["report"]
                att_issue = next((it for it in rep["items"] if it["itemId"] == "note_att:nA:attR4"), None)
                self.assertIsNotNone(att_issue)
                self.assertIn("已另存云端副本", att_issue["error"])

                # Reviewer A #14: folder A -> a rename materializes attachment & updates ledger relPath
                t_move = svc.save_task({"name": "nmove", "accountId": aid, "taskType": "note", "targetDir": "/nas/pool0/u100/data/nmove", "includeTodo": False, "schedule": "manual"})["task"]["id"]
                svc.enqueue_task(t_move, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                att_row_1 = lgr.get_synced_item(t_move, "note_att:nMove:attMove")
                self.assertIsNotNone(att_row_1)
                self.assertTrue(str(att_row_1["relPath"]).startswith("A/attachments/"))
                note_state["folder_name"] = "a"
                with unittest.mock.patch.object(os.path, "samefile", return_value=False):
                    svc.enqueue_task(t_move, mode="sync", trigger_type="manual")
                    self.assertTrue(svc.run_next_job_sync())
                att_row_2 = lgr.get_synced_item(t_move, "note_att:nMove:attMove")
                self.assertIsNotNone(att_row_2)
                self.assertTrue(str(att_row_2["relPath"]).startswith("a/attachments/"))
                self.assertEqual(att_row_2["sha1"], att_sha)

                # Reviewer A #13: shared legacy contact avatar refuses in-place overwrite
                t_ct = svc.save_task({"name": "ct_shared", "accountId": aid, "taskType": "contact", "targetDir": "/nas/pool0/u100/data/ct_shared", "schedule": "manual"})["task"]["id"]
                av_dir = data_dir / "ct_shared" / "avatars"
                av_dir.mkdir(parents=True)
                legacy_av = av_dir / "legacy.jpg"
                legacy_av.write_bytes(av_b)
                av_b_sha = hashlib.sha1(av_b).hexdigest()
                for afid in ("av_shared_a", "av_shared_b"):
                    lgr.record_synced_item(
                        task_id=t_ct,
                        item_id=f"contact_avatar:{afid}",
                        album_id="contact",
                        is_shared=False,
                        file_name="legacy.jpg",
                        rel_path="avatars/legacy.jpg",
                        size_bytes=len(av_b),
                        sha1=av_b_sha,
                        disk_sha1=av_b_sha,
                        media_type="image",
                        mime_type="image/jpeg",
                        date_taken_ms=0,
                    )
                svc.enqueue_repair(t_ct, [{"itemId": "contact_avatar:av_shared_a", "action": "overwrite"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.list_runs(task_id=t_ct, limit=1)[0]["failedCount"], 1)
                self.assertEqual(legacy_av.read_bytes(), av_b)
            finally:
                svc.close()

    def test_cross_type_dir_isolation_and_case_insensitive_overlap(self) -> None:
        import drive

        self.assertTrue(service._paths_overlap("/nas/pool0/u100/data/Backup", "/nas/pool0/u100/data/backup"))
        self.assertTrue(service._paths_overlap("/nas/pool0/u100/data/Café", "/nas/pool0/u100/data/Cafe\u0301/sub"))

        drv_bytes = b"drive-original-contacts-bytes-must-not-be-overwritten-123"
        drv_sha = hashlib.sha1(drv_bytes).hexdigest()
        vcf_bytes = b"BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Alice\r\nTEL:13800001111\r\nEND:VCARD\r\n"

        class _Client:
            def send_auto_renewal(self) -> bool:
                return True

            def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                if "/drive/v2/user/records/sync" in path:
                    return 200, {
                        "code": 0,
                        "data": {
                            "hasMore": False,
                            "syncToken": "t1",
                            "list": [
                                {
                                    "id": "f1",
                                    "parentId": "0",
                                    "type": "file",
                                    "name": "contacts_latest.vcf",
                                    "status": "normal",
                                    "privacyStatus": "NORMAL",
                                    "size": len(drv_bytes),
                                    "sha1": drv_sha,
                                }
                            ],
                        },
                    }
                if "/files/download" in path:
                    return 200, {
                        "code": 0,
                        "data": {
                            "downLoads": [
                                {"kss": {"secure_key": "", "blocks": [{"sha1": drv_sha, "urls": ["https://example.invalid/c"]}]}}
                            ]
                        },
                    }
                if "/contacts/initdata" in path:
                    return 200, {"code": 10016}
                return 404, {"code": 404}

            def open_download_stream(self, _url: str, **_kw: Any) -> Any:
                return io.BytesIO(drv_bytes)

            def open_session_stream(self, path_and_query: str, **_kw: Any) -> Any:
                if "/contacts/export" in path_and_query:
                    return io.BytesIO(vcf_bytes)
                raise auth.MiCloudError("HTTP_NOT_FOUND", "not found", 404)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            (pool / "u100" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool, "u100", require_ready=True, require_mount=False)
            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda *_a: _Client(),  # type: ignore[arg-type,return-value]
                start_scheduler=False,
                start_realtime=False,
                retry_backoff_sec=0.0,
            )
            try:
                for aid in ("acct_a", "acct_b"):
                    svc._accounts_meta[aid] = {"userId": "100", "nickname": aid, "status": "ok"}
                    svc._sessions[aid] = {"userId": "100", "deviceId": "d", "cloudCookies": {"serviceToken": "s"}}

                t_drv = svc.save_task(
                    {
                        "name": "云盘",
                        "accountId": "acct_a",
                        "taskType": "drive",
                        "targetDir": "/nas/pool0/u100/data/Shared",
                        "driveScope": "all",
                        "schedule": "manual",
                    }
                )["task"]["id"]
                svc.enqueue_task(t_drv, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                drv_file = pool / "u100" / "data" / "Shared" / "contacts_latest.vcf"
                self.assertEqual(drv_file.read_bytes(), drv_bytes)

                # Same dir, nested child, case-folded alias, cross-account, and private path crossover all blocked
                for bad_target, acct in (
                    ("/nas/pool0/u100/data/Shared", "acct_a"),
                    ("/nas/pool0/u100/data/shared/sub", "acct_a"),
                    ("/nas/pool0/u100/data/SHARED", "acct_b"),
                ):
                    with self.assertRaises(service.MiCloudError) as ctx:
                        svc.save_task(
                            {
                                "name": "冲突通讯录",
                                "accountId": acct,
                                "taskType": "contact",
                                "targetDir": bad_target,
                                "schedule": "manual",
                            }
                        )
                    self.assertEqual(ctx.exception.code, "TASK_DIR_CONFLICT")

                with self.assertRaises(service.MiCloudError) as ctx_priv:
                    svc.save_task(
                        {
                            "name": "冲突私密笔记",
                            "accountId": "acct_a",
                            "taskType": "note",
                            "targetDir": "/nas/pool0/u100/data/NoteOnly",
                            "includePrivateNotes": True,
                            "privateNotesConfirmed": True,
                            "privateParentPath": "/nas/pool0/u100/data/shared",
                            "privateFolderName": "私密",
                            "privateHideDot": True,
                            "schedule": "manual",
                        }
                    )
                self.assertEqual(ctx_priv.exception.code, "TASK_DIR_CONFLICT")

                # Legacy overlapping config injected directly must refuse sync & non-forget repair
                t_legacy = svc.save_task(
                    {
                        "name": "历史通讯录",
                        "accountId": "acct_a",
                        "taskType": "contact",
                        "targetDir": "/nas/pool0/u100/data/ContactsOK",
                        "schedule": "manual",
                    }
                )["task"]["id"]
                with svc._lock:
                    svc._tasks[t_legacy]["targetDir"] = "/nas/pool0/u100/data/Shared"
                with self.assertRaises(service.MiCloudError) as ctx_enq:
                    svc.enqueue_task(t_legacy, mode="sync", trigger_type="manual")
                self.assertEqual(ctx_enq.exception.code, "TASK_DIR_CONFLICT")
                with self.assertRaises(service.MiCloudError) as ctx_rep:
                    svc.enqueue_repair(t_legacy, [{"itemId": "contact:vcf", "action": "overwrite"}])
                self.assertEqual(ctx_rep.exception.code, "TASK_DIR_CONFLICT")
                # Direct queue bypass inside _execute_job also refuses to touch Drive file
                with svc._queue_cond:
                    svc._queue.append(
                        {
                            "taskId": t_legacy,
                            "taskName": "历史通讯录",
                            "taskType": "contact",
                            "accountId": "acct_a",
                            "mode": "sync",
                            "triggerType": "manual",
                            "extra": {},
                        }
                    )
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.list_runs(task_id=t_legacy, limit=1)[0]["status"], "failed")
                self.assertEqual(drv_file.read_bytes(), drv_bytes)

                # Separate dir succeeds cleanly
                svc.save_task(
                    {
                        "id": t_legacy,
                        "name": "历史通讯录",
                        "accountId": "acct_a",
                        "taskType": "contact",
                        "targetDir": "/nas/pool0/u100/data/ContactsOK",
                        "schedule": "manual",
                    }
                )
                svc.enqueue_task(t_legacy, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual((pool / "u100" / "data" / "ContactsOK" / "contacts_latest.vcf").read_bytes(), vcf_bytes)
                self.assertEqual(drv_file.read_bytes(), drv_bytes)
            finally:
                svc.close()

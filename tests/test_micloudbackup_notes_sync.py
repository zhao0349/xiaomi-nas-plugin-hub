"""Tests for MiCloudBackup E2EE text decryption and Notes sync/repair."""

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

try:
    from .micloudbackup_test_support import (
        BACKEND_DIR,
        DataPoolSandbox,
        REPO_ROOT,
        SecurityBoundaryError,
        _FakeMiCloudClient,
        _encrypt_record_key_be,
        _fast_sqlite_ledgers,
        _isolated_micloud_fixture,
        _make_fake_response,
        _setup_fast_sqlite_ledgers,
        audio_meta,
        auth,
        crypto_openssl,
        e2ee,
        exif,
        gallery,
        ledger,
        make_text_e2ee_payload,
        mcb_app,
        mipush,
        paths,
        recorder,
        service,
        xiaomi_auth,
        xmp,
    )
except ImportError:
    from micloudbackup_test_support import (
        BACKEND_DIR,
        DataPoolSandbox,
        REPO_ROOT,
        SecurityBoundaryError,
        _FakeMiCloudClient,
        _encrypt_record_key_be,
        _fast_sqlite_ledgers,
        _isolated_micloud_fixture,
        _make_fake_response,
        _setup_fast_sqlite_ledgers,
        audio_meta,
        auth,
        crypto_openssl,
        e2ee,
        exif,
        gallery,
        ledger,
        make_text_e2ee_payload,
        mcb_app,
        mipush,
        paths,
        recorder,
        service,
        xiaomi_auth,
        xmp,
    )


class MiCloudBackupNotesSyncTest(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        _setup_fast_sqlite_ledgers(self)

    def _make_text_e2ee_payload(self, plaintext: str, app_key_bytes: bytes, app_key_ver: int = 100) -> tuple[str, dict[str, Any]]:
        return make_text_e2ee_payload(plaintext, app_key_bytes, app_key_ver)

    def test_e2ee_text_decryption_header_missing_key_and_tamper(self) -> None:
        app_key = os.urandom(32)
        keys = {100: e2ee.b64u_encode(app_key)}
        cipher_b64, enc_info = self._make_text_e2ee_payload("你好，小米云 E2EE 文本", app_key, 100)
        self.assertEqual(e2ee.decrypt_e2ee_text(cipher_b64, enc_info, keys), "你好，小米云 E2EE 文本")
        # Plaintext passthrough when encryptInfo is absent
        self.assertEqual(e2ee.decrypt_e2ee_text("plain text", None, keys), "plain text")
        # Missing key raises E2EE_UNLOCK_REQUIRED
        with self.assertRaises(e2ee.E2eeError) as ctx_miss:
            e2ee.decrypt_e2ee_text(cipher_b64, enc_info, {})
        self.assertEqual(ctx_miss.exception.code, "E2EE_UNLOCK_REQUIRED")
        # Tampered magic-header ciphertext must raise (never silently fallback)
        bad_raw = bytearray(e2ee.b64u_decode(cipher_b64))
        bad_raw[-1] ^= 0xFF
        with self.assertRaises(e2ee.E2eeError) as ctx_bad:
            e2ee.decrypt_e2ee_text(e2ee.b64u_encode(bytes(bad_raw)), enc_info, keys)
        self.assertEqual(ctx_bad.exception.code, "E2EE_DECRYPT_FAILED")
        # Malformed base64 in encryptInfo must raise E2eeError instead of binascii.Error
        with self.assertRaises(e2ee.E2eeError) as ctx_b64:
            e2ee.unwrap_record_key(
                {"appKeyVersion": 100, "encryptedRecordKey": "a", "recordIV": enc_info["recordIV"]},
                keys,
            )
        self.assertEqual(ctx_b64.exception.code, "E2EE_METADATA_INVALID")

    def test_note_lists_reject_malformed_active_rows_and_preserve_explicit_tombstones(self) -> None:
        import notes as notes_mod

        class _ListClient:
            def __init__(self, data: dict[str, Any]) -> None:
                self.data = data

            def get_json(self, _path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                return 200, {"code": 0, "data": self.data}

        normal = notes_mod.list_notes_and_folders
        private = notes_mod.list_private_notes
        todo = lambda c: notes_mod.list_todos(c, {})
        for load_list, page in (
            (normal, {"lastPage": True, "entries": [None]}),
            (normal, {"lastPage": True, "entries": [{"subject": "no id"}]}),
            (normal, {"lastPage": True, "entries": [], "folders": [None]}),
            (normal, {"lastPage": True, "entries": [], "folders": [{"name": "no id"}]}),
            (private, {"lastPage": True, "entries": [None]}),
            (private, {"lastPage": True, "entries": [{"id": False}]}),
            (todo, {"hasMore": False, "records": [None]}),
            (todo, {"hasMore": False, "records": [{"contentJson": {"content": "no id"}}]}),
            (todo, {"hasMore": False, "records": [{"id": "t", "contentJson": None}]}),
            (todo, {"hasMore": False, "records": [{"id": "t", "contentJson": {"entity": []}}]}),
        ):
            with self.subTest(page=page):
                with self.assertRaises(auth.MiCloudError) as err:
                    load_list(_ListClient(page))
                self.assertEqual(err.exception.code, "PAGINATION_INCOMPLETE")

        entries, folders = normal(_ListClient({
            "lastPage": True,
            "entries": [
                {"id": "n", "folderId": "4"},
                {"id": "gone", "folderId": "0"},
                {"id": "gone", "status": "deleted"},
                {"folderId": "2"},  # private row is outside the ordinary list
                {"status": "deleted"},
            ],
            "folders": [{"id": "4", "name": "work"}, {"status": "deleted"}, {"id": "2"}],
        }))
        self.assertEqual([e["id"] for e in entries], ["n"])
        self.assertEqual(folders["4"], "work")
        self.assertNotIn("2", folders)
        self.assertEqual(private(_ListClient({
            "lastPage": True, "entries": [{"id": "gone"}, {"id": "gone", "status": "deleted"}],
        })), [])
        records = todo(_ListClient({
            "hasMore": False,
            "records": [
                {"id": "inactive", "contentJson": {"content": "old"}},
                {"id": "inactive", "status": "deleted"},
                {"status": "deleted"},
                {"id": "direct", "contentJson": {"content": "direct"}},
                {"id": "nested", "contentJson": {"entity": {"content": "nested"}}},
            ],
        }))
        self.assertEqual({r["id"]: r["content"] for r in records}, {"direct": "direct", "nested": "nested"})
        self.assertEqual(todo(_ListClient({"hasMore": False, "records": []})), [])

    def test_note_malformed_todo_snapshot_and_shared_attachment_repair(self) -> None:
        att_bytes = b"\x89PNG\r\n\x1a\nshared-note-fixture"
        att_sha = hashlib.sha1(att_bytes).hexdigest()

        class _NoteClient:
            malformed_todo = False

            def send_auto_renewal(self) -> bool:
                return True

            def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                if path.startswith("/note/full/page"):
                    return 200, {"code": 0, "data": {
                        "lastPage": True,
                        "folders": [{"id": "4", "subject": "work"}],
                        "entries": [{"id": nid, "folderId": "4"} for nid in ("n1", "n2")],
                    }}
                if path.startswith("/note/note/"):
                    nid = path.split("/")[3]
                    return 200, {"code": 0, "data": {"entry": {
                        "id": nid, "folderId": "4", "subject": f"note-{nid}", "content": "fixture",
                        "setting": {"data": [{"fileId": "shared", "mimeType": "image/png", "digest": att_sha}]},
                    }}}
                if path.startswith("/file/full/v2"):
                    return 200, {"code": 0, "data": {"kss": {
                        "secure_key": "", "blocks": [{"sha1": att_sha, "urls": ["https://example.invalid/att.png"]}],
                    }}}
                if path.startswith("/todo/v1/user/records"):
                    recs = [None] if self.malformed_todo else [{"id": "t1", "contentJson": {"content": "keep me"}}]
                    return 200, {"code": 0, "data": {"hasMore": False, "records": recs}}
                return 404, {"code": 404}

            def open_download_stream(self, _url: str, **_kw: Any) -> Any:
                return io.BytesIO(att_bytes)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            data_dir = pool / "u100" / "data"
            data_dir.mkdir(parents=True)
            sandbox = DataPoolSandbox(pool, "u100", require_ready=True, require_mount=False)
            client = _NoteClient()
            svc = service.MiCloudBackupService(root / "state", sandbox, client_factory=lambda *_a: client, start_scheduler=False, start_realtime=False, retry_backoff_sec=0.0)  # type: ignore[arg-type,return-value]
            try:
                aid = "acct_note_shared"
                svc._accounts_meta[aid] = {"userId": "100", "nickname": "Note", "status": "ok"}
                svc._sessions[aid] = {"userId": "100", "deviceId": "dev", "cloudCookies": {"serviceToken": "tok"}}
                svc._e2ee_keys[aid] = {"micloud": [{"appKeyVersion": 100, "appKey": e2ee.b64u_encode(b"\0" * 32)}]}
                tid = svc.save_task({
                    "name": "note fixtures", "accountId": aid, "taskType": "note",
                    "targetDir": "/nas/pool0/u100/data/notes", "schedule": "manual",
                    "includeTodo": True, "noteArchiveHistory": False,
                })["task"]["id"]
                lgr = svc._get_ledger(aid)
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.list_runs(task_id=tid, limit=1)[0]["status"], "succeeded")

                todo_dir = data_dir / "notes" / "todos"
                initial_todos = {p.name: p.read_bytes() for p in todo_dir.iterdir() if p.is_file()}
                self.assertEqual(json.loads(initial_todos["todos.json"])["count"], 1)
                client.malformed_todo = True
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.list_runs(task_id=tid, limit=1)[0]["status"], "failed")
                svc.enqueue_repair(tid, [{"itemId": "todo:json", "action": "overwrite"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.list_runs(task_id=tid, limit=1)[0]["status"], "failed")
                self.assertEqual({p.name: p.read_bytes() for p in todo_dir.iterdir() if p.is_file()}, initial_todos)
                client.malformed_todo = False

                ids = ["note_att:n1:shared", "note_att:n2:shared"]
                records = [lgr.get_synced_item(tid, iid) for iid in ids]
                self.assertTrue(all(records))
                rel = records[0]["relPath"]
                self.assertEqual(records[1]["relPath"], rel)
                p = data_dir / "notes" / rel
                self.assertEqual(p.read_bytes(), att_bytes)

                # Equal-length corruption is not repaired by a simple skip-on-size sync.
                p.write_bytes(b"x" * len(att_bytes))
                svc.enqueue_verify(tid, verify_mode="deep")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual({it["itemId"] for it in svc.get_verify_report(tid)["report"]["items"]}, set(ids))
                svc.enqueue_repair(tid, [{"itemId": ids[0], "action": "copy"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(lgr.get_synced_item(tid, ids[0])["relPath"], rel)
                self.assertNotEqual(p.read_bytes(), att_bytes)
                self.assertEqual({it["itemId"] for it in svc.get_verify_report(tid)["report"]["items"]}, set(ids))
                svc.enqueue_repair(tid, [{"itemId": ids[0], "action": "overwrite"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.list_runs(task_id=tid, limit=1)[0]["status"], "succeeded")
                self.assertEqual(p.read_bytes(), att_bytes)
                self.assertEqual(svc.get_verify_report(tid)["report"]["items"], [])

                # Both aliases also recover when their physical file is missing.
                p.unlink()
                svc.enqueue_verify(tid, verify_mode="quick")
                self.assertTrue(svc.run_next_job_sync())
                svc.enqueue_repair(tid, [{"itemId": ids[1], "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(p.read_bytes(), att_bytes)
                self.assertEqual(svc.get_verify_report(tid)["report"]["items"], [])
                svc.enqueue_verify(tid, verify_mode="deep")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.get_verify_report(tid)["report"]["items"], [])

                # A different attachment identity sharing the path remains a legacy conflict.
                lgr.record_synced_item(task_id=tid, item_id="note_att:n3:other", album_id="4", is_shared=False,
                    file_name=p.name, rel_path=rel, size_bytes=len(att_bytes), sha1=att_sha, disk_sha1=att_sha,
                    media_type="attachment", mime_type="image/png", date_taken_ms=0)
                p.write_bytes(b"another fixture")
                svc.enqueue_verify(tid, verify_mode="deep")
                self.assertTrue(svc.run_next_job_sync())
                svc.enqueue_repair(tid, [{"itemId": ids[0], "action": "overwrite"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.list_runs(task_id=tid, limit=1)[0]["status"], "failed")
                self.assertEqual(p.read_bytes(), b"another fixture")
            finally:
                svc.close()

    def test_note_service_markdown_mindmap_attachment_todo_private_history_verify_and_repair(self) -> None:
        import io

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            data_dir = pool_mount / "u100" / "data"
            data_dir.mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u100", require_ready=True, require_mount=False)

            app_key = os.urandom(32)
            app_key_b64 = e2ee.b64u_encode(app_key)
            png_bytes = b"\x89PNG\r\n\x1a\n" + b"note-img-data" * 5
            png_sha = hashlib.sha1(png_bytes).hexdigest()
            state = {"note1_rev": 1}

            n1_ct_v1, n1_enc_v1 = self._make_text_e2ee_payload(
                '<text>第一版笔记内容</text><input type="checkbox" checked="true">已完成事项</input><bullet>要点一</bullet>',
                app_key,
            )
            n1_ct_v2, n1_enc_v2 = self._make_text_e2ee_payload(
                '<text>第二版已修改内容</text>',
                app_key,
            )
            priv_ct, priv_enc = self._make_text_e2ee_payload("<text>机密私密笔记</text>", app_key)
            todo_ct, todo_enc = self._make_text_e2ee_payload("买牛奶", app_key)

            class _FakeNoteClient:
                def send_auto_renewal(self) -> bool:
                    return True

                def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                    if path.startswith("/note/full/page"):
                        return 200, {
                            "code": 0,
                            "data": {
                                "lastPage": True,
                                "syncTag": "nt1",
                                "folders": [{"id": "4", "subject": "工作", "status": "normal"}],
                                "entries": [
                                    {"id": "n1", "folderId": "4", "status": "normal", "subject": "项目笔记"},
                                    {"id": "n_mind", "folderId": "0", "status": "normal", "subject": "导图"},
                                ],
                            },
                        }
                    if path.startswith("/note/full/folder"):
                        return 200, {
                            "code": 0,
                            "data": {
                                "lastPage": True,
                                "lastNoteId": "np1",
                                "entries": [{"id": "np1", "folderId": "2", "status": "normal", "subject": "私密日记"}],
                            },
                        }
                    if path.startswith("/note/note/n1/"):
                        return 200, {
                            "code": 0,
                            "data": {
                                "entry": {
                                    "id": "n1",
                                    "folderId": "4",
                                    "subject": "项目笔记",
                                    "createDate": 1700000000000,
                                    "modifyDate": 1700000100000 if state["note1_rev"] == 1 else 1700000200000,
                                    "content": n1_ct_v1 if state["note1_rev"] == 1 else n1_ct_v2,
                                    "snippet": "摘要",
                                    "encryptInfo": n1_enc_v1 if state["note1_rev"] == 1 else n1_enc_v2,
                                    "setting": {
                                        "data": [{"fileId": "att1", "mimeType": "image/png", "digest": png_sha}]
                                    },
                                }
                            },
                        }
                    if path.startswith("/note/note/n_mind/"):
                        return 200, {
                            "code": 0,
                            "data": {
                                "entry": {
                                    "id": "n_mind",
                                    "folderId": "0",
                                    "subject": "架构导图",
                                    "content": "",
                                    "extraInfo": json.dumps(
                                        {
                                            "note_content_type": "mind",
                                            "mind_content": {
                                                "text": "中心主题",
                                                "children": [{"text": "分支A"}, {"text": "分支B"}],
                                            },
                                        },
                                        ensure_ascii=False,
                                    ),
                                }
                            },
                        }
                    if path.startswith("/note/note/np1/"):
                        return 200, {
                            "code": 0,
                            "data": {
                                "entry": {
                                    "id": "np1",
                                    "folderId": "2",
                                    "subject": "私密日记",
                                    "content": priv_ct,
                                    "snippet": priv_ct,
                                    "encryptInfo": priv_enc,
                                    "setting": {
                                        "data": [{"fileId": "att_priv", "mimeType": "image/png", "digest": png_sha}]
                                    },
                                }
                            },
                        }
                    if path.startswith("/file/full/v2"):
                        return 200, {
                            "code": 0,
                            "data": {
                                "kss": {
                                    "secure_key": "",
                                    "blocks": [{"sha1": png_sha, "urls": ["https://example.invalid/att1.png"]}],
                                }
                            },
                        }
                    if path.startswith("/todo/v1/user/records"):
                        return 200, {
                            "code": 0,
                            "data": {
                                "hasMore": False,
                                "syncToken": "td1",
                                "records": [
                                    {
                                        "id": "t1",
                                        "status": "normal",
                                        "contentJson": {
                                            "entity": {
                                                "id": "t1",
                                                "content": todo_ct,
                                                "plainText": todo_ct,
                                                "isFinish": 0,
                                                "encryptInfo": todo_enc,
                                            }
                                        },
                                    }
                                ],
                            },
                        }
                    return 404, {"code": 404}

                def open_download_stream(self, _url: str, **_kw: Any) -> Any:
                    return io.BytesIO(png_bytes)

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda _s, _cb: _FakeNoteClient(),  # type: ignore[arg-type,return-value]
                start_scheduler=False,
                start_realtime=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = "acct_note"
                svc._accounts_meta[aid] = {"userId": "100", "nickname": "Note", "status": "ok"}
                svc._sessions[aid] = {"userId": "100", "deviceId": "dev", "cloudCookies": {"serviceToken": "tok"}}
                svc._e2ee_keys[aid] = {"micloud": [{"appKeyVersion": 100, "appKey": app_key_b64}]}

                summary = svc.get_note_summary(aid)
                self.assertEqual(summary["noteCount"], 2)
                self.assertEqual(summary["privateNoteCount"], 1)
                self.assertEqual(summary["todoCount"], 1)

                # Private notes require confirmation & dot-forbidden validation
                with self.assertRaises(service.MiCloudError) as ctx_conf:
                    svc.save_task(
                        {
                            "name": "云笔记",
                            "accountId": aid,
                            "taskType": "note",
                            "targetDir": "/nas/pool0/u100/data/notes",
                            "includePrivateNotes": True,
                            "privateNotesConfirmed": False,
                            "privateFolderName": "私密笔记",
                        }
                    )
                self.assertEqual(ctx_conf.exception.code, "PRIVATE_CONFIRM_REQUIRED")
                with self.assertRaises(SecurityBoundaryError) as ctx_dot:
                    svc.save_task(
                        {
                            "name": "云笔记",
                            "accountId": aid,
                            "taskType": "note",
                            "targetDir": "/nas/pool0/u100/data/notes",
                            "includePrivateNotes": True,
                            "privateNotesConfirmed": True,
                            "privateFolderName": ".hidden",
                        }
                    )
                self.assertEqual(ctx_dot.exception.code, "PRIVATE_FOLDER_DOT_FORBIDDEN")

                tid = svc.save_task(
                    {
                        "name": "云笔记完整备份",
                        "accountId": aid,
                        "taskType": "note",
                        "targetDir": "/nas/pool0/u100/data/notes",
                        "includeTodo": True,
                        "noteArchiveHistory": True,
                        "includePrivateNotes": True,
                        "privateNotesConfirmed": True,
                        "privateParentPath": "/nas/pool0/u100/data/notes_priv_parent",
                        "privateFolderName": "私密笔记",
                        "privateHideDot": True,
                        "schedule": "manual",
                    }
                )["task"]["id"]

                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())

                notes_root = data_dir / "notes"
                priv_root = data_dir / "notes_priv_parent" / ".私密笔记"
                work_mds = list((notes_root / "工作").glob("*.md"))
                self.assertEqual(len(work_mds), 1)
                md_text = work_mds[0].read_text(encoding="utf-8")
                self.assertIn("第一版笔记内容", md_text)
                self.assertIn("- [x] 已完成事项", md_text)
                self.assertIn("- 要点一", md_text)
                self.assertIn("attachments/att1.png", md_text)
                self.assertEqual((notes_root / "工作" / "attachments" / "att1.png").read_bytes(), png_bytes)
                # Raw JSON must NOT contain encryptInfo
                work_json = list((notes_root / "工作").glob("*.json"))[0].read_text(encoding="utf-8")
                self.assertNotIn("encryptInfo", work_json)
                # Mindmap rendered
                mind_md = list((notes_root / "未分类").glob("*.md"))[0].read_text(encoding="utf-8")
                self.assertIn("## 中心主题", mind_md)
                self.assertIn("- 分支A", mind_md)
                # Todos rendered
                todo_md = (notes_root / "todos" / "todos.md").read_text(encoding="utf-8")
                self.assertIn("买牛奶", todo_md)
                # Private note isolated under .私密笔记
                priv_mds = list(priv_root.glob("*.md"))
                self.assertEqual(len(priv_mds), 1)
                self.assertIn("机密私密笔记", priv_mds[0].read_text(encoding="utf-8"))
                self.assertEqual(list(notes_root.rglob("*私密日记*")), [])

                # Edit n1 -> old version archived to _history/
                state["note1_rev"] = 2
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertIn("第二版已修改内容", work_mds[0].read_text(encoding="utf-8"))
                hist_mds = list((notes_root / paths.DRIVE_HISTORY_DIR_NAME).rglob("*.md"))
                self.assertEqual(len(hist_mds), 1)
                self.assertIn("第一版笔记内容", hist_mds[0].read_text(encoding="utf-8"))

                # Unchanged sync must download 0 files and must NOT bloat _history/todos/
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                latest_note_run = svc.list_runs(task_id=tid, limit=1)[0]
                self.assertEqual(latest_note_run["downloadedCount"], 0)
                todos_hist_dir = notes_root / paths.DRIVE_HISTORY_DIR_NAME / "todos"
                self.assertFalse(todos_hist_dir.exists())

                # Verify & repair private note attachment (with missing attachments dir)
                priv_att = priv_root / "attachments" / "att_priv.png"
                self.assertEqual(priv_att.read_bytes(), png_bytes)
                priv_att.unlink()
                (priv_root / "attachments").rmdir()
                svc.enqueue_verify(tid, verify_mode="quick")
                self.assertTrue(svc.run_next_job_sync())
                rep_priv = svc.get_verify_report(tid)["report"]
                self.assertEqual(rep_priv["missingCount"], 1)
                self.assertEqual(rep_priv["items"][0]["itemId"], "note_att:np1:att_priv")
                svc.enqueue_repair(tid, [{"itemId": "note_att:np1:att_priv", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(priv_att.read_bytes(), png_bytes)

                # Remove todo md -> quick verify detects missing -> repair restores
                (notes_root / "todos" / "todos.md").unlink()
                svc.enqueue_verify(tid, verify_mode="quick")
                self.assertTrue(svc.run_next_job_sync())
                rep = svc.get_verify_report(tid)["report"]
                self.assertEqual(rep["missingCount"], 1)
                self.assertEqual(rep["items"][0]["itemId"], "todo:md")
                svc.enqueue_repair(tid, [{"itemId": "todo:md", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertIn("买牛奶", (notes_root / "todos" / "todos.md").read_text(encoding="utf-8"))

                # Reserved folder disambiguation (`_history`, `todos`/`TODOS`), XML <quote> & comparison operators,
                # exact attachment ID precedence, and single corrupt E2EE note isolation
                import notes as _notes_mod
                import structured_io as _sio_mod

                self.assertNotEqual(
                    _sio_mod.sanitize_structured_name("_history", "123456", reserved_names=frozenset({"_history", "todos"})).lower(),
                    "_history",
                )
                self.assertNotEqual(
                    _sio_mod.sanitize_structured_name("TODOS", "123456", reserved_names=frozenset({"_history", "todos"})).lower(),
                    "todos",
                )
                quote_md = _notes_mod.note_xml_to_markdown(
                    {"id": "q1", "content": "<quote>引用文本</quote>"},
                    "未分类",
                )
                self.assertIn("> 引用文本", quote_md)
                bold_md = _notes_mod.note_xml_to_markdown(
                    {"id": "b1", "content": "<b>Bold text</b>"},
                    "未分类",
                )
                self.assertIn("**Bold text**", bold_md)
                cmp_md = _notes_mod.note_xml_to_markdown(
                    {"id": "c1", "content": "<text>if x < 5 then ok\nand y > 3"},
                    "未分类",
                )
                self.assertIn("if x < 5 then ok", cmp_md)
                self.assertIn("and y > 3", cmp_md)
                used_att_keys: set[str] = set()
                replaced = _notes_mod._replace_smiley_attachments(
                    "☺ 12345678",
                    {"1234567890": "attachments/long.png", "12345678": "attachments/exact.png"},
                    used_att_keys,
                )
                self.assertIn("attachments/exact.png", replaced)
                self.assertNotIn("long.png", replaced)

                # Corrupt E2EE note must be recorded individually without aborting sibling notes
                bad_ct_raw = bytearray(e2ee.b64u_decode(n1_ct_v2))
                bad_ct_raw[-1] ^= 0xFF
                orig_get_json = _FakeNoteClient.get_json

                def _corrupt_note_get_json(self_c: Any, path: str, **kw: Any) -> tuple[int, dict[str, Any]]:
                    if path.startswith("/note/note/n1/"):
                        st, payload = orig_get_json(self_c, path, **kw)
                        payload["data"]["entry"]["content"] = e2ee.b64u_encode(bytes(bad_ct_raw))
                        return st, payload
                    return orig_get_json(self_c, path, **kw)

                _FakeNoteClient.get_json = _corrupt_note_get_json  # type: ignore[method-assign]
                try:
                    svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                    self.assertTrue(svc.run_next_job_sync())
                    # Repair batch containing corrupt note + healthy todo must isolate corrupt note
                    (notes_root / "todos" / "todos.md").unlink()
                    svc.enqueue_repair(
                        tid,
                        [
                            {"itemId": "note_md:n1", "action": "overwrite"},
                            {"itemId": "todo:md", "action": "redownload"},
                        ],
                    )
                    self.assertTrue(svc.run_next_job_sync())
                    self.assertEqual(svc.list_runs(task_id=tid, limit=1)[0]["status"], "partial")
                    self.assertTrue((notes_root / "todos" / "todos.md").is_file())
                finally:
                    _FakeNoteClient.get_json = orig_get_json  # type: ignore[method-assign]
                self.assertEqual(svc.list_runs(task_id=tid, limit=1)[0]["status"], "partial")
                self.assertTrue(any(it["itemId"] == "note:n1" for it in svc.list_failed_items(tid)["items"]))
                # note-summary cache works and invalidates on refresh=True / refresh_account
                self.assertTrue(svc.get_note_summary(aid, refresh=False)["cached"])
                self.assertFalse(svc.get_note_summary(aid, refresh=True)["cached"])
                # 409 TASK_RUNNING when changing targetDir while task is active
                with svc._queue_cond:
                    svc._active_job = {"taskId": tid, "accountId": aid, "cancel": threading.Event(), "progress": {}}
                try:
                    with self.assertRaises(service.MiCloudError) as ctx_run:
                        svc.save_task(
                            {
                                "id": tid,
                                "name": "云笔记完整备份",
                                "accountId": aid,
                                "taskType": "note",
                                "targetDir": "/nas/pool0/u100/data/notes_moved",
                                "schedule": "manual",
                            }
                        )
                    self.assertEqual(ctx_run.exception.code, "TASK_RUNNING")
                finally:
                    with svc._queue_cond:
                        svc._active_job = None
            finally:
                svc.close()


if __name__ == "__main__":
    unittest.main()

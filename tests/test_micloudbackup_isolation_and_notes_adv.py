"""Tests for MiCloudBackup cross-type directory isolation, client auth, and advanced Notes."""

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


class MiCloudBackupIsolationAndNotesAdvTest(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        _setup_fast_sqlite_ledgers(self)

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

    def test_real_micloud_client_session_stream_auth_and_redirect_isolation(self) -> None:
        import contacts as _contacts_mod
        import notes as _notes_mod

        class _FakeResp:
            def __init__(self, body: bytes, status: int = 200, headers: dict[str, str] | None = None) -> None:
                self._buf = io.BytesIO(body)
                self.status = status
                self.headers = headers or {}

            def read(self, n: int = -1) -> bytes:
                return self._buf.read(n)

            def close(self) -> None:
                pass

        seen_reqs: list[tuple[str, dict[str, str]]] = []
        state = {"renew_called": 0, "step": "ok"}

        def _fake_stream_open(req: urllib.request.Request, _timeout: float) -> Any:
            hdrs = {k.lower(): v for k, v in req.header_items()}
            seen_reqs.append((req.full_url, hdrs))
            if "/contacts/export" in req.full_url:
                if state["step"] == "401_then_ok" and state["renew_called"] == 0:
                    raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", hdrs=None, fp=None)  # type: ignore[arg-type]
                if state["step"] == "401_fail":
                    raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", hdrs=None, fp=None)  # type: ignore[arg-type]
                if state["step"] == "404":
                    raise urllib.error.HTTPError(req.full_url, 404, "Not Found", hdrs=None, fp=None)  # type: ignore[arg-type]
                return _FakeResp(b"BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Real\r\nEND:VCARD\r\n")
            if "/file/full?" in req.full_url:
                if "fileid=gone" in req.full_url:
                    raise urllib.error.HTTPError(req.full_url, 404, "Not Found", hdrs=None, fp=None)  # type: ignore[arg-type]
                if "fileid=bad_redir" in req.full_url:
                    return _FakeResp(b"", status=302, headers={"Location": "http://127.0.0.1/secret"})
                return _FakeResp(b"", status=302, headers={"Location": "https://cdn.example.com/file.png"})
            if req.full_url == "https://cdn.example.com/file.png":
                return _FakeResp(b"\x89PNG\r\n\x1a\nfallback")
            raise AssertionError(req.full_url)

        def _fake_http(url: str, **_kw: Any) -> tuple[int, dict[str, str], bytes]:
            if "/file/full/v2" in url:
                return 200, {}, json.dumps({"code": 0, "data": {}}).encode("utf-8")
            return 404, {}, b"{}"

        real_client = auth.MiCloudClient(
            {
                "origin": "https://i.mi.com",
                "userId": "100",
                "cloudCookies": {"serviceToken": "tok_secret"},
                "accountCookies": {"passToken": "pt", "userId": "100"},
            },
            http_fn=_fake_http,
            stream_open_fn=_fake_stream_open,
        )
        real_client.silent_renew = lambda **_kw: (state.__setitem__("renew_called", state["renew_called"] + 1) or {"ok": True})  # type: ignore[method-assign]

        self.assertEqual(real_client.origin, "https://i.mi.com")
        state["step"] = "401_then_ok"
        vcf = _contacts_mod.fetch_contacts_vcard(real_client)
        self.assertIn(b"FN:Real", vcf)
        self.assertEqual(state["renew_called"], 1)
        self.assertIn("serviceToken=tok_secret", seen_reqs[0][1].get("cookie", ""))
        self.assertIn("https://i.mi.com/contact/h5", seen_reqs[0][1].get("referer", ""))

        # 401 failure surfaces AUTH_EXPIRED
        real_client.silent_renew = lambda **_kw: {"ok": False, "kind": "auth_expired"}  # type: ignore[method-assign]
        state["step"] = "401_fail"
        with self.assertRaises(auth.MiCloudError) as ctx_401:
            _contacts_mod.fetch_contacts_vcard(real_client)
        self.assertEqual(ctx_401.exception.code, "AUTH_EXPIRED")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            dest = pool / "u100" / "data" / "n"
            dest.mkdir(parents=True)
            sandbox = DataPoolSandbox(pool, "u100", require_ready=True, require_mount=False)

            # 404 avatar -> ItemDeletedOnCloudError
            with self.assertRaises(gallery.ItemDeletedOnCloudError):
                _contacts_mod.download_contact_avatar(
                    real_client, file_id="gone", sandbox=sandbox,
                    dest_logical_dir="/nas/pool0/u100/data/n", stem="a",
                )
            # Legacy note attachment fallback strips Cookie/Referer on cross-origin 302
            seen_reqs.clear()
            raw_att = b"\x89PNG\r\n\x1a\nfallback"
            res = _notes_mod.download_note_attachment(
                real_client,
                file_id="legacy_ok",
                mime_type="image/png",
                digest=hashlib.sha1(raw_att).hexdigest(),
                micloud_keys={},
                sandbox=sandbox,
                dest_dir=dest,
                dest_logical_dir="/nas/pool0/u100/data/n",
                final_filename="legacy.png",
            )
            self.assertEqual(res["status"], "downloaded")
            self.assertIn("serviceToken=tok_secret", seen_reqs[0][1].get("cookie", ""))
            self.assertEqual(seen_reqs[1][0], "https://cdn.example.com/file.png")
            self.assertNotIn("cookie", seen_reqs[1][1])
            self.assertNotIn("referer", seen_reqs[1][1])
            # Cross-origin redirect to private IP is rejected
            with self.assertRaises(auth.MiCloudError) as ctx_ssrf:
                _notes_mod.download_note_attachment(
                    real_client,
                    file_id="bad_redir",
                    mime_type="image/png",
                    digest="",
                    micloud_keys={},
                    sandbox=sandbox,
                    dest_dir=dest,
                    dest_logical_dir="/nas/pool0/u100/data/n",
                    final_filename="bad.png",
                )
            self.assertEqual(ctx_ssrf.exception.code, "NOTE_ATTACHMENT_HTTP")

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


if __name__ == "__main__":
    unittest.main()

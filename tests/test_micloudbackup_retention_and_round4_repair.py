"""Tests for MiCloudBackup run retention, round-4 repair, and gallery recheck recovery."""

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


class MiCloudBackupRetentionAndRound4RepairTest(unittest.TestCase):
    _REAL_DURABILITY_TESTS = frozenset({
        "test_run_history_limit_validation_pruning_and_persistence",
    })

    def setUp(self) -> None:
        super().setUp()
        _setup_fast_sqlite_ledgers(self, real_durability_tests=self._REAL_DURABILITY_TESTS)

    def test_pagination_empty_envelopes_and_malformed_session_redirects(self) -> None:
        import calllog as _calllog_mod
        import contacts as _contacts_mod
        import notes as _notes_mod
        import sms as _sms_mod

        # Reviewer B M1 / L3: real MiCloudClient rejects malformed ports & whitespace Location as MiCloudError
        for bad_loc in ("https://evil.example:99999/boom", "https://i.mi.com:abc/x", "   "):
            def _bad_stream(req: Any, _timeout: float, loc: str = bad_loc) -> Any:
                hdrs = {"Location": loc}
                raise urllib.error.HTTPError(req.full_url, 302, "Found", hdrs, io.BytesIO(b""))  # type: ignore[arg-type]

            mc = auth.MiCloudClient(
                {"origin": "https://i.mi.com", "userId": "1", "cloudCookies": {"serviceToken": "tok"}},
                http_fn=lambda *_a, **_kw: (200, {}, b"{}"),
                allow_xiaomi_url=lambda u: "i.mi.com" in u,
                allow_download_url=lambda u: True,
                stream_open_fn=_bad_stream,
            )
            with self.assertRaises(auth.MiCloudError):
                mc.open_session_stream("/contacts/export")

        # Reviewer A #5: empty envelope {"code":0,"data":{}} fails on all 8 list APIs
        class _EmptyEnvClient:
            def get_json(self, _path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                return 200, {"code": 0, "data": {}}

        for fn in (
            lambda c: _notes_mod.list_notes_and_folders(c),
            lambda c: _notes_mod.list_private_notes(c),
            lambda c: _notes_mod.list_todos(c, {}),
            lambda c: _contacts_mod.fetch_contacts_initdata(c),
            lambda c: _sms_mod.list_sms_threads(c),
            lambda c: _sms_mod.list_thread_messages(c, "th1", {}),
            lambda c: _sms_mod.list_locked_sms(c, {}),
            lambda c: _calllog_mod.list_calllogs(c, {}),
        ):
            with self.assertRaises(auth.MiCloudError) as ctx_p:
                fn(_EmptyEnvClient())
            self.assertIn(ctx_p.exception.code, ("PAGINATION_INCOMPLETE", "CONTACT_INITDATA_FAILED"))

    def test_round4_history_eio_corrupt_archive_derived_repair_and_forget_cycle(self) -> None:
        import sms as _sms_mod

        # Reviewer B M2: anonymous SMS matches across normal thread (with threadId) and /sms/locked (no threadId)
        m_norm = {"id": "", "threadId": "th9", "address": "10086", "body": "anon-dup", "folder": 0, "localTime": 1700000009000}
        m_lock = {"id": "", "address": "10086", "body": "anon-dup", "folder": 0, "localTime": 1700000009000, "locked": True}
        id_norm = _sms_mod._fallback_sms_id(m_norm)
        id_lock = _sms_mod._fallback_sms_id(m_lock)
        # Keep the raw thread-aware identity separate; merge only after finding
        # an unambiguous candidate, not by deleting threadId from every key.
        self.assertNotEqual(id_norm, id_lock)
        merged_anon = _sms_mod.merge_sms_records([], [m_norm, m_lock], {})
        self.assertEqual(len(merged_anon), 1)
        self.assertEqual(merged_anon[0]["threadId"], "th9")
        self.assertTrue(merged_anon[0]["locked"])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            data_dir = pool / "u100" / "data"
            data_dir.mkdir(parents=True)
            sandbox = DataPoolSandbox(pool, "u100", require_ready=True, require_mount=False)
            state = {"msgs": [{"id": "m1", "threadId": "th1", "address": "10086", "body": "first", "folder": 0, "localTime": 1700000001000}]}

            class _SmsClient:
                def send_auto_renewal(self) -> bool:
                    return True

                def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                    if path.startswith("/sms/full/thread?"):
                        query = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
                        es = [] if query.get("syncTag") == ["1"] else [{"operation": "add", "entry": {"threadId": "th1"}}]
                        return 200, {"code": 0, "data": {"watermark": {"syncTag": "1", "syncThreadTag": "1"}, "entries": es}}
                    if "/pagination?" in path:
                        return 200, {"code": 0, "data": {"nodata": True, "syncTag": "p1", "entries": list(state["msgs"])}}
                    if path.startswith("/sms/locked?"):
                        return 200, {"code": 0, "data": {"watermark": {"syncTag": "", "syncSmsTag": ""}, "entries": []}}
                    return 404, {"code": 404}

            svc = service.MiCloudBackupService(root / "state", sandbox, client_factory=lambda *_a: _SmsClient(), start_scheduler=False, start_realtime=False, retry_backoff_sec=0.0)  # type: ignore[arg-type,return-value]
            try:
                aid = "acct_sr4"
                svc._accounts_meta[aid] = {"userId": "100", "nickname": "sr4", "status": "ok"}
                svc._sessions[aid] = {"userId": "100", "deviceId": "d", "cloudCookies": {"serviceToken": "s"}}
                t_sms = svc.save_task({"name": "sms4", "accountId": aid, "taskType": "sms", "targetDir": "/nas/pool0/u100/data/sms4", "smsLookupContacts": False, "schedule": "manual"})["task"]["id"]
                svc.enqueue_task(t_sms, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())

                sms_json = data_dir / "sms4" / "sms_archive.json"
                sms_csv = data_dir / "sms4" / "sms_archive.csv"

                # Reviewer A #9: existing file EIO must NOT silently skip history archiving
                t_note_path = data_dir / "eio_test.json"
                t_note_path.write_bytes(b'{"v":1}')
                orig_open = os.open

                def _eio_open(path_arg: Any, *args: Any, **kwargs: Any) -> int:
                    if Path(path_arg) == t_note_path:
                        raise OSError(5, "Input/output error")
                    return orig_open(path_arg, *args, **kwargs)

                with unittest.mock.patch.object(os, "open", side_effect=_eio_open):
                    with self.assertRaises(service.MiCloudError) as ctx_eio:
                        svc._inspect_existing_structured_file(t_note_path)
                    self.assertEqual(ctx_eio.exception.code, "STRUCTURED_EXISTING_UNREADABLE")

                # Reviewer A #10: non-object element and bad count rejected
                good_json = sms_json.read_bytes()
                bad_elem = json.loads(good_json.decode("utf-8"))
                bad_elem["messages"].append(None)
                bad_elem["count"] = len(bad_elem["messages"])
                sms_json.write_bytes(json.dumps(bad_elem).encode("utf-8"))
                svc.enqueue_task(t_sms, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.list_runs(task_id=t_sms, limit=1)[0]["status"], "failed")

                bad_cnt = json.loads(good_json.decode("utf-8"))
                bad_cnt["count"] = 99
                sms_json.write_bytes(json.dumps(bad_cnt).encode("utf-8"))
                svc.enqueue_task(t_sms, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.list_runs(task_id=t_sms, limit=1)[0]["status"], "failed")
                sms_json.write_bytes(good_json)

                # Reviewer A #11: derived-only repair of sms:csv does NOT export unpersisted cloud message m2
                sms_csv.unlink()
                state["msgs"].append({"id": "m2", "threadId": "th1", "address": "10086", "body": "unpersisted-m2", "folder": 0, "localTime": 1700000002000})
                svc.enqueue_repair(t_sms, [{"itemId": "sms:csv", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertNotIn("unpersisted-m2", sms_csv.read_text(encoding="utf-8-sig"))
                self.assertIn("first", sms_csv.read_text(encoding="utf-8-sig"))

                # Reviewer A #11: batch [sms:json overwrite ENOSPC fail, sms:csv overwrite] must NOT leak m2 into CSV
                import structured_io as _sio_mod
                with unittest.mock.patch.object(_sio_mod, "_publish_verified_file", side_effect=OSError(28, "No space left on device")):
                    svc.enqueue_repair(
                        t_sms,
                        [
                            {"itemId": "sms:json", "action": "overwrite"},
                            {"itemId": "sms:csv", "action": "overwrite"},
                        ],
                    )
                    self.assertTrue(svc.run_next_job_sync())
                self.assertNotIn("unpersisted-m2", sms_csv.read_text(encoding="utf-8-sig"))
                self.assertNotIn("unpersisted-m2", sms_json.read_text(encoding="utf-8"))

                # Reviewer A #12: missing master -> verify -> forget -> verify still reports missing -> repair restores
                sms_json.unlink()
                svc.enqueue_verify(t_sms, verify_mode="quick")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.get_verify_report(t_sms)["report"]["missingCount"], 1)
                svc.enqueue_repair(t_sms, [{"itemId": "sms:json", "action": "forget"}])
                self.assertTrue(svc.run_next_job_sync())
                svc.enqueue_verify(t_sms, verify_mode="quick")
                self.assertTrue(svc.run_next_job_sync())
                rep_after_forget = svc.get_verify_report(t_sms)["report"]
                self.assertEqual(rep_after_forget["missingCount"], 1)
                self.assertEqual(rep_after_forget["items"][0]["itemId"], "sms:json")
                svc.enqueue_repair(t_sms, [{"itemId": "sms:json", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertTrue(sms_json.is_file())
                self.assertIn("unpersisted-m2", sms_json.read_text(encoding="utf-8"))

                # Reviewer A #12: empty ledger + CSV-only legacy directory triggers missing -> verify -> repair
                csv_only_dir = data_dir / "sms_csv_only"
                csv_only_dir.mkdir()
                (csv_only_dir / "sms_archive.csv").write_text("时间,方向,号码,联系人,是否收藏,会话ID,内容\r\n", encoding="utf-8-sig")
                t_csv_only = "task_sms_csv_only"
                with svc._lock:
                    svc._tasks[t_csv_only] = {
                        "id": t_csv_only,
                        "name": "sms_csv_only",
                        "accountId": aid,
                        "taskType": "sms",
                        "targetDir": "/nas/pool0/u100/data/sms_csv_only",
                        "targetDirPendingEmptyCheck": False,
                        "smsLookupContacts": False,
                        "schedule": "manual",
                        "enabled": True,
                    }
                    svc._save_config_locked()
                svc.enqueue_task(t_csv_only, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                run_csv_only = svc.list_runs(task_id=t_csv_only, limit=1)[0]
                self.assertEqual(run_csv_only["status"], "failed")
                self.assertIn("sms_archive.json", run_csv_only["message"])
                svc.enqueue_verify(t_csv_only, verify_mode="quick")
                self.assertTrue(svc.run_next_job_sync())
                rep_csv_only = svc.get_verify_report(t_csv_only)["report"]
                self.assertEqual(rep_csv_only["missingCount"], 1)
                self.assertEqual(rep_csv_only["items"][0]["itemId"], "sms:json")
                svc.enqueue_repair(t_csv_only, [{"itemId": "sms:json", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertTrue((csv_only_dir / "sms_archive.json").is_file())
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

    def test_run_retention_preserves_running_and_same_second_display_order(self) -> None:
        with _isolated_micloud_fixture(lambda *_: self.fail("offline")) as (svc, _, _, aid):
            other = "zz_fixture"
            svc._accounts_meta[other] = {"userId": "101", "status": "ok"}
            a, b = svc._get_ledger(aid), svc._get_ledger(other)
            with mock.patch.object(time, "time", return_value=1700000000):
                a.record_run_start(run_id="old_running", task_id="t1", account_id=aid, task_name="T1", trigger_type="manual")
            def complete(book, account, run, retain=100):
                book.record_run_start(run_id=run, task_id="t1", account_id=account, task_name="T1", trigger_type="manual")
                book.record_run_finish(run_id=run, status="succeeded", downloaded_count=1, skipped_count=0,
                                       failed_count=0, bytes_transferred=1, message="ok", retain_limit=retain)
            with mock.patch.object(time, "time", return_value=1700000001):
                complete(a, aid, "a_first", retain=1)
                self.assertEqual({r["runId"]: r["status"] for r in a.list_runs()}["old_running"], "running")
                complete(a, aid, "a_last")
                complete(b, other, "b_first")
                complete(b, other, "b_last")
            self.assertEqual(a.delete_runs_by_ids(["old_running"]), 0)
            self.assertEqual([r["runId"] for r in svc.list_runs(limit=5)],
                             ["b_last", "b_first", "a_last", "a_first", "old_running"])
            keep = [r["runId"] for r in svc.list_runs(limit=2)]
            self.assertEqual(svc._prune_runs_to_limit(2), 2)
            self.assertEqual([r["runId"] for r in svc.list_runs(limit=5)], [*keep, "old_running"])

    def test_run_history_limit_validation_pruning_and_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            (pool / "u100" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool, "u100", require_ready=True, require_mount=False)
            svc = service.MiCloudBackupService(root / "state", sandbox, start_scheduler=False, start_realtime=False, retry_backoff_sec=0.0)
            try:
                self.assertEqual(svc.get_state()["runHistoryLimit"], 30)
                for bad in (0, 20, 40, 200, "30", True, None):
                    with self.assertRaises(auth.MiCloudError) as ctx:
                        svc.set_run_history_limit(bad)
                    self.assertEqual(ctx.exception.code, "INVALID_RUN_HISTORY_LIMIT")
                    self.assertEqual(ctx.exception.status, 400)

                svc._accounts_meta["acct_a1"] = {"userId": "101", "nickname": "A1", "status": "ok"}
                svc._accounts_meta["acct_a2"] = {"userId": "102", "nickname": "A2", "status": "ok"}
                svc._save_config_locked()
                l1 = svc._get_ledger("acct_a1")
                l2 = svc._get_ledger("acct_a2")
                self.assertEqual(int(l1._conn.execute("PRAGMA synchronous;").fetchone()[0]), 1)
                self.assertEqual(int(l2._conn.execute("PRAGMA synchronous;").fetchone()[0]), 1)
                base_ts = 1700000000
                for idx in range(60):
                    aid = "acct_a1" if idx % 2 == 0 else "acct_a2"
                    lgr = l1 if aid == "acct_a1" else l2
                    run_id = f"r_{idx:03d}"
                    lgr.record_run_start(run_id=run_id, task_id="t1", account_id=aid, task_name="T1", trigger_type="manual")
                    lgr._conn.execute("UPDATE sync_runs SET started_at = ? WHERE run_id = ?", (base_ts + idx, run_id))
                    lgr._conn.commit()
                    lgr.record_run_finish(
                        run_id=run_id,
                        status="succeeded",
                        downloaded_count=1,
                        skipped_count=0,
                        failed_count=0,
                        bytes_transferred=10,
                        message="ok",
                        retain_limit=100,
                    )

                res50 = svc.set_run_history_limit(50)
                self.assertEqual(res50["runHistoryLimit"], 50)
                self.assertEqual(res50["deletedCount"], 10)
                self.assertEqual(len(res50["recentRuns"]), 50)

                res100 = svc.set_run_history_limit(100)
                self.assertEqual(res100["runHistoryLimit"], 100)
                self.assertEqual(res100["deletedCount"], 0)
                self.assertEqual(len(res100["recentRuns"]), 50)

                res30 = svc.set_run_history_limit(30)
                self.assertEqual(res30["runHistoryLimit"], 30)
                self.assertEqual(res30["deletedCount"], 20)
                self.assertEqual(len(res30["recentRuns"]), 30)
                self.assertEqual(res30["recentRuns"][0]["runId"], "r_059")
                self.assertEqual(res30["recentRuns"][-1]["runId"], "r_030")

                # Finishing one more run while limit=30 keeps total capped at 30 across accounts
                l1.record_run_start(run_id="r_060", task_id="t1", account_id="a1", task_name="T1", trigger_type="manual")
                l1._conn.execute("UPDATE sync_runs SET started_at = ? WHERE run_id = ?", (base_ts + 60, "r_060"))
                l1._conn.commit()
                l1.record_run_finish(
                    run_id="r_060",
                    status="succeeded",
                    downloaded_count=1,
                    skipped_count=0,
                    failed_count=0,
                    bytes_transferred=10,
                    message="ok",
                    retain_limit=svc.get_run_history_limit(),
                )
                svc._prune_runs_to_limit(svc.get_run_history_limit())
                self.assertEqual(len(svc.list_runs()), 30)
                self.assertEqual(svc.list_runs()[0]["runId"], "r_060")
            finally:
                svc.close()

            # Persistence across service reload
            svc2 = service.MiCloudBackupService(root / "state", sandbox, start_scheduler=False, start_realtime=False, retry_backoff_sec=0.0)
            try:
                self.assertEqual(int(svc2._get_ledger("acct_a1")._conn.execute("PRAGMA synchronous;").fetchone()[0]), 1)
                self.assertEqual(svc2.get_state()["runHistoryLimit"], 30)
                self.assertEqual(len(svc2.get_state()["recentRuns"]), 30)

                tasks_resp = mcb_app._dispatch_get(svc2, "/api/tasks", {})
                self.assertIn("tasks", tasks_resp)
                self.assertIn("queue", tasks_resp)
                self.assertIn("defaultDataRoot", tasks_resp)
                self.assertNotIn("accounts", tasks_resp)
                self.assertNotIn("recentRuns", tasks_resp)

                accounts_resp = mcb_app._dispatch_get(svc2, "/api/accounts", {})
                self.assertIn("accounts", accounts_resp)
                self.assertNotIn("tasks", accounts_resp)
                self.assertNotIn("recentRuns", accounts_resp)

                runs_resp = mcb_app._dispatch_get(svc2, "/api/runs", {})
                self.assertEqual(runs_resp["runHistoryLimit"], 30)
                self.assertEqual(len(runs_resp["runs"]), 30)
            finally:
                svc2.close()

    def test_gallery_recheck_album_and_private_recovers_pruned_failures_incrementally(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            app_key_b64 = e2ee.b64u_encode(os.urandom(32))

            def _make_entry(iid: str, group_id: str, fname: str) -> dict[str, Any]:
                payload = f"payload-{iid}".encode("utf-8")
                sha = hashlib.sha1(payload).hexdigest()
                return {
                    "item": {
                        "id": iid,
                        "groupId": group_id,
                        "type": "image",
                        "mimeType": "image/jpeg",
                        "fileName": fname,
                        "size": len(payload),
                        "sha1": sha,
                        "dateTaken": 1700000000000,
                    },
                    "wire_blocks": [payload],
                    "storage": {"kss": {"blocks": [{"sha1": sha, "urls": [f"mock://{iid}/0"], "size": len(payload)}]}},
                }

            media_store = {
                "p1_ok": _make_entry("p1_ok", "1", "cam.jpg"),
                "p2_ok": _make_entry("p2_ok", "2", "shot_ok.jpg"),
                "p2_fail": _make_entry("p2_fail", "2", "shot_fail.jpg"),
                "priv_fail": _make_entry("priv_fail", "1000", "vault_fail.jpg"),
            }
            album_tags = {"1": "5", "2": "7", "1000": "9"}
            gallery_requests: list[tuple[str, str]] = []
            client_holder: dict[str, _FakeMiCloudClient] = {}

            class _IncrementalGalleryClient(_FakeMiCloudClient):
                def get_json(self, path_and_query: str, *, timeout: float = 30.0, retry_auth: bool = True) -> tuple[int, dict[str, Any]]:
                    parsed = urllib.parse.urlsplit(path_and_query)
                    q = urllib.parse.parse_qs(parsed.query)
                    if parsed.path == "/gallery/user/album/list":
                        if q.get("isShared", ["false"])[0] == "true":
                            return 200, {"code": 0, "data": {"albums": [], "isLastPage": True}}
                        return 200, {
                            "code": 0,
                            "data": {
                                "albums": [
                                    {"albumId": "1", "name": "相机", "mediaCount": 1},
                                    {"albumId": "2", "name": "截图", "mediaCount": 2},
                                    {"albumId": "1000", "name": "私密相册", "mediaCount": 1},
                                ],
                                "isLastPage": True,
                            },
                        }
                    if parsed.path == "/gallery/allitems":
                        alb_id = q.get("groupId", ["1"])[0]
                        sync_tag = q.get("tag", ["0"])[0]
                        gallery_requests.append((alb_id, sync_tag))
                        next_tag = album_tags.get(alb_id, "1")
                        if sync_tag != "0":
                            # Incremental-only cloud stub: no new events after cursor advances.
                            return 200, {"code": 0, "data": {"content": [], "syncTag": next_tag, "lastPage": True}}
                        items = [
                            v["item"]
                            for v in self._media_store.values()
                            if str(v["item"].get("groupId") or "") == alb_id
                        ]
                        return 200, {"code": 0, "data": {"content": items, "syncTag": next_tag, "lastPage": True}}
                    return super().get_json(path_and_query, timeout=timeout, retry_auth=retry_auth)

            def _factory(s: dict[str, Any], cb: Any):
                c = _IncrementalGalleryClient(s, cb, app_key_b64, media_store)
                c.fail_always.update({"p2_fail", "priv_fail"})
                client_holder["c"] = c
                return c

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=_factory,
                start_scheduler=False,
                start_realtime=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = svc.import_credentials({"userId": "123456789", "passToken": "pt"})["account"]["accountId"]
                tid = svc.save_task({
                    "name": "g_recheck",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/MiGallery",
                    "selectedAlbumIds": ["1", "2"],
                    "includePrivateAlbum": True,
                    "privateParentPath": "/nas/pool0/u10001/data/PrivRoot",
                    "privateFolderName": "vault",
                    "privateHideDot": False,
                    "privateAlbumConfirmed": True,
                    "mediaFilter": "all",
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })["task"]["id"]

                # Step 1: Initial sync succeeds for p1_ok & p2_ok, fails for p2_fail & priv_fail,
                # while cursors advance to 5 / 7 / 9.
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())

                book = svc._get_ledger(aid)
                self.assertEqual(book.get_cursor(tid, "1"), "5")
                self.assertEqual(book.get_cursor(tid, "2"), "7")
                self.assertEqual(book.get_cursor(tid, "1000"), "9")
                self.assertEqual(
                    {r["itemId"] for r in svc.list_failed_items(tid)["items"]},
                    {"p2_fail", "priv_fail"},
                )
                p1_path = pool_mount / "u10001" / "data" / "MiGallery" / "相机" / "cam.jpg"
                p2_ok_path = pool_mount / "u10001" / "data" / "MiGallery" / "屏幕截图" / "shot_ok.jpg"
                p2_fail_path = pool_mount / "u10001" / "data" / "MiGallery" / "屏幕截图" / "shot_fail.jpg"
                priv_fail_path = pool_mount / "u10001" / "data" / "PrivRoot" / "vault" / "vault_fail.jpg"
                self.assertTrue(p1_path.is_file())
                self.assertTrue(p2_ok_path.is_file())
                self.assertFalse(p2_fail_path.exists())
                self.assertFalse(priv_fail_path.exists())

                # Step 2: Uncheck album "2" and disable private album.
                # Failures are pruned and only excluded albums' cursors are invalidated; album "1" stays at 5.
                svc.save_task({
                    "id": tid,
                    "name": "g_recheck",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/MiGallery",
                    "selectedAlbumIds": ["1"],
                    "includePrivateAlbum": False,
                    "mediaFilter": "all",
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })
                self.assertEqual(svc.list_failed_items(tid)["items"], [])
                self.assertEqual(book.get_cursor(tid, "1"), "5")
                self.assertEqual(book.get_cursor(tid, "2"), "0")
                self.assertEqual(book.get_cursor(tid, "1000"), "0")
                self.assertTrue(p2_ok_path.is_file(), "synced files must remain untouched")

                # Step 3: Restore download condition, re-check album "2" and private album, and run normal sync.
                c = client_holder["c"]
                c.fail_always.clear()
                c.storage_calls.clear()
                gallery_requests.clear()

                svc.save_task({
                    "id": tid,
                    "name": "g_recheck",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/MiGallery",
                    "selectedAlbumIds": ["1", "2"],
                    "includePrivateAlbum": True,
                    "privateParentPath": "/nas/pool0/u10001/data/PrivRoot",
                    "privateFolderName": "vault",
                    "privateHideDot": False,
                    "privateAlbumConfirmed": True,
                    "mediaFilter": "all",
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())

                # Unchanged album "1" stays incremental (tag=5), re-enabled "2" and "1000" enumerate from tag=0.
                self.assertIn(("1", "5"), gallery_requests)
                self.assertIn(("2", "0"), gallery_requests)
                self.assertIn(("1000", "0"), gallery_requests)
                self.assertNotIn(("1", "0"), gallery_requests)
                # Previously failed items are recovered without re-downloading already-synced items.
                self.assertEqual(set(c.storage_calls), {"p2_fail", "priv_fail"})
                self.assertTrue(p2_fail_path.is_file())
                self.assertEqual(p2_fail_path.read_bytes(), b"payload-p2_fail")
                self.assertTrue(priv_fail_path.is_file())
                self.assertEqual(priv_fail_path.read_bytes(), b"payload-priv_fail")
                self.assertEqual(svc.list_failed_items(tid)["items"], [])
                run = svc.list_runs(task_id=tid, limit=1)[0]
                self.assertEqual(run["status"], "succeeded")
                self.assertEqual(run["downloadedCount"], 2)
                self.assertEqual(run["skippedCount"], 1)
                self.assertEqual(run["failedCount"], 0)

                # Step 4: Even when an unchecked album had no pruned failure (cursor stayed at "7"),
                # re-checking it resets only that newly added album's cursor while preserving album "1".
                svc.save_task({
                    "id": tid,
                    "name": "g_recheck",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/MiGallery",
                    "selectedAlbumIds": ["1"],
                    "includePrivateAlbum": False,
                    "mediaFilter": "all",
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })
                self.assertEqual(book.get_cursor(tid, "1"), "5")
                self.assertEqual(book.get_cursor(tid, "2"), "7")

                re_added = svc.save_task({
                    "id": tid,
                    "name": "g_recheck",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/MiGallery",
                    "selectedAlbumIds": ["1", "2"],
                    "includePrivateAlbum": False,
                    "mediaFilter": "all",
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })
                self.assertTrue(re_added["cursorReset"])
                self.assertEqual(book.get_cursor(tid, "1"), "5")
                self.assertEqual(book.get_cursor(tid, "2"), "0")
            finally:
                svc.close()


if __name__ == "__main__":
    unittest.main()

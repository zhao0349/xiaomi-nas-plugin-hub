"""Directory exclusivity, history EIO/corrupt archive repair, and run history retention/limits."""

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




class MiCloudBackupRound4Test(MiCloudTestCase):

    _REAL_DURABILITY_TESTS = frozenset({"test_run_history_limit_validation_pruning_and_persistence"})


    def test_round4_dir_exclusivity_empty_guard_running_snapshot_and_hist_private(self) -> None:
        class _DummyClient:
            def __init__(self, on_renew: Callable[[], None] | None = None, *, notes_mode: int = 1) -> None:
                self._on_renew = on_renew
                self.notes_mode = notes_mode

            def send_auto_renewal(self) -> bool:
                if self._on_renew is not None:
                    self._on_renew()
                return True

            def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                if "/gallery/user/album/list" in path:
                    return 200, {"code": 0, "data": {"albums": [{"albumId": "1", "name": "相机", "mediaCount": 0}], "isLastPage": True}}
                if "/gallery/allitems" in path:
                    return 200, {"code": 0, "data": {"content": [], "syncTag": "0", "lastPage": True}}
                if "/sfs/ns/recorder/dir/0/list" in path:
                    return 200, {"code": 0, "data": {"list": [], "last_page": True}}
                if "/drive/v2/user/records/sync" in path:
                    return 200, {"code": 0, "data": {"list": [], "hasMore": False, "syncToken": "t1"}}
                if path.startswith("/note/full/page"):
                    entries = [{"id": "n_reg", "folderId": "4", "status": "normal", "subject": "普通"}]
                    return 200, {"code": 0, "data": {"lastPage": True, "syncTag": "t1", "folders": [{"id": "4", "subject": "A", "status": "normal"}], "entries": entries}}
                if path.startswith("/note/full/folder"):
                    entries = [{"id": "n_priv", "folderId": "2", "status": "normal", "subject": "私密"}] if self.notes_mode == 1 else []
                    return 200, {"code": 0, "data": {"lastPage": True, "lastNoteId": "n_priv", "entries": entries}}
                if path.startswith("/note/note/n_reg/"):
                    return 200, {"code": 0, "data": {"entry": {"id": "n_reg", "folderId": "4", "subject": "普通", "content": "reg-body"}}}
                if path.startswith("/note/note/n_priv/"):
                    return 200, {"code": 0, "data": {"entry": {"id": "n_priv", "folderId": "2", "subject": "私密", "content": "priv-body"}}}
                if path.startswith("/todo/v1/user/records"):
                    return 200, {"code": 0, "data": {"hasMore": False, "syncToken": "td1", "records": []}}
                if path.startswith("/contacts/initdata"):
                    return 200, {"code": 0, "data": {"lastPage": True, "content": {}}}
                if path.startswith("/sms/full/thread"):
                    return 200, {"code": 0, "data": {"watermark": {"syncTag": "0", "syncThreadTag": "0"}, "entries": []}}
                if path.startswith("/sms/locked"):
                    return 200, {"code": 0, "data": {"watermark": {"syncTag": "", "syncSmsTag": ""}, "entries": []}}
                if path.startswith("/phonecall/full"):
                    return 200, {"code": 0, "data": {"lastPage": True, "syncTag": "c1", "entries": []}}
                return 404, {"code": 404}

            def open_session_stream(self, path_and_query: str, **_kw: Any) -> Any:
                if "/contacts/export" in path_and_query:
                    return io.BytesIO(b"")
                raise auth.MiCloudError("HTTP_NOT_FOUND", "not found", 404)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            data_dir = pool / "u100" / "data"
            data_dir.mkdir(parents=True)
            sandbox = DataPoolSandbox(pool, "u100", require_ready=True, require_mount=False)

            entered = threading.Event()
            release = threading.Event()
            state = {"pause": False, "notes_mode": 1}

            def _on_renew() -> None:
                if state["pause"]:
                    entered.set()
                    release.wait(timeout=3.0)

            def _factory(*_a: Any) -> Any:
                return _DummyClient(_on_renew, notes_mode=state["notes_mode"])

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=_factory,  # type: ignore[arg-type,return-value]
                start_scheduler=False,
                start_realtime=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = "acct_r4"
                aid2 = "acct_r4_b"
                for a in (aid, aid2):
                    svc._accounts_meta[a] = {"userId": "100", "nickname": a, "status": "ok"}
                    svc._sessions[a] = {"userId": "100", "deviceId": "d", "cloudCookies": {"serviceToken": "s"}}

                # 1. All 7 task types: accept empty/missing target; reject non-empty target.
                nonempty = data_dir / "nonempty_dir"
                nonempty.mkdir()
                (nonempty / "existing.txt").write_bytes(b"keep")
                type_specs: list[tuple[str, dict[str, Any]]] = [
                    ("gallery", {"selectedAlbumIds": ["1"]}),
                    ("recorder", {"selectedCategories": ["recorder"]}),
                    ("drive", {"driveScope": "all"}),
                    ("note", {"includeTodo": True}),
                    ("contact", {}),
                    ("sms", {}),
                    ("calllog", {}),
                ]
                created_ids: dict[str, str] = {}
                for tt, extra in type_specs:
                    with self.assertRaises(service.MiCloudError) as ctx_ne:
                        svc.save_task({"name": f"ne_{tt}", "accountId": aid, "taskType": tt, "targetDir": f"/nas/pool0/u100/data/nonempty_dir", **extra})
                    self.assertEqual(ctx_ne.exception.code, "TASK_DIR_NOT_EMPTY")
                    created_ids[tt] = svc.save_task({"name": f"ok_{tt}", "accountId": aid, "taskType": tt, "targetDir": f"/nas/pool0/u100/data/d_{tt}", **extra})["task"]["id"]

                # Same-type, cross-account, and nested overlap all return 409 TASK_DIR_CONFLICT
                for bad_acct, bad_dir in ((aid, "/nas/pool0/u100/data/d_gallery"), (aid2, "/nas/pool0/u100/data/d_gallery"), (aid, "/nas/pool0/u100/data/d_gallery/sub")):
                    with self.assertRaises(service.MiCloudError) as ctx_cf:
                        svc.save_task({"name": "cf", "accountId": bad_acct, "taskType": "gallery", "targetDir": bad_dir, "selectedAlbumIds": ["1"]})
                    self.assertEqual(ctx_cf.exception.code, "TASK_DIR_CONFLICT")

                # Migrating an existing task to a non-empty directory rejects without clearing ledger
                t_gal = created_ids["gallery"]
                lgr = svc._get_ledger(aid)
                lgr.record_synced_item(task_id=t_gal, item_id="keep1", album_id="1", is_shared=False, file_name="k.jpg", rel_path="相机/k.jpg", size_bytes=3, sha1=hashlib.sha1(b"abc").hexdigest(), media_type="image", date_taken_ms=0)
                with self.assertRaises(service.MiCloudError) as ctx_mig:
                    svc.save_task({"id": t_gal, "name": "ok_gallery", "accountId": aid, "taskType": "gallery", "targetDir": "/nas/pool0/u100/data/nonempty_dir", "selectedAlbumIds": ["1"]})
                self.assertEqual(ctx_mig.exception.code, "TASK_DIR_NOT_EMPTY")
                self.assertIsNotNone(lgr.get_synced_item(t_gal, "keep1"))

                # External file dropped after save before first write blocks initial sync
                t_drv = created_ids["drive"]
                (data_dir / "d_drive").mkdir()
                (data_dir / "d_drive" / "stranger.txt").write_bytes(b"stranger")
                svc.enqueue_task(t_drv, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.list_runs(task_id=t_drv, limit=1)[0]["status"], "failed")
                self.assertIn("非空", svc.list_runs(task_id=t_drv, limit=1)[0]["message"])

                # 2. Reviewer A #2: running Gallery and Recorder block targetDir/private edits & seizing active roots
                for run_tid, run_type, extra in (
                    (t_gal, "gallery", {"selectedAlbumIds": ["1"], "includePrivateAlbum": True, "privateAlbumConfirmed": True, "privateParentPath": "/nas/pool0/u100/data/d_gal_priv", "privateFolderName": "sec", "privateHideDot": True}),
                    (created_ids["recorder"], "recorder", {"selectedCategories": ["recorder"]}),
                ):
                    state["pause"] = True
                    entered.clear()
                    release.clear()
                    svc.enqueue_task(run_tid, mode="sync", trigger_type="manual")
                    th = threading.Thread(target=svc.run_next_job_sync, daemon=True)
                    th.start()
                    self.assertTrue(entered.wait(timeout=3.0))
                    try:
                        with self.assertRaises(service.MiCloudError) as ctx_run:
                            svc.save_task({"id": run_tid, "name": "mv", "accountId": aid, "taskType": run_type, "targetDir": f"/nas/pool0/u100/data/mv_{run_type}", **extra})
                        self.assertEqual(ctx_run.exception.code, "TASK_RUNNING")
                        with self.assertRaises(service.MiCloudError) as ctx_seize:
                            svc.save_task({"name": "seize", "accountId": aid2, "taskType": "contact", "targetDir": f"/nas/pool0/u100/data/d_{run_type}"})
                        self.assertEqual(ctx_seize.exception.code, "TASK_DIR_CONFLICT")
                    finally:
                        state["pause"] = False
                        release.set()
                        th.join(timeout=3.0)

                # 3. Reviewer A #1: historical private root repair blocked when seized by Drive
                old_priv_root = data_dir / "OutsidePrivate" / ".OldSec"
                old_priv_root.mkdir(parents=True)
                drv_file = old_priv_root / "secret.jpg"
                drv_file.write_bytes(b"drive-31-bytes-untouched-123456")
                lgr.record_synced_item(
                    task_id=t_gal,
                    item_id="p_hist",
                    album_id=gallery.PRIVATE_ALBUM_ID,
                    is_shared=False,
                    file_name="secret.jpg",
                    rel_path="/nas/pool0/u100/data/OutsidePrivate/.OldSec/secret.jpg",
                    size_bytes=10,
                    sha1=hashlib.sha1(b"old-secret").hexdigest(),
                    media_type="image",
                    date_taken_ms=0,
                )
                with svc._lock:
                    svc._tasks[t_drv]["targetDir"] = "/nas/pool0/u100/data/OutsidePrivate/.OldSec"
                svc.enqueue_repair(t_gal, [{"itemId": "p_hist", "action": "overwrite"}])
                self.assertTrue(svc.run_next_job_sync())
                rep_hist = svc.list_runs(task_id=t_gal, limit=1)[0]
                self.assertEqual(rep_hist["failedCount"], 1)
                self.assertEqual(drv_file.read_bytes(), b"drive-31-bytes-untouched-123456")

                # 4. Reviewer A #4: blockedCode/blockedReason exposed + deduplicated auto-trigger alert + auto-clear
                with svc._lock:
                    svc._tasks[t_drv]["targetDir"] = "/nas/pool0/u100/data/d_gallery"
                t_drv_view = [t for t in svc.get_state()["tasks"] if t["id"] == t_drv][0]
                self.assertEqual(t_drv_view["blockedCode"], "TASK_DIR_CONFLICT")
                self.assertIn("重叠", t_drv_view["blockedReason"])
                with self.assertRaises(service.MiCloudError) as ctx_blk:
                    svc.enqueue_task(t_drv, mode="sync", trigger_type="schedule")
                svc._record_auto_trigger_block(t_drv, "schedule", ctx_blk.exception)
                svc._record_auto_trigger_block(t_drv, "schedule", ctx_blk.exception)
                blk_runs = [r for r in svc.list_runs(task_id=t_drv, limit=10) if r["triggerType"] == "schedule"]
                self.assertEqual(len(blk_runs), 1)
                svc.save_task({"id": t_drv, "name": "ok_drive", "accountId": aid, "taskType": "drive", "targetDir": "/nas/pool0/u100/data/d_drive_fixed", "driveScope": "all"})
                self.assertEqual([t for t in svc.get_state()["tasks"] if t["id"] == t_drv][0]["blockedCode"], "")

                # 5. Reviewer A #3: disabling private notes preserves old private root reservation
                t_note = created_ids["note"]
                svc.save_task({
                    "id": t_note,
                    "name": "ok_note",
                    "accountId": aid,
                    "taskType": "note",
                    "targetDir": "/nas/pool0/u100/data/d_note",
                    "includeTodo": False,
                    "includePrivateNotes": True,
                    "privateNotesConfirmed": True,
                    "privateParentPath": "/nas/pool0/u100/data/d_note",
                    "privateFolderName": "A",
                    "privateHideDot": False,
                })
                svc.enqueue_task(t_note, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                priv_row = lgr.get_synced_item(t_note, "note_md:n_priv")
                reg_row = lgr.get_synced_item(t_note, "note_md:n_reg")
                self.assertIsNotNone(priv_row)
                self.assertIsNotNone(reg_row)
                self.assertTrue(str(priv_row["relPath"]).startswith("/nas/pool0/u100/data/d_note/A/"))
                self.assertFalse(str(reg_row["relPath"]).startswith("A/"))
                # Disable private notes and re-sync: regular folder A must STILL stay isolated!
                state["notes_mode"] = 2
                svc._clients.pop(aid, None)
                svc.save_task({
                    "id": t_note,
                    "name": "ok_note",
                    "accountId": aid,
                    "taskType": "note",
                    "targetDir": "/nas/pool0/u100/data/d_note",
                    "includeTodo": False,
                    "includePrivateNotes": False,
                })
                svc.enqueue_task(t_note, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                reg_row2 = lgr.get_synced_item(t_note, "note_md:n_reg")
                self.assertIsNotNone(reg_row2)
                self.assertFalse(str(reg_row2["relPath"]).startswith("A/"))
                self.assertIn("priv-body", (data_dir / "d_note" / "A" / str(priv_row["fileName"])).read_text(encoding="utf-8"))
            finally:
                svc.close()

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

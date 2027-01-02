"""Tests for MiCloudBackup Drive delta sync, incremental reconcile, and legacy migration."""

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


class MiCloudBackupDriveDeltaMigrationTest(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        _setup_fast_sqlite_ledgers(self)

    def test_drive_delta_scoped_incremental_sync_and_conditional_ledger_updates(self) -> None:
        import drive

        a1_bytes = b"branch-a-sub-file"
        a1_sha = hashlib.sha1(a1_bytes).hexdigest()
        b1_bytes = b"branch-b-file"
        b1_sha = hashlib.sha1(b1_bytes).hexdigest()
        root_bytes = b"root-unchanged-file"
        root_sha = hashlib.sha1(root_bytes).hexdigest()
        col_bytes = b"colliding-cloud-file"
        col_sha = hashlib.sha1(col_bytes).hexdigest()
        blobs = {a1_sha: a1_bytes, b1_sha: b1_bytes, root_sha: root_bytes, col_sha: col_bytes}

        def fnode(nid: str, parent: str, name: str, *, status: str = "normal") -> dict[str, Any]:
            return {"id": nid, "parentId": parent, "type": "folder", "name": name,
                    "status": status, "privacyStatus": "NORMAL"}

        def file_node(nid: str, parent: str, name: str, data: bytes, *, status: str = "normal") -> dict[str, Any]:
            return {"id": nid, "parentId": parent, "type": "file", "name": name,
                    "size": len(data), "sha1": hashlib.sha1(data).hexdigest(),
                    "status": status, "privacyStatus": "NORMAL"}

        state: dict[str, Any] = {
            "token": "tok_1",
            "changes": [
                fnode("d_a", "0", "BranchA"),
                fnode("d_sub", "d_a", "Sub"),
                fnode("d_b", "0", "BranchB"),
                file_node("f_a1", "d_sub", "a1.txt", a1_bytes),
                file_node("f_b1", "d_b", "b1.txt", b1_bytes),
                file_node("f_root", "0", "root.txt", root_bytes),
            ],
        }
        id_to_sha = {"f_a1": a1_sha, "f_b1": b1_sha, "f_root": root_sha, "f_col": col_sha}

        class _DeltaClient:
            def send_auto_renewal(self) -> bool:
                return True

            def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                if "/drive/v2/user/records/sync" in path:
                    return 200, {"code": 0, "data": {
                        "hasMore": False,
                        "syncToken": state["token"],
                        "list": list(state["changes"]),
                    }}
                if "/drive/v2/user/files/download" in path:
                    unquoted = urllib.parse.unquote(path)
                    for fid, sha in id_to_sha.items():
                        if f'"{fid}"' in unquoted:
                            return 200, {"code": 0, "data": {"downLoads": [{"kss": {
                                "secure_key": "",
                                "blocks": [{"sha1": sha, "urls": [f"https://example.invalid/{sha}"]}],
                            }}]}}
                return 404, {"code": 404}

            def open_download_stream(self, url: str, **_kw: Any) -> Any:
                return io.BytesIO(blobs[url.rsplit("/", 1)[-1]])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            (pool / "u100" / "data").mkdir(parents=True)
            target = pool / "u100" / "data" / "delta_drv"
            sandbox = DataPoolSandbox(pool, "u100", require_ready=True, require_mount=False)
            svc = service.MiCloudBackupService(
                root / "state", sandbox,
                client_factory=lambda *_a: _DeltaClient(),
                start_scheduler=False, start_realtime=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = "acct_delta"
                svc._accounts_meta[aid] = {"userId": "100", "nickname": "delta", "status": "ok"}
                svc._sessions[aid] = {"userId": "100", "deviceId": "dev", "cloudCookies": {"serviceToken": "tok"}}
                tid = svc.save_task({
                    "name": "delta",
                    "accountId": aid,
                    "taskType": "drive",
                    "targetDir": "/nas/pool0/u100/data/delta_drv",
                    "driveScope": "all",
                    "driveSyncMode": "smart",
                    "schedule": "manual",
                })["task"]["id"]

                # Initial full sync
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual((target / "BranchA" / "Sub" / "a1.txt").read_bytes(), a1_bytes)
                self.assertEqual((target / "BranchB" / "b1.txt").read_bytes(), b1_bytes)
                self.assertEqual((target / "root.txt").read_bytes(), root_bytes)

                book = svc._get_ledger(aid)
                self.assertEqual(book.journal_mode().lower(), "delete")

                # 1. Conditional mark_items_cloud_deleted skips unchanged rows
                changes_before = book._conn.total_changes
                self.assertEqual(book.mark_items_cloud_deleted(tid, ["f_a1", "f_b1", "f_root"], deleted=False), 0)
                self.assertEqual(book._conn.total_changes, changes_before)

                # 2. Zero-change incremental sync fast path: 0 synced_items SELECT/UPDATE, 0 drive_nodes SELECT
                state["changes"] = []
                state["token"] = "tok_1"
                sql_log: list[str] = []
                book._conn.set_trace_callback(sql_log.append)
                try:
                    svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                    self.assertTrue(svc.run_next_job_sync())
                finally:
                    book._conn.set_trace_callback(None)
                self.assertEqual(book.list_runs(task_id=tid, limit=1)[0]["status"], "succeeded")
                self.assertFalse([s for s in sql_log if "UPDATE synced_items" in s], sql_log)
                self.assertFalse([s for s in sql_log if "FROM synced_items" in s], sql_log)
                self.assertFalse([s for s in sql_log if "FROM drive_nodes" in s], sql_log)
                self.assertFalse([s for s in sql_log if "INSERT INTO task_cursors" in s], sql_log)

                # Empty delta with advancing token updates cursor only
                state["token"] = "tok_1b"
                sql_log.clear()
                book._conn.set_trace_callback(sql_log.append)
                try:
                    svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                    self.assertTrue(svc.run_next_job_sync())
                finally:
                    book._conn.set_trace_callback(None)
                self.assertEqual(book.get_cursor(tid, drive.DRIVE_SYNC_CURSOR_KEY), "tok_1b")
                self.assertFalse([s for s in sql_log if "UPDATE synced_items" in s], sql_log)
                self.assertFalse([s for s in sql_log if "FROM synced_items" in s], sql_log)

                # 3. Folder rename updates descendants only (untouched f_b1 / f_root not processed)
                processed_ids: list[str] = []
                orig_process = svc._process_single_drive_file

                def _spy_process(*args: Any, **kwargs: Any) -> None:
                    processed_ids.append(str(kwargs["item"]["id"]))
                    orig_process(*args, **kwargs)

                state["token"] = "tok_2"
                state["changes"] = [fnode("d_a", "0", "BranchA_Renamed")]
                with mock.patch.object(svc, "_process_single_drive_file", side_effect=_spy_process):
                    svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                    self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(processed_ids, ["f_a1"])
                self.assertFalse((target / "BranchA" / "Sub" / "a1.txt").exists())
                self.assertEqual((target / "BranchA_Renamed" / "Sub" / "a1.txt").read_bytes(), a1_bytes)
                self.assertEqual(book.get_synced_item(tid, "f_a1")["relPath"], "BranchA_Renamed/Sub/a1.txt")

                # 4. Folder move updates descendants only
                processed_ids.clear()
                state["token"] = "tok_3"
                state["changes"] = [fnode("d_sub", "d_b", "Sub")]
                with mock.patch.object(svc, "_process_single_drive_file", side_effect=_spy_process):
                    svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                    self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(processed_ids, ["f_a1"])
                self.assertFalse((target / "BranchA_Renamed" / "Sub" / "a1.txt").exists())
                self.assertEqual((target / "BranchB" / "Sub" / "a1.txt").read_bytes(), a1_bytes)

                # 5. Folder delete marks all descendant files cloud_deleted=True without touching root.txt
                state["token"] = "tok_4"
                state["changes"] = [fnode("d_b", "0", "BranchB", status="deleted")]
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertTrue(book.get_synced_item(tid, "f_b1")["cloudDeleted"])
                self.assertTrue(book.get_synced_item(tid, "f_a1")["cloudDeleted"])
                self.assertFalse(book.get_synced_item(tid, "f_root")["cloudDeleted"])

                # 6. Folder restore clears cloud_deleted=False on all descendants
                processed_ids.clear()
                state["token"] = "tok_5"
                state["changes"] = [fnode("d_b", "0", "BranchB", status="normal")]
                with mock.patch.object(svc, "_process_single_drive_file", side_effect=_spy_process):
                    svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                    self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(sorted(processed_ids), ["f_a1", "f_b1"])
                self.assertFalse(book.get_synced_item(tid, "f_b1")["cloudDeleted"])
                self.assertFalse(book.get_synced_item(tid, "f_a1")["cloudDeleted"])

                # 7. Colliding filename fallback reservation queries only its parent_id rows
                (target / "BranchB" / "collide.txt").write_bytes(b"unrelated-local")
                state["token"] = "tok_6"
                state["changes"] = [file_node("f_col", "d_b", "collide.txt", col_bytes)]
                sql_log.clear()
                book._conn.set_trace_callback(sql_log.append)
                try:
                    svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                    self.assertTrue(svc.run_next_job_sync())
                finally:
                    book._conn.set_trace_callback(None)
                col_row = book.get_synced_item(tid, "f_col")
                self.assertIsNotNone(col_row)
                self.assertNotEqual(col_row["relPath"], "BranchB/collide.txt")
                self.assertEqual((target / col_row["relPath"]).read_bytes(), col_bytes)
                self.assertEqual((target / "BranchB" / "collide.txt").read_bytes(), b"unrelated-local")
                seg_selects = [s for s in sql_log if "FROM drive_path_segments" in s and "LIMIT 1" not in s]
                self.assertTrue(seg_selects)
                for q in seg_selects:
                    self.assertIn("parent_id IN", q, q)

                # 8. Unchanged file with preloaded_synced_rows skips get_synced_item, find_known_disk_sha1s, and path normalization
                preloaded = book.get_synced_items_by_ids(tid, ["f_root"])
                stats = {"downloaded": 0, "skipped": 0, "failed": 0, "bytes": 0}
                with mock.patch.object(book, "get_synced_item", side_effect=AssertionError("should not query synced_items")), \
                     mock.patch.object(book, "find_known_disk_sha1s", side_effect=AssertionError("should not query known_disk_sha1s")), \
                     mock.patch.object(sandbox, "normalize_logical_and_host_path", side_effect=AssertionError("should not normalize unchanged path")):
                    svc._process_single_drive_file(
                        task=svc._tasks[tid],
                        client=_DeltaClient(),  # type: ignore[arg-type]
                        ledger=book,
                        micloud_keys={},
                        item=file_node("f_root", "0", "root.txt", root_bytes),
                        rel_segs=("root.txt",),
                        top_folder_id="",
                        cancel_event=threading.Event(),
                        stats=stats,
                        total_items=1,
                        preloaded_synced_rows=preloaded,
                        has_rebuild_choices=False,
                    )
                self.assertEqual(stats["skipped"], 1)
                self.assertEqual(stats["downloaded"], 0)
            finally:
                svc.close()

    def test_drive_incremental_reconcile_edge_cases(self) -> None:
        """Verify cleared failures, sparse folder deletes, legacy shared-path migration, and legacy padded parent_id."""
        blobs: dict[str, bytes] = {}
        id_to_sha: dict[str, str] = {}

        def reg_file(fid: str, pid: str, name: str, data: bytes) -> dict[str, Any]:
            sha = hashlib.sha1(data).hexdigest()
            blobs[sha] = data
            id_to_sha[fid] = sha
            return {
                "id": fid, "parentId": pid, "type": "file", "name": name,
                "status": "normal", "privacyStatus": "NORMAL",
                "size": len(data), "sha1": sha, "modifyTime": 1_700_000_000_000,
            }

        def fnode(fid: str, pid: str, name: str, status: str = "normal") -> dict[str, Any]:
            return {
                "id": fid, "parentId": pid, "type": "folder", "name": name,
                "status": status, "privacyStatus": "NORMAL", "modifyTime": 1_700_000_000_000,
            }

        f_ok = reg_file("f_ok", "0", "ok.txt", b"ok-content")
        f_fail = reg_file("f_fail", "0", "retry_me.txt", b"retry-content")
        f_sub = reg_file("f_sub", "d_sub", "nested.txt", b"nested-content")
        f_up = reg_file("f_up", "0", "Report.txt", b"upper-report")
        f_lo = reg_file("f_lo", "0", "report.txt", b"lower-report")
        f_ws = reg_file("f_ws", "d_ws", "child.txt", b"ws-child")

        state: dict[str, Any] = {
            "token": "tok_1",
            "changes": [
                f_ok,
                f_fail,
                fnode("d_sparse", "0", "SparseDir"),
                fnode("d_sub", "d_sparse", "SubDir"),
                f_sub,
            ],
            "fail_ids": {"f_fail"},
        }

        class _EdgeClient:
            def send_auto_renewal(self) -> bool:
                return True

            def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                if "/drive/v2/user/records/sync" in path:
                    return 200, {"code": 0, "data": {
                        "hasMore": False,
                        "syncToken": state["token"],
                        "list": list(state["changes"]),
                    }}
                if "/drive/v2/user/files/download" in path:
                    unquoted = urllib.parse.unquote(path)
                    for fid in state["fail_ids"]:
                        if f'"{fid}"' in unquoted:
                            return 502, {"code": 502, "description": "temporary"}
                    for fid, sha in id_to_sha.items():
                        if f'"{fid}"' in unquoted:
                            return 200, {"code": 0, "data": {"downLoads": [{"kss": {
                                "secure_key": "",
                                "blocks": [{"sha1": sha, "urls": [f"https://example.invalid/{sha}"]}],
                            }}]}}
                return 404, {"code": 404}

            def open_download_stream(self, url: str, **_kw: Any) -> Any:
                return io.BytesIO(blobs[url.rsplit("/", 1)[-1]])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            (pool / "u100" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool, "u100", require_ready=True, require_mount=False)
            svc = service.MiCloudBackupService(
                root / "state", sandbox,
                client_factory=lambda *_a: _EdgeClient(),
                start_scheduler=False, start_realtime=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = "acct_edge"
                svc._accounts_meta[aid] = {"userId": "100", "nickname": "edge", "status": "ok"}
                svc._sessions[aid] = {"userId": "100", "deviceId": "dev", "cloudCookies": {"serviceToken": "tok"}}

                # --- Case 1: Clearing ordinary failed items reconciles on next empty-delta sync ---
                target1 = pool / "u100" / "data" / "edge_drv_1"
                tid1 = svc.save_task({
                    "name": "edge1", "accountId": aid, "taskType": "drive",
                    "targetDir": "/nas/pool0/u100/data/edge_drv_1",
                    "driveScope": "all", "driveSyncMode": "smart", "schedule": "manual",
                })["task"]["id"]

                svc.enqueue_task(tid1, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                book = svc._get_ledger(aid)
                self.assertEqual(book.count_failed(tid1), 1)
                self.assertIsNone(book.get_synced_item(tid1, "f_fail"))
                self.assertFalse((target1 / "retry_me.txt").exists())

                # User clears failed list; cloud cursor must remain untouched.
                cleared = svc.clear_failed_items(tid1)
                self.assertEqual(cleared["cleared"], 1)
                self.assertEqual(book.count_failed(tid1), 0)
                self.assertEqual(book.get_cursor(tid1, service.DRIVE_SYNC_CURSOR_KEY), "tok_1")

                # Download recovers; cloud has zero changes.
                state["fail_ids"].clear()
                state["changes"] = []
                svc.enqueue_task(tid1, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                run = book.list_runs(task_id=tid1, limit=1)[0]
                self.assertEqual(run["status"], "succeeded")
                self.assertEqual(run["downloadedCount"], 1)
                self.assertEqual((target1 / "retry_me.txt").read_bytes(), b"retry-content")
                self.assertIsNotNone(book.get_synced_item(tid1, "f_fail"))

                # Next empty-delta sync must hit the O(1) fast path again.
                sql_log: list[str] = []
                book._conn.set_trace_callback(sql_log.append)
                try:
                    svc.enqueue_task(tid1, mode="sync", trigger_type="manual")
                    self.assertTrue(svc.run_next_job_sync())
                finally:
                    book._conn.set_trace_callback(None)
                self.assertFalse([s for s in sql_log if "FROM synced_items" in s], sql_log)
                self.assertFalse([s for s in sql_log if "FROM drive_nodes" in s], sql_log)

                # --- Case 2: Sparse folder delete missing `type` marks descendants cloud_deleted ---
                self.assertEqual((target1 / "SparseDir" / "SubDir" / "nested.txt").read_bytes(), b"nested-content")
                self.assertFalse(book.get_synced_item(tid1, "f_sub")["cloudDeleted"])
                state["token"] = "tok_2"
                state["changes"] = [{"id": "d_sparse", "status": "deleted"}]  # sparse record without `type`
                svc.enqueue_task(tid1, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertTrue(book.get_synced_item(tid1, "f_sub")["cloudDeleted"])
                self.assertEqual((target1 / "SparseDir" / "SubDir" / "nested.txt").read_bytes(), b"nested-content")

                # --- Case 3: Legacy ledger with unmigrated shared paths splits both files before early return ---
                target2 = pool / "u100" / "data" / "edge_drv_2"
                tid2 = svc.save_task({
                    "name": "edge2", "accountId": aid, "taskType": "drive",
                    "targetDir": "/nas/pool0/u100/data/edge_drv_2",
                    "driveScope": "all", "driveSyncMode": "smart", "schedule": "manual",
                })["task"]["id"]
                svc._tasks[tid2].pop("targetDirPendingEmptyCheck", None)
                target2.mkdir(parents=True, exist_ok=True)
                (target2 / "Report.txt").write_bytes(b"upper-report")
                book.upsert_drive_nodes(tid2, [f_up, f_lo])
                book.set_cursor(tid2, service.DRIVE_SYNC_CURSOR_KEY, "tok_legacy")
                for fid, fname, raw in (("f_up", "Report.txt", b"upper-report"), ("f_lo", "report.txt", b"lower-report")):
                    sha = hashlib.sha1(raw).hexdigest()
                    book.record_synced_item(
                        task_id=tid2, item_id=fid, album_id="0", is_shared=False,
                        file_name=fname, rel_path="Report.txt", size_bytes=len(raw),
                        sha1=sha, disk_sha1=sha, media_type="file", mime_type="", date_taken_ms=0,
                    )
                self.assertFalse(book.has_drive_path_segments(tid2))

                state["token"] = "tok_legacy"
                state["changes"] = []
                svc.enqueue_task(tid2, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                up_row = book.get_synced_item(tid2, "f_up")
                lo_row = book.get_synced_item(tid2, "f_lo")
                self.assertIsNotNone(up_row)
                self.assertIsNotNone(lo_row)
                self.assertNotEqual(up_row["relPath"].lower(), lo_row["relPath"].lower())
                self.assertEqual((target2 / up_row["relPath"]).read_bytes(), b"upper-report")
                self.assertEqual((target2 / lo_row["relPath"]).read_bytes(), b"lower-report")

                # Subsequent empty-delta sync hits fast path.
                sql_log.clear()
                book._conn.set_trace_callback(sql_log.append)
                try:
                    svc.enqueue_task(tid2, mode="sync", trigger_type="manual")
                    self.assertTrue(svc.run_next_job_sync())
                finally:
                    book._conn.set_trace_callback(None)
                self.assertFalse([s for s in sql_log if "FROM synced_items" in s], sql_log)
                self.assertFalse([s for s in sql_log if "FROM drive_nodes" in s], sql_log)

                # --- Case 4: Legacy padded parent_id normalized once on schema open, then folder rename moves child ---
                target3 = pool / "u100" / "data" / "edge_drv_3"
                tid3 = svc.save_task({
                    "name": "edge3", "accountId": aid, "taskType": "drive",
                    "targetDir": "/nas/pool0/u100/data/edge_drv_3",
                    "driveScope": "all", "driveSyncMode": "smart", "schedule": "manual",
                })["task"]["id"]
                state["token"] = "tok_ws_1"
                state["changes"] = [fnode("d_ws", "0", "OldWS"), f_ws]
                svc.enqueue_task(tid3, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual((target3 / "OldWS" / "child.txt").read_bytes(), b"ws-child")

                # Simulate pre-migration legacy DB with whitespace-padded parent_id and user_version = 0
                with book._lock:
                    book._conn.execute(
                        "UPDATE drive_nodes SET parent_id = ' d_ws ' WHERE task_id = ? AND node_id = 'f_ws'",
                        (tid3,),
                    )
                    book._conn.execute("PRAGMA user_version = 0")
                    book._conn.commit()
                book.close()
                svc._ledgers.pop(aid, None)

                # Reopening ledger performs one-time normalization without per-query TRIM.
                reopened = svc._get_ledger(aid)
                with reopened._lock:
                    row = reopened._conn.execute(
                        "SELECT parent_id FROM drive_nodes WHERE task_id = ? AND node_id = 'f_ws'",
                        (tid3,),
                    ).fetchone()
                    ver = int(reopened._conn.execute("PRAGMA user_version").fetchone()[0])
                self.assertEqual(str(row["parent_id"]), "d_ws")
                self.assertEqual(ver, 2)

                state["token"] = "tok_ws_2"
                state["changes"] = [fnode("d_ws", "0", "NewWS")]
                svc.enqueue_task(tid3, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertFalse((target3 / "OldWS" / "child.txt").exists())
                self.assertEqual((target3 / "NewWS" / "child.txt").read_bytes(), b"ws-child")
                self.assertEqual(reopened.get_synced_item(tid3, "f_ws")["relPath"], "NewWS/child.txt")
            finally:
                svc.close()

    def test_drive_legacy_shared_path_migration_via_repair_retry_and_upgrade(self) -> None:
        """Legacy shared-path migration marks reconcile via repair, retry_failed, and pre-initialized DB upgrade."""
        blobs: dict[str, bytes] = {}
        id_to_sha: dict[str, str] = {}

        def reg_file(fid: str, pid: str, name: str, data: bytes) -> dict[str, Any]:
            sha = hashlib.sha1(data).hexdigest()
            blobs[sha] = data
            id_to_sha[fid] = sha
            return {
                "id": fid, "parentId": pid, "type": "file", "name": name,
                "status": "normal", "privacyStatus": "NORMAL",
                "size": len(data), "sha1": sha, "modifyTime": 1_700_000_000_000,
            }

        def fnode(fid: str, pid: str, name: str) -> dict[str, Any]:
            return {
                "id": fid, "parentId": pid, "type": "folder", "name": name,
                "status": "normal", "privacyStatus": "NORMAL", "modifyTime": 1_700_000_000_000,
            }

        d_docs = fnode("d_docs", "0", "Docs")
        f_note_a = reg_file("f_note_a", "d_docs", "note.txt", b"note-a-bytes")
        f_note_b = reg_file("f_note_b", "d_docs", "Note.txt", b"note-b-bytes")
        f_other = reg_file("f_other", "0", "other.txt", b"other-bytes")
        f_fail = reg_file("f_fail", "0", "failed.txt", b"failed-bytes")

        class _MigrationClient:
            def send_auto_renewal(self) -> bool:
                return True

            def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                if "/drive/v2/user/records/sync" in path:
                    return 200, {"code": 0, "data": {
                        "hasMore": False,
                        "syncToken": "tok_legacy",
                        "list": [],
                    }}
                if "/drive/v2/user/files/download" in path:
                    unquoted = urllib.parse.unquote(path)
                    for fid, sha in id_to_sha.items():
                        if f'"{fid}"' in unquoted:
                            return 200, {"code": 0, "data": {"downLoads": [{"kss": {
                                "secure_key": "",
                                "blocks": [{"sha1": sha, "urls": [f"https://example.invalid/{sha}"]}],
                            }}]}}
                return 404, {"code": 404}

            def open_download_stream(self, url: str, **_kw: Any) -> Any:
                return io.BytesIO(blobs[url.rsplit("/", 1)[-1]])

        def seed_legacy_shared_task(
            svc: service.MiCloudBackupService,
            pool: Path,
            aid: str,
            name: str,
            extra_nodes: list[dict[str, Any]],
        ) -> tuple[str, Path]:
            target = pool / "u100" / "data" / name
            tid = svc.save_task({
                "name": name, "accountId": aid, "taskType": "drive",
                "targetDir": f"/nas/pool0/u100/data/{name}",
                "driveScope": "all", "driveSyncMode": "smart", "schedule": "manual",
            })["task"]["id"]
            svc._tasks[tid].pop("targetDirPendingEmptyCheck", None)
            (target / "Docs").mkdir(parents=True, exist_ok=True)
            (target / "Docs" / "note.txt").write_bytes(b"note-a-bytes")
            book = svc._get_ledger(aid)
            book.upsert_drive_nodes(tid, [d_docs, f_note_a, f_note_b, *extra_nodes])
            book.set_cursor(tid, service.DRIVE_SYNC_CURSOR_KEY, "tok_legacy")
            for fid, fname, raw in (
                ("f_note_a", "note.txt", b"note-a-bytes"),
                ("f_note_b", "Note.txt", b"note-b-bytes"),
            ):
                sha = hashlib.sha1(raw).hexdigest()
                book.record_synced_item(
                    task_id=tid, item_id=fid, album_id="d_docs", is_shared=False,
                    file_name=fname, rel_path="Docs/note.txt", size_bytes=len(raw),
                    sha1=sha, disk_sha1=sha, media_type="file", mime_type="", date_taken_ms=0,
                )
            return tid, target

        def assert_split_and_fast_path(
            svc: service.MiCloudBackupService,
            book: service.AccountLedger,
            tid: str,
            target: Path,
        ) -> None:
            # First empty-delta normal sync splits the shared Docs/note.txt records.
            svc.enqueue_task(tid, mode="sync", trigger_type="manual")
            self.assertTrue(svc.run_next_job_sync())
            row_a = book.get_synced_item(tid, "f_note_a")
            row_b = book.get_synced_item(tid, "f_note_b")
            self.assertIsNotNone(row_a)
            self.assertIsNotNone(row_b)
            self.assertNotEqual(row_a["relPath"].lower(), row_b["relPath"].lower())
            self.assertEqual((target / row_a["relPath"]).read_bytes(), b"note-a-bytes")
            self.assertEqual((target / row_b["relPath"]).read_bytes(), b"note-b-bytes")
            self.assertEqual(book.get_drive_local_reconcile_token(tid), "")

            # Subsequent empty-delta normal sync must hit the O(1) fast path.
            sql_log: list[str] = []
            book._conn.set_trace_callback(sql_log.append)
            try:
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
            finally:
                book._conn.set_trace_callback(None)
            self.assertFalse([s for s in sql_log if "FROM synced_items" in s], sql_log)
            self.assertFalse([s for s in sql_log if "FROM drive_nodes" in s], sql_log)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            (pool / "u100" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool, "u100", require_ready=True, require_mount=False)
            svc = service.MiCloudBackupService(
                root / "state", sandbox,
                client_factory=lambda *_a: _MigrationClient(),
                start_scheduler=False, start_realtime=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = "acct_mig"
                svc._accounts_meta[aid] = {"userId": "100", "nickname": "mig", "status": "ok"}
                svc._sessions[aid] = {"userId": "100", "deviceId": "dev", "cloudCookies": {"serviceToken": "tok"}}
                book = svc._get_ledger(aid)

                # --- Order A: repair unrelated file first, then empty-delta normal sync ---
                tid_rep, target_rep = seed_legacy_shared_task(svc, pool, aid, "mig_repair", [f_other])
                other_sha = hashlib.sha1(b"other-bytes").hexdigest()
                book.record_synced_item(
                    task_id=tid_rep, item_id="f_other", album_id="0", is_shared=False,
                    file_name="other.txt", rel_path="other.txt", size_bytes=len(b"other-bytes"),
                    sha1=other_sha, disk_sha1=other_sha, media_type="file", mime_type="", date_taken_ms=0,
                )
                self.assertFalse(book.has_drive_path_segments(tid_rep))

                svc.enqueue_repair(tid_rep, [{"itemId": "f_other", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual((target_rep / "other.txt").read_bytes(), b"other-bytes")
                self.assertTrue(book.has_drive_path_segments(tid_rep))
                self.assertTrue(bool(book.get_drive_local_reconcile_token(tid_rep)))

                assert_split_and_fast_path(svc, book, tid_rep, target_rep)

                # --- Order B: retry_failed unrelated ordinary file first, then empty-delta normal sync ---
                tid_ret, target_ret = seed_legacy_shared_task(svc, pool, aid, "mig_retry", [f_fail])
                book.record_failed_item(
                    task_id=tid_ret, item_id="f_fail", album_id="0", is_shared=False,
                    file_name="failed.txt", error_code="HTTP_502", error_message="temporary",
                    attempts=1, item_json=json.dumps(f_fail),
                )
                self.assertFalse(book.has_drive_path_segments(tid_ret))

                svc.enqueue_task(tid_ret, mode="retry_failed", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual((target_ret / "failed.txt").read_bytes(), b"failed-bytes")
                self.assertEqual(book.count_failed(tid_ret), 0)
                self.assertTrue(book.has_drive_path_segments(tid_ret))
                self.assertTrue(bool(book.get_drive_local_reconcile_token(tid_ret)))

                assert_split_and_fast_path(svc, book, tid_ret, target_ret)

                # --- Order C: pre-upgrade DB with already-initialized segments & unsplit shared paths ---
                tid_upg, target_upg = seed_legacy_shared_task(svc, pool, aid, "mig_preinit", [])
                # Initialize segments without reconcile mark and set user_version = 1 to simulate pre-fix DB.
                book.reserve_drive_path_segments(
                    tid_upg,
                    [
                        ("0", "d_docs", "docs", "Docs"),
                        ("d_docs", "f_note_a", "note.txt", "note.txt"),
                        ("d_docs", "f_note_b", "note.txt", "Note (f_note_b).txt"),
                    ],
                )
                with book._lock:
                    book._conn.execute("PRAGMA user_version = 1")
                    book._conn.commit()
                self.assertEqual(book.get_drive_local_reconcile_token(tid_upg), "")
                book.close()
                svc._ledgers.pop(aid, None)

                reopened = svc._get_ledger(aid)
                with reopened._lock:
                    ver = int(reopened._conn.execute("PRAGMA user_version").fetchone()[0])
                self.assertEqual(ver, 2)
                self.assertTrue(bool(reopened.get_drive_local_reconcile_token(tid_upg)))

                assert_split_and_fast_path(svc, reopened, tid_upg, target_upg)
            finally:
                svc.close()


if __name__ == "__main__":
    unittest.main()

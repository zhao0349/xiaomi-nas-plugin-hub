"""Tests for MiCloudBackup Drive multi-watermark dispatch and content update edge cases."""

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


class MiCloudBackupDriveIncrementalTest(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        _setup_fast_sqlite_ledgers(self)

    def test_mipush_multi_watermark_dispatches_gallery_and_drive_independently(self) -> None:
        # 1. XML parser extracts multiple watermarks and preserves ACK stripping
        xml = (
            b'<iq type="set" from="watermark@xiaomi.com" id="m1">'
            b'<watermark xmlns="xiaomi:watermark">'
            b'<item name="micloud.gallery.sync">101</item>'
            b'<item name="micloud.cloud.disk.sync">202</item>'
            b"</watermark></iq>"
        )
        iq_type, wms, ack = mipush.parse_watermarks_xml_and_build_ack(xml)
        self.assertEqual(iq_type, "set")
        self.assertEqual(wms["micloud.gallery.sync"], "101")
        self.assertEqual(wms["micloud.cloud.disk.sync"], "202")
        self.assertIsNotNone(ack)
        self.assertIn(b'type="ack"', ack or b"")
        self.assertNotIn(b"from=", ack or b"")

        # 2. Listener baseline vs change triggers only matching watermark
        seen: list[frozenset[str]] = []
        listener = mipush.MiPushAccountListener(
            account_id="a1",
            user_id="100",
            device_id="d1",
            token_getter=lambda: "tok",
            renew_fn=lambda: {"ok": False},
            on_watermark_change=lambda _aid, ch: seen.append(ch),
            on_auth_expired=lambda _aid: None,
        )
        ch_init = listener._handle_watermarks(
            "result",
            {"micloud.gallery.sync": "1", "micloud.cloud.disk.sync": "10"},
        )
        self.assertEqual(ch_init, frozenset())
        ch_drv = listener._handle_watermarks("set", {"micloud.cloud.disk.sync": "11"})
        self.assertEqual(ch_drv, frozenset({"micloud.cloud.disk.sync"}))

        # 2b. Enabling drive watermark later on an active gallery listener updates watched set in place
        created_listeners: list[Any] = []

        class _FakeLiveListener:
            def __init__(self, **_kw: Any) -> None:
                self.watched: frozenset[str] = frozenset(_kw.get("watched_watermarks") or ())
                self.started = False
                self.stopped = False
                created_listeners.append(self)

            def start(self) -> None:
                self.started = True

            def stop(self) -> None:
                self.stopped = True

            def is_alive(self) -> bool:
                return self.started and not self.stopped

            def snapshot(self) -> dict[str, Any]:
                return {"status": "connected", "lastEventAt": None}

            def set_watched_watermarks(self, wms: Any) -> None:
                self.watched = frozenset(wms)

        mgr = mipush.RealtimePushManager(
            on_watermark_trigger=lambda _aid, _wms: None,
            on_auth_expired=lambda _aid, _gen: None,
            listener_factory=lambda **kw: _FakeLiveListener(**kw),
        )
        base_spec = {
            "user_id": "100",
            "device_id": "d1",
            "session_gen": 1,
            "token_getter": lambda: "tok",
            "renew_fn": lambda: {"ok": False},
        }
        mgr.reconcile({"a1": {**base_spec, "watched_watermarks": frozenset({"micloud.gallery.sync"})}})
        self.assertEqual(len(created_listeners), 1)
        mgr.reconcile(
            {"a1": {**base_spec, "watched_watermarks": frozenset({"micloud.gallery.sync", "micloud.cloud.disk.sync"})}}
        )
        self.assertEqual(len(created_listeners), 1)
        self.assertFalse(created_listeners[0].stopped)
        self.assertEqual(
            created_listeners[0].watched,
            frozenset({"micloud.gallery.sync", "micloud.cloud.disk.sync"}),
        )
        mgr.close()

        # Also confirm real MiPushAccountListener baselines unwatched known watermark without triggering
        gal_only = mipush.MiPushAccountListener(
            account_id="a1",
            user_id="100",
            device_id="d1",
            token_getter=lambda: "tok",
            renew_fn=lambda: {"ok": False},
            on_watermark_change=lambda _aid, _ch: None,
            on_auth_expired=lambda _aid: None,
            watched_watermarks=frozenset({"micloud.gallery.sync"}),
        )
        self.assertEqual(
            gal_only._handle_watermarks("result", {"micloud.gallery.sync": "1", "micloud.cloud.disk.sync": "50"}),
            frozenset(),
        )
        gal_only.set_watched_watermarks(frozenset({"micloud.gallery.sync", "micloud.cloud.disk.sync"}))
        self.assertEqual(
            gal_only._handle_watermarks("set", {"micloud.cloud.disk.sync": "50"}),
            frozenset(),
        )
        self.assertEqual(
            gal_only._handle_watermarks("set", {"micloud.cloud.disk.sync": "51"}),
            frozenset({"micloud.cloud.disk.sync"}),
        )

        # 3. Service dispatches drive watermark ONLY to drive realtime tasks, not gallery
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u100" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u100", require_ready=True, require_mount=False)
            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                start_scheduler=False,
                start_realtime=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = "acct_rt"
                svc._accounts_meta[aid] = {"userId": "100", "nickname": "RT", "status": "ok"}
                svc._sessions[aid] = {"userId": "100", "deviceId": "dev", "cloudCookies": {"serviceToken": "tok"}}
                t_gal = svc.save_task(
                    {
                        "name": "实时相册",
                        "accountId": aid,
                        "taskType": "gallery",
                        "targetDir": "/nas/pool0/u100/data/g",
                        "selectedAlbumIds": ["1"],
                        "realtimeEnabled": True,
                        "schedule": "manual",
                    }
                )["task"]["id"]
                t_drv = svc.save_task(
                    {
                        "name": "实时云盘",
                        "accountId": aid,
                        "taskType": "drive",
                        "targetDir": "/nas/pool0/u100/data/d",
                        "driveScope": "all",
                        "driveSyncMode": "smart",
                        "realtimeEnabled": True,
                        "schedule": "manual",
                    }
                )["task"]["id"]

                svc._handle_realtime_trigger(aid, frozenset({"micloud.cloud.disk.sync"}))
                with svc._queue_cond:
                    queued = [j["taskId"] for j in svc._queue]
                self.assertEqual(queued, [t_drv])
                self.assertNotIn(t_gal, queued)

                # Account with ONLY a drive realtime task must report auth_expired when credentials expire.
                svc.delete_task(t_gal)
                svc._mark_account_auth_expired(aid, "expired")
                acct_views = {a["accountId"]: a for a in svc.get_state()["accounts"]}
                self.assertEqual(acct_views[aid]["realtimeStatus"], "auth_expired")
            finally:
                svc.close()

    def test_drive_content_update_collision_target_dir_switch_and_zero_byte_empty_sha1(self) -> None:
        import io

        # Item 1A & 1B: content update path collisions in strict and smart modes
        for sync_mode in ("strict", "smart"):
            with self.subTest(collision_mode=sync_mode), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                pool_mount = root / "pool0"
                data_dir = pool_mount / "u100" / "data"
                data_dir.mkdir(parents=True)
                sandbox = DataPoolSandbox(pool_mount, "u100", require_ready=True, require_mount=False)

                f1_v1 = b"f1-original-content"
                f2_v1 = b"f2-original-content"
                f2_v2 = b"f2-updated-content-v2"
                d1_v1 = b"deleted-f1-retained-content"
                d2_v1 = b"draft-f2-v1"
                d2_v2 = b"draft-f2-v2-modified"
                blobs = {
                    hashlib.sha1(b).hexdigest(): b
                    for b in (f1_v1, f2_v1, f2_v2, d1_v1, d2_v1, d2_v2)
                }
                state = {"step": 1}

                class _CollisionClient:
                    def send_auto_renewal(self) -> bool:
                        return True

                    def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                        if "/drive/v2/user/records/sync" in path:
                            if state["step"] == 1:
                                return 200, {
                                    "code": 0,
                                    "data": {
                                        "hasMore": False,
                                        "syncToken": "t1",
                                        "list": [
                                            {"id": "d_docs", "parentId": "0", "type": "folder", "name": "Docs", "status": "normal", "privacyStatus": "NORMAL"},
                                            {"id": "f1", "parentId": "d_docs", "type": "file", "name": "a:b.txt", "size": len(f1_v1), "sha1": hashlib.sha1(f1_v1).hexdigest(), "status": "normal", "privacyStatus": "NORMAL"},
                                            {"id": "f2", "parentId": "d_docs", "type": "file", "name": "a?b.txt", "size": len(f2_v1), "sha1": hashlib.sha1(f2_v1).hexdigest(), "status": "normal", "privacyStatus": "NORMAL"},
                                            {"id": "r1", "parentId": "d_docs", "type": "file", "name": "report.txt", "size": len(d1_v1), "sha1": hashlib.sha1(d1_v1).hexdigest(), "status": "normal", "privacyStatus": "NORMAL"},
                                            {"id": "r2", "parentId": "d_docs", "type": "file", "name": "draft.txt", "size": len(d2_v1), "sha1": hashlib.sha1(d2_v1).hexdigest(), "status": "normal", "privacyStatus": "NORMAL"},
                                        ],
                                    },
                                }
                            return 200, {
                                "code": 0,
                                "data": {
                                    "hasMore": False,
                                    "syncToken": "t2",
                                    "list": [
                                        # Item 1A: f2 updates content while f1 still owns Docs/a_b.txt
                                        {"id": "f2", "parentId": "d_docs", "type": "file", "name": "a?b.txt", "size": len(f2_v2), "sha1": hashlib.sha1(f2_v2).hexdigest(), "status": "normal", "privacyStatus": "NORMAL"},
                                        # Item 1B: r1 deleted on cloud (kept locally), r2 renamed to report.txt + modified
                                        {"id": "r1", "parentId": "d_docs", "type": "file", "name": "report.txt", "size": len(d1_v1), "sha1": hashlib.sha1(d1_v1).hexdigest(), "status": "deleted", "privacyStatus": "NORMAL"},
                                        {"id": "r2", "parentId": "d_docs", "type": "file", "name": "report.txt", "size": len(d2_v2), "sha1": hashlib.sha1(d2_v2).hexdigest(), "status": "normal", "privacyStatus": "NORMAL"},
                                    ],
                                },
                            }
                        if "/drive/v2/user/files/download" in path:
                            unquoted = urllib.parse.unquote(path)
                            if '"f1"' in unquoted:
                                sha = hashlib.sha1(f1_v1).hexdigest()
                            elif '"f2"' in unquoted:
                                sha = hashlib.sha1(f2_v2 if state["step"] >= 2 else f2_v1).hexdigest()
                            elif '"r1"' in unquoted:
                                sha = hashlib.sha1(d1_v1).hexdigest()
                            else:
                                sha = hashlib.sha1(d2_v2 if state["step"] >= 2 else d2_v1).hexdigest()
                            return 200, {"code": 0, "data": {"downLoads": [{"kss": {"secure_key": "", "blocks": [{"sha1": sha, "urls": [f"https://example.invalid/{sha}"]}]}}]}}
                        return 404, {"code": 404}

                    def open_download_stream(self, url: str, **_kw: Any) -> Any:
                        return io.BytesIO(blobs[url.rsplit("/", 1)[-1]])

                svc = service.MiCloudBackupService(
                    root / "state",
                    sandbox,
                    client_factory=lambda _s, _cb: _CollisionClient(),  # type: ignore[arg-type,return-value]
                    start_scheduler=False,
                    start_realtime=False,
                    retry_backoff_sec=0.0,
                )
                try:
                    aid = "acct_col"
                    svc._accounts_meta[aid] = {"userId": "100", "nickname": "Col", "status": "ok"}
                    svc._sessions[aid] = {"userId": "100", "deviceId": "dev", "cloudCookies": {"serviceToken": "tok"}}
                    tid = svc.save_task(
                        {
                            "name": f"冲突测试-{sync_mode}",
                            "accountId": aid,
                            "taskType": "drive",
                            "targetDir": "/nas/pool0/u100/data/col",
                            "driveScope": "all",
                            "driveSyncMode": sync_mode,
                            "schedule": "manual",
                        }
                    )["task"]["id"]

                    svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                    self.assertTrue(svc.run_next_job_sync())
                    docs = data_dir / "col" / "Docs"
                    f1_row = svc._get_ledger(aid).get_synced_item(tid, "f1")
                    f2_row = svc._get_ledger(aid).get_synced_item(tid, "f2")
                    self.assertIsNotNone(f1_row)
                    self.assertIsNotNone(f2_row)
                    f1_path = data_dir / "col" / f1_row["relPath"]  # type: ignore[index]
                    f2_path = data_dir / "col" / f2_row["relPath"]  # type: ignore[index]
                    self.assertNotEqual(f1_path, f2_path)
                    self.assertEqual(f1_path.read_bytes(), f1_v1)
                    self.assertEqual(f2_path.read_bytes(), f2_v1)
                    self.assertEqual((docs / "report.txt").read_bytes(), d1_v1)
                    self.assertEqual((docs / "draft.txt").read_bytes(), d2_v1)

                    state["step"] = 2
                    svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                    self.assertTrue(svc.run_next_job_sync())

                    # Item 1A: f1 MUST remain untouched, f2 updated in place at its disambiguated path
                    self.assertEqual(f1_path.read_bytes(), f1_v1)
                    self.assertEqual(f2_path.read_bytes(), f2_v2)
                    self.assertEqual(
                        svc._get_ledger(aid).get_synced_item(tid, "f2")["relPath"],  # type: ignore[index]
                        f2_row["relPath"],  # type: ignore[index]
                    )

                    # Item 1B: retained deleted report.txt MUST remain untouched, r2 disambiguated
                    self.assertEqual((docs / "report.txt").read_bytes(), d1_v1)
                    r2_row = svc._get_ledger(aid).get_synced_item(tid, "r2")
                    self.assertIsNotNone(r2_row)
                    r2_path = data_dir / "col" / r2_row["relPath"]  # type: ignore[index]
                    self.assertNotEqual(r2_path, docs / "report.txt")
                    self.assertEqual(r2_path.read_bytes(), d2_v2)

                    hist_dir = data_dir / "col" / paths.DRIVE_HISTORY_DIR_NAME
                    if sync_mode == "strict":
                        self.assertFalse((docs / "draft.txt").exists())
                        self.assertFalse(hist_dir.exists())
                    else:
                        hist_contents = sorted(p.read_bytes() for p in hist_dir.rglob("*.txt"))
                        self.assertEqual(hist_contents, sorted([f2_v1, d2_v1]))
                        self.assertFalse((docs / "draft.txt").exists())
                finally:
                    svc.close()

        # Item 2 (targetDir switch + scope normalization), Item 4 (size=0, sha1=""), Item 5.1 & 5.2
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            data_dir = pool_mount / "u100" / "data"
            data_dir.mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u100", require_ready=True, require_mount=False)

            doc_bytes = b"hello-target-switch"
            doc_sha = hashlib.sha1(doc_bytes).hexdigest()
            state = {"step": 1, "hold": False}
            sync_entered = threading.Event()
            sync_release = threading.Event()

            class _MiscClient:
                def send_auto_renewal(self) -> bool:
                    return True

                def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                    if "/drive/v2/user/records/sync" in path:
                        if state["hold"]:
                            sync_entered.set()
                            sync_release.wait(timeout=3.0)
                        if state["step"] == 1:
                            return 200, {
                                "code": 0,
                                "data": {
                                    "hasMore": False,
                                    "syncToken": "tok_a",
                                    "list": [
                                        {"id": "d_skip", "parentId": "0", "type": "folder", "name": "Other", "status": "normal", "privacyStatus": "NORMAL"},
                                        {"id": "f_unselected", "parentId": "d_skip", "type": "file", "name": "other.txt", "size": len(doc_bytes), "sha1": doc_sha, "status": "normal", "privacyStatus": "NORMAL"},
                                        {"id": "f_doc", "parentId": "0", "type": "file", "name": "doc.txt", "size": len(doc_bytes), "sha1": doc_sha, "status": "normal", "privacyStatus": "NORMAL"},
                                        {"id": "f_zero", "parentId": "0", "type": "file", "name": "empty.txt", "size": 0, "sha1": "", "status": "normal", "privacyStatus": "NORMAL"},
                                        {"id": "f_zombie", "parentId": "0", "type": "file", "name": "gone.txt", "size": 0, "sha1": "", "status": "normal", "privacyStatus": "NORMAL"},
                                    ],
                                },
                            }
                        if state["step"] == 2:
                            # Same zero-byte file returned again with sha1=""
                            return 200, {
                                "code": 0,
                                "data": {
                                    "hasMore": False,
                                    "syncToken": "tok_b",
                                    "list": [
                                        {"id": "f_zero", "parentId": "0", "type": "file", "name": "empty.txt", "size": 0, "sha1": "", "status": "normal", "privacyStatus": "NORMAL"},
                                    ],
                                },
                            }
                        if state["step"] == 3:
                            # Full re-pull after scope change / targetDir switch; f_zombie vanished from cloud
                            return 200, {
                                "code": 0,
                                "data": {
                                    "hasMore": False,
                                    "syncToken": "tok_c",
                                    "list": [
                                        {"id": "d_skip", "parentId": "0", "type": "folder", "name": "Other", "status": "normal", "privacyStatus": "NORMAL"},
                                        {"id": "f_unselected", "parentId": "d_skip", "type": "file", "name": "other.txt", "size": len(doc_bytes), "sha1": doc_sha, "status": "normal", "privacyStatus": "NORMAL"},
                                        {"id": "f_doc", "parentId": "0", "type": "file", "name": "doc.txt", "size": len(doc_bytes), "sha1": doc_sha, "status": "normal", "privacyStatus": "NORMAL"},
                                        {"id": "f_zero", "parentId": "0", "type": "file", "name": "empty.txt", "size": 0, "sha1": "", "status": "normal", "privacyStatus": "NORMAL"},
                                    ],
                                },
                            }
                        # Step 4: rename zero-byte file (with sha1="") in smart mode -> relocate, no _history
                        return 200, {
                            "code": 0,
                            "data": {
                                "hasMore": False,
                                "syncToken": "tok_d",
                                "list": [
                                    {"id": "f_zero", "parentId": "0", "type": "file", "name": "empty_renamed.txt", "size": 0, "sha1": "", "status": "normal", "privacyStatus": "NORMAL"},
                                ],
                            },
                        }
                    if "/drive/v2/user/files/download" in path:
                        return 200, {"code": 0, "data": {"downLoads": [{"kss": {"secure_key": "", "blocks": [{"sha1": doc_sha, "urls": [f"https://example.invalid/{doc_sha}"]}]}}]}}
                    return 404, {"code": 404}

                def open_download_stream(self, _url: str, **_kw: Any) -> Any:
                    return io.BytesIO(doc_bytes)

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda _s, _cb: _MiscClient(),  # type: ignore[arg-type,return-value]
                start_scheduler=False,
                start_realtime=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = "acct_misc"
                svc._accounts_meta[aid] = {"userId": "100", "nickname": "Misc", "status": "ok"}
                svc._sessions[aid] = {"userId": "100", "deviceId": "dev", "cloudCookies": {"serviceToken": "tok"}}
                tid = svc.save_task(
                    {
                        "name": "杂项边界测试",
                        "accountId": aid,
                        "taskType": "drive",
                        "targetDir": "/nas/pool0/u100/data/dir_a",
                        "driveScope": "all",
                        "driveSyncMode": "strict",
                        "schedule": "manual",
                    }
                )["task"]["id"]

                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual((data_dir / "dir_a" / "doc.txt").read_bytes(), doc_bytes)
                self.assertEqual((data_dir / "dir_a" / "empty.txt").read_bytes(), b"")
                self.assertEqual((data_dir / "dir_a" / "Other" / "other.txt").read_bytes(), doc_bytes)

                # Item 4: strict second sync for size=0, sha1="" must skip (downloaded == 0)
                state["step"] = 2
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                last_run = svc._get_ledger(aid).list_runs(task_id=tid, limit=1)[0]
                self.assertEqual(last_run["downloadedCount"], 0)
                self.assertGreaterEqual(last_run["skippedCount"], 1)

                # Item 2: driveScope="all" with includeDriveRootFiles=False must NOT reset cursor
                no_reset = svc.save_task(
                    {
                        "id": tid,
                        "name": "杂项边界测试",
                        "accountId": aid,
                        "taskType": "drive",
                        "targetDir": "/nas/pool0/u100/data/dir_a",
                        "driveScope": "all",
                        "includeDriveRootFiles": False,
                        "driveSyncMode": "strict",
                        "schedule": "manual",
                    }
                )
                self.assertFalse(no_reset["cursorReset"])

                # Round 2 Item 1: while running, changing targetDir or driveScope must return 409 TASK_RUNNING
                state["hold"] = True
                sync_entered.clear()
                sync_release.clear()
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                runner = threading.Thread(target=svc.run_next_job_sync, daemon=True)
                runner.start()
                self.assertTrue(sync_entered.wait(timeout=3.0))
                try:
                    with self.assertRaises(service.MiCloudError) as ctx_dir:
                        svc.save_task(
                            {
                                "id": tid,
                                "name": "杂项边界测试",
                                "accountId": aid,
                                "taskType": "drive",
                                "targetDir": "/nas/pool0/u100/data/dir_b",
                                "driveScope": "all",
                                "driveSyncMode": "strict",
                                "schedule": "manual",
                            }
                        )
                    self.assertEqual(ctx_dir.exception.code, "TASK_RUNNING")
                    self.assertEqual(ctx_dir.exception.status, 409)
                    with self.assertRaises(service.MiCloudError) as ctx_scope:
                        svc.save_task(
                            {
                                "id": tid,
                                "name": "杂项边界测试",
                                "accountId": aid,
                                "taskType": "drive",
                                "targetDir": "/nas/pool0/u100/data/dir_a",
                                "driveScope": "selected",
                                "selectedDriveFolderIds": [],
                                "includeDriveRootFiles": True,
                                "driveSyncMode": "strict",
                                "schedule": "manual",
                            }
                        )
                    self.assertEqual(ctx_scope.exception.code, "TASK_RUNNING")
                    self.assertEqual(ctx_scope.exception.status, 409)
                    self.assertEqual(svc._get_ledger(aid).get_cursor(tid, "__drive_sync__"), "tok_b")
                    self.assertIsNotNone(svc._get_ledger(aid).get_synced_item(tid, "f_doc"))
                finally:
                    state["hold"] = False
                    sync_release.set()
                    runner.join(timeout=3.0)
                self.assertFalse(runner.is_alive())

                # Round 2 Item 2: scope reset keeps dir_a synced_items; full re-pull marks vanished f_zombie
                # cloudDeleted=True and removes it from drive_nodes without mis-marking unselected f_unselected
                state["step"] = 3
                scoped = svc.save_task(
                    {
                        "id": tid,
                        "name": "杂项边界测试",
                        "accountId": aid,
                        "taskType": "drive",
                        "targetDir": "/nas/pool0/u100/data/dir_a",
                        "driveScope": "selected",
                        "selectedDriveFolderIds": [],
                        "includeDriveRootFiles": True,
                        "driveSyncMode": "strict",
                        "schedule": "manual",
                    }
                )
                self.assertTrue(scoped["cursorReset"])
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                ledger = svc._get_ledger(aid)
                self.assertIsNone(ledger.get_drive_node(tid, "f_zombie"))
                self.assertTrue(ledger.get_synced_item(tid, "f_zombie")["cloudDeleted"])  # type: ignore[index]
                self.assertFalse(ledger.get_synced_item(tid, "f_doc")["cloudDeleted"])  # type: ignore[index]
                self.assertFalse(ledger.get_synced_item(tid, "f_unselected")["cloudDeleted"])  # type: ignore[index]

                # Item 2 + 5.1: switching targetDir resets cursor + synced_items and populates dir_b, purging f_zombie
                switched = svc.save_task(
                    {
                        "id": tid,
                        "name": "杂项边界测试",
                        "accountId": aid,
                        "taskType": "drive",
                        "targetDir": "/nas/pool0/u100/data/dir_b",
                        "driveScope": "all",
                        "driveSyncMode": "smart",
                        "schedule": "manual",
                    }
                )
                self.assertTrue(switched["cursorReset"])
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual((data_dir / "dir_a" / "doc.txt").read_bytes(), doc_bytes)
                self.assertEqual((data_dir / "dir_b" / "doc.txt").read_bytes(), doc_bytes)
                self.assertEqual((data_dir / "dir_b" / "empty.txt").read_bytes(), b"")
                self.assertIsNone(ledger.get_drive_node(tid, "f_zombie"))

                # Item 4: renaming zero-byte file with sha1="" in smart mode relocates without _history
                state["step"] = 4
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertFalse((data_dir / "dir_b" / "empty.txt").exists())
                self.assertEqual((data_dir / "dir_b" / "empty_renamed.txt").read_bytes(), b"")
                self.assertFalse((data_dir / "dir_b" / paths.DRIVE_HISTORY_DIR_NAME).exists())

                # Round 2 Item 3.2: quick verify catches size bloat on a 0-byte file
                (data_dir / "dir_b" / "empty_renamed.txt").write_bytes(b"bloated")
                svc.enqueue_verify(tid, verify_mode="quick")
                self.assertTrue(svc.run_next_job_sync())
                rep = svc.get_verify_report(tid)["report"]
                self.assertEqual(rep["mismatchCount"], 1)
                self.assertEqual(rep["items"][0]["itemId"], "f_zero")
                self.assertEqual(rep["items"][0]["status"], "size_mismatch")

                # Item 5.2: cleanup_stale_staging_dirs removes leftover .drive.tmp files
                staging = data_dir / "dir_b" / gallery.TEMP_STAGING_DIR_NAME
                staging.mkdir(parents=True, exist_ok=True)
                stale_tmp = staging / ".xmhub-drive-copy-stale.drive.tmp"
                stale_tmp.write_bytes(b"partial")
                removed = gallery.cleanup_stale_staging_dirs(data_dir / "dir_b")
                self.assertEqual(removed, 1)
                self.assertFalse(stale_tmp.exists())
                self.assertFalse(staging.exists())
            finally:
                svc.close()


if __name__ == "__main__":
    unittest.main()

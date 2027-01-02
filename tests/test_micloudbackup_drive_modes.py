"""Tests for MiCloudBackup Drive sync modes, archive safety, and scope verification."""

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


class MiCloudBackupDriveModesTest(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        _setup_fast_sqlite_ledgers(self)

    def test_drive_service_three_sync_modes_history_relocate_and_no_local_delete(self) -> None:
        import drive

        for sync_mode in ("smart", "append_only", "strict"):
            with self.subTest(sync_mode=sync_mode), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                pool_mount = root / "pool0"
                data_dir = pool_mount / "u100" / "data"
                data_dir.mkdir(parents=True)
                state_dir = root / "state"
                sandbox = DataPoolSandbox(pool_mount, "u100", require_ready=True, require_mount=False)

                v1_bytes = b"drive-content-v1-" * 20
                v2_bytes = b"drive-content-v2-modified-" * 20
                v1_sha1 = hashlib.sha1(v1_bytes).hexdigest()
                v2_sha1 = hashlib.sha1(v2_bytes).hexdigest()
                phase = {"step": 1, "fail_download": False}
                file_blobs = {v1_sha1: v1_bytes, v2_sha1: v2_bytes}

                class _FakeDriveClient:
                    def send_auto_renewal(self) -> bool:
                        return True

                    def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                        if "/drive/v2/user/records/sync" in path:
                            if phase["step"] == 1:
                                return 200, {
                                    "code": 0,
                                    "data": {
                                        "hasMore": False,
                                        "syncToken": "tok_1",
                                        "list": [
                                            {"id": "d1", "parentId": "0", "type": "folder", "name": "工作", "status": "normal", "privacyStatus": "NORMAL"},
                                            {"id": "d2", "parentId": "0", "type": "folder", "name": "归档", "status": "normal", "privacyStatus": "NORMAL"},
                                            {"id": "f1", "parentId": "d1", "type": "file", "name": "doc.txt", "size": len(v1_bytes), "sha1": v1_sha1, "status": "normal", "privacyStatus": "NORMAL", "modifyTime": 1700000000000},
                                        ],
                                    },
                                }
                            if phase["step"] == 2:
                                # Rename/move f1 to 归档/doc_moved.txt with same SHA-1
                                return 200, {
                                    "code": 0,
                                    "data": {
                                        "hasMore": False,
                                        "syncToken": "tok_2",
                                        "list": [
                                            {"id": "f1", "parentId": "d2", "type": "file", "name": "doc_moved.txt", "size": len(v1_bytes), "sha1": v1_sha1, "status": "normal", "privacyStatus": "NORMAL", "modifyTime": 1700000010000},
                                        ],
                                    },
                                }
                            if phase["step"] == 3:
                                # Modify f1 content in place
                                return 200, {
                                    "code": 0,
                                    "data": {
                                        "hasMore": False,
                                        "syncToken": "tok_3",
                                        "list": [
                                            {"id": "f1", "parentId": "d2", "type": "file", "name": "doc_moved.txt", "size": len(v2_bytes), "sha1": v2_sha1, "status": "normal", "privacyStatus": "NORMAL", "modifyTime": 1700000020000},
                                        ],
                                    },
                                }
                            # Step 4: delete f1 on cloud
                            return 200, {
                                "code": 0,
                                "data": {
                                    "hasMore": False,
                                    "syncToken": "tok_4",
                                    "list": [
                                        {"id": "f1", "parentId": "d2", "type": "file", "name": "doc_moved.txt", "size": len(v2_bytes), "sha1": v2_sha1, "status": "deleted", "privacyStatus": "NORMAL", "modifyTime": 1700000030000},
                                    ],
                                },
                            }
                        if "/drive/v2/user/files/download" in path:
                            if phase["fail_download"]:
                                return 500, {"code": 500, "description": "boom"}
                            cur_sha = v2_sha1 if phase["step"] >= 3 else v1_sha1
                            return 200, {
                                "code": 0,
                                "data": {
                                    "downLoads": [
                                        {
                                            "kss": {
                                                "secure_key": "",
                                                "blocks": [{"sha1": cur_sha, "urls": [f"https://example.invalid/{cur_sha}"]}],
                                            }
                                        }
                                    ]
                                },
                            }
                        return 404, {"code": 404}

                    def open_download_stream(self, url: str, **_kw: Any) -> Any:
                        import io

                        key = url.rsplit("/", 1)[-1]
                        return io.BytesIO(file_blobs[key])

                svc = service.MiCloudBackupService(
                    state_dir,
                    sandbox,
                    client_factory=lambda _s, _cb: _FakeDriveClient(),  # type: ignore[arg-type,return-value]
                    start_scheduler=False,
                    start_realtime=False,
                    retry_backoff_sec=0.0,
                )
                try:
                    aid = "acct_drv"
                    svc._accounts_meta[aid] = {"userId": "100", "nickname": "Test", "status": "ok"}
                    svc._sessions[aid] = {"userId": "100", "deviceId": "dev1", "cloudCookies": {"serviceToken": "tok"}}
                    target_logical = "/nas/pool0/u100/data/drv"
                    saved = svc.save_task(
                        {
                            "name": f"云盘-{sync_mode}",
                            "accountId": aid,
                            "taskType": "drive",
                            "targetDir": target_logical,
                            "driveScope": "all",
                            "driveSyncMode": sync_mode,
                            "schedule": "manual",
                        }
                    )
                    tid = saved["task"]["id"]

                    # Step 1: initial sync
                    svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                    self.assertTrue(svc.run_next_job_sync())
                    p_old = data_dir / "drv" / "工作" / "doc.txt"
                    p_new = data_dir / "drv" / "归档" / "doc_moved.txt"
                    self.assertEqual(p_old.read_bytes(), v1_bytes)

                    # Step 2: rename/move with identical SHA-1 (zero network download)
                    phase["step"] = 2
                    svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                    self.assertTrue(svc.run_next_job_sync())
                    self.assertEqual(p_new.read_bytes(), v1_bytes)
                    if sync_mode == "append_only":
                        self.assertEqual(p_old.read_bytes(), v1_bytes)
                    else:
                        self.assertFalse(p_old.exists())

                    # Step 3a (smart): failed download must NOT archive existing local file prematurely
                    phase["step"] = 3
                    hist_dir = data_dir / "drv" / paths.DRIVE_HISTORY_DIR_NAME
                    if sync_mode == "smart":
                        phase["fail_download"] = True
                        svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                        self.assertTrue(svc.run_next_job_sync())
                        self.assertEqual(p_new.read_bytes(), v1_bytes)
                        self.assertFalse(hist_dir.exists())
                        phase["fail_download"] = False
                        # Reset cursor so next sync re-sees step 3 modification
                        svc._get_ledger(aid).set_cursor(tid, "__drive_sync__", "tok_2")

                    # Step 3b: modify content succeeds
                    svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                    self.assertTrue(svc.run_next_job_sync())
                    self.assertEqual(p_new.read_bytes(), v2_bytes)
                    if sync_mode in ("smart", "append_only"):
                        hist_files = list(hist_dir.rglob("*.txt"))
                        self.assertEqual(len(hist_files), 1)
                        self.assertEqual(hist_files[0].read_bytes(), v1_bytes)
                    else:
                        self.assertFalse(hist_dir.exists())

                    # Step 4: delete on cloud -> NEVER delete local file
                    phase["step"] = 4
                    svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                    self.assertTrue(svc.run_next_job_sync())
                    self.assertEqual(p_new.read_bytes(), v2_bytes)
                    row = svc._get_ledger(aid).get_synced_item(tid, "f1")
                    self.assertIsNotNone(row)
                    self.assertTrue(bool(row.get("cloudDeleted")))
                finally:
                    svc.close()

    def test_drive_in_place_update_preserves_live_file_on_cancel_or_io_error_after_archive(self) -> None:
        for sync_mode in ("smart", "append_only"):
            for interrupt_kind in ("cancel", "io_error", "transient_io_error"):
                with self.subTest(sync_mode=sync_mode, interrupt_kind=interrupt_kind), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    pool_mount = root / "pool0"
                    data_dir = pool_mount / "u100" / "data"
                    data_dir.mkdir(parents=True)
                    state_dir = root / "state"
                    sandbox = DataPoolSandbox(pool_mount, "u100", require_ready=True, require_mount=False)

                    v1_bytes = b"drive-live-v1-" * 20
                    v2_bytes = b"drive-live-v2-updated-" * 20
                    v1_sha1 = hashlib.sha1(v1_bytes).hexdigest()
                    v2_sha1 = hashlib.sha1(v2_bytes).hexdigest()
                    phase = {"step": 1}
                    file_blobs = {v1_sha1: v1_bytes, v2_sha1: v2_bytes}

                    class _FakeDriveClient:
                        def send_auto_renewal(self) -> bool:
                            return True

                        def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                            if "/drive/v2/user/records/sync" in path:
                                if phase["step"] == 1:
                                    return 200, {
                                        "code": 0,
                                        "data": {
                                            "hasMore": False,
                                            "syncToken": "tok_1",
                                            "list": [
                                                {"id": "d1", "parentId": "0", "type": "folder", "name": "工作", "status": "normal", "privacyStatus": "NORMAL"},
                                                {"id": "f1", "parentId": "d1", "type": "file", "name": "doc.txt", "size": len(v1_bytes), "sha1": v1_sha1, "status": "normal", "privacyStatus": "NORMAL", "modifyTime": 1700000000000},
                                            ],
                                        },
                                    }
                                return 200, {
                                    "code": 0,
                                    "data": {
                                        "hasMore": False,
                                        "syncToken": "tok_2",
                                        "list": [
                                            {"id": "f1", "parentId": "d1", "type": "file", "name": "doc.txt", "size": len(v2_bytes), "sha1": v2_sha1, "status": "normal", "privacyStatus": "NORMAL", "modifyTime": 1700000010000},
                                        ],
                                    },
                                }
                            if "/drive/v2/user/files/download" in path:
                                cur_sha = v2_sha1 if phase["step"] >= 2 else v1_sha1
                                return 200, {
                                    "code": 0,
                                    "data": {
                                        "downLoads": [
                                            {
                                                "kss": {
                                                    "secure_key": "",
                                                    "blocks": [{"sha1": cur_sha, "urls": [f"https://example.invalid/{cur_sha}"]}],
                                                }
                                            }
                                        ]
                                    },
                                }
                            return 404, {"code": 404}

                        def open_download_stream(self, url: str, **_kw: Any) -> Any:
                            import io

                            key = url.rsplit("/", 1)[-1]
                            return io.BytesIO(file_blobs[key])

                    svc = service.MiCloudBackupService(
                        state_dir,
                        sandbox,
                        client_factory=lambda _s, _cb: _FakeDriveClient(),  # type: ignore[arg-type,return-value]
                        start_scheduler=False,
                        start_realtime=False,
                    )
                    try:
                        aid = "acct_drv"
                        svc._accounts_meta[aid] = {"userId": "100", "nickname": "Test", "status": "ok"}
                        svc._sessions[aid] = {"userId": "100", "deviceId": "dev1", "cloudCookies": {"serviceToken": "tok"}}
                        target_logical = "/nas/pool0/u100/data/drv"
                        saved = svc.save_task(
                            {
                                "name": f"云盘-{sync_mode}-{interrupt_kind}",
                                "accountId": aid,
                                "taskType": "drive",
                                "targetDir": target_logical,
                                "driveScope": "all",
                                "driveSyncMode": sync_mode,
                                "schedule": "manual",
                            }
                        )
                        tid = saved["task"]["id"]

                        # Step 1: initial sync writes v1
                        svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                        self.assertTrue(svc.run_next_job_sync())
                        live_path = data_dir / "drv" / "工作" / "doc.txt"
                        hist_dir = data_dir / "drv" / paths.DRIVE_HISTORY_DIR_NAME
                        self.assertEqual(live_path.read_bytes(), v1_bytes)
                        self.assertFalse(hist_dir.exists())

                        # Seed a pre-existing history file from an earlier version to verify it stays untouched
                        prior_hist_bytes = b"drive-content-v0-previous"
                        prior_hist_path = hist_dir / "工作" / "doc.20250101_000000.txt"
                        prior_hist_path.parent.mkdir(parents=True, exist_ok=True)
                        prior_hist_path.write_bytes(prior_hist_bytes)

                        # Step 2: interrupt right after _archive_before_commit, before _publish_verified_file
                        phase["step"] = 2
                        orig_archive = service.archive_drive_file_to_history
                        orig_publish = gallery._publish_verified_file
                        hook_state = {"archive_calls": 0, "publish_attempts": 0, "interrupted": False}

                        def _archive_wrapper(*args: Any, **kwargs: Any) -> Path:
                            dst = orig_archive(*args, **kwargs)
                            hook_state["archive_calls"] += 1
                            if interrupt_kind == "cancel" and not hook_state["interrupted"]:
                                hook_state["interrupted"] = True
                                ce = kwargs.get("cancel_event")
                                if ce is not None:
                                    ce.set()
                            return dst

                        def _publish_wrapper(source: Path, target: Path, *args: Any, **kwargs: Any) -> None:
                            if target == live_path and hook_state["archive_calls"] > 0:
                                hook_state["publish_attempts"] += 1
                                if interrupt_kind == "io_error":
                                    hook_state["interrupted"] = True
                                    raise OSError(errno.EIO, "simulated publish I/O error")
                                if interrupt_kind == "transient_io_error" and hook_state["publish_attempts"] == 1:
                                    hook_state["interrupted"] = True
                                    raise OSError(errno.EIO, "simulated transient publish I/O error")
                            orig_publish(source, target, *args, **kwargs)

                        with (
                            mock.patch.object(service, "archive_drive_file_to_history", side_effect=_archive_wrapper),
                            mock.patch.object(gallery, "_publish_verified_file", side_effect=_publish_wrapper),
                        ):
                            svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                            self.assertTrue(svc.run_next_job_sync())

                        self.assertEqual(hook_state["archive_calls"], 1)
                        self.assertTrue(hook_state["interrupted"])

                        if interrupt_kind == "transient_io_error":
                            # Attempt 2 reused the verified v1 archive and atomically committed v2
                            self.assertEqual(hook_state["publish_attempts"], 2)
                            self.assertEqual(live_path.read_bytes(), v2_bytes)
                            row_after = svc._get_ledger(aid).get_synced_item(tid, "f1")
                            self.assertIsNotNone(row_after)
                            self.assertEqual(row_after.get("sha1"), v2_sha1)
                            hist_files_after = sorted(hist_dir.rglob("*.txt"))
                            self.assertEqual(len(hist_files_after), 2)
                            self.assertEqual(prior_hist_path.read_bytes(), prior_hist_bytes)
                            new_hist = [p for p in hist_files_after if p != prior_hist_path]
                            self.assertEqual(len(new_hist), 1)
                            self.assertEqual(new_hist[0].read_bytes(), v1_bytes)
                        else:
                            if interrupt_kind == "io_error":
                                self.assertEqual(hook_state["publish_attempts"], service.MAX_ITEM_ATTEMPTS)
                            # Live file must still exist with v1 bytes, consistent with ledger,
                            # and the uncommitted v1 archive must be rolled back without touching prior history
                            self.assertTrue(live_path.is_file())
                            self.assertEqual(live_path.read_bytes(), v1_bytes)
                            hist_files = sorted(hist_dir.rglob("*.txt"))
                            self.assertEqual(hist_files, [prior_hist_path])
                            self.assertEqual(prior_hist_path.read_bytes(), prior_hist_bytes)
                            row = svc._get_ledger(aid).get_synced_item(tid, "f1")
                            self.assertIsNotNone(row)
                            self.assertEqual(row.get("sha1"), v1_sha1)

                            # Step 3: recovery run succeeds and atomically replaces live file with v2,
                            # leaving exactly one v1 archive plus the untouched prior history file
                            svc._get_ledger(aid).set_cursor(tid, "__drive_sync__", "tok_1")
                            svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                            self.assertTrue(svc.run_next_job_sync())
                            self.assertEqual(live_path.read_bytes(), v2_bytes)
                            row_after = svc._get_ledger(aid).get_synced_item(tid, "f1")
                            self.assertIsNotNone(row_after)
                            self.assertEqual(row_after.get("sha1"), v2_sha1)
                            hist_files_after = sorted(hist_dir.rglob("*.txt"))
                            self.assertEqual(len(hist_files_after), 2)
                            self.assertEqual(prior_hist_path.read_bytes(), prior_hist_bytes)
                            new_hist = [p for p in hist_files_after if p != prior_hist_path]
                            self.assertEqual(len(new_hist), 1)
                            self.assertEqual(new_hist[0].read_bytes(), v1_bytes)
                    finally:
                        svc.close()

    def test_drive_in_place_update_preserves_local_edit_after_archive(self) -> None:
        for sync_mode in ("smart", "append_only"):
            for edit_window in ("after_archive", "during_exdev_copy"):
                with self.subTest(sync_mode=sync_mode, edit_window=edit_window), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    pool_mount = root / "pool0"
                    data_dir = pool_mount / "u100" / "data"
                    data_dir.mkdir(parents=True)
                    state_dir = root / "state"
                    sandbox = DataPoolSandbox(pool_mount, "u100", require_ready=True, require_mount=False)

                    v1_bytes = b"drive-live-v1-" * 20
                    v2_bytes = b"drive-cloud-v2-updated-" * 20
                    local_edit_bytes = b"drive-local-user-saved-newer-" * 20
                    v1_sha1 = hashlib.sha1(v1_bytes).hexdigest()
                    v2_sha1 = hashlib.sha1(v2_bytes).hexdigest()
                    phase = {"step": 1}
                    file_blobs = {v1_sha1: v1_bytes, v2_sha1: v2_bytes}

                    class _FakeDriveClient:
                        def send_auto_renewal(self) -> bool:
                            return True

                        def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                            if "/drive/v2/user/records/sync" in path:
                                if phase["step"] == 1:
                                    return 200, {
                                        "code": 0,
                                        "data": {
                                            "hasMore": False,
                                            "syncToken": "tok_1",
                                            "list": [
                                                {"id": "d1", "parentId": "0", "type": "folder", "name": "工作", "status": "normal", "privacyStatus": "NORMAL"},
                                                {"id": "f1", "parentId": "d1", "type": "file", "name": "doc.txt", "size": len(v1_bytes), "sha1": v1_sha1, "status": "normal", "privacyStatus": "NORMAL", "modifyTime": 1700000000000},
                                            ],
                                        },
                                    }
                                return 200, {
                                    "code": 0,
                                    "data": {
                                        "hasMore": False,
                                        "syncToken": "tok_2",
                                        "list": [
                                            {"id": "f1", "parentId": "d1", "type": "file", "name": "doc.txt", "size": len(v2_bytes), "sha1": v2_sha1, "status": "normal", "privacyStatus": "NORMAL", "modifyTime": 1700000010000},
                                        ],
                                    },
                                }
                            if "/drive/v2/user/files/download" in path:
                                cur_sha = v2_sha1 if phase["step"] >= 2 else v1_sha1
                                return 200, {
                                    "code": 0,
                                    "data": {
                                        "downLoads": [
                                            {
                                                "kss": {
                                                    "secure_key": "",
                                                    "blocks": [{"sha1": cur_sha, "urls": [f"https://example.invalid/{cur_sha}"]}],
                                                }
                                            }
                                        ]
                                    },
                                }
                            return 404, {"code": 404}

                        def open_download_stream(self, url: str, **_kw: Any) -> Any:
                            import io

                            key = url.rsplit("/", 1)[-1]
                            return io.BytesIO(file_blobs[key])

                    svc = service.MiCloudBackupService(
                        state_dir,
                        sandbox,
                        client_factory=lambda _s, _cb: _FakeDriveClient(),  # type: ignore[arg-type,return-value]
                        start_scheduler=False,
                        start_realtime=False,
                    )
                    try:
                        aid = "acct_drv"
                        svc._accounts_meta[aid] = {"userId": "100", "nickname": "Test", "status": "ok"}
                        svc._sessions[aid] = {"userId": "100", "deviceId": "dev1", "cloudCookies": {"serviceToken": "tok"}}
                        target_logical = "/nas/pool0/u100/data/drv"
                        saved = svc.save_task(
                            {
                                "name": f"云盘-{sync_mode}-{edit_window}",
                                "accountId": aid,
                                "taskType": "drive",
                                "targetDir": target_logical,
                                "driveScope": "all",
                                "driveSyncMode": sync_mode,
                                "schedule": "manual",
                            }
                        )
                        tid = saved["task"]["id"]

                        # Step 1: initial sync writes v1
                        svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                        self.assertTrue(svc.run_next_job_sync())
                        live_path = data_dir / "drv" / "工作" / "doc.txt"
                        hist_dir = data_dir / "drv" / paths.DRIVE_HISTORY_DIR_NAME
                        self.assertEqual(live_path.read_bytes(), v1_bytes)

                        # Seed a pre-existing v0 archive to verify prior history stays untouched
                        prior_hist_bytes = b"drive-content-v0-previous"
                        prior_hist_path = hist_dir / "工作" / "doc.20250101_000000.txt"
                        prior_hist_path.parent.mkdir(parents=True, exist_ok=True)
                        prior_hist_path.write_bytes(prior_hist_bytes)

                        # Step 2: user saves a newer local version after archive finishes (either before
                        # direct replace or during the EXDEV temp-file copy fallback).
                        phase["step"] = 2
                        orig_archive = service.archive_drive_file_to_history
                        orig_replace = gallery.os.replace
                        orig_copy = gallery._copy_file_cancellable
                        hook_state = {"archive_calls": 0, "exdev_injected": False, "local_edited": False}

                        def _archive_wrapper(*args: Any, **kwargs: Any) -> Path:
                            dst = orig_archive(*args, **kwargs)
                            hook_state["archive_calls"] += 1
                            if edit_window == "after_archive" and not hook_state["local_edited"]:
                                hook_state["local_edited"] = True
                                live_path.write_bytes(local_edit_bytes)
                            return dst

                        def _replace_wrapper(src: Any, dst: Any) -> None:
                            if (
                                edit_window == "during_exdev_copy"
                                and Path(dst) == live_path
                                and not hook_state["exdev_injected"]
                            ):
                                hook_state["exdev_injected"] = True
                                raise OSError(errno.EXDEV, "simulated cross-device link")
                            orig_replace(src, dst)

                        def _copy_wrapper(src: Path, dst: Path, cancel_ev: Any) -> None:
                            orig_copy(src, dst, cancel_ev)
                            if (
                                edit_window == "during_exdev_copy"
                                and hook_state["exdev_injected"]
                                and dst.parent == live_path.parent
                                and not hook_state["local_edited"]
                            ):
                                hook_state["local_edited"] = True
                                live_path.write_bytes(local_edit_bytes)

                        with (
                            mock.patch.object(service, "archive_drive_file_to_history", side_effect=_archive_wrapper),
                            mock.patch.object(gallery.os, "replace", side_effect=_replace_wrapper),
                            mock.patch.object(gallery, "_copy_file_cancellable", side_effect=_copy_wrapper),
                        ):
                            svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                            self.assertTrue(svc.run_next_job_sync())

                        self.assertEqual(hook_state["archive_calls"], 1)
                        self.assertTrue(hook_state["local_edited"])
                        if edit_window == "during_exdev_copy":
                            self.assertTrue(hook_state["exdev_injected"])

                        # Sync must fail/defer with conflict without overwriting the user's new local file,
                        # and must keep both the v1 archive snapshot and prior v0 archive intact.
                        self.assertEqual(live_path.read_bytes(), local_edit_bytes)
                        ledger = svc._get_ledger(aid)
                        self.assertTrue(ledger.has_failed_item(tid, "f1", "REPAIR_TARGET_EXISTS"))
                        row = ledger.get_synced_item(tid, "f1")
                        self.assertIsNotNone(row)
                        self.assertEqual(row.get("sha1"), v1_sha1)

                        hist_files = sorted(hist_dir.rglob("*.txt"))
                        self.assertEqual(len(hist_files), 2)
                        self.assertEqual(prior_hist_path.read_bytes(), prior_hist_bytes)
                        new_hist = [p for p in hist_files if p != prior_hist_path]
                        self.assertEqual(len(new_hist), 1)
                        self.assertEqual(new_hist[0].read_bytes(), v1_bytes)

                        leftover_tmps = list(live_path.parent.glob(".xmhub-micloud-*.tmp"))
                        self.assertEqual(leftover_tmps, [])
                    finally:
                        svc.close()

    def test_drive_service_scope_filter_verify_cloud_deleted_and_repair(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            data_dir = pool_mount / "u100" / "data"
            data_dir.mkdir(parents=True)
            state_dir = root / "state"
            sandbox = DataPoolSandbox(pool_mount, "u100", require_ready=True, require_mount=False)

            payload_keep = b"folder-work-file-bytes"
            sha_keep = hashlib.sha1(payload_keep).hexdigest()
            payload_root = b"root-file-bytes"
            sha_root = hashlib.sha1(payload_root).hexdigest()
            cloud_deleted = {"f_keep": False}

            class _FakeClient:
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
                                    {"id": "d_work", "parentId": "0", "type": "folder", "name": "工作", "status": "normal", "privacyStatus": "NORMAL"},
                                    {"id": "d_other", "parentId": "0", "type": "folder", "name": "其他", "status": "normal", "privacyStatus": "NORMAL"},
                                    {"id": "f_keep", "parentId": "d_work", "type": "file", "name": "keep.txt", "size": len(payload_keep), "sha1": sha_keep, "status": "normal", "privacyStatus": "NORMAL"},
                                    {"id": "f_skip", "parentId": "d_other", "type": "file", "name": "skip.txt", "size": 5, "sha1": hashlib.sha1(b"12345").hexdigest(), "status": "normal", "privacyStatus": "NORMAL"},
                                    {"id": "f_root", "parentId": "0", "type": "file", "name": "root.txt", "size": len(payload_root), "sha1": sha_root, "status": "normal", "privacyStatus": "NORMAL"},
                                ],
                            },
                        }
                    if "/drive/v2/user/files/download" in path:
                        if "f_keep" in path and cloud_deleted["f_keep"]:
                            return 200, {"code": 20001, "data": {}}
                        if "f_keep" in path:
                            return 200, {"code": 0, "data": {"downLoads": [{"kss": {"secure_key": "", "blocks": [{"sha1": sha_keep, "urls": ["https://example.invalid/keep"]}]}}]}}
                        return 200, {"code": 0, "data": {"downLoads": [{"kss": {"secure_key": "", "blocks": [{"sha1": sha_root, "urls": ["https://example.invalid/root"]}]}}]}}
                    return 404, {"code": 404}

                def open_download_stream(self, url: str, **_kw: Any) -> Any:
                    import io

                    return io.BytesIO(payload_keep if url.endswith("/keep") else payload_root)

            svc = service.MiCloudBackupService(
                state_dir,
                sandbox,
                client_factory=lambda _s, _cb: _FakeClient(),  # type: ignore[arg-type,return-value]
                start_scheduler=False,
                start_realtime=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = "acct_drv2"
                svc._accounts_meta[aid] = {"userId": "100", "nickname": "Test2", "status": "ok"}
                svc._sessions[aid] = {"userId": "100", "deviceId": "dev2", "cloudCookies": {"serviceToken": "tok"}}
                saved = svc.save_task(
                    {
                        "name": "指定文件夹云盘",
                        "accountId": aid,
                        "taskType": "drive",
                        "targetDir": "/nas/pool0/u100/data/drv2",
                        "driveScope": "selected",
                        "selectedDriveFolderIds": ["d_work"],
                        "includeDriveRootFiles": True,
                        "driveSyncMode": "smart",
                        "schedule": "manual",
                    }
                )
                tid = saved["task"]["id"]
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertTrue((data_dir / "drv2" / "工作" / "keep.txt").is_file())
                self.assertTrue((data_dir / "drv2" / "root.txt").is_file())
                self.assertFalse((data_dir / "drv2" / "其他" / "skip.txt").exists())

                # Remove root.txt locally and repair via redownload
                (data_dir / "drv2" / "root.txt").unlink()
                # Remove keep.txt locally and mark deleted on cloud -> verify auto-prunes it
                (data_dir / "drv2" / "工作" / "keep.txt").unlink()
                cloud_deleted["f_keep"] = True

                svc.enqueue_verify(tid, verify_mode="quick")
                self.assertTrue(svc.run_next_job_sync())
                rep = svc.get_verify_report(tid)["report"]
                self.assertEqual(rep["prunedDeletedCount"], 1)
                self.assertEqual(rep["missingCount"], 1)
                self.assertEqual(rep["items"][0]["itemId"], "f_root")

                svc.enqueue_repair(tid, [{"itemId": "f_root", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual((data_dir / "drv2" / "root.txt").read_bytes(), payload_root)

                # Changing scope resets cursor
                upd = svc.save_task(
                    {
                        "id": tid,
                        "name": "指定文件夹云盘",
                        "accountId": aid,
                        "taskType": "drive",
                        "targetDir": "/nas/pool0/u100/data/drv2",
                        "driveScope": "all",
                        "driveSyncMode": "smart",
                        "schedule": "manual",
                    }
                )
                self.assertTrue(upd["cursorReset"])
            finally:
                svc.close()


if __name__ == "__main__":
    unittest.main()

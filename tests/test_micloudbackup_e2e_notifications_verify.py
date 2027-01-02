"""End-to-end tests for MiCloudBackup notifications, media filters, and verification."""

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


class MiCloudBackupE2ENotificationsVerifyTest(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        _setup_fast_sqlite_ledgers(self)

    def test_notifications_media_filter_presets_and_xmp_sidecar(self) -> None:
        import xml.etree.ElementTree as ET

        # 1. All 5 controlled dir presets
        dt_ms = int(datetime(2026, 5, 17, 12, 30, 0).astimezone().timestamp() * 1000)
        self.assertEqual(paths.compute_target_rel_path("album_flat", "相机", "a.jpg", dt_ms), ("相机", "a.jpg"))
        self.assertEqual(paths.compute_target_rel_path("album_ym", "相机", "a.jpg", dt_ms), ("相机", "2026", "05", "a.jpg"))
        self.assertEqual(paths.compute_target_rel_path("ym_flat", "相机", "a.jpg", dt_ms), ("2026", "05", "a.jpg"))
        self.assertEqual(paths.compute_target_rel_path("ym_album", "相机", "a.jpg", dt_ms), ("2026", "05", "相机", "a.jpg"))
        self.assertEqual(paths.compute_target_rel_path("album_ym_dash", "相机", "a.jpg", dt_ms), ("相机", "2026-05", "a.jpg"))

        # 2. XMP sidecar XML safety and fields
        xmp_bytes = xmp.render_xmp_sidecar(
            {
                "dateTaken": dt_ms,
                "exifInfo": {
                    "make": "Xiaomi",
                    "model": "14 Ultra & <Pro>\x01",
                    "orientation": 6,
                    "imageWidth": 4096,
                    "imageLength": 3072,
                    "focalLength": "23/1",
                    "exposureTime": "1/100",
                    "ISOSpeedRatings": 200,
                    "GPSLatitude": "39/1,54/1,12/1",
                    "GPSLatitudeRef": "N",
                    "GPSLongitude": 116.4074,
                    "GPSLongitudeRef": "E",
                },
                "geoInfo": {"address": "北京市朝阳区"},
            },
            album_name="旅行 & 风景",
        )
        root_xml = ET.fromstring(xmp_bytes)
        self.assertIn(b"39,54.2000N", xmp_bytes)
        self.assertIn(b"116,24.4440E", xmp_bytes)
        self.assertIn("旅行 &amp; 风景".encode("utf-8"), xmp_bytes)
        self.assertNotIn(b"\x01", xmp_bytes)
        self.assertIsNotNone(root_xml)
        subject_texts = [el.text for el in root_xml.iter() if el.tag.endswith("}li") and el.text]
        self.assertIn("旅行 & 风景", subject_texts)

        # 3. End-to-end service test: notifications, mediaFilter cursor reset, XMP sidecar
        class _FakeNotifier:
            def __init__(self) -> None:
                self.events: list[tuple[str, str, dict[str, Any]]] = []

            def upsert(self, nid: str, **kw: Any) -> int:
                self.events.append(("upsert", nid, kw))
                return len(self.events)

            def remove(self, nid: str) -> int:
                self.events.append(("remove", nid, {}))
                return len(self.events)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            app_key_b64 = e2ee.b64u_encode(os.urandom(32))
            img_bytes = b"image-payload-xmp"
            vid_bytes = b"video-payload-filter"
            media_store = {
                "f_img": {
                    "item": {
                        "id": "f_img",
                        "groupId": "1",
                        "type": "image",
                        "mimeType": "image/jpeg",
                        "fileName": "shot.jpg",
                        "size": len(img_bytes),
                        "sha1": hashlib.sha1(img_bytes).hexdigest(),
                        "dateTaken": dt_ms,
                        "exifInfo": {"model": "Xiaomi 14"},
                    },
                    "wire_blocks": [img_bytes],
                    "storage": {"kss": {"blocks": [{"sha1": hashlib.sha1(img_bytes).hexdigest(), "urls": ["mock://f_img/0"], "size": len(img_bytes)}]}},
                },
                "f_vid": {
                    "item": {
                        "id": "f_vid",
                        "groupId": "1",
                        "type": "video",
                        "mimeType": "video/mp4",
                        "fileName": "clip.mp4",
                        "size": len(vid_bytes),
                        "sha1": hashlib.sha1(vid_bytes).hexdigest(),
                        "dateTaken": dt_ms,
                    },
                    "wire_blocks": [vid_bytes],
                    "storage": {"kss": {"blocks": [{"sha1": hashlib.sha1(vid_bytes).hexdigest(), "urls": ["mock://f_vid/0"], "size": len(vid_bytes)}]}},
                },
            }
            notifier = _FakeNotifier()
            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda s, cb: _FakeMiCloudClient(s, cb, app_key_b64, media_store),
                start_scheduler=False,
                retry_backoff_sec=0.0,
                notification_reporter=notifier,
            )
            try:
                aid = svc.import_credentials({"userId": "123456789", "passToken": "pt"})["account"]["accountId"]
                saved = svc.save_task({
                    "name": "仅图片XMP",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/Mi",
                    "selectedAlbumIds": ["1"],
                    "dirPreset": "ym_album",
                    "mediaFilter": "image",
                    "xmpSidecar": True,
                    "schedule": "manual",
                })
                tid = saved["task"]["id"]
                self.assertFalse(saved["cursorReset"])
                svc.enqueue_task(tid, trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())

                # Only image synced + sidecar written preserving extension + original bytes untouched.
                img_path = pool_mount / "u10001" / "data" / "Mi" / "2026" / "05" / "相机" / "shot.jpg"
                xmp_path = img_path.with_name("shot.jpg.xmp")
                vid_path = img_path.with_name("clip.mp4")
                self.assertTrue(img_path.is_file())
                self.assertEqual(img_path.read_bytes(), img_bytes)
                self.assertTrue(xmp_path.is_file())
                self.assertFalse(vid_path.exists())
                # Manual succeeded emits succeeded notification.
                self.assertTrue(any(ev == "upsert" and kw.get("status") == "succeeded" for ev, _, kw in notifier.events))

                # Scheduled no-op run must remove notification silently.
                notifier.events.clear()
                svc.enqueue_task(tid, trigger_type="schedule")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(notifier.events[-1][0], "remove")

                # Expanding mediaFilter image -> all MUST reset cursors and backfill video only.
                upd = svc.save_task({
                    "id": tid,
                    "name": "仅图片XMP",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/Mi",
                    "selectedAlbumIds": ["1"],
                    "dirPreset": "ym_album",
                    "mediaFilter": "all",
                    "xmpSidecar": True,
                    "schedule": "manual",
                })
                self.assertTrue(upd["cursorReset"])
                svc.enqueue_task(tid, trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertTrue(vid_path.is_file())
                self.assertTrue(vid_path.with_name("clip.mp4.xmp").is_file())
                run = svc.list_runs(task_id=tid, limit=1)[0]
                self.assertEqual(run["downloadedCount"], 1)
                self.assertEqual(run["skippedCount"], 1)

                # Narrowing all -> image must NOT reset cursors.
                narrow = svc.save_task({
                    "id": tid,
                    "name": "仅图片XMP",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/Mi",
                    "selectedAlbumIds": ["1"],
                    "dirPreset": "ym_album",
                    "mediaFilter": "image",
                    "xmpSidecar": True,
                    "schedule": "manual",
                })
                self.assertFalse(narrow["cursorReset"])

                # Queued cancel must remove queued notification.
                notifier.events.clear()
                svc.enqueue_task(tid, trigger_type="manual")
                svc.stop_task(tid)
                self.assertEqual(notifier.events[-1][0], "remove")

                # Manual stop terminal state must remove notification instead of reporting `interrupted`.
                notifier.events.clear()
                svc._notify_terminal(
                    tid,
                    "仅图片XMP",
                    "sync",
                    "manual",
                    status="cancelled",
                    downloaded=0,
                    failed=0,
                    message="任务已停止：已完成 0，跳过 2",
                )
                self.assertEqual(notifier.events[-1][0], "remove")
                self.assertFalse(
                    any(ev == "upsert" and kw.get("status") == "interrupted" for ev, _, kw in notifier.events)
                )
            finally:
                svc.close()

    def test_notification_labels_match_all_seven_task_types(self) -> None:
        expected_titles = {
            "gallery": "云相册备份：演示任务",
            "recorder": "云录音备份：演示任务",
            "drive": "云盘备份：演示任务",
            "note": "云笔记备份：演示任务",
            "contact": "通讯录备份：演示任务",
            "sms": "短信备份：演示任务",
            "calllog": "通话记录备份：演示任务",
            "unknown_type": "小米云备份：演示任务",
        }
        expected_scans = {
            "gallery": "正在扫描云端相册",
            "recorder": "正在扫描云端录音",
            "drive": "正在扫描云盘目录树",
            "note": "正在扫描云笔记与待办",
            "contact": "正在拉取云端通讯录",
            "sms": "正在扫描云端短信",
            "calllog": "正在拉取云端通话记录",
            "unknown_type": "正在扫描云端数据",
        }
        for ttype, exp_title in expected_titles.items():
            self.assertEqual(service.MiCloudBackupService._notif_title("演示任务", "sync", ttype), exp_title)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)

            class _RecordingNotifier:
                def __init__(self) -> None:
                    self.events: list[tuple[str, str, dict[str, Any]]] = []

                def upsert(self, nid: str, **kwargs: Any) -> None:
                    self.events.append(("upsert", nid, kwargs))

                def remove(self, nid: str) -> None:
                    self.events.append(("remove", nid, {}))

                def close(self, timeout: float = 0.0) -> None:
                    pass

            notifier = _RecordingNotifier()
            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                start_scheduler=False,
                retry_backoff_sec=0.0,
                notification_reporter=notifier,
                start_realtime=False,
            )
            try:
                for ttype, exp_scan in expected_scans.items():
                    with self.subTest(task_type=ttype):
                        notifier.events.clear()
                        svc._active_job = {
                            "taskId": f"t_{ttype}",
                            "taskName": "演示任务",
                            "taskType": ttype,
                            "mode": "sync",
                            "progress": {"phase": "preparing"},
                        }
                        svc._update_progress(phase="scanning", processed=0, totalItems=None, percent=None)
                        self.assertEqual(len(notifier.events), 1)
                        ev, _nid, kw = notifier.events[0]
                        self.assertEqual(ev, "upsert")
                        self.assertEqual(kw["title"], expected_titles[ttype])
                        self.assertEqual(kw["stage"], exp_scan)
                        self.assertEqual(kw["detail"], exp_scan)
                        if ttype != "gallery":
                            for field in ("title", "stage", "detail"):
                                self.assertNotIn("云相册", kw[field])
                                self.assertNotIn("云端相册", kw[field])
            finally:
                svc._active_job = None
                svc.close()

    def test_verify_quick_deep_and_controlled_repair_actions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            app_key_b64 = e2ee.b64u_encode(os.urandom(32))

            p_ok = b"ok-content-12345"
            p_miss = b"missing-content-67890"
            p_corrupt = os.urandom(80 * 1024)  # >= 64 KiB
            p_edited = b"E" * (70 * 1024)
            p_deleted = b"cloud-gone-content"
            media_store = {}
            for iid, fname, data in (
                ("v_ok", "ok.jpg", p_ok),
                ("v_miss", "miss.jpg", p_miss),
                ("v_corrupt", "corrupt.jpg", p_corrupt),
                ("v_edited", "edited.jpg", p_edited),
                ("v_gone", "gone.jpg", p_deleted),
            ):
                sha = hashlib.sha1(data).hexdigest()
                media_store[iid] = {
                    "item": {
                        "id": iid,
                        "groupId": "1",
                        "type": "image",
                        "mimeType": "image/jpeg",
                        "fileName": fname,
                        "size": len(data),
                        "sha1": sha,
                        "dateTaken": 1700000000000,
                    },
                    "wire_blocks": [data],
                    "storage": {"kss": {"blocks": [{"sha1": sha, "urls": [f"mock://{iid}/0"], "size": len(data)}]}},
                }

            cloud_deleted: set[str] = set()

            class _RepairFakeClient(_FakeMiCloudClient):
                def get_json(self, path_and_query: str, *, timeout: float = 30.0, retry_auth: bool = True):
                    parsed = urllib.parse.urlsplit(path_and_query)
                    q = urllib.parse.parse_qs(parsed.query)
                    if parsed.path.endswith("/storage"):
                        iid = q.get("id", [""])[0]
                        if iid in cloud_deleted:
                            return 200, {"code": 50050, "result": "error"}
                    return super().get_json(path_and_query, timeout=timeout, retry_auth=retry_auth)

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda s, cb: _RepairFakeClient(s, cb, app_key_b64, media_store),
                start_scheduler=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = svc.import_credentials({"userId": "123456789", "passToken": "pt"})["account"]["accountId"]
                tid = svc.save_task({
                    "name": "校验测试",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/Mi",
                    "selectedAlbumIds": ["1"],
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })["task"]["id"]
                svc.enqueue_task(tid)
                self.assertTrue(svc.run_next_job_sync())

                alb_dir = pool_mount / "u10001" / "data" / "Mi" / "相机"
                (alb_dir / "miss.jpg").unlink()
                (alb_dir / "corrupt.jpg").write_bytes(b"short")  # < 50% of 80 KiB -> suspectedCorrupted
                (alb_dir / "edited.jpg").write_bytes(b"X" * len(p_edited))  # same size, different bytes!
                (alb_dir / "gone.jpg").unlink()
                cloud_deleted.add("v_gone")

                # Quick verify detects missing + corrupt, and auto-prunes doubly-deleted v_gone via cloud probe.
                svc.enqueue_verify(tid, verify_mode="quick")
                self.assertTrue(svc.run_next_job_sync())
                qrep = svc.get_verify_report(tid)["report"]
                self.assertEqual(qrep["missingCount"], 1)
                self.assertEqual(qrep["prunedDeletedCount"], 1)
                self.assertEqual(qrep["totalChecked"], 4)
                self.assertEqual(qrep["mismatchCount"], 1)
                self.assertEqual(qrep["suspectedCorruptedCount"], 1)
                by_id = {it["itemId"]: it for it in qrep["items"]}
                self.assertNotIn("v_gone", by_id)
                self.assertIsNone(svc._get_ledger(aid).get_synced_item(tid, "v_gone"))
                self.assertEqual(by_id["v_corrupt"]["defaultAction"], "overwrite")
                self.assertTrue(by_id["v_corrupt"]["suspectedCorrupted"])
                self.assertEqual(by_id["v_miss"]["defaultAction"], "redownload")

                # Deep verify also catches same-size SHA-1 mismatch (not suspected corrupted -> default skip).
                svc.enqueue_verify(tid, verify_mode="deep")
                self.assertTrue(svc.run_next_job_sync())
                drep = svc.get_verify_report(tid)["report"]
                self.assertEqual(drep["mismatchCount"], 2)
                by_id = {it["itemId"]: it for it in drep["items"]}
                self.assertEqual(by_id["v_edited"]["status"], "sha1_mismatch")
                self.assertFalse(by_id["v_edited"]["suspectedCorrupted"])
                self.assertEqual(by_id["v_edited"]["defaultAction"], "skip")

                # Repair: redownload miss, overwrite corrupt, copy edited (keeps original!).
                svc.enqueue_repair(
                    tid,
                    [
                        {"itemId": "v_miss", "action": "redownload"},
                        {"itemId": "v_corrupt", "action": "overwrite"},
                        {"itemId": "v_edited", "action": "copy"},
                    ],
                )
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual((alb_dir / "miss.jpg").read_bytes(), p_miss)
                self.assertEqual((alb_dir / "corrupt.jpg").read_bytes(), p_corrupt)
                # Original edited.jpg MUST remain untouched while cloud copy exists alongside.
                self.assertEqual((alb_dir / "edited.jpg").read_bytes(), b"X" * len(p_edited))
                copies = list(alb_dir.glob("edited_cloud_*.jpg"))
                self.assertEqual(len(copies), 1)
                self.assertEqual(copies[0].read_bytes(), p_edited)

                after = svc.get_verify_report(tid)["report"]
                self.assertEqual(after["items"], [])
                self.assertEqual(after["missingCount"], 0)
                self.assertEqual(after["mismatchCount"], 0)

                # Cloud-deleted file whose local file still exists: keep local, mark cloudDeleted, allow offline forget.
                ledger = svc._get_ledger(aid)
                (alb_dir / "corrupt.jpg").write_bytes(b"user-local-modified-bytes")
                cloud_deleted.add("v_corrupt")
                svc.enqueue_verify(tid, verify_mode="quick")
                self.assertTrue(svc.run_next_job_sync())
                svc.enqueue_repair(tid, [{"itemId": "v_corrupt", "action": "overwrite"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertTrue((alb_dir / "corrupt.jpg").is_file())
                self.assertEqual((alb_dir / "corrupt.jpg").read_bytes(), b"user-local-modified-bytes")
                kept_rep = svc.get_verify_report(tid)["report"]
                self.assertEqual(len(kept_rep["items"]), 1)
                self.assertTrue(kept_rep["items"][0]["cloudDeleted"])
                self.assertTrue(ledger.get_synced_item(tid, "v_corrupt")["cloudDeleted"])
                # Forget removes ledger + report entry without touching local file (and runs offline).
                svc.enqueue_repair(tid, [{"itemId": "v_corrupt", "action": "forget"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertIsNone(ledger.get_synced_item(tid, "v_corrupt"))
                self.assertTrue((alb_dir / "corrupt.jpg").is_file())
                forget_rep = svc.get_verify_report(tid)["report"]
                self.assertEqual(forget_rep["items"], [])
                self.assertEqual(forget_rep["prunedDeletedCount"], 1)

                # Offline/capped verify + repair(50050) on missing local file auto-prunes instead of sticking.
                (alb_dir / "miss.jpg").unlink()
                cloud_deleted.add("v_miss")
                stats_off = {"downloaded": 0, "skipped": 0, "failed": 0, "bytes": 0}
                svc._run_verify_body(
                    task=dict(svc._tasks[tid]),
                    ledger=ledger,
                    verify_mode="quick",
                    cancel_event=threading.Event(),
                    stats=stats_off,
                    client_getter=None,
                    max_cloud_probes=0,
                )
                off_rep = svc.get_verify_report(tid)["report"]
                self.assertEqual(off_rep["missingCount"], 1)
                svc.enqueue_repair(tid, [{"itemId": "v_miss", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertIsNone(ledger.get_synced_item(tid, "v_miss"))
                self.assertEqual(svc.get_verify_report(tid)["report"]["items"], [])
                self.assertEqual(svc.get_verify_report(tid)["report"]["prunedDeletedCount"], 1)

                # Sync delta marks cloud_deleted=1 (keeps local file); restore resets to 0; offline verify prunes doubly-deleted.
                ledger.mark_items_cloud_deleted(tid, ["v_ok"], deleted=True)
                self.assertTrue(ledger.get_synced_item(tid, "v_ok")["cloudDeleted"])
                ledger.mark_items_cloud_deleted(tid, ["v_ok"], deleted=False)
                self.assertFalse(ledger.get_synced_item(tid, "v_ok")["cloudDeleted"])
                ledger.mark_items_cloud_deleted(tid, ["v_ok"], deleted=True)
                (alb_dir / "ok.jpg").unlink()
                svc._run_verify_body(
                    task=dict(svc._tasks[tid]),
                    ledger=ledger,
                    verify_mode="quick",
                    cancel_event=threading.Event(),
                    stats={"downloaded": 0, "skipped": 0, "failed": 0, "bytes": 0},
                    client_getter=None,
                    max_cloud_probes=0,
                )
                self.assertIsNone(ledger.get_synced_item(tid, "v_ok"))
                self.assertEqual(svc.get_verify_report(tid)["report"]["prunedDeletedCount"], 1)
                self.assertEqual(svc.get_verify_report(tid)["report"]["missingCount"], 0)
            finally:
                svc.close()

    def test_nested_dir_delete_and_active_tmp_protection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            parent_dir = pool_mount / "u10001" / "data" / "Backup"
            child_dir = parent_dir / "Videos"
            child_staging = child_dir / gallery.TEMP_STAGING_DIR_NAME
            child_staging.mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            app_key_b64 = e2ee.b64u_encode(os.urandom(32))

            child_part = child_staging / "vid_b.b0.part"
            child_dl = child_staging / "vid_b.b1.downloading"
            child_part.write_bytes(b"part-bytes")
            child_dl.write_bytes(b"dl-bytes")

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda s, cb: _FakeMiCloudClient(s, cb, app_key_b64, {}),
                start_scheduler=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = svc.import_credentials({"userId": "123456789", "passToken": "pt"})["account"]["accountId"]
                # Creating a new task over an already non-empty folder is rejected.
                with self.assertRaises(service.MiCloudError) as ctx_ne:
                    svc.save_task({
                        "name": "父目录任务",
                        "accountId": aid,
                        "targetDir": "/nas/pool0/u10001/data/Backup",
                        "selectedAlbumIds": ["1"],
                        "dirPreset": "album_flat",
                        "schedule": "manual",
                    })
                self.assertEqual(ctx_ne.exception.code, "TASK_DIR_NOT_EMPTY")
                # Inject legacy nested configs directly to verify delete_task still protects child staging.
                tid_a = "task_legacy_parent"
                tid_b = "task_legacy_child"
                with svc._lock:
                    svc._tasks[tid_a] = {
                        "id": tid_a,
                        "name": "父目录任务",
                        "accountId": aid,
                        "taskType": "gallery",
                        "targetDir": "/nas/pool0/u10001/data/Backup",
                        "selectedAlbumIds": ["1"],
                        "selectedSharedAlbumIds": [],
                        "dirPreset": "album_flat",
                        "schedule": "manual",
                        "enabled": True,
                    }
                    svc._tasks[tid_b] = {
                        "id": tid_b,
                        "name": "子目录任务",
                        "accountId": aid,
                        "taskType": "gallery",
                        "targetDir": "/nas/pool0/u10001/data/Backup/Videos",
                        "selectedAlbumIds": ["2"],
                        "selectedSharedAlbumIds": [],
                        "dirPreset": "album_flat",
                        "schedule": "manual",
                        "enabled": True,
                    }
                    svc._save_config_locked()

                # Deleting parent-dir task A MUST NOT wipe child-dir task B staging files.
                svc.delete_task(tid_a)
                self.assertTrue(child_part.is_file())
                self.assertTrue(child_dl.is_file())

                # Targeted purge_staging_parts(item_ids=...) defaults to keeping active tmp files.
                foo_part = child_staging / "foo.b0.part"
                foo_dl = child_staging / "foo.b0.downloading"
                foo_merged = child_staging / "foo.merged.tmp"
                foo_part.write_bytes(b"p")
                foo_dl.write_bytes(b"d")
                foo_merged.write_bytes(b"m")
                removed = gallery.purge_staging_parts(child_dir, item_ids={"foo"})
                self.assertEqual(removed, 1)
                self.assertFalse(foo_part.exists())
                self.assertTrue(foo_dl.is_file())
                self.assertTrue(foo_merged.is_file())
            finally:
                svc.close()


if __name__ == "__main__":
    unittest.main()

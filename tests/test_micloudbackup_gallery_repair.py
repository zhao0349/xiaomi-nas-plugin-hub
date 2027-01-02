"""Gallery verify, repair, nested directory deletion, redownload, XMP, and symlink guard tests."""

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




class MiCloudBackupGalleryRepairTest(MiCloudTestCase):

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

    def test_repair_interrupted_writeback_and_truncated_counts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            app_key_b64 = e2ee.b64u_encode(os.urandom(32))

            p1 = b"item-one-payload"
            p2 = b"item-two-payload"
            media_store = {}
            for iid, fname, data in (("r1", "r1.jpg", p1), ("r2", "r2.jpg", p2)):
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

            cancel_ev = threading.Event()
            cancel_armed = False

            class _CancelOnSecondClient(_FakeMiCloudClient):
                def open_download_stream(self, url: str, timeout: float = 90.0):
                    if cancel_armed and "mock://r2/" in url:
                        cancel_ev.set()
                    return super().open_download_stream(url, timeout=timeout)

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda s, cb: _CancelOnSecondClient(s, cb, app_key_b64, media_store),
                start_scheduler=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = svc.import_credentials({"userId": "123456789", "passToken": "pt"})["account"]["accountId"]
                tid = svc.save_task({
                    "name": "中断回写",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/Mi",
                    "selectedAlbumIds": ["1"],
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })["task"]["id"]
                svc.enqueue_task(tid)
                self.assertTrue(svc.run_next_job_sync())

                alb_dir = pool_mount / "u10001" / "data" / "Mi" / "相机"
                (alb_dir / "r1.jpg").unlink()
                (alb_dir / "r2.jpg").unlink()
                svc.enqueue_verify(tid, verify_mode="quick")
                self.assertTrue(svc.run_next_job_sync())

                task = dict(svc._tasks[tid])
                ledger = svc._get_ledger(aid)
                client = svc._get_client(aid)
                stats = {"downloaded": 0, "skipped": 0, "failed": 0, "bytes": 0}
                cancel_armed = True
                with self.assertRaises(gallery.TaskCancelledError):
                    svc._run_repair_body(
                        task=task,
                        client=client,
                        ledger=ledger,
                        gallery_keys=svc._gallery_key_map(aid),
                        album_names={"1": "相机"},
                        actions=[
                            {"itemId": "r1", "action": "redownload"},
                            {"itemId": "r2", "action": "redownload"},
                        ],
                        cancel_event=cancel_ev,
                        stats=stats,
                    )
                # Item r1 MUST already be removed from verify_reports while r2 remains.
                rep_after_cancel = svc.get_verify_report(tid)["report"]
                self.assertEqual([it["itemId"] for it in rep_after_cancel["items"]], ["r2"])
                self.assertTrue((alb_dir / "r1.jpg").is_file())

                # Truncated report: repairing 1 missing item must adjust counts incrementally.
                trunc_report = {
                    "taskId": tid,
                    "mode": "quick",
                    "status": "succeeded",
                    "checkedAt": int(time.time()),
                    "totalChecked": 5000,
                    "okCount": 2000,
                    "missingCount": 3000,
                    "mismatchCount": 0,
                    "suspectedCorruptedCount": 0,
                    "unreadableCount": 0,
                    "truncated": True,
                    "items": [
                        {
                            "itemId": "r2",
                            "albumId": "1",
                            "isShared": False,
                            "fileName": "r2.jpg",
                            "relPath": "相机/r2.jpg",
                            "logicalPath": "/nas/pool0/u10001/data/Mi/相机/r2.jpg",
                            "status": "missing",
                            "expectedSize": len(p2),
                            "actualSize": None,
                            "suspectedCorrupted": False,
                            "defaultAction": "redownload",
                        },
                        {
                            "itemId": "r_other",
                            "albumId": "1",
                            "isShared": False,
                            "fileName": "other.jpg",
                            "relPath": "相机/other.jpg",
                            "logicalPath": "/nas/pool0/u10001/data/Mi/相机/other.jpg",
                            "status": "missing",
                            "expectedSize": 1024,
                            "actualSize": None,
                            "suspectedCorrupted": False,
                            "defaultAction": "redownload",
                        },
                    ],
                }
                ledger.save_verify_report(tid, trunc_report)
                svc.enqueue_repair(tid, [{"itemId": "r2", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                trunc_after = svc.get_verify_report(tid)["report"]
                self.assertTrue(trunc_after["truncated"])
                self.assertEqual(trunc_after["missingCount"], 2999)
                self.assertEqual(trunc_after["okCount"], 2001)
                self.assertEqual([it["itemId"] for it in trunc_after["items"]], ["r_other"])
            finally:
                svc.close()

    def test_redownload_no_overwrite_and_xmp_resilience_and_preserve(self) -> None:
        # 1. NaN/Inf EXIF values and overflowing timestamp must not crash XMP rendering.
        weird_item = {
            "dateTaken": 1e20,
            "exifInfo": {
                "make": "Xiaomi",
                "orientation": "NaN",
                "imageWidth": "inf",
                "ISOSpeedRatings": "-inf",
                "GPSLatitude": "NaN",
                "GPSLongitude": "inf",
            },
        }
        rendered = xmp.render_xmp_sidecar(weird_item, album_name="测试")
        self.assertIn(b"<x:xmpmeta", rendered)
        self.assertNotIn(b"exif:DateTimeOriginal", rendered)
        self.assertNotIn(b"exif:GPSLatitude", rendered)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            app_key_b64 = e2ee.b64u_encode(os.urandom(32))

            # 2. write_xmp_sidecar must refuse symlink targets.
            dummy_media = pool_mount / "u10001" / "data" / "sym_test.jpg"
            dummy_media.write_bytes(b"img")
            with mock.patch.object(Path, "is_symlink", return_value=True):
                with self.assertRaises(OSError):
                    xmp.write_xmp_sidecar(dummy_media, {"dateTaken": 1700000000000})

            # 3. Normal sync writes rich XMP, bad XMP metadata does not break sync,
            #    repair(overwrite) preserves rich XMP, and repair(redownload) refuses overwrite.
            rich_bytes = b"rich-photo-bytes"
            bad_xmp_bytes = b"bad-xmp-photo-bytes"
            media_store = {
                "x1": {
                    "item": {
                        "id": "x1",
                        "groupId": "1",
                        "type": "image",
                        "mimeType": "image/jpeg",
                        "fileName": "rich.jpg",
                        "size": len(rich_bytes),
                        "sha1": hashlib.sha1(rich_bytes).hexdigest(),
                        "dateTaken": 1700000000000,
                        "exifInfo": {
                            "make": "Xiaomi",
                            "model": "14 Ultra",
                            "GPSLatitude": 39.9042,
                            "GPSLatitudeRef": "N",
                            "GPSLongitude": 116.4074,
                            "GPSLongitudeRef": "E",
                        },
                        "geoInfo": {"address": "北京市"},
                    },
                    "wire_blocks": [rich_bytes],
                    "storage": {"kss": {"blocks": [{"sha1": hashlib.sha1(rich_bytes).hexdigest(), "urls": ["mock://x1/0"], "size": len(rich_bytes)}]}},
                },
                "x2": {
                    "item": {
                        "id": "x2",
                        "groupId": "1",
                        "type": "image",
                        "mimeType": "image/jpeg",
                        "fileName": "weird.jpg",
                        "size": len(bad_xmp_bytes),
                        "sha1": hashlib.sha1(bad_xmp_bytes).hexdigest(),
                        "dateTaken": 1e20,
                        "exifInfo": {"orientation": "NaN", "GPSLatitude": "inf"},
                    },
                    "wire_blocks": [bad_xmp_bytes],
                    "storage": {"kss": {"blocks": [{"sha1": hashlib.sha1(bad_xmp_bytes).hexdigest(), "urls": ["mock://x2/0"], "size": len(bad_xmp_bytes)}]}},
                },
            }

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda s, cb: _FakeMiCloudClient(s, cb, app_key_b64, media_store),
                start_scheduler=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = svc.import_credentials({"userId": "123456789", "passToken": "pt"})["account"]["accountId"]
                tid = svc.save_task({
                    "name": "XMP保护测试",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/Mi",
                    "selectedAlbumIds": ["1"],
                    "dirPreset": "album_flat",
                    "xmpSidecar": True,
                    "schedule": "manual",
                })["task"]["id"]
                svc.enqueue_task(tid)
                self.assertTrue(svc.run_next_job_sync())

                alb_dir = pool_mount / "u10001" / "data" / "Mi" / "相机"
                rich_path = alb_dir / "rich.jpg"
                rich_xmp_path = alb_dir / "rich.jpg.xmp"
                weird_path = alb_dir / "weird.jpg"
                self.assertTrue(rich_path.is_file())
                self.assertTrue(weird_path.is_file())
                orig_xmp = rich_xmp_path.read_bytes()
                self.assertIn(b"14 Ultra", orig_xmp)
                self.assertIn(b"exif:GPSLatitude", orig_xmp)

                # Overwrite repair MUST restore media while preserving existing rich XMP.
                rich_path.write_bytes(b"corrupted-local")
                svc.enqueue_repair(tid, [{"itemId": "x1", "action": "overwrite"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(rich_path.read_bytes(), rich_bytes)
                self.assertEqual(rich_xmp_path.read_bytes(), orig_xmp)

                # Redownload repair MUST refuse to overwrite an existing different-content file,
                # MUST NOT pollute failed_items, and MUST write error back to verify_reports.
                user_edit = b"user-local-different-content"
                weird_path.write_bytes(user_edit)
                svc.enqueue_verify(tid, verify_mode="deep")
                self.assertTrue(svc.run_next_job_sync())
                svc.enqueue_repair(tid, [{"itemId": "x2", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(weird_path.read_bytes(), user_edit)
                self.assertEqual(svc.list_failed_items(tid)["items"], [])
                self.assertEqual(svc._get_ledger(aid).count_failed(tid), 0)
                rep = svc.get_verify_report(tid)["report"]
                rep_by_id = {it["itemId"]: it for it in rep["items"]}
                self.assertIn("REPAIR_TARGET_EXISTS", rep_by_id["x2"].get("error", ""))

                # Network 503 during repair MUST also keep failed_items empty and record verify_reports.items[].error.
                orig_open = svc._get_client(aid).open_download_stream
                with mock.patch.object(
                    svc._get_client(aid),
                    "open_download_stream",
                    side_effect=lambda url, timeout=90.0: (
                        _make_fake_response(b"", status=503) if "mock://x2/" in url else orig_open(url, timeout=timeout)
                    ),
                ):
                    svc.enqueue_repair(tid, [{"itemId": "x2", "action": "overwrite"}])
                    self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc._get_ledger(aid).count_failed(tid), 0)
                rep2 = svc.get_verify_report(tid)["report"]
                rep2_by_id = {it["itemId"]: it for it in rep2["items"]}
                self.assertIn("HTTP 503", rep2_by_id["x2"].get("error", ""))
            finally:
                svc.close()

    def test_staging_dir_and_temp_file_symlink_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            dest = pool_mount / "u10001" / "data" / "Mi"
            dest.mkdir(parents=True)
            external_dir = root / "outside"
            external_dir.mkdir(parents=True)
            external_file = external_dir / "victim.txt"
            external_file.write_bytes(b"do-not-touch")
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            app_key_b64 = e2ee.b64u_encode(os.urandom(32))
            plain = b"hello-safe-staging"
            sha = hashlib.sha1(plain).hexdigest()
            item = {
                "id": "sym_item_1",
                "groupId": "1",
                "type": "image",
                "mimeType": "image/jpeg",
                "fileName": "safe.jpg",
                "size": len(plain),
                "sha1": sha,
                "dateTaken": 1700000000000,
            }
            media_store = {
                "sym_item_1": {
                    "item": item,
                    "wire_blocks": [plain],
                    "storage": {"kss": {"blocks": [{"sha1": sha, "urls": ["mock://sym_item_1/0"], "size": len(plain)}]}},
                }
            }
            client = _FakeMiCloudClient({"userId": "123456789"}, lambda _: None, app_key_b64, media_store)

            # Scenario A: `.xmhub-micloud-tmp` is a symlink pointing outside the sandbox.
            staging = dest / gallery.TEMP_STAGING_DIR_NAME
            use_real_symlink = False
            try:
                os.symlink(external_dir, staging, target_is_directory=True)
                use_real_symlink = True
            except OSError:
                staging.mkdir()

            orig_is_symlink = Path.is_symlink

            def _fake_dir_symlink(self_path: Path) -> bool:
                if self_path == staging:
                    return True
                return orig_is_symlink(self_path)

            if use_real_symlink:
                with self.assertRaises(auth.MiCloudError) as ctx:
                    gallery.download_and_decrypt_item(
                        client, item, is_shared=False, gallery_keys={}, sandbox=sandbox, dest_dir=dest, final_filename="safe.jpg"
                    )
                staging.unlink()
            else:
                with mock.patch.object(Path, "is_symlink", autospec=True, side_effect=_fake_dir_symlink):
                    with self.assertRaises(auth.MiCloudError) as ctx:
                        gallery.download_and_decrypt_item(
                            client, item, is_shared=False, gallery_keys={}, sandbox=sandbox, dest_dir=dest, final_filename="safe.jpg"
                        )
            self.assertEqual(ctx.exception.code, "STAGING_DIR_UNSAFE")
            self.assertEqual(list(external_dir.iterdir()), [external_file])
            self.assertEqual(external_file.read_bytes(), b"do-not-touch")

            # Scenario B: `.downloading` and `.merged.tmp` inside a real staging dir are symlinks.
            staging.mkdir(exist_ok=True)
            for tmp_name in ("sym_item_1.b0.downloading", "sym_item_1.merged.tmp"):
                tmp_path = staging / tmp_name
                used_real_file_link = False
                try:
                    os.symlink(external_file, tmp_path)
                    used_real_file_link = True
                except OSError:
                    tmp_path.write_bytes(b"placeholder")
                try:
                    if used_real_file_link:
                        with self.assertRaises(auth.MiCloudError) as ctx2:
                            gallery.download_and_decrypt_item(
                                client, item, is_shared=False, gallery_keys={}, sandbox=sandbox, dest_dir=dest, final_filename="safe.jpg"
                            )
                    else:
                        def _fake_file_symlink(self_path: Path, target: Path = tmp_path) -> bool:
                            if self_path == target:
                                return True
                            return orig_is_symlink(self_path)

                        with mock.patch.object(Path, "is_symlink", autospec=True, side_effect=_fake_file_symlink):
                            with self.assertRaises(auth.MiCloudError) as ctx2:
                                gallery.download_and_decrypt_item(
                                    client, item, is_shared=False, gallery_keys={}, sandbox=sandbox, dest_dir=dest, final_filename="safe.jpg"
                                )
                    self.assertEqual(ctx2.exception.code, "STAGING_DIR_UNSAFE")
                    self.assertEqual(external_file.read_bytes(), b"do-not-touch")
                finally:
                    if tmp_path.exists() or tmp_path.is_symlink():
                        tmp_path.unlink()

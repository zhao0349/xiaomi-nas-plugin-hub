"""Gallery multiblock resume, verified publication, cloud probe, and notification tests."""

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




class MiCloudBackupGalleryPublishTest(MiCloudTestCase):

    _REAL_DURABILITY_TESTS = frozenset({"test_cloud_probe_round_robin_survives_ledger_reopen"})


    def test_multiblock_resume_ttl_and_safe_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            dest = pool_mount / "u10001" / "data" / "Mi"
            dest.mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            app_key_b64 = e2ee.b64u_encode(os.urandom(32))
            b0 = os.urandom(4 * 1024 * 1024)
            b1 = os.urandom(128 * 1024)
            full = b0 + b1
            b0_sha1 = hashlib.sha1(b0).hexdigest()
            b1_sha1 = hashlib.sha1(b1).hexdigest()
            full_sha1 = hashlib.sha1(full).hexdigest()
            item = {
                "id": "vid_resume_1",
                "groupId": "1",
                "type": "video",
                "mimeType": "video/mp4",
                "fileName": "big.mp4",
                "size": len(full),
                "sha1": full_sha1,
                "dateTaken": 1700000000000,
            }
            media_store = {
                "vid_resume_1": {
                    "item": item,
                    "wire_blocks": [b0, b1],
                    "storage": {
                        "kss": {
                            "blocks": [
                                {"sha1": b0_sha1, "urls": ["mock://vid_resume_1/0"], "size": len(b0)},
                                {"sha1": b1_sha1, "urls": ["mock://vid_resume_1/1"], "size": len(b1)},
                            ]
                        }
                    },
                }
            }
            dl_calls: list[str] = []
            fail_b1 = True
            b0_done = threading.Event()

            class _FlakyBlockClient(_FakeMiCloudClient):
                def open_download_stream(self, url: str, *, timeout: float = 60.0):
                    dl_calls.append(url)
                    if url.endswith("/1") and fail_b1:
                        # Wait until block 0 has been completely read before simulating block 1 failure.
                        b0_done.wait(timeout=5.0)
                        time.sleep(0.05)
                        return _make_fake_response(b"", status=503)
                    resp = super().open_download_stream(url, timeout=timeout)
                    if url.endswith("/0"):
                        orig_read = resp.read

                        def _read_and_signal(n: int = -1) -> bytes:
                            data = orig_read(n)
                            if not data:
                                b0_done.set()
                            return data

                        resp.read = _read_and_signal  # type: ignore[method-assign]
                    return resp

            client = _FlakyBlockClient({"userId": "123456789"}, lambda _: None, app_key_b64, media_store)

            # First attempt fails on block 1; block 0 verified part MUST be retained.
            with self.assertRaises(auth.MiCloudError) as ctx:
                gallery.download_and_decrypt_item(
                    client,
                    item,
                    is_shared=False,
                    gallery_keys={},
                    sandbox=sandbox,
                    dest_dir=dest,
                    final_filename="big.mp4",
                )
            self.assertEqual(ctx.exception.code, "BLOCK_DOWNLOAD_FAILED")
            staging = dest / gallery.TEMP_STAGING_DIR_NAME
            part0 = staging / "vid_resume_1.b0.part"
            part1 = staging / "vid_resume_1.b1.part"
            self.assertTrue(part0.is_file())
            self.assertFalse(part1.exists())
            self.assertFalse((staging / "vid_resume_1.b1.downloading").exists())

            # Second attempt succeeds and reuses block 0 WITHOUT hitting network for /0.
            dl_calls.clear()
            fail_b1 = False
            res = gallery.download_and_decrypt_item(
                client,
                item,
                is_shared=False,
                gallery_keys={},
                sandbox=sandbox,
                dest_dir=dest,
                final_filename="big.mp4",
            )
            self.assertEqual(res["status"], "downloaded")
            self.assertEqual(res["reusedBlocks"], 1)
            self.assertEqual(res["networkBytes"], len(b1))
            self.assertEqual(res["fileSize"], len(full))
            self.assertEqual(dl_calls, ["mock://vid_resume_1/1"])
            self.assertFalse(staging.exists())
            self.assertEqual((dest / "big.mp4").read_bytes(), full)

            # Tampered part file must be rejected and re-downloaded cleanly.
            staging.mkdir(parents=True, exist_ok=True)
            part0.write_bytes(b"corrupted-part-data")
            (dest / "big.mp4").unlink()
            dl_calls.clear()
            res2 = gallery.download_and_decrypt_item(
                client,
                item,
                is_shared=False,
                gallery_keys={},
                sandbox=sandbox,
                dest_dir=dest,
                final_filename="big.mp4",
            )
            self.assertEqual(res2["reusedBlocks"], 0)
            self.assertIn("mock://vid_resume_1/0", dl_calls)
            self.assertEqual((dest / "big.mp4").read_bytes(), full)

            # TTL cleanup removes > 7d parts and temp files without creating missing dirs.
            missing_dir = dest / "does_not_exist"
            self.assertEqual(gallery.cleanup_stale_staging_dirs(missing_dir), 0)
            self.assertFalse(missing_dir.exists())
            staging.mkdir(parents=True, exist_ok=True)
            old_part = staging / "old.b0.part"
            fresh_part = staging / "fresh.b0.part"
            leftover = staging / "left.merged.tmp"
            old_part.write_bytes(b"old")
            fresh_part.write_bytes(b"fresh")
            leftover.write_bytes(b"tmp")
            old_ts = time.time() - gallery.RESUME_BLOCK_TTL_SEC - 60
            os.utime(old_part, (old_ts, old_ts))
            removed = gallery.cleanup_stale_staging_dirs(dest)
            self.assertEqual(removed, 2)
            self.assertFalse(old_part.exists())
            self.assertFalse(leftover.exists())
            self.assertTrue(fresh_part.exists())
            # Shared purge targets only specified item_id.
            other_part = staging / "keep.b0.part"
            other_part.write_bytes(b"keep")
            self.assertEqual(gallery.purge_staging_parts(dest, item_ids={"fresh"}), 1)
            self.assertFalse(fresh_part.exists())
            self.assertTrue(other_part.exists())

    def test_verified_publication_conflict_copy_failure_and_merge_cancellation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            dest = pool / "u10001" / "data" / "Mi"
            dest.mkdir(parents=True)
            sandbox = DataPoolSandbox(pool, "u10001", require_mount=False)
            blocks = [b"first synthetic block", b"second synthetic block"]
            full = b"".join(blocks)
            item = {"id": "synthetic", "type": "image", "sha1": hashlib.sha1(full).hexdigest(), "size": len(full)}
            target = dest / "sample.jpg"
            local = b"local file created while download was running"

            class Cloud:
                def get_json(self, *_args, **_kwargs):
                    return 200, {"code": 0, "data": {"kss": {"blocks": [
                        {"sha1": hashlib.sha1(data).hexdigest(), "urls": [f"mock://synthetic/{i}"]}
                        for i, data in enumerate(blocks)
                    ]}}}

                def open_download_stream(self, url, **_kwargs):
                    if url.endswith("/0") and create_collision:
                        target.write_bytes(local)
                    return _make_fake_response(blocks[int(url.rsplit("/", 1)[1])])

            def download(**kwargs):
                return gallery.download_and_decrypt_item(
                    Cloud(), item, is_shared=False, gallery_keys={}, sandbox=sandbox,
                    dest_dir=dest, final_filename=target.name, **kwargs,
                )

            create_collision = True
            result = download()
            self.assertEqual(target.read_bytes(), local)
            self.assertNotEqual(result["path"], target)
            self.assertEqual(result["path"].read_bytes(), full)
            result["path"].unlink()
            create_collision = False

            real_replace = gallery.os.replace

            def cross_dir_replace(src, dst):
                if Path(src).name.endswith(".merged.tmp"):
                    raise OSError(errno.EXDEV, "simulated cross-directory rename")
                return real_replace(src, dst)

            def interrupted_copy(src, dst, _cancel):
                Path(dst).write_bytes(Path(src).read_bytes()[:4])
                raise OSError(errno.ENOSPC, "simulated incomplete copy")

            with mock.patch.object(gallery.os, "replace", side_effect=cross_dir_replace):
                with mock.patch.object(gallery, "_copy_file_cancellable", side_effect=interrupted_copy):
                    with self.assertRaises(OSError):
                        download(force_target_path=target, repair_mode="overwrite")
                self.assertEqual(target.read_bytes(), local)
                self.assertEqual(list(dest.glob(".xmhub-micloud-*.tmp")), [])

                # Trigger stop after the first read of the real EXDEV copy, before
                # it can read a second chunk or publish the replacement.
                cancel_copy = threading.Event()
                read_sizes: list[int] = []
                real_path_open = Path.open

                def cancel_copy_open(path, *args, **kwargs):
                    file = real_path_open(path, *args, **kwargs)
                    if not path.name.endswith(".merged.tmp") or args != ("rb",):
                        return file

                    @contextlib.contextmanager
                    def wrapped():
                        with file:
                            reader = mock.Mock(wraps=file)

                            def read(size):
                                data = file.read(size)
                                read_sizes.append(len(data))
                                cancel_copy.set()
                                return data

                            reader.read.side_effect = read
                            yield reader

                    return wrapped()

                with mock.patch.object(Path, "open", cancel_copy_open), mock.patch.object(gallery, "CHUNK_SIZE", 8):
                    with self.assertRaises(gallery.TaskCancelledError):
                        download(force_target_path=target, repair_mode="overwrite", cancel_event=cancel_copy)
                self.assertEqual(read_sizes, [8])
                self.assertEqual(target.read_bytes(), local)
                self.assertEqual(list(dest.glob(".xmhub-micloud-*.tmp")), [])

                # Timestamp preservation is best-effort, including the EXDEV sibling.
                real_utime = gallery.os.utime

                def unsupported_timestamp(path, *args, **kwargs):
                    if Path(path).name.startswith(".xmhub-micloud-"):
                        raise OSError(errno.EPERM, "simulated unsupported timestamp")
                    return real_utime(path, *args, **kwargs)

                with mock.patch.object(gallery.os, "utime", side_effect=unsupported_timestamp):
                    download(force_target_path=target, repair_mode="overwrite")
                self.assertEqual(target.read_bytes(), full)

            # EXDEV on no-overwrite publication also uses an atomic sibling commit.
            target.unlink()
            real_publish = gallery._rename_noreplace

            def cross_dir_publish(src, dst):
                if src.name.endswith(".merged.tmp"):
                    raise OSError(errno.EXDEV, "simulated cross-directory rename")
                return real_publish(src, dst)

            with mock.patch.object(gallery, "_rename_noreplace", side_effect=cross_dir_publish):
                self.assertEqual(download()["path"].read_bytes(), full)
            target.unlink()

            if os.name == "posix":
                # Force the hard-link branch instead of relying on renameat2 support.
                with mock.patch.object(gallery.ctypes, "CDLL", return_value=object()), \
                        mock.patch.object(gallery.os, "link", wraps=os.link) as link:
                    self.assertEqual(download()["path"].read_bytes(), full)
                    self.assertFalse(link.call_args.kwargs["follow_symlinks"])
                target.unlink()

            cancel = threading.Event()
            real_open = gallery._open_staging_write

            def cancel_at_merge(path):
                if path.name.endswith(".merged.tmp"):
                    cancel.set()
                return real_open(path)

            with mock.patch.object(gallery, "_open_staging_write", side_effect=cancel_at_merge):
                with self.assertRaises(gallery.TaskCancelledError):
                    download(cancel_event=cancel)
            self.assertFalse(target.exists())
            staging = dest / gallery.TEMP_STAGING_DIR_NAME
            self.assertEqual([p.read_bytes() for p in sorted(staging.glob("*.part"))], blocks)
            self.assertEqual(download()["reusedBlocks"], 2)
            self.assertEqual(target.read_bytes(), full)

    def test_cloud_probe_round_robin_survives_ledger_reopen(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            (pool / "u10001" / "data" / "Mi").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool, "u10001", require_mount=False)
            svc = service.MiCloudBackupService(root / "state", sandbox, start_scheduler=False, retry_backoff_sec=0.0)
            probes: list[str] = []
            fail_at = ""
            error_code = "NETWORK_ERROR"

            class Cloud:
                def get_json(self, path, **_kwargs):
                    iid = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)["id"][0]
                    probes.append(iid)
                    if iid == fail_at:
                        raise auth.MiCloudError(error_code, "simulated unavailable cloud", 502)
                    if iid == "item050":
                        return 200, {"code": 50050}
                    return 200, {"code": 0, "data": {"kss": {}}}

            db = root / "ledger.db"
            task = {"id": "synthetic", "targetDir": "/nas/pool0/u10001/data/Mi"}
            acc = ledger.AccountLedger(db)
            try:
                self.assertEqual(int(acc._conn.execute("PRAGMA synchronous;").fetchone()[0]), 1)
                for i in range(51):
                    iid = f"item{i:03d}"
                    acc.record_synced_item(task_id="synthetic", item_id=iid, album_id="1", is_shared=False,
                                           file_name=iid + ".jpg", rel_path=iid + ".jpg", size_bytes=1,
                                           sha1="a" * 40, media_type="image", date_taken_ms=0)
                def verify():
                    svc._run_verify_body(task=task, ledger=acc, verify_mode="quick", cancel_event=threading.Event(),
                                         stats={"failed": 0}, client_getter=Cloud)
                verify()
                self.assertEqual(len(probes), 50)
                self.assertEqual(acc.get_verify_report("synthetic")["prunedDeletedCount"], 0)
                acc.close()
                acc = ledger.AccountLedger(db)
                # Fail immediately after reopening the ledger. No successful probe
                # means the cursor must not advance, regardless of failure type.
                for code in ("NETWORK_ERROR", "AUTH_EXPIRED"):
                    error_code = code
                    fail_at = "item050"
                    verify()
                    self.assertEqual(probes[-1], "item050")
                    self.assertEqual(acc.get_verify_probe_cursor("synthetic"), "item049")
                    self.assertEqual(acc.get_verify_report("synthetic")["prunedDeletedCount"], 0)
                fail_at = ""
                verify()
                self.assertEqual(len(probes), 102)
                self.assertEqual(probes[52], "item050")
                self.assertEqual(len(set(probes)), 51)
                self.assertIsNone(acc.get_synced_item("synthetic", "item050"))
                self.assertEqual(acc.get_verify_report("synthetic")["prunedDeletedCount"], 1)
                self.assertEqual(acc.count_synced("synthetic"), 50)
                acc.set_verify_probe_cursor("synthetic", "")
                error_code = "NETWORK_ERROR"
                fail_at = "item002"
                probes.clear()
                verify()
                self.assertEqual(probes, ["item000", "item001", "item002"])
                self.assertEqual(acc.get_verify_probe_cursor("synthetic"), "item001")
                self.assertEqual(acc.get_verify_report("synthetic")["prunedDeletedCount"], 0)
                fail_at = ""
                probes.clear()
                verify()
                self.assertEqual(probes[0], "item002")
                self.assertEqual(len(probes), 50)
            finally:
                acc.close()
                svc.close()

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
            notifier = FakeNotifier()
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

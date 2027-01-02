"""End-to-end tests for MiCloudBackup gallery dedup, progress, resume, and cloud probing."""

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


class MiCloudBackupE2EGallerySyncTest(unittest.TestCase):
    _REAL_DURABILITY_TESTS = frozenset({
        "test_cloud_probe_round_robin_survives_ledger_reopen",
    })

    def setUp(self) -> None:
        super().setUp()
        _setup_fast_sqlite_ledgers(self, real_durability_tests=self._REAL_DURABILITY_TESTS)

    def test_overlapping_tasks_local_dedup_collision_suffix_and_exif_disk_sha1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            app_key_b64 = e2ee.b64u_encode(os.urandom(32))

            minimal_jpeg = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xda\x00\x02\xff\xd9"
            dup_a = b"\xff\xd8\xff\xe0" + b"dup-a-content-1111"
            dup_b = b"\xff\xd8\xff\xe0" + b"dup-b-content-2222"
            exif_cloud_sha1 = hashlib.sha1(minimal_jpeg).hexdigest()
            media_store = {
                "p_exif": {
                    "item": {
                        "id": "p_exif",
                        "groupId": "1",
                        "type": "image",
                        "mimeType": "image/jpeg",
                        "fileName": "noexif.jpg",
                        "size": len(minimal_jpeg),
                        "sha1": exif_cloud_sha1,
                        "dateTaken": 1766400000000,
                    },
                    "wire_blocks": [minimal_jpeg],
                    "storage": {"kss": {"blocks": [{"sha1": exif_cloud_sha1, "urls": ["mock://p_exif/0"], "size": len(minimal_jpeg)}]}},
                },
                "dup_item_a": {
                    "item": {
                        "id": "dup_item_a",
                        "groupId": "1",
                        "type": "image",
                        "mimeType": "image/jpeg",
                        "fileName": "IMG.jpg",
                        "size": len(dup_a),
                        "sha1": hashlib.sha1(dup_a).hexdigest(),
                        "dateTaken": 1766400001000,
                    },
                    "wire_blocks": [dup_a],
                    "storage": {"kss": {"blocks": [{"sha1": hashlib.sha1(dup_a).hexdigest(), "urls": ["mock://dup_item_a/0"], "size": len(dup_a)}]}},
                },
                "dup_item_b": {
                    "item": {
                        "id": "dup_item_b",
                        "groupId": "1",
                        "type": "image",
                        "mimeType": "image/jpeg",
                        "fileName": "IMG.jpg",
                        "size": len(dup_b),
                        "sha1": hashlib.sha1(dup_b).hexdigest(),
                        "dateTaken": 1766400002000,
                    },
                    "wire_blocks": [dup_b],
                    "storage": {"kss": {"blocks": [{"sha1": hashlib.sha1(dup_b).hexdigest(), "urls": ["mock://dup_item_b/0"], "size": len(dup_b)}]}},
                },
            }

            client_holder: dict[str, _FakeMiCloudClient] = {}

            def _factory(s: dict[str, Any], cb: Any):
                c = _FakeMiCloudClient(s, cb, app_key_b64, media_store)
                client_holder["c"] = c
                return c

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=_factory,
                start_scheduler=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = svc.import_credentials({"userId": "123456789", "passToken": "pt"})["account"]["accountId"]
                t1_id = svc.save_task({
                    "name": "单相册任务",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/MiPhotos",
                    "selectedAlbumIds": ["1"],
                    "dirPreset": "album_flat",
                    "exifBackfillJpeg": True,
                    "schedule": "manual",
                })["task"]["id"]

                svc.enqueue_task(t1_id)
                self.assertTrue(svc.run_next_job_sync())
                runs_t1 = svc.list_runs(task_id=t1_id, limit=1)
                self.assertEqual(runs_t1[0]["downloadedCount"], 3)

                cam_dir = pool_mount / "u10001" / "data" / "MiPhotos" / "相机"
                files_after_t1 = sorted(p.name for p in cam_dir.iterdir() if p.is_file())
                self.assertEqual(len(files_after_t1), 3)
                patched_disk_sha1 = hashlib.sha1((cam_dir / "noexif.jpg").read_bytes()).hexdigest()
                self.assertNotEqual(patched_disk_sha1, exif_cloud_sha1)

                lgr = svc._get_ledger(aid)
                with lgr._lock:
                    plan_rows = lgr._conn.execute(
                        "EXPLAIN QUERY PLAN SELECT sha1, disk_sha1 FROM synced_items WHERE item_id = ?",
                        ("p_exif",),
                    ).fetchall()
                plan_text = " ".join(str(r[3]) for r in plan_rows)
                self.assertIn("idx_synced_items_item_id", plan_text)
                self.assertNotIn("SCAN synced_items", plan_text)
                known_exif_sha1s = lgr.find_known_disk_sha1s("p_exif")
                self.assertIn(exif_cloud_sha1, known_exif_sha1s)
                self.assertIn(patched_disk_sha1, known_exif_sha1s)

                # Same-dir Task 2 is now rejected under unified exclusivity (409 TASK_DIR_CONFLICT),
                # and recreating over the non-empty folder after deleting Task 1 is rejected (409 TASK_DIR_NOT_EMPTY).
                with self.assertRaises(service.MiCloudError) as ctx_dup:
                    svc.save_task({
                        "name": "全量任务",
                        "accountId": aid,
                        "targetDir": "/nas/pool0/u10001/data/MiPhotos",
                        "selectedAlbumIds": ["1"],
                        "dirPreset": "album_flat",
                        "exifBackfillJpeg": False,
                        "schedule": "manual",
                    })
                self.assertEqual(ctx_dup.exception.code, "TASK_DIR_CONFLICT")

                # Re-running the same Task 1 skips everything with zero extra /storage calls or duplicates
                client_holder["c"].storage_calls.clear()
                svc.enqueue_task(t1_id)
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(client_holder["c"].storage_calls, [])
                runs_t1_r2 = svc.list_runs(task_id=t1_id, limit=1)
                self.assertEqual(runs_t1_r2[0]["downloadedCount"], 0)
                self.assertEqual(runs_t1_r2[0]["skippedCount"], 3)
                self.assertEqual(runs_t1_r2[0]["failedCount"], 0)
                files_after_t2 = sorted(p.name for p in cam_dir.iterdir() if p.is_file())
                self.assertEqual(files_after_t2, files_after_t1)

                # Deleting Task 1 keeps files on disk and blocks plain recreate on non-empty targetDir
                svc.delete_task(t1_id)
                self.assertTrue((cam_dir / "noexif.jpg").is_file())
                with self.assertRaises(service.MiCloudError) as ctx_ne:
                    svc.save_task({
                        "name": "重建任务",
                        "accountId": aid,
                        "targetDir": "/nas/pool0/u10001/data/MiPhotos",
                        "selectedAlbumIds": ["1"],
                        "dirPreset": "album_flat",
                        "schedule": "manual",
                    })
                self.assertEqual(ctx_ne.exception.code, "TASK_DIR_NOT_EMPTY")
            finally:
                svc.close()

    def test_progress_caps_below_100_when_cached_album_count_underestimates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            app_key_b64 = e2ee.b64u_encode(os.urandom(32))
            p1 = b"page-one-bytes"
            p2 = b"page-two-bytes"
            media_store = {
                "pg1": {
                    "item": {"id": "pg1", "groupId": "1", "type": "image", "mimeType": "image/jpeg", "fileName": "p1.jpg", "size": len(p1), "sha1": hashlib.sha1(p1).hexdigest(), "dateTaken": 1700000000000},
                    "wire_blocks": [p1],
                    "storage": {"kss": {"blocks": [{"sha1": hashlib.sha1(p1).hexdigest(), "urls": ["mock://pg1/0"], "size": len(p1)}]}},
                },
                "pg2": {
                    "item": {"id": "pg2", "groupId": "1", "type": "image", "mimeType": "image/jpeg", "fileName": "p2.jpg", "size": len(p2), "sha1": hashlib.sha1(p2).hexdigest(), "dateTaken": 1700000001000},
                    "wire_blocks": [p2],
                    "storage": {"kss": {"blocks": [{"sha1": hashlib.sha1(p2).hexdigest(), "urls": ["mock://pg2/0"], "size": len(p2)}]}},
                },
            }

            class _TwoPageUnderestimatedClient(_FakeMiCloudClient):
                def get_json(self, path_and_query: str, *, timeout: float = 30.0, retry_auth: bool = True):
                    parsed = urllib.parse.urlsplit(path_and_query)
                    q = urllib.parse.parse_qs(parsed.query)
                    if parsed.path == "/gallery/user/album/list" and q.get("isShared", ["false"])[0] != "true":
                        return 200, {
                            "code": 0,
                            "data": {
                                "albums": [{"albumId": "1", "name": "相机", "mediaCount": 1}],
                                "isLastPage": True,
                            },
                        }
                    if parsed.path == "/gallery/allitems":
                        tag = q.get("tag", ["0"])[0]
                        if tag == "0":
                            return 200, {"code": 0, "data": {"content": [media_store["pg1"]["item"]], "syncTag": "10", "lastPage": False}}
                        return 200, {"code": 0, "data": {"content": [media_store["pg2"]["item"]], "syncTag": "20", "lastPage": True}}
                    return super().get_json(path_and_query, timeout=timeout, retry_auth=retry_auth)

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda s, cb: _TwoPageUnderestimatedClient(s, cb, app_key_b64, media_store),
                start_scheduler=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = svc.import_credentials({"userId": "123456789", "passToken": "pt"})["account"]["accountId"]
                tid = svc.save_task({
                    "name": "underest",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/Mi",
                    "selectedAlbumIds": ["1"],
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })["task"]["id"]

                observed: list[float] = []
                orig_update = svc._update_progress

                def _spy(**kw: Any) -> None:
                    if isinstance(kw.get("percent"), (int, float)):
                        observed.append(float(kw["percent"]))
                    orig_update(**kw)

                svc._update_progress = _spy  # type: ignore[method-assign]
                svc.enqueue_task(tid)
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.list_runs(task_id=tid, limit=1)[0]["downloadedCount"], 2)
                self.assertIn(99.5, observed)
                self.assertEqual(observed[-1], 100.0)
                first_100 = observed.index(100.0)
                self.assertTrue(all(p == 100.0 for p in observed[first_100:]), observed)
            finally:
                svc.close()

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


if __name__ == "__main__":
    unittest.main()

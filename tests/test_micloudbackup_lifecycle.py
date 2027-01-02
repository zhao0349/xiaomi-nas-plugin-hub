"""Service shutdown, restart reconciliation, orphan rebind, dedup, and progress cap tests."""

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




class MiCloudBackupLifecycleTest(MiCloudTestCase):

    _REAL_DURABILITY_TESTS = frozenset({"test_restart_reconciles_only_stale_running_history_after_process_exit"})


    def test_delete_account_while_running_keeps_worker_alive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            app_key_b64 = e2ee.b64u_encode(os.urandom(32))
            plain = b"media-bytes-123"
            slow_entered = threading.Event()
            release_slow = threading.Event()
            media_store = {
                "slow1": {
                    "item": {"id": "slow1", "groupId": "1", "type": "image", "mimeType": "image/jpeg", "fileName": "s1.jpg", "size": len(plain), "sha1": hashlib.sha1(plain).hexdigest(), "dateTaken": 1700000000000},
                    "wire_blocks": [plain],
                    "storage": {"kss": {"blocks": [{"sha1": hashlib.sha1(plain).hexdigest(), "urls": ["mock://slow1/0"], "size": len(plain)}]}},
                },
                "fast2": {
                    "item": {"id": "fast2", "groupId": "1", "type": "image", "mimeType": "image/jpeg", "fileName": "f2.jpg", "size": len(plain), "sha1": hashlib.sha1(plain).hexdigest(), "dateTaken": 1700000000000},
                    "wire_blocks": [plain],
                    "storage": {"kss": {"blocks": [{"sha1": hashlib.sha1(plain).hexdigest(), "urls": ["mock://fast2/0"], "size": len(plain)}]}},
                },
            }

            class _SlowClient(_FakeMiCloudClient):
                def open_download_stream(self, url: str, timeout: float = 90.0):
                    if "slow1" in url:
                        slow_entered.set()
                        release_slow.wait(timeout=3.0)
                    return super().open_download_stream(url, timeout=timeout)

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda s, cb: _SlowClient(s, cb, app_key_b64, media_store),
                start_scheduler=True,
                retry_backoff_sec=0.0,
            )
            try:
                aid1 = svc.import_credentials({"userId": "111111111", "passToken": "pt1"})["account"]["accountId"]
                aid2 = svc.import_credentials({"userId": "222222222", "passToken": "pt2"})["account"]["accountId"]
                tid1 = svc.save_task({
                    "name": "t1",
                    "accountId": aid1,
                    "targetDir": "/nas/pool0/u10001/data/A1",
                    "selectedAlbumIds": ["1"],
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })["task"]["id"]
                tid2 = svc.save_task({
                    "name": "t2",
                    "accountId": aid2,
                    "targetDir": "/nas/pool0/u10001/data/A2",
                    "selectedAlbumIds": ["1"],
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })["task"]["id"]

                svc.enqueue_task(tid1)
                self.assertTrue(slow_entered.wait(timeout=5.0))

                # Short timeout while job is still blocked MUST return 409 TASK_STOPPING
                with self.assertRaises(auth.MiCloudError) as ctx:
                    svc.delete_account(aid1, wait_timeout=0.05)
                self.assertEqual(ctx.exception.code, "TASK_STOPPING")
                self.assertEqual(ctx.exception.status, 409)

                # Once released, deleting account1 completes cleanly and worker stays alive
                release_slow.set()
                del_res = svc.delete_account(aid1, wait_timeout=5.0)
                self.assertTrue(del_res["deleted"])
                self.assertIsNotNone(svc._worker_thread)
                self.assertTrue(svc._worker_thread.is_alive())

                # Subsequent job on account2 still executes on the same worker thread
                svc.enqueue_task(tid2)
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if svc.list_runs(task_id=tid2, limit=1):
                        if svc.list_runs(task_id=tid2, limit=1)[0]["status"] == "succeeded":
                            break
                    time.sleep(0.05)
                self.assertTrue(svc._worker_thread.is_alive())
                self.assertEqual(svc.list_runs(task_id=tid2, limit=1)[0]["status"], "succeeded")
            finally:
                release_slow.set()
                svc.close()

    def test_shutdown_retires_login_candidate_that_finishes_after_cleanup(self) -> None:
        # A QR or push callback can already be checking the profile when its
        # manager closes. It must not save an account after the service closes.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            client = _FakeMiCloudClient({"userId": "123"}, None, "", {})
            sandbox = DataPoolSandbox(root / "pool0", "u100", require_mount=False)
            svc = service.MiCloudBackupService(
                root / "state", sandbox, client_factory=lambda *_: client, start_scheduler=False,
                retry_backoff_sec=0.0,
            )
            def finish_check_after_shutdown() -> dict[str, int]:
                self.assertTrue(svc.close())
                return {"http": 200, "code": 0}

            with mock.patch.object(client, "common_check", side_effect=finish_check_after_shutdown), \
                    mock.patch.object(client, "close", wraps=client.close) as retire:
                with self.assertRaises(auth.MiCloudError) as rejected:
                    svc._finalize_login({"userId": "123", "cloudCookies": {"serviceToken": "test"}}, None)
                self.assertEqual(rejected.exception.code, "SERVICE_STOPPING")
                retire.assert_called_once_with()
            self.assertFalse(svc._clients)
            self.assertFalse(svc.get_accounts_state()["accounts"])
            self.assertFalse(svc._config_path.exists())
            self.assertFalse(svc._secrets_path.exists())

    def test_shutdown_stale_realtime_renew_cannot_reopen_pool(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sandbox = DataPoolSandbox(root / "pool0", "u100", require_mount=False)
            factory = mock.Mock()
            svc = service.MiCloudBackupService(root / "state", sandbox, client_factory=factory, start_scheduler=False, retry_backoff_sec=0.0)
            svc._accounts_meta["acct"] = {"userId": "123", "status": "ok"}
            svc._sessions["acct"] = {"userId": "123"}
            svc._tasks["t"] = {"accountId": "acct", "realtimeEnabled": True}
            svc._start_realtime = True
            with mock.patch.object(svc._realtime, "reconcile") as capture:
                svc._reconcile_realtime()
            renew = capture.call_args.args[0]["acct"]["renew_fn"]
            self.assertTrue(svc.close())
            result = renew()
            factory.assert_not_called()
            self.assertEqual(result, {"ok": False, "kind": "auth_expired"})
            self.assertFalse(svc._clients)

    def test_shutdown_cancels_active_download_before_closing_ledger(self) -> None:
        # Exercise both ordinary service stop and a read blocked beyond its stop
        # budget. The first item must remain durable and the second must be
        # retried on reopening the service, not reported as finished.
        for stop_mode in ("normal", "timeout", "managed"):
            with self.subTest(stop_mode=stop_mode), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                pool = root / "pool0"
                data = pool / "u100" / "data"
                data.mkdir(parents=True)
                sandbox = DataPoolSandbox(pool, "u100", require_mount=False)
                entered = threading.Event()
                release = threading.Event()
                media_store = {}
                for iid in ("first", "slow"):
                    plain = f"synthetic-media-{iid}".encode()
                    sha = hashlib.sha1(plain).hexdigest()
                    media_store[iid] = {
                        "item": {"id": iid, "groupId": "1", "type": "image", "mimeType": "image/jpeg",
                                 "fileName": f"{iid}.jpg", "size": len(plain), "sha1": sha,
                                 "dateTaken": 1700000000000},
                        "wire_blocks": [plain],
                        "storage": {"kss": {"blocks": [{"sha1": sha, "urls": [f"mock://{iid}/0"],
                                                       "size": len(plain)}]}},
                    }

                closed_clients = []

                class SlowClient(_FakeMiCloudClient):
                    def close(self) -> None:
                        closed_clients.append(self)
                        super().close()

                    def open_download_stream(self, url: str, timeout: float = 90.0):
                        if "slow" in url:
                            entered.set()
                            if stop_mode == "managed":
                                # A blocked read returns on its own after early cancellation.
                                svc._stop_event.wait(timeout=5.0)
                                time.sleep(0.15)
                            else:
                                release.wait(timeout=5.0)
                        return super().open_download_stream(url, timeout=timeout)

                svc = service.MiCloudBackupService(
                    root / "state", sandbox,
                    client_factory=lambda s, cb: SlowClient(s, cb, "", media_store),
                    start_scheduler=True, start_realtime=False, retry_backoff_sec=0.0,
                )
                closer = None
                try:
                    aid = svc.import_credentials({"userId": "100000000", "passToken": "fixture"})["account"]["accountId"]
                    tid = svc.save_task({
                        "name": "fixture", "accountId": aid,
                        "targetDir": "/nas/pool0/u100/data/Backup", "selectedAlbumIds": ["1"],
                        "dirPreset": "album_flat", "schedule": "manual",
                    })["task"]["id"]
                    svc.enqueue_task(tid)
                    self.assertTrue(entered.wait(timeout=5.0))
                    book = svc._get_ledger(aid)
                    self.assertIsNotNone(book.get_synced_item(tid, "first"))
                    self.assertIsNone(book.get_synced_item(tid, "slow"))
                    if stop_mode == "managed":
                        svc.begin_shutdown()
                        self.assertTrue(svc._stop_event.is_set())
                        self.assertTrue(svc.close(timeout=2.0))  # no manual release or second close
                    else:
                        if stop_mode == "timeout":
                            before = time.monotonic()
                            self.assertFalse(svc.close(timeout=0.05))
                            self.assertFalse(closed_clients)
                            self.assertLess(time.monotonic() - before, 1.0)
                        else:
                            closer = threading.Thread(target=svc.close, daemon=True)
                            closer.start()
                            self.assertTrue(svc._stop_event.wait(timeout=2.0))
                            closer.join(timeout=0.1)
                            self.assertTrue(closer.is_alive())
                        self.assertTrue(svc._active_job["cancel"].is_set())
                        self.assertEqual(book.list_runs(task_id=tid, limit=1)[0]["status"], "running")
                        with self.assertRaises(auth.MiCloudError) as ctx:
                            svc.enqueue_task(tid)
                        self.assertEqual(ctx.exception.code, "SERVICE_STOPPING")
                        self.assertFalse(svc.run_next_job_sync())

                        release.set()
                        if closer:
                            closer.join(timeout=3.0)
                            self.assertFalse(closer.is_alive())
                        svc._worker_thread.join(timeout=3.0)
                        self.assertFalse(svc._worker_thread.is_alive())
                        self.assertTrue(svc.close())
                        self.assertTrue(svc.close())  # repeated close is harmless
                    self.assertEqual(svc._ledgers, {})
                    self.assertEqual(len(closed_clients), 1)
                    self.assertEqual(svc._clients, {})
                finally:
                    release.set()
                    if closer:
                        closer.join(timeout=3.0)
                    svc.close()

                resumed = service.MiCloudBackupService(
                    root / "state", sandbox,
                    client_factory=lambda s, cb: _FakeMiCloudClient(s, cb, "", media_store),
                    start_scheduler=False, start_realtime=False, retry_backoff_sec=0.0,
                )
                try:
                    prior = resumed.list_runs(task_id=tid, limit=1)[0]
                    self.assertEqual(prior["status"], "cancelled")
                    self.assertEqual(prior["downloadedCount"], 1)
                    self.assertEqual(resumed._tasks[tid]["lastRunStatus"], "cancelled")
                    book = resumed._get_ledger(aid)
                    self.assertIsNotNone(book.get_synced_item(tid, "first"))
                    self.assertIsNone(book.get_synced_item(tid, "slow"))
                    target = data / "Backup" / "相机"
                    self.assertEqual((target / "first.jpg").read_bytes(), media_store["first"]["wire_blocks"][0])
                    self.assertFalse((target / "slow.jpg").exists())
                    resumed.enqueue_task(tid)
                    self.assertTrue(resumed.run_next_job_sync())
                    self.assertEqual(resumed.list_runs(task_id=tid, limit=1)[0]["status"], "succeeded")
                    self.assertIsNotNone(book.get_synced_item(tid, "slow"))
                    self.assertEqual(resumed._get_client(aid).storage_calls, ["slow"])
                    self.assertEqual((target / "slow.jpg").read_bytes(), media_store["slow"]["wire_blocks"][0])
                finally:
                    resumed.close()

    def test_restart_reconciles_only_stale_running_history_after_process_exit(self) -> None:
        with _isolated_micloud_fixture(lambda *_: None, fast_sqlite=False) as (original, root, data, aid):
            original._tasks["fixture-task"] = {"lastRunAt": 123, "lastRunStatus": "succeeded"}
            original._save_config_locked()
            original.close()
            db_path = root / "state" / "ledgers" / f"{aid}.db"
            script = (
                "import os,sys; "
                f"sys.path.insert(0, {str(BACKEND_DIR)!r}); "
                "from ledger import AccountLedger; "
                f"book=AccountLedger({str(db_path)!r}); "
                f"common=dict(task_id='fixture-task',account_id={aid!r},task_name='fixture',trigger_type='manual'); "
                "book.record_run_start(run_id='completed',**common); "
                "book.record_run_finish(run_id='completed',status='succeeded',downloaded_count=1,"
                "skipped_count=0,failed_count=0,bytes_transferred=3,message=''); "
                "book.record_run_start(run_id='unfinished',**common); "
                "book.record_synced_item(task_id='fixture-task',item_id='saved',album_id='1',is_shared=False,"
                "file_name='a.jpg',rel_path='a.jpg',size_bytes=3,sha1='fixture',date_taken_ms=0); "
                "os._exit(17)"
            )
            proc = subprocess.run([sys.executable, "-B", "-c", script], capture_output=True, timeout=5)
            self.assertEqual(proc.returncode, 17, proc.stderr)
            resumed = service.MiCloudBackupService(
                root / "state", DataPoolSandbox(root / "pool0", "u100", require_mount=False),
                client_factory=lambda *_: None, start_scheduler=False, start_realtime=False,
                retry_backoff_sec=0.0,
            )
            try:
                book = resumed._get_ledger(aid)
                self.assertEqual(int(book._conn.execute("PRAGMA synchronous;").fetchone()[0]), 1)
                runs = book.list_runs(task_id="fixture-task")
                self.assertEqual([r["runId"] for r in runs], ["unfinished", "completed"])
                self.assertEqual(runs[0]["status"], "interrupted")
                self.assertIsNone(runs[0]["finishedAt"])
                self.assertEqual(runs[0]["downloadedCount"], 0)
                self.assertEqual((runs[1]["status"], runs[1]["downloadedCount"]), ("succeeded", 1))
                self.assertIsNotNone(book.get_synced_item("fixture-task", "saved"))
                self.assertEqual(resumed._tasks["fixture-task"]["lastRunAt"], 123)
                book.record_run_start(run_id="current", task_id="fixture-task", account_id=aid,
                                      task_name="fixture", trigger_type="manual")
                current = resumed.list_runs(task_id="fixture-task")
                self.assertEqual({r["runId"]: r["status"] for r in current}["current"], "running")
            finally:
                resumed.close()

    def test_album_ym_and_exif_use_local_timezone(self) -> None:
        ts_ms = 1767222000000  # 2025-12-31 23:00:00 UTC (2026-01-01 07:00:00 in UTC+8)
        expected_dt = datetime.fromtimestamp(ts_ms / 1000.0).astimezone()
        rel = paths.compute_target_rel_path("album_ym", "相机", "a.jpg", ts_ms)
        self.assertEqual(rel, ("相机", f"{expected_dt.year:04d}", f"{expected_dt.month:02d}", "a.jpg"))

        minimal_jpeg = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xda\x00\x02\xff\xd9"
        patched, modified = exif.ensure_jpeg_datetime_original(minimal_jpeg, ts_ms)
        self.assertTrue(modified)
        self.assertIn(expected_dt.strftime("%Y:%m:%d %H:%M:%S").encode("ascii"), patched)

    def test_orphan_task_prevents_zombie_db_and_allows_rebind(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            app_key_b64 = e2ee.b64u_encode(os.urandom(32))
            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda s, cb: _FakeMiCloudClient(s, cb, app_key_b64, {}),
                start_scheduler=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid1 = svc.import_credentials({"userId": "111111111", "passToken": "pt1"})["account"]["accountId"]
                aid2 = svc.import_credentials({"userId": "222222222", "passToken": "pt2"})["account"]["accountId"]
                tid1 = svc.save_task({
                    "name": "orphan",
                    "accountId": aid1,
                    "targetDir": "/nas/pool0/u10001/data/Mi",
                    "selectedAlbumIds": ["1"],
                    "dirPreset": "album_flat",
                    "schedule": "1h",
                    "enabled": True,
                })["task"]["id"]
                db1 = svc._ledgers_dir / f"{aid1}.db"
                self.assertTrue(svc._get_ledger(aid1))
                self.assertTrue(db1.exists())

                svc.delete_account(aid1, delete_tasks=False)
                self.assertFalse(db1.exists())
                self.assertIn(tid1, svc._tasks)
                self.assertFalse(svc._tasks[tid1]["enabled"])

                # Accessing deleted account ledger/task MUST fail closed without recreating DB
                for fn in (
                    lambda: svc._get_ledger(aid1),
                    lambda: svc.enqueue_task(tid1),
                    lambda: svc.list_failed_items(tid1),
                ):
                    with self.assertRaises(auth.MiCloudError) as ctx:
                        fn()
                    self.assertEqual(ctx.exception.code, "ACCOUNT_NOT_FOUND")
                    self.assertEqual(ctx.exception.status, 404)
                self.assertFalse(db1.exists())

                # Rebinding orphan task to a live account MUST succeed
                rebound = svc.save_task({
                    "id": tid1,
                    "name": "orphan",
                    "accountId": aid2,
                    "targetDir": "/nas/pool0/u10001/data/Mi",
                    "selectedAlbumIds": ["1"],
                    "dirPreset": "album_flat",
                    "schedule": "1h",
                    "enabled": True,
                })["task"]
                self.assertEqual(rebound["accountId"], aid2)
                self.assertTrue(svc.enqueue_task(tid1)["queued"])
            finally:
                svc.close()

    def test_id_segment_sanitization_and_non_public_ip_blocking(self) -> None:
        raw_bad = "../escape/x"
        safe_seg = paths.sanitize_id_segment(raw_bad)
        self.assertNotIn("/", safe_seg)
        self.assertNotIn("..", safe_seg)
        alb = paths.sanitize_album_dir_name("..", raw_bad)
        self.assertNotIn("/", alb)
        self.assertNotIn("..", alb)
        media = paths.sanitize_media_filename("", raw_bad, "image/jpeg")
        self.assertNotIn("/", media)
        self.assertNotIn("..", media)
        self.assertTrue(media.endswith(".jpg"))

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            (dest / "dup.jpg").write_bytes(b"existing")
            alt, same, _, _ = gallery._choose_final_path(dest, "dup.jpg", raw_bad, "00" * 20)
            self.assertFalse(same)
            self.assertEqual(alt.parent, dest)
            self.assertNotIn("..", alt.name)

        for blocked in (
            "https://100.64.0.1/a",
            "https://224.0.0.1/a",
            "https://[ff02::1]/a",
            "https://[::ffff:100.64.0.1]/a",
            "https://127.0.0.1/a",
            "https://169.254.169.254/latest",
            "http://127.0.0.1/b0",
            "http://169.254.169.254/latest",
            "http://ali.xmssdn.micloud.mi.com:8080/b0",
            "https://ali.xmssdn.micloud.mi.com:8443/b0",
            "http://ali.xmssdn.micloud.mi.com:99999/b0",
            "https://ali.xmssdn.micloud.mi.com:abc/b0",
            "http://nas.local/b0",
            "file:///etc/passwd",
        ):
            self.assertFalse(auth.is_allowed_download_https_url(blocked), msg=blocked)
        for allowed in (
            "https://8.8.8.8/a",
            "https://[2606:4700::1]/a",
            "http://ali.xmssdn.micloud.mi.com/b0",
            "http://ali.xmssdn.micloud.mi.com:80/b0",
            "https://ali.xmssdn.micloud.mi.com/b0",
        ):
            self.assertTrue(auth.is_allowed_download_https_url(allowed), msg=allowed)

        # HTTPS-first expansion only for implicit-port Xiaomi HTTP URLs
        self.assertEqual(
            gallery._expand_block_download_urls(["http://ali.xmssdn.micloud.mi.com/x?a=1"]),
            ["https://ali.xmssdn.micloud.mi.com/x?a=1", "http://ali.xmssdn.micloud.mi.com/x?a=1"],
        )
        self.assertEqual(
            gallery._expand_block_download_urls(["http://ali.xmssdn.micloud.mi.com:80/x?a=1"]),
            ["http://ali.xmssdn.micloud.mi.com:80/x?a=1"],
        )
        self.assertEqual(
            gallery._expand_block_download_urls(["http://other.example.com/x?a=1"]),
            ["http://other.example.com/x?a=1"],
        )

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

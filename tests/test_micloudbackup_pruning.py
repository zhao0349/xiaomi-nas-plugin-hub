"""Gallery, recorder, and drive config-save pruning, retry_failed filtering, and incremental recovery."""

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




class MiCloudBackupPruningTest(MiCloudTestCase):

    def test_gallery_save_prunes_and_retry_failed_filters_scope_and_private_album(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            app_key_b64 = e2ee.b64u_encode(os.urandom(32))

            def _make_entry(iid: str, group_id: str, fname: str, mtype: str = "image", mime: str = "image/jpeg") -> dict[str, Any]:
                payload = f"payload-{iid}".encode("utf-8")
                sha = hashlib.sha1(payload).hexdigest()
                return {
                    "item": {
                        "id": iid,
                        "groupId": group_id,
                        "type": mtype,
                        "mimeType": mime,
                        "fileName": fname,
                        "size": len(payload),
                        "sha1": sha,
                        "dateTaken": 1700000000000,
                    },
                    "wire_blocks": [payload],
                    "storage": {"kss": {"blocks": [{"sha1": sha, "urls": [f"mock://{iid}/0"], "size": len(payload)}]}},
                }

            media_store = {
                "keep_img": _make_entry("keep_img", "1", "keep.jpg"),
                "keep_fail": _make_entry("keep_fail", "1", "keep_fail.jpg"),
                "drop_album": _make_entry("drop_album", "2", "drop_album.jpg"),
                "drop_shared": _make_entry("drop_shared", "sh_2", "drop_shared.jpg"),
                "drop_video": _make_entry("drop_video", "1", "drop_video.mp4", mtype="video", mime="video/mp4"),
                "drop_priv": _make_entry("drop_priv", "1000", "secret.jpg"),
            }
            client_holder: dict[str, _FakeMiCloudClient] = {}

            class _ScopedGalleryClient(_FakeMiCloudClient):
                def get_json(self, path_and_query: str, *, timeout: float = 30.0, retry_auth: bool = True) -> tuple[int, dict[str, Any]]:
                    parsed = urllib.parse.urlsplit(path_and_query)
                    q = urllib.parse.parse_qs(parsed.query)
                    if parsed.path == "/gallery/user/album/list":
                        if q.get("isShared", ["false"])[0] == "true":
                            return 200, {
                                "code": 0,
                                "data": {
                                    "albums": [{"albumId": "sh_1", "name": "共享一"}, {"albumId": "sh_2", "name": "共享二"}],
                                    "isLastPage": True,
                                },
                            }
                        return 200, {
                            "code": 0,
                            "data": {
                                "albums": [
                                    {"albumId": "1", "name": "相机", "mediaCount": 3},
                                    {"albumId": "2", "name": "截图", "mediaCount": 1},
                                    {"albumId": "1000", "name": "私密相册", "mediaCount": 1},
                                ],
                                "isLastPage": True,
                            },
                        }
                    return super().get_json(path_and_query, timeout=timeout, retry_auth=retry_auth)

            def _factory(s: dict[str, Any], cb: Any):
                c = _ScopedGalleryClient(s, cb, app_key_b64, media_store)
                c.fail_always.add("keep_fail")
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
                    "name": "g_scope",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/MiGallery",
                    "selectedAlbumIds": ["1", "2"],
                    "selectedSharedAlbumIds": ["sh_1", "sh_2"],
                    "includePrivateAlbum": True,
                    "privateParentPath": "/nas/pool0/u10001/data/PrivRoot",
                    "privateFolderName": "vault",
                    "privateAlbumConfirmed": True,
                    "mediaFilter": "all",
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })["task"]["id"]

                # Simulate an already-synced local file that must not be deleted on save pruning.
                synced_local = pool_mount / "u10001" / "data" / "MiGallery" / "截图" / "existing.jpg"
                synced_local.parent.mkdir(parents=True, exist_ok=True)
                synced_local.write_bytes(b"already-synced")
                svc._tasks[tid]["targetDirPendingEmptyCheck"] = False

                book = svc._get_ledger(aid)

                def _seed_failures(include_keep: bool = True) -> None:
                    rows = [
                        ("drop_album", "2", False, media_store["drop_album"]["item"]),
                        ("drop_shared", "sh_2", True, media_store["drop_shared"]["item"]),
                        ("drop_video", "1", False, media_store["drop_video"]["item"]),
                        ("drop_priv", "1000", False, media_store["drop_priv"]["item"]),
                    ]
                    if include_keep:
                        rows.append(("keep_img", "1", False, media_store["keep_img"]["item"]))
                    for iid, alb, shared, item in rows:
                        book.record_failed_item(
                            task_id=tid,
                            item_id=iid,
                            album_id=alb,
                            is_shared=shared,
                            file_name=item["fileName"],
                            error_code="DOWNLOAD_FAILED",
                            error_message="transient",
                            attempts=1,
                            item_json=json.dumps(item, ensure_ascii=False),
                        )

                _seed_failures(include_keep=True)
                # Add a pending_conflict row (in excluded album "2") and a REBUILD_LOCAL_RETAINED row; both must be preserved.
                book.record_rebuild_conflict(
                    task_id=tid,
                    item_id="conflict_in_drop_album",
                    album_id="2",
                    is_shared=False,
                    file_name="conflict.jpg",
                    rel_path="截图/conflict.jpg",
                    error_code="REBUILD_CONFLICT",
                    error_message="conflict",
                    item_json=json.dumps({"id": "conflict_in_drop_album", "fileName": "conflict.jpg"}),
                    cloud_sha1="a" * 40,
                )
                book.record_failed_item(
                    task_id=tid,
                    item_id="retained_local",
                    album_id="2",
                    is_shared=False,
                    file_name="retained.jpg",
                    error_code="REBUILD_LOCAL_RETAINED",
                    error_message="retained",
                    attempts=0,
                    item_json="{}",
                )

                # Narrow scope on save: drop album "2", drop shared "sh_2", image-only, disable private album.
                svc.save_task({
                    "id": tid,
                    "name": "g_scope",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/MiGallery",
                    "selectedAlbumIds": ["1"],
                    "selectedSharedAlbumIds": ["sh_1"],
                    "includePrivateAlbum": False,
                    "mediaFilter": "image",
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })
                remaining_after_save = {r["itemId"] for r in svc.list_failed_items(tid)["items"]}
                self.assertEqual(remaining_after_save, {"keep_img", "conflict_in_drop_album", "retained_local"})
                self.assertTrue(synced_local.is_file(), "pruning failures must not delete synced local files")

                # Re-inject residual stale out-of-scope rows (simulating rows present before retry_failed).
                _seed_failures(include_keep=False)
                # Remove retained_local temporarily so we can verify clean "succeeded" on keep_img.
                book.remove_failed_item(tid, "retained_local")

                svc.enqueue_task(tid, mode="retry_failed", trigger_type="retry")
                self.assertTrue(svc.run_next_job_sync())

                c = client_holder["c"]
                self.assertEqual(c.storage_calls, ["keep_img"])
                runs = svc.list_runs(task_id=tid, limit=1)
                self.assertEqual(runs[0]["status"], "succeeded")
                self.assertEqual(runs[0]["downloadedCount"], 1)
                self.assertEqual(runs[0]["skippedCount"], 0)
                self.assertEqual(runs[0]["failedCount"], 0)
                self.assertEqual({r["itemId"] for r in svc.list_failed_items(tid)["items"]}, {"conflict_in_drop_album"})

                # Verify status when only stale out-of-scope rows + 1 failing in-scope row exist -> "failed" (not "partial").
                c.storage_calls.clear()
                _seed_failures(include_keep=False)
                book.record_failed_item(
                    task_id=tid,
                    item_id="keep_fail",
                    album_id="1",
                    is_shared=False,
                    file_name="keep_fail.jpg",
                    error_code="DOWNLOAD_FAILED",
                    error_message="transient",
                    attempts=1,
                    item_json=json.dumps(media_store["keep_fail"]["item"], ensure_ascii=False),
                )
                svc.enqueue_task(tid, mode="retry_failed", trigger_type="retry")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(set(c.storage_calls), {"keep_fail"})
                runs = svc.list_runs(task_id=tid, limit=1)
                self.assertEqual(runs[0]["status"], "failed")
                self.assertEqual(runs[0]["downloadedCount"], 0)
                self.assertEqual(runs[0]["skippedCount"], 0)
                self.assertEqual(runs[0]["failedCount"], 1)
                self.assertEqual(
                    {r["itemId"] for r in svc.list_failed_items(tid)["items"]},
                    {"keep_fail", "conflict_in_drop_album"},
                )

                # Verify status when ONLY stale out-of-scope rows exist -> "succeeded" with zero counts.
                book.remove_failed_item(tid, "keep_fail")
                _seed_failures(include_keep=False)
                c.storage_calls.clear()
                svc.enqueue_task(tid, mode="retry_failed", trigger_type="retry")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(c.storage_calls, [])
                runs = svc.list_runs(task_id=tid, limit=1)
                self.assertEqual(runs[0]["status"], "succeeded")
                self.assertEqual(runs[0]["downloadedCount"], 0)
                self.assertEqual(runs[0]["skippedCount"], 0)
                self.assertEqual(runs[0]["failedCount"], 0)
                self.assertEqual({r["itemId"] for r in svc.list_failed_items(tid)["items"]}, {"conflict_in_drop_album"})
            finally:
                svc.close()

    def test_recorder_save_prunes_and_retry_failed_filters_categories(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)

            rec_bytes = b"recorder-audio-bytes"
            rec_sha = hashlib.sha1(rec_bytes).hexdigest()
            call_bytes = b"call-audio-bytes"
            call_sha = hashlib.sha1(call_bytes).hexdigest()
            requested_ids: list[str] = []

            class _FakeRecClient:
                def __init__(self, session: dict[str, Any], _cb: Any = None) -> None:
                    self.session = session

                def send_auto_renewal(self) -> bool:
                    return True

                def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                    if "/sfs/ns/recorder/file/rec_keep/block/storage" in path:
                        requested_ids.append("rec_keep")
                        return 200, {
                            "code": 0,
                            "data": {"kss": {"blocks": [{"sha1": rec_sha, "size": len(rec_bytes), "urls": ["https://example.invalid/rec_keep"]}]}},
                        }
                    if "/sfs/ns/recorder/file/rec_call/block/storage" in path:
                        requested_ids.append("rec_call")
                        return 200, {
                            "code": 0,
                            "data": {"kss": {"blocks": [{"sha1": call_sha, "size": len(call_bytes), "urls": ["https://example.invalid/rec_call"]}]}},
                        }
                    raise AssertionError(f"unexpected path: {path}")

                def open_download_stream(self, url: str, **_kw: Any) -> Any:
                    import io

                    return io.BytesIO(rec_bytes if url.endswith("/rec_keep") else call_bytes)

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=_FakeRecClient,  # type: ignore[arg-type]
                start_scheduler=False,
                start_realtime=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = "acct_rec_scope"
                svc._accounts_meta[aid] = {"userId": "100", "nickname": "RecTest", "status": "ok"}
                svc._sessions[aid] = {"userId": "100", "deviceId": "dev1", "cloudCookies": {"serviceToken": "tok"}}
                tid = svc.save_task({
                    "name": "r_scope",
                    "accountId": aid,
                    "taskType": "recorder",
                    "targetDir": "/nas/pool0/u10001/data/MiRec",
                    "selectedCategories": ["recorder", "phonecall"],
                    "dirPreset": "category_ym",
                    "schedule": "manual",
                })["task"]["id"]

                book = svc._get_ledger(aid)
                rec_keep_item = {
                    "id": "rec_keep",
                    "category": "recorder",
                    "fileName": "voice.m4a",
                    "mimeType": "audio/mp4",
                    "size": len(rec_bytes),
                    "sha1": rec_sha,
                    "recordedAtMs": 1700000000000,
                }
                rec_call_item = {
                    "id": "rec_call",
                    "category": "phonecall",
                    "fileName": "call.m4a",
                    "mimeType": "audio/mp4",
                    "size": len(call_bytes),
                    "sha1": call_sha,
                    "recordedAtMs": 1700000000000,
                }
                for item in (rec_keep_item, rec_call_item):
                    book.record_failed_item(
                        task_id=tid,
                        item_id=item["id"],
                        album_id=item["category"],
                        is_shared=False,
                        file_name=item["fileName"],
                        error_code="DOWNLOAD_FAILED",
                        error_message="transient",
                        attempts=1,
                        item_json=json.dumps(item, ensure_ascii=False),
                    )
                book.record_rebuild_conflict(
                    task_id=tid,
                    item_id="rec_conflict",
                    album_id="phonecall",
                    is_shared=False,
                    file_name="conflict.m4a",
                    rel_path="通话录音/conflict.m4a",
                    error_code="REBUILD_CONFLICT",
                    error_message="conflict",
                    item_json=json.dumps({"id": "rec_conflict", "category": "phonecall", "fileName": "conflict.m4a"}),
                    cloud_sha1="b" * 40,
                )

                # Narrow to recorder only -> phonecall ordinary failure must be pruned immediately.
                svc.save_task({
                    "id": tid,
                    "name": "r_scope",
                    "accountId": aid,
                    "taskType": "recorder",
                    "targetDir": "/nas/pool0/u10001/data/MiRec",
                    "selectedCategories": ["recorder"],
                    "dirPreset": "category_ym",
                    "schedule": "manual",
                })
                self.assertEqual(
                    {r["itemId"] for r in svc.list_failed_items(tid)["items"]},
                    {"rec_keep", "rec_conflict"},
                )

                # Re-inject stale phonecall failure and run retry_failed.
                book.record_failed_item(
                    task_id=tid,
                    item_id="rec_call",
                    album_id="phonecall",
                    is_shared=False,
                    file_name="call.m4a",
                    error_code="DOWNLOAD_FAILED",
                    error_message="stale",
                    attempts=1,
                    item_json=json.dumps(rec_call_item, ensure_ascii=False),
                )
                svc.enqueue_task(tid, mode="retry_failed", trigger_type="retry")
                self.assertTrue(svc.run_next_job_sync())

                self.assertEqual(requested_ids, ["rec_keep"])
                runs = svc.list_runs(task_id=tid, limit=1)
                self.assertEqual(runs[0]["status"], "succeeded")
                self.assertEqual(runs[0]["downloadedCount"], 1)
                self.assertEqual(runs[0]["skippedCount"], 0)
                self.assertEqual(runs[0]["failedCount"], 0)
                self.assertEqual({r["itemId"] for r in svc.list_failed_items(tid)["items"]}, {"rec_conflict"})
            finally:
                svc.close()

    def test_drive_save_prunes_and_retry_failed_filters_scope_and_preserves_orphans(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u100" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u100", require_ready=True, require_mount=False)

            keep_bytes = b"drive-keep-bytes"
            keep_sha = hashlib.sha1(keep_bytes).hexdigest()
            drop_bytes = b"drive-drop-bytes"
            drop_sha = hashlib.sha1(drop_bytes).hexdigest()
            root_bytes = b"drive-root-bytes"
            root_sha = hashlib.sha1(root_bytes).hexdigest()
            downloaded_ids: list[str] = []

            class _FakeDriveScopeClient:
                def send_auto_renewal(self) -> bool:
                    return True

                def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                    if "/drive/v2/user/files/download" in path:
                        for fid, sha in (("f_keep", keep_sha), ("f_drop", drop_sha), ("f_root", root_sha)):
                            if fid in path:
                                downloaded_ids.append(fid)
                                return 200, {
                                    "code": 0,
                                    "data": {"downLoads": [{"kss": {"secure_key": "", "blocks": [{"sha1": sha, "urls": [f"https://example.invalid/{fid}"]}]}}]},
                                }
                    raise AssertionError(f"unexpected path: {path}")

                def open_download_stream(self, url: str, **_kw: Any) -> Any:
                    import io

                    if url.endswith("/f_keep"):
                        return io.BytesIO(keep_bytes)
                    if url.endswith("/f_drop"):
                        return io.BytesIO(drop_bytes)
                    return io.BytesIO(root_bytes)

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda _s, _cb: _FakeDriveScopeClient(),  # type: ignore[arg-type,return-value]
                start_scheduler=False,
                start_realtime=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = "acct_drv_scope"
                svc._accounts_meta[aid] = {"userId": "100", "nickname": "DrvTest", "status": "ok"}
                svc._sessions[aid] = {"userId": "100", "deviceId": "dev1", "cloudCookies": {"serviceToken": "tok"}}
                tid = svc.save_task({
                    "name": "d_scope",
                    "accountId": aid,
                    "taskType": "drive",
                    "targetDir": "/nas/pool0/u100/data/MiDrive",
                    "driveScope": "all",
                    "schedule": "manual",
                })["task"]["id"]

                book = svc._get_ledger(aid)
                nodes = [
                    {"id": "d_keep", "parentId": "0", "type": "folder", "name": "保留", "status": "normal", "privacyStatus": "NORMAL"},
                    {"id": "d_drop", "parentId": "0", "type": "folder", "name": "排除", "status": "normal", "privacyStatus": "NORMAL"},
                    {"id": "f_keep", "parentId": "d_keep", "type": "file", "name": "keep.txt", "size": len(keep_bytes), "sha1": keep_sha, "status": "normal", "privacyStatus": "NORMAL"},
                    {"id": "f_drop", "parentId": "d_drop", "type": "file", "name": "drop.txt", "size": len(drop_bytes), "sha1": drop_sha, "status": "normal", "privacyStatus": "NORMAL"},
                    {"id": "f_root", "parentId": "0", "type": "file", "name": "root.txt", "size": len(root_bytes), "sha1": root_sha, "status": "normal", "privacyStatus": "NORMAL"},
                    {"id": "unknown_parent_file", "parentId": "absent_parent", "type": "file", "name": "orphan.txt", "size": 3, "sha1": hashlib.sha1(b"123").hexdigest(), "status": "normal", "privacyStatus": "NORMAL"},
                ]
                book.upsert_drive_nodes(tid, nodes)

                def _seed_drive_failures(include_keep: bool = True, include_orphans: bool = True) -> None:
                    ids = ["f_drop", "f_root"]
                    if include_keep:
                        ids.append("f_keep")
                    if include_orphans:
                        ids.extend(["unknown", "unknown_parent_file"])
                    for fid in ids:
                        book.record_failed_item(
                            task_id=tid,
                            item_id=fid,
                            album_id="0",
                            is_shared=False,
                            file_name=f"{fid}.txt",
                            error_code="DOWNLOAD_FAILED",
                            error_message="transient",
                            attempts=1,
                            item_json=json.dumps({"id": fid}),
                        )

                _seed_drive_failures(include_keep=True, include_orphans=True)
                book.record_rebuild_conflict(
                    task_id=tid,
                    item_id="drv_conflict",
                    album_id="0",
                    is_shared=False,
                    file_name="conflict.txt",
                    rel_path="排除/conflict.txt",
                    error_code="REBUILD_CONFLICT",
                    error_message="conflict",
                    item_json=json.dumps({"id": "drv_conflict"}),
                    cloud_sha1="c" * 40,
                )

                # Narrow to selected folder d_keep only (exclude d_drop and root files).
                svc.save_task({
                    "id": tid,
                    "name": "d_scope",
                    "accountId": aid,
                    "taskType": "drive",
                    "targetDir": "/nas/pool0/u100/data/MiDrive",
                    "driveScope": "selected",
                    "selectedDriveFolderIds": ["d_keep"],
                    "includeDriveRootFiles": False,
                    "schedule": "manual",
                })
                self.assertEqual(
                    {r["itemId"] for r in svc.list_failed_items(tid)["items"]},
                    {"f_keep", "unknown", "unknown_parent_file", "drv_conflict"},
                )

                # Re-inject stale out-of-scope f_drop and f_root failures and run retry_failed.
                _seed_drive_failures(include_keep=False, include_orphans=False)
                svc.enqueue_task(tid, mode="retry_failed", trigger_type="retry")
                self.assertTrue(svc.run_next_job_sync())

                self.assertEqual(downloaded_ids, ["f_keep"])
                runs = svc.list_runs(task_id=tid, limit=1)
                self.assertEqual(runs[0]["status"], "succeeded")
                self.assertEqual(runs[0]["downloadedCount"], 1)
                self.assertEqual(runs[0]["failedCount"], 0)
                self.assertEqual(
                    {r["itemId"] for r in svc.list_failed_items(tid)["items"]},
                    {"unknown", "unknown_parent_file", "drv_conflict"},
                )
            finally:
                svc.close()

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

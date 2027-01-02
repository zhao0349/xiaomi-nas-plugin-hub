"""End-to-end tests for MiCloudBackup private album config changes and zombie/probe handling."""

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


class MiCloudBackupE2EPrivateAndProbeTest(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        _setup_fast_sqlite_ledgers(self)

    def test_gallery_private_path_change_resets_private_cursor_and_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            app_key_b64 = e2ee.b64u_encode(os.urandom(32))

            p_norm = b"normal-album-photo-v1"
            p_priv = b"private-album-photo-v1"
            media_store = {
                "n1": {
                    "item": {
                        "id": "n1",
                        "groupId": "1",
                        "type": "image",
                        "mimeType": "image/jpeg",
                        "fileName": "norm.jpg",
                        "size": len(p_norm),
                        "sha1": hashlib.sha1(p_norm).hexdigest(),
                        "dateTaken": 1700000000000,
                    },
                    "wire_blocks": [p_norm],
                    "storage": {"kss": {"blocks": [{"sha1": hashlib.sha1(p_norm).hexdigest(), "urls": ["mock://n1/0"], "size": len(p_norm)}]}},
                },
                "p1": {
                    "item": {
                        "id": "p1",
                        "groupId": "1000",
                        "type": "image",
                        "mimeType": "image/jpeg",
                        "fileName": "secret.jpg",
                        "size": len(p_priv),
                        "sha1": hashlib.sha1(p_priv).hexdigest(),
                        "dateTaken": 1700000000000,
                    },
                    "wire_blocks": [p_priv],
                    "storage": {"kss": {"blocks": [{"sha1": hashlib.sha1(p_priv).hexdigest(), "urls": ["mock://p1/0"], "size": len(p_priv)}]}},
                },
            }

            class _IncrementalFakeClient(_FakeMiCloudClient):
                def get_json(self, path_and_query: str, *, timeout: float = 30.0, retry_auth: bool = True) -> tuple[int, dict[str, Any]]:
                    parsed = urllib.parse.urlsplit(path_and_query)
                    if parsed.path == "/gallery/allitems":
                        q = urllib.parse.parse_qs(parsed.query)
                        group_id = q.get("groupId", [""])[0]
                        tag = q.get("tag", ["0"])[0]
                        self.allitems_calls.append((group_id, tag))
                        next_tag = "99" if group_id == "1" else "7"
                        if tag == next_tag:
                            return 200, {"code": 0, "data": {"content": [], "syncTag": next_tag, "lastPage": True}}
                        items = [
                            v["item"]
                            for v in self._media_store.values()
                            if str(v["item"].get("groupId") or "") == group_id
                        ]
                        return 200, {"code": 0, "data": {"content": items, "syncTag": next_tag, "lastPage": True}}
                    return super().get_json(path_and_query, timeout=timeout, retry_auth=retry_auth)

            clients: list[_IncrementalFakeClient] = []

            def _factory(s: dict[str, Any], cb: Any) -> _IncrementalFakeClient:
                c = _IncrementalFakeClient(s, cb, app_key_b64, media_store)
                clients.append(c)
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
                base_payload: dict[str, Any] = {
                    "name": "私密路径切换",
                    "accountId": aid,
                    "taskType": "gallery",
                    "targetDir": "/nas/pool0/u10001/data/Mi",
                    "selectedAlbumIds": ["1"],
                    "includePrivateAlbum": True,
                    "privateAlbumConfirmed": True,
                    "privateParentPath": "/nas/pool0/u10001/data/Mi",
                    "privateFolderName": "VaultA",
                    "privateHideDot": True,
                    "dirPreset": "album_flat",
                    "mediaFilter": "image",
                    "schedule": "manual",
                }
                tid = svc.save_task(base_payload)["task"]["id"]
                base_payload["id"] = tid
                svc.enqueue_task(tid)
                self.assertTrue(svc.run_next_job_sync())

                ledger = svc._get_ledger(aid)
                self.assertEqual(ledger.get_cursor(tid, "1"), "99")
                self.assertEqual(ledger.get_cursor(tid, gallery.PRIVATE_ALBUM_ID), "7")
                self.assertIsNotNone(ledger.get_synced_item(tid, "n1"))
                self.assertIsNotNone(ledger.get_synced_item(tid, "p1"))
                self.assertEqual(
                    (pool_mount / "u10001" / "data" / "Mi" / ".VaultA" / "secret.jpg").read_bytes(),
                    p_priv,
                )

                # Seed one regular failed item and one private failed item to confirm only private rows clear.
                ledger.record_failed_item(
                    task_id=tid,
                    item_id="n_fail",
                    album_id="1",
                    is_shared=False,
                    file_name="n_fail.jpg",
                    error_code="ERR",
                    error_message="regular fail",
                    attempts=1,
                    item_json="{}",
                )
                ledger.record_failed_item(
                    task_id=tid,
                    item_id="p_fail",
                    album_id=gallery.PRIVATE_ALBUM_ID,
                    is_shared=False,
                    file_name="p_fail.jpg",
                    error_code="ERR",
                    error_message="private fail",
                    attempts=1,
                    item_json="{}",
                )

                # 1. Change privateParentPath -> resets private cursor & ledger, preserves regular album, populates new dir.
                res_parent = svc.save_task({
                    **base_payload,
                    "privateParentPath": "/nas/pool0/u10001/data/PrivateRoot",
                })
                self.assertTrue(res_parent["cursorReset"])
                self.assertEqual(ledger.get_cursor(tid, "1"), "99")
                self.assertEqual(ledger.get_cursor(tid, gallery.PRIVATE_ALBUM_ID), "0")
                self.assertIsNotNone(ledger.get_synced_item(tid, "n1"))
                self.assertIsNone(ledger.get_synced_item(tid, "p1"))
                failed_ids = {it["itemId"] for it in svc.list_failed_items(tid)["items"]}
                self.assertEqual(failed_ids, {"n_fail"})

                clients[-1].allitems_calls.clear()
                clients[-1].storage_calls.clear()
                svc.enqueue_task(tid)
                self.assertTrue(svc.run_next_job_sync())
                self.assertIn(("1", "99"), clients[-1].allitems_calls)
                self.assertIn(("1000", "0"), clients[-1].allitems_calls)
                self.assertEqual(clients[-1].storage_calls, ["p1"])
                self.assertEqual(
                    (pool_mount / "u10001" / "data" / "PrivateRoot" / ".VaultA" / "secret.jpg").read_bytes(),
                    p_priv,
                )
                self.assertEqual(ledger.get_cursor(tid, gallery.PRIVATE_ALBUM_ID), "7")

                # 2. Change privateFolderName -> resets private cursor & ledger, populates new folder.
                res_folder = svc.save_task({
                    **base_payload,
                    "privateParentPath": "/nas/pool0/u10001/data/PrivateRoot",
                    "privateFolderName": "VaultB",
                })
                self.assertTrue(res_folder["cursorReset"])
                self.assertEqual(ledger.get_cursor(tid, "1"), "99")
                self.assertEqual(ledger.get_cursor(tid, gallery.PRIVATE_ALBUM_ID), "0")
                self.assertIsNone(ledger.get_synced_item(tid, "p1"))
                svc.enqueue_task(tid)
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(
                    (pool_mount / "u10001" / "data" / "PrivateRoot" / ".VaultB" / "secret.jpg").read_bytes(),
                    p_priv,
                )

                # 3. Change privateHideDot (True -> False) -> resets private cursor & ledger, populates non-dot folder.
                res_dot = svc.save_task({
                    **base_payload,
                    "privateParentPath": "/nas/pool0/u10001/data/PrivateRoot",
                    "privateFolderName": "VaultB",
                    "privateHideDot": False,
                })
                self.assertTrue(res_dot["cursorReset"])
                self.assertEqual(ledger.get_cursor(tid, "1"), "99")
                self.assertEqual(ledger.get_cursor(tid, gallery.PRIVATE_ALBUM_ID), "0")
                self.assertIsNone(ledger.get_synced_item(tid, "p1"))
                svc.enqueue_task(tid)
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(
                    (pool_mount / "u10001" / "data" / "PrivateRoot" / "VaultB" / "secret.jpg").read_bytes(),
                    p_priv,
                )

                # 4. Toggle includePrivateAlbum off and back on at the SAME path -> preserves private state.
                res_off = svc.save_task({
                    **base_payload,
                    "includePrivateAlbum": False,
                })
                self.assertFalse(res_off["cursorReset"])
                self.assertEqual(ledger.get_cursor(tid, gallery.PRIVATE_ALBUM_ID), "7")
                self.assertIsNotNone(ledger.get_synced_item(tid, "p1"))

                res_same_on = svc.save_task({
                    **base_payload,
                    "privateParentPath": "/nas/pool0/u10001/data/PrivateRoot",
                    "privateFolderName": "VaultB",
                    "privateHideDot": False,
                })
                self.assertFalse(res_same_on["cursorReset"])
                self.assertEqual(ledger.get_cursor(tid, gallery.PRIVATE_ALBUM_ID), "7")
                self.assertIsNotNone(ledger.get_synced_item(tid, "p1"))

                # 5. Atomic rollback if config save fails during reset_private.
                with mock.patch.object(svc, "_save_config_locked", side_effect=OSError("disk full")):
                    with self.assertRaises(service.MiCloudError) as ctx_fail:
                        svc.save_task({
                            **base_payload,
                            "privateParentPath": "/nas/pool0/u10001/data/PrivateRoot",
                            "privateFolderName": "VaultRollback",
                            "privateHideDot": False,
                        })
                self.assertEqual(ctx_fail.exception.code, "TASK_TARGET_CONFIG_SAVE_FAILED")
                self.assertEqual(ledger.get_cursor(tid, gallery.PRIVATE_ALBUM_ID), "7")
                self.assertIsNotNone(ledger.get_synced_item(tid, "p1"))
                self.assertEqual(
                    svc._public_task_view(tid)["privateEffectivePath"],
                    "/nas/pool0/u10001/data/PrivateRoot/VaultB",
                )

                # 6a. Atomic rollback if config save fails during simultaneous filter_expands ("image" -> "all") and priv_changed.
                with mock.patch.object(svc, "_save_config_locked", side_effect=OSError("disk full")):
                    with self.assertRaises(service.MiCloudError) as ctx_both_fail:
                        svc.save_task({
                            **base_payload,
                            "privateParentPath": "/nas/pool0/u10001/data/PrivateRoot",
                            "privateFolderName": "VaultCRollback",
                            "privateHideDot": False,
                            "mediaFilter": "all",
                        })
                self.assertEqual(ctx_both_fail.exception.code, "TASK_TARGET_CONFIG_SAVE_FAILED")
                self.assertEqual(ledger.get_cursor(tid, "1"), "99")
                self.assertEqual(ledger.get_cursor(tid, gallery.PRIVATE_ALBUM_ID), "7")
                self.assertIsNotNone(ledger.get_synced_item(tid, "n1"))
                self.assertIsNotNone(ledger.get_synced_item(tid, "p1"))
                view_after_fail = svc._public_task_view(tid)
                self.assertEqual(
                    view_after_fail["privateEffectivePath"],
                    "/nas/pool0/u10001/data/PrivateRoot/VaultB",
                )
                self.assertEqual(view_after_fail["mediaFilter"], "image")

                # 6b. Simultaneous filter_expands ("image" -> "all") and priv_changed resets both cursors & private ledger.
                res_both = svc.save_task({
                    **base_payload,
                    "privateParentPath": "/nas/pool0/u10001/data/PrivateRoot",
                    "privateFolderName": "VaultC",
                    "privateHideDot": False,
                    "mediaFilter": "all",
                })
                self.assertTrue(res_both["cursorReset"])
                self.assertEqual(ledger.get_cursor(tid, "1"), "0")
                self.assertEqual(ledger.get_cursor(tid, gallery.PRIVATE_ALBUM_ID), "0")
                self.assertIsNotNone(ledger.get_synced_item(tid, "n1"))
                self.assertIsNone(ledger.get_synced_item(tid, "p1"))
                svc.enqueue_task(tid)
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(
                    (pool_mount / "u10001" / "data" / "PrivateRoot" / "VaultC" / "secret.jpg").read_bytes(),
                    p_priv,
                )
            finally:
                svc.close()

    def test_gallery_same_path_private_and_regular_album_reenable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data" / "Mi").mkdir(parents=True)
            (pool_mount / "u10001" / "data" / "PrivateRoot").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            app_key_b64 = e2ee.b64u_encode(os.urandom(32))

            def _make_entry(iid: str, group_id: str, fname: str, payload: bytes) -> dict[str, Any]:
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
                    "storage": {
                        "kss": {"blocks": [{"sha1": sha, "urls": [f"mock://{iid}/0"], "size": len(payload)}]},
                    },
                }

            p_norm1 = b"normal-album-1"
            p_norm2 = b"normal-album-2"
            p_priv = b"private-synced-item"
            p_priv_fail = b"private-failed-item"
            media_store = {
                "n1": _make_entry("n1", "1", "cam.jpg", p_norm1),
                "n2": _make_entry("n2", "2", "shot.jpg", p_norm2),
                "p1": _make_entry("p1", gallery.PRIVATE_ALBUM_ID, "secret.jpg", p_priv),
            }
            album_tags = {"1": "99", "2": "55", gallery.PRIVATE_ALBUM_ID: "7"}

            class _IncrementalFakeClient(_FakeMiCloudClient):
                def __init__(self, *args: Any, **kwargs: Any) -> None:
                    super().__init__(*args, **kwargs)
                    self.allitems_calls: list[tuple[str, str]] = []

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
                                    {"albumId": "2", "name": "截图", "mediaCount": 1},
                                    {"albumId": gallery.PRIVATE_ALBUM_ID, "name": "私密相册", "mediaCount": 2},
                                ],
                                "isLastPage": True,
                            },
                        }
                    if parsed.path == "/gallery/allitems":
                        group_id = q.get("groupId", ["1"])[0]
                        tag = q.get("tag", ["0"])[0]
                        self.allitems_calls.append((group_id, tag))
                        next_tag = album_tags.get(group_id, "1")
                        if tag == next_tag:
                            return 200, {"code": 0, "data": {"content": [], "syncTag": next_tag, "lastPage": True}}
                        items = [
                            v["item"]
                            for v in self._media_store.values()
                            if str(v["item"].get("groupId") or "") == group_id
                        ]
                        return 200, {"code": 0, "data": {"content": items, "syncTag": next_tag, "lastPage": True}}
                    return super().get_json(path_and_query, timeout=timeout, retry_auth=retry_auth)

            clients: list[_IncrementalFakeClient] = []

            def _factory(s: dict[str, Any], cb: Any) -> _IncrementalFakeClient:
                c = _IncrementalFakeClient(s, cb, app_key_b64, media_store)
                clients.append(c)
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
                base_payload: dict[str, Any] = {
                    "name": "同路径与普通相册同时重启用",
                    "accountId": aid,
                    "taskType": "gallery",
                    "targetDir": "/nas/pool0/u10001/data/Mi",
                    "selectedAlbumIds": ["1", "2"],
                    "includePrivateAlbum": True,
                    "privateAlbumConfirmed": True,
                    "privateParentPath": "/nas/pool0/u10001/data/PrivateRoot",
                    "privateFolderName": "VaultSame",
                    "privateHideDot": False,
                    "dirPreset": "album_flat",
                    "mediaFilter": "all",
                    "schedule": "manual",
                }
                tid = svc.save_task(base_payload)["task"]["id"]
                base_payload["id"] = tid
                svc.enqueue_task(tid)
                self.assertTrue(svc.run_next_job_sync())

                ledger = svc._get_ledger(aid)
                self.assertEqual(ledger.get_cursor(tid, "1"), "99")
                self.assertEqual(ledger.get_cursor(tid, "2"), "55")
                self.assertEqual(ledger.get_cursor(tid, gallery.PRIVATE_ALBUM_ID), "7")
                self.assertIsNotNone(ledger.get_synced_item(tid, "p1"))

                # Disable regular album "2" and private album (no failed items -> cursors stay 99/55/7).
                res_off = svc.save_task({
                    **base_payload,
                    "selectedAlbumIds": ["1"],
                    "includePrivateAlbum": False,
                })
                self.assertFalse(res_off["cursorReset"])
                self.assertEqual(ledger.get_cursor(tid, "1"), "99")
                self.assertEqual(ledger.get_cursor(tid, "2"), "55")
                self.assertEqual(ledger.get_cursor(tid, gallery.PRIVATE_ALBUM_ID), "7")

                # Re-enable regular album "2" AND private album at the SAME path together:
                # regular album "2" resets per #346 (cursorReset=True), while same-path historical
                # private album preserves its cursor ("7") and synced_items.
                res_both_on = svc.save_task({
                    **base_payload,
                    "selectedAlbumIds": ["1", "2"],
                    "includePrivateAlbum": True,
                })
                self.assertTrue(res_both_on["cursorReset"])
                self.assertEqual(ledger.get_cursor(tid, "1"), "99")
                self.assertEqual(ledger.get_cursor(tid, "2"), "0")
                self.assertEqual(ledger.get_cursor(tid, gallery.PRIVATE_ALBUM_ID), "7")
                self.assertIsNotNone(ledger.get_synced_item(tid, "p1"))

                clients[-1].allitems_calls.clear()
                clients[-1].storage_calls.clear()
                svc.enqueue_task(tid)
                self.assertTrue(svc.run_next_job_sync())
                self.assertIn(("1", "99"), clients[-1].allitems_calls)
                self.assertIn(("2", "0"), clients[-1].allitems_calls)
                self.assertIn((gallery.PRIVATE_ALBUM_ID, "7"), clients[-1].allitems_calls)
                self.assertEqual(clients[-1].storage_calls, [])

                # Scope-pruned private failure invalidates private cursor to "0"; re-enabling at
                # the SAME path with historical p1 must NOT restore the old cursor and must recover p_fail.
                media_store["p_fail"] = _make_entry("p_fail", gallery.PRIVATE_ALBUM_ID, "retry_secret.jpg", p_priv_fail)
                ledger.record_failed_item(
                    task_id=tid,
                    item_id="p_fail",
                    album_id=gallery.PRIVATE_ALBUM_ID,
                    is_shared=False,
                    file_name="retry_secret.jpg",
                    error_code="ERR",
                    error_message="private transient fail",
                    attempts=1,
                    item_json=json.dumps(media_store["p_fail"]["item"]),
                )
                svc.save_task({
                    **base_payload,
                    "selectedAlbumIds": ["1", "2"],
                    "includePrivateAlbum": False,
                })
                self.assertEqual(svc.list_failed_items(tid)["items"], [])
                self.assertEqual(ledger.get_cursor(tid, gallery.PRIVATE_ALBUM_ID), "0")

                res_same_after_prune = svc.save_task({
                    **base_payload,
                    "selectedAlbumIds": ["1", "2"],
                    "includePrivateAlbum": True,
                })
                self.assertFalse(res_same_after_prune["cursorReset"])
                self.assertEqual(ledger.get_cursor(tid, gallery.PRIVATE_ALBUM_ID), "0")
                self.assertIsNotNone(ledger.get_synced_item(tid, "p1"))

                clients[-1].allitems_calls.clear()
                clients[-1].storage_calls.clear()
                svc.enqueue_task(tid)
                self.assertTrue(svc.run_next_job_sync())
                self.assertIn((gallery.PRIVATE_ALBUM_ID, "0"), clients[-1].allitems_calls)
                self.assertEqual(clients[-1].storage_calls, ["p_fail"])
                self.assertEqual(
                    (pool_mount / "u10001" / "data" / "PrivateRoot" / "VaultSame" / "retry_secret.jpg").read_bytes(),
                    p_priv_fail,
                )
            finally:
                svc.close()

    def test_forget_zombie_report_batch_status_order_verify_401_and_cloud_probe_fallback(self) -> None:
        # 1. gallery.check_item_exists_on_cloud fallback matrix
        class _ProbeStubClient:
            def __init__(self, responses: dict[str, tuple[int, dict[str, Any]]]) -> None:
                self._responses = responses

            def get_json(self, path_and_query: str, *, timeout: float = 30.0, retry_auth: bool = True):
                parsed = urllib.parse.urlsplit(path_and_query)
                return self._responses[parsed.path]

        item = {"id": "p_1", "type": "image"}
        # primary 50050, fallback 502 -> fail-open STORAGE_META_FAILED
        with self.assertRaises(auth.MiCloudError) as ctx1:
            gallery.check_item_exists_on_cloud(
                _ProbeStubClient({
                    "/gallery/image/storage": (200, {"code": 50050, "result": "error"}),
                    "/gallery/video/storage": (502, {"code": 502, "result": "error"}),
                }),
                item,
                is_shared=False,
                allow_type_fallback=True,
            )
        self.assertEqual(ctx1.exception.code, "STORAGE_META_FAILED")

        # primary 502, fallback 50050 -> fail-open STORAGE_META_FAILED
        with self.assertRaises(auth.MiCloudError) as ctx2:
            gallery.check_item_exists_on_cloud(
                _ProbeStubClient({
                    "/gallery/image/storage": (502, {"code": 502, "result": "error"}),
                    "/gallery/video/storage": (200, {"code": 50050, "result": "error"}),
                }),
                item,
                is_shared=False,
                allow_type_fallback=True,
            )
        self.assertEqual(ctx2.exception.code, "STORAGE_META_FAILED")

        # both 50050 -> False
        self.assertFalse(
            gallery.check_item_exists_on_cloud(
                _ProbeStubClient({
                    "/gallery/image/storage": (200, {"code": 50050, "result": "error"}),
                    "/gallery/video/storage": (200, {"code": 50050, "result": "error"}),
                }),
                item,
                is_shared=False,
                allow_type_fallback=True,
            )
        )

        # primary 50050, fallback valid kss -> True
        self.assertTrue(
            gallery.check_item_exists_on_cloud(
                _ProbeStubClient({
                    "/gallery/image/storage": (200, {"code": 50050, "result": "error"}),
                    "/gallery/video/storage": (200, {"code": 0, "data": {"kss": {"blocks": []}}}),
                }),
                item,
                is_shared=False,
                allow_type_fallback=True,
            )
        )

        # 2. Service regressions: P1 zombie forget, P2-1 batch order, P2-2 verify probe 401
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            app_key_b64 = e2ee.b64u_encode(os.urandom(32))

            p_a = b"alpha-bytes-123"
            p_b = b"beta-bytes-456"
            media_store = {}
            for iid, fname, data in (("b_a", "a.jpg", p_a), ("b_b", "b.jpg", p_b)):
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
                        "status": "custom",
                    },
                    "wire_blocks": [data],
                    "storage": {"kss": {"blocks": [{"sha1": sha, "urls": [f"mock://{iid}/0"], "size": len(data)}]}},
                }

            batch_override: list[dict[str, Any]] | None = None
            storage_return_401 = False

            class _EdgeFakeClient(_FakeMiCloudClient):
                def get_json(self, path_and_query: str, *, timeout: float = 30.0, retry_auth: bool = True):
                    parsed = urllib.parse.urlsplit(path_and_query)
                    if parsed.path == "/gallery/allitems" and batch_override is not None:
                        return 200, {
                            "code": 0,
                            "data": {"content": list(batch_override), "syncTag": "99", "lastPage": True},
                        }
                    if parsed.path.endswith("/storage") and storage_return_401:
                        return 401, {"code": 401, "result": "error"}
                    return super().get_json(path_and_query, timeout=timeout, retry_auth=retry_auth)

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda s, cb: _EdgeFakeClient(s, cb, app_key_b64, media_store),
                start_scheduler=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = svc.import_credentials({"userId": "123456789", "passToken": "pt"})["account"]["accountId"]
                tid = svc.save_task({
                    "name": "边界回归",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/Mi",
                    "selectedAlbumIds": ["1"],
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })["task"]["id"]
                svc.enqueue_task(tid)
                self.assertTrue(svc.run_next_job_sync())

                ledger = svc._get_ledger(aid)
                alb_dir = pool_mount / "u10001" / "data" / "Mi" / "相机"

                # P2-1: same batch custom -> deleted ends cloudDeleted=True; deleted -> custom ends False
                ledger.set_cursor(tid, "1", "0")
                item_a_custom = dict(media_store["b_a"]["item"], status="custom")
                item_a_deleted = dict(media_store["b_a"]["item"], status="deleted")
                item_b_deleted = dict(media_store["b_b"]["item"], status="deleted")
                item_b_custom = dict(media_store["b_b"]["item"], status="custom")
                batch_override = [item_a_custom, item_a_deleted, item_b_deleted, item_b_custom]
                svc.enqueue_task(tid)
                self.assertTrue(svc.run_next_job_sync())
                self.assertTrue(ledger.get_synced_item(tid, "b_a")["cloudDeleted"])
                self.assertFalse(ledger.get_synced_item(tid, "b_b")["cloudDeleted"])
                # Even if b_a local file were absent, custom -> deleted must NOT re-download it into active state.
                batch_override = None

                # P1: zombie verify_report entry whose synced_items row is already gone
                ledger.save_verify_report(
                    tid,
                    {
                        "taskId": tid,
                        "mode": "quick",
                        "status": "succeeded",
                        "checkedAt": int(time.time()),
                        "totalChecked": 2,
                        "okCount": 1,
                        "missingCount": 1,
                        "mismatchCount": 0,
                        "suspectedCorruptedCount": 0,
                        "unreadableCount": 0,
                        "prunedDeletedCount": 0,
                        "truncated": False,
                        "items": [
                            {
                                "itemId": "zombie_gone",
                                "albumId": "1",
                                "isShared": False,
                                "fileName": "zombie.jpg",
                                "relPath": "相机/zombie.jpg",
                                "logicalPath": "/nas/pool0/u10001/data/Mi/相机/zombie.jpg",
                                "status": "missing",
                                "expectedSize": 100,
                                "actualSize": None,
                                "suspectedCorrupted": False,
                                "cloudDeleted": True,
                                "defaultAction": "skip",
                            }
                        ],
                    },
                )
                self.assertIsNone(ledger.get_synced_item(tid, "zombie_gone"))
                svc.enqueue_repair(tid, [{"itemId": "zombie_gone", "action": "forget"}])
                self.assertTrue(svc.run_next_job_sync())
                zrep = svc.get_verify_report(tid)["report"]
                self.assertEqual(zrep["items"], [])
                self.assertEqual(zrep["prunedDeletedCount"], 1)
                self.assertEqual(zrep["missingCount"], 0)

                # P2-2: verify online probe hitting 401 stays fail-open AND marks account auth_expired
                (alb_dir / "b.jpg").unlink()
                storage_return_401 = True
                reconcile_calls = 0
                orig_reconcile = svc._reconcile_realtime

                def _spy_reconcile() -> None:
                    nonlocal reconcile_calls
                    reconcile_calls += 1
                    orig_reconcile()

                svc._reconcile_realtime = _spy_reconcile  # type: ignore[method-assign]
                svc.enqueue_verify(tid, verify_mode="quick")
                self.assertTrue(svc.run_next_job_sync())
                vrep = svc.get_verify_report(tid)["report"]
                self.assertEqual(vrep["missingCount"], 1)
                self.assertEqual([it["itemId"] for it in vrep["items"]], ["b_b"])
                acct_state = svc.get_state()["accounts"][0]
                self.assertEqual(acct_state["status"], "auth_expired")
                self.assertGreaterEqual(reconcile_calls, 1)
            finally:
                svc.close()


if __name__ == "__main__":
    unittest.main()

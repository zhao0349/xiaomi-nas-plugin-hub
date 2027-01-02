"""Gallery private album historical repair, path-change cursor reset, and re-enable tests."""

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




class MiCloudBackupGalleryPrivateTest(MiCloudTestCase):

    def test_repair_historical_private_album_after_config_change(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            app_key_b64 = e2ee.b64u_encode(os.urandom(32))

            p_norm = b"normal-album-photo"
            p_priv = b"private-album-photo"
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
                    "name": "私密变更补拉",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/Mi",
                    "selectedAlbumIds": ["1"],
                    "includePrivateAlbum": True,
                    "privateAlbumConfirmed": True,
                    "privateParentPath": "/nas/pool0/u10001/data/Mi",
                    "privateFolderName": "OldSecret",
                    "privateHideDot": True,
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })["task"]["id"]
                svc.enqueue_task(tid)
                self.assertTrue(svc.run_next_job_sync())

                old_priv_dir = pool_mount / "u10001" / "data" / "Mi" / ".OldSecret"
                norm_file = pool_mount / "u10001" / "data" / "Mi" / "相机" / "norm.jpg"
                self.assertEqual((old_priv_dir / "secret.jpg").read_bytes(), p_priv)
                self.assertEqual(norm_file.read_bytes(), p_norm)

                # Scenario A: disable includePrivateAlbum, remove both files & .OldSecret dir, then repair both.
                svc.save_task({
                    "id": tid,
                    "name": "私密变更补拉",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/Mi",
                    "selectedAlbumIds": ["1"],
                    "includePrivateAlbum": False,
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })
                (old_priv_dir / "secret.jpg").unlink()
                old_priv_dir.rmdir()
                norm_file.unlink()
                svc.enqueue_verify(tid, verify_mode="quick")
                self.assertTrue(svc.run_next_job_sync())
                svc.enqueue_repair(tid, [{"itemId": "p1", "action": "redownload"}, {"itemId": "n1", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual((old_priv_dir / "secret.jpg").read_bytes(), p_priv)
                self.assertEqual(norm_file.read_bytes(), p_norm)

                # Scenario B: re-enabling private album at the SAME path preserves historical p1 for repair,
                # while switching to a NEW folder name resets private state and syncs into .NewSecret.
                res_same = svc.save_task({
                    "id": tid,
                    "name": "私密变更补拉",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/Mi",
                    "selectedAlbumIds": ["1"],
                    "includePrivateAlbum": True,
                    "privateAlbumConfirmed": True,
                    "privateParentPath": "/nas/pool0/u10001/data/Mi",
                    "privateFolderName": "OldSecret",
                    "privateHideDot": True,
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })
                self.assertFalse(res_same["cursorReset"])
                (old_priv_dir / "secret.jpg").unlink()
                old_priv_dir.rmdir()
                svc.enqueue_repair(tid, [{"itemId": "p1", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual((old_priv_dir / "secret.jpg").read_bytes(), p_priv)

                res_new = svc.save_task({
                    "id": tid,
                    "name": "私密变更补拉",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/Mi",
                    "selectedAlbumIds": ["1"],
                    "includePrivateAlbum": True,
                    "privateAlbumConfirmed": True,
                    "privateParentPath": "/nas/pool0/u10001/data/Mi",
                    "privateFolderName": "NewSecret",
                    "privateHideDot": True,
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })
                self.assertTrue(res_new["cursorReset"])
                new_priv_dir = pool_mount / "u10001" / "data" / "Mi" / ".NewSecret"
                svc.enqueue_task(tid)
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual((new_priv_dir / "secret.jpg").read_bytes(), p_priv)

                # Scenario C: tampered historical private rel_path fails individually without aborting valid normal item.
                ledger = svc._get_ledger(aid)
                with ledger._lock:
                    ledger._conn.execute(
                        "UPDATE synced_items SET rel_path = ? WHERE task_id = ? AND item_id = ?",
                        ("/nas/pool0/u10001/data/.xmhub-micloud-tmp/bad.jpg", tid, "p1"),
                    )
                    ledger._conn.commit()
                norm_file.unlink()
                svc.enqueue_verify(tid, verify_mode="quick")
                self.assertTrue(svc.run_next_job_sync())
                svc.enqueue_repair(tid, [{"itemId": "p1", "action": "redownload"}, {"itemId": "n1", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(norm_file.read_bytes(), p_norm)
                self.assertEqual(ledger.count_failed(tid), 0)
                rep_c = svc.get_verify_report(tid)["report"]
                rep_c_by_id = {it["itemId"]: it for it in rep_c["items"]}
                self.assertIn("p1", rep_c_by_id)
                self.assertNotIn("n1", rep_c_by_id)
                self.assertTrue(rep_c_by_id["p1"].get("error"))
            finally:
                svc.close()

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

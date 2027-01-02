"""Recorder sync, E2EE, sidecar/ID3, repair, staging cleanup, and zombie report tests."""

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




class MiCloudBackupRecorderDomainTest(MiCloudTestCase):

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

    def test_recorder_parser_paths_sidecar_whitelist_and_id3_guard(self) -> None:
        # 1. Official right-to-left parsing, xx@ stripping, contact/phone extraction, extraInfo whitelist
        raw_call = {
            "id": "90000000000000001",
            "ver": "90000000000000002",
            "sha1": "A" * 40,
            "size": 254496,
            "name": "01@Alice(13800138000)_20261201101500.mp3_63_1_1796091300000_1796091365000",
            "extraInfo": json.dumps(
                {
                    "mark": "重要沟通",
                    "time": 12,
                    "appType": 0,
                    "appTypeTime": 0,
                    "encryptInfo": {"encryptedRecordKey": "SECRET_MUST_NOT_LEAK"},
                }
            ),
        }
        p_call = recorder.parse_recorder_item(raw_call)
        self.assertEqual(p_call["category"], "phonecall")
        self.assertEqual(p_call["categoryLabel"], "通话录音")
        self.assertEqual(p_call["durationSec"], 63)
        self.assertEqual(p_call["contactName"], "Alice")
        self.assertEqual(p_call["phoneNumber"], "13800138000")
        self.assertEqual(p_call["fileName"], "Alice(13800138000)_20261201101500.mp3")
        self.assertNotIn("encryptInfo", p_call)

        raw_app = {
            "id": "90000000000000003",
            "size": 1503808,
            "name": "微信录音 DemoUser_20261202140000.aac_62_3_1796191200000_1796191265000",
            "extraInfo": json.dumps({"appType": 1, "appTypeTime": 1796191200000, "mark": ""}),
        }
        p_app = recorder.parse_recorder_item(raw_app)
        self.assertEqual(p_app["category"], "app")
        self.assertEqual(p_app["appLabel"], "微信")
        self.assertEqual(p_app["extension"], "aac")

        raw_legacy = {
            "id": "90000000000000004",
            "size": 30_000,
            "name": "memo_a_b.amr_0_1700000000000_1700000010000",
        }
        p_legacy = recorder.parse_recorder_item(raw_legacy)
        self.assertEqual(p_legacy["category"], "recorder")
        self.assertEqual(p_legacy["durationSec"], 10)
        self.assertEqual(p_legacy["fileName"], "memo_a_b.amr")

        # 2. All 5 recorder dir presets
        ts_ms = int(datetime(2026, 12, 15, 10, 0, 0).timestamp() * 1000)
        self.assertEqual(paths.compute_recorder_rel_path("category_ym", "phonecall", "a.mp3", ts_ms), ("通话录音", "2026-12", "a.mp3"))
        self.assertEqual(paths.compute_recorder_rel_path("category_flat", "app", "a.aac", ts_ms), ("应用录音", "a.aac"))
        self.assertEqual(paths.compute_recorder_rel_path("ym_category", "fm", "a.mp3", ts_ms), ("2026-12", "FM 录音", "a.mp3"))
        self.assertEqual(paths.compute_recorder_rel_path("ym_flat", "recorder", "a.m4a", ts_ms), ("2026-12", "a.m4a"))
        self.assertEqual(paths.compute_recorder_rel_path("flat", "recorder", "a.m4a", ts_ms), ("a.m4a",))

        # 3. Sidecar whitelist rejects encryptInfo
        sidecar = audio_meta.build_recorder_sidecar_dict({**p_call, "encryptInfo": {"secret": "x"}})
        self.assertNotIn("encryptInfo", json.dumps(sidecar))
        self.assertEqual(sidecar["schema"], "xmhub.micloudbackup.recorder.v1")
        self.assertEqual(sidecar["mark"], "重要沟通")

        # 4. MP3-only ID3v2.3 detection strictly rejects ADTS AAC, existing ID3v2, M4A, AMR, WAV
        self.assertTrue(audio_meta.is_raw_mp3_without_id3v2(b"\xff\xfb\x90\x00"))
        self.assertFalse(audio_meta.is_raw_mp3_without_id3v2(b"\xff\xf1\x50\x80"))  # ADTS AAC
        self.assertFalse(audio_meta.is_raw_mp3_without_id3v2(b"ID3\x03\x00\x00\x00\x00\x00\x00"))
        self.assertFalse(audio_meta.is_raw_mp3_without_id3v2(b"\x00\x00\x00\x18ftypM4A "))
        self.assertFalse(audio_meta.is_raw_mp3_without_id3v2(b"#!AMR\n"))
        self.assertFalse(audio_meta.is_raw_mp3_without_id3v2(b"RIFF\x24\x00\x00\x00WAVE"))

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            staging = tdir / ".tmp"
            staging.mkdir()
            raw_mp3 = tdir / "call.mp3"
            raw_payload = b"\xff\xfb\x90\x00" + b"\x11" * 2048
            raw_mp3.write_bytes(raw_payload)
            modified, new_size, new_sha1 = audio_meta.backfill_mp3_id3v23_file(raw_mp3, staging, p_call)
            self.assertTrue(modified)
            final_bytes = raw_mp3.read_bytes()
            self.assertTrue(final_bytes.startswith(b"ID3\x03\x00\x00"))
            self.assertTrue(final_bytes.endswith(raw_payload))
            self.assertEqual(new_size, len(final_bytes))
            self.assertEqual(new_sha1, hashlib.sha1(final_bytes).hexdigest())
            # Second run must skip because ID3v2 header is already present
            mod2, _, _ = audio_meta.backfill_mp3_id3v23_file(raw_mp3, staging, p_call)
            self.assertFalse(mod2)
            # Non-MP3 (even if renamed .mp3) must be untouched
            fake_adts = tdir / "adts.mp3"
            adts_bytes = b"\xff\xf1\x50\x80" + b"\x22" * 512
            fake_adts.write_bytes(adts_bytes)
            mod3, _, _ = audio_meta.backfill_mp3_id3v23_file(fake_adts, staging, p_app)
            self.assertFalse(mod3)
            self.assertEqual(fake_adts.read_bytes(), adts_bytes)

    def test_recorder_service_e2ee_sync_sidecar_id3_verify_50202_and_repair(self) -> None:
        app_key_b64 = e2ee.b64u_encode(os.urandom(32))
        app_key_ver = 10002

        mp3_plain = b"\xff\xfb\x90\x00" + b"M" * 4096
        mp3_sha = hashlib.sha1(mp3_plain).hexdigest()
        rec_key = os.urandom(32)
        rec_iv = os.urandom(16)
        enc_rk_b64 = _encrypt_record_key_be(rec_key, rec_iv, app_key_b64)
        with crypto_openssl.Aes256CtrStream(rec_key, e2ee.calc_block_iv(rec_iv, 0), encrypt=True) as aes:
            mp3_ct = aes.update(mp3_plain) + aes.finalize()

        m4a_plain = b"\x00\x00\x00\x18ftypM4A " + b"A" * 2048
        m4a_sha = hashlib.sha1(m4a_plain).hexdigest()
        rc4_key = os.urandom(16)
        m4a_ct = crypto_openssl.Rc4Stream(rc4_key).update(m4a_plain)

        deleted_ids: set[str] = set()
        raw_cloud_items = [
            {
                "id": "rec_mp3_1",
                "ver": "1",
                "sha1": mp3_sha,
                "size": len(mp3_plain),
                "name": "DemoCaller(13800000000)_20261210093000.mp3_15_1_1796866200000_1796866220000",
                "extraInfo": json.dumps({"mark": "回访", "appType": 0, "encryptInfo": {"leak": "NEVER"}}),
            },
            {
                "id": "rec_m4a_2",
                "ver": "1",
                "sha1": m4a_sha,
                "size": len(m4a_plain),
                "name": "语音备忘.m4a_30_0_1796866300000_1796866335000",
                "extraInfo": json.dumps({"mark": "", "appType": 0}),
            },
        ]


        class _FakeClient:
            def __init__(self, session: dict[str, Any], _cb: Any = None) -> None:
                self.session = session

            def common_check(self) -> dict[str, Any]:
                return {"http": 200, "code": 0}

            def send_auto_renewal(self) -> bool:
                return True

            def get_json(self, path: str, **_kwargs: Any) -> tuple[int, dict[str, Any]]:
                if path.startswith("/status/lite/profile"):
                    return 200, {"code": 0, "data": {"nickname": "测试录音账号"}}
                if path.startswith("/status/lite/alldetail"):
                    return 200, {"code": 0, "data": {"used": 0, "totalQuota": 1000}}
                if path.startswith("/mic/keybag/v1/getEncInfo"):
                    return 200, {"code": 0, "data": {"e2eeStatus": "open", "maxAppkey": {"appKeyVersion": app_key_ver}}}
                if path.startswith("/sfs/ns/recorder/dir/0/list"):
                    active = [it for it in raw_cloud_items if it["id"] not in deleted_ids]
                    return 200, {"code": 0, "data": {"list": active}}
                if "/sfs/ns/recorder/file/rec_mp3_1/block/storage" in path:
                    if "rec_mp3_1" in deleted_ids:
                        return 200, {"code": 50202, "result": "error", "reason": "file not found"}
                    return 200, {
                        "code": 0,
                        "data": {
                            "kss": {"blocks": [{"sha1": mp3_sha, "size": len(mp3_plain), "urls": ["https://c.xmssdn.micloud.mi.com/mp3"]}]},
                            "encryptInfo": {
                                "appKeyVersion": app_key_ver,
                                "encryptedRecordKey": enc_rk_b64,
                                "recordIV": e2ee.b64u_encode(rec_iv),
                            },
                        },
                    }
                if "/sfs/ns/recorder/file/rec_m4a_2/block/storage" in path:
                    if "rec_m4a_2" in deleted_ids:
                        return 200, {"code": 50202, "result": "error", "reason": "file not found"}
                    return 200, {
                        "code": 0,
                        "data": {
                            "kss": {
                                "secure_key": rc4_key.hex(),
                                "blocks": [{"sha1": m4a_sha, "size": len(m4a_plain), "urls": ["https://c.xmssdn.micloud.mi.com/m4a"]}],
                            }
                        },
                    }
                raise AssertionError(f"unexpected path: {path}")

            def open_download_stream(self, url: str, **_kwargs: Any) -> Any:
                return _make_fake_response(mp3_ct if url.endswith("/mp3") else m4a_ct)

        notifier = FakeNotifier()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda s, cb: _FakeClient(s, cb),
                start_scheduler=False,
                retry_backoff_sec=0.0,
                notification_reporter=notifier,
                start_realtime=False,
            )
            try:
                acct = svc._finalize_login(
                    {"userId": "100010001", "deviceId": "wb_rec", "accountCookies": {"passToken": "p"}, "cloudCookies": {"serviceToken": "s"}},
                    None,
                )
                aid = acct["accountId"]
                # Populate ONLY micloud key namespace to confirm recorder uses micloud keys (not gallery)
                svc._e2ee_keys[aid] = {
                    "maxAppKeyVersion": app_key_ver,
                    "gallery": [],
                    "micloud": [{"appKeyVersion": app_key_ver, "appKey": app_key_b64}],
                }

                # WSGI recorder-summary endpoint
                wsgi_app = mcb_app.create_application(svc)
                captured_status: list[str] = []
                body = b"".join(
                    wsgi_app(
                        {
                            "REQUEST_METHOD": "GET",
                            "PATH_INFO": "/api/accounts/recorder-summary",
                            "QUERY_STRING": f"accountId={aid}",
                            "REMOTE_USER": "u10001",
                        },
                        lambda st, _hdrs: captured_status.append(st),
                    )
                )
                self.assertEqual(captured_status[0], "200 OK")
                sum_json = json.loads(body.decode("utf-8"))
                self.assertEqual(sum_json["totalCount"], 2)
                counts = {c["category"]: c["count"] for c in sum_json["categories"]}
                self.assertEqual(counts, {"recorder": 1, "phonecall": 1, "fm": 0, "app": 0})

                # Validation rejects empty categories and realtimeEnabled is forced False
                with self.assertRaises(auth.MiCloudError) as cm_empty:
                    svc.save_task(
                        {
                            "name": "bad",
                            "accountId": aid,
                            "taskType": "recorder",
                            "targetDir": "/nas/pool0/u10001/data/录音",
                            "selectedCategories": [],
                        }
                    )
                self.assertEqual(cm_empty.exception.code, "TASK_NO_CATEGORIES")

                saved = svc.save_task(
                    {
                        "name": "云录音全量",
                        "accountId": aid,
                        "taskType": "recorder",
                        "targetDir": "/nas/pool0/u10001/data/录音",
                        "selectedCategories": ["recorder", "phonecall", "fm", "app"],
                        "dirPreset": "category_flat",
                        "metadataSidecar": True,
                        "audioTagBackfillMp3": True,
                        "realtimeEnabled": True,
                        "schedule": "manual",
                        "enabled": True,
                    }
                )
                task = saved["task"]
                tid = task["id"]
                self.assertEqual(task["taskType"], "recorder")
                self.assertFalse(task["realtimeEnabled"])

                # taskType is immutable on edit
                with self.assertRaises(auth.MiCloudError) as cm_imm:
                    svc.save_task(
                        {
                            "id": tid,
                            "name": "改类型",
                            "accountId": aid,
                            "taskType": "gallery",
                            "targetDir": "/nas/pool0/u10001/data/录音",
                            "selectedAlbumIds": ["1"],
                        }
                    )
                self.assertEqual(cm_imm.exception.code, "TASK_TYPE_IMMUTABLE")

                # Execute sync: E2EE mp3 gets ID3v2.3 + sidecar JSON; RC4 m4a stays exact bytes + sidecar JSON
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertTrue(any(t.startswith("云录音备份：") for t in notifier.titles))

                rec_root = pool_mount / "u10001" / "data" / "录音"
                mp3_path = rec_root / "通话录音" / "DemoCaller(13800000000)_20261210093000.mp3"
                m4a_path = rec_root / "普通录音" / "语音备忘.m4a"
                self.assertTrue(mp3_path.is_file())
                self.assertTrue(mp3_path.read_bytes().startswith(b"ID3\x03\x00\x00"))
                self.assertTrue(mp3_path.read_bytes().endswith(mp3_plain))
                self.assertEqual(m4a_path.read_bytes(), m4a_plain)

                mp3_json = json.loads(mp3_path.with_name(f"{mp3_path.name}.json").read_text(encoding="utf-8"))
                self.assertEqual(mp3_json["mark"], "回访")
                self.assertNotIn("NEVER", json.dumps(mp3_json))
                self.assertNotIn("encryptInfo", json.dumps(mp3_json))

                # Deep verify must pass using disk_sha1 even though ID3v2.3 changed mp3 bytes
                svc.enqueue_verify(tid, verify_mode="deep")
                self.assertTrue(svc.run_next_job_sync())
                vrep = svc.get_verify_report(tid)["report"]
                self.assertEqual(vrep["okCount"], 2)
                self.assertEqual(vrep["missingCount"], 0)
                self.assertEqual(vrep["mismatchCount"], 0)

                # Doubly deleted (local missing + cloud 50202) auto-prunes on verify
                mp3_path.unlink()
                deleted_ids.add("rec_mp3_1")
                svc.enqueue_verify(tid, verify_mode="quick")
                self.assertTrue(svc.run_next_job_sync())
                vrep2 = svc.get_verify_report(tid)["report"]
                self.assertEqual(vrep2["prunedDeletedCount"], 1)
                self.assertEqual(vrep2["missingCount"], 0)
                self.assertEqual(vrep2["items"], [])

                # Locally deleted while still on cloud -> missing -> repair redownload succeeds
                m4a_path.unlink()
                svc.enqueue_verify(tid, verify_mode="quick")
                self.assertTrue(svc.run_next_job_sync())
                vrep3 = svc.get_verify_report(tid)["report"]
                self.assertEqual(vrep3["missingCount"], 1)
                svc.enqueue_repair(tid, [{"itemId": "rec_m4a_2", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(m4a_path.read_bytes(), m4a_plain)
            finally:
                svc.close()

    def test_recorder_list_dedup_truncation_and_repair_metadata_restore(self) -> None:
        # 1. list_recordings_ex deduplicates overlapping offset pages and flags max_pages truncation
        class _PagingClient:
            def __init__(self, pages: list[list[dict[str, Any]]]) -> None:
                self.pages = pages
                self.calls = 0

            def get_json(self, _path: str, **_kwargs: Any) -> tuple[int, dict[str, Any]]:
                batch = self.pages[self.calls] if self.calls < len(self.pages) else []
                self.calls += 1
                return 200, {"code": 0, "data": {"list": batch}}

        p_items = [
            {"id": "a", "name": "a.mp3_1_0_1000_1000", "size": 10},
            {"id": "b", "name": "b.mp3_2_0_2000_2000", "size": 20},
            {"id": "c", "name": "c.mp3_3_0_3000_3000", "size": 30},
        ]
        dedup_client = _PagingClient([[p_items[0], p_items[1]], [p_items[1], p_items[2]], []])
        items, truncated = recorder.list_recordings_ex(dedup_client, limit=2, max_pages=5)
        self.assertEqual([it["id"] for it in items], ["a", "b", "c"])
        self.assertFalse(truncated)

        trunc_client = _PagingClient([[p_items[0], p_items[1]], [p_items[1], p_items[2]]])
        items_trunc, is_trunc = recorder.list_recordings_ex(trunc_client, limit=2, max_pages=1)
        self.assertEqual([it["id"] for it in items_trunc], ["a", "b"])
        self.assertTrue(is_trunc)

        # 2. Repair with audioTagBackfillMp3 + metadataSidecar restores full cloud metadata & original sizeBytes
        #    and truncated sync does NOT mark missing historical items as cloud_deleted.
        mp3_plain = b"\xff\xfb\x90\x00" + b"R" * 4096
        mp3_sha = hashlib.sha1(mp3_plain).hexdigest()
        rc4_key = os.urandom(16)
        mp3_ct = crypto_openssl.Rc4Stream(rc4_key).update(mp3_plain)
        raw_cloud_item = {
            "id": "rec_call_full",
            "ver": "1",
            "sha1": mp3_sha,
            "size": len(mp3_plain),
            "name": "Bob(13900000000)_20261211120000.mp3_42_1_1796961600000_1796961655000",
            "extraInfo": json.dumps({"mark": "合同确认", "appType": 0, "encryptInfo": {"leak": "NO"}}),
        }

        class _FakeRepairClient:
            def __init__(self, session: dict[str, Any], _cb: Any = None) -> None:
                self.session = session

            def common_check(self) -> dict[str, Any]:
                return {"http": 200, "code": 0}

            def send_auto_renewal(self) -> bool:
                return True

            def get_json(self, path: str, **_kwargs: Any) -> tuple[int, dict[str, Any]]:
                if path.startswith("/status/lite/profile"):
                    return 200, {"code": 0, "data": {"nickname": "补拉测试账号"}}
                if path.startswith("/status/lite/alldetail"):
                    return 200, {"code": 0, "data": {"used": 0, "totalQuota": 1000}}
                if path.startswith("/mic/keybag/v1/getEncInfo"):
                    return 200, {"code": 0, "data": {"e2eeStatus": "close"}}
                if path.startswith("/sfs/ns/recorder/dir/0/list"):
                    return 200, {"code": 0, "data": {"list": [raw_cloud_item]}}
                if "/sfs/ns/recorder/file/rec_call_full/block/storage" in path:
                    return 200, {
                        "code": 0,
                        "data": {
                            "kss": {
                                "secure_key": rc4_key.hex(),
                                "blocks": [{"sha1": mp3_sha, "size": len(mp3_plain), "urls": ["https://c.xmssdn.micloud.mi.com/call"]}],
                            }
                        },
                    }
                raise AssertionError(f"unexpected path: {path}")

            def open_download_stream(self, _url: str, **_kwargs: Any) -> Any:
                return _make_fake_response(mp3_ct)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda s, cb: _FakeRepairClient(s, cb),
                start_scheduler=False,
                retry_backoff_sec=0.0,
                start_realtime=False,
            )
            try:
                acct = svc._finalize_login(
                    {"userId": "100010002", "deviceId": "wb_rec2", "accountCookies": {"passToken": "p"}, "cloudCookies": {"serviceToken": "s"}},
                    None,
                )
                aid = acct["accountId"]
                tid = svc.save_task(
                    {
                        "name": "通话补拉测试",
                        "accountId": aid,
                        "taskType": "recorder",
                        "targetDir": "/nas/pool0/u10001/data/通话",
                        "selectedCategories": ["phonecall"],
                        "dirPreset": "category_flat",
                        "metadataSidecar": True,
                        "audioTagBackfillMp3": True,
                        "schedule": "manual",
                        "enabled": True,
                    }
                )["task"]["id"]

                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())

                mp3_path = pool_mount / "u10001" / "data" / "通话" / "通话录音" / "Bob(13900000000)_20261211120000.mp3"
                sidecar_path = mp3_path.with_name(f"{mp3_path.name}.json")
                initial_bytes = mp3_path.read_bytes()
                initial_sha1 = hashlib.sha1(initial_bytes).hexdigest()
                initial_json = json.loads(sidecar_path.read_text(encoding="utf-8"))
                self.assertEqual(initial_json["contactName"], "Bob")
                self.assertEqual(initial_json["phoneNumber"], "13900000000")
                self.assertEqual(initial_json["durationSec"], 42)
                self.assertEqual(initial_json["mark"], "合同确认")
                self.assertEqual(initial_json["sizeBytes"], len(mp3_plain))

                # Delete both local audio and sidecar, then repair via redownload
                mp3_path.unlink()
                sidecar_path.unlink()
                svc.enqueue_repair(tid, [{"itemId": "rec_call_full", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())

                repaired_bytes = mp3_path.read_bytes()
                self.assertEqual(repaired_bytes, initial_bytes)
                self.assertEqual(hashlib.sha1(repaired_bytes).hexdigest(), initial_sha1)
                repaired_json = json.loads(sidecar_path.read_text(encoding="utf-8"))
                self.assertEqual(repaired_json["contactName"], "Bob")
                self.assertEqual(repaired_json["phoneNumber"], "13900000000")
                self.assertEqual(repaired_json["durationSec"], 42)
                self.assertEqual(repaired_json["mark"], "合同确认")
                self.assertEqual(repaired_json["uploadedAtMs"], 1796961655000)
                self.assertEqual(repaired_json["sizeBytes"], len(mp3_plain))
                self.assertNotIn("encryptInfo", json.dumps(repaired_json))

                # Truncated list_recordings_ex must NOT mark existing rows cloud_deleted
                orig_list_ex = service.list_recordings_ex
                try:
                    service.list_recordings_ex = lambda *_a, **_kw: ([], True)  # type: ignore[assignment]
                    svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                    self.assertTrue(svc.run_next_job_sync())
                finally:
                    service.list_recordings_ex = orig_list_ex  # type: ignore[assignment]
                row_after = svc._get_ledger(aid).get_synced_item(tid, "rec_call_full")
                self.assertIsNotNone(row_after)
                self.assertFalse(bool(row_after.get("cloudDeleted")))
            finally:
                svc.close()

    def test_recorder_staging_cleanup_and_extreme_timestamp_fallback(self) -> None:
        # 1. cleanup_stale_staging and purge_staging_parts remove .json.tmp / .id3.tmp and empty staging dir
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            staging = root / gallery.TEMP_STAGING_DIR_NAME
            staging.mkdir()
            (staging / "call.mp3.json.tmp").write_bytes(b"{}")
            (staging / "call.mp3.id3.tmp").write_bytes(b"ID3")
            removed_stale = gallery.cleanup_stale_staging_dirs(root)
            self.assertEqual(removed_stale, 2)
            self.assertFalse(staging.exists())

            staging.mkdir()
            (staging / "call2.mp3.json.tmp").write_bytes(b"{}")
            (staging / "call2.mp3.id3.tmp").write_bytes(b"ID3")
            removed_purge = gallery.purge_staging_parts(root)
            self.assertEqual(removed_purge, 2)
            self.assertFalse(staging.exists())

        # 2. Out-of-range timestamps fall back cleanly to 1970-01 instead of raising ValueError
        self.assertEqual(
            paths.compute_recorder_rel_path("category_ym", "phonecall", "a.mp3", 999_999_999_999_999),
            ("通话录音", "1970-01", "a.mp3"),
        )
        self.assertEqual(
            paths.compute_target_rel_path("album_ym", "相机", "a.jpg", 999_999_999_999_999),
            ("相机", "1970", "01", "a.jpg"),
        )

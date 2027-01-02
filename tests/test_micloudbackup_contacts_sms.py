"""Contacts, SMS, calllog E2EE/append-only sync, stream renewal, and real client tests."""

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




class MiCloudBackupContactsSmsTest(MiCloudTestCase):

    def test_contact_service_initdata_vcard_avatar_fallback_snapshots_retention_verify_and_repair(self) -> None:
        import io

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            data_dir = pool_mount / "u100" / "data"
            data_dir.mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u100", require_ready=True, require_mount=False)

            vcf_v1 = (
                "BEGIN:VCARD\r\nVERSION:3.0\r\nFN:张三\r\nTEL;TYPE=CELL:13800001111\r\nEND:VCARD\r\n"
            ).encode("utf-8")
            vcf_v2 = (
                "BEGIN:VCARD\r\nVERSION:3.0\r\nFN:张三\r\nTEL;TYPE=CELL:13800001111\r\nEND:VCARD\r\n"
                "BEGIN:VCARD\r\nVERSION:3.0\r\nFN:李四\r\nTEL;TYPE=CELL:13900002222\r\nEND:VCARD\r\n"
            ).encode("utf-8")
            avatar_jpg = b"\xff\xd8\xff\xe0avatar-bytes"
            state = {"step": 1, "initdata_fail": False}

            class _FakeContactClient:
                origin = "https://i.mi.com"

                def send_auto_renewal(self) -> bool:
                    return True

                def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                    if path.startswith("/contacts/initdata"):
                        if state["initdata_fail"]:
                            return 200, {"code": 10016, "description": "error"}
                        return 200, {
                            "code": 0,
                            "data": {
                                "lastPage": True,
                                "syncTag": "1",
                                "syncIgnoreTag": "1",
                                "group": [{"id": "g1", "name": "家人"}],
                                "content": {
                                    "c1": {
                                        "id": "c1",
                                        "content": {
                                            "displayName": "张三",
                                            "phoneNumbers": [{"value": "13800001111", "type": "mobile"}],
                                            "photo": [{"type": "photo", "value": "av_123"}],
                                        },
                                    }
                                },
                            },
                        }
                    return 404, {"code": 404}

                def open_download_stream(self, url: str, **_kw: Any) -> Any:
                    if "/contacts/export" in url:
                        return io.BytesIO(vcf_v2 if state["step"] >= 2 else vcf_v1)
                    if "fileid=av_123" in url:
                        return io.BytesIO(avatar_jpg)
                    return io.BytesIO(b"")

                def open_session_stream(self, path_and_query: str, **_kw: Any) -> Any:
                    return self.open_download_stream(path_and_query)

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda _s, _cb: _FakeContactClient(),  # type: ignore[arg-type,return-value]
                start_scheduler=False,
                start_realtime=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = "acct_ct"
                svc._accounts_meta[aid] = {"userId": "100", "nickname": "Ct", "status": "ok"}
                svc._sessions[aid] = {"userId": "100", "deviceId": "dev", "cloudCookies": {"serviceToken": "tok"}}
                tid = svc.save_task(
                    {
                        "name": "通讯录",
                        "accountId": aid,
                        "taskType": "contact",
                        "targetDir": "/nas/pool0/u100/data/contacts",
                        "contactSnapshotRetention": 1,
                        "schedule": "manual",
                    }
                )["task"]["id"]

                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                cdir = data_dir / "contacts"
                self.assertEqual((cdir / "contacts_latest.vcf").read_bytes(), vcf_v1)
                j1 = json.loads((cdir / "contacts_latest.json").read_text(encoding="utf-8"))
                self.assertEqual(j1["source"], "initdata")
                self.assertEqual(len(list((cdir / "avatars").glob("*.jpg"))), 1)
                self.assertEqual(len(list((cdir / "snapshots").glob("*.vcf"))), 1)

                # Unchanged sync must skip avatar/vcf/json and keep snapshot count at 1
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.list_runs(task_id=tid, limit=1)[0]["downloadedCount"], 0)
                self.assertEqual(len(list((cdir / "snapshots").glob("*.vcf"))), 1)

                # Step 2: initdata fails -> fallback to parsing vCard; retention=1 prunes older snapshot
                state["step"] = 2
                state["initdata_fail"] = True
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual((cdir / "contacts_latest.vcf").read_bytes(), vcf_v2)
                j2 = json.loads((cdir / "contacts_latest.json").read_text(encoding="utf-8"))
                self.assertEqual(j2["source"], "vcard_fallback")
                self.assertEqual(j2["contactCount"], 2)
                self.assertEqual(len(list((cdir / "snapshots").glob("*.vcf"))), 1)

                # Verify & repair missing vcf
                (cdir / "contacts_latest.vcf").unlink()
                svc.enqueue_verify(tid, verify_mode="quick")
                self.assertTrue(svc.run_next_job_sync())
                rep = svc.get_verify_report(tid)["report"]
                self.assertEqual(rep["missingCount"], 1)
                self.assertEqual(rep["items"][0]["itemId"], "contact:vcf")
                svc.enqueue_repair(tid, [{"itemId": "contact:vcf", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual((cdir / "contacts_latest.vcf").read_bytes(), vcf_v2)

                # Strict contactSnapshotRetention validation rejects bool & fractional float
                for bad_ret in (True, 10.9, "abc"):
                    with self.assertRaises(service.MiCloudError) as ctx_ret:
                        svc.save_task(
                            {
                                "id": tid,
                                "name": "通讯录",
                                "accountId": aid,
                                "taskType": "contact",
                                "targetDir": "/nas/pool0/u100/data/contacts",
                                "contactSnapshotRetention": bad_ret,
                                "schedule": "manual",
                            }
                        )
                    self.assertEqual(ctx_ret.exception.code, "TASK_INVALID_RETENTION")

                # Lowering retention prunes older snapshots even when content is unchanged
                snap_dir = cdir / "snapshots"
                for idx in (1, 2, 10):
                    (snap_dir / f"contacts_20260101_000000_{idx}.vcf").write_bytes(vcf_v1)
                    (snap_dir / f"contacts_20260101_000000_{idx}.json").write_text(
                        json.dumps({"contacts": [{"displayName": "张三"}]}), encoding="utf-8"
                    )
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(len(list(snap_dir.glob("*.vcf"))), 1)

                # vCard QP decoding (with soft line break), group prefix, multi-TYPE, escaping & semicolon split
                import contacts as _contacts_mod

                qp_vcf = (
                    "BEGIN:VCARD\r\n"
                    "VERSION:2.1\r\n"
                    "FN;CHARSET=UTF-8;ENCODING=QUOTED-PRINTABLE:=E5=BC=A0=\r\n"
                    "=E4=B8=89\r\n"
                    "item1.TEL;TYPE=CELL;TYPE=PREF:13800009999\r\n"
                    "ORG:研发\\;一部;二组\r\n"
                    "NOTE:C:\\\\notes\r\n"
                    "END:VCARD\r\n"
                ).encode("utf-8")
                parsed_qp = _contacts_mod.parse_vcard_contacts(qp_vcf)
                self.assertEqual(len(parsed_qp), 1)
                self.assertEqual(parsed_qp[0]["displayName"], "张三")
                self.assertEqual(parsed_qp[0]["phoneNumbers"], [{"value": "13800009999", "type": "CELL,PREF"}])
                self.assertEqual(parsed_qp[0]["organizations"][0]["value"], "研发;一部 / 二组")
                self.assertEqual(parsed_qp[0]["note"], "C:\\notes")

                # QP trailing '=' before END:VCARD must NOT swallow END:VCARD; mixed UTF-8 preserved
                edge_vcf = (
                    "BEGIN:VCARD\r\n"
                    "VERSION:2.1\r\n"
                    "FN;CHARSET=UTF-8;ENCODING=QUOTED-PRINTABLE:Alice=\r\n"
                    "END:VCARD\r\n"
                    "BEGIN:VCARD\r\n"
                    "VERSION:2.1\r\n"
                    "FN;CHARSET=UTF-8;ENCODING=QUOTED-PRINTABLE:张=E4=B8=89\r\n"
                    "END:VCARD\r\n"
                ).encode("utf-8")
                parsed_edge = _contacts_mod.parse_vcard_contacts(edge_vcf)
                self.assertEqual([c["displayName"] for c in parsed_edge], ["Alice", "张三"])
            finally:
                svc.close()

    def test_sms_and_calllog_service_e2ee_contact_lookup_append_only_exports_verify_and_repair(self) -> None:
        import io

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            data_dir = pool_mount / "u100" / "data"
            data_dir.mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u100", require_ready=True, require_mount=False)

            app_key = os.urandom(32)
            app_key_b64 = e2ee.b64u_encode(app_key)
            sms_body_1, sms_enc_1 = self._make_text_e2ee_payload("验证码 123456", app_key)
            sms_body_locked, sms_enc_locked = self._make_text_e2ee_payload("重要收藏短信", app_key)
            call_num_1, call_enc_1 = self._make_text_e2ee_payload("+8613800001111", app_key)
            state = {"cloud_has_m1": True, "cloud_has_c1": True}

            vcf = "BEGIN:VCARD\r\nVERSION:3.0\r\nFN:王五\r\nTEL;TYPE=CELL:13800001111\r\nEND:VCARD\r\n".encode("utf-8")

            class _FakeSmsCallClient:
                origin = "https://i.mi.com"

                def send_auto_renewal(self) -> bool:
                    return True

                def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                    if path.startswith("/contacts/initdata"):
                        return 200, {"code": 10016}
                    if path.startswith("/sms/full/thread?"):
                        query = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
                        entries = [] if query.get("syncTag") == ["1"] else [
                            {"operation": "add", "entry": {"threadId": "th1", "snippet": sms_body_1}}
                        ]
                        return 200, {
                            "code": 0,
                            "data": {
                                "watermark": {"syncTag": "1", "syncThreadTag": "1"},
                                "entries": entries,
                            },
                        }
                    if "/pagination?" in path:
                        msgs = []
                        if state["cloud_has_m1"]:
                            msgs.append(
                                {
                                    "id": "m1",
                                    "threadId": "th1",
                                    "address": "13800001111",
                                    "body": sms_body_1,
                                    "folder": 0,
                                    "localTime": 1700000000000,
                                    "locked": False,
                                    "encryptInfo": sms_enc_1,
                                }
                            )
                        return 200, {"code": 0, "data": {"nodata": True, "syncTag": "p1", "entries": msgs}}
                    if path.startswith("/sms/locked?"):
                        return 200, {
                            "code": 0,
                            "data": {
                                "watermark": {"syncTag": "", "syncSmsTag": ""},
                                "hasMore": False,
                                "entries": [
                                    {
                                        "id": "m_lock",
                                        "threadId": "th1",
                                        "address": "13800001111",
                                        "body": sms_body_locked,
                                        "folder": 0,
                                        "localTime": 1700000100000,
                                        "encryptInfo": sms_enc_locked,
                                    }
                                ],
                            },
                        }
                    if path.startswith("/phonecall/full?"):
                        recs = []
                        if state["cloud_has_c1"]:
                            recs.append(
                                {
                                    "id": "cl1",
                                    "number": call_num_1,
                                    "type": "incoming",
                                    "duration": 125,
                                    "date": 1700000200000,
                                    "channel": 1,
                                    "encryptInfo": call_enc_1,
                                }
                            )
                        return 200, {"code": 0, "data": {"lastPage": True, "syncTag": "ct1", "entries": recs}}
                    return 404, {"code": 404}

                def open_download_stream(self, url: str, **_kw: Any) -> Any:
                    if "/contacts/export" in url:
                        return io.BytesIO(vcf)
                    return io.BytesIO(b"")

                def open_session_stream(self, path_and_query: str, **_kw: Any) -> Any:
                    return self.open_download_stream(path_and_query)

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda _s, _cb: _FakeSmsCallClient(),  # type: ignore[arg-type,return-value]
                start_scheduler=False,
                start_realtime=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = "acct_sc"
                svc._accounts_meta[aid] = {"userId": "100", "nickname": "SC", "status": "ok"}
                svc._sessions[aid] = {"userId": "100", "deviceId": "dev", "cloudCookies": {"serviceToken": "tok"}}
                svc._e2ee_keys[aid] = {"micloud": [{"appKeyVersion": 100, "appKey": app_key_b64}]}

                t_sms = svc.save_task(
                    {
                        "name": "短信归档",
                        "accountId": aid,
                        "taskType": "sms",
                        "targetDir": "/nas/pool0/u100/data/sms",
                        "smsIncludeLocked": True,
                        "smsExportMarkdown": True,
                        "smsExportCsv": True,
                        "smsLookupContacts": True,
                        "realtimeEnabled": True,
                        "schedule": "manual",
                    }
                )["task"]["id"]
                t_call_resp = svc.save_task(
                    {
                        "name": "通话记录归档",
                        "accountId": aid,
                        "taskType": "calllog",
                        "targetDir": "/nas/pool0/u100/data/calllog",
                        "calllogExportCsv": True,
                        "calllogLookupContacts": True,
                        "realtimeEnabled": True,
                        "schedule": "manual",
                    }
                )
                # calllog has no official MiPush watermark -> backend forces realtimeEnabled=False
                self.assertFalse(t_call_resp["task"]["realtimeEnabled"])
                t_call = t_call_resp["task"]["id"]

                svc.enqueue_task(t_sms, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                sms_dir = data_dir / "sms"
                sms_json = json.loads((sms_dir / "sms_archive.json").read_text(encoding="utf-8"))
                self.assertEqual(sms_json["count"], 2)
                self.assertEqual(sms_json["messages"][0]["contactName"], "王五")
                self.assertEqual(sms_json["messages"][0]["body"], "验证码 123456")
                self.assertTrue(sms_json["messages"][1]["locked"])
                self.assertNotIn("encryptInfo", (sms_dir / "sms_archive.json").read_text(encoding="utf-8"))
                conv_md = list((sms_dir / "conversations").glob("*.md"))[0].read_text(encoding="utf-8")
                self.assertIn("# 王五 (13800001111)", conv_md)
                self.assertIn("重要收藏短信", conv_md)

                svc.enqueue_task(t_call, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                call_dir = data_dir / "calllog"
                call_json = json.loads((call_dir / "calllog_archive.json").read_text(encoding="utf-8"))
                self.assertEqual(call_json["count"], 1)
                self.assertEqual(call_json["records"][0]["contactName"], "王五")
                self.assertEqual(call_json["records"][0]["number"], "+8613800001111")
                self.assertIn("王五", (call_dir / "calllog_archive.csv").read_bytes().decode("utf-8-sig"))

                # Cloud deletes m1 and cl1 -> append-only merge MUST retain historical records locally
                state["cloud_has_m1"] = False
                state["cloud_has_c1"] = False
                svc.enqueue_task(t_sms, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(json.loads((sms_dir / "sms_archive.json").read_text(encoding="utf-8"))["count"], 2)
                svc.enqueue_task(t_call, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(json.loads((call_dir / "calllog_archive.json").read_text(encoding="utf-8"))["count"], 1)

                # Verify & repair CSV for calllog
                (call_dir / "calllog_archive.csv").unlink()
                svc.enqueue_verify(t_call, verify_mode="quick")
                self.assertTrue(svc.run_next_job_sync())
                rep = svc.get_verify_report(t_call)["report"]
                self.assertEqual(rep["missingCount"], 1)
                self.assertEqual(rep["items"][0]["itemId"], "calllog:csv")
                svc.enqueue_repair(t_call, [{"itemId": "calllog:csv", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertTrue((call_dir / "calllog_archive.csv").is_file())

                # Multi-watermark dispatch: note (includeTodo on/off), contact, sms
                t_note_no_todo = svc.save_task(
                    {
                        "name": "仅笔记",
                        "accountId": aid,
                        "taskType": "note",
                        "targetDir": "/nas/pool0/u100/data/note_only",
                        "includeTodo": False,
                        "realtimeEnabled": True,
                        "schedule": "manual",
                    }
                )["task"]["id"]
                t_note_todo = svc.save_task(
                    {
                        "name": "笔记加待办",
                        "accountId": aid,
                        "taskType": "note",
                        "targetDir": "/nas/pool0/u100/data/note_todo",
                        "includeTodo": True,
                        "realtimeEnabled": True,
                        "schedule": "manual",
                    }
                )["task"]["id"]
                t_ct = svc.save_task(
                    {
                        "name": "通讯录实时",
                        "accountId": aid,
                        "taskType": "contact",
                        "targetDir": "/nas/pool0/u100/data/ct_rt",
                        "realtimeEnabled": True,
                        "schedule": "manual",
                    }
                )["task"]["id"]
                svc._handle_realtime_trigger(aid, frozenset({mipush.TODO_WATERMARK_NAME}))
                with svc._queue_cond:
                    q_todo = [j["taskId"] for j in svc._queue]
                    svc._queue.clear()
                self.assertEqual(q_todo, [t_note_todo])
                self.assertNotIn(t_note_no_todo, q_todo)

                svc._handle_realtime_trigger(aid, frozenset({mipush.CONTACT_WATERMARK_NAME}))
                with svc._queue_cond:
                    q_ct = [j["taskId"] for j in svc._queue]
                    svc._queue.clear()
                self.assertEqual(q_ct, [t_ct])

                svc._handle_realtime_trigger(aid, frozenset({mipush.SMS_WATERMARK_NAME}))
                with svc._queue_cond:
                    q_sms = [j["taskId"] for j in svc._queue]
                    svc._queue.clear()
                self.assertEqual(q_sms, [t_sms])

                # Colliding sanitized SMS conversation filenames must stay distinct
                import calllog as _calllog_mod
                import sms as _sms_mod
                import structured_io as _sio_mod

                coll_mds = _sms_mod.build_sms_conversation_markdowns(
                    [
                        {"id": "x1", "address": "10086:1", "body": "a", "folder": 0, "localTime": 1700000000000},
                        {"id": "x2", "address": "10086/1", "body": "b", "folder": 0, "localTime": 1700000001000},
                    ],
                    {},
                )
                self.assertEqual(len(coll_mds), 2)
                self.assertNotEqual(coll_mds[0][1].lower(), coll_mds[1][1].lower())

                # Fallback thread_<tid> must NOT match contact phone map, recipients list & multiline body format cleanly
                fb_mds = _sms_mod.build_sms_conversation_markdowns(
                    [
                        {"id": "x3", "threadId": "13800001111", "body": "第一行\n第二行", "folder": 0, "localTime": "bad"},
                    ],
                    {"13800001111": "王五"},
                )
                self.assertEqual(fb_mds[0][0], "thread_13800001111")
                self.assertTrue(fb_mds[0][2].startswith("# thread_13800001111\n"))
                self.assertNotIn("王五", fb_mds[0][2])
                self.assertIn("第一行\n  第二行", fb_mds[0][2])

                # Empty/whitespace IDs do not overwrite each other; CSV neutralizes formula injection
                merged_empty = _sms_mod.merge_sms_records(
                    [],
                    [
                        {"id": "", "recipients": ["10086", "10010"], "body": "=1+1", "localTime": "not-a-num"},
                        {"id": "  ", "address": "+8613800001111", "body": "@SUM(A1)", "localTime": 1700000000000},
                    ],
                    {},
                )
                self.assertEqual(len(merged_empty), 2)
                csv_text = _sms_mod.render_sms_csv(merged_empty, {}).decode("utf-8-sig")
                self.assertIn("'=1+1", csv_text)
                self.assertIn("'@SUM(A1)", csv_text)
                self.assertIn("+8613800001111", csv_text)
                self.assertNotIn("'+8613800001111", csv_text)
                self.assertEqual(_sio_mod._neutralize_csv_cell("\n=SUM(1,2)"), "'\n=SUM(1,2)")
                self.assertEqual(_sio_mod._neutralize_csv_cell(" =SUM(1,2)"), "' =SUM(1,2)")

                # Anonymous SMS with same timestamp/peer/body but different folder must not collide
                merged_anon_dir = _sms_mod.merge_sms_records(
                    [],
                    [
                        {"id": "", "address": "10086", "body": "same", "folder": 0, "localTime": 1700000000000},
                        {"id": "", "address": "10086", "body": "same", "folder": 1, "localTime": 1700000000000},
                    ],
                    {},
                )
                self.assertEqual(len(merged_anon_dir), 2)

                merged_calls_empty = _calllog_mod.merge_calllog_records(
                    [],
                    [
                        {"id": "", "number": "10086", "type": "incoming", "duration": "12.5", "date": "bad"},
                        {"id": " ", "number": "10010", "type": "outgoing", "duration": 30, "date": 1700000000000},
                    ],
                    {},
                )
                self.assertEqual(len(merged_calls_empty), 2)
                self.assertIn("12", _calllog_mod.render_calllog_csv(merged_calls_empty, {}).decode("utf-8-sig"))
                self.assertFalse(_sio_mod.safe_bool("false", True))

                # Corrupt sms_archive.json must abort sync rather than silently wiping local history
                sms_archive_path = sms_dir / "sms_archive.json"
                sms_csv_path = sms_dir / "sms_archive.csv"
                orig_csv_bytes = sms_csv_path.read_bytes()
                sms_archive_path.write_bytes(b'{"count": 2, "messages": [')
                svc.enqueue_task(t_sms, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.list_runs(task_id=t_sms, limit=1)[0]["status"], "failed")
                self.assertEqual(sms_archive_path.read_bytes(), b'{"count": 2, "messages": [')
                # Batch repair with sms:json(copy) + sms:csv(overwrite) must NOT overwrite existing CSV
                # and must keep the original corrupt sms_archive.json intact
                svc.enqueue_repair(
                    t_sms,
                    [
                        {"itemId": "sms:json", "action": "copy"},
                        {"itemId": "sms:csv", "action": "overwrite"},
                    ],
                )
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.list_runs(task_id=t_sms, limit=1)[0]["status"], "partial")
                self.assertEqual(sms_archive_path.read_bytes(), b'{"count": 2, "messages": [')
                self.assertEqual(sms_csv_path.read_bytes(), orig_csv_bytes)
                # Explicit repair(overwrite) backs up corrupt file to _history/ before writing
                svc.enqueue_repair(t_sms, [{"itemId": "sms:json", "action": "overwrite"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertTrue(list((sms_dir / paths.DRIVE_HISTORY_DIR_NAME).rglob("*.json")))
                self.assertEqual(json.loads(sms_archive_path.read_text(encoding="utf-8"))["count"], 1)

                # Corrupt calllog_archive.json must also abort sync
                cl_archive_path = call_dir / "calllog_archive.json"
                cl_archive_path.write_bytes(b'{"broken":')
                svc.enqueue_task(t_call, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.list_runs(task_id=t_call, limit=1)[0]["status"], "failed")
                self.assertEqual(cl_archive_path.read_bytes(), b'{"broken":')
            finally:
                svc.close()

    def test_contact_stream_renew_failure_only_expires_accounts_on_rejection(self) -> None:
        for raises_http_error in (False, True):
            for renew_status, run_status, account_status in ((503, "failed", "ok"), (403, "auth_expired", "auth_expired")):
                with self.subTest(raises_http_error=raises_http_error, renew_status=renew_status):
                    def open_stream(req, _timeout):
                        self.assertEqual(urllib.parse.urlsplit(req.full_url).path, "/contacts/export")
                        if raises_http_error:
                            raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, None)
                        return _make_fake_response(b"", 401)

                    def http(url, **_kwargs):
                        if "/contacts/initdata" in url:
                            return 200, {}, b'{"code":0,"data":{"lastPage":true,"content":[],"group":[]}}'
                        if "/pass/serviceLogin" in url or "/api/user/login" in url:
                            return renew_status, {}, b""
                        return 200, {}, b'{"code":0}'

                    client = auth.MiCloudClient(
                        {"userId": "100", "accountCookies": {"passToken": "fixture"}},
                        http_fn=http, stream_open_fn=open_stream,
                    )
                    with _isolated_micloud_fixture(lambda *_: client) as (svc, _, _, aid):
                        tid = svc.save_task({
                            "accountId": aid, "name": "通讯录", "taskType": "contact",
                            "targetDir": "/nas/pool0/u100/data/contacts", "schedule": "manual",
                        })["task"]["id"]
                        svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                        self.assertTrue(svc.run_next_job_sync())
                        self.assertEqual(svc.list_runs(task_id=tid, limit=1)[0]["status"], run_status)
                        self.assertEqual(svc.get_state()["accounts"][0]["status"], account_status)

    def test_real_micloud_client_session_stream_auth_and_redirect_isolation(self) -> None:
        import contacts as _contacts_mod
        import notes as _notes_mod

        class _FakeResp:
            def __init__(self, body: bytes, status: int = 200, headers: dict[str, str] | None = None) -> None:
                self._buf = io.BytesIO(body)
                self.status = status
                self.headers = headers or {}

            def read(self, n: int = -1) -> bytes:
                return self._buf.read(n)

            def close(self) -> None:
                pass

        seen_reqs: list[tuple[str, dict[str, str]]] = []
        state = {"renew_called": 0, "step": "ok"}

        def _fake_stream_open(req: urllib.request.Request, _timeout: float) -> Any:
            hdrs = {k.lower(): v for k, v in req.header_items()}
            seen_reqs.append((req.full_url, hdrs))
            if "/contacts/export" in req.full_url:
                if state["step"] == "401_then_ok" and state["renew_called"] == 0:
                    raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", hdrs=None, fp=None)  # type: ignore[arg-type]
                if state["step"] == "401_fail":
                    raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", hdrs=None, fp=None)  # type: ignore[arg-type]
                if state["step"] == "404":
                    raise urllib.error.HTTPError(req.full_url, 404, "Not Found", hdrs=None, fp=None)  # type: ignore[arg-type]
                return _FakeResp(b"BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Real\r\nEND:VCARD\r\n")
            if "/file/full?" in req.full_url:
                if "fileid=gone" in req.full_url:
                    raise urllib.error.HTTPError(req.full_url, 404, "Not Found", hdrs=None, fp=None)  # type: ignore[arg-type]
                if "fileid=bad_redir" in req.full_url:
                    return _FakeResp(b"", status=302, headers={"Location": "http://127.0.0.1/secret"})
                return _FakeResp(b"", status=302, headers={"Location": "https://cdn.example.com/file.png"})
            if req.full_url == "https://cdn.example.com/file.png":
                return _FakeResp(b"\x89PNG\r\n\x1a\nfallback")
            raise AssertionError(req.full_url)

        def _fake_http(url: str, **_kw: Any) -> tuple[int, dict[str, str], bytes]:
            if "/file/full/v2" in url:
                return 200, {}, json.dumps({"code": 0, "data": {}}).encode("utf-8")
            return 404, {}, b"{}"

        real_client = auth.MiCloudClient(
            {
                "origin": "https://i.mi.com",
                "userId": "100",
                "cloudCookies": {"serviceToken": "tok_secret"},
                "accountCookies": {"passToken": "pt", "userId": "100"},
            },
            http_fn=_fake_http,
            stream_open_fn=_fake_stream_open,
        )
        real_client.silent_renew = lambda **_kw: (state.__setitem__("renew_called", state["renew_called"] + 1) or {"ok": True})  # type: ignore[method-assign]

        self.assertEqual(real_client.origin, "https://i.mi.com")
        state["step"] = "401_then_ok"
        vcf = _contacts_mod.fetch_contacts_vcard(real_client)
        self.assertIn(b"FN:Real", vcf)
        self.assertEqual(state["renew_called"], 1)
        self.assertIn("serviceToken=tok_secret", seen_reqs[0][1].get("cookie", ""))
        self.assertIn("https://i.mi.com/contact/h5", seen_reqs[0][1].get("referer", ""))

        # 401 failure surfaces AUTH_EXPIRED
        real_client.silent_renew = lambda **_kw: {"ok": False, "kind": "auth_expired"}  # type: ignore[method-assign]
        state["step"] = "401_fail"
        with self.assertRaises(auth.MiCloudError) as ctx_401:
            _contacts_mod.fetch_contacts_vcard(real_client)
        self.assertEqual(ctx_401.exception.code, "AUTH_EXPIRED")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            dest = pool / "u100" / "data" / "n"
            dest.mkdir(parents=True)
            sandbox = DataPoolSandbox(pool, "u100", require_ready=True, require_mount=False)

            # 404 avatar -> ItemDeletedOnCloudError
            with self.assertRaises(gallery.ItemDeletedOnCloudError):
                _contacts_mod.download_contact_avatar(
                    real_client, file_id="gone", sandbox=sandbox,
                    dest_logical_dir="/nas/pool0/u100/data/n", stem="a",
                )
            # Legacy note attachment fallback strips Cookie/Referer on cross-origin 302
            seen_reqs.clear()
            raw_att = b"\x89PNG\r\n\x1a\nfallback"
            res = _notes_mod.download_note_attachment(
                real_client,
                file_id="legacy_ok",
                mime_type="image/png",
                digest=hashlib.sha1(raw_att).hexdigest(),
                micloud_keys={},
                sandbox=sandbox,
                dest_dir=dest,
                dest_logical_dir="/nas/pool0/u100/data/n",
                final_filename="legacy.png",
            )
            self.assertEqual(res["status"], "downloaded")
            self.assertIn("serviceToken=tok_secret", seen_reqs[0][1].get("cookie", ""))
            self.assertEqual(seen_reqs[1][0], "https://cdn.example.com/file.png")
            self.assertNotIn("cookie", seen_reqs[1][1])
            self.assertNotIn("referer", seen_reqs[1][1])
            # Cross-origin redirect to private IP is rejected
            with self.assertRaises(auth.MiCloudError) as ctx_ssrf:
                _notes_mod.download_note_attachment(
                    real_client,
                    file_id="bad_redir",
                    mime_type="image/png",
                    digest="",
                    micloud_keys={},
                    sandbox=sandbox,
                    dest_dir=dest,
                    dest_logical_dir="/nas/pool0/u100/data/n",
                    final_filename="bad.png",
                )
            self.assertEqual(ctx_ssrf.exception.code, "NOTE_ATTACHMENT_HTTP")

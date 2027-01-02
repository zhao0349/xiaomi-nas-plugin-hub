"""Tests for MiCloudBackup pagination completeness, contacts integrity, and round-4 guards."""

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


class MiCloudBackupPaginationAndRound4Test(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        _setup_fast_sqlite_ledgers(self)

    def test_contacts_full_response_integrity_preserves_prior_backup(self) -> None:
        import http.client
        import contacts as _contacts_mod
        import notes as _notes_mod

        vcf1 = b"BEGIN:VCARD\r\nVERSION:3.0\r\nFN:One\r\nEND:VCARD\r\n"
        vcf2 = b"BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Two\r\nEND:VCARD\r\n"
        good_vcf = vcf1 + vcf2
        good_avatar = b"\xff\xd8\xff\xe0synthetic-avatar"
        good_content = {
            "c1": {"content": {"displayName": "One", "photo": [{"type": "photo", "value": "avatar1abcdefgh"}]}},
            "c2": {"content": {"displayName": "Two"}},
        }
        state: dict[str, Any] = {
            "content": good_content,
            "groups": {"g1": {"name": "Family"}},
            "init_status": 200,
            "init_body": None,
            "vcf": good_vcf,
            "vcf_status": 200,
            "vcf_headers": {},
            "avatar": good_avatar,
            "avatar_status": 200,
        }

        def _http(url: str, **_kw: Any) -> tuple[int, dict[str, str], bytes]:
            if "/contacts/initdata" in url:
                if state["init_body"] is not None:
                    return state["init_status"], {}, state["init_body"]
                return state["init_status"], {}, json.dumps({
                    "code": 0, "data": {"lastPage": True, "content": state["content"], "group": state["groups"]},
                }).encode("utf-8")
            if "/file/full/v2" in url:
                return 200, {}, b'{"code":0,"data":{}}'
            raise AssertionError(url)

        def _response(body: bytes, status: int, extra_headers: dict[str, str]) -> Any:
            headers = {"Content-Length": str(len(body)), **extra_headers}
            raw_response = (
                f"HTTP/1.1 {status} Synthetic\r\n"
                + "".join(f"{key}: {value}\r\n" for key, value in headers.items())
                + "\r\n"
            ).encode("latin-1") + body

            class _Socket:
                def makefile(self, *_args: Any) -> Any:
                    return io.BytesIO(raw_response)

            resp = http.client.HTTPResponse(_Socket())  # type: ignore[arg-type]
            resp.begin()
            return resp

        def _open(req: urllib.request.Request, _timeout: float) -> Any:
            if "/contacts/export" in req.full_url:
                return _response(state["vcf"], state["vcf_status"], state["vcf_headers"])
            if "/file/full?" in req.full_url:
                return _response(state["avatar"], state["avatar_status"], {})
            raise AssertionError(req.full_url)

        padded_vcf = b"BEGIN:VCARD  \r\nVERSION:3.0\r\nFN:Bob\r\nEND:VCARD  \r\n"
        self.assertEqual(len(_contacts_mod.validate_vcard_export(padded_vcf)), 1)
        real_client = auth.MiCloudClient(
            {"origin": "https://i.mi.com", "userId": "1"},
            http_fn=_http, stream_open_fn=_open,
        )
        real_client.send_auto_renewal = lambda: True  # type: ignore[method-assign]
        with _isolated_micloud_fixture(lambda *_: real_client, aid="acct_synthetic", user_id="1") as (svc, _, data_dir, aid):
            tid = svc.save_task({
                "name": "通讯录完整性",
                "accountId": aid,
                "taskType": "contact",
                "targetDir": "/nas/pool0/u100/data/contacts",
                "contactSnapshotRetention": 1,
                "schedule": "manual",
            })["task"]["id"]
            dest = data_dir / "contacts"

            def _sync() -> str:
                svc.enqueue_task(tid, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                return svc.list_runs(task_id=tid, limit=1)[0]["status"]

            def _disk_state() -> dict[str, bytes]:
                return {str(p.relative_to(dest)): p.read_bytes() for p in dest.rglob("*") if p.is_file()}

            def _ledger_state() -> dict[str, tuple[Any, ...]]:
                return {
                    row["itemId"]: (row["relPath"], row["sha1"], row["diskSha1"], row["sizeBytes"])
                    for row in svc._get_ledger(aid).iter_synced_items(tid)
                }

            self.assertEqual(_sync(), "succeeded")
            initial_json = json.loads((dest / "contacts_latest.json").read_text(encoding="utf-8"))
            self.assertEqual(initial_json["source"], "initdata")
            self.assertEqual(initial_json["groups"], [{"id": "g1", "name": "Family"}])
            self.assertTrue(any(p.suffix == ".jpg" for p in (dest / "avatars").iterdir()))
            old_disk = _disk_state()
            old_ledger = _ledger_state()

            # A terminal page with a malformed nonempty collection must not confirm an empty export.
            for bad_content in ({"c1": None}, ["bad"], [{}], [{"id": False}]):
                with self.subTest(content=bad_content):
                    state.update(content=bad_content, vcf=b"")
                    with self.assertRaises(auth.MiCloudError) as ctx:
                        _contacts_mod.fetch_contacts_initdata(real_client)
                    self.assertEqual(ctx.exception.code, "CONTACT_INITDATA_FAILED")
                    self.assertEqual(_sync(), "failed")
                    self.assertEqual(_disk_state(), old_disk)
                    self.assertEqual(_ledger_state(), old_ledger)

            for bad_groups in ([None], {"g1": None}):
                state.update(content=good_content, groups=bad_groups, vcf=b"")
                self.assertEqual(_sync(), "failed")
                self.assertEqual(_disk_state(), old_disk)
                self.assertEqual(_ledger_state(), old_ledger)
            state.update(groups={"g1": {"name": "Family"}})

            # Invalid initdata or an invalid export cannot confirm a valid archive replacement.
            for init_body, init_status, vcf in (
                (b"<html>maintenance</html>", 200, b""),
                (None, 503, b"<html>maintenance</html>"),
                (None, 503, b"BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Cut"),
            ):
                state.update(init_body=init_body, init_status=init_status, vcf=vcf)
                self.assertEqual(_sync(), "failed")
                self.assertEqual(_disk_state(), old_disk)
                self.assertEqual(_ledger_state(), old_ledger)
            state.update(init_body=None)

            # Real HTTP response reader: a complete-looking card can still be just a slice.
            content_range = f"bytes 0-{len(vcf1) - 1}/{len(good_vcf)}"
            for status, headers, body in (
                (206, {}, vcf1),
                (206, {"Content-Range": content_range}, vcf1),
                (200, {"content-range": content_range}, vcf1),
                (200, {"Content-Length": "²"}, vcf1),
                (200, {"Content-Length": ""}, vcf1),
                (200, {"Content-Length": str(len(good_vcf))}, vcf1),
                # A truncated chunk produces an actual HTTPResponse IncompleteRead.
                (200, {"Transfer-Encoding": "chunked"}, b"5\r\nab"),
            ):
                with self.subTest(status=status, headers=headers):
                    state.update(init_status=503, vcf=body, vcf_status=status, vcf_headers=headers)
                    with self.assertRaises(auth.MiCloudError) as ctx:
                        _contacts_mod.fetch_contacts_vcard(real_client)
                    self.assertEqual(ctx.exception.code, "CONTACT_EXPORT_INCOMPLETE")
                    self.assertEqual(_sync(), "failed")
                    self.assertEqual(_disk_state(), old_disk)
                    self.assertEqual(_ledger_state(), old_ledger)

            # Neither an HTML error page nor a partial image may replace the valid avatar.
            for avatar, status in ((b"<html>error page</html>", 200), (good_avatar[:8], 206)):
                state.update(content=good_content, init_status=200, vcf=good_vcf, vcf_status=200, vcf_headers={},
                             avatar=avatar, avatar_status=status)
                self.assertEqual(_sync(), "partial")
                self.assertEqual(_disk_state(), old_disk)
                self.assertEqual(_ledger_state(), old_ledger)

            # The note legacy full-file fallback shares the same integrity check, not KSS range downloads.
            note_dir = data_dir / "notes_fixture"
            note_dir.mkdir()
            with self.assertRaises(auth.MiCloudError) as ctx:
                _notes_mod.download_note_attachment(
                    real_client, file_id="legacy", mime_type="image/jpeg", digest="",
                    micloud_keys={}, sandbox=svc.sandbox, dest_dir=note_dir,
                    dest_logical_dir="/nas/pool0/u100/data/notes_fixture", final_filename="legacy.jpg",
                )
            self.assertEqual(ctx.exception.code, "NOTE_ATTACHMENT_INCOMPLETE")
            self.assertFalse((note_dir / "legacy.jpg").exists())

            # An older orphan must not be revived and immediately pruned instead of saving the current version.
            snap_dir = dest / "snapshots"
            (snap_dir / "contacts_20000101_000000.vcf").write_bytes(vcf1)
            state.update(content={"c1": good_content["c1"]}, vcf=vcf1, avatar=good_avatar, avatar_status=200)
            self.assertEqual(_sync(), "succeeded")
            complete, _ = _contacts_mod.inspect_contact_snapshots(snap_dir)
            self.assertEqual(len(complete), 1)
            self.assertEqual(complete[0][1].read_bytes(), vcf1)
            self.assertNotEqual(complete[0][0][0], "20000101_000000")

            # A newer matching incomplete snapshot can be completed without evicting the previous good pair too early.
            (snap_dir / "contacts_20990101_000000.vcf").write_bytes(vcf2)
            self.assertEqual(_contacts_mod.prune_contact_snapshots(snap_dir, 1), 0)
            self.assertEqual(len(_contacts_mod.inspect_contact_snapshots(snap_dir)[0]), 1)
            second_avatar = b"\xff\xd8\xff\xe0second-avatar"
            state.update(content={"c1": {"content": {"displayName": "Two", "photo": [
                {"type": "photo", "value": "avatar2abcdefgh"},
            ]}}}, vcf=vcf2, avatar=second_avatar)
            self.assertEqual(_sync(), "succeeded")
            complete, incomplete = _contacts_mod.inspect_contact_snapshots(snap_dir)
            self.assertEqual(len(complete), 1)
            self.assertFalse(incomplete)
            self.assertEqual(complete[0][1].read_bytes(), vcf2)
            # Distinct avatar IDs sharing their last eight characters remain verifiable.
            self.assertEqual(sorted(p.read_bytes() for p in (dest / "avatars").glob("*.jpg")),
                             sorted([good_avatar, second_avatar]))
            svc.enqueue_verify(tid, verify_mode="deep")
            self.assertTrue(svc.run_next_job_sync())
            self.assertEqual(svc.get_verify_report(tid)["report"]["mismatchCount"], 0)

            # Explicit empty collections and explicit deletion records remain valid empty address books.
            for empty_content in ({}, [], {"c1": {"status": "deleted"}}, [{"id": "c1", "status": "deleted"}]):
                with self.subTest(content=empty_content):
                    state.update(content=empty_content, groups={"g1": {"status": "deleted"}}, vcf=b"",
                                 avatar=good_avatar, avatar_status=200)
                    self.assertEqual(_sync(), "succeeded")
                    self.assertEqual((dest / "contacts_latest.vcf").read_bytes(), b"")
                    current_json = json.loads((dest / "contacts_latest.json").read_text(encoding="utf-8"))
                    self.assertEqual(current_json["contactCount"], 0)
                    self.assertEqual(current_json["groups"], [])

    def test_pagination_completeness_across_all_eight_list_apis(self) -> None:
        import calllog as _calllog_mod
        import contacts as _contacts_mod
        import notes as _notes_mod
        import sms as _sms_mod

        class _TwoPageClient:
            def __init__(self, mode: str = "advance") -> None:
                self.mode = mode
                self.calls = 0

            def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                self.calls += 1
                second = self.calls >= 2
                if path.startswith("/note/full/page"):
                    return 200, {"code": 0, "data": {"lastPage": second if self.mode == "advance" else False, "syncTag": "t2" if self.mode == "advance" else "", "entries": [{"id": f"n{self.calls}", "folderId": "0"}], "folders": []}}
                if path.startswith("/note/full/folder"):
                    return 200, {"code": 0, "data": {"lastPage": second if self.mode == "advance" else False, "lastNoteId": "p2" if self.mode == "advance" else "", "entries": [{"id": f"p{self.calls}", "folderId": "2"}]}}
                if path.startswith("/todo/v1/user/records"):
                    return 200, {"code": 0, "data": {"hasMore": (not second) if self.mode == "advance" else True, "syncToken": "tok2" if self.mode == "advance" else "", "records": [{"id": f"td{self.calls}", "status": "normal", "contentJson": {"entity": {"content": "x"}}}]}}
                if path.startswith("/contacts/initdata"):
                    return 200, {"code": 0, "data": {"lastPage": second if self.mode == "advance" else False, "syncTag": "c2" if self.mode == "advance" else "0", "syncIgnoreTag": "i2" if self.mode == "advance" else "0", "content": {f"c{self.calls}": {"id": f"c{self.calls}"}}}}
                if path.startswith("/sms/full/thread?"):
                    return 200, {"code": 0, "data": {"watermark": {"syncTag": "w2" if self.mode == "advance" else "0", "syncThreadTag": "tw2" if self.mode == "advance" else "0"}, "hasMore": (not second) if self.mode == "advance" else True, "entries": [{"operation": "add", "entry": {"threadId": f"th{self.calls}"}}]}}
                if "/pagination?" in path:
                    return 200, {"code": 0, "data": {"nodata": second if self.mode == "advance" else False, "syncTag": "m2" if self.mode == "advance" else "", "entries": [{"id": f"m{self.calls}", "address": "10086", "body": "hi"}]}}
                if path.startswith("/sms/locked?"):
                    return 200, {"code": 0, "data": {"watermark": {"syncTag": "l2" if self.mode == "advance" else "", "syncSmsTag": "ls2" if self.mode == "advance" else ""}, "hasMore": (not second) if self.mode == "advance" else True, "entries": [{"id": f"lk{self.calls}", "address": "10086", "body": "lk"}]}}
                if path.startswith("/phonecall/full?"):
                    return 200, {"code": 0, "data": {"lastPage": second if self.mode == "advance" else False, "syncTag": "cl2" if self.mode == "advance" else "", "entries": [{"id": f"cl{self.calls}", "number": "10086", "type": "incoming", "date": 1700000000000}]}}
                raise AssertionError(path)

        checks = [
            lambda c, mp: _notes_mod.list_notes_and_folders(c, max_pages=mp),
            lambda c, mp: _notes_mod.list_private_notes(c, max_pages=mp),
            lambda c, mp: _notes_mod.list_todos(c, {}, max_pages=mp),
            lambda c, mp: _contacts_mod.fetch_contacts_initdata(c, max_pages=mp),
            lambda c, mp: _sms_mod.list_sms_threads(c, max_pages=mp),
            lambda c, mp: _sms_mod.list_thread_messages(c, "th1", {}, max_pages=mp),
            lambda c, mp: _sms_mod.list_locked_sms(c, {}, max_pages=mp),
            lambda c, mp: _calllog_mod.list_calllogs(c, {}, max_pages=mp),
        ]
        for fn in checks:
            with self.assertRaises(auth.MiCloudError) as ctx_b:
                fn(_TwoPageClient("advance"), 1)
            self.assertEqual(ctx_b.exception.code, "PAGINATION_INCOMPLETE")
            with self.assertRaises(auth.MiCloudError) as ctx_s:
                fn(_TwoPageClient("stalled"), 3)
            self.assertEqual(ctx_s.exception.code, "PAGINATION_INCOMPLETE")
            # Reaching known end succeeds
            fn(_TwoPageClient("advance"), 3)

    def test_sms_calllog_missing_null_capacity_anon_ids_enospc_and_copy_report(self) -> None:
        import structured_io as _sio_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            data_dir = pool / "u100" / "data"
            data_dir.mkdir(parents=True)
            sandbox = DataPoolSandbox(pool, "u100", require_ready=True, require_mount=False)
            state = {"cloud_body": "live-msg", "include_anon": True}

            class _Client:
                def send_auto_renewal(self) -> bool:
                    return True

                def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                    if path.startswith("/sms/full/thread?"):
                        query = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
                        es = [] if query.get("syncTag") == ["1"] else [{"operation": "add", "entry": {"threadId": "th1"}}]
                        return 200, {"code": 0, "data": {"watermark": {"syncTag": "1", "syncThreadTag": "1"}, "entries": es}}
                    if "/pagination?" in path:
                        es = [{"id": "m_live", "threadId": "th1", "address": "10086", "body": state["cloud_body"], "folder": 0, "localTime": 1700000001000}]
                        if state["include_anon"]:
                            es.append({"id": "", "threadId": "th1", "address": "10086", "body": "anon-same", "folder": 0, "localTime": 1700000002000})
                            es.append({"id": "  ", "threadId": "th1", "address": "10010", "body": "anon-other", "folder": 1, "localTime": 1700000003000})
                        return 200, {"code": 0, "data": {"nodata": True, "syncTag": "p1", "entries": es}}
                    if path.startswith("/sms/locked?"):
                        es = [{"id": "", "threadId": "th1", "address": "10086", "body": "anon-same", "folder": 0, "localTime": 1700000002000}] if state["include_anon"] else []
                        return 200, {"code": 0, "data": {"watermark": {"syncTag": "", "syncSmsTag": ""}, "hasMore": False, "entries": es}}
                    if path.startswith("/phonecall/full?"):
                        es = [
                            {"id": "", "number": "10086", "type": "incoming", "duration": 5, "date": 1700000001000},
                            {"id": " ", "number": "10010", "type": "outgoing", "duration": 9, "date": 1700000002000},
                        ]
                        return 200, {"code": 0, "data": {"lastPage": True, "syncTag": "1", "entries": es}}
                    return 404, {"code": 404}

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda *_a: _Client(),  # type: ignore[arg-type,return-value]
                start_scheduler=False,
                start_realtime=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = "acct_sc2"
                svc._accounts_meta[aid] = {"userId": "100", "nickname": "SC2", "status": "ok"}
                svc._sessions[aid] = {"userId": "100", "deviceId": "d", "cloudCookies": {"serviceToken": "s"}}
                t_sms = svc.save_task(
                    {
                        "name": "短信容灾",
                        "accountId": aid,
                        "taskType": "sms",
                        "targetDir": "/nas/pool0/u100/data/sms2",
                        "smsLookupContacts": False,
                        "schedule": "manual",
                    }
                )["task"]["id"]
                t_cl = svc.save_task(
                    {
                        "name": "通话容灾",
                        "accountId": aid,
                        "taskType": "calllog",
                        "targetDir": "/nas/pool0/u100/data/cl2",
                        "calllogLookupContacts": False,
                        "schedule": "manual",
                    }
                )["task"]["id"]

                # Item 12: anonymous messages & locked dedup wired at real fetch entrypoints
                svc.enqueue_task(t_sms, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                sms_dir = data_dir / "sms2"
                sms_j = json.loads((sms_dir / "sms_archive.json").read_text(encoding="utf-8"))
                self.assertEqual(sms_j["count"], 3)
                anon_locked = [m for m in sms_j["messages"] if m["body"] == "anon-same"]
                self.assertEqual(len(anon_locked), 1)
                self.assertTrue(anon_locked[0]["locked"])
                svc.enqueue_task(t_cl, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                cl_dir = data_dir / "cl2"
                self.assertEqual(json.loads((cl_dir / "calllog_archive.json").read_text(encoding="utf-8"))["count"], 2)

                # Item 7: JSON `null` and missing primary archive both abort normal sync leaving CSV/MD untouched
                sms_archive = sms_dir / "sms_archive.json"
                sms_csv = sms_dir / "sms_archive.csv"
                orig_sms_csv = sms_csv.read_bytes()
                sms_archive.write_text("null", encoding="utf-8")
                svc.enqueue_task(t_sms, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.list_runs(task_id=t_sms, limit=1)[0]["status"], "failed")
                self.assertEqual(sms_csv.read_bytes(), orig_sms_csv)

                sms_archive.unlink()
                svc.enqueue_task(t_sms, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.list_runs(task_id=t_sms, limit=1)[0]["status"], "failed")
                self.assertEqual(sms_csv.read_bytes(), orig_sms_csv)
                # Explicit repair(redownload) restores missing sms_archive.json
                svc.enqueue_repair(t_sms, [{"itemId": "sms:json", "action": "redownload"}])
                self.assertTrue(svc.run_next_job_sync())
                self.assertTrue(sms_archive.is_file())

                # Item 15: corrupt archive repair(copy) keeps canonical anomaly in verify report
                sms_archive.write_bytes(b"{corrupt")
                svc.enqueue_verify(t_sms, verify_mode="deep")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.get_verify_report(t_sms)["report"]["mismatchCount"], 1)
                svc.enqueue_repair(t_sms, [{"itemId": "sms:json", "action": "copy"}])
                self.assertTrue(svc.run_next_job_sync())
                rep_after_copy = svc.get_verify_report(t_sms)["report"]
                self.assertEqual(rep_after_copy["mismatchCount"], 1)
                self.assertIn("已另存云端副本", rep_after_copy["items"][0]["error"])
                self.assertEqual(sms_archive.read_bytes(), b"{corrupt")

                # Item 6: ENOSPC during corrupt archive overwrite publish must NOT leave canonical vanished
                with unittest.mock.patch.object(_sio_mod, "_publish_verified_file", side_effect=OSError(28, "No space left on device")):
                    svc.enqueue_repair(t_sms, [{"itemId": "sms:json", "action": "overwrite"}])
                    self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(sms_archive.read_bytes(), b"{corrupt")

                # Item 11: unified write capacity check blocks publish before touching previous archive
                svc.enqueue_repair(t_sms, [{"itemId": "sms:json", "action": "overwrite"}])
                self.assertTrue(svc.run_next_job_sync())
                good_bytes = sms_archive.read_bytes()
                orig_limit = _sio_mod.MAX_STRUCTURED_JSON_BYTES
                try:
                    _sio_mod.MAX_STRUCTURED_JSON_BYTES = 128
                    svc.enqueue_task(t_sms, mode="sync", trigger_type="manual")
                    self.assertTrue(svc.run_next_job_sync())
                    self.assertEqual(svc.list_runs(task_id=t_sms, limit=1)[0]["status"], "failed")
                    self.assertEqual(sms_archive.read_bytes(), good_bytes)
                    _sio_mod.MAX_STRUCTURED_JSON_BYTES = len(good_bytes) + 1024
                    svc.enqueue_task(t_sms, mode="sync", trigger_type="manual")
                    self.assertTrue(svc.run_next_job_sync())
                    self.assertEqual(svc.list_runs(task_id=t_sms, limit=1)[0]["status"], "succeeded")
                finally:
                    _sio_mod.MAX_STRUCTURED_JSON_BYTES = orig_limit
            finally:
                svc.close()

    def test_realtime_directory_conflict_catches_up_once_after_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u100" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u100", require_mount=False)
            svc = service.MiCloudBackupService(
                root / "state", sandbox, start_scheduler=False, start_realtime=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = "acct_demo"
                svc._accounts_meta[aid] = {"userId": "100", "status": "ok"}
                base = sandbox.default_logical_root
                note_config = {
                    "name": "笔记", "accountId": aid, "taskType": "note",
                    "targetDir": f"{base}/notes", "schedule": "manual", "realtimeEnabled": True,
                }
                drive_config = {
                    "name": "云盘", "accountId": aid, "taskType": "drive",
                    "targetDir": f"{base}/drive", "schedule": "manual",
                }
                note_id = svc.save_task(note_config)["task"]["id"]
                drive_id = svc.save_task(drive_config)["task"]["id"]
                with svc._lock:
                    svc._tasks[drive_id]["targetDir"] = note_config["targetDir"]
                with self.assertRaises(service.MiCloudError) as blocked:
                    svc.enqueue_task(note_id, trigger_type="schedule")
                svc._record_auto_trigger_block(note_id, "schedule", blocked.exception)
                # The schedule warning and both pushes have the same error.
                # Debouncing the warning must not discard the missed push.
                for _ in range(2):
                    svc._handle_realtime_trigger(aid, frozenset({mipush.NOTE_WATERMARK_NAME}))
                self.assertEqual(len(svc.list_runs(task_id=note_id, limit=10)), 1)
                self.assertEqual(svc.get_state()["queue"]["queuedTaskIds"], [])

                svc.save_task({**drive_config, "id": drive_id})
                svc._clear_resolved_block_alerts()
                self.assertEqual(svc.get_state()["queue"]["queuedTaskIds"], [note_id])
                self.assertEqual(svc._queue[0]["triggerType"], "realtime")
                self.assertEqual(svc._queue[0]["mode"], "sync")

                # A task that was switched off meanwhile must not catch up.
                svc.stop_task(note_id)
                with svc._lock:
                    svc._tasks[drive_id]["targetDir"] = note_config["targetDir"]
                svc._handle_realtime_trigger(aid, frozenset({mipush.NOTE_WATERMARK_NAME}))
                with svc._lock:
                    svc._tasks[note_id]["enabled"] = False
                svc.save_task({**drive_config, "id": drive_id})
                self.assertEqual(svc.get_state()["queue"]["queuedTaskIds"], [])
            finally:
                svc.close()

    def test_round4_dir_exclusivity_empty_guard_running_snapshot_and_hist_private(self) -> None:
        class _DummyClient:
            def __init__(self, on_renew: Callable[[], None] | None = None, *, notes_mode: int = 1) -> None:
                self._on_renew = on_renew
                self.notes_mode = notes_mode

            def send_auto_renewal(self) -> bool:
                if self._on_renew is not None:
                    self._on_renew()
                return True

            def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                if "/gallery/user/album/list" in path:
                    return 200, {"code": 0, "data": {"albums": [{"albumId": "1", "name": "相机", "mediaCount": 0}], "isLastPage": True}}
                if "/gallery/allitems" in path:
                    return 200, {"code": 0, "data": {"content": [], "syncTag": "0", "lastPage": True}}
                if "/sfs/ns/recorder/dir/0/list" in path:
                    return 200, {"code": 0, "data": {"list": [], "last_page": True}}
                if "/drive/v2/user/records/sync" in path:
                    return 200, {"code": 0, "data": {"list": [], "hasMore": False, "syncToken": "t1"}}
                if path.startswith("/note/full/page"):
                    entries = [{"id": "n_reg", "folderId": "4", "status": "normal", "subject": "普通"}]
                    return 200, {"code": 0, "data": {"lastPage": True, "syncTag": "t1", "folders": [{"id": "4", "subject": "A", "status": "normal"}], "entries": entries}}
                if path.startswith("/note/full/folder"):
                    entries = [{"id": "n_priv", "folderId": "2", "status": "normal", "subject": "私密"}] if self.notes_mode == 1 else []
                    return 200, {"code": 0, "data": {"lastPage": True, "lastNoteId": "n_priv", "entries": entries}}
                if path.startswith("/note/note/n_reg/"):
                    return 200, {"code": 0, "data": {"entry": {"id": "n_reg", "folderId": "4", "subject": "普通", "content": "reg-body"}}}
                if path.startswith("/note/note/n_priv/"):
                    return 200, {"code": 0, "data": {"entry": {"id": "n_priv", "folderId": "2", "subject": "私密", "content": "priv-body"}}}
                if path.startswith("/todo/v1/user/records"):
                    return 200, {"code": 0, "data": {"hasMore": False, "syncToken": "td1", "records": []}}
                if path.startswith("/contacts/initdata"):
                    return 200, {"code": 0, "data": {"lastPage": True, "content": {}}}
                if path.startswith("/sms/full/thread"):
                    return 200, {"code": 0, "data": {"watermark": {"syncTag": "0", "syncThreadTag": "0"}, "entries": []}}
                if path.startswith("/sms/locked"):
                    return 200, {"code": 0, "data": {"watermark": {"syncTag": "", "syncSmsTag": ""}, "entries": []}}
                if path.startswith("/phonecall/full"):
                    return 200, {"code": 0, "data": {"lastPage": True, "syncTag": "c1", "entries": []}}
                return 404, {"code": 404}

            def open_session_stream(self, path_and_query: str, **_kw: Any) -> Any:
                if "/contacts/export" in path_and_query:
                    return io.BytesIO(b"")
                raise auth.MiCloudError("HTTP_NOT_FOUND", "not found", 404)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            data_dir = pool / "u100" / "data"
            data_dir.mkdir(parents=True)
            sandbox = DataPoolSandbox(pool, "u100", require_ready=True, require_mount=False)

            entered = threading.Event()
            release = threading.Event()
            state = {"pause": False, "notes_mode": 1}

            def _on_renew() -> None:
                if state["pause"]:
                    entered.set()
                    release.wait(timeout=3.0)

            def _factory(*_a: Any) -> Any:
                return _DummyClient(_on_renew, notes_mode=state["notes_mode"])

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=_factory,  # type: ignore[arg-type,return-value]
                start_scheduler=False,
                start_realtime=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = "acct_r4"
                aid2 = "acct_r4_b"
                for a in (aid, aid2):
                    svc._accounts_meta[a] = {"userId": "100", "nickname": a, "status": "ok"}
                    svc._sessions[a] = {"userId": "100", "deviceId": "d", "cloudCookies": {"serviceToken": "s"}}

                # 1. All 7 task types: accept empty/missing target; reject non-empty target.
                nonempty = data_dir / "nonempty_dir"
                nonempty.mkdir()
                (nonempty / "existing.txt").write_bytes(b"keep")
                type_specs: list[tuple[str, dict[str, Any]]] = [
                    ("gallery", {"selectedAlbumIds": ["1"]}),
                    ("recorder", {"selectedCategories": ["recorder"]}),
                    ("drive", {"driveScope": "all"}),
                    ("note", {"includeTodo": True}),
                    ("contact", {}),
                    ("sms", {}),
                    ("calllog", {}),
                ]
                created_ids: dict[str, str] = {}
                for tt, extra in type_specs:
                    with self.assertRaises(service.MiCloudError) as ctx_ne:
                        svc.save_task({"name": f"ne_{tt}", "accountId": aid, "taskType": tt, "targetDir": f"/nas/pool0/u100/data/nonempty_dir", **extra})
                    self.assertEqual(ctx_ne.exception.code, "TASK_DIR_NOT_EMPTY")
                    created_ids[tt] = svc.save_task({"name": f"ok_{tt}", "accountId": aid, "taskType": tt, "targetDir": f"/nas/pool0/u100/data/d_{tt}", **extra})["task"]["id"]

                # Same-type, cross-account, and nested overlap all return 409 TASK_DIR_CONFLICT
                for bad_acct, bad_dir in ((aid, "/nas/pool0/u100/data/d_gallery"), (aid2, "/nas/pool0/u100/data/d_gallery"), (aid, "/nas/pool0/u100/data/d_gallery/sub")):
                    with self.assertRaises(service.MiCloudError) as ctx_cf:
                        svc.save_task({"name": "cf", "accountId": bad_acct, "taskType": "gallery", "targetDir": bad_dir, "selectedAlbumIds": ["1"]})
                    self.assertEqual(ctx_cf.exception.code, "TASK_DIR_CONFLICT")

                # Migrating an existing task to a non-empty directory rejects without clearing ledger
                t_gal = created_ids["gallery"]
                lgr = svc._get_ledger(aid)
                lgr.record_synced_item(task_id=t_gal, item_id="keep1", album_id="1", is_shared=False, file_name="k.jpg", rel_path="相机/k.jpg", size_bytes=3, sha1=hashlib.sha1(b"abc").hexdigest(), media_type="image", date_taken_ms=0)
                with self.assertRaises(service.MiCloudError) as ctx_mig:
                    svc.save_task({"id": t_gal, "name": "ok_gallery", "accountId": aid, "taskType": "gallery", "targetDir": "/nas/pool0/u100/data/nonempty_dir", "selectedAlbumIds": ["1"]})
                self.assertEqual(ctx_mig.exception.code, "TASK_DIR_NOT_EMPTY")
                self.assertIsNotNone(lgr.get_synced_item(t_gal, "keep1"))

                # External file dropped after save before first write blocks initial sync
                t_drv = created_ids["drive"]
                (data_dir / "d_drive").mkdir()
                (data_dir / "d_drive" / "stranger.txt").write_bytes(b"stranger")
                svc.enqueue_task(t_drv, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.list_runs(task_id=t_drv, limit=1)[0]["status"], "failed")
                self.assertIn("非空", svc.list_runs(task_id=t_drv, limit=1)[0]["message"])

                # 2. Reviewer A #2: running Gallery and Recorder block targetDir/private edits & seizing active roots
                for run_tid, run_type, extra in (
                    (t_gal, "gallery", {"selectedAlbumIds": ["1"], "includePrivateAlbum": True, "privateAlbumConfirmed": True, "privateParentPath": "/nas/pool0/u100/data/d_gal_priv", "privateFolderName": "sec", "privateHideDot": True}),
                    (created_ids["recorder"], "recorder", {"selectedCategories": ["recorder"]}),
                ):
                    state["pause"] = True
                    entered.clear()
                    release.clear()
                    svc.enqueue_task(run_tid, mode="sync", trigger_type="manual")
                    th = threading.Thread(target=svc.run_next_job_sync, daemon=True)
                    th.start()
                    self.assertTrue(entered.wait(timeout=3.0))
                    try:
                        with self.assertRaises(service.MiCloudError) as ctx_run:
                            svc.save_task({"id": run_tid, "name": "mv", "accountId": aid, "taskType": run_type, "targetDir": f"/nas/pool0/u100/data/mv_{run_type}", **extra})
                        self.assertEqual(ctx_run.exception.code, "TASK_RUNNING")
                        with self.assertRaises(service.MiCloudError) as ctx_seize:
                            svc.save_task({"name": "seize", "accountId": aid2, "taskType": "contact", "targetDir": f"/nas/pool0/u100/data/d_{run_type}"})
                        self.assertEqual(ctx_seize.exception.code, "TASK_DIR_CONFLICT")
                    finally:
                        state["pause"] = False
                        release.set()
                        th.join(timeout=3.0)

                # 3. Reviewer A #1: historical private root repair blocked when seized by Drive
                old_priv_root = data_dir / "OutsidePrivate" / ".OldSec"
                old_priv_root.mkdir(parents=True)
                drv_file = old_priv_root / "secret.jpg"
                drv_file.write_bytes(b"drive-31-bytes-untouched-123456")
                lgr.record_synced_item(
                    task_id=t_gal,
                    item_id="p_hist",
                    album_id=gallery.PRIVATE_ALBUM_ID,
                    is_shared=False,
                    file_name="secret.jpg",
                    rel_path="/nas/pool0/u100/data/OutsidePrivate/.OldSec/secret.jpg",
                    size_bytes=10,
                    sha1=hashlib.sha1(b"old-secret").hexdigest(),
                    media_type="image",
                    date_taken_ms=0,
                )
                with svc._lock:
                    svc._tasks[t_drv]["targetDir"] = "/nas/pool0/u100/data/OutsidePrivate/.OldSec"
                svc.enqueue_repair(t_gal, [{"itemId": "p_hist", "action": "overwrite"}])
                self.assertTrue(svc.run_next_job_sync())
                rep_hist = svc.list_runs(task_id=t_gal, limit=1)[0]
                self.assertEqual(rep_hist["failedCount"], 1)
                self.assertEqual(drv_file.read_bytes(), b"drive-31-bytes-untouched-123456")

                # 4. Reviewer A #4: blockedCode/blockedReason exposed + deduplicated auto-trigger alert + auto-clear
                with svc._lock:
                    svc._tasks[t_drv]["targetDir"] = "/nas/pool0/u100/data/d_gallery"
                t_drv_view = [t for t in svc.get_state()["tasks"] if t["id"] == t_drv][0]
                self.assertEqual(t_drv_view["blockedCode"], "TASK_DIR_CONFLICT")
                self.assertIn("重叠", t_drv_view["blockedReason"])
                with self.assertRaises(service.MiCloudError) as ctx_blk:
                    svc.enqueue_task(t_drv, mode="sync", trigger_type="schedule")
                svc._record_auto_trigger_block(t_drv, "schedule", ctx_blk.exception)
                svc._record_auto_trigger_block(t_drv, "schedule", ctx_blk.exception)
                blk_runs = [r for r in svc.list_runs(task_id=t_drv, limit=10) if r["triggerType"] == "schedule"]
                self.assertEqual(len(blk_runs), 1)
                svc.save_task({"id": t_drv, "name": "ok_drive", "accountId": aid, "taskType": "drive", "targetDir": "/nas/pool0/u100/data/d_drive_fixed", "driveScope": "all"})
                self.assertEqual([t for t in svc.get_state()["tasks"] if t["id"] == t_drv][0]["blockedCode"], "")

                # 5. Reviewer A #3: disabling private notes preserves old private root reservation
                t_note = created_ids["note"]
                svc.save_task({
                    "id": t_note,
                    "name": "ok_note",
                    "accountId": aid,
                    "taskType": "note",
                    "targetDir": "/nas/pool0/u100/data/d_note",
                    "includeTodo": False,
                    "includePrivateNotes": True,
                    "privateNotesConfirmed": True,
                    "privateParentPath": "/nas/pool0/u100/data/d_note",
                    "privateFolderName": "A",
                    "privateHideDot": False,
                })
                svc.enqueue_task(t_note, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                priv_row = lgr.get_synced_item(t_note, "note_md:n_priv")
                reg_row = lgr.get_synced_item(t_note, "note_md:n_reg")
                self.assertIsNotNone(priv_row)
                self.assertIsNotNone(reg_row)
                self.assertTrue(str(priv_row["relPath"]).startswith("/nas/pool0/u100/data/d_note/A/"))
                self.assertFalse(str(reg_row["relPath"]).startswith("A/"))
                # Disable private notes and re-sync: regular folder A must STILL stay isolated!
                state["notes_mode"] = 2
                svc._clients.pop(aid, None)
                svc.save_task({
                    "id": t_note,
                    "name": "ok_note",
                    "accountId": aid,
                    "taskType": "note",
                    "targetDir": "/nas/pool0/u100/data/d_note",
                    "includeTodo": False,
                    "includePrivateNotes": False,
                })
                svc.enqueue_task(t_note, mode="sync", trigger_type="manual")
                self.assertTrue(svc.run_next_job_sync())
                reg_row2 = lgr.get_synced_item(t_note, "note_md:n_reg")
                self.assertIsNotNone(reg_row2)
                self.assertFalse(str(reg_row2["relPath"]).startswith("A/"))
                self.assertIn("priv-body", (data_dir / "d_note" / "A" / str(priv_row["fileName"])).read_text(encoding="utf-8"))
            finally:
                svc.close()


if __name__ == "__main__":
    unittest.main()

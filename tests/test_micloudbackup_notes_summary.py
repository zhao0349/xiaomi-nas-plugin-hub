"""Offline structured-backup regressions for MiCloud note summaries."""

from __future__ import annotations

import json
import unittest
from typing import Any
from urllib.parse import parse_qs, urlsplit
from unittest import mock

if __package__:
    from . import test_micloudbackup_backend as fixture
else:  # unittest discover -s tests
    import test_micloudbackup_backend as fixture

import notes

service = fixture.service
_isolated_micloud_fixture = fixture._isolated_micloud_fixture


def page(**data):
    return 200, {"code": 0, "data": data}


class NoteSummaryTest(unittest.TestCase):
    def test_complete_metadata_count_with_explicit_paging_and_deduplication(self):
        calls = []
        private_calls = 0
        todo_calls = 0

        def http(path, **_kwargs):
            nonlocal private_calls, todo_calls
            calls.append(path)
            if path.startswith("/note/full/page"):
                return page(entries=[{"id": "note-a", "folderId": "0"}], folders=[], lastPage=True)
            if path.startswith("/note/full/folder"):
                private_calls += 1
                query = parse_qs(urlsplit(path).query, keep_blank_values=True)
                self.assertNotIn("lastNoteId", query)
                if private_calls == 1:
                    self.assertNotIn("noteId", query)
                else:
                    self.assertEqual(query.get("noteId"), [f"private-{private_calls - 1}"])
                if private_calls <= 21:
                    return page(
                        entries=[{"id": f"private-{private_calls}", "content": "not counted"}],
                        lastPage=False, lastNoteId=f"private-{private_calls}",
                    )
                return page(entries=[], lastPage=True, lastNoteId="private-21")
            if path.startswith("/todo/v1/user/records"):
                todo_calls += 1
                query = parse_qs(urlsplit(path).query, keep_blank_values=True)
                if todo_calls == 1:
                    self.assertEqual(query.get("syncToken"), [""])
                    return page(records=[
                        {"id": "a"}, {"id": "removed"},
                    ], hasMore=True, syncToken={"watermark": "w1", "syncExtraInfo": "ext1"})
                raw_tok = query.get("syncToken", [""])[0]
                self.assertEqual(json.loads(raw_tok), {"watermark": "w1", "syncExtraInfo": "ext1"})
                return page(records=[
                    {"id": "a"}, {"id": "b", "contentJson": {"entity": {"encryptInfo": {"encryptedRecordKey": "fixture"}}}},
                    {"id": "removed", "status": "deleted"},
                ], hasMore=False)
            self.fail("statistics must not request note detail, key material or another endpoint")

        client = mock.Mock(get_json=mock.Mock(side_effect=http))
        with mock.patch.object(notes, "unwrap_record_key", side_effect=AssertionError("no decryption in summary")), \
             mock.patch.object(notes, "decrypt_e2ee_text_with_key", side_effect=AssertionError("no decryption in summary")):
            summary = notes.summarize_notes(client)
        self.assertEqual(summary["noteCount"], 1)
        self.assertEqual(summary["folders"][0]["count"], 1)
        self.assertEqual(summary["privateNoteCount"], 21)
        self.assertEqual(summary["todoCount"], 2)
        self.assertEqual(private_calls, 22)
        self.assertEqual(todo_calls, 2)
        self.assertEqual(len(calls), 25)

    def test_todo_dict_sync_token_stall_and_empty_rejected(self):
        cases = (
            ("empty_dict", [
                page(records=[{"id": "t1", "contentJson": {"entity": {"content": "x"}}}], hasMore=True, syncToken={}),
            ]),
            ("stalled_reordered_dict", [
                page(records=[{"id": "t1", "contentJson": {"entity": {"content": "x"}}}], hasMore=True,
                     syncToken={"watermark": "w1", "syncExtraInfo": "ext1"}),
                page(records=[{"id": "t2", "contentJson": {"entity": {"content": "y"}}}], hasMore=True,
                     syncToken={"syncExtraInfo": "ext1", "watermark": "w1"}),
            ]),
        )
        for name, responses in cases:
            with self.subTest(case=name):
                client = mock.Mock(get_json=mock.Mock(side_effect=responses))
                with self.assertRaises(fixture.auth.MiCloudError) as exc:
                    notes.list_todos(client, {})
                self.assertEqual(exc.exception.code, "PAGINATION_INCOMPLETE")

    def test_incomplete_private_or_todo_summary_is_not_cached_as_zero(self):
        phase = {"fault": "private_partial"}
        private_calls = 0

        class Client:
            def get_json(self, path, **_kwargs):
                nonlocal private_calls
                if path.startswith("/note/full/page"):
                    return page(entries=[], folders=[], lastPage=True)
                if path.startswith("/note/full/folder"):
                    private_calls += 1
                    if phase["fault"] == "private_partial":
                        return page(entries=[{"id": f"private-{private_calls}"}], lastPage=False,
                                    lastNoteId=f"private-{private_calls}")
                    if phase["fault"] == "private_denied":
                        return 403, {"code": 403}
                    return page(entries=[], lastPage=True)
                if path.startswith("/todo/v1/user/records"):
                    if phase["fault"] == "todo_missing_end":
                        return page(records=[{"id": "todo-a"}])
                    if phase["fault"] == "todo_bad_row":
                        return page(records=[None], lastPage=True)
                    return page(records=[], lastPage=True)
                raise AssertionError("unexpected summary request")

        with fixture._isolated_micloud_fixture(lambda *_: Client()) as (svc, _, _, aid):
            for fault, expected in (
                ("private_partial", "PAGINATION_INCOMPLETE"),
                ("private_denied", "NOTE_API_FAILED"),
                ("todo_missing_end", "PAGINATION_INCOMPLETE"),
                ("todo_bad_row", "PAGINATION_INCOMPLETE"),
            ):
                with self.subTest(fault=fault):
                    phase["fault"] = fault
                    with self.assertRaises(fixture.auth.MiCloudError) as exc:
                        svc.get_note_summary(aid, refresh=False)
                    self.assertEqual(exc.exception.code, expected)
                    self.assertNotIn(aid, svc._note_summary_cache)
            phase["fault"] = ""
            summary = svc.get_note_summary(aid)
            self.assertEqual(summary["privateNoteCount"], 0)
            self.assertEqual(summary["todoCount"], 0)
            self.assertFalse(summary["cached"])
            self.assertTrue(svc.get_note_summary(aid)["cached"])

    def test_decrypt_note_entry_allows_only_truncated_snippet_prefix(self):
        import os
        import zlib
        crypto_openssl = fixture.crypto_openssl
        e2ee = fixture.e2ee

        app_key = os.urandom(32)
        record_key = os.urandom(32)
        record_iv = os.urandom(16)
        enc_rk = crypto_openssl.aes_256_gcm_encrypt(app_key, record_iv, record_key, b"")
        crc = zlib.crc32(record_key) & 0xFFFFFFFF
        enc_info = {
            "appKeyVersion": 1,
            "recordIV": e2ee.b64u_encode(record_iv),
            "encryptedRecordKey": e2ee.b64u_encode(enc_rk + crc.to_bytes(4, "big")),
        }
        mc_keys = {1: e2ee.b64u_encode(app_key)}
        plaintext = "笔记正文" * 80
        ct = e2ee.b64u_encode(
            e2ee.TEXT_E2EE_HEADER
            + crypto_openssl.aes_256_gcm_encrypt(record_key, record_iv, plaintext.encode("utf-8"), b"")
        )
        trunc_snippet = ct[:512]
        self.assertLess(len(trunc_snippet), len(ct))

        # Strict prefix of verified content -> falls back to decrypted content[:200].
        dec_ok = notes.decrypt_note_entry(
            {"id": "n1", "content": ct, "snippet": trunc_snippet, "encryptInfo": enc_info},
            mc_keys,
        )
        self.assertEqual(dec_ok["content"], plaintext)
        self.assertEqual(dec_ok["snippet"], plaintext[:200])
        self.assertNotIn("encryptInfo", dec_ok)

        # Non-prefix corrupted snippet -> must still fail closed.
        bad_snippet = e2ee.b64u_encode(e2ee.TEXT_E2EE_HEADER + os.urandom(40))
        with self.assertRaises(e2ee.E2eeError) as exc1:
            notes.decrypt_note_entry(
                {"id": "n2", "content": ct, "snippet": bad_snippet, "encryptInfo": enc_info},
                mc_keys,
            )
        self.assertEqual(exc1.exception.code, "E2EE_DECRYPT_FAILED")

        # Empty content + truncated snippet -> must still fail closed.
        with self.assertRaises(e2ee.E2eeError) as exc2:
            notes.decrypt_note_entry(
                {"id": "n3", "content": "", "snippet": trunc_snippet, "encryptInfo": enc_info},
                mc_keys,
            )
        self.assertEqual(exc2.exception.code, "E2EE_DECRYPT_FAILED")

    def test_sms_transient_retry_and_non_retryable_errors(self):
        import threading

        # Recovers from NETWORK_ERROR, 503, and 429 on thread pagination.
        responses = [
            fixture.auth.MiCloudError("NETWORK_ERROR", "连接小米云服务失败：URLError", 502),
            (503, {"code": 503}),
            (429, {"code": 429}),
            page(entries=[{"id": "m1", "body": "ok"}], nodata=True),
        ]
        client = mock.Mock(get_json=mock.Mock(side_effect=responses))
        msgs = service.list_thread_messages(client, "t1", {}, retry_backoff_sec=0.0)
        self.assertEqual([m["id"] for m in msgs], ["m1"])
        self.assertEqual(client.get_json.call_count, 4)

        # Does NOT retry 401 or 403.
        for st, expected_code in ((401, "AUTH_EXPIRED"), (403, "SMS_API_FAILED")):
            with self.subTest(status=st):
                c_err = mock.Mock(get_json=mock.Mock(return_value=(st, {"code": st})))
                with self.assertRaises(fixture.auth.MiCloudError) as caught:
                    service.list_thread_messages(c_err, "t1", {}, retry_backoff_sec=0.0)
                self.assertEqual(caught.exception.code, expected_code)
                self.assertEqual(c_err.get_json.call_count, 1)

        # Cancellation interrupts retry backoff immediately.
        cancel_ev = threading.Event()
        cancel_ev.set()
        c_cancel = mock.Mock(get_json=mock.Mock())
        with self.assertRaises(service.TaskCancelledError):
            service.list_thread_messages(c_cancel, "t1", {}, cancel_event=cancel_ev, retry_backoff_sec=5.0)
        c_cancel.get_json.assert_not_called()

    def test_sms_incremental_skip_checkpoint_resume_and_cleanup(self):
        class _VersionedSmsClient:
            def __init__(self) -> None:
                self.threads: list[dict[str, Any]] = []
                self.messages: dict[str, list[dict[str, Any]]] = {}
                self.fetched: list[str] = []
                self.fail_on: set[str] = set()

            def send_auto_renewal(self) -> bool:
                return True

            def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                url_path = urlsplit(path).path
                if url_path == "/sms/full/thread":
                    return page(entries=self.threads, lastPage=True)
                if url_path.startswith("/sms/full/thread/") and url_path.endswith("/pagination"):
                    tid = url_path.split("/")[4]
                    self.fetched.append(tid)
                    if tid in self.fail_on:
                        raise fixture.auth.MiCloudError("NETWORK_ERROR", "连接小米云服务失败：URLError", 502)
                    return page(entries=self.messages[tid], nodata=True)
                if url_path == "/sms/locked":
                    return page(entries=[], hasMore=False)
                raise AssertionError(f"Unexpected path: {path}")

        def _make_th(tid: str, tag: str, total: int, local_time: int, latest_id: str) -> dict[str, Any]:
            return {
                "entry": {
                    "threadId": tid,
                    "id": latest_id,
                    "tag": tag,
                    "total": total,
                    "localTime": local_time,
                    "lastUpdateTime": 0,
                }
            }

        client = _VersionedSmsClient()
        for idx in range(1, 5):
            tid = f"t{idx}"
            client.threads.append(_make_th(tid, f"tag_{idx}_v1", 1, 1700000000000 + idx, f"m{idx}_1"))
            client.messages[tid] = [{"id": f"m{idx}_1", "address": f"1008{idx}", "body": f"msg-{idx}-1", "folder": 0}]

        with _isolated_micloud_fixture(lambda *_: client) as (svc, _, data, aid):
            target = data / "sms_inc"
            target.mkdir(parents=True)
            saved = svc.save_task({
                "name": "SMS Incremental",
                "accountId": aid,
                "taskType": "sms",
                "targetDir": "/nas/pool0/u100/data/sms_inc",
                "smsIncludeLocked": True,
                "smsExportMarkdown": False,
                "smsExportCsv": False,
                "smsLookupContacts": False,
                "schedule": "manual",
            })
            tid = saved["task"]["id"]
            ledger = svc._get_ledger(aid)

            # 1. Interrupted Run 1: fails on t3 -> t1 & t2 checkpointed, archive not created.
            client.fail_on = {"t3"}
            svc.enqueue_task(tid)
            svc.run_next_job_sync()
            self.assertFalse((target / "sms_archive.json").exists())
            meta1 = ledger.get_sms_thread_cache_meta(tid)
            self.assertTrue(meta1["t1"][2] and not meta1["t1"][1])  # has_msgs=True, published=False
            self.assertTrue(meta1["t2"][2] and not meta1["t2"][1])
            self.assertNotIn("t3", meta1)

            # 2. Resume Run 2: t1 & t2 reused from checkpoint (zero fetches!), only t3 & t4 fetched.
            client.fail_on = set()
            client.fetched.clear()
            svc.enqueue_task(tid)
            svc.run_next_job_sync()
            self.assertEqual(client.fetched, ["t3", "t4"])
            arch = json.loads((target / "sms_archive.json").read_text(encoding="utf-8"))
            self.assertEqual(arch["count"], 4)
            self.assertEqual({m["id"] for m in arch["messages"]}, {"m1_1", "m2_1", "m3_1", "m4_1"})
            meta2 = ledger.get_sms_thread_cache_meta(tid)
            for k in ("t1", "t2", "t3", "t4"):
                self.assertEqual(meta2[k][1:], (True, False))  # published=True, has_msgs=False (blob wiped)

            # 3. Unchanged Run 3: zero thread pagination requests!
            client.fetched.clear()
            svc.enqueue_task(tid)
            svc.run_next_job_sync()
            self.assertEqual(client.fetched, [])

            # 4. Change t2 fingerprint -> ONLY t2 fetched and merged into archive.
            client.threads[1] = _make_th("t2", "tag_2_v2", 2, 1700000099999, "m2_2")
            client.messages["t2"].append({"id": "m2_2", "address": "10082", "body": "msg-2-2", "folder": 0})
            client.fetched.clear()
            svc.enqueue_task(tid)
            svc.run_next_job_sync()
            self.assertEqual(client.fetched, ["t2"])
            arch2 = json.loads((target / "sms_archive.json").read_text(encoding="utf-8"))
            self.assertEqual(arch2["count"], 5)
            self.assertIn("m2_2", {m["id"] for m in arch2["messages"]})

            # Restoring an older, valid JSON backup must not reuse fingerprints from the newer one.
            archive_path = target / "sms_archive.json"
            archive_path.write_text(json.dumps(arch, ensure_ascii=False, indent=2), encoding="utf-8")
            client.fetched.clear()
            svc.enqueue_task(tid)
            svc.run_next_job_sync()
            self.assertCountEqual(client.fetched, ["t1", "t2", "t3", "t4"])
            self.assertEqual(json.loads(archive_path.read_text(encoding="utf-8")), arch2)
            client.fetched.clear()
            svc.enqueue_task(tid)
            svc.run_next_job_sync()
            self.assertEqual(client.fetched, [])

            # A corrupted unpublished checkpoint must not be accepted as complete.
            client.threads[0] = _make_th("t1", "tag_1_v2", 2, 1700000099998, "m1_2")
            client.messages["t1"].append({"id": "m1_2", "address": "10081", "body": "msg-1-2", "folder": 0})
            fingerprint = service.sms_thread_fingerprint(client.threads[0]["entry"])
            ledger.save_sms_thread_checkpoints(tid, [("t1", fingerprint, client.messages["t1"])])
            for corrupt in ("{", "{}", "[1]"):
                with self.subTest(corrupt=corrupt):
                    with ledger._lock, ledger._conn:
                        ledger._conn.execute("UPDATE sms_thread_cache SET messages_json = ? WHERE task_id = ? AND thread_id = 't1'",
                                             (corrupt, tid))
                    before = archive_path.read_bytes()
                    client.fetched.clear()
                    svc.enqueue_task(tid)
                    svc.run_next_job_sync()
                    result = svc.list_runs(task_id=tid, limit=1)[0]
                    self.assertEqual(result["status"], "failed")
                    self.assertIn("保留原归档与检查点", result["message"])
                    self.assertEqual(archive_path.read_bytes(), before)
                    self.assertEqual(ledger.get_sms_thread_cache_meta(tid)["t1"][1:], (False, True))
                    self.assertEqual(ledger._conn.execute("SELECT messages_json FROM sms_thread_cache WHERE task_id = ? AND thread_id = 't1'", (tid,)).fetchone()[0], corrupt)
            ledger.save_sms_thread_checkpoints(tid, [("t1", fingerprint, client.messages["t1"])])
            svc.enqueue_task(tid)
            svc.run_next_job_sync()
            self.assertEqual(client.fetched, [])
            self.assertEqual(json.loads(archive_path.read_text(encoding="utf-8"))["count"], 6)
            self.assertEqual(ledger.get_sms_thread_cache_meta(tid)["t1"][1:], (True, False))

            # Reset & delete clean up sms_thread_cache.
            ledger.reset_task_target_state(tid)
            self.assertEqual(ledger.get_sms_thread_cache_meta(tid), {})
            ledger.save_sms_thread_checkpoints(tid, [("t1", "fp1", [{"id": "x"}])])
            self.assertIn("t1", ledger.get_sms_thread_cache_meta(tid))
            ledger.delete_task_records(tid)
            self.assertEqual(ledger.get_sms_thread_cache_meta(tid), {})

    def test_fetch_sms_threads_concurrent_throttle_and_abort(self):
        import threading
        import sms as sms_mod

        lock = threading.Lock()
        rate_limited = {"done": False}
        seen_tids: list[str] = []

        class _ConcurrentClient:
            def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                tid = urlsplit(path).path.split("/")[4]
                with lock:
                    if not rate_limited["done"] and tid == "t2":
                        rate_limited["done"] = True
                        return 429, {"code": 429}
                    seen_tids.append(tid)
                return page(entries=[{"id": f"m_{tid}", "body": tid}], nodata=True)

        done_callbacks: list[str] = []
        threads = [(f"t{i}", f"fp_{i}") for i in range(1, 9)]
        msgs = sms_mod.fetch_sms_threads_messages(
            _ConcurrentClient(),
            threads,
            {},
            max_workers=4,
            retry_backoff_sec=0.0,
            on_thread_done=lambda tid, _fp, _m: done_callbacks.append(tid),
        )
        self.assertEqual({m["id"] for m in msgs}, {f"m_t{i}" for i in range(1, 9)})
        self.assertEqual(set(done_callbacks), {f"t{i}" for i in range(1, 9)})
        self.assertTrue(rate_limited["done"])

        # Pre-cancelled event stops immediately.
        ev = threading.Event()
        ev.set()
        with self.assertRaises(service.TaskCancelledError):
            sms_mod.fetch_sms_threads_messages(_ConcurrentClient(), threads, {}, cancel_event=ev, max_workers=4)


if __name__ == "__main__":
    unittest.main()

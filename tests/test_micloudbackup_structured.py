"""Offline structured-backup regressions: archive recovery, SMS identity/paging and note summaries."""

from __future__ import annotations

import contextlib
import hashlib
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


class _StructuredClient:
    def __init__(self) -> None:
        self.threads: dict[str, list[dict[str, Any]]] = {"t1": []}
        self.locked: list[dict[str, Any]] = []
        self.calls: list[dict[str, Any]] = [{"id": "cl1", "number": "10086", "type": "incoming"}]
        self.overrides: dict[str, dict[str, Any]] = {}

    def send_auto_renewal(self) -> bool:
        return True

    def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
        url_path = urlsplit(path).path
        if url_path in self.overrides:
            return 200, {"code": 0, "data": self.overrides[url_path]}
        if url_path == "/sms/full/thread":
            data = {"hasMore": False, "entries": [{"entry": {"threadId": tid}} for tid in self.threads]}
        elif url_path.endswith("/pagination"):
            tid = url_path.split("/")[-2]
            data = {"nodata": True, "entries": self.threads[tid]}
        elif url_path == "/sms/locked":
            data = {"hasMore": False, "entries": self.locked}
        elif url_path == "/phonecall/full":
            data = {"lastPage": True, "entries": self.calls}
        else:
            raise AssertionError(path)
        return 200, {"code": 0, "data": data}


class _Pages:
    def __init__(self, pages: list[dict[str, Any]]) -> None:
        self.pages = list(pages)
        self.requests: list[dict[str, list[str]]] = []

    def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
        self.requests.append(parse_qs(urlsplit(path).query, keep_blank_values=True))
        return 200, {"code": 0, "data": self.pages.pop(0)}

    def locked_cursors(self) -> list[tuple[str, str]]:
        return [(q["syncTag"][0], q["syncSmsTag"][0]) for q in self.requests]


class MiCloudBackupSmsIntegrityTest(unittest.TestCase):
    @contextlib.contextmanager
    def _task(self, client: _StructuredClient, *, kind: str = "sms", **options: Any):
        with _isolated_micloud_fixture(lambda *_: client, aid="acct_fixture") as (svc, _, data, aid):
            task_opts = {
                "name": "fixture",
                "accountId": aid,
                "taskType": kind,
                "targetDir": "/nas/pool0/u100/data/archive",
                "smsIncludeLocked": True,
                "smsExportCsv": True,
                "smsExportMarkdown": True,
                "smsLookupContacts": False,
                "calllogExportCsv": True,
                "calllogLookupContacts": False,
                "schedule": "manual",
                **options,
            }
            yield svc, svc.save_task(task_opts)["task"]["id"], data / "archive"

    def _run(self, svc, task_id: str, *, status: str = "succeeded") -> None:
        svc.enqueue_task(task_id, mode="sync", trigger_type="manual")
        self.assertTrue(svc.run_next_job_sync())
        self.assertEqual(svc.list_runs(task_id=task_id, limit=1)[0]["status"], status)

    def _repair(self, svc, task_id: str, item_id: str, action: str) -> None:
        svc.enqueue_repair(task_id, [{"itemId": item_id, "action": action}])
        self.assertTrue(svc.run_next_job_sync())
        self.assertEqual(svc.list_runs(task_id=task_id, limit=1)[0]["status"], "succeeded")

    def _verify(self, svc, task_id: str) -> list[dict[str, Any]]:
        svc.enqueue_verify(task_id, verify_mode="deep")
        self.assertTrue(svc.run_next_job_sync())
        return svc.get_verify_report(task_id)["report"]["items"]

    def test_anonymous_sms_thread_identity_and_unambiguous_locked_join(self) -> None:
        msg = {"id": "", "address": "10086", "body": "same-body", "folder": 0, "localTime": 1700000000000}
        for threads in (["t1"], ["t1", "t2"]):
            with self.subTest(threads=threads), self._task(_StructuredClient()) as (svc, task_id, target):
                client = svc._get_client("acct_fixture")
                client.threads = {tid: [{**msg, "threadId": None}] for tid in threads}
                client.locked = [{**msg}]
                self._run(svc, task_id)
                path = target / "sms_archive.json"
                result = json.loads(path.read_text(encoding="utf-8"))["messages"]
                if len(threads) == 1:
                    self.assertEqual(len(result), 1)
                    self.assertEqual(result[0]["threadId"], "t1")
                    self.assertTrue(result[0]["locked"])
                    # Previous four-field anonymous IDs must migrate to the
                    # thread-aware identity without re-importing duplicates.
                    legacy = json.dumps([1700000000000, "10086", "same-body", 0], ensure_ascii=False).encode("utf-8")
                    result[0]["id"] = f"anon:{hashlib.sha256(legacy).hexdigest()[:16]}"
                    path.write_text(json.dumps({"count": 1, "messages": result}), encoding="utf-8")
                    self._run(svc, task_id)
                    migrated = json.loads(path.read_text(encoding="utf-8"))
                    self.assertEqual(migrated["count"], 1)
                    self.assertTrue(migrated["messages"][0]["locked"])
                    self.assertEqual(migrated["messages"][0]["threadId"], "t1")
                else:
                    self.assertEqual(len(result), 3)
                    self.assertEqual({m["threadId"] for m in result if m.get("threadId")}, {"t1", "t2"})
                    self.assertTrue(next(m for m in result if not m.get("threadId"))["locked"])
                    self.assertFalse(any(m.get("locked") for m in result if m.get("threadId")))
                stable = path.read_bytes()
                self._run(svc, task_id)
                self.assertEqual(path.read_bytes(), stable)

    def test_existing_and_forgotten_sms_conversations_keep_their_physical_paths(self) -> None:
        client = _StructuredClient()
        client.threads["t1"] = [{"id": "m1", "address": "a:b", "body": "first"}]
        with self._task(client) as (svc, task_id, target):
            def paths():
                return {r["itemId"]: r["relPath"] for r in svc._get_ledger("acct_fixture").iter_synced_items(task_id)
                        if r["itemId"].startswith("sms_conv:")}

            self._run(svc, task_id)
            retained = target / "conversations" / "a_b.md"
            original = retained.read_bytes()
            # An alphabetically earlier, colliding name cannot preempt the recorded file.
            client.threads["t1"].append({"id": "m2", "address": "a/b", "body": "second"})
            self._run(svc, task_id)
            self.assertEqual(paths()["sms_conv:a:b"], "conversations/a_b.md")
            self.assertNotEqual(paths()["sms_conv:a/b"].lower(), "conversations/a_b.md")
            self.assertEqual(retained.read_bytes(), original)
            pinned_second = paths()["sms_conv:a/b"]

            # The same reservation also holds for a file left behind by an explicit forget.
            retained.write_bytes(b"locally preserved conversation file")
            self.assertEqual(self._verify(svc, task_id)[0]["itemId"], "sms_conv:a:b")
            self._repair(svc, task_id, "sms_conv:a:b", "forget")
            self.assertEqual(retained.read_bytes(), b"locally preserved conversation file")
            client.threads["t1"].append({"id": "m3", "address": "a?b", "body": "third"})
            self._run(svc, task_id)
            self.assertEqual(retained.read_bytes(), b"locally preserved conversation file")
            conversations = paths()
            self.assertEqual(len(conversations), 3)
            self.assertEqual(len(set(conversations.values())), 3)
            self.assertEqual(conversations["sms_conv:a/b"], pinned_second)
            self.assertNotIn("conversations/a_b.md", conversations.values())
            self._run(svc, task_id)
            self.assertEqual(paths(), conversations)
            self.assertEqual(retained.read_bytes(), b"locally preserved conversation file")

    def test_corrupt_master_after_forget_still_allows_explicit_recovery(self) -> None:
        for kind in ("sms", "calllog"):
            client = _StructuredClient()
            client.threads["t1"] = [{"id": "m1", "address": "10086", "body": "first"}]
            with self.subTest(kind=kind), self._task(
                client, kind=kind, smsExportCsv=False, smsExportMarkdown=False, calllogExportCsv=False,
            ) as (svc, task_id, target):
                self._run(svc, task_id)
                archive = target / f"{kind}_archive.json"
                bad_bytes = b"{corrupt-master"
                archive.write_bytes(bad_bytes)
                item_id = f"{kind}:json"
                self.assertEqual(self._verify(svc, task_id)[0]["itemId"], item_id)
                self._repair(svc, task_id, item_id, "forget")
                self.assertEqual(svc._get_ledger("acct_fixture").iter_synced_items(task_id), [])
                self._run(svc, task_id, status="failed")
                report = self._verify(svc, task_id)
                self.assertEqual([(r["itemId"], r["status"]) for r in report], [(item_id, "sha1_mismatch")])
                self._repair(svc, task_id, item_id, "copy")
                self.assertEqual(archive.read_bytes(), bad_bytes)
                self.assertEqual(self._verify(svc, task_id)[0]["itemId"], item_id)
                self._repair(svc, task_id, item_id, "overwrite")
                self.assertEqual(json.loads(archive.read_text(encoding="utf-8"))["count"], 1)
                self.assertTrue(any(p.read_bytes() == bad_bytes for p in (target / "_history").rglob("*") if p.is_file()))
                self.assertEqual(self._verify(svc, task_id), [])
                self._run(svc, task_id)

    def test_sms_and_calllog_incomplete_lists_preserve_published_archives(self) -> None:
        client = _StructuredClient()
        client.threads["t1"] = [{"id": "m1", "address": "10086", "body": "first"}]
        msg = {"id": "new", "address": "10010", "body": "new"}
        faults = [
            ("/sms/full/thread", {"entries": [{"threadId": "t1"}]}),
            ("/sms/full/thread", {"watermark": {"syncTag": "0", "syncThreadTag": "0"}, "entries": [{"threadId": "t1"}]}),
            ("/sms/full/thread", {"lastPage": True, "entries": [{"threadId": "t1"}, None]}),
            ("/sms/full/thread", {"lastPage": True, "entries": [{"entry": {"snippet": "missing id"}}]}),
            ("/sms/full/thread/t1/pagination", {"entries": [msg]}),
            ("/sms/full/thread/t1/pagination", {"nodata": True, "entries": [msg, None]}),
            ("/sms/full/thread/t1/pagination", {"nodata": True, "entries": [{"id": [], "body": "bad id"}]}),
            ("/sms/locked", {"entries": [msg]}),
            ("/sms/locked", {"hasMore": False, "entries": [msg, None]}),
        ]
        with self._task(client) as (svc, task_id, target):
            self._run(svc, task_id)
            original = {p.relative_to(target): p.read_bytes() for p in target.rglob("*") if p.is_file()}
            for path, data in faults:
                with self.subTest(path=path, data=data):
                    client.overrides = {path: data}
                    self._run(svc, task_id, status="failed")
                    self.assertEqual(
                        {p.relative_to(target): p.read_bytes() for p in target.rglob("*") if p.is_file()},
                        original,
                    )
        client = _StructuredClient()
        with self._task(client, kind="calllog") as (svc, task_id, target):
            self._run(svc, task_id)
            original = {p.relative_to(target): p.read_bytes() for p in target.rglob("*") if p.is_file()}
            client.overrides = {"/phonecall/full": {"lastPage": True, "entries": [client.calls[0], None]}}
            self._run(svc, task_id, status="failed")
            self.assertEqual(
                {p.relative_to(target): p.read_bytes() for p in target.rglob("*") if p.is_file()},
                original,
            )

    def test_sms_valid_empty_sentinel_and_tombstones_preserve_local_history(self) -> None:
        class _TwoPages:
            def __init__(self, first: dict[str, Any]) -> None:
                self.pages = [first, {"entries": []}]

            def get_json(self, _path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                return 200, {"code": 0, "data": self.pages.pop(0)}

        for function, first, args in (
            (service.list_sms_threads, {"watermark": {"syncTag": "1", "syncThreadTag": "1"}, "entries": [{"threadId": "t1"}]}, ()),
            (service.list_thread_messages, {"syncTag": "p1", "entries": [{"id": "m1", "body": "message"}]}, ("t1", {})),
            (service.list_locked_sms, {"watermark": {"syncTag": "1", "syncSmsTag": "1"}, "entries": [{"id": "m2", "body": "locked"}]}, ({},)),
        ):
            with self.subTest(function=function.__name__):
                fake = _TwoPages(first)
                self.assertEqual(len(function(fake, *args)), 1)
                self.assertFalse(fake.pages)

        client = _StructuredClient()
        client.threads["t1"] = [{"id": "m1", "address": "10086", "body": "historical"}]
        client.locked = [{"id": "l1", "address": "10010", "body": "locked historical"}]
        with self._task(client) as (svc, task_id, target):
            self._run(svc, task_id)
            client.overrides = {
                "/sms/full/thread": {"hasMore": False, "entries": [
                    {"threadId": "t1"}, {"threadId": "transient"}, {"operation": "delete", "threadId": "transient"},
                ]},
                "/sms/full/thread/t1/pagination": {"nodata": True, "entries": [
                    {"id": "m1", "deleted": True}, {"id": "m2", "body": "temporary"}, {"id": "m2", "purged": True},
                ]},
                "/sms/locked": {"hasMore": False, "entries": [
                    {"id": "l1", "deleted": True}, {"id": "l2", "body": "temporary"}, {"id": "l2", "purged": True},
                ]},
            }
            self._run(svc, task_id)
            archive = json.loads((target / "sms_archive.json").read_text(encoding="utf-8"))
            self.assertEqual({r["id"] for r in archive["messages"]}, {"m1", "l1"})
        client = _StructuredClient()
        with self._task(client, kind="calllog") as (svc, task_id, target):
            self._run(svc, task_id)
            client.calls = [
                {"id": "cl1", "status": "deleted"},
                {"id": "cl2", "number": "10010"}, {"id": "cl2", "status": "deleted"},
            ]
            self._run(svc, task_id)
            archive = json.loads((target / "calllog_archive.json").read_text(encoding="utf-8"))
            self.assertEqual({r["id"] for r in archive["records"]}, {"cl1"})

    def test_sms_collision_namespaces_preserve_legacy_files_and_repair_distinct_groups(self) -> None:
        client = _StructuredClient()
        client.threads["t1"] = [
            {"id": "m1", "address": "thread_9", "body": "original peer message"},
            {"id": "m2", "address": "10010", "body": "unrelated message"},
        ]
        with self._task(client) as (svc, task_id, target):
            def rows():
                return {r["itemId"]: r["relPath"] for r in svc._get_ledger("acct_fixture").iter_synced_items(task_id)}
            self._run(svc, task_id)
            original = rows()
            old_file = target / original["sms_conv:thread_9"]
            old_bytes = old_file.read_bytes()
            client.threads["9"] = [{"id": "m3", "body": "numberless message"}]
            # An actual peer spelling similar to the internal alias must not
            # steal either collision group's new identity.
            client.threads["t1"].append({"id": "m4", "address": "peer:thread_9", "body": "literal alias message"})
            self._run(svc, task_id)
            paths = rows()
            self.assertEqual(paths["sms_conv:thread_9"], original["sms_conv:thread_9"])
            self.assertEqual(paths["sms_conv:10010"], original["sms_conv:10010"])
            self.assertEqual(old_file.read_bytes(), old_bytes)
            colliding = {
                "sms_conv: peer:thread_9": "original peer message",
                "sms_conv: fallback:thread_9": "numberless message",
                "sms_conv:peer:thread_9": "literal alias message",
            }
            self.assertEqual(len({paths[k] for k in colliding}), 3)
            self.assertNotIn(original["sms_conv:thread_9"], {paths[k] for k in colliding})
            for key, body in colliding.items():
                text = (target / paths[key]).read_text(encoding="utf-8")
                self.assertIn(body, text)
                self.assertFalse(any(other in text for other in colliding.values() if other != body))
            self.assertEqual(self._verify(svc, task_id), [])
            expected = {key: (target / paths[key]).read_bytes() for key in colliding}
            for key in colliding:
                (target / paths[key]).unlink()
            self.assertEqual({r["itemId"] for r in self._verify(svc, task_id)}, set(colliding))
            svc.enqueue_repair(task_id, [{"itemId": key, "action": "redownload"} for key in colliding])
            self.assertTrue(svc.run_next_job_sync())
            self.assertEqual(svc.list_runs(task_id=task_id, limit=1)[0]["status"], "succeeded")
            self.assertEqual({key: (target / paths[key]).read_bytes() for key in colliding}, expected)
            self._run(svc, task_id)
            self.assertEqual(rows(), paths)
            self.assertEqual(old_file.read_bytes(), old_bytes)

    def test_sms_empty_page_cursor_signals_and_cycles(self) -> None:
        for fn, args, cursor_fields, first_row, final_row, terminal in (
            (service.list_sms_threads, (), ("syncTag", "syncThreadTag"),
             {"threadId": "t1"}, {"threadId": "t2"}, {"lastPage": True}),
            (service.list_thread_messages, ("t1", {}), ("syncTag",),
             {"id": "m1"}, {"id": "m2"}, {"nodata": True}),
            (service.list_locked_sms, ({},), ("syncTag", "syncSmsTag"),
             {"id": "l1"}, {"id": "l2"}, {"hasMore": False}),
        ):
            def cursor(tag: str) -> dict[str, Any]:
                fields = {field: tag for field in cursor_fields}
                return {"watermark": fields} if len(cursor_fields) == 2 else fields

            first = {"entries": [first_row], **cursor("page1")}
            advanced_empty = {"entries": [], **cursor("page2")}
            last = {"entries": [final_row], **terminal}
            id_field = "threadId" if fn is service.list_sms_threads else "id"
            with self.subTest(endpoint=fn.__name__, scenario="advancing empty page"):
                client = _Pages([first, advanced_empty, last])
                self.assertEqual([row[id_field] for row in fn(client, *args)], [first_row[id_field], final_row[id_field]])
                self.assertEqual(len(client.requests), 3)
                for field in cursor_fields:
                    self.assertEqual(client.requests[1][field], ["page1"])
                    self.assertEqual(client.requests[2][field], ["page2"])
                self.assertFalse(client.pages)
            with self.subTest(endpoint=fn.__name__, scenario="explicit more on first empty page"):
                client = _Pages([{"entries": [], **cursor("page1"), "hasMore": True}, last])
                self.assertEqual([row[id_field] for row in fn(client, *args)], [final_row[id_field]])
                self.assertEqual(len(client.requests), 2)
                for field in cursor_fields:
                    self.assertEqual(client.requests[1][field], ["page1"])
                self.assertFalse(client.pages)
            for end_page in (
                {"entries": [], **cursor("page1")},
                {"entries": []},
                {"entries": [], **cursor("page2"), **terminal},
            ):
                with self.subTest(endpoint=fn.__name__, terminal=end_page):
                    client = _Pages([first, end_page])
                    self.assertEqual([row[id_field] for row in fn(client, *args)], [first_row[id_field]])
                    self.assertEqual(len(client.requests), 2)
                    self.assertFalse(client.pages)
            for incomplete_pages in (
                [first, {"entries": [], **cursor("page1"), "hasMore": True}],
                [first, {"entries": [], "hasMore": True}],
                [first, advanced_empty, {"entries": [], **cursor("page1")}],
            ):
                with self.subTest(endpoint=fn.__name__, incomplete=incomplete_pages):
                    client = _Pages(incomplete_pages)
                    with self.assertRaises(service.MiCloudError) as exc:
                        fn(client, *args)
                    self.assertEqual(exc.exception.code, "PAGINATION_INCOMPLETE")
                    self.assertFalse(client.pages)

    def test_locked_sms_preserves_omitted_secondary_cursor_and_rejects_explicit_wipe(self) -> None:
        first = {"entries": [{"id": "l1"}], "watermark": {"syncTag": "1", "syncSmsTag": "a"}}
        final = {"entries": [{"id": "l2"}], "hasMore": False}
        for secondary in ({}, {"syncSmsTag": None}):
            with self.subTest(secondary=secondary, scenario="advance"):
                client = _Pages([first, {"entries": [], "watermark": {"syncTag": "2", **secondary}}, final])
                self.assertEqual([row["id"] for row in service.list_locked_sms(client, {})], ["l1", "l2"])
                self.assertEqual(client.locked_cursors(), [("", ""), ("1", "a"), ("2", "a")])
                self.assertFalse(client.pages)
            with self.subTest(secondary=secondary, scenario="stable"):
                client = _Pages([first, {"entries": [], "watermark": {"syncTag": "1", **secondary}}])
                self.assertEqual([row["id"] for row in service.list_locked_sms(client, {})], ["l1"])
                self.assertEqual(client.locked_cursors(), [("", ""), ("1", "a")])
                self.assertFalse(client.pages)

        for invalid in (
            {"entries": [], "watermark": {"syncTag": "2", "syncSmsTag": ""}},
            {"entries": [], "watermark": {"syncTag": "1", "syncSmsTag": "   "}},
            {"entries": [], "watermark": {"syncSmsTag": ""}},
            {"entries": [{"id": "l2"}], "watermark": {"syncTag": "2", "syncSmsTag": ""}},
            {"entries": [], "watermark": {"syncSmsTag": "b"}},
            {"entries": [], "watermark": {"syncTag": None, "syncSmsTag": "b"}},
            {"entries": [], "watermark": {"syncTag": "", "syncSmsTag": "b"}},
        ):
            with self.subTest(invalid=invalid):
                client = _Pages([first, invalid])
                with self.assertRaises(service.MiCloudError) as exc:
                    service.list_locked_sms(client, {})
                self.assertEqual(exc.exception.code, "PAGINATION_INCOMPLETE")
                self.assertEqual(client.locked_cursors(), [("", ""), ("1", "a")])

        client = _Pages([
            first,
            {"entries": [], "watermark": {"syncTag": "2"}},
            {"entries": [], "watermark": {"syncTag": "1"}},
        ])
        with self.assertRaises(service.MiCloudError) as exc:
            service.list_locked_sms(client, {})
        self.assertEqual(exc.exception.code, "PAGINATION_INCOMPLETE")
        self.assertEqual(client.locked_cursors(), [("", ""), ("1", "a"), ("2", "a")])

        # Explicit termination takes precedence over an unusable continuation
        # cursor, while an empty secondary value is valid before one is held.
        client = _Pages([first, {"entries": [], "hasMore": False, "watermark": {"syncTag": "2", "syncSmsTag": ""}}])
        self.assertEqual([row["id"] for row in service.list_locked_sms(client, {})], ["l1"])
        self.assertEqual(client.locked_cursors(), [("", ""), ("1", "a")])
        client = _Pages([
            {"entries": [{"id": "l1"}], "watermark": {"syncTag": "1", "syncSmsTag": ""}},
            {"entries": [{"id": "l2"}], "hasMore": False},
        ])
        self.assertEqual([row["id"] for row in service.list_locked_sms(client, {})], ["l1", "l2"])
        self.assertEqual(client.locked_cursors(), [("", ""), ("1", "")])

    def test_sms_sync_archives_records_after_advancing_empty_pages(self) -> None:
        class _ProgressingClient(_StructuredClient):
            def __init__(self) -> None:
                super().__init__()
                self.page_responses = {
                    ("/sms/full/thread", "0"): {
                        "entries": [{"threadId": "t1"}], "watermark": {"syncTag": "1", "syncThreadTag": "1"},
                    },
                    ("/sms/full/thread", "1"): {
                        "entries": [], "watermark": {"syncTag": "2", "syncThreadTag": "2"},
                    },
                    ("/sms/full/thread", "2"): {"entries": [{"threadId": "t2"}], "lastPage": True},
                    ("/sms/full/thread/t1/pagination", ""): {
                        "entries": [{"id": "m1", "address": "10086", "body": "first message"}], "syncTag": "p1",
                    },
                    ("/sms/full/thread/t1/pagination", "p1"): {"entries": [], "syncTag": "p2"},
                    ("/sms/full/thread/t1/pagination", "p2"): {
                        "entries": [{"id": "m2", "address": "10086", "body": "message after empty page"}], "nodata": True,
                    },
                    ("/sms/full/thread/t2/pagination", ""): {
                        "entries": [{"id": "m3", "address": "10010", "body": "thread after empty page"}], "nodata": True,
                    },
                    ("/sms/locked", ""): {
                        "entries": [{"id": "l1", "address": "10086", "body": "first locked"}],
                        "watermark": {"syncTag": "1", "syncSmsTag": "a"},
                    },
                    ("/sms/locked", "1"): {
                        "entries": [], "watermark": {"syncTag": "2"},
                    },
                    ("/sms/locked", "2"): {
                        "entries": [{"id": "l2", "address": "10086", "body": "locked after empty page"}], "hasMore": False,
                    },
                }

            def get_json(self, path: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
                url = urlsplit(path)
                query = parse_qs(url.query, keep_blank_values=True)
                tag = query["syncTag"][0]
                if url.path == "/sms/locked" and tag:
                    if query["syncSmsTag"] != ["a"]:
                        # Simulate the server returning a valid end response to
                        # a request that has lost the secondary cursor.
                        return 200, {"code": 0, "data": {"entries": [], "hasMore": False}}
                return 200, {"code": 0, "data": self.page_responses.pop((url.path, tag))}

        client = _ProgressingClient()
        with self._task(client) as (svc, task_id, target):
            self._run(svc, task_id)
            self.assertFalse(client.page_responses)
            archive = json.loads((target / "sms_archive.json").read_text(encoding="utf-8"))
            self.assertEqual(archive["count"], 5)
            self.assertEqual({row["id"] for row in archive["messages"]}, {"m1", "m2", "m3", "l1", "l2"})
            self.assertEqual({row["id"] for row in archive["messages"] if row.get("locked")}, {"l1", "l2"})
            csv_text = (target / "sms_archive.csv").read_text(encoding="utf-8-sig")
            self.assertIn("message after empty page", csv_text)
            self.assertIn("thread after empty page", csv_text)
            self.assertIn("locked after empty page", csv_text)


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
                return page(
                    entries=[{"id": f"private-{private_calls}", "content": "not counted"}],
                    lastPage=private_calls == 21, lastNoteId=f"private-{private_calls}",
                )
            if path.startswith("/todo/v1/user/records"):
                todo_calls += 1
                if todo_calls == 1:
                    return page(records=[
                        {"id": "a"}, {"id": "removed"},
                    ], lastPage=False, syncToken="next")
                return page(records=[
                    {"id": "a"}, {"id": "b", "contentJson": {"entity": {"encryptInfo": {"encryptedRecordKey": "fixture"}}}},
                    {"id": "removed", "status": "deleted"},
                ], lastPage=True)
            self.fail("statistics must not request note detail, key material or another endpoint")

        client = mock.Mock(get_json=mock.Mock(side_effect=http))
        with mock.patch.object(notes, "unwrap_record_key", side_effect=AssertionError("no decryption in summary")), \
             mock.patch.object(notes, "decrypt_e2ee_text_with_key", side_effect=AssertionError("no decryption in summary")):
            summary = notes.summarize_notes(client)
        self.assertEqual(summary["noteCount"], 1)
        self.assertEqual(summary["folders"][0]["count"], 1)
        self.assertEqual(summary["privateNoteCount"], 21)
        self.assertEqual(summary["todoCount"], 2)
        self.assertEqual(private_calls, 21)
        self.assertEqual(todo_calls, 2)
        self.assertEqual(len(calls), 24)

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


if __name__ == "__main__":
    unittest.main()

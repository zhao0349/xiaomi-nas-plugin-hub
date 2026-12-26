"""Offline note statistics: complete metadata listings, no detail or decryption."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

if __package__:
    from . import test_micloudbackup_backend as fixture
else:  # unittest discover -s tests
    import test_micloudbackup_backend as fixture

import notes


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
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            (pool / "u100" / "data").mkdir(parents=True)
            sandbox = fixture.DataPoolSandbox(pool, "u100", require_ready=True, require_mount=False)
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

            svc = fixture.service.MiCloudBackupService(
                root / "state", sandbox, client_factory=lambda *_: Client(),
                start_scheduler=False, start_realtime=False,
            )
            try:
                aid = "fixture"
                svc._accounts_meta[aid] = {"userId": "100", "nickname": "fixture", "status": "ok"}
                svc._sessions[aid] = {"userId": "100", "deviceId": "fixture", "cloudCookies": {"serviceToken": "fixture"}}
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
            finally:
                svc.close()


if __name__ == "__main__":
    unittest.main()

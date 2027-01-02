"""Offline provider contract tests for conflict reclassification, batching, and scale."""

from __future__ import annotations

import io
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from hub.security import DataPoolSandbox

if __package__:
    from .test_micloudbackup_rebuild_provider import (
        _RebuildProviderTestMixin,
        digest,
        ledger,
        proto,
        provider,
        rebuild,
    )
else:
    from test_micloudbackup_rebuild_provider import (
        _RebuildProviderTestMixin,
        digest,
        ledger,
        proto,
        provider,
        rebuild,
    )


class RebuildProviderConflictsAndScaleTest(_RebuildProviderTestMixin, unittest.TestCase):
    def test_pending_conflict_reclassifies_after_cloud_rename_without_touching_old_file(self):
        # Case A: rename to a clean path converts the conflict into an ordinary retry item.
        (self.backup / "old.mp3").write_bytes(b"local original")
        body = b"cloud bytes"
        instance = self.make_provider([self.row("old.mp3", body, id="item")], {"item": body})
        self.assertEqual(self.run_provider(instance)[0], "partial")
        self.snapshots.append(provider.snapshot_from_allocated_rows([self.row("new.mp3", body, id="item")], complete=True))
        with self.assertRaises(rebuild.RebuildError) as caught:
            self.resolve(instance, {"item": "keep_cloud"})
        self.assertEqual(caught.exception.code, "REBUILD_CHANGED")
        self.assertEqual(self.reads, [])
        self.assertEqual((self.backup / "old.mp3").read_bytes(), b"local original")
        self.assertTrue(self.book.is_rebuild_path_retained("new", "old.mp3"))
        self.assertEqual(self.book.list_rebuild_conflicts("new"), [])
        self.assertFalse((self.backup / "new.mp3").exists())

        # Case B: rename to another locally conflicting path updates the pending conflict
        # without applying the old decision.
        (self.backup / "new.mp3").write_bytes(b"new local")
        self.snapshots.append(provider.snapshot_from_allocated_rows(
            [self.row("new.mp3", body, id="item")], complete=True,
        ))
        self.assertEqual(self.run_provider(instance)[0], "partial")
        self.assertEqual(self.book.list_rebuild_conflicts("new")[0]["fileName"], "new.mp3")
        (self.backup / "conflict.mp3").write_bytes(b"other local")
        self.snapshots.append(provider.snapshot_from_allocated_rows(
            [self.row("conflict.mp3", body, id="item")], complete=True,
        ))
        with self.assertRaises(rebuild.RebuildError) as caught:
            self.resolve(instance, {"item": "keep_cloud"})
        self.assertEqual(caught.exception.code, "REBUILD_CHANGED")
        self.assertEqual(self.reads, [])
        self.assertEqual((self.backup / "old.mp3").read_bytes(), b"local original")
        self.assertEqual((self.backup / "conflict.mp3").read_bytes(), b"other local")
        pending = self.book.list_rebuild_conflicts("new")
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["fileName"], "conflict.mp3")
        self.assertTrue(self.book.is_rebuild_path_retained("new", "new.mp3"))
        self.assertEqual(self.resolve(instance, {"item": "keep_cloud"})[0], "succeeded")
        self.assertEqual((self.backup / "conflict.mp3").read_bytes(), body)
        self.assertEqual((self.backup / "old.mp3").read_bytes(), b"local original")

    def test_renamed_conflict_onto_local_only_path_disallows_keep_cloud(self):
        for action in ("keep_both", "keep_local"):
            with self.subTest(action=action), tempfile.TemporaryDirectory() as tmp:
                saved = (self.backup, self.book, self.snapshots, self.sandbox, self.task, self.logical)
                try:
                    pool = Path(tmp) / "pool0"
                    self.backup = pool / "u100/data/rebuild"
                    self.backup.mkdir(parents=True)
                    self.sandbox = DataPoolSandbox(pool, "u100", require_ready=True, require_mount=False)
                    self.book = ledger.AccountLedger(Path(tmp) / "ledger.sqlite3")
                    self.addCleanup(self.book.close)
                    self.book.mark_rebuild_started("new")
                    self.snapshots = []
                    self.reads.clear()
                    body = b"cloud bytes"
                    (self.backup / "old.mp3").write_bytes(b"old local")
                    (self.backup / "local_only.mp3").write_bytes(b"unmanaged owner file")
                    inst = self.make_provider([self.row("old.mp3", body, id="item")], {"item": body})
                    self.assertEqual(self.run_provider(inst)[0], "partial")
                    self.assertTrue(self.book.is_rebuild_path_retained("new", "local_only.mp3"))

                    self.snapshots.append(provider.snapshot_from_allocated_rows(
                        [self.row("local_only.mp3", body, id="item")], complete=True,
                    ))
                    with self.assertRaises(rebuild.RebuildError) as caught:
                        self.resolve(inst, {"item": "keep_cloud"})
                    self.assertEqual(caught.exception.code, "REBUILD_CHANGED")
                    pending, = self.book.list_rebuild_conflicts("new")
                    self.assertEqual(pending["fileName"], "local_only.mp3")
                    self.assertNotIn("keep_cloud", pending["allowedDecisions"])
                    self.assertCountEqual(pending["allowedDecisions"], ["keep_local", "keep_both"])
                    self.assertEqual((self.backup / "local_only.mp3").read_bytes(), b"unmanaged owner file")

                    # Even a forged/stale keep_cloud request must fail before writing disk or _history.
                    with self.assertRaises(rebuild.RebuildError) as caught:
                        self.resolve(inst, {"item": "keep_cloud"})
                    self.assertEqual(caught.exception.code, "REBUILD_CHANGED")
                    self.assertEqual((self.backup / "local_only.mp3").read_bytes(), b"unmanaged owner file")
                    hist_dir = self.backup / "_history"
                    hist_before = {p.name for p in hist_dir.iterdir()} if hist_dir.exists() else set()

                    self.assertEqual(self.resolve(inst, {"item": action})[0], "succeeded")
                    self.assertEqual(self.book.list_rebuild_conflicts("new"), [])
                    self.assertEqual((self.backup / "local_only.mp3").read_bytes(), b"unmanaged owner file")
                    hist_after = {p.name for p in hist_dir.iterdir()} if hist_dir.exists() else set()
                    self.assertEqual(hist_after, hist_before)
                    if action == "keep_both":
                        actual = self.book.get_synced_item("new", "item")["relPath"]
                        self.assertNotEqual(actual, "local_only.mp3")
                        self.assertEqual((self.backup / actual).read_bytes(), body)
                    else:
                        self.assertIsNone(self.book.get_synced_item("new", "item"))
                finally:
                    self.backup, self.book, self.snapshots, self.sandbox, self.task, self.logical = saved

    def test_rebuild_scales_commits_and_rebuild_choices_selects_sublinearly(self):
        primary_count = 240
        sidecar_count = 80
        conflict_count = 60
        local_only_count = 120
        batch_size = 100

        rows = []
        bodies = {}
        for i in range(primary_count):
            name = f"ok_{i:03d}.jpg"
            payload = f"ok-body-{i}".encode()
            (self.backup / name).write_bytes(payload)
            iid = f"ok:{i}"
            rows.append(self.row(name, payload, id=iid))
            bodies[iid] = payload
            if i < sidecar_count:
                sname = f"{name}.xmp"
                spayload = f"xmp-body-{i}".encode()
                (self.backup / sname).write_bytes(spayload)
                sid = f"sidecar:{iid}"
                rows.append(self.row(sname, spayload, id=sid, generated=True, ledger=False, anchor=iid, suffix=".xmp"))
                bodies[sid] = spayload

        for i in range(conflict_count):
            name = f"conflict_{i:03d}.jpg"
            (self.backup / name).write_bytes(f"local-conflict-{i}".encode())
            payload = f"cloud-conflict-{i}".encode()
            iid = f"conflict:{i}"
            rows.append(self.row(name, payload, id=iid))
            bodies[iid] = payload

        for i in range(local_only_count):
            (self.backup / f"local_only_{i:03d}.txt").write_bytes(f"local-only-{i}".encode())

        inst = self.make_provider(rows, bodies, write_batch_size=batch_size, write_flush_interval_sec=60.0)
        commits = 0
        choice_selects = 0

        def trace(sql: str) -> None:
            nonlocal commits, choice_selects
            norm = " ".join(sql.strip().upper().split())
            if norm.startswith("COMMIT"):
                commits += 1
            elif norm.startswith("SELECT") and "REBUILD_CHOICES" in norm:
                choice_selects += 1

        self.book._conn.set_trace_callback(trace)
        try:
            status, _, _, report = self.run_provider(inst)
        finally:
            self.book._conn.set_trace_callback(None)

        self.assertEqual(status, "partial")
        self.assertEqual(self.book.count_synced("new"), primary_count)
        self.assertEqual(len(self.book.list_rebuild_conflicts("new")), conflict_count)
        self.assertEqual(len(self.book.iter_rebuild_sidecars("new")), sidecar_count)
        report_lines = (self.backup / report.removeprefix(self.logical + "/")).read_text().splitlines()
        self.assertEqual(len(report_lines), local_only_count)
        # 1 conflict chunk + 4 verified chunks (320 items / 100) + 2 local-only chunks + 1 manifest commit = 8 commits.
        self.assertLessEqual(commits, 15, f"expected O(N/chunk) commits, got {commits}")
        # 1 bulk list_rebuild_decisions + 1 conflict batch check + 4 verified batch checks + 1 managed_paths + 2 local-only checks.
        self.assertLessEqual(choice_selects, 15, f"expected O(N/chunk) rebuild_choices SELECTs, got {choice_selects}")

    def test_rebuild_flushes_on_chunk_threshold_time_threshold_and_mid_run_cancel(self):
        rows = []
        bodies = {}
        for i in range(5):
            name = f"f_{i}.jpg"
            payload = f"body-{i}".encode()
            iid = f"item:{i}"
            rows.append(self.row(name, payload, id=iid))
            bodies[iid] = payload

        # 1) Chunk threshold + mid-run cancellation flushes remaining verified items before exit.
        inst = self.make_provider(rows, bodies, write_batch_size=2, write_flush_interval_sec=60.0)
        synced_at_progress = []

        def on_progress(**event):
            if event.get("phase") == "downloading" and event.get("currentFile"):
                synced_at_progress.append((event["processed"], self.book.count_synced("new")))
                if event["processed"] == 3:
                    # 3 items verified so far: chunk 1 (2 items) already committed, 3rd item buffered.
                    self.cancel.set()

        with self.assertRaises(rebuild.RebuildError) as caught:
            self.run_provider(inst, on_progress)
        self.assertEqual(caught.exception.code, "REBUILD_CANCELLED")
        # Before the 4th item starts, chunk 1 (2 items) was already durable in SQLite.
        self.assertIn((3, 2), synced_at_progress)
        # Cleanup flush persisted the 3rd already-verified item too.
        self.assertEqual(self.book.count_synced("new"), 3)

        # 2) Time-based flush commits before reaching write_batch_size.
        self.cancel.clear()
        self.reads.clear()
        inst_time = self.make_provider(rows, bodies, write_batch_size=100, write_flush_interval_sec=0.0)
        commits = 0

        def trace(sql: str) -> None:
            nonlocal commits
            if sql.strip().upper().startswith("COMMIT"):
                commits += 1

        self.book._conn.set_trace_callback(trace)
        try:
            status, _, _, _ = self.run_provider(inst_time)
        finally:
            self.book._conn.set_trace_callback(None)
        self.assertEqual(status, "succeeded")
        self.assertEqual(self.book.count_synced("new"), 5)
        # With interval=0.0, every verified item triggers a time-based flush (5) + 1 manifest commit.
        self.assertGreaterEqual(commits, 5)

    def test_reclassify_incomplete_items_avoids_full_rebuild_choices_scan(self):
        # Seed 500 keep_local choices plus 12 ordinary files to retry.
        self.book.record_rebuild_local_only_batch(
            "new",
            [(f"local:{i:04d}", "local", f"local_only_{i:04d}.jpg") for i in range(500)],
        )
        rows = []
        bodies = {}
        retry_ids = []
        for i in range(12):
            iid = f"retry:{i}"
            name = f"retry_{i:02d}.jpg"
            payload = f"retry-payload-{i}".encode()
            rows.append(self.row(name, payload, id=iid))
            bodies[iid] = payload
            retry_ids.append(iid)

        # Case 1: source without bind_paths must not scan rebuild_choices or query synced_items per retry item.
        inst = self.make_provider(rows, bodies)
        full_choice_scans = []
        synced_selects = []

        def trace(sql: str) -> None:
            norm = " ".join(sql.strip().upper().split())
            if norm.startswith("SELECT") and "FROM REBUILD_CHOICES" in norm and "AND" not in norm:
                full_choice_scans.append(norm)
            if norm.startswith("SELECT") and "FROM SYNCED_ITEMS" in norm:
                synced_selects.append(norm)

        stats = dict(downloaded=0, skipped=0, failed=0, bytes=0)
        with mock.patch.object(self.book, "list_rebuild_decisions", wraps=self.book.list_rebuild_decisions) as list_dec_plain:
            self.book._conn.set_trace_callback(trace)
            try:
                handled = inst.reclassify_incomplete_items(
                    self.task, ledger=self.book, item_ids=retry_ids, cancel=self.cancel,
                    check_ownership=self.own, progress=lambda **kw: None, stats=stats,
                )
            finally:
                self.book._conn.set_trace_callback(None)

        self.assertEqual(handled, set(retry_ids))
        self.assertEqual(stats["downloaded"], 12)
        self.assertEqual(self.book.count_synced("new"), 12)
        self.assertEqual(list_dec_plain.call_count, 0)
        self.assertEqual(full_choice_scans, [])
        # Only the single initial iter_synced_items() in _read(); zero per-item queries in _execute_root().
        self.assertEqual(len(synced_selects), 1)

        # Case 2: source WITH callable bind_paths binds non-pending synced paths via SQL without scanning all keep_local rows.
        self.book.record_synced_item(
            task_id="new", item_id="existing_ok", album_id="album", is_shared=False,
            file_name="existing_ok.jpg", rel_path="existing_ok.jpg", size_bytes=2,
            sha1=digest(b"ok"), disk_sha1=digest(b"ok"), date_taken_ms=0,
        )
        self.book.record_synced_item(
            task_id="new", item_id="stale_pending", album_id="album", is_shared=False,
            file_name="stale_pending.jpg", rel_path="stale_pending.jpg", size_bytes=2,
            sha1=digest(b"st"), disk_sha1=digest(b"st"), date_taken_ms=0,
        )
        self.book._conn.execute(
            "INSERT INTO rebuild_choices VALUES (?,?,?,?,?,?,?,?)",
            ("new", "stale_pending", "pending_conflict", "stale_pending.jpg",
             self.book._choice_path_key("stale_pending.jpg"), "", "", digest(b"st")),
        )
        self.book._conn.commit()

        bound_calls = []
        extra_rows = [
            self.row(f"bound_{i:02d}.jpg", f"bound-body-{i}".encode(), id=f"bound:{i}")
            for i in range(3)
        ]
        extra_bodies = {f"bound:{i}": f"bound-body-{i}".encode() for i in range(3)}
        extra_snapshot = provider.snapshot_from_allocated_rows(extra_rows, complete=True)

        def bind_source(task, *, drive_segments, evidence, cancel, progress=None):
            return SimpleNamespace(
                snapshot=extra_snapshot,
                failure_payload=lambda entry, metadata: {"id": entry.item_id},
                fetch=lambda entry, **kw: io.BytesIO(extra_bodies[entry.item_id]),
                bind_paths=lambda mapping, *, private: bound_calls.append((private, dict(mapping))),
            )

        inst_bind = provider.TaskRebuildProvider(
            self.sandbox, get_ledger=lambda aid: self.book, source_factory=bind_source,
        )
        full_choice_scans.clear()
        with mock.patch.object(self.book, "list_rebuild_decisions", wraps=self.book.list_rebuild_decisions) as list_dec:
            self.book._conn.set_trace_callback(trace)
            try:
                handled_bind = inst_bind.reclassify_incomplete_items(
                    self.task, ledger=self.book, item_ids=[f"bound:{i}" for i in range(3)],
                    cancel=self.cancel, check_ownership=self.own,
                    progress=lambda **kw: None, stats=dict(downloaded=0, skipped=0, failed=0, bytes=0),
                )
            finally:
                self.book._conn.set_trace_callback(None)

        self.assertEqual(handled_bind, {f"bound:{i}" for i in range(3)})
        self.assertEqual(list_dec.call_count, 0)
        self.assertEqual(full_choice_scans, [])
        self.assertEqual(len(bound_calls), 3)
        for private, mapping in bound_calls:
            self.assertFalse(private)
            self.assertEqual(mapping.get("existing_ok"), "existing_ok.jpg")
            self.assertNotIn("stale_pending", mapping)

    def test_reclassify_incomplete_items_bind_paths_scans_once_and_sees_batch_updates(self):
        # Seed 500 already-synced paths plus an attachment previously recorded at an old path
        # and a pending_conflict row that must stay excluded from bound mappings.
        self.book.record_rebuild_verified_batch(
            "new",
            synced_items=[
                {
                    "item_id": f"pre:{i:04d}",
                    "album_id": "album",
                    "is_shared": False,
                    "file_name": f"pre_{i:04d}.jpg",
                    "rel_path": f"pre_{i:04d}.jpg",
                    "size_bytes": 4,
                    "sha1": digest(f"p{i}".encode()),
                    "disk_sha1": digest(f"p{i}".encode()),
                    "date_taken_ms": 0,
                }
                for i in range(500)
            ] + [
                {
                    "item_id": "note_att:n1:a1",
                    "album_id": "album",
                    "is_shared": False,
                    "file_name": "att_old.jpg",
                    "rel_path": "notes/att_old.jpg",
                    "size_bytes": 3,
                    "sha1": digest(b"old"),
                    "disk_sha1": digest(b"old"),
                    "date_taken_ms": 0,
                },
                {
                    "item_id": "stale_pending",
                    "album_id": "album",
                    "is_shared": False,
                    "file_name": "stale_pending.jpg",
                    "rel_path": "stale_pending.jpg",
                    "size_bytes": 2,
                    "sha1": digest(b"st"),
                    "disk_sha1": digest(b"st"),
                    "date_taken_ms": 0,
                },
            ],
        )
        self.book._conn.execute(
            "INSERT INTO rebuild_choices VALUES (?,?,?,?,?,?,?,?)",
            ("new", "stale_pending", "pending_conflict", "stale_pending.jpg",
             self.book._choice_path_key("stale_pending.jpg"), "", "", digest(b"st")),
        )
        self.book._conn.commit()

        # Retry 12 items: an attachment moving to a new path, a note depending on that attachment
        # (sorting after note_att:n1:a1), and 10 additional items.
        (self.backup / "notes").mkdir(parents=True, exist_ok=True)
        att_body = b"new-attachment-bytes"
        note_initial = b"link:notes/att_old.jpg"
        rows = [
            self.row("notes/att_new.jpg", att_body, id="note_att:n1:a1"),
            self.row("notes/note.md", note_initial, id="note_md:n1", dependsOn=["note_att:n1:a1"]),
        ]
        bodies = {"note_att:n1:a1": att_body, "note_md:n1": note_initial}
        retry_ids = ["note_att:n1:a1", "note_md:n1"]
        for i in range(10):
            iid = f"note_extra:{i:02d}"
            body = f"extra-body-{i}".encode()
            rows.append(self.row(f"notes/extra_{i:02d}.md", body, id=iid))
            bodies[iid] = body
            retry_ids.append(iid)

        snap = provider.snapshot_from_allocated_rows(rows, complete=True)
        bound_by_private = {}
        note_observed_att_path = []

        def bind_paths(mapping, *, private):
            bound_by_private[private] = dict(mapping)

        def prepare(entry, path, *, metadata, cancel):
            if entry.item_id == "note_md:n1":
                att_path = bound_by_private.get(False, {}).get("note_att:n1:a1")
                note_observed_att_path.append(att_path)
                self.assertNotIn("stale_pending", bound_by_private.get(False, {}))
                if att_path:
                    path.write_bytes(f"link:{att_path}".encode("utf-8"))

        def bind_source(task, *, drive_segments, evidence, cancel, progress=None):
            return SimpleNamespace(
                snapshot=snap,
                failure_payload=lambda entry, metadata: {"id": entry.item_id},
                fetch=lambda entry, **kw: io.BytesIO(bodies[entry.item_id]),
                bind_paths=bind_paths,
                prepare=prepare,
            )

        inst = provider.TaskRebuildProvider(
            self.sandbox, get_ledger=lambda aid: self.book, source_factory=bind_source,
        )
        stats = dict(downloaded=0, skipped=0, failed=0, bytes=0)
        with mock.patch.object(self.book, "list_synced_item_paths", wraps=self.book.list_synced_item_paths) as list_paths, \
             mock.patch.object(self.book, "list_rebuild_decisions", wraps=self.book.list_rebuild_decisions) as list_dec:
            handled = inst.reclassify_incomplete_items(
                self.task, ledger=self.book, item_ids=retry_ids, cancel=self.cancel,
                check_ownership=self.own, progress=lambda **kw: None, stats=stats,
            )

        self.assertEqual(handled, set(retry_ids))
        self.assertEqual(stats["downloaded"], 12)
        self.assertEqual(list_dec.call_count, 0)
        # Built once for the retry batch rather than 12 full synced_items scans.
        self.assertEqual(list_paths.call_count, 1)
        # Later note in the same batch observed the attachment's newly committed path, not att_old.jpg.
        self.assertEqual(note_observed_att_path, ["notes/att_new.jpg"])
        self.assertEqual((self.backup / "notes" / "note.md").read_bytes(), b"link:notes/att_new.jpg")


if __name__ == "__main__":
    unittest.main()

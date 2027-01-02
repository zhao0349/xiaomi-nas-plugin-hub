"""Independent offline provider contract over real scoped SQLite rebuild evidence."""
from __future__ import annotations

import hashlib
import importlib.util
import io
import sys
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from shared.plugin_runtime.security import DataPoolSandbox

if __package__:
    from . import test_micloudbackup_rebuild as proto
else:
    import test_micloudbackup_rebuild as proto

rebuild = proto.rebuild
ledger = proto.fixture.ledger
_spec = importlib.util.spec_from_file_location("mcb_rebuild_provider", proto.fixture.BACKEND_DIR / "rebuild_provider.py")
assert _spec and _spec.loader
provider = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = provider
with mock.patch.object(sys, "path", [str(proto.fixture.BACKEND_DIR), *sys.path]), mock.patch.dict(
    sys.modules, {"rebuild": rebuild, "ledger": ledger}
):
    _spec.loader.exec_module(provider)


def digest(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


class RebuildProviderTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.backup = self.work / "pool0/u100/data/rebuild"
        self.backup.mkdir(parents=True)
        self.logical = "/nas/pool0/u100/data/rebuild"
        self.sandbox = DataPoolSandbox(self.work / "pool0", "u100", require_ready=True, require_mount=False)
        self.book = ledger.AccountLedger(self.work / "state/ledger.sqlite3")
        self.addCleanup(self.book.close)
        self.task = {"id": "new", "accountId": "account", "taskType": "gallery",
                     "targetDir": self.logical, "dirPreset": "album_flat"}
        self.cancel = threading.Event()
        self.lock = threading.RLock()
        self.snapshots = []
        self.reads = []
        self.config = []

    def own(self, root):
        self.assertIn(root, (self.logical, self.task.get("privateEffectivePath")))

    def row(self, path, cloud_data, **other):
        return {"id": "item", "relPath": path, "size": len(cloud_data),
                "sha1": digest(cloud_data), "albumId": "album", **other}

    def make_provider(self, rows, bodies, *, complete=True, drive_segments=(), prepare=None,
                      write_batch_size=provider.REBUILD_WRITE_BATCH_SIZE,
                      write_flush_interval_sec=provider.REBUILD_WRITE_FLUSH_INTERVAL_SEC):
        snapshot = provider.snapshot_from_allocated_rows(rows, complete=complete, drive_segments=drive_segments)
        self.snapshots = [snapshot]

        def enumerate_manifest(task, *, drive_segments):
            self.assertEqual(task["id"], self.task["id"])
            return self.snapshots[-1]

        def get_ledger(account_id):
            self.assertEqual(account_id, self.task["accountId"])
            return self.book

        def fetch(task, entry, *, metadata, cancel):
            self.assertEqual(task["id"], self.task["id"])
            self.assertIn("albumId", metadata)
            self.assertIs(cancel, self.cancel)
            self.reads.append(entry.item_id)
            return io.BytesIO(bodies[entry.item_id])

        def source(task, *, drive_segments, evidence, cancel, progress=None):
            return SimpleNamespace(snapshot=enumerate_manifest(task, drive_segments=drive_segments),
                                   failure_payload=lambda entry, metadata: {"id":entry.item_id},
                                   fetch=lambda entry, **kw: fetch(task, entry, **kw),
                                   prepare=(lambda entry, path, **kw: prepare(task, entry, path, **kw)) if prepare else None)
        return provider.TaskRebuildProvider(
            self.sandbox, get_ledger=get_ledger, source_factory=source,
            write_batch_size=write_batch_size,
            write_flush_interval_sec=write_flush_interval_sec,
        )

    def run_provider(self, instance, progress=lambda **kw: None):
        return instance.run(self.task, ledger=self.book, cancel=self.cancel, check_ownership=self.own,
                            progress=progress, stats=dict(downloaded=0, skipped=0, failed=0, bytes=0),
                            run_id="run-fixture")

    def resolve(self, instance, actions, progress=lambda **kw: None):
        return instance.resolve_conflicts(self.task, ledger=self.book, cancel=self.cancel,
                                          check_ownership=self.own, progress=progress,
                                          stats=dict(downloaded=0, skipped=0, failed=0, bytes=0),
                                          actions=[dict(itemId=iid, action=choice) for iid, choice in actions.items()])

    def test_metadata_evidence_and_interrupted_manifest_keep_durable_rows(self):
        source, local_bytes = b"raw jpeg", b"raw jpeg plus metadata"
        (self.backup / "photo.jpg").write_bytes(local_bytes)
        self.book.record_synced_item(task_id="old", item_id="item", album_id="album", is_shared=False,
                                     file_name="photo.jpg", rel_path="photo.jpg", size_bytes=len(local_bytes),
                                     sha1=digest(source), disk_sha1=digest(local_bytes), date_taken_ms=0)
        scope = ledger.rebuild_scope(self.task)
        self.book.delete_task_records("old", retain_rebuild_scope=scope)
        instance = self.make_provider([self.row("photo.jpg", source)], {"item": source})
        with mock.patch.object(self.book, "commit_rebuild_manifest", side_effect=OSError("synthetic failure")):
            with self.assertRaises(OSError):
                self.run_provider(instance)
        self.assertEqual(self.book.count_synced("new"), 1)
        self.assertTrue(self.book.get_rebuild_evidence(scope))
        self.assertEqual(self.run_provider(instance)[0], "succeeded")
        self.assertEqual(self.reads, [])
        self.assertEqual(self.book.get_synced_item("new", "item")["diskSha1"], digest(local_bytes))
        self.assertEqual(self.book.get_rebuild_evidence(scope), [])

    def test_resume_report_does_not_claim_managed_files_removed_from_cloud(self):
        private = self.logical + "/私密"
        self.task.update(includePrivateAlbum=True, privateEffectivePath=private)
        (self.backup / "私密").mkdir()
        rows = [self.row("photo.jpg", b"main"), self.row("photo.jpg.xmp", b"xmp", id="sidecar:item",
                        generated=True, ledger=False, anchor="item", suffix=".xmp"),
                self.row("private.jpg", b"private", id="p", albumId="1000", private=True)]
        instance = self.make_provider(rows, {"item": b"main", "sidecar:item": b"xmp", "p": b"private"})

        def stop_before_report(**event):
            if event["phase"] == "local_only":
                self.cancel.set()
        with self.assertRaises(rebuild.RebuildError) as caught:
            self.run_provider(instance, stop_before_report)
        self.assertEqual(caught.exception.code, "REBUILD_CANCELLED")
        self.assertEqual(self.book.count_synced("new"), 2)

        self.cancel.clear()
        self.snapshots.append(provider.snapshot_from_allocated_rows([], complete=True))
        # Same filename as the managed photo, but this private-root file is genuinely local-only.
        (self.backup / "私密/photo.jpg").write_bytes(b"foreign")
        status, _, _, report = self.run_provider(instance)
        self.assertEqual(status, "succeeded")
        self.assertEqual((self.backup / report.removeprefix(self.logical + "/")).read_text().splitlines(),
                         [private + "/photo.jpg"])
        self.assertFalse(self.book.is_rebuild_path_retained("new", "photo.jpg", item_id="item"))
        self.assertFalse(self.book.is_rebuild_path_retained("new", private + "/private.jpg", item_id="p"))
        self.assertTrue(self.book.is_rebuild_path_retained("new", private + "/photo.jpg"))

    def test_pending_conflict_rejects_cloud_metadata_drift(self):
        (self.backup / "file").write_bytes(b"original")
        instance = self.make_provider([self.row("file", b"payload")], {"item": b"payload"})
        self.assertEqual(self.run_provider(instance)[0], "partial")
        current = self.snapshots[-1]
        self.snapshots.append(replace(current, item_metadata={"item": {"albumId": "another album"}}))
        with self.assertRaises(rebuild.RebuildError) as caught:
            self.resolve(instance, {"item": "keep_cloud"})
        self.assertEqual(caught.exception.code, "REBUILD_CHANGED")
        self.assertEqual(self.reads, [])
        self.assertEqual((self.backup / "file").read_bytes(), b"original")
        self.assertTrue(self.book.is_rebuild_conflict_pending("new", "item"))

    def test_same_path_cloud_revision_refreshes_pending_conflicts_before_new_confirmation(self):
        original = b"local file"
        paths = {"one": "one.txt", "two": "two.txt"}
        for path in paths.values():
            (self.backup / path).write_bytes(original)
        bodies = {iid: b"old cloud " + iid.encode() for iid in paths}
        def rows():
            return [self.row(path, bodies[iid], id=iid) for iid, path in paths.items()]
        instance = self.make_provider(rows(), bodies)
        self.assertEqual(self.run_provider(instance)[0], "partial")
        bodies.update({iid: b"new cloud version " + iid.encode() for iid in paths})
        self.snapshots.append(provider.snapshot_from_allocated_rows(rows(), complete=True))
        decisions = {"one": "keep_cloud", "two": "keep_both"}
        with self.assertRaises(rebuild.RebuildError) as caught:
            self.resolve(instance, decisions)
        self.assertEqual(caught.exception.code, "REBUILD_CHANGED")
        self.assertEqual(self.reads, [])
        self.assertTrue(all((self.backup / p).read_bytes() == original for p in paths.values()))
        self.assertEqual(self.resolve(instance, decisions)[0], "succeeded")
        self.assertEqual((self.backup / paths["one"]).read_bytes(), bodies["one"])
        self.assertEqual((self.backup / paths["two"]).read_bytes(), original)
        self.assertIn(original, [p.read_bytes() for p in (self.backup / "_history").iterdir()])
        actual = self.book.get_synced_item("new", "two")["relPath"]
        self.assertNotEqual(actual, paths["two"])
        self.assertEqual((self.backup / actual).read_bytes(), bodies["two"])
        self.assertEqual(self.book.list_rebuild_conflicts("new"), [])

    def test_keep_local_finishes_without_claiming_synced(self):
        (self.backup / "local").write_bytes(b"original")
        instance = self.make_provider([self.row("local", b"cloud")], {"item": b"cloud"})
        self.assertEqual(self.run_provider(instance)[0], "partial")
        self.resolve(instance, {"item": "keep_local"})
        self.assertEqual(self.reads, [])
        self.assertEqual((self.backup / "local").read_bytes(), b"original")
        self.assertEqual(self.book.count_synced("new"), 0)
        self.assertEqual(self.book.get_rebuild_decision("new", "item")["action"], "keep_local")

    def test_incomplete_snapshot_never_downloads(self):
        instance = self.make_provider([self.row("file", b"cloud")], {"item": b"cloud"}, complete=False)
        with self.assertRaises(rebuild.RebuildError) as caught:
            self.run_provider(instance)
        self.assertEqual(caught.exception.code, "REBUILD_INCOMPLETE")
        self.assertEqual(self.reads, [])
        self.assertFalse((self.backup / "file").exists())

    def test_structured_without_real_cloud_digest_is_not_inferred_from_disk(self):
        self.task["taskType"] = "note"
        (self.backup / "archive.json").write_bytes(b"previous json")
        instance = self.make_provider([{"id": "item", "relPath": "archive.json", "albumId": "notes"}], {})
        self.assertEqual(self.run_provider(instance)[0], "partial")
        self.assertEqual(self.book.list_rebuild_conflicts("new")[0]["errorCode"], "REBUILD_UNKNOWN_DIGEST")
        with self.assertRaises(rebuild.RebuildError):
            self.resolve(instance, {"item": "keep_cloud"})
        self.resolve(instance, {"item": "keep_local"})
        self.assertEqual(self.reads, [])
        self.assertEqual(self.book.count_synced("new"), 0)

    def test_private_subtree_has_independent_choices_and_combined_local_only_report(self):
        private = self.logical + "/私密"
        self.task.update(includePrivateAlbum=True, privateEffectivePath=private)
        (self.backup / "私密").mkdir()
        for file in (self.backup / "same.jpg", self.backup / "私密/same.jpg",
                     self.backup / "local.txt", self.backup / "私密/local.txt"):
            file.write_bytes(b"old")
        rows = [self.row("same.jpg", b"new-main"),
                self.row("same.jpg", b"new-private", id="p", albumId="1000", private=True),
                self.row("other.txt", b"unchanged", id="other")]
        inst = self.make_provider(rows, {"item": b"new-main", "p": b"new-private"})
        (self.backup / "other.txt").write_bytes(b"unchanged")
        events = []
        def capture(**event):
            events.append(event)
        result = self.run_provider(inst, capture)
        checking = [e for e in events if e["phase"] == "rebuilding"]
        self.assertEqual([e["processed"] for e in checking if e["currentFile"]], [0, 1, 2])
        self.assertEqual((checking[-1]["processed"], checking[-1]["totalItems"], checking[-1]["percent"]), (3, 3, 100))
        self.assertEqual(result[0], "partial")
        report = self.backup / result[3].removeprefix(self.logical + "/")
        self.assertCountEqual(report.read_text().splitlines(), [self.logical + "/local.txt", private + "/local.txt"])
        self.assertEqual((self.backup / "same.jpg").read_bytes(), b"old")
        self.assertEqual((self.backup / "私密/same.jpg").read_bytes(), b"old")
        events.clear()
        inspect = rebuild._inspect
        archive_checks = []
        def observe_inspection(path, rel, **kwargs):
            if path == self.backup / "same.jpg":
                archive_checks.append(events[-1])
            return inspect(path, rel, **kwargs)
        with mock.patch.object(rebuild, "_inspect", side_effect=observe_inspection):
            self.resolve(inst, {"item": "keep_cloud", "p": "keep_local"}, capture)
        self.assertTrue(archive_checks)
        self.assertEqual([e["phase"] for e in archive_checks], ["resolve_conflicts"])
        self.assertEqual((archive_checks[0]["currentFile"], archive_checks[0]["processed"], archive_checks[0]["percent"]),
                         ("same.jpg", 1, 50))
        resolving = [e for e in events if e["phase"] == "resolve_conflicts"]
        self.assertTrue(all(e["totalItems"] == 2 for e in resolving))
        self.assertEqual([(e["processed"], e["percent"]) for e in resolving if e["currentFile"] == "same.jpg"],
                         [(0, 0), (1, 50), (1, 50)])
        self.assertEqual(resolving[-1]["percent"], 100)
        self.assertEqual((self.backup / "same.jpg").read_bytes(), b"new-main")
        self.assertEqual((self.backup / "私密/same.jpg").read_bytes(), b"old")
        self.assertEqual(self.book.count_synced("new"), 2)
        self.assertIn(b"old", [p.read_bytes() for p in (self.backup / "_history").iterdir() if p != report])

    def test_fresh_gallery_cursor_commits_only_after_complete_enumeration(self):
        (self.backup / "file").write_bytes(b"local")
        p = self.make_provider([self.row("file", b"cloud", sha1=None)], {})
        self.snapshots[-1] = replace(self.snapshots[-1], gallery_cursors=(("album", "fresh"), ("empty", "checked")))
        with mock.patch.object(self.book, "commit_rebuild_manifest", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.run_provider(p)
        self.assertEqual(self.book.get_cursor("new", "empty"), "0")
        self.assertTrue(self.book.is_rebuild_conflict_pending("new", "item"))
        self.run_provider(p)
        self.assertEqual(self.book.get_cursor("new", "album"), "fresh")
        self.assertEqual(self.book.get_cursor("new", "empty"), "checked")
        self.assertTrue(self.book.is_rebuild_conflict_pending("new", "item"))

    def test_public_manifest_file_cannot_be_parent_of_private_root(self):
        self.task.update(includePrivateAlbum=True, privateEffectivePath=self.logical + "/x/y")
        inst = self.make_provider([self.row("x", b"not a directory")], {})
        with self.assertRaises(rebuild.RebuildError) as caught:
            self.run_provider(inst)
        self.assertEqual(caught.exception.code, "REBUILD_INCOMPLETE")
        self.assertFalse(self.reads)

    def test_incomplete_source_and_failed_download_remain_ordinary_retry_items(self):
        instance = self.make_provider([self.row("a", b"expected", id="a"),
                                       self.row("b", b"valid", id="b"),
                                       self.row("c", b"unknown", id="c", sha1=None)],
                                      {"a": b"wrong", "b": b"valid"})
        result = self.run_provider(instance)
        self.assertEqual(result[:3], ("partial", "重建同步完成：新增 1，已复用 0，待处理冲突 0，其他失败 2", True))
        self.assertEqual((self.backup / "b").read_bytes(), b"valid")
        self.assertFalse((self.backup / "a").exists())
        self.assertFalse((self.backup / "c").exists())
        self.assertEqual(self.book.list_rebuild_conflicts("new"), [])
        self.assertEqual({r["itemId"] for r in self.book.list_failed_items("new")}, {"a","c"})
        self.assertCountEqual(self.reads, ["a", "b"])

    def test_failed_companion_group_commit_preserves_all_choices_for_retry(self):
        (self.backup / "photo.jpg").write_bytes(b"local")
        primary = self.row("photo.jpg", b"cloud", id="photo")
        side = self.row("photo.jpg.xmp", b"metadata", id="sidecar:photo", generated=True,
                        ledger=False, anchor="photo", suffix=".xmp")
        instance = self.make_provider([primary, side], {"photo": b"cloud", "sidecar:photo": b"metadata"})
        self.assertEqual(self.run_provider(instance)[0], "partial")
        with mock.patch.object(self.book, "resolve_rebuild_conflicts", side_effect=OSError("simulated commit failure")):
            with self.assertRaises(OSError):
                self.resolve(instance, {"photo":"keep_both"})
        self.assertTrue(self.book.is_rebuild_conflict_pending("new", "photo"))
        self.assertTrue(self.book.is_rebuild_conflict_pending("new", "sidecar:photo"))
        copied = sorted(p.name for p in self.backup.iterdir())
        self.resolve(instance, {"photo":"keep_both"})
        self.assertEqual(sorted(p.name for p in self.backup.iterdir()), copied)
        actual = self.book.get_synced_item("new", "photo")["relPath"]
        self.assertEqual((self.backup / actual).read_bytes(), b"cloud")
        self.assertEqual((self.backup / (actual+".xmp")).read_bytes(), b"metadata")
        self.assertFalse(self.book.list_rebuild_conflicts("new"))

    def test_paired_copy_avoids_retained_names_even_after_local_files_move_away(self):
        # Only the companion's new path is protected. Both decisions must still be executable together.
        body, meta = b"cloud", b"metadata"
        def media(name):
            return [self.row(name, body, id="photo"),
                    self.row(name + ".xmp", meta, id="sidecar:photo", generated=True,
                             ledger=False, anchor="photo", suffix=".xmp")]
        (self.backup / "old.jpg").write_bytes(b"local")
        suffix = ".rebuild-" + digest(("photo:" + digest(body)).encode())[:12]
        reserved = ["new.jpg.xmp", f"new{suffix}.jpg", f"new{suffix}-1.jpg.xmp"]
        for name in reserved:
            (self.backup / name).write_bytes(b"local")
        inst = self.make_provider(media("old.jpg"), {"photo": body, "sidecar:photo": meta})
        self.assertEqual(self.run_provider(inst)[0], "partial")
        for name in reserved:
            (self.backup / name).rename(self.backup / ("moved-" + name))
        self.snapshots.append(provider.snapshot_from_allocated_rows(media("new.jpg"), complete=True))
        with self.assertRaises(provider.RebuildUserError):
            self.resolve(inst, {"photo": "keep_cloud"})
        pending = self.book.list_rebuild_conflicts("new")
        self.assertEqual({r["itemId"] for r in pending}, {"photo", "sidecar:photo"})
        for row in pending:
            self.assertCountEqual(row["allowedDecisions"], ["keep_local", "keep_both"])
        self.assertEqual(self.resolve(inst, {"sidecar:photo": "keep_both"})[0], "succeeded")
        copy = self.book.get_synced_item("new", "photo")["relPath"]
        self.assertEqual((self.backup / copy).read_bytes(), body)
        self.assertEqual((self.backup / (copy + ".xmp")).read_bytes(), meta)
        self.assertEqual(self.book.get_rebuild_decision("new", "sidecar:photo")["actualPath"], copy + ".xmp")
        for name in reserved:
            self.assertFalse((self.backup / name).exists())
            self.assertTrue(self.book.is_rebuild_path_retained("new", name))

    def test_drive_keep_both_keeps_allocated_path_and_actual_copy_reservation(self):
        with mock.patch.object(sys, "path", [str(proto.fixture.BACKEND_DIR), *sys.path]):
            from drive import allocate_drive_path_segments, resolve_drive_tree_rel_path
            from paths import drive_disambiguated_segment, drive_smb_name_key
        self.task.update({"taskType": "drive", "driveScope": "all"})
        self.task.pop("dirPreset")
        body = b"cloud bytes"
        (self.backup / "same.txt").write_bytes(b"local conflict")
        copy_digest = digest(("item:" + digest(body)).encode())
        first_copy = drive_disambiguated_segment("same.txt", ".rebuild-" + copy_digest[:12], is_folder=False)
        old_reservation = ("0", "old-deleted", drive_smb_name_key(first_copy), first_copy)
        node = {"id": "item", "name": "same.txt", "parentId": "0", "type": "file",
                "privacyStatus": "NORMAL", "status": "normal", "size": len(body), "sha1": digest(body)}
        assigned, reservations = allocate_drive_path_segments([node], [old_reservation])
        parts, _ = resolve_drive_tree_rel_path(node, {}, assigned)
        self.assertEqual(parts, ("same.txt",))
        instance = self.make_provider(
            [self.row("/".join(parts), body, parentId="0", albumId="0")], {"item": body},
            drive_segments=(old_reservation, *reservations),
        )
        self.assertEqual(self.run_provider(instance)[0], "partial")
        self.resolve(instance, {"item": "keep_both"})
        actual = self.book.get_synced_item("new", "item")["relPath"]
        self.assertNotEqual(actual, first_copy)
        self.assertNotEqual(actual, "same.txt")
        self.assertEqual((self.backup / "same.txt").read_bytes(), b"local conflict")
        self.assertEqual((self.backup / actual).read_bytes(), body)
        reservations_after = self.book.list_drive_path_segments("new")
        self.assertIn(old_reservation, reservations_after)
        self.assertIn(("0", "item", drive_smb_name_key("same.txt"), "same.txt"), reservations_after)
        self.assertIn(("0", "item", "\x00actual:" + drive_smb_name_key(actual), actual), reservations_after)
        self.assertEqual(self.book.get_synced_item("new", "item")["relPath"], actual)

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

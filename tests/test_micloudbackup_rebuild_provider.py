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

from hub.security import DataPoolSandbox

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

    def make_provider(self, rows, bodies, *, complete=True, drive_segments=(), prepare=None):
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

        def source(task, *, drive_segments, evidence, cancel):
            return SimpleNamespace(snapshot=enumerate_manifest(task, drive_segments=drive_segments),
                                   fetch=lambda entry, **kw: fetch(task, entry, **kw),
                                   prepare=(lambda entry, path, **kw: prepare(task, entry, path, **kw)) if prepare else None)
        return provider.TaskRebuildProvider(self.sandbox, get_ledger=get_ledger, source_factory=source)

    def preview(self, instance):
        return instance.preview(self.task, cancel=self.cancel, check_ownership=self.own)

    def apply(self, instance, plan, decisions=None, publish_config=None):
        return instance.apply(self.task, plan, decisions or {}, cancel=self.cancel, check_ownership=self.own,
                              publish_config=publish_config or self.config.append, commit_lock=self.lock)

    def test_metadata_evidence_scope_and_atomic_commit_callback(self):
        source, local_bytes = b"raw jpeg", b"raw jpeg plus metadata"
        (self.backup / "photo.jpg").write_bytes(local_bytes)
        self.book.record_synced_item(
            task_id="old", item_id="item", album_id="album", is_shared=False,
            file_name="photo.jpg", rel_path="photo.jpg", size_bytes=len(local_bytes),
            sha1=digest(source), disk_sha1=digest(local_bytes), date_taken_ms=0,
        )
        scope = ledger.rebuild_scope(self.task)
        self.book.delete_task_records("old", retain_rebuild_scope=scope)
        instance = self.make_provider([self.row("photo.jpg", source)], {"item": source})
        plan = self.preview(instance)
        self.assertEqual(plan.entries[0].status, "identical")
        fail = mock.Mock(side_effect=OSError("synthetic config write failure"))
        with self.assertRaises(OSError):
            self.apply(instance, plan, publish_config=fail)
        fail.assert_called_once_with(())
        self.assertEqual(self.book.count_synced("new"), 0)
        self.assertTrue(self.book.get_rebuild_evidence(scope))
        result = self.apply(instance, self.preview(instance))
        self.assertEqual(self.reads, [])
        self.assertEqual(result.verified[0].disk_sha1, digest(local_bytes))
        self.assertEqual(self.book.get_synced_item("new", "item")["sha1"], digest(source))
        self.assertEqual(self.book.get_rebuild_evidence(scope), [])
        self.assertEqual(self.config, [()])

    def test_provider_rejects_metadata_drift_even_if_bytes_and_path_match(self):
        body = b"payload"
        instance = self.make_provider([self.row("file", body)], {"item": body})
        plan = self.preview(instance)
        current = self.snapshots[-1]
        self.snapshots.append(replace(current, item_metadata={"item": {"albumId": "another album"}}))
        with self.assertRaises(rebuild.RebuildError) as caught:
            self.apply(instance, plan)
        self.assertEqual(caught.exception.code, "REBUILD_CHANGED")
        self.assertEqual(self.reads, [])
        self.assertEqual(self.config, [])
        self.assertFalse((self.backup / "file").exists())

    def test_keep_local_finishes_empty_batch_without_claiming_synced(self):
        (self.backup / "local").write_bytes(b"original")
        instance = self.make_provider([self.row("local", b"cloud")], {"item": b"cloud"})
        result = self.apply(instance, self.preview(instance), {"*": "keep_local"})
        self.assertEqual(result.retained, ("local",))
        self.assertEqual(self.config, [("local",)])
        self.assertEqual(self.reads, [])
        self.assertEqual(self.book.count_synced("new"), 0)

    def test_incomplete_snapshot_never_downloads(self):
        instance = self.make_provider([self.row("file", b"cloud")], {"item": b"cloud"}, complete=False)
        plan = self.preview(instance)
        self.assertFalse(plan.complete)
        with self.assertRaises(rebuild.RebuildError) as caught:
            self.apply(instance, plan)
        self.assertEqual(caught.exception.code, "REBUILD_INCOMPLETE")
        self.assertEqual(self.reads, [])
        self.assertEqual(self.config, [])

    def test_structured_without_real_cloud_digest_is_not_inferred_from_disk(self):
        self.task["taskType"] = "note"
        (self.backup / "archive.json").write_bytes(b"previous json")
        instance = self.make_provider([{"id": "item", "relPath": "archive.json", "albumId": "notes"}], {})
        plan = self.preview(instance)
        self.assertEqual(plan.entries[0].status, "unknown")
        with self.assertRaises(rebuild.RebuildError):
            self.apply(instance, plan, {"*": "keep_cloud"})
        result = self.apply(instance, plan, {"*": "keep_local"})
        self.assertEqual(result.verified, ())
        self.assertEqual(self.reads, [])
        self.assertEqual(self.book.count_synced("new"), 0)

    def test_private_subtree_is_scanned_once_and_has_independent_choices(self):
        private = self.logical + "/私密"
        self.task.update(includePrivateAlbum=True, privateEffectivePath=private)
        (self.backup / "私密").mkdir()
        for file in (self.backup / "same.jpg", self.backup / "私密/same.jpg"):
            file.write_bytes(b"old")
        rows = [self.row("same.jpg", b"new-main"),
                self.row("same.jpg", b"new-private", id="p", albumId="1000", private=True)]
        inst = self.make_provider(rows, {"item": b"new-main", "p": b"new-private"})
        plan = self.preview(inst)
        self.assertEqual([[e.rel_path for e in r.entries] for r in plan.roots], [["same.jpg"], ["same.jpg"]])
        (self.backup / "私密/same.jpg").write_bytes(b"edited after preview")
        choice = {"same.jpg": "keep_cloud", private + "/same.jpg": "keep_local"}
        with self.assertRaises(rebuild.RebuildError) as changed:
            self.apply(inst, plan, choice)
        self.assertEqual(changed.exception.code, "REBUILD_CHANGED")
        self.assertEqual((self.backup / "same.jpg").read_bytes(), b"old")
        self.assertFalse(self.reads)
        self.apply(inst, self.preview(inst), choice)
        self.assertEqual((self.backup / "same.jpg").read_bytes(), b"new-main")
        self.assertEqual((self.backup / "私密/same.jpg").read_bytes(), b"edited after preview")
        self.assertEqual(self.book.count_synced("new"), 1)

    def test_fresh_gallery_cursor_is_atomic_and_unknown_digest_is_revisited(self):
        (self.backup / "file").write_bytes(b"local")
        p = self.make_provider([self.row("file", b"cloud", sha1=None)], {})
        self.snapshots[-1] = replace(self.snapshots[-1], gallery_cursors=(("album", "fresh"), ("empty", "checked")))
        plan = self.preview(p)
        with self.assertRaises(OSError):
            self.apply(p, plan, {"*": "keep_local"}, mock.Mock(side_effect=OSError("disk full")))
        self.assertEqual(self.book.get_cursor("new", "empty"), "0")
        self.assertFalse(self.book.get_rebuild_committed("new"))
        self.apply(p, self.preview(p), {"*": "keep_local"})
        self.assertEqual(self.book.get_cursor("new", "album"), "0")
        self.assertEqual(self.book.get_cursor("new", "empty"), "checked")
        self.assertEqual(self.book.get_rebuild_decision("new", "item")["action"], "keep_local")

    def test_public_manifest_file_cannot_be_parent_of_private_root(self):
        self.task.update(includePrivateAlbum=True, privateEffectivePath=self.logical + "/x/y")
        inst = self.make_provider([self.row("x", b"not a directory")], {})
        plan = self.preview(inst)
        self.assertFalse(plan.complete)
        self.assertTrue(any("overlap" in i.reason for i in plan.roots[0].issues))
        self.assertFalse(self.reads)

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
        result = self.apply(instance, self.preview(instance), {"*": "keep_both"})
        actual = result.verified[0].rel_path
        self.assertNotEqual(actual, first_copy)
        self.assertNotEqual(actual, "same.txt")
        self.assertEqual((self.backup / "same.txt").read_bytes(), b"local conflict")
        self.assertEqual((self.backup / actual).read_bytes(), body)
        reservations_after = self.book.list_drive_path_segments("new")
        self.assertIn(old_reservation, reservations_after)
        self.assertIn(("0", "item", drive_smb_name_key("same.txt"), "same.txt"), reservations_after)
        self.assertIn(("0", "item", "\x00actual:" + drive_smb_name_key(actual), actual), reservations_after)
        self.assertEqual(self.book.get_synced_item("new", "item")["relPath"], actual)


if __name__ == "__main__":
    unittest.main()

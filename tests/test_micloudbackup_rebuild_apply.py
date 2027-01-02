"""Synthetic end-to-end checks for confirmed rebuild application, retries, and concurrency."""

from __future__ import annotations

import errno
import os
import stat
import sys
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

if __package__:
    from .test_micloudbackup_rebuild import _RebuildTestMixin, fixture, rebuild, sha1
else:  # unittest discover -s tests
    from test_micloudbackup_rebuild import _RebuildTestMixin, fixture, rebuild, sha1


class MiCloudBackupRebuildApplyTest(_RebuildTestMixin, unittest.TestCase):
    def test_drive_rebuild_uses_persisted_colliding_folder_path_ownership(self) -> None:
        with mock.patch.object(sys, "path", [str(fixture.BACKEND_DIR), *sys.path]):
            import drive

        def node(nid, parent, name, kind="file"):
            return {"id": nid, "parentId": parent, "name": name, "type": kind,
                    "status": "normal", "privacyStatus": "NORMAL"}

        existing_dir = node("B", "0", "Album:2026", "folder")
        existing_file = node("fb", "B", "record.txt")
        old_nodes = [existing_dir, existing_file]
        old_segments, rows = drive.allocate_drive_path_segments(old_nodes)
        self.book.reserve_drive_path_segments("old", rows)
        old_rel, _ = drive.resolve_drive_tree_rel_path(existing_file, {"B": existing_dir}, old_segments)

        # The old owner B claims the ordinary cleaned name before lower-ID A
        # arrives. The normal allocator, not the rebuild scanner, disambiguates.
        new_dir = node("A", "0", "Album?2026", "folder")
        new_file = node("fa", "A", "record.txt")
        nodes = [new_dir, new_file, *old_nodes]
        segments, rows = drive.allocate_drive_path_segments(nodes, self.book.list_drive_path_segments("old"))
        self.book.reserve_drive_path_segments("old", rows)
        self.assertEqual(segments["B"], old_segments["B"])
        self.assertNotEqual(fixture.paths.drive_smb_name_key(segments["A"]), fixture.paths.drive_smb_name_key(segments["B"]))

        # Reconstruct the complete manifest from durable reservations and an
        # independently ordered fresh cloud snapshot. Preserve physical paths.
        restored, _ = drive.allocate_drive_path_segments(list(reversed(nodes)), self.book.list_drive_path_segments("old"))
        self.assertEqual(restored, segments)
        folders = {"A": new_dir, "B": existing_dir}
        rel_a, _ = drive.resolve_drive_tree_rel_path(new_file, folders, restored)
        rel_b, _ = drive.resolve_drive_tree_rel_path(existing_file, folders, restored)
        self.assertEqual(rel_b, old_rel)
        self.assertIsNotNone(rel_a)
        self.assertIsNotNone(rel_b)
        paths = {"fa": "/".join(rel_a), "fb": "/".join(rel_b)}
        self.assertNotEqual(paths["fa"], paths["fb"])
        data = {"fa": b"first folder record", "fb": b"existing folder record"}
        manifest = [self.cloud(item, paths[item], content) for item, content in data.items()]
        for item, content in data.items():
            self.local(paths[item], content)
        plan = self.plan(manifest)
        self.assertTrue(plan.complete, plan.issues)
        for path in paths.values():
            self.assertEqual(self.by_path(plan)[path], "identical")
        result = self.apply(plan)
        self.assertEqual(self.fetches, [])
        self.assertEqual({item.item_id: item.rel_path for item in result.verified}, paths)
        self.assertEqual(self.files(), {paths[item]: content for item, content in data.items()})
        for item in paths:
            self.assertEqual(self.book.get_synced_item("new", item)["relPath"], paths[item])

    def test_smb_equivalent_names_block_an_ambiguous_plan(self) -> None:
        self.local("Photo.JPG", b"unmanaged")
        plan = self.plan([self.cloud("photo", "photo.jpg", b"cloud")])
        self.assertFalse(plan.complete)
        self.assertTrue(plan.issues)
        before = self.files()
        with self.assertRaises(rebuild.RebuildError):
            self.apply(plan, decisions={"*": "keep_cloud"})
        self.assertEqual(self.files(), before)

        # Cloud-side equivalent sibling assignments must be rejected even if the
        # physical destination is empty. This is a name allocation conflict,
        # not two independent files eligible for automatic restoration.
        other = self.plan([
            self.cloud("a", "Album/photo.jpg", b"one"),
            self.cloud("b", "album/PHOTO.JPG", b"two"),
        ])
        self.assertFalse(other.complete)
        self.assertTrue(other.issues)
        with self.assertRaises(rebuild.RebuildError):
            self.apply(other)
        self.assertEqual(self.files(), before)
        self.assertEqual(self.fetches, [])
        self.assertEqual(self.batches, [])

    def test_incomplete_manifest_or_changed_local_tree_cannot_be_applied(self) -> None:
        target = self.local("present.txt", b"original")
        manifest = [
            self.cloud("present", "present.txt", b"cloud"),
            self.cloud("new", "new.txt", b"new"),
        ]
        incomplete = self.plan(manifest, complete=False)
        self.assertFalse(incomplete.complete)
        before = self.files()
        with self.assertRaises(rebuild.RebuildError):
            self.apply(incomplete, decisions={"*": "keep_cloud"})
        self.assertEqual(self.files(), before)

        plan = self.plan(manifest)
        target.write_bytes(b"modified")  # Ordinary user edit while confirmation is open.
        changed = self.files()
        with self.assertRaises(rebuild.RebuildError):
            self.apply(plan, decisions={"*": "keep_cloud"})
        self.assertEqual(target.read_bytes(), changed["present.txt"])
        self.assertNotIn("present", self.fetches)
        self.assertIsNone(self.book.get_synced_item("new", "present"))


    def test_changed_cloud_response_is_not_published_or_verified(self) -> None:
        self.local("present.txt", b"local original")
        entry = self.cloud("present", "present.txt", b"cloud")
        plan = self.plan([entry])
        before = self.files()
        self.payloads["present"] = b"other"  # Same size, different SHA-1.
        with self.assertRaises(rebuild.RebuildError):
            self.apply(plan, decisions={"*": "keep_cloud"})
        self.assertEqual(self.files(), before)
        self.assertEqual(self.fetches, ["present"])
        self.assertEqual(self.batches, [])
        self.assertEqual(self.book.count_synced("new"), 0)

    def test_keep_both_retry_reuses_copy_and_keeps_partial_verified_rows(self):
        original = {"a.txt": b"local a", "b.txt": b"local b"}
        for path, content in original.items():
            self.local(path, content)
        manifest = [self.cloud("a", "a.txt", b"cloud a"), self.cloud("b", "b.txt", b"cloud b")]
        self.payloads["b"] = b"wrong b"
        with self.assertRaises(rebuild.RebuildError):
            self.apply(self.plan(manifest), decisions={"*": "keep_both"})
        self.assertEqual(self.book.count_synced("new"), 1)
        row = self.book.get_synced_item("new", "a")
        self.assertEqual((self.backup / row["relPath"]).read_bytes(), b"cloud a")
        self.assertCountEqual(self.files().values(), [*original.values(), b"cloud a"])
        self.payloads["b"] = b"cloud b"
        result = self.apply(self.plan(manifest), decisions={"*": "keep_both"})
        self.assertCountEqual(self.files().values(), [*original.values(), b"cloud a", b"cloud b"])
        self.assertEqual(self.book.count_synced("new"), 2)
        self.assertEqual(next(v.rel_path for v in result.verified if v.item_id == "a"), row["relPath"])

    def test_transformed_keep_both_retry_rechecks_existing_copy_without_suffix_growth(self):
        self.local("photo.jpg", b"local original")
        entry = self.cloud("photo", "photo.jpg", b"cloud source")
        def prepare(_, staged):
            with staged.open("ab") as file:
                file.write(b" metadata")
        def apply(record):
            plan = self.plan([entry])
            return rebuild.apply_validated_root(
                self.sandbox, plan,                 decisions={"*": "keep_both"}, fetch=self.fetch,
                check_ownership=self.check_owner, record_verified=record, prepare_download=prepare,
            )
        for _ in range(2):
            with self.assertRaises(OSError):
                apply(mock.Mock(side_effect=OSError("synthetic ledger failure")))
            self.assertCountEqual(self.files().values(), [b"local original", b"cloud source metadata"])
            self.assertEqual(self.book.count_synced("new"), 0)
        result = apply(self.remember)
        self.assertEqual(result.verified[0].disk_sha1, sha1(b"cloud source metadata"))
        self.assertEqual(self.book.count_synced("new"), 1)
        # A different file with that stable name cannot be trusted or overwritten.
        (self.backup / result.verified[0].rel_path).write_bytes(b"unrecognized transformed copy")
        before = self.files()
        with self.assertRaisesRegex(rebuild.RebuildError, "resolve manually"):
            apply(self.remember)
        self.assertEqual(self.files(), before)

    def test_failed_disk_publication_does_not_destroy_or_verify_original(self) -> None:
        target = self.local("present.txt", b"local original")
        entry = self.cloud("present", "present.txt", b"cloud")
        earlier = self.cloud("early", "early.txt", b"earlier successful write")
        plan = self.plan([entry, earlier])
        real_replace = os.replace
        failed = []

        def fail_final_replace(src, dst, *args, **kwargs):
            if Path(dst).name == target.name:
                failed.append(Path(dst).name)
                raise OSError(errno.EIO, "fixture publication error")
            return real_replace(src, dst, *args, **kwargs)

        # Fail the actual file-system publication primitive, not the planner
        # or the implementation's internal record/verification helpers.
        with mock.patch("os.replace", side_effect=fail_final_replace) as replace:
            with self.assertRaises((rebuild.RebuildError, OSError)):
                self.apply(plan, decisions={"*": "keep_cloud"})
        self.assertTrue(replace.called)
        self.assertEqual(failed, [target.name])
        self.assertEqual(target.read_bytes(), b"local original")
        self.assertEqual(self.fetches, ["early", "present"])
        self.assertEqual((self.backup / "early.txt").read_bytes(), b"earlier successful write")
        self.assertEqual(self.book.count_synced("new"), 1)
        self.assertIsNotNone(self.book.get_synced_item("new", "early"))
        self.assertIsNone(self.book.get_synced_item("new", "present"))

    def test_unreadable_or_nonregular_entries_make_scan_incomplete(self) -> None:
        target = self.local("unreadable.txt", b"fixture")
        manifest = [self.cloud("new", "unreadable.txt", b"fixture")]
        real_open = os.open

        def fail_regular_read(path, flags, *args, **kwargs):
            if not isinstance(path, int) and Path(path).name == target.name:
                raise OSError(errno.EIO, "fixture local read error")
            return real_open(path, flags, *args, **kwargs)

        with mock.patch("os.open", side_effect=fail_regular_read):
            plan = self.plan(manifest)
        self.assertFalse(plan.complete)
        self.assertTrue(plan.issues)
        with self.assertRaises(rebuild.RebuildError):
            self.apply(plan)
        self.assertEqual(target.read_bytes(), b"fixture")
        self.assertFalse((self.backup / "new.txt").exists())
        self.assertEqual(self.batches, [])

        if hasattr(os, "mkfifo"):
            os.mkfifo(self.backup / "special")
        else:
            (self.backup / "special").symlink_to(target.name)
        plan = self.plan(manifest)
        self.assertFalse(plan.complete)
        self.assertTrue(plan.issues)
        with self.assertRaises(rebuild.RebuildError):
            self.apply(plan)
        self.assertEqual(self.fetches, [])
        self.assertEqual(self.batches, [])

    def test_flat_album_rebuild_bounds_directory_scans_and_name_normalization(self) -> None:
        count = 50
        for mode in ("identical", "cloud_only"):
            with self.subTest(mode=mode):
                self.backup = self.data / f"flat-{mode}"
                self.backup.mkdir()
                self.logical = f"/nas/pool0/u100/data/flat-{mode}"
                self.fetches.clear()
                manifest = []
                for idx in range(count):
                    rel = f"旅行相册/照片_{idx:04d}.jpg"
                    data = f"{mode}-photo-{idx}".encode()
                    manifest.append(self.cloud(f"{mode}-{idx}", rel, data))
                    if mode == "identical":
                        self.local(rel, data)
                plan = self.plan(manifest)
                self.assertTrue(plan.complete, plan.issues)

                scanned_dirs: list[Path] = []
                real_scandir = os.scandir

                def tracking_scandir(path="."):
                    scanned_dirs.append(Path(path))
                    return real_scandir(path)

                with mock.patch("os.scandir", side_effect=tracking_scandir) as scandir, \
                     mock.patch.object(rebuild, "drive_smb_name_key", wraps=rebuild.drive_smb_name_key) as smb_key:
                    result = self.apply(plan)

                self.assertEqual(len(result.verified), count)
                self.assertLess(smb_key.call_count, count * 2)
                if mode == "identical":
                    # Read-only reuse: 3 dirs scanned once in loop + 3 forced fresh scans in final recheck.
                    self.assertEqual(scandir.call_count, 6)
                    self.assertEqual(self.fetches, [])
                else:
                    # Write path: read-only ancestors stay cached (constant scans), while the mutated
                    # album directory rescans after writes instead of stamping an incomplete cache.
                    self.assertEqual(len(self.fetches), count)
                    self.assertEqual(scanned_dirs.count(self.data), 2)
                    self.assertLessEqual(scanned_dirs.count(self.backup), 3)
                    self.assertGreaterEqual(scanned_dirs.count(self.backup / "旅行相册"), count)

    def test_mid_run_external_smb_alias_raises_rebuild_changed(self) -> None:
        # 1. Alias injected mid-loop during identical run is caught before verifying next file.
        self.local("album/a.jpg", b"a")
        self.local("album/b.jpg", b"b")
        plan = self.plan([self.cloud("a", "album/a.jpg", b"a"), self.cloud("b", "album/b.jpg", b"b")])
        self.assertTrue(plan.complete, plan.issues)

        def inject_on_first(items) -> None:
            self.remember(items)
            if items and items[0].item_id == "a":
                (self.backup / "album" / "B.JPG").write_bytes(b"external")

        with self.assertRaises(rebuild.RebuildError) as ctx:
            rebuild.apply_validated_root(
                self.sandbox, plan, decisions={}, fetch=self.fetch,
                check_ownership=self.check_owner, record_verified=inject_on_first,
            )
        self.assertEqual(ctx.exception.code, "REBUILD_CHANGED")

        # 2. Alias injected after the last item is caught by deduplicated post-loop recheck.
        self.backup = self.data / "post-loop"
        self.backup.mkdir()
        self.logical = "/nas/pool0/u100/data/post-loop"
        self.local("album/a.jpg", b"a")
        self.local("album/b.jpg", b"b")
        plan = self.plan([self.cloud("a2", "album/a.jpg", b"a"), self.cloud("b2", "album/b.jpg", b"b")])
        self.assertTrue(plan.complete, plan.issues)

        def inject_on_last(items) -> None:
            self.remember(items)
            if items and items[0].item_id == "b2":
                (self.backup / "album" / "A.JPG").write_bytes(b"external")

        with self.assertRaises(rebuild.RebuildError) as ctx:
            rebuild.apply_validated_root(
                self.sandbox, plan, decisions={}, fetch=self.fetch,
                check_ownership=self.check_owner, record_verified=inject_on_last,
            )
        self.assertEqual(ctx.exception.code, "REBUILD_CHANGED")

        # 3. Alias injected during cloud_only fetch is caught before staging/publish.
        self.backup = self.data / "cloud-alias"
        self.backup.mkdir()
        self.logical = "/nas/pool0/u100/data/cloud-alias"
        plan = self.plan([self.cloud("c1", "album/a.jpg", b"a"), self.cloud("c2", "album/b.jpg", b"b")])
        self.assertTrue(plan.complete, plan.issues)

        def fetch_with_external_alias(entry) -> bytes:
            if entry.item_id == "c2":
                (self.backup / "album" / "B.JPG").write_bytes(b"external")
            return self.fetch(entry)

        with self.assertRaises(rebuild.RebuildError) as ctx:
            rebuild.apply_validated_root(
                self.sandbox, plan, decisions={}, fetch=fetch_with_external_alias,
                check_ownership=self.check_owner, record_verified=self.remember,
            )
        self.assertEqual(ctx.exception.code, "REBUILD_CHANGED")

    def test_dir_index_does_not_mask_concurrent_external_write_during_publish(self) -> None:
        # Direct unit check: after populating the cache, a local write plus a concurrent
        # external file (notes.txt) followed by invalidate() must return both entries.
        scratch = self.data / "concurrent-scratch"
        scratch.mkdir()
        index = rebuild._DirSmbIndex()
        self.assertEqual(index.ensure_fresh(scratch), {})
        (scratch / "photo.jpg").write_bytes(b"photo")
        (scratch / "notes.txt").write_bytes(b"notes")
        index.invalidate(scratch)
        refreshed = index.ensure_fresh(scratch)
        all_names = {name for names in refreshed.values() for name in names}
        self.assertEqual(all_names, {"photo.jpg", "notes.txt"})

        # End-to-end check: an external alias created during _publish_verified_file
        # (between pre-publish validation and post-publish stat) is not masked.
        self.backup = self.data / "concurrent-publish"
        self.backup.mkdir()
        self.logical = "/nas/pool0/u100/data/concurrent-publish"
        plan = self.plan([self.cloud("a", "album/a.jpg", b"a"), self.cloud("b", "album/b.jpg", b"b")])
        self.assertTrue(plan.complete, plan.issues)

        real_publish = rebuild._publish_verified_file
        injected = False

        def publish_with_concurrent_alias(staged: Path, target: Path, *args, **kwargs):
            nonlocal injected
            real_publish(staged, target, *args, **kwargs)
            if target.name == "a.jpg" and not injected:
                injected = True
                (target.parent / "B.JPG").write_bytes(b"external")

        with mock.patch.object(rebuild, "_publish_verified_file", side_effect=publish_with_concurrent_alias), \
             self.assertRaises(rebuild.RebuildError) as ctx:
            self.apply(plan)
        self.assertTrue(injected)
        self.assertEqual(ctx.exception.code, "REBUILD_CHANGED")

    def test_final_recheck_forces_fresh_scan_per_parent_directory(self) -> None:
        self.backup = self.data / "forced-recheck"
        self.backup.mkdir()
        self.logical = "/nas/pool0/u100/data/forced-recheck"
        album_dir = self.backup / "album"
        self.local("album/a.jpg", b"a")
        self.local("album/b.jpg", b"b")
        plan = self.plan([self.cloud("a", "album/a.jpg", b"a"), self.cloud("b", "album/b.jpg", b"b")])
        self.assertTrue(plan.complete, plan.issues)

        # Even if directory lstat stamp is unchanged (e.g. coarse mtime granularity),
        # final recheck must still force a fresh os.scandir and catch the alias.
        real_stamp = rebuild._stamp
        frozen_album_stamp = real_stamp(album_dir.lstat())
        injected = False

        def inject_on_last(items) -> None:
            nonlocal injected
            self.remember(items)
            if items and items[0].item_id == "b" and not injected:
                injected = True
                (album_dir / "A.JPG").write_bytes(b"external")

        def stamp_with_frozen_album(st):
            s = real_stamp(st)
            if s[:2] == frozen_album_stamp[:2]:
                return frozen_album_stamp
            return s

        with mock.patch.object(rebuild, "_stamp", side_effect=stamp_with_frozen_album), \
             self.assertRaises(rebuild.RebuildError) as ctx:
            rebuild.apply_validated_root(
                self.sandbox, plan, decisions={}, fetch=self.fetch,
                check_ownership=self.check_owner, record_verified=inject_on_last,
            )
        self.assertTrue(injected)
        self.assertEqual(ctx.exception.code, "REBUILD_CHANGED")


if __name__ == "__main__":
    unittest.main()

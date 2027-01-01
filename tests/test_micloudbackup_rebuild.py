"""Synthetic end-to-end checks for the explicitly confirmed in-place rebuild prototype.

The real data-pool sandbox and SQLite ledger are used with a local, in-memory
cloud content source; no client, scheduler, NAS, or network is involved.
"""
from __future__ import annotations

import errno
import hashlib
import importlib.util
import os
import stat
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from hub.security import DataPoolSandbox, SecurityBoundaryError

if __package__:
    from . import test_micloudbackup_backend as fixture
else:  # unittest discover -s tests
    import test_micloudbackup_backend as fixture

# The plugin's production modules use a flat import layout. Give the prototype
# its own module key, consistent with the existing backend fixture loader.
_spec = importlib.util.spec_from_file_location("mcb_rebuild", fixture.BACKEND_DIR / "rebuild.py")
assert _spec and _spec.loader
rebuild = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = rebuild
with mock.patch.object(sys, "path", [str(fixture.BACKEND_DIR), *sys.path]):
    _spec.loader.exec_module(rebuild)


def sha1(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


class MiCloudBackupRebuildTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        work = Path(tmp.name)
        pool = work / "pool0"
        self.data = pool / "u100" / "data"
        self.backup = self.data / "backup"
        self.backup.mkdir(parents=True)
        self.logical = "/nas/pool0/u100/data/backup"
        self.sandbox = DataPoolSandbox(pool, "u100", require_ready=True, require_mount=False)
        self.book = fixture.ledger.AccountLedger(work / "state" / "ledger.sqlite3")
        self.addCleanup(self.book.close)
        self.payloads: dict[str, bytes] = {}
        self.fetches: list[str] = []
        self.batches: list[tuple] = []
        self.ownership_checks: list[str] = []

    def local(self, path: str, data: bytes) -> Path:
        target = self.backup / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return target

    def cloud(self, item: str, path: str, data: bytes):
        self.payloads[item] = data
        return rebuild.CloudEntry(item, path, size=len(data), sha1=sha1(data))

    def previous(self, item: str, path: str, cloud_bytes: bytes, disk_bytes: bytes):
        # Adapt a real existing ledger row, not a set of unversioned old hashes.
        self.book.record_synced_item(
            task_id="old", item_id=item, album_id="album", is_shared=False,
            file_name=Path(path).name, rel_path=path, size_bytes=len(disk_bytes),
            sha1=sha1(cloud_bytes), disk_sha1=sha1(disk_bytes), date_taken_ms=0,
        )
        row = self.book.get_synced_item("old", item)
        assert row is not None
        return rebuild.LedgerEvidence(row["itemId"], row["sha1"], row["diskSha1"], row["sizeBytes"], row["relPath"])

    def check_owner(self, root: str) -> None:
        self.assertEqual(root, self.logical)
        self.ownership_checks.append(root)

    def fetch(self, entry) -> bytes:
        self.fetches.append(entry.item_id)
        return self.payloads[entry.item_id]

    def remember(self, items) -> None:
        self.batches.append(tuple(items))
        for item in items:
            self.book.record_synced_item(
                task_id="new", item_id=item.item_id, album_id="album", is_shared=False,
                file_name=Path(item.rel_path).name, rel_path=item.rel_path,
                size_bytes=item.size, sha1=item.cloud_sha1, disk_sha1=item.disk_sha1,
                date_taken_ms=0,
            )

    def plan(self, entries, *, evidence=(), complete=True):
        return rebuild.plan_rebuild(
            self.sandbox, self.logical, entries, manifest_complete=complete,
            check_ownership=self.check_owner, evidence=evidence,
        )

    def apply(self, plan, *, decisions=None):
        return rebuild.apply_validated_root(
            self.sandbox, plan, decisions=decisions or {}, fetch=self.fetch,
            check_ownership=self.check_owner, record_verified=self.remember,
        )

    @staticmethod
    def by_path(plan):
        return {entry.rel_path: entry.status for entry in plan.entries}

    def files(self) -> dict[str, bytes]:
        # Used only for ordinary fixture trees, never for special objects.
        return {p.relative_to(self.backup).as_posix(): p.read_bytes()
                for p in self.backup.rglob("*") if p.is_file() and not p.is_symlink()}

    def test_identical_tree_is_readonly_until_background_execution_and_never_downloaded(self) -> None:
        local = self.local("album/photo.jpg", b"fixture photo")
        empty = self.local("album/empty.txt", b"")
        before = self.files()
        stamps = {p: (p.stat().st_ino, p.stat().st_mtime_ns) for p in (self.backup, local.parent, local, empty)}
        plan = self.plan([
            self.cloud("photo", "album/photo.jpg", b"fixture photo"),
            self.cloud("empty", "album/empty.txt", b""),
        ])
        self.assertTrue(plan.complete, plan.issues)
        self.assertEqual(self.by_path(plan)["album/photo.jpg"], "identical")
        self.assertEqual(self.by_path(plan)["album/empty.txt"], "identical")
        self.assertEqual(self.files(), before)
        self.assertEqual(self.book.count_synced("new"), 0)
        self.assertEqual(self.files(), before)
        self.assertEqual(self.fetches, [])
        self.assertEqual(self.batches, [])

        with mock.patch("os.open", wraps=os.open) as opened:
            result = self.apply(plan)
        reads = [call.args[0] for call in opened.call_args_list]
        for path in (local, empty):
            self.assertEqual(reads.count(str(path)), 0)  # One read during planning, none during publish.
        self.assertEqual({item.item_id for item in result.verified}, {"photo", "empty"})
        self.assertEqual(self.fetches, [])
        self.assertEqual(self.files(), before)
        self.assertEqual({p: (p.stat().st_ino, p.stat().st_mtime_ns) for p in stamps}, stamps)
        self.assertEqual(self.book.count_synced("new"), 2)
        self.assertEqual(self.book.get_synced_item("new", "photo")["diskSha1"], sha1(b"fixture photo"))
        self.assertGreaterEqual(len(self.ownership_checks), 2)

    def test_background_scan_reads_only_plausible_matching_files(self):
        match = self.local("match", b"same")
        mismatch = self.local("mismatch", b"different length")
        local_only = self.local("local-only", b"do not read")
        unknown = self.local("unknown", b"no digest")
        manifest = [self.cloud("a", "match", b"same"), self.cloud("b", "mismatch", b"x"),
                    rebuild.CloudEntry("c", "unknown", size=9)]
        with mock.patch.object(rebuild, "_inspect", wraps=rebuild._inspect) as inspect:
            plan = self.plan(manifest)
            self.apply(plan, decisions={"*": "keep_local"})
        self.assertEqual([call.args[0] for call in inspect.call_args_list], [match])
        for path, content in ((mismatch,b"different length"), (local_only,b"do not read"), (unknown,b"no digest")):
            self.assertEqual(path.read_bytes(), content)
        self.assertEqual(self.fetches, [])
        self.assertEqual(self.book.count_synced("new"), 1)

    def test_only_known_local_download_artifacts_are_skipped_without_cleanup(self) -> None:
        self.local("album/a", b"same")
        self.local("album/.xmhub-micloud-tmp/left.part", b"unfinished")
        self.local("album/.xmhub-micloud-pending.tmp", b"temporary")
        hist_name = ".xmhub-hist-pending.drive.tmp"
        self.local("_history/" + hist_name, b"unfinished archive")
        self.local("_history/album/" + hist_name, b"nested archive temp")
        before = self.files()
        manifest = [self.cloud("a", "album/a", b"same")]
        plan = self.plan(manifest)
        self.assertTrue(plan.complete, plan.issues)
        self.assertEqual(self.by_path(plan), {"album": "identical", "album/a": "identical",
                                              "_history": "local_only", "_history/album": "local_only"})
        result = self.apply(plan)
        self.assertEqual([v.rel_path for v in result.verified], ["album/a"])
        self.assertCountEqual(result.retained, ["_history", "_history/album"])
        self.assertEqual(self.files(), before)
        self.assertEqual(self.fetches, [])
        for bad in ("album/.xmhub-micloud-tmp/file", "album/.xmhub-micloud-pending.tmp",
                    "album/" + hist_name, "_history/" + hist_name):
            self.assertFalse(self.plan([self.cloud("bad", bad, b"x")]).complete)
        for name, make in (("album/.xmhub-foreign", lambda p: p.touch()),
                           ("album/.xmhub-micloud-link.tmp", lambda p: p.symlink_to("a")),
                           ("album/.xmhub-micloud-wrong.tmp", lambda p: p.mkdir()),
                           ("album/" + hist_name, lambda p: p.touch()),
                           ("_history/.xmhub-hist-dir.drive.tmp", lambda p: p.mkdir()),
                           ("_history/.xmhub-hist-link.drive.tmp", lambda p: p.symlink_to(hist_name))):
            path = self.backup / name
            make(path)
            with self.subTest(name=name):
                self.assertFalse(self.plan(manifest).complete)
            (path.rmdir if path.is_dir() else path.unlink)()

    def test_only_nested_directories_require_the_root_device(self) -> None:
        self.local("a", b"same")
        self.local("dir/b", b"child")
        manifest = [self.cloud("a", "a", b"same"), self.cloud("b", "dir/b", b"child")]
        real_stamp = rebuild._stamp
        nested_inode = (self.backup / "dir").stat().st_ino
        for nested in (False, True):
            def stamp(st):
                identity = real_stamp(st)
                if stat.S_ISREG(st.st_mode) or (nested and st.st_ino == nested_inode):
                    return (st.st_dev + 1, *identity[1:])
                return identity
            with self.subTest(nested=nested), mock.patch.object(rebuild, "_stamp", side_effect=stamp):
                plan = self.plan(manifest)
                self.assertEqual(plan.complete, not nested, plan.issues)
                self.assertEqual(self.by_path(plan)["a"], "identical")
                if nested:
                    self.assertEqual(self.by_path(plan)["dir/b"], "unknown")
                    with self.assertRaises(rebuild.RebuildError):
                        self.apply(plan)
                else:
                    self.assertEqual(len(self.apply(plan).verified), 2)
        self.assertEqual(self.fetches, [])

    def test_blocked_history_fails_before_fetch_or_disk_writes(self) -> None:
        self.local("nested/z", b"old")
        manifest = [self.cloud("early", "0-first", b"first"), self.cloud("conflict", "nested/z", b"new")]
        for name, is_dir in (("_history", False), ("_History", True),
                             ("_history/nested", False), ("_history/Nested", True)):
            path = self.backup / name
            path.parent.mkdir(exist_ok=True)
            (path.mkdir if is_dir else path.touch)()
            with self.subTest(name=name):
                before = self.files()
                plan = self.plan(manifest)
                self.assertTrue(plan.complete, plan.issues)
                with self.assertRaisesRegex(rebuild.RebuildError, "_history"):
                    self.apply(plan, decisions={"*": "keep_cloud"})
                self.assertEqual(self.files(), before)
                self.assertEqual(self.fetches, [])
                self.assertEqual(self.batches, [])
            (path.rmdir if is_dir else path.unlink)()

    def test_history_copy_name_cannot_occupy_another_required_archive_directory(self) -> None:
        local = b"first original"
        folder = "a.rebuild-" + sha1(local)[:12]
        self.local("a", local)
        self.local(folder + "/n", b"second original")
        manifest = [self.cloud("a", "a", b"new a"), self.cloud("n", folder + "/n", b"new n")]
        result = self.apply(self.plan(manifest), decisions={"*": "keep_cloud"})
        self.assertTrue((self.backup / "_history" / folder).is_dir())
        self.assertCountEqual(((self.backup / p).read_bytes() for p in result.retained),
                              [local, b"second original"])
        self.assertEqual(len(result.verified), 2)

    def test_metadata_reuse_is_bound_to_both_item_identity_and_current_cloud_version(self) -> None:
        edited = b"fixture photo with locally inserted metadata"
        version1, version2 = b"cloud old", b"cloud new"
        for path in ("current.jpg", "old.jpg", "other.jpg"):
            self.local(path, edited)
        evidence = [
            self.previous("current", "current.jpg", version2, edited),
            self.previous("old", "old.jpg", version1, edited),
            self.previous("unrelated", "other.jpg", version2, edited),
        ]
        plan = self.plan([
            self.cloud("current", "current.jpg", version2),
            self.cloud("old", "old.jpg", version2),
            self.cloud("other", "other.jpg", version2),
        ], evidence=evidence)
        self.assertTrue(plan.complete, plan.issues)
        self.assertEqual(self.by_path(plan), {
            "current.jpg": "identical", "old.jpg": "different", "other.jpg": "different",
        })
        result = self.apply(plan, decisions={"*": "keep_local"})
        self.assertEqual({item.item_id for item in result.verified}, {"current"})
        row = self.book.get_synced_item("new", "current")
        self.assertEqual((row["sha1"], row["diskSha1"], row["sizeBytes"]), (sha1(version2), sha1(edited), len(edited)))
        self.assertIsNone(self.book.get_synced_item("new", "old"))
        self.assertIsNone(self.book.get_synced_item("new", "other"))
        self.assertEqual(self.fetches, [])
        self.assertEqual(self.files(), {p: edited for p in ("current.jpg", "old.jpg", "other.jpg")})

    def test_three_batch_conflict_choices_and_one_sided_files(self) -> None:
        # Each decision covers two different files in one operation. The cloud-only
        # file is downloaded in all three cases; the local-only file never disappears.
        for decision in ("keep_cloud", "keep_local", "keep_both"):
            with self.subTest(decision=decision):
                self.backup = self.data / decision
                self.backup.mkdir()
                self.logical = f"/nas/pool0/u100/data/{decision}"
                self.fetches.clear()
                before_count = self.book.count_synced("new")
                original = {"a.txt": b"local a", "b.txt": b"local b", "local.txt": b"unmanaged"}
                for path, content in original.items():
                    self.local(path, content)
                entries = [
                    self.cloud(decision + "-a", "a.txt", b"cloud a"),
                    self.cloud(decision + "-b", "b.txt", b"cloud b"),
                    self.cloud(decision + "-new", "new.txt", b"cloud only"),
                ]
                plan = self.plan(entries)
                self.assertTrue(plan.complete, plan.issues)
                self.assertEqual(self.by_path(plan), {
                    "a.txt": "different", "b.txt": "different", "local.txt": "local_only", "new.txt": "cloud_only",
                })
                self.assertEqual(self.files(), original)
                with self.assertRaises(rebuild.RebuildError):
                    self.apply(plan)  # No implicit conflict decision.
                self.assertEqual(self.files(), original)
                self.assertEqual(self.fetches, [])
                self.assertEqual(self.book.count_synced("new"), before_count)

                result = self.apply(plan, decisions={"*": decision})
                verified = {item.item_id: item for item in result.verified}
                self.assertEqual((self.backup / "local.txt").read_bytes(), original["local.txt"])
                self.assertEqual((self.backup / "new.txt").read_bytes(), b"cloud only")
                self.assertIn(decision + "-new", verified)
                self.assertIn(decision + "-new", self.fetches)
                if decision == "keep_local":
                    self.assertEqual(self.files(), {**original, "new.txt": b"cloud only"})
                    self.assertEqual(set(verified), {decision + "-new"})
                    self.assertEqual(self.fetches, [decision + "-new"])
                    self.assertEqual(self.book.count_synced("new"), before_count + 1)
                elif decision == "keep_cloud":
                    restored = self.files()
                    canonical = {path: data for path, data in restored.items() if not path.startswith("_history/")}
                    archived = [data for path, data in restored.items() if path.startswith("_history/")]
                    self.assertEqual(canonical, {
                        "a.txt": b"cloud a", "b.txt": b"cloud b",
                        "new.txt": b"cloud only", "local.txt": b"unmanaged",
                    })
                    # Keeping the cloud version replaces the canonical file but
                    # must first preserve the original version in recovery history.
                    self.assertCountEqual(archived, [b"local a", b"local b"])
                    self.assertEqual(set(verified), {decision + "-a", decision + "-b", decision + "-new"})
                    self.assertEqual(self.book.count_synced("new"), before_count + 3)
                else:
                    self.assertCountEqual(self.files().values(), [*original.values(), b"cloud a", b"cloud b", b"cloud only"])
                    self.assertEqual(set(verified), {decision + "-a", decision + "-b", decision + "-new"})
                    self.assertEqual(self.book.count_synced("new"), before_count + 3)
                for item_id, item in verified.items():
                    disk_bytes = (self.backup / item.rel_path).read_bytes()
                    self.assertEqual(disk_bytes, self.payloads[item_id])
                    row = self.book.get_synced_item("new", item_id)
                    self.assertEqual((row["relPath"], row["sha1"], row["diskSha1"]), (item.rel_path, sha1(disk_bytes), sha1(disk_bytes)))

    def test_empty_cloud_directory_and_local_only_subtree(self) -> None:
        (self.backup / "retained" / "empty-local").mkdir(parents=True)
        self.local("retained/note.txt", b"local-only note")
        plan = self.plan([
            rebuild.CloudEntry("empty", "cloud/empty", kind="directory"),
            self.cloud("file", "cloud/child.txt", b"nested cloud file"),
        ])
        self.assertTrue(plan.complete, plan.issues)
        self.assertEqual(self.by_path(plan)["cloud/empty"], "cloud_only")
        self.assertEqual(self.by_path(plan)["retained"], "local_only")
        self.assertFalse((self.backup / "cloud").exists())
        result = self.apply(plan)
        self.assertTrue((self.backup / "cloud/empty").is_dir())
        self.assertEqual(list((self.backup / "cloud/empty").iterdir()), [])
        self.assertTrue((self.backup / "retained/empty-local").is_dir())
        self.assertEqual(self.files(), {"cloud/child.txt": b"nested cloud file", "retained/note.txt": b"local-only note"})
        self.assertEqual({item.item_id for item in result.verified}, {"file"})
        self.assertEqual(self.fetches, ["file"])

    def test_ownership_is_rechecked_before_confirmation_can_write(self) -> None:
        plan = self.plan([self.cloud("new", "new.txt", b"cloud")])
        owner = mock.Mock(side_effect=rebuild.RebuildError("fixture ownership revoked"))
        with self.assertRaises(rebuild.RebuildError):
            rebuild.apply_validated_root(
                self.sandbox, plan, decisions={},
                                fetch=self.fetch, check_ownership=owner, record_verified=self.remember,
            )
        owner.assert_called()
        self.assertEqual(self.files(), {})
        self.assertEqual(self.fetches, [])
        self.assertEqual(self.batches, [])

    def test_old_metadata_evidence_must_match_the_actual_disk_path(self) -> None:
        data = b"jpeg with local metadata"
        self.local("new.jpg", data)
        prior = self.previous("photo", "different.jpg", b"cloud source", data)
        plan = self.plan([self.cloud("photo", "new.jpg", b"cloud source")], evidence=[prior])
        self.assertEqual(self.by_path(plan), {"new.jpg": "different"})

    def test_large_cloud_and_history_use_bounded_streams(self) -> None:
        count = 17 * rebuild.STREAM_CHUNK_BYTES + 13
        chunk = b"x" * rebuild.STREAM_CHUNK_BYTES
        digest = hashlib.sha1()
        target = self.backup / "large.bin"
        old_hash = hashlib.sha1()
        with target.open("wb") as out:
            for size in [rebuild.STREAM_CHUNK_BYTES] * 17 + [13]:
                digest.update(chunk[:size])
                old = b"y" * size
                old_hash.update(old)
                out.write(old)
        entry = rebuild.CloudEntry("file", "large.bin", size=count, sha1=digest.hexdigest())
        closed = []
        requests = []

        class GeneratedReader:
            remaining = count
            def read(self, size):
                self_test.assertGreater(size, 0)
                self_test.assertLessEqual(size, rebuild.STREAM_CHUNK_BYTES)
                requests.append(size)
                actual = min(size, self.remaining)
                self.remaining -= actual
                return chunk[:actual]

        @contextmanager
        def fetch(_entry):
            try:
                yield GeneratedReader()
            finally:
                closed.append(True)

        self_test = self
        plan = self.plan([entry])
        result = rebuild.apply_validated_root(
            self.sandbox, plan,             decisions={"*": "keep_cloud"}, fetch=fetch,
            check_ownership=self.check_owner, record_verified=self.remember,
        )
        self.assertEqual(closed, [True])
        self.assertGreater(len(requests), 17)
        self.assertEqual(result.verified[0].size, count)
        self.assertEqual(result.verified[0].disk_sha1, digest.hexdigest())
        # Verify saved history without loading the file into memory.
        with (self.backup / result.retained[0]).open("rb") as old:
            actual = hashlib.sha1()
            for part in iter(lambda: old.read(rebuild.STREAM_CHUNK_BYTES), b""):
                actual.update(part)
        self.assertEqual(actual.hexdigest(), old_hash.hexdigest())

    def test_stream_cancel_and_bad_size_never_replace_original_or_publish_rows(self) -> None:
        target = self.local("movie", b"original")
        entry = self.cloud("movie", "movie", b"known cloud")
        for payload, cancelled in ((b"too short", False), (b"known cloud extra", False), (b"known cloud", True)):
            with self.subTest(payload=payload, cancelled=cancelled):
                stopped = threading.Event()

                class Reader:
                    def read(self, n):
                        if cancelled:
                            stopped.set()
                        return payload[:n]

                @contextmanager
                def source(_):
                    yield Reader()

                plan = self.plan([entry])
                with self.assertRaises(rebuild.RebuildError):
                    rebuild.apply_validated_root(
                        self.sandbox, plan,                         decisions={"*": "keep_cloud"}, fetch=source,
                        check_ownership=self.check_owner, record_verified=self.remember, cancel_event=stopped,
                    )
                self.assertEqual(target.read_bytes(), b"original")
                self.assertEqual(self.batches, [])
                self.assertFalse((self.backup / "_history").exists())

    def test_converted_download_records_cloud_and_actual_disk_digest_separately(self) -> None:
        entry = self.cloud("photo", "a.jpg", b"source jpeg")
        plan = self.plan([entry])
        def add_metadata(cloud, staged):
            self.assertEqual(cloud, entry)
            self.assertEqual(staged.read_bytes(), b"source jpeg")
            with staged.open("ab") as out:
                out.write(b" metadata")
        result = rebuild.apply_validated_root(
            self.sandbox, plan,             decisions={}, fetch=self.fetch,
            check_ownership=self.check_owner, record_verified=self.remember,
            prepare_download=add_metadata,
        )
        row = self.book.get_synced_item("new", "photo")
        self.assertEqual(row["sha1"], sha1(b"source jpeg"))
        self.assertEqual(row["diskSha1"], sha1(b"source jpeg metadata"))
        self.assertEqual(result.verified[0].size, len(b"source jpeg metadata"))

    def test_unknown_digest_never_claims_match_or_silently_downloads(self) -> None:
        self.local("archive.json", b'{"fixture": true}')
        plan = self.plan([
            rebuild.CloudEntry("structured", "archive.json", size=len(b'{"fixture": true}')),
            rebuild.CloudEntry("missing", "other.json"),
        ])
        self.assertEqual(self.by_path(plan), {"archive.json": "unknown", "other.json": "unknown"})
        before = self.files()
        with self.assertRaises(rebuild.RebuildError):
            self.apply(plan, decisions={"*": "keep_cloud"})
        self.assertEqual(self.files(), before)
        self.assertEqual(self.fetches, [])
        self.assertEqual(self.batches, [])

    def test_file_directory_conflicts_are_visible_without_destroying_either_tree(self) -> None:
        self.local("blocked", b"local file")
        self.local("existing/child.txt", b"local child")
        manifest = [
            self.cloud("child", "blocked/child.txt", b"cloud child"),
            self.cloud("file", "existing", b"cloud file"),
        ]
        plan = self.plan(manifest)
        statuses = self.by_path(plan)
        self.assertEqual(statuses["blocked"], "type_conflict")
        self.assertEqual(statuses["existing"], "type_conflict")
        before = self.files()
        for decision in ("keep_cloud", "keep_both"):
            with self.subTest(decision=decision), self.assertRaises(rebuild.RebuildError):
                self.apply(plan, decisions={"*": decision})
            self.assertEqual(self.files(), before)
            self.assertEqual(self.fetches, [])
            self.assertEqual(self.batches, [])
        for choice in ("keep_cloud", "keep_both"):
            with self.subTest(child=choice), self.assertRaises(rebuild.RebuildError):
                self.apply(plan, decisions={"*": "keep_local", "blocked/child.txt": choice})
            self.assertEqual(self.files(), before)
            self.assertFalse(self.batches)
        result = self.apply(plan, decisions={"*": "keep_local", "blocked/child.txt": "keep_local"})
        self.assertEqual(self.files(), before)
        self.assertEqual(self.fetches, [])
        self.assertFalse(result.verified)
        self.assertEqual(self.book.count_synced("new"), 0)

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

    def test_direct_stage_source_verifies_size_sha1_skips_stream_and_cleans_on_error(self) -> None:
        payload = b"direct-staged-payload" * 64
        entry = self.cloud("item1", "sub/direct.bin", payload)
        plan = self.plan([entry])
        seen_paths: list[Path] = []

        def direct_fetch(_entry):
            def _download(staged: Path):
                seen_paths.append(staged)
                self.assertEqual(staged.parent.name, rebuild.TEMP_STAGING_DIR_NAME)
                self.assertEqual(staged.parent.parent, self.backup / "sub")
                staged.write_bytes(payload)
                return len(payload), sha1(payload)
            return rebuild.DirectStageSource(_download)

        with mock.patch.object(rebuild, "_stream_to_staging", wraps=rebuild._stream_to_staging) as stream_mock, \
             mock.patch.object(rebuild, "_inspect", wraps=rebuild._inspect) as inspect_mock:
            result = rebuild.apply_validated_root(
                self.sandbox, plan, decisions={}, fetch=direct_fetch,
                check_ownership=self.check_owner, record_verified=self.remember,
            )
        self.assertEqual(stream_mock.call_count, 0)
        self.assertEqual(inspect_mock.call_count, 0)
        self.assertEqual(len(seen_paths), 1)
        self.assertFalse(seen_paths[0].exists())
        self.assertFalse(seen_paths[0].parent.exists())
        self.assertEqual((self.backup / "sub/direct.bin").read_bytes(), payload)
        self.assertEqual(result.verified[0].disk_sha1, sha1(payload))

        # Mismatched digest or size from DirectStageSource must fail and clean up staging artifacts.
        bad_entry = self.cloud("bad1", "sub/bad.bin", payload)
        bad_plan = self.plan([bad_entry])
        for bad_result in ((len(payload), sha1(b"wrong")), (len(payload) + 1, sha1(payload))):
            staged_holder: list[Path] = []
            def bad_fetch(_entry, res=bad_result, holder=staged_holder):
                def _download(staged: Path):
                    holder.append(staged)
                    staged.write_bytes(payload)
                    return res
                return rebuild.DirectStageSource(_download)
            with self.subTest(bad_result=bad_result), self.assertRaises(rebuild.RebuildError):
                rebuild.apply_validated_root(
                    self.sandbox, bad_plan, decisions={}, fetch=bad_fetch,
                    check_ownership=self.check_owner, record_verified=self.remember,
                )
            self.assertEqual(len(staged_holder), 1)
            self.assertFalse(staged_holder[0].exists())
            self.assertFalse(staged_holder[0].parent.exists())
            self.assertFalse((self.backup / "sub/bad.bin").exists())

    def test_prepare_download_false_skips_inspect_and_verifies_inode_and_size(self) -> None:
        payload = b"unchanged-content" * 32
        entry = self.cloud("p1", "doc.bin", payload)
        plan = self.plan([entry])

        def touch_only(_cloud, staged: Path) -> bool:
            os.utime(staged, (1700000000, 1700000000))
            return False

        with mock.patch.object(rebuild, "_inspect", wraps=rebuild._inspect) as inspect_mock:
            result = rebuild.apply_validated_root(
                self.sandbox, plan, decisions={}, fetch=self.fetch,
                check_ownership=self.check_owner, record_verified=self.remember,
                prepare_download=touch_only,
            )
        self.assertEqual(inspect_mock.call_count, 0)
        self.assertEqual(result.verified[0].disk_sha1, sha1(payload))
        self.assertEqual(int((self.backup / "doc.bin").stat().st_mtime), 1700000000)

        # Returning False after changing size or replacing inode must be rejected.
        for label, mutator in (
            ("size_changed", lambda p: p.write_bytes(payload + b"!")),
            ("inode_replaced", lambda p: (p.with_name(p.name + ".swap").write_bytes(payload),
                                          os.replace(p.with_name(p.name + ".swap"), p))),
        ):
            e2 = self.cloud(f"p_{label}", f"{label}.bin", payload)
            p2 = self.plan([e2])
            def bad_prepare(_cloud, staged: Path, fn=mutator) -> bool:
                fn(staged)
                return False
            with self.subTest(label=label), self.assertRaises(rebuild.RebuildError):
                rebuild.apply_validated_root(
                    self.sandbox, p2, decisions={}, fetch=self.fetch,
                    check_ownership=self.check_owner, record_verified=self.remember,
                    prepare_download=bad_prepare,
                )
            self.assertFalse((self.backup / f"{label}.bin").exists())

        # Returning True must still invoke _inspect and record updated disk_sha1 and size.
        e3 = self.cloud("p_true", "modified.bin", payload)
        p3 = self.plan([e3])
        def modify_true(_cloud, staged: Path) -> bool:
            with staged.open("ab") as fp:
                fp.write(b"-tail")
            return True
        with mock.patch.object(rebuild, "_inspect", wraps=rebuild._inspect) as inspect_mock:
            res3 = rebuild.apply_validated_root(
                self.sandbox, p3, decisions={}, fetch=self.fetch,
                check_ownership=self.check_owner, record_verified=self.remember,
                prepare_download=modify_true,
            )
        self.assertEqual(inspect_mock.call_count, 1)
        self.assertEqual(res3.verified[0].disk_sha1, sha1(payload + b"-tail"))
        self.assertEqual(res3.verified[0].size, len(payload + b"-tail"))

    def test_kss_single_block_fast_path_and_multiblock_merge(self) -> None:
        gallery = fixture.gallery
        payload = b"single-block-kss-data-" * 128
        expected_sha = sha1(payload)
        dest_dir = self.backup / "kss_single"

        class _SingleBlockClient:
            def open_download_stream(self, url, timeout=90.0):
                import io
                if url == "mock://b0":
                    return io.BytesIO(payload)
                if url == "mock://p0":
                    return io.BytesIO(payload[:1000])
                if url == "mock://p1":
                    return io.BytesIO(payload[1000:])
                raise AssertionError(url)

        client = _SingleBlockClient()
        real_path_open = Path.open
        opened_for_read: list[str] = []

        def tracked_open(path_self, mode="r", *args, **kwargs):
            if "r" in mode:
                opened_for_read.append(path_self.name)
            return real_path_open(path_self, mode, *args, **kwargs)

        real_sha1 = hashlib.sha1
        sha1_calls = 0

        def tracked_sha1(*args, **kwargs):
            nonlocal sha1_calls
            sha1_calls += 1
            return real_sha1(*args, **kwargs)

        with mock.patch.object(Path, "open", tracked_open), \
             mock.patch.object(gallery, "_open_staging_write", wraps=gallery._open_staging_write) as write_mock, \
             mock.patch.object(gallery.hashlib, "sha1", side_effect=tracked_sha1):
            res = gallery.download_and_decrypt_kss_file(
                client,
                item_id="single1",
                expected_sha1=expected_sha,
                expected_size=len(payload),
                date_taken_ms=1700000000000,
                app_keys={},
                fetch_meta_fn=lambda: {"kss": {"blocks": [{"sha1": expected_sha, "urls": ["mock://b0"]}]}},
                sandbox=self.sandbox,
                dest_dir=dest_dir,
                final_filename="one.bin",
                resume_enabled=False,
            )
        self.assertEqual(res["status"], "downloaded")
        self.assertEqual(res["sha1"], expected_sha)
        self.assertEqual((dest_dir / "one.bin").read_bytes(), payload)
        self.assertEqual(write_mock.call_count, 1)
        self.assertEqual(sha1_calls, 1)
        self.assertFalse(any(name.endswith(".part") for name in opened_for_read), opened_for_read)
        self.assertFalse((dest_dir / gallery.TEMP_STAGING_DIR_NAME).exists())

        # Single-block mismatch against clean_expected_sha1 must still raise FILE_SHA1_MISMATCH.
        with self.assertRaises(fixture.auth.MiCloudError) as ctx:
            gallery.download_and_decrypt_kss_file(
                client,
                item_id="single_bad",
                expected_sha1=sha1(b"different-file"),
                expected_size=len(payload),
                date_taken_ms=1700000000000,
                app_keys={},
                fetch_meta_fn=lambda: {"kss": {"blocks": [{"sha1": expected_sha, "urls": ["mock://b0"]}]}},
                sandbox=self.sandbox,
                dest_dir=dest_dir,
                final_filename="bad.bin",
                resume_enabled=False,
            )
        self.assertEqual(ctx.exception.code, "FILE_SHA1_MISMATCH")
        self.assertFalse((dest_dir / "bad.bin").exists())
        self.assertFalse((dest_dir / gallery.TEMP_STAGING_DIR_NAME).exists())

        # Multi-block download must still merge all .part files sequentially and verify full-file SHA-1.
        res_multi = gallery.download_and_decrypt_kss_file(
            client,
            item_id="multi1",
            expected_sha1=expected_sha,
            expected_size=len(payload),
            date_taken_ms=1700000000000,
            app_keys={},
            fetch_meta_fn=lambda: {"kss": {"blocks": [
                {"sha1": sha1(payload[:1000]), "urls": ["mock://p0"]},
                {"sha1": sha1(payload[1000:]), "urls": ["mock://p1"]},
            ]}},
            sandbox=self.sandbox,
            dest_dir=dest_dir,
            final_filename="multi.bin",
            resume_enabled=False,
        )
        self.assertEqual(res_multi["status"], "downloaded")
        self.assertEqual(res_multi["sha1"], expected_sha)
        self.assertEqual((dest_dir / "multi.bin").read_bytes(), payload)

    def test_kss_multiblock_merge_rechecks_pool_space_before_creating_merged_file(self) -> None:
        gallery = fixture.gallery
        mib = 1024 * 1024
        payload = bytes(range(256)) * ((8 * mib) // 256)
        self.assertEqual(len(payload), 8 * mib)
        part0 = payload[: 3 * mib]
        part1 = payload[3 * mib :]
        expected_sha = sha1(payload)

        dest_dir = self.backup / "kss_space"
        dest_dir.mkdir(parents=True, exist_ok=True)
        existing_backup = dest_dir / "existing.bin"
        existing_bytes = b"existing-backup-must-stay-intact"
        existing_backup.write_bytes(existing_bytes)

        pool_total = 64 * mib
        initial_free = 13 * mib
        reserve = 1 * mib

        def _make_limited_sandbox(root_dir: Path) -> DataPoolSandbox:
            baseline = sum(p.stat().st_size for p in root_dir.rglob("*") if p.is_file())

            def _free_space_reader(_probe: Path) -> tuple[int, int]:
                current = sum(p.stat().st_size for p in root_dir.rglob("*") if p.is_file())
                used_delta = max(0, current - baseline)
                return pool_total, max(0, initial_free - used_delta)

            return DataPoolSandbox(
                self.sandbox.pool_mount,
                "u100",
                require_ready=True,
                require_mount=False,
                free_space_reader=_free_space_reader,
                min_free_reserve_bytes=reserve,
            )

        class _Synthetic8MiBClient:
            def open_download_stream(self, url, timeout=90.0):
                import io
                if url == "mock://full":
                    return io.BytesIO(payload)
                if url == "mock://p0":
                    return io.BytesIO(part0)
                if url == "mock://p1":
                    return io.BytesIO(part1)
                raise AssertionError(url)

        client = _Synthetic8MiBClient()

        # Single-block 8 MiB download peaks at 8 MiB and succeeds under 13 MiB free / 1 MiB reserve.
        single_sandbox = _make_limited_sandbox(dest_dir)
        res_single = gallery.download_and_decrypt_kss_file(
            client,
            item_id="space_single",
            expected_sha1=expected_sha,
            expected_size=len(payload),
            date_taken_ms=1700000000000,
            app_keys={},
            fetch_meta_fn=lambda: {"kss": {"blocks": [{"sha1": expected_sha, "urls": ["mock://full"]}]}},
            sandbox=single_sandbox,
            dest_dir=dest_dir,
            final_filename="single8m.bin",
            resume_enabled=False,
        )
        self.assertEqual(res_single["status"], "downloaded")
        self.assertEqual((dest_dir / "single8m.bin").stat().st_size, 8 * mib)
        self.assertEqual(sha1((dest_dir / "single8m.bin").read_bytes()), expected_sha)
        (dest_dir / "single8m.bin").unlink()

        # Multi-block 3 + 5 MiB download needs 8 MiB for parts + 8 MiB for merged_tmp;
        # under 13 MiB free / 1 MiB reserve it must fail before creating merged_tmp and keep existing backup intact.
        multi_sandbox = _make_limited_sandbox(dest_dir)
        opened_write_names: list[str] = []
        real_open_staging_write = gallery._open_staging_write

        def tracked_staging_write(path: Path):
            opened_write_names.append(path.name)
            return real_open_staging_write(path)

        with mock.patch.object(gallery, "_open_staging_write", side_effect=tracked_staging_write), \
             self.assertRaises(SecurityBoundaryError) as ctx:
            gallery.download_and_decrypt_kss_file(
                client,
                item_id="space_multi",
                expected_sha1=expected_sha,
                expected_size=len(payload),
                date_taken_ms=1700000000000,
                app_keys={},
                fetch_meta_fn=lambda: {"kss": {"blocks": [
                    {"sha1": sha1(part0), "urls": ["mock://p0"]},
                    {"sha1": sha1(part1), "urls": ["mock://p1"]},
                ]}},
                sandbox=multi_sandbox,
                dest_dir=dest_dir,
                final_filename="multi8m.bin",
                resume_enabled=False,
            )
        self.assertEqual(ctx.exception.code, "INSUFFICIENT_POOL_STORAGE")
        self.assertFalse(any(name.endswith(".merged.tmp") for name in opened_write_names), opened_write_names)
        self.assertFalse((dest_dir / "multi8m.bin").exists())
        self.assertFalse((dest_dir / gallery.TEMP_STAGING_DIR_NAME).exists())
        self.assertEqual(existing_backup.read_bytes(), existing_bytes)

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

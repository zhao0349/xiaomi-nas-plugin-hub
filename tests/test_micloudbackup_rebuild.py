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

from hub.security import DataPoolSandbox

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



class _RebuildTestMixin:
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



class MiCloudBackupRebuildTest(_RebuildTestMixin, unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()

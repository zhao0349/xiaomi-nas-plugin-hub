"""Drive production manifest/download contracts; only synthetic cloud responses."""
import hashlib
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from hub.security import DataPoolSandbox

from tests import test_micloudbackup_backend as fixture

backend = fixture.BACKEND_DIR
with patch.object(sys, "path", [str(backend), *sys.path]):
    import rebuild as planner
    import rebuild_drive as source


def folder(id_, name, parent="0", **kw):
    return dict(id=id_, type="folder", name=name, parentId=parent, **kw)


def file(id_, name, parent="0", **kw):
    return dict(id=id_, type="file", name=name, parentId=parent, size=0, **kw)


class DriveRebuildTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.pool = Path(tmp.name) / "pool0"
        self.backup = self.pool / "u100/data/rebuild"
        self.backup.mkdir(parents=True)
        self.task = {"id": "new", "accountId": "account", "taskType": "drive",
                     "targetDir": "/nas/pool0/u100/data/rebuild", "driveScope": "all"}
        self.service = Mock()
        self.service.sandbox = DataPoolSandbox(self.pool, "u100", require_mount=False)
        self.client = self.service._get_client.return_value
        self.pages = {}
        self.tokens = []

        def get_json(path):
            self.assertEqual(urlsplit(path).path, "/drive/v2/user/records/sync")
            token, = parse_qs(urlsplit(path).query, keep_blank_values=True)["syncToken"]
            self.tokens.append(token)
            return 200, {"code": 0, "data": self.pages[token]}
        self.client.get_json.side_effect = get_json
        self.cancel = threading.Event()

    def scan(self, **kw):
        return source.build_source(self.service, self.task, evidence=kw.get("evidence", ()),
                                   drive_segments=kw.get("segments", ()), cancel=self.cancel)

    def inventory(self, *rows):
        self.pages = {
            "": {"list": list(rows), "hasMore": False, "syncToken": "next"},
            "next": {"list": [], "hasMore": False, "syncToken": "next"},
        }

    def test_paged_scoped_full_tree_sibling_ids_and_stable_ownership(self):
        self.task.update(driveScope="selected", selectedDriveFolderIds=["b"], includeDriveRootFiles=True)
        self.pages = {
            "": {"list": [folder("a", "A"), folder("b", "a"), file("top", "top.txt")],
                 "hasMore": True, "syncToken": "p2"},
            "p2": {"list": [file("1", "same", "a"), file("2", "same", "b"),
                            folder("empty", "empty", "b"), folder("hidden", "x", "b", privacyStatus="PRIVATE"),
                            file("secret", "content", "hidden")], "hasMore": False, "syncToken": "end"}
        }
        with patch.object(source, "download_drive_file", side_effect=AssertionError("preview fetched content")):
            snap = self.scan().snapshot
            self.assertTrue(snap.complete)
            by_id = {r.item_id: r for r in snap.entries}
            self.assertEqual(set(by_id), {"top", "2", "b", "empty"})
            self.assertNotEqual(by_id["b"].rel_path.casefold(), "a")
            self.assertEqual(by_id["2"].rel_path, by_id["b"].rel_path + "/same")
            self.assertEqual(by_id["empty"].kind, "directory")
            self.assertEqual(snap.item_metadata["2"]["parentId"], "b")
            self.assertEqual(snap.item_metadata["2"]["albumId"], "b")
            self.pages[""]["list"].remove(folder("a", "A"))
            self.pages["p2"]["list"].remove(file("1", "same", "a"))
            self.task["includeDriveRootFiles"] = False
            now = self.scan(segments=snap.drive_segments).snapshot
            self.assertTrue(now.complete)
            self.assertEqual({r.item_id: r.rel_path for r in now.entries},
                             {k: v.rel_path for k, v in by_id.items() if k != "top"})
        self.assertEqual(self.tokens, ["", "p2", "", "p2"])
        self.service._micloud_key_map.assert_not_called()

    def test_legacy_file_owner_precedes_new_colliding_folder(self):
        self.inventory(file("old", "Movies"), folder("new", "movies"))
        snap = self.scan(evidence=[planner.LedgerEvidence("old", "", "", 0, "Movies")]).snapshot
        by_id = {r.item_id: r.rel_path for r in snap.entries}
        self.assertEqual(by_id["old"], "Movies")
        self.assertNotEqual(by_id["new"].casefold(), "movies")

    def test_incomplete_trees_do_not_authorize_rebuild(self):
        for nodes in [[file("f", "lost", "unknown")], [folder("d", "cycle", "d")],
                      [{"id": "f", "type": "alien"}]]:
            with self.subTest(nodes=nodes):
                self.inventory(*nodes)
                self.assertFalse(self.scan().snapshot.complete)
        self.pages = {"": {"list": []}}
        self.assertFalse(self.scan().snapshot.complete)
        self.pages = {"": {"list": [], "hasMore": True, "syncToken": "test"},
                      "test": {"list": [], "hasMore": True, "syncToken": "test"}}
        self.assertFalse(self.scan().snapshot.complete)

    def test_missing_size_is_never_an_empty_cloud_digest(self):
        self.inventory({"id": "unknown", "name": "photo.jpg", "type": "file"}, file("zero", "empty"))
        by_id = {r.item_id: r for r in self.scan().snapshot.entries}
        self.assertIsNone(by_id["unknown"].size)
        self.assertFalse(by_id["unknown"].sha1)
        self.assertEqual((by_id["zero"].size, by_id["zero"].sha1), (0, hashlib.sha1(b"").hexdigest()))

    def test_fetch_uses_real_zero_byte_downloader_on_private_pool_and_cleans(self):
        self.inventory(file("z", "empty.bin"))
        drive = self.scan()
        entry, = drive.snapshot.entries
        with drive.fetch(entry, metadata=drive.snapshot.item_metadata["z"], cancel=self.cancel) as fp:
            scratch = Path(fp.name)
            self.assertTrue(scratch.is_relative_to(self.pool / ".xiaomi-plugin-hub-staging"))
            self.assertFalse(scratch.is_relative_to(self.backup))
            self.assertEqual(fp.read(4096), b"")
        self.assertFalse(scratch.parent.exists())
        self.assertEqual(list(self.backup.iterdir()), [])

    def test_production_routes_keep_both_survives_normal_drive_sync(self):
        # No injected rebuild provider: use the default HTTP task path, SQLite and
        # a genuine zero-byte cloud download. Only the listing endpoint is fake.
        self.inventory(folder("d", "归档"), file("z", "document.txt", "d"))
        mod = fixture
        with patch.object(sys, "path", [str(backend), *sys.path]), mod._isolated_micloud_fixture(
                lambda *_: self.client) as (svc, _, data, account):
            task = dict(self.task, accountId=account, name="重建云盘", enabled=True, schedule="manual")
            task.pop("id")
            user_dir = data / "rebuild/归档"
            user_dir.mkdir(parents=True)
            original = user_dir / "document.txt"
            original.write_bytes(b"preserve this local file")
            post = lambda route, body: mod.mcb_app._dispatch_post(svc, "/api/tasks/" + route, body)

            started = post("rebuild/start", task)
            tid = started["taskId"]
            self.assertTrue(started["queued"])
            self.assertTrue(svc.run_next_job_sync())
            self.assertEqual(original.read_bytes(), b"preserve this local file")
            failed = svc.list_failed_items(tid)["items"]
            self.assertIn("z", {item["itemId"] for item in failed if item.get("isRebuildConflict")})
            post("resolve-conflicts", {"taskId": tid, "actions": [{"itemId": "z", "action": "keep_both"}]})
            self.assertTrue(svc.run_next_job_sync())
            book = svc._get_ledger(account)
            rel = book.get_synced_item(tid, "z")["relPath"]
            self.assertNotEqual(rel, "归档/document.txt")
            copy_path = data / "rebuild" / rel
            self.assertEqual(copy_path.read_bytes(), b"")
            post("run", {"taskId": tid})
            self.assertTrue(svc.run_next_job_sync())
            run = svc.list_runs(task_id=tid, limit=1)[0]
            self.assertEqual(run["status"], "succeeded", run)
            self.assertEqual(run["downloadedCount"], 0, run)
            self.assertEqual(book.get_synced_item(tid, "z")["relPath"], rel)
            self.assertEqual({p.name for p in user_dir.iterdir()}, {original.name, copy_path.name})
            self.assertEqual(original.read_bytes(), b"preserve this local file")

    def test_moved_cloud_item_updates_copy_in_its_original_parent_after_restart(self):
        # After a keep-both decision, moving the cloud item does not move the
        # user's local copy. The same basename in the new parent is unrelated.
        v1 = b"cloud v1"
        node = dict(file("f", "report.txt", "a"), size=len(v1), sha1=hashlib.sha1(v1).hexdigest())
        parents = [folder("a", "Old"), folder("b", "New")]
        self.inventory(*parents, node)
        mod = fixture

        def transfer(_client, *, dest_dir, final_filename, expected_sha1, **_):
            self.assertEqual(expected_sha1, node["sha1"])
            (dest_dir / final_filename).write_bytes(v1)

        with patch.object(sys, "path", [str(backend), *sys.path]), mod._isolated_micloud_fixture(
                lambda *_: self.client, retry_backoff_sec=0) as (svc, _, data, account):
            original = data / "rebuild/Old/report.txt"
            original.parent.mkdir(parents=True)
            original.write_bytes(b"user original")
            task = dict(self.task, accountId=account, name="folder move", schedule="manual",
                        enabled=True, driveSyncMode="strict")
            task.pop("id")
            post = lambda route, body: mod.mcb_app._dispatch_post(svc, "/api/tasks/" + route, body)
            with patch("rebuild_drive.download_drive_file", side_effect=transfer):
                tid = post("rebuild/start", task)["taskId"]
                self.assertTrue(svc.run_next_job_sync())
                post("resolve-conflicts", {"taskId": tid, "actions": [{"itemId": "f", "action": "keep_both"}]})
                self.assertTrue(svc.run_next_job_sync())
            rel = svc._get_ledger(account).get_synced_item(tid, "f")["relPath"]
            copy_path = data / "rebuild" / rel
            self.assertEqual(copy_path.read_bytes(), v1)
            post("run", {"taskId": tid})
            self.assertTrue(svc.run_next_job_sync())
            self.assertEqual(svc.list_runs(task_id=tid, limit=1)[0]["status"], "succeeded")
            svc._save_secrets_locked()
            self.assertTrue(svc.close())
            reopened = mod.service.MiCloudBackupService(svc.state_dir, svc.sandbox,
                client_factory=lambda *_: self.client, start_scheduler=False, start_realtime=False,
                retry_backoff_sec=0)
            try:
                changes = [file("f", "report.txt", "b"), file("other", copy_path.name, "b")]
                self.pages["next"] = {"list": changes, "hasMore": False, "syncToken": "v2"}
                reopened.enqueue_task(tid)
                self.assertTrue(reopened.run_next_job_sync())
                run = reopened.list_runs(task_id=tid, limit=1)[0]
                self.assertEqual(self.tokens[-1], "next")  # persisted cursor; delta has no folder nodes
                self.assertEqual(run["status"], "succeeded", run)
                book = reopened._get_ledger(account)
                self.assertEqual(book.get_synced_item(tid, "f")["relPath"], rel)
                self.assertEqual(book.get_synced_item(tid, "other")["relPath"], "New/" + copy_path.name)
                self.assertEqual(copy_path.read_bytes(), b"")
                self.assertEqual((data / "rebuild/New" / copy_path.name).read_bytes(), b"")
                self.assertEqual(original.read_bytes(), b"user original")
            finally:
                reopened.close()

    def test_single_block_drive_rebuild_uses_direct_staging_one_write_one_sha1_and_skips_inspect(self):
        import io
        payload = b"drive-single-block-payload-" * 256
        payload_sha = hashlib.sha1(payload).hexdigest()
        node = dict(file("f1", "report.bin", "0"), size=len(payload), sha1=payload_sha, modifyTime=1700000000000)
        self.inventory(node)

        def get_json(path):
            if urlsplit(path).path == "/drive/v2/user/records/sync":
                token, = parse_qs(urlsplit(path).query, keep_blank_values=True)["syncToken"]
                self.tokens.append(token)
                return 200, {"code": 0, "data": self.pages[token]}
            if urlsplit(path).path == "/drive/v2/user/files/download":
                return 200, {"code": 0, "data": {
                    "downLoads": [{"kss": {"blocks": [
                        {"size": len(payload), "sha1": payload_sha, "urls": ["mock://f1"]},
                    ]}}],
                }}
            raise AssertionError(path)

        self.client.get_json.side_effect = get_json
        self.client.open_download_stream.side_effect = lambda url, **_: io.BytesIO(payload)

        mod = fixture
        with patch.object(sys, "path", [str(backend), *sys.path]), mod._isolated_micloud_fixture(
                lambda *_: self.client, retry_backoff_sec=0) as (svc, _, data, account):
            task = dict(self.task, accountId=account, name="直写重建", schedule="manual", enabled=True)
            task.pop("id")
            post = lambda route, body: mod.mcb_app._dispatch_post(svc, "/api/tasks/" + route, body)

            real_sha1 = hashlib.sha1
            payload_sha1_passes = 0

            class _TrackedSha1:
                def __init__(self, initial=b""):
                    self._h = real_sha1(initial)
                    self._bytes = len(initial)
                    self._counted = False
                def update(self, chunk):
                    self._h.update(chunk)
                    self._bytes += len(chunk)
                    if not self._counted and self._bytes >= len(payload):
                        nonlocal payload_sha1_passes
                        payload_sha1_passes += 1
                        self._counted = True
                def hexdigest(self):
                    return self._h.hexdigest()
                def digest(self):
                    return self._h.digest()

            space_requests: list[int] = []
            real_space = svc.sandbox.assert_pool_space_available
            def tracked_space(required_bytes):
                space_requests.append(int(required_bytes))
                return real_space(required_bytes)

            provider_mod = sys.modules[mod.service.TaskRebuildProvider.__module__]
            rebuild_globals = provider_mod.apply_validated_root.__globals__
            drive_src_mod = sys.modules[mod.service.drive_rebuild_source.__module__]
            kss_globals = drive_src_mod.download_drive_file.__globals__["download_and_decrypt_kss_file"].__globals__

            write_mock = Mock(wraps=kss_globals["_open_staging_write"])
            stream_mock = Mock(wraps=rebuild_globals["_stream_to_staging"])
            inspect_mock = Mock(wraps=rebuild_globals["_inspect"])
            with patch.dict(kss_globals, {"_open_staging_write": write_mock}), \
                 patch.dict(rebuild_globals, {"_stream_to_staging": stream_mock, "_inspect": inspect_mock}), \
                 patch.object(kss_globals["hashlib"], "sha1", side_effect=_TrackedSha1), \
                 patch.object(svc.sandbox, "assert_pool_space_available", side_effect=tracked_space):
                tid = post("rebuild/start", task)["taskId"]
                self.assertTrue(svc.run_next_job_sync())

            run = svc.list_runs(task_id=tid, limit=1)[0]
            self.assertEqual(run["status"], "succeeded", run)
            target = data / "rebuild/report.bin"
            self.assertEqual(target.read_bytes(), payload)
            self.assertEqual(int(target.stat().st_mtime), 1700000000)
            row = svc._get_ledger(account).get_synced_item(tid, "f1")
            self.assertEqual((row["sha1"], row["diskSha1"], row["sizeBytes"]), (payload_sha, payload_sha, len(payload)))
            self.assertEqual(write_mock.call_count, 1)
            self.assertEqual(payload_sha1_passes, 1)
            self.assertEqual(stream_mock.call_count, 0)
            self.assertEqual(inspect_mock.call_count, 0)
            self.assertEqual(space_requests, [len(payload)])
            self.assertFalse(svc.sandbox.pool_staging_dir("micloudbackup/rebuild").exists())
            self.assertFalse((target.parent / kss_globals["TEMP_STAGING_DIR_NAME"]).exists())

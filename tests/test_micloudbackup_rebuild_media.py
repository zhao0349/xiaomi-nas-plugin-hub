"""Media provider regressions using synthetic cloud pages and a temporary owner pool."""
from __future__ import annotations

import errno
import hashlib
import io
import threading
import unittest
import urllib.parse
from itertools import product
from unittest import mock

from tests import test_micloudbackup_backend as fixture
from tests.test_micloudbackup_rebuild_production_flow import RebuildWsgiMixin
from tests.test_micloudbackup_rebuild_continuation import seed_resolved_rebuild

def digest(data):
    return hashlib.sha1(data).hexdigest()


JPEG = bytes.fromhex("ffd8ffe000104a46494600010100000100010000ffda0002ffd9")
MP3 = b"\xff\xfb\x90\x64" + b"recording" * 10000


class _MediaClient:
    def __init__(self, *, photo_name="photo.jpg", recording_name="clip.mp3"):
        self.photo_name, self.recording_name = photo_name, recording_name
        self.jpeg, self.audio = JPEG, MP3
        self.place = "old place"
        self.photo_sha = digest(JPEG)
        self.recording_sha: str | None = None
        self.omit_recording_sha = False
        self.fail_page = False
        self.new_version = None
        self.final_tag = "p2"
        self.downloads = []

    def get_json(self, url, **kwargs):
        path, _, query = url.partition("?")
        q = urllib.parse.parse_qs(query)
        if path == "/gallery/user/album/list":
            album_ids = ["s1"] if q["isShared"] == ["true"] else ["1", "1000"]
            payload = {"albums": [{"albumId": a, "name": a} for a in album_ids], "isLastPage": True}
        elif path == "/gallery/allitems" or path.endswith("/images"):
            aid = q.get("groupId", ["s1"])[0]
            item = dict(fileName=self.photo_name, size=len(self.jpeg), sha1=digest(self.jpeg), geoInfo={"address":self.place},
                        mimeType="image/jpeg", dateTaken=1700000000000)
            if aid == "s1":
                payload = {"content": [dict(item, sharedGalleryId="s")], "lastPage": True}
            elif aid == "1000":
                payload = {"content": [dict(item, id="p")], "lastPage": True}
            elif q["tag"] == ["0"]:
                payload = {"content": [dict(item, id="a", sha1=self.photo_sha), dict(item, id="gone", fileName="gone.jpg")],
                           "lastPage": False, "syncTag": "page-2"}
            elif q["tag"] == ["page-2"]:
                payload = {"content": [{"id": "gone", "status": "deleted"}], "lastPage": not self.fail_page,
                           "syncTag": "page-2" if self.fail_page else self.final_tag}
            else:
                payload = {"content": [dict(item, id="a", sha1=self.new_version)] if self.new_version else [],
                           "lastPage": True, "syncTag": "p3"}
        elif path == "/sfs/ns/recorder/dir/0/list":
            rec = {"id": "r1", "name": self.recording_name + "_10_0_1700000000000_1700000000001",
                   "size": len(self.audio)}
            if not self.omit_recording_sha:
                rec["sha1"] = self.recording_sha if self.recording_sha is not None else digest(self.audio)
            payload = {"list": [rec]}
        elif "storage" in path:
            iid = q.get("id", ["r1"])[0]
            content = self.audio if iid == "r1" else self.jpeg
            payload = {"kss": {"blocks": [{"size": len(content), "sha1": digest(content), "urls": ["mock://" + iid]}]}}
        else:
            raise AssertionError(path)
        return 200, {"code": 0, "data": payload}

    def send_auto_renewal(self):
        return True

    def open_download_stream(self, url, **kwargs):
        self.downloads.append(url)
        class Chunked(io.BytesIO):
            def read(self, n=-1):
                if not 0 < n <= 1024 * 1024:
                    raise AssertionError("unbounded media download")
                return super().read(n)
        return Chunked(self.audio if url == "mock://r1" else self.jpeg)


class MediaRebuildTest(RebuildWsgiMixin, unittest.TestCase):
    def test_full_gallery_pages_roots_and_streamed_jpeg(self):
        client = _MediaClient()
        with fixture._isolated_micloud_fixture(lambda *_: client) as (svc, _, data, aid):
            options = dict(taskType="gallery", accountId=aid, selectedAlbumIds=["1"],
                           selectedSharedAlbumIds=["s1"], includePrivateAlbum=True, xmpSidecar=True,
                           exifBackfillJpeg=True, dirPreset="ym_flat")
            cancel = threading.Event()
            source = fixture.service.media_rebuild_source(svc, options, evidence=(), drive_segments=(), cancel=cancel)
            entries = {e.item_id: e for e in source.snapshot.entries}
            self.assertEqual(set(entries), {"a", "s", "p", "sidecar:a", "sidecar:s", "sidecar:p"})
            self.assertNotEqual(entries["a"].rel_path, entries["s"].rel_path)
            self.assertEqual(entries["p"].rel_path, "photo.jpg")
            self.assertFalse(client.downloads)
            # Feed bytes fetched through the real KSS downloader to the same
            # prepare hook the planner runs after checking the raw cloud hash.
            with source.fetch(entries["a"], metadata=source.snapshot.item_metadata["a"], cancel=cancel) as stream:
                downloaded = stream.read(64)
            self.assertEqual(downloaded, JPEG)
            self.assertFalse(list(svc.sandbox.pool_staging_dir("micloudbackup/rebuild").glob("media-*")))
            dest = data / "temp-photo"
            dest.write_bytes(downloaded)
            source.prepare(entries["a"], dest, metadata=source.snapshot.item_metadata["a"], cancel=cancel)
            self.assertIn(b"Exif\0\0", dest.read_bytes())
            self.assertNotEqual(digest(dest.read_bytes()), entries["a"].sha1)
            self.assertIn(b"xmpmeta", source.fetch(entries["sidecar:a"], metadata=source.snapshot.item_metadata["sidecar:a"], cancel=cancel))
            client.fail_page = True
            with self.assertRaisesRegex(Exception, "分页"):
                fixture.service.media_rebuild_source(svc, options, evidence=(), drive_segments=(), cancel=cancel)

    def test_gallery_background_rebuild_preserves_original_and_commits_companion_copy(self):
        client = _MediaClient()
        with fixture._isolated_micloud_fixture(lambda *_: client) as (svc, _, data, aid):
            original = data / "archive/相机/photo.jpg"
            original.parent.mkdir(parents=True)
            original.write_bytes(b"local photo")
            side = original.with_name("photo.jpg.xmp")
            side.write_bytes(b"local metadata")
            private = data / "archive/.vault/photo.jpg"
            private.parent.mkdir()
            private.write_bytes(JPEG)
            private.with_name("private-only.txt").write_bytes(b"private owner file")
            (data / "archive/public-only.txt").write_bytes(b"public owner file")
            payload = dict(name="相册重建", taskType="gallery", accountId=aid, selectedAlbumIds=["1"],
                           targetDir="/nas/pool0/u100/data/archive", dirPreset="album_flat",
                           exifBackfillJpeg=True, xmpSidecar=True, schedule="manual",
                           includePrivateAlbum=True, privateAlbumConfirmed=True, privateFolderName="vault")
            self.svc = svc
            self.app = fixture.mcb_app.create_application(svc)
            tid, run = self.start_rebuild(payload, "partial")
            self.assertCountEqual(self.request("tasks/rebuild-report", raw=True, taskId=tid, runId=run["runId"]).decode().splitlines(),
                [payload["targetDir"] + "/public-only.txt", payload["targetDir"] + "/.vault/private-only.txt"])
            self.assertFalse(client.downloads)
            pending = {row["itemId"]: row for row in self.conflicts(tid)}
            self.assertEqual(pending["sidecar:a"]["anchorItemId"], "a")
            refused = self.request("tasks/resolve-conflicts", {"taskId": tid, "defaultAction": "keep_both",
                "actions": [{"itemId": "sidecar:a", "action": "keep_local"}]}, status=400)
            self.assertIn("主文件和伴随文件", refused["error"])
            self.assertFalse(svc.run_next_job_sync())
            self.assertEqual(original.read_bytes(), b"local photo")
            self.assertEqual(side.read_bytes(), b"local metadata")
            self.resolve(tid, "keep_both")
            self.assertEqual(original.read_bytes(), b"local photo")
            self.assertEqual(side.read_bytes(), b"local metadata")
            self.assertEqual(private.read_bytes(), JPEG)
            self.assertEqual(client.downloads, ["mock://a"])
            private_row = svc._get_ledger(aid).get_synced_item(tid, "p")
            self.assertEqual(private_row["relPath"], "/nas/pool0/u100/data/archive/.vault/photo.jpg")
            row = svc._get_ledger(aid).get_synced_item(tid, "a")
            copy = data / "archive" / row["relPath"]
            self.assertNotEqual(original, copy)
            self.assertIn(b"Exif\0\0", copy.read_bytes())
            self.assertEqual(row["diskSha1"], digest(copy.read_bytes()))
            self.assertEqual(row["sha1"], digest(JPEG))
            self.assertEqual(int(copy.stat().st_mtime), 1700000000)
            self.assertIn(b"xmpmeta", copy.with_name(copy.name + ".xmp").read_bytes())

            # Page one contains an older add; the strict final page removed
            # that ID. The next ordinary run must not resurrect its file.
            self.assertEqual(svc._get_ledger(aid).get_cursor(tid, "1"), "p2")
            self.request("tasks/run", {"taskId": tid})
            self.assertTrue(svc.run_next_job_sync())
            run = svc.list_runs(task_id=tid, limit=1)[0]
            self.assertEqual(run["status"], "succeeded", run)
            self.assertEqual(run["downloadedCount"], 0, run)
            self.assertEqual(client.downloads, ["mock://a"])
            self.assertEqual(original.read_bytes(), b"local photo")

    def test_gallery_unknown_digest_retains_original_after_cloud_change(self):
        client = _MediaClient()
        client.photo_sha = "malformed"
        with fixture._isolated_micloud_fixture(lambda *_: client) as (svc, _, data, aid):
            self.svc, self.app = svc, fixture.mcb_app.create_application(svc)
            original = data / "archive/相机/photo.jpg"
            original.parent.mkdir(parents=True)
            original.write_bytes(b"my original")
            payload = dict(name="恢复相册", taskType="gallery", accountId=aid, selectedAlbumIds=["1"],
                           targetDir="/nas/pool0/u100/data/archive", dirPreset="album_flat", schedule="manual", xmpSidecar=True)
            tid, _ = self.start_rebuild(payload, "partial")
            self.assertEqual({"a", "sidecar:a"}, {item["itemId"] for item in self.conflicts(tid)})
            self.assertFalse(client.downloads)
            self.resolve(tid, "keep_local")
            book = svc._get_ledger(aid)
            for item in ("a", "sidecar:a"):
                self.assertEqual(book.get_rebuild_decision(tid, item)["action"], "keep_local")
            self.assertFalse(original.with_suffix(".jpg.xmp").exists())
            client.new_version = digest(b"second cloud version")
            client.photo_sha = digest(JPEG)
            self.request("tasks/run", {"taskId": tid})
            self.wait_run(tid, "succeeded", "partial", "failed")
            self.assertEqual(original.read_bytes(), b"my original")
            self.assertFalse(original.with_suffix(".jpg.xmp").exists())
            self.assertFalse(original.with_name("gone.jpg").exists())
            self.assertFalse(book.get_synced_item(tid, "gone"))
            self.assertEqual(client.downloads, [])

    def test_rebuild_media_and_companion_stay_paired_through_updates_and_repair(self):
        for kind, iid, rel, old, suffix in (("gallery", "a", "相机/photo.jpg", JPEG, ".xmp"),
                                            ("recorder", "r1", "clip.mp3", MP3, ".json")):
            with self.subTest(kind=kind), fixture._isolated_micloud_fixture(lambda *_: client) as (svc, _, data, aid):
                client = _MediaClient()
                self.svc, self.app = svc, fixture.mcb_app.create_application(svc)
                options = (dict(selectedAlbumIds=["1"], dirPreset="album_flat", xmpSidecar=True)
                           if kind == "gallery" else dict(selectedCategories=["recorder"], dirPreset="flat",
                                                          metadataSidecar=True, audioTagBackfillMp3=False))
                task = dict(name="媒体配对", taskType=kind, accountId=aid, schedule="manual",
                            targetDir="/nas/pool0/u100/data/archive", **options)
                root = data/"archive"
                primary = root/rel
                primary.parent.mkdir(parents=True)
                primary.write_bytes(old)
                original_side = root/(rel+suffix)
                original_side.write_bytes(b"my metadata")
                tid = self.rebuild(task, "keep_both")
                book = svc._get_ledger(aid)
                retained_primary = primary
                primary = root / book.get_synced_item(tid, iid)["relPath"]
                sid = "sidecar:" + iid
                side = root/book.get_rebuild_decision(tid, sid)["actualPath"]
                initial_side = side.read_bytes()

                def run(route, **opts):
                    self.request("tasks/"+route, dict(taskId=tid, **opts))
                    self.assertTrue(svc.run_next_job_sync())
                    return svc.list_runs(task_id=tid, limit=1)[0]["status"]

                def counts():
                    last = svc.list_runs(task_id=tid, limit=1)[0]
                    return tuple(last[k] for k in ("downloadedCount", "skippedCount", "failedCount"))

                # A failed companion makes the existing media item failed once,
                # not both skipped and failed.
                if kind == "gallery":
                    client.new_version = digest(old)
                side.write_bytes(b"edited companion")
                self.assertEqual(run("run"), "failed")
                self.assertEqual(counts(), (0, 0, 1))
                self.assertEqual(side.read_bytes(), b"edited companion")
                self.assertEqual(book.list_failed_items(tid)[0]["itemId"], sid)
                side.write_bytes(initial_side)
                self.assertEqual(run("run"), "succeeded")
                self.assertEqual(counts(), (0, 1, 0))
                self.assertEqual(book.list_failed_items(tid), [])

                new = old + b"changed media"
                if kind == "gallery":
                    client.jpeg, client.photo_sha, client.new_version, client.place = new, digest(new), digest(new), "new place"
                else:
                    client.audio = new

                # Changing the cloud version cannot publish new metadata over a locally edited primary.
                primary.write_bytes(b"my edit")
                self.assertIn(run("run"), ("partial", "failed"))
                self.assertEqual(primary.read_bytes(), b"my edit")
                self.assertEqual(side.read_bytes(), initial_side)
                self.assertEqual(book.list_failed_items(tid)[0]["errorCode"], "REBUILD_COPY_CHANGED")
                primary.write_bytes(old)
                side.write_bytes(b"edited companion")
                # The primary really downloads, but the same item still has
                # only one terminal outcome if its companion cannot update.
                self.assertEqual(run("retry-failed"), "failed")
                self.assertEqual(counts(), (0, 0, 1))
                self.assertEqual(svc.list_runs(task_id=tid, limit=1)[0]["bytesTransferred"], len(new))
                self.assertEqual(primary.read_bytes(), new)
                self.assertEqual(book.get_synced_item(tid, iid)["sha1"], digest(new))
                self.assertEqual(side.read_bytes(), b"edited companion")
                self.assertEqual(book.list_failed_items(tid)[0]["itemId"], sid)
                side.write_bytes(initial_side)
                self.assertEqual(run("run"), "succeeded")
                self.assertEqual(counts(), (0, 1, 0))
                self.assertEqual(book.list_failed_items(tid), [])
                new_side = side.read_bytes()
                self.assertIn(b"new place" if kind == "gallery" else digest(new).encode(), new_side)
                self.assertEqual(original_side.read_bytes(), b"my metadata")

                # A primary-only repair fills missing managed companions, not the retained original.
                primary.unlink()
                side.unlink()
                run("verify", mode="deep")
                self.assertEqual({i["itemId"] for i in book.get_verify_report(tid,include_items=True)["items"]}, {iid,sid})
                self.assertEqual(run("repair", actions=[{"itemId":iid,"action":"redownload"}]), "succeeded")
                self.assertEqual(primary.read_bytes(), new)
                self.assertEqual(side.read_bytes(), new_side)
                side.write_bytes(b"an edited companion")
                run("verify", mode="deep")
                self.assertEqual([i["itemId"] for i in book.get_verify_report(tid,include_items=True)["items"]], [sid])
                self.assertEqual(run("repair", actions=[{"itemId":sid,"action":"overwrite"}]), "succeeded")
                self.assertEqual(original_side.read_bytes(), b"my metadata")
                self.assertEqual(side.read_bytes(), new_side)
                run("verify", mode="deep")
                self.assertEqual(book.get_verify_report(tid,include_items=True)["items"], [])
                if retained_primary != primary:
                    self.assertEqual(retained_primary.read_bytes(), old)

    def test_gallery_scope_conflict_isolated_to_item_and_cursor_progress(self):
        class ChangedGallery(_MediaClient):
            moved = False
            returned = False

            def get_json(self, url, **kwargs):
                path, _, query = url.partition("?")
                if not self.moved or path != "/gallery/allitems":
                    return super().get_json(url, **kwargs)
                q = urllib.parse.parse_qs(query)
                primary = dict(id="a", fileName="photo.jpg", size=len(self.jpeg), sha1=digest(self.jpeg),
                               mimeType="image/jpeg", dateTaken=1700000000000, geoInfo={"address":self.place})
                if self.returned:
                    items = [primary] if q["groupId"] == ["1"] else []
                else:
                    items = ([primary, dict(primary, id="fresh", fileName="fresh.jpg")]
                             if q["groupId"] == ["1000"] else [{"id":"a", "status":"deleted"}])
                return 200, {"code":0, "data":{"content":items, "lastPage":True, "syncTag":"next"}}

        for mode in ("primary_copy", "companion_copy", "version_change"):
            with self.subTest(mode=mode):
                client = ChangedGallery()
                with fixture._isolated_micloud_fixture(lambda *_: client) as (svc, _, data, aid):
                    self.svc, self.app = svc, fixture.mcb_app.create_application(svc)
                    target = "/nas/pool0/u100/data/archive"
                    root = data/"archive"
                    private = root/".vault/photo.jpg"
                    private.parent.mkdir(parents=True)
                    private.write_bytes(JPEG)
                    original = root/"相机/photo.jpg"
                    original.parent.mkdir(parents=True)
                    original.write_bytes(b"local photo" if mode == "primary_copy" else JPEG)
                    sidecar = original.with_name("photo.jpg.xmp")
                    if mode != "version_change":
                        sidecar.write_bytes(b"local metadata")
                    task = dict(name="相册冲突", taskType="gallery", accountId=aid, schedule="manual",
                                targetDir=target, selectedAlbumIds=["1"], dirPreset="album_flat",
                                includePrivateAlbum=True, privateAlbumConfirmed=True, privateFolderName="vault",
                                xmpSidecar=mode != "version_change")
                    tid = self.rebuild(task, "keep_both")
                    book = svc._get_ledger(aid)
                    old_files = {p:p.read_bytes() for p in original.parent.iterdir() if p.is_file()}
                    client.downloads.clear()
                    client.moved = True
                    if mode == "version_change":
                        client.jpeg += b"new cloud version"

                    self.request("tasks/run", {"taskId":tid})
                    self.assertTrue(svc.run_next_job_sync())
                    run = svc.list_runs(task_id=tid, limit=1)[0]
                    self.assertEqual(run["status"], "partial", run)
                    self.assertEqual(run["failedCount"], 1, run)
                    self.assertEqual(run["downloadedCount"], 1, run)
                    failures = book.list_failed_items(tid)
                    self.assertEqual([(f["itemId"], f["errorCode"], f["attempts"]) for f in failures],
                                     [("a", "REBUILD_PRIVATE_SCOPE_CHANGED", 1)])
                    self.assertEqual(book.get_cursor(tid, "1000"), "next")
                    self.assertEqual(client.downloads, ["mock://fresh"])
                    self.assertIsNotNone(book.get_synced_item(tid, "fresh"))
                    self.assertEqual({p:p.read_bytes() for p in old_files}, old_files)

                    # Once the same version returns to its known scope, the
                    # conflict is resolved without re-downloading the file.
                    client.returned = True
                    client.jpeg = JPEG
                    client.downloads.clear()
                    self.request("tasks/run", {"taskId":tid})
                    self.assertTrue(svc.run_next_job_sync())
                    self.assertEqual(svc.list_runs(task_id=tid, limit=1)[0]["status"], "succeeded")
                    self.assertEqual(book.list_failed_items(tid), [])
                    self.assertEqual(client.downloads, [])
                    self.assertEqual({p:p.read_bytes() for p in old_files}, old_files)

    def test_companion_repair_honours_independently_retained_or_forgotten_primary(self):
        client = _MediaClient()
        for retained in (True, False):
            with self.subTest(retained=retained), fixture._isolated_micloud_fixture(lambda *_: client) as (svc, _, data, aid):
                self.svc, self.app = svc, fixture.mcb_app.create_application(svc)
                payload = dict(name="照片", accountId=aid, selectedAlbumIds=["1"], dirPreset="album_flat",
                               taskType="gallery", targetDir="/nas/pool0/u100/data/archive", schedule="manual", xmpSidecar=True)
                primary = data/"archive/相机/photo.jpg"
                primary.parent.mkdir(parents=True)
                primary.write_bytes(JPEG)
                tid = self.rebuild(payload, "keep_local")
                side = primary.with_name("photo.jpg.xmp")
                expected = side.read_bytes()
                def run(route, **options):
                    self.request("tasks/"+route, dict(taskId=tid, **options))
                    self.assertTrue(svc.run_next_job_sync())
                if not retained:
                    run("repair", actions=[{"itemId":"a","action":"forget"}])
                else:
                    # Represent an existing ledger with a managed companion and
                    # independently retained primary, as created by older versions.
                    book = svc._get_ledger(aid)
                    row = book.get_synced_item(tid, "a")
                    book.record_rebuild_conflict(tid, "a", row["albumId"], False, primary.name,
                                                 row["relPath"], "REBUILD_CONFLICT", "", "{}", row["sha1"])
                    book.resolve_rebuild_conflict(tid, "a", "keep_local")
                    primary.write_bytes(b"my photo")
                    # A primary intentionally retained by the user is also
                    # just one failed item when its managed companion fails.
                    client.new_version = digest(JPEG)
                    side.write_bytes(b"edited companion")
                    run("run")
                    last = svc.list_runs(task_id=tid, limit=1)[0]
                    self.assertEqual(tuple(last[k] for k in ("downloadedCount", "skippedCount", "failedCount")), (0, 0, 1))
                    side.write_bytes(expected)
                side.unlink()
                run("verify", mode="deep")
                issue, = svc._get_ledger(aid).get_verify_report(tid, include_items=True)["items"]
                self.assertEqual((issue["itemId"],issue["defaultAction"]), ("sidecar:a","redownload" if retained else "skip"))
                if retained:
                    run("repair", actions=[{"itemId":"sidecar:a","action":"redownload"}])
                    self.assertEqual(side.read_bytes(), expected)
                    self.assertEqual(primary.read_bytes(), b"my photo")
                else:
                    self.assertTrue(issue["error"])
                    self.assertFalse(side.exists())

    def test_recorder_sidecar_and_tag_share_normal_writer_bytes(self):
        client = _MediaClient()
        with fixture._isolated_micloud_fixture(lambda *_: client) as (svc, _, data, aid):
            cancel = threading.Event()
            options = dict(taskType="recorder", accountId=aid, selectedCategories=["recorder"],
                           audioTagBackfillMp3=True, metadataSidecar=True)
            source = fixture.service.media_rebuild_source(svc, options, evidence=(), drive_segments=(), cancel=cancel)
            raw, side = source.snapshot.entries
            self.assertEqual(side.rel_path, raw.rel_path + ".json")
            with source.fetch(raw, metadata=source.snapshot.item_metadata["r1"], cancel=cancel) as stream:
                self.assertEqual(stream.read(len(MP3) + 1), MP3)
            target = data / "clip.mp3"
            target.write_bytes(MP3)
            source.prepare(raw, target, metadata=source.snapshot.item_metadata["r1"], cancel=cancel)
            self.assertTrue(target.read_bytes().startswith(b"ID3"))
            normal = fixture.audio_meta.write_recorder_sidecar(target, source.items["r1"])
            self.assertEqual(source.fetch(side, metadata=source.snapshot.item_metadata["sidecar:r1"], cancel=cancel), normal.read_bytes())

    def test_reserved_cloud_names_match_normal_sync_without_renaming_external_files(self):
        for kind, iid, expected, content in (("gallery", "a", "相机/AuX_a.photo.jpg", JPEG),
                                             ("recorder", "r1", "con_r1.mp3", MP3)):
            client = _MediaClient(photo_name="AuX.photo.jpg", recording_name="con.mp3")
            with self.subTest(kind=kind), fixture._isolated_micloud_fixture(lambda *_: client) as (svc, _, data, aid):
                self.svc, self.app = svc, fixture.mcb_app.create_application(svc)
                layout = (dict(selectedAlbumIds=["1"], dirPreset="album_flat") if kind == "gallery"
                          else dict(selectedCategories=["recorder"], dirPreset="flat"))
                payload = dict(name="media", taskType=kind, accountId=aid, schedule="manual",
                               targetDir="/nas/pool0/u100/data/archive", **layout)
                root = data / "archive"
                root.mkdir()
                (root / "owner.txt").write_bytes(b"retain")
                # Only cloud names may be translated. Existing owner files stay intact.
                invalid = root / "COM1"
                invalid.write_bytes(b"external")
                started = self.request("tasks/rebuild/start", payload)
                tid = started["taskId"]
                self.wait_run(tid)
                self.assertEqual(invalid.read_bytes(), b"external")
                if self.task_view(tid).get("rebuildPending"):
                    invalid.unlink()
                    self.request("tasks/run", {"taskId": tid})
                    self.wait_run(tid, "succeeded", "partial")
                book = svc._get_ledger(aid)
                self.assertEqual(book.get_synced_item(tid, iid)["relPath"], expected)
                self.assertEqual((root / expected).read_bytes(), content)
                task = self.request("tasks/save", dict(payload, name="ordinary", targetDir=payload["targetDir"] + "-fresh"))["task"]
                self.request("tasks/run", {"taskId": task["id"]})
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(book.get_synced_item(task["id"], iid)["relPath"], expected)
                self.assertEqual((data / "archive-fresh" / expected).read_bytes(), content)

    def test_next_media_sync_preserves_rebuild_copy_edited_during_download(self):
        for kind, iid, album, name, new_bytes in (("gallery", "a", "1", "photo.jpg", JPEG),
                                                   ("recorder", "r1", "recorder", "clip.mp3", MP3)):
            client = _MediaClient()
            with self.subTest(kind=kind), fixture._isolated_micloud_fixture(lambda *_: client) as (svc, _, data, aid):
                task = dict(id="t", accountId=aid, taskType=kind, targetDir="/nas/pool0/u100/data/archive")
                root = data / "archive"
                root.mkdir()
                original, copy = root / name, root / ("cloud-" + name)
                original.write_bytes(b"owner original")
                copy.write_bytes(b"previous cloud version")
                previous = digest(copy.read_bytes())
                book = svc._get_ledger(aid)
                seed_resolved_rebuild(book, "t", scope=fixture.ledger.rebuild_scope(task),
                    synced_items=[dict(itemId=iid, albumId=album, relPath=copy.name, fileName=copy.name,
                                       sizeBytes=copy.stat().st_size, sha1=previous, diskSha1=previous)],
                    decisions=[dict(itemId=iid, albumId=album, relPath=name, action="keep_both",
                                    actualPath=copy.name, cloudSha1=previous)])
                item = dict(id=iid, fileName=name, size=len(new_bytes), sha1=digest(new_bytes))
                stats = dict(downloaded=0, failed=0, skipped=0, bytes=0)
                call = dict(task=task, client=client, ledger=book, item=item, cancel_event=threading.Event(), stats=stats)
                open_stream = client.open_download_stream
                def edit_then_download(url, **kw):
                    copy.write_bytes(b"edited during transfer")
                    return open_stream(url, **kw)
                with mock.patch.object(client, "open_download_stream", side_effect=edit_then_download) as read:
                    if kind == "gallery":
                        svc._process_single_item(**call, album_id=album, is_shared=False, gallery_keys={}, album_names={})
                    else:
                        svc._process_single_recording(**call, micloud_keys={})
                    read.assert_called_once()
                self.assertEqual((stats["failed"], stats["downloaded"]), (1, 0))
                self.assertEqual(book.list_failed_items("t")[0]["errorCode"], "REBUILD_COPY_CHANGED")
                self.assertEqual(book.get_synced_item("t", iid)["sha1"], previous)
                self.assertEqual(copy.read_bytes(), b"edited during transfer")
                self.assertEqual(original.read_bytes(), b"owner original")

    def test_keep_local_then_cloud_rename_syncs_new_name_and_keeps_old_file(self):
        client = _MediaClient(recording_name="old.mp3")
        with fixture._isolated_micloud_fixture(lambda *_: client) as (svc, _, data, aid):
            self.svc, self.app = svc, fixture.mcb_app.create_application(svc)
            root = data / "archive"
            root.mkdir()
            (root / "old.mp3").write_bytes(b"local keep")
            payload = dict(name="录音", taskType="recorder", accountId=aid, selectedCategories=["recorder"],
                           targetDir="/nas/pool0/u100/data/archive", dirPreset="flat", schedule="manual",
                           audioTagBackfillMp3=False, metadataSidecar=False)
            tid = self.rebuild(payload, "keep_local")
            client.recording_name = "renamed.mp3"
            self.request("tasks/run", {"taskId": tid})
            self.assertTrue(svc.run_next_job_sync())
            run = svc.list_runs(task_id=tid, limit=1)[0]
            self.assertEqual(run["status"], "succeeded", run)
            self.assertEqual(run["downloadedCount"], 1, run)
            self.assertEqual((root / "old.mp3").read_bytes(), b"local keep")
            self.assertEqual((root / "renamed.mp3").read_bytes(), MP3)
            self.assertTrue(svc._get_ledger(aid).is_rebuild_path_retained(tid, "old.mp3"))

    def test_missing_digest_recording_and_conflicting_sidecar_recover_without_deadlock(self):
        client = _MediaClient(recording_name="clip.mp3")
        client.omit_recording_sha = True
        with fixture._isolated_micloud_fixture(lambda *_: client) as (svc, _, data, aid):
            self.svc, self.app = svc, fixture.mcb_app.create_application(svc)
            root = data / "archive"
            root.mkdir()
            side = root / "clip.mp3.json"
            side.write_bytes(b"existing sidecar")
            payload = dict(name="录音", taskType="recorder", accountId=aid, selectedCategories=["recorder"],
                           targetDir="/nas/pool0/u100/data/archive", dirPreset="flat", schedule="manual",
                           audioTagBackfillMp3=False, metadataSidecar=True)
            tid, _ = self.start_rebuild(payload, "partial")
            failed_view = self.request("tasks/failed", taskId=tid)
            self.assertEqual(failed_view["conflictCount"], 1)
            self.assertEqual(failed_view["ordinaryCount"], 1)
            by_id = {row["itemId"]: row for row in failed_view["items"]}
            self.assertEqual(set(by_id), {"r1", "sidecar:r1"})
            self.assertEqual(by_id["r1"]["errorCode"], "REBUILD_SOURCE_METADATA_INCOMPLETE")
            self.assertTrue(by_id["sidecar:r1"]["allowedDecisions"])
            self.assertEqual(side.read_bytes(), b"existing sidecar")
            self.assertFalse((root / "clip.mp3").exists())

            # Companion cannot be overwritten while primary still lacks a cloud digest.
            self.request("tasks/resolve-conflicts", {
                "taskId": tid, "actions": [{"itemId": "sidecar:r1", "action": "keep_cloud"}],
            })
            self.assertTrue(svc.run_next_job_sync())
            self.assertEqual(svc.list_runs(task_id=tid, limit=1)[0]["status"], "failed")
            self.assertEqual(side.read_bytes(), b"existing sidecar")

            # Restore cloud digest, then retry_failed reclassifies the pair cleanly.
            client.omit_recording_sha = False
            self.request("tasks/retry-failed", {"taskId": tid})
            self.assertTrue(svc.run_next_job_sync())
            failed_after = self.request("tasks/failed", taskId=tid)
            self.assertEqual(failed_after["conflictCount"], 2)
            self.assertEqual(failed_after["ordinaryCount"], 0)
            self.assertEqual(side.read_bytes(), b"existing sidecar")
            for row in failed_after["items"]:
                self.assertIn("keep_both", row["allowedDecisions"])
                self.assertIn("keep_local", row["allowedDecisions"])

            self.resolve(tid, "keep_both")
            self.assertEqual(side.read_bytes(), b"existing sidecar")
            book = svc._get_ledger(aid)
            self.assertTrue((root / book.get_synced_item(tid, "r1")["relPath"]).exists())
            self.request("tasks/run", {"taskId": tid})
            self.assertTrue(svc.run_next_job_sync())
            self.assertEqual(svc.list_runs(task_id=tid, limit=1)[0]["status"], "succeeded")
            self.assertEqual(side.read_bytes(), b"existing sidecar")

    def test_missing_digest_gallery_retry_downloads_without_dropping_on_error(self):
        client = _MediaClient(photo_name="photo.jpg")
        client.photo_sha = "missing"
        with fixture._isolated_micloud_fixture(lambda *_: client) as (svc, _, data, aid):
            self.svc, self.app = svc, fixture.mcb_app.create_application(svc)
            payload = dict(name="相册", taskType="gallery", accountId=aid, selectedAlbumIds=["1"],
                           targetDir="/nas/pool0/u100/data/archive", dirPreset="album_flat", schedule="manual",
                           exifBackfillJpeg=False, xmpSidecar=False)
            tid, _ = self.start_rebuild(payload, "failed")
            book = svc._get_ledger(aid)
            failed = self.request("tasks/failed", taskId=tid)
            self.assertEqual((failed["conflictCount"], failed["ordinaryCount"]), (0, 1))
            self.assertEqual(failed["items"][0]["errorCode"], "REBUILD_SOURCE_METADATA_INCOMPLETE")

            # Restore digest, simulate unexpected execution error -> failed item must remain retryable.
            client.photo_sha = digest(JPEG)
            with mock.patch.object(client, "open_download_stream", side_effect=OSError("boom")):
                self.request("tasks/retry-failed", {"taskId": tid})
                self.assertTrue(svc.run_next_job_sync())
            self.assertEqual(svc.list_runs(task_id=tid, limit=1)[0]["status"], "failed")
            self.assertTrue(book.list_failed_items(tid))
            self.assertFalse((data / "archive/相机/photo.jpg").exists())

            # Retry again cleanly -> downloads exact bytes, clears failure, next sync is a no-op.
            self.request("tasks/retry-failed", {"taskId": tid})
            self.assertTrue(svc.run_next_job_sync())
            run = svc.list_runs(task_id=tid, limit=1)[0]
            self.assertEqual(run["status"], "succeeded", run)
            self.assertEqual(run["downloadedCount"], 1, run)
            self.assertEqual((data / "archive/相机/photo.jpg").read_bytes(), JPEG)
            self.assertEqual(book.list_failed_items(tid), [])
            self.assertIsNotNone(book.get_synced_item(tid, "a"))
            self.request("tasks/run", {"taskId": tid})
            self.assertTrue(svc.run_next_job_sync())
            self.assertEqual(svc.list_runs(task_id=tid, limit=1)[0]["downloadedCount"], 0)

    def test_recovered_media_retries_only_unfinished_companion_after_publish_failure(self):
        for kind, resume in (("gallery", "retry-failed"), ("gallery", "run"), ("recorder", "retry-failed")):
            client = _MediaClient()
            client.photo_sha, client.omit_recording_sha = "missing", True
            with self.subTest(kind=kind, resume=resume), fixture._isolated_micloud_fixture(lambda *_: client) as (svc, _, data, aid):
                self.svc, self.app = svc, fixture.mcb_app.create_application(svc)
                if kind == "gallery":
                    iid, rel, suffix, raw = "a", "相机/photo.jpg", ".xmp", JPEG
                    options = dict(selectedAlbumIds=["1"], dirPreset="album_flat", xmpSidecar=True, exifBackfillJpeg=True)
                else:
                    iid, rel, suffix, raw = "r1", "clip.mp3", ".json", MP3
                    options = dict(selectedCategories=["recorder"], dirPreset="flat", metadataSidecar=True, audioTagBackfillMp3=False)
                task = dict(name="重试伴随文件", taskType=kind, accountId=aid, schedule="manual",
                            targetDir="/nas/pool0/u100/data/archive", **options)
                tid, _ = self.start_rebuild(task, "failed")
                book = svc._get_ledger(aid)
                primary, side = data / "archive" / rel, data / "archive" / (rel + suffix)
                client.photo_sha, client.omit_recording_sha = digest(JPEG), False

                def publish(staged, target, *args, **kwargs):
                    if target == side:
                        raise OSError(errno.ENOSPC, "no space for companion")
                    return fixture.gallery._publish_verified_file(staged, target, *args, **kwargs)

                with mock.patch("rebuild._publish_verified_file", side_effect=publish):
                    self.request("tasks/retry-failed", {"taskId": tid})
                    run = self.wait_run(tid, "failed", "partial")
                self.assertFalse(side.exists())
                row = book.get_synced_item(tid, iid)
                self.assertEqual((row["relPath"], row["sha1"], row["diskSha1"]), (rel, digest(raw), digest(primary.read_bytes())))
                self.assertIsNone(book.get_rebuild_decision(tid, "sidecar:" + iid))
                failed = self.request("tasks/failed", taskId=tid)
                self.assertEqual((failed["ordinaryCount"], failed["conflictCount"], run["failedCount"]), (1, 0, 1))
                self.assertEqual((run["downloadedCount"], run["skippedCount"]), (0, 0))
                self.assertEqual(failed["items"][0]["fileName"], side.name)
                self.assertIn("伴随文件", failed["items"][0]["errorMessage"])
                stamp = primary.stat().st_mtime_ns, primary.stat().st_ino

                self.request("tasks/" + resume, {"taskId": tid})
                recovered = self.wait_run(tid, "succeeded")
                self.assertEqual((recovered["failedCount"], recovered["downloadedCount"], recovered["skippedCount"]), (0, 0, 1))
                self.assertEqual(book.list_failed_items(tid), [])
                self.assertEqual(client.downloads, ["mock://" + iid])
                self.assertEqual((primary.stat().st_mtime_ns, primary.stat().st_ino), stamp)
                self.assertIn(b"xmpmeta" if kind == "gallery" else digest(raw).encode(), side.read_bytes())
                side_row, = book.iter_rebuild_sidecars(tid)
                self.assertEqual((side_row["relPath"], side_row["diskSha1"]), (rel + suffix, digest(side.read_bytes())))

    def test_reclassified_recording_respects_local_only_owner_even_if_identical_or_missing(self):
        versions = {"same": MP3, "different": b"local version", "moved": None}
        for source, version, action in product(("recovered", "renamed", "kept_sidecar"), versions, ("keep_local", "keep_both")):
            contents = versions[version]
            client = _MediaClient(recording_name="old.mp3")
            client.omit_recording_sha = source != "renamed"
            with self.subTest(source=source, version=version, action=action), \
                    fixture._isolated_micloud_fixture(lambda *_: client) as (svc, _, data, aid):
                self.svc, self.app = svc, fixture.mcb_app.create_application(svc)
                root = data / "archive"
                root.mkdir()
                target = root / "reserved.mp3"
                target.write_bytes(contents or b"moved away later")
                if source == "renamed":
                    (root / "old.mp3").write_bytes(b"old local")
                if source == "kept_sidecar":
                    (root / "old.mp3.json").write_bytes(b"local sidecar")
                task = dict(name="录音", taskType="recorder", accountId=aid, schedule="manual",
                            targetDir="/nas/pool0/u100/data/archive", dirPreset="flat", selectedCategories=["recorder"],
                            metadataSidecar=source == "kept_sidecar", audioTagBackfillMp3=False)
                tid, _ = self.start_rebuild(task, "failed" if source == "recovered" else "partial")
                book = svc._get_ledger(aid)
                if source == "kept_sidecar":
                    self.resolve(tid, "keep_local")
                if contents is None:
                    target.rename(root / "moved.mp3")
                client.recording_name, client.omit_recording_sha = target.name, False
                if source != "renamed":
                    self.request("tasks/retry-failed", {"taskId": tid})
                else:
                    self.request("tasks/resolve-conflicts", {"taskId": tid, "defaultAction": "keep_cloud"})
                self.wait_run(tid, "failed", "partial")
                conflict, = self.conflicts(tid)
                self.assertEqual(conflict["relPath"], target.name)
                self.assertCountEqual(conflict["allowedDecisions"], ["keep_local", "keep_both"])
                self.assertIsNone(book.get_synced_item(tid, "r1"))
                self.assertFalse(client.downloads)
                self.request("tasks/resolve-conflicts", {"taskId": tid, "defaultAction": "keep_cloud"}, status=400)
                self.resolve(tid, action)
                self.request("tasks/run", {"taskId": tid})
                self.wait_run(tid, "succeeded")
                self.assertEqual(len(client.downloads), int(action == "keep_both"))
                self.assertEqual(book.list_failed_items(tid), [])
                self.assertTrue(book.is_rebuild_path_retained_by_other(tid, target.name, item_id="r1"))
                self.assertEqual(target.read_bytes() if target.exists() else None, contents)
                if source == "kept_sidecar":
                    self.assertEqual(list(root.glob("*.json")), [root / "old.mp3.json"])
                    self.assertEqual((root / "old.mp3.json").read_bytes(), b"local sidecar")
                    self.assertTrue(book.is_rebuild_path_retained(tid, "old.mp3.json"))
                row = book.get_synced_item(tid, "r1")
                if action == "keep_both":
                    self.assertNotEqual(row["relPath"], target.name)
                    self.assertEqual((root / row["relPath"]).read_bytes(), MP3)
                    self.assertEqual(book.get_rebuild_decision(tid, "r1")["actualPath"], row["relPath"])
                else:
                    self.assertIsNone(row)
                    self.assertEqual(book.get_rebuild_decision(tid, "r1")["action"], "keep_local")

    def test_duplicate_recording_disambiguation_keeps_local_until_real_rename(self):
        class _TwoRecClient(_MediaClient):
            def __init__(self):
                super().__init__(recording_name="clip.mp3")
                self.second_name = "clip.mp3"
                self.audio2 = b"\xff\xfb\x90\x64" + b"second-rec" * 5000

            def get_json(self, url, **kwargs):
                path, _, query = url.partition("?")
                q = urllib.parse.parse_qs(query)
                if path == "/sfs/ns/recorder/dir/0/list":
                    return 200, {"code": 0, "data": {"list": [
                        {"id": "r1", "name": "clip.mp3_10_0_1700000000000_1700000000001",
                         "size": len(self.audio), "sha1": digest(self.audio)},
                        {"id": "r2", "name": self.second_name + "_10_0_1700000000000_1700000000001",
                         "size": len(self.audio2), "sha1": digest(self.audio2)},
                    ]}}
                if "storage" in path and (q.get("id", [""])[0] == "r2" or "/r2/" in path or path.endswith("/r2")):
                    return 200, {"code": 0, "data": {"kss": {"blocks": [
                        {"size": len(self.audio2), "sha1": digest(self.audio2), "urls": ["mock://r2"]},
                    ]}}}
                return super().get_json(url, **kwargs)

            def open_download_stream(self, url, **kwargs):
                if url == "mock://r2":
                    self.downloads.append(url)
                    return io.BytesIO(self.audio2)
                return super().open_download_stream(url, **kwargs)

        client = _TwoRecClient()
        with fixture._isolated_micloud_fixture(lambda *_: client) as (svc, _, data, aid):
            self.svc, self.app = svc, fixture.mcb_app.create_application(svc)
            root = data / "archive"
            root.mkdir()
            (root / "clip_r2.mp3").write_bytes(b"local disambiguated")
            payload = dict(name="录音", taskType="recorder", accountId=aid, selectedCategories=["recorder"],
                           targetDir="/nas/pool0/u100/data/archive", dirPreset="flat", schedule="manual",
                           audioTagBackfillMp3=False, metadataSidecar=False)
            tid = self.rebuild(payload, "keep_local")
            book = svc._get_ledger(aid)
            self.assertEqual(book.get_rebuild_decision(tid, "r2")["action"], "keep_local")
            client.downloads.clear()

            # Unchanged cloud name with disambiguated local path must NOT be treated as a rename.
            self.request("tasks/run", {"taskId": tid})
            self.assertTrue(svc.run_next_job_sync())
            self.assertEqual(svc.list_runs(task_id=tid, limit=1)[0]["status"], "succeeded")
            self.assertEqual(client.downloads, [])
            self.assertEqual(book.get_rebuild_decision(tid, "r2")["action"], "keep_local")
            self.assertEqual((root / "clip_r2.mp3").read_bytes(), b"local disambiguated")
            self.assertEqual(sorted(p.name for p in root.glob("*.mp3")), ["clip.mp3", "clip_r2.mp3"])

            # A genuine cloud rename DOES sync the new file while preserving clip_r2.mp3.
            client.second_name = "clip_new.mp3"
            self.request("tasks/run", {"taskId": tid})
            self.assertTrue(svc.run_next_job_sync())
            run = svc.list_runs(task_id=tid, limit=1)[0]
            self.assertEqual(run["status"], "succeeded", (run, book.list_failed_items(tid)))
            self.assertEqual((root / "clip_r2.mp3").read_bytes(), b"local disambiguated")
            self.assertEqual((root / "clip_new.mp3").read_bytes(), client.audio2)
            self.assertTrue(book.is_rebuild_path_retained(tid, "clip_r2.mp3"))

    def test_media_and_recorder_rebuilds_direct_stage_and_skip_inspect_unless_backfill_modifies(self):
        import sys
        cases = (
            ("gallery_unmodified", "gallery", "a", False, JPEG, "相机/photo.jpg"),
            ("recorder_unmodified", "recorder", "r1", False, MP3, "clip.mp3"),
            ("gallery_exif_modified", "gallery", "a", True, JPEG, "相机/photo.jpg"),
            ("recorder_id3_modified", "recorder", "r1", True, MP3, "clip.mp3"),
        )
        for label, kind, iid, backfill, raw_bytes, rel_path in cases:
            with self.subTest(label=label):
                client = _MediaClient()
                with fixture._isolated_micloud_fixture(lambda *_: client) as (svc, _, data, aid):
                    self.svc, self.app = svc, fixture.mcb_app.create_application(svc)
                    if kind == "gallery":
                        payload = dict(
                            name=label, taskType="gallery", accountId=aid, selectedAlbumIds=["1"],
                            targetDir="/nas/pool0/u100/data/archive", dirPreset="album_flat",
                            exifBackfillJpeg=backfill, xmpSidecar=False, schedule="manual",
                        )
                    else:
                        payload = dict(
                            name=label, taskType="recorder", accountId=aid, selectedCategories=["recorder"],
                            targetDir="/nas/pool0/u100/data/archive", dirPreset="flat",
                            audioTagBackfillMp3=backfill, metadataSidecar=False, schedule="manual",
                        )
                    real_sha1 = hashlib.sha1
                    full_sha1_passes = 0

                    class _TrackedSha1:
                        def __init__(self, initial=b""):
                            self._h = real_sha1(initial)
                            self._bytes = len(initial)
                            self._counted = False
                        def update(self, chunk):
                            self._h.update(chunk)
                            self._bytes += len(chunk)
                            if not self._counted and self._bytes >= len(raw_bytes):
                                nonlocal full_sha1_passes
                                full_sha1_passes += 1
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

                    provider_mod = sys.modules[fixture.service.TaskRebuildProvider.__module__]
                    rebuild_globals = provider_mod.apply_validated_root.__globals__
                    media_src_mod = sys.modules[fixture.service.media_rebuild_source.__module__]
                    kss_globals = media_src_mod.download_and_decrypt_item.__globals__

                    write_mock = mock.Mock(wraps=kss_globals["_open_staging_write"])
                    stream_mock = mock.Mock(wraps=rebuild_globals["_stream_to_staging"])
                    inspect_mock = mock.Mock(wraps=rebuild_globals["_inspect"])
                    with mock.patch.dict(kss_globals, {"_open_staging_write": write_mock}), \
                         mock.patch.dict(rebuild_globals, {"_stream_to_staging": stream_mock, "_inspect": inspect_mock}), \
                         mock.patch.object(kss_globals["hashlib"], "sha1", side_effect=_TrackedSha1), \
                         mock.patch.object(svc.sandbox, "assert_pool_space_available", side_effect=tracked_space):
                        tid, _ = self.start_rebuild(payload, "succeeded")

                    out_path = data / "archive" / rel_path
                    disk_bytes = out_path.read_bytes()
                    row = svc._get_ledger(aid).get_synced_item(tid, iid)
                    self.assertEqual(row["sha1"], digest(raw_bytes))
                    self.assertEqual(row["diskSha1"], digest(disk_bytes))
                    self.assertEqual(row["sizeBytes"], len(disk_bytes))
                    self.assertEqual(stream_mock.call_count, 0)
                    self.assertEqual(write_mock.call_count, 1)
                    self.assertEqual(space_requests, [len(raw_bytes)])
                    self.assertFalse(svc.sandbox.pool_staging_dir("micloudbackup/rebuild").exists())
                    self.assertFalse((out_path.parent / kss_globals["TEMP_STAGING_DIR_NAME"]).exists())
                    if backfill:
                        self.assertNotEqual(disk_bytes, raw_bytes)
                        self.assertEqual(inspect_mock.call_count, 1)
                    else:
                        self.assertEqual(disk_bytes, raw_bytes)
                        self.assertEqual(inspect_mock.call_count, 0)
                        self.assertEqual(full_sha1_passes, 1)

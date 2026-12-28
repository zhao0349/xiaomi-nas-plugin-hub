"""Media provider regressions using synthetic cloud pages and a temporary owner pool."""
from __future__ import annotations

import hashlib
import io
import threading
import unittest
import urllib.parse

from tests import test_micloudbackup_backend as fixture
from tests.test_micloudbackup_rebuild_production_flow import RebuildWsgiMixin

def digest(data):
    return hashlib.sha1(data).hexdigest()


JPEG = bytes.fromhex("ffd8ffe000104a46494600010100000100010000ffda0002ffd9")
MP3 = b"\xff\xfb\x90\x64" + b"recording" * 10000


class _MediaClient:
    def __init__(self):
        self.fail_page = False
        self.downloads = []

    def get_json(self, url, **kwargs):
        path, _, query = url.partition("?")
        q = urllib.parse.parse_qs(query)
        if path == "/gallery/user/album/list":
            album_ids = ["s1"] if q["isShared"] == ["true"] else ["1", "1000"]
            payload = {"albums": [{"albumId": a, "name": a} for a in album_ids], "isLastPage": True}
        elif path == "/gallery/allitems" or path.endswith("/images"):
            aid = q.get("groupId", ["s1"])[0]
            item = dict(fileName="photo.jpg", size=len(JPEG), sha1=digest(JPEG),
                        mimeType="image/jpeg", dateTaken=1700000000000)
            if aid == "s1":
                payload = {"content": [dict(item, sharedGalleryId="s")], "lastPage": True}
            elif aid == "1000":
                payload = {"content": [dict(item, id="p")], "lastPage": True}
            elif q["tag"] == ["0"]:
                payload = {"content": [dict(item, id="a"), dict(item, id="gone")],
                           "lastPage": False, "syncTag": "p2"}
            else:
                payload = {"content": [{"id": "gone", "status": "deleted"}], "lastPage": not self.fail_page, "syncTag": "p2"}
        elif path == "/sfs/ns/recorder/dir/0/list":
            payload = {"list": [{"id": "r1", "name": "clip.mp3_10_0_1700000000000_1700000000001",
                                 "size": len(MP3), "sha1": digest(MP3)}]}
        elif "storage" in path:
            iid = q.get("id", ["r1"])[0]
            content = MP3 if iid == "r1" else JPEG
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
        return Chunked(MP3 if url == "mock://r1" else JPEG)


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

    def test_gallery_http_preview_confirm_preserves_original_and_commits_companion_copy(self):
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
            payload = dict(name="相册重建", taskType="gallery", accountId=aid, selectedAlbumIds=["1"],
                           targetDir="/nas/pool0/u100/data/archive", dirPreset="album_flat",
                           exifBackfillJpeg=True, xmpSidecar=True, schedule="manual",
                           includePrivateAlbum=True, privateAlbumConfirmed=True, privateFolderName="vault")
            self.svc = svc
            self.app = fixture.mcb_app.create_application(svc)
            pid = self.request("tasks/rebuild/preview", {"task": payload})["previewId"]
            ready = self.wait(pid, "ready")
            self.assertEqual(ready["state"], "ready", ready)
            self.assertFalse(client.downloads)
            matches = [e for e in ready["entries"] if e["private"] and e["relPath"] == "photo.jpg"]
            self.assertEqual([e["status"] for e in matches], ["identical"])
            self.assertFalse(any(e["relPath"].startswith(".vault/") for e in ready["entries"] if not e["private"]))
            self.request("tasks/rebuild/confirm", {"previewId": pid, "decisions": {"*": "keep_both"}})
            result = self.wait(pid, "completed")
            self.assertEqual(result["state"], "completed", result)
            self.assertEqual(original.read_bytes(), b"local photo")
            self.assertEqual(side.read_bytes(), b"local metadata")
            self.assertEqual(private.read_bytes(), JPEG)
            self.assertEqual(client.downloads, ["mock://a"])
            private_row = svc._get_ledger(aid).get_synced_item(result["taskId"], "p")
            self.assertEqual(private_row["relPath"], "/nas/pool0/u100/data/archive/.vault/photo.jpg")
            row = svc._get_ledger(aid).get_synced_item(result["taskId"], "a")
            copy = data / "archive" / row["relPath"]
            self.assertNotEqual(original, copy)
            self.assertIn(b"Exif\0\0", copy.read_bytes())
            self.assertEqual(row["diskSha1"], digest(copy.read_bytes()))
            self.assertEqual(row["sha1"], digest(JPEG))
            self.assertEqual(int(copy.stat().st_mtime), 1700000000)
            self.assertIn(b"xmpmeta", copy.with_name(copy.name + ".xmp").read_bytes())

            # Page one contains an older add; the strict final page removed
            # that ID. The next ordinary run must not resurrect its file.
            self.assertEqual(svc._get_ledger(aid).get_cursor(result["taskId"], "1"), "p2")
            self.request("tasks/run", {"taskId": result["taskId"]})
            self.assertTrue(svc.run_next_job_sync())
            run = svc.list_runs(task_id=result["taskId"], limit=1)[0]
            self.assertEqual(run["status"], "succeeded", run)
            self.assertEqual(run["downloadedCount"], 0, run)
            self.assertEqual(client.downloads, ["mock://a"])
            self.assertEqual(original.read_bytes(), b"local photo")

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

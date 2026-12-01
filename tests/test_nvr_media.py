import io
from datetime import datetime, timedelta, timezone
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfoNotFoundError

from hub.security import DataPoolSandbox, SecurityBoundaryError
from hub.services.nvr_media import CHUNK, NvrMedia, _audio_metadata


class Response:
    def __init__(self, method="GET", headers=None):
        self.command = method
        self.headers = headers or {}
        self.sent = {}
        self.wfile = io.BytesIO()
        self.writes = []
        self.wfile.write = self._write

    def _write(self, data):
        self.writes.append(len(data))
        return io.BytesIO.write(self.wfile, data)

    def send_response(self, status):
        self.status = status

    def send_header(self, name, value):
        self.sent[name] = value

    def end_headers(self):
        pass


class RecordingIndex:
    def __init__(self, work):
        self.lock = threading.RLock()
        self.state_dir = work
        self.device_time_zone = "UTC"
        self.sandbox = DataPoolSandbox(work / "pool", "100")
        self.directory = self.sandbox.data_root / "Cameras"
        self.directory.mkdir(parents=True)
        self.database_path = work / "nvr.db"
        self.db = sqlite3.connect(self.database_path)
        self.db.execute("CREATE TABLE recordings(id TEXT PRIMARY KEY,camera_id TEXT,file_path TEXT,format TEXT,"
                        "started_at TEXT,ended_at TEXT,duration REAL,file_size INTEGER)")

    def camera(self, cam):
        if cam == "cam":
            return {"enabled": True, "audioEnabled": True, "subUrlMasked": "rtsp://camera.test/sub"}
        raise SecurityBoundaryError("CAMERA_NOT_FOUND", "unknown", 404)

    def recording_root(self):
        return self.directory

    def running(self):
        return True

    def add(self, rid, file, *, cam="cam", start="2026-01-01 00:00:00", end="2026-01-01 00:00:30"):
        self.db.execute("INSERT INTO recordings VALUES(?,?,?,?,?,?,?,?)",
                        (rid, cam, str(file), "h264", start, end, 30.0, file.stat().st_size))
        self.db.commit()


class NvrMediaTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.engine = RecordingIndex(Path(tmp.name))
        self.addCleanup(self.engine.db.close)
        self.media = NvrMedia(self.engine, self.engine.sandbox)
        self.addCleanup(self.media.close)
        cam_dir = self.engine.directory / "cam"
        cam_dir.mkdir()
        self.src = cam_dir / "录像.mp4"
        self.data = bytes(range(256)) * 600
        self.src.write_bytes(self.data)
        self.engine.add("first", self.src)

    def test_original_file_ranges_browser_and_official_download(self):
        meta = self.media.prepare_download({"recordingId": "first", "mode": "original"})
        self.assertEqual(meta["fileServicePath"], "/pool0/data/Cameras/cam/录像.mp4")
        self.assertEqual(meta["size"], len(self.data))
        path = "/media/recordings/first/file"
        result = Response()
        self.media.serve(result, path, {"download": "1"})
        self.assertEqual(result.wfile.getvalue(), self.data)
        self.assertEqual(max(result.writes), CHUNK)
        self.assertIn("attachment;", result.sent["Content-Disposition"])
        for value, span in [("bytes=3-5", (3,5)), ("bytes=-17", (len(self.data)-17,len(self.data)-1)),
                            ("bytes=0-9999999", (0,len(self.data)-1))]:
            result = Response(headers={"Range": value})
            self.media.serve(result, path, {})
            self.assertEqual(result.status, 206)
            self.assertEqual(result.sent["Content-Range"], f"bytes {span[0]}-{span[1]}/{len(self.data)}")
            self.assertEqual(result.wfile.getvalue(), self.data[span[0]:span[1]+1])
        result = Response("HEAD", {"Range": "bytes=10-"})
        self.media.serve(result, path, {})
        self.assertEqual(result.status, 206)
        self.assertEqual(result.sent["Content-Length"], str(len(self.data)-10))
        self.assertEqual(result.writes, [])
        for value in ("bytes=9999999-", "bytes=10-2", "bytes=-0", "bytes=0-1,4-5"):
            result = Response(headers={"Range": value})
            self.media.serve(result, path, {})
            self.assertEqual(result.status, 416)
            self.assertEqual(result.sent["Content-Range"], f"bytes */{len(self.data)}")

    def test_rejects_deleted_camera_wrong_camera_unfinished_and_external_files(self):
        self.engine.add("orphan", self.src, cam="removed")
        self.engine.add("open", self.src, end=None)
        outside = self.engine.sandbox.data_root / "other.mp4"
        outside.write_bytes(b"owner file")
        self.engine.add("foreign", outside)
        other_cam = self.engine.directory / "camera2"
        other_cam.mkdir()
        other_file = other_cam / "another.mp4"
        other_file.write_bytes(b"other camera")
        self.engine.add("misindexed", other_file)
        for rid in ("orphan", "open", "foreign", "missing", "misindexed"):
            with self.assertRaises(SecurityBoundaryError) as error:
                self.media.prepare_download({"recordingId": rid, "mode":"original"})
            self.assertEqual(error.exception.status, 403)
        with self.assertRaises(SecurityBoundaryError):
            self.media.prepare_download({"recordingId": "first", "mode":"original", "path":str(outside)})
        with self.assertRaises(SecurityBoundaryError):
            self.media.serve(Response(), "/media/vod/different/first/init.mp4", {})

    def test_legacy_media_routes_reject_unbounded_conversion_before_preparing(self):
        self.engine.add("long", self.src, start="2026-01-10 00:00:00", end="2026-01-10 00:20:00")
        with patch.object(self.media.renditions, "export", side_effect=AssertionError("unbounded export")), \
             patch.object(self.media.renditions, "vod", side_effect=AssertionError("unbounded playback")), \
             patch.object(self.media, "_fetch_playlist", side_effect=AssertionError("unbounded manifest")):
            self.assertEqual(self.media.prepare_download({"recordingId":"long", "mode":"original"})["size"], len(self.data))
            with self.assertRaises(SecurityBoundaryError) as error:
                self.media.prepare_download({"recordingId":"long", "mode":"compat_aac"})
            self.assertEqual(error.exception.code, "NVR_INVALID_RANGE")
            with self.assertRaises(SecurityBoundaryError):
                self.media.serve(Response(), "/media/vod/cam/playlist.m3u8", {"recordingId":"long"})
            with self.assertRaises(SecurityBoundaryError):
                self.media.serve(Response(), "/media/vod/cam/playlist.m3u8",
                                 {"from":"2026-01-01T00:00:00Z", "to":"2026-01-02T00:00:00Z"})

    def test_index_overlaps_first_window_pages_and_leaves_real_gaps(self):
        for n in range(204):
            self.engine.add(f"tie{n:03}", self.src, start="2026-01-02 22:00:00", end="2026-01-02 22:01:00")
        self.engine.add("later", self.src, start="2026-01-04 00:00:01", end="2026-01-04 00:00:05")
        query = {"cameraId":"cam", "from":"2026-01-01T00:00:20Z", "to":"2026-01-02T23:00:00Z", "limit":"200"}
        timeline = self.media.timeline(query)
        self.assertEqual(len(timeline["segments"]), 200)
        self.assertEqual(timeline["totalRecordings"], 205)
        self.assertEqual(timeline["segments"][0]["id"], "first")
        self.assertTrue(timeline["hasMore"])
        page = self.media.timeline({**query, "cursor":timeline["nextCursor"]})
        self.assertEqual(self.media.timeline({**query, "seq": timeline["nextCursor"]}), page)
        self.assertEqual([item["id"] for item in page["segments"]], [f"tie{n:03}" for n in range(199, 204)])
        self.assertFalse(page["hasMore"])
        self.assertIsNone(page["nextCursor"])
        self.assertEqual(page["coverage"], timeline["coverage"])
        self.assertEqual(timeline["gaps"], [
            {"startTime":"2026-01-01T00:00:30Z","endTime":"2026-01-02T22:00:00Z"},
            {"startTime":"2026-01-02T22:01:00Z","endTime":"2026-01-02T23:00:00Z"}])
        with self.assertRaises(SecurityBoundaryError):
            self.media.timeline({**query,"to":"2026-01-04T00:00:05Z"})
        with self.assertRaises(SecurityBoundaryError):
            self.media.timeline({**query,"to":"2026-01-02T23:00:01Z","cursor":timeline["nextCursor"]})
        rows = list(self.media._rows("cam", datetime(2026,1,1,0,0,20,tzinfo=timezone.utc),
                                    datetime(2026,1,4,0,0,5,tzinfo=timezone.utc)))
        self.assertEqual(len(rows), 206)
        self.assertEqual(rows[-1]["id"], "later")

    def test_history_bounds_cross_day_gaps_locate_and_filtered_pages(self):
        self.engine.device_time_zone = "Asia/Shanghai"
        self.engine.add("midnight", self.src, start="2026-01-01 15:59:50", end="2026-01-01 16:00:10")
        self.engine.add("overlap", self.src, start="2026-01-01 16:00:09.5", end="2026-01-01 16:00:30")
        self.engine.add("next", self.src, start="2026-01-01 16:00:31", end="2026-01-01 16:01:01")
        for index in range(21):
            self.engine.add(f"tie{index:02}", self.src, start="2026-01-01 17:30:01", end="2026-01-01 17:30:25")
        h = self.media.history
        cam = {"cameraId": "cam"}
        with patch.object(self.media, "_path", side_effect=AssertionError("opened original while browsing")):
            bounds = h.bounds(cam)
            self.assertEqual((bounds["firstStart"], bounds["lastEnd"]), ("2026-01-01T00:00:00Z", "2026-01-01T17:30:25Z"))
            view = h.coverage({**cam, "from": "2026-01-01T15:59:55Z", "to": "2026-01-01T16:00:45Z"})
            self.assertEqual(view["coverage"], [
                {"startTime": "2026-01-01T15:59:55Z", "endTime": "2026-01-01T16:00:30Z"},
                {"startTime": "2026-01-01T16:00:31Z", "endTime": "2026-01-01T16:00:45Z"}])
            for key, at, expected in [("at", "16:00:09.6", "overlap"), ("from", "16:00:30", "next"),
                                      ("at", "16:01:01", "tie00")]:
                self.assertEqual(h.locate({**cam, key: "2026-01-01T" + at + "Z"})["segment"]["id"], expected)
            self.assertIsNone(h.locate({**cam, "at": "2026-01-02T00:00:00Z"})["segment"])
            day = {**cam, "date": "2026-01-02"}
            whole = h.list(day)
            self.assertEqual((whole["total"], whole["totalPages"], len(whole["segments"])), (23, 2, 20))
            self.assertEqual((whole["from"], whole["to"]), ("2026-01-02T00:00:00+08:00", "2026-01-03T00:00:00+08:00"))
            selected = h.list({**day, "page": "2", "pageSize": "20", "hour": "01", "minute": "30"})
            self.assertEqual(selected, h.list({**day, "seq": "2,20,01,30"}))
            self.assertEqual((selected["total"], [r["id"] for r in selected["segments"]]), (21, ["tie20"]))
            for fields in ({"minute": "2"}, {"hour": "24"}, {"pageSize": "10"}, {"page": "0"}):
                with self.assertRaises(SecurityBoundaryError):
                    h.list({**day, **fields})

    def test_forget_requires_single_confirmation_and_preserves_untracked_original(self):
        # The eight-column browsing fixture predates the upstream archive flag.
        self.engine.db.execute("ALTER TABLE recordings ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")
        self.engine.db.commit()
        h = self.media.history
        cam = {"cameraId": "cam"}
        body = {**cam, "recordingId": "first"}
        with patch.object(self.engine, "running", return_value=False):
            for export in (False, True):
                with self.assertRaises(SecurityBoundaryError) as failure:
                    self.media.preparations.prepare({**cam, "from":"2026-01-01T00:00:00Z", "to":"2026-01-01T00:00:30Z"}, export=export)
                self.assertEqual(failure.exception.code, "STREAM_UNAVAILABLE")
            confirmation = {"confirmationId": h.request(body, "session")["confirmationId"]}
            with self.assertRaises(SecurityBoundaryError):
                h.confirm(confirmation, "another-session")
            response = Response()
            self.media.serve(response, "/media/recordings/first/file", {})
            self.assertEqual(response.wfile.getvalue(), self.data)
            record = self.media._record("first")
            self.assertTrue(h.confirm(confirmation, "session")["deleted"])
            with self.assertRaises(SecurityBoundaryError):
                h.confirm(confirmation, "session")
        # Model the upstream recovery insert and retention database deletion.
        with self.engine.db:
            self.engine.db.execute("INSERT INTO recordings SELECT 'rescanned',camera_id,file_path,'h264',started_at,"
                                   "ended_at,duration,file_size,0 FROM recordings WHERE id='first'")
            self.engine.db.execute("UPDATE recordings SET format='h264' WHERE id='first'")
        with self.assertRaises(sqlite3.IntegrityError), self.engine.db:
            self.engine.db.execute("DELETE FROM recordings WHERE id='first'")
        restarted = NvrMedia(self.engine, self.engine.sandbox)
        self.addCleanup(restarted.close)
        self.assertIsNone(restarted.history.bounds(cam)["firstStart"])
        self.assertEqual(restarted.history.list({**cam, "date": "2026-01-01"})["total"], 0)
        for operation in (lambda: restarted.history.require_tracked([record]),
                          lambda: restarted.prepare_download({"recordingId": "first", "mode": "original"})):
            with self.assertRaises(SecurityBoundaryError):
                operation()
        self.assertEqual(self.src.read_bytes(), self.data)

    def test_full_day_browsing_uses_only_index_with_bounded_details(self):
        self.engine.db.execute("DELETE FROM recordings")
        start = datetime(2026, 1, 1)
        rows = [(f"clip{n:04}", "cam", str(self.src), "h264",
                 str(start + timedelta(seconds=n*30)), str(start + timedelta(seconds=(n+1)*30)),
                 30.0, len(self.data)) for n in range(2880)]
        self.engine.db.executemany("INSERT INTO recordings VALUES(?,?,?,?,?,?,?,?)", rows)
        self.engine.db.commit()
        # File presence/codec is intentionally deferred to real playback. Even
        # an externally removed recording must not turn browsing into a scan.
        self.src.unlink()
        with patch.object(self.media, "_path", side_effect=AssertionError("list opened media")), \
             patch("hub.services.nvr_media._audio_metadata", side_effect=AssertionError("list parsed audio")), \
             patch.object(self.media.renditions, "vod", side_effect=AssertionError("list prepared media")), \
             patch.object(self.engine, "recording_root", wraps=self.engine.recording_root) as root:
            self.assertEqual(self.media.days({"cameraId":"cam", "month":"2026-01"})["days"], ["2026-01-01"])
            self.assertEqual(root.call_count, 1)
            root.reset_mock()
            result = self.media.timeline({"cameraId":"cam", "from":"2026-01-01T00:00:00Z", "to":"2026-01-02T00:00:00Z"})
            self.assertEqual(root.call_count, 1)
            self.assertEqual(len(result["segments"]), 100)
            self.assertEqual(result["totalRecordings"], 2880)
            self.assertEqual(result["coverage"], [{"startTime":"2026-01-01T00:00:00Z", "endTime":"2026-01-02T00:00:00Z"}])
            self.assertEqual(result["gaps"], [])
            self.assertTrue(result["hasMore"])
            self.assertTrue(all(not row["audioKnown"] and row["audioCodec"] is None for row in result["segments"]))
        with self.assertRaises(SecurityBoundaryError):
            self.media.prepare_download({"recordingId":"clip0000", "mode":"original"})

    def test_calendar_and_coverage_follow_device_timezone_and_registered_archive(self):
        self.engine.device_time_zone = "Asia/Shanghai"
        archive = self.engine.directory / "01-门口"
        archive.mkdir()
        clip = archive / "2026-01-01_23-59-50至2026-01-02_00-00-10_01-门口.mp4"
        clip.write_bytes(self.data)
        self.engine.recording_directories = lambda cam: ("cam", "01-门口") if cam == "cam" else ()
        self.engine.add("midnight", clip, start="2026-01-01 15:59:50", end="2026-01-01 16:00:10")
        # A stale index path from another library is not exposed in summaries.
        other = self.engine.sandbox.data_root / "Other" / "cam"
        other.mkdir(parents=True)
        foreign = other / "foreign.mp4"
        foreign.write_bytes(self.data)
        self.engine.add("foreign", foreign, start="2026-01-03 15:59:50", end="2026-01-03 16:00:10")
        days = self.media.days({"cameraId":"cam", "month":"2026-01"})
        self.assertEqual(days["days"], ["2026-01-01", "2026-01-02"])
        self.assertEqual(days["deviceTimeZone"], "Asia/Shanghai")
        timeline = self.media.timeline({"cameraId":"cam", "date":"2026-01-02"})
        self.assertEqual(timeline["from"], "2026-01-01T16:00:00Z")
        self.assertEqual(timeline["to"], "2026-01-02T16:00:00Z")
        self.assertEqual(timeline["coverage"], [{"startTime":"2026-01-01T16:00:00Z", "endTime":"2026-01-01T16:00:10Z"}])
        self.assertEqual(timeline["segments"][0]["id"], "midnight")
        self.assertEqual(timeline["deviceUtcOffsetMinutes"], 480)
        self.assertIn("01-门口/", self.media.prepare_download({"recordingId":"midnight", "mode":"original"})["fileServicePath"])
        with self.assertRaises(SecurityBoundaryError):
            self.media.prepare_download({"recordingId":"foreign", "mode":"original"})

    def test_fixed_offset_calendar_without_installed_zoneinfo(self):
        self.engine.db.execute("DELETE FROM recordings")
        self.engine.add("midnight", self.src, start="2025-12-31 15:59:50", end="2025-12-31 16:00:10")
        self.engine.device_time_zone = "Etc/GMT-8"
        with patch("hub.services.nvr_media.ZoneInfo", side_effect=ZoneInfoNotFoundError("no tzdata")):
            previous = self.media.days({"cameraId":"cam", "month":"2025-12"})
            following = self.media.days({"cameraId":"cam", "month":"2026-01"})
            self.assertEqual(previous["days"], ["2025-12-31"])
            self.assertEqual(following["days"], ["2026-01-01"])
            self.assertEqual(following["deviceTimeZone"], "Etc/GMT-8")
            self.assertEqual(following["deviceUtcOffsetMinutes"], 480)
            timeline = self.media.timeline({"cameraId":"cam", "date":"2026-01-01"})
            self.assertEqual(timeline["from"], "2025-12-31T16:00:00Z")
            self.assertEqual(timeline["to"], "2026-01-01T16:00:00Z")
            self.assertEqual(timeline["coverage"], [{"startTime":"2025-12-31T16:00:00Z", "endTime":"2025-12-31T16:00:10Z"}])
            for name, offset in (("UTC", 0), ("Etc/GMT+5", -300)):
                self.engine.device_time_zone = name
                info = self.media._calendar_info()
                self.assertEqual(info["deviceTimeZone"], name)
                self.assertEqual(info["deviceUtcOffsetMinutes"], offset)
            self.engine.device_time_zone = "America/New_York"
            with self.assertRaises(SecurityBoundaryError) as failure:
                self.media.days({"cameraId":"cam", "month":"2026-01"})
            self.assertEqual(failure.exception.code, "NVR_INVALID_TIMEZONE")

    def test_live_and_vod_rewrite_maps_and_assets_to_relative_gateway_paths(self):
        live = "#EXTM3U\n#EXT-X-MAP:URI=\"/api/cameras/cam/stream/sub/init.mp4\"\nseg17.m4s\n"
        result = Response()
        with patch.object(self.media, "_fetch_playlist", return_value=live) as upstream:
            self.media.serve(result, "/media/live/cam/hls/index.m3u8", {"quality": "sub", "audio": "none"})
            upstream.assert_called_once_with("/api/cameras/cam/stream/sub/index.m3u8")
        self.assertIn(b'URI="init.mp4?quality=sub&audio=none"', result.wfile.getvalue())
        self.assertIn(b"seg17.m4s?quality=sub&audio=none", result.wfile.getvalue())
        prefix = "/api/cameras/cam/playback/first/"
        vod = f'#EXTM3U\n#EXT-X-MAP:URI="{prefix}init.mp4"\n#EXTINF:4.0,\n{prefix}f0-17.m4s\n#EXT-X-ENDLIST\n'
        result = Response()
        with patch.object(self.media, "_fetch_playlist", return_value=vod):
            self.media.serve(result, "/media/vod/cam/playlist.m3u8",
                             {"from":"2026-01-01T00:00:10Z", "to":"2026-01-01T00:00:20Z"})
        self.assertIn(b'URI="first/init.mp4"', result.wfile.getvalue())
        self.assertIn(b"first/f0-17.m4s", result.wfile.getvalue())
        self.assertNotIn(b"/api/", result.wfile.getvalue())

        self.engine.add("overlap", self.src, start="2026-01-01 00:00:03", end="2026-01-01 00:00:15")
        timeline = self.media.timeline({"cameraId": "cam", "from": "2026-01-01T00:00:10Z",
                                        "to": "2026-01-01T00:00:20Z"})
        selected = urlsplit(timeline["segments"][1]["aacHlsUrl"])
        result = Response()
        with patch.object(self.media, "_fetch_playlist", return_value=vod.replace("/first/", "/overlap/")):
            self.media.serve(result, "/" + selected.path, parse_qs(selected.query))
        self.assertIn(b"overlap/f0-17.m4s", result.wfile.getvalue())
        self.assertNotIn(b"first/", result.wfile.getvalue())

    @unittest.skipUnless(shutil.which("ffmpeg"), "local FFmpeg required for real audio conversion")
    def test_g711_source_converts_to_real_aac_hls_and_export(self):
        ffmpeg = shutil.which("ffmpeg")
        clip = self.src.parent / "g711.mp4"
        subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", "color=size=128x96:rate=10",
                        "-f", "lavfi", "-i", "sine=frequency=400:sample_rate=8000", "-t", "1",
                        "-c:v", "libx264", "-c:a", "pcm_alaw", "-f", "mov", str(clip)], check=True)
        self.engine.add("g711", clip, start="2026-01-05 00:00:00", end="2026-01-05 00:00:01")
        source_bytes = clip.read_bytes()
        self.assertEqual(_audio_metadata(clip, len(source_bytes), clip.stat().st_mtime_ns)[0], "pcm_alaw")
        with patch("hub.services.nvr_renditions.FFMPEG", ffmpeg):
            result = Response()
            self.media.serve(result, "/media/vod/cam/playlist.m3u8",
                             {"from":"2026-01-05T00:00:00Z", "to":"2026-01-05T00:00:01Z"})
            self.assertIn(b'g711/aac-seg0.m4s', result.wfile.getvalue())
            fragment = Response()
            self.media.serve(fragment, "/media/vod/cam/g711/aac-seg0.m4s", {})
            self.assertIn(b"moof", fragment.wfile.getvalue())
            meta = self.media.prepare_download({"recordingId": "g711", "mode": "compat_aac"})
            self.assertTrue(meta["fileServicePath"].startswith("/pool0/data/Cameras/NVR-Exports/"))
            output = self.engine.sandbox.data_root / meta["fileServicePath"][len("/pool0/data/"):]
            self.assertEqual(_audio_metadata(output, output.stat().st_size, output.stat().st_mtime_ns)[0], "aac")
            self.assertEqual(source_bytes, clip.read_bytes())

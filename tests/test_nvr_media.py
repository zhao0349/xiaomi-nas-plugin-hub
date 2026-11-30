import io
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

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
        self.state_dir = work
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

    def test_index_overlaps_first_window_pages_and_leaves_real_gaps(self):
        for n in range(204):
            self.engine.add(f"tie{n:03}", self.src, start="2026-01-02 22:00:00", end="2026-01-02 22:01:00")
        self.engine.add("later", self.src, start="2026-01-04 00:00:01", end="2026-01-04 00:00:05")
        timeline = self.media.timeline({"cameraId":"cam", "from":"2026-01-01T00:00:20Z", "to":"2026-01-04T00:00:05Z"})
        self.assertEqual(len(timeline["segments"]), 206)
        self.assertEqual(timeline["segments"][0]["id"], "first")
        self.assertEqual(timeline["segments"][-1]["id"], "later")
        self.assertEqual(timeline["gaps"], [
            {"startTime":"2026-01-01T00:00:30Z","endTime":"2026-01-02T22:00:00Z"},
            {"startTime":"2026-01-02T22:01:00Z","endTime":"2026-01-04T00:00:01Z"}])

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

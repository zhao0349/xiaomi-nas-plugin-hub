"""Finite history preparation: real decoded media and shared work ownership."""

from datetime import datetime, timedelta, timezone
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from hub.notification_reporter import HubNotificationReporter
from hub.security import SecurityBoundaryError
from adapters.nvr.runtime.xmhub_nvr.media import NvrMedia
from adapters.nvr.runtime.xmhub_nvr.media_helpers import inspect_original
from adapters.nvr.runtime.xmhub_nvr.playlist_fetcher import PLAYLIST_FETCH_WORKERS
from adapters.nvr.runtime.xmhub_nvr.renditions import VOD_IDLE
from tests._helpers import start_test_server
from tests.test_nvr_media import RecordingIndex, Response, SAMPLE_MP4


class NvrPreparationFastPathTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.engine = RecordingIndex(self.root)
        self.addCleanup(self.engine.db.close)
        media_rep = HubNotificationReporter("nvr", "摄像头录像", enabled=False)
        self.addCleanup(media_rep.close, 2.0)
        self.media = NvrMedia(self.engine, self.engine.sandbox, notification_reporter=media_rep)
        self.addCleanup(self.media.close)
        cam_dir = self.engine.directory / "cam"
        cam_dir.mkdir()
        self.source = cam_dir / "regular30s.mp4"
        self.source.write_bytes(SAMPLE_MP4)
        self.start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.engine.add("clip30", self.source, start="2026-01-01 00:00:00", end="2026-01-01 00:00:30")

    def test_whole_file_aac_cache_reused_across_windows_and_fast_returns(self):
        durations = [4.0, 4.0, 4.0, 4.0, 4.0, 4.0, 4.0, 2.0]

        def fake_run(args, dest, limit, timeout, pass_fds=(), cancel=None, output_fd=None):
            self.assertNotIn("-ss", args)
            self.assertNotIn("-t", args)
            (dest / "init.mp4").write_bytes(b"init")
            lines = ["#EXTM3U", "#EXT-X-VERSION:7", "#EXT-X-PLAYLIST-TYPE:VOD",
                     "#EXT-X-TARGETDURATION:4", "#EXT-X-MEDIA-SEQUENCE:0", '#EXT-X-MAP:URI="init.mp4"']
            for idx, dur in enumerate(durations):
                (dest / f"seg{idx}.m4s").write_bytes(b"seg")
                lines.extend((f"#EXTINF:{dur:.6f},", f"seg{idx}.m4s"))
            lines.append("#EXT-X-ENDLIST")
            (dest / "index.m3u8").write_text("\n".join(lines) + "\n")

        manager = self.media.preparations
        with patch.object(self.media, "_vod_mode", return_value="aac"), \
                patch.object(self.media.renditions, "_run", side_effect=fake_run) as run_mock:
            first = manager.prepare({
                "cameraId": "cam",
                "from": "2026-01-01T00:00:00Z",
                "to": "2026-01-01T00:00:12Z",
                "continuous": True,
            })
            self.assertEqual(first["state"], "ready")
            self.assertEqual(first["actualRange"], {"from": "2026-01-01T00:00:00Z", "to": "2026-01-01T00:00:12Z"})
            self.assertEqual(run_mock.call_count, 1)

            second = manager.prepare({
                "cameraId": "cam",
                "from": "2026-01-01T00:00:12Z",
                "to": "2026-01-01T00:00:30Z",
                "continuous": True,
            })
            self.assertEqual(second["state"], "ready")
            self.assertEqual(second["actualRange"], {"from": "2026-01-01T00:00:12Z", "to": "2026-01-01T00:00:30Z"})
            self.assertEqual(run_mock.call_count, 1)
            self.assertEqual(manager.refs[first["jobId"]].directories, manager.refs[second["jobId"]].directories)

            res = Response()
            self.media.serve(res, f"/media/prepared/{second['jobId']}/index.m3u8", {})
            playlist = res.wfile.getvalue().decode()
            self.assertNotIn("0/seg0.m4s", playlist)
            self.assertNotIn("0/seg2.m4s", playlist)
            self.assertIn("0/seg3.m4s", playlist)
            self.assertIn("0/seg7.m4s", playlist)

    def test_busy_worker_does_not_block_subsequent_prepare_calls(self):
        entered, release = threading.Event(), threading.Event()

        def slow_run(*args, **kwargs):
            entered.set()
            release.wait(5)

        manager = self.media.preparations
        with patch.object(self.media, "_vod_mode", return_value="aac"), \
                patch.object(self.media.renditions, "_run", side_effect=slow_run):
            try:
                first = manager.prepare({
                    "cameraId": "cam",
                    "from": "2026-01-01T00:00:00Z",
                    "to": "2026-01-01T00:00:12Z",
                })
                self.assertIn(first["state"], ("queued", "running"))
                self.assertTrue(entered.wait(2))
                started = time.monotonic()
                second = manager.prepare({
                    "cameraId": "cam",
                    "from": "2026-01-01T00:00:12Z",
                    "to": "2026-01-01T00:00:30Z",
                })
                elapsed = time.monotonic() - started
                self.assertEqual(second["state"], "queued")
                self.assertLess(elapsed, 0.1)
            finally:
                release.set()
                manager.close()

    def _wait_ready(self, ref, timeout=10.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            res = self.media.preparations.status(ref)
            if res["state"] in ("ready", "failed", "cancelled"):
                return res
            time.sleep(0.01)
        self.fail("Preparation did not complete in time")

    def test_parallel_keepalive_preparation_matches_serial_output_and_reuses_sockets(self):
        self.engine.db.execute("DELETE FROM recordings")
        count = 32
        for idx in range(count):
            # Include a 2-second gap at idx == 10 and a 0.05s overlap at idx == 20.
            offset = idx * 2.0 + (2.0 if idx >= 10 else 0.0) - (0.05 if idx >= 20 else 0.0)
            start = self.start + timedelta(seconds=offset)
            end = start + timedelta(seconds=2)
            self.engine.add(
                f"clip{idx:03}",
                self.source,
                start=start.strftime("%Y-%m-%d %H:%M:%S.%f").rstrip("0").rstrip("."),
                end=end.strftime("%Y-%m-%d %H:%M:%S.%f").rstrip("0").rstrip("."),
            )

        metrics_lock = threading.Lock()
        accepted_connections = 0
        request_count = 0
        active_requests = 0
        max_active = 0

        class CountingKeepAliveServer(ThreadingHTTPServer):
            allow_reuse_address = True

            def get_request(self):
                nonlocal accepted_connections
                sock, addr = super().get_request()
                with metrics_lock:
                    accepted_connections += 1
                return sock, addr

        class Upstream(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            disable_nagle_algorithm = True

            def log_message(self, *args):
                pass

            def do_GET(self):
                nonlocal request_count, active_requests, max_active
                with metrics_lock:
                    request_count += 1
                    active_requests += 1
                    if active_requests > max_active:
                        max_active = active_requests
                try:
                    time.sleep(0.004)
                    query = parse_qs(urlsplit(self.path).query)
                    rid = query["recordingId"][0]
                    prefix = f"/api/cameras/cam/playback/{rid}/"
                    body = (
                        f'#EXTM3U\n#EXT-X-MAP:URI="{prefix}init.mp4"\n'
                        f'#EXTINF:1.000000,\n{prefix}f0-9.m4s\n'
                        f'#EXTINF:1.000000,\n{prefix}f10-19.m4s\n#EXT-X-ENDLIST\n'
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                finally:
                    with metrics_lock:
                        active_requests -= 1

        req = {
            "cameraId": "cam",
            "from": "2026-01-01T00:00:00Z",
            "to": "2026-01-01T00:02:00Z",
        }
        with CountingKeepAliveServer(("127.0.0.1", 0), Upstream) as upstream:
            start_test_server(upstream)
            try:
                with patch.object(
                    self.media,
                    "_connection",
                    side_effect=lambda: http.client.HTTPConnection(*upstream.server_address, timeout=5),
                ):
                    parallel = self.media.preparations.prepare(req)
                    if parallel["state"] != "ready":
                        parallel = self._wait_ready(parallel["jobId"])
                    self.assertEqual(parallel["state"], "ready", parallel)
                    self.assertEqual(request_count, count)
                    self.assertLessEqual(accepted_connections, PLAYLIST_FETCH_WORKERS)
                    self.assertGreaterEqual(max_active, 2)
                    self.assertLessEqual(max_active, PLAYLIST_FETCH_WORKERS)
                    self.assertEqual(self.media._active_playlist_connections, set())

                    parallel_m3u8 = Response()
                    self.media.serve(parallel_m3u8, f"/media/prepared/{parallel['jobId']}/index.m3u8", {})

                    # Compare against a fresh NvrMedia running serially (1 worker).
                    serial_rep = HubNotificationReporter("nvr", "摄像头录像", enabled=False)
                    self.addCleanup(serial_rep.close, 2.0)
                    serial_media = NvrMedia(self.engine, self.engine.sandbox, notification_reporter=serial_rep)
                    self.addCleanup(serial_media.close)
                    with patch.object(
                        serial_media,
                        "_connection",
                        side_effect=lambda: http.client.HTTPConnection(*upstream.server_address, timeout=5),
                    ), patch("adapters.nvr.runtime.xmhub_nvr.playlist_fetcher.PLAYLIST_FETCH_WORKERS", 1):
                        serial = serial_media.preparations.prepare(req)
                        if serial["state"] != "ready":
                            deadline = time.monotonic() + 10.0
                            while time.monotonic() < deadline:
                                serial = serial_media.preparations.status(serial["jobId"])
                                if serial["state"] in ("ready", "failed", "cancelled"):
                                    break
                                time.sleep(0.01)
                        self.assertEqual(serial["state"], "ready", serial)
                        serial_m3u8 = Response()
                        serial_media.serve(serial_m3u8, f"/media/prepared/{serial['jobId']}/index.m3u8", {})

                    for field in ("actualRange", "entries", "gaps", "overlaps", "durationSeconds"):
                        self.assertEqual(parallel[field], serial[field])
                    self.assertEqual(parallel_m3u8.wfile.getvalue(), serial_m3u8.wfile.getvalue())
            finally:
                upstream.shutdown()

    def test_cancelling_in_progress_preparation_stops_pending_playlist_fetches(self):
        self.engine.db.execute("DELETE FROM recordings")
        for idx in range(48):
            start = self.start + timedelta(seconds=idx * 2)
            end = start + timedelta(seconds=2)
            self.engine.add(
                f"clip{idx:03}",
                self.source,
                start=start.strftime("%Y-%m-%d %H:%M:%S"),
                end=end.strftime("%Y-%m-%d %H:%M:%S"),
            )

        started = threading.Event()
        release = threading.Event()
        fetched_ids = []
        fetch_lock = threading.Lock()

        def slow_fetch(path):
            rid = parse_qs(urlsplit(path).query)["recordingId"][0]
            with fetch_lock:
                fetched_ids.append(rid)
            started.set()
            release.wait(5)
            prefix = f"/api/cameras/cam/playback/{rid}/"
            return (
                f'#EXTM3U\n#EXT-X-MAP:URI="{prefix}init.mp4"\n'
                f'#EXTINF:2.000000,\n{prefix}f0-19.m4s\n#EXT-X-ENDLIST\n'
            )

        manager = self.media.preparations
        with patch.object(self.media, "_fetch_playlist", side_effect=slow_fetch):
            try:
                job_resp = manager.prepare({
                    "cameraId": "cam",
                    "from": "2026-01-01T00:00:00Z",
                    "to": "2026-01-01T00:02:00Z",
                })
                ref = job_resp["jobId"]
                job = manager.refs[ref]
                self.assertTrue(started.wait(2))
                cancelled = manager.cancel(ref)
                self.assertEqual(cancelled["state"], "cancelled")
                release.set()
                self.assertTrue(job.done.wait(3))
                self.assertEqual(job.state, "cancelled")
                self.assertLessEqual(len(fetched_ids), 16)
            finally:
                release.set()

    def test_continuous_preparation_stops_early_on_audio_layout_change(self):
        self.engine.db.execute("DELETE FROM recordings")
        for idx in range(32):
            start = self.start + timedelta(seconds=idx * 2)
            end = start + timedelta(seconds=2)
            clip_path = self.source.parent / f"seg{idx:03}.mp4"
            clip_path.write_bytes(SAMPLE_MP4)
            self.engine.add(
                f"clip{idx:03}",
                clip_path,
                start=start.strftime("%Y-%m-%d %H:%M:%S"),
                end=end.strftime("%Y-%m-%d %H:%M:%S"),
            )

        fetched_ids = []
        fetch_lock = threading.Lock()

        def fake_inspect(path, info):
            idx = int(path.stem[3:])
            return ("aac" if idx >= 4 else None, 48000 if idx >= 4 else None, 1 if idx >= 4 else None)

        def fake_fetch(path):
            rid = parse_qs(urlsplit(path).query)["recordingId"][0]
            with fetch_lock:
                fetched_ids.append(rid)
            prefix = f"/api/cameras/cam/playback/{rid}/"
            return (
                f'#EXTM3U\n#EXT-X-MAP:URI="{prefix}init.mp4"\n'
                f'#EXTINF:2.000000,\n{prefix}f0-19.m4s\n#EXT-X-ENDLIST\n'
            )

        with patch("adapters.nvr.runtime.xmhub_nvr.media_helpers.inspect_original", side_effect=fake_inspect), \
                patch.object(self.media, "_fetch_playlist", side_effect=fake_fetch):
            result = self.media.preparations.prepare({
                "cameraId": "cam",
                "from": "2026-01-01T00:00:00Z",
                "to": "2026-01-01T00:02:00Z",
                "continuous": True,
            })
            if result["state"] != "ready":
                result = self._wait_ready(result["jobId"])
            self.assertEqual(result["state"], "ready", result)
            self.assertEqual([e["recordingId"] for e in result["entries"]], ["clip000", "clip001", "clip002", "clip003"])
            self.assertEqual(result["resumeFrom"], "2026-01-01T00:00:08Z")
            self.assertEqual(set(fetched_ids), {"clip000", "clip001", "clip002", "clip003", "clip004"})


if __name__ == "__main__":
    unittest.main()

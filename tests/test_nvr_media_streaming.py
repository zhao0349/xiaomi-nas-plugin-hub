"""Tests for owner-scoped NVR recording index, timeline/calendar queries, range streaming, and transcoding."""

import base64
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
import io
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import unittest
import zlib
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfoNotFoundError

from hub.notification_reporter import HubNotificationReporter
from hub.nvr_transport import FlvStreamNormalizer
from hub.security import DataPoolSandbox, SecurityBoundaryError
from adapters.nvr.runtime.xmhub_nvr.media import NvrMedia
from adapters.nvr.runtime.xmhub_nvr.media_helpers import CHUNK, MAX_MANIFEST, inspect_original
from adapters.nvr.runtime.xmhub_nvr.playlist_fetcher import PLAYLIST_FETCH_WORKERS
from adapters.nvr.runtime.xmhub_nvr.mp4 import inspect_mp4
from tests._helpers import start_test_server


# A single black 16x16 H.264 frame generated with the FFmpeg color filter.
SAMPLE_MP4 = zlib.decompress(base64.b64decode(
    b"eNp9UbFKA0EQnTMiQVKkiGiRIoa0ggnRSjGgxRW2ioUId9k9c2Q3d9xuDrUTLPwCaysrsbWTFDbiF4iFiI2QQjvT"
    b"aJzdJNwlxgw7O7M7b2d25gFAzpHHvis8DjAFyqKWrLBa5H65CABJJ6AUbZYTS6JN0/MzmOv+fD18tK7azy+n+O6T"
    b"e16IMcbDGoEhSbxrNUCtSIxh1Oi5AhNlCteGDKw6+vuyrmsm/mZTtSfXGVs33VeAAiVSqN4pEzJ60c+r3xq3nLgW"
    b"OjlORnuvaN2514elGmHBIBK6hMaRu3j2TKtBGFUYw+Zuw0EnE3KdNP7NAunFsiSgTqyNVDNguZ5v5IW0Gfp3QgoS"
    b"w9woYv8ZhWo6DSZac4BIbSM+x1z7qLRaHkfEQreLexlRmwaB2e4rzB+ivX46aG0pSqbVllwzL/YMmKm13x7zre9O"
    b"R9fyLeH3f6E0Y8tgMOLLQXYh9fghwmmCsthVdfg+yoOxk34sE91VvRh+GXW9SaSibYVTbZUsxilCWgPL91m83aTL"
    b"hPwFgEhzew=="
))

from tests._nvr_fixtures import FakeMediaResponse as Response, FakeRecordingIndex as RecordingIndex


class NvrMediaStreamingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.engine = RecordingIndex(Path(tmp.name))
        self.addCleanup(self.engine.db.close)
        media_rep = HubNotificationReporter("nvr", "摄像头录像", enabled=False)
        self.addCleanup(media_rep.close, 2.0)
        self.media = NvrMedia(self.engine, self.engine.sandbox, notification_reporter=media_rep)
        self.addCleanup(self.media.close)
        cam_dir = self.engine.directory / "cam"
        cam_dir.mkdir()
        self.src = cam_dir / "录像.mp4"
        padding = bytes(range(256)) * 600
        self.data = SAMPLE_MP4 + (8 + len(padding)).to_bytes(4, "big") + b"free" + padding
        self.src.write_bytes(self.data)
        self.engine.add("first", self.src)


    def test_live_flv_normalizes_header_and_stream_id_and_preserves_errors(self):
        def make_tag(tag_type: int, ts_ms: int, stream_id: int, payload: bytes) -> bytes:
            hdr = bytes((
                tag_type,
                (len(payload) >> 16) & 0xFF, (len(payload) >> 8) & 0xFF, len(payload) & 0xFF,
                (ts_ms >> 16) & 0xFF, (ts_ms >> 8) & 0xFF, ts_ms & 0xFF, (ts_ms >> 24) & 0xFF,
                (stream_id >> 16) & 0xFF, (stream_id >> 8) & 0xFF, stream_id & 0xFF,
            ))
            return hdr + payload + (11 + len(payload)).to_bytes(4, "big")

        seq_payload = b"\x17\x00\x00\x00\x00\x01\x42\xe0\x1e"
        idr_payload = b"\x17\x01\x00\x00\x00\x00\x00\x00\x04\x65\x88\x84\x00"
        p_payload = b"\x27\x01\x00\x00\x00\x00\x00\x00\x04\x41\x9a\x22\x11"
        aud_payload = b"\xae\x00\x14\x08"

        raw_stream = (
            b"FLV\x01\x05\x00\x00\x00\x09\x00\x00\x00\x00"
            + make_tag(9, 0, 0, seq_payload)
            + make_tag(9, 40, 0xFFFFFF, idr_payload)
            + make_tag(9, 80, 0x001234, p_payload)
            + make_tag(8, 80, 0x000042, aud_payload)
        )
        expected_stream = (
            b"FLV\x01\x01\x00\x00\x00\x09\x00\x00\x00\x00"
            + make_tag(9, 0, 0, seq_payload)
            + make_tag(9, 40, 0, idr_payload)
            + make_tag(9, 80, 0, p_payload)
            + make_tag(8, 80, 0, aud_payload)
        )
        self.assertEqual(len(raw_stream), len(expected_stream))

        # Arbitrary chunk splits (1, 3, 7, 13, and whole-stream) must yield identical output.
        for chunk_size in (1, 3, 7, 13, len(raw_stream)):
            normalizer = FlvStreamNormalizer(clear_audio_flag=True)
            chunks = [normalizer.feed(raw_stream[i:i + chunk_size])
                      for i in range(0, len(raw_stream), chunk_size)]
            chunks.append(normalizer.flush())
            self.assertEqual(b"".join(chunks), expected_stream, f"chunk_size={chunk_size}")

        # Passthrough fallbacks: non-FLV payload, unknown tag type, and truncated <9B header.
        non_flv = b"NOTFLV1234567890"
        n_non = FlvStreamNormalizer()
        self.assertEqual(n_non.feed(non_flv[:5]) + n_non.feed(non_flv[5:]) + n_non.flush(), non_flv)

        unknown_tag_stream = b"FLV\x01\x05\x00\x00\x00\x09\x00\x00\x00\x00" + make_tag(9, 0, 0xABCDEF, seq_payload) + b"\x63" + b"\x01\x02\x03" * 8
        expected_unknown = b"FLV\x01\x01\x00\x00\x00\x09\x00\x00\x00\x00" + make_tag(9, 0, 0, seq_payload) + b"\x63" + b"\x01\x02\x03" * 8
        n_unk = FlvStreamNormalizer()
        self.assertEqual(n_unk.feed(unknown_tag_stream) + n_unk.flush(), expected_unknown)

        truncated = b"FLV\x01\x05\x00\x00"
        n_trunc = FlvStreamNormalizer()
        self.assertEqual(n_trunc.feed(truncated), b"")
        self.assertEqual(n_trunc.flush(), truncated)

        # End-to-end through NvrMedia.serve + nvr_transport.relay (200 normalized, 503 untouched).
        err_body = b'{"error":"waiting for video stream"}'

        class Upstream(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path == "/api/cameras/cam/stream.flv?quality=main":
                    self.send_response(200)
                    self.send_header("Content-Type", "video/x-flv")
                    self.send_header("Content-Length", str(len(raw_stream)))
                    self.end_headers()
                    self.wfile.write(raw_stream[:20])
                    self.wfile.flush()
                    self.wfile.write(raw_stream[20:])
                else:
                    self.send_response(503)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err_body)))
                    self.end_headers()
                    self.wfile.write(err_body)
                self.close_connection = True

        with HTTPServer(("127.0.0.1", 0), Upstream) as upstream:
            start_test_server(upstream)
            try:
                with patch.object(self.media, "_connection",
                                  side_effect=lambda: http.client.HTTPConnection(*upstream.server_address, timeout=5)):
                    ok_res = Response()
                    self.media.serve(ok_res, "/media/live/cam/flv", {"quality": "main"})
                    self.assertEqual(ok_res.status, 200)
                    self.assertEqual(ok_res.wfile.getvalue(), expected_stream)

                    err_res = Response()
                    self.media.serve(err_res, "/media/live/cam/flv", {"quality": "sub"})
                    self.assertEqual(err_res.status, 503)
                    self.assertEqual(err_res.wfile.getvalue(), err_body)
            finally:
                upstream.shutdown()

    def test_vod_playlist_fetches_in_bounded_parallel_batches_with_keepalive_reuse(self):
        import time

        self.engine.db.execute("DELETE FROM recordings")
        base = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
        count = 64
        for idx in range(count):
            start = base + timedelta(seconds=idx * 2)
            end = start + timedelta(seconds=2)
            self.engine.add(
                f"clip{idx:03}",
                self.src,
                start=start.strftime("%Y-%m-%d %H:%M:%S"),
                end=end.strftime("%Y-%m-%d %H:%M:%S"),
            )

        metrics_lock = threading.Lock()
        accepted_connections = 0
        request_count = 0
        active_requests = 0
        max_active_requests = 0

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
                nonlocal request_count, active_requests, max_active_requests
                with metrics_lock:
                    request_count += 1
                    active_requests += 1
                    if active_requests > max_active_requests:
                        max_active_requests = active_requests
                try:
                    time.sleep(0.005)
                    query = parse_qs(urlsplit(self.path).query)
                    rid = query["recordingId"][0]
                    self.assertIn("start", query)
                    self.assertIn("end", query)
                    prefix = f"/api/cameras/cam/playback/{rid}/"
                    body = (
                        f'#EXTM3U\n#EXT-X-MAP:URI="{prefix}init.mp4"\n'
                        f'#EXTINF:2.000000,\n{prefix}f0-19.m4s\n#EXT-X-ENDLIST\n'
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                finally:
                    with metrics_lock:
                        active_requests -= 1

            def assertIn(self, member, container):
                if member not in container:
                    raise AssertionError(f"{member!r} not in {container!r}")

        with CountingKeepAliveServer(("127.0.0.1", 0), Upstream) as upstream:
            start_test_server(upstream)
            try:
                query = {"from": "2026-01-01T00:00:00Z", "to": "2026-01-01T00:03:00Z"}
                with patch.object(
                    self.media,
                    "_connection",
                    side_effect=lambda: http.client.HTTPConnection(*upstream.server_address, timeout=5),
                ):
                    parallel_res = Response()
                    self.media.serve(parallel_res, "/media/vod/cam/playlist.m3u8", query)
                    self.assertEqual(parallel_res.status, 200)
                    self.assertEqual(request_count, count)
                    self.assertLessEqual(accepted_connections, PLAYLIST_FETCH_WORKERS)
                    self.assertGreaterEqual(max_active_requests, 2)
                    self.assertLessEqual(max_active_requests, PLAYLIST_FETCH_WORKERS)
                    self.assertEqual(self.media._active_playlist_connections, set())

                    # Verify exact byte-for-byte identity against serial execution (1 worker).
                    serial_res = Response()
                    with patch("adapters.nvr.runtime.xmhub_nvr.playlist_fetcher.PLAYLIST_FETCH_WORKERS", 1):
                        self.media.serve(serial_res, "/media/vod/cam/playlist.m3u8", query)
                    self.assertEqual(parallel_res.wfile.getvalue(), serial_res.wfile.getvalue())
                    playlist = parallel_res.wfile.getvalue().decode("utf-8")
                    self.assertEqual(playlist.count("#EXT-X-DISCONTINUITY"), count - 1)
                    positions = [playlist.index(f"clip{idx:03}/f0-19.m4s") for idx in range(count)]
                    self.assertEqual(positions, sorted(positions))
            finally:
                upstream.shutdown()

    def test_playlist_batch_retries_once_on_stale_keepalive_socket_and_enforces_limits(self):
        accepted = 0
        lock = threading.Lock()
        mode = {"drop_after_first": True, "always_drop": False, "oversized": False}

        class TrackingServer(ThreadingHTTPServer):
            allow_reuse_address = True

            def get_request(self):
                nonlocal accepted
                sock, addr = super().get_request()
                with lock:
                    accepted += 1
                return sock, addr

        class StaleUpstream(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            disable_nagle_algorithm = True

            def log_message(self, *args):
                pass

            def do_GET(self):
                if mode["always_drop"]:
                    self.close_connection = True
                    self.connection.close()
                    return
                if mode["oversized"]:
                    body = b"#EXTM3U\n" + (b"x" * (MAX_MANIFEST + 16))
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                query = parse_qs(urlsplit(self.path).query)
                rid = query["recordingId"][0]
                prefix = f"/api/cameras/cam/playback/{rid}/"
                body = (
                    f'#EXTM3U\n#EXT-X-MAP:URI="{prefix}init.mp4"\n'
                    f'#EXTINF:2.000000,\n{prefix}f0-19.m4s\n#EXT-X-ENDLIST\n'
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                self.wfile.flush()
                if mode["drop_after_first"]:
                    # Simulate idle keep-alive socket closed by upstream without Connection: close.
                    mode["drop_after_first"] = False
                    self.close_connection = True

        records = [
            {"id": "rec0", "started_at": "2026-01-01 00:00:00"},
            {"id": "rec1", "started_at": "2026-01-01 00:00:02"},
            {"id": "rec2", "started_at": "2026-01-01 00:00:04"},
        ]

        with TrackingServer(("127.0.0.1", 0), StaleUpstream) as upstream:
            start_test_server(upstream)
            try:
                with patch.object(
                    self.media,
                    "_connection",
                    side_effect=lambda: http.client.HTTPConnection(*upstream.server_address, timeout=5),
                ):
                    with self.media._playlist_batch(max_workers=1) as batch:
                        p0, t0 = batch.fetch_one("cam", records[0])
                        self.assertEqual(p0, "/api/cameras/cam/playback/rec0/")
                        self.assertIn("rec0/f0-19.m4s", t0)
                        # Upstream closed the socket after rec0; rec1 must reconnect once cleanly.
                        p1, t1 = batch.fetch_one("cam", records[1])
                        self.assertEqual(p1, "/api/cameras/cam/playback/rec1/")
                        self.assertIn("rec1/f0-19.m4s", t1)
                        # rec2 should reuse the freshly opened socket.
                        p2, t2 = batch.fetch_one("cam", records[2])
                        self.assertEqual(p2, "/api/cameras/cam/playback/rec2/")
                        self.assertIn("rec2/f0-19.m4s", t2)
                    self.assertEqual(accepted, 2)
                    self.assertEqual(self.media._active_playlist_connections, set())

                    mode["oversized"] = True
                    with self.media._playlist_batch(max_workers=1) as batch:
                        with self.assertRaises(SecurityBoundaryError) as limit_err:
                            batch.fetch_one("cam", records[0])
                        self.assertEqual((limit_err.exception.code, limit_err.exception.status), ("NVR_PLAYLIST_LIMIT", 502))

                    mode["oversized"] = False
                    mode["always_drop"] = True
                    with self.media._playlist_batch(max_workers=1) as batch:
                        with self.assertRaises(SecurityBoundaryError) as drop_err:
                            batch.fetch_one("cam", records[0])
                        self.assertEqual((drop_err.exception.code, drop_err.exception.status), ("NVR_PLAYLIST_UNAVAILABLE", 503))
            finally:
                upstream.shutdown()

    def test_media_close_closes_active_playlist_connections(self):
        closed_flags = []

        class DummyConn:
            def close(self):
                closed_flags.append(True)

        conn = DummyConn()
        self.media._register_playlist_connection(conn)
        self.assertIn(conn, self.media._active_playlist_connections)
        self.media.close()
        self.assertEqual(closed_flags, [True])
        self.assertEqual(self.media._active_playlist_connections, set())

    def test_vod_playlist_fails_fast_on_first_item_503_and_preserves_error_order(self):
        import time

        self.engine.db.execute("DELETE FROM recordings")
        base = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
        truncated = self.src.parent / "truncated.mp4"
        truncated.write_bytes(b"not-a-valid-mp4")
        count = 16
        for idx in range(count):
            start = base + timedelta(seconds=idx * 2)
            end = start + timedelta(seconds=2)
            self.engine.add(
                f"clip{idx:03}",
                self.src,
                start=start.strftime("%Y-%m-%d %H:%M:%S"),
                end=end.strftime("%Y-%m-%d %H:%M:%S"),
            )

        metrics_lock = threading.Lock()
        request_ids = []
        fail_first = {"value": True}
        slow_delay = {"value": 0.035}

        class SlowAfterFirstUpstream(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            disable_nagle_algorithm = True

            def log_message(self, *args):
                pass

            def do_GET(self):
                query = parse_qs(urlsplit(self.path).query)
                rid = query["recordingId"][0]
                with metrics_lock:
                    request_ids.append(rid)
                if rid == "clip000" and fail_first["value"]:
                    self.send_response(503)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if slow_delay["value"] > 0:
                    time.sleep(slow_delay["value"])
                prefix = f"/api/cameras/cam/playback/{rid}/"
                body = (
                    f'#EXTM3U\n#EXT-X-MAP:URI="{prefix}init.mp4"\n'
                    f'#EXTINF:2.000000,\n{prefix}f0-19.m4s\n#EXT-X-ENDLIST\n'
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        with ThreadingHTTPServer(("127.0.0.1", 0), SlowAfterFirstUpstream) as upstream:
            start_test_server(upstream)
            try:
                query = {"from": "2026-01-01T00:00:00Z", "to": "2026-01-01T00:01:00Z"}
                with patch.object(
                    self.media,
                    "_connection",
                    side_effect=lambda: http.client.HTTPConnection(*upstream.server_address, timeout=5),
                ):
                    started_at = time.monotonic()
                    with self.assertRaises(SecurityBoundaryError) as err:
                        self.media.serve(Response(), "/media/vod/cam/playlist.m3u8", query)
                    elapsed = time.monotonic() - started_at
                    self.assertEqual((err.exception.code, err.exception.status), ("NVR_PLAYLIST_UNAVAILABLE", 503))
                    # Must stop submitting past the initial small sliding window and avoid waiting for 16 items.
                    with metrics_lock:
                        sent = list(request_ids)
                    self.assertLessEqual(len(sent), PLAYLIST_FETCH_WORKERS)
                    self.assertLess(elapsed, 0.12)

                    # Pre-check error ordering: clip001 is corrupted locally while clip000 returns 503.
                    # Must surface clip000's 503 first, and only raise clip001's pre-check error if clip000 succeeds.
                    self.engine.db.execute(
                        "UPDATE recordings SET file_path = ?, file_size = ? WHERE id = ?",
                        (str(truncated), truncated.stat().st_size, "clip001"),
                    )
                    self.engine.db.commit()
                    slow_delay["value"] = 0.0
                    with self.assertRaises(SecurityBoundaryError) as order_err:
                        self.media.serve(Response(), "/media/vod/cam/playlist.m3u8", query)
                    self.assertEqual((order_err.exception.code, order_err.exception.status), ("NVR_PLAYLIST_UNAVAILABLE", 503))

                    fail_first["value"] = False
                    with self.assertRaises(SecurityBoundaryError) as local_err:
                        self.media.serve(Response(), "/media/vod/cam/playlist.m3u8", query)
                    self.assertNotEqual(local_err.exception.code, "NVR_PLAYLIST_UNAVAILABLE")
            finally:
                upstream.shutdown()

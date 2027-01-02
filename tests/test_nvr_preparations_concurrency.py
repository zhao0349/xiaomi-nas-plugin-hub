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


class NvrPreparationConcurrencyTests(unittest.TestCase):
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

    def _wait_ready(self, ref, timeout=10.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            res = self.media.preparations.status(ref)
            if res["state"] in ("ready", "failed", "cancelled"):
                return res
            time.sleep(0.01)
        self.fail("Preparation did not complete in time")

    def test_preparation_fails_fast_and_preserves_precheck_error_order(self):
        from adapters.nvr.runtime.xmhub_nvr.playlist_fetcher import PLAYLIST_FETCH_WORKERS

        self.engine.db.execute("DELETE FROM recordings")
        truncated = self.source.parent / "truncated_prep.mp4"
        truncated.write_bytes(b"not-a-valid-mp4")
        count = 16
        for idx in range(count):
            start = self.start + timedelta(seconds=idx * 2)
            end = start + timedelta(seconds=2)
            self.engine.add(
                f"clip{idx:03}",
                self.source,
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
                body = {
                    "cameraId": "cam",
                    "from": "2026-01-01T00:00:00Z",
                    "to": "2026-01-01T00:01:00Z",
                }
                with patch.object(
                    self.media,
                    "_connection",
                    side_effect=lambda: http.client.HTTPConnection(*upstream.server_address, timeout=5),
                ):
                    started_at = time.monotonic()
                    res = self.media.preparations.prepare(body)
                    if res["state"] not in ("ready", "failed", "cancelled"):
                        res = self._wait_ready(res["jobId"])
                    elapsed = time.monotonic() - started_at
                    self.assertEqual(res["state"], "failed", res)
                    self.assertEqual(res["error"]["code"], "NVR_PLAYLIST_UNAVAILABLE")
                    with metrics_lock:
                        sent = list(request_ids)
                    self.assertLessEqual(len(sent), PLAYLIST_FETCH_WORKERS)
                    self.assertLess(elapsed, 0.12)

                    # Now make clip001 corrupt locally while clip000 still returns 503.
                    self.engine.db.execute(
                        "UPDATE recordings SET file_path = ?, file_size = ? WHERE id = ?",
                        (str(truncated), truncated.stat().st_size, "clip001"),
                    )
                    self.engine.db.commit()
                    slow_delay["value"] = 0.0
                    res_order = self.media.preparations.prepare(body)
                    if res_order["state"] not in ("ready", "failed", "cancelled"):
                        res_order = self._wait_ready(res_order["jobId"])
                    self.assertEqual(res_order["state"], "failed", res_order)
                    self.assertEqual(res_order["error"]["code"], "NVR_PLAYLIST_UNAVAILABLE")

                    # Once clip000 succeeds, clip001's local recording error must be returned.
                    fail_first["value"] = False
                    res_local = self.media.preparations.prepare(body)
                    if res_local["state"] not in ("ready", "failed", "cancelled"):
                        res_local = self._wait_ready(res_local["jobId"])
                    self.assertEqual(res_local["state"], "failed", res_local)
                    self.assertNotEqual(res_local["error"]["code"], "NVR_PLAYLIST_UNAVAILABLE")
            finally:
                upstream.shutdown()

    def test_concurrent_vod_and_preparation_share_plugin_concurrency_limit(self):
        from adapters.nvr.runtime.xmhub_nvr.playlist_fetcher import PLAYLIST_FETCH_WORKERS

        self.engine.db.execute("DELETE FROM recordings")
        count = 24
        for idx in range(count):
            start = self.start + timedelta(seconds=idx * 2)
            end = start + timedelta(seconds=2)
            self.engine.add(
                f"clip{idx:03}",
                self.source,
                start=start.strftime("%Y-%m-%d %H:%M:%S"),
                end=end.strftime("%Y-%m-%d %H:%M:%S"),
            )

        metrics_lock = threading.Lock()
        accepted_connections = 0
        active_requests = 0
        max_active_requests = 0
        total_requests = 0

        class SharedLimitServer(ThreadingHTTPServer):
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
                nonlocal active_requests, max_active_requests, total_requests
                with metrics_lock:
                    total_requests += 1
                    active_requests += 1
                    if active_requests > max_active_requests:
                        max_active_requests = active_requests
                try:
                    time.sleep(0.01)
                    query = parse_qs(urlsplit(self.path).query)
                    rid = query["recordingId"][0]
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

        with SharedLimitServer(("127.0.0.1", 0), Upstream) as upstream:
            start_test_server(upstream)
            try:
                query = {"from": "2026-01-01T00:00:00Z", "to": "2026-01-01T00:01:00Z"}
                prep_body = {
                    "cameraId": "cam",
                    "from": "2026-01-01T00:00:00Z",
                    "to": "2026-01-01T00:01:00Z",
                }
                outcomes = {}
                errors = []
                start_barrier = threading.Barrier(3)

                def run_vod(name):
                    try:
                        start_barrier.wait(timeout=5)
                        res = Response()
                        self.media.serve(res, "/media/vod/cam/playlist.m3u8", query)
                        outcomes[name] = res
                    except Exception as exc:
                        errors.append(exc)

                def run_prep():
                    try:
                        start_barrier.wait(timeout=5)
                        res = self.media.preparations.prepare(prep_body)
                        if res["state"] != "ready":
                            res = self._wait_ready(res["jobId"])
                        outcomes["prep"] = res
                    except Exception as exc:
                        errors.append(exc)

                with patch.object(
                    self.media,
                    "_connection",
                    side_effect=lambda: http.client.HTTPConnection(*upstream.server_address, timeout=5),
                ):
                    threads = [
                        threading.Thread(target=run_vod, args=("vod1",)),
                        threading.Thread(target=run_vod, args=("vod2",)),
                        threading.Thread(target=run_prep),
                    ]
                    for t in threads:
                        t.start()
                    for t in threads:
                        t.join(timeout=15)
                        self.assertFalse(t.is_alive())

                self.assertEqual(errors, [])
                self.assertEqual(outcomes["vod1"].status, 200)
                self.assertEqual(outcomes["vod2"].status, 200)
                self.assertEqual(outcomes["prep"]["state"], "ready", outcomes["prep"])
                self.assertEqual(len(outcomes["prep"]["entries"]), count)
                self.assertEqual(total_requests, count * 3)
                self.assertLessEqual(max_active_requests, PLAYLIST_FETCH_WORKERS)
                self.assertLessEqual(accepted_connections, PLAYLIST_FETCH_WORKERS)
                self.assertEqual(self.media._active_playlist_connections, set())
            finally:
                upstream.shutdown()

    def test_cancelling_queued_preparation_unblocks_cached_preparation_while_vod_holds_workers(self):
        from adapters.nvr.runtime.xmhub_nvr.playlist_fetcher import PLAYLIST_FETCH_WORKERS

        self.engine.db.execute("DELETE FROM recordings")
        for idx in range(8):
            start = self.start + timedelta(seconds=idx * 2)
            end = start + timedelta(seconds=2)
            self.engine.add(
                f"vod{idx:02}",
                self.source,
                start=start.strftime("%Y-%m-%d %H:%M:%S"),
                end=end.strftime("%Y-%m-%d %H:%M:%S"),
            )
        cached_source = self.source.parent / "cached_window.mp4"
        cached_source.write_bytes(SAMPLE_MP4)
        cached_start = self.start + timedelta(seconds=60)
        cached_end = cached_start + timedelta(seconds=10)
        self.engine.add(
            "cached00",
            cached_source,
            start=cached_start.strftime("%Y-%m-%d %H:%M:%S"),
            end=cached_end.strftime("%Y-%m-%d %H:%M:%S"),
        )
        cached_dir = self.root / "cached_rendition"
        cached_dir.mkdir(parents=True, exist_ok=True)
        (cached_dir / "init.mp4").write_bytes(b"init")
        (cached_dir / "seg0.m4s").write_bytes(b"seg0")
        (cached_dir / "index.m3u8").write_text(
            '#EXTM3U\n#EXT-X-MAP:URI="init.mp4"\n#EXTINF:10.000000,\nseg0.m4s\n#EXT-X-ENDLIST\n',
            encoding="utf-8",
        )

        gate_lock = threading.Lock()
        blocked_vod_requests = 0
        all_workers_occupied = threading.Event()
        release_vod = threading.Event()

        class BlockingVodUpstream(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            disable_nagle_algorithm = True

            def log_message(self, *args):
                pass

            def do_GET(self):
                nonlocal blocked_vod_requests
                query = parse_qs(urlsplit(self.path).query)
                rid = query["recordingId"][0]
                if rid in {"vod00", "vod01", "vod02", "vod03"}:
                    with gate_lock:
                        blocked_vod_requests += 1
                        if blocked_vod_requests >= PLAYLIST_FETCH_WORKERS:
                            all_workers_occupied.set()
                    release_vod.wait(timeout=10)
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

        orig_vod_mode = self.media._vod_mode

        def fake_vod_mode(audio, codec):
            if codec == "cached_codec":
                return "aac"
            return orig_vod_mode(audio, codec)

        def fake_inspect(path, info=None):
            if Path(path) == cached_source:
                return ("cached_codec", 10.0, None)
            return inspect_original(path, info)

        vod_res = Response()
        vod_errors = []

        def run_vod():
            try:
                self.media.serve(
                    vod_res,
                    "/media/vod/cam/playlist.m3u8",
                    {"from": "2026-01-01T00:00:00Z", "to": "2026-01-01T00:00:20Z"},
                )
            except Exception as exc:
                vod_errors.append(exc)

        with ThreadingHTTPServer(("127.0.0.1", 0), BlockingVodUpstream) as upstream:
            start_test_server(upstream)
            try:
                with (
                    patch.object(
                        self.media,
                        "_connection",
                        side_effect=lambda: http.client.HTTPConnection(*upstream.server_address, timeout=15),
                    ),
                    patch("adapters.nvr.runtime.xmhub_nvr.media_helpers.inspect_original", side_effect=fake_inspect),
                    patch.object(self.media, "_vod_mode", side_effect=fake_vod_mode),
                    patch.object(self.media.renditions, "vod", return_value=cached_dir),
                ):
                    vod_thread = threading.Thread(target=run_vod)
                    vod_thread.start()
                    self.assertTrue(all_workers_occupied.wait(timeout=5))

                    prep_a = self.media.preparations.prepare({
                        "cameraId": "cam",
                        "from": "2026-01-01T00:00:00Z",
                        "to": "2026-01-01T00:00:20Z",
                    })
                    deadline = time.monotonic() + 2.0
                    while time.monotonic() < deadline:
                        status_a = self.media.preparations.status(prep_a["jobId"])
                        if status_a["state"] == "running":
                            break
                        time.sleep(0.01)
                    self.assertEqual(status_a["state"], "running")

                    cancel_res = self.media.preparations.cancel(prep_a["jobId"])
                    self.assertEqual(cancel_res["state"], "cancelled")

                    # While the unrelated VOD still holds all 4 playlist workers,
                    # a cached-window preparation needing no HTTP must become ready promptly.
                    prep_b = self.media.preparations.prepare({
                        "cameraId": "cam",
                        "from": "2026-01-01T00:01:00Z",
                        "to": "2026-01-01T00:01:10Z",
                    })
                    if prep_b["state"] != "ready":
                        deadline = time.monotonic() + 2.0
                        while time.monotonic() < deadline:
                            prep_b = self.media.preparations.status(prep_b["jobId"])
                            if prep_b["state"] in ("ready", "failed", "cancelled"):
                                break
                            time.sleep(0.01)
                    self.assertEqual(prep_b["state"], "ready", prep_b)
                    self.assertEqual([e["recordingId"] for e in prep_b["entries"]], ["cached00"])
                    self.assertTrue(vod_thread.is_alive())

                    release_vod.set()
                    vod_thread.join(timeout=10)
                    self.assertFalse(vod_thread.is_alive())
                    self.assertEqual(vod_errors, [])
                    self.assertEqual(vod_res.status, 200)
                    vod_text = vod_res.wfile.getvalue().decode("utf-8")
                    for idx in range(8):
                        self.assertIn(f"vod{idx:02}/init.mp4", vod_text)
                    self.assertEqual(self.media._active_playlist_connections, set())
            finally:
                release_vod.set()
                upstream.shutdown()

    def test_overlapping_recordings_discard_unused_futures_promptly(self):
        from adapters.nvr.runtime.xmhub_nvr.playlist_fetcher import PLAYLIST_FETCH_WORKERS

        self.engine.db.execute("DELETE FROM recordings")
        pairs = 32
        for idx in range(pairs):
            start = self.start + timedelta(seconds=idx * 2)
            end = start + timedelta(seconds=2)
            for suffix in ("a", "b"):
                self.engine.add(
                    f"pair{idx:02}_{suffix}",
                    self.source,
                    start=start.strftime("%Y-%m-%d %H:%M:%S"),
                    end=end.strftime("%Y-%m-%d %H:%M:%S"),
                )

        class OverlapUpstream(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            disable_nagle_algorithm = True

            def log_message(self, *args):
                pass

            def do_GET(self):
                query = parse_qs(urlsplit(self.path).query)
                rid = query["recordingId"][0]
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

        orig_playlist_batch = self.media._playlist_batch
        max_pending = 0
        discard_calls = 0
        pending_before_close = []

        def tracked_batch(*args, **kwargs):
            nonlocal max_pending, discard_calls
            batch = orig_playlist_batch(*args, **kwargs)
            orig_submit = batch.submit
            orig_wait = batch.wait
            orig_discard = batch.discard
            orig_close = batch.close

            def wrapped_submit(*s_args, **s_kwargs):
                nonlocal max_pending
                handle = orig_submit(*s_args, **s_kwargs)
                max_pending = max(max_pending, len(batch._pending))
                return handle

            def wrapped_wait(*w_args, **w_kwargs):
                nonlocal max_pending
                res = orig_wait(*w_args, **w_kwargs)
                max_pending = max(max_pending, len(batch._pending))
                return res

            def wrapped_discard(handle):
                nonlocal max_pending, discard_calls
                if handle is not None:
                    discard_calls += 1
                orig_discard(handle)
                max_pending = max(max_pending, len(batch._pending))

            def wrapped_close():
                pending_before_close.append(len(batch._pending))
                orig_close()

            batch.submit = wrapped_submit
            batch.wait = wrapped_wait
            batch.discard = wrapped_discard
            batch.close = wrapped_close
            return batch

        with ThreadingHTTPServer(("127.0.0.1", 0), OverlapUpstream) as upstream:
            start_test_server(upstream)
            try:
                with (
                    patch.object(
                        self.media,
                        "_connection",
                        side_effect=lambda: http.client.HTTPConnection(*upstream.server_address, timeout=5),
                    ),
                    patch.object(self.media, "_playlist_batch", side_effect=tracked_batch),
                ):
                    res = self.media.preparations.prepare({
                        "cameraId": "cam",
                        "from": "2026-01-01T00:00:00Z",
                        "to": "2026-01-01T00:02:00Z",
                    })
                    if res["state"] != "ready":
                        res = self._wait_ready(res["jobId"])
                self.assertEqual(res["state"], "ready", res)
                self.assertEqual(len(res["entries"]), pairs)
                self.assertEqual([e["recordingId"] for e in res["entries"]], [f"pair{idx:02}_a" for idx in range(pairs)])
                self.assertGreater(discard_calls, 0)
                self.assertLessEqual(max_pending, PLAYLIST_FETCH_WORKERS)
                self.assertEqual(pending_before_close, [0])
                deadline = time.monotonic() + 2.0
                while self.media._active_playlist_connections and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertEqual(self.media._active_playlist_connections, set())
            finally:
                upstream.shutdown()

    def test_cancelling_budget_fallback_preparation_unblocks_cached_preparation(self):
        self.engine.db.execute("DELETE FROM recordings")
        # Budget is 3 MiB:
        # - clip00 (2s, 512 KiB): source_seconds < 8s so prefetch submits handle and does not
        #   add to `planned`; consuming it adds 2 MiB to `bytes_planned`.
        # - clip01 (10s, 512 KiB, vod_mode="aac"): prefetch sees planned(0) + 2 MiB <= 3 MiB
        #   so `handle` is None; consuming it sees bytes_planned(2 MiB) + 2 MiB > 3 MiB and
        #   falls back to native playlist fetch.
        # - cached00 (10s, small file): fits in 3 MiB full-file cache and requires no HTTP.
        padded_mp4 = SAMPLE_MP4 + (b"\x00" * (512 * 1024 - len(SAMPLE_MP4)))
        clip00_path = self.source.parent / "fallback_clip00.mp4"
        clip01_path = self.source.parent / "fallback_clip01.mp4"
        cached_path = self.source.parent / "fallback_cached00.mp4"
        clip00_path.write_bytes(padded_mp4)
        clip01_path.write_bytes(padded_mp4)
        cached_path.write_bytes(SAMPLE_MP4)

        self.engine.add(
            "clip00",
            clip00_path,
            start=self.start.strftime("%Y-%m-%d %H:%M:%S"),
            end=(self.start + timedelta(seconds=2)).strftime("%Y-%m-%d %H:%M:%S"),
        )
        self.engine.add(
            "clip01",
            clip01_path,
            start=(self.start + timedelta(seconds=2)).strftime("%Y-%m-%d %H:%M:%S"),
            end=(self.start + timedelta(seconds=12)).strftime("%Y-%m-%d %H:%M:%S"),
        )
        cached_start = self.start + timedelta(seconds=60)
        cached_end = cached_start + timedelta(seconds=10)
        self.engine.add(
            "cached00",
            cached_path,
            start=cached_start.strftime("%Y-%m-%d %H:%M:%S"),
            end=cached_end.strftime("%Y-%m-%d %H:%M:%S"),
        )
        cached_dir = self.root / "fallback_cached_rendition"
        cached_dir.mkdir(parents=True, exist_ok=True)
        (cached_dir / "init.mp4").write_bytes(b"init")
        (cached_dir / "seg0.m4s").write_bytes(b"seg0")
        (cached_dir / "index.m3u8").write_text(
            '#EXTM3U\n#EXT-X-MAP:URI="init.mp4"\n#EXTINF:10.000000,\nseg0.m4s\n#EXT-X-ENDLIST\n',
            encoding="utf-8",
        )

        fallback_started = threading.Event()
        release_fallback = threading.Event()

        class FallbackBlockingUpstream(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            disable_nagle_algorithm = True

            def log_message(self, *args):
                pass

            def do_GET(self):
                query = parse_qs(urlsplit(self.path).query)
                rid = query["recordingId"][0]
                if rid == "clip01":
                    fallback_started.set()
                    release_fallback.wait(timeout=10)
                prefix = f"/api/cameras/cam/playback/{rid}/"
                duration = "10.000000" if rid == "clip01" else "2.000000"
                body = (
                    f'#EXTM3U\n#EXT-X-MAP:URI="{prefix}init.mp4"\n'
                    f'#EXTINF:{duration},\n{prefix}f0-19.m4s\n#EXT-X-ENDLIST\n'
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        orig_vod_mode = self.media._vod_mode

        def fake_vod_mode(audio, codec):
            if codec == "cached_codec":
                return "aac"
            return orig_vod_mode(audio, codec)

        def fake_inspect(path, info=None):
            if Path(path) in (clip01_path, cached_path):
                return ("cached_codec", 10.0, None)
            return inspect_original(path, info)

        with ThreadingHTTPServer(("127.0.0.1", 0), FallbackBlockingUpstream) as upstream:
            start_test_server(upstream)
            try:
                with (
                    patch("adapters.nvr.runtime.xmhub_nvr.preparations.VOD_LIMIT", 3 * 1024 * 1024),
                    patch.object(
                        self.media,
                        "_connection",
                        side_effect=lambda: http.client.HTTPConnection(*upstream.server_address, timeout=15),
                    ),
                    patch("adapters.nvr.runtime.xmhub_nvr.media_helpers.inspect_original", side_effect=fake_inspect),
                    patch.object(self.media, "_vod_mode", side_effect=fake_vod_mode),
                    patch.object(self.media.renditions, "vod", return_value=cached_dir),
                ):
                    prep_a = self.media.preparations.prepare({
                        "cameraId": "cam",
                        "from": "2026-01-01T00:00:00Z",
                        "to": "2026-01-01T00:00:12Z",
                    })
                    self.assertTrue(fallback_started.wait(timeout=5))

                    cancel_res = self.media.preparations.cancel(prep_a["jobId"])
                    self.assertEqual(cancel_res["state"], "cancelled")

                    started_b = time.monotonic()
                    prep_b = self.media.preparations.prepare({
                        "cameraId": "cam",
                        "from": "2026-01-01T00:01:00Z",
                        "to": "2026-01-01T00:01:10Z",
                    })
                    if prep_b["state"] != "ready":
                        deadline = time.monotonic() + 2.0
                        while time.monotonic() < deadline:
                            prep_b = self.media.preparations.status(prep_b["jobId"])
                            if prep_b["state"] in ("ready", "failed", "cancelled"):
                                break
                            time.sleep(0.01)
                    elapsed_b = time.monotonic() - started_b
                    self.assertEqual(prep_b["state"], "ready", prep_b)
                    self.assertEqual([e["recordingId"] for e in prep_b["entries"]], ["cached00"])
                    self.assertFalse(release_fallback.is_set())
                    self.assertLess(elapsed_b, 0.5)

                    release_fallback.set()
                    deadline = time.monotonic() + 2.0
                    while self.media._active_playlist_connections and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertEqual(self.media._active_playlist_connections, set())
            finally:
                release_fallback.set()
                upstream.shutdown()

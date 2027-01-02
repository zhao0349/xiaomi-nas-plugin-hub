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

from shared.plugin_runtime.notification_reporter import HubNotificationReporter
from adapters.nvr.runtime.flv_normalizer import FlvStreamNormalizer
from shared.plugin_runtime.security import DataPoolSandbox, SecurityBoundaryError
from hub.services.nvr_media import CHUNK, MAX_MANIFEST, PLAYLIST_FETCH_WORKERS, NvrMedia, inspect_original
from hub.services.nvr_mp4 import inspect_mp4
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

    def api_headers(self):
        return {"X-Test-Auth": "ok"}

    def add(self, rid, file, *, cam="cam", start="2026-01-01 00:00:00", end="2026-01-01 00:00:30"):
        self.db.execute("INSERT INTO recordings(id,camera_id,file_path,format,started_at,ended_at,duration,file_size)"
                        " VALUES(?,?,?,?,?,?,?,?)",
                        (rid, cam, str(file), "h264", start, end, 30.0, file.stat().st_size))
        self.db.commit()


class NvrMediaTests(unittest.TestCase):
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

    def test_truncated_original_rejected_before_browser_or_history_reads(self):
        truncated = self.src.with_name("unfinished-copy.mp4")
        truncated.write_bytes(SAMPLE_MP4[:-4])
        self.engine.add("short", truncated)
        response = Response("GET", {"Range": "bytes=0-20"})
        with patch.object(self.media, "_fetch_playlist", side_effect=AssertionError("opened upstream")), \
             patch.object(self.media, "_relay", side_effect=AssertionError("opened upstream")):
            for operation in (lambda: self.media.prepare_download({"recordingId": "short", "mode": "original"}),
                              lambda: self.media.serve(response, "/media/recordings/short/file", {}),
                              lambda: self.media.serve(response, "/media/vod/cam/playlist.m3u8", {"recordingId": "short"}),
                              lambda: self.media.serve(response, "/media/vod/cam/short/init.mp4", {})):
                with self.assertRaises(SecurityBoundaryError) as error:
                    operation()
                self.assertEqual(error.exception.code, "NVR_INVALID_RECORDING")
        self.assertEqual(response.sent, {})
        self.assertFalse(response.writes)

    def test_opened_source_identity_includes_inode_even_with_equal_size_and_mtime(self):
        info = self.src.stat()
        replacement = self.src.with_name("copied.mp4")
        replacement.write_bytes(self.data)
        os.utime(replacement, ns=(info.st_atime_ns, info.st_mtime_ns))
        self.assertEqual(inspect_original(self.src, info), (None, None, None))
        with patch("hub.services.nvr_media.open_regular", side_effect=lambda *args: replacement.open("rb")):
            for operation in (lambda: self.media.prepare_download({"recordingId": "first", "mode": "original"}),
                              lambda: self.media.serve(Response(), "/media/recordings/first/file", {})):
                with self.assertRaises(SecurityBoundaryError) as error:
                    operation()
                self.assertEqual(error.exception.code, "NVR_RECORDING_CHANGED")

    def test_inspection_budgets_cover_all_levels_and_skip_media_payload(self):
        with self.src.open("rb") as stream:
            stream.seek(11)
            for limit in ("MAX_BOXES", "MAX_HEADER_BYTES"):
                with patch("hub.services.nvr_mp4." + limit, 12), self.assertRaises(SecurityBoundaryError):
                    inspect_mp4(stream, self.src.stat())
                self.assertEqual(stream.tell(), 11)
            with patch.object(stream, "read", wraps=stream.read) as reads:
                self.assertEqual(inspect_mp4(stream, self.src.stat()), (None, None, None))
                self.assertLess(sum(call.args[0] for call in reads.call_args_list), 1024)
                self.assertEqual(stream.tell(), 11)
                reads.reset_mock()
                inspect_mp4(stream, self.src.stat())
                reads.assert_not_called()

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
                self.media.serve(Response(), "/media/vod/cam/long/aac-init.mp4", {})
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
        restarted_rep = HubNotificationReporter("nvr", "摄像头录像", enabled=False)
        self.addCleanup(restarted_rep.close, 2.0)
        restarted = NvrMedia(self.engine, self.engine.sandbox, notification_reporter=restarted_rep)
        self.addCleanup(restarted.close)
        self.assertIsNone(restarted.history.bounds(cam)["firstStart"])
        self.assertEqual(restarted.history.list({**cam, "date": "2026-01-01"})["total"], 0)
        for operation in (lambda: restarted.history.require_tracked([record]),
                          lambda: restarted.prepare_download({"recordingId": "first", "mode": "original"})):
            with self.assertRaises(SecurityBoundaryError):
                operation()
        self.assertEqual(self.src.read_bytes(), self.data)

    def test_bulk_release_counts_only_selected_starts_and_preserves_original_files(self):
        from concurrent.futures import ThreadPoolExecutor

        h, db = self.media.history, self.engine.db
        second = self.src.with_name("second.mp4")
        second.write_bytes(b"second original")
        self.engine.add("second", second, start="2026-01-01 00:00:31", end="2026-01-01 00:01:03")
        self.engine.add("other-minute", self.src, start="2026-01-01 00:01:04", end="2026-01-01 00:01:34")
        self.engine.add("other-day", self.src, start="2025-12-31 15:59:59", end="2025-12-31 16:00:29")
        self.engine.add("other-camera", self.src, cam="other")
        db.execute("ALTER TABLE recordings ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")
        db.commit()
        day = {"cameraId": "cam", "date": "2026-01-01"}
        picked = {**day, "hour": 8, "minute": 0}
        with patch.object(self.media, "_timezone", return_value=timezone(timedelta(hours=8))), \
             patch("hub.services.nvr_history.time.monotonic", return_value=100) as clock:
            for query, total in ((day, 3), ({**day, "hour": 8}, 3), (picked, 2)):
                self.assertEqual(h.bulk_preview(query), {"count": total})
            self.assertFalse(h.bulk_pending)
            for extra in ({"minute": 0}, {"hour": None}, {"hour": 24}, {"hour": True},
                          {"hour": 0, "minute": 60}, {"hour": "08"}, {"date": "2026-02-29"}):
                with self.assertRaises(SecurityBoundaryError):
                    h.bulk_preview({**day, **extra})
            prompt = h.bulk_preview(picked, "owner")
            self.assertEqual(prompt["count"], 2)
            self.assertEqual((prompt["challenge"]["minDelaySec"], prompt["challenge"]["ttlSec"]), (3, 300))
            ticket = {k: prompt["challenge"][k] for k in ("challengeId", "nonce", "issuedAtMs")}
            for action, session in (("confirm", "other"), ("submit", "owner")):
                with self.assertRaises(SecurityBoundaryError):
                    h.bulk_action(action, ticket, session)
            self.assertEqual(h.bulk_action("confirm", {**ticket, "confirmed": True}, "owner"), {"confirmed": True})
            with self.assertRaises(SecurityBoundaryError) as error:
                h.bulk_action("submit", ticket, "owner")
            self.assertEqual(error.exception.code, "NVR_CONFIRMATION_TOO_EARLY")
            clock.return_value += 3

            def submit():
                try:
                    return h.bulk_action("submit", ticket, "owner")["count"]
                except SecurityBoundaryError as exc:
                    return exc.code
            with ThreadPoolExecutor(2) as pool:
                attempts = [pool.submit(submit) for _ in range(2)]
                self.assertCountEqual([attempt.result() for attempt in attempts], [2, "NVR_CONFIRMATION_INVALID"])
            self.assertEqual(h.bulk_preview(picked, "owner"), {"count": 0, "challenge": None})
            self.assertEqual(h.bulk_preview(day), {"count": 1})
        self.assertCountEqual([r[0] for r in db.execute("SELECT id FROM recordings WHERE format='h264' AND archived=1")],
                              ["other-minute", "other-day", "other-camera"])
        # A second index row can share a retained original. It stays in the
        # browsing list, but upstream retention cannot claim its physical file.
        for alias in ("other-minute", "other-camera"):
            with self.assertRaises(sqlite3.IntegrityError), db:
                db.execute("DELETE FROM recordings WHERE id=?", (alias,))
        self.engine.add("reindexed", self.src, cam="other")
        self.assertIsNone(db.execute("SELECT id FROM recordings WHERE id='reindexed'").fetchone())
        self.assertEqual((self.src.read_bytes(), second.read_bytes()), (self.data, b"second original"))

    def test_bulk_release_rejects_changed_snapshot_expiry_and_cancelled_confirmation(self):
        h, db = self.media.history, self.engine.db
        db.execute("ALTER TABLE recordings ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")
        db.commit()
        day = {"cameraId": "cam", "date": "2026-01-01"}
        def init():
            challenge = h.bulk_preview(day, "owner")["challenge"]
            return {k: challenge[k] for k in ("challengeId", "issuedAtMs", "nonce")}
        with patch("hub.services.nvr_history.time.monotonic", return_value=100) as timer, \
             patch("hub.services.nvr_history.time.time", return_value=5000) as wall:
            first = init()
            h.bulk_action("confirm", {**first, "confirmed": True}, "owner")
            # Replacing a row leaves the count the same. No replacement or
            # surviving row may be released on the strength of the old preview.
            with db:
                db.execute("UPDATE recordings SET id='replacement' WHERE id='first'")
            timer.return_value += 3
            with self.assertRaises(SecurityBoundaryError) as error:
                h.bulk_action("submit", first, "owner")
            self.assertEqual(error.exception.code, "NVR_RECORDING_CHANGED")
            self.assertEqual(h.bulk_preview(day), {"count": 1})
            for clock in (timer, wall):
                ticket = init()
                clock.return_value += 300
                with self.assertRaises(SecurityBoundaryError) as error:
                    h.bulk_action("confirm", {**ticket, "confirmed": True}, "owner")
                self.assertEqual(error.exception.code, "NVR_CONFIRMATION_EXPIRED")
            ticket = init()
            self.assertEqual(h.bulk_action("cancel", ticket, "owner"), {"cancelled": True})
            with self.assertRaises(SecurityBoundaryError):
                h.bulk_action("submit", ticket, "owner")
            ticket = init()
            with self.assertRaises(SecurityBoundaryError):
                h.bulk_action("confirm", {**ticket, "confirmed": 1}, "owner")
            with self.assertRaises(SecurityBoundaryError):
                h.bulk_action("confirm", {**ticket, "confirmed": True}, "owner")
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
             patch("hub.services.nvr_media.inspect_original", side_effect=AssertionError("list parsed audio")), \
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

    def test_calendar_and_coverage_exclude_zero_nanosecond_midnight_boundary(self):
        self.engine.db.execute("DELETE FROM recordings")
        self.engine.add("ends_at_midnight", self.src, start="2026-01-01 23:59:50",
                        end="2026-01-02 00:00:00.000000000")
        self.assertEqual(self.media.days({"cameraId":"cam","month":"2026-01"})["days"], ["2026-01-01"])
        day = {"cameraId":"cam", "date":"2026-01-02"}
        self.assertEqual(self.media.timeline(day)["segments"], [])
        self.assertEqual(self.media.history.coverage(day)["coverage"], [])

    def test_missing_live_cache_does_not_abort_reaper(self):
        import time
        from unittest.mock import Mock
        from hub.services.nvr_renditions import Renditions
        renditions = Renditions(self.engine, self.engine.sandbox)
        missing = self.engine.state_dir / "absent-live"
        idle = self.engine.state_dir / "idle-live"
        idle.mkdir()
        a, b = Mock(), Mock()
        a.poll.return_value = b.poll.return_value = None
        renditions.live = {("a","main"): [a,missing,time.monotonic()],
                           ("b","main"): [b,idle,time.monotonic()-120]}
        with patch.object(renditions.closed, "wait", side_effect=[False, True]):
            renditions._reap()
        self.assertFalse(renditions.live)
        a.terminate.assert_called_once()
        b.terminate.assert_called_once()

    def test_bounded_keyframe_overrun_for_single_clip_export(self):
        self.engine.add("late-keyframe",self.src,start="2026-01-10 00:00:00",end="2026-01-10 00:10:02")
        with patch.object(self.media.renditions,"export",return_value=(self.src,self.src.stat())) as export:
            self.media.prepare_download({"recordingId":"late-keyframe","mode":"compat_aac"})
            export.assert_called_once()

    def test_extending_legacy_playlist_leases_never_shortens_existing_lease(self):
        directory=self.engine.state_dir/"cache"
        directory.mkdir()
        with patch("hub.services.nvr_renditions.time.monotonic", return_value=100):
            self.media.renditions.extend_leases([directory], seconds=180)
        with patch("hub.services.nvr_renditions.time.monotonic",return_value=110):
            self.media.renditions.pin(directory)
        self.assertEqual(self.media.renditions.leases[directory],280)

    def test_media_slots_leave_control_capacity_and_started_response_is_not_rewritten(self):
        from unittest.mock import Mock
        from hub.services.nvr_service import NvrRequestHandler
        handler=object.__new__(NvrRequestHandler)
        handler.path="/apps/nvr/media/live/cam/ws"
        handler.command="GET"
        server=Mock()
        server.uid_num="10001"; server.max_concurrent_requests=16
        server._active_media_lock=threading.Lock()
        server._active_media_streams=14
        handler.server=server
        handler._authorize_media=Mock(return_value=None)
        handler._send_json=Mock()
        handler.send_error=Mock()
        self.assertTrue(handler._media_request())
        self.assertEqual(handler._send_json.call_args.args[0],503)
        server.media.serve.assert_not_called()

        server._active_media_streams=13
        def broken_stream(*args):
            handler._media_response_started=True
            raise OSError("synthetic read interruption after headers")
        server.media.serve.side_effect=broken_stream
        handler._send_json.reset_mock()
        self.assertTrue(handler._media_request())
        self.assertEqual(server._active_media_streams,13)
        self.assertTrue(handler.close_connection)
        handler._send_json.assert_not_called()
        handler.send_error.assert_not_called()

    def test_active_native_live_grant_checks_revocation_without_shortening_session(self):
        from unittest.mock import Mock
        from hub.services.nvr_service import NvrRequestHandler, MEDIA_COOKIE
        handler=object.__new__(NvrRequestHandler)
        server=Mock()
        server.health_only=False
        server.user_id="u10001"
        server.installation.return_value="projection"
        server.media_signature.return_value="fixture"
        server.revocations.epoch=1
        server.revocations.is_digest_revoked.return_value=False
        handler.server=server
        handler.headers={"Cookie":f"{MEDIA_COOKIE}=100.700.u10001.projection.1.projection.digest.fixture"}
        with patch("hub.services.nvr_service.time.time",return_value=120), patch("hub.services.nvr_service.time.monotonic",return_value=1):
            check=handler._authorize_media("projection")
            self.assertTrue(check())
        with patch("hub.services.nvr_service.time.time",return_value=900), patch("hub.services.nvr_service.time.monotonic",return_value=4):
            self.assertTrue(check())  # regular connected viewing isn't cut at grant expiry
        server.revocations.is_digest_revoked.return_value=True
        with patch("hub.services.nvr_service.time.monotonic",return_value=7):
            self.assertFalse(check())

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
        self.assertEqual(inspect_original(clip, clip.stat())[0], "pcm_alaw")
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
            self.assertEqual(inspect_original(output, output.stat())[0], "aac")
            download = Response(headers={"Range": "bytes=0-7"})
            self.media.serve(download, "/media/recordings/g711/file", {"mode": "compat_aac"})
            self.assertEqual((download.status, download.wfile.getvalue()), (206, output.read_bytes()[:8]))
            replacement = output.with_name("replacement.mp4")
            shutil.copy2(output, replacement)
            os.replace(replacement, output)
            with self.assertRaises(SecurityBoundaryError) as error:
                self.media.serve(Response(), "/media/recordings/g711/file", {"mode": "compat_aac"})
            self.assertEqual(error.exception.code, "NVR_EXPORT_MISSING")
            self.assertEqual(source_bytes, clip.read_bytes())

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
                    with patch("hub.services.nvr_media.PLAYLIST_FETCH_WORKERS", 1):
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

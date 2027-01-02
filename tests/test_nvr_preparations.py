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

from shared.plugin_runtime.notification_reporter import HubNotificationReporter
from shared.plugin_runtime.security import SecurityBoundaryError
from hub.services.nvr_media import PLAYLIST_FETCH_WORKERS, NvrMedia, inspect_original
from hub.services.nvr_renditions import VOD_IDLE
from tests._helpers import start_test_server
from tests.test_nvr_media import RecordingIndex, Response, SAMPLE_MP4


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "real media tools required")
class NvrPreparationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Encode once. Each test writes its own copies to exercise replacement and deletion.
        cls.clips = []
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sample.mp4"
            for frequency in (440, 660):
                cls.make_clip(path, frequency=frequency)
                cls.clips.append(path.read_bytes())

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
        self.directory = self.engine.directory / "cam"
        self.directory.mkdir()
        self.sources = []
        self.start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.source_starts = [self.start + timedelta(seconds=2*index) for index in range(2)]
        for index, clip in enumerate(self.clips):
            source = self.directory / f"original{index}.mp4"
            source.write_bytes(clip)
            self.sources.append(source)
            self.engine.add(f"clip{index}", source,
                            start=(self.start + timedelta(seconds=2*index)).strftime("%Y-%m-%d %H:%M:%S"),
                            end=(self.start + timedelta(seconds=2*index+2)).strftime("%Y-%m-%d %H:%M:%S"))
        self.engine.db.execute("UPDATE recordings SET duration=2.0")
        self.engine.db.commit()
        # Only the upstream sample-table index is simulated. Codec conversion,
        # concatenation, published files and output decoding below are real.
        mocked = patch.object(self.media, "_fetch_playlist", side_effect=self.native_playlist)
        mocked.start()
        self.addCleanup(mocked.stop)

    @staticmethod
    def make_clip(path, *, frequency=440, width=128, duration=2):
        subprocess.run([shutil.which("ffmpeg"), "-v", "error", "-y", "-f", "lavfi", "-i",
                        f"testsrc2=size={width}x96:rate=10", "-f", "lavfi", "-i",
                        f"sine=frequency={frequency}:sample_rate=8000", "-t", str(duration), "-c:v", "libx264",
                        "-g", "10", "-keyint_min", "10", "-sc_threshold", "0", "-bf", "0",
                        "-c:a", "pcm_alaw", "-f", "mov", str(path)], check=True, capture_output=True)

    def native_playlist(self, path):
        query = parse_qs(urlsplit(path).query)
        stamp = query["start"][0]
        index = self.source_starts.index(datetime.fromisoformat(stamp.replace("Z", "+00:00")))
        self.assertEqual(query["recordingId"], [f"clip{index}"])
        prefix = f"/api/cameras/cam/playback/clip{index}/"
        return (f'#EXTM3U\n#EXT-X-MAP:URI="{prefix}init.mp4"\n'
                f'#EXTINF:1.000000,\n{prefix}f0-9.m4s\n#EXTINF:1.000000,\n{prefix}f10-19.m4s\n#EXT-X-ENDLIST\n')

    def request(self, offset=.5, end=3.2):
        return {"cameraId":"cam", "from":(self.start + timedelta(seconds=offset)).isoformat(),
                "to":(self.start + timedelta(seconds=end)).isoformat()}

    def wait_result(self, ref):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            result = self.media.preparations.status(ref)
            if result["state"] in ("ready", "failed", "cancelled"):
                return result
            time.sleep(.02)
        self.fail("Preparation did not finish within the bounded test window")

    def assert_real_video_and_sound(self, source, minimum_seconds=3):
        pcm = subprocess.run(
            [shutil.which("ffmpeg"), "-v", "error", "-y", "-protocol_whitelist", "file,crypto,data",
             "-i", str(source), "-map", "0:v:0", "-f", "null", os.devnull,
             "-map", "0:a:0", "-ac", "1", "-ar", "8000", "-f", "s16le", "pipe:1"],
            check=True, capture_output=True, timeout=15,
        ).stdout
        samples = struct.unpack("<" + "h" * (len(pcm)//2), pcm)
        self.assertGreater(len(samples), 8000 * minimum_seconds)
        self.assertGreater(sum(sample*sample for sample in samples)/len(samples), 10000)

    def test_prepared_periods_decode_and_export_covers_two_originals(self):
        requested = self.request()
        ref = self.media.preparations.prepare(requested)["jobId"]
        result = self.wait_result(ref)
        self.assertEqual(result["state"], "ready", result)
        self.assertEqual([entry["recordingId"] for entry in result["entries"]], ["clip0", "clip1"])
        self.assertEqual(result["entries"][0]["mediaStartSec"], 0)
        self.assertEqual(result["entries"][1]["mediaStartSec"], result["entries"][0]["mediaEndSec"])
        self.assertEqual(result["actualRange"], {"from":"2026-01-01T00:00:00Z", "to":"2026-01-01T00:00:04Z"})
        response = Response()
        self.media.serve(response, f"/media/prepared/{ref}/index.m3u8", {})
        playlist = response.wfile.getvalue().decode()
        self.assertEqual(playlist.count("#EXT-X-DISCONTINUITY"), 1)
        self.assertEqual(playlist.count("#EXT-X-PROGRAM-DATE-TIME"), 2)
        self.assertIn("#EXT-X-ENDLIST", playlist)
        job = self.media.preparations.refs[ref]

        def local_uri(uri):
            path, _ = job.assets[uri]
            return Path(path).relative_to(self.root).as_posix()

        local = []
        for line in playlist.splitlines():
            if line.startswith("#"):
                line = re.sub(r'URI="([^"]+)"', lambda match: f'URI="{local_uri(match[1])}"', line)
            elif line:
                line = local_uri(line)
            local.append(line)
        local_manifest = self.root / "playback.m3u8"
        local_manifest.write_text("\n".join(local) + "\n")
        for directory in {directory for _, directory in job.assets.values()}:
            self.assert_real_video_and_sound(directory / "index.m3u8", minimum_seconds=1.5)
        packets = json.loads(subprocess.run([shutil.which("ffprobe"), "-v", "error", "-show_packets",
                                            "-of", "json", str(local_manifest)],
                                           check=True, capture_output=True, timeout=15).stdout)["packets"]
        self.assertGreaterEqual(sum(packet["codec_type"] == "video" for packet in packets), 38)
        self.assertGreaterEqual(sum(packet["codec_type"] == "audio" for packet in packets), 30)
        # These assertions prove both resources decode and both periods reach
        # the assembled playlist. FFmpeg's HLS demuxer does not consistently
        # honor fMP4 timestamp resets at DISCONTINUITY; stable browser/MSE
        # playback and second-period sound remain a separate browser gate.

        if os.name == "posix":
            export_ref = self.media.preparations.prepare(requested, export=True)["jobId"]
            exported = self.wait_result(export_ref)
            self.assertEqual(exported["state"], "ready", exported)
            download = exported["download"]
            logical_prefix = "/pool0/data/"
            self.assertTrue(download["fileServicePath"].startswith(logical_prefix))
            path = self.engine.sandbox.data_root / download["fileServicePath"][len(logical_prefix):]
            self.assertIn("导出", path.name)
            self.assertEqual(path.stat().st_size, download["size"])
            self.assertEqual(inspect_original(path, path.stat())[0], "aac")
            self.assert_real_video_and_sound(path)
            # A renamed export belongs to the user. Repeating the same range
            # must publish a usable file again without touching their copy.
            moved = path.with_name("kept.mp4")
            path.rename(moved)
            previous_job = self.media.preparations.refs[export_ref]
            export_ref = self.media.preparations.prepare(requested, export=True)["jobId"]
            self.assertIsNot(self.media.preparations.refs[export_ref], previous_job)
            replacement = self.wait_result(export_ref)
            self.assertEqual(replacement["state"], "ready", replacement)
            path = self.engine.sandbox.data_root / replacement["download"]["fileServicePath"][len(logical_prefix):]
            self.assertTrue(path.is_file())
            self.assertTrue(moved.is_file())
        shared_ref = self.media.preparations.prepare(requested)["jobId"]
        directories = {directory for _, directory in job.assets.values()}
        self.media.preparations.cancel(ref)
        self.assertTrue(all(directory in self.media.renditions.leases for directory in directories))
        self.media.preparations.cancel(shared_ref)
        self.assertTrue(all(directory not in self.media.renditions.leases for directory in directories))
        self.assertEqual([source.read_bytes() for source in self.sources], self.clips)
        if os.name == "posix":
            # A completed export is an independent user file; normal source
            # retention must not make its download fail afterward.
            for source in self.sources:
                source.unlink()
            response = Response(headers={"Range":"bytes=0-1023"})
            self.media.serve(response, f"/media/prepared/{export_ref}/export.mp4", {})
            self.assertEqual(response.status, 206)
            self.assertEqual(response.wfile.getvalue(), path.read_bytes()[:1024])

    def test_invalid_replacement_fails_playback_and_export_before_queueing_native_work(self):
        original = self.sources[0].read_bytes()
        self.sources[0].write_bytes(bytes(len(original)))
        manager = self.media.preparations
        for export in (False, True):
            ref = manager.prepare(self.request(), export=export)["jobId"]
            result = self.wait_result(ref)
            self.assertEqual((result["state"], result["error"]["code"]), ("failed", "NVR_INVALID_RECORDING"))
        self.media._fetch_playlist.assert_not_called()
        self.sources[0].write_bytes(original)
        self.assertEqual(self.wait_result(manager.prepare(self.request())["jobId"])["state"], "ready")

    @unittest.skipUnless(os.name == "posix", "POSIX /proc/self/fd and atomic directory-fd export publication required")
    def test_export_rejects_real_codec_parameter_change(self):
        self.make_clip(self.sources[1], width=160)
        self.engine.db.execute("UPDATE recordings SET file_size=? WHERE id='clip1'", (self.sources[1].stat().st_size,))
        self.engine.db.commit()
        ref = self.media.preparations.prepare(self.request(), export=True)["jobId"]
        result = self.wait_result(ref)
        self.assertEqual(result["state"], "failed", result)
        self.assertEqual(result["error"]["code"], "NVR_EXPORT_CODEC_CHANGE")
        self.assertNotIn("download", result)
        self.assertEqual(list((self.engine.directory / "NVR-Exports").glob("*.mp4")), [])

    def test_evicted_ready_cache_is_rebuilt_on_explicit_prepare(self):
        manager = self.media.preparations
        first = manager.prepare(self.request())["jobId"]
        self.assertEqual(self.wait_result(first)["state"], "ready")
        previous = manager.refs[first]
        for directory in {directory for _, directory in previous.assets.values()}:
            shutil.rmtree(directory)
        second = manager.prepare(self.request())["jobId"]
        self.assertIsNot(manager.refs[second], previous)
        self.assertTrue(previous.cancel.is_set())
        self.assertEqual(self.wait_result(second)["state"], "ready")
        response = Response()
        self.media.serve(response, f"/media/prepared/{second}/index.m3u8", {})
        self.assertEqual(response.status, 200)
        self.assertTrue(all(path.is_file() for path, _ in manager.refs[second].assets.values()))

        # Restoring the same original under its indexed name leaves the row
        # unchanged but invalidates the source identity of the old playback.
        restored = self.sources[0].with_suffix(".restored")
        shutil.copy2(self.sources[0], restored)
        restored.replace(self.sources[0])
        with self.assertRaises(SecurityBoundaryError):
            self.media.serve(Response(), f"/media/prepared/{second}/index.m3u8", {})
        third = manager.prepare(self.request())["jobId"]
        self.assertIsNot(manager.refs[third], manager.refs[second])
        self.assertEqual(self.wait_result(third)["state"], "ready")
        response = Response()
        self.media.serve(response, f"/media/prepared/{third}/index.m3u8", {})
        self.assertEqual(response.status, 200)

    def test_reading_first_original_keeps_later_original_available_under_cache_pressure(self):
        manager = self.media.preparations
        # Even an initial native period must renew the later AAC rendition.
        with patch.object(self.media, "_vod_mode", side_effect=(None, "aac")):
            ref = manager.prepare(self.request())["jobId"]
            self.assertEqual(self.wait_result(ref)["state"], "ready")
        renditions = self.media.renditions
        cache = renditions._cache()
        total = sum(p.stat().st_size for directory in cache.iterdir() for p in directory.iterdir())
        now = time.monotonic()
        self.media.serve(Response("HEAD"), f"/media/prepared/{ref}/index.m3u8", {})
        with patch("time.monotonic", return_value=now + VOD_IDLE - 5), patch.object(self.media, "_relay") as relay:
            handler = Response()
            self.media.serve(handler, f"/media/prepared/{ref}/0/f0-9.m4s", {})
            relay.assert_called_once_with(handler, "/api/cameras/cam/playback/clip0/f0-9.m4s")
        with patch("time.monotonic", return_value=now + VOD_IDLE + 5), \
                patch("hub.services.nvr_renditions.CACHE_LIMIT", total):
            with self.assertRaises(SecurityBoundaryError) as error:
                renditions._reserve(cache, 1)
            self.assertEqual(error.exception.code, "NVR_CACHE_LIMIT")
            response = Response()
            self.media.serve(response, f"/media/prepared/{ref}/1/init.mp4", {})
            self.assertEqual(response.status, 200)
            self.assertGreater(len(response.wfile.getvalue()), 0)
        with patch("time.monotonic", return_value=now + 2 * VOD_IDLE + 10), \
                patch("hub.services.nvr_renditions.CACHE_LIMIT", total):
            renditions._reserve(cache, 1)
            self.assertFalse(any(cache.iterdir()))

    @unittest.skipUnless(os.name == "posix", "POSIX pass_fds descriptor inheritance required")
    def test_external_output_descriptor_is_bounded_during_conversion(self):
        work = self.root / "empty-work"
        work.mkdir()
        output = self.root / "external.partial"
        with output.open("w+b") as stream:
            args = [sys.executable, "-c", "import os,sys,time; os.write(int(sys.argv[1]), b'x'*4096); time.sleep(10)",
                    str(stream.fileno())]
            started = time.monotonic()
            with self.assertRaises(SecurityBoundaryError) as error:
                self.media.renditions._run(args, work, 1024, 5, (stream.fileno(),), output_fd=stream.fileno())
            self.assertEqual(error.exception.code, "NVR_CACHE_LIMIT")
            self.assertGreater(os.fstat(stream.fileno()).st_size, 1024)
            self.assertLess(time.monotonic() - started, 3)

    def test_clock_overlap_keeps_new_frames_in_the_boundary_keyframe(self):
        self.source_starts[1] = self.start + timedelta(seconds=1.99)
        self.engine.db.execute("UPDATE recordings SET started_at=?,ended_at=? WHERE id='clip1'",
                               (self.source_starts[1].strftime("%Y-%m-%d %H:%M:%S.%f"),
                                (self.source_starts[1]+timedelta(seconds=2)).strftime("%Y-%m-%d %H:%M:%S.%f")))
        self.engine.db.commit()
        ref = self.media.preparations.prepare(self.request())["jobId"]
        result = self.wait_result(ref)
        self.assertEqual(result["state"], "ready", result)
        self.assertEqual(result["gaps"], [])
        self.assertEqual(result["overlaps"], [{"startTime":"2026-01-01T00:00:01.990000Z", "endTime":"2026-01-01T00:00:02Z"}])
        self.assertEqual(result["entries"][1]["startTime"], "2026-01-01T00:00:01.990000Z")
        self.assertEqual(result["entries"][1]["mediaEndSec"] - result["entries"][1]["mediaStartSec"], 2)

    def test_continuous_window_hands_off_at_track_changes_in_both_directions(self):
        silent = self.root / "silent.mp4"
        subprocess.run([shutil.which("ffmpeg"), "-v", "error", "-i", str(self.sources[0]),
                        "-c:v", "copy", "-an", str(silent)], check=True, capture_output=True)
        manager = self.media.preparations
        for silent_index, second_start in ((0, 2.25), (1, 1.99)):
            with self.subTest(silent_index=silent_index):
                self.source_starts[1] = self.start + timedelta(seconds=second_start)
                for i, path in enumerate(self.sources):
                    path.write_bytes(silent.read_bytes() if i == silent_index else self.clips[i])
                    start = self.source_starts[i]
                    # The first file's media is shorter than its index interval, as on the camera.
                    end = start + timedelta(seconds=2 if i else 2.04)
                    self.engine.db.execute("UPDATE recordings SET started_at=?,ended_at=?,file_size=? WHERE id=?",
                                           (start.strftime("%Y-%m-%d %H:%M:%S.%f"), end.strftime("%Y-%m-%d %H:%M:%S.%f"),
                                            path.stat().st_size, f"clip{i}"))
                self.engine.db.commit()
                request = self.request()
                full_ref = manager.prepare(request)["jobId"]
                window_ref = manager.prepare({**request, "continuous": True})["jobId"]
                full, window = self.wait_result(full_ref), self.wait_result(window_ref)
                self.assertEqual(full["state"], "ready", full)
                self.assertEqual(window["state"], "ready", window)
                self.assertEqual([e["recordingId"] for e in full["entries"]], ["clip0", "clip1"])
                self.assertNotIn("resumeFrom", full)
                self.assertEqual(window["entries"], full["entries"][:1])
                self.assertEqual(window["actualRange"]["to"], "2026-01-01T00:00:02Z")
                self.assertEqual(window["gaps"], [])
                self.assertEqual(datetime.fromisoformat(window["resumeFrom"].replace("Z", "+00:00")),
                                 self.start + timedelta(seconds=max(2, second_start)))
                tail = self.wait_result(manager.prepare({**request, "from": window["resumeFrom"],
                                                         "continuous": True})["jobId"])
                self.assertEqual(tail["state"], "ready", tail)
                self.assertEqual([e["recordingId"] for e in tail["entries"]], ["clip1"])
                self.assertEqual(tail["entries"][0]["startTime"], full["entries"][1]["startTime"])

        def continuous(start, end):
            ref = manager.prepare({**self.request(start, end), "continuous": True})["jobId"]
            result = self.wait_result(ref)
            self.assertEqual(result["state"], "ready", result)
            return result

        # A partial file must continue at its next GOP. The final GOP can
        # cross the requested end and overlap a file outside this query.
        partial = continuous(0, .8)
        self.assertNotIn("resumeFrom", partial)
        self.assertEqual(partial["actualRange"]["to"], "2026-01-01T00:00:01Z")
        def move_second(seconds):
            start = self.source_starts[1] = self.start + timedelta(seconds=seconds)
            end = start + timedelta(seconds=2)
            self.engine.db.execute("UPDATE recordings SET started_at=?,ended_at=? WHERE id='clip1'",
                                   (start.strftime("%Y-%m-%d %H:%M:%S.%f"), end.strftime("%Y-%m-%d %H:%M:%S.%f")))
            self.engine.db.commit()

        for window_end, second_start in ((1.5, 1.99), (1.75, 2.025)):
            move_second(second_start)
            overlap = continuous(1, window_end)
            at = (datetime.fromisoformat(overlap["resumeFrom"]) - self.start).total_seconds()
            self.assertEqual(at, max(2, second_start))
            self.assertEqual(continuous(at, 3)["entries"][0]["recordingId"], "clip1")

        # A motion gap exceeds the entire prefetch window. Follow the same
        # locate -> prepare route the player uses at the exclusive end.
        move_second(300)
        for fraction, cursor, browser_ms in (("04", "040000", 40), ("040000", "040000", 40),
                                             ("040000125", "040001", 41)):
            with self.subTest(index_fraction=fraction):
                self.engine.db.execute("UPDATE recordings SET ended_at=? WHERE id='clip0'",
                                       ("2026-01-01 00:00:02." + fraction,))
                self.engine.db.commit()
                head = continuous(0, 12)
                self.assertEqual(head["actualRange"]["to"], "2026-01-01T00:00:02Z")
                self.assertEqual(head["resumeFrom"], f"2026-01-01T00:00:02.{cursor}Z")
                for next_at in (head["resumeFrom"], f"2026-01-01T00:00:02.{browser_ms:03}Z"):
                    segment = self.media.history.locate({"cameraId": ["cam"], "at": [next_at]})["segment"]
                    self.assertEqual(segment["id"], "clip1")
                at = (datetime.fromisoformat(segment["startTime"]) - self.start).total_seconds()
                self.assertEqual(continuous(at, at + 36)["entries"][0]["recordingId"], "clip1")

    def test_cancelled_viewer_does_not_cancel_shared_work_and_queue_is_bounded(self):
        started, release = threading.Event(), threading.Event()

        def build(job):
            started.set()
            if not release.wait(5):
                raise AssertionError("Test worker was not released")
            job.result = {"durationSeconds":1}

        manager = self.media.preparations
        with patch.object(manager, "_build", side_effect=build) as builder:
            try:
                first = manager.prepare(self.request())["jobId"]
                self.assertTrue(started.wait(2))
                second = manager.prepare(self.request())["jobId"]
                self.assertNotEqual(first, second)
                self.assertIs(manager.refs[first], manager.refs[second])
                manager.cancel(first)
                self.assertFalse(manager.refs[second].cancel.is_set())
                # Superseded seeks must release pending capacity immediately,
                # even while a different viewer's conversion is still active.
                for index in range(40):
                    stale = manager.prepare(self.request(.51 + index / 1000))["jobId"]
                    manager.cancel(stale)
                for offset in (.6, .7, .8, .9):
                    manager.prepare(self.request(offset))
                with self.assertRaises(SecurityBoundaryError) as error:
                    manager.prepare(self.request(1.0))
                self.assertEqual(error.exception.code, "NVR_MEDIA_BUSY")
                self.assertEqual(builder.call_count, 1)
                release.set()
                self.assertEqual(self.wait_result(second)["state"], "ready")
            finally:
                release.set()
                manager.close()

    def test_rendition_cache_hit_does_not_wait_for_unrelated_conversion(self):
        renditions = self.media.renditions
        cached = renditions.vod(self.sources[0], "aac", offset=0, duration=1, source_seconds=2)
        entered, release, hit_done = threading.Event(), threading.Event(), threading.Event()
        failures = []
        original_run = renditions._run

        def blocked(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise AssertionError("Test conversion was not released")
            return original_run(*args, **kwargs)

        def other_conversion():
            try:
                renditions.vod(self.sources[1], "aac", offset=0, duration=1, source_seconds=2)
            except BaseException as exc:
                failures.append(exc)

        def hit():
            try:
                self.assertEqual(renditions.vod(self.sources[0], "aac", offset=0, duration=1, source_seconds=2), cached)
            except BaseException as exc:
                failures.append(exc)
            finally:
                hit_done.set()

        with patch.object(renditions, "_run", side_effect=blocked):
            other = threading.Thread(target=other_conversion)
            reader = threading.Thread(target=hit)
            try:
                other.start()
                self.assertTrue(entered.wait(2))
                reader.start()
                self.assertTrue(hit_done.wait(2), "A cached range waited behind an unrelated conversion")
            finally:
                release.set()
                other.join(5)
                if reader.ident is not None:
                    reader.join(5)
        self.assertFalse(other.is_alive())
        self.assertEqual(failures, [])

    def test_regular_recording_reuses_whole_file_vod_cache_across_windows(self):
        long_clip = self.directory / "regular10s.mp4"
        self.make_clip(long_clip, frequency=520, duration=10)
        start = self.start + timedelta(hours=1)
        self.engine.add("clip10", long_clip,
                        start=start.strftime("%Y-%m-%d %H:%M:%S"),
                        end=(start + timedelta(seconds=10)).strftime("%Y-%m-%d %H:%M:%S"))
        self.engine.db.execute("UPDATE recordings SET duration=10.0 WHERE id='clip10'")
        self.engine.db.commit()
        manager = self.media.preparations
        with patch.object(self.media.renditions, "_run", wraps=self.media.renditions._run) as run_mock:
            first = manager.prepare({
                "cameraId": "cam",
                "from": start.isoformat(),
                "to": (start + timedelta(seconds=5)).isoformat(),
                "continuous": True,
            })
            first_ready = first if first["state"] == "ready" else self.wait_result(first["jobId"])
            self.assertEqual(first_ready["state"], "ready")
            second = manager.prepare({
                "cameraId": "cam",
                "from": (start + timedelta(seconds=5)).isoformat(),
                "to": (start + timedelta(seconds=10)).isoformat(),
                "continuous": True,
            })
            self.assertEqual(second["state"], "ready")
            self.assertEqual(run_mock.call_count, 1)
            self.assertEqual(manager.refs[first["jobId"]].directories, manager.refs[second["jobId"]].directories)
            self.assertEqual(first_ready["entries"][0]["recordingId"], "clip10")
            self.assertEqual(second["entries"][0]["recordingId"], "clip10")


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
                    ), patch("hub.services.nvr_media.PLAYLIST_FETCH_WORKERS", 1):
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

        with patch("hub.services.nvr_media.inspect_original", side_effect=fake_inspect), \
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

    def test_preparation_fails_fast_and_preserves_precheck_error_order(self):
        from hub.services.nvr_media import PLAYLIST_FETCH_WORKERS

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
        from hub.services.nvr_media import PLAYLIST_FETCH_WORKERS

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
        from hub.services.nvr_media import PLAYLIST_FETCH_WORKERS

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
                    patch("hub.services.nvr_media.inspect_original", side_effect=fake_inspect),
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
        from hub.services.nvr_media import PLAYLIST_FETCH_WORKERS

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
                    patch("hub.services.nvr_preparations.VOD_LIMIT", 3 * 1024 * 1024),
                    patch.object(
                        self.media,
                        "_connection",
                        side_effect=lambda: http.client.HTTPConnection(*upstream.server_address, timeout=15),
                    ),
                    patch("hub.services.nvr_media.inspect_original", side_effect=fake_inspect),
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

"""Tests for cleanup notifications and index preservation when NVR recording pools go offline or change."""

from contextlib import closing
from pathlib import Path
import json
import os
import shutil
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from hub.security import DataPoolSandbox, SecurityBoundaryError
from hub.services.nvr_engine import ManagedNvrEngine
from hub.services.nvr_media import NvrMedia
from hub.services.nvr_missing_cleanup import MissingRecordingCleanup
from hub.services.nvr_sqlite import make_sqlite_error


class MissingRecordingCleanupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        work = Path(tmp.name)
        self.sandbox = DataPoolSandbox(work / "pool", "u100", require_ready=True)
        self.sandbox.data_root.mkdir(parents=True)
        self.engine = ManagedNvrEngine(work / "state", self.sandbox, work / "unused")
        self.addCleanup(self.engine.close)
        for name in ("Earlier", "Current"):
            library = self.sandbox.data_root / name
            library.mkdir()
            self.engine.configure_storage({"recordingDir": self.sandbox.default_logical_root + "/" + name,
                                           "retentionDays": 30, "diskThresholdPercent": 85})
            with closing(sqlite3.connect(self.engine.database_path)) as db, db:
                db.execute("CREATE TABLE recordings(id TEXT PRIMARY KEY, file_path TEXT, format TEXT,"
                           "ended_at TEXT, archived INTEGER DEFAULT 0)")
                for record in ("absent", "present", "unfinished"):
                    path = library / (record + ".mp4")
                    if record == "present":
                        path.touch()  # Content and length are immaterial to a filename scan.
                    db.execute("INSERT INTO recordings VALUES(?,?,?,?,0)",
                               (record, str(path), "h264", None if record == "unfinished" else "2026-12-01"))
        self.cleanup = self.new_service()

    def new_service(self):
        service = MissingRecordingCleanup(self.engine, self.sandbox)
        self.addCleanup(service.close)
        return service

    def run_scan(self, service):
        service.start({"confirmed": True})
        service.worker.join(5)
        return service.status()

    def test_all_libraries_remain_untracked_after_copy_and_notice_requires_dismissal(self):
        with self.assertRaises(SecurityBoundaryError):
            self.cleanup.start({"confirmed": "true"})
        first = self.run_scan(self.cleanup)
        self.assertEqual((first["job"]["scanned"], first["notice"]["removed"]), (4, 2))
        for library, index in self.engine.recording_indexes():
            path = self.sandbox.normalize_logical_and_host_path(library)[1] / "absent.mp4"
            path.touch()
            with closing(sqlite3.connect(index)) as db, db:
                self.assertEqual(dict(db.execute("SELECT id,format FROM recordings")),
                                 {"absent": "hub_untracked", "present": "h264", "unfinished": "h264"})
                db.execute("INSERT INTO recordings VALUES('copied',?,'h264','2026-12-01',0)", (str(path),))
                self.assertEqual(db.execute("SELECT count(*) FROM recordings").fetchone()[0], 3)
        self.cleanup.close()
        restarted = self.new_service()
        self.assertEqual(restarted.status(), first)
        second = self.run_scan(restarted)
        self.assertEqual((second["job"]["removed"], second["notice"]["runs"], second["notice"]["removed"]), (0, 2, 2))
        self.assertEqual(restarted.dismiss({"jobId": first["notice"]["id"]}), second)
        self.assertEqual(restarted.dismiss({"jobId": second["notice"]["id"]}), {"job": None, "notice": None})
        self.assertIsNone(self.new_service().status()["notice"])

    def test_offline_pool_preserves_index(self):
        self.sandbox.require_mount = True
        self.sandbox.mount_checker = lambda path: False
        status = self.run_scan(self.cleanup)
        self.assertEqual((status["job"]["status"], status["job"]["removed"], status["notice"]), ("failed", 0, None))
        with closing(sqlite3.connect(self.engine.database_path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM recordings WHERE format='h264'").fetchone()[0], 3)

    def test_cleanup_failure_logs_sqlite_errorcode_and_name(self):
        err = make_sqlite_error(8, "SQLITE_READONLY", "attempt to write a readonly database")
        with patch.object(self.engine, "open_sqlite", side_effect=err), \
                patch("hub.services.nvr_missing_cleanup._log") as mocked_log:
            status = self.run_scan(self.cleanup)
        self.assertEqual(status["job"]["status"], "failed")
        mocked_log.assert_called_once()
        _, kwargs = mocked_log.call_args[0][1], mocked_log.call_args.kwargs
        self.assertEqual(kwargs["sqlite_errorcode"], 8)
        self.assertEqual(kwargs["sqlite_errorname"], "SQLITE_READONLY")

    def test_fail_closed_when_executable_binary_lacks_sql_bridge(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        work = Path(tmp.name)
        sandbox = DataPoolSandbox(work / "pool", "u100", require_ready=True)
        (sandbox.data_root / "clips").mkdir(parents=True)
        binary = work / "bin" / "mibee-nvr"
        binary.parent.mkdir(parents=True)
        binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        binary.chmod(0o755)
        binary.with_name("mibee-nvr.capabilities.json").write_text(json.dumps({"humanArchive": 1}), encoding="utf-8")
        engine = ManagedNvrEngine(work / "state", sandbox, binary)
        self.addCleanup(engine.close)
        engine.configure_storage({"recordingDir": sandbox.default_logical_root + "/clips",
                                  "retentionDays": 30, "diskThresholdPercent": 85})
        with closing(sqlite3.connect(engine.database_path)) as db:
            db.execute("CREATE TABLE recordings(id TEXT PRIMARY KEY)")
        with self.assertRaises(sqlite3.OperationalError) as ctx:
            engine.open_sqlite(writable=False)
        self.assertEqual(getattr(ctx.exception, "sqlite_errorname", None), "NVR_SQL_BRIDGE_REQUIRED")

    def test_real_hub_sql_bridge_end_to_end_and_idle_respawn(self):
        amd64_bin = None
        for candidate in (os.environ.get("NVR_TEST_AMD64_BINARY"), "/tmp/mibee-nvr-amd64-test"):
            if candidate and Path(candidate).is_file() and os.access(candidate, os.X_OK):
                amd64_bin = Path(candidate)
                break
        if amd64_bin is None:
            self.skipTest("built amd64 mibee-nvr binary not present")

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        work = Path(tmp.name)
        sandbox = DataPoolSandbox(work / "pool", "u100", require_ready=True)
        clips = sandbox.data_root / "Clips"
        clips.mkdir(parents=True)
        real_state = work / "real-state"
        mounted_state = work / "mounted-state"
        real_state.mkdir()
        mounted_state.symlink_to(real_state)

        binary = work / "bin" / "mibee-nvr"
        binary.parent.mkdir(parents=True)
        shutil.copy2(amd64_bin, binary)
        binary.chmod(0o755)
        binary.with_name("mibee-nvr.capabilities.json").write_text(
            json.dumps({"humanArchive": 1, "wallClockSegments": 1, "sqlBridge": 1, "version": "v0.15.0-hub.10"}),
            encoding="utf-8",
        )

        with patch.dict(os.environ, {"NVR_ENGINE_STATE": str(mounted_state)}):
            engine = ManagedNvrEngine(real_state, sandbox, binary)
        self.addCleanup(engine.close)
        engine.sqlite_bridge.idle_ms = 200
        engine.configure_storage({
            "recordingDir": sandbox.default_logical_root + "/Clips",
            "retentionDays": 30,
            "diskThresholdPercent": 85,
            "deviceTimeZone": "America/New_York",
        })
        probe_ok = {
            "main": {"available": True, "videoCodec": "h264", "error": None},
            "sub": {"available": False, "error": None},
        }
        with patch("hub.services.nvr_engine._probe_pair", return_value=probe_ok):
            cam = engine.save_camera(
                {"name": "Front", "mainUrl": "rtsp://192.0.2.2/main", "audioEnabled": False}
            )["camera"]
        cam_id = cam["id"]
        cam_dir = clips / cam["archiveDirectory"]
        cam_dir.mkdir(parents=True, exist_ok=True)
        keep_path = cam_dir / "keep.mp4"
        keep_path.write_bytes(b"mp4data")
        keep_path2 = cam_dir / "keep2.mp4"
        keep_path2.write_bytes(b"mp4data2")
        missing_path = cam_dir / "missing.mp4"

        with closing(sqlite3.connect(engine.database_path)) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE recordings(id TEXT PRIMARY KEY, camera_id TEXT, file_path TEXT, "
                       "format TEXT, started_at DATETIME, ended_at DATETIME, duration REAL, "
                       "file_size INTEGER, archived INTEGER DEFAULT 0)")
            # Include nanosecond timestamps and America/New_York fall-back DST repeated hour (01:30 twice).
            db.executemany(
                "INSERT INTO recordings VALUES(?,?,?,?,?,?,?,?,0)",
                [
                    ("dst1", cam_id, str(keep_path), "h264", "2026-11-01 05:30:00.123456789", "2026-11-01 05:30:30", 30.0, 7),
                    ("dst2", cam_id, str(keep_path2), "h264", "2026-11-01 06:30:00.987654321", "2026-11-01 06:30:30", 30.0, 8),
                    ("gone", cam_id, str(missing_path), "h264", "2026-11-01 07:00:00", "2026-11-01 07:00:30", 30.0, 9),
                ],
            )

        media = NvrMedia(engine, sandbox)
        self.addCleanup(media.close)
        # Timeline keyset pagination and bounds preserve nanosecond precision (no DATETIME munging).
        page1 = media.timeline({"cameraId": cam_id, "date": "2026-11-01", "limit": "1"})
        self.assertEqual(([s["id"] for s in page1["segments"]], page1["hasMore"]), (["dst1"], True))
        page2 = media.timeline({"cameraId": cam_id, "date": "2026-11-01", "limit": "1", "cursor": page1["nextCursor"]})
        self.assertEqual([s["id"] for s in page2["segments"]], ["dst2"])
        # History local_clock DST repeated-hour query & calendar days.
        day_list = media.history.list({"cameraId": cam_id, "date": "2026-11-01", "hour": "1", "minute": "30"})
        self.assertEqual([s["id"] for s in day_list["segments"]], ["dst1", "dst2"])
        self.assertEqual(media.days({"cameraId": cam_id, "month": "2026-11"})["days"], ["2026-11-01"])

        # Missing cleanup writes triggers and archives missing recording through bridge.
        cleanup = MissingRecordingCleanup(engine, sandbox)
        self.addCleanup(cleanup.close)
        status = self.run_scan(cleanup)
        self.assertEqual((status["job"]["status"], status["job"]["removed"]), ("completed", 1))
        self.assertEqual(engine.state()["engine"]["recordingCount"], 2)

        # Single-item confirm + bulk_preview/bulk_action through bridge.
        req = media.history.request({"cameraId": cam_id, "recordingId": "dst2"}, "sess")
        self.assertTrue(media.history.confirm({"confirmationId": req["confirmationId"]}, "sess")["deleted"])

        # Wait past idle_ms so bridge exits cleanly, then verify transparent respawn.
        proc = engine.sqlite_bridge._proc
        self.assertIsNotNone(proc)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and proc.poll() is None:
            time.sleep(0.05)
        self.assertEqual(proc.poll(), 0)
        bounds = media.history.bounds({"cameraId": cam_id})
        self.assertEqual(bounds["firstStart"], "2026-11-01T05:30:00.123456Z")

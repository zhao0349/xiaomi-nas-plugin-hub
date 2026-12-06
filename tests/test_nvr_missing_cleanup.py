"""Tests for cleanup notifications and index preservation when NVR recording pools go offline or change."""

from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from hub.security import DataPoolSandbox, SecurityBoundaryError
from hub.services.nvr_engine import ManagedNvrEngine
from hub.services.nvr_missing_cleanup import MissingRecordingCleanup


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

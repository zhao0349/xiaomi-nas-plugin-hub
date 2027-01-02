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

from hub.notification_reporter import HubNotificationReporter
from hub.notifications import InternalNotificationServer, NotificationCenter
from hub.security import DataPoolSandbox, SecurityBoundaryError
from adapters.nvr.runtime.xmhub_nvr.engine import ManagedNvrEngine
from adapters.nvr.runtime.xmhub_nvr.media import NvrMedia
from adapters.nvr.runtime.xmhub_nvr.missing_cleanup import MissingRecordingCleanup
from adapters.nvr.runtime.xmhub_nvr.sqlite import make_sqlite_error


class MissingRecordingCleanupTests(unittest.TestCase):
    def _disabled_reporter(self) -> HubNotificationReporter:
        rep = HubNotificationReporter("nvr", "摄像头录像", enabled=False)
        self.addCleanup(rep.close, 2.0)
        return rep

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        work = Path(tmp.name)
        self.sandbox = DataPoolSandbox(work / "pool", "u100", require_ready=True)
        self.sandbox.data_root.mkdir(parents=True)
        self.engine = ManagedNvrEngine(
            work / "state",
            self.sandbox,
            work / "unused",
            notification_reporter=self._disabled_reporter(),
        )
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
        service = MissingRecordingCleanup(
            self.engine,
            self.sandbox,
            notification_reporter=self._disabled_reporter(),
        )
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

    def test_missing_library_root_does_not_forget_records(self):
        library, index = self.engine.recording_indexes()[0]
        path = self.sandbox.normalize_logical_and_host_path(library)[1]
        path.rename(path.with_name(path.name + "-temporarily-away"))
        result = self.run_scan(self.cleanup)
        self.assertEqual(result["job"]["status"], "failed")
        with closing(sqlite3.connect(index)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM recordings WHERE format='h264'").fetchone()[0], 3)

    def test_old_cross_library_rows_do_not_block_valid_cleanup(self):
        library, index = self.engine.recording_indexes()[0]
        with closing(sqlite3.connect(index)) as db, db:
            db.executemany("INSERT INTO recordings VALUES(?,?,?,?,0)", [
                ("null-path", None, "h264", "2026-12-01"),
                ("other", str(self.sandbox.data_root / "unrelated" / "a.mp4"), "h264", "2026-12-01"),
            ])
        result = self.run_scan(self.cleanup)
        self.assertEqual((result["job"]["status"], result["job"]["removed"]), ("completed", 2))
        with closing(sqlite3.connect(index)) as db:
            self.assertEqual(dict(db.execute("SELECT id,format FROM recordings WHERE id IN ('other','null-path')")),
                             {"other": "h264", "null-path": "h264"})

    def test_cleanup_failure_logs_sqlite_errorcode_and_name(self):
        err = make_sqlite_error(8, "SQLITE_READONLY", "attempt to write a readonly database")
        with patch.object(self.engine, "open_sqlite", side_effect=err), \
                patch("adapters.nvr.runtime.xmhub_nvr.missing_cleanup._log") as mocked_log:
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
        engine = ManagedNvrEngine(
            work / "state",
            sandbox,
            binary,
            notification_reporter=self._disabled_reporter(),
        )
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

        engine_rep = self._disabled_reporter()
        with patch.dict(os.environ, {"NVR_ENGINE_STATE": str(mounted_state)}):
            engine = ManagedNvrEngine(real_state, sandbox, binary, notification_reporter=engine_rep)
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
        with patch("adapters.nvr.runtime.xmhub_nvr.engine._probe_pair", return_value=probe_ok):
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

        media = NvrMedia(engine, sandbox, notification_reporter=self._disabled_reporter())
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
        cleanup = MissingRecordingCleanup(engine, sandbox, notification_reporter=self._disabled_reporter())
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

    def test_old_bridge_worker_exit_preserves_replacement_waiters(self):
        import threading
        from adapters.nvr.runtime.xmhub_nvr.sqlite import NvrSqliteBridgePool

        class FakeProc:
            def __init__(self, stdout_r, stdin_w, stderr_r=None):
                self.stdout = stdout_r
                self.stdin = stdin_w
                self.stderr = stderr_r
                self.returncode = None

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                return self.returncode

            def kill(self):
                self.returncode = -9

        p1_out_r, p1_out_w = os.pipe()
        p1_in_r, p1_in_w = os.pipe()
        p2_out_r, p2_out_w = os.pipe()
        p2_in_r, p2_in_w = os.pipe()

        p1_stdout = os.fdopen(p1_out_r, "rb")
        p1_in_drain = os.fdopen(p1_in_r, "rb")
        p1_stdin = os.fdopen(p1_in_w, "wb", buffering=0)
        p1_out_writer = os.fdopen(p1_out_w, "wb", buffering=0)
        p2_stdout = os.fdopen(p2_out_r, "rb")
        p2_in_drain = os.fdopen(p2_in_r, "rb")
        p2_stdin = os.fdopen(p2_in_w, "wb", buffering=0)
        p2_out_writer = os.fdopen(p2_out_w, "wb", buffering=0)

        for stream in (p1_stdout, p1_in_drain, p1_stdin, p1_out_writer, p2_stdout, p2_in_drain, p2_stdin, p2_out_writer):
            self.addCleanup(stream.close)

        proc1 = FakeProc(p1_stdout, p1_stdin)
        proc2 = FakeProc(p2_stdout, p2_stdin)

        pool = NvrSqliteBridgePool(Path("/unused"), Path("/tmp"), Path("/tmp"), self.sandbox)
        t1 = threading.Thread(target=pool._read_loop, args=(proc1, bytearray()), daemon=True)
        t2 = threading.Thread(target=pool._read_loop, args=(proc2, bytearray()), daemon=True)

        with pool._lock:
            pool._proc = proc2
            _, req1, waiter1 = pool._dispatch_locked(proc1, {"op": "open", "path": "/tmp/a.db"})
            _, req2, waiter2 = pool._dispatch_locked(proc2, {"op": "open", "path": "/tmp/b.db"})

        t1.start()
        t2.start()

        # Exiting old worker proc1 must only fail waiter1 and leave replacement proc2's waiter2 intact.
        proc1.returncode = 0
        p1_out_writer.close()
        t1.join(timeout=2.0)
        self.assertFalse(t1.is_alive())

        self.assertTrue(waiter1.event.is_set())
        self.assertEqual(getattr(waiter1.error, "sqlite_errorname", None), "NVR_SQL_BRIDGE_EXITED")

        with pool._lock:
            self.assertIs(pool._proc, proc2)
            self.assertNotIn(req1, pool._waiters)
            self.assertIn(req2, pool._waiters)
        self.assertFalse(waiter2.event.is_set())
        self.assertIsNone(waiter2.error)

        # Replacement worker proc2 answers waiter2 cleanly and non-respawn RPCs reject dead workers without spawning.
        p2_out_writer.write((json.dumps({"id": req2, "ok": True, "conn": 7}) + "\n").encode("utf-8"))
        self.assertTrue(waiter2.event.wait(timeout=2.0))
        self.assertIsNone(waiter2.error)
        self.assertEqual(waiter2.resp["conn"], 7)

        proc2.returncode = 0
        p2_out_writer.close()
        t2.join(timeout=2.0)
        self.assertFalse(t2.is_alive())

        with patch.object(pool, "_spawn_locked", side_effect=AssertionError("unexpected spawn")):
            with self.assertRaises(sqlite3.OperationalError) as ctx:
                pool._exec(7, "SELECT 1", [], timeout_sec=1.0)
        self.assertEqual(getattr(ctx.exception, "sqlite_errorname", None), "NVR_SQL_BRIDGE_EXITED")

    def test_backend_notification_reporter_lifecycle_and_restart_interrupt(self):
        center = NotificationCenter()
        srv = InternalNotificationServer(("127.0.0.1", 0), center)
        srv.start()
        self.addCleanup(srv.stop)
        port = srv.server_port

        def make_reporter():
            rep = HubNotificationReporter(
                "nvr",
                "摄像头录像",
                tcp_address=("127.0.0.1", port),
                progress_min_interval_sec=0.0,
            )
            self.addCleanup(rep.close, 2.0)
            return rep

        # 1. Normal completion reports running -> succeeded with single-run removed count
        rep1 = make_reporter()
        svc1 = MissingRecordingCleanup(self.engine, self.sandbox, notification_reporter=rep1)
        self.addCleanup(svc1.close)
        done = self.run_scan(svc1)
        self.assertTrue(rep1.flush(timeout=2.0))
        items = {i["id"]: i for i in center.list_visible()}
        nid1 = f"nvr:missing-cleanup:{done['job']['id']}"
        self.assertIn(nid1, items)
        self.assertEqual(items[nid1]["ownerPluginId"], "nvr")
        self.assertEqual(items[nid1]["status"], "succeeded")
        self.assertEqual(items[nid1]["detail"], "已清除 2 条失效录像记录")

        # 2. Failure reports failed
        rep2 = make_reporter()
        svc2 = MissingRecordingCleanup(self.engine, self.sandbox, notification_reporter=rep2)
        self.addCleanup(svc2.close)
        with patch.object(self.engine, "open_sqlite", side_effect=make_sqlite_error(8, "SQLITE_READONLY", "ro")):
            failed = self.run_scan(svc2)
        self.assertTrue(rep2.flush(timeout=2.0))
        items = {i["id"]: i for i in center.list_visible()}
        nid2 = f"nvr:missing-cleanup:{failed['job']['id']}"
        self.assertEqual(items[nid2]["status"], "failed")

        # 3. Graceful close during active scan reports interrupted
        rep3 = make_reporter()
        svc3 = MissingRecordingCleanup(self.engine, self.sandbox, notification_reporter=rep3)
        svc3.batch_pause = 2.0
        started = svc3.start({"confirmed": True})
        svc3.close()
        self.assertTrue(rep3.flush(timeout=2.0))
        items = {i["id"]: i for i in center.list_visible()}
        nid3 = f"nvr:missing-cleanup:{started['job']['id']}"
        self.assertEqual(items[nid3]["status"], "interrupted")
        self.assertEqual(items[nid3]["stage"], "服务重启中断")

        # 4. Restart recovery on persisted running job reports interrupted
        state_file = self.engine.state_dir / "missing-recording-cleanup.json"
        state_file.write_text(
            json.dumps(
                {
                    "job": {"id": "persisted-run-1", "status": "running", "scanned": 12, "removed": 1},
                    "notice": None,
                }
            ),
            encoding="utf-8",
        )
        rep4 = make_reporter()
        svc4 = MissingRecordingCleanup(self.engine, self.sandbox, notification_reporter=rep4)
        self.addCleanup(svc4.close)
        self.assertTrue(rep4.flush(timeout=2.0))
        items = {i["id"]: i for i in center.list_visible()}
        self.assertEqual(items["nvr:missing-cleanup:persisted-run-1"]["status"], "interrupted")
        self.assertEqual(items["nvr:missing-cleanup:persisted-run-1"]["stage"], "服务重启中断")

    def test_start_enqueues_running_before_fast_worker_terminal(self):
        import threading

        center = NotificationCenter()
        srv = InternalNotificationServer(("127.0.0.1", 0), center)
        srv.start()
        self.addCleanup(srv.stop)
        rep = HubNotificationReporter(
            "nvr",
            "摄像头录像",
            tcp_address=("127.0.0.1", srv.server_port),
            progress_min_interval_sec=0.0,
        )
        self.addCleanup(rep.close, 2.0)

        events: list[tuple[str, str]] = []
        orig_upsert = rep.upsert

        def record_upsert(nid, **kwargs):
            events.append((nid, kwargs.get("status")))
            return orig_upsert(nid, **kwargs)

        orig_thread_start = threading.Thread.start

        def run_inline(thread_self):
            if thread_self.name == "nvr-missing-cleanup":
                thread_self._target(*thread_self._args, **thread_self._kwargs)
            else:
                orig_thread_start(thread_self)

        svc = MissingRecordingCleanup(self.engine, self.sandbox, notification_reporter=rep)
        self.addCleanup(svc.close)

        # Reproduce instant failure completing before start() returns
        with patch.object(rep, "upsert", side_effect=record_upsert), \
                patch.object(threading.Thread, "start", run_inline), \
                patch.object(self.engine, "open_sqlite", side_effect=make_sqlite_error(8, "SQLITE_READONLY", "ro")):
            res_fail = svc.start({"confirmed": True})
            svc.worker = None
        fail_nid = f"nvr:missing-cleanup:{res_fail['job']['id']}"
        self.assertEqual([st for nid, st in events if nid == fail_nid], ["running", "failed"])
        self.assertTrue(rep.flush(timeout=2.0))
        self.assertEqual({i["id"]: i for i in center.list_visible()}[fail_nid]["status"], "failed")

        # Reproduce instant success completing before start() returns
        events.clear()
        with patch.object(rep, "upsert", side_effect=record_upsert), \
                patch.object(threading.Thread, "start", run_inline), \
                patch.object(self.engine, "recording_indexes", return_value=[]):
            res_ok = svc.start({"confirmed": True})
            svc.worker = None
        ok_nid = f"nvr:missing-cleanup:{res_ok['job']['id']}"
        self.assertEqual([st for nid, st in events if nid == ok_nid], ["running", "succeeded"])
        self.assertTrue(rep.flush(timeout=2.0))
        self.assertEqual({i["id"]: i for i in center.list_visible()}[ok_nid]["status"], "succeeded")

    def test_hub_down_close_retains_running_and_redelivers_interrupted_on_restart(self):
        center1 = NotificationCenter()
        srv1 = InternalNotificationServer(("127.0.0.1", 0), center1)
        srv1.start()
        self.addCleanup(srv1.stop)
        port1 = srv1.server_port
        rep1 = HubNotificationReporter(
            "nvr",
            "摄像头录像",
            tcp_address=("127.0.0.1", port1),
            progress_min_interval_sec=0.0,
            retry_backoff_sec=(0.02, 0.02),
        )
        self.addCleanup(rep1.close, 2.0)
        svc1 = MissingRecordingCleanup(self.engine, self.sandbox, notification_reporter=rep1)
        self.addCleanup(svc1.close)
        svc1.batch_pause = 2.0
        started = svc1.start({"confirmed": True})
        job_id = started["job"]["id"]
        nid = f"nvr:missing-cleanup:{job_id}"
        self.assertTrue(rep1.flush(timeout=2.0))
        self.assertIn(nid, {i["id"] for i in center1.list_visible()})

        # Stop Hub before NVR shuts down (simulating reboot/upgrade order); repeated close() must remain idempotent
        srv1.stop()
        svc1.close()
        rep1.close(timeout=0.5)
        svc1.close()

        state_file = self.engine.state_dir / "missing-recording-cleanup.json"
        persisted = json.loads(state_file.read_text(encoding="utf-8"))
        self.assertEqual(persisted["job"]["status"], "running")

        # Restart Hub and NVR; persisted "running" job must redeliver "interrupted" and finalize on disk
        center2 = NotificationCenter()
        srv2 = InternalNotificationServer(("127.0.0.1", 0), center2)
        srv2.start()
        self.addCleanup(srv2.stop)
        rep2 = HubNotificationReporter(
            "nvr",
            "摄像头录像",
            tcp_address=("127.0.0.1", srv2.server_port),
            progress_min_interval_sec=0.0,
        )
        self.addCleanup(rep2.close, 2.0)
        svc2 = MissingRecordingCleanup(self.engine, self.sandbox, notification_reporter=rep2)
        self.addCleanup(svc2.close)
        self.assertTrue(rep2.flush(timeout=2.0))
        items2 = {i["id"]: i for i in center2.list_visible()}
        self.assertEqual(items2[nid]["status"], "interrupted")
        self.assertEqual(items2[nid]["stage"], "服务重启中断")
        self.assertEqual(json.loads(state_file.read_text(encoding="utf-8"))["job"]["status"], "failed")

        # Closing an injected enabled reporter before svc.close() returns gen=0; must not match earlier running delivery
        rep3 = HubNotificationReporter(
            "nvr",
            "摄像头录像",
            tcp_address=("127.0.0.1", srv2.server_port),
            progress_min_interval_sec=0.0,
        )
        self.addCleanup(rep3.close, 2.0)
        svc3 = MissingRecordingCleanup(self.engine, self.sandbox, notification_reporter=rep3)
        self.addCleanup(svc3.close)
        svc3.batch_pause = 2.0
        started3 = svc3.start({"confirmed": True})
        self.assertTrue(rep3.flush(timeout=2.0))
        self.assertIn(f"nvr:missing-cleanup:{started3['job']['id']}", {i["id"] for i in center2.list_visible()})
        rep3.close(timeout=1.0)
        svc3.close()
        self.assertEqual(json.loads(state_file.read_text(encoding="utf-8"))["job"]["status"], "running")

    def test_nvr_media_forwards_notification_reporter(self):
        rep = self._disabled_reporter()
        media = NvrMedia(self.engine, self.sandbox, notification_reporter=rep)
        self.addCleanup(media.close)
        self.assertIs(media.missing_cleanup._notifier, rep)
        self.assertFalse(media.missing_cleanup._owns_notifier)

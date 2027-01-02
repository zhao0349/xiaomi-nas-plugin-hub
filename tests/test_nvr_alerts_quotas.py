"""Unit tests for NVR Hub alerts, outbound webhooks, motion timeline markers, and retention quotas."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from shared.plugin_runtime.notification_reporter import HubNotificationReporter
from shared.plugin_runtime.security import DataPoolSandbox, SecurityBoundaryError
from hub.services import nvr_engine
from hub.services.nvr_alerts import (
    DEFAULT_ALERT_CONFIG,
    NvrAlertManager,
    normalize_alert_config,
    validate_webhook_url,
)
from hub.services.nvr_history import RecordingHistory
from hub.services.nvr_media import NvrMedia
from hub.services.nvr_quota import BYTES_PER_GIB, NvrQuotaPruner


class _FakeNotificationReporter:
    def __init__(self) -> None:
        self.events: list[dict] = []

    def upsert(self, notification_id: str, **kwargs):
        self.events.append({"notification_id": notification_id, **kwargs})


def _create_recordings_db(db_path: Path, rows: list[tuple]) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE recordings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                camera_id TEXT NOT NULL,
                file_path TEXT NOT NULL,
                file_size INTEGER NOT NULL,
                format TEXT NOT NULL,
                started_at TEXT NOT NULL,
                ended_at TEXT
            );
            """
        )
        for row in rows:
            conn.execute(
                "INSERT INTO recordings (camera_id, file_path, file_size, format, started_at, ended_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                row,
            )
        conn.commit()
    finally:
        conn.close()


class NvrWebhookValidationTests(unittest.TestCase):
    def test_validate_webhook_url_accepts_public_https(self):
        fake_addrinfo = [(2, 1, 6, "", ("93.184.216.34", 443))]
        with mock.patch("hub.services.nvr_alerts.socket.getaddrinfo", return_value=fake_addrinfo):
            normalized, scheme, port, host, ip = validate_webhook_url("https://hooks.example.com/nvr-alerts")
        self.assertEqual(normalized, "https://hooks.example.com/nvr-alerts")
        self.assertEqual(scheme, "https")
        self.assertEqual(port, 443)
        self.assertEqual(host, "hooks.example.com")
        self.assertEqual(ip, "93.184.216.34")

    def test_validate_webhook_url_rejects_loopback_link_local_metadata_and_creds(self):
        bad_urls = [
            "ftp://hooks.example.com/hook",
            "https://user:pass@hooks.example.com/hook",
            "http://127.0.0.1:8080/hook",
            "http://localhost/hook",
            "http://[::1]/hook",
            "http://169.254.169.254/latest/meta-data/",
            "http://[fd00:ec2::254]/latest/meta-data/",
            "http://metadata.google.internal/computeMetadata/v1/",
            "http://0.0.0.0/hook",
        ]
        for url in bad_urls:
            with self.subTest(url=url):
                with self.assertRaises(SecurityBoundaryError):
                    validate_webhook_url(url)

    def test_validate_webhook_url_rejects_dns_resolving_to_loopback_or_link_local(self):
        for ip in ("127.0.0.1", "::1", "169.254.169.254"):
            fake_addrinfo = [(2, 1, 6, "", (ip, 443))]
            with mock.patch("hub.services.nvr_alerts.socket.getaddrinfo", return_value=fake_addrinfo):
                with self.assertRaises(SecurityBoundaryError):
                    validate_webhook_url("https://rebind.example.com/hook")


class NvrAlertManagerTests(unittest.TestCase):
    def test_engine_exit_and_recovery_publishes_notifications_and_webhook_without_rtsp_secrets(self):
        reporter = _FakeNotificationReporter()
        delivered: list[dict] = []

        def fake_sender(url: str, payload: dict) -> bool:
            delivered.append({"url": url, "payload": payload})
            return True

        fake_addrinfo = [(2, 1, 6, "", ("93.184.216.34", 443))]
        with mock.patch("hub.services.nvr_alerts.socket.getaddrinfo", return_value=fake_addrinfo):
            cfg = normalize_alert_config(
                {
                    **DEFAULT_ALERT_CONFIG,
                    "enabled": True,
                    "engineExit": True,
                    "cooldownMinutes": 5,
                    "webhookUrl": "https://hooks.example.com/nvr",
                }
            )
        mgr = NvrAlertManager(
            lambda: cfg,
            notification_reporter=reporter,
            webhook_sender=fake_sender,
            async_webhook=False,
        )
        self.assertTrue(mgr.notify_engine_exit(137, "unexpected exit"))
        self.assertTrue(mgr.notify_engine_recovered())

        self.assertEqual(len(reporter.events), 2)
        self.assertEqual(reporter.events[0]["notification_id"], "nvr:alert:engine-exit")
        self.assertEqual(reporter.events[0]["status"], "failed")
        self.assertEqual(reporter.events[1]["notification_id"], "nvr:alert:engine-exit")
        self.assertEqual(reporter.events[1]["status"], "succeeded")

        self.assertEqual(len(delivered), 2)
        self.assertEqual(delivered[0]["payload"]["event"], "engine_exit")
        self.assertFalse(delivered[0]["payload"]["resolved"])
        self.assertEqual(delivered[1]["payload"]["event"], "engine_recovered")
        self.assertTrue(delivered[1]["payload"]["resolved"])
        serialized = json.dumps(delivered, ensure_ascii=False)
        self.assertNotIn("rtsp://", serialized)

    def test_camera_offline_grace_cooldown_and_recovery(self):
        reporter = _FakeNotificationReporter()
        delivered: list[dict] = []
        clock = [1000.0]

        def fake_sender(url: str, payload: dict) -> bool:
            delivered.append(payload)
            return True

        cfg = {
            **DEFAULT_ALERT_CONFIG,
            "enabled": True,
            "cameraOffline": True,
            "cooldownMinutes": 5,
            "webhookUrl": "https://hooks.example.com/nvr",
        }
        mgr = NvrAlertManager(
            lambda: cfg,
            notification_reporter=reporter,
            webhook_sender=fake_sender,
            mono_clock=lambda: clock[0],
            offline_grace_sec=15.0,
            async_webhook=False,
        )
        # First offline observation starts grace timer; no alert yet.
        mgr.observe_camera_status("cam-1", "玄关", enabled=True, online=False)
        self.assertEqual(len(reporter.events), 0)

        # After grace period, alert fires.
        clock[0] += 20.0
        mgr.observe_camera_status("cam-1", "玄关", enabled=True, online=False)
        self.assertEqual(len(reporter.events), 1)
        self.assertEqual(reporter.events[0]["notification_id"], "nvr:alert:camera-offline:cam-1")
        self.assertEqual(reporter.events[0]["status"], "failed")

        # Repeated offline observation does not spam duplicate alert.
        clock[0] += 10.0
        mgr.observe_camera_status("cam-1", "玄关", enabled=True, online=False)
        self.assertEqual(len(reporter.events), 1)

        # Camera recovers -> resolved notification published.
        clock[0] += 5.0
        mgr.observe_camera_status("cam-1", "玄关", enabled=True, online=True)
        self.assertEqual(len(reporter.events), 2)
        self.assertEqual(reporter.events[1]["notification_id"], "nvr:alert:camera-offline:cam-1")
        self.assertEqual(reporter.events[1]["status"], "succeeded")

        for item in delivered:
            self.assertNotIn("mainUrl", item)
            self.assertNotIn("rtsp://", json.dumps(item, ensure_ascii=False))

    def test_default_alert_policy_enables_faults_only_and_allows_opt_in(self):
        self.assertTrue(DEFAULT_ALERT_CONFIG["enabled"])
        self.assertTrue(DEFAULT_ALERT_CONFIG["engineExit"])
        self.assertTrue(DEFAULT_ALERT_CONFIG["cameraOffline"])
        self.assertFalse(DEFAULT_ALERT_CONFIG["motionDetected"])
        self.assertFalse(DEFAULT_ALERT_CONFIG["storageQuota"])

        reporter = _FakeNotificationReporter()
        cfg = dict(DEFAULT_ALERT_CONFIG)
        mgr = NvrAlertManager(
            lambda: cfg,
            notification_reporter=reporter,
            async_webhook=False,
        )
        # Routine motion and quota notifications are disabled by default.
        self.assertFalse(mgr.notify_motion_detected("cam-1", "客厅", started_at="2026-12-30T12:00:00Z"))
        self.assertFalse(mgr.notify_storage_quota_pruned(removed_count=2, freed_bytes=2048, reason="quota"))
        self.assertEqual(len(reporter.events), 0)

        # Fault alerts and their recovery remain enabled by default.
        self.assertTrue(mgr.notify_engine_exit(1, "crash"))
        self.assertTrue(mgr.notify_engine_recovered())
        self.assertEqual(len(reporter.events), 2)

        # Opting in enables motion and storage quota notifications.
        cfg["motionDetected"] = True
        cfg["storageQuota"] = True
        self.assertTrue(mgr.notify_motion_detected("cam-1", "客厅", started_at="2026-12-30T12:05:00Z"))
        self.assertTrue(mgr.notify_storage_quota_pruned(removed_count=2, freed_bytes=2048, reason="quota"))
        self.assertEqual(len(reporter.events), 4)


class NvrQuotaAndEngineTests(unittest.TestCase):
    def _make_engine(self, state_dir: Path, **kwargs) -> nvr_engine.ManagedNvrEngine:
        reporter = kwargs.get("notification_reporter")
        if reporter is None:
            reporter = HubNotificationReporter("nvr", "摄像头录像", enabled=False)
            kwargs["notification_reporter"] = reporter
        self.addCleanup(reporter.close, 2.0)
        engine = nvr_engine.ManagedNvrEngine(state_dir, self.sandbox, self.binary, **kwargs)
        self.addCleanup(engine.close)
        return engine

    def _make_media(self, engine: nvr_engine.ManagedNvrEngine, cache_dir: Path) -> NvrMedia:
        reporter = HubNotificationReporter("nvr", "摄像头录像", enabled=False)
        self.addCleanup(reporter.close, 2.0)
        media = NvrMedia(engine, cache_dir, notification_reporter=reporter)
        self.addCleanup(media.close)
        return media

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.pool = self.base / "pool"
        self.library = self.pool / "u01/data/clips"
        self.library.mkdir(parents=True)
        self.sandbox = DataPoolSandbox(self.pool, "u01", require_mount=True, mount_checker=lambda _: True)
        self.binary = self.base / "mibee-nvr"
        self.binary.touch()
        self.engine = self._make_engine(self.base / "state")
        self.engine.configure_storage(
            {
                "recordingDir": "/nas/pool0/u01/data/clips",
                "retentionDays": 30,
                "diskThresholdPercent": 85,
            }
        )

    def _make_seg(self, name: str, size_bytes: int = 128) -> str:
        path = self.library / name
        path.write_bytes(b"x" * size_bytes)
        return str(path)

    def test_per_camera_retention_days_override_and_protections(self):
        tracks = {"main": {"available": True, "videoCodec": "h264"}, "sub": {"available": False}}
        with mock.patch.object(nvr_engine, "_probe_pair", return_value=tracks):
            cam1 = self.engine.save_camera(
                {"name": "客厅", "mainUrl": "rtsp://192.168.8.10/main", "retentionDays": 7}
            )["camera"]["id"]
            cam2 = self.engine.save_camera(
                {"name": "门廊", "mainUrl": "rtsp://192.168.8.11/main"}
            )["camera"]["id"]

        now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)
        old_cam1 = self._make_seg("cam1_old.mp4", size_bytes=1000)
        new_cam1 = self._make_seg("cam1_new.mp4", size_bytes=1000)
        old_cam2 = self._make_seg("cam2_old.mp4", size_bytes=1000)
        open_cam1 = self._make_seg("cam1_open.mp4", size_bytes=1000)
        locked_cam1 = self._make_seg("cam1_locked.mp4", size_bytes=1000)

        t_10d = (now - timedelta(days=10)).strftime("%Y-%m-%d %H:%M:%S")
        t_10d_end = (now - timedelta(days=10) + timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S")
        t_2d = (now - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
        t_2d_end = (now - timedelta(days=2) + timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S")

        _create_recordings_db(
            self.engine.database_path,
            [
                (cam1, old_cam1, 1000, "h264", t_10d, t_10d_end),     # id=1: older than 7d -> prune
                (cam1, new_cam1, 1000, "h264", t_2d, t_2d_end),       # id=2: within 7d -> keep
                (cam2, old_cam2, 1000, "h264", t_10d, t_10d_end),     # id=3: global 30d -> keep
                (cam1, open_cam1, 1000, "h264", t_10d, None),         # id=4: open segment -> keep
                (cam1, locked_cam1, 1000, "h264", t_10d, t_10d_end),  # id=5: locked by job -> keep
            ],
        )

        pruner = NvrQuotaPruner(
            self.engine,
            locked_ids_provider=lambda: {"5"},
            now_provider=lambda: now,
        )
        result = pruner.prune_once()
        self.assertEqual(result["retentionRemoved"], 1)
        self.assertEqual(result["quotaRemoved"], 0)
        self.assertFalse(Path(old_cam1).exists())
        self.assertTrue(Path(new_cam1).exists())
        self.assertTrue(Path(old_cam2).exists())
        self.assertTrue(Path(open_cam1).exists())
        self.assertTrue(Path(locked_cam1).exists())

    def test_global_max_archive_gb_prunes_oldest_closed_and_skips_protected(self):
        tracks = {"main": {"available": True, "videoCodec": "h264"}, "sub": {"available": False}}
        with mock.patch.object(nvr_engine, "_probe_pair", return_value=tracks):
            cam1 = self.engine.save_camera({"name": "玄关", "mainUrl": "rtsp://192.168.8.12/main"})["camera"]["id"]

        self.engine.configure_storage(
            {
                "recordingDir": "/nas/pool0/u01/data/clips",
                "retentionDays": 30,
                "diskThresholdPercent": 85,
                "maxArchiveGb": 2,
            }
        )

        now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)
        p1 = self._make_seg("seg1_protected.mp4", size_bytes=1000)
        p2 = self._make_seg("seg2_oldest.mp4", size_bytes=1000)
        p3 = self._make_seg("seg3_newer.mp4", size_bytes=500)

        t1 = (now - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
        t1e = (now - timedelta(hours=3) + timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S")
        t2 = (now - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
        t2e = (now - timedelta(hours=2) + timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S")
        t3 = (now - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
        t3e = (now - timedelta(hours=1) + timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S")

        # Use bytes_per_gb=1000 so 2 GB cap = 2000 bytes; total = 2500 bytes.
        _create_recordings_db(
            self.engine.database_path,
            [
                (cam1, p1, 1000, "h264", t1, t1e),
                (cam1, p2, 1000, "h264", t2, t2e),
                (cam1, p3, 500, "h264", t3, t3e),
            ],
        )
        conn = sqlite3.connect(str(self.engine.database_path))
        try:
            escaped_p1 = p1.replace("'", "''")
            conn.execute(
                f"""
                CREATE TRIGGER hub_protect_untracked_path
                BEFORE DELETE ON recordings
                WHEN OLD.file_path = '{escaped_p1}'
                BEGIN
                    SELECT RAISE(ABORT, 'protected original');
                END;
                """
            )
            conn.commit()
        finally:
            conn.close()

        alerts_called = []
        with mock.patch.object(
            self.engine.alert_manager,
            "notify_storage_quota_pruned",
            side_effect=lambda **kwargs: alerts_called.append(kwargs),
        ):
            pruner = NvrQuotaPruner(
                self.engine,
                now_provider=lambda: now,
                bytes_per_gb=1000,
            )
            result = pruner.prune_once()

        self.assertEqual(result["quotaRemoved"], 1)
        self.assertTrue(Path(p1).exists(), "Protected original must not be deleted")
        self.assertFalse(Path(p2).exists(), "Oldest unprotected closed segment should be deleted")
        self.assertTrue(Path(p3).exists(), "Newer segment should remain intact")
        self.assertEqual(len(alerts_called), 1)
        self.assertEqual(alerts_called[0]["removed_count"], 1)

    def test_alerts_storage_quota_and_per_camera_retention_yaml(self):
        st = self.engine.configure_storage(
            {
                "recordingDir": "/nas/pool0/u01/data/clips",
                "retentionDays": 14,
                "diskThresholdPercent": 82,
                "maxArchiveGb": 250,
                "segmentSeconds": 60,
                "deviceTimeZone": "Asia/Shanghai",
            }
        )["storage"]
        self.assertEqual(st["retentionDays"], 14)
        self.assertEqual(st["diskThresholdPercent"], 82)
        self.assertEqual(st["maxArchiveGb"], 250)

        tracks = {"main": {"available": True, "videoCodec": "h264"}, "sub": {"available": False}}
        with mock.patch.object(nvr_engine, "_probe_pair", return_value=tracks):
            cam = self.engine.save_camera(
                {
                    "name": "客厅",
                    "mainUrl": "rtsp://192.168.31.50:554/stream1",
                    "enabled": True,
                    "recordingEnabled": True,
                    "retentionDays": 45,
                }
            )["camera"]
        self.assertEqual(cam["retentionDays"], 45)

        yaml_cfg = self.engine._yaml(self.library)
        self.assertEqual(yaml_cfg["cleanup"]["disk_threshold_percent"], 82)
        self.assertEqual(yaml_cfg["cleanup"]["retention_days"], 45)

        fake_addrinfo = [(2, 1, 6, "", ("93.184.216.34", 443))]
        with mock.patch("hub.services.nvr_alerts.socket.getaddrinfo", return_value=fake_addrinfo):
            alerts = self.engine.configure_alerts(
                {
                    "enabled": True,
                    "engineExit": True,
                    "cameraOffline": True,
                    "motionDetected": True,
                    "storageQuota": True,
                    "cooldownMinutes": 10,
                    "webhookUrl": "https://hooks.example.com/nvr",
                }
            )["alerts"]
        self.assertTrue(alerts["enabled"])
        self.assertEqual(alerts["cooldownMinutes"], 10)
        self.assertEqual(alerts["webhookUrl"], "https://hooks.example.com/nvr")
        self.assertEqual(self.engine.state()["alerts"]["webhookUrl"], "https://hooks.example.com/nvr")

    def test_motion_event_indexing_and_history_coverage(self):
        tracks = {"main": {"available": True, "videoCodec": "h264"}, "sub": {"available": False}}
        with mock.patch.object(nvr_engine, "_probe_pair", return_value=tracks):
            cam_id = self.engine.save_camera(
                {
                    "name": "客厅",
                    "mainUrl": "rtsp://192.168.31.51:554/stream1",
                    "enabled": True,
                    "recordingEnabled": True,
                }
            )["camera"]["id"]

        with self.engine.lock:
            self.engine.config["cameras"][cam_id]["recordingMode"] = "motion"

        # Simulate live motion transition: recording starts then stops.
        self.engine._observe_live_cameras({cam_id: {"status": "recording", "is_recording": True}})
        self.engine._observe_live_cameras({cam_id: {"status": "online", "is_recording": False}})
        now = datetime.now(timezone.utc)
        from_dt = now - timedelta(hours=1)
        to_dt = now + timedelta(hours=1)
        from_iso = from_dt.isoformat().replace("+00:00", "Z")
        to_iso = to_dt.isoformat().replace("+00:00", "Z")
        events = self.engine.motion_events(cam_id, from_dt, to_dt)
        self.assertEqual(len(events), 1)
        self.assertIn("startTime", events[0])
        self.assertIn("endTime", events[0])

        # Verify RecordingHistory.coverage() returns both coverage and motionEvents.
        from hub.services.nvr_history import _db_time as _hist_db_time
        cam_dir = self.library / cam_id
        cam_dir.mkdir(parents=True, exist_ok=True)
        seg_file = cam_dir / "motion1.mp4"
        seg_file.write_bytes(b"x" * 128)
        t0 = _hist_db_time(now - timedelta(minutes=5))
        t1 = _hist_db_time(now + timedelta(minutes=5))
        _create_recordings_db(
            self.engine.database_path,
            [(cam_id, str(seg_file), 128, "h264", t0, t1)],
        )
        media = self._make_media(self.engine, self.base / "cache")
        history = RecordingHistory(media)
        cov = history.coverage({"cameraId": [cam_id], "from": [from_iso], "to": [to_iso]})
        self.assertTrue(len(cov["coverage"]) >= 1)
        self.assertTrue(len(cov["motionEvents"]) >= 1)

    def test_quota_pruner_preserves_index_on_unlink_failure_and_missing_originals(self):
        tracks = {"main": {"available": True, "videoCodec": "h264"}, "sub": {"available": False}}
        with mock.patch.object(nvr_engine, "_probe_pair", return_value=tracks):
            cam1 = self.engine.save_camera({"name": "院子", "mainUrl": "rtsp://192.168.8.20/main"})["camera"]["id"]

        self.engine.configure_storage(
            {
                "recordingDir": "/nas/pool0/u01/data/clips",
                "retentionDays": 30,
                "diskThresholdPercent": 85,
                "maxArchiveGb": 1,
            }
        )
        now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)
        missing_path = str(self.library / "missing_temp.mp4")  # not created on disk
        fail_unlink_path = self._make_seg("unlink_err.mp4", size_bytes=600)
        removable_path = self._make_seg("removable.mp4", size_bytes=600)
        keep_path = self._make_seg("keep_newest.mp4", size_bytes=600)

        times = [
            ((now - timedelta(hours=4)).strftime("%Y-%m-%d %H:%M:%S"),
             (now - timedelta(hours=4) + timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S")),
            ((now - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S"),
             (now - timedelta(hours=3) + timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S")),
            ((now - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S"),
             (now - timedelta(hours=2) + timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S")),
            ((now - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S"),
             (now - timedelta(hours=1) + timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S")),
        ]
        _create_recordings_db(
            self.engine.database_path,
            [
                (cam1, missing_path, 600, "h264", *times[0]),
                (cam1, fail_unlink_path, 600, "h264", *times[1]),
                (cam1, removable_path, 600, "h264", *times[2]),
                (cam1, keep_path, 600, "h264", *times[3]),
            ],
        )

        real_unlink = nvr_engine.os.unlink

        def flaky_unlink(path):
            if str(path) == fail_unlink_path:
                raise PermissionError(13, "Permission denied", str(path))
            return real_unlink(path)

        pruner = NvrQuotaPruner(self.engine, now_provider=lambda: now, bytes_per_gib=1200)
        with mock.patch("hub.services.nvr_quota.os.unlink", side_effect=flaky_unlink):
            result = pruner.prune_once()

        # Only removable_path actually unlinked; missing and failed-unlink rows remain indexed and uncounted.
        self.assertEqual(result["removed"], 1)
        self.assertEqual(result["quotaRemoved"], 1)
        self.assertEqual(result["freedBytes"], 600)
        self.assertTrue(Path(fail_unlink_path).exists())
        self.assertFalse(Path(removable_path).exists())
        self.assertTrue(Path(keep_path).exists())

        conn = sqlite3.connect(str(self.engine.database_path))
        try:
            remaining = {row[0] for row in conn.execute("SELECT file_path FROM recordings").fetchall()}
        finally:
            conn.close()
        self.assertEqual(remaining, {missing_path, fail_unlink_path, keep_path})

    def test_quota_pruner_excludes_missing_originals_and_skips_when_stat_indeterminate(self):
        tracks = {"main": {"available": True, "videoCodec": "h264"}, "sub": {"available": False}}
        with mock.patch.object(nvr_engine, "_probe_pair", return_value=tracks):
            cam1 = self.engine.save_camera({"name": "阳台", "mainUrl": "rtsp://192.168.8.23/main"})["camera"]["id"]

        self.engine.configure_storage(
            {
                "recordingDir": "/nas/pool0/u01/data/clips",
                "retentionDays": 30,
                "diskThresholdPercent": 85,
                "maxArchiveGb": 1,
            }
        )
        now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)
        missing_path = str(self.library / "missing_1200.mp4")  # not created on disk
        real1_path = self._make_seg("real_600_a.mp4", size_bytes=600)
        real2_path = self._make_seg("real_600_b.mp4", size_bytes=600)
        times = [
            ((now - timedelta(hours=3 - i)).strftime("%Y-%m-%d %H:%M:%S"),
             (now - timedelta(hours=3 - i) + timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S"))
            for i in range(3)
        ]
        # Limit = 1800 B; existing = 600 + 600 = 1200 B (within limit); missing indexed = 1200 B (total index = 2400 B).
        _create_recordings_db(
            self.engine.database_path,
            [
                (cam1, missing_path, 1200, "h264", *times[0]),
                (cam1, real1_path, 600, "h264", *times[1]),
                (cam1, real2_path, 600, "h264", *times[2]),
            ],
        )

        pruner = NvrQuotaPruner(self.engine, now_provider=lambda: now, bytes_per_gib=1800)
        result = pruner.prune_once()
        self.assertEqual(result["removed"], 0)
        self.assertEqual(result["quotaRemoved"], 0)
        self.assertEqual(result["freedBytes"], 0)
        self.assertTrue(Path(real1_path).exists(), "Existing segment must not be pruned when real usage <= quota")
        self.assertTrue(Path(real2_path).exists(), "Existing segment must not be pruned when real usage <= quota")

        conn = sqlite3.connect(str(self.engine.database_path))
        try:
            remaining = {row[0] for row in conn.execute("SELECT file_path FROM recordings").fetchall()}
        finally:
            conn.close()
        self.assertEqual(remaining, {missing_path, real1_path, real2_path})

        # If stat fails with a non-ENOENT OSError, usage cannot be determined -> do not treat as over-quota.
        real_lstat = nvr_engine.os.lstat

        def indeterminate_lstat(path):
            if str(path) == missing_path:
                raise PermissionError(13, "Permission denied", str(path))
            return real_lstat(path)

        tight_pruner = NvrQuotaPruner(self.engine, now_provider=lambda: now, bytes_per_gib=1000)
        with mock.patch("hub.services.nvr_quota.os.lstat", side_effect=indeterminate_lstat):
            res_err = tight_pruner.prune_once()
        self.assertEqual(res_err["removed"], 0)
        self.assertEqual(res_err["quotaRemoved"], 0)
        self.assertEqual(res_err["freedBytes"], 0)
        self.assertTrue(Path(real1_path).exists())
        self.assertTrue(Path(real2_path).exists())

    def test_quota_pruner_uses_actual_size_and_preserves_length_changed_originals(self):
        tracks = {"main": {"available": True, "videoCodec": "h264"}, "sub": {"available": False}}
        with mock.patch.object(nvr_engine, "_probe_pair", return_value=tracks):
            cam1 = self.engine.save_camera({"name": "前门", "mainUrl": "rtsp://192.168.8.24/main"})["camera"]["id"]

        self.engine.configure_storage(
            {
                "recordingDir": "/nas/pool0/u01/data/clips",
                "retentionDays": 30,
                "diskThresholdPercent": 85,
                "maxArchiveGb": 1,
            }
        )
        now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)
        # Segment A: intact original (actual 600 B, indexed 600 B).
        # Segment B: replaced in-place at same path (actual 600 B, stale index 1500 B).
        path_a = self._make_seg("seg_a_intact.mp4", size_bytes=600)
        path_b = self._make_seg("seg_b_replaced.mp4", size_bytes=600)
        t0 = (now - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
        t0e = (now - timedelta(hours=2) + timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S")
        t1 = (now - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
        t1e = (now - timedelta(hours=1) + timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S")
        _create_recordings_db(
            self.engine.database_path,
            [
                (cam1, path_a, 600, "h264", t0, t0e),
                (cam1, path_b, 1500, "h264", t1, t1e),
            ],
        )

        # Quota 1800 B; actual on-disk usage is 600 + 600 = 1200 B (<= 1800 B) -> zero deletions.
        pruner = NvrQuotaPruner(self.engine, now_provider=lambda: now, bytes_per_gib=1800)
        result = pruner.prune_once()
        self.assertEqual(result["removed"], 0)
        self.assertEqual(result["quotaRemoved"], 0)
        self.assertEqual(result["freedBytes"], 0)
        self.assertTrue(Path(path_a).exists(), "Intact segment A must not be deleted when actual usage <= quota")
        self.assertTrue(Path(path_b).exists(), "Length-changed segment B must be preserved")

        conn = sqlite3.connect(str(self.engine.database_path))
        try:
            remaining = {row[0] for row in conn.execute("SELECT file_path FROM recordings").fetchall()}
        finally:
            conn.close()
        self.assertEqual(remaining, {path_a, path_b})

        # Even when actual usage (1200 B) exceeds a tighter quota (1000 B) and B is older than A,
        # length-changed B is preserved while intact A is pruned.
        self.engine.database_path.unlink()
        _create_recordings_db(
            self.engine.database_path,
            [
                (cam1, path_b, 1500, "h264", t0, t0e),
                (cam1, path_a, 600, "h264", t1, t1e),
            ],
        )
        tight_pruner = NvrQuotaPruner(self.engine, now_provider=lambda: now, bytes_per_gib=1000)
        res_tight = tight_pruner.prune_once()
        self.assertEqual(res_tight["removed"], 1)
        self.assertEqual(res_tight["quotaRemoved"], 1)
        self.assertEqual(res_tight["freedBytes"], 600)
        self.assertTrue(Path(path_b).exists(), "Length-changed segment B must be preserved even when over quota")
        self.assertFalse(Path(path_a).exists(), "Intact segment A should be pruned when actual usage > quota")

        conn = sqlite3.connect(str(self.engine.database_path))
        try:
            remaining_after = {row[0] for row in conn.execute("SELECT file_path FROM recordings").fetchall()}
        finally:
            conn.close()
        self.assertEqual(remaining_after, {path_b})

    def test_quota_pruner_stops_pass_on_mid_pass_size_mismatch(self):
        tracks = {"main": {"available": True, "videoCodec": "h264"}, "sub": {"available": False}}
        with mock.patch.object(nvr_engine, "_probe_pair", return_value=tracks):
            cam1 = self.engine.save_camera({"name": "后院", "mainUrl": "rtsp://192.168.8.25/main"})["camera"]["id"]

        self.engine.configure_storage(
            {
                "recordingDir": "/nas/pool0/u01/data/clips",
                "retentionDays": 30,
                "diskThresholdPercent": 85,
                "maxArchiveGb": 1,
            }
        )
        now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)
        old_path = self._make_seg("seg_old_1500.mp4", size_bytes=1500)
        new_path = self._make_seg("seg_new_600.mp4", size_bytes=600)
        t0 = (now - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
        t0e = (now - timedelta(hours=2) + timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S")
        t1 = (now - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
        t1e = (now - timedelta(hours=1) + timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S")
        # Initial scan sees 1500 + 600 = 2100 B (> 1800 B cap).
        _create_recordings_db(
            self.engine.database_path,
            [
                (cam1, old_path, 1500, "h264", t0, t0e),
                (cam1, new_path, 600, "h264", t1, t1e),
            ],
        )

        real_lstat = nvr_engine.os.lstat
        old_stat_calls = {"count": 0}

        def shrink_old_before_recheck(path):
            if str(path) == old_path:
                old_stat_calls["count"] += 1
                # Call 1 is the initial scan (1500 B); before Call 2 (delete recheck),
                # shrink old_path to 600 B so actual total becomes 1200 B (<= 1800 B).
                if old_stat_calls["count"] == 2:
                    Path(old_path).write_bytes(b"x" * 600)
            return real_lstat(path)

        pruner = NvrQuotaPruner(self.engine, now_provider=lambda: now, bytes_per_gib=1800)
        with mock.patch("hub.services.nvr_quota.os.lstat", side_effect=shrink_old_before_recheck):
            result = pruner.prune_once()

        self.assertEqual(old_stat_calls["count"], 2)
        self.assertEqual(result["removed"], 0)
        self.assertEqual(result["quotaRemoved"], 0)
        self.assertEqual(result["freedBytes"], 0)
        self.assertTrue(Path(old_path).exists(), "Shrunk older segment must be preserved")
        self.assertTrue(Path(new_path).exists(), "Intact newer segment must not be pruned after size_mismatch")

        conn = sqlite3.connect(str(self.engine.database_path))
        try:
            remaining = {row[0] for row in conn.execute("SELECT file_path FROM recordings").fetchall()}
        finally:
            conn.close()
        self.assertEqual(remaining, {old_path, new_path})

    def test_history_coverage_does_not_fabricate_motion_events_after_mode_switch(self):
        tracks = {"main": {"available": True, "videoCodec": "h264"}, "sub": {"available": False}}
        with mock.patch.object(nvr_engine, "_probe_pair", return_value=tracks):
            cam_id = self.engine.save_camera(
                {
                    "name": "走廊",
                    "mainUrl": "rtsp://192.168.31.52:554/stream1",
                    "enabled": True,
                    "recordingEnabled": True,
                }
            )["camera"]["id"]

        now = datetime.now(timezone.utc)
        from_dt = now - timedelta(hours=2)
        to_dt = now + timedelta(hours=1)
        from_iso = from_dt.isoformat().replace("+00:00", "Z")
        to_iso = to_dt.isoformat().replace("+00:00", "Z")

        from hub.services.nvr_history import _db_time as _hist_db_time
        cam_dir = self.library / cam_id
        cam_dir.mkdir(parents=True, exist_ok=True)
        seg_file = cam_dir / "continuous_old.mp4"
        seg_file.write_bytes(b"x" * 128)
        t0 = _hist_db_time(now - timedelta(hours=1))
        t1 = _hist_db_time(now - timedelta(minutes=30))
        _create_recordings_db(
            self.engine.database_path,
            [(cam_id, str(seg_file), 128, "h264", t0, t1)],
        )

        # Switch camera from continuous to motion mode AFTER historical continuous recording.
        with self.engine.lock:
            self.engine.config["cameras"][cam_id]["recordingMode"] = "motion"

        media = self._make_media(self.engine, self.base / "cache")
        history = RecordingHistory(media)
        cov = history.coverage({"cameraId": [cam_id], "from": [from_iso], "to": [to_iso]})
        self.assertEqual(len(cov["coverage"]), 1)
        self.assertEqual(cov["motionEvents"], [], "Old continuous recordings must not be fabricated as motion events")

    def test_stopped_engine_and_unset_limits_do_not_run_redundant_cleanup(self):
        tracks = {"main": {"available": True, "videoCodec": "h264"}, "sub": {"available": False}}
        with mock.patch.object(nvr_engine, "_probe_pair", return_value=tracks):
            cam1 = self.engine.save_camera({"name": "门口", "mainUrl": "rtsp://192.168.8.21/main"})["camera"]["id"]

        now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)
        old_seg = self._make_seg("old_global.mp4", size_bytes=1000)
        t_40d = (now - timedelta(days=40)).strftime("%Y-%m-%d %H:%M:%S")
        t_40d_end = (now - timedelta(days=40) + timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S")
        _create_recordings_db(
            self.engine.database_path,
            [(cam1, old_seg, 1000, "h264", t_40d, t_40d_end)],
        )

        # No maxArchiveGb and no per-camera retention override -> reuse MiBeeNvr native cleanup (no-op here).
        pruner = NvrQuotaPruner(self.engine, now_provider=lambda: now)
        res = pruner.prune_once()
        self.assertEqual(res["removed"], 0)
        self.assertTrue(Path(old_seg).exists())

        # Even with maxArchiveGb set while engine is stopped, _supervise() must not prune until started.
        self.engine.configure_storage(
            {
                "recordingDir": "/nas/pool0/u01/data/clips",
                "retentionDays": 30,
                "diskThresholdPercent": 85,
                "maxArchiveGb": 1,
            }
        )
        self.engine._quota_prune_interval = 0.0
        self.engine._last_quota_prune = 0.0
        with mock.patch.object(self.engine.quota_pruner, "prune_once") as mocked_prune:
            def stop_after_one_tick(_timeout):
                self.engine.shutdown.set()
                return True

            with mock.patch.object(self.engine.shutdown, "wait", side_effect=stop_after_one_tick):
                self.engine._supervise()
        mocked_prune.assert_not_called()

    def test_motion_events_write_and_read_limits_match_and_corrupt_file_does_not_block_init(self):
        base_time = datetime.now(timezone.utc) - timedelta(days=1)
        # Synthetic boundary: 2 cameras x 5000 normal events (previously 1,100,037 bytes > 1 MiB).
        with self.engine._motion_lock:
            for cam_idx in range(2):
                cam_id = f"cam-synth-{cam_idx}"
                self.engine._motion_events[cam_id] = [
                    {
                        "startTime": (base_time + timedelta(seconds=i * 10)).isoformat().replace("+00:00", "Z"),
                        "endTime": (base_time + timedelta(seconds=i * 10 + 5)).isoformat().replace("+00:00", "Z"),
                    }
                    for i in range(nvr_engine.MOTION_EVENTS_MAX_PER_CAMERA)
                ]
            self.engine._save_motion_events_locked()

        self.assertTrue(self.engine.motion_events_file.is_file())
        self.assertLessEqual(
            self.engine.motion_events_file.stat().st_size,
            nvr_engine.MOTION_EVENTS_MAX_BYTES,
        )

        # Restarting engine on same state_dir must succeed cleanly.
        restarted = self._make_engine(self.base / "state")
        self.assertTrue(len(restarted._motion_events) == 2)

        # Even with 4 cameras x 5000 events, serialized size stays within MOTION_EVENTS_MAX_BYTES.
        with restarted._motion_lock:
            for cam_idx in range(4):
                cam_id = f"cam-many-{cam_idx}"
                restarted._motion_events[cam_id] = [
                    {
                        "startTime": (base_time + timedelta(seconds=i * 10)).isoformat().replace("+00:00", "Z"),
                        "endTime": (base_time + timedelta(seconds=i * 10 + 5)).isoformat().replace("+00:00", "Z"),
                    }
                    for i in range(nvr_engine.MOTION_EVENTS_MAX_PER_CAMERA)
                ]
            restarted._save_motion_events_locked()
        self.assertLessEqual(
            restarted.motion_events_file.stat().st_size,
            nvr_engine.MOTION_EVENTS_MAX_BYTES,
        )

        # Oversized or corrupted motion-events.json must not prevent engine initialization.
        self.engine.motion_events_file.write_bytes(b"{" + b"x" * (nvr_engine.MOTION_EVENTS_MAX_BYTES + 1024))
        recovered_oversize = self._make_engine(self.base / "state")
        self.assertEqual(recovered_oversize._motion_events, {})

        self.engine.motion_events_file.write_text("{corrupt json", encoding="utf-8")
        recovered_corrupt = self._make_engine(self.base / "state")
        self.assertEqual(recovered_corrupt._motion_events, {})

    def test_quota_pruner_dynamic_mid_pass_retention_and_fail_closed_on_error(self):
        self.assertEqual(BYTES_PER_GIB, 1024 * 1024 * 1024)
        tracks = {"main": {"available": True, "videoCodec": "h264"}, "sub": {"available": False}}
        with mock.patch.object(nvr_engine, "_probe_pair", return_value=tracks):
            cam1 = self.engine.save_camera({"name": "车库", "mainUrl": "rtsp://192.168.8.22/main"})["camera"]["id"]

        self.engine.configure_storage(
            {
                "recordingDir": "/nas/pool0/u01/data/clips",
                "retentionDays": 30,
                "diskThresholdPercent": 85,
                "maxArchiveGb": 1,
            }
        )
        now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)
        p1 = self._make_seg("dyn_1.mp4", size_bytes=600)
        p2 = self._make_seg("dyn_2.mp4", size_bytes=600)
        p3 = self._make_seg("dyn_3.mp4", size_bytes=600)
        p4 = self._make_seg("dyn_4.mp4", size_bytes=600)
        times = [
            ((now - timedelta(hours=5 - i)).strftime("%Y-%m-%d %H:%M:%S"),
             (now - timedelta(hours=5 - i) + timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S"))
            for i in range(4)
        ]
        _create_recordings_db(
            self.engine.database_path,
            [
                (cam1, p1, 600, "h264", *times[0]),  # id=1
                (cam1, p2, 600, "h264", *times[1]),  # id=2
                (cam1, p3, 600, "h264", *times[2]),  # id=3
                (cam1, p4, 600, "h264", *times[3]),  # id=4
            ],
        )

        # 1. Fail-closed when retention provider raises at start of pass -> nothing deleted.
        failing_pruner = NvrQuotaPruner(
            self.engine,
            locked_ids_provider=mock.Mock(side_effect=RuntimeError("retention lock unavailable")),
            now_provider=lambda: now,
            bytes_per_gib=1000,
        )
        res_fail = failing_pruner.prune_once()
        self.assertEqual(res_fail["removed"], 0)
        self.assertTrue(all(Path(p).exists() for p in (p1, p2, p3, p4)))

        # 2. Mid-pass new playback/export job locks id=2 after id=1 is checked; then id=3 fails retention read.
        live_locked: set[str] = set()
        calls = {"n": 0}

        def dynamic_provider():
            calls["n"] += 1
            # Call 1: pre-flight check, Call 2: before id=1 -> unlocked.
            # Call 3: before id=2 -> new playback job started locking id=2!
            if calls["n"] == 3:
                live_locked.add("2")
            # Call 4: before id=3 -> simulate retention state read failure -> must abort pass!
            if calls["n"] >= 4:
                raise RuntimeError("mid-pass retention read error")
            return set(live_locked)

        dyn_pruner = NvrQuotaPruner(
            self.engine,
            locked_ids_provider=dynamic_provider,
            now_provider=lambda: now,
            bytes_per_gib=1000,
        )
        res_dyn = dyn_pruner.prune_once()
        self.assertEqual(res_dyn["removed"], 1)
        self.assertFalse(Path(p1).exists(), "id=1 was unlocked and should be pruned")
        self.assertTrue(Path(p2).exists(), "id=2 became locked mid-pass and must be preserved")
        self.assertTrue(Path(p3).exists(), "id=3 must be skipped after retention read error")
        self.assertTrue(Path(p4).exists(), "id=4 must be preserved")

    def test_alert_defaults_for_fresh_install_upgrade_and_explicit_user_config(self):
        # 1. Fresh install defaults: fault alerts enabled, motion & routine quota disabled.
        fresh_alerts = self.engine.alerts_config()
        self.assertEqual(fresh_alerts["enabled"], True)
        self.assertEqual(fresh_alerts["engineExit"], True)
        self.assertEqual(fresh_alerts["cameraOffline"], True)
        self.assertEqual(fresh_alerts["motionDetected"], False)
        self.assertEqual(fresh_alerts["storageQuota"], False)

        # 2. Upgrade from legacy config.json without an "alerts" key applies the same defaults.
        legacy_dir = self.base / "legacy_state"
        legacy_dir.mkdir(parents=True)
        (legacy_dir / "config.json").write_text(
            json.dumps(
                {
                    "recordingDir": "/nas/pool0/u01/data/clips",
                    "retentionDays": 30,
                    "diskThresholdPercent": 85,
                    "cameras": {},
                }
            ),
            encoding="utf-8",
        )
        upgraded = self._make_engine(legacy_dir)
        upgraded_alerts = upgraded.alerts_config()
        self.assertEqual(upgraded_alerts["enabled"], True)
        self.assertEqual(upgraded_alerts["engineExit"], True)
        self.assertEqual(upgraded_alerts["cameraOffline"], True)
        self.assertEqual(upgraded_alerts["motionDetected"], False)
        self.assertEqual(upgraded_alerts["storageQuota"], False)

        # 3. Existing explicit user config is preserved across restarts.
        upgraded.configure_alerts(
            {
                "enabled": True,
                "engineExit": False,
                "cameraOffline": True,
                "motionDetected": True,
                "storageQuota": True,
                "cooldownMinutes": 15,
            }
        )
        upgraded.close()
        reloaded = self._make_engine(legacy_dir)
        reloaded_alerts = reloaded.alerts_config()
        self.assertEqual(reloaded_alerts["enabled"], True)
        self.assertEqual(reloaded_alerts["engineExit"], False)
        self.assertEqual(reloaded_alerts["cameraOffline"], True)
        self.assertEqual(reloaded_alerts["motionDetected"], True)
        self.assertEqual(reloaded_alerts["storageQuota"], True)
        self.assertEqual(reloaded_alerts["cooldownMinutes"], 15)


if __name__ == "__main__":
    unittest.main()

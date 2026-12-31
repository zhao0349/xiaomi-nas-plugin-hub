"""Unit tests for NVR Hub alerts, outbound webhooks, motion timeline markers, and retention quotas."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from hub.security import DataPoolSandbox, SecurityBoundaryError
from hub.services import nvr_engine
from hub.services.nvr_alerts import (
    DEFAULT_ALERT_CONFIG,
    NvrAlertManager,
    normalize_alert_config,
    validate_webhook_url,
)
from hub.services.nvr_history import RecordingHistory
from hub.services.nvr_media import NvrMedia
from hub.services.nvr_quota import NvrQuotaPruner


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


class NvrQuotaAndEngineTests(unittest.TestCase):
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
        self.engine = nvr_engine.ManagedNvrEngine(self.base / "state", self.sandbox, self.binary)
        self.addCleanup(self.engine.close)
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
        old_cam1 = self._make_seg("cam1_old.mp4")
        new_cam1 = self._make_seg("cam1_new.mp4")
        old_cam2 = self._make_seg("cam2_old.mp4")
        open_cam1 = self._make_seg("cam1_open.mp4")
        locked_cam1 = self._make_seg("cam1_locked.mp4")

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
        p1 = self._make_seg("seg1_protected.mp4")
        p2 = self._make_seg("seg2_oldest.mp4")
        p3 = self._make_seg("seg3_newer.mp4")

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
        media = NvrMedia(self.engine, self.base / "cache")
        self.addCleanup(media.close)
        history = RecordingHistory(media)
        cov = history.coverage({"cameraId": [cam_id], "from": [from_iso], "to": [to_iso]})
        self.assertTrue(len(cov["coverage"]) >= 1)
        self.assertTrue(len(cov["motionEvents"]) >= 1)


if __name__ == "__main__":
    unittest.main()

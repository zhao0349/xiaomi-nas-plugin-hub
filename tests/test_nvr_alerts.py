"""Unit tests for NVR Hub alerts, outbound webhooks, motion timeline markers, and retention quotas."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from hub.notification_reporter import HubNotificationReporter
from hub.security import DataPoolSandbox, SecurityBoundaryError
from adapters.nvr.runtime.xmhub_nvr import engine as nvr_engine, engine_config as nvr_engine_config, rtsp as nvr_rtsp
from adapters.nvr.runtime.xmhub_nvr.alerts import (
    DEFAULT_ALERT_CONFIG,
    NvrAlertManager,
    normalize_alert_config,
    validate_webhook_url,
)
from adapters.nvr.runtime.xmhub_nvr.history import RecordingHistory
from adapters.nvr.runtime.xmhub_nvr.media import NvrMedia
from adapters.nvr.runtime.xmhub_nvr.quota import BYTES_PER_GIB, NvrQuotaPruner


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
        with mock.patch("adapters.nvr.runtime.xmhub_nvr.alerts.socket.getaddrinfo", return_value=fake_addrinfo):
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
            with mock.patch("adapters.nvr.runtime.xmhub_nvr.alerts.socket.getaddrinfo", return_value=fake_addrinfo):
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
        with mock.patch("adapters.nvr.runtime.xmhub_nvr.alerts.socket.getaddrinfo", return_value=fake_addrinfo):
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




class NvrAlertDefaultsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.pool = self.base / "pool"
        (self.pool / "u01/data/clips").mkdir(parents=True, exist_ok=True)
        self.sandbox = DataPoolSandbox(self.pool, "u01", require_mount=True, mount_checker=lambda _: True)
        self.binary = self.base / "mibee-nvr"
        self.binary.touch()
        self.addCleanup(self.tmp.cleanup)
        self.engine = self._make_engine(self.base / "state")

    def _make_engine(self, state_dir: Path | None = None, **kwargs):
        from adapters.nvr.runtime.xmhub_nvr.engine import ManagedNvrEngine
        return ManagedNvrEngine(state_dir or (self.base / "state"), self.sandbox, self.binary, **kwargs)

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

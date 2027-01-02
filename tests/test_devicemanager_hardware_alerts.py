"""Hardware alert hysteresis, webhook, and background drive sampling unit tests for Device Manager."""

from __future__ import annotations

import json
import os
import stat
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any

from tests.helpers.devicemanager_backend_fixtures import FakeClock, dm


class DeviceManagerHardwareAlertsTest(unittest.TestCase):
    def test_hardware_alerts_hysteresis_cooldown_escalation_and_webhook(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            now = [1700000000.0]
            notifications: list[dict[str, Any]] = []
            webhooks: list[tuple[str, dict[str, Any]]] = []
            webhook_event = threading.Event()

            class _FakeNotifier:
                def upsert(self, task_id: str, **kwargs: Any) -> None:
                    notifications.append({"task_id": task_id, **kwargs})

            def _fake_webhook(url: str, payload: dict[str, Any], timeout: float) -> bool:
                webhooks.append((url, payload))
                webhook_event.set()
                return True

            mgr = dm.HardwareAlertManager(
                state_dir,
                wall_clock=lambda: now[0],
                notifier=_FakeNotifier(),
                webhook_sender=_fake_webhook,
            )

            base_rules_payload = {
                "cooldownSec": 600,
                "webhook": {"enabled": False, "url": ""},
                "rules": {
                    "driveTemp": {"enabled": True, "warn": 55, "critical": 62},
                    "sensorTemp": {"enabled": True, "warn": 80, "critical": 90},
                    "badSectors": {"enabled": True, "warn": 1, "critical": 10},
                    "smartHealth": {"enabled": True},
                    "storageUsage": {"enabled": True, "warn": 85, "critical": 95},
                },
            }

            # Reject invalid webhook schemes, invalid threshold order, and out-of-range cooldown
            for bad_body in (
                {**base_rules_payload, "webhook": {"enabled": True, "url": "ftp://example.com/hook"}},
                {**base_rules_payload, "webhook": {"enabled": True, "url": "file:///etc/passwd"}},
                {**base_rules_payload, "webhook": {"enabled": True, "url": ""}},
                {**base_rules_payload, "cooldownSec": 10},
                {
                    **base_rules_payload,
                    "rules": {**base_rules_payload["rules"], "driveTemp": {"enabled": True, "warn": 60, "critical": 55}},
                },
            ):
                with self.assertRaises(ValueError):
                    mgr.update_rules(bad_body)

            # Configure rules with valid HTTPS webhook
            mgr.update_rules({
                **base_rules_payload,
                "webhook": {"enabled": True, "url": "https://hooks.example.test/nas-alert"},
            })
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE((state_dir / "alert-rules.json").stat().st_mode), 0o600)

            # Trigger breaches across all 5 rule families
            live_breach = {
                "sensors": {"temperatures": [{"id": "cpu0", "label": "CPU", "celsius": 84.0}]},
                "storage": {"mount": "/nas/pool0", "percent": 88.5},
            }
            drives_breach = {
                "available": True,
                "items": [{
                    "device": "/dev/sda",
                    "standby": False,
                    "temperatureCelsius": 56.0,
                    "smartPassed": False,
                    "reallocatedSectors": 2,
                    "pendingSectors": 0,
                    "offlineUncorrectable": 0,
                }],
            }
            events = mgr.evaluate(live_breach, drives_breach)
            self.assertEqual(len(events), 5)
            self.assertTrue(webhook_event.wait(timeout=3.0))
            self.assertGreaterEqual(len(notifications), 5)

            # Slight drop within hysteresis (56 -> 54 with warn=55, hysteresis=2): alert remains active, no new notification
            now[0] += 60.0
            prev_notif_count = len(notifications)
            drives_hyst = {
                "available": True,
                "items": [{
                    "device": "/dev/sda",
                    "standby": False,
                    "temperatureCelsius": 54.0,
                    "smartPassed": False,
                    "reallocatedSectors": 2,
                    "pendingSectors": 0,
                    "offlineUncorrectable": 0,
                }],
            }
            events_hyst = mgr.evaluate(live_breach, drives_hyst)
            self.assertEqual(events_hyst, [])
            self.assertEqual(len(notifications), prev_notif_count)
            active_keys = {a["key"] for a in mgr.status()["activeAlerts"]}
            self.assertIn("driveTemp:/dev/sda", active_keys)

            # Escalate driveTemp from warning -> critical within cooldown: must notify immediately
            now[0] += 60.0
            drives_crit = {
                "available": True,
                "items": [{
                    "device": "/dev/sda",
                    "standby": False,
                    "temperatureCelsius": 65.0,
                    "smartPassed": True,
                    "reallocatedSectors": 0,
                    "pendingSectors": 0,
                    "offlineUncorrectable": 0,
                }],
            }
            live_ok = {
                "sensors": {"temperatures": [{"id": "cpu0", "label": "CPU", "celsius": 50.0}]},
                "storage": {"mount": "/nas/pool0", "percent": 60.0},
            }
            events_esc = mgr.evaluate(live_ok, drives_crit)
            self.assertEqual(len(events_esc), 1)
            self.assertEqual(events_esc[0]["rule"], "driveTemp")
            self.assertEqual(events_esc[0]["severity"], "critical")
            self.assertGreater(len(notifications), prev_notif_count)

            # Drop below warn - hysteresis (55 - 2 = 53 -> 52°C): driveTemp clears
            now[0] += 60.0
            drives_cool = {
                "available": True,
                "items": [{
                    "device": "/dev/sda",
                    "standby": False,
                    "temperatureCelsius": 52.0,
                    "smartPassed": True,
                    "reallocatedSectors": 0,
                    "pendingSectors": 0,
                    "offlineUncorrectable": 0,
                }],
            }
            mgr.evaluate(live_ok, drives_cool)
            self.assertEqual(mgr.status()["activeAlerts"], [])
            self.assertEqual(mgr.summary()["activeCount"], 0)

    def test_background_drive_alerts_without_details_and_stale_sample_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clock = FakeClock(boottime=1000.0, walltime=1700000000.0)
            smart_calls: list[list[str]] = []
            notifications: list[dict[str, Any]] = []

            class _FakeNotifier:
                def upsert(self, task_id: str, **kwargs: Any) -> None:
                    notifications.append({"task_id": task_id, **kwargs})

            lsblk_json = json.dumps({
                "blockdevices": [
                    {"name": "sda", "type": "disk", "size": 4000787030016, "model": "HotActive", "serial": "A1", "rota": True, "tran": "sata"},
                    {"name": "sdb", "type": "disk", "size": 4000787030016, "model": "Sleeping", "serial": "B2", "rota": True, "tran": "sata"},
                    {"name": "sdc", "type": "disk", "size": 4000787030016, "model": "UnknownState", "serial": "C3", "rota": True, "tran": "sata"},
                ]
            })

            def _runner(cmd: list[str], timeout: float = 10.0) -> tuple[int, str, str]:
                if cmd[0] == "lsblk":
                    return (0, lsblk_json, "")
                if "smartctl" in cmd[0]:
                    smart_calls.append(list(cmd))
                    dev = cmd[-1]
                    if dev == "/dev/sda":
                        return (0, json.dumps({
                            "power_mode": {"name": "ACTIVE or IDLE"},
                            "temperature": {"current": 61},
                            "smart_status": {"passed": True},
                        }), "")
                    if dev == "/dev/sdb":
                        return (2, json.dumps({"power_mode": {"name": "STANDBY"}}), "")
                    # Synthetic unsupported/unknown negative control: smartctl exits with STATUS2=2 without reading SMART
                    return (2, json.dumps({
                        "smartctl": {
                            "messages": [{"string": "CHECK POWER MODE not implemented, exit(2)"}]
                        }
                    }), "")
                return (1, "", "unsupported")

            backend = dm.DeviceMonitorBackend(
                state_dir=root / "state",
                pool_mount=root / "pool0",
                cmd_runner=_runner,
                clock=clock,
                wall_clock=clock.wall,
                drive_ttl_sec=300,
                notification_reporter=_FakeNotifier(),
            )
            try:
                # Never call get_details(): background diagnostics tick probes with strict -n standby,0,2
                backend.run_diagnostics_tick()
                self.assertEqual(len(smart_calls), 3)
                for call in smart_calls:
                    self.assertIn("standby,0,2", call)
                cached = backend.get_cached_drives()
                self.assertIsNotNone(cached)
                by_dev = {item["device"]: item for item in cached["items"]}  # type: ignore[index]
                self.assertEqual(by_dev["/dev/sda"]["powerState"], "active")
                self.assertEqual(by_dev["/dev/sdb"]["powerState"], "standby")
                self.assertEqual(by_dev["/dev/sdc"]["powerState"], "unknown")
                self.assertFalse(by_dev["/dev/sdc"]["smartAvailable"])
                active_keys = {a["key"] for a in backend.alerts.status()["activeAlerts"]}
                self.assertEqual(active_keys, {"driveTemp:/dev/sda"})

                # Second tick within TTL reuses cached drives without issuing new smartctl commands
                clock.advance(60.0)
                backend.run_diagnostics_tick()
                self.assertEqual(len(smart_calls), 3)

                # Once drive cache exceeds TTL, get_cached_drives() returns None
                clock.advance(300.0)
                self.assertIsNone(backend.get_cached_drives())

                # Stale hot drive snapshot (cachedAtMs older than ttlSec) must NOT re-alert after cooldown
                # and must clear stale active drive alerts rather than treating them as current facts
                stale_drives = {
                    "available": True,
                    "cachedAtMs": int((clock.wall() - 900.0) * 1000),
                    "ttlSec": 300,
                    "items": [{
                        "device": "/dev/sda",
                        "standby": False,
                        "powerState": "active",
                        "smartAvailable": True,
                        "temperatureCelsius": 65.0,
                        "smartPassed": True,
                    }],
                }
                clock.advance(1000.0)
                prev_notifs = len(notifications)
                emitted_stale = backend.alerts.evaluate(None, stale_drives)
                self.assertEqual(emitted_stale, [])
                self.assertEqual(len(notifications), prev_notifs)
                self.assertEqual(backend.alerts.status()["activeAlerts"], [])
            finally:
                backend.close()

    def test_nvme_background_strict_sampling_does_not_alter_details_in_either_order(self) -> None:
        # Same synthetic NVMe device (42°C, smart passed, no ATA power_mode) tested in both call orders:
        # Order 1: background run_diagnostics_tick() first -> get_details() second
        # Order 2: get_details() first -> background run_diagnostics_tick() second -> get_details() third
        lsblk_json = json.dumps({
            "blockdevices": [
                {
                    "name": "nvme0n1",
                    "type": "disk",
                    "size": 1000204886016,
                    "model": "NVMe SSD 1TB",
                    "serial": "NVME-001",
                    "rota": False,
                    "tran": "nvme",
                }
            ]
        })
        nvme_smart_json = json.dumps({
            "model_name": "NVMe SSD 1TB",
            "serial_number": "NVME-001",
            "temperature": {"current": 42},
            "smart_status": {"passed": True},
        })

        def _make_backend(root: Path, smart_calls: list[list[str]]) -> tuple[dm.DeviceMonitorBackend, FakeClock]:
            clock = FakeClock(boottime=1000.0, walltime=1700000000.0)

            def _runner(cmd: list[str], timeout: float = 10.0) -> tuple[int, str, str]:
                if cmd[0] == "lsblk":
                    return (0, lsblk_json, "")
                if "smartctl" in cmd[0]:
                    smart_calls.append(list(cmd))
                    return (0, nvme_smart_json, "")
                return (1, "", "unsupported")

            backend = dm.DeviceMonitorBackend(
                state_dir=root / "state",
                pool_mount=root / "pool0",
                cmd_runner=_runner,
                clock=clock,
                wall_clock=clock.wall,
                drive_ttl_sec=300,
            )
            return backend, clock

        with tempfile.TemporaryDirectory() as tmp1, tempfile.TemporaryDirectory() as tmp2:
            # Order 1: background first, then interactive get_details()
            calls_bg_first: list[list[str]] = []
            b1, _c1 = _make_backend(Path(tmp1), calls_bg_first)
            try:
                b1.run_diagnostics_tick()
                # Background strict sampling MUST skip deep SMART read on non-ATA NVMe
                self.assertEqual(calls_bg_first, [])
                # Interactive details must NOT hit the unsampled background cache; it must query and show 42°C
                det1 = b1.get_details()
                self.assertEqual(len(calls_bg_first), 1)
                self.assertIn("standby,0", calls_bg_first[0])
                nvme1 = det1["drives"]["items"][0]
                self.assertEqual(nvme1["device"], "/dev/nvme0n1")
                self.assertEqual(nvme1["temperatureCelsius"], 42.0)
                self.assertTrue(nvme1["smartPassed"])
                self.assertTrue(nvme1["smartAvailable"])
            finally:
                b1.close()

            # Order 2: interactive get_details() first, then background tick, then get_details() again
            calls_det_first: list[list[str]] = []
            b2, c2 = _make_backend(Path(tmp2), calls_det_first)
            try:
                det2_first = b2.get_details()
                self.assertEqual(len(calls_det_first), 1)
                nvme2 = det2_first["drives"]["items"][0]
                self.assertEqual(nvme2["device"], "/dev/nvme0n1")
                self.assertEqual(nvme2["temperatureCelsius"], 42.0)
                self.assertTrue(nvme2["smartPassed"])
                self.assertTrue(nvme2["smartAvailable"])

                # Background tick within TTL reuses fresh interactive cache with 0 extra smartctl calls
                c2.advance(30.0)
                b2.run_diagnostics_tick()
                self.assertEqual(len(calls_det_first), 1)

                det2_after = b2.get_details()
                self.assertEqual(det2_after["drives"]["items"][0]["temperatureCelsius"], 42.0)
                self.assertEqual(det2_after["drives"]["items"], det1["drives"]["items"])
            finally:
                b2.close()


if __name__ == "__main__":
    unittest.main()

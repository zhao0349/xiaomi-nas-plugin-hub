"""SMART scheduled self-test persistence and standby preflight unit tests for Device Manager."""

from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from typing import Any

from tests.helpers.devicemanager_backend_fixtures import FakeClock, dm


class DeviceManagerSmartSchedulerTest(unittest.TestCase):
    def test_smart_scheduler_persistence_skip_standby_and_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            base_ts = 1700000000.0
            now_dt = dm.datetime.fromtimestamp(base_ts)

            launched: list[tuple[str, str]] = []
            lsblk_json = json.dumps({
                "blockdevices": [
                    {"name": "sda", "type": "disk", "model": "ActiveDisk", "tran": "sata"},
                    {"name": "sdb", "type": "disk", "model": "StandbyDisk", "tran": "sata"},
                ]
            })

            def _runner(cmd: list[str], timeout: float = 10.0) -> tuple[int, str, str]:
                if cmd[0] == "lsblk":
                    return (0, lsblk_json, "")
                if "-n" in cmd and "standby,0,2" in cmd:
                    if cmd[-1] == "/dev/sdb":
                        return (2, json.dumps({"power_mode": {"name": "STANDBY"}}), "")
                    return (0, json.dumps({"power_mode": {"name": "ACTIVE or IDLE"}}), "")
                if "-t" in cmd:
                    launched.append((cmd[-1], cmd[cmd.index("-t") + 1]))
                    return (0, "Testing has begun.\n", "")
                return (1, "", "unsupported")

            mgr = dm.SmartSelfTestManager(state_dir, cmd_runner=_runner, wall_clock=lambda: base_ts)
            saved = mgr.update_schedule({
                "skipStandby": True,
                "devices": [],
                "quick": {
                    "enabled": True,
                    "frequency": "weekly",
                    "dayOfWeek": now_dt.weekday(),
                    "dayOfMonth": 1,
                    "hour": now_dt.hour,
                    "minute": now_dt.minute,
                },
                "extended": {
                    "enabled": False,
                    "frequency": "monthly",
                    "dayOfWeek": 6,
                    "dayOfMonth": 1,
                    "hour": 4,
                    "minute": 0,
                },
            })
            self.assertTrue(saved["quick"]["enabled"])
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE((state_dir / "smart-schedule.json").stat().st_mode), 0o600)

            # Reload from disk into a new manager and run tick_schedule
            mgr_reloaded = dm.SmartSelfTestManager(state_dir, cmd_runner=_runner, wall_clock=lambda: base_ts)
            self.assertTrue(mgr_reloaded.status()["schedule"]["quick"]["enabled"])
            started = mgr_reloaded.tick_schedule()
            # Only active sda should be launched; standby sdb must be skipped
            self.assertEqual([item["test"]["device"] for item in started if not item.get("skipped")], ["/dev/sda"])
            self.assertEqual(launched, [("/dev/sda", "short")])

            # Recreate manager again in the same minute slot (simulating restart): must NOT re-trigger
            mgr_restarted = dm.SmartSelfTestManager(state_dir, cmd_runner=_runner, wall_clock=lambda: base_ts + 10.0)
            started_again = mgr_restarted.tick_schedule()
            self.assertEqual(started_again, [])
            self.assertEqual(len(launched), 1)

    def test_scheduled_smart_selftest_skip_standby_preflight_controls(self) -> None:
        # Synthetic verification (no real hardware commands) of scheduled skipStandby=True:
        # - Non-ATA (nvme/usb) and unknown-transport (tran=None) drives must be skipped as
        #   powerState="unknown" BEFORE issuing any smartctl command (0 SMART requests).
        # - ATA/SATA standby and ATA/SATA unknown/unsupported power mode must skip after
        #   strict -n standby,0,2 precheck without entering baseline log read or -t launch.
        # - Active ATA/SATA drives must keep launching the scheduled self-test normally.
        base_ts = 1700000000.0
        now_dt = dm.datetime.fromtimestamp(base_ts)

        def _due_schedule() -> dict[str, Any]:
            return {
                "skipStandby": True,
                "devices": [],
                "quick": {
                    "enabled": True,
                    "frequency": "daily",
                    "dayOfWeek": 0,
                    "dayOfMonth": 1,
                    "hour": now_dt.hour,
                    "minute": now_dt.minute,
                },
                "extended": {
                    "enabled": False,
                    "frequency": "monthly",
                    "dayOfWeek": 6,
                    "dayOfMonth": 1,
                    "hour": 4,
                    "minute": 0,
                },
            }

        # 1) Single synthetic NVMe under run_diagnostics_tick():
        #    default disabled -> 0 SMART requests; due daily quick + skipStandby=True -> still 0 SMART requests.
        nvme_lsblk = json.dumps({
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
        with tempfile.TemporaryDirectory() as tmp_nvme:
            nvme_smart_cmds: list[list[str]] = []
            nvme_lsblk_cmds: list[list[str]] = []
            clock = FakeClock(boottime=1000.0, walltime=base_ts)

            def _nvme_runner(cmd: list[str], timeout: float = 10.0) -> tuple[int, str, str]:
                if cmd[0] == "lsblk":
                    nvme_lsblk_cmds.append(list(cmd))
                    return (0, nvme_lsblk, "")
                if "smartctl" in cmd[0]:
                    nvme_smart_cmds.append(list(cmd))
                    return (0, json.dumps({"smart_status": {"passed": True}}), "")
                return (1, "", "unsupported")

            backend = dm.DeviceMonitorBackend(
                state_dir=Path(tmp_nvme) / "state",
                pool_mount=Path(tmp_nvme) / "pool0",
                cmd_runner=_nvme_runner,
                clock=clock,
                wall_clock=clock.wall,
                drive_ttl_sec=300,
            )
            try:
                # Default schedule disabled: 0 SMART requests
                backend.run_diagnostics_tick()
                self.assertEqual(nvme_smart_cmds, [])

                # Enable due daily quick schedule with skipStandby=True: MUST still issue 0 SMART requests
                backend.smart_tests.update_schedule(_due_schedule())
                backend.run_diagnostics_tick()
                self.assertEqual(nvme_smart_cmds, [])
                self.assertEqual(backend.smart_tests.status()["active"], {})
                self.assertTrue(any("TRAN" in " ".join(c) for c in nvme_lsblk_cmds))
            finally:
                backend.close()

        # 2) Mixed synthetic fleet: unsupported transports (nvme/usb/tran=None/missing tran key),
        #    SATA standby, SATA unknown power mode, and SATA active.
        mixed_lsblk = json.dumps({
            "blockdevices": [
                {"name": "nvme0n1", "type": "disk", "model": "NVMeDisk", "serial": "N1", "tran": "nvme"},
                {"name": "sde", "type": "disk", "model": "UsbDisk", "serial": "U1", "tran": "usb"},
                {"name": "sdd", "type": "disk", "model": "UnknownTranDisk", "serial": "X1", "tran": None},
                {"name": "sdf", "type": "disk", "model": "MissingTranDisk", "serial": "M1"},
                {"name": "sda", "type": "disk", "model": "ActiveSata", "serial": "A1", "tran": "sata"},
                {"name": "sdb", "type": "disk", "model": "StandbySata", "serial": "B1", "tran": "sata"},
                {"name": "sdc", "type": "disk", "model": "UnknownPowerSata", "serial": "C1", "tran": "sata"},
            ]
        })
        with tempfile.TemporaryDirectory() as tmp_mix:
            smart_cmds: list[list[str]] = []

            def _mixed_runner(cmd: list[str], timeout: float = 10.0) -> tuple[int, str, str]:
                if cmd[0] == "lsblk":
                    return (0, mixed_lsblk, "")
                if "smartctl" in cmd[0]:
                    smart_cmds.append(list(cmd))
                    dev = cmd[-1]
                    if "-i" in cmd and "-n" in cmd and "standby,0,2" in cmd:
                        if dev == "/dev/sda":
                            return (0, json.dumps({"power_mode": {"name": "ACTIVE or IDLE"}}), "")
                        if dev == "/dev/sdb":
                            return (2, json.dumps({"power_mode": {"name": "STANDBY"}}), "")
                        if dev == "/dev/sdc":
                            return (
                                2,
                                json.dumps({
                                    "smartctl": {
                                        "messages": [
                                            {"string": "CHECK POWER MODE: not implemented", "severity": "error"}
                                        ]
                                    }
                                }),
                                "",
                            )
                    if "-l" in cmd and "selftest" in cmd:
                        return (0, json.dumps({"ata_smart_self_test_log": {"standard": {"table": []}}}), "")
                    if "-t" in cmd:
                        return (0, "Testing has begun.\n", "")
                return (1, "", "unsupported")

            mgr = dm.SmartSelfTestManager(
                Path(tmp_mix) / "state",
                cmd_runner=_mixed_runner,
                wall_clock=lambda: base_ts,
            )
            mgr.update_schedule(_due_schedule())
            results = mgr.tick_schedule()
            by_device = {
                (item["device"] if item.get("skipped") else item["test"]["device"]): item
                for item in results
            }

            # Unsupported / unknown transport drives (including omitted tran key on sd*):
            # skipped as unknown with 0 smartctl calls
            for dev in ("/dev/nvme0n1", "/dev/sde", "/dev/sdd", "/dev/sdf"):
                self.assertTrue(by_device[dev]["skipped"])
                self.assertEqual(by_device[dev]["reason"], "unknown")
                self.assertEqual(by_device[dev]["powerState"], "unknown")
                self.assertEqual([c for c in smart_cmds if c[-1] == dev], [])

            # SATA standby & SATA unknown power mode: only precheck -i, never baseline -l or launch -t
            self.assertTrue(by_device["/dev/sdb"]["skipped"])
            self.assertEqual(by_device["/dev/sdb"]["reason"], "standby")
            self.assertEqual(by_device["/dev/sdb"]["powerState"], "standby")
            sdb_cmds = [c for c in smart_cmds if c[-1] == "/dev/sdb"]
            self.assertEqual(len(sdb_cmds), 1)
            self.assertIn("-i", sdb_cmds[0])
            self.assertFalse(any("-t" in c or "-l" in c for c in sdb_cmds))

            self.assertTrue(by_device["/dev/sdc"]["skipped"])
            self.assertEqual(by_device["/dev/sdc"]["reason"], "unknown")
            self.assertEqual(by_device["/dev/sdc"]["powerState"], "unknown")
            sdc_cmds = [c for c in smart_cmds if c[-1] == "/dev/sdc"]
            self.assertEqual(len(sdc_cmds), 1)
            self.assertIn("-i", sdc_cmds[0])
            self.assertFalse(any("-t" in c or "-l" in c for c in sdc_cmds))

            # Active SATA drive: keeps normal precheck + baseline + launch behavior
            self.assertFalse(by_device["/dev/sda"]["skipped"])
            self.assertEqual(by_device["/dev/sda"]["test"]["status"], "running")
            sda_cmds = [c for c in smart_cmds if c[-1] == "/dev/sda"]
            self.assertTrue(any("-t" in c and "short" in c for c in sda_cmds))
            self.assertEqual(list(mgr.status()["active"].keys()), ["/dev/sda"])


if __name__ == "__main__":
    unittest.main()

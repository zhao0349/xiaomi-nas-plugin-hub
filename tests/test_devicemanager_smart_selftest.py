"""SMART self-test lifecycle, power-state parsing, and log attribution unit tests for Device Manager."""

from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from typing import Any

from tests.helpers.devicemanager_backend_fixtures import dm


class DeviceManagerSmartSelftestTest(unittest.TestCase):
    def test_smart_self_test_lifecycle_standby_guard_and_nvme_progress(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            now = [1700000000.0]
            notifications: list[dict[str, Any]] = []
            commands: list[list[str]] = []
            ata_poll_stage = [0]

            class _FakeNotifier:
                def upsert(self, task_id: str, **kwargs: Any) -> None:
                    notifications.append({"task_id": task_id, **kwargs})

            lsblk_json = json.dumps({
                "blockdevices": [
                    {"name": "sda", "type": "disk", "model": "WDC WD40", "tran": "sata"},
                    {"name": "sdb", "type": "disk", "model": "ST4000", "tran": "sata"},
                    {"name": "nvme0n1", "type": "disk", "model": "NVMe SSD", "tran": "nvme"},
                ]
            })

            def _runner(cmd: list[str], timeout: float = 10.0) -> tuple[int, str, str]:
                commands.append(list(cmd))
                if cmd[0] == "lsblk":
                    return (0, lsblk_json, "")
                if "-c" in cmd and "-l" in cmd and "selftest" in cmd and "-j" in cmd:
                    dev = cmd[-1]
                    if dev == "/dev/sda":
                        if ata_poll_stage[0] == 0:
                            ata_poll_stage[0] = 1
                            return (0, json.dumps({
                                "ata_smart_data": {
                                    "self_test": {
                                        "status": {
                                            "value": 245,
                                            "string": "in progress, 50% remaining",
                                            "remaining_percent": 50,
                                        },
                                        "polling_minutes": {"short": 2, "extended": 120},
                                    }
                                }
                            }), "")
                        return (0, json.dumps({
                            "ata_smart_data": {
                                "self_test": {
                                    "status": {"value": 0, "string": "completed without error", "passed": True},
                                }
                            }
                        }), "")
                    if dev == "/dev/nvme0n1":
                        return (0, json.dumps({
                            "nvme_self_test_log": {
                                "current_self_test_operation": {"value": 2, "string": "Extended device self-test operation"},
                                "current_self_test_completion_percent": 40,
                            }
                        }), "")
                if "-l" in cmd and "selftest" in cmd and "-j" in cmd:
                    return (0, json.dumps({"ata_smart_self_test_log": {"standard": {"table": []}}}), "")
                if "-n" in cmd and "standby,0,2" in cmd:
                    dev = cmd[-1]
                    if dev == "/dev/sdb":
                        return (2, json.dumps({"power_mode": {"name": "STANDBY"}}), "")
                    return (0, json.dumps({"power_mode": {"name": "ACTIVE or IDLE"}}), "")
                if "-t" in cmd:
                    return (0, "Testing has begun.\n", "")
                if "-X" in cmd:
                    return (0, "Self-testing aborted by host\n", "")
                return (1, "", "unsupported")

            mgr = dm.SmartSelfTestManager(
                state_dir,
                smartctl_bin="/usr/sbin/smartctl",
                cmd_runner=_runner,
                wall_clock=lambda: now[0],
                notifier=_FakeNotifier(),
            )

            # Standby drive without confirmWake is blocked before invoking smartctl -t
            with self.assertRaises(dm.StandbyConfirmRequiredError):
                mgr.start_test("sdb", "short", confirm_wake=False)
            self.assertFalse(any("-t" in c and "/dev/sdb" in c for c in commands))

            # Explicit confirmWake allows launching test on standby drive
            started_sdb = mgr.start_test("/dev/sdb", "short", confirm_wake=True)
            self.assertEqual(started_sdb["test"]["device"], "/dev/sdb")
            self.assertTrue(any("-t" in c and "/dev/sdb" in c for c in commands))
            mgr.abort_test("sdb")

            # Active SATA drive lifecycle: start -> conflict -> 50% poll -> completed
            started_sda = mgr.start_test("sda", "short")
            self.assertEqual(started_sda["test"]["status"], "running")
            with self.assertRaises(dm.SmartTestConflictError):
                mgr.start_test("sda", "long")

            now[0] += 30.0
            mgr.poll_active_tests()
            status_mid = mgr.status()
            self.assertEqual(len(status_mid["active"]), 1)
            self.assertEqual(status_mid["active"]["/dev/sda"]["progressPercent"], 50)
            self.assertEqual(status_mid["active"]["/dev/sda"]["remainingSec"], 60)

            now[0] += 60.0
            mgr.poll_active_tests()
            status_done = mgr.status()
            self.assertEqual(status_done["active"], {})
            self.assertEqual(status_done["history"][0]["device"], "/dev/sda")
            self.assertEqual(status_done["history"][0]["status"], "passed")
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE((state_dir / "smart-history.json").stat().st_mode), 0o600)

            # NVMe extended test: progress polling + abort
            mgr.start_test("nvme0n1", "long")
            mgr.poll_active_tests()
            nvme_active = mgr.status()["active"]["/dev/nvme0n1"]
            self.assertEqual(nvme_active["device"], "/dev/nvme0n1")
            self.assertEqual(nvme_active["progressPercent"], 40)

            aborted = mgr.abort_test("nvme0n1")
            self.assertTrue(aborted["aborted"])
            self.assertEqual(mgr.status()["active"], {})
            self.assertEqual(mgr.status()["history"][0]["status"], "aborted")

            # Verify HubNotificationReporter received running, succeeded, and interrupted transitions
            statuses = [n.get("status") for n in notifications]
            self.assertIn("running", statuses)
            self.assertIn("succeeded", statuses)
            self.assertIn("interrupted", statuses)

    def test_smart_power_state_parsing_and_unknown_guard(self) -> None:
        # Pure parsing synthetic regressions:
        # 1. Explicit active/idle (both legacy string and smartmontools 7.5 structured object)
        #    with 'standby' inside smartctl.argv metadata must NOT be misclassified as standby
        active_with_argv = {
            "smartctl": {"argv": ["smartctl", "-n", "standby,0,2", "-i", "-j", "/dev/sda"]},
            "power_mode": "ACTIVE or IDLE",
        }
        active_struct = {
            "smartctl": {"argv": ["smartctl", "-n", "standby,0,2", "-i", "-j", "/dev/sda"]},
            "power_mode": {"name": "ACTIVE or IDLE"},
        }
        active_raw = json.dumps(active_struct)
        self.assertEqual(dm._parse_smart_power_state(0, active_with_argv), "active")
        self.assertEqual(dm._parse_smart_power_state(0, active_struct), "active")
        self.assertFalse(dm._is_smart_standby(0, active_raw, active_struct))

        # 2. Explicit standby (both legacy string and structured object)
        standby_payload = {
            "smartctl": {"argv": ["smartctl", "-n", "standby,0,2", "-i", "-j", "/dev/sdb"]},
            "power_mode": {"name": "STANDBY"},
        }
        self.assertEqual(dm._parse_smart_power_state(2, {"power_mode": "STANDBY"}), "standby")
        self.assertEqual(dm._parse_smart_power_state(2, standby_payload), "standby")
        self.assertTrue(dm._is_smart_standby(2, json.dumps(standby_payload), standby_payload))

        # 3. Empty, unrecognized string/object name, or unsupported message -> unknown
        unknown_empty: dict[str, Any] = {}
        unknown_weird = {
            "smartctl": {"argv": ["smartctl", "-n", "standby,0,2", "-i", "-j", "/dev/sdc"]},
            "power_mode": "UNRECOGNIZED_STATE",
        }
        unknown_struct = {
            "smartctl": {"argv": ["smartctl", "-n", "standby,0,2", "-i", "-j", "/dev/sdc"]},
            "power_mode": {"name": "UNKNOWN_VENDOR_MODE"},
        }
        unsupported_msg = {
            "smartctl": {
                "argv": ["smartctl", "-n", "standby,0,2", "-i", "-j", "/dev/sdd"],
                "messages": [{"string": "CHECK POWER MODE not implemented, exit(2)"}],
            }
        }
        self.assertEqual(dm._parse_smart_power_state(1, unknown_empty), "unknown")
        self.assertFalse(dm._is_smart_standby(1, "", unknown_empty))
        self.assertEqual(dm._parse_smart_power_state(0, unknown_weird), "unknown")
        self.assertEqual(dm._parse_smart_power_state(0, unknown_struct), "unknown")
        self.assertEqual(dm._parse_smart_power_state(2, unsupported_msg), "unknown")
        self.assertFalse(dm._is_smart_standby(0, json.dumps(unknown_weird), unknown_weird))

        # End-to-end SmartSelfTestManager guard across active / standby / unknown / unsupported
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            base_ts = 1700000000.0
            now_dt = dm.datetime.fromtimestamp(base_ts)
            launched: list[tuple[str, str]] = []
            precheck_cmds: list[list[str]] = []
            lsblk_json = json.dumps({
                "blockdevices": [
                    {"name": "sda", "type": "disk", "model": "ActiveDisk", "tran": "sata"},
                    {"name": "sdb", "type": "disk", "model": "StandbyDisk", "tran": "sata"},
                    {"name": "sdc", "type": "disk", "model": "UnknownDisk", "tran": "sata"},
                    {"name": "sdd", "type": "disk", "model": "UnsupportedDisk", "tran": "sata"},
                ]
            })

            def _runner(cmd: list[str], timeout: float = 10.0) -> tuple[int, str, str]:
                if cmd[0] == "lsblk":
                    return (0, lsblk_json, "")
                if "-n" in cmd and "-i" in cmd:
                    precheck_cmds.append(list(cmd))
                    # Must pass STATUS2 so smartctl stops on unsupported/unknown power mode
                    self.assertIn("standby,0,2", cmd)
                    dev = cmd[-1]
                    if dev == "/dev/sda":
                        return (0, active_raw, "")
                    if dev == "/dev/sdb":
                        return (2, json.dumps(standby_payload), "")
                    if dev == "/dev/sdd":
                        return (2, json.dumps(unsupported_msg), "")
                    return (2, json.dumps(unknown_struct), "")
                if "-t" in cmd:
                    launched.append((cmd[-1], cmd[cmd.index("-t") + 1]))
                    return (0, "Testing has begun.\n", "")
                return (1, "", "unsupported")

            mgr = dm.SmartSelfTestManager(state_dir, cmd_runner=_runner, wall_clock=lambda: base_ts)
            # Default install policy: quick/extended disabled, skipStandby enabled
            default_sched = mgr.status()["schedule"]
            self.assertFalse(default_sched["quick"]["enabled"])
            self.assertFalse(default_sched["extended"]["enabled"])
            self.assertTrue(default_sched["skipStandby"])

            mgr.update_schedule({
                "skipStandby": True,
                "devices": [],
                "quick": {
                    "enabled": True,
                    "frequency": "daily",
                    "dayOfWeek": now_dt.weekday(),
                    "dayOfMonth": 1,
                    "hour": now_dt.hour,
                    "minute": now_dt.minute,
                },
                "extended": default_sched["extended"],
            })
            results = mgr.tick_schedule()
            # Only active /dev/sda (structured power_mode.name) is launched; standby sdb, unknown sdc, unsupported sdd are skipped
            self.assertEqual(launched, [("/dev/sda", "short")])
            self.assertEqual(len(precheck_cmds), 4)
            skipped_reasons = {r["device"]: r["reason"] for r in results if r.get("skipped")}
            self.assertEqual(
                skipped_reasons,
                {"/dev/sdb": "standby", "/dev/sdc": "unknown", "/dev/sdd": "unknown"},
            )

            # Manual run on unknown/unsupported-state drives requires explicit confirmation
            for dev_name in ("sdc", "sdd"):
                with self.assertRaises(dm.StandbyConfirmRequiredError) as ctx_unknown:
                    mgr.start_test(dev_name, "short", confirm_wake=False)
                self.assertEqual(ctx_unknown.exception.power_state, "unknown")
            self.assertEqual(launched, [("/dev/sda", "short")])

            # Explicit confirmWake=True allows manual launch on unknown-state drive
            started_sdc = mgr.start_test("sdc", "short", confirm_wake=True)
            self.assertEqual(started_sdc["test"]["device"], "/dev/sdc")
            self.assertEqual(launched[-1], ("/dev/sdc", "short"))

    def test_smart_selftest_reset_interruption_precedence_and_log_attribution(self) -> None:
        now_ms = 1700001000000
        started_ms = 1700000000000

        # 1. Extended test explicitly interrupted by host reset while table[0] is a prior passed Short test
        reset_payload = {
            "ata_smart_data": {
                "self_test": {
                    "status": {
                        "value": 32,
                        "string": "was interrupted by the host with a hard or soft reset",
                    }
                }
            },
            "ata_smart_self_test_log": {
                "standard": {
                    "table": [
                        {
                            "type": {"value": 1, "string": "Short offline"},
                            "status": {"value": 0, "string": "Completed without error", "passed": True},
                            "lifetime_hours": 100,
                        }
                    ]
                }
            },
        }
        parsed_reset = dm._parse_smart_selftest_progress(
            reset_payload, "long", started_ms, now_ms, 3600
        )
        self.assertFalse(parsed_reset["running"])
        self.assertEqual(parsed_reset["status"], "aborted")
        self.assertNotEqual(parsed_reset["status"], "passed")

        # 2. No explicit interruption, but table[0] belongs to a prior Short test while current run is Extended:
        #    keeps waiting before timeout, and resolves to unknown (never passed) after timeout
        mismatched_log_payload = {
            "ata_smart_data": {
                "self_test": {
                    "status": {"value": 0, "string": "completed without error", "passed": True}
                }
            },
            "ata_smart_self_test_log": {
                "standard": {
                    "table": [
                        {
                            "type": {"value": 1, "string": "Short offline"},
                            "status": {"value": 0, "string": "Completed without error", "passed": True},
                            "lifetime_hours": 100,
                        }
                    ]
                }
            },
        }
        parsed_mismatch_early = dm._parse_smart_selftest_progress(
            mismatched_log_payload, "long", started_ms, now_ms, 3600
        )
        self.assertTrue(parsed_mismatch_early["running"])
        self.assertNotEqual(parsed_mismatch_early["status"], "passed")
        parsed_mismatch_timeout = dm._parse_smart_selftest_progress(
            mismatched_log_payload, "long", started_ms, started_ms + 3700 * 1000, 3600
        )
        self.assertFalse(parsed_mismatch_timeout["running"])
        self.assertEqual(parsed_mismatch_timeout["status"], "unknown")
        self.assertNotEqual(parsed_mismatch_timeout["status"], "passed")

        # 3. Attributable Extended offline passed entry (new vs pre-start baseline or after observed running) -> passed
        matched_log_payload = {
            "ata_smart_data": {
                "self_test": {
                    "status": {"value": 0, "string": "completed without error", "passed": True}
                }
            },
            "ata_smart_self_test_log": {
                "standard": {
                    "table": [
                        {
                            "type": {"value": 2, "string": "Extended offline"},
                            "status": {"value": 0, "string": "Completed without error", "passed": True},
                            "lifetime_hours": 102,
                        }
                    ]
                }
            },
        }
        empty_baseline = dm._extract_selftest_log_fingerprint(
            {"ata_smart_self_test_log": {"standard": {"table": []}}}
        )
        parsed_match_new = dm._parse_smart_selftest_progress(
            matched_log_payload,
            "long",
            started_ms,
            now_ms,
            3600,
            baseline_log_fingerprint=empty_baseline,
        )
        self.assertFalse(parsed_match_new["running"])
        self.assertEqual(parsed_match_new["status"], "passed")

        parsed_match_observed = dm._parse_smart_selftest_progress(
            matched_log_payload,
            "long",
            started_ms,
            now_ms,
            3600,
            observed_running=True,
        )
        self.assertFalse(parsed_match_observed["running"])
        self.assertEqual(parsed_match_observed["status"], "passed")

        # Pre-existing Extended offline entry unchanged from baseline with no observed running -> never passed
        same_baseline = dm._extract_selftest_log_fingerprint(matched_log_payload)
        parsed_stale_same_type = dm._parse_smart_selftest_progress(
            matched_log_payload,
            "long",
            started_ms,
            started_ms + 3700 * 1000,
            3600,
            observed_running=False,
            baseline_log_fingerprint=same_baseline,
        )
        self.assertFalse(parsed_stale_same_type["running"])
        self.assertEqual(parsed_stale_same_type["status"], "unknown")

    def test_smart_selftest_round_attribution_empty_history_and_untyped_logs(self) -> None:
        # 1. 1-hour extended ATA self-test polled after 2.1s with value=0, passed=true and empty history
        #    must NOT immediately report passed; keeps waiting and becomes unknown after timeout without succeeded notif.
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            now = [1700000000.0]
            notifications: list[dict[str, Any]] = []

            class _FakeNotifier:
                def upsert(self, task_id: str, **kwargs: Any) -> None:
                    notifications.append({"task_id": task_id, **kwargs})

            lsblk_json = json.dumps({
                "blockdevices": [{"name": "sda", "type": "disk", "model": "WDC", "tran": "sata"}]
            })
            ata_never_run_payload = json.dumps({
                "ata_smart_data": {
                    "self_test": {
                        "status": {"value": 0, "string": "completed without error", "passed": True}
                    }
                },
                "ata_smart_self_test_log": {"standard": {"table": []}},
            })

            def _runner_empty(cmd: list[str], timeout: float = 10.0) -> tuple[int, str, str]:
                if cmd[0] == "lsblk":
                    return (0, lsblk_json, "")
                if "-l" in cmd and "selftest" in cmd:
                    return (0, ata_never_run_payload, "")
                if "-n" in cmd and "standby,0,2" in cmd:
                    return (0, json.dumps({"power_mode": {"name": "ACTIVE or IDLE"}}), "")
                if "-t" in cmd:
                    return (0, "Testing has begun.\nPlease wait 60 minutes for test to complete.\n", "")
                return (1, "", "unsupported")

            mgr = dm.SmartSelfTestManager(
                state_dir,
                cmd_runner=_runner_empty,
                wall_clock=lambda: now[0],
                notifier=_FakeNotifier(),
            )
            mgr.start_test("sda", "long")
            # First poll only 2.1s later: must keep waiting, never immediately passed
            now[0] += 2.1
            mgr.poll_active_tests()
            st_early = mgr.status()
            self.assertIn("/dev/sda", st_early["active"])
            self.assertEqual(st_early["history"], [])
            self.assertNotIn("succeeded", [n.get("status") for n in notifications])

            # After 1-hour timeout with still no round evidence: unknown, never succeeded
            now[0] += 3700.0
            mgr.poll_active_tests()
            st_done = mgr.status()
            self.assertEqual(st_done["active"], {})
            self.assertEqual(st_done["history"][0]["status"], "unknown")
            self.assertNotIn("succeeded", [n.get("status") for n in notifications])
            self.assertEqual(notifications[-1]["status"], "interrupted")

        # 2. Untyped ATA & NVMe old logs (type matcher returns None) must NEVER be marked passed
        started_ms = 1700000000000
        untyped_ata = {
            "ata_smart_data": {
                "self_test": {"status": {"value": 0, "string": "completed without error", "passed": True}}
            },
            "ata_smart_self_test_log": {
                "standard": {
                    "table": [
                        {"status": {"value": 0, "string": "Completed without error", "passed": True}, "lifetime_hours": 50}
                    ]
                }
            },
        }
        untyped_nvme = {
            "nvme_self_test_log": {
                "current_self_test_operation": {"value": 0, "string": "No device self-test operation in progress"},
                "table": [
                    {"self_test_result": {"value": 0, "string": "Operation completed without error"}, "power_on_hours": 50}
                ],
            }
        }
        for label, payload in (("ata_untyped", untyped_ata), ("nvme_untyped", untyped_nvme)):
            with self.subTest(case=label):
                early = dm._parse_smart_selftest_progress(
                    payload, "long", started_ms, started_ms + 2100, 3600
                )
                self.assertTrue(early["running"])
                self.assertNotEqual(early["status"], "passed")
                timed_out = dm._parse_smart_selftest_progress(
                    payload, "long", started_ms, started_ms + 3700 * 1000, 3600
                )
                self.assertFalse(timed_out["running"])
                self.assertEqual(timed_out["status"], "unknown")
                self.assertNotEqual(timed_out["status"], "passed")

        # 3. Newly added NVMe log entry with matching type vs pre-start baseline -> passed
        nvme_before = dm._extract_selftest_log_fingerprint(
            {"nvme_self_test_log": {"table": []}}
        )
        nvme_after = {
            "nvme_self_test_log": {
                "current_self_test_operation": {"value": 0, "string": "No device self-test operation in progress"},
                "table": [
                    {
                        "self_test_code": {"value": 2, "string": "Extended device self-test operation"},
                        "self_test_result": {"value": 0, "string": "Operation completed without error"},
                        "power_on_hours": 51,
                    }
                ],
            }
        }
        parsed_nvme_new = dm._parse_smart_selftest_progress(
            nvme_after,
            "long",
            started_ms,
            started_ms + 30000,
            3600,
            baseline_log_fingerprint=nvme_before,
        )
        self.assertFalse(parsed_nvme_new["running"])
        self.assertEqual(parsed_nvme_new["status"], "passed")

    def test_smart_selftest_unconfirmed_result_never_marked_passed(self) -> None:
        cases = [
            ("read_error", (1, "", "smartctl read failed")),
            ("empty_output", (0, "", "")),
            ("unrecognized_json", (0, json.dumps({"smartctl": {"argv": ["smartctl", "-l", "selftest"]}}), "")),
        ]
        for label, poll_reply in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                state_dir = Path(tmp) / "state"
                now = [1700000000.0]
                notifications: list[dict[str, Any]] = []

                class _FakeNotifier:
                    def upsert(self, task_id: str, **kwargs: Any) -> None:
                        notifications.append({"task_id": task_id, **kwargs})

                lsblk_json = json.dumps({
                    "blockdevices": [{"name": "sda", "type": "disk", "model": "WDC", "tran": "sata"}]
                })

                def _runner(cmd: list[str], timeout: float = 10.0) -> tuple[int, str, str]:
                    if cmd[0] == "lsblk":
                        return (0, lsblk_json, "")
                    if "-l" in cmd and "selftest" in cmd:
                        return poll_reply
                    if "-n" in cmd and "standby,0,2" in cmd:
                        return (0, json.dumps({"power_mode": {"name": "ACTIVE or IDLE"}}), "")
                    if "-t" in cmd:
                        return (0, "Testing has begun.\n", "")
                    return (1, "", "unsupported")

                mgr = dm.SmartSelfTestManager(
                    state_dir,
                    cmd_runner=_runner,
                    wall_clock=lambda: now[0],
                    notifier=_FakeNotifier(),
                )
                mgr.start_test("sda", "short")
                # Advance past estimated 120s duration
                now[0] += 300.0
                mgr.poll_active_tests()
                st = mgr.status()
                self.assertEqual(st["active"], {})
                self.assertEqual(len(st["history"]), 1)
                self.assertEqual(st["history"][0]["status"], "unknown")
                self.assertNotEqual(st["history"][0]["status"], "passed")
                self.assertNotIn("succeeded", [n.get("status") for n in notifications])
                self.assertEqual(notifications[-1]["status"], "interrupted")


if __name__ == "__main__":
    unittest.main()

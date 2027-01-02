"""Unit tests for the unified Device Manager monitoring backend, UPS monitor, and HTTP server."""

from __future__ import annotations

import http.client
import importlib.util
import json
import os
import re
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from email.message import Message
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, build_opener, urlopen

from tests._helpers import FakeClock, REPO_ROOT, UnixHTTPHandler, start_test_server

SERVER_PATH = REPO_ROOT / "adapters" / "devicemanager" / "runtime" / "server.py"


def _load_dm_module():
    spec = importlib.util.spec_from_file_location("devicemanager_server", SERVER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["devicemanager_server"] = module
    spec.loader.exec_module(module)
    return module


dm = _load_dm_module()


def _mountinfo_entry(path: Path, mount_id: int = 36) -> str:
    escaped = str(path.absolute())
    for char, octal in (("\\", "\\134"), (" ", "\\040"), ("\t", "\\011"), ("\n", "\\012")):
        escaped = escaped.replace(char, octal)
    return f"{mount_id} 1 0:39 / {escaped} rw shared:1 - fuse.cfs cfs rw\n"


class DeviceManagerBackendTest(unittest.TestCase):
    def test_storage_mount_loss_and_recovery_persist_history_gaps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "nas/pool0"
            pool.mkdir(parents=True)  # Unmounting can leave the directory in place.
            mountinfo = root / "proc/self/mountinfo"
            mountinfo.parent.mkdir(parents=True)
            clock = FakeClock()
            backend = dm.DeviceMonitorBackend(
                state_dir=root / "state", proc_root=root / "proc", sys_root=root / "sys",
                pool_mount=pool, clock=clock, wall_clock=clock.wall,
                cmd_runner=lambda cmd, timeout=5.0: (1, "", "offline"),
                boot_id_reader=lambda: "boot-storage", shutdown_executor=lambda: self.fail("must not poweroff"),
            )
            root_entry = "1 0 0:1 / / rw - overlay overlay rw\n"
            expected_used = [None, 600 * 4096, None, 602 * 4096]
            stats = Mock(f_blocks=1000, f_bavail=400, f_frsize=4096)
            with patch.object(dm.os, "statvfs", return_value=stats, create=True) as statvfs:
                for index, entry in enumerate(("", _mountinfo_entry(pool), "", _mountinfo_entry(pool, 37))):
                    with self.subTest(sample=index):
                        mountinfo.write_text(root_entry + entry, encoding="utf-8")
                        stats.f_bavail = 398 if index == 3 else 400
                        statvfs.reset_mock()
                        clock.advance(60)
                        snap = backend.sample_live_snapshot()
                        backend.record_history_point(snap)
                        self.assertEqual(snap["storage"]["usedBytes"], expected_used[index])
                        if entry:
                            self.assertEqual(snap["storage"]["source"], "statvfs")
                            statvfs.assert_called_once_with(pool)
                        else:
                            self.assertEqual(snap["storage"]["source"], "unavailable")
                            for field in ("percent", "totalBytes", "usedBytes", "freeBytes"):
                                self.assertIsNone(snap["storage"][field])
                            statvfs.assert_not_called()

            self.assertTrue(pool.is_dir())
            self.assertTrue(backend.flush_history(force=True))
            saved = json.loads(backend.history_file.read_text(encoding="utf-8"))
            reloaded = dm.DeviceMonitorBackend(state_dir=root / "state")
            self.assertEqual(reloaded.get_history()["points"], saved)
            self.assertEqual([point["storageUsedBytes"] for point in saved], expected_used)
            self.assertEqual([point["storagePercent"] for point in saved], [None, 60.0, None, 60.2])

    def test_default_storage_reader_checks_exact_mount_and_discards_races(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool with space"
            pool.mkdir()
            mountinfo = root / "proc/self/mountinfo"
            mountinfo.parent.mkdir(parents=True)
            backend = dm.DeviceMonitorBackend(state_dir=root / "state", proc_root=root / "proc", pool_mount=pool)
            root_entry = "1 0 0:39 / / rw - fuse.cfs cfs rw\n"
            mounted = _mountinfo_entry(pool)
            stats = Mock(f_blocks=1000, f_bavail=400, f_frsize=4096)
            with patch.object(dm.os, "statvfs", return_value=stats, create=True) as statvfs, \
                    patch.object(dm.shutil, "disk_usage") as disk_usage:
                for content in (None, b"", b"\xff", b"36 1 0:39 /\n",
                                mounted.split(" - ")[0].encode(), root_entry.encode(),
                                _mountinfo_entry(Path(str(pool) + "1")).encode(),
                                _mountinfo_entry(pool / "owner/data").encode(),
                                (mounted + _mountinfo_entry(pool, 37)).encode()):
                    with self.subTest(mountinfo=content):
                        if content is not None:
                            mountinfo.write_bytes(content)
                        self.assertIsNone(backend.statvfs_reader(pool))
                        statvfs.assert_not_called()
                        disk_usage.assert_not_called()

                mountinfo.unlink()
                mountinfo.mkdir()  # A read error must also prevent a capacity query.
                self.assertIsNone(backend.statvfs_reader(pool))
                statvfs.assert_not_called()
                disk_usage.assert_not_called()
                mountinfo.rmdir()

                # The target is matched after decoding proc escapes, without a device/type heuristic.
                for target in (pool, Path(str(pool) + "\tline\n\\040"), Path(str(pool) + "\u00a0archive")):
                    other = b"9 1 0:39 / /other-\xff rw - tmpfs tmpfs rw\n"
                    mountinfo.write_bytes(other + _mountinfo_entry(target).encode())
                    self.assertEqual(backend.statvfs_reader(target), (1000 * 4096, 400 * 4096))

                mountinfo.write_text(mounted, encoding="utf-8")
                # A symlink before ".." could lead statvfs to a different filesystem.
                self.assertIsNone(backend.statvfs_reader(pool.parent / "alias" / ".." / pool.name))
                statvfs.side_effect = OSError("filesystem unavailable")
                self.assertIsNone(backend.statvfs_reader(pool))

                for changed in (root_entry, _mountinfo_entry(pool, 37)):
                    with self.subTest(changed_mount=changed):
                        mountinfo.write_text(mounted, encoding="utf-8")
                        def change_mount(_path):
                            mountinfo.write_text(changed, encoding="utf-8")
                            return stats
                        statvfs.side_effect = change_mount
                        self.assertIsNone(backend.statvfs_reader(pool))

    def test_rejected_post_reads_request_body_once_before_response(self) -> None:
        for reason, status in (("identity", 403), ("session", 401), ("csrf", 403)):
            with self.subTest(reason=reason):
                handler = object.__new__(dm.DeviceManagerRequestHandler)
                handler.path = "/plugin/u10001/devicemanager/api/ups/policy"
                handler.headers = {"Content-Length": "2"}
                handler.rfile = Mock()
                handler.rfile.read.return_value = b"{}"
                handler._has_conflicting_client_identity = Mock(return_value=reason == "identity")
                handler._verify_session = Mock(
                    return_value={"csrf": "expected"} if reason == "csrf" else None
                )
                handler._send_json = Mock(
                    side_effect=lambda *_: handler.rfile.read.assert_called_once_with(2)
                )
                handler.do_POST()
                handler.rfile.read.assert_called_once_with(2)
                self.assertEqual(handler._send_json.call_args.args[0], status)

    def test_counters_sensors_swap_and_history_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc, sys_root, state_dir, pool = root / "proc", root / "sys", root / "state", root / "nas/pool0"
            proc.mkdir(parents=True)
            sys_root.mkdir(parents=True)
            pool.mkdir(parents=True)
            clock = FakeClock(boottime=500.0, walltime=1700000000.0)

            backend = dm.DeviceMonitorBackend(
                state_dir=state_dir,
                proc_root=proc,
                sys_root=sys_root,
                pool_mount=root / "missing-pool",
                cmd_runner=lambda cmd, timeout=5.0: (1, "", "missing"),
                statvfs_reader=lambda p: None,
                clock=clock,
                wall_clock=clock.wall,
                boot_id_reader=lambda: "boot-alpha",
                shutdown_executor=lambda: self.fail("must not poweroff"),
            )
            missing_snap = backend.sample_live_snapshot()
            self.assertIsNone(missing_snap["cpu"]["percent"])
            self.assertEqual(missing_snap["cpu"]["source"], "unavailable")
            self.assertFalse(missing_snap["sensors"]["available"])
            self.assertEqual(backend.get_history()["points"], [])
            self.assertIsNone(backend.record_history_point(missing_snap)["maxFanRpm"])
            clock.advance(60)

            (proc / "loadavg").write_text("1.25 0.80 0.45 2/200 1001\n", encoding="utf-8")
            (proc / "uptime").write_text("3661.8 7000.0\n", encoding="utf-8")
            (proc / "meminfo").write_text(
                "MemTotal: 8000000 kB\nMemFree: 2000000 kB\nMemAvailable: 6000000 kB\nSwapTotal: 2000000 kB\nSwapFree: 1500000 kB\n",
                encoding="utf-8",
            )
            (proc / "stat").write_text("cpu  1000 0 500 8500 0 0 0 0 0 0\n", encoding="utf-8")
            for iface, state in (("eth0", "up"), ("eth1", "down"), ("docker0", "up"), ("lo", "up")):
                d = sys_root / "class/net" / iface
                d.mkdir(parents=True)
                (d / "operstate").write_text(f"{state}\n", encoding="utf-8")
            (proc / "net").mkdir(parents=True)
            (proc / "net/dev").write_text(
                "Inter-|\n face |\n    lo: 999 1 0 0 0 0 0 0 999 1\ndocker0: 888 1 0 0 0 0 0 0 888 1\n"
                "  eth0: 100000 10 0 0 0 0 0 0 50000 10\n  eth1: 500000 10 0 0 0 0 0 0 500000 10\n",
                encoding="utf-8",
            )
            for bname in ("sda", "sda1", "nvme0n1", "loop0"):
                (sys_root / "block" / bname).mkdir(parents=True)
            (proc / "diskstats").write_text(
                "   8 0 sda 10 0 100 5 20 0 200 5 0 5 10\n   8 1 sda1 10 0 9999 5 20 0 9999 5 0 5 10\n 259 0 nvme0n1 10 0 300 5 20 0 400 5 0 5 10\n",
                encoding="utf-8",
            )
            hw0 = sys_root / "class/hwmon/hwmon0"
            hw0.mkdir(parents=True)
            (hw0 / "name").write_text("coretemp\n", encoding="utf-8")
            (hw0 / "temp1_label").write_text("Package id 0\n", encoding="utf-8")
            (hw0 / "temp1_input").write_text("48000\n", encoding="utf-8")
            (hw0 / "fan1_input").write_text("1450\n", encoding="utf-8")
            (hw0 / "fan2_input").write_text("1800\n", encoding="utf-8")
            hw1 = sys_root / "class/hwmon/hwmon1"
            hw1.mkdir(parents=True)
            (hw1 / "name").write_text("drivetemp\n", encoding="utf-8")
            (hw1 / "temp1_input").write_text("56500\n", encoding="utf-8")

            backend.pool_mount = pool
            backend.statvfs_reader = lambda p: (1000 * 1024 * 1024, 400 * 1024 * 1024)
            backend.sample_live_snapshot()

            clock.advance(2.0)
            (proc / "stat").write_text("cpu  1040 0 510 8650 0 0 0 0 0 0\n", encoding="utf-8")
            (proc / "net/dev").write_text(
                "Inter-|\n face |\n  eth0: 120000 10 0 0 0 0 0 0 60000 10\n", encoding="utf-8"
            )
            (proc / "diskstats").write_text(
                "   8 0 sda 10 0 140 5 20 0 220 5 0 5 10\n 259 0 nvme0n1 10 0 360 5 20 0 480 5 0 5 10\n",
                encoding="utf-8",
            )

            snap = backend.sample_live_snapshot()
            self.assertEqual(snap["cpu"]["percent"], 25.0)
            self.assertEqual(snap["memory"]["percent"], 25.0)
            self.assertEqual(snap["memory"]["swapPercent"], 25.0)
            self.assertEqual(snap["storage"]["percent"], 60.0)
            self.assertEqual(snap["network"]["rxBps"], 10000)
            self.assertEqual(snap["diskIo"]["readBps"], 25600)
            self.assertEqual(snap["sensors"]["summary"]["maxCelsius"], 56.5)
            self.assertEqual(snap["sensors"]["summary"]["sensorLabel"], "硬盘1")
            self.assertEqual(snap["sensors"]["fans"][0]["rpm"], 1450)

            backend.record_history_point(snap)
            clock.advance(60)
            (hw0 / "fan1_input").write_text("0\n", encoding="utf-8")
            (hw0 / "fan2_input").unlink()
            backend.statvfs_reader = lambda p: (1000 * 1024 * 1024, 400 * 1024 * 1024 + 1024)
            backend.record_history_point(backend.sample_live_snapshot())

            # Include a point persisted by an older version alongside the new samples.
            self.assertTrue(backend.flush_history(force=True))
            saved = json.loads(backend.history_file.read_text(encoding="utf-8"))
            legacy = {"at": saved[0]["at"] - 60000, "cpuPercent": 12.5, "storagePercent": 60.0}
            backend.history_file.write_text(json.dumps([legacy, *saved]), encoding="utf-8")
            reloaded = dm.DeviceMonitorBackend(state_dir=state_dir, proc_root=proc, sys_root=sys_root, pool_mount=pool, clock=clock, wall_clock=clock.wall, boot_id_reader=lambda: "boot-alpha")
            points = reloaded.get_history()["points"]
            self.assertEqual([point["maxFanRpm"] for point in points], [None, None, 1800, 0])
            self.assertEqual([point["storageUsedBytes"] for point in points],
                             [None, None, 600 * 1024 * 1024, 600 * 1024 * 1024 - 1024])
            self.assertEqual(points[0]["cpuPercent"], 12.5)
            self.assertEqual(points[2]["cpuPercent"], 25.0)
            self.assertIsNone(dm.read_sensors(root / "empty-sys")["summary"]["maxCelsius"])

    def test_counter_membership_change_and_partial_read_reset_baselines(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            proc=root/"proc"
            (proc/"net").mkdir(parents=True)
            clock=FakeClock()
            backend=dm.DeviceMonitorBackend(state_dir=root/"state",proc_root=proc,sys_root=root/"sys",
                pool_mount=root/"pool",statvfs_reader=lambda _:None,clock=clock,wall_clock=clock.wall,
                boot_id_reader=lambda:"fixture",shutdown_executor=lambda:self.fail("not called"))
            counters=proc/"net/dev"
            counters.write_text("eth0: 10 1 0 0 0 0 0 0 12 1\neth1: 10000 1 0 0 0 0 0 0 10000 1")
            with patch.object(dm,"list_active_physical_interfaces",return_value=["eth0"]):
                backend.sample_live_snapshot()
            clock.advance(2)
            with patch.object(dm,"list_active_physical_interfaces",return_value=["eth0","eth1"]):
                self.assertIsNone(backend.sample_live_snapshot()["network"]["rxBps"])
                counters.write_text("eth0: 20 1 0 0 0 0 0 0 22 1")
                clock.advance(2)
                self.assertIsNone(backend.sample_live_snapshot()["network"]["rxBps"])
                counters.write_text("eth0: 30 1 0 0 0 0 0 0 32 1\neth1: 10000 1 0 0 0 0 0 0 10000 1")
                clock.advance(2)
                self.assertIsNone(backend.sample_live_snapshot()["network"]["rxBps"])
                counters.write_text("eth0: 50 1 0 0 0 0 0 0 52 1\neth1: 10000 1 0 0 0 0 0 0 10000 1")
                clock.advance(2)
                self.assertEqual(backend.sample_live_snapshot()["network"]["rxBps"],10)

    def test_rp05_fan_rpm_when_hwmon_has_no_reading(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sys_root = Path(tmp)
            vendor_rpm = sys_root / "module/mifan_rpm/parameters/p_rpm"
            vendor_rpm.parent.mkdir(parents=True)
            hwmon_rpm = sys_root / "class/hwmon/hwmon0/fan1_input"
            hwmon_rpm.parent.mkdir(parents=True)
            hwmon_rpm.write_text("-1\n", encoding="utf-8")

            for raw, expected in ((None, []), ("unavailable", []), ("-1", []), ("0", [0]), ("1380", [1380])):
                with self.subTest(vendor_rpm=raw):
                    if raw is not None:
                        vendor_rpm.write_text(raw + "\n", encoding="utf-8")
                    sensors = dm.read_sensors(sys_root)
                    self.assertEqual([(fan["source"], fan["rpm"]) for fan in sensors["fans"]],
                                     [("mifan_rpm", rpm) for rpm in expected])
                    self.assertEqual(sensors["summary"]["fanCount"], len(expected))

            hwmon_rpm.write_text("0\n", encoding="utf-8")
            fans = dm.read_sensors(sys_root)["fans"]
            self.assertEqual([(fan["source"], fan["rpm"]) for fan in fans], [("hwmon", 0)])

    def test_smart_standby_docker_stats_and_single_flight_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clock = FakeClock(boottime=1000.0, walltime=1700000000.0)
            recorded_cmds: list[list[str]] = []

            def fake_runner(cmd: list[str], timeout: float = 5.0) -> tuple[int, str, str]:
                recorded_cmds.append(list(cmd))
                if cmd[0] == "lsblk":
                    return (
                        0,
                        json.dumps({"blockdevices": [
                            {"name": "sda", "type": "disk", "size": 4000787030016, "model": "WD40EFZX", "serial": "WD-111", "rota": True},
                            {"name": "sdb", "type": "disk", "size": 4000787030016, "model": "ST4000VN008", "serial": "ST-222", "rota": True},
                            {"name": "sda1", "type": "part", "size": 1000000},
                        ]}),
                        "",
                    )
                if "smartctl" in cmd[0]:
                    if cmd[-1] == "/dev/sda":
                        return (0, json.dumps({"model_name": "WDC", "temperature": {"current": 36}, "smart_status": {"passed": True}, "power_on_time": {"hours": 1280}, "ata_smart_attributes": {"table": [{"id": 199, "raw": {"value": 2}}]}}), "")
                    return (2, json.dumps({"power_mode": "STANDBY"}), "")
                if cmd[:2] == ["/data/docker/docker", "ps"]:
                    return (0, "\n".join([
                        json.dumps({"ID": "c1", "Names": "/helper,/miot_central", "Image": "xiaomi/miot:1.0", "State": "running", "Status": "Up 2h"}),
                        json.dumps({"ID": "c2", "Names": "qbittorrent", "Image": "qb:latest", "State": "exited", "Status": "Exited"}),
                    ]), "")
                if cmd[:2] == ["/data/docker/docker", "stats"]:
                    return (0, json.dumps({"Name": "miot_central", "CPUPerc": "3.20%", "MemPerc": "4.50%", "MemUsage": "120MiB / 8GiB"}), "")
                if cmd[:2] == ["/data/docker/docker", "version"]:
                    return (0, "24.0.7\n", "")
                return (1, "", "")

            backend = dm.DeviceMonitorBackend(state_dir=root / "state", cmd_runner=fake_runner, clock=clock, wall_clock=clock.wall, boot_id_reader=lambda: "boot-beta")
            # 6 concurrent callers hit get_details() at once -> single-flight coalesces into 1 command batch
            results: list[dict[str, Any]] = []
            threads = [threading.Thread(target=lambda: results.append(backend.get_details()), daemon=True) for _ in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5.0)
            self.assertEqual(len(results), 6)
            smart_calls = [c for c in recorded_cmds if "smartctl" in c[0]]
            self.assertEqual(len(smart_calls), 2)
            for c in smart_calls:
                self.assertIn("standby,0", c)
            self.assertEqual(len([c for c in recorded_cmds if c[:2] == ["/data/docker/docker", "ps"]]), 1)

            sda, sdb = results[0]["drives"]["items"]
            self.assertEqual((sda["smartPassed"], sda["crcErrors"], sdb["standby"], sdb["smartPassed"]), (True, 2, True, None))

            docker_info = results[0]["docker"]
            c_run = next(c for c in docker_info["containers"] if c["id"] == "c1")
            c_exit = next(c for c in docker_info["containers"] if c["id"] == "c2")
            self.assertTrue(c_run["system"])
            self.assertEqual(c_run["stats"]["cpuPercent"], "3.20%")
            self.assertIsNone(c_exit["stats"])

            # Call 4s later hits both 300s drive cache and 10s docker cache with zero new commands
            before_cnt = len(recorded_cmds)
            clock.advance(4.0)
            backend.get_details()
            self.assertEqual(len(recorded_cmds), before_cnt)

    def test_ups_policy_300s_boot_id_persist_rollback_and_client_seq(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            clock = FakeClock(boottime=100.0, walltime=1700000000.0)
            uci_values: dict[str, str | None] = {
                "system.ups.state": "UPS", "system.ups.health": "HEALTH", "system.device.power": "sleep"
            }
            current_boot = ["boot-1"]
            shutdown_calls: list[float] = []
            fail_shutdown = [False]

            def fake_runner(cmd: list[str], timeout: float = 2.0) -> tuple[int, str, str]:
                if cmd[:3] == ["uci", "-q", "get"]:
                    v = uci_values.get(cmd[3])
                    return (0, f"{v}\n", "") if v is not None else (1, "", "not found")
                return (1, "", "")

            def fake_shutdown() -> None:
                shutdown_calls.append(clock.boottime)
                if fail_shutdown[0]:
                    raise RuntimeError("poweroff failed")

            ups = dm.UpsMonitor(state_dir=state_dir, cmd_runner=fake_runner, clock=clock, wall_clock=clock.wall, boot_id_reader=lambda: current_boot[0], shutdown_executor=fake_shutdown)
            # Default OFF: 500s on UPS never shuts down
            clock.advance(500.0)
            self.assertFalse(ups.tick()["policyEnabled"])
            self.assertEqual(shutdown_calls, [])

            # Persist failure must not mutate memory policyEnabled
            with patch.object(dm, "_atomic_write_json", side_effect=OSError("ROFS")):
                with self.assertRaises(OSError):
                    ups.set_policy(True, client_id="c1", client_seq=1)
            self.assertFalse(ups.snapshot()["policyEnabled"])

            # clientSeq out-of-order rejection & multi-client isolation
            self.assertTrue(ups.set_policy(True, client_id="c1", client_seq=2)["applied"])
            self.assertFalse(ups.set_policy(False, client_id="c1", client_seq=1)["applied"])
            self.assertTrue(ups.snapshot()["policyEnabled"])

            # Same-boot restart preserves remaining timer; ADAPTER/None resets; boot_id change resets
            battery = ups.tick()
            self.assertTrue(battery["timer"]["active"])
            self.assertIsNone(battery["timer"]["shutdownRequest"])
            self.assertIs(battery["connected"], True)
            self.assertEqual(battery["devicePower"], "sleep")
            # A request carrying the pre-outage mode gets the battery observation
            # even if the change fell between two requests.
            observed = ups.watch("ADAPTER")
            self.assertEqual(observed["ups"], battery)
            self.assertEqual(observed["ups"]["sampleBootMs"], int(clock.boottime * 1000))
            self.assertEqual(observed["sampledAtMs"], int(clock.wall() * 1000))
            clock.advance(180.0)
            # Waiting without a new hardware tick must not manufacture a current countdown.
            cached = {**battery, "sampleAgeMs": 180_000}
            self.assertEqual(ups.watch("UPS", timeout_sec=0), {**observed, "ups": cached})
            self.assertEqual(ups.snapshot(), cached)
            self.assertEqual((cached["sampledAtMs"], cached["timer"]["remainingSec"]), (observed["sampledAtMs"], 300))
            ups2 = dm.UpsMonitor(state_dir=state_dir, cmd_runner=fake_runner, clock=clock, wall_clock=clock.wall, boot_id_reader=lambda: current_boot[0], shutdown_executor=fake_shutdown)
            self.assertEqual(ups2.tick()["timer"]["remainingSec"], 300)
            # A short restart with a recently persisted battery sample
            # preserves the timer instead of extending the continuous outage.
            clock.advance(10.0)
            ups2.tick()
            ups2 = dm.UpsMonitor(state_dir=state_dir, cmd_runner=fake_runner, clock=clock, wall_clock=clock.wall,
                                 boot_id_reader=lambda: current_boot[0], shutdown_executor=fake_shutdown)
            self.assertEqual(ups2.tick()["timer"]["remainingSec"], 290)

            uci_values["system.ups.state"] = None
            with patch.object(dm, "_dm_log") as log:
                self.assertFalse(ups2.tick()["timer"]["active"])
                self.assertFalse(ups2.tick()["timer"]["active"])
                log.assert_called_once_with(None, dm.logging.WARNING, "ups_countdown_cancelled",
                                            reason="unknown_supply", persist=True)
            uci_values["system.ups.state"] = "UPS"
            self.assertTrue(ups2.tick()["timer"]["active"])
            uci_values["system.device.power"] = "wake"
            for state, connected in (("ADAPTER", True), ("DISABLE", False), (None, None)):
                uci_values["system.ups.state"] = state
                sample = ups2.tick()
                self.assertEqual((sample["state"], sample["health"], sample["connected"], sample["devicePower"]),
                                 (state, "HEALTH", connected, "wake"))
                self.assertFalse(sample["timer"]["active"])
            watched = []
            waiter = threading.Thread(target=lambda: watched.append(ups2.watch("UNKNOWN")), daemon=True)
            waiter.start()
            uci_values["system.ups.state"] = "UPS"
            ups2.tick()
            waiter.join(2)
            self.assertFalse(waiter.is_alive())
            self.assertEqual(watched[0]["ups"]["timer"]["remainingSec"], 300)
            current_boot[0] = "boot-2"
            clock.boottime = 50.0
            ups3 = dm.UpsMonitor(state_dir=state_dir, cmd_runner=fake_runner, clock=clock, wall_clock=clock.wall, boot_id_reader=lambda: current_boot[0], shutdown_executor=fake_shutdown)
            self.assertEqual(ups3.tick()["timer"]["elapsedSec"], 0)

            # Continuous 300s shutdown + 30s retry throttle on shutdown failure
            fail_shutdown[0] = True
            for _ in range(19):
                clock.advance(15.0)
                ups3.tick()
            clock.advance(15.0)
            failed = ups3.tick()["timer"]
            self.assertEqual((failed["shutdownRequest"], failed["retryInSec"]), ("failed", 30))
            self.assertIsNone(failed["remainingSec"])
            self.assertFalse(failed["active"])
            self.assertEqual(len(shutdown_calls), 1)
            clock.advance(15.0)
            self.assertEqual(ups3.tick()["timer"]["retryInSec"], 15)
            self.assertEqual(len(shutdown_calls), 1)
            fail_shutdown[0] = False
            clock.advance(15.0)
            accepted = ups3.tick()["timer"]
            self.assertEqual((accepted["shutdownRequest"], accepted["retryInSec"]), ("accepted", None))
            self.assertEqual(len(shutdown_calls), 2)

            resumed = dm.UpsMonitor(state_dir=state_dir, cmd_runner=fake_runner, clock=clock, wall_clock=clock.wall,
                                    boot_id_reader=lambda: current_boot[0], shutdown_executor=fake_shutdown)
            clock.advance(300.0)
            uci_values["system.ups.state"] = None
            resumed.tick()
            uci_values["system.ups.state"] = "UPS"
            self.assertEqual(resumed.tick()["timer"]["shutdownRequest"], "accepted")
            self.assertEqual(len(shutdown_calls), 2)
            uci_values["system.ups.state"] = "ADAPTER"
            self.assertIsNone(resumed.tick()["timer"]["shutdownRequest"])
            uci_values["system.ups.state"] = "UPS"
            self.assertEqual(resumed.tick()["timer"]["remainingSec"], 300)

    def test_ups_pending_and_unconfirmed_results_share_the_confirmed_supply_sample(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clock = FakeClock(boottime=100.0)
            entered = threading.Event()
            release = threading.Event()

            def run_command(cmd, timeout):
                if cmd[0] == "uci":
                    return (0, "UPS" if cmd[3] == "system.ups.state" else "HEALTH", "")
                self.assertEqual(cmd, ["systemctl", "poweroff"])
                entered.set()
                release.wait(3)
                return dm._default_cmd_runner(cmd, timeout)

            args = dict(state_dir=Path(tmp), cmd_runner=run_command, clock=clock, wall_clock=clock.wall,
                        boot_id_reader=lambda: "test-boot")
            ups = dm.UpsMonitor(**args)
            ups.set_policy(True)
            ups.tick()
            for _ in range(19):
                clock.advance(15.0)
                ups.tick()
            clock.advance(15.0)
            with patch.object(dm.subprocess, "run", side_effect=subprocess.TimeoutExpired("poweroff", 10)):
                runner = threading.Thread(target=ups.tick)
                runner.start()
                try:
                    self.assertTrue(entered.wait(2))
                    pending = ups.snapshot()
                    self.assertEqual(pending["timer"]["shutdownRequest"], "pending")
                    self.assertFalse(pending["timer"]["active"])
                    self.assertIsNone(pending["timer"]["remainingSec"])
                    restarted = dm.UpsMonitor(**args)
                    self.assertEqual(restarted.tick()["timer"]["shutdownRequest"], "unconfirmed")

                    # The command can finish between UCI reads. A waiting watch must see
                    # that result without making the underlying supply sample any younger.
                    original_wait = ups._sample_ready.wait_for

                    def release_when_watching(predicate, timeout=None):
                        release.set()
                        return original_wait(predicate, timeout)

                    clock.advance(2.0)
                    with patch.object(ups._sample_ready, "wait_for", side_effect=release_when_watching):
                        updated = ups.watch("UPS", timeout_sec=2)["ups"]
                finally:
                    release.set()
                    runner.join(3)
            self.assertEqual(updated["timer"]["shutdownRequest"], "unconfirmed")
            self.assertEqual(updated["timer"]["retryInSec"], 30)
            self.assertEqual(updated["sampledAtMs"], pending["sampledAtMs"])
            self.assertEqual(updated["sampleAgeMs"], 2000)
            self.assertGreater(updated["requestRevision"], pending["requestRevision"])
            self.assertEqual(ups.tick()["timer"]["retryInSec"], 28)
            self.assertIsNone(ups.set_policy(False)["timer"]["shutdownRequest"])
            # A response from the prior policy cannot reattach after the owner turns it off.
            ups.set_policy(True)
            ups.tick()
            for _ in range(19):
                clock.advance(15.0)
                ups.tick()
            clock.advance(15.0)
            ups.shutdown_executor = lambda: ups.set_policy(False)
            cancelled = ups.tick()
            self.assertFalse(cancelled["policyEnabled"])
            self.assertIsNone(cancelled["timer"]["shutdownRequest"])

    def test_ups_secondary_confirmation_aborts_shutdown_when_adapter_restored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            shutdown_calls: list[float] = []
            seq = ["UPS"] * 21 + ["ADAPTER"]
            c_sec = FakeClock(boottime=1000.0)
            ups_confirm = dm.UpsMonitor(
                state_dir=Path(tmp) / "confirm",
                cmd_runner=lambda cmd, timeout=5.0: (0, f"{seq.pop(0) if seq else 'UPS'}\n", "") if cmd[3] == "system.ups.state" else (0, "GOOD\n", ""),
                clock=c_sec,
                wall_clock=c_sec.wall,
                boot_id_reader=lambda: "b-confirm",
                shutdown_executor=lambda: shutdown_calls.append(c_sec.boottime),
            )
            ups_confirm.set_policy(True)
            ups_confirm.tick()
            for _ in range(19):
                c_sec.advance(15.0)
                ups_confirm.tick()
            c_sec.advance(15.0)
            self.assertFalse(ups_confirm.tick()["timer"]["active"])
            self.assertEqual(shutdown_calls, [])

    def test_ups_stale_samples_cannot_trigger_poweroff(self):
        with tempfile.TemporaryDirectory() as tmp:
            clock = FakeClock(boottime=100.0)
            calls = []
            args = dict(state_dir=Path(tmp), clock=clock, wall_clock=clock.wall,
                        boot_id_reader=lambda:"test-boot", shutdown_executor=lambda:calls.append(True),
                        cmd_runner=lambda cmd,timeout: (0,"UPS" if cmd[-1]=="system.ups.state" else "HEALTH",""))
            monitor = dm.UpsMonitor(**args)
            monitor.set_policy(True)
            monitor.tick()
            clock.advance(300)
            self.assertEqual(monitor.tick()["timer"]["remainingSec"], 300)
            clock.advance(300)
            restarted = dm.UpsMonitor(**args)
            self.assertEqual(restarted.tick()["timer"]["remainingSec"], 300)
            self.assertEqual(calls, [])

    def test_ups_origin_canonicalizes_default_port_and_legacy_binding(self):
        with tempfile.TemporaryDirectory() as tmp:
            pairing = dm.UpsMonitorPairing(Path(tmp))
            self.assertEqual(pairing.origin_for_host("EXAMPLE.test:443"), "https://example.test")
            self.assertEqual(pairing.origin_for_host("[2001:DB8::1]:8443"), "https://[2001:db8::1]:8443")
            dm._atomic_write_json(pairing.path, {"clientId":"a"*32,"secret":"b"*64,"origin":"https://EXAMPLE.test:443"})
            self.assertEqual(pairing.status()["origin"], "https://example.test")

    def test_static_ui_systemd_and_nginx_contracts(self) -> None:
        ui_dir = REPO_ROOT / "adapters" / "devicemanager" / "ui"
        index_html = (ui_dir / "index.html").read_text(encoding="utf-8")
        self.assertIn('name="dm-ui-engine" content="react-hyperglass"', index_html)
        self.assertIn("./assets/devicemanager.js", index_html)
        self.assertNotIn("app.js", index_html)
        self.assertNotIn("standalone.js", index_html)
        self.assertIn("@media (max-width: 768px)", (ui_dir / "styles.css").read_text(encoding="utf-8"))
        service_unit = (REPO_ROOT / "adapters/devicemanager/xiaomi-device-manager.service").read_text(encoding="utf-8")
        nginx_conf = (REPO_ROOT / "adapters/devicemanager/xiaomi-device-manager.conf").read_text(encoding="utf-8")
        self.assertNotIn("Group=www-data", service_unit)
        self.assertIn("--unix-socket /run/xiaomi-device-manager/http.sock --socket-group www-data", service_unit)
        self.assertIn("proxy_pass http://unix:/run/xiaomi-device-manager/http.sock;", nginx_conf)

    @unittest.skipUnless(os.name == "posix", "POSIX directory permissions")
    def test_existing_session_key_does_not_skip_state_directory_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            state.mkdir()
            key = state / "session.key"
            key.write_bytes(b"local-test-key" * 3)
            state.chmod(0o755)
            backend = dm.DeviceMonitorBackend(state_dir=state, pool_mount=Path(tmp) / "pool")
            # Bind is unrelated to startup permissions; no listener is needed.
            with patch.object(dm.ThreadingHTTPServer, "__init__", return_value=None):
                dm.DeviceManagerHTTPServer(("127.0.0.1", 0), backend=backend, ui_dir=Path(tmp), dev=False)
            self.assertEqual(stat.S_IMODE(state.stat().st_mode), 0o700)
            self.assertEqual(key.read_bytes(), b"local-test-key" * 3)

    def test_health_only_server_and_corrupt_session_key_fail_closed(self) -> None:
        ui_dir = REPO_ROOT / "adapters" / "devicemanager" / "ui"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            backend = dm.DeviceMonitorBackend(state_dir=root / "state", pool_mount=root / "pool0", cmd_runner=lambda cmd, timeout=5.0: (1, "", "offline"))
            backend.sample_live_snapshot()

            h_srv = dm.DeviceManagerHTTPServer(("127.0.0.1", 0), backend=backend, ui_dir=ui_dir, dev=False, health_only=True)
            h_port = h_srv.server_address[1]
            start_test_server(h_srv)
            try:
                self.assertEqual(h_srv.secret_key, b"")
                with urlopen(f"http://127.0.0.1:{h_port}/plugin/u10001/devicemanager/healthz", timeout=5) as r:
                    self.assertEqual(r.status, 200)
                with self.assertRaises(HTTPError) as ctx_forged:
                    urlopen(Request(f"http://127.0.0.1:{h_port}/plugin/u10001/devicemanager/index.html", headers={"X-Xiaomi-Client-Verify": "SUCCESS", "X-Xiaomi-Client-DN": "CN=nas.10001.client"}), timeout=5)
                self.assertEqual(ctx_forged.exception.code, 403)
                ctx_forged.exception.close()
            finally:
                h_srv.shutdown()
                h_srv.server_close()

            corrupt_k = root / "bad.key"
            corrupt_k.write_bytes(b"short")
            with self.assertRaises(OSError):
                dm.DeviceManagerHTTPServer._load_or_create_secret(corrupt_k)

    def test_main_http_routes_mtls_csrf_stale_seq_origin_and_mime_fallback(self) -> None:
        ui_dir = REPO_ROOT / "adapters" / "devicemanager" / "ui"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            backend = dm.DeviceMonitorBackend(state_dir=root / "state", pool_mount=root / "pool0", cmd_runner=lambda cmd, timeout=5.0: (1, "", "offline"))
            backend.sample_live_snapshot()

            if hasattr(socket, "AF_UNIX"):
                sock_path = root / "run" / "xiaomi-device-manager" / "http.sock"
                server: dm.DeviceManagerHTTPServer = dm.DeviceManagerUnixHTTPServer(sock_path, backend=backend, ui_dir=ui_dir, dev=False, socket_group=os.getegid())
                host_base, open_url = "http://localhost", build_opener(UnixHTTPHandler(sock_path)).open
            else:
                server = dm.DeviceManagerHTTPServer(("127.0.0.1", 0), backend=backend, ui_dir=ui_dir, dev=False, trusted_proxy=True)
                host_base, open_url = f"http://127.0.0.1:{server.server_address[1]}", urlopen

            start_test_server(server)
            try:
                base = f"{host_base}/plugin/u10001/devicemanager"
                with open_url(f"{base}/healthz", timeout=5) as r:
                    self.assertNotIn("cpu", json.loads(r.read().decode("utf-8")))

                for bad_url, bad_hdrs, expected in (
                    (f"{base}/api/live", {}, 401),
                    (f"{base}/api/ups/watch?mode=ADAPTER", {}, 401),
                    (f"{base}/index.html", {"X-Real-IP": "127.0.0.1"}, 401),
                    (f"{base}/index.html", {"X-Xiaomi-Client-Verify": "SUCCESS", "X-Xiaomi-Client-DN": "CN=nas.10002.phone"}, 403),
                    (f"{base}/index.html", {"X-Xiaomi-Client-Verify": "SUCCESS", "X-Xiaomi-Client-DN": "CN=nas.10001.client,OU=guest"}, 403),
                    (f"{host_base}/plugin/u10002/devicemanager/index.html", {"X-Xiaomi-Client-Verify": "SUCCESS", "X-Xiaomi-Client-DN": "CN=nas.10001.client"}, 403),
                ):
                    with self.assertRaises(HTTPError) as ctx:
                        open_url(Request(bad_url, headers=bad_hdrs), timeout=5)
                    self.assertEqual(ctx.exception.code, expected)
                    ctx.exception.close()

                mtls = {"X-Real-IP": "192.168.31.88", "X-Xiaomi-Client-Verify": "SUCCESS", "X-Xiaomi-Client-DN": "CN=nas.10001.client"}
                with open_url(Request(f"{base}/index.html", headers=mtls), timeout=5) as r:
                    html = r.read().decode("utf-8")
                    self.assertIn("xiaomi_devicemanager_session=", r.headers.get("Set-Cookie", ""))
                csrf_tok = re.search(r'<meta name="csrf-token" content="([^"]+)"', html).group(1)  # type: ignore[union-attr]
                sess_tok = re.search(r'<meta name="session-token" content="([^"]+)"', html).group(1)  # type: ignore[union-attr]

                with open_url(Request(f"{base}/api/ups/watch", headers={"X-DeviceManager-Session": sess_tok}), timeout=5) as r:
                    observed = json.load(r)
                    self.assertTrue(observed["ok"])
                    self.assertIsInstance(observed["sampledAtMs"], int)
                    first_sample = observed["ups"]
                    later_sample = backend.ups.snapshot()
                    first_age = first_sample.pop("sampleAgeMs")
                    later_age = later_sample.pop("sampleAgeMs")
                    self.assertEqual(first_sample, later_sample)
                    self.assertGreaterEqual(later_age, first_age)

                with open_url(Request(f"{base}/api/live", headers={"X-DeviceManager-Session": sess_tok}), timeout=5) as r:
                    self.assertTrue(json.loads(r.read().decode("utf-8"))["ok"])

                with self.assertRaises(HTTPError) as ctx_post:
                    open_url(Request(f"{base}/api/ups/policy", data=b"{}", headers={"X-DeviceManager-Session": sess_tok, "X-CSRF-Token": "bad"}, method="POST"), timeout=5)
                self.assertEqual(ctx_post.exception.code, 403)
                ctx_post.exception.close()

                with open_url(Request(f"{base}/api/ups/policy", data=json.dumps({"enabled": True, "clientId": "c1", "clientSeq": 2}).encode("utf-8"), headers={"Content-Type": "application/json", "X-DeviceManager-Session": sess_tok, "X-CSRF-Token": csrf_tok}, method="POST"), timeout=5) as r:
                    self.assertTrue(json.loads(r.read().decode("utf-8"))["applied"])

                with self.assertRaises(HTTPError) as ctx_409:
                    open_url(Request(f"{base}/api/ups/policy", data=json.dumps({"enabled": False, "clientId": "c1", "clientSeq": 1}).encode("utf-8"), headers={"Content-Type": "application/json", "X-DeviceManager-Session": sess_tok, "X-CSRF-Token": csrf_tok}, method="POST"), timeout=5)
                self.assertEqual(ctx_409.exception.code, 409)
                ctx_409.exception.close()

                # app_proxy permits file:// Origin with valid CSRF
                with open_url(Request(f"{base}/api/ups/policy", data=json.dumps({"enabled": False}).encode("utf-8"), headers={**mtls, "Origin": "file://", "Sec-Fetch-Site": "cross-site", "Content-Type": "application/json", "X-DeviceManager-Session": sess_tok, "X-CSRF-Token": csrf_tok}, method="POST"), timeout=5) as r_app:
                    self.assertTrue(json.loads(r_app.read().decode("utf-8"))["ok"])

                # Static MIME fallback keeps JS/CSS explicit under nosniff
                with patch.object(dm.mimetypes, "guess_type", return_value=(None, None)):
                    with open_url(Request(f"{base}/styles.css"), timeout=5) as r_css:
                        self.assertEqual(r_css.headers.get("Content-Type"), "text/css; charset=utf-8")
                        self.assertEqual(r_css.headers.get("X-Content-Type-Options"), "nosniff")
            finally:
                server.shutdown()
                server.server_close()

    def test_lan_proxy_trailing_slash_redirect_and_strict_origin_rejection(self) -> None:
        ui_dir = REPO_ROOT / "adapters" / "devicemanager" / "ui"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            backend = dm.DeviceMonitorBackend(state_dir=root / "state", pool_mount=root / "pool0", cmd_runner=lambda cmd, timeout=5.0: (1, "", "offline"))
            backend.sample_live_snapshot()
            lan_srv = dm.DeviceManagerHTTPServer(("127.0.0.1", 0), backend=backend, ui_dir=ui_dir, dev=False, user_id="u10001", trusted_proxy=True, cgi_proxy_token="dm-lan-tok")
            lport = lan_srv.server_address[1]
            start_test_server(lan_srv)
            try:
                lan_hdrs = {"X-Xiaomi-Authenticated-User": "u10001", "X-Xiaomi-LAN-Proxy-Token": "dm-lan-tok"}
                conn = http.client.HTTPConnection("127.0.0.1", lport, timeout=5)
                try:
                    conn.request("GET", "/plugin/10001/devicemanager?tab=ups", headers=lan_hdrs)
                    r302 = conn.getresponse()
                    r302.read()
                    self.assertEqual((r302.status, r302.getheader("Location")), (302, "/plugin/10001/devicemanager/?tab=ups"))

                    conn.request("GET", "/plugin/10001/devicemanager/index.html", headers=lan_hdrs)
                    lhtml = conn.getresponse().read().decode("utf-8")
                    l_csrf = re.search(r'<meta name="csrf-token" content="([^"]+)"', lhtml).group(1)  # type: ignore[union-attr]
                    l_sess = re.search(r'<meta name="session-token" content="([^"]+)"', lhtml).group(1)  # type: ignore[union-attr]

                    conn.request("POST", "/plugin/10001/devicemanager/api/ups/policy", body=b"{}", headers={**lan_hdrs, "Origin": "file://", "X-DeviceManager-Session": l_sess, "X-CSRF-Token": l_csrf})
                    r_origin = conn.getresponse()
                    r_origin.read()
                    self.assertEqual(r_origin.status, 403)
                finally:
                    conn.close()
            finally:
                lan_srv.shutdown()
                lan_srv.server_close()

    def test_proxy_token_binding_and_cgi_token_enforcement(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            backend = dm.DeviceMonitorBackend(state_dir=root / "state", pool_mount=root / "pool0", cmd_runner=lambda cmd, timeout=5.0: (1, "", ""))
            ui_dir = root / "ui"
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text("__CSRF_TOKEN__ __SESSION_TOKEN__", encoding="utf-8")

            # Dual-channel Unix semantics: cgi_proxy_token + proxy_token=None
            srv = dm.DeviceManagerHTTPServer(("127.0.0.1", 0), backend=backend, ui_dir=ui_dir, dev=False, user_id="u10001", admin_users={"u10001"}, trusted_proxy=True, proxy_token=None, cgi_proxy_token="dm-cgi-tok")
            try:
                base_h = dm.DeviceManagerRequestHandler.__new__(dm.DeviceManagerRequestHandler)
                base_h.server, base_h.path, base_h.headers = srv, "/plugin/10001/devicemanager/api/live", Message()
                app_tok, _ = base_h._issue_session()
                for hdrs, expected_proxy, expected_sess in (
                    ({"X-Xiaomi-Authenticated-User": "u10001", "X-DeviceManager-Session": app_tok}, False, False),
                    ({"X-Xiaomi-Authenticated-User": "u10001", "X-Xiaomi-Proxy-Token": "wrong", "X-DeviceManager-Session": app_tok}, False, False),
                    ({"X-Xiaomi-Authenticated-User": "u10001", "X-Xiaomi-Proxy-Token": "dm-cgi-tok", "X-DeviceManager-Session": app_tok}, True, True),
                    ({"X-Xiaomi-Client-Verify": "SUCCESS", "X-Xiaomi-Client-DN": "CN=nas.10001.client", "X-DeviceManager-Session": app_tok}, True, True),
                ):
                    h = dm.DeviceManagerRequestHandler.__new__(dm.DeviceManagerRequestHandler)
                    h.server, h.path = srv, "/plugin/10001/devicemanager/api/live"
                    msg = Message()
                    for k, v in hdrs.items():
                        msg[k] = v
                    h.headers = msg
                    self.assertEqual(h._is_trusted_proxy(), expected_proxy, msg=hdrs)
                    self.assertEqual(h._verify_session() is not None, expected_sess, msg=hdrs)
            finally:
                srv.server_close()

            # Optional NATIVE_ACCESS_FILE missing still boots cleanly without requiring account header
            captured: list[dm.DeviceManagerHTTPServer] = []
            class _CapturingDM(dm.DeviceManagerHTTPServer):
                def serve_forever(self, poll_interval: float = 0.5) -> None:
                    captured.append(self)
                    raise KeyboardInterrupt
            with patch.dict("os.environ", {"NATIVE_ACCESS_FILE": str(root / "missing-na.json")}, clear=False), patch.object(dm, "DeviceManagerHTTPServer", _CapturingDM):
                rc = dm.main(["--host", "127.0.0.1", "--port", "0", "--unix-socket", "", "--user-id", "u10001", "--ui-dir", str(ui_dir), "--state-dir", str(root / "s2"), "--pool-mount", str(root / "pool0")])
            self.assertEqual(rc, 0)
            self.assertFalse(captured[0].require_account_header)
            captured[0].server_close()

    def test_unix_socket_preserves_shared_dirs_rejects_regular_files_and_grants_proxy_group_access(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            os.chmod(work, 0o755)
            shared_run = work / "run"
            shared_run.mkdir(parents=True, exist_ok=True)
            os.chmod(shared_run, 0o755)

            real_chmod = os.chmod
            chmod_targets: list[Path] = []
            def _record_chmod(target: Any, mode: int, *args: Any, **kwargs: Any) -> None:
                chmod_targets.append(Path(target))
                real_chmod(target, mode, *args, **kwargs)

            with patch.object(dm.os, "chmod", side_effect=_record_chmod):
                dm.prepare_unix_socket_path(shared_run / "new-dm-dir" / "http.sock")
            self.assertNotIn(shared_run, chmod_targets)
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(shared_run.stat().st_mode), 0o755)

            regular_file = shared_run / "important.conf"
            regular_file.write_text("do-not-delete\n", encoding="utf-8")
            with self.assertRaises(FileExistsError):
                dm.prepare_unix_socket_path(regular_file)
            self.assertEqual(regular_file.read_text(encoding="utf-8"), "do-not-delete\n")

            if hasattr(socket, "AF_UNIX"):
                import grp
                ui_dir = REPO_ROOT / "adapters" / "devicemanager" / "ui"
                state_dir = work / "state"
                backend = dm.DeviceMonitorBackend(
                    state_dir=state_dir,
                    pool_mount=work / "pool0",
                    cmd_runner=lambda cmd, timeout=5.0: (
                        (0, "UPS\n", "") if cmd == ["uci", "-q", "get", "system.ups.state"] else (1, "", "offline")
                    ),
                    shutdown_executor=lambda: self.fail("must not poweroff"),
                )
                backend.ups.set_policy(True)
                backend.ups.tick()
                backend.record_history_point()
                self.assertTrue(backend.flush_history(force=True))
                target_group = "www-data" if os.geteuid() == 0 else grp.getgrgid(os.getegid()).gr_name
                expected_gid = dm.resolve_socket_gid(target_group)
                proxy_sock = shared_run / "dm-proxy" / "http.sock"
                srv = dm.DeviceManagerUnixHTTPServer(proxy_sock, backend=backend, ui_dir=ui_dir, dev=False, socket_group=target_group)
                start_test_server(srv)
                try:
                    self.assertEqual(stat.S_IMODE(proxy_sock.stat().st_mode), 0o660)
                    self.assertEqual(proxy_sock.stat().st_gid, expected_gid)
                    self.assertEqual(stat.S_IMODE(state_dir.stat().st_mode), 0o700)
                    for name in ("config.json", "ups-timer.json", "history.json", "session.key"):
                        self.assertEqual(stat.S_IMODE((state_dir / name).stat().st_mode), 0o600)

                    probe_code = (
                        "import http.client, socket, sys\n"
                        "s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); s.settimeout(5); s.connect(sys.argv[1])\n"
                        "c = http.client.HTTPConnection('localhost', timeout=5); c.sock = s\n"
                        "c.request('GET', '/plugin/u10001/devicemanager/index.html', headers={'X-Xiaomi-Client-Verify':'SUCCESS','X-Xiaomi-Client-DN':'CN=nas.10001.client'})\n"
                        "print(c.getresponse().status)\n"
                    )
                    kw: dict[str, Any] = {"user": "www-data", "group": "www-data", "extra_groups": []} if os.geteuid() == 0 else {}
                    proc = subprocess.run([sys.executable, "-c", probe_code, str(proxy_sock)], capture_output=True, text=True, check=True, **kw)
                    self.assertEqual(proc.stdout.strip(), "200")
                    if os.geteuid() == 0:
                        import pwd
                        for name in ("config.json", "ups-timer.json", "history.json", "session.key"):
                            tamper_p = subprocess.run(
                                [sys.executable, "-c", "import pathlib, sys; pathlib.Path(sys.argv[1]).unlink()", str(state_dir / name)],
                                capture_output=True, text=True, check=False, user="www-data", group="www-data", extra_groups=[],
                            )
                            self.assertNotEqual(tamper_p.returncode, 0)
                            self.assertIn("PermissionError", tamper_p.stderr)
                        nb = pwd.getpwnam("nobody")
                        fail_p = subprocess.run([sys.executable, "-c", probe_code, str(proxy_sock)], capture_output=True, text=True, check=False, user=nb.pw_uid, group=nb.pw_gid, extra_groups=[])
                        self.assertNotEqual(fail_p.returncode, 0)
                finally:
                    srv.shutdown()
                    srv.server_close()

    def test_send_bytes_rejects_crlf_headers(self) -> None:
        handler = dm.DeviceManagerRequestHandler.__new__(dm.DeviceManagerRequestHandler)
        handler.send_response = lambda *_a: None  # type: ignore[method-assign]
        handler.send_header = lambda *_a: None  # type: ignore[method-assign]
        handler.end_headers = lambda: None  # type: ignore[method-assign]
        handler.wfile = open(os.devnull, "wb")  # type: ignore[assignment]
        try:
            with self.assertRaises(ValueError):
                handler._send_bytes(200, b"ok", "text/plain\r\nX-Injected: 1")
            with self.assertRaises(ValueError):
                handler._send_bytes(200, b"ok", "text/plain", {"X-Test": "ok\nEvil: 1"})
        finally:
            handler.wfile.close()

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

    def test_smart_and_alert_http_endpoints_auth_csrf_and_validation(self) -> None:
        ui_dir = REPO_ROOT / "adapters" / "devicemanager" / "ui"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lsblk_json = json.dumps({
                "blockdevices": [
                    {"name": "sda", "type": "disk", "model": "WDC", "tran": "sata"},
                    {"name": "sdb", "type": "disk", "model": "ST4000", "tran": "sata"},
                ]
            })

            def _runner(cmd: list[str], timeout: float = 10.0) -> tuple[int, str, str]:
                if cmd[0] == "lsblk":
                    return (0, lsblk_json, "")
                if "-n" in cmd and ("standby,0,2" in cmd or "standby,0" in cmd):
                    if cmd[-1] == "/dev/sdb":
                        return (2, json.dumps({"power_mode": {"name": "STANDBY"}}), "")
                    return (0, json.dumps({"power_mode": {"name": "ACTIVE or IDLE"}}), "")
                if "-t" in cmd or "-X" in cmd:
                    return (0, "ok\n", "")
                return (1, "", "offline")

            backend = dm.DeviceMonitorBackend(
                state_dir=root / "state",
                pool_mount=root / "pool0",
                cmd_runner=_runner,
            )
            backend.sample_live_snapshot()
            server = dm.DeviceManagerHTTPServer(
                ("127.0.0.1", 0),
                backend=backend,
                ui_dir=ui_dir,
                dev=False,
                trusted_proxy=True,
            )
            port = server.server_address[1]
            start_test_server(server)
            try:
                base = f"http://127.0.0.1:{port}/plugin/u10001/devicemanager"
                mtls = {
                    "X-Real-IP": "192.168.31.88",
                    "X-Xiaomi-Client-Verify": "SUCCESS",
                    "X-Xiaomi-Client-DN": "CN=nas.10001.client",
                }

                # Unauthenticated POST must return 401
                for ep in ("/api/smart/test", "/api/smart/schedule", "/api/alerts/rules"):
                    with self.assertRaises(HTTPError) as ctx_401:
                        urlopen(Request(f"{base}{ep}", data=b"{}", method="POST"), timeout=5)
                    self.assertEqual(ctx_401.exception.code, 401)
                    ctx_401.exception.close()

                with urlopen(Request(f"{base}/index.html", headers=mtls), timeout=5) as r:
                    html = r.read().decode("utf-8")
                csrf_tok = re.search(r'<meta name="csrf-token" content="([^"]+)"', html).group(1)  # type: ignore[union-attr]
                sess_tok = re.search(r'<meta name="session-token" content="([^"]+)"', html).group(1)  # type: ignore[union-attr]
                auth_hdrs = {
                    "Content-Type": "application/json",
                    "X-DeviceManager-Session": sess_tok,
                    "X-CSRF-Token": csrf_tok,
                }

                # Bad CSRF returns 403
                with self.assertRaises(HTTPError) as ctx_csrf:
                    urlopen(Request(
                        f"{base}/api/smart/test",
                        data=json.dumps({"device": "sda", "action": "short"}).encode("utf-8"),
                        headers={"Content-Type": "application/json", "X-DeviceManager-Session": sess_tok, "X-CSRF-Token": "wrong"},
                        method="POST",
                    ), timeout=5)
                self.assertEqual(ctx_csrf.exception.code, 403)
                ctx_csrf.exception.close()

                # Invalid device names rejected with 400
                for bad_dev in ("../sda", "sda1", "sdc"):
                    with self.assertRaises(HTTPError) as ctx_bad:
                        urlopen(Request(
                            f"{base}/api/smart/test",
                            data=json.dumps({"device": bad_dev, "action": "short"}).encode("utf-8"),
                            headers=auth_hdrs,
                            method="POST",
                        ), timeout=5)
                    self.assertEqual(ctx_bad.exception.code, 400)
                    ctx_bad.exception.close()

                # Standby drive without confirmWake returns 409 STANDBY_CONFIRM_REQUIRED
                with self.assertRaises(HTTPError) as ctx_standby:
                    urlopen(Request(
                        f"{base}/api/smart/test",
                        data=json.dumps({"device": "sdb", "action": "short"}).encode("utf-8"),
                        headers=auth_hdrs,
                        method="POST",
                    ), timeout=5)
                self.assertEqual(ctx_standby.exception.code, 409)
                standby_body = json.loads(ctx_standby.exception.read().decode("utf-8"))
                self.assertEqual(standby_body.get("errorCode"), "STANDBY_CONFIRM_REQUIRED")
                ctx_standby.exception.close()

                # Confirm wake succeeds; concurrent test returns 409 SMART_TEST_CONFLICT; abort succeeds
                with urlopen(Request(
                    f"{base}/api/smart/test",
                    data=json.dumps({"device": "sdb", "action": "short", "confirmWake": True}).encode("utf-8"),
                    headers=auth_hdrs,
                    method="POST",
                ), timeout=5) as r_ok:
                    res = json.loads(r_ok.read().decode("utf-8"))
                    self.assertTrue(res["ok"])
                    self.assertEqual(res["result"]["test"]["device"], "/dev/sdb")

                with self.assertRaises(HTTPError) as ctx_conflict:
                    urlopen(Request(
                        f"{base}/api/smart/test",
                        data=json.dumps({"device": "sdb", "action": "long", "confirmWake": True}).encode("utf-8"),
                        headers=auth_hdrs,
                        method="POST",
                    ), timeout=5)
                self.assertEqual(ctx_conflict.exception.code, 409)
                self.assertEqual(json.loads(ctx_conflict.exception.read().decode("utf-8")).get("errorCode"), "SMART_TEST_CONFLICT")
                ctx_conflict.exception.close()

                with urlopen(Request(
                    f"{base}/api/smart/test",
                    data=json.dumps({"device": "sdb", "action": "abort"}).encode("utf-8"),
                    headers=auth_hdrs,
                    method="POST",
                ), timeout=5) as r_abort:
                    self.assertTrue(json.loads(r_abort.read().decode("utf-8"))["ok"])

                # Schedule update persists and appears in /api/details and /api/live
                with urlopen(Request(
                    f"{base}/api/smart/schedule",
                    data=json.dumps({
                        "skipStandby": True,
                        "devices": [],
                        "quick": {"enabled": True, "frequency": "weekly", "dayOfWeek": 6, "dayOfMonth": 1, "hour": 3, "minute": 15},
                        "extended": {"enabled": False, "frequency": "monthly", "dayOfWeek": 6, "dayOfMonth": 1, "hour": 4, "minute": 0},
                    }).encode("utf-8"),
                    headers=auth_hdrs,
                    method="POST",
                ), timeout=5) as r_sched:
                    sched_res = json.loads(r_sched.read().decode("utf-8"))
                    self.assertTrue(sched_res["ok"])
                    self.assertTrue(sched_res["schedule"]["quick"]["enabled"])

                # Alert rules validation rejects bad webhook URL and accepts valid payload
                valid_rules_body = {
                    "cooldownSec": 300,
                    "webhook": {"enabled": False, "url": ""},
                    "rules": {
                        "driveTemp": {"enabled": True, "warn": 52, "critical": 60},
                        "sensorTemp": {"enabled": True, "warn": 80, "critical": 90},
                        "badSectors": {"enabled": True, "warn": 1, "critical": 10},
                        "smartHealth": {"enabled": True},
                        "storageUsage": {"enabled": True, "warn": 85, "critical": 95},
                    },
                }
                with self.assertRaises(HTTPError) as ctx_rules_bad:
                    urlopen(Request(
                        f"{base}/api/alerts/rules",
                        data=json.dumps({**valid_rules_body, "webhook": {"enabled": True, "url": "ftp://bad.local/hook"}}).encode("utf-8"),
                        headers=auth_hdrs,
                        method="POST",
                    ), timeout=5)
                self.assertEqual(ctx_rules_bad.exception.code, 400)
                ctx_rules_bad.exception.close()

                with urlopen(Request(
                    f"{base}/api/alerts/rules",
                    data=json.dumps(valid_rules_body).encode("utf-8"),
                    headers=auth_hdrs,
                    method="POST",
                ), timeout=5) as r_rules:
                    rules_res = json.loads(r_rules.read().decode("utf-8"))
                    self.assertTrue(rules_res["ok"])
                    self.assertEqual(rules_res["alerts"]["rules"]["rules"]["driveTemp"]["warn"], 52)

                # Verify /api/live and /api/details expose the new summaries and payloads
                with urlopen(Request(f"{base}/api/live", headers={"X-DeviceManager-Session": sess_tok}), timeout=5) as r_live:
                    live_payload = json.loads(r_live.read().decode("utf-8"))
                    self.assertIn("alertSummary", live_payload)
                    self.assertIn("smartTestSummary", live_payload)
                    self.assertEqual(live_payload["smartTestSummary"]["activeCount"], 0)

                with urlopen(Request(f"{base}/api/details", headers={"X-DeviceManager-Session": sess_tok}), timeout=5) as r_det:
                    det_payload = json.loads(r_det.read().decode("utf-8"))
                    self.assertIn("smartTests", det_payload)
                    self.assertIn("alerts", det_payload)
                    self.assertEqual(det_payload["alerts"]["rules"]["rules"]["driveTemp"]["warn"], 52)
            finally:
                server.shutdown()
                server.server_close()
                backend.close()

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

    def test_vendors_hub_security_and_preserves_oserror_file_boundaries(self) -> None:
        spec_path = REPO_ROOT / "adapters" / "devicemanager" / "spec.json"
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        self.assertIn("hub/security.py", spec.get("vendorModules", []))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real_dir = root / "real_dir"
            real_dir.mkdir()
            symlink_dir = root / "symlink_dir"
            symlink_dir.symlink_to(real_dir, target_is_directory=True)
            with self.assertRaises(OSError):
                dm._ensure_private_dir(symlink_dir)

            blocking_file = root / "not_a_dir"
            blocking_file.write_text("x", encoding="utf-8")
            with self.assertRaises(OSError):
                dm._ensure_private_dir(blocking_file)

            regular = root / "state.json"
            regular.write_bytes(b"0123456789")
            self.assertEqual(dm._read_regular_file_bytes(regular, max_bytes=16), b"0123456789")
            with self.assertRaises(OSError):
                dm._read_regular_file_bytes(regular, max_bytes=4)

            symlink_file = root / "state_link.json"
            symlink_file.symlink_to(regular)
            with self.assertRaises(OSError):
                dm._read_regular_file_bytes(symlink_file, max_bytes=16)

            if os.name != "nt":
                hardlink_file = root / "state_hardlink.json"
                os.link(regular, hardlink_file)
                with self.assertRaises(OSError):
                    dm._read_regular_file_bytes(hardlink_file, max_bytes=16)

    def test_details_incremental_history_cursor_validation_and_cache_hits(self) -> None:
        ui_dir = REPO_ROOT / "adapters" / "devicemanager" / "ui"
        mono = [1000.0]
        wall = [1_700_000_000.0]

        def fake_cmd(cmd: list[str], timeout: float = 5.0) -> tuple[int, str, str]:
            if cmd[:1] == ["lsblk"]:
                return 0, json.dumps({"blockdevices": [{"name": "sda", "type": "disk", "size": 1000, "model": "TestHDD", "serial": "S1", "rota": True}]}), ""
            if "smartctl" in cmd[0]:
                return 0, json.dumps({"smart_status": {"passed": True}, "temperature": {"current": 36}, "power_on_time": {"hours": 100}, "rotation_rate": 7200}), ""
            if "docker" in cmd[0] and len(cmd) > 1 and cmd[1] == "ps":
                return 0, json.dumps({"ID": "c1", "Names": "app1", "Image": "alpine", "State": "running", "Status": "Up 1h", "Ports": "", "RunningFor": "1h"}) + "\n", ""
            if "docker" in cmd[0] and len(cmd) > 1 and cmd[1] == "stats":
                return 0, json.dumps({"Name": "app1", "CPUPerc": "0.5%", "MemPerc": "1.0%", "MemUsage": "10MiB / 1GiB", "NetIO": "1kB / 1kB", "BlockIO": "0B / 0B", "PIDs": "2"}) + "\n", ""
            if "docker" in cmd[0] and len(cmd) > 1 and cmd[1] == "version":
                return 0, "27.0.0\n", ""
            return 1, "", "unsupported"

        def make_snap(at_ms: int, cpu: float, mem: float = 40.0) -> dict[str, Any]:
            return {
                "sampledAtMs": at_ms,
                "cpu": {"percent": cpu},
                "memory": {"percent": mem},
                "storage": {"percent": 50.0, "usedBytes": 1024 * 1024},
                "sensors": {"summary": {"maxCelsius": 45.0}, "fans": [{"rpm": 1200}]},
                "network": {"rxBps": 100, "txBps": 200},
                "diskIo": {"readBps": 300, "writeBps": 400},
            }

        def apply_client_merge(prev_points: list[dict[str, Any]], hist: dict[str, Any]) -> list[dict[str, Any]]:
            limit = int(hist["maxPoints"])
            incoming = list(hist["points"])
            if hist.get("incremental") is True:
                if limit <= 0:
                    return []
                combined = prev_points + incoming
                return combined[-limit:] if len(combined) > limit else combined
            return incoming[-limit:] if limit > 0 else []

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            backend = dm.DeviceMonitorBackend(
                state_dir=root / "state",
                pool_mount=root / "pool0",
                cmd_runner=fake_cmd,
                clock=lambda: mono[0],
                wall_clock=lambda: wall[0],
                max_history_points=4,
            )
            p1 = backend.record_history_point(make_snap(60_000, 1.0))
            p2 = backend.record_history_point(make_snap(120_000, 2.0))

            # Warm drive and docker caches, then verify cache hits perform zero copy_snapshot calls
            first_details = backend.get_details()
            self.assertTrue(first_details["drives"]["available"])
            self.assertTrue(first_details["docker"]["available"])
            initial_cursor = first_details["history"]["cursor"]
            self.assertRegex(initial_cursor, r"^[0-9a-f]{12}:[0-9]+$")
            with patch.object(dm, "copy_snapshot", side_effect=AssertionError("copy_snapshot must not run on cache hit")):
                cached_drives = backend.collect_drives()
                cached_docker = backend.collect_docker()
                cached_details = backend.get_details(history_cursor=initial_cursor)
            self.assertIs(cached_drives, first_details["drives"])
            self.assertIs(cached_docker, first_details["docker"])
            self.assertIs(cached_details["drives"], first_details["drives"])
            self.assertIs(cached_details["docker"], first_details["docker"])
            self.assertIs(cached_details["history"]["incremental"], True)
            self.assertEqual(cached_details["history"]["points"], [])

            server = dm.DeviceManagerHTTPServer(("127.0.0.1", 0), backend=backend, ui_dir=ui_dir, dev=False, trusted_proxy=True)
            port = server.server_address[1]
            start_test_server(server)
            try:
                base = f"http://127.0.0.1:{port}/plugin/u10001/devicemanager"
                mtls = {"X-Real-IP": "192.168.31.88", "X-Xiaomi-Client-Verify": "SUCCESS", "X-Xiaomi-Client-DN": "CN=nas.10001.client"}
                with urlopen(Request(f"{base}/index.html", headers=mtls), timeout=5) as r:
                    html = r.read().decode("utf-8")
                sess_tok = re.search(r'<meta name="session-token" content="([^"]+)"', html).group(1)  # type: ignore[union-attr]
                auth_hdrs = {"X-DeviceManager-Session": sess_tok}

                # 1. Omitted historyCursor -> full history with cursor and without incremental flag
                with urlopen(Request(f"{base}/api/details", headers=auth_hdrs), timeout=5) as r:
                    body_full = json.loads(r.read().decode("utf-8"))
                self.assertNotIn("incremental", body_full["history"])
                client_points = apply_client_merge([], body_full["history"])
                client_cursor = body_full["history"]["cursor"]
                self.assertEqual(client_points, backend.get_history()["points"])
                self.assertEqual([pt["at"] for pt in client_points], [p1["at"], p2["at"]])

                # 2. Same cursor with no new points -> empty delta with incremental: true
                with urlopen(Request(f"{base}/api/details?historyCursor={client_cursor}", headers=auth_hdrs), timeout=5) as r:
                    body_empty = json.loads(r.read().decode("utf-8"))
                self.assertIs(body_empty["history"]["incremental"], True)
                self.assertEqual(body_empty["history"]["points"], [])
                client_points = apply_client_merge(client_points, body_empty["history"])
                client_cursor = body_empty["history"]["cursor"]
                self.assertEqual(client_points, backend.get_history()["points"])

                # 3. Same-millisecond metric overwrite (cpu 2.0 -> 3.0 at 120_000) -> full fallback, exact metric parity
                backend.record_history_point(make_snap(120_000, 3.0))
                with urlopen(Request(f"{base}/api/details?historyCursor={client_cursor}", headers=auth_hdrs), timeout=5) as r:
                    body_same_ms = json.loads(r.read().decode("utf-8"))
                self.assertIs(body_same_ms["history"]["incremental"], False)
                client_points = apply_client_merge(client_points, body_same_ms["history"])
                client_cursor = body_same_ms["history"]["cursor"]
                self.assertEqual(client_points, backend.get_history()["points"])
                self.assertEqual(client_points[-1]["cpuPercent"], 3.0)

                # 4. Tail replacement within 54s window (120_000 -> 140_000) -> full fallback, no ghost 120_000
                backend.record_history_point(make_snap(140_000, 4.0))
                with urlopen(Request(f"{base}/api/details?historyCursor={client_cursor}", headers=auth_hdrs), timeout=5) as r:
                    body_replaced = json.loads(r.read().decode("utf-8"))
                self.assertIs(body_replaced["history"]["incremental"], False)
                client_points = apply_client_merge(client_points, body_replaced["history"])
                client_cursor = body_replaced["history"]["cursor"]
                self.assertEqual(client_points, backend.get_history()["points"])
                self.assertEqual([pt["at"] for pt in client_points], [60_000, 140_000])

                # 5. Normal append (missed 2 polls) + maxPoints eviction -> incremental append matches full snapshot
                backend.record_history_point(make_snap(200_000, 5.0))
                backend.record_history_point(make_snap(260_000, 6.0))
                with urlopen(Request(f"{base}/api/details?historyCursor={client_cursor}", headers=auth_hdrs), timeout=5) as r:
                    body_delta = json.loads(r.read().decode("utf-8"))
                self.assertIs(body_delta["history"]["incremental"], True)
                self.assertEqual([pt["at"] for pt in body_delta["history"]["points"]], [200_000, 260_000])
                client_points = apply_client_merge(client_points, body_delta["history"])
                client_cursor = body_delta["history"]["cursor"]
                self.assertEqual(client_points, backend.get_history()["points"])

                # Trigger maxPoints=4 eviction with 1 new point -> still incremental and exact parity
                backend.record_history_point(make_snap(320_000, 7.0))
                with urlopen(Request(f"{base}/api/details?historyCursor={client_cursor}", headers=auth_hdrs), timeout=5) as r:
                    body_evict = json.loads(r.read().decode("utf-8"))
                self.assertIs(body_evict["history"]["incremental"], True)
                self.assertEqual([pt["at"] for pt in body_evict["history"]["points"]], [320_000])
                client_points = apply_client_merge(client_points, body_evict["history"])
                client_cursor = body_evict["history"]["cursor"]
                self.assertEqual(client_points, backend.get_history()["points"])
                self.assertEqual([pt["at"] for pt in client_points], [140_000, 200_000, 260_000, 320_000])

                # 6. Clock rollback (320_000 -> 100_000 replaces tail) -> one full fallback, then incremental steady-state
                backend.record_history_point(make_snap(100_000, 8.0))
                with urlopen(Request(f"{base}/api/details?historyCursor={client_cursor}", headers=auth_hdrs), timeout=5) as r:
                    body_rollback = json.loads(r.read().decode("utf-8"))
                self.assertIs(body_rollback["history"]["incremental"], False)
                client_points = apply_client_merge(client_points, body_rollback["history"])
                client_cursor = body_rollback["history"]["cursor"]
                self.assertEqual(client_points, backend.get_history()["points"])
                self.assertEqual([pt["at"] for pt in client_points], [140_000, 200_000, 260_000, 100_000])

                # Subsequent poll after clock rollback must be incremental (empty), NOT repeated full fetches
                with urlopen(Request(f"{base}/api/details?historyCursor={client_cursor}", headers=auth_hdrs), timeout=5) as r:
                    body_post_rollback_idle = json.loads(r.read().decode("utf-8"))
                self.assertIs(body_post_rollback_idle["history"]["incremental"], True)
                self.assertEqual(body_post_rollback_idle["history"]["points"], [])
                client_points = apply_client_merge(client_points, body_post_rollback_idle["history"])
                client_cursor = body_post_rollback_idle["history"]["cursor"]
                self.assertEqual(client_points, backend.get_history()["points"])

                # Next sample after clock rollback (+60s -> 160_000) is incremental and preserves exact server order
                backend.record_history_point(make_snap(160_000, 9.0))
                with urlopen(Request(f"{base}/api/details?historyCursor={client_cursor}", headers=auth_hdrs), timeout=5) as r:
                    body_post_rollback_next = json.loads(r.read().decode("utf-8"))
                self.assertIs(body_post_rollback_next["history"]["incremental"], True)
                self.assertEqual([pt["at"] for pt in body_post_rollback_next["history"]["points"]], [160_000])
                client_points = apply_client_merge(client_points, body_post_rollback_next["history"])
                client_cursor = body_post_rollback_next["history"]["cursor"]
                self.assertEqual(client_points, backend.get_history()["points"])
                self.assertEqual([pt["at"] for pt in client_points], [200_000, 260_000, 100_000, 160_000])

                # 7. History cleared + new sample later than old timestamps -> full fallback, no stale prefix
                with backend._history_lock:
                    backend._history.clear()
                backend.record_history_point(make_snap(500_000, 10.0))
                with urlopen(Request(f"{base}/api/details?historyCursor={client_cursor}", headers=auth_hdrs), timeout=5) as r:
                    body_cleared = json.loads(r.read().decode("utf-8"))
                self.assertIs(body_cleared["history"]["incremental"], False)
                client_points = apply_client_merge(client_points, body_cleared["history"])
                client_cursor = body_cleared["history"]["cursor"]
                self.assertEqual(client_points, backend.get_history()["points"])
                self.assertEqual([pt["at"] for pt in client_points], [500_000])

                # 8. Service restart + first sample within 54s replacing tail -> new epoch forces full fallback
                self.assertTrue(backend.flush_history(force=True))
                restarted = dm.DeviceMonitorBackend(
                    state_dir=root / "state",
                    pool_mount=root / "pool0",
                    cmd_runner=fake_cmd,
                    clock=lambda: mono[0],
                    wall_clock=lambda: wall[0],
                    max_history_points=4,
                )
                restarted.record_history_point(make_snap(520_000, 11.0))
                restarted_hist = restarted.get_history(cursor=client_cursor)
                self.assertIs(restarted_hist["incremental"], False)
                merged_restarted = apply_client_merge(client_points, restarted_hist)
                self.assertEqual(merged_restarted, restarted.get_history()["points"])
                self.assertEqual([pt["at"] for pt in merged_restarted], [520_000])

                # 9. Malformed historyCursor -> HTTP 400 with ok: false
                for bad_query in (
                    "historyCursor=",
                    "historyCursor=123456",
                    "historyCursor=000000000000:-1",
                    "historyCursor=000000000000:abc",
                    "historyCursor=000000000000:12.5",
                    "historyCursor=ZZZZZZZZZZZZ:1",
                    "historyCursor=000000000000:1&historyCursor=000000000000:2",
                ):
                    with self.assertRaises(HTTPError) as ctx:
                        urlopen(Request(f"{base}/api/details?{bad_query}", headers=auth_hdrs), timeout=5)
                    self.assertEqual(ctx.exception.code, 400, msg=bad_query)
                    err_body = json.loads(ctx.exception.read().decode("utf-8"))
                    self.assertIs(err_body.get("ok"), False, msg=bad_query)
                    self.assertTrue(err_body.get("error"), msg=bad_query)
                    ctx.exception.close()
            finally:
                server.shutdown()
                server.server_close()

    def test_ups_uci_show_system_parsing_and_get_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clock = FakeClock(boottime=100.0)
            calls: list[list[str]] = []
            mode = ["show_ok"]

            def fake_runner(cmd: list[str], timeout: float = 2.0) -> tuple[int, str, str]:
                calls.append(list(cmd))
                if cmd == ["uci", "-q", "show", "system"]:
                    if mode[0] == "show_ok":
                        return (
                            0,
                            (
                                "system.ups=ups\n"
                                "system.ups.state='adapter'\n"
                                'system.ups.health="HEALTH"\n'
                                "system.device=device\n"
                                "system.device.power=WAKE\n"
                            ),
                            "",
                        )
                    if mode[0] == "show_nonzero":
                        return (1, "", "uci: Entry not found")
                    if mode[0] == "show_no_system_lines":
                        return (0, "HEALTH\n", "")
                    if mode[0] == "show_empty_ups":
                        return (0, "system.device=device\nsystem.device.power='sleep'\n", "")
                if cmd[:3] == ["uci", "-q", "get"]:
                    vals = {
                        "system.ups.state": "UPS",
                        "system.ups.health": "GOOD",
                        "system.device.power": "sleep",
                    }
                    v = vals.get(cmd[3])
                    return (0, f"{v}\n", "") if v is not None else (1, "", "")
                return (1, "", "")

            ups = dm.UpsMonitor(
                state_dir=Path(tmp) / "state",
                cmd_runner=fake_runner,
                clock=clock,
                wall_clock=clock.wall,
                boot_id_reader=lambda: "boot-uci",
            )

            # 1. Single uci -q show system command parses all 3 keys without get fallback
            self.assertEqual(ups.read_uci_ups(), ("ADAPTER", "HEALTH", "wake"))
            self.assertEqual(calls, [["uci", "-q", "show", "system"]])

            # 2. Valid system.* output without UPS keys returns None without get fallback
            calls.clear()
            mode[0] = "show_empty_ups"
            self.assertEqual(ups.read_uci_ups(), (None, None, "sleep"))
            self.assertEqual(calls, [["uci", "-q", "show", "system"]])

            # 3. Non-zero exit falls back to three uci -q get calls
            calls.clear()
            mode[0] = "show_nonzero"
            self.assertEqual(ups.read_uci_ups(), ("UPS", "GOOD", "sleep"))
            self.assertEqual(
                calls,
                [
                    ["uci", "-q", "show", "system"],
                    ["uci", "-q", "get", "system.ups.state"],
                    ["uci", "-q", "get", "system.ups.health"],
                    ["uci", "-q", "get", "system.device.power"],
                ],
            )

            # 4. Zero exit with no system.* key-value lines falls back to three uci -q get calls
            calls.clear()
            mode[0] = "show_no_system_lines"
            self.assertEqual(ups.read_uci_ups(), ("UPS", "GOOD", "sleep"))
            self.assertEqual(len(calls), 4)

    def test_ups_stat_cache_hits_invalidation_ttl_ups_bypass_and_forced_confirm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            etc_sys = root / "etc_system"
            delta_sys = root / "tmp_uci_system"
            etc_sys.write_text("config ups 'ups'\n", encoding="utf-8")

            clock = FakeClock(boottime=200.0)
            calls: list[list[str]] = []
            current = {"state": "ADAPTER", "health": "HEALTH", "power": "wake"}

            def fake_runner(cmd: list[str], timeout: float = 2.0) -> tuple[int, str, str]:
                calls.append(list(cmd))
                if cmd == ["uci", "-q", "show", "system"]:
                    return (
                        0,
                        (
                            f"system.ups.state='{current['state']}'\n"
                            f"system.ups.health='{current['health']}'\n"
                            f"system.device.power='{current['power']}'\n"
                        ),
                        "",
                    )
                return (1, "", "")

            # Default runner enables stat cache; custom runner without override disables it.
            default_ups = dm.UpsMonitor(state_dir=root / "s_default", boot_id_reader=lambda: "b0")
            self.assertEqual(default_ups._uci_stat_paths, dm.UPS_UCI_STAT_PATHS)
            custom_no_stat = dm.UpsMonitor(
                state_dir=root / "s_nostat",
                cmd_runner=fake_runner,
                clock=clock,
                wall_clock=clock.wall,
                boot_id_reader=lambda: "b0",
            )
            self.assertIsNone(custom_no_stat._uci_stat_paths)

            ups = dm.UpsMonitor(
                state_dir=root / "state",
                cmd_runner=fake_runner,
                clock=clock,
                wall_clock=clock.wall,
                boot_id_reader=lambda: "boot-stat",
                shutdown_executor=lambda: None,
                uci_stat_paths=(etc_sys, delta_sys),
            )

            # First read populates cache (even while delta_sys does not exist).
            self.assertEqual(ups.tick()["state"], "ADAPTER")
            self.assertEqual(len(calls), 1)

            # Within 15s and unchanged stat -> cache hit (0 spawns).
            clock.advance(5.0)
            self.assertEqual(ups.tick()["state"], "ADAPTER")
            self.assertEqual(len(calls), 1)

            # Modifying /etc/config/system invalidates cache immediately.
            etc_sys.write_text("config ups 'ups'\n\toption state 'ADAPTER'\n", encoding="utf-8")
            clock.advance(1.0)
            self.assertEqual(ups.tick()["state"], "ADAPTER")
            self.assertEqual(len(calls), 2)

            # Creating /tmp/.uci/system invalidates cache immediately.
            delta_sys.write_text("system.ups.state='ADAPTER'\n", encoding="utf-8")
            clock.advance(1.0)
            self.assertEqual(ups.tick()["state"], "ADAPTER")
            self.assertEqual(len(calls), 3)

            # Removing /tmp/.uci/system invalidates cache immediately.
            delta_sys.unlink()
            clock.advance(1.0)
            self.assertEqual(ups.tick()["state"], "ADAPTER")
            self.assertEqual(len(calls), 4)

            # 15s safety TTL forces a fresh uci read even with unchanged stat.
            clock.advance(14.9)
            ups.tick()
            self.assertEqual(len(calls), 4)
            clock.advance(0.1)
            ups.tick()
            self.assertEqual(len(calls), 5)

            # force=True bypasses cache immediately.
            self.assertEqual(ups.read_uci_ups(force=True), ("ADAPTER", "HEALTH", "wake"))
            self.assertEqual(len(calls), 6)

            # OSError from os.stat() or all stat paths missing falls back cleanly without raising.
            with patch.object(dm.os, "stat", side_effect=PermissionError("denied")):
                self.assertEqual(ups.read_uci_ups(), ("ADAPTER", "HEALTH", "wake"))
            self.assertEqual(len(calls), 7)

            etc_sys.unlink()
            self.assertEqual(ups.read_uci_ups(), ("ADAPTER", "HEALTH", "wake"))
            self.assertEqual(len(calls), 8)
            etc_sys.write_text("config ups 'ups'\n", encoding="utf-8")

            # Last state == UPS bypasses stat cache on every read, and pre-shutdown confirm uses force=True.
            current["state"] = "UPS"
            ups.set_policy(True)
            ups.tick()
            count_after_first_ups = len(calls)
            clock.advance(1.0)
            ups.tick()
            self.assertEqual(len(calls), count_after_first_ups + 1)

            force_flags: list[bool] = []
            orig_read = ups.read_uci_ups

            def spy_read(*, force: bool = False):
                force_flags.append(force)
                return orig_read(force=force)

            with patch.object(ups, "read_uci_ups", side_effect=spy_read):
                for _ in range(20):
                    clock.advance(15.0)
                    ups.tick()
            self.assertIn(True, force_flags)
            self.assertTrue(force_flags[-1])

    def test_ups_adaptive_poll_intervals_and_wakeup_loop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clock = FakeClock(boottime=300.0)
            state_box = ["DISABLE"]

            def fake_runner(cmd: list[str], timeout: float = 2.0) -> tuple[int, str, str]:
                if cmd == ["uci", "-q", "show", "system"]:
                    if state_box[0] is None:
                        return (0, "system.device=device\n", "")
                    return (0, f"system.ups.state='{state_box[0]}'\nsystem.ups.health='HEALTH'\n", "")
                return (1, "", "")

            ups = dm.UpsMonitor(
                state_dir=root / "state",
                cmd_runner=fake_runner,
                clock=clock,
                wall_clock=clock.wall,
                boot_id_reader=lambda: "boot-poll",
            )

            # None / DISABLE -> 10.0s
            self.assertEqual(ups.poll_interval_sec(), 10.0)
            ups.tick()
            self.assertEqual(ups.poll_interval_sec(), 10.0)
            state_box[0] = None
            ups.tick()
            self.assertEqual(ups.poll_interval_sec(), 10.0)

            # ADAPTER -> 5.0s
            state_box[0] = "ADAPTER"
            ups.tick()
            self.assertEqual(ups.poll_interval_sec(), 5.0)

            # Active watch() client drops poll_interval_sec to 1.0s and signals wakeup_event
            ups.wakeup_event.clear()
            entered_wait = threading.Event()
            release_wait = threading.Event()
            orig_wait_for = ups._sample_ready.wait_for

            def intercept_wait(predicate, timeout=None):
                entered_wait.set()
                return orig_wait_for(lambda: release_wait.is_set() or predicate(), timeout=timeout)

            watch_thread = threading.Thread(target=ups.watch, args=("ADAPTER", 5.0), daemon=True)
            with patch.object(ups._sample_ready, "wait_for", side_effect=intercept_wait):
                watch_thread.start()
                self.assertTrue(entered_wait.wait(2.0))
                self.assertTrue(ups.wakeup_event.is_set())
                self.assertEqual(ups.poll_interval_sec(), 1.0)
                with ups._sample_ready:
                    release_wait.set()
                    ups._sample_ready.notify_all()
                watch_thread.join(2.0)
            self.assertFalse(watch_thread.is_alive())
            self.assertEqual(ups.poll_interval_sec(), 5.0)

            # set_policy(True) signals wakeup_event and switches to 1.0s polling; set_policy(False) restores backoff
            ups.wakeup_event.clear()
            ups.set_policy(True)
            self.assertTrue(ups.wakeup_event.is_set())
            self.assertEqual(ups.poll_interval_sec(), 1.0)
            ups.wakeup_event.clear()
            ups.set_policy(False)
            self.assertFalse(ups.wakeup_event.is_set())
            self.assertEqual(ups.poll_interval_sec(), 5.0)

            # UPS state -> 1.0s
            state_box[0] = "UPS"
            ups.tick()
            self.assertEqual(ups.poll_interval_sec(), 1.0)

            # Active shutdown countdown keeps poll_interval_sec at 1.0s even if state momentarily unreadable
            ups.set_policy(True)
            ups.tick()
            with ups._lock:
                ups._shutdown_request = "accepted"
                ups._last_state = None
            self.assertTrue(ups.has_active_shutdown_countdown())
            self.assertEqual(ups.poll_interval_sec(), 1.0)

            # ups_loop wakes promptly on wakeup_event while in 10.0s idle backoff and stops promptly on stop_event
            tick_count = [0]
            ticked = threading.Event()
            backend = dm.DeviceMonitorBackend(
                state_dir=root / "backend_state",
                pool_mount=root / "pool0",
                cmd_runner=fake_runner,
                clock=clock,
                wall_clock=clock.wall,
                boot_id_reader=lambda: "boot-loop",
            )
            state_box[0] = "DISABLE"
            orig_tick = backend.ups.tick

            def counted_tick():
                res = orig_tick()
                tick_count[0] += 1
                if tick_count[0] >= 2:
                    ticked.set()
                return res

            stop_event = threading.Event()
            with patch.object(backend.ups, "tick", side_effect=counted_tick):
                threads = dm.start_background_workers(backend, stop_event, live_interval_sec=5.0)
                try:
                    deadline = time.monotonic() + 2.0
                    while tick_count[0] < 1 and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertGreaterEqual(tick_count[0], 1)
                    self.assertEqual(backend.ups.poll_interval_sec(), 10.0)
                    started = time.monotonic()
                    backend.ups.set_policy(True)
                    self.assertTrue(ticked.wait(1.5))
                    self.assertLess(time.monotonic() - started, 1.5)
                finally:
                    stop_event.set()
                    for t in threads:
                        t.join(timeout=2.0)
                    for t in threads:
                        self.assertFalse(t.is_alive())

    def test_ups_idle_60s_spawn_benchmark_reduces_spawns_by_over_95_percent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            etc_sys = root / "etc_system"
            delta_sys = root / "tmp_uci_system"
            etc_sys.write_text("config ups 'ups'\n\toption state 'ADAPTER'\n", encoding="utf-8")

            # Baseline: 1.0s unconditional loop with 3 sequential uci -q get calls per tick = 180 spawns / 60s.
            baseline_spawns_60s = 60 * 3

            def measure_idle_60s(state_name: str) -> int:
                clock = FakeClock(boottime=1000.0)
                spawns = [0]

                def counting_runner(cmd: list[str], timeout: float = 2.0) -> tuple[int, str, str]:
                    spawns[0] += 1
                    if cmd == ["uci", "-q", "show", "system"]:
                        return (
                            0,
                            (
                                f"system.ups.state='{state_name}'\n"
                                "system.ups.health='HEALTH'\n"
                                "system.device.power='wake'\n"
                            ),
                            "",
                        )
                    return (1, "", "")

                ups = dm.UpsMonitor(
                    state_dir=root / f"bench_{state_name}",
                    cmd_runner=counting_runner,
                    clock=clock,
                    wall_clock=clock.wall,
                    boot_id_reader=lambda: "boot-bench",
                    uci_stat_paths=(etc_sys, delta_sys),
                )
                elapsed = 0.0
                while elapsed < 60.0:
                    ups.tick()
                    step = ups.poll_interval_sec()
                    clock.advance(step)
                    elapsed += step
                return spawns[0]

            adapter_spawns_60s = measure_idle_60s("ADAPTER")
            disable_spawns_60s = measure_idle_60s("DISABLE")

            # 4 spawns/60s on ADAPTER (97.78% reduction) and 6 spawns/60s on DISABLE (96.67% reduction)
            self.assertLessEqual(adapter_spawns_60s, 4)
            self.assertLessEqual(disable_spawns_60s, 6)
            self.assertGreaterEqual(1.0 - (adapter_spawns_60s / baseline_spawns_60s), 0.95)
            self.assertGreaterEqual(1.0 - (disable_spawns_60s / baseline_spawns_60s), 0.95)

    def test_ups_adapter_to_ups_detection_latency_matrix(self) -> None:
        def run_case(
            initial_state: str | None,
            sig_changed: bool,
            has_watch: bool,
            policy_enabled: bool,
            expected_sec: float,
            expected_spawns: int,
        ) -> None:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                etc_sys = root / "etc_system"
                delta_sys = root / "tmp_uci_system"
                etc_sys.write_text(
                    f"config ups 'ups'\n\toption state '{initial_state or ''}'\n",
                    encoding="utf-8",
                )

                clock = FakeClock(boottime=500.0)
                state_box: list[str | None] = [initial_state]
                spawns = [0]

                def fake_runner(cmd: list[str], timeout: float = 2.0) -> tuple[int, str, str]:
                    spawns[0] += 1
                    if cmd == ["uci", "-q", "show", "system"]:
                        lines = ["system.device=device", "system.device.power='wake'"]
                        if state_box[0] is not None:
                            lines.append(f"system.ups.state='{state_box[0]}'")
                            lines.append("system.ups.health='HEALTH'")
                        return (0, "\n".join(lines) + "\n", "")
                    return (1, "", "")

                ups = dm.UpsMonitor(
                    state_dir=root / "state",
                    cmd_runner=fake_runner,
                    clock=clock,
                    wall_clock=clock.wall,
                    boot_id_reader=lambda: "boot-latency",
                    uci_stat_paths=(etc_sys, delta_sys),
                )
                if policy_enabled:
                    ups.set_policy(True)

                # t=0: initial sample reads initial_state
                self.assertEqual(ups.tick()["state"], initial_state)
                self.assertEqual(spawns[0], 1)

                watch_thread: threading.Thread | None = None
                watch_result: list[dict[str, Any]] = []
                if has_watch:
                    entered_wait = threading.Event()
                    orig_wait_for = ups._sample_ready.wait_for

                    def intercept_wait(predicate, timeout=None):
                        entered_wait.set()
                        return orig_wait_for(predicate, timeout=timeout)

                    def run_watch() -> None:
                        watch_result.append(ups.watch(initial_state or "UNKNOWN", 5.0))

                    watch_thread = threading.Thread(target=run_watch, daemon=True)
                    with patch.object(ups._sample_ready, "wait_for", side_effect=intercept_wait):
                        watch_thread.start()
                        self.assertTrue(entered_wait.wait(2.0))

                # Immediately after t=0 sample, switch underlying UCI output to UPS
                state_box[0] = "UPS"
                if sig_changed:
                    etc_sys.write_text(
                        "config ups 'ups'\n\toption state 'UPS'\n\toption updated '1'\n",
                        encoding="utf-8",
                    )

                elapsed = 0.0
                first_ups_elapsed: float | None = None
                while elapsed < 25.0:
                    step = ups.poll_interval_sec()
                    clock.advance(step)
                    elapsed += step
                    snap = ups.tick()
                    if snap["state"] == "UPS":
                        first_ups_elapsed = elapsed
                        break

                self.assertEqual(first_ups_elapsed, expected_sec)
                self.assertEqual(spawns[0], expected_spawns)

                if watch_thread is not None:
                    watch_thread.join(2.0)
                    self.assertFalse(watch_thread.is_alive())
                    self.assertEqual(len(watch_result), 1)
                    self.assertEqual(watch_result[0]["ups"]["state"], "UPS")

        scenarios: list[tuple[str | None, bool, bool, bool, float, int]] = [
            # (initial_state, sig_changed, has_watch, policy_enabled, expected_first_ups_sec, expected_spawns)
            ("ADAPTER", True, False, False, 1.0, 2),
            ("ADAPTER", False, False, False, dm.UPS_UCI_CACHE_TTL_SEC, 2),
            ("ADAPTER", True, True, False, 1.0, 2),
            ("ADAPTER", False, True, False, 1.0, 2),
            ("DISABLE", False, False, False, dm.UPS_POLL_DISCONNECTED_IDLE_SEC, 2),
            (None, False, False, False, dm.UPS_POLL_DISCONNECTED_IDLE_SEC, 2),
            ("ADAPTER", False, False, True, 1.0, 2),
            ("DISABLE", False, False, True, 1.0, 2),
            (None, False, False, True, 1.0, 2),
        ]
        for initial_state, sig_changed, has_watch, policy_enabled, expected_sec, expected_spawns in scenarios:
            with self.subTest(
                initial_state=initial_state,
                sig_changed=sig_changed,
                has_watch=has_watch,
                policy_enabled=policy_enabled,
            ):
                run_case(initial_state, sig_changed, has_watch, policy_enabled, expected_sec, expected_spawns)

    def test_ups_policy_toggle_switches_between_1s_real_sampling_and_idle_backoff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            etc_sys = root / "etc_system"
            delta_sys = root / "tmp_uci_system"
            etc_sys.write_text("config ups 'ups'\n\toption state 'ADAPTER'\n", encoding="utf-8")

            clock = FakeClock(boottime=700.0)
            state_box: list[str] = ["ADAPTER"]
            calls: list[list[str]] = []

            def fake_runner(cmd: list[str], timeout: float = 2.0) -> tuple[int, str, str]:
                calls.append(list(cmd))
                if cmd == ["uci", "-q", "show", "system"]:
                    return (
                        0,
                        (
                            f"system.ups.state='{state_box[0]}'\n"
                            "system.ups.health='HEALTH'\n"
                            "system.device.power='wake'\n"
                        ),
                        "",
                    )
                return (1, "", "")

            ups = dm.UpsMonitor(
                state_dir=root / "state",
                cmd_runner=fake_runner,
                clock=clock,
                wall_clock=clock.wall,
                boot_id_reader=lambda: "boot-policy-toggle",
                uci_stat_paths=(etc_sys, delta_sys),
            )

            # 1. Policy OFF + idle ADAPTER + unchanged stat -> cheap 1s check hits cache (no extra spawns).
            self.assertEqual(ups.tick()["state"], "ADAPTER")
            self.assertEqual(len(calls), 1)
            for _ in range(5):
                step = ups.poll_interval_sec()
                self.assertEqual(step, 1.0)
                clock.advance(step)
                self.assertEqual(ups.tick()["state"], "ADAPTER")
            self.assertEqual(len(calls), 1)

            # 2. Enable policy -> every 1s tick performs a real batched uci show read even on ADAPTER with no watch.
            ups.set_policy(True)
            for expected_total in range(2, 6):
                step = ups.poll_interval_sec()
                self.assertEqual(step, 1.0)
                clock.advance(step)
                self.assertEqual(ups.tick()["state"], "ADAPTER")
                self.assertEqual(len(calls), expected_total)
                self.assertEqual(calls[-1], ["uci", "-q", "show", "system"])

            # Even on DISABLE with policy ON, poll_interval_sec stays 1.0s and reads real UCI every second.
            state_box[0] = "DISABLE"
            clock.advance(ups.poll_interval_sec())
            self.assertEqual(ups.tick()["state"], "DISABLE")
            self.assertEqual(len(calls), 6)
            self.assertEqual(ups.poll_interval_sec(), 1.0)
            clock.advance(1.0)
            self.assertEqual(ups.tick()["state"], "DISABLE")
            self.assertEqual(len(calls), 7)

            # 3. Disable policy -> returns to idle backoff (10s on DISABLE; cache hits + 15s TTL on ADAPTER).
            ups.set_policy(False)
            self.assertEqual(ups.poll_interval_sec(), 10.0)

            state_box[0] = "ADAPTER"
            clock.advance(ups.poll_interval_sec())
            self.assertEqual(ups.tick()["state"], "ADAPTER")
            spawns_after_adapter = len(calls)
            for _ in range(5):
                step = ups.poll_interval_sec()
                self.assertEqual(step, 1.0)
                clock.advance(step)
                self.assertEqual(ups.tick()["state"], "ADAPTER")
            self.assertEqual(len(calls), spawns_after_adapter)

            # Safety TTL refresh still occurs at 15.0s after the last real ADAPTER read.
            clock.advance(10.0)
            self.assertEqual(ups.tick()["state"], "ADAPTER")
            self.assertEqual(len(calls), spawns_after_adapter + 1)

    def test_history_flush_runs_outside_history_lock_without_blocking_readers_or_dropping_dirty_updates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clock = FakeClock(boottime=1000.0, walltime=1_700_000_000.0)
            backend = dm.DeviceMonitorBackend(
                state_dir=root / "state",
                pool_mount=root / "pool0",
                clock=clock,
                wall_clock=clock.wall,
                history_flush_interval_sec=0,
            )

            def make_snap(at_ms: int, cpu: float) -> dict[str, Any]:
                return {
                    "sampledAtMs": at_ms,
                    "cpu": {"percent": cpu},
                    "memory": {"percent": 40.0},
                    "storage": {"percent": 50.0, "usedBytes": 1024 * 1024},
                    "sensors": {"summary": {"maxCelsius": 45.0}, "fans": [{"rpm": 1200}]},
                    "network": {"rxBps": 100, "txBps": 200},
                    "diskIo": {"readBps": 300, "writeBps": 400},
                }

            real_atomic_write_bytes = dm._atomic_write_bytes
            write_started = threading.Event()
            allow_write_finish = threading.Event()
            lock_held_during_write: list[bool] = []
            write_calls = 0

            def slow_atomic_write_bytes(path: Path, payload: bytes, mode: int = 0o600) -> None:
                nonlocal write_calls
                write_calls += 1
                acquired = backend._history_lock.acquire(blocking=False)
                lock_held_during_write.append(not acquired)
                if acquired:
                    backend._history_lock.release()
                if write_calls == 1:
                    write_started.set()
                    self.assertTrue(allow_write_finish.wait(timeout=5.0))
                real_atomic_write_bytes(path, payload, mode=mode)

            with patch.object(dm, "_atomic_write_bytes", side_effect=slow_atomic_write_bytes):
                writer = threading.Thread(
                    target=backend.record_history_point,
                    args=(make_snap(60_000, 11.0),),
                    daemon=True,
                )
                writer.start()
                self.assertTrue(write_started.wait(timeout=5.0))

                # Concurrent reader must acquire _history_lock immediately while disk I/O is blocked.
                reader_done = threading.Event()
                reader_result: list[dict[str, Any]] = []

                def _read() -> None:
                    reader_result.append(backend.get_history())
                    reader_done.set()

                reader = threading.Thread(target=_read, daemon=True)
                reader.start()
                self.assertTrue(reader_done.wait(timeout=1.0), "get_history() blocked on slow disk write")
                self.assertEqual([pt["at"] for pt in reader_result[0]["points"]], [60_000])

                # A new point arriving while the first flush is in flight must keep dirty state set.
                backend.history_flush_interval_sec = 900.0
                mid_writer_done = threading.Event()

                def _mid_write() -> None:
                    backend.record_history_point(make_snap(120_000, 22.0))
                    mid_writer_done.set()

                mid_writer = threading.Thread(target=_mid_write, daemon=True)
                mid_writer.start()
                self.assertTrue(mid_writer_done.wait(timeout=1.0), "record_history_point() blocked during unrelated flush")

                allow_write_finish.set()
                writer.join(timeout=5.0)
                mid_writer.join(timeout=5.0)
                self.assertFalse(writer.is_alive())
                self.assertFalse(mid_writer.is_alive())

                # First flush only persisted point 1; dirty state must still be pending for point 2.
                on_disk_after_first = json.loads(backend.history_file.read_text(encoding="utf-8"))
                self.assertEqual([pt["at"] for pt in on_disk_after_first], [60_000])
                self.assertTrue(backend.flush_history(force=True))
                self.assertFalse(backend.flush_history(force=True))
                on_disk_after_second = json.loads(backend.history_file.read_text(encoding="utf-8"))
                self.assertEqual([pt["at"] for pt in on_disk_after_second], [60_000, 120_000])
                self.assertEqual(lock_held_during_write, [False, False])

    def test_history_coalesces_15min_compact_json_and_flushes_immediately_on_clear(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clock = FakeClock(boottime=0.0, walltime=1_700_000_000.0)
            backend = dm.DeviceMonitorBackend(
                state_dir=root / "state",
                pool_mount=root / "pool0",
                clock=clock,
                wall_clock=clock.wall,
            )
            self.assertEqual(backend.history_flush_interval_sec, 900.0)

            real_atomic_write_bytes = dm._atomic_write_bytes
            history_writes: list[int] = []

            def counting_write(path: Path, payload: bytes, mode: int = 0o600) -> None:
                if path == backend.history_file:
                    history_writes.append(len(payload))
                real_atomic_write_bytes(path, payload, mode=mode)

            with patch.object(dm, "_atomic_write_bytes", side_effect=counting_write):
                for idx in range(1, 1441):
                    clock.advance(60.0)
                    backend.record_history_point(
                        {
                            "sampledAtMs": int(clock.wall() * 1000),
                            "cpu": {"percent": round((idx % 100) + 0.5, 1)},
                            "memory": {"percent": 42.3},
                            "storage": {"percent": 61.8, "usedBytes": 1_234_567_890_123},
                            "sensors": {"summary": {"maxCelsius": 47.5}, "fans": [{"rpm": 1450}]},
                            "network": {"rxBps": 123_456, "txBps": 654_321},
                            "diskIo": {"readBps": 987_654, "writeBps": 456_789},
                        }
                    )

            self.assertEqual(len(history_writes), 96)
            raw_history = backend.history_file.read_bytes()
            self.assertLess(len(raw_history), 285 * 1024)
            self.assertNotIn(b"\n  ", raw_history)
            parsed = json.loads(raw_history.decode("utf-8"))
            self.assertEqual(len(parsed), 1440)
            self.assertFalse(backend.flush_history(force=True))

            # Other _atomic_write_json callers keep pretty-printed indent=2 formatting.
            backend.ups.set_policy(True)
            config_text = (root / "state" / "config.json").read_text(encoding="utf-8")
            self.assertIn("\n  ", config_text)

            # max_history_points <= 0 clears history and flushes immediately outside _history_lock.
            clear_backend = dm.DeviceMonitorBackend(
                state_dir=root / "state",
                pool_mount=root / "pool0",
                clock=clock,
                wall_clock=clock.wall,
                max_history_points=0,
            )
            lock_held_on_clear: list[bool] = []

            def check_clear_write(path: Path, payload: bytes, mode: int = 0o600) -> None:
                acquired = clear_backend._history_lock.acquire(blocking=False)
                lock_held_on_clear.append(not acquired)
                if acquired:
                    clear_backend._history_lock.release()
                real_atomic_write_bytes(path, payload, mode=mode)

            with patch.object(dm, "_atomic_write_bytes", side_effect=check_clear_write):
                clear_backend.record_history_point(
                    {
                        "sampledAtMs": int(clock.wall() * 1000),
                        "cpu": {"percent": 10.0},
                        "memory": {"percent": 20.0},
                        "storage": {"percent": 30.0, "usedBytes": 100},
                        "sensors": {"summary": {"maxCelsius": 40.0}, "fans": []},
                        "network": {"rxBps": 0, "txBps": 0},
                        "diskIo": {"readBps": 0, "writeBps": 0},
                    }
                )
            self.assertEqual(lock_held_on_clear, [False])
            self.assertEqual(json.loads(clear_backend.history_file.read_text(encoding="utf-8")), [])

    @unittest.skipUnless(hasattr(signal, "SIGTERM"), "SIGTERM required")
    def test_main_flushes_dirty_history_on_sigterm_shutdown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ui_dir = root / "ui"
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text("__CSRF_TOKEN__ __SESSION_TOKEN__", encoding="utf-8")
            state_dir = root / "state"
            startup_sample_recorded = threading.Event()
            fixed_live_snapshot = {
                "sampledAtMs": 1_700_000_000_000,
                "cpu": {"percent": 12.5},
                "memory": {"percent": 40.0},
                "storage": {"percent": 50.0, "usedBytes": 2048},
                "sensors": {"summary": {"maxCelsius": 39.0}, "fans": [{"rpm": 1100}]},
                "network": {"rxBps": 1, "txBps": 2},
                "diskIo": {"readBps": 3, "writeBps": 4},
            }

            class _IsolatedBackend(dm.DeviceMonitorBackend):
                def __init__(self, *args: Any, **kwargs: Any) -> None:
                    kwargs.setdefault("proc_root", root / "proc")
                    kwargs.setdefault("sys_root", root / "sys")
                    kwargs.setdefault("cmd_runner", lambda cmd, timeout=5.0: (1, "", "offline"))
                    kwargs.setdefault("boot_id_reader", lambda: "test-boot")
                    super().__init__(*args, **kwargs)

                def sample_live_snapshot(self) -> dict[str, Any]:
                    return dict(fixed_live_snapshot)

                def record_history_point(self, snapshot: dict[str, Any] | None = None) -> dict[str, Any]:
                    point = super().record_history_point(snapshot)
                    if point.get("at") == fixed_live_snapshot["sampledAtMs"]:
                        startup_sample_recorded.set()
                    return point

            class _SigtermTriggerServer(dm.DeviceManagerHTTPServer):
                def serve_forever(self, poll_interval: float = 0.05) -> None:
                    assert startup_sample_recorded.wait(timeout=5.0), (
                        "startup sampler did not record initial point before SIGTERM test write"
                    )
                    self.backend.record_history_point(
                        {
                            "sampledAtMs": 1_700_000_060_000,
                            "cpu": {"percent": 33.5},
                            "memory": {"percent": 44.0},
                            "storage": {"percent": 55.0, "usedBytes": 4096},
                            "sensors": {"summary": {"maxCelsius": 41.0}, "fans": [{"rpm": 1200}]},
                            "network": {"rxBps": 10, "txBps": 20},
                            "diskIo": {"readBps": 30, "writeBps": 40},
                        }
                    )
                    # Dirty point is buffered in memory and not yet written before SIGTERM.
                    assert not self.backend.history_file.exists()
                    threading.Timer(0.05, lambda: os.kill(os.getpid(), signal.SIGTERM)).start()
                    super().serve_forever(poll_interval=poll_interval)

            with (
                patch.object(dm, "DeviceMonitorBackend", _IsolatedBackend),
                patch.object(dm.UpsMonitor, "tick", return_value={"mode": "ADAPTER"}),
                patch.object(dm, "DeviceManagerHTTPServer", _SigtermTriggerServer),
            ):
                rc = dm.main(
                    [
                        "--host", "127.0.0.1",
                        "--port", "0",
                        "--unix-socket", "",
                        "--user-id", "u10001",
                        "--ui-dir", str(ui_dir),
                        "--state-dir", str(state_dir),
                        "--pool-mount", str(root / "pool0"),
                    ]
                )
            self.assertEqual(rc, 0)
            history_file = state_dir / "history.json"
            self.assertTrue(history_file.exists(), "history.json was not flushed on SIGTERM shutdown")
            saved = json.loads(history_file.read_text(encoding="utf-8"))
            self.assertTrue(any(pt["cpuPercent"] == 33.5 for pt in saved))

    def test_parallel_smartctl_preserves_lsblk_order_and_bounds_workers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clock = FakeClock(boottime=1000.0, walltime=1700000000.0)
            disk_names = ["sda", "sdb", "sdc", "sdd", "sde", "sdf"]
            delays = {"sda": 0.08, "sdb": 0.06, "sdc": 0.04, "sdd": 0.02, "sde": 0.01, "sdf": 0.0}
            lock = threading.Lock()
            active = 0
            max_active = 0
            smart_cmds: list[list[str]] = []

            def fake_runner(cmd: list[str], timeout: float = 5.0) -> tuple[int, str, str]:
                nonlocal active, max_active
                if cmd[0] == "lsblk":
                    blockdevices = [
                        {"name": name, "type": "disk", "size": 4000000000000, "model": f"Model-{name}", "serial": f"SER-{name}", "rota": True}
                        for name in disk_names
                    ]
                    blockdevices.insert(1, {"name": "sda1", "type": "part", "size": 1000000})
                    return (0, json.dumps({"blockdevices": blockdevices}), "")
                if "smartctl" in cmd[0]:
                    dev = cmd[-1].rsplit("/", 1)[-1]
                    with lock:
                        smart_cmds.append(list(cmd))
                        active += 1
                        if active > max_active:
                            max_active = active
                    try:
                        time.sleep(delays[dev])
                        return (
                            0,
                            json.dumps({
                                "model_name": f"SMART-{dev}",
                                "serial_number": f"SN-{dev}",
                                "temperature": {"current": 30 + disk_names.index(dev)},
                                "smart_status": {"passed": True},
                                "power_on_time": {"hours": 100 + disk_names.index(dev)},
                            }),
                            "",
                        )
                    finally:
                        with lock:
                            active -= 1
                return (1, "", "")

            backend = dm.DeviceMonitorBackend(
                state_dir=root / "state",
                cmd_runner=fake_runner,
                clock=clock,
                wall_clock=clock.wall,
                boot_id_reader=lambda: "boot-parallel",
            )
            result = backend.collect_drives()
            self.assertTrue(result["available"])
            self.assertEqual([item["device"] for item in result["items"]], [f"/dev/{name}" for name in disk_names])
            self.assertEqual(len(smart_cmds), len(disk_names))
            for cmd in smart_cmds:
                self.assertIn("-n", cmd)
                self.assertIn("standby,0", cmd)
            self.assertGreaterEqual(max_active, 2)
            self.assertLessEqual(max_active, 4)

    def test_cold_get_details_parallelizes_drives_and_docker_and_bounds_latency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clock = FakeClock(boottime=1000.0, walltime=1700000000.0)
            barrier = threading.Barrier(2, timeout=3.0)

            def concurrent_runner(cmd: list[str], timeout: float = 5.0) -> tuple[int, str, str]:
                if cmd[0] == "lsblk":
                    barrier.wait()
                    time.sleep(0.04)
                    return (
                        0,
                        json.dumps({"blockdevices": [
                            {"name": f"sd{c}", "type": "disk", "size": 4000000000000, "model": "HDD", "serial": f"S{i}", "rota": True}
                            for i, c in enumerate("abcd")
                        ]}),
                        "",
                    )
                if "smartctl" in cmd[0]:
                    time.sleep(0.08)
                    return (0, json.dumps({"smart_status": {"passed": True}, "temperature": {"current": 35}}), "")
                if cmd[:2] == ["/data/docker/docker", "ps"]:
                    barrier.wait()
                    time.sleep(0.05)
                    return (
                        0,
                        json.dumps({"ID": "c1", "Names": "app1", "Image": "alpine", "State": "running", "Status": "Up 1h"}) + "\n",
                        "",
                    )
                if cmd[:2] == ["/data/docker/docker", "stats"]:
                    time.sleep(0.07)
                    return (
                        0,
                        json.dumps({"Name": "app1", "CPUPerc": "1.0%", "MemPerc": "2.0%", "MemUsage": "10MiB / 1GiB"}) + "\n",
                        "",
                    )
                if cmd[:2] == ["/data/docker/docker", "version"]:
                    time.sleep(0.04)
                    return (0, "24.0.7\n", "")
                return (1, "", "")

            backend = dm.DeviceMonitorBackend(
                state_dir=root / "state",
                cmd_runner=concurrent_runner,
                clock=clock,
                wall_clock=clock.wall,
                boot_id_reader=lambda: "boot-latency",
            )
            # Sequential time would be 0.04 + 4*0.08 + 0.05 + 0.04 + 0.07 = 0.52s;
            # parallel time is max(0.04 + 0.08, max(0.05, 0.04) + 0.07) = ~0.12s.
            t0 = time.monotonic()
            details = backend.get_details()
            elapsed = time.monotonic() - t0
            self.assertTrue(details["drives"]["available"])
            self.assertEqual([item["device"] for item in details["drives"]["items"]], ["/dev/sda", "/dev/sdb", "/dev/sdc", "/dev/sdd"])
            self.assertTrue(details["docker"]["available"])
            self.assertEqual(details["docker"]["version"], "24.0.7")
            self.assertLess(elapsed, 0.35)

            # Warm hit must take the direct synchronous path with zero ThreadPoolExecutor usage
            with patch.object(dm, "ThreadPoolExecutor", side_effect=AssertionError("ThreadPoolExecutor must not run on warm cache hit")):
                warm = backend.get_details()
            self.assertIs(warm["drives"], details["drives"])
            self.assertIs(warm["docker"], details["docker"])

    def test_docker_version_cached_across_stats_expiries_and_cleared_on_ps_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clock = FakeClock(boottime=1000.0, walltime=1700000000.0)
            lock = threading.Lock()
            ps_calls = 0
            version_calls = 0
            docker_ps_ok = True
            current_version = "24.0.7"
            cold_barrier = threading.Barrier(2, timeout=3.0)
            use_barrier = True

            def wait_for_docker_idle(backend: dm.DeviceMonitorBackend) -> None:
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    with backend._docker_lock:
                        if not backend._docker_refreshing:
                            return
                    time.sleep(0.005)
                self.fail("Timed out waiting for docker background refresh")

            def fake_runner(cmd: list[str], timeout: float = 5.0) -> tuple[int, str, str]:
                nonlocal ps_calls, version_calls
                if cmd[:2] == ["/data/docker/docker", "ps"]:
                    with lock:
                        ps_calls += 1
                        should_wait = use_barrier
                        ok = docker_ps_ok
                    if should_wait:
                        cold_barrier.wait()
                    if not ok:
                        return (1, "", "cannot connect to docker daemon")
                    return (
                        0,
                        json.dumps({"ID": "c1", "Names": "app1", "Image": "alpine", "State": "exited", "Status": "Exited"}) + "\n",
                        "",
                    )
                if cmd[:2] == ["/data/docker/docker", "version"]:
                    with lock:
                        version_calls += 1
                        should_wait = use_barrier
                        ver = current_version
                    if should_wait:
                        cold_barrier.wait()
                    return (0, f"{ver}\n", "")
                return (1, "", "")

            backend = dm.DeviceMonitorBackend(
                state_dir=root / "state",
                cmd_runner=fake_runner,
                clock=clock,
                wall_clock=clock.wall,
                boot_id_reader=lambda: "boot-ver",
                docker_stats_ttl_sec=10,
                docker_version_ttl_sec=300,
            )

            # 1. Cold fetch runs docker ps and docker version concurrently
            first = backend.collect_docker()
            self.assertEqual(first["version"], "24.0.7")
            self.assertEqual((ps_calls, version_calls), (1, 1))
            use_barrier = False

            # 2. After 10s stats TTL expires (still within 300s version TTL), docker version is skipped
            clock.advance(12.0)
            stale = backend.collect_docker()
            self.assertIs(stale, first)
            wait_for_docker_idle(backend)
            refreshed = backend.collect_docker()
            self.assertEqual(refreshed["version"], "24.0.7")
            self.assertEqual((ps_calls, version_calls), (2, 1))

            # 3. After 300s version TTL expires, docker version is refreshed
            current_version = "24.0.9"
            clock.advance(310.0)
            backend.collect_docker()
            wait_for_docker_idle(backend)
            after_ver_ttl = backend.collect_docker()
            self.assertEqual(after_ver_ttl["version"], "24.0.9")
            self.assertEqual((ps_calls, version_calls), (3, 2))

            # 4. When docker ps fails, cached version is cleared so a restarted daemon reports its new version
            docker_ps_ok = False
            clock.advance(12.0)
            backend.collect_docker()
            wait_for_docker_idle(backend)
            with backend._docker_lock:
                self.assertIsNone(backend._docker_version_cache)
            failed = backend.collect_docker()
            self.assertFalse(failed["available"])
            wait_for_docker_idle(backend)

            docker_ps_ok = True
            current_version = "25.0.1"
            backend.collect_docker()
            wait_for_docker_idle(backend)
            recovered = backend.collect_docker()
            self.assertTrue(recovered["available"])
            self.assertEqual(recovered["version"], "25.0.1")

    def test_stale_while_revalidate_single_flight_and_failure_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clock = FakeClock(boottime=1000.0, walltime=1700000000.0)
            lock = threading.Lock()
            drive_gen = 1
            docker_gen = 1
            lsblk_calls = 0
            ps_calls = 0
            fail_probes = False
            gate_refresh = False
            drive_started = threading.Event()
            docker_started = threading.Event()
            release_refresh = threading.Event()

            def wait_for_idle(backend: dm.DeviceMonitorBackend) -> None:
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    with backend._drive_lock:
                        d_busy = backend._drive_refreshing
                    with backend._docker_lock:
                        k_busy = backend._docker_refreshing
                    if not d_busy and not k_busy:
                        return
                    time.sleep(0.005)
                self.fail("Timed out waiting for background SWR refreshes")

            def fake_runner(cmd: list[str], timeout: float = 5.0) -> tuple[int, str, str]:
                nonlocal lsblk_calls, ps_calls
                if cmd[0] == "lsblk":
                    with lock:
                        lsblk_calls += 1
                        gated = gate_refresh
                        should_fail = fail_probes
                        gen = drive_gen
                    if gated:
                        drive_started.set()
                        release_refresh.wait(timeout=3.0)
                    if should_fail:
                        return (1, "", "lsblk failed")
                    return (
                        0,
                        json.dumps({"blockdevices": [
                            {"name": "sda", "type": "disk", "size": 4000000000000, "model": f"HDD-v{gen}", "serial": f"S{gen}", "rota": True}
                        ]}),
                        "",
                    )
                if "smartctl" in cmd[0]:
                    with lock:
                        gen = drive_gen
                    return (0, json.dumps({"model_name": f"HDD-v{gen}", "smart_status": {"passed": True}, "temperature": {"current": 30 + gen}}), "")
                if cmd[:2] == ["/data/docker/docker", "ps"]:
                    with lock:
                        ps_calls += 1
                        gated = gate_refresh
                        should_fail = fail_probes
                        gen = docker_gen
                    if gated:
                        docker_started.set()
                        release_refresh.wait(timeout=3.0)
                    if should_fail:
                        return (1, "", "docker failed")
                    return (
                        0,
                        json.dumps({"ID": f"c{gen}", "Names": f"app-v{gen}", "Image": "alpine", "State": "exited", "Status": "Exited"}) + "\n",
                        "",
                    )
                if cmd[:2] == ["/data/docker/docker", "version"]:
                    return (0, "24.0.7\n", "")
                return (1, "", "")

            backend = dm.DeviceMonitorBackend(
                state_dir=root / "state",
                cmd_runner=fake_runner,
                clock=clock,
                wall_clock=clock.wall,
                boot_id_reader=lambda: "boot-swr",
            )

            # 1. Cold start is synchronous and returns v1
            v1 = backend.get_details()
            self.assertEqual(v1["drives"]["items"][0]["model"], "HDD-v1")
            self.assertEqual(v1["docker"]["containers"][0]["name"], "app-v1")
            self.assertEqual((lsblk_calls, ps_calls), (1, 1))

            # 2. Expire both caches and fire 5 concurrent get_details() calls while background probes are gated
            drive_gen = 2
            docker_gen = 2
            gate_refresh = True
            clock.advance(305.0)
            results: list[dict[str, Any]] = []
            threads = [threading.Thread(target=lambda: results.append(backend.get_details()), daemon=True) for _ in range(5)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=2.0)
            self.assertEqual(len(results), 5)
            # All 5 callers received stale v1 immediately without blocking on release_refresh
            for res in results:
                self.assertIs(res["drives"], v1["drives"])
                self.assertIs(res["docker"], v1["docker"])
            self.assertTrue(drive_started.wait(timeout=2.0))
            self.assertTrue(docker_started.wait(timeout=2.0))
            # Single-flight: only 1 background refresh started for each cache
            self.assertEqual((lsblk_calls, ps_calls), (2, 2))

            release_refresh.set()
            wait_for_idle(backend)
            gate_refresh = False

            v2 = backend.get_details()
            self.assertEqual(v2["drives"]["items"][0]["model"], "HDD-v2")
            self.assertEqual(v2["docker"]["containers"][0]["name"], "app-v2")

            # 3. Failed background refresh clears in-flight flags in finally and does not strand recovery
            fail_probes = True
            clock.advance(305.0)
            stale_before_fail = backend.get_details()
            self.assertIs(stale_before_fail["drives"], v2["drives"])
            self.assertIs(stale_before_fail["docker"], v2["docker"])
            wait_for_idle(backend)

            # Next call sees failure state and retries in background once probes recover
            fail_probes = False
            drive_gen = 3
            docker_gen = 3
            failed_view = backend.get_details()
            self.assertFalse(failed_view["drives"]["available"])
            self.assertFalse(failed_view["docker"]["available"])
            wait_for_idle(backend)

            v3 = backend.get_details()
            self.assertTrue(v3["drives"]["available"])
            self.assertEqual(v3["drives"]["items"][0]["model"], "HDD-v3")
            self.assertTrue(v3["docker"]["available"])
            self.assertEqual(v3["docker"]["containers"][0]["name"], "app-v3")

    def test_manual_refresh_waits_for_expired_items_over_http(self) -> None:
        ui_dir = REPO_ROOT / "adapters" / "devicemanager" / "ui"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clock = FakeClock(boottime=1000.0, walltime=1700000000.0)
            lock = threading.Lock()
            drive_gen = 1
            docker_name = "app-1"
            docker_fail = False
            lsblk_calls = 0
            ps_calls = 0
            gate_ps = False
            ps_started = threading.Event()
            release_ps = threading.Event()
            both_barrier: threading.Barrier | None = None

            def wait_for_idle(backend: dm.DeviceMonitorBackend) -> None:
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    with backend._drive_lock:
                        d_busy = backend._drive_refreshing
                    with backend._docker_lock:
                        k_busy = backend._docker_refreshing
                    if not d_busy and not k_busy:
                        return
                    time.sleep(0.005)
                self.fail("Timed out waiting for background SWR refreshes")

            def fake_runner(cmd: list[str], timeout: float = 5.0) -> tuple[int, str, str]:
                nonlocal lsblk_calls, ps_calls
                if cmd[0] == "lsblk":
                    with lock:
                        lsblk_calls += 1
                        gen = drive_gen
                        barrier = both_barrier
                    if barrier is not None:
                        barrier.wait()
                    return (
                        0,
                        json.dumps({"blockdevices": [
                            {"name": "sda", "type": "disk", "size": 4000000000000, "model": f"HDD-v{gen}", "serial": f"S{gen}", "rota": True}
                        ]}),
                        "",
                    )
                if "smartctl" in cmd[0]:
                    with lock:
                        gen = drive_gen
                    return (0, json.dumps({"model_name": f"HDD-v{gen}", "smart_status": {"passed": True}, "temperature": {"current": 34}}), "")
                if cmd[:2] == ["/data/docker/docker", "ps"]:
                    with lock:
                        ps_calls += 1
                        gated = gate_ps
                        should_fail = docker_fail
                        cname = docker_name
                        barrier = both_barrier
                    if barrier is not None:
                        barrier.wait()
                    if gated:
                        ps_started.set()
                        release_ps.wait(timeout=3.0)
                    if should_fail:
                        return (1, "", "cannot connect to docker daemon")
                    return (
                        0,
                        json.dumps({"ID": f"id-{cname}", "Names": cname, "Image": "alpine", "State": "exited", "Status": "Exited"}) + "\n",
                        "",
                    )
                if cmd[:2] == ["/data/docker/docker", "version"]:
                    return (0, "24.0.7\n", "")
                return (1, "", "")

            backend = dm.DeviceMonitorBackend(
                state_dir=root / "state",
                pool_mount=root / "pool0",
                cmd_runner=fake_runner,
                clock=clock,
                wall_clock=clock.wall,
                boot_id_reader=lambda: "boot-manual-refresh",
            )
            backend.record_history_point(
                {
                    "sampledAtMs": 60_000,
                    "cpu": {"percent": 5.0},
                    "memory": {"percent": 20.0},
                    "storage": {"percent": 50.0, "usedBytes": 1024 * 1024},
                    "sensors": {"summary": {"maxCelsius": 40.0}, "fans": [{"rpm": 1000}]},
                    "network": {"rxBps": 100, "txBps": 200},
                    "diskIo": {"readBps": 300, "writeBps": 400},
                }
            )

            server = dm.DeviceManagerHTTPServer(("127.0.0.1", 0), backend=backend, ui_dir=ui_dir, dev=False, trusted_proxy=True)
            port = server.server_address[1]
            start_test_server(server)
            try:
                base = f"http://127.0.0.1:{port}/plugin/u10001/devicemanager"
                mtls = {"X-Real-IP": "192.168.31.88", "X-Xiaomi-Client-Verify": "SUCCESS", "X-Xiaomi-Client-DN": "CN=nas.10001.client"}
                with urlopen(Request(f"{base}/index.html", headers=mtls), timeout=5) as r:
                    html = r.read().decode("utf-8")
                sess_tok = re.search(r'<meta name="session-token" content="([^"]+)"', html).group(1)  # type: ignore[union-attr]
                auth_hdrs = {"X-DeviceManager-Session": sess_tok}

                def fetch_json(query: str = "") -> dict[str, Any]:
                    url = f"{base}/api/details" + (f"?{query}" if query else "")
                    with urlopen(Request(url, headers=auth_hdrs), timeout=5) as resp:
                        return json.loads(resp.read().decode("utf-8"))

                # 1. Cold start populates app-1 and HDD-v1
                initial = fetch_json()
                self.assertEqual(initial["drives"]["items"][0]["model"], "HDD-v1")
                self.assertEqual(initial["docker"]["containers"][0]["name"], "app-1")
                self.assertEqual((lsblk_calls, ps_calls), (1, 1))
                cursor = initial["history"]["cursor"]

                # 2. After 20s (docker TTL=10s expired, drive TTL=300s still fresh), gate docker ps:
                #    - polling returns stale app-1 immediately (SWR)
                #    - manual refresh=1 waits for the in-flight single-flight refresh, does NOT re-probe fresh drives,
                #      and returns app-2 on that same request
                docker_name = "app-2"
                gate_ps = True
                ps_started.clear()
                release_ps.clear()
                clock.advance(20.0)

                poll_body = fetch_json()
                self.assertEqual(poll_body["docker"]["containers"][0]["name"], "app-1")
                self.assertTrue(ps_started.wait(timeout=2.0))

                manual_box: list[dict[str, Any]] = []
                manual_done = threading.Event()

                def _run_manual() -> None:
                    manual_box.append(fetch_json("refresh=1"))
                    manual_done.set()

                t_manual = threading.Thread(target=_run_manual, daemon=True)
                t_manual.start()
                self.assertFalse(manual_done.wait(timeout=0.12))

                release_ps.set()
                self.assertTrue(manual_done.wait(timeout=3.0))
                t_manual.join(timeout=2.0)
                wait_for_idle(backend)
                gate_ps = False

                self.assertEqual(manual_box[0]["docker"]["containers"][0]["name"], "app-2")
                self.assertEqual(manual_box[0]["drives"]["items"][0]["model"], "HDD-v1")
                # Fresh drives were not re-probed; docker ps ran once for the coalesced refresh
                self.assertEqual((lsblk_calls, ps_calls), (1, 2))

                # 3. Gated docker ps failure: manual refresh=1 blocks until release and returns unavailable on that same request,
                #    while concurrent polling still returns stale app-2 immediately
                docker_fail = True
                gate_ps = True
                ps_started.clear()
                release_ps.clear()
                clock.advance(20.0)

                fail_box: list[dict[str, Any]] = []
                fail_done = threading.Event()

                def _run_manual_fail() -> None:
                    fail_box.append(fetch_json("refresh=1"))
                    fail_done.set()

                t_fail = threading.Thread(target=_run_manual_fail, daemon=True)
                t_fail.start()
                self.assertTrue(ps_started.wait(timeout=2.0))
                self.assertFalse(fail_done.wait(timeout=0.08))

                poll_during_fail = fetch_json("refresh=0")
                self.assertEqual(poll_during_fail["docker"]["containers"][0]["name"], "app-2")

                release_ps.set()
                self.assertTrue(fail_done.wait(timeout=3.0))
                t_fail.join(timeout=2.0)
                wait_for_idle(backend)
                gate_ps = False

                self.assertFalse(fail_box[0]["docker"]["available"])
                self.assertEqual(fail_box[0]["docker"]["containers"], [])

                # 4. After 1 hour idle (both drives and docker expired), manual refresh=1 runs both in parallel
                #    and preserves historyCursor incremental semantics
                docker_fail = False
                docker_name = "app-3"
                drive_gen = 2
                both_barrier = threading.Barrier(2, timeout=3.0)
                clock.advance(3600.0)

                both_refreshed = fetch_json(f"refresh=1&historyCursor={cursor}")
                both_barrier = None
                self.assertEqual(both_refreshed["drives"]["items"][0]["model"], "HDD-v2")
                self.assertTrue(both_refreshed["docker"]["available"])
                self.assertEqual(both_refreshed["docker"]["containers"][0]["name"], "app-3")
                self.assertIs(both_refreshed["history"]["incremental"], True)
                self.assertEqual(both_refreshed["history"]["points"], [])

                # 5. Invalid refresh query parameters return HTTP 400
                for bad_query in ("refresh=", "refresh=2", "refresh=true", "refresh=1&refresh=1"):
                    with self.assertRaises(HTTPError) as ctx:
                        urlopen(Request(f"{base}/api/details?{bad_query}", headers=auth_hdrs), timeout=5)
                    self.assertEqual(ctx.exception.code, 400, msg=bad_query)
                    err_body = json.loads(ctx.exception.read().decode("utf-8"))
                    self.assertIs(err_body.get("ok"), False, msg=bad_query)
                    ctx.exception.close()
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()

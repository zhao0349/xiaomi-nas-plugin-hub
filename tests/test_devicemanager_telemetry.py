"""Telemetry, storage mount, sensor, fan, and Docker stats unit tests for Device Manager."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

from tests.helpers.devicemanager_backend_fixtures import FakeClock, dm, mountinfo_entry


class DeviceManagerTelemetryTest(unittest.TestCase):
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
                for index, entry in enumerate(("", mountinfo_entry(pool), "", mountinfo_entry(pool, 37))):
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
            mounted = mountinfo_entry(pool)
            stats = Mock(f_blocks=1000, f_bavail=400, f_frsize=4096)
            with patch.object(dm.os, "statvfs", return_value=stats, create=True) as statvfs, \
                    patch.object(dm.shutil, "disk_usage") as disk_usage:
                for content in (None, b"", b"\xff", b"36 1 0:39 /\n",
                                mounted.split(" - ")[0].encode(), root_entry.encode(),
                                mountinfo_entry(Path(str(pool) + "1")).encode(),
                                mountinfo_entry(pool / "owner/data").encode(),
                                (mounted + mountinfo_entry(pool, 37)).encode()):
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
                    mountinfo.write_bytes(other + mountinfo_entry(target).encode())
                    self.assertEqual(backend.statvfs_reader(target), (1000 * 4096, 400 * 4096))

                mountinfo.write_text(mounted, encoding="utf-8")
                # A symlink before ".." could lead statvfs to a different filesystem.
                self.assertIsNone(backend.statvfs_reader(pool.parent / "alias" / ".." / pool.name))
                statvfs.side_effect = OSError("filesystem unavailable")
                self.assertIsNone(backend.statvfs_reader(pool))

                for changed in (root_entry, mountinfo_entry(pool, 37)):
                    with self.subTest(changed_mount=changed):
                        mountinfo.write_text(mounted, encoding="utf-8")
                        def change_mount(_path):
                            mountinfo.write_text(changed, encoding="utf-8")
                            return stats
                        statvfs.side_effect = change_mount
                        self.assertIsNone(backend.statvfs_reader(pool))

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


if __name__ == "__main__":
    unittest.main()

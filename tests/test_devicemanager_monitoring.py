"""Unit tests for the unified Device Manager monitoring backend, UPS monitor, and bundle lifecycle."""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import hub.installer as installer_mod
from hub.installer import HubError, HubInstaller
from scripts.build_catalog import build_catalog
from tests.test_motrix_adapter import _create_fake_minas_checkout


REPO_ROOT = Path(__file__).resolve().parent.parent
SERVER_PATH = REPO_ROOT / "adapters" / "devicemanager" / "runtime" / "server.py"


def _load_dm_module():
    spec = importlib.util.spec_from_file_location("devicemanager_server", SERVER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["devicemanager_server"] = module
    spec.loader.exec_module(module)
    return module


dm = _load_dm_module()


class FakeClock:
    def __init__(self, boottime: float = 100.0, walltime: float = 1700000000.0) -> None:
        self.boottime = boottime
        self.walltime = walltime

    def advance(self, sec: float) -> None:
        self.boottime += sec
        self.walltime += sec

    def __call__(self) -> float:
        return self.boottime

    def wall(self) -> float:
        return self.walltime


class DeviceManagerMonitoringTest(unittest.TestCase):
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
                self.assertEqual(handler._send_json.call_count, 1)
                self.assertEqual(handler._send_json.call_args.args[0], status)

    def test_counter_deltas_sensors_missing_values_and_history_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc = root / "proc"
            sys_root = root / "sys"
            state_dir = root / "state"
            pool = root / "nas" / "pool0"
            proc.mkdir(parents=True)
            sys_root.mkdir(parents=True)
            pool.mkdir(parents=True)

            clock = FakeClock(boottime=500.0, walltime=1700000000.0)

            # 1. Missing proc/sys files report None / "unavailable" (never fake 0%)
            backend = dm.DeviceMonitorBackend(
                state_dir=state_dir,
                proc_root=proc,
                sys_root=sys_root,
                pool_mount=root / "nonexistent-pool",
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
            self.assertIsNone(missing_snap["memory"]["percent"])
            self.assertEqual(missing_snap["memory"]["source"], "unavailable")
            self.assertIsNone(missing_snap["storage"]["percent"])
            self.assertEqual(missing_snap["storage"]["source"], "unavailable")
            self.assertFalse(missing_snap["sensors"]["available"])
            self.assertEqual(backend.get_history()["points"], [])

            # 2. Populate synthetic proc/sys counters and sensors (including non-CPU max temp)
            (proc / "loadavg").write_text("1.25 0.80 0.45 2/200 1001\n", encoding="utf-8")
            (proc / "uptime").write_text("3661.8 7000.0\n", encoding="utf-8")
            (proc / "meminfo").write_text(
                "MemTotal:       8000000 kB\nMemFree:        2000000 kB\nMemAvailable:   6000000 kB\n",
                encoding="utf-8",
            )
            (proc / "stat").write_text("cpu  1000 0 500 8500 0 0 0 0 0 0\n", encoding="utf-8")

            # eth0 (physical up), eth1 (physical down), docker0 (virtual up - must be excluded)
            for iface, state in (("eth0", "up"), ("eth1", "down"), ("docker0", "up"), ("lo", "up")):
                iface_dir = sys_root / "class" / "net" / iface
                iface_dir.mkdir(parents=True)
                (iface_dir / "operstate").write_text(f"{state}\n", encoding="utf-8")

            (proc / "net").mkdir(parents=True)
            (proc / "net" / "dev").write_text(
                "Inter-|   Receive                                                |  Transmit\n"
                " face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets\n"
                "    lo: 999999       10    0    0    0     0          0         0   999999       10\n"
                "docker0: 888888      10    0    0    0     0          0         0   888888       10\n"
                "  eth0: 100000       10    0    0    0     0          0         0    50000       10\n"
                "  eth1: 500000       10    0    0    0     0          0         0   500000       10\n",
                encoding="utf-8",
            )

            # Physical disks sda and nvme0n1; sda1 partition must be excluded
            for bname in ("sda", "sda1", "nvme0n1", "loop0"):
                (sys_root / "block" / bname).mkdir(parents=True)

            # Sector counts (512 bytes/sector): sda read 100, write 200; nvme0n1 read 300, write 400
            (proc / "diskstats").write_text(
                "   8       0 sda 10 0 100 5 20 0 200 5 0 5 10\n"
                "   8       1 sda1 10 0 9999 5 20 0 9999 5 0 5 10\n"
                " 259       0 nvme0n1 10 0 300 5 20 0 400 5 0 5 10\n"
                "   7       0 loop0 10 0 5000 5 20 0 5000 5 0 5 10\n",
                encoding="utf-8",
            )

            # hwmon0: CPU temp 48.0C + fan1 1450 RPM; hwmon1 (drivetemp): 56.5C (hottest is drive, NOT CPU!)
            hw0 = sys_root / "class" / "hwmon" / "hwmon0"
            hw0.mkdir(parents=True)
            (hw0 / "name").write_text("coretemp\n", encoding="utf-8")
            (hw0 / "temp1_label").write_text("Package id 0\n", encoding="utf-8")
            (hw0 / "temp1_input").write_text("48000\n", encoding="utf-8")
            (hw0 / "fan1_label").write_text("系统风扇\n", encoding="utf-8")
            (hw0 / "fan1_input").write_text("1450\n", encoding="utf-8")

            hw1 = sys_root / "class" / "hwmon" / "hwmon1"
            hw1.mkdir(parents=True)
            (hw1 / "name").write_text("drivetemp\n", encoding="utf-8")
            (hw1 / "temp1_input").write_text("56500\n", encoding="utf-8")

            backend.pool_mount = pool
            backend.statvfs_reader = lambda p: (1000 * 1024 * 1024, 400 * 1024 * 1024)

            # First baseline sample
            backend.sample_live_snapshot()

            # Advance 2 seconds and update counters:
            # CPU: +200 total jiffies, +150 idle jiffies -> 25.0% busy
            # eth0: +20000 rx -> 10000 B/s, +10000 tx -> 5000 B/s
            # disks: sda +40 sectors read, +20 sectors write; nvme0n1 +60 read, +80 write
            # total read delta = 100 sectors = 51200 B -> 25600 B/s; write delta = 100 sectors -> 25600 B/s
            clock.advance(2.0)
            (proc / "stat").write_text("cpu  1040 0 510 8650 0 0 0 0 0 0\n", encoding="utf-8")
            (proc / "net" / "dev").write_text(
                "Inter-|   Receive                                                |  Transmit\n"
                " face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets\n"
                "    lo: 1999999      10    0    0    0     0          0         0  1999999       10\n"
                "docker0: 1888888     10    0    0    0     0          0         0  1888888       10\n"
                "  eth0: 120000       10    0    0    0     0          0         0    60000       10\n"
                "  eth1: 900000       10    0    0    0     0          0         0   900000       10\n",
                encoding="utf-8",
            )
            (proc / "diskstats").write_text(
                "   8       0 sda 10 0 140 5 20 0 220 5 0 5 10\n"
                "   8       1 sda1 10 0 19999 5 20 0 19999 5 0 5 10\n"
                " 259       0 nvme0n1 10 0 360 5 20 0 480 5 0 5 10\n",
                encoding="utf-8",
            )

            snap = backend.sample_live_snapshot()
            self.assertEqual(snap["cpu"]["percent"], 25.0)
            self.assertEqual(snap["cpu"]["source"], "proc_stat")
            self.assertEqual(snap["memory"]["percent"], 25.0)
            self.assertEqual(snap["storage"]["percent"], 60.0)
            self.assertEqual(snap["network"]["interfaces"], ["eth0"])
            self.assertEqual(snap["network"]["rxBps"], 10000)
            self.assertEqual(snap["network"]["txBps"], 5000)
            self.assertEqual(snap["diskIo"]["devices"], ["nvme0n1", "sda"])
            self.assertEqual(snap["diskIo"]["readBps"], 25600)
            self.assertEqual(snap["diskIo"]["writeBps"], 25600)

            # Highest sensor is drivetemp (硬盘1, 56.5°C), NOT falsely labeled CPU
            self.assertTrue(snap["sensors"]["available"])
            self.assertEqual(snap["sensors"]["summary"]["maxCelsius"], 56.5)
            self.assertEqual(snap["sensors"]["summary"]["sensorLabel"], "硬盘1")
            self.assertEqual(snap["sensors"]["summary"]["chip"], "drivetemp")
            self.assertEqual(len(snap["sensors"]["fans"]), 1)
            self.assertEqual(snap["sensors"]["fans"][0]["rpm"], 1450)

            # Record history from the shared snapshot and reload in a new backend instance
            backend.record_history_point(snap)
            reloaded = dm.DeviceMonitorBackend(
                state_dir=state_dir,
                proc_root=proc,
                sys_root=sys_root,
                pool_mount=pool,
                clock=clock,
                wall_clock=clock.wall,
                boot_id_reader=lambda: "boot-alpha",
                shutdown_executor=lambda: self.fail("must not poweroff"),
            )
            hist = reloaded.get_history()
            self.assertEqual(len(hist["points"]), 1)
            self.assertEqual(hist["points"][0]["cpuPercent"], 25.0)
            self.assertEqual(hist["points"][0]["networkBps"], 15000)
            self.assertEqual(hist["points"][0]["diskIoBps"], 51200)

    def test_smart_standby_protection_and_docker_stats_merge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clock = FakeClock(boottime=1000.0, walltime=1700000000.0)
            recorded_cmds: list[list[str]] = []

            def fake_runner(cmd: list[str], timeout: float = 5.0) -> tuple[int, str, str]:
                recorded_cmds.append(list(cmd))
                if cmd[0] == "lsblk":
                    return (
                        0,
                        json.dumps(
                            {
                                "blockdevices": [
                                    {
                                        "name": "sda",
                                        "type": "disk",
                                        "size": 4000787030016,
                                        "model": "WD40EFZX",
                                        "serial": "WD-111",
                                        "rota": True,
                                    },
                                    {
                                        "name": "sdb",
                                        "type": "disk",
                                        "size": 4000787030016,
                                        "model": "ST4000VN008",
                                        "serial": "ST-222",
                                        "rota": True,
                                    },
                                    {
                                        "name": "sda1",
                                        "type": "part",
                                        "size": 1000000,
                                    },
                                ]
                            }
                        ),
                        "",
                    )
                if "smartctl" in cmd[0]:
                    dev = cmd[-1]
                    if dev == "/dev/sda":
                        return (
                            0,
                            json.dumps(
                                {
                                    "model_name": "WDC WD40EFZX",
                                    "serial_number": "WD-111",
                                    "user_capacity": {"bytes": 4000787030016},
                                    "temperature": {"current": 36},
                                    "smart_status": {"passed": True},
                                    "power_on_time": {"hours": 1280},
                                    "rotation_rate": 5400,
                                    "ata_smart_attributes": {
                                        "table": [
                                            {"id": 5, "raw": {"value": 0}},
                                            {"id": 197, "raw": {"value": 0}},
                                            {"id": 198, "raw": {"value": 0}},
                                            {"id": 199, "raw": {"value": 2}},
                                        ]
                                    },
                                }
                            ),
                            "",
                        )
                    if dev == "/dev/sdb":
                        return (
                            2,
                            json.dumps(
                                {
                                    "power_mode": "STANDBY",
                                    "smartctl": {
                                        "messages": [{"string": "Device is in STANDBY mode, exit(2)"}]
                                    },
                                }
                            ),
                            "",
                        )
                if cmd[:2] == ["/data/docker/docker", "ps"]:
                    lines = [
                        json.dumps(
                            {
                                "ID": "c1",
                                "Names": "miot_central",
                                "Image": "xiaomi/miot:1.0",
                                "State": "running",
                                "Status": "Up 2 hours",
                                "Ports": "",
                                "RunningFor": "2 hours ago",
                            }
                        ),
                        json.dumps(
                            {
                                "ID": "c2",
                                "Names": "qbittorrent",
                                "Image": "lscr.io/linuxserver/qbittorrent:latest",
                                "State": "exited",
                                "Status": "Exited (0) 5 minutes ago",
                                "Ports": "",
                                "RunningFor": "1 day ago",
                            }
                        ),
                    ]
                    return (0, "\n".join(lines), "")
                if cmd[:2] == ["/data/docker/docker", "stats"]:
                    return (
                        0,
                        json.dumps(
                            {
                                "Name": "miot_central",
                                "CPUPerc": "3.20%",
                                "MemPerc": "4.50%",
                                "MemUsage": "120MiB / 8GiB",
                                "NetIO": "1.2MB / 800kB",
                                "BlockIO": "4MB / 0B",
                                "PIDs": "18",
                            }
                        ),
                        "",
                    )
                if cmd[:2] == ["/data/docker/docker", "version"]:
                    return (0, "24.0.7\n", "")
                return (1, "", "")

            backend = dm.DeviceMonitorBackend(
                state_dir=root / "state",
                proc_root=root / "proc",
                sys_root=root / "sys",
                cmd_runner=fake_runner,
                clock=clock,
                wall_clock=clock.wall,
                boot_id_reader=lambda: "boot-beta",
                shutdown_executor=lambda: self.fail("must not poweroff"),
            )

            drives1 = backend.collect_drives()
            self.assertTrue(drives1["available"])
            self.assertEqual(len(drives1["items"]), 2)
            # Verify `-n standby,0` was passed to smartctl
            smart_calls = [c for c in recorded_cmds if "smartctl" in c[0]]
            self.assertEqual(len(smart_calls), 2)
            for call in smart_calls:
                self.assertIn("-n", call)
                self.assertIn("standby,0", call)

            sda, sdb = drives1["items"]
            self.assertFalse(sda["standby"])
            self.assertTrue(sda["smartPassed"])
            self.assertEqual(sda["crcErrors"], 2)
            self.assertTrue(sdb["standby"])
            self.assertIsNone(sdb["smartPassed"])
            self.assertIsNone(sdb["powerOnHours"])

            # Within 300s TTL, cached drives are returned without invoking smartctl again
            clock.advance(120.0)
            backend.collect_drives()
            self.assertEqual(len([c for c in recorded_cmds if "smartctl" in c[0]]), 2)

            # Docker merges stats only for running containers; exited container stats is None
            docker_info = backend.collect_docker()
            self.assertTrue(docker_info["available"])
            self.assertEqual(docker_info["counts"], {"total": 2, "running": 1, "exited": 1, "other": 0})
            c_run = next(c for c in docker_info["containers"] if c["name"] == "miot_central")
            c_exit = next(c for c in docker_info["containers"] if c["name"] == "qbittorrent")
            self.assertTrue(c_run["system"])
            self.assertEqual(c_run["stats"]["cpuPercent"], "3.20%")
            self.assertFalse(c_exit["system"])
            self.assertIsNone(c_exit["stats"])

    def test_ups_policy_default_off_300s_threshold_recovery_unknown_and_boot_id_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            clock = FakeClock(boottime=100.0, walltime=1700000000.0)
            uci_state: dict[str, str | None] = {"state": "UPS", "health": "HEALTH"}
            current_boot = ["boot-1"]
            shutdown_calls: list[float] = []
            fail_shutdown = [False]

            def fake_runner(cmd: list[str], timeout: float = 2.0) -> tuple[int, str, str]:
                if cmd[:3] == ["uci", "-q", "get"]:
                    key = cmd[3]
                    if key == "system.ups.state":
                        val = uci_state["state"]
                        return (0, f"{val}\n", "") if val is not None else (1, "", "not found")
                    if key == "system.ups.health":
                        val = uci_state["health"]
                        return (0, f"{val}\n", "") if val is not None else (1, "", "not found")
                return (1, "", "")

            def fake_shutdown() -> None:
                shutdown_calls.append(clock.boottime)
                if fail_shutdown[0]:
                    raise RuntimeError("simulated poweroff failure")

            ups = dm.UpsMonitor(
                state_dir=state_dir,
                cmd_runner=fake_runner,
                clock=clock,
                wall_clock=clock.wall,
                boot_id_reader=lambda: current_boot[0],
                shutdown_executor=fake_shutdown,
            )

            # 1. Default policy is OFF on fresh install; 500s on UPS must NOT trigger shutdown
            snap0 = ups.tick()
            self.assertFalse(snap0["policyEnabled"])
            self.assertEqual(snap0["state"], "UPS")
            self.assertFalse(snap0["timer"]["active"])
            clock.advance(500.0)
            ups.tick()
            self.assertEqual(shutdown_calls, [])

            # 2. Enable policy -> starts fresh countdown from enable/tick time (not retroactive!)
            ups.set_policy(True)
            snap1 = ups.tick()
            self.assertTrue(snap1["policyEnabled"])
            self.assertTrue(snap1["timer"]["active"])
            self.assertEqual(snap1["timer"]["elapsedSec"], 0)
            self.assertEqual(snap1["timer"]["remainingSec"], 300)

            # Advance 180s on same boot and simulate service restart (new UpsMonitor instance, same boot_id)
            clock.advance(180.0)
            ups_restarted_same_boot = dm.UpsMonitor(
                state_dir=state_dir,
                cmd_runner=fake_runner,
                clock=clock,
                wall_clock=clock.wall,
                boot_id_reader=lambda: current_boot[0],
                shutdown_executor=fake_shutdown,
            )
            snap_same_boot = ups_restarted_same_boot.tick()
            self.assertTrue(snap_same_boot["timer"]["active"])
            self.assertEqual(snap_same_boot["timer"]["elapsedSec"], 180)
            self.assertEqual(snap_same_boot["timer"]["remainingSec"], 120)

            # 3. Unknown / failed UCI reading or ADAPTER recovery resets timer
            uci_state["state"] = None
            snap_unknown = ups_restarted_same_boot.tick()
            self.assertFalse(snap_unknown["timer"]["active"])
            self.assertFalse((state_dir / "ups-timer.json").exists())

            uci_state["state"] = "UPS"
            ups_restarted_same_boot.tick()
            clock.advance(100.0)
            uci_state["state"] = "ADAPTER"
            snap_adapter = ups_restarted_same_boot.tick()
            self.assertFalse(snap_adapter["timer"]["active"])

            # 4. Cross-boot restart ignores previous boot's timer file
            uci_state["state"] = "UPS"
            ups_restarted_same_boot.tick()
            clock.advance(200.0)
            ups_restarted_same_boot.tick()
            self.assertTrue((state_dir / "ups-timer.json").exists())

            current_boot[0] = "boot-2"
            clock.boottime = 50.0
            ups_new_boot = dm.UpsMonitor(
                state_dir=state_dir,
                cmd_runner=fake_runner,
                clock=clock,
                wall_clock=clock.wall,
                boot_id_reader=lambda: current_boot[0],
                shutdown_executor=fake_shutdown,
            )
            snap_new_boot = ups_new_boot.tick()
            self.assertEqual(snap_new_boot["timer"]["elapsedSec"], 0)
            self.assertEqual(shutdown_calls, [])

            # 5. Continuous 300s triggers shutdown, and failed shutdown throttles retry for 30s
            fail_shutdown[0] = True
            clock.advance(299.0)
            ups_new_boot.tick()
            self.assertEqual(shutdown_calls, [])

            clock.advance(1.0)
            ups_new_boot.tick()
            self.assertEqual(len(shutdown_calls), 1)

            # 15s later: throttled (no new call)
            clock.advance(15.0)
            ups_new_boot.tick()
            self.assertEqual(len(shutdown_calls), 1)

            # +15s (total 30s since last attempt): retries shutdown
            fail_shutdown[0] = False
            clock.advance(15.0)
            ups_new_boot.tick()
            self.assertEqual(len(shutdown_calls), 2)

            # 6. Secondary confirmation returning ADAPTER or None at t=300 resets timer and prevents premature shutdown at t=330
            for confirm_recovery_state in ("ADAPTER", None):
                shutdown_calls.clear()
                state_seq = ["UPS", "UPS", confirm_recovery_state, "UPS"]

                def seq_runner(
                    cmd: list[str],
                    timeout: float = 5.0,
                    _seq: list[str | None] = state_seq,
                ) -> tuple[int, str, str]:
                    if cmd == ["uci", "-q", "get", "system.ups.state"]:
                        val = _seq.pop(0) if _seq else "UPS"
                        if val is None:
                            return (1, "", "uci: Entry not found")
                        return (0, f"{val}\n", "")
                    if cmd == ["uci", "-q", "get", "system.ups.health"]:
                        return (0, "GOOD\n", "")
                    return (1, "", "")

                clock_sec = FakeClock(boottime=1000.0)
                ups_confirm = dm.UpsMonitor(
                    state_dir=Path(tmp) / f"state-confirm-{confirm_recovery_state}",
                    cmd_runner=seq_runner,
                    clock=clock_sec,
                    wall_clock=clock_sec.wall,
                    boot_id_reader=lambda: "boot-confirm",
                    shutdown_executor=fake_shutdown,
                )
                ups_confirm.set_policy(True)

                # t=0: initial UPS tick starts timer
                snap0 = ups_confirm.tick()
                self.assertTrue(snap0["timer"]["active"])
                self.assertEqual(snap0["timer"]["elapsedSec"], 0)
                self.assertTrue((ups_confirm.state_dir / "ups-timer.json").is_file())

                # t=300: first read is UPS, secondary confirmation read is ADAPTER or None -> resets timer!
                clock_sec.advance(300.0)
                snap300 = ups_confirm.tick()
                self.assertEqual(shutdown_calls, [])
                self.assertFalse(snap300["timer"]["active"])
                self.assertEqual(snap300["timer"]["elapsedSec"], 0)
                self.assertEqual(snap300["state"], confirm_recovery_state)
                self.assertFalse(ups_confirm.snapshot()["timer"]["active"])
                self.assertFalse((ups_confirm.state_dir / "ups-timer.json").exists())

                # t=330: new UPS outage starts fresh at elapsedSec=0 and does NOT shut down
                clock_sec.advance(30.0)
                snap330 = ups_confirm.tick()
                self.assertEqual(shutdown_calls, [])
                self.assertTrue(snap330["timer"]["active"])
                self.assertEqual(snap330["timer"]["elapsedSec"], 0)

    def test_http_plugin_routes_auth_csrf_and_ui_contracts(self) -> None:
        import http.client
        import re
        import socket
        import stat
        import threading
        from urllib.error import HTTPError
        from urllib.request import HTTPHandler, Request, build_opener, urlopen

        class _UnixHTTPConnection(http.client.HTTPConnection):
            def __init__(self, sock_path: Path, host: str = "localhost", timeout: float = 5.0) -> None:
                super().__init__(host, timeout=timeout)
                self._sock_path = sock_path

            def connect(self) -> None:
                af_unix = getattr(socket, "AF_UNIX")
                sock = socket.socket(af_unix, socket.SOCK_STREAM)
                sock.settimeout(self.timeout)
                sock.connect(str(self._sock_path))
                self.sock = sock

        class _UnixHTTPHandler(HTTPHandler):
            def __init__(self, sock_path: Path) -> None:
                super().__init__()
                self._sock_path = sock_path

            def http_open(self, req: Request):
                return self.do_open(
                    lambda host, timeout=5.0, **kwargs: _UnixHTTPConnection(
                        self._sock_path, host=host, timeout=timeout
                    ),
                    req,
                )

        ui_dir = REPO_ROOT / "adapters" / "devicemanager" / "ui"
        nginx_conf = (REPO_ROOT / "adapters" / "devicemanager" / "xiaomi-device-manager.conf").read_text(
            encoding="utf-8"
        )
        service_unit = (
            REPO_ROOT / "adapters" / "devicemanager" / "xiaomi-device-manager.service"
        ).read_text(encoding="utf-8")
        app_js = (ui_dir / "app.js").read_text(encoding="utf-8")
        styles_css = (ui_dir / "styles.css").read_text(encoding="utf-8")

        # Verify UI, systemd, and Nginx contracts
        self.assertIn("visibilitychange", app_js)
        self.assertIn("document.hidden", app_js)
        self.assertIn(r"(\/plugin\/[^\/]+\/[^\/]+)", app_js)
        self.assertIn("@media (max-width: 768px)", styles_css)
        self.assertIn("@media (max-width: 480px)", styles_css)
        self.assertNotIn("Group=www-data", service_unit)
        self.assertIn("RuntimeDirectoryMode=0750", service_unit)
        self.assertIn("UMask=0077", service_unit)
        self.assertIn("Environment=SOCKET_GROUP=www-data", service_unit)
        self.assertIn("--unix-socket /run/xiaomi-device-manager/http.sock --socket-group www-data", service_unit)
        self.assertIn("location ~ ^/plugin/u?__NAS_UID__/devicemanager/", nginx_conf)
        self.assertIn("proxy_pass http://unix:/run/xiaomi-device-manager/http.sock;", nginx_conf)
        self.assertIn("proxy_set_header Host $http_host;", nginx_conf)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            backend = dm.DeviceMonitorBackend(
                state_dir=root / "state",
                proc_root=root / "proc",
                sys_root=root / "sys",
                pool_mount=root / "pool0",
                cmd_runner=lambda cmd, timeout=5.0: (1, "", "offline"),
                statvfs_reader=lambda p: None,
                boot_id_reader=lambda: "boot-http",
                shutdown_executor=lambda: self.fail("must not poweroff"),
            )
            backend.sample_live_snapshot()

            # 0. Verify raw TCP listener only serves anonymous /healthz and blocks unauthenticated or forged-header session requests
            tcp_health_srv = dm.DeviceManagerHTTPServer(
                ("127.0.0.1", 0),
                backend=backend,
                ui_dir=ui_dir,
                dev=False,
            )
            tcp_port = tcp_health_srv.server_address[1]
            tcp_base = f"http://127.0.0.1:{tcp_port}/plugin/u10001/devicemanager"
            tcp_thread = threading.Thread(target=tcp_health_srv.serve_forever, daemon=True)
            tcp_thread.start()
            try:
                with urlopen(f"{tcp_base}/healthz", timeout=5) as resp_tcp_h:
                    self.assertEqual(resp_tcp_h.status, 200)
                for local_headers in (
                    {},
                    {"X-Real-IP": "127.0.0.1"},
                    {"X-Real-IP": "::1"},
                ):
                    with self.assertRaises(HTTPError) as ctx_tcp_401:
                        urlopen(
                            Request(f"{tcp_base}/index.html", headers=local_headers),
                            timeout=5,
                        )
                    self.assertEqual(ctx_tcp_401.exception.code, 401)
                    ctx_tcp_401.exception.close()
                with self.assertRaises(HTTPError) as ctx_tcp_forged:
                    urlopen(
                        Request(
                            f"{tcp_base}/index.html",
                            headers={
                                "X-Real-IP": "127.0.0.1",
                                "X-Xiaomi-Client-Verify": "SUCCESS",
                                "X-Xiaomi-Client-DN": "CN=nas.10001.client",
                            },
                        ),
                        timeout=5,
                    )
                self.assertEqual(ctx_tcp_forged.exception.code, 403)
                ctx_tcp_forged.exception.close()
            finally:
                tcp_health_srv.shutdown()
                tcp_health_srv.server_close()

            # Start production management entry (permission-isolated Unix socket where AF_UNIX is supported)
            if hasattr(socket, "AF_UNIX"):
                import os

                shared_run = root / "run"
                shared_run.mkdir(parents=True, exist_ok=True)
                os.chmod(shared_run, 0o755)
                sock_path = shared_run / "xiaomi-device-manager" / "http.sock"
                worker_gid = os.getegid()
                server = dm.DeviceManagerUnixHTTPServer(
                    sock_path,
                    backend=backend,
                    ui_dir=ui_dir,
                    dev=False,
                    socket_group=worker_gid,
                )
                self.assertEqual(stat.S_IMODE(shared_run.stat().st_mode), 0o755)
                self.assertEqual(stat.S_IMODE(sock_path.parent.stat().st_mode), 0o750)
                self.assertEqual(stat.S_IMODE(sock_path.stat().st_mode), 0o660)
                self.assertEqual(sock_path.stat().st_gid, worker_gid)
                host_base = "http://localhost"
                opener = build_opener(_UnixHTTPHandler(sock_path))
                open_url = opener.open
            else:
                server = dm.DeviceManagerHTTPServer(
                    ("127.0.0.1", 0),
                    backend=backend,
                    ui_dir=ui_dir,
                    dev=False,
                    trusted_proxy=True,
                )
                port = server.server_address[1]
                host_base = f"http://127.0.0.1:{port}"
                open_url = urlopen

            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"{host_base}/plugin/u10001/devicemanager"

                # 1. /healthz works without session on production entry and does not leak status metrics
                with open_url(f"{base}/healthz", timeout=5) as resp:
                    health = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(health["ok"])
                    self.assertNotIn("cpu", health)

                # 2. Unauthenticated API calls and index requests without client certificate identity (even with loopback X-Real-IP) are rejected with 401
                for ep in ("/api/live", "/api/details"):
                    with self.assertRaises(HTTPError) as ctx:
                        open_url(f"{base}{ep}", timeout=5)
                    self.assertEqual(ctx.exception.code, 401)
                    ctx.exception.close()

                for unauth_headers in (
                    {},
                    {"X-Real-IP": "127.0.0.1"},
                    {"X-Real-IP": "::1"},
                    {"X-Real-IP": "192.168.31.88"},
                ):
                    untrusted_req = Request(
                        f"{base}/index.html",
                        headers=unauth_headers,
                    )
                    with self.assertRaises(HTTPError) as ctx:
                        open_url(untrusted_req, timeout=5)
                    self.assertEqual(ctx.exception.code, 401)
                    ctx.exception.close()

                # Valid client certificate for another user, missing DN, non-admin role, or other user URL prefix is rejected with 403
                for bad_url, bad_headers in (
                    (
                        f"{base}/index.html",
                        {
                            "X-Real-IP": "192.168.31.88",
                            "X-Xiaomi-Client-Verify": "SUCCESS",
                            "X-Xiaomi-Client-DN": "CN=another-user",
                        },
                    ),
                    (
                        f"{base}/index.html",
                        {
                            "X-Real-IP": "192.168.31.88",
                            "X-Xiaomi-Client-Verify": "SUCCESS",
                            "X-Xiaomi-Client-DN": "CN=nas.10002.phone",
                        },
                    ),
                    (
                        f"{base}/index.html",
                        {
                            "X-Real-IP": "192.168.31.88",
                            "X-Xiaomi-Client-Verify": "SUCCESS",
                        },
                    ),
                    (
                        f"{base}/index.html",
                        {
                            "X-Real-IP": "192.168.31.88",
                            "X-Xiaomi-Client-Verify": "SUCCESS",
                            "X-Xiaomi-Client-DN": "CN=nas.10001.client,OU=guest",
                        },
                    ),
                    (
                        f"{host_base}/plugin/u10002/devicemanager/index.html",
                        {
                            "X-Real-IP": "192.168.31.88",
                            "X-Xiaomi-Client-Verify": "SUCCESS",
                            "X-Xiaomi-Client-DN": "CN=nas.10001.client",
                        },
                    ),
                ):
                    with self.assertRaises(HTTPError) as ctx_forbid:
                        open_url(Request(bad_url, headers=bad_headers), timeout=5)
                    self.assertEqual(ctx_forbid.exception.code, 403)
                    ctx_forbid.exception.close()

                # 3. Trusted Xiaomi admin client opening index.html receives session + CSRF tokens
                trusted_req = Request(
                    f"{base}/index.html",
                    headers={
                        "X-Real-IP": "192.168.31.88",
                        "X-Xiaomi-Client-Verify": "SUCCESS",
                        "X-Xiaomi-Client-DN": "CN=nas.10001.client",
                    },
                )
                with open_url(trusted_req, timeout=5) as resp:
                    html = resp.read().decode("utf-8")
                    set_cookie = resp.headers.get("Set-Cookie", "")
                self.assertIn("xiaomi_devicemanager_session=", set_cookie)
                self.assertIn("Path=/plugin/u10001/devicemanager/", set_cookie)
                self.assertIn('name="plugin-market-path" content="/plugin/10001/pluginhub/"', html)

                csrf_match = re.search(r'<meta name="csrf-token" content="([^"]+)"', html)
                sess_match = re.search(r'<meta name="session-token" content="([^"]+)"', html)
                self.assertIsNotNone(csrf_match)
                self.assertIsNotNone(sess_match)
                csrf_token = csrf_match.group(1)
                sess_token = sess_match.group(1)

                # 4. Authenticated GET /api/live and /api/details via plugin path return JSON
                for ep, expected_key in (("/api/live", "cpu"), ("/api/details", "drives")):
                    req = Request(
                        f"{base}{ep}",
                        headers={"X-DeviceManager-Session": sess_token},
                    )
                    with open_url(req, timeout=5) as resp:
                        self.assertIn("application/json", resp.headers.get("Content-Type", ""))
                        payload = json.loads(resp.read().decode("utf-8"))
                        self.assertTrue(payload["ok"])
                        self.assertIn(expected_key, payload)

                # Legacy /api/info is not kept (returns 404)
                with self.assertRaises(HTTPError) as ctx:
                    open_url(
                        Request(
                            f"{base}/api/info",
                            headers={"X-DeviceManager-Session": sess_token},
                        ),
                        timeout=5,
                    )
                self.assertEqual(ctx.exception.code, 404)
                ctx.exception.close()

                # 5. POST /api/ups/policy requires valid CSRF token
                bad_csrf_req = Request(
                    f"{base}/api/ups/policy",
                    data=json.dumps({"enabled": True}).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "X-DeviceManager-Session": sess_token,
                        "X-CSRF-Token": "invalid",
                    },
                    method="POST",
                )
                with self.assertRaises(HTTPError) as ctx:
                    open_url(bad_csrf_req, timeout=5)
                self.assertEqual(ctx.exception.code, 403)
                ctx.exception.close()

                good_csrf_req = Request(
                    f"{base}/api/ups/policy",
                    data=json.dumps(
                        {"enabled": True, "clientId": "http-client-1", "clientSeq": 2}
                    ).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "X-DeviceManager-Session": sess_token,
                        "X-CSRF-Token": csrf_token,
                    },
                    method="POST",
                )
                with open_url(good_csrf_req, timeout=5) as resp:
                    res_data = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(res_data["ok"])
                    self.assertTrue(res_data["applied"])
                    self.assertTrue(res_data["ups"]["policyEnabled"])

                stale_seq_req = Request(
                    f"{base}/api/ups/policy",
                    data=json.dumps(
                        {"enabled": False, "clientId": "http-client-1", "clientSeq": 1}
                    ).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "X-DeviceManager-Session": sess_token,
                        "X-CSRF-Token": csrf_token,
                    },
                    method="POST",
                )
                with self.assertRaises(HTTPError) as ctx:
                    open_url(stale_seq_req, timeout=5)
                self.assertEqual(ctx.exception.code, 409)
                err_payload = json.loads(ctx.exception.read().decode("utf-8"))
                ctx.exception.close()
                self.assertFalse(err_payload["ok"])
                self.assertFalse(err_payload["applied"])
                self.assertTrue(err_payload["ups"]["policyEnabled"])
            finally:
                server.shutdown()
                server.server_close()

    def test_unix_socket_preserves_shared_dirs_rejects_regular_files_and_grants_proxy_group_access(
        self,
    ) -> None:
        import os
        import socket
        import stat
        import threading
        from typing import Any

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            os.chmod(work, 0o755)
            shared_run = work / "run"
            shared_run.mkdir(parents=True, exist_ok=True)
            os.chmod(shared_run, 0o755)

            # 1. Existing shared parent directory permissions are never modified
            real_chmod = os.chmod
            chmod_targets: list[Path] = []

            def _record_chmod(target: Any, mode: int, *args: Any, **kwargs: Any) -> None:
                chmod_targets.append(Path(target))
                real_chmod(target, mode, *args, **kwargs)

            with patch.object(dm.os, "chmod", side_effect=_record_chmod):
                dm.prepare_unix_socket_path(shared_run / "plugin.sock")
            self.assertNotIn(shared_run, chmod_targets)
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(shared_run.stat().st_mode), 0o755)

            chmod_targets.clear()
            nested_sock = shared_run / "new-dm-dir" / "http.sock"
            with patch.object(dm.os, "chmod", side_effect=_record_chmod):
                dm.prepare_unix_socket_path(nested_sock)
            self.assertNotIn(shared_run, chmod_targets)
            self.assertIn(nested_sock.parent, chmod_targets)
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(shared_run.stat().st_mode), 0o755)
                self.assertEqual(stat.S_IMODE(nested_sock.parent.stat().st_mode), 0o750)

            # 2. Regular files and directories at socket_path raise FileExistsError and are preserved
            regular_file = shared_run / "important.conf"
            regular_file.write_text("do-not-delete\n", encoding="utf-8")
            with self.assertRaises(FileExistsError):
                dm.prepare_unix_socket_path(regular_file)
            self.assertTrue(regular_file.is_file())
            self.assertEqual(regular_file.read_text(encoding="utf-8"), "do-not-delete\n")

            existing_dir = shared_run / "sub-dir"
            existing_dir.mkdir()
            with self.assertRaises(FileExistsError):
                dm.prepare_unix_socket_path(existing_dir)
            self.assertTrue(existing_dir.is_dir())

            if hasattr(socket, "AF_UNIX"):
                ui_dir = REPO_ROOT / "adapters" / "devicemanager" / "ui"
                state_dir = work / "state"
                backend = dm.DeviceMonitorBackend(
                    state_dir=state_dir,
                    proc_root=work / "proc",
                    sys_root=work / "sys",
                    pool_mount=work / "pool0",
                    cmd_runner=lambda cmd, timeout=5.0: (
                        (0, "UPS\n", "")
                        if cmd == ["uci", "-q", "get", "system.ups.state"]
                        else (1, "", "offline")
                    ),
                    statvfs_reader=lambda p: None,
                    boot_id_reader=lambda: "boot-sock",
                    shutdown_executor=lambda: self.fail("must not poweroff"),
                )
                backend.ups.set_policy(True)
                backend.ups.tick()
                backend.record_history_point()

                # Confirm DeviceManagerUnixHTTPServer also preserves regular_file on init failure
                with self.assertRaises(FileExistsError):
                    dm.DeviceManagerUnixHTTPServer(
                        regular_file,
                        backend=backend,
                        ui_dir=ui_dir,
                    )
                self.assertTrue(regular_file.is_file())
                self.assertEqual(regular_file.read_text(encoding="utf-8"), "do-not-delete\n")

                # Stale S_ISSOCK socket is cleaned up and rebound cleanly
                stale_sock_path = shared_run / "new-dm-dir" / "stale.sock"
                stale_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    stale_sock.bind(str(stale_sock_path))
                finally:
                    stale_sock.close()
                self.assertTrue(stat.S_ISSOCK(os.lstat(stale_sock_path).st_mode))

                import grp

                target_group = "www-data" if os.geteuid() == 0 else grp.getgrgid(os.getegid()).gr_name
                expected_gid = dm.resolve_socket_gid(target_group)
                dm.prepare_unix_socket_path(stale_sock_path, socket_group=target_group)
                self.assertFalse(stale_sock_path.exists())

                proxy_sock_path = shared_run / "dm-proxy" / "http.sock"
                srv = dm.DeviceManagerUnixHTTPServer(
                    proxy_sock_path,
                    backend=backend,
                    ui_dir=ui_dir,
                    dev=False,
                    socket_group=target_group,
                )
                thread = threading.Thread(target=srv.serve_forever, daemon=True)
                thread.start()
                try:
                    self.assertEqual(stat.S_IMODE(shared_run.stat().st_mode), 0o755)
                    self.assertEqual(stat.S_IMODE(proxy_sock_path.parent.stat().st_mode), 0o750)
                    self.assertEqual(stat.S_IMODE(proxy_sock_path.stat().st_mode), 0o660)
                    self.assertEqual(proxy_sock_path.parent.stat().st_gid, expected_gid)
                    self.assertEqual(proxy_sock_path.stat().st_gid, expected_gid)

                    # Verify state_dir is 0700 and state files (config.json, ups-timer.json, history.json, session.key) are 0600
                    self.assertEqual(stat.S_IMODE(state_dir.stat().st_mode), 0o700)
                    for state_name in ("config.json", "ups-timer.json", "history.json", "session.key"):
                        sf = state_dir / state_name
                        self.assertTrue(sf.is_file(), state_name)
                        self.assertEqual(stat.S_IMODE(sf.stat().st_mode), 0o600)

                    probe_code = (
                        "import http.client, socket, sys\n"
                        "s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)\n"
                        "s.settimeout(5)\n"
                        "s.connect(sys.argv[1])\n"
                        "c = http.client.HTTPConnection('localhost', timeout=5)\n"
                        "c.sock = s\n"
                        "c.request('GET', '/plugin/u10001/devicemanager/index.html', headers={\n"
                        "    'X-Xiaomi-Client-Verify': 'SUCCESS',\n"
                        "    'X-Xiaomi-Client-DN': 'CN=nas.10001.client'\n"
                        "})\n"
                        "r = c.getresponse()\n"
                        "print(r.status)\n"
                    )
                    run_kwargs: dict[str, Any] = {}
                    if os.geteuid() == 0:
                        run_kwargs = {
                            "user": "www-data",
                            "group": "www-data",
                            "extra_groups": [],
                        }
                    worker_proc = subprocess.run(
                        [sys.executable, "-c", probe_code, str(proxy_sock_path)],
                        capture_output=True,
                        text=True,
                        check=True,
                        **run_kwargs,
                    )
                    self.assertEqual(worker_proc.stdout.strip(), "200")

                    if os.geteuid() == 0:
                        import pwd

                        # Verify www-data proxy group cannot modify, delete, or replace persistent state files
                        for state_name in ("config.json", "ups-timer.json", "history.json", "session.key"):
                            sf = state_dir / state_name
                            tamper_proc = subprocess.run(
                                [
                                    sys.executable,
                                    "-c",
                                    "import pathlib, sys; p = pathlib.Path(sys.argv[1]); p.unlink() if sys.argv[2] == 'unlink' else p.write_text('tamper')",
                                    str(sf),
                                    "unlink",
                                ],
                                capture_output=True,
                                text=True,
                                check=False,
                                user="www-data",
                                group="www-data",
                                extra_groups=[],
                            )
                            self.assertNotEqual(tamper_proc.returncode, 0)
                            self.assertIn("PermissionError", tamper_proc.stderr)
                            self.assertTrue(sf.is_file())

                        replace_proc = subprocess.run(
                            [
                                sys.executable,
                                "-c",
                                "import pathlib, sys; (pathlib.Path(sys.argv[1]) / 'config.json').write_text('tamper')",
                                str(state_dir),
                            ],
                            capture_output=True,
                            text=True,
                            check=False,
                            user="www-data",
                            group="www-data",
                            extra_groups=[],
                        )
                        self.assertNotEqual(replace_proc.returncode, 0)
                        self.assertIn("PermissionError", replace_proc.stderr)

                        nobody_pw = pwd.getpwnam("nobody")
                        unpriv_proc = subprocess.run(
                            [sys.executable, "-c", probe_code, str(proxy_sock_path)],
                            capture_output=True,
                            text=True,
                            check=False,
                            user=nobody_pw.pw_uid,
                            group=nobody_pw.pw_gid,
                            extra_groups=[],
                        )
                        self.assertNotEqual(unpriv_proc.returncode, 0)
                        self.assertIn("PermissionError", unpriv_proc.stderr)
                finally:
                    srv.shutdown()
                    srv.server_close()

    def test_build_catalog_rejects_unverified_checkout_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            minas = _create_fake_minas_checkout(work)
            with self.assertRaises(RuntimeError):
                build_catalog(
                    minas_dir=minas,
                    output_dir=work / "catalog",
                    signing_key=work / "keys" / "signing.pem",
                    create_key=True,
                    allow_unverified_source=False,
                )

    def test_devicemanager_lifecycle_upgrade_state_preservation_and_boot_restore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            minas = _create_fake_minas_checkout(work)
            catalog_dir = work / "catalog"
            key_file = work / "keys" / "signing.pem"
            build_info = build_catalog(
                minas_dir=minas,
                output_dir=catalog_dir,
                signing_key=key_file,
                create_key=True,
                allow_unverified_source=True,
                plugin_ids=["devicemanager"],
            )
            pkg = build_info["catalog"]["packages"][0]
            self.assertEqual(pkg["id"], "devicemanager")
            self.assertEqual(pkg["version"], "1.0.0-hub.6")
            self.assertEqual(pkg["pluginId"], 11001)
            self.assertEqual(pkg["port"], 18080)

            nas_root = work / "nas-root"
            reg_path = nas_root / "data/plugin/u10001.list"
            reg_path.parent.mkdir(parents=True, exist_ok=True)
            reg_path.write_text(
                json.dumps(
                    {
                        "baidupan": {"status": "running", "info": {"plugin": "baidupan", "id": 1, "port": "9000"}},
                        "xunlei": {"status": "running", "info": {"plugin": "xunlei", "id": 2, "port": "9200"}},
                    }
                ),
                encoding="utf-8",
            )

            pub_key = catalog_dir / "repository-public.pem"
            installer = HubInstaller(
                catalog_dir=catalog_dir,
                public_key=pub_key,
                user_id="u10001",
                root=nas_root,
                execute_system=False,
            )

            res = installer.install("devicemanager")
            self.assertTrue(res["ok"])
            self.assertEqual(res["version"], "1.0.0-hub.6")

            systemd_unit = (nas_root / "etc/systemd/system/xiaomi-device-manager.service").read_text(
                encoding="utf-8"
            )
            self.assertIn(
                "Environment=STATE_DIR=/data/plugin/xiaomi-device-manager/state",
                systemd_unit,
            )
            nginx_conf = (nas_root / "etc/nginx/conf.d/luci/xiaomi-device-manager.conf").read_text(
                encoding="utf-8"
            )
            self.assertIn("location ~ ^/plugin/u?10001/devicemanager/ {", nginx_conf)
            self.assertIn("proxy_pass http://unix:/run/xiaomi-device-manager/http.sock;", nginx_conf)
            self.assertIn("proxy_set_header X-Xiaomi-Client-Verify $ssl_client_verify;", nginx_conf)

            # Seed persistent state outside releases/ and verify upgrade preserves state/
            state_dir = nas_root / "data/plugin/xiaomi-device-manager/state"
            state_dir.mkdir(parents=True, exist_ok=True)
            history_file = state_dir / "history.json"
            config_file = state_dir / "config.json"
            ups_timer_file = state_dir / "ups-timer.json"
            history_file.write_text(json.dumps({"points": [{"ts": 1700000000, "cpu": 18.5}]}), encoding="utf-8")
            config_file.write_text(json.dumps({"upsAutoShutdown": True, "upsThresholdSeconds": 300}), encoding="utf-8")
            ups_timer_file.write_text(
                json.dumps({"bootId": "boot-1", "startedBoottime": 120.0, "lastSeenBoottime": 180.0}),
                encoding="utf-8",
            )

            # Build upgraded catalog (1.0.1-hub.1) and upgrade via deployed CLI
            upgraded_adapters = work / "adapters-v2"
            shutil.copytree(REPO_ROOT / "adapters" / "devicemanager", upgraded_adapters / "devicemanager")
            spec_v2_path = upgraded_adapters / "devicemanager" / "spec.json"
            spec_v2 = json.loads(spec_v2_path.read_text(encoding="utf-8"))
            spec_v2["version"] = "1.0.1-hub.1"
            spec_v2["registry"]["version"] = "1.0.1-hub.1"
            spec_v2["registry"]["icon"] = "/icon/devicemanager.png?v=1.0.1-hub.1"
            spec_v2_path.write_text(json.dumps(spec_v2, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

            build_catalog(
                minas_dir=minas,
                output_dir=catalog_dir,
                signing_key=key_file,
                create_key=False,
                allow_unverified_source=True,
                adapters_root=upgraded_adapters,
                plugin_ids=["devicemanager"],
            )

            deployed_hub_cwd = nas_root / "data/plugin/plugin-hub/current"
            upgrade_proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "hub.cli",
                    "--catalog-dir",
                    str(catalog_dir),
                    "--public-key",
                    str(pub_key),
                    "--user-id",
                    "u10001",
                    "--root",
                    str(nas_root),
                    "--no-system",
                    "install",
                    "devicemanager",
                ],
                cwd=deployed_hub_cwd,
                capture_output=True,
                text=True,
                check=True,
            )
            upgrade_res = json.loads(upgrade_proc.stdout.strip())
            self.assertTrue(upgrade_res["ok"])
            self.assertEqual(upgrade_res["version"], "1.0.1-hub.1")
            self.assertEqual(
                json.loads(history_file.read_text(encoding="utf-8"))["points"][0]["cpu"],
                18.5,
            )
            self.assertTrue(json.loads(config_file.read_text(encoding="utf-8"))["upsAutoShutdown"])
            self.assertEqual(
                json.loads(ups_timer_file.read_text(encoding="utf-8"))["bootId"],
                "boot-1",
            )

            # Simulate NAS reboot: wipe volatile /home and /data/plugin/www, reset u10001.list
            shutil.rmtree(nas_root / "home/u10001/plugin")
            shutil.rmtree(nas_root / "data/plugin/www/u10001")
            reg_path.write_text(
                json.dumps(
                    {
                        "baidupan": {"status": "running", "info": {"plugin": "baidupan", "id": 1, "port": "9000"}},
                    }
                ),
                encoding="utf-8",
            )

            restore_proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "hub.cli",
                    "--catalog-dir",
                    str(catalog_dir),
                    "--public-key",
                    str(pub_key),
                    "--user-id",
                    "u10001",
                    "--root",
                    str(nas_root),
                    "--no-system",
                    "restore",
                ],
                cwd=deployed_hub_cwd,
                capture_output=True,
                text=True,
                check=True,
            )
            restore_res = json.loads(restore_proc.stdout.strip())
            self.assertEqual(restore_res["restored"], ["devicemanager"])
            self.assertTrue((nas_root / "home/u10001/plugin/devicemanager/src/ui/index.html").is_file())
            restored_reg = json.loads(reg_path.read_text(encoding="utf-8"))
            self.assertEqual(restored_reg["devicemanager"]["info"]["version"], "1.0.1-hub.1")

            # Native Hub mode keeps child lifecycle and navigation out of firmware lists.
            (nas_root / 'data/plugin/plugin-hub/native-access.json').write_text('{"user_id":"u10001","allowed_users":["u10001"]}')
            community = HubInstaller(catalog_dir, pub_key, 'u10001', nas_root, execute_system=False)
            official_before = {k: v for k, v in restored_reg.items() if k != 'devicemanager'}
            community.restore_managed()
            self.assertEqual(json.loads(reg_path.read_text()), official_before)
            managed_status = community.catalog_status()['packages'][0]
            self.assertNotEqual(managed_status['status'], 'entry_missing')
            self.assertEqual(managed_status['entryUrl'], '/plugin/10001/pluginhub/apps/devicemanager/index.html#/')
            community.install('devicemanager')
            self.assertEqual(json.loads(reg_path.read_text()), official_before)
            self.assertTrue((nas_root / 'data/plugin/plugin-hub/current/adapters/hub-store/native-page.cgi').is_file())

            # Uninstall devicemanager: does not resurrect on reboot and preserves state/
            firmware_before_uninstall = reg_path.read_bytes()
            community.uninstall("devicemanager")
            self.assertEqual(reg_path.read_bytes(), firmware_before_uninstall)
            self.assertEqual(installer.restore_managed()["restored"], [])
            self.assertNotIn("devicemanager", json.loads(reg_path.read_text(encoding="utf-8")))
            self.assertTrue(history_file.is_file())
            self.assertTrue(config_file.is_file())
            self.assertTrue(ups_timer_file.is_file())


    def test_ups_policy_persist_failure_does_not_mutate_memory_and_client_seq_ignores_late_post(
        self,
    ) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            state_dir.mkdir(parents=True, exist_ok=True)
            clock = FakeClock(boottime=500.0)
            ups = dm.UpsMonitor(
                state_dir=state_dir,
                cmd_runner=lambda cmd, timeout=5.0: (
                    (0, "UPS\n", "")
                    if cmd == ["uci", "-q", "get", "system.ups.state"]
                    else (0, "HEALTH\n", "")
                ),
                clock=clock,
                wall_clock=clock.wall,
                boot_id_reader=lambda: "boot-persist-test",
                shutdown_executor=lambda: None,
            )
            self.assertFalse(ups.snapshot()["policyEnabled"])

            # 1. Cross-Layer Finding B: If _atomic_write_json raises OSError, memory state must NOT flip
            with mock.patch.object(
                dm, "_atomic_write_json", side_effect=OSError("Read-only file system")
            ):
                with self.assertRaises(OSError):
                    ups.set_policy(True, client_id="client-1", client_seq=1)

            self.assertFalse(
                ups.snapshot()["policyEnabled"],
                "Memory policyEnabled must remain False when persistence fails",
            )
            self.assertFalse((state_dir / "config.json").exists())

            # 2. New Finding A: Out-of-order arrival (POST B with seq=2 executes before delayed POST A with seq=1)
            snap_b = ups.set_policy(False, client_id="client-1", client_seq=2)
            self.assertTrue(snap_b["applied"])
            self.assertFalse(snap_b["policyEnabled"])
            self.assertFalse(
                json.loads((state_dir / "config.json").read_text(encoding="utf-8"))[
                    "upsAutoShutdown"
                ]
            )

            # Delayed POST A (enabled=True, client_seq=1) arrives later -> must be ignored with applied=False
            snap_late_a = ups.set_policy(True, client_id="client-1", client_seq=1)
            self.assertFalse(snap_late_a["applied"])
            self.assertFalse(
                snap_late_a["policyEnabled"],
                "Late-arriving POST A (seq=1 < seq=2) must not overwrite newer POST B",
            )
            self.assertFalse(
                json.loads((state_dir / "config.json").read_text(encoding="utf-8"))[
                    "upsAutoShutdown"
                ]
            )

            # Next newer request (seq=3) applies normally
            snap_c = ups.set_policy(True, client_id="client-1", client_seq=3)
            self.assertTrue(snap_c["applied"])
            self.assertTrue(snap_c["policyEnabled"])
            self.assertTrue(
                json.loads((state_dir / "config.json").read_text(encoding="utf-8"))[
                    "upsAutoShutdown"
                ]
            )

            # Remounted client instance (client-2) starting at client_seq=1 applies cleanly
            snap_remount = ups.set_policy(False, client_id="client-2", client_seq=1)
            self.assertTrue(snap_remount["applied"])
            self.assertFalse(snap_remount["policyEnabled"])
            self.assertFalse(
                json.loads((state_dir / "config.json").read_text(encoding="utf-8"))[
                    "upsAutoShutdown"
                ]
            )

    def test_read_sensors_includes_ids_and_summary_counts_and_rejects_empty_account_header(self) -> None:
        import threading
        import urllib.error
        import urllib.request

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            sys_root = work / "sys"
            hw = sys_root / "class" / "hwmon" / "hwmon0"
            hw.mkdir(parents=True)
            (hw / "name").write_text("coretemp\n", encoding="utf-8")
            (hw / "temp1_label").write_text("Package id 0\n", encoding="utf-8")
            (hw / "temp1_input").write_text("42000\n", encoding="utf-8")
            (hw / "fan1_label").write_text("Chassis Fan\n", encoding="utf-8")
            (hw / "fan1_input").write_text("1250\n", encoding="utf-8")
            tz = sys_root / "class" / "thermal" / "thermal_zone0"
            tz.mkdir(parents=True)
            (tz / "type").write_text("acpitz\n", encoding="utf-8")
            (tz / "temp").write_text("50000\n", encoding="utf-8")

            sensors = dm.read_sensors(sys_root)
            self.assertEqual(sensors["temperatures"][0]["id"], "hwmon0:temp1")
            self.assertEqual(sensors["temperatures"][1]["id"], "thermal_zone0")
            self.assertEqual(sensors["fans"][0]["id"], "hwmon0:fan1")
            self.assertEqual(sensors["summary"]["maxCelsius"], 50.0)
            self.assertEqual(sensors["summary"]["avgCelsius"], 46.0)
            self.assertEqual(sensors["summary"]["tempCount"], 2)
            self.assertEqual(sensors["summary"]["fanCount"], 1)

            empty_sensors = dm.read_sensors(work / "empty-sys")
            self.assertEqual(
                empty_sensors["summary"],
                {
                    "maxCelsius": None,
                    "avgCelsius": None,
                    "tempCount": 0,
                    "fanCount": 0,
                    "sensorLabel": None,
                    "sensorSource": None,
                    "chip": None,
                },
            )

            # Empty X-Xiaomi-Authenticated-User MUST fail closed even with valid mTLS + require_account_header=False
            dm_backend = dm.DeviceMonitorBackend(
                state_dir=work / "dm-state",
                pool_mount=work / "pool0",
                cmd_runner=lambda cmd, timeout=5.0: (1, "", ""),
            )
            ui_dir = work / "dm-ui"
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text("<html>dm</html>", encoding="utf-8")
            srv = dm.DeviceManagerHTTPServer(
                ("127.0.0.1", 0),
                backend=dm_backend,
                ui_dir=ui_dir,
                dev=False,
                user_id="u10001",
                trusted_proxy=True,
                proxy_token="dm-proxy-tok",
                require_account_header=False,
            )
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{srv.server_address[1]}/plugin/10001/devicemanager"
                req = urllib.request.Request(
                    f"{base}/api/live",
                    headers={
                        "X-Xiaomi-Proxy-Token": "dm-proxy-tok",
                        "X-Xiaomi-Client-Verify": "SUCCESS",
                        "X-Xiaomi-Client-DN": "CN=nas.10001.client",
                        "X-Xiaomi-Authenticated-User": "",
                    },
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req, timeout=5)
                self.assertEqual(ctx.exception.code, 403)
                ctx.exception.close()
            finally:
                srv.shutdown()
                srv.server_close()

    def test_post_origin_empty_host_cookie_error_malformed_url_and_fail_closed_session_key(self) -> None:
        import http.client
        import socket
        import threading
        import urllib.request

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            ui_dir = work / "dm-ui"
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text(
                '<meta name="csrf-token" content="__CSRF_TOKEN__"><meta name="session-token" content="__SESSION_TOKEN__">',
                encoding="utf-8",
            )

            # 1. health_only=True skips loading/creating session.key
            health_state = work / "health-state"
            health_backend = dm.DeviceMonitorBackend(
                state_dir=health_state,
                pool_mount=work / "pool0",
                cmd_runner=lambda cmd, timeout=5.0: (1, "", ""),
            )
            health_srv = dm.DeviceManagerHTTPServer(
                ("127.0.0.1", 0),
                backend=health_backend,
                ui_dir=ui_dir,
                dev=False,
                health_only=True,
            )
            try:
                self.assertEqual(health_srv.secret_key, b"")
                self.assertFalse((health_state / "session.key").exists())
            finally:
                health_srv.server_close()

            # 2. _load_or_create_secret fails closed on truncated/corrupted or symlinked session.key
            corrupt_key = work / "corrupt.key"
            corrupt_key.write_bytes(b"too-short")
            with self.assertRaises(OSError):
                dm.DeviceManagerHTTPServer._load_or_create_secret(corrupt_key)

            real_key = work / "real.key"
            real_key.write_bytes(b"k" * 32)
            sym_key = work / "sym.key"
            can_symlink = True
            try:
                sym_key.symlink_to(real_key)
            except OSError:
                can_symlink = False
            if can_symlink:
                with self.assertRaises(OSError):
                    dm.DeviceManagerHTTPServer._load_or_create_secret(sym_key)

            # 3. HTTP boundary checks: POST Origin / empty Host, CookieError, INVALID_URL, and %00 static path
            dm_backend = dm.DeviceMonitorBackend(
                state_dir=work / "dm-state",
                pool_mount=work / "pool0",
                cmd_runner=lambda cmd, timeout=5.0: (1, "", ""),
            )
            srv = dm.DeviceManagerHTTPServer(
                ("127.0.0.1", 0),
                backend=dm_backend,
                ui_dir=ui_dir,
                dev=False,
                user_id="u10001",
                trusted_proxy=True,
            )
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                port = srv.server_address[1]
                mtls_hdrs = {
                    "X-Xiaomi-Client-Verify": "SUCCESS",
                    "X-Xiaomi-Client-DN": "CN=nas.10001.client",
                }
                with urllib.request.urlopen(
                    urllib.request.Request(f"http://127.0.0.1:{port}/plugin/10001/devicemanager/index.html", headers=mtls_hdrs),
                    timeout=5,
                ) as resp_idx:
                    html = resp_idx.read().decode("utf-8")
                csrf_tok = html.split('name="csrf-token" content="')[1].split('"')[0]
                sess_tok = html.split('name="session-token" content="')[1].split('"')[0]

                # Malformed URL on GET & POST -> 400 INVALID_URL
                for method in ("GET", "POST"):
                    req_lines = [
                        f"{method} http://[::1/bad HTTP/1.1",
                        f"Host: 127.0.0.1:{port}",
                        "Connection: close",
                    ]
                    body_bytes = b"{}" if method == "POST" else b""
                    if method == "POST":
                        req_lines.append(f"Content-Length: {len(body_bytes)}")
                    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                        sock.sendall(("\r\n".join(req_lines) + "\r\n\r\n").encode("ascii") + body_bytes)
                        r_url = http.client.HTTPResponse(sock)
                        r_url.begin()
                        self.assertEqual(r_url.status, 400)
                        self.assertEqual(json.loads(r_url.read().decode("utf-8"))["errorCode"], "INVALID_URL")

                # %00 in static path -> 404
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request(
                        "GET",
                        "/plugin/10001/devicemanager/assets%00.js",
                        headers={**mtls_hdrs, "X-DeviceManager-Session": sess_tok},
                    )
                    r_null = conn.getresponse()
                    self.assertEqual(r_null.status, 404)
                    r_null.read()
                finally:
                    conn.close()

                # CookieError on malformed Cookie -> 401 cleanly
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request(
                        "GET",
                        "/plugin/10001/devicemanager/api/live",
                        headers={"Cookie": "bad=1; $Port"},
                    )
                    r_cook = conn.getresponse()
                    self.assertEqual(r_cook.status, 401)
                    r_cook.read()
                finally:
                    conn.close()

                # POST Origin mismatch / malformed Origin / empty Host -> 403 CROSS_ORIGIN_DENIED
                payload = json.dumps({"enabled": False}).encode("utf-8")
                for bad_origin, hdr_host, sec_site in (
                    ("https://evil.example", f"127.0.0.1:{port}", ""),
                    ("javascript:alert(1)", f"127.0.0.1:{port}", ""),
                    (f"http://127.0.0.1:{port}", f"127.0.0.1:{port}", "cross-site"),
                    ("http://[::1", f"127.0.0.1:{port}", ""),
                    (f"http://127.0.0.1:{port}", "", ""),
                ):
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    try:
                        conn.putrequest("POST", "/plugin/10001/devicemanager/api/ups/policy", skip_host=True)
                        conn.putheader("Host", hdr_host)
                        conn.putheader("Origin", bad_origin)
                        if sec_site:
                            conn.putheader("Sec-Fetch-Site", sec_site)
                        conn.putheader("Content-Type", "application/json")
                        conn.putheader("Content-Length", str(len(payload)))
                        conn.putheader("X-DeviceManager-Session", sess_tok)
                        conn.putheader("X-CSRF-Token", csrf_tok)
                        for hk, hv in mtls_hdrs.items():
                            conn.putheader(hk, hv)
                        conn.endheaders(payload)
                        r_orig = conn.getresponse()
                        self.assertEqual(r_orig.status, 403)
                        self.assertEqual(json.loads(r_orig.read().decode("utf-8"))["errorCode"], "CROSS_ORIGIN_DENIED")
                    finally:
                        conn.close()

                # app_proxy allows Electron file:// and null + Sec-Fetch-Site: cross-site when CSRF is valid,
                # and still blocks invalid CSRF!
                for app_origin in ("file://", "null"):
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    try:
                        conn.request(
                            "POST",
                            "/plugin/10001/devicemanager/api/ups/policy",
                            body=payload,
                            headers={
                                **mtls_hdrs,
                                "Host": f"127.0.0.1:{port}",
                                "Origin": app_origin,
                                "Sec-Fetch-Site": "cross-site",
                                "Content-Type": "application/json",
                                "X-DeviceManager-Session": sess_tok,
                                "X-CSRF-Token": csrf_tok,
                            },
                        )
                        r_ok = conn.getresponse()
                        self.assertEqual(r_ok.status, 200)
                        self.assertTrue(json.loads(r_ok.read().decode("utf-8"))["ok"])

                        conn.request(
                            "POST",
                            "/plugin/10001/devicemanager/api/ups/policy",
                            body=payload,
                            headers={
                                **mtls_hdrs,
                                "Host": f"127.0.0.1:{port}",
                                "Origin": app_origin,
                                "Sec-Fetch-Site": "cross-site",
                                "Content-Type": "application/json",
                                "X-DeviceManager-Session": sess_tok,
                                "X-CSRF-Token": "wrong-csrf",
                            },
                        )
                        r_csrf = conn.getresponse()
                        r_csrf.read()
                        self.assertEqual(r_csrf.status, 403)
                    finally:
                        conn.close()
            finally:
                srv.shutdown()
                srv.server_close()

            # lan_panel channel MUST reject file://, null, and Sec-Fetch-Site: cross-site
            lan_srv = dm.DeviceManagerHTTPServer(
                ("127.0.0.1", 0),
                backend=dm_backend,
                ui_dir=ui_dir,
                dev=False,
                user_id="u10001",
                trusted_proxy=True,
                cgi_proxy_token="dm-lan-panel-proxy-secret-2026",
            )
            t_lan = threading.Thread(target=lan_srv.serve_forever, daemon=True)
            t_lan.start()
            try:
                lport = lan_srv.server_address[1]
                lan_hdrs = {
                    "X-Xiaomi-Authenticated-User": "u10001",
                    "X-Xiaomi-LAN-Proxy-Token": "dm-lan-panel-proxy-secret-2026",
                }
                with urllib.request.urlopen(
                    urllib.request.Request(
                        f"http://127.0.0.1:{lport}/plugin/10001/devicemanager/index.html",
                        headers=lan_hdrs,
                    ),
                    timeout=5,
                ) as r_lidx:
                    lhtml = r_lidx.read().decode("utf-8")
                l_csrf = lhtml.split('name="csrf-token" content="')[1].split('"')[0]
                l_sess = lhtml.split('name="session-token" content="')[1].split('"')[0]
                payload = json.dumps({"enabled": False}).encode("utf-8")
                for lan_origin, lan_sec in (("file://", "cross-site"), ("null", ""), (f"http://127.0.0.1:{lport}", "cross-site")):
                    conn_l = http.client.HTTPConnection("127.0.0.1", lport, timeout=5)
                    try:
                        conn_l.request(
                            "POST",
                            "/plugin/10001/devicemanager/api/ups/policy",
                            body=payload,
                            headers={
                                **lan_hdrs,
                                "Host": f"127.0.0.1:{lport}",
                                "Origin": lan_origin,
                                **({"Sec-Fetch-Site": lan_sec} if lan_sec else {}),
                                "Content-Type": "application/json",
                                "X-DeviceManager-Session": l_sess,
                                "X-CSRF-Token": l_csrf,
                            },
                        )
                        r_lbad = conn_l.getresponse()
                        self.assertEqual(r_lbad.status, 403)
                        self.assertEqual(json.loads(r_lbad.read().decode("utf-8"))["errorCode"], "CROSS_ORIGIN_DENIED")
                    finally:
                        conn_l.close()
            finally:
                lan_srv.shutdown()
                lan_srv.server_close()

    def test_round3_collect_docker_comma_separated_names_and_stats_lookup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pool0").mkdir(parents=True)

            def fake_cmd(cmd: list[str], _timeout: float = 5.0) -> tuple[int, str, str]:
                if cmd[1:3] == ["ps", "-a"]:
                    rows = [
                        json.dumps(
                            {
                                "ID": "c-miot",
                                "Names": "/helper,/miot_central",
                                "Image": "registry.mi.com/nas/miot-central:latest",
                                "State": "running",
                                "Status": "Up 1 hour",
                                "Ports": "",
                                "RunningFor": "1 hour ago",
                            }
                        ),
                        json.dumps(
                            {
                                "ID": "c-user",
                                "Names": "/jellyfin",
                                "Image": "jellyfin/jellyfin:latest",
                                "State": "running",
                                "Status": "Up 2 hours",
                                "Ports": "8096",
                                "RunningFor": "2 hours ago",
                            }
                        ),
                    ]
                    return 0, "\n".join(rows) + "\n", ""
                if cmd[1] == "stats":
                    rows = [
                        json.dumps({"Name": "miot_central", "CPUPerc": "2.4%", "MemPerc": "1.0%", "MemUsage": "40MiB / 4GiB", "NetIO": "1B / 1B", "BlockIO": "0B / 0B", "PIDs": "12"}),
                        json.dumps({"Name": "jellyfin", "CPUPerc": "9.0%", "MemPerc": "5.0%", "MemUsage": "200MiB / 4GiB", "NetIO": "2B / 2B", "BlockIO": "0B / 0B", "PIDs": "24"}),
                    ]
                    return 0, "\n".join(rows) + "\n", ""
                if cmd[1] == "version":
                    return 0, "27.0.0\n", ""
                return 1, "", ""

            backend = dm.DeviceMonitorBackend(
                state_dir=root / "dm-r3-state",
                pool_mount=root / "pool0",
                cmd_runner=fake_cmd,
            )
            docker = backend.collect_docker()
            self.assertTrue(docker["available"])
            miot = next(c for c in docker["containers"] if c["id"] == "c-miot")
            self.assertTrue(miot["system"])
            self.assertEqual(miot["stats"]["cpuPercent"], "2.4%")
            jelly = next(c for c in docker["containers"] if c["id"] == "c-user")
            self.assertFalse(jelly["system"])
            self.assertEqual(jelly["stats"]["cpuPercent"], "9.0%")

    def test_devicemanager_proxy_token_binding_blocks_spoofed_account_header_and_allows_direct_mtls(self) -> None:
        import threading
        import urllib.error
        import urllib.request

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            ui_dir = work / "dm-ui"
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text("<html>__CSRF_TOKEN__ __SESSION_TOKEN__</html>", encoding="utf-8")
            dm_backend = dm.DeviceMonitorBackend(
                state_dir=work / "dm-auth-state",
                pool_mount=work / "pool0",
                cmd_runner=lambda cmd, timeout=5.0: (1, "", ""),
            )

            # 1. With proxy_token=None & require_account_header=True, forged X-Xiaomi-Authenticated-User is rejected (403)
            #    while direct mTLS without account header succeeds (200).
            srv_no_tok = dm.DeviceManagerHTTPServer(
                ("127.0.0.1", 0),
                backend=dm_backend,
                ui_dir=ui_dir,
                dev=False,
                user_id="u10001",
                trusted_proxy=True,
                proxy_token=None,
                require_account_header=True,
            )
            t1 = threading.Thread(target=srv_no_tok.serve_forever, daemon=True)
            t1.start()
            try:
                base1 = f"http://127.0.0.1:{srv_no_tok.server_address[1]}/plugin/10001/devicemanager"
                for bad_hdrs in (
                    {"X-Xiaomi-Authenticated-User": "u10001", "X-Xiaomi-Client-Verify": "NONE"},
                    {"X-Xiaomi-Authenticated-User": "u10001"},
                ):
                    with self.assertRaises(urllib.error.HTTPError) as ctx_forged:
                        urllib.request.urlopen(urllib.request.Request(f"{base1}/index.html", headers=bad_hdrs), timeout=5)
                    self.assertEqual(ctx_forged.exception.code, 403)
                    ctx_forged.exception.close()

                with urllib.request.urlopen(
                    urllib.request.Request(
                        f"{base1}/index.html",
                        headers={"X-Xiaomi-Client-Verify": "SUCCESS", "X-Xiaomi-Client-DN": "CN=nas.10001.client"},
                    ),
                    timeout=5,
                ) as r_mtls:
                    self.assertEqual(r_mtls.status, 200)
                    csrf_tok, sess_tok = r_mtls.read().decode("utf-8").replace("<html>", "").replace("</html>", "").split(" ", 1)
                self.assertTrue(csrf_tok and sess_tok)
                with urllib.request.urlopen(
                    urllib.request.Request(
                        f"{base1}/api/live",
                        headers={
                            "X-Xiaomi-Client-Verify": "SUCCESS",
                            "X-Xiaomi-Client-DN": "CN=nas.10001.client",
                            "X-DeviceManager-Session": sess_tok,
                        },
                    ),
                    timeout=5,
                ) as r_live:
                    self.assertEqual(r_live.status, 200)
            finally:
                srv_no_tok.shutdown()
                srv_no_tok.server_close()

            # 2. With cgi_proxy_token configured & proxy_token=None (Unix dual-channel semantics):
            #    wrong/missing X-Xiaomi-Proxy-Token -> 403; valid token + account -> 200; direct mTLS -> 200.
            srv_tok = dm.DeviceManagerHTTPServer(
                ("127.0.0.1", 0),
                backend=dm_backend,
                ui_dir=ui_dir,
                dev=False,
                user_id="u10001",
                trusted_proxy=True,
                proxy_token=None,
                cgi_proxy_token="dm-gw-secret-token-2026",
                require_account_header=True,
            )
            t2 = threading.Thread(target=srv_tok.serve_forever, daemon=True)
            t2.start()
            try:
                base2 = f"http://127.0.0.1:{srv_tok.server_address[1]}/plugin/10001/devicemanager"
                for bad_hdrs in (
                    {"X-Xiaomi-Authenticated-User": "u10001"},
                    {"X-Xiaomi-Authenticated-User": "u10001", "X-Xiaomi-Proxy-Token": "wrong"},
                    {"X-Xiaomi-Authenticated-User": "u10002", "X-Xiaomi-Proxy-Token": "dm-gw-secret-token-2026"},
                ):
                    with self.assertRaises(urllib.error.HTTPError) as ctx_bad:
                        urllib.request.urlopen(urllib.request.Request(f"{base2}/index.html", headers=bad_hdrs), timeout=5)
                    self.assertEqual(ctx_bad.exception.code, 403)
                    ctx_bad.exception.close()

                with urllib.request.urlopen(
                    urllib.request.Request(
                        f"{base2}/index.html",
                        headers={
                            "X-Xiaomi-Authenticated-User": "u10001",
                            "X-Xiaomi-Proxy-Token": "dm-gw-secret-token-2026",
                        },
                    ),
                    timeout=5,
                ) as r_cgi:
                    self.assertEqual(r_cgi.status, 200)

                with urllib.request.urlopen(
                    urllib.request.Request(
                        f"{base2}/index.html",
                        headers={"X-Xiaomi-Client-Verify": "SUCCESS", "X-Xiaomi-Client-DN": "CN=nas.10001.client"},
                    ),
                    timeout=5,
                ) as r_direct:
                    self.assertEqual(r_direct.status, 200)

                with self.assertRaises(urllib.error.HTTPError) as ctx_none_unauth:
                    urllib.request.urlopen(
                        urllib.request.Request(
                            f"{base2}/index.html",
                            headers={"X-Xiaomi-Client-Verify": "NONE"},
                        ),
                        timeout=5,
                    )
                self.assertEqual(ctx_none_unauth.exception.code, 401)
                ctx_none_unauth.exception.close()

                with urllib.request.urlopen(
                    urllib.request.Request(
                        f"{base2}/index.html",
                        headers={
                            "X-Xiaomi-Authenticated-User": "u10001",
                            "X-Xiaomi-Proxy-Token": "dm-gw-secret-token-2026",
                            "X-Xiaomi-Client-Verify": "NONE",
                        },
                    ),
                    timeout=5,
                ) as r_gw_none:
                    self.assertEqual(r_gw_none.status, 200)

                for bad_none_hdrs in (
                    {"X-Xiaomi-Client-Verify": "FAILED:expired"},
                    {"X-Xiaomi-Client-Verify": "NONE", "X-Xiaomi-Client-DN": "CN=nas.10001.client"},
                ):
                    with self.assertRaises(urllib.error.HTTPError) as ctx_bad_none:
                        urllib.request.urlopen(
                            urllib.request.Request(f"{base2}/index.html", headers=bad_none_hdrs),
                            timeout=5,
                        )
                    self.assertEqual(ctx_bad_none.exception.code, 403)
                    ctx_bad_none.exception.close()
            finally:
                srv_tok.shutdown()
                srv_tok.server_close()

            # 3. With TCP channel proxy_token configured, omitting X-Xiaomi-Proxy-Token MUST reject forged mTLS with 403
            srv_tcp_tok = dm.DeviceManagerHTTPServer(
                ("127.0.0.1", 0),
                backend=dm_backend,
                ui_dir=ui_dir,
                dev=False,
                user_id="u10001",
                trusted_proxy=True,
                proxy_token="dm-tcp-channel-token-2026",
            )
            t3 = threading.Thread(target=srv_tcp_tok.serve_forever, daemon=True)
            t3.start()
            try:
                base3 = f"http://127.0.0.1:{srv_tcp_tok.server_address[1]}/plugin/10001/devicemanager"
                with self.assertRaises(urllib.error.HTTPError) as ctx_omit:
                    urllib.request.urlopen(
                        urllib.request.Request(
                            f"{base3}/index.html",
                            headers={"X-Xiaomi-Client-Verify": "SUCCESS", "X-Xiaomi-Client-DN": "CN=nas.10001.client"},
                        ),
                        timeout=5,
                    )
                self.assertEqual(ctx_omit.exception.code, 403)
                ctx_omit.exception.close()

                with urllib.request.urlopen(
                    urllib.request.Request(
                        f"{base3}/index.html",
                        headers={
                            "X-Xiaomi-Proxy-Token": "dm-tcp-channel-token-2026",
                            "X-Xiaomi-Client-Verify": "SUCCESS",
                            "X-Xiaomi-Client-DN": "CN=nas.10001.client",
                        },
                    ),
                    timeout=5,
                ) as r_tcp_ok:
                    self.assertEqual(r_tcp_ok.status, 200)
            finally:
                srv_tcp_tok.shutdown()
                srv_tcp_tok.server_close()

    def test_devicemanager_non_trailing_slash_redirects_and_static_mime_fallbacks(self) -> None:
        import http.client
        import threading
        from urllib.parse import urlparse

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ui_dir = root / "ui"
            (ui_dir / "assets").mkdir(parents=True)
            (ui_dir / "index.html").write_text("<html>__CSRF_TOKEN__ __SESSION_TOKEN__</html>", encoding="utf-8")
            (ui_dir / "assets" / "devicemanager.js").write_text("console.log('ok');", encoding="utf-8")
            (ui_dir / "assets" / "extra.mjs").write_text("export const ok = true;", encoding="utf-8")
            (ui_dir / "styles.css").write_text("body { color: #111; }", encoding="utf-8")
            (ui_dir / "icon.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'/>", encoding="utf-8")

            backend = dm.DeviceMonitorBackend(state_dir=root / "state", pool_mount=root / "pool")
            srv = dm.DeviceManagerHTTPServer(
                ("127.0.0.1", 0),
                backend=backend,
                ui_dir=ui_dir,
                dev=False,
                user_id="u10001",
                trusted_proxy=True,
                proxy_token="dm-redirect-tok",
                require_account_header=True,
            )
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                host, port = srv.server_address
                # 1. Non-trailing-slash entry returns 302 Location preserving query string
                conn = http.client.HTTPConnection(host, port, timeout=5)
                try:
                    conn.request(
                        "GET",
                        "/plugin/10001/devicemanager?tab=ups",
                        headers={
                            "X-Xiaomi-Proxy-Token": "dm-redirect-tok",
                            "X-Xiaomi-Authenticated-User": "u10001",
                        },
                    )
                    resp = conn.getresponse()
                    body = resp.read()
                    self.assertEqual(resp.status, 302)
                    self.assertEqual(resp.getheader("Location"), "/plugin/10001/devicemanager/?tab=ups")
                    self.assertEqual(body, b"")

                    # Conflicting identity on non-trailing-slash entry fails closed with 403
                    conn.request(
                        "GET",
                        "/plugin/10001/devicemanager",
                        headers={
                            "X-Xiaomi-Proxy-Token": "dm-redirect-tok",
                            "X-Xiaomi-Authenticated-User": "u10002",
                        },
                    )
                    resp_forbid = conn.getresponse()
                    resp_forbid.read()
                    self.assertEqual(resp_forbid.status, 403)
                finally:
                    conn.close()

                # 2. Static .js / .mjs / .css / .svg keep explicit MIME under nosniff even if mimetypes returns None
                with patch.object(dm.mimetypes, "guess_type", return_value=(None, None)):
                    conn2 = http.client.HTTPConnection(host, port, timeout=5)
                    try:
                        for rel, expected_mime in (
                            ("/assets/devicemanager.js", "application/javascript; charset=utf-8"),
                            ("/assets/extra.mjs", "application/javascript; charset=utf-8"),
                            ("/styles.css", "text/css; charset=utf-8"),
                            ("/icon.svg", "image/svg+xml"),
                        ):
                            conn2.request("GET", f"/plugin/10001/devicemanager{rel}")
                            r_static = conn2.getresponse()
                            r_static.read()
                            self.assertEqual(r_static.status, 200, msg=rel)
                            self.assertEqual(r_static.getheader("Content-Type"), expected_mime, msg=rel)
                            self.assertEqual(r_static.getheader("X-Content-Type-Options"), "nosniff", msg=rel)
                    finally:
                        conn2.close()
            finally:
                srv.shutdown()
                srv.server_close()

    def test_parse_meminfo_swap_and_optional_env_native_access_without_file(self) -> None:
        mem = dm.parse_meminfo(
            "MemTotal:        8000000 kB\n"
            "MemAvailable:    6000000 kB\n"
            "Cached:           500000 kB\n"
            "SwapTotal:       2000000 kB\n"
            "SwapFree:        1500000 kB\n"
        )
        self.assertTrue(mem["available"])
        self.assertEqual(mem["availBytes"], mem["availableBytes"])
        self.assertEqual(mem["cachedBytes"], 500000 * 1024)
        self.assertEqual(mem["swapTotalBytes"], 2000000 * 1024)
        self.assertEqual(mem["swapUsedBytes"], 500000 * 1024)
        self.assertEqual(mem["swapPercent"], 25.0)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ui_dir = root / "ui"
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text("<html></html>", encoding="utf-8")
            captured: list[dm.DeviceManagerHTTPServer] = []

            class CapturingDM(dm.DeviceManagerHTTPServer):
                def serve_forever(self, poll_interval: float = 0.5) -> None:
                    captured.append(self)
                    raise KeyboardInterrupt

            missing_na = root / "nonexistent-native-access.json"
            with (
                patch.dict("os.environ", {"NATIVE_ACCESS_FILE": str(missing_na)}, clear=False),
                patch.object(dm, "DeviceManagerHTTPServer", CapturingDM),
            ):
                rc = dm.main([
                    "--host", "127.0.0.1",
                    "--port", "0",
                    "--unix-socket", "",
                    "--user-id", "u10001",
                    "--ui-dir", str(ui_dir),
                    "--state-dir", str(root / "state"),
                    "--pool-mount", str(root / "pool0"),
                ])
            self.assertEqual(rc, 0)
            self.assertEqual(len(captured), 1)
            self.assertFalse(captured[0].require_account_header)
            captured[0].server_close()

    def test_round2_audit_ups_and_history_reject_symlinks_bad_utf8_and_nan_boottime(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "dm-r2-state"
            state_dir.mkdir(parents=True)

            # Bad UTF-8 bytes in config.json & history.json MUST not crash initialization
            (state_dir / "config.json").write_bytes(b"\xff\xfeinvalid")
            (state_dir / "history.json").write_bytes(b"\xff\xfeinvalid")
            backend = dm.DeviceMonitorBackend(
                state_dir=state_dir,
                pool_mount=root / "pool0",
                cmd_runner=lambda cmd, timeout=5.0: (1, "", ""),
                boot_id_reader=lambda: "boot-r2",
            )
            self.assertFalse(backend.ups._policy_enabled)
            self.assertEqual(backend._history, [])

            # NaN started_boottime in ups-timer.json MUST be discarded cleanly instead of crashing _format_snapshot_locked
            (state_dir / "config.json").write_text(json.dumps({"upsAutoShutdown": True}), encoding="utf-8")
            (state_dir / "ups-timer.json").write_text(
                '{"boot_id":"boot-r2","started_boottime":NaN,"started_at":1000}',
                encoding="utf-8",
            )
            ups = dm.UpsMonitor(
                state_dir=state_dir,
                cmd_runner=lambda cmd, timeout=5.0: (0, "UPS", "") if "state" in cmd else (0, "OK", ""),
                clock=lambda: 200.0,
                boot_id_reader=lambda: "boot-r2",
            )
            self.assertIsNone(ups._started_boottime)
            self.assertFalse((state_dir / "ups-timer.json").exists())
            snap = ups.snapshot()
            self.assertFalse(snap["timer"]["active"])

            # Symlinked config.json / history.json / ups-timer.json are safely ignored (O_NOFOLLOW)
            outside = root / "outside.txt"
            outside.write_text('{"upsAutoShutdown": true}', encoding="utf-8")
            sym_state = root / "dm-r2-sym"
            sym_state.mkdir()
            try:
                (sym_state / "config.json").symlink_to(outside)
                (sym_state / "history.json").symlink_to(outside)
                can_symlink = True
            except OSError:
                can_symlink = False
            if can_symlink:
                b_sym = dm.DeviceMonitorBackend(
                    state_dir=sym_state,
                    pool_mount=root / "pool0",
                    cmd_runner=lambda cmd, timeout=5.0: (1, "", ""),
                    boot_id_reader=lambda: "boot-r2",
                )
                self.assertFalse(b_sym.ups._policy_enabled)
                self.assertEqual(b_sym._history, [])

    def test_round1_audit_dm_long_atomic_write_ups_clientid_and_http_guards(self) -> None:
        import http.client
        import re
        import socket
        import threading
        import urllib.error
        import urllib.request

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1. _atomic_write_bytes bounds temporary filename <= 255 bytes
            long_target = root / ("x" * 245 + ".json")
            dm._atomic_write_bytes(long_target, b'{"ok":true}\n', mode=0o600)
            self.assertEqual(long_target.read_bytes(), b'{"ok":true}\n')

            # 2. _extract_cookie_value rejects semicolons and control characters
            self.assertIsNone(dm._extract_cookie_value("xiaomi_devicemanager_session=abc\x00def", "xiaomi_devicemanager_session"))
            self.assertIsNone(dm._extract_cookie_value('xiaomi_devicemanager_session="abc;evil"', "xiaomi_devicemanager_session"))

            # 3. sample_live_snapshot acquires _snapshot_lock before calling clock()
            lock_during_clock: list[bool] = []
            state_dir = root / "dm-lock-state"
            state_dir.mkdir()
            b_lock = dm.DeviceMonitorBackend(
                state_dir=state_dir,
                pool_mount=root / "pool0",
                cmd_runner=lambda cmd, timeout=5.0: (1, "", ""),
                clock=lambda: (lock_during_clock.append(b_lock._snapshot_lock.locked()) or 100.0),
                boot_id_reader=lambda: "boot-r1",
            )
            lock_during_clock.clear()
            b_lock.sample_live_snapshot()
            self.assertTrue(lock_during_clock and all(lock_during_clock))

            # 4. DeviceManagerRequestHandler: whitespace clientId falls back to session token,
            #    control-char path returns 400 INVALID_URL, and unexpected RuntimeError returns JSON 500.
            ui_dir = root / "dm-ui"
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text("<html>__CSRF_TOKEN__ __SESSION_TOKEN__</html>", encoding="utf-8")
            srv = dm.DeviceManagerHTTPServer(
                ("127.0.0.1", 0),
                backend=b_lock,
                ui_dir=ui_dir,
                user_id="u10001",
                dev=True,
            )
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                port = srv.server_address[1]
                base = f"http://127.0.0.1:{port}/plugin/10001/devicemanager"
                with urllib.request.urlopen(f"{base}/index.html", timeout=5) as r_idx:
                    html = r_idx.read().decode("utf-8")
                csrf = re.search(r"<html>([^ ]+) ([^<]+)</html>", html).group(1)  # type: ignore[union-attr]
                sess = re.search(r"<html>([^ ]+) ([^<]+)</html>", html).group(2)  # type: ignore[union-attr]

                with patch.object(b_lock.ups, "set_policy", return_value={"applied": True, "policyEnabled": True}) as ups_spy:
                    with urllib.request.urlopen(
                        urllib.request.Request(
                            f"{base}/api/ups/policy",
                            data=json.dumps({"enabled": True, "clientId": "   ", "clientSeq": 1}).encode("utf-8"),
                            headers={
                                "Content-Type": "application/json",
                                "X-DeviceManager-Session": sess,
                                "X-CSRF-Token": csrf,
                            },
                            method="POST",
                        ),
                        timeout=5,
                    ) as r_pol:
                        self.assertTrue(json.loads(r_pol.read().decode("utf-8"))["ok"])
                    self.assertEqual(ups_spy.call_args.kwargs["client_id"], sess)

                with socket.create_connection(("127.0.0.1", port), timeout=3.0) as s_bad:
                    s_bad.sendall(f"GET /plugin/10001/devicemanager\x7f HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode("latin-1"))
                    r_bad = http.client.HTTPResponse(s_bad)
                    r_bad.begin()
                    self.assertEqual(r_bad.status, 400)
                    self.assertEqual(json.loads(r_bad.read().decode("utf-8"))["errorCode"], "INVALID_URL")

                with patch.object(b_lock, "get_live_snapshot", side_effect=RuntimeError("boom")):
                    with self.assertRaises(urllib.error.HTTPError) as ctx_500:
                        urllib.request.urlopen(
                            urllib.request.Request(f"{base}/api/live", headers={"X-DeviceManager-Session": sess}),
                            timeout=5,
                        )
                    self.assertEqual(ctx_500.exception.code, 500)
                    self.assertEqual(json.loads(ctx_500.exception.read().decode("utf-8"))["errorCode"], "INTERNAL_ERROR")
                    ctx_500.exception.close()
            finally:
                srv.shutdown()
                srv.server_close()

            # 5. dm.prepare_unix_socket_path rejects symlinked sock_dir (even in RUNTIME_DIRECTORY) before chmod/chown
            import os as _os
            import stat as _stat

            victim_dir = root / "dm-sock-target"
            victim_dir.mkdir()
            if _os.name != "nt":
                _os.chmod(victim_dir, 0o755)
            sym_sock_dir = root / "dm-sock-symlink"
            try:
                sym_sock_dir.symlink_to(victim_dir, target_is_directory=True)
                can_sym_sock = True
            except OSError:
                can_sym_sock = False
            if can_sym_sock:
                with (
                    patch.dict("os.environ", {"RUNTIME_DIRECTORY": str(sym_sock_dir)}, clear=False),
                    patch.object(dm.os, "chmod") as dm_chmod_spy,
                ):
                    with self.assertRaises(NotADirectoryError):
                        dm.prepare_unix_socket_path(sym_sock_dir / "http.sock")
                dm_chmod_spy.assert_not_called()
                if _os.name != "nt":
                    self.assertEqual(_stat.S_IMODE(victim_dir.stat().st_mode), 0o755)

    def test_round4_audit_dm_index_bypass_framing_ups_races_and_telemetry_bounds(self) -> None:
        import http.client
        import signal
        import socket
        import threading

        # 1. RDN-aware is_authorized_admin_dn & telemetry NaN/Inf/sysfs resilience
        self.assertTrue(dm.is_authorized_admin_dn("CN=nas.10001.client,OU=owner", "u10001"))
        self.assertFalse(dm.is_authorized_admin_dn("CN=nas.10001.client,CN=evil", "u10001"))
        self.assertFalse(dm.is_authorized_admin_dn("CN=nas.10001.client,OU=g\\75est", "u10001"))
        self.assertEqual(dm.parse_loadavg("NaN 1.0 1.0"), {"load1": None, "load5": None, "load15": None})
        self.assertEqual(dm.parse_loadavg("inf 1.0 1.0"), {"load1": None, "load5": None, "load15": None})

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc = root / "proc"
            proc.mkdir()
            (proc / "uptime").write_text("inf 0.0\n", encoding="utf-8")

            # 2. UpsMonitor: LRU eviction preserves active client, confirmation recheck prevents premature poweroff
            clock = FakeClock(boottime=100.0)
            shutdowns: list[float] = []
            ups_ref: list[dm.UpsMonitor] = []

            def race_runner(cmd: list[str], _timeout: float = 5.0) -> tuple[int, str, str]:
                if cmd == ["uci", "-q", "get", "system.ups.state"]:
                    if len(ups_ref) == 1 and clock.boottime >= 400.0 and ups_ref[0]._started_boottime is not None:
                        # Simulate user toggling policy False -> True mid-confirmation!
                        ups_ref[0].set_policy(False)
                        ups_ref[0].set_policy(True)
                    return (0, "UPS\n", "")
                return (0, "GOOD\n", "")

            ups = dm.UpsMonitor(
                state_dir=root / "ups-r4",
                cmd_runner=race_runner,
                clock=clock,
                wall_clock=clock.wall,
                boot_id_reader=lambda: "boot-r4",
                shutdown_executor=lambda: shutdowns.append(clock.boottime),
            )
            ups.set_policy(True)
            for seq in range(1, 66):
                ups.set_policy(True, client_id="active-client" if seq == 1 else f"c-{seq}", client_seq=seq)
            ups.set_policy(True, client_id="active-client", client_seq=2)
            ups.set_policy(True, client_id="c-66", client_seq=1)
            self.assertIn("active-client", ups._client_seqs)
            ups.tick()  # starts timer at t=100
            clock.advance(300.0)
            ups_ref.append(ups)
            ups.tick()
            self.assertEqual(shutdowns, [])

            # 3. collect_drives handles null/bool/NaN fields & singleflight; collect_docker sanitizes stderr
            drive_calls = [0]
            docker_stats_calls = [0]

            def edge_cmd(cmd: list[str], _timeout: float = 5.0) -> tuple[int, str, str]:
                if cmd[0] == "lsblk":
                    drive_calls[0] += 1
                    return (
                        0,
                        json.dumps({
                            "blockdevices": [
                                {"name": "sda", "type": "disk", "size": None, "model": "Test", "serial": "S1"}
                            ]
                        }),
                        "",
                    )
                if "smartctl" in cmd[0]:
                    return (
                        0,
                        json.dumps({
                            "user_capacity": None,
                            "temperature": {"current": True},
                            "nvme_smart_health_information_log": None,
                            "smart_status": None,
                            "power_on_time": None,
                            "rotation_rate": True,
                        }),
                        "",
                    )
                if cmd[1:3] == ["ps", "-a"]:
                    return (1, "", "Cannot connect to /var/run/docker.sock permission denied secret-path")
                if cmd[1] == "stats":
                    docker_stats_calls[0] += 1
                    return (0, "", "")
                return (1, "", "")

            backend = dm.DeviceMonitorBackend(
                state_dir=root / "dm-r4-state",
                proc_root=proc,
                sys_root=root / "sys",
                pool_mount=root / "pool0",
                cmd_runner=edge_cmd,
                clock=clock,
                wall_clock=clock.wall,
                boot_id_reader=lambda: "boot-r4",
                max_history_points=0,
            )
            self.assertIsNone(backend._read_uptime_sec())
            self.assertEqual(backend._history, [])
            backend.record_history_point()
            self.assertEqual(backend._history, [])

            drives = backend.collect_drives()
            self.assertTrue(drives["available"])
            self.assertIsNone(drives["items"][0]["temperatureCelsius"])
            self.assertIsNone(drives["items"][0]["rotationRate"])
            self.assertIsNone(drives["items"][0]["capacityBytes"])
            self.assertEqual(drive_calls[0], 1)

            docker_err = backend.collect_docker()
            self.assertFalse(docker_err["available"])
            self.assertEqual(docker_err["error"], "docker unavailable")
            self.assertNotIn("/var/run/docker.sock", docker_err["error"])

            # 4. index.html bypass + HTTP framing / RecursionError + SIGTERM in dm.main()
            ui_dir = root / "ui"
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text("<html>__CSRF_TOKEN__ __SESSION_TOKEN__</html>", encoding="utf-8")
            srv = dm.DeviceManagerHTTPServer(("127.0.0.1", 0), backend=backend, ui_dir=ui_dir, user_id="u10001", dev=True)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                port = srv.server_address[1]
                for bp in ("/plugin/u10001/devicemanager/%69ndex.html", "/plugin/u10001/devicemanager/./index.html"):
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    try:
                        conn.request("GET", bp)
                        rb = conn.getresponse()
                        self.assertEqual(rb.status, 404, msg=bp)
                        rb.read()
                    finally:
                        conn.close()

                import urllib.request
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/plugin/u10001/devicemanager/index.html", timeout=5) as ri:
                    csrf, sess = ri.read().decode("utf-8").replace("<html>", "").replace("</html>", "").split(" ", 1)

                with socket.create_connection(("127.0.0.1", port), timeout=5) as s_dup:
                    s_dup.sendall(
                        (
                            f"POST /plugin/u10001/devicemanager/api/ups/policy HTTP/1.1\r\n"
                            f"Host: 127.0.0.1:{port}\r\n"
                            f"X-DeviceManager-Session: {sess}\r\n"
                            f"X-CSRF-Token: {csrf}\r\n"
                            f"Transfer-Encoding: chunked\r\nContent-Length: 2\r\n\r\n{{}}"
                        ).encode("ascii")
                    )
                    r_te = http.client.HTTPResponse(s_dup)
                    r_te.begin()
                    self.assertEqual(r_te.status, 400)
                    r_te.read()

                deep_json = ("[" * 1500) + "1" + ("]" * 1500)
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request(
                        "POST",
                        "/plugin/u10001/devicemanager/api/ups/policy",
                        body=deep_json.encode("utf-8"),
                        headers={"Content-Type": "application/json", "X-DeviceManager-Session": sess, "X-CSRF-Token": csrf},
                    )
                    r_rec = conn.getresponse()
                    self.assertEqual(r_rec.status, 400)
                    r_rec.read()
                finally:
                    conn.close()
            finally:
                srv.shutdown()
                srv.server_close()

            if hasattr(signal, "SIGTERM") and threading.current_thread() is threading.main_thread():
                t_sig = threading.Timer(0.2, lambda: signal.raise_signal(signal.SIGTERM))
                t_sig.start()
                try:
                    rc_sig = dm.main([
                        "--host", "127.0.0.1", "--port", "0", "--unix-socket", "",
                        "--user-id", "u10001", "--ui-dir", str(ui_dir),
                        "--state-dir", str(root / "dm-sig-state"), "--pool-mount", str(root / "pool0"),
                    ])
                finally:
                    t_sig.cancel()
                self.assertEqual(rc_sig, 0)



    def test_pr30_audit_dm_version_non_ascii_tokens_and_dual_proxy_tokens(self) -> None:
        import http.client
        import socket
        import threading
        import time

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ui_dir = root / "dm-ui"
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text("__CSRF_TOKEN__ __SESSION_TOKEN__", encoding="utf-8")
            backend = dm.DeviceMonitorBackend(
                state_dir=root / "dm-state",
                pool_mount=root / "pool0",
                cmd_runner=lambda cmd, timeout=5.0: (1, "", ""),
            )
            srv = dm.DeviceManagerHTTPServer(
                ("127.0.0.1", 0),
                backend=backend,
                ui_dir=ui_dir,
                dev=False,
                user_id="u10001",
                admin_users={"u10001"},
                trusted_proxy=True,
                proxy_token="dm-tcp-proxy-token-2026",
                cgi_proxy_token="dm-cgi-proxy-token-2026",
            )
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                port = srv.server_address[1]
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request("GET", "/plugin/10001/devicemanager/healthz")
                    rh = conn.getresponse()
                    hdoc = json.loads(rh.read().decode("utf-8"))
                    self.assertEqual(rh.status, 200)
                    self.assertEqual(hdoc["version"], "1.0.0-hub.6")

                    conn.request(
                        "GET",
                        "/plugin/10001/devicemanager/index.html",
                        headers={
                            "X-Xiaomi-Authenticated-User": "u10001",
                            "X-Xiaomi-Proxy-Token": "dm-cgi-proxy-token-2026",
                        },
                    )
                    ri = conn.getresponse()
                    dm_csrf, dm_sess = ri.read().decode("utf-8").split(" ", 1)
                    self.assertEqual(ri.status, 200)

                    conn.request(
                        "GET",
                        "/plugin/10001/devicemanager/api/live",
                        headers={
                            "X-Xiaomi-Authenticated-User": "u10001",
                            "X-Xiaomi-Proxy-Token": "dm-cgi-proxy-token-2026",
                            "X-DeviceManager-Session": dm_sess,
                        },
                    )
                    rl = conn.getresponse()
                    rl.read()
                    self.assertEqual(rl.status, 200)
                finally:
                    conn.close()

                bad_dm_tok = f"{int(time.time()) + 3600}.u10001.app_proxy.caf\xe9.deadbeef"
                with socket.create_connection(("127.0.0.1", port), timeout=5) as sd:
                    sd.sendall(
                        (
                            f"GET /plugin/10001/devicemanager/index.html HTTP/1.1\r\n"
                            f"Host: 127.0.0.1:{port}\r\n"
                            f"X-DeviceManager-Session: {bad_dm_tok}\r\n\r\n"
                        ).encode("latin-1")
                    )
                    rd = http.client.HTTPResponse(sd)
                    rd.begin()
                    rd.read()
                    self.assertEqual(rd.status, 401)

                with socket.create_connection(("127.0.0.1", port), timeout=5) as sc:
                    sc.sendall(
                        (
                            f"POST /plugin/10001/devicemanager/api/ups/policy HTTP/1.1\r\n"
                            f"Host: 127.0.0.1:{port}\r\n"
                            f"X-Xiaomi-Authenticated-User: u10001\r\n"
                            f"X-Xiaomi-Proxy-Token: dm-cgi-proxy-token-2026\r\n"
                            f"X-DeviceManager-Session: {dm_sess}\r\n"
                            f"X-CSRF-Token: caf\xe9\r\n"
                            "Content-Length: 16\r\n\r\n{\"enabled\":true}"
                        ).encode("latin-1")
                    )
                    rc = http.client.HTTPResponse(sc)
                    rc.begin()
                    rc.read()
                    self.assertEqual(rc.status, 403)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_is_trusted_proxy_and_verify_session_enforce_cgi_token_when_proxy_token_none(self) -> None:
        from email.message import Message

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ui_dir = root / "dm-ui"
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text("__CSRF_TOKEN__ __SESSION_TOKEN__", encoding="utf-8")
            backend = dm.DeviceMonitorBackend(
                state_dir=root / "dm-state",
                pool_mount=root / "pool0",
                cmd_runner=lambda cmd, timeout=5.0: (1, "", ""),
            )
            srv = dm.DeviceManagerHTTPServer(
                ("127.0.0.1", 0),
                backend=backend,
                ui_dir=ui_dir,
                dev=False,
                user_id="u10001",
                admin_users={"u10001"},
                trusted_proxy=True,
                proxy_token=None,
                cgi_proxy_token="dm-unix-cgi-token-2026",
            )
            try:
                base_handler = dm.DeviceManagerRequestHandler.__new__(dm.DeviceManagerRequestHandler)
                base_handler.server = srv
                base_handler.path = "/plugin/10001/devicemanager/api/live"
                base_handler.headers = Message()
                app_tok, _csrf = base_handler._issue_session()

                for hdrs, expected_proxy, expected_sess in (
                    ({"X-Xiaomi-Authenticated-User": "u10001", "X-DeviceManager-Session": app_tok}, False, False),
                    (
                        {
                            "X-Xiaomi-Authenticated-User": "u10001",
                            "X-Xiaomi-Proxy-Token": "wrong",
                            "X-DeviceManager-Session": app_tok,
                        },
                        False,
                        False,
                    ),
                    (
                        {
                            "X-Xiaomi-Authenticated-User": "u10001",
                            "X-Xiaomi-Proxy-Token": "dm-unix-cgi-token-2026",
                            "X-DeviceManager-Session": app_tok,
                        },
                        True,
                        True,
                    ),
                ):
                    h = dm.DeviceManagerRequestHandler.__new__(dm.DeviceManagerRequestHandler)
                    h.server = srv
                    h.path = "/plugin/10001/devicemanager/api/live"
                    msg = Message()
                    for k, v in hdrs.items():
                        msg[k] = v
                    h.headers = msg
                    self.assertEqual(h._is_trusted_proxy(), expected_proxy, msg=hdrs)
                    self.assertEqual(h._verify_session() is not None, expected_sess, msg=hdrs)
            finally:
                srv.server_close()


if __name__ == "__main__":
    unittest.main()

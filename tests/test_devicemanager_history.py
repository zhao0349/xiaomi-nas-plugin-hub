"""Incremental history cursor, lock-free flush, compaction, and shutdown flush tests for Device Manager."""

from __future__ import annotations

import json
import os
import re
import signal
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from tests.helpers.devicemanager_backend_fixtures import FakeClock, REPO_ROOT, dm, start_test_server


class DeviceManagerHistoryTest(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()

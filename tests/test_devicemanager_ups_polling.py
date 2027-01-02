"""UPS UCI parsing, stat cache, adaptive polling, spawn benchmark, and latency matrix tests for Device Manager."""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from tests.helpers.devicemanager_backend_fixtures import FakeClock, dm


class DeviceManagerUpsPollingTest(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()

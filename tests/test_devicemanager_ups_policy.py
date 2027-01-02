"""UPS shutdown policy, boot-id persistence, confirmation, and origin normalization tests for Device Manager."""

from __future__ import annotations

import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.helpers.devicemanager_backend_fixtures import FakeClock, dm


class DeviceManagerUpsPolicyTest(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()

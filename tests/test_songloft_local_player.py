"""Songloft LocalPlayer playback, generation guard, seek, mode, and auto-finish tests."""

from __future__ import annotations

import threading
import time
import unittest
from unittest.mock import Mock, patch

from tests.songloft_test_helpers import (
    DlnaError,
    LocalPlayer,
)


class LocalPlayerTest(unittest.TestCase):
    def test_local_player_controls_do_not_block_on_slow_device_state(self):
        device = Mock()
        start_poll = threading.Event()
        poll_entered = threading.Event()
        stop_monitor = threading.Event()

        def slow_state():
            poll_entered.set()
            time.sleep(0.5)
            return {"state": "STOPPED", "position": 10, "duration": 200, "uri": "http://nas/1"}

        device.state.side_effect = slow_state
        player = LocalPlayer(device, lambda _, song: f"http://nas/{song['id']}")
        tracks = [{"id": 1, "title": "Song 1", "artist": "Artist", "duration": 200, "file_path": "/1.mp3"}]

        slept = threading.Event()

        def controlled_sleep(_seconds):
            if not slept.is_set():
                slept.set()
                start_poll.wait(2.0)
                return
            stop_monitor.wait(2.0)

        with patch("xmhub_songloft.local_player.time.sleep", side_effect=controlled_sleep):
            player.play("demo", tracks, 0)
            player.toggle()  # Pause so paused seek is exercised under active monitor poll.
            start_poll.set()
            self.assertTrue(poll_entered.wait(2.0))
            try:
                t0 = time.perf_counter()
                snap = player.snapshot()
                snap_elapsed = time.perf_counter() - t0
                self.assertEqual(snap["state"], "paused")
                self.assertLess(snap_elapsed, 0.05)

                t0 = time.perf_counter()
                player.set_mode("loop")
                mode_elapsed = time.perf_counter() - t0
                self.assertEqual(player.snapshot()["mode"], "loop")
                self.assertLess(mode_elapsed, 0.05)

                t0 = time.perf_counter()
                pending = player.seek(45)
                seek_elapsed = time.perf_counter() - t0
                self.assertEqual(pending, 45)
                self.assertTrue(player.snapshot()["seekPending"])
                self.assertLess(seek_elapsed, 0.05)

                t0 = time.perf_counter()
                player.close()
                close_elapsed = time.perf_counter() - t0
                self.assertEqual(player.snapshot()["state"], "stopped")
                self.assertLess(close_elapsed, 0.05)
            finally:
                stop_monitor.set()
                thread = player.thread
                if thread is not None:
                    thread.join(2.0)

    def test_local_player_generation_guard_discards_stale_observe_results(self):
        tracks_a = [
            {"id": 1, "title": "One", "artist": "", "duration": 20, "file_path": "/1.mp3"},
            {"id": 2, "title": "Two", "artist": "", "duration": 20, "file_path": "/2.mp3"},
        ]
        tracks_b = [
            {"id": 3, "title": "Three", "artist": "", "duration": 180, "file_path": "/3.mp3"},
        ]

        def run_stale_poll(mutate, poll_status, *, pre_observed=True, pre_pos=19):
            device = Mock()
            entered = threading.Event()
            release = threading.Event()

            def blocked_state():
                entered.set()
                release.wait(2.0)
                return poll_status

            device.state.side_effect = blocked_state
            player = LocalPlayer(device, lambda _, song: f"http://nas/{song['id']}")
            real_thread_start = threading.Thread.start
            with patch("xmhub_songloft.local_player.threading.Thread.start"):
                player.play("A", tracks_a, 0)
                with player._state_lock:
                    player.observed = pre_observed
                    player.position = pre_pos
                    player.since = time.monotonic() - 2
                worker = threading.Thread(target=player._observe, daemon=True)
                real_thread_start(worker)
                self.assertTrue(entered.wait(2.0))
                device.set_uri.reset_mock()
                device.play.reset_mock()
                device.stop.reset_mock()
                mutate(player)
                release.set()
                worker.join(2.0)
                self.assertFalse(worker.is_alive())
            return player, device

        # 1. Stale EOF poll started before play() must not overwrite new playlist or advance.
        player, device = run_stale_poll(
            lambda p: p.play("B", tracks_b, 0),
            {"state": "STOPPED", "position": 20, "duration": 20, "uri": "http://nas/1"},
        )
        self.assertEqual(player.snapshot()["song"]["id"], 3)
        self.assertEqual(player.snapshot()["state"], "playing")
        self.assertEqual(player.snapshot()["position"], 0)
        device.set_uri.assert_called_once()

        # 2. Stale poll started before seek() must not overwrite the new position or advance.
        player, device = run_stale_poll(
            lambda p: p.seek(8),
            {"state": "PLAYING", "position": 1, "duration": 20, "uri": "http://nas/1"},
        )
        self.assertEqual(player.snapshot()["song"]["id"], 1)
        self.assertEqual(player.snapshot()["position"], 8)
        device.set_uri.assert_not_called()

        # 3. Stale EOF poll started before close() must not revive playback or call stop/set_uri.
        player, device = run_stale_poll(
            lambda p: p.close(),
            {"state": "STOPPED", "position": 20, "duration": 20, "uri": "http://nas/1"},
        )
        self.assertEqual(player.snapshot()["state"], "stopped")
        self.assertIsNone(player.snapshot()["song"])
        device.set_uri.assert_not_called()
        device.stop.assert_not_called()

    def test_local_player_track_switch_publishes_atomically_and_ignores_late_prev_track_observe(self):
        tracks = [
            {"id": 1, "title": "Song A", "artist": "Artist", "duration": 200, "file_path": "/a.mp3"},
            {"id": 2, "title": "Song B", "artist": "Artist", "duration": 120, "file_path": "/b.mp3"},
        ]
        synth = {"state": "STOPPED", "uri": "", "position": 0, "duration": 0}
        observe_entered = threading.Event()
        release_observe = threading.Event()
        set_uri_entered = threading.Event()
        release_set_uri = threading.Event()
        block_next_set_uri = [False]
        block_next_state = [False]

        device = Mock()

        def fake_set_uri(uri, _title, _mime):
            if block_next_set_uri[0]:
                set_uri_entered.set()
                release_set_uri.wait(2.0)
            synth["uri"] = uri
            synth["position"] = 0
            synth["duration"] = 200 if uri.endswith("/1") else 120

        def fake_play():
            synth["state"] = "PLAYING"

        def fake_state():
            if block_next_state[0]:
                block_next_state[0] = False
                observe_entered.set()
                release_observe.wait(2.0)
                return {"state": "PLAYING", "position": 15, "duration": 200, "uri": "http://nas/1"}
            return dict(synth)

        device.set_uri.side_effect = fake_set_uri
        device.play.side_effect = fake_play
        device.state.side_effect = fake_state

        player = LocalPlayer(device, lambda _, song: f"http://nas/{song['id']}")
        real_thread_start = threading.Thread.start
        with patch("xmhub_songloft.local_player.threading.Thread.start"):
            player.play("demo", tracks, 0)
            with player._state_lock:
                player.observed = True
                player.position = 15

            # Start an _observe() poll of Song A before clicking Next -> Song B.
            block_next_state[0] = True
            late_observe = threading.Thread(target=player._observe, daemon=True)
            real_thread_start(late_observe)
            self.assertTrue(observe_entered.wait(2.0))

            # Click Next (A -> B) while set_uri is slow.
            block_next_set_uri[0] = True
            step_errors = []

            def run_step():
                try:
                    player.step(1)
                except Exception as exc:
                    step_errors.append(exc)

            step_thread = threading.Thread(target=run_step, daemon=True)
            real_thread_start(step_thread)
            self.assertTrue(set_uri_entered.wait(2.0))

            # Snapshot during in-flight switch must remain fast and consistent (Song A + A's duration).
            t0 = time.perf_counter()
            mid_snap = player.snapshot()
            self.assertLess(time.perf_counter() - t0, 0.05)
            self.assertEqual(mid_snap["song"]["id"], 1)
            self.assertEqual(mid_snap["duration"], 200)
            self.assertEqual(mid_snap["state"], "playing")

            # An _observe() triggered while switch is in flight must skip polling.
            state_calls_before = device.state.call_count
            player._observe()
            self.assertEqual(device.state.call_count, state_calls_before)

            # Finish switching to Song B; snapshot atomically publishes Song B + B's duration.
            release_set_uri.set()
            step_thread.join(2.0)
            self.assertFalse(step_thread.is_alive())
            self.assertEqual(step_errors, [])
            settled = player.snapshot()
            self.assertEqual(settled["state"], "playing")
            self.assertEqual(settled["song"]["id"], 2)
            self.assertEqual(settled["duration"], 120)
            self.assertEqual(settled["position"], 0)

            # Now let the late Song A _observe() return; it must NOT mark Song B as stopped.
            release_observe.set()
            late_observe.join(2.0)
            self.assertFalse(late_observe.is_alive())
            after_late = player.snapshot()
            self.assertEqual(after_late["state"], "playing")
            self.assertEqual(after_late["song"]["id"], 2)
            self.assertEqual(after_late["duration"], 120)
            self.assertEqual(synth["state"], "PLAYING")
            self.assertEqual(synth["uri"], "http://nas/2")

    def test_local_player_seek_during_slow_resume_waits_and_seeks_playing_device(self):
        tracks = [
            {"id": 1, "title": "Song A", "artist": "Artist", "duration": 200, "file_path": "/a.mp3"},
        ]
        synth = {"state": "STOPPED", "uri": "", "position": 0, "duration": 200}
        resume_entered = threading.Event()
        release_resume = threading.Event()
        block_next_play = [False]

        device = Mock()

        def fake_set_uri(uri, _title, _mime):
            synth["uri"] = uri
            synth["position"] = 0

        def fake_play():
            if block_next_play[0]:
                block_next_play[0] = False
                resume_entered.set()
                release_resume.wait(2.0)
            synth["state"] = "PLAYING"

        def fake_pause():
            synth["state"] = "PAUSED_PLAYBACK"

        def fake_seek(pos):
            synth["position"] = pos

        def fake_state():
            return dict(synth)

        device.set_uri.side_effect = fake_set_uri
        device.play.side_effect = fake_play
        device.pause.side_effect = fake_pause
        device.seek.side_effect = fake_seek
        device.state.side_effect = fake_state

        player = LocalPlayer(device, lambda _, song: f"http://nas/{song['id']}")
        real_thread_start = threading.Thread.start
        with patch("xmhub_songloft.local_player.threading.Thread.start"):
            player.play("demo", tracks, 0)
            player.toggle()  # Pause at 0s.
            self.assertEqual(player.snapshot()["state"], "paused")

            # Start slow resume from paused.
            block_next_play[0] = True
            resume_errors = []

            def run_resume():
                try:
                    player.toggle()
                except Exception as exc:
                    resume_errors.append(exc)

            resume_thread = threading.Thread(target=run_resume, daemon=True)
            real_thread_start(resume_thread)
            self.assertTrue(resume_entered.wait(2.0))

            # Reading snapshot while resume is in flight must stay non-blocking.
            t0 = time.perf_counter()
            self.assertEqual(player.snapshot()["state"], "paused")
            self.assertLess(time.perf_counter() - t0, 0.05)

            # Drag seek to 40s while resume is still in flight.
            seek_result = []
            seek_errors = []

            def run_seek():
                try:
                    seek_result.append(player.seek(40))
                except Exception as exc:
                    seek_errors.append(exc)

            seek_thread = threading.Thread(target=run_seek, daemon=True)
            real_thread_start(seek_thread)
            time.sleep(0.05)
            # Seek must wait for resume instead of recording paused seekPending=True.
            self.assertTrue(seek_thread.is_alive())
            self.assertFalse(player.snapshot()["seekPending"])

            # Complete resume; seek then runs against the playing speaker.
            release_resume.set()
            resume_thread.join(2.0)
            seek_thread.join(2.0)
            self.assertFalse(resume_thread.is_alive())
            self.assertFalse(seek_thread.is_alive())
            self.assertEqual(resume_errors, [])
            self.assertEqual(seek_errors, [])
            self.assertEqual(seek_result, [None])

            snap = player.snapshot()
            self.assertEqual(snap["state"], "playing")
            self.assertEqual(snap["position"], 40)
            self.assertFalse(snap["seekPending"])
            self.assertEqual(synth["state"], "PLAYING")
            self.assertEqual(synth["position"], 40)

    def test_local_player_set_mode_during_slow_play_preserves_new_mode(self):
        tracks = [
            {"id": 1, "title": "Song A", "artist": "Artist", "duration": 200, "file_path": "/a.mp3"},
            {"id": 2, "title": "Song B", "artist": "Artist", "duration": 180, "file_path": "/b.mp3"},
        ]
        synth = {"state": "STOPPED", "uri": "", "position": 0, "duration": 0}
        set_uri_entered = threading.Event()
        release_set_uri = threading.Event()
        block_next_set_uri = [False]

        device = Mock()

        def fake_set_uri(uri, _title, _mime):
            if block_next_set_uri[0]:
                block_next_set_uri[0] = False
                set_uri_entered.set()
                release_set_uri.wait(2.0)
            synth["uri"] = uri
            synth["position"] = 0
            synth["duration"] = 200 if uri.endswith("/1") else 180

        def fake_play():
            synth["state"] = "PLAYING"

        device.set_uri.side_effect = fake_set_uri
        device.play.side_effect = fake_play
        device.state.side_effect = lambda: dict(synth)

        player = LocalPlayer(device, lambda _, song: f"http://nas/{song['id']}")
        real_thread_start = threading.Thread.start
        with patch("xmhub_songloft.local_player.threading.Thread.start"):
            player.play("demo", tracks, 0, mode="order")
            self.assertEqual(player.snapshot()["mode"], "order")

            # Window 1 plays Song B carrying current mode="order" while set_uri is slow.
            block_next_set_uri[0] = True
            play_errors = []

            def run_play_b():
                try:
                    player.play("demo", tracks, 1, mode="order")
                except Exception as exc:
                    play_errors.append(exc)

            play_thread = threading.Thread(target=run_play_b, daemon=True)
            real_thread_start(play_thread)
            self.assertTrue(set_uri_entered.wait(2.0))

            # Snapshot stays fast and non-blocking while play is in flight.
            t0 = time.perf_counter()
            self.assertEqual(player.snapshot()["mode"], "order")
            self.assertLess(time.perf_counter() - t0, 0.05)

            # Window 2 switches mode to "single" while Song B is still starting.
            mode_errors = []

            def run_set_mode():
                try:
                    player.set_mode("single")
                except Exception as exc:
                    mode_errors.append(exc)

            mode_thread = threading.Thread(target=run_set_mode, daemon=True)
            real_thread_start(mode_thread)
            time.sleep(0.05)
            self.assertTrue(mode_thread.is_alive())

            # Release Song B start; set_mode applies afterwards so mode stays "single".
            release_set_uri.set()
            play_thread.join(2.0)
            mode_thread.join(2.0)
            self.assertFalse(play_thread.is_alive())
            self.assertFalse(mode_thread.is_alive())
            self.assertEqual(play_errors, [])
            self.assertEqual(mode_errors, [])

            snap = player.snapshot()
            self.assertEqual(snap["state"], "playing")
            self.assertEqual(snap["song"]["id"], 2)
            self.assertEqual(snap["mode"], "single")
            self.assertEqual(synth["state"], "PLAYING")
            self.assertEqual(synth["uri"], "http://nas/2")

    def test_local_player_auto_finish_stop_failure_reaches_threshold_and_discards_superseded(self):
        tracks = [
            {"id": 1, "title": "Last Song", "artist": "Artist", "duration": 200, "file_path": "/1.mp3"},
        ]

        # 1. Last track in order mode wraps from end to opening seconds; 3 consecutive
        #    auto-finish stop failures must end the queue and expose the error message.
        device = Mock()
        device.state.return_value = {"state": "PLAYING", "position": 1, "duration": 200, "uri": "http://nas/1"}
        device.stop.side_effect = DlnaError("音箱停止失败")

        player = LocalPlayer(device, lambda _, song: f"http://nas/{song['id']}")
        real_thread_start = threading.Thread.start
        with patch("xmhub_songloft.local_player.threading.Thread.start"):
            player.play("demo", tracks, 0, mode="order")
        with player._state_lock:
            player.observed = True
            player.position = 199
            player.since = time.monotonic() - 2

        step_gate = threading.Event()
        iter_done = threading.Event()
        sleep_calls = [0]

        def stepped_sleep(_seconds):
            sleep_calls[0] += 1
            if sleep_calls[0] > 1:
                iter_done.set()
            step_gate.wait(2.0)
            step_gate.clear()

        with patch("xmhub_songloft.local_player.time.sleep", side_effect=stepped_sleep):
            monitor = threading.Thread(target=player._monitor, daemon=True)
            player.thread = monitor
            real_thread_start(monitor)
            try:
                for expected_calls in (1, 2):
                    iter_done.clear()
                    step_gate.set()
                    self.assertTrue(iter_done.wait(2.0))
                    self.assertEqual(device.stop.call_count, expected_calls)
                    snap = player.snapshot()
                    self.assertEqual(snap["state"], "playing")
                    self.assertEqual(snap["error"], "")

                iter_done.clear()
                step_gate.set()
                self.assertTrue(iter_done.wait(2.0))
                self.assertEqual(device.stop.call_count, 3)
                snap = player.snapshot()
                self.assertEqual(snap["state"], "stopped")
                self.assertEqual(snap["error"], "音箱停止失败")

                # Let monitor observe stopped state and exit cleanly.
                step_gate.set()
                monitor.join(2.0)
                self.assertFalse(monitor.is_alive())
                self.assertIsNone(player.thread)
            finally:
                step_gate.set()
                monitor.join(2.0)

        # 2. If a newer control (e.g. close) supersedes an in-flight auto-finish stop
        #    before it fails on the 3rd attempt, the stale error must still be discarded.
        device2 = Mock()
        device2.state.return_value = {"state": "PLAYING", "position": 1, "duration": 200, "uri": "http://nas/1"}
        third_stop_entered = threading.Event()
        release_third_stop = threading.Event()
        stop_attempts = [0]

        def failing_stop():
            stop_attempts[0] += 1
            if stop_attempts[0] == 3:
                third_stop_entered.set()
                release_third_stop.wait(2.0)
            raise DlnaError("音箱停止失败")

        device2.stop.side_effect = failing_stop

        player2 = LocalPlayer(device2, lambda _, song: f"http://nas/{song['id']}")
        with patch("xmhub_songloft.local_player.threading.Thread.start"):
            player2.play("demo", tracks, 0, mode="order")
        with player2._state_lock:
            player2.observed = True
            player2.position = 199
            player2.since = time.monotonic() - 2

        step_gate2 = threading.Event()
        iter_done2 = threading.Event()
        sleep_calls2 = [0]

        def stepped_sleep2(_seconds):
            sleep_calls2[0] += 1
            if sleep_calls2[0] > 1:
                iter_done2.set()
            step_gate2.wait(2.0)
            step_gate2.clear()

        with patch("xmhub_songloft.local_player.time.sleep", side_effect=stepped_sleep2):
            monitor2 = threading.Thread(target=player2._monitor, daemon=True)
            player2.thread = monitor2
            real_thread_start(monitor2)
            try:
                for _ in (1, 2):
                    iter_done2.clear()
                    step_gate2.set()
                    self.assertTrue(iter_done2.wait(2.0))

                # Trigger 3rd stop attempt and close() while stop() is still in flight.
                iter_done2.clear()
                step_gate2.set()
                self.assertTrue(third_stop_entered.wait(2.0))
                player2.close()
                release_third_stop.set()
                self.assertTrue(iter_done2.wait(2.0))

                snap2 = player2.snapshot()
                self.assertEqual(snap2["state"], "stopped")
                self.assertEqual(snap2["error"], "")

                step_gate2.set()
                monitor2.join(2.0)
                self.assertFalse(monitor2.is_alive())
            finally:
                release_third_stop.set()
                step_gate2.set()
                monitor2.join(2.0)



if __name__ == "__main__":
    unittest.main()

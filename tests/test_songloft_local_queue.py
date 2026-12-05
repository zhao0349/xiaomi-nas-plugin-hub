"""Regression for L06A replaying its current URI instead of reporting STOPPED."""
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

BACKEND = Path(__file__).resolve().parents[1] / "adapters/songloft/runtime/backend"
with patch.object(sys, "path", [str(BACKEND), *sys.path]):
    from local_player import LocalPlayer


class LocalQueueTest(unittest.TestCase):
    def test_same_uri_repeats_at_end_but_not_after_an_ordinary_seek(self):
        device = Mock()
        player = LocalPlayer(device, lambda _, song: f"http://nas/songs/{song['id']}?hub_ticket=test")
        tracks = [{"id": i, "title": str(i), "artist": "", "duration": 22, "file_path": f"/{i}.mp3"}
                  for i in (1, 2)]

        with patch("local_player.threading.Thread.start"), patch("local_player.time.monotonic") as clock:
            clock.return_value = 0
            player.play("sample", tracks, 0)

            def report(now, position, uri=None, state="PLAYING"):
                clock.return_value = now
                device.state.return_value = {"state": state, "position": position,
                                             "duration": 22, "uri": uri or player.uri}
                player._observe()

            report(4, 4)
            sample = player.snapshot()
            self.assertTrue(sample["positionConfirmed"])
            self.assertIsNotNone(sample["positionSampledAtMs"])
            self.assertEqual(player.snapshot()["positionSampledAtMs"], sample["positionSampledAtMs"])
            player.toggle()
            self.assertIsNone(player.snapshot()["positionSampledAtMs"])
            report(5, 4, state="STOPPED")  # L06A retains the paused position under STOPPED.
            self.assertEqual(player.state, "paused")
            player.seek(14)
            player.seek(9)
            device.seek.assert_not_called()
            device.pause.assert_called_once()
            device.play.assert_called_once()
            report(6, 4, state="STOPPED")
            self.assertEqual(player.snapshot()["position"], 9)
            self.assertTrue(player.snapshot()["seekPending"])
            self.assertFalse(player.snapshot()["positionEstimated"])
            self.assertIsNone(player.snapshot()["positionSampledAtMs"])
            player.toggle()
            self.assertEqual(player.state, "playing")
            device.seek.assert_called_once_with(9)
            self.assertFalse(player.snapshot()["seekPending"])
            report(6.3, 9, state="STOPPED")  # Resume may momentarily report the previous state.
            self.assertEqual(player.state, "playing")
            self.assertTrue(player.snapshot()["positionEstimated"])
            self.assertIsNone(player.snapshot()["positionSampleAgeMs"])
            report(7, None)  # A renderer can report PLAYING without a usable RelTime.
            self.assertFalse(player.snapshot()["positionConfirmed"])
            report(12, 12)
            report(13, 0)  # Seek during the track.
            self.assertEqual(player.index, 0)
            self.assertTrue(player.snapshot()["positionConfirmed"])
            self.assertEqual(player.snapshot()["position"], 0)
            report(34, 21)
            report(35.5, 0)  # L06A repeats from the beginning with no STOPPED event.
            self.assertEqual(player.index, 1)
            report(57, 21)
            report(58, 0)
            self.assertEqual(player.state, "stopped")
            device.stop.assert_called_once()  # The final song must not keep looping on the speaker.

            player.play("sample", tracks, 0)
            report(79, 21)
            report(80.5, 0, "http://nas/songs/1?access_token=other_controller")
            self.assertEqual(player.state, "stopped")
            self.assertEqual(player.index, 0)
            device.stop.assert_called_once()  # Leave the other controller's track alone.

    def test_repeat_and_shuffle_apply_to_the_nas_queue(self):
        device = Mock()
        tracks = [{"id": i, "title": str(i), "artist": "", "duration": 30, "file_path": f"/{i}.mp3"}
                  for i in (3, 2, 1)]
        player = LocalPlayer(device, lambda _, song: f"http://nas/{song['id']}")
        with patch("local_player.threading.Thread.start"):
            player.play("custom", tracks, 1, playlist_id=24, mode="single")
            player._advance(False)
            self.assertEqual(player.snapshot()["song"]["id"], 2)
            player.step(1)
            self.assertEqual(player.snapshot()["song"]["id"], 1)
            player.set_mode("loop")
            player._advance(False)
            self.assertEqual(player.snapshot()["song"]["id"], 3)
            player.step(-1)
            self.assertEqual(player.snapshot()["song"]["id"], 1)
            player.set_mode("random")
            seen = {player.index}
            for _ in range(2):
                player._advance(False)
                seen.add(player.index)
            self.assertEqual(seen, {0, 1, 2})
            self.assertEqual(player.snapshot()["playlistId"], 24)

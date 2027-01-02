"""Regression for L06A DLNA discovery, queue state, and cross-mode renderer handoff."""

from __future__ import annotations

import threading
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlencode

from tests.songloft_test_helpers import (
    ApiError,
    Device,
    DlnaError,
    LocalPlayer,
    Songloft,
    _FakeEngine,
    _FakeSandbox,
    _index_devices,
    _songloft_local_music,
    _wsgi_call,
    songloft_app,
)


class LocalQueueTest(unittest.TestCase):
    def test_scan_transient_error_keeps_readiness_until_queried_again(self):
        api = Songloft(_FakeEngine(), _FakeSandbox())
        api._scan_maybe_active = True
        api.call = Mock(side_effect=[ApiError("timeout", 503), {"status": "idle"}])
        self.assertTrue(api.update_readiness()[0])
        self.assertFalse(api.update_readiness()[0])
        self.assertEqual(api.call.call_count, 2)

    def test_duplicate_udn_is_disambiguated_only_across_distinct_peers(self):
        def device(peer):
            return Device("dlna:test", "Speaker", peer, "127.0.0.1", "/ctl", "transport")
        a, b = device("192.0.2.1"), device("192.0.2.2")
        single = _index_devices([a, a])
        self.assertEqual(list(single), [f"{a.id}@{a.peer}"])
        self.assertEqual(next(iter(single.values())).name, a.name)
        indexed = _index_devices([b, a, a])
        self.assertEqual(len(indexed), 2)
        self.assertEqual({d.peer for d in indexed.values()}, {a.peer, b.peer})
        self.assertTrue(all(d.peer in d.name for d in indexed.values()))

    def test_duplicate_udn_discovery_keeps_existing_queue_and_separates_peer(self):
        music = _songloft_local_music.LocalMusic(None)
        self.addCleanup(music.close)
        a, b = (Device("dlna:test", "Speaker", peer, "127.0.0.1", "/ctl", "transport")
                for peer in ("192.0.2.1", "192.0.2.2"))
        a_id, b_id = f"{a.id}@{a.peer}", f"{b.id}@{b.peer}"
        music.controller._devices = _index_devices([a])
        queue = music._player(a_id)
        queue.set_mode("single")
        queue.state = "playing"
        music.controller._devices = _index_devices([a, b])
        with patch.object(Device, "renderer_mac", return_value="synthetic-mac"):
            self.assertEqual(music.active_for_mac("synthetic-mac")["deviceId"], a_id)
        other = music._player(b_id)
        self.assertEqual(other.snapshot()["mode"], "order")
        self.assertIs(music._player(a_id), queue)
        self.assertEqual(queue.snapshot()["mode"], "single")
        music.post("player/mode", {"deviceId": a_id, "mode": "random"})

        # A can disappear while the page still holds its old ID. Neither
        # the original unqualified ID nor A's new ID may operate on B.
        music.controller._devices = _index_devices([b])
        for stale in (a.id, a_id):
            with self.assertRaises(DlnaError):
                music.post("player/mode", {"deviceId": stale, "mode": "single"})
        self.assertIs(music._player(b_id), other)
        self.assertEqual(other.snapshot()["mode"], "order")
        music.controller._devices = _index_devices([a, b])
        music.controller._devices = _index_devices([a])
        self.assertIs(music._player(a_id), queue)
        self.assertEqual(queue.snapshot()["mode"], "random")
        with self.assertRaises(DlnaError):
            music._player(b_id)
        self.assertEqual(len(music.players), 2)

    def test_same_uri_repeats_at_end_but_not_after_an_ordinary_seek(self):
        device = Mock()
        player = LocalPlayer(device, lambda _, song: f"http://nas/songs/{song['id']}?hub_ticket=test")
        tracks = [{"id": i, "title": str(i), "artist": "", "duration": 22, "file_path": f"/{i}.mp3"}
                  for i in (1, 2)]

        with patch("xmhub_songloft.local_player.threading.Thread.start"), patch("xmhub_songloft.local_player.time.monotonic") as clock:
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

            player.close()
            closed = player.snapshot()
            self.assertEqual(closed["state"], "stopped")
            self.assertIsNone(closed["song"])
            self.assertIsNone(closed["playlistId"])
            self.assertEqual((closed["position"], closed["duration"], closed["positionConfirmed"]), (0, 0, False))

    def test_repeat_and_shuffle_apply_to_the_nas_queue(self):
        device = Mock()
        tracks = [{"id": i, "title": str(i), "artist": "", "duration": 30, "file_path": f"/{i}.mp3"}
                  for i in (3, 2, 1)]
        player = LocalPlayer(device, lambda _, song: f"http://nas/{song['id']}")
        with patch("xmhub_songloft.local_player.threading.Thread.start"):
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

    def test_renderer_mac_validates_arp_flags_and_format(self):
        device = Device("dlna:1", "Speaker", "192.168.31.20", "192.168.31.70",
                        "http://192.168.31.20/ctl", "urn:schemas-upnp-org:service:AVTransport:1")
        header = "IP address       HW type     Flags       HW address            Mask     Device\n"
        with patch("xmhub_songloft.dlna.Path.read_text", return_value=header + "192.168.31.20 0x1 0x2 AA:BB:CC:DD:EE:FF * br-lan\n"):
            self.assertEqual(device.renderer_mac(), "aabbccddeeff")
        with patch("xmhub_songloft.dlna.Path.read_text", return_value=header + "192.168.31.20 0x1 0x0 AA:BB:CC:DD:EE:FF * br-lan\n"):
            self.assertEqual(device.renderer_mac(), "")
        with patch("xmhub_songloft.dlna.Path.read_text", return_value=header + "192.168.31.20 0x1 bad 00:00:00:00:00:00 * br-lan\n"):
            self.assertEqual(device.renderer_mac(), "")
        with patch("xmhub_songloft.dlna.Path.read_text", return_value=header + "192.168.31.20 0x1 0x2 ff:ff:ff:ff:ff:ff * br-lan\n"):
            self.assertEqual(device.renderer_mac(), "")
        with patch("xmhub_songloft.dlna.Path.read_text", side_effect=OSError):
            self.assertEqual(device.renderer_mac(), "")

    def test_bidirectional_handoff_confirmations_and_offline_resilience(self):
        api = Songloft(_FakeEngine(), _FakeSandbox())
        wsgi = songloft_app.create_application(api)
        tracks = [
            {"id": 101, "title": "Song One", "artist": "Artist", "duration": 200, "file_path": "/music/1.mp3"},
            {"id": 102, "title": "Song Two", "artist": "Artist", "duration": 180, "file_path": "/music/2.mp3"},
        ]
        api.library.playlist_id = lambda pid, song_id=None: pid
        api.library.playback = lambda pid: ("Demo", [dict(t) for t in tracks])

        arp = ["aabbccddeeff"]
        dlna_dev = Mock()
        dlna_dev.id = "dlna:speaker@192.168.31.20"
        dlna_dev.name = "L06A"
        dlna_dev.peer = "192.168.31.20"
        dlna_dev.local_ip = "192.168.31.70"
        dlna_dev.renderer_mac.side_effect = lambda: arp[0]
        dlna_dev.state.return_value = {"state": "PLAYING", "position": 5, "duration": 200, "uri": ""}
        api.local.controller.get = lambda did: dlna_dev

        cloud = {"state": "idle", "song": None, "play_mode": "order", "playlist_id": 1}
        calls = []
        offline_miot = [False]

        def fake_miot(path, data=None):
            calls.append((path, data))
            if offline_miot[0]:
                raise ApiError("MIoT offline", 502)
            if path == "/player/renderer":
                return {"success": True, "data": "aabbccddeeff"}
            if path.startswith("/player/status"):
                return {
                    "success": True,
                    "data": {
                        "state": cloud["state"],
                        "current_song": cloud["song"],
                        "playlist_id": cloud["playlist_id"],
                        "play_mode": cloud["play_mode"],
                        "position": 12 if cloud["state"] != "idle" else 0,
                        "duration": 200 if cloud["song"] else 0,
                        "playlist_name": "Demo" if cloud["song"] else "",
                    },
                }
            if path == "/player/active-by-mac":
                if cloud["state"] == "playing":
                    return {
                        "success": True,
                        "data": {
                            "active": True, "mode": "cloud", "state": "playing",
                            "songTitle": cloud["song"]["title"], "accountId": "acc1", "deviceId": "dev1",
                        },
                    }
                return {"success": True, "data": {"active": False}}
            if path == "/player/release-to-dlna":
                cloud["state"] = "idle"
                cloud["song"] = None
                return {"success": True}
            if path == "/player/play":
                # The local monitor must not acquire the queue lock before cloud takeover commits.
                if api.local.players:
                    player = next(iter(api.local.players.values()))
                    acquired = []
                    def try_monitor():
                        ok = player.lock.acquire(blocking=False)
                        acquired.append(ok)
                        if ok:
                            player.lock.release()
                    monitor = threading.Thread(target=try_monitor)
                    # This fixture suppresses LocalPlayer's recurring thread.
                    # Thread.start is patched below; use the saved real start for this probe.
                    real_thread_start(monitor)
                    monitor.join(1)
                    self.assertEqual(acquired, [False])
                sid = (data or {}).get("song_id") or 101
                cloud["state"] = "playing"
                cloud["song"] = next(t for t in tracks if t["id"] == sid)
                return {"success": True}
            if path == "/player/toggle":
                cloud["state"] = "paused" if cloud["state"] == "playing" else "playing"
                return {"success": True, "data": {"state": cloud["state"]}}
            if path in ("/player/next", "/player/previous"):
                cloud["state"] = "playing"
                cloud["song"] = tracks[1]
                return {"success": True}
            if path == "/player/seek":
                if cloud["state"] == "paused":
                    return {"success": True, "seekPending": True, "position": data["position"]}
                return {"success": True}
            raise AssertionError(f"Unexpected miot path: {path}")

        api.miot = fake_miot

        real_thread_start = threading.Thread.start
        with patch("xmhub_songloft.local_player.threading.Thread.start"):
            try:
                # 1. Cloud playing -> DLNA GET shows hint; DLNA playback requests require confirmation.
                cloud["state"] = "playing"
                cloud["song"] = tracks[0]
                st, body = _wsgi_call(wsgi, "GET", "/api/local/player", query=urlencode({"deviceId": dlna_dev.id}))
                self.assertEqual(st, 200)
                self.assertEqual(body["otherPlayback"]["mode"], "cloud")
                self.assertEqual(body["otherPlayback"]["songTitle"], "Song One")

                st, body = _wsgi_call(wsgi, "POST", "/api/local/player/play",
                                      body={"deviceId": dlna_dev.id, "playlistId": 1, "songId": 101})
                self.assertEqual((st, body.get("errorCode")), (409, "OTHER_MODE_PLAYING"))
                self.assertEqual(body["otherPlayback"]["mode"], "cloud")
                dlna_dev.play.assert_not_called()

                st, _ = _wsgi_call(wsgi, "POST", "/api/local/player/play",
                                   body={"deviceId": dlna_dev.id, "playlistId": 1, "songId": 101,
                                         "confirmTakeover": True})
                self.assertEqual(st, 200)
                self.assertEqual(cloud["state"], "idle")

                # 2. DLNA playing -> Cloud GET shows hint; Cloud play/next/previous/seek blocked until confirmed.
                st, body = _wsgi_call(wsgi, "GET", "/api/player", query="accountId=acc1&deviceId=dev1")
                self.assertEqual(st, 200)
                self.assertEqual(body["otherPlayback"], {
                    "mode": "local", "state": "playing", "songTitle": "Song One", "deviceId": dlna_dev.id,
                })

                for route, payload in (
                    ("/api/player/play", {"accountId": "acc1", "deviceId": "dev1", "playlistId": 1, "songId": 102}),
                    ("/api/player/next", {"accountId": "acc1", "deviceId": "dev1"}),
                    ("/api/player/toggle", {"accountId": "acc1", "deviceId": "dev1"}),
                ):
                    st, body = _wsgi_call(wsgi, "POST", route, body=payload)
                    self.assertEqual((st, body.get("errorCode")), (409, "OTHER_MODE_PLAYING"), route)
                    self.assertEqual(api.local.active_for_mac("aabbccddeeff")["mode"], "local")

                st, _ = _wsgi_call(wsgi, "POST", "/api/player/play",
                                   body={"accountId": "acc1", "deviceId": "dev1", "playlistId": 1, "songId": 102,
                                         "confirmTakeover": True})
                self.assertEqual(st, 200)
                self.assertIsNone(api.local.active_for_mac("aabbccddeeff"))

                # 3. Cloud paused -> DLNA takes over silently without confirmation; DLNA pause/paused-seek stay silent.
                st, _ = _wsgi_call(wsgi, "POST", "/api/player/toggle", body={"accountId": "acc1", "deviceId": "dev1"})
                self.assertEqual((st, cloud["state"]), (200, "paused"))
                st, body = _wsgi_call(wsgi, "GET", "/api/local/player", query=urlencode({"deviceId": dlna_dev.id}))
                self.assertIsNone(body["otherPlayback"])
                st, _ = _wsgi_call(wsgi, "POST", "/api/local/player/play",
                                   body={"deviceId": dlna_dev.id, "playlistId": 1, "songId": 101})
                self.assertEqual((st, cloud["state"]), (200, "idle"))

                # Pause DLNA, perform paused seek -> must NOT check or release Cloud even if Cloud starts later.
                st, _ = _wsgi_call(wsgi, "POST", "/api/local/player/toggle", body={"deviceId": dlna_dev.id})
                self.assertEqual(st, 200)
                calls.clear()
                st, body = _wsgi_call(wsgi, "POST", "/api/local/player/seek",
                                      body={"deviceId": dlna_dev.id, "position": 42})
                self.assertEqual((st, body.get("seekPending")), (200, True))
                self.assertEqual(calls, [])

                # Resume DLNA via toggle when Cloud is playing -> 409 without confirm, releases Cloud with confirm.
                cloud["state"] = "playing"
                cloud["song"] = tracks[1]
                st, body = _wsgi_call(wsgi, "POST", "/api/local/player/toggle", body={"deviceId": dlna_dev.id})
                self.assertEqual((st, body.get("errorCode")), (409, "OTHER_MODE_PLAYING"))
                st, _ = _wsgi_call(wsgi, "POST", "/api/local/player/toggle",
                                   body={"deviceId": dlna_dev.id, "confirmTakeover": True})
                self.assertEqual((st, cloud["state"]), (200, "idle"))

                # 4. Offline MIoT error and cold ARP resolution never break DLNA playback.
                offline_miot[0] = True
                st, body = _wsgi_call(wsgi, "GET", "/api/local/player", query=urlencode({"deviceId": dlna_dev.id}))
                self.assertEqual(st, 200)
                self.assertIsNone(body["otherPlayback"])
                arp[0] = ""
                def resolve_arp_on_play(*_args, **_kwargs):
                    arp[0] = "aabbccddeeff"
                dlna_dev.play.side_effect = resolve_arp_on_play
                offline_miot[0] = False
                calls.clear()
                st, _ = _wsgi_call(wsgi, "POST", "/api/local/player/play",
                                   body={"deviceId": dlna_dev.id, "playlistId": 1, "songId": 101})
                self.assertEqual(st, 200)
                self.assertIn(("/player/release-to-dlna", {"mac": "aabbccddeeff"}), calls)
            finally:
                api.local.close()



if __name__ == "__main__":
    unittest.main()

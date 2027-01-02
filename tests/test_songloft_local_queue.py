"""Regression for L06A DLNA queue state, cross-mode renderer handoff, and MIoT status guards."""
from io import BytesIO, StringIO
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, PropertyMock, patch
from urllib.parse import urlencode

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND = REPO_ROOT / "adapters/songloft/runtime/backend"
PATCHES = REPO_ROOT / "adapters/songloft/patches"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from shared.plugin_runtime import log_utils
from shared.plugin_runtime.security import DataPoolSandbox
with patch.object(sys, "path", [str(BACKEND), str(REPO_ROOT), *sys.path]):
    import app as songloft_app
    import engine as songloft_engine
    import library as _songloft_library  # noqa: F401
    import local_music as _songloft_local_music  # noqa: F401
    from dlna import Device, DlnaError, _index_devices
    import engine as _songloft_engine
    from engine import Engine
    from local_player import LocalPlayer
    from songloft_api import ApiError, Songloft


def _find_node() -> str:
    node = shutil.which("node")
    if node:
        return node
    toolcache = Path("/opt/hostedtoolcache/node")
    if toolcache.is_dir():
        for cand in sorted(toolcache.glob("*/*/bin/node"), reverse=True):
            if cand.is_file():
                return str(cand)
    raise AssertionError("node executable is required for MIoT patch tests")


def _wsgi_call(application, method: str, path: str, *, query: str = "", body: dict | None = None):
    raw = json.dumps(body).encode("utf-8") if body is not None else b""
    captured = {}

    def start_response(status, headers):
        captured["status"] = int(status.split(" ", 1)[0])
        captured["headers"] = dict(headers)

    environ = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "QUERY_STRING": query,
        "REMOTE_USER": "u10001",
        "CONTENT_TYPE": "application/json" if body is not None else "",
        "CONTENT_LENGTH": str(len(raw)) if body is not None else "",
        "wsgi.input": BytesIO(raw),
    }
    chunks = b"".join(application(environ, start_response))
    return captured["status"], json.loads(chunks.decode("utf-8"))


class _FakeEngine:
    base_url = "http://127.0.0.1:18126"

    @staticmethod
    def state():
        return {"running": True}

    @staticmethod
    def local_media_url(base, song_id, peer):
        return f"{base}/api/v1/songs/{song_id}/play?hub_ticket=test"


class _FakeSandbox:
    owner_id = "u10001"

    @staticmethod
    def normalize_logical_and_host_path(path):
        return path, Path(path)


class SongloftShutdownTest(unittest.TestCase):
    @staticmethod
    def _child():
        # Real isolated child with the same stdin-EOF lifetime contract as the engine.
        return subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.buffer.read()"],
                                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL)

    def test_shutdown_signals_child_even_while_launch_holds_lock_or_publishes(self):
        for stage in ("publish", "health", "miot"):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as tmp:
                log_event = Mock()
                engine = Engine(log_event=log_event)
                engine.state_dir = Path(tmp)
                engine.child_dir = engine.state_dir / "engine"
                engine.child_dir.mkdir()
                child = self._child()
                entered = threading.Event()
                release = threading.Event()
                errors = []

                def spawn(*_args, **_kwargs):
                    if stage == "publish":
                        entered.set()
                        release.wait(3)
                    return child

                def activate_miot(*_args):
                    if stage == "miot":
                        entered.set()
                        child.wait(timeout=3)

                def health(*_args, **_kwargs):
                    if stage == "miot":
                        return
                    entered.set()
                    child.wait(timeout=3)  # only EOF lets the simulated health call stop
                    raise OSError("synthetic engine stopped")

                def launch():
                    try:
                        engine.start()
                    except RuntimeError as exc:
                        errors.append(str(exc))

                thread = threading.Thread(target=launch, daemon=True)
                try:
                    with patch.dict(os.environ, {"NAS_USER_ID": "u10001"}), \
                            patch.object(_songloft_engine, "resolve_data_owner_identity", return_value=(1, 1, [])), \
                            patch.object(_songloft_engine.os, "chown", create=True), \
                            patch.object(_songloft_engine.socket, "socket"), \
                            patch.object(_songloft_engine.subprocess, "Popen", side_effect=spawn), \
                            patch.object(_songloft_engine, "_call", side_effect=health) as call, \
                            patch.object(_songloft_engine, "_activate_miot", side_effect=activate_miot) as activate:
                        thread.start()
                        self.assertTrue(entered.wait(2))
                        start = time.monotonic()
                        engine.begin_shutdown()
                        self.assertLess(time.monotonic() - start, 1)
                        release.set()
                        thread.join(3)
                        self.assertFalse(thread.is_alive())
                        self.assertEqual(child.wait(timeout=2), 0)
                        self.assertIsNone(engine.process)
                        self.assertEqual(errors, ["Songloft 正在停止"])
                        self.assertEqual(engine.error, "")
                        log_event.assert_not_called()
                        if stage == "miot":
                            activate.assert_called_once()
                        else:
                            activate.assert_not_called()
                        if stage == "publish":
                            call.assert_not_called()
                        engine.close()
                finally:
                    release.set()
                    if child.poll() is None:
                        child.kill()
                    child.wait(timeout=3)
                    child.stdin.close()
                    thread.join(3)

    def test_managed_shutdown_child_wait_uses_original_remaining_budget(self):
        engine = Engine()
        child = Mock()
        engine.process = child
        with patch.object(_songloft_engine.time, "monotonic", return_value=100.0):
            engine.begin_shutdown()
        # HTTP draining has already consumed 15 seconds; repeating the hook
        # through close() must not reset the service-wide 29-second budget.
        with patch.object(_songloft_engine.time, "monotonic", return_value=115.0):
            engine.close()
        child.wait.assert_called_once_with(timeout=14.0)
        child.kill.assert_not_called()

        # A regular manual stop/restart still gets the original 17 seconds.
        normal = Engine()
        normal.process = Mock()
        child = normal.process
        normal._stop_child()
        child.wait.assert_called_once_with(timeout=17.0)

        # Once the service budget is exhausted, escalate rather than restart
        # the 17-second grace wait. Let the existing systemd limit handle the
        # exceptional case in which even forced process termination fails.
        engine.process = child = Mock()
        child.wait.side_effect = [subprocess.TimeoutExpired("songloft", 0.0), 0]
        with patch.object(_songloft_engine.time, "monotonic", return_value=130.0):
            engine.close()
        self.assertEqual(child.wait.call_args_list[0].kwargs, {"timeout": 0.0})
        child.kill.assert_called_once_with()

    def test_early_eof_releases_inflight_songloft_http_request(self):
        engine = Engine()
        child = self._child()
        engine.process = child
        api = object.__new__(Songloft)
        api.engine, api.port = engine, 18126
        entered = threading.Event()
        errors = []

        def response():
            entered.set()
            child.wait(timeout=3)
            raise OSError("synthetic peer stopped")

        def request():
            try:
                api._request("GET", "/fixture", None, "")
            except ApiError as exc:
                errors.append(exc.status)

        thread = threading.Thread(target=request, daemon=True)
        try:
            with patch("songloft_api.http.client.HTTPConnection") as connection:
                connection.return_value.getresponse.side_effect = response
                thread.start()
                self.assertTrue(entered.wait(2))
                engine.begin_shutdown()
                thread.join(3)
                self.assertFalse(thread.is_alive())
                self.assertEqual(errors, [503])
                engine.close()
                self.assertEqual(child.returncode, 0)
        finally:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=3)
            child.stdin.close()
            thread.join(3)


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

    def test_engine_supervisor_persists_distinct_failures_and_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            logger = log_utils.configure_service_logger("songloft", log_dir=root / "logs", root=root,
                                                        level="INFO", stream=StringIO(), dedup_window_sec=3600)
            self.addCleanup(log_utils._close_handlers, logger)
            controller = songloft_engine.Engine(log_event=songloft_app._songloft_log)
            controller.child_dir = MagicMock()
            controller.child_dir.is_dir.return_value = controller.child_dir.samefile.return_value = True
            children = [Mock() for _ in range(8)]
            for child, rc in zip(children, (7, 7, 42, None, None, None, None, None)):
                child.poll.return_value = rc

            # Three attempts terminate during startup. The fourth reaches MIoT
            # but receives an upstream error. The next two return invalid
            # login payloads (same diagnostic reason), then recovery succeeds.
            def response(status, value=None):
                return Mock(status=status, read=Mock(return_value=json.dumps(value).encode()))
            lock = json.loads((REPO_ROOT / "upstreams.lock.json").read_text(encoding="utf-8"))
            packaged_version = lock["releaseAssets"]["songloftMiot"]["hubVersion"]
            active = {"plugins": [{"entry_path": "miot", "version": packaged_version,
                                   "status": "active"}]}
            healthy = [response(200, {}), response(200, {"access_token": "synthetic-secret-token"}),
                       response(200, active), response(200, {})]
            responses = [response(200, {}), response(503),
                         response(200, {}), response(200, {"synthetic-secret-key": "synthetic-secret-value"}),
                         response(200, {}), response(200, {"access_token": []}), *healthy, *healthy]
            waits = 0

            def next_retry(_):
                nonlocal waits
                waits += 1
                if waits == 7:
                    children[6].poll.return_value = -9  # Death after readiness.
                if waits == 8:
                    controller.closed.set()

            with patch.dict(os.environ, {"NAS_USER_ID": "u01"}), \
                    patch.object(songloft_engine, "resolve_data_owner_identity", return_value=(1, 1, [])), \
                    patch.object(songloft_engine.os, "chown"), patch.object(songloft_engine.socket, "socket"), \
                    patch.object(songloft_engine.Engine, "login_password", new_callable=PropertyMock,
                                 return_value="synthetic-secret-password"), \
                    patch.object(songloft_engine.subprocess, "Popen", side_effect=children) as launch, \
                    patch.object(songloft_engine.http.client, "HTTPConnection") as http, \
                    patch.object(controller.closed, "wait", side_effect=next_retry):
                http.return_value.getresponse.side_effect = responses
                controller._supervise()
            self.assertTrue(controller.state()["running"])
            self.assertEqual(controller.error, "")
            self.assertEqual(launch.call_count, 8)
            self.assertTrue(all(call.kwargs["stdout"] == call.kwargs["stderr"] == subprocess.DEVNULL
                                for call in launch.call_args_list))
            for handler in logger.handlers:
                handler.flush()
            lines = (root / "logs/songloft.log").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 7)
            for line, event, fields in zip(lines,
                    ("songloft_engine_start_failed", "songloft_engine_start_failed",
                     "songloft_engine_start_failed", "songloft_engine_start_failed", "songloft_engine_ready",
                     "songloft_engine_unexpected_exit", "songloft_engine_ready"),
                    (("stage=health", "rc=7"), ("stage=health", "rc=42"),
                     ("stage=miot", "http_status=503"), ("stage=miot", "reason=invalid_login_response"),
                     ("recovered=true",),
                     ("rc=-9",), ("recovered=true",))):
                self.assertIn("event=" + event, line)
                for item in fields:
                    self.assertIn(item, line)
            self.assertNotIn("synthetic-secret", "\n".join(lines))

    def test_miot_setup_rejects_invalid_responses_at_json_consumption(self):
        login = {"access_token": "synthetic-secret-token"}
        miot = {"entry_path": "miot", "version": songloft_engine.MIOT_VERSION}
        package = Mock()
        package.read_bytes.return_value = b"synthetic-package"
        for payloads, reason in (
                ([b"{invalid JSON"], "invalid_json"),
                ([None], "invalid_login_response"),
                ([login, {"plugins": [{}]}, {}], "invalid_plugin_list"),
                ([login, {"plugins": [miot]}, {}], "invalid_plugin_response"),
                ([login, {"plugins": [{**miot, "status": "inactive", "id": []}]}, {}],
                 "invalid_plugin_response"),
                ([login, {"plugins": []}, {"success": 1, "results": []}, {}],
                 "invalid_upload_response")):
            with self.subTest(reason=reason), patch.object(songloft_engine.http.client, "HTTPConnection") as http:
                http.return_value.getresponse.side_effect = [
                    Mock(status=200, read=Mock(return_value=value if isinstance(value, bytes)
                                              else json.dumps(value).encode())) for value in payloads
                ]
                with self.assertRaises(songloft_engine._EngineResponseError) as error:
                    songloft_engine._activate_miot(1, "synthetic-secret-password", package)
                self.assertEqual(error.exception.reason, reason)
                self.assertNotIn("synthetic-secret", str(error.exception))

        # A normal install followed by activation still accepts an upstream string ID.
        with patch.object(songloft_engine.http.client, "HTTPConnection") as http:
            payloads = [login, {"plugins": []}, {"success": 1, "results": [
                {"plugin": {"status": "inactive", "id": "3"}}]}, {}, {}]
            http.return_value.getresponse.side_effect = [
                Mock(status=200, read=Mock(return_value=json.dumps(value).encode())) for value in payloads
            ]
            songloft_engine._activate_miot(1, "synthetic-secret-password", package)
            self.assertEqual(http.return_value.request.call_args_list[-2].args[:2],
                             ("POST", "/api/v1/jsplugins/3/enable"))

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

    def test_renderer_mac_validates_arp_flags_and_format(self):
        device = Device("dlna:1", "Speaker", "192.168.31.20", "192.168.31.70",
                        "http://192.168.31.20/ctl", "urn:schemas-upnp-org:service:AVTransport:1")
        header = "IP address       HW type     Flags       HW address            Mask     Device\n"
        with patch("dlna.Path.read_text", return_value=header + "192.168.31.20 0x1 0x2 AA:BB:CC:DD:EE:FF * br-lan\n"):
            self.assertEqual(device.renderer_mac(), "aabbccddeeff")
        with patch("dlna.Path.read_text", return_value=header + "192.168.31.20 0x1 0x0 AA:BB:CC:DD:EE:FF * br-lan\n"):
            self.assertEqual(device.renderer_mac(), "")
        with patch("dlna.Path.read_text", return_value=header + "192.168.31.20 0x1 bad 00:00:00:00:00:00 * br-lan\n"):
            self.assertEqual(device.renderer_mac(), "")
        with patch("dlna.Path.read_text", return_value=header + "192.168.31.20 0x1 0x2 ff:ff:ff:ff:ff:ff * br-lan\n"):
            self.assertEqual(device.renderer_mac(), "")
        with patch("dlna.Path.read_text", side_effect=OSError):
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
        with patch("local_player.threading.Thread.start"):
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

    def test_miot_patches_idle_guard_and_lazy_mac_release(self):
        script = "\n".join([
            (PATCHES / "miot-paused-seek.js").read_text(encoding="utf-8"),
            (PATCHES / "miot-observed-position.js").read_text(encoding="utf-8"),
            (PATCHES / "miot-renderer-handoff.js").read_text(encoding="utf-8"),
            r"""
            const assert = require("node:assert/strict");
            async function run() {
              // 1. An idle Cloud manager never reports playing even if MiNA cache has a foreign playing sample.
              const idleManager = {
                state: "idle",
                hubSeekYielded: false,
                streamStartedAtMs: 0,
                getStatus: () => ({
                  state: "idle", play_mode: "order", playlist_id: 9, playlist_name: "Old",
                  current_song: { id: 1, title: "Old Track", artist: "A" }, position: 33, duration: 180,
                }),
                getCurrentSong: () => ({ id: 1, title: "Old Track" }),
                getStreamSeekOffsetSec: () => 0,
                getPlaybackSpeed: () => 1,
                getPlaybackRevision: () => 1,
                matchDeviceStream: () => "foreign",
              };
              const cached = new Map([["acc:dev", { state: "playing", position: 44, positionFromDevice: true, volume: 35 }]]);
              const inflight = new Map();
              const rawInflight = new Map();
              let readCalled = 0;
              hubStatusContexts.set("acc:dev", { started: 0, songId: 1, state: "playing" });
              const idleRes = await hubReadPlayerStatus(
                { getOrCreate: async () => idleManager }, {}, "acc", "dev", cached, inflight, rawInflight,
                async () => { readCalled++; return {}; }, async () => {}
              );
              assert.equal(readCalled, 0);
              assert.equal(idleRes.state, "idle");
              assert.equal(idleRes.current_song, undefined);
              assert.equal(idleRes.playlist_name, "");
              assert.equal(idleRes.volume, 35);
              assert.equal(hubStatusContexts.has("acc:dev"), false);

              // 2. Lazy MAC sync on release-to-dlna + clearing persisted anchor when manager is unloaded.
              const accounts = [{ id: "acc", devices: [{ device_id: "dev", hub_renderer_mac: "", resume_state: "paused" }] }];
              const updated = [];
              let persisted = 0;
              let prepared = 0;
              const singleManager = {
                state: "playing",
                playbackEpoch: 3,
                hubPausedSeek: { position: 10 },
                hubStream: { native: true },
                streamStartedAtMs: 123,
                hubSeekYielded: false,
                getTargets: () => [{ account_id: "acc", device_id: "dev" }],
                getStatus: () => ({
                  state: singleManager.state,
                  current_song: singleManager.state === "idle" ? undefined : { id: 5, title: "Cloud Track" },
                }),
                prepareForNewPlayback: () => { prepared++; singleManager.state = "idle"; },
                persistState: async () => { persisted++; },
              };
              // Multi-speaker groups must never match or be retired as a single renderer.
              accounts.push({ id: "acc2", devices: [{ device_id: "dev2", hub_renderer_mac: "112233445566", resume_state: "playing" }] });
              let groupPrepared = 0;
              const groupManager = {
                getTargets: () => [{ account_id: "acc2", device_id: "dev2" }, { account_id: "acc2", device_id: "dev3" }],
                getStatus: () => ({ state: "playing", current_song: { id: 6, title: "Group Track" } }),
                prepareForNewPlayback: () => { groupPrepared++; },
              };
              let loaded = { "acc:dev": singleManager, "acc2:dev2": groupManager };
              const managers = {
                get: (a, d) => loaded[a + ":" + d] || null,
                resolveTargetSync: (a, d) => ({ targets: d === "dev" ? [{ account_id: a, device_id: d }] : [{}, {}] }),
              };
              const config = {
                getAccounts: async () => accounts,
                getDevices: async (a) => accounts.find(x => x.id === a)?.devices || [],
                updateDevice: async (a, d, patch) => updated.push([a, d, patch]),
              };
              let deviceSyncs = 0;
              const service = {
                getClient: (a) => a === "acc" ? {} : null,
                getDevices: async () => { deviceSyncs++; accounts[0].devices[0].hub_renderer_mac = "aabbccddeeff"; return accounts[0].devices; },
              };
              assert.equal((await hubCloudActiveForMac(managers, config, service, "112233445566")).active, false);
              await hubReleaseToDlna(managers, config, service, "112233445566", cached, inflight, rawInflight);
              assert.equal(groupPrepared, 0);
              const activeBefore = await hubCloudActiveForMac(managers, config, service, "AA:BB:CC:DD:EE:FF");
              assert.equal(deviceSyncs, 1);
              assert.equal(activeBefore.active, true);
              assert.equal(activeBefore.songTitle, "Cloud Track");

              inflight.set("acc:dev", Promise.resolve());
              rawInflight.set("acc:dev", Promise.resolve());
              await hubReleaseToDlna(managers, config, service, "aabbccddeeff", cached, inflight, rawInflight);
              assert.equal(prepared, 1);
              assert.equal(persisted, 1);
              assert.equal(singleManager.playbackEpoch, 4);
              assert.equal(singleManager.hubSeekYielded, true);
              assert.equal(cached.has("acc:dev"), false);
              assert.equal(inflight.has("acc:dev"), false);
              assert.equal(rawInflight.has("acc:dev"), false);
              assert.equal((await hubCloudActiveForMac(managers, config, service, "aabbccddeeff")).active, false);

              // Unloaded manager still clears persisted resume anchor on disk.
              loaded = {};
              await hubReleaseToDlna(managers, config, service, "aabbccddeeff", cached, inflight, rawInflight);
              assert.equal(updated.length, 1);
              assert.equal(updated[0][2].resume_state, "");

              // 3. MAC sync deduplicates in-flight calls, retries after rejection, and respects cooldown.
              const realNow = Date.now;
              try {
                let fakeNow = 1_000_000;
                Date.now = () => fakeNow;
                const retryAccount = { id: "acc-retry", devices: [{ device_id: "dev-r" }] };
                const retryConfig = {
                  getAccounts: async () => [retryAccount],
                  getDevices: async () => retryAccount.devices,
                  updateDevice: async () => {},
                };
                let calls = 0;
                let releaseFirst;
                const retryService = {
                  getClient: () => ({}),
                  getDevices: () => {
                    calls += 1;
                    if (calls === 1) {
                      return new Promise((_, reject) => { releaseFirst = () => reject(new Error("transient")); });
                    }
                    if (calls === 2) {
                      return Promise.resolve(retryAccount.devices);
                    }
                    retryAccount.devices[0].hub_renderer_mac = "ccddeeff0011";
                    return Promise.resolve(retryAccount.devices);
                  },
                };
                const inflightA = hubEnsureRendererMacs(retryConfig, retryService, "acc-retry");
                const inflightB = hubEnsureRendererMacs(retryConfig, retryService, "acc-retry");
                await Promise.resolve();
                await Promise.resolve();
                assert.equal(calls, 1);
                releaseFirst();
                await Promise.all([inflightA, inflightB]);
                assert.equal(hubMacSyncPromises.has("acc-retry"), false);
                assert.equal(hubMacSyncCooldownUntil.has("acc-retry"), false);

                // Rejection did not set cooldown, so the next call retries immediately.
                await hubEnsureRendererMacs(retryConfig, retryService, "acc-retry");
                assert.equal(calls, 2);
                assert.equal(hubMacSyncPromises.has("acc-retry"), false);

                // A resolved call that still lacks a MAC enters cooldown for 60s.
                fakeNow += HUB_MAC_SYNC_COOLDOWN_MS - 1;
                await hubEnsureRendererMacs(retryConfig, retryService, "acc-retry");
                assert.equal(calls, 2);

                // After cooldown expires, a subsequent sync runs and populates the MAC.
                fakeNow += 2;
                await hubEnsureRendererMacs(retryConfig, retryService, "acc-retry");
                assert.equal(calls, 3);
                assert.equal(retryAccount.devices[0].hub_renderer_mac, "ccddeeff0011");
              } finally {
                Date.now = realNow;
              }
            }
            run().catch(err => { console.error(err); process.exit(1); });
            """,
        ])
        subprocess.run([_find_node(), "-e", script], check=True)

    def test_storage_dirs_list_and_create_subdirectory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sandbox = DataPoolSandbox(root / "pool", "u10001", require_ready=True)
            (sandbox.data_root / "Music" / "HiRes").mkdir(parents=True)
            (sandbox.data_root / "Podcasts").mkdir(parents=True)
            api = Songloft(_FakeEngine(), sandbox)
            wsgi = songloft_app.create_application(api)
            try:
                logical_root = sandbox.default_logical_root
                st, body = _wsgi_call(wsgi, "GET", "/api/storage/dirs")
                self.assertEqual(st, 200)
                self.assertEqual(body["root"], logical_root)
                self.assertEqual(
                    body["directories"],
                    [logical_root, f"{logical_root}/Music", f"{logical_root}/Podcasts"],
                )

                st, music_body = _wsgi_call(
                    wsgi,
                    "GET",
                    "/api/storage/dirs",
                    query=urlencode({"parent": f"{logical_root}/Music"}),
                )
                self.assertEqual(st, 200)
                self.assertEqual(music_body["root"], logical_root)
                self.assertEqual(
                    music_body["directories"],
                    [f"{logical_root}/Music", f"{logical_root}/Music/HiRes"],
                )

                st, created = _wsgi_call(
                    wsgi,
                    "POST",
                    "/api/storage/dirs",
                    body={"parent": f"{logical_root}/Music", "name": "Live"},
                )
                self.assertEqual(st, 200)
                self.assertEqual(created["path"], f"{logical_root}/Music/Live")
                self.assertIn(f"{logical_root}/Music/Live", created["directories"])

                for bad_name in ("NUL", " leading"):
                    st, err_body = _wsgi_call(
                        wsgi,
                        "POST",
                        "/api/storage/dirs",
                        body={"parent": logical_root, "name": bad_name},
                    )
                    self.assertEqual(
                        (st, err_body.get("errorCode")),
                        (400, "INVALID_SUBFOLDER_NAME"),
                        bad_name,
                    )

                for bad_body in ({"name": "Valid"}, {"parent": "  ", "name": "Valid"}):
                    st, _ = _wsgi_call(wsgi, "POST", "/api/storage/dirs", body=bad_body)
                    self.assertEqual(st, 400, bad_body)

                st, dup_body = _wsgi_call(
                    wsgi,
                    "POST",
                    "/api/storage/dirs",
                    body={"parent": f"{logical_root}/Music", "name": "live"},
                )
                self.assertEqual((st, dup_body.get("errorCode")), (409, "SUBFOLDER_CASE_CONFLICT"))

                st, oob_body = _wsgi_call(
                    wsgi,
                    "POST",
                    "/api/storage/dirs",
                    body={"parent": "/etc", "name": "Valid"},
                )
                self.assertEqual((st, oob_body.get("errorCode")), (403, "SYSTEM_PARTITION_DENIED"))
            finally:
                api.local.close()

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

        with patch("local_player.time.sleep", side_effect=controlled_sleep):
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
            with patch("local_player.threading.Thread.start"):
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

    def test_library_read_only_calls_run_concurrently_during_blocked_store(self):
        sandbox = _FakeSandbox()
        sandbox.default_logical_root = "/nas/pool0/u10001/data"
        api = Songloft(_FakeEngine(), sandbox)
        slow_entered = threading.Event()

        def fake_call(path, *, method="GET", data=None, image=False, timeout=40):
            if path == "/settings/music-path":
                return {"path": "music", "hub_sources": ["/nas/pool0/u10001/data/Music"], "hub_include_video": False}
            if path == "/scan/progress":
                return {"status": "scanning", "total_files": 50, "scanned_files": 12, "failed_files": 0}
            if path == "/hub/library":
                route = data["route"]
                if route == "songs":
                    slow_entered.set()
                    time.sleep(0.5)
                    return {"result": {"songs": []}}
                if route == "count":
                    return {"result": 12}
                if route == "playlists":
                    return {"result": [{"id": 1, "name": "Demo"}]}
            raise AssertionError(f"Unexpected call: {method} {path}")

        api.call = fake_call
        # Prime one-time migration before launching the slow call.
        self.assertEqual(api.library.get("/api/library/playlists", {}), [{"id": 1, "name": "Demo"}])

        slow_result = {}

        def run_slow():
            slow_result["songs"] = api.library.get("/api/library/songs", {})

        worker = threading.Thread(target=run_slow, daemon=True)
        worker.start()
        self.assertTrue(slow_entered.wait(2.0))
        try:
            t0 = time.perf_counter()
            progress = api.library.get("/api/library/scan/progress", {})
            playlists = api.library.get("/api/library/playlists", {})
            elapsed = time.perf_counter() - t0
            self.assertEqual(progress["local_song_count"], 12)
            self.assertEqual(playlists, [{"id": 1, "name": "Demo"}])
            self.assertLess(elapsed, 0.2)
        finally:
            worker.join(2.0)
            self.assertFalse(worker.is_alive())
            self.assertEqual(slow_result["songs"], {"songs": []})

    def test_library_migration_runs_once_per_session_and_resets_on_engine_stop(self):
        class _ToggleEngine(_FakeEngine):
            def __init__(self):
                self.running = True

            def state(self):
                return {"running": self.running}

            def start(self):
                self.running = True

            def stop(self):
                self.running = False

        engine = _ToggleEngine()
        sandbox = _FakeSandbox()
        sandbox.default_logical_root = "/nas/pool0/u10001/data"
        api = Songloft(engine, sandbox)
        music_path_cfg = {"path": "/nas/pool0/u10001/data/Music"}
        calls = []

        def fake_call(path, *, method="GET", data=None, image=False, timeout=40):
            calls.append((method, path))
            if path == "/settings/music-path":
                if method == "PUT":
                    music_path_cfg.clear()
                    music_path_cfg.update(data)
                return dict(music_path_cfg)
            if path == "/scan/progress":
                return {"status": "idle", "total_files": 0, "scanned_files": 0, "failed_files": 0}
            if path == "/hub/library":
                return {"result": 5 if data["route"] == "count" else []}
            raise AssertionError(f"Unexpected call: {method} {path}")

        api.call = fake_call

        api.library.get("/api/library/playlists", {})
        api.library.get("/api/library/songs", {})
        api.library.get("/api/library/scan/progress", {})
        self.assertEqual(calls.count(("GET", "/settings/music-path")), 1)
        self.assertEqual(calls.count(("PUT", "/settings/music-path")), 1)
        self.assertEqual(music_path_cfg["hub_sources"], ["/nas/pool0/u10001/data/Music"])

        # Stopping and restarting the engine resets the cached migration flag.
        api.post("/api/engine/stop", {})
        api.post("/api/engine/start", {})
        api.library.get("/api/library/playlists", {})
        self.assertEqual(calls.count(("GET", "/settings/music-path")), 2)
        self.assertEqual(calls.count(("PUT", "/settings/music-path")), 1)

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
        with patch("local_player.threading.Thread.start"):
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
        with patch("local_player.threading.Thread.start"):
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
        with patch("local_player.threading.Thread.start"):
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
        with patch("local_player.threading.Thread.start"):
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

        with patch("local_player.time.sleep", side_effect=stepped_sleep):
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
        with patch("local_player.threading.Thread.start"):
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

        with patch("local_player.time.sleep", side_effect=stepped_sleep2):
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

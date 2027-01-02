"""Songloft shutdown, engine supervisor, MIoT patches, storage, and library concurrency tests."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock, Mock, PropertyMock, patch
from urllib.parse import urlencode

from tests.songloft_test_helpers import (
    ApiError,
    DataPoolSandbox,
    Engine,
    PATCHES,
    REPO_ROOT,
    Songloft,
    _FakeEngine,
    _FakeSandbox,
    _find_node,
    _songloft_engine,
    _wsgi_call,
    log_utils,
    songloft_app,
    songloft_engine,
)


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
            with patch("xmhub_songloft.songloft_api.http.client.HTTPConnection") as connection:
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



class SongloftEngineAndMiotTest(unittest.TestCase):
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



if __name__ == "__main__":
    unittest.main()

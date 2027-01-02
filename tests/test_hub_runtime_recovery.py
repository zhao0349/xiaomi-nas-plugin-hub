from __future__ import annotations
import contextlib
import asyncio
import base64
import hashlib
import gzip
import tarfile
import http.server
import socket
import subprocess
import threading
import time
import urllib.request
from unittest.mock import AsyncMock
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from hub import auto_updater as au_mod
from hub.auto_updater import AutoUpdater
from hub.cli import main as cli_main
from shared.plugin_runtime.operations import HubOperationCoordinator
from shared.plugin_runtime.security import DataPoolSandbox, SecurityBoundaryError, atomic_write_private_json
from hub.server import HubRequestHandler, HubWebServer
from hub.updater import HubUpdater, _unpack, HubUpdateError
from hub.deploy import DeployError
from hub.web_apps import _resolve_same_loopback_redirect
from hub.webapp_proxy import WebAppProxyServer, _rewrite_location_header, rewrite_html_base_href, _rewrite_upstream_set_cookie, _filter_upstream_cookies
from hub import mirror_transport as mt
from hub.web_apps import WebAppStore, WEB_APP_COOKIE_PREFIX
from tests.test_web_apps import _MockTargetHandler
from hub.version import HUB_VERSION


class HubRuntimeRecoveryTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "posix", "POSIX command supervision")
    def test_timeout_cleans_only_the_launched_command_group(self):
        import subprocess
        from shared.plugin_runtime.operations import run_streaming_command
        proc = Mock(pid=123, stdout=None, stderr=None)
        proc.wait.side_effect = [subprocess.TimeoutExpired("tool", 1), 0]
        with (patch("shared.plugin_runtime.operations.subprocess.Popen", return_value=proc) as launch,
              patch("shared.plugin_runtime.operations.os.killpg") as stop):
            with self.assertRaises(SecurityBoundaryError):
                run_streaming_command(["fixture"], timeout_sec=1)
        self.assertTrue(launch.call_args.kwargs["start_new_session"])
        self.assertEqual(stop.call_args.args[0], proc.pid)

    def test_external_query_keeps_business_labels_but_not_padded_reserved_fields(self):
        from hub.native_entry import _sanitize_forwarded_query
        self.assertEqual(_sanitize_forwarded_query("q=red+shoes&%20token%20=placeholder", app_id="example"),
                         "q=red+shoes")

    def test_proxy_relays_chunk_extensions_with_optional_whitespace(self):
        async def relay():
            reader = asyncio.StreamReader()
            reader.feed_data(b"4 ;name=value\r\ndata\r\n0\t;done\r\n\r\n")
            reader.feed_eof()
            writer = Mock(drain=AsyncMock())
            await WebAppProxyServer._pump_chunked_stream(reader, writer)
            return b"".join(call.args[0] for call in writer.write.call_args_list)
        self.assertEqual(asyncio.run(relay()), b"4\r\ndata\r\n0\r\n\r\n")
        for size in (b"+4;name", b" 4;name", b"G;name", b"4 "):
            with self.subTest(size=size), self.assertRaises(ValueError):
                WebAppProxyServer._chunk_length(size + b"\r\n")

    def test_proxy_uses_final_response_after_early_hints(self):
        async def scenario():
            reader = asyncio.StreamReader()
            reader.feed_data(b"HTTP/1.1 103 Early Hints\r\n\r\nHTTP/1.1 200 OK\r\nContent-Length: 3\r\n\r\nyes")
            reader.feed_eof()
            client_in = asyncio.StreamReader()
            client_in.feed_eof()
            client_out, app_out = Mock(), Mock()
            client_out.drain, app_out.drain = AsyncMock(), AsyncMock()
            instance = object.__new__(WebAppProxyServer)
            args = dict(client_reader=client_in, client_writer=client_out, upstream_reader=reader,
                        upstream_writer=app_out, method="GET", upstream_path="/", req_headers=[],
                        header_map={}, req_content_length=0, has_te=False,
                        card={"openMode":"proxy_direct"}, public_app_prefix="/app/", client_host="nas",
                        target_port=19999, is_https=False, ws_expected_accept=None, renew_cookie_hdr=None)
            await instance._relay_exchange(**args)
            output = b"".join(c.args[0] for c in client_out.write.call_args_list)
            self.assertTrue(output.startswith(b"HTTP/1.1 200 "))
            self.assertTrue(output.endswith(b"yes"))
        asyncio.run(scenario())

    def _auto(self, root, hub_updater=None, **clocks):
        installer = SimpleNamespace(hub_root=root, root=root, installed=lambda: {})
        return AutoUpdater(installer=installer, hub_updater=hub_updater or Mock(),
            distribution=Mock(), operation_coordinator=HubOperationCoordinator(), online_catalog=False,
            load_sampler=Mock(sample=Mock(return_value=None)), monotonic_clock=lambda: 100.0,
            plugin_health_prober=Mock(), **clocks)

    def test_pending_async_update_reconciles_without_restart(self):
        # During the quiet window, the status page also probes the update unit.
        # Model worker state per tick, not per read, in both time windows.
        for hour in (2, 12):
            with self.subTest(hour=hour), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                hub_update = HubUpdater(SimpleNamespace(hub_root=root, root=root, execute_system=False))
                au = self._auto(root, hub_update, wall_clock=lambda: hour * 3600, local_time_fn=time.gmtime)
                pending = {"fromVersion": HUB_VERSION, "toVersion": "99.0.0", "startedAt": 1}
                au._state["pendingAutoHub"] = pending
                atomic_write_private_json(hub_update._state_file, {"status": "installing"})
                with patch.object(hub_update, "_update_unit_active") as probe:
                    # The systemctl probe fails, recovers, then confirms that the worker stopped.
                    for error in (OSError("unavailable"), None):
                        probe.side_effect = error
                        probe.return_value = True
                        before = probe.call_count
                        au.run_once()
                        self.assertEqual(probe.call_count - before, 1)
                        self.assertFalse(au.status()["history"])
                        self.assertEqual(au._state["pendingAutoHub"], pending)
                        self.assertFalse(au._state["failures"])
                    probe.side_effect = None
                    probe.return_value = False
                    before = probe.call_count
                    au.run_once()
                    au.run_once()
                    self.assertEqual(probe.call_count - before, 1)
                self.assertIsNone(au._state["pendingAutoHub"])
                self.assertEqual(au._state["failures"]["hub"]["count"], 1)
                self.assertEqual([h["status"] for h in au.status()["history"]], ["failed"])

    def test_pending_async_failure_reconciles_after_manual_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hub_update = HubUpdater(SimpleNamespace(hub_root=root, root=root, execute_system=False))
            au = self._auto(root, hub_update)
            au._state["pendingAutoHub"] = {"fromVersion": HUB_VERSION, "toVersion": "99.0.0", "startedAt": 1}
            atomic_write_private_json(hub_update._state_file, {"status": "failed", "message": "fixture failure"})
            # A manual update check can replace the failed worker status with "available".
            with (patch("hub.updater._trust_anchor", return_value=root / "public.pem"),
                  patch("hub.updater._stable_release", return_value=({"version": "99.0.0"}, "", "e" * 64))):
                self.assertEqual(hub_update.check()["status"], "available")
            au.run_once()
            au.run_once()
            self.assertIsNone(au._state["pendingAutoHub"])
            self.assertEqual(au._state["failures"]["hub"]["count"], 1)
            self.assertEqual([h["status"] for h in au.status()["history"]], ["failed"])

    def test_auto_state_persist_keeps_health_activity_and_probe_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            au = self._auto(Path(tmp))
            au._last_profile_plugin_probe_mono = 95.0
            au._last_plugin_activity_at = 99.0
            au._persist_state_locked()
            self.assertEqual((au._last_profile_plugin_probe_mono, au._last_plugin_activity_at), (95.0,99.0))

    def test_corrupt_auto_update_state_disables_automatic_install_not_hub(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "update" / au_mod.STATE_FILENAME
            config = root / "update" / au_mod.CONFIG_FILENAME
            state.parent.mkdir()
            atomic_write_private_json(config, {"autoUpdateHub": True, "autoUpdatePlugins": True})
            state.write_text("{", encoding="utf-8")
            au = self._auto(root)
            self.assertEqual(au.get_config(), {"autoUpdateHub": False, "autoUpdatePlugins": False, "includeThirdPartySources": False})
            self.assertEqual(state.read_text(), "{")
            self.assertFalse(json.loads(config.read_text())["autoUpdateHub"])
            au.run_once()
            state.unlink()
            config.write_text("{", encoding="utf-8")
            self.assertFalse(self._auto(root).get_config()["autoUpdateHub"])

    def test_damaged_auto_fields_do_not_break_startup_or_enable_unattended_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "update" / au_mod.CONFIG_FILENAME
            state = root / "update" / au_mod.STATE_FILENAME
            atomic_write_private_json(config, {"autoUpdateHub": True})
            data = {"history": [None, {"status": "skipped", "targetName": "fixture"}],
                    "totalSampleHours": float("inf"), "lastCheckAt": True, "nextCheckAt": float("nan")}
            data["hourlyBuckets"] = [
                {"samples": True, "activityScore": 1, "loadEwma": 1},
                {"samples": 1, "activityScore": float("inf"), "loadEwma": float("nan")},
                *[{"samples": 1, "activityScore": 0.5, "loadEwma": 1} for _ in range(22)],
            ]
            atomic_write_private_json(state, data)
            updater = self._auto(root)
            buckets = updater._state["hourlyBuckets"]
            self.assertEqual(buckets[:2], au_mod._default_buckets()[:2])
            self.assertEqual(buckets[2], data["hourlyBuckets"][2])
            status = updater.status()
            self.assertTrue(status["config"]["autoUpdateHub"])
            self.assertEqual(status["idleProfile"]["sampleHours"], 0)
            self.assertIsNone(status["lastCheckAt"])
            self.assertIsNone(status["nextCheckAt"])
            self.assertEqual(status["summary"]["lastOutcome"]["status"], "skipped")
            atomic_write_private_json(state, {**data,
                "pendingAutoHub": {"fromVersion": HUB_VERSION, "toVersion": "99.0.0"},
                "failures": {"hub": {"version": "99.0.0", "count": "unknown", "paused": False}}})
            status = self._auto(root, Mock(status=Mock(return_value={"status":"idle"}))).status()
            self.assertFalse(status["config"]["autoUpdateHub"])
            self.assertFalse(json.loads(config.read_text())["autoUpdateHub"])

    def test_corrupt_operation_history_does_not_block_new_operations(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "operations-state.json"
            state.write_text("{", encoding="utf-8")
            ops = HubOperationCoordinator(state_file=state)
            common = dict(kind="install", target="demo", resource_key="demo",
                          lock_scopes=["host:lifecycle"], title="Demo", initial_stage="start")
            def fail(_):
                raise RuntimeError("ordinary failure")
            with self.assertRaises(RuntimeError):
                ops.run_operation(**common, runner_fn=fail,
                                  error_mapper=lambda _: (_ for _ in ()).throw(ValueError("mapper failed")))
            st, result = ops.run_operation(**common, runner_fn=lambda _: {"ok": True})
            self.assertEqual(st, 200)
            self.assertTrue(result["ok"])

    def test_corrupted_update_status_blocks_second_job_while_active(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manager = HubUpdater(SimpleNamespace(hub_root=root))
            state = manager._state_file
            state.parent.mkdir()
            state.write_text("{", encoding="utf-8")
            with patch.object(manager, "_update_unit_active", return_value=True):
                self.assertEqual(manager._saved_status()["status"], "installing")
            with patch.object(manager, "_update_unit_active", return_value=False):
                self.assertEqual(manager._saved_status()["status"], "failed")
            self.assertEqual(state.read_text(), "{")
            for status in ("", "unknown", [], False):
                with self.subTest(status=status):
                    raw = json.dumps({"status": status})
                    state.write_text(raw, encoding="utf-8")
                    with patch.object(manager, "_update_unit_active", return_value=True), \
                            patch.object(manager, "_start_update_service") as start:
                        with self.assertRaises(HubUpdateError) as ctx:
                            manager.install_from_auto("99.0.0", "a"*64)
                        self.assertEqual(ctx.exception.code, "UPDATE_IN_PROGRESS")
                        start.assert_not_called()
                    self.assertEqual(state.read_text(), raw)
            state.write_text("{}", encoding="utf-8")
            with patch.object(manager, "_update_unit_active", return_value=False):
                self.assertEqual(manager._saved_status()["status"], "idle")

    def test_lost_update_start_receipt_does_not_start_worker_twice(self):
        version, digest = "99.0.0", "a" * 64
        for first in ("manual", "auto", "batch"):
            with self.subTest(first=first), tempfile.TemporaryDirectory() as tmp:
                hu = HubUpdater(SimpleNamespace(root=Path("/"), hub_root=Path(tmp), execute_system=True))
                atomic_write_private_json(hu._state_file, {"status": "available", "latestVersion": version,
                                                           "manifestSha256": digest})
                starts = []

                def systemctl(argv, **kwargs):
                    if argv[1] == "show":
                        state = "active" if starts else "inactive"
                        return subprocess.CompletedProcess(argv, 0, stdout=f"ActiveState={state}\n")
                    starts.append(argv[1])
                    raise subprocess.TimeoutExpired(argv, 15)  # Started; only the receipt was lost.

                with patch("hub.updater.subprocess.run", side_effect=systemctl):
                    dispatch = {"manual": lambda: hu.install(version),
                                "auto": lambda: hu.install_from_auto(version, digest),
                                "batch": lambda: hu.install_for_batch(version, digest)}
                    self.assertEqual(dispatch[first]()["status"], "installing")
                    self.assertEqual(hu.install(version)["status"], "installing")
                    for progress in ("missing", "failed"):
                        if progress == "missing":
                            hu._state_file.unlink()
                        else:
                            atomic_write_private_json(hu._state_file, {"status": "failed", "message": "old"})
                        for retry in ("auto", "batch"):
                            with self.assertRaises(HubUpdateError) as error:
                                dispatch[retry]()
                            self.assertEqual(error.exception.code, "UPDATE_IN_PROGRESS")
                    self.assertEqual(starts, ["start"])

    def test_ambiguous_update_start_preserves_worker_result(self):
        for outcome in ("succeeded", "failed"):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as tmp:
                hu = HubUpdater(SimpleNamespace(root=Path("/"), hub_root=Path(tmp), execute_system=True))
                version = "99.0.0"
                result = {"status": outcome, "latestVersion": version, "message": "worker result"}

                started = False

                def systemctl(argv, **kwargs):
                    nonlocal started
                    if argv[1] == "show":
                        if started:  # Worker finishes while the caller is checking the lost receipt.
                            atomic_write_private_json(hu._state_file, result)
                        return subprocess.CompletedProcess(argv, 0, stdout="ActiveState=inactive\n")
                    started = True
                    raise subprocess.TimeoutExpired(argv, 15)

                with patch("hub.updater.subprocess.run", side_effect=systemctl):
                    reply = hu.install_for_batch(version, "a" * 64)
                self.assertEqual((reply["status"], reply["message"]), (outcome, "worker result"))
                self.assertEqual(json.loads(hu._state_file.read_text()), result)

    def test_lost_update_receipt_records_failure_only_when_confirmed_inactive(self):
        for reachable in (True, False):
            with self.subTest(reachable=reachable), tempfile.TemporaryDirectory() as tmp:
                hu = HubUpdater(SimpleNamespace(root=Path("/"), hub_root=Path(tmp), execute_system=True))
                version = "99.0.0"
                atomic_write_private_json(hu._state_file, {"status": "available", "latestVersion": version,
                                                           "manifestSha256": "a" * 64})
                dispatched = False

                def systemctl(argv, **kwargs):
                    nonlocal dispatched
                    if argv[1] == "show":
                        if dispatched and not reachable:
                            raise OSError("cannot query unit")
                        return subprocess.CompletedProcess(argv, 0, stdout="ActiveState=inactive\n")
                    dispatched = True
                    raise subprocess.TimeoutExpired(argv, 15)

                with patch("hub.updater.subprocess.run", side_effect=systemctl):
                    if reachable:
                        with self.assertRaises(HubUpdateError) as error:
                            hu.install(version)
                        self.assertEqual(error.exception.status, 503)
                    else:
                        self.assertEqual(hu.install(version)["status"], "installing")
                self.assertEqual(json.loads(hu._state_file.read_text())["status"], "failed" if reachable else "installing")

    def test_manual_check_does_not_overwrite_finishing_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            hu = HubUpdater(SimpleNamespace(root=Path("/"), hub_root=Path(tmp), execute_system=True))
            atomic_write_private_json(hu._state_file, {"status": "failed", "message": "lost receipt"})
            finished = {"status": "succeeded", "latestVersion": "99.0.0"}

            def unit_finishing(argv, **kwargs):
                atomic_write_private_json(hu._state_file, finished)
                return subprocess.CompletedProcess(argv, 0, stdout="ActiveState=active\n")

            with (patch("hub.updater.subprocess.run", side_effect=unit_finishing),
                  patch("hub.updater._trust_anchor"), patch("hub.updater._stable_release", return_value=None)):
                self.assertEqual(hu.check()["status"], "installing")
            self.assertEqual(json.loads(hu._state_file.read_text()), finished)

    def test_unknown_update_unit_before_dispatch_leaves_progress_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            hu = HubUpdater(SimpleNamespace(root=Path("/"), hub_root=Path(tmp), execute_system=True))
            state = {"status": "available", "latestVersion": "99.0.0", "manifestSha256": "a" * 64}
            atomic_write_private_json(hu._state_file, state)
            for response in ("", "ActiveState=unexpected", OSError("unreachable")):
                def systemctl(argv, **kwargs):
                    self.assertEqual(argv[1], "show")  # No dispatch on an inconclusive probe.
                    if isinstance(response, OSError):
                        raise response
                    return subprocess.CompletedProcess(argv, 0, stdout=response)

                with self.subTest(response=response), patch("hub.updater.subprocess.run", side_effect=systemctl):
                    with self.assertRaises(HubUpdateError) as error:
                        hu.install("99.0.0")
                    self.assertEqual(error.exception.status, 503)
                    self.assertEqual(json.loads(hu._state_file.read_text()), state)

    @unittest.skipUnless(os.name == "posix", "POSIX data owner contract")
    def test_mounted_pool_never_creates_missing_firmware_data_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            pool=Path(tmp)
            sandbox=DataPoolSandbox(pool_mount=pool, owner_id="u10001", require_mount=True,
                                   mount_checker=lambda _:True)
            with patch("shared.plugin_runtime.sandbox.os.geteuid", return_value=0), patch("shared.plugin_runtime.sandbox.resolve_data_owner_ids",return_value=None):
                with self.assertRaisesRegex(SecurityBoundaryError, "无法确认"):
                    sandbox.ensure_host_dir("/nas/pool0/u10001/data/photos")
            self.assertFalse((pool/"u10001").exists())

    def test_many_ordinary_files_do_not_hide_child_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = DataPoolSandbox(pool_mount=Path(tmp), owner_id="u10001")
            child=sandbox.data_root / "photos"
            child.mkdir(parents=True)
            plain_file=SimpleNamespace(name="f.txt",is_symlink=lambda:False,is_dir=lambda **_:False)
            directory=SimpleNamespace(name="photos",is_symlink=lambda:False,is_dir=lambda **_:True)
            @contextlib.contextmanager
            def fake_scan(_):
                yield iter([plain_file]*4001+[directory])
            with patch("shared.plugin_runtime.sandbox.os.scandir",side_effect=fake_scan):
                self.assertIn("/nas/pool0/u10001/data/photos",sandbox.list_directories())

    def test_isolated_cli_root_never_enables_system_commands(self):
        with tempfile.TemporaryDirectory() as tmp, patch("hub.cli.HubInstaller") as inst:
            root=Path(tmp)
            inst.return_value.root = root
            inst.return_value.restore_managed.return_value={"ok": True}
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli_main(["--user-id","u10001","--root",str(root),"restore"]),0)
            self.assertFalse(inst.call_args.kwargs["execute_system"])

    def test_redirect_body_is_not_consumed_and_count_has_total_cap(self):
        handler = mt.ReleaseRedirectHandler(max_redirections=2, check_public_ip=False)
        handler.parent = Mock()
        root = "https://github.com/zhao0349/xiaomi-nas-plugin-hub"
        req = urllib.request.Request(root+"/start")
        req.timeout=2.0
        fp = Mock()
        handler.http_error_302(req, fp, 302, "Found", {"Location":root+"/next"})
        fp.read.assert_not_called()
        fp.close.assert_called_once()
        redirected = handler.parent.open.call_args.args[0]
        redirected.timeout=2.0
        handler.http_error_302(redirected, fp, 302, "Found", {"Location":root+"/next2"})
        redirected = handler.parent.open.call_args.args[0]
        redirected.timeout=2.0
        with self.assertRaises(SecurityBoundaryError):
            handler.http_error_302(redirected, fp, 302, "Found", {"Location":root+"/next3"})
        fp.read.assert_not_called()

    def test_websocket_proxy_strict_handshake_on_tcp_fixture_and_clean_stop(self):
        upstream=http.server.ThreadingHTTPServer(("127.0.0.1",0),_MockTargetHandler)
        t=threading.Thread(target=upstream.serve_forever,daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root=Path(tmp)
                store=WebAppStore(hub_root=root/"hub",nas_root=root,user_id="u10001",cookie_secret=b"synthetic-key-with-32-bytes-123456")
                card=store.create_app({"name":"Demo","target":{"scheme":"http","port":upstream.server_port,"entryPath":"/"},"openMode":"proxy_direct","pinned":True})
                proxy=WebAppProxyServer(store=store,owner_uid="u10001",tcp_bind=("127.0.0.1",0))
                proxy.start()
                try:
                    token,_=store.mint_cookie_token("u10001",card)
                    key=base64.b64encode(b"1234567890abcdef").decode()
                    req=(
                        "GET /plugin/10001/xmhubweb12001/app/ws HTTP/1.1\r\nHost: nas:443\r\n"
                        f"Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                        f"Sec-WebSocket-Version: 13\r\nCookie: {WEB_APP_COOKIE_PREFIX}12001={token}\r\n\r\n"
                    ).encode()
                    with socket.create_connection(("127.0.0.1",proxy.bound_port),timeout=4) as conn:
                        conn.sendall(req)
                        self.assertIn(b"HTTP/1.1 101",conn.recv(4096))
                finally:
                    proxy.stop()
                self.assertFalse(proxy._thread.is_alive())
        finally:
            upstream.shutdown()
            upstream.server_close()
            t.join(timeout=2)

    def test_idle_profile_ignores_unobserved_hours(self):
        state=au_mod._default_state()
        state["totalSampleHours"]=48
        for hour,score in ((8,0.3),(9,0.3),(10,0.3),(11,0.9)):
            state["hourlyBuckets"][hour]={"samples":2,"activityScore":score,"loadEwma":0.0}
        self.assertEqual(au_mod.IdleProfile(state).window_hours(),[8,9,10])

    def test_failed_release_check_does_not_clear_pending_wait(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            hub_update=Mock()
            hub_update.inspect_release.side_effect=SecurityBoundaryError("UPDATE_UNAVAILABLE","synthetic",502)
            au=self._auto(root,hub_update)
            au.update_config({"autoUpdateHub":True})
            au._state["nextCheckAt"]=0
            au._state["pendingCheckDiscoveredAt"]=100
            au.run_once()
            self.assertEqual(au._state["pendingCheckDiscoveredAt"],100)

    def test_bounded_streaming_directory_scan_reports_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            sandbox=DataPoolSandbox(pool_mount=Path(tmp),owner_id="u10001")
            sandbox.data_root.mkdir(parents=True)
            plain=SimpleNamespace(name="f.txt",is_symlink=lambda:False,is_dir=lambda **_:False)
            @contextlib.contextmanager
            def fake_scan(_):
                yield iter([plain]*32769)
            with patch("shared.plugin_runtime.sandbox.os.scandir",side_effect=fake_scan):
                with self.assertRaisesRegex(SecurityBoundaryError,"目录包含过多文件"):
                    sandbox.list_directories(sandbox.default_logical_root)

    def test_oversized_update_archive_member_fails_before_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            archive=root/"fake.tar.gz"
            dest=root/"dest"
            dest.mkdir()
            with tarfile.open(archive,"w:gz") as tf:
                info=tarfile.TarInfo("hello")
                info.size=3
                tf.addfile(info,io.BytesIO(b"abc"))
            with patch("hub.updater.shutil.disk_usage",return_value=SimpleNamespace(free=2)):
                with self.assertRaises(HubUpdateError) as err:
                    _unpack(archive,dest)
            self.assertEqual(err.exception.code,"UPDATE_INSUFFICIENT_SPACE")
            self.assertFalse((dest/"hello").exists())

    def test_deploy_lock_conflict_retains_exit_status(self):
        with tempfile.TemporaryDirectory() as tmp, patch("hub.cli.HubInstaller") as inst:
            root=Path(tmp)
            inst.return_value.root=root
            with patch("hub.cli._deploy_lock",side_effect=DeployError("DEPLOY_LOCKED","busy",exit_code=2)):
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(cli_main(["--user-id","u10001","--root",str(root),"restore"]),2)

    def test_gzip_multi_member_html_and_literal_base_tag_preserved(self):
        proxy=WebAppProxyServer(store=Mock(),owner_uid="u10001",tcp_bind=("127.0.0.1",0))
        html1=b"<html><head><script>const literal='<base href=\"/literal/\">';</script>"
        html2=b"</head><body>second segment</body></html>"
        raw=gzip.compress(html1)+gzip.compress(html2)
        async def run():
            reader=asyncio.StreamReader()
            reader.feed_data(raw)
            reader.feed_eof()
            writer=Mock()
            writer.drain=AsyncMock()
            await proxy._stream_or_rewrite_html(upstream_reader=reader,client_writer=writer,status_code=200,reason="OK",
                rewritten_headers=[("Content-Type","text/html; charset=utf-8"),("Content-Encoding","gzip"),("ETag","orig"),("Content-MD5","orig")],
                resp_cl=len(raw),resp_chunked=False,resp_encoding="gzip",public_app_prefix="/demo/app")
            return b"".join(call.args[0] for call in writer.write.call_args_list)
        result=asyncio.run(run())
        self.assertIn(b'<base href="/demo/app/">',result)
        self.assertIn(b'<base href="/literal/">',result)
        self.assertIn(b"second segment", result)
        self.assertNotIn(b"ETag:",result)
        self.assertNotIn(b"Content-MD5:",result)

    def test_tls_overload_does_not_send_plain_http(self):
        srv=SimpleNamespace(_request_slots=Mock(),slot_acquire_timeout_sec=0,ssl_context=object(),
                            is_unix_socket=False,shutdown_request=Mock())
        srv._request_slots.acquire.return_value=False
        req=Mock()
        with patch("hub.server.reject_overloaded_http_request") as reject:
            HubWebServer.process_request(srv,req,("local",123))
            reject.assert_not_called()
        srv.shutdown_request.assert_called_once_with(req)

    def test_lan_websocket_checks_existing_origin_contract(self):
        srv=SimpleNamespace(health_only=False,webapp_proxy=object(),web_app_store=Mock())
        handler=SimpleNamespace(hub_server=srv,command="GET",headers={"Upgrade":"websocket"},
            _verify_session=lambda:{"channel":"lan_direct"},_has_conflicting_client_identity=lambda:False,
            _check_same_origin_headers=lambda:False,_drain_small_request_body=Mock(),_send_json=Mock())
        HubRequestHandler._serve_lan_webapp_proxy(handler,"","/web-apps/xmhubweb12001/app/ws")
        handler._send_json.assert_called_once()
        self.assertEqual(handler._send_json.call_args.args[0],403)
        srv.web_app_store.get_app.assert_not_called()

    def test_webapp_cookie_isolation_preserves_application_cookie_path(self):
        opts=dict(public_app_prefix="/app/demo",client_host="nas.example:443",is_https=True)
        rewritten=_rewrite_upstream_set_cookie("app_session=local; Path = /; Domain = .example; SameSite = Strict",**opts)
        self.assertIn("Path=/app/demo/",rewritten)
        self.assertNotIn("Domain",rewritten)
        self.assertEqual(rewritten.count("SameSite"),1)
        self.assertIsNone(_rewrite_upstream_set_cookie("sysauth_https=value; Path=/",**opts))
        self.assertEqual(_filter_upstream_cookies("sysauth_https=value; app_session=local"),"app_session=local")

    def test_invalid_upstream_redirect_port_is_handled(self):
        bad="http://127.0.0.1:invalid/a"
        self.assertIsNone(_resolve_same_loopback_redirect("/",bad,"http",7000))
        self.assertEqual(_rewrite_location_header(bad, public_app_prefix="/app",client_host="nas:443",target_port=7000),bad)

    def test_legacy_diagnostic_query_oversized_window_is_rejected(self):
        obj=SimpleNamespace(_send_json=Mock())
        self.assertIsNone(HubRequestHandler._parse_diagnostics_query(obj,"windowMinutes="+"9"*5000))
        self.assertEqual(obj._send_json.call_args.args[0], 400)

if __name__ == "__main__":
    unittest.main()

"""Regression tests for WebAppStore snapshot cache, reserved-port cache, and TLS context reuse."""

from __future__ import annotations

import asyncio
import base64
import http.server
import json
import os
import socket
import ssl
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

from hub import web_apps as web_mod
from hub.web_apps import WEB_APP_COOKIE_PREFIX, WebAppError, WebAppStore
from hub.webapp_proxy import WebAppProxyServer
from tests._helpers import start_test_server
from tests.test_web_apps import _MockTargetHandler, _parse_raw_http_head, _raw_http_exchange


class ProxySnapshotAndTlsCacheTest(unittest.TestCase):
    def _make_store(
        self,
        work: Path,
        *,
        cookie_secret: bytes = b"snapshot-test-signing-key-32bytes",
        state_dir: Path | None = None,
        sync_projections_cb=None,
        reserved_ports_cache_ttl: float = web_mod.RESERVED_PORTS_CACHE_TTL_SEC,
    ) -> WebAppStore:
        nas_root = work / "nas"
        hub_root = nas_root / "data/plugin/plugin-hub"
        return WebAppStore(
            hub_root=hub_root,
            nas_root=nas_root,
            user_id="u10001",
            cookie_secret=cookie_secret,
            state_dir=state_dir,
            sync_projections_cb=sync_projections_cb,
            reserved_ports_cache_ttl=reserved_ports_cache_ttl,
        )

    def _start_proxy(self, store: WebAppStore, proxy_sock: Path) -> WebAppProxyServer:
        proxy = WebAppProxyServer(
            store=store,
            owner_uid="u10001",
            allowed_users={"u10001"},
            socket_path=proxy_sock,
            socket_group="",
            lan_internal_token="lan-tok",
        )
        proxy.start()
        return proxy

    def test_concurrent_proxied_assets_perform_zero_disk_loads_and_state_scans(self) -> None:
        if not hasattr(socket, "AF_UNIX"):
            self.skipTest("AF_UNIX required for Unix socket proxy test")

        class _HighBacklogServer(http.server.ThreadingHTTPServer):
            request_queue_size = 128

        target_srv = _HighBacklogServer(("127.0.0.1", 0), _MockTargetHandler)
        start_test_server(target_srv)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                work = Path(tmp)
                state_dir = work / "nas/data/plugin/plugin-hub/state"
                state_dir.mkdir(parents=True, exist_ok=True)
                (state_dir / "samplepkg.json").write_text(
                    json.dumps({"managed": True, "manifest": {"pluginId": 20001, "port": 19500}}),
                    encoding="utf-8",
                )
                store = self._make_store(work, state_dir=state_dir)
                card = store.create_app({
                    "name": "AssetApp",
                    "target": {"scheme": "http", "port": target_srv.server_port, "entryPath": "/"},
                    "openMode": "proxy_direct",
                    "pinned": True,
                })
                tok, _ = store.mint_cookie_token("u10001", card)
                proxy_sock = work / "proxy.sock"
                proxy = self._start_proxy(store, proxy_sock)
                try:
                    req_bytes = (
                        f"GET /plugin/10001/{card['key']}/app/default HTTP/1.1\r\n"
                        f"Host: nas:443\r\n"
                        f"Cookie: {WEB_APP_COOKIE_PREFIX}{card['key'].removeprefix('xmhubweb')}={tok}\r\n"
                        f"Connection: close\r\n\r\n"
                    ).encode("latin-1")

                    async def _fetch_one() -> int:
                        r, w = await asyncio.open_unix_connection(str(proxy_sock))
                        try:
                            w.write(req_bytes)
                            await w.drain()
                            head = await r.readuntil(b"\r\n\r\n")
                            await r.read()
                            return _parse_raw_http_head(head)[0]
                        finally:
                            w.close()
                            try:
                                await w.wait_closed()
                            except Exception:
                                pass

                    async def _burst() -> list[int]:
                        return list(await asyncio.gather(*(_fetch_one() for _ in range(50))))

                    with patch("hub.web_apps.load_web_apps_document", wraps=web_mod.load_web_apps_document) as load_spy, \
                         patch.object(store, "_scan_reserved_ports_unlocked", wraps=store._scan_reserved_ports_unlocked) as scan_spy:
                        statuses = asyncio.run(_burst())

                    self.assertEqual(len(statuses), 50)
                    self.assertTrue(all(st == 200 for st in statuses), statuses)
                    self.assertEqual(load_spy.call_count, 0)
                    self.assertEqual(scan_spy.call_count, 0)
                finally:
                    proxy.stop()
        finally:
            target_srv.shutdown()
            target_srv.server_close()

    def test_slow_projection_sync_does_not_stall_proxy_and_rollback_preserves_snapshot(self) -> None:
        if not hasattr(socket, "AF_UNIX"):
            self.skipTest("AF_UNIX required for Unix socket proxy test")

        target_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockTargetHandler)
        start_test_server(target_srv)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                work = Path(tmp)
                sync_entered = threading.Event()
                sync_release = threading.Event()
                sync_gate_enabled = False
                sync_should_fail = False

                def _controlled_sync() -> None:
                    if sync_gate_enabled:
                        sync_entered.set()
                        sync_release.wait(timeout=5.0)
                    if sync_should_fail:
                        raise RuntimeError("synthetic projection sync failure")

                store = self._make_store(
                    work,
                    cookie_secret=b"slow-sync-signing-key-32-bytes!!!",
                    sync_projections_cb=_controlled_sync,
                )
                card = store.create_app({
                    "name": "LiveApp",
                    "target": {"scheme": "http", "port": target_srv.server_port, "entryPath": "/"},
                    "openMode": "proxy_direct",
                    "pinned": True,
                })
                key = card["key"]
                tok_initial, _ = store.mint_cookie_token("u10001", card)

                proxy_sock = work / "proxy.sock"
                proxy = self._start_proxy(store, proxy_sock)
                ws_sock = socket.socket(getattr(socket, "AF_UNIX"), socket.SOCK_STREAM)
                ws_sock.settimeout(2.0)
                try:
                    # Open a live WebSocket stream before triggering slow mutations.
                    ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
                    ws_sock.connect(str(proxy_sock))
                    ws_sock.sendall(
                        (
                            f"GET /plugin/10001/{key}/app/ws HTTP/1.1\r\nHost: nas:443\r\n"
                            f"Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {ws_key}\r\n"
                            f"Sec-WebSocket-Version: 13\r\n"
                            f"Cookie: {WEB_APP_COOKIE_PREFIX}{key.removeprefix('xmhubweb')}={tok_initial}\r\n\r\n"
                        ).encode("latin-1")
                    )
                    self.assertTrue(ws_sock.recv(4096).startswith(b"HTTP/1.1 101"))

                    def _http_status(token: str) -> int:
                        head, _ = _raw_http_exchange(
                            unix_path=proxy_sock,
                            raw_request=(
                                f"GET /plugin/10001/{key}/app/default HTTP/1.1\r\nHost: nas:443\r\n"
                                f"Cookie: {WEB_APP_COOKIE_PREFIX}{key.removeprefix('xmhubweb')}={token}\r\n\r\n"
                            ).encode("latin-1"),
                        )
                        return _parse_raw_http_head(head)[0]

                    # 1. Slow failing update_app: in-flight HTTP & WS do not stall, and rollback keeps old snapshot.
                    sync_gate_enabled = True
                    sync_should_fail = True
                    sync_entered.clear()
                    sync_release.clear()
                    errors: list[Exception] = []

                    def _run_failed_update() -> None:
                        try:
                            store.update_app(key, {"name": "ShouldRollback"})
                        except Exception as exc:
                            errors.append(exc)

                    t_fail = threading.Thread(target=_run_failed_update)
                    t_fail.start()
                    self.assertTrue(sync_entered.wait(timeout=3.0))

                    t0 = time.monotonic()
                    self.assertEqual(_http_status(tok_initial), 200)
                    ws_sock.sendall(b"\x81\x04ping")
                    self.assertEqual(ws_sock.recv(64), b"\x81\x04ping")
                    self.assertLess(time.monotonic() - t0, 1.5)

                    sync_release.set()
                    t_fail.join(timeout=3.0)
                    self.assertEqual(len(errors), 1)
                    self.assertEqual(store.get_app(key)["name"], "LiveApp")
                    self.assertEqual(_http_status(tok_initial), 200)

                    # 2. Slow succeeding update_app: no stall while blocked, immediate cookie revocation after commit.
                    sync_should_fail = False
                    sync_entered.clear()
                    sync_release.clear()
                    updated_box: list[dict[str, Any]] = []

                    def _run_update() -> None:
                        updated_box.append(store.update_app(key, {"name": "RenamedApp"}))

                    t_upd = threading.Thread(target=_run_update)
                    t_upd.start()
                    self.assertTrue(sync_entered.wait(timeout=3.0))

                    self.assertEqual(_http_status(tok_initial), 200)
                    ws_sock.sendall(b"\x81\x04live")
                    self.assertEqual(ws_sock.recv(64), b"\x81\x04live")

                    sync_release.set()
                    t_upd.join(timeout=3.0)
                    self.assertEqual(len(updated_box), 1)
                    self.assertEqual(_http_status(tok_initial), 403)
                    tok_updated, _ = store.mint_cookie_token("u10001", updated_box[0])
                    self.assertEqual(_http_status(tok_updated), 200)

                    # 3. Slow set_pinned(False): no stall while blocked, immediate 403 after commit.
                    sync_entered.clear()
                    sync_release.clear()
                    t_unpin = threading.Thread(target=lambda: store.set_pinned(key, False))
                    t_unpin.start()
                    self.assertTrue(sync_entered.wait(timeout=3.0))
                    self.assertEqual(_http_status(tok_updated), 200)
                    sync_release.set()
                    t_unpin.join(timeout=3.0)
                    self.assertEqual(_http_status(tok_updated), 403)

                    # 4. Slow delete_app: no stall while blocked, card removed immediately after commit.
                    sync_gate_enabled = False
                    pinned_again = store.set_pinned(key, True)
                    tok_del, _ = store.mint_cookie_token("u10001", pinned_again)
                    sync_gate_enabled = True
                    sync_entered.clear()
                    sync_release.clear()
                    t_del = threading.Thread(target=lambda: store.delete_app(key))
                    t_del.start()
                    self.assertTrue(sync_entered.wait(timeout=3.0))
                    self.assertEqual(_http_status(tok_del), 200)
                    sync_release.set()
                    t_del.join(timeout=3.0)
                    self.assertIsNone(store.get_app(key))
                    self.assertEqual(_http_status(tok_del), 403)
                finally:
                    ws_sock.close()
                    proxy.stop()
        finally:
            target_srv.shutdown()
            target_srv.server_close()

    def test_external_web_apps_json_edit_refreshes_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = self._make_store(Path(tmp), cookie_secret=b"ext-refresh-signing-key-32bytes!!")
            card = store.create_app({
                "name": "BeforeExternalEdit",
                "target": {"scheme": "http", "port": 24001, "entryPath": "/"},
                "openMode": "proxy_direct",
                "pinned": True,
            })
            tok, _ = store.mint_cookie_token("u10001", card)
            self.assertIsNotNone(store.verify_cookie_token(tok, expected_key=card["key"], expected_owner_u="u10001")[0])

            # Simulate an external process rewriting web-apps.json with a rotated epoch and new name.
            doc = json.loads(store.db_path.read_text(encoding="utf-8"))
            doc["apps"][0]["name"] = "AfterExternalEdit"
            doc["apps"][0]["epoch"] = "fedcba9876543210fedcba9876543210"
            tmp_file = store.db_path.with_suffix(".json.exttmp")
            tmp_file.write_text(json.dumps(doc), encoding="utf-8")
            os.replace(tmp_file, store.db_path)

            refreshed = store.get_app(card["key"])
            self.assertIsNotNone(refreshed)
            self.assertEqual(refreshed["name"], "AfterExternalEdit")
            self.assertEqual(store.list_apps()[0]["name"], "AfterExternalEdit")
            self.assertIsNone(store.verify_cookie_token(tok, expected_key=card["key"], expected_owner_u="u10001")[0])

    def test_external_edit_during_projection_sync_does_not_pin_stale_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            external_edit_mode = "none"

            def _sync_with_external_edit() -> None:
                if external_edit_mode == "atomic":
                    doc = json.loads(store.db_path.read_text(encoding="utf-8"))
                    doc["apps"][0]["name"] = "ExternalSavedName"
                    tmp_file = store.db_path.with_suffix(".json.editor")
                    tmp_file.write_text(json.dumps(doc), encoding="utf-8")
                    os.replace(tmp_file, store.db_path)
                elif external_edit_mode == "corrupt":
                    store.db_path.write_text("{not-valid-json", encoding="utf-8")

            store = self._make_store(
                work,
                cookie_secret=b"sync-ext-edit-signing-key-32byte!",
                sync_projections_cb=_sync_with_external_edit,
            )
            card = store.create_app({
                "name": "InitialName",
                "target": {"scheme": "http", "port": 24002, "entryPath": "/"},
                "openMode": "proxy_direct",
                "pinned": True,
            })
            key = card["key"]

            # 1. Valid external edit saved while update_app is waiting on projection sync.
            external_edit_mode = "atomic"
            store.update_app(key, {"name": "PanelSavedName"})

            fresh_store = self._make_store(work, cookie_secret=b"sync-ext-edit-signing-key-32byte!")
            self.assertEqual(fresh_store.get_app(key)["name"], "ExternalSavedName")
            self.assertEqual(store.get_app(key)["name"], "ExternalSavedName")
            self.assertEqual(store.list_apps()[0]["name"], "ExternalSavedName")

            # Subsequent reads should hit the refreshed snapshot without re-parsing JSON.
            with patch("hub.web_apps.load_web_apps_document", wraps=web_mod.load_web_apps_document) as load_spy:
                self.assertEqual(store.get_app(key)["name"], "ExternalSavedName")
                self.assertEqual(store.list_apps()[0]["name"], "ExternalSavedName")
            self.assertEqual(load_spy.call_count, 0)

            # 2. Corrupt external edit during sync must not be pinned as a valid matching snapshot.
            external_edit_mode = "corrupt"
            store.update_app(key, {"name": "PanelBeforeCorrupt"})
            with self.assertRaises(WebAppError):
                store.get_app(key)

    def test_reserved_ports_cache_invalidation_blocks_proxy_with_502(self) -> None:
        if not hasattr(socket, "AF_UNIX"):
            self.skipTest("AF_UNIX required for Unix socket proxy test")

        target_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockTargetHandler)
        start_test_server(target_srv)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                work = Path(tmp)
                state_dir = work / "nas/data/plugin/plugin-hub/state"
                state_dir.mkdir(parents=True, exist_ok=True)
                store = self._make_store(
                    work,
                    cookie_secret=b"reserved-port-test-key-32bytes!!!",
                    state_dir=state_dir,
                    reserved_ports_cache_ttl=0.05,
                )
                self.assertIsInstance(store.reserved_ports(), frozenset)
                card = store.create_app({
                    "name": "TargetApp",
                    "target": {"scheme": "http", "port": target_srv.server_port, "entryPath": "/"},
                    "openMode": "proxy_direct",
                    "pinned": True,
                })
                tok, _ = store.mint_cookie_token("u10001", card)
                proxy_sock = work / "proxy.sock"
                proxy = self._start_proxy(store, proxy_sock)
                try:
                    req = (
                        f"GET /plugin/10001/{card['key']}/app/default HTTP/1.1\r\nHost: nas:443\r\n"
                        f"Cookie: {WEB_APP_COOKIE_PREFIX}{card['key'].removeprefix('xmhubweb')}={tok}\r\n\r\n"
                    ).encode("latin-1")
                    h_ok, _ = _raw_http_exchange(unix_path=proxy_sock, raw_request=req)
                    self.assertEqual(_parse_raw_http_head(h_ok)[0], 200)

                    # Simulate installing a managed plugin claiming target_srv.server_port.
                    plugin_state = state_dir / "newplugin.json"
                    plugin_state.write_text(
                        json.dumps({"managed": True, "manifest": {"pluginId": 20099, "port": target_srv.server_port}}),
                        encoding="utf-8",
                    )
                    self.assertIn(target_srv.server_port, store.reserved_ports())
                    h_blocked, _ = _raw_http_exchange(unix_path=proxy_sock, raw_request=req)
                    self.assertEqual(_parse_raw_http_head(h_blocked)[0], 502)

                    # In-place modification without directory mtime change still expires within TTL.
                    plugin_state.write_text(
                        json.dumps({"managed": True, "manifest": {"pluginId": 20099, "port": 29998}}),
                        encoding="utf-8",
                    )
                    time.sleep(0.07)
                    ports_after_ttl = store.reserved_ports()
                    self.assertIn(29998, ports_after_ttl)
                    self.assertNotIn(target_srv.server_port, ports_after_ttl)
                finally:
                    proxy.stop()
        finally:
            target_srv.shutdown()
            target_srv.server_close()

    def test_loopback_ssl_context_reused_without_repeating_create_default_context(self) -> None:
        web_mod._build_loopback_ssl_context.cache_clear()
        try:
            with patch("hub.web_apps.ssl.create_default_context", wraps=ssl.create_default_context) as create_spy:
                ctx_v1 = web_mod._build_loopback_ssl_context(False)
                ctx_v2 = web_mod._build_loopback_ssl_context(False)
                ctx_in1 = web_mod._build_loopback_ssl_context(True)
                ctx_in2 = web_mod._build_loopback_ssl_context(True)

                self.assertIs(ctx_v1, ctx_v2)
                self.assertIs(ctx_in1, ctx_in2)
                self.assertIsNot(ctx_v1, ctx_in1)
                self.assertEqual(ctx_in1.verify_mode, ssl.CERT_NONE)
                self.assertFalse(ctx_in1.check_hostname)
                self.assertEqual(create_spy.call_count, 1)

                # Verify WebAppProxyServer._handle_client reuses the cached verified SSLContext across HTTPS requests.
                store = Mock()
                store.get_app.return_value = {
                    "openMode": "proxy_direct",
                    "target": {"scheme": "https", "port": 9443, "tlsInsecure": False},
                }
                store.reserved_ports.return_value = frozenset()
                server = WebAppProxyServer(
                    store=store,
                    owner_uid="10001",
                    tcp_bind=("127.0.0.1", 0),
                    lan_internal_token="fixture-token",
                )
                seen_contexts: list[ssl.SSLContext | None] = []

                async def _fake_open_conn(*_args: Any, **kwargs: Any) -> Any:
                    seen_contexts.append(kwargs.get("ssl"))
                    raise ConnectionRefusedError("synthetic refusal")

                async def _send_https_req() -> None:
                    reader = asyncio.StreamReader()
                    reader.feed_data(
                        b"GET /web-apps/xmhubweb59001/app/ HTTP/1.1\r\n"
                        b"X-Xmhub-Lan-Proxy-Token: fixture-token\r\n\r\n"
                    )
                    reader.feed_eof()
                    writer = Mock(drain=AsyncMock())
                    with patch("asyncio.open_connection", new=_fake_open_conn):
                        await server._handle_client(reader, writer)

                for _ in range(5):
                    asyncio.run(_send_https_req())

                self.assertEqual(len(seen_contexts), 5)
                self.assertTrue(all(ctx is ctx_v1 for ctx in seen_contexts))
                self.assertEqual(create_spy.call_count, 1)
        finally:
            web_mod._build_loopback_ssl_context.cache_clear()


if __name__ == "__main__":
    unittest.main()

"""Offline unit & real-loopback integration tests for custom Docker/local Web app cards."""

from __future__ import annotations

import base64
import gzip
import hashlib
import http.client
import http.server
import json
import os
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from hub import cli as hub_cli
from hub.diagnostics import collect_diagnostics
from hub.installer import HubError, HubInstaller
from hub.manifest import validate_manifest
from hub.native_entry import install as install_native_entry
from hub.native_entry import page_request, render_nginx, withdraw as withdraw_native_entry
from hub.server import HubWebServer
from hub.signing import ensure_signing_key, find_openssl, pack_deterministic_zip, sha256_digest, sign_detached
from hub.web_apps import (
    MAX_WEB_APPS,
    WEB_APP_COOKIE_PREFIX,
    WEB_APP_COOKIE_TTL_SEC,
    WebAppStore,
    discover_docker_candidates,
    generate_default_icon_png,
    load_web_apps_document,
    probe_loopback_target,
    validate_png_bytes,
)
from hub.webapp_proxy import MAX_REWRITE_HTML_BYTES, WebAppProxyServer
from tests._helpers import REPO_ROOT, UnixHTTPConnection, UnixHTTPHandler, build_sample_catalog, json_request, start_test_server

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


from tests.helpers.web_apps_fixtures import (
    _MockTargetHandler,
    _build_external_unix_http_mihub,
    _create_self_signed_cert,
    _parse_raw_http_head,
    _raw_http_exchange,
)


class NativeEntryAndProxyDataPlaneTest(unittest.TestCase):
    def test_nginx_rule_precedence_and_page_request_routing(self) -> None:
        nginx_conf = render_nginx("u10001")
        idx_app = nginx_conf.index("location ~ ^/plugin/u?10001/xmhubweb[0-9]+/app(?:/|$)")
        idx_proxy = nginx_conf.index("proxy_pass http://unix:/run/xiaomi-plugin-hub/webapp-proxy.sock;", idx_app)
        idx_fcgi = nginx_conf.index("SCRIPT_FILENAME /data/plugin/plugin-hub/current/adapters/hub-store/native-page.cgi", idx_app)
        self.assertLess(idx_app, idx_proxy)
        self.assertLess(idx_proxy, idx_fcgi)
        self.assertIn("xmhubweb[0-9]+", nginx_conf)

        if not hasattr(socket, "AF_UNIX"):
            return

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            cat_dir, pub_key, _ = build_sample_catalog(work / "cat", numeric_id=20001, port=19501)
            nas_root = work / "nas"
            inst = HubInstaller(cat_dir, pub_key, user_id="u10001", root=nas_root, execute_system=False)
            sock_path = work / "hub.sock"
            proxy_tok = "native-entry-proxy-token-secret-123"
            srv = HubWebServer(
                sock_path,
                installer=inst,
                admin_users={"u10001"},
                trusted_proxy=True,
                proxy_token=proxy_tok,
                require_account_header=True,
                socket_group="",
            )
            start_test_server(srv)
            try:
                card = srv.web_app_store.create_app({
                    "name": "Alist",
                    "target": {"scheme": "http", "port": 5244, "entryPath": "/"},
                    "openMode": "proxy_direct",
                    "pinned": True,
                })
                access = {"user_id": "u10001", "allowed_users": ["u10001"], "proxy_token": proxy_tok}
                with patch("hub.native_entry.SOCKET", str(sock_path)):
                    # Direct /config endpoint
                    st, _hdrs, body = page_request(
                        {"USER": "10001", "REQUEST_METHOD": "GET", "REQUEST_URI": "/plugin/10001/xmhubweb12001/config", "HTTP_HOST": "nas:443"},
                        sys.stdin.buffer,
                        access,
                        state_dir=inst.state_dir,
                        proxy_token=proxy_tok,
                    )
                    self.assertEqual(st, 200)
                    self.assertEqual(json.loads(body)["sortid"], card["id"])

                    # /app must not pass through FastCGI native-page.cgi
                    st_app, _hdrs, _ = page_request(
                        {"USER": "10001", "REQUEST_METHOD": "GET", "REQUEST_URI": "/plugin/10001/xmhubweb12001/app/", "HTTP_HOST": "nas:443"},
                        sys.stdin.buffer,
                        access,
                        state_dir=inst.state_dir,
                        proxy_token=proxy_tok,
                    )
                    self.assertEqual(st_app, 403)

                    # Thin shell HTML + cookie Path rewritten to /plugin/10001/xmhubweb12001/app/
                    st_sh, hdrs_sh, body_sh = page_request(
                        {"USER": "10001", "REQUEST_METHOD": "GET", "REQUEST_URI": "/plugin/10001/xmhubweb12001/index.html", "HTTP_HOST": "nas:443"},
                        sys.stdin.buffer,
                        access,
                        state_dir=inst.state_dir,
                        proxy_token=proxy_tok,
                    )
                    self.assertEqual(st_sh, 200)
                    self.assertIn(b'content="/plugin/10001/xmhubweb12001"', body_sh)
                    cookies = [v for k, v in hdrs_sh if k.lower() == "set-cookie"]
                    self.assertEqual(len(cookies), 1)
                    self.assertIn("Path=/plugin/10001/xmhubweb12001/app/", cookies[0])
                    self.assertIn(f"{WEB_APP_COOKIE_PREFIX}12001=", cookies[0])

                    # Non-owner blocked with 403
                    st_other, _, _ = page_request(
                        {"USER": "u10002", "REQUEST_METHOD": "GET", "REQUEST_URI": "/plugin/10001/xmhubweb12001/index.html", "HTTP_HOST": "nas:443"},
                        sys.stdin.buffer,
                        access,
                        state_dir=inst.state_dir,
                        proxy_token=proxy_tok,
                    )
                    self.assertEqual(st_other, 403)

                    # Unpinned card returns 404
                    srv.web_app_store.set_pinned("xmhubweb12001", False)
                    st_unpin, _, _ = page_request(
                        {"USER": "10001", "REQUEST_METHOD": "GET", "REQUEST_URI": "/plugin/10001/xmhubweb12001/index.html", "HTTP_HOST": "nas:443"},
                        sys.stdin.buffer,
                        access,
                        state_dir=inst.state_dir,
                        proxy_token=proxy_tok,
                    )
                    self.assertEqual(st_unpin, 404)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_upstream_connect_failure_identifies_cause_without_request_data(self) -> None:
        import asyncio
        import logging
        from unittest.mock import AsyncMock, Mock

        store = Mock()
        store.get_app.return_value = {"openMode": "proxy", "target": {"scheme": "http", "port": 8500}}
        store.reserved_ports.return_value = set()
        logger = logging.getLogger("test.webapp.connect")
        server = WebAppProxyServer(store=store, owner_uid="10001", tcp_bind=("127.0.0.1", 0),
                                   lan_internal_token="fixture-token", logger=logger)

        async def request(exc):
            reader = asyncio.StreamReader()
            reader.feed_data(b"GET /web-apps/xmhubweb59001/app/private?key=SENSITIVE HTTP/1.1\r\n"
                             b"X-Xmhub-Lan-Proxy-Token: fixture-token\r\n\r\n")
            reader.feed_eof()
            writer = Mock(drain=AsyncMock())
            with patch("asyncio.open_connection", new=AsyncMock(side_effect=exc)):
                await server._handle_client(reader, writer)
            return writer.write.call_args.args[0]

        for err in (ConnectionRefusedError, TimeoutError, ssl.SSLCertVerificationError):
            with self.assertLogs(logger, "WARNING") as records:
                self.assertIn(b"502 Bad Gateway", asyncio.run(request(err("private detail"))))
            msg = records.records[0].getMessage()
            self.assertEqual(msg, f"event=webapp_upstream_connect_failed card=xmhubweb59001 exc_type={err.__name__}")

    def test_asyncio_proxy_methods_ws_tls_rewrite_isolation_epoch_and_loop(self) -> None:
        if not hasattr(socket, "AF_UNIX"):
            self.skipTest("AF_UNIX required for Unix socket proxy data-plane test")

        target_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockTargetHandler)
        start_test_server(target_srv)

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            cert, key = _create_self_signed_cert(work)
            tls_target = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockTargetHandler)
            sctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            sctx.load_cert_chain(certfile=str(cert), keyfile=str(key))
            tls_target.socket = sctx.wrap_socket(tls_target.socket, server_side=True)
            start_test_server(tls_target)

            nas_root = work / "nas"
            hub_root = nas_root / "data/plugin/plugin-hub"
            store = WebAppStore(hub_root=hub_root, nas_root=nas_root, user_id="u10001", cookie_secret=b"proxy-test-signing-key-32-bytes!!")
            proxy_sock = work / "webapp-proxy.sock"
            proxy = WebAppProxyServer(
                store=store,
                owner_uid="u10001",
                allowed_users={"u10001"},
                socket_path=proxy_sock,
                socket_group="",
                lan_internal_token="lan-internal-tok-secret",
            )
            proxy.start()
            try:
                c_direct = store.create_app({
                    "name": "DirectApp",
                    "target": {"scheme": "http", "port": target_srv.server_port, "entryPath": "/"},
                    "openMode": "proxy_direct",
                    "sendForwardedPrefix": True,
                })
                c_rewrite = store.create_app({
                    "name": "RewriteApp",
                    "target": {"scheme": "http", "port": target_srv.server_port, "entryPath": "/html-base"},
                    "openMode": "proxy_rewrite_base",
                    "sendForwardedPrefix": False,
                })
                c_tls = store.create_app({
                    "name": "PortainerTLS",
                    "target": {"scheme": "https", "port": tls_target.server_port, "entryPath": "/", "tlsInsecure": True},
                    "openMode": "proxy_direct",
                })
                c_redir = store.create_app({
                    "name": "RedirectOnly",
                    "target": {"scheme": "http", "port": target_srv.server_port, "entryPath": "/redirect-rel"},
                    "openMode": "redirect",
                })

                tok_direct, _ = store.mint_cookie_token("u10001", c_direct)
                tok_rewrite, _ = store.mint_cookie_token("u10001", c_rewrite)
                tok_tls, _ = store.mint_cookie_token("u10001", c_tls)

                # 1. Missing auth -> HTML nav gets 302 to thin shell; API gets 403 JSON.
                h_nav, _ = _raw_http_exchange(
                    unix_path=proxy_sock,
                    raw_request=b"GET /plugin/10001/xmhubweb12001/app/ HTTP/1.1\r\nHost: nas:443\r\nAccept: text/html\r\n\r\n",
                )
                st_nav, hdrs_nav = _parse_raw_http_head(h_nav)
                self.assertEqual(st_nav, 302)
                self.assertEqual(dict((k.lower(), v) for k, v in hdrs_nav)["location"], "/plugin/10001/xmhubweb12001/index.html#/")

                h_api, b_api = _raw_http_exchange(
                    unix_path=proxy_sock,
                    raw_request=b"GET /plugin/10001/xmhubweb12001/app/api/items HTTP/1.1\r\nHost: nas:443\r\nAccept: application/json\r\n\r\n",
                )
                st_api, _ = _parse_raw_http_head(h_api)
                self.assertEqual(st_api, 403)
                self.assertEqual(json.loads(b_api)["errorCode"], "WEBAPP_AUTH_REQUIRED")

                # 2. Anti-loop header returns 508 Loop Detected.
                h_loop, _ = _raw_http_exchange(
                    unix_path=proxy_sock,
                    raw_request=(
                        f"GET /plugin/10001/xmhubweb12001/app/ HTTP/1.1\r\nHost: nas:443\r\n"
                        f"Cookie: {WEB_APP_COOKIE_PREFIX}12001={tok_direct}\r\n"
                        f"X-Xmhub-Webapp-Hop: 1\r\n\r\n"
                    ).encode("latin-1"),
                )
                self.assertEqual(_parse_raw_http_head(h_loop)[0], 508)

                # 3. Header/Cookie isolation + X-Forwarded-Prefix + Set-Cookie/SW/XFO/CSP rewriting.
                h_iso, b_iso = _raw_http_exchange(
                    unix_path=proxy_sock,
                    raw_request=(
                        f"GET /plugin/10001/xmhubweb12001/app/echo-headers HTTP/1.1\r\nHost: nas:443\r\n"
                        f"X-Xiaomi-Proxy-Token: secret\r\nX-Hub-Session: s1\r\nX-CSRF-Token: c1\r\n"
                        f"Cookie: {WEB_APP_COOKIE_PREFIX}12001={tok_direct}; xiaomi_nvr_session=x1; sysauth=sa; stok=st; app_pref=dark\r\n\r\n"
                    ).encode("latin-1"),
                )
                st_iso, hdrs_iso = _parse_raw_http_head(h_iso)
                self.assertEqual(st_iso, 200)
                hdr_low = {k.lower(): v for k, v in hdrs_iso}
                self.assertNotIn("service-worker-allowed", hdr_low)
                self.assertNotIn("x-frame-options", hdr_low)
                self.assertNotIn("frame-ancestors", hdr_low.get("content-security-policy", ""))
                set_cookies = [v for k, v in hdrs_iso if k.lower() == "set-cookie"]
                self.assertTrue(any("Path=/plugin/10001/xmhubweb12001/app/" in sc and "Domain=" not in sc and "Partitioned" in sc for sc in set_cookies))
                self.assertTrue(any("Path=/plugin/10001/xmhubweb12001/app/sub" in sc for sc in set_cookies))

                echoed = json.loads(b_iso)["headers"]
                self.assertEqual(echoed.get("x-xmhub-webapp-hop"), "1")
                self.assertEqual(echoed.get("x-forwarded-prefix"), "/plugin/10001/xmhubweb12001/app")
                self.assertEqual(echoed.get("cookie"), "app_pref=dark")
                self.assertFalse(any(k.startswith("x-xiaomi-") for k in echoed))
                self.assertNotIn("x-hub-session", echoed)
                self.assertNotIn("x-csrf-token", echoed)

                # 4. REST methods + Range 206 + Location rewrites.
                for m_name in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
                    body_bytes = b'{"x":1}' if m_name == "POST" else b""
                    extra_cl = f"Content-Length: {len(body_bytes)}\r\n" if body_bytes else ""
                    h_m, b_m = _raw_http_exchange(
                        unix_path=proxy_sock,
                        raw_request=(
                            f"{m_name} /plugin/10001/xmhubweb12001/app/item HTTP/1.1\r\nHost: nas:443\r\n"
                            f"{extra_cl}Cookie: {WEB_APP_COOKIE_PREFIX}12001={tok_direct}\r\n\r\n"
                        ).encode("latin-1") + body_bytes,
                    )
                    expected_st = 204 if m_name == "OPTIONS" else 200
                    self.assertEqual(_parse_raw_http_head(h_m)[0], expected_st, (m_name, b_m))

                h_rng, b_rng = _raw_http_exchange(
                    unix_path=proxy_sock,
                    raw_request=(
                        f"GET /plugin/10001/xmhubweb12001/app/range HTTP/1.1\r\nHost: nas:443\r\n"
                        f"Range: bytes=0-9\r\nCookie: {WEB_APP_COOKIE_PREFIX}12001={tok_direct}\r\n\r\n"
                    ).encode("latin-1"),
                )
                self.assertEqual(_parse_raw_http_head(h_rng)[0], 206)
                self.assertEqual(b_rng, b"0123456789")

                h_loc1, _ = _raw_http_exchange(
                    unix_path=proxy_sock,
                    raw_request=(
                        f"GET /plugin/10001/xmhubweb12001/app/redirect-rel HTTP/1.1\r\nHost: nas:443\r\n"
                        f"Cookie: {WEB_APP_COOKIE_PREFIX}12001={tok_direct}\r\n\r\n"
                    ).encode("latin-1"),
                )
                self.assertEqual(dict((k.lower(), v) for k, v in _parse_raw_http_head(h_loc1)[1])["location"], "/plugin/10001/xmhubweb12001/app/web/dashboard")

                h_loc2, _ = _raw_http_exchange(
                    unix_path=proxy_sock,
                    raw_request=(
                        f"GET /plugin/10001/xmhubweb12001/app/redirect-loopback HTTP/1.1\r\nHost: nas:443\r\n"
                        f"Cookie: {WEB_APP_COOKIE_PREFIX}12001={tok_direct}\r\n\r\n"
                    ).encode("latin-1"),
                )
                self.assertEqual(dict((k.lower(), v) for k, v in _parse_raw_http_head(h_loc2)[1])["location"], "/plugin/10001/xmhubweb12001/app/login?next=%2F")

                # 5. proxy_rewrite_base: plain HTML, gzipped HTML, and >1 MiB fallback streaming!
                h_html, b_html = _raw_http_exchange(
                    unix_path=proxy_sock,
                    raw_request=(
                        f"GET /plugin/10001/xmhubweb12002/app/html-base HTTP/1.1\r\nHost: nas:443\r\n"
                        f"Cookie: {WEB_APP_COOKIE_PREFIX}12002={tok_rewrite}\r\n\r\n"
                    ).encode("latin-1"),
                )
                self.assertEqual(_parse_raw_http_head(h_html)[0], 200)
                self.assertIn(b'<base href="/plugin/10001/xmhubweb12002/app/">', b_html)

                h_gz, b_gz = _raw_http_exchange(
                    unix_path=proxy_sock,
                    raw_request=(
                        f"GET /plugin/10001/xmhubweb12002/app/html-base-gzip HTTP/1.1\r\nHost: nas:443\r\n"
                        f"Cookie: {WEB_APP_COOKIE_PREFIX}12002={tok_rewrite}\r\n\r\n"
                    ).encode("latin-1"),
                )
                self.assertEqual(_parse_raw_http_head(h_gz)[0], 200)
                self.assertIn(b'<head><base href="/plugin/10001/xmhubweb12002/app/">', b_gz)
                self.assertIn(b"GZIP_OK", b_gz)

                h_big, b_big = _raw_http_exchange(
                    unix_path=proxy_sock,
                    raw_request=(
                        f"GET /plugin/10001/xmhubweb12002/app/html-big HTTP/1.1\r\nHost: nas:443\r\n"
                        f"Cookie: {WEB_APP_COOKIE_PREFIX}12002={tok_rewrite}\r\n\r\n"
                    ).encode("latin-1"),
                )
                self.assertEqual(_parse_raw_http_head(h_big)[0], 200)
                self.assertIn(b'<base href="/">', b_big)
                self.assertGreater(len(b_big), MAX_REWRITE_HTML_BYTES)

                # 6. Self-signed TLS upstream (Portainer :9443 style)
                h_tls, b_tls = _raw_http_exchange(
                    unix_path=proxy_sock,
                    raw_request=(
                        f"GET /plugin/10001/xmhubweb12003/app/default HTTP/1.1\r\nHost: nas:443\r\n"
                        f"Cookie: {WEB_APP_COOKIE_PREFIX}12003={tok_tls}\r\n\r\n"
                    ).encode("latin-1"),
                )
                self.assertEqual(_parse_raw_http_head(h_tls)[0], 200)
                self.assertEqual(b_tls, b"default-ok")

                # 7. Real WebSocket 101 bidirectional echo
                ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
                ws_sock = socket.socket(getattr(socket, "AF_UNIX"), socket.SOCK_STREAM)
                ws_sock.settimeout(5.0)
                ws_sock.connect(str(proxy_sock))
                try:
                    ws_sock.sendall(
                        (
                            f"GET /plugin/10001/xmhubweb12001/app/ws HTTP/1.1\r\nHost: nas:443\r\n"
                            f"Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {ws_key}\r\n"
                            f"Sec-WebSocket-Version: 13\r\nCookie: {WEB_APP_COOKIE_PREFIX}12001={tok_direct}\r\n\r\n"
                        ).encode("latin-1")
                    )
                    hs = ws_sock.recv(4096)
                    self.assertTrue(hs.startswith(b"HTTP/1.1 101"))
                    ws_sock.sendall(b"\x81\x05hello")
                    echo = ws_sock.recv(64)
                    self.assertEqual(echo, b"\x81\x05hello")
                finally:
                    ws_sock.close()

                # 8. Redirect-mode card cannot be proxied even with a cookie.
                tok_redir, _ = store.mint_cookie_token("u10001", c_redir)
                h_red, _ = _raw_http_exchange(
                    unix_path=proxy_sock,
                    raw_request=(
                        f"GET /plugin/10001/xmhubweb12004/app/ HTTP/1.1\r\nHost: nas:443\r\n"
                        f"Cookie: {WEB_APP_COOKIE_PREFIX}12004={tok_redir}\r\n\r\n"
                    ).encode("latin-1"),
                )
                self.assertEqual(_parse_raw_http_head(h_red)[0], 403)

                # 9. Sliding renewal past half TTL, then epoch invalidation on unpin.
                old_tok, _ = store.mint_cookie_token("u10001", c_direct, now=int(time.time()) - (WEB_APP_COOKIE_TTL_SEC // 2 + 100))
                h_ren, _ = _raw_http_exchange(
                    unix_path=proxy_sock,
                    raw_request=(
                        f"GET /plugin/10001/xmhubweb12001/app/default HTTP/1.1\r\nHost: nas:443\r\n"
                        f"Cookie: {WEB_APP_COOKIE_PREFIX}12001={old_tok}\r\n\r\n"
                    ).encode("latin-1"),
                )
                st_ren, hdrs_ren = _parse_raw_http_head(h_ren)
                self.assertEqual(st_ren, 200)
                self.assertTrue(any(f"{WEB_APP_COOKIE_PREFIX}12001=" in v for k, v in hdrs_ren if k.lower() == "set-cookie"))

                store.set_pinned("xmhubweb12001", False)
                h_rev, _ = _raw_http_exchange(
                    unix_path=proxy_sock,
                    raw_request=(
                        f"GET /plugin/10001/xmhubweb12001/app/api/x HTTP/1.1\r\nHost: nas:443\r\n"
                        f"Cookie: {WEB_APP_COOKIE_PREFIX}12001={tok_direct}\r\n\r\n"
                    ).encode("latin-1"),
                )
                self.assertEqual(_parse_raw_http_head(h_rev)[0], 403)
            finally:
                proxy.stop()
                tls_target.shutdown()
                tls_target.server_close()
                target_srv.shutdown()
                target_srv.server_close()


class HubServerCliAndDiagnosticsTest(unittest.TestCase):
    def test_hub_http_api_lan_preview_cli_and_diagnostics(self) -> None:
        target_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockTargetHandler)
        start_test_server(target_srv)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                work = Path(tmp)
                cat_dir, pub_key, _ = build_sample_catalog(work / "cat", numeric_id=20001, port=19502)
                nas_root = work / "nas"
                inst = HubInstaller(cat_dir, pub_key, user_id="u10001", root=nas_root, execute_system=False)
                srv = HubWebServer(("127.0.0.1", 0), installer=inst, trusted_proxy=False)
                srv.lan_auth.reset_password("owner-pass-2026!")
                start_test_server(srv)
                try:
                    base = f"http://127.0.0.1:{srv.server_port}"
                    import urllib.request

                    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                    st_login, body_login, hdrs_login = json_request(
                        opener.open,
                        f"{base}/api/auth/login",
                        {"userId": "u10001", "password": "owner-pass-2026!"},
                        headers={"Origin": base},
                    )
                    self.assertEqual(st_login, 200)
                    csrf = body_login["csrfToken"]
                    cookie = hdrs_login["Set-Cookie"].split(";", 1)[0]
                    auth_hdrs = {"Cookie": cookie, "X-CSRF-Token": csrf, "Origin": base}

                    # Developer mode is OFF and NOT required for Web App card APIs!
                    self.assertFalse(srv.developer_mode.is_enabled())

                    st_probe, b_probe, _ = json_request(
                        opener.open,
                        f"{base}/api/web-apps/probe",
                        {"scheme": "http", "port": target_srv.server_port, "entryPath": "/html-base"},
                        headers=auth_hdrs,
                    )
                    self.assertEqual(st_probe, 200)
                    self.assertTrue(b_probe["probe"]["reachable"])
                    self.assertEqual(b_probe["probe"]["recommendedMode"], "proxy_rewrite_base")

                    st_create, b_create, _ = json_request(
                        opener.open,
                        f"{base}/api/web-apps/create",
                        {
                            "name": "Homebridge",
                            "summary": "Bridge",
                            "target": {"scheme": "http", "port": target_srv.server_port, "entryPath": "/", "tlsInsecure": False},
                            "openMode": "proxy_rewrite_base",
                            "sendForwardedPrefix": True,
                            "pinned": True,
                        },
                        headers=auth_hdrs,
                    )
                    self.assertEqual(st_create, 200)
                    app_key = b_create["app"]["key"]
                    self.assertEqual(app_key, "xmhubweb12001")

                    # Icon route
                    with opener.open(urllib.request.Request(f"{base}/catalog/webapp-icons/{app_key}.png", headers={"Cookie": cookie})) as icon_resp:
                        self.assertEqual(icon_resp.status, 200)
                        self.assertEqual(validate_png_bytes(icon_resp.read()), (256, 256))

                    # LAN preview proxy route works over HTTP/1.1 + WS!
                    with opener.open(urllib.request.Request(f"{base}/web-apps/{app_key}/app/html-base", headers={"Cookie": cookie})) as pv_resp:
                        self.assertEqual(pv_resp.status, 200)
                        self.assertIn(b'<base href="/web-apps/xmhubweb12001/app/">', pv_resp.read())

                    # Diagnostics includes sanitized hub.webApps and excludes epoch!
                    report = collect_diagnostics(installer=inst, include_logs=False)
                    self.assertTrue(report["hub"]["filesPresence"]["webAppsJson"])
                    self.assertIn(app_key, report["hub"]["nativeProjectionKeys"])
                    wa = report["hub"]["webApps"]
                    self.assertEqual((wa["status"], wa["count"], wa["pinnedCount"]), ("ok", 1, 1))
                    self.assertEqual(wa["cards"][0]["key"], app_key)
                    self.assertNotIn("epoch", json.dumps(wa))

                    # CLI subcommands: list, unpin, pin, delete
                    out_list: list[str] = []
                    with patch("builtins.print", side_effect=lambda *a, **_k: out_list.append(" ".join(map(str, a)))):
                        rc = hub_cli.main([
                            "--catalog-dir", str(cat_dir), "--public-key", str(pub_key),
                            "--user-id", "u10001", "--root", str(nas_root), "--no-system",
                            "web-app", "list",
                        ])
                    self.assertEqual(rc, 0)
                    self.assertEqual(json.loads(out_list[-1])["apps"][0]["key"], app_key)

                    out_unpin: list[str] = []
                    with patch("builtins.print", side_effect=lambda *a, **_k: out_unpin.append(" ".join(map(str, a)))):
                        rc2 = hub_cli.main([
                            "--catalog-dir", str(cat_dir), "--public-key", str(pub_key),
                            "--user-id", "u10001", "--root", str(nas_root), "--no-system",
                            "web-app", "unpin", app_key,
                        ])
                    self.assertEqual(rc2, 0)
                    self.assertFalse(json.loads(out_unpin[-1])["app"]["pinned"])

                    out_del: list[str] = []
                    with patch("builtins.print", side_effect=lambda *a, **_k: out_del.append(" ".join(map(str, a)))):
                        rc3 = hub_cli.main([
                            "--catalog-dir", str(cat_dir), "--public-key", str(pub_key),
                            "--user-id", "u10001", "--root", str(nas_root), "--no-system",
                            "web-app", "delete", app_key,
                        ])
                    self.assertEqual(rc3, 0)
                    self.assertTrue(json.loads(out_del[-1])["deleted"])
                    self.assertEqual(load_web_apps_document(inst.hub_root)["apps"], [])
                finally:
                    srv.shutdown()
                    srv.server_close()
        finally:
            target_srv.shutdown()
            target_srv.server_close()


if __name__ == "__main__":
    unittest.main()

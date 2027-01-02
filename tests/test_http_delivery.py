"""Unit and integration tests for shared HTTP static caching, ETag/304, and runtime gzip delivery."""

from __future__ import annotations

import gzip
import hashlib
import http.client
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from http import HTTPStatus
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hub import http_delivery
from hub.installer import HubInstaller
from hub.native_entry import page_request
from hub.security import ZeroTrustPluginHTTPServer, ZeroTrustPluginRequestHandler
from hub.server import HubWebServer

import importlib.util

_DM_SERVER_PATH = REPO_ROOT / "adapters" / "devicemanager" / "runtime" / "server.py"
_dm_spec = importlib.util.spec_from_file_location("dm_server_http_delivery_test", _DM_SERVER_PATH)
assert _dm_spec and _dm_spec.loader
dm_server = importlib.util.module_from_spec(_dm_spec)
sys.modules[_dm_spec.name] = dm_server
_dm_spec.loader.exec_module(dm_server)


def _request(
    port: int,
    method: str,
    path: str,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request(method, path, headers=headers or {})
        resp = conn.getresponse()
        body = resp.read()
        hdrs = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, hdrs, body
    finally:
        conn.close()


class _DemoPluginHandler(ZeroTrustPluginRequestHandler):
    def handle_api_get(self, base_prefix: str, sub_path: str, query: str) -> None:
        if sub_path == "/api/large":
            self._send_json(
                HTTPStatus.OK,
                {"ok": True, "items": [{"id": i, "label": f"plugin-row-{i:04d}"} for i in range(120)]},
            )
            return
        if sub_path == "/api/small":
            self._send_json(HTTPStatus.OK, {"ok": True})
            return
        if sub_path == "/api/error-large":
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"ok": False, "error": "x" * 2048},
            )
            return
        if sub_path == "/api/cookie-large":
            self._send_json(
                HTTPStatus.OK,
                {"ok": True, "payload": "y" * 2048},
                {"Set-Cookie": "demo=1; HttpOnly; SameSite=Strict"},
            )
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})


class HttpDeliveryUnitTest(unittest.TestCase):
    def test_accepts_gzip_parsing(self) -> None:
        self.assertTrue(http_delivery.accepts_gzip("gzip"))
        self.assertTrue(http_delivery.accepts_gzip("deflate, gzip, br"))
        self.assertTrue(http_delivery.accepts_gzip("x-gzip;q=0.8"))
        self.assertTrue(http_delivery.accepts_gzip("*;q=0.5"))
        self.assertTrue(http_delivery.accepts_gzip(["br", "gzip;q=0.1"]))
        self.assertFalse(http_delivery.accepts_gzip(None))
        self.assertFalse(http_delivery.accepts_gzip(""))
        self.assertFalse(http_delivery.accepts_gzip("br, deflate"))
        self.assertFalse(http_delivery.accepts_gzip("gzip;q=0"))
        self.assertFalse(http_delivery.accepts_gzip("gzip;q=0.000, *;q=1"))
        self.assertFalse(http_delivery.accepts_gzip("*;q=0"))
        self.assertFalse(http_delivery.accepts_gzip("gzip;q=invalid"))

    def test_etag_matches_rfc9110(self) -> None:
        etag = '"abcdef0123456789"'
        self.assertTrue(http_delivery.etag_matches(etag, etag))
        self.assertTrue(http_delivery.etag_matches(f"W/{etag}", etag))
        self.assertTrue(http_delivery.etag_matches(f'"other", {etag}', etag))
        self.assertTrue(http_delivery.etag_matches("*", etag))
        self.assertFalse(http_delivery.etag_matches('"different"', etag))
        self.assertFalse(http_delivery.etag_matches(None, etag))

    def test_static_asset_cache_hit_invalidation_and_lru_eviction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            a = root / "a.js"
            b = root / "b.css"
            raw_a = ("console.log('alpha');\n" * 120).encode("utf-8")
            raw_b = ("body { color: #111; }\n" * 120).encode("utf-8")
            a.write_bytes(raw_a)
            b.write_bytes(raw_b)

            # Fit both individually, but force LRU eviction when both are inserted.
            first_probe = http_delivery.StaticAssetCache(max_bytes=1024 * 1024).get(a)
            assert first_probe is not None
            self.assertIsNotNone(first_probe.gzip_bytes)
            self.assertIsNotNone(first_probe.gzip_etag)
            assert first_probe.gzip_bytes is not None
            self.assertEqual(gzip.decompress(first_probe.gzip_bytes), raw_a)
            self.assertEqual(first_probe.etag, f'"{hashlib.sha256(raw_a).hexdigest()}"')
            self.assertEqual(
                first_probe.gzip_etag,
                f'"{hashlib.sha256(first_probe.gzip_bytes).hexdigest()}"',
            )
            self.assertNotEqual(first_probe.etag, first_probe.gzip_etag)

            cache = http_delivery.StaticAssetCache(max_bytes=first_probe.mem_bytes + 32)
            entry_a1 = cache.get(a)
            assert entry_a1 is not None
            with patch.object(Path, "read_bytes", side_effect=AssertionError("unexpected disk read")):
                entry_a2 = cache.get(a)
            self.assertIs(entry_a1, entry_a2)

            # Inserting b must evict a to honor max_bytes.
            entry_b = cache.get(b)
            assert entry_b is not None
            self.assertLessEqual(cache.current_bytes, cache.max_bytes)

            # Modifying b on disk invalidates the cached entry via mtime_ns/size.
            raw_b2 = raw_b + b"/* updated */\n"
            b.write_bytes(raw_b2)
            os.utime(b, ns=(b.stat().st_atime_ns, b.stat().st_mtime_ns + 5_000_000))
            entry_b2 = cache.get(b)
            assert entry_b2 is not None
            self.assertNotEqual(entry_b2.etag, entry_b.etag)
            self.assertEqual(entry_b2.raw_bytes, raw_b2)

    def test_negotiate_payload_delivery_guardrails(self) -> None:
        big = ("{\"k\":\"" + "a" * 2048 + "\"}").encode("utf-8")
        # HTML is never compressed
        out, hdrs = http_delivery.negotiate_payload_delivery(
            200, b"<html>" + b"x" * 2048 + b"</html>", "text/html; charset=utf-8", None, ["gzip"]
        )
        self.assertNotIn("Content-Encoding", hdrs)
        self.assertEqual(len(out), 2048 + 13)

        # PNG is never compressed
        png_like = b"\x89PNG" + b"\x00" * 2048
        out, hdrs = http_delivery.negotiate_payload_delivery(
            200, png_like, "image/png", None, ["gzip"]
        )
        self.assertNotIn("Content-Encoding", hdrs)
        self.assertEqual(out, png_like)

        # Set-Cookie skips compression
        out, hdrs = http_delivery.negotiate_payload_delivery(
            200, big, "application/json; charset=utf-8", {"Set-Cookie": "sid=abc"}, ["gzip"]
        )
        self.assertNotIn("Content-Encoding", hdrs)
        self.assertEqual(out, big)

        # Error status >= 400 skips compression
        out, hdrs = http_delivery.negotiate_payload_delivery(
            400, big, "application/json; charset=utf-8", None, ["gzip"]
        )
        self.assertNotIn("Content-Encoding", hdrs)
        self.assertEqual(out, big)

        # Small payload < 1024 bytes skips compression
        small = b'{"ok":true}'
        out, hdrs = http_delivery.negotiate_payload_delivery(
            200, small, "application/json; charset=utf-8", None, ["gzip"]
        )
        self.assertNotIn("Content-Encoding", hdrs)
        self.assertEqual(out, small)

        # Existing Vary header is merged without duplication
        out, hdrs = http_delivery.negotiate_payload_delivery(
            200, big, "application/json; charset=utf-8", {"Vary": "Origin"}, ["gzip"]
        )
        self.assertEqual(hdrs.get("Content-Encoding"), "gzip")
        self.assertEqual(hdrs.get("Vary"), "Origin, Accept-Encoding")
        self.assertEqual(gzip.decompress(out), big)


class _DummyDMBackend:
    def __init__(self, state_dir: Path) -> None:
        self.state_dir = state_dir
        self.ups_pairing = _DummyUpsPairing()

    def get_details(self) -> dict:
        return {
            "ok": True,
            "history": [
                {"ts": 1700000000 + i * 60, "cpu": 12.5, "mem": 41.2, "netRx": 10240, "netTx": 2048}
                for i in range(1440)
            ],
        }


class _DummyUpsPairing:
    def status(self) -> dict:
        return {"paired": False}


class HttpDeliveryIntegrationTest(unittest.TestCase):
    def _assert_security_headers(self, hdrs: dict[str, str]) -> None:
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
        self.assertEqual(hdrs.get("x-frame-options"), "SAMEORIGIN")
        self.assertIn("default-src 'self'", hdrs.get("content-security-policy", ""))
        self.assertIn("script-src 'self'", hdrs.get("content-security-policy", ""))

    def test_hub_server_static_caching_etag_304_gzip_and_html_guardrails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalog_dir = root / "catalog"
            catalog_dir.mkdir(parents=True)
            installer = HubInstaller(
                catalog_dir=catalog_dir,
                public_key=catalog_dir / "pub.pem",
                user_id="u10001",
                root=root,
                execute_system=False,
            )
            proxy_token = "p" * 32
            server = HubWebServer(
                ("127.0.0.1", 0),
                installer=installer,
                trusted_proxy=True,
                proxy_token=proxy_token,
            )
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                css_path = REPO_ROOT / "hub" / "web" / "styles.css"
                css_bytes = css_path.read_bytes()
                css_ver = hashlib.sha256(css_bytes).hexdigest()[:16]

                # 1. Versioned static asset with gzip
                status, hdrs, body = _request(
                    port, "GET", f"/styles.css?v={css_ver}", {"Accept-Encoding": "gzip"}
                )
                self.assertEqual(status, 200)
                self.assertEqual(hdrs.get("content-encoding"), "gzip")
                self.assertEqual(hdrs.get("vary"), "Accept-Encoding")
                self.assertEqual(hdrs.get("cache-control"), "private, max-age=31536000, immutable")
                etag = hdrs.get("etag", "")
                self.assertTrue(etag.startswith('"') and etag.endswith('"'))
                self._assert_security_headers(hdrs)
                self.assertEqual(gzip.decompress(body), css_bytes)
                self.assertLess(len(body), len(css_bytes) // 3)

                # 2. Unversioned static asset -> private, no-cache
                status_unv, hdrs_unv, _ = _request(port, "GET", "/styles.css", {"Accept-Encoding": "gzip"})
                self.assertEqual(status_unv, 200)
                self.assertEqual(hdrs_unv.get("cache-control"), "private, no-cache")
                self.assertEqual(hdrs_unv.get("etag"), etag)

                # 3. Repeat with If-None-Match on GET and HEAD -> 304, empty body, zero disk reads
                with patch.object(Path, "read_bytes", side_effect=AssertionError("unexpected disk read")):
                    for method in ("GET", "HEAD"):
                        st304, hdrs304, body304 = _request(
                            port,
                            method,
                            f"/styles.css?v={css_ver}",
                            {"Accept-Encoding": "gzip", "If-None-Match": etag},
                        )
                        self.assertEqual(st304, 304)
                        self.assertEqual(body304, b"")
                        self.assertEqual(hdrs304.get("etag"), etag)
                        self.assertEqual(hdrs304.get("cache-control"), "private, max-age=31536000, immutable")
                        self.assertEqual(hdrs304.get("vary"), "Accept-Encoding")
                        self._assert_security_headers(hdrs304)

                # 4. index.html -> uncompressed, Cache-Control: no-store, Set-Cookie intact, strict CSP
                st_html, hdrs_html, body_html = _request(
                    port,
                    "GET",
                    "/",
                    {
                        "Accept-Encoding": "gzip",
                        "X-Xiaomi-Proxy-Token": proxy_token,
                        "X-Xiaomi-Authenticated-User": "u10001",
                    },
                )
                self.assertEqual(st_html, 200)
                self.assertNotIn("content-encoding", hdrs_html)
                self.assertEqual(hdrs_html.get("cache-control"), "no-store")
                self.assertIn("xiaomi_plugin_hub_session=", hdrs_html.get("set-cookie", ""))
                self._assert_security_headers(hdrs_html)
                self.assertIn(b"<!doctype html>", body_html.lower())

                # 5. PNG icon -> never gzipped
                st_png, hdrs_png, body_png = _request(
                    port, "GET", "/icon.png", {"Accept-Encoding": "gzip"}
                )
                self.assertEqual(st_png, 200)
                self.assertNotIn("content-encoding", hdrs_png)
                self.assertEqual(hdrs_png.get("cache-control"), "private, no-cache")
                self.assertTrue(body_png.startswith(b"\x89PNG"))
            finally:
                server.shutdown()
                server.server_close()

    def test_zero_trust_plugin_handler_caching_gzip_and_invalidation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ui_dir = root / "ui"
            assets_dir = ui_dir / "assets"
            assets_dir.mkdir(parents=True)
            (ui_dir / "index.html").write_text(
                "<!doctype html><html><head><meta name='csrf-token' content='__CSRF_TOKEN__' />"
                "<meta name='session-token' content='__SESSION_TOKEN__' /></head><body>demo</body></html>",
                encoding="utf-8",
            )
            bundle = assets_dir / "demo.js"
            raw_v1 = ("export const value = 'plugin-bundle-v1';\n" * 120).encode("utf-8")
            bundle.write_bytes(raw_v1)
            ver_v1 = hashlib.sha256(raw_v1).hexdigest()[:16]

            server = ZeroTrustPluginHTTPServer(
                ("127.0.0.1", 0),
                _DemoPluginHandler,
                plugin_id="demo",
                ui_key="demo",
                cookie_name="xiaomi_demo_session",
                session_header_name="X-Demo-Session",
                state_dir=root / "state",
                ui_dir=ui_dir,
                dev=True,
            )
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                # 1. Versioned JS asset
                st, hdrs, body = _request(
                    port, "GET", f"/assets/demo.js?v={ver_v1}", {"Accept-Encoding": "gzip"}
                )
                self.assertEqual(st, 200)
                self.assertEqual(hdrs.get("content-encoding"), "gzip")
                self.assertEqual(hdrs.get("vary"), "Accept-Encoding")
                self.assertEqual(hdrs.get("cache-control"), "private, max-age=31536000, immutable")
                etag_v1 = hdrs.get("etag", "")
                self._assert_security_headers(hdrs)
                self.assertEqual(gzip.decompress(body), raw_v1)

                # 2. 304 on GET and HEAD with zero disk reads
                with patch.object(Path, "read_bytes", side_effect=AssertionError("unexpected disk read")):
                    for method in ("GET", "HEAD"):
                        st304, hdrs304, body304 = _request(
                            port,
                            method,
                            f"/assets/demo.js?v={ver_v1}",
                            {"Accept-Encoding": "gzip", "If-None-Match": etag_v1},
                        )
                        self.assertEqual(st304, 304)
                        self.assertEqual(body304, b"")
                        self.assertEqual(hdrs304.get("etag"), etag_v1)
                        self._assert_security_headers(hdrs304)

                # 3. File modification invalidates cache and changes ETag
                raw_v2 = ("export const value = 'plugin-bundle-v2-updated';\n" * 130).encode("utf-8")
                bundle.write_bytes(raw_v2)
                os.utime(bundle, ns=(bundle.stat().st_atime_ns, bundle.stat().st_mtime_ns + 5_000_000))
                st_new, hdrs_new, body_new = _request(
                    port,
                    "GET",
                    f"/assets/demo.js?v={ver_v1}",
                    {"Accept-Encoding": "gzip", "If-None-Match": etag_v1},
                )
                self.assertEqual(st_new, 200)
                self.assertNotEqual(hdrs_new.get("etag"), etag_v1)
                # Stale ?v= no longer matches new fingerprint -> falls back to no-cache
                self.assertEqual(hdrs_new.get("cache-control"), "private, no-cache")
                self.assertEqual(gzip.decompress(body_new), raw_v2)

                # 4. Large JSON API -> gzipped with Cache-Control: no-store
                st_api, hdrs_api, body_api = _request(
                    port, "GET", "/api/large", {"Accept-Encoding": "gzip"}
                )
                self.assertEqual(st_api, 200)
                self.assertEqual(hdrs_api.get("content-encoding"), "gzip")
                self.assertEqual(hdrs_api.get("cache-control"), "no-store")
                self.assertEqual(hdrs_api.get("vary"), "Accept-Encoding")
                parsed = json.loads(gzip.decompress(body_api).decode("utf-8"))
                self.assertEqual(len(parsed["items"]), 120)

                # 5. Small JSON, error JSON, Set-Cookie JSON, and index.html -> never compressed
                for path, expected_status in (
                    ("/api/small", 200),
                    ("/api/error-large", 500),
                    ("/api/cookie-large", 200),
                    ("/index.html", 200),
                ):
                    st_nc, hdrs_nc, _ = _request(port, "GET", path, {"Accept-Encoding": "gzip"})
                    self.assertEqual(st_nc, expected_status, path)
                    self.assertNotIn("content-encoding", hdrs_nc, path)
                    self.assertEqual(hdrs_nc.get("cache-control"), "no-store", path)
            finally:
                server.shutdown()
                server.server_close()

    def test_devicemanager_server_static_caching_and_api_details_gzip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ui_dir = REPO_ROOT / "adapters" / "devicemanager" / "ui"
            backend = _DummyDMBackend(root / "state")
            server = dm_server.DeviceManagerHTTPServer(
                ("127.0.0.1", 0),
                backend=backend,
                ui_dir=ui_dir,
                dev=True,
            )
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                js_path = ui_dir / "assets" / "devicemanager.js"
                js_bytes = js_path.read_bytes()
                js_ver = hashlib.sha256(js_bytes).hexdigest()[:16]

                # 1. Versioned static bundle -> gzip + immutable
                st, hdrs, body = _request(
                    port, "GET", f"/assets/devicemanager.js?v={js_ver}", {"Accept-Encoding": "gzip"}
                )
                self.assertEqual(st, 200)
                self.assertEqual(hdrs.get("content-encoding"), "gzip")
                self.assertEqual(hdrs.get("cache-control"), "private, max-age=31536000, immutable")
                self.assertEqual(hdrs.get("vary"), "Accept-Encoding")
                etag = hdrs.get("etag", "")
                self._assert_security_headers(hdrs)
                self.assertEqual(gzip.decompress(body), js_bytes)
                self.assertLess(len(body), len(js_bytes) // 3)

                # 2. 304 on repeat with zero disk reads
                with patch.object(Path, "read_bytes", side_effect=AssertionError("unexpected disk read")):
                    st304, hdrs304, body304 = _request(
                        port,
                        "GET",
                        f"/assets/devicemanager.js?v={js_ver}",
                        {"Accept-Encoding": "gzip", "If-None-Match": etag},
                    )
                    self.assertEqual(st304, 304)
                    self.assertEqual(body304, b"")
                    self.assertEqual(hdrs304.get("etag"), etag)
                    self._assert_security_headers(hdrs304)

                # 3. /index.html -> uncompressed + Set-Cookie + no-store
                st_idx, hdrs_idx, _ = _request(port, "GET", "/", {"Accept-Encoding": "gzip"})
                self.assertEqual(st_idx, 200)
                self.assertNotIn("content-encoding", hdrs_idx)
                self.assertEqual(hdrs_idx.get("cache-control"), "no-store")
                cookie = hdrs_idx.get("set-cookie", "").split(";", 1)[0]
                self.assertTrue(cookie.startswith("xiaomi_devicemanager_session="))

                # 4. /api/details -> gzipped JSON with Cache-Control: no-store
                st_det, hdrs_det, body_det = _request(
                    port,
                    "GET",
                    "/api/details",
                    {"Accept-Encoding": "gzip", "Cookie": cookie},
                )
                self.assertEqual(st_det, 200)
                self.assertEqual(hdrs_det.get("content-encoding"), "gzip")
                self.assertEqual(hdrs_det.get("cache-control"), "no-store")
                self.assertEqual(hdrs_det.get("vary"), "Accept-Encoding")
                raw_json = gzip.decompress(body_det)
                parsed = json.loads(raw_json.decode("utf-8"))
                self.assertEqual(len(parsed["history"]), 1440)
                self.assertLess(len(body_det), len(raw_json) // 5)
            finally:
                server.shutdown()
                server.server_close()

    def test_app_proxy_page_request_preserves_gzip_etag_and_304(self) -> None:
        if not hasattr(os, "uname"):
            self.skipTest("Unix domain socket test requires POSIX")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sock_path = root / "hub.sock"
            catalog_dir = root / "catalog"
            catalog_dir.mkdir(parents=True)
            proxy_token = "t" * 32
            installer = HubInstaller(
                catalog_dir=catalog_dir,
                public_key=catalog_dir / "pub.pem",
                user_id="u10001",
                root=root,
                execute_system=False,
            )
            server = HubWebServer(
                sock_path,
                installer=installer,
                proxy_token=proxy_token,
                cgi_proxy_token=proxy_token,
                trusted_proxy=True,
                require_account_header=True,
            )
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                css_bytes = (REPO_ROOT / "hub" / "web" / "styles.css").read_bytes()
                css_ver = hashlib.sha256(css_bytes).hexdigest()[:16]
                access = {"user_id": "u10001", "allowed_users": ["u10001"], "proxy_token": proxy_token}
                env = {
                    "USER": "u10001",
                    "REQUEST_METHOD": "GET",
                    "REQUEST_URI": f"/plugin/u10001/pluginhub/styles.css?v={css_ver}",
                    "HTTP_HOST": "nas.local",
                    "HTTP_ACCEPT_ENCODING": "gzip",
                }
                with patch("hub.native_entry.SOCKET", str(sock_path)):
                    status, resp_hdrs, body = page_request(
                        env, io.BytesIO(b""), access, proxy_token=proxy_token
                    )
                hdr_map = {k.lower(): v for k, v in resp_hdrs}
                self.assertEqual(status, 200)
                self.assertEqual(hdr_map.get("content-encoding"), "gzip")
                self.assertEqual(hdr_map.get("cache-control"), "private, max-age=31536000, immutable")
                self.assertEqual(hdr_map.get("vary"), "Accept-Encoding")
                self.assertEqual(gzip.decompress(body), css_bytes)
                etag = hdr_map.get("etag", "")
                self.assertTrue(etag)

                env_304 = {**env, "HTTP_IF_NONE_MATCH": etag}
                with patch("hub.native_entry.SOCKET", str(sock_path)):
                    status304, resp_hdrs304, body304 = page_request(
                        env_304, io.BytesIO(b""), access, proxy_token=proxy_token
                    )
                hdr_map304 = {k.lower(): v for k, v in resp_hdrs304}
                self.assertEqual(status304, 304)
                self.assertEqual(body304, b"")
                self.assertEqual(hdr_map304.get("etag"), etag)
                self.assertEqual(hdr_map304.get("cache-control"), "private, max-age=31536000, immutable")
            finally:
                server.shutdown()
                server.server_close()

    def test_cross_encoding_strong_etag_and_conditional_get_head(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ui_dir = root / "ui"
            assets_dir = ui_dir / "assets"
            assets_dir.mkdir(parents=True)
            (ui_dir / "index.html").write_text("<!doctype html><html><body>demo</body></html>", encoding="utf-8")
            css_file = assets_dir / "theme.css"
            raw_css = ("body { background: #101418; color: #f5f7fa; }\n" * 200).encode("utf-8")
            css_file.write_bytes(raw_css)

            server = ZeroTrustPluginHTTPServer(
                ("127.0.0.1", 0),
                _DemoPluginHandler,
                plugin_id="demo",
                ui_key="demo",
                cookie_name="xiaomi_demo_session",
                session_header_name="X-Demo-Session",
                state_dir=root / "state",
                ui_dir=ui_dir,
                dev=True,
            )
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                # 1. Fetch gzip representation
                st_gz, hdrs_gz, body_gz = _request(
                    port, "GET", "/assets/theme.css", {"Accept-Encoding": "gzip"}
                )
                self.assertEqual(st_gz, 200)
                self.assertEqual(hdrs_gz.get("content-encoding"), "gzip")
                self.assertEqual(hdrs_gz.get("vary"), "Accept-Encoding")
                self.assertEqual(gzip.decompress(body_gz), raw_css)
                etag_gz = hdrs_gz.get("etag", "")
                self.assertEqual(etag_gz, f'"{hashlib.sha256(body_gz).hexdigest()}"')

                # 2. Fetch identity representation
                st_id, hdrs_id, body_id = _request(
                    port, "GET", "/assets/theme.css", {"Accept-Encoding": "identity"}
                )
                self.assertEqual(st_id, 200)
                self.assertNotIn("content-encoding", hdrs_id)
                self.assertEqual(hdrs_id.get("vary"), "Accept-Encoding")
                self.assertEqual(body_id, raw_css)
                etag_id = hdrs_id.get("etag", "")
                self.assertEqual(etag_id, f'"{hashlib.sha256(raw_css).hexdigest()}"')
                self.assertNotEqual(etag_gz, etag_id)

                # 3. Cross-encoding If-None-Match MUST NOT return 304 on GET or HEAD
                for method in ("GET", "HEAD"):
                    st_x1, hdrs_x1, body_x1 = _request(
                        port,
                        method,
                        "/assets/theme.css",
                        {"Accept-Encoding": "identity", "If-None-Match": etag_gz},
                    )
                    self.assertEqual(st_x1, 200)
                    self.assertNotIn("content-encoding", hdrs_x1)
                    self.assertEqual(hdrs_x1.get("etag"), etag_id)
                    self.assertEqual(hdrs_x1.get("content-length"), str(len(raw_css)))
                    self.assertEqual(body_x1, raw_css if method == "GET" else b"")

                    st_x2, hdrs_x2, body_x2 = _request(
                        port,
                        method,
                        "/assets/theme.css",
                        {"Accept-Encoding": "gzip", "If-None-Match": etag_id},
                    )
                    self.assertEqual(st_x2, 200)
                    self.assertEqual(hdrs_x2.get("content-encoding"), "gzip")
                    self.assertEqual(hdrs_x2.get("etag"), etag_gz)
                    self.assertEqual(hdrs_x2.get("content-length"), str(len(body_gz)))
                    self.assertEqual(body_x2, body_gz if method == "GET" else b"")

                # 4. Same-encoding If-None-Match returns 304 with the matching representation's ETag
                with patch.object(Path, "read_bytes", side_effect=AssertionError("unexpected disk read")):
                    for method in ("GET", "HEAD"):
                        st_m1, hdrs_m1, body_m1 = _request(
                            port,
                            method,
                            "/assets/theme.css",
                            {"Accept-Encoding": "gzip", "If-None-Match": etag_gz},
                        )
                        self.assertEqual(st_m1, 304)
                        self.assertEqual(body_m1, b"")
                        self.assertEqual(hdrs_m1.get("etag"), etag_gz)

                        st_m2, hdrs_m2, body_m2 = _request(
                            port,
                            method,
                            "/assets/theme.css",
                            {"Accept-Encoding": "identity", "If-None-Match": etag_id},
                        )
                        self.assertEqual(st_m2, 304)
                        self.assertEqual(body_m2, b"")
                        self.assertEqual(hdrs_m2.get("etag"), etag_id)

                    # Multi-tag If-None-Match containing both variants matches the selected representation
                    st_both, hdrs_both, body_both = _request(
                        port,
                        "GET",
                        "/assets/theme.css",
                        {"Accept-Encoding": "identity", "If-None-Match": f"{etag_gz}, {etag_id}"},
                    )
                    self.assertEqual(st_both, 304)
                    self.assertEqual(body_both, b"")
                    self.assertEqual(hdrs_both.get("etag"), etag_id)
            finally:
                server.shutdown()
                server.server_close()


class PluginSdkRuntimeHttpDeliveryTest(unittest.TestCase):
    @staticmethod
    def _call_wsgi(
        app,
        method: str,
        path: str,
        *,
        query: str = "",
        headers: dict[str, str] | None = None,
        owner: str = "u10001",
        token: str = "tok-sdk-http",
    ) -> tuple[str, list[tuple[str, str]], bytes]:
        environ: dict[str, object] = {
            "REQUEST_METHOD": method,
            "PATH_INFO": path,
            "QUERY_STRING": query,
            "HTTP_X_XIAOMI_AUTHENTICATED_USER": owner,
            "HTTP_X_XIAOMI_PROXY_TOKEN": token,
        }
        for key, val in (headers or {}).items():
            environ["HTTP_" + key.upper().replace("-", "_")] = val
        captured_status: list[str] = []
        captured_headers: list[tuple[str, str]] = []

        def start_response(status_line: str, resp_headers: list[tuple[str, str]], _exc=None):
            captured_status.append(status_line)
            captured_headers[:] = list(resp_headers)

        body_iter = app(environ, start_response)
        try:
            body = b"".join(body_iter)
        finally:
            close = getattr(body_iter, "close", None)
            if callable(close):
                close()
        return captured_status[-1], captured_headers, body

    def test_plugin_sdk_static_gzip_etag_304_immutable_head_and_real_bundle_reduction(self) -> None:
        from plugin_sdk import runtime as sdk_runtime

        for plugin_id, asset_names in (
            ("micloudbackup", ("assets/micloudbackup.js", "styles.css")),
            ("songloft", ("assets/songloft.js", "styles.css")),
        ):
            ui_dir = REPO_ROOT / "adapters" / plugin_id / "ui"
            app = sdk_runtime.plugin_application(plugin_id, "u10001", "tok-sdk-http", ui_dir, None)
            prefix = f"/plugin/u10001/{plugin_id}/"

            total_raw = 0
            total_gz = 0
            for rel in asset_names:
                raw_bytes = (ui_dir / rel).read_bytes()
                sha_hex = hashlib.sha256(raw_bytes).hexdigest()
                total_raw += len(raw_bytes)

                # 1. Versioned asset with Accept-Encoding: gzip -> 200 immutable gzip
                st_gz, hdrs_gz_list, body_gz = self._call_wsgi(
                    app, "GET", prefix + rel, query=f"v={sha_hex[:16]}", headers={"Accept-Encoding": "gzip"}
                )
                hdrs_gz = {k.lower(): v for k, v in hdrs_gz_list}
                self.assertEqual(st_gz, "200 OK")
                self.assertEqual(hdrs_gz.get("content-encoding"), "gzip")
                self.assertEqual(hdrs_gz.get("vary"), "Accept-Encoding")
                self.assertEqual(hdrs_gz.get("x-content-type-options"), "nosniff")
                self.assertEqual(hdrs_gz.get("cache-control"), http_delivery.IMMUTABLE_CACHE_CONTROL)
                self.assertEqual(hdrs_gz.get("content-length"), str(len(body_gz)))
                self.assertEqual(gzip.decompress(body_gz), raw_bytes)
                etag_gz = hdrs_gz.get("etag", "")
                self.assertEqual(etag_gz, f'"{hashlib.sha256(body_gz).hexdigest()}"')
                total_gz += len(body_gz)

                # 2. Same asset without Accept-Encoding -> uncompressed with distinct raw ETag
                st_id, hdrs_id_list, body_id = self._call_wsgi(
                    app, "GET", prefix + rel, query=f"v={sha_hex[:16]}"
                )
                hdrs_id = {k.lower(): v for k, v in hdrs_id_list}
                self.assertEqual(st_id, "200 OK")
                self.assertNotIn("content-encoding", hdrs_id)
                self.assertEqual(hdrs_id.get("vary"), "Accept-Encoding")
                self.assertEqual(hdrs_id.get("x-content-type-options"), "nosniff")
                self.assertEqual(hdrs_id.get("cache-control"), http_delivery.IMMUTABLE_CACHE_CONTROL)
                self.assertEqual(body_id, raw_bytes)
                etag_id = hdrs_id.get("etag", "")
                self.assertEqual(etag_id, f'"{sha_hex}"')
                self.assertNotEqual(etag_gz, etag_id)

                # 3. HEAD returns bodyless response with matching representation headers
                st_head, hdrs_head_list, body_head = self._call_wsgi(
                    app, "HEAD", prefix + rel, query=f"v={sha_hex[:16]}", headers={"Accept-Encoding": "gzip"}
                )
                hdrs_head = {k.lower(): v for k, v in hdrs_head_list}
                self.assertEqual(st_head, "200 OK")
                self.assertEqual(body_head, b"")
                self.assertEqual(hdrs_head.get("content-encoding"), "gzip")
                self.assertEqual(hdrs_head.get("content-length"), str(len(body_gz)))
                self.assertEqual(hdrs_head.get("etag"), etag_gz)

                # 4. Cross-encoding If-None-Match must not falsely 304
                st_x, hdrs_x_list, body_x = self._call_wsgi(
                    app, "GET", prefix + rel, query=f"v={sha_hex[:16]}",
                    headers={"Accept-Encoding": "identity", "If-None-Match": etag_gz},
                )
                self.assertEqual(st_x, "200 OK")
                self.assertEqual(body_x, raw_bytes)
                self.assertEqual({k.lower(): v for k, v in hdrs_x_list}.get("etag"), etag_id)

                # 5. Mismatched ?v= hash falls back to private, no-cache
                st_badv, hdrs_badv_list, _ = self._call_wsgi(
                    app, "GET", prefix + rel, query="v=0000000000000000", headers={"Accept-Encoding": "gzip"}
                )
                self.assertEqual(st_badv, "200 OK")
                self.assertEqual(
                    {k.lower(): v for k, v in hdrs_badv_list}.get("cache-control"),
                    http_delivery.REVALIDATE_CACHE_CONTROL,
                )

            # Verify substantial real-world gzip reduction (>65%)
            self.assertLess(total_gz, total_raw * 0.35, f"{plugin_id}: {total_gz} vs {total_raw}")

            # 6. index.html is never compressed, emits private, no-cache + ETag, and revalidates with 304
            st_html, hdrs_html_list, body_html = self._call_wsgi(
                app, "GET", prefix + "index.html", headers={"Accept-Encoding": "gzip"}
            )
            hdrs_html = {k.lower(): v for k, v in hdrs_html_list}
            self.assertEqual(st_html, "200 OK")
            self.assertNotIn("content-encoding", hdrs_html)
            self.assertEqual(hdrs_html.get("cache-control"), http_delivery.REVALIDATE_CACHE_CONTROL)
            self.assertEqual(hdrs_html.get("vary"), "Accept-Encoding")
            self.assertEqual(hdrs_html.get("x-content-type-options"), "nosniff")
            self.assertEqual(body_html, (ui_dir / "index.html").read_bytes())
            html_etag = hdrs_html.get("etag", "")
            self.assertTrue(html_etag.startswith('"'))

            with patch.object(Path, "read_bytes", side_effect=AssertionError("unexpected disk read")):
                for method in ("GET", "HEAD"):
                    st_304, hdrs_304_list, body_304 = self._call_wsgi(
                        app, method, prefix + "index.html",
                        headers={"Accept-Encoding": "gzip", "If-None-Match": html_etag},
                    )
                    hdrs_304 = {k.lower(): v for k, v in hdrs_304_list}
                    self.assertEqual(st_304, "304 Not Modified")
                    self.assertEqual(body_304, b"")
                    self.assertEqual(hdrs_304.get("etag"), html_etag)
                    self.assertEqual(hdrs_304.get("cache-control"), http_delivery.REVALIDATE_CACHE_CONTROL)
                    self.assertEqual(hdrs_304.get("vary"), "Accept-Encoding")
                    self.assertEqual(hdrs_304.get("x-content-type-options"), "nosniff")

            # 7. /healthz behavior remains unchanged
            st_hz, hdrs_hz_list, body_hz = self._call_wsgi(app, "GET", "/healthz")
            self.assertEqual(st_hz, "200 OK")
            self.assertEqual({k.lower(): v for k, v in hdrs_hz_list}.get("content-type"), "application/json; charset=utf-8")
            self.assertEqual(json.loads(body_hz.decode("utf-8"))["ok"], True)

    def test_plugin_sdk_wsgi_api_gzip_negotiation_and_guardrails(self) -> None:
        from plugin_sdk import runtime as sdk_runtime

        seen_env: list[dict[str, object]] = []
        stream_chunks_consumed: list[int] = []
        large_json = json.dumps({"ok": True, "rows": [{"i": i, "v": "payload-data"} for i in range(120)]}).encode("utf-8")
        self.assertGreaterEqual(len(large_json), http_delivery.GZIP_MIN_BYTES)

        def backend(environ, start_response):
            seen_env.append(dict(environ))
            route = environ["PATH_INFO"]
            if route == "/api/large":
                start_response(
                    "200 OK",
                    [
                        ("Content-Type", "application/json; charset=utf-8"),
                        ("Content-Length", str(len(large_json))),
                        ("Vary", "Origin"),
                    ],
                )
                return [large_json]
            if route == "/api/small":
                raw = b'{"ok":true}'
                start_response("200 OK", [("Content-Type", "application/json"), ("Content-Length", str(len(raw)))])
                return [raw]
            if route == "/api/html":
                raw = b"<html><body>" + b"hello world " * 200 + b"</body></html>"
                start_response("200 OK", [("Content-Type", "text/html; charset=utf-8"), ("Content-Length", str(len(raw)))])
                return [raw]
            if route == "/api/xhtml":
                raw = b"<html xmlns='http://www.w3.org/1999/xhtml'>" + b"x" * 2048 + b"</html>"
                start_response("200 OK", [("Content-Type", "application/xhtml+xml"), ("Content-Length", str(len(raw)))])
                return [raw]
            if route == "/api/cookie":
                start_response(
                    "200 OK",
                    [
                        ("Content-Type", "application/json"),
                        ("Content-Length", str(len(large_json))),
                        ("Set-Cookie", "a=1; HttpOnly"),
                        ("Set-Cookie", "b=2; SameSite=Strict"),
                    ],
                )
                return [large_json]
            if route == "/api/error":
                start_response(
                    "500 Internal Server Error",
                    [("Content-Type", "application/json"), ("Content-Length", str(len(large_json)))],
                )
                return [large_json]
            if route == "/api/preencoded":
                gz = http_delivery.compress_gzip(large_json)
                start_response(
                    "200 OK",
                    [
                        ("Content-Type", "application/json"),
                        ("Content-Encoding", "gzip"),
                        ("Content-Length", str(len(gz))),
                    ],
                )
                return [gz]
            if route == "/api/stream":
                start_response("200 OK", [("Content-Type", "application/json")])

                def _gen():
                    for idx in range(3):
                        stream_chunks_consumed.append(idx)
                        yield b'{"chunk":"' + (b"z" * 600) + b'"}\n'

                return _gen()
            start_response("404 Not Found", [("Content-Type", "application/json")])
            return [b'{"ok":false}']

        with tempfile.TemporaryDirectory() as tmp:
            app = sdk_runtime.plugin_application("demo", "u10001", "tok-sdk-http", Path(tmp), backend)
            prefix = "/plugin/u10001/demo/"

            # 1. HTTP_ACCEPT_ENCODING preserved, unrelated HTTP_* stripped, large JSON compressed
            st, hdrs_list, body = self._call_wsgi(
                app,
                "GET",
                prefix + "api/large",
                headers={"Accept-Encoding": "gzip, deflate", "X-Custom-Secret": "strip-me"},
            )
            hdrs = {k.lower(): v for k, v in hdrs_list}
            self.assertEqual(seen_env[-1].get("HTTP_ACCEPT_ENCODING"), "gzip, deflate")
            self.assertNotIn("HTTP_X_CUSTOM_SECRET", seen_env[-1])
            self.assertEqual(st, "200 OK")
            self.assertEqual(hdrs.get("content-encoding"), "gzip")
            self.assertEqual(hdrs.get("vary"), "Origin, Accept-Encoding")
            self.assertEqual(hdrs.get("content-length"), str(len(body)))
            self.assertLess(len(body), len(large_json))
            self.assertEqual(gzip.decompress(body), large_json)

            # 2. Without Accept-Encoding: gzip -> uncompressed + Vary: Origin, Accept-Encoding
            st_raw, hdrs_raw_list, body_raw = self._call_wsgi(app, "GET", prefix + "api/large")
            hdrs_raw = {k.lower(): v for k, v in hdrs_raw_list}
            self.assertEqual(st_raw, "200 OK")
            self.assertNotIn("content-encoding", hdrs_raw)
            self.assertEqual(hdrs_raw.get("vary"), "Origin, Accept-Encoding")
            self.assertEqual(body_raw, large_json)

            # 3. Small JSON (< 1024 B) not compressed
            st_sm, hdrs_sm_list, body_sm = self._call_wsgi(
                app, "GET", prefix + "api/small", headers={"Accept-Encoding": "gzip"}
            )
            self.assertEqual(st_sm, "200 OK")
            self.assertNotIn("content-encoding", {k.lower(): v for k, v in hdrs_sm_list})
            self.assertEqual(body_sm, b'{"ok":true}')

            # 4. text/html and application/xhtml+xml never compressed
            for html_route in ("api/html", "api/xhtml"):
                st_h, hdrs_h_list, body_h = self._call_wsgi(
                    app, "GET", prefix + html_route, headers={"Accept-Encoding": "gzip"}
                )
                self.assertEqual(st_h, "200 OK")
                self.assertNotIn("content-encoding", {k.lower(): v for k, v in hdrs_h_list})
                self.assertTrue(body_h.startswith(b"<html"))

            # 5. Set-Cookie skips compression and preserves all Set-Cookie headers
            st_ck, hdrs_ck_list, body_ck = self._call_wsgi(
                app, "GET", prefix + "api/cookie", headers={"Accept-Encoding": "gzip"}
            )
            self.assertEqual(st_ck, "200 OK")
            self.assertNotIn("content-encoding", {k.lower(): v for k, v in hdrs_ck_list})
            self.assertEqual(body_ck, large_json)
            cookies = [v for k, v in hdrs_ck_list if k.lower() == "set-cookie"]
            self.assertEqual(cookies, ["a=1; HttpOnly", "b=2; SameSite=Strict"])

            # 6. Error status >= 400 skips compression
            with patch.object(sys, "stderr", io.StringIO()):
                st_err, hdrs_err_list, body_err = self._call_wsgi(
                    app, "GET", prefix + "api/error", headers={"Accept-Encoding": "gzip"}
                )
            self.assertEqual(st_err, "500 Internal Server Error")
            self.assertNotIn("content-encoding", {k.lower(): v for k, v in hdrs_err_list})
            self.assertEqual(body_err, large_json)

            # 7. Existing Content-Encoding is not double-compressed
            st_pre, hdrs_pre_list, body_pre = self._call_wsgi(
                app, "GET", prefix + "api/preencoded", headers={"Accept-Encoding": "gzip"}
            )
            self.assertEqual(st_pre, "200 OK")
            self.assertEqual({k.lower(): v for k, v in hdrs_pre_list}.get("content-encoding"), "gzip")
            self.assertEqual(gzip.decompress(body_pre), large_json)

            # 8. Streaming iterator is never buffered or compressed before iteration
            stream_headers: list[tuple[str, str]] = []
            stream_statuses: list[str] = []
            stream_iter = app(
                {
                    "REQUEST_METHOD": "GET",
                    "PATH_INFO": prefix + "api/stream",
                    "QUERY_STRING": "",
                    "HTTP_ACCEPT_ENCODING": "gzip",
                    "HTTP_X_XIAOMI_AUTHENTICATED_USER": "u10001",
                    "HTTP_X_XIAOMI_PROXY_TOKEN": "tok-sdk-http",
                },
                lambda s, h: (stream_statuses.append(s), stream_headers.extend(h)),
            )
            # start_response was already flushed and zero chunks were buffered eagerly
            self.assertEqual(stream_statuses, ["200 OK"])
            self.assertEqual(stream_chunks_consumed, [])
            self.assertNotIn("content-encoding", {k.lower(): v for k, v in stream_headers})
            stream_body = b"".join(stream_iter)
            self.assertEqual(stream_chunks_consumed, [0, 1, 2])
            self.assertEqual(len(stream_body.splitlines()), 3)

    def test_packed_mihub_runs_isolated_without_repo_root_and_serves_cached_gzip(self) -> None:
        import subprocess
        import zipfile
        from scripts.build_plugin_sdk import build as build_sdk

        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            sdk_pyz = root / "xmhub-plugin.pyz"
            build_sdk(sdk_pyz)
            project = root / "sample"
            project.mkdir()
            cli = [sys.executable, "-X", "utf8", str(sdk_pyz)]
            subprocess.run(
                [
                    *cli, "init", ".", "--template", "wsgi", "--id", "sample",
                    "--plugin-id", "59020", "--port", "19890", "--author", "Example",
                    "--source", "https://github.com/example/sample",
                ],
                cwd=project,
                check=True,
                capture_output=True,
            )
            large_js = ("console.log('sample-plugin-asset');\n" * 120).encode("utf-8")
            (project / "ui" / "app.js").write_bytes(large_js)
            subprocess.run(
                [*cli, "pack", ".", "--unsigned", "--out", "out"],
                cwd=project,
                check=True,
                capture_output=True,
            )
            mihub = project / "out" / "sample-0.1.0.mihub"
            extract_dir = root / "isolated"
            with zipfile.ZipFile(mihub) as envelope:
                with zipfile.ZipFile(io.BytesIO(envelope.read("package.zip"))) as bundle:
                    names = set(bundle.namelist())
                    self.assertIn("runtime/sdk_http.py", names)
                    self.assertIn("runtime/_vendor/_xmhub_http_delivery.py", names)
                    self.assertNotIn("runtime/_vendor/hub/__init__.py", names)
                    self.assertNotIn("runtime/_vendor/hub/http_delivery.py", names)
                    bundle.extractall(extract_dir)

            isolated_runtime = extract_dir / "runtime"
            sha_prefix = hashlib.sha256(large_js).hexdigest()[:16]
            probe = "\n".join([
                "import gzip, importlib, pathlib, sys",
                "rt = pathlib.Path(sys.argv[1]).resolve()",
                "sys.path.insert(0, str(rt))",
                "sdk = importlib.import_module('sdk_http')",
                "assert sdk._http_delivery is not None",
                "assert sdk._http_delivery.__name__ == '_xmhub_sdk_http_delivery', sdk._http_delivery.__name__",
                "assert pathlib.Path(sdk._http_delivery.__file__).resolve() == (rt / '_vendor' / '_xmhub_http_delivery.py').resolve()",
                "assert 'hub' not in sys.modules, list(sys.modules)",
                "assert not any(pathlib.Path(p).resolve() == (rt / '_vendor').resolve() for p in sys.path if p), sys.path",
                "app = sdk.plugin_application('sample', 'u10001', 'tok', rt / 'ui', None)",
                "st, hdrs = [], {}",
                "def sr(s, h):",
                "    st.append(s)",
                "    hdrs.clear()",
                "    hdrs.update({k.lower(): v for k, v in h})",
                "env = {'REQUEST_METHOD': 'GET', 'PATH_INFO': '/plugin/u10001/sample/app.js', "
                "'QUERY_STRING': 'v=' + sys.argv[2], 'HTTP_ACCEPT_ENCODING': 'gzip', "
                "'HTTP_X_XIAOMI_AUTHENTICATED_USER': 'u10001', 'HTTP_X_XIAOMI_PROXY_TOKEN': 'tok'}",
                "body = b''.join(app(env, sr))",
                "assert st[-1] == '200 OK', st",
                "assert hdrs['content-encoding'] == 'gzip', hdrs",
                "assert hdrs['cache-control'] == 'private, max-age=31536000, immutable', hdrs",
                "assert hdrs['vary'] == 'Accept-Encoding', hdrs",
                "assert hdrs['x-content-type-options'] == 'nosniff', hdrs",
                "assert len(body) < len(gzip.decompress(body))",
                "env304 = dict(env, HTTP_IF_NONE_MATCH=hdrs['etag'])",
                "body304 = b''.join(app(env304, sr))",
                "assert st[-1] == '304 Not Modified' and body304 == b''",
                "print('ISOLATED_OK')",
            ])
            env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
            res = subprocess.run(
                [sys.executable, "-I", "-c", probe, str(isolated_runtime), sha_prefix],
                cwd=isolated_runtime,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            self.assertIn("ISOLATED_OK", res.stdout)

    def test_plugin_sdk_isolated_runtime_does_not_shadow_backend_hub_module(self) -> None:
        import subprocess
        import zipfile
        from scripts.build_plugin_sdk import build

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sdk_pyz = root / "xmhub-plugin.pyz"
            build(sdk_pyz)
            project = root / "hub-plugin"
            project.mkdir()
            cli = [sys.executable, "-X", "utf8", str(sdk_pyz)]
            subprocess.run(
                [
                    *cli, "init", ".", "--template", "wsgi", "--id", "hub-plugin",
                    "--plugin-id", "59022", "--port", "19892", "--author", "Example",
                    "--source", "https://github.com/example/hub-plugin",
                ],
                cwd=project,
                check=True,
                capture_output=True,
            )
            (project / "backend" / "hub.py").write_text(
                "CUSTOM_MARKER = 'third-party-hub-module'\n",
                encoding="utf-8",
            )
            (project / "backend" / "app.py").write_text(
                "\n".join([
                    "import json",
                    "import hub",
                    "",
                    "def application(environ, start_response):",
                    "    payload = json.dumps({'marker': hub.CUSTOM_MARKER, 'file': hub.__file__}).encode('utf-8')",
                    "    start_response('200 OK', [('Content-Type', 'application/json'), ('Content-Length', str(len(payload)))])",
                    "    return [payload]",
                    "",
                ]),
                encoding="utf-8",
            )
            subprocess.run(
                [*cli, "pack", ".", "--unsigned", "--out", "out"],
                cwd=project,
                check=True,
                capture_output=True,
            )
            mihub = project / "out" / "hub-plugin-0.1.0.mihub"
            extract_dir = root / "unpacked"
            with zipfile.ZipFile(mihub) as envelope:
                with zipfile.ZipFile(io.BytesIO(envelope.read("package.zip"))) as bundle:
                    bundle.extractall(extract_dir)

            isolated_runtime = extract_dir / "runtime"
            probe = "\n".join([
                "import importlib, json, pathlib, sys",
                "rt = pathlib.Path(sys.argv[1]).resolve()",
                "sys.path.insert(0, str(rt))",
                "sdk = importlib.import_module('sdk_http')",
                "assert sdk._http_delivery is not None",
                "assert 'hub' not in sys.modules",
                "backend_app, defer_update, _, _ = sdk.load_backend(rt)",
                "app = sdk.plugin_application('hub-plugin', 'u10001', 'tok', rt / 'ui', backend_app, defer_update=defer_update)",
                "st = []",
                "def sr(s, h):",
                "    st.append(s)",
                "env = {'REQUEST_METHOD': 'GET', 'PATH_INFO': '/plugin/u10001/hub-plugin/api/check', "
                "'QUERY_STRING': '', 'HTTP_X_XIAOMI_AUTHENTICATED_USER': 'u10001', 'HTTP_X_XIAOMI_PROXY_TOKEN': 'tok'}",
                "body = b''.join(app(env, sr))",
                "assert st[-1] == '200 OK', st",
                "data = json.loads(body.decode('utf-8'))",
                "assert data['marker'] == 'third-party-hub-module', data",
                "assert pathlib.Path(data['file']).resolve() == (rt / 'backend' / 'hub.py').resolve(), data",
                "print('BACKEND_HUB_OK')",
            ])
            env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
            res = subprocess.run(
                [sys.executable, "-I", "-c", probe, str(isolated_runtime)],
                cwd=isolated_runtime,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            self.assertIn("BACKEND_HUB_OK", res.stdout)

    def test_plugin_sdk_first_party_vendor_hub_layout_loads_privately(self) -> None:
        import subprocess

        with tempfile.TemporaryDirectory() as tmp:
            runtime_dir = Path(tmp) / "runtime"
            vendor_hub = runtime_dir / "_vendor" / "hub"
            vendor_hub.mkdir(parents=True)
            (runtime_dir / "sdk_http.py").write_bytes((REPO_ROOT / "plugin_sdk" / "runtime.py").read_bytes())
            (vendor_hub / "__init__.py").write_text("", encoding="utf-8")
            (vendor_hub / "http_delivery.py").write_bytes((REPO_ROOT / "hub" / "http_delivery.py").read_bytes())

            probe = "\n".join([
                "import importlib, pathlib, sys",
                "rt = pathlib.Path(sys.argv[1]).resolve()",
                "sys.path.insert(0, str(rt))",
                "sdk = importlib.import_module('sdk_http')",
                "assert sdk._http_delivery is not None",
                "assert sdk._http_delivery.__name__ == '_xmhub_sdk_http_delivery', sdk._http_delivery.__name__",
                "assert pathlib.Path(sdk._http_delivery.__file__).resolve() == (rt / '_vendor' / 'hub' / 'http_delivery.py').resolve()",
                "assert 'hub' not in sys.modules, list(sys.modules)",
                "assert not any(pathlib.Path(p).resolve() == (rt / '_vendor').resolve() for p in sys.path if p), sys.path",
                "print('FIRST_PARTY_VENDOR_OK')",
            ])
            env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
            res = subprocess.run(
                [sys.executable, "-I", "-c", probe, str(runtime_dir)],
                cwd=runtime_dir,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            self.assertIn("FIRST_PARTY_VENDOR_OK", res.stdout)

    def test_plugin_sdk_oversized_static_asset_streams_without_buffering_or_gzip(self) -> None:
        import base64
        import random
        from wsgiref.util import FileWrapper
        from plugin_sdk import runtime as sdk_runtime

        with tempfile.TemporaryDirectory() as tmp:
            ui_dir = Path(tmp) / "ui"
            ui_dir.mkdir()
            # 1. 9 MiB synthetic JS exceeding the 8 MiB StaticAssetCache ceiling
            chunk_unit = b"export const pad = '0123456789abcdef0123456789abcdef';\n"
            oversized_size = 9 * 1024 * 1024
            oversized_js = (chunk_unit * ((oversized_size // len(chunk_unit)) + 1))[:oversized_size]
            self.assertGreater(len(oversized_js), http_delivery.DEFAULT_STATIC_CACHE_MAX_BYTES)
            (ui_dir / "big.js").write_bytes(oversized_js)

            # 2. 6 MiB synthetic JS with embedded Base64 data: below 8 MiB ceiling,
            #    but above the dual-representation threshold (8 MiB // 2 = 4 MiB) so
            #    raw + gzip would exceed the LRU budget and thrash on every request.
            mid_size = 6 * 1024 * 1024
            b64_blob = base64.b64encode(random.Random(42).randbytes(mid_size))
            mid_b64_js = (b"export const data = '" + b64_blob)[: mid_size - 3] + b"';\n"
            self.assertEqual(len(mid_b64_js), mid_size)
            self.assertGreater(mid_size, http_delivery.DEFAULT_STATIC_CACHE_MAX_BYTES // 2)
            self.assertLess(mid_size, http_delivery.DEFAULT_STATIC_CACHE_MAX_BYTES)
            (ui_dir / "base64-bundle.js").write_bytes(mid_b64_js)

            # 3. 5 MiB non-compressible PNG (single representation): fits under 8 MiB ceiling
            mid_png_size = 5 * 1024 * 1024
            mid_png = b"\x89PNG\r\n\x1a\n" + (b"\x00" * (mid_png_size - 8))
            (ui_dir / "banner.png").write_bytes(mid_png)

            small_js = ("export const small = 'cached-asset';\n" * 64).encode("utf-8")
            (ui_dir / "small.js").write_bytes(small_js)

            app = sdk_runtime.plugin_application("demo", "u10001", "tok-sdk-http", ui_dir, None)
            prefix = "/plugin/u10001/demo/"

            # Both 9 MiB JS and 6 MiB Base64 JS must stream directly:
            # sequential HEAD requests must not open/read the file, call static_cache.get, or gzip.
            for asset_name, expected_bytes in (
                ("big.js", oversized_js),
                ("base64-bundle.js", mid_b64_js),
            ):
                target_size = len(expected_bytes)
                with (
                    patch.object(Path, "read_bytes", side_effect=AssertionError(f"unexpected read_bytes on {asset_name} HEAD")),
                    patch.object(Path, "open", side_effect=AssertionError(f"unexpected file open on {asset_name} HEAD")),
                    patch.object(http_delivery, "compress_gzip", side_effect=AssertionError(f"unexpected gzip on {asset_name} HEAD")),
                    patch.object(
                        http_delivery.StaticAssetCache,
                        "get",
                        side_effect=AssertionError(f"unexpected static_cache.get on {asset_name} HEAD"),
                    ),
                ):
                    for accept_enc in ("identity", "identity", "gzip"):
                        st_h, hdrs_h_list, body_h = self._call_wsgi(
                            app,
                            "HEAD",
                            prefix + asset_name,
                            headers={"Accept-Encoding": accept_enc},
                        )
                        hdrs_h = {k.lower(): v for k, v in hdrs_h_list}
                        self.assertEqual(st_h, "200 OK")
                        self.assertEqual(body_h, b"")
                        self.assertEqual(hdrs_h.get("content-type"), "application/javascript; charset=utf-8")
                        self.assertEqual(hdrs_h.get("content-length"), str(target_size))
                        self.assertEqual(hdrs_h.get("cache-control"), http_delivery.REVALIDATE_CACHE_CONTROL)
                        self.assertEqual(hdrs_h.get("x-content-type-options"), "nosniff")
                        self.assertNotIn("content-encoding", hdrs_h)

                # GET must stream via FileWrapper in bounded chunks without full-file read_bytes or gzip
                with (
                    patch.object(Path, "read_bytes", side_effect=AssertionError(f"unexpected read_bytes on {asset_name} GET")),
                    patch.object(http_delivery, "compress_gzip", side_effect=AssertionError(f"unexpected gzip on {asset_name} GET")),
                    patch.object(
                        http_delivery.StaticAssetCache,
                        "get",
                        side_effect=AssertionError(f"unexpected static_cache.get on {asset_name} GET"),
                    ),
                ):
                    captured_status: list[str] = []
                    captured_headers: list[tuple[str, str]] = []

                    def start_response(status_line: str, resp_headers: list[tuple[str, str]], _exc=None):
                        captured_status.append(status_line)
                        captured_headers[:] = list(resp_headers)

                    environ = {
                        "REQUEST_METHOD": "GET",
                        "PATH_INFO": prefix + asset_name,
                        "QUERY_STRING": f"v={hashlib.sha256(expected_bytes).hexdigest()[:16]}",
                        "HTTP_ACCEPT_ENCODING": "gzip",
                        "HTTP_X_XIAOMI_AUTHENTICATED_USER": "u10001",
                        "HTTP_X_XIAOMI_PROXY_TOKEN": "tok-sdk-http",
                    }
                    body_iter = app(environ, start_response)
                    self.assertIsInstance(body_iter, FileWrapper)
                    chunks: list[bytes] = []
                    try:
                        for chunk in body_iter:
                            chunks.append(chunk)
                    finally:
                        body_iter.close()

                    hdrs_g = {k.lower(): v for k, v in captured_headers}
                    self.assertEqual(captured_status, ["200 OK"])
                    self.assertEqual(hdrs_g.get("content-type"), "application/javascript; charset=utf-8")
                    self.assertEqual(hdrs_g.get("content-length"), str(target_size))
                    self.assertEqual(hdrs_g.get("cache-control"), http_delivery.REVALIDATE_CACHE_CONTROL)
                    self.assertEqual(hdrs_g.get("x-content-type-options"), "nosniff")
                    self.assertNotIn("content-encoding", hdrs_g)
                    self.assertGreater(len(chunks), 1)
                    self.assertLessEqual(max(len(c) for c in chunks), 8192)
                    self.assertEqual(b"".join(chunks), expected_bytes)

            # 5 MiB non-compressible PNG uses single-representation ceiling (8 MiB): cached on first read,
            # no repeat disk read on subsequent HEAD, and never compressed.
            with patch.object(http_delivery, "compress_gzip", side_effect=AssertionError("unexpected gzip on PNG")):
                st_png1, hdrs_png1_list, body_png1 = self._call_wsgi(
                    app, "HEAD", prefix + "banner.png", headers={"Accept-Encoding": "gzip"}
                )
                hdrs_png1 = {k.lower(): v for k, v in hdrs_png1_list}
                self.assertEqual(st_png1, "200 OK")
                self.assertEqual(body_png1, b"")
                self.assertEqual(hdrs_png1.get("content-type"), "image/png")
                self.assertEqual(hdrs_png1.get("content-length"), str(mid_png_size))
                self.assertTrue(hdrs_png1.get("etag", "").startswith('"'))
                self.assertNotIn("content-encoding", hdrs_png1)

                with patch.object(Path, "read_bytes", side_effect=AssertionError("unexpected repeat read on cached PNG")):
                    st_png2, hdrs_png2_list, body_png2 = self._call_wsgi(
                        app, "HEAD", prefix + "banner.png", headers={"Accept-Encoding": "identity"}
                    )
                    self.assertEqual(st_png2, "200 OK")
                    self.assertEqual(body_png2, b"")
                    self.assertEqual({k.lower(): v for k, v in hdrs_png2_list}.get("etag"), hdrs_png1.get("etag"))

            # Small compressible assets in the same app still use static_cache with gzip + ETag
            st_sm, hdrs_sm_list, body_sm = self._call_wsgi(
                app, "GET", prefix + "small.js", headers={"Accept-Encoding": "gzip"}
            )
            hdrs_sm = {k.lower(): v for k, v in hdrs_sm_list}
            self.assertEqual(st_sm, "200 OK")
            self.assertEqual(hdrs_sm.get("content-encoding"), "gzip")
            self.assertTrue(hdrs_sm.get("etag", "").startswith('"'))
            self.assertEqual(gzip.decompress(body_sm), small_js)


if __name__ == "__main__":
    unittest.main()

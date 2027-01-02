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


if __name__ == "__main__":
    unittest.main()

"""Unit tests for silent persistent MiSans Range provisioning and shared same-origin font serving."""

from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import struct
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from adapters.devicemanager.runtime import server as dm_server_mod
from hub import font_assets, http_delivery
from hub.installer import HubInstaller
from hub.security import ZeroTrustPluginHTTPServer, ZeroTrustPluginRequestHandler
from hub.server import HubWebServer
from plugin_sdk import runtime as sdk_runtime


def _make_synthetic_woff2(tag_byte: bytes, body_len: int = 2048) -> bytes:
    """Create a valid 48-byte WOFF2 header + deterministic payload."""
    assert body_len >= 48
    total_sfnt = body_len * 2
    header = struct.pack(
        ">4s4sIHHIIHHIIIII",
        b"wOF2",
        b"\x00\x01\x00\x00",
        body_len,
        2,  # numTables
        0,  # reserved
        total_sfnt,
        body_len - 48,  # totalCompressedSize
        1,  # majorVersion
        0,  # minorVersion
        0,  # metaOffset
        0,  # metaLength
        0,  # metaOrigLength
        0,  # privOffset
        0,  # privLength
    )
    assert len(header) == 48
    return header + (tag_byte * (body_len - 48))


def _build_synthetic_zip(
    font_payloads: dict[str, bytes],
    *,
    compression: int = zipfile.ZIP_DEFLATED,
    padding_member_bytes: int = 300_000,
) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=compression) as zf:
        # Use incompressible deterministic padding so the archive exceeds min_zip_bytes.
        padding = bytes((i * 73 + 17) & 0xFF for i in range(padding_member_bytes))
        zf.writestr(zipfile.ZipInfo("MiSans/otf/padding.bin"), padding, compress_type=zipfile.ZIP_STORED)
        for member_name, data in font_payloads.items():
            zf.writestr(member_name, data)
    return buf.getvalue()


class _RangeHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, zip_bytes: bytes, *, honor_range: bool = True) -> None:
        self.zip_bytes = zip_bytes
        self.honor_range = honor_range
        self.requests: list[tuple[str, str, str | None]] = []
        self.bytes_served = 0
        super().__init__(("127.0.0.1", 0), _RangeHandler)


class _RangeHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args) -> None:
        return

    def _serve(self, head: bool) -> None:
        srv: _RangeHTTPServer = self.server  # type: ignore[assignment]
        rng = self.headers.get("Range")
        srv.requests.append((self.command, self.path, rng))
        if self.path != "/MiSans.zip":
            self.send_response(404)
            self.end_headers()
            return
        data = srv.zip_bytes
        if head:
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            return
        if srv.honor_range and rng and rng.startswith("bytes="):
            spec = rng.removeprefix("bytes=").strip()
            start_s, end_s = spec.split("-", 1)
            start = int(start_s)
            end = min(int(end_s), len(data) - 1) if end_s else len(data) - 1
            chunk = data[start : end + 1]
            self.send_response(206)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
            self.send_header("Content-Length", str(len(chunk)))
            self.end_headers()
            self.wfile.write(chunk)
            srv.bytes_served += len(chunk)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        srv.bytes_served += len(data)

    def do_HEAD(self) -> None:
        self._serve(head=True)

    def do_GET(self) -> None:
        self._serve(head=False)


class _DummyZTServer(ZeroTrustPluginHTTPServer):
    def __init__(self, state_dir: Path, ui_dir: Path, fonts_dir: Path | None) -> None:
        super().__init__(
            ("127.0.0.1", 0),
            ZeroTrustPluginRequestHandler,
            plugin_id="samplezt",
            ui_key="samplezt",
            cookie_name="xm_samplezt",
            session_header_name="X-Samplezt-Session",
            state_dir=state_dir,
            ui_dir=ui_dir,
            fonts_dir=fonts_dir,
            dev=True,
            trusted_proxy=False,
        )


class _DummyDMBackend:
    def __init__(self, state_dir: Path) -> None:
        self.state_dir = state_dir
        self.ups_pairing = mock.Mock(status=mock.Mock(return_value={"paired": False}))

    def update_readiness(self) -> tuple[bool, str]:
        return False, ""


class FontAssetManagerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.font_payloads = {
            member: _make_synthetic_woff2(bytes([65 + idx]), 2048 + idx * 64)
            for idx, (_fname, _w, member) in enumerate(http_delivery.MISANS_FONT_SPECS)
        }
        self.zip_bytes = _build_synthetic_zip(self.font_payloads)

    def _start_server(self, zip_bytes: bytes | None = None, *, honor_range: bool = True) -> tuple[_RangeHTTPServer, threading.Thread, str]:
        srv = _RangeHTTPServer(zip_bytes if zip_bytes is not None else self.zip_bytes, honor_range=honor_range)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        host, port = srv.server_address
        return srv, t, f"http://{host}:{port}"

    def _stop_server(self, srv: _RangeHTTPServer, t: threading.Thread) -> None:
        srv.shutdown()
        t.join(timeout=2.0)
        srv.server_close()

    def test_sync_once_uses_only_range_requests_and_is_idempotent(self) -> None:
        srv, t, base = self._start_server()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                fonts_dir = Path(tmp) / "fonts"
                mgr = font_assets.FontAssetManager(
                    fonts_dir,
                    zip_url=f"{base}/MiSans.zip",
                    opener=urllib.request.build_opener(urllib.request.ProxyHandler({})),
                    min_zip_bytes=1024,
                    min_woff2_bytes=512,
                    min_free_disk_bytes=1024,
                )
                self.assertFalse(mgr.is_ready())
                self.assertTrue(mgr.sync_once())
                self.assertTrue(mgr.is_ready())

                # Ensure every ZIP GET used Range and total bytes served stayed far below the archive size.
                zip_gets = [rng for method, path, rng in srv.requests if method == "GET" and path == "/MiSans.zip"]
                self.assertTrue(zip_gets)
                self.assertTrue(all(rng and rng.startswith("bytes=") for rng in zip_gets))
                self.assertLess(srv.bytes_served, len(self.zip_bytes))

                for fname, _weight, member in http_delivery.MISANS_FONT_SPECS:
                    target = fonts_dir / fname
                    self.assertEqual(target.read_bytes(), self.font_payloads[member])
                    if os.name == "posix":
                        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o644)
                self.assertEqual(list(fonts_dir.glob("*.pdf")), [])
                manifest = json.loads((fonts_dir / http_delivery.MISANS_MANIFEST_FILENAME).read_text(encoding="utf-8"))
                self.assertEqual(manifest["family"], http_delivery.MISANS_WEB_FAMILY)
                self.assertNotIn("licenseFile", manifest)
                self.assertEqual(len(manifest["files"]), 4)
                if os.name == "posix":
                    self.assertEqual(stat.S_IMODE(fonts_dir.stat().st_mode), 0o755)

                # Second call must skip network completely.
                req_count = len(srv.requests)
                self.assertTrue(mgr.sync_once())
                self.assertEqual(len(srv.requests), req_count)
        finally:
            self._stop_server(srv, t)

    def test_sync_once_resumes_partial_downloads(self) -> None:
        srv, t, base = self._start_server()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                fonts_dir = Path(tmp) / "fonts"
                fonts_dir.mkdir()
                # Pre-populate the first two weights cleanly.
                for fname, _w, member in http_delivery.MISANS_FONT_SPECS[:2]:
                    (fonts_dir / fname).write_bytes(self.font_payloads[member])
                mgr = font_assets.FontAssetManager(
                    fonts_dir,
                    zip_url=f"{base}/MiSans.zip",
                    opener=urllib.request.build_opener(urllib.request.ProxyHandler({})),
                    min_zip_bytes=1024,
                    min_woff2_bytes=512,
                    min_free_disk_bytes=1024,
                )
                self.assertFalse(mgr.is_ready())
                self.assertTrue(mgr.sync_once())
                self.assertTrue(mgr.is_ready())
                # HEAD + tail + only 2 missing members = 4 ZIP requests total.
                zip_gets = [rng for method, path, rng in srv.requests if method == "GET" and path == "/MiSans.zip"]
                self.assertEqual(len(zip_gets), 3)
        finally:
            self._stop_server(srv, t)

    def test_sync_once_rejects_non_range_server_and_corrupt_woff2(self) -> None:
        srv_no_range, t1, base1 = self._start_server(honor_range=False)
        bad_payloads = dict(self.font_payloads)
        first_member = http_delivery.MISANS_FONT_SPECS[0][2]
        bad_payloads[first_member] = b"BAD!" + b"X" * 2044
        srv_bad, t2, base2 = self._start_server(zip_bytes=_build_synthetic_zip(bad_payloads))
        try:
            with tempfile.TemporaryDirectory() as tmp:
                no_proxy = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                mgr1 = font_assets.FontAssetManager(
                    Path(tmp) / "f1",
                    zip_url=f"{base1}/MiSans.zip",
                    opener=no_proxy,
                    min_zip_bytes=1024,
                    min_woff2_bytes=512,
                    min_free_disk_bytes=1024,
                )
                self.assertFalse(mgr1.sync_once())
                self.assertFalse(mgr1.is_ready())

                mgr2 = font_assets.FontAssetManager(
                    Path(tmp) / "f2",
                    zip_url=f"{base2}/MiSans.zip",
                    opener=no_proxy,
                    min_zip_bytes=1024,
                    min_woff2_bytes=512,
                    min_free_disk_bytes=1024,
                )
                self.assertFalse(mgr2.sync_once())
                self.assertFalse(mgr2.is_ready())
                self.assertFalse((Path(tmp) / "f2" / "MiSans-Regular.woff2").exists())
        finally:
            self._stop_server(srv_no_range, t1)
            self._stop_server(srv_bad, t2)


class SharedFontServingTest(unittest.TestCase):
    def setUp(self) -> None:
        self.no_proxy = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _populate_fonts(self, fonts_dir: Path) -> dict[str, tuple[bytes, str]]:
        fonts_dir.mkdir(parents=True, exist_ok=True)
        files_meta: dict[str, dict[str, object]] = {}
        out: dict[str, tuple[bytes, str]] = {}
        for idx, (fname, weight, _member) in enumerate(http_delivery.MISANS_FONT_SPECS):
            data = _make_synthetic_woff2(bytes([70 + idx]), 2048 + idx * 128)
            sha = hashlib.sha256(data).hexdigest()
            (fonts_dir / fname).write_bytes(data)
            files_meta[fname] = {"weight": weight, "size": len(data), "sha256": sha}
            out[fname] = (data, sha)
        (fonts_dir / http_delivery.MISANS_MANIFEST_FILENAME).write_text(
            json.dumps({"schemaVersion": 1, "family": http_delivery.MISANS_WEB_FAMILY, "files": files_meta}),
            encoding="utf-8",
        )
        return out

    def _http(self, url: str, *, method: str = "GET", headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
        req = urllib.request.Request(url, headers=headers or {}, method=method)
        try:
            with self.no_proxy.open(req, timeout=5) as resp:
                return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read()

    def _assert_font_contract(self, base: str, fonts_dir: Path, cache: http_delivery.StaticAssetCache | None = None) -> None:
        # Before provisioning: empty comment CSS with no-store, font file returns 404.
        st, hdrs, body = self._http(f"{base}/fonts.css")
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("cache-control"), "no-store")
        self.assertNotIn("@font-face", body.decode("utf-8"))
        st404, _, _ = self._http(f"{base}/fonts/MiSans-Regular.woff2")
        self.assertEqual(st404, 404)

        # Populate all four weights.
        created = self._populate_fonts(fonts_dir)
        reg_bytes, reg_sha = created["MiSans-Regular.woff2"]

        st, hdrs, body = self._http(f"{base}/fonts.css")
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("cache-control"), "private, no-cache")
        css_text = body.decode("utf-8")
        self.assertEqual(css_text.count("@font-face"), 4)
        self.assertIn(f'url("./fonts/MiSans-Regular.woff2?v={reg_sha[:16]}")', css_text)
        css_etag = hdrs["etag"]
        st304, _, body304 = self._http(f"{base}/fonts.css", headers={"If-None-Match": css_etag})
        self.assertEqual(st304, 304)
        self.assertEqual(body304, b"")

        # Streaming font delivery + immutable cache + ETag 304 + zero StaticAssetCache pollution.
        cache_before = cache.current_bytes if cache is not None else 0
        font_url = f"{base}/fonts/MiSans-Regular.woff2?v={reg_sha[:16]}"
        st, hdrs, body = self._http(font_url)
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("content-type"), "font/woff2")
        self.assertEqual(hdrs.get("cache-control"), "private, max-age=31536000, immutable")
        self.assertEqual(body, reg_bytes)
        if cache is not None:
            self.assertEqual(cache.current_bytes, cache_before)
        st304, _, _ = self._http(font_url, headers={"If-None-Match": hdrs["etag"]})
        self.assertEqual(st304, 304)

        st_head, h_head, b_head = self._http(font_url, method="HEAD")
        self.assertEqual(st_head, 200)
        self.assertEqual(h_head.get("content-length"), str(len(reg_bytes)))
        self.assertEqual(b_head, b"")

        # Disallowed filename / path traversal rejected with 404.
        for bad in ("/fonts/other.woff2", "/fonts/../manifest.json", "/fonts/MiSans-Regular.woff2/extra"):
            st_bad, _, _ = self._http(f"{base}{bad}")
            self.assertEqual(st_bad, 404, bad)

    def test_hub_server_serves_shared_fonts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nas"
            catalog = root / "data/plugin/plugin-hub/catalog"
            catalog.mkdir(parents=True)
            pub = root / "pub.pem"
            pub.write_text("dummy", encoding="utf-8")
            installer = HubInstaller(catalog_dir=catalog, public_key=pub, user_id="u10001", root=root, execute_system=False)
            with mock.patch.dict(os.environ, {"XMHUB_DISABLE_FONT_DOWNLOAD": "1"}):
                srv = HubWebServer(("127.0.0.1", 0), installer=installer, trusted_proxy=False, state_dir=root / "hub-state")
                t = threading.Thread(target=srv.serve_forever, daemon=True)
                t.start()
                try:
                    host, port = srv.server_address
                    assert srv.fonts_dir is not None
                    self._assert_font_contract(f"http://{host}:{port}", srv.fonts_dir, srv.static_asset_cache)
                finally:
                    srv.shutdown()
                    t.join(timeout=2.0)
                    srv.server_close()

    def test_zerotrust_plugin_server_serves_shared_fonts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ui_dir = root / "ui"
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text("<html></html>", encoding="utf-8")
            fonts_dir = root / "fonts"
            srv = _DummyZTServer(root / "state", ui_dir, fonts_dir)
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                host, port = srv.server_address
                self._assert_font_contract(f"http://{host}:{port}/plugin/u10001/samplezt", fonts_dir, srv.static_asset_cache)
            finally:
                srv.shutdown()
                t.join(timeout=2.0)
                srv.server_close()

    def test_devicemanager_server_serves_shared_fonts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ui_dir = root / "ui"
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text("<html></html>", encoding="utf-8")
            fonts_dir = root / "fonts"
            backend = _DummyDMBackend(root / "state")
            srv = dm_server_mod.DeviceManagerHTTPServer(
                ("127.0.0.1", 0),
                backend=backend,  # type: ignore[arg-type]
                ui_dir=ui_dir,
                dev=True,
                fonts_dir=fonts_dir,
                trusted_proxy=False,
            )
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                host, port = srv.server_address
                self._assert_font_contract(f"http://{host}:{port}/plugin/u10001/devicemanager", fonts_dir, srv.static_asset_cache)
            finally:
                srv.shutdown()
                t.join(timeout=2.0)
                srv.server_close()

    def test_sdk_wsgi_plugin_serves_shared_fonts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ui_dir = root / "ui"
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text("<html></html>", encoding="utf-8")
            fonts_dir = root / "fonts"
            app = sdk_runtime.plugin_application("sample", "u10001", "tok", ui_dir, None, fonts_dir=fonts_dir)

            def call_wsgi(route: str, *, method: str = "GET", query: str = "", inm: str | None = None) -> tuple[str, dict[str, str], bytes]:
                captured: dict[str, object] = {}

                def start_response(status: str, headers: list[tuple[str, str]]) -> None:
                    captured["status"] = status
                    captured["headers"] = {k.lower(): v for k, v in headers}

                env = {
                    "REQUEST_METHOD": method,
                    "PATH_INFO": f"/plugin/u10001/sample/{route}",
                    "QUERY_STRING": query,
                    "HTTP_X_XIAOMI_AUTHENTICATED_USER": "u10001",
                    "HTTP_X_XIAOMI_PROXY_TOKEN": "tok",
                }
                if inm:
                    env["HTTP_IF_NONE_MATCH"] = inm
                stream = app(env, start_response)
                try:
                    body = b"".join(stream)
                finally:
                    close = getattr(stream, "close", None)
                    if close is not None:
                        close()
                return str(captured["status"]), captured["headers"], body  # type: ignore[return-value]

            status, hdrs, body = call_wsgi("fonts.css")
            self.assertEqual(status, "200 OK")
            self.assertEqual(hdrs["cache-control"], "no-store")
            self.assertNotIn("@font-face", body.decode("utf-8"))

            created = self._populate_fonts(fonts_dir)
            reg_bytes, reg_sha = created["MiSans-Regular.woff2"]

            status, hdrs, body = call_wsgi("fonts.css")
            self.assertEqual(status, "200 OK")
            self.assertIn("@font-face", body.decode("utf-8"))
            status304, _, _ = call_wsgi("fonts.css", inm=hdrs["etag"])
            self.assertEqual(status304, "304 Not Modified")

            status, hdrs, body = call_wsgi("fonts/MiSans-Regular.woff2", query=f"v={reg_sha[:16]}")
            self.assertEqual(status, "200 OK")
            self.assertEqual(hdrs["content-type"], "font/woff2")
            self.assertEqual(hdrs["cache-control"], "private, max-age=31536000, immutable")
            self.assertEqual(body, reg_bytes)

            status_h, hdrs_h, body_h = call_wsgi("fonts/MiSans-Regular.woff2", method="HEAD", query=f"v={reg_sha[:16]}")
            self.assertEqual(status_h, "200 OK")
            self.assertEqual(hdrs_h["content-length"], str(len(reg_bytes)))
            self.assertEqual(body_h, b"")

            status_bad, _, _ = call_wsgi("fonts/not-allowed.woff2")
            self.assertEqual(status_bad, "404 Not Found")


if __name__ == "__main__":
    unittest.main()

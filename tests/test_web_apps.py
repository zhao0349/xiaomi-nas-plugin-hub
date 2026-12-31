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


def _create_self_signed_cert(cert_dir: Path) -> tuple[Path, Path]:
    openssl_bin = find_openssl()
    if not openssl_bin:
        raise unittest.SkipTest("openssl binary unavailable")
    cert_path = cert_dir / "cert.pem"
    key_path = cert_dir / "key.pem"
    subprocess.run(
        [
            openssl_bin,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key_path),
            "-out",
            str(cert_path),
            "-days",
            "2",
            "-subj",
            "/CN=127.0.0.1",
            "-addext",
            "subjectAltName=IP:127.0.0.1,DNS:localhost",
        ],
        check=True,
        capture_output=True,
    )
    return cert_path, key_path


def _raw_http_exchange(
    *,
    unix_path: Path | None = None,
    tcp_port: int | None = None,
    raw_request: bytes,
    timeout: float = 5.0,
) -> tuple[bytes, bytes]:
    if unix_path is not None:
        sock = socket.socket(getattr(socket, "AF_UNIX"), socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect(str(unix_path))
    else:
        assert tcp_port is not None
        sock = socket.create_connection(("127.0.0.1", tcp_port), timeout=timeout)
    try:
        sock.sendall(raw_request)
        buf = bytearray()
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            buf.extend(chunk)
        sep = buf.find(b"\r\n\r\n")
        if sep < 0:
            return bytes(buf), b""
        return bytes(buf[:sep]), bytes(buf[sep + 4 :])
    finally:
        sock.close()


def _parse_raw_http_head(raw_head: bytes) -> tuple[int, list[tuple[str, str]]]:
    lines = raw_head.decode("latin-1").split("\r\n")
    status = int(lines[0].split(" ", 2)[1])
    headers: list[tuple[str, str]] = []
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers.append((k.strip(), v.strip()))
    return status, headers


class _MockTargetHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    last_headers: dict[str, str] = {}
    last_method: str = ""
    last_path: str = ""
    last_body: bytes = b""

    def log_message(self, format: str, *args) -> None:
        return

    def _record_and_read(self) -> None:
        type(self).last_headers = {k.lower(): v for k, v in self.headers.items()}
        type(self).last_method = self.command
        type(self).last_path = self.path
        cl = int(self.headers.get("Content-Length") or 0)
        type(self).last_body = self.rfile.read(cl) if cl > 0 else b""

    def _send(
        self,
        status: int,
        body: bytes,
        *,
        ctype: str = "text/plain; charset=utf-8",
        extra: list[tuple[str, str]] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in extra or []:
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_HEAD(self) -> None:
        self._record_and_read()
        self._send(200, b"hello", ctype="text/plain")

    def do_GET(self) -> None:
        self._record_and_read()
        if self.path == "/ws" and (self.headers.get("Upgrade") or "").lower() == "websocket":
            # RFC 6455 requires one key, one version in a client handshake.
            if len(self.headers.get_all("Sec-WebSocket-Key", [])) != 1 or len(self.headers.get_all("Sec-WebSocket-Version", [])) != 1:
                self._send(400, b"duplicate WebSocket headers")
                return
            if len(self.headers.get_all("X-Forwarded-Host", [])) != 1 or len(self.headers.get_all("X-Forwarded-Proto", [])) != 1:
                self._send(400, b"duplicate forwarding headers")
                return
            key = self.headers.get("Sec-WebSocket-Key", "")
            accept = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()).decode("ascii")
            self.send_response(101, "Switching Protocols")
            self.send_header("Upgrade", "websocket")
            self.send_header("Connection", "Upgrade")
            self.send_header("Sec-WebSocket-Accept", accept)
            self.end_headers()
            self.wfile.flush()
            while True:
                data = self.connection.recv(4096)
                if not data:
                    break
                self.connection.sendall(data)
            return

        if self.path == "/echo-headers":
            payload = json.dumps(
                {
                    "headers": dict(self.last_headers),
                    "method": self.command,
                    "path": self.path,
                }
            ).encode("utf-8")
            self._send(
                200,
                payload,
                ctype="application/json",
                extra=[
                    ("Service-Worker-Allowed", "/"),
                    ("X-Frame-Options", "DENY"),
                    ("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'"),
                    ("Set-Cookie", "app_sid=secret42; Domain=127.0.0.1; Path=/; HttpOnly"),
                    ("Set-Cookie", "app_sub=sub1; Path=/sub"),
                ],
            )
            return

        if self.path == "/redirect-rel":
            self._send(302, b"", extra=[("Location", "/web/dashboard")])
            return

        if self.path == "/redirect-loopback":
            port = self.server.server_port
            self._send(302, b"", extra=[("Location", f"http://127.0.0.1:{port}/login?next=%2F")])
            return

        if self.path == "/redirect-external":
            self._send(302, b"", extra=[("Location", "https://evil.example/phish")])
            return

        if self.path == "/range":
            full = b"0123456789abcdefghij"
            rng = self.headers.get("Range")
            if rng == "bytes=0-9":
                part = full[:10]
                self._send(
                    206,
                    part,
                    ctype="application/octet-stream",
                    extra=[("Content-Range", "bytes 0-9/20"), ("Accept-Ranges", "bytes")],
                )
            else:
                self._send(200, full, ctype="application/octet-stream", extra=[("Accept-Ranges", "bytes")])
            return

        if self.path == "/html-base":
            html_bytes = (
                '<!doctype html><html><head><title>Bridge UI</title><base href="/">'
                '<link rel="icon" href="/favicon.png"></head><body>OK</body></html>'
            ).encode("utf-8")
            self._send(200, html_bytes, ctype="text/html; charset=utf-8")
            return

        if self.path == "/html-base-gzip":
            html_bytes = (
                '<!doctype html><html><head><title>Gzip UI</title></head><body>GZIP_OK</body></html>'
            ).encode("utf-8")
            gz = gzip.compress(html_bytes)
            self._send(200, gz, ctype="text/html; charset=utf-8", extra=[("Content-Encoding", "gzip")])
            return

        if self.path == "/html-root-assets":
            html_bytes = (
                '<!doctype html><html><head><title>SPA Root</title>'
                '<script src="/assets/index-123.js"></script></head><body>SPA</body></html>'
            ).encode("utf-8")
            self._send(200, html_bytes, ctype="text/html; charset=utf-8")
            return

        if self.path == "/html-big":
            big = b"<html><head><base href=\"/\"></head><body>" + (b"A" * (MAX_REWRITE_HTML_BYTES + 1024)) + b"</body></html>"
            self._send(200, big, ctype="text/html; charset=utf-8")
            return

        if self.path == "/favicon.png":
            png = generate_default_icon_png("ProbeApp", key="xmhubweb12001")
            self._send(200, png, ctype="image/png")
            return

        if self.path == "/bad-svg.svg":
            self._send(200, b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>', ctype="image/svg+xml")
            return

        if self.path == "/html-bad-svg":
            html_bytes = b'<html><head><link rel="icon" href="/bad-svg.svg"></head><body></body></html>'
            self._send(200, html_bytes, ctype="text/html")
            return

        self._send(200, b"default-ok")

    def do_POST(self) -> None:
        self._record_and_read()
        self._send(200, json.dumps({"method": "POST", "body": self.last_body.decode("utf-8", "replace")}).encode("utf-8"), ctype="application/json")

    def do_PUT(self) -> None:
        self._record_and_read()
        self._send(200, b"PUT_OK")

    def do_PATCH(self) -> None:
        self._record_and_read()
        self._send(200, b"PATCH_OK")

    def do_DELETE(self) -> None:
        self._record_and_read()
        self._send(200, b"DELETE_OK")

    def do_OPTIONS(self) -> None:
        self._record_and_read()
        self._send(204, b"", extra=[("Allow", "GET, POST, PUT, PATCH, DELETE, OPTIONS")])


def _build_external_unix_http_mihub(
    work_dir: Path,
    *,
    plugin_id: str,
    numeric_id: int,
    port: int,
    signing_key: Path,
    pub_key: Path,
) -> tuple[Path, Path]:
    src = work_dir / f"ext-{plugin_id}"
    (src / "runtime").mkdir(parents=True, exist_ok=True)
    (src / "ui").mkdir(parents=True, exist_ok=True)
    (src / "config").mkdir(parents=True, exist_ok=True)
    (src / "runtime" / "server.py").write_text("# ext\n", encoding="utf-8")
    (src / "ui" / "index.html").write_text("<h1>ext</h1>\n", encoding="utf-8")
    (src / "icon").write_bytes((REPO_ROOT / "adapters/devicemanager/assets/devicemanager.png").read_bytes())
    (src / "config" / f"xmhub-{plugin_id}.service").write_text("[Service]\n", encoding="utf-8")
    (src / "config" / f"xmhub-{plugin_id}.conf").write_text("# conf\n", encoding="utf-8")
    manifest = {
        "schemaVersion": 1,
        "id": plugin_id,
        "name": "Ext App",
        "version": "1.0.0",
        "pluginId": numeric_id,
        "port": port,
        "paths": {"releaseRoot": f"/data/plugin/{plugin_id}", "uiKey": plugin_id, "iconName": f"{plugin_id}.icon"},
        "service": f"xmhub-{plugin_id}.service",
        "nginx": f"xmhub-{plugin_id}.conf",
        "healthPath": "/healthz",
        "entry": {"type": "unix-http"},
        "extension": {
            "author": "ThirdParty",
            "source": "https://example.com/ext",
            "license": "MIT",
            "minHubVersion": "1.3.4",
            "architecture": "any",
        },
        "registry": {"frontend": {"title": "Ext App", "type": "url", "sortid": numeric_id}},
    }
    validate_manifest(manifest)
    (src / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    bzip = work_dir / f"{plugin_id}.bundle.zip"
    bsig = work_dir / f"{plugin_id}.bundle.zip.sig"
    pack_deterministic_zip(src, bzip)
    sign_detached(bzip, signing_key, bsig)
    return bzip, bsig


class WebAppStoreAndProjectionTest(unittest.TestCase):
    def test_edit_preserves_document_with_a_damaged_card(self) -> None:
        from hub import web_apps as web_mod
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = WebAppStore(hub_root=root / "hub", nas_root=root, user_id="u10001")
            card = store.create_app({"name": "A", "target": {"scheme": "http", "port": 19999, "entryPath": "/"},
                                     "openMode": "proxy_direct", "pinned": False})
            path = store.hub_root / web_mod.WEB_APPS_FILENAME
            doc = json.loads(path.read_bytes())
            doc["apps"].append({"name": "unreadable card"})
            original = json.dumps(doc).encode()
            path.write_bytes(original)
            self.assertEqual(len(load_web_apps_document(store.hub_root)["apps"]), 1)
            with self.assertRaises(web_mod.WebAppError) as err:
                store.delete_app(card["key"])
            self.assertEqual(err.exception.code, "WEB_APPS_CORRUPTED")
            self.assertEqual(path.read_bytes(), original)

    def test_web_app_icon_commit_failure_restores_old_icon(self) -> None:
        from hub import web_apps as web_mod
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            store=WebAppStore(hub_root=root/"hub",nas_root=root,user_id="u10001")
            card=store.create_app({"name":"Original","target":{"scheme":"http","port":19509,"entryPath":"/"},"openMode":"proxy_direct","pinned":True})
            doc=web_mod.load_web_apps_document(store.hub_root)
            icon=store.icons_dir/f"{card['key']}.png"
            old=icon.read_bytes()
            with patch("hub.web_apps.atomic_write_json", side_effect=OSError("synthetic disk error")):
                with self.assertRaises(OSError):
                    store._persist_document_with_projection_sync(doc,doc,sync_card=card,icon_bytes=b"new fixture bytes")
            self.assertEqual(icon.read_bytes(),old)
            self.assertEqual(web_mod.load_web_apps_document(store.hub_root),doc)

    def test_crud_id_allocation_reserved_ports_png_and_restore_cycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            priv_key = work / "cat-key.pem"
            cat_dir, pub_key, _fp = build_sample_catalog(
                work / "cat", plugin_id="samplepkg", numeric_id=20001, port=19500, signing_key=priv_key
            )
            nas_root = work / "nas"
            inst = HubInstaller(cat_dir, pub_key, user_id="u10001", root=nas_root, execute_system=False)
            inst.install("samplepkg")

            # Official registry occupies 12002 to verify ID allocator skips existing registry IDs too.
            reg_path = nas_root / "data/plugin/u10001.list"
            reg_path.parent.mkdir(parents=True, exist_ok=True)
            reg_path.write_text(
                json.dumps({"officialthing": {"status": "running", "info": {"plugin": "officialthing", "id": 12002, "port": "9001"}}}),
                encoding="utf-8",
            )

            store = WebAppStore(
                hub_root=inst.hub_root,
                nas_root=nas_root,
                user_id="u10001",
                cookie_secret=b"test-secret-key-32-bytes-minimum!!",
                state_dir=inst.state_dir,
                registry_path=reg_path,
                extra_reserved_ports={18443},
                sync_projections_cb=inst.sync_native_projections,
            )

            # Reject SSRF non-loopback host, Hub ports, and installed plugin port.
            with self.assertRaises(HubError) as bad_host:
                store.create_app({
                    "name": "BadHost",
                    "target": {"host": "192.168.1.50", "scheme": "http", "port": 9443, "entryPath": "/"},
                    "openMode": "proxy_direct",
                })
            self.assertEqual(bad_host.exception.code, "SSRF_HOST_FORBIDDEN")

            for r_port in (18119, 18443, 19500):
                with self.assertRaises(HubError) as res_err:
                    store.create_app({
                        "name": "BadPort",
                        "target": {"scheme": "http", "port": r_port, "entryPath": "/"},
                        "openMode": "proxy_direct",
                    })
                self.assertEqual(res_err.exception.code, "RESERVED_PORT")

            # Reject bad PNG upload.
            with self.assertRaises(HubError) as bad_png:
                store.create_app({
                    "name": "BadPng",
                    "target": {"scheme": "http", "port": 8096, "entryPath": "/"},
                    "openMode": "proxy_direct",
                    "iconPngBase64": base64.b64encode(b"not-a-png").decode("ascii"),
                })
            self.assertEqual(bad_png.exception.code, "INVALID_ICON_PNG")

            # Default PNG generator produces valid 256x256 PNG.
            default_png = generate_default_icon_png("Portainer", key="xmhubweb12001")
            self.assertEqual(validate_png_bytes(default_png), (256, 256))

            c1 = store.create_app({
                "name": "Portainer",
                "summary": "Docker UI",
                "target": {"scheme": "https", "port": 9443, "entryPath": "/", "tlsInsecure": True},
                "openMode": "proxy_direct",
                "pinned": True,
            })
            self.assertEqual(c1["id"], 12001)
            self.assertEqual(c1["key"], "xmhubweb12001")
            c2 = store.create_app({
                "name": "Homebridge",
                "target": {"scheme": "http", "port": 8581, "entryPath": "/"},
                "openMode": "proxy_rewrite_base",
                "sendForwardedPrefix": True,
                "pinned": False,
            })
            # Skips 12002 occupied in u10001.list!
            self.assertEqual(c2["id"], 12003)
            self.assertEqual(c2["key"], "xmhubweb12003")

            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(store.db_path.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE((store.icons_dir / "xmhubweb12001.png").stat().st_mode), 0o644)

            # Duplicate (scheme, port, entryPath) rejected.
            with self.assertRaises(HubError) as dup_err:
                store.create_app({
                    "name": "Portainer Dup",
                    "target": {"scheme": "https", "port": 9443, "entryPath": "/"},
                    "openMode": "proxy_direct",
                })
            self.assertEqual(dup_err.exception.code, "WEB_APP_TARGET_CONFLICT")

            # Native projection includes pinned xmhubweb12001 only, while desktopLaunchers includes both!
            proj_doc = json.loads(inst.native_projections_file.read_text(encoding="utf-8"))
            self.assertIn("xmhubweb12001", proj_doc)
            self.assertNotIn("xmhubweb12003", proj_doc)
            launchers = {item["plugin"]: item for item in proj_doc.get("desktopLaunchers", [])}
            self.assertIn("xmhubweb12001", launchers)
            self.assertIn("xmhubweb12003", launchers)
            self.assertEqual(launchers["xmhubweb12001"]["icon"], "webapp-icons/xmhubweb12001.png")

            # External unix-http .mihub package cannot claim 12001..12999 or active card ID.
            ext_zip, ext_sig = _build_external_unix_http_mihub(
                work, plugin_id="extbad", numeric_id=12050, port=19600, signing_key=priv_key, pub_key=pub_key
            )
            with self.assertRaises(HubError) as ext_err:
                inst.install_artifact(ext_zip, ext_sig, package_id="extbad", developer_mode=True)
            self.assertEqual(ext_err.exception.code, "PLUGIN_RESOURCE_CONFLICT")

            # Icon self-healing during restore_managed()
            www_icon = nas_root / "data/plugin/www/icon/xmhubweb12001.icon"
            self.assertTrue(www_icon.is_file())
            www_icon.unlink()
            inst.restore_managed()
            self.assertTrue(www_icon.is_file())

            # Withdraw clears www/icon/xmhubweb*.icon while keeping web-apps.json & webapp-icons/; install recovers!
            withdraw_native_entry(nas_root)
            self.assertFalse(www_icon.exists())
            self.assertFalse(inst.native_projections_file.exists())
            self.assertTrue(store.db_path.is_file())
            self.assertTrue((store.icons_dir / "xmhubweb12001.png").is_file())

            install_native_entry("u10001", nas_root, cat_dir)
            self.assertTrue(www_icon.is_file())
            recovered_proj = json.loads(inst.native_projections_file.read_text(encoding="utf-8"))
            self.assertIn("xmhubweb12001", recovered_proj)

            # Update rotates epoch and delete cleans icon files.
            old_epoch = c1["epoch"]
            u1 = store.update_app("xmhubweb12001", {"name": "Portainer CE", "resetIcon": True})
            self.assertNotEqual(u1["epoch"], old_epoch)
            self.assertEqual(u1["iconVersion"], 2)

            store.delete_app("xmhubweb12003")
            self.assertFalse((store.icons_dir / "xmhubweb12003.png").exists())
            self.assertEqual(len(store.list_apps()), 1)

    def test_max_64_cards_limit_enforced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            nas_root = Path(tmp) / "nas"
            hub_root = nas_root / "data/plugin/plugin-hub"
            store = WebAppStore(hub_root=hub_root, nas_root=nas_root, user_id="u10001")
            for idx in range(MAX_WEB_APPS):
                card = store.create_app({
                    "name": f"App {idx}",
                    "target": {"scheme": "http", "port": 20000 + idx, "entryPath": "/"},
                    "openMode": "redirect",
                    "pinned": False,
                })
                self.assertEqual(card["id"], 12001 + idx)
            with self.assertRaises(HubError) as cap_err:
                store.create_app({
                    "name": "App 65",
                    "target": {"scheme": "http", "port": 21000, "entryPath": "/"},
                    "openMode": "redirect",
                })
            self.assertEqual(cap_err.exception.code, "WEB_APP_LIMIT_REACHED")


class DockerDiscoveryAndProbeTest(unittest.TestCase):
    def test_docker_discovery_filters_and_extracts_bridge_compose_host(self) -> None:
        fake_containers = [
            {
                "Id": "111111111111",
                "Names": ["/miot_central"],
                "Image": "mi/miot:latest",
                "State": "running",
                "Status": "Up",
                "Labels": {},
                "Ports": [{"Type": "tcp", "PublicPort": 5000}],
            },
            {
                "Id": "222222222222",
                "Names": ["/xiaomi-hub-qbittorrent"],
                "Image": "linuxserver/qbittorrent",
                "State": "running",
                "Status": "Up",
                "Labels": {"com.xiaomi-nas-plugin-hub.managed": "true"},
                "Ports": [{"Type": "tcp", "PublicPort": 18080}],
            },
            {
                "Id": "333333333333",
                "Names": ["/legacy-managed"],
                "Image": "example/app",
                "State": "running",
                "Status": "Up",
                "Labels": {"io.xiaomi.pluginhub.managed": "true"},
                "Ports": [{"Type": "tcp", "PublicPort": 18081}],
            },
            {
                "Id": "444444444444",
                "Names": ["/portainer"],
                "Image": "portainer/portainer-ce:latest",
                "State": "running",
                "Status": "Up 3 days",
                "Labels": {"com.docker.compose.project": "infra", "com.docker.compose.service": "portainer"},
                "HostConfig": {"NetworkMode": "bridge"},
                "Ports": [
                    {"Type": "tcp", "PublicPort": 9443, "PrivatePort": 9443},
                    {"Type": "tcp", "PublicPort": 18119, "PrivatePort": 8000},  # reserved port must be skipped
                ],
            },
            {
                "Id": "555555555555",
                "Names": ["/homeassistant"],
                "Image": "ghcr.io/home-assistant/home-assistant:stable",
                "State": "running",
                "Status": "Up 2 hours",
                "Labels": {},
                "HostConfig": {"NetworkMode": "host"},
                "NetworkSettings": {"Networks": {"host": {}}},
                "Ports": [],
            },
        ]

        def fake_docker_get(api_path: str):
            if api_path.startswith("/v1.41/containers/json"):
                return fake_containers
            if api_path == "/v1.41/containers/555555555555/json":
                return {"Config": {"ExposedPorts": {"8123/tcp": {}, "5353/udp": {}}}}
            raise AssertionError(f"Unexpected Docker API call: {api_path}")

        res = discover_docker_candidates(docker_get=fake_docker_get)
        self.assertTrue(res["available"])
        names = [c["name"] for c in res["candidates"]]
        self.assertEqual(names, ["homeassistant", "portainer"])
        portainer = next(c for c in res["candidates"] if c["name"] == "portainer")
        self.assertEqual(portainer["ports"], [9443])
        self.assertEqual(portainer["suggestedScheme"], "https")
        self.assertTrue(portainer["suggestedTlsInsecure"])
        self.assertEqual(portainer["composeProject"], "infra")
        ha = next(c for c in res["candidates"] if c["name"] == "homeassistant")
        self.assertEqual(ha["networkMode"], "host")
        self.assertEqual(ha["ports"], [8123])
        self.assertEqual(ha["suggestedOpenMode"], "redirect")

    def test_loopback_probe_heuristics_favicon_https_and_external_redirect(self) -> None:
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockTargetHandler)
        start_test_server(srv)
        try:
            port = srv.server_port
            base_probe = probe_loopback_target(scheme="http", port=port, entry_path="/html-base")
            self.assertTrue(base_probe["reachable"])
            self.assertEqual(base_probe["recommendedMode"], "proxy_rewrite_base")
            self.assertEqual(base_probe["title"], "Bridge UI")
            self.assertIsNotNone(base_probe["favicon"])
            self.assertEqual(base_probe["favicon"]["mimeType"], "image/png")

            spa_probe = probe_loopback_target(scheme="http", port=port, entry_path="/html-root-assets")
            self.assertTrue(spa_probe["reachable"])
            self.assertEqual(spa_probe["recommendedMode"], "redirect")

            # Unsafe SVG favicon containing <script> is rejected while /favicon.png fallback still succeeds.
            bad_svg_probe = probe_loopback_target(scheme="http", port=port, entry_path="/html-bad-svg")
            self.assertTrue(bad_svg_probe["reachable"])
            self.assertEqual(bad_svg_probe["favicon"]["mimeType"], "image/png")

            ext_probe = probe_loopback_target(scheme="http", port=port, entry_path="/redirect-external")
            self.assertTrue(ext_probe["redirectBlocked"])
            self.assertEqual(ext_probe["recommendedMode"], "redirect")
        finally:
            srv.shutdown()
            srv.server_close()

        with tempfile.TemporaryDirectory() as tmp:
            cert, key = _create_self_signed_cert(Path(tmp))
            tls_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockTargetHandler)
            sctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            sctx.load_cert_chain(certfile=str(cert), keyfile=str(key))
            tls_srv.socket = sctx.wrap_socket(tls_srv.socket, server_side=True)
            start_test_server(tls_srv)
            try:
                strict_fail = probe_loopback_target(scheme="https", port=tls_srv.server_port, entry_path="/html-base", tls_insecure=False)
                self.assertFalse(strict_fail["reachable"])
                self.assertEqual(strict_fail["errorCode"], "TLS_VERIFY_FAILED")

                insecure_ok = probe_loopback_target(scheme="https", port=tls_srv.server_port, entry_path="/html-base", tls_insecure=True)
                self.assertTrue(insecure_ok["reachable"])
                self.assertEqual(insecure_ok["recommendedMode"], "proxy_rewrite_base")
            finally:
                tls_srv.shutdown()
                tls_srv.server_close()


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


class ProxySnapshotAndTlsCacheTest(unittest.TestCase):
    def test_concurrent_proxied_assets_perform_zero_disk_loads_and_state_scans(self) -> None:
        if not hasattr(socket, "AF_UNIX"):
            self.skipTest("AF_UNIX required for Unix socket proxy test")
        import asyncio
        from hub import web_apps as web_mod

        class _HighBacklogServer(http.server.ThreadingHTTPServer):
            request_queue_size = 128

        target_srv = _HighBacklogServer(("127.0.0.1", 0), _MockTargetHandler)
        start_test_server(target_srv)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                work = Path(tmp)
                nas_root = work / "nas"
                hub_root = nas_root / "data/plugin/plugin-hub"
                state_dir = hub_root / "state"
                state_dir.mkdir(parents=True, exist_ok=True)
                (state_dir / "samplepkg.json").write_text(
                    json.dumps({"managed": True, "manifest": {"pluginId": 20001, "port": 19500}}),
                    encoding="utf-8",
                )
                store = WebAppStore(
                    hub_root=hub_root,
                    nas_root=nas_root,
                    user_id="u10001",
                    cookie_secret=b"snapshot-test-signing-key-32bytes",
                    state_dir=state_dir,
                )
                card = store.create_app({
                    "name": "AssetApp",
                    "target": {"scheme": "http", "port": target_srv.server_port, "entryPath": "/"},
                    "openMode": "proxy_direct",
                    "pinned": True,
                })
                tok, _ = store.mint_cookie_token("u10001", card)
                proxy_sock = work / "proxy.sock"
                proxy = WebAppProxyServer(
                    store=store,
                    owner_uid="u10001",
                    allowed_users={"u10001"},
                    socket_path=proxy_sock,
                    socket_group="",
                    lan_internal_token="lan-tok",
                )
                proxy.start()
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
                nas_root = work / "nas"
                hub_root = nas_root / "data/plugin/plugin-hub"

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

                store = WebAppStore(
                    hub_root=hub_root,
                    nas_root=nas_root,
                    user_id="u10001",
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
                proxy = WebAppProxyServer(
                    store=store,
                    owner_uid="u10001",
                    allowed_users={"u10001"},
                    socket_path=proxy_sock,
                    socket_group="",
                    lan_internal_token="lan-tok",
                )
                proxy.start()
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

                    # While update_app is blocked inside _sync_projections_cb (post atomic_write_json):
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

                    # Old cookie still works & WS does not stall before commit finishes.
                    self.assertEqual(_http_status(tok_initial), 200)
                    ws_sock.sendall(b"\x81\x04live")
                    self.assertEqual(ws_sock.recv(64), b"\x81\x04live")

                    sync_release.set()
                    t_upd.join(timeout=3.0)
                    self.assertEqual(len(updated_box), 1)
                    # Immediately rejects old cookie on the very next request!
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
            work = Path(tmp)
            nas_root = work / "nas"
            hub_root = nas_root / "data/plugin/plugin-hub"
            store = WebAppStore(
                hub_root=hub_root,
                nas_root=nas_root,
                user_id="u10001",
                cookie_secret=b"ext-refresh-signing-key-32bytes!!",
            )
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

    def test_reserved_ports_cache_invalidation_blocks_proxy_with_502(self) -> None:
        if not hasattr(socket, "AF_UNIX"):
            self.skipTest("AF_UNIX required for Unix socket proxy test")

        target_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockTargetHandler)
        start_test_server(target_srv)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                work = Path(tmp)
                nas_root = work / "nas"
                hub_root = nas_root / "data/plugin/plugin-hub"
                state_dir = hub_root / "state"
                state_dir.mkdir(parents=True, exist_ok=True)
                store = WebAppStore(
                    hub_root=hub_root,
                    nas_root=nas_root,
                    user_id="u10001",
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
                proxy = WebAppProxyServer(
                    store=store,
                    owner_uid="u10001",
                    allowed_users={"u10001"},
                    socket_path=proxy_sock,
                    socket_group="",
                    lan_internal_token="lan-tok",
                )
                proxy.start()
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
        import asyncio
        from unittest.mock import AsyncMock, Mock
        from hub import web_apps as web_mod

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

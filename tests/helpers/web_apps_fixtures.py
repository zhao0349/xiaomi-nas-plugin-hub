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

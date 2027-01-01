"""Signed PC backup NAS fixture for companion source and packaged executable tests."""

from __future__ import annotations

import contextlib
import hashlib
import http.client
import json
import os
import secrets
import socket
import ssl
import threading
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import BaseServer
from types import SimpleNamespace
from typing import Any, Iterator
from unittest import mock
from urllib.parse import urlsplit

import hub.native_entry as native_entry
from hub.manifest import resolve_manifest_bridge
from hub.security import SecurityBoundaryError, extract_cookie_value
from hub.services.pcbackup_service import PcBackupBackend, PcBackupHTTPServer
from hub.tls import create_lan_ssl_context, ensure_lan_tls_certificate

_HUB_SESSION_COOKIE = "xiaomi_plugin_hub_session"


def _start_test_server(server: BaseServer) -> None:
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()


class _CompanionTlsBridgeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: "_CompanionTlsBridgeServer"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, status: int | HTTPStatus, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(int(status))
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(raw)

    def _read_small_json_body(self) -> dict[str, Any] | None:
        raw_len = (self.headers.get("Content-Length") or "0").strip()
        if not raw_len.isdigit():
            return None
        length = int(raw_len)
        if length > 65536:
            return None
        raw = self.rfile.read(length) if length else b"{}"
        try:
            doc = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None
        return doc if isinstance(doc, dict) else None

    def _drain_small_body(self) -> None:
        raw_len = (self.headers.get("Content-Length") or "0").strip()
        if raw_len.isdigit():
            length = int(raw_len)
            if 0 < length <= 65536:
                self.rfile.read(length)

    def _active_session(self) -> dict[str, str] | None:
        token = extract_cookie_value(self.headers.get("Cookie", ""), _HUB_SESSION_COOKIE)
        if not token:
            return None
        with self.server.sessions_lock:
            session = self.server.sessions.get(token)
            return dict(session) if session is not None else None

    def do_GET(self) -> None:
        self._dispatch()

    def do_HEAD(self) -> None:
        self._dispatch()

    def do_POST(self) -> None:
        self._dispatch()

    def _dispatch(self) -> None:
        req_path = urlsplit(self.path).path
        if self.command == "POST" and req_path == "/api/auth/login":
            body = self._read_small_json_body()
            if (
                body is None
                or body.get("userId") != self.server.user_id
                or body.get("password") != self.server.password
            ):
                self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "errorCode": "INVALID_CREDENTIALS"})
                return
            session_token = secrets.token_hex(24)
            csrf_token = secrets.token_hex(16)
            with self.server.sessions_lock:
                self.server.sessions[session_token] = {
                    "sessionToken": session_token,
                    "csrfToken": csrf_token,
                }
            self._send_json(
                HTTPStatus.OK,
                {"ok": True, "sessionToken": session_token, "csrfToken": csrf_token},
            )
            return

        if self.command == "POST" and req_path == "/api/auth/logout":
            self._drain_small_body()
            session = self._active_session()
            csrf_hdr = (self.headers.get("X-CSRF-Token") or "").strip()
            if session is None or not secrets.compare_digest(csrf_hdr, session["csrfToken"]):
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "errorCode": "CSRF_INVALID"})
                return
            with self.server.sessions_lock:
                self.server.sessions.pop(session["sessionToken"], None)
            self._send_json(HTTPStatus.OK, {"ok": True})
            return

        if req_path == "/apps/pcbackup" or req_path.startswith("/apps/pcbackup/"):
            self._proxy_pcbackup(req_path)
            return

        if self.command == "POST":
            self._drain_small_body()
        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "errorCode": "NOT_FOUND"})

    def _proxy_pcbackup(self, req_path: str) -> None:
        subpath = req_path[len("/apps/pcbackup"):] or "/"
        auth_vals = self.headers.get_all("Authorization", [])
        if len(auth_vals) > 1:
            if self.command == "POST":
                self._drain_small_body()
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "errorCode": "DUPLICATE_HEADER"})
            return
        has_bearer = bool(auth_vals and auth_vals[0].strip().lower().startswith("bearer "))
        session = self._active_session()

        companion_routes = self.server.bridge_cfg["companionRoutes"]
        companion_anon_routes = self.server.bridge_cfg["companionAnonymousRoutes"]

        companion_auth_mode = False
        if session is None:
            if has_bearer:
                if (self.headers.get("Origin") or "").strip() or (
                    self.headers.get("Sec-Fetch-Site") or ""
                ).strip().lower() == "cross-site":
                    if self.command == "POST":
                        self._drain_small_body()
                    self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "errorCode": "BROWSER_ORIGIN_FORBIDDEN"})
                    return
                if (self.command, subpath) not in companion_routes:
                    if self.command == "POST":
                        self._drain_small_body()
                    self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "errorCode": "COMPANION_ROUTE_FORBIDDEN"})
                    return
                companion_auth_mode = True
            elif (self.command, subpath) in companion_anon_routes and not self.headers.get("Cookie"):
                if (self.headers.get("Origin") or "").strip() or (
                    self.headers.get("Sec-Fetch-Site") or ""
                ).strip().lower() == "cross-site":
                    self._drain_small_body()
                    self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "errorCode": "BROWSER_ORIGIN_FORBIDDEN"})
                    return
                companion_auth_mode = True
            else:
                if self.command == "POST":
                    self._drain_small_body()
                self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "errorCode": "AUTH_REQUIRED"})
                return

        owner = self.server.user_id
        env: dict[str, str] = {
            "USER": owner,
            "REQUEST_URI": f"/plugin/{owner}/pluginhub{self.path}",
            "REQUEST_METHOD": self.command,
            "REMOTE_ADDR": self.client_address[0] if self.client_address else "127.0.0.1",
        }
        session_hdr = (
            self.server.bridge_cfg["sessionHeader"][1]
            if self.server.bridge_cfg.get("sessionHeader")
            else None
        )
        forward_headers = (
            ("Host", "User-Agent", "Content-Type", "Content-Length", "Transfer-Encoding", "Authorization")
            if companion_auth_mode
            else (
                "Host",
                "Origin",
                "Sec-Fetch-Site",
                "User-Agent",
                "Accept-Encoding",
                "If-None-Match",
                "Cookie",
                "Content-Type",
                "Content-Length",
                "Transfer-Encoding",
                "X-CSRF-Token",
                *((session_hdr,) if session_hdr else ()),
            )
        )
        for name in forward_headers:
            values = self.headers.get_all(name, [])
            if len(values) > 1:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "errorCode": "DUPLICATE_HEADER"})
                return
            if values:
                key = name.upper().replace("-", "_")
                env[key if name in ("Content-Type", "Content-Length") else "HTTP_" + key] = values[0]

        try:
            status, headers, body = native_entry.page_request(
                env,
                self.rfile,
                {"user_id": owner, "allowed_users": [owner]},
                state_dir=self.server.state_dir,
                nas_root=self.server.nas_root,
                proxy_token=self.server.cgi_proxy_token,
                lan_market_prefix="",
                companion_auth_mode=companion_auth_mode,
                lan_tls_cert_path=self.server.lan_tls_cert_path,
                lan_tls_port=self.server.server_port,
            )
        except (OSError, http.client.HTTPException, SecurityBoundaryError):
            self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "errorCode": "PLUGIN_UNAVAILABLE"})
            return

        self.send_response(status)
        has_content_length = False
        for name, value in headers:
            if name.lower() == "content-length":
                has_content_length = True
            self.send_header(str(name), str(value))
        if not has_content_length:
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD" and body:
            self.wfile.write(body)


class _CompanionTlsBridgeServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        user_id: str,
        password: str,
        nas_root: Path,
        state_dir: Path,
        cgi_proxy_token: str,
        ssl_context: ssl.SSLContext,
        lan_tls_cert_path: Path,
        manifest: dict[str, Any],
    ) -> None:
        self.user_id = user_id
        self.password = password
        self.nas_root = nas_root
        self.state_dir = state_dir
        self.cgi_proxy_token = cgi_proxy_token
        self.ssl_context = ssl_context
        self.lan_tls_cert_path = lan_tls_cert_path
        self.bridge_cfg = resolve_manifest_bridge(manifest, app_id="pcbackup")
        self.sessions: dict[str, dict[str, str]] = {}
        self.sessions_lock = threading.Lock()
        super().__init__(server_address, _CompanionTlsBridgeHandler)

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            wrapped = self.ssl_context.wrap_socket(request, server_side=True)
        except (OSError, ssl.SSLError):
            self.shutdown_request(request)
            return
        super().process_request_thread(wrapped, client_address)


@contextlib.contextmanager
def observe_single_tls_peer(ctx: ssl.SSLContext) -> Iterator[dict[str, Any]]:
    """Observe one complete TLS exchange and all decrypted application bytes."""
    # A client rejecting the pin closes immediately after its handshake.
    # Don't make the observer race that close by emitting TLS 1.3 session
    # tickets; keep the real handshake and its negotiated version unchanged.
    ctx.num_tickets = 0
    received = bytearray()
    handshake = threading.Event()
    peer_closed = threading.Event()
    stopped = threading.Event()
    errors: list[str] = []
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(4)
        listener.settimeout(0.2)

        def serve() -> None:
            try:
                while not stopped.is_set():
                    try:
                        raw, _ = listener.accept()
                        break
                    except TimeoutError:
                        continue
                else:
                    return
                with raw:
                    raw.settimeout(5.0)
                    with ctx.wrap_socket(raw, server_side=True) as tls:
                        handshake.set()
                        while True:
                            try:
                                data = tls.recv(4096)
                            except (ConnectionResetError, ssl.SSLEOFError, ssl.SSLZeroReturnError):
                                peer_closed.set()
                                return
                            if not data:
                                peer_closed.set()
                                return
                            received.extend(data)
            except Exception as exc:
                stage = "read" if handshake.is_set() else "handshake"
                errors.append(f"{stage}: {type(exc).__name__}: {exc}")

        worker = threading.Thread(target=serve, daemon=True)
        worker.start()
        try:
            yield {
                "port": listener.getsockname()[1], "received": received,
                "handshake": handshake, "closed": peer_closed, "errors": errors,
            }
        finally:
            stopped.set()
            worker.join(timeout=6.0)


@contextlib.contextmanager
def start_live_tls_nas(work: Path) -> Iterator[dict[str, Any]]:
    nas_root = work / "nas"
    pool_mount = nas_root / "nas" / "pool0"
    (pool_mount / "u10001" / "data").mkdir(parents=True, exist_ok=True)

    hub_root = nas_root / "data" / "plugin" / "plugin-hub"
    state_dir = hub_root / "state"
    state_dir.mkdir(parents=True, exist_ok=True)

    manifest = {
        "id": "pcbackup",
        "version": "1.7.0-hub.1",
        "firstPartySocketBridge": True,
        "paths": {"releaseRoot": "/data/plugin/pcbackup"},
    }
    (state_dir / "pcbackup.json").write_text(
        json.dumps({"managed": True, "userId": "u10001", "manifest": manifest}),
        encoding="utf-8",
    )

    access = {"user_id": "u10001", "allowed_users": ["u10001"], "proxy_token": "hub-cgi-secret-token-2026"}
    (hub_root / "native-access.json").write_text(json.dumps(access), encoding="utf-8")

    tls_dir = hub_root / "tls"
    cert_path, key_path = tls_dir / "lan-cert.pem", tls_dir / "lan-key.pem"
    ensure_lan_tls_certificate(cert_path, key_path, extra_sans=["IP:127.0.0.1", "DNS:localhost"])
    ssl_ctx = create_lan_ssl_context(cert_path, key_path)
    cert_fp = hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert_path.read_text(encoding="utf-8"))).hexdigest()

    pcb_tok_file = nas_root / "data" / "plugin" / "pcbackup" / "gateway-proxy-token"
    pcb_tok_file.parent.mkdir(parents=True, exist_ok=True)
    pcb_tok_file.write_text("pcbackup-plugin-proxy-token-2026\n", encoding="utf-8")

    ui_dir = work / "pcb-ui"
    ui_dir.mkdir(parents=True, exist_ok=True)
    (ui_dir / "index.html").write_text(
        '<meta name="csrf-token" content="__CSRF_TOKEN__">',
        encoding="utf-8",
    )

    backend = PcBackupBackend(state_dir=work / "pcb-state", pool_mount=pool_mount, owner_id="u10001")
    use_unix = os.name == "posix"
    address = work / "pcbackup.sock" if use_unix else ("127.0.0.1", 0)
    pcb_srv = PcBackupHTTPServer(
        address, backend=backend, ui_dir=ui_dir, user_id="u10001",
        dev=False, trusted_proxy=True, cgi_proxy_token="pcbackup-plugin-proxy-token-2026",
        require_account_header=True, lan_tls_cert_path=cert_path,
    )
    if use_unix:
        _orig_socket_path = native_entry.plugin_socket_path

        def _patched_socket_path(app_id: str, manifest: Any = None) -> str:
            return str(address) if app_id == "pcbackup" else _orig_socket_path(app_id, manifest)

        bridge_patch = mock.patch("hub.native_entry.plugin_socket_path", side_effect=_patched_socket_path)
    else:
        def tcp_bridge(host: str, timeout: float = 60, socket_path: str = "") -> http.client.HTTPConnection:
            return http.client.HTTPConnection("127.0.0.1", pcb_srv.server_port, timeout=timeout)

        bridge_patch = mock.patch("hub.native_entry.UnixConnection", side_effect=tcp_bridge)

    password = "companion-test-owner-password"
    hub_srv = _CompanionTlsBridgeServer(
        ("127.0.0.1", 0),
        user_id="u10001",
        password=password,
        nas_root=nas_root,
        state_dir=state_dir,
        cgi_proxy_token="hub-cgi-secret-token-2026",
        ssl_context=ssl_ctx,
        lan_tls_cert_path=cert_path,
        manifest=manifest,
    )
    installer_stub = SimpleNamespace(root=nas_root, state_dir=state_dir, hub_root=hub_root)

    with bridge_patch:
        _start_test_server(pcb_srv)
        _start_test_server(hub_srv)
        try:
            port = hub_srv.server_port
            hub_base = f"https://127.0.0.1:{port}"
            client_ctx = ssl.create_default_context()
            client_ctx.check_hostname = False
            client_ctx.verify_mode = ssl.CERT_NONE
            https_open = urllib.request.build_opener(
                urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=client_ctx)
            ).open

            def admin_login() -> dict[str, Any]:
                login_req = urllib.request.Request(
                    f"{hub_base}/api/auth/login",
                    data=json.dumps({"userId": "u10001", "password": password}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with https_open(login_req, timeout=5) as rl:
                    admin_sess = json.loads(rl.read().decode("utf-8"))
                admin_cookie = f"{_HUB_SESSION_COOKIE}={admin_sess['sessionToken']}"
                with https_open(
                    urllib.request.Request(f"{hub_base}/apps/pcbackup/index.html", headers={"Cookie": admin_cookie}),
                    timeout=5,
                ) as ri:
                    html = ri.read().decode("utf-8")
                    child_cookie = ri.headers["Set-Cookie"].split(";", 1)[0]
                child_csrf = html.split('name="csrf-token" content="')[1].split('"')[0]
                return {
                    "adminCookie": admin_cookie,
                    "adminCsrf": admin_sess["csrfToken"],
                    "bothCookies": f"{admin_cookie}; {child_cookie}",
                    "childCsrf": child_csrf,
                }

            def admin_post(subpath: str, payload: dict[str, Any], auth: dict[str, Any]) -> dict[str, Any]:
                req = urllib.request.Request(
                    f"{hub_base}/apps/pcbackup{subpath}",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "Cookie": auth["bothCookies"],
                        "X-CSRF-Token": auth["childCsrf"],
                    },
                    method="POST",
                )
                with https_open(req, timeout=5) as r:
                    return json.loads(r.read().decode("utf-8"))

            def admin_logout(auth: dict[str, Any]) -> None:
                req = urllib.request.Request(
                    f"{hub_base}/api/auth/logout",
                    data=b"{}",
                    headers={
                        "Content-Type": "application/json",
                        "Cookie": auth["adminCookie"],
                        "X-CSRF-Token": auth["adminCsrf"],
                    },
                    method="POST",
                )
                with https_open(req, timeout=5) as r:
                    assert r.status == 200

            yield {
                "hub_base": hub_base,
                "installer": installer_stub,
                "access": access,
                "cert_fp": cert_fp,
                "backend": backend,
                "pool_mount": pool_mount,
                "admin_login": admin_login,
                "admin_post": admin_post,
                "admin_logout": admin_logout,
                "https_open": https_open,
            }
        finally:
            hub_srv.shutdown()
            hub_srv.server_close()
            pcb_srv.shutdown()
            pcb_srv.server_close()

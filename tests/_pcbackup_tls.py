"""Signed PC backup NAS fixture for companion source and packaged executable tests."""

from __future__ import annotations

import contextlib
import hashlib
import json
import secrets
import socket
import ssl
import threading
import urllib.parse
import urllib.request
from http import HTTPStatus
from pathlib import Path
from typing import Any, Iterator

from hub.lan_tls import create_lan_ssl_context, ensure_lan_tls_certificate
from hub.security import extract_cookie_value
from hub.services.pcbackup_service import (
    PCBACKUP_COMPANION_ALLOWED_ROUTES,
    PcBackupBackend,
    PcBackupHTTPServer,
    PcBackupRequestHandler,
)

_ADMIN_COOKIE_NAME = "xiaomi_plugin_hub_session"
_COMPANION_ANON_ROUTES: frozenset[tuple[str, str]] = frozenset({
    ("POST", "/api/companion/exchange"),
})


class _LiveTlsPcBackupHandler(PcBackupRequestHandler):
    """Thin `/apps/pcbackup` route and auth adapter over `PcBackupRequestHandler`."""

    def _replace_header(self, name: str, value: str | None) -> None:
        del self.headers[name]
        if value is not None:
            self.headers[name] = value

    def _valid_admin_session(self) -> tuple[str, str] | None:
        token = extract_cookie_value(self.headers.get("Cookie"), _ADMIN_COOKIE_NAME)
        if not token:
            return None
        srv: _LiveTlsPcBackupServer = self.server  # type: ignore[assignment]
        with srv._admin_sessions_lock:
            csrf = srv._admin_sessions.get(token)
        if csrf is None:
            return None
        return token, csrf

    def _read_small_json(self) -> dict[str, Any] | None:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "errorCode": "INVALID_CONTENT_LENGTH"})
            return None
        if length < 0 or length > 65536:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "errorCode": "INVALID_CONTENT_LENGTH"})
            return None
        raw = self.rfile.read(length) if length else b"{}"
        try:
            doc = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "errorCode": "INVALID_JSON"})
            return None
        if not isinstance(doc, dict):
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "errorCode": "INVALID_JSON"})
            return None
        return doc

    def _handle_admin_login(self) -> None:
        doc = self._read_small_json()
        if doc is None:
            return
        srv: _LiveTlsPcBackupServer = self.server  # type: ignore[assignment]
        user_id = str(doc.get("userId") or "").strip()
        password = str(doc.get("password") or "")
        if user_id != srv.user_id or not secrets.compare_digest(password, srv.admin_password):
            self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "errorCode": "INVALID_CREDENTIALS"})
            return
        session_token = secrets.token_urlsafe(24)
        csrf_token = secrets.token_urlsafe(18)
        with srv._admin_sessions_lock:
            srv._admin_sessions[session_token] = csrf_token
        self._send_json(
            HTTPStatus.OK,
            {"ok": True, "sessionToken": session_token, "csrfToken": csrf_token},
        )

    def _handle_admin_logout(self) -> None:
        self._drain_small_request_body()
        sess = self._valid_admin_session()
        if sess is None:
            self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "errorCode": "AUTH_REQUIRED"})
            return
        token, expected_csrf = sess
        provided_csrf = (self.headers.get("X-CSRF-Token") or "").strip()
        if not secrets.compare_digest(provided_csrf, expected_csrf):
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "errorCode": "CSRF_INVALID"})
            return
        srv: _LiveTlsPcBackupServer = self.server  # type: ignore[assignment]
        with srv._admin_sessions_lock:
            srv._admin_sessions.pop(token, None)
        self._send_json(HTTPStatus.OK, {"ok": True})

    def _dispatch_live_tls(self, method: str) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        req_path = parsed.path or "/"
        query = parsed.query

        if method == "POST" and req_path == "/api/auth/login":
            self._handle_admin_login()
            return
        if method == "POST" and req_path == "/api/auth/logout":
            self._handle_admin_logout()
            return

        if req_path != "/apps/pcbackup" and not req_path.startswith("/apps/pcbackup/"):
            if method == "POST":
                self._drain_small_request_body()
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "errorCode": "NOT_FOUND"})
            return

        sub_path = req_path[len("/apps/pcbackup"):] or "/"
        for hdr in (
            "X-Xiaomi-Proxy-Token",
            "X-Xiaomi-LAN-Proxy-Token",
            "X-Xiaomi-Authenticated-User",
            "X-Xiaomi-Companion-Gateway",
            "X-Xiaomi-LAN-TLS-Port",
            "X-Xiaomi-LAN-TLS-Cert-SHA256",
        ):
            self._replace_header(hdr, None)

        admin_sess = self._valid_admin_session()
        auth_vals = self._header_values("Authorization")
        has_bearer = bool(auth_vals and auth_vals[0].strip().lower().startswith("bearer "))
        companion_auth_mode = False

        if admin_sess is None:
            if has_bearer or (
                (method, sub_path) in _COMPANION_ANON_ROUTES and not self.headers.get("Cookie")
            ):
                if (method, sub_path) not in PCBACKUP_COMPANION_ALLOWED_ROUTES:
                    if method == "POST":
                        self._drain_small_request_body()
                    self._send_json(
                        HTTPStatus.FORBIDDEN,
                        {"ok": False, "errorCode": "COMPANION_ROUTE_FORBIDDEN"},
                    )
                    return
                if (self.headers.get("Origin") or "").strip() or (
                    self.headers.get("Sec-Fetch-Site") or ""
                ).strip().lower() == "cross-site":
                    if method == "POST":
                        self._drain_small_request_body()
                    self._send_json(
                        HTTPStatus.FORBIDDEN,
                        {"ok": False, "errorCode": "BROWSER_ORIGIN_FORBIDDEN"},
                    )
                    return
                companion_auth_mode = True
            else:
                if method == "POST":
                    self._drain_small_request_body()
                self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "errorCode": "AUTH_REQUIRED"})
                return

        srv: _LiveTlsPcBackupServer = self.server  # type: ignore[assignment]
        self._replace_header("X-Xiaomi-LAN-Proxy-Token", srv.cgi_proxy_token)
        self._replace_header("X-Xiaomi-Authenticated-User", srv.user_id)
        self._replace_header("X-Xiaomi-LAN-TLS-Port", str(srv.server_port))
        if srv.lan_tls_cert_sha256:
            self._replace_header("X-Xiaomi-LAN-TLS-Cert-SHA256", srv.lan_tls_cert_sha256)
        if companion_auth_mode:
            self._replace_header("X-Xiaomi-Companion-Gateway", "1")

        self.path = f"/plugin/{srv.user_id}/pcbackup{sub_path}" + (f"?{query}" if query else "")
        if method == "GET":
            super().do_GET()
        else:
            super().do_POST()

    def do_GET(self) -> None:
        self._dispatch_live_tls("GET")

    def do_POST(self) -> None:
        self._dispatch_live_tls("POST")


class _LiveTlsPcBackupServer(PcBackupHTTPServer):
    """TLS-wrapped `PcBackupHTTPServer` for live companion E2E tests without `HubWebServer`."""

    def __init__(
        self,
        address: tuple[str, int],
        *,
        ssl_context: ssl.SSLContext,
        admin_password: str,
        **kwargs: Any,
    ) -> None:
        self.ssl_context = ssl_context
        self.admin_password = admin_password
        self._admin_sessions: dict[str, str] = {}
        self._admin_sessions_lock = threading.Lock()
        super().__init__(address, **kwargs)
        self.RequestHandlerClass = _LiveTlsPcBackupHandler

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            request.settimeout(min(10.0, self.request_timeout_sec))
            wrapped = self.ssl_context.wrap_socket(request, server_side=True)
        except (ssl.SSLError, OSError):
            self._request_slots.release()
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
                "port": listener.getsockname()[1],
                "received": received,
                "handshake": handshake,
                "closed": peer_closed,
                "errors": errors,
            }
        finally:
            stopped.set()
            worker.join(timeout=6.0)


@contextlib.contextmanager
def start_live_tls_nas(work: Path) -> Iterator[dict[str, Any]]:
    nas_root = work / "nas"
    pool_mount = nas_root / "nas" / "pool0"
    (pool_mount / "u10001" / "data").mkdir(parents=True, exist_ok=True)

    tls_dir = work / "tls"
    cert_path, key_path = tls_dir / "lan-cert.pem", tls_dir / "lan-key.pem"
    ensure_lan_tls_certificate(cert_path, key_path, extra_sans=["IP:127.0.0.1", "DNS:localhost"])
    ssl_ctx = create_lan_ssl_context(cert_path, key_path)
    cert_fp = hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert_path.read_text(encoding="utf-8"))).hexdigest()

    ui_dir = work / "pcb-ui"
    ui_dir.mkdir(parents=True, exist_ok=True)
    (ui_dir / "index.html").write_text(
        '<meta name="csrf-token" content="__CSRF_TOKEN__">',
        encoding="utf-8",
    )

    backend = PcBackupBackend(state_dir=work / "pcb-state", pool_mount=pool_mount, owner_id="u10001")
    password = "companion-test-owner-password"
    tls_srv = _LiveTlsPcBackupServer(
        ("127.0.0.1", 0),
        ssl_context=ssl_ctx,
        admin_password=password,
        backend=backend,
        ui_dir=ui_dir,
        user_id="u10001",
        dev=False,
        trusted_proxy=True,
        cgi_proxy_token="pcbackup-plugin-proxy-token-2026",
        require_account_header=True,
        lan_tls_cert_path=cert_path,
        lan_tls_cert_sha256=cert_fp,
    )
    threading.Thread(target=tls_srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    try:
        port = tls_srv.server_port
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
            admin_cookie = f"{_ADMIN_COOKIE_NAME}={admin_sess['sessionToken']}"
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
            "cert_fp": cert_fp,
            "backend": backend,
            "pool_mount": pool_mount,
            "admin_login": admin_login,
            "admin_post": admin_post,
            "admin_logout": admin_logout,
            "https_open": https_open,
        }
    finally:
        tls_srv.shutdown()
        tls_srv.server_close()

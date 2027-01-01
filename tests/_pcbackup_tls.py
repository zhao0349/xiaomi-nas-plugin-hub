"""Standalone TLS PC backup NAS fixture for companion source and packaged executable tests."""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import socket
import socketserver
import ssl
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Iterator

from hub.lan_tls import create_lan_ssl_context, ensure_lan_tls_certificate
from hub.services.pcbackup_service import PcBackupBackend, PcBackupHTTPServer


class _DirectTlsPcBackupServer(PcBackupHTTPServer):
    """Serve PcBackupHTTPServer directly over TLS under /apps/pcbackup/ without HubWebServer."""

    def __init__(
        self,
        address: tuple[str, int],
        *,
        ssl_context: ssl.SSLContext,
        **kwargs: Any,
    ) -> None:
        self.ssl_context = ssl_context
        super().__init__(address, **kwargs)
        self._route_re = re.compile(
            r"^(?P<prefix>/apps/pcbackup|/plugin/(?P<user>[^/]+)/pcbackup)(?P<subpath>/.*)?$"
        )

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._request_slots.acquire(timeout=self.slot_acquire_timeout_sec):
            self.shutdown_request(request)
            return
        try:
            socketserver.ThreadingMixIn.process_request(self, request, client_address)
        except Exception:
            self._request_slots.release()
            self.shutdown_request(request)
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        wrapped_request = request
        try:
            try:
                request.settimeout(min(10.0, self.request_timeout_sec))
                wrapped_request = self.ssl_context.wrap_socket(request, server_side=True)
                wrapped_request.settimeout(self.request_timeout_sec)
            except (ssl.SSLError, OSError):
                self.shutdown_request(request)
                return
            socketserver.ThreadingMixIn.process_request_thread(self, wrapped_request, client_address)
        finally:
            self._request_slots.release()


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
    """Start a standalone TLS PcBackupHTTPServer mounted at /apps/pcbackup/."""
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

    admin_proxy_token = "pcbackup-test-admin-proxy-token"
    backend = PcBackupBackend(state_dir=work / "pcb-state", pool_mount=pool_mount, owner_id="u10001")
    pcb_srv = _DirectTlsPcBackupServer(
        ("127.0.0.1", 0),
        ssl_context=ssl_ctx,
        backend=backend,
        ui_dir=ui_dir,
        user_id="u10001",
        dev=False,
        trusted_proxy=True,
        proxy_token=admin_proxy_token,
        cgi_proxy_token=None,
        require_account_header=False,
        lan_tls_cert_path=cert_path,
    )
    threading.Thread(target=pcb_srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    try:
        port = pcb_srv.server_port
        hub_base = f"https://127.0.0.1:{port}"
        client_ctx = ssl.create_default_context()
        client_ctx.check_hostname = False
        client_ctx.verify_mode = ssl.CERT_NONE
        https_open = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=client_ctx),
        ).open

        def admin_login() -> dict[str, Any]:
            with https_open(
                urllib.request.Request(
                    f"{hub_base}/apps/pcbackup/index.html",
                    headers={
                        "X-Xiaomi-Proxy-Token": admin_proxy_token,
                        "X-Xiaomi-Authenticated-User": "u10001",
                    },
                ),
                timeout=5,
            ) as ri:
                html = ri.read().decode("utf-8")
                child_cookie = ri.headers["Set-Cookie"].split(";", 1)[0]
            child_csrf = html.split('name="csrf-token" content="')[1].split('"')[0]
            session_token = child_cookie.split("=", 1)[1] if "=" in child_cookie else ""
            return {
                "bothCookies": child_cookie,
                "childCookie": child_cookie,
                "childCsrf": child_csrf,
                "sessionToken": session_token,
            }

        def admin_post(subpath: str, payload: dict[str, Any], auth: dict[str, Any]) -> dict[str, Any]:
            req = urllib.request.Request(
                f"{hub_base}/apps/pcbackup{subpath}",
                data=json.dumps(payload).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Cookie": auth["bothCookies"],
                    "X-CSRF-Token": auth["childCsrf"],
                    "X-Xiaomi-Proxy-Token": admin_proxy_token,
                    "X-Xiaomi-Authenticated-User": "u10001",
                    "Origin": hub_base,
                },
                method="POST",
            )
            with https_open(req, timeout=5) as r:
                return json.loads(r.read().decode("utf-8"))

        def admin_logout(auth: dict[str, Any]) -> None:
            token = str(auth.get("sessionToken") or "")
            if token:
                pcb_srv.revocations.revoke(token, int(time.time()) + 3600)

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
        pcb_srv.shutdown()
        pcb_srv.server_close()

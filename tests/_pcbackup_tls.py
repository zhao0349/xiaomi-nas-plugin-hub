"""Signed PC backup NAS fixture for companion source and packaged executable tests."""

import contextlib
import hashlib
import http.client
import json
import os
import socket
import ssl
import threading
import urllib.request
from pathlib import Path
from typing import Any, Iterator
from unittest import mock

from hub.installer import HubInstaller
from hub.server import HubWebServer, create_lan_ssl_context, ensure_lan_tls_certificate
from adapters.pcbackup.runtime.xmhub_pcbackup import PcBackupBackend, PcBackupHTTPServer
from tests._helpers import build_sample_catalog, start_test_server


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
    cat_dir, pub_key, _ = build_sample_catalog(
        work, "pcbackup", "1.7.0-hub.1", 11004, 9303, first_party_socket_bridge=True,
    )
    nas_root = work / "nas"
    pool_mount = nas_root / "nas" / "pool0"
    (pool_mount / "u10001" / "data").mkdir(parents=True, exist_ok=True)
    inst = HubInstaller(cat_dir, pub_key, user_id="u10001", root=nas_root, execute_system=False)
    inst.install("pcbackup")

    access = {"user_id": "u10001", "allowed_users": ["u10001"], "proxy_token": "hub-cgi-secret-token-2026"}
    inst.hub_root.mkdir(parents=True, exist_ok=True)
    (inst.hub_root / "native-access.json").write_text(json.dumps(access), encoding="utf-8")

    tls_dir = inst.hub_root / "tls"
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
        from hub import native_entry as _native_entry
        _orig_socket_path = _native_entry.plugin_socket_path
        def _patched_socket_path(app_id: str, manifest=None) -> str:
            return str(address) if app_id == "pcbackup" else _orig_socket_path(app_id, manifest)
        bridge_patch = mock.patch("hub.native_entry.plugin_socket_path", side_effect=_patched_socket_path)
    else:
        def tcp_bridge(host: str, timeout: float = 60, socket_path: str = "") -> http.client.HTTPConnection:
            return http.client.HTTPConnection("127.0.0.1", pcb_srv.server_port, timeout=timeout)
        bridge_patch = mock.patch("hub.native_entry.UnixConnection", side_effect=tcp_bridge)

    password = "companion-test-owner-password"
    hub_srv = HubWebServer(
        ("127.0.0.1", 0),
        installer=inst,
        trusted_proxy=False,
        cgi_proxy_token="hub-cgi-secret-token-2026",
        ssl_context=ssl_ctx,
        lan_tls_cert_path=cert_path,
    )
    hub_srv.lan_auth.reset_password(password)

    with bridge_patch:
        start_test_server(pcb_srv)
        start_test_server(hub_srv)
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
                admin_cookie = f"xiaomi_plugin_hub_session={admin_sess['sessionToken']}"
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
                "installer": inst,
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

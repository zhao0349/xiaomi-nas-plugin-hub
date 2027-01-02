"""LAN reverse-proxy and custom Web App shell handlers for HubRequestHandler."""

from __future__ import annotations

import html as html_lib
import http.client
import re
import select
import socket
import ssl
import threading
from http import HTTPStatus
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlsplit

from .native_entry import (
    MANAGED_APP_BRIDGES,
    PCBACKUP_COMPANION_ALLOWED_ROUTES,
    UnixConnection,
    _load_bridged_app_runtime,
    page_request,
)
from .nvr_transport import relay as relay_nvr_media
from .security import SecurityBoundaryError
from .web_apps import WEB_APP_COOKIE_PREFIX, probe_loopback_target

DEFAULT_WEB_DIR = Path(__file__).resolve().parent / "web"

NVR_MEDIA_QUERY_KEYS = frozenset(
    {"quality", "audio", "audio_only", "mode", "download", "recordingId", "date", "from", "to"}
)
WEBAPP_PROXY_PATH_RE = re.compile(r"/web-apps/(?:xmhubweb[0-9]+)/app(?:/.*)?")
WEBAPP_SHELL_PATH_RE = re.compile(r"/web-apps/(?:xmhubweb[0-9]+)/shell(?:/.*)?")


def serve_lan_plugin(handler: Any, base_prefix: str, req_path: str) -> None:
    """Proxy an authenticated LAN request to a managed first-party plugin."""
    # The market authenticates every hop, including static files and POSTs.
    # Scoped companion requests on LAN direct are strictly allowlisted for pcbackup only.
    handler.close_connection = True
    path_parts = req_path.split("/", 3)
    app_id = path_parts[2] if len(path_parts) > 2 else ""
    subpath = ("/" + path_parts[3]) if len(path_parts) > 3 and path_parts[3] else "/"
    if app_id == "nvr" and subpath.startswith("/media/"):
        handler._serve_lan_nvr_media(subpath)
        return
    if app_id == "devicemanager" and subpath == "/api/ups/pairing" and handler.hub_server.ssl_context is None:
        handler._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "errorCode": "LAN_HTTPS_REQUIRED"})
        return

    auth_vals = handler._header_values("Authorization")
    if len(auth_vals) > 1:
        if handler.command == "POST":
            handler._drain_small_request_body()
        handler._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "errorCode": "DUPLICATE_HEADER"})
        return
    has_bearer = bool(auth_vals and auth_vals[0].strip().lower().startswith("bearer "))
    has_hub_session = bool(handler._extract_session_token())

    companion_auth_mode = False
    is_lan_direct_listener = not handler.hub_server.is_unix_socket and not handler._is_trusted_proxy()
    if is_lan_direct_listener and not has_hub_session:
        if has_bearer:
            if handler._has_conflicting_client_identity():
                if handler.command == "POST":
                    handler._drain_small_request_body()
                handler._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "errorCode": "IDENTITY_FORBIDDEN"})
                return
            if (handler.headers.get("Origin") or "").strip() or (
                handler.headers.get("Sec-Fetch-Site") or ""
            ).strip().lower() == "cross-site":
                if handler.command == "POST":
                    handler._drain_small_request_body()
                handler._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"ok": False, "errorCode": "BROWSER_ORIGIN_FORBIDDEN"},
                )
                return
            if app_id != "pcbackup" or (handler.command, subpath) not in PCBACKUP_COMPANION_ALLOWED_ROUTES:
                if handler.command == "POST":
                    handler._drain_small_request_body()
                handler._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"ok": False, "errorCode": "COMPANION_ROUTE_FORBIDDEN"},
                )
                return
            companion_auth_mode = True
        elif (
            app_id == "pcbackup"
            and handler.command == "POST"
            and subpath == "/api/companion/exchange"
            and not handler.headers.get("Cookie")
        ):
            if handler._has_conflicting_client_identity():
                handler._drain_small_request_body()
                handler._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "errorCode": "IDENTITY_FORBIDDEN"})
                return
            if (handler.headers.get("Origin") or "").strip() or (
                handler.headers.get("Sec-Fetch-Site") or ""
            ).strip().lower() == "cross-site":
                handler._drain_small_request_body()
                handler._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"ok": False, "errorCode": "BROWSER_ORIGIN_FORBIDDEN"},
                )
                return
            companion_auth_mode = True

    if not companion_auth_mode:
        session = handler._require_auth()
        if session is None:
            return
        if session["channel"] != "lan_direct":
            handler._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "errorCode": "LAN_SESSION_REQUIRED"})
            return
    bridge = MANAGED_APP_BRIDGES.get(app_id)
    if not companion_auth_mode and handler.command == "POST" and not handler._check_same_origin_headers():
        handler._drain_small_request_body()
        handler._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "errorCode": "CROSS_ORIGIN_DENIED"})
        return
    owner = handler.hub_server.user_id
    env = {
        "USER": owner,
        "REQUEST_URI": f"/plugin/{owner}/pluginhub" + handler.path[len(base_prefix):],
        "REQUEST_METHOD": handler.command,
        "REMOTE_ADDR": handler._effective_client_ip(),
    }
    forward_headers = (
        ("Host", "User-Agent", "Content-Type", "Content-Length", "Transfer-Encoding", "Authorization")
        if companion_auth_mode
        else (
            "Host",
            "Origin",
            "Sec-Fetch-Site",
            "User-Agent",
            "Cookie",
            "Content-Type",
            "Content-Length",
            "Transfer-Encoding",
            "X-CSRF-Token",
            *((bridge[2][1],) if bridge else ()),
        )
    )
    for name in forward_headers:
        values = handler.headers.get_all(name, [])
        if len(values) > 1:
            handler._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "errorCode": "DUPLICATE_HEADER"})
            return
        if values:
            key = name.upper().replace("-", "_")
            env[key if name in ("Content-Type", "Content-Length") else "HTTP_" + key] = values[0]
    installer = handler.hub_server.installer
    try:
        status, headers, body = page_request(
            env,
            handler.rfile,
            {"user_id": owner, "allowed_users": [owner]},
            state_dir=installer.state_dir,
            nas_root=installer.root,
            proxy_token=handler.hub_server.cgi_proxy_token,
            lan_market_prefix=base_prefix,
            companion_auth_mode=companion_auth_mode,
            lan_tls_cert_path=handler.hub_server.lan_tls_cert_path,
            lan_tls_port=handler.hub_server.lan_tls_port,
        )
    except (OSError, http.client.HTTPException, SecurityBoundaryError):
        handler._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "errorCode": "PLUGIN_UNAVAILABLE"})
        return
    handler.send_response(status)
    for name, value in headers:
        name_text = str(name)
        value_text = str(value)
        if (
            "\r" in name_text or "\n" in name_text or "\x00" in name_text
            or "\r" in value_text or "\n" in value_text or "\x00" in value_text
        ):
            continue
        handler.send_header(
            name_text.replace("\r", "").replace("\n", ""),
            value_text.replace("\r", "").replace("\n", ""),
        )
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def serve_lan_nvr_media(
    handler: Any,
    subpath: str,
    *,
    unix_connection_cls: Any = UnixConnection,
) -> None:
    """Stream NVR media segments over the LAN direct listener."""
    handler.close_connection = True
    if handler.command not in ("GET", "HEAD"):
        handler.send_error(405)
        return
    session = handler._verify_session()
    if not session or session["channel"] != "lan_direct" or handler._has_conflicting_client_identity():
        handler.send_error(403)
        return
    if (
        not isinstance(subpath, str)
        or not subpath.startswith("/media/")
        or "\\" in subpath
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in subpath)
        or any(
            not seg or seg in (".", "..") or not re.fullmatch(r"[A-Za-z0-9._%+-]+", seg)
            for seg in subpath[1:].split("/")
        )
    ):
        handler.send_error(400, "Invalid media request")
        return
    owner = handler.hub_server.user_id
    installer = handler.hub_server.installer
    _, token, error = _load_bridged_app_runtime(
        "nvr", owner, installer.state_dir, {}, proxy_token=handler.hub_server.cgi_proxy_token,
        nas_root=installer.root, lan_market_prefix="",
    )
    if error or not token:
        handler.send_error(403)
        return
    headers = {"X-Xiaomi-Authenticated-User": owner, "X-Xiaomi-LAN-Proxy-Token": token}
    raw_query = urlparse(handler.path).query
    safe_pairs = [
        (k, v)
        for k, v in parse_qsl(raw_query, keep_blank_values=True)
        if k in NVR_MEDIA_QUERY_KEYS and not any(ord(ch) < 32 or ord(ch) == 127 for ch in v)
    ]
    safe_query = urlencode(safe_pairs)
    target_path = "/apps/nvr" + subpath + (f"?{safe_query}" if safe_query else "")
    conn = unix_connection_cls("localhost", timeout=300, socket_path=MANAGED_APP_BRIDGES["nvr"][1])
    relay_nvr_media(handler, conn, target_path, headers)


def serve_webapp_shell(
    handler: Any,
    base_prefix: str,
    req_path: str,
    *,
    web_dir: Path = DEFAULT_WEB_DIR,
) -> None:
    """Serve the native-projection thin shell page and status endpoints for custom Web Apps."""
    handler.close_connection = True
    if not handler._is_trusted_client() or handler._has_conflicting_client_identity():
        handler._send_json(
            HTTPStatus.FORBIDDEN,
            {"ok": False, "errorCode": "FORBIDDEN", "error": "仅受信任原生入口可访问薄壳页"},
        )
        return
    match = re.fullmatch(r"/web-apps/(xmhubweb[0-9]+)/shell(/.*)?", req_path)
    store = handler.hub_server.web_app_store
    if not match or store is None:
        handler._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
        return
    key = match[1]
    subpath = match[2] or "/"
    card = store.get_app(key)
    if card is None or card.get("pinned") is not True:
        handler._send_json(
            HTTPStatus.NOT_FOUND,
            {"ok": False, "errorCode": "WEB_APP_NOT_PROJECTED", "error": "自定义 Web 卡片未启用原生投影"},
        )
        return

    shell_prefix = f"{base_prefix}/web-apps/{key}/shell"
    cookie_hdr: str | None = None
    if card["openMode"] != "redirect":
        tok, max_age = store.mint_cookie_token(handler.hub_server.user_id, card)
        cookie_hdr = (
            f"{WEB_APP_COOKIE_PREFIX}{card['id']}={tok}; "
            f"Path={shell_prefix}/app/; HttpOnly; Secure; SameSite=None; Partitioned; Max-Age={max_age}"
        )

    if subpath in ("/", "/index.html"):
        shell_html_path = web_dir / "webapp-shell.html"
        if not shell_html_path.is_file():
            handler._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "webapp-shell missing"})
            return
        html_body = shell_html_path.read_text(encoding="utf-8")
        html_body = html_body.replace("__WEBAPP_KEY__", key).replace(
            "__WEBAPP_TITLE__", html_lib.escape(str(card["name"]), quote=True)
        )
        extra = {"Set-Cookie": cookie_hdr} if cookie_hdr else None
        frame_src = "'none'" if card["openMode"] == "redirect" else "'self'"
        csp = (
            "default-src 'self'; img-src 'self' data:; style-src 'self'; "
            f"script-src 'self'; connect-src 'self'; frame-src {frame_src}; "
            "base-uri 'none'; form-action 'self'"
        )
        handler._send_bytes(
            HTTPStatus.OK,
            html_body.encode("utf-8"),
            "text/html; charset=utf-8",
            extra,
            csp=csp,
        )
        return

    if subpath == "/shell-status":
        public_app = store.serialize_public_app(card, handler.hub_server.uid_num)
        probe_res: dict[str, Any]
        if card["openMode"] == "redirect":
            probe_res = {"reachable": True}
        else:
            try:
                probe_res = probe_loopback_target(
                    scheme=card["target"]["scheme"],
                    port=int(card["target"]["port"]),
                    entry_path=str(card["target"]["entryPath"]),
                    tls_insecure=bool(card["target"].get("tlsInsecure", False)),
                    reserved_ports=store.reserved_ports(),
                    timeout_sec=2.0,
                )
            except Exception as exc:
                probe_res = {"reachable": False, "errorCode": "PROBE_ERROR", "error": type(exc).__name__}
        extra = {"Set-Cookie": cookie_hdr} if cookie_hdr else None
        handler._send_json(
            HTTPStatus.OK,
            {
                "ok": True,
                "app": public_app,
                "reachable": bool(probe_res.get("reachable")),
                "statusCode": probe_res.get("statusCode"),
                "probeErrorCode": probe_res.get("errorCode"),
                "probeError": probe_res.get("error"),
            },
            extra,
        )
        return

    if subpath == "/icon.png":
        icon_bytes = store.read_icon_bytes(key)
        if icon_bytes is not None:
            handler._send_bytes(HTTPStatus.OK, icon_bytes, "image/png")
            return
        handler._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
        return

    if subpath in ("/webapp-shell.js", "/webapp-shell.css", "/theme-init.js", "/styles.css"):
        target = handler._resolve_static(web_dir, subpath)
        if target is not None:
            mime = "application/javascript; charset=utf-8" if subpath.endswith(".js") else "text/css; charset=utf-8"
            handler._send_bytes(HTTPStatus.OK, target.read_bytes(), mime)
            return

    handler._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})


def serve_lan_webapp_proxy(handler: Any, base_prefix: str, req_path: str) -> None:
    """Reverse-proxy HTTP and WebSocket traffic for custom Web Apps over the LAN panel."""
    handler.close_connection = True
    srv = handler.hub_server
    proxy = getattr(srv, "webapp_proxy", None)
    store = getattr(srv, "web_app_store", None)
    if srv.health_only or proxy is None or store is None:
        if handler.command in ("POST", "PUT", "PATCH", "DELETE"):
            handler._drain_small_request_body()
        handler._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "errorCode": "WEB_APP_NOT_AVAILABLE"})
        return

    session = handler._verify_session()
    if not session or session.get("channel") != "lan_direct" or handler._has_conflicting_client_identity():
        if handler.command in ("POST", "PUT", "PATCH", "DELETE"):
            handler._drain_small_request_body()
        handler._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "errorCode": "LAN_SESSION_REQUIRED"})
        return

    is_ws = handler.headers.get("Upgrade", "").strip().lower() == "websocket"
    if (handler.command in ("POST", "PUT", "PATCH", "DELETE") or is_ws) and not handler._check_same_origin_headers():
        handler._drain_small_request_body()
        handler._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "errorCode": "CROSS_ORIGIN_DENIED"})
        return

    match = re.fullmatch(r"/web-apps/(xmhubweb[0-9]+)/app(/.*)?", req_path)
    if not match:
        if handler.command in ("POST", "PUT", "PATCH", "DELETE"):
            handler._drain_small_request_body()
        handler._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "errorCode": "WEB_APP_NOT_FOUND"})
        return
    key = match[1]
    rest_path = match[2] or ""
    card = store.get_app(key)
    if card is None or card["openMode"] == "redirect":
        if handler.command in ("POST", "PUT", "PATCH", "DELETE"):
            handler._drain_small_request_body()
        handler._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "errorCode": "WEB_APP_NOT_AVAILABLE"})
        return

    if any(ord(c) < 32 or ord(c) == 127 for c in handler.path) or "\\" in handler.path:
        handler._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "errorCode": "INVALID_URL"})
        return
    try:
        parsed = urlsplit(handler.path)
    except ValueError:
        handler._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "errorCode": "INVALID_URL"})
        return
    if parsed.scheme or parsed.netloc:
        handler._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "errorCode": "INVALID_URL"})
        return

    te_vals = [v.strip().lower() for v in handler._header_values("Transfer-Encoding") if v.strip()]
    cl_vals = [v.strip() for v in handler._header_values("Content-Length") if v.strip()]
    if te_vals and cl_vals:
        handler._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "errorCode": "INVALID_REQUEST"})
        return
    if te_vals and te_vals != ["chunked"]:
        handler._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "errorCode": "INVALID_REQUEST"})
        return
    req_len: int | None = None
    if cl_vals:
        if len(set(cl_vals)) > 1 or not cl_vals[0].isascii() or not cl_vals[0].isdigit():
            handler._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "errorCode": "INVALID_REQUEST"})
            return
        req_len = int(cl_vals[0])

    proxy_sock: socket.socket | None = None
    try:
        if proxy.socket_path is not None:
            proxy_sock = socket.socket(getattr(socket, "AF_UNIX"), socket.SOCK_STREAM)
            proxy_sock.settimeout(30.0)
            proxy_sock.connect(str(proxy.socket_path))
        elif proxy.bound_port is not None:
            proxy_sock = socket.create_connection(("127.0.0.1", int(proxy.bound_port)), timeout=30.0)
        else:
            raise OSError("Proxy endpoint unavailable")
    except OSError:
        if proxy_sock is not None:
            proxy_sock.close()
        handler._send_json(HTTPStatus.BAD_GATEWAY, {"ok": False, "errorCode": "PROXY_UNAVAILABLE"})
        return

    is_ws = (handler.headers.get("Upgrade") or "").strip().lower() == "websocket"
    upstream_target = f"/web-apps/{key}/app{rest_path}" + (f"?{parsed.query}" if parsed.query else "")
    public_app_prefix = f"{base_prefix}/web-apps/{key}/app"

    fwd_headers: list[tuple[str, str]] = []
    for k, v in handler.headers.items():
        kl = k.lower()
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in k) or any(ord(ch) < 32 or ord(ch) == 127 for ch in v):
            continue
        if kl.startswith("x-xiaomi-") or kl in (
            "x-xmhub-lan-proxy-token",
            "x-xmhub-public-prefix",
            "x-xmhub-webapp-hop",
            "x-hub-session",
            "x-csrf-token",
            "connection",
            "content-length",
            "transfer-encoding",
            "proxy-connection",
        ):
            continue
        fwd_headers.append((k, v))

    fwd_headers.append(("X-Xmhub-Lan-Proxy-Token", srv.lan_internal_proxy_token))
    fwd_headers.append(("X-Xmhub-Public-Prefix", public_app_prefix))
    fwd_headers.append(("X-Forwarded-Proto", "https" if srv.ssl_context is not None else "http"))
    if is_ws:
        fwd_headers.append(("Connection", "Upgrade"))
    else:
        fwd_headers.append(("Connection", "close"))
        if te_vals:
            fwd_headers.append(("Transfer-Encoding", "chunked"))
        elif req_len is not None:
            fwd_headers.append(("Content-Length", str(req_len)))

    try:
        head_bytes = (
            f"{handler.command} {upstream_target} HTTP/1.1\r\n"
            + "\r\n".join(f"{k}: {v}" for k, v in fwd_headers)
            + "\r\n\r\n"
        ).encode("latin-1")
        proxy_sock.sendall(head_bytes)

        if not is_ws:
            if te_vals:
                while True:
                    size_line = handler.rfile.readline(4096)
                    if not size_line:
                        raise OSError("Incomplete chunked request")
                    proxy_sock.sendall(size_line)
                    chunk_sz = int(size_line.split(b";", 1)[0].strip(), 16)
                    if chunk_sz == 0:
                        while True:
                            tr = handler.rfile.readline(4096)
                            proxy_sock.sendall(tr)
                            if tr in (b"\r\n", b"\n", b""):
                                break
                        break
                    rem = chunk_sz + 2
                    while rem > 0:
                        buf = handler.rfile.read(min(65536, rem))
                        if not buf:
                            raise OSError("Incomplete chunked body")
                        proxy_sock.sendall(buf)
                        rem -= len(buf)
            elif req_len and req_len > 0:
                rem = req_len
                while rem > 0:
                    buf = handler.rfile.read(min(65536, rem))
                    if not buf:
                        raise OSError("Incomplete request body")
                    proxy_sock.sendall(buf)
                    rem -= len(buf)

            while True:
                chunk = proxy_sock.recv(65536)
                if not chunk:
                    break
                handler.wfile.write(chunk)
                handler.wfile.flush()
            return

        # WebSocket 101 handling over LAN preview tunnel
        resp_buf = bytearray()
        while b"\r\n\r\n" not in resp_buf and len(resp_buf) < 65536:
            part = proxy_sock.recv(4096)
            if not part:
                break
            resp_buf.extend(part)
        sep_idx = resp_buf.find(b"\r\n\r\n")
        if sep_idx < 0:
            handler._send_json(HTTPStatus.BAD_GATEWAY, {"ok": False, "errorCode": "BAD_GATEWAY"})
            return
        head_part = bytes(resp_buf[: sep_idx + 4])
        tail_part = bytes(resp_buf[sep_idx + 4 :])
        handler.wfile.write(head_part)
        if tail_part:
            handler.wfile.write(tail_part)
        handler.wfile.flush()

        status_line = head_part.split(b"\r\n", 1)[0]
        if not status_line.startswith(b"HTTP/1.1 101"):
            while True:
                extra = proxy_sock.recv(65536)
                if not extra:
                    break
                handler.wfile.write(extra)
                handler.wfile.flush()
            return

        client_conn = handler.connection
        orig_timeout = client_conn.gettimeout()
        client_conn.setblocking(False)
        try:
            buffered_req = handler.rfile.read1(65536)
        except (BlockingIOError, ssl.SSLWantReadError):
            buffered_req = b""
        finally:
            client_conn.settimeout(orig_timeout)
        if buffered_req:
            proxy_sock.sendall(buffered_req)

        def _c2p() -> None:
            try:
                while True:
                    if not isinstance(client_conn, ssl.SSLSocket) or not client_conn.pending():
                        select.select([client_conn], [], [])
                    data = handler.rfile.read1(65536)
                    if not data:
                        break
                    proxy_sock.sendall(data)
            except (ValueError, OSError):
                pass
            finally:
                try:
                    proxy_sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

        up_t = threading.Thread(target=_c2p, daemon=True, name="lan-webapp-ws-up")
        up_t.start()
        try:
            while True:
                down = proxy_sock.recv(65536)
                if not down:
                    break
                handler.wfile.write(down)
                handler.wfile.flush()
        finally:
            try:
                client_conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            up_t.join(timeout=2.0)
    except (OSError, ValueError):
        pass
    finally:
        try:
            proxy_sock.close()
        except OSError:
            pass

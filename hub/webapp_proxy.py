"""Stdlib asyncio Unix-socket & loopback HTTP/1.1 + WebSocket reverse proxy for custom Web apps."""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import logging
import os
import ssl
import threading
import urllib.parse
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from . import log_utils
from .native_entry import _extract_cookie_value, _norm_uid
from .security import prepare_unix_socket_path, resolve_socket_gid
from .web_apps import (
    WEB_APP_COOKIE_PREFIX as WEB_APP_COOKIE_PREFIX,
    WebAppStore,
    _build_loopback_ssl_context,
    _has_control_chars,
)
from .webapp_proxy_rewrite import (
    HEADER_READ_TIMEOUT_SEC as HEADER_READ_TIMEOUT_SEC,
    MAX_CONCURRENT_PROXY_CONNS as MAX_CONCURRENT_PROXY_CONNS,
    MAX_HEADER_BLOCK_BYTES as MAX_HEADER_BLOCK_BYTES,
    MAX_REWRITE_GZIP_BYTES as MAX_REWRITE_GZIP_BYTES,
    MAX_REWRITE_HTML_BYTES as MAX_REWRITE_HTML_BYTES,
    PROXY_CHUNK_BYTES as PROXY_CHUNK_BYTES,
    UPSTREAM_CONNECT_TIMEOUT_SEC as UPSTREAM_CONNECT_TIMEOUT_SEC,
    _ALLOWED_METHODS as _ALLOWED_METHODS,
    _HOP_BY_HOP_HEADERS as _HOP_BY_HOP_HEADERS,
    _LAN_APP_ROUTE_RE as _LAN_APP_ROUTE_RE,
    _NATIVE_APP_ROUTE_RE as _NATIVE_APP_ROUTE_RE,
    _SAFE_PUBLIC_PREFIX_RE as _SAFE_PUBLIC_PREFIX_RE,
    _STRIP_DOWNSTREAM_HEADERS as _STRIP_DOWNSTREAM_HEADERS,
    _STRIP_UPSTREAM_HEADERS as _STRIP_UPSTREAM_HEADERS,
    _WS_GUID as _WS_GUID,
    _extract_host_without_port as _extract_host_without_port,
    _filter_upstream_cookies as _filter_upstream_cookies,
    _is_gateway_cookie as _is_gateway_cookie,
    _rewrite_location_header as _rewrite_location_header,
    _rewrite_upstream_set_cookie as _rewrite_upstream_set_cookie,
    _status_reason as _status_reason,
    _strip_csp_frame_ancestors as _strip_csp_frame_ancestors,
    chunk_length as _chunk_length_fn,
    pump_chunked_stream as _pump_chunked_stream_fn,
    pump_fixed_length as _pump_fixed_length_fn,
    rewrite_html_base_href as rewrite_html_base_href,
    stream_or_rewrite_html as _stream_or_rewrite_html_fn,
    stream_passthrough as _stream_passthrough_fn,
    tunnel_websocket as _tunnel_websocket_fn,
    write_response_head as _write_response_head_fn,
)


class WebAppProxyServer:
    """Bounded stdlib asyncio reverse proxy server for custom Docker / loopback Web apps."""

    def __init__(
        self,
        *,
        store: WebAppStore,
        owner_uid: str,
        allowed_users: set[str] | None = None,
        socket_path: Path | None = None,
        tcp_bind: tuple[str, int] | None = None,
        socket_group: str | int | None = None,
        lan_internal_token: str = "",
        max_connections: int = MAX_CONCURRENT_PROXY_CONNS,
        logger: logging.Logger | None = None,
    ) -> None:
        if socket_path is None and tcp_bind is None:
            raise ValueError("Either socket_path or tcp_bind must be provided")
        self.store = store
        self.owner_uid = _norm_uid(owner_uid) or "u10001"
        self.allowed_users = {_norm_uid(u) for u in (allowed_users or {self.owner_uid})}
        self.socket_path = Path(socket_path) if socket_path is not None else None
        self.tcp_bind = tcp_bind
        self.socket_group = socket_group
        self.lan_internal_token = lan_internal_token
        self.max_connections = max(1, int(max_connections))
        self.logger = logger

        self.bound_port: int | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._server: asyncio.AbstractServer | None = None
        self._thread: threading.Thread | None = None
        self._ready_evt = threading.Event()
        self._startup_err: BaseException | None = None
        self._stop_lock = threading.Lock()
        self._stopped = False
        self._active_connections = 0
        self._client_tasks: set[asyncio.Task[Any]] = set()

    def start(self, timeout: float = 5.0) -> None:
        if self._thread is not None:
            return
        self._ready_evt.clear()
        self._startup_err = None
        self._stopped = False
        self._thread = threading.Thread(target=self._run_loop, name="hub-webapp-proxy", daemon=True)
        self._thread.start()
        if not self._ready_evt.wait(timeout=timeout):
            raise TimeoutError("Timed out starting WebAppProxyServer")
        if self._startup_err is not None:
            raise self._startup_err

    def stop(self) -> None:
        with self._stop_lock:
            if self._stopped:
                return
            self._stopped = True
            loop = self._loop
            thread = self._thread
            if loop is not None and loop.is_running():
                fut = asyncio.run_coroutine_threadsafe(self._async_shutdown(), loop)
                try:
                    fut.result(timeout=3.0)
                except Exception:
                    pass
                finally:
                    try:
                        loop.call_soon_threadsafe(loop.stop)
                    except RuntimeError:
                        pass
            if thread is not None and thread.is_alive() and thread is not threading.current_thread():
                thread.join(timeout=3.0)
            if self.socket_path is not None:
                try:
                    if self.socket_path.is_socket():
                        self.socket_path.unlink(missing_ok=True)
                except OSError:
                    pass

    async def _async_shutdown(self) -> None:
        if self._server is not None:
            self._server.close()
        tasks = list(self._client_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._server is not None:
            try:
                await asyncio.wait_for(self._server.wait_closed(), timeout=1.5)
            except Exception:
                pass
        # stop() stops the loop after this coroutine's Future completes.

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(self._bind_server())
        except BaseException as exc:
            self._startup_err = exc
            self._ready_evt.set()
            loop.close()
            return
        self._ready_evt.set()
        try:
            loop.run_forever()
        finally:
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.close()

    async def _bind_server(self) -> None:
        def on_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            task = asyncio.create_task(self._handle_client_wrapper(reader, writer))
            self._client_tasks.add(task)
            task.add_done_callback(self._client_tasks.discard)

        if self.socket_path is not None:
            gid = resolve_socket_gid(self.socket_group)
            prepare_unix_socket_path(self.socket_path, socket_group=self.socket_group)
            is_private = isinstance(self.socket_group, str) and not self.socket_group.strip()
            sock_mode = 0o600 if is_private else 0o660
            old_umask = os.umask(0o177)
            try:
                srv = await asyncio.start_unix_server(
                    on_client,
                    path=str(self.socket_path),
                    backlog=128,
                    limit=PROXY_CHUNK_BYTES,
                )
            finally:
                os.umask(old_umask)
            if gid is not None and hasattr(os, "chown"):
                os.chown(self.socket_path, -1, gid)
            try:
                os.chmod(self.socket_path, sock_mode)
            except OSError:
                pass
            self._server = srv
        else:
            host, port = self.tcp_bind or ("127.0.0.1", 0)
            srv = await asyncio.start_server(
                on_client,
                host=host,
                port=port,
                backlog=128,
                limit=PROXY_CHUNK_BYTES,
            )
            sockets = srv.sockets or []
            if sockets:
                self.bound_port = int(sockets[0].getsockname()[1])
            self._server = srv

    async def _handle_client_wrapper(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        if self._active_connections >= self.max_connections:
            try:
                await self._send_simple_response(
                    writer,
                    503,
                    b'{"ok":false,"errorCode":"PROXY_BUSY","error":"WebApp proxy connection limit reached"}',
                    content_type="application/json; charset=utf-8",
                )
            finally:
                await self._close_writer(writer)
            return

        self._active_connections += 1
        try:
            await self._handle_client(reader, writer)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        finally:
            self._active_connections -= 1
            await self._close_writer(writer)

    @staticmethod
    async def _close_writer(writer: asyncio.StreamWriter) -> None:
        try:
            if not writer.is_closing():
                writer.close()
                await asyncio.wait_for(writer.wait_closed(), timeout=1.0)
        except Exception:
            pass

    @staticmethod
    async def _send_simple_response(
        writer: asyncio.StreamWriter,
        status: int,
        body: bytes,
        *,
        content_type: str = "text/plain; charset=utf-8",
        extra_headers: list[tuple[str, str]] | None = None,
    ) -> None:
        lines = [
            f"HTTP/1.1 {status} {_status_reason(status)}",
            f"Content-Type: {content_type}",
            f"Content-Length: {len(body)}",
            "Cache-Control: no-store",
            "Connection: close",
        ]
        if extra_headers:
            for k, v in extra_headers:
                if not _has_control_chars(k) and not _has_control_chars(v):
                    lines.append(f"{k}: {v}")
        raw = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body
        writer.write(raw)
        await writer.drain()

    @staticmethod
    async def _read_http_head(reader: asyncio.StreamReader) -> tuple[str, list[tuple[str, str]]] | None:
        try:
            raw_head = await asyncio.wait_for(
                reader.readuntil(b"\r\n\r\n"),
                timeout=HEADER_READ_TIMEOUT_SEC,
            )
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError, OSError):
            return None
        if len(raw_head) > MAX_HEADER_BLOCK_BYTES:
            return None
        text = raw_head[:-4].decode("latin-1")
        lines = text.split("\r\n")
        if not lines or not lines[0].strip():
            return None
        req_line = lines[0]
        if _has_control_chars(req_line):
            return None
        headers: list[tuple[str, str]] = []
        for line in lines[1:]:
            if not line or ":" not in line:
                return None
            name, val = line.split(":", 1)
            name = name.strip()
            val = val.strip()
            if not name or _has_control_chars(name) or _has_control_chars(val):
                return None
            headers.append((name, val))
        return req_line, headers

    async def _handle_client(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        parsed_head = await self._read_http_head(client_reader)
        if parsed_head is None:
            await self._send_simple_response(client_writer, 400, b"Bad request")
            return
        req_line, req_headers = parsed_head
        parts = req_line.split(" ")
        if len(parts) != 3 or not parts[2].startswith("HTTP/1."):
            await self._send_simple_response(client_writer, 400, b"Bad request line")
            return
        method, raw_target, _http_ver = parts
        if method not in _ALLOWED_METHODS:
            await self._send_simple_response(client_writer, 405, b"Method not allowed")
            return
        if not raw_target.startswith("/") or raw_target.startswith("//") or "\\" in raw_target:
            await self._send_simple_response(client_writer, 400, b"Invalid request target")
            return
        try:
            split_target = urllib.parse.urlsplit(raw_target)
        except ValueError:
            await self._send_simple_response(client_writer, 400, b"Invalid request target")
            return
        req_path = split_target.path
        req_query = split_target.query

        header_map: dict[str, list[str]] = {}
        for k, v in req_headers:
            header_map.setdefault(k.lower(), []).append(v)

        # Reject ambiguous Transfer-Encoding + Content-Length or multiple distinct Content-Length headers.
        has_te = bool(header_map.get("transfer-encoding"))
        cl_vals = header_map.get("content-length", [])
        if has_te and cl_vals:
            await self._send_simple_response(client_writer, 400, b"Conflicting Content-Length and Transfer-Encoding")
            return
        if has_te:
            te_vals = [v.strip().lower() for v in header_map.get("transfer-encoding", []) if v.strip()]
            if te_vals != ["chunked"]:
                await self._send_simple_response(client_writer, 400, b"Unsupported Transfer-Encoding")
                return
        req_content_length: int | None = None
        if cl_vals:
            if len({v.strip() for v in cl_vals}) > 1:
                await self._send_simple_response(client_writer, 400, b"Conflicting Content-Length headers")
                return
            raw_cl = cl_vals[0].strip()
            if not raw_cl.isascii() or not raw_cl.isdigit():
                await self._send_simple_response(client_writer, 400, b"Invalid Content-Length")
                return
            req_content_length = int(raw_cl)

        # Route classification (native /plugin/<uid>/<key>/app vs LAN internal preview /web-apps/<key>/app).
        native_m = _NATIVE_APP_ROUTE_RE.fullmatch(req_path)
        lan_m = _LAN_APP_ROUTE_RE.fullmatch(req_path) if native_m is None else None
        if native_m is None and lan_m is None:
            await self._send_simple_response(client_writer, 404, b"Not found")
            return

        # Anti-loop check (detect upstream calling back into proxy).
        if header_map.get("x-xmhub-webapp-hop"):
            await self._send_simple_response(client_writer, 508, b"Loop detected")
            return

        is_native = native_m is not None
        renew_cookie_hdr: str | None = None
        if native_m is not None:
            public_app_prefix = native_m.group(1)
            matched_uid = native_m.group(2)
            key = native_m.group(3)
            rest_path = native_m.group(4) or ""
            if _norm_uid(matched_uid) != self.owner_uid:
                await self._send_simple_response(
                    client_writer,
                    403,
                    b'{"ok":false,"errorCode":"FORBIDDEN"}',
                    content_type="application/json; charset=utf-8",
                )
                return

            cookie_name = f"{WEB_APP_COOKIE_PREFIX}{key.removeprefix('xmhubweb')}"
            combined_cookie = "; ".join(header_map.get("cookie", []))
            cookie_val = _extract_cookie_value(combined_cookie, cookie_name)
            card, needs_renew = self.store.verify_cookie_token(
                cookie_val,
                expected_key=key,
                expected_owner_u=self.owner_uid,
                require_pinned=True,
            )
            if card is None:
                sec_dest = (header_map.get("sec-fetch-dest") or [""])[0].lower()
                accept_hdr = (header_map.get("accept") or [""])[0].lower()
                is_ws = bool(header_map.get("upgrade"))
                if method == "GET" and not is_ws and (sec_dest == "document" or "text/html" in accept_hdr):
                    shell_url = f"/plugin/{matched_uid}/{key}/index.html#/"
                    await self._send_simple_response(
                        client_writer,
                        302,
                        b"",
                        extra_headers=[("Location", shell_url)],
                    )
                else:
                    await self._send_simple_response(
                        client_writer,
                        403,
                        b'{"ok":false,"errorCode":"WEBAPP_AUTH_REQUIRED","error":"WebApp proxy session missing or expired"}',
                        content_type="application/json; charset=utf-8",
                    )
                return
            if needs_renew:
                new_tok, max_age = self.store.mint_cookie_token(self.owner_uid, card)
                renew_cookie_hdr = (
                    f"{cookie_name}={new_tok}; Path={public_app_prefix}/; "
                    f"HttpOnly; Secure; SameSite=None; Partitioned; Max-Age={max_age}"
                )
        else:
            assert lan_m is not None
            public_app_prefix = lan_m.group(1)
            key = lan_m.group(2)
            rest_path = lan_m.group(3) or ""
            provided_tok = (header_map.get("x-xmhub-lan-proxy-token") or [""])[0].strip()
            if not self.lan_internal_token or not hmac.compare_digest(provided_tok, self.lan_internal_token):
                await self._send_simple_response(
                    client_writer,
                    403,
                    b'{"ok":false,"errorCode":"WEBAPP_AUTH_REQUIRED"}',
                    content_type="application/json; charset=utf-8",
                )
                return
            custom_prefix = (header_map.get("x-xmhub-public-prefix") or [""])[0].strip()
            if custom_prefix and _SAFE_PUBLIC_PREFIX_RE.fullmatch(custom_prefix):
                public_app_prefix = custom_prefix
            card = self.store.get_app(key)
            if card is None or card["openMode"] == "redirect":
                await self._send_simple_response(
                    client_writer,
                    404,
                    b'{"ok":false,"errorCode":"WEB_APP_NOT_AVAILABLE"}',
                    content_type="application/json; charset=utf-8",
                )
                return

        if rest_path == "":
            loc = f"{public_app_prefix}/" + (f"?{req_query}" if req_query else "")
            extra = [("Location", loc)]
            if renew_cookie_hdr:
                extra.append(("Set-Cookie", renew_cookie_hdr))
            await self._send_simple_response(client_writer, 302, b"", extra_headers=extra)
            return

        # Re-check reserved port before opening loopback connection.
        target = card["target"]
        target_port = int(target["port"])
        if target_port in self.store.reserved_ports():
            await self._send_simple_response(client_writer, 502, b"Target port is reserved")
            return

        upstream_scheme = str(target["scheme"])
        tls_insecure = bool(target.get("tlsInsecure", False))
        upstream_path = rest_path + (f"?{req_query}" if req_query else "")
        client_host = (header_map.get("host") or [f"127.0.0.1:{target_port}"])[0]
        fwd_proto = (header_map.get("x-forwarded-proto") or [""])[0].lower()
        is_https = is_native or fwd_proto == "https"

        # Validate WebSocket upgrade if requested.
        raw_upgrade = (header_map.get("upgrade") or [""])[0].strip().lower()
        ws_expected_accept: str | None = None
        if raw_upgrade:
            ws_key = (header_map.get("sec-websocket-key") or [""])[0].strip()
            try:
                valid_ws_key = len(base64.b64decode(ws_key, validate=True)) == 16
            except (ValueError, binascii.Error):
                valid_ws_key = False
            conn_tokens = {
                tok.strip().lower()
                for item in header_map.get("connection", [])
                for tok in item.split(",")
                if tok.strip()
            }
            ws_ver = (header_map.get("sec-websocket-version") or [""])[0].strip()
            if method != "GET" or raw_upgrade != "websocket" or not valid_ws_key or ws_ver != "13" or "upgrade" not in conn_tokens:
                await self._send_simple_response(client_writer, 400, b"Invalid WebSocket handshake")
                return
            ws_expected_accept = base64.b64encode(
                hashlib.sha1((ws_key + _WS_GUID).encode("ascii")).digest()
            ).decode("ascii")

        # Open loopback connection strictly to literal 127.0.0.1:<target_port>.
        ssl_ctx: ssl.SSLContext | None = (
            _build_loopback_ssl_context(tls_insecure) if upstream_scheme == "https" else None
        )
        try:
            upstream_reader, upstream_writer = await asyncio.wait_for(
                asyncio.open_connection(
                    "127.0.0.1",
                    target_port,
                    ssl=ssl_ctx,
                    server_hostname="127.0.0.1" if ssl_ctx is not None else None,
                    limit=PROXY_CHUNK_BYTES,
                ),
                timeout=UPSTREAM_CONNECT_TIMEOUT_SEC,
            )
        except Exception as exc:
            log_utils.log_event(self.logger, logging.WARNING, "webapp_upstream_connect_failed",
                                card=key, exc_type=type(exc).__name__)
            await self._send_simple_response(
                client_writer,
                502,
                b'{"ok":false,"errorCode":"WEBAPP_UPSTREAM_UNAVAILABLE","error":"Upstream WebApp unreachable"}',
                content_type="application/json; charset=utf-8",
            )
            return

        try:
            await self._relay_exchange(
                client_reader=client_reader,
                client_writer=client_writer,
                upstream_reader=upstream_reader,
                upstream_writer=upstream_writer,
                method=method,
                upstream_path=upstream_path,
                req_headers=req_headers,
                header_map=header_map,
                req_content_length=req_content_length,
                has_te=has_te,
                card=card,
                public_app_prefix=public_app_prefix,
                client_host=client_host,
                target_port=target_port,
                is_https=is_https,
                ws_expected_accept=ws_expected_accept,
                renew_cookie_hdr=renew_cookie_hdr,
            )
        finally:
            await self._close_writer(upstream_writer)

    async def _relay_exchange(
        self,
        *,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
        upstream_reader: asyncio.StreamReader,
        upstream_writer: asyncio.StreamWriter,
        method: str,
        upstream_path: str,
        req_headers: list[tuple[str, str]],
        header_map: Mapping[str, list[str]],
        req_content_length: int | None,
        has_te: bool,
        card: Mapping[str, Any],
        public_app_prefix: str,
        client_host: str,
        target_port: int,
        is_https: bool,
        ws_expected_accept: str | None,
        renew_cookie_hdr: str | None,
    ) -> None:
        out_headers: list[tuple[str, str]] = []
        seen_host = False
        filtered_cookies: list[str] = []

        expectations = header_map.get("expect") or []
        if expectations and (len(expectations) != 1 or expectations[0].strip().lower() != "100-continue"):
            await self._send_simple_response(client_writer, 417, b"Expectation failed")
            return

        for raw_name, raw_val in req_headers:
            low = raw_name.lower()
            if low.startswith("x-xiaomi-") or low in _STRIP_UPSTREAM_HEADERS:
                continue
            if low == "cookie":
                cleaned_cookie = _filter_upstream_cookies(raw_val)
                if cleaned_cookie:
                    filtered_cookies.append(cleaned_cookie)
                continue
            if low == "accept-encoding" and card["openMode"] == "proxy_rewrite_base":
                continue
            if low == "host":
                seen_host = True
            if low in ("content-length", "transfer-encoding", "expect"):
                continue
            out_headers.append((raw_name, raw_val))

        if not seen_host:
            out_headers.append(("Host", client_host))
        if filtered_cookies:
            out_headers.append(("Cookie", "; ".join(filtered_cookies)))
        out_headers.append(("X-Xmhub-Webapp-Hop", "1"))
        out_headers.append(("X-Forwarded-Host", client_host))
        out_headers.append(("X-Forwarded-Proto", "https" if is_https else "http"))
        if card.get("sendForwardedPrefix"):
            out_headers.append(("X-Forwarded-Prefix", public_app_prefix))
        if card["openMode"] == "proxy_rewrite_base":
            out_headers.append(("Accept-Encoding", "gzip, identity"))

        if ws_expected_accept is not None:
            ws_key = (header_map.get("sec-websocket-key") or [""])[0].strip()
            out_headers.extend([
                ("Upgrade", "websocket"),
                ("Connection", "Upgrade"),
                ("Sec-WebSocket-Key", ws_key),
                ("Sec-WebSocket-Version", "13"),
            ])
        else:
            out_headers.append(("Connection", "close"))
            if has_te:
                out_headers.append(("Transfer-Encoding", "chunked"))
            elif req_content_length is not None:
                out_headers.append(("Content-Length", str(req_content_length)))

        req_head_bytes = (
            f"{method} {upstream_path} HTTP/1.1\r\n"
            + "\r\n".join(f"{k}: {v}" for k, v in out_headers)
            + "\r\n\r\n"
        ).encode("latin-1")
        upstream_writer.write(req_head_bytes)
        await upstream_writer.drain()

        if expectations and (has_te or req_content_length):
            client_writer.write(b"HTTP/1.1 100 Continue\r\n\r\n")
            await client_writer.drain()

        # Stream request body (if any) without buffering.
        if ws_expected_accept is None:
            if has_te:
                await self._pump_chunked_stream(client_reader, upstream_writer)
            elif req_content_length and req_content_length > 0:
                await self._pump_fixed_length(client_reader, upstream_writer, req_content_length)

        # 100 Continue and 103 Early Hints do not replace the final response.
        for _ in range(9):
            resp_head = await self._read_http_head(upstream_reader)
            if resp_head is None:
                await self._send_simple_response(client_writer, 502, b"Invalid upstream response")
                return
            status_line, resp_headers = resp_head
            s_parts = status_line.split(" ", 2)
            if len(s_parts) < 2 or not s_parts[0].startswith("HTTP/1.") or not s_parts[1].isdigit():
                await self._send_simple_response(client_writer, 502, b"Malformed upstream status")
                return
            status_code = int(s_parts[1])
            if status_code == 101 or not 100 <= status_code < 200:
                break
        else:
            await self._send_simple_response(client_writer, 502, b"Too many interim upstream responses")
            return
        reason = s_parts[2] if len(s_parts) > 2 else _status_reason(status_code)

        # WebSocket 101 Switching Protocols
        if status_code == 101:
            up_map = {k.lower(): v for k, v in resp_headers}
            if (
                ws_expected_accept is None
                or up_map.get("upgrade", "").strip().lower() != "websocket"
                or up_map.get("sec-websocket-accept", "").strip() != ws_expected_accept
            ):
                await self._send_simple_response(client_writer, 502, b"Invalid upstream WebSocket handshake")
                return
            ws_out: list[tuple[str, str]] = [
                ("Upgrade", "websocket"),
                ("Connection", "Upgrade"),
                ("Sec-WebSocket-Accept", ws_expected_accept),
            ]
            for k, v in resp_headers:
                if k.lower() == "sec-websocket-protocol" and not _has_control_chars(v):
                    ws_out.append((k, v))
            if renew_cookie_hdr:
                ws_out.append(("Set-Cookie", renew_cookie_hdr))
            head_raw = (
                f"HTTP/1.1 101 {reason}\r\n"
                + "\r\n".join(f"{k}: {v}" for k, v in ws_out)
                + "\r\n\r\n"
            ).encode("latin-1")
            client_writer.write(head_raw)
            await client_writer.drain()
            await self._tunnel_websocket(client_reader, client_writer, upstream_reader, upstream_writer)
            return

        # Rewrite response headers.
        rewritten_headers: list[tuple[str, str]] = []
        resp_ct = ""
        resp_encoding = ""
        resp_cl: int | None = None
        resp_chunked = False

        for k, v in resp_headers:
            kl = k.lower()
            if _has_control_chars(k) or _has_control_chars(v):
                continue
            if kl == "content-length":
                if v.strip().isdigit():
                    resp_cl = int(v.strip())
                continue
            if kl == "transfer-encoding":
                if "chunked" in v.lower():
                    resp_chunked = True
                continue
            if kl in _STRIP_DOWNSTREAM_HEADERS:
                continue
            if kl == "content-type":
                resp_ct = v
                rewritten_headers.append((k, v))
            elif kl == "content-encoding":
                resp_encoding = v.strip().lower()
                rewritten_headers.append((k, v))
            elif kl == "content-security-policy":
                cleaned_csp = _strip_csp_frame_ancestors(v)
                if cleaned_csp:
                    rewritten_headers.append((k, cleaned_csp))
            elif kl == "location" and 300 <= status_code < 400:
                rewritten_headers.append((
                    k,
                    _rewrite_location_header(
                        v,
                        public_app_prefix=public_app_prefix,
                        client_host=client_host,
                        target_port=target_port,
                    ),
                ))
            elif kl == "set-cookie":
                rewritten_cookie = _rewrite_upstream_set_cookie(
                    v, public_app_prefix=public_app_prefix, client_host=client_host, is_https=is_https,
                )
                if rewritten_cookie is not None:
                    rewritten_headers.append((k, rewritten_cookie))
            else:
                rewritten_headers.append((k, v))

        if renew_cookie_hdr:
            rewritten_headers.append(("Set-Cookie", renew_cookie_hdr))

        no_body = method == "HEAD" or (100 <= status_code < 200) or status_code in (204, 304)
        if no_body:
            if resp_cl is not None:
                rewritten_headers.append(("Content-Length", str(resp_cl)))
            rewritten_headers.append(("Connection", "close"))
            await self._write_response_head(client_writer, status_code, reason, rewritten_headers)
            return

        media_type = resp_ct.split(";", 1)[0].strip().lower()
        should_try_rewrite = (
            card["openMode"] == "proxy_rewrite_base"
            and media_type in ("text/html", "application/xhtml+xml")
            and resp_encoding in ("", "identity", "gzip")
            and (resp_cl is None or resp_cl <= MAX_REWRITE_HTML_BYTES)
        )

        if should_try_rewrite:
            await self._stream_or_rewrite_html(
                upstream_reader=upstream_reader,
                client_writer=client_writer,
                status_code=status_code,
                reason=reason,
                rewritten_headers=rewritten_headers,
                resp_cl=resp_cl,
                resp_chunked=resp_chunked,
                resp_encoding=resp_encoding,
                public_app_prefix=public_app_prefix,
            )
            return

        await self._stream_passthrough(
            upstream_reader=upstream_reader,
            client_writer=client_writer,
            status_code=status_code,
            reason=reason,
            rewritten_headers=rewritten_headers,
            resp_cl=resp_cl,
            resp_chunked=resp_chunked,
        )

    _write_response_head = staticmethod(_write_response_head_fn)
    _pump_fixed_length = staticmethod(_pump_fixed_length_fn)
    _chunk_length = staticmethod(_chunk_length_fn)
    _pump_chunked_stream = staticmethod(_pump_chunked_stream_fn)

    async def _stream_passthrough(
        self,
        *,
        upstream_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
        status_code: int,
        reason: str,
        rewritten_headers: list[tuple[str, str]],
        resp_cl: int | None,
        resp_chunked: bool,
    ) -> None:
        await _stream_passthrough_fn(
            upstream_reader=upstream_reader,
            client_writer=client_writer,
            status_code=status_code,
            reason=reason,
            rewritten_headers=rewritten_headers,
            resp_cl=resp_cl,
            resp_chunked=resp_chunked,
        )

    async def _stream_or_rewrite_html(
        self,
        *,
        upstream_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
        status_code: int,
        reason: str,
        rewritten_headers: list[tuple[str, str]],
        resp_cl: int | None,
        resp_chunked: bool,
        resp_encoding: str,
        public_app_prefix: str,
    ) -> None:
        await _stream_or_rewrite_html_fn(
            upstream_reader=upstream_reader,
            client_writer=client_writer,
            status_code=status_code,
            reason=reason,
            rewritten_headers=rewritten_headers,
            resp_cl=resp_cl,
            resp_chunked=resp_chunked,
            resp_encoding=resp_encoding,
            public_app_prefix=public_app_prefix,
        )

    async def _tunnel_websocket(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
        upstream_reader: asyncio.StreamReader,
        upstream_writer: asyncio.StreamWriter,
    ) -> None:
        await _tunnel_websocket_fn(client_reader, client_writer, upstream_reader, upstream_writer)

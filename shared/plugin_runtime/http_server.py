"""Shared Zero-Trust HTTP server and request handler primitives for Hub and first-party plugins."""

from __future__ import annotations

import hashlib
import hmac
import importlib
import json
import logging
import os
import re
import secrets
import socket
import socketserver
import stat
import threading
import time
from collections.abc import Callable
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from shared.plugin_runtime.logging_helpers import (
    configure_service_logger,
    log_event,
    sanitize_route_path,
)

try:
    import grp
except ImportError:  # pragma: no cover - Windows
    grp = None  # type: ignore[assignment]

NON_ADMIN_ROLES = frozenset({"guest", "member", "viewer", "readonly", "user", "subaccount"})
ORIGIN_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*$")
DEFAULT_CSP = (
    "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
    "connect-src 'self'; base-uri 'none'; form-action 'self'"
)

_HTTP_DELIVERY_UNSET = object()
_cached_http_delivery: Any = _HTTP_DELIVERY_UNSET


def _get_http_delivery() -> Any | None:
    global _cached_http_delivery
    if _cached_http_delivery is _HTTP_DELIVERY_UNSET:
        try:
            _cached_http_delivery = importlib.import_module("hub.http_delivery")
        except ImportError:
            _cached_http_delivery = None
    return _cached_http_delivery


def validate_http_header_part(value: str, *, label: str = "header") -> str:
    """Reject CR, LF, and NUL in HTTP header names or values (fail-closed)."""
    text = str(value)
    if "\r" in text or "\n" in text or "\x00" in text:
        raise ValueError(f"Invalid HTTP {label}: control characters prohibited")
    return text.replace("\r", "").replace("\n", "")


def read_stream_with_deadline(
    rfile: Any,
    conn: Any,
    length: int,
    *,
    timeout_sec: float,
) -> bytes:
    """Read up to `length` bytes from `rfile` bounded by a total monotonic deadline."""
    if length <= 0:
        return b""
    has_timeout_api = conn is not None and hasattr(conn, "settimeout")
    prev_timeout = (
        conn.gettimeout() if conn is not None and hasattr(conn, "gettimeout") else None
    )
    deadline = time.monotonic() + float(timeout_sec)
    chunks: list[bytes] = []
    remaining = length
    first_iter = True
    try:
        read_fn = rfile.read1 if callable(getattr(type(rfile), "read1", None)) else rfile.read
        while remaining > 0:
            if has_timeout_api:
                if first_iter:
                    conn.settimeout(float(timeout_sec))
                    first_iter = False
                else:
                    rem_sec = deadline - time.monotonic()
                    if rem_sec <= 0.0:
                        raise TimeoutError("Request body read deadline exceeded")
                    conn.settimeout(max(0.05, rem_sec))
            elif not first_iter and time.monotonic() >= deadline:
                raise TimeoutError("Request body read deadline exceeded")
            else:
                first_iter = False
            chunk = read_fn(remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
            if remaining > 0 and time.monotonic() >= deadline:
                raise TimeoutError("Request body read deadline exceeded")
    finally:
        if has_timeout_api:
            try:
                conn.settimeout(prev_timeout)
            except Exception:
                pass
    return b"".join(chunks)


def extract_cookie_value(raw_cookie: str | None, cookie_name: str) -> str | None:
    if not raw_cookie or not cookie_name:
        return None
    if any((ord(c) < 32 and c != "\t") or ord(c) == 127 for c in raw_cookie):
        return None
    try:
        parsed = SimpleCookie(raw_cookie)
        morsel = parsed.get(cookie_name)
        if morsel is not None:
            val = morsel.value
            if any(ord(c) < 32 or ord(c) == 127 for c in val) or ";" in val:
                return None
            return val
    except CookieError:
        pass
    for segment in raw_cookie.split(";"):
        if "=" not in segment:
            continue
        k, v = segment.split("=", 1)
        if k.strip() != cookie_name:
            continue
        cleaned = v.strip()
        if len(cleaned) >= 2 and cleaned[0] == '"' and cleaned[-1] == '"':
            cleaned = cleaned[1:-1]
        if any(ord(c) < 32 or ord(c) == 127 for c in cleaned) or ";" in cleaned:
            return None
        return cleaned
    return None


def normalize_admin_users(
    admin_users: set[str] | list[str] | tuple[str, ...] | None,
    user_id: str,
) -> set[str]:
    raw_owner = (user_id or "u10001").strip() or "u10001"
    base_uid = raw_owner if raw_owner.startswith("u") else f"u{raw_owner}"
    base_num = base_uid.lstrip("u")
    if admin_users is None:
        return {base_uid, base_num}
    normalized: set[str] = set()
    for raw in admin_users:
        entry = str(raw).strip()
        if not entry:
            continue
        normalized.add(entry)
        if re.fullmatch(r"u?[0-9]+", entry):
            num = entry.lstrip("u")
            normalized.add(f"u{num}")
            normalized.add(num)
    return normalized


def account_in_admin_users(account: str | None, admin_users: set[str]) -> bool:
    cleaned = (account or "").strip()
    if not cleaned:
        return False
    if cleaned in admin_users:
        return True
    if re.fullmatch(r"u?[0-9]+", cleaned):
        num = cleaned.lstrip("u")
        return (f"u{num}" in admin_users) or (num in admin_users)
    return False


def resolve_socket_gid(socket_group: str | int | None) -> int | None:
    if socket_group is None:
        return None
    if isinstance(socket_group, int):
        return socket_group
    group_str = str(socket_group).strip()
    if not group_str:
        return None
    if group_str.isdigit():
        return int(group_str)
    if grp is None:
        raise RuntimeError(f"POSIX group resolution is unavailable for {group_str!r}")
    try:
        return grp.getgrnam(group_str).gr_gid
    except KeyError as exc:
        raise KeyError(f"Unknown socket group: {group_str!r}") from exc


def prepare_unix_socket_path(
    socket_path: str | Path,
    socket_group: str | int | None = None,
    default_dedicated_socket: str | Path | None = None,
    *,
    manage_existing_dir: bool = True,
) -> Path:
    sock_file = Path(socket_path)
    sock_dir = sock_file.parent
    gid = resolve_socket_gid(socket_group)
    is_private_socket = isinstance(socket_group, str) and not socket_group.strip()
    dir_mode = 0o700 if is_private_socket else 0o750

    try:
        st = os.lstat(sock_file)
    except FileNotFoundError:
        st = None
    if st is not None and not stat.S_ISSOCK(st.st_mode):
        raise FileExistsError(f"Refusing to remove existing non-socket path: {sock_file}")

    missing_dirs: list[Path] = []
    curr = sock_dir
    while not curr.exists() and not curr.is_symlink():
        missing_dirs.append(curr)
        if curr.parent == curr:
            break
        curr = curr.parent

    if missing_dirs:
        for new_dir in reversed(missing_dirs):
            new_dir.mkdir(mode=dir_mode, exist_ok=False)
            if gid is not None and hasattr(os, "chown"):
                os.chown(new_dir, -1, gid)
            try:
                os.chmod(new_dir, dir_mode)
            except OSError:
                pass
    else:
        try:
            dir_st = os.lstat(sock_dir)
        except OSError as exc:
            raise NotADirectoryError(f"Socket parent is not a directory: {sock_dir}") from exc
        if stat.S_ISLNK(dir_st.st_mode) or not stat.S_ISDIR(dir_st.st_mode):
            raise NotADirectoryError(f"Socket parent is not a directory: {sock_dir}")
        runtime_dir_env = os.environ.get("RUNTIME_DIRECTORY", "").strip()
        dedicated_dirs: set[Path] = set()
        if default_dedicated_socket is not None:
            dedicated_dirs.add(Path(default_dedicated_socket).parent)
        if runtime_dir_env:
            dedicated_dirs.update(Path(p) for p in runtime_dir_env.split(":") if p)
        if manage_existing_dir and sock_dir in dedicated_dirs:
            if gid is not None and hasattr(os, "chown"):
                os.chown(sock_dir, -1, gid)
            try:
                os.chmod(sock_dir, dir_mode)
            except OSError:
                pass

    if st is not None:
        sock_file.unlink()
    return sock_file


def _split_dn_tokens(dn: str) -> list[str]:
    tokens: list[str] = []
    buf: list[str] = []
    in_quote = False
    escaped = False
    for ch in dn:
        if escaped:
            buf.append("\\")
            buf.append(ch)
            escaped = False
            continue
        if ch == "\\":
            escaped = True
            continue
        if ch == '"':
            in_quote = not in_quote
            buf.append(ch)
            continue
        if not in_quote and ch in (",", "/", ";", "+"):
            tok = "".join(buf).strip()
            if tok:
                tokens.append(tok)
            buf.clear()
            continue
        buf.append(ch)
    if escaped:
        buf.append("\\")
    tok = "".join(buf).strip()
    if tok:
        tokens.append(tok)
    return tokens


def _unescape_dn_value(raw_val: str) -> str:
    val = raw_val.strip()
    if len(val) >= 2 and val.startswith('"') and val.endswith('"'):
        val = val[1:-1].strip()
    out: list[str] = []
    idx = 0
    n = len(val)
    while idx < n:
        ch = val[idx]
        if ch == "\\" and idx + 1 < n:
            nxt = val[idx + 1]
            if idx + 2 < n and nxt in "0123456789abcdefABCDEF" and val[idx + 2] in "0123456789abcdefABCDEF":
                byte_val = int(val[idx + 1 : idx + 3], 16)
                if 0x20 <= byte_val < 0x7F:
                    out.append(chr(byte_val))
                    idx += 3
                    continue
            out.append(nxt)
            idx += 2
            continue
        out.append(ch)
        idx += 1
    return "".join(out).strip()


def is_authorized_admin_dn(
    dn: str,
    user_id: str,
    admin_users: set[str] | None = None,
) -> bool:
    uid_num = user_id[1:] if user_id.startswith("u") else user_id
    if not uid_num:
        return False
    norm_user = user_id if user_id.startswith("u") else f"u{uid_num}"
    if admin_users is not None and not account_in_admin_users(norm_user, admin_users):
        return False
    cns: list[str] = []
    for tok in _split_dn_tokens(dn):
        if "=" not in tok:
            continue
        raw_k, raw_v = tok.split("=", 1)
        attr = raw_k.strip().upper()
        val = _unescape_dn_value(raw_v)
        if attr in ("OU", "ROLE"):
            if val.lower() in NON_ADMIN_ROLES:
                return False
        elif attr == "CN":
            cns.append(val)
    if not cns:
        return False
    valid_exact = {
        norm_user,
        uid_num,
        f"nas.{uid_num}",
        f"nas.{norm_user}",
        f"admin.{uid_num}",
        f"admin.{norm_user}",
    }
    valid_prefixes = (
        f"nas.{uid_num}.",
        f"nas.{norm_user}.",
        f"admin.{uid_num}.",
        f"admin.{norm_user}.",
    )
    return all(cn in valid_exact or cn.startswith(valid_prefixes) for cn in cns)


def reject_overloaded_http_request(server: socketserver.BaseServer, request: Any) -> None:
    """Reject excess concurrent HTTP connections with 503 without spawning a new thread (0-swap RAM guard)."""
    body = (
        b'{"ok":false,"errorCode":"SERVER_BUSY",'
        b'"error":"\xe5\xb9\xb6\xe5\x8f\x91\xe8\xaf\xb7\xe6\xb1\x82\xe6\x95\xb0\xe5\xb7\xb2\xe8\xbe\xbe\xe7\xa1\xac\xe4\xbb\xb6\xe4\xbf\x9d\xe6\x8a\xa4\xe4\xb8\x8a\xe9\x99\x90\xef\xbc\x8c\xe8\xaf\xb7\xe7\xa8\x8d\xe5\x90\x8e\xe9\x87\x8d\xe8\xaf\x95"}\n'
    )
    resp = (
        b"HTTP/1.1 503 Service Unavailable\r\n"
        b"Content-Type: application/json; charset=utf-8\r\n"
        + f"Content-Length: {len(body)}\r\n".encode("ascii")
        + b"Cache-Control: no-store\r\n"
        b"Retry-After: 2\r\n"
        b"Connection: close\r\n\r\n"
        + body
    )
    try:
        request.settimeout(2.0)
        request.sendall(resp)
    except OSError:
        pass
    finally:
        server.shutdown_request(request)


def check_mutation_origin_headers(
    origin_vals: list[str],
    host_vals: list[str],
    sec_site: str,
    *,
    allow_app_host_origin: bool = False,
) -> bool:
    """Validate Origin/Host/Sec-Fetch-Site headers on mutating HTTP requests."""
    if len(origin_vals) > 1 or len(host_vals) > 1:
        return False
    raw_origin = origin_vals[0] if origin_vals else ""
    raw_host = host_vals[0] if host_vals else ""
    if any(
        ord(ch) < 32 or ord(ch) == 127
        for val in (raw_origin, raw_host, sec_site)
        for ch in val
    ):
        return False
    origin = raw_origin.strip()
    host = raw_host.strip()
    sec = sec_site.strip().lower()

    if not allow_app_host_origin:
        if sec and sec not in ("same-origin", "none"):
            return False
        if origin:
            if origin.lower() == "null":
                return False
            try:
                parsed_origin = urlparse(origin)
            except ValueError:
                return False
            if parsed_origin.scheme.lower() not in ("http", "https") or not parsed_origin.netloc:
                return False
            if not host or parsed_origin.netloc.lower() != host.lower():
                return False
        return True

    if origin and origin.lower() != "null":
        try:
            parsed_origin = urlparse(origin)
        except ValueError:
            return False
        scheme = (parsed_origin.scheme or "").lower()
        if scheme in ("http", "https"):
            if sec and sec not in ("same-origin", "none"):
                return False
            if not parsed_origin.netloc or not host or parsed_origin.netloc.lower() != host.lower():
                return False
            return True
        if not ORIGIN_SCHEME_RE.fullmatch(scheme) or not origin.lower().startswith(f"{scheme}://"):
            return False
        return (not sec) or (sec in ("same-origin", "none", "cross-site"))

    return (not sec) or (sec in ("same-origin", "none", "cross-site"))


class SharedPluginHTTPServer(ThreadingHTTPServer):
    """Base HTTP/Unix-socket server with concurrency guard, activity tracking, and safe socket cleanup."""

    daemon_threads = True
    request_queue_size = 64
    DEFAULT_MAX_CONCURRENT_REQUESTS = 16
    DEFAULT_REQUEST_TIMEOUT_SEC = 30.0

    def __init__(
        self,
        address: tuple[str, int] | str | Path,
        handler_cls: type[BaseHTTPRequestHandler],
        *,
        plugin_id: str,
        user_id: str | None = "u10001",
        admin_users: set[str] | None = None,
        dev: bool = False,
        trusted_proxy: bool | None = None,
        proxy_token: str | None = None,
        cgi_proxy_token: str | None = None,
        socket_group: str | int | None = None,
        require_account_header: bool = False,
        health_only: bool = False,
        default_dedicated_socket: str | Path | None = None,
        max_concurrent_requests: int = DEFAULT_MAX_CONCURRENT_REQUESTS,
        request_timeout_sec: float = DEFAULT_REQUEST_TIMEOUT_SEC,
        slot_acquire_timeout_sec: float = 2.0,
        update_readiness_provider: Callable[[], Any] | None = None,
        logger: logging.Logger | None = None,
        service_log_fields: dict[str, Any] | None = None,
    ) -> None:
        self.plugin_id = plugin_id
        raw_uid = (user_id or os.environ.get("NAS_USER_ID", "u10001")).strip() or "u10001"
        self.user_id = raw_uid if raw_uid.startswith("u") else f"u{raw_uid}"
        self.uid_num = self.user_id[1:] if self.user_id.startswith("u") else self.user_id
        self.admin_users = normalize_admin_users(admin_users, self.user_id)
        self.dev = dev
        self.proxy_token = proxy_token
        self.cgi_proxy_token = cgi_proxy_token
        self.socket_group = socket_group
        self.require_account_header = require_account_header
        self.health_only = health_only
        self.default_dedicated_socket = default_dedicated_socket
        self.logger: logging.Logger | None = (
            None
            if health_only
            else (logger if logger is not None else configure_service_logger(self.plugin_id))
        )
        self._service_log_fields = dict(service_log_fields or {})
        self.max_concurrent_requests = max(1, int(max_concurrent_requests))
        self.request_timeout_sec = max(1.0, float(request_timeout_sec))
        self.slot_acquire_timeout_sec = max(0.05, float(slot_acquire_timeout_sec))
        self._request_slots = threading.BoundedSemaphore(self.max_concurrent_requests)
        self._update_readiness_provider = None if health_only else update_readiness_provider
        self._user_activity_lock = threading.Lock()
        self._last_user_activity_at: float | None = None
        self._bound_unix_socket = False
        self._bound_socket_identity: tuple[int, int] | None = None
        delivery = _get_http_delivery()
        self.static_asset_cache = delivery.StaticAssetCache() if delivery is not None else None

        if isinstance(address, (str, Path)):
            if not hasattr(socket, "AF_UNIX"):
                raise RuntimeError("AF_UNIX sockets are not supported on this platform")
            self.is_unix_socket = True
            self.socket_path: Path | None = Path(address)
            self.address_family = getattr(socket, "AF_UNIX")
            self.trusted_proxy = True if trusted_proxy is None else bool(trusted_proxy)
            bind_addr: Any = str(self.socket_path)
        else:
            self.is_unix_socket = False
            self.socket_path = None
            self.trusted_proxy = (
                (bool(dev) or bool(proxy_token))
                if trusted_proxy is None
                else bool(trusted_proxy)
            )
            bind_addr = address
        super().__init__(bind_addr, handler_cls)

    def _prepare_unix_socket(self) -> None:
        assert self.socket_path is not None
        prepare_unix_socket_path(
            self.socket_path,
            socket_group=self.socket_group,
            default_dedicated_socket=self.default_dedicated_socket,
        )

    def server_bind(self) -> None:
        if self.is_unix_socket and self.socket_path is not None:
            gid = resolve_socket_gid(self.socket_group)
            self._prepare_unix_socket()
            is_private_socket = isinstance(self.socket_group, str) and not self.socket_group.strip()
            sock_mode = 0o600 if is_private_socket else 0o660
            old_umask = os.umask(0o177)
            try:
                socketserver.TCPServer.server_bind(self)
                self._bound_unix_socket = True
                try:
                    st_bound = os.lstat(self.socket_path)
                    self._bound_socket_identity = (int(st_bound.st_dev), int(st_bound.st_ino))
                except OSError:
                    self._bound_socket_identity = None
            finally:
                os.umask(old_umask)
            if gid is not None and hasattr(os, "chown"):
                os.chown(self.socket_path, -1, gid)
            try:
                os.chmod(self.socket_path, sock_mode)
            except OSError:
                pass
            self.server_name = "localhost"
            self.server_port = 0
        else:
            super().server_bind()

    def record_user_activity(self, timestamp: float | None = None) -> None:
        if self.health_only:
            return
        ts = float(time.time() if timestamp is None else timestamp)
        with self._user_activity_lock:
            self._last_user_activity_at = ts

    @property
    def last_user_activity_at(self) -> float | None:
        with self._user_activity_lock:
            return self._last_user_activity_at

    def update_readiness(self) -> tuple[bool, str]:
        provider = self._update_readiness_provider
        if provider is None:
            return False, ""
        try:
            raw = provider()
        except Exception:
            return True, "插件状态检查异常，暂推迟更新"
        if isinstance(raw, dict):
            defer = bool(raw.get("deferUpdate"))
            reason = str(raw.get("deferReason") or "") if defer else ""
            return defer, reason[:120]
        if isinstance(raw, tuple) and len(raw) >= 2:
            defer = bool(raw[0])
            reason = str(raw[1] or "") if defer else ""
            return defer, reason[:120]
        return bool(raw), ""

    def get_request(self) -> tuple[Any, tuple[str, int]]:
        sock, addr = super().get_request()
        if not isinstance(addr, tuple) or len(addr) < 2:
            addr = ("unix", 0)
        return sock, addr

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._request_slots.acquire(timeout=self.slot_acquire_timeout_sec):
            reject_overloaded_http_request(self, request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._request_slots.release()
            self.shutdown_request(request)
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            try:
                request.settimeout(self.request_timeout_sec)
            except OSError:
                pass
            super().process_request_thread(request, client_address)
        finally:
            self._request_slots.release()

    def serve_forever(self, poll_interval: float = 0.5) -> None:
        if not self.health_only:
            log_event(
                self.logger,
                logging.INFO,
                "service_started",
                plugin=self.plugin_id,
                unix_socket=self.is_unix_socket,
                persist=True,
                **self._service_log_fields,
            )
        try:
            super().serve_forever(poll_interval=poll_interval)
        finally:
            if not self.health_only:
                log_event(
                    self.logger,
                    logging.INFO,
                    "service_stopped",
                    plugin=self.plugin_id,
                    persist=True,
                    **self._service_log_fields,
                )

    def server_close(self) -> None:
        super().server_close()
        if self.socket_path is not None and self._bound_unix_socket:
            try:
                st = os.lstat(self.socket_path)
                if stat.S_ISSOCK(st.st_mode) and (
                    self._bound_socket_identity is None
                    or (int(st.st_dev), int(st.st_ino)) == self._bound_socket_identity
                ):
                    self.socket_path.unlink()
            except OSError:
                pass


class SharedPluginRequestHandlerMixin:
    """Shared HTTP transport, security headers, and zero-trust identity helpers."""

    def address_string(self) -> str:
        addr = getattr(self, "client_address", None)
        if isinstance(addr, tuple) and addr:
            return str(addr[0])
        return "unix"

    def log_message(self, format_str: str, *args: Any) -> None:
        return

    def _logger(self) -> logging.Logger | None:
        return getattr(getattr(self, "server", None), "logger", None)

    def _content_security_policy(self, content_type: str) -> str:
        return DEFAULT_CSP

    def _send_bytes(
        self,
        status: int,
        payload: bytes,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
        *,
        precompressed_gzip: bytes | None = None,
    ) -> None:
        safe_content_type = validate_http_header_part(content_type, label="Content-Type")
        delivery = _get_http_delivery()
        if delivery is not None:
            body_bytes, effective_extra = delivery.negotiate_payload_delivery(
                int(status),
                payload,
                safe_content_type,
                extra_headers,
                delivery.handler_header_values(self, "Accept-Encoding"),
                precompressed_gzip=precompressed_gzip,
            )
        else:
            body_bytes = payload
            effective_extra = dict(extra_headers or {})
        safe_extra = [
            (
                validate_http_header_part(k, label="header name"),
                validate_http_header_part(v, label="header value"),
            )
            for k, v in effective_extra.items()
        ]
        has_cache_control = any(k.lower() == "cache-control" for k, _ in safe_extra)
        status_int = int(status)
        bodyless_status = status_int in (204, 304)
        is_head = getattr(self, "command", "GET") == "HEAD"
        self.send_response(status)  # type: ignore[attr-defined]
        self.send_header("Content-Type", safe_content_type)  # type: ignore[attr-defined]
        if not bodyless_status:
            self.send_header("Content-Length", str(len(body_bytes)))  # type: ignore[attr-defined]
        if not has_cache_control:
            self.send_header("Cache-Control", "no-store")  # type: ignore[attr-defined]
        self.send_header("X-Content-Type-Options", "nosniff")  # type: ignore[attr-defined]
        self.send_header("X-Frame-Options", "SAMEORIGIN")  # type: ignore[attr-defined]
        self.send_header("Content-Security-Policy", self._content_security_policy(safe_content_type))  # type: ignore[attr-defined]
        for k, v in safe_extra:
            if k.lower() == "access-control-allow-origin" and v.strip() == "*":
                raise RuntimeError("Wildcard Access-Control-Allow-Origin is prohibited")
            self.send_header(k, v)  # type: ignore[attr-defined]
        try:
            self.end_headers()  # type: ignore[attr-defined]
            if not bodyless_status and not is_head:
                self.wfile.write(body_bytes)  # type: ignore[attr-defined]
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True

    def _send_json(
        self,
        status: int,
        payload: dict[str, Any],
        extra_headers: dict[str, str] | None = None,
        *,
        _skip_error_log: bool = False,
    ) -> None:
        if not _skip_error_log and int(status) >= 400 and isinstance(payload, dict):
            log_event(
                self._logger(),
                logging.ERROR if int(status) >= 500 else logging.WARNING,
                "http_api_error",
                method=getattr(self, "command", "UNKNOWN"),
                path=sanitize_route_path(getattr(self, "path", "/")),
                status=int(status),
                error_code=payload.get("errorCode"),
            )
        body = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8", extra_headers)

    def _header_values(self, name: str) -> list[str]:
        hdrs = self.headers  # type: ignore[attr-defined]
        if hasattr(hdrs, "get_all"):
            return [str(v) for v in (hdrs.get_all(name) or [])]
        val = hdrs.get(name)
        if val is None:
            lower = name.lower()
            for k, v in hdrs.items():
                if str(k).lower() == lower:
                    return [str(v)]
            return []
        return [str(val)]

    def _drain_small_request_body(self, max_bytes: int = 65536) -> None:
        try:
            if self._header_values("Transfer-Encoding"):
                self.close_connection = True
                return
            cl_values = self._header_values("Content-Length")
            if len(cl_values) > 1:
                self.close_connection = True
                return
            if not cl_values:
                return
            raw_cl = cl_values[0].strip()
            if not raw_cl or not raw_cl.isascii() or not raw_cl.isdigit():
                self.close_connection = True
                return
            length = int(raw_cl)
            if length == 0:
                return
            if length > max_bytes:
                self.close_connection = True
                return
            drained = read_stream_with_deadline(
                self.rfile,  # type: ignore[attr-defined]
                getattr(self, "connection", None),
                length,
                timeout_sec=0.5,
            )
            if len(drained) != length:
                self.close_connection = True
        except Exception:
            self.close_connection = True

    def _sign_text(self, text: str) -> str:
        srv: Any = self.server  # type: ignore[attr-defined]
        return hmac.new(srv.secret_key, text.encode("ascii"), hashlib.sha256).hexdigest()

    def _has_valid_proxy_token(self) -> bool:
        srv: Any = self.server  # type: ignore[attr-defined]
        if not srv.trusted_proxy:
            return False
        if not srv.proxy_token:
            return False
        native_vals = self._header_values("X-Xiaomi-Proxy-Token")
        if len(native_vals) != 1:
            return False
        provided = native_vals[0].strip()
        return bool(provided) and secrets.compare_digest(
            provided.encode("utf-8"),
            str(srv.proxy_token).encode("utf-8"),
        )

    def _has_valid_cgi_proxy_token(self) -> bool:
        srv: Any = self.server  # type: ignore[attr-defined]
        if not srv.trusted_proxy:
            return False
        expected = srv.cgi_proxy_token or srv.proxy_token
        if not expected:
            return False
        native_vals = self._header_values("X-Xiaomi-Proxy-Token")
        lan_vals = self._header_values("X-Xiaomi-LAN-Proxy-Token")
        if len(native_vals) > 1 or len(lan_vals) > 1:
            return False
        if native_vals and lan_vals:
            return False
        provided = ((native_vals[0] if native_vals else "") or (lan_vals[0] if lan_vals else "")).strip()
        return bool(provided) and secrets.compare_digest(
            provided.encode("utf-8"),
            str(expected).encode("utf-8"),
        )

    def _is_trusted_proxy(self) -> bool:
        srv: Any = self.server  # type: ignore[attr-defined]
        if not srv.trusted_proxy:
            return False
        if self.headers.get("X-Xiaomi-Authenticated-User") is not None:  # type: ignore[attr-defined]
            return self._has_valid_cgi_proxy_token()
        if self.headers.get("X-Xiaomi-LAN-Proxy-Token") is not None:  # type: ignore[attr-defined]
            return False
        if srv.proxy_token:
            return self._has_valid_proxy_token()
        return True

    def _current_entrypoint_channel(self) -> str:
        srv: Any = self.server  # type: ignore[attr-defined]
        if getattr(srv, "dev", False):
            return "dev"
        if (
            self.headers.get("X-Xiaomi-Authenticated-User") is not None  # type: ignore[attr-defined]
            and self.headers.get("X-Xiaomi-LAN-Proxy-Token") is not None  # type: ignore[attr-defined]
            and self._has_valid_cgi_proxy_token()
        ):
            return "lan_panel"
        return "app_proxy" if self._is_trusted_proxy() else "lan_direct"

    def _has_valid_mtls_headers(self) -> bool:
        verify_hdr = (self.headers.get("X-Xiaomi-Client-Verify") or "").strip()  # type: ignore[attr-defined]
        dn_hdr = (self.headers.get("X-Xiaomi-Client-DN") or "").strip()  # type: ignore[attr-defined]
        if verify_hdr.upper() != "SUCCESS" or not dn_hdr:
            return False
        srv: Any = self.server  # type: ignore[attr-defined]
        return is_authorized_admin_dn(dn_hdr, srv.user_id, srv.admin_users)

    def _has_mtls_attempt_headers(self) -> bool:
        raw_verify = self.headers.get("X-Xiaomi-Client-Verify")  # type: ignore[attr-defined]
        verify_val = (raw_verify or "").strip().upper()
        raw_dn = self.headers.get("X-Xiaomi-Client-DN")  # type: ignore[attr-defined]
        return (raw_verify is not None and verify_val not in ("", "NONE")) or (raw_dn is not None)

    def _is_matching_route_user(self) -> bool:
        return True

    def _is_trusted_client(self) -> bool:
        if not self._is_matching_route_user():
            return False
        srv: Any = self.server  # type: ignore[attr-defined]
        if getattr(srv, "dev", False):
            return True
        if not srv.trusted_proxy:
            return False
        role_hdr = (self.headers.get("X-Xiaomi-Client-Role") or "").strip().lower()  # type: ignore[attr-defined]
        if role_hdr and role_hdr not in {"admin", "owner", "root"}:
            return False
        raw_account = self.headers.get("X-Xiaomi-Authenticated-User")  # type: ignore[attr-defined]
        has_mtls_hdrs = self._has_mtls_attempt_headers()
        if raw_account is not None:
            if not self._has_valid_cgi_proxy_token():
                return False
            account = raw_account.strip()
            if not account or not account_in_admin_users(account, srv.admin_users):
                return False
            if has_mtls_hdrs:
                return self._has_valid_mtls_headers()
            return True
        if not self._is_trusted_proxy():
            return False
        if self.headers.get("X-Xiaomi-LAN-Proxy-Token") is not None:  # type: ignore[attr-defined]
            return False
        if self.headers.get("X-Xiaomi-Proxy-Token") is not None and not self._has_valid_proxy_token():  # type: ignore[attr-defined]
            return False
        return self._has_valid_mtls_headers()

    def _has_conflicting_client_identity(self) -> bool:
        if not self._is_matching_route_user():  # type: ignore[attr-defined]
            return True
        srv: Any = getattr(self, "server", None)
        if getattr(srv, "dev", False):
            return False
        has_proxy_hdr = (
            self.headers.get("X-Xiaomi-Proxy-Token") is not None  # type: ignore[attr-defined]
            or self.headers.get("X-Xiaomi-LAN-Proxy-Token") is not None  # type: ignore[attr-defined]
        )
        has_account_hdr = self.headers.get("X-Xiaomi-Authenticated-User") is not None  # type: ignore[attr-defined]
        has_role_hdr = self.headers.get("X-Xiaomi-Client-Role") is not None  # type: ignore[attr-defined]
        has_mtls_hdrs = self._has_mtls_attempt_headers()
        if not self._is_trusted_proxy():
            return has_proxy_hdr or has_account_hdr or has_role_hdr or has_mtls_hdrs
        if has_proxy_hdr or has_account_hdr or has_role_hdr or has_mtls_hdrs:
            return not self._is_trusted_client()
        return False

    def _check_same_origin_mutation_headers(self) -> bool:
        srv = getattr(self, "server", None)
        return check_mutation_origin_headers(
            self._header_values("Origin"),
            self._header_values("Host"),
            self.headers.get("Sec-Fetch-Site", ""),  # type: ignore[attr-defined]
            allow_app_host_origin=(
                srv is not None and self._current_entrypoint_channel() == "app_proxy"
            ),
        )

    _check_same_origin_headers = _check_same_origin_mutation_headers

    def _effective_client_ip(self) -> str:
        srv = getattr(self, "server", None)
        if (
            srv is not None
            and not getattr(srv, "dev", False)
            and self._is_trusted_proxy()
            and not self._has_conflicting_client_identity()
        ):
            forwarded = self.headers.get("X-Real-IP", "").strip()  # type: ignore[attr-defined]
            if forwarded:
                return forwarded
        return self.address_string()

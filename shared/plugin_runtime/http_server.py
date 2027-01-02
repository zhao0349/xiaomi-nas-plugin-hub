"""Shared ZeroTrustPluginHTTPServer and handler mixin primitives."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import stat
from collections.abc import Callable
import secrets
import socket
import socketserver
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import http_delivery
from .auth_primitives import BoundedRevocationStore
from .private_io import (
    derive_domain_key,
    ensure_private_dir,
    load_or_create_plugin_secret,
    account_in_admin_users,
    normalize_admin_users,
    read_stream_with_deadline,
)
from .socket_lifecycle import (
    check_mutation_origin_headers,
    prepare_unix_socket_path,
    is_authorized_admin_dn,
    reject_overloaded_http_request,
    resolve_socket_gid,
)

def _sanitize_route_path(raw_path: str) -> str:
    return str(raw_path or "/").split("?", 1)[0].split("#", 1)[0]


def _emit_runtime_log(
    logger: logging.Logger | None,
    level: int,
    event: str,
    **fields: Any,
) -> None:
    if logger is None:
        return
    persist = fields.pop("persist", False)
    _ = persist
    parts = [f"event={event}"]
    for k, v in fields.items():
        if v is not None:
            parts.append(f"{k}={v}")
    logger.log(level, " ".join(parts))


class ZeroTrustPluginHTTPServer(ThreadingHTTPServer):
    """Reusable HTTP/Unix-socket server with per-plugin isolated sessions, CSRF, and health_only gate."""

    daemon_threads = True
    # Avoid Linux listen(5) accept-queue overflows under concurrent HTTP/Unix-socket bursts.
    request_queue_size = 64
    DEFAULT_MAX_CONCURRENT_REQUESTS = 16
    DEFAULT_REQUEST_TIMEOUT_SEC = 30.0

    def __init__(
        self,
        address: tuple[str, int] | str | Path,
        handler_cls: type[BaseHTTPRequestHandler],
        *,
        plugin_id: str,
        ui_key: str,
        cookie_name: str,
        session_header_name: str,
        state_dir: Path,
        ui_dir: Path | None = None,
        user_id: str = "u10001",
        admin_users: set[str] | None = None,
        dev: bool = False,
        trusted_proxy: bool | None = None,
        proxy_token: str | None = None,
        cgi_proxy_token: str | None = None,
        socket_group: str | int | None = None,
        require_account_header: bool = False,
        health_only: bool = False,
        health_paths: tuple[str, ...] = ("/healthz",),
        default_dedicated_socket: str | Path | None = None,
        session_ttl_sec: int = 30 * 24 * 60 * 60,
        max_concurrent_requests: int = DEFAULT_MAX_CONCURRENT_REQUESTS,
        request_timeout_sec: float = DEFAULT_REQUEST_TIMEOUT_SEC,
        slot_acquire_timeout_sec: float = 2.0,
        update_readiness_provider: Callable[[], Any] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.plugin_id = plugin_id
        self.ui_key = ui_key
        self.cookie_name = cookie_name
        self.session_header_name = session_header_name
        self.state_dir = Path(state_dir) if health_only else ensure_private_dir(state_dir, mode=0o700)
        self.ui_dir = ui_dir
        raw_uid = (user_id or "u10001").strip() or "u10001"
        self.user_id = raw_uid if raw_uid.startswith("u") else f"u{raw_uid}"
        self.uid_num = self.user_id[1:] if self.user_id.startswith("u") else self.user_id
        self.admin_users = normalize_admin_users(admin_users, self.user_id)
        self.dev = dev
        self.proxy_token = proxy_token
        self.cgi_proxy_token = cgi_proxy_token
        self.socket_group = socket_group
        self.require_account_header = require_account_header
        self.health_only = health_only
        self.logger: logging.Logger | None = (
            None
            if health_only
            else (
                logger
                if logger is not None
                else logging.getLogger(f'xmhub.{self.plugin_id}')
            )
        )
        self.health_paths = health_paths
        self.default_dedicated_socket = default_dedicated_socket
        self.session_ttl_sec = session_ttl_sec
        self.max_concurrent_requests = max(1, int(max_concurrent_requests))
        self.request_timeout_sec = max(1.0, float(request_timeout_sec))
        self.slot_acquire_timeout_sec = max(0.05, float(slot_acquire_timeout_sec))
        self._request_slots = threading.BoundedSemaphore(self.max_concurrent_requests)
        self._update_readiness_provider = None if health_only else update_readiness_provider
        self._user_activity_lock = threading.Lock()
        self._last_user_activity_at: float | None = None
        self._bound_unix_socket = False
        self._bound_socket_identity: tuple[int, int] | None = None
        self.static_asset_cache = http_delivery.StaticAssetCache()
        self._route_re = re.compile(
            r"^(?P<prefix>/plugin/(?P<user>[^/]+)/" + re.escape(self.ui_key) + r")(?P<subpath>/.*)?$"
        )

        if health_only:
            self.secret_key = b""
            self.revocations = BoundedRevocationStore(max_entries=0, backing_file=None)
        else:
            raw_key = load_or_create_plugin_secret(self.state_dir / "session.key")
            self.secret_key = derive_domain_key(raw_key, f"plugin-session:{self.plugin_id}")
            self.revocations = BoundedRevocationStore(
                max_entries=512,
                backing_file=self.state_dir / "revoked-sessions.json",
            )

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

    def server_bind(self) -> None:
        if self.is_unix_socket and self.socket_path is not None:
            gid = resolve_socket_gid(self.socket_group)
            prepare_unix_socket_path(
                self.socket_path,
                socket_group=self.socket_group,
                default_dedicated_socket=self.default_dedicated_socket,
            )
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
        if not self.health_only and self.logger is not None:
            _emit_runtime_log(
                self.logger,
                logging.INFO,
                "service_started",
                plugin=self.plugin_id,
                unix_socket=self.is_unix_socket,
                persist=True,
            )
        try:
            super().serve_forever(poll_interval=poll_interval)
        finally:
            if not self.health_only and self.logger is not None:
                _emit_runtime_log(
                    self.logger,
                    logging.INFO,
                    "service_stopped",
                    plugin=self.plugin_id,
                    persist=True,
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


class ZeroTrustHttpHandlerMixin:
    """Shared HTTP transport and zero-trust request validation helpers for Hub and plugin handlers."""

    def address_string(self) -> str:
        addr = getattr(self, "client_address", None)
        if isinstance(addr, tuple) and addr:
            return str(addr[0])
        return "unix"

    def log_message(self, format_str: str, *args: Any) -> None:
        return

    def _logger(self) -> logging.Logger | None:
        return getattr(getattr(self, "server", None), "logger", None)

    def _send_json(
        self,
        status: int,
        payload: dict[str, Any],
        extra_headers: dict[str, str] | None = None,
        *,
        _skip_error_log: bool = False,
    ) -> None:
        if not _skip_error_log and int(status) >= 400 and isinstance(payload, dict):
            _emit_runtime_log(
                self._logger(),
                logging.ERROR if int(status) >= 500 else logging.WARNING,
                "http_api_error",
                method=getattr(self, "command", "UNKNOWN"),
                path=_sanitize_route_path(getattr(self, "path", "/")),
                status=int(status),
                error_code=payload.get("errorCode"),
            )
        body = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8", extra_headers)  # type: ignore[attr-defined]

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

    def _is_trusted_client(self) -> bool:
        if not self._is_matching_route_user():  # type: ignore[attr-defined]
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
            if not self._has_valid_cgi_proxy_token():  # type: ignore[attr-defined]
                return False
            account = raw_account.strip()
            if not account or not account_in_admin_users(account, srv.admin_users):
                return False
            if has_mtls_hdrs:
                return self._has_valid_mtls_headers()
            return True
        if not self._is_trusted_proxy():  # type: ignore[attr-defined]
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
        if not self._is_trusted_proxy():  # type: ignore[attr-defined]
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
                srv is not None and self._current_entrypoint_channel() == "app_proxy"  # type: ignore[attr-defined]
            ),
        )

    _check_same_origin_headers = _check_same_origin_mutation_headers

    def _effective_client_ip(self) -> str:
        srv = getattr(self, "server", None)
        if (
            srv is not None
            and not getattr(srv, "dev", False)
            and self._is_trusted_proxy()  # type: ignore[attr-defined]
            and not self._has_conflicting_client_identity()
        ):
            forwarded = self.headers.get("X-Real-IP", "").strip()  # type: ignore[attr-defined]
            if forwarded:
                return forwarded
        return self.address_string()

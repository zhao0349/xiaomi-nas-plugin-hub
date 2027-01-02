"""Reusable zero-trust HTTP/Unix-socket server for plugin runtimes."""

from __future__ import annotations

import logging
import os
import re
import socket
import socketserver
import stat
import threading
import time
from collections.abc import Callable
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .security_io import (
    derive_domain_key,
    ensure_private_dir,
    load_or_create_plugin_secret,
    normalize_admin_users,
    prepare_unix_socket_path,
    reject_overloaded_http_request,
    resolve_socket_gid,
)
from .zero_trust_auth import BoundedRevocationStore

if TYPE_CHECKING:
    from .zero_trust_handler import ZeroTrustPluginRequestHandler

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
        handler_cls: type[ZeroTrustPluginRequestHandler],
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
        http_delivery_mod: Any = None,
        log_utils_mod: Any = None,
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
        self._http_delivery = http_delivery_mod
        self._log_utils = log_utils_mod
        self.logger: logging.Logger | None = (
            None
            if health_only
            else (
                logger
                if logger is not None
                else (self._log_utils.configure_service_logger(self.plugin_id) if self._log_utils is not None else None)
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
        self.static_asset_cache = self._http_delivery.StaticAssetCache() if self._http_delivery is not None else None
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
        if not self.health_only and self._log_utils is not None and self.logger is not None:
            self._log_utils.log_event(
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
            if not self.health_only and self._log_utils is not None and self.logger is not None:
                self._log_utils.log_event(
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

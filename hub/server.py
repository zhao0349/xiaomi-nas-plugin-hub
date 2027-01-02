"""Loopback HTTP server for the unified Xiaomi NAS Plugin Hub UI."""

from __future__ import annotations

import argparse
import contextlib
import html as html_lib
import http.client
import ipaddress
import json
import logging
import math
import os
import re
import secrets
import select
import socket
import socketserver
import ssl
import stat
import subprocess
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import parse_qs, parse_qsl, quote, unquote, urlencode, urlparse, urlsplit

from . import http_delivery, log_utils, native_entry
from . import diagnostics_v2
from .auto_updater import AutoUpdater
from .deploy import DeployError, _deploy_lock
from .diagnostics import (
    DEFAULT_LOG_WINDOW_MINUTES,
    MAX_LOG_WINDOW_MINUTES,
    MIN_LOG_WINDOW_MINUTES,
    DiagnosticPluginNotFound,
    InvalidDiagnosticPlugin,
    build_diagnostics_filename,
    collect_diagnostics,
)
from .developer_mode import DeveloperModeStore
from .distribution import PluginDistribution
from .download_bridge import build_download_bridge_capabilities, stage_export_file
from .installer import HubError, HubInstaller
from .manifest import (
    MAX_PACKAGE_BYTES,
    PLUGIN_ID_RE,
    resolve_manifest_bridge,
    resolve_manifest_lan_routing,
)
from .alert_dispatcher import (
    AlertDispatcher,
    AlertValidationError,
)
from .notifications import (
    DEFAULT_INTERNAL_NOTIFICATION_SOCKET,
    InternalNotificationServer,
    NotificationActiveError,
    NotificationCenter,
    NotificationValidationError,
)
from .operations import HubOperationCoordinator, OperationConflictError
from .signing import find_openssl
from .update_center import UpdateCenter
from .updater import HubUpdater
from .version import HUB_VERSION
from .native_entry import (
    UnixConnection,
    WEBAPP_PROXY_SOCKET,
    _load_bridged_app_runtime, _norm_uid, page_request, plugin_socket_path,
)
from .nvr_transport import relay as relay_media_stream, revoke_native_media
from .web_apps import (
    WEB_APP_COOKIE_PREFIX,
    WebAppError,
    WebAppStore,
    discover_docker_candidates,
    probe_loopback_target,
    web_app_key_valid,
)
from .webapp_proxy import WebAppProxyServer
from .security import (
    BoundedRevocationStore,
    DataPoolSandbox,
    LanAuthManager,
    LoginRateLimiter,
    SecurityBoundaryError,
    ZeroTrustHttpHandlerMixin,
    account_in_admin_users,
    atomic_write_private_json,
    derive_domain_key,
    extract_cookie_value,
    load_native_access_and_proxy_token,
    load_or_create_plugin_secret,
    normalize_admin_users,
    prepare_unix_socket_path as _prepare_unix_socket_path,
    read_stream_with_deadline,
    reject_overloaded_http_request,
    resolve_socket_gid,
    sigterm_shutdown_context,
    validate_http_header_part,
)


HUB_DIR = Path(__file__).resolve().parent
WEB_DIR = HUB_DIR / "web"
COOKIE_NAME = "xiaomi_plugin_hub_session"
SESSION_TTL_SECONDS = 30 * 24 * 60 * 60
_BRIDGE_KEY_FORMAT_REGEXES: dict[str, re.Pattern[str]] = {
    "timestamp-hex64": re.compile(r"[0-9]{1,12}\.[0-9a-f]{64}"),
}

_PASSTHROUGH_PLUGIN_ERROR_CODES = frozenset(
    {
        "ENGINE_CONTAINER_EXISTS",
        "ENGINE_CONTAINER_CHECK_FAILED",
        "PLUGIN_NOT_INSTALLED",
        "PLUGIN_NOT_FOUND",
        "NATIVE_PROJECTION_UNSUPPORTED",
        "PLUGIN_NOT_MANAGED",
        "INVALID_PLUGIN_ID",
        "PLUGIN_DOWNGRADE",
        "PLUGIN_DATA_INCOMPATIBLE",
        "PLUGIN_INSTALLED",
        "PLUGIN_DOWNLOAD_FAILED",
        "PLUGIN_INSTALL_FAILED",
        "PLUGIN_RELEASE_UNAVAILABLE",
        "INVALID_PLUGIN_PACKAGE",
        "DEVELOPER_MODE_REQUIRED",
        "UNSIGNED_OVERWRITE_CONFIRM_REQUIRED",
        "PLUGIN_SIGNER_MISMATCH",
        "PLUGIN_SOURCE_MISMATCH",
        "SOURCE_CHANGED",
        "PLUGIN_RESOURCE_CONFLICT",
        "INSTALL_CANCELLED",
        "INSTALL_NOT_CANCELLABLE",
        "PREVIEW_EXPIRED",
        "INVALID_SERVICE_ACTION",
        "PLUGIN_SERVICE_UNAVAILABLE",
        "PLUGIN_SERVICE_CONTROL_FAILED",
    }
)


def _classify_plugin_operation_error(exc: BaseException) -> tuple[int, str, str]:
    if isinstance(exc, DeployError) and exc.code == "DEPLOY_LOCKED":
        return int(HTTPStatus.CONFLICT), exc.code, "Hub 正在升级或维护，请稍后重试"
    if isinstance(exc, HubError):
        detail = str(exc)
        if exc.code in _PASSTHROUGH_PLUGIN_ERROR_CODES:
            return (
                int(exc.status_code or HTTPStatus.BAD_REQUEST),
                str(exc.code),
                detail,
            )
        if (
            "Invalid plugin id" in detail
            or "Package not found in catalog" in detail
            or "is not managed by Plugin Hub" in detail
        ):
            return (
                int(HTTPStatus.BAD_REQUEST),
                "PLUGIN_NOT_AVAILABLE",
                "目标插件不可用或未受社区插件中心托管",
            )
        return (
            int(HTTPStatus.BAD_REQUEST),
            "PLUGIN_OPERATION_FAILED",
            "插件操作未完成，请检查宿主机服务状态后重试",
        )
    return (
        int(HTTPStatus.INTERNAL_SERVER_ERROR),
        "INTERNAL_ERROR",
        "插件操作执行异常，请稍后重试",
    )
DEFAULT_UNIX_SOCKET = "/run/xiaomi-plugin-hub/http.sock"
DEFAULT_SOCKET_GROUP = "www-data"
HUB_ROUTE_RE = re.compile(
    r"^(?P<prefix>/plugin/(?P<user>[^/]+)/pluginhub)(?P<subpath>/.*)?$"
)


DEFAULT_LAN_TLS_HOST = "0.0.0.0"
DEFAULT_LAN_TLS_PORT = 18443
_SAFE_DNS_LABEL_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)


def prepare_unix_socket_path(
    socket_path: str | Path,
    socket_group: str | int | None = None,
) -> Path:
    return _prepare_unix_socket_path(
        socket_path,
        socket_group=socket_group,
        default_dedicated_socket=DEFAULT_UNIX_SOCKET,
    )


def collect_lan_tls_san_entries(extra_sans: list[str] | None = None) -> tuple[list[str], list[str]]:
    """Collect safe DNS and IP SAN entries for the self-signed LAN HTTPS certificate."""
    dns_names: list[str] = ["localhost", "xiaomi-nas.local"]
    ip_addrs: list[str] = ["127.0.0.1", "::1"]

    def _add_dns(val: str) -> None:
        cleaned = val.strip().rstrip(".")
        if cleaned and len(cleaned) <= 253 and _SAFE_DNS_LABEL_RE.match(cleaned) and cleaned not in dns_names:
            dns_names.append(cleaned)

    def _add_ip(val: str) -> None:
        cleaned = val.strip()
        if not cleaned:
            return
        try:
            parsed = ipaddress.ip_address(cleaned)
        except ValueError:
            return
        text = str(parsed)
        if text not in ip_addrs:
            ip_addrs.append(text)

    try:
        hostname = socket.gethostname()
        if hostname:
            _add_dns(hostname)
            if "." not in hostname:
                _add_dns(f"{hostname}.local")
    except OSError:
        pass

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 80))
            local_ip = probe.getsockname()[0]
            _add_ip(local_ip)
    except OSError:
        pass

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None):
            addr = info[4][0] if info and len(info) > 4 and info[4] else ""
            if isinstance(addr, str):
                _add_ip(addr.split("%", 1)[0])
    except OSError:
        pass

    for entry in extra_sans or []:
        raw = str(entry or "").strip()
        if not raw:
            continue
        if raw.upper().startswith("IP:"):
            _add_ip(raw[3:])
        elif raw.upper().startswith("DNS:"):
            _add_dns(raw[4:])
        else:
            try:
                ipaddress.ip_address(raw)
                _add_ip(raw)
            except ValueError:
                _add_dns(raw)

    return dns_names, ip_addrs


def _assert_not_symlink_or_parent_symlink(path: Path) -> None:
    if path.is_symlink():
        raise SecurityBoundaryError("TLS_SYMLINK_FORBIDDEN", f"Refusing symlink TLS file: {path}")
    parent = path.parent
    if parent.is_symlink():
        raise SecurityBoundaryError("TLS_SYMLINK_FORBIDDEN", f"Refusing symlink TLS directory: {parent}")


def create_lan_ssl_context(cert_path: Path, key_path: Path) -> ssl.SSLContext:
    """Create a hardened TLS 1.2+ server SSLContext for the LAN HTTPS listener."""
    _assert_not_symlink_or_parent_symlink(cert_path)
    _assert_not_symlink_or_parent_symlink(key_path)
    if not cert_path.is_file() or not key_path.is_file():
        raise RuntimeError(f"LAN TLS certificate or key missing: {cert_path} / {key_path}")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    if hasattr(ssl, "OP_NO_COMPRESSION"):
        ctx.options |= ssl.OP_NO_COMPRESSION
    ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
    return ctx


def ensure_lan_tls_certificate(
    cert_path: Path,
    key_path: Path,
    *,
    extra_sans: list[str] | None = None,
    managed_key: bool = False,
) -> tuple[Path, Path]:
    """Ensure a persistent ECDSA P-256 LAN TLS cert/key pair exists without overwriting custom certs.

    Uses a temporary OpenSSL config file inside ``cert_path.parent`` (never ``/tmp``) so SAN
    generation works identically on both OpenSSL < 1.1.1 and OpenSSL 1.1.1+/3.x.
    """
    cert_path = Path(cert_path)
    key_path = Path(key_path)
    _assert_not_symlink_or_parent_symlink(cert_path)
    _assert_not_symlink_or_parent_symlink(key_path)

    cert_exists = cert_path.exists()
    key_exists = key_path.exists()
    if cert_exists and key_exists:
        if managed_key and os.name == "posix" and key_path.is_file():
            mode = stat.S_IMODE(key_path.stat().st_mode)
            if mode & 0o077:
                key_path.chmod(mode & 0o700)
        create_lan_ssl_context(cert_path, key_path)
        return cert_path, key_path
    if cert_exists != key_exists:
        raise RuntimeError(
            f"Incomplete LAN TLS configuration: both cert ({cert_path}) and key ({key_path}) must exist together"
        )

    cert_path.parent.mkdir(parents=True, exist_ok=True)
    key_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(cert_path.parent, 0o700)
        os.chmod(key_path.parent, 0o700)
    except OSError:
        pass

    openssl_bin = find_openssl()
    dns_names, ip_addrs = collect_lan_tls_san_entries(extra_sans=extra_sans)
    san_lines = [f"DNS.{idx} = {name}" for idx, name in enumerate(dns_names, start=1)]
    san_lines.extend(f"IP.{idx} = {addr}" for idx, addr in enumerate(ip_addrs, start=1))

    nonce = secrets.token_hex(8)
    tmp_cfg = cert_path.parent / f".lan-tls-{nonce}.cnf"
    tmp_key = key_path.parent / f".lan-key-{nonce}.pem"
    tmp_cert = cert_path.parent / f".lan-cert-{nonce}.pem"
    cfg_lines = [
        "[req]",
        "distinguished_name = req_distinguished_name",
        "x509_extensions = v3_req",
        "prompt = no",
        "",
        "[req_distinguished_name]",
        "CN = xiaomi-nas-plugin-hub",
        "",
        "[v3_req]",
        "basicConstraints = CA:FALSE",
        "keyUsage = critical, digitalSignature, keyEncipherment",
        "extendedKeyUsage = serverAuth",
        "subjectAltName = @alt_names",
        "",
        "[alt_names]",
        *san_lines,
        "",
    ]
    cfg_text = "\n".join(cfg_lines)
    old_umask = os.umask(0o077)
    try:
        tmp_cfg.write_text(cfg_text, encoding="utf-8")
        res_key = subprocess.run(
            [openssl_bin, "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(tmp_key)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if res_key.returncode != 0:
            raise RuntimeError(f"Failed to generate LAN TLS ECDSA key: {(res_key.stderr or '').strip()}")
        try:
            os.chmod(tmp_key, 0o600)
        except OSError:
            pass
        res_cert = subprocess.run(
            [
                openssl_bin,
                "req",
                "-new",
                "-x509",
                "-sha256",
                "-days",
                "3650",
                "-key",
                str(tmp_key),
                "-out",
                str(tmp_cert),
                "-config",
                str(tmp_cfg),
                "-extensions",
                "v3_req",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if res_cert.returncode != 0:
            raise RuntimeError(f"Failed to generate LAN TLS certificate: {(res_cert.stderr or '').strip()}")
        try:
            os.chmod(tmp_cert, 0o644)
        except OSError:
            pass
        create_lan_ssl_context(tmp_cert, tmp_key)
        os.replace(tmp_key, key_path)
        os.replace(tmp_cert, cert_path)
    except Exception:
        for leftover in (tmp_key, tmp_cert):
            try:
                if leftover.exists():
                    leftover.unlink()
            except OSError:
                pass
        raise
    finally:
        os.umask(old_umask)
        try:
            if tmp_cfg.exists():
                tmp_cfg.unlink()
        except OSError:
            pass

    return cert_path, key_path


def normalize_hub_route(raw_path: str) -> tuple[str, str, str | None]:
    try:
        parsed = urlparse(raw_path).path or "/"
    except ValueError:
        return "", "/", None
    match = HUB_ROUTE_RE.match(parsed)
    if not match:
        return "", parsed, None
    prefix = match.group("prefix")
    subpath = match.group("subpath") or "/"
    return prefix, subpath, match.group("user")


class HubWebServer(ThreadingHTTPServer):
    daemon_threads = True
    # Avoid Linux listen(5) accept-queue overflows under concurrent HTTP/Unix-socket bursts.
    request_queue_size = 64
    DEFAULT_MAX_CONCURRENT_REQUESTS = 16
    DEFAULT_REQUEST_TIMEOUT_SEC = 30.0

    def __init__(
        self,
        address: tuple[str, int] | str | Path,
        installer: HubInstaller,
        *,
        base_path: str = "/",
        admin_users: set[str] | None = None,
        trusted_proxy: bool | None = None,
        proxy_token: str | None = None,
        cgi_proxy_token: str | None = None,
        socket_group: str | int | None = None,
        require_account_header: bool = False,
        health_only: bool = False,
        session_signing_key: bytes | None = None,
        state_dir: Path | None = None,
        max_concurrent_requests: int = DEFAULT_MAX_CONCURRENT_REQUESTS,
        request_timeout_sec: float = DEFAULT_REQUEST_TIMEOUT_SEC,
        slot_acquire_timeout_sec: float = 2.0,
        ssl_context: ssl.SSLContext | None = None,
        shared_security_from: HubWebServer | None = None,
        lan_tls_cert_path: Path | None = None,
        lan_tls_port: int | None = None,
        internal_notification_socket: str | Path | tuple[str, int] | None = None,
        pool_mount: Path | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.installer = installer
        self.pool_mount = (
            shared_security_from.pool_mount
            if shared_security_from is not None
            else (Path(pool_mount) if pool_mount is not None else None)
        )
        self.user_id = installer.user_id
        self.uid_num = installer.uid_num
        self.admin_users = normalize_admin_users(admin_users, self.user_id)
        self.require_account_header = require_account_header
        self.health_only = health_only
        self.logger: logging.Logger | None = (
            None
            if health_only
            else (
                shared_security_from.logger
                if shared_security_from is not None
                else (
                    logger
                    if logger is not None
                    else (
                        getattr(installer, "logger", None)
                        or log_utils.configure_service_logger(
                            "hub",
                            root=installer.root,
                            default_log_dir=native_entry.hub_log_dir(installer.root),
                            settings_path=native_entry.hub_log_settings_path(installer.root),
                        )
                    )
                )
            )
        )
        self.base_path = base_path
        self.proxy_token = proxy_token
        self.cgi_proxy_token = cgi_proxy_token
        self.socket_group = socket_group
        self.max_concurrent_requests = max(1, int(max_concurrent_requests))
        self.request_timeout_sec = max(1.0, float(request_timeout_sec))
        self.slot_acquire_timeout_sec = max(0.05, float(slot_acquire_timeout_sec))
        self._request_slots = threading.BoundedSemaphore(self.max_concurrent_requests)
        self._bound_unix_socket = False
        self._bound_socket_identity: tuple[int, int] | None = None
        self._owns_notification_center = False
        self._owns_alert_dispatcher = False
        self._owns_internal_notification_server = False
        self._owns_update_center = False
        self.internal_notification_server: InternalNotificationServer | None = None
        effective_state_dir = state_dir
        if effective_state_dir is None:
            effective_state_dir = getattr(installer, "security_state_dir", None) or getattr(
                installer, "hub_state_root", None
            )
        self.state_dir = effective_state_dir
        self.developer_mode = (shared_security_from.developer_mode if shared_security_from
                               else DeveloperModeStore(installer.security_state_dir))
        self.ssl_context = ssl_context
        self.static_asset_cache = (
            shared_security_from.static_asset_cache
            if shared_security_from is not None
            else http_delivery.StaticAssetCache()
        )
        self.hub_updater = shared_security_from.hub_updater if shared_security_from else HubUpdater(installer)
        self.online_catalog = installer.catalog_dir == installer.hub_root / "catalog"
        if shared_security_from is not None and not health_only:
            self.login_concurrency_guard = shared_security_from.login_concurrency_guard
            self.login_limiter = shared_security_from.login_limiter
            self.secret_key = shared_security_from.secret_key
            self.lan_auth = shared_security_from.lan_auth
            self.revocation_store = shared_security_from.revocation_store
            self.alert_dispatcher = shared_security_from.alert_dispatcher
            self.notification_center = shared_security_from.notification_center
            self.operation_coordinator = shared_security_from.operation_coordinator
        else:
            self.login_concurrency_guard = threading.BoundedSemaphore(2)
        if shared_security_from is not None and not health_only:
            pass
        elif health_only:
            self.login_limiter = LoginRateLimiter(trusted_sources_file=None)
            self.secret_key = b""
            self.lan_auth = LanAuthManager(auth_file=None)
            self.revocation_store = BoundedRevocationStore(max_entries=0, backing_file=None)
            self.alert_dispatcher = AlertDispatcher(state_file=None)
            self.notification_center = NotificationCenter(state_file=None)
            self.operation_coordinator = HubOperationCoordinator(state_file=None)
        else:
            self.login_limiter = LoginRateLimiter(
                trusted_sources_file=(effective_state_dir / "trusted-login-sources.json")
                if effective_state_dir
                else None,
            )
            key_material = session_signing_key if session_signing_key is not None else secrets.token_bytes(32)
            self.secret_key = derive_domain_key(key_material, "hub-session-hmac")
            self.lan_auth = LanAuthManager(
                auth_file=(effective_state_dir / "lan-auth.json") if effective_state_dir else None,
            )
            self.revocation_store = BoundedRevocationStore(
                max_entries=1024,
                backing_file=(effective_state_dir / "revoked-sessions.json")
                if effective_state_dir
                else None,
                on_overflow=lambda: self.lan_auth.bump_session_epoch(),
                epoch_provider=lambda: self.lan_auth.session_epoch,
            )
            self.alert_dispatcher = AlertDispatcher(
                state_file=(effective_state_dir / "notification-alerts.json")
                if effective_state_dir
                else None,
                logger=self.logger,
            )
            self.notification_center = NotificationCenter(
                state_file=(effective_state_dir / "notifications-state.json")
                if effective_state_dir
                else None,
                owner_liveness_probe=self._probe_notification_owner_liveness,
                logger=self.logger,
                on_terminal_event=self.alert_dispatcher.enqueue_notification,
            )
            self.operation_coordinator = HubOperationCoordinator(
                state_file=(effective_state_dir / "operations-state.json")
                if effective_state_dir
                else None,
                logger=self.logger,
                on_change=self.notification_center.sync_hub_operation,
            )
            for boot_op in reversed(self.operation_coordinator.list_operations()):
                self.notification_center.sync_hub_operation(boot_op, suppress_dispatch=True)
            self.installer.on_plugin_lifecycle = self._handle_plugin_lifecycle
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
                bool(proxy_token)
                if trusted_proxy is None
                else bool(trusted_proxy)
            )
            bind_addr = address
        super().__init__(bind_addr, HubRequestHandler)
        self.distribution = (shared_security_from.distribution if shared_security_from
                             else PluginDistribution(installer, server=not health_only))
        self.update_center: UpdateCenter | None = (
            shared_security_from.update_center
            if shared_security_from is not None
            else (
                None
                if health_only
                else UpdateCenter(
                    installer=installer,
                    hub_updater=self.hub_updater,
                    distribution=self.distribution,
                    operation_coordinator=self.operation_coordinator,
                    notification_center=self.notification_center,
                    online_catalog=self.online_catalog,
                    logger=self.logger,
                )
            )
        )
        self._owns_update_center = self.update_center is not None and shared_security_from is None
        self.auto_updater = (
            shared_security_from.auto_updater
            if shared_security_from is not None
            else (
                None
                if health_only
                else AutoUpdater(
                    installer=installer,
                    hub_updater=self.hub_updater,
                    distribution=self.distribution,
                    operation_coordinator=self.operation_coordinator,
                    online_catalog=self.online_catalog,
                    update_center=self.update_center,
                    logger=self.logger,
                )
            )
        )
        if self.update_center is not None and shared_security_from is None:
            self.update_center.auto_updater = self.auto_updater
            self.update_center.reconcile_on_boot()
        self.lan_tls_cert_path = Path(lan_tls_cert_path) if lan_tls_cert_path is not None else None
        if lan_tls_port is not None:
            self.lan_tls_port = int(lan_tls_port)
        elif (
            ssl_context is not None
            and not self.is_unix_socket
            and isinstance(self.server_address, tuple)
            and len(self.server_address) >= 2
        ):
            self.lan_tls_port = int(self.server_address[1])
        else:
            self.lan_tls_port = DEFAULT_LAN_TLS_PORT

        self._owns_webapp_proxy = False
        if shared_security_from is not None and not health_only:
            self.lan_internal_proxy_token = shared_security_from.lan_internal_proxy_token
            self.web_app_store = shared_security_from.web_app_store
            self.webapp_proxy = shared_security_from.webapp_proxy
            self.internal_notification_server = shared_security_from.internal_notification_server
        elif health_only:
            self.lan_internal_proxy_token = ""
            self.web_app_store = None
            self.webapp_proxy = None
            self.internal_notification_server = None
        else:
            self.lan_internal_proxy_token = secrets.token_urlsafe(32)
            extra_ports = {self.lan_tls_port}
            if (
                not self.is_unix_socket
                and isinstance(self.server_address, tuple)
                and len(self.server_address) >= 2
                and isinstance(self.server_address[1], int)
                and self.server_address[1] > 0
            ):
                extra_ports.add(int(self.server_address[1]))
            key_mat = session_signing_key if session_signing_key is not None else self.secret_key
            self.web_app_store = WebAppStore(
                hub_root=installer.hub_root,
                nas_root=installer.root,
                user_id=self.user_id,
                allowed_users=self.admin_users,
                cookie_secret=key_mat,
                state_dir=installer.state_dir,
                registry_path=installer.registry.registry_path,
                extra_reserved_ports=extra_ports,
                sync_projections_cb=installer.sync_native_projections,
                logger=self.logger,
            )
            if self.is_unix_socket and self.socket_path is not None:
                proxy_sock = (
                    Path(WEBAPP_PROXY_SOCKET)
                    if self.socket_path == Path(DEFAULT_UNIX_SOCKET)
                    else (self.socket_path.parent / "webapp-proxy.sock")
                )
                self.webapp_proxy = WebAppProxyServer(
                    store=self.web_app_store,
                    owner_uid=self.user_id,
                    allowed_users=self.admin_users,
                    socket_path=proxy_sock,
                    socket_group=self.socket_group,
                    lan_internal_token=self.lan_internal_proxy_token,
                    logger=self.logger,
                )
            else:
                self.webapp_proxy = WebAppProxyServer(
                    store=self.web_app_store,
                    owner_uid=self.user_id,
                    allowed_users=self.admin_users,
                    tcp_bind=("127.0.0.1", 0),
                    lan_internal_token=self.lan_internal_proxy_token,
                    logger=self.logger,
                )
            notif_addr: str | Path | tuple[str, int] | None = internal_notification_socket
            if notif_addr is None and self.is_unix_socket and self.socket_path is not None:
                notif_addr = (
                    Path(DEFAULT_INTERNAL_NOTIFICATION_SOCKET)
                    if self.socket_path == Path(DEFAULT_UNIX_SOCKET)
                    else (self.socket_path.parent / "notifications.sock")
                )
            try:
                if notif_addr is not None:
                    self.internal_notification_server = InternalNotificationServer(
                        notif_addr,
                        center=self.notification_center,
                        logger=self.logger,
                    )
                self.webapp_proxy.start()
                self._owns_webapp_proxy = True
                if self.internal_notification_server is not None:
                    self.internal_notification_server.start()
                    self._owns_internal_notification_server = True
                self.notification_center.start_gc_thread()
                self._owns_notification_center = True
                self.alert_dispatcher.start()
                self._owns_alert_dispatcher = True
            except Exception:
                if (
                    not self._owns_internal_notification_server
                    and self.internal_notification_server is not None
                ):
                    self.internal_notification_server.server_close()
                    self.internal_notification_server = None
                self.server_close()
                raise

    def _handle_plugin_lifecycle(self, plugin_id: str, event: str) -> None:
        self.notification_center.remove_by_owner(
            plugin_id,
            ongoing_only=(event == "stopped"),
        )
        if event == "uninstalled" and getattr(self, "update_center", None) is not None:
            self.update_center.on_plugin_uninstalled(plugin_id)

    def _probe_notification_owner_liveness(
        self,
        plugin_id: str,
        check_service: bool,
    ) -> tuple[bool, bool | None]:
        effective_check_service = check_service
        if effective_check_service:
            for op in self.operation_coordinator.list_operations():
                if (
                    op.get("kind") == "plugin_install"
                    and op.get("target") == plugin_id
                    and op.get("operationStatus") in ("queued", "running")
                ):
                    effective_check_service = False
                    break
        return self.installer.inspect_plugin_liveness(
            plugin_id,
            check_service=effective_check_service,
        )

    def server_bind(self) -> None:
        if self.is_unix_socket and self.socket_path is not None:
            gid = resolve_socket_gid(self.socket_group)
            prepare_unix_socket_path(self.socket_path, socket_group=self.socket_group)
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

    def get_request(self) -> tuple[Any, tuple[str, int]]:
        sock, addr = super().get_request()
        if not isinstance(addr, tuple) or len(addr) < 2:
            addr = ("unix", 0)
        return sock, addr

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._request_slots.acquire(timeout=self.slot_acquire_timeout_sec):
            if self.ssl_context is not None and not self.is_unix_socket:
                # We have not completed TLS; a plaintext HTTP 503 would be
                # misinterpreted as invalid TLS. Do not spawn another handshake.
                self.shutdown_request(request)
            else:
                reject_overloaded_http_request(self, request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._request_slots.release()
            self.shutdown_request(request)
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        wrapped_request = request
        try:
            try:
                request.settimeout(self.request_timeout_sec)
            except OSError:
                pass
            if self.ssl_context is not None and not self.is_unix_socket:
                try:
                    request.settimeout(min(10.0, self.request_timeout_sec))
                    wrapped_request = self.ssl_context.wrap_socket(request, server_side=True)
                    wrapped_request.settimeout(self.request_timeout_sec)
                except (ssl.SSLError, OSError):
                    self.shutdown_request(request)
                    return
            super().process_request_thread(wrapped_request, client_address)
        finally:
            self._request_slots.release()

    def server_close(self) -> None:
        try:
            if getattr(self, "_owns_update_center", False) and getattr(self, "update_center", None) is not None:
                self.update_center.stop()
            if getattr(self, "_owns_alert_dispatcher", False) and getattr(self, "alert_dispatcher", None) is not None:
                self.alert_dispatcher.stop()
            if getattr(self, "_owns_notification_center", False) and getattr(self, "notification_center", None) is not None:
                self.notification_center.stop_gc_thread()
            if (
                getattr(self, "_owns_internal_notification_server", False)
                and getattr(self, "internal_notification_server", None) is not None
            ):
                self.internal_notification_server.stop()
            if getattr(self, "_owns_webapp_proxy", False) and getattr(self, "webapp_proxy", None) is not None:
                self.webapp_proxy.stop()
        finally:
            super().server_close()
            if self.socket_path is not None and self._bound_unix_socket:
                self._bound_unix_socket = False
                try:
                    st = os.lstat(self.socket_path)
                    if stat.S_ISSOCK(st.st_mode) and (
                        self._bound_socket_identity is None
                        or (int(st.st_dev), int(st.st_ino)) == self._bound_socket_identity
                    ):
                        self.socket_path.unlink()
                except OSError:
                    pass


class HubUnixWebServer(HubWebServer):
    """Permission-isolated Unix domain socket HTTP server for Nginx reverse proxy."""

    def __init__(
        self,
        socket_path: str | Path,
        installer: HubInstaller,
        *,
        base_path: str = "/",
        admin_users: set[str] | None = None,
        proxy_token: str | None = None,
        cgi_proxy_token: str | None = None,
        socket_group: str | int | None = None,
        require_account_header: bool = False,
        session_signing_key: bytes | None = None,
        state_dir: Path | None = None,
        lan_tls_cert_path: Path | None = None,
        lan_tls_port: int | None = None,
        internal_notification_socket: str | Path | tuple[str, int] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        super().__init__(
            Path(socket_path),
            installer=installer,
            base_path=base_path,
            admin_users=admin_users,
            trusted_proxy=True,
            proxy_token=proxy_token,
            cgi_proxy_token=cgi_proxy_token,
            socket_group=socket_group,
            require_account_header=require_account_header,
            session_signing_key=session_signing_key,
            state_dir=state_dir,
            lan_tls_cert_path=lan_tls_cert_path,
            lan_tls_port=lan_tls_port,
            internal_notification_socket=internal_notification_socket,
            logger=logger,
        )


class HubRequestHandler(ZeroTrustHttpHandlerMixin, BaseHTTPRequestHandler):
    server_version = f"XiaomiNASPluginHub/{HUB_VERSION}"

    @property
    def hub_server(self) -> HubWebServer:
        return self.server  # type: ignore[return-value]

    def _auto_updater(self) -> AutoUpdater | None:
        return getattr(getattr(self, "server", None), "auto_updater", None)

    def _send_bytes(
        self,
        status: int,
        payload: bytes | BinaryIO,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
        csp: str | None = None,
        content_length: int | None = None,
        *,
        precompressed_gzip: bytes | None = None,
    ) -> None:
        is_bytes = isinstance(payload, (bytes, bytearray, memoryview))
        if not is_bytes and (content_length is None or content_length < 0):
            raise ValueError("streaming response requires known length")
        safe_content_type = validate_http_header_part(content_type, label="Content-Type")
        effective_extra: dict[str, str] = dict(extra_headers) if extra_headers else {}
        body_bytes: bytes | None = None
        if is_bytes:
            body_bytes, effective_extra = http_delivery.negotiate_payload_delivery(
                int(status),
                payload,
                safe_content_type,
                effective_extra,
                http_delivery.handler_header_values(self, "Accept-Encoding"),
                precompressed_gzip=precompressed_gzip,
            )
        safe_extra = [
            (
                validate_http_header_part(header_name, label="header name"),
                validate_http_header_part(header_val, label="header value"),
            )
            for header_name, header_val in effective_extra.items()
        ]
        has_cache_control = any(name.lower() == "cache-control" for name, _ in safe_extra)
        status_int = int(status)
        bodyless_status = status_int in (204, 304)
        is_head = getattr(self, "command", "GET") == "HEAD"
        self.send_response(status)
        self.send_header("Content-Type", safe_content_type)
        if not bodyless_status:
            self.send_header("Content-Length", str(len(body_bytes) if body_bytes is not None else content_length))
        if not has_cache_control:
            self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header(
            "Content-Security-Policy",
            csp
            or "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'self'",
        )
        for header_name, header_val in safe_extra:
            self.send_header(header_name, header_val)
        try:
            self.end_headers()
            if bodyless_status or is_head:
                return
            if body_bytes is not None:
                self.wfile.write(body_bytes)
            else:
                while chunk := payload.read(64 * 1024):
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True

    def _current_entrypoint_channel(self) -> str:
        return "app_proxy" if self._is_trusted_proxy() else "lan_direct"

    def _issue_session(self, channel: str | None = None, *, epoch: int | None = None) -> tuple[str, str]:
        expires = int(time.time()) + SESSION_TTL_SECONDS
        effective_channel = self._current_entrypoint_channel() if channel is None else channel
        # Hub tokens include a 5th session_epoch payload part so password/revocation rotation invalidates prior sessions across all channels.
        session_epoch = self.hub_server.lan_auth.session_epoch if epoch is None else epoch
        body = (
            f"{expires}.{self.hub_server.user_id}.{effective_channel}.{session_epoch}.{secrets.token_urlsafe(24)}"
        )
        token = f"{body}.{self._sign_text(body)}"
        csrf = self._sign_text(f"csrf:{token}")
        return token, csrf

    def _extract_session_token(self) -> str | None:
        hdr = self.headers.get("X-Hub-Session", "").strip()
        if hdr:
            return hdr
        return extract_cookie_value(self.headers.get("Cookie", ""), COOKIE_NAME)

    def _is_matching_route_user(self) -> bool:
        _, _, route_user = normalize_hub_route(getattr(self, "path", "/"))
        if route_user is not None and route_user not in {
            self.hub_server.user_id,
            self.hub_server.uid_num,
        }:
            return False
        return account_in_admin_users(self.hub_server.user_id, self.hub_server.admin_users)

    def _has_valid_cgi_proxy_token(self) -> bool:
        if not self.hub_server.trusted_proxy:
            return False
        expected = self.hub_server.cgi_proxy_token or self.hub_server.proxy_token
        if not expected:
            return False
        if self.headers.get("X-Xiaomi-LAN-Proxy-Token") is not None:
            return False
        native_vals = self._header_values("X-Xiaomi-Proxy-Token")
        if len(native_vals) != 1:
            return False
        provided = native_vals[0].strip()
        return bool(provided) and secrets.compare_digest(
            provided.encode("utf-8"),
            str(expected).encode("utf-8"),
        )

    def _is_lan_panel(self) -> bool:
        srv = self.hub_server
        return not (srv.is_unix_socket or srv.trusted_proxy or srv.health_only)

    def _is_trusted_proxy(self) -> bool:
        if not self.hub_server.trusted_proxy:
            return False
        if self.headers.get("X-Xiaomi-LAN-Proxy-Token") is not None:
            return False
        if self.headers.get("X-Xiaomi-Authenticated-User") is not None:
            return self._has_valid_cgi_proxy_token()
        if self.hub_server.proxy_token:
            return self._has_valid_proxy_token()
        return True

    def _verify_session(self) -> dict[str, Any] | None:
        if getattr(getattr(self, "server", None), "health_only", False):
            return None
        if not self._is_matching_route_user():
            return None
        token = self._extract_session_token()
        if not token or len(token) > 320 or not token.isascii():
            return None
        rev_store = getattr(self.hub_server, "revocation_store", None)
        if rev_store is not None and rev_store.is_revoked(token):
            return None
        try:
            body, sig = token.rsplit(".", 1)
            parts = body.split(".")
            if len(parts) != 5:
                return None
            expires_str, token_user, channel, epoch_str, _nonce = parts
            expires = int(expires_str)
            token_epoch = int(epoch_str)
        except (ValueError, TypeError):
            return None
        if token_user != self.hub_server.user_id:
            return None
        if expires < int(time.time()):
            return None
        if not secrets.compare_digest(self._sign_text(body).encode("utf-8"), sig.encode("utf-8")):
            return None
        if channel == "app_proxy":
            if not (self._is_trusted_proxy() and not self._has_conflicting_client_identity()):
                return None
        elif channel in ("lan_direct", "lan_setup"):
            if not self._is_lan_panel() or self._has_conflicting_client_identity():
                return None
        else:
            return None
        needs_password, current_epoch = self.hub_server.lan_auth.session_guard_snapshot()
        if channel in ("lan_direct", "lan_setup") and needs_password != (channel == "lan_setup"):
            return None
        if token_epoch != current_epoch:
            return None
        return {
            "token": token,
            "csrf": self._sign_text(f"csrf:{token}"),
            "expires": expires,
            "channel": channel,
            "epoch": token_epoch,
        }

    def _source_fingerprint(self) -> str:
        ip = self._effective_client_ip()
        ua = self.headers.get("User-Agent", "").strip()[:48]
        return f"{ip}|{ua}"

    def _require_auth(
        self,
        mutate: bool = False,
        allow_password_setup: bool = False,
        record_activity: bool = True,
    ) -> dict[str, Any] | None:
        srv = getattr(self, "server", None)
        if getattr(srv, "health_only", False):
            if mutate:
                self._drain_small_request_body()
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "errorCode": "HEALTH_PORT_ISOLATED", "error": "探活监听端口不提供管理接口"},
            )
            return None
        if self._has_conflicting_client_identity():
            if mutate:
                self._drain_small_request_body()
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "error": "当前账号无插件中心管理权限"},
            )
            return None
        sess = self._verify_session()
        if sess is None:
            if mutate:
                self._drain_small_request_body()
            self._send_json(
                HTTPStatus.UNAUTHORIZED,
                {"ok": False, "error": "请从小米智能存储客户端重新打开插件中心"},
            )
            return None
        if sess.get("channel") == "lan_setup" and not allow_password_setup:
            if mutate:
                self._drain_small_request_body()
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "errorCode": "PASSWORD_RESET_REQUIRED", "error": "请先设置管理密码"})
            return None
        if mutate:
            if not self._check_same_origin_headers():
                self._drain_small_request_body()
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"ok": False, "errorCode": "CROSS_ORIGIN_DENIED", "error": "拒绝跨源状态变更请求"},
                )
                return None
            provided_csrf = self.headers.get("X-CSRF-Token", "").strip()
            if not provided_csrf or not secrets.compare_digest(
                str(sess["csrf"]).encode("utf-8"),
                provided_csrf.encode("utf-8"),
            ):
                self._drain_small_request_body()
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"ok": False, "error": "安全令牌已失效，请刷新页面后重试"},
                )
                return None
        if record_activity:
            auto_updater = self._auto_updater()
            if auto_updater is not None:
                auto_updater.record_hub_activity()
        return sess

    def _resolve_static(self, base_dir: Path, rel_url: str) -> Path | None:
        rel_clean = unquote(rel_url).lstrip("/")
        if "\x00" in rel_clean:
            return None
        try:
            resolved_base = base_dir.resolve()
            base_norm = os.path.normpath(str(resolved_base))
            base_prefix = base_norm if base_norm.endswith(os.sep) else base_norm + os.sep
            joined_norm = os.path.normpath(os.path.join(base_norm, rel_clean))
            if not joined_norm.startswith(base_prefix):
                return None
            candidate = Path(joined_norm).resolve()
            candidate_norm = os.path.normpath(str(candidate))
            if not candidate_norm.startswith(base_prefix):
                return None
            candidate.relative_to(resolved_base)
        except (ValueError, OSError):
            return None
        if base_dir == WEB_DIR and os.path.normcase(str(candidate)) == os.path.normcase(
            str((WEB_DIR / "index.html").resolve())
        ):
            return None
        return candidate if candidate.is_file() else None

    def _serve_index_html(self, base_prefix: str) -> None:
        if self._has_conflicting_client_identity():
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "error": "当前账号无插件中心管理权限"},
            )
            return
        if self._is_lan_panel():
            try:
                self.hub_server.lan_auth.refresh_from_disk()
            except SecurityBoundaryError as exc:
                self._send_json(exc.status, {"ok": False, "errorCode": exc.code, "error": exc.message})
                return
        sess = self._verify_session()
        new_token: str | None = None
        if sess is None:
            if self._is_trusted_client():
                new_token, csrf = self._issue_session()
            elif self._is_lan_panel():
                needs_password, epoch = self.hub_server.lan_auth.session_guard_snapshot()
                if needs_password:
                    new_token, csrf = self._issue_session("lan_setup", epoch=epoch)
            if new_token:
                sess = {"token": new_token, "csrf": csrf}
        auto_updater = self._auto_updater()
        if sess is not None and sess.get("channel") != "lan_setup" and auto_updater is not None:
            auto_updater.record_hub_activity()
        csrf_val = str(sess["csrf"]) if sess is not None else ""
        sess_val = str(sess["token"]) if sess is not None else ""
        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        html = html.replace("__CSRF_TOKEN__", csrf_val).replace("__SESSION_TOKEN__", sess_val)
        headers: dict[str, str] = {}
        if new_token:
            headers["Set-Cookie"] = self._session_cookie(new_token, base_prefix)
        self._send_bytes(
            HTTPStatus.OK,
            html.encode("utf-8"),
            "text/html; charset=utf-8",
            headers,
            csp=(
                "default-src 'self'; img-src 'self' data:; media-src 'self' blob:; "
                "style-src 'self'; script-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'self'"
            ),
        )

    def _session_cookie(self, token: str, base_prefix: str) -> str:
        return f"{COOKIE_NAME}={token}; Path={self._cookie_path_for(base_prefix)}; HttpOnly; SameSite=Strict; Secure; Max-Age={SESSION_TTL_SECONDS}"

    def _send_lan_session(self, base_prefix: str, epoch: int) -> None:
        session, csrf = self._issue_session(channel="lan_direct", epoch=epoch)
        self._send_json(
            HTTPStatus.OK,
            {"ok": True, "userId": self.hub_server.user_id, "sessionToken": session, "csrfToken": csrf},
            {"Set-Cookie": self._session_cookie(session, base_prefix)},
        )

    def _cookie_path_for(self, base_prefix: str) -> str:
        return (base_prefix + "/") if base_prefix else self.hub_server.base_path

    def _read_exact_body(self, length: int, *, timeout_sec: float = 5.0) -> bytes:
        try:
            raw = read_stream_with_deadline(
                self.rfile,
                getattr(self, "connection", None),
                length,
                timeout_sec=timeout_sec,
            )
        except (OSError, TimeoutError) as exc:
            self.close_connection = True
            raise HubError("Failed to read complete request body") from exc
        if len(raw) != length:
            self.close_connection = True
            raise HubError("Incomplete request body")
        return raw

    def _read_strict_json_dict(
        self,
        *,
        max_bytes: int = 4096,
        allowed_keys: set[str] | None = None,
        reject_duplicates: bool = False,
    ) -> dict[str, Any]:
        if self._header_values("Transfer-Encoding"):
            self.close_connection = True
            raise HubError("Invalid request body length")
        cl_values = self._header_values("Content-Length")
        if len(cl_values) > 1:
            self.close_connection = True
            raise HubError("Invalid request body length")
        raw_cl = cl_values[0].strip() if cl_values else "0"
        if not raw_cl or not raw_cl.isascii() or not raw_cl.isdigit():
            self.close_connection = True
            raise HubError("Invalid request body length")
        content_len = int(raw_cl)
        if content_len <= 0 or content_len > max_bytes:
            if content_len > 0:
                self._drain_small_request_body(max_bytes=65536)
            self.close_connection = True
            raise HubError("Invalid request body length")
        raw = self._read_exact_body(content_len, timeout_sec=5.0)

        def unique_object(pairs):
            obj = dict(pairs)
            if len(obj) != len(pairs):
                raise ValueError("Duplicate JSON field")
            return obj

        try:
            body = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object if reject_duplicates else None)
        except (UnicodeDecodeError, ValueError, RecursionError) as exc:
            raise HubError("Invalid JSON request body") from exc
        if not isinstance(body, dict):
            raise HubError("Invalid JSON request object")
        if allowed_keys is not None:
            extra = set(body.keys()) - allowed_keys
            if extra:
                raise HubError(f"Unexpected request fields: {', '.join(sorted(extra))}")
        return body

    @staticmethod
    def _require_str_field(body: dict[str, Any], field: str, *, required: bool = True) -> str | None:
        if field not in body or body[field] is None:
            if required:
                raise HubError(f"Missing string field {field!r}")
            return None
        val = body[field]
        if not isinstance(val, str):
            raise HubError(f"Field {field!r} must be a string")
        return val

    def _load_installed_manifest(self, app_id: str) -> dict[str, Any] | None:
        if not isinstance(app_id, str) or not PLUGIN_ID_RE.fullmatch(app_id):
            return None
        srv = getattr(self, "server", None)
        if srv is None or not hasattr(srv, "installer"):
            return None
        state_file = srv.installer.state_dir / f"{app_id}.json"
        if state_file.is_symlink() or not state_file.is_file():
            return None
        try:
            state = json.loads(state_file.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            return None
        if not isinstance(state, dict) or state.get("managed") is not True:
            return None
        if _norm_uid(str(state.get("userId") or "")) != _norm_uid(srv.user_id):
            return None
        manifest = state.get("manifest")
        if not isinstance(manifest, dict) or manifest.get("id") != app_id:
            return None
        return manifest

    def _iter_installed_manifests(self) -> list[tuple[str, Path, dict[str, Any]]]:
        srv = getattr(self, "server", None)
        if srv is None or not hasattr(srv, "installer"):
            return []
        state_dir = srv.installer.state_dir
        if state_dir.is_symlink() or not state_dir.is_dir():
            return []
        owner_u = _norm_uid(self.hub_server.user_id)
        found: list[tuple[str, Path, dict[str, Any]]] = []
        for state_file in sorted(state_dir.glob("*.json")):
            if state_file.is_symlink() or not state_file.is_file():
                continue
            try:
                state = json.loads(state_file.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, ValueError):
                continue
            if not isinstance(state, dict) or state.get("managed") is not True:
                continue
            if _norm_uid(str(state.get("userId") or "")) != owner_u:
                continue
            manifest = state.get("manifest")
            if not isinstance(manifest, dict):
                continue
            pid = manifest.get("id")
            if isinstance(pid, str) and PLUGIN_ID_RE.fullmatch(pid) and state_file.stem == pid:
                found.append((pid, state_file, manifest))
        return found

    def _find_internal_socket_bridge(self, req_path: str) -> tuple[str, dict[str, Any], dict[str, Any]] | None:
        if not req_path or not req_path.startswith("/") or "?" in req_path:
            return None
        for pid, _, manifest in self._iter_installed_manifests():
            lan_cfg = resolve_manifest_lan_routing(manifest, app_id=pid)
            for spec in lan_cfg["internalSocketBridges"]:
                if spec["publicPath"] == req_path:
                    return pid, manifest, spec
        return None

    def _serve_lan_plugin(self, base_prefix: str, req_path: str) -> None:
        # The market authenticates every hop, including static files and POSTs.
        # Scoped companion requests on LAN direct are strictly allowlisted by manifest capability.
        self.close_connection = True
        path_parts = req_path.split("/", 3)
        app_id = path_parts[2] if len(path_parts) > 2 else ""
        subpath = ("/" + path_parts[3]) if len(path_parts) > 3 and path_parts[3] else "/"
        app_manifest = self._load_installed_manifest(app_id)
        bridge_cfg = resolve_manifest_bridge(app_manifest, app_id=app_id) if app_manifest is not None else None
        lan_cfg = resolve_manifest_lan_routing(app_manifest, app_id=app_id) if app_manifest is not None else None
        media_relay = lan_cfg["mediaRelay"] if lan_cfg is not None else None
        if app_manifest is not None and media_relay and subpath.startswith(media_relay["pathPrefix"]):
            self._serve_lan_media_relay(app_id, app_manifest, media_relay, subpath)
            return
        if lan_cfg is not None and subpath in lan_cfg["httpsRequiredPaths"] and self.hub_server.ssl_context is None:
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "errorCode": "LAN_HTTPS_REQUIRED"})
            return

        auth_vals = self._header_values("Authorization")
        if len(auth_vals) > 1:
            if self.command == "POST":
                self._drain_small_request_body()
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "errorCode": "DUPLICATE_HEADER"})
            return
        has_bearer = bool(auth_vals and auth_vals[0].strip().lower().startswith("bearer "))
        has_hub_session = bool(self._extract_session_token())

        companion_routes = bridge_cfg["companionRoutes"] if bridge_cfg is not None else frozenset()
        companion_anon_routes = bridge_cfg["companionAnonymousRoutes"] if bridge_cfg is not None else frozenset()

        companion_auth_mode = False
        is_lan_direct_listener = not self.hub_server.is_unix_socket and not self._is_trusted_proxy()
        if is_lan_direct_listener and not has_hub_session:
            if has_bearer:
                if self._has_conflicting_client_identity():
                    if self.command == "POST":
                        self._drain_small_request_body()
                    self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "errorCode": "IDENTITY_FORBIDDEN"})
                    return
                if (self.headers.get("Origin") or "").strip() or (
                    self.headers.get("Sec-Fetch-Site") or ""
                ).strip().lower() == "cross-site":
                    if self.command == "POST":
                        self._drain_small_request_body()
                    self._send_json(
                        HTTPStatus.FORBIDDEN,
                        {"ok": False, "errorCode": "BROWSER_ORIGIN_FORBIDDEN"},
                    )
                    return
                if (self.command, subpath) not in companion_routes:
                    if self.command == "POST":
                        self._drain_small_request_body()
                    self._send_json(
                        HTTPStatus.FORBIDDEN,
                        {"ok": False, "errorCode": "COMPANION_ROUTE_FORBIDDEN"},
                    )
                    return
                companion_auth_mode = True
            elif (
                (self.command, subpath) in companion_anon_routes
                and not self.headers.get("Cookie")
            ):
                if self._has_conflicting_client_identity():
                    self._drain_small_request_body()
                    self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "errorCode": "IDENTITY_FORBIDDEN"})
                    return
                if (self.headers.get("Origin") or "").strip() or (
                    self.headers.get("Sec-Fetch-Site") or ""
                ).strip().lower() == "cross-site":
                    self._drain_small_request_body()
                    self._send_json(
                        HTTPStatus.FORBIDDEN,
                        {"ok": False, "errorCode": "BROWSER_ORIGIN_FORBIDDEN"},
                    )
                    return
                companion_auth_mode = True

        if not companion_auth_mode:
            session = self._require_auth()
            if session is None:
                return
            if session["channel"] != "lan_direct":
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "errorCode": "LAN_SESSION_REQUIRED"})
                return
        if not companion_auth_mode and self.command == "POST" and not self._check_same_origin_headers():
            self._drain_small_request_body()
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "errorCode": "CROSS_ORIGIN_DENIED"})
            return
        owner = self.hub_server.user_id
        env = {
            "USER": owner,
            "REQUEST_URI": f"/plugin/{owner}/pluginhub" + self.path[len(base_prefix):],
            "REQUEST_METHOD": self.command,
            "REMOTE_ADDR": self._effective_client_ip(),
        }
        session_hdr = bridge_cfg["sessionHeader"][1] if bridge_cfg and bridge_cfg["sessionHeader"] else None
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
        installer = self.hub_server.installer
        try:
            status, headers, body = page_request(
                env,
                self.rfile,
                {"user_id": owner, "allowed_users": [owner]},
                state_dir=installer.state_dir,
                nas_root=installer.root,
                proxy_token=self.hub_server.cgi_proxy_token,
                lan_market_prefix=base_prefix,
                companion_auth_mode=companion_auth_mode,
                lan_tls_cert_path=self.hub_server.lan_tls_cert_path,
                lan_tls_port=self.hub_server.lan_tls_port,
            )
        except (OSError, http.client.HTTPException, SecurityBoundaryError):
            self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "errorCode": "PLUGIN_UNAVAILABLE"})
            return
        self.send_response(status)
        has_cache_control = False
        for name, value in headers:
            name_text = str(name)
            value_text = str(value)
            if (
                "\r" in name_text or "\n" in name_text or "\x00" in name_text
                or "\r" in value_text or "\n" in value_text or "\x00" in value_text
            ):
                continue
            if name_text.lower() == "cache-control":
                has_cache_control = True
            self.send_header(
                name_text.replace("\r", "").replace("\n", ""),
                value_text.replace("\r", "").replace("\n", ""),
            )
        if not has_cache_control:
            self.send_header("Cache-Control", "no-store")
        if int(status) not in (204, 304):
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if int(status) not in (204, 304) and self.command != "HEAD":
            self.wfile.write(body)

    def _serve_lan_media_relay(
        self,
        app_id: str,
        app_manifest: dict[str, Any],
        media_relay: dict[str, Any],
        subpath: str,
    ) -> None:
        self.close_connection = True
        if self.command not in ("GET", "HEAD"):
            self.send_error(405)
            return
        session = self._verify_session()
        if not session or session["channel"] != "lan_direct" or self._has_conflicting_client_identity():
            self.send_error(403)
            return
        path_prefix = str(media_relay["pathPrefix"])
        if (
            not isinstance(subpath, str)
            or not subpath.startswith(path_prefix)
            or "\\" in subpath
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in subpath)
            or any(
                not seg or seg in (".", "..") or not re.fullmatch(r"[A-Za-z0-9._%+-]+", seg)
                for seg in subpath[1:].split("/")
            )
        ):
            self.send_error(400, "Invalid media request")
            return
        owner = self.hub_server.user_id
        installer = self.hub_server.installer
        _, token, error = _load_bridged_app_runtime(
            app_id, owner, installer.state_dir, {}, proxy_token=self.hub_server.cgi_proxy_token,
            nas_root=installer.root, lan_market_prefix="",
        )
        if error or not token:
            self.send_error(403)
            return
        headers = {"X-Xiaomi-Authenticated-User": owner, "X-Xiaomi-LAN-Proxy-Token": token}
        allowed_query_keys = frozenset(media_relay.get("queryKeys") or ())
        raw_query = urlparse(self.path).query
        safe_pairs = [
            (k, v)
            for k, v in parse_qsl(raw_query, keep_blank_values=True)
            if k in allowed_query_keys and not any(ord(ch) < 32 or ord(ch) == 127 for ch in v)
        ]
        safe_query = urlencode(safe_pairs)
        target_path = f"/apps/{app_id}" + subpath + (f"?{safe_query}" if safe_query else "")
        conn = UnixConnection("localhost", timeout=300, socket_path=plugin_socket_path(app_id, app_manifest))
        relay_media_stream(self, conn, target_path, headers)

    def _serve_webapp_shell(self, base_prefix: str, req_path: str) -> None:
        self.close_connection = True
        if not self._is_trusted_client() or self._has_conflicting_client_identity():
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "errorCode": "FORBIDDEN", "error": "仅受信任原生入口可访问薄壳页"})
            return
        match = re.fullmatch(r"/web-apps/(xmhubweb[0-9]+)/shell(/.*)?", req_path)
        store = self.hub_server.web_app_store
        if not match or store is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return
        key = match[1]
        subpath = match[2] or "/"
        card = store.get_app(key)
        if card is None or card.get("pinned") is not True:
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "errorCode": "WEB_APP_NOT_PROJECTED", "error": "自定义 Web 卡片未启用原生投影"})
            return

        shell_prefix = f"{base_prefix}/web-apps/{key}/shell"
        cookie_hdr: str | None = None
        if card["openMode"] != "redirect":
            tok, max_age = store.mint_cookie_token(self.hub_server.user_id, card)
            cookie_hdr = (
                f"{WEB_APP_COOKIE_PREFIX}{card['id']}={tok}; "
                f"Path={shell_prefix}/app/; HttpOnly; Secure; SameSite=None; Partitioned; Max-Age={max_age}"
            )

        if subpath in ("/", "/index.html"):
            shell_html_path = WEB_DIR / "webapp-shell.html"
            if not shell_html_path.is_file():
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "webapp-shell missing"})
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
            self._send_bytes(
                HTTPStatus.OK,
                html_body.encode("utf-8"),
                "text/html; charset=utf-8",
                extra,
                csp=csp,
            )
            return

        if subpath == "/shell-status":
            public_app = store.serialize_public_app(card, self.hub_server.uid_num)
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
            self._send_json(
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
                self._send_bytes(HTTPStatus.OK, icon_bytes, "image/png")
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return

        if subpath in ("/webapp-shell.js", "/webapp-shell.css", "/theme-init.js", "/styles.css"):
            target = self._resolve_static(WEB_DIR, subpath)
            if target is not None:
                mime = "application/javascript; charset=utf-8" if subpath.endswith(".js") else "text/css; charset=utf-8"
                if http_delivery.send_static_file(self, target, content_type=mime):
                    return

        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})

    def _serve_lan_webapp_proxy(self, base_prefix: str, req_path: str) -> None:
        self.close_connection = True
        srv = self.hub_server
        proxy = getattr(srv, "webapp_proxy", None)
        store = getattr(srv, "web_app_store", None)
        if srv.health_only or proxy is None or store is None:
            if self.command in ("POST", "PUT", "PATCH", "DELETE"):
                self._drain_small_request_body()
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "errorCode": "WEB_APP_NOT_AVAILABLE"})
            return

        session = self._verify_session()
        if not session or session.get("channel") != "lan_direct" or self._has_conflicting_client_identity():
            if self.command in ("POST", "PUT", "PATCH", "DELETE"):
                self._drain_small_request_body()
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "errorCode": "LAN_SESSION_REQUIRED"})
            return

        is_ws = self.headers.get("Upgrade", "").strip().lower() == "websocket"
        if (self.command in ("POST", "PUT", "PATCH", "DELETE") or is_ws) and not self._check_same_origin_headers():
            self._drain_small_request_body()
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "errorCode": "CROSS_ORIGIN_DENIED"})
            return

        match = re.fullmatch(r"/web-apps/(xmhubweb[0-9]+)/app(/.*)?", req_path)
        if not match:
            if self.command in ("POST", "PUT", "PATCH", "DELETE"):
                self._drain_small_request_body()
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "errorCode": "WEB_APP_NOT_FOUND"})
            return
        key = match[1]
        rest_path = match[2] or ""
        card = store.get_app(key)
        if card is None or card["openMode"] == "redirect":
            if self.command in ("POST", "PUT", "PATCH", "DELETE"):
                self._drain_small_request_body()
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "errorCode": "WEB_APP_NOT_AVAILABLE"})
            return

        if any(ord(c) < 32 or ord(c) == 127 for c in self.path) or "\\" in self.path:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "errorCode": "INVALID_URL"})
            return
        try:
            parsed = urlsplit(self.path)
        except ValueError:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "errorCode": "INVALID_URL"})
            return
        if parsed.scheme or parsed.netloc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "errorCode": "INVALID_URL"})
            return

        te_vals = [v.strip().lower() for v in self._header_values("Transfer-Encoding") if v.strip()]
        cl_vals = [v.strip() for v in self._header_values("Content-Length") if v.strip()]
        if te_vals and cl_vals:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "errorCode": "INVALID_REQUEST"})
            return
        if te_vals and te_vals != ["chunked"]:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "errorCode": "INVALID_REQUEST"})
            return
        req_len: int | None = None
        if cl_vals:
            if len(set(cl_vals)) > 1 or not cl_vals[0].isascii() or not cl_vals[0].isdigit():
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "errorCode": "INVALID_REQUEST"})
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
            self._send_json(HTTPStatus.BAD_GATEWAY, {"ok": False, "errorCode": "PROXY_UNAVAILABLE"})
            return

        is_ws = (self.headers.get("Upgrade") or "").strip().lower() == "websocket"
        upstream_target = f"/web-apps/{key}/app{rest_path}" + (f"?{parsed.query}" if parsed.query else "")
        public_app_prefix = f"{base_prefix}/web-apps/{key}/app"

        fwd_headers: list[tuple[str, str]] = []
        for k, v in self.headers.items():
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
                f"{self.command} {upstream_target} HTTP/1.1\r\n"
                + "\r\n".join(f"{k}: {v}" for k, v in fwd_headers)
                + "\r\n\r\n"
            ).encode("latin-1")
            proxy_sock.sendall(head_bytes)

            if not is_ws:
                if te_vals:
                    while True:
                        size_line = self.rfile.readline(4096)
                        if not size_line:
                            raise OSError("Incomplete chunked request")
                        proxy_sock.sendall(size_line)
                        chunk_sz = int(size_line.split(b";", 1)[0].strip(), 16)
                        if chunk_sz == 0:
                            while True:
                                tr = self.rfile.readline(4096)
                                proxy_sock.sendall(tr)
                                if tr in (b"\r\n", b"\n", b""):
                                    break
                            break
                        rem = chunk_sz + 2
                        while rem > 0:
                            buf = self.rfile.read(min(65536, rem))
                            if not buf:
                                raise OSError("Incomplete chunked body")
                            proxy_sock.sendall(buf)
                            rem -= len(buf)
                elif req_len and req_len > 0:
                    rem = req_len
                    while rem > 0:
                        buf = self.rfile.read(min(65536, rem))
                        if not buf:
                            raise OSError("Incomplete request body")
                        proxy_sock.sendall(buf)
                        rem -= len(buf)

                while True:
                    chunk = proxy_sock.recv(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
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
                self._send_json(HTTPStatus.BAD_GATEWAY, {"ok": False, "errorCode": "BAD_GATEWAY"})
                return
            head_part = bytes(resp_buf[: sep_idx + 4])
            tail_part = bytes(resp_buf[sep_idx + 4 :])
            self.wfile.write(head_part)
            if tail_part:
                self.wfile.write(tail_part)
            self.wfile.flush()

            status_line = head_part.split(b"\r\n", 1)[0]
            if not status_line.startswith(b"HTTP/1.1 101"):
                while True:
                    extra = proxy_sock.recv(65536)
                    if not extra:
                        break
                    self.wfile.write(extra)
                    self.wfile.flush()
                return

            client_conn = self.connection
            orig_timeout = client_conn.gettimeout()
            client_conn.setblocking(False)
            try:
                buffered_req = self.rfile.read1(65536)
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
                        data = self.rfile.read1(65536)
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
                    self.wfile.write(down)
                    self.wfile.flush()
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

    def do_HEAD(self) -> None:
        if any(ord(c) < 32 or ord(c) == 127 for c in self.path):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "errorCode": "INVALID_URL", "error": "请求路径格式无效"},
            )
            return
        base, path, _ = normalize_hub_route(self.path)
        if getattr(getattr(self, "server", None), "health_only", False):
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "errorCode": "HEALTH_PORT_ISOLATED", "error": "探活监听端口仅开放 /healthz"},
            )
            return
        if path.startswith("/apps/"):
            path_parts = path.split("/", 3)
            head_app_id = path_parts[2] if len(path_parts) > 2 else ""
            head_subpath = ("/" + path_parts[3]) if len(path_parts) > 3 and path_parts[3] else "/"
            head_manifest = self._load_installed_manifest(head_app_id)
            head_media = (
                resolve_manifest_lan_routing(head_manifest, app_id=head_app_id)["mediaRelay"]
                if head_manifest is not None
                else None
            )
            allow_head_media = bool(
                head_media
                and head_media.get("allowHeadUnderPrefix")
                and head_subpath.startswith(head_media["pathPrefix"])
            )
            if allow_head_media or "/api/" not in path:
                self._serve_lan_plugin(base, path)
                return
        if re.fullmatch(r"/web-apps/(?:xmhubweb[0-9]+)/app(?:/.*)?", path):
            self._serve_lan_webapp_proxy(base, path)
            return
        if not path.startswith(("/api/", "/catalog/", "/web-apps/")) and path not in ("/", "/index.html", "/healthz"):
            target = self._resolve_static(WEB_DIR, path)
            if target is not None and http_delivery.send_static_file(self, target):
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return
        self.send_error(501, "Unsupported method ('HEAD')")

    def do_PUT(self) -> None:
        base, path, _ = normalize_hub_route(self.path)
        if re.fullmatch(r"/web-apps/(?:xmhubweb[0-9]+)/app(?:/.*)?", path):
            self._serve_lan_webapp_proxy(base, path)
        else:
            self._drain_small_request_body()
            self.send_error(HTTPStatus.NOT_IMPLEMENTED, "Unsupported method ('PUT')")

    def do_PATCH(self) -> None:
        base, path, _ = normalize_hub_route(self.path)
        if re.fullmatch(r"/web-apps/(?:xmhubweb[0-9]+)/app(?:/.*)?", path):
            self._serve_lan_webapp_proxy(base, path)
        else:
            self._drain_small_request_body()
            self.send_error(HTTPStatus.NOT_IMPLEMENTED, "Unsupported method ('PATCH')")

    def do_DELETE(self) -> None:
        base, path, _ = normalize_hub_route(self.path)
        if re.fullmatch(r"/web-apps/(?:xmhubweb[0-9]+)/app(?:/.*)?", path):
            self._serve_lan_webapp_proxy(base, path)
        else:
            self._drain_small_request_body()
            self.send_error(HTTPStatus.NOT_IMPLEMENTED, "Unsupported method ('DELETE')")

    def _serve_internal_socket_bridge(
        self,
        app_id: str,
        app_manifest: dict[str, Any],
        bridge_spec: dict[str, Any],
    ) -> None:
        # This separate LAN grant authorizes one read. Never forward browser
        # credentials, an owner identity, a user-selected URL, or a method.
        srv = self.hub_server
        if (
            srv.is_unix_socket
            or srv.health_only
            or (bridge_spec.get("requireHttps", True) and srv.ssl_context is None)
            or srv.trusted_proxy
        ):
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False})
            return
        allowed_origins = tuple([origin] for origin in bridge_spec["allowedOrigins"])
        origins = self._header_values("Origin")
        if origins and origins not in allowed_origins:
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "errorCode": "ORIGIN_FORBIDDEN"})
            return
        cors = {"Access-Control-Allow-Origin": origins[0], "Vary": "Origin"} if origins else {}
        key_header = str(bridge_spec["keyHeader"])
        bridge_method = str(bridge_spec["method"])
        if self.command == "OPTIONS":
            method = self._header_values("Access-Control-Request-Method")
            requested = self._header_values("Access-Control-Request-Headers")
            if not cors or method != [bridge_method] or [v.strip().lower() for v in requested] != [key_header.lower()]:
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False})
                return
            cors.update({"Access-Control-Allow-Methods": bridge_method, "Access-Control-Allow-Headers": key_header,
                         "Access-Control-Max-Age": "300"})
            if self.headers.get("Access-Control-Request-Private-Network") == "true":
                cors["Access-Control-Allow-Private-Network"] = "true"
            self._send_bytes(HTTPStatus.NO_CONTENT, b"", "application/json", cors)
            return
        keys = self._header_values(key_header)
        key_re = _BRIDGE_KEY_FORMAT_REGEXES[bridge_spec["keyFormat"]]
        if len(keys) != 1 or not key_re.fullmatch(keys[0]):
            self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "errorCode": bridge_spec["errorCode"]}, cors)
            return
        upstream = UnixConnection(
            "localhost",
            timeout=int(bridge_spec["timeoutSeconds"]),
            socket_path=plugin_socket_path(app_id, app_manifest),
        )
        try:
            upstream.request(bridge_method, str(bridge_spec["upstreamPath"]), headers={key_header: keys[0]})
            response = upstream.getresponse()
            self._send_bytes(response.status, response.read(), "application/json; charset=utf-8", cors)
        except (OSError, http.client.HTTPException):
            self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "errorCode": "PLUGIN_UNAVAILABLE"}, cors)
        finally:
            upstream.close()

    def do_OPTIONS(self) -> None:
        if internal_bridge := self._find_internal_socket_bridge(self.path):
            self._serve_internal_socket_bridge(*internal_bridge)
            return
        base, path, _ = normalize_hub_route(self.path)
        if re.fullmatch(r"/web-apps/(?:xmhubweb[0-9]+)/app(?:/.*)?", path):
            self._serve_lan_webapp_proxy(base, path)
        else:
            self.send_error(HTTPStatus.NOT_IMPLEMENTED, "Unsupported method ('OPTIONS')")

    def do_GET(self) -> None:
        if internal_bridge := self._find_internal_socket_bridge(self.path):
            self._serve_internal_socket_bridge(*internal_bridge)
            return
        if any(ord(c) < 32 or ord(c) == 127 for c in self.path):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "errorCode": "INVALID_URL", "error": "请求路径格式无效"},
            )
            return
        try:
            parsed_raw = urlparse(self.path)
        except ValueError:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "errorCode": "INVALID_URL", "error": "请求路径格式无效"},
            )
            return
        try:
            base_prefix, req_path, _ = normalize_hub_route(self.path)
            if req_path == "/healthz":
                self._send_json(HTTPStatus.OK, {"ok": True, "service": "xiaomi-nas-plugin-hub"})
                return
            if getattr(getattr(self, "server", None), "health_only", False):
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"ok": False, "errorCode": "HEALTH_PORT_ISOLATED", "error": "探活监听端口仅开放 /healthz"},
                )
                return
            auto_updater = self._auto_updater()
            if auto_updater is not None:
                auto_updater.begin_user_request()
            try:
                self._dispatch_get(base_prefix, req_path, parsed_raw, auto_updater)
            finally:
                if auto_updater is not None:
                    auto_updater.end_user_request()
        except Exception:
            log_utils.log_event(
                self._logger(),
                logging.ERROR,
                "http_unhandled_exception",
                method=getattr(self, "command", "GET"),
                path=log_utils.sanitize_route_path(getattr(self, "path", "/")),
                exc_info=True,
            )
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"ok": False, "errorCode": "INTERNAL_ERROR", "error": "内部服务处理异常，请稍后重试"},
                _skip_error_log=True,
            )

    def _dispatch_get(
        self,
        base_prefix: str,
        req_path: str,
        parsed_raw: Any,
        auto_updater: Any,
    ) -> None:
        if req_path.startswith("/apps/"):
            self._serve_lan_plugin(base_prefix, req_path)
            return
        if re.fullmatch(r"/web-apps/(?:xmhubweb[0-9]+)/app(?:/.*)?", req_path):
            self._serve_lan_webapp_proxy(base_prefix, req_path)
            return
        if re.fullmatch(r"/web-apps/(?:xmhubweb[0-9]+)/shell(?:/.*)?", req_path):
            self._serve_webapp_shell(base_prefix, req_path)
            return
        if base_prefix and parsed_raw.path == base_prefix:
            if self._has_conflicting_client_identity():
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"ok": False, "error": "当前账号无插件中心管理权限"},
                )
                return
            safe_query = "".join(c for c in parsed_raw.query if ord(c) >= 32 and ord(c) != 127)
            redirect_target = f"{base_prefix}/" + (f"?{safe_query}" if safe_query else "")
            self._send_bytes(
                HTTPStatus.FOUND,
                b"",
                "text/plain; charset=utf-8",
                {"Location": redirect_target},
            )
            return
        if req_path in ("/", "/index.html"):
            self._serve_index_html(base_prefix)
            return
        if req_path == "/favicon.ico":
            target = self._resolve_static(WEB_DIR, "/icon.png")
            if target is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
                return
            self._send_bytes(HTTPStatus.OK, target.read_bytes(), "image/png")
            return
        if req_path == "/api/status":
            if not self._require_auth(mutate=False):
                return
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "service": "xiaomi-nas-plugin-hub",
                    "version": HUB_VERSION,
                    "mode": "active",
                },
            )
            return
        if req_path == "/api/updates":
            if self._require_auth(mutate=False):
                uc = self.hub_server.update_center
                if uc is None:
                    self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": "更新中心未启用"})
                else:
                    try:
                        snap = uc.snapshot(trigger_background_refresh=self.hub_server.online_catalog)
                    except SecurityBoundaryError as exc:
                        self._send_json(exc.status, {"ok": False, "errorCode": exc.code, "error": exc.message})
                    else:
                        self._send_json(HTTPStatus.OK, {"ok": True, **snap})
            return
        if req_path == "/api/hub-update":
            if self._require_auth(mutate=False):
                try:
                    update = self.hub_server.hub_updater.status()
                except SecurityBoundaryError as exc:
                    self._send_json(exc.status, {"ok": False, "errorCode": exc.code, "error": exc.message})
                else:
                    self._send_json(HTTPStatus.OK, {"ok": True, **update})
            return
        if req_path == "/api/developer-mode":
            if self._require_auth(mutate=False):
                self._send_json(HTTPStatus.OK, {"ok": True, "developerMode": self.hub_server.developer_mode.get_status()})
            return
        if req_path == "/api/auth/security":
            sess = self._require_auth(mutate=False)
            if not sess:
                return
            try:
                self.hub_server.lan_auth.refresh_from_disk()
            except SecurityBoundaryError as exc:
                self._send_json(exc.status, {"ok": False, "errorCode": exc.code, "error": exc.message})
                return
            payload: dict[str, Any] = {
                "ok": True,
                **self.hub_server.lan_auth.public_status(),
            }
            extra_headers: dict[str, str] | None = None
            if (
                sess.get("channel") == "app_proxy"
                and sess.get("epoch") != self.hub_server.lan_auth.session_epoch
                and self._is_trusted_client()
            ):
                new_token, new_csrf = self._issue_session("app_proxy")
                payload["sessionToken"] = new_token
                payload["csrfToken"] = new_csrf
                extra_headers = {"Set-Cookie": self._session_cookie(new_token, base_prefix)}
            self._send_json(HTTPStatus.OK, payload, extra_headers)
            return
        if req_path == "/api/sources":
            if self._require_auth(mutate=False):
                self._send_json(HTTPStatus.OK, {"ok": True, "sources": self.hub_server.distribution.source_list()})
            return
        if req_path == "/api/catalog":
            session = self._require_auth(mutate=False)
            if not session:
                return
            try:
                source, source_error = self.hub_server.distribution.catalog(cached=True) if self.hub_server.online_catalog else (None, None)
                prefix = base_prefix if session["channel"] == "lan_direct" else None
                uc = self.hub_server.update_center
                ignore_rules = uc.get_ignore_rules() if uc is not None else None
                status_data = self.hub_server.installer.catalog_status(
                    market_prefix=prefix,
                    verified_catalog=source,
                    ignore_rules=ignore_rules,
                )
                if source is not None:
                    status_data["sourcesRefreshing"] = source["sourcesRefreshing"]
                if source_error:
                    status_data["sourceError"] = source_error
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "catalog": status_data,
                        "operations": self.hub_server.operation_coordinator.list_operations(),
                    },
                )
            except HubError:
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {
                        "ok": False,
                        "errorCode": "CATALOG_LOAD_FAILED",
                        "error": "插件目录校验或加载失败，请检查宿主机插件仓库签名与配置",
                    },
                )
            return
        if req_path == "/api/plugin/info":
            session = self._require_auth(mutate=False)
            if not session:
                return
            raw_ids = parse_qs(parsed_raw.query).get("id") or []
            pkg_id = raw_ids[0].strip() if raw_ids else ""
            try:
                market_prefix = base_prefix if session["channel"] == "lan_direct" else None
                source = self.hub_server.distribution.catalog(cached=True)[0] if self.hub_server.online_catalog else None
                info = self.hub_server.installer.plugin_info(pkg_id, market_prefix=market_prefix, verified_catalog=source)
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "plugin": info},
                )
            except HubError as exc:
                self._send_json(
                    exc.status_code or HTTPStatus.BAD_REQUEST,
                    {"ok": False, "errorCode": exc.code or "PLUGIN_INFO_FAILED", "error": str(exc)},
                )
            return
        if req_path == "/api/operations":
            session = self._require_auth(mutate=False)
            if not session:
                return
            qmap = parse_qs(parsed_raw.query, keep_blank_values=True)
            unknown_keys = sorted(set(qmap.keys()) - {"id"})
            if unknown_keys:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {
                        "ok": False,
                        "errorCode": "INVALID_REQUEST",
                        "error": f"不支持的操作查询参数: {', '.join(unknown_keys)}",
                    },
                )
                return
            raw_ids = qmap.get("id") or []
            op_id = raw_ids[0].strip() if raw_ids else ""
            if op_id:
                found = self.hub_server.operation_coordinator.get_operation(op_id)
                if found is None:
                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        {
                            "ok": False,
                            "errorCode": "OPERATION_NOT_FOUND",
                            "error": "未找到对应的后台操作记录",
                        },
                    )
                    return
                self._send_json(HTTPStatus.OK, found)
            else:
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "operations": self.hub_server.operation_coordinator.list_operations(),
                    },
                )
            return
        if req_path == "/api/notifications":
            self._handle_notifications_get(base_prefix)
            return
        if req_path == "/api/notifications/settings":
            self._handle_notification_settings_get()
            return
        if req_path == "/api/log-settings":
            self._handle_log_settings(mutate=False)
            return
        if req_path in ("/api/diagnostics", "/api/diagnostics/download"):
            session = self._require_auth(mutate=False)
            if not session:
                return
            is_download = req_path == "/api/diagnostics/download"
            if is_download and session["channel"] != "lan_direct":
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {
                        "ok": False,
                        "errorCode": "CLIENT_DOWNLOAD_BRIDGE_REQUIRED",
                        "error": "当前处于小米客户端通道，请通过客户端原生下载通道导出诊断文件",
                    },
                )
                return
            if "scope" in parse_qs(parsed_raw.query, keep_blank_values=True):
                try:
                    options = diagnostics_v2.query_options(parsed_raw.query, preview=not is_download)
                    self._serve_diagnostics_v2(options, session, download=is_download)
                except diagnostics_v2.DiagnosticsError as exc:
                    self._send_json(exc.status, {"ok": False, "errorCode": exc.code, "error": str(exc)})
                return
            parsed_opts = self._parse_diagnostics_query(parsed_raw.query)
            if parsed_opts is None:
                return
            include_logs, window_minutes, plugin_id = parsed_opts
            report = self._diagnostic_report(
                plugin_id=plugin_id,
                include_logs=include_logs,
                window_minutes=window_minutes,
                full_logs=is_download,
            )
            if report is None:
                return
            filename = build_diagnostics_filename(report.get("generatedAt"), plugin_id)
            if is_download:
                payload = (json.dumps(report, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
                self._send_bytes(
                    HTTPStatus.OK,
                    payload,
                    "application/json; charset=utf-8",
                    extra_headers={
                        "Content-Disposition": (
                            f'attachment; filename="{filename}"; filename*=UTF-8\'\'{quote(filename, safe="")}'
                        ),
                    },
                )
                return
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "filename": filename,
                    "downloadBridge": build_download_bridge_capabilities(
                        is_lan_direct=(session["channel"] == "lan_direct")
                    ),
                    "diagnostics": report,
                },
            )
            return

        if req_path == "/api/web-apps":
            session = self._require_auth(mutate=False)
            if not session:
                return
            store = self.hub_server.web_app_store
            if store is None:
                self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": "WebApp store unavailable"})
                return
            try:
                apps = [store.serialize_public_app(card, self.hub_server.uid_num) for card in store.list_apps()]
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "apps": apps,
                        "reservedPorts": sorted(store.reserved_ports()),
                    },
                )
            except HubError as exc:
                self._send_json(exc.status_code or HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "errorCode": exc.code, "error": str(exc)})
            return
        if req_path == "/api/web-apps/docker-candidates":
            session = self._require_auth(mutate=False)
            if not session:
                return
            store = self.hub_server.web_app_store
            if store is None:
                self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": "WebApp store unavailable"})
                return
            try:
                existing = store.list_apps()
                reserved = store.reserved_ports()
                discovery = discover_docker_candidates(existing_apps=existing, reserved_ports=reserved)
                self._send_json(HTTPStatus.OK, {"ok": True, **discovery, "reservedPorts": sorted(reserved)})
            except HubError as exc:
                self._send_json(exc.status_code or HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "errorCode": exc.code, "error": str(exc)})
            return
        if req_path.startswith("/catalog/webapp-icons/"):
            if not self._is_trusted_client() and not self._require_auth(mutate=False):
                return
            match = re.fullmatch(r"/catalog/webapp-icons/(xmhubweb[0-9]+)\.png", req_path)
            store = self.hub_server.web_app_store
            if match and store is not None and web_app_key_valid(match[1]):
                icon_bytes = store.read_icon_bytes(match[1])
                if icon_bytes is not None:
                    self._send_bytes(HTTPStatus.OK, icon_bytes, "image/png")
                    return
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return
        if req_path.startswith("/catalog/installed-icons/"):
            if not self._is_trusted_client() and not self._require_auth(mutate=False):
                return
            match = re.fullmatch(r"/catalog/installed-icons/([a-z0-9][a-z0-9-]{2,39})\.png", req_path)
            installer = self.hub_server.installer
            entry = installer._load_valid_managed_states().get(match[1]) if match else None
            if entry:
                icon_name = entry[1]["paths"]["iconName"]
                target = self._resolve_static(installer._host("/data/plugin/www/icon"), icon_name)
                if target and http_delivery.send_static_file(
                    self, target, content_type="image/png", max_file_bytes=2 * 1024 * 1024
                ):
                    return
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return
        if req_path.startswith("/catalog/retained-icons/"):
            if not self._is_trusted_client() and not self._require_auth(mutate=False):
                return
            match = re.fullmatch(r"/catalog/retained-icons/([a-z0-9][a-z0-9-]{2,39})\.png", req_path)
            if match:
                raw_icon = self.hub_server.installer.retained_dir / f"{match[1]}.png"
                if not raw_icon.is_symlink():
                    target = self._resolve_static(self.hub_server.installer.retained_dir, f"{match[1]}.png")
                    if target and http_delivery.send_static_file(
                        self, target, content_type="image/png", max_file_bytes=2 * 1024 * 1024
                    ):
                        return
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return
        if req_path.startswith("/catalog/icons/"):
            if self.hub_server.online_catalog:
                icon = self.hub_server.distribution.icon(req_path.removeprefix("/catalog/icons/"))
                if icon is not None:
                    self._send_bytes(HTTPStatus.OK, icon, "image/png")
                    return
            target = self._resolve_static(
                self.hub_server.installer.catalog_dir / "icons",
                req_path.removeprefix("/catalog/icons/"),
            )
        else:
            target = self._resolve_static(WEB_DIR, req_path)

        if target is None or not http_delivery.send_static_file(self, target):
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return

    def do_POST(self) -> None:
        if any(ord(c) < 32 or ord(c) == 127 for c in self.path):
            self._drain_small_request_body()
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "errorCode": "INVALID_URL", "error": "请求路径格式无效"},
            )
            return
        try:
            urlparse(self.path)
        except ValueError:
            self._drain_small_request_body()
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "errorCode": "INVALID_URL", "error": "请求路径格式无效"},
            )
            return
        try:
            auto_updater = self._auto_updater()
            if auto_updater is not None:
                auto_updater.begin_user_request()
            try:
                self._dispatch_post()
            finally:
                if auto_updater is not None:
                    auto_updater.end_user_request()
        except Exception:
            log_utils.log_event(
                self._logger(),
                logging.ERROR,
                "http_unhandled_exception",
                method=getattr(self, "command", "GET"),
                path=log_utils.sanitize_route_path(getattr(self, "path", "/")),
                exc_info=True,
            )
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"ok": False, "errorCode": "INTERNAL_ERROR", "error": "内部服务处理异常，请稍后重试"},
                _skip_error_log=True,
            )

    def _handle_log_settings(self, *, mutate: bool) -> None:
        if not self._require_auth(mutate=mutate):
            return
        path = native_entry.hub_log_settings_path(self.hub_server.installer.root)
        if mutate:
            try:
                body = self._read_strict_json_dict(max_bytes=1024, allowed_keys=set(log_utils.LOG_SETTINGS_DEFAULTS),
                                                   reject_duplicates=True)
                settings = log_utils.validate_log_settings(body)
            except (HubError, ValueError):
                self._send_json(HTTPStatus.BAD_REQUEST, {
                    "ok": False, "errorCode": "INVALID_LOG_SETTINGS",
                    "error": "请选择有效日志级别，容量须为 1–8 MiB 的整数",
                })
                return
            try:
                atomic_write_private_json(path, settings)
            except (OSError, SecurityBoundaryError):
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {
                    "ok": False, "errorCode": "LOG_SETTINGS_WRITE_FAILED", "error": "无法保存日志设置",
                })
                return
            log_utils.refresh_service_logger(self._logger(), force=True)
        else:
            try:
                settings = log_utils.read_log_settings(path, strict=True, stop_at=self.hub_server.installer.root)
            except (OSError, ValueError, RecursionError):
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {
                    "ok": False, "errorCode": "LOG_SETTINGS_READ_FAILED", "error": "无法读取日志设置",
                })
                return
        self._send_json(HTTPStatus.OK, {
            "ok": True, "settings": settings,
            "defaults": log_utils.LOG_SETTINGS_DEFAULTS, "limits": log_utils.LOG_SETTINGS_LIMITS,
        })

    def _handle_updates_mutation(self, action: str) -> None:
        if not self._require_auth(mutate=True):
            return
        uc = self.hub_server.update_center
        if uc is None:
            self._drain_small_request_body()
            self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": "更新中心未启用"})
            return
        try:
            if action == "check":
                body = self._read_strict_json_dict(
                    max_bytes=1024,
                    allowed_keys={"scope", "target", "clearPermanentIgnore"},
                )
                target = body.get("target")
                if target is not None:
                    if not isinstance(target, str) or not target.strip():
                        raise HubError("更新目标格式无效。", code="INVALID_REQUEST", status_code=400)
                    clear_perm = body.get("clearPermanentIgnore", False)
                    if not isinstance(clear_perm, bool):
                        raise HubError("clearPermanentIgnore 必须为布尔值。", code="INVALID_REQUEST", status_code=400)
                    result = uc.check_target(target.strip(), clear_permanent_ignore=clear_perm)
                else:
                    scope = body.get("scope", "all")
                    if scope not in ("all", None):
                        raise HubError("不支持的检查范围。", code="INVALID_REQUEST", status_code=400)
                    result = uc.check_all()
                self._send_json(HTTPStatus.OK, {"ok": True, **result})
                return
            if action == "ignore":
                body = self._read_strict_json_dict(
                    max_bytes=1024,
                    allowed_keys={"target", "mode", "version"},
                )
                target = self._require_str_field(body, "target")
                mode = self._require_str_field(body, "mode")
                raw_ver = body.get("version")
                version: str | None = None
                if raw_ver is not None:
                    if not isinstance(raw_ver, str):
                        raise HubError("version 必须为字符串。", code="INVALID_REQUEST", status_code=400)
                    version = raw_ver.strip() or None
                result = uc.set_ignore(target, mode, version)
                self._send_json(HTTPStatus.OK, {"ok": True, **result})
                return
            if action == "batch/start":
                body = self._read_strict_json_dict(
                    max_bytes=4096,
                    allowed_keys={"targets"},
                )
                targets = body.get("targets")
                if not isinstance(targets, list) or not all(isinstance(t, str) for t in targets):
                    raise HubError("targets 必须为字符串数组。", code="INVALID_REQUEST", status_code=400)
                result = uc.start_batch(targets)
                self._send_json(HTTPStatus.ACCEPTED, {"ok": True, **result})
                return
            if action == "batch/cancel":
                self._read_strict_json_dict(max_bytes=512, allowed_keys=set())
                result = uc.cancel_batch()
                self._send_json(HTTPStatus.OK, {"ok": True, **result})
                return
            self._drain_small_request_body()
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
        except HubError as exc:
            self._send_json(
                exc.status_code or HTTPStatus.BAD_REQUEST,
                {"ok": False, "errorCode": exc.code or "INVALID_REQUEST", "error": str(exc)},
            )
        except SecurityBoundaryError as exc:
            self._send_json(exc.status, {"ok": False, "errorCode": exc.code, "error": exc.message})
        except OSError:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": "无法保存更新中心状态"})

    def _handle_auto_update_config(self) -> None:
        if not self._require_auth(mutate=True):
            return
        auto_updater = self._auto_updater()
        if auto_updater is None:
            self._drain_small_request_body()
            self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": "自动更新服务未启用"})
            return
        try:
            body = self._read_strict_json_dict(
                max_bytes=1024,
                allowed_keys={"autoUpdateHub", "autoUpdatePlugins", "includeThirdPartySources"},
            )
            result = auto_updater.update_config(body)
        except (HubError, ValueError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "errorCode": "INVALID_REQUEST", "error": str(exc)})
        except OSError:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": "无法保存自动更新设置"})
        else:
            self._send_json(HTTPStatus.OK, {"ok": True, **result})

    def _handle_sources(self, action: str) -> None:
        if not self._require_auth(mutate=True):
            return
        if not self.hub_server.online_catalog:
            self._drain_small_request_body()
            self._send_json(HTTPStatus.CONFLICT, {"ok": False, "error": "当前市场未启用在线软件源。"})
            return
        dist = self.hub_server.distribution
        source_id: str | None = None
        try:
            if action in ("preview", "add"):
                keys = {"url", "fingerprint"} if action == "add" else {"url"}
                body = self._read_strict_json_dict(max_bytes=4096, allowed_keys=keys)
                url = self._require_str_field(body, "url")
                if action == "preview":
                    self._send_json(HTTPStatus.OK, {"ok": True, "source": dist.inspect_source(url)})
                    return
                source_id = dist.add_source(url, self._require_str_field(body, "fingerprint"))
            elif action in ("enable", "disable", "remove", "refresh"):
                body = self._read_strict_json_dict(max_bytes=1024, allowed_keys={"id"})
                source_id = self._require_str_field(body, "id")
                dist.change_source(source_id, action)
            else:
                raise HubError("无效的软件源操作。", status_code=404)
            if action in ("add", "enable", "disable", "remove"):
                safe_action = {
                    "add": "add",
                    "enable": "enable",
                    "disable": "disable",
                    "remove": "remove",
                }[action]
                log_utils.log_event(
                    self._logger(),
                    logging.INFO,
                    "market_source_changed",
                    action=safe_action,
                    source_id=source_id,
                    persist=True,
                )
            self._send_json(HTTPStatus.OK, {"ok": True, "sources": dist.source_list()})
        except HubError as exc:
            self._send_json(exc.status_code or 400, {"ok": False, "errorCode": exc.code, "error": str(exc)})
        except SecurityBoundaryError as exc:
            self._send_json(exc.status, {"ok": False, "errorCode": exc.code, "error": exc.message})
        except OSError:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": "无法读写 NAS 软件源设置。"})

    def _handle_developer_mode(self, route: str) -> None:
        if not self._require_auth(mutate=True):
            return
        store = self.hub_server.developer_mode
        kind, _, action = route.partition("/")
        try:
            if route in ("request/init", "revoke/init"):
                self._read_strict_json_dict(max_bytes=1024, allowed_keys=set())
                result = {"challenge": store.init_challenge(kind)}
            elif route == "pending/cancel":
                self._read_strict_json_dict(max_bytes=1024, allowed_keys=set())
                result = {"developerMode": store.cancel_pending()}
            elif route in ("request", "revoke", "request/confirm", "request/cancel", "revoke/cancel"):
                keys = {"challengeId", "nonce", "issuedAtMs"}
                if action == "confirm":
                    keys.add("confirmed")
                body = self._read_strict_json_dict(max_bytes=1024, allowed_keys=keys)
                result = store.respond_to_challenge(kind, action or "submit", body)
            else:
                self._drain_small_request_body()
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
                return
        except SecurityBoundaryError as exc:
            self._send_json(exc.status, {"ok": False, "errorCode": exc.code, "error": exc.message})
        except HubError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "errorCode": "INVALID_REQUEST", "error": str(exc)})
        else:
            if route in ("request", "revoke", "request/confirm", "request/cancel", "revoke/cancel", "pending/cancel"):
                safe_route = {
                    "request": "request",
                    "revoke": "revoke",
                    "request/confirm": "request/confirm",
                    "request/cancel": "request/cancel",
                    "revoke/cancel": "revoke/cancel",
                    "pending/cancel": "pending/cancel",
                }[route]
                dev_state = result.get("developerMode") if isinstance(result, dict) else None
                raw_dev_state = dev_state.get("state") if isinstance(dev_state, dict) else None
                safe_dev_state = (
                    str(raw_dev_state)
                    if raw_dev_state in ("DISABLED", "PENDING", "ENABLED")
                    else None
                )
                log_utils.log_event(
                    self._logger(),
                    logging.INFO,
                    "developer_mode_action",
                    source="web",
                    action=safe_route,
                    state=safe_dev_state,
                    persist=True,
                )
            self._send_json(HTTPStatus.OK, {"ok": True, **result})

    def _diagnostic_report(self, **options: Any) -> dict[str, Any] | None:
        try:
            return collect_diagnostics(installer=self.hub_server.installer, **options)
        except DiagnosticPluginNotFound as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "errorCode": "PLUGIN_NOT_FOUND", "error": str(exc)})
        except InvalidDiagnosticPlugin as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "errorCode": "INVALID_REQUEST", "error": str(exc)})
        return None

    def _parse_diagnostics_query(self, raw_query: str) -> tuple[bool, int, str | None] | None:
        qmap = parse_qs(raw_query, keep_blank_values=True)
        unknown_keys = sorted(set(qmap.keys()) - {"includeLogs", "windowMinutes", "pluginId"})
        if unknown_keys:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {
                    "ok": False,
                    "errorCode": "INVALID_REQUEST",
                    "error": f"不支持的诊断查询参数: {', '.join(unknown_keys)}",
                },
            )
            return None
        raw_inc = (qmap.get("includeLogs") or ["0"])[-1].strip().lower()
        if raw_inc in ("", "0", "false"):
            include_logs = False
        elif raw_inc in ("1", "true"):
            include_logs = True
        else:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {
                    "ok": False,
                    "errorCode": "INVALID_REQUEST",
                    "error": "includeLogs 参数仅接受 0/1 或 true/false",
                },
            )
            return None
        window_minutes = DEFAULT_LOG_WINDOW_MINUTES
        if "windowMinutes" in qmap:
            raw_win = (qmap.get("windowMinutes") or [""])[-1].strip()
            if not re.fullmatch(r"[0-9]{1,8}", raw_win):
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {
                        "ok": False,
                        "errorCode": "INVALID_REQUEST",
                        "error": f"windowMinutes 参数须为 {MIN_LOG_WINDOW_MINUTES} 到 {MAX_LOG_WINDOW_MINUTES} 之间的整数",
                    },
                )
                return None
            window_minutes = int(raw_win)
            if not (MIN_LOG_WINDOW_MINUTES <= window_minutes <= MAX_LOG_WINDOW_MINUTES):
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {
                        "ok": False,
                        "errorCode": "INVALID_REQUEST",
                        "error": f"windowMinutes 参数须为 {MIN_LOG_WINDOW_MINUTES} 到 {MAX_LOG_WINDOW_MINUTES} 之间的整数",
                    },
                )
                return None
        scopes = qmap.get("pluginId")
        if scopes is not None and len(scopes) != 1:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "errorCode": "INVALID_REQUEST", "error": "请只选择一个插件"})
            return None
        return include_logs, window_minutes, scopes[0] if scopes else None

    def _serve_diagnostics_v2(self, options: dict[str, Any], session: dict[str, Any], *,
                              download: bool, prepare: bool = False) -> None:
        scope = {key: options[key] for key in ("scope", "plugin_ids", "window_minutes")}
        if download:
            # Reject unknown or non-owned IDs before creating any spool
            # directory; capture revalidates state before collecting logs.
            root = self.hub_server.installer.root.resolve()
            uid = self.hub_server.installer.user_id
            for pid in scope["plugin_ids"]:
                if pid not in diagnostics_v2.legacy._read_states_readonly(root, uid, pid):
                    raise diagnostics_v2.DiagnosticsError("插件未安装或不属于当前用户", 404, "PLUGIN_NOT_FOUND")
        if prepare and session["channel"] == "lan_direct":
            pid = scope["plugin_ids"][0] if len(scope["plugin_ids"]) == 1 else None
            filename = build_diagnostics_filename(plugin_id=pid).removesuffix(".json") + ".zip"
            self._send_json(HTTPStatus.OK, {"ok": True, "filename": filename,
                "fileServicePath": "", "mimeType": "application/zip",
                "browserDownloadUrl": "api/diagnostics/download?" + diagnostics_v2.download_query(scope)})
            return
        export_parent = export_boundary = None
        sandbox = None
        if download:
            pool_mount = self.hub_server.pool_mount or (self.hub_server.installer.root / "nas" / "pool0")
            sandbox = DataPoolSandbox(pool_mount, self.hub_server.user_id, require_ready=True,
                require_mount=self.hub_server.installer.root.resolve() == Path("/") and self.hub_server.pool_mount is None)
            try:
                sandbox.ensure_pool_ready()
            except SecurityBoundaryError as exc:
                if prepare:
                    self._send_json(exc.status, {"ok": False, "errorCode": exc.code, "error": exc.message})
                    return
            else:
                if sandbox.data_root.is_dir() and not sandbox.data_root.is_symlink():
                    # Reuse the owner-private spool tree shared by other
                    # modules, not the user's visible data directory.
                    try:
                        export_parent = sandbox.ensure_pool_staging_dir("diagnostics")
                        export_boundary = sandbox.pool_mount
                    except SecurityBoundaryError as exc:
                        self._send_json(exc.status, {"ok": False, "errorCode": exc.code, "error": exc.message})
                        return
                    except OSError:
                        self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False,
                            "errorCode": "DIAGNOSTICS_STORAGE_UNAVAILABLE", "error": "无法使用数据池诊断暂存目录"})
                        return
                elif prepare:
                    self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False,
                        "errorCode": "DATA_POOL_NOT_READY", "error": "外挂存储数据目录尚未就绪"})
                    return
        with contextlib.ExitStack() as stack:
            with diagnostics_v2.capture_diagnostics(installer=self.hub_server.installer, **scope,
                    preview_filters=options if not download else None,
                    export_parent=export_parent, export_boundary=export_boundary) as (report, spool, work):
                pid = scope["plugin_ids"][0] if len(scope["plugin_ids"]) == 1 else None
                filename = build_diagnostics_filename(report["generatedAt"], pid).removesuffix(".json") + ".zip"
                if not download:
                    report = diagnostics_v2.page_diagnostics(report, spool, options)
                    source = None
                else:
                    source = stack.enter_context(diagnostics_v2.build_zip(report, spool, work))
            if not download:
                self._send_json(HTTPStatus.OK, {"ok": True, "filename": filename,
                    "downloadBridge": build_download_bridge_capabilities(is_lan_direct=session["channel"] == "lan_direct"),
                    "diagnostics": report})
                return
            assert source is not None
            if not prepare:
                # Avoid os.fstat(fd) on unlinked TemporaryFile handles: RP05 fuse.cfs returns ENOENT.
                content_length = source.seek(0, os.SEEK_END)
                source.seek(0)
                self._send_bytes(HTTPStatus.OK, source, "application/zip",
                    extra_headers={"Content-Disposition": f'attachment; filename="{filename}"'},
                    content_length=content_length)
                return
            assert sandbox is not None
            try:
                staged = stage_export_file(sandbox, category="diagnostics", filename=filename,
                    payload=source, mime_type="application/zip", allowed_extensions=(".json", ".zip"))
            except SecurityBoundaryError as exc:
                self._send_json(exc.status, {"ok": False, "errorCode": exc.code, "error": exc.message})
                return
            self._send_json(HTTPStatus.OK, {"ok": True, **staged})

    def _handle_diagnostics_prepare_download(self) -> None:
        session = self._require_auth(mutate=True)
        if not session:
            return
        try:
            body = self._read_strict_json_dict(
                max_bytes=2048,
                allowed_keys={"includeLogs", "windowMinutes", "pluginId", "scope", "pluginIds"},
                reject_duplicates=True,
            )
            if "scope" in body:
                try:
                    options = diagnostics_v2.parse_options(body)
                    self._serve_diagnostics_v2(options, session, download=True, prepare=True)
                except diagnostics_v2.DiagnosticsError as exc:
                    self._send_json(exc.status, {"ok": False, "errorCode": exc.code, "error": str(exc)})
                return
            if "pluginIds" in body:
                raise HubError("Missing diagnostics scope")
            plugin_id = self._require_str_field(body, "pluginId") if "pluginId" in body else None
        except HubError as exc:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "errorCode": "INVALID_REQUEST", "error": str(exc)},
            )
            return

        include_logs = body.get("includeLogs", False)
        if type(include_logs) is not bool:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {
                    "ok": False,
                    "errorCode": "INVALID_REQUEST",
                    "error": "includeLogs 参数须为布尔值",
                },
            )
            return
        window_minutes = body.get("windowMinutes", DEFAULT_LOG_WINDOW_MINUTES)
        if type(window_minutes) is not int or not (
            MIN_LOG_WINDOW_MINUTES <= window_minutes <= MAX_LOG_WINDOW_MINUTES
        ):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {
                    "ok": False,
                    "errorCode": "INVALID_REQUEST",
                    "error": f"windowMinutes 参数须为 {MIN_LOG_WINDOW_MINUTES} 到 {MAX_LOG_WINDOW_MINUTES} 之间的整数",
                },
            )
            return

        report = self._diagnostic_report(
            plugin_id=plugin_id,
            include_logs=include_logs,
            window_minutes=window_minutes,
            full_logs=True,
        )
        if report is None:
            return
        filename = build_diagnostics_filename(report.get("generatedAt"), plugin_id)
        payload = (json.dumps(report, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

        if session["channel"] == "lan_direct":
            q_parts = [f"includeLogs={'1' if include_logs else '0'}"]
            if plugin_id is not None:
                q_parts.append(f"pluginId={plugin_id}")
            if window_minutes != DEFAULT_LOG_WINDOW_MINUTES:
                q_parts.append(f"windowMinutes={window_minutes}")
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "fileServicePath": "",
                    "filename": filename,
                    "size": len(payload),
                    "mtime": int(time.time()),
                    "mimeType": "application/json",
                    "browserDownloadUrl": f"api/diagnostics/download?{'&'.join(q_parts)}",
                },
            )
            return

        pool_mount = self.hub_server.pool_mount or (self.hub_server.installer.root / "nas" / "pool0")
        is_real_root = (
            self.hub_server.installer.root.resolve() == Path("/").resolve()
            and self.hub_server.pool_mount is None
        )
        sandbox = DataPoolSandbox(
            pool_mount,
            self.hub_server.user_id,
            require_ready=True,
            require_mount=is_real_root,
        )
        try:
            staged = stage_export_file(
                sandbox,
                category="diagnostics",
                filename=filename,
                payload=payload,
                mime_type="application/json",
                allowed_extensions=(".json",),
            )
        except SecurityBoundaryError as exc:
            msg = (
                "外挂存储数据池尚未就绪，无法暂存完整诊断文件；请改用「复制内容」或通过局域网浏览器下载。"
                if exc.code == "DATA_POOL_NOT_READY"
                else exc.message
            )
            self._send_json(exc.status, {"ok": False, "errorCode": exc.code, "error": msg})
            return
        self._send_json(HTTPStatus.OK, {"ok": True, **staged})

    def _handle_web_apps_mutation(self, action: str) -> None:
        if not self._require_auth(mutate=True):
            return
        store = self.hub_server.web_app_store
        if store is None:
            self._drain_small_request_body()
            self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": "WebApp store unavailable"})
            return
        try:
            if action == "probe":
                body = self._read_strict_json_dict(
                    max_bytes=4096,
                    allowed_keys={"scheme", "port", "entryPath", "tlsInsecure", "presetId"},
                )
                scheme = self._require_str_field(body, "scheme") or "http"
                port = body.get("port")
                entry_path = str(body.get("entryPath") or "/")
                tls_insecure = body.get("tlsInsecure", False)
                if not isinstance(tls_insecure, bool):
                    raise SecurityBoundaryError("INVALID_REQUEST", "tlsInsecure 必须为布尔值。", 400)
                preset_id = self._require_str_field(body, "presetId", required=False)
                probe_res = probe_loopback_target(
                    scheme=scheme,
                    port=port,
                    entry_path=entry_path,
                    tls_insecure=tls_insecure,
                    reserved_ports=store.reserved_ports(),
                    preset_id=preset_id,
                )
                self._send_json(HTTPStatus.OK, {"ok": True, "probe": probe_res})
                return

            if action == "create":
                body = self._read_strict_json_dict(
                    max_bytes=1024 * 1024,
                    allowed_keys={
                        "name",
                        "summary",
                        "target",
                        "openMode",
                        "sendForwardedPrefix",
                        "autoRedirectOnLan",
                        "pinned",
                        "container",
                        "iconPngBase64",
                    },
                )
                with _deploy_lock(self.hub_server.installer.root):
                    card = store.create_app(body)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "app": store.serialize_public_app(card, self.hub_server.uid_num),
                        "apps": [store.serialize_public_app(c, self.hub_server.uid_num) for c in store.list_apps()],
                    },
                )
                return

            if action == "update":
                body = self._read_strict_json_dict(
                    max_bytes=1024 * 1024,
                    allowed_keys={
                        "key",
                        "name",
                        "summary",
                        "target",
                        "openMode",
                        "sendForwardedPrefix",
                        "autoRedirectOnLan",
                        "pinned",
                        "container",
                        "iconPngBase64",
                        "resetIcon",
                    },
                )
                key = self._require_str_field(body, "key") or ""
                with _deploy_lock(self.hub_server.installer.root):
                    card = store.update_app(key, body)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "app": store.serialize_public_app(card, self.hub_server.uid_num),
                        "apps": [store.serialize_public_app(c, self.hub_server.uid_num) for c in store.list_apps()],
                    },
                )
                return

            if action == "delete":
                body = self._read_strict_json_dict(max_bytes=2048, allowed_keys={"key"})
                key = self._require_str_field(body, "key") or ""
                with _deploy_lock(self.hub_server.installer.root):
                    res = store.delete_app(key)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        **res,
                        "apps": [store.serialize_public_app(c, self.hub_server.uid_num) for c in store.list_apps()],
                    },
                )
                return

            if action == "pin":
                body = self._read_strict_json_dict(max_bytes=2048, allowed_keys={"key", "pinned"})
                key = self._require_str_field(body, "key") or ""
                pinned = body.get("pinned")
                if type(pinned) is not bool:
                    raise WebAppError("pinned 必须是布尔值", code="INVALID_REQUEST", status_code=400)
                with _deploy_lock(self.hub_server.installer.root):
                    card = store.set_pinned(key, pinned)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "app": store.serialize_public_app(card, self.hub_server.uid_num),
                        "apps": [store.serialize_public_app(c, self.hub_server.uid_num) for c in store.list_apps()],
                    },
                )
                return

            self._drain_small_request_body()
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
        except DeployError as exc:
            self._send_json(HTTPStatus.CONFLICT, {"ok": False, "errorCode": exc.code, "error": str(exc)})
        except HubError as exc:
            self._send_json(
                exc.status_code or HTTPStatus.BAD_REQUEST,
                {"ok": False, "errorCode": exc.code or "INVALID_REQUEST", "error": str(exc)},
            )
        except SecurityBoundaryError as exc:
            self._send_json(exc.status, {"ok": False, "errorCode": exc.code, "error": exc.message})

    def _dispatch_post(self) -> None:
        if getattr(getattr(self, "server", None), "health_only", False):
            self._drain_small_request_body()
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "errorCode": "HEALTH_PORT_ISOLATED", "error": "探活监听端口仅开放 GET /healthz"},
            )
            return
        base_prefix, req_path, _ = normalize_hub_route(self.path)
        if req_path.startswith("/apps/"):
            self._serve_lan_plugin(base_prefix, req_path)
            return
        if re.fullmatch(r"/web-apps/(?:xmhubweb[0-9]+)/app(?:/.*)?", req_path):
            self._serve_lan_webapp_proxy(base_prefix, req_path)
            return
        if req_path == "/api/auth/login":
            if not self._check_same_origin_headers():
                self._drain_small_request_body()
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"ok": False, "errorCode": "CROSS_ORIGIN_DENIED", "error": "拒绝跨源登录请求"},
                )
                return
            if not self._is_lan_panel() or self._has_conflicting_client_identity():
                self._drain_small_request_body()
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"ok": False, "error": "当前账号无插件中心管理权限"},
                )
                return
            try:
                body = self._read_strict_json_dict(
                    max_bytes=4096,
                    allowed_keys={"userId", "password"},
                )
                user_id_raw = self._require_str_field(body, "userId")
                password = self._require_str_field(body, "password") or ""
                user_id = (user_id_raw or "").strip()
            except Exception:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "登录请求格式无效"})
                return
            client_bucket = self._effective_client_ip()
            src_fp = self._source_fingerprint()
            if not self.hub_server.login_concurrency_guard.acquire(blocking=False):
                log_utils.log_event(self._logger(), logging.WARNING, "lan_login_rate_limited", scope="concurrency")
                self._send_json(
                    HTTPStatus.TOO_MANY_REQUESTS,
                    {
                        "ok": False,
                        "errorCode": "LOGIN_RATE_LIMITED",
                        "rateLimitScope": "concurrency",
                        "retryAfterSec": 1,
                        "error": "登录并发验证请求过多，请稍后重试",
                    },
                    _skip_error_log=True,
                )
                return
            res_id = 0
            settled = False
            try:
                allowed, retry_after, res_id, limit_scope = self.hub_server.login_limiter.try_acquire_scoped(
                    client_bucket,
                    source_fingerprint=src_fp,
                )
                if not allowed:
                    settled = True
                    log_utils.log_event(
                        self._logger(),
                        logging.WARNING,
                        "lan_login_rate_limited",
                        scope=limit_scope,
                        retry_after_sec=retry_after,
                    )
                    err_msg = (
                        f"全局登录防爆破保护冷却中，请等待 {retry_after} 秒后重试，或直接从小米智能存储 App 进入插件中心"
                        if limit_scope == "global"
                        else f"登录尝试过于频繁，请等待 {retry_after} 秒后重试"
                    )
                    self._send_json(
                        HTTPStatus.TOO_MANY_REQUESTS,
                        {
                            "ok": False,
                            "errorCode": "LOGIN_RATE_LIMITED",
                            "rateLimitScope": limit_scope,
                            "retryAfterSec": retry_after,
                            "error": err_msg,
                        },
                        _skip_error_log=True,
                    )
                    return
                if (
                    not user_id
                    or not account_in_admin_users(user_id, self.hub_server.admin_users)
                    or user_id not in {self.hub_server.user_id, self.hub_server.uid_num}
                ):
                    self.hub_server.login_limiter.commit_failure(client_bucket, res_id)
                    settled = True
                    log_utils.log_event(self._logger(), logging.WARNING, "lan_login_failed", reason="account_not_allowed")
                    self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "此账号不在社区市场白名单中"}, _skip_error_log=True)
                    return
                login_epoch = self.hub_server.lan_auth.session_epoch
                try:
                    auth_ok, err_code = self.hub_server.lan_auth.authenticate_login(password)
                    if auth_ok:
                        self.hub_server.revocation_store.require_healthy()
                except SecurityBoundaryError as exc:
                    self._send_json(exc.status, {"ok": False, "errorCode": exc.code, "error": exc.message})
                    return
                if not auth_ok:
                    if err_code == "INVALID_CREDENTIALS":
                        self.hub_server.login_limiter.commit_failure(client_bucket, res_id)
                    else:
                        self.hub_server.login_limiter.release_reservation(client_bucket, res_id)
                    settled = True
                    log_utils.log_event(self._logger(), logging.WARNING, "lan_login_failed", reason=err_code)
                    if err_code == "PASSWORD_RESET_REQUIRED":
                        self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "errorCode": err_code, "error": "请刷新页面并设置管理密码"}, _skip_error_log=True)
                        return
                    self._send_json(
                        HTTPStatus.UNAUTHORIZED,
                        {"ok": False, "errorCode": err_code, "error": "管理密码不正确"},
                        _skip_error_log=True,
                    )
                    return
                self.hub_server.login_limiter.record_success(
                    client_bucket,
                    res_id,
                    source_fingerprint=src_fp,
                )
                settled = True
            finally:
                if not settled and res_id:
                    self.hub_server.login_limiter.release_reservation(client_bucket, res_id)
                self.hub_server.login_concurrency_guard.release()
            log_utils.log_event(self._logger(), logging.INFO, "lan_login_ok", channel="lan_direct", persist=True)
            self._send_lan_session(base_prefix, login_epoch)
            return
        if req_path == "/api/auth/logout":
            sess = self._require_auth(mutate=True)
            if not sess:
                return
            self._drain_small_request_body()
            now = int(time.time())
            cookie_path = self._cookie_path_for(base_prefix)
            cookie_hdr = (
                f"{COOKIE_NAME}=; Path={cookie_path}; HttpOnly; SameSite=Strict; Secure; Max-Age=0"
            )
            try:
                if sess["channel"] == "app_proxy":
                    for pid, state_file, manifest in self._iter_installed_manifests():
                        media_relay = resolve_manifest_lan_routing(manifest, app_id=pid)["mediaRelay"]
                        if media_relay and media_relay.get("revokeNativeMediaOnLogout"):
                            revoke_native_media(state_file)
                self.hub_server.revocation_store.revoke(
                    str(sess["token"]),
                    int(sess.get("expires", now + SESSION_TTL_SECONDS)),
                )
            except SecurityBoundaryError as exc:
                self._send_json(
                    exc.status,
                    {"ok": False, "errorCode": exc.code, "error": exc.message},
                    {"Set-Cookie": cookie_hdr},
                )
                return
            self._send_json(HTTPStatus.OK, {"ok": True}, {"Set-Cookie": cookie_hdr})
            return
        if req_path == "/api/auth/password":
            sess = self._require_auth(mutate=True, allow_password_setup=True)
            if not sess:
                return
            if not self._is_lan_panel() or sess["channel"] not in ("lan_direct", "lan_setup"):
                self._drain_small_request_body()
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "请从局域网面板重置管理密码"})
                return
            try:
                body = self._read_strict_json_dict(allowed_keys={"newPassword", "confirmPassword"})
                new_password = self._require_str_field(body, "newPassword")
                confirmation = self._require_str_field(body, "confirmPassword")
                if new_password != confirmation:
                    raise HubError("两次输入的新密码不一致")
                if sess["channel"] == "lan_setup":
                    self.hub_server.lan_auth.refresh_from_disk()
                self.hub_server.lan_auth.reset_password(new_password, expected_epoch=sess["epoch"])
            except HubError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return
            except SecurityBoundaryError as exc:
                self._send_json(exc.status, {"ok": False, "errorCode": exc.code, "error": exc.message})
                return
            log_utils.log_event(
                self._logger(),
                logging.INFO,
                "lan_password_initialized" if sess["channel"] == "lan_setup" else "lan_password_reset",
                persist=True,
            )
            self._send_lan_session(base_prefix, self.hub_server.lan_auth.session_epoch)
            return
        if req_path.startswith("/api/updates/"):
            self._handle_updates_mutation(req_path.removeprefix("/api/updates/"))
            return
        if req_path == "/api/hub-update/auto":
            self._handle_auto_update_config()
            return
        if req_path == "/api/log-settings":
            self._handle_log_settings(mutate=True)
            return
        if req_path.startswith("/api/sources/"):
            self._handle_sources(req_path.removeprefix("/api/sources/"))
            return
        if req_path.startswith("/api/developer-mode/"):
            self._handle_developer_mode(req_path.removeprefix("/api/developer-mode/"))
            return
        if req_path == "/api/diagnostics/prepare-download":
            self._handle_diagnostics_prepare_download()
            return
        if req_path.startswith("/api/web-apps/"):
            self._handle_web_apps_mutation(req_path.removeprefix("/api/web-apps/"))
            return
        if req_path.startswith("/api/notifications/"):
            self._handle_notifications_post(req_path.removeprefix("/api/notifications/"))
            return
        if req_path not in ("/api/install", "/api/uninstall", "/api/native-projection", "/api/plugin/clear-cache",
                            "/api/plugin/clean-data", "/api/plugin/start", "/api/plugin/stop", "/api/plugin/restart",
                            "/api/install/preview", "/api/install/manual",
                            "/api/install/discard", "/api/install/cancel"):
            self._drain_small_request_body()
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return
        session = self._require_auth(mutate=True)
        if not session:
            return
        distribution = self.hub_server.distribution
        try:
            if req_path == "/api/install/preview":
                lengths = self._header_values("Content-Length")
                if (self._header_values("Transfer-Encoding") or len(lengths) != 1
                        or not re.fullmatch(r"[0-9]{1,10}", lengths[0])):
                    self.close_connection = True
                    raise HubError("上传长度无效。", code="INVALID_PLUGIN_PACKAGE", status_code=400)
                length = int(lengths[0])
                if length > MAX_PACKAGE_BYTES:
                    self.close_connection = True
                preview = distribution.preview(
                    self.rfile, length, session["token"], developer_mode=self.hub_server.developer_mode.is_enabled()
                )
                self._send_json(HTTPStatus.OK, {"ok": True, "preview": preview})
                return
            if req_path == "/api/install/cancel":
                body = self._read_strict_json_dict(allowed_keys={"operationId"})
                distribution.cancel(self._require_str_field(body, "operationId"))
                self._send_json(HTTPStatus.OK, {"ok": True})
                return
            if req_path == "/api/install/discard":
                body = self._read_strict_json_dict(allowed_keys={"token"})
                distribution.discard(self._require_str_field(body, "token"), session["token"])
                self._send_json(HTTPStatus.OK, {"ok": True})
                return
            confirm_data_incompatible = False
            if req_path == "/api/install/manual":
                body = self._read_strict_json_dict(
                    allowed_keys={
                        "token",
                        "waitTimeoutSec",
                        "confirmUnsignedOverwrite",
                        "cleanMode",
                        "confirmClean",
                        "confirmDataIncompatible",
                    }
                )
                confirm_unsigned_overwrite = body.get("confirmUnsignedOverwrite", False)
                if not isinstance(confirm_unsigned_overwrite, bool):
                    raise HubError("Request body field 'confirmUnsignedOverwrite' must be a boolean")
                clean_mode = body.get("cleanMode", "none")
                if not isinstance(clean_mode, str) or clean_mode not in ("none", "config", "all"):
                    raise HubError("Request body field 'cleanMode' must be none, config, or all")
                confirm_clean = body.get("confirmClean", False)
                if not isinstance(confirm_clean, bool):
                    raise HubError("Request body field 'confirmClean' must be a boolean")
                confirm_data_incompatible = body.get("confirmDataIncompatible", False)
                if not isinstance(confirm_data_incompatible, bool):
                    raise HubError("Request body field 'confirmDataIncompatible' must be a boolean")
                if confirm_data_incompatible and clean_mode != "none":
                    raise HubError(
                        "不能同时选择清理数据与强制保留数据安装。",
                        code="INVALID_REQUEST",
                        status_code=400,
                    )
                if confirm_data_incompatible and not self.hub_server.developer_mode.is_enabled():
                    raise HubError(
                        "仅在开启开发者模式时才允许忽略数据版本不兼容。",
                        code="DEVELOPER_MODE_REQUIRED",
                        status_code=403,
                    )
                preview_token = self._require_str_field(body, "token")
                pkg_id = distribution.preview_id(preview_token, session["token"])
                proj_enabled = False
            elif req_path in ("/api/install", "/api/uninstall"):
                body = self._read_strict_json_dict(
                    max_bytes=4096, allowed_keys={"id", "cleanMode", "confirmClean", "waitTimeoutSec"} | ({"sourceId"} if req_path == "/api/install" else set())
                )
                if not isinstance(body.get("id"), str):
                    raise HubError("Request body must provide string field 'id'")
                pkg_id = body["id"].strip()
                clean_mode = body.get("cleanMode", "none")
                if not isinstance(clean_mode, str) or clean_mode not in ("none", "config", "all"):
                    raise HubError("Request body field 'cleanMode' must be none, config, or all")
                confirm_clean = body.get("confirmClean", False)
                if not isinstance(confirm_clean, bool):
                    raise HubError("Request body field 'confirmClean' must be a boolean")
                proj_enabled = False
            elif req_path == "/api/plugin/clean-data":
                body = self._read_strict_json_dict(
                    max_bytes=2048, allowed_keys={"id", "cleanMode", "confirmClean", "waitTimeoutSec"}
                )
                if not isinstance(body.get("id"), str):
                    raise HubError("Request body must provide string field 'id'")
                pkg_id = body["id"].strip()
                clean_mode = body.get("cleanMode")
                if not isinstance(clean_mode, str) or clean_mode not in ("config", "all"):
                    raise HubError("Request body field 'cleanMode' must be config or all")
                confirm_clean = body.get("confirmClean", False)
                if not isinstance(confirm_clean, bool):
                    raise HubError("Request body field 'confirmClean' must be a boolean")
                proj_enabled = False
            elif req_path == "/api/native-projection":
                body = self._read_strict_json_dict(
                    max_bytes=2048, allowed_keys={"id", "enabled", "waitTimeoutSec"}
                )
                if not isinstance(body.get("id"), str):
                    raise HubError("Request body must provide string field 'id'")
                pkg_id = body["id"].strip()
                if type(body.get("enabled")) is not bool:
                    raise HubError("Request body field 'enabled' must be a boolean")
                proj_enabled = body["enabled"]
                clean_mode = "none"
                confirm_clean = False
            else:
                body = self._read_strict_json_dict(
                    max_bytes=2048, allowed_keys={"id", "waitTimeoutSec"}
                )
                if not isinstance(body.get("id"), str):
                    raise HubError("Request body must provide string field 'id'")
                pkg_id = body["id"].strip()
                clean_mode = "none"
                confirm_clean = False
                proj_enabled = False
            if not PLUGIN_ID_RE.fullmatch(pkg_id):
                raise HubError("插件 ID 格式无效。", code="INVALID_PLUGIN_ID", status_code=400)
            source_id = self._require_str_field(body, "sourceId") if "sourceId" in body else "official"
            raw_wait = body.get("waitTimeoutSec")
            wait_sec: float | None = None
            if raw_wait is not None:
                if (
                    isinstance(raw_wait, bool)
                    or not isinstance(raw_wait, (int, float))
                    or not math.isfinite(raw_wait)
                    or raw_wait < 0
                ):
                    raise HubError("Request body field 'waitTimeoutSec' must be a non-negative finite number")
                wait_sec = min(30.0, float(raw_wait))
        except HubError as exc:
            if exc.code:
                self._send_json(exc.status_code or 400, {"ok": False, "errorCode": exc.code, "error": str(exc)})
                return
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "errorCode": "INVALID_REQUEST", "error": "插件请求参数无效"},
            )
            return
        if req_path in ("/api/install", "/api/uninstall", "/api/install/manual", "/api/plugin/clean-data") and clean_mode != "none" and confirm_clean is not True:
            self._send_json(
                HTTPStatus.CONFLICT,
                {
                    "ok": False,
                    "errorCode": "CLEAN_CONFIRM_REQUIRED",
                    "error": "清理安装/卸载需要显式确认（confirmClean=true）",
                },
            )
            return

        if req_path in ("/api/install", "/api/install/manual"):
            op_kind = "plugin_install"
            op_scopes = [f"plugin:{pkg_id}", "host:lifecycle"]
            op_title = f"安装 / 更新插件 {pkg_id}"
            op_stage = "installing"
            if req_path == "/api/install/manual":
                op_runner = lambda _op_id: distribution.install_preview(
                    preview_token, session["token"], developer_mode=self.hub_server.developer_mode.is_enabled(),
                    confirm_unsigned_overwrite=confirm_unsigned_overwrite,
                    clean_mode=clean_mode,
                    force_data_incompatible=confirm_data_incompatible,
                )
            elif self.hub_server.online_catalog:
                op_stage = "queued"
                op_runner = lambda op_id: distribution.install_online(
                    pkg_id, clean_mode=clean_mode, source_id=source_id, operation_id=op_id,
                    progress=self.hub_server.operation_coordinator.update_progress,
                )
            else:
                op_runner = lambda _op_id: self.hub_server.installer.install(pkg_id, clean_mode=clean_mode)
        elif req_path == "/api/uninstall":
            op_kind = "plugin_uninstall"
            op_scopes = [f"plugin:{pkg_id}", "host:lifecycle"]
            op_title = f"卸载插件 {pkg_id}"
            if clean_mode == "all":
                op_stage = "停止服务并彻底清理受管目录"
            elif clean_mode == "config":
                op_stage = "停止服务并清理配置与运行状态"
            else:
                op_stage = "停止服务并卸载插件（保留用户数据）"
            op_runner = lambda _op_id: self.hub_server.installer.uninstall(pkg_id, clean_mode=clean_mode)
        elif req_path == "/api/plugin/clean-data":
            op_kind = "plugin_clean_data"
            op_scopes = [f"plugin:{pkg_id}", "host:lifecycle"]
            op_title = f"清理插件残留数据 {pkg_id}"
            op_stage = (
                "正在彻底清理受管残留目录"
                if clean_mode == "all"
                else "正在清理配置与运行状态残留目录"
            )
            op_runner = lambda _op_id: self.hub_server.installer.clean_uninstalled_data(pkg_id, clean_mode=clean_mode)
        elif req_path == "/api/native-projection":
            op_kind = "plugin_projection"
            op_scopes = [f"plugin:{pkg_id}", "host:lifecycle"]
            op_title = f"{'固定' if proj_enabled else '取消固定'}原生入口 {pkg_id}"
            op_stage = "更新原生应用入口投影"
            op_runner = lambda _op_id: self.hub_server.installer.set_native_projection(pkg_id, enabled=proj_enabled)
        elif req_path in ("/api/plugin/start", "/api/plugin/stop", "/api/plugin/restart"):
            svc_action = req_path.rsplit("/", 1)[-1]
            svc_verb = {"start": "启动", "stop": "停止", "restart": "重启"}[svc_action]
            op_kind = f"plugin_{svc_action}"
            op_scopes = [f"plugin:{pkg_id}"]
            op_title = f"{svc_verb}插件 {pkg_id}"
            op_stage = f"{svc_verb}插件服务"
            op_runner = lambda _op_id, _action=svc_action: self.hub_server.installer.control_plugin_service(
                pkg_id, _action
            )
        else:
            op_kind = "plugin_clear_cache"
            op_scopes = [f"plugin:{pkg_id}"]
            op_title = f"清理插件缓存 {pkg_id}"
            op_stage = "清理受管缓存目录"
            op_runner = lambda _op_id: self.hub_server.installer.clear_plugin_cache(pkg_id)

        if "host:lifecycle" in op_scopes:
            uc = self.hub_server.update_center
            if uc is not None and uc.has_active_batch():
                self._send_json(
                    HTTPStatus.CONFLICT,
                    {
                        "ok": False,
                        "errorCode": "OPERATION_IN_PROGRESS",
                        "error": "批量更新正在进行中，请等待完成或取消后再操作。",
                    },
                )
                return

        def run_plugin_operation(op_id: str) -> dict[str, Any]:
            if "host:lifecycle" in op_scopes:
                # An independent update worker can replace the catalog and restart this process.
                with _deploy_lock(self.hub_server.installer.root):
                    res_inner = op_runner(op_id)
            else:
                res_inner = op_runner(op_id)
            if req_path in ("/api/install", "/api/install/manual"):
                uc = self.hub_server.update_center
                if uc is not None and isinstance(res_inner, dict):
                    inst_ver = res_inner.get("version")
                    if isinstance(inst_ver, str) and inst_ver:
                        uc.on_plugin_installed(pkg_id, inst_ver)
                au = self._auto_updater()
                if au is not None:
                    au.clear_pause(f"plugin:{pkg_id}")
            return res_inner

        try:
            status_code, res = self.hub_server.operation_coordinator.run_operation(
                kind=op_kind,
                target=pkg_id,
                resource_key=f"plugin:{pkg_id}",
                lock_scopes=op_scopes,
                title=op_title,
                initial_stage=op_stage,
                runner_fn=run_plugin_operation,
                wait_timeout_sec=wait_sec,
                error_mapper=_classify_plugin_operation_error,
            )
            auto_updater = self._auto_updater()
            if req_path in ("/api/install", "/api/install/manual") and auto_updater is not None:
                auto_updater.clear_pause(f"plugin:{pkg_id}")
            self._send_json(status_code, res)
        except OperationConflictError as exc:
            self._send_json(
                exc.status,
                {
                    "ok": False,
                    "errorCode": exc.code,
                    "error": exc.message,
                    **({"activeOperation": exc.active_operation} if exc.active_operation else {}),
                },
            )
        except Exception as exc:
            err_status, err_code, err_msg = _classify_plugin_operation_error(exc)
            self._send_json(
                err_status,
                {"ok": False, "errorCode": err_code, "error": err_msg},
            )

    def _handle_notifications_get(self, base_prefix: str) -> None:
        if self._has_conflicting_client_identity():
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "error": "当前账号无插件中心管理权限"},
            )
            return
        sess = self._verify_session()
        new_token: str | None = None
        if sess is None and self._is_trusted_client():
            new_token, csrf = self._issue_session()
            sess = {
                "token": new_token,
                "csrf": csrf,
                "channel": "app_proxy",
                "epoch": self.hub_server.lan_auth.session_epoch,
            }
        if sess is None:
            self._send_json(
                HTTPStatus.UNAUTHORIZED,
                {"ok": False, "error": "请从小米智能存储客户端重新打开插件中心"},
            )
            return
        if sess.get("channel") == "lan_setup":
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "errorCode": "PASSWORD_RESET_REQUIRED", "error": "请先设置管理密码"},
            )
            return
        payload: dict[str, Any] = {
            "ok": True,
            "notifications": self.hub_server.notification_center.list_visible(),
            "serverNowMs": self.hub_server.notification_center.now_ms(),
            "csrfToken": str(sess["csrf"]),
        }
        headers: dict[str, str] | None = None
        if new_token:
            payload["sessionToken"] = new_token
            headers = {"Set-Cookie": self._session_cookie(new_token, base_prefix)}
        self._send_json(HTTPStatus.OK, payload, headers)

    def _available_alert_sources(self) -> list[dict[str, str]]:
        sources: list[dict[str, str]] = [
            {"id": "all", "label": "全部来源"},
            {"id": "hub", "label": "插件中心"},
        ]
        seen = {"all", "hub"}
        try:
            catalog_state = self.hub_server.installer.get_status()
            packages = catalog_state.get("catalog", {}).get("packages") or []
            for pkg in packages:
                if not isinstance(pkg, dict):
                    continue
                pid = str(pkg.get("id") or "").strip()
                name = str(pkg.get("name") or pid).strip()
                if pid and pid not in seen:
                    seen.add(pid)
                    sources.append({"id": pid, "label": name})
        except Exception:
            for pid, label in (
                ("dockerctl", "Docker 控制台"),
                ("qbittorrent", "qBittorrent"),
                ("motrix", "Motrix"),
                ("micloudbackup", "小米云备份"),
                ("nvr", "摄像头录像"),
            ):
                if pid not in seen:
                    seen.add(pid)
                    sources.append({"id": pid, "label": label})
        return sources

    def _handle_notification_settings_get(self) -> None:
        sess = self._require_auth(mutate=False)
        if not sess:
            return
        settings = self.hub_server.alert_dispatcher.get_public_settings()
        self._send_json(
            HTTPStatus.OK,
            {
                "ok": True,
                "channels": settings["channels"],
                "rules": settings["rules"],
                "availableSources": self._available_alert_sources(),
                "csrfToken": str(sess["csrf"]),
            },
        )

    def _handle_notifications_post(self, action: str) -> None:
        if action in (
            "channels/create",
            "channels/update",
            "channels/delete",
            "channels/test",
            "rules/create",
            "rules/update",
            "rules/delete",
        ):
            self._handle_notification_alert_mutation(action)
            return
        if action not in ("upsert", "heartbeat", "remove", "dismiss"):
            self._drain_small_request_body()
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return
        sess = self._require_auth(mutate=True, record_activity=(action != "heartbeat"))
        if not sess:
            return
        center = self.hub_server.notification_center
        try:
            if action == "upsert":
                body = self._read_strict_json_dict(
                    max_bytes=8192,
                    allowed_keys={
                        "id",
                        "ownerPluginId",
                        "ownerLabel",
                        "title",
                        "status",
                        "stage",
                        "progressMode",
                        "percent",
                        "detail",
                        "error",
                        "actionKind",
                        "actionTarget",
                        "linkAction",
                        "testId",
                        "leaseMs",
                    },
                )
                item = center.upsert(body)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "notification": item,
                        "notifications": center.list_visible(),
                        "serverNowMs": center.now_ms(),
                    },
                )
                return
            if action == "heartbeat":
                body = self._read_strict_json_dict(
                    max_bytes=2048,
                    allowed_keys={"id", "ownerPluginId"},
                )
                nid = self._require_str_field(body, "id") or ""
                owner_id = self._require_str_field(body, "ownerPluginId", required=False)
                alive = center.heartbeat(nid, owner_plugin_id=owner_id)
                self._send_json(HTTPStatus.OK, {"ok": True, "alive": alive})
                return
            if action == "remove":
                body = self._read_strict_json_dict(
                    max_bytes=2048,
                    allowed_keys={"id", "ownerPluginId"},
                )
                nid = self._require_str_field(body, "id") or ""
                owner_id = self._require_str_field(body, "ownerPluginId", required=True) or ""
                removed = center.remove(nid, owner_plugin_id=owner_id)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "removed": removed,
                        "notifications": center.list_visible(),
                        "serverNowMs": center.now_ms(),
                    },
                )
                return
            body = self._read_strict_json_dict(
                max_bytes=2048,
                allowed_keys={"id", "clearFinished"},
            )
            nid = self._require_str_field(body, "id", required=False)
            raw_clear = body.get("clearFinished", False)
            if not isinstance(raw_clear, bool):
                raise NotificationValidationError("clearFinished 必须为布尔值")
            dismissed_count = center.dismiss(notification_id=nid, clear_finished=raw_clear)
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "dismissedCount": dismissed_count,
                    "notifications": center.list_visible(),
                    "serverNowMs": center.now_ms(),
                },
            )
        except NotificationActiveError as exc:
            self._send_json(
                HTTPStatus.CONFLICT,
                {"ok": False, "errorCode": "NOTIFICATION_ACTIVE", "error": str(exc)},
            )
        except (NotificationValidationError, HubError) as exc:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "errorCode": "INVALID_NOTIFICATION", "error": str(exc)},
            )

    def _handle_notification_alert_mutation(self, action: str) -> None:
        sess = self._require_auth(mutate=True)
        if not sess:
            return
        dispatcher = self.hub_server.alert_dispatcher
        channel_allowed_keys = {
            "id",
            "name",
            "kind",
            "enabled",
            "url",
            "secret",
            "clearSecret",
            "group",
            "customHeaderName",
            "customHeaderValue",
            "clearCustomHeaderValue",
            "botToken",
            "chatId",
            "apiBaseUrl",
            "host",
            "port",
            "security",
            "username",
            "password",
            "clearPassword",
            "fromAddress",
            "toAddresses",
        }
        rule_allowed_keys = {"id", "name", "enabled", "statuses", "sources", "channelIds"}
        try:
            if action == "channels/create":
                body = self._read_strict_json_dict(max_bytes=16384, allowed_keys=channel_allowed_keys - {"id"})
                channel = dispatcher.create_channel(body)
                settings = dispatcher.get_public_settings()
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "channel": channel, "channels": settings["channels"], "rules": settings["rules"]},
                )
                return
            if action == "channels/update":
                body = self._read_strict_json_dict(max_bytes=16384, allowed_keys=channel_allowed_keys)
                cid = self._require_str_field(body, "id") or ""
                channel = dispatcher.update_channel(cid, body)
                settings = dispatcher.get_public_settings()
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "channel": channel, "channels": settings["channels"], "rules": settings["rules"]},
                )
                return
            if action == "channels/delete":
                body = self._read_strict_json_dict(max_bytes=2048, allowed_keys={"id"})
                cid = self._require_str_field(body, "id") or ""
                deleted = dispatcher.delete_channel(cid)
                settings = dispatcher.get_public_settings()
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "deleted": deleted, "channels": settings["channels"], "rules": settings["rules"]},
                )
                return
            if action == "channels/test":
                body = self._read_strict_json_dict(max_bytes=2048, allowed_keys={"id", "channelId"})
                cid = self._require_str_field(body, "channelId", required=False) or self._require_str_field(
                    body, "id", required=True
                ) or ""
                result = dispatcher.send_test_channel(cid)
                settings = dispatcher.get_public_settings()
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "result": result,
                        "channels": settings["channels"],
                        "rules": settings["rules"],
                    },
                )
                return
            if action == "rules/create":
                body = self._read_strict_json_dict(max_bytes=8192, allowed_keys=rule_allowed_keys - {"id"})
                rule = dispatcher.create_rule(body)
                settings = dispatcher.get_public_settings()
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "rule": rule, "rules": settings["rules"]},
                )
                return
            if action == "rules/update":
                body = self._read_strict_json_dict(max_bytes=8192, allowed_keys=rule_allowed_keys)
                rid = self._require_str_field(body, "id") or ""
                rule = dispatcher.update_rule(rid, body)
                settings = dispatcher.get_public_settings()
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "rule": rule, "rules": settings["rules"]},
                )
                return
            if action == "rules/delete":
                body = self._read_strict_json_dict(max_bytes=2048, allowed_keys={"id"})
                rid = self._require_str_field(body, "id") or ""
                deleted = dispatcher.delete_rule(rid)
                settings = dispatcher.get_public_settings()
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "deleted": deleted, "rules": settings["rules"]},
                )
                return
        except AlertValidationError as exc:
            status = HTTPStatus.NOT_FOUND if exc.code in ("CHANNEL_NOT_FOUND", "RULE_NOT_FOUND") else HTTPStatus.BAD_REQUEST
            self._send_json(status, {"ok": False, "errorCode": exc.code, "error": str(exc)})
        except HubError as exc:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "errorCode": "INVALID_ALERT_CONFIG", "error": str(exc)},
            )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Xiaomi NAS Plugin Hub web service")
    parser.add_argument("--host", default=os.environ.get("HOST", "").strip() or "127.0.0.1")
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument(
        "--unix-socket",
        default=os.environ.get("UNIX_SOCKET", DEFAULT_UNIX_SOCKET).strip(),
        help="Permission-isolated Unix domain socket path for Nginx reverse proxy",
    )
    parser.add_argument(
        "--socket-group",
        default=os.environ.get("SOCKET_GROUP", "").strip() or DEFAULT_SOCKET_GROUP,
        help="Group name or GID granted rw access to the Unix domain socket",
    )
    parser.add_argument("--user-id", default=os.environ.get("NAS_USER_ID", "").strip() or "u10001")
    parser.add_argument(
        "--catalog-dir",
        type=Path,
        default=Path(os.environ.get("CATALOG_DIR", "").strip() or "/data/plugin/plugin-hub/catalog"),
    )
    parser.add_argument(
        "--public-key",
        type=Path,
        default=Path(
            os.environ.get("PUBLIC_KEY", "").strip() or "/data/plugin/plugin-hub/trusted-repository-public.pem"
        ),
    )
    parser.add_argument("--root", type=Path, default=Path(os.environ.get("NAS_ROOT", "").strip() or "/"))
    _raw_native_access = os.environ.get("NATIVE_ACCESS_FILE", "").strip()
    parser.add_argument(
        "--native-access-file",
        type=Path,
        default=None,
        help="Authenticated NAS account whitelist for the native CGI bridge",
    )
    _raw_proxy_token_file = os.environ.get("GATEWAY_PROXY_TOKEN_FILE", "").strip()
    parser.add_argument(
        "--proxy-token-file",
        type=Path,
        default=Path(_raw_proxy_token_file) if _raw_proxy_token_file else None,
        help="Shared gateway proxy token file for native CGI bridge",
    )
    parser.add_argument(
        "--lan-tls-host",
        default=os.environ.get("LAN_TLS_HOST", "").strip() or DEFAULT_LAN_TLS_HOST,
        help="Bind host for standalone HTTPS LAN business listener (default: 0.0.0.0)",
    )
    parser.add_argument(
        "--lan-tls-port",
        type=int,
        default=None,
        help="Port for standalone HTTPS LAN business listener (default: 18443, 0 disables)",
    )
    _raw_lan_tls_cert = os.environ.get("LAN_TLS_CERT", "").strip()
    parser.add_argument(
        "--lan-tls-cert",
        type=Path,
        default=Path(_raw_lan_tls_cert) if _raw_lan_tls_cert else None,
        help="PEM certificate path for standalone HTTPS LAN listener (auto-generated if absent)",
    )
    _raw_lan_tls_key = os.environ.get("LAN_TLS_KEY", "").strip()
    parser.add_argument(
        "--lan-tls-key",
        type=Path,
        default=Path(_raw_lan_tls_key) if _raw_lan_tls_key else None,
        help="PEM private key path for standalone HTTPS LAN listener (auto-generated if absent)",
    )
    parser.add_argument(
        "--disable-lan-tls",
        action="store_true",
        help="Disable standalone HTTPS LAN business listener",
    )
    args = parser.parse_args(argv)
    if args.port is None:
        raw_port = os.environ.get("PORT", "").strip()
        if raw_port:
            try:
                args.port = int(raw_port)
            except ValueError:
                parser.error(f"Invalid PORT environment value: {raw_port!r}")
        else:
            args.port = 18119
    if not (0 <= int(args.port) <= 65535):
        parser.error(f"Port out of range (0..65535): {args.port}")
    if args.lan_tls_port is None:
        raw_lan_port = os.environ.get("LAN_TLS_PORT", "").strip()
        if raw_lan_port:
            try:
                args.lan_tls_port = int(raw_lan_port)
            except ValueError:
                parser.error(f"Invalid LAN_TLS_PORT environment value: {raw_lan_port!r}")
        else:
            args.lan_tls_port = DEFAULT_LAN_TLS_PORT
    if not (0 <= int(args.lan_tls_port) <= 65535):
        parser.error(f"LAN TLS port out of range (0..65535): {args.lan_tls_port}")
    args.unix_socket = str(args.unix_socket or "").strip()
    os.umask(0o077)
    raw_uid = (args.user_id or "").strip() or "u10001"
    owner_uid = raw_uid if raw_uid.startswith("u") else f"u{raw_uid}"
    effective_native_access = (
        args.native_access_file
        if args.native_access_file is not None
        else (Path(_raw_native_access) if _raw_native_access else None)
    )
    admin_users, proxy_token = load_native_access_and_proxy_token(
        native_access_file=effective_native_access,
        proxy_token_file=args.proxy_token_file,
        owner_uid=owner_uid,
        optional_native_access=(args.native_access_file is None and bool(_raw_native_access)),
    )

    hub_logger = log_utils.configure_service_logger(
        "hub",
        root=args.root,
        default_log_dir=native_entry.hub_log_dir(args.root),
        settings_path=native_entry.hub_log_settings_path(args.root),
    )
    installer = HubInstaller(
        catalog_dir=args.catalog_dir,
        public_key=args.public_key,
        user_id=owner_uid,
        root=args.root,
        execute_system=True,
        logger=hub_logger,
    )
    session_signing_key = load_or_create_plugin_secret(installer.hub_root / "session-signing.key")

    with sigterm_shutdown_context() as (stop_requested, register_active_server, dispatched_box):
        if args.unix_socket and hasattr(socket, "AF_UNIX"):
            unix_srv: HubUnixWebServer | None = None
            health_srv: HubWebServer | None = None
            health_thread: threading.Thread | None = None
            health_started = False
            lan_tls_srv: HubWebServer | None = None
            lan_tls_thread: threading.Thread | None = None
            lan_tls_started = False
            try:
                lan_tls_cert_path: Path | None = None
                lan_ssl_ctx: ssl.SSLContext | None = None
                if not args.disable_lan_tls and int(args.lan_tls_port) > 0:
                    tls_dir = installer.hub_root / "tls"
                    cert_path = args.lan_tls_cert if args.lan_tls_cert is not None else (tls_dir / "lan-cert.pem")
                    key_path = args.lan_tls_key if args.lan_tls_key is not None else (tls_dir / "lan-key.pem")
                    try:
                        ensure_lan_tls_certificate(cert_path, key_path, managed_key=args.lan_tls_key is None)
                        lan_ssl_ctx = create_lan_ssl_context(cert_path, key_path)
                        lan_tls_cert_path = cert_path
                    except Exception as exc:
                        log_utils.log_event(
                            hub_logger,
                            logging.ERROR,
                            "lan_https_setup_failed",
                            port=int(args.lan_tls_port),
                            exc_type=type(exc).__name__,
                        )

                unix_srv = HubUnixWebServer(
                    args.unix_socket,
                    installer=installer,
                    proxy_token=None,
                    cgi_proxy_token=proxy_token,
                    socket_group=args.socket_group,
                    admin_users=admin_users,
                    require_account_header=bool(admin_users is not None),
                    session_signing_key=session_signing_key,
                    lan_tls_cert_path=lan_tls_cert_path,
                    lan_tls_port=int(args.lan_tls_port),
                    logger=hub_logger,
                )
                health_srv = HubWebServer(
                    (args.host, args.port),
                    installer=installer,
                    trusted_proxy=False,
                    health_only=True,
                    session_signing_key=session_signing_key,
                )
                health_thread = threading.Thread(
                    target=health_srv.serve_forever,
                    name="hub-health-tcp",
                    daemon=True,
                )
                health_thread.start()
                health_started = True

                if lan_ssl_ctx is not None and lan_tls_cert_path is not None:
                    try:
                        lan_tls_srv = HubWebServer(
                            (args.lan_tls_host, int(args.lan_tls_port)),
                            installer=installer,
                            admin_users=admin_users,
                            trusted_proxy=False,
                            proxy_token=None,
                            cgi_proxy_token=None,
                            health_only=False,
                            session_signing_key=session_signing_key,
                            ssl_context=lan_ssl_ctx,
                            shared_security_from=unix_srv,
                            lan_tls_cert_path=lan_tls_cert_path,
                            lan_tls_port=int(args.lan_tls_port),
                        )
                        lan_tls_thread = threading.Thread(
                            target=lan_tls_srv.serve_forever,
                            name="hub-lan-https",
                            daemon=True,
                        )
                        lan_tls_thread.start()
                        lan_tls_started = True
                    except Exception as exc:
                        log_utils.log_event(
                            hub_logger,
                            logging.ERROR,
                            "lan_https_bind_failed",
                            port=int(args.lan_tls_port),
                            exc_type=type(exc).__name__,
                        )
                        if lan_tls_srv is not None:
                            lan_tls_srv.server_close()
                            lan_tls_srv = None

                if unix_srv.auto_updater is not None:
                    unix_srv.auto_updater.start()
                register_active_server(unix_srv)
                log_utils.log_event(
                    hub_logger,
                    logging.INFO,
                    "service_started",
                    version=HUB_VERSION,
                    unix_socket=True,
                    lan_tls_port=int(args.lan_tls_port) if lan_tls_started else 0,
                    persist=True,
                )
                if not stop_requested.is_set() or dispatched_box[0]:
                    try:
                        unix_srv.serve_forever()
                    except KeyboardInterrupt:
                        pass
            finally:
                log_utils.log_event(hub_logger, logging.INFO, "service_stopped", version=HUB_VERSION, persist=True)
                register_active_server(None)
                if unix_srv is not None and unix_srv.auto_updater is not None:
                    unix_srv.auto_updater.stop()
                if unix_srv is not None and unix_srv.update_center is not None:
                    unix_srv.update_center.stop()
                try:
                    if unix_srv is not None:
                        unix_srv.server_close()
                finally:
                    try:
                        if lan_tls_started and lan_tls_srv is not None:
                            lan_tls_srv.shutdown()
                    finally:
                        try:
                            if lan_tls_started and lan_tls_thread is not None:
                                lan_tls_thread.join(timeout=2.0)
                        finally:
                            try:
                                if lan_tls_srv is not None:
                                    lan_tls_srv.server_close()
                            finally:
                                try:
                                    if health_started and health_srv is not None:
                                        health_srv.shutdown()
                                finally:
                                    try:
                                        if health_started and health_thread is not None:
                                            health_thread.join(timeout=2.0)
                                    finally:
                                        if health_srv is not None:
                                            health_srv.server_close()
            return 0

        srv: HubWebServer | None = None
        try:
            srv = HubWebServer(
                (args.host, args.port),
                installer=installer,
                admin_users=admin_users,
                trusted_proxy=False,
                proxy_token=None,
                cgi_proxy_token=None,
                session_signing_key=session_signing_key,
                logger=hub_logger,
            )
            if srv.auto_updater is not None:
                srv.auto_updater.start()
            register_active_server(srv)
            log_utils.log_event(
                hub_logger,
                logging.INFO,
                "service_started",
                version=HUB_VERSION,
                unix_socket=False,
                port=int(args.port),
                persist=True,
            )
            if not stop_requested.is_set() or dispatched_box[0]:
                try:
                    srv.serve_forever()
                except KeyboardInterrupt:
                    pass
        finally:
            log_utils.log_event(hub_logger, logging.INFO, "service_stopped", version=HUB_VERSION, persist=True)
            register_active_server(None)
            if srv is not None and srv.auto_updater is not None:
                srv.auto_updater.stop()
            if srv is not None and srv.update_center is not None:
                srv.update_center.stop()
            if srv is not None:
                srv.server_close()
        return 0


if __name__ == "__main__":
    raise SystemExit(main())

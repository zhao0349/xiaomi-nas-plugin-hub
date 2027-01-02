"""Narrow stdlib-only runtime primitives shared across plugins."""

from __future__ import annotations

from .errors import SecurityBoundaryError
from .http_handler import ZeroTrustPluginRequestHandler
from .http_server import ZeroTrustPluginHTTPServer
from .private_io import (
    atomic_write_private_bytes,
    atomic_write_private_json,
    ensure_private_dir,
    load_native_access_and_proxy_token,
    read_private_json,
    read_regular_file_bytes,
)
from .sandbox import DataPoolSandbox
from .socket_lifecycle import sigterm_shutdown_context
from .ssrf import is_forbidden_ssrf_ip, unwrap_ip_addresses

__all__ = [
    "DataPoolSandbox",
    "SecurityBoundaryError",
    "ZeroTrustPluginHTTPServer",
    "ZeroTrustPluginRequestHandler",
    "atomic_write_private_bytes",
    "atomic_write_private_json",
    "ensure_private_dir",
    "is_forbidden_ssrf_ip",
    "load_native_access_and_proxy_token",
    "read_private_json",
    "read_regular_file_bytes",
    "sigterm_shutdown_context",
    "unwrap_ip_addresses",
]

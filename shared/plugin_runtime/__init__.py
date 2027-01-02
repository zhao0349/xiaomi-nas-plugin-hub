"""Narrow host-and-plugin runtime primitives for Xiaomi NAS Plugin Hub.

Exports only the plugin-consumed security, sandbox, and zero-trust HTTP
primitives plus the deterministic adapter Python package naming rule.
Hub-private LAN authentication classes stay exclusively in ``hub/security.py``.
"""

from __future__ import annotations

import re

from .http_handler import (
    ORIGIN_SCHEME_RE,
    ZeroTrustHttpHandlerMixin,
    ZeroTrustPluginRequestHandler,
    check_mutation_origin_headers,
)
from .http_server import (
    ZeroTrustPluginHTTPServer,
    is_authorized_admin_dn,
    prepare_unix_socket_path,
    reject_overloaded_http_request,
    resolve_socket_gid,
    sigterm_shutdown_context,
)
from .sandbox import DataPoolSandbox
from .security_io import (
    DEFAULT_CSP,
    FORBIDDEN_CONTROL_OR_INVISIBLE_NAME_RE,
    FORBIDDEN_SYSTEM_PREFIXES,
    IPV4_THIS_NETWORK,
    IPV6_COMPAT_NETWORK,
    IPV6_LOCAL_NAT64_NETWORK,
    MAX_SUBFOLDER_NAME_CHARS,
    MAX_SUBFOLDER_NAME_UTF8_BYTES,
    NON_ADMIN_ROLES,
    RESERVED_INTERNAL_DIR_NAMES,
    SAFE_SUBFOLDER_NAME_RE,
    WINDOWS_FORBIDDEN_NAME_CHARS_RE,
    WINDOWS_RESERVED_DEVICE_NAMES,
    SecurityBoundaryError,
    account_in_admin_users,
    atomic_write_private_bytes,
    atomic_write_private_json,
    ensure_private_dir,
    extract_cookie_value,
    is_forbidden_ssrf_ip,
    leaf_certificate_sha256,
    load_native_access_and_proxy_token,
    normalize_admin_users,
    read_private_json,
    read_regular_file_bytes,
    read_stream_with_deadline,
    resolve_data_owner_identity,
    resolve_data_owner_ids,
    safe_child_path,
    unwrap_ip_addresses,
    validate_http_header_part,
    validate_subfolder_name,
)

ADAPTER_PACKAGE_PREFIX = "xmhub_"
_VALID_PLUGIN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


def adapter_package_name(plugin_id: str) -> str:
    """Return the deterministic, valid Python package name for an adapter backend.

    Examples: ``115sync`` -> ``xmhub_115sync``, ``dockerctl`` -> ``xmhub_dockerctl``.
    """
    normalized = str(plugin_id or "").strip().lower()
    if not _VALID_PLUGIN_ID_RE.fullmatch(normalized):
        raise ValueError(f"Invalid plugin_id for adapter package name: {plugin_id!r}")
    pkg = f"{ADAPTER_PACKAGE_PREFIX}{normalized.replace('-', '_')}"
    if not pkg.isidentifier():
        raise ValueError(f"Derived adapter package name is not a valid Python identifier: {pkg!r}")
    return pkg


__all__ = [
    "ADAPTER_PACKAGE_PREFIX",
    "DEFAULT_CSP",
    "DataPoolSandbox",
    "FORBIDDEN_CONTROL_OR_INVISIBLE_NAME_RE",
    "FORBIDDEN_SYSTEM_PREFIXES",
    "IPV4_THIS_NETWORK",
    "IPV6_COMPAT_NETWORK",
    "IPV6_LOCAL_NAT64_NETWORK",
    "MAX_SUBFOLDER_NAME_CHARS",
    "MAX_SUBFOLDER_NAME_UTF8_BYTES",
    "NON_ADMIN_ROLES",
    "ORIGIN_SCHEME_RE",
    "RESERVED_INTERNAL_DIR_NAMES",
    "SAFE_SUBFOLDER_NAME_RE",
    "SecurityBoundaryError",
    "WINDOWS_FORBIDDEN_NAME_CHARS_RE",
    "WINDOWS_RESERVED_DEVICE_NAMES",
    "ZeroTrustHttpHandlerMixin",
    "ZeroTrustPluginHTTPServer",
    "ZeroTrustPluginRequestHandler",
    "account_in_admin_users",
    "adapter_package_name",
    "atomic_write_private_bytes",
    "atomic_write_private_json",
    "check_mutation_origin_headers",
    "ensure_private_dir",
    "extract_cookie_value",
    "is_authorized_admin_dn",
    "is_forbidden_ssrf_ip",
    "leaf_certificate_sha256",
    "load_native_access_and_proxy_token",
    "normalize_admin_users",
    "prepare_unix_socket_path",
    "read_private_json",
    "read_regular_file_bytes",
    "read_stream_with_deadline",
    "reject_overloaded_http_request",
    "resolve_data_owner_identity",
    "resolve_data_owner_ids",
    "resolve_socket_gid",
    "safe_child_path",
    "sigterm_shutdown_context",
    "unwrap_ip_addresses",
    "validate_http_header_part",
    "validate_subfolder_name",
]

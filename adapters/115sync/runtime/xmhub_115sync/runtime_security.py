"""Bind host `hub.security` primitives into the CloudSync family runtime."""

from __future__ import annotations

from hub.security import (
    DataPoolSandbox,
    SecurityBoundaryError,
    ZeroTrustPluginHTTPServer,
    ZeroTrustPluginRequestHandler,
    atomic_write_private_bytes,
    ensure_private_dir,
    is_forbidden_ssrf_ip,
    load_native_access_and_proxy_token,
    read_private_json,
    read_regular_file_bytes,
    sigterm_shutdown_context,
    unwrap_ip_addresses,
)
from shared.plugin_families.cloudsync.security_bridge import (
    SecurityRuntime,
    register_security_runtime,
)


def build_security_runtime() -> SecurityRuntime:
    return SecurityRuntime(
        DataPoolSandbox=DataPoolSandbox,
        SecurityBoundaryError=SecurityBoundaryError,
        ZeroTrustPluginHTTPServer=ZeroTrustPluginHTTPServer,
        ZeroTrustPluginRequestHandler=ZeroTrustPluginRequestHandler,
        atomic_write_private_bytes=atomic_write_private_bytes,
        ensure_private_dir=ensure_private_dir,
        is_forbidden_ssrf_ip=is_forbidden_ssrf_ip,
        load_native_access_and_proxy_token=load_native_access_and_proxy_token,
        read_private_json=read_private_json,
        read_regular_file_bytes=read_regular_file_bytes,
        sigterm_shutdown_context=sigterm_shutdown_context,
        unwrap_ip_addresses=unwrap_ip_addresses,
    )


def ensure_security_registered() -> SecurityRuntime:
    return register_security_runtime(build_security_runtime())

"""115 Cloud Backup (`115sync`) adapter package."""

from __future__ import annotations

from shared.plugin_families.cloudsync.backend import CloudSyncBackend
from shared.plugin_families.cloudsync.filters import CloudProviderError
from shared.plugin_families.cloudsync.http_server import (
    build_cloudsync_http_classes,
    run_cloudsync_cli as _run_cloudsync_cli,
)
from shared.plugin_families.cloudsync.provider_registry import (
    CloudSyncProviderDriver,
    register_provider_driver,
)
from shared.plugin_families.cloudsync.security_bridge import DEFAULT_115_PART_BYTES
from .envelope import (
    _build_oss_v1_url_and_headers,
    _parse_oss_initiate_upload_id,
    validate_115_api_envelope,
)
from .runtime_security import build_security_runtime, ensure_security_registered
from .transfer_adapter import Open115TransferAdapter

_SECURITY_RUNTIME = ensure_security_registered()
register_provider_driver(
    CloudSyncProviderDriver(
        provider_id="115sync",
        adapter_cls=Open115TransferAdapter,
        validate_envelope=validate_115_api_envelope,
        default_part_bytes=DEFAULT_115_PART_BYTES,
    )
)
CloudSyncHTTPServer, CloudSyncRequestHandler = build_cloudsync_http_classes(_SECURITY_RUNTIME)


def run_cloudsync_cli(
    provider_id: str,
    default_port: int,
    default_socket: str,
    argv: list[str] | None = None,
) -> int:
    ensure_security_registered()
    return _run_cloudsync_cli(
        provider_id=provider_id,
        default_port=default_port,
        default_socket=default_socket,
        argv=argv,
        server_cls=CloudSyncHTTPServer,
    )


def run_115sync_cli(argv: list[str] | None = None) -> int:
    return run_cloudsync_cli(
        provider_id="115sync",
        default_port=18115,
        default_socket="/run/xiaomi-115-sync/http.sock",
        argv=argv,
    )


__all__ = [
    "CloudProviderError",
    "CloudSyncBackend",
    "CloudSyncHTTPServer",
    "CloudSyncRequestHandler",
    "Open115TransferAdapter",
    "_build_oss_v1_url_and_headers",
    "_parse_oss_initiate_upload_id",
    "build_security_runtime",
    "ensure_security_registered",
    "run_115sync_cli",
    "run_cloudsync_cli",
    "validate_115_api_envelope",
]

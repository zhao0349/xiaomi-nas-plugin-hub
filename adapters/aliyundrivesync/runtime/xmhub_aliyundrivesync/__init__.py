"""AliyunDrive Backup (`aliyundrivesync`) adapter package."""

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
from shared.plugin_families.cloudsync.security_bridge import DEFAULT_ALIPAN_PART_BYTES
from .envelope import validate_alipan_api_payload
from .runtime_security import build_security_runtime, ensure_security_registered
from .transfer_adapter import AliyunDriveOpenTransferAdapter

_SECURITY_RUNTIME = ensure_security_registered()
register_provider_driver(
    CloudSyncProviderDriver(
        provider_id="aliyundrivesync",
        adapter_cls=AliyunDriveOpenTransferAdapter,
        validate_envelope=validate_alipan_api_payload,
        default_part_bytes=DEFAULT_ALIPAN_PART_BYTES,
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


def run_aliyundrivesync_cli(argv: list[str] | None = None) -> int:
    return run_cloudsync_cli(
        provider_id="aliyundrivesync",
        default_port=18117,
        default_socket="/run/xiaomi-aliyundrive-sync/http.sock",
        argv=argv,
    )


__all__ = [
    "AliyunDriveOpenTransferAdapter",
    "CloudProviderError",
    "CloudSyncBackend",
    "CloudSyncHTTPServer",
    "CloudSyncRequestHandler",
    "build_security_runtime",
    "ensure_security_registered",
    "run_aliyundrivesync_cli",
    "run_cloudsync_cli",
    "validate_alipan_api_payload",
]

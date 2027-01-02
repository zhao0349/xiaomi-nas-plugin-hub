"""Shared provider-agnostic CloudSync engine for 115sync and aliyundrivesync."""

from __future__ import annotations

from .backend import CloudSyncBackend
from .gateway import CloudProviderGateway, CloudSyncProviderDriver, RealHttpCloudProviderGateway
from .http_server import CloudSyncHTTPServer, CloudSyncRequestHandler, run_cloudsync_cli
from .io_guard import TransferIoGuard
from .policy import CloudProviderError, normalize_cloud_remote_path

__all__ = [
    "CloudProviderError",
    "CloudProviderGateway",
    "CloudSyncBackend",
    "CloudSyncHTTPServer",
    "CloudSyncProviderDriver",
    "CloudSyncRequestHandler",
    "RealHttpCloudProviderGateway",
    "TransferIoGuard",
    "normalize_cloud_remote_path",
    "run_cloudsync_cli",
]

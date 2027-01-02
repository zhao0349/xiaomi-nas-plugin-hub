"""Shared downloader family backend package (driver-agnostic)."""

from .backend import DownloadBackend
from .driver_protocol import (
    MANAGED_ENGINE_SPECS,
    BaseDownloadEngineDriver,
    DownloadEngineDriver,
    build_default_download_driver,
    get_download_engine_spec,
    register_download_provider,
)
from .http_server import DownloadHTTPServer, DownloadRequestHandler, run_download_cli
from .validation import (
    MANAGED_IDLE_IO_LABEL_KEY,
    MANAGED_IDLE_IO_PROFILE_VERSION,
    infer_download_task_name,
    validate_download_source_uri,
    validate_engine_image_ref,
    validate_rfc1918_bridge_cidr,
)

__all__ = [
    "BaseDownloadEngineDriver",
    "DownloadBackend",
    "DownloadEngineDriver",
    "DownloadHTTPServer",
    "DownloadRequestHandler",
    "MANAGED_ENGINE_SPECS",
    "MANAGED_IDLE_IO_LABEL_KEY",
    "MANAGED_IDLE_IO_PROFILE_VERSION",
    "build_default_download_driver",
    "get_download_engine_spec",
    "infer_download_task_name",
    "register_download_provider",
    "run_download_cli",
    "validate_download_source_uri",
    "validate_engine_image_ref",
    "validate_rfc1918_bridge_cidr",
]

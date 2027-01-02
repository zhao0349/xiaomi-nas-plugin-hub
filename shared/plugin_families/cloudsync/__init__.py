"""Shared CloudSync plugin family (115sync & aliyundrivesync)."""

from __future__ import annotations

from .backend import CloudSyncBackend
from .filters import CloudProviderError, normalize_cloud_remote_path
from .gateway import RealHttpCloudProviderGateway
from .http_server import (
    CloudSyncHTTPServerMixin,
    CloudSyncRequestHandlerMixin,
    build_cloudsync_http_classes,
    run_cloudsync_cli,
)
from .io_guard import TransferIoGuard
from .provider_registry import (
    CloudSyncProviderDriver,
    get_provider_driver,
    has_provider_driver,
    register_provider_driver,
)
from .security_bridge import (
    DEFAULT_115_PART_BYTES,
    DEFAULT_ALIPAN_PART_BYTES,
    MAX_BACKEND_STATE_JSON_BYTES,
    MAX_TRANSFER_HISTORY_ENTRIES,
    MAX_TRANSFER_HISTORY_JSON_BYTES,
    MAX_UPLOAD_STATE_JSON_BYTES,
    PRE_HASH_115_BYTES,
    PROGRESS_PERSIST_INTERVAL_BYTES,
    PROGRESS_PERSIST_INTERVAL_SEC,
    PROVIDER_USER_AGENT,
    SCHEDULE_INTERVAL_SECONDS,
    TRANSFER_CHUNK_BYTES,
    TRANSFER_LEDGER_COMPACT_MAX_BYTES,
    TRANSFER_LEDGER_COMPACT_MAX_ENTRIES,
    TRANSFER_LEDGER_JOURNAL_FLUSH_BYTES,
    TRANSFER_LEDGER_JOURNAL_FLUSH_ENTRIES,
    TRANSFER_LEDGER_JOURNAL_FLUSH_SEC,
    TRANSFER_LEDGER_JOURNAL_KEY,
    TRANSFER_LEDGER_SHARD_COUNT,
    VALID_CONFLICT_POLICIES,
    VALID_DIRECTIONS,
    VALID_HISTORY_STATUSES,
    VALID_PROVIDERS,
    VALID_SCHEDULES,
    SecurityRuntime,
    get_security_runtime,
    register_security_runtime,
)
from .transfer_fs import CloudProviderGateway
from .transfer_http import _BaseOpenTransferAdapter

__all__ = [
    "CloudProviderError",
    "CloudProviderGateway",
    "CloudSyncBackend",
    "CloudSyncHTTPServerMixin",
    "CloudSyncProviderDriver",
    "CloudSyncRequestHandlerMixin",
    "DEFAULT_115_PART_BYTES",
    "DEFAULT_ALIPAN_PART_BYTES",
    "MAX_BACKEND_STATE_JSON_BYTES",
    "MAX_TRANSFER_HISTORY_ENTRIES",
    "MAX_TRANSFER_HISTORY_JSON_BYTES",
    "MAX_UPLOAD_STATE_JSON_BYTES",
    "PRE_HASH_115_BYTES",
    "PROGRESS_PERSIST_INTERVAL_BYTES",
    "PROGRESS_PERSIST_INTERVAL_SEC",
    "PROVIDER_USER_AGENT",
    "RealHttpCloudProviderGateway",
    "SCHEDULE_INTERVAL_SECONDS",
    "SecurityRuntime",
    "TRANSFER_CHUNK_BYTES",
    "TRANSFER_LEDGER_COMPACT_MAX_BYTES",
    "TRANSFER_LEDGER_COMPACT_MAX_ENTRIES",
    "TRANSFER_LEDGER_JOURNAL_FLUSH_BYTES",
    "TRANSFER_LEDGER_JOURNAL_FLUSH_ENTRIES",
    "TRANSFER_LEDGER_JOURNAL_FLUSH_SEC",
    "TRANSFER_LEDGER_JOURNAL_KEY",
    "TRANSFER_LEDGER_SHARD_COUNT",
    "TransferIoGuard",
    "VALID_CONFLICT_POLICIES",
    "VALID_DIRECTIONS",
    "VALID_HISTORY_STATUSES",
    "VALID_PROVIDERS",
    "VALID_SCHEDULES",
    "_BaseOpenTransferAdapter",
    "build_cloudsync_http_classes",
    "get_provider_driver",
    "get_security_runtime",
    "has_provider_driver",
    "normalize_cloud_remote_path",
    "register_provider_driver",
    "register_security_runtime",
    "run_cloudsync_cli",
]

"""Runtime security & logging bridge for the shared CloudSync plugin family.

Keeps `shared/plugin_families/cloudsync/` free of direct `hub.security` imports:
member adapters (`xmhub_115sync`, `xmhub_aliyundrivesync`) register their host
security primitives at import time before instantiating CloudSync services.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    from hub import log_utils as _cs_log_utils
except ImportError:  # pragma: no cover - isolated fallback
    _cs_log_utils = None  # type: ignore[assignment]


VALID_PROVIDERS = ("115sync", "aliyundrivesync")
VALID_DIRECTIONS = ("upload", "download", "bidirectional")
VALID_CONFLICT_POLICIES = ("conflict_copy", "prefer_local", "prefer_remote")
VALID_SCHEDULES = ("manual", "15m", "1h", "6h", "24h")
SCHEDULE_INTERVAL_SECONDS: dict[str, int] = {
    "15m": 900,
    "1h": 3600,
    "6h": 21600,
    "24h": 86400,
}
TRANSFER_CHUNK_BYTES = 65536
MIN_THROTTLED_CHUNK_BYTES = 4096
PROGRESS_PERSIST_INTERVAL_BYTES = 4 * 1024 * 1024
PROGRESS_PERSIST_INTERVAL_SEC = 2.0
MAX_UPLOAD_STATE_JSON_BYTES = 16 * 1024 * 1024
MAX_BACKEND_STATE_JSON_BYTES = 16 * 1024 * 1024
MAX_TRANSFER_HISTORY_ENTRIES = 500
MAX_TRANSFER_HISTORY_JSON_BYTES = min(512 * 1024, MAX_BACKEND_STATE_JSON_BYTES)
MAX_FILTER_RULES = 64
MAX_FILTER_PATTERN_LEN = 256
MAX_FILE_SIZE_LIMIT_BYTES = 100 * 1024 * 1024 * 1024 * 1024  # 100 TiB
MAX_RATE_LIMIT_KBPS = 10 * 1024 * 1024  # 10 GB/s
TRANSFER_LEDGER_SHARD_COUNT = 16
TRANSFER_LEDGER_JOURNAL_KEY = "__ledger_journal__"
TRANSFER_LEDGER_JOURNAL_FLUSH_ENTRIES = 64
TRANSFER_LEDGER_JOURNAL_FLUSH_BYTES = 64 * 1024
TRANSFER_LEDGER_JOURNAL_FLUSH_SEC = PROGRESS_PERSIST_INTERVAL_SEC
TRANSFER_LEDGER_COMPACT_MAX_BYTES = 2 * 1024 * 1024
TRANSFER_LEDGER_COMPACT_MAX_ENTRIES = 4096
APP_ID_FORMAT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{3,63}$")
SAFE_ACCOUNT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@-]{1,127}$")
VALID_HISTORY_STATUSES = ("transferred", "skipped", "conflicted", "failed")

INTERNAL_STAGING_DIR_NAMES = frozenset(
    {
        ".xiaomi-plugin-hub-staging",
        ".xiaomi-pcbackup-staging",
        ".pcbackup-staging",
        ".webdav-history",
    }
)
PRE_HASH_115_BYTES = 128 * 1024
DEFAULT_115_PART_BYTES = 20 * 1024 * 1024
DEFAULT_ALIPAN_PART_BYTES = 4 * 1024 * 1024
PROVIDER_USER_AGENT = "XiaomiNASPluginHub/1.0"


def _cs_log(
    provider_id: str,
    level: int,
    event: str,
    *,
    persist: bool = False,
    exc_info: Any = False,
    **fields: Any,
) -> None:
    if _cs_log_utils is not None and _cs_log_utils.persistent_log_filename(provider_id):
        _cs_log_utils.log_event(
            _cs_log_utils.get_service_logger(provider_id),
            level,
            event,
            persist=persist,
            exc_info=exc_info,
            **fields,
        )


@dataclass(frozen=True)
class SecurityRuntime:
    """Host security primitives injected by a CloudSync member adapter."""

    DataPoolSandbox: type[Any]
    SecurityBoundaryError: type[Exception]
    ZeroTrustPluginHTTPServer: type[Any]
    ZeroTrustPluginRequestHandler: type[Any]
    atomic_write_private_bytes: Callable[..., Any]
    ensure_private_dir: Callable[..., Any]
    is_forbidden_ssrf_ip: Callable[..., bool]
    load_native_access_and_proxy_token: Callable[..., tuple[Any, Any]]
    read_private_json: Callable[..., Any]
    read_regular_file_bytes: Callable[..., bytes]
    sigterm_shutdown_context: Callable[..., Any]
    unwrap_ip_addresses: Callable[..., Any]


_ACTIVE_SECURITY_RUNTIME: SecurityRuntime | None = None


def register_security_runtime(runtime: SecurityRuntime) -> SecurityRuntime:
    global _ACTIVE_SECURITY_RUNTIME
    _ACTIVE_SECURITY_RUNTIME = runtime
    return runtime


def get_security_runtime() -> SecurityRuntime:
    if _ACTIVE_SECURITY_RUNTIME is None:
        raise RuntimeError(
            "CloudSync SecurityRuntime is not registered; import xmhub_115sync or "
            "xmhub_aliyundrivesync (or call register_security_runtime) first."
        )
    return _ACTIVE_SECURITY_RUNTIME


def security_error_cls() -> type[Exception]:
    return get_security_runtime().SecurityBoundaryError


def make_security_error(code: str, message: str, status: int = 400) -> Exception:
    return security_error_cls()(code, message, status)


def create_data_pool_sandbox(**kwargs: Any) -> Any:
    return get_security_runtime().DataPoolSandbox(**kwargs)


def atomic_write_private_bytes(path: Path, payload: bytes, **kwargs: Any) -> Any:
    return get_security_runtime().atomic_write_private_bytes(path, payload, **kwargs)


def ensure_private_dir(path: Path, **kwargs: Any) -> Any:
    return get_security_runtime().ensure_private_dir(path, **kwargs)


def is_forbidden_ssrf_ip(addr: Any) -> bool:
    return get_security_runtime().is_forbidden_ssrf_ip(addr)


def load_native_access_and_proxy_token(**kwargs: Any) -> tuple[Any, Any]:
    return get_security_runtime().load_native_access_and_proxy_token(**kwargs)


def read_private_json(path: Path, **kwargs: Any) -> Any:
    return get_security_runtime().read_private_json(path, **kwargs)


def read_regular_file_bytes(path: Path, **kwargs: Any) -> bytes:
    return get_security_runtime().read_regular_file_bytes(path, **kwargs)


def sigterm_shutdown_context() -> Any:
    return get_security_runtime().sigterm_shutdown_context()


def unwrap_ip_addresses(addr: Any) -> Any:
    return get_security_runtime().unwrap_ip_addresses(addr)

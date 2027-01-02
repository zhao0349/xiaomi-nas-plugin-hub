"""First-party zero-trust backend package for WebDAV File Bridge (`webdav`)."""

from __future__ import annotations

from .http_server import WebdavHTTPServer, WebdavRequestHandler, run_webdav_cli
from .rclone_runner import (
    MAX_RCLONE_STDERR_BYTES,
    MAX_RCLONE_STDOUT_BYTES,
    _default_rclone_runner,
    normalize_remote_dav_path,
    validate_remote_webdav_url,
)
from .state_store import (
    MAX_WEBDAV_SECRETS_JSON_BYTES,
    MAX_WEBDAV_STATE_JSON_BYTES,
    SCHEDULE_INTERVAL_SEC,
    SCHEDULE_LABELS,
    WebdavStateStore,
)
from .task_executor import WebdavBackend
from .webdav_remote import WebdavRemote
from .webdav_share import WebdavShare

__all__ = [
    "MAX_RCLONE_STDERR_BYTES",
    "MAX_RCLONE_STDOUT_BYTES",
    "MAX_WEBDAV_SECRETS_JSON_BYTES",
    "MAX_WEBDAV_STATE_JSON_BYTES",
    "SCHEDULE_INTERVAL_SEC",
    "SCHEDULE_LABELS",
    "WebdavBackend",
    "WebdavHTTPServer",
    "WebdavRemote",
    "WebdavRequestHandler",
    "WebdavShare",
    "WebdavStateStore",
    "_default_rclone_runner",
    "normalize_remote_dav_path",
    "run_webdav_cli",
    "validate_remote_webdav_url",
]

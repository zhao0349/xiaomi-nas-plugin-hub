"""Unified CloudSyncBackend composed from domain-scoped mixins."""

from __future__ import annotations

from .backend_auth import _CloudSyncAuthMixin
from .backend_cleanup import _CloudSyncCleanupMixin
from .backend_core import _CloudSyncBackendCore
from .backend_history import _CloudSyncHistoryMixin
from .backend_tasks import _CloudSyncTasksMixin
from .backend_transfer import _CloudSyncTransferMixin


class CloudSyncBackend(
    _CloudSyncAuthMixin,
    _CloudSyncCleanupMixin,
    _CloudSyncTasksMixin,
    _CloudSyncHistoryMixin,
    _CloudSyncTransferMixin,
    _CloudSyncBackendCore,
):
    """Zero-trust backend for 115sync and aliyundrivesync workbenches."""


__all__ = ["CloudSyncBackend"]

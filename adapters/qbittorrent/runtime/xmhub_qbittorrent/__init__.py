"""qBittorrent adapter backend package."""

from .driver import (
    QBITTORRENT_ENGINE_SPEC,
    QbittorrentWebApiDriver,
    build_qbittorrent_driver,
)
from .ini_config import (
    QB_IDLE_SAVE_PATH,
    QB_IDLE_SAVE_TMPFS_SPEC,
    probe_qbittorrent_idle_io_hardening,
    sync_qbittorrent_managed_credentials,
)

__all__ = [
    "QBITTORRENT_ENGINE_SPEC",
    "QB_IDLE_SAVE_PATH",
    "QB_IDLE_SAVE_TMPFS_SPEC",
    "QbittorrentWebApiDriver",
    "build_qbittorrent_driver",
    "probe_qbittorrent_idle_io_hardening",
    "sync_qbittorrent_managed_credentials",
]

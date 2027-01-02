"""Motrix adapter backend package."""

from .driver import MOTRIX_ENGINE_SPEC, MotrixServerRpcDriver, build_motrix_driver
from .settings_config import (
    MOTRIX_IDLE_SESSION_SAVE_INTERVAL_SEC,
    probe_motrix_idle_io_hardening,
    sync_motrix_idle_settings,
)

__all__ = [
    "MOTRIX_ENGINE_SPEC",
    "MOTRIX_IDLE_SESSION_SAVE_INTERVAL_SEC",
    "MotrixServerRpcDriver",
    "build_motrix_driver",
    "probe_motrix_idle_io_hardening",
    "sync_motrix_idle_settings",
]

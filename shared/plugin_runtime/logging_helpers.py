"""Optional hub.log_utils bridge shared by Hub services and plugin runtimes."""

from __future__ import annotations

import importlib
import logging
from typing import Any

_UNSET = object()
_cached_log_utils: Any = _UNSET


def get_log_utils() -> Any | None:
    """Lazily resolve optional `hub.log_utils` without static Hub imports."""
    global _cached_log_utils
    if _cached_log_utils is _UNSET:
        try:
            _cached_log_utils = importlib.import_module("hub.log_utils")
        except ImportError:
            _cached_log_utils = None
    return _cached_log_utils


def get_service_logger(service_name: str) -> logging.Logger | None:
    mod = get_log_utils()
    if mod is None:
        return None
    return mod.get_service_logger(service_name)


def configure_service_logger(service_name: str) -> logging.Logger | None:
    mod = get_log_utils()
    if mod is None:
        return None
    return mod.configure_service_logger(service_name)


def log_event(
    logger: logging.Logger | None,
    level: int,
    event: str,
    *,
    persist: bool = False,
    exc_info: Any = False,
    **fields: Any,
) -> None:
    mod = get_log_utils()
    if mod is not None and logger is not None:
        mod.log_event(logger, level, event, persist=persist, exc_info=exc_info, **fields)


def log_service_event(
    service_name: str,
    level: int,
    event: str,
    *,
    persist: bool = False,
    exc_info: Any = False,
    require_persistent_name: bool = False,
    **fields: Any,
) -> None:
    mod = get_log_utils()
    if mod is not None:
        if require_persistent_name and not mod.persistent_log_filename(service_name):
            return
        mod.log_event(
            mod.get_service_logger(service_name),
            level,
            event,
            persist=persist,
            exc_info=exc_info,
            **fields,
        )


def sanitize_route_path(raw_path: str | None) -> str:
    mod = get_log_utils()
    if mod is not None:
        return str(mod.sanitize_route_path(raw_path))
    return "/"

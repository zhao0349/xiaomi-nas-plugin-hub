"""Xiaomi NAS Plugin Hub declarative package, registry, and lifecycle management."""

from __future__ import annotations

from importlib import import_module
from typing import Any

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "HubError": (".installer", "HubError"),
    "HubInstaller": (".installer", "HubInstaller"),
    "RegistryCoordinator": (".registry", "RegistryCoordinator"),
    "load_verified_catalog": (".manifest", "load_verified_catalog"),
    "validate_manifest": (".manifest", "validate_manifest"),
}

__all__ = list(_LAZY_EXPORTS)


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr_name = target
    value = getattr(import_module(mod_name, __name__), attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))

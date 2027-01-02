"""Xiaomi NAS Plugin Hub declarative package, registry, and lifecycle management."""

from .installer import HubError, HubInstaller
from .manifest import load_verified_catalog, validate_manifest
from .registry import RegistryCoordinator

__all__ = [
    "HubError",
    "HubInstaller",
    "RegistryCoordinator",
    "load_verified_catalog",
    "validate_manifest",
]

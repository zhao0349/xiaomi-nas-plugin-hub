"""Provider driver registry for the shared CloudSync family.

Allows `shared/plugin_families/cloudsync/gateway.py` to dispatch to the active
provider's transfer adapter and envelope validator without statically importing
any adapter package (`xmhub_115sync` or `xmhub_aliyundrivesync`).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class CloudSyncProviderDriver:
    """Provider-specific transfer adapter and API envelope validator."""

    provider_id: str
    adapter_cls: type[Any]
    validate_envelope: Callable[..., Any]
    default_part_bytes: int


_PROVIDER_DRIVERS: dict[str, CloudSyncProviderDriver] = {}


def register_provider_driver(driver: CloudSyncProviderDriver) -> CloudSyncProviderDriver:
    _PROVIDER_DRIVERS[driver.provider_id] = driver
    return driver


def get_provider_driver(provider_id: str) -> CloudSyncProviderDriver:
    driver = _PROVIDER_DRIVERS.get(provider_id)
    if driver is None:
        raise RuntimeError(
            f"CloudSync provider driver for {provider_id!r} is not registered; "
            f"import xmhub_{provider_id} first."
        )
    return driver


def has_provider_driver(provider_id: str) -> bool:
    return provider_id in _PROVIDER_DRIVERS

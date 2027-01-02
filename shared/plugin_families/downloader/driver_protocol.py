"""Typed driver protocol, managed-engine spec contract, and provider registry."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class DownloadEngineDriver(Protocol):
    """Protocol implemented by concrete download engine adapters."""

    def add_uri(self, uri: str, save_dir: str, *, name: str | None = None, tags: list[str] | None = None) -> str: ...
    def add_torrent(self, torrent_bytes: bytes, save_dir: str, *, filename: str = "upload.torrent", tags: list[str] | None = None) -> str: ...
    def pause(self, engine_task_id: str) -> None: ...
    def resume(self, engine_task_id: str) -> None: ...
    def remove(self, engine_task_id: str, delete_files: bool = False) -> None: ...
    def apply_speed_limits(self, download_mib: int, upload_mib: int) -> None: ...
    def get_task_status(self, engine_task_id: str) -> dict[str, Any] | None: ...


class BaseDownloadEngineDriver:
    """Default base class for download engine drivers and test stubs."""

    def add_uri(self, uri: str, save_dir: str, *, name: str | None = None, tags: list[str] | None = None) -> str:
        raise NotImplementedError

    def add_torrent(
        self,
        torrent_bytes: bytes,
        save_dir: str,
        *,
        filename: str = "upload.torrent",
        tags: list[str] | None = None,
    ) -> str:
        raise NotImplementedError

    def pause(self, engine_task_id: str) -> None:
        raise NotImplementedError

    def resume(self, engine_task_id: str) -> None:
        raise NotImplementedError

    def remove(self, engine_task_id: str, delete_files: bool = False) -> None:
        raise NotImplementedError

    def apply_speed_limits(self, download_mib: int, upload_mib: int) -> None:
        raise NotImplementedError

    def get_task_status(self, engine_task_id: str) -> dict[str, Any] | None:
        raise NotImplementedError


DriverFactory = Callable[..., DownloadEngineDriver]

MANAGED_ENGINE_SPECS: dict[str, dict[str, Any]] = {}
_DRIVER_FACTORIES: dict[str, DriverFactory] = {}


def register_download_provider(
    provider_id: str,
    *,
    engine_spec: dict[str, Any],
    driver_factory: DriverFactory,
) -> None:
    """Register a concrete downloader adapter's managed-engine spec and driver factory."""
    MANAGED_ENGINE_SPECS[provider_id] = dict(engine_spec)
    _DRIVER_FACTORIES[provider_id] = driver_factory


def get_download_engine_spec(provider_id: str) -> dict[str, Any]:
    spec = MANAGED_ENGINE_SPECS.get(provider_id)
    if spec is None:
        raise ValueError(f"Unsupported or unregistered download provider: {provider_id!r}")
    return spec


def build_default_download_driver(
    provider_id: str,
    *,
    engine_config_dir: Path | None = None,
    state_dir: Path | None = None,
    host_data_root: Path | None = None,
) -> DownloadEngineDriver:
    factory = _DRIVER_FACTORIES.get(provider_id)
    if factory is None:
        raise ValueError(f"Unsupported or unregistered download provider: {provider_id!r}")
    return factory(
        engine_config_dir=engine_config_dir,
        state_dir=state_dir,
        host_data_root=host_data_root,
    )

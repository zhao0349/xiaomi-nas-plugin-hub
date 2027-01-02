"""Open115TransferAdapter and 115sync gateway factory."""

from __future__ import annotations

from shared.plugin_families.cloudsync.gateway import RealHttpCloudProviderGateway
from .client import DEFAULT_115_PART_BYTES, Open115ClientMixin
from .download import Open115DownloadMixin
from .envelope import Open115ProviderDriver, validate_115_api_envelope
from .upload import Open115UploadMixin


class Open115TransferAdapter(Open115ClientMixin, Open115UploadMixin, Open115DownloadMixin):
    """Official 115 OpenAPI resumable upload & download adapter."""


def create_115_driver() -> Open115ProviderDriver:
    return Open115ProviderDriver()


def create_115_gateway(**kwargs: object) -> RealHttpCloudProviderGateway:
    return RealHttpCloudProviderGateway(driver=Open115ProviderDriver(), **kwargs)  # type: ignore[arg-type]


__all__ = [
    "DEFAULT_115_PART_BYTES",
    "Open115ProviderDriver",
    "Open115TransferAdapter",
    "create_115_driver",
    "create_115_gateway",
    "validate_115_api_envelope",
]

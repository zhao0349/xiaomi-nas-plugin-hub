"""AliyunDriveOpenTransferAdapter and aliyundrivesync gateway factory."""

from __future__ import annotations

from shared.plugin_families.cloudsync.gateway import RealHttpCloudProviderGateway
from .client import DEFAULT_ALIPAN_PART_BYTES, AliyunDriveClientMixin
from .download import AliyunDriveDownloadMixin
from .envelope import AliyunDriveProviderDriver, validate_alipan_api_payload
from .upload import AliyunDriveUploadMixin


class AliyunDriveOpenTransferAdapter(AliyunDriveClientMixin, AliyunDriveUploadMixin, AliyunDriveDownloadMixin):
    """Official AliyunDrive OpenAPI resumable upload & download adapter."""


def create_aliyundrive_driver() -> AliyunDriveProviderDriver:
    return AliyunDriveProviderDriver()


def create_aliyundrive_gateway(**kwargs: object) -> RealHttpCloudProviderGateway:
    return RealHttpCloudProviderGateway(driver=AliyunDriveProviderDriver(), **kwargs)  # type: ignore[arg-type]


__all__ = [
    "AliyunDriveOpenTransferAdapter",
    "AliyunDriveProviderDriver",
    "DEFAULT_ALIPAN_PART_BYTES",
    "create_aliyundrive_driver",
    "create_aliyundrive_gateway",
    "validate_alipan_api_payload",
]

"""Shared test doubles and service fixture helpers."""

from tests.helpers.fakes import (
    FakeBackend,
    FakeCDP,
    FakeHTTPConnection,
    FakeHTTPResponse,
    FakeNotifier,
    FakeReporter,
    FakeServer,
    StubDownloadDriver,
)
from tests.helpers.micloud import (
    FakeDriveClient,
    FakeMiCloudClient,
    MiCloudServiceEnv,
    MiCloudWorkspace,
    micloud_service_env,
    micloud_workspace,
)

__all__ = [
    "FakeBackend",
    "FakeCDP",
    "FakeDriveClient",
    "FakeHTTPConnection",
    "FakeHTTPResponse",
    "FakeMiCloudClient",
    "FakeNotifier",
    "FakeReporter",
    "FakeServer",
    "MiCloudServiceEnv",
    "MiCloudWorkspace",
    "StubDownloadDriver",
    "micloud_service_env",
    "micloud_workspace",
]

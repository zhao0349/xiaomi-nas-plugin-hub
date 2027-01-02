"""Shared test doubles for ordinary UI smoke and download UI error suites."""

from __future__ import annotations

from tests.helpers.fakes import (
    FakeBackend,
    FakeCDPClient,
    FakeHTTPResponse,
    FakeReporter,
    FakeServer,
    StubDownloadDriver,
)

__all__ = [
    "FakeBackend",
    "FakeCDPClient",
    "FakeHTTPResponse",
    "FakeReporter",
    "FakeServer",
    "StubDownloadDriver",
]

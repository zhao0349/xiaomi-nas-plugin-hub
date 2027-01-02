"""Lightweight reusable test doubles for browser harness and download UI suites."""

from __future__ import annotations

from pathlib import Path
import threading
from typing import Any

DEFAULT_CDP_TARGETS_BODY = (
    b'[{"type":"page","webSocketDebuggerUrl":"ws://127.0.0.1:9222/page/1"}]'
)


class FakeHTTPResponse:
    """Minimal context-managed HTTP response double."""

    def __init__(self, body: bytes = DEFAULT_CDP_TARGETS_BODY, *, status: int = 200) -> None:
        self._body = body
        self.status = status

    def __enter__(self) -> FakeHTTPResponse:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self) -> bytes:
        return self._body


class FakeCDPClient:
    """Configurable CDPClient double for lifecycle, domain-enable, and screenshot tests."""

    def __init__(
        self,
        _ws_url: str = "",
        *,
        events: list[str] | None = None,
        enabled_domains: list[str] | None = None,
        screenshot_calls: list[tuple[Path, bool]] | None = None,
        write_png: bool = False,
        fail_on_method: tuple[str, Exception] | None = None,
    ) -> None:
        self.console_errors: list[str] = []
        self.page_errors: list[str] = []
        self._events = events
        self._enabled_domains = enabled_domains
        self._screenshot_calls = screenshot_calls
        self._write_png = write_png
        self._fail_on_method = fail_on_method

    def call(self, method: str, _params: object = None) -> None:
        if self._enabled_domains is not None:
            self._enabled_domains.append(method)
        if self._fail_on_method is not None and method == self._fail_on_method[0]:
            raise self._fail_on_method[1]

    def close(self) -> None:
        if self._events is not None:
            self._events.append("cdp.close")

    def screenshot(self, path: Path, *, full_page: bool = False) -> None:
        if self._screenshot_calls is not None:
            self._screenshot_calls.append((path, full_page))
        if self._write_png:
            path.write_bytes(b"\x89PNG\r\n\x1a\n")


class FakeServer:
    """Lifecycle-recording HTTP server double supporting optional labels and fault injection."""

    def __init__(
        self,
        events: list[str],
        *,
        label: str | None = None,
        port: int = 43210,
        fail_shutdown: bool = False,
    ) -> None:
        self.server_port = port
        self._events = events
        self._label = label
        self._fail_shutdown = fail_shutdown
        self._stopped = threading.Event()

    def serve_forever(self) -> None:
        prefix = self._label or "server"
        self._events.append(f"{prefix}.serve_forever")
        self._stopped.wait(timeout=2.0)

    def shutdown(self) -> None:
        prefix = self._label or "server"
        self._events.append(f"{prefix}.shutdown")
        self._stopped.set()
        if self._fail_shutdown:
            raise RuntimeError(f"{prefix} shutdown failure")

    def server_close(self) -> None:
        if self._label is not None:
            self._events.append(f"{self._label}.server_close")
        else:
            self._events.append("server.close")


class FakeBackend:
    """Lifecycle-recording backend double for ExitStack teardown tests."""

    def __init__(self, label: str, events: list[str], *, fail_close: bool = False) -> None:
        self.label = label
        self.events = events
        self.fail_close = fail_close

    def close(self) -> None:
        self.events.append(f"{self.label}.backend_close")
        if self.fail_close:
            raise RuntimeError(f"{self.label} backend close failure")


class FakeReporter:
    """Lifecycle-recording notification reporter double for ExitStack teardown tests."""

    def __init__(self, label: str, events: list[str]) -> None:
        self.label = label
        self.events = events

    def close(self, timeout: float = 2.0) -> None:
        del timeout
        self.events.append(f"{self.label}.reporter_close")


class StubDownloadDriver:
    """In-memory stub download driver shared by DownloadWorkbench UI error tests."""

    def __init__(self, gid_prefix: str = "test-gid") -> None:
        self._gid_prefix = gid_prefix
        self._seq = 0
        self._by_gid: dict[str, tuple[Path, str]] = {}

    def add_uri(self, _uri: str, host_save_dir: Path, task_name: str) -> str:
        self._seq += 1
        gid = f"{self._gid_prefix}-{self._seq}"
        self._by_gid[gid] = (host_save_dir, task_name)
        return gid

    def apply_action(self, _gid: str, _action: str) -> None:
        return None

    def apply_speed_limits(self, _dl: int, _ul: int) -> None:
        return None

    def query_task_completion(self, gid: str) -> dict[str, Any]:
        save_dir, name = self._by_gid[gid]
        return {
            "status": "downloading",
            "downloadedBytes": 128_000_000,
            "totalBytes": 512_000_000,
            "downloadSpeed": 12_000_000,
            "uploadSpeed": 1_000_000,
            "engineCompleted": False,
            "files": [{"path": str(save_dir / name), "size": 128_000_000}],
        }

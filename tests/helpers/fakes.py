"""Reusable Python test doubles consolidated from inline test classes."""

from __future__ import annotations

import email.message
import io
import threading
from pathlib import Path
from typing import Any, Callable
from unittest import mock


class FakeNotifier:
    """Shared task/notification recorder replacing inline _FakeNotifier doubles."""

    def __init__(
        self,
        *,
        notifications: list[dict[str, Any]] | None = None,
        events: list[tuple[str, str, dict[str, Any]]] | None = None,
    ) -> None:
        self.notifications: list[dict[str, Any]] = notifications if notifications is not None else []
        self.events: list[tuple[str, str, dict[str, Any]]] = events if events is not None else []
        self.titles: list[str] = []

    def upsert(self, task_id: str, **kwargs: Any) -> int:
        self.notifications.append({"task_id": task_id, **kwargs})
        self.events.append(("upsert", task_id, kwargs))
        if "title" in kwargs:
            self.titles.append(str(kwargs["title"]))
        return len(self.events)

    def remove(self, task_id: str) -> int:
        self.events.append(("remove", task_id, {}))
        return len(self.events)

    def close(self, timeout: float = 1.5) -> None:
        return None


class FakeHTTPResponse:
    """Flexible HTTP response double supporting urllib, http.client, and streaming reads."""

    def __init__(
        self,
        body: bytes = b"",
        *,
        status: int = 200,
        headers: dict[str, str] | list[tuple[str, str]] | None = None,
        chunks: list[bytes] | None = None,
        content_length: str | None = None,
        will_close: bool | None = None,
        one_shot_read: bool = False,
    ) -> None:
        self.status = status
        self._body = body
        self._buf = io.BytesIO(body)
        self._chunks = list(chunks) if chunks is not None else None
        self._content_length = content_length
        self._one_shot_read = one_shot_read
        self._done = False
        self.closed = False

        if will_close is not None:
            self.will_close = will_close
            msg = email.message.Message()
            msg["Connection"] = "close" if will_close else "keep-alive"
            if isinstance(headers, dict):
                for k, v in headers.items():
                    msg[k] = v
            elif isinstance(headers, list):
                for k, v in headers:
                    msg[k] = v
            self.headers: Any = msg
            self._header_pairs: list[tuple[str, str]] = list(msg.items())
        elif isinstance(headers, list):
            self._header_pairs = list(headers)
            self.headers = dict(headers)
            self.will_close = False
        else:
            hdr_dict = dict(headers or {})
            self.headers = hdr_dict
            self._header_pairs = list(hdr_dict.items())
            self.will_close = False

    def __enter__(self) -> FakeHTTPResponse:
        return self

    def __exit__(self, *_args: object) -> bool:
        self.close()
        return False

    def getheader(self, name: str, default: Any = None) -> Any:
        if self._content_length is not None and name.lower() == "content-length":
            return self._content_length
        if isinstance(self.headers, email.message.Message):
            return self.headers.get(name, default)
        for k, v in self._header_pairs:
            if k.lower() == name.lower():
                return v
        return default

    def getheaders(self) -> list[tuple[str, str]]:
        return list(self._header_pairs)

    def read(self, n: int = -1) -> bytes:
        if self._chunks is not None:
            return self._chunks.pop(0) if self._chunks else b""
        if self._one_shot_read:
            return self._body
        return self._buf.read(n)

    def read1(self, n: int = -1) -> bytes:
        if self._chunks is not None:
            return self._chunks.pop(0) if self._chunks else b""
        if self._done:
            return b""
        if self._one_shot_read:
            self._done = True
            return self._body
        data = self._buf.read(n)
        if not data:
            self._done = True
        return data

    def close(self) -> None:
        self.closed = True


class FakeHTTPConnection:
    """Reusable http.client connection double supporting scripted responses and call recording."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 80,
        timeout: float = 30.0,
        context: Any = None,
        *,
        response_factory: Callable[[], Any] | None = None,
        created_sink: list[FakeHTTPConnection] | None = None,
        requests_sink: list[tuple[Any, ...]] | None = None,
        use_mock_sock: bool = True,
    ) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self.context = context
        self.sock: Any = mock.Mock() if use_mock_sock else object()
        self.closed = False
        self.requests: int = 0
        self.request_calls: list[tuple[Any, ...]] = requests_sink if requests_sink is not None else []
        self._response_factory = response_factory
        if created_sink is not None:
            created_sink.append(self)

    def request(self, *args: Any, **_kwargs: Any) -> None:
        self.requests += 1
        self.request_calls.append(args)

    def getresponse(self) -> Any:
        if self._response_factory is not None:
            return self._response_factory()
        return FakeHTTPResponse(b"")

    def close(self) -> None:
        self.closed = True
        self.sock = None

    @classmethod
    def with_response_factory(
        cls,
        response_factory: Callable[[], Any],
        *,
        created_sink: list[FakeHTTPConnection] | None = None,
    ) -> type[FakeHTTPConnection]:
        class _BoundFakeHTTPConnection(cls):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(
                    *args,
                    response_factory=response_factory,
                    created_sink=created_sink,
                    **kwargs,
                )

        return _BoundFakeHTTPConnection


class FakeCDP:
    """Shared Chrome DevTools Protocol client double for UI smoke tests."""

    def __init__(
        self,
        _ws_url: str = "",
        *,
        events: list[str] | None = None,
        screenshot_calls: list[tuple[Path, bool]] | None = None,
        write_png: bool = False,
    ) -> None:
        self.console_errors: list[str] = []
        self.page_errors: list[str] = []
        self._events = events
        self._screenshot_calls = screenshot_calls
        self._write_png = write_png

    def call(self, _method: str, _params: object = None) -> None:
        return None

    def close(self) -> None:
        if self._events is not None:
            self._events.append("cdp.close")

    def screenshot(self, path: Path, *, full_page: bool = False) -> None:
        if self._screenshot_calls is not None:
            self._screenshot_calls.append((path, full_page))
        if self._write_png:
            path.write_bytes(b"\x89PNG\r\n\x1a\n")


class FakeReporter:
    """Shared event-recording reporter double for lifecycle shutdown tests."""

    def __init__(self, label: str, events: list[str]) -> None:
        self.label = label
        self.events = events

    def close(self, timeout: float = 2.0) -> None:
        self.events.append(f"{self.label}.reporter_close")


class FakeBackend:
    """Shared event-recording backend double for lifecycle shutdown tests."""

    def __init__(self, label: str, events: list[str], *, fail_close: bool = False) -> None:
        self.label = label
        self.events = events
        self.fail_close = fail_close

    def close(self) -> None:
        self.events.append(f"{self.label}.backend_close")
        if self.fail_close:
            raise RuntimeError(f"{self.label} backend close failure")


class FakeServer:
    """Shared event-recording HTTP server double supporting labeled or unlabeled shutdown events."""

    def __init__(
        self,
        label_or_events: str | list[str],
        events: list[str] | None = None,
        *,
        fail_shutdown: bool = False,
        server_port: int = 43210,
    ) -> None:
        if isinstance(label_or_events, list):
            self.label = "server"
            self.events = label_or_events
            self._close_event = "server.close"
        else:
            self.label = label_or_events
            self.events = events if events is not None else []
            self._close_event = f"{self.label}.server_close"
        self.fail_shutdown = fail_shutdown
        self.server_port = server_port
        self._stopped = threading.Event()

    def serve_forever(self) -> None:
        self.events.append(f"{self.label}.serve_forever")
        self._stopped.wait(timeout=2.0)

    def shutdown(self) -> None:
        self.events.append(f"{self.label}.shutdown")
        self._stopped.set()
        if self.fail_shutdown:
            raise RuntimeError(f"{self.label} shutdown failure")

    def server_close(self) -> None:
        self.events.append(self._close_event)


class StubDownloadDriver:
    """Shared stub download engine driver for channel and load-error tests."""

    def __init__(self, *, gid_prefix: str = "test-gid") -> None:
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

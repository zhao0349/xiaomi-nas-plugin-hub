"""Concurrent mirror probing, selection, and fallback for first-party releases."""

from __future__ import annotations

import hashlib
import http.client
import inspect
import io
import queue
import socket
import threading
import time
import urllib.error
from collections.abc import Callable, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any

from .manifest import (
    DEFAULT_GITHUB_MIRROR_PREFIXES as DEFAULT_GITHUB_MIRROR_PREFIXES,
    GITHUB_ALLOWED_HOSTS as GITHUB_ALLOWED_HOSTS,
    is_allowed_cnb_host as is_allowed_cnb_host,
    normalize_github_mirror_prefix as normalize_github_mirror_prefix,
    parse_github_mirrors_input as parse_github_mirrors_input,
    validate_github_mirrors as validate_github_mirrors,
)
from .mirror_https import (
    CNB_RAW_CATALOG as CNB_RAW_CATALOG,
    CNB_RAW_STABLE as CNB_RAW_STABLE,
    CNB_REPOSITORY_URL as CNB_REPOSITORY_URL,
    COMPAT_CATALOG_BRANCH as COMPAT_CATALOG_BRANCH,
    DECLARATIVE_CATALOG_BRANCH as DECLARATIVE_CATALOG_BRANCH,
    GITHUB_RAW_CATALOG as GITHUB_RAW_CATALOG,
    GITHUB_RAW_CATALOG_V2 as GITHUB_RAW_CATALOG_V2,
    GITHUB_RAW_STABLE as GITHUB_RAW_STABLE,
    GITHUB_REPOSITORY_URL as GITHUB_REPOSITORY_URL,
    MIRROR_LABELS as MIRROR_LABELS,
    PROJECT_SLUG as PROJECT_SLUG,
    ReleaseRedirectHandler as ReleaseRedirectHandler,
    _PublicHTTPSConnection as _PublicHTTPSConnection,
    _PublicHTTPSHandler as _PublicHTTPSHandler,
    _assert_public_host as _assert_public_host,
    _resolve_public_addresses as _resolve_public_addresses,
    apply_github_mirror_prefix as apply_github_mirror_prefix,
    cnb_release_asset_url as cnb_release_asset_url,
    github_release_asset_url as github_release_asset_url,
    is_official_mirror_url as is_official_mirror_url,
    mirror_proxy_label as mirror_proxy_label,
    official_raw_candidates as official_raw_candidates,
    official_release_candidates as official_release_candidates,
    open_release_url as open_release_url,
    url_matches_proxy_prefix as url_matches_proxy_prefix,
)
from .security import SecurityBoundaryError as SecurityBoundaryError
from .signing import SignatureError

PROBE_BYTES = 128 * 1024
PROBE_TIMEOUT_SEC = 8.0
METADATA_GRACE_SEC = 2.5
METADATA_OVERALL_TIMEOUT_SEC = 18.0
STALL_WINDOW_SEC = 10.0
MIN_FALLBACK_SPEED_BPS = 16 * 1024
PROBE_CHUNK_BYTES = 32 * 1024
STREAM_CHUNK_BYTES = 256 * 1024

_HTML_PREFIXES = (b"<html", b"<!doctype", b"<head", b"<HTML", b"<!DOCTYPE", b"<HEAD")


class SlowTransferError(OSError):
    """Raised when a download source stalls while another fallback source remains."""


class TransferCancelledError(Exception):
    """Raised when the caller cancels an active mirror probe or transfer."""


def _accepts_kw(opener: Any, name: str) -> bool:
    target = getattr(opener, "side_effect", None)
    inspect_target = target if callable(target) else opener
    try:
        sig = inspect.signature(inspect_target)
    except (ValueError, TypeError):
        return False
    param = sig.parameters.get(name)
    return param is not None and param.kind in (
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
        inspect.Parameter.KEYWORD_ONLY,
    )


def _call_opener(
    opener: Callable[..., Any],
    url: str,
    *,
    timeout: float | None = None,
    allowed_proxy_prefixes: Sequence[str] | None = None,
):
    kwargs: dict[str, Any] = {}
    if timeout is not None and _accepts_kw(opener, "timeout"):
        kwargs["timeout"] = timeout
    if allowed_proxy_prefixes is not None and _accepts_kw(opener, "allowed_proxy_prefixes"):
        kwargs["allowed_proxy_prefixes"] = allowed_proxy_prefixes
    return opener(url, **kwargs)


def _dup_response_socket(response: Any) -> socket.socket | None:
    if not hasattr(response, "fileno"):
        return None
    try:
        fd = response.fileno()
    except (OSError, AttributeError, ValueError, TypeError, io.UnsupportedOperation):
        return None
    if not isinstance(fd, int) or fd < 0:
        return None
    borrowed = None
    try:
        borrowed = socket.socket(fileno=fd)
        return borrowed.dup()
    except (OSError, ValueError):
        return None
    finally:
        if borrowed is not None:
            borrowed.detach()


def _read_chunk(response: Any, size: int) -> bytes:
    if hasattr(response, "read1"):
        return response.read1(size)
    return response.read(size)


def _validate_prefix(prefix: bytes, *, expected_size: int, magic_prefix: bytes, eof: bool = False) -> None:
    stripped = prefix.lstrip()
    if (len(stripped) >= 7 or eof) and (
        stripped.startswith(_HTML_PREFIXES) or (eof and stripped.startswith(b"<") and b">" in stripped)
    ):
        raise ValueError("下载源返回了网页内容而非安装包")
    if magic_prefix and expected_size >= len(magic_prefix):
        if len(prefix) >= len(magic_prefix):
            if not prefix.startswith(magic_prefix):
                raise ValueError("下载源返回的文件头校验失败")
        elif eof:
            raise ValueError("下载源返回的文件内容过短")


def race_verified_metadata(
    candidates: Sequence[tuple[str, Any]],
    fetcher: Callable[[str, Any], Any],
    freshness_key: Callable[[Any], Any],
    *,
    grace_sec: float = METADATA_GRACE_SEC,
    overall_timeout: float = METADATA_OVERALL_TIMEOUT_SEC,
    monotonic: Callable[[], float] = time.monotonic,
) -> tuple[str | None, Any | None, dict[str, BaseException]]:
    """Fetch and verify metadata concurrently, favoring fresher data then fastest arrival."""
    if not candidates:
        return None, None, {}
    results: queue.Queue[tuple[str, str, Any]] = queue.Queue()
    for source_id, target in candidates:
        def worker(sid: str = source_id, tgt: Any = target) -> None:
            try:
                value = fetcher(sid, tgt)
            except Exception as exc:
                if isinstance(exc, urllib.error.HTTPError):
                    with suppress(Exception):
                        exc.close()
                results.put(("error", sid, exc))
            else:
                results.put(("ok", sid, value))

        threading.Thread(target=worker, name=f"mirror-meta-{source_id}", daemon=True).start()

    overall_deadline = monotonic() + max(0.01, overall_timeout)
    deadline = overall_deadline
    pending = len(candidates)
    successes: list[tuple[int, str, Any]] = []
    errors: dict[str, BaseException] = {}

    while pending > 0:
        remaining = deadline - monotonic()
        if remaining <= 0:
            break
        try:
            kind, source_id, payload = results.get(timeout=remaining)
        except queue.Empty:
            break
        pending -= 1
        if kind == "ok":
            successes.append((len(successes), source_id, payload))
            if len(successes) == 1 and pending > 0:
                deadline = min(overall_deadline, monotonic() + max(0.0, grace_sec))
        else:
            errors[source_id] = payload

    if not successes:
        return None, None, errors
    _, winner_id, winner_value = max(successes, key=lambda item: (freshness_key(item[2]), -item[0]))
    return winner_id, winner_value, errors


class _StreamPump:
    """Single-owner background reader pushing chunks through a bounded queue."""

    def __init__(self, label: str, url: str, *, promoted: bool = False) -> None:
        self.label = label
        self.url = url
        self.queue: queue.Queue[tuple[str, Any]] = queue.Queue(maxsize=8)
        self.stop_event = threading.Event()
        self.promoted = threading.Event()
        if promoted:
            self.promoted.set()
        self._sock_lock = threading.Lock()
        self._sock: socket.socket | None = None

    def set_socket(self, sock: socket.socket) -> None:
        with self._sock_lock:
            self._sock = sock

    def abort(self) -> None:
        self.stop_event.set()
        with self._sock_lock:
            sock = self._sock
            if sock is not None:
                with suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)

    def clear_and_close_socket(self) -> None:
        with self._sock_lock:
            sock = self._sock
            self._sock = None
            if sock is not None:
                with suppress(OSError):
                    sock.close()


def _start_pump(
    label: str,
    url: str,
    *,
    opener: Callable[..., Any],
    expected_size: int,
    magic_prefix: bytes,
    notify_queue: queue.Queue[str] | None,
    promoted: bool,
    connect_timeout: float,
    register_socket: Callable[[socket.socket], None] | None,
    unregister_socket: Callable[[socket.socket], None] | None,
) -> _StreamPump:
    pump = _StreamPump(label, url, promoted=promoted)

    def enqueue(item: tuple[str, Any]) -> bool:
        while not pump.stop_event.is_set():
            try:
                pump.queue.put(item, timeout=0.1)
            except queue.Full:
                continue
            if notify_queue is not None:
                notify_queue.put(pump.url)
            return True
        return False

    def run() -> None:
        resp = None
        sock = None
        prefix_buf = bytearray()
        prefix_limit = max(64, len(magic_prefix))
        validated = False
        try:
            if pump.stop_event.is_set():
                return
            resp = _call_opener(opener, url, timeout=connect_timeout)
            sock = _dup_response_socket(resp)
            if sock is not None:
                pump.set_socket(sock)
                if register_socket is not None:
                    register_socket(sock)
            if pump.stop_event.is_set():
                return

            status = getattr(resp, "status", None)
            if isinstance(status, int) and status != 200:
                raise urllib.error.HTTPError(url, status, f"HTTP {status}", getattr(resp, "headers", None), None)

            headers = getattr(resp, "headers", None)
            raw_cl = headers.get("Content-Length") if headers is not None and hasattr(headers, "get") else None
            if raw_cl is None and hasattr(resp, "getheader"):
                raw_cl = resp.getheader("Content-Length")
            if isinstance(raw_cl, (str, bytes, int)):
                text_cl = raw_cl.decode("ascii", "ignore").strip() if isinstance(raw_cl, bytes) else str(raw_cl).strip()
                if text_cl:
                    try:
                        parsed_cl = int(text_cl)
                    except ValueError:
                        parsed_cl = None
                    if parsed_cl is not None and parsed_cl != expected_size:
                        raise ValueError(f"下载源返回的文件大小不匹配（期望 {expected_size} 字节，实际 {parsed_cl} 字节）")

            total_read = 0
            while not pump.stop_event.is_set():
                chunk_size = STREAM_CHUNK_BYTES if pump.promoted.is_set() else PROBE_CHUNK_BYTES
                chunk = _read_chunk(resp, chunk_size)
                if pump.stop_event.is_set():
                    return
                if not chunk:
                    if not validated:
                        _validate_prefix(bytes(prefix_buf), expected_size=expected_size, magic_prefix=magic_prefix, eof=True)
                    if total_read != expected_size:
                        raise ValueError(f"安装包长度不符（期望 {expected_size} 字节，实际 {total_read} 字节）")
                    enqueue(("eof", None))
                    return
                total_read += len(chunk)
                if total_read > expected_size:
                    raise ValueError(f"下载源返回的文件体积超过预期（期望 {expected_size} 字节）")
                if not validated:
                    need = prefix_limit - len(prefix_buf)
                    if need > 0:
                        prefix_buf.extend(chunk[:need])
                    if len(prefix_buf) >= len(magic_prefix) or len(prefix_buf.lstrip()) >= 7 or len(prefix_buf) >= prefix_limit:
                        _validate_prefix(bytes(prefix_buf), expected_size=expected_size, magic_prefix=magic_prefix, eof=False)
                        if len(prefix_buf) >= prefix_limit:
                            validated = True
                if not enqueue(("chunk", chunk)):
                    return
        except Exception as exc:
            if isinstance(exc, urllib.error.HTTPError):
                with suppress(Exception):
                    exc.close()
            if not pump.stop_event.is_set():
                enqueue(("error", exc))
        finally:
            if sock is not None:
                if unregister_socket is not None:
                    with suppress(Exception):
                        unregister_socket(sock)
                pump.clear_and_close_socket()
            if resp is not None:
                with suppress(Exception):
                    resp.close()

    threading.Thread(target=run, name=f"mirror-dl-{label}", daemon=True).start()
    return pump


def _check_cancelled(cancel_event: threading.Event | None, pumps: Sequence[_StreamPump] = ()) -> None:
    if cancel_event is not None and cancel_event.is_set():
        for pump in pumps:
            pump.abort()
        raise TransferCancelledError("下载已取消")


def _stream_pump_to_file(
    pump: _StreamPump,
    *,
    initial_chunks: Sequence[bytes],
    initial_eof: bool,
    destination: Path,
    expected_size: int,
    has_fallback: bool,
    cancel_event: threading.Event | None,
    on_progress: Callable[[int, int], None] | None,
    verify_file: Callable[[Path, str, str], None] | None,
    stall_window_sec: float,
    min_speed_bps: int,
    monotonic: Callable[[], float],
) -> tuple[int, str]:
    pump.promoted.set()
    destination.unlink(missing_ok=True)
    hasher = hashlib.sha256()
    downloaded = 0
    eof_reached = False
    window_start_t = monotonic()
    window_start_bytes = 0

    try:
        with destination.open("xb") as output:
            for chunk in initial_chunks:
                _check_cancelled(cancel_event, (pump,))
                if downloaded + len(chunk) > expected_size:
                    raise ValueError("下载源返回的文件体积超过预期")
                output.write(chunk)
                hasher.update(chunk)
                downloaded += len(chunk)
                if on_progress is not None:
                    on_progress(downloaded, expected_size)

            if initial_eof:
                eof_reached = True
            # Probe bytes arrived before this speed window began.
            window_start_t = monotonic()
            window_start_bytes = downloaded

            while not eof_reached:
                _check_cancelled(cancel_event, (pump,))
                try:
                    kind, payload = pump.queue.get(timeout=0.2)
                except queue.Empty:
                    if has_fallback:
                        now = monotonic()
                        elapsed = now - window_start_t
                        if elapsed >= stall_window_sec:
                            speed = (downloaded - window_start_bytes) / elapsed
                            if speed < min_speed_bps:
                                raise SlowTransferError(f"{pump.label} 下载速度过慢")
                            window_start_t = now
                            window_start_bytes = downloaded
                    continue

                if kind == "chunk":
                    if downloaded + len(payload) > expected_size:
                        raise ValueError("下载源返回的文件体积超过预期")
                    output.write(payload)
                    hasher.update(payload)
                    downloaded += len(payload)
                    if on_progress is not None:
                        on_progress(downloaded, expected_size)
                    if has_fallback:
                        now = monotonic()
                        elapsed = now - window_start_t
                        if elapsed >= stall_window_sec:
                            speed = (downloaded - window_start_bytes) / elapsed
                            if speed < min_speed_bps:
                                raise SlowTransferError(f"{pump.label} 下载速度过慢")
                            window_start_t = now
                            window_start_bytes = downloaded
                elif kind == "eof":
                    eof_reached = True
                elif kind == "error":
                    raise payload

        _check_cancelled(cancel_event, (pump,))
        if downloaded != expected_size:
            raise ValueError(f"安装包长度不符（期望 {expected_size} 字节，实际 {downloaded} 字节）")
        sha256_hex = hasher.hexdigest()
        if verify_file is not None:
            verify_file(destination, pump.label, pump.url)
        return downloaded, sha256_hex
    except Exception:
        pump.abort()
        destination.unlink(missing_ok=True)
        raise
    finally:
        pump.stop_event.set()


def _select_error(errors: Sequence[BaseException]) -> BaseException:
    for exc in errors:
        if isinstance(exc, (SecurityBoundaryError, SignatureError)) and not isinstance(exc, SlowTransferError):
            return exc
    for exc in errors:
        if not isinstance(exc, (SlowTransferError, TimeoutError, urllib.error.HTTPError)):
            return exc
    return errors[-1]


def _summarize_probe_labels(candidates: Sequence[tuple[str, str]]) -> str:
    summary: list[str] = []
    for label, _ in candidates:
        display = "GitHub 加速" if label.startswith("加速源 (") else label
        if display not in summary:
            summary.append(display)
    return " / ".join(summary)


def download_with_auto_source(
    candidates: Sequence[tuple[str, str]],
    destination: Path,
    *,
    expected_size: int,
    opener: Callable[..., Any],
    magic_prefix: bytes = b"",
    probe_bytes: int = PROBE_BYTES,
    probe_timeout: float = PROBE_TIMEOUT_SEC,
    connect_timeout: float = 15.0,
    cancel_event: threading.Event | None = None,
    register_socket: Callable[[socket.socket], None] | None = None,
    unregister_socket: Callable[[socket.socket], None] | None = None,
    on_stage: Callable[[str, str], None] | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    verify_file: Callable[[Path, str, str], None] | None = None,
    recoverable_errors: tuple[type[BaseException], ...] = (
        OSError,
        http.client.HTTPException,
        ValueError,
        SecurityBoundaryError,
        SignatureError,
    ),
    stall_window_sec: float = STALL_WINDOW_SEC,
    min_speed_bps: int = MIN_FALLBACK_SPEED_BPS,
    monotonic: Callable[[], float] = time.monotonic,
) -> tuple[str, str, int, str]:
    """Download an expected-size verified file by racing mirrors and falling back automatically."""
    if not candidates:
        raise ValueError("No download candidates configured")
    # A URL represents one transfer; aliases must not orphan another pump.
    unique_candidates: dict[str, tuple[str, str]] = {}
    for label, url in candidates:
        unique_candidates.setdefault(url, (label, url))
    candidates = list(unique_candidates.values())
    _check_cancelled(cancel_event)

    if len(candidates) == 1:
        label, url = candidates[0]
        if on_stage is not None:
            on_stage("downloading", f"正在从 {label} 下载…")
        pump = _start_pump(
            label,
            url,
            opener=opener,
            expected_size=expected_size,
            magic_prefix=magic_prefix,
            notify_queue=None,
            promoted=True,
            connect_timeout=connect_timeout,
            register_socket=register_socket,
            unregister_socket=unregister_socket,
        )
        size, digest = _stream_pump_to_file(
            pump,
            initial_chunks=[],
            initial_eof=False,
            destination=destination,
            expected_size=expected_size,
            has_fallback=False,
            cancel_event=cancel_event,
            on_progress=on_progress,
            verify_file=verify_file,
            stall_window_sec=stall_window_sec,
            min_speed_bps=min_speed_bps,
            monotonic=monotonic,
        )
        return label, url, size, digest

    if on_stage is not None:
        names = _summarize_probe_labels(candidates)
        on_stage("probing", f"正在并发探测下载源（{names}）…")

    notify_queue: queue.Queue[str] = queue.Queue()
    pumps_by_url: dict[str, _StreamPump] = {}
    buffers: dict[str, list[bytes]] = {}
    buffered_bytes: dict[str, int] = {}
    eof_flags: dict[str, bool] = {}
    probe_errors: dict[str, BaseException] = {}
    all_pumps: list[_StreamPump] = []

    for label, url in candidates:
        pump = _start_pump(
            label,
            url,
            opener=opener,
            expected_size=expected_size,
            magic_prefix=magic_prefix,
            notify_queue=notify_queue,
            promoted=False,
            connect_timeout=connect_timeout,
            register_socket=register_socket,
            unregister_socket=unregister_socket,
        )
        pumps_by_url[url] = pump
        buffers[url] = []
        buffered_bytes[url] = 0
        eof_flags[url] = False
        all_pumps.append(pump)

    target_probe = min(expected_size, probe_bytes) if expected_size > 0 else probe_bytes
    probe_deadline = monotonic() + max(0.05, probe_timeout)
    winner_url: str | None = None

    try:
        while winner_url is None:
            _check_cancelled(cancel_event, all_pumps)
            remaining = probe_deadline - monotonic()
            if remaining <= 0 or len(probe_errors) >= len(candidates):
                break
            try:
                notify_queue.get(timeout=min(0.1, remaining))
            except queue.Empty:
                pass
            _check_cancelled(cancel_event, all_pumps)

            for _, url in candidates:
                if url in probe_errors:
                    continue
                pump = pumps_by_url[url]
                while True:
                    try:
                        kind, payload = pump.queue.get_nowait()
                    except queue.Empty:
                        break
                    if kind == "chunk":
                        buffers[url].append(payload)
                        buffered_bytes[url] += len(payload)
                    elif kind == "eof":
                        eof_flags[url] = True
                        break
                    elif kind == "error":
                        probe_errors[url] = payload
                        pump.abort()
                        break

                if url not in probe_errors and (buffered_bytes[url] >= target_probe or eof_flags[url]):
                    winner_url = url
                    break

            if winner_url is not None:
                break

            alive = [url for _, url in candidates if url not in probe_errors]
            if len(alive) == 1 and buffered_bytes[alive[0]] > 0:
                winner_url = alive[0]
                break

        if winner_url is None:
            alive_with_bytes = [
                (buffered_bytes[url], -idx, url)
                for idx, (_, url) in enumerate(candidates)
                if url not in probe_errors and buffered_bytes[url] > 0
            ]
            if alive_with_bytes:
                _, _, winner_url = max(alive_with_bytes)

        for _, url in candidates:
            if url != winner_url:
                pumps_by_url[url].abort()
    except BaseException:
        for pump in all_pumps:
            pump.abort()
        raise

    recorded_errors: list[BaseException] = [probe_errors[url] for _, url in candidates if url in probe_errors]
    if winner_url is None:
        if len(probe_errors) == len(candidates):
            raise _select_error(recorded_errors)
        attempt_list: list[tuple[str, str]] = [
            (label, url) for label, url in candidates if url not in probe_errors
        ]
        used_probe_winner = False
    else:
        winner_label = next(label for label, url in candidates if url == winner_url)
        attempt_list = [(winner_label, winner_url)] + [
            (label, url) for label, url in candidates if url != winner_url and url not in probe_errors
        ]
        used_probe_winner = True

    previous_label: str | None = None
    for idx, (label, url) in enumerate(attempt_list):
        has_fallback = idx < len(attempt_list) - 1
        try:
            _check_cancelled(cancel_event)
            if on_stage is not None:
                if previous_label is None:
                    on_stage("downloading", f"正在从 {label} 下载…")
                else:
                    on_stage("fallback", f"{previous_label} 下载失败，已切换至 {label} 重试")
        except BaseException:
            if used_probe_winner and idx == 0:
                pumps_by_url[url].abort()
            raise

        if used_probe_winner and idx == 0:
            pump = pumps_by_url[url]
            initial_chunks = buffers[url]
            initial_eof = eof_flags[url]
        else:
            pump = _start_pump(
                label,
                url,
                opener=opener,
                expected_size=expected_size,
                magic_prefix=magic_prefix,
                notify_queue=None,
                promoted=True,
                connect_timeout=connect_timeout,
                register_socket=register_socket,
                unregister_socket=unregister_socket,
            )
            initial_chunks = []
            initial_eof = False

        try:
            size, digest = _stream_pump_to_file(
                pump,
                initial_chunks=initial_chunks,
                initial_eof=initial_eof,
                destination=destination,
                expected_size=expected_size,
                has_fallback=has_fallback,
                cancel_event=cancel_event,
                on_progress=on_progress,
                verify_file=verify_file,
                stall_window_sec=stall_window_sec,
                min_speed_bps=min_speed_bps,
                monotonic=monotonic,
            )
            return label, url, size, digest
        except TransferCancelledError:
            raise
        except recoverable_errors as exc:
            recorded_errors.append(exc)
            previous_label = label

    raise _select_error(recorded_errors)

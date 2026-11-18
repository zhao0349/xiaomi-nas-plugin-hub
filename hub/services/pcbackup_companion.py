"""PC Desktop Loopback Companion Service (`127.0.0.1:19303`) for `pcbackup`.

Implements the exact cross-origin loopback bridge security contract from docs/HANDOFF.md
(F2 & F2a) and docs/SECURITY_ARCHITECTURE.md Dimension 8 §3:
- Binds strictly to IPv4 loopback (`127.0.0.1`, default port `19303`), refusing non-loopback binds.
- Enforces `Host: 127.0.0.1:<port>` anti-DNS-rebinding validation.
- Validates `Origin` against an explicit trusted NAS origin allowlist (never `*`).
- Handles `OPTIONS /api/select-folder` preflight WITHOUT requiring `X-PCBackup-Companion-Token`,
  returning exact `Access-Control-Allow-Origin`, `Vary`, `Access-Control-Allow-Methods: POST, OPTIONS`,
  `Access-Control-Allow-Headers: X-PCBackup-Companion-Token, Accept, Content-Type`, and
  `Access-Control-Allow-Private-Network: true` for Chromium Private Network Access (PNA).
- Handles `POST /api/select-folder` by verifying `Origin` allowlist, `Host`, and
  `X-PCBackup-Companion-Token` (constant-time comparison + rate limiter). Echoes exact
  `Access-Control-Allow-Origin` and `Vary: Origin` on BOTH `200 OK` AND `401/403` responses when
  `Origin` is allowlisted so browser `fetch()` can inspect status codes and JSON error payloads;
  omits CORS headers completely for untrusted origins.
- Explicitly sets `deviceScope: "local_pc"` and never fabricates paths when canceled or unavailable.
"""

from __future__ import annotations

import argparse
import contextlib
import ipaddress
import json
import os
import secrets
import signal
import stat
import subprocess
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import urlparse


class _CompanionRateLimiter:
    """Self-contained monotonic sliding-window limiter with atomic reservation."""

    def __init__(
        self,
        max_failures: int = 6,
        window_sec: float = 60.0,
        cooldown_sec: float = 30.0,
        max_buckets: int = 64,
        global_max_failures: int = 24,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_failures = max_failures
        self.window_sec = window_sec
        self.cooldown_sec = cooldown_sec
        self.max_buckets = max_buckets
        self.global_max_failures = max(int(global_max_failures), int(max_failures))
        self.clock = clock
        self._lock = threading.Lock()
        self._buckets: dict[str, tuple[list[tuple[float, int | None]], float]] = {}
        self._global_failures: list[tuple[float, int | None]] = []
        self._global_cooldown_until: float = 0.0
        self._next_res_id: int = 1

    def _prune(self, items: list[tuple[float, int | None]], now: float) -> list[tuple[float, int | None]]:
        return [(ts, rid) for ts, rid in items if (now - ts) <= self.window_sec]

    def _trim_after_cooldown(self, items: list[tuple[float, int | None]], limit: int) -> list[tuple[float, int | None]]:
        committed = [(ts, rid) for ts, rid in items if rid is None]
        inflight = [(ts, rid) for ts, rid in items if rid is not None]
        keep = committed[-(limit - 1) :] if limit > 1 else []
        return keep + inflight

    def try_acquire(self, bucket_key: str) -> tuple[bool, int, int]:
        now = self.clock()
        key = (bucket_key or "default")[:128]
        with self._lock:
            self._global_failures = self._prune(self._global_failures, now)
            if self._global_cooldown_until > now:
                return False, max(1, int(self._global_cooldown_until - now + 0.999)), 0
            if self._global_cooldown_until > 0.0:
                self._global_cooldown_until = 0.0
                self._global_failures = self._trim_after_cooldown(self._global_failures, self.global_max_failures)

            failures, cooldown_until = self._buckets.get(key, ([], 0.0))
            if cooldown_until > now:
                return False, max(1, int(cooldown_until - now + 0.999)), 0
            failures = self._prune(failures, now)
            if cooldown_until > 0.0:
                cooldown_until = 0.0
                failures = self._trim_after_cooldown(failures, self.max_failures)

            if len(failures) >= self.max_failures:
                cooldown_until = max(cooldown_until, now + self.cooldown_sec)
                self._buckets[key] = (failures, cooldown_until)
                return False, max(1, int(cooldown_until - now + 0.999)), 0

            if len(self._global_failures) >= self.global_max_failures:
                self._global_cooldown_until = max(self._global_cooldown_until, now + self.cooldown_sec)
                return False, max(1, int(self._global_cooldown_until - now + 0.999)), 0

            res_id = self._next_res_id
            self._next_res_id += 1
            failures.append((now, res_id))
            self._global_failures.append((now, res_id))
            self._buckets.pop(key, None)
            self._buckets[key] = (failures, cooldown_until)
            while len(self._buckets) > self.max_buckets:
                evict = next((k for k in self._buckets if k != key), next(iter(self._buckets)))
                self._buckets.pop(evict, None)
            return True, 0, res_id

    def commit_failure(self, bucket_key: str, reservation_id: int | None = None) -> int:
        now = self.clock()
        key = (bucket_key or "default")[:128]
        with self._lock:
            self._global_failures = self._prune(self._global_failures, now)
            if reservation_id is not None and reservation_id > 0:
                matched_g = False
                new_g: list[tuple[float, int | None]] = []
                for ts, rid in self._global_failures:
                    if rid == reservation_id:
                        new_g.append((ts, None))
                        matched_g = True
                    else:
                        new_g.append((ts, rid))
                if not matched_g:
                    new_g.append((now, None))
                self._global_failures = new_g
            else:
                self._global_failures.append((now, None))
            if len(self._global_failures) >= self.global_max_failures:
                self._global_cooldown_until = max(self._global_cooldown_until, now + self.cooldown_sec)

            failures, cooldown_until = self._buckets.get(key, ([], 0.0))
            pruned = self._prune(failures, now)
            if reservation_id is not None and reservation_id > 0:
                matched_b = False
                new_b: list[tuple[float, int | None]] = []
                for ts, rid in pruned:
                    if rid == reservation_id:
                        new_b.append((ts, None))
                        matched_b = True
                    else:
                        new_b.append((ts, rid))
                if not matched_b:
                    new_b.append((now, None))
                pruned = new_b
            else:
                pruned.append((now, None))
            if len(pruned) >= self.max_failures:
                cooldown_until = max(cooldown_until, now + self.cooldown_sec)
            self._buckets.pop(key, None)
            self._buckets[key] = (pruned, cooldown_until)
            effective_cd = max(cooldown_until, self._global_cooldown_until)
            return max(0, int(effective_cd - now + 0.999)) if effective_cd > now else 0

    def release_reservation(self, bucket_key: str, reservation_id: int) -> None:
        if reservation_id <= 0:
            return
        now = self.clock()
        key = (bucket_key or "default")[:128]
        with self._lock:
            self._global_failures = [
                (ts, rid) for ts, rid in self._prune(self._global_failures, now) if rid != reservation_id
            ]
            entry = self._buckets.get(key)
            if entry is not None:
                failures, cooldown_until = entry
                cleaned = [(ts, rid) for ts, rid in self._prune(failures, now) if rid != reservation_id]
                if cleaned or cooldown_until > now:
                    self._buckets[key] = (cleaned, cooldown_until)
                else:
                    self._buckets.pop(key, None)

    def record_success(self, bucket_key: str, reservation_id: int | None = None) -> None:
        key = (bucket_key or "default")[:128]
        with self._lock:
            self._buckets.pop(key, None)
            if reservation_id is not None and reservation_id > 0:
                self._global_failures = [
                    (ts, rid) for ts, rid in self._global_failures if rid != reservation_id
                ]

    def check_allowed(self, bucket_key: str) -> tuple[bool, int]:
        now = self.clock()
        key = (bucket_key or "default")[:128]
        with self._lock:
            if self._global_cooldown_until > now:
                return False, max(1, int(self._global_cooldown_until - now + 0.999))
            entry = self._buckets.get(key)
            if entry is None:
                return True, 0
            failures, cooldown_until = entry
            if cooldown_until > now:
                return False, max(1, int(cooldown_until - now + 0.999))
            pruned = self._prune(failures, now)
            if pruned:
                self._buckets[key] = (pruned, 0.0)
            else:
                self._buckets.pop(key, None)
            return True, 0

    def record_failure(self, bucket_key: str) -> int:
        return self.commit_failure(bucket_key, None)


@contextlib.contextmanager
def _sigterm_shutdown_context() -> Iterator[tuple[threading.Event, Callable[[Any | None], None], list[bool]]]:
    stop_requested = threading.Event()
    active_box: list[Any] = [None]
    dispatched_box: list[bool] = [False]
    installed = False
    prev_handler: Any = None

    def _register(srv: Any | None) -> None:
        if srv is None:
            active_box[0] = None
            return
        if stop_requested.is_set():
            return
        active_box[0] = srv
        if stop_requested.is_set() and not dispatched_box[0]:
            active_box[0] = None

    if hasattr(signal, "SIGTERM") and threading.current_thread() is threading.main_thread():
        def _on_sigterm(_signum: int, _frame: Any) -> None:
            stop_requested.set()
            srv_obj = active_box[0]
            if srv_obj is not None:
                active_box[0] = None
                dispatched_box[0] = True
                threading.Thread(target=srv_obj.shutdown, name="companion-sigterm-shutdown", daemon=True).start()

        prev_handler = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGTERM, _on_sigterm)
        installed = True
    try:
        yield stop_requested, _register, dispatched_box
    finally:
        active_box[0] = None
        if installed:
            signal.signal(signal.SIGTERM, prev_handler)


def _read_stream_with_deadline(
    rfile: Any,
    conn: Any,
    length: int,
    *,
    timeout_sec: float,
) -> bytes:
    """Read up to `length` bytes from `rfile` bounded by a total monotonic deadline."""
    if length <= 0:
        return b""
    has_timeout_api = conn is not None and hasattr(conn, "settimeout")
    prev_timeout = (
        conn.gettimeout() if conn is not None and hasattr(conn, "gettimeout") else None
    )
    deadline = time.monotonic() + float(timeout_sec)
    chunks: list[bytes] = []
    remaining = length
    first_iter = True
    try:
        read_fn = rfile.read1 if callable(getattr(type(rfile), "read1", None)) else rfile.read
        while remaining > 0:
            if has_timeout_api:
                if first_iter:
                    conn.settimeout(float(timeout_sec))
                    first_iter = False
                else:
                    rem_sec = deadline - time.monotonic()
                    if rem_sec <= 0.0:
                        raise TimeoutError("Request body read deadline exceeded")
                    conn.settimeout(max(0.05, rem_sec))
            elif not first_iter and time.monotonic() >= deadline:
                raise TimeoutError("Request body read deadline exceeded")
            else:
                first_iter = False
            chunk = read_fn(remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
            if remaining > 0 and time.monotonic() >= deadline:
                raise TimeoutError("Request body read deadline exceeded")
    finally:
        if has_timeout_api:
            try:
                conn.settimeout(prev_timeout)
            except Exception:
                pass
    return b"".join(chunks)


def _validate_companion_token(token: str, *, label: str = "companion token") -> str:
    cleaned = (token or "").strip()
    if len(cleaned) < 8:
        raise ValueError(f"{label} must be at least 8 characters")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        raise ValueError(f"{label} must not contain control characters")
    return cleaned


def _read_companion_token_file(token_file: Path) -> str:
    lst = os.lstat(token_file)
    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
        raise ValueError("invalid companion token file")
    if os.name != "nt" and lst.st_nlink != 1:
        raise ValueError("invalid companion token file")
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_BINARY", 0)
    )
    fd = os.open(token_file, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > 4096:
            raise ValueError("invalid companion token file")
        if os.name != "nt" and (
            st.st_ino != lst.st_ino or st.st_dev != lst.st_dev or st.st_nlink != 1
        ):
            raise ValueError("invalid companion token file")
        raw = os.read(fd, 4097)
    finally:
        os.close(fd)
    if len(raw) > 4096:
        raise ValueError("companion token file too large")
    return _validate_companion_token(raw.decode("utf-8"), label="companion token")


COMPANION_DEFAULT_HOST = "127.0.0.1"
COMPANION_DEFAULT_PORT = 19303
COMPANION_TOKEN_HEADER = "X-PCBackup-Companion-Token"


class FolderPickerUnavailableError(RuntimeError):
    """Raised when the desktop OS folder picker cannot be initialized."""


def normalize_origin(origin: str) -> str | None:
    trimmed = (origin or "").strip().rstrip("/")
    if not trimmed:
        return None
    try:
        parsed = urlparse(trimmed)
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.netloc or parsed.path not in ("", "/"):
        return None
    if parsed.query or parsed.fragment or parsed.username or parsed.password:
        return None
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


def _default_native_folder_picker() -> str | None:
    """Invoke the local PC OS folder picker in a short-lived process so Tk runs on its main thread."""
    picker_script = (
        "import json\n"
        "try:\n"
        "    import tkinter as tk\n"
        "    from tkinter import filedialog\n"
        "    root = tk.Tk()\n"
        "    root.withdraw()\n"
        "    try:\n"
        "        root.attributes('-topmost', True)\n"
        "    except Exception:\n"
        "        pass\n"
        "    selected = filedialog.askdirectory(mustexist=True, title='选择这台电脑上要备份的源目录')\n"
        "    root.destroy()\n"
        "    cleaned = selected if isinstance(selected, str) and selected.strip() else None\n"
        "    print(json.dumps({'ok': True, 'path': cleaned}))\n"
        "except Exception as exc:\n"
        "    print(json.dumps({'ok': False, 'error': str(exc)}))\n"
    )
    try:
        proc = subprocess.run(
            [sys.executable, "-c", picker_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=600,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise FolderPickerUnavailableError(f"无法启动桌面目录选择器: {exc}") from exc
    if proc.returncode != 0:
        raise FolderPickerUnavailableError("桌面目录选择器进程异常退出")
    raw_out = (proc.stdout or "").strip().splitlines()
    if not raw_out:
        raise FolderPickerUnavailableError("桌面目录选择器未返回结果")
    try:
        res = json.loads(raw_out[-1])
    except ValueError as exc:
        raise FolderPickerUnavailableError("桌面目录选择器返回了无效结果") from exc
    if not isinstance(res, dict) or not res.get("ok"):
        raise FolderPickerUnavailableError(str((res or {}).get("error") or "桌面目录选择器不可用"))
    path_val = res.get("path")
    return path_val if isinstance(path_val, str) and path_val.strip() else None


class PcBackupCompanionServer(ThreadingHTTPServer):
    """Loopback-only HTTP bridge running on the user's PC (`127.0.0.1:19303`)."""

    daemon_threads = True
    # Avoid Linux listen(5) accept-queue overflows under concurrent loopback browser preflights/requests.
    request_queue_size = 64

    def __init__(
        self,
        address: tuple[str, int] = (COMPANION_DEFAULT_HOST, COMPANION_DEFAULT_PORT),
        *,
        companion_token: str,
        allowed_origins: set[str] | list[str],
        folder_picker: Callable[[], str | None] = _default_native_folder_picker,
    ) -> None:
        host, port = address
        try:
            ip_obj = ipaddress.ip_address(host)
        except ValueError as exc:
            raise ValueError(f"Companion server must bind to an explicit IPv4 loopback address, got {host!r}") from exc
        if not isinstance(ip_obj, ipaddress.IPv4Address) or str(ip_obj) != "127.0.0.1":
            raise ValueError(f"Companion server strictly requires 127.0.0.1 loopback bind, got {host!r}")

        cleaned_token = (companion_token or "").strip()
        if len(cleaned_token) < 8:
            raise ValueError("companion_token must be at least 8 characters long")

        norm_origins: set[str] = set()
        for raw_origin in allowed_origins:
            if raw_origin == "*":
                raise ValueError("Wildcard '*' is strictly prohibited in allowed_origins")
            norm = normalize_origin(raw_origin)
            if not norm:
                raise ValueError(f"Invalid allowed origin entry: {raw_origin!r}")
            norm_origins.add(norm)
        if not norm_origins:
            raise ValueError("allowed_origins must contain at least one trusted NAS origin")

        self.companion_token = cleaned_token
        self.allowed_origins = norm_origins
        self.folder_picker = folder_picker
        self.picker_lock = threading.Lock()
        self.token_limiter = _CompanionRateLimiter(max_failures=6, window_sec=60.0, cooldown_sec=30.0)
        super().__init__((host, port), PcBackupCompanionRequestHandler)

    @property
    def expected_host_header(self) -> str:
        return f"127.0.0.1:{self.server_address[1]}"


class PcBackupCompanionRequestHandler(BaseHTTPRequestHandler):
    server_version = "XiaomiPCBackupCompanion/1.0"

    @property
    def comp_server(self) -> PcBackupCompanionServer:
        return self.server  # type: ignore[return-value]

    def log_message(self, format_str: str, *args: Any) -> None:
        return

    def _header_values(self, name: str) -> list[str]:
        hdrs = self.headers
        if hasattr(hdrs, "get_all"):
            return [str(v) for v in (hdrs.get_all(name) or [])]
        val = hdrs.get(name)
        if val is None:
            lower = name.lower()
            for k, v in hdrs.items():
                if str(k).lower() == lower:
                    return [str(v)]
            return []
        return [str(val)]

    def _is_valid_loopback_host(self) -> bool:
        host_vals = self._header_values("Host")
        if len(host_vals) != 1:
            return False
        host_hdr = host_vals[0].strip().lower()
        return host_hdr == self.comp_server.expected_host_header

    def _match_trusted_origin(self) -> str | None:
        origin_vals = self._header_values("Origin")
        if len(origin_vals) != 1:
            return None
        raw_origin = origin_vals[0].strip()
        norm = normalize_origin(raw_origin)
        if norm and norm in self.comp_server.allowed_origins:
            return norm
        return None

    def _drain_small_body(self, max_bytes: int = 2048) -> None:
        try:
            if self._header_values("Transfer-Encoding"):
                self.close_connection = True
                return
            cl_values = self._header_values("Content-Length")
            if len(cl_values) > 1:
                self.close_connection = True
                return
            if not cl_values:
                return
            raw_cl = cl_values[0].strip()
            if not raw_cl or not raw_cl.isascii() or not raw_cl.isdigit():
                self.close_connection = True
                return
            length = int(raw_cl)
            if length == 0:
                return
            if length > max_bytes:
                self.close_connection = True
                return
            drained = _read_stream_with_deadline(
                self.rfile,
                getattr(self, "connection", None),
                length,
                timeout_sec=0.5,
            )
            if len(drained) != length:
                self.close_connection = True
        except Exception:
            self.close_connection = True

    def _read_exact_body(self, length: int, *, timeout_sec: float = 5.0) -> bytes:
        try:
            raw = _read_stream_with_deadline(
                self.rfile,
                getattr(self, "connection", None),
                length,
                timeout_sec=timeout_sec,
            )
        except (OSError, TimeoutError) as exc:
            self.close_connection = True
            raise ValueError("Failed to read complete request body") from exc
        if len(raw) != length:
            self.close_connection = True
            raise ValueError("Incomplete request body")
        return raw

    def _send_json(
        self,
        status: int,
        payload: dict[str, Any],
        *,
        matched_origin: str | None = None,
    ) -> None:
        body = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if matched_origin:
            # F2a: Echo exact allowlisted Origin on BOTH 2xx and 401/403 responses!
            self.send_header("Access-Control-Allow-Origin", matched_origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Private-Network", "true")
        try:
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True

    def _safe_request_path(self) -> str | None:
        if any(ord(c) < 32 or ord(c) == 127 for c in self.path):
            return None
        try:
            return urlparse(self.path).path
        except ValueError:
            return None

    def do_OPTIONS(self) -> None:
        req_path = self._safe_request_path()
        if req_path != "/api/select-folder" or not self._is_valid_loopback_host():
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "errorCode": "FORBIDDEN", "deviceScope": "local_pc"},
            )
            return
        matched_origin = self._match_trusted_origin()
        if not matched_origin:
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "errorCode": "ORIGIN_NOT_ALLOWLISTED", "deviceScope": "local_pc"},
            )
            return

        # F2: Preflight does NOT require X-PCBackup-Companion-Token; returns exact CORS + PNA headers.
        self.send_response(HTTPStatus.NO_CONTENT)
        self.send_header("Access-Control-Allow-Origin", matched_origin)
        self.send_header(
            "Vary",
            "Origin, Access-Control-Request-Headers, Access-Control-Request-Private-Network",
        )
        self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
        self.send_header(
            "Access-Control-Allow-Headers",
            "X-PCBackup-Companion-Token, Accept, Content-Type",
        )
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Content-Length", "0")
        try:
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True

    def do_GET(self) -> None:
        req_path = self._safe_request_path()
        if req_path == "/healthz" and self._is_valid_loopback_host():
            self._send_json(
                HTTPStatus.OK,
                {"ok": True, "service": "xiaomi-pcbackup-companion", "deviceScope": "local_pc"},
            )
            return
        self._send_json(
            HTTPStatus.FORBIDDEN,
            {"ok": False, "errorCode": "METHOD_OR_ROUTE_FORBIDDEN", "deviceScope": "local_pc"},
        )

    def do_POST(self) -> None:
        req_path = self._safe_request_path()
        if not self._is_valid_loopback_host():
            self.close_connection = True
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "errorCode": "INVALID_HOST_HEADER", "deviceScope": "local_pc"},
            )
            return

        matched_origin = self._match_trusted_origin()
        if not matched_origin:
            # Non-allowlisted Origin: reject directly WITHOUT Access-Control-Allow-Origin!
            self.close_connection = True
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "errorCode": "ORIGIN_NOT_ALLOWLISTED", "deviceScope": "local_pc"},
            )
            return

        self._drain_small_body()

        if req_path != "/api/select-folder":
            self._send_json(
                HTTPStatus.NOT_FOUND,
                {"ok": False, "errorCode": "NOT_FOUND", "deviceScope": "local_pc"},
                matched_origin=matched_origin,
            )
            return

        allowed, retry_after, res_id = self.comp_server.token_limiter.try_acquire(matched_origin)
        if not allowed:
            self._send_json(
                HTTPStatus.TOO_MANY_REQUESTS,
                {
                    "ok": False,
                    "errorCode": "COMPANION_RATE_LIMITED",
                    "retryAfterSec": retry_after,
                    "deviceScope": "local_pc",
                },
                matched_origin=matched_origin,
            )
            return

        settled = False
        try:
            tok_vals = self._header_values(COMPANION_TOKEN_HEADER)
            if len(tok_vals) > 1:
                self.comp_server.token_limiter.commit_failure(matched_origin, res_id)
                settled = True
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {
                        "ok": False,
                        "errorCode": "INVALID_COMPANION_TOKEN",
                        "error": "本机伴侣配对令牌头重复",
                        "deviceScope": "local_pc",
                    },
                    matched_origin=matched_origin,
                )
                return

            provided_token = tok_vals[0].strip() if tok_vals else ""
            if not provided_token:
                self.comp_server.token_limiter.commit_failure(matched_origin, res_id)
                settled = True
                self._send_json(
                    HTTPStatus.UNAUTHORIZED,
                    {
                        "ok": False,
                        "errorCode": "MISSING_COMPANION_TOKEN",
                        "error": "缺少本机伴侣配对令牌 X-PCBackup-Companion-Token",
                        "deviceScope": "local_pc",
                    },
                    matched_origin=matched_origin,
                )
                return

            if not secrets.compare_digest(
                provided_token.encode("utf-8"),
                self.comp_server.companion_token.encode("utf-8"),
            ):
                self.comp_server.token_limiter.commit_failure(matched_origin, res_id)
                settled = True
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {
                        "ok": False,
                        "errorCode": "INVALID_COMPANION_TOKEN",
                        "error": "本机伴侣配对令牌校验未通过",
                        "deviceScope": "local_pc",
                    },
                    matched_origin=matched_origin,
                )
                return

            self.comp_server.token_limiter.record_success(matched_origin, res_id)
            settled = True
        finally:
            if not settled and res_id:
                self.comp_server.token_limiter.release_reservation(matched_origin, res_id)
        try:
            with self.comp_server.picker_lock:
                selected = self.comp_server.folder_picker()
            if selected is not None and not isinstance(selected, str):
                raise TypeError(f"folder_picker returned invalid type: {type(selected).__name__}")
        except Exception:
            self._send_json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {
                    "ok": False,
                    "cancelled": False,
                    "errorCode": "FOLDER_PICKER_UNAVAILABLE",
                    "error": "桌面目录选择器当前不可用（请检查桌面环境或 tkinter 支持）",
                    "deviceScope": "local_pc",
                },
                matched_origin=matched_origin,
            )
            return
        if not selected or not selected.strip():
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": False,
                    "cancelled": True,
                    "path": None,
                    "deviceScope": "local_pc",
                },
                matched_origin=matched_origin,
            )
            return

        self._send_json(
            HTTPStatus.OK,
            {
                "ok": True,
                "path": selected,
                "deviceScope": "local_pc",
            },
            matched_origin=matched_origin,
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Xiaomi PC Backup Local Loopback Companion")
    parser.add_argument("--port", type=int, default=COMPANION_DEFAULT_PORT)
    parser.add_argument(
        "--allow-origin",
        action="append",
        dest="origins",
        required=True,
        help="Trusted NAS Web UI origin (e.g. https://192.168.31.100); repeatable, wildcard '*' prohibited",
    )
    parser.add_argument(
        "--companion-token-file",
        type=Path,
        default=None,
        help="Optional path to regular file containing pairing token (>= 8 chars); else uses PCBACKUP_COMPANION_TOKEN or auto-generates",
    )
    args = parser.parse_args(argv)
    if not (0 <= int(args.port) <= 65535):
        parser.error(f"Port out of range (0..65535): {args.port}")

    token_auto_generated = False
    if args.companion_token_file is not None:
        try:
            token = _read_companion_token_file(args.companion_token_file)
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            parser.error(f"Invalid --companion-token-file: {exc}")
    else:
        raw_env_token = os.environ.get("PCBACKUP_COMPANION_TOKEN", "")
        if raw_env_token.strip():
            try:
                token = _validate_companion_token(
                    raw_env_token,
                    label="PCBACKUP_COMPANION_TOKEN",
                )
            except ValueError as exc:
                parser.error(str(exc))
        else:
            token = secrets.token_urlsafe(24)
            token_auto_generated = True

    with _sigterm_shutdown_context() as (stop_requested, register_active_server, dispatched_box):
        srv: PcBackupCompanionServer | None = None
        try:
            srv = PcBackupCompanionServer(
                (COMPANION_DEFAULT_HOST, args.port),
                companion_token=token,
                allowed_origins=set(args.origins),
            )
            print(f"PCBackup Companion listening on http://127.0.0.1:{srv.server_address[1]}")
            token_display = token if token_auto_generated else f"****{token[-4:]}"
            print(f"Pairing token ({COMPANION_TOKEN_HEADER}): {token_display}")
            register_active_server(srv)
            if not stop_requested.is_set() or dispatched_box[0]:
                try:
                    srv.serve_forever()
                except KeyboardInterrupt:
                    pass
        finally:
            register_active_server(None)
            if srv is not None:
                srv.server_close()
        return 0


if __name__ == "__main__":
    raise SystemExit(main())

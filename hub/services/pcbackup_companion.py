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
import ipaddress
import json
import secrets
import subprocess
import sys
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import urlparse

from ..security import LoginRateLimiter, sigterm_shutdown_context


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
        self.token_limiter = LoginRateLimiter(max_failures=6, window_sec=60.0, cooldown_sec=30.0)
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
            conn = getattr(self, "connection", None)
            prev_timeout = conn.gettimeout() if conn is not None and hasattr(conn, "gettimeout") else None
            try:
                if conn is not None and hasattr(conn, "settimeout"):
                    conn.settimeout(0.5)
                drained = self.rfile.read(length)
            finally:
                if conn is not None and hasattr(conn, "settimeout"):
                    try:
                        conn.settimeout(prev_timeout)
                    except Exception:
                        pass
            if len(drained) != length:
                self.close_connection = True
        except Exception:
            self.close_connection = True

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

        allowed, retry_after = self.comp_server.token_limiter.check_allowed(matched_origin)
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

        tok_vals = self._header_values(COMPANION_TOKEN_HEADER)
        if len(tok_vals) > 1:
            self.comp_server.token_limiter.record_failure(matched_origin)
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
            self.comp_server.token_limiter.record_failure(matched_origin)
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

        if not secrets.compare_digest(provided_token, self.comp_server.companion_token):
            self.comp_server.token_limiter.record_failure(matched_origin)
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

        self.comp_server.token_limiter.record_success(matched_origin)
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
        "--companion-token",
        default="",
        help="Optional explicit pairing token; auto-generated with 192-bit entropy if omitted",
    )
    args = parser.parse_args(argv)
    if not (0 <= int(args.port) <= 65535):
        parser.error(f"Port out of range (0..65535): {args.port}")

    token = args.companion_token.strip() or secrets.token_urlsafe(24)
    with sigterm_shutdown_context() as (stop_requested, register_active_server, dispatched_box):
        srv: PcBackupCompanionServer | None = None
        try:
            srv = PcBackupCompanionServer(
                (COMPANION_DEFAULT_HOST, args.port),
                companion_token=token,
                allowed_origins=set(args.origins),
            )
            print(f"PCBackup Companion listening on http://127.0.0.1:{srv.server_address[1]}")
            print(f"Pairing token ({COMPANION_TOKEN_HEADER}): {token}")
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

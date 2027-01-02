"""Internal Unix-socket HTTP endpoint for plugin backend notification reporters."""

from __future__ import annotations

import json
import logging
import os
import socket
import socketserver
import stat
import struct
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .notification_validation import (
    _INTERNAL_ALLOWED_HEARTBEAT_KEYS,
    _INTERNAL_ALLOWED_REMOVE_KEYS,
    _INTERNAL_ALLOWED_UPSERT_KEYS,
    _INTERNAL_MAX_CONTROL_BYTES,
    _INTERNAL_MAX_UPSERT_BYTES,
    NotificationValidationError,
    _require_clean_str,
)
from .security import prepare_unix_socket_path


def _check_internal_peer_cred(sock: socket.socket) -> bool:
    """Verify Unix socket peer UID is root or the Hub process EUID on Linux."""
    so_peercred = getattr(socket, "SO_PEERCRED", None)
    if so_peercred is None or not hasattr(os, "geteuid"):
        return True
    try:
        cred_size = struct.calcsize("3i")
        raw = sock.getsockopt(socket.SOL_SOCKET, so_peercred, cred_size)
        _pid, peer_uid, _peer_gid = struct.unpack("3i", raw)
    except OSError:
        return False
    return peer_uid == 0 or peer_uid == os.geteuid()


class _InternalNotificationHandler(BaseHTTPRequestHandler):
    server_version = "HubInternalNotifications/1"

    @property
    def notif_server(self) -> InternalNotificationServer:
        return self.server  # type: ignore[return-value]

    def address_string(self) -> str:
        addr = getattr(self, "client_address", None)
        if isinstance(addr, tuple) and addr:
            return str(addr[0])
        return "unix"

    def log_message(self, format_str: str, *args: Any) -> None:
        return

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()
        except OSError:
            self.close_connection = True

    def _drain_small_body(self, max_bytes: int = 8192) -> None:
        if self.headers.get_all("Transfer-Encoding"):
            self.close_connection = True
            return
        cl_values = self.headers.get_all("Content-Length") or []
        if not cl_values:
            return
        if len(cl_values) != 1:
            self.close_connection = True
            return
        raw_cl = cl_values[0].strip()
        if not raw_cl or not raw_cl.isascii() or not raw_cl.isdigit():
            self.close_connection = True
            return
        try:
            remaining = min(max_bytes, int(raw_cl))
            if remaining > 0:
                self.rfile.read(remaining)
        except (OSError, ValueError):
            self.close_connection = True

    def _read_strict_json(
        self,
        *,
        max_bytes: int,
        allowed_keys: frozenset[str],
    ) -> dict[str, Any]:
        if self.headers.get_all("Transfer-Encoding"):
            self.close_connection = True
            raise NotificationValidationError("不支持分块传输请求体")
        cl_values = self.headers.get_all("Content-Length") or []
        if len(cl_values) != 1:
            self.close_connection = True
            raise NotificationValidationError("请求长度头无效")
        raw_cl = cl_values[0].strip()
        if not raw_cl or not raw_cl.isascii() or not raw_cl.isdigit():
            self.close_connection = True
            raise NotificationValidationError("请求长度头格式无效")
        length = int(raw_cl)
        if length <= 0 or length > max_bytes:
            if length > 0:
                self._drain_small_body(max_bytes=16384)
            self.close_connection = True
            raise NotificationValidationError("请求体大小超出限制")
        raw_bytes = self.rfile.read(length)
        if len(raw_bytes) != length:
            self.close_connection = True
            raise NotificationValidationError("请求体不完整")
        try:
            parsed = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise NotificationValidationError("请求体不是有效 JSON") from exc
        if not isinstance(parsed, dict):
            raise NotificationValidationError("请求体必须为 JSON 对象")
        extra = set(parsed.keys()) - allowed_keys
        if extra:
            raise NotificationValidationError(f"包含未授权字段: {', '.join(sorted(extra))}")
        return parsed

    def _authorize_peer(self) -> bool:
        if self.notif_server.is_unix_socket and not _check_internal_peer_cred(self.connection):
            self._drain_small_body()
            self._send_json(
                int(HTTPStatus.FORBIDDEN),
                {"ok": False, "errorCode": "FORBIDDEN_PEER", "error": "仅允许本机 root 或同 UID 进程访问"},
            )
            return False
        return True

    def _reject_method(self) -> None:
        self._drain_small_body()
        self._send_json(
            int(HTTPStatus.METHOD_NOT_ALLOWED),
            {"ok": False, "errorCode": "METHOD_NOT_ALLOWED", "error": "仅支持 POST 请求"},
        )

    def do_GET(self) -> None:
        self._reject_method()

    def do_HEAD(self) -> None:
        self._reject_method()

    def do_PUT(self) -> None:
        self._reject_method()

    def do_DELETE(self) -> None:
        self._reject_method()

    def do_PATCH(self) -> None:
        self._reject_method()

    def do_POST(self) -> None:
        if not self._authorize_peer():
            return
        path = self.path.split("?", 1)[0]
        if path not in (
            "/internal/notifications/upsert",
            "/internal/notifications/heartbeat",
            "/internal/notifications/remove",
        ):
            self._drain_small_body()
            self._send_json(
                int(HTTPStatus.NOT_FOUND),
                {"ok": False, "errorCode": "NOT_FOUND", "error": "not found"},
            )
            return

        center = self.notif_server.center
        try:
            if path == "/internal/notifications/upsert":
                body = self._read_strict_json(
                    max_bytes=_INTERNAL_MAX_UPSERT_BYTES,
                    allowed_keys=_INTERNAL_ALLOWED_UPSERT_KEYS,
                )
                owner_id = _require_clean_str(
                    body.get("ownerPluginId"),
                    "ownerPluginId",
                    required=True,
                    max_len=64,
                )
                if owner_id == "hub":
                    self._send_json(
                        int(HTTPStatus.FORBIDDEN),
                        {
                            "ok": False,
                            "errorCode": "FORBIDDEN_OWNER",
                            "error": "内部插件通道不允许使用 hub 作为发布者",
                        },
                    )
                    return
                item = center.upsert(body)
                self._send_json(
                    int(HTTPStatus.OK),
                    {
                        "ok": True,
                        "notification": item,
                        "serverNowMs": center.now_ms(),
                    },
                )
                return

            if path == "/internal/notifications/heartbeat":
                body = self._read_strict_json(
                    max_bytes=_INTERNAL_MAX_CONTROL_BYTES,
                    allowed_keys=_INTERNAL_ALLOWED_HEARTBEAT_KEYS,
                )
                nid = _require_clean_str(body.get("id"), "id", required=True, max_len=96)
                owner_id = _require_clean_str(
                    body.get("ownerPluginId"),
                    "ownerPluginId",
                    required=True,
                    max_len=64,
                )
                if owner_id == "hub":
                    self._send_json(
                        int(HTTPStatus.FORBIDDEN),
                        {
                            "ok": False,
                            "errorCode": "FORBIDDEN_OWNER",
                            "error": "内部插件通道不允许使用 hub 作为发布者",
                        },
                    )
                    return
                alive = center.heartbeat(nid, owner_plugin_id=owner_id)
                self._send_json(int(HTTPStatus.OK), {"ok": True, "alive": alive})
                return

            body = self._read_strict_json(
                max_bytes=_INTERNAL_MAX_CONTROL_BYTES,
                allowed_keys=_INTERNAL_ALLOWED_REMOVE_KEYS,
            )
            nid = _require_clean_str(body.get("id"), "id", required=True, max_len=96)
            owner_id = _require_clean_str(
                body.get("ownerPluginId"),
                "ownerPluginId",
                required=True,
                max_len=64,
            )
            if owner_id == "hub":
                self._send_json(
                    int(HTTPStatus.FORBIDDEN),
                    {
                        "ok": False,
                        "errorCode": "FORBIDDEN_OWNER",
                        "error": "内部插件通道不允许使用 hub 作为发布者",
                    },
                )
                return
            removed = center.remove(nid, owner_plugin_id=owner_id)
            self._send_json(int(HTTPStatus.OK), {"ok": True, "removed": removed})
        except NotificationValidationError as exc:
            self._send_json(
                int(HTTPStatus.BAD_REQUEST),
                {"ok": False, "errorCode": "INVALID_NOTIFICATION", "error": str(exc)},
            )
        except Exception:
            self._send_json(
                int(HTTPStatus.INTERNAL_SERVER_ERROR),
                {"ok": False, "errorCode": "INTERNAL_ERROR", "error": "处理通知请求失败"},
            )


class InternalNotificationServer(ThreadingHTTPServer):
    """Private 0600 Unix-socket (or loopback TCP in tests) endpoint for plugin backend reporters."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        address: str | Path | tuple[str, int],
        center: Any,
        *,
        logger: logging.Logger | None = None,
        max_concurrent_requests: int = 16,
        request_timeout_sec: float = 5.0,
    ) -> None:
        self.center = center
        self.logger = logger
        self.max_concurrent_requests = max(1, int(max_concurrent_requests))
        self.request_timeout_sec = max(1.0, float(request_timeout_sec))
        self._request_slots = threading.BoundedSemaphore(self.max_concurrent_requests)
        self._bound_unix_socket = False
        self._bound_socket_identity: tuple[int, int] | None = None
        self._thread: threading.Thread | None = None
        self._lifecycle_lock = threading.Lock()
        self._stopped = False

        if isinstance(address, (str, Path)):
            if not hasattr(socket, "AF_UNIX"):
                raise RuntimeError("AF_UNIX sockets are not supported on this platform")
            self.is_unix_socket = True
            self.socket_path: Path | None = Path(address)
            self.address_family = getattr(socket, "AF_UNIX")
            bind_addr: Any = str(self.socket_path)
        else:
            self.is_unix_socket = False
            self.socket_path = None
            bind_addr = address
        super().__init__(bind_addr, _InternalNotificationHandler)

    def server_bind(self) -> None:
        if self.is_unix_socket and self.socket_path is not None:
            prepare_unix_socket_path(self.socket_path, socket_group="", manage_existing_dir=False)
            old_umask = os.umask(0o177)
            try:
                socketserver.TCPServer.server_bind(self)
                self._bound_unix_socket = True
                try:
                    st_bound = os.lstat(self.socket_path)
                    self._bound_socket_identity = (int(st_bound.st_dev), int(st_bound.st_ino))
                except OSError:
                    self._bound_socket_identity = None
            finally:
                os.umask(old_umask)
            try:
                os.chmod(self.socket_path, 0o600)
            except OSError:
                pass
            self.server_name = "localhost"
            self.server_port = 0
        else:
            super().server_bind()

    def get_request(self) -> tuple[Any, tuple[str, int]]:
        sock, addr = super().get_request()
        if not isinstance(addr, tuple) or len(addr) < 2:
            addr = ("unix", 0)
        return sock, addr

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._request_slots.acquire(blocking=False):
            try:
                request.close()
            except OSError:
                pass
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._request_slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            try:
                request.settimeout(self.request_timeout_sec)
            except OSError:
                pass
            super().process_request_thread(request, client_address)
        finally:
            self._request_slots.release()

    def start(self) -> None:
        with self._lifecycle_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stopped = False
            self._thread = threading.Thread(
                target=self.serve_forever,
                name="hub-internal-notifications",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        with self._lifecycle_lock:
            if self._stopped:
                return
            self._stopped = True
            thread = self._thread
            self._thread = None
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            try:
                self.shutdown()
            except Exception:
                pass
            thread.join(timeout=2.0)
        self.server_close()

    def server_close(self) -> None:
        try:
            super().server_close()
        finally:
            if self.socket_path is not None and self._bound_unix_socket:
                self._bound_unix_socket = False
                try:
                    st = os.lstat(self.socket_path)
                    if stat.S_ISSOCK(st.st_mode) and (
                        self._bound_socket_identity is None
                        or (int(st.st_dev), int(st.st_ino)) == self._bound_socket_identity
                    ):
                        self.socket_path.unlink()
                except OSError:
                    pass

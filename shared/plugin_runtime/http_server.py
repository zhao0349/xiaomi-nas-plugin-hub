"""Unix socket setup, SIGTERM shutdown, and ZeroTrustPluginHTTPServer."""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import importlib
import logging
import os
import re
import secrets
import signal
import socket
import socketserver
import stat
import threading
import time
from collections.abc import Callable, Iterator
from http import HTTPStatus
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .http_handler import ZeroTrustPluginRequestHandler

try:
    import grp
except ImportError:  # pragma: no cover - Windows
    grp = None  # type: ignore[assignment]


def _get_log_utils() -> Any:
    try:
        return importlib.import_module("hub.log_utils")
    except ImportError:  # pragma: no cover - optional when isolated
        return None


def _get_http_delivery() -> Any:
    return importlib.import_module("hub.http_delivery")

from .security_io import (
    NON_ADMIN_ROLES,
    SecurityBoundaryError,
    account_in_admin_users,
    atomic_write_private_bytes,
    atomic_write_private_json,
    ensure_private_dir,
    normalize_admin_users,
    read_private_json,
    read_regular_file_bytes,
)


def _extract_session_token_epoch(token: str) -> int:
    if "." not in token:
        return 0
    body = token.rsplit(".", 1)[0]
    parts = body.split(".")
    if len(parts) == 5 and parts[3].isdigit():
        return int(parts[3])
    return 0


def _load_or_create_session_key(key_file: Path, plugin_id: str) -> bytes:
    """Load or create an isolated 32-byte per-plugin session key (0600) and derive its HMAC key."""
    if key_file.exists() or key_file.is_symlink():
        raw = read_regular_file_bytes(key_file, max_bytes=4096)
        if len(raw) >= 32:
            master = raw[:64]
        else:
            raise SecurityBoundaryError(
                "CORRUPTED_SECRET_KEY",
                "插件会话签名密钥文件已损坏或长度不足，系统已拒绝静默重置",
                int(HTTPStatus.SERVICE_UNAVAILABLE),
            )
    else:
        master = secrets.token_bytes(32)
        atomic_write_private_bytes(key_file, master, mode=0o600)
    return hmac.new(
        master,
        f"xiaomi-nas-plugin-hub:plugin-session:{plugin_id}:v1".encode("utf-8"),
        hashlib.sha256,
    ).digest()


class _PluginSessionRevocations:
    """Internal bounded 0600-persisted session revocation store for plugin HTTP servers."""

    def __init__(
        self,
        max_entries: int = 512,
        backing_file: Path | None = None,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self.max_entries = max_entries
        self.backing_file = backing_file
        self.wall_clock = wall_clock
        self._lock = threading.Lock()
        self._entries: dict[str, int] = {}
        self._epoch: int = 0
        self._corrupted = False
        self._load()

    @property
    def epoch(self) -> int:
        with self._lock:
            return self._epoch

    @staticmethod
    def _digest(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def _load(self) -> None:
        if self.backing_file is None:
            return
        if not self.backing_file.exists() and not self.backing_file.is_symlink():
            return
        try:
            raw = read_private_json(self.backing_file, default=None)
            if not isinstance(raw, dict):
                raise ValueError("revocations file must be a JSON object")
            now = int(self.wall_clock())
            loaded_entries: dict[str, int] = {}
            loaded_epoch = 0
            for k, exp in raw.items():
                if not isinstance(k, str) or type(exp) is not int:
                    raise ValueError("invalid revocation entry")
                if k == "__epoch__":
                    if exp < 0:
                        raise ValueError("invalid revocation epoch")
                    loaded_epoch = exp
                    continue
                if exp >= now:
                    loaded_entries[k] = exp
            self._entries = loaded_entries
            self._epoch = loaded_epoch
        except Exception:
            self._entries.clear()
            self._epoch = 0
            self._corrupted = True

    def _persist_locked(self) -> None:
        if self._corrupted:
            raise SecurityBoundaryError(
                "REVOCATION_STORE_CORRUPTED",
                "会话吊销状态文件已损坏，系统已锁定并拒绝静默覆盖，请通过宿主机恢复或清理后重试",
                int(HTTPStatus.SERVICE_UNAVAILABLE),
            )
        if self.backing_file is None:
            return
        payload = dict(self._entries)
        if self._epoch > 0:
            payload["__epoch__"] = self._epoch
        try:
            atomic_write_private_json(self.backing_file, payload, mode=0o600)
        except (OSError, SecurityBoundaryError) as exc:
            raise SecurityBoundaryError(
                "REVOCATION_PERSIST_FAILED",
                "会话吊销状态写入安全存储失败，请检查存储状态后重试退出",
                int(HTTPStatus.SERVICE_UNAVAILABLE),
            ) from exc

    def _prune_expired_locked(self, now: int) -> None:
        expired = [k for k, exp in self._entries.items() if exp < now]
        for k in expired:
            self._entries.pop(k, None)

    def revoke(self, token: str, expires: int) -> None:
        now = int(self.wall_clock())
        digest = self._digest(token)
        tok_epoch = _extract_session_token_epoch(token)
        with self._lock:
            self._prune_expired_locked(now)
            cur_epoch = self._epoch
            if self.max_entries > 0:
                if digest not in self._entries and len(self._entries) >= self.max_entries:
                    self._epoch += 1
                    cur_epoch = self._epoch
                    self._entries.clear()
                if tok_epoch >= cur_epoch:
                    self._entries[digest] = int(expires)
            self._persist_locked()

    def require_healthy(self) -> None:
        with self._lock:
            if self._corrupted:
                raise SecurityBoundaryError(
                    "REVOCATION_STATE_CORRUPTED",
                    "会话吊销状态损坏，无法建立新会话；请通过 SSH 检查安全状态后重试。",
                    int(HTTPStatus.SERVICE_UNAVAILABLE),
                )

    def is_revoked(self, token: str) -> bool:
        return self.is_digest_revoked(self._digest(token), _extract_session_token_epoch(token))

    def is_digest_revoked(self, digest: str, tok_epoch: int) -> bool:
        now = int(self.wall_clock())
        with self._lock:
            if self._corrupted:
                return True
            self._prune_expired_locked(now)
            if self._epoch > 0 and tok_epoch < self._epoch:
                return True
            return digest in self._entries


def resolve_socket_gid(socket_group: str | int | None) -> int | None:
    if socket_group is None:
        return None
    if isinstance(socket_group, int):
        return socket_group
    group_str = str(socket_group).strip()
    if not group_str:
        return None
    if group_str.isdigit():
        return int(group_str)
    if grp is None:
        raise RuntimeError(f"POSIX group resolution is unavailable for {group_str!r}")
    try:
        return grp.getgrnam(group_str).gr_gid
    except KeyError as exc:
        raise KeyError(f"Unknown socket group: {group_str!r}") from exc


def prepare_unix_socket_path(
    socket_path: str | Path,
    socket_group: str | int | None = None,
    default_dedicated_socket: str | Path | None = None,
    *,
    manage_existing_dir: bool = True,
) -> Path:
    sock_file = Path(socket_path)
    sock_dir = sock_file.parent
    gid = resolve_socket_gid(socket_group)
    is_private_socket = isinstance(socket_group, str) and not socket_group.strip()
    dir_mode = 0o700 if is_private_socket else 0o750

    try:
        st = os.lstat(sock_file)
    except FileNotFoundError:
        st = None
    if st is not None and not stat.S_ISSOCK(st.st_mode):
        raise FileExistsError(f"Refusing to remove existing non-socket path: {sock_file}")

    missing_dirs: list[Path] = []
    curr = sock_dir
    while not curr.exists() and not curr.is_symlink():
        missing_dirs.append(curr)
        if curr.parent == curr:
            break
        curr = curr.parent

    if missing_dirs:
        for new_dir in reversed(missing_dirs):
            new_dir.mkdir(mode=dir_mode, exist_ok=False)
            if gid is not None and hasattr(os, "chown"):
                os.chown(new_dir, -1, gid)
            try:
                os.chmod(new_dir, dir_mode)
            except OSError:
                pass
    else:
        try:
            dir_st = os.lstat(sock_dir)
        except OSError as exc:
            raise NotADirectoryError(f"Socket parent is not a directory: {sock_dir}") from exc
        if stat.S_ISLNK(dir_st.st_mode) or not stat.S_ISDIR(dir_st.st_mode):
            raise NotADirectoryError(f"Socket parent is not a directory: {sock_dir}")
        runtime_dir_env = os.environ.get("RUNTIME_DIRECTORY", "").strip()
        dedicated_dirs: set[Path] = set()
        if default_dedicated_socket is not None:
            dedicated_dirs.add(Path(default_dedicated_socket).parent)
        if runtime_dir_env:
            dedicated_dirs.update(Path(p) for p in runtime_dir_env.split(":") if p)
        if manage_existing_dir and sock_dir in dedicated_dirs:
            if gid is not None and hasattr(os, "chown"):
                os.chown(sock_dir, -1, gid)
            try:
                os.chmod(sock_dir, dir_mode)
            except OSError:
                pass

    if st is not None:
        sock_file.unlink()
    return sock_file


def _split_dn_tokens(dn: str) -> list[str]:
    tokens: list[str] = []
    buf: list[str] = []
    in_quote = False
    escaped = False
    for ch in dn:
        if escaped:
            buf.append("\\")
            buf.append(ch)
            escaped = False
            continue
        if ch == "\\":
            escaped = True
            continue
        if ch == '"':
            in_quote = not in_quote
            buf.append(ch)
            continue
        if not in_quote and ch in (",", "/", ";", "+"):
            tok = "".join(buf).strip()
            if tok:
                tokens.append(tok)
            buf.clear()
            continue
        buf.append(ch)
    if escaped:
        buf.append("\\")
    tok = "".join(buf).strip()
    if tok:
        tokens.append(tok)
    return tokens


def _unescape_dn_value(raw_val: str) -> str:
    val = raw_val.strip()
    if len(val) >= 2 and val.startswith('"') and val.endswith('"'):
        val = val[1:-1].strip()
    out: list[str] = []
    idx = 0
    n = len(val)
    while idx < n:
        ch = val[idx]
        if ch == "\\" and idx + 1 < n:
            nxt = val[idx + 1]
            if idx + 2 < n and nxt in "0123456789abcdefABCDEF" and val[idx + 2] in "0123456789abcdefABCDEF":
                byte_val = int(val[idx + 1 : idx + 3], 16)
                if 0x20 <= byte_val < 0x7F:
                    out.append(chr(byte_val))
                    idx += 3
                    continue
            out.append(nxt)
            idx += 2
            continue
        out.append(ch)
        idx += 1
    return "".join(out).strip()


def is_authorized_admin_dn(
    dn: str,
    user_id: str,
    admin_users: set[str] | None = None,
) -> bool:
    uid_num = user_id[1:] if user_id.startswith("u") else user_id
    if not uid_num:
        return False
    norm_user = user_id if user_id.startswith("u") else f"u{uid_num}"
    if admin_users is not None and not account_in_admin_users(norm_user, admin_users):
        return False
    cns: list[str] = []
    for tok in _split_dn_tokens(dn):
        if "=" not in tok:
            continue
        raw_k, raw_v = tok.split("=", 1)
        attr = raw_k.strip().upper()
        val = _unescape_dn_value(raw_v)
        if attr in ("OU", "ROLE"):
            if val.lower() in NON_ADMIN_ROLES:
                return False
        elif attr == "CN":
            cns.append(val)
    if not cns:
        return False
    valid_exact = {
        norm_user,
        uid_num,
        f"nas.{uid_num}",
        f"nas.{norm_user}",
        f"admin.{uid_num}",
        f"admin.{norm_user}",
    }
    valid_prefixes = (
        f"nas.{uid_num}.",
        f"nas.{norm_user}.",
        f"admin.{uid_num}.",
        f"admin.{norm_user}.",
    )
    return all(cn in valid_exact or cn.startswith(valid_prefixes) for cn in cns)


@contextlib.contextmanager
def sigterm_shutdown_context() -> Iterator[tuple[threading.Event, Callable[[Any | None], None], list[bool]]]:
    """Install a main-thread-only SIGTERM handler that wakes `serve_forever()` cleanly."""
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
                threading.Thread(
                    target=srv_obj.shutdown,
                    name="sigterm-shutdown",
                    daemon=True,
                ).start()

        prev_handler = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGTERM, _on_sigterm)
        installed = True
    try:
        yield stop_requested, _register, dispatched_box
    finally:
        active_box[0] = None
        if installed:
            signal.signal(signal.SIGTERM, prev_handler)


def reject_overloaded_http_request(server: socketserver.BaseServer, request: Any) -> None:
    """Reject excess concurrent HTTP connections with 503 without spawning a new thread (0-swap RAM guard)."""
    body = (
        b'{"ok":false,"errorCode":"SERVER_BUSY",'
        b'"error":"\xe5\xb9\xb6\xe5\x8f\x91\xe8\xaf\xb7\xe6\xb1\x82\xe6\x95\xb0\xe5\xb7\xb2\xe8\xbe\xbe\xe7\xa1\xac\xe4\xbb\xb6\xe4\xbf\x9d\xe6\x8a\xa4\xe4\xb8\x8a\xe9\x99\x90\xef\xbc\x8c\xe8\xaf\xb7\xe7\xa8\x8d\xe5\x90\x8e\xe9\x87\x8d\xe8\xaf\x95"}\n'
    )
    resp = (
        b"HTTP/1.1 503 Service Unavailable\r\n"
        b"Content-Type: application/json; charset=utf-8\r\n"
        + f"Content-Length: {len(body)}\r\n".encode("ascii")
        + b"Cache-Control: no-store\r\n"
        b"Retry-After: 2\r\n"
        b"Connection: close\r\n\r\n"
        + body
    )
    try:
        request.settimeout(2.0)
        request.sendall(resp)
    except OSError:
        pass
    finally:
        server.shutdown_request(request)


class ZeroTrustPluginHTTPServer(ThreadingHTTPServer):
    """Reusable HTTP/Unix-socket server with per-plugin isolated sessions, CSRF, and health_only gate."""

    daemon_threads = True
    # Avoid Linux listen(5) accept-queue overflows under concurrent HTTP/Unix-socket bursts.
    request_queue_size = 64
    DEFAULT_MAX_CONCURRENT_REQUESTS = 16
    DEFAULT_REQUEST_TIMEOUT_SEC = 30.0

    def __init__(
        self,
        address: tuple[str, int] | str | Path,
        handler_cls: type[ZeroTrustPluginRequestHandler],
        *,
        plugin_id: str,
        ui_key: str,
        cookie_name: str,
        session_header_name: str,
        state_dir: Path,
        ui_dir: Path | None = None,
        user_id: str = "u10001",
        admin_users: set[str] | None = None,
        dev: bool = False,
        trusted_proxy: bool | None = None,
        proxy_token: str | None = None,
        cgi_proxy_token: str | None = None,
        socket_group: str | int | None = None,
        require_account_header: bool = False,
        health_only: bool = False,
        health_paths: tuple[str, ...] = ("/healthz",),
        default_dedicated_socket: str | Path | None = None,
        session_ttl_sec: int = 30 * 24 * 60 * 60,
        max_concurrent_requests: int = DEFAULT_MAX_CONCURRENT_REQUESTS,
        request_timeout_sec: float = DEFAULT_REQUEST_TIMEOUT_SEC,
        slot_acquire_timeout_sec: float = 2.0,
        update_readiness_provider: Callable[[], Any] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.plugin_id = plugin_id
        self.ui_key = ui_key
        self.cookie_name = cookie_name
        self.session_header_name = session_header_name
        self.state_dir = Path(state_dir) if health_only else ensure_private_dir(state_dir, mode=0o700)
        self.ui_dir = ui_dir
        raw_uid = (user_id or "u10001").strip() or "u10001"
        self.user_id = raw_uid if raw_uid.startswith("u") else f"u{raw_uid}"
        self.uid_num = self.user_id[1:] if self.user_id.startswith("u") else self.user_id
        self.admin_users = normalize_admin_users(admin_users, self.user_id)
        self.dev = dev
        self.proxy_token = proxy_token
        self.cgi_proxy_token = cgi_proxy_token
        self.socket_group = socket_group
        self.require_account_header = require_account_header
        self.health_only = health_only
        log_mod = None if health_only else _get_log_utils()
        self.logger: logging.Logger | None = (
            None
            if health_only
            else (
                logger
                if logger is not None
                else (log_mod.configure_service_logger(self.plugin_id) if log_mod is not None else None)
            )
        )
        self.health_paths = health_paths
        self.default_dedicated_socket = default_dedicated_socket
        self.session_ttl_sec = session_ttl_sec
        self.max_concurrent_requests = max(1, int(max_concurrent_requests))
        self.request_timeout_sec = max(1.0, float(request_timeout_sec))
        self.slot_acquire_timeout_sec = max(0.05, float(slot_acquire_timeout_sec))
        self._request_slots = threading.BoundedSemaphore(self.max_concurrent_requests)
        self._update_readiness_provider = None if health_only else update_readiness_provider
        self._user_activity_lock = threading.Lock()
        self._last_user_activity_at: float | None = None
        self._bound_unix_socket = False
        self._bound_socket_identity: tuple[int, int] | None = None
        self.static_asset_cache = _get_http_delivery().StaticAssetCache()
        self._route_re = re.compile(
            r"^(?P<prefix>/plugin/(?P<user>[^/]+)/" + re.escape(self.ui_key) + r")(?P<subpath>/.*)?$"
        )

        if health_only:
            self.secret_key = b""
            self.revocations = _PluginSessionRevocations(max_entries=0, backing_file=None)
        else:
            self.secret_key = _load_or_create_session_key(self.state_dir / "session.key", self.plugin_id)
            self.revocations = _PluginSessionRevocations(
                max_entries=512,
                backing_file=self.state_dir / "revoked-sessions.json",
            )

        if isinstance(address, (str, Path)):
            if not hasattr(socket, "AF_UNIX"):
                raise RuntimeError("AF_UNIX sockets are not supported on this platform")
            self.is_unix_socket = True
            self.socket_path: Path | None = Path(address)
            self.address_family = getattr(socket, "AF_UNIX")
            self.trusted_proxy = True if trusted_proxy is None else bool(trusted_proxy)
            bind_addr: Any = str(self.socket_path)
        else:
            self.is_unix_socket = False
            self.socket_path = None
            self.trusted_proxy = (
                (bool(dev) or bool(proxy_token))
                if trusted_proxy is None
                else bool(trusted_proxy)
            )
            bind_addr = address
        super().__init__(bind_addr, handler_cls)

    def server_bind(self) -> None:
        if self.is_unix_socket and self.socket_path is not None:
            gid = resolve_socket_gid(self.socket_group)
            prepare_unix_socket_path(
                self.socket_path,
                socket_group=self.socket_group,
                default_dedicated_socket=self.default_dedicated_socket,
            )
            is_private_socket = isinstance(self.socket_group, str) and not self.socket_group.strip()
            sock_mode = 0o600 if is_private_socket else 0o660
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
            if gid is not None and hasattr(os, "chown"):
                os.chown(self.socket_path, -1, gid)
            try:
                os.chmod(self.socket_path, sock_mode)
            except OSError:
                pass
            self.server_name = "localhost"
            self.server_port = 0
        else:
            super().server_bind()

    def record_user_activity(self, timestamp: float | None = None) -> None:
        if self.health_only:
            return
        ts = float(time.time() if timestamp is None else timestamp)
        with self._user_activity_lock:
            self._last_user_activity_at = ts

    @property
    def last_user_activity_at(self) -> float | None:
        with self._user_activity_lock:
            return self._last_user_activity_at

    def update_readiness(self) -> tuple[bool, str]:
        provider = self._update_readiness_provider
        if provider is None:
            return False, ""
        try:
            raw = provider()
        except Exception:
            return True, "插件状态检查异常，暂推迟更新"
        if isinstance(raw, dict):
            defer = bool(raw.get("deferUpdate"))
            reason = str(raw.get("deferReason") or "") if defer else ""
            return defer, reason[:120]
        if isinstance(raw, tuple) and len(raw) >= 2:
            defer = bool(raw[0])
            reason = str(raw[1] or "") if defer else ""
            return defer, reason[:120]
        return bool(raw), ""

    def get_request(self) -> tuple[Any, tuple[str, int]]:
        sock, addr = super().get_request()
        if not isinstance(addr, tuple) or len(addr) < 2:
            addr = ("unix", 0)
        return sock, addr

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._request_slots.acquire(timeout=self.slot_acquire_timeout_sec):
            reject_overloaded_http_request(self, request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._request_slots.release()
            self.shutdown_request(request)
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

    def serve_forever(self, poll_interval: float = 0.5) -> None:
        log_mod = _get_log_utils() if not self.health_only and self.logger is not None else None
        if log_mod is not None and self.logger is not None:
            log_mod.log_event(
                self.logger,
                logging.INFO,
                "service_started",
                plugin=self.plugin_id,
                unix_socket=self.is_unix_socket,
                persist=True,
            )
        try:
            super().serve_forever(poll_interval=poll_interval)
        finally:
            log_mod = _get_log_utils() if not self.health_only and self.logger is not None else None
            if log_mod is not None and self.logger is not None:
                log_mod.log_event(
                    self.logger,
                    logging.INFO,
                    "service_stopped",
                    plugin=self.plugin_id,
                    persist=True,
                )

    def server_close(self) -> None:
        super().server_close()
        if self.socket_path is not None and self._bound_unix_socket:
            try:
                st = os.lstat(self.socket_path)
                if stat.S_ISSOCK(st.st_mode) and (
                    self._bound_socket_identity is None
                    or (int(st.st_dev), int(st.st_ino)) == self._bound_socket_identity
                ):
                    self.socket_path.unlink()
            except OSError:
                pass

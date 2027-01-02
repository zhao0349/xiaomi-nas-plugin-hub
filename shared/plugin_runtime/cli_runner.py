"""Shared ExitStack-based dual Unix/TCP CLI bootstrap runner for first-party plugins."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import signal
import socket
import stat
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any


def normalize_owner_uid(raw_uid: str | None, *, default: str = "u10001") -> str:
    cleaned = (raw_uid or "").strip() or default
    return cleaned if cleaned.startswith("u") else f"u{cleaned}"


def _read_regular_bytes(path: Path, *, max_bytes: int) -> bytes:
    lst = os.lstat(path)
    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
        raise OSError(f"Refusing non-regular file or symlink: {path}")
    if os.name != "nt" and lst.st_nlink != 1:
        raise OSError(f"Refusing hardlinked file: {path}")
    if lst.st_size > max_bytes:
        raise OSError(f"File exceeds {max_bytes} bytes: {path}")
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    fd = os.open(path, flags)
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise OSError(f"File descriptor is not a regular file: {path}")
        if os.name != "nt" and (
            fst.st_nlink != 1 or fst.st_ino != lst.st_ino or fst.st_dev != lst.st_dev
        ):
            raise OSError(f"File changed during open: {path}")
        if fst.st_size > max_bytes:
            raise OSError(f"File exceeds {max_bytes} bytes: {path}")
        chunks: list[bytes] = []
        remaining = max_bytes + 1
        while remaining > 0:
            buf = os.read(fd, min(65536, remaining))
            if not buf:
                break
            chunks.append(buf)
            remaining -= len(buf)
        data = b"".join(chunks)
        if len(data) > max_bytes:
            raise OSError(f"File exceeds {max_bytes} bytes: {path}")
        return data
    finally:
        os.close(fd)


def load_native_access_and_proxy_token(
    *,
    native_access_file: Path | None,
    proxy_token_file: Path | None,
    owner_uid: str,
    optional_native_access: bool = False,
    file_reader: Callable[[Path, int], bytes] | None = None,
) -> tuple[set[str] | None, str | None]:
    """Load owner-verified native access allowlist and optional gateway proxy token."""
    reader = file_reader if file_reader is not None else (lambda p, m: _read_regular_bytes(p, max_bytes=m))
    owner_norm = normalize_owner_uid(owner_uid, default="")
    admin_users: set[str] | None = None
    na_loaded = False
    if native_access_file is not None:
        na_path = Path(native_access_file)
        if not (optional_native_access and not na_path.exists() and not na_path.is_symlink()):
            try:
                access = json.loads(reader(na_path, 65536).decode("utf-8"))
            except Exception as exc:
                raise SystemExit(f"Invalid native access configuration {na_path}: {exc}") from exc
            if not isinstance(access, dict):
                raise SystemExit("Native access configuration must be a JSON object")
            raw_acc_uid = access.get("user_id")
            if not isinstance(raw_acc_uid, str):
                raise SystemExit("Native access configuration does not match service owner")
            acc_uid_raw = raw_acc_uid.strip()
            acc_uid = acc_uid_raw if acc_uid_raw.startswith("u") else f"u{acc_uid_raw}"
            allowed = access.get("allowed_users")
            if (
                not acc_uid_raw
                or acc_uid != owner_norm
                or not isinstance(allowed, list)
                or not allowed
                or not all(isinstance(u, str) for u in allowed)
            ):
                raise SystemExit("Native access configuration does not match service owner")
            admin_users = {u.strip() for u in allowed if u.strip()}
            if not admin_users:
                raise SystemExit("Native access configuration has no valid allowed_users")
            na_loaded = True

    proxy_token: str | None = None
    explicit_token_path = Path(proxy_token_file) if proxy_token_file is not None else None
    candidate_token_path = explicit_token_path
    if candidate_token_path is None and native_access_file is not None and na_loaded:
        candidate_token_path = Path(native_access_file).parent / "gateway-proxy-token"

    if candidate_token_path is not None:
        if explicit_token_path is not None or candidate_token_path.exists() or candidate_token_path.is_symlink():
            try:
                tok = reader(candidate_token_path, 4096).decode("utf-8").strip()
            except Exception as exc:
                raise SystemExit(f"Invalid gateway proxy token file: {candidate_token_path}") from exc
            if len(tok) < 20 or not all(0x20 < ord(ch) < 0x7F for ch in tok):
                raise SystemExit(f"Invalid gateway proxy token file: {candidate_token_path}")
            proxy_token = tok

    return admin_users, proxy_token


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


def resolve_cli_port(
    parser: argparse.ArgumentParser,
    args_port: int | None,
    *,
    default_port: int,
    env_var: str = "PORT",
) -> int:
    """Resolve CLI port from flag, environment variable, or default, and validate 0..65535."""
    port = args_port
    if port is None:
        raw_port = os.environ.get(env_var, "").strip()
        if raw_port:
            try:
                port = int(raw_port)
            except ValueError:
                parser.error(f"Invalid {env_var} environment value: {raw_port!r}")
        else:
            port = default_port
    if not (0 <= int(port) <= 65535):
        parser.error(f"Port out of range (0..65535): {port}")
    return int(port)


def add_common_plugin_cli_args(
    parser: argparse.ArgumentParser,
    *,
    default_socket: str,
    default_state_dir: str,
    default_ui_dir: str,
    default_socket_group: str = "www-data",
    state_dir_env: str = "STATE_DIR",
    user_id_envs: tuple[str, ...] = ("NAS_USER_ID",),
    include_dev: bool = True,
    include_install_state: bool = False,
    install_state_required: bool = False,
    host_choices: list[str] | None = None,
    default_port: int | None = None,
) -> tuple[str, str]:
    """Register standard plugin HTTP/Unix CLI flags and return (raw_native_access_env, raw_proxy_token_env)."""
    host_kwargs: dict[str, Any] = {"default": os.environ.get("HOST", "").strip() or "127.0.0.1"}
    if host_choices is not None:
        host_kwargs = {"default": host_choices[0], "choices": host_choices}
    parser.add_argument("--host", **host_kwargs)
    parser.add_argument("--port", type=int, default=default_port)
    parser.add_argument("--unix-socket", default=os.environ.get("UNIX_SOCKET", default_socket).strip())
    parser.add_argument(
        "--socket-group",
        default=os.environ.get("SOCKET_GROUP", "").strip() or default_socket_group,
    )
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=Path(os.environ.get(state_dir_env, "").strip() or default_state_dir),
    )
    parser.add_argument(
        "--ui-dir",
        type=Path,
        default=Path(os.environ.get("STATIC_DIR", "").strip() or default_ui_dir),
    )
    parser.add_argument(
        "--pool-mount",
        type=Path,
        default=Path(os.environ.get("POOL_MOUNT", "").strip() or "/nas/pool0"),
    )
    default_uid = next((os.environ.get(k, "").strip() for k in user_id_envs if os.environ.get(k, "").strip()), "u10001")
    parser.add_argument("--user-id", default=default_uid)
    raw_na = os.environ.get("NATIVE_ACCESS_FILE", "").strip()
    parser.add_argument("--native-access-file", type=Path, default=None)
    raw_pt = os.environ.get("GATEWAY_PROXY_TOKEN_FILE", "").strip()
    parser.add_argument("--proxy-token-file", type=Path, default=Path(raw_pt) if raw_pt else None)
    if include_install_state:
        parser.add_argument("--install-state", type=Path, required=install_state_required)
    if include_dev:
        parser.add_argument("--dev", action="store_true")
    return raw_na, raw_pt


def resolve_native_access_and_proxy_token(
    args: argparse.Namespace,
    *,
    owner_uid: str,
    raw_native_access_env: str = "",
    loader: Callable[..., tuple[set[str] | None, str | None]] = load_native_access_and_proxy_token,
) -> tuple[set[str] | None, str | None]:
    """Resolve effective native access and proxy token paths from parsed CLI args and env."""
    effective_na = (
        args.native_access_file
        if args.native_access_file is not None
        else (Path(raw_native_access_env) if raw_native_access_env else None)
    )
    return loader(
        native_access_file=effective_na,
        proxy_token_file=args.proxy_token_file,
        owner_uid=owner_uid,
        optional_native_access=(args.native_access_file is None and bool(raw_native_access_env)),
    )


def serve_dual_or_single_http_server(
    *,
    use_unix_socket: bool,
    health_thread_name: str,
    build_unix_gateway: Callable[[], Any],
    build_tcp_health: Callable[[], Any],
    build_tcp_single: Callable[[], Any] | None = None,
    before_serve: Callable[[], None] | None = None,
    sigterm_context: Callable[[], Any] = sigterm_shutdown_context,
    extra_cleanup: Callable[[contextlib.ExitStack], None] | None = None,
) -> int:
    """Run Unix-socket gateway + TCP health_only server (or single TCP server) with ExitStack teardown."""
    with sigterm_context() as (stop_requested, register_active_server, dispatched_box), contextlib.ExitStack() as stack:
        if extra_cleanup is not None:
            extra_cleanup(stack)
        stack.callback(register_active_server, None)

        if use_unix_socket and hasattr(socket, "AF_UNIX"):
            unix_srv = build_unix_gateway()
            stack.callback(unix_srv.server_close)
            health_srv = build_tcp_health()
            stack.callback(health_srv.server_close)
            health_thread = threading.Thread(
                target=health_srv.serve_forever,
                name=health_thread_name,
                daemon=True,
            )
            health_thread.start()
            stack.callback(health_thread.join, 2.0)
            stack.callback(health_srv.shutdown)
            if before_serve is not None:
                before_serve()
            register_active_server(unix_srv)
            if not stop_requested.is_set() or dispatched_box[0]:
                try:
                    unix_srv.serve_forever()
                except KeyboardInterrupt:
                    pass
            return 0

        if build_tcp_single is None:
            raise RuntimeError("AF_UNIX sockets are not supported and no single TCP server builder was provided")
        tcp_srv = build_tcp_single()
        stack.callback(tcp_srv.server_close)
        if before_serve is not None:
            before_serve()
        register_active_server(tcp_srv)
        if not stop_requested.is_set() or dispatched_box[0]:
            try:
                tcp_srv.serve_forever()
            except KeyboardInterrupt:
                pass
        return 0

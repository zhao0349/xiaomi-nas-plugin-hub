"""Shared CLI bootstrap and dual-server lifecycle helpers for first-party services.

Design constraints:
- Stdlib-only (plus relative imports from `hub.security`) so standalone `.mihub`
  plugin bundles only need `"hub/service_cli.py"` in `vendorModules`.
- Callers pass their service's `*HTTPServer` class at call time so module-level
  `unittest.mock.patch` targets remain effective.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import socket
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .security import load_native_access_and_proxy_token, sigterm_shutdown_context


@dataclass(frozen=True)
class ServiceCliContext:
    """Validated CLI arguments and loaded security context for a plugin service."""

    args: argparse.Namespace
    owner_uid: str
    admin_users: set[str] | None
    proxy_token: str | None


def build_service_cli_parser(
    *,
    description: str,
    default_unix_socket: str,
    default_state_dir: str,
    default_ui_dir: str,
    state_dir_env: str = "STATE_DIR",
    user_id_envs: tuple[str, ...] = ("NAS_USER_ID",),
    extra_args: Callable[[argparse.ArgumentParser], None] | None = None,
) -> argparse.ArgumentParser:
    """Build an ArgumentParser pre-populated with the 11 core first-party service flags."""
    default_user_id = next(
        (val for env_name in user_id_envs if (val := os.environ.get(env_name, "").strip())),
        "u10001",
    )
    raw_pt = os.environ.get("GATEWAY_PROXY_TOKEN_FILE", "").strip()

    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--host", default=os.environ.get("HOST", "").strip() or "127.0.0.1")
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--unix-socket", default=os.environ.get("UNIX_SOCKET", default_unix_socket).strip())
    parser.add_argument("--socket-group", default=os.environ.get("SOCKET_GROUP", "").strip() or "www-data")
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
    parser.add_argument("--user-id", default=default_user_id)
    parser.add_argument("--native-access-file", type=Path, default=None)
    parser.add_argument("--proxy-token-file", type=Path, default=Path(raw_pt) if raw_pt else None)
    parser.add_argument("--dev", action="store_true")
    if extra_args is not None:
        extra_args(parser)
    return parser


def parse_service_cli_args(
    parser: argparse.ArgumentParser,
    argv: list[str] | None = None,
    *,
    default_port: int,
    port_env: str = "PORT",
) -> ServiceCliContext:
    """Parse CLI args, validate port and socket settings, set umask, and load security tokens."""
    raw_na = os.environ.get("NATIVE_ACCESS_FILE", "").strip()
    args = parser.parse_args(argv)

    if args.port is None:
        raw_port = os.environ.get(port_env, "").strip()
        if raw_port:
            try:
                args.port = int(raw_port)
            except ValueError:
                parser.error(f"Invalid {port_env} environment value: {raw_port!r}")
        else:
            args.port = default_port
    if not (0 <= int(args.port) <= 65535):
        parser.error(f"Port out of range (0..65535): {args.port}")

    args.unix_socket = str(args.unix_socket or "").strip()
    os.umask(0o077)

    raw_uid = (args.user_id or "").strip() or "u10001"
    owner_uid = raw_uid if raw_uid.startswith("u") else f"u{raw_uid}"
    effective_na = (
        args.native_access_file
        if args.native_access_file is not None
        else (Path(raw_na) if raw_na else None)
    )
    admin_users, proxy_token = load_native_access_and_proxy_token(
        native_access_file=effective_na,
        proxy_token_file=args.proxy_token_file,
        owner_uid=owner_uid,
        optional_native_access=(args.native_access_file is None and bool(raw_na)),
    )
    return ServiceCliContext(
        args=args,
        owner_uid=owner_uid,
        admin_users=admin_users,
        proxy_token=proxy_token,
    )


def run_service_servers(
    ctx: ServiceCliContext,
    *,
    backend: Any,
    server_cls: type[Any],
    health_thread_name: str,
    unix_server_kwargs: Mapping[str, Any] | None = None,
    tcp_server_kwargs: Mapping[str, Any] | None = None,
    close_backend: bool = True,
) -> int:
    """Run either the dual Unix-socket + health TCP servers or the single TCP server."""
    args = ctx.args
    with contextlib.ExitStack() as stack:
        if close_backend:
            stack.callback(backend.close)
        stop_requested, register_active_server, dispatched_box = stack.enter_context(
            sigterm_shutdown_context()
        )
        if not args.dev and args.unix_socket and hasattr(socket, "AF_UNIX"):
            unix_srv = server_cls(
                args.unix_socket,
                backend=backend,
                ui_dir=args.ui_dir,
                user_id=ctx.owner_uid,
                admin_users=ctx.admin_users,
                dev=False,
                trusted_proxy=True,
                proxy_token=None,
                cgi_proxy_token=ctx.proxy_token,
                socket_group=args.socket_group,
                require_account_header=bool(ctx.admin_users is not None),
                **(unix_server_kwargs or {}),
            )
            stack.callback(unix_srv.server_close)
            health_srv = server_cls(
                (args.host, args.port),
                backend=backend,
                ui_dir=args.ui_dir,
                user_id=ctx.owner_uid,
                dev=False,
                trusted_proxy=False,
                health_only=True,
            )
            stack.callback(health_srv.server_close)
            health_thread = threading.Thread(
                target=health_srv.serve_forever,
                name=health_thread_name,
                daemon=True,
            )
            health_thread.start()
            stack.callback(health_thread.join, 2.0)
            stack.callback(health_srv.shutdown)
            register_active_server(unix_srv)
            stack.callback(register_active_server, None)
            if not stop_requested.is_set() or dispatched_box[0]:
                try:
                    unix_srv.serve_forever()
                except KeyboardInterrupt:
                    pass
            return 0

        srv = server_cls(
            (args.host, args.port),
            backend=backend,
            ui_dir=args.ui_dir,
            user_id=ctx.owner_uid,
            admin_users=ctx.admin_users,
            dev=args.dev,
            trusted_proxy=bool(args.dev),
            proxy_token=None,
            cgi_proxy_token=None,
            **(tcp_server_kwargs or {}),
        )
        stack.callback(srv.server_close)
        register_active_server(srv)
        stack.callback(register_active_server, None)
        if not stop_requested.is_set() or dispatched_box[0]:
            try:
                srv.serve_forever()
            except KeyboardInterrupt:
                pass
        return 0

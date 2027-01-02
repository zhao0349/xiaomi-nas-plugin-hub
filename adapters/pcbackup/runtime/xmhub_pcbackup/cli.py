"""CLI entrypoint for the PC Backup NAS service (`xmhub_pcbackup`)."""

from __future__ import annotations

import argparse
import os
import socket
import threading
from pathlib import Path

from hub.security import load_native_access_and_proxy_token, sigterm_shutdown_context

from .backend import PcBackupBackend
from .http_server import PcBackupHTTPServer

def _resolve_companion_release_manifest_path(
    cli_path: Path | None,
    env_value: str | None,
    state_dir: Path,
    bundled_manifest: Path | None = None,
) -> Path:
    """Prefer an operator-provisioned manifest to the signed plugin's bundled release."""
    if cli_path is not None:
        return cli_path
    cleaned_env = (env_value or "").strip()
    if cleaned_env:
        return Path(cleaned_env)
    provisioned = state_dir.parent / "companion" / "companion-release.json"
    if bundled_manifest is not None and not provisioned.exists():
        return bundled_manifest
    return provisioned


def run_pcbackup_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Xiaomi NAS First-Party PC Backup Service")
    parser.add_argument("--host", default=os.environ.get("HOST", "").strip() or "127.0.0.1")
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--unix-socket", default=os.environ.get("UNIX_SOCKET", "/run/xiaomi-pcbackup/http.sock").strip())
    parser.add_argument("--socket-group", default=os.environ.get("SOCKET_GROUP", "").strip() or "www-data")
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=Path(os.environ.get("PCBACKUP_DATA", "").strip() or "/data/backup/plugins/pcbackup/state"),
    )
    parser.add_argument(
        "--ui-dir",
        type=Path,
        default=Path(os.environ.get("STATIC_DIR", "").strip() or "/data/plugin/pcbackup/current/ui"),
    )
    parser.add_argument("--pool-mount", type=Path, default=Path(os.environ.get("POOL_MOUNT", "").strip() or "/nas/pool0"))
    parser.add_argument(
        "--user-id",
        default=os.environ.get("PLUG_USER", "").strip() or os.environ.get("NAS_USER_ID", "").strip() or "u10001",
    )
    _raw_na = os.environ.get("NATIVE_ACCESS_FILE", "").strip()
    parser.add_argument("--native-access-file", type=Path, default=None)
    _raw_pt = os.environ.get("GATEWAY_PROXY_TOKEN_FILE", "").strip()
    parser.add_argument("--proxy-token-file", type=Path, default=Path(_raw_pt) if _raw_pt else None)
    parser.add_argument(
        "--companion-release-manifest",
        type=Path,
        default=None,
        help="Path to signed companion-release.json manifest",
    )
    parser.add_argument("--dev", action="store_true")
    args = parser.parse_args(argv)
    if args.port is None:
        raw_port = os.environ.get("PLUG_PORT", "").strip()
        if raw_port:
            try:
                args.port = int(raw_port)
            except ValueError:
                parser.error(f"Invalid PLUG_PORT environment value: {raw_port!r}")
        else:
            args.port = 9303
    if not (0 <= int(args.port) <= 65535):
        parser.error(f"Port out of range (0..65535): {args.port}")
    args.unix_socket = str(args.unix_socket or "").strip()
    os.umask(0o077)

    raw_uid = (args.user_id or "").strip() or "u10001"
    owner_uid = raw_uid if raw_uid.startswith("u") else f"u{raw_uid}"
    effective_na = args.native_access_file if args.native_access_file is not None else (Path(_raw_na) if _raw_na else None)
    effective_release_manifest = _resolve_companion_release_manifest_path(
        args.companion_release_manifest,
        os.environ.get("COMPANION_RELEASE_MANIFEST"),
        args.state_dir,
        args.ui_dir.parent / "companion-release.json",
    )
    admin_users, proxy_token = load_native_access_and_proxy_token(
        native_access_file=effective_na,
        proxy_token_file=args.proxy_token_file,
        owner_uid=owner_uid,
        optional_native_access=(args.native_access_file is None and bool(_raw_na)),
    )

    backend = PcBackupBackend(
        state_dir=args.state_dir,
        pool_mount=args.pool_mount,
        owner_id=owner_uid,
        require_pool_ready=True,
        require_pool_mount=not args.dev,
    )

    with sigterm_shutdown_context() as (stop_requested, register_active_server, dispatched_box):
        if not args.dev and args.unix_socket and hasattr(socket, "AF_UNIX"):
            unix_srv: PcBackupHTTPServer | None = None
            health_srv: PcBackupHTTPServer | None = None
            health_thread: threading.Thread | None = None
            health_started = False
            try:
                unix_srv = PcBackupHTTPServer(
                    args.unix_socket,
                    backend=backend,
                    ui_dir=args.ui_dir,
                    user_id=owner_uid,
                    admin_users=admin_users,
                    dev=False,
                    trusted_proxy=True,
                    proxy_token=None,
                    cgi_proxy_token=proxy_token,
                    socket_group=args.socket_group,
                    require_account_header=bool(admin_users is not None),
                    companion_release_manifest_path=effective_release_manifest,
                )
                health_srv = PcBackupHTTPServer(
                    (args.host, args.port),
                    backend=backend,
                    ui_dir=args.ui_dir,
                    user_id=owner_uid,
                    dev=False,
                    trusted_proxy=False,
                    health_only=True,
                )
                health_thread = threading.Thread(
                    target=health_srv.serve_forever,
                    name="pcbackup-health",
                    daemon=True,
                )
                health_thread.start()
                health_started = True
                register_active_server(unix_srv)
                if not stop_requested.is_set() or dispatched_box[0]:
                    try:
                        unix_srv.serve_forever()
                    except KeyboardInterrupt:
                        pass
            finally:
                register_active_server(None)
                try:
                    if unix_srv is not None:
                        unix_srv.server_close()
                finally:
                    try:
                        if health_started and health_srv is not None:
                            health_srv.shutdown()
                    finally:
                        try:
                            if health_started and health_thread is not None:
                                health_thread.join(timeout=2.0)
                        finally:
                            if health_srv is not None:
                                health_srv.server_close()
            return 0

        srv: PcBackupHTTPServer | None = None
        try:
            srv = PcBackupHTTPServer(
                (args.host, args.port),
                backend=backend,
                ui_dir=args.ui_dir,
                user_id=owner_uid,
                admin_users=admin_users,
                dev=args.dev,
                trusted_proxy=bool(args.dev),
                proxy_token=None,
                cgi_proxy_token=None,
                companion_release_manifest_path=effective_release_manifest,
            )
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

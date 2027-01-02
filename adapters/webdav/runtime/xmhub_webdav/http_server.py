"""Zero-trust HTTP server, request handler, and CLI entrypoint for WebDAV File Bridge."""

from __future__ import annotations

import argparse
import os
import socket
import threading
import urllib.parse
from http import HTTPStatus
from pathlib import Path
from typing import Any

from hub.security import (
    SecurityBoundaryError,
    ZeroTrustPluginHTTPServer,
    ZeroTrustPluginRequestHandler,
    load_native_access_and_proxy_token,
    sigterm_shutdown_context,
)

from .task_executor import WebdavBackend


class WebdavHTTPServer(ZeroTrustPluginHTTPServer):
    def __init__(
        self,
        address: tuple[str, int] | str | Path,
        *,
        backend: WebdavBackend,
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
        default_dedicated_socket: str | Path | None = "/run/xiaomi-webdav/http.sock",
    ) -> None:
        self.backend = backend
        super().__init__(
            address,
            WebdavRequestHandler,
            plugin_id="webdav",
            ui_key="webdav",
            cookie_name="xiaomi_webdav_session",
            session_header_name="X-Webdav-Session",
            state_dir=backend.state_dir,
            ui_dir=ui_dir,
            user_id=user_id,
            admin_users=admin_users,
            dev=dev,
            trusted_proxy=trusted_proxy,
            proxy_token=proxy_token,
            cgi_proxy_token=cgi_proxy_token,
            socket_group=socket_group,
            require_account_header=require_account_header,
            health_only=health_only,
            health_paths=("/healthz",),
            default_dedicated_socket=default_dedicated_socket,
            update_readiness_provider=(None if health_only else backend.update_readiness),
        )

    def server_close(self) -> None:
        try:
            super().server_close()
        finally:
            if not self.health_only:
                self.backend.close()


class WebdavRequestHandler(ZeroTrustPluginRequestHandler):
    @property
    def wd_server(self) -> WebdavHTTPServer:
        return self.server  # type: ignore[return-value]

    @staticmethod
    def _opt_str(body: dict[str, Any], key: str, *, default: str = "") -> str:
        if key not in body or body[key] is None:
            return default
        val = body[key]
        if not isinstance(val, str):
            raise SecurityBoundaryError("INVALID_FIELD_TYPE", f"字段 {key} 必须为字符串", int(HTTPStatus.BAD_REQUEST))
        return val

    def handle_api_get(self, base_prefix: str, sub_path: str, query: str) -> None:
        params = urllib.parse.parse_qs(query)
        if sub_path in ("/api/share", "/api/remote"):
            if not self._require_auth(mutate=False):
                return
            backend = self.wd_server.backend
            if sub_path == "/api/share":
                self._send_json(HTTPStatus.OK, {"ok": True, "share": backend.share.status()})
            else:
                self._send_json(HTTPStatus.OK, {"ok": True, "remote": backend.remote.status()})
            return
        if sub_path == "/api/status":
            if not self._require_auth(mutate=False):
                return
            self._send_json(HTTPStatus.OK, self.wd_server.backend.get_status())
            return
        if sub_path == "/api/connections":
            if not self._require_auth(mutate=False):
                return
            self._send_json(HTTPStatus.OK, {"ok": True, "connections": self.wd_server.backend.list_connections()})
            return
        if sub_path == "/api/tasks":
            if not self._require_auth(mutate=False):
                return
            self._send_json(HTTPStatus.OK, {"ok": True, "tasks": self.wd_server.backend.list_tasks()})
            return
        if sub_path == "/api/entries":
            if not self._require_auth(mutate=False):
                return
            entries = self.wd_server.backend.list_remote_entries(
                connection_id=params.get("connectionId", [""])[0], parent_path=params.get("parent", ["/"])[0],
            )
            self._send_json(HTTPStatus.OK, {"ok": True, "entries": entries})
            return
        if sub_path == "/api/directories":
            if not self._require_auth(mutate=False):
                return
            target = params.get("target", ["nas"])[0]
            if target not in ("nas", "remote"):
                raise SecurityBoundaryError("INVALID_TARGET", "目录查询 target 仅支持 nas 或 remote", int(HTTPStatus.BAD_REQUEST))
            if target == "remote":
                cid = params.get("connectionId", [""])[0]
                parent = params.get("parent", ["/"])[0]
                dirs = self.wd_server.backend.list_remote_directories(connection_id=cid, parent_path=parent)
                self._send_json(HTTPStatus.OK, {"ok": True, "target": "remote", "directories": dirs})
                return
            parent_nas = params.get("parent", [""])[0]
            dirs_nas = self.wd_server.backend.sandbox.list_directories(parent_nas)
            self._send_json(HTTPStatus.OK, {"ok": True, "target": "nas", "directories": dirs_nas})
            return
        super().handle_api_get(base_prefix, sub_path, query)

    def handle_api_post(self, base_prefix: str, sub_path: str) -> None:
        if sub_path in ("/api/share/configure", "/api/remote"):
            if not self._require_auth(mutate=True):
                return
            backend = self.wd_server.backend
            if sub_path == "/api/share/configure":
                body = self._read_json_object(max_bytes=65536, allowed_keys={
                    "enabled", "directory", "username", "password", "readOnly", "port",
                    "certificateMode", "certificatePem", "privateKeyPem",
                })
                self._send_json(HTTPStatus.OK, {"ok": True, "share": backend.configure_share(body)})
            else:
                body = self._read_json_object(allowed_keys={
                    "mode", "publicHost", "publicPort", "provider", "family", "zoneId",
                    "serverHost", "serverPort", "token",
                })
                self._send_json(HTTPStatus.OK, {"ok": True, "remote": backend.configure_remote(body)})
            return

        if sub_path == "/api/connections":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                max_bytes=80 * 1024, allowed_keys={"id", "name", "provider", "credential", "url", "username", "password"}
            )
            conn_id_raw = self._opt_str(body, "id").strip() or None
            conn = self.wd_server.backend.upsert_connection(
                connection_id=conn_id_raw,
                name=self._opt_str(body, "name"),
                provider=self._opt_str(body, "provider", default="webdav"),
                credential=self._opt_str(body, "credential"),
                url=self._opt_str(body, "url"),
                username=self._opt_str(body, "username"),
                password=self._opt_str(body, "password"),
            )
            self._send_json(HTTPStatus.OK, {"ok": True, "connection": conn})
            return

        if sub_path == "/api/connections/delete":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(allowed_keys={"id"})
            res = self.wd_server.backend.delete_connection(connection_id=self._opt_str(body, "id"))
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/directories/mkdir":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                allowed_keys={"target", "connectionId", "parentPath", "name"}
            )
            target = self._opt_str(body, "target", default="nas")
            if target not in ("nas", "remote"):
                raise SecurityBoundaryError("INVALID_TARGET", "目录创建 target 仅支持 nas 或 remote", int(HTTPStatus.BAD_REQUEST))
            if target == "remote":
                created_rem = self.wd_server.backend.create_remote_subdirectory(
                    connection_id=self._opt_str(body, "connectionId"),
                    parent_path=self._opt_str(body, "parentPath", default="/"),
                    name=self._opt_str(body, "name"),
                )
                self._send_json(HTTPStatus.OK, {"ok": True, "target": "remote", "path": created_rem})
                return
            parent_nas = self._opt_str(body, "parentPath") or self.wd_server.backend.sandbox.default_logical_root
            created_nas, dirs_nas = self.wd_server.backend.create_nas_subdirectory(
                parent_path=parent_nas,
                name=self._opt_str(body, "name"),
            )
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "target": "nas",
                    "path": created_nas,
                    "directories": dirs_nas,
                },
            )
            return

        if sub_path == "/api/tasks":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                allowed_keys={"name", "direction", "connectionId", "nasPath", "remotePath", "remoteKind", "schedule"}
            )
            task = self.wd_server.backend.create_task(
                name=self._opt_str(body, "name"),
                direction=self._opt_str(body, "direction", default="upload"),
                connection_id=self._opt_str(body, "connectionId"),
                nas_path=self._opt_str(body, "nasPath"),
                remote_path=self._opt_str(body, "remotePath"),
                remote_kind=self._opt_str(body, "remoteKind", default="directory"),
                schedule=self._opt_str(body, "schedule", default="6h"),
            )
            self._send_json(HTTPStatus.OK, {"ok": True, "task": task})
            return

        if sub_path == "/api/tasks/action":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(allowed_keys={"taskId", "action"})
            task_id_val = self._opt_str(body, "taskId")
            action_val = self._opt_str(body, "action")
            res = self.wd_server.backend.run_or_delete_task(
                task_id=task_id_val,
                action=action_val,
            )
            status_code = HTTPStatus.ACCEPTED if res.get("accepted") else HTTPStatus.OK
            self._send_json(status_code, res)
            return

        super().handle_api_post(base_prefix, sub_path)


def run_webdav_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Xiaomi NAS First-Party WebDAV File Bridge")
    parser.add_argument("--host", default=os.environ.get("HOST", "").strip() or "127.0.0.1")
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--unix-socket", default=os.environ.get("UNIX_SOCKET", "/run/xiaomi-webdav/http.sock").strip())
    parser.add_argument("--socket-group", default=os.environ.get("SOCKET_GROUP", "").strip() or "www-data")
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=Path(os.environ.get("STATE_DIR", "").strip() or "/data/backup/plugins/webdav/state"),
    )
    parser.add_argument(
        "--ui-dir",
        type=Path,
        default=Path(os.environ.get("STATIC_DIR", "").strip() or "/data/plugin/webdav/current/ui"),
    )
    parser.add_argument("--pool-mount", type=Path, default=Path(os.environ.get("POOL_MOUNT", "").strip() or "/nas/pool0"))
    parser.add_argument("--user-id", default=os.environ.get("NAS_USER_ID", "").strip() or "u10001")
    parser.add_argument("--rclone-bin", default=os.environ.get("RCLONE_BIN", "").strip() or "/data/plugin/webdav/current/bin/rclone")
    _raw_na = os.environ.get("NATIVE_ACCESS_FILE", "").strip()
    parser.add_argument("--native-access-file", type=Path, default=None)
    _raw_pt = os.environ.get("GATEWAY_PROXY_TOKEN_FILE", "").strip()
    parser.add_argument("--proxy-token-file", type=Path, default=Path(_raw_pt) if _raw_pt else None)
    parser.add_argument("--dev", action="store_true")
    args = parser.parse_args(argv)
    if args.port is None:
        raw_port = os.environ.get("PORT", "").strip()
        if raw_port:
            try:
                args.port = int(raw_port)
            except ValueError:
                parser.error(f"Invalid PORT environment value: {raw_port!r}")
        else:
            args.port = 18120
    if not (0 <= int(args.port) <= 65535):
        parser.error(f"Port out of range (0..65535): {args.port}")
    args.unix_socket = str(args.unix_socket or "").strip()
    os.umask(0o077)

    raw_uid = (args.user_id or "").strip() or "u10001"
    owner_uid = raw_uid if raw_uid.startswith("u") else f"u{raw_uid}"
    effective_na = (
        args.native_access_file
        if args.native_access_file is not None
        else (Path(_raw_na) if _raw_na else None)
    )
    admin_users, proxy_token = load_native_access_and_proxy_token(
        native_access_file=effective_na,
        proxy_token_file=args.proxy_token_file,
        owner_uid=owner_uid,
        optional_native_access=(args.native_access_file is None and bool(_raw_na)),
    )

    backend = WebdavBackend(
        state_dir=args.state_dir,
        pool_mount=args.pool_mount,
        owner_id=owner_uid,
        rclone_bin=args.rclone_bin,
        require_pool_ready=True,
        require_pool_mount=not args.dev,
    )

    try:
        with sigterm_shutdown_context() as (stop_requested, register_active_server, dispatched_box):
            if not args.dev and args.unix_socket and hasattr(socket, "AF_UNIX"):
                unix_srv: WebdavHTTPServer | None = None
                health_srv: WebdavHTTPServer | None = None
                health_thread: threading.Thread | None = None
                health_started = False
                try:
                    unix_srv = WebdavHTTPServer(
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
                    )
                    health_srv = WebdavHTTPServer(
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
                        name="webdav-health",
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

            srv: WebdavHTTPServer | None = None
            try:
                srv = WebdavHTTPServer(
                    (args.host, args.port),
                    backend=backend,
                    ui_dir=args.ui_dir,
                    user_id=owner_uid,
                    admin_users=admin_users,
                    dev=args.dev,
                    trusted_proxy=bool(args.dev),
                    proxy_token=None,
                    cgi_proxy_token=None,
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
    finally:
        backend.close()

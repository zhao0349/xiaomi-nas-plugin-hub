"""Zero-trust HTTP/Unix-socket server mixins and CLI entrypoint for CloudSync."""

from __future__ import annotations

import argparse
import logging
import os
import socket
import threading
import urllib.parse
from http import HTTPStatus
from pathlib import Path
from typing import Any

from .backend import CloudSyncBackend
from .private_io import _open_regular_file_rb
from .security_bridge import (
    SecurityRuntime,
    _cs_log,
    get_security_runtime,
    load_native_access_and_proxy_token,
    make_security_error,
    read_private_json,
    security_error_cls,
    sigterm_shutdown_context,
)

# only at service startup, while the previous plugin may still be restored.
_HUB_DEPLOY_LOCK = Path("/run/lock/xiaomi-plugin-hub-deploy.lock")


def _hub_deploy_in_progress() -> bool:
    if os.name != "posix":
        return False
    import fcntl

    try:
        with _open_regular_file_rb(_HUB_DEPLOY_LOCK) as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except FileNotFoundError:
        return False
    except BlockingIOError:
        return True
    return False



class CloudSyncHTTPServerMixin:
    """Zero-trust HTTP/Unix-socket server for 115sync or aliyundrivesync."""

    def __init__(
        self,
        address: tuple[str, int] | str | Path,
        *,
        backend: CloudSyncBackend,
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
        default_dedicated_socket: str | Path | None = None,
        defer_workers: bool = False,
        install_state: Path | None = None,
    ) -> None:
        self._install_state = install_state
        self.backend = backend
        self._defer_workers = defer_workers
        pid = backend.provider_id
        hdr_name = "X-115sync-Session" if pid == "115sync" else "X-Aliyundrivesync-Session"
        super().__init__(
            address,
            self._request_handler_cls,
            plugin_id=pid,
            ui_key=pid,
            cookie_name=f"xiaomi_{pid}_session",
            session_header_name=hdr_name,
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
            health_paths=("/healthz", "/api/status"),
            default_dedicated_socket=default_dedicated_socket,
            update_readiness_provider=(None if health_only else backend.update_readiness),
        )

    def service_actions(self) -> None:
        super().service_actions()
        # Hub probes health before committing an install. Keep serving the probe,
        # but don't let a due task write a journal that a rollback cannot read.
        if self._defer_workers and not _hub_deploy_in_progress():
            self._defer_workers = False
            if self._install_state is not None:
                # A failed rollback may release the lock without stopping this process.
                # Only a published journal-capable installation may dispatch transfers.
                try:
                    state = read_private_json(self._install_state)
                except (OSError, security_error_cls()):
                    state = None
                manifest = state.get("manifest") if isinstance(state, dict) and state.get("managed") is True else None
                if (not isinstance(manifest, dict) or manifest.get("id") != self.backend.provider_id
                        or manifest.get("dataVersion") != 2):
                    _cs_log(self.backend.provider_id, logging.WARNING, "cloudsync_install_not_published")
                    return
            self.backend.start_background_workers()



class CloudSyncRequestHandlerMixin:
    @property
    def cs_server(self) -> CloudSyncHTTPServer:
        return self.server  # type: ignore[return-value]

    @staticmethod
    def _opt_str(body: dict[str, Any], key: str, *, default: str = "") -> str:
        if key not in body or body[key] is None:
            return default
        val = body[key]
        if not isinstance(val, str):
            raise make_security_error("INVALID_FIELD_TYPE", f"字段 {key} 必须为字符串", int(HTTPStatus.BAD_REQUEST))
        return val

    @staticmethod
    def _req_expected_identity(body: dict[str, Any]) -> tuple[str, int]:
        if "expectedAccountId" not in body or body["expectedAccountId"] is None:
            raise make_security_error(
                "MISSING_EXPECTED_ACCOUNT",
                "请求必须携带目标云盘账号标识 expectedAccountId",
                int(HTTPStatus.BAD_REQUEST),
            )
        raw_acct = body["expectedAccountId"]
        if not isinstance(raw_acct, str):
            raise make_security_error(
                "INVALID_FIELD_TYPE",
                "字段 expectedAccountId 必须为字符串",
                int(HTTPStatus.BAD_REQUEST),
            )
        cleaned_acct = raw_acct.strip()
        if not cleaned_acct:
            raise make_security_error(
                "MISSING_EXPECTED_ACCOUNT",
                "字段 expectedAccountId 不能为空",
                int(HTTPStatus.BAD_REQUEST),
            )
        if "expectedSessionEpoch" not in body or body["expectedSessionEpoch"] is None:
            raise make_security_error(
                "MISSING_EXPECTED_SESSION_EPOCH",
                "请求必须携带目标账号会话序号 expectedSessionEpoch",
                int(HTTPStatus.BAD_REQUEST),
            )
        raw_epoch = body["expectedSessionEpoch"]
        if type(raw_epoch) is not int or raw_epoch < 1:
            raise make_security_error(
                "INVALID_FIELD_TYPE",
                "字段 expectedSessionEpoch 必须为正整数",
                int(HTTPStatus.BAD_REQUEST),
            )
        return cleaned_acct, raw_epoch

    def handle_api_get(self, base_prefix: str, sub_path: str, query: str) -> None:
        if sub_path == "/api/status":
            if not self._require_auth(mutate=False):
                return
            self._send_json(HTTPStatus.OK, self.cs_server.backend.get_status())
            return
        if sub_path == "/api/auth/reconcile":
            if not self._require_auth(mutate=False):
                return
            st = self.cs_server.backend.get_status()
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "reconciliationStatus": st["reconciliationStatus"],
                    "cleanupIncomplete": st["cleanupIncomplete"],
                    "phase": st["phase"],
                    "sessionEpoch": st["sessionEpoch"],
                    "activeAccount": st["activeAccount"],
                },
            )
            return
        if sub_path == "/api/tasks":
            if not self._require_auth(mutate=False):
                return
            st = self.cs_server.backend.get_status()
            self._send_json(HTTPStatus.OK, {"ok": True, "tasks": st["tasks"]})
            return
        if sub_path == "/api/tasks/history":
            if not self._require_auth(mutate=False):
                return
            params = urllib.parse.parse_qs(query)
            task_id_val = params.get("taskId", [""])[0].strip()
            raw_page = params.get("page", ["1"])[0].strip()
            raw_page_size = params.get("pageSize", ["20"])[0].strip()
            status_val = params.get("status", [""])[0].strip()
            try:
                page_num = int(raw_page) if raw_page else 1
                page_size_num = int(raw_page_size) if raw_page_size else 20
            except ValueError as exc:
                raise make_security_error(
                    "INVALID_PAGINATION",
                    "分页参数 page 和 pageSize 必须为整数",
                    int(HTTPStatus.BAD_REQUEST),
                ) from exc
            res = self.cs_server.backend.get_task_history(
                task_id=task_id_val,
                page=page_num,
                page_size=page_size_num,
                status_filter=status_val,
            )
            self._send_json(HTTPStatus.OK, res)
            return
        if sub_path == "/api/directories":
            if not self._require_auth(mutate=False):
                return
            params = urllib.parse.parse_qs(query)
            parent = params.get("parent", [""])[0]
            dirs = self.cs_server.backend.sandbox.list_directories(parent)
            self._send_json(HTTPStatus.OK, {"ok": True, "directories": dirs})
            return
        super().handle_api_get(base_prefix, sub_path, query)

    def _read_optional_empty_json_object(self, *, max_bytes: int = 4096) -> None:
        if self._header_values("Transfer-Encoding"):
            self.close_connection = True
            raise make_security_error(
                "INVALID_CONTENT_LENGTH",
                "不支持分块传输请求体",
                int(HTTPStatus.BAD_REQUEST),
            )
        cl_values = self._header_values("Content-Length")
        if len(cl_values) > 1:
            self.close_connection = True
            raise make_security_error(
                "INVALID_CONTENT_LENGTH",
                "请求长度头重复",
                int(HTTPStatus.BAD_REQUEST),
            )
        if not cl_values:
            return
        raw_cl = cl_values[0].strip()
        if not raw_cl or not raw_cl.isascii() or not raw_cl.isdigit():
            self.close_connection = True
            raise make_security_error(
                "INVALID_CONTENT_LENGTH",
                "请求长度头格式无效",
                int(HTTPStatus.BAD_REQUEST),
            )
        content_len = int(raw_cl)
        if content_len > max_bytes:
            self._drain_small_request_body(max_bytes=65536)
            self.close_connection = True
            raise make_security_error(
                "PAYLOAD_OUT_OF_BOUNDS",
                f"请求体大小不得超过 {max_bytes} 字节",
                int(HTTPStatus.BAD_REQUEST),
            )
        if content_len > 0:
            self._read_json_object(max_bytes=max_bytes, allowed_keys=set())

    def handle_api_post(self, base_prefix: str, sub_path: str) -> None:
        if sub_path == "/api/appid/verify":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(allowed_keys={"appId"})
            res = self.cs_server.backend.verify_and_save_app_id(self._opt_str(body, "appId"))
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/auth/qr/start":
            if not self._require_auth(mutate=True):
                return
            self._read_optional_empty_json_object()
            res = self.cs_server.backend.start_qr_session()
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/auth/qr/poll":
            if not self._require_auth(mutate=True):
                return
            self._read_optional_empty_json_object()
            res = self.cs_server.backend.poll_qr_session()
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/auth/health-check":
            if not self._require_auth(mutate=True):
                return
            self._read_optional_empty_json_object()
            res = self.cs_server.backend.check_connection_health()
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path in ("/api/auth/logout", "/api/auth/unbind"):
            body_preview_wipe = False
            # Authenticate before reading body
            if not self._require_auth(mutate=True):
                return
            if self._header_values("Transfer-Encoding"):
                self.close_connection = True
                raise make_security_error(
                    "INVALID_CONTENT_LENGTH",
                    "不支持分块传输请求体",
                    int(HTTPStatus.BAD_REQUEST),
                )
            cl_values = self._header_values("Content-Length")
            if len(cl_values) > 1:
                self.close_connection = True
                raise make_security_error(
                    "INVALID_CONTENT_LENGTH",
                    "请求长度头重复",
                    int(HTTPStatus.BAD_REQUEST),
                )
            raw_cl = cl_values[0].strip() if cl_values else "0"
            if not raw_cl or not raw_cl.isascii() or not raw_cl.isdigit():
                self.close_connection = True
                raise make_security_error(
                    "INVALID_CONTENT_LENGTH",
                    "请求长度头无效",
                    int(HTTPStatus.BAD_REQUEST),
                )
            content_len = int(raw_cl)
            if content_len == 0:
                raise make_security_error(
                    "MISSING_EXPECTED_ACCOUNT",
                    "请求必须携带目标云盘账号标识 expectedAccountId",
                    int(HTTPStatus.BAD_REQUEST),
                )
            body = self._read_json_object(
                allowed_keys={"wipeLocalData", "actionType", "expectedAccountId", "expectedSessionEpoch"}
            )
            if "wipeLocalData" in body:
                raw_wipe = body["wipeLocalData"]
                if type(raw_wipe) is not bool:
                    raise make_security_error(
                        "INVALID_BOOLEAN",
                        "wipeLocalData 参数必须为严格的 JSON 布尔值 (true/false)",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                body_preview_wipe = raw_wipe
            if "actionType" in body:
                raw_action = body["actionType"]
                if not isinstance(raw_action, str) or raw_action not in ("", "logout", "continue_cleanup"):
                    raise make_security_error(
                        "INVALID_ACTION_TYPE",
                        "actionType 参数无效",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                if raw_action == "continue_cleanup":
                    if "wipeLocalData" in body and body["wipeLocalData"] is False:
                        raise make_security_error(
                            "CONFLICTING_LOGOUT_INTENT",
                            "continue_cleanup 仅可用于继续执行清理并退出，不能与 wipeLocalData=false 同时指定",
                            int(HTTPStatus.BAD_REQUEST),
                        )
                    body_preview_wipe = True
            expected_acct, expected_epoch = self._req_expected_identity(body)
            try:
                res = self.cs_server.backend.logout_active_account(
                    wipe_local_data=body_preview_wipe,
                    expected_account_id=expected_acct,
                    expected_session_epoch=expected_epoch,
                    require_expected_identity=True,
                )
            except security_error_cls() as exc:
                self._send_json(
                    exc.status,
                    {"ok": False, "logoutFailure": exc.code, "errorCode": exc.code, "error": exc.message},
                )
                return
            if res.get("ok") is False:
                self._send_json(HTTPStatus.CONFLICT, res)
                return
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/directories/mkdir":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(allowed_keys={"parentPath", "name"})
            parent = (
                self._opt_str(body, "parentPath")
                or self.cs_server.backend.sandbox.default_logical_root
            )
            created, dirs = self.cs_server.backend.create_nas_subdirectory(
                parent_path=parent,
                name=self._opt_str(body, "name"),
            )
            self._send_json(HTTPStatus.OK, {"ok": True, "path": created, "directories": dirs})
            return

        if sub_path == "/api/tasks":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                allowed_keys={
                    "name",
                    "direction",
                    "nasPath",
                    "cloudPath",
                    "schedule",
                    "filters",
                    "uploadLimitKbps",
                    "downloadLimitKbps",
                    "conflictPolicy",
                    "expectedAccountId",
                    "expectedSessionEpoch",
                }
            )
            expected_acct, expected_epoch = self._req_expected_identity(body)
            task = self.cs_server.backend.create_task(
                name=self._opt_str(body, "name"),
                direction=self._opt_str(body, "direction", default="upload"),
                nas_path=self._opt_str(body, "nasPath"),
                cloud_path=self._opt_str(body, "cloudPath"),
                schedule=self._opt_str(body, "schedule", default="6h"),
                filters=body.get("filters"),
                upload_limit_kbps=body.get("uploadLimitKbps", 0),
                download_limit_kbps=body.get("downloadLimitKbps", 0),
                conflict_policy=body.get("conflictPolicy", "conflict_copy"),
                expected_account_id=expected_acct,
                expected_session_epoch=expected_epoch,
                require_expected_identity=True,
            )
            self._send_json(HTTPStatus.OK, {"ok": True, "task": task})
            return

        if sub_path == "/api/tasks/update":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                allowed_keys={
                    "taskId",
                    "name",
                    "direction",
                    "nasPath",
                    "cloudPath",
                    "schedule",
                    "filters",
                    "uploadLimitKbps",
                    "downloadLimitKbps",
                    "conflictPolicy",
                    "expectedAccountId",
                    "expectedSessionEpoch",
                }
            )
            expected_acct, expected_epoch = self._req_expected_identity(body)
            res = self.cs_server.backend.update_task(
                task_id=self._opt_str(body, "taskId"),
                name=body["name"] if "name" in body else None,
                direction=body["direction"] if "direction" in body else None,
                nas_path=body["nasPath"] if "nasPath" in body else None,
                cloud_path=body["cloudPath"] if "cloudPath" in body else None,
                schedule=body["schedule"] if "schedule" in body else None,
                filters=body["filters"] if "filters" in body else None,
                upload_limit_kbps=body["uploadLimitKbps"] if "uploadLimitKbps" in body else None,
                download_limit_kbps=body["downloadLimitKbps"] if "downloadLimitKbps" in body else None,
                conflict_policy=body["conflictPolicy"] if "conflictPolicy" in body else None,
                expected_account_id=expected_acct,
                expected_session_epoch=expected_epoch,
                require_expected_identity=True,
            )
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/tasks/action":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                allowed_keys={"taskId", "action", "expectedAccountId", "expectedSessionEpoch"}
            )
            task_id_val = self._opt_str(body, "taskId")
            action_val = self._opt_str(body, "action")
            expected_acct, expected_epoch = self._req_expected_identity(body)
            res = self.cs_server.backend.mutate_task(
                task_id=task_id_val,
                action=action_val,
                expected_account_id=expected_acct,
                expected_session_epoch=expected_epoch,
                require_expected_identity=True,
            )
            self._send_json(HTTPStatus.OK, res)
            return

        super().handle_api_post(base_prefix, sub_path)



_HTTP_CLASS_CACHE: dict[tuple[type[Any], type[Any]], tuple[type[Any], type[Any]]] = {}
CloudSyncHTTPServer: type[Any] | None = None
CloudSyncRequestHandler: type[Any] | None = None


def build_cloudsync_http_classes(
    security: SecurityRuntime | None = None,
) -> tuple[type[Any], type[Any]]:
    """Build concrete CloudSync HTTP server & handler classes bound to `security`."""
    rt = security or get_security_runtime()
    key = (rt.ZeroTrustPluginHTTPServer, rt.ZeroTrustPluginRequestHandler)
    cached = _HTTP_CLASS_CACHE.get(key)
    if cached is not None:
        return cached

    class _BoundCloudSyncRequestHandler(CloudSyncRequestHandlerMixin, rt.ZeroTrustPluginRequestHandler):
        pass

    _BoundCloudSyncRequestHandler.__name__ = "CloudSyncRequestHandler"
    _BoundCloudSyncRequestHandler.__qualname__ = "CloudSyncRequestHandler"

    class _BoundCloudSyncHTTPServer(CloudSyncHTTPServerMixin, rt.ZeroTrustPluginHTTPServer):
        _request_handler_cls = _BoundCloudSyncRequestHandler

    _BoundCloudSyncHTTPServer.__name__ = "CloudSyncHTTPServer"
    _BoundCloudSyncHTTPServer.__qualname__ = "CloudSyncHTTPServer"

    pair = (_BoundCloudSyncHTTPServer, _BoundCloudSyncRequestHandler)
    _HTTP_CLASS_CACHE[key] = pair
    return pair


def run_cloudsync_cli(provider_id: str, default_port: int, default_socket: str, argv: list[str] | None = None, *, server_cls: type[Any] | None = None) -> int:
    default_ui_slug = "115-sync" if provider_id == "115sync" else "aliyundrive-sync"
    parser = argparse.ArgumentParser(description=f"Xiaomi NAS First-Party {provider_id} Service")
    parser.add_argument("--host", default=os.environ.get("HOST", "").strip() or "127.0.0.1")
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--unix-socket", default=os.environ.get("UNIX_SOCKET", default_socket).strip())
    parser.add_argument("--socket-group", default=os.environ.get("SOCKET_GROUP", "").strip() or "www-data")
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=Path(os.environ.get("STATE_DIR", "").strip() or f"/data/backup/plugins/{provider_id}/state"),
    )
    parser.add_argument(
        "--ui-dir",
        type=Path,
        default=Path(os.environ.get("STATIC_DIR", "").strip() or f"/data/plugin/{default_ui_slug}/current/ui"),
    )
    parser.add_argument("--pool-mount", type=Path, default=Path(os.environ.get("POOL_MOUNT", "").strip() or "/nas/pool0"))
    parser.add_argument("--user-id", default=os.environ.get("NAS_USER_ID", "").strip() or "u10001")
    _raw_na = os.environ.get("NATIVE_ACCESS_FILE", "").strip()
    parser.add_argument("--native-access-file", type=Path, default=None)
    parser.add_argument("--install-state", type=Path)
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
        else (Path(_raw_na) if _raw_na else None)
    )
    admin_users, proxy_token = load_native_access_and_proxy_token(
        native_access_file=effective_na,
        proxy_token_file=args.proxy_token_file,
        owner_uid=owner_uid,
        optional_native_access=(args.native_access_file is None and bool(_raw_na)),
    )

    defer_workers = not args.dev and (args.install_state is not None or _hub_deploy_in_progress())
    backend = CloudSyncBackend(
        provider_id=provider_id,
        state_dir=args.state_dir,
        pool_mount=args.pool_mount,
        owner_id=owner_uid,
        require_pool_ready=True,
        require_pool_mount=not args.dev,
        start_workers=not defer_workers,
    )

    srv_cls = server_cls or CloudSyncHTTPServer or build_cloudsync_http_classes()[0]
    try:
        with sigterm_shutdown_context() as (stop_requested, register_active_server, dispatched_box):
            if not args.dev and args.unix_socket and hasattr(socket, "AF_UNIX"):
                unix_srv: Any = None
                health_srv: Any = None
                health_thread: threading.Thread | None = None
                health_started = False
                try:
                    unix_srv = srv_cls(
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
                        default_dedicated_socket=default_socket,
                        defer_workers=defer_workers,
                        install_state=args.install_state,
                    )
                    health_srv = srv_cls(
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
                        name=f"{provider_id}-health",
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

            srv: Any = None
            try:
                srv = srv_cls(
                    (args.host, args.port),
                    backend=backend,
                    ui_dir=args.ui_dir,
                    user_id=owner_uid,
                    admin_users=admin_users,
                    dev=args.dev,
                    trusted_proxy=bool(args.dev),
                    proxy_token=None,
                    cgi_proxy_token=None,
                    defer_workers=defer_workers,
                    install_state=args.install_state,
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

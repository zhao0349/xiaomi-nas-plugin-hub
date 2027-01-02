"""HTTP server, request handler, and CLI runner for the downloader family."""

from __future__ import annotations

import argparse
import math
import os
import socket
import threading
import urllib.parse
from collections.abc import Callable
from http import HTTPStatus
from pathlib import Path
from typing import Any

from hub import http_delivery
from shared.plugin_runtime.operations import OperationConflictError
from shared.plugin_runtime.security_io import (
    SecurityBoundaryError,
    load_native_access_and_proxy_token,
    sigterm_shutdown_context,
)
from shared.plugin_runtime.zero_trust_handler import ZeroTrustPluginRequestHandler
from shared.plugin_runtime.zero_trust_server import ZeroTrustPluginHTTPServer

from .backend import DownloadBackend
from .driver_protocol import DownloadEngineDriver, build_default_download_driver
from .validation import (
    DEFAULT_BRIDGE_NAT_STATE_FILE,
    MAX_BATCH_URI_REQUEST_BYTES,
    MAX_TORRENT_REQUEST_BYTES,
    _dl_log_utils,
)

class DownloadHTTPServer(ZeroTrustPluginHTTPServer):
    def __init__(
        self,
        address: tuple[str, int] | str | Path,
        *,
        backend: DownloadBackend,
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
    ) -> None:
        self.backend = backend
        pid = backend.provider_id
        hdr_name = "X-Qbittorrent-Session" if pid == "qbittorrent" else "X-Motrix-Session"
        super().__init__(
            address,
            DownloadRequestHandler,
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
            health_paths=("/healthz",),
            default_dedicated_socket=default_dedicated_socket,
            update_readiness_provider=(None if health_only else backend.update_readiness),
            http_delivery_mod=http_delivery,
            log_utils_mod=_dl_log_utils,
        )


class DownloadRequestHandler(ZeroTrustPluginRequestHandler):
    @property
    def dl_server(self) -> DownloadHTTPServer:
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
        if sub_path in ("/api/status", "/api/tasks"):
            if not self._require_auth(mutate=False):
                return
            flt = params.get("filter", ["all"])[0]
            self._send_json(HTTPStatus.OK, self.dl_server.backend.get_status(task_filter=flt))
            return
        if sub_path == "/api/directories":
            if not self._require_auth(mutate=False):
                return
            parent = params.get("parent", [""])[0]
            self._send_json(
                HTTPStatus.OK,
                {"ok": True, "directories": self.dl_server.backend.sandbox.list_directories(parent)},
            )
            return
        if sub_path == "/api/engine/status":
            if not self._require_auth(mutate=False):
                return
            self._send_json(HTTPStatus.OK, self.dl_server.backend.get_managed_engine_status())
            return
        if sub_path == "/api/engine/operations":
            if not self._require_auth(mutate=False):
                return
            op_id = (params.get("id", [""])[0] or "").strip()
            if op_id:
                self._send_json(HTTPStatus.OK, self.dl_server.backend.get_engine_operation(op_id))
            else:
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "operations": self.dl_server.backend.list_engine_operations()},
                )
            return
        super().handle_api_get(base_prefix, sub_path, query)

    def handle_api_post(self, base_prefix: str, sub_path: str) -> None:
        if sub_path == "/api/limits":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(allowed_keys={"downloadLimitMib", "uploadLimitMib"})
            limits = self.dl_server.backend.update_speed_limits(
                download_limit_mib=body.get("downloadLimitMib"),
                upload_limit_mib=body.get("uploadLimitMib"),
            )
            self._send_json(HTTPStatus.OK, {"ok": True, "speedLimits": limits})
            return

        if sub_path == "/api/limits/schedule":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                allowed_keys={"enabled", "altDownloadLimitMib", "altUploadLimitMib", "windows"}
            )
            res = self.dl_server.backend.update_speed_schedule(
                enabled=body.get("enabled"),
                alt_download_limit_mib=body.get("altDownloadLimitMib"),
                alt_upload_limit_mib=body.get("altUploadLimitMib"),
                windows=body.get("windows"),
            )
            self._send_json(HTTPStatus.OK, {"ok": True, **res})
            return

        if sub_path == "/api/directories/mkdir":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(allowed_keys={"parentPath", "name"})
            parent = self._opt_str(body, "parentPath") or self.dl_server.backend.sandbox.default_logical_root
            created = self.dl_server.backend.sandbox.create_subdirectory(
                parent,
                self._opt_str(body, "name"),
            )
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "path": created,
                    "directories": self.dl_server.backend.sandbox.list_directories(parent),
                },
            )
            return

        if sub_path == "/api/tasks":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(allowed_keys={"sourceUri", "savePath"})
            task = self.dl_server.backend.create_task(
                source_uri=self._opt_str(body, "sourceUri"),
                save_path=self._opt_str(body, "savePath"),
            )
            self._send_json(HTTPStatus.OK, {"ok": True, "task": task})
            return

        if sub_path == "/api/tasks/batch":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                max_bytes=MAX_BATCH_URI_REQUEST_BYTES,
                allowed_keys={"sourceUris", "savePath"},
            )
            res = self.dl_server.backend.create_tasks_batch(
                source_uris=body.get("sourceUris"),  # type: ignore[arg-type]
                save_path=self._opt_str(body, "savePath"),
            )
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/tasks/torrent":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                max_bytes=MAX_TORRENT_REQUEST_BYTES,
                allowed_keys={"torrents", "savePath"},
            )
            res = self.dl_server.backend.create_torrent_tasks(
                torrents=body.get("torrents"),  # type: ignore[arg-type]
                save_path=self._opt_str(body, "savePath"),
            )
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/tasks/bulk-action":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                max_bytes=64 * 1024,
                allowed_keys={"taskIds", "action"},
            )
            res = self.dl_server.backend.bulk_mutate_tasks(
                task_ids=body.get("taskIds"),  # type: ignore[arg-type]
                action=self._opt_str(body, "action"),
            )
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/tasks/action":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                allowed_keys={"taskId", "action", "deleteWithFiles", "expectedCompleted"}
            )
            task_id_val = self._opt_str(body, "taskId")
            action_val = self._opt_str(body, "action")
            del_files = body.get("deleteWithFiles", False)
            if not isinstance(del_files, bool):
                raise SecurityBoundaryError("INVALID_BOOLEAN", "deleteWithFiles 必须为布尔值", int(HTTPStatus.BAD_REQUEST))
            expected = body.get("expectedCompleted", False)
            if not isinstance(expected, bool):
                raise SecurityBoundaryError("INVALID_BOOLEAN", "expectedCompleted 必须为布尔值", int(HTTPStatus.BAD_REQUEST))
            res = self.dl_server.backend.mutate_task(
                task_id=task_id_val,
                action=action_val,
                delete_with_files=del_files,
                expected_completed=expected,
            )
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/tasks/orphans/clear":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(allowed_keys={"deleteTempFiles"})
            del_temp = body.get("deleteTempFiles", False)
            if not isinstance(del_temp, bool):
                raise SecurityBoundaryError(
                    "INVALID_BOOLEAN", "deleteTempFiles 必须为布尔值", int(HTTPStatus.BAD_REQUEST)
                )
            res = self.dl_server.backend.clear_orphan_tasks(delete_temp_files=del_temp)
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/engine/deploy":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                max_bytes=4096,
                allowed_keys={"image", "mirrorPrefix", "waitTimeoutSec"},
            )
            raw_wait = body.get("waitTimeoutSec")
            wait_sec: float | None = None
            if raw_wait is not None:
                if isinstance(raw_wait, bool) or not isinstance(raw_wait, (int, float)) or not math.isfinite(raw_wait) or raw_wait < 0:
                    raise SecurityBoundaryError("INVALID_FIELD_TYPE", "字段 waitTimeoutSec 必须为非负数字", int(HTTPStatus.BAD_REQUEST))
                wait_sec = float(raw_wait)
            try:
                status_code, res = self.dl_server.backend.start_engine_deploy_operation(
                    image_ref=self._opt_str(body, "image"),
                    mirror_prefix=self._opt_str(body, "mirrorPrefix"),
                    wait_timeout_sec=wait_sec,
                )
            except OperationConflictError as exc:
                self._send_json(
                    exc.status,
                    {
                        "ok": False,
                        "errorCode": exc.code,
                        "error": exc.message,
                        **({"activeOperation": exc.active_operation} if exc.active_operation else {}),
                    },
                )
                return
            self._send_json(status_code, res)
            return

        if sub_path == "/api/engine/action":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(max_bytes=2048, allowed_keys={"action"})
            try:
                res = self.dl_server.backend.managed_engine_action(action=self._opt_str(body, "action"))
            except OperationConflictError as exc:
                self._send_json(
                    exc.status,
                    {
                        "ok": False,
                        "errorCode": exc.code,
                        "error": exc.message,
                        **({"activeOperation": exc.active_operation} if exc.active_operation else {}),
                    },
                )
                return
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/engine/uninstall":
            if not self._require_auth(mutate=True):
                return
            self._read_json_object(max_bytes=1024, allowed_keys=set())
            try:
                res = self.dl_server.backend.uninstall_managed_engine()
            except OperationConflictError as exc:
                self._send_json(
                    exc.status,
                    {
                        "ok": False,
                        "errorCode": exc.code,
                        "error": exc.message,
                        **({"activeOperation": exc.active_operation} if exc.active_operation else {}),
                    },
                )
                return
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/engine/bridge-nat":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                max_bytes=2048,
                allowed_keys={"enabled", "confirmNatMutation"},
            )
            enabled_val = body.get("enabled")
            confirm_val = body.get("confirmNatMutation")
            if not isinstance(enabled_val, bool):
                raise SecurityBoundaryError("INVALID_BOOLEAN", "字段 enabled 必须为布尔值", int(HTTPStatus.BAD_REQUEST))
            try:
                res = self.dl_server.backend.set_bridge_nat_enabled(
                    enabled=enabled_val,
                    confirm_nat_mutation=(confirm_val is True),
                )
            except OperationConflictError as exc:
                self._send_json(
                    exc.status,
                    {
                        "ok": False,
                        "errorCode": exc.code,
                        "error": exc.message,
                        **({"activeOperation": exc.active_operation} if exc.active_operation else {}),
                    },
                )
                return
            self._send_json(HTTPStatus.OK, res)
            return

        super().handle_api_post(base_prefix, sub_path)


def run_download_cli(
    provider_id: str,
    default_port: int,
    default_socket: str,
    argv: list[str] | None = None,
    *,
    driver_factory: Callable[..., DownloadEngineDriver] | None = None,
    engine_spec: dict[str, Any] | None = None,
) -> int:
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
        default=Path(os.environ.get("STATIC_DIR", "").strip() or f"/data/plugin/{provider_id}/current/ui"),
    )
    parser.add_argument("--pool-mount", type=Path, default=Path(os.environ.get("POOL_MOUNT", "").strip() or "/nas/pool0"))
    parser.add_argument("--user-id", default=os.environ.get("NAS_USER_ID", "").strip() or "u10001")
    parser.add_argument("--docker-bin", default=os.environ.get("DOCKER_BIN", "").strip() or "/data/docker/docker")
    parser.add_argument(
        "--engine-config-dir",
        type=Path,
        default=Path(os.environ.get("ENGINE_CONFIG_DIR", "").strip() or f"/data/plugin/{provider_id}/engine-config"),
    )
    parser.add_argument(
        "--nat-state-file",
        type=Path,
        default=Path(os.environ.get("BRIDGE_NAT_STATE_FILE", "").strip() or str(DEFAULT_BRIDGE_NAT_STATE_FILE)),
    )
    parser.add_argument(
        "--data-partition-probe",
        type=Path,
        default=Path(os.environ.get("DATA_PARTITION_PROBE", "").strip() or "/data"),
    )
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
            args.port = default_port
    if not (0 <= int(args.port) <= 65535):
        parser.error(f"Port out of range (0..65535): {args.port}")
    args.unix_socket = str(args.unix_socket or "").strip()
    os.umask(0o077)

    raw_uid = (args.user_id or "").strip() or "u10001"
    owner_uid = raw_uid if raw_uid.startswith("u") else f"u{raw_uid}"
    effective_na = args.native_access_file if args.native_access_file is not None else (Path(_raw_na) if _raw_na else None)
    admin_users, proxy_token = load_native_access_and_proxy_token(
        native_access_file=effective_na,
        proxy_token_file=args.proxy_token_file,
        owner_uid=owner_uid,
        optional_native_access=(args.native_access_file is None and bool(_raw_na)),
    )

    if driver_factory is not None:
        driver = driver_factory(
            engine_config_dir=args.engine_config_dir,
            state_dir=args.state_dir,
            host_data_root=args.pool_mount / owner_uid / "data",
        )
    else:
        driver = build_default_download_driver(
            provider_id,
            engine_config_dir=args.engine_config_dir,
            state_dir=args.state_dir,
            host_data_root=args.pool_mount / owner_uid / "data",
        )
    engine_api_url = str(getattr(driver, "api_url", "") or "")
    if engine_api_url:
        try:
            parsed_engine = urllib.parse.urlparse(engine_api_url)
            raw_engine_port = parsed_engine.port
            engine_host = (parsed_engine.hostname or "").lower()
        except ValueError as exc:
            raise SystemExit(
                f"Invalid upstream {provider_id} engine API URL: {engine_api_url}"
            ) from exc
        engine_port = (
            raw_engine_port
            if raw_engine_port is not None
            else (443 if parsed_engine.scheme.lower() == "https" else 80)
        )
        loopback_hosts = {"127.0.0.1", "localhost", "::1", "0.0.0.0", "::"}
        if (
            int(args.port) == int(engine_port)
            and engine_host in loopback_hosts
            and str(args.host).strip().lower() in loopback_hosts
        ):
            raise SystemExit(
                f"Listener port {args.port} collides with upstream {provider_id} engine API ({engine_api_url})"
            )
    backend = DownloadBackend(
        provider_id=provider_id,
        state_dir=args.state_dir,
        pool_mount=args.pool_mount,
        owner_id=owner_uid,
        driver=driver,
        require_pool_ready=True,
        require_pool_mount=not args.dev,
        start_reconciler=True,
        docker_bin=args.docker_bin,
        engine_config_dir=args.engine_config_dir,
        nat_state_file=args.nat_state_file,
        data_partition_probe_path=args.data_partition_probe,
        engine_spec=engine_spec,
    )

    try:
        with sigterm_shutdown_context() as (stop_requested, register_active_server, dispatched_box):
            if not args.dev and args.unix_socket and hasattr(socket, "AF_UNIX"):
                unix_srv: DownloadHTTPServer | None = None
                health_srv: DownloadHTTPServer | None = None
                health_thread: threading.Thread | None = None
                health_started = False
                try:
                    unix_srv = DownloadHTTPServer(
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
                    )
                    health_srv = DownloadHTTPServer(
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

            srv: DownloadHTTPServer | None = None
            try:
                srv = DownloadHTTPServer(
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

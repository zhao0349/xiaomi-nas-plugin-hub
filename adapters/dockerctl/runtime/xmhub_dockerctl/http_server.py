"""Docker Console HTTP server, request handler, and CLI entrypoint."""

from __future__ import annotations

import math
import socket
import threading
import urllib.parse
from collections.abc import Callable
from hub.security import sigterm_shutdown_context

import argparse
import json
import logging
import os
import sys
from http import HTTPStatus
from pathlib import Path
from typing import Any

from hub.operations import OperationConflictError
from hub.security import (
    SecurityBoundaryError,
    ZeroTrustPluginHTTPServer,
    ZeroTrustPluginRequestHandler,
    load_native_access_and_proxy_token,
)

from .backend import DockerCtlBackend
from .cli_errors import (
    HostPrivilegeConfirmationRequired,
    HostPrivilegeStore,
    _dk_log,
)
from .upgrade_engine import ContainerUpgradeConfirmationRequired


class DockerCtlHTTPServer(ZeroTrustPluginHTTPServer):
    def __init__(
        self,
        address: tuple[str, int] | str | Path,
        *,
        backend: DockerCtlBackend,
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
        default_dedicated_socket: str | Path | None = "/run/xiaomi-dockerctl/http.sock",
    ) -> None:
        self.backend = backend
        super().__init__(
            address,
            DockerCtlRequestHandler,
            plugin_id="dockerctl",
            ui_key="dockerctl",
            cookie_name="xiaomi_dockerctl_session",
            session_header_name="X-Dockerctl-Session",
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
            health_paths=("/healthz", "/api/health"),
            default_dedicated_socket=default_dedicated_socket,
            update_readiness_provider=(None if health_only else backend.update_readiness),
        )

    def server_close(self) -> None:
        try:
            super().server_close()
        finally:
            if not self.health_only:
                self.backend.close()


class DockerCtlRequestHandler(ZeroTrustPluginRequestHandler):
    max_json_body_bytes = 256 * 1024

    @property
    def dk_server(self) -> DockerCtlHTTPServer:
        return self.server  # type: ignore[return-value]

    def handle_api_get(self, base_prefix: str, sub_path: str, query: str) -> None:
        if sub_path == "/api/health":
            self._send_json(HTTPStatus.OK, {"ok": True, "service": "xiaomi-dockerctl"})
            return
        params = urllib.parse.parse_qs(query)
        if sub_path == "/api/overview":
            if not self._require_auth(mutate=False):
                return
            sort_order = params.get("sort", ["pulled_desc"])[0]
            self._send_json(HTTPStatus.OK, self.dk_server.backend.get_overview(image_sort=sort_order))
            return
        if sub_path == "/api/images":
            if not self._require_auth(mutate=False):
                return
            sort_order = params.get("sort", ["pulled_desc"])[0]
            self._send_json(HTTPStatus.OK, {"ok": True, "images": self.dk_server.backend.list_images(sort_order)})
            return
        if sub_path in ("/api/volumes", "/api/networks"):
            if not self._require_auth(mutate=False):
                return
            kind = "volume" if sub_path == "/api/volumes" else "network"
            self._send_json(HTTPStatus.OK, {"ok": True, **self.dk_server.backend.list_storage_topology(kind)})
            return
        if sub_path == "/api/compose/engine":
            if not self._require_auth(mutate=False):
                return
            raw_refresh = (params.get("refresh", [""])[0] or "").strip().lower()
            force_refresh = raw_refresh in ("1", "true", "yes")
            self._send_json(
                HTTPStatus.OK,
                {"ok": True, "composeEngine": self.dk_server.backend.detect_compose_engine(force=force_refresh)},
            )
            return
        if sub_path == "/api/compose/stack":
            if not self._require_auth(mutate=False):
                return
            stack_name = (params.get("name", [""])[0] or "").strip()
            raw_reveal = (params.get("reveal", ["0"])[0] or "0").strip().lower()
            reveal_env = raw_reveal in {"1", "true", "yes"}
            self._send_json(
                HTTPStatus.OK,
                self.dk_server.backend.get_compose_stack(
                    stack_name=stack_name,
                    reveal_env=reveal_env,
                ),
            )
            return
        if sub_path == "/api/host-privilege":
            if not self._require_auth(mutate=False):
                return
            self._send_json(
                HTTPStatus.OK,
                {"ok": True, "hostPrivilege": self.dk_server.backend.get_host_privilege_status()},
            )
            return
        if sub_path == "/api/operations":
            if not self._require_auth(mutate=False):
                return
            op_id = (params.get("id", [""])[0] or "").strip()
            if op_id:
                self._send_json(HTTPStatus.OK, self.dk_server.backend.get_operation(op_id))
            else:
                self._send_json(HTTPStatus.OK, {"ok": True, "operations": self.dk_server.backend.list_operations()})
            return
        if sub_path == "/api/containers/logs":
            if not self._require_auth(mutate=False):
                return
            cid = params.get("id", [""])[0]
            raw_tail = params.get("tail", ["200"])[0] or "200"
            try:
                tail = int(raw_tail)
            except ValueError as exc:
                raise SecurityBoundaryError(
                    "INVALID_TAIL",
                    "tail 参数必须为整数",
                    int(HTTPStatus.BAD_REQUEST),
                ) from exc
            raw_timestamps = (params.get("timestamps", [""])[0] or "").strip()
            if not raw_timestamps:
                timestamps = False
            elif raw_timestamps.startswith("-"):
                raise SecurityBoundaryError(
                    "INVALID_TIMESTAMPS",
                    "timestamps 参数仅允许 0 / 1 / true / false",
                    int(HTTPStatus.BAD_REQUEST),
                )
            elif raw_timestamps.lower() in {"1", "true"}:
                timestamps = True
            elif raw_timestamps.lower() in {"0", "false"}:
                timestamps = False
            else:
                raise SecurityBoundaryError(
                    "INVALID_TIMESTAMPS",
                    "timestamps 参数仅允许 0 / 1 / true / false",
                    int(HTTPStatus.BAD_REQUEST),
                )
            raw_since = (params.get("since", [""])[0] or "").strip()
            since = self.dk_server.backend._container_service._validate_log_since(raw_since) if raw_since else None
            self._send_json(
                HTTPStatus.OK,
                self.dk_server.backend.get_container_logs(
                    container_id=cid,
                    tail=tail,
                    timestamps=timestamps,
                    since=since,
                ),
            )
            return
        super().handle_api_get(base_prefix, sub_path, query)

    @staticmethod
    def _req_str(body: dict[str, Any], key: str, *, default: str | None = None) -> str:
        if key not in body or body[key] is None:
            if default is not None:
                return default
            raise SecurityBoundaryError("INVALID_FIELD_TYPE", f"缺少字符串字段 {key}", int(HTTPStatus.BAD_REQUEST))
        val = body[key]
        if not isinstance(val, str):
            raise SecurityBoundaryError("INVALID_FIELD_TYPE", f"字段 {key} 必须为字符串", int(HTTPStatus.BAD_REQUEST))
        return val

    @staticmethod
    def _opt_nonneg_float(body: dict[str, Any], key: str) -> float | None:
        if key not in body or body[key] is None:
            return None
        val = body[key]
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            try:
                converted = float(val)
            except OverflowError:
                converted = math.inf
            if math.isfinite(converted) and converted >= 0:
                return converted
        raise SecurityBoundaryError("INVALID_FIELD_TYPE", f"字段 {key} 必须为非负数字", int(HTTPStatus.BAD_REQUEST))

    @staticmethod
    def _opt_bool(body: dict[str, Any], key: str, *, default: bool = False) -> bool:
        if key not in body or body[key] is None:
            return default
        val = body[key]
        if not isinstance(val, bool):
            raise SecurityBoundaryError("INVALID_FIELD_TYPE", f"字段 {key} 必须为布尔值", int(HTTPStatus.BAD_REQUEST))
        return val

    def handle_api_post(self, base_prefix: str, sub_path: str) -> None:
        if sub_path == "/api/volumes/create":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(max_bytes=4096, allowed_keys={"name"})
            self._send_json(HTTPStatus.OK, self.dk_server.backend.create_volume(self._req_str(body, "name")))
            return
        if sub_path == "/api/networks/create":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(max_bytes=4096, allowed_keys={"name", "driver", "subnet", "gateway", "internal"})
            result = self.dk_server.backend.create_network(
                name=self._req_str(body, "name"), driver=self._req_str(body, "driver", default="bridge"),
                subnet=self._req_str(body, "subnet", default=""), gateway=self._req_str(body, "gateway", default=""),
                internal=self._opt_bool(body, "internal"),
            )
            self._send_json(HTTPStatus.OK, result)
            return
        if sub_path in ("/api/volumes/remove", "/api/networks/remove"):
            if not self._require_auth(mutate=True):
                return
            kind = "volume" if sub_path == "/api/volumes/remove" else "network"
            body = self._read_json_object(max_bytes=4096, allowed_keys={"name"} if kind == "volume" else {"name", "id"})
            if kind == "network" and len(body) != 1:
                raise SecurityBoundaryError("INVALID_NETWORK_TARGET", "请指定网络名称或完整 ID，两者仅选一项", 400)
            field = "id" if "id" in body else "name"
            self._send_json(HTTPStatus.OK, self.dk_server.backend.remove_resource(kind, field, self._req_str(body, field)))
            return
        if sub_path == "/api/containers/action":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                max_bytes=8192,
                allowed_keys={"id", "ids", "action", "confirmProtectedRestart"},
            )
            raw_targets: list[str] = []
            if "id" in body and body["id"] is not None:
                if not isinstance(body["id"], str):
                    raise SecurityBoundaryError("INVALID_FIELD_TYPE", "字段 id 必须为字符串", int(HTTPStatus.BAD_REQUEST))
                raw_targets.append(body["id"])
            if "ids" in body and body["ids"] is not None:
                if not isinstance(body["ids"], list) or any(not isinstance(x, str) for x in body["ids"]):
                    raise SecurityBoundaryError("INVALID_FIELD_TYPE", "字段 ids 必须为字符串列表", int(HTTPStatus.BAD_REQUEST))
                raw_targets.extend(body["ids"])
            confirm_restart = self._opt_bool(body, "confirmProtectedRestart", default=False)
            res = self.dk_server.backend.container_action(
                targets=raw_targets,
                action=self._req_str(body, "action", default=""),
                confirm_protected_restart=confirm_restart,
            )
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/containers/restart-policy":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(max_bytes=4096, allowed_keys={"id", "restartPolicy"})
            res = self.dk_server.backend.update_restart_policy(
                container_id=self._req_str(body, "id", default=""),
                policy=self._req_str(body, "restartPolicy", default=""),
            )
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/containers/upgrade":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                max_bytes=4096,
                allowed_keys={"id", "targetImage", "confirmHighRiskUpgrade", "forceRecreate", "waitTimeoutSec"},
            )
            wait_sec = self._opt_nonneg_float(body, "waitTimeoutSec")
            confirm_hr = self._opt_bool(body, "confirmHighRiskUpgrade", default=False)
            force_rec = self._opt_bool(body, "forceRecreate", default=False)
            try:
                status_code, res = self.dk_server.backend.start_container_upgrade_operation(
                    container_id=self._req_str(body, "id", default=""),
                    target_image=self._req_str(body, "targetImage", default=""),
                    confirm_high_risk_upgrade=confirm_hr,
                    force_recreate=force_rec,
                    wait_timeout_sec=wait_sec,
                )
            except ContainerUpgradeConfirmationRequired as exc:
                self._send_json(exc.status, exc.to_payload())
                return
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

        if sub_path == "/api/containers/upgrade/recover":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(max_bytes=4096, allowed_keys={"transactionId", "action", "confirmedState"})
            res = self.dk_server.backend.recover_container_upgrade(
                transaction_id=self._req_str(body, "transactionId", default=""),
                action=self._req_str(body, "action", default=""),
                confirmed_state=self._req_str(body, "confirmedState", default=""),
            )
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/images/pull":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(max_bytes=4096, allowed_keys={"image", "waitTimeoutSec"})
            wait_sec = self._opt_nonneg_float(body, "waitTimeoutSec")
            try:
                status_code, res = self.dk_server.backend.start_pull_image_operation(
                    image_ref=self._req_str(body, "image", default=""),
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

        if sub_path == "/api/images/remove":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(max_bytes=4096, allowed_keys={"image"})
            res = self.dk_server.backend.remove_image(image_ref=self._req_str(body, "image", default=""))
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path in ("/api/host-privilege/request/init", "/api/host-privilege/revoke/init"):
            if not self._require_auth(mutate=True):
                return
            self._read_json_object(max_bytes=1024, allowed_keys=set())
            kind = sub_path.split("/")[-2]
            challenge = self.dk_server.backend.host_privilege.init_challenge(kind)
            self.dk_server.backend.invalidate_overview_cache(include_compose_probe=True)
            self._send_json(HTTPStatus.OK, {"ok": True, "challenge": challenge})
            return

        if sub_path == "/api/host-privilege/pending/cancel":
            if not self._require_auth(mutate=True):
                return
            self._read_json_object(max_bytes=1024, allowed_keys=set())
            status = self.dk_server.backend.host_privilege.cancel_pending()
            self.dk_server.backend.invalidate_overview_cache(include_compose_probe=True)
            self._send_json(HTTPStatus.OK, {"ok": True, "hostPrivilege": status})
            return

        if sub_path in (
            "/api/host-privilege/request", "/api/host-privilege/revoke",
            "/api/host-privilege/request/confirm", "/api/host-privilege/request/cancel",
            "/api/host-privilege/revoke/cancel",
        ):
            if not self._require_auth(mutate=True):
                return
            kind, _, action = sub_path.removeprefix("/api/host-privilege/").partition("/")
            keys = {"challengeId", "nonce", "issuedAtMs"}
            if action == "confirm":
                keys.add("confirmed")
            body = self._read_json_object(max_bytes=1024, allowed_keys=keys)
            result = self.dk_server.backend.host_privilege.respond_to_challenge(kind, action or "submit", body)
            self.dk_server.backend.invalidate_overview_cache(include_compose_probe=True)
            hp_state = result.get("hostPrivilege", {}).get("state") if isinstance(result.get("hostPrivilege"), dict) else None
            _dk_log(logging.INFO, "host_privilege_changed", source="web", action=f"{kind}/{action or 'submit'}", state=hp_state, persist=True)
            self._send_json(HTTPStatus.OK, {"ok": True, **result})
            return

        if sub_path == "/api/compose/up":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                allowed_keys={"stackName", "yaml", "env", "waitTimeoutSec", "confirmHostPrivilege"},
            )
            wait_sec = self._opt_nonneg_float(body, "waitTimeoutSec")
            confirm_hp = self._opt_bool(body, "confirmHostPrivilege", default=False)
            raw_env = body.get("env") if "env" in body else None
            try:
                status_code, res = self.dk_server.backend.start_compose_deploy_operation(
                    stack_name=self._req_str(body, "stackName", default=""),
                    yaml_text=self._req_str(body, "yaml", default=""),
                    env_vars=raw_env,
                    confirm_host_privilege=confirm_hp,
                    wait_timeout_sec=wait_sec,
                )
            except HostPrivilegeConfirmationRequired as exc:
                self._send_json(exc.status, exc.to_payload())
                return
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

        if sub_path == "/api/compose/action":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                max_bytes=4096,
                allowed_keys={"stackName", "action"},
            )
            res = self.dk_server.backend.compose_stack_action(
                stack_name=self._req_str(body, "stackName", default=""),
                action=self._req_str(body, "action", default=""),
            )
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/compose/pull":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                max_bytes=4096,
                allowed_keys={"stackName", "waitTimeoutSec", "confirmHostPrivilege"},
            )
            wait_sec = self._opt_nonneg_float(body, "waitTimeoutSec")
            confirm_hp = self._opt_bool(body, "confirmHostPrivilege", default=False)
            try:
                status_code, res = self.dk_server.backend.start_compose_pull_operation(
                    stack_name=self._req_str(body, "stackName", default=""),
                    confirm_host_privilege=confirm_hp,
                    wait_timeout_sec=wait_sec,
                )
            except HostPrivilegeConfirmationRequired as exc:
                self._send_json(exc.status, exc.to_payload())
                return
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

        if sub_path == "/api/compose/down":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                max_bytes=4096,
                allowed_keys={"stackName", "removeConfig", "waitTimeoutSec"},
            )
            wait_sec = self._opt_nonneg_float(body, "waitTimeoutSec")
            remove_cfg = self._opt_bool(body, "removeConfig", default=False)
            try:
                status_code, res = self.dk_server.backend.start_compose_down_operation(
                    stack_name=self._req_str(body, "stackName", default=""),
                    remove_config=remove_cfg,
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

        if sub_path == "/api/compose/engine/install":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                max_bytes=8192,
                allowed_keys={
                    "sourceMode",
                    "url",
                    "sha256",
                    "confirmedSha256",
                    "waitTimeoutSec",
                    "confirmHostPrivilege",
                },
            )
            wait_sec = self._opt_nonneg_float(body, "waitTimeoutSec")
            confirm_hp = self._opt_bool(body, "confirmHostPrivilege", default=False)
            try:
                status_code, res = self.dk_server.backend.start_compose_engine_install_operation(
                    source_mode=self._req_str(body, "sourceMode", default="official"),
                    custom_url=self._req_str(body, "url", default=""),
                    expected_sha256=self._req_str(body, "sha256", default=""),
                    confirm_host_privilege=confirm_hp,
                    confirmed_sha256=self._req_str(body, "confirmedSha256", default=""),
                    wait_timeout_sec=wait_sec,
                )
            except HostPrivilegeConfirmationRequired as exc:
                self._send_json(exc.status, exc.to_payload())
                return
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

        if sub_path == "/api/compose/engine/uninstall":
            if not self._require_auth(mutate=True):
                return
            self._read_json_object(max_bytes=1024, allowed_keys=set())
            try:
                res = self.dk_server.backend.uninstall_compose_engine()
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


def _run_host_privilege_cli(
    argv: list[str],
    *,
    euid_getter: Callable[[], int] | None = None,
) -> int:
    default_state_dir = Path(
        os.environ.get("STATE_DIR", "").strip() or "/data/backup/plugins/dockerctl/state"
    )
    state_parent = argparse.ArgumentParser(add_help=False)
    state_parent.add_argument("--state-dir", type=Path, default=argparse.SUPPRESS)

    parser = argparse.ArgumentParser(
        prog="dockerctl host-privilege",
        description="Out-of-band root SSH authorization CLI for dockerctl host-privilege mode",
        parents=[state_parent],
    )
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("status", parents=[state_parent], help="Show live host-privilege status JSON")
    sub.add_parser("request", parents=[state_parent], help="Request a 10-minute code for SSH approval (root only)")
    p_app = sub.add_parser("approve", parents=[state_parent], help="Approve pending request (root only)")
    p_app.add_argument("--code", required=True, help="Code from the pending web or SSH request")
    p_app.add_argument("--ttl-hours", type=float, default=None, help="Optional expiry hours")
    sub.add_parser("revoke", parents=[state_parent], help="Revoke host-privilege back to DISABLED (root only)")

    args = parser.parse_args(argv)
    state_dir = getattr(args, "state_dir", default_state_dir)
    os.umask(0o077)
    store = HostPrivilegeStore(state_dir, euid_getter=euid_getter)
    try:
        if args.action == "status":
            status = store.get_status()
        elif args.action == "request":
            status = store.request_cli()
        elif args.action == "approve":
            status = store.approve_cli(args.code, ttl_hours=args.ttl_hours)
            _dk_log(logging.INFO, "host_privilege_changed", source="cli", action="approve", state=status.get("state"), persist=True)
        else:
            status = store.revoke_cli()
            _dk_log(logging.INFO, "host_privilege_changed", source="cli", action="revoke", state=status.get("state"), persist=True)
    except SecurityBoundaryError as exc:
        sys.stderr.write(
            json.dumps(
                {"ok": False, "errorCode": exc.code, "error": exc.message},
                ensure_ascii=False,
            )
            + "\n"
        )
        return 1
    sys.stdout.write(
        json.dumps({"ok": True, "hostPrivilege": status}, ensure_ascii=False, indent=2) + "\n"
    )
    return 0


def run_dockerctl_cli(
    argv: list[str] | None = None,
    *,
    _euid_getter: Callable[[], int] | None = None,
) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] == "host-privilege":
        return _run_host_privilege_cli(raw_argv[1:], euid_getter=_euid_getter)

    parser = argparse.ArgumentParser(description="Xiaomi NAS First-Party Docker Console")
    parser.add_argument("--host", default=os.environ.get("HOST", "").strip() or "127.0.0.1")
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--unix-socket", default=os.environ.get("UNIX_SOCKET", "/run/xiaomi-dockerctl/http.sock").strip())
    parser.add_argument("--socket-group", default=os.environ.get("SOCKET_GROUP", "").strip() or "www-data")
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=Path(os.environ.get("STATE_DIR", "").strip() or "/data/backup/plugins/dockerctl/state"),
    )
    parser.add_argument(
        "--compose-dir",
        type=Path,
        default=Path(os.environ.get("COMPOSE_DIR", "").strip() or "/data/backup/plugins/dockerctl/compose"),
    )
    parser.add_argument(
        "--compose-bin-dir",
        type=Path,
        default=Path(os.environ.get("COMPOSE_BIN_DIR", "").strip() or "/data/plugin/dockerctl/bin"),
    )
    parser.add_argument(
        "--ui-dir",
        type=Path,
        default=Path(os.environ.get("STATIC_DIR", "").strip() or "/data/plugin/dockerctl/current/ui"),
    )
    parser.add_argument("--pool-mount", type=Path, default=Path(os.environ.get("POOL_MOUNT", "").strip() or "/nas/pool0"))
    parser.add_argument("--user-id", default=os.environ.get("NAS_USER_ID", "").strip() or "u10001")
    parser.add_argument("--docker-bin", default=os.environ.get("DOCKER_BIN", "").strip() or "/data/docker/docker")
    _raw_na = os.environ.get("NATIVE_ACCESS_FILE", "").strip()
    parser.add_argument("--native-access-file", type=Path, default=None)
    _raw_pt = os.environ.get("GATEWAY_PROXY_TOKEN_FILE", "").strip()
    parser.add_argument("--proxy-token-file", type=Path, default=Path(_raw_pt) if _raw_pt else None)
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
            args.port = 9302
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

    backend = DockerCtlBackend(
        state_dir=args.state_dir,
        compose_dir=args.compose_dir,
        compose_bin_dir=args.compose_bin_dir,
        pool_mount=args.pool_mount,
        owner_id=owner_uid,
        docker_bin=args.docker_bin,
        require_pool_ready=True,
        require_pool_mount=not args.dev,
    )

    try:
        with sigterm_shutdown_context() as (stop_requested, register_active_server, dispatched_box):
            if not args.dev and args.unix_socket and hasattr(socket, "AF_UNIX"):
                unix_srv: DockerCtlHTTPServer | None = None
                health_srv: DockerCtlHTTPServer | None = None
                health_thread: threading.Thread | None = None
                health_started = False
                try:
                    unix_srv = DockerCtlHTTPServer(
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
                    health_srv = DockerCtlHTTPServer(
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
                        name="dockerctl-health",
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

            srv: DockerCtlHTTPServer | None = None
            try:
                srv = DockerCtlHTTPServer(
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

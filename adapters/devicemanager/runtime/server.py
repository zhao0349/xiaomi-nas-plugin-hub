#!/usr/bin/env python3
"""Unified Xiaomi NAS Device Manager backend (merging sysmon + devicemanager).

Provides:
- Shared real-time snapshot sampling (CPU, load, memory, storage, physical network & disk I/O,
  hwmon/thermal multi-sensor temperatures, and hwmon or RP05 fan RPMs) without per-request blocking sleeps.
- Cached slow probes: physical disk SMART health (300s TTL, `-n standby,0` standby protection)
  and all Docker containers merged with running-container resource stats (10s TTL).
- Persistent 24-hour history (60s interval, 1440 points) stored outside `releases/`.
- Independent background UPS monitor with default-off auto-shutdown policy, boot_id + monotonic
  boottime persistence across same-boot service restarts, 300s threshold, and 30s retry throttle.
- Loopback-only HTTP server with same-origin Xiaomi client verification, HMAC session cookie,
  and CSRF protection on policy updates.
"""

from __future__ import annotations


import argparse
import hashlib
import hmac
import json
import logging
import mimetypes
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime
from http import HTTPStatus
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

_dm_resolved = Path(__file__).resolve()
_dm_runtime_dir = str(_dm_resolved.parent)
if _dm_runtime_dir not in sys.path:
    sys.path.insert(0, _dm_runtime_dir)
_dm_candidates = [_dm_resolved.parent / "_vendor"]
if len(_dm_resolved.parents) > 3:
    _dm_candidates.append(_dm_resolved.parents[3])
for _dm_cand in _dm_candidates:
    if (_dm_cand / "hub" / "security.py").is_file() or (_dm_cand / "hub" / "log_utils.py").is_file():
        if str(_dm_cand) not in sys.path:
            sys.path.insert(0, str(_dm_cand))
        break

import alerts
import common
import host_metrics
import probes
import smart_selftest
import telemetry
import ups
from alerts import (  # noqa: F401
    ALERT_COOLDOWN_MAX_SEC, ALERT_COOLDOWN_MIN_SEC, ALERT_DEFAULT_COOLDOWN_SEC,
    ALERT_RECENT_EVENTS_MAX, WEBHOOK_MAX_CONCURRENT, WEBHOOK_MAX_TIMEOUT_SEC,
    WEBHOOK_URL_MAX_LEN, HardwareAlertManager, _default_alert_rules,
    _default_webhook_sender, _validate_alert_rules_payload,
    _validate_threshold_rule, _validate_webhook_url,
)
from common import (  # noqa: F401
    COMMAND_TIMEOUT_RC, PHYSICAL_DISK_RE, _atomic_write_bytes, _atomic_write_json,
    _default_boottime, _default_cmd_runner, _default_statvfs_reader, _dm_log,
    _dm_log_utils, _dm_safe_route_path, _ensure_private_dir, _is_smart_standby,
    _parse_smart_power_state, _read_mount_identity, _read_regular_file_bytes,
    _read_text, copy_snapshot,
)
from hub.security import (  # noqa: F401
    SecurityBoundaryError, ZeroTrustPluginHTTPServer, ZeroTrustPluginRequestHandler,
    load_native_access_and_proxy_token as _load_native_access_and_proxy_token,
    prepare_unix_socket_path as _hub_prepare_unix_socket_path,
    resolve_socket_gid, sigterm_shutdown_context as _sigterm_shutdown_context,
)
from smart_selftest import (  # noqa: F401
    SMART_HISTORY_MAX_ITEMS, SMART_SCHEDULE_FREQUENCIES, SMART_TEST_ACTIONS,
    SmartSelfTestManager, SmartTestConflictError, StandbyConfirmRequiredError,
    _extract_selftest_log_fingerprint, _normalize_physical_disk_name,
    _parse_smart_selftest_progress, _supports_strict_ata_nocheck,
)
from telemetry import (  # noqa: F401
    HISTORY_CURSOR_RE, VIRTUAL_IFACE_PREFIXES, DeviceMonitorBackend,
    compute_cpu_percent, list_active_physical_interfaces, list_physical_disks,
    parse_cpu_jiffies, parse_diskstats_counters, parse_loadavg, parse_meminfo,
    parse_net_dev_counters, read_sensors,
)
from ups import (  # noqa: F401
    UPS_MAX_SAMPLE_GAP_SEC, UPS_POLL_ACTIVE_SEC, UPS_POLL_ADAPTER_IDLE_SEC,
    UPS_POLL_DISCONNECTED_IDLE_SEC, UPS_RETRY_THROTTLE_SEC, UPS_SAMPLE_CHECKPOINT_SEC,
    UPS_SHUTDOWN_AFTER_SEC, UPS_SUPPLY_MODES, UPS_TICKET_TTL_SECONDS,
    UPS_UCI_CACHE_TTL_SEC, UPS_UCI_STAT_PATHS, UpsMonitor, UpsMonitorPairing,
    _parse_uci_show_system, _unquote_uci_value,
)

PLUGIN_VERSION = "1.0.0-hub.18"
COOKIE_NAME = "xiaomi_devicemanager_session"
SESSION_TTL_SECONDS = 30 * 24 * 60 * 60
DEFAULT_UNIX_SOCKET = "/run/xiaomi-device-manager/http.sock"
DEFAULT_SOCKET_GROUP = "www-data"

_REEXPORTED_MODULES = (alerts, common, datetime, host_metrics, mimetypes, probes, shutil, smart_selftest, subprocess, telemetry, ThreadingHTTPServer, ups)


def prepare_unix_socket_path(
    socket_path: str | Path,
    socket_group: str | int | None = None,
) -> Path:
    return _hub_prepare_unix_socket_path(
        socket_path,
        socket_group=socket_group,
        default_dedicated_socket=DEFAULT_UNIX_SOCKET,
    )


def parse_plugin_route(raw_path: str) -> tuple[str, str, str | None]:
    """Parse optional `/plugin/<uid>/devicemanager` prefix into (base_prefix, sub_path, route_user)."""
    try:
        parsed = urlparse(raw_path).path
    except ValueError:
        return "", "/", None
    match = re.match(r"^(/plugin/([^/]+)/devicemanager)(/.*)?$", parsed)
    if match:
        base_prefix = match.group(1)
        route_user = match.group(2)
        sub_path = match.group(3) or "/"
        return base_prefix, sub_path, route_user
    return "", parsed or "/", None


def normalize_plugin_route(raw_path: str) -> tuple[str, str]:
    """Strip optional `/plugin/<uid>/devicemanager` prefix and return (base_prefix, sub_path)."""
    base_prefix, sub_path, _ = parse_plugin_route(raw_path)
    return base_prefix, sub_path


class DeviceManagerHTTPServer(ZeroTrustPluginHTTPServer):
    def __init__(
        self,
        address: tuple[str, int] | str | Path,
        backend: DeviceMonitorBackend,
        ui_dir: Path,
        dev: bool = False,
        user_id: str | None = None,
        admin_users: set[str] | None = None,
        trusted_proxy: bool | None = None,
        proxy_token: str | None = None,
        cgi_proxy_token: str | None = None,
        socket_group: str | int | None = None,
        require_account_header: bool = False,
        health_only: bool = False,
        max_concurrent_requests: int = ZeroTrustPluginHTTPServer.DEFAULT_MAX_CONCURRENT_REQUESTS,
        request_timeout_sec: float = ZeroTrustPluginHTTPServer.DEFAULT_REQUEST_TIMEOUT_SEC,
        slot_acquire_timeout_sec: float = 2.0,
        logger: logging.Logger | None = None,
    ) -> None:
        self.backend = backend
        raw_uid = (user_id or os.environ.get("NAS_USER_ID", "u10001")).strip() or "u10001"
        effective_logger = logger if logger is not None else getattr(backend, "logger", None)
        super().__init__(
            address,
            DeviceManagerRequestHandler,
            plugin_id="devicemanager",
            ui_key="devicemanager",
            cookie_name=COOKIE_NAME,
            session_header_name="X-DeviceManager-Session",
            state_dir=backend.state_dir,
            ui_dir=ui_dir,
            user_id=raw_uid,
            admin_users=admin_users,
            dev=dev,
            trusted_proxy=trusted_proxy,
            proxy_token=proxy_token,
            cgi_proxy_token=cgi_proxy_token,
            socket_group=socket_group,
            require_account_header=require_account_header,
            health_only=health_only,
            default_dedicated_socket=DEFAULT_UNIX_SOCKET,
            session_ttl_sec=SESSION_TTL_SECONDS,
            max_concurrent_requests=max_concurrent_requests,
            request_timeout_sec=request_timeout_sec,
            slot_acquire_timeout_sec=slot_acquire_timeout_sec,
            update_readiness_provider=self.update_readiness,
            logger=effective_logger,
        )

    def update_readiness(self) -> tuple[bool, str]:
        try:
            if self.backend.ups.has_active_shutdown_countdown():
                return True, "UPS 断电自动关机倒计时进行中"
        except Exception:
            return True, "设备管家状态检查异常，暂推迟更新"
        return False, ""

    def serve_forever(self, poll_interval: float = 0.5) -> None:
        if not self.health_only:
            _dm_log(
                self.logger,
                logging.INFO,
                "service_started",
                plugin="devicemanager",
                version=PLUGIN_VERSION,
                unix_socket=self.is_unix_socket,
                persist=True,
            )
        try:
            ThreadingHTTPServer.serve_forever(self, poll_interval=poll_interval)
        finally:
            if not self.health_only:
                _dm_log(
                    self.logger,
                    logging.INFO,
                    "service_stopped",
                    plugin="devicemanager",
                    version=PLUGIN_VERSION,
                    persist=True,
                )

    @staticmethod
    def _load_or_create_secret(key_file: Path) -> bytes:
        if key_file.exists() or key_file.is_symlink():
            raw = _read_regular_file_bytes(key_file, max_bytes=4096)
            if len(raw) < 32:
                raise OSError(f"Corrupted session key file: {key_file}")
            return hmac.new(raw, b"xiaomi-device-manager:session:v1", hashlib.sha256).digest()
        secret = secrets.token_bytes(32)
        _atomic_write_bytes(key_file, secret, mode=0o600)
        return hmac.new(secret, b"xiaomi-device-manager:session:v1", hashlib.sha256).digest()


class DeviceManagerUnixHTTPServer(DeviceManagerHTTPServer):
    """Permission-isolated Unix domain socket HTTP server for Nginx reverse proxy."""

    def __init__(
        self,
        socket_path: str | Path,
        backend: DeviceMonitorBackend,
        ui_dir: Path,
        dev: bool = False,
        user_id: str | None = None,
        admin_users: set[str] | None = None,
        proxy_token: str | None = None,
        cgi_proxy_token: str | None = None,
        socket_group: str | int | None = None,
        require_account_header: bool = False,
        logger: logging.Logger | None = None,
    ) -> None:
        super().__init__(
            Path(socket_path),
            backend=backend,
            ui_dir=ui_dir,
            dev=dev,
            user_id=user_id,
            admin_users=admin_users,
            trusted_proxy=True,
            proxy_token=proxy_token,
            cgi_proxy_token=cgi_proxy_token,
            socket_group=socket_group,
            require_account_header=require_account_header,
            logger=logger,
        )


class DeviceManagerRequestHandler(ZeroTrustPluginRequestHandler):
    server_version = "XiaomiDeviceManager/1.0"

    @property
    def dm_server(self) -> DeviceManagerHTTPServer:
        return self.server  # type: ignore[return-value]

    def parse_route(self) -> tuple[str, str, str | None]:
        return parse_plugin_route(getattr(self, "path", "/"))

    def _content_security_policy(self, content_type: str) -> str:
        connect_src = "'self'"
        if (
            content_type.startswith("text/html")
            and getattr(self, "server", None) is not None
            and self._current_entrypoint_channel() == "app_proxy"
        ):
            pairing = self.dm_server.backend.ups_pairing.status()
            if pairing["paired"]:
                connect_src += " " + pairing["origin"]
        return (
            "default-src 'self'; img-src 'self' data:; style-src 'self'; "
            f"script-src 'self'; connect-src {connect_src}; base-uri 'none'; form-action 'self'"
        )

    def _require_auth(self, mutate: bool = False) -> dict[str, Any] | None:
        if getattr(getattr(self, "server", None), "health_only", False):
            if mutate:
                self._drain_small_request_body()
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "errorCode": "HEALTH_PORT_ISOLATED", "error": "探活监听端口不提供管理接口"},
            )
            return None
        if self._has_conflicting_client_identity():
            if mutate:
                self._drain_small_request_body()
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "error": "当前账号无设备管家管理权限"},
            )
            return None
        sess = self._verify_session()
        if sess is None:
            if mutate:
                self._drain_small_request_body()
            self._send_json(
                HTTPStatus.UNAUTHORIZED,
                {"ok": False, "error": "未授权访问，请从小米智能存储客户端打开设备管家"},
            )
            return None
        if mutate:
            if not self._check_same_origin_headers():
                self._drain_small_request_body()
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"ok": False, "errorCode": "CROSS_ORIGIN_DENIED", "error": "拒绝跨源状态变更请求"},
                )
                return None
            csrf_hdr = self.headers.get("X-CSRF-Token", "").strip()
            if not csrf_hdr or not secrets.compare_digest(
                str(sess["csrf"]).encode("utf-8"),
                csrf_hdr.encode("utf-8"),
            ):
                self._drain_small_request_body()
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"ok": False, "error": "安全令牌无效，请刷新页面后重试"},
                )
                return None
        if getattr(self, "server", None) is not None:
            self.dm_server.record_user_activity()
        return sess

    def do_GET(self) -> None:
        if any(ord(c) < 32 or ord(c) == 127 for c in self.path):
            super().do_GET()
            return
        try:
            urlparse(self.path)
        except ValueError:
            super().do_GET()
            return
        _, sub_path, _ = self.parse_route()
        if sub_path == "/healthz":
            if getattr(getattr(self, "server", None), "health_only", False):
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "service": "xiaomi-device-manager",
                        "version": PLUGIN_VERSION,
                    },
                )
                return
            defer, reason = self.dm_server.update_readiness()
            last_act = self.dm_server.last_user_activity_at
            payload: dict[str, Any] = {
                "ok": True,
                "service": "xiaomi-device-manager",
                "version": PLUGIN_VERSION,
                "deferUpdate": defer,
                "lastUserActivityAt": int(last_act) if last_act is not None else None,
            }
            if defer and reason:
                payload["deferReason"] = reason
            self._send_json(HTTPStatus.OK, payload)
            return
        if (
            not getattr(getattr(self, "server", None), "health_only", False)
            and self.path == "/internal/ups-monitor/sample"
            and self.dm_server.is_unix_socket
        ):
            try:
                keys = self._header_values("X-UPS-Monitor-Key")
                if len(keys) != 1 or not self.dm_server.backend.ups_pairing.accepts_ticket(keys[0]):
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "errorCode": "UPS_TICKET_INVALID"})
                    return
                self._send_json(HTTPStatus.OK, self.dm_server.backend.ups.watch(None))
            except Exception:
                _dm_log(
                    self._logger(),
                    logging.ERROR,
                    "http_unhandled_exception",
                    method=getattr(self, "command", "GET"),
                    path=_dm_safe_route_path(getattr(self, "path", "/")),
                    exc_info=True,
                )
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"ok": False, "errorCode": "INTERNAL_ERROR", "error": "内部服务处理异常，请稍后重试"},
                    _skip_error_log=True,
                )
            return
        super().do_GET()

    def handle_api_get(self, base_prefix: str, sub_path: str, query: str) -> None:
        if sub_path in ("/api/ups/pairing", "/api/ups/monitor-ticket"):
            session = self._require_auth()
            if not session:
                return
            if sub_path == "/api/ups/pairing" and session["channel"] == "lan_panel":
                self._send_json(HTTPStatus.OK, self.dm_server.backend.ups_pairing.status())
                return
            if sub_path == "/api/ups/monitor-ticket" and session["channel"] == "app_proxy":
                ids = parse_qs(query, keep_blank_values=True).get("clientId", [])
                ticket = self.dm_server.backend.ups_pairing.issue_ticket(ids[0]) if len(ids) == 1 else None
                if ticket:
                    self._send_json(HTTPStatus.OK, ticket)
                    return
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "errorCode": "UPS_MONITOR_NOT_PAIRED"})
                return
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "当前入口不支持此操作"})
            return
        if sub_path == "/api/live":
            if not self._require_auth(mutate=False):
                return
            self._send_json(HTTPStatus.OK, self.dm_server.backend.get_live_snapshot())
            return
        if sub_path == "/api/ups/watch":
            if not self._require_auth(mutate=False):
                return
            modes = parse_qs(query, keep_blank_values=True).get("mode", [])
            if modes and (len(modes) != 1 or modes[0] not in (*UPS_SUPPLY_MODES, "UNKNOWN")):
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "无效的供电模式"})
                return
            self._send_json(HTTPStatus.OK, self.dm_server.backend.ups.watch(modes[0] if modes else None))
            return
        if sub_path == "/api/details":
            if not self._require_auth(mutate=False):
                return
            cursor_values = parse_qs(query, keep_blank_values=True).get("historyCursor", [])
            history_cursor: str | None = None
            if cursor_values:
                raw_cursor = cursor_values[0] if len(cursor_values) == 1 else ""
                if len(cursor_values) != 1 or not HISTORY_CURSOR_RE.fullmatch(raw_cursor):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "无效的 historyCursor 参数"})
                    return
                history_cursor = raw_cursor
            details = (
                self.dm_server.backend.get_details()
                if history_cursor is None
                else self.dm_server.backend.get_details(history_cursor=history_cursor)
            )
            self._send_json(HTTPStatus.OK, details)
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})

    def do_HEAD(self) -> None:
        if any(ord(c) < 32 or ord(c) == 127 for c in self.path):
            super().do_HEAD()
            return
        try:
            urlparse(self.path)
        except ValueError:
            super().do_HEAD()
            return
        if getattr(getattr(self, "server", None), "health_only", False):
            super().do_HEAD()
            return
        _, sub_path, _ = self.parse_route()
        if sub_path.startswith("/internal/"):
            self.send_error(HTTPStatus.METHOD_NOT_ALLOWED)
            return
        super().do_HEAD()

    def do_POST(self) -> None:
        if getattr(self, "server", None) is None:
            if any(ord(c) < 32 or ord(c) == 127 for c in self.path):
                self._drain_small_request_body()
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "errorCode": "INVALID_URL", "error": "请求路径格式无效"},
                )
                return
            try:
                urlparse(self.path)
            except ValueError:
                self._drain_small_request_body()
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "errorCode": "INVALID_URL", "error": "请求路径格式无效"},
                )
                return
            base_prefix, sub_path, _ = self.parse_route()
            self.handle_api_post(base_prefix, sub_path)
            return
        super().do_POST()

    def handle_api_post(self, base_prefix: str, sub_path: str) -> None:
        if sub_path not in (
            "/api/ups/policy",
            "/api/ups/pairing",
            "/api/smart/test",
            "/api/smart/schedule",
            "/api/alerts/rules",
        ):
            self._drain_small_request_body()
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return
        sess = self._require_auth(mutate=True)
        if not sess:
            return
        if sub_path == "/api/ups/pairing" and sess["channel"] != "lan_panel":
            self._drain_small_request_body()
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "请通过局域网管理面板修改配对"})
            return
        try:
            if self._header_values("Transfer-Encoding"):
                self.close_connection = True
                raise ValueError("Transfer-Encoding is not supported")
            cl_values = self._header_values("Content-Length")
            if len(cl_values) > 1:
                self.close_connection = True
                raise ValueError("Duplicate Content-Length header")
            raw_cl = cl_values[0].strip() if cl_values else "0"
            if not raw_cl or not raw_cl.isascii() or not raw_cl.isdigit():
                self.close_connection = True
                raise ValueError("Invalid request body length")
            length = int(raw_cl)
            max_body_bytes = 8192 if sub_path in ("/api/smart/schedule", "/api/alerts/rules") else 2048
            if length <= 0 or length > max_body_bytes:
                if length > 0:
                    self._drain_small_request_body(max_bytes=65536)
                self.close_connection = True
                raise ValueError("Invalid request body length")
            raw_body = self._read_exact_body(length, timeout_sec=5.0)
            try:
                body = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError, RecursionError) as exc:
                raise ValueError("Invalid JSON request body") from exc
            if sub_path == "/api/smart/test":
                if not isinstance(body, dict):
                    raise ValueError("Request body must be a JSON object")
                unexpected_fields = set(body.keys()) - {"device", "action", "confirmWake"}
                if unexpected_fields:
                    raise ValueError(f"Unexpected fields: {', '.join(sorted(unexpected_fields))}")
                action = body.get("action")
                if not isinstance(action, str) or action not in SMART_TEST_ACTIONS:
                    raise ValueError("Field 'action' must be 'short', 'long', or 'abort'")
                confirm_wake = body.get("confirmWake", False)
                if not isinstance(confirm_wake, bool):
                    raise ValueError("Field 'confirmWake' must be a boolean")
                if action == "abort":
                    res = self.dm_server.backend.smart_tests.abort_test(body.get("device"))
                else:
                    res = self.dm_server.backend.smart_tests.start_test(
                        body.get("device"),
                        action,
                        confirm_wake=confirm_wake,
                        source="manual",
                    )
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "result": res,
                        "smartTests": self.dm_server.backend.smart_tests.status(),
                    },
                )
                return
            if sub_path == "/api/smart/schedule":
                schedule = self.dm_server.backend.smart_tests.update_schedule(body)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "schedule": schedule,
                        "smartTests": self.dm_server.backend.smart_tests.status(),
                    },
                )
                return
            if sub_path == "/api/alerts/rules":
                alerts_state = self.dm_server.backend.alerts.update_rules(body)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "alerts": alerts_state,
                    },
                )
                return
            if sub_path == "/api/ups/pairing":
                result = self.dm_server.backend.ups_pairing.configure(body, self.headers.get("Host", ""))
                _dm_log(
                    self._logger(),
                    logging.INFO,
                    "ups_pairing_updated",
                    paired=result.get("paired"),
                    persist=True,
                )
                self._send_json(HTTPStatus.OK, result)
                return
            if not isinstance(body, dict) or not isinstance(body.get("enabled"), bool):
                raise ValueError("Field 'enabled' must be a boolean")
            unexpected_fields = set(body.keys()) - {"enabled", "clientSeq", "clientId"}
            if unexpected_fields:
                raise ValueError(f"Unexpected fields: {', '.join(sorted(unexpected_fields))}")
            raw_seq = body.get("clientSeq")
            if raw_seq is not None and (
                not isinstance(raw_seq, int) or isinstance(raw_seq, bool) or raw_seq <= 0
            ):
                raise ValueError("Field 'clientSeq' must be a positive integer")
            raw_client_id = body.get("clientId")
            if raw_client_id is not None and (
                not isinstance(raw_client_id, str) or len(raw_client_id) > 128
            ):
                raise ValueError("Field 'clientId' must be a string up to 128 chars")
            effective_client_id = (
                (raw_client_id.strip() if isinstance(raw_client_id, str) else "")
                or self.headers.get("X-DeviceManager-Session", "").strip()
                or str(sess["token"])
            )
            ups_state = self.dm_server.backend.ups.set_policy(
                body["enabled"],
                client_id=effective_client_id,
                client_seq=raw_seq,
            )
            if ups_state.get("applied") is False:
                self._send_json(
                    HTTPStatus.CONFLICT,
                    {
                        "ok": False,
                        "applied": False,
                        "error": "忽略过期的乱序 UPS 策略请求",
                        "ups": ups_state,
                    },
                )
                return
            self._send_json(
                HTTPStatus.OK,
                {"ok": True, "applied": True, "ups": ups_state},
            )
        except StandbyConfirmRequiredError as exc:
            self._send_json(
                HTTPStatus.CONFLICT,
                {
                    "ok": False,
                    "errorCode": "STANDBY_CONFIRM_REQUIRED",
                    "standby": exc.power_state == "standby",
                    "powerState": exc.power_state,
                    "device": exc.device,
                    "error": str(exc),
                },
            )
        except SmartTestConflictError as exc:
            self._send_json(
                HTTPStatus.CONFLICT,
                {
                    "ok": False,
                    "errorCode": "SMART_TEST_CONFLICT",
                    "device": exc.device,
                    "error": str(exc),
                },
            )
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
        except RuntimeError as exc:
            self._send_json(HTTPStatus.BAD_GATEWAY, {"ok": False, "error": str(exc)})
        except SecurityBoundaryError as exc:
            self._send_json(exc.status, {"ok": False, "errorCode": exc.code, "error": exc.message})
        except OSError:
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"ok": False, "error": ("持久化 UPS 配对失败，配置目录不可写" if sub_path == "/api/ups/pairing"
                                         else "持久化配置失败，配置目录不可写")},
            )


def start_background_workers(
    backend: DeviceMonitorBackend,
    stop_event: threading.Event,
    live_interval_sec: float = 1.0,
    diagnostics_interval_sec: float = 5.0,
) -> list[threading.Thread]:
    """Start independent live/history sampler, UPS monitor, and diagnostics/alert threads."""

    def sampler_loop() -> None:
        last_history_bt: float | None = None
        while not stop_event.is_set():
            try:
                snap = backend.sample_live_snapshot()
                now_bt = backend.clock()
                if (
                    last_history_bt is None
                    or (now_bt - last_history_bt) >= backend.history_interval_sec
                ):
                    backend.record_history_point(snap)
                    last_history_bt = now_bt
            except Exception as exc:
                _dm_log(backend.logger, logging.ERROR, "worker_loop_error", worker="sampler", exc_type=type(exc).__name__, exc_info=True)
            stop_event.wait(live_interval_sec)

    def ups_loop() -> None:
        while not stop_event.is_set():
            backend.ups.wakeup_event.clear()
            try:
                backend.ups.tick()
            except Exception as exc:
                _dm_log(backend.logger, logging.ERROR, "worker_loop_error", worker="ups", exc_type=type(exc).__name__, exc_info=True)
            interval = backend.ups.poll_interval_sec()
            deadline = time.monotonic() + interval
            while not stop_event.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                if backend.ups.wakeup_event.wait(min(remaining, 0.5)):
                    break

    def diagnostics_loop() -> None:
        while not stop_event.is_set():
            try:
                backend.run_diagnostics_tick()
            except Exception as exc:
                _dm_log(
                    backend.logger,
                    logging.ERROR,
                    "worker_loop_error",
                    worker="diagnostics",
                    exc_type=type(exc).__name__,
                    exc_info=True,
                )
            stop_event.wait(diagnostics_interval_sec)

    threads = [
        threading.Thread(target=sampler_loop, name="dm-shared-sampler", daemon=True),
        threading.Thread(target=ups_loop, name="dm-ups-monitor", daemon=True),
        threading.Thread(target=diagnostics_loop, name="dm-diagnostics-worker", daemon=True),
    ]
    for t in threads:
        t.start()
    return threads


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Xiaomi NAS Unified Device Manager")
    parser.add_argument("--host", default=os.environ.get("HOST", "").strip() or "127.0.0.1")
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument(
        "--unix-socket",
        default=os.environ.get("UNIX_SOCKET", DEFAULT_UNIX_SOCKET).strip(),
        help="Permission-isolated Unix domain socket path for Nginx reverse proxy",
    )
    parser.add_argument(
        "--socket-group",
        default=os.environ.get("SOCKET_GROUP", "").strip() or DEFAULT_SOCKET_GROUP,
        help="Group name or GID granted rw access to the Unix domain socket",
    )
    parser.add_argument(
        "--ui-dir",
        type=Path,
        default=Path(
            os.environ.get("STATIC_DIR", "").strip() or str(Path(__file__).resolve().parent / "ui")
        ),
    )
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=Path(
            os.environ.get("STATE_DIR", "").strip() or "/data/plugin/xiaomi-device-manager/state"
        ),
    )
    parser.add_argument(
        "--pool-mount",
        type=Path,
        default=Path(os.environ.get("POOL_MOUNT", "").strip() or "/nas/pool0"),
    )
    parser.add_argument("--user-id", default=os.environ.get("NAS_USER_ID", "").strip() or "u10001")
    parser.add_argument("--dev", action="store_true")
    _raw_native_access = os.environ.get("NATIVE_ACCESS_FILE", "").strip()
    parser.add_argument('--native-access-file', type=Path, default=None)
    _raw_proxy_token_file = os.environ.get("GATEWAY_PROXY_TOKEN_FILE", "").strip()
    parser.add_argument('--proxy-token-file', type=Path, default=Path(_raw_proxy_token_file) if _raw_proxy_token_file else None)
    args = parser.parse_args(argv)
    if args.port is None:
        raw_port = os.environ.get("PORT", "").strip()
        if raw_port:
            try:
                args.port = int(raw_port)
            except ValueError:
                parser.error(f"Invalid PORT environment value: {raw_port!r}")
        else:
            args.port = 18080
    if not (0 <= int(args.port) <= 65535):
        parser.error(f"Port out of range (0..65535): {args.port}")
    args.unix_socket = str(args.unix_socket or "").strip()
    os.umask(0o077)
    raw_uid = (args.user_id or "").strip() or "u10001"
    owner_uid = raw_uid if raw_uid.startswith("u") else f"u{raw_uid}"
    effective_native_access = (
        args.native_access_file
        if args.native_access_file is not None
        else (Path(_raw_native_access) if _raw_native_access else None)
    )
    optional_native_access = args.native_access_file is None and bool(_raw_native_access)
    admin_users, proxy_token = _load_native_access_and_proxy_token(
        native_access_file=effective_native_access,
        proxy_token_file=args.proxy_token_file,
        owner_uid=owner_uid,
        optional_native_access=optional_native_access,
    )

    dm_logger = _dm_log_utils.configure_service_logger("devicemanager") if _dm_log_utils is not None else None
    backend = DeviceMonitorBackend(
        state_dir=args.state_dir,
        pool_mount=args.pool_mount,
        docker_bin=os.environ.get("DOCKER_BIN", "").strip() or "/data/docker/docker",
        smartctl_bin=os.environ.get("SMARTCTL_BIN", "").strip() or "/usr/sbin/smartctl",
        logger=dm_logger,
    )
    stop_event = threading.Event()
    worker_threads: list[threading.Thread] = []
    with _sigterm_shutdown_context() as (stop_requested, register_active_server, dispatched_box):
        try:
            backend.sample_live_snapshot()
            backend.ups.tick()
            worker_threads = start_background_workers(backend, stop_event)

            if not args.dev and args.unix_socket and hasattr(socket, "AF_UNIX"):
                unix_srv: DeviceManagerUnixHTTPServer | None = None
                health_srv: DeviceManagerHTTPServer | None = None
                health_thread: threading.Thread | None = None
                health_started = False
                try:
                    unix_srv = DeviceManagerUnixHTTPServer(
                        args.unix_socket,
                        backend=backend,
                        ui_dir=args.ui_dir,
                        dev=False,
                        user_id=owner_uid,
                        proxy_token=None,
                        cgi_proxy_token=proxy_token,
                        socket_group=args.socket_group,
                        admin_users=admin_users,
                        require_account_header=bool(admin_users is not None),
                    )
                    health_srv = DeviceManagerHTTPServer(
                        (args.host, args.port),
                        backend=backend,
                        ui_dir=args.ui_dir,
                        dev=False,
                        user_id=owner_uid,
                        trusted_proxy=False,
                        health_only=True,
                    )
                    health_thread = threading.Thread(
                        target=health_srv.serve_forever,
                        name="dm-health-tcp",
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

            server: DeviceManagerHTTPServer | None = None
            try:
                server = DeviceManagerHTTPServer(
                    (args.host, args.port),
                    backend=backend,
                    ui_dir=args.ui_dir,
                    dev=args.dev,
                    user_id=owner_uid,
                    admin_users=admin_users,
                    trusted_proxy=bool(args.dev),
                    proxy_token=None,
                    cgi_proxy_token=None,
                )
                register_active_server(server)
                if not stop_requested.is_set() or dispatched_box[0]:
                    try:
                        server.serve_forever()
                    except KeyboardInterrupt:
                        pass
            finally:
                register_active_server(None)
                if server is not None:
                    server.server_close()
            return 0
        finally:
            stop_event.set()
            backend.ups.wakeup_event.set()
            for wt in worker_threads:
                wt.join(timeout=3.0)
            try:
                backend.flush_history(force=True)
            finally:
                backend.close()


if __name__ == "__main__":
    raise SystemExit(main())

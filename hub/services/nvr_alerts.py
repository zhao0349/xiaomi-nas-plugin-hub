"""Debounced Hub Notification Center alerts and validated outbound webhooks for NVR."""

from __future__ import annotations

from datetime import datetime, timezone
import http.client
import ipaddress
import json
import logging
import socket
import ssl
import threading
import time
from typing import Any, Callable
from urllib.parse import urlsplit, urlunsplit

from shared.plugin_runtime.notification_reporter import HubNotificationReporter
from shared.plugin_runtime.security import SecurityBoundaryError

try:
    from shared.plugin_runtime import log_utils as _log_utils
except ImportError:  # pragma: no cover - isolated tests without hub.log_utils
    _log_utils = None


def _log(level: int, event: str, *, persist: bool = False, **fields: object) -> None:
    if _log_utils is None:
        return
    try:
        logger = _log_utils.get_service_logger("nvr")
        _log_utils.log_event(logger, level, event, persist=persist, **fields)
    except Exception:
        pass


DEFAULT_ALERT_CONFIG: dict[str, Any] = {
    "enabled": True,
    "engineExit": True,
    "cameraOffline": True,
    "motionDetected": False,
    "storageQuota": False,
    "cooldownMinutes": 5,
    "webhookUrl": "",
}

DEFAULT_OFFLINE_GRACE_SECONDS = 15.0
WEBHOOK_TIMEOUT_SECONDS = 5.0

_BLOCKED_METADATA_HOSTS = frozenset({
    "localhost",
    "metadata",
    "metadata.google.internal",
    "metadata.goog",
    "instance-data",
    "instance-data.ec2.internal",
})

_BLOCKED_METADATA_IPS = frozenset({
    ipaddress.ip_address("169.254.169.254"),
    ipaddress.ip_address("100.100.100.200"),
    ipaddress.ip_address("fd00:ec2::254"),
})


def _invalid(message: str) -> SecurityBoundaryError:
    return SecurityBoundaryError("INVALID_INPUT", message, 400)


def _is_blocked_webhook_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    ip = getattr(addr, "ipv4_mapped", None) or addr
    return bool(
        ip.is_loopback
        or ip.is_link_local
        or ip.is_unspecified
        or ip.is_multicast
        or str(ip) == "255.255.255.255"
        or ip in _BLOCKED_METADATA_IPS
    )


def validate_webhook_url(raw_url: str) -> tuple[str, str, int, str, str]:
    """Validate an outbound webhook URL and resolve a safe dial IP.

    Returns ``(normalized_url, scheme, port, hostname, target_ip)``.
    Raises ``SecurityBoundaryError`` if the URL is malformed or resolves to a
    loopback, link-local, unspecified, multicast, or metadata host.
    """
    if not isinstance(raw_url, str) or len(raw_url) > 2048 or any(ord(c) < 32 or ord(c) == 127 for c in raw_url):
        raise _invalid("Webhook 地址无效或超长")
    cleaned = raw_url.strip()
    if not cleaned:
        return "", "", 0, "", ""
    try:
        parsed = urlsplit(cleaned)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.fragment
            or parsed.username is not None
            or parsed.password is not None
            or "\\" in cleaned
            or any(c.isspace() for c in cleaned)
            or "%" in parsed.hostname
            or parsed.port == 0
        ):
            raise ValueError
    except ValueError:
        raise _invalid("Webhook 地址须为有效的 HTTP 或 HTTPS URL（不可包含内嵌凭据）") from None

    hostname = parsed.hostname.rstrip(".").lower()
    if not hostname or hostname in _BLOCKED_METADATA_HOSTS or hostname.endswith(".localhost"):
        raise SecurityBoundaryError("WEBHOOK_HOST_DENIED", "禁止向回环、链路本地或元数据地址发送 Webhook", 400)

    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        addresses: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = [ipaddress.ip_address(hostname)]
    except ValueError:
        try:
            infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
            addresses = [ipaddress.ip_address(row[4][0]) for row in infos]
        except (OSError, ValueError, UnicodeError):
            raise _invalid("Webhook 主机名解析失败") from None

    if not addresses:
        raise _invalid("Webhook 主机名无可用地址")
    for addr in addresses:
        if _is_blocked_webhook_ip(addr):
            raise SecurityBoundaryError("WEBHOOK_HOST_DENIED", "禁止向回环、链路本地或元数据地址发送 Webhook", 400)

    authority = f"[{hostname}]" if ":" in hostname else hostname
    if parsed.port is not None:
        authority = f"{authority}:{parsed.port}"
    normalized = urlunsplit((parsed.scheme, authority, parsed.path or "/", parsed.query, ""))
    return normalized, parsed.scheme, port, hostname, str(addresses[0])


def normalize_alert_config(
    payload: dict[str, Any] | None,
    previous: dict[str, Any] | None = None,
    *,
    validate_webhook: bool = True,
) -> dict[str, Any]:
    """Validate and merge alert settings with defaults."""
    base = dict(DEFAULT_ALERT_CONFIG)
    if isinstance(previous, dict):
        for key in DEFAULT_ALERT_CONFIG:
            if key in previous:
                base[key] = previous[key]
    if payload is None:
        return base
    if not isinstance(payload, dict):
        raise _invalid("告警配置必须为 JSON 对象")

    result = dict(base)
    for key in ("enabled", "engineExit", "cameraOffline", "motionDetected", "storageQuota"):
        if key in payload:
            val = payload[key]
            if type(val) is not bool:
                raise _invalid("告警开关值必须为布尔值")
            result[key] = val

    if "cooldownMinutes" in payload:
        cd = payload["cooldownMinutes"]
        if type(cd) is not int or not 1 <= cd <= 1440:
            raise _invalid("冷却时间应为 1 至 1440 分钟之间的整数")
        result["cooldownMinutes"] = cd

    if "webhookUrl" in payload:
        raw_url = payload["webhookUrl"]
        if raw_url is None or raw_url == "":
            result["webhookUrl"] = ""
        elif validate_webhook:
            normalized, _, _, _, _ = validate_webhook_url(raw_url)
            result["webhookUrl"] = normalized
        else:
            result["webhookUrl"] = str(raw_url).strip()

    return result


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS connection dialing a pre-validated IP while preserving TLS SNI."""

    def __init__(self, target_ip: str, port: int, server_hostname: str, timeout: float) -> None:
        context = ssl.create_default_context()
        super().__init__(target_ip, port=port, timeout=timeout, context=context)
        self._server_hostname = server_hostname

    def connect(self) -> None:
        sock = socket.create_connection((self.host, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self._server_hostname)


def _send_webhook_http(url: str, payload: dict[str, Any], *, timeout_sec: float = WEBHOOK_TIMEOUT_SECONDS) -> bool:
    """Re-validate webhook URL at dial time and POST JSON payload with strict timeout."""
    normalized, scheme, port, hostname, target_ip = validate_webhook_url(url)
    if not normalized:
        return False
    parsed = urlsplit(normalized)
    request_target = parsed.path or "/"
    if parsed.query:
        request_target = f"{request_target}?{parsed.query}"
    host_header = f"[{hostname}]" if ":" in hostname else hostname
    if (scheme == "http" and port != 80) or (scheme == "https" and port != 443):
        host_header = f"{host_header}:{port}"

    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    conn: http.client.HTTPConnection | None = None
    try:
        if scheme == "https":
            conn = _PinnedHTTPSConnection(target_ip, port, hostname, timeout=timeout_sec)
        else:
            conn = http.client.HTTPConnection(target_ip, port, timeout=timeout_sec)
        conn.request(
            "POST",
            request_target,
            body=body,
            headers={
                "Host": host_header,
                "Content-Type": "application/json; charset=utf-8",
                "Content-Length": str(len(body)),
                "User-Agent": "XiaomiNasPluginHub-NVR/1.0",
                "Connection": "close",
            },
        )
        resp = conn.getresponse()
        resp.read(4096)
        return 200 <= resp.status < 300
    except (OSError, http.client.HTTPException, TimeoutError, ssl.SSLError, ValueError):
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


WebhookSender = Callable[[str, dict[str, Any]], bool]


class NvrAlertManager:
    """Coordinates debounced Hub Notification Center alerts and optional webhooks."""

    def __init__(
        self,
        config_getter: Callable[[], dict[str, Any]],
        *,
        notification_reporter: HubNotificationReporter | None = None,
        webhook_sender: WebhookSender | None = None,
        mono_clock: Callable[[], float] = time.monotonic,
        offline_grace_sec: float = DEFAULT_OFFLINE_GRACE_SECONDS,
        async_webhook: bool = True,
    ) -> None:
        self._config_getter = config_getter
        self._owns_notifier = notification_reporter is None
        self._notifier = notification_reporter or HubNotificationReporter("nvr", "摄像头录像")
        self._webhook_sender = webhook_sender or _send_webhook_http
        self._mono_clock = mono_clock
        self._offline_grace_sec = max(0.0, float(offline_grace_sec))
        self._async_webhook = bool(async_webhook)
        self._lock = threading.RLock()
        self._last_sent: dict[str, float] = {}
        self._engine_alert_active = False
        self._camera_offline_since: dict[str, float] = {}
        self._camera_offline_active: dict[str, str] = {}
        self._closed = False

    def _cfg(self) -> dict[str, Any]:
        return normalize_alert_config(None, self._config_getter(), validate_webhook=False)

    def _cooldown_sec(self, cfg: dict[str, Any]) -> float:
        return max(60.0, float(int(cfg.get("cooldownMinutes") or 5)) * 60.0)

    def _should_emit_locked(self, key: str, cooldown_sec: float, now: float) -> bool:
        prev = self._last_sent.get(key)
        if prev is not None and (now - prev) < cooldown_sec:
            return False
        self._last_sent[key] = now
        return True

    def _dispatch_webhook(self, cfg: dict[str, Any], payload: dict[str, Any]) -> None:
        url = str(cfg.get("webhookUrl") or "").strip()
        if not url or self._closed:
            return

        def _deliver() -> None:
            try:
                ok = self._webhook_sender(url, payload)
                if not ok:
                    _log(logging.WARNING, "nvr_webhook_delivery_failed", event_type=payload.get("event"))
            except SecurityBoundaryError as exc:
                _log(logging.WARNING, "nvr_webhook_blocked", error_code=exc.code)
            except Exception as exc:
                _log(logging.WARNING, "nvr_webhook_error", exc_type=type(exc).__name__)

        if self._async_webhook:
            threading.Thread(target=_deliver, name="nvr-webhook", daemon=True).start()
        else:
            _deliver()

    @staticmethod
    def _webhook_body(
        event: str,
        *,
        severity: str,
        title: str,
        detail: str,
        resolved: bool = False,
        camera_id: str | None = None,
        camera_name: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "source": "xiaomi-nas-nvr",
            "event": event,
            "severity": severity,
            "resolved": resolved,
            "title": title,
            "detail": detail,
            "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        }
        if camera_id:
            body["cameraId"] = camera_id
        if camera_name:
            body["cameraName"] = camera_name
        if extra:
            body.update(extra)
        return body

    def notify_engine_exit(self, exit_code: int | None, detail: str = "") -> bool:
        cfg = self._cfg()
        if not cfg["enabled"] or not cfg["engineExit"]:
            return False
        now = self._mono_clock()
        with self._lock:
            self._engine_alert_active = True
            if not self._should_emit_locked("engine_exit", self._cooldown_sec(cfg), now):
                return False
        reason = f"（{detail}）" if detail else ""
        msg = f"MiBeeNvr 录像引擎意外退出，退出码 {exit_code}{reason}，系统正在自动尝试恢复。"
        self._notifier.upsert(
            "nvr:alert:engine-exit",
            title="录像引擎异常退出",
            status="failed",
            stage="引擎异常退出",
            progress_mode="indeterminate",
            detail=msg,
            error=msg,
            test_id="nvr-alert-engine",
        )
        self._dispatch_webhook(
            cfg,
            self._webhook_body(
                "engine_exit",
                severity="error",
                title="录像引擎异常退出",
                detail=msg,
                extra={"exitCode": exit_code},
            ),
        )
        return True

    def notify_engine_recovered(self) -> bool:
        with self._lock:
            if not self._engine_alert_active:
                return False
            self._engine_alert_active = False
            self._last_sent.pop("engine_exit", None)
        cfg = self._cfg()
        msg = "MiBeeNvr 录像引擎已恢复正常运行。"
        self._notifier.upsert(
            "nvr:alert:engine-exit",
            title="录像引擎已恢复",
            status="succeeded",
            stage="已恢复",
            progress_mode="determinate",
            percent=100.0,
            detail=msg,
            test_id="nvr-alert-engine",
        )
        if cfg["enabled"] and cfg["engineExit"]:
            self._dispatch_webhook(
                cfg,
                self._webhook_body(
                    "engine_recovered",
                    severity="info",
                    title="录像引擎已恢复",
                    detail=msg,
                    resolved=True,
                ),
            )
        return True

    def observe_camera_status(
        self,
        camera_id: str,
        camera_name: str,
        *,
        enabled: bool,
        online: bool,
    ) -> None:
        now = self._mono_clock()
        safe_name = str(camera_name or camera_id).strip()[:80]
        if not enabled:
            with self._lock:
                self._camera_offline_since.pop(camera_id, None)
                was_active = self._camera_offline_active.pop(camera_id, None) is not None
            if was_active:
                self._notifier.remove(f"nvr:alert:camera-offline:{camera_id}")
            return

        if online:
            with self._lock:
                self._camera_offline_since.pop(camera_id, None)
                was_active = self._camera_offline_active.pop(camera_id, None) is not None
                self._last_sent.pop(f"camera_offline:{camera_id}", None)
            if was_active:
                cfg = self._cfg()
                msg = f"摄像头「{safe_name}」已恢复在线。"
                self._notifier.upsert(
                    f"nvr:alert:camera-offline:{camera_id}",
                    title=f"摄像头已恢复 · {safe_name}",
                    status="succeeded",
                    stage="已恢复",
                    progress_mode="determinate",
                    percent=100.0,
                    detail=msg,
                    test_id=f"nvr-alert-camera-{camera_id}",
                )
                if cfg["enabled"] and cfg["cameraOffline"]:
                    self._dispatch_webhook(
                        cfg,
                        self._webhook_body(
                            "camera_recovered",
                            severity="info",
                            title=f"摄像头已恢复 · {safe_name}",
                            detail=msg,
                            resolved=True,
                            camera_id=camera_id,
                            camera_name=safe_name,
                        ),
                    )
            return

        cfg = self._cfg()
        if not cfg["enabled"] or not cfg["cameraOffline"]:
            return
        with self._lock:
            since = self._camera_offline_since.setdefault(camera_id, now)
            if (now - since) < self._offline_grace_sec:
                return
            self._camera_offline_active[camera_id] = safe_name
            if not self._should_emit_locked(f"camera_offline:{camera_id}", self._cooldown_sec(cfg), now):
                return
        msg = f"摄像头「{safe_name}」持续离线，请检查网络连接与设备供电。"
        self._notifier.upsert(
            f"nvr:alert:camera-offline:{camera_id}",
            title=f"摄像头离线 · {safe_name}",
            status="failed",
            stage="摄像头离线",
            progress_mode="indeterminate",
            detail=msg,
            error=msg,
            test_id=f"nvr-alert-camera-{camera_id}",
        )
        self._dispatch_webhook(
            cfg,
            self._webhook_body(
                "camera_offline",
                severity="warning",
                title=f"摄像头离线 · {safe_name}",
                detail=msg,
                camera_id=camera_id,
                camera_name=safe_name,
            ),
        )

    def notify_motion_detected(self, camera_id: str, camera_name: str, *, started_at: str) -> bool:
        cfg = self._cfg()
        if not cfg["enabled"] or not cfg["motionDetected"]:
            return False
        now = self._mono_clock()
        with self._lock:
            if not self._should_emit_locked(f"motion:{camera_id}", self._cooldown_sec(cfg), now):
                return False
        safe_name = str(camera_name or camera_id).strip()[:80]
        msg = f"摄像头「{safe_name}」检测到画面变动并开始录制。"
        self._notifier.upsert(
            f"nvr:alert:motion:{camera_id}",
            title=f"画面变动 · {safe_name}",
            status="succeeded",
            stage="画面变动",
            progress_mode="determinate",
            percent=100.0,
            detail=msg,
            test_id=f"nvr-alert-motion-{camera_id}",
        )
        self._dispatch_webhook(
            cfg,
            self._webhook_body(
                "motion_detected",
                severity="info",
                title=f"画面变动 · {safe_name}",
                detail=msg,
                camera_id=camera_id,
                camera_name=safe_name,
                extra={"startedAt": started_at},
            ),
        )
        return True

    def notify_storage_quota_pruned(
        self,
        *,
        removed_count: int,
        freed_bytes: int,
        reason: str,
    ) -> bool:
        if removed_count <= 0:
            return False
        cfg = self._cfg()
        if not cfg["enabled"] or not cfg["storageQuota"]:
            return False
        now = self._mono_clock()
        with self._lock:
            if not self._should_emit_locked("storage_quota", self._cooldown_sec(cfg), now):
                return False
        freed_mb = round(freed_bytes / (1024 * 1024), 1)
        msg = f"已按存储配额与保留策略清理 {removed_count} 段旧录像（释放约 {freed_mb} MiB，原因：{reason}）。"
        self._notifier.upsert(
            "nvr:alert:storage-quota",
            title="录像存储配额清理提醒",
            status="succeeded",
            stage="配额清理",
            progress_mode="determinate",
            percent=100.0,
            detail=msg,
            test_id="nvr-alert-storage-quota",
        )
        self._dispatch_webhook(
            cfg,
            self._webhook_body(
                "storage_quota_pruned",
                severity="warning",
                title="录像存储配额清理提醒",
                detail=msg,
                extra={"removedCount": removed_count, "freedBytes": freed_bytes, "reason": reason},
            ),
        )
        return True

    def forget_camera(self, camera_id: str) -> None:
        with self._lock:
            self._camera_offline_since.pop(camera_id, None)
            was_active = self._camera_offline_active.pop(camera_id, None) is not None
            self._last_sent.pop(f"camera_offline:{camera_id}", None)
            self._last_sent.pop(f"motion:{camera_id}", None)
        if was_active:
            self._notifier.remove(f"nvr:alert:camera-offline:{camera_id}")

    def close(self) -> None:
        with self._lock:
            self._closed = True
        if self._owns_notifier:
            self._notifier.close(timeout=1.5)

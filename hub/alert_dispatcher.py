"""Built-in outbound webhook and SMTP alert dispatcher with routing rules for Hub.

Design goals:
- Zero third-party Python dependencies (stdlib only: http.client, smtplib, email.message, ssl, socket, hmac).
- Dedicated 0600 private JSON persistence with masked credential indicators on read.
- Fail-closed SSRF validation (loopback, link-local, metadata, private, reserved, IPv6-embedded IPv4)
  bound to the validated resolved IP to prevent DNS rebinding, with strict <= 10s timeouts.
- Non-blocking bounded background worker with per-(channel, notification, status) deduplication
  and bounded transient retries so slow/unreachable targets never delay NotificationCenter.
- Emit-time redaction of all delivery error strings and logs.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import heapq
import hmac
import http.client
import ipaddress
import json
import logging
import re
import secrets
import smtplib
import socket
import ssl
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urlsplit

from . import log_utils
from .security import (
    atomic_write_private_bytes,
    ensure_private_dir,
    is_forbidden_ssrf_ip,
    read_private_json,
    unwrap_ip_addresses,
    validate_http_header_part,
)

MAX_CHANNELS = 32
MAX_RULES = 64
MAX_QUEUE_SIZE = 128
MAX_DEDUP_ENTRIES = 512
DEFAULT_DEDUP_COOLDOWN_SEC = 300.0
OUTBOUND_TIMEOUT_SEC = 10.0
MAX_RETRY_ATTEMPTS = 2
RETRY_BACKOFF_SECS = (2.0, 5.0)
MAX_RESPONSE_READ_BYTES = 4096

VALID_CHANNEL_KINDS = frozenset({"bark", "dingtalk", "feishu", "wecom", "telegram", "webhook", "smtp"})
WEBHOOK_CHANNEL_KINDS = frozenset({"bark", "dingtalk", "feishu", "wecom", "webhook"})
VALID_SMTP_SECURITY = frozenset({"starttls", "ssl"})
VALID_RULE_STATUSES = frozenset({"failed", "interrupted", "succeeded"})

_CHANNEL_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")
_OWNER_ID_RE = re.compile(r"^(?:all|hub|[a-z0-9][a-z0-9-]{0,63})$")
_EMAIL_RE = re.compile(r"^[^\s@<>\"'\\,\r\n]{1,64}@[^\s@<>\"'\\,\r\n]{1,253}$")
_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")
_FORBIDDEN_HOSTNAMES = frozenset({"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"})
_DEFAULT_TELEGRAM_API_BASE = "https://api.telegram.org"

STATUS_LABELS_ZH = {
    "failed": "失败",
    "interrupted": "重启中断",
    "succeeded": "已完成",
}


class AlertValidationError(ValueError):
    """Raised when channel/rule input or outbound target fails validation or SSRF checks."""

    def __init__(self, message: str, *, code: str = "INVALID_ALERT_CONFIG") -> None:
        super().__init__(message)
        self.code = code


class AlertDeliveryError(RuntimeError):
    """Raised when an outbound delivery attempt fails."""

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


def _require_str(
    value: Any,
    field: str,
    *,
    required: bool = False,
    max_len: int = 512,
    default: str = "",
) -> str:
    if value is None:
        if required:
            raise AlertValidationError(f"缺少必填字段：{field}")
        return default
    if not isinstance(value, str):
        raise AlertValidationError(f"字段 {field} 必须为字符串")
    cleaned = value.strip()
    if required and not cleaned:
        raise AlertValidationError(f"字段 {field} 不能为空")
    if len(cleaned) > max_len:
        raise AlertValidationError(f"字段 {field} 长度不能超过 {max_len} 个字符")
    return cleaned


def _reject_control_chars(value: str, label: str) -> str:
    try:
        return validate_http_header_part(value, label=label)
    except ValueError as exc:
        raise AlertValidationError(f"{label} 包含非法控制字符") from exc


def _is_forbidden_hostname_literal(hostname: str) -> bool:
    host = hostname.strip().lower().rstrip(".")
    if not host:
        return True
    if host in _FORBIDDEN_HOSTNAMES or host.endswith(".localhost"):
        return True
    return False


def _validate_ip_not_ssrf(ip_str: str, *, label: str = "目标地址") -> None:
    try:
        ip_obj = ipaddress.ip_address(ip_str)
    except ValueError:
        return
    for candidate in unwrap_ip_addresses(ip_obj):
        if is_forbidden_ssrf_ip(candidate, allow_private=False):
            raise AlertValidationError(
                f"{label}指向受限内网、回环或链路本地地址，已拒绝连接",
                code="SSRF_BLOCKED",
            )


def _validate_url_syntax(raw_url: str, *, label: str = "Webhook URL") -> tuple[str, str, int, str]:
    cleaned = _reject_control_chars(raw_url.strip(), label)
    if len(cleaned) > 1024:
        raise AlertValidationError(f"{label} 长度不能超过 1024 个字符")
    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise AlertValidationError(f"{label} 仅支持 http 或 https 协议")
    if parsed.username is not None or parsed.password is not None:
        raise AlertValidationError(f"{label} 不允许在 URL 中内嵌用户名或密码")
    hostname = parsed.hostname
    if not hostname:
        raise AlertValidationError(f"{label} 缺少有效的主机名")
    try:
        port = parsed.port
    except ValueError as exc:
        raise AlertValidationError(f"{label} 端口号无效") from exc
    effective_port = port if port is not None else (443 if scheme == "https" else 80)
    if effective_port < 1 or effective_port > 65535:
        raise AlertValidationError(f"{label} 端口范围必须为 1-65535")
    if _is_forbidden_hostname_literal(hostname):
        raise AlertValidationError(f"{label}不允许指向本地回环主机", code="SSRF_BLOCKED")
    _validate_ip_not_ssrf(hostname, label=label)
    path_and_query = parsed.path or "/"
    if parsed.query:
        path_and_query = f"{path_and_query}?{parsed.query}"
    return scheme, hostname, effective_port, path_and_query


def _resolve_and_validate_host(
    hostname: str,
    port: int,
    *,
    label: str = "目标主机",
    resolver: Callable[..., list[Any]] = socket.getaddrinfo,
) -> tuple[str, int]:
    """Resolve hostname and verify EVERY returned IP against SSRF policy; return (ip_str, family)."""
    clean_host = _reject_control_chars(hostname.strip(), label)
    if _is_forbidden_hostname_literal(clean_host):
        raise AlertValidationError(f"{label}不允许指向本地回环主机", code="SSRF_BLOCKED")
    _validate_ip_not_ssrf(clean_host, label=label)

    try:
        infos = resolver(clean_host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise AlertDeliveryError(f"无法解析{label}域名：{clean_host}", retryable=True) from exc
    except OSError as exc:
        raise AlertDeliveryError(f"解析{label}失败：{type(exc).__name__}", retryable=True) from exc

    if not infos:
        raise AlertDeliveryError(f"{label}未解析到可用 IP 地址", retryable=True)

    chosen: tuple[str, int] | None = None
    for family, _socktype, _proto, _canonname, sockaddr in infos:
        if not sockaddr:
            continue
        ip_raw = str(sockaddr[0])
        if "%" in ip_raw:
            ip_raw = ip_raw.split("%", 1)[0]
        try:
            ip_obj = ipaddress.ip_address(ip_raw)
        except ValueError as exc:
            raise AlertValidationError(f"{label}解析结果无效", code="SSRF_BLOCKED") from exc
        for candidate in unwrap_ip_addresses(ip_obj):
            if is_forbidden_ssrf_ip(candidate, allow_private=False):
                raise AlertValidationError(
                    f"{label}解析到受限内网、回环或链路本地地址，已拒绝连接",
                    code="SSRF_BLOCKED",
                )
        if chosen is None:
            chosen = (ip_raw, int(family))

    if chosen is None:
        raise AlertDeliveryError(f"{label}未解析到可用 IP 地址", retryable=True)
    return chosen


def mask_webhook_url(raw_url: str, *, kind: str = "webhook") -> str:
    """Return a display-safe masked URL that never exposes query tokens or secret path segments."""
    if not raw_url:
        return ""
    try:
        parsed = urlsplit(raw_url)
    except ValueError:
        return "***"
    scheme = parsed.scheme.lower()
    host = parsed.hostname or ""
    if not scheme or not host:
        return "***"
    port_suffix = ""
    try:
        if parsed.port is not None:
            port_suffix = f":{parsed.port}"
    except ValueError:
        port_suffix = ""
    path = parsed.path or ""
    if kind == "bark" and path not in ("", "/"):
        masked_path = "/***"
    elif kind == "feishu" and "/hook/" in path:
        prefix = path.split("/hook/", 1)[0]
        masked_path = f"{prefix}/hook/***"
    elif path:
        segments = path.split("/")
        masked_segments = [
            "***" if (idx == len(segments) - 1 and len(seg) >= 16) else seg
            for idx, seg in enumerate(segments)
        ]
        masked_path = "/".join(masked_segments)
    else:
        masked_path = ""
    query_suffix = "?***" if parsed.query else ""
    return f"{scheme}://{host}{port_suffix}{masked_path}{query_suffix}"


def redact_delivery_error(raw: Any, *, extra_secrets: tuple[str, ...] = ()) -> str:
    """Pass delivery error strings through Hub redaction helpers and strip channel secrets."""
    text = raw if isinstance(raw, str) else str(raw)
    for secret in extra_secrets:
        if secret and len(secret) >= 4:
            text = text.replace(secret, "[REDACTED]")
    text = log_utils.redact_url_queries(text)
    text = log_utils.redact_secret_fields(text)
    text = log_utils.redact_secrets(text)
    text = " ".join(text.replace("\r", " ").replace("\n", " ").split())
    if len(text) > 240:
        text = text[:239] + "…"
    return text or "发送失败"


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection pinned to an already SSRF-validated IP address."""

    def __init__(self, target_ip: str, original_host: str, port: int, timeout: float) -> None:
        super().__init__(original_host, port=port, timeout=timeout)
        self._target_ip = target_ip

    def connect(self) -> None:
        self.sock = socket.create_connection((self._target_ip, self.port), self.timeout)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection pinned to an SSRF-validated IP while verifying TLS SNI against original_host."""

    def __init__(
        self,
        target_ip: str,
        original_host: str,
        port: int,
        timeout: float,
        context: ssl.SSLContext,
    ) -> None:
        super().__init__(original_host, port=port, timeout=timeout, context=context)
        self._target_ip = target_ip
        self._original_host = original_host

    def connect(self) -> None:
        raw_sock = socket.create_connection((self._target_ip, self.port), self.timeout)
        try:
            self.sock = self._context.wrap_socket(raw_sock, server_hostname=self._original_host)
        except Exception:
            raw_sock.close()
            raise


class _PinnedSMTP(smtplib.SMTP):
    """SMTP client pinned to an SSRF-validated IP while preserving original host for STARTTLS SNI."""

    def __init__(
        self,
        target_ip: str,
        original_host: str,
        port: int,
        timeout: float,
    ) -> None:
        self._target_ip = target_ip
        self._original_host = original_host
        super().__init__(host=original_host, port=port, timeout=timeout)

    def _get_socket(self, host: str, port: int, timeout: float) -> socket.socket:
        return socket.create_connection((self._target_ip, port), timeout)


class _PinnedSMTPSSL(smtplib.SMTP_SSL):
    """SMTP_SSL client pinned to an SSRF-validated IP while verifying TLS SNI against original_host."""

    def __init__(
        self,
        target_ip: str,
        original_host: str,
        port: int,
        timeout: float,
        context: ssl.SSLContext,
    ) -> None:
        self._target_ip = target_ip
        self._original_host = original_host
        super().__init__(host=original_host, port=port, timeout=timeout, context=context)

    def _get_socket(self, host: str, port: int, timeout: float) -> socket.socket:
        raw_sock = socket.create_connection((self._target_ip, port), timeout)
        try:
            return self.context.wrap_socket(raw_sock, server_hostname=self._original_host)
        except Exception:
            raw_sock.close()
            raise


def _format_alert_timestamp(ts_ms: int) -> str:
    dt = datetime.fromtimestamp(max(0, ts_ms) / 1000.0, tz=timezone.utc)
    return dt.strftime("%Y-%m-%d %H:%M:%S UTC")


def _build_alert_summary(event: dict[str, Any]) -> tuple[str, str]:
    status = str(event.get("status") or "failed")
    status_label = STATUS_LABELS_ZH.get(status, status)
    owner_label = str(event.get("ownerLabel") or event.get("ownerPluginId") or "插件中心")
    title = str(event.get("title") or "系统通知")
    error_text = str(event.get("error") or "").strip()
    detail_text = str(event.get("detail") or "").strip()
    ts_ms = int(event.get("finishedAtMs") or event.get("updatedAtMs") or int(time.time() * 1000))
    ts_str = _format_alert_timestamp(ts_ms)

    subject = f"[小米 NAS 插件中心] {owner_label} · {title}（{status_label}）"
    lines = [
        f"来源：{owner_label} ({event.get('ownerPluginId') or 'hub'})",
        f"任务：{title}",
        f"状态：{status_label} ({status})",
    ]
    if error_text:
        lines.append(f"错误：{error_text}")
    elif detail_text:
        lines.append(f"详情：{detail_text}")
    lines.append(f"时间：{ts_str}")
    return subject, "\n".join(lines)


def _extract_channel_secrets(channel: dict[str, Any]) -> tuple[str, ...]:
    vals: list[str] = []
    for key in ("secret", "botToken", "password", "customHeaderValue"):
        val = channel.get(key)
        if isinstance(val, str) and val:
            vals.append(val)
    raw_url = channel.get("url")
    if isinstance(raw_url, str) and raw_url:
        parsed = urlsplit(raw_url)
        if parsed.query:
            vals.append(parsed.query)
        if channel.get("kind") in ("bark", "feishu") and parsed.path and parsed.path != "/":
            tail = parsed.path.rstrip("/").rsplit("/", 1)[-1]
            if len(tail) >= 6:
                vals.append(tail)
    return tuple(vals)


class AlertDispatcher:
    """Manages alert channels, routing rules, deduplication, and background delivery."""

    def __init__(
        self,
        state_file: Path | None = None,
        *,
        wall_clock: Callable[[], float] = time.time,
        monotonic_clock: Callable[[], float] = time.monotonic,
        dedup_cooldown_sec: float = DEFAULT_DEDUP_COOLDOWN_SEC,
        outbound_timeout_sec: float = OUTBOUND_TIMEOUT_SEC,
        max_queue_size: int = MAX_QUEUE_SIZE,
        retry_backoff_secs: tuple[float, ...] = RETRY_BACKOFF_SECS,
        resolver: Callable[..., list[Any]] = socket.getaddrinfo,
        logger: logging.Logger | None = None,
    ) -> None:
        self._state_file = state_file
        self._wall_clock = wall_clock
        self._monotonic_clock = monotonic_clock
        self._dedup_cooldown_sec = max(0.0, float(dedup_cooldown_sec))
        self._outbound_timeout_sec = max(0.5, min(OUTBOUND_TIMEOUT_SEC, float(outbound_timeout_sec)))
        self._max_queue_size = max(8, int(max_queue_size))
        self._retry_backoff_secs = tuple(max(0.01, float(x)) for x in retry_backoff_secs)
        self._resolver = resolver
        self._logger = (
            logger
            if logger is not None
            else (log_utils.get_service_logger("hub") if state_file is not None else None)
        )

        self._lock = threading.Lock()
        self._channels: dict[str, dict[str, Any]] = {}
        self._rules: dict[str, dict[str, Any]] = {}
        self._dedup: dict[tuple[str, str, str], float] = {}

        # Priority queue of (due_monotonic, seq, job_dict) protected by _queue_cond.
        self._queue_cond = threading.Condition()
        self._queue: list[tuple[float, int, dict[str, Any]]] = []
        self._seq = 0
        self._stop_flag = False
        self._worker_thread: threading.Thread | None = None

        if self._state_file is not None:
            self._load_from_disk()

    def _now_ms(self) -> int:
        return int(self._wall_clock() * 1000)

    def _load_from_disk(self) -> None:
        if self._state_file is None:
            return
        loaded = read_private_json(self._state_file)
        if not isinstance(loaded, dict):
            return
        raw_channels = loaded.get("channels")
        if isinstance(raw_channels, list):
            for ch in raw_channels[:MAX_CHANNELS]:
                if isinstance(ch, dict) and isinstance(ch.get("id"), str) and _CHANNEL_ID_RE.fullmatch(ch["id"]):
                    if ch.get("kind") in VALID_CHANNEL_KINDS:
                        self._channels[ch["id"]] = copy.deepcopy(ch)
        raw_rules = loaded.get("rules")
        if isinstance(raw_rules, list):
            for rule in raw_rules[:MAX_RULES]:
                if isinstance(rule, dict) and isinstance(rule.get("id"), str) and _CHANNEL_ID_RE.fullmatch(rule["id"]):
                    self._rules[rule["id"]] = copy.deepcopy(rule)

    def _persist_locked(self) -> None:
        if self._state_file is None:
            return
        payload = {
            "version": 1,
            "channels": list(self._channels.values()),
            "rules": list(self._rules.values()),
        }
        encoded = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        try:
            ensure_private_dir(self._state_file.parent, mode=0o700)
            atomic_write_private_bytes(self._state_file, encoded, mode=0o600)
        except OSError:
            pass

    def serialize_public_channel(self, ch: dict[str, Any]) -> dict[str, Any]:
        kind = str(ch["kind"])
        out: dict[str, Any] = {
            "id": str(ch["id"]),
            "name": str(ch["name"]),
            "kind": kind,
            "enabled": bool(ch.get("enabled", True)),
            "createdAtMs": int(ch.get("createdAtMs") or 0),
            "updatedAtMs": int(ch.get("updatedAtMs") or 0),
            "lastDeliveryStatus": str(ch.get("lastDeliveryStatus") or "never"),
            "lastDeliveryAtMs": ch.get("lastDeliveryAtMs"),
            "lastDeliveryError": ch.get("lastDeliveryError"),
            "lastDeliveryKind": ch.get("lastDeliveryKind"),
        }
        if kind in WEBHOOK_CHANNEL_KINDS:
            raw_url = str(ch.get("url") or "")
            out["maskedUrl"] = mask_webhook_url(raw_url, kind=kind)
            out["hasUrl"] = bool(raw_url)
            if kind in ("dingtalk", "feishu", "webhook"):
                out["hasSecret"] = bool(ch.get("secret"))
            if kind == "bark":
                out["group"] = str(ch.get("group") or "")
            if kind == "webhook":
                out["customHeaderName"] = str(ch.get("customHeaderName") or "")
                out["hasCustomHeaderValue"] = bool(ch.get("customHeaderValue"))
        elif kind == "telegram":
            out["chatId"] = str(ch.get("chatId") or "")
            out["apiBaseUrl"] = str(ch.get("apiBaseUrl") or _DEFAULT_TELEGRAM_API_BASE)
            out["hasBotToken"] = bool(ch.get("botToken"))
        elif kind == "smtp":
            out["host"] = str(ch.get("host") or "")
            out["port"] = int(ch.get("port") or 587)
            out["security"] = str(ch.get("security") or "starttls")
            out["username"] = str(ch.get("username") or "")
            out["hasPassword"] = bool(ch.get("password"))
            out["fromAddress"] = str(ch.get("fromAddress") or "")
            out["toAddresses"] = list(ch.get("toAddresses") or [])
        return out

    def serialize_public_rule(self, rule: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": str(rule["id"]),
            "name": str(rule["name"]),
            "enabled": bool(rule.get("enabled", True)),
            "statuses": list(rule.get("statuses") or []),
            "sources": list(rule.get("sources") or []),
            "channelIds": list(rule.get("channelIds") or []),
            "createdAtMs": int(rule.get("createdAtMs") or 0),
            "updatedAtMs": int(rule.get("updatedAtMs") or 0),
        }

    def get_public_settings(self) -> dict[str, Any]:
        with self._lock:
            channels = [self.serialize_public_channel(c) for c in self._channels.values()]
            rules = [self.serialize_public_rule(r) for r in self._rules.values()]
        return {
            "channels": channels,
            "rules": rules,
        }

    def _validate_channel_payload(
        self,
        raw: dict[str, Any],
        *,
        existing: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(raw, dict):
            raise AlertValidationError("通道配置必须为 JSON 对象")
        name = _require_str(raw.get("name"), "name", required=True, max_len=64)
        _reject_control_chars(name, "通道名称")

        kind = _require_str(
            raw.get("kind") if "kind" in raw else (existing["kind"] if existing else None),
            "kind",
            required=True,
            max_len=32,
        )
        if kind not in VALID_CHANNEL_KINDS:
            raise AlertValidationError(f"不支持的通道类型：{kind}")
        if existing is not None and existing["kind"] != kind:
            raise AlertValidationError("不允许修改已有通道的类型，请删除后重新创建")

        enabled_raw = raw.get("enabled", existing["enabled"] if existing else True)
        if not isinstance(enabled_raw, bool):
            raise AlertValidationError("enabled 必须为布尔值")

        now_ms = self._now_ms()
        record: dict[str, Any] = {
            "id": existing["id"] if existing else f"ch_{secrets.token_hex(6)}",
            "name": name,
            "kind": kind,
            "enabled": enabled_raw,
            "createdAtMs": int(existing["createdAtMs"]) if existing else now_ms,
            "updatedAtMs": now_ms,
            "lastDeliveryStatus": existing.get("lastDeliveryStatus", "never") if existing else "never",
            "lastDeliveryAtMs": existing.get("lastDeliveryAtMs") if existing else None,
            "lastDeliveryError": existing.get("lastDeliveryError") if existing else None,
            "lastDeliveryKind": existing.get("lastDeliveryKind") if existing else None,
        }

        if kind in WEBHOOK_CHANNEL_KINDS:
            raw_url = _require_str(raw.get("url"), "url", required=False, max_len=1024)
            if raw_url:
                _validate_url_syntax(raw_url, label="Webhook URL")
                record["url"] = raw_url
            elif existing and existing.get("url"):
                record["url"] = existing["url"]
            else:
                raise AlertValidationError("请填写 Webhook URL")

            if kind in ("dingtalk", "feishu", "webhook"):
                clear_secret = bool(raw.get("clearSecret", False))
                raw_secret = _require_str(raw.get("secret"), "secret", required=False, max_len=256)
                if raw_secret:
                    _reject_control_chars(raw_secret, "密钥")
                    record["secret"] = raw_secret
                elif clear_secret:
                    record["secret"] = ""
                elif existing and existing.get("secret"):
                    record["secret"] = existing["secret"]
                else:
                    record["secret"] = ""

            if kind == "bark":
                group = _require_str(raw.get("group"), "group", required=False, max_len=64)
                if group:
                    _reject_control_chars(group, "分组名称")
                record["group"] = group

            if kind == "webhook":
                header_name = _require_str(raw.get("customHeaderName"), "customHeaderName", required=False, max_len=64)
                clear_hdr = bool(raw.get("clearCustomHeaderValue", False))
                header_val = _require_str(
                    raw.get("customHeaderValue"),
                    "customHeaderValue",
                    required=False,
                    max_len=512,
                )
                if header_name:
                    _reject_control_chars(header_name, "自定义请求头名称")
                    if not _HEADER_NAME_RE.fullmatch(header_name):
                        raise AlertValidationError("自定义请求头名称仅支持字母、数字和连字符")
                record["customHeaderName"] = header_name
                if header_val:
                    _reject_control_chars(header_val, "自定义请求头值")
                    record["customHeaderValue"] = header_val
                elif clear_hdr or not header_name:
                    record["customHeaderValue"] = ""
                elif existing and existing.get("customHeaderValue"):
                    record["customHeaderValue"] = existing["customHeaderValue"]
                else:
                    record["customHeaderValue"] = ""

        elif kind == "telegram":
            raw_token = _require_str(raw.get("botToken"), "botToken", required=False, max_len=256)
            if raw_token:
                _reject_control_chars(raw_token, "Bot Token")
                if "/" in raw_token or "?" in raw_token or "#" in raw_token or " " in raw_token:
                    raise AlertValidationError("Bot Token 格式无效")
                record["botToken"] = raw_token
            elif existing and existing.get("botToken"):
                record["botToken"] = existing["botToken"]
            else:
                raise AlertValidationError("请填写 Telegram Bot Token")

            chat_id = _require_str(raw.get("chatId"), "chatId", required=True, max_len=128)
            _reject_control_chars(chat_id, "Chat ID")
            record["chatId"] = chat_id

            api_base = _require_str(
                raw.get("apiBaseUrl"),
                "apiBaseUrl",
                required=False,
                max_len=256,
                default=_DEFAULT_TELEGRAM_API_BASE,
            ) or _DEFAULT_TELEGRAM_API_BASE
            api_base = api_base.rstrip("/")
            _validate_url_syntax(api_base, label="Telegram API 地址")
            record["apiBaseUrl"] = api_base

        elif kind == "smtp":
            host = _require_str(raw.get("host"), "host", required=True, max_len=253)
            _reject_control_chars(host, "SMTP 主机")
            if _is_forbidden_hostname_literal(host):
                raise AlertValidationError("SMTP 主机不允许指向本地回环地址", code="SSRF_BLOCKED")
            _validate_ip_not_ssrf(host, label="SMTP 主机")

            security = _require_str(
                raw.get("security"),
                "security",
                required=False,
                max_len=16,
                default="starttls",
            ).lower() or "starttls"
            if security not in VALID_SMTP_SECURITY:
                raise AlertValidationError("SMTP 加密方式仅支持 starttls 或 ssl")

            raw_port = raw.get("port", 465 if security == "ssl" else 587)
            if isinstance(raw_port, bool) or not isinstance(raw_port, int) or not (1 <= raw_port <= 65535):
                raise AlertValidationError("SMTP 端口必须为 1-65535 的整数")

            username = _require_str(raw.get("username"), "username", required=False, max_len=256)
            if username:
                _reject_control_chars(username, "SMTP 用户名")

            clear_pw = bool(raw.get("clearPassword", False))
            raw_pw = _require_str(raw.get("password"), "password", required=False, max_len=256)
            if raw_pw:
                _reject_control_chars(raw_pw, "SMTP 密码")
                password = raw_pw
            elif clear_pw:
                password = ""
            elif existing and existing.get("password"):
                password = existing["password"]
            else:
                password = ""

            from_addr = _require_str(raw.get("fromAddress"), "fromAddress", required=True, max_len=256)
            _reject_control_chars(from_addr, "发件人邮箱")
            if not _EMAIL_RE.fullmatch(from_addr):
                raise AlertValidationError("发件人邮箱格式无效")

            raw_to = raw.get("toAddresses")
            if isinstance(raw_to, str):
                to_list = [item.strip() for item in raw_to.replace(";", ",").split(",") if item.strip()]
            elif isinstance(raw_to, list):
                to_list = []
                for item in raw_to:
                    if not isinstance(item, str):
                        raise AlertValidationError("收件人邮箱列表项必须为字符串")
                    s = item.strip()
                    if s:
                        to_list.append(s)
            else:
                raise AlertValidationError("收件人邮箱必须为字符串列表")

            dedup_to: list[str] = []
            for addr in to_list:
                _reject_control_chars(addr, "收件人邮箱")
                if not _EMAIL_RE.fullmatch(addr):
                    raise AlertValidationError(f"收件人邮箱格式无效：{addr}")
                if addr not in dedup_to:
                    dedup_to.append(addr)
            if not dedup_to or len(dedup_to) > 10:
                raise AlertValidationError("请填写 1 至 10 个有效收件人邮箱")

            record["host"] = host
            record["port"] = raw_port
            record["security"] = security
            record["username"] = username
            record["password"] = password
            record["fromAddress"] = from_addr
            record["toAddresses"] = dedup_to

        return record

    def create_channel(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if len(self._channels) >= MAX_CHANNELS:
                raise AlertValidationError(f"最多可配置 {MAX_CHANNELS} 个推送通道")
            record = self._validate_channel_payload(payload, existing=None)
            self._channels[record["id"]] = record
            self._persist_locked()
            return self.serialize_public_channel(record)

    def update_channel(self, channel_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        cid = _require_str(channel_id, "id", required=True, max_len=64)
        with self._lock:
            existing = self._channels.get(cid)
            if existing is None:
                raise AlertValidationError("未找到指定的推送通道", code="CHANNEL_NOT_FOUND")
            record = self._validate_channel_payload(payload, existing=existing)
            self._channels[cid] = record
            self._persist_locked()
            return self.serialize_public_channel(record)

    def delete_channel(self, channel_id: str) -> bool:
        cid = _require_str(channel_id, "id", required=True, max_len=64)
        with self._lock:
            if cid not in self._channels:
                return False
            self._channels.pop(cid, None)
            for rule in self._rules.values():
                ch_ids = [x for x in rule.get("channelIds", []) if x != cid]
                if len(ch_ids) != len(rule.get("channelIds", [])):
                    rule["channelIds"] = ch_ids
                    if not ch_ids:
                        rule["enabled"] = False
                    rule["updatedAtMs"] = self._now_ms()
            self._persist_locked()
            return True

    def _validate_rule_payload(
        self,
        raw: dict[str, Any],
        *,
        existing: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(raw, dict):
            raise AlertValidationError("路由规则必须为 JSON 对象")
        name = _require_str(raw.get("name"), "name", required=True, max_len=64)
        _reject_control_chars(name, "规则名称")

        enabled_raw = raw.get("enabled", existing["enabled"] if existing else True)
        if not isinstance(enabled_raw, bool):
            raise AlertValidationError("enabled 必须为布尔值")

        raw_statuses = raw.get("statuses")
        if not isinstance(raw_statuses, list) or not raw_statuses:
            raise AlertValidationError("请至少选择一个触发状态")
        statuses: list[str] = []
        for s in raw_statuses:
            if not isinstance(s, str) or s not in VALID_RULE_STATUSES:
                raise AlertValidationError(f"不支持的触发状态：{s}")
            if s not in statuses:
                statuses.append(s)

        raw_sources = raw.get("sources")
        if not isinstance(raw_sources, list) or not raw_sources:
            raise AlertValidationError("请至少选择一个事件来源")
        sources: list[str] = []
        for src in raw_sources:
            if not isinstance(src, str) or not _OWNER_ID_RE.fullmatch(src.strip()):
                raise AlertValidationError(f"无效的事件来源：{src}")
            clean_src = src.strip()
            if clean_src not in sources:
                sources.append(clean_src)
        if "all" in sources:
            sources = ["all"]

        raw_channel_ids = raw.get("channelIds")
        if not isinstance(raw_channel_ids, list) or not raw_channel_ids:
            raise AlertValidationError("请至少选择一个目标推送通道")
        channel_ids: list[str] = []
        for cid in raw_channel_ids:
            if not isinstance(cid, str) or cid not in self._channels:
                raise AlertValidationError("路由规则引用了不存在的推送通道")
            if cid not in channel_ids:
                channel_ids.append(cid)

        now_ms = self._now_ms()
        return {
            "id": existing["id"] if existing else f"rule_{secrets.token_hex(6)}",
            "name": name,
            "enabled": enabled_raw,
            "statuses": statuses,
            "sources": sources,
            "channelIds": channel_ids,
            "createdAtMs": int(existing["createdAtMs"]) if existing else now_ms,
            "updatedAtMs": now_ms,
        }

    def create_rule(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if len(self._rules) >= MAX_RULES:
                raise AlertValidationError(f"最多可配置 {MAX_RULES} 条路由规则")
            record = self._validate_rule_payload(payload, existing=None)
            self._rules[record["id"]] = record
            self._persist_locked()
            return self.serialize_public_rule(record)

    def update_rule(self, rule_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        rid = _require_str(rule_id, "id", required=True, max_len=64)
        with self._lock:
            existing = self._rules.get(rid)
            if existing is None:
                raise AlertValidationError("未找到指定的路由规则", code="RULE_NOT_FOUND")
            record = self._validate_rule_payload(payload, existing=existing)
            self._rules[rid] = record
            self._persist_locked()
            return self.serialize_public_rule(record)

    def delete_rule(self, rule_id: str) -> bool:
        rid = _require_str(rule_id, "id", required=True, max_len=64)
        with self._lock:
            if rid not in self._rules:
                return False
            self._rules.pop(rid, None)
            self._persist_locked()
            return True

    def _record_delivery_result(
        self,
        channel_id: str,
        *,
        ok: bool,
        kind: str,
        error: str | None = None,
    ) -> dict[str, Any] | None:
        now_ms = self._now_ms()
        with self._lock:
            ch = self._channels.get(channel_id)
            if ch is None:
                return None
            ch["lastDeliveryStatus"] = "succeeded" if ok else "failed"
            ch["lastDeliveryAtMs"] = now_ms
            ch["lastDeliveryError"] = None if ok else (error or "发送失败")
            ch["lastDeliveryKind"] = kind
            self._persist_locked()
            return self.serialize_public_channel(ch)

    def _send_http_json(
        self,
        url: str,
        payload: dict[str, Any],
        *,
        extra_headers: dict[str, str] | None = None,
        secret_values: tuple[str, ...] = (),
    ) -> None:
        scheme, hostname, port, path_and_query = _validate_url_syntax(url, label="Webhook URL")
        target_ip, _family = _resolve_and_validate_host(hostname, port, label="Webhook 主机", resolver=self._resolver)
        body_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

        headers: dict[str, str] = {
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "Xiaomi-NAS-Plugin-Hub/AlertDispatcher",
            "Accept": "application/json, text/plain, */*",
        }
        if extra_headers:
            for k, v in extra_headers.items():
                clean_k = _reject_control_chars(k, "请求头名称")
                clean_v = _reject_control_chars(v, "请求头值")
                headers[clean_k] = clean_v

        conn: http.client.HTTPConnection | None = None
        try:
            if scheme == "https":
                ctx = ssl.create_default_context()
                conn = _PinnedHTTPSConnection(target_ip, hostname, port, self._outbound_timeout_sec, ctx)
            else:
                conn = _PinnedHTTPConnection(target_ip, hostname, port, self._outbound_timeout_sec)
            conn.request("POST", path_and_query, body=body_bytes, headers=headers)
            resp = conn.getresponse()
            resp_body = resp.read(MAX_RESPONSE_READ_BYTES)
            status = int(resp.status)
        except AlertValidationError:
            raise
        except (TimeoutError, socket.timeout) as exc:
            raise AlertDeliveryError("请求超时（超过 10 秒）", retryable=True) from exc
        except ssl.SSLError as exc:
            raise AlertDeliveryError(
                redact_delivery_error(f"TLS 证书校验失败：{exc}", extra_secrets=secret_values),
                retryable=False,
            ) from exc
        except OSError as exc:
            raise AlertDeliveryError(
                redact_delivery_error(f"网络连接失败：{exc}", extra_secrets=secret_values),
                retryable=True,
            ) from exc
        except http.client.HTTPException as exc:
            raise AlertDeliveryError(
                redact_delivery_error(f"HTTP 响应异常：{exc}", extra_secrets=secret_values),
                retryable=True,
            ) from exc
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

        if 200 <= status < 300:
            # Check provider-level JSON error codes for DingTalk/Feishu/WeCom/Telegram when returned as HTTP 200.
            if resp_body:
                try:
                    parsed_resp = json.loads(resp_body.decode("utf-8", errors="replace"))
                    if isinstance(parsed_resp, dict):
                        if parsed_resp.get("ok") is False:
                            desc = parsed_resp.get("description") or "上游返回失败"
                            raise AlertDeliveryError(
                                redact_delivery_error(f"目标服务拒绝：{desc}", extra_secrets=secret_values),
                                retryable=False,
                            )
                        errcode = parsed_resp.get("errcode")
                        if isinstance(errcode, int) and errcode != 0:
                            errmsg = parsed_resp.get("errmsg") or f"errcode={errcode}"
                            raise AlertDeliveryError(
                                redact_delivery_error(f"目标服务返回错误：{errmsg}", extra_secrets=secret_values),
                                retryable=False,
                            )
                        code = parsed_resp.get("code")
                        if isinstance(code, int) and code not in (0, 200):
                            msg = parsed_resp.get("msg") or parsed_resp.get("message") or f"code={code}"
                            raise AlertDeliveryError(
                                redact_delivery_error(f"目标服务返回错误：{msg}", extra_secrets=secret_values),
                                retryable=False,
                            )
                except json.JSONDecodeError:
                    pass
            return

        snippet = resp_body.decode("utf-8", errors="replace").strip()
        msg = f"HTTP {status}" + (f"：{snippet[:120]}" if snippet else "")
        retryable = status >= 500 or status == 429
        raise AlertDeliveryError(redact_delivery_error(msg, extra_secrets=secret_values), retryable=retryable)

    def _deliver_channel(self, channel: dict[str, Any], event: dict[str, Any]) -> None:
        kind = str(channel["kind"])
        subject, body_text = _build_alert_summary(event)
        secret_values = _extract_channel_secrets(channel)

        if kind == "bark":
            payload: dict[str, Any] = {
                "title": subject,
                "body": body_text,
                "level": "timeSensitive" if event.get("status") in ("failed", "interrupted") else "active",
            }
            group = str(channel.get("group") or "").strip()
            if group:
                payload["group"] = group
            self._send_http_json(str(channel["url"]), payload, secret_values=secret_values)
            return

        if kind == "dingtalk":
            target_url = str(channel["url"])
            secret = str(channel.get("secret") or "")
            if secret:
                ts = str(int(self._wall_clock() * 1000))
                string_to_sign = f"{ts}\n{secret}".encode("utf-8")
                sign_b64 = base64.b64encode(
                    hmac.new(secret.encode("utf-8"), string_to_sign, hashlib.sha256).digest()
                ).decode("ascii")
                sep = "&" if "?" in target_url else "?"
                target_url = f"{target_url}{sep}timestamp={ts}&sign={quote_plus(sign_b64)}"
            payload = {
                "msgtype": "markdown",
                "markdown": {
                    "title": subject,
                    "text": f"### {subject}\n\n" + body_text.replace("\n", "  \n"),
                },
            }
            self._send_http_json(target_url, payload, secret_values=secret_values)
            return

        if kind == "feishu":
            payload = {
                "msg_type": "text",
                "content": {"text": f"{subject}\n{body_text}"},
            }
            secret = str(channel.get("secret") or "")
            if secret:
                ts = str(int(self._wall_clock()))
                string_to_sign = f"{ts}\n{secret}".encode("utf-8")
                sign_b64 = base64.b64encode(
                    hmac.new(string_to_sign, b"", hashlib.sha256).digest()
                ).decode("ascii")
                payload["timestamp"] = ts
                payload["sign"] = sign_b64
            self._send_http_json(str(channel["url"]), payload, secret_values=secret_values)
            return

        if kind == "wecom":
            payload = {
                "msgtype": "markdown",
                "markdown": {"content": f"**{subject}**\n{body_text}"},
            }
            self._send_http_json(str(channel["url"]), payload, secret_values=secret_values)
            return

        if kind == "telegram":
            api_base = str(channel.get("apiBaseUrl") or _DEFAULT_TELEGRAM_API_BASE).rstrip("/")
            bot_token = str(channel.get("botToken") or "")
            chat_id = str(channel.get("chatId") or "")
            target_url = f"{api_base}/bot{bot_token}/sendMessage"
            payload = {
                "chat_id": chat_id,
                "text": f"{subject}\n\n{body_text}",
                "disable_web_page_preview": True,
            }
            self._send_http_json(target_url, payload, secret_values=secret_values)
            return

        if kind == "webhook":
            payload = {
                "event": "hub.notification",
                "summary": subject,
                "message": body_text,
                "timestamp": _format_alert_timestamp(
                    int(event.get("finishedAtMs") or event.get("updatedAtMs") or self._now_ms())
                ),
                "notification": {
                    "id": event.get("id"),
                    "ownerPluginId": event.get("ownerPluginId"),
                    "ownerLabel": event.get("ownerLabel"),
                    "title": event.get("title"),
                    "status": event.get("status"),
                    "stage": event.get("stage"),
                    "detail": event.get("detail"),
                    "error": event.get("error"),
                    "createdAtMs": event.get("createdAtMs"),
                    "updatedAtMs": event.get("updatedAtMs"),
                    "finishedAtMs": event.get("finishedAtMs"),
                },
            }
            extra_headers: dict[str, str] = {}
            secret = str(channel.get("secret") or "")
            if secret:
                body_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                sig = hmac.new(secret.encode("utf-8"), body_bytes, hashlib.sha256).hexdigest()
                extra_headers["X-Hub-Signature-256"] = f"sha256={sig}"
            hdr_name = str(channel.get("customHeaderName") or "").strip()
            hdr_val = str(channel.get("customHeaderValue") or "").strip()
            if hdr_name and hdr_val:
                extra_headers[hdr_name] = hdr_val
            self._send_http_json(
                str(channel["url"]),
                payload,
                extra_headers=extra_headers,
                secret_values=secret_values,
            )
            return

        if kind == "smtp":
            self._deliver_smtp(channel, subject, body_text, secret_values=secret_values)
            return

        raise AlertValidationError(f"不支持的通道类型：{kind}")

    def _deliver_smtp(
        self,
        channel: dict[str, Any],
        subject: str,
        body_text: str,
        *,
        secret_values: tuple[str, ...] = (),
    ) -> None:
        host = str(channel["host"])
        port = int(channel["port"])
        security = str(channel.get("security") or "starttls")
        username = str(channel.get("username") or "")
        password = str(channel.get("password") or "")
        from_addr = str(channel["fromAddress"])
        to_addrs = list(channel["toAddresses"])

        target_ip, _family = _resolve_and_validate_host(host, port, label="SMTP 主机", resolver=self._resolver)

        msg = EmailMessage()
        msg["Subject"] = _reject_control_chars(subject, "邮件主题")
        msg["From"] = _reject_control_chars(from_addr, "发件人")
        msg["To"] = ", ".join(_reject_control_chars(addr, "收件人") for addr in to_addrs)
        msg.set_content(body_text)

        ctx = ssl.create_default_context()
        client: smtplib.SMTP | None = None
        try:
            if security == "ssl":
                client = _PinnedSMTPSSL(target_ip, host, port, self._outbound_timeout_sec, ctx)
            else:
                client = _PinnedSMTP(target_ip, host, port, self._outbound_timeout_sec)
                client.ehlo()
                client.starttls(context=ctx)
                client.ehlo()
            if username:
                client.login(username, password)
            client.send_message(msg, from_addr=from_addr, to_addrs=to_addrs)
        except AlertValidationError:
            raise
        except smtplib.SMTPAuthenticationError as exc:
            raise AlertDeliveryError("SMTP 身份认证失败，请检查用户名或授权码", retryable=False) from exc
        except smtplib.SMTPResponseException as exc:
            retryable = 400 <= int(exc.smtp_code) < 500
            raise AlertDeliveryError(
                redact_delivery_error(f"SMTP 服务器返回 {exc.smtp_code}", extra_secrets=secret_values),
                retryable=retryable,
            ) from exc
        except (TimeoutError, socket.timeout) as exc:
            raise AlertDeliveryError("SMTP 连接超时（超过 10 秒）", retryable=True) from exc
        except ssl.SSLError as exc:
            raise AlertDeliveryError(
                redact_delivery_error(f"SMTP TLS 握手失败：{exc}", extra_secrets=secret_values),
                retryable=False,
            ) from exc
        except (smtplib.SMTPException, OSError) as exc:
            raise AlertDeliveryError(
                redact_delivery_error(f"SMTP 发送失败：{exc}", extra_secrets=secret_values),
                retryable=True,
            ) from exc
        finally:
            if client is not None:
                try:
                    client.quit()
                except Exception:
                    try:
                        client.close()
                    except Exception:
                        pass

    def send_test_channel(self, channel_id: str) -> dict[str, Any]:
        cid = _require_str(channel_id, "channelId", required=True, max_len=64)
        with self._lock:
            raw_ch = self._channels.get(cid)
            if raw_ch is None:
                raise AlertValidationError("未找到指定的推送通道", code="CHANNEL_NOT_FOUND")
            channel = copy.deepcopy(raw_ch)

        now_ms = self._now_ms()
        test_event = {
            "id": f"hub:test:{now_ms}",
            "ownerPluginId": "hub",
            "ownerLabel": "插件中心",
            "title": "外部告警通道连通性测试",
            "status": "succeeded",
            "stage": "测试",
            "detail": f"这是一条来自小米 NAS 插件中心的测试通知（通道：{channel['name']}）。",
            "error": None,
            "createdAtMs": now_ms,
            "updatedAtMs": now_ms,
            "finishedAtMs": now_ms,
        }
        secret_values = _extract_channel_secrets(channel)
        try:
            self._deliver_channel(channel, test_event)
            updated_ch = self._record_delivery_result(cid, ok=True, kind="test")
            return {
                "ok": True,
                "message": "测试告警发送成功",
                "deliveredAtMs": self._now_ms(),
                "channel": updated_ch,
            }
        except (AlertValidationError, AlertDeliveryError) as exc:
            err_msg = redact_delivery_error(str(exc), extra_secrets=secret_values)
            updated_ch = self._record_delivery_result(cid, ok=False, kind="test", error=err_msg)
            self._log_delivery_failure(cid, channel.get("kind", ""), err_msg, kind="test")
            return {
                "ok": False,
                "error": err_msg,
                "errorCode": getattr(exc, "code", "DELIVERY_FAILED"),
                "deliveredAtMs": self._now_ms(),
                "channel": updated_ch,
            }
        except Exception as exc:
            err_msg = redact_delivery_error(f"发送异常：{type(exc).__name__}", extra_secrets=secret_values)
            updated_ch = self._record_delivery_result(cid, ok=False, kind="test", error=err_msg)
            self._log_delivery_failure(cid, channel.get("kind", ""), err_msg, kind="test")
            return {
                "ok": False,
                "error": err_msg,
                "errorCode": "DELIVERY_FAILED",
                "deliveredAtMs": self._now_ms(),
                "channel": updated_ch,
            }

    def _log_delivery_failure(self, channel_id: str, channel_kind: str, error_msg: str, *, kind: str) -> None:
        if self._logger is None:
            return
        log_utils.log_event(
            self._logger,
            logging.WARNING,
            "alert_delivery_failed",
            channel_id=channel_id,
            channel_kind=channel_kind,
            delivery_kind=kind,
            error=redact_delivery_error(error_msg),
            persist=True,
        )

    def _prune_dedup_locked(self, now_mono: float) -> None:
        expired = [k for k, ts in self._dedup.items() if (now_mono - ts) >= self._dedup_cooldown_sec]
        for k in expired:
            self._dedup.pop(k, None)
        if len(self._dedup) > MAX_DEDUP_ENTRIES:
            ordered = sorted(self._dedup.items(), key=lambda kv: kv[1])
            for k, _ in ordered[: len(self._dedup) - MAX_DEDUP_ENTRIES]:
                self._dedup.pop(k, None)

    def match_channel_ids(self, event: dict[str, Any]) -> list[str]:
        status = str(event.get("status") or "")
        owner_id = str(event.get("ownerPluginId") or "")
        if status not in VALID_RULE_STATUSES:
            return []
        matched: list[str] = []
        with self._lock:
            for rule in self._rules.values():
                if not rule.get("enabled", True):
                    continue
                if status not in rule.get("statuses", ()):
                    continue
                sources = rule.get("sources", ())
                if "all" not in sources and owner_id not in sources:
                    continue
                for cid in rule.get("channelIds", ()):
                    ch = self._channels.get(cid)
                    if ch is not None and ch.get("enabled", True) and cid not in matched:
                        matched.append(cid)
        return matched

    def enqueue_notification(self, event: dict[str, Any]) -> int:
        """Non-blocking entry point invoked by NotificationCenter on terminal state transitions."""
        if not isinstance(event, dict):
            return 0
        status = str(event.get("status") or "")
        nid = str(event.get("id") or "")
        if status not in VALID_RULE_STATUSES or not nid:
            return 0

        channel_ids = self.match_channel_ids(event)
        if not channel_ids:
            return 0

        now_mono = self._monotonic_clock()
        to_enqueue: list[str] = []
        with self._lock:
            self._prune_dedup_locked(now_mono)
            for cid in channel_ids:
                dedup_key = (cid, nid, status)
                last_ts = self._dedup.get(dedup_key)
                if last_ts is not None and (now_mono - last_ts) < self._dedup_cooldown_sec:
                    continue
                self._dedup[dedup_key] = now_mono
                to_enqueue.append(cid)

        if not to_enqueue:
            return 0

        event_copy = copy.deepcopy(event)
        enqueued = 0
        with self._queue_cond:
            for cid in to_enqueue:
                if len(self._queue) >= self._max_queue_size:
                    # Drop oldest queued item to stay strictly bounded.
                    heapq.heappop(self._queue)
                self._seq += 1
                job = {
                    "channelId": cid,
                    "event": event_copy,
                    "attempt": 0,
                }
                heapq.heappush(self._queue, (now_mono, self._seq, job))
                enqueued += 1
            self._queue_cond.notify_all()
        return enqueued

    def _process_job(self, job: dict[str, Any]) -> None:
        cid = str(job["channelId"])
        event = job["event"]
        attempt = int(job.get("attempt", 0))

        with self._lock:
            raw_ch = self._channels.get(cid)
            if raw_ch is None or not raw_ch.get("enabled", True):
                return
            channel = copy.deepcopy(raw_ch)

        secret_values = _extract_channel_secrets(channel)
        try:
            self._deliver_channel(channel, event)
            self._record_delivery_result(cid, ok=True, kind="alert")
        except (AlertValidationError, AlertDeliveryError) as exc:
            err_msg = redact_delivery_error(str(exc), extra_secrets=secret_values)
            retryable = isinstance(exc, AlertDeliveryError) and exc.retryable
            if retryable and attempt < min(MAX_RETRY_ATTEMPTS, len(self._retry_backoff_secs)):
                delay = self._retry_backoff_secs[attempt]
                due = self._monotonic_clock() + delay
                with self._queue_cond:
                    if not self._stop_flag:
                        if len(self._queue) >= self._max_queue_size:
                            heapq.heappop(self._queue)
                        self._seq += 1
                        heapq.heappush(
                            self._queue,
                            (due, self._seq, {"channelId": cid, "event": event, "attempt": attempt + 1}),
                        )
                        self._queue_cond.notify_all()
                return
            self._record_delivery_result(cid, ok=False, kind="alert", error=err_msg)
            self._log_delivery_failure(cid, str(channel.get("kind") or ""), err_msg, kind="alert")
        except Exception as exc:
            err_msg = redact_delivery_error(f"发送异常：{type(exc).__name__}", extra_secrets=secret_values)
            self._record_delivery_result(cid, ok=False, kind="alert", error=err_msg)
            self._log_delivery_failure(cid, str(channel.get("kind") or ""), err_msg, kind="alert")

    def _worker_loop(self) -> None:
        while True:
            job: dict[str, Any] | None = None
            with self._queue_cond:
                while not self._stop_flag:
                    if not self._queue:
                        self._queue_cond.wait(timeout=1.0)
                        continue
                    due, _seq, _candidate = self._queue[0]
                    now = self._monotonic_clock()
                    if due <= now:
                        _due, _seq, job = heapq.heappop(self._queue)
                        break
                    self._queue_cond.wait(timeout=min(1.0, due - now))
                if self._stop_flag and job is None:
                    return
            if job is not None:
                self._process_job(job)

    def start(self) -> None:
        with self._queue_cond:
            if self._worker_thread is not None and self._worker_thread.is_alive():
                return
            self._stop_flag = False
            self._worker_thread = threading.Thread(
                target=self._worker_loop,
                name="hub-alert-dispatcher",
                daemon=True,
            )
            self._worker_thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        with self._queue_cond:
            self._stop_flag = True
            self._queue_cond.notify_all()
            thread = self._worker_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        with self._queue_cond:
            if self._worker_thread is thread and (thread is None or not thread.is_alive()):
                self._worker_thread = None

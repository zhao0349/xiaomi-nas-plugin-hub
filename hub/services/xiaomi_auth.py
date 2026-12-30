"""Pure Xiaomi response and URL helpers, non-identifying diagnostics, and account errors.

Authentication transport, service-specific exchanges, and account state
remain in their owning adapters.
"""

from __future__ import annotations

import email.utils
import ipaddress
import re
import time
import urllib.parse
from datetime import timezone
from typing import Any, Callable


class XiaomiAuthError(RuntimeError):
    """Structured domain error for Xiaomi account-related user-facing operations."""

    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def mask_user_id(user_id: str | int | None) -> str:
    raw = str(user_id or "")
    if not raw:
        return ""
    if len(raw) <= 4:
        return "*" * len(raw)
    return f"***{raw[-4:]}"


def is_retryable_login_http(status: int | None) -> bool:
    return status in (408, 429) or (status is not None and 500 <= status < 600)


def login_mi_code(value: Any) -> int | None:
    if type(value) is int:
        return value if -999999999 <= value <= 999999999 else None
    if isinstance(value, str) and re.fullmatch(r"-?[0-9]{1,9}", value):
        return int(value)
    return None


def is_non_public_ip_literal(hostname: str) -> bool:
    try:
        addr = ipaddress.ip_address(hostname.strip("[]"))
        addr = getattr(addr, "ipv4_mapped", None) or addr
        return (not addr.is_global) or addr.is_multicast
    except ValueError:
        return False


def is_allowed_xiaomi_https_url(url: str) -> bool:
    """Allow only HTTPS URLs pointing to official Xiaomi / Mi domains."""
    try:
        parsed = urllib.parse.urlsplit(url)
        port = parsed.port
    except ValueError:
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    if parsed.scheme != "https" or not host or port not in (None, 443) or parsed.username is not None or parsed.password is not None:
        return False
    if is_non_public_ip_literal(host):
        return False
    return (
        host == "xiaomi.com"
        or host.endswith(".xiaomi.com")
        or host == "mi.com"
        or host.endswith(".mi.com")
    )


def strip_xiaomi_prefix(raw: bytes | str) -> str:
    """Decode Xiaomi's optional anti-JSON-hijacking prefix before parsing a response."""
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
    return text.removeprefix("&&&START&&&").strip()


def log_poll_changes(emit: Callable[..., None]) -> Callable[..., None]:
    """Emit transitions once per polling loop, ignoring changing response headers."""
    previous = None

    def log(outcome: str, *, http: int | None = None, mi_code: Any = None, headers: Any = None,
            err_code: str | None = None, **flags: bool) -> None:
        nonlocal previous
        flags = {k: v for k, v in flags.items() if k in _LOGIN_LOG_FLAGS and type(v) is bool}
        key = (outcome, http, login_mi_code(mi_code), err_code, tuple(sorted(flags.items())))
        if key != previous:
            previous = key
            emit(outcome=outcome, http=http, mi_code=mi_code, headers=headers, err_code=err_code, **flags)

    return log


def http_date_timestamp(raw_value: Any) -> float | None:
    """Parse an HTTP/cookie date, treating timezone-less legacy formats as UTC."""
    if not isinstance(raw_value, str) or not raw_value.strip():
        return None
    try:
        dt = email.utils.parsedate_to_datetime(raw_value)
        if dt is None:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def response_date_timestamp(headers: Any) -> float | None:
    if headers is None:
        return None
    if hasattr(headers, "get_all"):
        values = headers.get_all("Date") or []
    elif isinstance(headers, dict):
        values = [v for k, v in headers.items() if str(k).lower() == "date"]
    else:
        values = []
    # Duplicate Date headers are ambiguous. Fall back to local time instead of
    # choosing an arbitrary timestamp.
    if len(values) != 1 or not isinstance(values[0], str) or len(values[0]) > 100:
        return None
    return http_date_timestamp(values[0])


def login_clock_delta(headers: Any) -> int | None:
    """Return bounded server-minus-local seconds, never the original Date value."""
    server_ts = response_date_timestamp(headers)
    if server_ts is None:
        return None
    return int(max(-31557600, min(31557600, server_ts - time.time())))


_LOGIN_LOG_MODES = frozenset({"qr", "password", "import", "unknown"})
_LOGIN_LOG_STAGES = frozenset({
    "init", "qr_url", "qr_image", "poll", "terminal", "submit", "captcha_image",
    "captcha_refresh", "identity_list", "identity_preflight", "identity_send",
    "identity_verify", "identity_push_poll", "finish",
    "api_start", "api_status", "api_cancel", "api_verify", "api_refresh",
    "api_twofa_select", "api_twofa_status", "api_import",
    "finalize_begin", "cloud_renew", "cloud_check", "finalize_done",
    "renew_pc", "renew_api_entry", "renew_api",
})
_LOGIN_LOG_OUTCOMES = frozenset({
    "started", "ok", "waiting", "challenge", "failed", "expired", "cancelled", "timeout",
})
_LOGIN_LOG_FLAGS = frozenset({
    "params_present", "qr_present", "poll_present", "image_present",
    "identity_present", "pass_credential_present", "cloud_credential_present",
    "location_present", "challenge_present", "state_header_present",
    "supplied_flow", "reused_flow", "captcha_present", "relogin_requested",
    "renew_required",
})
_LOGIN_LOG_ERRORS = frozenset({
    "NETWORK_ERROR", "QR_INIT_FAILED", "QR_FLOW_NOT_FOUND", "QR_EXPIRED",
    "QR_POLL_FAILED", "QR_IMAGE_FAILED", "QR_LOGIN_FAILED",
    "UNTRUSTED_ENDPOINT", "UNTRUSTED_REDIRECT", "LOGIN_INVALID_INPUT",
    "LOGIN_INIT_FAILED", "LOGIN_FAILED", "LOGIN_INCOMPLETE",
    "LOGIN_FLOW_NOT_FOUND", "LOGIN_FLOW_BUSY", "LOGIN_FLOW_EXPIRED",
    "LOGIN_TOO_MANY_FLOWS", "LOGIN_CAPTCHA_FETCH_FAILED", "LOGIN_RESPONSE_INVALID",
    "LOGIN_INVALID_CODE", "LOGIN_2FA_WRONG", "LOGIN_2FA_UNSUPPORTED",
    "LOGIN_2FA_SEND_FAILED", "LOGIN_CAPTCHA_FAILED", "CAPTCHA_REFRESH_FAILED",
    "CREDENTIALS_INVALID", "CREDENTIALS_PARSE_FAILED", "AUTH_MISSING_USER",
    "AUTH_RENEW_FAILED", "AUTH_CHECK_FAILED", "AUTH_EXPIRED",
    "ACCOUNT_NOT_FOUND", "ACCOUNT_ALREADY_EXISTS", "RELOGIN_USER_MISMATCH", "FORBIDDEN",
    "UNSUPPORTED_MEDIA_TYPE", "INVALID_BODY_LENGTH", "BODY_TOO_LARGE",
    "INVALID_JSON", "INTERNAL_ERROR", "OTHER_ERROR", "INVALID_RESPONSE",
})


def login_stage_fields(
    *,
    mode: str,
    stage: str,
    http: Any = None,
    mi_code: Any = None,
    err_code: Any = None,
    outcome: str | None = None,
    headers: Any = None,
    **facts: Any,
) -> dict[str, Any] | None:
    """Collect only enumerated, non-identifying diagnostic facts.

    Unknown stages are not logged. Callers may add their own explicitly
    sanitized adapter-local fields after this common filtering step.
    """
    if not isinstance(stage, str) or stage not in _LOGIN_LOG_STAGES:
        return None
    fields: dict[str, Any] = {
        "mode": mode if isinstance(mode, str) and mode in _LOGIN_LOG_MODES else "unknown",
        "stage": stage,
        "outcome": outcome if isinstance(outcome, str) and outcome in _LOGIN_LOG_OUTCOMES else None,
        "http_status": http if type(http) is int and 100 <= http <= 599 else None,
        "mi_code": login_mi_code(mi_code),
        "err_code": (
            err_code if isinstance(err_code, str) and err_code in _LOGIN_LOG_ERRORS else "OTHER_ERROR"
        ) if err_code is not None else None,
        "server_clock_delta_sec": login_clock_delta(headers),
    }
    fields.update({name: value for name, value in facts.items() if name in _LOGIN_LOG_FLAGS and type(value) is bool})
    return fields

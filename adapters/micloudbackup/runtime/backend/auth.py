"""Xiaomi Passport / i.mi.com auth, cookie safety, QR/password login, and cold renewal."""

from __future__ import annotations

import base64
import email.utils
import hashlib
import ipaddress
import json
import logging
import math
import re
import shlex
import socket
import ssl
import threading
import time
import http.client
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import timezone
from typing import Any, Callable, Iterator

try:
    from hub import log_utils as _auth_log_utils
except ImportError:  # pragma: no cover - isolated auth harness
    _auth_log_utils = None  # type: ignore[assignment]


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


_IDENTITY_FLAG_SMS = 4
_IDENTITY_FLAG_EMAIL = 8
_IDENTITY_FLAG_TRUST_DEVICE = 33554432
_IDENTITY_SUPPORTED_FLAGS = frozenset({
    _IDENTITY_FLAG_SMS,
    _IDENTITY_FLAG_EMAIL,
    _IDENTITY_FLAG_TRUST_DEVICE,
})
_IDENTITY_PREFERENCE_ORDER = (
    _IDENTITY_FLAG_TRUST_DEVICE,
    _IDENTITY_FLAG_SMS,
    _IDENTITY_FLAG_EMAIL,
)
_IDENTITY_KNOWN_UPSTREAM_FLAGS = frozenset({
    1,
    4,
    8,
    16,
    524288,
    2097152,
    4194304,
    33554432,
    67108864,
    134217728,
    268435456,
    536870912,
    1073741824,
    2147483648,
    4294967296,
    8589934592,
    2199023255552,
})
_IDENTITY_MAX_OPTIONS = 24
_IDENTITY_MAX_FLAG = 1 << 44
_TWOFA_PUSH_TTL_SEC = 300.0
_TWOFA_PUSH_SWITCH_WAIT_SEC = 20.0
_TWOFA_COMPLETED_TTL_SEC = 120.0

def _login_mi_code(value: Any) -> int | None:
    if type(value) is int:
        return value if -999999999 <= value <= 999999999 else None
    if isinstance(value, str) and re.fullmatch(r"-?[0-9]{1,9}", value):
        return int(value)
    return None


def _identity_factor_id(value: Any) -> int | None:
    """Accept official Xiaomi identity bitmask width up to 1<<44."""
    return value if type(value) is int and 0 < value <= _IDENTITY_MAX_FLAG else None


def _logged_identity_factor_id(value: Any) -> int | None:
    """Expand only known upstream flags or single-bit IDs in logs; never log OTP-sized ints."""
    factor = _identity_factor_id(value)
    if factor is None:
        return None
    return factor if (factor in _IDENTITY_KNOWN_UPSTREAM_FLAGS or (factor & (factor - 1)) == 0) else None


def _identity_method_candidates(payload: dict[str, Any]) -> tuple[list[int], dict[str, Any]]:
    raw_flag = payload.get("flag")
    flag = _identity_factor_id(raw_flag)
    malformed = raw_flag is not None and flag is None
    raw_options = payload.get("options")
    options: set[int] = set()
    if raw_options is not None:
        if not isinstance(raw_options, list) or len(raw_options) > _IDENTITY_MAX_OPTIONS:
            malformed = True
        else:
            for value in raw_options:
                factor = _identity_factor_id(value)
                if factor is None:
                    malformed = True
                else:
                    options.add(factor)

    advertised = options | ({flag} if flag is not None else set())
    hide_sms = bool(payload.get("showFastUpdateEmailLink"))
    candidates: list[int] = []
    if not malformed:
        if flag in _IDENTITY_SUPPORTED_FLAGS and not (hide_sms and flag == _IDENTITY_FLAG_SMS):
            candidates.append(flag)
        for factor in _IDENTITY_PREFERENCE_ORDER:
            if hide_sms and factor == _IDENTITY_FLAG_SMS:
                continue
            if factor in options and factor not in candidates:
                candidates.append(factor)
    facts = {
        "identity_flag": flag,
        "identity_options": sorted(options),
        "identity_known_count": len(advertised & _IDENTITY_SUPPORTED_FLAGS),
        "identity_unknown_count": len(advertised - _IDENTITY_SUPPORTED_FLAGS),
        "identity_malformed": malformed,
    }
    return candidates, facts


def _format_password_login_error(res: dict[str, Any]) -> tuple[str, str, int]:
    """Map Xiaomi /pass/serviceLoginAuth2 error codes using official zh-CN copy."""
    code = _login_mi_code(res.get("code"))
    if code == 70016:
        return "LOGIN_FAILED", "账号或密码错误，请检查后重试", 401
    if code == 20003:
        return "LOGIN_FAILED", "小米账号不存在，请检查账号拼写", 401
    if code == 70002:
        return "LOGIN_FAILED", "该账号未设置登录密码，请改用扫码登录或先在小米官网设置密码", 401
    if code in (350008, 410081000):
        return "LOGIN_FAILED", "此小米账号已被冻结或封禁，暂时无法登录", 403
    if code in (87001, 70014, 1200212):
        return "LOGIN_FAILED", "图形验证码错误或已过期，请重新登录", 400
    if code in (20024, 10027, 85005, 100001):
        return "LOGIN_FAILED", "登录尝试过于频繁，请稍后再试或改用扫码登录", 429
    if code in (70006, 88205):
        return "LOGIN_FAILED", "邮箱格式错误，请检查后重试", 400
    if code in (70008, 200001, 200004):
        return "LOGIN_FAILED", "手机号格式不正确，请确认填写的号码正确无误", 400
    if code == 70009:
        return "LOGIN_FAILED", "请输入手机号、邮箱或小米 ID", 400
    if code == 66109:
        return "LOGIN_FAILED", "手机号不支持物联卡", 400
    if code == 21301:
        return "LOGIN_FAILED", "登录页面停留时间过长，请重新提交账号密码登录", 401
    if code in (21314, 21317, 21327, 24017):
        return "LOGIN_FAILED", "登录验证信息已过期，请重新登录", 401
    if code == 10009:
        return "LOGIN_FAILED", "小米登录服务繁忙，请稍后再试", 502
    if code == 10012:
        return "LOGIN_FAILED", "登录请求无效，请重新提交登录", 400
    if code in (10017, 20014, 110045011, 66108, 1200258):
        return "LOGIN_FAILED", "登录参数无效，请重新提交登录", 400
    if code in (10001, 550015011, 550025000, 550035000, 5200605):
        return "LOGIN_FAILED", f"小米登录服务暂时异常（code={code}），请稍后再试", 502
    if code == 70084:
        return "LOGIN_FAILED", "小米账号服务提示客户端版本受限，请改用扫码登录", 400
    desc = str(res.get("desc") or "").strip()
    if desc and code is not None:
        return "LOGIN_FAILED", f"登录失败：{desc}（code={code}）", 401
    if desc:
        return "LOGIN_FAILED", f"登录失败：{desc}", 401
    return "LOGIN_FAILED", f"登录失败（code={code}）", 401


def _extract_wait_seconds(values: Any) -> int | None:
    if not isinstance(values, dict):
        return None
    raw = values.get("wt")
    wt = _login_mi_code(raw)
    if wt is not None and 0 < wt <= 86400:
        return wt
    return None


def _format_identity_error(
    code: int | None,
    *,
    stage: str,
    channel: str = "",
    values: Any = None,
) -> tuple[str, str, int]:
    """Map Xiaomi /identity/* error codes using official zh-CN copy."""
    if code in (20024, 1006):
        wt = _extract_wait_seconds(values)
        wait_hint = f"（约 {wt} 秒后可重试）" if wt else ""
        if stage == "send":
            return (
                "LOGIN_2FA_SEND_FAILED",
                f"验证码发送过于频繁，请稍后再试{wait_hint}（可切换其他验证方式或改用扫码登录，code={code}）",
                429,
            )
        return "LOGIN_RESPONSE_INVALID", f"操作过于频繁，请稍后再试{wait_hint}（code={code}）", 429
    if code == 70022:
        target = "邮件" if channel == "email" else "短信"
        err_code = "LOGIN_2FA_SEND_FAILED" if stage == "send" else "LOGIN_RESPONSE_INVALID"
        return (
            err_code,
            f"今天发送验证{target}的次数已达上限，请换用其他验证方式或改用扫码登录（code=70022）",
            429,
        )
    if code in (1200210, 20332):
        err_code = "LOGIN_2FA_SEND_FAILED" if stage == "send" else "LOGIN_RESPONSE_INVALID"
        return (
            err_code,
            f"发送验证信息次数已达今日上限，请次日再试或改用扫码登录（code={code}）",
            429,
        )
    if code == 10023:
        err_code = (
            "LOGIN_2FA_WRONG"
            if stage == "verify"
            else ("LOGIN_2FA_SEND_FAILED" if stage == "send" else "LOGIN_RESPONSE_INVALID")
        )
        return (
            err_code,
            "错误次数过多，为保护账号安全，请换用其他验证方式或一天后再试（code=10023）",
            429,
        )
    if stage == "verify" and code in (70014, 70016, 70001, 100005, 100006):
        return "LOGIN_2FA_WRONG", f"二次验证码错误或已过期，请核对后重试（code={code}）", 400
    if stage == "verify" and code == 70012:
        return "LOGIN_INVALID_CODE", "请输入二次验证码", 400
    if code in (87001, 20031):
        err_code = "LOGIN_2FA_SEND_FAILED" if stage == "send" else "LOGIN_RESPONSE_INVALID"
        return (
            err_code,
            f"小米身份验证要求额外人机校验（code={code}），请切换其他验证方式或改用扫码登录",
            400,
        )
    if code in (21307, 1007, 24017, 21317):
        return "LOGIN_FLOW_NOT_FOUND", f"验证会话或链接已过期，请重新提交账号密码登录（code={code}）", 404
    if code == 24018:
        return "LOGIN_FAILED", "验证失败，请确认登录的账号一致后重试（code=24018）", 400
    if code == 21301:
        return "LOGIN_RESPONSE_INVALID", "身份认证失败，请重新登录（code=21301）", 502
    if code == 21305:
        return "LOGIN_RESPONSE_INVALID", "身份验证缺少必要参数，请重新登录（code=21305）", 502
    if code in (10025, 10008, 10017):
        return "LOGIN_RESPONSE_INVALID", f"身份验证参数异常，请重新登录（code={code}）", 502
    if code == 10012:
        return "LOGIN_RESPONSE_INVALID", "身份验证请求无效，请重新登录（code=10012）", 502
    if code in (10001, 10003, 10011, 550025000):
        return "LOGIN_RESPONSE_INVALID", f"小米身份验证服务暂时异常（code={code}），请稍后重试", 502
    if code == 90003:
        return "LOGIN_RESPONSE_INVALID", "验证未通过，请稍后再试或切换其他验证方式（code=90003）", 400
    detail = f"（code={code}）" if code is not None else ""
    if stage == "send":
        return "LOGIN_2FA_SEND_FAILED", f"小米未确认已发送二次验证码{detail}，可切换其他验证方式或改用扫码登录", 502
    if stage == "verify":
        return "LOGIN_2FA_WRONG", f"二次验证码错误或已过期{detail}", 400
    if stage == "preflight":
        return "LOGIN_RESPONSE_INVALID", f"小米未完成此验证方式的准备{detail}，请重试或改用扫码登录", 502
    return "LOGIN_RESPONSE_INVALID", f"小米身份验证请求未正常完成{detail}，请重试", 502


_QR_EXPIRED_CODES = (70008, 70024, 70031)


def _format_qr_poll_error(code: int) -> str:
    if code in _QR_EXPIRED_CODES:
        return "二维码已过期，请刷新后重新扫描"
    if code == 350008:
        return "此小米账号已被冻结，暂时无法登录"
    if code in (20024, 85005, 100001):
        return "操作过于频繁，请稍后再试"
    if code in (21314, 21317, 21327, 24017):
        return "扫码验证信息已过期，请刷新二维码重试"
    if code in (10001, 10003, 10011, 550025000):
        return f"小米登录服务暂时异常（code={code}），请稍后重试"
    return f"扫码登录未完成（code={code}）"


def _login_clock_delta(headers: Any) -> int | None:
    """Return bounded server-minus-local seconds, never the original Date value."""
    server_ts = _response_date_timestamp(headers)
    if server_ts is None:
        return None
    return int(max(-31557600, min(31557600, server_ts - time.time())))


def log_login_stage(
    logger: logging.Logger | None,
    *,
    mode: str,
    stage: str,
    http: Any = None,
    mi_code: Any = None,
    err_code: Any = None,
    outcome: str | None = None,
    headers: Any = None,
    **facts: Any,
) -> None:
    """Log only enumerated login stages and non-identifying diagnostic facts."""
    if logger is None or _auth_log_utils is None or not isinstance(stage, str) or stage not in _LOGIN_LOG_STAGES:
        return
    fields: dict[str, Any] = {
        "mode": mode if isinstance(mode, str) and mode in _LOGIN_LOG_MODES else "unknown",
        "stage": stage,
        "outcome": outcome if isinstance(outcome, str) and outcome in _LOGIN_LOG_OUTCOMES else None,
        "http_status": http if type(http) is int and 100 <= http <= 599 else None,
        "mi_code": _login_mi_code(mi_code),
        "err_code": (
            err_code if isinstance(err_code, str) and err_code in _LOGIN_LOG_ERRORS else "OTHER_ERROR"
        ) if err_code is not None else None,
        "server_clock_delta_sec": _login_clock_delta(headers),
    }
    fields.update({name: value for name, value in facts.items() if name in _LOGIN_LOG_FLAGS and type(value) is bool})
    if stage == "identity_list":
        fields["identity_flag"] = _logged_identity_factor_id(facts.get("identity_flag"))
        options = facts.get("identity_options")
        if (
            isinstance(options, list)
            and len(options) <= _IDENTITY_MAX_OPTIONS
            and all(_identity_factor_id(value) is not None for value in options)
        ):
            enum_ids = [value for value in options if _logged_identity_factor_id(value) is not None]
            fields["identity_options"] = ",".join(map(str, enum_ids)) or "none"
        for name in ("identity_known_count", "identity_unknown_count"):
            count = facts.get(name)
            if type(count) is int and 0 <= count <= _IDENTITY_MAX_OPTIONS + 1:
                fields[name] = count
        if type(facts.get("identity_malformed")) is bool:
            fields["identity_malformed"] = facts["identity_malformed"]
    if (
        stage in ("identity_list", "identity_preflight", "identity_send", "identity_verify", "identity_push_poll")
        and "identity_selected" in facts
    ):
        selected = _identity_factor_id(facts["identity_selected"])
        fields["identity_selected"] = selected if selected in _IDENTITY_SUPPORTED_FLAGS else "none"
    # Explicit persistence ensures the diagnostic survives a reboot even for successful
    # upstream responses; call sites must log transitions, not every long-poll iteration.
    level = logging.INFO
    if outcome in ("failed", "expired"):
        level = logging.ERROR if (fields["http_status"] or 0) >= 500 else logging.WARNING
    _auth_log_utils.log_event(
        logger,
        level,
        "login_stage",
        persist=True,
        **fields,
    )


DEFAULT_ORIGIN = "https://i.mi.com"
ACCOUNT_BASE = "https://account.xiaomi.com"
PASSPORT_PREFIX = "&&&START&&&"
_PC_SILENT_LOGIN_CALLBACK_QUERY = (
    "callback=https%3A%2F%2Fi.mi.com%2Fsts%3Fsign%3DFFBBANTmX8sZr7uMrJWjMRfR0TU%253D"
    "%26followup%3Dhttps%253A%252F%252Fi.mi.com%252FsilentLogin"
)
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36"
)
PC_SILENT_LOGIN_URL = (
    "https://account.xiaomi.com/pass/serviceLogin"
    "?callback=https%3A%2F%2Fi.mi.com%2Fsts%3Fsign%3DFFBBANTmX8sZr7uMrJWjMRfR0TU%253D"
    "%26followup%3Dhttps%253A%252F%252Fi.mi.com%252FsilentLogin"
    "&sid=i.mi.com&_bal=true&checkSafePhone=false&_snsNone=true&_showQr=false&_locale=zh_CN"
)
MAX_REDIRECTS = 8
MAX_QR_IMAGE_BYTES = 256 * 1024
MAX_CONCURRENT_FLOWS = 8
PASSWORD_FLOW_TTL_SEC = 600.0
RENEW_COOLDOWN_SEC = 60.0


class MiCloudError(RuntimeError):
    """Structured domain error returned to the WSGI handler."""

    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


class _TicketSendRefused(MiCloudError):
    """A known sending restriction, not evidence of a consumed prior ticket."""


def is_retryable_login_http(status: int | None) -> bool:
    return status in (408, 429) or (status is not None and 500 <= status < 600)


def renewal_succeeded(result: dict[str, Any]) -> bool:
    if result.get("kind") == "network_error":
        raise MiCloudError("NETWORK_ERROR", "小米登录服务暂时不可用，请稍后重试", 502)
    return bool(result.get("ok"))


def _is_ip_non_public(hostname: str) -> bool:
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
    if _is_ip_non_public(host):
        return False
    return (
        host == "xiaomi.com"
        or host.endswith(".xiaomi.com")
        or host == "mi.com"
        or host.endswith(".mi.com")
    )


def _is_account_host(host: str) -> bool:
    """Return True only for account.xiaomi.com or its subdomains."""
    normalized = host.lower().rstrip(".")
    return normalized == "account.xiaomi.com" or normalized.endswith(".account.xiaomi.com")


def _has_forbidden_login_url_chars(raw: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 or ch == "\\" for ch in raw)


def _resolve_login_url(raw_url: str, account_base: str, allow_url_fn: Callable[[str], bool],
                       err_msg: str, *, account_service_only: bool = False) -> str:
    # Validate the original text, before urljoin/urlsplit can remove controls.
    raw = str(raw_url or "")
    if not raw.strip() or _has_forbidden_login_url_chars(raw):
        raise MiCloudError("UNTRUSTED_ENDPOINT", err_msg, 502)
    try:
        url = urllib.parse.urljoin(f"{account_base}/", raw.strip())
        parsed = urllib.parse.urlsplit(url)
        allowed = (allow_url_fn(url) and parsed.username is None and parsed.password is None
                   and (not account_service_only or _is_account_host(parsed.hostname or "")))
    except (TypeError, ValueError):
        allowed = False
    if not allowed:
        raise MiCloudError("UNTRUSTED_ENDPOINT", err_msg, 502)
    return url


_CURL_OPTIONS_WITH_ARG = frozenset(
    {
        "-H",
        "--header",
        "-b",
        "--cookie",
        "-X",
        "--request",
        "-d",
        "--data",
        "--data-raw",
        "--data-binary",
        "--data-urlencode",
        "--data-ascii",
        "-A",
        "--user-agent",
        "-e",
        "--referer",
        "-u",
        "--user",
        "-o",
        "--output",
        "-F",
        "--form",
        "-x",
        "--proxy",
        "--resolve",
        "--connect-to",
    }
)


def _extract_curl_target_host(tokens: list[str], normalized: str) -> str:
    """Extract the target request hostname from a parsed or raw cURL command."""
    target_url = ""
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in ("--url", "-Uri", "-uri") and i + 1 < len(tokens):
            target_url = tokens[i + 1]
            break
        if tok.startswith("--url="):
            target_url = tok.split("=", 1)[1]
            break
        if tok in _CURL_OPTIONS_WITH_ARG and i + 1 < len(tokens):
            i += 2
            continue
        if tok.startswith(("http://", "https://")):
            target_url = tok
            break
        i += 1
    if not target_url:
        prefix = re.split(
            r"(?:^|\s)(?:-H|--header|-b|--cookie)\s|\bcookie\s*:",
            normalized,
            maxsplit=1,
            flags=re.I,
        )[0]
        match = re.search(r"https?://[^\s'\"<>]+", prefix, re.I)
        if match:
            target_url = match.group(0)
    if not target_url:
        return ""
    try:
        parsed = urllib.parse.urlsplit(target_url)
    except ValueError:
        return ""
    return (parsed.hostname or "").lower().rstrip(".")


def is_allowed_download_https_url(url: str, *, allow_insecure_test: bool = False) -> bool:
    """Validate media block CDN URLs (public HTTP/HTTPS on standard ports in production)."""
    try:
        parsed = urllib.parse.urlsplit(url)
        port = parsed.port
    except ValueError:
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        return False
    if allow_insecure_test:
        return parsed.scheme in ("http", "https")
    if parsed.scheme == "https":
        if port not in (None, 443):
            return False
    elif parsed.scheme == "http":
        if port not in (None, 80):
            return False
    else:
        return False
    if host in ("localhost", "localhost.localdomain") or host.endswith(
        (".localhost", ".local", ".internal", ".lan", ".home", ".arpa")
    ):
        return False
    if _is_ip_non_public(host):
        return False
    return True


def strip_xiaomi_prefix(raw: bytes | str) -> str:
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
    if text.startswith(PASSPORT_PREFIX):
        text = text[len(PASSPORT_PREFIX) :]
    return text.strip()


def _raw_set_cookie_headers(headers: Any) -> list[str]:
    if headers is None:
        return []
    values = headers.get_all("Set-Cookie") if hasattr(headers, "get_all") else None
    if values is None:
        if isinstance(headers, dict):
            out: list[str] = []
            for k, v in headers.items():
                if k.lower() == "set-cookie":
                    if isinstance(v, list):
                        out.extend(str(x) for x in v)
                    else:
                        out.append(str(v))
            return out
        return []
    return [str(x) for x in values]


def _http_date_timestamp(raw_value: Any) -> float | None:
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


def _response_date_timestamp(headers: Any) -> float | None:
    if headers is None:
        return None
    if hasattr(headers, "get_all"):
        values = headers.get_all("Date") or []
    elif isinstance(headers, dict):
        values = [v for k, v in headers.items() if str(k).lower() == "date"]
    else:
        values = []
    # Duplicate Date headers are ambiguous. Fall back to local time instead of
    # choosing one and possibly accepting a server-expired cookie.
    if len(values) != 1 or not isinstance(values[0], str) or len(values[0]) > 100:
        return None
    return _http_date_timestamp(values[0])


def _cookie_reference_timestamp(headers: Any) -> float:
    server_ts = _response_date_timestamp(headers)
    return time.time() if server_ts is None else server_ts


def _is_expired_set_cookie(name: str, value: str, attrs: str, *, now_ts: float | None = None) -> bool:
    if not name or not value:
        return True
    if value.upper() == "EXPIRED":
        return True
    now = time.time() if now_ts is None else now_ts
    positive_max_age = False
    expired_by_date = False
    for attr in attrs.split(";"):
        piece = attr.strip()
        if not piece or "=" not in piece:
            continue
        ak, av = piece.split("=", 1)
        ak_low = ak.strip().lower()
        av_clean = av.strip()
        if ak_low == "max-age":
            try:
                if int(av_clean) <= 0:
                    return True
                # Do not weaken an Expires clear because of a malformed age.
                if re.fullmatch(r"[0-9]+", av_clean):
                    positive_max_age = True
            except ValueError:
                pass
        elif ak_low == "expires":
            expires_ts = _http_date_timestamp(av_clean)
            if expires_ts is not None:
                # Keep filtering historical clear dates even on a device with
                # an uninitialized RTC. Expiry dates through 1980-01-01
                # cannot represent an active modern Xiaomi login session.
                if expires_ts <= now or expires_ts <= 315532800:
                    expired_by_date = True
    # A valid positive Max-Age takes precedence over Expires (RFC 6265).
    # Explicit clears still win if the response has conflicting Max-Age fields.
    return expired_by_date and not positive_max_age


def _set_cookie_updates(headers: Any) -> Iterator[tuple[str, str, str]]:
    """Yield sets and clears in wire order; an empty value represents a clear."""
    reference_ts = _cookie_reference_timestamp(headers)
    for sc in _raw_set_cookie_headers(headers):
        parts = sc.split(";", 1)
        first = parts[0].strip()
        attrs = parts[1] if len(parts) > 1 else ""
        if "=" not in first:
            continue
        name, value = first.split("=", 1)
        name = name.strip()
        value = value.strip()
        if name:
            yield name, "" if _is_expired_set_cookie(name, value, attrs, now_ts=reference_ts) else value, attrs


def find_expired_set_cookies(headers: Any) -> list[str]:
    return list(dict.fromkeys(name for name, value, _ in _set_cookie_updates(headers) if not value))


def parse_set_cookie_pairs(headers: Any) -> dict[str, str]:
    """Parse Set-Cookie, comparing Expires against response Date when available."""
    return {name: value for name, value, _ in _set_cookie_updates(headers) if value}


def _cookie_scope(url: urllib.parse.SplitResult, attrs: str) -> tuple[str, str] | None:
    host = (url.hostname or "").lower()
    domain = host
    path = url.path.rpartition("/")[0] or "/"
    for attribute in attrs.split(";"):
        key, _, value = attribute.strip().partition("=")
        if key.lower() == "domain" and value:
            domain = value.strip().lower().lstrip(".")
        elif key.lower() == "path" and value.strip().startswith("/"):
            path = value.strip()
    return (domain, path) if host == domain or host.endswith("." + domain) else None


def _apply_qr_cookies(
    cookies: dict[str, str],
    scopes: dict[str, tuple[str, str]],
    url: str,
    headers: Any,
) -> None:
    """Track only this QR flow's server-issued cookies; do not clear across scopes."""
    parsed = urllib.parse.urlsplit(url)
    for name, value, attrs in _set_cookie_updates(headers):
        scope = _cookie_scope(parsed, attrs)
        if scope is None:
            continue
        if value:
            cookies[name] = value
            scopes[name] = scope
        elif scopes.get(name) == scope:
            cookies.pop(name, None)
            scopes.pop(name, None)


def format_cookie_header(cookies: dict[str, str]) -> str:
    return "; ".join(f"{k}={v}" for k, v in cookies.items() if v)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        return None


def default_http_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    data: bytes | None = None,
    timeout: float = 30.0,
) -> tuple[int, Any, bytes]:
    req_headers = {"User-Agent": DEFAULT_UA}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    opener = urllib.request.build_opener(_NoRedirectHandler())
    try:
        resp = opener.open(req, timeout=timeout)
        try:
            return resp.status, resp.headers, resp.read()
        finally:
            resp.close()
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, exc.headers, exc.read()
        finally:
            exc.close()


def _format_network_exc(exc: BaseException) -> str:
    if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, BaseException):
        return f"{type(exc).__name__}({type(exc.reason).__name__})"
    return type(exc).__name__


class _KeepAliveHttpsPool:
    """Thread-safe HTTP/1.1 keep-alive connection pool for read-only HTTPS GET requests."""

    _STALE_SOCKET_ERRORS = (
        http.client.RemoteDisconnected,
        http.client.BadStatusLine,
        ConnectionResetError,
        ConnectionAbortedError,
        BrokenPipeError,
        ssl.SSLEOFError,
    )

    def __init__(self, *, max_per_host: int = 4, idle_ttl: float = 30.0) -> None:
        self._lock = threading.Lock()
        self._idle: dict[tuple[str, int], list[tuple[http.client.HTTPSConnection, float]]] = {}
        self._ssl_ctx = ssl.create_default_context()
        self._closed = False
        self._max_per_host = max(1, int(max_per_host))
        self._idle_ttl = max(1.0, float(idle_ttl))

    def _pop_idle(self, key: tuple[str, int], now: float) -> http.client.HTTPSConnection | None:
        expired: list[http.client.HTTPSConnection] = []
        chosen: http.client.HTTPSConnection | None = None
        with self._lock:
            bucket = self._idle.get(key)
            if bucket:
                while bucket:
                    conn, returned_at = bucket.pop()
                    if (now - returned_at) <= self._idle_ttl and conn.sock is not None:
                        chosen = conn
                        break
                    expired.append(conn)
                if not bucket:
                    self._idle.pop(key, None)
        for conn in expired:
            try:
                conn.close()
            except Exception:
                pass
        return chosen

    def _return_idle(self, key: tuple[str, int], conn: http.client.HTTPSConnection) -> None:
        evicted: list[http.client.HTTPSConnection] = []
        should_close = False
        with self._lock:
            if self._closed:
                should_close = True
            else:
                bucket = self._idle.setdefault(key, [])
                bucket.append((conn, time.monotonic()))
                while len(bucket) > self._max_per_host:
                    old_conn, _ = bucket.pop(0)
                    evicted.append(old_conn)
        if should_close:
            try:
                conn.close()
            except Exception:
                pass
        for old_conn in evicted:
            try:
                old_conn.close()
            except Exception:
                pass

    def request(
        self,
        url: str,
        *,
        method: str = "GET",
        headers: dict[str, str] | None = None,
        data: bytes | None = None,
        timeout: float = 30.0,
    ) -> tuple[int, Any, bytes]:
        parsed = urllib.parse.urlsplit(url)
        proxies = urllib.request.getproxies()
        with self._lock:
            closed = self._closed
        if (
            closed
            or parsed.scheme.lower() != "https"
            or not parsed.hostname
            or proxies.get("https")
            or proxies.get("all")
        ):
            return default_http_request(url, method=method, headers=headers, data=data, timeout=timeout)

        host = parsed.hostname
        port = parsed.port or 443
        key = (host.lower(), port)
        target = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
        upper_method = method.upper()
        req_headers = {"User-Agent": DEFAULT_UA, "Connection": "keep-alive"}
        for name, value in (headers or {}).items():
            req_headers["Connection" if name.lower() == "connection" else name] = value
        if upper_method != "GET":
            req_headers["Connection"] = "close"
        allow_reuse = upper_method == "GET" and "close" not in {
            part.strip().lower() for part in req_headers["Connection"].split(",")
        }

        for attempt in range(2):
            reused = False
            conn: http.client.HTTPSConnection | None = None
            if attempt == 0 and allow_reuse:
                conn = self._pop_idle(key, time.monotonic())
                if conn is not None:
                    reused = True
                    conn.timeout = timeout
                    try:
                        if conn.sock is not None:
                            conn.sock.settimeout(timeout)
                    except OSError:
                        try:
                            conn.close()
                        except Exception:
                            pass
                        conn = None
                        reused = False
            if conn is None:
                conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=self._ssl_ctx)

            try:
                conn.request(upper_method, target, body=data, headers=req_headers)
                resp = conn.getresponse()
            except self._STALE_SOCKET_ERRORS:
                try:
                    conn.close()
                except Exception:
                    pass
                if reused:
                    continue
                raise
            except Exception:
                try:
                    conn.close()
                except Exception:
                    pass
                raise

            try:
                body = resp.read()
            except Exception:
                try:
                    resp.close()
                except Exception:
                    pass
                try:
                    conn.close()
                except Exception:
                    pass
                raise

            conn_hdr = str(resp.getheader("Connection") or "").lower()
            can_reuse = (
                allow_reuse
                and not resp.will_close
                and "close" not in conn_hdr
                and conn.sock is not None
            )
            if can_reuse:
                self._return_idle(key, conn)
            else:
                try:
                    conn.close()
                except Exception:
                    pass
            return resp.status, resp.headers, body

        raise http.client.RemoteDisconnected("Remote end closed connection without response")

    def close(self) -> None:
        to_close: list[http.client.HTTPSConnection] = []
        with self._lock:
            self._closed = True
            for bucket in self._idle.values():
                for conn, _ in bucket:
                    to_close.append(conn)
            self._idle.clear()
        for conn in to_close:
            try:
                conn.close()
            except Exception:
                pass


def _millis() -> int:
    return int(time.time() * 1000)


def minimal_account_cookies(session: dict[str, Any]) -> dict[str, str]:
    ac_src = session.get("accountCookies") or {}
    out: dict[str, str] = {}
    uid = str(session.get("userId") or ac_src.get("userId") or "").strip()
    cuid = str(session.get("cUserId") or ac_src.get("cUserId") or "").strip()
    dev = str(session.get("deviceId") or ac_src.get("deviceId") or "").strip()
    pt = str(ac_src.get("passToken") or "").strip()
    if uid:
        out["userId"] = uid
    if cuid:
        out["cUserId"] = cuid
    if dev:
        out["deviceId"] = dev
    if pt and pt.upper() != "EXPIRED":
        out["passToken"] = pt
    return out


def follow_redirects_collecting_cookies(
    start_url: str,
    *,
    account_cookies: dict[str, str],
    cloud_cookies: dict[str, str],
    http_fn: Callable[..., tuple[int, Any, bytes]] = default_http_request,
    allow_url_fn: Callable[[str], bool] = is_allowed_xiaomi_https_url,
    timeout: float = 30.0,
    max_hops: int = MAX_REDIRECTS,
) -> tuple[int, str, list[tuple[int, str]]]:
    url = start_url
    hops: list[tuple[int, str]] = []
    status = 0
    # A flat, saved cookie has no known scope. Only revoke tokens set in this chain.
    token_scopes: dict[str, tuple[str, str]] = {}
    for _ in range(max_hops):
        if _has_forbidden_login_url_chars(url) or not allow_url_fn(url):
            raise MiCloudError("UNTRUSTED_REDIRECT", "登录跳转地址不在小米官方域名白名单内", 502)
        parsed = urllib.parse.urlsplit(url)
        is_account = _is_account_host(parsed.hostname or "")
        send_cookies = account_cookies if is_account else cloud_cookies
        hdrs = {"Cookie": format_cookie_header(send_cookies)} if send_cookies else {}
        status, resp_headers, _ = http_fn(url, headers=hdrs, timeout=timeout)
        scoped_token = "passToken" if is_account else "serviceToken"
        for name, value, attrs in _set_cookie_updates(resp_headers):
            if name == scoped_token:
                scope = _cookie_scope(parsed, attrs)
                if scope is None:
                    continue
                if value:
                    token_scopes[name] = scope
                elif scope == token_scopes.get(name):
                    send_cookies.pop(name, None)
                    token_scopes.pop(name)
            if value:
                send_cookies[name] = value
        hops.append((status, f"{parsed.netloc}{parsed.path}"))
        if status not in (301, 302, 303, 307, 308):
            break
        loc = ""
        if resp_headers is not None:
            loc = resp_headers.get("Location") or resp_headers.get("location") or ""
        if not loc:
            break
        # urljoin strips some raw controls; validate the input before normalization.
        if _has_forbidden_login_url_chars(loc):
            raise MiCloudError("UNTRUSTED_REDIRECT", "小米登录跳转地址格式无效", 502)
        try:
            url = urllib.parse.urljoin(url, loc)
        except ValueError as exc:
            raise MiCloudError("UNTRUSTED_REDIRECT", "小米登录跳转地址格式无效", 502) from exc
    return status, url, hops


def _fetch_image_data_url(
    url: str,
    cookies: dict[str, str],
    http_fn: Callable[..., tuple[int, Any, bytes]] = default_http_request,
    allow_url_fn: Callable[[str], bool] = is_allowed_xiaomi_https_url,
    *,
    update_cookies: bool = False,
) -> str:
    if not allow_url_fn(url):
        return ""
    try:
        st, headers, body = http_fn(url, headers={"Cookie": format_cookie_header(cookies)}, timeout=10.0)
    except (OSError, http.client.HTTPException):
        return ""
    if update_cookies and headers is not None:
        cookies.update(parse_set_cookie_pairs(headers))
    if st != 200 or not body or len(body) > MAX_QR_IMAGE_BYTES:
        return ""
    mime = ""
    if headers is not None:
        raw_ct = headers.get("Content-Type") or headers.get("content-type") or ""
        mime = raw_ct.split(";", 1)[0].strip().lower()
    if mime not in ("image/png", "image/jpeg", "image/gif"):
        if body.startswith(b"\x89PNG"):
            mime = "image/png"
        elif body.startswith(b"\xff\xd8\xff"):
            mime = "image/jpeg"
        else:
            return ""
    return f"data:{mime};base64,{base64.b64encode(body).decode('ascii')}"


def _parse_cookie_string(raw: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in raw.split(";"):
        piece = item.strip()
        if "=" not in piece:
            continue
        k, v = piece.split("=", 1)
        k = k.strip()
        v = v.strip()
        if k and v and v.upper() != "EXPIRED":
            out[k] = v
    return out


def parse_curl_or_manual_credentials(payload: dict[str, Any]) -> dict[str, Any]:
    """Parse DevTools cURL text (bash/PowerShell/cmd) or explicit manual credentials."""
    curl_text = str(payload.get("curlText") or "").strip()
    user_id = str(payload.get("userId") or "").strip()
    pass_token = str(payload.get("passToken") or "").strip()
    device_id = str(payload.get("deviceId") or "").strip()
    trust_token = str(payload.get("trustDeviceAuthToken") or "").strip()
    service_token = str(payload.get("serviceToken") or "").strip()

    account_cookies: dict[str, str] = {}
    cloud_cookies: dict[str, str] = {}

    if curl_text:
        normalized = (
            curl_text.replace("^\r\n", " ")
            .replace("^\n", " ")
            .replace("\\\r\n", " ")
            .replace("\\\n", " ")
            .replace("`\r\n", " ")
            .replace("`\n", " ")
            .replace('^"', '"')
        )
        extracted: dict[str, str] = {}
        try:
            tokens = shlex.split(normalized, posix=True)
        except ValueError:
            tokens = []
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            if tok in ("-H", "--header") and i + 1 < len(tokens):
                hdr = tokens[i + 1]
                if ":" in hdr:
                    hk, hv = hdr.split(":", 1)
                    if hk.strip().lower() == "cookie":
                        extracted.update(_parse_cookie_string(hv))
                i += 2
                continue
            if tok in ("-b", "--cookie") and i + 1 < len(tokens):
                extracted.update(_parse_cookie_string(tokens[i + 1]))
                i += 2
                continue
            i += 1
        if not extracted:
            for match in re.finditer(
                r"(?:cookie\s*:\s*|(?:-b|--cookie)\s+)(['\"]?)([^'\"\r\n]+)\1",
                normalized,
                re.I,
            ):
                extracted.update(_parse_cookie_string(match.group(2)))
        if not extracted:
            raise MiCloudError("CREDENTIALS_PARSE_FAILED", "未能从粘贴的 cURL 命令中识别出 Cookie 字段", 400)

        target_host = _extract_curl_target_host(tokens, normalized)
        from_account_only = _is_account_host(target_host)
        for k, v in extracted.items():
            if k in ("passToken", "deviceId"):
                account_cookies[k] = v
            elif k in ("userId", "cUserId"):
                account_cookies[k] = v
                cloud_cookies[k] = v
            elif k == "trust_device_auth_token":
                cloud_cookies[k] = v
            elif k == "serviceToken":
                if not from_account_only:
                    cloud_cookies[k] = v
            else:
                cloud_cookies[k] = v

        user_id = user_id or extracted.get("userId", "")
        pass_token = pass_token or extracted.get("passToken", "")
        device_id = device_id or extracted.get("deviceId", "")
        trust_token = trust_token or extracted.get("trust_device_auth_token", "")
        if not from_account_only:
            service_token = service_token or extracted.get("serviceToken", "")

    if not user_id or not re.fullmatch(r"\d{4,20}", user_id):
        raise MiCloudError("CREDENTIALS_INVALID", "请提供有效的数字 userId", 400)
    if not pass_token and not service_token:
        raise MiCloudError("CREDENTIALS_INVALID", "请至少提供 passToken（推荐）或有效的 i.mi.com serviceToken", 400)
    if pass_token and pass_token.upper() == "EXPIRED":
        raise MiCloudError("CREDENTIALS_INVALID", "导入的 passToken 已失效（EXPIRED）", 400)

    final_device = device_id or f"wb_{uuid.uuid4()}"
    account_cookies["userId"] = user_id
    account_cookies["deviceId"] = final_device
    if pass_token:
        account_cookies["passToken"] = pass_token
    if trust_token:
        cloud_cookies["trust_device_auth_token"] = trust_token
    if service_token:
        cloud_cookies["serviceToken"] = service_token
    cloud_cookies["userId"] = user_id

    return {
        "origin": DEFAULT_ORIGIN,
        "userId": user_id,
        "cUserId": account_cookies.get("cUserId", ""),
        "deviceId": final_device,
        "accountCookies": account_cookies,
        "cloudCookies": cloud_cookies,
        "loginMethod": "import",
    }


def mask_user_id(user_id: str | int | None) -> str:
    raw = str(user_id or "")
    if not raw:
        return ""
    if len(raw) <= 4:
        return "*" * len(raw)
    return f"***{raw[-4:]}"


class MiCloudClient:
    """Thread-safe HTTP client bound to a single Xiaomi Cloud account session."""

    def __init__(
        self,
        session: dict[str, Any],
        *,
        on_session_change: Callable[[dict[str, Any]], None] | None = None,
        http_fn: Callable[..., tuple[int, Any, bytes]] = default_http_request,
        allow_xiaomi_url: Callable[[str], bool] = is_allowed_xiaomi_https_url,
        allow_download_url: Callable[[str], bool] = is_allowed_download_https_url,
        account_base: str = ACCOUNT_BASE,
        stream_open_fn: Callable[[urllib.request.Request, float], Any] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self._logger = logger
        self._session_lock = threading.RLock()
        copied = dict(session)
        copied.setdefault("origin", DEFAULT_ORIGIN)
        copied.setdefault("deviceId", f"wb_{uuid.uuid4()}")
        copied["accountCookies"] = dict(copied.get("accountCookies") or {})
        copied["cloudCookies"] = dict(copied.get("cloudCookies") or {})
        self.session = copied
        self._on_session_change = on_session_change
        if http_fn is default_http_request:
            self._http_pool: _KeepAliveHttpsPool | None = _KeepAliveHttpsPool()
            self._http_fn = self._http_pool.request
        else:
            self._http_pool = None
            self._http_fn = http_fn
        self._allow_xiaomi_url = allow_xiaomi_url
        self._allow_download_url = allow_download_url
        self._account_base = account_base.rstrip("/")
        self._stream_open_fn = stream_open_fn
        self._renew_lock = threading.Lock()
        self._last_renew_fail_at = 0.0
        self._last_renew_fail_kind = ""

    def close(self) -> None:
        if self._http_pool is not None:
            self._http_pool.close()

    @property
    def origin(self) -> str:
        with self._session_lock:
            return str(self.session.get("origin") or DEFAULT_ORIGIN).rstrip("/")

    def session_snapshot(self) -> dict[str, Any]:
        with self._session_lock:
            snap = dict(self.session)
            snap["accountCookies"] = dict(self.session.get("accountCookies") or {})
            snap["cloudCookies"] = dict(self.session.get("cloudCookies") or {})
            return snap

    def _persist(self) -> None:
        with self._session_lock:
            self.session["updatedAt"] = int(time.time())
            snap = self.session_snapshot()
        if self._on_session_change is not None:
            self._on_session_change(snap)

    def _cloud_cookie_header(self) -> str:
        with self._session_lock:
            cc = dict(self.session.get("cloudCookies") or {})
            if self.session.get("userId") and not cc.get("userId"):
                cc["userId"] = str(self.session["userId"])
            if self.session.get("cUserId") and not cc.get("cUserId"):
                cc["cUserId"] = str(self.session["cUserId"])
        return format_cookie_header(cc)

    def _harvest_cloud_cookies(self, headers: Any) -> None:
        got = parse_set_cookie_pairs(headers)
        if not got:
            return
        changed = False
        with self._session_lock:
            old_cc = dict(self.session.get("cloudCookies") or {})
            for k, v in got.items():
                if old_cc.get(k) != v:
                    old_cc[k] = v
                    changed = True
            if changed:
                self.session["cloudCookies"] = old_cc
            if got.get("userId") and not self.session.get("userId"):
                self.session["userId"] = got["userId"]
                changed = True
        if changed:
            self._persist()

    def _resolve_url(self, path_and_query: str) -> str:
        with self._session_lock:
            origin = str(self.session.get("origin") or DEFAULT_ORIGIN).rstrip("/")
        url = path_and_query if path_and_query.startswith("http") else f"{origin}{path_and_query}"
        if not self._allow_xiaomi_url(url):
            raise MiCloudError("UNTRUSTED_ENDPOINT", "目标地址不在小米官方域名白名单内", 502)
        return url

    def _raw_get_json(self, path_and_query: str, timeout: float = 30.0) -> tuple[int, dict[str, Any]]:
        with self._session_lock:
            origin = str(self.session.get("origin") or DEFAULT_ORIGIN).rstrip("/")
        url = self._resolve_url(path_and_query)
        headers = {
            "Cookie": self._cloud_cookie_header(),
            "Referer": f"{origin}/gallery/h5",
        }
        try:
            st, resp_headers, body = self._http_fn(url, headers=headers, timeout=timeout)
        except (OSError, http.client.HTTPException) as exc:
            raise MiCloudError("NETWORK_ERROR", f"连接小米云服务失败：{_format_network_exc(exc)}", 502) from exc
        self._harvest_cloud_cookies(resp_headers)
        try:
            payload = json.loads(body.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            payload = {}
        return st, payload if isinstance(payload, dict) else {}

    def _raw_post_form_json(
        self,
        path: str,
        form: dict[str, str],
        *,
        include_service_token: bool = True,
        timeout: float = 30.0,
    ) -> tuple[int, dict[str, Any]]:
        with self._session_lock:
            origin = str(self.session.get("origin") or DEFAULT_ORIGIN).rstrip("/")
            st_tok = str((self.session.get("cloudCookies") or {}).get("serviceToken") or "")
        url = self._resolve_url(path)
        body_dict = dict(form)
        if include_service_token and st_tok:
            body_dict["serviceToken"] = st_tok
        encoded = urllib.parse.urlencode(body_dict).encode("utf-8")
        headers = {
            "Cookie": self._cloud_cookie_header(),
            "Referer": f"{origin}/gallery/h5",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        }
        try:
            st, resp_headers, body = self._http_fn(url, method="POST", headers=headers, data=encoded, timeout=timeout)
        except (OSError, http.client.HTTPException) as exc:
            raise MiCloudError("NETWORK_ERROR", f"请求小米云服务失败：{_format_network_exc(exc)}", 502) from exc
        self._harvest_cloud_cookies(resp_headers)
        try:
            payload = json.loads(body.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            payload = {}
        return st, payload if isinstance(payload, dict) else {}

    def get_json(self, path_and_query: str, *, timeout: float = 30.0, retry_auth: bool = True) -> tuple[int, dict[str, Any]]:
        st, payload = self._raw_get_json(path_and_query, timeout=timeout)
        if st == 401 and retry_auth:
            if renewal_succeeded(self.silent_renew()):
                return self._raw_get_json(path_and_query, timeout=timeout)
        return st, payload

    def post_form_json(
        self,
        path: str,
        form: dict[str, str],
        *,
        include_service_token: bool = True,
        timeout: float = 30.0,
        retry_auth: bool = True,
    ) -> tuple[int, dict[str, Any]]:
        st, payload = self._raw_post_form_json(path, form, include_service_token=include_service_token, timeout=timeout)
        if st == 401 and retry_auth:
            if renewal_succeeded(self.silent_renew()):
                return self._raw_post_form_json(path, form, include_service_token=include_service_token, timeout=timeout)
        return st, payload

    def _origin_tuple(self, url: str) -> tuple[str, str, int]:
        try:
            parsed = urllib.parse.urlsplit(url)
            port = parsed.port
        except ValueError as exc:
            raise MiCloudError("UNTRUSTED_DOWNLOAD_URL", "重定向地址端口无效", 502) from exc
        scheme = parsed.scheme.lower()
        host = (parsed.hostname or "").lower().rstrip(".")
        if not scheme or not host:
            raise MiCloudError("UNTRUSTED_DOWNLOAD_URL", "重定向地址格式无效", 502)
        if port is None:
            port = 443 if scheme == "https" else (80 if scheme == "http" else 0)
        return (scheme, host, port)

    def _open_stream_request(self, req: urllib.request.Request, timeout: float) -> Any:
        if self._stream_open_fn is not None:
            return self._stream_open_fn(req, timeout)
        opener = urllib.request.build_opener(_NoRedirectHandler())
        return opener.open(req, timeout=timeout)

    def open_session_stream(
        self,
        path_and_query: str,
        *,
        timeout: float = 60.0,
        retry_auth: bool = True,
        referer_path: str = "/gallery/h5",
    ) -> Any:
        """Open a binary GET stream authenticated to the trusted session origin.

        Credentials (Cookie/Referer) are sent ONLY to the session origin on the
        initial hop chain. Once a redirect leaves the trusted origin, all further
        hops are treated as untrusted CDN redirects: credentials are stripped and
        never re-attached even if redirected back.
        """
        trusted_base = self.origin
        trusted_origin = self._origin_tuple(trusted_base)
        cur_url = self._resolve_url(path_and_query)
        left_trusted_origin = False

        for _ in range(MAX_REDIRECTS + 1):
            cur_origin = self._origin_tuple(cur_url)
            is_same_origin = (not left_trusted_origin) and (cur_origin == trusted_origin)
            if is_same_origin:
                if not self._allow_xiaomi_url(cur_url):
                    raise MiCloudError("UNTRUSTED_ENDPOINT", "目标地址不在小米官方域名白名单内", 502)
                headers = {
                    "User-Agent": DEFAULT_UA,
                    "Cookie": self._cloud_cookie_header(),
                    "Referer": f"{trusted_base}{referer_path}",
                }
            else:
                left_trusted_origin = True
                if not self._allow_download_url(cur_url):
                    raise MiCloudError("UNTRUSTED_DOWNLOAD_URL", "下载地址不在安全允许范围", 502)
                headers = {"User-Agent": DEFAULT_UA}

            req = urllib.request.Request(cur_url, headers=headers)
            try:
                resp = self._open_stream_request(req, timeout)
            except urllib.error.HTTPError as exc:
                status = exc.code
                resp_headers = exc.headers
                if is_same_origin and resp_headers is not None:
                    self._harvest_cloud_cookies(resp_headers)
                if status in (301, 302, 303, 307, 308):
                    loc = ""
                    if resp_headers is not None:
                        loc = str(resp_headers.get("Location") or resp_headers.get("location") or "").strip()
                    exc.close()
                    if not loc:
                        raise MiCloudError(
                            "SESSION_HTTP_ERROR",
                            f"资源重定向缺少 Location（HTTP {status}）",
                            502,
                        ) from exc
                    cur_url = urllib.parse.urljoin(cur_url, loc)
                    continue
                exc.close()
                if status == 401:
                    if is_same_origin:
                        if retry_auth and renewal_succeeded(self.silent_renew()):
                            return self.open_session_stream(
                                path_and_query,
                                timeout=timeout,
                                retry_auth=False,
                                referer_path=referer_path,
                            )
                        raise MiCloudError("AUTH_EXPIRED", "小米账号登录凭据已失效，请重新登录", 401) from exc
                    raise MiCloudError("SESSION_HTTP_ERROR", "下载资源 HTTP 401", 502) from exc
                if status == 404:
                    raise MiCloudError("HTTP_NOT_FOUND", "云端资源不存在（HTTP 404）", 404) from exc
                raise MiCloudError("SESSION_HTTP_ERROR", f"请求云端资源失败（HTTP {status}）", 502) from exc
            except (OSError, urllib.error.URLError, TimeoutError) as exc:
                raise MiCloudError("NETWORK_ERROR", f"连接小米云服务失败：{type(exc).__name__}", 502) from exc

            status = int(getattr(resp, "status", 200))
            resp_headers = getattr(resp, "headers", None)
            if is_same_origin and resp_headers is not None:
                self._harvest_cloud_cookies(resp_headers)
            if status in (301, 302, 303, 307, 308):
                loc = ""
                if resp_headers is not None:
                    loc = str(resp_headers.get("Location") or resp_headers.get("location") or "").strip()
                resp.close()
                if not loc:
                    raise MiCloudError("SESSION_HTTP_ERROR", f"资源重定向缺少 Location（HTTP {status}）", 502)
                cur_url = urllib.parse.urljoin(cur_url, loc)
                continue
            if status == 401:
                resp.close()
                if is_same_origin:
                    if retry_auth and renewal_succeeded(self.silent_renew()):
                        return self.open_session_stream(
                            path_and_query,
                            timeout=timeout,
                            retry_auth=False,
                            referer_path=referer_path,
                        )
                    raise MiCloudError("AUTH_EXPIRED", "小米账号登录凭据已失效，请重新登录", 401)
                raise MiCloudError("SESSION_HTTP_ERROR", "下载资源 HTTP 401", 502)
            if status == 404:
                resp.close()
                raise MiCloudError("HTTP_NOT_FOUND", "云端资源不存在（HTTP 404）", 404)
            if status < 200 or status >= 300:
                resp.close()
                raise MiCloudError("SESSION_HTTP_ERROR", f"请求云端资源失败（HTTP {status}）", 502)
            return resp
        raise MiCloudError("TOO_MANY_REDIRECTS", "下载重定向次数过多", 502)

    def open_download_stream(self, url: str, timeout: float = 90.0) -> Any:
        cur_url = url
        for _ in range(MAX_REDIRECTS + 1):
            if not self._allow_download_url(cur_url):
                raise MiCloudError("UNTRUSTED_DOWNLOAD_URL", "媒体分块下载地址不在安全允许范围", 502)
            req = urllib.request.Request(cur_url, headers={"User-Agent": DEFAULT_UA})
            try:
                resp = self._open_stream_request(req, timeout)
            except urllib.error.HTTPError as exc:
                if exc.code in (301, 302, 303, 307, 308):
                    loc = ""
                    if exc.headers is not None:
                        loc = exc.headers.get("Location") or exc.headers.get("location") or ""
                    exc.close()
                    if not loc:
                        raise MiCloudError(
                            "BLOCK_HTTP_ERROR",
                            f"分块下载重定向缺少 Location（HTTP {exc.code}）",
                            502,
                        ) from exc
                    cur_url = urllib.parse.urljoin(cur_url, loc)
                    continue
                status = exc.code
                exc.close()
                raise MiCloudError("BLOCK_HTTP_ERROR", f"分块下载 HTTP {status}", 502) from exc
            if resp.status not in (301, 302, 303, 307, 308):
                return resp
            loc = ""
            if resp.headers is not None:
                loc = resp.headers.get("Location") or resp.headers.get("location") or ""
            status = resp.status
            resp.close()
            if not loc:
                raise MiCloudError("BLOCK_HTTP_ERROR", f"分块下载重定向缺少 Location（HTTP {status}）", 502)
            cur_url = urllib.parse.urljoin(cur_url, loc)
        raise MiCloudError("TOO_MANY_REDIRECTS", "媒体分块下载重定向次数过多", 502)

    def send_auto_renewal(self) -> bool:
        try:
            st, payload = self._raw_get_json("/status/lite/setting?type=AutoRenewal&inactiveTime=10", timeout=15.0)
            return st == 200 and payload.get("code") == 0
        except MiCloudError:
            return False

    def common_check(self) -> dict[str, Any]:
        # Apply the existing one-time session renewal to the official regional
        # destination too, without repeatedly renewing a rejected session.
        renewal_attempted = False

        def check() -> tuple[int, dict[str, Any]]:
            nonlocal renewal_attempted
            st, payload = self._raw_get_json("/common/check")
            if st == 401 and not renewal_attempted and not payload.get("notificationUrl"):
                renewal_attempted = True
                if renewal_succeeded(self.silent_renew()):
                    return self._raw_get_json("/common/check")
            return st, payload

        st, payload = check()
        if st == 200 and payload.get("code") == 308:
            data = payload.get("data")
            redir = str(data.get("redirectUrl") or "") if isinstance(data, dict) else ""
            try:
                parsed = urllib.parse.urlsplit(redir)
                trusted = (
                    parsed.scheme == "https"
                    and parsed.hostname
                    and parsed.port in (None, 443)
                    and parsed.username is None
                    and parsed.password is None
                    and self._allow_xiaomi_url(redir)
                )
            except ValueError:
                trusted = False
            if trusted:
                with self._session_lock:
                    self.session["origin"] = f"https://{parsed.hostname}"
                self._persist()
                st, payload = check()
        return {
            "http": st,
            "code": payload.get("code"),
            "result": payload.get("result"),
        }

    def silent_renew(self, *, force: bool = False) -> dict[str, Any]:
        """Cold silent renewal via pc_silent then api, with single-flight lock and failure cooldown."""
        with self._renew_lock:
            now = time.monotonic()
            if (
                not force
                and self._last_renew_fail_at > 0
                and (now - self._last_renew_fail_at) < RENEW_COOLDOWN_SEC
            ):
                return {"ok": False, "kind": self._last_renew_fail_kind or "cooldown", "reason": "cooldown"}

            with self._session_lock:
                ac = minimal_account_cookies(self.session)
                old_trust = str((self.session.get("cloudCookies") or {}).get("trust_device_auth_token") or "")
                origin = str(self.session.get("origin") or DEFAULT_ORIGIN).rstrip("/")
                login_mode = self.session.get("loginMethod") or "unknown"
            if not ac.get("passToken") or not ac.get("userId"):
                self._last_renew_fail_at = now
                self._last_renew_fail_kind = "auth_expired"
                return {"ok": False, "kind": "auth_expired", "reason": "missing_passToken"}

            saw_network_error = False

            for mode in ("pc_silent", "api"):
                renew_stage = "renew_pc" if mode == "pc_silent" else "renew_api"
                diag_logger = self._logger if force else None
                try:
                    if mode == "pc_silent":
                        start_url = (
                            f"{self._account_base}/pass/serviceLogin"
                            "?callback=https%3A%2F%2Fi.mi.com%2Fsts%3Fsign%3DFFBBANTmX8sZr7uMrJWjMRfR0TU%253D"
                            "%26followup%3Dhttps%253A%252F%252Fi.mi.com%252FsilentLogin"
                            "&sid=i.mi.com&_bal=true&checkSafePhone=false&_snsNone=true&_showQr=false&_locale=zh_CN"
                        )
                    else:
                        follow_up = urllib.parse.quote(f"{origin}/", safe="")
                        step1_url = f"{origin}/api/user/login?ts={_millis()}&followUp={follow_up}&_locale=zh_CN"
                        st1, h1, b1 = self._http_fn(
                            step1_url,
                            headers={"Cookie": format_cookie_header(ac), "Referer": f"{origin}/"},
                            timeout=20.0,
                        )
                        if not 200 <= st1 < 300:
                            log_login_stage(diag_logger, mode=login_mode, stage="renew_api_entry",
                                            http=st1, headers=h1, outcome="failed")
                            if st1 in (401, 403):
                                saw_network_error = False
                            elif is_retryable_login_http(st1):
                                saw_network_error = True
                            break
                        try:
                            j1 = json.loads(b1.decode("utf-8", errors="replace"))
                            if not isinstance(j1, dict) or not isinstance(j1.get("data", {}), dict):
                                raise ValueError("unexpected API entry response")
                        except ValueError:
                            log_login_stage(diag_logger, mode=login_mode, stage="renew_api_entry", http=st1,
                                            headers=h1, outcome="failed", err_code="INVALID_RESPONSE")
                            saw_network_error = True
                            continue
                        start_url = str(((j1.get("data") or {}).get("loginUrl")) or "")
                        log_login_stage(diag_logger, mode=login_mode, stage="renew_api_entry", http=st1,
                                        mi_code=j1.get("code"), headers=h1,
                                        location_present=bool(start_url), outcome="ok" if start_url else "failed")
                        if not start_url:
                            continue

                    new_ac = dict(ac)
                    new_cc: dict[str, str] = {}
                    if mode == "pc_silent" and old_trust:
                        new_cc["trust_device_auth_token"] = old_trust
                    renew_http, _final_url, hops = follow_redirects_collecting_cookies(
                        start_url,
                        account_cookies=new_ac,
                        cloud_cookies=new_cc,
                        http_fn=self._http_fn,
                        allow_url_fn=self._allow_xiaomi_url,
                        timeout=25.0,
                    )
                    have_cloud = bool(new_cc.get("serviceToken"))
                    renew_ok = 200 <= renew_http < 300 and have_cloud
                    log_login_stage(diag_logger, mode=login_mode, stage=renew_stage, http=renew_http,
                                    cloud_credential_present=have_cloud, outcome="ok" if renew_ok else "failed")
                    # A cookie collected on an intermediate redirect is not sufficient
                    # when the chain finishes with a refusal or fails to complete.
                    # Only the initial PC request can fall back to the original
                    # API strategy after a refusal without a provisional token.
                    if renew_http in (401, 403):
                        saw_network_error = False
                        if (mode == "pc_silent" and len(hops) == 1
                                and not have_cloud and not new_ac.get("serviceToken")):
                            continue
                        break
                    if renew_http in (301, 302, 303, 307, 308):
                        # An incomplete redirect chain is not evidence of credential expiry.
                        saw_network_error = True
                        break
                    if is_retryable_login_http(renew_http):
                        saw_network_error = True
                        if renew_http == 429:  # Do not send another request after rate limiting.
                            break
                    if have_cloud and not renew_ok:
                        break
                    if renew_ok:
                        if old_trust and not new_cc.get("trust_device_auth_token"):
                            new_cc["trust_device_auth_token"] = old_trust
                        with self._session_lock:
                            merged_ac = minimal_account_cookies(self.session)
                            if new_ac.get("passToken") and new_ac["passToken"].upper() != "EXPIRED":
                                merged_ac["passToken"] = new_ac["passToken"]
                            self.session["accountCookies"] = merged_ac
                            self.session["cloudCookies"] = dict(new_cc)
                        self._last_renew_fail_at = 0.0
                        self._last_renew_fail_kind = ""
                        self._persist()
                        return {"ok": True, "mode": mode}
                except MiCloudError as exc:
                    log_login_stage(diag_logger, mode=login_mode, stage=renew_stage, outcome="failed", err_code=exc.code)
                    if exc.code == "NETWORK_ERROR":
                        saw_network_error = True
                    continue
                except (OSError, http.client.HTTPException):
                    log_login_stage(diag_logger, mode=login_mode, stage=renew_stage, outcome="failed", err_code="NETWORK_ERROR")
                    saw_network_error = True
                    continue

            self._last_renew_fail_at = time.monotonic()
            self._last_renew_fail_kind = "network_error" if saw_network_error else "auth_expired"
            return {"ok": False, "kind": self._last_renew_fail_kind, "reason": "renew_failed"}


class QrLoginManager:
    """Non-blocking background Xiaomi QR login flow manager."""

    def __init__(
        self,
        *,
        on_completed: Callable[[dict[str, Any], str | None], dict[str, Any]],
        http_fn: Callable[..., tuple[int, Any, bytes]] = default_http_request,
        allow_url_fn: Callable[[str], bool] = is_allowed_xiaomi_https_url,
        account_base: str = ACCOUNT_BASE,
        poll_interval_sec: float = 0.5,
        logger: logging.Logger | None = None,
    ) -> None:
        self._logger = logger
        self._on_completed = on_completed
        self._http_fn = http_fn
        self._allow_url_fn = allow_url_fn
        self._account_base = account_base.rstrip("/")
        self._poll_interval_sec = max(0.05, float(poll_interval_sec))
        self._lock = threading.Lock()
        self._flows: dict[str, dict[str, Any]] = {}

    def _log_stage(self, stage: str, **facts: Any) -> None:
        log_login_stage(self._logger, mode="qr", stage=stage, **facts)

    def _prune_locked(self) -> None:
        now = time.time()
        expired_ids = [
            fid
            for fid, item in self._flows.items()
            if item["status"] in ("completed", "expired", "error", "cancelled") and (now - item["updatedAt"]) > 180
        ]
        for fid in expired_ids:
            self._flows.pop(fid, None)
        if len(self._flows) >= MAX_CONCURRENT_FLOWS:
            oldest = min(self._flows.items(), key=lambda kv: kv[1]["createdAt"])[0]
            old_item = self._flows.pop(oldest, None)
            if old_item is not None:
                old_item["cancel"].set()

    def start(self, *, relogin_account_id: str | None = None, device_id: str | None = None) -> dict[str, Any]:
        dev_id = device_id or f"wb_{uuid.uuid4()}"
        ac: dict[str, str] = {"deviceId": dev_id, "sdkVersion": "3.4.1"}
        cookie_scopes: dict[str, tuple[str, str]] = {}
        sl_url = f"{self._account_base}/pass/serviceLogin?sid=i.mi.com&_json=true&_locale=zh_CN"
        try:
            st1, h1, b1 = self._http_fn(sl_url, headers={"Cookie": format_cookie_header(ac)}, timeout=20.0)
        except (OSError, http.client.HTTPException) as exc:
            raise MiCloudError("NETWORK_ERROR", f"连接小米登录服务失败：{type(exc).__name__}", 502) from exc
        if st1 != 200:
            self._log_stage("init", outcome="failed", http=st1, headers=h1, err_code="QR_INIT_FAILED")
            raise MiCloudError("QR_INIT_FAILED", f"小米登录接口请求失败（HTTP {st1}）", 502)
        _apply_qr_cookies(ac, cookie_scopes, sl_url, h1)
        try:
            j1 = json.loads(strip_xiaomi_prefix(b1))
        except json.JSONDecodeError as exc:
            raise MiCloudError("QR_INIT_FAILED", f"小米登录接口返回异常（HTTP {st1}）", 502) from exc

        if not isinstance(j1, dict):
            raise MiCloudError("QR_INIT_FAILED", "小米登录接口未返回有效扫码参数", 502)
        qs_val = str(j1.get("qs") or "")
        callback = str(j1.get("callback") or "")
        sign = str(j1.get("_sign") or "")
        service_param = str(j1.get("serviceParam") or "")
        params_present = bool(qs_val and callback and sign)
        self._log_stage("init", http=st1, headers=h1, mi_code=j1.get("code"),
                        outcome="ok" if params_present else "failed", params_present=params_present)
        if not params_present:
            raise MiCloudError("QR_INIT_FAILED", "获取小米扫码参数失败，请稍后重试", 502)

        lp_q = urllib.parse.urlencode(
            {
                "_qrsize": "480",
                "qs": qs_val,
                "callback": callback,
                "_sign": sign,
                "sid": "i.mi.com",
                "serviceParam": service_param,
                "_locale": "zh_CN",
                "_dc": str(_millis()),
                "needTheme": "false",
                "showActiveX": "false",
                "bizDeviceType": "",
            }
        )
        qr_init_url = f"{self._account_base}/longPolling/loginUrl?{lp_q}"
        try:
            st2, h2, b2 = self._http_fn(
                qr_init_url,
                headers={"Cookie": format_cookie_header(ac)},
                timeout=20.0,
            )
        except (OSError, http.client.HTTPException) as exc:
            raise MiCloudError("NETWORK_ERROR", f"获取小米二维码失败：{type(exc).__name__}", 502) from exc
        if st2 != 200:
            self._log_stage("qr_url", outcome="failed", http=st2, headers=h2, err_code="QR_INIT_FAILED")
            raise MiCloudError("QR_INIT_FAILED", f"小米二维码接口请求失败（HTTP {st2}）", 502)
        _apply_qr_cookies(ac, cookie_scopes, qr_init_url, h2)
        try:
            j2 = json.loads(strip_xiaomi_prefix(b2))
        except json.JSONDecodeError as exc:
            raise MiCloudError("QR_INIT_FAILED", f"二维码接口返回异常（HTTP {st2}）", 502) from exc

        if not isinstance(j2, dict):
            raise MiCloudError("QR_INIT_FAILED", "小米服务未返回有效二维码或轮询地址", 502)
        qr_url = str(j2.get("qr") or "")
        lp_url = str(j2.get("lp") or "")
        qr_ok = j2.get("code") == 0 and bool(qr_url and lp_url)
        self._log_stage("qr_url", http=st2, headers=h2, mi_code=j2.get("code"),
                        outcome="ok" if qr_ok else "failed", qr_present=bool(qr_url), poll_present=bool(lp_url))
        if not qr_ok:
            raise MiCloudError("QR_INIT_FAILED", "小米服务未返回有效二维码或轮询地址", 502)
        try:
            timeout_sec = int(j2.get("timeout") or 300)
        except (TypeError, ValueError, OverflowError) as exc:
            raise MiCloudError("QR_INIT_FAILED", "小米服务返回的二维码有效期异常", 502) from exc
        if timeout_sec <= 0:
            raise MiCloudError("QR_INIT_FAILED", "小米服务返回的二维码有效期异常", 502)
        timeout_sec = min(timeout_sec, 300)
        lp_url = _resolve_login_url(
            lp_url, self._account_base, self._allow_url_fn,
            "扫码轮询地址不在小米官方域名白名单内",
        )

        image_http: int | None = None
        image_headers: Any = None

        def fetch_image(url: str, **kwargs: Any) -> tuple[int, Any, bytes]:
            nonlocal image_http, image_headers
            image_http, image_headers, body = self._http_fn(url, **kwargs)
            if not body.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a")):
                body = b""
            return image_http, image_headers, body

        try:
            qr_data_url = _fetch_image_data_url(qr_url, ac, http_fn=fetch_image, allow_url_fn=self._allow_url_fn)
        except ValueError:
            qr_data_url = ""
        self._log_stage("qr_image", http=image_http, headers=image_headers, image_present=bool(qr_data_url),
                        outcome="ok" if qr_data_url else "failed",
                        state_header_present=bool(_raw_set_cookie_headers(image_headers)),
                        err_code=None if qr_data_url else "QR_IMAGE_FAILED")
        if not qr_data_url:
            raise MiCloudError("QR_INIT_FAILED", "无法取得有效的扫码二维码图像，请稍后重新获取", 502)
        flow_id = uuid.uuid4().hex
        cancel_ev = threading.Event()
        now = time.time()
        entry: dict[str, Any] = {
            "flowId": flow_id,
            "status": "waiting",
            "error": None,
            "account": None,
            "qrDataUrl": qr_data_url,
            "timeoutSec": timeout_sec,
            "createdAt": now,
            "updatedAt": now,
            "cancel": cancel_ev,
            "reloginAccountId": relogin_account_id,
        }
        with self._lock:
            self._prune_locked()
            self._flows[flow_id] = entry

        worker = threading.Thread(
            target=self._poll_loop,
            args=(flow_id, lp_url, ac, dev_id, timeout_sec, cancel_ev, relogin_account_id, cookie_scopes),
            daemon=True,
            name=f"mcb-qr-{flow_id[:8]}",
        )
        worker.start()
        return {
            "flowId": flow_id,
            "status": "waiting",
            "qrDataUrl": qr_data_url,
            "timeoutSec": timeout_sec,
        }

    def _set_state(self, flow_id: str, status: str, *, error: str | None = None, account: dict[str, Any] | None = None) -> None:
        with self._lock:
            item = self._flows.get(flow_id)
            if not item:
                return
            item["status"] = status
            item["error"] = error
            item["updatedAt"] = time.time()
            if account is not None:
                item["account"] = account
        outcome = {"completed": "ok", "expired": "expired", "error": "failed", "cancelled": "cancelled"}.get(status)
        if outcome:
            self._log_stage("terminal", outcome=outcome,
                            err_code="QR_EXPIRED" if status == "expired" else "QR_LOGIN_FAILED" if status == "error" else None)

    def _poll_loop(
        self,
        flow_id: str,
        lp_url: str,
        ac: dict[str, str],
        device_id: str,
        timeout_sec: int,
        cancel_ev: threading.Event,
        relogin_account_id: str | None,
        cookie_scopes: dict[str, tuple[str, str]] | None = None,
    ) -> None:
        if cookie_scopes is None:
            cookie_scopes = {}
        deadline = time.monotonic() + timeout_sec + 10
        last_http_failure: int | None = None
        last_log: tuple[Any, ...] | None = None

        def poll_event(*, outcome: str, http: int | None = None, mi_code: Any = None,
                       headers: Any = None, err_code: str | None = None, **facts: Any) -> None:
            nonlocal last_log
            key = (outcome, http, _login_mi_code(mi_code), err_code, tuple(sorted(facts.items())))
            if key != last_log:
                last_log = key
                self._log_stage("poll", outcome=outcome, http=http, mi_code=mi_code,
                                headers=headers, err_code=err_code, **facts)

        while not cancel_ev.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                st, headers, body = self._http_fn(
                    lp_url,
                    headers={"Cookie": format_cookie_header(ac)},
                    timeout=min(35.0, remaining),
                )
            except (TimeoutError, urllib.error.URLError) as exc:
                if "timed out" in str(exc).lower() or isinstance(exc, TimeoutError):
                    last_http_failure = None
                    poll_event(outcome="timeout")
                    cancel_ev.wait(self._poll_interval_sec)
                    continue
                self._set_state(flow_id, "error", error="轮询小米扫码状态时网络异常")
                return
            except (OSError, http.client.HTTPException):
                self._set_state(flow_id, "error", error="轮询小米扫码状态时连接中断")
                return

            if cancel_ev.is_set():
                return
            if st in (401, 403):
                poll_event(outcome="failed", http=st, headers=headers, err_code="QR_POLL_FAILED")
                self._set_state(flow_id, "error", error=f"小米扫码服务拒绝本次登录请求（HTTP {st}），请核实登录状态后重试")
                return
            if st == 408 or 500 <= st < 600:
                # Temporary upstream failure is not a QR expiry or confirmation.
                last_http_failure = st
                poll_event(outcome="failed", http=st, headers=headers, err_code="QR_POLL_FAILED")
                cancel_ev.wait(self._poll_interval_sec)
                continue
            if st != 200:
                poll_event(outcome="failed", http=st, headers=headers, err_code="QR_POLL_FAILED")
                self._set_state(flow_id, "error", error=f"小米扫码状态接口请求失败（HTTP {st}）")
                return
            last_http_failure = None
            _apply_qr_cookies(ac, cookie_scopes, lp_url, headers)
            try:
                payload = json.loads(strip_xiaomi_prefix(body))
            except json.JSONDecodeError:
                self._set_state(flow_id, "error", error="扫码确认接口返回了无法解析的响应")
                return

            if not isinstance(payload, dict):
                self._set_state(flow_id, "error", error="扫码确认接口返回了无效响应")
                return
            raw_code = payload.get("code")
            code = _login_mi_code(raw_code)
            if raw_code is not None and code is None:
                poll_event(outcome="failed", http=st, headers=headers, err_code="INVALID_RESPONSE")
                self._set_state(flow_id, "error", error="扫码确认接口返回了无效状态")
                return
            challenge_present = bool(payload.get("notificationUrl"))
            identity_present = bool(payload.get("userId"))
            pass_credential_present = bool(payload.get("passToken") or ac.get("passToken"))
            location_present = bool(payload.get("location"))
            accepted = code in (0, None) and identity_present and bool(payload.get("passToken") or payload.get("location"))
            outcome = ("challenge" if challenge_present else "expired" if code in _QR_EXPIRED_CODES else
                       "ok" if accepted else "waiting" if code in (70016, 70002, 0, None) else "failed")
            poll_event(outcome=outcome, http=st, mi_code=code, headers=headers,
                       identity_present=identity_present, pass_credential_present=pass_credential_present,
                       challenge_present=challenge_present, location_present=location_present,
                       state_header_present=bool(_raw_set_cookie_headers(headers)))
            if challenge_present:
                self._set_state(flow_id, "error", error="小米账号要求额外安全验证，请按小米官方提示完成验证后重新登录")
                return
            if code == 70016:
                cancel_ev.wait(self._poll_interval_sec)
                continue
            if code == 70002:
                self._set_state(flow_id, "scanned")
                cancel_ev.wait(self._poll_interval_sec)
                continue
            if code in _QR_EXPIRED_CODES:
                self._set_state(flow_id, "expired", error=_format_qr_poll_error(code))
                return
            if accepted:
                user_id = str(payload.get("userId") or "")
                c_user_id = str(payload.get("cUserId") or "")
                pass_token = str(payload.get("passToken") or ac.get("passToken") or "")
                if not pass_token or pass_token.upper() == "EXPIRED":
                    self._set_state(flow_id, "error", error="扫码成功但未取得有效 passToken，请重试")
                    return
                # Skip unsigned confirmed["location"]; immediately cold-mint serviceToken.
                session = {
                    "origin": DEFAULT_ORIGIN,
                    "userId": user_id,
                    "cUserId": c_user_id,
                    "deviceId": device_id,
                    "loginMethod": "qr",
                    "accountCookies": {
                        "deviceId": device_id,
                        "userId": user_id,
                        **({"cUserId": c_user_id} if c_user_id else {}),
                        "passToken": pass_token,
                    },
                    "cloudCookies": {},
                }
                try:
                    acct_summary = self._on_completed(session, relogin_account_id)
                except Exception as exc:
                    self._set_state(flow_id, "error", error=str(exc) or "完成登录会话初始化失败")
                    return
                self._set_state(flow_id, "completed", account=acct_summary)
                return
            if code not in (0, None):
                self._set_state(flow_id, "error", error=_format_qr_poll_error(code))
                return
            cancel_ev.wait(self._poll_interval_sec)

        if cancel_ev.is_set():
            self._set_state(flow_id, "cancelled")
        elif last_http_failure is not None:
            self._set_state(flow_id, "error", error=f"小米扫码状态接口持续异常（HTTP {last_http_failure}），请稍后重试")
        else:
            self._set_state(flow_id, "expired", error="等待扫码确认超时，请重新获取二维码")

    def status(self, flow_id: str) -> dict[str, Any]:
        with self._lock:
            item = self._flows.get(flow_id)
            if not item:
                raise MiCloudError("QR_FLOW_NOT_FOUND", "扫码会话不存在或已过期", 404)
            return {
                "flowId": item["flowId"],
                "status": item["status"],
                "error": item["error"],
                "account": item["account"],
            }

    def cancel(self, flow_id: str) -> None:
        with self._lock:
            item = self._flows.get(flow_id)
            if item:
                item["cancel"].set()
                item["status"] = "cancelled"
                item["updatedAt"] = time.time()

    def close(self) -> None:
        with self._lock:
            for item in self._flows.values():
                item["cancel"].set()
            self._flows.clear()


class PasswordLoginManager:
    """Stateful Xiaomi password + captcha + 2FA login helper."""

    def __init__(
        self,
        *,
        on_completed: Callable[[dict[str, Any], str | None], dict[str, Any]],
        http_fn: Callable[..., tuple[int, Any, bytes]] = default_http_request,
        allow_url_fn: Callable[[str], bool] = is_allowed_xiaomi_https_url,
        account_base: str = ACCOUNT_BASE,
        logger: logging.Logger | None = None,
    ) -> None:
        self._logger = logger
        self._on_completed = on_completed
        self._http_fn = http_fn
        self._allow_url_fn = allow_url_fn
        self._account_base = account_base.rstrip("/")
        self._lock = threading.Lock()
        self._flows: dict[str, dict[str, Any]] = {}

    @staticmethod
    def _flow_not_found() -> MiCloudError:
        return MiCloudError("LOGIN_FLOW_NOT_FOUND", "登录验证码会话不存在、已过期或已失效，请重新提交账号密码登录", 404)

    def _prune_locked(self) -> None:
        now = time.monotonic()
        for fid, value in list(self._flows.items()):
            if value.get("busy"):
                continue
            ttl = _TWOFA_COMPLETED_TTL_SEC if value.get("phase") == "completed_push" else PASSWORD_FLOW_TTL_SEC
            if now - value["updatedAt"] > ttl:
                push_cancel = value.get("pushCancel")
                if push_cancel is not None:
                    push_cancel.set()
                self._flows.pop(fid, None)

    def cancel(self, flow_id: str) -> None:
        fid = str(flow_id or "").strip()
        if not fid:
            return
        with self._lock:
            flow = self._flows.pop(fid, None)
            if flow is not None:
                push_cancel = flow.get("pushCancel")
                if push_cancel is not None:
                    push_cancel.set()
                if pending := flow.get("pushRequestDone"):
                    pending["done"].set()

    def close(self) -> None:
        with self._lock:
            for flow in self._flows.values():
                push_cancel = flow.get("pushCancel")
                if push_cancel is not None:
                    push_cancel.set()
                if pending := flow.get("pushRequestDone"):
                    pending["done"].set()
            self._flows.clear()

    def _claim_flow(
        self, flow_id: str, phase: str, *, account: str | None = None,
        relogin_account_id: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            self._prune_locked()
            flow = self._flows.get(flow_id)
            if (
                flow is None or flow.get("phase") != phase
                or (account is not None and (
                    flow.get("account") != account or flow.get("reloginAccountId") != relogin_account_id
                ))
            ):
                raise self._flow_not_found()
            if flow.get("busy"):
                raise MiCloudError("LOGIN_FLOW_BUSY", "该登录会话正在处理另一请求，请稍候重试", 409)
            flow["busy"] = True
            return flow

    def _new_flow(self, account: str, relogin_account_id: str | None, device_id: str | None) -> dict[str, Any]:
        with self._lock:
            self._prune_locked()
            if len(self._flows) >= MAX_CONCURRENT_FLOWS:
                idle = [(fid, flow) for fid, flow in self._flows.items() if not flow.get("busy")]
                if not idle:
                    raise MiCloudError("LOGIN_TOO_MANY_FLOWS", "正在处理的登录请求过多，请稍候重试", 429)
                oldest_id, _ = min(idle, key=lambda entry: entry[1]["updatedAt"])
                evicted = self._flows.pop(oldest_id)
                evicted_cancel = evicted.get("pushCancel")
                if evicted_cancel is not None:
                    evicted_cancel.set()
            flow_id = uuid.uuid4().hex
            flow: dict[str, Any] = {
                "flowId": flow_id,
                "account": account,
                "deviceId": device_id or f"wb_{uuid.uuid4()}",
                "reloginAccountId": relogin_account_id,
                "phase": "starting",
                "busy": True,
                "updatedAt": time.monotonic(),
            }
            self._flows[flow_id] = flow
            return flow

    def _release_flow(self, flow: dict[str, Any], *, keep: bool) -> None:
        with self._lock:
            flow_id = flow["flowId"]
            if self._flows.get(flow_id) is not flow:
                return
            if keep:
                flow["busy"] = False
            else:
                self._flows.pop(flow_id, None)

    def _require_current_flow(self, flow: dict[str, Any]) -> None:
        with self._lock:
            if self._flows.get(flow["flowId"]) is not flow:
                raise self._flow_not_found()

    def _set_challenge(
        self,
        flow: dict[str, Any],
        phase: str,
        ac: dict[str, str],
        sp: dict[str, Any],
        **fields: Any,
    ) -> None:
        with self._lock:
            if self._flows.get(flow["flowId"]) is not flow:
                raise self._flow_not_found()
            prev_cancel = flow.get("pushCancel")
            if prev_cancel is not None and fields.get("pushCancel") is not prev_cancel:
                prev_cancel.set()
            for key in (
                "captchaUrl",
                "twofaKey",
                "twofaFlag",
                "twofaChannel",
                "twofaOptions",
                "twofaOrder",
                "twofaSent",
                "twofaTrustSelected",
                "pushCancel",
                "pushRequestDone",
                "pushState",
            ):
                flow.pop(key, None)
            flow.update(phase=phase, ac=ac, sp=sp, updatedAt=time.monotonic(), **fields)

    @staticmethod
    def _apply_login_cookies(cookies: dict[str, str], headers: Any) -> None:
        # Apply Set-Cookie in response order, including explicit clears. In
        # particular, do not keep a previous ick after Xiaomi has cleared it.
        reference_ts = _cookie_reference_timestamp(headers)
        for raw in _raw_set_cookie_headers(headers):
            fields = raw.split(";", 1)
            pair = fields[0].strip()
            attrs = fields[1] if len(fields) > 1 else ""
            if "=" not in pair:
                continue
            name, value = (part.strip() for part in pair.split("=", 1))
            if _is_expired_set_cookie(name, value, attrs, now_ts=reference_ts):
                cookies.pop(name, None)
            else:
                cookies[name] = value

    @staticmethod
    def _parse_login_json(body: bytes, error_code: str, message: str) -> dict[str, Any]:
        try:
            obj = json.loads(strip_xiaomi_prefix(body))
        except (ValueError, TypeError, UnicodeError) as exc:
            raise MiCloudError(error_code, message, 502) from exc
        if not isinstance(obj, dict):
            raise MiCloudError(error_code, message, 502)
        return obj

    @staticmethod
    def _parse_jsonp_or_json(body: bytes) -> dict[str, Any] | None:
        text = strip_xiaomi_prefix(body)
        if not text:
            return None
        try:
            obj = json.loads(text)
            return obj if isinstance(obj, dict) else None
        except (ValueError, TypeError):
            pass
        # The official IVPush page registers this exact callback on window.
        match = re.fullmatch(r"\s*miAccFactorPushHandler\s*\(\s*(\{.*\})\s*\)\s*;?\s*", text, re.S)
        if not match:
            return None
        try:
            obj = json.loads(match.group(1))
        except (ValueError, TypeError):
            return None
        return obj if isinstance(obj, dict) else None

    def _parse_identity_json(
        self,
        body: bytes,
        *,
        stage: str,
        status: int,
        headers: Any,
        selected: int | None = None,
    ) -> dict[str, Any]:
        try:
            return self._parse_login_json(body, "LOGIN_RESPONSE_INVALID", "小米身份验证服务返回无效响应")
        except MiCloudError as exc:
            log_login_stage(
                self._logger,
                mode="password",
                stage=stage,
                http=status,
                headers=headers,
                outcome="failed",
                err_code=exc.code,
                identity_selected=selected,
            )
            raise

    def _resolve_allowed_xiaomi_url(self, raw_url: str, err_msg: str) -> str:
        # These identity endpoints receive the account session cookie jar,
        # not the cloud-service jar. Use the same account-service boundary
        # as follow_redirects_collecting_cookies; captcha remains same-origin.
        return _resolve_login_url(
            raw_url, self._account_base, self._allow_url_fn, err_msg,
            account_service_only=True,
        )

    def _extract_device_names(self, payload: dict[str, Any]) -> list[str]:
        names: list[str] = []
        raw_devices = payload.get("devices")
        if isinstance(raw_devices, list):
            for item in raw_devices:
                if isinstance(item, str) and item.strip():
                    names.append(item.strip())
                elif isinstance(item, dict):
                    label = str(item.get("deviceName") or item.get("modelName") or item.get("name") or "").strip()
                    if label:
                        names.append(label)
                if len(names) >= 5:
                    return names
        if not names:
            raw_info = payload.get("deviceInfo")
            if isinstance(raw_info, list):
                for item in raw_info:
                    if isinstance(item, dict):
                        label = str(item.get("modelName") or item.get("deviceName") or "").strip()
                        if label:
                            names.append(label)
                    if len(names) >= 5:
                        break
        return names

    def _preflight_identity_flag(self, ac: dict[str, str], flag: int) -> dict[str, Any]:
        log_login_stage(
            self._logger,
            mode="password",
            stage="identity_preflight",
            outcome="started",
            identity_selected=flag,
        )
        if flag == _IDENTITY_FLAG_TRUST_DEVICE:
            url = f"{self._account_base}/identity/auth/deviceAuth?_flag={flag}&_json=true"
            channel_hint = "device_code"
        elif flag == _IDENTITY_FLAG_SMS:
            url = f"{self._account_base}/identity/auth/verifyPhone?_flag={flag}&_json=true"
            channel_hint = "phone"
        elif flag == _IDENTITY_FLAG_EMAIL:
            url = f"{self._account_base}/identity/auth/verifyEmail?_flag={flag}&_json=true"
            channel_hint = "email"
        else:
            raise MiCloudError("LOGIN_2FA_UNSUPPORTED", "不支持的身份验证方式，请改用扫码登录", 400)

        stv, hv, bv = self._http_fn(url, headers={"Cookie": format_cookie_header(ac)}, timeout=20.0)
        self._apply_login_cookies(ac, hv)
        jv = self._parse_identity_json(bv, stage="identity_preflight", status=stv, headers=hv, selected=flag)
        code = _login_mi_code(jv.get("code"))
        preflight_ok = stv == 200 and ("code" not in jv or code == 0)
        if not preflight_ok:
            log_login_stage(
                self._logger,
                mode="password",
                stage="identity_preflight",
                http=stv,
                mi_code=jv.get("code"),
                headers=hv,
                outcome="failed",
                err_code="LOGIN_RESPONSE_INVALID",
                identity_selected=flag,
            )
            raise MiCloudError(*_format_identity_error(code, stage="preflight", channel=channel_hint, values=jv.get("values")))

        if flag == _IDENTITY_FLAG_TRUST_DEVICE:
            raw_type = str(jv.get("type") or "").strip()
            is_push = raw_type.lower() == "push"
            raw_push = str(jv.get("pushUrl") or "")
            try:
                push_url = (
                    self._resolve_allowed_xiaomi_url(raw_push, "设备验证推送地址不在小米官方域名白名单内")
                    if raw_push
                    else ""
                )
                lp_url = (
                    self._resolve_allowed_xiaomi_url(
                        str(jv.get("lp") or ""),
                        "设备验证轮询地址不在小米官方域名白名单内",
                    )
                    if is_push
                    else ""
                )
            except MiCloudError as exc:
                log_login_stage(
                    self._logger,
                    mode="password",
                    stage="identity_preflight",
                    http=stv,
                    mi_code=jv.get("code"),
                    headers=hv,
                    outcome="failed",
                    err_code=exc.code,
                    identity_selected=flag,
                    poll_present=bool(jv.get("lp")),
                )
                raise
            log_login_stage(
                self._logger,
                mode="password",
                stage="identity_preflight",
                http=stv,
                mi_code=jv.get("code"),
                headers=hv,
                outcome="ok",
                identity_selected=flag,
                poll_present=bool(lp_url),
            )
            devices = self._extract_device_names(jv)
            return {
                "channel": "device_push" if is_push else "device_code",
                "flag": flag,
                "key": "DeviceAuth",
                "rawDeviceType": raw_type,
                "deviceType": "push" if is_push else (raw_type or "code"),
                "pushUrl": push_url,
                "lpUrl": lp_url,
                "devices": devices,
                "maskedTarget": "、".join(devices) if devices else "其他已登录的小米设备",
                "label": "其他小米设备确认" if is_push else "其他小米设备验证码",
            }
        log_login_stage(
            self._logger,
            mode="password",
            stage="identity_preflight",
            http=stv,
            mi_code=jv.get("code"),
            headers=hv,
            outcome="ok",
            identity_selected=flag,
        )
        if flag == _IDENTITY_FLAG_SMS:
            return {
                "channel": "phone",
                "flag": flag,
                "key": "Phone",
                "maskedTarget": str(jv.get("maskedPhone") or "手机"),
                "label": "手机短信验证码",
            }
        return {
            "channel": "email",
            "flag": flag,
            "key": "Email",
            "maskedTarget": str(jv.get("maskedEmail") or "邮箱"),
            "label": "邮箱验证码",
        }

    def _identity_send_error(self, status: int, code: int | None, channel: str,
                             values: Any) -> MiCloudError:
        if status in (401, 403):
            return self._flow_not_found()
        # Only a recognized send restriction is an explicit refusal. An
        # account-level security lock (10023), expiry, or an unparseable
        # response must not be treated as mere send throttling.
        error_type = (_TicketSendRefused if status in (200, 429)
                      and code in (20024, 1006, 70022, 1200210, 20332) else MiCloudError)
        return error_type(*_format_identity_error(code, stage="send", channel=channel, values=values))

    def _activate_twofa_channel(
        self,
        flow: dict[str, Any],
        ac: dict[str, str],
        option: dict[str, Any],
    ) -> None:
        flag = int(option["flag"])
        channel = str(option["channel"])
        prior_ticket = (channel in ("phone", "email") and flow.get("twofaChannel") == channel
                        and flow.get("twofaSent") is True)
        if channel in ("phone", "email"):
            limited = math.ceil(option.get("rateLimitedUntil", 0) - time.monotonic())
            if limited > 0:
                raise _TicketSendRefused(*_format_identity_error(20024, stage="send", channel=channel,
                                                                 values={"wt": limited}))
            cooling = math.ceil(option.get("resendAt", 0) - time.monotonic())
            if cooling > 0:
                if prior_ticket:
                    return
                raise _TicketSendRefused(*_format_identity_error(20024, stage="send", channel=channel,
                                                                 values={"wt": cooling}))
        log_login_stage(
            self._logger,
            mode="password",
            stage="identity_send",
            outcome="started",
            identity_selected=flag,
        )
        if channel in ("phone", "email"):
            key = str(option["key"])
            retry = option.get("sendRetryCount", 0)
            url = f"{self._account_base}/identity/auth/send{key}Ticket"
            if channel == "email":
                url += f"?_dc={int(time.time() * 1000)}"
            sts, hs, bs = self._http_fn(
                url,
                method="POST",
                headers={
                    "Cookie": format_cookie_header(ac),
                    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                },
                data=urllib.parse.urlencode({"retry": retry, "icode": "", "_json": "true"}).encode("utf-8"),
                timeout=20.0,
            )
            self._apply_login_cookies(ac, hs)
            js = self._parse_identity_json(bs, stage="identity_send", status=sts, headers=hs, selected=flag)
            send_code = _login_mi_code(js.get("code"))
            sent_ok = sts == 200 and send_code == 0
            log_login_stage(
                self._logger,
                mode="password",
                stage="identity_send",
                http=sts,
                mi_code=js.get("code"),
                headers=hs,
                outcome="ok" if sent_ok else "failed",
                err_code=None if sent_ok else "LOGIN_2FA_SEND_FAILED",
                identity_selected=flag,
            )
            # Both official ticket pages advance retry on success or 20024,
            # not on arbitrary errors. Each newly prepared channel starts at 0.
            if sent_ok or send_code == 20024:
                option["sendRetryCount"] = retry + 1
            if not sent_ok:
                if send_code in (20024, 1006):
                    if wait := _extract_wait_seconds(js.get("values")):
                        option["rateLimitedUntil"] = time.monotonic() + wait
                raise self._identity_send_error(sts, send_code, channel, js.get("values"))
            wait = (_extract_wait_seconds(js.get("data")) or _extract_wait_seconds(js.get("values"))
                    or _extract_wait_seconds(js))
            if wait:
                option["resendAt"] = time.monotonic() + wait
            return

        # TRUST_DEVICE pushUrl (both device_code and device_push; optional per official IVCode/IVPush)
        raw_push = str(option.get("pushUrl") or "")
        if channel == "device_code":
            if not raw_push:
                log_login_stage(
                    self._logger,
                    mode="password",
                    stage="identity_send",
                    outcome="ok",
                    identity_selected=flag,
                )
                return
            push_url = self._resolve_allowed_xiaomi_url(
                raw_push,
                "设备验证推送地址不在小米官方域名白名单内",
            )
            sts, hs, bs = self._http_fn(
                push_url,
                headers={"Cookie": format_cookie_header(ac)},
                timeout=20.0,
            )
            self._apply_login_cookies(ac, hs)
            if bs and bs.strip():
                js = self._parse_identity_json(bs, stage="identity_send", status=sts, headers=hs, selected=flag)
                send_code = _login_mi_code(js.get("code"))
                sent_ok = sts == 200 and send_code == 0
                logged_code = js.get("code")
                values = js.get("values")
            else:
                send_code = 0 if sts == 200 else None
                sent_ok = sts == 200
                logged_code = None
                values = None
            log_login_stage(
                self._logger,
                mode="password",
                stage="identity_send",
                http=sts,
                mi_code=logged_code,
                headers=hs,
                outcome="ok" if sent_ok else "failed",
                err_code=None if sent_ok else "LOGIN_2FA_SEND_FAILED",
                identity_selected=flag,
            )
            if not sent_ok:
                raise self._identity_send_error(sts, send_code, channel, values)
            return

        # device_push: accept only an empty HTTP 200 or an explicit successful JSON/JSONP object.
        if raw_push:
            push_url = self._resolve_allowed_xiaomi_url(
                raw_push,
                "设备验证推送地址不在小米官方域名白名单内",
            )
            sts, hs, bs = self._http_fn(
                push_url,
                headers={"Cookie": format_cookie_header(ac)},
                timeout=20.0,
            )
            self._apply_login_cookies(ac, hs)
            has_body = bool(bs and bs.strip())
            js_opt = self._parse_jsonp_or_json(bs) if has_body else None
            send_code = _login_mi_code(js_opt.get("code")) if js_opt is not None else None
            sent_ok = sts == 200 and (not has_body or send_code == 0)
            log_login_stage(
                self._logger,
                mode="password",
                stage="identity_send",
                http=sts,
                mi_code=send_code if isinstance(js_opt, dict) and "code" in js_opt else None,
                headers=hs,
                outcome="ok" if sent_ok else "failed",
                err_code=None if sent_ok else "LOGIN_2FA_SEND_FAILED",
                identity_selected=flag,
            )
            if not sent_ok:
                values = js_opt.get("values") if isinstance(js_opt, dict) else None
                raise self._identity_send_error(sts, send_code, channel, values)
        else:
            log_login_stage(
                self._logger,
                mode="password",
                stage="identity_send",
                outcome="ok",
                identity_selected=flag,
            )

        lp_url = self._resolve_allowed_xiaomi_url(
            str(option.get("lpUrl") or ""),
            "设备验证轮询地址不在小米官方域名白名单内",
        )
        cancel_ev = threading.Event()
        with self._lock:
            if self._flows.get(flow["flowId"]) is not flow:
                raise self._flow_not_found()
            prev_cancel = flow.get("pushCancel")
            if prev_cancel is not None:
                prev_cancel.set()
            flow["pushCancel"] = cancel_ev
            flow["pushState"] = {"status": "waiting", "error": None, "account": None}

        worker = threading.Thread(
            target=self._push_poll_loop,
            args=(flow, lp_url, cancel_ev),
            daemon=True,
            name=f"mcb-2fa-{str(flow['flowId'])[:8]}",
        )
        worker.start()

    @staticmethod
    def _twofa_payload(
        flow_id: str,
        active: dict[str, Any],
        prepared_list: list[dict[str, Any]],
        *,
        challenge_sent: bool = True,
        send_error: str = "",
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "status": "twofa_required",
            "flowId": flow_id,
            "channel": active["channel"],
            "maskedTarget": active["maskedTarget"],
            "devices": list(active.get("devices") or []),
            "challengeSent": bool(challenge_sent),
            "availableChannels": [
                {
                    "channel": opt["channel"],
                    "label": opt["label"],
                    "maskedTarget": opt["maskedTarget"],
                    "devices": list(opt.get("devices") or []),
                }
                for opt in prepared_list
            ],
        }
        if challenge_sent:
            remaining = math.ceil(max(active.get("resendAt", 0), active.get("rateLimitedUntil", 0))
                                  - time.monotonic())
            if remaining > 0:
                payload["resendCooldownSec"] = remaining
        if send_error:
            payload["sendError"] = send_error
        return payload

    def _validated_captcha_url(self, raw_url: str) -> str:
        # Only the server-issued account-origin URL is used; never accept an
        # image address from the frontend or forward account cookies cross-origin.
        if not raw_url.strip() or any(ord(ch) < 32 or ch == "\\" for ch in raw_url):
            raise MiCloudError("UNTRUSTED_ENDPOINT", "验证码地址不在受信任的小米账号登录域名内", 502)
        try:
            url = urllib.parse.urljoin(f"{self._account_base}/", raw_url.strip())
            parsed = urllib.parse.urlsplit(url)
            origin = urllib.parse.urlsplit(self._account_base)
            same_origin = (
                parsed.scheme == origin.scheme
                and parsed.hostname == origin.hostname
                and (parsed.port if parsed.port is not None else 443) == (
                    origin.port if origin.port is not None else 443
                )
            )
            allowed = self._allow_url_fn(url)
        except (TypeError, ValueError):
            allowed = False
            same_origin = False
        if not same_origin or not allowed or parsed.username is not None or parsed.password is not None:
            raise MiCloudError("UNTRUSTED_ENDPOINT", "验证码地址不在受信任的小米账号登录域名内", 502)
        return url

    def _load_captcha(self, cap_url: str, ac: dict[str, str]) -> str:
        cap_url = self._validated_captcha_url(cap_url)
        try:
            st, headers, body = self._http_fn(
                cap_url,
                headers={
                    "Cookie": format_cookie_header(ac),
                    "Cache-Control": "no-cache, no-store, max-age=0",
                    "Pragma": "no-cache",
                },
                timeout=10.0,
            )
        except (OSError, urllib.error.URLError, TimeoutError, http.client.HTTPException) as exc:
            if self._logger is not None:
                log_login_stage(self._logger, mode="password", stage="captcha_image",
                                image_present=False, outcome="failed", err_code="LOGIN_CAPTCHA_FETCH_FAILED")
            raise MiCloudError("LOGIN_CAPTCHA_FETCH_FAILED", "获取图形验证码失败，请重新登录", 502) from exc
        had_ick = bool(ac.get("ick"))
        self._apply_login_cookies(ac, headers)
        if had_ick and not ac.get("ick"):
            # A server response explicitly cleared the challenge binding. Even a
            # picture in that response cannot safely reuse the old binding.
            raise MiCloudError("LOGIN_CAPTCHA_FETCH_FAILED", "图形验证码会话已失效，请重新登录", 502)
        if st != 200 or not isinstance(body, bytes) or not body or len(body) > MAX_QR_IMAGE_BYTES:
            if self._logger is not None:
                log_login_stage(self._logger, mode="password", stage="captcha_image", http=st,
                                headers=headers, image_present=False, outcome="failed",
                                err_code="LOGIN_CAPTCHA_FETCH_FAILED")
            raise MiCloudError("LOGIN_CAPTCHA_FETCH_FAILED", "未取得有效图形验证码，请重新登录", 502)
        if body.startswith(b"\x89PNG\r\n\x1a\n"):
            mime = "image/png"
        elif body.startswith(b"\xff\xd8\xff"):
            mime = "image/jpeg"
        elif body.startswith((b"GIF87a", b"GIF89a")):
            mime = "image/gif"
        else:
            if self._logger is not None:
                log_login_stage(self._logger, mode="password", stage="captcha_image", http=st,
                                headers=headers, image_present=False, outcome="failed",
                                err_code="LOGIN_CAPTCHA_FETCH_FAILED")
            raise MiCloudError("LOGIN_CAPTCHA_FETCH_FAILED", "小米登录服务未返回验证码图片，请重新登录", 502)
        if self._logger is not None:
            log_login_stage(self._logger, mode="password", stage="captcha_image", http=st,
                            headers=headers, image_present=True, outcome="ok")
        return f"data:{mime};base64,{base64.b64encode(body).decode('ascii')}"

    def refresh_captcha(self, flow_id: str) -> dict[str, Any]:
        """Request a new image from Xiaomi; the user must still solve it manually."""
        flow = self._claim_flow(str(flow_id or "").strip(), "captcha")
        keep = False
        try:
            ac = dict(flow["ac"])
            cap_url = str(flow["captchaUrl"])
            image = self._load_captcha(cap_url, ac)
            self._set_challenge(flow, "captcha", ac, dict(flow["sp"]), captchaUrl=cap_url)
            keep = True
            if self._logger is not None:
                log_login_stage(self._logger, mode="password", stage="captcha_refresh",
                                image_present=True, reused_flow=True, outcome="ok")
            return {"flowId": flow["flowId"], "captchaDataUrl": image}
        except MiCloudError as exc:
            if self._logger is not None:
                log_login_stage(self._logger, mode="password", stage="captcha_refresh",
                                reused_flow=True, outcome="failed", err_code=exc.code)
            reason = exc.__cause__
            if isinstance(reason, urllib.error.URLError):
                reason = reason.reason
            if exc.code == "LOGIN_CAPTCHA_FETCH_FAILED" and isinstance(reason, (socket.gaierror, ConnectionRefusedError)):
                # No connection was established. Xiaomi could not have rotated
                # this challenge; allow another explicit image refresh.
                keep = True
                raise MiCloudError("LOGIN_CAPTCHA_FETCH_FAILED", "暂时无法连接小米登录服务，请再次刷新验证码", 502) from exc
            # A response may already have changed the challenge cookie even if
            # the image could not be delivered (e.g. a timeout while reading).
            # Do not expose a stale challenge when the outcome is unknown.
            if exc.__cause__ is not None and exc.code == "LOGIN_CAPTCHA_FETCH_FAILED":
                raise MiCloudError("LOGIN_FLOW_NOT_FOUND", "无法确认验证码刷新结果，请重新提交账号密码登录", 404) from exc
            raise self._flow_not_found() from exc
        finally:
            self._release_flow(flow, keep=keep)

    def start(
        self,
        account: str,
        password: str,
        *,
        captcha_code: str = "",
        flow_id: str | None = None,
        relogin_account_id: str | None = None,
        device_id: str | None = None,
    ) -> dict[str, Any]:
        user = str(account or "").strip()
        pw = str(password or "")
        flow_id = str(flow_id or "").strip()
        if not user or not pw:
            raise MiCloudError("LOGIN_INVALID_INPUT", "请输入小米账号和密码", 400)
        if flow_id:
            flow = self._claim_flow(
                flow_id, "captcha", account=user, relogin_account_id=relogin_account_id
            )
            if not captcha_code.strip():
                self._release_flow(flow, keep=True)
                raise MiCloudError("LOGIN_INVALID_CODE", "请输入图形验证码", 400)
        else:
            if captcha_code.strip():
                raise self._flow_not_found()
            flow = self._new_flow(user, relogin_account_id, device_id)
        keep = False
        try:
            result = self._start_attempt(user, pw, captcha_code, flow)
            keep = result.get("status") in ("captcha_required", "twofa_required")
            return result
        except (OSError, http.client.HTTPException) as exc:
            raise MiCloudError("NETWORK_ERROR", "连接小米登录服务失败，请重试", 502) from exc
        finally:
            self._release_flow(flow, keep=keep)

    def _start_attempt(
        self, user: str, pw: str, captcha_code: str, flow: dict[str, Any]
    ) -> dict[str, Any]:
        dev_id = str(flow["deviceId"])
        relogin_id = flow.get("reloginAccountId")
        cur_flow_id = str(flow["flowId"])
        if flow["phase"] == "captcha":
            ac = dict(flow["ac"])
            sp = dict(flow["sp"])
        else:
            ac = {"deviceId": dev_id, "sdkVersion": "4.2.29"}
            try:
                st, h, b = self._http_fn(
                    f"{self._account_base}/pass/serviceLogin?{_PC_SILENT_LOGIN_CALLBACK_QUERY}&sid=i.mi.com&_json=true&_locale=zh_CN",
                    headers={"Cookie": format_cookie_header(ac)},
                    timeout=20.0,
                )
            except (OSError, urllib.error.URLError, TimeoutError) as exc:
                raise MiCloudError("NETWORK_ERROR", f"连接小米登录服务失败：{type(exc).__name__}", 502) from exc
            self._apply_login_cookies(ac, h)
            sp = self._parse_login_json(b, "LOGIN_INIT_FAILED", "初始化密码登录参数失败")
            params_present = bool(sp.get("_sign") and "callback" in sp and "qs" in sp)
            if self._logger is not None:
                log_login_stage(self._logger, mode="password", stage="init", http=st,
                                mi_code=sp.get("code"), headers=h, params_present=params_present,
                                outcome="ok" if st == 200 and params_present else "failed")
            if st != 200 or not params_present:
                raise MiCloudError("LOGIN_INIT_FAILED", "初始化密码登录参数失败", 502)

        pw_hash = hashlib.md5(pw.encode("utf-8")).hexdigest().upper()
        form: dict[str, str] = {
            "_json": "true",
            "sid": str(sp.get("sid") or "i.mi.com"),
            "callback": str(sp["callback"]),
            "_sign": str(sp["_sign"]),
            "qs": str(sp["qs"]),
            "user": user,
            "hash": pw_hash,
        }
        if captcha_code.strip():
            form["captCode"] = captcha_code.strip()

        try:
            st2, h2, b2 = self._http_fn(
                f"{self._account_base}/pass/serviceLoginAuth2",
                method="POST",
                headers={
                    "Cookie": format_cookie_header(ac),
                    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                },
                data=urllib.parse.urlencode(form).encode("utf-8"),
                timeout=20.0,
            )
        except (OSError, urllib.error.URLError, TimeoutError) as exc:
            raise MiCloudError("NETWORK_ERROR", f"提交登录请求失败：{type(exc).__name__}", 502) from exc

        self._apply_login_cookies(ac, h2)
        res = self._parse_login_json(b2, "LOGIN_RESPONSE_INVALID", "小米登录服务返回无效响应")
        if self._logger is not None:
            challenge = bool(res.get("captchaUrl") or res.get("notificationUrl"))
            log_login_stage(self._logger, mode="password", stage="submit", http=st2,
                            mi_code=res.get("code"), headers=h2,
                            captcha_present=bool(captcha_code.strip()), challenge_present=challenge,
                            identity_present=bool(res.get("userId")),
                            pass_credential_present=bool(res.get("passToken")),
                            location_present=bool(res.get("location")),
                            outcome="challenge" if st2 == 200 and challenge else (
                                "ok" if st2 == 200 and res.get("code") == 0 else "failed"))
        if st2 != 200:
            raise MiCloudError("LOGIN_RESPONSE_INVALID", "小米密码登录请求未正常完成，请重试", 502)

        if res.get("captchaUrl"):
            cap_url = self._validated_captcha_url(str(res["captchaUrl"]))
            cap_data_url = self._load_captcha(cap_url, ac)
            self._set_challenge(flow, "captcha", ac, sp, captchaUrl=cap_url)
            return {
                "status": "captcha_required",
                "flowId": cur_flow_id,
                "captchaDataUrl": cap_data_url,
            }

        if res.get("notificationUrl"):
            notification_url = self._resolve_allowed_xiaomi_url(
                str(res["notificationUrl"]),
                "二次验证地址不在小米官方域名白名单内",
            )
            parsed = urllib.parse.urlsplit(notification_url)
            id_list_url = parsed._replace(
                path=parsed.path.replace("/fe/service/identity/authStart", "/identity/list")
            ).geturl()
            log_login_stage(self._logger, mode="password", stage="identity_list", outcome="started")
            stl, hl, bl = self._http_fn(id_list_url, headers={"Cookie": format_cookie_header(ac)}, timeout=20.0)
            self._apply_login_cookies(ac, hl)
            jl = self._parse_identity_json(bl, stage="identity_list", status=stl, headers=hl)
            list_code = _login_mi_code(jl.get("code"))
            # Xiaomi /identity/list returns code=0 when already satisfied (follow location)
            # and code=2 when additional verification factors are required.
            list_ok = stl == 200 and ("code" not in jl or list_code in (0, 2))
            direct_location = list_ok and list_code == 0 and bool(jl.get("location"))
            candidates, identity_facts = _identity_method_candidates(jl)
            if direct_location:
                reason_code = _login_mi_code(jl.get("reason"))
                if reason_code == 2:
                    log_login_stage(
                        self._logger,
                        mode="password",
                        stage="identity_list",
                        http=stl,
                        mi_code=jl.get("code"),
                        headers=hl,
                        location_present=True,
                        outcome="failed",
                        err_code="LOGIN_2FA_UNSUPPORTED",
                        identity_selected=None,
                        **identity_facts,
                    )
                    raise MiCloudError("LOGIN_2FA_UNSUPPORTED", "小米账号要求额外网页校验，请改用扫码登录", 400)
                log_login_stage(
                    self._logger,
                    mode="password",
                    stage="identity_list",
                    http=stl,
                    mi_code=jl.get("code"),
                    headers=hl,
                    location_present=True,
                    outcome="ok",
                    identity_selected=None,
                    **identity_facts,
                )
                self._require_current_flow(flow)
                return self._complete_verified_2fa(flow, ac, jl)

            primary_flag = candidates[0] if (list_ok and candidates) else None
            err_code = (
                "LOGIN_RESPONSE_INVALID"
                if not list_ok
                else ("LOGIN_2FA_UNSUPPORTED" if primary_flag is None else None)
            )
            log_login_stage(
                self._logger,
                mode="password",
                stage="identity_list",
                http=stl,
                mi_code=jl.get("code"),
                headers=hl,
                outcome="ok" if err_code is None else "failed",
                err_code=err_code,
                identity_selected=primary_flag,
                **identity_facts,
            )
            if not list_ok:
                raise MiCloudError(*_format_identity_error(list_code, stage="list", values=jl.get("values")))
            return self._prepare_twofa_challenge(
                flow, ac, sp, candidates, jl, auto_send_single=True
            )

        if res.get("code") != 0:
            err_code, err_msg, err_status = _format_password_login_error(res)
            raise MiCloudError(err_code, err_msg, err_status)

        self._require_current_flow(flow)
        return self._finish_login(res, ac, {}, dev_id, relogin_id)

    def _prepare_twofa_challenge(
        self,
        flow: dict[str, Any],
        ac: dict[str, str],
        sp: dict[str, Any],
        candidates: list[int],
        payload: dict[str, Any],
        *,
        auto_send_single: bool,
        publish_push: bool = False,
    ) -> dict[str, Any]:
        if not candidates:
            raise MiCloudError(
                "LOGIN_2FA_UNSUPPORTED",
                "当前小米身份验证要求无法使用已支持的小米设备、手机短信或邮箱验证完成，请改用扫码登录",
                400,
            )

        prepared_list: list[dict[str, Any]] = []
        first_preflight_err: MiCloudError | None = None
        for cand_flag in candidates:
            self._require_current_flow(flow)
            try:
                prepared_list.append(self._preflight_identity_flag(ac, cand_flag))
            except MiCloudError as exc:
                if len(candidates) == 1:
                    raise
                if first_preflight_err is None:
                    first_preflight_err = exc
        if not prepared_list:
            assert first_preflight_err is not None
            raise first_preflight_err

        active = prepared_list[0]
        trust_selected = payload.get("trustCheckBoxSelected", flow.get("twofaTrustSelected", True))
        challenge = self._twofa_payload(flow["flowId"], active, prepared_list, challenge_sent=False)
        push_state: dict[str, Any] = {"status": "idle", "error": None, "account": None}
        if publish_push:
            push_state.update(status="twofa_required", challenge=challenge)
        self._set_challenge(
            flow,
            "twofa",
            ac,
            sp,
            twofaKey=active["key"],
            twofaFlag=active["flag"],
            twofaChannel=active["channel"],
            twofaOptions={opt["channel"]: opt for opt in prepared_list},
            twofaOrder=[opt["channel"] for opt in prepared_list],
            twofaSent=False,
            twofaTrustSelected=trust_selected is True or trust_selected == "true",
            pushCancel=None,
            pushState=push_state,
        )
        # A chained challenge never replays a previous ticket or sends a new
        # challenge before the user explicitly selects its new method.
        if auto_send_single and len(prepared_list) == 1:
            self._activate_twofa_channel(flow, ac, active)
            with self._lock:
                if self._flows.get(flow["flowId"]) is not flow:
                    raise self._flow_not_found()
                flow["ac"] = ac
                flow["twofaSent"] = True
            return self._twofa_payload(flow["flowId"], active, prepared_list, challenge_sent=True)
        return challenge

    def select_2fa_channel(self, flow_id: str, channel: str) -> dict[str, Any]:
        fid = str(flow_id or "").strip()
        target = str(channel or "").strip()
        flow = self._claim_flow(fid, "twofa")
        keep = True
        try:
            options = dict(flow.get("twofaOptions") or {})
            order = list(flow.get("twofaOrder") or [])
            if target not in options:
                raise MiCloudError("LOGIN_INVALID_INPUT", "所选二次验证方式不可用", 400)
            active = options[target]
            self._await_inflight_push(flow)
            with self._lock:
                if self._flows.get(fid) is not flow:
                    raise self._flow_not_found()
                ac = dict(flow["ac"])
                prev_cancel = flow.get("pushCancel")
                if prev_cancel is not None:
                    prev_cancel.set()
                previous_channel = flow.get("twofaChannel")
                previous = (options.get(previous_channel) if previous_channel in ("phone", "email")
                            and flow.get("twofaSent") is True else None)
                flow["twofaKey"] = active["key"]
                flow["twofaFlag"] = active["flag"]
                flow["twofaChannel"] = active["channel"]
                flow["twofaSent"] = previous is active
                # Even a same-channel push restart cancels the previous worker.
                flow["pushCancel"] = None
                flow.pop("pushRequestDone", None)
                flow["pushState"] = {"status": "idle", "error": None, "account": None}
            send_error = ""
            try:
                self._activate_twofa_channel(flow, ac, active)
            except (MiCloudError, OSError, http.client.HTTPException) as exc:
                retryable = isinstance(exc, (_TicketSendRefused, OSError, http.client.HTTPException))
                if previous is None or not retryable:
                    with self._lock:
                        if self._flows.get(fid) is flow:
                            flow["ac"] = ac
                            flow["twofaSent"] = False
                    raise
                # No new ticket has been confirmed. Restore only the
                # previously-current, acknowledged phone/email challenge.
                # Never resurrect a method after a successful switch or reuse
                # an already consumed code from an earlier factor.
                active = previous
                send_error = (exc.message if isinstance(exc, _TicketSendRefused)
                              else "本次发送结果未知，请勿连续重发")
                send_error += "。可尝试输入此前收到的验证码；是否仍有效以小米校验为准"
            with self._lock:
                if self._flows.get(fid) is not flow:
                    raise self._flow_not_found()
                flow["ac"] = ac
                flow["twofaKey"] = active["key"]
                flow["twofaFlag"] = active["flag"]
                flow["twofaChannel"] = active["channel"]
                flow["twofaSent"] = True
                flow["updatedAt"] = time.monotonic()
            prepared_list = [options[ch] for ch in order if ch in options]
            return self._twofa_payload(fid, active, prepared_list, challenge_sent=True, send_error=send_error)
        except MiCloudError as exc:
            keep = exc.code in ("LOGIN_2FA_SEND_FAILED", "LOGIN_INVALID_INPUT", "LOGIN_FLOW_BUSY")
            raise
        except (OSError, http.client.HTTPException) as exc:
            raise MiCloudError("NETWORK_ERROR", "与小米验证服务通信失败，请重试", 502) from exc
        finally:
            self._release_flow(flow, keep=keep)

    def twofa_status(self, flow_id: str) -> dict[str, Any]:
        fid = str(flow_id or "").strip()
        with self._lock:
            self._prune_locked()
            flow = self._flows.get(fid)
            if flow is None or flow.get("phase") not in ("twofa", "completed_push"):
                raise self._flow_not_found()
            ps = dict(flow.get("pushState") or {"status": "idle", "error": None, "account": None})
            channel = flow.get("twofaChannel")
        result = {
            "flowId": fid,
            "channel": channel,
            "status": ps.get("status") or "idle",
            "error": ps.get("error"),
            "account": ps.get("account"),
        }
        if ps.get("status") == "twofa_required":
            result["challenge"] = ps["challenge"]
        if ps.get("terminal"):
            result["terminal"] = True
        return result

    def _set_push_state(
        self,
        flow: dict[str, Any],
        cancel_ev: threading.Event,
        status: str,
        *,
        error: str | None = None,
        account: dict[str, Any] | None = None,
    ) -> None:
        with self._lock:
            if (
                cancel_ev.is_set()
                or self._flows.get(flow["flowId"]) is not flow
                or flow.get("pushCancel") is not cancel_ev
            ):
                return
            flow["pushState"] = {"status": status, "error": error, "account": account}
            flow["updatedAt"] = time.monotonic()

    def _owns_push_locked(self, flow: dict[str, Any], cancel_ev: threading.Event) -> bool:
        return (not cancel_ev.is_set()
                and self._flows.get(flow["flowId"]) is flow
                and flow.get("phase") == "twofa"
                and flow.get("pushCancel") is cancel_ev)

    def _publish_push_cookies(self, flow: dict[str, Any], cancel_ev: threading.Event,
                              cookies: dict[str, str]) -> bool:
        with self._lock:
            if not self._owns_push_locked(flow, cancel_ev):
                return False
            flow["ac"] = dict(cookies)
            return True

    def _await_inflight_push(self, flow: dict[str, Any]) -> None:
        # select_2fa_channel already owns the flow's busy claim, so the
        # worker cannot start another poll or confirm the old challenge.
        # Wait for just this request within its original deadline and the
        # frontend's 45s select budget (leaving 20s for the actual send).
        with self._lock:
            pending = flow.get("pushRequestDone") if self._flows.get(flow["flowId"]) is flow else None
        if pending is None:
            return
        pending["done"].wait(min(_TWOFA_PUSH_SWITCH_WAIT_SEC,
                                 max(0.0, pending["deadline"] - time.monotonic())))
        with self._lock:
            if self._flows.get(flow["flowId"]) is not flow:
                raise self._flow_not_found()
            if not pending.get("published"):
                # A request still in flight or one that failed without
                # an accepted response cannot establish fresh state.
                # Keep the original activation; do not send using stale state.
                raise MiCloudError("LOGIN_FLOW_BUSY", "设备确认状态尚未确定，请稍后重新选择验证方式，或取消后改用扫码登录", 409)

    def _push_poll_loop(
        self,
        flow: dict[str, Any],
        lp_url: str,
        cancel_ev: threading.Event,
    ) -> None:
        deadline = time.monotonic() + _TWOFA_PUSH_TTL_SEC
        last_log_key: tuple[Any, ...] | None = None

        def emit_poll(outcome: str, http: int | None = None, mi_code: Any = None, headers: Any = None, err_code: str | None = None) -> None:
            nonlocal last_log_key
            key = (outcome, http, _login_mi_code(mi_code), err_code)
            if key != last_log_key:
                last_log_key = key
                log_login_stage(
                    self._logger,
                    mode="password",
                    stage="identity_push_poll",
                    outcome=outcome,
                    http=http,
                    mi_code=mi_code,
                    headers=headers,
                    err_code=err_code,
                    identity_selected=_IDENTITY_FLAG_TRUST_DEVICE,
                )

        while not cancel_ev.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            # The activation request may still be committing its cookie
            # updates; do not poll until its flow claim has been released.
            with self._lock:
                if not self._owns_push_locked(flow, cancel_ev):
                    return
                ac = None if flow.get("busy") else dict(flow["ac"])
                if ac is not None:
                    poll_timeout = min(35.0, remaining)
                    pending = {"done": threading.Event(), "deadline": time.monotonic() + poll_timeout}
                    flow["pushRequestDone"] = pending
            if ac is None:
                cancel_ev.wait(0.05)
                continue
            published = False
            try:
                try:
                    st, headers, body = self._http_fn(
                        lp_url,
                        headers={"Cookie": format_cookie_header(ac)},
                        timeout=poll_timeout,
                    )
                    if st == 200:
                        self._apply_login_cookies(ac, headers)
                        # Publish the current response before waking a
                        # waiting selector. The old cancel identity is
                        # invalid once the selection has taken its snapshot.
                        if not self._publish_push_cookies(flow, cancel_ev, ac):
                            return
                        published = True
                finally:
                    with self._lock:
                        pending["published"] = published
                        if flow.get("pushRequestDone") is pending:
                            flow.pop("pushRequestDone")
                        pending["done"].set()
            except (TimeoutError, urllib.error.URLError) as exc:
                if isinstance(exc, TimeoutError) or "timed out" in str(exc).lower():
                    emit_poll("timeout")
                    cancel_ev.wait(0.5)
                    continue
                emit_poll("failed", err_code="NETWORK_ERROR")
                self._set_push_state(flow, cancel_ev, "error", error="轮询设备确认状态时网络异常，请点击「重新推送」或切换其他验证方式")
                return
            except (OSError, http.client.HTTPException):
                emit_poll("failed", err_code="NETWORK_ERROR")
                self._set_push_state(flow, cancel_ev, "error", error="轮询设备确认状态时连接中断，请点击「重新推送」或切换其他验证方式")
                return

            if cancel_ev.is_set():
                return
            if st in (401, 403):
                emit_poll("failed", http=st, headers=headers, err_code="LOGIN_FLOW_NOT_FOUND")
                self._set_push_state(flow, cancel_ev, "error", error=f"小米验证服务拒绝了设备确认请求（HTTP {st}），请重新登录")
                return
            if st == 408 or 500 <= st < 600:
                emit_poll("failed", http=st, headers=headers, err_code="LOGIN_RESPONSE_INVALID")
                cancel_ev.wait(0.5)
                continue
            if st != 200:
                emit_poll("failed", http=st, headers=headers, err_code="LOGIN_RESPONSE_INVALID")
                self._set_push_state(flow, cancel_ev, "error", error=f"查询设备确认状态失败（HTTP {st}），请重试或切换其他验证方式")
                return

            payload = self._parse_jsonp_or_json(body)
            if payload is None:
                emit_poll("failed", http=st, headers=headers, err_code="LOGIN_RESPONSE_INVALID")
                self._set_push_state(flow, cancel_ev, "error", error="设备确认服务返回了无法解析的响应")
                return

            code = _login_mi_code(payload.get("code"))
            if code == 70016 or (code in (0, None) and not payload.get("confirmResult")):
                emit_poll("waiting", http=st, mi_code=code, headers=headers)
                cancel_ev.wait(0.5)
                continue
            if code in (70008, 70024, 21307, 24017):
                emit_poll("expired", http=st, mi_code=code, headers=headers)
                self._set_push_state(flow, cancel_ev, "expired", error="等待设备确认超时或已失效，请点击「重新推送」或切换其他验证方式")
                return
            if code == 0 and payload.get("confirmResult"):
                emit_poll("ok", http=st, mi_code=0, headers=headers)
                confirm_result = str(payload["confirmResult"])
                fid = str(flow["flowId"])
                acquired = False
                for _ in range(100):
                    with self._lock:
                        if not self._owns_push_locked(flow, cancel_ev):
                            return
                        if flow.get("busy"):
                            pass
                        elif flow.get("twofaChannel") != "device_push":
                            return
                        else:
                            flow["busy"] = True
                            submit_ac = dict(flow["ac"])
                            acquired = True
                            break
                    cancel_ev.wait(0.05)
                if not acquired:
                    return
                try:
                    ver_url = f"{self._account_base}/identity/auth/deviceAuth?_dc={_millis()}"
                    stv, hv, bv = self._http_fn(
                        ver_url,
                        method="POST",
                        headers={
                            "Cookie": format_cookie_header(submit_ac),
                            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                        },
                        data=urllib.parse.urlencode(
                            {
                                "_flag": str(_IDENTITY_FLAG_TRUST_DEVICE),
                                "confirmResult": confirm_result,
                                "type": str(
                                    ((flow.get("twofaOptions") or {}).get("device_push") or {}).get("rawDeviceType")
                                    or "push"
                                ).strip(),
                                "_json": "true",
                            }
                        ).encode("utf-8"),
                        timeout=20.0,
                    )
                    self._apply_login_cookies(submit_ac, hv)
                    # An unsuccessful confirmation can still rotate or clear
                    # session state needed for the next available method.
                    if not self._publish_push_cookies(flow, cancel_ev, submit_ac):
                        return
                    if stv != 200:
                        log_login_stage(
                            self._logger,
                            mode="password",
                            stage="identity_verify",
                            http=stv,
                            headers=hv,
                            outcome="failed",
                            err_code="LOGIN_RESPONSE_INVALID",
                            identity_selected=_IDENTITY_FLAG_TRUST_DEVICE,
                        )
                        self._set_push_state(flow, cancel_ev, "error", error="设备确认提交未正常完成，请点击「重新推送」或切换其他验证方式")
                        return
                    jv = self._parse_identity_json(
                        bv,
                        stage="identity_verify",
                        status=stv,
                        headers=hv,
                        selected=_IDENTITY_FLAG_TRUST_DEVICE,
                    )
                    ver_code = _login_mi_code(jv.get("code"))
                    log_login_stage(
                        self._logger,
                        mode="password",
                        stage="identity_verify",
                        http=stv,
                        mi_code=jv.get("code"),
                        headers=hv,
                        location_present=bool(jv.get("location")),
                        outcome="challenge" if ver_code == 2 else ("ok" if ver_code == 0 else "failed"),
                        identity_selected=_IDENTITY_FLAG_TRUST_DEVICE,
                    )
                    if ver_code == 2:
                        candidates, _ = _identity_method_candidates(jv)
                        try:
                            self._prepare_twofa_challenge(
                                flow, submit_ac, dict(flow["sp"]), candidates, jv,
                                auto_send_single=False, publish_push=True,
                            )
                        except (MiCloudError, OSError, http.client.HTTPException) as exc:
                            error = (exc.message if isinstance(exc, MiCloudError)
                                     else "准备后续身份验证时网络异常，请重新登录")
                            # The confirmed device challenge has been consumed.
                            # Keep a terminal status for the polling UI, but
                            # invalidate all old methods and tickets.
                            self._set_challenge(
                                flow, "twofa", submit_ac, dict(flow["sp"]),
                                twofaChannel="device_push", twofaSent=False,
                                pushState={"status": "error", "error": error, "account": None, "terminal": True},
                            )
                        return
                    if ver_code != 0:
                        _, msg, _ = _format_identity_error(ver_code, stage="verify", channel="device_push", values=jv.get("values"))
                        self._set_push_state(flow, cancel_ev, "error", error=msg)
                        return
                    done = self._complete_verified_2fa(flow, submit_ac, jv)
                    with self._lock:
                        if self._flows.get(fid) is flow and flow.get("pushCancel") is cancel_ev:
                            flow["phase"] = "completed_push"
                            flow["pushState"] = {"status": "completed", "error": None, "account": done["account"]}
                            flow["updatedAt"] = time.monotonic()
                except MiCloudError as exc:
                    self._set_push_state(flow, cancel_ev, "error", error=exc.message)
                except (OSError, http.client.HTTPException):
                    self._set_push_state(flow, cancel_ev, "error", error="提交设备确认时网络异常，请重试")
                finally:
                    with self._lock:
                        if self._flows.get(fid) is flow:
                            flow["busy"] = False
                return

            emit_poll("failed", http=st, mi_code=code, headers=headers, err_code="LOGIN_RESPONSE_INVALID")
            _, msg, _ = _format_identity_error(code, stage="push_poll", channel="device_push", values=payload.get("values"))
            self._set_push_state(flow, cancel_ev, "error", error=msg)
            return

        if not cancel_ev.is_set():
            emit_poll("expired")
            self._set_push_state(flow, cancel_ev, "expired", error="等待设备确认超时，请点击「重新推送」或切换其他验证方式")

    def verify_2fa(self, flow_id: str, code: str) -> dict[str, Any]:
        ticket = str(code or "").strip()
        flow_id = str(flow_id or "").strip()
        if not ticket:
            raise MiCloudError("LOGIN_INVALID_CODE", "请输入二次验证码", 400)
        flow = self._claim_flow(flow_id, "twofa")
        keep = False
        try:
            result = self._verify_2fa_attempt(flow_id, ticket, flow)
            keep = result.get("status") == "twofa_required"
            return result
        except MiCloudError as exc:
            keep = exc.code in ("LOGIN_2FA_WRONG", "LOGIN_INVALID_CODE", "LOGIN_INVALID_INPUT")
            raise
        except (OSError, http.client.HTTPException) as exc:
            raise MiCloudError("NETWORK_ERROR", "与小米验证服务通信失败，无法确认验证码是否已使用，请重新登录", 502) from exc
        finally:
            self._release_flow(flow, keep=keep)

    def _complete_verified_2fa(
        self,
        flow: dict[str, Any],
        ac: dict[str, str],
        jv: dict[str, Any],
    ) -> dict[str, Any]:
        cc: dict[str, str] = {}
        if jv.get("location"):
            redirect_status, final_url, _ = follow_redirects_collecting_cookies(
                str(jv["location"]),
                account_cookies=ac,
                cloud_cookies=cc,
                http_fn=self._http_fn,
                allow_url_fn=self._allow_url_fn,
            )
            # Cookies collected on an intermediate hop do not establish
            # authentication if the final response denies or fails the
            # login. If account.xiaomi.com already issued a fresh
            # passToken and only a downstream cloud host hop failed,
            # discard unconfirmed cloud cookies and let _finalize_login
            # cold-mint and verify serviceToken via silent_renew().
            if not 200 <= redirect_status < 300:
                has_account_pass = bool(
                    ac.get("userId")
                    and ac.get("passToken")
                    and str(ac.get("passToken")).upper() != "EXPIRED"
                )
                final_host = urllib.parse.urlsplit(final_url).hostname or ""
                if has_account_pass and not _is_account_host(final_host):
                    cc.clear()
                else:
                    if redirect_status in (401, 403):
                        error = self._flow_not_found()
                    else:
                        error = MiCloudError("LOGIN_RESPONSE_INVALID", "小米二次验证登录跳转未完成，请重新登录", 502)
                    if self._logger is not None:
                        log_login_stage(
                            self._logger,
                            mode="password",
                            stage="identity_verify",
                            http=redirect_status,
                            location_present=True,
                            pass_credential_present=has_account_pass,
                            cloud_credential_present=bool(cc.get("serviceToken")),
                            outcome="failed",
                            err_code=error.code,
                            identity_selected=flow.get("twofaFlag"),
                        )
                    raise error

        res: dict[str, Any] = {}
        has_pass_token = bool(ac.get("passToken") and str(ac.get("passToken")).upper() != "EXPIRED")
        if not has_pass_token and not cc.get("serviceToken"):
            strenew, hr, br = self._http_fn(
                f"{self._account_base}/pass/serviceLogin?{_PC_SILENT_LOGIN_CALLBACK_QUERY}&sid=i.mi.com&_json=true&_locale=zh_CN",
                headers={"Cookie": format_cookie_header(ac)},
                timeout=20.0,
            )
            self._apply_login_cookies(ac, hr)
            res = self._parse_login_json(br, "LOGIN_RESPONSE_INVALID", "小米登录服务返回无效响应")
            if strenew != 200:
                raise MiCloudError("LOGIN_RESPONSE_INVALID", "小米登录服务未正常完成，请重试", 502)

        self._require_current_flow(flow)
        return self._finish_login(res, ac, cc, str(flow["deviceId"]), flow.get("reloginAccountId"))

    def _verify_2fa_attempt(
        self, flow_id: str, ticket: str, flow: dict[str, Any]
    ) -> dict[str, Any]:
        ac = dict(flow["ac"])
        key = str(flow["twofaKey"])
        flag = int(flow["twofaFlag"])
        active_channel = str(flow.get("twofaChannel") or ("phone" if flag == _IDENTITY_FLAG_SMS else "email"))
        if active_channel == "device_push":
            raise MiCloudError("LOGIN_INVALID_INPUT", "请在其他小米设备上点击允许登录，或切换到其他验证方式", 400)
        if not flow.get("twofaSent"):
            raise MiCloudError("LOGIN_INVALID_INPUT", "请先选择验证方式并发送验证码", 400)

        if active_channel == "device_code":
            ver_url = f"{self._account_base}/identity/auth/deviceAuth?_dc={_millis()}"
            raw_dev_type = str(
                ((flow.get("twofaOptions") or {}).get("device_code") or {}).get("rawDeviceType") or ""
            ).strip()
            form_data: dict[str, str] = {"_flag": str(flag), "ticket": ticket, "_json": "true"}
            if raw_dev_type:
                form_data["type"] = raw_dev_type
        else:
            ver_url = f"{self._account_base}/identity/auth/verify{key}?_dc={_millis()}"
            form_data = {
                "_flag": str(flag), "ticket": ticket,
                "trust": "true" if flow.get("twofaTrustSelected", True) else "false",
                "_json": "true",
            }

        stv, hv, bv = self._http_fn(
            ver_url,
            method="POST",
            headers={
                "Cookie": format_cookie_header(ac),
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            },
            data=urllib.parse.urlencode(form_data).encode("utf-8"),
            timeout=20.0,
        )
        self._apply_login_cookies(ac, hv)
        if stv != 200:
            if stv in (401, 403):
                error = self._flow_not_found()
            else:
                error = MiCloudError("LOGIN_RESPONSE_INVALID", "小米二次验证请求未正常完成，请重新登录", 502)
            if self._logger is not None:
                log_login_stage(
                    self._logger,
                    mode="password",
                    stage="identity_verify",
                    http=stv,
                    headers=hv,
                    outcome="failed",
                    err_code=error.code,
                    identity_selected=flag,
                )
            raise error
        jv = self._parse_identity_json(bv, stage="identity_verify", status=stv, headers=hv, selected=flag)
        ver_code = _login_mi_code(jv.get("code"))
        if self._logger is not None:
            log_login_stage(
                self._logger,
                mode="password",
                stage="identity_verify",
                http=stv,
                mi_code=jv.get("code"),
                headers=hv,
                location_present=bool(jv.get("location")),
                outcome="challenge" if ver_code == 2 else ("ok" if ver_code == 0 else "failed"),
                identity_selected=flag,
            )
        if ver_code == 2:
            candidates, _ = _identity_method_candidates(jv)
            try:
                return self._prepare_twofa_challenge(
                    flow, ac, dict(flow["sp"]), candidates, jv, auto_send_single=False
                )
            except MiCloudError:
                # Never retain the already consumed previous challenge, even
                # for an error normally eligible for an in-place ticket retry.
                self._release_flow(flow, keep=False)
                raise
        if ver_code != 0:
            with self._lock:
                if self._flows.get(flow_id) is flow:
                    flow["ac"] = ac
            err_code, err_msg, err_status = _format_identity_error(
                ver_code, stage="verify", channel=active_channel, values=jv.get("values")
            )
            raise MiCloudError(err_code, err_msg, err_status)

        return self._complete_verified_2fa(flow, ac, jv)

    def _finish_login(
        self,
        res: dict[str, Any],
        ac: dict[str, str],
        cc: dict[str, str],
        device_id: str,
        relogin_account_id: str | None,
    ) -> dict[str, Any]:
        user_id = str(res.get("userId") or ac.get("userId") or cc.get("userId") or "")
        c_user_id = str(res.get("cUserId") or ac.get("cUserId") or cc.get("cUserId") or "")
        pass_token = str(res.get("passToken") or ac.get("passToken") or "")
        if pass_token.upper() == "EXPIRED":
            pass_token = ""
        if not user_id or (not pass_token and not cc.get("serviceToken")):
            raise MiCloudError("LOGIN_INCOMPLETE", "登录未返回有效凭据，请重试", 502)
        clean_ac: dict[str, str] = {"deviceId": device_id, "userId": user_id}
        if c_user_id:
            clean_ac["cUserId"] = c_user_id
        if pass_token:
            clean_ac["passToken"] = pass_token
        session = {
            "origin": DEFAULT_ORIGIN,
            "userId": user_id,
            "cUserId": c_user_id,
            "deviceId": device_id,
            "loginMethod": "password",
            "accountCookies": clean_ac,
            "cloudCookies": cc,
        }
        acct_summary = self._on_completed(session, relogin_account_id)
        return {"status": "completed", "account": acct_summary}

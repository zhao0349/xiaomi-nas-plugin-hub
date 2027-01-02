"""Shared Xiaomi account HTTP, cookie, URL validation, and redacted logging helpers."""

from __future__ import annotations

import base64
import email.utils
import http.client
import ipaddress
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from datetime import timezone
from typing import Any

try:
    from hub import log_utils as _auth_log_utils
except ImportError:  # pragma: no cover - isolated auth harness
    _auth_log_utils = None  # type: ignore[assignment]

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


def _identity_factor_id(value: Any) -> int | None:
    """Accept official Xiaomi identity bitmask width up to 1<<44."""
    return value if type(value) is int and 0 < value <= _IDENTITY_MAX_FLAG else None


def _logged_identity_factor_id(value: Any) -> int | None:
    """Expand only known upstream flags or single-bit IDs in logs; never log OTP-sized ints."""
    factor = _identity_factor_id(value)
    if factor is None:
        return None
    return factor if (factor in _IDENTITY_KNOWN_UPSTREAM_FLAGS or (factor & (factor - 1)) == 0) else None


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
    "QR_INIT", "QR_IMAGE", "QR_NETWORK", "QR_HTTP_401", "QR_HTTP_403",
    "QR_LIMIT", "QR_UNAVAILABLE", "QR_SESSION", "QR_FROZEN", "QR_CHALLENGE",
    "QR_INVALID", "QR_REJECTED", "QR_GONE", "QR_TIMEOUT", "QR_EXCHANGE", "QR_SAVE",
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


ACCOUNT_BASE = "https://account.xiaomi.com"
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36"
)
MAX_REDIRECTS = 8
MAX_QR_IMAGE_BYTES = 256 * 1024
MAX_CONCURRENT_FLOWS = 8
PASSWORD_FLOW_TTL_SEC = 600.0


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
    if logger is None or _auth_log_utils is None:
        return
    fields = login_stage_fields(
        mode=mode, stage=stage, http=http, mi_code=mi_code, err_code=err_code,
        outcome=outcome, headers=headers, **facts,
    )
    if fields is None:
        return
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
        raise XiaomiAuthError("UNTRUSTED_ENDPOINT", err_msg, 502)
    try:
        url = urllib.parse.urljoin(f"{account_base}/", raw.strip())
        parsed = urllib.parse.urlsplit(url)
        allowed = (allow_url_fn(url) and parsed.username is None and parsed.password is None
                   and (not account_service_only or _is_account_host(parsed.hostname or "")))
    except (TypeError, ValueError):
        allowed = False
    if not allowed:
        raise XiaomiAuthError("UNTRUSTED_ENDPOINT", err_msg, 502)
    return url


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


def _cookie_reference_timestamp(headers: Any) -> float:
    server_ts = response_date_timestamp(headers)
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
            expires_ts = http_date_timestamp(av_clean)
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
    stop_before_non_account: bool = False,
    diagnostics: dict[str, Any] | None = None,
) -> tuple[int, str, list[tuple[int, str]]]:
    url = start_url
    hops: list[tuple[int, str]] = []
    status = 0
    # A flat, saved cookie has no known scope. Only revoke tokens set in this chain.
    token_scopes: dict[str, tuple[str, str]] = {}
    for _ in range(max_hops):
        if _has_forbidden_login_url_chars(url):
            raise XiaomiAuthError("UNTRUSTED_REDIRECT", "登录跳转地址不在小米官方域名白名单内", 502)
        parsed = urllib.parse.urlsplit(url)
        host = (parsed.hostname or "").lower().rstrip(".")
        is_account = _is_account_host(host)
        if stop_before_non_account and not is_account:
            try:
                port = parsed.port
            except ValueError:
                port = -1
            if (
                parsed.scheme == "https"
                and bool(host)
                and port in (None, 443)
                and parsed.username is None
                and parsed.password is None
                and not is_non_public_ip_literal(host)
            ):
                break
            raise XiaomiAuthError("UNTRUSTED_REDIRECT", "登录跳转地址不在小米官方域名白名单内", 502)
        if not allow_url_fn(url):
            raise XiaomiAuthError("UNTRUSTED_REDIRECT", "登录跳转地址不在小米官方域名白名单内", 502)
        send_cookies = account_cookies if is_account else cloud_cookies
        hdrs = {"Cookie": format_cookie_header(send_cookies)} if send_cookies else {}
        status, resp_headers, _ = http_fn(url, headers=hdrs, timeout=timeout)
        if diagnostics is not None and is_account and "passToken" in find_expired_set_cookies(resp_headers):
            diagnostics["passTokenExpired"] = True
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
            raise XiaomiAuthError("UNTRUSTED_REDIRECT", "小米登录跳转地址格式无效", 502)
        try:
            url = urllib.parse.urljoin(url, loc)
        except ValueError as exc:
            raise XiaomiAuthError("UNTRUSTED_REDIRECT", "小米登录跳转地址格式无效", 502) from exc
    if diagnostics is not None:
        try:
            diagnostics["finalPath"] = urllib.parse.urlsplit(url).path or "/"
        except ValueError:
            diagnostics["finalPath"] = ""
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

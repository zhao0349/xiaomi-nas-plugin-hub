"""Xiaomi Passport / i.mi.com auth, cookie safety, QR/password login, and cold renewal."""

from __future__ import annotations

import base64
import email.utils
import hashlib
import ipaddress
import json
import re
import shlex
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Callable

DEFAULT_ORIGIN = "https://i.mi.com"
ACCOUNT_BASE = "https://account.xiaomi.com"
PASSPORT_PREFIX = "&&&START&&&"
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
RENEW_COOLDOWN_SEC = 60.0


class MiCloudError(RuntimeError):
    """Structured domain error returned to the WSGI handler."""

    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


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
    except ValueError:
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    if parsed.scheme != "https" or not host or parsed.port not in (None, 443):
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


def _is_expired_set_cookie(name: str, value: str, attrs: str) -> bool:
    if not name or not value:
        return True
    if value.upper() == "EXPIRED":
        return True
    now = time.time()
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
            except ValueError:
                pass
        elif ak_low == "expires":
            try:
                dt = email.utils.parsedate_to_datetime(av_clean)
                if dt is not None and dt.timestamp() <= now:
                    return True
            except (TypeError, ValueError, OverflowError):
                pass
    return False


def find_expired_set_cookies(headers: Any) -> list[str]:
    expired: list[str] = []
    for sc in _raw_set_cookie_headers(headers):
        parts = sc.split(";", 1)
        first = parts[0].strip()
        attrs = parts[1] if len(parts) > 1 else ""
        if "=" not in first:
            continue
        name, value = first.split("=", 1)
        name = name.strip()
        value = value.strip()
        if name and _is_expired_set_cookie(name, value, attrs) and name not in expired:
            expired.append(name)
    return expired


def parse_set_cookie_pairs(headers: Any) -> dict[str, str]:
    """Parse Set-Cookie headers while dropping empty, EXPIRED, Max-Age<=0, or past-Expires clears."""
    out: dict[str, str] = {}
    for sc in _raw_set_cookie_headers(headers):
        parts = sc.split(";", 1)
        first = parts[0].strip()
        attrs = parts[1] if len(parts) > 1 else ""
        if "=" not in first:
            continue
        name, value = first.split("=", 1)
        name = name.strip()
        value = value.strip()
        if _is_expired_set_cookie(name, value, attrs):
            continue
        out[name] = value
    return out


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
    for _ in range(max_hops):
        if not allow_url_fn(url):
            raise MiCloudError("UNTRUSTED_REDIRECT", "登录跳转地址不在小米官方域名白名单内", 502)
        parsed = urllib.parse.urlsplit(url)
        is_account = _is_account_host(parsed.hostname or "")
        send_cookies = account_cookies if is_account else cloud_cookies
        hdrs = {"Cookie": format_cookie_header(send_cookies)} if send_cookies else {}
        status, resp_headers, _ = http_fn(url, headers=hdrs, timeout=timeout)
        got = parse_set_cookie_pairs(resp_headers)
        if is_account:
            account_cookies.update(got)
        else:
            cloud_cookies.update(got)
        hops.append((status, f"{parsed.netloc}{parsed.path}"))
        if status not in (301, 302, 303, 307, 308):
            break
        loc = ""
        if resp_headers is not None:
            loc = resp_headers.get("Location") or resp_headers.get("location") or ""
        if not loc:
            break
        url = urllib.parse.urljoin(url, loc)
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
    except (OSError, urllib.error.URLError, TimeoutError):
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
    ) -> None:
        self._session_lock = threading.RLock()
        copied = dict(session)
        copied.setdefault("origin", DEFAULT_ORIGIN)
        copied.setdefault("deviceId", f"wb_{uuid.uuid4()}")
        copied["accountCookies"] = dict(copied.get("accountCookies") or {})
        copied["cloudCookies"] = dict(copied.get("cloudCookies") or {})
        self.session = copied
        self._on_session_change = on_session_change
        self._http_fn = http_fn
        self._allow_xiaomi_url = allow_xiaomi_url
        self._allow_download_url = allow_download_url
        self._account_base = account_base.rstrip("/")
        self._stream_open_fn = stream_open_fn
        self._renew_lock = threading.Lock()
        self._last_renew_fail_at = 0.0
        self._last_renew_fail_kind = ""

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
        except (OSError, urllib.error.URLError, TimeoutError) as exc:
            raise MiCloudError("NETWORK_ERROR", f"连接小米云服务失败：{type(exc).__name__}", 502) from exc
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
        except (OSError, urllib.error.URLError, TimeoutError) as exc:
            raise MiCloudError("NETWORK_ERROR", f"请求小米云服务失败：{type(exc).__name__}", 502) from exc
        self._harvest_cloud_cookies(resp_headers)
        try:
            payload = json.loads(body.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            payload = {}
        return st, payload if isinstance(payload, dict) else {}

    def get_json(self, path_and_query: str, *, timeout: float = 30.0, retry_auth: bool = True) -> tuple[int, dict[str, Any]]:
        st, payload = self._raw_get_json(path_and_query, timeout=timeout)
        if st == 401 and retry_auth:
            renew = self.silent_renew()
            if renew.get("ok"):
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
            renew = self.silent_renew()
            if renew.get("ok"):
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
                        if retry_auth:
                            renew = self.silent_renew()
                            if renew.get("ok"):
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
                    if retry_auth:
                        renew = self.silent_renew()
                        if renew.get("ok"):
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
        st, payload = self.get_json("/common/check")
        if payload.get("code") == 308:
            redir = str(((payload.get("data") or {}).get("redirectUrl")) or "")
            parsed = urllib.parse.urlsplit(redir)
            if parsed.hostname and self._allow_xiaomi_url(f"https://{parsed.hostname}/common/check"):
                with self._session_lock:
                    self.session["origin"] = f"https://{parsed.hostname}"
                self._persist()
                st, payload = self._raw_get_json("/common/check")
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
            if not ac.get("passToken") or not ac.get("userId"):
                self._last_renew_fail_at = now
                self._last_renew_fail_kind = "auth_expired"
                return {"ok": False, "kind": "auth_expired", "reason": "missing_passToken"}

            saw_network_error = False

            for mode in ("pc_silent", "api"):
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
                        _, _, b1 = self._http_fn(
                            step1_url,
                            headers={"Cookie": format_cookie_header(ac), "Referer": f"{origin}/"},
                            timeout=20.0,
                        )
                        try:
                            j1 = json.loads(b1.decode("utf-8", errors="replace"))
                        except json.JSONDecodeError:
                            continue
                        start_url = str(((j1.get("data") or {}).get("loginUrl")) or "")
                        if not start_url:
                            continue

                    new_ac = dict(ac)
                    new_cc: dict[str, str] = {}
                    if mode == "pc_silent" and old_trust:
                        new_cc["trust_device_auth_token"] = old_trust
                    follow_redirects_collecting_cookies(
                        start_url,
                        account_cookies=new_ac,
                        cloud_cookies=new_cc,
                        http_fn=self._http_fn,
                        allow_url_fn=self._allow_xiaomi_url,
                        timeout=25.0,
                    )
                    if new_cc.get("serviceToken"):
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
                    if exc.code == "NETWORK_ERROR":
                        saw_network_error = True
                    continue
                except (OSError, urllib.error.URLError, TimeoutError):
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
    ) -> None:
        self._on_completed = on_completed
        self._http_fn = http_fn
        self._allow_url_fn = allow_url_fn
        self._account_base = account_base.rstrip("/")
        self._poll_interval_sec = max(0.05, float(poll_interval_sec))
        self._lock = threading.Lock()
        self._flows: dict[str, dict[str, Any]] = {}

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
        sl_url = f"{self._account_base}/pass/serviceLogin?sid=i.mi.com&_json=true&_locale=zh_CN"
        try:
            st1, h1, b1 = self._http_fn(sl_url, headers={"Cookie": format_cookie_header(ac)}, timeout=20.0)
        except (OSError, urllib.error.URLError, TimeoutError) as exc:
            raise MiCloudError("NETWORK_ERROR", f"连接小米登录服务失败：{type(exc).__name__}", 502) from exc
        ac.update(parse_set_cookie_pairs(h1))
        try:
            j1 = json.loads(strip_xiaomi_prefix(b1))
        except json.JSONDecodeError as exc:
            raise MiCloudError("QR_INIT_FAILED", f"小米登录接口返回异常（HTTP {st1}）", 502) from exc

        qs_val = str(j1.get("qs") or "")
        callback = str(j1.get("callback") or "")
        sign = str(j1.get("_sign") or "")
        service_param = str(j1.get("serviceParam") or "")
        if not (qs_val and callback and sign):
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
        try:
            st2, h2, b2 = self._http_fn(
                f"{self._account_base}/longPolling/loginUrl?{lp_q}",
                headers={"Cookie": format_cookie_header(ac)},
                timeout=20.0,
            )
        except (OSError, urllib.error.URLError, TimeoutError) as exc:
            raise MiCloudError("NETWORK_ERROR", f"获取小米二维码失败：{type(exc).__name__}", 502) from exc
        ac.update(parse_set_cookie_pairs(h2))
        try:
            j2 = json.loads(strip_xiaomi_prefix(b2))
        except json.JSONDecodeError as exc:
            raise MiCloudError("QR_INIT_FAILED", f"二维码接口返回异常（HTTP {st2}）", 502) from exc

        qr_url = str(j2.get("qr") or "")
        lp_url = str(j2.get("lp") or "")
        timeout_sec = min(max(int(j2.get("timeout") or 300), 30), 300)
        if j2.get("code") != 0 or not qr_url or not lp_url:
            raise MiCloudError("QR_INIT_FAILED", "小米服务未返回有效二维码或轮询地址", 502)
        if not self._allow_url_fn(lp_url):
            raise MiCloudError("UNTRUSTED_ENDPOINT", "扫码轮询地址不在小米官方域名白名单内", 502)

        qr_data_url = _fetch_image_data_url(qr_url, ac, http_fn=self._http_fn, allow_url_fn=self._allow_url_fn)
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
            args=(flow_id, lp_url, ac, dev_id, timeout_sec, cancel_ev, relogin_account_id),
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

    def _poll_loop(
        self,
        flow_id: str,
        lp_url: str,
        ac: dict[str, str],
        device_id: str,
        timeout_sec: int,
        cancel_ev: threading.Event,
        relogin_account_id: str | None,
    ) -> None:
        deadline = time.time() + timeout_sec + 10
        while not cancel_ev.is_set() and time.time() < deadline:
            try:
                st, headers, body = self._http_fn(
                    lp_url,
                    headers={"Cookie": format_cookie_header(ac)},
                    timeout=35.0,
                )
            except (TimeoutError, urllib.error.URLError) as exc:
                if "timed out" in str(exc).lower() or isinstance(exc, TimeoutError):
                    continue
                self._set_state(flow_id, "error", error="轮询小米扫码状态时网络异常")
                return
            except OSError:
                self._set_state(flow_id, "error", error="轮询小米扫码状态时连接中断")
                return

            if cancel_ev.is_set():
                return
            ac.update(parse_set_cookie_pairs(headers))
            if st != 200:
                cancel_ev.wait(self._poll_interval_sec)
                continue
            try:
                payload = json.loads(strip_xiaomi_prefix(body))
            except json.JSONDecodeError:
                self._set_state(flow_id, "error", error="扫码确认接口返回了无法解析的响应")
                return

            if payload.get("notificationUrl"):
                self._set_state(flow_id, "error", error="该账号触发了额外安全验证，请改用「账号密码」或「导入 cURL」方式登录")
                return
            code = payload.get("code")
            if code == 70016:
                continue
            if code == 70002:
                self._set_state(flow_id, "scanned")
                cancel_ev.wait(self._poll_interval_sec)
                continue
            if code == 70008:
                self._set_state(flow_id, "expired", error="二维码已过期，请重新获取")
                return
            if payload.get("userId") and (payload.get("passToken") or payload.get("location")):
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
                self._set_state(flow_id, "error", error=f"扫码登录未完成（code={code}）")
                return
            cancel_ev.wait(self._poll_interval_sec)

        if cancel_ev.is_set():
            self._set_state(flow_id, "cancelled")
        else:
            self._set_state(flow_id, "expired", error="二维码已超时，请重新获取")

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
    ) -> None:
        self._on_completed = on_completed
        self._http_fn = http_fn
        self._allow_url_fn = allow_url_fn
        self._account_base = account_base.rstrip("/")
        self._lock = threading.Lock()
        self._flows: dict[str, dict[str, Any]] = {}

    def _prune_locked(self) -> None:
        now = time.time()
        for fid in [k for k, v in self._flows.items() if (now - v["updatedAt"]) > 600]:
            self._flows.pop(fid, None)
        while len(self._flows) >= MAX_CONCURRENT_FLOWS:
            oldest = min(self._flows.items(), key=lambda kv: kv[1]["updatedAt"])[0]
            self._flows.pop(oldest, None)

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
        if not user or not pw:
            raise MiCloudError("LOGIN_INVALID_INPUT", "请输入小米账号和密码", 400)

        with self._lock:
            self._prune_locked()
            flow = self._flows.get(flow_id) if flow_id else None

        if flow is not None:
            ac = dict(flow["ac"])
            sp = dict(flow["sp"])
            dev_id = str(flow["deviceId"])
            relogin_id = flow.get("reloginAccountId")
            cur_flow_id = str(flow["flowId"])
        else:
            dev_id = device_id or f"wb_{uuid.uuid4()}"
            ac = {"deviceId": dev_id, "sdkVersion": "4.2.29"}
            relogin_id = relogin_account_id
            cur_flow_id = uuid.uuid4().hex
            try:
                st, h, b = self._http_fn(
                    f"{self._account_base}/pass/serviceLogin?_json=true&sid=i.mi.com&_locale=zh_CN",
                    headers={"Cookie": format_cookie_header(ac)},
                    timeout=20.0,
                )
            except (OSError, urllib.error.URLError, TimeoutError) as exc:
                raise MiCloudError("NETWORK_ERROR", f"连接小米登录服务失败：{type(exc).__name__}", 502) from exc
            ac.update(parse_set_cookie_pairs(h))
            sp = json.loads(strip_xiaomi_prefix(b))
            if st != 200 or not sp.get("_sign"):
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
            _, h2, b2 = self._http_fn(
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

        ac.update(parse_set_cookie_pairs(h2))
        res = json.loads(strip_xiaomi_prefix(b2))

        if res.get("captchaUrl"):
            raw_cap = str(res["captchaUrl"])
            cap_url = raw_cap if raw_cap.startswith("http") else f"{self._account_base}{raw_cap}"
            cap_data_url = _fetch_image_data_url(
                cap_url,
                ac,
                http_fn=self._http_fn,
                allow_url_fn=self._allow_url_fn,
                update_cookies=True,
            )
            with self._lock:
                self._flows[cur_flow_id] = {
                    "flowId": cur_flow_id,
                    "ac": ac,
                    "sp": sp,
                    "deviceId": dev_id,
                    "reloginAccountId": relogin_id,
                    "updatedAt": time.time(),
                }
            return {
                "status": "captcha_required",
                "flowId": cur_flow_id,
                "captchaDataUrl": cap_data_url,
            }

        if res.get("notificationUrl"):
            notif_url = str(res["notificationUrl"])
            id_list_url = notif_url.replace("/fe/service/identity/authStart", "/identity/list")
            if id_list_url.startswith("/"):
                id_list_url = f"{self._account_base}{id_list_url}"
            if not self._allow_url_fn(id_list_url):
                raise MiCloudError("UNTRUSTED_ENDPOINT", "二次验证地址不在小米官方域名白名单内", 502)
            _, hl, bl = self._http_fn(id_list_url, headers={"Cookie": format_cookie_header(ac)}, timeout=20.0)
            ac.update(parse_set_cookie_pairs(hl))
            jl = json.loads(strip_xiaomi_prefix(bl))
            flag = jl.get("flag")
            if flag not in (4, 8):
                opts = jl.get("options") or []
                if 4 in opts:
                    flag = 4
                elif 8 in opts:
                    flag = 8
            if flag not in (4, 8):
                raise MiCloudError("LOGIN_2FA_UNSUPPORTED", "该账号要求不支持的验证方式，请改用扫码登录", 400)

            key = "Phone" if flag == 4 else "Email"
            _, hv, bv = self._http_fn(
                f"{self._account_base}/identity/auth/verify{key}?_flag={flag}&_json=true",
                headers={"Cookie": format_cookie_header(ac)},
                timeout=20.0,
            )
            ac.update(parse_set_cookie_pairs(hv))
            jv = json.loads(strip_xiaomi_prefix(bv))
            masked = str(jv.get("maskedPhone") or jv.get("maskedEmail") or ("手机" if flag == 4 else "邮箱"))

            _, hs, bs = self._http_fn(
                f"{self._account_base}/identity/auth/send{key}Ticket",
                method="POST",
                headers={
                    "Cookie": format_cookie_header(ac),
                    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                },
                data=urllib.parse.urlencode({"retry": "0", "icode": "", "_json": "true"}).encode("utf-8"),
                timeout=20.0,
            )
            ac.update(parse_set_cookie_pairs(hs))
            js = json.loads(strip_xiaomi_prefix(bs))
            if js.get("code") not in (0, None):
                raise MiCloudError("LOGIN_2FA_SEND_FAILED", f"发送二次验证码失败（code={js.get('code')}），请改用扫码登录", 502)

            with self._lock:
                self._flows[cur_flow_id] = {
                    "flowId": cur_flow_id,
                    "ac": ac,
                    "sp": sp,
                    "deviceId": dev_id,
                    "reloginAccountId": relogin_id,
                    "twofaKey": key,
                    "twofaFlag": flag,
                    "updatedAt": time.time(),
                }
            return {
                "status": "twofa_required",
                "flowId": cur_flow_id,
                "channel": "phone" if flag == 4 else "email",
                "maskedTarget": masked,
            }

        if res.get("code") != 0:
            desc = str(res.get("desc") or "账号或密码错误")
            raise MiCloudError("LOGIN_FAILED", f"登录失败：{desc}", 401)

        with self._lock:
            self._flows.pop(cur_flow_id, None)
        return self._finish_login(res, ac, {}, dev_id, relogin_id)

    def verify_2fa(self, flow_id: str, code: str) -> dict[str, Any]:
        ticket = str(code or "").strip()
        if not ticket:
            raise MiCloudError("LOGIN_INVALID_CODE", "请输入二次验证码", 400)
        with self._lock:
            flow = self._flows.get(flow_id)
        if not flow or not flow.get("twofaKey"):
            raise MiCloudError("LOGIN_FLOW_NOT_FOUND", "二次验证会话不存在或已过期，请重新登录", 404)

        ac = dict(flow["ac"])
        cc: dict[str, str] = {}
        key = str(flow["twofaKey"])
        flag = int(flow["twofaFlag"])
        verified = False
        for trust_val in ("true", "false"):
            ver_url = (
                f"{self._account_base}/identity/auth/verify{key}?_flag={flag}"
                f"&ticket={urllib.parse.quote(ticket, safe='')}&_json=true&trust={trust_val}"
            )
            _, hv, bv = self._http_fn(
                ver_url,
                method="POST",
                headers={
                    "Cookie": format_cookie_header(ac),
                    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                },
                data=urllib.parse.urlencode(
                    {"_flag": str(flag), "ticket": ticket, "trust": trust_val, "_json": "true"}
                ).encode("utf-8"),
                timeout=20.0,
            )
            ac.update(parse_set_cookie_pairs(hv))
            jv = json.loads(strip_xiaomi_prefix(bv))
            if jv.get("code") == 0:
                if jv.get("location"):
                    follow_redirects_collecting_cookies(
                        str(jv["location"]),
                        account_cookies=ac,
                        cloud_cookies=cc,
                        http_fn=self._http_fn,
                        allow_url_fn=self._allow_url_fn,
                    )
                verified = True
                break
        if not verified:
            raise MiCloudError("LOGIN_2FA_WRONG", "二次验证码错误或已过期", 400)

        res: dict[str, Any] = {}
        if not ac.get("passToken") and not cc.get("serviceToken"):
            _, hr, br = self._http_fn(
                f"{self._account_base}/pass/serviceLogin?_json=true&sid=i.mi.com&_locale=zh_CN",
                headers={"Cookie": format_cookie_header(ac)},
                timeout=20.0,
            )
            ac.update(parse_set_cookie_pairs(hr))
            res = json.loads(strip_xiaomi_prefix(br))

        with self._lock:
            self._flows.pop(flow_id, None)
        return self._finish_login(res, ac, cc, str(flow["deviceId"]), flow.get("reloginAccountId"))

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
        if not user_id or (not pass_token and not cc.get("serviceToken")):
            raise MiCloudError("LOGIN_INCOMPLETE", "登录未返回有效凭据，请重试", 502)
        clean_ac: dict[str, str] = {"deviceId": device_id, "userId": user_id}
        if c_user_id:
            clean_ac["cUserId"] = c_user_id
        if pass_token and pass_token.upper() != "EXPIRED":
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

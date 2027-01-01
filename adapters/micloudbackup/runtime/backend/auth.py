"""Xiaomi Cloud Backup (i.mi.com) auth client, cold renewal, and configured login managers."""

from __future__ import annotations

import http.client
import json
import logging
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any
from collections.abc import Callable

from hub.services.xiaomi_auth import (
    ACCOUNT_BASE,
    DEFAULT_UA,
    MAX_CONCURRENT_FLOWS as MAX_CONCURRENT_FLOWS,
    MAX_REDIRECTS,
    PASSWORD_FLOW_TTL_SEC as PASSWORD_FLOW_TTL_SEC,
    PasswordLoginManager as _SharedPasswordLoginManager,
    QrLoginManager as _SharedQrLoginManager,
    XiaomiAuthError,
    _format_network_exc,
    _millis,
    _NoRedirectHandler,
    default_http_request,
    find_expired_set_cookies as find_expired_set_cookies,
    follow_redirects_collecting_cookies,
    format_cookie_header,
    is_allowed_xiaomi_https_url,
    is_non_public_ip_literal as _is_ip_non_public,
    is_retryable_login_http,
    log_login_stage,
    mask_user_id as mask_user_id,
    minimal_account_cookies,
    parse_curl_or_manual_credentials as _shared_parse_curl_or_manual_credentials,
    parse_set_cookie_pairs,
)

MiCloudError = XiaomiAuthError

DEFAULT_ORIGIN = "https://i.mi.com"
_PC_SILENT_LOGIN_CALLBACK_QUERY = (
    "callback=https%3A%2F%2Fi.mi.com%2Fsts%3Fsign%3DFFBBANTmX8sZr7uMrJWjMRfR0TU%253D"
    "%26followup%3Dhttps%253A%252F%252Fi.mi.com%252FsilentLogin"
)
PC_SILENT_LOGIN_URL = (
    "https://account.xiaomi.com/pass/serviceLogin"
    "?callback=https%3A%2F%2Fi.mi.com%2Fsts%3Fsign%3DFFBBANTmX8sZr7uMrJWjMRfR0TU%253D"
    "%26followup%3Dhttps%253A%252F%252Fi.mi.com%252FsilentLogin"
    "&sid=i.mi.com&_bal=true&checkSafePhone=false&_snsNone=true&_showQr=false&_locale=zh_CN"
)
RENEW_COOLDOWN_SEC = 60.0


def renewal_succeeded(result: dict[str, Any]) -> bool:
    if result.get("kind") == "network_error":
        raise MiCloudError("NETWORK_ERROR", "小米登录服务暂时不可用，请稍后重试", 502)
    return bool(result.get("ok"))


def parse_curl_or_manual_credentials(payload: dict[str, Any]) -> dict[str, Any]:
    """Parse DevTools cURL text or manual credentials for i.mi.com backup accounts."""
    return _shared_parse_curl_or_manual_credentials(
        payload,
        require_pass_token=False,
        default_origin=DEFAULT_ORIGIN,
    )


def unwrap_api_payload(payload: dict[str, Any]) -> tuple[int | None, dict[str, Any]]:
    """Extract numeric status code (rejecting booleans) and data dict from a MiCloud API response."""
    raw_code = payload.get("code")
    if isinstance(raw_code, str) and raw_code.lstrip("-").isdigit():
        code: int | None = int(raw_code)
    elif isinstance(raw_code, int) and not isinstance(raw_code, bool):
        code = raw_code
    else:
        code = None
    data = payload.get("data")
    if isinstance(data, dict):
        return code, data
    if "code" not in payload:
        return code, payload
    return code, {}


class QrLoginManager(_SharedQrLoginManager):
    """MiCloudBackup-configured QR login manager targeting i.mi.com."""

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
        super().__init__(
            sid="i.mi.com",
            on_completed=on_completed,
            http_fn=http_fn,
            allow_url_fn=allow_url_fn,
            account_base=account_base,
            poll_interval_sec=poll_interval_sec,
            logger=logger,
            default_origin=DEFAULT_ORIGIN,
            allow_link_only=False,
            qr_size=480,
            thread_prefix="mcb-qr",
        )


class PasswordLoginManager(_SharedPasswordLoginManager):
    """MiCloudBackup-configured password + captcha + 2FA login manager targeting i.mi.com."""

    def __init__(
        self,
        *,
        on_completed: Callable[[dict[str, Any], str | None], dict[str, Any]],
        http_fn: Callable[..., tuple[int, Any, bytes]] = default_http_request,
        allow_url_fn: Callable[[str], bool] = is_allowed_xiaomi_https_url,
        account_base: str = ACCOUNT_BASE,
        logger: logging.Logger | None = None,
    ) -> None:
        super().__init__(
            sid="i.mi.com",
            on_completed=on_completed,
            http_fn=http_fn,
            allow_url_fn=allow_url_fn,
            account_base=account_base,
            logger=logger,
            default_origin=DEFAULT_ORIGIN,
            service_login_query=_PC_SILENT_LOGIN_CALLBACK_QUERY,
            require_pass_token=False,
            thread_prefix="mcb-2fa",
        )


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
            fail_reason = "renew_failed"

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
                    redirect_diag: dict[str, Any] = {}
                    if mode == "pc_silent" and old_trust:
                        new_cc["trust_device_auth_token"] = old_trust
                    renew_http, _final_url, hops = follow_redirects_collecting_cookies(
                        start_url,
                        account_cookies=new_ac,
                        cloud_cookies=new_cc,
                        http_fn=self._http_fn,
                        allow_url_fn=self._allow_xiaomi_url,
                        timeout=25.0,
                        diagnostics=redirect_diag,
                    )
                    have_cloud = bool(new_cc.get("serviceToken"))
                    renew_ok = 200 <= renew_http < 300 and have_cloud
                    if not renew_ok:
                        final_path = str(redirect_diag.get("finalPath") or "")
                        if "/identity/" in final_path:
                            fail_reason = "twofa_required"
                        elif redirect_diag.get("passTokenExpired"):
                            fail_reason = "pass_token_expired"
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
            return {"ok": False, "kind": self._last_renew_fail_kind, "reason": fail_reason}

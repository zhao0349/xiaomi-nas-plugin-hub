"""Zero-trust HTTP request handler mixin and base class for first-party plugins."""

from __future__ import annotations

import hashlib
import hmac
import importlib
import json
import logging
import os
import re
import secrets
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from typing import Any
from urllib.parse import unquote, urlparse


def _get_log_utils() -> Any:
    try:
        return importlib.import_module("hub.log_utils")
    except ImportError:  # pragma: no cover - optional when isolated
        return None


def _get_http_delivery() -> Any:
    return importlib.import_module("hub.http_delivery")

from .http_server import ZeroTrustPluginHTTPServer, is_authorized_admin_dn
from .security_io import (
    DEFAULT_CSP,
    SecurityBoundaryError,
    account_in_admin_users,
    extract_cookie_value,
    read_stream_with_deadline,
    validate_http_header_part,
)


ORIGIN_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*$")


def check_mutation_origin_headers(
    origin_vals: list[str],
    host_vals: list[str],
    sec_site: str,
    *,
    allow_app_host_origin: bool = False,
) -> bool:
    """Validate Origin/Host/Sec-Fetch-Site headers on mutating HTTP requests.

    On `lan_direct` / `lan_panel` (`allow_app_host_origin=False`), enforces strict
    same-origin web browser semantics. On `app_proxy` (`allow_app_host_origin=True`),
    additionally permits native desktop/mobile container host origins (empty, `null`,
    or non-http(s) scheme such as `file://`) while still rejecting third-party
    `http://` or `https://` web origins.
    """
    if len(origin_vals) > 1 or len(host_vals) > 1:
        return False
    raw_origin = origin_vals[0] if origin_vals else ""
    raw_host = host_vals[0] if host_vals else ""
    if any(
        ord(ch) < 32 or ord(ch) == 127
        for val in (raw_origin, raw_host, sec_site)
        for ch in val
    ):
        return False
    origin = raw_origin.strip()
    host = raw_host.strip()
    sec = sec_site.strip().lower()

    if not allow_app_host_origin:
        if sec and sec not in ("same-origin", "none"):
            return False
        if origin:
            if origin.lower() == "null":
                return False
            try:
                parsed_origin = urlparse(origin)
            except ValueError:
                return False
            if parsed_origin.scheme.lower() not in ("http", "https") or not parsed_origin.netloc:
                return False
            if not host or parsed_origin.netloc.lower() != host.lower():
                return False
        return True

    if origin and origin.lower() != "null":
        try:
            parsed_origin = urlparse(origin)
        except ValueError:
            return False
        scheme = (parsed_origin.scheme or "").lower()
        if scheme in ("http", "https"):
            if sec and sec not in ("same-origin", "none"):
                return False
            if not parsed_origin.netloc or not host or parsed_origin.netloc.lower() != host.lower():
                return False
            return True
        if not ORIGIN_SCHEME_RE.fullmatch(scheme) or not origin.lower().startswith(f"{scheme}://"):
            return False
        return (not sec) or (sec in ("same-origin", "none", "cross-site"))

    return (not sec) or (sec in ("same-origin", "none", "cross-site"))


class ZeroTrustHttpHandlerMixin:
    """Shared HTTP transport and zero-trust request validation helpers for Hub and plugin handlers."""

    def address_string(self) -> str:
        addr = getattr(self, "client_address", None)
        if isinstance(addr, tuple) and addr:
            return str(addr[0])
        return "unix"

    def log_message(self, format_str: str, *args: Any) -> None:
        return

    def _logger(self) -> logging.Logger | None:
        return getattr(getattr(self, "server", None), "logger", None)

    def _send_json(
        self,
        status: int,
        payload: dict[str, Any],
        extra_headers: dict[str, str] | None = None,
        *,
        _skip_error_log: bool = False,
    ) -> None:
        log_mod = _get_log_utils() if (not _skip_error_log and int(status) >= 400 and isinstance(payload, dict)) else None
        if log_mod is not None:
            log_mod.log_event(
                self._logger(),
                logging.ERROR if int(status) >= 500 else logging.WARNING,
                "http_api_error",
                method=getattr(self, "command", "UNKNOWN"),
                path=log_mod.sanitize_route_path(getattr(self, "path", "/")),
                status=int(status),
                error_code=payload.get("errorCode"),
            )
        body = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8", extra_headers)  # type: ignore[attr-defined]

    def _header_values(self, name: str) -> list[str]:
        hdrs = self.headers  # type: ignore[attr-defined]
        if hasattr(hdrs, "get_all"):
            return [str(v) for v in (hdrs.get_all(name) or [])]
        val = hdrs.get(name)
        if val is None:
            lower = name.lower()
            for k, v in hdrs.items():
                if str(k).lower() == lower:
                    return [str(v)]
            return []
        return [str(val)]

    def _drain_small_request_body(self, max_bytes: int = 65536) -> None:
        try:
            if self._header_values("Transfer-Encoding"):
                self.close_connection = True
                return
            cl_values = self._header_values("Content-Length")
            if len(cl_values) > 1:
                self.close_connection = True
                return
            if not cl_values:
                return
            raw_cl = cl_values[0].strip()
            if not raw_cl or not raw_cl.isascii() or not raw_cl.isdigit():
                self.close_connection = True
                return
            length = int(raw_cl)
            if length == 0:
                return
            if length > max_bytes:
                self.close_connection = True
                return
            drained = read_stream_with_deadline(
                self.rfile,  # type: ignore[attr-defined]
                getattr(self, "connection", None),
                length,
                timeout_sec=0.5,
            )
            if len(drained) != length:
                self.close_connection = True
        except Exception:
            self.close_connection = True

    def _sign_text(self, text: str) -> str:
        srv: Any = self.server  # type: ignore[attr-defined]
        return hmac.new(srv.secret_key, text.encode("ascii"), hashlib.sha256).hexdigest()

    def _has_valid_proxy_token(self) -> bool:
        srv: Any = self.server  # type: ignore[attr-defined]
        if not srv.trusted_proxy:
            return False
        if not srv.proxy_token:
            return False
        native_vals = self._header_values("X-Xiaomi-Proxy-Token")
        if len(native_vals) != 1:
            return False
        provided = native_vals[0].strip()
        return bool(provided) and secrets.compare_digest(
            provided.encode("utf-8"),
            str(srv.proxy_token).encode("utf-8"),
        )

    def _has_valid_mtls_headers(self) -> bool:
        verify_hdr = (self.headers.get("X-Xiaomi-Client-Verify") or "").strip()  # type: ignore[attr-defined]
        dn_hdr = (self.headers.get("X-Xiaomi-Client-DN") or "").strip()  # type: ignore[attr-defined]
        if verify_hdr.upper() != "SUCCESS" or not dn_hdr:
            return False
        srv: Any = self.server  # type: ignore[attr-defined]
        return is_authorized_admin_dn(dn_hdr, srv.user_id, srv.admin_users)

    def _has_mtls_attempt_headers(self) -> bool:
        raw_verify = self.headers.get("X-Xiaomi-Client-Verify")  # type: ignore[attr-defined]
        verify_val = (raw_verify or "").strip().upper()
        raw_dn = self.headers.get("X-Xiaomi-Client-DN")  # type: ignore[attr-defined]
        return (raw_verify is not None and verify_val not in ("", "NONE")) or (raw_dn is not None)

    def _is_trusted_client(self) -> bool:
        if not self._is_matching_route_user():  # type: ignore[attr-defined]
            return False
        srv: Any = self.server  # type: ignore[attr-defined]
        if getattr(srv, "dev", False):
            return True
        if not srv.trusted_proxy:
            return False
        role_hdr = (self.headers.get("X-Xiaomi-Client-Role") or "").strip().lower()  # type: ignore[attr-defined]
        if role_hdr and role_hdr not in {"admin", "owner", "root"}:
            return False
        raw_account = self.headers.get("X-Xiaomi-Authenticated-User")  # type: ignore[attr-defined]
        has_mtls_hdrs = self._has_mtls_attempt_headers()
        if raw_account is not None:
            if not self._has_valid_cgi_proxy_token():  # type: ignore[attr-defined]
                return False
            account = raw_account.strip()
            if not account or not account_in_admin_users(account, srv.admin_users):
                return False
            if has_mtls_hdrs:
                return self._has_valid_mtls_headers()
            return True
        if not self._is_trusted_proxy():  # type: ignore[attr-defined]
            return False
        if self.headers.get("X-Xiaomi-LAN-Proxy-Token") is not None:  # type: ignore[attr-defined]
            return False
        if self.headers.get("X-Xiaomi-Proxy-Token") is not None and not self._has_valid_proxy_token():  # type: ignore[attr-defined]
            return False
        return self._has_valid_mtls_headers()

    def _has_conflicting_client_identity(self) -> bool:
        if not self._is_matching_route_user():  # type: ignore[attr-defined]
            return True
        srv: Any = getattr(self, "server", None)
        if getattr(srv, "dev", False):
            return False
        has_proxy_hdr = (
            self.headers.get("X-Xiaomi-Proxy-Token") is not None  # type: ignore[attr-defined]
            or self.headers.get("X-Xiaomi-LAN-Proxy-Token") is not None  # type: ignore[attr-defined]
        )
        has_account_hdr = self.headers.get("X-Xiaomi-Authenticated-User") is not None  # type: ignore[attr-defined]
        has_role_hdr = self.headers.get("X-Xiaomi-Client-Role") is not None  # type: ignore[attr-defined]
        has_mtls_hdrs = self._has_mtls_attempt_headers()
        if not self._is_trusted_proxy():  # type: ignore[attr-defined]
            return has_proxy_hdr or has_account_hdr or has_role_hdr or has_mtls_hdrs
        if has_proxy_hdr or has_account_hdr or has_role_hdr or has_mtls_hdrs:
            return not self._is_trusted_client()
        return False

    def _check_same_origin_mutation_headers(self) -> bool:
        srv = getattr(self, "server", None)
        return check_mutation_origin_headers(
            self._header_values("Origin"),
            self._header_values("Host"),
            self.headers.get("Sec-Fetch-Site", ""),  # type: ignore[attr-defined]
            allow_app_host_origin=(
                srv is not None and self._current_entrypoint_channel() == "app_proxy"  # type: ignore[attr-defined]
            ),
        )

    _check_same_origin_headers = _check_same_origin_mutation_headers

    def _effective_client_ip(self) -> str:
        srv = getattr(self, "server", None)
        if (
            srv is not None
            and not getattr(srv, "dev", False)
            and self._is_trusted_proxy()  # type: ignore[attr-defined]
            and not self._has_conflicting_client_identity()
        ):
            forwarded = self.headers.get("X-Real-IP", "").strip()  # type: ignore[attr-defined]
            if forwarded:
                return forwarded
        return self.address_string()


class ZeroTrustPluginRequestHandler(ZeroTrustHttpHandlerMixin, BaseHTTPRequestHandler):
    """Base HTTP handler enforcing single-owner auth, CSRF, schema checks, and error sanitization."""

    server_version = "XiaomiNASFirstPartyPlugin/1.0"
    max_json_body_bytes = 16384

    @property
    def zt_server(self) -> ZeroTrustPluginHTTPServer:
        return self.server  # type: ignore[return-value]

    def parse_route(self) -> tuple[str, str, str | None]:
        try:
            parsed = urlparse(self.path).path or "/"
        except ValueError:
            return "", "/", None
        m = self.zt_server._route_re.match(parsed)
        if not m:
            return "", parsed, None
        return m.group("prefix"), m.group("subpath") or "/", m.group("user")

    def _content_security_policy(self, content_type: str) -> str:
        return DEFAULT_CSP

    def _send_bytes(
        self,
        status: int,
        payload: bytes,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
        *,
        precompressed_gzip: bytes | None = None,
    ) -> None:
        safe_content_type = validate_http_header_part(content_type, label="Content-Type")
        hd = _get_http_delivery()
        body_bytes, effective_extra = hd.negotiate_payload_delivery(
            int(status),
            payload,
            safe_content_type,
            extra_headers,
            hd.handler_header_values(self, "Accept-Encoding"),
            precompressed_gzip=precompressed_gzip,
        )
        safe_extra = [
            (
                validate_http_header_part(k, label="header name"),
                validate_http_header_part(v, label="header value"),
            )
            for k, v in effective_extra.items()
        ]
        has_cache_control = any(k.lower() == "cache-control" for k, _ in safe_extra)
        status_int = int(status)
        bodyless_status = status_int in (204, 304)
        is_head = getattr(self, "command", "GET") == "HEAD"
        self.send_response(status)
        self.send_header("Content-Type", safe_content_type)
        if not bodyless_status:
            self.send_header("Content-Length", str(len(body_bytes)))
        if not has_cache_control:
            self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Content-Security-Policy", self._content_security_policy(safe_content_type))
        for k, v in safe_extra:
            if k.lower() == "access-control-allow-origin" and v.strip() == "*":
                raise RuntimeError("Wildcard Access-Control-Allow-Origin is prohibited")
            self.send_header(k, v)
        try:
            self.end_headers()
            if not bodyless_status and not is_head:
                self.wfile.write(body_bytes)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True

    def _current_entrypoint_channel(self) -> str:
        if self.zt_server.dev:
            return "dev"
        if (
            self.headers.get("X-Xiaomi-Authenticated-User") is not None
            and self.headers.get("X-Xiaomi-LAN-Proxy-Token") is not None
            and self._has_valid_cgi_proxy_token()
        ):
            return "lan_panel"
        return "app_proxy" if self._is_trusted_proxy() else "lan_direct"

    def _issue_session(self) -> tuple[str, str]:
        expires = int(time.time()) + self.zt_server.session_ttl_sec
        channel = self._current_entrypoint_channel()
        rev_epoch = self.zt_server.revocations.epoch
        body = f"{expires}.{self.zt_server.user_id}.{channel}.{rev_epoch}.{secrets.token_urlsafe(24)}"
        token = f"{body}.{self._sign_text(body)}"
        csrf = self._sign_text(f"csrf:{token}")
        return token, csrf

    def _extract_session_token(self) -> str | None:
        hdr = self.headers.get(self.zt_server.session_header_name, "").strip()
        if hdr:
            return hdr
        return extract_cookie_value(self.headers.get("Cookie", ""), self.zt_server.cookie_name)

    def _is_matching_route_user(self) -> bool:
        _, _, route_user = self.parse_route()
        if route_user is not None and route_user not in {
            self.zt_server.user_id,
            self.zt_server.uid_num,
        }:
            return False
        return account_in_admin_users(self.zt_server.user_id, self.zt_server.admin_users)

    def _has_valid_cgi_proxy_token(self) -> bool:
        if not self.zt_server.trusted_proxy:
            return False
        expected = self.zt_server.cgi_proxy_token or self.zt_server.proxy_token
        if not expected:
            return False
        native_vals = self._header_values("X-Xiaomi-Proxy-Token")
        lan_vals = self._header_values("X-Xiaomi-LAN-Proxy-Token")
        if len(native_vals) > 1 or len(lan_vals) > 1:
            return False
        if native_vals and lan_vals:
            return False
        provided = ((native_vals[0] if native_vals else "") or (lan_vals[0] if lan_vals else "")).strip()
        return bool(provided) and secrets.compare_digest(
            provided.encode("utf-8"),
            str(expected).encode("utf-8"),
        )

    def _is_trusted_proxy(self) -> bool:
        if not self.zt_server.trusted_proxy:
            return False
        if self.headers.get("X-Xiaomi-Authenticated-User") is not None:
            return self._has_valid_cgi_proxy_token()
        if self.headers.get("X-Xiaomi-LAN-Proxy-Token") is not None:
            return False
        if self.zt_server.proxy_token:
            return self._has_valid_proxy_token()
        return True

    def _verify_session(self) -> dict[str, Any] | None:
        if self.zt_server.health_only or not self._is_matching_route_user():
            return None
        token = self._extract_session_token()
        if not token or len(token) > 320 or not token.isascii():
            return None
        if self.zt_server.revocations.is_revoked(token):
            return None
        try:
            body, sig = token.rsplit(".", 1)
            parts = body.split(".")
            if len(parts) != 5:
                return None
            expires_str, token_user, channel, epoch_str, _nonce = parts
            expires = int(expires_str)
            token_epoch = int(epoch_str)
        except (ValueError, TypeError):
            return None
        if token_user != self.zt_server.user_id:
            return None
        if expires < int(time.time()):
            return None
        if not secrets.compare_digest(self._sign_text(body).encode("utf-8"), sig.encode("utf-8")):
            return None
        if channel != self._current_entrypoint_channel():
            return None
        if token_epoch != self.zt_server.revocations.epoch:
            return None
        return {
            "token": token,
            "csrf": self._sign_text(f"csrf:{token}"),
            "expires": expires,
            "channel": channel,
        }

    def _require_auth(
        self,
        *,
        mutate: bool = False,
    ) -> dict[str, Any] | None:
        if self.zt_server.health_only:
            if mutate:
                self._drain_small_request_body()
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "errorCode": "HEALTH_PORT_ISOLATED", "error": "探活监听端口不提供管理或业务接口"},
            )
            return None
        if self._has_conflicting_client_identity():
            if mutate:
                self._drain_small_request_body()
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "errorCode": "IDENTITY_FORBIDDEN", "error": "当前账号无此插件管理权限"},
            )
            return None
        sess = self._verify_session()
        if sess is None:
            # Allow seamless baseline session bootstrap on trusted proxy read-only calls if index wasn't hit first,
            # EXCEPT mutations which always require an explicit session + X-CSRF-Token.
            if not mutate and self._is_trusted_client():
                tok, csrf = self._issue_session()
                sess = {"token": tok, "csrf": csrf, "bootstrapped": True}
            else:
                if mutate:
                    self._drain_small_request_body()
                self._send_json(
                    HTTPStatus.UNAUTHORIZED,
                    {"ok": False, "errorCode": "UNAUTHORIZED", "error": "未授权访问，请从受信任入口重新打开插件"},
                )
                return None

        if mutate:
            if not self._check_same_origin_mutation_headers():
                self._drain_small_request_body()
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"ok": False, "errorCode": "CROSS_ORIGIN_DENIED", "error": "拒绝跨源状态变更请求"},
                )
                return None
            provided_csrf = self.headers.get("X-CSRF-Token", "").strip()
            if not provided_csrf or not secrets.compare_digest(
                str(sess["csrf"]).encode("utf-8"),
                provided_csrf.encode("utf-8"),
            ):
                self._drain_small_request_body()
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"ok": False, "errorCode": "INVALID_CSRF_TOKEN", "error": "安全令牌已失效，请刷新页面后重试"},
                )
                return None

        self.zt_server.record_user_activity()
        return sess

    def _read_exact_body(self, length: int, *, timeout_sec: float = 5.0) -> bytes:
        try:
            raw = read_stream_with_deadline(
                self.rfile,
                getattr(self, "connection", None),
                length,
                timeout_sec=timeout_sec,
            )
        except (OSError, TimeoutError) as exc:
            self.close_connection = True
            raise SecurityBoundaryError(
                "INCOMPLETE_REQUEST_BODY",
                "读取请求体超时或连接中断",
                int(HTTPStatus.BAD_REQUEST),
            ) from exc
        if len(raw) != length:
            self.close_connection = True
            raise SecurityBoundaryError(
                "INCOMPLETE_REQUEST_BODY",
                "请求体内容不完整",
                int(HTTPStatus.BAD_REQUEST),
            )
        return raw

    def _read_json_object(self, *, max_bytes: int | None = None, allowed_keys: set[str] | None = None) -> dict[str, Any]:
        limit = self.max_json_body_bytes if max_bytes is None else max_bytes
        if self._header_values("Transfer-Encoding"):
            self.close_connection = True
            raise SecurityBoundaryError(
                "INVALID_CONTENT_LENGTH",
                "不支持分块传输请求体",
                int(HTTPStatus.BAD_REQUEST),
            )
        cl_values = self._header_values("Content-Length")
        if len(cl_values) > 1:
            self.close_connection = True
            raise SecurityBoundaryError(
                "INVALID_CONTENT_LENGTH",
                "请求长度头重复",
                int(HTTPStatus.BAD_REQUEST),
            )
        raw_cl = cl_values[0].strip() if cl_values else "0"
        if not raw_cl or not raw_cl.isascii() or not raw_cl.isdigit():
            self.close_connection = True
            raise SecurityBoundaryError(
                "INVALID_CONTENT_LENGTH",
                "请求长度头格式无效",
                int(HTTPStatus.BAD_REQUEST),
            )
        length = int(raw_cl)
        if length <= 0 or length > limit:
            if length > 0:
                self._drain_small_request_body(max_bytes=65536)
            self.close_connection = True
            raise SecurityBoundaryError(
                "PAYLOAD_OUT_OF_BOUNDS",
                f"请求体大小必须介于 1 到 {limit} 字节之间",
                int(HTTPStatus.BAD_REQUEST),
            )
        raw = self._read_exact_body(length, timeout_sec=15.0 if limit > 65536 else 5.0)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
            raise SecurityBoundaryError(
                "INVALID_JSON",
                "请求体不是有效的 UTF-8 JSON",
                int(HTTPStatus.BAD_REQUEST),
            ) from exc
        if not isinstance(parsed, dict):
            raise SecurityBoundaryError(
                "INVALID_JSON_SCHEMA",
                "JSON 请求体必须为对象",
                int(HTTPStatus.BAD_REQUEST),
            )
        if allowed_keys is not None:
            unexpected = set(parsed.keys()) - allowed_keys
            if unexpected:
                raise SecurityBoundaryError(
                    "UNEXPECTED_FIELDS",
                    f"请求包含未授权字段: {', '.join(sorted(unexpected))}",
                    int(HTTPStatus.BAD_REQUEST),
                )
        return parsed

    def _serve_ui_index_or_static(self, base_prefix: str, sub_path: str) -> None:
        ui_dir = self.zt_server.ui_dir
        if ui_dir is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return
        if sub_path in ("/", "/index.html"):
            if self._has_conflicting_client_identity():
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "当前账号无此插件管理权限"})
                return
            sess = self._verify_session()
            new_token: str | None = None
            if sess is None and self._is_trusted_client():
                new_token, csrf = self._issue_session()
                sess = {"token": new_token, "csrf": csrf}
            if sess is None:
                self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "请从已授权入口打开插件"})
                return
            idx_file = ui_dir / "index.html"
            if not idx_file.is_file():
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "UI index not found"})
                return
            html = idx_file.read_text(encoding="utf-8")
            html = html.replace("__CSRF_TOKEN__", str(sess["csrf"])).replace(
                "__SESSION_TOKEN__", str(sess["token"])
            )
            if not self._has_valid_cgi_proxy_token():
                html = html.replace("__COMMUNITY_BASE_PATH__", base_prefix)
                html = html.replace("__PLUGIN_MARKET_PATH__", f"/plugin/{self.zt_server.uid_num}/pluginhub/")
            headers: dict[str, str] = {}
            if new_token:
                cookie_path = (base_prefix + "/") if base_prefix else "/"
                secure_flag = "" if self.zt_server.dev else "; Secure"
                headers["Set-Cookie"] = (
                    f"{self.zt_server.cookie_name}={new_token}; Path={cookie_path}; "
                    f"HttpOnly; SameSite=Strict{secure_flag}; Max-Age={self.zt_server.session_ttl_sec}"
                )
            self.zt_server.record_user_activity()
            self._send_bytes(HTTPStatus.OK, html.encode("utf-8"), "text/html; charset=utf-8", headers)
            return

        rel_clean = unquote(sub_path).lstrip("/")
        if "\x00" in rel_clean:
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return
        try:
            ui_root = ui_dir.resolve()
            candidate = (ui_dir / rel_clean).resolve()
            candidate.relative_to(ui_root)
        except (ValueError, OSError):
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return
        if os.path.normcase(str(candidate)) == os.path.normcase(str((ui_dir / "index.html").resolve())):
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return
        if not candidate.is_file():
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return
        if not _get_http_delivery().send_static_file(self, candidate):
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return

    def do_HEAD(self) -> None:
        if any(ord(c) < 32 or ord(c) == 127 for c in self.path):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "errorCode": "INVALID_URL", "error": "请求路径格式无效"},
            )
            return
        try:
            urlparse(self.path)
        except ValueError:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "errorCode": "INVALID_URL", "error": "请求路径格式无效"},
            )
            return
        if self.zt_server.health_only:
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "errorCode": "HEALTH_PORT_ISOLATED", "error": "探活监听端口仅开放健康检查路径"},
            )
            return
        base_prefix, sub_path, _ = self.parse_route()
        if sub_path in ("/", "/index.html", "/healthz") or sub_path.startswith("/api/"):
            self.send_error(HTTPStatus.METHOD_NOT_ALLOWED)
            return
        self._serve_ui_index_or_static(base_prefix, sub_path)

    def do_GET(self) -> None:
        if any(ord(c) < 32 or ord(c) == 127 for c in self.path):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "errorCode": "INVALID_URL", "error": "请求路径格式无效"},
            )
            return
        try:
            parsed_raw = urlparse(self.path)
        except ValueError:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "errorCode": "INVALID_URL", "error": "请求路径格式无效"},
            )
            return
        try:
            base_prefix, sub_path, _ = self.parse_route()
            if sub_path == "/healthz" or (
                self.zt_server.health_only and sub_path in self.zt_server.health_paths
            ):
                if self.zt_server.health_only:
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "service": f"xiaomi-{self.zt_server.plugin_id}"},
                    )
                    return
                defer, reason = self.zt_server.update_readiness()
                last_act = self.zt_server.last_user_activity_at
                payload: dict[str, Any] = {
                    "ok": True,
                    "service": f"xiaomi-{self.zt_server.plugin_id}",
                    "deferUpdate": defer,
                    "lastUserActivityAt": int(last_act) if last_act is not None else None,
                }
                if defer and reason:
                    payload["deferReason"] = reason
                self._send_json(HTTPStatus.OK, payload)
                return
            if self.zt_server.health_only:
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"ok": False, "errorCode": "HEALTH_PORT_ISOLATED", "error": "探活监听端口仅开放健康检查路径"},
                )
                return
            if base_prefix and parsed_raw.path == base_prefix:
                if self._has_conflicting_client_identity():
                    self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "当前账号无此插件管理权限"})
                    return
                safe_query = "".join(c for c in parsed_raw.query if ord(c) >= 32 and ord(c) != 127)
                redirect_target = f"{base_prefix}/" + (f"?{safe_query}" if safe_query else "")
                self._send_bytes(
                    HTTPStatus.FOUND,
                    b"",
                    "text/plain; charset=utf-8",
                    {"Location": redirect_target},
                )
                return
            if sub_path.startswith("/api/"):
                self.handle_api_get(base_prefix, sub_path, parsed_raw.query)
                return
            self._serve_ui_index_or_static(base_prefix, sub_path)
        except SecurityBoundaryError as exc:
            log_mod = _get_log_utils()
            if log_mod is not None:
                log_mod.log_event(
                    self._logger(),
                    logging.ERROR if int(exc.status) >= 500 else logging.WARNING,
                    "request_rejected",
                    method=getattr(self, "command", "GET"),
                    path=log_mod.sanitize_route_path(getattr(self, "path", "/")),
                    status=int(exc.status),
                    error_code=exc.code,
                )
            self._send_json(
                exc.status,
                {"ok": False, "errorCode": exc.code, "error": exc.message},
                _skip_error_log=True,
            )
        except Exception:
            log_mod = _get_log_utils()
            if log_mod is not None:
                log_mod.log_event(
                    self._logger(),
                    logging.ERROR,
                    "http_unhandled_exception",
                    method=getattr(self, "command", "GET"),
                    path=log_mod.sanitize_route_path(getattr(self, "path", "/")),
                    exc_info=True,
                )
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"ok": False, "errorCode": "INTERNAL_ERROR", "error": "内部服务处理异常，请稍后重试"},
                _skip_error_log=True,
            )

    def do_POST(self) -> None:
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
        try:
            base_prefix, sub_path, _ = self.parse_route()
            if self.zt_server.health_only:
                self._drain_small_request_body()
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"ok": False, "errorCode": "HEALTH_PORT_ISOLATED", "error": "探活监听端口仅开放 GET /healthz"},
                )
                return
            self.handle_api_post(base_prefix, sub_path)
        except SecurityBoundaryError as exc:
            log_mod = _get_log_utils()
            if log_mod is not None:
                log_mod.log_event(
                    self._logger(),
                    logging.ERROR if int(exc.status) >= 500 else logging.WARNING,
                    "request_rejected",
                    method=getattr(self, "command", "GET"),
                    path=log_mod.sanitize_route_path(getattr(self, "path", "/")),
                    status=int(exc.status),
                    error_code=exc.code,
                )
            self._send_json(
                exc.status,
                {"ok": False, "errorCode": exc.code, "error": exc.message},
                _skip_error_log=True,
            )
        except Exception:
            log_mod = _get_log_utils()
            if log_mod is not None:
                log_mod.log_event(
                    self._logger(),
                    logging.ERROR,
                    "http_unhandled_exception",
                    method=getattr(self, "command", "GET"),
                    path=log_mod.sanitize_route_path(getattr(self, "path", "/")),
                    exc_info=True,
                )
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"ok": False, "errorCode": "INTERNAL_ERROR", "error": "内部服务处理异常，请稍后重试"},
                _skip_error_log=True,
            )

    def handle_api_get(self, base_prefix: str, sub_path: str, query: str) -> None:
        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})

    def handle_api_post(self, base_prefix: str, sub_path: str) -> None:
        self._drain_small_request_body()
        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})

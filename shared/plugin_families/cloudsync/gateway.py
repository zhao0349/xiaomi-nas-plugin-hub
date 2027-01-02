"""Real HTTP OAuth/API gateway dispatching to registered CloudSync provider drivers."""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .bidirectional import _execute_bidirectional_sync
from .filters import CloudProviderError, _invalid_client_code, _parse_provider_int
from .io_guard import TransferIoGuard
from .provider_registry import get_provider_driver
from .security_bridge import (
    DEFAULT_115_PART_BYTES,
    DEFAULT_ALIPAN_PART_BYTES,
    PROVIDER_USER_AGENT,
    VALID_DIRECTIONS,
)
from .transfer_http import (
    _build_transfer_opener,
    _extract_loopback_test_origins,
    _read_http_error_body_safe,
    _urlopen_transfer,
)

class RealHttpCloudProviderGateway:
    """Production HTTPS gateway calling official 115 Open & AliyunDrive Open OAuth and transfer APIs.

    Follows AGENTS.md boundary: never fabricates authorization completion or fake transfers when
    external OAuth credentials or network reachability are absent.
    """

    ENDPOINTS: dict[str, tuple[str, str]] = {
        "115sync": (
            "https://passportapi.115.com/open/authDeviceCode",
            "https://passportapi.115.com/open/deviceCodeToToken",
        ),
        "aliyundrivesync": (
            "https://openapi.alipan.com/oauth/authorize/qrcode",
            "https://openapi.alipan.com/oauth/access_token",
        ),
    }
    TRANSFER_BASES: dict[str, str] = {
        "115sync": "https://proapi.115.com",
        "aliyundrivesync": "https://openapi.alipan.com",
    }
    OPEN115_QRCODE_BASE = "https://qrcodeapi.115.com"

    def __init__(
        self,
        timeout_sec: float = 8.0,
        api_base_overrides: dict[str, str] | None = None,
        upload_part_bytes: int | None = None,
        opener_factory: Callable[[frozenset[tuple[str, str, int]]], urllib.request.OpenerDirector] = _build_transfer_opener,
    ) -> None:
        self.timeout_sec = timeout_sec
        self.api_base_overrides = {
            k: v.rstrip("/") for k, v in (api_base_overrides or {}).items() if v
        }
        self.upload_part_bytes = upload_part_bytes
        allowed_origins: set[tuple[str, str, int]] = set()
        for override_base in self.api_base_overrides.values():
            allowed_origins.update(_extract_loopback_test_origins(override_base))
        self._allowed_test_origins = frozenset(allowed_origins)
        self._opener_factory = opener_factory
        self._transfer_opener = opener_factory(self._allowed_test_origins)
        self._pkce_verifiers: dict[str, str] = {}
        self._qr_115_meta: dict[str, dict[str, str]] = {}
        self._pkce_lock = threading.Lock()

    def evict_qr_session_meta(self, qr_code_token: str) -> None:
        if not qr_code_token:
            return
        with self._pkce_lock:
            self._pkce_verifiers.pop(qr_code_token, None)
            self._qr_115_meta.pop(qr_code_token, None)

    def seed_qr_session_meta(self, qr_code_token: str, meta: dict[str, Any]) -> None:
        if not qr_code_token or not isinstance(meta, dict):
            return
        qr_time = str(meta.get("qrTime") or "").strip()
        qr_sign = str(meta.get("qrSign") or "").strip()
        code_verifier = str(meta.get("codeVerifier") or "").strip()
        if qr_time or qr_sign or code_verifier:
            with self._pkce_lock:
                if code_verifier:
                    if qr_code_token in self._pkce_verifiers:
                        existing_v = self._pkce_verifiers.pop(qr_code_token)
                        self._pkce_verifiers[qr_code_token] = existing_v or code_verifier
                    else:
                        if len(self._pkce_verifiers) >= 64:
                            self._pkce_verifiers.pop(next(iter(self._pkce_verifiers)))
                        self._pkce_verifiers[qr_code_token] = code_verifier
                if qr_time or qr_sign:
                    if qr_code_token in self._qr_115_meta:
                        entry = self._qr_115_meta.pop(qr_code_token)
                    else:
                        if len(self._qr_115_meta) >= 64:
                            self._qr_115_meta.pop(next(iter(self._qr_115_meta)))
                        entry = {}
                    if qr_time and not entry.get("time"):
                        entry["time"] = qr_time
                    if qr_sign and not entry.get("sign"):
                        entry["sign"] = qr_sign
                    self._qr_115_meta[qr_code_token] = entry

    def _oauth_urls(self, provider_id: str) -> tuple[str, str]:
        if provider_id not in self.ENDPOINTS:
            raise CloudProviderError("provider_error", f"不支持的云盘提供商: {provider_id}")
        override = self.api_base_overrides.get(provider_id)
        if override:
            default_auth, default_token = self.ENDPOINTS[provider_id]
            auth_path = urllib.parse.urlsplit(default_auth).path
            token_path = urllib.parse.urlsplit(default_token).path
            return f"{override}{auth_path}", f"{override}{token_path}"
        return self.ENDPOINTS[provider_id]

    def _transfer_base(self, provider_id: str) -> str:
        if provider_id not in self.TRANSFER_BASES:
            raise CloudProviderError("provider_error", f"不支持的云盘提供商: {provider_id}")
        return self.api_base_overrides.get(provider_id) or self.TRANSFER_BASES[provider_id]

    @staticmethod
    def _map_http_error(exc: Exception, *, err_body_bytes: bytes | None = None) -> CloudProviderError:
        if isinstance(exc, CloudProviderError):
            return exc
        if isinstance(exc, urllib.error.HTTPError):
            raw_bytes = (
                err_body_bytes
                if err_body_bytes is not None
                else _read_http_error_body_safe(exc, max_bytes=8192)
            )
            err_body = raw_bytes.decode("utf-8", errors="ignore").lower()
            if exc.code in (400, 401, 403) and _invalid_client_code(err_body):
                return CloudProviderError("invalid_app_id", "此 App ID 不可用，请核对后重新输入")
            if exc.code in (401, 403):
                return CloudProviderError("auth_expired", "登录授权已过期，请重新扫码授权")
            return CloudProviderError("network_error", f"远端云盘接口响应异常 (HTTP {exc.code})")
        return CloudProviderError("network_error", "暂时无法连接远端云盘服务")

    def verify_and_start_device_auth(self, provider_id: str, app_id: str) -> dict[str, Any]:
        auth_url, _ = self._oauth_urls(provider_id)
        code_verifier = ""
        if provider_id == "115sync":
            code_verifier = secrets.token_urlsafe(32)[:48]
            code_challenge = base64.b64encode(hashlib.sha256(code_verifier.encode("ascii")).digest()).decode("ascii")
            payload = urllib.parse.urlencode(
                {
                    "client_id": app_id,
                    "code_challenge": code_challenge,
                    "code_challenge_method": "sha256",
                }
            ).encode("utf-8")
            headers = {
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
                "User-Agent": PROVIDER_USER_AGENT,
            }
        else:
            code_verifier = secrets.token_urlsafe(48)[:64]
            payload = json.dumps(
                {
                    "client_id": app_id,
                    "scopes": ["user:base", "file:all:read", "file:all:write"],
                    "code_challenge": code_verifier,
                    "code_challenge_method": "plain",
                }
            ).encode("utf-8")
            headers = {
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": PROVIDER_USER_AGENT,
            }

        req = urllib.request.Request(auth_url, data=payload, headers=headers, method="POST")
        try:
            with _urlopen_transfer(req, timeout=self.timeout_sec, opener=self._transfer_opener) as resp:
                data = json.loads(resp.read(65536).decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err_body = _read_http_error_body_safe(exc, max_bytes=8192).decode("utf-8", errors="ignore").lower()
            if exc.code in (400, 401, 403) and _invalid_client_code(err_body):
                raise CloudProviderError("invalid_app_id", "此 App ID 不可用，请核对后重新输入") from exc
            raise CloudProviderError("network_error", "暂时无法验证，请重试") from exc
        except CloudProviderError:
            raise
        except Exception as exc:
            raise CloudProviderError("network_error", "暂时无法验证，请重试") from exc

        if isinstance(data, dict):
            err_code = str(data.get("code") or data.get("error") or "").lower()
            if data.get("state") in (False, 0) or (err_code and err_code not in ("0", "200", "ok")):
                if _invalid_client_code(err_code):
                    raise CloudProviderError("invalid_app_id", "此 App ID 不可用，请核对后重新输入")
                raise CloudProviderError("provider_error", "服务商暂未允许生成登录二维码，请稍后重试")
            inner = data.get("data") if isinstance(data.get("data"), dict) else data
            token = str(inner.get("uid") or inner.get("sid") or inner.get("device_code") or "").strip()
            qr_url = str(inner.get("qrcode") or inner.get("qrCodeUrl") or "").strip()
            qr_time = "" if inner.get("time") is None else str(inner.get("time")).strip()
            qr_sign = str(inner.get("sign") or "").strip()
            if provider_id == "115sync" and (not qr_time or not qr_sign):
                raise CloudProviderError("provider_error", "服务商返回的二维码信息不完整")
            if token and qr_url:
                with self._pkce_lock:
                    if code_verifier:
                        if len(self._pkce_verifiers) >= 64:
                            self._pkce_verifiers.pop(next(iter(self._pkce_verifiers)))
                        self._pkce_verifiers[token] = code_verifier
                    if provider_id == "115sync":
                        if len(self._qr_115_meta) >= 64:
                            self._qr_115_meta.pop(next(iter(self._qr_115_meta)))
                        self._qr_115_meta[token] = {"time": qr_time, "sign": qr_sign}
                out_meta: dict[str, Any] = {
                    "qrCodeToken": token,
                    "qrUrl": qr_url,
                    "expiresInSec": _parse_provider_int(inner.get("expires_in"), field_name="expires_in", default=300),
                    "codeVerifier": code_verifier,
                }
                if provider_id == "115sync":
                    out_meta["qrTime"] = qr_time
                    out_meta["qrSign"] = qr_sign
                return out_meta
        raise CloudProviderError("provider_error", "服务商返回的二维码信息不完整")

    def _fetch_account_profile(
        self,
        provider_id: str,
        access_token: str,
        fallback_user_id: str,
        fallback_user_name: str,
    ) -> tuple[str, str, str, str]:
        if provider_id == "115sync":
            adapter = get_provider_driver("115sync").adapter_cls(
                api_base=self._transfer_base("115sync"),
                timeout_sec=self.timeout_sec,
                part_bytes=self.upload_part_bytes or DEFAULT_115_PART_BYTES,
                map_http_error=self._map_http_error,
                opener_factory=self._opener_factory,
            )
            _, info = adapter._request_115("GET", "/open/user/info", access_token)
            if not isinstance(info, dict):
                raise CloudProviderError("provider_error", "115 用户资料响应格式非法")
            uid = str(info.get("user_id") or fallback_user_id).strip()
            uname = str(info.get("user_name") or fallback_user_name or uid).strip()
            space = info.get("rt_space_info") if isinstance(info.get("rt_space_info"), dict) else {}
            used = str(((space.get("all_use") or {}) if isinstance(space.get("all_use"), dict) else {}).get("size_format") or "已授权")
            total = str(((space.get("all_total") or {}) if isinstance(space.get("all_total"), dict) else {}).get("size_format") or "云端配额已连接")
            if not uid:
                raise CloudProviderError("provider_error", "115 用户资料缺少稳定 user_id")
            return uid, uname, used, total

        ali_adapter = get_provider_driver("aliyundrivesync").adapter_cls(
            api_base=self._transfer_base("aliyundrivesync"),
            timeout_sec=self.timeout_sec,
            part_bytes=self.upload_part_bytes or DEFAULT_ALIPAN_PART_BYTES,
            map_http_error=self._map_http_error,
            opener_factory=self._opener_factory,
        )
        info = ali_adapter._post_alipan(
            "/adrive/v1.0/user/getDriveInfo",
            access_token,
            {},
            required_keys=("default_drive_id",),
        )
        uid = str(info.get("user_id") or fallback_user_id).strip()
        uname = str(info.get("nick_name") or info.get("name") or fallback_user_name or uid).strip()
        if not uid:
            raise CloudProviderError("provider_error", "阿里云盘用户资料缺少稳定 user_id")
        return uid, uname, "已授权", "云端配额已连接"

    def poll_device_auth(
        self,
        provider_id: str,
        app_id: str,
        qr_code_token: str,
    ) -> dict[str, Any]:
        _, token_url = self._oauth_urls(provider_id)
        if provider_id == "115sync":
            with self._pkce_lock:
                verifier = self._pkce_verifiers.get(qr_code_token, "")
                qr_meta_115 = dict(self._qr_115_meta.get(qr_code_token) or {})
            qr_time = str(qr_meta_115.get("time") or "").strip()
            qr_sign = str(qr_meta_115.get("sign") or "").strip()
            if not qr_time or not qr_sign:
                raise CloudProviderError("provider_error", "115 扫码会话缺少签名参数 (time/sign)")
            if not verifier:
                raise CloudProviderError("provider_error", "115 扫码会话缺少 PKCE 校验参数 (code_verifier)")

            qrcode_base = (
                self.api_base_overrides.get("115sync_qrcode")
                or self.api_base_overrides.get("115sync")
                or self.OPEN115_QRCODE_BASE
            )
            status_qs = urllib.parse.urlencode({"uid": qr_code_token, "time": qr_time, "sign": qr_sign})
            st_115_req = urllib.request.Request(
                f"{qrcode_base}/get/status/?{status_qs}",
                headers={"Accept": "application/json", "User-Agent": PROVIDER_USER_AGENT},
                method="GET",
            )
            try:
                with _urlopen_transfer(st_115_req, timeout=self.timeout_sec, opener=self._transfer_opener) as st_115_resp:
                    st_115_raw = st_115_resp.read(32768)
                st_115_doc = json.loads(st_115_raw.decode("utf-8")) if st_115_raw else None
            except urllib.error.HTTPError as exc:
                http_code = exc.code
                try:
                    exc.close()
                except Exception:
                    pass
                raise CloudProviderError(
                    "network_error",
                    f"115 扫码状态查询异常 (HTTP {http_code})",
                ) from exc
            except CloudProviderError:
                raise
            except Exception as exc:
                raise CloudProviderError("network_error", "暂时无法连接远端授权服务") from exc

            if not isinstance(st_115_doc, dict):
                raise CloudProviderError("provider_error", "115 扫码状态接口返回非对象响应")
            st_115_code = str(st_115_doc.get("code") or st_115_doc.get("errno") or "").strip()
            st_115_raw_inner = st_115_doc.get("data") if isinstance(st_115_doc.get("data"), dict) else {}
            raw_115_status = st_115_raw_inner.get("status")
            if st_115_code in ("40199002", "40140119") or (type(raw_115_status) is int and raw_115_status < 0):
                with self._pkce_lock:
                    self._pkce_verifiers.pop(qr_code_token, None)
                    self._qr_115_meta.pop(qr_code_token, None)
                return {"status": "expired"}

            st_115_inner = get_provider_driver("115sync").validate_envelope(st_115_doc, context="qrcode/get/status")
            if not isinstance(st_115_inner, dict) or type(st_115_inner.get("status")) is not int:
                raise CloudProviderError("provider_error", "115 扫码状态响应缺少有效的 data.status 整型字段")
            qr_115_status_num = int(st_115_inner["status"])
            if qr_115_status_num in (0, 1):
                return {"status": "pending"}
            if qr_115_status_num < 0:
                with self._pkce_lock:
                    self._pkce_verifiers.pop(qr_code_token, None)
                    self._qr_115_meta.pop(qr_code_token, None)
                return {"status": "expired"}
            if qr_115_status_num != 2:
                raise CloudProviderError("provider_error", f"115 扫码状态未知: {qr_115_status_num}")

            form_fields = {"uid": qr_code_token, "client_id": app_id}
            if verifier:
                form_fields["code_verifier"] = verifier
            req = urllib.request.Request(
                token_url,
                data=urllib.parse.urlencode(form_fields).encode("utf-8"),
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Accept": "application/json",
                    "User-Agent": PROVIDER_USER_AGENT,
                },
                method="POST",
            )
            try:
                with _urlopen_transfer(req, timeout=self.timeout_sec, opener=self._transfer_opener) as resp:
                    raw_115_tok = resp.read(65536)
                data = json.loads(raw_115_tok.decode("utf-8")) if raw_115_tok else None
            except urllib.error.HTTPError as exc:
                http_code = exc.code
                err_raw = _read_http_error_body_safe(exc, max_bytes=16384)
                if err_raw:
                    try:
                        get_provider_driver("115sync").validate_envelope(json.loads(err_raw.decode("utf-8")), context="open/deviceCodeToToken")
                    except CloudProviderError:
                        raise
                    except Exception:
                        pass
                raise CloudProviderError(
                    "network_error",
                    f"115 授权码换取令牌失败 (HTTP {http_code})",
                ) from exc
            except CloudProviderError:
                raise
            except Exception as exc:
                raise CloudProviderError("network_error", "暂时无法连接远端授权服务") from exc

            if isinstance(data, dict) and str(data.get("code") or data.get("errno") or "").strip() in (
                "40140119",
                "40199002",
            ):
                with self._pkce_lock:
                    self._pkce_verifiers.pop(qr_code_token, None)
                    self._qr_115_meta.pop(qr_code_token, None)
                return {"status": "expired"}
            tok_115_inner = get_provider_driver("115sync").validate_envelope(data, context="open/deviceCodeToToken")
            if not isinstance(tok_115_inner, dict) or not str(tok_115_inner.get("access_token") or "").strip():
                raise CloudProviderError("provider_error", "115 deviceCodeToToken 缺少有效的 access_token")
        else:
            oauth_base = self.api_base_overrides.get("aliyundrivesync") or "https://openapi.alipan.com"
            status_url = f"{oauth_base}/oauth/qrcode/{urllib.parse.quote(qr_code_token, safe='')}/status"
            st_req = urllib.request.Request(
                status_url,
                headers={"Accept": "application/json", "User-Agent": PROVIDER_USER_AGENT},
                method="GET",
            )
            try:
                with _urlopen_transfer(st_req, timeout=self.timeout_sec, opener=self._transfer_opener) as st_resp:
                    st_raw = st_resp.read(32768)
                st_data = json.loads(st_raw.decode("utf-8")) if st_raw else None
            except urllib.error.HTTPError as exc:
                http_code = exc.code
                err_raw = _read_http_error_body_safe(exc, max_bytes=16384)
                err_text = err_raw.decode("utf-8", errors="ignore")
                err_lower = err_text.lower()
                if "qrcodeexpired" in err_lower or "invalidresource.qrcode" in err_lower:
                    with self._pkce_lock:
                        self._pkce_verifiers.pop(qr_code_token, None)
                    return {"status": "expired"}
                if http_code in (400, 401, 403) and _invalid_client_code(err_lower):
                    raise CloudProviderError("invalid_app_id", "此 App ID 不可用，请核对后重新输入") from exc
                raise CloudProviderError(
                    "network_error",
                    f"阿里云盘扫码状态查询异常 (HTTP {http_code})",
                ) from exc
            except CloudProviderError:
                raise
            except Exception as exc:
                raise CloudProviderError("network_error", "暂时无法连接远端授权服务") from exc

            if not isinstance(st_data, dict):
                raise CloudProviderError("provider_error", "阿里云盘扫码状态接口返回非对象响应")
            raw_err_code = str(st_data.get("code") or "").strip()
            raw_qr_status = str(st_data.get("status") or "").strip()
            if raw_err_code == "QRCodeExpired" or raw_qr_status == "QRCodeExpired":
                with self._pkce_lock:
                    self._pkce_verifiers.pop(qr_code_token, None)
                return {"status": "expired"}

            get_provider_driver("aliyundrivesync").validate_envelope(st_data, context="oauth/qrcode/status", required_keys=("status",))
            if raw_qr_status in ("WaitLogin", "NotLoggedIn", "ScanSuccess"):
                return {"status": "pending"}
            if raw_qr_status != "LoginSuccess":
                raise CloudProviderError("provider_error", f"阿里云盘扫码状态未知: {raw_qr_status}")

            auth_code = str(st_data.get("authCode") or "").strip()
            if not auth_code:
                raise CloudProviderError("provider_error", "阿里云盘扫码确认回执缺少有效的 authCode")

            with self._pkce_lock:
                ali_verifier = self._pkce_verifiers.get(qr_code_token, "")
            if not ali_verifier:
                raise CloudProviderError("provider_error", "阿里云盘扫码会话缺少 PKCE 校验参数 (code_verifier)")
            token_body: dict[str, Any] = {
                "client_id": app_id,
                "grant_type": "authorization_code",
                "code": auth_code,
                "code_verifier": ali_verifier,
            }

            req = urllib.request.Request(
                token_url,
                data=json.dumps(token_body).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "User-Agent": PROVIDER_USER_AGENT,
                },
                method="POST",
            )
            try:
                with _urlopen_transfer(req, timeout=self.timeout_sec, opener=self._transfer_opener) as resp:
                    raw_tok = resp.read(65536)
                data = json.loads(raw_tok.decode("utf-8")) if raw_tok else None
            except urllib.error.HTTPError as exc:
                http_code = exc.code
                err_raw = _read_http_error_body_safe(exc, max_bytes=16384)
                if err_raw:
                    try:
                        get_provider_driver("aliyundrivesync").validate_envelope(json.loads(err_raw.decode("utf-8")), context="oauth/access_token")
                    except CloudProviderError:
                        raise
                    except Exception:
                        pass
                raise CloudProviderError(
                    "network_error",
                    f"阿里云盘授权码换取令牌失败 (HTTP {http_code})",
                ) from exc
            except CloudProviderError:
                raise
            except Exception as exc:
                raise CloudProviderError("network_error", "暂时无法连接远端授权服务") from exc
            get_provider_driver("aliyundrivesync").validate_envelope(data, context="oauth/access_token", required_keys=("access_token",))

        if isinstance(data, dict):
            status_str = str(data.get("status") or "").lower()
            code_str = str(data.get("code") or data.get("errno") or "").strip()
            if status_str in ("expired", "qrcodeexpired") or code_str in ("40140119",):
                with self._pkce_lock:
                    self._pkce_verifiers.pop(qr_code_token, None)
                    self._qr_115_meta.pop(qr_code_token, None)
                return {"status": "expired"}
            inner = data.get("data") if isinstance(data.get("data"), dict) else data
            access_tok = str(inner.get("access_token") or data.get("access_token") or "").strip()
            refresh_tok = str(inner.get("refresh_token") or data.get("refresh_token") or "").strip()
            if access_tok:
                raw_uid = str(inner.get("user_id") or data.get("user_id") or "").strip()
                raw_uname = str(inner.get("user_name") or data.get("user_name") or "").strip()
                if raw_uid:
                    acct_id, acct_name, q_used, q_total = raw_uid, (raw_uname or raw_uid), "已授权", "云端配额已连接"
                else:
                    acct_id, acct_name, q_used, q_total = self._fetch_account_profile(
                        provider_id, access_tok, raw_uid, raw_uname
                    )
                with self._pkce_lock:
                    self._pkce_verifiers.pop(qr_code_token, None)
                    self._qr_115_meta.pop(qr_code_token, None)
                return {
                    "status": "authorized",
                    "accountId": acct_id,
                    "accountName": acct_name,
                    "quotaUsedText": q_used,
                    "quotaTotalText": q_total,
                    "accessToken": access_tok,
                    "refreshToken": refresh_tok,
                }
        return {"status": "pending"}

    def probe_account_health(
        self,
        provider_id: str,
        app_id: str,
        access_token: str,
    ) -> dict[str, Any]:
        if not app_id or not access_token:
            raise CloudProviderError("auth_expired", "登录授权已过期")
        if provider_id == "115sync":
            adapter_115 = get_provider_driver("115sync").adapter_cls(
                api_base=self._transfer_base("115sync"),
                timeout_sec=self.timeout_sec,
                part_bytes=self.upload_part_bytes or DEFAULT_115_PART_BYTES,
                map_http_error=self._map_http_error,
                opener_factory=self._opener_factory,
            )
            _, info = adapter_115._request_115("GET", "/open/user/info", access_token)
            if not isinstance(info, dict):
                raise CloudProviderError("provider_error", "115 用户健康探针缺少对象负载")
            return {"ok": True}
        if provider_id == "aliyundrivesync":
            adapter_ali = get_provider_driver("aliyundrivesync").adapter_cls(
                api_base=self._transfer_base("aliyundrivesync"),
                timeout_sec=self.timeout_sec,
                part_bytes=self.upload_part_bytes or DEFAULT_ALIPAN_PART_BYTES,
                map_http_error=self._map_http_error,
                opener_factory=self._opener_factory,
            )
            adapter_ali.get_default_drive_id(access_token)
            return {"ok": True}
        raise CloudProviderError("provider_error", f"不支持的云盘提供商: {provider_id}")

    def refresh_access_token(
        self,
        provider_id: str,
        app_id: str,
        refresh_token: str,
    ) -> dict[str, str]:
        cleaned_refresh = (refresh_token or "").strip()
        if not app_id or not cleaned_refresh:
            raise CloudProviderError("auth_expired", "缺少有效的刷新令牌，请重新扫码授权")

        if provider_id == "115sync":
            passport_base = self.api_base_overrides.get("115sync") or "https://passportapi.115.com"
            req_115 = urllib.request.Request(
                f"{passport_base}/open/refreshToken",
                data=urllib.parse.urlencode({"refresh_token": cleaned_refresh}).encode("utf-8"),
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Accept": "application/json",
                    "User-Agent": PROVIDER_USER_AGENT,
                },
                method="POST",
            )
            try:
                with _urlopen_transfer(req_115, timeout=self.timeout_sec, opener=self._transfer_opener) as resp_115:
                    raw_115 = resp_115.read(65536)
                doc_115 = json.loads(raw_115.decode("utf-8")) if raw_115 else None
            except urllib.error.HTTPError as exc:
                err_raw = _read_http_error_body_safe(exc, max_bytes=16384)
                if err_raw:
                    try:
                        get_provider_driver("115sync").validate_envelope(json.loads(err_raw.decode("utf-8")), context="open/refreshToken")
                    except CloudProviderError:
                        raise
                    except Exception:
                        pass
                raise self._map_http_error(exc, err_body_bytes=err_raw) from exc
            except Exception as exc:
                raise self._map_http_error(exc) from exc

            tok_inner = get_provider_driver("115sync").validate_envelope(doc_115, context="open/refreshToken")
            if not isinstance(tok_inner, dict):
                raise CloudProviderError("provider_error", "115 refreshToken 响应缺少对象负载")
            new_access = str(tok_inner.get("access_token") or "").strip()
            new_refresh = str(tok_inner.get("refresh_token") or cleaned_refresh).strip()
            if not new_access:
                raise CloudProviderError("auth_expired", "115 refreshToken 未返回有效的 access_token")
            return {"accessToken": new_access, "refreshToken": new_refresh}

        if provider_id == "aliyundrivesync":
            _, token_url = self._oauth_urls("aliyundrivesync")
            req_ali = urllib.request.Request(
                token_url,
                data=json.dumps(
                    {
                        "client_id": app_id,
                        "grant_type": "refresh_token",
                        "refresh_token": cleaned_refresh,
                    }
                ).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "User-Agent": PROVIDER_USER_AGENT,
                },
                method="POST",
            )
            try:
                with _urlopen_transfer(req_ali, timeout=self.timeout_sec, opener=self._transfer_opener) as resp_ali:
                    raw_ali = resp_ali.read(65536)
                doc_ali = json.loads(raw_ali.decode("utf-8")) if raw_ali else None
            except urllib.error.HTTPError as exc:
                err_raw = _read_http_error_body_safe(exc, max_bytes=16384)
                if err_raw:
                    try:
                        get_provider_driver("aliyundrivesync").validate_envelope(
                            json.loads(err_raw.decode("utf-8")),
                            context="oauth/access_token/refresh",
                        )
                    except CloudProviderError:
                        raise
                    except Exception:
                        pass
                raise self._map_http_error(exc, err_body_bytes=err_raw) from exc
            except Exception as exc:
                raise self._map_http_error(exc) from exc

            get_provider_driver("aliyundrivesync").validate_envelope(
                doc_ali,
                context="oauth/access_token/refresh",
                required_keys=("access_token",),
            )
            assert isinstance(doc_ali, dict)
            new_access = str(doc_ali.get("access_token") or "").strip()
            new_refresh = str(doc_ali.get("refresh_token") or cleaned_refresh).strip()
            if not new_access:
                raise CloudProviderError("auth_expired", "阿里云盘刷新令牌未返回有效的 access_token")
            return {"accessToken": new_access, "refreshToken": new_refresh}

        raise CloudProviderError("provider_error", f"不支持的云盘提供商: {provider_id}")

    def execute_resumable_sync(
        self,
        *,
        provider_id: str,
        app_id: str,
        access_token: str,
        direction: str,
        host_nas_dir: Path,
        cloud_path: str,
        resume_offset_bytes: int,
        partial_file_factory: Callable[[str], Path],
        progress_callback: Callable[[int, int, bool], bool],
        upload_state_factory: Callable[[str], Path] | None = None,
        io_guard: TransferIoGuard | None = None,
        verify_content: bool = False,
    ) -> dict[str, Any]:
        if not app_id or not access_token:
            raise CloudProviderError("auth_expired", "登录授权已失效，无法执行同步任务")
        if direction not in VALID_DIRECTIONS:
            raise CloudProviderError("provider_error", f"不支持的同步方向: {direction}")

        if provider_id == "115sync":
            adapter_115 = get_provider_driver("115sync").adapter_cls(
                api_base=self._transfer_base("115sync"),
                timeout_sec=self.timeout_sec,
                part_bytes=self.upload_part_bytes or DEFAULT_115_PART_BYTES,
                map_http_error=self._map_http_error,
                opener_factory=self._opener_factory,
            )
            if direction == "bidirectional":
                return _execute_bidirectional_sync(
                    adapter=adapter_115,
                    access_token=access_token,
                    host_nas_dir=host_nas_dir,
                    cloud_path=cloud_path,
                    resume_offset_bytes=resume_offset_bytes,
                    partial_file_factory=partial_file_factory,
                    progress_callback=progress_callback,
                    upload_state_factory=upload_state_factory,
                    io_guard=io_guard,
                )
            if direction == "upload":
                return adapter_115.execute_upload(
                    access_token=access_token,
                    host_nas_dir=host_nas_dir,
                    cloud_path=cloud_path,
                    resume_offset_bytes=resume_offset_bytes,
                    progress_callback=progress_callback,
                    upload_state_factory=upload_state_factory,
                    io_guard=io_guard,
                    verify_content=verify_content,
                )
            return adapter_115.execute_download(
                access_token=access_token,
                host_nas_dir=host_nas_dir,
                cloud_path=cloud_path,
                resume_offset_bytes=resume_offset_bytes,
                partial_file_factory=partial_file_factory,
                progress_callback=progress_callback,
                upload_state_factory=upload_state_factory,
                io_guard=io_guard,
            )

        if provider_id == "aliyundrivesync":
            adapter_ali = get_provider_driver("aliyundrivesync").adapter_cls(
                api_base=self._transfer_base("aliyundrivesync"),
                timeout_sec=self.timeout_sec,
                part_bytes=self.upload_part_bytes or DEFAULT_ALIPAN_PART_BYTES,
                map_http_error=self._map_http_error,
                opener_factory=self._opener_factory,
            )
            if direction == "bidirectional":
                return _execute_bidirectional_sync(
                    adapter=adapter_ali,
                    access_token=access_token,
                    host_nas_dir=host_nas_dir,
                    cloud_path=cloud_path,
                    resume_offset_bytes=resume_offset_bytes,
                    partial_file_factory=partial_file_factory,
                    progress_callback=progress_callback,
                    upload_state_factory=upload_state_factory,
                    io_guard=io_guard,
                )
            if direction == "upload":
                return adapter_ali.execute_upload(
                    access_token=access_token,
                    host_nas_dir=host_nas_dir,
                    cloud_path=cloud_path,
                    resume_offset_bytes=resume_offset_bytes,
                    progress_callback=progress_callback,
                    upload_state_factory=upload_state_factory,
                    io_guard=io_guard,
                    verify_content=verify_content,
                )
            return adapter_ali.execute_download(
                access_token=access_token,
                host_nas_dir=host_nas_dir,
                cloud_path=cloud_path,
                resume_offset_bytes=resume_offset_bytes,
                partial_file_factory=partial_file_factory,
                progress_callback=progress_callback,
                upload_state_factory=upload_state_factory,
                io_guard=io_guard,
            )

        raise CloudProviderError("provider_error", f"不支持的云盘提供商: {provider_id}")

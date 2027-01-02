"""115 OpenAPI envelope validator and OAuth/QR provider driver."""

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
from typing import Any

from shared.plugin_families.cloudsync.policy import (
    PROVIDER_USER_AGENT,
    CloudProviderError,
    _invalid_client_code,
    _parse_provider_int,
)
from shared.plugin_families.cloudsync.transport import (
    _read_http_error_body_safe,
    _urlopen_transfer,
)


def validate_115_api_envelope(
    payload: Any,
    *,
    context: str,
    allow_empty_list_when_zero_count: bool = False,
) -> Any:
    """Fail-closed validator for 115 Open API JSON envelopes (`{"state": true, "code": 0, "data": ...}`).

    Rejects HTTP 200 business errors (e.g. `{"state": false, "code": 40100000, ...}`), non-dict bodies,
    missing `state` markers, and missing `data` fields so business errors never masquerade as success.
    """
    if not isinstance(payload, dict):
        raise CloudProviderError("provider_error", f"115 接口 ({context}) 返回了非对象响应")

    state_val = payload.get("state")
    state_ok = state_val is True or (type(state_val) is int and state_val == 1)
    raw_code = payload.get("code", 0)
    raw_errno = payload.get("errno", 0)
    err_str = str(payload.get("error") or "").strip()
    msg_str = str(payload.get("message") or err_str or f"115 接口 ({context}) 调用失败").strip()

    code_str = "" if raw_code is None else str(raw_code).strip()
    errno_str = "" if raw_errno is None else str(raw_errno).strip()
    has_error_code = bool(code_str and code_str != "0") or bool(errno_str and errno_str != "0") or bool(err_str)

    if not state_ok or has_error_code:
        combined_lower = f"{code_str} {errno_str} {err_str} {msg_str}".lower()
        if (
            code_str == "99"
            or code_str.startswith("401")
            or errno_str.startswith("401")
            or "auth" in combined_lower
            or "token" in combined_lower
            or "unauthorized" in combined_lower
        ):
            if "client_id" in combined_lower or "app_id" in combined_lower or "invalid_client" in combined_lower:
                raise CloudProviderError("invalid_app_id", "此 App ID 不可用，请核对后重新输入")
            raise CloudProviderError("auth_expired", f"115 登录授权已失效 ({code_str or err_str or 'unauthorized'})")
        if "client_id" in combined_lower or "app_id" in combined_lower or "invalid_app" in combined_lower:
            raise CloudProviderError("invalid_app_id", "此 App ID 不可用，请核对后重新输入")
        raise CloudProviderError("provider_error", f"115 业务接口返回错误：{msg_str}")

    if "data" not in payload:
        raise CloudProviderError("provider_error", f"115 接口 ({context}) 缺少必要的 data 字段")
    data_val = payload["data"]
    if data_val is None and allow_empty_list_when_zero_count:
        if type(payload.get("count")) is int and int(payload["count"]) == 0:
            return []
        raise CloudProviderError("provider_error", f"115 目录列表 ({context}) 返回空 data 但未声明 count=0")
    if data_val is None:
        raise CloudProviderError("provider_error", f"115 接口 ({context}) 返回了空 data")
    return data_val



class Open115ProviderDriver:
    """115 OpenAPI OAuth, QR session, profile, token refresh, and transfer adapter driver."""

    provider_id = "115sync"
    AUTH_URL = "https://passportapi.115.com/open/authDeviceCode"
    TOKEN_URL = "https://passportapi.115.com/open/deviceCodeToToken"
    TRANSFER_BASE = "https://proapi.115.com"
    QRCODE_BASE = "https://qrcodeapi.115.com"
    PASSPORT_BASE = "https://passportapi.115.com"

    def __init__(self) -> None:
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

    def _oauth_urls(self, api_base_overrides: dict[str, str]) -> tuple[str, str]:
        override = api_base_overrides.get("115sync")
        if override:
            auth_path = urllib.parse.urlsplit(self.AUTH_URL).path
            token_path = urllib.parse.urlsplit(self.TOKEN_URL).path
            return f"{override}{auth_path}", f"{override}{token_path}"
        return self.AUTH_URL, self.TOKEN_URL

    def _transfer_base(self, api_base_overrides: dict[str, str]) -> str:
        return api_base_overrides.get("115sync") or self.TRANSFER_BASE

    def create_transfer_adapter(
        self,
        *,
        api_base_overrides: dict[str, str],
        timeout_sec: float,
        upload_part_bytes: int | None,
        map_http_error: Callable[..., CloudProviderError],
        opener_factory: Callable[[frozenset[tuple[str, str, int]]], urllib.request.OpenerDirector],
    ) -> Any:
        from .adapter import Open115TransferAdapter
        from .client import DEFAULT_115_PART_BYTES

        return Open115TransferAdapter(
            api_base=self._transfer_base(api_base_overrides),
            timeout_sec=timeout_sec,
            part_bytes=upload_part_bytes or DEFAULT_115_PART_BYTES,
            map_http_error=map_http_error,
            opener_factory=opener_factory,
        )

    def verify_and_start_device_auth(
        self,
        app_id: str,
        *,
        opener: urllib.request.OpenerDirector,
        timeout_sec: float,
        api_base_overrides: dict[str, str],
        map_http_error: Callable[..., CloudProviderError],
    ) -> dict[str, Any]:
        _ = map_http_error
        auth_url, _ = self._oauth_urls(api_base_overrides)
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
        req = urllib.request.Request(auth_url, data=payload, headers=headers, method="POST")
        try:
            with _urlopen_transfer(req, timeout=timeout_sec, opener=opener) as resp:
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
            if not qr_time or not qr_sign:
                raise CloudProviderError("provider_error", "服务商返回的二维码信息不完整")
            if token and qr_url:
                with self._pkce_lock:
                    if len(self._pkce_verifiers) >= 64:
                        self._pkce_verifiers.pop(next(iter(self._pkce_verifiers)))
                    self._pkce_verifiers[token] = code_verifier
                    if len(self._qr_115_meta) >= 64:
                        self._qr_115_meta.pop(next(iter(self._qr_115_meta)))
                    self._qr_115_meta[token] = {"time": qr_time, "sign": qr_sign}
                return {
                    "qrCodeToken": token,
                    "qrUrl": qr_url,
                    "expiresInSec": _parse_provider_int(inner.get("expires_in"), field_name="expires_in", default=300),
                    "codeVerifier": code_verifier,
                    "qrTime": qr_time,
                    "qrSign": qr_sign,
                }
        raise CloudProviderError("provider_error", "服务商返回的二维码信息不完整")

    def _fetch_account_profile(
        self,
        access_token: str,
        fallback_user_id: str,
        fallback_user_name: str,
        *,
        api_base_overrides: dict[str, str],
        timeout_sec: float,
        upload_part_bytes: int | None,
        map_http_error: Callable[..., CloudProviderError],
        opener_factory: Callable[[frozenset[tuple[str, str, int]]], urllib.request.OpenerDirector],
    ) -> tuple[str, str, str, str]:
        adapter = self.create_transfer_adapter(
            api_base_overrides=api_base_overrides,
            timeout_sec=timeout_sec,
            upload_part_bytes=upload_part_bytes,
            map_http_error=map_http_error,
            opener_factory=opener_factory,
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

    def poll_device_auth(
        self,
        app_id: str,
        qr_code_token: str,
        *,
        opener: urllib.request.OpenerDirector,
        timeout_sec: float,
        api_base_overrides: dict[str, str],
        upload_part_bytes: int | None,
        map_http_error: Callable[..., CloudProviderError],
        opener_factory: Callable[[frozenset[tuple[str, str, int]]], urllib.request.OpenerDirector],
    ) -> dict[str, Any]:
        _, token_url = self._oauth_urls(api_base_overrides)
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
            api_base_overrides.get("115sync_qrcode")
            or api_base_overrides.get("115sync")
            or self.QRCODE_BASE
        )
        status_qs = urllib.parse.urlencode({"uid": qr_code_token, "time": qr_time, "sign": qr_sign})
        st_115_req = urllib.request.Request(
            f"{qrcode_base}/get/status/?{status_qs}",
            headers={"Accept": "application/json", "User-Agent": PROVIDER_USER_AGENT},
            method="GET",
        )
        try:
            with _urlopen_transfer(st_115_req, timeout=timeout_sec, opener=opener) as st_115_resp:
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

        st_115_inner = validate_115_api_envelope(st_115_doc, context="qrcode/get/status")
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
            with _urlopen_transfer(req, timeout=timeout_sec, opener=opener) as resp:
                raw_115_tok = resp.read(65536)
            data = json.loads(raw_115_tok.decode("utf-8")) if raw_115_tok else None
        except urllib.error.HTTPError as exc:
            http_code = exc.code
            err_raw = _read_http_error_body_safe(exc, max_bytes=16384)
            if err_raw:
                try:
                    validate_115_api_envelope(json.loads(err_raw.decode("utf-8")), context="open/deviceCodeToToken")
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
        tok_115_inner = validate_115_api_envelope(data, context="open/deviceCodeToToken")
        if not isinstance(tok_115_inner, dict) or not str(tok_115_inner.get("access_token") or "").strip():
            raise CloudProviderError("provider_error", "115 deviceCodeToToken 缺少有效的 access_token")

        inner = data.get("data") if isinstance(data, dict) and isinstance(data.get("data"), dict) else (data if isinstance(data, dict) else {})
        access_tok = str(inner.get("access_token") or (data.get("access_token") if isinstance(data, dict) else "") or "").strip()
        refresh_tok = str(inner.get("refresh_token") or (data.get("refresh_token") if isinstance(data, dict) else "") or "").strip()
        raw_uid = str(inner.get("user_id") or (data.get("user_id") if isinstance(data, dict) else "") or "").strip()
        raw_uname = str(inner.get("user_name") or (data.get("user_name") if isinstance(data, dict) else "") or "").strip()
        if raw_uid:
            acct_id, acct_name, q_used, q_total = raw_uid, (raw_uname or raw_uid), "已授权", "云端配额已连接"
        else:
            acct_id, acct_name, q_used, q_total = self._fetch_account_profile(
                access_tok,
                raw_uid,
                raw_uname,
                api_base_overrides=api_base_overrides,
                timeout_sec=timeout_sec,
                upload_part_bytes=upload_part_bytes,
                map_http_error=map_http_error,
                opener_factory=opener_factory,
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

    def probe_account_health(
        self,
        app_id: str,
        access_token: str,
        *,
        opener: urllib.request.OpenerDirector,
        timeout_sec: float,
        api_base_overrides: dict[str, str],
        upload_part_bytes: int | None,
        map_http_error: Callable[..., CloudProviderError],
        opener_factory: Callable[[frozenset[tuple[str, str, int]]], urllib.request.OpenerDirector],
    ) -> dict[str, Any]:
        _ = opener
        if not app_id or not access_token:
            raise CloudProviderError("auth_expired", "登录授权已过期")
        adapter = self.create_transfer_adapter(
            api_base_overrides=api_base_overrides,
            timeout_sec=timeout_sec,
            upload_part_bytes=upload_part_bytes,
            map_http_error=map_http_error,
            opener_factory=opener_factory,
        )
        _, info = adapter._request_115("GET", "/open/user/info", access_token)
        if not isinstance(info, dict):
            raise CloudProviderError("provider_error", "115 用户健康探针缺少对象负载")
        return {"ok": True}

    def refresh_access_token(
        self,
        app_id: str,
        refresh_token: str,
        *,
        opener: urllib.request.OpenerDirector,
        timeout_sec: float,
        api_base_overrides: dict[str, str],
        map_http_error: Callable[..., CloudProviderError],
    ) -> dict[str, str]:
        cleaned_refresh = (refresh_token or "").strip()
        if not app_id or not cleaned_refresh:
            raise CloudProviderError("auth_expired", "缺少有效的刷新令牌，请重新扫码授权")
        passport_base = api_base_overrides.get("115sync") or self.PASSPORT_BASE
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
            with _urlopen_transfer(req_115, timeout=timeout_sec, opener=opener) as resp_115:
                raw_115 = resp_115.read(65536)
            doc_115 = json.loads(raw_115.decode("utf-8")) if raw_115 else None
        except urllib.error.HTTPError as exc:
            err_raw = _read_http_error_body_safe(exc, max_bytes=16384)
            if err_raw:
                try:
                    validate_115_api_envelope(json.loads(err_raw.decode("utf-8")), context="open/refreshToken")
                except CloudProviderError:
                    raise
                except Exception:
                    pass
            raise map_http_error(exc, err_body_bytes=err_raw) from exc
        except Exception as exc:
            raise map_http_error(exc) from exc

        tok_inner = validate_115_api_envelope(doc_115, context="open/refreshToken")
        if not isinstance(tok_inner, dict):
            raise CloudProviderError("provider_error", "115 refreshToken 响应缺少对象负载")
        new_access = str(tok_inner.get("access_token") or "").strip()
        new_refresh = str(tok_inner.get("refresh_token") or cleaned_refresh).strip()
        if not new_access:
            raise CloudProviderError("auth_expired", "115 refreshToken 未返回有效的 access_token")
        return {"accessToken": new_access, "refreshToken": new_refresh}

"""AliyunDrive OpenAPI payload validator and OAuth/QR provider driver."""

from __future__ import annotations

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


def validate_alipan_api_payload(
    payload: Any,
    *,
    context: str,
    required_keys: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Fail-closed validator for AliyunDrive Open API JSON responses.

    Rejects HTTP 200 error payloads (`code` / `error` / `state: false`) and responses missing
    explicit schema fields (`default_drive_id`, `items`, `file_id`, `url`, etc.).
    """
    if not isinstance(payload, dict):
        raise CloudProviderError("provider_error", f"阿里云盘接口 ({context}) 返回了非对象响应")

    state_val = payload.get("state")
    raw_code = payload.get("code")
    err_str = str(payload.get("error") or "").strip()
    code_str = "" if raw_code is None else str(raw_code).strip()
    msg_str = str(payload.get("message") or err_str or code_str or f"阿里云盘接口 ({context}) 调用失败").strip()

    if state_val is False or err_str or (code_str and code_str not in ("0", "200")):
        combined_lower = f"{code_str} {err_str} {msg_str}".lower()
        if (
            "accesstoken" in combined_lower
            or "tokenexpired" in combined_lower
            or "invalid_token" in combined_lower
            or "refreshtoken" in combined_lower
            or "invalid_grant" in combined_lower
            or "invalidgrant" in combined_lower
            or "unauthorized" in combined_lower
            or code_str.startswith("401")
        ):
            raise CloudProviderError("auth_expired", f"阿里云盘登录授权已失效 ({code_str or err_str})")
        if "clientid" in combined_lower or "client_id" in combined_lower or "appid" in combined_lower or "invalid_client" in combined_lower:
            raise CloudProviderError("invalid_app_id", "此 App ID 不可用，请核对后重新输入")
        if code_str in (
            "NotFound.File",
            "NotFound.FileId",
            "NotFound.ParentFileId",
            "NotFound.UploadId",
            "UploadIdNotExist",
        ):
            raise CloudProviderError("not_found", msg_str)
        raise CloudProviderError("provider_error", f"阿里云盘业务接口返回错误：{msg_str}")

    for req_key in required_keys:
        if req_key not in payload or payload[req_key] is None:
            raise CloudProviderError(
                "provider_error",
                f"阿里云盘接口 ({context}) 响应缺少必要字段 {req_key}",
            )
    return payload



class AliyunDriveProviderDriver:
    """AliyunDrive OpenAPI OAuth, QR session, profile, token refresh, and transfer adapter driver."""

    provider_id = "aliyundrivesync"
    AUTH_URL = "https://openapi.alipan.com/oauth/authorize/qrcode"
    TOKEN_URL = "https://openapi.alipan.com/oauth/access_token"
    TRANSFER_BASE = "https://openapi.alipan.com"

    def __init__(self) -> None:
        self._pkce_verifiers: dict[str, str] = {}
        self._pkce_lock = threading.Lock()

    def evict_qr_session_meta(self, qr_code_token: str) -> None:
        if not qr_code_token:
            return
        with self._pkce_lock:
            self._pkce_verifiers.pop(qr_code_token, None)

    def seed_qr_session_meta(self, qr_code_token: str, meta: dict[str, Any]) -> None:
        if not qr_code_token or not isinstance(meta, dict):
            return
        code_verifier = str(meta.get("codeVerifier") or "").strip()
        if code_verifier:
            with self._pkce_lock:
                if qr_code_token in self._pkce_verifiers:
                    existing_v = self._pkce_verifiers.pop(qr_code_token)
                    self._pkce_verifiers[qr_code_token] = existing_v or code_verifier
                else:
                    if len(self._pkce_verifiers) >= 64:
                        self._pkce_verifiers.pop(next(iter(self._pkce_verifiers)))
                    self._pkce_verifiers[qr_code_token] = code_verifier

    def _oauth_urls(self, api_base_overrides: dict[str, str]) -> tuple[str, str]:
        override = api_base_overrides.get("aliyundrivesync")
        if override:
            auth_path = urllib.parse.urlsplit(self.AUTH_URL).path
            token_path = urllib.parse.urlsplit(self.TOKEN_URL).path
            return f"{override}{auth_path}", f"{override}{token_path}"
        return self.AUTH_URL, self.TOKEN_URL

    def _transfer_base(self, api_base_overrides: dict[str, str]) -> str:
        return api_base_overrides.get("aliyundrivesync") or self.TRANSFER_BASE

    def create_transfer_adapter(
        self,
        *,
        api_base_overrides: dict[str, str],
        timeout_sec: float,
        upload_part_bytes: int | None,
        map_http_error: Callable[..., CloudProviderError],
        opener_factory: Callable[[frozenset[tuple[str, str, int]]], urllib.request.OpenerDirector],
    ) -> Any:
        from .adapter import AliyunDriveOpenTransferAdapter
        from .client import DEFAULT_ALIPAN_PART_BYTES

        return AliyunDriveOpenTransferAdapter(
            api_base=self._transfer_base(api_base_overrides),
            timeout_sec=timeout_sec,
            part_bytes=upload_part_bytes or DEFAULT_ALIPAN_PART_BYTES,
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
            if token and qr_url:
                with self._pkce_lock:
                    if len(self._pkce_verifiers) >= 64:
                        self._pkce_verifiers.pop(next(iter(self._pkce_verifiers)))
                    self._pkce_verifiers[token] = code_verifier
                return {
                    "qrCodeToken": token,
                    "qrUrl": qr_url,
                    "expiresInSec": _parse_provider_int(inner.get("expires_in"), field_name="expires_in", default=300),
                    "codeVerifier": code_verifier,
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
        ali_adapter = self.create_transfer_adapter(
            api_base_overrides=api_base_overrides,
            timeout_sec=timeout_sec,
            upload_part_bytes=upload_part_bytes,
            map_http_error=map_http_error,
            opener_factory=opener_factory,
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
        oauth_base = api_base_overrides.get("aliyundrivesync") or self.TRANSFER_BASE
        status_url = f"{oauth_base}/oauth/qrcode/{urllib.parse.quote(qr_code_token, safe='')}/status"
        st_req = urllib.request.Request(
            status_url,
            headers={"Accept": "application/json", "User-Agent": PROVIDER_USER_AGENT},
            method="GET",
        )
        try:
            with _urlopen_transfer(st_req, timeout=timeout_sec, opener=opener) as st_resp:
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

        validate_alipan_api_payload(st_data, context="oauth/qrcode/status", required_keys=("status",))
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
            with _urlopen_transfer(req, timeout=timeout_sec, opener=opener) as resp:
                raw_tok = resp.read(65536)
            data = json.loads(raw_tok.decode("utf-8")) if raw_tok else None
        except urllib.error.HTTPError as exc:
            http_code = exc.code
            err_raw = _read_http_error_body_safe(exc, max_bytes=16384)
            if err_raw:
                try:
                    validate_alipan_api_payload(json.loads(err_raw.decode("utf-8")), context="oauth/access_token")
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
        validate_alipan_api_payload(data, context="oauth/access_token", required_keys=("access_token",))

        if isinstance(data, dict):
            status_str = str(data.get("status") or "").lower()
            if status_str in ("expired", "qrcodeexpired"):
                with self._pkce_lock:
                    self._pkce_verifiers.pop(qr_code_token, None)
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
        adapter.get_default_drive_id(access_token)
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
        _, token_url = self._oauth_urls(api_base_overrides)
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
            with _urlopen_transfer(req_ali, timeout=timeout_sec, opener=opener) as resp_ali:
                raw_ali = resp_ali.read(65536)
            doc_ali = json.loads(raw_ali.decode("utf-8")) if raw_ali else None
        except urllib.error.HTTPError as exc:
            err_raw = _read_http_error_body_safe(exc, max_bytes=16384)
            if err_raw:
                try:
                    validate_alipan_api_payload(
                        json.loads(err_raw.decode("utf-8")),
                        context="oauth/access_token/refresh",
                    )
                except CloudProviderError:
                    raise
                except Exception:
                    pass
            raise map_http_error(exc, err_body_bytes=err_raw) from exc
        except Exception as exc:
            raise map_http_error(exc) from exc

        validate_alipan_api_payload(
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

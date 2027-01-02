"""AliyunDrive Open API payload validation helpers."""

from __future__ import annotations

from typing import Any

from shared.plugin_families.cloudsync.filters import (
    CloudProviderError,
    _invalid_client_code,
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

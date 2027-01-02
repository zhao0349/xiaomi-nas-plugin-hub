"""115 Open API envelope validation and Aliyun OSS v1 signing helpers."""

from __future__ import annotations

import base64
import email.utils
import hashlib
import hmac
import ipaddress
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Any

from shared.plugin_families.cloudsync.filters import (
    CloudProviderError,
    _invalid_client_code,
    _parse_provider_int,
)
from shared.plugin_families.cloudsync.security_bridge import PROVIDER_USER_AGENT
from shared.plugin_families.cloudsync.transfer_http import _validate_provider_transfer_url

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


def _build_oss_v1_url_and_headers(
    *,
    endpoint: str,
    bucket: str,
    object_key: str,
    subresource: str,
    method: str,
    access_key_id: str,
    access_key_secret: str,
    security_token: str,
    content_type: str = "",
    extra_oss_headers: dict[str, str] | None = None,
    allowed_origins: frozenset[tuple[str, str, int]] = frozenset(),
) -> tuple[str, dict[str, str]]:
    ep_norm = endpoint.strip()
    if "://" not in ep_norm:
        ep_norm = f"https://{ep_norm}"
    try:
        parsed = urllib.parse.urlsplit(ep_norm)
        _ = parsed.port
    except ValueError as exc:
        raise CloudProviderError("provider_error", "OSS Endpoint 地址格式非法") from exc
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise CloudProviderError("provider_error", "OSS Endpoint 地址协议或主机名无效")
    _validate_provider_transfer_url(
        f"{parsed.scheme}://{parsed.netloc}/",
        context="115 OSS endpoint",
        allowed_origins=allowed_origins,
    )
    if not bucket or any(ch in bucket for ch in "/\\?#@") or any(ord(ch) <= 32 or ord(ch) == 127 for ch in bucket):
        raise CloudProviderError("provider_error", "OSS Bucket 名称格式非法")
    host_only = (parsed.hostname or "").lower()
    clean_obj = object_key.lstrip("/")
    quoted_obj = urllib.parse.quote(clean_obj, safe="/")

    is_ip_or_local = host_only in ("localhost", "ip6-localhost")
    if not is_ip_or_local:
        try:
            ipaddress.ip_address(host_only)
            is_ip_or_local = True
        except ValueError:
            is_ip_or_local = False

    if is_ip_or_local:
        base_url = f"{parsed.scheme}://{parsed.netloc}/{urllib.parse.quote(bucket, safe='')}/{quoted_obj}"
    else:
        base_url = f"{parsed.scheme}://{bucket}.{parsed.netloc}/{quoted_obj}"
    full_url = f"{base_url}?{subresource}" if subresource else base_url
    _validate_provider_transfer_url(
        full_url,
        context="115 OSS upload",
        allowed_origins=allowed_origins,
    )

    date_gmt = email.utils.formatdate(usegmt=True)
    oss_headers: dict[str, str] = {"x-oss-security-token": security_token}
    for k, v in (extra_oss_headers or {}).items():
        if v:
            oss_headers[k.lower()] = v

    canon_oss = "".join(
        f"{k.lower()}:{v.strip()}\n" for k, v in sorted(oss_headers.items(), key=lambda kv: kv[0].lower())
    )
    canon_res = f"/{bucket}/{clean_obj}" + (f"?{subresource}" if subresource else "")
    string_to_sign = f"{method.upper()}\n\n{content_type}\n{date_gmt}\n{canon_oss}{canon_res}"
    sig = base64.b64encode(
        hmac.new(access_key_secret.encode("utf-8"), string_to_sign.encode("utf-8"), hashlib.sha1).digest()
    ).decode("ascii")

    headers: dict[str, str] = {
        "Date": date_gmt,
        "Authorization": f"OSS {access_key_id}:{sig}",
        "User-Agent": PROVIDER_USER_AGENT,
        **oss_headers,
    }
    if content_type:
        headers["Content-Type"] = content_type
    return full_url, headers


def _parse_oss_initiate_upload_id(xml_bytes: bytes) -> str:
    txt = xml_bytes.decode("utf-8", errors="replace")
    if "<!DOCTYPE" in txt.upper() or "<!ENTITY" in txt.upper():
        raise CloudProviderError("provider_error", "拒绝解析包含 DTD/实体声明的异常 XML 响应")
    try:
        root = ET.fromstring(txt)
    except Exception as exc:
        raise CloudProviderError("provider_error", "无法解析 OSS 分片初始化 XML 响应") from exc
    root_name = root.tag.rsplit("}", 1)[-1]
    if root_name == "Error":
        msg = next((el.text for el in root if el.tag.rsplit("}", 1)[-1] == "Message" and el.text), "OSS Error")
        raise CloudProviderError("provider_error", f"OSS 分片初始化失败：{msg}")
    for el in root.iter():
        if el.tag.rsplit("}", 1)[-1] == "UploadId" and el.text and el.text.strip():
            return el.text.strip()
    raise CloudProviderError("provider_error", "OSS 分片初始化响应缺少 UploadId")

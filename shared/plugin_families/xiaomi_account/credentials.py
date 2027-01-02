"""Xiaomi account cURL and manual credential parsing helpers."""

from __future__ import annotations

import re
import shlex
import urllib.parse
import uuid
from typing import Any

from .common import (
    XiaomiAuthError,
    _is_account_host,
)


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


def _normalize_credential_value(raw: Any, *, prefix: str = "") -> str:
    value = str(raw or "").strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        value = value[1:-1].strip()
    if prefix and value.lower().startswith(f"{prefix.lower()}="):
        value = value.split("=", 1)[1].strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1].strip()
    if "%" in value and re.search(r"%[0-9a-fA-F]{2}", value):
        decoded = urllib.parse.unquote(value)
        if not re.search(r"[\s\x00-\x1f\x7f]", decoded):
            value = decoded
    return value


def parse_curl_or_manual_credentials(
    payload: dict[str, Any],
    *,
    require_pass_token: bool = False,
    default_origin: str = "",
) -> dict[str, Any]:
    """Parse DevTools cURL text (bash/PowerShell/cmd) or explicit manual credentials."""
    curl_text = str(payload.get("curlText") or "").strip()
    user_id = _normalize_credential_value(payload.get("userId"), prefix="userId")
    pass_token = _normalize_credential_value(payload.get("passToken"), prefix="passToken")
    device_id = _normalize_credential_value(payload.get("deviceId"), prefix="deviceId")
    trust_token = _normalize_credential_value(payload.get("trustDeviceAuthToken"), prefix="trust_device_auth_token")
    service_token = _normalize_credential_value(payload.get("serviceToken"), prefix="serviceToken")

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
            .replace("^%", "%")
            .replace("^&", "&")
            .replace("^|", "|")
            .replace("^<", "<")
            .replace("^>", ">")
            .replace("^^", "^")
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
            raise XiaomiAuthError("CREDENTIALS_PARSE_FAILED", "未能从粘贴的 cURL 命令中识别出 Cookie 字段", 400)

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

        user_id = user_id or _normalize_credential_value(extracted.get("userId", ""))
        pass_token = pass_token or _normalize_credential_value(extracted.get("passToken", ""))
        device_id = device_id or _normalize_credential_value(extracted.get("deviceId", ""))
        trust_token = trust_token or _normalize_credential_value(extracted.get("trust_device_auth_token", ""))
        if not from_account_only:
            service_token = service_token or _normalize_credential_value(extracted.get("serviceToken", ""))

    if not user_id or not re.fullmatch(r"\d{4,20}", user_id):
        raise XiaomiAuthError("CREDENTIALS_INVALID", "请提供有效的数字 userId", 400)
    if require_pass_token:
        if not pass_token or pass_token.upper() == "EXPIRED":
            raise XiaomiAuthError(
                "CREDENTIALS_INVALID",
                "请提供有效的 userId 与 passToken（或粘贴包含 passToken 的 cURL 命令）",
                400,
            )
    elif not pass_token and not service_token:
        raise XiaomiAuthError("CREDENTIALS_INVALID", "请至少提供 passToken（推荐）或有效的 i.mi.com serviceToken", 400)
    if pass_token and pass_token.upper() == "EXPIRED":
        raise XiaomiAuthError("CREDENTIALS_INVALID", "导入的 passToken 已失效（EXPIRED）", 400)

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
        "origin": default_origin,
        "userId": user_id,
        "cUserId": account_cookies.get("cUserId", ""),
        "deviceId": final_device,
        "accountCookies": account_cookies,
        "cloudCookies": cloud_cookies,
        "loginMethod": "import",
    }

"""First-party zero-trust backend for 115sync and aliyundrivesync workbenches.

Implements the authoritative contracts from docs/HANDOFF.md and docs/SECURITY_ARCHITECTURE.md:
1. Account ownership & strict `(provider_id, account_id)` namespace isolation for tasks, checkpoints,
   logs, directory caches, incremental manifests, and managed partial artifacts. Unattributed legacy
   records are quarantined and never exposed or scheduled.
2. In-memory App ID verify-before-save: candidate App ID is verified against the provider's official
   OAuth device-code initiation flow BEFORE overwriting savedAppId. Invalid IDs or network timeouts
   never clobber existing configuration or active account sessions. Replacing a saved App ID pauses
   active transfers and saves checkpoints first; if pausing fails, replacement aborts cleanly.
3. Two-level logout (`wipeLocalData: false | true`):
   - Level 1 (normal logout): freezes new schedules, fences off old worker epochs, pauses active/queued
     tasks with persisted checkpoints, invalidates local tokens/QR sessions, keeps savedAppId and
     per-account checkpoints so Account A can resume on re-login while Account B sees nothing of A.
   - Level 2 (wipe current account): summarizes `completedPaths` (NAS & CLOUD), stops tasks, deletes
     ONLY tracked partial artifacts/caches/manifests/checkpoints/tasks owned by `(provider_id, account_id)`
     without touching completed NAS/Cloud files, shared directories, savedAppId, or other accounts.
     Partial cleanup failures preserve account binding for `continue_cleanup` retry until 100% cleaned.
4. Zero-trust path sandboxing via `DataPoolSandbox` (`/nas/pool0/<owner>` & `/MiShare/...`) and `0600`
   atomic state persistence without ever echoing OAuth tokens to the frontend.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import socket
import stat
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http import HTTPStatus
from pathlib import Path
from typing import Any, Callable, Protocol

from ..security import (
    DataPoolSandbox,
    SecurityBoundaryError,
    ZeroTrustPluginHTTPServer,
    ZeroTrustPluginRequestHandler,
    atomic_write_private_bytes,
    atomic_write_private_json,
    ensure_private_dir,
    read_private_json,
    read_regular_file_bytes,
)


VALID_PROVIDERS = ("115sync", "aliyundrivesync")
VALID_DIRECTIONS = ("upload", "download")
VALID_SCHEDULES = ("manual", "1h", "6h", "24h")
SCHEDULE_INTERVAL_SECONDS: dict[str, int] = {
    "1h": 3600,
    "6h": 21600,
    "24h": 86400,
}
TRANSFER_CHUNK_BYTES = 65536
APP_ID_FORMAT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{3,63}$")
SAFE_ACCOUNT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@-]{1,127}$")


class CloudProviderError(RuntimeError):
    """Structured error from the upstream cloud provider OAuth / API gateway."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        # reason in {"invalid_app_id", "network_error", "auth_expired", "qr_expired", "provider_error"}
        self.reason = reason
        self.message = message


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
            or "unauthorized" in combined_lower
            or code_str.startswith("401")
        ):
            raise CloudProviderError("auth_expired", f"阿里云盘登录授权已失效 ({code_str or err_str})")
        if "clientid" in combined_lower or "client_id" in combined_lower or "appid" in combined_lower or "invalid_client" in combined_lower:
            raise CloudProviderError("invalid_app_id", "此 App ID 不可用，请核对后重新输入")
        if code_str in ("NotFound.File", "NotFound.FileId", "NotFound.ParentFileId"):
            raise CloudProviderError("not_found", msg_str)
        raise CloudProviderError("provider_error", f"阿里云盘业务接口返回错误：{msg_str}")

    for req_key in required_keys:
        if req_key not in payload or payload[req_key] is None:
            raise CloudProviderError(
                "provider_error",
                f"阿里云盘接口 ({context}) 响应缺少必要字段 {req_key}",
            )
    return payload


class CloudProviderGateway(Protocol):
    """Pluggable OAuth device-flow, health probe, and resumable transfer gateway (never fakes OAuth/transfer)."""

    def verify_and_start_device_auth(self, provider_id: str, app_id: str) -> dict[str, Any]:
        """Verify candidate App ID with official OAuth device endpoint and return QR session metadata.

        Must return `{"qrCodeToken": str, "qrUrl": str, "expiresInSec": int}` or raise `CloudProviderError`
        with `reason="invalid_app_id"` or `reason="network_error"`.
        """

    def poll_device_auth(
        self,
        provider_id: str,
        app_id: str,
        qr_code_token: str,
    ) -> dict[str, Any]:
        """Poll pending device QR session.

        Returns one of:
        - `{"status": "pending"}`
        - `{"status": "expired"}`
        - `{"status": "authorized", "accountId": str, "accountName": str, "quotaUsedText": str,
            "quotaTotalText": str, "accessToken": str, "refreshToken": str}`
        or raises `CloudProviderError`.
        """

    def probe_account_health(
        self,
        provider_id: str,
        app_id: str,
        access_token: str,
    ) -> dict[str, Any]:
        """Verify active account token & App ID validity against provider API."""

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
    ) -> dict[str, Any]:
        """Execute a real resumable upload or download batch with 64 KiB streaming buffers."""


def _collect_local_regular_files(host_nas_dir: Path) -> list[tuple[str, Path, int]]:
    save_root = host_nas_dir.resolve()
    if not save_root.exists():
        return []
    root_st = os.lstat(save_root)
    if stat.S_ISLNK(root_st.st_mode) or not stat.S_ISDIR(root_st.st_mode):
        raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "本地同步源目录存在非法符号链接")

    collected: list[tuple[str, Path, int]] = []

    def _walk(cur_dir: Path, rel_prefix: str) -> None:
        for child in sorted(cur_dir.iterdir(), key=lambda p: p.name):
            name = child.name
            if name.startswith(".") and (name.endswith(".part") or name.endswith(".tmp")):
                continue
            lst = os.lstat(child)
            if stat.S_ISLNK(lst.st_mode):
                raise SecurityBoundaryError("SYMLINK_FORBIDDEN", f"拒绝同步符号链接节点: {name}")
            rel_posix = f"{rel_prefix}/{name}" if rel_prefix else name
            if stat.S_ISDIR(lst.st_mode):
                _walk(child, rel_posix)
            elif stat.S_ISREG(lst.st_mode):
                collected.append((rel_posix, child, int(lst.st_size)))

    _walk(save_root, "")
    return collected


class RealHttpCloudProviderGateway:
    """Production HTTPS gateway calling official 115 / AliyunDrive OAuth & file transfer endpoints.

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
    TRANSFER_ROUTES: dict[str, dict[str, str]] = {
        "115sync": {
            "health": "/open/user/info",
            "list": "/open/ufile/files",
            "upload_chunk": "/open/upload/chunk",
            "upload_complete": "/open/upload/complete",
            "download": "/open/ufile/download",
        },
        "aliyundrivesync": {
            "health": "/adrive/v1.0/user/getDriveInfo",
            "list": "/adrive/v1.0/openFile/list",
            "upload_chunk": "/adrive/v1.0/openFile/upload_chunk",
            "upload_complete": "/adrive/v1.0/openFile/complete",
            "download": "/adrive/v1.0/openFile/download",
        },
    }

    def __init__(
        self,
        timeout_sec: float = 8.0,
        api_base_overrides: dict[str, str] | None = None,
    ) -> None:
        self.timeout_sec = timeout_sec
        self.api_base_overrides = {
            k: v.rstrip("/") for k, v in (api_base_overrides or {}).items() if v
        }

    def _oauth_urls(self, provider_id: str) -> tuple[str, str]:
        override = self.api_base_overrides.get(provider_id)
        if override:
            default_auth, default_token = self.ENDPOINTS[provider_id]
            auth_path = urllib.parse.urlsplit(default_auth).path
            token_path = urllib.parse.urlsplit(default_token).path
            return f"{override}{auth_path}", f"{override}{token_path}"
        return self.ENDPOINTS[provider_id]

    def _transfer_base(self, provider_id: str) -> str:
        return self.api_base_overrides.get(provider_id) or self.TRANSFER_BASES[provider_id]

    @staticmethod
    def _map_http_error(exc: Exception) -> CloudProviderError:
        if isinstance(exc, CloudProviderError):
            return exc
        if isinstance(exc, urllib.error.HTTPError):
            try:
                err_body = exc.read(8192).decode("utf-8", errors="ignore").lower()
            finally:
                exc.close()
            if "client_id" in err_body or "invalid_app" in err_body or "app_id" in err_body:
                return CloudProviderError("invalid_app_id", "此 App ID 不可用，请核对后重新输入")
            if exc.code in (401, 403):
                return CloudProviderError("auth_expired", "登录授权已过期，请重新扫码授权")
            return CloudProviderError("network_error", f"远端云盘接口响应异常 (HTTP {exc.code})")
        return CloudProviderError("network_error", "暂时无法连接远端云盘服务")

    def verify_and_start_device_auth(self, provider_id: str, app_id: str) -> dict[str, Any]:
        auth_url, _ = self._oauth_urls(provider_id)
        payload = urllib.parse.urlencode({"client_id": app_id, "scope": "user:base,file:all:read,file:all:write"}).encode(
            "utf-8"
        )
        req = urllib.request.Request(
            auth_url,
            data=payload,
            headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                data = json.loads(resp.read(65536).decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                err_body = exc.read(8192).decode("utf-8", errors="ignore").lower()
            finally:
                exc.close()
            if exc.code in (400, 401, 403, 404) or "invalid" in err_body or "client_id" in err_body:
                raise CloudProviderError("invalid_app_id", "此 App ID 不可用，请核对后重新输入") from exc
            raise CloudProviderError("network_error", "暂时无法验证，请重试") from exc
        except Exception as exc:
            raise CloudProviderError("network_error", "暂时无法验证，请重试") from exc

        if isinstance(data, dict):
            err_code = str(data.get("code") or data.get("error") or "").lower()
            if err_code and err_code not in ("0", "200", "ok"):
                raise CloudProviderError("invalid_app_id", "此 App ID 不可用，请核对后重新输入")
            inner = data.get("data") if isinstance(data.get("data"), dict) else data
            token = str(inner.get("uid") or inner.get("sid") or inner.get("device_code") or "").strip()
            qr_url = str(inner.get("qrcode") or inner.get("qrCodeUrl") or "").strip()
            if token and qr_url:
                return {
                    "qrCodeToken": token,
                    "qrUrl": qr_url,
                    "expiresInSec": int(inner.get("expires_in") or 300),
                }
        raise CloudProviderError("invalid_app_id", "此 App ID 不可用，请核对后重新输入")

    def poll_device_auth(
        self,
        provider_id: str,
        app_id: str,
        qr_code_token: str,
    ) -> dict[str, Any]:
        _, token_url = self._oauth_urls(provider_id)
        payload = urllib.parse.urlencode(
            {"client_id": app_id, "code": qr_code_token, "grant_type": "urn:ietf:params:oauth:grant-type:device_code"}
        ).encode("utf-8")
        req = urllib.request.Request(
            token_url,
            data=payload,
            headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                data = json.loads(resp.read(65536).decode("utf-8"))
        except urllib.error.HTTPError as exc:
            exc.close()
            if exc.code in (400, 401):
                return {"status": "pending"}
            raise CloudProviderError("network_error", "暂时无法连接远端授权服务") from exc
        except Exception as exc:
            raise CloudProviderError("network_error", "暂时无法连接远端授权服务") from exc

        if isinstance(data, dict):
            status_str = str(data.get("status") or "").lower()
            if status_str in ("expired", "qrcodeexpired"):
                return {"status": "expired"}
            access_tok = str(data.get("access_token") or "").strip()
            acct_id = str(data.get("user_id") or "").strip()
            if access_tok and acct_id:
                return {
                    "status": "authorized",
                    "accountId": acct_id,
                    "accountName": str(data.get("user_name") or acct_id),
                    "quotaUsedText": "已授权",
                    "quotaTotalText": "云端配额已连接",
                    "accessToken": access_tok,
                    "refreshToken": str(data.get("refresh_token") or ""),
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
        base = self._transfer_base(provider_id)
        route = self.TRANSFER_ROUTES[provider_id]["health"]
        method = "POST" if provider_id == "aliyundrivesync" else "GET"
        body = b"{}" if method == "POST" else None
        headers = {
            "Authorization": f"Bearer {access_token}",
            "X-Client-Id": app_id,
            "Accept": "application/json",
            "User-Agent": "XiaomiNASPluginHub/1.0",
        }
        if body is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            f"{base}{route}",
            data=body,
            headers=headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                raw = resp.read(32768)
            parsed = json.loads(raw.decode("utf-8")) if raw else None
            if provider_id == "115sync":
                info = validate_115_api_envelope(parsed, context="user/info")
                if not isinstance(info, dict):
                    raise CloudProviderError("provider_error", "115 用户健康探针缺少对象负载")
            else:
                checked = validate_alipan_api_payload(
                    parsed,
                    context="user/getDriveInfo",
                    required_keys=("default_drive_id",),
                )
                if not str(checked.get("default_drive_id") or "").strip():
                    raise CloudProviderError("provider_error", "阿里云盘健康探针未返回有效 default_drive_id")
        except Exception as exc:
            raise self._map_http_error(exc) from exc
        return {"ok": True}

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
    ) -> dict[str, Any]:
        if not app_id or not access_token:
            raise CloudProviderError("auth_expired", "登录授权已失效，无法执行同步任务")
        base = self._transfer_base(provider_id)
        routes = self.TRANSFER_ROUTES[provider_id]
        common_headers = {
            "Authorization": f"Bearer {access_token}",
            "X-Client-Id": app_id,
            "Accept": "application/json",
            "User-Agent": "XiaomiNASPluginHub/1.0",
        }

        def _validate_step_json(raw_bytes: bytes, *, step_name: str, alipan_required: tuple[str, ...] = ()) -> Any:
            if not raw_bytes:
                raise CloudProviderError("provider_error", f"云盘接口 ({step_name}) 返回了空响应体")
            parsed_step = json.loads(raw_bytes.decode("utf-8"))
            if provider_id == "115sync":
                return validate_115_api_envelope(
                    parsed_step,
                    context=step_name,
                    allow_empty_list_when_zero_count=(step_name == "ufile/files"),
                )
            return validate_alipan_api_payload(
                parsed_step,
                context=step_name,
                required_keys=alipan_required,
            )

        if direction == "upload":
            local_entries = _collect_local_regular_files(host_nas_dir)
            total_bytes = sum(sz for _, _, sz in local_entries)
            global_cursor = 0
            committed_meta: list[dict[str, Any]] = []

            for rel_posix, file_path, file_size in local_entries:
                local_start = max(0, min(file_size, int(resume_offset_bytes) - global_cursor))
                hasher = hashlib.sha256()
                with file_path.open("rb") as fh:
                    pos = 0
                    while pos < local_start:
                        skip_buf = fh.read(min(TRANSFER_CHUNK_BYTES, local_start - pos))
                        if not skip_buf:
                            break
                        hasher.update(skip_buf)
                        pos += len(skip_buf)

                    while pos < file_size:
                        pct_before = int((global_cursor + pos) * 100 // max(1, total_bytes))
                        if not progress_callback(pct_before, global_cursor + pos, False):
                            return {"aborted": True, "offsetBytes": global_cursor + pos}
                        chunk = fh.read(TRANSFER_CHUNK_BYTES)
                        if not chunk:
                            break
                        hasher.update(chunk)
                        chunk_req = urllib.request.Request(
                            f"{base}{routes['upload_chunk']}",
                            data=chunk,
                            headers={
                                **common_headers,
                                "Content-Type": "application/octet-stream",
                                "X-Cloud-Path": urllib.parse.quote(cloud_path),
                                "X-File-Relpath": urllib.parse.quote(rel_posix),
                                "Content-Range": f"bytes {pos}-{pos + len(chunk) - 1}/{file_size}",
                            },
                            method="PUT",
                        )
                        try:
                            with urllib.request.urlopen(chunk_req, timeout=self.timeout_sec) as resp:
                                raw_chunk = resp.read(16384)
                            if raw_chunk:
                                _validate_step_json(raw_chunk, step_name="upload/chunk")
                        except Exception as exc:
                            raise self._map_http_error(exc) from exc
                        pos += len(chunk)
                        pct_after = int((global_cursor + pos) * 100 // max(1, total_bytes))
                        if not progress_callback(min(99, pct_after), global_cursor + pos, False):
                            return {"aborted": True, "offsetBytes": global_cursor + pos}

                committed_meta.append(
                    {"name": rel_posix, "size": file_size, "sha256": hasher.hexdigest()}
                )
                global_cursor += file_size

            if not progress_callback(100, total_bytes, False):
                return {"aborted": True, "offsetBytes": total_bytes}
            commit_body = json.dumps(
                {"cloudPath": cloud_path, "files": committed_meta}, ensure_ascii=False
            ).encode("utf-8")
            commit_req = urllib.request.Request(
                f"{base}{routes['upload_complete']}",
                data=commit_body,
                headers={**common_headers, "Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(commit_req, timeout=self.timeout_sec) as resp:
                    raw_commit_bytes = resp.read(65536)
                commit_data = _validate_step_json(
                    raw_commit_bytes,
                    step_name="upload/complete",
                    alipan_required=("file_id",),
                )
            except Exception as exc:
                raise self._map_http_error(exc) from exc
            if provider_id == "115sync" and not isinstance(commit_data, dict):
                raise CloudProviderError("provider_error", "115 上传完成回执缺少有效文件元数据")

            progress_callback(100, total_bytes, True)
            return {"completed": True, "transferredBytes": total_bytes}

        # direction == "download"
        list_url = f"{base}{routes['list']}?path={urllib.parse.quote(cloud_path)}"
        list_req = urllib.request.Request(list_url, headers=common_headers, method="GET")
        try:
            with urllib.request.urlopen(list_req, timeout=self.timeout_sec) as resp:
                raw_list_bytes = resp.read(262144)
            validated_list = _validate_step_json(
                raw_list_bytes,
                step_name="ufile/files" if provider_id == "115sync" else "openFile/list",
                alipan_required=("items",),
            )
        except Exception as exc:
            raise self._map_http_error(exc) from exc

        if provider_id == "115sync":
            if isinstance(validated_list, list):
                items_raw = validated_list
            elif isinstance(validated_list, dict) and isinstance(validated_list.get("files"), list):
                items_raw = validated_list["files"]
            else:
                raise CloudProviderError("provider_error", "115 文件列表缺少明确的数组结构")
        else:
            if not isinstance(validated_list, dict) or not isinstance(validated_list.get("items"), list):
                raise CloudProviderError("provider_error", "阿里云盘文件列表缺少明确的 items 数组")
            items_raw = validated_list["items"]
        remote_entries: list[dict[str, Any]] = []
        for item in items_raw:
            if not isinstance(item, dict):
                continue
            rel_name = str(item.get("name") or "").strip().lstrip("/")
            if not rel_name or "\x00" in rel_name or "\\" in rel_name:
                raise SecurityBoundaryError("CLOUD_PATH_TRAVERSAL_DENIED", "远端文件名称非法")
            rel_p = Path(rel_name)
            if rel_p.is_absolute() or ".." in rel_p.parts or not rel_p.parts:
                raise SecurityBoundaryError("CLOUD_PATH_TRAVERSAL_DENIED", "远端文件路径包含越权路径段")
            remote_entries.append(
                {
                    "relPosix": rel_p.as_posix(),
                    "size": max(0, int(item.get("size") or 0)),
                    "sha256": str(item.get("sha256") or "").strip().lower(),
                    "downloadUrl": str(item.get("downloadUrl") or "").strip(),
                }
            )
        remote_entries.sort(key=lambda e: str(e["relPosix"]))
        total_bytes = sum(int(e["size"]) for e in remote_entries)
        if not remote_entries:
            progress_callback(100, 0, True)
            return {"completed": True, "transferredBytes": 0}

        save_root = host_nas_dir.resolve()
        save_root.mkdir(parents=True, exist_ok=True)
        global_cursor = 0
        for entry in remote_entries:
            rel_posix = str(entry["relPosix"])
            f_size = int(entry["size"])
            expected_sha = str(entry["sha256"])
            rel_obj = Path(rel_posix)

            walk_dir = save_root
            for seg in rel_obj.parts[:-1]:
                walk_dir = walk_dir / seg
                if walk_dir.exists() or walk_dir.is_symlink():
                    st_dir = os.lstat(walk_dir)
                    if stat.S_ISLNK(st_dir.st_mode) or not stat.S_ISDIR(st_dir.st_mode):
                        raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "目标子目录包含非法符号链接")
                else:
                    walk_dir.mkdir(parents=True, exist_ok=True)

            dest_file = walk_dir / rel_obj.parts[-1]
            if dest_file.exists() or dest_file.is_symlink():
                st_dest = os.lstat(dest_file)
                if stat.S_ISLNK(st_dest.st_mode):
                    raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "目标文件包含非法符号链接")

            desired_in_file = max(0, min(f_size, int(resume_offset_bytes) - global_cursor))
            if desired_in_file >= f_size and dest_file.is_file() and dest_file.stat().st_size == f_size:
                global_cursor += f_size
                continue

            part_path = partial_file_factory(rel_posix)
            if part_path.is_symlink():
                raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "断点分片文件包含非法符号链接")
            if part_path.is_file():
                local_start = min(desired_in_file, int(part_path.stat().st_size), f_size)
            else:
                local_start = 0

            pct_init = int((global_cursor + local_start) * 100 // max(1, total_bytes))
            if not progress_callback(min(99, pct_init), global_cursor + local_start, False):
                return {"aborted": True, "offsetBytes": global_cursor + local_start}

            dl_url = entry["downloadUrl"] or (
                f"{base}{routes['download']}?cloudPath={urllib.parse.quote(cloud_path)}&file={urllib.parse.quote(rel_posix)}"
            )
            dl_headers = dict(common_headers)
            if local_start > 0:
                dl_headers["Range"] = f"bytes={local_start}-"
            dl_req = urllib.request.Request(dl_url, headers=dl_headers, method="GET")

            try:
                with urllib.request.urlopen(dl_req, timeout=self.timeout_sec) as resp:
                    write_offset = local_start if getattr(resp, "status", 200) == 206 else 0
                    fd = os.open(part_path, os.O_WRONLY | os.O_CREAT, 0o600)
                    with os.fdopen(fd, "r+b") as pfh:
                        pfh.seek(write_offset)
                        pfh.truncate(write_offset)
                        cur_pos = write_offset
                        while True:
                            chunk = resp.read(TRANSFER_CHUNK_BYTES)
                            if not chunk:
                                break
                            pfh.write(chunk)
                            cur_pos += len(chunk)
                            pct_cur = int((global_cursor + cur_pos) * 100 // max(1, total_bytes))
                            if not progress_callback(min(99, pct_cur), global_cursor + cur_pos, False):
                                pfh.flush()
                                return {"aborted": True, "offsetBytes": global_cursor + cur_pos}
                        pfh.flush()
            except SecurityBoundaryError:
                raise
            except Exception as exc:
                raise self._map_http_error(exc) from exc

            # Stream-verify downloaded .part file in bounded 64 KiB buffers before atomic replace
            verify_hasher = hashlib.sha256()
            verified_len = 0
            with part_path.open("rb") as vfh:
                while True:
                    vbuf = vfh.read(TRANSFER_CHUNK_BYTES)
                    if not vbuf:
                        break
                    verify_hasher.update(vbuf)
                    verified_len += len(vbuf)
            if verified_len != f_size:
                raise CloudProviderError(
                    "network_error",
                    f"下载文件大小不完整 ({verified_len}/{f_size} B)，已保留断点供后续重试",
                )
            if expected_sha and verify_hasher.hexdigest().lower() != expected_sha:
                raise CloudProviderError("network_error", "下载文件 SHA-256 校验不一致")
            if dest_file.is_symlink():
                raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "目标文件被替换为非法符号链接")
            os.replace(part_path, dest_file)
            global_cursor += f_size

        if not progress_callback(100, total_bytes, False):
            return {"aborted": True, "offsetBytes": total_bytes}
        progress_callback(100, total_bytes, True)
        return {"completed": True, "transferredBytes": total_bytes}


def normalize_cloud_remote_path(raw_path: str) -> str:
    if not isinstance(raw_path, str):
        raise SecurityBoundaryError("INVALID_CLOUD_PATH", "云端目录路径必须为字符串", int(HTTPStatus.BAD_REQUEST))
    trimmed = raw_path.strip()
    if not trimmed or "\x00" in trimmed or "\\" in trimmed or not trimmed.startswith("/"):
        raise SecurityBoundaryError(
            "INVALID_CLOUD_PATH",
            "云端目录路径必须以 / 开头且不包含非法字符",
            int(HTTPStatus.BAD_REQUEST),
        )
    parts = [seg for seg in trimmed.split("/") if seg != ""]
    if any(seg in (".", "..") for seg in parts):
        raise SecurityBoundaryError("CLOUD_PATH_TRAVERSAL_DENIED", "云端路径禁止包含路径穿越段 (..)")
    return "/" + "/".join(parts) if parts else "/"


class CloudSyncBackend:
    """Account-isolated, checkpoint-safe cloud sync backend for 115sync or aliyundrivesync."""

    def __init__(
        self,
        *,
        provider_id: str,
        state_dir: Path,
        pool_mount: Path,
        owner_id: str = "u10001",
        gateway: CloudProviderGateway | None = None,
        wall_clock: Callable[[], float] = time.time,
        artifact_remover: Callable[[Path], None] | None = None,
        checkpoint_saver_hook: Callable[[str], None] | None = None,
        start_workers: bool = True,
        scheduler_poll_sec: float = 1.0,
    ) -> None:
        if provider_id not in VALID_PROVIDERS:
            raise ValueError(f"Unsupported cloud sync provider: {provider_id!r}")
        self.provider_id = provider_id
        self.state_dir = ensure_private_dir(state_dir, mode=0o700)
        self.state_file = self.state_dir / "cloudsync-state.json"
        self.sandbox = DataPoolSandbox(pool_mount=pool_mount, owner_id=owner_id)
        self.gateway: CloudProviderGateway = gateway or RealHttpCloudProviderGateway()
        self.wall_clock = wall_clock
        self._artifact_remover = artifact_remover or (lambda p: p.unlink(missing_ok=True))
        self._checkpoint_saver_hook = checkpoint_saver_hook
        self._lock = threading.RLock()
        self._job_queue: list[tuple[int, str, str, int]] = []
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._scheduler_poll_sec = max(0.05, float(scheduler_poll_sec))
        self._worker_thread: threading.Thread | None = None
        self._scheduler_thread: threading.Thread | None = None
        self._state = self._load_and_sanitize_state()
        if start_workers:
            self.start_background_workers()

    def start_background_workers(self) -> None:
        with self._lock:
            self._stop_event.clear()
            if self._worker_thread is None or not self._worker_thread.is_alive():
                self._worker_thread = threading.Thread(
                    target=self._worker_loop,
                    name=f"{self.provider_id}-transfer-worker",
                    daemon=True,
                )
                self._worker_thread.start()
            if self._scheduler_thread is None or not self._scheduler_thread.is_alive():
                self._scheduler_thread = threading.Thread(
                    target=self._scheduler_loop,
                    name=f"{self.provider_id}-scheduler",
                    daemon=True,
                )
                self._scheduler_thread.start()

    def close(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        cur = threading.current_thread()
        for th in (self._worker_thread, self._scheduler_thread):
            if th is not None and th.is_alive() and th is not cur:
                th.join(timeout=2.0)

    @staticmethod
    def _account_storage_slug(account_id: str) -> str:
        digest = hashlib.sha256(account_id.encode("utf-8")).hexdigest()[:24]
        prefix = re.sub(r"[^A-Za-z0-9_-]", "_", account_id)[:24]
        return f"{prefix}-{digest}"

    def _account_work_dir(self, account_id: str) -> Path:
        return ensure_private_dir(
            self.state_dir / "accounts" / self._account_storage_slug(account_id),
            mode=0o700,
        )

    def _load_and_sanitize_state(self) -> dict[str, Any]:
        default_state: dict[str, Any] = {
            "providerId": self.provider_id,
            "savedAppId": "",
            "activeAccountId": None,
            "sessionEpoch": 1,
            "pendingQr": None,
            "exceptionType": None,
            "accounts": {},
            "quarantinedRecords": [],
        }
        loaded = read_private_json(self.state_file, default=None)
        if not isinstance(loaded, dict):
            return default_state

        merged = dict(default_state)
        merged["savedAppId"] = str(loaded.get("savedAppId") or "").strip()
        merged["sessionEpoch"] = max(1, int(loaded.get("sessionEpoch") or 1))
        merged["pendingQr"] = loaded.get("pendingQr") if isinstance(loaded.get("pendingQr"), dict) else None
        exc_type = loaded.get("exceptionType")
        merged["exceptionType"] = (
            exc_type if exc_type in ("app_id_invalid", "auth_expired", "network_unreachable") else None
        )

        # Quarantine any legacy/unattributed top-level tasks that lack a verified account namespace
        quarantined = list(loaded.get("quarantinedRecords") or [])
        legacy_tasks = loaded.get("tasks")
        if isinstance(legacy_tasks, list) and legacy_tasks:
            for item in legacy_tasks:
                quarantined.append({"quarantinedAt": int(self.wall_clock()), "record": item})
        merged["quarantinedRecords"] = quarantined

        raw_accounts = loaded.get("accounts")
        clean_accounts: dict[str, dict[str, Any]] = {}
        if isinstance(raw_accounts, dict):
            for acct_id, acct_data in raw_accounts.items():
                if (
                    isinstance(acct_id, str)
                    and SAFE_ACCOUNT_ID_RE.fullmatch(acct_id)
                    and isinstance(acct_data, dict)
                    and acct_data.get("providerId") in (None, self.provider_id)
                ):
                    clean_accounts[acct_id] = acct_data
                else:
                    quarantined.append({"quarantinedAt": int(self.wall_clock()), "record": acct_data})
        merged["accounts"] = clean_accounts

        active_id = loaded.get("activeAccountId")
        merged["activeAccountId"] = active_id if isinstance(active_id, str) and active_id in clean_accounts else None
        return merged

    def _persist_locked(self) -> None:
        atomic_write_private_json(self.state_file, self._state, mode=0o600)

    def current_epoch(self) -> int:
        with self._lock:
            return int(self._state["sessionEpoch"])

    @staticmethod
    def _collect_completed_paths(acct: dict[str, Any]) -> list[dict[str, str]]:
        seen: set[tuple[str, str]] = set()
        result: list[dict[str, str]] = []

        def _add(side: str, path_val: str) -> None:
            key = (side, path_val)
            if path_val and key not in seen:
                seen.add(key)
                result.append({"side": side, "path": path_val})

        for item in acct.get("completedPaths") or []:
            if isinstance(item, dict) and item.get("side") in ("NAS", "CLOUD") and isinstance(item.get("path"), str):
                _add(str(item["side"]), item["path"])
        for task in acct.get("tasks") or []:
            if isinstance(task, dict) and (task.get("serverConfirmedCompleted") or task.get("hasCompletedHistory")):
                if isinstance(task.get("nasPath"), str):
                    _add("NAS", task["nasPath"])
                if isinstance(task.get("cloudPath"), str):
                    _add("CLOUD", task["cloudPath"])
        return result

    @staticmethod
    def _public_task_view(task: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": task["id"],
            "accountId": task["accountId"],
            "name": task["name"],
            "direction": task["direction"],
            "nasPath": task["nasPath"],
            "cloudPath": task["cloudPath"],
            "schedule": task["schedule"],
            "percent": int(task.get("percent", 0)),
            "serverConfirmedCompleted": bool(task.get("serverConfirmedCompleted", False)),
            "status": task.get("status", "paused"),
            "lastRunText": task.get("lastRunText", "等待调度"),
            "checkpointOffsetBytes": int(task.get("checkpointOffsetBytes", 0)),
        }

    def _public_account_view(self, acct: dict[str, Any]) -> dict[str, Any]:
        # Strictly strip OAuth accessToken / refreshToken before returning to untrusted frontend!
        return {
            "accountId": acct["accountId"],
            "accountName": acct["accountName"],
            "quotaUsedText": acct.get("quotaUsedText", "0 B"),
            "quotaTotalText": acct.get("quotaTotalText", "--"),
            "completedPaths": self._collect_completed_paths(acct),
        }

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            saved_app_id = str(self._state.get("savedAppId") or "")
            active_id = self._state.get("activeAccountId")
            exc_type = self._state.get("exceptionType")
            pending_qr = self._state.get("pendingQr")
            now = int(self.wall_clock())

            active_acct_view: dict[str, Any] | None = None
            active_tasks_view: list[dict[str, Any]] = []
            cleanup_incomplete = False
            if isinstance(active_id, str) and active_id in self._state["accounts"]:
                acct = self._state["accounts"][active_id]
                active_acct_view = self._public_account_view(acct)
                active_tasks_view = [self._public_task_view(t) for t in acct.get("tasks", [])]
                cleanup_incomplete = bool(acct.get("cleanupPendingArtifacts"))

            if exc_type:
                phase = "exception"
            elif active_acct_view is not None:
                phase = "connected"
            elif saved_app_id:
                phase = "qr_connecting"
            else:
                phase = "unconfigured"

            qr_expired = False
            qr_token = ""
            qr_url = ""
            if isinstance(pending_qr, dict) and pending_qr.get("appId") == saved_app_id:
                qr_token = str(pending_qr.get("qrCodeToken") or "")
                qr_url = str(pending_qr.get("qrUrl") or "")
                exp_at = int(pending_qr.get("expiresAt") or 0)
                qr_expired = bool(exp_at and exp_at < now)

            return {
                "ok": True,
                "providerId": self.provider_id,
                "phase": phase,
                "savedAppId": saved_app_id,
                "qrCodeToken": qr_token,
                "qrUrl": qr_url,
                "qrExpired": qr_expired,
                "activeAccount": active_acct_view,
                "tasks": active_tasks_view,
                "exceptionType": exc_type,
                "reconciliationStatus": (
                    "confirmed_connected" if active_acct_view is not None else "confirmed_logged_out"
                ),
                "cleanupIncomplete": cleanup_incomplete,
            }

    def _pause_and_checkpoint_account_locked(self, account_id: str) -> None:
        acct = self._state["accounts"].get(account_id)
        if not isinstance(acct, dict):
            return
        if self._checkpoint_saver_hook is not None:
            self._checkpoint_saver_hook(account_id)

        acct["schedulerFrozen"] = True
        checkpoints: dict[str, Any] = dict(acct.get("checkpoints") or {})
        for task in acct.get("tasks") or []:
            task["runSeq"] = int(task.get("runSeq", 0)) + 1
            if task.get("serverConfirmedCompleted"):
                continue
            status = task.get("status")
            if status in ("queued", "transferring", "confirming"):
                if status == "queued" and int(task.get("checkpointOffsetBytes", 0)) == 0:
                    task["wasQueuedBeforeLogout"] = True
                task["status"] = "paused"
                task["lastRunText"] = "已暂停并保存断点 · 重新登录可继续"
                checkpoints[task["id"]] = {
                    "offsetBytes": int(task.get("checkpointOffsetBytes", 0)),
                    "percent": int(task.get("percent", 0)),
                    "savedAt": int(self.wall_clock()),
                }
            if task.get("schedule") and task["schedule"] != "manual":
                task["scheduleSuspendedOnLogout"] = True
        acct["checkpoints"] = checkpoints
        ckpt_file = self._account_work_dir(account_id) / "checkpoints.json"
        atomic_write_private_json(ckpt_file, checkpoints, mode=0o600)

    def verify_and_save_app_id(self, candidate_app_id: str) -> dict[str, Any]:
        trimmed = (candidate_app_id or "").strip()
        if not APP_ID_FORMAT_RE.fullmatch(trimmed):
            raise SecurityBoundaryError(
                "invalid_app_id",
                "此 App ID 不可用，请核对后重新输入",
                int(HTTPStatus.BAD_REQUEST),
            )

        # Step 1: Verify candidate App ID IN MEMORY against provider OAuth device flow first!
        try:
            qr_meta = self.gateway.verify_and_start_device_auth(self.provider_id, trimmed)
        except CloudProviderError as exc:
            status_code = (
                int(HTTPStatus.BAD_REQUEST)
                if exc.reason == "invalid_app_id"
                else int(HTTPStatus.SERVICE_UNAVAILABLE)
            )
            raise SecurityBoundaryError(exc.reason, exc.message, status_code) from exc

        # Step 2: Candidate App ID confirmed valid! If replacing an active session, pause & save checkpoints first.
        with self._lock:
            old_app_id = str(self._state.get("savedAppId") or "")
            active_id = self._state.get("activeAccountId")
            snapshot_before = json.loads(json.dumps(self._state, ensure_ascii=False))
            try:
                if isinstance(active_id, str) and active_id in self._state["accounts"]:
                    self._pause_and_checkpoint_account_locked(active_id)
                    # Invalidate old app tokens — never carry old app user tokens into new App ID
                    self._state["accounts"][active_id]["accessToken"] = ""
                    self._state["accounts"][active_id]["refreshToken"] = ""
                    self._state["accounts"][active_id]["authorizedAppId"] = old_app_id
                self._state["sessionEpoch"] = int(self._state["sessionEpoch"]) + 1
                self._state["activeAccountId"] = None
                self._state["savedAppId"] = trimmed
                self._state["exceptionType"] = None
                now = int(self.wall_clock())
                self._state["pendingQr"] = {
                    "appId": trimmed,
                    "qrCodeToken": str(qr_meta["qrCodeToken"]),
                    "qrUrl": str(qr_meta.get("qrUrl") or ""),
                    "issuedAt": now,
                    "expiresAt": now + max(30, int(qr_meta.get("expiresInSec") or 300)),
                }
                self._persist_locked()
            except Exception as exc:
                self._state = snapshot_before
                raise SecurityBoundaryError(
                    "pause_failed",
                    "暂停当前传输任务或保存断点失败，已保留原 App ID 与账号会话",
                    int(HTTPStatus.CONFLICT),
                ) from exc
            return self.get_status()

    def start_qr_session(self) -> dict[str, Any]:
        with self._lock:
            expected_epoch = int(self._state["sessionEpoch"])
            saved_app_id = str(self._state.get("savedAppId") or "").strip()
        if not saved_app_id:
            raise SecurityBoundaryError(
                "APP_ID_UNCONFIGURED",
                "尚未配置有效 App ID，请先完成验证",
                int(HTTPStatus.BAD_REQUEST),
            )
        try:
            qr_meta = self.gateway.verify_and_start_device_auth(self.provider_id, saved_app_id)
        except CloudProviderError as exc:
            with self._lock:
                if (
                    int(self._state["sessionEpoch"]) == expected_epoch
                    and str(self._state.get("savedAppId") or "").strip() == saved_app_id
                ):
                    self._state["exceptionType"] = (
                        "app_id_invalid" if exc.reason == "invalid_app_id" else "network_unreachable"
                    )
                    self._persist_locked()
            status_code = (
                int(HTTPStatus.BAD_REQUEST)
                if exc.reason == "invalid_app_id"
                else int(HTTPStatus.SERVICE_UNAVAILABLE)
            )
            raise SecurityBoundaryError(exc.reason, exc.message, status_code) from exc

        with self._lock:
            if (
                int(self._state["sessionEpoch"]) != expected_epoch
                or str(self._state.get("savedAppId") or "").strip() != saved_app_id
            ):
                return self.get_status()
            now = int(self.wall_clock())
            self._state["exceptionType"] = None
            self._state["pendingQr"] = {
                "appId": saved_app_id,
                "qrCodeToken": str(qr_meta["qrCodeToken"]),
                "qrUrl": str(qr_meta.get("qrUrl") or ""),
                "issuedAt": now,
                "expiresAt": now + max(30, int(qr_meta.get("expiresInSec") or 300)),
            }
            self._persist_locked()
            return self.get_status()

    def _is_qr_poll_still_current_locked(
        self,
        expected_epoch: int,
        expected_app_id: str,
        expected_qr_token: str,
    ) -> bool:
        cur_pending = self._state.get("pendingQr")
        return (
            int(self._state["sessionEpoch"]) == expected_epoch
            and str(self._state.get("savedAppId") or "").strip() == expected_app_id
            and isinstance(cur_pending, dict)
            and str(cur_pending.get("appId") or "") == expected_app_id
            and str(cur_pending.get("qrCodeToken") or "") == expected_qr_token
        )

    def poll_qr_session(self) -> dict[str, Any]:
        with self._lock:
            expected_epoch = int(self._state["sessionEpoch"])
            saved_app_id = str(self._state.get("savedAppId") or "").strip()
            pending = self._state.get("pendingQr")
            now = int(self.wall_clock())
            if not saved_app_id or not isinstance(pending, dict) or pending.get("appId") != saved_app_id:
                raise SecurityBoundaryError(
                    "NO_PENDING_QR_SESSION",
                    "当前没有进行中的扫码授权会话",
                    int(HTTPStatus.BAD_REQUEST),
                )
            if int(pending.get("expiresAt") or 0) < now:
                return {**self.get_status(), "pollStatus": "expired", "qrExpired": True}
            qr_token = str(pending["qrCodeToken"])

        try:
            poll_res = self.gateway.poll_device_auth(self.provider_id, saved_app_id, qr_token)
        except CloudProviderError as exc:
            with self._lock:
                if not self._is_qr_poll_still_current_locked(expected_epoch, saved_app_id, qr_token):
                    return {**self.get_status(), "pollStatus": "stale"}
                if exc.reason == "invalid_app_id":
                    self._state["exceptionType"] = "app_id_invalid"
                    self._persist_locked()
            raise SecurityBoundaryError(
                exc.reason,
                exc.message,
                int(HTTPStatus.SERVICE_UNAVAILABLE),
            ) from exc

        status_str = str(poll_res.get("status") or "pending")
        if status_str == "expired":
            with self._lock:
                if not self._is_qr_poll_still_current_locked(expected_epoch, saved_app_id, qr_token):
                    return {**self.get_status(), "pollStatus": "stale"}
                if isinstance(self._state.get("pendingQr"), dict):
                    self._state["pendingQr"]["expiresAt"] = int(self.wall_clock()) - 1
                    self._persist_locked()
                return {**self.get_status(), "pollStatus": "expired", "qrExpired": True}
        if status_str != "authorized":
            with self._lock:
                if not self._is_qr_poll_still_current_locked(expected_epoch, saved_app_id, qr_token):
                    return {**self.get_status(), "pollStatus": "stale"}
                return {**self.get_status(), "pollStatus": "pending"}

        acct_id = str(poll_res.get("accountId") or "").strip()
        if not SAFE_ACCOUNT_ID_RE.fullmatch(acct_id):
            raise SecurityBoundaryError(
                "INVALID_PROVIDER_ACCOUNT_ID",
                "云盘平台返回的稳定账号标识无效",
                int(HTTPStatus.BAD_GATEWAY),
            )

        with self._lock:
            if not self._is_qr_poll_still_current_locked(expected_epoch, saved_app_id, qr_token):
                return {**self.get_status(), "pollStatus": "stale"}
            existing = self._state["accounts"].get(acct_id)
            if isinstance(existing, dict):
                existing["accountName"] = str(poll_res.get("accountName") or existing.get("accountName") or acct_id)
                existing["quotaUsedText"] = str(poll_res.get("quotaUsedText") or existing.get("quotaUsedText") or "0 B")
                existing["quotaTotalText"] = str(poll_res.get("quotaTotalText") or existing.get("quotaTotalText") or "--")
                existing["accessToken"] = str(poll_res.get("accessToken") or "")
                existing["refreshToken"] = str(poll_res.get("refreshToken") or "")
                existing["authorizedAppId"] = saved_app_id
                existing["schedulerFrozen"] = False
                for t in existing.get("tasks") or []:
                    t.pop("scheduleSuspendedOnLogout", None)
                    if (
                        t.pop("wasQueuedBeforeLogout", False)
                        and t.get("status") == "paused"
                        and int(t.get("checkpointOffsetBytes", 0)) == 0
                    ):
                        t["status"] = "queued"
                        t["lastRunText"] = "已恢复周期调度"
            else:
                self._state["accounts"][acct_id] = {
                    "providerId": self.provider_id,
                    "accountId": acct_id,
                    "accountName": str(poll_res.get("accountName") or acct_id),
                    "quotaUsedText": str(poll_res.get("quotaUsedText") or "0 B"),
                    "quotaTotalText": str(poll_res.get("quotaTotalText") or "--"),
                    "accessToken": str(poll_res.get("accessToken") or ""),
                    "refreshToken": str(poll_res.get("refreshToken") or ""),
                    "authorizedAppId": saved_app_id,
                    "schedulerFrozen": False,
                    "completedPaths": [],
                    "tasks": [],
                    "checkpoints": {},
                    "directoryCache": {},
                    "incrementalManifest": {},
                    "logs": [],
                    "cleanupPendingArtifacts": [],
                }
                self._account_work_dir(acct_id)

            self._state["sessionEpoch"] = int(self._state["sessionEpoch"]) + 1
            self._state["activeAccountId"] = acct_id
            self._state["pendingQr"] = None
            self._state["exceptionType"] = None
            self._persist_locked()
            return {**self.get_status(), "pollStatus": "authorized"}

    def check_connection_health(self) -> dict[str, Any]:
        with self._lock:
            expected_epoch = int(self._state["sessionEpoch"])
            saved_app_id = str(self._state.get("savedAppId") or "")
            active_id = self._state.get("activeAccountId")
            if not active_id or active_id not in self._state["accounts"]:
                return self.get_status()
            access_tok = str(self._state["accounts"][active_id].get("accessToken") or "")

        try:
            self.gateway.probe_account_health(self.provider_id, saved_app_id, access_tok)
            with self._lock:
                if (
                    int(self._state["sessionEpoch"]) == expected_epoch
                    and self._state.get("activeAccountId") == active_id
                    and str(self._state.get("savedAppId") or "") == saved_app_id
                ):
                    self._state["exceptionType"] = None
                    self._persist_locked()
                return self.get_status()
        except CloudProviderError as exc:
            mapped = {
                "invalid_app_id": "app_id_invalid",
                "auth_expired": "auth_expired",
            }.get(exc.reason, "network_unreachable")
            with self._lock:
                if (
                    int(self._state["sessionEpoch"]) == expected_epoch
                    and self._state.get("activeAccountId") == active_id
                    and str(self._state.get("savedAppId") or "") == saved_app_id
                ):
                    self._state["exceptionType"] = mapped
                    self._persist_locked()
                return self.get_status()

    def create_task(
        self,
        *,
        name: str,
        direction: str,
        nas_path: str,
        cloud_path: str,
        schedule: str = "6h",
    ) -> dict[str, Any]:
        cleaned_name = (name or "").strip()
        if not cleaned_name or len(cleaned_name) > 120:
            raise SecurityBoundaryError(
                "INVALID_TASK_NAME",
                "同步任务名称长度需在 1 到 120 个字符之间",
                int(HTTPStatus.BAD_REQUEST),
            )
        if direction not in VALID_DIRECTIONS:
            raise SecurityBoundaryError(
                "INVALID_DIRECTION",
                "同步方向仅支持 upload 或 download",
                int(HTTPStatus.BAD_REQUEST),
            )
        if schedule not in VALID_SCHEDULES:
            raise SecurityBoundaryError(
                "INVALID_SCHEDULE",
                "调度周期不在允许列表中",
                int(HTTPStatus.BAD_REQUEST),
            )
        norm_nas_path, host_nas_dir = self.sandbox.normalize_logical_and_host_path(nas_path)
        host_nas_dir.mkdir(parents=True, exist_ok=True)
        norm_cloud_path = normalize_cloud_remote_path(cloud_path)

        with self._lock:
            active_id = self._state.get("activeAccountId")
            if not isinstance(active_id, str) or active_id not in self._state["accounts"]:
                raise SecurityBoundaryError(
                    "ACCOUNT_NOT_CONNECTED",
                    "请先扫码连接云盘账号后再创建任务",
                    int(HTTPStatus.CONFLICT),
                )
            acct = self._state["accounts"][active_id]
            if acct.get("cleanupPendingArtifacts"):
                raise SecurityBoundaryError(
                    "CLEANUP_INCOMPLETE_LOCKED",
                    "当前账号正在等待继续清理未完成缓存，暂不能新增任务",
                    int(HTTPStatus.CONFLICT),
                )
            task_id = f"{self.provider_id}-task-{secrets.token_hex(6)}"
            now = int(self.wall_clock())
            next_run_at = (
                now + SCHEDULE_INTERVAL_SECONDS[schedule]
                if schedule in SCHEDULE_INTERVAL_SECONDS
                else None
            )
            task = {
                "id": task_id,
                "accountId": active_id,
                "name": cleaned_name,
                "direction": direction,
                "nasPath": norm_nas_path,
                "cloudPath": norm_cloud_path,
                "schedule": schedule,
                "nextRunAt": next_run_at,
                "runSeq": 0,
                "percent": 0,
                "checkpointOffsetBytes": 0,
                "serverConfirmedCompleted": False,
                "hasCompletedHistory": False,
                "status": "queued",
                "lastRunText": "新建任务 · 等待首次调度",
                "partialArtifacts": [],
            }
            acct.setdefault("tasks", []).insert(0, task)
            self._persist_locked()
            return self._public_task_view(task)

    def create_tracked_partial_artifact(
        self,
        *,
        task_id: str,
        filename: str,
        content: bytes,
        in_nas_dir: bool = False,
    ) -> Path:
        """Record an account-owned incomplete chunk/temp artifact for resumable transfer & clean wipe."""
        safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", filename)[:80]
        if not safe_name:
            raise ValueError("Invalid partial artifact filename")
        with self._lock:
            active_id = self._state.get("activeAccountId")
            if not isinstance(active_id, str) or active_id not in self._state["accounts"]:
                raise SecurityBoundaryError("ACCOUNT_NOT_CONNECTED", "当前无活跃账号")
            acct = self._state["accounts"][active_id]
            task = next((t for t in acct.get("tasks", []) if t["id"] == task_id), None)
            if task is None:
                raise SecurityBoundaryError("TASK_NOT_FOUND", "找不到属于当前账号的同步任务", int(HTTPStatus.NOT_FOUND))

            acct_slug = self._account_storage_slug(active_id)
            if in_nas_dir:
                _, host_nas = self.sandbox.normalize_logical_and_host_path(task["nasPath"])
                host_nas.mkdir(parents=True, exist_ok=True)
                part_path = host_nas / f".{self.provider_id}.{acct_slug}.{task_id}.{safe_name}.part"
            else:
                partials_dir = ensure_private_dir(self._account_work_dir(active_id) / "partials", mode=0o700)
                part_path = partials_dir / f"{task_id}-{safe_name}.part"

            atomic_write_private_bytes(part_path, content, mode=0o600)
            recorded = str(part_path)
            partials = list(task.get("partialArtifacts") or [])
            if recorded not in partials:
                partials.append(recorded)
            task["partialArtifacts"] = partials
            self._persist_locked()
            return part_path

    def update_worker_progress(
        self,
        *,
        worker_epoch: int,
        account_id: str,
        task_id: str,
        percent: int,
        offset_bytes: int,
        remote_confirmed: bool = False,
    ) -> bool:
        """Update in-flight transfer progress ONLY if `worker_epoch` matches current active sessionEpoch."""
        with self._lock:
            if worker_epoch != int(self._state["sessionEpoch"]):
                return False
            if self._state.get("activeAccountId") != account_id:
                return False
            acct = self._state["accounts"].get(account_id)
            if not isinstance(acct, dict) or acct.get("schedulerFrozen"):
                return False
            task = next((t for t in acct.get("tasks", []) if t["id"] == task_id), None)
            if task is None:
                return False

            clamped = max(0, min(100, int(percent)))
            task["percent"] = clamped
            task["checkpointOffsetBytes"] = max(0, int(offset_bytes))
            if clamped >= 100 and remote_confirmed:
                task["serverConfirmedCompleted"] = True
                task["hasCompletedHistory"] = True
                task["status"] = "completed"
                task["lastRunText"] = "刚刚完成 · 远端完整性校验通过"
                for raw_p in list(task.get("partialArtifacts") or []):
                    try:
                        self._artifact_remover(Path(raw_p))
                    except OSError:
                        pass
                task["partialArtifacts"] = []
                acct["completedPaths"] = self._collect_completed_paths(acct)
            elif clamped >= 100:
                task["serverConfirmedCompleted"] = False
                task["status"] = "confirming"
                task["lastRunText"] = "分块传输已完成 · 等待远端合并校验"
            else:
                task["serverConfirmedCompleted"] = False
                task["status"] = "transferring"
                task["lastRunText"] = f"同步传输中 · {clamped}%"
            self._persist_locked()
            return True

    def _enqueue_task_locked(
        self,
        account_id: str,
        acct: dict[str, Any],
        task: dict[str, Any],
        *,
        reset_if_completed: bool,
    ) -> None:
        task_id = str(task["id"])
        if reset_if_completed and task.get("serverConfirmedCompleted"):
            task["checkpointOffsetBytes"] = 0
            task["percent"] = 0
            (acct.get("checkpoints") or {}).pop(task_id, None)
        else:
            ckpt = (acct.get("checkpoints") or {}).get(task_id)
            if isinstance(ckpt, dict):
                task["checkpointOffsetBytes"] = int(ckpt.get("offsetBytes", task.get("checkpointOffsetBytes", 0)))

        task["serverConfirmedCompleted"] = False
        task["status"] = "transferring"
        task["runSeq"] = int(task.get("runSeq", 0)) + 1
        offset = int(task.get("checkpointOffsetBytes", 0))
        task["lastRunText"] = (
            f"已从断点 {offset} B 恢复续传" if offset > 0 else "同步任务已启动"
        )
        sched = str(task.get("schedule") or "manual")
        if sched in SCHEDULE_INTERVAL_SECONDS:
            task["nextRunAt"] = int(self.wall_clock()) + SCHEDULE_INTERVAL_SECONDS[sched]

        self._job_queue.append(
            (int(self._state["sessionEpoch"]), account_id, task_id, int(task["runSeq"]))
        )
        self._wake_event.set()

    def tick_scheduler(self) -> list[str]:
        """Evaluate due periodic schedules for the active connected account and dispatch transfers."""
        if self._stop_event.is_set():
            return []
        with self._lock:
            active_id = self._state.get("activeAccountId")
            if not isinstance(active_id, str) or active_id not in self._state["accounts"]:
                return []
            if self._state.get("exceptionType"):
                return []
            acct = self._state["accounts"][active_id]
            if acct.get("schedulerFrozen") or acct.get("cleanupPendingArtifacts") or not acct.get("accessToken"):
                return []

            now = int(self.wall_clock())
            triggered: list[str] = []
            for task in acct.get("tasks", []):
                sched = str(task.get("schedule") or "manual")
                if sched not in SCHEDULE_INTERVAL_SECONDS:
                    continue
                if task.get("status") in ("transferring", "confirming", "paused"):
                    continue
                next_run = int(task.get("nextRunAt") or 0)
                if next_run <= 0:
                    task["nextRunAt"] = now + SCHEDULE_INTERVAL_SECONDS[sched]
                    continue
                if now >= next_run:
                    self._enqueue_task_locked(active_id, acct, task, reset_if_completed=True)
                    triggered.append(str(task["id"]))

            if triggered:
                self._persist_locked()
            return triggered

    def _execute_transfer_job(
        self,
        worker_epoch: int,
        account_id: str,
        task_id: str,
        run_seq: int,
    ) -> None:
        if self._stop_event.is_set():
            return
        with self._lock:
            if worker_epoch != int(self._state["sessionEpoch"]) or self._state.get("activeAccountId") != account_id:
                return
            acct = self._state["accounts"].get(account_id)
            if not isinstance(acct, dict) or acct.get("schedulerFrozen") or acct.get("cleanupPendingArtifacts"):
                return
            task = next((t for t in acct.get("tasks", []) if t["id"] == task_id), None)
            if task is None or int(task.get("runSeq", 0)) != run_seq:
                return
            if task.get("status") not in ("queued", "transferring", "confirming"):
                return
            saved_app_id = str(self._state.get("savedAppId") or "")
            access_token = str(acct.get("accessToken") or "")
            direction = str(task["direction"])
            nas_path = str(task["nasPath"])
            cloud_path = str(task["cloudPath"])
            resume_offset = int(task.get("checkpointOffsetBytes", 0))

        _, host_nas_dir = self.sandbox.normalize_logical_and_host_path(nas_path)
        host_nas_dir.mkdir(parents=True, exist_ok=True)
        acct_slug = self._account_storage_slug(account_id)

        def _make_partial_file(rel_name: str) -> Path:
            safe_rel = re.sub(r"[^A-Za-z0-9._-]", "_", rel_name)[:80] or "chunk"
            part_path = host_nas_dir.resolve() / f".{self.provider_id}.{acct_slug}.{task_id}.{safe_rel}.part"
            with self._lock:
                if (
                    worker_epoch == int(self._state["sessionEpoch"])
                    and self._state.get("activeAccountId") == account_id
                ):
                    cur_acct = self._state["accounts"].get(account_id)
                    if isinstance(cur_acct, dict):
                        cur_task = next((t for t in cur_acct.get("tasks", []) if t["id"] == task_id), None)
                        if cur_task is not None and int(cur_task.get("runSeq", 0)) == run_seq:
                            partials = list(cur_task.get("partialArtifacts") or [])
                            p_str = str(part_path)
                            if p_str not in partials:
                                partials.append(p_str)
                                cur_task["partialArtifacts"] = partials
                                self._persist_locked()
            return part_path

        def _on_progress(pct: int, offset_b: int, confirmed: bool) -> bool:
            if self._stop_event.is_set():
                return False
            with self._lock:
                if worker_epoch != int(self._state["sessionEpoch"]) or self._state.get("activeAccountId") != account_id:
                    return False
                cur_acct = self._state["accounts"].get(account_id)
                if not isinstance(cur_acct, dict) or cur_acct.get("schedulerFrozen"):
                    return False
                cur_task = next((t for t in cur_acct.get("tasks", []) if t["id"] == task_id), None)
                if cur_task is None or int(cur_task.get("runSeq", 0)) != run_seq:
                    return False
                if cur_task.get("status") == "paused":
                    return False
                updated = self.update_worker_progress(
                    worker_epoch=worker_epoch,
                    account_id=account_id,
                    task_id=task_id,
                    percent=pct,
                    offset_bytes=offset_b,
                    remote_confirmed=confirmed,
                )
                if updated and confirmed:
                    (cur_acct.get("checkpoints") or {}).pop(task_id, None)
                    sched = str(cur_task.get("schedule") or "manual")
                    if sched in SCHEDULE_INTERVAL_SECONDS:
                        cur_task["nextRunAt"] = int(self.wall_clock()) + SCHEDULE_INTERVAL_SECONDS[sched]
                    self._persist_locked()
                return updated

        try:
            self.gateway.execute_resumable_sync(
                provider_id=self.provider_id,
                app_id=saved_app_id,
                access_token=access_token,
                direction=direction,
                host_nas_dir=host_nas_dir,
                cloud_path=cloud_path,
                resume_offset_bytes=resume_offset,
                partial_file_factory=_make_partial_file,
                progress_callback=_on_progress,
            )
        except (CloudProviderError, SecurityBoundaryError) as exc:
            with self._lock:
                if worker_epoch != int(self._state["sessionEpoch"]) or self._state.get("activeAccountId") != account_id:
                    return
                cur_acct = self._state["accounts"].get(account_id)
                if not isinstance(cur_acct, dict):
                    return
                cur_task = next((t for t in cur_acct.get("tasks", []) if t["id"] == task_id), None)
                if cur_task is not None and int(cur_task.get("runSeq", 0)) == run_seq:
                    cur_offset = int(cur_task.get("checkpointOffsetBytes", 0))
                    cur_pct = int(cur_task.get("percent", 0))
                    cur_task["status"] = "paused"
                    cur_task["lastRunText"] = f"同步中断已保存断点：{exc.message}"
                    cur_acct.setdefault("checkpoints", {})[task_id] = {
                        "offsetBytes": cur_offset,
                        "percent": cur_pct,
                        "savedAt": int(self.wall_clock()),
                    }
                    ckpt_file = self._account_work_dir(account_id) / "checkpoints.json"
                    atomic_write_private_json(ckpt_file, cur_acct["checkpoints"], mode=0o600)
                if isinstance(exc, CloudProviderError):
                    self._state["exceptionType"] = {
                        "invalid_app_id": "app_id_invalid",
                        "auth_expired": "auth_expired",
                    }.get(exc.reason, "network_unreachable")
                self._persist_locked()

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            job: tuple[int, str, str, int] | None = None
            with self._lock:
                if self._job_queue:
                    job = self._job_queue.pop(0)
                else:
                    self._wake_event.clear()
            if job is None:
                self._wake_event.wait(timeout=0.5)
                continue
            try:
                self._execute_transfer_job(*job)
            except Exception:
                pass

    def _scheduler_loop(self) -> None:
        while not self._stop_event.wait(timeout=self._scheduler_poll_sec):
            try:
                self.tick_scheduler()
            except Exception:
                pass

    def mutate_task(self, *, task_id: str, action: str) -> dict[str, Any]:
        if action not in ("pause", "resume", "run_now", "delete"):
            raise SecurityBoundaryError(
                "INVALID_TASK_ACTION",
                "不支持的任务操作意图",
                int(HTTPStatus.BAD_REQUEST),
            )
        with self._lock:
            active_id = self._state.get("activeAccountId")
            if not isinstance(active_id, str) or active_id not in self._state["accounts"]:
                raise SecurityBoundaryError(
                    "ACCOUNT_NOT_CONNECTED",
                    "当前无已连接账号",
                    int(HTTPStatus.CONFLICT),
                )
            acct = self._state["accounts"][active_id]
            tasks: list[dict[str, Any]] = acct.get("tasks", [])
            task = next((t for t in tasks if t["id"] == task_id and t["accountId"] == active_id), None)
            if task is None:
                raise SecurityBoundaryError(
                    "TASK_NOT_FOUND",
                    "未找到属于当前活跃账号的指定任务",
                    int(HTTPStatus.NOT_FOUND),
                )
            if action == "delete":
                task["runSeq"] = int(task.get("runSeq", 0)) + 1
                for raw_p in list(task.get("partialArtifacts") or []):
                    try:
                        self._artifact_remover(Path(raw_p))
                    except OSError:
                        pass
                acct["tasks"] = [t for t in tasks if t["id"] != task_id]
                acct.get("checkpoints", {}).pop(task_id, None)
                self._persist_locked()
                return {"ok": True, "deletedTaskId": task_id}
            if action == "pause":
                task["runSeq"] = int(task.get("runSeq", 0)) + 1
                task["status"] = "paused"
                task["lastRunText"] = "已手动暂停 · 断点已保存"
                acct.setdefault("checkpoints", {})[task_id] = {
                    "offsetBytes": int(task.get("checkpointOffsetBytes", 0)),
                    "percent": int(task.get("percent", 0)),
                    "savedAt": int(self.wall_clock()),
                }
            elif action in ("resume", "run_now"):
                self._enqueue_task_locked(
                    active_id,
                    acct,
                    task,
                    reset_if_completed=(action == "run_now"),
                )
            self._persist_locked()
            return {"ok": True, "task": self._public_task_view(task)}

    def logout_active_account(self, *, wipe_local_data: bool = False) -> dict[str, Any]:
        """Execute Level-1 (pause & save checkpoints) or Level-2 (wipe account metadata & partials) logout."""
        with self._lock:
            active_id = self._state.get("activeAccountId")
            if not isinstance(active_id, str) or active_id not in self._state["accounts"]:
                return {
                    **self.get_status(),
                    "alreadyLoggedOut": True,
                }

            acct = self._state["accounts"][active_id]
            # Fence off any background transfer jobs from writing into state as soon as logout starts
            acct["schedulerFrozen"] = True
            self._state["sessionEpoch"] = int(self._state["sessionEpoch"]) + 1

            if not wipe_local_data:
                snapshot_before = json.loads(json.dumps(self._state, ensure_ascii=False))
                try:
                    self._pause_and_checkpoint_account_locked(active_id)
                    acct["accessToken"] = ""
                    acct["refreshToken"] = ""
                    self._state["activeAccountId"] = None
                    self._state["pendingQr"] = None
                    self._state["exceptionType"] = None
                    self._persist_locked()
                except Exception as exc:
                    self._state = snapshot_before
                    raise SecurityBoundaryError(
                        "pause_failed",
                        "暂停任务或保存断点失败，账号仍保持已连接状态。",
                        int(HTTPStatus.CONFLICT),
                    ) from exc
                return self.get_status()

            # Level 2: Wipe ONLY this account's tasks, checkpoints, caches, manifests, logs, and tracked partials!
            completed_summary = self._collect_completed_paths(acct)
            acct["completedPaths"] = completed_summary

            candidate_artifacts: list[str] = list(acct.get("cleanupPendingArtifacts") or [])
            for task in acct.get("tasks") or []:
                for p_str in task.get("partialArtifacts") or []:
                    if isinstance(p_str, str) and p_str not in candidate_artifacts:
                        candidate_artifacts.append(p_str)
            acct_dir = self._account_work_dir(active_id)
            for managed_file in (
                acct_dir / "checkpoints.json",
                acct_dir / "dir-cache.json",
                acct_dir / "incremental-manifest.json",
                acct_dir / "sync.log",
            ):
                if (managed_file.exists() or managed_file.is_symlink()) and str(managed_file) not in candidate_artifacts:
                    candidate_artifacts.append(str(managed_file))
            partials_dir = acct_dir / "partials"
            if partials_dir.is_dir() and not partials_dir.is_symlink():
                for child in partials_dir.iterdir():
                    if str(child) not in candidate_artifacts:
                        candidate_artifacts.append(str(child))

            failed_artifacts: list[str] = []
            for artifact_str in candidate_artifacts:
                artifact_path = Path(artifact_str)
                try:
                    if artifact_path.exists() or artifact_path.is_symlink():
                        self._artifact_remover(artifact_path)
                except OSError:
                    failed_artifacts.append(artifact_str)

            if failed_artifacts:
                # Keep activeAccountId bound so user can click "继续清理" (`continue_cleanup`) for the same account!
                acct["cleanupPendingArtifacts"] = failed_artifacts
                self._persist_locked()
                return {
                    "ok": False,
                    "logoutFailure": "cleanup_incomplete",
                    "error": "部分缓存或未完成分片尚未清理完毕，账号暂未退出。",
                    "completedPaths": completed_summary,
                    "remainingArtifactCount": len(failed_artifacts),
                }

            # All managed partials and caches deleted -> clear account metadata while keeping completedPaths summary & savedAppId
            acct["tasks"] = []
            acct["checkpoints"] = {}
            acct["directoryCache"] = {}
            acct["incrementalManifest"] = {}
            acct["logs"] = []
            acct["cleanupPendingArtifacts"] = []
            acct["accessToken"] = ""
            acct["refreshToken"] = ""
            self._state["activeAccountId"] = None
            self._state["pendingQr"] = None
            self._state["exceptionType"] = None
            self._persist_locked()
            return {
                **self.get_status(),
                "completedPaths": completed_summary,
            }


class CloudSyncHTTPServer(ZeroTrustPluginHTTPServer):
    """Zero-trust HTTP/Unix-socket server for 115sync or aliyundrivesync."""

    def __init__(
        self,
        address: tuple[str, int] | str | Path,
        *,
        backend: CloudSyncBackend,
        ui_dir: Path | None = None,
        user_id: str = "u10001",
        admin_users: set[str] | None = None,
        dev: bool = False,
        trusted_proxy: bool | None = None,
        proxy_token: str | None = None,
        socket_group: str | int | None = None,
        require_account_header: bool = False,
        health_only: bool = False,
        default_dedicated_socket: str | Path | None = None,
    ) -> None:
        self.backend = backend
        pid = backend.provider_id
        hdr_name = "X-115sync-Session" if pid == "115sync" else "X-Aliyundrivesync-Session"
        super().__init__(
            address,
            CloudSyncRequestHandler,
            plugin_id=pid,
            ui_key=pid,
            cookie_name=f"xiaomi_{pid}_session",
            session_header_name=hdr_name,
            state_dir=backend.state_dir,
            ui_dir=ui_dir,
            user_id=user_id,
            admin_users=admin_users,
            dev=dev,
            trusted_proxy=trusted_proxy,
            proxy_token=proxy_token,
            socket_group=socket_group,
            require_account_header=require_account_header,
            health_only=health_only,
            health_paths=("/healthz", "/api/status"),
            default_dedicated_socket=default_dedicated_socket,
        )


class CloudSyncRequestHandler(ZeroTrustPluginRequestHandler):
    @property
    def cs_server(self) -> CloudSyncHTTPServer:
        return self.server  # type: ignore[return-value]

    def handle_api_get(self, base_prefix: str, sub_path: str, query: str) -> None:
        if sub_path == "/api/status":
            if not self._require_auth(mutate=False):
                return
            self._send_json(HTTPStatus.OK, self.cs_server.backend.get_status())
            return
        if sub_path == "/api/auth/reconcile":
            if not self._require_auth(mutate=False):
                return
            st = self.cs_server.backend.get_status()
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "reconciliationStatus": st["reconciliationStatus"],
                    "cleanupIncomplete": st["cleanupIncomplete"],
                    "phase": st["phase"],
                    "activeAccount": st["activeAccount"],
                },
            )
            return
        if sub_path == "/api/tasks":
            if not self._require_auth(mutate=False):
                return
            st = self.cs_server.backend.get_status()
            self._send_json(HTTPStatus.OK, {"ok": True, "tasks": st["tasks"]})
            return
        if sub_path == "/api/directories":
            if not self._require_auth(mutate=False):
                return
            params = urllib.parse.parse_qs(query)
            parent = params.get("parent", ["/MiShare"])[0]
            dirs = self.cs_server.backend.sandbox.list_directories(parent)
            self._send_json(HTTPStatus.OK, {"ok": True, "directories": dirs})
            return
        super().handle_api_get(base_prefix, sub_path, query)

    def handle_api_post(self, base_prefix: str, sub_path: str) -> None:
        if sub_path == "/api/appid/verify":
            if not self._require_auth(mutate=True, risk_weight=3):
                return
            body = self._read_json_object(allowed_keys={"appId"})
            res = self.cs_server.backend.verify_and_save_app_id(str(body.get("appId", "")))
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/auth/qr/start":
            if not self._require_auth(mutate=True, risk_weight=2):
                return
            self._drain_small_request_body()
            res = self.cs_server.backend.start_qr_session()
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/auth/qr/poll":
            if not self._require_auth(mutate=True, risk_weight=1):
                return
            self._drain_small_request_body()
            res = self.cs_server.backend.poll_qr_session()
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/auth/health-check":
            if not self._require_auth(mutate=True, risk_weight=1):
                return
            self._drain_small_request_body()
            res = self.cs_server.backend.check_connection_health()
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path in ("/api/auth/logout", "/api/auth/unbind"):
            body_preview_wipe = False
            # Authenticate before reading body
            if not self._require_auth(mutate=True, risk_weight=5, destructive=True):
                return
            content_len = int(self.headers.get("Content-Length", "0") or "0")
            if content_len > 0:
                body = self._read_json_object(allowed_keys={"wipeLocalData", "actionType"})
                body_preview_wipe = bool(body.get("wipeLocalData", False))
                if body.get("actionType") == "continue_cleanup":
                    body_preview_wipe = True
            try:
                res = self.cs_server.backend.logout_active_account(wipe_local_data=body_preview_wipe)
            except SecurityBoundaryError as exc:
                self._send_json(
                    exc.status,
                    {"ok": False, "logoutFailure": exc.code, "errorCode": exc.code, "error": exc.message},
                )
                return
            if res.get("ok") is False:
                self._send_json(HTTPStatus.CONFLICT, res)
                return
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/directories/mkdir":
            if not self._require_auth(mutate=True, risk_weight=2):
                return
            body = self._read_json_object(allowed_keys={"parentPath", "name"})
            created = self.cs_server.backend.sandbox.create_subdirectory(
                str(body.get("parentPath", "/MiShare")),
                str(body.get("name", "")),
            )
            dirs = self.cs_server.backend.sandbox.list_directories(str(body.get("parentPath", "/MiShare")))
            self._send_json(HTTPStatus.OK, {"ok": True, "path": created, "directories": dirs})
            return

        if sub_path == "/api/tasks":
            if not self._require_auth(mutate=True, risk_weight=2):
                return
            body = self._read_json_object(
                allowed_keys={"name", "direction", "nasPath", "cloudPath", "schedule"}
            )
            task = self.cs_server.backend.create_task(
                name=str(body.get("name", "")),
                direction=str(body.get("direction", "upload")),
                nas_path=str(body.get("nasPath", "")),
                cloud_path=str(body.get("cloudPath", "")),
                schedule=str(body.get("schedule", "6h")),
            )
            self._send_json(HTTPStatus.OK, {"ok": True, "task": task})
            return

        if sub_path == "/api/tasks/action":
            body_peek_auth = self._require_auth(mutate=True, risk_weight=3)
            if not body_peek_auth:
                return
            body = self._read_json_object(allowed_keys={"taskId", "action"})
            res = self.cs_server.backend.mutate_task(
                task_id=str(body.get("taskId", "")),
                action=str(body.get("action", "")),
            )
            self._send_json(HTTPStatus.OK, res)
            return

        super().handle_api_post(base_prefix, sub_path)


def run_cloudsync_cli(provider_id: str, default_port: int, default_socket: str, argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=f"Xiaomi NAS First-Party {provider_id} Service")
    parser.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", str(default_port))))
    parser.add_argument("--unix-socket", default=os.environ.get("UNIX_SOCKET", default_socket))
    parser.add_argument("--socket-group", default=os.environ.get("SOCKET_GROUP", "www-data"))
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=Path(os.environ.get("STATE_DIR", f"/data/backup/plugins/{provider_id}/state")),
    )
    parser.add_argument(
        "--ui-dir",
        type=Path,
        default=Path(os.environ.get("STATIC_DIR", f"/data/plugin/{provider_id}/current/web")),
    )
    parser.add_argument("--pool-mount", type=Path, default=Path(os.environ.get("POOL_MOUNT", "/nas/pool0")))
    parser.add_argument("--user-id", default=os.environ.get("NAS_USER_ID", "u10001"))
    parser.add_argument("--native-access-file", type=Path, default=os.environ.get("NATIVE_ACCESS_FILE"))
    parser.add_argument("--dev", action="store_true")
    args = parser.parse_args(argv)
    os.umask(0o077)

    admin_users = None
    if args.native_access_file:
        access = json.loads(read_regular_file_bytes(Path(args.native_access_file), max_bytes=65536).decode("utf-8"))
        if access.get("user_id") != args.user_id or not access.get("allowed_users"):
            raise SystemExit("Native access configuration does not match service owner")
        admin_users = set(access["allowed_users"])

    backend = CloudSyncBackend(
        provider_id=provider_id,
        state_dir=args.state_dir,
        pool_mount=args.pool_mount,
        owner_id=args.user_id,
    )

    if not args.dev and args.unix_socket and hasattr(socket, "AF_UNIX"):
        unix_srv = CloudSyncHTTPServer(
            args.unix_socket,
            backend=backend,
            ui_dir=args.ui_dir,
            user_id=args.user_id,
            admin_users=admin_users,
            dev=False,
            trusted_proxy=True,
            socket_group=args.socket_group,
            require_account_header=bool(args.native_access_file),
            default_dedicated_socket=default_socket,
        )
        health_srv = CloudSyncHTTPServer(
            (args.host, args.port),
            backend=backend,
            ui_dir=args.ui_dir,
            user_id=args.user_id,
            dev=False,
            trusted_proxy=False,
            health_only=True,
        )
        t = threading.Thread(target=health_srv.serve_forever, name=f"{provider_id}-health", daemon=True)
        t.start()
        try:
            unix_srv.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            backend.close()
            unix_srv.server_close()
            health_srv.shutdown()
            health_srv.server_close()
        return 0

    srv = CloudSyncHTTPServer(
        (args.host, args.port),
        backend=backend,
        ui_dir=args.ui_dir,
        user_id=args.user_id,
        admin_users=admin_users,
        dev=args.dev,
    )
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        backend.close()
        srv.server_close()
    return 0

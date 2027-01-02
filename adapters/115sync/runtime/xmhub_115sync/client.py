"""115 OpenAPI client, folder resolution, listing, and snapshot helpers."""

from __future__ import annotations

import base64
from http import HTTPStatus
from shared.plugin_runtime.errors import SecurityBoundaryError
from shared.plugin_families.cloudsync.policy import TRANSFER_CHUNK_BYTES, _parse_strict_non_negative_int, normalize_cloud_remote_path

import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

from shared.plugin_families.cloudsync.files import _validate_safe_remote_entry_name
from shared.plugin_families.cloudsync.io_guard import TransferIoGuard
from shared.plugin_families.cloudsync.policy import (
    PROVIDER_USER_AGENT,
    CloudProviderError,
    _parse_provider_int,
    _safe_int,
)
from shared.plugin_families.cloudsync.transport import (
    _build_transfer_opener,
    _extract_loopback_test_origins,
    _read_http_error_body_safe,
    _urlopen_transfer,
)
from .envelope import validate_115_api_envelope

DEFAULT_115_PART_BYTES = 20 * 1024 * 1024


class Open115ClientMixin:
    """Core 115 OpenAPI request, directory traversal, and snapshot operations."""

    def __init__(
        self,
        *,
        api_base: str,
        timeout_sec: float,
        part_bytes: int,
        map_http_error: Callable[[Exception], CloudProviderError],
        opener_factory: Callable[[frozenset[tuple[str, str, int]]], urllib.request.OpenerDirector] = _build_transfer_opener,
    ) -> None:
        self.api_base = api_base.rstrip("/")
        self.timeout_sec = timeout_sec
        self.part_bytes = max(TRANSFER_CHUNK_BYTES, int(part_bytes))
        self._map_http_error = map_http_error
        self._allowed_test_origins = _extract_loopback_test_origins(self.api_base)
        self._opener_factory = opener_factory
        self._transfer_opener = opener_factory(self._allowed_test_origins)

    def _request_115(
        self,
        method: str,
        route: str,
        access_token: str,
        *,
        query: dict[str, Any] | None = None,
        form: dict[str, Any] | None = None,
        allow_empty_list_when_zero_count: bool = False,
    ) -> tuple[dict[str, Any], Any]:
        url = f"{self.api_base}{route}"
        if query:
            url = f"{url}?{urllib.parse.urlencode(query)}"
        body = urllib.parse.urlencode(form).encode("utf-8") if form is not None else (b"" if method == "POST" else None)
        headers: dict[str, str] = {
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json",
            "User-Agent": PROVIDER_USER_AGENT,
        }
        if body is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with _urlopen_transfer(req, timeout=self.timeout_sec, opener=self._transfer_opener) as resp:
                raw = resp.read(524288)
        except urllib.error.HTTPError as exc:
            http_code = exc.code
            err_raw = _read_http_error_body_safe(exc, max_bytes=16384)
            if err_raw:
                try:
                    validate_115_api_envelope(json.loads(err_raw.decode("utf-8")), context=route)
                except CloudProviderError:
                    raise
                except Exception:
                    pass
                err_lower = err_raw.decode("utf-8", errors="ignore").lower()
                if "client_id" in err_lower or "invalid_app" in err_lower or "app_id" in err_lower:
                    raise CloudProviderError("invalid_app_id", "此 App ID 不可用，请核对后重新输入") from exc
            if http_code in (401, 403):
                raise CloudProviderError("auth_expired", "登录授权已过期，请重新扫码授权") from exc
            if http_code == 404:
                raise CloudProviderError("not_found", f"115 接口 ({route}) 返回资源不存在 (HTTP 404)") from exc
            raise CloudProviderError("network_error", f"远端云盘接口响应异常 (HTTP {http_code})") from exc
        except Exception as exc:
            raise self._map_http_error(exc) from exc
        if not raw:
            raise CloudProviderError("provider_error", f"115 接口 ({route}) 返回空响应")
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise CloudProviderError("provider_error", f"115 接口 ({route}) 返回非法 JSON") from exc
        data = validate_115_api_envelope(
            parsed,
            context=route,
            allow_empty_list_when_zero_count=allow_empty_list_when_zero_count,
        )
        return parsed, data

    def _list_children(self, access_token: str, cid: str) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        offset = 0
        limit = 200
        while True:
            envelope, data = self._request_115(
                "GET",
                "/open/ufile/files",
                access_token,
                query={"cid": cid, "limit": str(limit), "offset": str(offset), "show_dir": "1"},
                allow_empty_list_when_zero_count=True,
            )
            if "count" not in envelope:
                raise CloudProviderError("provider_error", "115 文件列表响应缺少 count 字段")
            total_count = _parse_strict_non_negative_int(envelope.get("count"), field_name="count")
            if not isinstance(data, list):
                raise CloudProviderError("provider_error", "115 文件列表 data 不是数组")
            for item in data:
                if not isinstance(item, dict):
                    raise CloudProviderError("provider_error", "115 文件列表包含非对象条目")
                results.append(item)
            if len(results) >= total_count:
                break
            if not data:
                raise CloudProviderError(
                    "provider_error",
                    f"115 目录列表提前返回空页（已获取 {len(results)} / 声明总数 {total_count}）",
                )
            offset += len(data)
        return results

    def _list_remote_file_index(self, access_token: str, cid: str) -> dict[str, Any]:
        by_name: dict[str, list[dict[str, Any]]] = {}
        by_fid: dict[str, dict[str, Any]] = {}
        for item in self._list_children(access_token, cid):
            raw_fc = item.get("fc")
            fc_str = str(raw_fc).strip() if raw_fc is not None else ""
            if fc_str != "1":
                continue
            fname = str(item.get("fn") or "")
            if not fname:
                continue
            raw_size = item.get("fs") if item.get("fs") is not None else item.get("file_size")
            try:
                fsize = int(raw_size) if raw_size is not None else -1
            except (TypeError, ValueError):
                fsize = -1
            fid = str(item.get("fid") or item.get("file_id") or "").strip()
            entry = {
                "fid": fid,
                "name": fname,
                "size": fsize,
                "sha1": str(item.get("sha1") or "").strip().upper(),
            }
            by_name.setdefault(fname, []).append(entry)
            if fid:
                by_fid[fid] = entry
        return {"by_name": by_name, "by_fid": by_fid}

    def _resolve_folder_cid(self, access_token: str, cloud_path: str, *, ensure_create: bool) -> str:
        norm = normalize_cloud_remote_path(cloud_path)
        if norm == "/":
            return "0"
        segments = [s for s in norm.split("/") if s]
        if not ensure_create:
            _, info = self._request_115(
                "POST",
                "/open/folder/get_info",
                access_token,
                form={"path": norm},
            )
            if isinstance(info, list):
                info = info[0] if info else {}
            if not isinstance(info, dict):
                raise CloudProviderError("provider_error", "115 目录详情格式非法")
            raw_cat = info.get("file_category") if info.get("file_category") is not None else info.get("fc")
            if raw_cat is not None and str(raw_cat).strip() != "0":
                raise CloudProviderError("provider_error", f"115 云端路径不是目录: {norm}")
            cid = str(info.get("file_id") or "").strip()
            if not cid:
                raise CloudProviderError("provider_error", f"115 云端目录不存在: {norm}")
            return cid

        cur_cid = "0"
        built_segments: list[str] = []
        for seg in segments:
            built_segments.append(seg)
            cur_path = "/" + "/".join(built_segments)
            found_cid = ""
            try:
                _, info = self._request_115(
                    "POST",
                    "/open/folder/get_info",
                    access_token,
                    form={"path": cur_path},
                )
                if isinstance(info, list) and info:
                    info = info[0]
                if isinstance(info, dict):
                    raw_cat = info.get("file_category") if info.get("file_category") is not None else info.get("fc")
                    if raw_cat is not None and str(raw_cat).strip() != "0":
                        raise CloudProviderError("provider_error", f"115 云端路径存在同名非目录文件: {cur_path}")
                    found_cid = str(info.get("file_id") or "").strip()
            except CloudProviderError as exc:
                if exc.reason in ("auth_expired", "invalid_app_id") or "同名非目录文件" in exc.message:
                    raise
            if not found_cid:
                children = self._list_children(access_token, cur_cid)
                for child in children:
                    raw_fc = child.get("fc")
                    fc_str = str(raw_fc).strip() if raw_fc is not None else ""
                    if str(child.get("fn") or "") == seg:
                        if fc_str == "0":
                            found_cid = str(child.get("fid") or "").strip()
                            break
                        if fc_str:
                            raise CloudProviderError("provider_error", f"115 云端路径存在同名非目录文件: {cur_path}")
            if not found_cid:
                _, mk_data = self._request_115(
                    "POST",
                    "/open/folder/add",
                    access_token,
                    form={"pid": cur_cid, "file_name": seg},
                )
                if not isinstance(mk_data, dict) or not str(mk_data.get("file_id") or "").strip():
                    raise CloudProviderError("provider_error", f"115 创建云端目录失败: {cur_path}")
                found_cid = str(mk_data["file_id"]).strip()
            cur_cid = found_cid
        return cur_cid

    @staticmethod
    def _extract_callback_pair(raw_cb: Any) -> tuple[str, str]:
        cb_obj = raw_cb[0] if isinstance(raw_cb, list) and raw_cb else raw_cb
        if not isinstance(cb_obj, dict):
            raise CloudProviderError("provider_error", "115 上传初始化缺少 callback 配置")
        cb_str = str(cb_obj.get("callback") or "").strip()
        cb_var_str = str(cb_obj.get("callback_var") or "{}").strip()
        if not cb_str:
            raise CloudProviderError("provider_error", "115 上传初始化返回的 callback 为空")
        return (
            base64.b64encode(cb_str.encode("utf-8")).decode("ascii"),
            base64.b64encode(cb_var_str.encode("utf-8")).decode("ascii"),
        )

    def _get_oss_sts_token(self, access_token: str) -> dict[str, str]:
        _, tok_data = self._request_115("GET", "/open/upload/get_token", access_token)
        if not isinstance(tok_data, dict):
            raise CloudProviderError("provider_error", "115 上传临时凭据响应格式非法")
        required = ("endpoint", "AccessKeyId", "AccessKeySecret", "SecurityToken")
        out: dict[str, str] = {}
        for k in required:
            val = str(tok_data.get(k) or "").strip()
            if not val:
                raise CloudProviderError("provider_error", f"115 上传临时凭据缺少字段 {k}")
            out[k] = val
        return out


    def list_remote_snapshot(
        self,
        *,
        access_token: str,
        cloud_path: str,
        io_guard: TransferIoGuard | None = None,
        ensure_root: bool = True,
        skip_exclusion_record: bool = False,
        excluded_paths: set[str] | None = None,
    ) -> tuple[list[dict[str, Any]], set[str]]:
        guard = io_guard or TransferIoGuard()
        root_cid = self._resolve_folder_cid(access_token, cloud_path, ensure_create=ensure_root)
        remote_entries: list[dict[str, Any]] = []
        remote_folders: set[str] = set()
        seen_folder_ids: set[str] = {root_cid}

        def _walk_115(cid: str, rel_prefix: str) -> None:
            if not guard.is_live():
                return
            for item in self._list_children(access_token, cid):
                if not guard.is_live():
                    return
                name = _validate_safe_remote_entry_name(str(item.get("fn") or ""))
                rel_posix = f"{rel_prefix}/{name}" if rel_prefix else name
                raw_fc = item.get("fc")
                if isinstance(raw_fc, bool) or raw_fc is None:
                    raise CloudProviderError(
                        "provider_error",
                        f"115 目录项 ({rel_posix}) 缺少或包含非法类型字段 fc={raw_fc!r}",
                    )
                fc = str(raw_fc).strip()
                fid = str(item.get("fid") or "").strip()
                if not fid:
                    raise CloudProviderError("provider_error", f"115 目录项 ({rel_posix}) 缺少 fid")
                if fc == "0":
                    if fid in seen_folder_ids:
                        raise CloudProviderError("provider_error", f"115 目录树存在循环引用 ({rel_posix})")
                    if rel_posix in remote_folders:
                        raise SecurityBoundaryError(
                            "CLOUD_PATH_CONFLICT",
                            f"115 云端目录存在重名子目录冲突: {rel_posix!r}",
                            int(HTTPStatus.CONFLICT),
                        )
                    remote_folders.add(rel_posix)
                    seen_folder_ids.add(fid)
                    try:
                        _walk_115(fid, rel_posix)
                    finally:
                        seen_folder_ids.discard(fid)
                elif fc == "1":
                    pc = str(item.get("pc") or "").strip()
                    if not pc:
                        raise CloudProviderError("provider_error", f"115 文件 ({rel_posix}) 缺少提取码 pc")
                    f_size = max(0, _parse_provider_int(item.get("fs"), field_name="fs", default=0))
                    excl_reason = guard.match_exclusion(rel_posix, f_size)
                    if excl_reason is not None:
                        if excluded_paths is not None:
                            excluded_paths.add(rel_posix)
                        if not skip_exclusion_record:
                            guard.record_transfer_event(
                                path=rel_posix,
                                direction="download",
                                status="skipped",
                                bytes_count=f_size,
                                reason=excl_reason,
                            )
                        continue
                    mtime_sec = _safe_int(item.get("te") or item.get("tp") or item.get("t"), 0)
                    remote_entries.append(
                        {
                            "fid": fid,
                            "remoteId": fid,
                            "pickCode": pc,
                            "relPosix": rel_posix,
                            "size": f_size,
                            "sha1": str(item.get("sha1") or "").strip().lower(),
                            "mtimeSec": max(0, mtime_sec),
                        }
                    )
                else:
                    raise CloudProviderError(
                        "provider_error",
                        f"115 目录项 ({rel_posix}) 包含未知类型字段 fc={raw_fc!r}",
                    )

        _walk_115(root_cid, "")
        return remote_entries, remote_folders

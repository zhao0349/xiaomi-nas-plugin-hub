"""AliyunDrive OpenAPI client, drive/folder resolution, listing, and snapshot helpers."""

from __future__ import annotations

from http import HTTPStatus
from shared.plugin_runtime.errors import SecurityBoundaryError
from shared.plugin_families.cloudsync.policy import TRANSFER_CHUNK_BYTES, normalize_cloud_remote_path
from shared.plugin_families.cloudsync.transport import _validate_provider_transfer_url

import json
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

from shared.plugin_families.cloudsync.files import _validate_safe_remote_entry_name
from shared.plugin_families.cloudsync.io_guard import TransferIoGuard
from shared.plugin_families.cloudsync.policy import (
    PROVIDER_USER_AGENT,
    CloudProviderError,
    _parse_provider_int,
)
from shared.plugin_families.cloudsync.transport import (
    _build_transfer_opener,
    _extract_loopback_test_origins,
    _read_http_error_body_safe,
    _urlopen_transfer,
)
from .envelope import validate_alipan_api_payload

DEFAULT_ALIPAN_PART_BYTES = 4 * 1024 * 1024


class AliyunDriveClientMixin:
    """Core AliyunDrive OpenAPI request, directory traversal, and snapshot operations."""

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

    def _post_alipan(
        self,
        route: str,
        access_token: str,
        payload: dict[str, Any],
        *,
        required_keys: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        req = urllib.request.Request(
            f"{self.api_base}{route}",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": PROVIDER_USER_AGENT,
            },
            method="POST",
        )
        try:
            with _urlopen_transfer(req, timeout=self.timeout_sec, opener=self._transfer_opener) as resp:
                raw = resp.read(524288)
        except urllib.error.HTTPError as exc:
            code = exc.code
            err_raw = _read_http_error_body_safe(exc, max_bytes=16384)
            if err_raw:
                try:
                    err_json = json.loads(err_raw.decode("utf-8"))
                    validate_alipan_api_payload(err_json, context=route)
                except CloudProviderError:
                    raise
                except Exception:
                    pass
            if code in (401, 403):
                raise CloudProviderError("auth_expired", f"阿里云盘授权已失效 (HTTP {code})") from exc
            if code == 404:
                raise CloudProviderError("not_found", f"阿里云盘远端资源或上传会话不存在或已过期 (HTTP {code})") from exc
            raise CloudProviderError("network_error", f"阿里云盘接口响应异常 (HTTP {code})") from exc
        except Exception as exc:
            raise self._map_http_error(exc) from exc

        if not raw:
            raise CloudProviderError("provider_error", f"阿里云盘接口 ({route}) 返回空响应")
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise CloudProviderError("provider_error", f"阿里云盘接口 ({route}) 返回非法 JSON") from exc
        return validate_alipan_api_payload(parsed, context=route, required_keys=required_keys)

    def get_default_drive_id(self, access_token: str) -> str:
        info = self._post_alipan(
            "/adrive/v1.0/user/getDriveInfo",
            access_token,
            {},
            required_keys=("default_drive_id",),
        )
        drive_id = str(info.get("default_drive_id") or "").strip()
        if not drive_id:
            raise CloudProviderError("provider_error", "阿里云盘未返回有效的 default_drive_id")
        return drive_id

    def _resolve_folder_id(
        self,
        access_token: str,
        drive_id: str,
        cloud_path: str,
        *,
        ensure_create: bool,
    ) -> str:
        norm = normalize_cloud_remote_path(cloud_path)
        if norm == "/":
            return "root"
        if not ensure_create:
            try:
                res = self._post_alipan(
                    "/adrive/v1.0/openFile/get_by_path",
                    access_token,
                    {"drive_id": drive_id, "file_path": norm},
                    required_keys=("file_id", "type"),
                )
            except CloudProviderError as exc:
                if exc.reason == "not_found":
                    raise CloudProviderError("provider_error", f"阿里云盘目录不存在: {norm}") from exc
                raise
            if str(res.get("type") or "") != "folder" or not str(res.get("file_id") or "").strip():
                raise CloudProviderError("provider_error", f"阿里云盘目标路径不是目录: {norm}")
            return str(res["file_id"]).strip()

        parent_id = "root"
        for seg in [s for s in norm.split("/") if s]:
            created = self._post_alipan(
                "/adrive/v1.0/openFile/create",
                access_token,
                {
                    "drive_id": drive_id,
                    "parent_file_id": parent_id,
                    "name": seg,
                    "type": "folder",
                    "check_name_mode": "refuse",
                },
                required_keys=("file_id",),
            )
            if created.get("type") is not None and str(created.get("type")).strip() != "folder":
                raise CloudProviderError("provider_error", f"阿里云盘目标路径不是目录: {seg}")
            fid = str(created.get("file_id") or "").strip()
            if not fid:
                raise CloudProviderError("provider_error", f"阿里云盘目录创建未返回 file_id: {seg}")
            parent_id = fid
        return parent_id

    def _get_part_upload_url(
        self,
        access_token: str,
        drive_id: str,
        file_id: str,
        upload_id: str,
        part_number: int,
    ) -> str:
        res = self._post_alipan(
            "/adrive/v1.0/openFile/getUploadUrl",
            access_token,
            {
                "drive_id": drive_id,
                "file_id": file_id,
                "upload_id": upload_id,
                "part_info_list": [{"part_number": part_number}],
            },
            required_keys=("part_info_list",),
        )
        plist = res.get("part_info_list")
        if not isinstance(plist, list) or not plist or not isinstance(plist[0], dict):
            raise CloudProviderError("provider_error", "阿里云盘 getUploadUrl 未返回有效分片地址")
        upload_url = _validate_provider_transfer_url(
            str(plist[0].get("upload_url") or ""),
            context="aliyundrive upload",
            allowed_origins=self._allowed_test_origins,
        )
        return upload_url

    def _list_remote_file_index(
        self, access_token: str, drive_id: str, folder_id: str
    ) -> dict[str, Any]:
        by_name: dict[str, list[dict[str, Any]]] = {}
        by_fid: dict[str, dict[str, Any]] = {}
        marker: str | None = None
        seen_markers: set[str] = set()
        while True:
            req_body: dict[str, Any] = {
                "drive_id": drive_id,
                "parent_file_id": folder_id,
                "limit": 200,
            }
            if marker:
                req_body["marker"] = marker
            res = self._post_alipan(
                "/adrive/v1.0/openFile/list",
                access_token,
                req_body,
                required_keys=("items",),
            )
            items = res.get("items")
            if not isinstance(items, list):
                raise CloudProviderError("provider_error", "阿里云盘文件列表 items 不是数组")
            for item in items:
                if not isinstance(item, dict) or str(item.get("type") or "").strip() != "file":
                    continue
                fname = str(item.get("name") or "")
                if not fname:
                    continue
                try:
                    fsize = int(item["size"]) if item.get("size") is not None else -1
                except (TypeError, ValueError):
                    fsize = -1
                hash_name = str(item.get("content_hash_name") or "sha1").lower()
                c_hash = str(item.get("content_hash") or "").strip().upper() if hash_name == "sha1" else ""
                fid = str(item.get("file_id") or "").strip()
                entry = {
                    "fid": fid,
                    "name": fname,
                    "size": fsize,
                    "sha1": c_hash,
                }
                by_name.setdefault(fname, []).append(entry)
                if fid:
                    by_fid[fid] = entry
            next_marker = str(res.get("next_marker") or "").strip()
            if not next_marker:
                break
            if next_marker in seen_markers:
                raise CloudProviderError("provider_error", "阿里云盘文件列表分页游标出现重复循环")
            seen_markers.add(next_marker)
            marker = next_marker
        return {"by_name": by_name, "by_fid": by_fid}


    def list_remote_snapshot(
        self,
        *,
        access_token: str,
        cloud_path: str,
        io_guard: TransferIoGuard | None = None,
        ensure_root: bool = True,
        skip_exclusion_record: bool = False,
        excluded_paths: set[str] | None = None,
    ) -> tuple[list[dict[str, Any]], set[str], str]:
        guard = io_guard or TransferIoGuard()
        drive_id = self.get_default_drive_id(access_token)
        if not guard.is_live():
            return [], set(), drive_id
        root_folder_id = self._resolve_folder_id(access_token, drive_id, cloud_path, ensure_create=ensure_root)
        remote_entries: list[dict[str, Any]] = []
        remote_folders: set[str] = set()
        seen_folder_ids: set[str] = {root_folder_id}

        def _parse_iso_epoch(raw_ts: Any) -> int:
            if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool):
                return max(0, int(raw_ts))
            if isinstance(raw_ts, str) and raw_ts.strip():
                s = raw_ts.strip()
                if s.isdigit():
                    return max(0, int(s))
                try:
                    import datetime as _dt

                    iso = s[:-1] + "+00:00" if s.endswith("Z") else s
                    return max(0, int(_dt.datetime.fromisoformat(iso).timestamp()))
                except ValueError:
                    return 0
            return 0

        def _walk_alipan(folder_id: str, rel_prefix: str) -> None:
            marker: str | None = None
            seen_markers: set[str] = set()
            while True:
                if not guard.is_live():
                    return
                req_body: dict[str, Any] = {
                    "drive_id": drive_id,
                    "parent_file_id": folder_id,
                    "limit": 200,
                }
                if marker:
                    req_body["marker"] = marker
                res = self._post_alipan(
                    "/adrive/v1.0/openFile/list",
                    access_token,
                    req_body,
                    required_keys=("items",),
                )
                items = res.get("items")
                if not isinstance(items, list):
                    raise CloudProviderError("provider_error", "阿里云盘文件列表 items 不是数组")
                for item in items:
                    if not isinstance(item, dict):
                        raise CloudProviderError("provider_error", "阿里云盘文件列表包含非对象条目")
                    name = _validate_safe_remote_entry_name(str(item.get("name") or ""))
                    fid = str(item.get("file_id") or "").strip()
                    if not fid:
                        raise CloudProviderError("provider_error", f"阿里云盘目录项 ({name}) 缺少 file_id")
                    rel_posix = f"{rel_prefix}/{name}" if rel_prefix else name
                    raw_type = item.get("type")
                    if not isinstance(raw_type, str):
                        raise CloudProviderError(
                            "provider_error",
                            f"阿里云盘目录项 ({rel_posix}) 缺少或包含非法类型字段 type={raw_type!r}",
                        )
                    item_type = raw_type.strip()
                    if item_type == "folder":
                        if fid in seen_folder_ids:
                            raise CloudProviderError("provider_error", f"阿里云盘目录树存在循环引用 ({rel_posix})")
                        if rel_posix in remote_folders:
                            raise SecurityBoundaryError(
                                "CLOUD_PATH_CONFLICT",
                                f"阿里云盘目录存在重名子目录冲突: {rel_posix!r}",
                                int(HTTPStatus.CONFLICT),
                            )
                        remote_folders.add(rel_posix)
                        seen_folder_ids.add(fid)
                        try:
                            _walk_alipan(fid, rel_posix)
                        finally:
                            seen_folder_ids.discard(fid)
                    elif item_type == "file":
                        hash_name = str(item.get("content_hash_name") or "sha1").lower()
                        c_hash = str(item.get("content_hash") or "").strip().lower() if hash_name == "sha1" else ""
                        f_size = max(0, _parse_provider_int(item.get("size"), field_name="size", default=0))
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
                        mtime_sec = _parse_iso_epoch(item.get("updated_at") or item.get("created_at"))
                        remote_entries.append(
                            {
                                "fileId": fid,
                                "remoteId": fid,
                                "relPosix": rel_posix,
                                "size": f_size,
                                "sha1": c_hash,
                                "mtimeSec": mtime_sec,
                            }
                        )
                    else:
                        raise CloudProviderError(
                            "provider_error",
                            f"阿里云盘目录项 ({rel_posix}) 包含未知类型字段 type={raw_type!r}",
                        )
                next_marker = str(res.get("next_marker") or "").strip()
                if not next_marker:
                    break
                if next_marker in seen_markers:
                    raise CloudProviderError("provider_error", "阿里云盘目录分页游标出现重复循环")
                seen_markers.add(next_marker)
                marker = next_marker

        _walk_alipan(root_folder_id, "")
        return remote_entries, remote_folders, drive_id

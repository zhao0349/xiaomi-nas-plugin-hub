"""AliyunDrive Open API (`openapi.alipan.com`) upload implementation."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from shared.plugin_families.cloudsync.filters import (
    CloudProviderError,
    _TransferJobAborted,
    _parse_provider_int,
    _parse_strict_non_negative_int,
    _safe_int,
    normalize_cloud_remote_path,
)
from shared.plugin_families.cloudsync.io_guard import TransferIoGuard
from shared.plugin_families.cloudsync.ledger import _ShardedTransferLedger
from shared.plugin_families.cloudsync.private_io import (
    _confirm_remote_upload_entry,
    _file_identity_fields,
    _open_regular_file_rb,
    _record_matches_file_identity,
    _require_same_file,
    _require_same_file_path,
    _valid_sha1_upper,
)
from shared.plugin_families.cloudsync.security_bridge import (
    PROVIDER_USER_AGENT,
    TRANSFER_CHUNK_BYTES,
)
from shared.plugin_families.cloudsync.transfer_fs import (
    _BoundedFileSliceReader,
    _collect_local_regular_files,
    _compute_file_sha1_and_pre128k_upper,
    _validate_safe_remote_entry_name,
)
from shared.plugin_families.cloudsync.transfer_http import (
    _BaseOpenTransferAdapter,
    _map_storage_http_error,
    _validate_provider_transfer_url,
    _read_http_error_body_safe,
    _urlopen_transfer,
)
from .envelope import validate_alipan_api_payload


class _AliyunDriveUploadMixin(_BaseOpenTransferAdapter):
    """Upload, drive/folder resolution, and Alipan API request helpers."""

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

    def execute_upload(
        self,
        *,
        access_token: str,
        host_nas_dir: Path,
        cloud_path: str,
        resume_offset_bytes: int,
        progress_callback: Callable[[int, int, bool], bool],
        upload_state_factory: Callable[[str], Path] | None,
        io_guard: TransferIoGuard | None = None,
        verify_content: bool = False,
        only_rel_paths: set[str] | None = None,
        finalize_progress: bool = True,
        skip_exclusion_record: bool = False,
    ) -> dict[str, Any]:
        guard = io_guard or TransferIoGuard()
        if not guard.is_live():
            return {"aborted": True, "offsetBytes": resume_offset_bytes}

        def _on_local_excluded(rel_p: str, f_sz: int, reason: str) -> None:
            if not skip_exclusion_record:
                guard.record_transfer_event(
                    path=rel_p,
                    direction="upload",
                    status="skipped",
                    bytes_count=f_sz,
                    reason=reason,
                )

        local_entries = _collect_local_regular_files(
            host_nas_dir,
            filters=guard.filters,
            on_excluded=_on_local_excluded,
        )
        if only_rel_paths is not None:
            local_entries = [e for e in local_entries if e[0] in only_rel_paths]
        total_bytes = sum(sz for _, _, sz, _ in local_entries)
        drive_id = self.get_default_drive_id(access_token)
        root_folder_id = self._resolve_folder_id(access_token, drive_id, cloud_path, ensure_create=True)
        if not guard.is_live():
            return {"aborted": True, "offsetBytes": resume_offset_bytes}
        target_root_id = f"alipan:{drive_id}:{root_folder_id}"

        committed_prev = guard.read_committed_upload_manifest(
            cloud_path=cloud_path,
            target_root_id=target_root_id,
            upload_state_factory=upload_state_factory,
        )
        ledger = guard.read_transfer_ledger(upload_state_factory=upload_state_factory)
        raw_completed = ledger.get("completedFiles") if isinstance(ledger.get("completedFiles"), dict) else {}
        raw_partials = ledger.get("partialFiles") if isinstance(ledger.get("partialFiles"), list) else []
        current_paths = {rel_p for rel_p, _, _, _ in local_entries}
        for stale_rel in raw_partials:
            if isinstance(stale_rel, str) and stale_rel not in current_paths:
                guard.clear_upload_state(f"ali-up-{stale_rel}", upload_state_factory=upload_state_factory)
        active_partials: set[str] = {
            str(p) for p in raw_partials if isinstance(p, str) and p in current_paths
        }
        merged_completed_ali = {**committed_prev, **raw_completed}
        completed_files: dict[str, dict[str, Any]] = {
            str(k): dict(v)
            for k, v in merged_completed_ali.items()
            if isinstance(k, str) and k in current_paths and isinstance(v, dict)
        }
        ali_up_ledger = _ShardedTransferLedger(
            direction="upload",
            guard=guard,
            upload_state_factory=upload_state_factory,
            completed_files=completed_files,
            partial_files=active_partials,
        )
        if (
            any(k not in current_paths for k in raw_completed)
            or len(active_partials) != len(raw_partials)
            or (ledger.get("version") == 1 and raw_completed)
            or any(k in current_paths and k not in raw_completed for k in committed_prev)
        ):
            if not ali_up_ledger.flush_all():
                return {"aborted": True, "offsetBytes": 0}

        with guard.bind_transfer_ledger(ali_up_ledger):
            folder_cache: dict[str, str] = {"": root_folder_id}
            remote_dir_cache: dict[str, dict[str, Any]] = {}
            global_cursor = 0
            last_skip_pct = -1

            for rel_posix, file_path, file_size, file_identity in local_entries:
                if not guard.is_live():
                    return {"aborted": True, "offsetBytes": global_cursor}

                sess_key = f"ali-up-{rel_posix}"
                saved_sess = (
                    guard.read_upload_state(sess_key, upload_state_factory=upload_state_factory)
                    if (rel_posix in active_partials or rel_posix not in completed_files)
                    else None
                )

                rel_obj = Path(rel_posix)
                parent_rel = rel_obj.parent.as_posix() if rel_obj.parent.as_posix() != "." else ""
                if parent_rel not in folder_cache:
                    sub_cloud = f"{cloud_path.rstrip('/')}/{parent_rel}"
                    folder_cache[parent_rel] = self._resolve_folder_id(
                        access_token, drive_id, sub_cloud, ensure_create=True
                    )
                    if not guard.is_live():
                        return {"aborted": True, "offsetBytes": global_cursor}
                parent_folder_id = folder_cache[parent_rel]

                # Fast-skip unchanged files in regular incremental runs using stored stat identity
                # + live remote confirmation without reading local bytes; explicit full content
                # verification (verify_content=True) always reads file bytes instead of trusting cache.
                done_rec = completed_files.get(rel_posix)
                done_sha1 = _valid_sha1_upper(done_rec.get("sha1")) if isinstance(done_rec, dict) else ""
                done_candidate = (
                    isinstance(done_rec, dict)
                    and not isinstance(saved_sess, dict)
                    and _safe_int(done_rec.get("size"), -1) == file_size
                    and bool(done_sha1)
                    and str(done_rec.get("driveId") or "") == drive_id
                    and str(done_rec.get("parentDirId") or "") == parent_folder_id
                )
                stat_matched = (
                    not verify_content
                    and done_candidate
                    and _record_matches_file_identity(done_rec, file_identity)
                )
                remote_confirmed = False
                if stat_matched:
                    assert isinstance(done_rec, dict)
                    if parent_folder_id not in remote_dir_cache:
                        remote_dir_cache[parent_folder_id] = self._list_remote_file_index(
                            access_token, drive_id, parent_folder_id
                        )
                        if not guard.is_live():
                            return {"aborted": True, "offsetBytes": global_cursor}
                    remote_confirmed = _confirm_remote_upload_entry(
                        remote_dir_cache[parent_folder_id], done_rec, rel_obj.name, file_size, done_sha1
                    )
                if remote_confirmed:
                    _require_same_file_path(file_path, file_identity)
                    global_cursor += file_size
                    pct_done = min(99, int(global_cursor * 100 // max(1, total_bytes)))
                    if pct_done != last_skip_pct:
                        last_skip_pct = pct_done
                        if not progress_callback(pct_done, global_cursor, False):
                            return {"aborted": True, "offsetBytes": global_cursor}
                    continue

                file_sha1, _ = _compute_file_sha1_and_pre128k_upper(file_path, guard, file_identity)
                if done_candidate and not stat_matched and done_sha1 == file_sha1:
                    assert isinstance(done_rec, dict)
                    if parent_folder_id not in remote_dir_cache:
                        remote_dir_cache[parent_folder_id] = self._list_remote_file_index(
                            access_token, drive_id, parent_folder_id
                        )
                        if not guard.is_live():
                            return {"aborted": True, "offsetBytes": global_cursor}
                    if _confirm_remote_upload_entry(
                        remote_dir_cache[parent_folder_id], done_rec, rel_obj.name, file_size, file_sha1
                    ):
                        refreshed_rec = {
                            **done_rec,
                            "sha1": file_sha1,
                            **_file_identity_fields(file_identity),
                        }
                        if not ali_up_ledger.record_completed(rel_posix, refreshed_rec):
                            return {"aborted": True, "offsetBytes": global_cursor}
                        global_cursor += file_size
                        pct_done = min(99, int(global_cursor * 100 // max(1, total_bytes)))
                        if pct_done != last_skip_pct:
                            last_skip_pct = pct_done
                            if not progress_callback(pct_done, global_cursor, False):
                                return {"aborted": True, "offsetBytes": global_cursor}
                        continue
                if rel_posix in completed_files:
                    if not ali_up_ledger.remove_completed(rel_posix):
                        return {"aborted": True, "offsetBytes": global_cursor}

                resuming_file = (
                    isinstance(saved_sess, dict)
                    and saved_sess.get("driveId") == drive_id
                    and saved_sess.get("parentFolderId") == parent_folder_id
                    and saved_sess.get("sha1") == file_sha1
                    and _safe_int(saved_sess.get("fileSize"), -1) == file_size
                    and bool(saved_sess.get("fileId"))
                    and bool(saved_sess.get("uploadId"))
                )
                part_bytes = (
                    max(
                        TRANSFER_CHUNK_BYTES,
                        _parse_provider_int(
                            saved_sess.get("partBytes"),
                            field_name="partBytes",
                            default=self.part_bytes,
                        ),
                    )
                    if resuming_file and isinstance(saved_sess, dict)
                    else self.part_bytes
                )
                num_parts = max(1, (file_size + part_bytes - 1) // part_bytes) if file_size > 0 else 1

                completed_parts: set[int] = set()
                completed_bytes_init = 0
                if resuming_file:
                    assert isinstance(saved_sess, dict)
                    raw_completed_parts = saved_sess.get("completedParts") or []
                    if not isinstance(raw_completed_parts, list):
                        raise CloudProviderError("provider_error", "阿里云盘续传分片记录格式非法")
                    completed_parts = {
                        _parse_provider_int(x, field_name="partNumber")
                        for x in raw_completed_parts
                    }
                    completed_bytes_init = sum(
                        min(part_bytes, max(0, file_size - (pnum - 1) * part_bytes))
                        for pnum in completed_parts
                        if 1 <= pnum <= num_parts
                    )
                init_offset = min(global_cursor + file_size, global_cursor + completed_bytes_init)
                pct_start = int(init_offset * 100 // max(1, total_bytes))
                if not progress_callback(min(99, pct_start), init_offset, False):
                    return {"aborted": True, "offsetBytes": init_offset}

                part_urls: dict[int, str] = {}
                if resuming_file:
                    assert isinstance(saved_sess, dict)
                    file_id = str(saved_sess["fileId"])
                    upload_id = str(saved_sess["uploadId"])
                else:
                    create_res = self._post_alipan(
                        "/adrive/v1.0/openFile/create",
                        access_token,
                        {
                            "drive_id": drive_id,
                            "parent_file_id": parent_folder_id,
                            "name": rel_obj.name,
                            "type": "file",
                            "check_name_mode": "auto_rename",
                            "size": file_size,
                            "content_hash": file_sha1.lower(),
                            "content_hash_name": "sha1",
                            "part_info_list": [{"part_number": i} for i in range(1, num_parts + 1)],
                        },
                        required_keys=("file_id",),
                    )
                    file_id = str(create_res.get("file_id") or "").strip()
                    if not file_id:
                        raise CloudProviderError("provider_error", "阿里云盘创建文件未返回 file_id")
                    is_rapid = create_res.get("rapid_upload") is True
                    is_exist = create_res.get("exist") is True
                    if is_rapid or is_exist:
                        if is_rapid:
                            rapid_hash_name = str(create_res.get("content_hash_name") or "sha1").strip().lower()
                            rapid_hash = str(create_res.get("content_hash") or "").strip().upper()
                            if rapid_hash and (rapid_hash_name != "sha1" or rapid_hash != file_sha1):
                                raise CloudProviderError(
                                    "provider_error",
                                    f"阿里云盘秒传校验哈希不一致: {rel_obj.name}",
                                )
                        else:
                            meta_doc = create_res
                            if "content_hash" not in meta_doc or "size" not in meta_doc:
                                meta_doc = self._post_alipan(
                                    "/adrive/v1.0/openFile/get",
                                    access_token,
                                    {"drive_id": drive_id, "file_id": file_id},
                                    required_keys=("file_id",),
                                )
                            meta_type = str(meta_doc.get("type") or "file").strip()
                            meta_size = _safe_int(meta_doc.get("size"), -1)
                            meta_hash_name = str(meta_doc.get("content_hash_name") or "sha1").strip().lower()
                            meta_hash = str(meta_doc.get("content_hash") or "").strip().upper()
                            if (
                                meta_type != "file"
                                or meta_size != file_size
                                or meta_hash_name != "sha1"
                                or meta_hash != file_sha1
                            ):
                                raise CloudProviderError(
                                    "provider_error",
                                    f"阿里云盘远端已存在同名条目且内容校验不一致: {rel_obj.name}",
                                )
                        guard.clear_upload_state(sess_key, upload_state_factory=upload_state_factory)
                        active_partials.discard(rel_posix)
                        if not ali_up_ledger.record_completed(
                            rel_posix,
                            {
                                "size": file_size,
                                "sha1": file_sha1,
                                "driveId": drive_id,
                                "parentDirId": parent_folder_id,
                                "remoteFileId": file_id,
                                **_file_identity_fields(file_identity),
                            },
                        ):
                            return {"aborted": True, "offsetBytes": global_cursor}
                        guard.record_transfer_event(
                            path=rel_posix,
                            direction="upload",
                            status="transferred",
                            bytes_count=file_size,
                        )
                        global_cursor += file_size
                        pct_rapid = int(global_cursor * 100 // max(1, total_bytes))
                        if not progress_callback(min(99, pct_rapid), global_cursor, False):
                            return {"aborted": True, "offsetBytes": global_cursor}
                        continue

                    upload_id = str(create_res.get("upload_id") or "").strip()
                    if not upload_id:
                        raise CloudProviderError("provider_error", "阿里云盘创建分片上传未返回 upload_id")
                    for p_item in create_res.get("part_info_list") or []:
                        if isinstance(p_item, dict) and p_item.get("part_number") and p_item.get("upload_url"):
                            part_urls[_parse_provider_int(p_item["part_number"], field_name="part_number")] = (
                                _validate_provider_transfer_url(
                                    str(p_item["upload_url"]),
                                    context="aliyundrive upload",
                                    allowed_origins=self._allowed_test_origins,
                                )
                            )
                    completed_parts = set()
                    if not guard.save_upload_state(
                        sess_key,
                        {
                            "driveId": drive_id,
                            "parentFolderId": parent_folder_id,
                            "fileId": file_id,
                            "uploadId": upload_id,
                            "sha1": file_sha1,
                            "fileSize": file_size,
                            "partBytes": part_bytes,
                            "completedParts": [],
                        },
                        upload_state_factory=upload_state_factory,
                    ):
                        return {"aborted": True, "offsetBytes": global_cursor}
                    if rel_posix not in active_partials:
                        active_partials.add(rel_posix)
                        if not ali_up_ledger.flush_header_if_changed():
                            return {"aborted": True, "offsetBytes": global_cursor}

                try:
                    for part_num in range(1, num_parts + 1):
                        part_offset = (part_num - 1) * part_bytes
                        part_len = min(part_bytes, file_size - part_offset) if file_size > 0 else 0
                        if part_num in completed_parts:
                            pct_skip = int((global_cursor + part_offset + part_len) * 100 // max(1, total_bytes))
                            if not progress_callback(min(99, pct_skip), global_cursor + part_offset + part_len, False):
                                return {"aborted": True, "offsetBytes": global_cursor + part_offset + part_len}
                            continue

                        pct_before = int((global_cursor + part_offset) * 100 // max(1, total_bytes))
                        if not progress_callback(min(99, pct_before), global_cursor + part_offset, False):
                            return {"aborted": True, "offsetBytes": global_cursor + part_offset}

                        upload_url = _validate_provider_transfer_url(
                            part_urls.get(part_num)
                            or self._get_part_upload_url(access_token, drive_id, file_id, upload_id, part_num),
                            context="aliyundrive upload",
                            resolve_dns=False,
                            allowed_origins=self._allowed_test_origins,
                        )
                        put_headers = {
                            "Content-Type": "application/octet-stream",
                            "Content-Length": str(part_len),
                            "User-Agent": PROVIDER_USER_AGENT,
                        }
                        try:
                            with _BoundedFileSliceReader(file_path, part_offset, part_len, guard, file_identity) as slice_reader:
                                put_req = urllib.request.Request(
                                    upload_url,
                                    data=slice_reader,  # type: ignore[arg-type]
                                    headers=put_headers,
                                    method="PUT",
                                )
                                with _urlopen_transfer(
                                    put_req, timeout=self.timeout_sec, opener=self._transfer_opener
                                ) as resp_put:
                                    resp_put.read(4096)
                        except _TransferJobAborted:
                            raise
                        except Exception as exc:
                            raise _map_storage_http_error(
                                exc,
                                fallback_mapper=self._map_http_error,
                                allow_not_found=resuming_file,
                            ) from exc

                        completed_parts.add(part_num)
                        if not guard.save_upload_state(
                            sess_key,
                            {
                                "driveId": drive_id,
                                "parentFolderId": parent_folder_id,
                                "fileId": file_id,
                                "uploadId": upload_id,
                                "sha1": file_sha1,
                                "fileSize": file_size,
                                "partBytes": part_bytes,
                                "completedParts": sorted(completed_parts),
                            },
                            upload_state_factory=upload_state_factory,
                        ):
                            return {"aborted": True, "offsetBytes": global_cursor + part_offset}
                        done_in_file = part_offset + part_len
                        pct_after = int((global_cursor + done_in_file) * 100 // max(1, total_bytes))
                        if not progress_callback(min(99, pct_after), global_cursor + done_in_file, False):
                            return {"aborted": True, "offsetBytes": global_cursor + done_in_file}

                    comp_res = self._post_alipan(
                        "/adrive/v1.0/openFile/complete",
                        access_token,
                        {"drive_id": drive_id, "file_id": file_id, "upload_id": upload_id},
                        required_keys=("file_id",),
                    )
                except CloudProviderError as exc:
                    if resuming_file and exc.reason == "not_found":
                        guard.clear_upload_state(sess_key, upload_state_factory=upload_state_factory)
                        active_partials.discard(rel_posix)
                        ali_up_ledger.flush_header_if_changed()
                    raise
                comp_fid = str(comp_res.get("file_id") or "").strip()
                if comp_fid != file_id:
                    raise CloudProviderError("provider_error", "阿里云盘合并完成回执 file_id 不一致")
                if comp_res.get("size") is not None and _parse_provider_int(
                    comp_res["size"], field_name="size"
                ) != file_size:
                    raise CloudProviderError("provider_error", "阿里云盘合并完成回执大小不一致")
                comp_hash = str(comp_res.get("content_hash") or "").strip().upper()
                if comp_hash and (str(comp_res.get("content_hash_name") or "sha1").strip().lower() != "sha1"
                                  or comp_hash != file_sha1):
                    raise CloudProviderError("provider_error", "阿里云盘合并完成回执 SHA-1 不一致")
                guard.clear_upload_state(sess_key, upload_state_factory=upload_state_factory)
                active_partials.discard(rel_posix)
                if not ali_up_ledger.record_completed(
                    rel_posix,
                    {
                        "size": file_size,
                        "sha1": file_sha1,
                        "driveId": drive_id,
                        "parentDirId": parent_folder_id,
                        "remoteFileId": comp_fid,
                        **_file_identity_fields(file_identity),
                    },
                ):
                    return {"aborted": True, "offsetBytes": global_cursor}
                guard.record_transfer_event(
                    path=rel_posix,
                    direction="upload",
                    status="transferred",
                    bytes_count=file_size,
                )
                global_cursor += file_size

            if not ali_up_ledger.flush():
                return {"aborted": True, "offsetBytes": total_bytes}
            if finalize_progress:
                if not progress_callback(100, total_bytes, False):
                    return {"aborted": True, "offsetBytes": total_bytes}
            if only_rel_paths is None:
                if not guard.save_committed_upload_manifest(
                    completed_files,
                    cloud_path=cloud_path,
                    target_root_id=target_root_id,
                    upload_state_factory=upload_state_factory,
                ):
                    return {"aborted": True, "offsetBytes": total_bytes}
        if only_rel_paths is None:
            guard.clear_transfer_ledger(upload_state_factory=upload_state_factory)
        if finalize_progress:
            progress_callback(100, total_bytes, True)
        return {"completed": True, "transferredBytes": total_bytes}

"""Authentic AliyunDrive Open API (`openapi.alipan.com`) transfer adapter."""

from __future__ import annotations

import collections
import os
import re
import time
from collections.abc import Callable
from http import HTTPStatus
from pathlib import Path
from typing import Any

from hub.security import SecurityBoundaryError
from shared.plugin_families.cloudsync.filters import (
    CloudProviderError,
    _TransferJobAborted,
    _parse_provider_int,
    _parse_strict_non_negative_int,
    _safe_int,
)
from shared.plugin_families.cloudsync.io_guard import TransferIoGuard
from shared.plugin_families.cloudsync.ledger import _ShardedTransferLedger
from shared.plugin_families.cloudsync.private_io import (
    _file_identity_fields,
    _record_matches_file_identity,
    _valid_sha1_upper,
)
from shared.plugin_families.cloudsync.security_bridge import PROVIDER_USER_AGENT
from shared.plugin_families.cloudsync.transfer_fs import (
    _prepare_safe_dest_path,
    _validate_download_manifest_targets,
    _validate_safe_remote_entry_name,
    _verify_downloaded_local_file,
)
from shared.plugin_families.cloudsync.transfer_http import (
    _stream_download_with_range_and_verify,
    _validate_provider_transfer_url,
)
from .transfer_upload import _AliyunDriveUploadMixin


class AliyunDriveOpenTransferAdapter(_AliyunDriveUploadMixin):
    """Authentic AliyunDrive Open API (`openapi.alipan.com/adrive/v1.0/...`) transfer implementation."""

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

    def execute_download(
        self,
        *,
        access_token: str,
        host_nas_dir: Path,
        cloud_path: str,
        resume_offset_bytes: int,
        partial_file_factory: Callable[[str], Path],
        progress_callback: Callable[[int, int, bool], bool],
        upload_state_factory: Callable[[str], Path] | None = None,
        io_guard: TransferIoGuard | None = None,
        only_rel_paths: set[str] | None = None,
        dest_rel_overrides: dict[str, str] | None = None,
        finalize_progress: bool = True,
        skip_exclusion_record: bool = False,
    ) -> dict[str, Any]:
        guard = io_guard or TransferIoGuard()
        if not guard.is_live():
            return {"aborted": True, "offsetBytes": resume_offset_bytes}
        remote_entries, remote_folders, drive_id = self.list_remote_snapshot(
            access_token=access_token,
            cloud_path=cloud_path,
            io_guard=guard,
            ensure_root=False,
            skip_exclusion_record=skip_exclusion_record,
        )
        if not guard.is_live():
            return {"aborted": True, "offsetBytes": resume_offset_bytes}
        if only_rel_paths is not None:
            remote_entries = [e for e in remote_entries if str(e["relPosix"]) in only_rel_paths]
        save_root = host_nas_dir.resolve()
        if only_rel_paths is None:
            _validate_download_manifest_targets(save_root, remote_entries, remote_folders)
        remote_entries.sort(key=lambda e: str(e["relPosix"]))
        total_bytes = sum(int(e["size"]) for e in remote_entries)
        if not remote_entries:
            if only_rel_paths is None:
                guard.clear_transfer_ledger(upload_state_factory=upload_state_factory)
            if finalize_progress:
                progress_callback(100, 0, True)
            return {"completed": True, "transferredBytes": 0}

        ledger = guard.read_transfer_ledger(upload_state_factory=upload_state_factory)
        raw_completed = ledger.get("completedFiles") if isinstance(ledger.get("completedFiles"), dict) else {}
        raw_partials = ledger.get("partialFiles") if isinstance(ledger.get("partialFiles"), dict) else {}
        current_remote_paths = {str(e["relPosix"]) for e in remote_entries}
        completed_files: dict[str, dict[str, Any]] = {
            str(k): dict(v)
            for k, v in raw_completed.items()
            if isinstance(k, str) and k in current_remote_paths and isinstance(v, dict)
        }
        partial_files: dict[str, dict[str, Any]] = {
            str(k): dict(v)
            for k, v in raw_partials.items()
            if isinstance(k, str) and k in current_remote_paths and isinstance(v, dict)
        }
        ali_dl_ledger = _ShardedTransferLedger(
            direction="download",
            guard=guard,
            upload_state_factory=upload_state_factory,
            completed_files=completed_files,
            partial_files=partial_files,
        )
        if (
            len(completed_files) != len(raw_completed)
            or len(partial_files) != len(raw_partials)
            or (ledger.get("version") == 1 and completed_files)
        ):
            if not ali_dl_ledger.flush_all():
                return {"aborted": True, "offsetBytes": 0}

        save_root = host_nas_dir.resolve()
        global_cursor = 0
        last_skip_pct = -1
        with guard.bind_transfer_ledger(ali_dl_ledger):
            for entry in remote_entries:
                if not guard.is_live():
                    return {"aborted": True, "offsetBytes": global_cursor}
                rel_posix = str(entry["relPosix"])
                dest_rel = (dest_rel_overrides or {}).get(rel_posix, rel_posix)
                entry_fid = str(entry["fileId"])
                f_size = int(entry["size"])
                entry_sha1 = str(entry["sha1"] or "").lower()
                dest_file = _prepare_safe_dest_path(save_root, dest_rel, create_dirs=False)

                done_rec = completed_files.get(rel_posix)
                rec_sha1_ali = (
                    str(done_rec.get("sha1") or "").strip().lower() if isinstance(done_rec, dict) else ""
                )
                check_sha1_ali = entry_sha1 or rec_sha1_ali
                exact_local_match = (
                    rel_posix not in partial_files and re.fullmatch(r"[0-9a-f]{40}", entry_sha1) is not None
                    and _verify_downloaded_local_file(dest_file, expected_size=f_size,
                        expected_sha1_lower=entry_sha1, recorded_stat=None, is_live=guard.is_live)
                )
                if exact_local_match or (
                    not exact_local_match and isinstance(done_rec, dict)
                    and str(done_rec.get("fileId") or "") == entry_fid
                    and int(done_rec.get("size", -1)) == f_size
                    and (not entry_sha1 or not rec_sha1_ali or rec_sha1_ali == entry_sha1)
                    and _verify_downloaded_local_file(
                        dest_file,
                        expected_size=f_size,
                        expected_sha1_lower=check_sha1_ali,
                        recorded_stat=done_rec.get("nasStat"),
                        is_live=guard.is_live,
                    )
                ):
                    if rel_posix in partial_files:
                        partial_files.pop(rel_posix, None)
                        if not ali_dl_ledger.flush_header_if_changed():
                            return {"aborted": True, "offsetBytes": global_cursor}
                    global_cursor += f_size
                    pct_done = min(99, int(global_cursor * 100 // max(1, total_bytes)))
                    if pct_done != last_skip_pct:
                        last_skip_pct = pct_done
                        if not progress_callback(pct_done, global_cursor, False):
                            return {"aborted": True, "offsetBytes": global_cursor}
                    continue
                if not guard.is_live():
                    return {"aborted": True, "offsetBytes": global_cursor}
                if rel_posix in completed_files:
                    if not ali_dl_ledger.remove_completed(rel_posix):
                        return {"aborted": True, "offsetBytes": global_cursor}

                part_path = partial_file_factory(rel_posix)
                if part_path.is_symlink():
                    raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "断点分片文件包含非法符号链接")

                local_start = 0
                if part_path.is_file():
                    part_size = int(part_path.stat().st_size)
                    part_rec = partial_files.get(rel_posix)
                    if isinstance(part_rec, dict):
                        part_matches = (
                            str(part_rec.get("fileId") or "") == entry_fid
                            and int(part_rec.get("size", -1)) == f_size
                            and (not entry_sha1 or not part_rec.get("sha1") or str(part_rec.get("sha1")).lower() == entry_sha1)
                        )
                        if part_matches and 0 < part_size < f_size:
                            local_start = part_size

                partial_files[rel_posix] = {"fileId": entry_fid, "size": f_size, "sha1": entry_sha1}
                if not ali_dl_ledger.flush_header_if_changed():
                    return {"aborted": True, "offsetBytes": global_cursor + local_start}

                pct_init = int((global_cursor + local_start) * 100 // max(1, total_bytes))
                if not progress_callback(min(99, pct_init), global_cursor + local_start, False):
                    return {"aborted": True, "offsetBytes": global_cursor + local_start}

                dl_res = self._post_alipan(
                    "/adrive/v1.0/openFile/getDownloadUrl",
                    access_token,
                    {"drive_id": drive_id, "file_id": entry_fid},
                    required_keys=("url",),
                )
                if not guard.is_live():
                    return {"aborted": True, "offsetBytes": global_cursor + local_start}
                dl_url = _validate_provider_transfer_url(
                    str(dl_res.get("url") or ""),
                    context="aliyundrive download",
                    resolve_dns=False,
                    allowed_origins=self._allowed_test_origins,
                )

                aborted = _stream_download_with_range_and_verify(
                    dl_url=dl_url,
                    dl_headers={"User-Agent": PROVIDER_USER_AGENT},
                    save_root=save_root,
                    rel_posix=dest_rel,
                    dest_file=dest_file,
                    part_path=part_path,
                    expected_size=f_size,
                    expected_sha1_lower=entry_sha1,
                    local_start=local_start,
                    global_cursor=global_cursor,
                    total_bytes=total_bytes,
                    timeout_sec=self.timeout_sec,
                    progress_callback=progress_callback,
                    map_http_error=self._map_http_error,
                    io_guard=guard,
                    allowed_origins=self._allowed_test_origins,
                    transfer_opener=self._transfer_opener,
                )
                if aborted is not None:
                    return aborted
                partial_files.pop(rel_posix, None)
                dest_st_ali = os.lstat(dest_file)
                if not ali_dl_ledger.record_completed(
                    rel_posix,
                    {
                        "fileId": entry_fid,
                        "size": f_size,
                        "sha1": entry_sha1,
                        "nasStat": [
                            int(dest_st_ali.st_size),
                            int(dest_st_ali.st_mtime_ns),
                            int(dest_st_ali.st_ino),
                        ],
                    },
                ):
                    return {"aborted": True, "offsetBytes": global_cursor}
                guard.record_transfer_event(
                    path=dest_rel,
                    direction="download",
                    status="transferred",
                    bytes_count=f_size,
                )
                global_cursor += f_size

            if not ali_dl_ledger.flush():
                return {"aborted": True, "offsetBytes": total_bytes}
            if finalize_progress:
                if not progress_callback(100, total_bytes, False):
                    return {"aborted": True, "offsetBytes": total_bytes}
        if only_rel_paths is None:
            guard.clear_transfer_ledger(upload_state_factory=upload_state_factory)
        if finalize_progress:
            progress_callback(100, total_bytes, True)
        return {"completed": True, "transferredBytes": total_bytes}

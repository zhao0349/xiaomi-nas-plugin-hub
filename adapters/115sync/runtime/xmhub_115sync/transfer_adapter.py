"""Authentic 115 Open API (`proapi.115.com`) transfer adapter."""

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
from .transfer_upload import _Open115UploadMixin


class Open115TransferAdapter(_Open115UploadMixin):
    """Authentic 115 Open API (`proapi.115.com` + Aliyun OSS callback) transfer implementation."""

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
        remote_entries, remote_folders = self.list_remote_snapshot(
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
        dl_ledger_state = _ShardedTransferLedger(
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
            if not dl_ledger_state.flush_all():
                return {"aborted": True, "offsetBytes": 0}

        save_root = host_nas_dir.resolve()
        global_cursor = 0
        last_skip_pct = -1
        with guard.bind_transfer_ledger(dl_ledger_state):
            for entry in remote_entries:
                if not guard.is_live():
                    return {"aborted": True, "offsetBytes": global_cursor}
                rel_posix = str(entry["relPosix"])
                dest_rel = (dest_rel_overrides or {}).get(rel_posix, rel_posix)
                entry_fid = str(entry["fid"])
                f_size = int(entry["size"])
                entry_sha1 = str(entry["sha1"] or "").lower()
                dest_file = _prepare_safe_dest_path(save_root, dest_rel, create_dirs=False)

                done_rec = completed_files.get(rel_posix)
                rec_sha1_115 = (
                    str(done_rec.get("sha1") or "").strip().lower() if isinstance(done_rec, dict) else ""
                )
                check_sha1_115 = entry_sha1 or rec_sha1_115
                exact_local_match = (
                    rel_posix not in partial_files and re.fullmatch(r"[0-9a-f]{40}", entry_sha1) is not None
                    and _verify_downloaded_local_file(dest_file, expected_size=f_size,
                        expected_sha1_lower=entry_sha1, recorded_stat=None, is_live=guard.is_live)
                )
                if exact_local_match or (
                    not exact_local_match and isinstance(done_rec, dict)
                    and str(done_rec.get("fileId") or "") == entry_fid
                    and int(done_rec.get("size", -1)) == f_size
                    and (not entry_sha1 or not rec_sha1_115 or rec_sha1_115 == entry_sha1)
                    and _verify_downloaded_local_file(
                        dest_file,
                        expected_size=f_size,
                        expected_sha1_lower=check_sha1_115,
                        recorded_stat=done_rec.get("nasStat"),
                        is_live=guard.is_live,
                    )
                ):
                    if rel_posix in partial_files:
                        partial_files.pop(rel_posix, None)
                        if not dl_ledger_state.flush_header_if_changed():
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
                    if not dl_ledger_state.remove_completed(rel_posix):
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
                if not dl_ledger_state.flush_header_if_changed():
                    return {"aborted": True, "offsetBytes": global_cursor + local_start}

                pct_init = int((global_cursor + local_start) * 100 // max(1, total_bytes))
                if not progress_callback(min(99, pct_init), global_cursor + local_start, False):
                    return {"aborted": True, "offsetBytes": global_cursor + local_start}

                _, down_data = self._request_115(
                    "POST",
                    "/open/ufile/downurl",
                    access_token,
                    form={"pick_code": str(entry["pickCode"])},
                )
                if not guard.is_live():
                    return {"aborted": True, "offsetBytes": global_cursor + local_start}
                if not isinstance(down_data, dict) or not down_data:
                    raise CloudProviderError("provider_error", "115 下载链接接口返回空对象")
                fid_entry = down_data.get(entry_fid)
                if not isinstance(fid_entry, dict):
                    raise CloudProviderError("provider_error", "115 下载链接详情格式非法")
                url_holder = fid_entry.get("url")
                dl_url = _validate_provider_transfer_url(
                    str(url_holder.get("url") if isinstance(url_holder, dict) else (url_holder or "")),
                    context="115 download",
                    resolve_dns=False,
                    allowed_origins=self._allowed_test_origins,
                )
                resolved_sha1 = str(entry_sha1 or str(fid_entry.get("sha1") or "").lower())

                aborted = _stream_download_with_range_and_verify(
                    dl_url=dl_url,
                    dl_headers={"User-Agent": PROVIDER_USER_AGENT},
                    save_root=save_root,
                    rel_posix=dest_rel,
                    dest_file=dest_file,
                    part_path=part_path,
                    expected_size=f_size,
                    expected_sha1_lower=resolved_sha1,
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
                dest_st_115 = os.lstat(dest_file)
                if not dl_ledger_state.record_completed(
                    rel_posix,
                    {
                        "fileId": entry_fid,
                        "size": f_size,
                        "sha1": resolved_sha1,
                        "nasStat": [
                            int(dest_st_115.st_size),
                            int(dest_st_115.st_mtime_ns),
                            int(dest_st_115.st_ino),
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

            if not dl_ledger_state.flush():
                return {"aborted": True, "offsetBytes": total_bytes}
            if finalize_progress:
                if not progress_callback(100, total_bytes, False):
                    return {"aborted": True, "offsetBytes": total_bytes}
        if only_rel_paths is None:
            guard.clear_transfer_ledger(upload_state_factory=upload_state_factory)
        if finalize_progress:
            progress_callback(100, total_bytes, True)
        return {"completed": True, "transferredBytes": total_bytes}

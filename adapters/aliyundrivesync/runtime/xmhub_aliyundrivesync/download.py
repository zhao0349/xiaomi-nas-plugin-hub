"""AliyunDrive OpenAPI resumable download implementation."""

from __future__ import annotations

import re
from shared.plugin_runtime.errors import SecurityBoundaryError
from shared.plugin_families.cloudsync.ledger import _ShardedTransferLedger

import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from shared.plugin_families.cloudsync.files import (
    _prepare_safe_dest_path,
    _validate_download_manifest_targets,
    _verify_downloaded_local_file,
)
from shared.plugin_families.cloudsync.io_guard import (
    TransferIoGuard,
)
from shared.plugin_families.cloudsync.policy import (
    PROVIDER_USER_AGENT,
)
from shared.plugin_families.cloudsync.transport import (
    _stream_download_with_range_and_verify,
    _validate_provider_transfer_url,
)


class AliyunDriveDownloadMixin:
    """Resumable range-verified download execution for AliyunDrive OpenAPI."""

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

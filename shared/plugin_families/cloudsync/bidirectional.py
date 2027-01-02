"""Bidirectional conflict-aware cloud/NAS sync execution."""

from __future__ import annotations

import os
import shutil
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .filters import (
    _build_conflict_copy_rel_path,
)
from .io_guard import TransferIoGuard
from .transfer_fs import (
    _collect_local_regular_files,
    _compute_file_sha1_and_pre128k_upper,
    _prepare_safe_dest_path,
)

def _execute_bidirectional_sync(
    *,
    adapter: Any,
    access_token: str,
    host_nas_dir: Path,
    cloud_path: str,
    resume_offset_bytes: int,
    partial_file_factory: Callable[[str], Path],
    progress_callback: Callable[[int, int, bool], bool],
    upload_state_factory: Callable[[str], Path] | None = None,
    io_guard: TransferIoGuard | None = None,
) -> dict[str, Any]:
    """Three-way bidirectional sync backed by a per-task baseline snapshot ledger.

    - Propagates local-only and remote-only additions/modifications.
    - Never auto-propagates deletions by default (protects against accidental erasure).
    - Resolves two-sided conflicts safely by keeping the winning version at the canonical
      path and writing a deterministic timestamped conflict copy for the losing version,
      recording a `conflicted` entry in transfer history.
    """
    guard = io_guard or TransferIoGuard()
    if not guard.is_live():
        return {"aborted": True, "offsetBytes": resume_offset_bytes}

    local_excluded_paths: set[str] = set()

    def _on_local_excluded(rel_p: str, f_sz: int, reason: str) -> None:
        local_excluded_paths.add(rel_p)
        guard.record_transfer_event(
            path=rel_p,
            direction="bidirectional",
            status="skipped",
            bytes_count=f_sz,
            reason=reason,
        )

    local_entries = _collect_local_regular_files(
        host_nas_dir,
        filters=guard.filters,
        on_excluded=_on_local_excluded,
    )
    if not guard.is_live():
        return {"aborted": True, "offsetBytes": resume_offset_bytes}

    local_map: dict[str, dict[str, Any]] = {}
    for rel_posix, file_path, file_size, st_res in local_entries:
        if not guard.is_live():
            return {"aborted": True, "offsetBytes": resume_offset_bytes}
        sha1_upper, _ = _compute_file_sha1_and_pre128k_upper(file_path, guard, st_res)
        local_map[rel_posix] = {
            "path": file_path,
            "size": file_size,
            "sha1": sha1_upper,
            "mtimeSec": int(getattr(st_res, "st_mtime", 0)),
            "mtimeNs": int(getattr(st_res, "st_mtime_ns", 0)),
        }

    remote_excluded_paths: set[str] = set()
    snap_res = adapter.list_remote_snapshot(
        access_token=access_token,
        cloud_path=cloud_path,
        io_guard=guard,
        ensure_root=True,
        skip_exclusion_record=False,
        excluded_paths=remote_excluded_paths,
    )
    remote_entries = snap_res[0]
    if not guard.is_live():
        return {"aborted": True, "offsetBytes": resume_offset_bytes}

    remote_map: dict[str, dict[str, Any]] = {}
    remote_duplicates: set[str] = set()
    for entry in remote_entries:
        rel_p = str(entry["relPosix"])
        if rel_p in remote_map:
            remote_duplicates.add(rel_p)
        remote_map[rel_p] = {
            "size": int(entry["size"]),
            "sha1": str(entry.get("sha1") or "").strip().upper(),
            "remoteId": str(entry.get("remoteId") or entry.get("fid") or entry.get("fileId") or ""),
            "mtimeSec": int(entry.get("mtimeSec") or 0),
        }

    baseline_files = guard.read_baseline_ledger(
        cloud_path=cloud_path,
        upload_state_factory=upload_state_factory,
    )

    to_upload: set[str] = set()
    to_download: set[str] = set()
    remote_conflict_downloads: dict[str, str] = {}  # remote_rel -> local_conflict_rel
    unverified_paths: list[str] = []
    excluded_any_side: set[str] = local_excluded_paths | remote_excluded_paths
    existing_paths: set[str] = set(local_map.keys()) | set(remote_map.keys()) | excluded_any_side
    conflict_policy = guard.conflict_policy
    now_ts = int(guard.wall_clock())
    ts_str = time.strftime("%Y%m%d-%H%M%S", time.gmtime(now_ts))
    save_root = host_nas_dir.resolve()
    next_baseline: dict[str, dict[str, Any]] = {}

    for rel in sorted(existing_paths):
        loc = local_map.get(rel)
        rem = remote_map.get(rel)
        base = baseline_files.get(rel) if isinstance(baseline_files.get(rel), dict) else None

        if rel in excluded_any_side:
            # At least one side has an existing file at `rel` that was filtered out
            # (e.g. exceeded maxFileSizeBytes). Never treat a filtered path as absent
            # and never upload/download to overwrite it; preserve any prior baseline.
            if base is not None:
                next_baseline[rel] = dict(base)
            continue

        if loc is not None and rem is None:
            # Local-only: upload ONLY when the path has no existing baseline (new file).
            # When a baseline exists, remote was deleted: keep the local file and preserve
            # the original baseline without auto-recreating the deleted remote side even if
            # the surviving local file is subsequently modified.
            if base is None:
                to_upload.add(rel)
            else:
                next_baseline[rel] = dict(base)
        elif rem is not None and loc is None:
            # Remote-only: download ONLY when the path has no existing baseline (new file).
            # When a baseline exists, local was deleted: keep the remote file and preserve
            # the original baseline without auto-recreating the deleted local side even if
            # the surviving remote file is subsequently modified.
            if base is None:
                to_download.add(rel)
            else:
                next_baseline[rel] = dict(base)
        elif loc is not None and rem is not None:
            if rel in remote_duplicates:
                if base is not None:
                    next_baseline[rel] = dict(base)
                unverified_paths.append(rel)
                guard.record_transfer_event(
                    path=rel,
                    direction="bidirectional",
                    status="conflicted",
                    bytes_count=loc["size"],
                    reason="云端存在同名重复文件，无法可靠比对原路径内容，已保留原基线待核实",
                )
                continue

            has_remote_digest = bool(rem["sha1"])
            same_content = (
                has_remote_digest
                and loc["size"] == rem["size"]
                and loc["sha1"] == rem["sha1"]
            )
            if same_content:
                next_baseline[rel] = {
                    "size": loc["size"],
                    "sha1": loc["sha1"],
                    "localMtimeNs": loc["mtimeNs"],
                    "remoteId": rem["remoteId"],
                    "remoteUpdatedAt": rem["mtimeSec"],
                }
                continue

            if not has_remote_digest:
                if base is not None:
                    next_baseline[rel] = dict(base)
                unverified_paths.append(rel)
                guard.record_transfer_event(
                    path=rel,
                    direction="bidirectional",
                    status="conflicted",
                    bytes_count=loc["size"],
                    reason="云端缺少可靠内容摘要（SHA-1），无法可靠核实内容一致性，已保留原基线待核实",
                )
                continue

            if base is None:
                local_changed = True
                remote_changed = True
            else:
                base_sha1 = str(base.get("sha1") or "").upper()
                base_size = int(base.get("size", -1))
                local_changed = (loc["size"] != base_size) or (loc["sha1"] != base_sha1)
                remote_changed = (rem["size"] != base_size) or (rem["sha1"] != base_sha1)

            if local_changed and not remote_changed:
                to_upload.add(rel)
            elif remote_changed and not local_changed:
                to_download.add(rel)
            else:
                # Two-sided conflict: preserve BOTH versions deterministically!
                if conflict_policy == "prefer_local":
                    winner = "local"
                elif conflict_policy == "prefer_remote":
                    winner = "remote"
                else:
                    winner = "local" if loc["mtimeSec"] >= rem["mtimeSec"] else "remote"

                if winner == "remote":
                    conflict_rel = _build_conflict_copy_rel_path(rel, ts_str, "local", existing_paths)
                    conflict_dest = _prepare_safe_dest_path(save_root, conflict_rel, create_dirs=True)
                    shutil.copy2(loc["path"], conflict_dest)
                    to_download.add(rel)
                    to_upload.add(conflict_rel)
                    guard.record_transfer_event(
                        path=rel,
                        direction="bidirectional",
                        status="conflicted",
                        bytes_count=loc["size"],
                        reason=f"双向冲突（保留云端较新版本），本地版本已另存为 {conflict_rel}",
                    )
                else:
                    conflict_rel = _build_conflict_copy_rel_path(rel, ts_str, "remote", existing_paths)
                    remote_conflict_downloads[rel] = conflict_rel
                    to_upload.add(rel)
                    to_upload.add(conflict_rel)
                    guard.record_transfer_event(
                        path=rel,
                        direction="bidirectional",
                        status="conflicted",
                        bytes_count=rem["size"],
                        reason=f"双向冲突（保留本地较新版本），云端版本已另存为 {conflict_rel}",
                    )

    transferred_total = 0

    def _sub_progress(pct: int, offset_b: int, _confirmed: bool) -> bool:
        return progress_callback(min(99, max(0, pct)), transferred_total + offset_b, False)

    # Phase 1a: Download remote conflict copies to conflict-copy paths
    if remote_conflict_downloads:
        res_rc = adapter.execute_download(
            access_token=access_token,
            host_nas_dir=host_nas_dir,
            cloud_path=cloud_path,
            resume_offset_bytes=0,
            partial_file_factory=partial_file_factory,
            progress_callback=_sub_progress,
            upload_state_factory=upload_state_factory,
            io_guard=guard,
            only_rel_paths=set(remote_conflict_downloads.keys()),
            dest_rel_overrides=remote_conflict_downloads,
            finalize_progress=False,
            skip_exclusion_record=True,
        )
        if res_rc.get("aborted"):
            return res_rc
        transferred_total += int(res_rc.get("transferredBytes") or 0)

    # Phase 1b: Download remote-only / remote-newer / remote-winning canonical files
    if to_download:
        res_dl = adapter.execute_download(
            access_token=access_token,
            host_nas_dir=host_nas_dir,
            cloud_path=cloud_path,
            resume_offset_bytes=0,
            partial_file_factory=partial_file_factory,
            progress_callback=_sub_progress,
            upload_state_factory=upload_state_factory,
            io_guard=guard,
            only_rel_paths=to_download,
            finalize_progress=False,
            skip_exclusion_record=True,
        )
        if res_dl.get("aborted"):
            return res_dl
        transferred_total += int(res_dl.get("transferredBytes") or 0)

    # Phase 2: Upload local-only / local-newer / conflict copies
    post_remote_by_rel: dict[str, list[dict[str, Any]]] = {}
    if to_upload:
        res_ul = adapter.execute_upload(
            access_token=access_token,
            host_nas_dir=host_nas_dir,
            cloud_path=cloud_path,
            resume_offset_bytes=0,
            progress_callback=_sub_progress,
            upload_state_factory=upload_state_factory,
            io_guard=guard,
            only_rel_paths=to_upload,
            finalize_progress=False,
            skip_exclusion_record=True,
        )
        if res_ul.get("aborted"):
            return res_ul
        transferred_total += int(res_ul.get("transferredBytes") or 0)
        if not guard.is_live():
            return {"aborted": True, "offsetBytes": transferred_total}
        post_snap_res = adapter.list_remote_snapshot(
            access_token=access_token,
            cloud_path=cloud_path,
            io_guard=guard,
            ensure_root=False,
            skip_exclusion_record=True,
        )
        for post_entry in post_snap_res[0]:
            p_rel = str(post_entry["relPosix"])
            post_remote_by_rel.setdefault(p_rel, []).append({
                "size": int(post_entry["size"]),
                "sha1": str(post_entry.get("sha1") or "").strip().upper(),
                "remoteId": str(post_entry.get("remoteId") or post_entry.get("fid") or post_entry.get("fileId") or ""),
                "mtimeSec": int(post_entry.get("mtimeSec") or 0),
            })

    # Refresh baseline ledger ONLY for reliably confirmed synced state
    for rel_p in sorted(to_download | to_upload | set(remote_conflict_downloads.values())):
        target_p = _prepare_safe_dest_path(save_root, rel_p, create_dirs=False)
        if not (target_p.is_file() and not target_p.is_symlink()):
            continue
        st_now = os.lstat(target_p)
        sha1_now, _ = _compute_file_sha1_and_pre128k_upper(target_p, guard, st_now)
        if rel_p in to_upload:
            candidates = post_remote_by_rel.get(rel_p, [])
            confirmed = (
                len(candidates) == 1
                and int(candidates[0]["size"]) == int(st_now.st_size)
                and bool(candidates[0]["sha1"])
                and candidates[0]["sha1"] == sha1_now
            )
            if confirmed:
                next_baseline[rel_p] = {
                    "size": int(st_now.st_size),
                    "sha1": sha1_now,
                    "localMtimeNs": int(st_now.st_mtime_ns),
                    "remoteId": candidates[0]["remoteId"],
                    "remoteUpdatedAt": candidates[0]["mtimeSec"] or int(guard.wall_clock()),
                }
            else:
                prev_base = baseline_files.get(rel_p)
                if isinstance(prev_base, dict):
                    next_baseline[rel_p] = dict(prev_base)
                else:
                    next_baseline.pop(rel_p, None)
                unverified_paths.append(rel_p)
                guard.record_transfer_event(
                    path=rel_p,
                    direction="bidirectional",
                    status="conflicted",
                    bytes_count=int(st_now.st_size),
                    reason="上传后未确认云端原路径已替换为最新内容（可能生成了云端副本或缺少摘要），已保留原基线待核实",
                )
        else:
            next_baseline[rel_p] = {
                "size": int(st_now.st_size),
                "sha1": sha1_now,
                "localMtimeNs": int(st_now.st_mtime_ns),
                "remoteId": remote_map.get(rel_p, {}).get("remoteId", ""),
                "remoteUpdatedAt": int(remote_map.get(rel_p, {}).get("mtimeSec") or guard.wall_clock()),
            }

    if not guard.save_baseline_ledger(
        next_baseline,
        cloud_path=cloud_path,
        upload_state_factory=upload_state_factory,
    ):
        return {"aborted": True, "offsetBytes": transferred_total}
    if unverified_paths:
        return {
            "completed": False,
            "verificationRequired": True,
            "unverifiedPaths": sorted(set(unverified_paths)),
            "transferredBytes": transferred_total,
        }
    if not progress_callback(100, transferred_total, False):
        return {"aborted": True, "offsetBytes": transferred_total}
    guard.clear_transfer_ledger(upload_state_factory=upload_state_factory)
    progress_callback(100, transferred_total, True)
    return {"completed": True, "transferredBytes": transferred_total}

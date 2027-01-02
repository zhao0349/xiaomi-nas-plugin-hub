"""Job orchestration, media/drive/structured sync pipelines, and shared retry helpers."""

from __future__ import annotations

import bisect
import collections
import copy
import hashlib
import json
import logging
import os
import posixpath
import sqlite3
import stat
import threading
import time
import uuid
from collections.abc import Callable, Collection, Iterable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from hub.security import SecurityBoundaryError

from audio_meta import render_recorder_sidecar
from auth import MiCloudClient, MiCloudError
from calllog import list_calllogs, merge_calllog_records, render_calllog_csv
from contacts import (
    download_contact_avatar,
    extract_contact_avatars,
    fetch_contact_phone_map,
    fetch_contacts_initdata,
    fetch_contacts_vcard,
    inspect_contact_snapshots,
    prune_contact_snapshots,
    validate_vcard_export,
)
from drive import (
    DRIVE_ROOT_FOLDER_ID,
    DRIVE_SYNC_CURSOR_KEY,
    EMPTY_SHA1,
    MAX_DRIVE_TREE_DEPTH,
    allocate_drive_path_segments,
    archive_drive_file_to_history,
    download_drive_file,
    drive_node_definitely_unavailable,
    drive_parent_id,
    relocate_or_copy_drive_file,
    resolve_drive_tree_rel_path,
    sync_drive_records_ex,
)
from hub.services.xiaomi_e2ee import E2eeError
from gallery import (
    PRIVATE_ALBUM_ID,
    ItemDeletedOnCloudError,
    TaskCancelledError,
    _choose_final_path,
    _file_sha1_cancellable,
    download_and_decrypt_item,
    item_matches_media_filter as _item_matches_media_filter,
    iter_all_items_batches,
    iter_shared_album_items,
    purge_staging_parts,
    safe_date_taken_ms as _safe_date_taken_ms,
)
from ledger import AccountLedger, rebuild_scope
from notes import (
    NOTE_DEFAULT_FOLDER_LABEL,
    PRIVATE_NOTE_FOLDER_ID,
    build_disambiguated_note_stem,
    build_note_stem,
    decrypt_note_entry,
    download_note_attachment,
    extract_note_attachments,
    fetch_note_detail,
    infer_attachment_extension,
    list_notes_and_folders,
    list_private_notes,
    list_todos,
    render_note_markdown_with_source,
    render_todos_markdown,
)
from paths import (
    DRIVE_HISTORY_DIR_NAME,
    RECORDER_CATEGORY_LABELS,
    VALID_DRIVE_SYNC_MODES,
    VALID_RECORDER_CATEGORIES,
    compute_recorder_rel_path,
    compute_target_rel_path,
    drive_disambiguated_segment,
    drive_smb_name_key,
    is_drive_disambiguated_name,
    sanitize_album_dir_name,
    sanitize_id_segment,
    sanitize_media_filename,
    validate_private_album_target,
)
from rebuild import RebuildError, valid_sha1
from rebuild_provider import RebuildUserError
from recorder import (
    download_and_decrypt_recording,
    list_recordings_ex,
)
from sms import (
    build_sms_conversation_markdowns,
    fetch_sms_threads_messages,
    list_locked_sms,
    list_sms_threads,
    list_thread_messages,
    merge_sms_records,
    render_sms_csv,
    sms_thread_fingerprint,
)
from structured_io import (
    assert_structured_json_within_limit,
    atomic_write_bytes_file,
    open_regular_read,
    read_existing_json_file,
    sanitize_structured_name,
    validate_existing_archive_payload,
)
from task_store import (
    STRUCTURED_TASK_TYPES,
    _failed_item_in_scope,
    _gallery_personal_scope_ids,
    _is_preserved_rebuild_failure_row,
    _is_strict_subpath,
    _keys_overlap,
    _now_ts,
    _parse_failed_item_json,
    _samefile_if_present,
    _smb_path_segments_key,
    _task_root_paths,
)
from xmp import render_xmp_sidecar

_VIDEO_EXTS = frozenset({".mp4", ".mov", ".mkv", ".avi", ".3gp", ".webm", ".m4v", ".ts", ".mts"})
MAX_ITEM_ATTEMPTS = 3


def _drive_rel_key(rel_path: str) -> tuple[str, ...]:
    return tuple(drive_smb_name_key(part) for part in rel_path.split("/"))


def _shared_drive_paths(rows: list[dict[str, Any]]) -> set[tuple[str, ...]]:
    counts = collections.Counter(_drive_rel_key(str(row["relPath"])) for row in rows)
    return {key for key, count in counts.items() if count > 1}


def _has_legacy_shared_paths(rows: list[dict[str, Any]]) -> bool:
    if _shared_drive_paths(rows):
        return True
    keys = {_drive_rel_key(str(row["relPath"])) for row in rows if row.get("relPath")}
    dir_keys = {key[:depth] for key in keys for depth in range(1, len(key))}
    return bool(keys & dir_keys)


def _drive_segment_map(ledger: AccountLedger, task_id: str, nodes: list[dict[str, Any]],
                       legacy_rows: list[dict[str, Any]]) -> dict[str, str]:
    existing = ledger.list_drive_path_segments(task_id)
    segments, new_rows = allocate_drive_path_segments(
        nodes, existing, legacy_rows,
    )
    if new_rows:
        mark_reconcile = (not existing) and _has_legacy_shared_paths(legacy_rows)
        ledger.reserve_drive_path_segments(
            task_id, new_rows, mark_local_reconcile=mark_reconcile,
        )
    return segments


class _DrivePathClaims:
    """Protect persisted sibling reservations and actual ledger paths during fallback selection."""

    def __init__(
        self,
        ledger: AccountLedger,
        task_id: str,
        rows: Iterable[dict[str, Any]] | None = None,
        *,
        persist_reservations: bool = True,
        preloaded_segments: Iterable[tuple[str, str, str, str]] | None = None,
        loaded_parents: Collection[str] | None = None,
        physical_owners: Mapping[tuple[str, ...], Collection[str]] | None = None,
    ) -> None:
        self.ledger = ledger
        self.task_id = task_id
        self.persist_reservations = persist_reservations
        self.reserved: dict[str, dict[str, str]] = collections.defaultdict(dict)
        self.physical: dict[tuple[str, ...], set[str]] = collections.defaultdict(set)
        self.physical_dirs: set[tuple[str, ...]] = set()
        self._physical_dirs_ready = True
        self.non_actual_slots: set[tuple[str, str]] = set()
        self._folder_cache: dict[str, bool] = {}
        if loaded_parents is None:
            self._all_parents_loaded = True
            self._loaded_parents: set[str] = set()
            segments = (
                preloaded_segments
                if preloaded_segments is not None
                else ledger.list_drive_path_segments(task_id)
            )
        else:
            self._all_parents_loaded = False
            self._loaded_parents = {str(p) for p in loaded_parents}
            segments = preloaded_segments if preloaded_segments is not None else ()
        self._ingest_segments(segments)
        if rows is not None:
            for row in rows:
                key = _drive_rel_key(str(row["relPath"]))
                self.physical[key].add(str(row["itemId"]))
                self.physical_dirs.update(key[:depth] for depth in range(1, len(key)))
        elif physical_owners is not None:
            for key, iids in physical_owners.items():
                self.physical[key].update(iids)
            self._physical_dirs_ready = False

    def _ensure_physical_dirs(self) -> None:
        if self._physical_dirs_ready:
            return
        for key in self.physical:
            if len(key) > 1:
                self.physical_dirs.update(key[:depth] for depth in range(1, len(key)))
        self._physical_dirs_ready = True

    def _ingest_segments(self, segments: Iterable[tuple[str, str, str, str]]) -> None:
        for parent, nid, base, segment in segments:
            key = drive_smb_name_key(segment)
            self.reserved[parent][key] = nid
            if not base.startswith("\x00actual:"):
                self.non_actual_slots.add((parent, key))

    def _ensure_parent_loaded(self, parent: str | None) -> None:
        if parent is None or self._all_parents_loaded or parent in self._loaded_parents:
            return
        self._ingest_segments(self.ledger.list_drive_path_segments(self.task_id, parent_ids=[parent]))
        self._loaded_parents.add(parent)

    def _is_known_folder(self, owner: str, folder_ids: Collection[str]) -> bool:
        if owner in folder_ids:
            return True
        if self._all_parents_loaded or owner.startswith("\x00"):
            return False
        cached = self._folder_cache.get(owner)
        if cached is None:
            node = self.ledger.get_drive_node(self.task_id, owner)
            cached = bool(node and node.get("type") == "folder")
            self._folder_cache[owner] = cached
        return cached

    def parent_for_prefix(self, prefix: tuple[str, ...], folder_ids: Collection[str]) -> str | None:
        self._ensure_physical_dirs()
        parent = DRIVE_ROOT_FOLDER_ID
        for depth, part in enumerate(prefix, start=1):
            self._ensure_parent_loaded(parent)
            owner = self.reserved.get(parent, {}).get(part)
            if owner is None or (parent, part) not in self.non_actual_slots:
                return None
            # Old untyped tombstones can be either a file or directory.
            # Only follow one if the ledger confirms a directory prefix
            # without a competing historical file at that exact SMB path.
            path_key = prefix[:depth]
            historical_dir = owner.startswith("\x00legacy:dir:") or (
                owner.startswith("\x00legacy:") and not owner.startswith("\x00legacy:leaf:")
                and path_key in self.physical_dirs and path_key not in self.physical
            )
            if not self._is_known_folder(owner, folder_ids) and not historical_dir:
                return None
            parent = owner
        return parent

    def allows(self, parent: str | None, nid: str, prefix: tuple[str, ...], path: Path) -> bool:
        self._ensure_parent_loaded(parent)
        self._ensure_physical_dirs()
        name_key = drive_smb_name_key(path.name)
        owner = self.reserved.get(parent, {}).get(name_key) if parent is not None else None
        return ((owner is None or owner == nid)
                and (*prefix, name_key) not in self.physical_dirs
                and not (self.physical.get((*prefix, name_key), set()) - {nid})
                and len(path.name.encode("utf-8")) <= 255)

    def remember(self, parent: str | None, nid: str, rel: str) -> None:
        key = _drive_rel_key(rel)
        self.physical[key].add(nid)
        self._ensure_parent_loaded(parent)
        if parent is not None and key[-1] not in self.reserved[parent]:
            # Reserve an actual fallback independently of the desired base.
            # It remains owned by this node even after rename or cloud deletion.
            segment = rel.rsplit("/", 1)[-1]
            if self.persist_reservations:
                self.ledger.reserve_drive_path_segments(
                    self.task_id, [(parent, nid, "\x00actual:" + key[-1], segment)],
                )
            self.reserved[parent][key[-1]] = nid


def _infer_media_type(stored_type: str, file_name: str) -> tuple[str, bool]:
    """Return (media_type, allow_type_fallback)."""
    clean = str(stored_type or "").strip().lower()
    if clean in ("image", "video"):
        return clean, False
    ext = Path(str(file_name or "")).suffix.lower()
    return ("video" if ext in _VIDEO_EXTS else "image"), True



def _classify_note_folder(entry: dict[str, Any]) -> tuple[str, bool | None]:
    if "folderId" not in entry:
        return "", None
    raw = entry.get("folderId")
    if raw is None:
        return "", None
    fid = str(raw).strip()
    if not fid:
        return "", None
    return fid, (fid == PRIVATE_NOTE_FOLDER_ID)



def _compute_progress_percent(
    processed: int,
    total_items: int | None,
    *,
    current_file_bytes: int = 0,
    current_file_total: int = 0,
    allow_complete: bool = True,
) -> float | None:
    if total_items is None or total_items <= 0:
        return None
    if processed >= total_items:
        return 100.0 if allow_complete else 99.5
    file_frac = 0.0
    if current_file_total > 0 and current_file_bytes > 0:
        file_frac = min(0.99, current_file_bytes / current_file_total)
    return round(min(99.5, ((processed + file_frac) / total_items) * 100.0), 1)



def make_item_progress_emitter(
    update_progress: Callable[..., None],
    stats: dict[str, int],
    *,
    total_items: int | None,
    allow_complete: bool = True,
    default_phase: str | None = None,
    default_current_file: str | None = None,
    default_file_total: int = 0,
) -> Callable[..., None]:
    """Create a reusable per-item progress reporter bound to current run stats."""

    def _emit(
        *,
        phase: str | None = None,
        current_file: str | None = None,
        bytes_val: int | None = None,
        file_bytes: int = 0,
        file_total: int | None = None,
    ) -> None:
        processed_now = stats["downloaded"] + stats["skipped"] + stats["failed"]
        resolved_phase = default_phase if phase is None else phase
        resolved_file = default_current_file if current_file is None else current_file
        resolved_total = default_file_total if file_total is None else file_total
        payload: dict[str, Any] = {
            "downloaded": stats["downloaded"],
            "skipped": stats["skipped"],
            "failed": stats["failed"],
            "processed": processed_now,
            "totalItems": total_items,
            "percent": _compute_progress_percent(
                processed_now,
                total_items,
                current_file_bytes=file_bytes,
                current_file_total=resolved_total,
                allow_complete=allow_complete,
            ),
        }
        if resolved_phase is not None:
            payload["phase"] = resolved_phase
        if resolved_file is not None:
            payload["currentFile"] = resolved_file
        if bytes_val is not None:
            payload["bytes"] = bytes_val
        update_progress(**payload)

    return _emit


def make_chunk_progress_callback(
    emit_progress: Callable[..., None],
    stats: dict[str, int],
    *,
    file_total: int | None = None,
    throttle_sec: float = 0.0,
) -> Callable[[int], None]:
    """Create a thread-safe chunk progress callback for streaming downloads."""
    base_bytes = stats["bytes"]
    in_flight_lock = threading.Lock()
    in_flight_bytes = 0
    last_emit = 0.0

    def _on_chunk_bytes(delta: int) -> None:
        nonlocal in_flight_bytes, last_emit
        with in_flight_lock:
            in_flight_bytes += int(delta)
            cur = in_flight_bytes
            if throttle_sec > 0.0:
                now_m = time.monotonic()
                if now_m - last_emit < throttle_sec:
                    return
                last_emit = now_m
        emit_progress(
            bytes_val=base_bytes + cur,
            file_bytes=cur,
            file_total=file_total,
        )

    return _on_chunk_bytes


def classify_item_exception(
    exc: Exception,
    *,
    fatal_micloud_codes: Collection[str] = ("AUTH_EXPIRED",),
    non_retryable_micloud_codes: Collection[str] = (
        "STAGING_DIR_UNSAFE",
        "REBUILD_COPY_CHANGED",
        "REBUILD_PRIVATE_SCOPE_CHANGED",
    ),
) -> str:
    """Classify an item-level exception as 'raise', 'break', or 'retry'."""
    if isinstance(exc, (TaskCancelledError, SecurityBoundaryError)):
        return "raise"
    if isinstance(exc, E2eeError):
        return "raise" if exc.code == "E2EE_UNLOCK_REQUIRED" else "break"
    if isinstance(exc, MiCloudError):
        if exc.code in fatal_micloud_codes:
            return "raise"
        if exc.code in non_retryable_micloud_codes:
            return "break"
        return "retry"
    return "retry"


def format_run_summary(
    stats: dict[str, int],
    *,
    done_verb: str = "新增",
    mode: str = "sync",
) -> tuple[str, str]:
    """Compute terminal run status and localized summary string from stats."""
    if mode == "retry_failed":
        status = "succeeded"
        if stats["failed"] > 0:
            status = "failed" if (stats["downloaded"] == 0 and stats["skipped"] == 0) else "partial"
        return status, f"失败项重试完成：成功 {stats['downloaded']}，跳过 {stats['skipped']}，仍失败 {stats['failed']}"
    if stats["failed"] > 0:
        status = "failed" if (stats["downloaded"] == 0 and stats["skipped"] == 0) else "partial"
        label = "备份失败" if status == "failed" else "备份完成（部分失败）"
        return status, f"{label}：{done_verb} {stats['downloaded']}，跳过 {stats['skipped']}，失败 {stats['failed']}"
    return "succeeded", f"备份完成：{done_verb} {stats['downloaded']}，跳过 {stats['skipped']}"


def run_item_with_retry(
    *,
    attempt_fn: Callable[[int, Callable[[int], None]], bool | None],
    cancel_event: threading.Event,
    retry_backoff_sec: float,
    emit_progress: Callable[..., None],
    stats: dict[str, int],
    ledger: AccountLedger,
    task_id: str,
    item_id: str,
    album_id: str,
    is_shared: bool,
    file_name: str | Callable[[], str],
    item_json: str,
    file_total: int | None = None,
    throttle_sec: float = 0.0,
    emit_before_attempt: bool = False,
    on_deleted: Callable[[], None] | None = None,
    fatal_micloud_codes: Collection[str] = ("AUTH_EXPIRED",),
    non_retryable_micloud_codes: Collection[str] = (
        "STAGING_DIR_UNSAFE",
        "REBUILD_COPY_CHANGED",
        "REBUILD_PRIVATE_SCOPE_CHANGED",
    ),
    format_error_message: Callable[[Exception | None], str] | None = None,
    max_attempts: int = MAX_ITEM_ATTEMPTS,
) -> bool:
    """Execute a single-item download/commit action with unified retry, backoff, and ledger recording."""
    last_exc: Exception | None = None
    attempt = 1
    for attempt in range(1, max_attempts + 1):
        if cancel_event.is_set():
            raise TaskCancelledError("任务已停止")
        on_chunk = make_chunk_progress_callback(
            emit_progress,
            stats,
            file_total=file_total,
            throttle_sec=throttle_sec,
        )
        if emit_before_attempt:
            emit_progress(bytes_val=stats["bytes"])
        try:
            attempt_fn(attempt, on_chunk)
            return True
        except ItemDeletedOnCloudError:
            if on_deleted is not None:
                on_deleted()
            ledger.remove_failed_item(task_id, item_id)
            stats["skipped"] += 1
            emit_progress()
            return False
        except Exception as exc:
            action = classify_item_exception(
                exc,
                fatal_micloud_codes=fatal_micloud_codes,
                non_retryable_micloud_codes=non_retryable_micloud_codes,
            )
            if action == "raise":
                raise
            last_exc = exc
            if action == "break":
                break
        emit_progress(bytes_val=stats["bytes"])
        if attempt < max_attempts and retry_backoff_sec > 0:
            cancel_event.wait(retry_backoff_sec * attempt)

    stats["failed"] += 1
    emit_progress()
    resolved_file_name = file_name() if callable(file_name) else file_name
    err_msg = (
        format_error_message(last_exc)
        if format_error_message is not None
        else str(last_exc or "下载失败")
    )
    ledger.record_failed_item(
        task_id=task_id,
        item_id=item_id,
        album_id=album_id,
        is_shared=is_shared,
        file_name=resolved_file_name,
        error_code=getattr(last_exc, "code", "DOWNLOAD_FAILED"),
        error_message=err_msg,
        attempts=attempt,
        item_json=item_json,
    )
    return False


class SyncRunner:
    """Collaborator owning job orchestration and media/drive/structured sync pipelines."""

    def __init__(self, service: Any) -> None:
        self._service = service

    def update_progress(self, **kwargs: Any) -> None:
        with self._service._queue_cond:
            if self._service._active_job is not None:
                self._service._active_job["progress"].update(kwargs)
                snap = dict(self._service._active_job["progress"])
                tid = str(self._service._active_job["taskId"])
                tname = str(self._service._active_job.get("taskName") or "")
                ttype = str(self._service._active_job.get("taskType") or "gallery")
                mode = str(self._service._active_job.get("mode") or "sync")
            else:
                return
        phase = str(snap.get("phase") or "")
        scan_label_map = {
            "gallery": "正在扫描云端相册",
            "recorder": "正在扫描云端录音",
            "drive": "正在扫描云盘目录树",
            "note": "正在扫描云笔记与待办",
            "contact": "正在拉取云端通讯录",
            "sms": "正在扫描云端短信",
            "calllog": "正在拉取云端通话记录",
        }
        scan_label = scan_label_map.get(ttype, "正在扫描云端数据")
        stage_map = {
            "preparing": "正在准备",
            "scanning": scan_label,
            "downloading": "正在下载备份",
            "verifying": "正在校验本地文件",
            "repairing": "正在补拉异常文件",
            "rebuilding": "正在核对本地文件",
            "local_only": "正在整理仅本地文件清单",
            "resolve_conflicts": "正在处理重建冲突",
        }
        cur_file = str(snap.get("currentFile") or "")
        processed = snap.get("processed")
        total = snap.get("totalItems")
        count_part = f"（{processed}/{total}）" if isinstance(total, int) and total > 0 else ""
        if phase == "verifying":
            detail = f"正在校验 {cur_file or '文件'}{count_part}"
        elif phase == "repairing":
            detail = f"正在补拉 {cur_file or '文件'}{count_part}"
        elif phase == "scanning":
            detail = f"{scan_label}{count_part}"
        elif phase in ("rebuilding", "resolve_conflicts", "local_only"):
            detail = f"{stage_map[phase]}{('：' + cur_file) if cur_file else ''}{count_part}"
        else:
            detail = (
                f"{cur_file or stage_map.get(phase, '准备中')}{count_part} · "
                f"新增 {snap.get('downloaded', 0)} / 跳过 {snap.get('skipped', 0)} / 失败 {snap.get('failed', 0)}"
            )
        raw_pct = snap.get("percent")
        pct = float(raw_pct) if isinstance(raw_pct, (int, float)) else None
        self._service._notify_running(
            tid,
            tname,
            mode,
            task_type=ttype,
            stage=stage_map.get(phase, "执行中"),
            detail=detail,
            percent=pct,
        )

    def make_rebuild_ownership_checker(self, task: dict[str, Any], cancel_event: threading.Event):
        task_id = str(task["id"])
        account_id = str(task["accountId"])
        task_type = str(task.get("taskType") or "gallery")
        roots = {root: self._service._task_store.resolve_path_keys(root) for root in _task_root_paths(task)}
        with self._service._lock:
            account_gen = self._service._session_gens.get(account_id, 0)

        def check_ownership(root: str) -> None:
            with self._service._lock:
                if cancel_event.is_set() or self._service._stop_event.is_set():
                    raise TaskCancelledError("原位重建已停止")
                current = self._service._tasks.get(task_id)
                if (current is None or rebuild_scope(current) != rebuild_scope(task)
                        or self._service._session_gens.get(account_id, 0) != account_gen
                        or root not in roots or self._service._task_store.resolve_path_keys(root) != roots[root]):
                    raise MiCloudError("REBUILD_CHANGED", "账号、任务或目标目录已变化，请重新运行", 409)
                self._service._task_store.assert_no_cross_type_dir_conflict_locked(
                    task_id=task_id, task_type=task_type, target_dir=task["targetDir"],
                    private_eff=task.get("privateEffectivePath") or "",
                )

        return check_ownership

    @staticmethod
    def release_if_renamed_keep_local(
        ledger: AccountLedger,
        task: dict[str, Any],
        item_id: str,
        choice: dict[str, str] | None,
        target_key: str,
        *,
        allow_dir_change: bool = True,
        primary_id: str = "",
        sidecar_suffix: str = "",
    ) -> dict[str, str] | None:
        if (choice and choice["action"] == "keep_local"
                and choice["relPath"].startswith("/") == target_key.startswith("/")
                and not ledger.choice_path_matches(choice["relPath"], target_key)):
            old_rel = choice["relPath"]
            old_parent, _, old_name = old_rel.rpartition("/")
            target_parent, _, target_name = target_key.rpartition("/")
            same_parent = (
                old_parent.startswith("/") == target_parent.startswith("/")
                and (
                    (not old_parent and not target_parent)
                    or (bool(old_parent and target_parent) and ledger.choice_path_matches(old_parent, target_parent))
                )
            )
            old_base = old_name
            target_base = target_name
            if sidecar_suffix:
                sfx = sidecar_suffix.casefold()
                if old_base.casefold().endswith(sfx) and target_base.casefold().endswith(sfx):
                    old_base = old_base[: -len(sidecar_suffix)]
                    target_base = target_base[: -len(sidecar_suffix)]
            if (same_parent or not allow_dir_change) and (
                old_base.casefold() == target_base.casefold()
                or is_drive_disambiguated_name(old_base, target_base, primary_id or item_id)
            ):
                return choice
            old_logical = old_rel if old_rel.startswith("/") else f"{str(task['targetDir']).rstrip('/')}/{old_rel}"
            old_local_id = "local:" + hashlib.sha256(old_logical.encode()).hexdigest()
            ledger.release_renamed_keep_local(str(task["id"]), item_id, old_local_id=old_local_id)
            return None
        return choice

    def reclassify_incomplete_rebuild_items(
        self,
        task: dict[str, Any],
        ledger: AccountLedger,
        cancel_event: threading.Event,
        stats: dict[str, int],
    ) -> set[str]:
        task_id = str(task["id"])
        incomplete_ids = ledger.list_failed_item_ids(task_id, error_code="REBUILD_SOURCE_METADATA_INCOMPLETE")
        incomplete_ids.update(ledger.list_failed_item_ids(task_id, error_code="REBUILD_SIDECAR_PENDING"))
        if not incomplete_ids:
            return set()
        return self._service.rebuild_provider.reclassify_incomplete_items(
            task, ledger=ledger, item_ids=incomplete_ids, cancel=cancel_event,
            check_ownership=self.make_rebuild_ownership_checker(task, cancel_event),
            progress=self._service._update_progress, stats=stats,
        )

    @staticmethod
    def skip_retained(ledger, task_id, item_id, album_id, choice, digest, stats, *, path=""):
        """A user's local original is not a verified cloud download. Never adopt it by name."""
        if choice and choice["action"] == "pending_conflict":
            stats["failed"] += 1
            return True
        kept = choice and choice["action"] == "keep_local"
        if not kept and not (path and ledger.is_rebuild_path_retained(task_id, path, item_id=item_id)):
            return False
        observed = choice["cloudSha1"] if kept else ""
        if kept and not valid_sha1(digest):
            # Unknown is not evidence that a previously observed conflict went away.
            pending = ledger.has_failed_item(task_id, item_id, "REBUILD_LOCAL_RETAINED")
            stats["failed" if pending else "skipped"] += 1
            return True
        changed = valid_sha1(digest) and observed != digest.lower()
        if changed or not kept:
            ledger.record_failed_item(task_id=task_id, item_id=item_id, album_id=album_id,
                is_shared=False, file_name=(choice["relPath"] if kept else path).rsplit("/", 1)[-1],
                error_code="REBUILD_LOCAL_RETAINED", error_message="此路径已选择保留本地；云端版本或归属已变化，未写入。请保留本地文件并核对备份冲突。",
                attempts=0, item_json="{}")
            stats["failed"] += 1
        else:
            ledger.remove_failed_item(task_id, item_id)
            stats["skipped"] += 1
        return True

    def apply_sidecar_choice(self, task, ledger, item_id, album_id, choice, payload, cancel, *, primary=None, event=None, shared=False) -> bool:
        """Sidecars aren't media ledger rows; their own keep-local/copy choices still survive."""
        digest = hashlib.sha1(payload).hexdigest()
        retained = {"failed": 0, "skipped": 0}
        if self.skip_retained(ledger, task["id"], item_id, album_id, choice, digest, retained):
            return not retained["failed"]
        rel = choice["actualPath"]
        logical = rel if rel.startswith("/") else f"{task['targetDir'].rstrip('/')}/{rel}"
        _, host = self._service.sandbox.normalize_logical_and_host_path(logical)
        try:
            exists, actual = self.inspect_existing_structured_file(host)
            if primary and (not exists or actual != digest or choice["cloudSha1"] != digest):
                _, primary_host = self.resolve_synced_item_paths(task, primary)
                if not primary_host.is_file():
                    raise MiCloudError("REBUILD_COPY_CHANGED", "主文件缺失，未更新伴随文件。", 409)
                self.check_rebuild_copy(primary_host, primary["diskSha1"], cancel)
            if exists and actual == digest:
                if choice["cloudSha1"] != digest:
                    ledger.update_generated_copy_digest(task["id"], item_id, digest)
                ledger.remove_failed_item(task["id"], item_id)
                return True
            if exists and actual != choice["cloudSha1"]:
                raise MiCloudError("REBUILD_COPY_CHANGED", "伴随文件的本地副本已被修改，未覆盖。", 409)
            atomic_write_bytes_file(self._service.sandbox, logical, payload, cancel_event=cancel, overwrite=exists,
                before_commit_hook=lambda path: self.check_rebuild_copy(path, choice["cloudSha1"], cancel))
            ledger.update_generated_copy_digest(task["id"], item_id, digest)
            ledger.remove_failed_item(task["id"], item_id)
            return True
        except TaskCancelledError:
            raise
        except (OSError, MiCloudError) as exc:
            ledger.record_failed_item(task_id=task["id"], item_id=item_id, album_id=album_id, is_shared=shared,
                file_name=rel.rsplit("/", 1)[-1], error_code="REBUILD_COPY_CHANGED",
                error_message=str(exc), attempts=1, item_json=json.dumps(event or {}, ensure_ascii=False))
            return False

    @staticmethod
    def check_rebuild_copy(host, disk_sha1, cancel_event):
        if (host.is_symlink() or (host.exists() and
                (not host.is_file() or _file_sha1_cancellable(host, cancel_event) != disk_sha1))):
            raise MiCloudError("REBUILD_COPY_CHANGED", "云端副本已被本地修改，未覆盖。请重新预览原位重建。", 409)

    def attachment_copy_output(self, rel_path, row, host, cancel):
        """Only a copy still matching this item's recorded path and bytes is writable."""
        if not rel_path:
            return {}
        disk_sha1 = row.get("diskSha1") if row and row["relPath"] == rel_path else None
        def check(path):
            self.check_rebuild_copy(path, disk_sha1, cancel)
        if not host.exists() and not host.is_symlink():
            return {"force_target_path": host, "repair_mode": "redownload"}
        check(host)
        return {"force_target_path": host, "repair_mode": "overwrite", "before_commit_hook": check}

    def rebuild_media_output(self, task, ledger, item_id, choice, default_rel, sidecar, cancel_event):
        """Use the verified copy, including its parent, for future cloud versions."""
        if not ledger.get_rebuild_committed(task["id"]):
            return None, {}
        row = ledger.get_synced_item(task["id"], item_id)
        rel = choice["actualPath"] if choice else row["relPath"] if row else default_rel
        if rel.startswith("/") != default_rel.startswith("/"):
            raise MiCloudError("REBUILD_PRIVATE_SCOPE_CHANGED", "媒体的私密状态已变化，未写入原路径。", 409)
        parent = rel.rpartition("/")[0]
        def allowed(p):
            candidate = f"{parent}/{p.name}" if parent else p.name
            return not (ledger.is_rebuild_path_retained(task["id"], candidate, item_id=item_id) or
                        (sidecar and ledger.is_rebuild_path_retained(task["id"], candidate + sidecar, item_id="sidecar:" + item_id)))
        if not choice and not row:
            return None, {"path_allowed": allowed}
        logical = rel if rel.startswith("/") else f"{task['targetDir'].rstrip('/')}/{rel}"
        _, host = self._service.sandbox.normalize_logical_and_host_path(logical)
        row = row or {}

        def check_copy(path: Path) -> None:
            self.check_rebuild_copy(path, row.get("diskSha1"), cancel_event)

        check_copy(host)
        return rel, {"path_allowed": allowed, "force_target_path": host, "repair_mode": "overwrite",
                     "before_commit_hook": check_copy}

    def process_single_item(
        self,
        *,
        task: dict[str, Any],
        client: MiCloudClient,
        ledger: AccountLedger,
        gallery_keys: dict[int, str],
        album_names: dict[str, str],
        item: dict[str, Any],
        album_id: str,
        is_shared: bool,
        cancel_event: threading.Event,
        stats: dict[str, int],
        total_items: int | None = None,
        allow_complete: bool = True,
    ) -> None:
        _emit_item_progress = make_item_progress_emitter(
            self._service._update_progress,
            stats,
            total_items=total_items,
            allow_complete=allow_complete,
        )

        task_id = str(task["id"])
        item_id = str(item.get("id") or item.get("sharedGalleryId") or "").strip()
        if not item_id:
            return
        sidecar_choice = ledger.get_rebuild_decision(task_id, "sidecar:" + item_id) if task.get("xmpSidecar") else None

        choice = ledger.get_rebuild_decision(task_id, item_id)
        private = album_id == PRIVATE_ALBUM_ID
        scope_conflict = ""
        scope_hint = "若照片已移回原相册，请运行一次常规备份，而非仅重试失败项。"
        if choice and choice["action"] == "keep_both" and choice["actualPath"].startswith("/") != private:
            scope_conflict = "照片的私密状态已变化，未写入原位重建副本。请重新预览。"
        elif (sidecar_choice and sidecar_choice["action"] not in ("keep_local", "pending_conflict")
                and sidecar_choice["actualPath"].startswith("/") != private):
            scope_conflict = "照片的私密状态已变化，未写入原位重建伴随文件。请重新预览。"
        if scope_conflict:
            # Do not write either part when a pinned path no longer agrees
            # with the current scope. This conflict belongs to one item.
            ledger.record_failed_item(task_id=task_id, item_id=item_id, album_id=album_id, is_shared=is_shared,
                file_name=sanitize_media_filename(str(item.get("fileName") or ""), item_id, str(item.get("mimeType") or "")),
                error_code="REBUILD_PRIVATE_SCOPE_CHANGED", error_message=scope_conflict + scope_hint,
                attempts=1, item_json=json.dumps(item, ensure_ascii=False))
            stats["failed"] += 1
            _emit_item_progress()
            return

        file_name = sanitize_media_filename(
            str(item.get("fileName") or ""),
            item_id,
            str(item.get("mimeType") or ""),
        )
        date_taken_ms = _safe_date_taken_ms(item.get("dateTaken"))
        if private:
            priv_parent_logical, _ = self._service.sandbox.normalize_logical_and_host_path(str(task["privateParentPath"]))
            _, target_logical, target_host = validate_private_album_target(
                self._service.sandbox,
                priv_parent_logical,
                str(task["privateFolderName"]),
                bool(task.get("privateHideDot", True)),
            )
            target_key = f"{target_logical}/{file_name}"
        else:
            root_logical, _ = self._service.sandbox.normalize_logical_and_host_path(str(task["targetDir"]))
            alb_dir = sanitize_album_dir_name(album_names.get(album_id, f"相册_{album_id[-6:]}"), album_id)
            rel_parts = compute_target_rel_path(str(task.get("dirPreset") or "album_flat"), alb_dir, file_name, date_taken_ms)
            target_key = "/".join(rel_parts)
        known_album_dir = private or album_id in album_names
        choice = self.release_if_renamed_keep_local(
            ledger, task, item_id, choice, target_key, allow_dir_change=known_album_dir, primary_id=item_id,
        )
        sidecar_choice = self.release_if_renamed_keep_local(
            ledger, task, "sidecar:" + item_id, sidecar_choice, target_key + ".xmp",
            allow_dir_change=known_album_dir, primary_id=item_id, sidecar_suffix=".xmp",
        )

        def publish_companion(primary=None):
            if not sidecar_choice:
                return True
            return self.apply_sidecar_choice(task, ledger, "sidecar:" + item_id, album_id, sidecar_choice,
                render_xmp_sidecar(item, album_name=album_names.get(album_id, "")), cancel_event,
                primary=primary, event=item, shared=is_shared)
        retained = {"failed": 0, "skipped": 0}
        if self.skip_retained(
            ledger, task_id, item_id, album_id, choice, item.get("sha1"), retained,
            path=choice["actualPath"] if choice and choice["actualPath"] else target_key,
        ):
            companion_ok = True
            if (choice and choice["action"] == "keep_local" and valid_sha1(item.get("sha1"))
                    and item["sha1"].lower() == choice["cloudSha1"]):
                companion_ok = publish_companion()
            stats["failed" if retained["failed"] or not companion_ok else "skipped"] += 1
            _emit_item_progress()
            return
        row = ledger.get_synced_item(task_id, item_id)
        if row and (not ledger.get_rebuild_committed(task_id) or not valid_sha1(item.get("sha1"))
                    or row["sha1"] == str(item["sha1"]).lower()):
            companion_ok = True
            if valid_sha1(item.get("sha1")) and row["sha1"] == str(item["sha1"]).lower():
                companion_ok = publish_companion(row)
                if (row["relPath"].startswith("/") == private
                        and ledger.has_failed_item(task_id, item_id, "REBUILD_PRIVATE_SCOPE_CHANGED")):
                    # The same recorded version has returned to its verified scope.
                    ledger.remove_failed_item(task_id, item_id)
            stats["skipped" if companion_ok else "failed"] += 1
            _emit_item_progress()
            return

        raw_size = item.get("size")
        item_total_bytes = (
            int(raw_size)
            if isinstance(raw_size, (int, float)) and not isinstance(raw_size, bool) and raw_size > 0
            else 0
        )
        _emit_item_progress(phase="downloading", current_file=file_name)

        if private:
            dest_dir = target_host
            rel_path_display = target_key
            self._service._prepare_pending_root_for_write(task, target_logical, consume=False)

            def _ensure_dir() -> Path:
                self._service._prepare_pending_root_for_write(task, target_logical)
                self._service.sandbox.ensure_host_dir(priv_parent_logical, validate_new_segments=True)
                _, resolved = self._service.sandbox.ensure_host_dir(target_logical, validate_new_segments=False)
                return resolved
        else:
            dir_parts = rel_parts[:-1]
            dest_logical = f"{root_logical.rstrip('/')}/{'/'.join(dir_parts)}" if dir_parts else root_logical
            _, dest_dir = self._service.sandbox.normalize_logical_and_host_path(dest_logical)
            rel_path_display = target_key
            self._service._prepare_pending_root_for_write(task, dest_logical, consume=False)

            def _ensure_dir() -> Path:
                self._service._prepare_pending_root_for_write(task, dest_logical)
                _, resolved = self._service.sandbox.ensure_host_dir(dest_logical, validate_new_segments=True)
                return resolved

        known_disk_sha1s = ledger.find_known_disk_sha1s(item_id)

        def _attempt_gallery(_attempt: int, _on_chunk_bytes: Callable[[int], None]) -> None:
            nonlocal rel_path_display, dest_dir, file_name, _ensure_dir
            copy_rel, output = self.rebuild_media_output(
                task, ledger, item_id, choice, rel_path_display,
                ".xmp" if task.get("xmpSidecar") and not sidecar_choice else "", cancel_event,
            )
            if copy_rel:
                rel_path_display = copy_rel
                dest_dir = output["force_target_path"].parent
                file_name = output["force_target_path"].name
                logical = copy_rel if copy_rel.startswith("/") else f"{task['targetDir'].rstrip('/')}/{copy_rel}"

                def _ensure_dir() -> Path:
                    return self._service.sandbox.ensure_host_dir(logical.rpartition("/")[0], validate_new_segments=False)[1]

            res = self._service._op("download_and_decrypt_item", download_and_decrypt_item)(
                client,
                item,
                is_shared=is_shared,
                gallery_keys=gallery_keys,
                sandbox=self._service.sandbox,
                dest_dir=dest_dir,
                final_filename=file_name,
                ensure_dest_dir=_ensure_dir,
                speed_limit_kbps=int(task.get("speedLimitKBps") or 0),
                exif_backfill_jpeg=bool(task.get("exifBackfillJpeg", False)),
                cancel_event=cancel_event,
                on_bytes=_on_chunk_bytes,
                known_disk_sha1s=known_disk_sha1s,
                resume_enabled=True,
                **output,
                xmp_sidecar=bool(task.get("xmpSidecar", False)) and not sidecar_choice,
                album_name=album_names.get(album_id, ""),
            )
            actual_name = str(res.get("fileName") or file_name)
            if actual_name != file_name and "/" in rel_path_display:
                actual_rel_path = f"{rel_path_display.rsplit('/', 1)[0]}/{actual_name}"
            else:
                actual_rel_path = actual_name if actual_name != file_name else rel_path_display
            item_media_type = "video" if str(item.get("type") or "").lower() == "video" else "image"
            item_mime_type = str(item.get("mimeType") or "").lower()
            ledger.record_synced_item(
                task_id=task_id,
                item_id=item_id,
                album_id=album_id,
                is_shared=is_shared,
                file_name=actual_name,
                rel_path=actual_rel_path,
                size_bytes=int(res.get("fileSize", res["bytes"])),
                sha1=str(res["sha1"]),
                disk_sha1=str(res.get("diskSha1") or res["sha1"]),
                media_type=item_media_type,
                mime_type=item_mime_type,
                date_taken_ms=date_taken_ms,
            )
            companion_ok = publish_companion()
            downloaded = res["status"] == "downloaded"
            if downloaded:
                stats["bytes"] += int(res["bytes"])
            # A media item has one outcome even when its primary bytes were saved.
            stats["failed" if not companion_ok else "downloaded" if downloaded else "skipped"] += 1
            _emit_item_progress(bytes_val=stats["bytes"])

        def _on_gallery_deleted() -> None:
            cleanup_logical = target_logical if album_id == PRIVATE_ALBUM_ID else dest_logical
            if not self._service._task_store.staging_cleanup_touches_pending_root(task, cleanup_logical):
                purge_staging_parts(dest_dir, item_ids={item_id})

        run_item_with_retry(
            attempt_fn=_attempt_gallery,
            cancel_event=cancel_event,
            retry_backoff_sec=self._service._retry_backoff_sec,
            emit_progress=_emit_item_progress,
            stats=stats,
            ledger=ledger,
            task_id=task_id,
            item_id=item_id,
            album_id=album_id,
            is_shared=is_shared,
            file_name=lambda: file_name,
            item_json=json.dumps(item, ensure_ascii=False),
            file_total=item_total_bytes,
            on_deleted=_on_gallery_deleted,
            format_error_message=lambda exc: (
                str(exc or "下载失败")
                + (scope_hint if getattr(exc, "code", "") == "REBUILD_PRIVATE_SCOPE_CHANGED" else "")
            ),
        )

    def process_single_recording(
        self,
        *,
        task: dict[str, Any],
        client: MiCloudClient,
        ledger: AccountLedger,
        micloud_keys: dict[int, str],
        item: dict[str, Any],
        cancel_event: threading.Event,
        stats: dict[str, int],
        total_items: int | None = None,
        allow_complete: bool = True,
    ) -> None:
        _emit_rec_progress = make_item_progress_emitter(
            self._service._update_progress,
            stats,
            total_items=total_items,
            allow_complete=allow_complete,
        )

        task_id = str(task["id"])
        item_id = str(item.get("id") or "").strip()
        if not item_id:
            return
        sidecar_choice = ledger.get_rebuild_decision(task_id, "sidecar:" + item_id) if task.get("metadataSidecar") else None
        category = str(item.get("category") or "recorder")
        if category not in VALID_RECORDER_CATEGORIES:
            category = "recorder"
        file_name = sanitize_media_filename(
            str(item.get("fileName") or ""),
            item_id,
            str(item.get("mimeType") or ""),
        )
        recorded_at_ms = _safe_date_taken_ms(item.get("recordedAtMs"))
        rel_parts = compute_recorder_rel_path(
            str(task.get("dirPreset") or "category_ym"),
            category,
            file_name,
            recorded_at_ms,
        )
        rel_path_display = "/".join(rel_parts)
        choice = self.release_if_renamed_keep_local(
            ledger, task, item_id, ledger.get_rebuild_decision(task_id, item_id), rel_path_display,
            primary_id=item_id,
        )
        sidecar_choice = self.release_if_renamed_keep_local(
            ledger, task, "sidecar:" + item_id, sidecar_choice, rel_path_display + ".json",
            primary_id=item_id, sidecar_suffix=".json",
        )

        def publish_companion(primary=None):
            if not sidecar_choice:
                return True
            return self.apply_sidecar_choice(task, ledger, "sidecar:" + item_id, str(item.get("category") or "recorder"), sidecar_choice,
                render_recorder_sidecar(item), cancel_event, primary=primary, event=item)
        retained = {"failed": 0, "skipped": 0}
        if self.skip_retained(
            ledger, task_id, item_id, str(item.get("category") or "recorder"), choice, item.get("sha1"), retained,
            path=choice["actualPath"] if choice and choice["actualPath"] else rel_path_display,
        ):
            companion_ok = True
            if (choice and choice["action"] == "keep_local" and valid_sha1(item.get("sha1"))
                    and item["sha1"].lower() == choice["cloudSha1"]):
                companion_ok = publish_companion()
            stats["failed" if retained["failed"] or not companion_ok else "skipped"] += 1
            _emit_rec_progress()
            return
        row = ledger.get_synced_item(task_id, item_id)
        if row and (not ledger.get_rebuild_committed(task_id) or not valid_sha1(item.get("sha1"))
                    or row["sha1"] == str(item["sha1"]).lower()):
            companion_ok = True
            if valid_sha1(item.get("sha1")) and row["sha1"] == str(item["sha1"]).lower():
                companion_ok = publish_companion(row)
            stats["skipped" if companion_ok else "failed"] += 1
            _emit_rec_progress()
            return

        raw_size = item.get("size")
        item_total_bytes = (
            int(raw_size)
            if isinstance(raw_size, (int, float)) and not isinstance(raw_size, bool) and raw_size > 0
            else 0
        )
        _emit_rec_progress(phase="downloading", current_file=file_name)

        root_logical, _ = self._service.sandbox.normalize_logical_and_host_path(str(task["targetDir"]))
        dir_parts = rel_parts[:-1]
        dest_logical = f"{root_logical.rstrip('/')}/{'/'.join(dir_parts)}" if dir_parts else root_logical
        _, dest_dir = self._service.sandbox.normalize_logical_and_host_path(dest_logical)
        self._service._prepare_pending_root_for_write(task, dest_logical, consume=False)

        def _ensure_dir() -> Path:
            self._service._prepare_pending_root_for_write(task, dest_logical)
            _, resolved = self._service.sandbox.ensure_host_dir(dest_logical, validate_new_segments=True)
            return resolved

        known_disk_sha1s = ledger.find_known_disk_sha1s(item_id)

        def _attempt_recording(_attempt: int, _on_chunk_bytes: Callable[[int], None]) -> None:
            nonlocal rel_path_display, dest_dir, file_name, _ensure_dir
            copy_rel, output = self.rebuild_media_output(
                task, ledger, item_id, choice, rel_path_display,
                ".json" if task.get("metadataSidecar") and not sidecar_choice else "", cancel_event,
            )
            if copy_rel:
                rel_path_display = copy_rel
                dest_dir = output["force_target_path"].parent
                file_name = output["force_target_path"].name
                logical = copy_rel if copy_rel.startswith("/") else f"{task['targetDir'].rstrip('/')}/{copy_rel}"

                def _ensure_dir() -> Path:
                    return self._service.sandbox.ensure_host_dir(logical.rpartition("/")[0], validate_new_segments=False)[1]

            res = self._service._op("download_and_decrypt_recording", download_and_decrypt_recording)(
                client,
                item,
                micloud_keys=micloud_keys,
                sandbox=self._service.sandbox,
                dest_dir=dest_dir,
                final_filename=file_name,
                ensure_dest_dir=_ensure_dir,
                speed_limit_kbps=int(task.get("speedLimitKBps") or 0),
                audio_tag_backfill_mp3=bool(task.get("audioTagBackfillMp3", False)),
                metadata_sidecar=bool(task.get("metadataSidecar", False)) and not sidecar_choice,
                cancel_event=cancel_event,
                on_bytes=_on_chunk_bytes,
                known_disk_sha1s=known_disk_sha1s,
                resume_enabled=True,
                **output,
            )
            actual_name = str(res.get("fileName") or file_name)
            if actual_name != file_name and "/" in rel_path_display:
                actual_rel_path = f"{rel_path_display.rsplit('/', 1)[0]}/{actual_name}"
            else:
                actual_rel_path = actual_name if actual_name != file_name else rel_path_display
            ledger.record_synced_item(
                task_id=task_id,
                item_id=item_id,
                album_id=category,
                is_shared=False,
                file_name=actual_name,
                rel_path=actual_rel_path,
                size_bytes=int(res.get("fileSize", res["bytes"])),
                sha1=str(res["sha1"]),
                disk_sha1=str(res.get("diskSha1") or res["sha1"]),
                media_type="audio",
                mime_type=str(item.get("mimeType") or ""),
                date_taken_ms=recorded_at_ms,
            )
            companion_ok = publish_companion()
            downloaded = res["status"] == "downloaded"
            if downloaded:
                stats["bytes"] += int(res["bytes"])
            # A media item has one outcome even when its primary bytes were saved.
            stats["failed" if not companion_ok else "downloaded" if downloaded else "skipped"] += 1
            _emit_rec_progress(bytes_val=stats["bytes"])

        def _on_recording_deleted() -> None:
            if not self._service._task_store.staging_cleanup_touches_pending_root(task, dest_logical):
                purge_staging_parts(dest_dir, item_ids={item_id})

        run_item_with_retry(
            attempt_fn=_attempt_recording,
            cancel_event=cancel_event,
            retry_backoff_sec=self._service._retry_backoff_sec,
            emit_progress=_emit_rec_progress,
            stats=stats,
            ledger=ledger,
            task_id=task_id,
            item_id=item_id,
            album_id=category,
            is_shared=False,
            file_name=lambda: file_name,
            item_json=json.dumps(item, ensure_ascii=False),
            file_total=item_total_bytes,
            on_deleted=_on_recording_deleted,
        )

    def process_single_drive_file(
        self,
        *,
        task: dict[str, Any],
        client: MiCloudClient,
        ledger: AccountLedger,
        micloud_keys: dict[int, str],
        item: dict[str, Any],
        rel_segs: tuple[str, ...],
        top_folder_id: str,
        cancel_event: threading.Event,
        stats: dict[str, int],
        total_items: int | None = None,
        allow_complete: bool = False,
        shared_previous_paths: set[tuple[str, ...]] | None = None,
        path_claims: _DrivePathClaims | None = None,
        folder_ids: Collection[str] = (),
        preloaded_synced_rows: Mapping[str, dict[str, Any]] | None = None,
        has_rebuild_choices: bool | None = None,
    ) -> None:
        task_id = str(task["id"])
        file_id = str(item.get("id") or "").strip()
        if not file_id or not rel_segs:
            return
        sync_mode = str(task.get("driveSyncMode") or "smart").strip()
        if sync_mode not in VALID_DRIVE_SYNC_MODES:
            sync_mode = "smart"
        sha1 = str(item.get("sha1") or "").strip().lower()
        size = max(0, int(item.get("size") or 0))
        if size == 0 and not sha1:
            sha1 = EMPTY_SHA1
        target_key = "/".join(rel_segs)
        if has_rebuild_choices is False:
            choice = None
        else:
            choice = self.release_if_renamed_keep_local(
                ledger, task, file_id, ledger.get_rebuild_decision(task_id, file_id), target_key,
            )
            if self.skip_retained(
                ledger, task_id, file_id, top_folder_id or DRIVE_ROOT_FOLDER_ID, choice, sha1, stats,
                path=choice["actualPath"] if choice and choice["actualPath"] else target_key,
            ):
                return
        if choice:
            rel_segs = tuple(choice["actualPath"].split("/"))
        modify_time_ms = _safe_date_taken_ms(item.get("modifyTimeMs") or item.get("modifyTime"))
        rel_path_display = "/".join(rel_segs)
        file_name = rel_segs[-1]
        task_target_dir = str(task["targetDir"]).rstrip("/")
        target_logical = f"{task_target_dir}/{rel_path_display}"
        self._service._prepare_pending_root_for_write(task, target_logical, consume=False)
        parent_logical = target_logical.rsplit("/", 1)[0]

        _emit_drive_progress = make_item_progress_emitter(
            self._service._update_progress,
            stats,
            total_items=total_items,
            allow_complete=allow_complete,
            default_phase="downloading",
            default_current_file=rel_path_display,
            default_file_total=size,
        )

        def _regular_sha1_matches(path: Path, accepted: set[str]) -> bool:
            if not accepted or path.is_symlink() or not path.exists() or not path.is_file():
                return False
            try:
                return _file_sha1_cancellable(path, cancel_event) in accepted
            except TaskCancelledError:
                raise
            except OSError:
                return False

        if preloaded_synced_rows is not None:
            prev_row = preloaded_synced_rows.get(file_id)
        else:
            prev_row = ledger.get_synced_item(task_id, file_id)
        prev_shared = bool(prev_row and shared_previous_paths and
                           _drive_rel_key(str(prev_row["relPath"])) in shared_previous_paths)
        target_host: Path | None = None
        if prev_row is not None:
            prev_rel = str(prev_row.get("relPath") or "").strip()
            prev_sha1 = str(prev_row.get("sha1") or "").strip().lower()
            prev_disk_sha1 = str(prev_row.get("diskSha1") or prev_sha1).strip().lower()
            prev_accepted = {s for s in (prev_sha1, prev_disk_sha1) if s}
            same_content = (prev_sha1 == sha1 and bool(sha1)) or (
                not sha1 and not prev_sha1 and int(prev_row.get("sizeBytes") or 0) == size
            )
            if same_content and prev_rel == rel_path_display and not prev_row.get("cloudDeleted"):
                if not prev_shared:
                    stats["skipped"] += 1
                    _emit_drive_progress()
                    return
                _, target_host = self._service.sandbox.normalize_logical_and_host_path(target_logical)
                if _regular_sha1_matches(target_host, prev_accepted):
                    stats["skipped"] += 1
                    _emit_drive_progress()
                    return

        if target_host is None:
            _, target_host = self._service.sandbox.normalize_logical_and_host_path(target_logical)
        dest_dir = target_host.parent

        prefix = _drive_rel_key(rel_path_display)[:-1]
        # A rebuilt copy stays in its confirmed directory after a cloud move.
        # Its basename must never consult or claim a slot in the new parent.
        parent_id = (path_claims.parent_for_prefix(prefix, folder_ids)
                     if choice and path_claims is not None else drive_parent_id(item))

        def _allowed(path: Path) -> bool:
            rel = "/".join((*rel_segs[:-1], path.name))
            return ((has_rebuild_choices is False or not ledger.is_rebuild_path_retained(task_id, rel, item_id=file_id))
                    and (not choice or rel == choice["actualPath"])
                    and (path_claims is None or path_claims.allows(parent_id, file_id, prefix, path)))

        def _record(**kwargs: Any) -> None:
            if path_claims is not None:
                path_claims.remember(parent_id, file_id, str(kwargs["rel_path"]))
            ledger.record_synced_item(**kwargs)

        def _ensure_dir() -> Path:
            self._service._prepare_pending_root_for_write(task, parent_logical)
            _, resolved = self._service.sandbox.ensure_host_dir(parent_logical, validate_new_segments=False)
            return resolved

        if prev_row is not None:

            prev_host: Path | None = None
            if prev_rel and prev_rel != rel_path_display:
                try:
                    _, prev_host = self.resolve_synced_item_paths(task, prev_row)
                except SecurityBoundaryError:
                    prev_host = None

            # Case B: Same content, moved or renamed on cloud.
            if same_content and prev_rel != rel_path_display:
                target_accepted = {s for s in (sha1, prev_disk_sha1) if s}
                if _allowed(target_host) and _regular_sha1_matches(target_host, target_accepted):
                    if (
                        sync_mode in ("smart", "strict")
                        and not prev_shared
                        and prev_host is not None
                        and prev_host != target_host
                        and _regular_sha1_matches(prev_host, prev_accepted)
                    ):
                        try:
                            prev_host.unlink(missing_ok=True)
                        except OSError:
                            pass
                    _record(
                        task_id=task_id,
                        item_id=file_id,
                        album_id=top_folder_id or DRIVE_ROOT_FOLDER_ID,
                        is_shared=False,
                        file_name=file_name,
                        rel_path=rel_path_display,
                        size_bytes=size,
                        sha1=sha1 or prev_sha1,
                        disk_sha1=prev_disk_sha1 or sha1,
                        media_type="file",
                        mime_type="",
                        date_taken_ms=modify_time_ms,
                    )
                    stats["skipped"] += 1
                    _emit_drive_progress()
                    return
                if prev_host is not None and _regular_sha1_matches(prev_host, prev_accepted):
                    try:
                        dest_logical = target_logical
                        dest_name = file_name
                        dest_rel = rel_path_display
                        if target_host.exists() or target_host.is_symlink() or not _allowed(target_host):
                            chosen_p, already_match, _, _ = _choose_final_path(
                                dest_dir,
                                file_name,
                                file_id,
                                sha1,
                                extra_accepted_sha1s=prev_accepted,
                                path_allowed=_allowed,
                            )
                            dest_name = chosen_p.name
                            dest_rel = (
                                f"{rel_path_display.rsplit('/', 1)[0]}/{dest_name}"
                                if "/" in rel_path_display
                                else dest_name
                            )
                            dest_logical = f"{task_target_dir}/{dest_rel}"
                            if already_match:
                                if sync_mode in ("smart", "strict") and not prev_shared and prev_host != chosen_p:
                                    prev_host.unlink(missing_ok=True)
                                _record(
                                    task_id=task_id,
                                    item_id=file_id,
                                    album_id=top_folder_id or DRIVE_ROOT_FOLDER_ID,
                                    is_shared=False,
                                    file_name=dest_name,
                                    rel_path=dest_rel,
                                    size_bytes=size,
                                    sha1=sha1 or prev_sha1,
                                    disk_sha1=prev_disk_sha1 or sha1,
                                    media_type="file",
                                    mime_type="",
                                    date_taken_ms=modify_time_ms,
                                )
                                stats["skipped"] += 1
                                _emit_drive_progress()
                                return
                        self._service._prepare_pending_root_for_write(task, dest_logical)
                        relocate_or_copy_drive_file(
                            self._service.sandbox,
                            prev_host,
                            dest_logical,
                            keep_source=(sync_mode == "append_only" or prev_shared),
                            overwrite_dst=False,
                            cancel_event=cancel_event,
                        )
                        _record(
                            task_id=task_id,
                            item_id=file_id,
                            album_id=top_folder_id or DRIVE_ROOT_FOLDER_ID,
                            is_shared=False,
                            file_name=dest_name,
                            rel_path=dest_rel,
                            size_bytes=size,
                            sha1=sha1 or prev_sha1,
                            disk_sha1=prev_disk_sha1 or sha1,
                            media_type="file",
                            mime_type="",
                            date_taken_ms=modify_time_ms,
                        )
                        stats["skipped"] += 1
                        _emit_drive_progress()
                        return
                    except TaskCancelledError:
                        raise
                    except Exception as exc:
                        self._service._log(
                            logging.WARNING,
                            "drive_relocate_fallback_download",
                            task_id=task_id,
                            file_id=file_id,
                            exc_type=type(exc).__name__,
                        )

        # Case C / D: Content modified or new file.
        is_content_update = prev_row is not None and (
            (str(prev_row.get("sha1") or "").strip().lower() != sha1)
            if (sha1 or str(prev_row.get("sha1") or "").strip())
            else (int(prev_row.get("sizeBytes") or 0) != size)
        )
        force_target: Path | None = None
        repair_mode: str | None = None
        before_commit_hook: Callable[[Path], None] | None = None
        before_replace_hook: Callable[[Path], None] | None = None
        pending_archive: dict[str, Path | None] = {"path": None, "live_path": None}
        post_commit_prev_host: Path | None = None
        post_commit_prev_rel = ""
        post_commit_prev_accepted: set[str] = set()

        def _same_regular_file_bytes(
            path_a: Path,
            path_b: Path,
            *,
            check_cancel: threading.Event | None = None,
        ) -> bool:
            if (
                path_a.is_symlink()
                or path_b.is_symlink()
                or not path_a.is_file()
                or not path_b.is_file()
            ):
                return False
            try:
                if path_a.stat().st_size != path_b.stat().st_size:
                    return False
                return (
                    _file_sha1_cancellable(path_a, check_cancel)
                    == _file_sha1_cancellable(path_b, check_cancel)
                )
            except TaskCancelledError:
                raise
            except OSError:
                return False

        def _rollback_uncommitted_archive() -> None:
            archived_path = pending_archive["path"]
            live_path = pending_archive["live_path"]
            if archived_path is None or live_path is None:
                return
            if not _same_regular_file_bytes(live_path, archived_path, check_cancel=None):
                return
            try:
                archived_path.unlink(missing_ok=True)
            except OSError:
                return
            pending_archive["path"] = None
            pending_archive["live_path"] = None
            try:
                _, hist_root_host = self._service.sandbox.normalize_logical_and_host_path(
                    f"{task_target_dir.rstrip('/')}/{DRIVE_HISTORY_DIR_NAME}"
                )
                cur = archived_path.parent
                while cur != cur.parent:
                    if cur.is_symlink() or not cur.is_dir():
                        break
                    cur.rmdir()
                    if cur == hist_root_host:
                        break
                    cur = cur.parent
            except (SecurityBoundaryError, OSError):
                pass
        if is_content_update and prev_row is not None:
            prev_rel = str(prev_row.get("relPath") or "").strip()
            prev_sha1 = str(prev_row.get("sha1") or "").strip().lower()
            prev_disk_sha1 = str(prev_row.get("diskSha1") or prev_sha1).strip().lower()
            prev_accepted = {s for s in (prev_sha1, prev_disk_sha1) if s}
            resolved_prev_host: Path | None = None
            if prev_rel and prev_rel != rel_path_display:
                try:
                    _, resolved_prev_host = self.resolve_synced_item_paths(task, prev_row)
                except SecurityBoundaryError:
                    resolved_prev_host = None
            target_exists = target_host.exists() or target_host.is_symlink()
            in_place_path: Path | None = None
            in_place_rel = ""
            if prev_rel == rel_path_display:
                in_place_path = target_host
                in_place_rel = rel_path_display
            elif (
                target_exists
                and resolved_prev_host is not None
                and resolved_prev_host.parent == target_host.parent
                and is_drive_disambiguated_name(resolved_prev_host.name, file_name, file_id)
            ):
                in_place_path = resolved_prev_host
                in_place_rel = prev_rel

            if in_place_path is not None and not prev_shared and _allowed(in_place_path):
                if sync_mode in ("smart", "append_only"):
                    def _archive_before_commit(
                        final_path: Path,
                        *,
                        _in_place_rel: str = in_place_rel,
                    ) -> None:
                        # Archive only AFTER the new cloud version is downloaded and SHA-1 verified.
                        if final_path.exists() and not final_path.is_symlink() and final_path.is_file():
                            prev_archived = pending_archive["path"]
                            if (
                                prev_archived is not None
                                and pending_archive["live_path"] == final_path
                                and _same_regular_file_bytes(
                                    final_path, prev_archived, check_cancel=cancel_event
                                )
                            ):
                                return
                            archive_fn = self._service._op(
                                "archive_drive_file_to_history", archive_drive_file_to_history
                            )
                            archived = archive_fn(
                                self._service.sandbox,
                                task_target_dir,
                                final_path,
                                _in_place_rel,
                                cancel_event=cancel_event,
                                keep_source=True,
                            )
                            pending_archive["path"] = archived
                            pending_archive["live_path"] = final_path

                    def _verify_live_matches_archive(final_path: Path) -> None:
                        archived_path = pending_archive["path"]
                        live_path = pending_archive["live_path"]
                        if archived_path is None:
                            if final_path.exists() or final_path.is_symlink():
                                raise MiCloudError(
                                    "REPAIR_TARGET_EXISTS",
                                    "同步期间本地文件已变更，已保留当前本地文件，请稍后重试",
                                    409,
                                )
                            return
                        if (
                            live_path != final_path
                            or not _same_regular_file_bytes(
                                final_path, archived_path, check_cancel=cancel_event
                            )
                        ):
                            raise MiCloudError(
                                "REPAIR_TARGET_EXISTS",
                                "同步期间本地文件已变更，已保留当前本地文件与历史归档，请稍后重试",
                                409,
                            )

                    before_commit_hook = _archive_before_commit
                    before_replace_hook = _verify_live_matches_archive
                    force_target = in_place_path
                    repair_mode = "overwrite"
                else:
                    force_target = in_place_path
                    repair_mode = "overwrite"
            else:
                # Path changed (rename/move) with modified content: let _choose_final_path pick
                # target or a disambiguated path without ever overwriting an unrelated/retained file.
                post_commit_prev_host = resolved_prev_host
                post_commit_prev_rel = prev_rel
                post_commit_prev_accepted = prev_accepted

        if choice and force_target is not None:
            # Check the bytes about to be replaced, after downloading and before archiving/publishing.
            archive = before_commit_hook

            def _guard_rebuild_copy(final_path: Path) -> None:
                self.check_rebuild_copy(final_path, prev_disk_sha1, cancel_event)
                if archive is not None:
                    archive(final_path)

            before_commit_hook = _guard_rebuild_copy

        known_disk_sha1s = set() if is_content_update else ledger.find_known_disk_sha1s(file_id)
        committed = False

        def _attempt_drive(_attempt: int, _on_chunk_bytes: Callable[[int], None]) -> None:
            nonlocal committed
            res = download_drive_file(
                client,
                file_id=file_id,
                expected_sha1=sha1,
                expected_size=size,
                modify_time_ms=modify_time_ms,
                micloud_keys=micloud_keys,
                sandbox=self._service.sandbox,
                dest_dir=dest_dir,
                final_filename=file_name,
                ensure_dest_dir=_ensure_dir,
                speed_limit_kbps=int(task.get("speedLimitKBps") or 0),
                cancel_event=cancel_event,
                on_bytes=_on_chunk_bytes,
                known_disk_sha1s=set() if is_content_update else known_disk_sha1s,
                force_target_path=force_target,
                repair_mode=repair_mode,
                before_commit_hook=before_commit_hook,
                before_replace_hook=before_replace_hook,
                path_allowed=_allowed,
            )
            committed = True
            actual_name = str(res.get("fileName") or file_name)
            if actual_name != file_name and "/" in rel_path_display:
                actual_rel_path = f"{rel_path_display.rsplit('/', 1)[0]}/{actual_name}"
            else:
                actual_rel_path = actual_name if actual_name != file_name else rel_path_display
            actual_host_path = Path(res["path"])
            if (
                post_commit_prev_host is not None
                and not prev_shared
                and post_commit_prev_host != actual_host_path
                and _regular_sha1_matches(post_commit_prev_host, post_commit_prev_accepted)
            ):
                if sync_mode == "smart":
                    try:
                        archive_fn = self._service._op(
                            "archive_drive_file_to_history", archive_drive_file_to_history
                        )
                        archive_fn(
                            self._service.sandbox,
                            task_target_dir,
                            post_commit_prev_host,
                            post_commit_prev_rel,
                            cancel_event=cancel_event,
                        )
                    except (MiCloudError, SecurityBoundaryError, FileNotFoundError, OSError) as exc:
                        self._service._log(
                            logging.WARNING,
                            "drive_prev_archive_failed",
                            task_id=task_id,
                            file_id=file_id,
                            exc_type=type(exc).__name__,
                        )
                elif sync_mode == "strict":
                    try:
                        post_commit_prev_host.unlink(missing_ok=True)
                    except OSError:
                        pass
            _record(
                task_id=task_id,
                item_id=file_id,
                album_id=top_folder_id or DRIVE_ROOT_FOLDER_ID,
                is_shared=False,
                file_name=actual_name,
                rel_path=actual_rel_path,
                size_bytes=int(res.get("fileSize", res["bytes"])),
                sha1=str(res["sha1"]),
                disk_sha1=str(res.get("diskSha1") or res["sha1"]),
                media_type="file",
                mime_type="",
                date_taken_ms=modify_time_ms,
            )
            if res["status"] == "downloaded":
                stats["downloaded"] += 1
                stats["bytes"] += int(res["bytes"])
            else:
                stats["skipped"] += 1
            _emit_drive_progress(bytes_val=stats["bytes"])

        def _on_drive_deleted() -> None:
            if not self._service._task_store.staging_cleanup_touches_pending_root(task, parent_logical):
                purge_staging_parts(dest_dir, item_ids={file_id})

        payload_with_rel = dict(item)
        payload_with_rel["_relSegs"] = list(rel_segs)
        payload_with_rel["_topFolderId"] = top_folder_id
        try:
            run_item_with_retry(
                attempt_fn=_attempt_drive,
                cancel_event=cancel_event,
                retry_backoff_sec=self._service._retry_backoff_sec,
                emit_progress=_emit_drive_progress,
                stats=stats,
                ledger=ledger,
                task_id=task_id,
                item_id=file_id,
                album_id=top_folder_id or DRIVE_ROOT_FOLDER_ID,
                is_shared=False,
                file_name=file_name,
                item_json=json.dumps(payload_with_rel, ensure_ascii=False),
                file_total=size,
                throttle_sec=0.25,
                emit_before_attempt=True,
                on_deleted=_on_drive_deleted,
                fatal_micloud_codes=("AUTH_EXPIRED", "DRIVE_PRIVACY_WITHDRAWN"),
                non_retryable_micloud_codes=(
                    "STAGING_DIR_UNSAFE",
                    "REPAIR_TARGET_EXISTS",
                    "DRIVE_TARGET_UNSAFE",
                    "REBUILD_COPY_CHANGED",
                ),
            )
        finally:
            if not committed:
                _rollback_uncommitted_archive()

    def resolve_synced_item_paths(self, task: dict[str, Any], row: dict[str, Any]) -> tuple[str, Path]:
        rel = str(row.get("relPath") or "").strip()
        if str(row.get("albumId") or "") in (PRIVATE_ALBUM_ID, PRIVATE_NOTE_FOLDER_ID) and rel.startswith("/"):
            logical = rel
        elif rel.startswith("/"):
            logical = rel
        else:
            logical = f"{str(task['targetDir']).rstrip('/')}/{rel.lstrip('/')}"
        return self._service.sandbox.normalize_logical_and_host_path(logical)

    def inspect_existing_structured_file(self, host_path: Path) -> tuple[bool, str | None]:
        """Distinguish missing file from readable regular file and unreadable/unsafe existing file."""
        unsafe = MiCloudError("STRUCTURED_TARGET_UNSAFE", f"目标路径为符号链接或非普通文件，已中止覆盖：{host_path.name}", 400)
        try:
            with open_regular_read(host_path, unsafe_error=unsafe) as opened:
                if opened is None:
                    return False, None
                rf, _ = opened
                h = hashlib.sha1()
                for buf in iter(lambda: rf.read(65536), b""):
                    h.update(buf)
                return True, h.hexdigest().lower()
        except OSError as exc:
            raise MiCloudError(
                "STRUCTURED_EXISTING_UNREADABLE",
                f"读取现有本地文件失败，已中止覆盖以保护历史版本：{host_path.name}",
                500,
            ) from exc

    def structured_file_sha1(self, host_path: Path) -> str | None:
        if host_path.is_symlink() or not host_path.exists() or not host_path.is_file():
            return None
        try:
            import hashlib as _hl

            h = _hl.sha1()
            with host_path.open("rb") as rf:
                while True:
                    buf = rf.read(65536)
                    if not buf:
                        break
                    h.update(buf)
            return h.hexdigest().lower()
        except OSError:
            return None

    def write_versioned_structured_file(
        self,
        *,
        task_id: str,
        ledger: AccountLedger,
        item_id: str,
        album_id: str,
        root_logical: str,
        rel_path: str,
        is_absolute_rel: bool,
        file_name: str,
        data: bytes,
        source_sha1: str | None = None,
        media_type: str,
        mime_type: str,
        mtime_ms: int,
        archive_history: bool,
        cancel_event: threading.Event,
        stats: dict[str, int],
    ) -> bool | None:
        """True: written; False: verified equal; None: retained/blocked, never a published master."""
        import hashlib as _hl

        new_sha1 = _hl.sha1(data).hexdigest().lower()
        choice = ledger.get_rebuild_decision(task_id, item_id)
        if self.skip_retained(ledger, task_id, item_id, album_id, choice, source_sha1 or new_sha1, stats,
                               path=choice["actualPath"] if choice and choice["actualPath"] else rel_path):
            return None
        if choice:
            rel_path = choice["actualPath"]
            if rel_path.startswith("/") != is_absolute_rel or (is_absolute_rel and not rel_path.startswith(root_logical.rstrip("/") + "/")):
                raise MiCloudError("REBUILD_PRIVATE_SCOPE_CHANGED", "输出的私密状态或目录已变化，未写入原位重建副本。", 409)
            file_name = rel_path.rsplit("/", 1)[-1]
        logical_path = rel_path if is_absolute_rel else f"{root_logical.rstrip('/')}/{rel_path.lstrip('/')}"
        _, host_path = self._service.sandbox.normalize_logical_and_host_path(logical_path)
        exists, existing_sha1 = self.inspect_existing_structured_file(host_path)
        trusted_sha1 = self._service._repair_verify.managed_structured_sha1(ledger, task_id, item_id, rel_path, choice)
        protected = trusted_sha1 is not None
        is_master = item_id in ("sms:json", "calllog:json")

        def record_copy_conflict():
            ledger.record_failed_item(task_id=task_id, item_id=item_id, album_id=album_id, is_shared=False,
                file_name=file_name, error_code="REBUILD_COPY_CHANGED",
                error_message="云端副本已被本地修改或缺少落盘记录，未覆盖。请校验后选择处理方式。",
                attempts=0, item_json="{}")
            stats["failed"] += 1

        if protected and exists and existing_sha1 != trusted_sha1 and (
                existing_sha1 != new_sha1 or is_master):
            # Master bytes include existing local rows: matching regenerated bytes is not independent evidence.
            record_copy_conflict()
            return None

        unchanged = exists and existing_sha1 == new_sha1
        written_len, written_sha1 = len(data), new_sha1
        if not unchanged:
            def before_commit(target: Path) -> None:
                if protected:
                    self.check_rebuild_copy(target, trusted_sha1, cancel_event)
                if archive_history and exists:
                    hist_rel = rel_path.removeprefix(root_logical.rstrip("/") + "/") if is_absolute_rel else rel_path
                    archive_fn = self._service._op(
                        "archive_drive_file_to_history", archive_drive_file_to_history
                    )
                    archive_fn(self._service.sandbox, root_logical, target, hist_rel,
                               cancel_event=cancel_event, keep_source=True)

            try:
                _, written_len, written_sha1 = atomic_write_bytes_file(
                    self._service.sandbox, logical_path, data, cancel_event=cancel_event,
                    overwrite=not protected or exists, mtime_ms=mtime_ms,
                    before_commit_hook=before_commit if protected or (archive_history and exists) else None,
                )
            except (FileExistsError, MiCloudError) as exc:
                if not protected or (isinstance(exc, MiCloudError) and exc.code != "REBUILD_COPY_CHANGED"):
                    raise
                record_copy_conflict()
                return None
        ledger.record_synced_item(
            task_id=task_id,
            item_id=item_id,
            album_id=album_id,
            is_shared=False,
            file_name=file_name,
            rel_path=rel_path,
            size_bytes=written_len,
            sha1=source_sha1 or written_sha1,
            disk_sha1=written_sha1,
            media_type=media_type,
            mime_type=mime_type,
            date_taken_ms=mtime_ms,
        )
        if unchanged:
            stats["skipped"] += 1
            return False
        stats["downloaded"] += 1
        stats["bytes"] += written_len
        return True

    def fetch_validated_contact_bundle(
        self,
        client: MiCloudClient,
        cancel_event: threading.Event,
    ) -> tuple[bytes, bytes, list[dict[str, Any]], str]:
        """Fetch and validate contacts vCard + optional initdata before any archive overwrite."""
        initdata_ok = False
        init_contacts: list[dict[str, Any]] = []
        groups: list[dict[str, Any]] = []
        try:
            init_contacts, groups = fetch_contacts_initdata(client, cancel_event=cancel_event)
            initdata_ok = True
        except TaskCancelledError:
            raise
        except MiCloudError as exc:
            if exc.code == "AUTH_EXPIRED":
                raise
            if exc.code == "PAGINATION_INCOMPLETE":
                initdata_ok = False
        vcf_bytes = fetch_contacts_vcard(client, cancel_event=cancel_event)
        parsed_vcard = validate_vcard_export(
            vcf_bytes,
            allow_empty=(initdata_ok and len(init_contacts) == 0),
        )
        if initdata_ok and (init_contacts or not parsed_vcard):
            contacts = init_contacts
            source = "initdata"
        else:
            contacts = parsed_vcard
            source = "vcard_fallback"
            groups = []
        payload_obj = {
            "source": source,
            "contactCount": len(contacts),
            "groups": groups,
            "contacts": contacts,
        }
        json_bytes = json.dumps(payload_obj, ensure_ascii=False, indent=2).encode("utf-8")
        return vcf_bytes, json_bytes, contacts, source

    def has_prior_archive_evidence(
        self,
        task_id: str,
        ledger: AccountLedger,
        target_dir: str,
        kind: str,
    ) -> bool:
        choice = ledger.get_rebuild_decision(task_id, f"{kind}:json")
        if (choice and choice["action"] == "keep_both") or ledger.iter_synced_items(task_id):
            return True
        try:
            _, target_host = self._service.sandbox.normalize_logical_and_host_path(target_dir)
        except SecurityBoundaryError:
            return False
        if kind == "sms":
            csv_p = target_host / "sms_archive.csv"
            conv_d = target_host / "conversations"
            if csv_p.exists() or csv_p.is_symlink():
                return True
            try:
                if conv_d.is_dir() and any(conv_d.iterdir()):
                    return True
            except OSError:
                return True
        elif kind == "calllog":
            csv_p = target_host / "calllog_archive.csv"
            if csv_p.exists() or csv_p.is_symlink():
                return True
        return False

    def reuse_note_attachment(
        self,
        task: dict[str, Any],
        row: dict[str, Any],
        att: dict[str, str],
        att_logical_dir: str,
        *,
        default_filename: str,
        item_id: str,
        mtime_ms: int,
        cancel_event: threading.Event,
        path_allowed: Callable[[Path], bool],
    ) -> tuple[str, int | None, str | None] | None:
        """Return a reusable name and, if moved, the materialized size and digest."""
        old_logical, old_host = self.resolve_synced_item_paths(task, row)
        expected_size = int(row.get("sizeBytes") or 0)
        expected_sha1 = str(row.get("sha1") or "").strip().lower()
        digest = att["digest"]
        if digest and expected_sha1 != digest:
            return None
        if old_logical.rsplit("/", 1)[0] == att_logical_dir:
            st = os.lstat(old_host)
            if stat.S_ISREG(st.st_mode) and (expected_size <= 0 or st.st_size == expected_size):
                return str(row["fileName"]), None, None
            return None

        # Materialize a moved or case-renamed attachment only from verified bytes.
        with open_regular_read(
            old_host, unsafe_error=MiCloudError("STRUCTURED_TARGET_UNSAFE", "历史笔记附件不是普通文件", 409),
        ) as opened:
            if opened is None:
                return None
            stream, st = opened
            if expected_size > 0 and st.st_size != expected_size:
                return None
            src_bytes = stream.read()
        actual_sha1 = hashlib.sha1(src_bytes).hexdigest().lower()
        if (expected_sha1 and actual_sha1 != expected_sha1) or (digest and actual_sha1 != digest):
            return None

        name = str(row.get("fileName") or default_filename)
        logical = f"{att_logical_dir}/{name}"
        _, host = self._service.sandbox.normalize_logical_and_host_path(logical)
        if not path_allowed(host):
            return None
        try:
            same_file = host.exists() and not host.is_symlink() and os.path.samefile(old_host, host)
        except OSError:
            same_file = False
        if same_file or self.structured_file_sha1(host) == actual_sha1:
            return name, len(src_bytes), actual_sha1
        if host.exists() or host.is_symlink():
            p = Path(name)
            name = f"{p.stem}_{hashlib.sha256(item_id.encode('utf-8')).hexdigest()[:8]}{p.suffix}"
            logical = f"{att_logical_dir}/{name}"
            if not path_allowed(host.with_name(name)):
                return None
        self._service._prepare_pending_root_for_write(task, logical)
        _, size, sha1 = atomic_write_bytes_file(
            self._service.sandbox, logical, src_bytes, cancel_event=cancel_event, overwrite=False, mtime_ms=mtime_ms,
        )
        return name, size, sha1

    def execute_note_sync(
        self,
        *,
        task: dict[str, Any],
        client: MiCloudClient,
        ledger: AccountLedger,
        micloud_keys: dict[int, str],
        cancel_event: threading.Event,
        stats: dict[str, int],
        rebuild_snapshot: bool = False,
        capture_links: Callable[..., None] | None = None,
        matched_attachment: Callable[..., Any] | None = None,
        allocate_attachment: Callable[[str, str, str], str] | None = None,
    ) -> tuple[str, str]:
        task_id = str(task["id"])
        target_dir = str(task["targetDir"]).rstrip("/")
        include_todo = bool(task.get("includeTodo", True))
        archive_history = bool(task.get("noteArchiveHistory", True))
        include_private = bool(task.get("includePrivateNotes", False))
        private_eff = str(task.get("privateEffectivePath") or "").rstrip("/") if include_private else ""
        if include_private and private_eff:
            self._service._task_store.validate_intra_task_private_root(
                task_type="note",
                target_dir=target_dir,
                private_effective_path=private_eff,
            )

        self._service._task_store.safe_cleanup_stale_staging(target_dir, private_eff, task=task)
        self._service._update_progress(phase="scanning", processed=0, totalItems=None, percent=None)

        reg_entries, folders = self._service._op("list_notes_and_folders", list_notes_and_folders)(client, cancel_event=cancel_event)
        priv_entries = self._service._op("list_private_notes", list_private_notes)(client, cancel_event=cancel_event) if (include_private and private_eff) else []

        # Deduplicate note IDs so a note appearing in both lists is processed once as private.
        work_items: list[tuple[dict[str, Any], bool]] = []
        seen_note_ids: set[str] = set()
        for entries, private_hint in ((priv_entries, True), (reg_entries, False)):
            for e in entries:
                nid = str(e.get("id") or "").strip()
                if nid and nid not in seen_note_ids:
                    seen_note_ids.add(nid)
                    work_items.append((e, private_hint))

        if rebuild_snapshot:
            # Pagination order is not part of the cloud snapshot. Allocate the
            # plain attachment name to the same note at preview and confirmation.
            work_items.sort(key=lambda item: str(item[0]["id"]))

        # Item 4 + Historical Private Root Isolation:
        # Reserve internal names, active private root, historical configured private roots,
        # and any existing ledger private-note directory sitting under target_dir.
        reserved_folder_keys = {
            drive_smb_name_key(DRIVE_HISTORY_DIR_NAME),
            drive_smb_name_key("todos"),
        }
        tgt_l, tgt_h = self._service._task_store.resolve_path_keys(target_dir)

        def _reserve_private_root_if_nested(priv_path: str) -> None:
            if not priv_path:
                return
            pl, ph = self._service._task_store.resolve_path_keys(priv_path)
            if tgt_l and len(pl) > len(tgt_l) and pl[: len(tgt_l)] == tgt_l:
                reserved_folder_keys.add(pl[len(tgt_l)])
            if tgt_h and len(ph) > len(tgt_h) and ph[: len(tgt_h)] == tgt_h:
                reserved_folder_keys.add(ph[len(tgt_h)])

        if include_private and private_eff:
            _reserve_private_root_if_nested(private_eff)
        for hist_root in task.get("historicalPrivateRoots") or []:
            _reserve_private_root_if_nested(str(hist_root or "").strip())
        # Resolve the ledger once for both historical private root reservations
        # and paired MD/JSON ownership. Keep all claims before choosing a stem.
        note_path_owners: dict[tuple[tuple[str, ...], str], set[str]] = collections.defaultdict(set)
        stem_candidates: list[tuple[str, tuple[str, ...], str, str]] = []
        existing_note_stems: dict[tuple[str, tuple[str, ...]], str] = {}
        for row in ledger.iter_synced_items(task_id):
            iid = str(row.get("itemId") or "")
            private_row = str(row.get("albumId") or "") == PRIVATE_NOTE_FOLDER_ID
            note_document = iid.startswith(("note_md:", "note_json:"))
            if not private_row and not note_document:
                continue
            try:
                row_logical, _ = self.resolve_synced_item_paths(task, row)
            except SecurityBoundaryError:
                continue
            parent_dir = row_logical.rsplit("/", 1)[0]
            if private_row:
                private_root = parent_dir
                if iid.startswith("note_att:") and parent_dir.endswith("/attachments"):
                    private_root = parent_dir.rsplit("/", 1)[0]
                _reserve_private_root_if_nested(private_root)
            if note_document:
                owner_nid = iid.split(":", 1)[1]
                parent_key = _smb_path_segments_key(parent_dir)
                name = Path(row_logical).name
                file_key = drive_smb_name_key(name)
                note_path_owners[(parent_key, file_key)].add(owner_nid)
                # A copied Markdown is a single output, not a rename of the whole MD/JSON pair.
                choice = ledger.get_rebuild_decision(task_id, iid)
                if choice and choice["actualPath"]:
                    name = Path(choice["relPath"]).name
                    file_key = drive_smb_name_key(name)
                    note_path_owners[(parent_key, file_key)].add(owner_nid)
                stem_candidates.append((owner_nid, parent_key, file_key, Path(name).stem))
        for owner_nid, parent_key, file_key, stem_candidate in stem_candidates:
            if stem_candidate and len(note_path_owners[(parent_key, file_key)]) == 1:
                existing_note_stems.setdefault((owner_nid, parent_key), stem_candidate)

        all_folder_ids = sorted(
            {str(fid).strip() for fid in folders.keys() if str(fid).strip() and str(fid).strip() != PRIVATE_NOTE_FOLDER_ID}
            | {
                str(e.get("folderId") or "0").strip() or "0"
                for e in reg_entries
                if str(e.get("folderId") or "0").strip() != PRIVATE_NOTE_FOLDER_ID
            }
        )
        raw_base_by_fid: dict[str, str] = {}
        base_key_counts: collections.Counter[str] = collections.Counter()
        for fid in all_folder_ids:
            fname_raw = folders.get(fid) or NOTE_DEFAULT_FOLDER_LABEL
            base_seg = sanitize_structured_name(
                fname_raw,
                fid,
                default_prefix="folder",
                max_chars=50,
                reserved_names=frozenset({DRIVE_HISTORY_DIR_NAME, "todos"}),
            )
            raw_base_by_fid[fid] = base_seg
            base_key_counts[drive_smb_name_key(base_seg)] += 1

        folder_dir_map: dict[str, str] = {}
        occupied_folder_keys: dict[str, str] = {}

        def _resolve_regular_folder_dir(fid: str) -> str:
            if fid in folder_dir_map:
                return folder_dir_map[fid]
            fname_raw = folders.get(fid) or NOTE_DEFAULT_FOLDER_LABEL
            base_seg = raw_base_by_fid.get(fid) or sanitize_structured_name(
                fname_raw,
                fid,
                default_prefix="folder",
                max_chars=50,
                reserved_names=frozenset({DRIVE_HISTORY_DIR_NAME, "todos"}),
            )
            bkey = drive_smb_name_key(base_seg)
            if (
                base_key_counts.get(bkey, 0) <= 1
                and bkey not in reserved_folder_keys
                and bkey not in occupied_folder_keys
            ):
                folder_dir_map[fid] = base_seg
                occupied_folder_keys[bkey] = fid
                return base_seg
            token = hashlib.sha256(fid.encode("utf-8")).hexdigest()[:8]
            counter = 0
            while True:
                suffix = f"_{token}" + (f"_{counter}" if counter > 0 else "")
                cand = sanitize_structured_name(
                    drive_disambiguated_segment(base_seg, suffix, is_folder=True),
                    fid,
                    default_prefix="folder",
                    max_chars=80,
                    reserved_names=frozenset({DRIVE_HISTORY_DIR_NAME, "todos"}),
                )
                ckey = drive_smb_name_key(cand)
                if ckey not in reserved_folder_keys and ckey not in occupied_folder_keys:
                    folder_dir_map[fid] = cand
                    occupied_folder_keys[ckey] = fid
                    return cand
                counter += 1

        for fid in all_folder_ids:
            _resolve_regular_folder_dir(fid)

        def _allocate_note_stem(dir_logical: str, nid: str, decrypted_note: dict[str, Any]) -> str:
            dir_key = _smb_path_segments_key(dir_logical)

            def _try_claim_pair(st: str) -> bool:
                keys = [(dir_key, drive_smb_name_key(f"{st}{ext}")) for ext in (".md", ".json")]
                # A legacy shared filename always has another owner and cannot be reused.
                if any(note_path_owners.get(key, set()) - {nid} for key in keys):
                    return False
                for key in keys:
                    note_path_owners[key].add(nid)
                return True

            reused = existing_note_stems.get((nid, dir_key))
            if reused and _try_claim_pair(reused):
                return reused
            preferred = build_note_stem(decrypted_note)
            if _try_claim_pair(preferred):
                return preferred
            for counter in range(0, 1000):
                cand = build_disambiguated_note_stem(decrypted_note, counter=counter)
                if _try_claim_pair(cand):
                    return cand
            raise MiCloudError("NOTE_NAME_CONFLICT", "笔记文件名冲突过多，已中止覆盖", 409)

        def _record_note_failure(
            nid: str, fid: str, private: bool, code: str, message: str, file_name: str | None = None,
        ) -> None:
            stats["failed"] += 1
            ledger.record_failed_item(
                task_id=task_id,
                item_id=f"note:{nid}",
                album_id=PRIVATE_NOTE_FOLDER_ID if private else fid,
                is_shared=False,
                file_name=file_name or f"note_{nid}",
                error_code=code,
                error_message=message,
                attempts=1,
                item_json=json.dumps({"id": nid, "isPrivate": private}, ensure_ascii=False),
            )

        total_items = len(work_items) + (1 if include_todo else 0)
        self._service._update_progress(
            phase="downloading",
            processed=0,
            totalItems=total_items,
            percent=_compute_progress_percent(0, total_items, allow_complete=(total_items == 0)),
        )

        processed = 0
        for summary_entry, hint_is_private in work_items:
            if cancel_event.is_set():
                raise TaskCancelledError("任务已停止")
            nid = str(summary_entry.get("id") or "").strip()
            if not nid:
                processed += 1
                continue
            try:
                detail = self._service._op("fetch_note_detail", fetch_note_detail)(client, nid)
            except ItemDeletedOnCloudError:
                if rebuild_snapshot:
                    raise MiCloudError("REBUILD_CHANGED", "云端条目在枚举期间已变更，请重新预检", 409)
                ledger.remove_failed_item(task_id, f"note:{nid}")
                stats["skipped"] += 1
                processed += 1
                continue
            except (TaskCancelledError, E2eeError):
                raise
            except MiCloudError as exc:
                if exc.code == "AUTH_EXPIRED":
                    raise
                _record_note_failure(nid, str(summary_entry.get("folderId") or "0"), hint_is_private, exc.code, str(exc))
                processed += 1
                continue

            try:
                decrypted = decrypt_note_entry(detail, micloud_keys)
            except E2eeError as exc:
                if exc.code == "E2EE_UNLOCK_REQUIRED":
                    raise
                _record_note_failure(nid, str(summary_entry.get("folderId") or "0"), hint_is_private, exc.code, str(exc))
                processed += 1
                continue

            # Item 3: Trust detail classification before publishing anywhere.
            detail_fid, detail_is_priv = _classify_note_folder(decrypted)
            if detail_is_priv is None:
                _record_note_failure(
                    nid, str(summary_entry.get("folderId") or "0"), hint_is_private,
                    "NOTE_CLASSIFICATION_UNKNOWN", "云端笔记详情缺少 folderId，无法确认普通或私密归属，已拒绝写入",
                )
                processed += 1
                continue

            is_private = bool(detail_is_priv)
            if is_private and (not include_private or not private_eff):
                # Reclassified as private while private notes are disabled: skip without
                # writing to regular directory or deleting historical regular backups.
                stats["skipped"] += 1
                processed += 1
                continue

            fid = detail_fid
            if is_private:
                folder_name = "私密笔记"
                base_logical_dir = private_eff
                root_for_history = private_eff
                rel_prefix = ""
            else:
                folder_name = folders.get(fid) or NOTE_DEFAULT_FOLDER_LABEL
                safe_folder = _resolve_regular_folder_dir(fid)
                base_logical_dir = f"{target_dir}/{safe_folder}"
                root_for_history = target_dir
                rel_prefix = safe_folder

            try:
                stem = _allocate_note_stem(base_logical_dir, nid, decrypted)
            except MiCloudError as exc:
                _record_note_failure(nid, fid, is_private, exc.code, str(exc))
                processed += 1
                continue

            self._service._prepare_pending_root_for_write(task, base_logical_dir, consume=False)
            mtime_ms = _safe_date_taken_ms(decrypted.get("modifyDate") or decrypted.get("createDate"))
            self._service._update_progress(
                phase="downloading",
                currentFile=f"{stem}.md",
                processed=processed,
                totalItems=total_items,
                percent=_compute_progress_percent(processed, total_items, allow_complete=False),
            )

            attachment_failed = False
            attachments = extract_note_attachments(decrypted)
            att_rel_map: dict[str, str] = {}
            original_attachment_links: dict[str, str] = {}
            if attachments:
                att_logical_dir = f"{base_logical_dir}/attachments"
                _, att_host_dir = self._service.sandbox.normalize_logical_and_host_path(att_logical_dir)

                def _ensure_att_dir(pl: str = att_logical_dir) -> Path:
                    self._service._prepare_pending_root_for_write(task, pl)
                    _, resolved = self._service.sandbox.ensure_host_dir(pl, validate_new_segments=False)
                    return resolved

                for att in attachments:
                    att_id = att["fileId"]
                    ext = infer_attachment_extension(att["mimeType"], ".bin")
                    att_fname = f"{sanitize_id_segment(att_id, default='att')}{ext}"
                    att_item_id = f"note_att:{nid}:{att_id}"
                    choice = ledger.get_rebuild_decision(task_id, att_item_id)
                    att_parent = att_logical_dir if is_private else f"{rel_prefix}/attachments"
                    if choice:
                        original_attachment_links[att_id] = "attachments/" + choice["relPath"].rsplit("/", 1)[-1]
                    if self.skip_retained(ledger, task_id, att_item_id, PRIVATE_NOTE_FOLDER_ID if is_private else fid,
                                           choice, att.get("digest"), stats):
                        # Do not link a foreign or outdated local binary as verified evidence of a note.
                        continue
                    if choice:
                        saved_parent, _, att_fname = choice["actualPath"].rpartition("/")
                    existing_att = ledger.get_synced_item(task_id, att_item_id)
                    if allocate_attachment is not None:
                        att_fname = allocate_attachment(att_logical_dir, att_item_id, att_fname)
                    elif existing_att and not choice:
                        # If a claimed copy goes missing, redownload to that same
                        # leaf, not a sibling note's canonical attachment.
                        parent, _, leaf = existing_att["relPath"].rpartition("/")
                        if parent == att_parent:
                            att_fname = leaf
                    def attachment_allowed(path, parent=att_parent, iid=att_item_id):
                        return not ledger.is_rebuild_path_retained(task_id, f"{parent}/{path.name}", item_id=iid)

                    try:
                        if choice and saved_parent != att_parent:
                            raise MiCloudError("REBUILD_COPY_MOVED", "笔记目录已变化，原位重建副本未被覆盖。", 409)
                        att_path = f"{att_parent}/{att_fname}"
                        protect = choice or (task.get("rebuildCommittedTask") and existing_att and existing_att["relPath"] == att_path)
                        copy_output = self.attachment_copy_output(att_path if protect else None, existing_att,
                                                                   att_host_dir / att_fname, cancel_event)
                        if (existing_att is not None and (not choice or existing_att["relPath"] == choice["actualPath"])
                                and not ledger.is_rebuild_path_retained(task_id, str(existing_att["relPath"]), item_id=att_item_id)):
                            try:
                                reused = self.reuse_note_attachment(
                                    task, existing_att, att, att_logical_dir,
                                    default_filename=att_fname, item_id=att_item_id,
                                    mtime_ms=mtime_ms, cancel_event=cancel_event, path_allowed=attachment_allowed,
                                )
                                if reused is not None:
                                    written_name, written_size, written_sha1 = reused
                                    if written_size is not None:
                                        stored_rel = (
                                            f"{att_logical_dir}/{written_name}"
                                            if is_private else f"{rel_prefix}/attachments/{written_name}"
                                        )
                                        ledger.record_synced_item(
                                            task_id=task_id,
                                            item_id=att_item_id,
                                            album_id=PRIVATE_NOTE_FOLDER_ID if is_private else fid,
                                            is_shared=False,
                                            file_name=written_name,
                                            rel_path=stored_rel,
                                            size_bytes=written_size,
                                            sha1=str(written_sha1),
                                            disk_sha1=str(written_sha1),
                                            media_type="attachment",
                                            mime_type=att["mimeType"],
                                            date_taken_ms=mtime_ms,
                                        )
                                    att_rel_map[att_id] = f"attachments/{written_name}"
                                    ledger.remove_failed_item(task_id, att_item_id)
                                    stats["skipped"] += 1
                                    continue
                            except (SecurityBoundaryError, MiCloudError, OSError):
                                pass
                        dl_res = (matched_attachment(att, att_logical_dir, att_fname, _ensure_att_dir)
                                  if matched_attachment else None)
                        if dl_res is None:
                            dl_res = download_note_attachment(
                                client,
                                file_id=att_id,
                                mime_type=att["mimeType"],
                                digest=att["digest"],
                                micloud_keys=micloud_keys,
                                sandbox=self._service.sandbox,
                                dest_dir=att_host_dir,
                                dest_logical_dir=att_logical_dir,
                                final_filename=att_fname,
                                path_allowed=attachment_allowed,
                                **copy_output,
                                ensure_dest_dir=_ensure_att_dir,
                                speed_limit_kbps=int(task.get("speedLimitKBps") or 0),
                                cancel_event=cancel_event,
                            )
                        actual_att_name = str(dl_res.get("fileName") or att_fname)
                        att_rel_map[att_id] = f"attachments/{actual_att_name}"
                        stored_att_rel = (
                            f"{att_logical_dir}/{actual_att_name}"
                            if is_private
                            else f"{rel_prefix}/attachments/{actual_att_name}"
                        )
                        ledger.record_synced_item(
                            task_id=task_id,
                            item_id=att_item_id,
                            album_id=PRIVATE_NOTE_FOLDER_ID if is_private else fid,
                            is_shared=False,
                            file_name=actual_att_name,
                            rel_path=stored_att_rel,
                            size_bytes=int(dl_res.get("fileSize", dl_res["bytes"])),
                            sha1=str(dl_res["sha1"]),
                            disk_sha1=str(dl_res.get("diskSha1") or dl_res["sha1"]),
                            media_type="attachment",
                            mime_type=att["mimeType"],
                            date_taken_ms=mtime_ms,
                        )
                        ledger.remove_failed_item(task_id, att_item_id)
                        if dl_res["status"] == "downloaded":
                            stats["downloaded"] += 1
                            stats["bytes"] += int(dl_res["bytes"])
                        else:
                            stats["skipped"] += 1
                    except ItemDeletedOnCloudError:
                        if rebuild_snapshot:
                            raise MiCloudError("REBUILD_CHANGED", "云端条目在枚举期间已变更，请重新预检", 409)
                        ledger.remove_failed_item(task_id, att_item_id)
                        stats["skipped"] += 1
                    except (TaskCancelledError, E2eeError):
                        raise
                    except MiCloudError as exc:
                        if exc.code == "AUTH_EXPIRED":
                            raise
                        attachment_failed = True
                        stats["failed"] += 1
                        ledger.record_failed_item(
                            task_id=task_id,
                            item_id=att_item_id,
                            album_id=PRIVATE_NOTE_FOLDER_ID if is_private else fid,
                            is_shared=False,
                            file_name=att_fname,
                            error_code=exc.code,
                            error_message=str(exc),
                            attempts=1,
                            item_json=json.dumps({"noteId": nid, "fileId": att_id, "isPrivate": is_private}, ensure_ascii=False),
                        )

            if capture_links is not None and att_rel_map:
                capture_links(nid, folder_name, is_private, att_rel_map)
            # The document may remain pinned in its old folder after the cloud note moves.
            md_iid = f"note_md:{nid}"
            md_choice = ledger.get_rebuild_decision(task_id, md_iid)
            if md_choice and md_choice["action"] == "keep_both":
                pinned = md_choice["actualPath"]
                if pinned.startswith("/") == is_private and (not is_private or _is_strict_subpath(pinned, private_eff)):
                    folder = posixpath.dirname(pinned)
                    current = base_logical_dir if is_private else rel_prefix
                    if folder != current:
                        for key, link in att_rel_map.items():
                            original_attachment_links.setdefault(key, link)
                        att_rel_map = {key: posixpath.relpath(f"{current}/{link}", folder or ".")
                                       for key, link in att_rel_map.items()}
            md_bytes, source_md_sha1 = render_note_markdown_with_source(
                decrypted, folder_name, att_rel_map, original_attachment_links, is_private=is_private)
            json_bytes = json.dumps(decrypted, ensure_ascii=False, indent=2).encode("utf-8")
            document_dir = base_logical_dir if is_private else rel_prefix

            # Final defense-in-depth check that neither path belongs to another note ID.
            dir_key_check = _smb_path_segments_key(base_logical_dir)
            for ext_chk in (".md", ".json"):
                other_owners = note_path_owners.get((dir_key_check, drive_smb_name_key(f"{stem}{ext_chk}")), set()) - {nid}
                if other_owners:
                    raise MiCloudError("NOTE_NAME_CONFLICT", "笔记目标路径已被其他笔记占用，已中止覆盖", 409)

            self._service._prepare_pending_root_for_write(task, base_logical_dir)
            try:
                for ext, data, mime in (("md", md_bytes, "text/markdown"), ("json", json_bytes, "application/json")):
                    if ext == "md" and attachment_failed:
                        # The last complete Markdown remains authoritative until all its links can be published.
                        ledger.record_failed_item(task_id=task_id, item_id=md_iid,
                            album_id=PRIVATE_NOTE_FOLDER_ID if is_private else fid, is_shared=False,
                            file_name=f"{stem}.md", error_code="NOTE_LINKS_PENDING",
                            error_message="附件未就绪，已保留原笔记正文；修复附件或重新同步后更新。", attempts=0, item_json="{}")
                        continue
                    self._service._write_versioned_structured_file(
                        task_id=task_id, ledger=ledger, item_id=f"note_{ext}:{nid}",
                        album_id=PRIVATE_NOTE_FOLDER_ID if is_private else fid,
                        root_logical=root_for_history, rel_path=f"{document_dir}/{stem}.{ext}",
                        is_absolute_rel=is_private, file_name=f"{stem}.{ext}", data=data,
                        source_sha1=source_md_sha1 if ext == "md" else None,
                        media_type="document", mime_type=mime, mtime_ms=mtime_ms,
                        archive_history=archive_history, cancel_event=cancel_event, stats=stats,
                    )
                ledger.remove_failed_item(task_id, f"note:{nid}")
            except TaskCancelledError:
                raise
            except (MiCloudError, SecurityBoundaryError, OSError) as exc:
                if isinstance(exc, MiCloudError) and exc.code == "AUTH_EXPIRED":
                    raise
                _record_note_failure(nid, fid, is_private, getattr(exc, "code", "NOTE_WRITE_FAILED"), str(exc), f"{stem}.md")
            processed += 1

        if include_todo:
            if cancel_event.is_set():
                raise TaskCancelledError("任务已停止")
            self._service._update_progress(
                phase="downloading",
                currentFile="todos.md",
                processed=processed,
                totalItems=total_items,
                percent=_compute_progress_percent(processed, total_items, allow_complete=False),
            )
            todos = self._service._op("list_todos", list_todos)(client, micloud_keys, cancel_event=cancel_event)
            todo_json = json.dumps({"count": len(todos), "todos": todos}, ensure_ascii=False, indent=2).encode("utf-8")
            todo_md = render_todos_markdown(todos).encode("utf-8")
            self._service._prepare_pending_root_for_write(task, f"{target_dir}/todos")
            try:
                for ext, data, mime in (("json", todo_json, "application/json"), ("md", todo_md, "text/markdown")):
                    self._service._write_versioned_structured_file(
                        task_id=task_id, ledger=ledger, item_id=f"todo:{ext}", album_id="todo",
                        root_logical=target_dir, rel_path=f"todos/todos.{ext}", is_absolute_rel=False,
                        file_name=f"todos.{ext}", data=data, media_type="document", mime_type=mime,
                        mtime_ms=0, archive_history=archive_history, cancel_event=cancel_event, stats=stats,
                    )
            except TaskCancelledError:
                raise
            except (MiCloudError, SecurityBoundaryError, OSError) as exc:
                if isinstance(exc, MiCloudError) and exc.code == "AUTH_EXPIRED":
                    raise
                stats["failed"] += 1
                ledger.record_failed_item(
                    task_id=task_id,
                    item_id="todo:json",
                    album_id="todo",
                    is_shared=False,
                    file_name="todos.json",
                    error_code=getattr(exc, "code", "TODO_WRITE_FAILED"),
                    error_message=str(exc),
                    attempts=1,
                    item_json=json.dumps({"id": "todo"}, ensure_ascii=False),
                )

        return format_run_summary(stats, done_verb="更新")

    def execute_contact_sync(
        self,
        *,
        task: dict[str, Any],
        client: MiCloudClient,
        ledger: AccountLedger,
        cancel_event: threading.Event,
        stats: dict[str, int],
        rebuild_snapshot: bool = False,
    ) -> tuple[str, str]:
        task_id = str(task["id"])
        target_dir = str(task["targetDir"]).rstrip("/")
        retention = max(0, int(task.get("contactSnapshotRetention") or 0))
        self._service._task_store.safe_cleanup_stale_staging(target_dir, "", task=task)
        self._service._update_progress(phase="scanning", processed=0, totalItems=None, percent=None)

        vcf_bytes, json_bytes, contacts, source = self.fetch_validated_contact_bundle(client, cancel_event)
        if rebuild_snapshot and source != "initdata":
            raise MiCloudError("PAGINATION_INCOMPLETE", "通讯录完整列表暂不可用，仅有 vCard 不能确认分组和头像", 409)
        self._service._prepare_pending_root_for_write(task, target_dir)

        vcf_changed = self._service._write_versioned_structured_file(
            task_id=task_id,
            ledger=ledger,
            item_id="contact:vcf",
            album_id="contact",
            root_logical=target_dir,
            rel_path="contacts_latest.vcf",
            is_absolute_rel=False,
            file_name="contacts_latest.vcf",
            data=vcf_bytes,
            media_type="document",
            mime_type="text/vcard",
            mtime_ms=0,
            archive_history=False,
            cancel_event=cancel_event,
            stats=stats,
        )
        json_changed = self._service._write_versioned_structured_file(
            task_id=task_id,
            ledger=ledger,
            item_id="contact:json",
            album_id="contact",
            root_logical=target_dir,
            rel_path="contacts_latest.json",
            is_absolute_rel=False,
            file_name="contacts_latest.json",
            data=json_bytes,
            media_type="document",
            mime_type="application/json",
            mtime_ms=0,
            archive_history=False,
            cancel_event=cancel_event,
            stats=stats,
        )

        # Item 10: Only complete valid (vcf + json) pairs count as recoverable snapshots.
        snap_dir_logical = f"{target_dir}/snapshots"
        _, snap_dir_host = self._service.sandbox.normalize_logical_and_host_path(snap_dir_logical)
        def preserve_snapshot(path):
            return ledger.is_rebuild_path_retained(task_id, f"snapshots/{path.name}")
        complete_groups, incomplete_groups = inspect_contact_snapshots(snap_dir_host, exclude=preserve_snapshot)
        vcf_sha1 = hashlib.sha1(vcf_bytes).hexdigest().lower()
        json_sha1 = hashlib.sha1(json_bytes).hexdigest().lower()
        latest_complete_matches = (
            bool(complete_groups)
            and self.structured_file_sha1(complete_groups[-1][1]) == vcf_sha1
            and self.structured_file_sha1(complete_groups[-1][2]) == json_sha1
        )
        latest_complete_key = complete_groups[-1][0] if complete_groups else None
        completed_orphan = False
        if incomplete_groups:
            for (ts_part, seq_part), pair in reversed(incomplete_groups):
                orphan_key = (ts_part, seq_part)
                # Never revive an orphan older than the latest complete valid snapshot,
                # or retention pruning could immediately discard the newly created current pair.
                if latest_complete_key is not None and orphan_key < latest_complete_key:
                    continue
                stem_cand = f"contacts_{ts_part}" if seq_part == 0 else f"contacts_{ts_part}_{seq_part}"
                vcf_p = pair.get("vcf")
                json_p = pair.get("json")
                if vcf_p is not None and json_p is None and self.structured_file_sha1(vcf_p) == vcf_sha1:
                    atomic_write_bytes_file(
                        self._service.sandbox,
                        f"{snap_dir_logical}/{stem_cand}.json",
                        json_bytes,
                        cancel_event=cancel_event,
                        overwrite=False,
                    )
                    completed_orphan = True
                    break
                if json_p is not None and vcf_p is None and self.structured_file_sha1(json_p) == json_sha1:
                    atomic_write_bytes_file(
                        self._service.sandbox,
                        f"{snap_dir_logical}/{stem_cand}.vcf",
                        vcf_bytes,
                        cancel_event=cancel_event,
                        overwrite=False,
                    )
                    completed_orphan = True
                    break
        if not rebuild_snapshot and (vcf_changed or json_changed or not latest_complete_matches) and not completed_orphan:
            ts_str = datetime.fromtimestamp(_now_ts()).astimezone().strftime("%Y%m%d_%H%M%S")
            if latest_complete_key is not None and (ts_str, 0) <= latest_complete_key:
                ts_str = latest_complete_key[0]
                counter = latest_complete_key[1] + 1
                snap_stem = f"contacts_{ts_str}_{counter}"
            else:
                snap_stem = f"contacts_{ts_str}"
                counter = 1
            while (snap_dir_host / f"{snap_stem}.vcf").exists() or (snap_dir_host / f"{snap_stem}.json").exists():
                snap_stem = f"contacts_{ts_str}_{counter}"
                counter += 1
            atomic_write_bytes_file(
                self._service.sandbox,
                f"{snap_dir_logical}/{snap_stem}.vcf",
                vcf_bytes,
                cancel_event=cancel_event,
                overwrite=False,
            )
            atomic_write_bytes_file(
                self._service.sandbox,
                f"{snap_dir_logical}/{snap_stem}.json",
                json_bytes,
                cancel_event=cancel_event,
                overwrite=False,
            )
        if retention > 0:
            after_complete, _ = inspect_contact_snapshots(snap_dir_host, exclude=preserve_snapshot)
            if (
                after_complete
                and self.structured_file_sha1(after_complete[-1][1]) == vcf_sha1
                and self.structured_file_sha1(after_complete[-1][2]) == json_sha1
            ):
                prune_contact_snapshots(snap_dir_host, retention, preserve=preserve_snapshot)

        # Item 14: Collision-free avatar filenames derived from full fileId SHA-256.
        avatars = extract_contact_avatars(contacts)
        if avatars:
            avatar_logical_dir = f"{target_dir}/avatars"
            existing_av_by_fid: dict[str, dict[str, Any]] = {}
            occupied_av_names: dict[str, set[str]] = collections.defaultdict(set)
            for r in ledger.iter_synced_items(task_id):
                iid = str(r.get("itemId") or "")
                if not iid.startswith("contact_avatar:"):
                    continue
                rfid = iid.split(":", 1)[1]
                existing_av_by_fid[rfid] = r
                rfname = str(r.get("fileName") or "").strip()
                if rfname:
                    occupied_av_names[drive_smb_name_key(rfname)].add(rfid)
            for idx, av in enumerate(avatars):
                if cancel_event.is_set():
                    raise TaskCancelledError("任务已停止")
                cid = av["contactId"]
                fid = av["fileId"]
                av_choice = ledger.get_rebuild_decision(task_id, f"contact_avatar:{fid}")
                if self.skip_retained(ledger, task_id, f"contact_avatar:{fid}", "contact", av_choice, "", stats):
                    continue
                prev_av = existing_av_by_fid.get(fid)
                prev_name = str(prev_av.get("fileName") or "").strip() if prev_av else ""
                if prev_name and not (occupied_av_names.get(drive_smb_name_key(prev_name), set()) - {fid}):
                    stem = Path(prev_name).stem
                else:
                    fid_hash = hashlib.sha256(fid.encode("utf-8")).hexdigest()[:12]
                    stem = f"{sanitize_id_segment(cid, default='c', max_len=32)}_{fid_hash}"
                self._service._update_progress(
                    phase="downloading",
                    currentFile=f"avatars/{stem}",
                    processed=idx,
                    totalItems=len(avatars),
                    percent=_compute_progress_percent(idx, len(avatars), allow_complete=False),
                )
                try:
                    managed_avatar = av_choice["actualPath"] if av_choice else (
                        prev_av["relPath"] if task.get("rebuildCommittedTask") and prev_name
                        and prev_av["relPath"] == f"avatars/{prev_name}" else None)
                    dl_res = download_contact_avatar(
                        client,
                        file_id=fid,
                        sandbox=self._service.sandbox,
                        dest_logical_dir=avatar_logical_dir,
                        stem=stem,
                        cancel_event=cancel_event,
                        path_allowed=lambda p, f=fid: not ledger.is_rebuild_path_retained(task_id, f"avatars/{p.name}", item_id="contact_avatar:" + f)
                            and not (occupied_av_names.get(drive_smb_name_key(p.name), set()) - {f}),
                        managed_disk_sha1=prev_av["diskSha1"] if managed_avatar and prev_av else None,
                        **(self.attachment_copy_output(managed_avatar, prev_av, self._service.sandbox.normalize_logical_and_host_path(
                            f"{target_dir}/{managed_avatar}")[1], cancel_event) if managed_avatar else {}),
                    )
                    actual_name = str(dl_res["fileName"])
                    occupied_av_names[drive_smb_name_key(actual_name)].add(fid)
                    av_item_id = f"contact_avatar:{fid}"
                    ledger.record_synced_item(
                        task_id=task_id,
                        item_id=av_item_id,
                        album_id="contact",
                        is_shared=False,
                        file_name=actual_name,
                        rel_path=f"avatars/{actual_name}",
                        size_bytes=int(dl_res["fileSize"]),
                        sha1=str(dl_res["sha1"]),
                        disk_sha1=str(dl_res["diskSha1"]),
                        media_type="image",
                        mime_type="",
                        date_taken_ms=0,
                    )
                    ledger.remove_failed_item(task_id, av_item_id)
                    if dl_res["status"] == "downloaded":
                        stats["downloaded"] += 1
                        stats["bytes"] += int(dl_res["bytes"])
                    else:
                        stats["skipped"] += 1
                except ItemDeletedOnCloudError:
                    if rebuild_snapshot:
                        raise MiCloudError("REBUILD_CHANGED", "云端条目在枚举期间已变更，请重新预检", 409)
                    ledger.remove_failed_item(task_id, f"contact_avatar:{fid}")
                    stats["skipped"] += 1
                except TaskCancelledError:
                    raise
                except MiCloudError as exc:
                    if exc.code == "AUTH_EXPIRED":
                        raise
                    stats["failed"] += 1
                    ledger.record_failed_item(
                        task_id=task_id,
                        item_id=f"contact_avatar:{fid}",
                        album_id="contact",
                        is_shared=False,
                        file_name=stem,
                        error_code=exc.code,
                        error_message=str(exc),
                        attempts=1,
                        item_json=json.dumps({"contactId": cid, "fileId": fid}, ensure_ascii=False),
                    )

        if stats["failed"] > 0:
            return "partial", f"通讯录备份完成（部分文件未更新）：共 {len(contacts)} 位联系人，更新 {stats['downloaded']}，失败 {stats['failed']}"
        return "succeeded", f"通讯录备份完成：共 {len(contacts)} 位联系人，更新 {stats['downloaded']}，跳过 {stats['skipped']}"

    def execute_sms_sync(
        self,
        *,
        task: dict[str, Any],
        client: MiCloudClient,
        ledger: AccountLedger,
        micloud_keys: dict[int, str],
        cancel_event: threading.Event,
        stats: dict[str, int],
        rebuild_snapshot: bool = False,
    ) -> tuple[str, str]:
        task_id = str(task["id"])
        target_dir = str(task["targetDir"]).rstrip("/")
        include_locked = bool(task.get("smsIncludeLocked", True))
        export_md = bool(task.get("smsExportMarkdown", True))
        export_csv = bool(task.get("smsExportCsv", True))
        lookup_contacts = bool(task.get("smsLookupContacts", True))

        self._service._task_store.safe_cleanup_stale_staging(target_dir, "", task=task)
        self._service._update_progress(phase="scanning", processed=0, totalItems=None, percent=None)

        master_rel = self._service._repair_verify.archive_rel_path(ledger, task_id, "sms")
        sms_json_logical = f"{target_dir}/{master_rel or 'sms_archive.json'}"
        self._service._prepare_pending_root_for_write(task, sms_json_logical, consume=False)
        existing_raw, archive_digest = self._service._repair_verify.read_archive_baseline(ledger, task_id, "sms", master_rel, sms_json_logical, sync_stats=stats)
        published_archive_matches = False
        if existing_raw is not None:
            existing_msgs = validate_existing_archive_payload(
                existing_raw,
                list_key="messages",
                logical_path=sms_json_logical,
            )
            # Published fingerprints describe the last written archive, not an older restored copy.
            row = ledger.get_synced_item(task_id, "sms:json") or {}
            published_archive_matches = archive_digest == (row.get("diskSha1") or row.get("sha1"))
        else:
            if not rebuild_snapshot and master_rel is not None and self.has_prior_archive_evidence(task_id, ledger, target_dir, "sms"):
                raise MiCloudError(
                    "STRUCTURED_ARCHIVE_MISSING",
                    "本地短信主归档 sms_archive.json 已缺失但仍存在历史备份记录或派生产物，已中止同步以防覆盖现有历史；"
                    "请先恢复主归档文件，或通过「完整性校验 → 补拉」显式重建",
                    409,
                )
            existing_msgs = []

        phone_map = (fetch_contact_phone_map(client, cancel_event=cancel_event, strict=rebuild_snapshot)
                     if lookup_contacts else {})
        threads = self._service._op("list_sms_threads", list_sms_threads)(
            client,
            cancel_event=cancel_event,
            retry_backoff_sec=self._service._retry_backoff_sec,
        )
        deduped_threads: list[tuple[str, str | None]] = []
        seen_tids: set[str] = set()
        current_fps: dict[str, str] = {}
        for th in threads:
            tid = str(th.get("threadId") or th.get("id") or "").strip()
            if not tid or tid in seen_tids:
                continue
            seen_tids.add(tid)
            fp = sms_thread_fingerprint(th)
            if fp is not None:
                current_fps[tid] = fp
            deduped_threads.append((tid, fp))

        cache_meta = ledger.get_sms_thread_cache_meta(task_id)
        published_skip_count = 0
        checkpoint_reuse_tids: list[str] = []
        to_fetch: list[tuple[str, str | None]] = []
        for tid, fp in deduped_threads:
            if fp is not None and tid in cache_meta:
                cached_fp, is_pub, has_msgs = cache_meta[tid]
                if cached_fp == fp and is_pub and published_archive_matches:
                    published_skip_count += 1
                    continue
                if cached_fp == fp and (not is_pub) and has_msgs:
                    checkpoint_reuse_tids.append(tid)
                    continue
            to_fetch.append((tid, fp))

        total_steps = len(deduped_threads) + (1 if include_locked else 0)
        completed_count = published_skip_count + len(checkpoint_reuse_tids)
        pending_ckpts: list[tuple[str, str, list[dict[str, Any]]]] = []
        workers = (
            4 if (isinstance(client, MiCloudClient) and getattr(client, "_http_pool", None) is not None) else 1
        )

        if to_fetch:
            self._service._update_progress(
                phase="downloading",
                currentFile=f"会话 {to_fetch[0][0][-6:]}",
                processed=completed_count,
                totalItems=max(1, total_steps),
                percent=_compute_progress_percent(completed_count, max(1, total_steps), allow_complete=False),
            )

        def _on_thread_done(tid: str, fp: str | None, msgs: list[dict[str, Any]]) -> None:
            nonlocal completed_count
            completed_count += 1
            if fp is not None:
                pending_ckpts.append((tid, fp, msgs))
                if len(pending_ckpts) >= 25:
                    ledger.save_sms_thread_checkpoints(task_id, pending_ckpts)
                    pending_ckpts.clear()
            self._service._update_progress(
                phase="downloading",
                currentFile=f"会话 {tid[-6:]}",
                processed=completed_count,
                totalItems=max(1, total_steps),
                percent=_compute_progress_percent(completed_count, max(1, total_steps), allow_complete=False),
            )

        fetched_msgs: list[dict[str, Any]] = []
        try:
            if to_fetch:
                fetched_msgs = fetch_sms_threads_messages(
                    client,
                    to_fetch,
                    micloud_keys,
                    cancel_event=cancel_event,
                    max_workers=workers,
                    retry_backoff_sec=self._service._retry_backoff_sec,
                    on_thread_done=_on_thread_done,
                )
        finally:
            if pending_ckpts:
                try:
                    ledger.save_sms_thread_checkpoints(task_id, pending_ckpts)
                except sqlite3.Error as exc:
                    self._service._log(logging.WARNING, "sms_checkpoint_save_error", task_id=task_id, exc_type=type(exc).__name__)
                pending_ckpts.clear()

        incoming: list[dict[str, Any]] = []
        if checkpoint_reuse_tids:
            try:
                incoming.extend(ledger.load_sms_thread_checkpoint_messages(task_id, checkpoint_reuse_tids))
            except ValueError as exc:
                raise MiCloudError(
                    "SMS_CHECKPOINT_INVALID",
                    "本地短信续传检查点损坏，已停止同步并保留原归档与检查点；"
                    "请先完整备份任务目录与账本，再联系维护者排查或另选空目录重建任务",
                    409,
                ) from exc
        incoming.extend(fetched_msgs)

        if include_locked:
            incoming.extend(
                list_locked_sms(
                    client,
                    micloud_keys,
                    cancel_event=cancel_event,
                    retry_backoff_sec=self._service._retry_backoff_sec,
                )
            )

        merged = merge_sms_records(existing_msgs, incoming, phone_map)
        json_bytes = json.dumps(
            {"count": len(merged), "messages": merged},
            ensure_ascii=False,
            indent=2,
        ).encode("utf-8")
        assert_structured_json_within_limit(json_bytes, sms_json_logical)
        self._service._prepare_pending_root_for_write(task, sms_json_logical)

        master_written = self._service._write_versioned_structured_file(
            task_id=task_id,
            ledger=ledger,
            item_id="sms:json",
            album_id="sms",
            root_logical=target_dir,
            rel_path="sms_archive.json",
            is_absolute_rel=False,
            file_name="sms_archive.json",
            data=json_bytes,
            media_type="document",
            mime_type="application/json",
            mtime_ms=0,
            archive_history=False,
            cancel_event=cancel_event,
            stats=stats,
        )
        if master_written is None:
            return ("failed" if stats["failed"] else "succeeded"), "短信主归档已保留，未更新派生文件。"
        ledger.mark_sms_threads_published(task_id, current_fps)
        if export_csv:
            csv_bytes = render_sms_csv(merged, phone_map)
            self._service._write_versioned_structured_file(
                task_id=task_id,
                ledger=ledger,
                item_id="sms:csv",
                album_id="sms",
                root_logical=target_dir,
                rel_path="sms_archive.csv",
                is_absolute_rel=False,
                file_name="sms_archive.csv",
                data=csv_bytes,
                media_type="document",
                mime_type="text/csv",
                mtime_ms=0,
                archive_history=False,
                cancel_event=cancel_event,
                stats=stats,
            )
        if export_md:
            conv_owners: dict[str, set[str]] = collections.defaultdict(set)
            conv_rows: list[tuple[str, str]] = []
            # Files left on disk after forgetting a ledger row, saving a copy,
            # or an interrupted publish are still occupied. Their ownership
            # cannot be inferred from a newly generated conversation name.
            _, conv_dir = self._service.sandbox.normalize_logical_and_host_path(f"{target_dir}/conversations")
            disk_conv_names: dict[str, set[str]] = collections.defaultdict(set)
            try:
                with os.scandir(conv_dir) as entries:
                    for ent in entries:
                        disk_conv_names[drive_smb_name_key(ent.name)].add(ent.name)
            except FileNotFoundError:
                pass
            reserved_conv_keys = set(disk_conv_names)
            for r in ledger.iter_synced_items(task_id):
                iid = str(r.get("itemId") or "")
                if not iid.startswith("sms_conv:"):
                    continue
                ck = iid.split(":", 1)[1]
                rfname = str(r.get("fileName") or "").strip()
                if not rfname:
                    continue
                rkey = drive_smb_name_key(rfname)
                reserved_conv_keys.add(rkey)
                conv_owners[rkey].add(ck)
                conv_rows.append((ck, rfname))
            existing_conv_files: dict[str, str] = {}
            for ck, rfname in conv_rows:
                rkey = drive_smb_name_key(rfname)
                # A case-/Unicode-equivalent but differently spelled on-disk
                # entry without proven ownership is not safe to overwrite.
                if len(conv_owners.get(rkey, set())) == 1 and not (disk_conv_names.get(rkey, set()) - {rfname}):
                    existing_conv_files.setdefault(ck, rfname)
            conv_entries = build_sms_conversation_markdowns(
                merged,
                phone_map,
                existing_filenames=existing_conv_files,
                reserved_smb_keys=reserved_conv_keys,
            )
            for conv_key, fname, md_text in conv_entries:
                self._service._write_versioned_structured_file(
                    task_id=task_id,
                    ledger=ledger,
                    item_id=f"sms_conv:{conv_key}",
                    album_id="sms",
                    root_logical=target_dir,
                    rel_path=f"conversations/{fname}",
                    is_absolute_rel=False,
                    file_name=fname,
                    data=md_text.encode("utf-8"),
                    media_type="document",
                    mime_type="text/markdown",
                    mtime_ms=0,
                    archive_history=False,
                    cancel_event=cancel_event,
                    stats=stats,
                )
        if stats["failed"]:
            return "partial", f"短信主归档已确认，{stats['failed']} 项导出未更新。"
        return "succeeded", f"短信备份完成：共归档 {len(merged)} 条短信（更新 {stats['downloaded']}，跳过 {stats['skipped']}）"

    def execute_calllog_sync(
        self,
        *,
        task: dict[str, Any],
        client: MiCloudClient,
        ledger: AccountLedger,
        micloud_keys: dict[int, str],
        cancel_event: threading.Event,
        stats: dict[str, int],
        rebuild_snapshot: bool = False,
    ) -> tuple[str, str]:
        task_id = str(task["id"])
        target_dir = str(task["targetDir"]).rstrip("/")
        export_csv = bool(task.get("calllogExportCsv", True))
        lookup_contacts = bool(task.get("calllogLookupContacts", True))

        self._service._task_store.safe_cleanup_stale_staging(target_dir, "", task=task)
        self._service._update_progress(phase="scanning", processed=0, totalItems=None, percent=None)

        phone_map = (fetch_contact_phone_map(client, cancel_event=cancel_event, strict=rebuild_snapshot)
                     if lookup_contacts else {})
        incoming = self._service._op("list_calllogs", list_calllogs)(client, micloud_keys, cancel_event=cancel_event)
        master_rel = self._service._repair_verify.archive_rel_path(ledger, task_id, "calllog")
        cl_json_logical = f"{target_dir}/{master_rel or 'calllog_archive.json'}"
        self._service._prepare_pending_root_for_write(task, cl_json_logical, consume=False)
        existing_raw, _ = self._service._repair_verify.read_archive_baseline(ledger, task_id, "calllog", master_rel, cl_json_logical, sync_stats=stats)
        if existing_raw is not None:
            existing_rows = validate_existing_archive_payload(
                existing_raw,
                list_key="records",
                logical_path=cl_json_logical,
            )
        else:
            if master_rel is not None and self.has_prior_archive_evidence(task_id, ledger, target_dir, "calllog"):
                raise MiCloudError(
                    "STRUCTURED_ARCHIVE_MISSING",
                    "本地通话记录主归档 calllog_archive.json 已缺失但仍存在历史备份记录或派生产物，已中止同步以防覆盖现有历史；"
                    "请先恢复主归档文件，或通过「完整性校验 → 补拉」显式重建",
                    409,
                )
            existing_rows = []
        merged = merge_calllog_records(existing_rows, incoming, phone_map)
        json_bytes = json.dumps(
            {"count": len(merged), "records": merged},
            ensure_ascii=False,
            indent=2,
        ).encode("utf-8")
        assert_structured_json_within_limit(json_bytes, cl_json_logical)
        self._service._prepare_pending_root_for_write(task, cl_json_logical)

        master_written = self._service._write_versioned_structured_file(
            task_id=task_id,
            ledger=ledger,
            item_id="calllog:json",
            album_id="calllog",
            root_logical=target_dir,
            rel_path="calllog_archive.json",
            is_absolute_rel=False,
            file_name="calllog_archive.json",
            data=json_bytes,
            media_type="document",
            mime_type="application/json",
            mtime_ms=0,
            archive_history=False,
            cancel_event=cancel_event,
            stats=stats,
        )
        if master_written is None:
            return ("failed" if stats["failed"] else "succeeded"), "通话记录主归档已保留，未更新派生文件。"
        if export_csv:
            csv_bytes = render_calllog_csv(merged, phone_map)
            self._service._write_versioned_structured_file(
                task_id=task_id,
                ledger=ledger,
                item_id="calllog:csv",
                album_id="calllog",
                root_logical=target_dir,
                rel_path="calllog_archive.csv",
                is_absolute_rel=False,
                file_name="calllog_archive.csv",
                data=csv_bytes,
                media_type="document",
                mime_type="text/csv",
                mtime_ms=0,
                archive_history=False,
                cancel_event=cancel_event,
                stats=stats,
            )
        if stats["failed"]:
            return "partial", f"通话记录主归档已确认，{stats['failed']} 项导出未更新。"
        return "succeeded", f"通话记录备份完成：共归档 {len(merged)} 条记录（更新 {stats['downloaded']}，跳过 {stats['skipped']}）"

    def execute_job(
        self,
        task_id: str,
        mode: str,
        trigger_type: str,
        cancel_event: threading.Event,
        *,
        extra: dict[str, Any] | None = None,
        task_snapshot: dict[str, Any] | None = None,
    ) -> str:
        with self._service._lock:
            task = copy.deepcopy(task_snapshot) if task_snapshot is not None else dict(self._service._tasks.get(task_id) or {})
            account_id = str(task.get("accountId") or "")
            task_name = str(task.get("name") or "")
            task_type = str(task.get("taskType") or "gallery")
            if not task or account_id not in self._service._accounts_meta:
                return "skipped"
        run_id = f"run_{uuid.uuid4().hex[:12]}"
        ledger = self._service._get_ledger(account_id)
        ledger.record_run_start(
            run_id=run_id,
            task_id=task_id,
            account_id=account_id,
            task_name=task_name,
            trigger_type=trigger_type,
        )
        stats = {"downloaded": 0, "skipped": 0, "failed": 0, "bytes": 0}
        status = "succeeded"
        message = ""
        rebuild_completed = False
        local_only_path = ""
        extra_data = dict(extra or {})

        try:
            self._service.sandbox.ensure_pool_ready()
            is_forget_only_repair = mode == "repair" and all(
                str(a.get("action") or "") == "forget" for a in (extra_data.get("actions") or [])
            )
            if mode != "verify" and not is_forget_only_repair:
                with self._service._lock:
                    priv_eff = (
                        str(task.get("privateEffectivePath") or "")
                        if (task.get("includePrivateAlbum") or task.get("includePrivateNotes"))
                        else ""
                    )
                    self._service._task_store.assert_no_cross_type_dir_conflict_locked(
                        task_id=task_id,
                        task_type=task_type,
                        target_dir=str(task.get("targetDir") or ""),
                        private_eff=priv_eff,
                    )
                # Single-root sync tasks can report an unaccepted non-empty destination
                # even when the remote listing has no files. Do not consume the flag here:
                # the actual write sites activate it later. For gallery/note tasks, which
                # can have two independent roots, only the destination actually used by
                # an item should be checked.
                if mode == "sync" and task_type not in ("gallery", "note"):
                    self._service._prepare_pending_root_for_write(
                        task, str(task.get("targetDir") or ""), consume=False
                    )
            if mode in ("rebuild_sync", "resolve_conflicts"):
                # The worker owns a snapshot of the persisted task. Revalidate
                # its roots before each provider write.
                check_ownership = self.make_rebuild_ownership_checker(task, cancel_event)

                if mode == "rebuild_sync":
                    status, message, completed, report_path = self._service.rebuild_provider.run(
                        task, ledger=ledger, cancel=cancel_event, check_ownership=check_ownership,
                        progress=self._service._update_progress, stats=stats, run_id=run_id,
                    )
                    if report_path:
                        ledger.set_run_local_only_report(run_id, report_path)
                        local_only_path = report_path
                    rebuild_completed = completed
                else:
                    status, message = self._service.rebuild_provider.resolve_conflicts(
                        task, ledger=ledger, cancel=cancel_event, check_ownership=check_ownership,
                        progress=self._service._update_progress, stats=stats, actions=extra_data.get("actions", []),
                    )
            elif mode == "verify":
                verify_mode = str(extra_data.get("verifyMode") or "quick")
                with self._service._lock:
                    acct_meta = self._service._accounts_meta.get(account_id) or {}
                    acct_expired = str(acct_meta.get("status") or "ok") == "auth_expired"
                status, message = self._service._run_verify_body(
                    task=task,
                    ledger=ledger,
                    verify_mode=verify_mode,
                    cancel_event=cancel_event,
                    stats=stats,
                    client_getter=lambda: self._service._get_client(account_id),
                    account_auth_expired=acct_expired,
                    on_auth_expired=lambda msg: self._service._mark_account_auth_expired(account_id, msg),
                )
            elif mode == "repair" and all(
                str(a.get("action") or "") == "forget" for a in (extra_data.get("actions") or [])
            ):
                actions = list(extra_data.get("actions") or [])
                status, message = self._service._run_repair_body(
                    task=task,
                    client=None,
                    ledger=ledger,
                    gallery_keys={},
                    album_names={},
                    actions=actions,
                    cancel_event=cancel_event,
                    stats=stats,
                )
            else:
                client = self._service._get_client(account_id)
                client.send_auto_renewal()
                if task_type == "recorder":
                    micloud_keys = self._service._micloud_key_map(account_id)
                    if mode == "repair":
                        actions = list(extra_data.get("actions") or [])
                        status, message = self._service._run_repair_body(
                            task=task,
                            client=client,
                            ledger=ledger,
                            gallery_keys=micloud_keys,
                            album_names={},
                            actions=actions,
                            cancel_event=cancel_event,
                            stats=stats,
                        )
                    elif mode == "retry_failed":
                        handled_incomplete = self.reclassify_incomplete_rebuild_items(task, ledger, cancel_event, stats)
                        raw_failed_rows = [
                            r for r in ledger.list_failed_items(task_id, include_payload=True, limit=500, include_conflicts=False)
                            if str(r["itemId"]) not in handled_incomplete
                        ]
                        eligible_rows: list[tuple[dict[str, Any], dict[str, Any] | None, bool]] = []
                        for row in raw_failed_rows:
                            if cancel_event.is_set():
                                raise TaskCancelledError("任务已停止")
                            if _is_preserved_rebuild_failure_row(row):
                                eligible_rows.append((row, None, True))
                                continue
                            parsed_item = _parse_failed_item_json(row.get("itemJson"))
                            if not _failed_item_in_scope(task, row, parsed_item=parsed_item):
                                ledger.remove_failed_item(task_id, str(row["itemId"]))
                                continue
                            eligible_rows.append((row, parsed_item, False))
                        total_items = len(eligible_rows) + len(handled_incomplete)
                        self._service._update_progress(
                            phase="downloading" if total_items > 0 else "preparing",
                            processed=len(handled_incomplete),
                            totalItems=total_items,
                            percent=0.0 if eligible_rows else 100.0,
                        )
                        for row, item, is_retained in eligible_rows:
                            if cancel_event.is_set():
                                raise TaskCancelledError("任务已停止")
                            if is_retained:
                                stats["failed"] += 1  # Do not turn a retained conflict into a successful empty retry.
                                continue
                            if item is None:
                                continue
                            self._service._process_single_recording(
                                task=task,
                                client=client,
                                ledger=ledger,
                                micloud_keys=micloud_keys,
                                item=item,
                                cancel_event=cancel_event,
                                stats=stats,
                                total_items=total_items,
                            )
                        status, message = format_run_summary(stats, mode="retry_failed")
                    else:
                        self._service._task_store.safe_cleanup_stale_staging(str(task.get("targetDir") or ""), "", task=task)
                        self._service._update_progress(
                            phase="scanning",
                            processed=0,
                            totalItems=None,
                            percent=None,
                        )
                        all_recordings, list_truncated = self._service._op("list_recordings_ex", list_recordings_ex)(client, cancel_event=cancel_event)
                        all_cloud_ids = {str(r.get("id") or "") for r in all_recordings if r.get("id")}
                        existing_rows = ledger.iter_synced_items(task_id)
                        if not list_truncated:
                            missing_on_cloud = [
                                str(r["itemId"]) for r in existing_rows if str(r["itemId"]) not in all_cloud_ids
                            ]
                            if missing_on_cloud:
                                ledger.mark_items_cloud_deleted(task_id, missing_on_cloud, deleted=True)
                        present_on_cloud = [
                            str(r["itemId"]) for r in existing_rows if str(r["itemId"]) in all_cloud_ids
                        ]
                        if present_on_cloud:
                            ledger.mark_items_cloud_deleted(task_id, present_on_cloud, deleted=False)
                        selected_cats = set(task.get("selectedCategories") or VALID_RECORDER_CATEGORIES)
                        eligible = [r for r in all_recordings if r.get("category") in selected_cats]
                        total_items = len(eligible)
                        self._service._update_progress(
                            phase="downloading" if total_items > 0 else "scanning",
                            processed=0,
                            totalItems=total_items,
                            percent=_compute_progress_percent(0, total_items, allow_complete=(total_items == 0)),
                        )
                        handled_incomplete = self.reclassify_incomplete_rebuild_items(task, ledger, cancel_event, stats)
                        for item in eligible:
                            if cancel_event.is_set():
                                raise TaskCancelledError("任务已停止")
                            if str(item.get("id") or "").strip() in handled_incomplete:
                                continue
                            self._service._process_single_recording(
                                task=task,
                                client=client,
                                ledger=ledger,
                                micloud_keys=micloud_keys,
                                item=item,
                                cancel_event=cancel_event,
                                stats=stats,
                                total_items=total_items,
                                allow_complete=True,
                            )
                        status, message = format_run_summary(stats, done_verb="新增")
                elif task_type == "drive":
                    micloud_keys = self._service._micloud_key_map(account_id)
                    if mode == "repair":
                        actions = list(extra_data.get("actions") or [])
                        status, message = self._service._run_repair_body(
                            task=task,
                            client=client,
                            ledger=ledger,
                            gallery_keys=micloud_keys,
                            album_names={},
                            actions=actions,
                            cancel_event=cancel_event,
                            stats=stats,
                        )
                    elif mode == "retry_failed":
                        old_rows = ledger.iter_synced_items(task_id)
                        shared_previous_paths = _shared_drive_paths(old_rows)
                        handled_incomplete = self.reclassify_incomplete_rebuild_items(task, ledger, cancel_event, stats)
                        raw_failed_rows = [
                            r for r in ledger.list_failed_items(task_id, include_payload=True, limit=500, include_conflicts=False)
                            if str(r["itemId"]) not in handled_incomplete
                        ]
                        all_nodes = ledger.list_drive_nodes(task_id)
                        folder_map = {str(n["id"]): n for n in all_nodes if n.get("type") == "folder"}
                        node_map = {str(n["id"]): n for n in all_nodes}
                        segment_map = _drive_segment_map(ledger, task_id, all_nodes, old_rows) if all_nodes else {}
                        path_claims = _DrivePathClaims(ledger, task_id, old_rows)
                        eligible_rows: list[tuple[dict[str, Any], dict[str, Any] | None, tuple[str, ...] | None, str, bool]] = []
                        for row in raw_failed_rows:
                            if cancel_event.is_set():
                                raise TaskCancelledError("任务已停止")
                            item = node_map.get(str(row["itemId"]))
                            if _is_preserved_rebuild_failure_row(row, drive_item_missing=(item is None)):
                                eligible_rows.append((row, item, None, "", True))
                                continue
                            if item is None:
                                eligible_rows.append((row, None, None, "", False))
                                continue
                            rel_segs, top_fid = resolve_drive_tree_rel_path(item, folder_map, segment_map)
                            if rel_segs and not _failed_item_in_scope(task, row, drive_top_folder_id=top_fid):
                                ledger.remove_failed_item(task_id, str(row["itemId"]))
                                continue
                            eligible_rows.append((row, item, rel_segs, top_fid, False))
                        total_items = len(eligible_rows) + len(handled_incomplete)
                        self._service._update_progress(
                            phase="downloading" if total_items > 0 else "preparing",
                            processed=len(handled_incomplete),
                            totalItems=total_items,
                            percent=0.0 if eligible_rows else 100.0,
                        )
                        for row, item, rel_segs, top_fid, is_retained in eligible_rows:
                            if cancel_event.is_set():
                                raise TaskCancelledError("任务已停止")
                            if is_retained:
                                stats["failed"] += 1  # Keep unresolved conflicts; retry known copies via normal checks.
                                continue
                            if item is None:
                                stats["skipped"] += 1
                                continue
                            if not rel_segs:
                                if drive_node_definitely_unavailable(item, node_map):
                                    ledger.remove_failed_item(task_id, str(row["itemId"]))
                                stats["skipped"] += 1
                                continue
                            self._service._process_single_drive_file(
                                task=task,
                                client=client,
                                ledger=ledger,
                                micloud_keys=micloud_keys,
                                item=item,
                                rel_segs=rel_segs,
                                top_folder_id=top_fid,
                                cancel_event=cancel_event,
                                stats=stats,
                                total_items=total_items,
                                shared_previous_paths=shared_previous_paths,
                                path_claims=path_claims,
                                folder_ids=folder_map.keys(),
                            )
                        status, message = format_run_summary(stats, mode="retry_failed")
                    else:
                        self._service._task_store.safe_cleanup_stale_staging(str(task.get("targetDir") or ""), "", task=task)
                        self._service._update_progress(
                            phase="scanning",
                            processed=0,
                            totalItems=None,
                            percent=None,
                        )
                        cur_token = ledger.get_cursor(task_id, DRIVE_SYNC_CURSOR_KEY)
                        if cur_token == "0":
                            cur_token = ""
                        reconcile_token = ledger.get_drive_local_reconcile_token(task_id)
                        has_segments = ledger.has_drive_path_segments(task_id)
                        old_rows: list[dict[str, Any]] | None = None
                        if not has_segments:
                            old_rows = ledger.iter_synced_items(task_id)
                            if old_rows:
                                old_nodes = ledger.list_drive_nodes(task_id)
                                if old_nodes:
                                    _drive_segment_map(ledger, task_id, old_nodes, old_rows)
                                    has_segments = ledger.has_drive_path_segments(task_id)
                                    reconcile_token = ledger.get_drive_local_reconcile_token(task_id)
                        needs_local_reconcile = bool(reconcile_token)
                        rebuilt = ledger.get_rebuild_committed(task_id)
                        try:
                            changes, next_token, truncated = sync_drive_records_ex(
                                client, sync_token=cur_token, cancel_event=cancel_event,
                                reject_ambiguous_empty=rebuilt,
                            )
                        except MiCloudError as exc:
                            if not cur_token or exc.code != "DRIVE_CONTENT_METADATA_INCOMPLETE":
                                raise
                            # A rename-only delta may omit content metadata. Get a fresh inventory
                            # before modifying the node cache, the ledger, or the retained copy.
                            changes, next_token, truncated = sync_drive_records_ex(
                                client, cancel_event=cancel_event, require_full_metadata=True, reject_ambiguous_empty=True,
                            )
                            if truncated:
                                raise exc
                            cur_token = ""

                        if (
                            cur_token
                            and not truncated
                            and not changes
                            and has_segments
                            and not needs_local_reconcile
                            and ledger.count_failed(task_id) == 0
                        ):
                            if not cancel_event.is_set() and next_token != cur_token:
                                ledger.set_cursor(task_id, DRIVE_SYNC_CURSOR_KEY, next_token)
                            self._service._update_progress(
                                phase="scanning",
                                processed=0,
                                totalItems=0,
                                percent=100.0,
                            )
                            message = f"备份完成：新增 {stats['downloaded']}，跳过 {stats['skipped']}"
                        else:
                            drive_scope = str(task.get("driveScope") or "all")
                            selected_fids = {
                                str(fid).strip() for fid in (task.get("selectedDriveFolderIds") or []) if str(fid).strip()
                            }
                            include_root = bool(task.get("includeDriveRootFiles", drive_scope == "all"))
                            deleted_ids: list[str] = []
                            active_ids: list[str] = []
                            eligible_files: list[tuple[dict[str, Any], tuple[str, ...], str]] = []
                            has_rebuild_choices = ledger.has_rebuild_choices(task_id)

                            if cur_token and has_segments and not needs_local_reconcile:
                                changed_ids = {
                                    str(n.get("id") or "").strip()
                                    for n in changes
                                    if isinstance(n, dict) and str(n.get("id") or "").strip()
                                }
                                pre_folder_ids = {
                                    str(n["id"])
                                    for n in ledger.get_drive_nodes_by_ids(task_id, changed_ids)
                                    if n.get("type") == "folder"
                                } if changed_ids else set()
                                if changes:
                                    ledger.upsert_drive_nodes(task_id, changes)
                                synced_paths = ledger.list_synced_item_paths(task_id)
                                path_owners: dict[tuple[str, ...], list[str]] = collections.defaultdict(list)
                                for iid, rel in synced_paths:
                                    path_owners[_drive_rel_key(rel)].append(iid)
                                shared_previous_paths = {k for k, iids in path_owners.items() if len(iids) > 1}
                                shared_item_ids = {iid for iids in path_owners.values() if len(iids) > 1 for iid in iids}

                                node_map: dict[str, dict[str, Any]] = {
                                    str(n["id"]): n for n in ledger.get_drive_nodes_by_ids(task_id, changed_ids)
                                }
                                changed_folder_ids = pre_folder_ids | {
                                    nid for nid, n in node_map.items() if n.get("type") == "folder"
                                }
                                if changed_folder_ids:
                                    for desc in ledger.list_drive_node_descendants(task_id, changed_folder_ids):
                                        node_map[str(desc["id"])] = desc
                                failed_ids = ledger.list_failed_item_ids(task_id)
                                extra_ids = (failed_ids | shared_item_ids) - node_map.keys()
                                if extra_ids:
                                    for extra_node in ledger.get_drive_nodes_by_ids(task_id, extra_ids):
                                        node_map[str(extra_node["id"])] = extra_node

                                folder_map: dict[str, dict[str, Any]] = {
                                    nid: n for nid, n in node_map.items() if n.get("type") == "folder"
                                }
                                seen_parents: set[str] = set(folder_map.keys()) | {DRIVE_ROOT_FOLDER_ID}
                                pending_parents = {
                                    drive_parent_id(n) for n in node_map.values()
                                } - seen_parents
                                for _ in range(MAX_DRIVE_TREE_DEPTH):
                                    if not pending_parents:
                                        break
                                    fetched_parents = ledger.get_drive_nodes_by_ids(task_id, pending_parents)
                                    seen_parents.update(pending_parents)
                                    next_parents: set[str] = set()
                                    for fn in fetched_parents:
                                        fn_id = str(fn["id"])
                                        if fn.get("type") == "folder":
                                            folder_map[fn_id] = fn
                                            pid = drive_parent_id(fn)
                                            if pid not in seen_parents:
                                                next_parents.add(pid)
                                    pending_parents = next_parents

                                relevant_nodes_map = {**node_map, **folder_map}
                                relevant_nodes = list(relevant_nodes_map.values())
                                affected_parent_ids = {drive_parent_id(n) for n in relevant_nodes}
                                scoped_reservations = ledger.list_drive_path_segments(
                                    task_id, parent_ids=affected_parent_ids,
                                )
                                segment_map, new_seg_rows = allocate_drive_path_segments(
                                    relevant_nodes, scoped_reservations, None,
                                )
                                if new_seg_rows:
                                    ledger.reserve_drive_path_segments(task_id, new_seg_rows)
                                    scoped_reservations.extend(new_seg_rows)
                                path_claims = _DrivePathClaims(
                                    ledger,
                                    task_id,
                                    preloaded_segments=scoped_reservations,
                                    loaded_parents=affected_parent_ids,
                                    physical_owners=path_owners,
                                )

                                for node in node_map.values():
                                    if node.get("type") != "file":
                                        continue
                                    nid = str(node.get("id") or "")
                                    rel_segs, top_fid = resolve_drive_tree_rel_path(node, folder_map, segment_map)
                                    if rel_segs is None:
                                        deleted_ids.append(nid)
                                        continue
                                    active_ids.append(nid)
                                    if drive_scope == "selected":
                                        if not top_fid:
                                            if not include_root:
                                                continue
                                        elif top_fid not in selected_fids:
                                            continue
                                    eligible_files.append((node, rel_segs, top_fid))

                                if deleted_ids:
                                    ledger.mark_items_cloud_deleted(task_id, deleted_ids, deleted=True)
                                if active_ids:
                                    ledger.mark_items_cloud_deleted(task_id, active_ids, deleted=False)
                                preloaded_synced_rows = ledger.get_synced_items_by_ids(
                                    task_id, [str(n.get("id") or "") for n, _, _ in eligible_files],
                                )
                            else:
                                if old_rows is None:
                                    old_rows = ledger.iter_synced_items(task_id)
                                shared_previous_paths = _shared_drive_paths(old_rows)
                                if not cur_token and not truncated:
                                    ledger.replace_drive_nodes(task_id, changes)
                                elif changes:
                                    ledger.upsert_drive_nodes(task_id, changes)
                                all_nodes = ledger.list_drive_nodes(task_id)
                                folder_map = {str(n["id"]): n for n in all_nodes if n.get("type") == "folder"}
                                existing_segments = ledger.list_drive_path_segments(task_id)
                                segment_map, new_seg_rows = allocate_drive_path_segments(
                                    all_nodes, existing_segments, old_rows,
                                )
                                if new_seg_rows:
                                    ledger.reserve_drive_path_segments(task_id, new_seg_rows)
                                    existing_segments.extend(new_seg_rows)
                                path_claims = _DrivePathClaims(
                                    ledger, task_id, old_rows, preloaded_segments=existing_segments,
                                )

                                for node in all_nodes:
                                    if node.get("type") != "file":
                                        continue
                                    nid = str(node.get("id") or "")
                                    rel_segs, top_fid = resolve_drive_tree_rel_path(node, folder_map, segment_map)
                                    if rel_segs is None:
                                        deleted_ids.append(nid)
                                        continue
                                    active_ids.append(nid)
                                    if drive_scope == "selected":
                                        if not top_fid:
                                            if not include_root:
                                                continue
                                        elif top_fid not in selected_fids:
                                            continue
                                    eligible_files.append((node, rel_segs, top_fid))

                                if not cur_token and not truncated:
                                    ledger.mark_unlisted_items_cloud_deleted(task_id, active_ids)
                                    # Only a complete full snapshot proves that a
                                    # missing failure record is no longer eligible.
                                    for iid in ledger.list_failed_item_ids(task_id) - set(active_ids):
                                        ledger.remove_failed_item(task_id, iid)
                                elif deleted_ids:
                                    ledger.mark_items_cloud_deleted(task_id, deleted_ids, deleted=True)
                                if active_ids:
                                    ledger.mark_items_cloud_deleted(task_id, active_ids, deleted=False)
                                active_id_set = set(active_ids)
                                preloaded_synced_rows = {}
                                for row in old_rows:
                                    iid = str(row["itemId"])
                                    if iid in active_id_set and row.get("cloudDeleted"):
                                        row = dict(row, cloudDeleted=False)
                                    preloaded_synced_rows[iid] = row

                            eligible_files.sort(key=lambda tup: "/".join(tup[1]))
                            total_items = len(eligible_files)
                            self._service._update_progress(
                                phase="downloading" if total_items > 0 else "scanning",
                                processed=0,
                                totalItems=total_items,
                                percent=_compute_progress_percent(0, total_items, allow_complete=(total_items == 0)),
                            )
                            handled_incomplete = self.reclassify_incomplete_rebuild_items(task, ledger, cancel_event, stats)
                            for node, rel_segs, top_fid in eligible_files:
                                if cancel_event.is_set():
                                    raise TaskCancelledError("任务已停止")
                                if str(node.get("id") or "") in handled_incomplete:
                                    continue
                                self._service._process_single_drive_file(
                                    task=task,
                                    client=client,
                                    ledger=ledger,
                                    micloud_keys=micloud_keys,
                                    item=node,
                                    rel_segs=rel_segs,
                                    top_folder_id=top_fid,
                                    cancel_event=cancel_event,
                                    stats=stats,
                                    total_items=total_items,
                                    allow_complete=(not truncated),
                                    shared_previous_paths=shared_previous_paths,
                                    path_claims=path_claims,
                                    folder_ids=folder_map.keys(),
                                    preloaded_synced_rows=preloaded_synced_rows,
                                    has_rebuild_choices=has_rebuild_choices,
                                )
                            if not cancel_event.is_set() and (not cur_token or next_token != cur_token):
                                ledger.set_cursor(task_id, DRIVE_SYNC_CURSOR_KEY, next_token)
                            if not cancel_event.is_set() and not truncated and reconcile_token:
                                ledger.consume_drive_local_reconcile(task_id, reconcile_token)
                            status, message = format_run_summary(stats, done_verb="新增")
                elif task_type in STRUCTURED_TASK_TYPES:
                    micloud_keys = self._service._micloud_key_map(account_id) if task_type != "contact" else {}
                    if mode == "repair":
                        actions = list(extra_data.get("actions") or [])
                        status, message = self._service._run_repair_body(
                            task=task,
                            client=client,
                            ledger=ledger,
                            gallery_keys=micloud_keys,
                            album_names={},
                            actions=actions,
                            cancel_event=cancel_event,
                            stats=stats,
                        )
                    elif task_type == "note":
                        # Note: `mode == "retry_failed"` intentionally falls through to the
                        # idempotent content-addressed structured sync, which skips unchanged
                        # items and cleanly retries failed notes, attachments, or avatars.
                        status, message = self.execute_note_sync(
                            task=task,
                            client=client,
                            ledger=ledger,
                            micloud_keys=micloud_keys,
                            cancel_event=cancel_event,
                            stats=stats,
                        )
                    elif task_type == "contact":
                        status, message = self.execute_contact_sync(
                            task=task,
                            client=client,
                            ledger=ledger,
                            cancel_event=cancel_event,
                            stats=stats,
                        )
                    elif task_type == "sms":
                        status, message = self.execute_sms_sync(
                            task=task,
                            client=client,
                            ledger=ledger,
                            micloud_keys=micloud_keys,
                            cancel_event=cancel_event,
                            stats=stats,
                        )
                    else:
                        status, message = self._service._execute_calllog_sync(
                            task=task,
                            client=client,
                            ledger=ledger,
                            micloud_keys=micloud_keys,
                            cancel_event=cancel_event,
                            stats=stats,
                        )
                else:
                    album_info = self._service.get_albums(account_id, refresh=False)
                    album_names = {a["albumId"]: a["name"] for a in album_info["albums"]}
                    album_names[PRIVATE_ALBUM_ID] = album_info["privateAlbum"]["name"]
                    album_counts: dict[str, int] = {}
                    for a in album_info["albums"]:
                        aid_key = str(a.get("albumId") or "")
                        cnt = a.get("count")
                        if aid_key and isinstance(cnt, int) and not isinstance(cnt, bool) and cnt >= 0:
                            album_counts[aid_key] = cnt
                    priv_cnt = album_info["privateAlbum"].get("count")
                    if isinstance(priv_cnt, int) and not isinstance(priv_cnt, bool) and priv_cnt >= 0:
                        album_counts[PRIVATE_ALBUM_ID] = priv_cnt
                    gallery_keys = self._service._gallery_key_map(account_id)

                    if mode == "repair":
                        actions = list(extra_data.get("actions") or [])
                        status, message = self._service._run_repair_body(
                            task=task,
                            client=client,
                            ledger=ledger,
                            gallery_keys=gallery_keys,
                            album_names=album_names,
                            actions=actions,
                            cancel_event=cancel_event,
                            stats=stats,
                        )
                    elif mode == "retry_failed":
                        handled_incomplete = self.reclassify_incomplete_rebuild_items(task, ledger, cancel_event, stats)
                        raw_failed_rows = [
                            r for r in ledger.list_failed_items(task_id, include_payload=True, limit=500, include_conflicts=False)
                            if str(r["itemId"]) not in handled_incomplete
                        ]
                        eligible_rows: list[tuple[dict[str, Any], dict[str, Any] | None, bool]] = []
                        gallery_personal_scope = _gallery_personal_scope_ids(task)
                        for row in raw_failed_rows:
                            if cancel_event.is_set():
                                raise TaskCancelledError("任务已停止")
                            if _is_preserved_rebuild_failure_row(row):
                                eligible_rows.append((row, None, True))
                                continue
                            parsed_item = _parse_failed_item_json(row.get("itemJson"))
                            if not _failed_item_in_scope(task, row, parsed_item=parsed_item):
                                alb_id = str(row.get("albumId") or "").strip()
                                inv_albums = (
                                    [alb_id]
                                    if (not row.get("isShared") and alb_id and alb_id not in gallery_personal_scope)
                                    else []
                                )
                                ledger.prune_failed_items(
                                    task_id,
                                    [str(row["itemId"])],
                                    invalidate_cursor_albums=inv_albums,
                                )
                                continue
                            eligible_rows.append((row, parsed_item, False))
                        total_items = len(eligible_rows) + len(handled_incomplete)
                        self._service._update_progress(
                            phase="downloading" if total_items > 0 else "preparing",
                            processed=len(handled_incomplete),
                            totalItems=total_items,
                            percent=0.0 if eligible_rows else 100.0,
                        )
                        for row, item, is_retained in eligible_rows:
                            if cancel_event.is_set():
                                raise TaskCancelledError("任务已停止")
                            if is_retained:
                                stats["failed"] += 1  # Do not turn a retained conflict into a successful empty retry.
                                continue
                            if item is None:
                                continue
                            self._service._process_single_item(
                                task=task,
                                client=client,
                                ledger=ledger,
                                gallery_keys=gallery_keys,
                                album_names=album_names,
                                item=item,
                                album_id=row["albumId"],
                                is_shared=bool(row["isShared"]),
                                cancel_event=cancel_event,
                                stats=stats,
                                total_items=total_items,
                            )
                        status, message = format_run_summary(stats, mode="retry_failed")
                    else:
                        self._service._task_store.safe_cleanup_stale_staging(
                            str(task.get("targetDir") or ""),
                            str(task.get("privateEffectivePath") or "") if task.get("includePrivateAlbum") else "",
                            task=task,
                        )
                        media_filter = str(task.get("mediaFilter") or "all")
                        selected_personal = set(task.get("selectedAlbumIds") or [])
                        selected_personal.discard(PRIVATE_ALBUM_ID)
                        if task.get("includePrivateAlbum"):
                            selected_personal.add(PRIVATE_ALBUM_ID)
                        personal_targets = sorted(selected_personal)
                        shared_targets = [str(sid) for sid in (task.get("selectedSharedAlbumIds") or [])]
                        total_items: int | None = None
                        if media_filter == "all" and all(ledger.get_cursor(task_id, a) == "0" for a in personal_targets):
                            est = 0
                            known = True
                            for a in personal_targets + shared_targets:
                                if a in album_counts:
                                    est += album_counts[a]
                                else:
                                    known = False
                                    break
                            if known and est >= 0:
                                total_items = est
                        self._service._update_progress(
                            phase="scanning",
                            processed=0,
                            totalItems=total_items,
                            percent=(
                                _compute_progress_percent(0, total_items, allow_complete=False)
                                if total_items is not None
                                else None
                            ),
                        )
                        handled_incomplete = self.reclassify_incomplete_rebuild_items(task, ledger, cancel_event, stats)
                        for t_idx, alb_id in enumerate(personal_targets):
                            is_last_target = (t_idx == len(personal_targets) - 1) and not shared_targets
                            sync_tag = ledger.get_cursor(task_id, alb_id)
                            for batch, next_tag, last_page in iter_all_items_batches(
                                client,
                                album_id=alb_id,
                                sync_tag=sync_tag,
                                fold_history=sync_tag == "0" and bool(task.get("rebuildCommittedTask")),
                                limit=100,
                                cancel_event=cancel_event,
                            ):
                                latest_deleted_by_id: dict[str, bool] = {}
                                for it in batch:
                                    iid = str(it.get("id") or "").strip()
                                    if not iid:
                                        continue
                                    latest_deleted_by_id[iid] = it.get("status") not in (None, "custom")
                                cloud_deleted_ids = [iid for iid, is_del in latest_deleted_by_id.items() if is_del]
                                cloud_active_ids = [iid for iid, is_del in latest_deleted_by_id.items() if not is_del]
                                if cloud_deleted_ids:
                                    ledger.mark_items_cloud_deleted(task_id, cloud_deleted_ids, deleted=True)
                                if cloud_active_ids:
                                    ledger.mark_items_cloud_deleted(task_id, cloud_active_ids, deleted=False)
                                eligible = [
                                    it
                                    for it in batch
                                    if it.get("status") in (None, "custom")
                                    and not latest_deleted_by_id.get(str(it.get("id") or "").strip(), False)
                                    and _item_matches_media_filter(it, media_filter)
                                ]
                                processed_now = stats["downloaded"] + stats["skipped"] + stats["failed"]
                                allow_complete = is_last_target and last_page
                                if allow_complete:
                                    total_items = processed_now + len(eligible)
                                elif total_items is not None:
                                    total_items = max(total_items, processed_now + len(eligible))
                                self._service._update_progress(
                                    totalItems=total_items,
                                    percent=_compute_progress_percent(
                                        processed_now,
                                        total_items,
                                        allow_complete=allow_complete,
                                    ),
                                )
                                for item in eligible:
                                    if cancel_event.is_set():
                                        raise TaskCancelledError("任务已停止")
                                    if str(item.get("id") or item.get("sharedGalleryId") or "").strip() in handled_incomplete:
                                        continue
                                    self._service._process_single_item(
                                        task=task,
                                        client=client,
                                        ledger=ledger,
                                        gallery_keys=gallery_keys,
                                        album_names=album_names,
                                        item=item,
                                        album_id=alb_id,
                                        is_shared=False,
                                        cancel_event=cancel_event,
                                        stats=stats,
                                        total_items=total_items,
                                        allow_complete=allow_complete,
                                    )
                                if cancel_event.is_set():
                                    raise TaskCancelledError("任务已停止")
                                ledger.set_cursor(task_id, alb_id, next_tag)

                        for shared_id in shared_targets:
                            for batch in iter_shared_album_items(client, shared_id, cancel_event=cancel_event):
                                eligible = [it for it in batch if _item_matches_media_filter(it, media_filter)]
                                processed_now = stats["downloaded"] + stats["skipped"] + stats["failed"]
                                if total_items is not None:
                                    total_items = max(total_items, processed_now + len(eligible))
                                self._service._update_progress(
                                    totalItems=total_items,
                                    percent=_compute_progress_percent(
                                        processed_now,
                                        total_items,
                                        allow_complete=False,
                                    ),
                                )
                                for item in eligible:
                                    if cancel_event.is_set():
                                        raise TaskCancelledError("任务已停止")
                                    if str(item.get("id") or item.get("sharedGalleryId") or "").strip() in handled_incomplete:
                                        continue
                                    self._service._process_single_item(
                                        task=task,
                                        client=client,
                                        ledger=ledger,
                                        gallery_keys=gallery_keys,
                                        album_names=album_names,
                                        item=item,
                                        album_id=shared_id,
                                        is_shared=True,
                                        cancel_event=cancel_event,
                                        stats=stats,
                                        total_items=total_items,
                                        allow_complete=False,
                                    )

                        if shared_targets and total_items is not None:
                            processed_now = stats["downloaded"] + stats["skipped"] + stats["failed"]
                            total_items = processed_now
                            self._service._update_progress(
                                processed=processed_now,
                                totalItems=total_items,
                                percent=_compute_progress_percent(processed_now, total_items, allow_complete=True),
                            )

                        status, message = format_run_summary(stats, done_verb="新增")
        except TaskCancelledError:
            status = "cancelled"
            if mode == "verify":
                message = "完整性校验已停止"
            elif mode == "repair":
                message = f"异常补拉已停止：已恢复 {stats['downloaded']}，跳过 {stats['skipped']}"
            else:
                message = f"任务已停止：已完成 {stats['downloaded']}，跳过 {stats['skipped']}"
        except RebuildError as exc:
            status = "cancelled" if exc.code == "REBUILD_CANCELLED" else "failed"
            if isinstance(exc, RebuildUserError):
                message = str(exc)
            elif mode == "resolve_conflicts":
                message = ("冲突处理已停止，请在失败列表中重新选择。"
                           if status == "cancelled" else "冲突处理未完成，请刷新失败列表并重试。")
            else:
                message = ("原位重建已停止，重新运行任务可以继续。"
                           if status == "cancelled" else "原位重建未完成，请检查目录与云端数据后重试。")
            self._service._log(logging.WARNING, "rebuild_not_completed", error_code=exc.code)
        except E2eeError as exc:
            status = "e2ee_required" if exc.code == "E2EE_UNLOCK_REQUIRED" else "failed"
            message = str(exc)
        except MiCloudError as exc:
            status = "auth_expired" if exc.code == "AUTH_EXPIRED" else "failed"
            message = str(exc)
            if exc.code == "AUTH_EXPIRED":
                self._service._mark_account_auth_expired(account_id, message)
        except SecurityBoundaryError as exc:
            status = "failed"
            message = str(exc)
        except Exception as exc:
            status = "failed"
            message = f"任务异常中止：{type(exc).__name__}"
            self._service._log(logging.ERROR, "task_run_exception", task_id=task_id, exc_type=type(exc).__name__)

        retain_limit = self._service.get_run_history_limit()
        try:
            ledger.record_run_finish(
                run_id=run_id,
                status=status,
                downloaded_count=stats["downloaded"],
                skipped_count=stats["skipped"],
                failed_count=stats["failed"],
                bytes_transferred=stats["bytes"],
                message=message,
                retain_limit=retain_limit,
            )
            self._service._prune_runs_to_limit(retain_limit)
        except sqlite3.Error as exc:
            self._service._log(logging.WARNING, "run_finish_ledger_error", task_id=task_id, exc_type=type(exc).__name__)
        if mode not in ("verify", "repair", "resolve_conflicts"):
            with self._service._lock:
                if task_id in self._service._tasks:
                    current_task = self._service._tasks[task_id]
                    current_task["lastRunAt"] = _now_ts()
                    # An explicit stop is durable as soon as the request returns;
                    # a later service shutdown must not turn it into an auto-resume.
                    explicitly_stopped = (mode == "rebuild_sync" and not rebuild_completed
                                          and current_task.get("lastRunStatus") == "cancelled")
                    if not explicitly_stopped:
                        current_task["lastRunStatus"] = ("interrupted" if mode == "rebuild_sync"
                            and status == "cancelled" and self._service._stop_event.is_set() else status)
                        current_task["lastRunMessage"] = message
                    if mode == "rebuild_sync" and rebuild_completed:
                        current_task.pop("rebuildPending", None)
                    self._service._save_config_locked()
        if mode == "rebuild_sync" and rebuild_completed and local_only_path and self._service._notifier is not None:
            try:
                self._service._notifier.upsert(
                    self._service._notif_id(task_id, "local_only"), title="原位重建文件清单",
                    status="succeeded", stage="发现仅本地文件", progress_mode="determinate", percent=100.0,
                    detail=f"任务‘{task_name}’重建时发现一些存在于本地，但不包含在云端的文件，可前往‘{local_only_path}’查看文件清单。",
                )
            except Exception:
                pass
        if mode == "rebuild_sync" and rebuild_completed:
            self._service._reconcile_realtime()
        self._service._notify_terminal(
            task_id,
            task_name,
            mode,
            trigger_type,
            task_type=task_type,
            status=status,
            downloaded=stats["downloaded"],
            failed=stats["failed"],
            message=message,
        )
        return status

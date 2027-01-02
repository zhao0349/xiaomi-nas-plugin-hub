"""Shared sync retry, progress, exception classification, drive claims, and rebuild helpers."""

from __future__ import annotations

import collections
import hashlib
import json
import threading
import time
from collections.abc import Callable, Collection, Iterable, Mapping
from pathlib import Path
from typing import Any

from hub.security import SecurityBoundaryError
from hub.services.xiaomi_e2ee import E2eeError

from auth import MiCloudError
from drive import (
    DRIVE_ROOT_FOLDER_ID,
    allocate_drive_path_segments,
)
from gallery import (
    PRIVATE_ALBUM_ID,
    ItemDeletedOnCloudError,
    TaskCancelledError,
    _file_sha1_cancellable,
)
from ledger import AccountLedger, rebuild_scope
from notes import PRIVATE_NOTE_FOLDER_ID
from paths import (
    drive_smb_name_key,
    is_drive_disambiguated_name,
)
from rebuild import valid_sha1
from structured_io import atomic_write_bytes_file
from task_rules import (
    _task_root_paths,
)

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




class SyncCommonMixin:
    """Shared progress, rebuild-ownership, sidecar, and path-resolution methods."""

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


    def resolve_synced_item_paths(self, task: dict[str, Any], row: dict[str, Any]) -> tuple[str, Path]:
        rel = str(row.get("relPath") or "").strip()
        if str(row.get("albumId") or "") in (PRIVATE_ALBUM_ID, PRIVATE_NOTE_FOLDER_ID) and rel.startswith("/"):
            logical = rel
        elif rel.startswith("/"):
            logical = rel
        else:
            logical = f"{str(task['targetDir']).rstrip('/')}/{rel.lstrip('/')}"
        return self._service.sandbox.normalize_logical_and_host_path(logical)


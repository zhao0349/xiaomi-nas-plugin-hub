"""Stateful orchestration service for Xiaomi Cloud Backup (`micloudbackup`).

Manages multi-account sessions & E2EE key isolation, task validation (including
strict two-stage Private Album hidden-folder validation), global single-task
FIFO queue, scheduling, retry isolation, and safe 0600 atomic persistence.
"""

from __future__ import annotations

import bisect
import collections
import copy
import hashlib
import json
import logging
import os
import posixpath
import re
import sqlite3
import stat
import threading
import time
import uuid
from collections.abc import Callable, Collection, Iterable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from hub.security import DataPoolSandbox, SecurityBoundaryError, atomic_write_private_json, read_regular_file_bytes

try:
    from hub import log_utils as _mcb_log_utils
except ImportError:  # pragma: no cover - isolated tests
    _mcb_log_utils = None  # type: ignore[assignment]

try:
    from hub.notification_reporter import HubNotificationReporter as _HubNotificationReporter
except ImportError:  # pragma: no cover - isolated tests
    _HubNotificationReporter = None  # type: ignore[assignment]

from rebuild import RebuildError, valid_sha1
from rebuild_provider import RebuildUserError, TaskRebuildProvider, prepare_conflict_actions
from rebuild_media import build_source as media_rebuild_source, repair_sidecar_payload
from rebuild_drive import build_source as drive_rebuild_source
from rebuild_structured import build_source as structured_rebuild_source

from auth import (
    MiCloudClient,
    MiCloudError,
    PasswordLoginManager,
    QrLoginManager,
    is_retryable_login_http,
    log_login_stage,
    mask_user_id,
    parse_curl_or_manual_credentials,
    renewal_succeeded,
)
from audio_meta import render_recorder_sidecar
from xmp import render_xmp_sidecar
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
    check_drive_item_exists_on_cloud,
    download_drive_file,
    drive_node_definitely_unavailable,
    drive_parent_id,
    list_drive_root_summary,
    relocate_or_copy_drive_file,
    resolve_drive_tree_rel_path,
    sync_drive_records_ex,
)
from hub.services.xiaomi_e2ee import E2eeClient, E2eeError
from gallery import (
    item_matches_media_filter as _item_matches_media_filter,
    safe_date_taken_ms as _safe_date_taken_ms,
    PRIVATE_ALBUM_ID,
    ItemDeletedOnCloudError,
    TaskCancelledError,
    _choose_final_path,
    _file_sha1_cancellable,
    check_item_exists_on_cloud,
    cleanup_stale_staging_dirs,
    download_and_decrypt_item,
    fetch_profile_and_quota,
    iter_all_items_batches,
    iter_shared_album_items,
    list_albums,
    purge_staging_parts,
)
from ledger import AccountLedger, rebuild_scope
from mipush import (
    DEFAULT_DEBOUNCE_SEC,
    NOTE_WATERMARK_NAME,
    TASK_TYPE_WATERMARKS,
    TODO_WATERMARK_NAME,
    WATERMARK_TO_TASK_TYPES,
    RealtimePushManager,
)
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
    summarize_notes,
)
from paths import (
    DRIVE_HISTORY_DIR_NAME,
    RECORDER_CATEGORY_LABELS,
    VALID_DIR_PRESETS,
    VALID_DRIVE_SCOPES,
    VALID_DRIVE_SYNC_MODES,
    VALID_RECORDER_CATEGORIES,
    VALID_RECORDER_DIR_PRESETS,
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
from recorder import (
    check_recorder_item_exists_on_cloud,
    download_and_decrypt_recording,
    list_recordings,
    list_recordings_ex,
    summarize_recordings,
)
from sms import (
    build_sms_conversation_markdowns,
    fetch_sms_threads_messages,
    list_locked_sms,
    list_sms_threads,
    list_thread_messages as list_thread_messages,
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
    write_structured_for_repair,
)

VALID_TASK_TYPES = ("gallery", "recorder", "drive", "note", "contact", "sms", "calllog")
STRUCTURED_TASK_TYPES = frozenset({"note", "contact", "sms", "calllog"})
VALID_SCHEDULES = ("manual", "1h", "6h", "12h", "24h", "daily")
SCHEDULE_SECONDS = {
    "1h": 3600,
    "6h": 21600,
    "12h": 43200,
    "24h": 86400,
}
VALID_MEDIA_FILTERS = ("all", "image", "video")
_MEDIA_FILTER_SETS = {
    "all": frozenset({"image", "video"}),
    "image": frozenset({"image"}),
    "video": frozenset({"video"}),
}
VALID_VERIFY_MODES = ("quick", "deep")
VALID_REPAIR_ACTIONS = ("redownload", "overwrite", "copy", "forget")
SUSPECTED_CORRUPT_MIN_EXPECTED_BYTES = 64 * 1024
SUSPECTED_CORRUPT_RATIO = 0.5
MAX_VERIFY_REPORT_ITEMS = 2000
MAX_REPAIR_ACTIONS = 2000
MAX_VERIFY_CLOUD_PROBES = 50
_VIDEO_EXTS = frozenset({".mp4", ".mov", ".mkv", ".avi", ".3gp", ".webm", ".m4v", ".ts", ".mts"})
MAX_ITEM_ATTEMPTS = 3
_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{3,64}$")


def _media_filter_expands(old_filter: str, new_filter: str) -> bool:
    old_set = _MEDIA_FILTER_SETS.get(old_filter, _MEDIA_FILTER_SETS["all"])
    new_set = _MEDIA_FILTER_SETS.get(new_filter, _MEDIA_FILTER_SETS["all"])
    return bool(new_set - old_set)


def _parse_failed_item_json(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _is_preserved_rebuild_failure_row(row: dict[str, Any], *, drive_item_missing: bool = False) -> bool:
    if row.get("isRebuildConflict"):
        return True
    err_code = row.get("errorCode")
    if err_code == "REBUILD_LOCAL_RETAINED":
        return True
    if err_code == "REBUILD_COPY_CHANGED":
        if drive_item_missing or row.get("itemJson") in (None, "", "{}"):
            return True
    return False


def _drive_top_folder_in_scope(task: dict[str, Any], top_fid: str) -> bool:
    drive_scope = str(task.get("driveScope") or "all")
    if drive_scope != "selected":
        return True
    clean_top = str(top_fid or "").strip()
    if not clean_top:
        return bool(task.get("includeDriveRootFiles", False))
    selected_fids = {
        str(fid).strip() for fid in (task.get("selectedDriveFolderIds") or []) if str(fid).strip()
    }
    return clean_top in selected_fids


def _gallery_personal_scope_ids(task: dict[str, Any]) -> set[str]:
    ids = {
        str(aid).strip()
        for aid in (task.get("selectedAlbumIds") or [])
        if str(aid).strip()
    }
    ids.discard(PRIVATE_ALBUM_ID)
    if bool(task.get("includePrivateAlbum", False)):
        ids.add(PRIVATE_ALBUM_ID)
    return ids


def _failed_item_in_scope(
    task: dict[str, Any],
    row: dict[str, Any],
    *,
    parsed_item: dict[str, Any] | None = None,
    drive_top_folder_id: str | None = None,
) -> bool:
    task_type = str(task.get("taskType") or "gallery")
    if task_type == "gallery":
        album_id = str(row.get("albumId") or "").strip()
        is_shared = bool(row.get("isShared"))
        if is_shared:
            selected_shared = {
                str(sid).strip() for sid in (task.get("selectedSharedAlbumIds") or []) if str(sid).strip()
            }
            if album_id not in selected_shared:
                return False
        elif album_id == PRIVATE_ALBUM_ID:
            if not bool(task.get("includePrivateAlbum", False)):
                return False
        else:
            selected_personal = {
                str(aid).strip() for aid in (task.get("selectedAlbumIds") or []) if str(aid).strip()
            }
            selected_personal.discard(PRIVATE_ALBUM_ID)
            if album_id not in selected_personal:
                return False
        media_filter = str(task.get("mediaFilter") or "all")
        if media_filter != "all":
            item = parsed_item if parsed_item is not None else _parse_failed_item_json(row.get("itemJson"))
            if item:
                return _item_matches_media_filter(item, media_filter)
        return True
    if task_type == "recorder":
        selected_cats = set(task.get("selectedCategories") or VALID_RECORDER_CATEGORIES)
        item = parsed_item if parsed_item is not None else _parse_failed_item_json(row.get("itemJson"))
        raw_cat = (item.get("category") if isinstance(item, dict) else None) or row.get("albumId")
        category = str(raw_cat or "").strip()
        if not category:
            return True
        return category in selected_cats
    if task_type == "drive":
        if drive_top_folder_id is None:
            return True
        return _drive_top_folder_in_scope(task, drive_top_folder_id)
    return True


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


def _normalize_logical_dir(path: str) -> str:
    clean = re.sub(r"/+", "/", str(path or "").strip())
    if not clean:
        return ""
    if clean == "/":
        return "/"
    return clean.rstrip("/")


def _smb_path_segments_key(path: str) -> tuple[str, ...]:
    norm = _normalize_logical_dir(path).replace("\\", "/")
    if not norm or norm == "/":
        return ()
    return tuple(drive_smb_name_key(seg) for seg in norm.split("/") if seg)


def _keys_overlap(a: tuple[str, ...], b: tuple[str, ...]) -> bool:
    if not a or not b:
        return False
    n = min(len(a), len(b))
    return a[:n] == b[:n]


def _samefile_if_present(path: Path, other: Path) -> bool:
    """Physical identity for existing paths; a real I/O error is not absence."""
    try:
        return os.path.samefile(path, other)
    except (FileNotFoundError, NotADirectoryError):
        return False


def _is_strict_subpath(child_path: str, parent_path: str) -> bool:
    child_k = _smb_path_segments_key(child_path)
    parent_k = _smb_path_segments_key(parent_path)
    return bool(parent_k) and len(child_k) > len(parent_k) and child_k[: len(parent_k)] == parent_k


def _paths_overlap(path_a: str, path_b: str) -> bool:
    a = _normalize_logical_dir(path_a)
    b = _normalize_logical_dir(path_b)
    if not a or not b:
        return False
    if a == "/" or b == "/":
        return True
    return _keys_overlap(_smb_path_segments_key(a), _smb_path_segments_key(b))


def _task_limit(value: Any, maximum: int, code: str, label: str) -> int:
    if value is None or value == "":
        return 0
    if isinstance(value, str):
        value = value.strip()
        valid = bool(re.fullmatch(r"[+-]?\d+", value))
    else:
        valid = type(value) is int or (isinstance(value, float) and value.is_integer())
    if valid:
        try:
            limit = int(value)
            if 0 <= limit <= maximum:
                return limit
        except ValueError:
            pass
    raise MiCloudError(code, f"{label}须为 0 至 {maximum} 的整数", 400)


def _parse_strict_bool(payload: dict[str, Any], key: str, *, default: bool = False, label: str = "") -> bool:
    if key not in payload or payload.get(key) is None:
        return default
    val = payload.get(key)
    if isinstance(val, bool):
        return val
    raise MiCloudError("TASK_INVALID_PARAM", f"{label or key} 必须为布尔值（true/false）", 400)


def _task_root_paths(task: dict[str, Any]) -> list[str]:
    roots: list[str] = []
    t_dir = str(task.get("targetDir") or "").strip()
    if t_dir:
        roots.append(t_dir)
    if task.get("includePrivateAlbum") or task.get("includePrivateNotes"):
        p_dir = str(task.get("privateEffectivePath") or "").strip()
        if p_dir:
            roots.append(p_dir)
    return roots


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


def _recompute_verify_counts(
    report: dict[str, Any],
    items: list[dict[str, Any]],
    *,
    resolved_items: list[dict[str, Any]] | None = None,
    pruned_items: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    resolved = list(resolved_items or [])
    pruned = list(pruned_items or [])
    total_checked = max(0, int(report.get("totalChecked") or 0) - len(pruned))
    pruned_deleted = int(report.get("prunedDeletedCount") or 0) + len(pruned)
    updated = dict(report)
    updated["items"] = items
    updated["totalChecked"] = total_checked
    updated["prunedDeletedCount"] = pruned_deleted
    if report.get("truncated"):
        removed_all = resolved + pruned
        rem_missing = sum(1 for it in removed_all if it.get("status") == "missing")
        rem_mismatch = sum(1 for it in removed_all if it.get("status") in ("size_mismatch", "sha1_mismatch"))
        rem_suspected = sum(1 for it in removed_all if it.get("suspectedCorrupted"))
        rem_unreadable = sum(1 for it in removed_all if it.get("status") == "unreadable")
        missing = max(0, int(report.get("missingCount") or 0) - rem_missing)
        mismatch = max(0, int(report.get("mismatchCount") or 0) - rem_mismatch)
        suspected = max(0, int(report.get("suspectedCorruptedCount") or 0) - rem_suspected)
        unreadable = max(0, int(report.get("unreadableCount") or 0) - rem_unreadable)
        ok_count = int(report.get("okCount") or 0) + len(resolved)
        if total_checked > 0:
            ok_count = min(total_checked, ok_count)
        else:
            ok_count = 0
    else:
        missing = sum(1 for it in items if it.get("status") == "missing")
        mismatch = sum(1 for it in items if it.get("status") in ("size_mismatch", "sha1_mismatch"))
        suspected = sum(1 for it in items if it.get("suspectedCorrupted"))
        unreadable = sum(1 for it in items if it.get("status") == "unreadable")
        ok_count = max(0, total_checked - missing - mismatch - unreadable)
    updated["missingCount"] = missing
    updated["mismatchCount"] = mismatch
    updated["suspectedCorruptedCount"] = suspected
    updated["unreadableCount"] = unreadable
    updated["okCount"] = ok_count
    return updated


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


def _now_ts() -> int:
    return int(time.time())


def _safe_load_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(read_regular_file_bytes(path, max_bytes=4 * 1024 * 1024).decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, SecurityBoundaryError):
        return {}


ALLOWED_RUN_HISTORY_LIMITS = (30, 50, 100)
DEFAULT_RUN_HISTORY_LIMIT = 30


class MiCloudBackupService:
    """Core backend service exposing structured API methods for the WSGI layer."""

    def __init__(
        self,
        state_dir: Path,
        sandbox: DataPoolSandbox,
        *,
        logger: logging.Logger | None = None,
        client_factory: Callable[[dict[str, Any], Callable[[dict[str, Any]], None]], MiCloudClient] | None = None,
        qr_manager: QrLoginManager | None = None,
        password_manager: PasswordLoginManager | None = None,
        start_scheduler: bool = True,
        retry_backoff_sec: float = 1.0,
        notification_reporter: Any = None,
        enable_notifications: bool = False,
        start_realtime: bool | None = None,
        realtime_debounce_sec: float = DEFAULT_DEBOUNCE_SEC,
        realtime_listener_factory: Any = None,
        rebuild_provider: Any = None,
    ) -> None:
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            try:
                os.chmod(self.state_dir, 0o700)
            except OSError:
                pass
        self.sandbox = sandbox
        self.logger = logger
        self._retry_backoff_sec = max(0.0, float(retry_backoff_sec))
        if notification_reporter is not None:
            self._notifier = notification_reporter
            self._owns_notifier = False
        elif enable_notifications and _HubNotificationReporter is not None:
            self._notifier = _HubNotificationReporter("micloudbackup", "小米云备份")
            self._owns_notifier = True
        else:
            self._notifier = None
            self._owns_notifier = False
        self._config_path = self.state_dir / "config.json"
        self._secrets_path = self.state_dir / "secrets.json"
        self._ledgers_dir = self.state_dir / "ledgers"
        self._ledgers_dir.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            try:
                os.chmod(self._ledgers_dir, 0o700)
            except OSError:
                pass

        self._lock = threading.RLock()
        self._reconcile_lock = threading.Lock()
        self._client_factory = client_factory or (
            lambda session, cb: MiCloudClient(session, on_session_change=cb, logger=logger)
        )
        self._clients: dict[str, MiCloudClient] = {}
        self._ledgers: dict[str, AccountLedger] = {}
        self._album_cache: dict[str, dict[str, Any]] = {}
        self._recorder_summary_cache: dict[str, dict[str, Any]] = {}
        self._drive_folders_cache: dict[str, dict[str, Any]] = {}
        self._note_summary_cache: dict[str, dict[str, Any]] = {}
        self._session_gens: dict[str, int] = {}

        cfg = _safe_load_json(self._config_path)
        self._accounts_meta: dict[str, dict[str, Any]] = dict(cfg.get("accounts") or {})
        self._tasks: dict[str, dict[str, Any]] = dict(cfg.get("tasks") or {})
        raw_run_limit = cfg.get("runHistoryLimit", DEFAULT_RUN_HISTORY_LIMIT)
        if isinstance(raw_run_limit, int) and not isinstance(raw_run_limit, bool) and raw_run_limit in ALLOWED_RUN_HISTORY_LIMITS:
            self._run_history_limit = raw_run_limit
        else:
            self._run_history_limit = DEFAULT_RUN_HISTORY_LIMIT

        sec = _safe_load_json(self._secrets_path)
        self._sessions: dict[str, dict[str, Any]] = dict(sec.get("sessions") or {})
        self._e2ee_keys: dict[str, dict[str, Any]] = dict(sec.get("e2eeKeys") or {})

        self._qr_manager = qr_manager or QrLoginManager(on_completed=self._finalize_login, logger=logger)
        self._password_manager = password_manager or PasswordLoginManager(on_completed=self._finalize_login, logger=logger)

        self._start_realtime = bool(start_scheduler if start_realtime is None else start_realtime)
        self._realtime = RealtimePushManager(
            on_trigger=self._handle_realtime_trigger,
            on_watermark_trigger=self._handle_realtime_trigger,
            on_auth_expired=self._handle_realtime_auth_expired,
            debounce_sec=realtime_debounce_sec,
            listener_factory=realtime_listener_factory,
            logger=logger,
        )

        # Global single-task FIFO queue
        self._queue_cond = threading.Condition()
        self._queue: collections.deque[dict[str, Any]] = collections.deque()
        self._pending_realtime_tasks: set[str] = set()
        self._active_job: dict[str, Any] | None = None
        self._blocked_alert_state: dict[str, str] = {}
        self._blocked_realtime_tasks: set[str] = set()
        self._stop_event = threading.Event()
        self.rebuild_provider = rebuild_provider or TaskRebuildProvider(
            self.sandbox, get_ledger=self._get_ledger, source_factory=self._rebuild_source
        )
        # Config and SQLite cannot share a filesystem transaction. If interrupted
        # between publishing config and COMMIT, never schedule the orphaned task.
        # Older configs can also contain disabled tasks kept after their account
        # was deleted. There is no ledger to recover (or recreate) for those.
        orphaned = [tid for tid, t in self._tasks.items()
                    if t.get("rebuildCommittedTask") and t.get("accountId") in self._accounts_meta
                    and not self._get_ledger(t["accountId"]).get_rebuild_committed(tid)]
        if orphaned:
            for tid in orphaned:
                self._tasks.pop(tid)
            self._save_config_locked()
        self._scheduler_thread: threading.Thread | None = None
        self._worker_thread: threading.Thread | None = None
        # Recover interrupted initial rebuilds in the ordinary FIFO queue.
        # An explicit user stop preserves the pending flag but does not auto-resume.
        for tid, task in self._tasks.items():
            if (task.get("rebuildPending") and task.get("enabled", True)
                    and task.get("lastRunStatus") != "cancelled"
                    and task.get("accountId") in self._accounts_meta):
                try:
                    self.enqueue_task(tid, mode="rebuild_sync", trigger_type="rebuild")
                except MiCloudError as exc:
                    self._log(logging.WARNING, "rebuild_resume_deferred", error_code=exc.code)
        if start_scheduler:
            self._worker_thread = threading.Thread(target=self._worker_loop, daemon=True, name="mcb-worker")
            self._worker_thread.start()
            self._scheduler_thread = threading.Thread(target=self._scheduler_loop, daemon=True, name="mcb-scheduler")
            self._scheduler_thread.start()
        if self._start_realtime:
            self._reconcile_realtime()

    def _log(self, level: int, event: str, **fields: Any) -> None:
        if self.logger is None:
            return
        if _mcb_log_utils is not None:
            _mcb_log_utils.log_event(self.logger, level, event, **fields)
            return
        try:
            parts = [f"event={event}"]
            for k, v in fields.items():
                if v is not None:
                    parts.append(f"{k}={v}")
            self.logger.log(level, " ".join(parts))
        except Exception:
            pass

    @staticmethod
    def _notif_id(task_id: str, mode: str) -> str:
        safe = re.sub(r"[^A-Za-z0-9:._-]", "_", str(task_id or "").strip())
        if mode in ("verify", "repair"):
            return f"micloudbackup:verify:{safe}"[:96]
        if mode == "local_only":
            return f"micloudbackup:task:{safe[:66]}:local-only"
        return f"micloudbackup:task:{safe}"[:96]

    @staticmethod
    def _notif_title(task_name: str, mode: str, task_type: str = "gallery") -> str:
        clean = str(task_name or "备份任务").strip()
        if mode == "verify":
            return f"完整性校验：{clean}"[:120]
        if mode == "repair":
            return f"异常补拉：{clean}"[:120]
        if mode == "retry_failed":
            return f"失败重试：{clean}"[:120]
        if mode == "rebuild_sync":
            return f"原位重建：{clean}"[:120]
        if mode == "resolve_conflicts":
            return f"处理重建冲突：{clean}"[:120]
        prefix_map = {
            "gallery": "云相册备份",
            "recorder": "云录音备份",
            "drive": "云盘备份",
            "note": "云笔记备份",
            "contact": "通讯录备份",
            "sms": "短信备份",
            "calllog": "通话记录备份",
        }
        prefix = prefix_map.get(task_type, "小米云备份")
        return f"{prefix}：{clean}"[:120]

    def _notify_queued(self, task_id: str, task_name: str, mode: str, task_type: str = "gallery") -> None:
        if self._notifier is None:
            return
        try:
            self._notifier.upsert(
                self._notif_id(task_id, mode),
                title=self._notif_title(task_name, mode, task_type),
                status="queued",
                stage="排队等待执行",
                progress_mode="indeterminate",
                detail="已加入全局串行队列，等待前面任务完成",
            )
        except Exception:
            pass

    def _notify_running(
        self,
        task_id: str,
        task_name: str,
        mode: str,
        *,
        task_type: str = "gallery",
        stage: str,
        detail: str,
        percent: float | None = None,
    ) -> None:
        if self._notifier is None:
            return
        try:
            eff_mode = "determinate" if isinstance(percent, (int, float)) else "indeterminate"
            self._notifier.upsert(
                self._notif_id(task_id, mode),
                title=self._notif_title(task_name, mode, task_type),
                status="running",
                stage=stage,
                progress_mode=eff_mode,
                percent=percent if eff_mode == "determinate" else None,
                detail=detail,
            )
        except Exception:
            pass

    def _notify_terminal(
        self,
        task_id: str,
        task_name: str,
        mode: str,
        trigger_type: str,
        *,
        task_type: str = "gallery",
        status: str,
        downloaded: int,
        failed: int,
        message: str,
    ) -> None:
        if self._notifier is None:
            return
        nid = self._notif_id(task_id, mode)
        title = self._notif_title(task_name, mode, task_type)
        try:
            if status == "succeeded":
                if mode == "sync" and trigger_type in ("schedule", "realtime") and downloaded == 0 and failed == 0:
                    self._notifier.remove(nid)
                    return
                self._notifier.upsert(
                    nid,
                    title=title,
                    status="succeeded",
                    stage="已完成",
                    progress_mode="determinate",
                    percent=100.0,
                    detail=message,
                )
            elif status == "cancelled":
                self._notifier.remove(nid)
            else:
                stage_map = {
                    "partial": "部分失败",
                    "auth_expired": "登录已过期",
                    "e2ee_required": "需解锁 E2EE",
                }
                self._notifier.upsert(
                    nid,
                    title=title,
                    status="failed",
                    stage=stage_map.get(status, "执行失败"),
                    progress_mode="indeterminate",
                    detail=message,
                    error=message,
                )
        except Exception:
            pass

    def _notify_remove(self, task_id: str, mode: str) -> None:
        if self._notifier is None:
            return
        try:
            self._notifier.remove(self._notif_id(task_id, mode))
        except Exception:
            pass

    def _remove_task_notifications(self, task_id: str) -> None:
        # Sync, rebuild and conflict resolution share the same task notification.
        for mode in ("sync", "verify", "local_only"):
            self._notify_remove(task_id, mode)

    def _save_config_locked(self) -> None:
        atomic_write_private_json(
            self._config_path,
            {
                "schemaVersion": 1,
                "runHistoryLimit": self._run_history_limit,
                "accounts": self._accounts_meta,
                "tasks": self._tasks,
            },
            mode=0o600,
        )

    def _save_secrets_locked(self) -> None:
        atomic_write_private_json(
            self._secrets_path,
            {
                "schemaVersion": 1,
                "sessions": self._sessions,
                "e2eeKeys": self._e2ee_keys,
            },
            mode=0o600,
        )

    def _get_client(self, account_id: str) -> MiCloudClient:
        with self._lock:
            if account_id not in self._accounts_meta:
                raise MiCloudError("ACCOUNT_NOT_FOUND", "指定的小米账号不存在", 404)
            client = self._clients.get(account_id)
            if client is None:
                session = self._sessions.get(account_id) or {}
                if not session:
                    raise MiCloudError("AUTH_EXPIRED", "账号凭据缺失，请重新登录", 401)

                client_ref: list[MiCloudClient] = []

                def _on_change(updated_session: dict[str, Any], aid: str = account_id) -> None:
                    with self._lock:
                        if not client_ref or aid not in self._accounts_meta or self._clients.get(aid) is not client_ref[0]:
                            return
                        self._sessions[aid] = copy.deepcopy(updated_session)
                        self._save_secrets_locked()

                client = self._client_factory(copy.deepcopy(session), _on_change)
                client_ref.append(client)
                self._clients[account_id] = client
            return client

    def _rebuild_source(self, task, **kwargs):
        kind = task["taskType"]
        builder = (drive_rebuild_source if kind == "drive" else
                   media_rebuild_source if kind in ("gallery", "recorder") else structured_rebuild_source)
        return builder(self, task, **kwargs)

    def _get_ledger(self, account_id: str) -> AccountLedger:
        with self._lock:
            if account_id not in self._accounts_meta:
                raise MiCloudError("ACCOUNT_NOT_FOUND", "指定的小米账号不存在", 404)
            ledger = self._ledgers.get(account_id)
            if ledger is None:
                if not _SAFE_ID_RE.fullmatch(account_id):
                    raise MiCloudError("ACCOUNT_INVALID", "账号 ID 格式无效", 400)
                ledger = AccountLedger(self._ledgers_dir / f"{account_id}.db")
                # A new service's first opening cannot have an active run on
                # this connection yet. Recover only stale history, not counts.
                ledger.recover_interrupted_runs()
                self._ledgers[account_id] = ledger
            return ledger

    def _gallery_key_map(self, account_id: str) -> dict[int, str]:
        with self._lock:
            bundle = self._e2ee_keys.get(account_id) or {}
            out: dict[int, str] = {}
            for entry in bundle.get("gallery") or []:
                try:
                    out[int(entry["appKeyVersion"])] = str(entry["appKey"])
                except (KeyError, TypeError, ValueError):
                    continue
            return out

    def _micloud_key_map(self, account_id: str) -> dict[int, str]:
        with self._lock:
            bundle = self._e2ee_keys.get(account_id) or {}
            out: dict[int, str] = {}
            for entry in bundle.get("micloud") or []:
                try:
                    out[int(entry["appKeyVersion"])] = str(entry["appKey"])
                except (KeyError, TypeError, ValueError):
                    continue
            return out

    def _local_max_appkey_ver(self, account_id: str) -> int | None:
        keys = self._gallery_key_map(account_id)
        if not keys:
            return None
        return max(keys.keys())

    def _public_account_view(self, account_id: str) -> dict[str, Any]:
        meta = self._accounts_meta[account_id]
        e2ee_status = str(meta.get("e2eeStatus") or "unknown")
        server_max_raw = meta.get("maxAppKeyVersion")
        server_max = int(server_max_raw) if isinstance(server_max_raw, (int, str)) and str(server_max_raw).isdigit() else None
        local_max = self._local_max_appkey_ver(account_id)
        if e2ee_status == "open":
            unlocked = local_max is not None and (server_max is None or local_max >= server_max)
        elif e2ee_status in ("close", "closed"):
            unlocked = True
        else:
            unlocked = False
        has_realtime_task = any(
            str(t.get("accountId") or "") == account_id
            and str(t.get("taskType") or "gallery") in TASK_TYPE_WATERMARKS
            and bool(t.get("enabled", True))
            and bool(t.get("realtimeEnabled", False))
            for t in self._tasks.values()
        )
        acct_status = str(meta.get("status") or "ok")
        rt_snap = self._realtime.status_for(account_id)
        if acct_status == "auth_expired" and has_realtime_task:
            rt_status = "auth_expired"
        else:
            rt_status = str(rt_snap.get("status") or "disabled")
        return {
            "accountId": account_id,
            "maskedUserId": mask_user_id(meta.get("userId")),
            "nickname": str(meta.get("nickname") or f"小米账号 {mask_user_id(meta.get('userId'))}"),
            "status": acct_status,
            "loginMethod": str(meta.get("loginMethod") or "qr"),
            "quotaUsedBytes": meta.get("quotaUsedBytes"),
            "quotaTotalBytes": meta.get("quotaTotalBytes"),
            "quotaLevel": str(meta.get("quotaLevel") or ""),
            "quotaStatus": str(meta.get("quotaStatus") or ""),
            "e2eeStatus": e2ee_status,
            "e2eeUnlocked": unlocked,
            "maxAppKeyVersion": str(server_max) if server_max is not None else None,
            "localMaxAppKeyVersion": str(local_max) if local_max is not None else None,
            "lastCheckAt": meta.get("lastCheckAt"),
            "lastError": str(meta.get("lastError") or ""),
            "realtimeStatus": rt_status,
            "realtimeLastEventAt": rt_snap.get("lastEventAt"),
        }

    def _snapshot_queue(self) -> tuple[str | None, dict[str, Any] | None, list[str]]:
        with self._queue_cond:
            active = self._active_job
            active_tid = str(active["taskId"]) if active is not None else None
            active_progress = dict(active["progress"]) if active is not None else None
            queued_ids = [str(j["taskId"]) for j in self._queue]
        return active_tid, active_progress, queued_ids

    def _public_task_view(
        self,
        task_id: str,
        *,
        queue_snapshot: tuple[str | None, dict[str, Any] | None, list[str]] | None = None,
    ) -> dict[str, Any]:
        t = self._tasks[task_id]
        account_id = str(t.get("accountId") or "")
        synced_count = 0
        failed_count = 0
        last_verify_summary: dict[str, Any] | None = None
        if account_id in self._accounts_meta:
            try:
                ledger = self._get_ledger(account_id)
                synced_count = ledger.count_synced(task_id)
                failed_count = ledger.count_failed(task_id)
                last_verify_summary = ledger.get_verify_report(task_id, include_items=False)
            except Exception:
                pass
        active_tid, active_progress, queued_ids = queue_snapshot or self._snapshot_queue()
        blocked_code, blocked_reason = self._compute_task_block_locked(task_id)
        runtime_state = "idle"
        progress: dict[str, Any] | None = None
        if active_tid == task_id:
            runtime_state = "running"
            progress = dict(active_progress) if active_progress is not None else None
        elif task_id in queued_ids:
            runtime_state = "queued"
        task_type = str(t.get("taskType") or "gallery")
        if task_type not in VALID_TASK_TYPES:
            task_type = "gallery"
        default_preset = "category_ym" if task_type == "recorder" else "album_flat"
        return {
            "id": task_id,
            "name": str(t.get("name") or ""),
            "accountId": account_id,
            "accountLabel": (
                self._public_account_view(account_id)["nickname"]
                if account_id in self._accounts_meta
                else "已移除账号"
            ),
            "taskType": task_type,
            "targetDir": str(t.get("targetDir") or ""),
            "selectedAlbumIds": (
                [str(a) for a in (t.get("selectedAlbumIds") or []) if str(a) != PRIVATE_ALBUM_ID]
                if task_type == "gallery"
                else []
            ),
            "selectedSharedAlbumIds": (
                [str(a) for a in (t.get("selectedSharedAlbumIds") or [])]
                if task_type == "gallery"
                else []
            ),
            "selectedCategories": (
                [c for c in VALID_RECORDER_CATEGORIES if c in set(t.get("selectedCategories") or [])]
                if task_type == "recorder"
                else []
            ),
            "includePrivateAlbum": bool(t.get("includePrivateAlbum")) if task_type == "gallery" else False,
            "privateParentPath": str(t.get("privateParentPath") or "") if task_type in ("gallery", "note") else "",
            "privateFolderName": str(t.get("privateFolderName") or "") if task_type in ("gallery", "note") else "",
            "privateHideDot": bool(t.get("privateHideDot", True)) if task_type in ("gallery", "note") else True,
            "privateEffectivePath": str(t.get("privateEffectivePath") or "") if task_type in ("gallery", "note") else "",
            "dirPreset": str(t.get("dirPreset") or default_preset),
            "mediaFilter": str(t.get("mediaFilter") or "all") if task_type == "gallery" else "all",
            "xmpSidecar": bool(t.get("xmpSidecar", False)) if task_type == "gallery" else False,
            "metadataSidecar": bool(t.get("metadataSidecar", False)) if task_type == "recorder" else False,
            "audioTagBackfillMp3": bool(t.get("audioTagBackfillMp3", False)) if task_type == "recorder" else False,
            "schedule": str(t.get("schedule") or "manual"),
            "dailyTime": str(t.get("dailyTime") or "03:00"),
            "speedLimitKBps": int(t.get("speedLimitKBps") or 0),
            "exifBackfillJpeg": bool(t.get("exifBackfillJpeg", False)) if task_type == "gallery" else False,
            "realtimeEnabled": (
                bool(t.get("realtimeEnabled", False)) if task_type in TASK_TYPE_WATERMARKS else False
            ),
            "driveScope": str(t.get("driveScope") or "all") if task_type == "drive" else "all",
            "selectedDriveFolderIds": (
                [str(fid) for fid in (t.get("selectedDriveFolderIds") or []) if str(fid).strip()]
                if task_type == "drive"
                else []
            ),
            "includeDriveRootFiles": bool(t.get("includeDriveRootFiles", True)) if task_type == "drive" else False,
            "driveSyncMode": str(t.get("driveSyncMode") or "smart") if task_type == "drive" else "smart",
            "includeTodo": bool(t.get("includeTodo", True)) if task_type == "note" else False,
            "noteArchiveHistory": bool(t.get("noteArchiveHistory", True)) if task_type == "note" else False,
            "includePrivateNotes": bool(t.get("includePrivateNotes", False)) if task_type == "note" else False,
            "contactSnapshotRetention": int(t.get("contactSnapshotRetention") or 0) if task_type == "contact" else 0,
            "smsIncludeLocked": bool(t.get("smsIncludeLocked", True)) if task_type == "sms" else False,
            "smsExportMarkdown": bool(t.get("smsExportMarkdown", True)) if task_type == "sms" else False,
            "smsExportCsv": bool(t.get("smsExportCsv", True)) if task_type == "sms" else False,
            "smsLookupContacts": bool(t.get("smsLookupContacts", True)) if task_type == "sms" else False,
            "calllogExportCsv": bool(t.get("calllogExportCsv", True)) if task_type == "calllog" else False,
            "calllogLookupContacts": bool(t.get("calllogLookupContacts", True)) if task_type == "calllog" else False,
            "enabled": bool(t.get("enabled", True)),
            "rebuildPending": bool(t.get("rebuildPending")),
            "syncedCount": synced_count,
            "failedCount": failed_count,
            "lastVerifySummary": last_verify_summary,
            "lastRunAt": t.get("lastRunAt"),
            "lastRunStatus": str(t.get("lastRunStatus") or ""),
            "lastRunMessage": str(t.get("lastRunMessage") or ""),
            "blockedCode": blocked_code,
            "blockedReason": blocked_reason,
            "runtimeState": runtime_state,
            "progress": progress,
        }

    # ------------------------------------------------------------------
    # State & Queries
    # ------------------------------------------------------------------

    def get_run_history_limit(self) -> int:
        with self._lock:
            return self._run_history_limit

    def _prune_runs_to_limit(self, limit: int) -> int:
        eff_limit = max(1, min(int(limit), max(ALLOWED_RUN_HISTORY_LIMITS)))
        with self._lock:
            account_ids = list(self._accounts_meta.keys())
        headers: list[tuple[int, int, str, str, str]] = []
        for aid in account_ids:
            try:
                for started_at, rid, run_id, status in self._get_ledger(aid).list_run_headers():
                    headers.append((started_at, rid, aid, run_id, status))
            except Exception:
                continue
        headers.sort(key=lambda item: (item[0], item[2], item[1], item[3]), reverse=True)
        drop_by_account: dict[str, list[str]] = {}
        for idx, (_started_at, _rid, aid, run_id, status) in enumerate(headers):
            if idx < eff_limit or status == "running":
                continue
            drop_by_account.setdefault(aid, []).append(run_id)
        deleted = 0
        for aid, drop_ids in drop_by_account.items():
            try:
                deleted += self._get_ledger(aid).delete_runs_by_ids(drop_ids)
            except Exception:
                continue
        return deleted

    def set_run_history_limit(self, limit: Any) -> dict[str, Any]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit not in ALLOWED_RUN_HISTORY_LIMITS:
            raise MiCloudError(
                "INVALID_RUN_HISTORY_LIMIT",
                "运行记录保留条数仅支持 30、50 或 100",
                400,
            )
        with self._lock:
            self._run_history_limit = limit
            self._save_config_locked()
        deleted_count = self._prune_runs_to_limit(limit)
        runs = self.list_runs(limit=limit)
        return {
            "runHistoryLimit": limit,
            "deletedCount": deleted_count,
            "recentRuns": runs,
        }

    def get_state(self) -> dict[str, Any]:
        with self._lock:
            snap = self._snapshot_queue()
            accounts = [self._public_account_view(aid) for aid in sorted(self._accounts_meta)]
            tasks = [self._public_task_view(tid, queue_snapshot=snap) for tid in sorted(self._tasks)]
            active_task_id = snap[0]
            queued_task_ids = snap[2]
            run_history_limit = self._run_history_limit
        runs = self.list_runs(limit=run_history_limit)
        return {
            "defaultDataRoot": self.sandbox.default_logical_root,
            "inPlaceRebuildAvailable": True,
            "runHistoryLimit": run_history_limit,
            "queue": {
                "activeTaskId": active_task_id,
                "queuedTaskIds": queued_task_ids,
            },
            "accounts": accounts,
            "tasks": tasks,
            "recentRuns": runs,
        }

    def get_tasks_state(self) -> dict[str, Any]:
        with self._lock:
            snap = self._snapshot_queue()
            tasks = [self._public_task_view(tid, queue_snapshot=snap) for tid in sorted(self._tasks)]
            active_task_id = snap[0]
            queued_task_ids = snap[2]
        return {
            "defaultDataRoot": self.sandbox.default_logical_root,
            "inPlaceRebuildAvailable": True,
            "queue": {
                "activeTaskId": active_task_id,
                "queuedTaskIds": queued_task_ids,
            },
            "tasks": tasks,
        }

    def get_accounts_state(self) -> dict[str, Any]:
        with self._lock:
            accounts = [self._public_account_view(aid) for aid in sorted(self._accounts_meta)]
        return {
            "accounts": accounts,
        }

    def defer_update(self) -> tuple[bool, str]:
        with self._queue_cond:
            if self._active_job is not None:
                return True, "正在执行小米云备份任务"
        return False, ""

    # ------------------------------------------------------------------
    # Account Auth & E2EE
    # ------------------------------------------------------------------

    def _retire_client(self, client: MiCloudClient | None) -> None:
        if client is None:
            return
        with self._lock:
            if any(current is client for current in self._clients.values()):
                return
        # Pool.close() retires idle sockets only; a request already using the
        # old client can finish, and later requests fall back to unpooled HTTP.
        close_fn = getattr(client, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass

    def _finalize_login(self, session: dict[str, Any], relogin_account_id: str | None) -> dict[str, Any]:
        mode = session.get("loginMethod") or "unknown"
        user_id = str(session.get("userId") or "").strip()
        log_login_stage(
            self.logger, mode=mode, stage="finalize_begin", outcome="started",
            identity_present=bool(user_id), relogin_requested=bool(relogin_account_id),
            pass_credential_present=bool((session.get("accountCookies") or {}).get("passToken")),
            cloud_credential_present=bool((session.get("cloudCookies") or {}).get("serviceToken")),
        )
        if not user_id:
            raise MiCloudError("AUTH_MISSING_USER", "登录响应缺少 userId", 502)

        with self._lock:
            existing_id: str | None = None
            if relogin_account_id:
                if relogin_account_id not in self._accounts_meta:
                    raise MiCloudError("ACCOUNT_NOT_FOUND", "要重新登录的账号不存在", 404)
                expected_uid = str((self._accounts_meta[relogin_account_id]).get("userId") or "").strip()
                if expected_uid and expected_uid != user_id:
                    raise MiCloudError(
                        "RELOGIN_USER_MISMATCH",
                        "重新登录的小米账号与原账号不一致，请使用原账号登录",
                        409,
                    )
                existing_id = relogin_account_id
            if existing_id is None:
                for aid, meta in self._accounts_meta.items():
                    if str(meta.get("userId") or "") == user_id:
                        existing_id = aid
                        break
            account_id = existing_id or f"mi_{uuid.uuid4().hex[:12]}"
            # Preserve existing trust_device_auth_token on re-login of the same user.
            if existing_id:
                prev_cc = (self._sessions.get(existing_id) or {}).get("cloudCookies") or {}
                prev_trust = str(prev_cc.get("trust_device_auth_token") or "")
                if prev_trust and str((self._accounts_meta.get(existing_id) or {}).get("userId")) == user_id:
                    session.setdefault("cloudCookies", {})
                    session["cloudCookies"].setdefault("trust_device_auth_token", prev_trust)

        client_ref: list[MiCloudClient] = []

        def _persist_cb(updated: dict[str, Any], aid: str = account_id) -> None:
            with self._lock:
                if not client_ref or aid not in self._accounts_meta or self._clients.get(aid) is not client_ref[0]:
                    return
                self._sessions[aid] = copy.deepcopy(updated)
                self._save_secrets_locked()

        client = self._client_factory(copy.deepcopy(session), _persist_cb)
        client_ref.append(client)
        old_client: MiCloudClient | None = None
        adopted = False
        try:
            if not (session.get("cloudCookies") or {}).get("serviceToken"):
                renew = client.silent_renew(force=True)
                renew_ok = bool(renew.get("ok"))
                log_login_stage(
                    self.logger, mode=mode, stage="cloud_renew", outcome="ok" if renew_ok else "failed",
                    renew_required=True, cloud_credential_present=renew_ok,
                    err_code=None if renew_ok else ("NETWORK_ERROR" if renew.get("kind") == "network_error" else "AUTH_RENEW_FAILED"),
                )
                if not renewal_succeeded(renew):
                    reason = renew.get("reason")
                    if reason == "pass_token_expired":
                        msg = "导入的 passToken 已被小米判定失效（EXPIRED），请重新登录小米账号获取最新 passToken，或改用扫码、跳转或密码登录"
                    elif reason == "twofa_required":
                        msg = "小米账号要求二次安全验证，无法仅凭 passToken 静默换票，请改用扫码、跳转或账号密码登录"
                    else:
                        msg = "无法使用 passToken 换取小米云访问凭据，请检查网络或重新登录"
                    raise MiCloudError("AUTH_RENEW_FAILED", msg, 401)
            try:
                chk = client.common_check()
            except MiCloudError as exc:
                log_login_stage(self.logger, mode=mode, stage="cloud_check", outcome="failed", err_code=exc.code)
                raise
            check_ok = chk.get("http") == 200 and chk.get("code") == 0
            retryable_check = is_retryable_login_http(chk.get("http"))
            log_login_stage(
                self.logger, mode=mode, stage="cloud_check", outcome="ok" if check_ok else "failed",
                http=chk.get("http"), mi_code=chk.get("code"),
                err_code=None if check_ok else ("NETWORK_ERROR" if retryable_check else "AUTH_CHECK_FAILED"),
            )
            if not check_ok:
                if retryable_check:
                    raise MiCloudError("NETWORK_ERROR", "小米云会话校验服务暂时不可用，请稍后重试", 502)
                raise MiCloudError("AUTH_CHECK_FAILED", f"小米云会话校验失败（HTTP {chk.get('http')}, code={chk.get('code')}）", 401)

            info = fetch_profile_and_quota(client)
            enc_status = "unknown"
            max_ver: str | None = None
            try:
                enc_info = E2eeClient(client).get_enc_info()
                enc_status = str(enc_info.get("e2eeStatus") or "unknown")
                raw_mv = (enc_info.get("maxAppkey") or {}).get("appKeyVersion")
                if raw_mv is not None:
                    max_ver = str(raw_mv)
            except Exception:
                pass

            final_session = (
                client.session_snapshot()
                if hasattr(client, "session_snapshot")
                else copy.deepcopy(getattr(client, "session", session))
            )
            with self._lock:
                # A background login callback may outlive its auth manager.
                if self._stop_event.is_set():
                    raise MiCloudError("SERVICE_STOPPING", "服务正在停止，请稍后重试", 503)
                # Account state may have changed while Xiaomi checked the session.
                if existing_id and existing_id not in self._accounts_meta:
                    raise MiCloudError("ACCOUNT_NOT_FOUND", "登录期间该账号已被删除，本次登录未保存", 404)
                if not existing_id and any(str(meta.get("userId") or "") == user_id for meta in self._accounts_meta.values()):
                    raise MiCloudError("ACCOUNT_ALREADY_EXISTS", "该账号已由另一登录请求添加，本次登录未覆盖它", 409)
                self._sessions[account_id] = final_session
                old_client = self._clients.get(account_id)
                self._clients[account_id] = client
                adopted = True
                self._session_gens[account_id] = self._session_gens.get(account_id, 0) + 1
                prev_meta = self._accounts_meta.get(account_id) or {}
                self._accounts_meta[account_id] = {
                    "accountId": account_id,
                    "userId": user_id,
                    "nickname": info["nickname"] or prev_meta.get("nickname") or f"小米账号 {mask_user_id(user_id)}",
                    "loginMethod": str(session.get("loginMethod") or "qr"),
                    "status": "ok",
                    "quotaUsedBytes": info["quotaUsedBytes"],
                    "quotaTotalBytes": info["quotaTotalBytes"],
                    "quotaLevel": info["quotaLevel"],
                    "quotaStatus": info["quotaStatus"],
                    "e2eeStatus": enc_status,
                    "maxAppKeyVersion": max_ver,
                    "lastCheckAt": _now_ts(),
                    "lastError": "",
                }
                self._save_config_locked()
                self._save_secrets_locked()
        finally:
            self._retire_client(old_client if adopted else client)
        self._reconcile_realtime()
        with self._lock:
            view = self._public_account_view(account_id)
        log_login_stage(self.logger, mode=mode, stage="finalize_done", outcome="ok")
        return view

    def qr_login_start(self, relogin_account_id: str | None = None) -> dict[str, Any]:
        dev_id = None
        if relogin_account_id and relogin_account_id in self._sessions:
            dev_id = str(self._sessions[relogin_account_id].get("deviceId") or "") or None
        return self._qr_manager.start(relogin_account_id=relogin_account_id, device_id=dev_id)

    def qr_login_status(self, flow_id: str) -> dict[str, Any]:
        return self._qr_manager.status(flow_id)

    def qr_login_cancel(self, flow_id: str) -> dict[str, Any]:
        self._qr_manager.cancel(flow_id)
        return {"cancelled": True}

    def password_login_start(self, payload: dict[str, Any]) -> dict[str, Any]:
        relogin_id = str(payload.get("reloginAccountId") or "").strip() or None
        dev_id = None
        if relogin_id and relogin_id in self._sessions:
            dev_id = str(self._sessions[relogin_id].get("deviceId") or "") or None
        return self._password_manager.start(
            str(payload.get("account") or ""),
            str(payload.get("password") or ""),
            captcha_code=str(payload.get("captchaCode") or ""),
            flow_id=str(payload.get("flowId") or "").strip() or None,
            relogin_account_id=relogin_id,
            device_id=dev_id,
        )

    def password_login_captcha_refresh(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._password_manager.refresh_captcha(str(payload.get("flowId") or "").strip())

    def password_login_verify(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._password_manager.verify_2fa(
            str(payload.get("flowId") or "").strip(),
            str(payload.get("code") or "").strip(),
        )

    def password_login_twofa_select(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._password_manager.select_2fa_channel(
            str(payload.get("flowId") or "").strip(),
            str(payload.get("channel") or "").strip(),
        )

    def password_login_twofa_status(self, flow_id: str) -> dict[str, Any]:
        return self._password_manager.twofa_status(flow_id)

    def password_login_cancel(self, flow_id: str) -> dict[str, Any]:
        self._password_manager.cancel(flow_id)
        return {"cancelled": True}

    def import_credentials(self, payload: dict[str, Any]) -> dict[str, Any]:
        relogin_id = str(payload.get("reloginAccountId") or "").strip() or None
        session = parse_curl_or_manual_credentials(payload)
        acct = self._finalize_login(session, relogin_id)
        return {"account": acct}

    def refresh_account(self, account_id: str) -> dict[str, Any]:
        client = self._get_client(account_id)
        try:
            client.send_auto_renewal()
            info = fetch_profile_and_quota(client)
            enc_info = E2eeClient(client).get_enc_info()
            enc_status = str(enc_info.get("e2eeStatus") or "unknown")
            raw_mv = (enc_info.get("maxAppkey") or {}).get("appKeyVersion")
            with self._lock:
                meta = self._accounts_meta[account_id]
                was_expired = str(meta.get("status") or "") == "auth_expired"
                rt_expired = str(self._realtime.status_for(account_id).get("status") or "") == "auth_expired"
                meta["nickname"] = info["nickname"] or meta.get("nickname") or ""
                meta["quotaUsedBytes"] = info["quotaUsedBytes"]
                meta["quotaTotalBytes"] = info["quotaTotalBytes"]
                meta["quotaLevel"] = info["quotaLevel"]
                meta["quotaStatus"] = info["quotaStatus"]
                meta["e2eeStatus"] = enc_status
                meta["maxAppKeyVersion"] = str(raw_mv) if raw_mv is not None else None
                meta["status"] = "ok"
                meta["lastCheckAt"] = _now_ts()
                meta["lastError"] = ""
                if was_expired or rt_expired:
                    self._session_gens[account_id] = self._session_gens.get(account_id, 0) + 1
                self._album_cache.pop(account_id, None)
                self._recorder_summary_cache.pop(account_id, None)
                self._drive_folders_cache.pop(account_id, None)
                self._note_summary_cache.pop(account_id, None)
                self._save_config_locked()
            self._reconcile_realtime()
            with self._lock:
                return {"account": self._public_account_view(account_id)}
        except (MiCloudError, E2eeError) as exc:
            if exc.code == "AUTH_EXPIRED":
                self._mark_account_auth_expired(account_id, str(exc))
            else:
                with self._lock:
                    if account_id in self._accounts_meta:
                        meta = self._accounts_meta[account_id]
                        meta["status"] = "error"
                        meta["lastError"] = str(exc)
                        meta["lastCheckAt"] = _now_ts()
                        self._save_config_locked()
            raise

    def _wait_tasks_idle(
        self,
        task_ids: set[str],
        *,
        account_id: str | None = None,
        timeout: float = 15.0,
    ) -> bool:
        """Wait until none of the matching tasks/account are actively running.

        Caller MUST NOT hold self._lock.
        """
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._queue_cond:
            while True:
                active = self._active_job
                if active is None:
                    return True
                active_tid = str(active.get("taskId") or "")
                active_aid = str(active.get("accountId") or "")
                if active_tid not in task_ids and (account_id is None or active_aid != account_id):
                    return True
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._queue_cond.wait(timeout=remaining)

    def _wait_task_idle(self, task_id: str, timeout: float = 15.0) -> bool:
        return self._wait_tasks_idle({task_id}, timeout=timeout)

    def delete_account(self, account_id: str, *, delete_tasks: bool = True, wait_timeout: float = 15.0) -> dict[str, Any]:
        with self._lock:
            if account_id not in self._accounts_meta:
                raise MiCloudError("ACCOUNT_NOT_FOUND", "指定的小米账号不存在", 404)
            acct_task_ids = [tid for tid, t in self._tasks.items() if t.get("accountId") == account_id]
        acct_task_set = set(acct_task_ids)
        # Stop queued/active jobs outside self._lock and wait for worker exit.
        with self._queue_cond:
            self._pending_realtime_tasks.difference_update(acct_task_set)
            self._queue = collections.deque(
                j
                for j in self._queue
                if str(j.get("accountId") or "") != account_id and str(j.get("taskId") or "") not in acct_task_set
            )
            if self._active_job is not None and (
                str(self._active_job.get("accountId") or "") == account_id
                or str(self._active_job.get("taskId") or "") in acct_task_set
            ):
                self._active_job["cancel"].set()
        if not self._wait_tasks_idle(acct_task_set, account_id=account_id, timeout=wait_timeout):
            raise MiCloudError("TASK_STOPPING", "该账号仍有正在停止中的备份任务，请稍后重试", 409)

        retired_client: MiCloudClient | None = None
        try:
            with self._lock:
                with self._queue_cond:
                    current_task_ids = [tid for tid, t in self._tasks.items() if t.get("accountId") == account_id]
                    current_task_set = set(current_task_ids)
                    if self._active_job is not None and (
                        str(self._active_job.get("accountId") or "") == account_id
                        or str(self._active_job.get("taskId") or "") in current_task_set
                    ):
                        raise MiCloudError("TASK_STOPPING", "该账号仍有正在停止中的备份任务，请稍后重试", 409)
                    self._pending_realtime_tasks.difference_update(current_task_set)
                    self._queue = collections.deque(
                        j
                        for j in self._queue
                        if str(j.get("accountId") or "") != account_id
                        and str(j.get("taskId") or "") not in current_task_set
                    )
                    if delete_tasks:
                        for tid in current_task_ids:
                            self._tasks.pop(tid, None)
                    else:
                        now_ts = _now_ts()
                        for tid in current_task_ids:
                            if tid in self._tasks:
                                self._tasks[tid]["enabled"] = False
                                self._tasks[tid]["updatedAt"] = now_ts
                                self._tasks[tid].pop("rebuildCommittedTask", None)
                                self._tasks[tid].pop("rebuildPending", None)
                    self._accounts_meta.pop(account_id, None)
                self._sessions.pop(account_id, None)
                self._e2ee_keys.pop(account_id, None)
                retired_client = self._clients.pop(account_id, None)
                self._album_cache.pop(account_id, None)
                self._recorder_summary_cache.pop(account_id, None)
                self._drive_folders_cache.pop(account_id, None)
                self._note_summary_cache.pop(account_id, None)
                self._session_gens.pop(account_id, None)
                ledger = self._ledgers.pop(account_id, None)
                if ledger is not None:
                    ledger.close()
                db_file = self._ledgers_dir / f"{account_id}.db"
                if db_file.exists():
                    try:
                        db_file.unlink()
                    except OSError:
                        pass
                self._save_config_locked()
                self._save_secrets_locked()
        finally:
            self._retire_client(retired_client)
        for tid in current_task_ids:
            self._remove_task_notifications(tid)
        self._reconcile_realtime()
        return {"deleted": True, "deletedTaskIds": current_task_ids if delete_tasks else []}

    def e2ee_push(self, account_id: str) -> dict[str, Any]:
        client = self._get_client(account_id)
        E2eeClient(client).push_captcha()
        return {"pushed": True}

    def e2ee_unlock(self, account_id: str, code: str) -> dict[str, Any]:
        client = self._get_client(account_id)
        with self._lock:
            user_id = str(self._accounts_meta[account_id].get("userId") or "")
        result = E2eeClient(client).unlock_with_captcha(user_id, code)
        with self._lock:
            self._e2ee_keys[account_id] = {
                "zone": result.get("zone"),
                "maxAppKeyVersion": result.get("maxAppKeyVersion"),
                "fetchedAt": _now_ts(),
                "gallery": result.get("gallery") or [],
                "micloud": result.get("micloud") or [],
            }
            meta = self._accounts_meta[account_id]
            meta["e2eeStatus"] = result.get("e2eeStatus") or "open"
            if result.get("maxAppKeyVersion") is not None:
                meta["maxAppKeyVersion"] = str(result["maxAppKeyVersion"])
            meta["lastError"] = ""
            meta["lastCheckAt"] = _now_ts()
            self._save_secrets_locked()
            self._save_config_locked()
            view = self._public_account_view(account_id)
        self._log(logging.INFO, "e2ee_unlocked", account_id=account_id)
        return {"account": view}

    def get_albums(self, account_id: str, *, refresh: bool = False) -> dict[str, Any]:
        with self._lock:
            cached = self._album_cache.get(account_id)
        if cached and not refresh and (time.time() - cached["fetchedAt"]) < 120:
            return {
                "albums": cached["albums"],
                "privateAlbum": cached["privateAlbum"],
                "cached": True,
            }
        client = self._get_client(account_id)
        data = list_albums(client)
        with self._lock:
            self._album_cache[account_id] = {
                "fetchedAt": time.time(),
                "albums": data["albums"],
                "privateAlbum": data["privateAlbum"],
            }
        return {
            "albums": data["albums"],
            "privateAlbum": data["privateAlbum"],
            "cached": False,
        }

    def get_recorder_summary(self, account_id: str, *, refresh: bool = False) -> dict[str, Any]:
        with self._lock:
            cached = self._recorder_summary_cache.get(account_id)
        if cached and not refresh and (time.time() - cached["fetchedAt"]) < 300:
            return {
                "totalCount": cached["totalCount"],
                "categories": cached["categories"],
                "cached": True,
            }
        client = self._get_client(account_id)
        data = summarize_recordings(client)
        with self._lock:
            self._recorder_summary_cache[account_id] = {
                "fetchedAt": time.time(),
                "totalCount": data["totalCount"],
                "categories": data["categories"],
            }
        return {
            "totalCount": data["totalCount"],
            "categories": data["categories"],
            "cached": False,
        }

    def get_drive_folders(self, account_id: str, *, refresh: bool = False) -> dict[str, Any]:
        with self._lock:
            cached = self._drive_folders_cache.get(account_id)
        if cached and not refresh and (time.time() - cached["fetchedAt"]) < 300:
            return {
                "folders": cached["folders"],
                "rootFileCount": cached["rootFileCount"],
                "totalRootCount": cached["totalRootCount"],
                "cached": True,
            }
        client = self._get_client(account_id)
        data = list_drive_root_summary(client)
        with self._lock:
            self._drive_folders_cache[account_id] = {
                "fetchedAt": time.time(),
                "folders": data["folders"],
                "rootFileCount": data["rootFileCount"],
                "totalRootCount": data["totalRootCount"],
            }
        return {
            "folders": data["folders"],
            "rootFileCount": data["rootFileCount"],
            "totalRootCount": data["totalRootCount"],
            "cached": False,
        }

    def get_note_summary(self, account_id: str, *, refresh: bool = False) -> dict[str, Any]:
        with self._lock:
            cached = self._note_summary_cache.get(account_id)
        if cached and not refresh and (time.time() - cached["fetchedAt"]) < 300:
            return {
                "noteCount": cached["noteCount"],
                "folderCount": cached["folderCount"],
                "privateNoteCount": cached["privateNoteCount"],
                "todoCount": cached["todoCount"],
                "folders": cached["folders"],
                "cached": True,
            }
        client = self._get_client(account_id)
        data = summarize_notes(client)
        with self._lock:
            self._note_summary_cache[account_id] = {
                "fetchedAt": time.time(),
                "noteCount": data["noteCount"],
                "folderCount": data["folderCount"],
                "privateNoteCount": data["privateNoteCount"],
                "todoCount": data["todoCount"],
                "folders": data["folders"],
            }
        return {
            **data,
            "cached": False,
        }

    # ------------------------------------------------------------------
    # Storage Browsing (read-only) & Validated mkdir
    # ------------------------------------------------------------------

    def list_storage_dirs(self, parent: str = "") -> dict[str, Any]:
        target_logical = (parent or "").strip() or self.sandbox.default_logical_root
        canonical, host_dir = self.sandbox.normalize_logical_and_host_path(target_logical)
        dirs: list[str] = []
        if host_dir.is_dir():
            try:
                with os.scandir(host_dir) as it:
                    for entry in it:
                        if entry.name.startswith("."):
                            continue
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                dirs.append(f"{canonical.rstrip('/')}/{entry.name}")
                        except OSError:
                            continue
            except OSError:
                pass
        dirs.sort(key=str.lower)
        return {
            "root": self.sandbox.default_logical_root,
            "parent": canonical,
            "directories": dirs,
        }

    def create_storage_dir(self, parent: str, name: str) -> dict[str, Any]:
        canonical_parent, _ = self.sandbox.normalize_logical_and_host_path(parent or self.sandbox.default_logical_root)
        from hub.security import validate_subfolder_name

        safe_name = validate_subfolder_name(name)
        target_logical = f"{canonical_parent.rstrip('/')}/{safe_name}"
        final_logical, _ = self.sandbox.ensure_host_dir(target_logical, validate_new_segments=True)
        listing = self.list_storage_dirs(canonical_parent)
        return {
            "path": final_logical,
            "directories": listing["directories"],
        }

    # ------------------------------------------------------------------
    # Tasks CRUD
    # ------------------------------------------------------------------

    def save_task(self, payload: dict[str, Any], *, _start_rebuild: bool = False) -> dict[str, Any]:
        task_id = str(payload.get("id") or "").strip()
        is_new = not task_id
        if _start_rebuild and not is_new:
            raise MiCloudError("REBUILD_NEW_ONLY", "原位重建仅适用于新建任务", 400)
        if not is_new and not _SAFE_ID_RE.fullmatch(task_id):
            raise MiCloudError("TASK_INVALID_ID", "任务 ID 格式无效", 400)

        name = str(payload.get("name") or "").strip()
        if not name or len(name) > 80:
            raise MiCloudError("TASK_INVALID_NAME", "请填写 1 至 80 字的任务名称", 400)

        account_id = str(payload.get("accountId") or "").strip()
        with self._lock:
            if account_id not in self._accounts_meta:
                raise MiCloudError("ACCOUNT_NOT_FOUND", "请选择有效的小米账号", 400)

        task_type = str(payload.get("taskType") or "gallery").strip()
        if task_type not in VALID_TASK_TYPES:
            raise MiCloudError("TASK_TYPE_UNSUPPORTED", "不支持的任务类型", 400)

        target_dir_raw = str(payload.get("targetDir") or "").strip()
        if not target_dir_raw:
            raise MiCloudError("TASK_INVALID_TARGET", "请选择 NAS 备份目标目录", 400)
        # Validate targetDir WITHOUT creating it on disk during save.
        target_dir, _ = self.sandbox.normalize_logical_and_host_path(target_dir_raw)

        schedule = str(payload.get("schedule") or "manual").strip()
        if schedule not in VALID_SCHEDULES:
            raise MiCloudError("TASK_INVALID_SCHEDULE", "无效的定时策略", 400)

        daily_time = str(payload.get("dailyTime") or "03:00").strip()
        if schedule == "daily" and not _HHMM_RE.fullmatch(daily_time):
            raise MiCloudError("TASK_INVALID_TIME", "每日执行时间格式须为 HH:MM", 400)

        speed_limit = _task_limit(payload.get("speedLimitKBps"), 1048576, "TASK_INVALID_SPEED", "限速值（KB/s）")

        enabled = bool(payload.get("enabled", True))
        cursor_reset = False

        def previous_task_locked() -> dict[str, Any]:
            # Validation is repeated when committing because type-specific
            # parameter checks run outside the configuration lock.
            if account_id not in self._accounts_meta:
                raise MiCloudError("ACCOUNT_NOT_FOUND", "请选择有效的小米账号", 400)
            if is_new:
                return {}
            prev = self._tasks.get(task_id)
            if prev is None:
                raise MiCloudError("TASK_NOT_FOUND", "要更新的备份任务不存在", 404)
            if prev.get("rebuildReviewRequired"):
                raise MiCloudError("REBUILD_REVIEW_REQUIRED", "这是旧版离线样板留下的任务，不能启动或编辑。请保留本地文件并重新创建任务", 409)
            if str(prev.get("taskType") or "gallery") != task_type:
                raise MiCloudError("TASK_TYPE_IMMUTABLE", "编辑已有备份任务时不支持更换任务类型", 400)
            prev_aid = str(prev.get("accountId") or "")
            if prev_aid != account_id and prev_aid in self._accounts_meta:
                raise MiCloudError("TASK_ACCOUNT_IMMUTABLE", "编辑已有备份任务时不支持更换所属小米账号", 400)
            return prev

        with self._lock:
            prev_task = previous_task_locked()

        # Only type-specific validated options differ. Keep all common task
        # fields and root/ledger lifecycle checks in the single save path below.
        type_options: dict[str, Any]
        private_confirmed = False
        if task_type == "recorder":
            raw_cats = payload.get("selectedCategories")
            if raw_cats is None:
                selected_categories = list(VALID_RECORDER_CATEGORIES)
            elif isinstance(raw_cats, list):
                cat_set = {str(c).strip() for c in raw_cats if str(c).strip()}
                invalid_cats = sorted(cat_set - set(VALID_RECORDER_CATEGORIES))
                if invalid_cats:
                    raise MiCloudError("TASK_INVALID_CATEGORIES", "包含无效的录音分类", 400)
                selected_categories = [c for c in VALID_RECORDER_CATEGORIES if c in cat_set]
            else:
                raise MiCloudError("TASK_INVALID_CATEGORIES", "录音分类参数格式无效", 400)
            if not selected_categories:
                raise MiCloudError("TASK_NO_CATEGORIES", "请至少选择一个录音分类", 400)

            dir_preset = str(payload.get("dirPreset") or "category_ym").strip()
            if dir_preset not in VALID_RECORDER_DIR_PRESETS:
                raise MiCloudError("TASK_INVALID_PRESET", "无效的录音目录结构预设", 400)

            metadata_sidecar = bool(payload.get("metadataSidecar", False))
            audio_tag_backfill_mp3 = bool(payload.get("audioTagBackfillMp3", False))
            type_options = {
                "selectedCategories": selected_categories,
                "dirPreset": dir_preset,
                "metadataSidecar": metadata_sidecar,
                "audioTagBackfillMp3": audio_tag_backfill_mp3,
            }

        elif task_type == "drive":
            drive_scope = str(payload.get("driveScope") or "all").strip()
            if drive_scope not in VALID_DRIVE_SCOPES:
                raise MiCloudError("TASK_INVALID_DRIVE_SCOPE", "无效的云盘备份范围选项", 400)
            raw_folders = payload.get("selectedDriveFolderIds")
            if raw_folders is None:
                selected_drive_folders: list[str] = []
            elif isinstance(raw_folders, list):
                selected_drive_folders = sorted({str(fid).strip() for fid in raw_folders if str(fid).strip()})
            else:
                raise MiCloudError("TASK_INVALID_DRIVE_FOLDERS", "云盘文件夹列表格式无效", 400)
            include_drive_root = bool(payload.get("includeDriveRootFiles", drive_scope == "all"))
            if drive_scope == "selected" and not selected_drive_folders and not include_drive_root:
                raise MiCloudError(
                    "TASK_NO_DRIVE_SCOPE",
                    "选择「指定顶层文件夹」时，请至少勾选一个文件夹或包含根目录散落文件",
                    400,
                )
            drive_sync_mode = str(payload.get("driveSyncMode") or "smart").strip()
            if drive_sync_mode not in VALID_DRIVE_SYNC_MODES:
                raise MiCloudError("TASK_INVALID_DRIVE_MODE", "无效的云盘同步模式", 400)
            realtime_enabled = bool(payload.get("realtimeEnabled", False))
            eff_folders = selected_drive_folders if drive_scope == "selected" else []
            eff_include_root = True if drive_scope == "all" else include_drive_root
            type_options = {
                "driveScope": drive_scope,
                "selectedDriveFolderIds": eff_folders,
                "includeDriveRootFiles": eff_include_root,
                "driveSyncMode": drive_sync_mode,
                "realtimeEnabled": realtime_enabled,
            }

        elif task_type == "note":
            include_todo = bool(payload.get("includeTodo", True))
            note_archive_history = bool(payload.get("noteArchiveHistory", True))
            include_private_notes = _parse_strict_bool(
                payload, "includePrivateNotes", default=False, label="是否包含私密笔记"
            )
            private_confirmed = _parse_strict_bool(
                payload, "privateNotesConfirmed", default=False, label="私密笔记二次确认"
            )
            realtime_enabled = bool(payload.get("realtimeEnabled", False))

            private_parent = ""
            private_folder = ""
            private_hide_dot = _parse_strict_bool(
                payload, "privateHideDot", default=True, label="存为隐藏目录"
            )
            private_effective_path = ""
            if include_private_notes:
                was_enabled = bool(prev_task and prev_task.get("includePrivateNotes"))
                if not was_enabled and not private_confirmed:
                    raise MiCloudError("PRIVATE_CONFIRM_REQUIRED", "首次启用私密笔记备份须完成二次确认", 400)
                private_parent_raw = str(payload.get("privateParentPath") or target_dir).strip()
                private_folder_raw = str(payload.get("privateFolderName") or "")
                _, eff_logical, _ = validate_private_album_target(
                    self.sandbox,
                    private_parent_raw,
                    private_folder_raw,
                    private_hide_dot,
                )
                private_parent, _ = self.sandbox.normalize_logical_and_host_path(private_parent_raw)
                private_folder = private_folder_raw
                private_effective_path = eff_logical
                self._validate_intra_task_private_root(
                    task_type="note",
                    target_dir=target_dir,
                    private_effective_path=private_effective_path,
                )
            type_options = {
                "privateParentPath": private_parent,
                "privateFolderName": private_folder,
                "privateHideDot": private_hide_dot,
                "privateEffectivePath": private_effective_path,
                "includeTodo": include_todo,
                "noteArchiveHistory": note_archive_history,
                "includePrivateNotes": include_private_notes,
                "realtimeEnabled": realtime_enabled,
            }

        elif task_type == "contact":
            retention = _task_limit(payload.get("contactSnapshotRetention"), 365, "TASK_INVALID_RETENTION", "历史快照保留数量")
            realtime_enabled = bool(payload.get("realtimeEnabled", False))
            type_options = {
                "contactSnapshotRetention": retention,
                "speedLimitKBps": 0,
                "realtimeEnabled": realtime_enabled,
            }

        elif task_type == "sms":
            sms_include_locked = bool(payload.get("smsIncludeLocked", True))
            sms_export_md = bool(payload.get("smsExportMarkdown", True))
            sms_export_csv = bool(payload.get("smsExportCsv", True))
            sms_lookup_contacts = bool(payload.get("smsLookupContacts", True))
            realtime_enabled = bool(payload.get("realtimeEnabled", False))
            type_options = {
                "smsIncludeLocked": sms_include_locked,
                "smsExportMarkdown": sms_export_md,
                "smsExportCsv": sms_export_csv,
                "smsLookupContacts": sms_lookup_contacts,
                "speedLimitKBps": 0,
                "realtimeEnabled": realtime_enabled,
            }

        elif task_type == "calllog":
            calllog_export_csv = bool(payload.get("calllogExportCsv", True))
            calllog_lookup_contacts = bool(payload.get("calllogLookupContacts", True))
            type_options = {
                "calllogExportCsv": calllog_export_csv,
                "calllogLookupContacts": calllog_lookup_contacts,
                "speedLimitKBps": 0,
            }

        else:  # gallery
            selected_albums = [
                str(a).strip()
                for a in (payload.get("selectedAlbumIds") or [])
                if str(a).strip() and str(a).strip() != PRIVATE_ALBUM_ID
            ]
            selected_shared = [
                str(a).strip()
                for a in (payload.get("selectedSharedAlbumIds") or [])
                if str(a).strip()
            ]
            include_private = _parse_strict_bool(
                payload, "includePrivateAlbum", default=False, label="是否包含私密相册"
            )
            private_confirmed = _parse_strict_bool(
                payload, "privateAlbumConfirmed", default=False, label="私密相册二次确认"
            )
            if not selected_albums and not selected_shared and not include_private:
                raise MiCloudError("TASK_NO_ALBUMS", "请至少选择一个相册或启用私密相册备份", 400)

            private_parent = ""
            private_folder = ""
            private_hide_dot = _parse_strict_bool(
                payload, "privateHideDot", default=True, label="存为隐藏目录"
            )
            private_effective_path = ""
            if include_private:
                was_enabled = bool(prev_task and prev_task.get("includePrivateAlbum"))
                if not was_enabled and not private_confirmed:
                    raise MiCloudError("PRIVATE_CONFIRM_REQUIRED", "首次启用私密相册备份须完成二次确认", 400)
                private_parent_raw = str(payload.get("privateParentPath") or target_dir).strip()
                private_folder_raw = str(payload.get("privateFolderName") or "")
                _, eff_logical, _ = validate_private_album_target(
                    self.sandbox,
                    private_parent_raw,
                    private_folder_raw,
                    private_hide_dot,
                )
                private_parent, _ = self.sandbox.normalize_logical_and_host_path(private_parent_raw)
                private_folder = private_folder_raw
                private_effective_path = eff_logical
                self._validate_intra_task_private_root(
                    task_type="gallery",
                    target_dir=target_dir,
                    private_effective_path=private_effective_path,
                )

            dir_preset = str(payload.get("dirPreset") or "album_flat").strip()
            if dir_preset not in VALID_DIR_PRESETS:
                raise MiCloudError("TASK_INVALID_PRESET", "无效的目录结构预设", 400)

            media_filter = str(payload.get("mediaFilter") or "all").strip()
            if media_filter not in VALID_MEDIA_FILTERS:
                raise MiCloudError("TASK_INVALID_MEDIA_FILTER", "无效的媒体类型筛选选项", 400)

            exif_backfill = bool(payload.get("exifBackfillJpeg", False))
            xmp_sidecar = bool(payload.get("xmpSidecar", False))
            realtime_enabled = bool(payload.get("realtimeEnabled", False))
            type_options = {
                "selectedAlbumIds": sorted(set(selected_albums)),
                "selectedSharedAlbumIds": sorted(set(selected_shared)),
                "includePrivateAlbum": include_private,
                "privateParentPath": private_parent,
                "privateFolderName": private_folder,
                "privateHideDot": private_hide_dot,
                "privateEffectivePath": private_effective_path,
                "dirPreset": dir_preset,
                "mediaFilter": media_filter,
                "xmpSidecar": xmp_sidecar,
                "exifBackfillJpeg": exif_backfill,
                "realtimeEnabled": realtime_enabled,
            }

        with self._lock:
            prev = previous_task_locked()
            target_changed = (
                is_new
                or str(prev.get("accountId") or "") != account_id
                or self._logical_paths_differ(str(prev.get("targetDir") or ""), target_dir)
            )
            private_flag = "includePrivateNotes" if task_type == "note" else "includePrivateAlbum"
            prev_priv_on = task_type in ("gallery", "note") and bool(prev.get(private_flag, False))
            prev_priv_eff = str(prev.get("privateEffectivePath") or "") if prev_priv_on else ""
            next_priv_on = bool(type_options.get(private_flag, False))
            next_priv_eff = str(type_options.get("privateEffectivePath") or "") if next_priv_on else ""
            priv_changed = (
                prev_priv_on != next_priv_on
                or (next_priv_on and bool(prev_priv_eff) and self._logical_paths_differ(prev_priv_eff, next_priv_eff))
            )
            # First enabling private sync requires confirmation against the
            # current task as well as the snapshot checked during parsing.
            if next_priv_on and not prev_priv_on and not private_confirmed:
                label = "私密笔记" if task_type == "note" else "私密相册"
                raise MiCloudError("PRIVATE_CONFIRM_REQUIRED", f"首次启用{label}备份须完成二次确认", 400)

            scope_changed = False
            filter_expands = False
            if not is_new:
                if task_type == "recorder":
                    scope_changed = (
                        set(prev.get("selectedCategories") or []) != set(selected_categories)
                        or str(prev.get("dirPreset") or "category_ym") != dir_preset
                    )
                elif task_type == "drive":
                    prev_scope = str(prev.get("driveScope") or "all")
                    prev_folders = (
                        sorted({str(fid).strip() for fid in (prev.get("selectedDriveFolderIds") or []) if str(fid).strip()})
                        if prev_scope == "selected"
                        else []
                    )
                    prev_root = True if prev_scope == "all" else bool(prev.get("includeDriveRootFiles", True))
                    scope_changed = (
                        prev_scope != drive_scope
                        or prev_folders != eff_folders
                        or prev_root != eff_include_root
                    )
                elif task_type == "note":
                    scope_changed = bool(prev.get("includeTodo", True)) != include_todo
                elif task_type == "sms":
                    scope_changed = bool(prev.get("smsIncludeLocked", True)) != sms_include_locked
                elif task_type == "gallery":
                    prev_filter = str(prev.get("mediaFilter") or "all")
                    filter_expands = _media_filter_expands(prev_filter, media_filter)
                    scope_changed = (
                        prev_filter != media_filter
                        or set(prev.get("selectedAlbumIds") or []) != set(selected_albums)
                        or set(prev.get("selectedSharedAlbumIds") or []) != set(selected_shared)
                        or str(prev.get("dirPreset") or "album_flat") != dir_preset
                    )
                self._assert_not_running_root_change_locked(
                    task_id,
                    target_changed=target_changed,
                    priv_changed=priv_changed,
                    extra_scope_changed=scope_changed,
                )

            # Only Note maintains historical private roots. The names are
            # reserved even after changing its private backup destination.
            if task_type == "note":
                same_account = not is_new and str(prev.get("accountId") or "") == account_id
                hist_priv_roots = list(prev.get("historicalPrivateRoots") or []) if same_account else []
                if same_account and prev_priv_on and prev_priv_eff:
                    prev_key = self._resolve_path_keys(prev_priv_eff)[0]
                    if not any(self._resolve_path_keys(path)[0] == prev_key for path in hist_priv_roots):
                        if not next_priv_on or self._logical_paths_differ(prev_priv_eff, next_priv_eff):
                            hist_priv_roots.append(prev_priv_eff)
                type_options["historicalPrivateRoots"] = hist_priv_roots

            self._assert_no_cross_type_dir_conflict_locked(
                task_id=task_id, task_type=task_type, target_dir=target_dir, private_eff=next_priv_eff,
            )
            if prev.get("rebuildPending") and rebuild_scope(prev) != rebuild_scope({
                    **prev, "accountId": account_id, "targetDir": target_dir, **type_options,
                    "privateEffectivePath": next_priv_eff,
            }):
                raise MiCloudError("REBUILD_PENDING", "请先完成原位重建，再修改备份目录或范围", 409)
            if _start_rebuild:
                self._assert_rebuild_root_readable(target_dir, "目标目录")
                if next_priv_eff:
                    self._assert_rebuild_root_readable(next_priv_eff, "私密目录")
                target_pending = False
            elif target_changed:
                self._assert_dir_empty_or_missing(target_dir, "目标目录")
                target_pending = True
            else:
                target_pending = bool(prev.get("targetDirPendingEmptyCheck", False))

            private_pending = False
            has_hist_priv_here = False
            if next_priv_eff and not _start_rebuild:
                need_priv_empty = (
                    is_new
                    or str(prev.get("accountId") or "") != account_id
                    or not prev_priv_on
                    or not prev_priv_eff
                    or self._logical_paths_differ(prev_priv_eff, next_priv_eff)
                )
                if need_priv_empty:
                    private_album_id = PRIVATE_NOTE_FOLDER_ID if task_type == "note" else PRIVATE_ALBUM_ID
                    has_hist_priv_here = (
                        not is_new
                        and str(prev.get("accountId") or "") == account_id
                        and self._task_has_synced_private_under(account_id, task_id, next_priv_eff, private_album_id)
                    )
                    if not has_hist_priv_here:
                        label = "私密笔记目录" if task_type == "note" else "私密相册目录"
                        self._assert_dir_empty_or_missing(next_priv_eff, label)
                        private_pending = True
                else:
                    private_pending = bool(prev.get("privateDirPendingEmptyCheck", False))

            reset_cursors = False
            if is_new:
                task_id = f"task_{uuid.uuid4().hex[:10]}"
            elif target_changed:
                cursor_reset = True
            elif task_type == "drive" and scope_changed:
                try:
                    self._get_ledger(account_id).set_cursor(task_id, DRIVE_SYNC_CURSOR_KEY, "")
                    cursor_reset = True
                except Exception:
                    pass
            elif task_type == "gallery" and filter_expands:
                reset_cursors = True
                cursor_reset = True
            reset_private = (
                task_type == "gallery"
                and not is_new
                and not target_changed
                and not _start_rebuild
                and next_priv_on
                and priv_changed
                and not has_hist_priv_here
            )
            if reset_private:
                cursor_reset = True
            next_task = {
                "id": task_id,
                "name": name,
                "accountId": account_id,
                "taskType": task_type,
                "targetDir": target_dir,
                "selectedAlbumIds": [],
                "selectedSharedAlbumIds": [],
                "selectedCategories": [],
                "includePrivateAlbum": False,
                "privateParentPath": "",
                "privateFolderName": "",
                "privateHideDot": True,
                "privateEffectivePath": "",
                "targetDirPendingEmptyCheck": target_pending,
                "privateDirPendingEmptyCheck": private_pending,
                "dirPreset": "album_flat",
                "mediaFilter": "all",
                "xmpSidecar": False,
                "metadataSidecar": False,
                "audioTagBackfillMp3": False,
                "schedule": schedule,
                "dailyTime": daily_time,
                "speedLimitKBps": speed_limit,
                "exifBackfillJpeg": False,
                "realtimeEnabled": False,
                "enabled": enabled,
                "lastRunAt": prev.get("lastRunAt"),
                "lastRunStatus": prev.get("lastRunStatus", ""),
                "lastRunMessage": prev.get("lastRunMessage", ""),
                "createdAt": prev.get("createdAt") or _now_ts(),
                "updatedAt": _now_ts(),
                **type_options,
            }
            if _start_rebuild:
                next_task["rebuildCommittedTask"] = True
                next_task["rebuildPending"] = True
            elif prev.get("rebuildPending"):
                next_task["rebuildPending"] = True
            if prev.get("rebuildCommittedTask") and prev.get("accountId") == account_id:
                next_task["rebuildCommittedTask"] = True
                old_private = str(prev.get("privateEffectivePath") or "")
                new_private = str(next_task.get("privateEffectivePath") or "")
                if (old_private and (target_changed or old_private != new_private)
                        and self._get_ledger(account_id).has_private_rebuild_choices(task_id)
                        and (not target_changed or new_private == old_private)):
                    raise MiCloudError("REBUILD_PRIVATE_SCOPE_CHANGED",
                        "私密目录中有已保留的原位重建文件。请同时选择新的独立目录，或删除任务后重新原位重建。", 409)
            self._persist_task_locked(
                task_id,
                next_task,
                reset_target=not is_new and target_changed,
                reset_private=reset_private,
                reset_cursors=reset_cursors,
                start_rebuild=_start_rebuild,
            )
            if (
                not is_new
                and not target_changed
                and not _start_rebuild
                and task_type == "gallery"
                and not filter_expands
            ):
                added_personal_ids = (
                    _gallery_personal_scope_ids(next_task) - _gallery_personal_scope_ids(prev)
                )
                if has_hist_priv_here:
                    added_personal_ids.discard(PRIVATE_ALBUM_ID)
                added_personal = sorted(added_personal_ids)
                if added_personal:
                    try:
                        if self._get_ledger(account_id).reset_album_cursors(task_id, added_personal) > 0:
                            cursor_reset = True
                    except Exception:
                        pass
            if (
                not is_new
                and not target_changed
                and not _start_rebuild
                and task_type in ("gallery", "recorder", "drive")
                and (scope_changed or (task_type == "gallery" and priv_changed))
            ):
                self._prune_out_of_scope_failed_items_locked(next_task)

        self._clear_resolved_block_alerts()
        if not enabled or not next_task["realtimeEnabled"]:
            with self._queue_cond:
                self._pending_realtime_tasks.discard(task_id)
        if not _start_rebuild:
            self._reconcile_realtime()
        with self._lock:
            view = self._public_task_view(task_id)
        return {"task": view, "privateEffectivePath": next_priv_eff, "cursorReset": cursor_reset}

    def start_rebuild(self, payload: dict[str, Any]) -> dict[str, Any]:
        # Publish the complete task and its receipt before its first queue entry.
        # Both operations use the service lock; no cloud or recursive disk
        # work runs on this request thread.
        with self._lock:
            if self._stop_event.is_set():
                raise MiCloudError("SERVICE_STOPPING", "服务正在停止，请稍后重试", 503)
            result = self.save_task(payload, _start_rebuild=True)
            tid = result["task"]["id"]
            queued = self.enqueue_task(tid, mode="rebuild_sync", trigger_type="rebuild")
            result["task"] = self._public_task_view(tid)
            return {**result, **queued}

    def _resolve_path_keys(self, logical_path: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
        logical_key = _smb_path_segments_key(logical_path)
        try:
            norm_logical, host_path = self.sandbox.normalize_logical_and_host_path(logical_path)
            logical_key = _smb_path_segments_key(norm_logical)
            real_parts = Path(os.path.realpath(str(host_path))).parts
            real_key = tuple(drive_smb_name_key(p) for p in real_parts if p and p not in ("/", "\\"))
        except (SecurityBoundaryError, OSError):
            real_key = logical_key
        return logical_key, real_key

    def _logical_paths_differ(self, path_a: str, path_b: str) -> bool:
        """Compare destination identity, not the conservative SMB collision key."""
        a = str(path_a or "").strip()
        b = str(path_b or "").strip()
        if a == b:
            return False
        if not a or not b:
            return True
        try:
            _, host_a = self.sandbox.normalize_logical_and_host_path(a)
            _, host_b = self.sandbox.normalize_logical_and_host_path(b)
        except (SecurityBoundaryError, OSError):
            return True
        if host_a == host_b:
            return False
        try:
            # Equivalent names may refer to different directories on Linux.
            # Only an actual same-file identity proves that the root is unchanged.
            return not _samefile_if_present(host_a, host_b)
        except OSError:
            return True

    def _task_has_synced_private_under(
        self,
        account_id: str,
        task_id: str,
        private_eff: str,
        private_album_id: str,
    ) -> bool:
        if account_id not in self._accounts_meta or not private_eff:
            return False
        try:
            ledger = self._get_ledger(account_id)
            for row in ledger.iter_synced_items(task_id):
                if str(row.get("albumId") or "") != private_album_id:
                    continue
                rel = str(row.get("relPath") or "").strip()
                if not rel.startswith("/"):
                    continue
                # Gallery media and note documents live directly in the private
                # root. Note attachments have exactly one additional directory.
                row_root = rel.rsplit("/", 1)[0]
                if private_album_id == PRIVATE_NOTE_FOLDER_ID and str(row.get("itemId") or "").startswith("note_att:"):
                    if not row_root.endswith("/attachments"):
                        continue
                    row_root = row_root.rsplit("/", 1)[0]
                if not self._logical_paths_differ(row_root, private_eff):
                    return True
        except Exception:
            return False
        return False

    def _prune_out_of_scope_failed_items_locked(self, task: dict[str, Any]) -> int:
        task_type = str(task.get("taskType") or "gallery")
        if task_type not in ("gallery", "recorder", "drive"):
            return 0
        if task_type == "drive" and str(task.get("driveScope") or "all") != "selected":
            return 0
        task_id = str(task["id"])
        account_id = str(task["accountId"])
        ledger = self._get_ledger(account_id)
        rows = ledger.list_non_conflict_failed_items(task_id, include_payload=True)
        if not rows:
            return 0
        node_map: dict[str, dict[str, Any]] = {}
        folder_map: dict[str, dict[str, Any]] = {}
        if task_type == "drive":
            all_nodes = ledger.list_drive_nodes(task_id)
            node_map = {str(n["id"]): n for n in all_nodes}
            folder_map = {str(n["id"]): n for n in all_nodes if n.get("type") == "folder"}
        pruned_ids: list[str] = []
        invalidate_albums: set[str] = set()
        gallery_personal_scope = _gallery_personal_scope_ids(task) if task_type == "gallery" else set()
        for row in rows:
            if task_type == "drive":
                item = node_map.get(str(row["itemId"]))
                if _is_preserved_rebuild_failure_row(row, drive_item_missing=(item is None)):
                    continue
                if item is None:
                    continue
                rel_segs, top_fid = resolve_drive_tree_rel_path(item, folder_map, {})
                if not rel_segs:
                    continue
                in_scope = _failed_item_in_scope(task, row, drive_top_folder_id=top_fid)
            else:
                if _is_preserved_rebuild_failure_row(row):
                    continue
                in_scope = _failed_item_in_scope(task, row)
            if not in_scope:
                pruned_ids.append(str(row["itemId"]))
                if task_type == "gallery" and not row.get("isShared"):
                    alb_id = str(row.get("albumId") or "").strip()
                    if alb_id and alb_id not in gallery_personal_scope:
                        invalidate_albums.add(alb_id)
        if not pruned_ids:
            return 0
        return ledger.prune_failed_items(
            task_id,
            pruned_ids,
            invalidate_cursor_albums=sorted(invalidate_albums),
        )

    def _persist_task_locked(
        self,
        task_id: str,
        next_task: dict[str, Any],
        *,
        reset_target: bool,
        reset_private: bool = False,
        reset_cursors: bool = False,
        start_rebuild: bool = False,
    ) -> None:
        """Publish a task; roll back its ledger changes if config cannot be saved."""
        previous = self._tasks.get(task_id)
        save_started = False
        config_saved = False

        def publish_config() -> None:
            nonlocal save_started, config_saved
            save_started = True
            self._tasks[task_id] = next_task
            self._save_config_locked()
            config_saved = True

        try:
            if start_rebuild:
                self._get_ledger(str(next_task["accountId"])).mark_rebuild_started(
                    task_id, before_commit=publish_config,
                )
            elif reset_target:
                # Hold the SQLite transaction open until the atomic JSON config
                # write succeeds. A config write error rolls the ledger back.
                self._get_ledger(str(next_task["accountId"])).reset_task_target_state(
                    task_id, before_commit=publish_config,
                )
            elif reset_private:
                # Hold the SQLite transaction open until the atomic JSON config
                # write succeeds. A config write error rolls the ledger back.
                self._get_ledger(str(next_task["accountId"])).reset_task_album_state(
                    task_id,
                    PRIVATE_ALBUM_ID,
                    reset_all_cursors=reset_cursors,
                    before_commit=publish_config,
                )
            elif reset_cursors:
                # Hold the SQLite transaction open until the atomic JSON config
                # write succeeds. A config write error rolls the ledger back.
                self._get_ledger(str(next_task["accountId"])).reset_task_cursors(
                    task_id, before_commit=publish_config,
                )
            else:
                publish_config()
        except Exception as exc:
            if previous is None:
                self._tasks.pop(task_id, None)
            else:
                self._tasks[task_id] = previous
            if config_saved:
                # The only remaining failure is a SQLite commit error after
                # config replacement. Restore the old config after rollback.
                try:
                    self._save_config_locked()
                except Exception as restore_exc:
                    self._log(logging.ERROR, "task_target_config_rollback_failed", task_id=task_id,
                              exc_type=type(restore_exc).__name__)
                    raise MiCloudError(
                        "TASK_TARGET_ROLLBACK_FAILED",
                        "目录迁移失败且无法恢复旧任务配置，请先检查存储状态和任务目录，避免继续备份",
                        500,
                    ) from restore_exc
            if reset_target or reset_private:
                if save_started and not config_saved:
                    raise MiCloudError(
                        "TASK_TARGET_CONFIG_SAVE_FAILED",
                        "无法保存新目录配置，原目录及备份账本未更改，请检查存储状态后重试",
                        500,
                    ) from exc
                raise MiCloudError(
                    "TASK_TARGET_RESET_FAILED",
                    "无法重置原目录的备份账本，未更改任务目录，请检查存储状态后重试",
                    500,
                ) from exc
            raise

    def _assert_rebuild_root_readable(self, logical_path: str, label: str) -> None:
        _, host_path = self.sandbox.normalize_logical_and_host_path(logical_path)
        try:
            st = os.lstat(host_path)
            if not stat.S_ISDIR(st.st_mode):
                raise MiCloudError("TASK_DIR_UNSAFE", f"{label}不是普通目录", 400)
            with os.scandir(host_path):
                pass
        except FileNotFoundError:
            # A private destination may not exist yet; the worker can create it.
            return
        except OSError as exc:
            raise MiCloudError("TASK_DIR_UNSAFE", f"无法读取{label}，请检查目录状态与权限", 400) from exc

    def _assert_dir_empty_or_missing(self, logical_path: str, label: str = "目标目录") -> None:
        """Require that a newly assigned or migrated destination is missing or strictly empty."""
        _, host_path = self.sandbox.normalize_logical_and_host_path(logical_path)
        try:
            st = os.lstat(host_path)
        except FileNotFoundError:
            return
        except OSError as exc:
            raise MiCloudError(
                "TASK_DIR_UNSAFE",
                f"无法访问{label}，请检查目录状态与权限：{logical_path}",
                400,
            ) from exc
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise MiCloudError(
                "TASK_DIR_UNSAFE",
                f"{label}为符号链接或非目录，已拒绝使用：{logical_path}",
                400,
            )
        try:
            with os.scandir(host_path) as it:
                for _ in it:
                    raise MiCloudError(
                        "TASK_DIR_NOT_EMPTY",
                        f"{label}非空，新建任务或更改目录时须选择空目录或尚未创建的目录（不会自动删除现有文件）：{logical_path}",
                        409,
                    )
        except MiCloudError:
            raise
        except OSError as exc:
            raise MiCloudError(
                "TASK_DIR_UNSAFE",
                f"无法读取{label}内容，请检查目录权限：{logical_path}",
                400,
            ) from exc

    @staticmethod
    def _pending_empty_roots(task: dict[str, Any]) -> list[tuple[str, str, str]]:
        roots: list[tuple[str, str, str]] = []
        if task.get("targetDirPendingEmptyCheck") and task.get("targetDir"):
            roots.append(("targetDirPendingEmptyCheck", str(task["targetDir"]), "目标目录"))
        if (
            task.get("privateDirPendingEmptyCheck")
            and (task.get("includePrivateAlbum") or task.get("includePrivateNotes"))
            and task.get("privateEffectivePath")
        ):
            roots.append(("privateDirPendingEmptyCheck", str(task["privateEffectivePath"]), "私密目录"))
        return roots

    def _prepare_pending_root_for_write(
        self,
        task: dict[str, Any],
        logical_path: str,
        *,
        consume: bool = True,
    ) -> None:
        """Check and persist first-use acceptance for this write's actual root(s).

        A private root outside the normal root remains pending until a private write
        is attempted. A nested private root consumes both pending ancestors together,
        before creating a directory or staging file. Neither unrelated ledger rows nor
        a failed first publication can change this decision.
        """
        pending_roots = self._pending_empty_roots(task)
        if not pending_roots:
            return
        with self._lock:
            _, dest_host = self.sandbox.normalize_logical_and_host_path(logical_path)
            dest_ancestors = (dest_host, *dest_host.parents)
            relevant: list[tuple[str, str, str]] = []
            for flag, root, label in pending_roots:
                _, root_host = self.sandbox.normalize_logical_and_host_path(root)
                # SMB-equivalent names need not be the same physical directory.
                if root_host in dest_ancestors or any(_samefile_if_present(p, root_host) for p in dest_ancestors):
                    relevant.append((flag, root, label))
            if not relevant:
                return
            live_task = self._tasks.get(str(task["id"]))
            if live_task is None:
                raise MiCloudError("TASK_NOT_FOUND", "备份任务不存在", 404)
            pending_flags: list[str] = []
            for flag, root, label in relevant:
                path_key = "targetDir" if flag == "targetDirPendingEmptyCheck" else "privateEffectivePath"
                if str(live_task.get(path_key) or "") != root:
                    raise MiCloudError("TASK_DIR_CONFLICT", "备份任务目录已变更，请重新运行任务", 409)
                if live_task.get(flag):
                    self._assert_dir_empty_or_missing(root, label)
                    pending_flags.append(flag)
            if not consume:
                return
            # Consume before touching the filesystem. If the state write fails, no
            # writer may proceed, and the in-memory pending flags must be restored.
            if pending_flags:
                for flag in pending_flags:
                    live_task[flag] = False
                try:
                    self._save_config_locked()
                except Exception:
                    for flag in pending_flags:
                        live_task[flag] = True
                    raise
            for flag, _, _ in relevant:
                task[flag] = False

    def _staging_cleanup_touches_pending_root(
        self, task: dict[str, Any], logical_path: str
    ) -> bool:
        pending = self._pending_empty_roots(task)
        if not pending:
            return False
        logical_key, host_key = self._resolve_path_keys(logical_path)
        for _, root, _ in pending:
            root_l, root_h = self._resolve_path_keys(root)
            if _keys_overlap(logical_key, root_l) or _keys_overlap(host_key, root_h):
                return True
        return False

    def _assert_not_running_root_change_locked(
        self,
        task_id: str,
        *,
        target_changed: bool,
        priv_changed: bool,
        extra_scope_changed: bool,
    ) -> None:
        """Caller MUST hold self._lock."""
        if not (target_changed or priv_changed or extra_scope_changed):
            return
        with self._queue_cond:
            is_running = (
                self._active_job is not None
                and str(self._active_job.get("taskId") or "") == task_id
            )
        if is_running:
            raise MiCloudError(
                "TASK_RUNNING",
                "任务正在运行，请先停止后再修改目标目录、私密目录或备份范围",
                409,
            )

    def _find_cross_type_dir_conflict_locked(
        self,
        *,
        task_id: str,
        task_type: str,
        target_dir: str,
        private_eff: str,
    ) -> dict[str, Any] | None:
        """Unified exclusivity check: NO two distinct tasks may share or nest any root."""
        _ = task_type
        cand_roots = [p for p in (target_dir, private_eff) if str(p or "").strip()]
        if not cand_roots:
            return None
        cand_keys = [self._resolve_path_keys(p) for p in cand_roots]
        for other_id, other in self._tasks.items():
            if task_id and other_id == task_id:
                continue
            for other_root in _task_root_paths(other):
                ol, oh = self._resolve_path_keys(other_root)
                for cl, ch in cand_keys:
                    if _keys_overlap(cl, ol) or _keys_overlap(ch, oh):
                        return other
        with self._queue_cond:
            active_job = self._active_job
            active_tid = str(active_job.get("taskId") or "") if active_job is not None else ""
            active_roots = tuple(active_job.get("activeRoots") or ()) if active_job is not None else ()
            active_name = str(active_job.get("taskName") or active_tid) if active_job is not None else ""
            active_type = str(active_job.get("taskType") or "gallery") if active_job is not None else "gallery"
        if active_job is not None and (not task_id or active_tid != task_id):
            for other_root in active_roots:
                ol, oh = self._resolve_path_keys(other_root)
                for cl, ch in cand_keys:
                    if _keys_overlap(cl, ol) or _keys_overlap(ch, oh):
                        return {"id": active_tid, "name": active_name, "taskType": active_type}
        return None

    def _assert_no_cross_type_dir_conflict_locked(
        self,
        *,
        task_id: str,
        task_type: str,
        target_dir: str,
        private_eff: str,
    ) -> None:
        conflict = self._find_cross_type_dir_conflict_locked(
            task_id=task_id,
            task_type=task_type,
            target_dir=target_dir,
            private_eff=private_eff,
        )
        if conflict is not None:
            raise MiCloudError(
                "TASK_DIR_CONFLICT",
                f"目标目录或私密目录与任务「{conflict.get('name') or conflict.get('id')}」存在路径重叠，"
                "所有备份任务均须使用互不嵌套的独立目录（不会自动移动或删除历史文件）",
                409,
            )

    def _reserve_repair_root_locked(self, *, task_id: str, logical_root: str) -> None:
        """Keep a repair's actual destination reserved until its job finishes."""
        root_logical, _ = self.sandbox.normalize_logical_and_host_path(logical_root)
        conflict = self._find_cross_type_dir_conflict_locked(
            task_id=task_id, task_type="", target_dir=root_logical, private_eff="",
        )
        if conflict is not None:
            raise MiCloudError(
                "TASK_DIR_CONFLICT",
                f"历史备份路径已被任务「{conflict.get('name') or conflict.get('id')}」占用，已拒绝补拉覆盖（请先拆分冲突目录）",
                409,
            )
        # save_task and cleanup take self._lock before the queue lock. Hold the
        # same locks across validation and registration so no task can acquire
        # a historical destination before the in-flight repair publishes there.
        with self._queue_cond:
            active = self._active_job
            if active is None or str(active.get("taskId") or "") != task_id:
                return
            roots = tuple(active.get("activeRoots") or ())
            if any(
                not self._logical_paths_differ(root, root_logical)
                or _is_strict_subpath(root_logical, root)
                for root in roots
            ):
                return
            active["activeRoots"] = (*roots, root_logical)

    def _compute_task_block_locked(self, task_id: str) -> tuple[str, str]:
        """Derive live blocking state for legacy overlapping configs. Caller MUST hold self._lock."""
        task = self._tasks.get(task_id)
        if not task:
            return "", ""
        if task.get("rebuildReviewRequired"):
            return "REBUILD_REVIEW_REQUIRED", "这是旧版离线样板留下的任务，不能启动或编辑。请保留本地文件并重新创建任务。"
        priv_eff = (
            str(task.get("privateEffectivePath") or "")
            if (task.get("includePrivateAlbum") or task.get("includePrivateNotes"))
            else ""
        )
        conflict = self._find_cross_type_dir_conflict_locked(
            task_id=task_id,
            task_type=str(task.get("taskType") or "gallery"),
            target_dir=str(task.get("targetDir") or ""),
            private_eff=priv_eff,
        )
        if conflict is not None:
            return (
                "TASK_DIR_CONFLICT",
                f"目录与任务「{conflict.get('name') or conflict.get('id')}」存在重叠，已暂停自动与写入型备份；"
                "请修改为互不嵌套的独立目录后自动恢复（不会自动移动或删除历史文件）",
            )
        return "", ""

    def _clear_resolved_block_alerts(self) -> None:
        cleared: list[str] = []
        catchup: list[str] = []
        with self._lock:
            for tid in list(self._blocked_alert_state.keys()):
                task = self._tasks.get(tid)
                if not task:
                    self._blocked_alert_state.pop(tid, None)
                    self._blocked_realtime_tasks.discard(tid)
                    cleared.append(tid)
                    continue
                meta = self._accounts_meta.get(str(task.get("accountId") or ""))
                if (
                    not meta
                    or str(meta.get("status") or "ok") == "auth_expired"
                    or not bool(task.get("enabled", True))
                    or not bool(task.get("realtimeEnabled", False))
                    or bool(task.get("rebuildPending", False))
                ):
                    self._blocked_realtime_tasks.discard(tid)
                bcode, _ = self._compute_task_block_locked(tid)
                if not bcode:
                    self._blocked_alert_state.pop(tid, None)
                    cleared.append(tid)
                    if tid in self._blocked_realtime_tasks:
                        self._blocked_realtime_tasks.discard(tid)
                        catchup.append(tid)
        for tid in cleared:
            self._notify_remove(tid, "sync")
        # A received push that could not enqueue because of directory conflict
        # is still actionable after the user resolves it. Coalesce all such
        # events into one ordinary realtime run; use existing queue deduplication.
        for tid in catchup:
            self._enqueue_realtime_task(tid)

    def _record_auto_trigger_block(self, task_id: str, trigger_type: str, exc: MiCloudError) -> None:
        """Record a deduplicated run/notification when schedule/realtime trigger is blocked."""
        sig = f"{exc.code}:{exc.message}"
        with self._lock:
            task = self._tasks.get(task_id)
            if self._stop_event.is_set() or not task:
                return
            account_id = str(task.get("accountId") or "")
            task_name = str(task.get("name") or "")
            task_type = str(task.get("taskType") or "gallery")
            if account_id not in self._accounts_meta:
                return
            if trigger_type == "realtime" and exc.code == "TASK_DIR_CONFLICT":
                self._blocked_realtime_tasks.add(task_id)
            if self._blocked_alert_state.get(task_id) == sig:
                return
            self._blocked_alert_state[task_id] = sig
            try:
                ledger = self._get_ledger(account_id)
                run_id = f"run_{uuid.uuid4().hex[:12]}"
                ledger.record_run_start(
                    run_id=run_id,
                    task_id=task_id,
                    account_id=account_id,
                    task_name=task_name,
                    trigger_type=trigger_type,
                )
                ledger.record_run_finish(
                    run_id=run_id,
                    status="failed",
                    downloaded_count=0,
                    skipped_count=0,
                    failed_count=0,
                    bytes_transferred=0,
                    message=str(exc),
                )
            except sqlite3.Error:
                pass
        self._notify_terminal(
            task_id,
            task_name,
            "sync",
            trigger_type,
            task_type=task_type,
            status="failed",
            downloaded=0,
            failed=1,
            message=str(exc),
        )

    def _validate_intra_task_private_root(
        self,
        *,
        task_type: str,
        target_dir: str,
        private_effective_path: str,
    ) -> None:
        if not private_effective_path:
            return
        priv_l, priv_h = self._resolve_path_keys(private_effective_path)
        tgt_l, tgt_h = self._resolve_path_keys(target_dir)
        same_or_ancestor = (
            not self._logical_paths_differ(private_effective_path, target_dir)
            or (bool(priv_l) and len(priv_l) <= len(tgt_l) and tgt_l[: len(priv_l)] == priv_l)
            or (bool(priv_h) and len(priv_h) <= len(tgt_h) and tgt_h[: len(priv_h)] == priv_h)
        )
        if same_or_ancestor:
            raise MiCloudError(
                "PRIVATE_DIR_CONFLICT",
                "私密目录不能与主备份目录相同或位于其上级目录，请更换目录位置或名称",
                400,
            )
        if task_type == "note":
            for reserved in (DRIVE_HISTORY_DIR_NAME, "todos"):
                rl, rh = self._resolve_path_keys(f"{target_dir.rstrip('/')}/{reserved}")
                if _keys_overlap(priv_l, rl) or _keys_overlap(priv_h, rh):
                    raise MiCloudError(
                        "PRIVATE_DIR_CONFLICT",
                        f"私密笔记目录不能与主目录内的保留目录（{reserved}）重叠，请更换目录位置或名称",
                        400,
                    )

    def _active_job_dirs_locked(self) -> tuple[str, ...]:
        """Return immutable logical roots of the active job. Caller MUST hold self._lock and self._queue_cond."""
        if self._active_job is None:
            return ()
        snap_roots = self._active_job.get("activeRoots")
        if snap_roots:
            return tuple(str(p) for p in snap_roots if str(p).strip())
        active_task = self._tasks.get(str(self._active_job.get("taskId") or ""))
        if not active_task:
            return ()
        return tuple(_task_root_paths(active_task))

    def _safe_purge_task_staging(
        self,
        target_dir: str,
        private_eff: str,
        *,
        failed_ids: set[str],
        shared_normal: bool,
        shared_private: bool,
        task: dict[str, Any] | None = None,
    ) -> None:
        for logical, is_shared in ((target_dir, shared_normal), (private_eff, shared_private)):
            if not logical or (task is not None and self._staging_cleanup_touches_pending_root(task, logical)):
                continue
            try:
                _, host_dir = self.sandbox.normalize_logical_and_host_path(logical)
                purge_staging_parts(
                    host_dir,
                    item_ids=(failed_ids if is_shared else None),
                    include_active_tmp=(not is_shared),
                )
            except (SecurityBoundaryError, OSError):
                continue

    def _safe_cleanup_stale_staging(
        self, target_dir: str, private_eff: str, *, task: dict[str, Any] | None = None
    ) -> None:
        for logical in (target_dir, private_eff):
            if not logical or (task is not None and self._staging_cleanup_touches_pending_root(task, logical)):
                continue
            try:
                _, host_dir = self.sandbox.normalize_logical_and_host_path(logical)
                cleanup_stale_staging_dirs(host_dir)
            except (SecurityBoundaryError, OSError):
                continue

    def delete_task(self, task_id: str, *, wait_timeout: float = 15.0) -> dict[str, Any]:
        with self._lock:
            if task_id not in self._tasks:
                raise MiCloudError("TASK_NOT_FOUND", "备份任务不存在", 404)
        self.stop_task(task_id)
        if not self._wait_task_idle(task_id, timeout=wait_timeout):
            raise MiCloudError("TASK_STOPPING", "任务正在停止中，请稍后重试", 409)
        target_dir = ""
        private_eff = ""
        failed_ids: set[str] = set()
        shared_normal = False
        shared_private = False
        with self._lock:
            with self._queue_cond:
                if self._active_job is not None and self._active_job["taskId"] == task_id:
                    raise MiCloudError("TASK_STOPPING", "任务正在停止中，请稍后重试", 409)
                self._pending_realtime_tasks.discard(task_id)
                self._queue = collections.deque(j for j in self._queue if j["taskId"] != task_id)
                task = self._tasks.get(task_id)
                active_dirs = self._active_job_dirs_locked()
            if task is None:
                raise MiCloudError("TASK_NOT_FOUND", "备份任务不存在", 404)
            target_dir = str(task.get("targetDir") or "")
            private_eff = (
                str(task.get("privateEffectivePath") or "")
                if (task.get("includePrivateAlbum") or task.get("includePrivateNotes"))
                else ""
            )
            other_dirs: list[str] = []
            for other_id, other in self._tasks.items():
                if other_id == task_id:
                    continue
                ot = str(other.get("targetDir") or "")
                if ot:
                    other_dirs.append(ot)
                if other.get("includePrivateAlbum") or other.get("includePrivateNotes"):
                    op = str(other.get("privateEffectivePath") or "")
                    if op:
                        other_dirs.append(op)
            shared_normal = bool(target_dir) and any(_paths_overlap(target_dir, od) for od in other_dirs)
            shared_private = bool(private_eff) and any(_paths_overlap(private_eff, od) for od in other_dirs)
            purge_target = "" if (target_dir and any(_paths_overlap(target_dir, ad) for ad in active_dirs)) else target_dir
            purge_private = "" if (private_eff and any(_paths_overlap(private_eff, ad) for ad in active_dirs)) else private_eff
            account_id = str(task.get("accountId") or "")
            config_saved = False

            def publish_deletion() -> None:
                nonlocal config_saved
                self._tasks.pop(task_id)
                self._save_config_locked()
                config_saved = True

            try:
                if account_id in self._accounts_meta:
                    ledger = self._get_ledger(account_id)
                    failed_ids = ledger.list_failed_item_ids(task_id)
                    # Only an exclusively owned, normalized saved task can
                    # leave trusted origin evidence. Legacy overlapping tasks
                    # still remain deletable without turning mixed data into
                    # proof of ownership.
                    scope = None
                    if self._find_cross_type_dir_conflict_locked(
                        task_id=task_id, task_type=str(task.get("taskType") or "gallery"),
                        target_dir=target_dir, private_eff=private_eff,
                    ) is None:
                        try:
                            scope = rebuild_scope(task)
                        except ValueError:
                            # Malformed pre-existing task configuration is not
                            # trustworthy rebuild evidence.
                            pass
                    ledger.delete_task_records(
                        task_id, retain_rebuild_scope=scope, keep_existing_source=bool(task.get("rebuildPending")),
                        before_commit=publish_deletion,
                    )
                else:
                    publish_deletion()
            except Exception as exc:
                self._tasks[task_id] = task
                if config_saved:
                    try:
                        self._save_config_locked()
                    except Exception as restore_exc:
                        self._log(logging.ERROR, "task_delete_config_rollback_failed", task_id=task_id,
                                  exc_type=type(restore_exc).__name__)
                        raise MiCloudError(
                            "TASK_DELETE_ROLLBACK_FAILED", "任务删除失败且无法恢复任务配置，请先检查存储状态", 500,
                        ) from restore_exc
                raise MiCloudError(
                    "TASK_DELETE_SAVE_FAILED", "无法保存任务删除及重建证据，任务未删除，请检查存储状态后重试", 500,
                ) from exc
        self._safe_purge_task_staging(
            purge_target,
            purge_private,
            failed_ids=failed_ids,
            shared_normal=shared_normal,
            shared_private=shared_private,
            task=task,
        )
        self._remove_task_notifications(task_id)
        self._clear_resolved_block_alerts()
        self._reconcile_realtime()
        return {"deleted": True}

    def list_failed_items(self, task_id: str, *, offset: int = 0) -> dict[str, Any]:
        if type(offset) is not int or not 0 <= offset <= 2**31 - 1:
            raise MiCloudError("INVALID_REQUEST", "失败项页码参数无效", 400)
        with self._lock:
            task = self._tasks.get(task_id)
            if not task:
                raise MiCloudError("TASK_NOT_FOUND", "备份任务不存在", 404)
            account_id = str(task["accountId"])
        ledger = self._get_ledger(account_id)
        items = ledger.list_failed_items(task_id, include_payload=False, offset=offset)
        total = ledger.count_failed(task_id)
        conflict_count = ledger.count_rebuild_conflicts(task_id)
        next_offset = offset + len(items)
        return {"taskId": task_id, "items": items, "conflictCount": conflict_count,
                "ordinaryCount": max(0, total - conflict_count), "offset": offset,
                "nextOffset": next_offset if items and next_offset < total else None}

    def clear_failed_items(self, task_id: str) -> dict[str, Any]:
        with self._lock:
            task = self._tasks.get(task_id)
            if not task:
                raise MiCloudError("TASK_NOT_FOUND", "备份任务不存在", 404)
            account_id = str(task["accountId"])
            target_dir = str(task.get("targetDir") or "")
            private_eff = (
                str(task.get("privateEffectivePath") or "")
                if (task.get("includePrivateAlbum") or task.get("includePrivateNotes"))
                else ""
            )
            with self._queue_cond:
                active_dirs = self._active_job_dirs_locked()
        purge_target = "" if (target_dir and any(_paths_overlap(target_dir, ad) for ad in active_dirs)) else target_dir
        purge_private = "" if (private_eff and any(_paths_overlap(private_eff, ad) for ad in active_dirs)) else private_eff
        ledger = self._get_ledger(account_id)
        failed_ids = ledger.list_failed_item_ids(task_id, include_conflicts=False)
        removed = ledger.clear_failed_items(task_id)
        if failed_ids and (purge_target or purge_private):
            self._safe_purge_task_staging(
                purge_target,
                purge_private,
                failed_ids=failed_ids,
                shared_normal=True,
                shared_private=True,
                task=task,
            )
        return {"cleared": removed}

    def enqueue_resolve_conflicts(self, task_id: str, actions: Any, default_action: Any = None) -> dict[str, Any]:
        allowed = {"keep_cloud", "keep_local", "keep_both"}
        if actions is None:
            actions = []
        if not isinstance(actions, list) or len(actions) > MAX_REPAIR_ACTIONS:
            raise MiCloudError("REBUILD_INVALID_ACTIONS", "冲突操作参数无效或过多", 400)
        if default_action is not None and (not isinstance(default_action, str) or default_action not in allowed):
            raise MiCloudError("REBUILD_INVALID_ACTIONS", "批量冲突操作无效", 400)
        selected = {}
        for action in actions:
            if not isinstance(action, dict):
                raise MiCloudError("REBUILD_INVALID_ACTIONS", "冲突操作参数无效", 400)
            iid, value = action.get("itemId"), action.get("action")
            if not isinstance(iid, str) or not iid or not isinstance(value, str) or value not in allowed or iid in selected:
                raise MiCloudError("REBUILD_INVALID_ACTIONS", "冲突项或操作无效", 400)
            selected[iid] = value
        with self._lock:
            task = self._tasks.get(task_id)
            if not task:
                raise MiCloudError("TASK_NOT_FOUND", "备份任务不存在", 404)
            if task.get("rebuildPending"):
                raise MiCloudError("REBUILD_PENDING", "请先完成原位重建", 409)
            ledger = self._get_ledger(str(task["accountId"]))
            pending = {row["itemId"]: row for row in ledger.list_rebuild_conflicts(task_id)}
            if not selected.keys() <= pending.keys():
                raise MiCloudError("REBUILD_INVALID_ACTIONS", "冲突项已变化，请刷新后重试", 400)
            if default_action is not None:
                selected = {iid: selected.get(iid, default_action) for iid in pending}
            if not selected or any(value not in pending[iid].get("allowedDecisions", ["keep_local"]) for iid, value in selected.items()):
                raise MiCloudError("REBUILD_INVALID_ACTIONS", "请为冲突项选择适用的处理方式", 400)
            try:
                prepare_conflict_actions(pending, selected)
            except RebuildUserError as exc:
                raise MiCloudError("REBUILD_INVALID_ACTIONS", str(exc), 400) from exc
            return self.enqueue_task(task_id, mode="resolve_conflicts", trigger_type="resolve_conflicts",
                extra={"actions": [{"itemId": iid, "action": action} for iid, action in selected.items()]})

    def open_rebuild_report(self, task_id: str, run_id: str):
        with self._lock:
            task = self._tasks.get(task_id)
            if not task:
                raise MiCloudError("TASK_NOT_FOUND", "备份任务不存在", 404)
            path = self._get_ledger(str(task["accountId"])).get_run_local_only_report(run_id, task_id)
            base = str(task["targetDir"]).rstrip("/") + "/_history/"
            if not isinstance(path, str) or not path.startswith(base) or not re.fullmatch(
                    r"rebuild-local-only-[0-9]{8}-[0-9]{6}\.txt", path[len(base):]):
                raise MiCloudError("REBUILD_REPORT_NOT_FOUND", "文件清单不存在", 404)
            _, host = self.sandbox.normalize_logical_and_host_path(path)
            try:
                st = os.lstat(host)
                if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                    raise MiCloudError("REBUILD_REPORT_NOT_FOUND", "文件清单无法读取", 404)
                fd = os.open(host, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
                try:
                    opened = os.fstat(fd)
                    if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
                            or (opened.st_dev, opened.st_ino) != (st.st_dev, st.st_ino)):
                        raise MiCloudError("REBUILD_REPORT_NOT_FOUND", "文件清单无法读取", 404)
                    stream = os.fdopen(fd, "rb")
                except BaseException:
                    os.close(fd)
                    raise
                return stream, opened.st_size, path[len(base):]
            except OSError as exc:
                raise MiCloudError("REBUILD_REPORT_NOT_FOUND", "文件清单无法读取", 404) from exc

    def get_verify_report(self, task_id: str) -> dict[str, Any]:
        with self._lock:
            task = self._tasks.get(task_id)
            if not task:
                raise MiCloudError("TASK_NOT_FOUND", "备份任务不存在", 404)
            account_id = str(task["accountId"])
        if account_id not in self._accounts_meta:
            return {"taskId": task_id, "report": None}
        report = self._get_ledger(account_id).get_verify_report(task_id, include_items=True)
        return {"taskId": task_id, "report": report}

    def enqueue_verify(self, task_id: str, *, verify_mode: str = "quick") -> dict[str, Any]:
        mode = str(verify_mode or "quick").strip().lower()
        if mode not in VALID_VERIFY_MODES:
            raise MiCloudError("VERIFY_INVALID_MODE", "无效的校验模式（仅支持 quick 或 deep）", 400)
        return self.enqueue_task(task_id, mode="verify", trigger_type="verify", extra={"verifyMode": mode})

    def enqueue_repair(self, task_id: str, actions: list[dict[str, Any]]) -> dict[str, Any]:
        if not isinstance(actions, list) or not actions:
            raise MiCloudError("REPAIR_NO_ACTIONS", "请至少勾选一项要补拉或处理的文件", 400)
        if len(actions) > MAX_REPAIR_ACTIONS:
            raise MiCloudError("REPAIR_TOO_MANY", f"单次补拉最多处理 {MAX_REPAIR_ACTIONS} 项", 400)
        dedup: dict[str, str] = {}
        for entry in actions:
            if not isinstance(entry, dict):
                raise MiCloudError("REPAIR_INVALID_ACTION", "补拉参数格式无效", 400)
            iid = str(entry.get("itemId") or "").strip()
            act = str(entry.get("action") or "").strip().lower()
            if not iid or act not in VALID_REPAIR_ACTIONS:
                raise MiCloudError("REPAIR_INVALID_ACTION", "无效的补拉项或操作类型", 400)
            dedup[iid] = act
        validated = [{"itemId": k, "action": v} for k, v in dedup.items()]
        return self.enqueue_task(task_id, mode="repair", trigger_type="repair", extra={"actions": validated})

    def list_runs(self, *, task_id: str | None = None, limit: int | None = None) -> list[dict[str, Any]]:
        eff_limit = self.get_run_history_limit() if limit is None else max(1, min(int(limit), 200))
        rows: list[dict[str, Any]] = []
        with self._lock:
            account_ids = sorted(self._accounts_meta, reverse=True)
        for aid in account_ids:
            try:
                rows.extend(self._get_ledger(aid).list_runs(task_id=task_id, limit=eff_limit))
            except Exception:
                continue
        # Stable sort keeps account-ID ties and each ledger's rowid-desc order
        # consistent with retention, even for several runs in the same second.
        rows.sort(key=lambda r: r.get("startedAt", 0), reverse=True)
        return rows[:eff_limit]

    # ------------------------------------------------------------------
    # Global Serial Queue & Execution
    # ------------------------------------------------------------------

    def enqueue_task(
        self,
        task_id: str,
        *,
        mode: str = "sync",
        trigger_type: str = "manual",
        extra: dict[str, Any] | None = None,
        retry_failed_only: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise MiCloudError("TASK_NOT_FOUND", "备份任务不存在", 404)
            if task.get("rebuildReviewRequired"):
                raise MiCloudError("REBUILD_REVIEW_REQUIRED", "这是旧版离线样板留下的任务，不能启动或编辑。请保留本地文件并重新创建任务", 409)
            task_name = str(task.get("name") or "")
            task_type = str(task.get("taskType") or "gallery")
            account_id = str(task.get("accountId") or "")
            if account_id not in self._accounts_meta:
                raise MiCloudError(
                    "ACCOUNT_NOT_FOUND",
                    "该任务所属小米账号已移除，请先编辑任务重新绑定账号",
                    404,
                )
            if task.get("rebuildPending"):
                if mode == "retry_failed" and retry_failed_only:
                    return {
                        "queued": False,
                        "skipped": True,
                        "rebuildPending": True,
                        "reason": "rebuild_pending",
                        "taskId": task_id,
                        "mode": "retry_failed",
                    }
                if task.get("lastRunStatus") == "cancelled" and trigger_type in ("schedule", "realtime"):
                    return {"queued": False, "taskId": task_id, "mode": "rebuild_sync", "paused": True}
                if mode in ("sync", "retry_failed"):
                    mode = "rebuild_sync"
                elif mode != "rebuild_sync":
                    raise MiCloudError("REBUILD_PENDING", "请先完成原位重建", 409)
            extra_map = dict(extra or {})
            is_forget_only_repair = mode == "repair" and all(
                str(a.get("action") or "") == "forget" for a in (extra_map.get("actions") or [])
            )
            if mode == "repair":
                ledger = self._get_ledger(account_id)
                if any(ledger.is_rebuild_conflict_pending(task_id, str(a.get("itemId") or ""))
                       for a in extra_map.get("actions") or []):
                    raise MiCloudError("REBUILD_CONFLICT", "请在重建冲突列表中处理该项", 409)
            if mode in ("sync", "retry_failed", "rebuild_sync", "resolve_conflicts") or (mode == "repair" and not is_forget_only_repair):
                priv_eff = (
                    str(task.get("privateEffectivePath") or "")
                    if (task.get("includePrivateAlbum") or task.get("includePrivateNotes"))
                    else ""
                )
                self._assert_no_cross_type_dir_conflict_locked(
                    task_id=task_id,
                    task_type=task_type,
                    target_dir=str(task.get("targetDir") or ""),
                    private_eff=priv_eff,
                )
            with self._queue_cond:
                if self._stop_event.is_set():
                    raise MiCloudError("SERVICE_STOPPING", "服务正在停止，请稍后重试", 503)
                if self._active_job is not None and self._active_job["taskId"] == task_id:
                    return {"queued": False, "alreadyRunning": True, "taskId": task_id}
                for j in self._queue:
                    if j["taskId"] == task_id:
                        return {
                            "queued": False,
                            "alreadyQueued": True,
                            "queuedMode": str(j.get("mode") or "sync"),
                            "taskId": task_id,
                        }
                if mode == "rebuild_sync" and task.get("lastRunStatus") == "cancelled":
                    resumed = dict(task, lastRunStatus="interrupted", lastRunMessage="原位重建待继续")
                    self._persist_task_locked(task_id, resumed, reset_target=False)
                self._queue.append(
                    {
                        "taskId": task_id,
                        "taskName": task_name,
                        "taskType": task_type,
                        "accountId": account_id,
                        "mode": mode,
                        "triggerType": trigger_type,
                        "extra": dict(extra or {}),
                    }
                )
                self._notify_queued(task_id, task_name, mode, task_type)
                self._queue_cond.notify_all()
        return {"queued": True, "taskId": task_id, "mode": mode}

    def stop_task(self, task_id: str) -> dict[str, Any]:
        stopped = False
        removed_modes: list[str] = []
        stopping_rebuild = False
        with self._lock:
            with self._queue_cond:
                self._pending_realtime_tasks.discard(task_id)
                kept: collections.deque[dict[str, Any]] = collections.deque()
                for j in self._queue:
                    if j["taskId"] == task_id:
                        removed_modes.append(str(j.get("mode") or "sync"))
                        stopped = True
                    else:
                        kept.append(j)
                self._queue = kept
                if self._active_job is not None and self._active_job["taskId"] == task_id:
                    self._active_job["cancel"].set()
                    stopping_rebuild = self._active_job["mode"] == "rebuild_sync"
                    stopped = True
            if stopping_rebuild or "rebuild_sync" in removed_modes:
                task = self._tasks.get(task_id)
                if task and task.get("rebuildPending"):
                    task["lastRunStatus"] = "cancelled"
                    task["lastRunMessage"] = "原位重建已停止，重新运行任务可以继续。"
                    self._save_config_locked()
        for rm in removed_modes:
            self._notify_remove(task_id, rm)
        return {"stopped": stopped}

    def run_next_job_sync(self) -> bool:
        """Execute a single queued job synchronously (used by worker thread and tests)."""
        with self._lock:
            with self._queue_cond:
                if self._stop_event.is_set() or not self._queue or self._active_job is not None:
                    return False
                job = self._queue.popleft()
                cancel_ev = threading.Event()
                raw_task = self._tasks.get(str(job["taskId"]))
                task_snapshot = copy.deepcopy(raw_task) if raw_task is not None else None
                active_roots = tuple(_task_root_paths(task_snapshot)) if task_snapshot is not None else ()
                init_phase = (
                    "verifying"
                    if job["mode"] == "verify"
                    else "repairing"
                    if job["mode"] == "repair"
                    else "preparing"
                )
                self._active_job = {
                    "taskId": job["taskId"],
                    "taskName": str(job.get("taskName") or ""),
                    "taskType": str(job.get("taskType") or "gallery"),
                    "accountId": str(job.get("accountId") or ""),
                    "mode": job["mode"],
                    "triggerType": job["triggerType"],
                    "extra": dict(job.get("extra") or {}),
                    "taskSnapshot": task_snapshot,
                    "activeRoots": active_roots,
                    "cancel": cancel_ev,
                    "progress": {
                        "phase": init_phase,
                        "mode": job["mode"],
                        "currentFile": "",
                        "downloaded": 0,
                        "skipped": 0,
                        "failed": 0,
                        "bytes": 0,
                        "processed": 0,
                        "totalItems": None,
                        "percent": None,
                    },
                }
        final_status = "failed"
        followup_tid: str | None = None
        try:
            final_status = self._execute_job(
                job["taskId"],
                job["mode"],
                job["triggerType"],
                cancel_ev,
                extra=job.get("extra") or {},
                task_snapshot=task_snapshot,
            )
        finally:
            with self._queue_cond:
                self._active_job = None
                tid = str(job["taskId"])
                if tid in self._pending_realtime_tasks:
                    self._pending_realtime_tasks.discard(tid)
                    if (
                        not self._stop_event.is_set()
                        and not cancel_ev.is_set()
                        and final_status not in ("cancelled", "auth_expired", "e2ee_required")
                    ):
                        followup_tid = tid
                self._queue_cond.notify_all()
        if followup_tid:
            should_enqueue = False
            with self._lock:
                t = self._tasks.get(followup_tid)
                aid = str(t.get("accountId") or "") if t else ""
                meta = self._accounts_meta.get(aid) if aid else None
                if (
                    t is not None
                    and meta is not None
                    and str(meta.get("status") or "ok") != "auth_expired"
                    and bool(t.get("enabled", True))
                    and bool(t.get("realtimeEnabled", False))
                ):
                    should_enqueue = True
            if should_enqueue:
                try:
                    self.enqueue_task(followup_tid, mode="sync", trigger_type="realtime")
                except MiCloudError as exc:
                    self._record_auto_trigger_block(followup_tid, "realtime", exc)
        return True

    def _update_progress(self, **kwargs: Any) -> None:
        with self._queue_cond:
            if self._active_job is not None:
                self._active_job["progress"].update(kwargs)
                snap = dict(self._active_job["progress"])
                tid = str(self._active_job["taskId"])
                tname = str(self._active_job.get("taskName") or "")
                ttype = str(self._active_job.get("taskType") or "gallery")
                mode = str(self._active_job.get("mode") or "sync")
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
        self._notify_running(
            tid,
            tname,
            mode,
            task_type=ttype,
            stage=stage_map.get(phase, "执行中"),
            detail=detail,
            percent=pct,
        )

    def _make_rebuild_ownership_checker(self, task: dict[str, Any], cancel_event: threading.Event):
        task_id = str(task["id"])
        account_id = str(task["accountId"])
        task_type = str(task.get("taskType") or "gallery")
        roots = {root: self._resolve_path_keys(root) for root in _task_root_paths(task)}
        with self._lock:
            account_gen = self._session_gens.get(account_id, 0)

        def check_ownership(root: str) -> None:
            with self._lock:
                if cancel_event.is_set() or self._stop_event.is_set():
                    raise TaskCancelledError("原位重建已停止")
                current = self._tasks.get(task_id)
                if (current is None or rebuild_scope(current) != rebuild_scope(task)
                        or self._session_gens.get(account_id, 0) != account_gen
                        or root not in roots or self._resolve_path_keys(root) != roots[root]):
                    raise MiCloudError("REBUILD_CHANGED", "账号、任务或目标目录已变化，请重新运行", 409)
                self._assert_no_cross_type_dir_conflict_locked(
                    task_id=task_id, task_type=task_type, target_dir=task["targetDir"],
                    private_eff=task.get("privateEffectivePath") or "",
                )

        return check_ownership

    @staticmethod
    def _release_if_renamed_keep_local(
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

    def _reclassify_incomplete_rebuild_items(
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
        return self.rebuild_provider.reclassify_incomplete_items(
            task, ledger=ledger, item_ids=incomplete_ids, cancel=cancel_event,
            check_ownership=self._make_rebuild_ownership_checker(task, cancel_event),
            progress=self._update_progress, stats=stats,
        )

    @staticmethod
    def _skip_retained(ledger, task_id, item_id, album_id, choice, digest, stats, *, path=""):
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

    def _apply_sidecar_choice(self, task, ledger, item_id, album_id, choice, payload, cancel, *, primary=None, event=None, shared=False) -> bool:
        """Sidecars aren't media ledger rows; their own keep-local/copy choices still survive."""
        digest = hashlib.sha1(payload).hexdigest()
        retained = {"failed": 0, "skipped": 0}
        if self._skip_retained(ledger, task["id"], item_id, album_id, choice, digest, retained):
            return not retained["failed"]
        rel = choice["actualPath"]
        logical = rel if rel.startswith("/") else f"{task['targetDir'].rstrip('/')}/{rel}"
        _, host = self.sandbox.normalize_logical_and_host_path(logical)
        try:
            exists, actual = self._inspect_existing_structured_file(host)
            if primary and (not exists or actual != digest or choice["cloudSha1"] != digest):
                _, primary_host = self._resolve_synced_item_paths(task, primary)
                if not primary_host.is_file():
                    raise MiCloudError("REBUILD_COPY_CHANGED", "主文件缺失，未更新伴随文件。", 409)
                self._check_rebuild_copy(primary_host, primary["diskSha1"], cancel)
            if exists and actual == digest:
                if choice["cloudSha1"] != digest:
                    ledger.update_generated_copy_digest(task["id"], item_id, digest)
                ledger.remove_failed_item(task["id"], item_id)
                return True
            if exists and actual != choice["cloudSha1"]:
                raise MiCloudError("REBUILD_COPY_CHANGED", "伴随文件的本地副本已被修改，未覆盖。", 409)
            atomic_write_bytes_file(self.sandbox, logical, payload, cancel_event=cancel, overwrite=exists,
                before_commit_hook=lambda path: self._check_rebuild_copy(path, choice["cloudSha1"], cancel))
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
    def _check_rebuild_copy(host, disk_sha1, cancel_event):
        if (host.is_symlink() or (host.exists() and
                (not host.is_file() or _file_sha1_cancellable(host, cancel_event) != disk_sha1))):
            raise MiCloudError("REBUILD_COPY_CHANGED", "云端副本已被本地修改，未覆盖。请重新预览原位重建。", 409)

    def _attachment_copy_output(self, rel_path, row, host, cancel):
        """Only a copy still matching this item's recorded path and bytes is writable."""
        if not rel_path:
            return {}
        disk_sha1 = row.get("diskSha1") if row and row["relPath"] == rel_path else None
        def check(path):
            self._check_rebuild_copy(path, disk_sha1, cancel)
        if not host.exists() and not host.is_symlink():
            return {"force_target_path": host, "repair_mode": "redownload"}
        check(host)
        return {"force_target_path": host, "repair_mode": "overwrite", "before_commit_hook": check}

    def _rebuild_media_output(self, task, ledger, item_id, choice, default_rel, sidecar, cancel_event):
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
        _, host = self.sandbox.normalize_logical_and_host_path(logical)
        row = row or {}

        def check_copy(path: Path) -> None:
            self._check_rebuild_copy(path, row.get("diskSha1"), cancel_event)

        check_copy(host)
        return rel, {"path_allowed": allowed, "force_target_path": host, "repair_mode": "overwrite",
                     "before_commit_hook": check_copy}

    def _make_item_progress_emitter(
        self,
        stats: dict[str, int],
        total_items: int | None,
        allow_complete: bool,
        *,
        phase: str | None = None,
        current_file: str | None = None,
        file_total: int = 0,
    ) -> Callable[..., None]:
        default_phase = phase
        default_current_file = current_file
        default_file_total = file_total

        def _emit(
            *,
            phase: str | None = None,
            current_file: str | None = None,
            bytes_val: int | None = None,
            file_bytes: int = 0,
            file_total: int | None = None,
        ) -> None:
            processed_now = stats["downloaded"] + stats["skipped"] + stats["failed"]
            effective_phase = default_phase if phase is None else phase
            effective_file = default_current_file if current_file is None else current_file
            effective_file_total = default_file_total if file_total is None else file_total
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
                    current_file_total=effective_file_total,
                    allow_complete=allow_complete,
                ),
            }
            if effective_phase is not None:
                payload["phase"] = effective_phase
            if effective_file is not None:
                payload["currentFile"] = effective_file
            if bytes_val is not None:
                payload["bytes"] = bytes_val
            self._update_progress(**payload)

        return _emit

    def _process_single_item(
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
        _emit_item_progress = self._make_item_progress_emitter(stats, total_items, allow_complete)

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
            priv_parent_logical, _ = self.sandbox.normalize_logical_and_host_path(str(task["privateParentPath"]))
            _, target_logical, target_host = validate_private_album_target(
                self.sandbox,
                priv_parent_logical,
                str(task["privateFolderName"]),
                bool(task.get("privateHideDot", True)),
            )
            target_key = f"{target_logical}/{file_name}"
        else:
            root_logical, _ = self.sandbox.normalize_logical_and_host_path(str(task["targetDir"]))
            alb_dir = sanitize_album_dir_name(album_names.get(album_id, f"相册_{album_id[-6:]}"), album_id)
            rel_parts = compute_target_rel_path(str(task.get("dirPreset") or "album_flat"), alb_dir, file_name, date_taken_ms)
            target_key = "/".join(rel_parts)
        known_album_dir = private or album_id in album_names
        choice = self._release_if_renamed_keep_local(
            ledger, task, item_id, choice, target_key, allow_dir_change=known_album_dir, primary_id=item_id,
        )
        sidecar_choice = self._release_if_renamed_keep_local(
            ledger, task, "sidecar:" + item_id, sidecar_choice, target_key + ".xmp",
            allow_dir_change=known_album_dir, primary_id=item_id, sidecar_suffix=".xmp",
        )

        def publish_companion(primary=None):
            if not sidecar_choice:
                return True
            return self._apply_sidecar_choice(task, ledger, "sidecar:" + item_id, album_id, sidecar_choice,
                render_xmp_sidecar(item, album_name=album_names.get(album_id, "")), cancel_event,
                primary=primary, event=item, shared=is_shared)
        retained = {"failed": 0, "skipped": 0}
        if self._skip_retained(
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
            self._prepare_pending_root_for_write(task, target_logical, consume=False)

            def _ensure_dir() -> Path:
                self._prepare_pending_root_for_write(task, target_logical)
                self.sandbox.ensure_host_dir(priv_parent_logical, validate_new_segments=True)
                _, resolved = self.sandbox.ensure_host_dir(target_logical, validate_new_segments=False)
                return resolved
        else:
            dir_parts = rel_parts[:-1]
            dest_logical = f"{root_logical.rstrip('/')}/{'/'.join(dir_parts)}" if dir_parts else root_logical
            _, dest_dir = self.sandbox.normalize_logical_and_host_path(dest_logical)
            rel_path_display = target_key
            self._prepare_pending_root_for_write(task, dest_logical, consume=False)

            def _ensure_dir() -> Path:
                self._prepare_pending_root_for_write(task, dest_logical)
                _, resolved = self.sandbox.ensure_host_dir(dest_logical, validate_new_segments=True)
                return resolved

        known_disk_sha1s = ledger.find_known_disk_sha1s(item_id)
        last_exc: Exception | None = None
        for attempt in range(1, MAX_ITEM_ATTEMPTS + 1):
            if cancel_event.is_set():
                raise TaskCancelledError("任务已停止")
            in_flight_lock = threading.Lock()
            in_flight_bytes = 0

            def _on_chunk_bytes(delta: int) -> None:
                nonlocal in_flight_bytes
                with in_flight_lock:
                    in_flight_bytes += int(delta)
                    cur = in_flight_bytes
                _emit_item_progress(
                    bytes_val=stats["bytes"] + cur,
                    file_bytes=cur,
                    file_total=item_total_bytes,
                )

            try:
                copy_rel, output = self._rebuild_media_output(task, ledger, item_id, choice, rel_path_display,
                    ".xmp" if task.get("xmpSidecar") and not sidecar_choice else "", cancel_event)
                if copy_rel:
                    rel_path_display = copy_rel
                    dest_dir = output["force_target_path"].parent
                    file_name = output["force_target_path"].name
                    logical = copy_rel if copy_rel.startswith("/") else f"{task['targetDir'].rstrip('/')}/{copy_rel}"
                    def _ensure_dir():
                        return self.sandbox.ensure_host_dir(logical.rpartition("/")[0], validate_new_segments=False)[1]
                res = download_and_decrypt_item(
                    client,
                    item,
                    is_shared=is_shared,
                    gallery_keys=gallery_keys,
                    sandbox=self.sandbox,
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
                return
            except ItemDeletedOnCloudError:
                cleanup_logical = target_logical if album_id == PRIVATE_ALBUM_ID else dest_logical
                if not self._staging_cleanup_touches_pending_root(task, cleanup_logical):
                    purge_staging_parts(dest_dir, item_ids={item_id})
                ledger.remove_failed_item(task_id, item_id)
                stats["skipped"] += 1
                _emit_item_progress()
                return
            except (TaskCancelledError, E2eeError) as exc:
                if isinstance(exc, E2eeError) and exc.code == "E2EE_UNLOCK_REQUIRED":
                    raise
                if isinstance(exc, TaskCancelledError):
                    raise
                last_exc = exc
                break
            except MiCloudError as exc:
                if exc.code == "AUTH_EXPIRED":
                    raise
                last_exc = exc
                if exc.code in ("STAGING_DIR_UNSAFE", "REBUILD_COPY_CHANGED", "REBUILD_PRIVATE_SCOPE_CHANGED"):
                    break
            except SecurityBoundaryError:
                raise
            except Exception as exc:
                last_exc = exc
            _emit_item_progress(bytes_val=stats["bytes"])
            if attempt < MAX_ITEM_ATTEMPTS and self._retry_backoff_sec > 0:
                cancel_event.wait(self._retry_backoff_sec * attempt)

        stats["failed"] += 1
        _emit_item_progress()
        ledger.record_failed_item(
            task_id=task_id,
            item_id=item_id,
            album_id=album_id,
            is_shared=is_shared,
            file_name=file_name,
            error_code=getattr(last_exc, "code", "DOWNLOAD_FAILED"),
            error_message=str(last_exc or "下载失败") + (scope_hint if getattr(last_exc, "code", "") == "REBUILD_PRIVATE_SCOPE_CHANGED" else ""),
            attempts=attempt,
            item_json=json.dumps(item, ensure_ascii=False),
        )

    def _process_single_recording(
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
        _emit_rec_progress = self._make_item_progress_emitter(stats, total_items, allow_complete)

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
        choice = self._release_if_renamed_keep_local(
            ledger, task, item_id, ledger.get_rebuild_decision(task_id, item_id), rel_path_display,
            primary_id=item_id,
        )
        sidecar_choice = self._release_if_renamed_keep_local(
            ledger, task, "sidecar:" + item_id, sidecar_choice, rel_path_display + ".json",
            primary_id=item_id, sidecar_suffix=".json",
        )

        def publish_companion(primary=None):
            if not sidecar_choice:
                return True
            return self._apply_sidecar_choice(task, ledger, "sidecar:" + item_id, str(item.get("category") or "recorder"), sidecar_choice,
                render_recorder_sidecar(item), cancel_event, primary=primary, event=item)
        retained = {"failed": 0, "skipped": 0}
        if self._skip_retained(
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

        root_logical, _ = self.sandbox.normalize_logical_and_host_path(str(task["targetDir"]))
        dir_parts = rel_parts[:-1]
        dest_logical = f"{root_logical.rstrip('/')}/{'/'.join(dir_parts)}" if dir_parts else root_logical
        _, dest_dir = self.sandbox.normalize_logical_and_host_path(dest_logical)
        self._prepare_pending_root_for_write(task, dest_logical, consume=False)

        def _ensure_dir() -> Path:
            self._prepare_pending_root_for_write(task, dest_logical)
            _, resolved = self.sandbox.ensure_host_dir(dest_logical, validate_new_segments=True)
            return resolved

        known_disk_sha1s = ledger.find_known_disk_sha1s(item_id)
        last_exc: Exception | None = None
        for attempt in range(1, MAX_ITEM_ATTEMPTS + 1):
            if cancel_event.is_set():
                raise TaskCancelledError("任务已停止")
            in_flight_lock = threading.Lock()
            in_flight_bytes = 0

            def _on_chunk_bytes(delta: int) -> None:
                nonlocal in_flight_bytes
                with in_flight_lock:
                    in_flight_bytes += int(delta)
                    cur = in_flight_bytes
                _emit_rec_progress(
                    bytes_val=stats["bytes"] + cur,
                    file_bytes=cur,
                    file_total=item_total_bytes,
                )

            try:
                copy_rel, output = self._rebuild_media_output(task, ledger, item_id, choice, rel_path_display,
                    ".json" if task.get("metadataSidecar") and not sidecar_choice else "", cancel_event)
                if copy_rel:
                    rel_path_display = copy_rel
                    dest_dir = output["force_target_path"].parent
                    file_name = output["force_target_path"].name
                    logical = copy_rel if copy_rel.startswith("/") else f"{task['targetDir'].rstrip('/')}/{copy_rel}"
                    def _ensure_dir():
                        return self.sandbox.ensure_host_dir(logical.rpartition("/")[0], validate_new_segments=False)[1]
                res = download_and_decrypt_recording(
                    client,
                    item,
                    micloud_keys=micloud_keys,
                    sandbox=self.sandbox,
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
                return
            except ItemDeletedOnCloudError:
                if not self._staging_cleanup_touches_pending_root(task, dest_logical):
                    purge_staging_parts(dest_dir, item_ids={item_id})
                ledger.remove_failed_item(task_id, item_id)
                stats["skipped"] += 1
                _emit_rec_progress()
                return
            except (TaskCancelledError, E2eeError) as exc:
                if isinstance(exc, E2eeError) and exc.code == "E2EE_UNLOCK_REQUIRED":
                    raise
                if isinstance(exc, TaskCancelledError):
                    raise
                last_exc = exc
                break
            except MiCloudError as exc:
                if exc.code == "AUTH_EXPIRED":
                    raise
                last_exc = exc
                if exc.code in ("STAGING_DIR_UNSAFE", "REBUILD_COPY_CHANGED", "REBUILD_PRIVATE_SCOPE_CHANGED"):
                    break
            except SecurityBoundaryError:
                raise
            except Exception as exc:
                last_exc = exc
            _emit_rec_progress(bytes_val=stats["bytes"])
            if attempt < MAX_ITEM_ATTEMPTS and self._retry_backoff_sec > 0:
                cancel_event.wait(self._retry_backoff_sec * attempt)

        stats["failed"] += 1
        _emit_rec_progress()
        ledger.record_failed_item(
            task_id=task_id,
            item_id=item_id,
            album_id=category,
            is_shared=False,
            file_name=file_name,
            error_code=getattr(last_exc, "code", "DOWNLOAD_FAILED"),
            error_message=str(last_exc or "下载失败"),
            attempts=attempt,
            item_json=json.dumps(item, ensure_ascii=False),
        )

    def _process_single_drive_file(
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
            choice = self._release_if_renamed_keep_local(
                ledger, task, file_id, ledger.get_rebuild_decision(task_id, file_id), target_key,
            )
            if self._skip_retained(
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
        self._prepare_pending_root_for_write(task, target_logical, consume=False)
        parent_logical = target_logical.rsplit("/", 1)[0]

        _emit_drive_progress = self._make_item_progress_emitter(
            stats,
            total_items,
            allow_complete,
            phase="downloading",
            current_file=rel_path_display,
            file_total=size,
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
                _, target_host = self.sandbox.normalize_logical_and_host_path(target_logical)
                if _regular_sha1_matches(target_host, prev_accepted):
                    stats["skipped"] += 1
                    _emit_drive_progress()
                    return

        if target_host is None:
            _, target_host = self.sandbox.normalize_logical_and_host_path(target_logical)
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
            self._prepare_pending_root_for_write(task, parent_logical)
            _, resolved = self.sandbox.ensure_host_dir(parent_logical, validate_new_segments=False)
            return resolved

        if prev_row is not None:
            prev_host: Path | None = None
            if prev_rel and prev_rel != rel_path_display:
                try:
                    _, prev_host = self._resolve_synced_item_paths(task, prev_row)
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
                        self._prepare_pending_root_for_write(task, dest_logical)
                        relocate_or_copy_drive_file(
                            self.sandbox,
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
                        self._log(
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
                _, hist_root_host = self.sandbox.normalize_logical_and_host_path(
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
                    _, resolved_prev_host = self._resolve_synced_item_paths(task, prev_row)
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
                            archived = archive_drive_file_to_history(
                                self.sandbox,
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
                self._check_rebuild_copy(final_path, prev_disk_sha1, cancel_event)
                if archive is not None:
                    archive(final_path)

            before_commit_hook = _guard_rebuild_copy

        known_disk_sha1s = set() if is_content_update else ledger.find_known_disk_sha1s(file_id)

        base_bytes = stats["bytes"]
        file_bytes_acc = 0
        progress_lock = threading.Lock()
        last_emit = 0.0

        def _on_chunk_bytes(delta: int) -> None:
            nonlocal file_bytes_acc, last_emit
            with progress_lock:
                file_bytes_acc += int(delta)
                now_m = time.monotonic()
                if now_m - last_emit < 0.25:
                    return
                last_emit = now_m
                cur_fb = file_bytes_acc
            _emit_drive_progress(file_bytes=cur_fb, bytes_val=base_bytes + cur_fb)

        last_exc: Exception | None = None
        committed = False
        try:
            for attempt in range(1, MAX_ITEM_ATTEMPTS + 1):
                if cancel_event.is_set():
                    raise TaskCancelledError("任务已停止")
                file_bytes_acc = 0
                last_emit = 0.0
                _emit_drive_progress(bytes_val=stats["bytes"])
                try:
                    res = download_drive_file(
                        client,
                        file_id=file_id,
                        expected_sha1=sha1,
                        expected_size=size,
                        modify_time_ms=modify_time_ms,
                        micloud_keys=micloud_keys,
                        sandbox=self.sandbox,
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
                                archive_drive_file_to_history(
                                    self.sandbox,
                                    task_target_dir,
                                    post_commit_prev_host,
                                    post_commit_prev_rel,
                                    cancel_event=cancel_event,
                                )
                            except (MiCloudError, SecurityBoundaryError, FileNotFoundError, OSError) as exc:
                                self._log(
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
                    return
                except ItemDeletedOnCloudError:
                    if not self._staging_cleanup_touches_pending_root(task, parent_logical):
                        purge_staging_parts(dest_dir, item_ids={file_id})
                    ledger.remove_failed_item(task_id, file_id)
                    stats["skipped"] += 1
                    _emit_drive_progress()
                    return
                except (TaskCancelledError, E2eeError) as exc:
                    if isinstance(exc, E2eeError) and exc.code == "E2EE_UNLOCK_REQUIRED":
                        raise
                    if isinstance(exc, TaskCancelledError):
                        raise
                    last_exc = exc
                    break
                except MiCloudError as exc:
                    if exc.code in ("AUTH_EXPIRED", "DRIVE_PRIVACY_WITHDRAWN"):
                        raise
                    last_exc = exc
                    if exc.code in ("STAGING_DIR_UNSAFE", "REPAIR_TARGET_EXISTS", "DRIVE_TARGET_UNSAFE", "REBUILD_COPY_CHANGED"):
                        break
                except SecurityBoundaryError:
                    raise
                except Exception as exc:
                    last_exc = exc
                _emit_drive_progress(bytes_val=stats["bytes"])
                if attempt < MAX_ITEM_ATTEMPTS and self._retry_backoff_sec > 0:
                    cancel_event.wait(self._retry_backoff_sec * attempt)
        finally:
            if not committed:
                _rollback_uncommitted_archive()

        stats["failed"] += 1
        _emit_drive_progress()
        payload_with_rel = dict(item)
        payload_with_rel["_relSegs"] = list(rel_segs)
        payload_with_rel["_topFolderId"] = top_folder_id
        ledger.record_failed_item(
            task_id=task_id,
            item_id=file_id,
            album_id=top_folder_id or DRIVE_ROOT_FOLDER_ID,
            is_shared=False,
            file_name=file_name,
            error_code=getattr(last_exc, "code", "DOWNLOAD_FAILED"),
            error_message=str(last_exc or "下载失败"),
            attempts=attempt,
            item_json=json.dumps(payload_with_rel, ensure_ascii=False),
        )

    def _resolve_synced_item_paths(self, task: dict[str, Any], row: dict[str, Any]) -> tuple[str, Path]:
        rel = str(row.get("relPath") or "").strip()
        if str(row.get("albumId") or "") in (PRIVATE_ALBUM_ID, PRIVATE_NOTE_FOLDER_ID) and rel.startswith("/"):
            logical = rel
        elif rel.startswith("/"):
            logical = rel
        else:
            logical = f"{str(task['targetDir']).rstrip('/')}/{rel.lstrip('/')}"
        return self.sandbox.normalize_logical_and_host_path(logical)

    def _inspect_existing_structured_file(self, host_path: Path) -> tuple[bool, str | None]:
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

    def _structured_file_sha1(self, host_path: Path) -> str | None:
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

    @staticmethod
    def _archive_rel_path(ledger, task_id, kind):
        # Never read a retained original as the baseline for a generated master archive.
        name = f"{kind}_archive.json"
        choice = ledger.get_rebuild_decision(task_id, f"{kind}:json")
        if choice and choice["action"] == "pending_conflict":
            return None
        if choice and choice["action"] == "keep_both":
            name = choice["actualPath"]
        if ledger.is_rebuild_path_retained(task_id, name, item_id=f"{kind}:json"):
            return None
        return name

    @staticmethod
    def _managed_structured_sha1(ledger, task_id, item_id, rel, choice):
        """None means unmanaged; an empty digest is a claimed copy without evidence."""
        if not choice and not ledger.get_rebuild_committed(task_id):
            return None
        row = ledger.get_synced_item(task_id, item_id)
        if row and row["relPath"] == rel:
            return row["diskSha1"] or ""
        if choice and not row and item_id in ("sms:json", "calllog:json"):
            return choice["cloudSha1"]  # survives an explicit forget of a managed master copy
        return "" if choice else None

    def _read_archive_baseline(self, ledger, task_id, kind, rel, logical, *, sync_stats=None):
        """Check the exact bytes we parsed, before they can contribute records to an export."""
        if rel is None:
            return None, None
        h = hashlib.sha1()
        raw = read_existing_json_file(self.sandbox, logical, digest_update=h.update)
        if raw is None:
            return None, None
        item_id = f"{kind}:json"
        digest = h.hexdigest()
        choice = ledger.get_rebuild_decision(task_id, item_id)
        expected = self._managed_structured_sha1(ledger, task_id, item_id, rel, choice)
        if expected is not None and digest != expected:
            message = f"本地主归档 {rel} 与上次确认的内容不符，未用于生成导出。请先校验并修复主归档。"
            if sync_stats is not None:
                ledger.record_failed_item(task_id=task_id, item_id=item_id, album_id=kind, is_shared=False,
                    file_name=Path(rel).name, error_code="REBUILD_COPY_CHANGED", error_message=message, attempts=0, item_json="{}")
                sync_stats["failed"] += 1
            raise MiCloudError("REBUILD_COPY_CHANGED", message, 409)
        return raw, digest

    @staticmethod
    def _mark_stale_archive_exports(ledger, task, kind, records, phone_map):
        # Repair permission is per file. Surface outdated siblings without writing them.
        tid = task["id"]
        rows = {r["itemId"]: r for r in ledger.iter_synced_items(tid)}
        candidates = {}
        csv_id = f"{kind}:csv"
        if csv_id in rows and task.get(f"{kind}ExportCsv", True):
            render = render_sms_csv if kind == "sms" else render_calllog_csv
            candidates[csv_id] = hashlib.sha1(render(records, phone_map)).hexdigest()
        if kind == "sms" and task.get("smsExportMarkdown", True) and any(i.startswith("sms_conv:") for i in rows):
            for k, _, md in build_sms_conversation_markdowns(records, phone_map):
                candidates["sms_conv:" + k] = hashlib.sha1(md.encode("utf-8")).hexdigest()
        pending = ledger.list_failed_item_ids(tid, error_code="ARCHIVE_EXPORT_STALE")
        count = 0
        for item_id, digest in candidates.items():
            row = rows.get(item_id)
            if row is None or ledger.is_rebuild_path_retained(tid, row["relPath"], item_id=item_id):
                continue
            if digest != row["diskSha1"]:
                ledger.record_failed_item(task_id=tid, item_id=item_id, album_id=kind, is_shared=False,
                    file_name=row["fileName"], error_code="ARCHIVE_EXPORT_STALE",
                    error_message="主归档已恢复，该导出仍是旧版本。请运行普通同步或单独补拉。", attempts=0, item_json="{}")
                count += 1
            elif item_id in pending:
                ledger.remove_failed_item(tid, item_id)
        return count

    def _write_versioned_structured_file(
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
        if self._skip_retained(ledger, task_id, item_id, album_id, choice, source_sha1 or new_sha1, stats,
                               path=choice["actualPath"] if choice and choice["actualPath"] else rel_path):
            return None
        if choice:
            rel_path = choice["actualPath"]
            if rel_path.startswith("/") != is_absolute_rel or (is_absolute_rel and not rel_path.startswith(root_logical.rstrip("/") + "/")):
                raise MiCloudError("REBUILD_PRIVATE_SCOPE_CHANGED", "输出的私密状态或目录已变化，未写入原位重建副本。", 409)
            file_name = rel_path.rsplit("/", 1)[-1]
        logical_path = rel_path if is_absolute_rel else f"{root_logical.rstrip('/')}/{rel_path.lstrip('/')}"
        _, host_path = self.sandbox.normalize_logical_and_host_path(logical_path)
        exists, existing_sha1 = self._inspect_existing_structured_file(host_path)
        trusted_sha1 = self._managed_structured_sha1(ledger, task_id, item_id, rel_path, choice)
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
                    self._check_rebuild_copy(target, trusted_sha1, cancel_event)
                if archive_history and exists:
                    hist_rel = rel_path.removeprefix(root_logical.rstrip("/") + "/") if is_absolute_rel else rel_path
                    archive_drive_file_to_history(self.sandbox, root_logical, target, hist_rel,
                                                  cancel_event=cancel_event, keep_source=True)

            try:
                _, written_len, written_sha1 = atomic_write_bytes_file(
                    self.sandbox, logical_path, data, cancel_event=cancel_event,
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

    def _fetch_validated_contact_bundle(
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

    def _has_prior_archive_evidence(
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
            _, target_host = self.sandbox.normalize_logical_and_host_path(target_dir)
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

    def _reuse_note_attachment(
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
        old_logical, old_host = self._resolve_synced_item_paths(task, row)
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
        _, host = self.sandbox.normalize_logical_and_host_path(logical)
        if not path_allowed(host):
            return None
        try:
            same_file = host.exists() and not host.is_symlink() and os.path.samefile(old_host, host)
        except OSError:
            same_file = False
        if same_file or self._structured_file_sha1(host) == actual_sha1:
            return name, len(src_bytes), actual_sha1
        if host.exists() or host.is_symlink():
            p = Path(name)
            name = f"{p.stem}_{hashlib.sha256(item_id.encode('utf-8')).hexdigest()[:8]}{p.suffix}"
            logical = f"{att_logical_dir}/{name}"
            if not path_allowed(host.with_name(name)):
                return None
        self._prepare_pending_root_for_write(task, logical)
        _, size, sha1 = atomic_write_bytes_file(
            self.sandbox, logical, src_bytes, cancel_event=cancel_event, overwrite=False, mtime_ms=mtime_ms,
        )
        return name, size, sha1

    def _execute_note_sync(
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
            self._validate_intra_task_private_root(
                task_type="note",
                target_dir=target_dir,
                private_effective_path=private_eff,
            )

        self._safe_cleanup_stale_staging(target_dir, private_eff, task=task)
        self._update_progress(phase="scanning", processed=0, totalItems=None, percent=None)

        reg_entries, folders = list_notes_and_folders(client, cancel_event=cancel_event)
        priv_entries = list_private_notes(client, cancel_event=cancel_event) if (include_private and private_eff) else []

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
        tgt_l, tgt_h = self._resolve_path_keys(target_dir)

        def _reserve_private_root_if_nested(priv_path: str) -> None:
            if not priv_path:
                return
            pl, ph = self._resolve_path_keys(priv_path)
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
                row_logical, _ = self._resolve_synced_item_paths(task, row)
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
        self._update_progress(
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
                detail = fetch_note_detail(client, nid)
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

            self._prepare_pending_root_for_write(task, base_logical_dir, consume=False)
            mtime_ms = _safe_date_taken_ms(decrypted.get("modifyDate") or decrypted.get("createDate"))
            self._update_progress(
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
                _, att_host_dir = self.sandbox.normalize_logical_and_host_path(att_logical_dir)

                def _ensure_att_dir(pl: str = att_logical_dir) -> Path:
                    self._prepare_pending_root_for_write(task, pl)
                    _, resolved = self.sandbox.ensure_host_dir(pl, validate_new_segments=False)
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
                    if self._skip_retained(ledger, task_id, att_item_id, PRIVATE_NOTE_FOLDER_ID if is_private else fid,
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
                        copy_output = self._attachment_copy_output(att_path if protect else None, existing_att,
                                                                   att_host_dir / att_fname, cancel_event)
                        if (existing_att is not None and (not choice or existing_att["relPath"] == choice["actualPath"])
                                and not ledger.is_rebuild_path_retained(task_id, str(existing_att["relPath"]), item_id=att_item_id)):
                            try:
                                reused = self._reuse_note_attachment(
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
                                sandbox=self.sandbox,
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

            self._prepare_pending_root_for_write(task, base_logical_dir)
            try:
                for ext, data, mime in (("md", md_bytes, "text/markdown"), ("json", json_bytes, "application/json")):
                    if ext == "md" and attachment_failed:
                        # The last complete Markdown remains authoritative until all its links can be published.
                        ledger.record_failed_item(task_id=task_id, item_id=md_iid,
                            album_id=PRIVATE_NOTE_FOLDER_ID if is_private else fid, is_shared=False,
                            file_name=f"{stem}.md", error_code="NOTE_LINKS_PENDING",
                            error_message="附件未就绪，已保留原笔记正文；修复附件或重新同步后更新。", attempts=0, item_json="{}")
                        continue
                    self._write_versioned_structured_file(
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
            self._update_progress(
                phase="downloading",
                currentFile="todos.md",
                processed=processed,
                totalItems=total_items,
                percent=_compute_progress_percent(processed, total_items, allow_complete=False),
            )
            todos = list_todos(client, micloud_keys, cancel_event=cancel_event)
            todo_json = json.dumps({"count": len(todos), "todos": todos}, ensure_ascii=False, indent=2).encode("utf-8")
            todo_md = render_todos_markdown(todos).encode("utf-8")
            self._prepare_pending_root_for_write(task, f"{target_dir}/todos")
            try:
                for ext, data, mime in (("json", todo_json, "application/json"), ("md", todo_md, "text/markdown")):
                    self._write_versioned_structured_file(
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

        if stats["failed"] > 0:
            st = "failed" if (stats["downloaded"] == 0 and stats["skipped"] == 0) else "partial"
            label = "备份失败" if st == "failed" else "备份完成（部分失败）"
            return st, f"{label}：更新 {stats['downloaded']}，跳过 {stats['skipped']}，失败 {stats['failed']}"
        return "succeeded", f"备份完成：更新 {stats['downloaded']}，跳过 {stats['skipped']}"

    def _execute_contact_sync(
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
        self._safe_cleanup_stale_staging(target_dir, "", task=task)
        self._update_progress(phase="scanning", processed=0, totalItems=None, percent=None)

        vcf_bytes, json_bytes, contacts, source = self._fetch_validated_contact_bundle(client, cancel_event)
        if rebuild_snapshot and source != "initdata":
            raise MiCloudError("PAGINATION_INCOMPLETE", "通讯录完整列表暂不可用，仅有 vCard 不能确认分组和头像", 409)
        self._prepare_pending_root_for_write(task, target_dir)

        vcf_changed = self._write_versioned_structured_file(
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
        json_changed = self._write_versioned_structured_file(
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
        _, snap_dir_host = self.sandbox.normalize_logical_and_host_path(snap_dir_logical)
        def preserve_snapshot(path):
            return ledger.is_rebuild_path_retained(task_id, f"snapshots/{path.name}")
        complete_groups, incomplete_groups = inspect_contact_snapshots(snap_dir_host, exclude=preserve_snapshot)
        vcf_sha1 = hashlib.sha1(vcf_bytes).hexdigest().lower()
        json_sha1 = hashlib.sha1(json_bytes).hexdigest().lower()
        latest_complete_matches = (
            bool(complete_groups)
            and self._structured_file_sha1(complete_groups[-1][1]) == vcf_sha1
            and self._structured_file_sha1(complete_groups[-1][2]) == json_sha1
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
                if vcf_p is not None and json_p is None and self._structured_file_sha1(vcf_p) == vcf_sha1:
                    atomic_write_bytes_file(
                        self.sandbox,
                        f"{snap_dir_logical}/{stem_cand}.json",
                        json_bytes,
                        cancel_event=cancel_event,
                        overwrite=False,
                    )
                    completed_orphan = True
                    break
                if json_p is not None and vcf_p is None and self._structured_file_sha1(json_p) == json_sha1:
                    atomic_write_bytes_file(
                        self.sandbox,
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
                self.sandbox,
                f"{snap_dir_logical}/{snap_stem}.vcf",
                vcf_bytes,
                cancel_event=cancel_event,
                overwrite=False,
            )
            atomic_write_bytes_file(
                self.sandbox,
                f"{snap_dir_logical}/{snap_stem}.json",
                json_bytes,
                cancel_event=cancel_event,
                overwrite=False,
            )
        if retention > 0:
            after_complete, _ = inspect_contact_snapshots(snap_dir_host, exclude=preserve_snapshot)
            if (
                after_complete
                and self._structured_file_sha1(after_complete[-1][1]) == vcf_sha1
                and self._structured_file_sha1(after_complete[-1][2]) == json_sha1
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
                if self._skip_retained(ledger, task_id, f"contact_avatar:{fid}", "contact", av_choice, "", stats):
                    continue
                prev_av = existing_av_by_fid.get(fid)
                prev_name = str(prev_av.get("fileName") or "").strip() if prev_av else ""
                if prev_name and not (occupied_av_names.get(drive_smb_name_key(prev_name), set()) - {fid}):
                    stem = Path(prev_name).stem
                else:
                    fid_hash = hashlib.sha256(fid.encode("utf-8")).hexdigest()[:12]
                    stem = f"{sanitize_id_segment(cid, default='c', max_len=32)}_{fid_hash}"
                self._update_progress(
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
                        sandbox=self.sandbox,
                        dest_logical_dir=avatar_logical_dir,
                        stem=stem,
                        cancel_event=cancel_event,
                        path_allowed=lambda p, f=fid: not ledger.is_rebuild_path_retained(task_id, f"avatars/{p.name}", item_id="contact_avatar:" + f)
                            and not (occupied_av_names.get(drive_smb_name_key(p.name), set()) - {f}),
                        managed_disk_sha1=prev_av["diskSha1"] if managed_avatar and prev_av else None,
                        **(self._attachment_copy_output(managed_avatar, prev_av, self.sandbox.normalize_logical_and_host_path(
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

    def _execute_sms_sync(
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

        self._safe_cleanup_stale_staging(target_dir, "", task=task)
        self._update_progress(phase="scanning", processed=0, totalItems=None, percent=None)

        master_rel = self._archive_rel_path(ledger, task_id, "sms")
        sms_json_logical = f"{target_dir}/{master_rel or 'sms_archive.json'}"
        self._prepare_pending_root_for_write(task, sms_json_logical, consume=False)
        existing_raw, archive_digest = self._read_archive_baseline(ledger, task_id, "sms", master_rel, sms_json_logical, sync_stats=stats)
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
            if not rebuild_snapshot and master_rel is not None and self._has_prior_archive_evidence(task_id, ledger, target_dir, "sms"):
                raise MiCloudError(
                    "STRUCTURED_ARCHIVE_MISSING",
                    "本地短信主归档 sms_archive.json 已缺失但仍存在历史备份记录或派生产物，已中止同步以防覆盖现有历史；"
                    "请先恢复主归档文件，或通过「完整性校验 → 补拉」显式重建",
                    409,
                )
            existing_msgs = []

        phone_map = (fetch_contact_phone_map(client, cancel_event=cancel_event, strict=rebuild_snapshot)
                     if lookup_contacts else {})
        threads = list_sms_threads(
            client,
            cancel_event=cancel_event,
            retry_backoff_sec=self._retry_backoff_sec,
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
            self._update_progress(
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
            self._update_progress(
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
                    retry_backoff_sec=self._retry_backoff_sec,
                    on_thread_done=_on_thread_done,
                )
        finally:
            if pending_ckpts:
                try:
                    ledger.save_sms_thread_checkpoints(task_id, pending_ckpts)
                except sqlite3.Error as exc:
                    self._log(logging.WARNING, "sms_checkpoint_save_error", task_id=task_id, exc_type=type(exc).__name__)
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
                    retry_backoff_sec=self._retry_backoff_sec,
                )
            )

        merged = merge_sms_records(existing_msgs, incoming, phone_map)
        json_bytes = json.dumps(
            {"count": len(merged), "messages": merged},
            ensure_ascii=False,
            indent=2,
        ).encode("utf-8")
        assert_structured_json_within_limit(json_bytes, sms_json_logical)
        self._prepare_pending_root_for_write(task, sms_json_logical)

        master_written = self._write_versioned_structured_file(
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
            self._write_versioned_structured_file(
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
            _, conv_dir = self.sandbox.normalize_logical_and_host_path(f"{target_dir}/conversations")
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
                self._write_versioned_structured_file(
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

    def _execute_calllog_sync(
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

        self._safe_cleanup_stale_staging(target_dir, "", task=task)
        self._update_progress(phase="scanning", processed=0, totalItems=None, percent=None)

        phone_map = (fetch_contact_phone_map(client, cancel_event=cancel_event, strict=rebuild_snapshot)
                     if lookup_contacts else {})
        incoming = list_calllogs(client, micloud_keys, cancel_event=cancel_event)
        master_rel = self._archive_rel_path(ledger, task_id, "calllog")
        cl_json_logical = f"{target_dir}/{master_rel or 'calllog_archive.json'}"
        self._prepare_pending_root_for_write(task, cl_json_logical, consume=False)
        existing_raw, _ = self._read_archive_baseline(ledger, task_id, "calllog", master_rel, cl_json_logical, sync_stats=stats)
        if existing_raw is not None:
            existing_rows = validate_existing_archive_payload(
                existing_raw,
                list_key="records",
                logical_path=cl_json_logical,
            )
        else:
            if master_rel is not None and self._has_prior_archive_evidence(task_id, ledger, target_dir, "calllog"):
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
        self._prepare_pending_root_for_write(task, cl_json_logical)

        master_written = self._write_versioned_structured_file(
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
            self._write_versioned_structured_file(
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

    def _run_verify_body(
        self,
        *,
        task: dict[str, Any],
        ledger: AccountLedger,
        verify_mode: str,
        cancel_event: threading.Event,
        stats: dict[str, int],
        client_getter: Callable[[], MiCloudClient] | None = None,
        account_auth_expired: bool = False,
        on_auth_expired: Callable[[str], None] | None = None,
        max_cloud_probes: int = MAX_VERIFY_CLOUD_PROBES,
    ) -> tuple[str, str]:
        task_id = str(task["id"])
        rows = ledger.iter_synced_items(task_id)
        if task.get("xmpSidecar") or task.get("metadataSidecar"):
            rows.extend(ledger.iter_rebuild_sidecars(task_id))
        total = len(rows)
        self._update_progress(
            phase="verifying",
            currentFile="",
            processed=0,
            totalItems=total,
            percent=0.0 if total > 0 else 100.0,
        )
        ok_count = 0
        missing_count = 0
        mismatch_count = 0
        suspected_count = 0
        unreadable_count = 0
        issues: list[dict[str, Any]] = []
        pruned_deleted_ids: list[str] = []
        missing_probe_rows: list[dict[str, Any]] = []
        truncated = False

        def _append_issue(entry: dict[str, Any]) -> None:
            nonlocal truncated
            if len(issues) < MAX_VERIFY_REPORT_ITEMS:
                issues.append(entry)
            else:
                truncated = True

        stale_exports = (ledger.list_failed_item_ids(task_id, error_code="ARCHIVE_EXPORT_STALE")
                         if task.get("taskType") in ("sms", "calllog") else set())

        for idx, row in enumerate(rows):
            if cancel_event.is_set():
                raise TaskCancelledError("任务已停止")
            fname = str(row.get("fileName") or "")
            rel_path = str(row.get("relPath") or "")
            expected_size = int(row.get("sizeBytes") or 0)
            expected_sha1 = str(row.get("diskSha1") or row.get("sha1") or "").lower()
            self._update_progress(
                phase="verifying",
                currentFile=fname,
                processed=idx,
                totalItems=total,
                percent=_compute_progress_percent(idx, total, allow_complete=False),
            )
            try:
                logical_path, host_path = self._resolve_synced_item_paths(task, row)
            except SecurityBoundaryError as exc:
                unreadable_count += 1
                stats["failed"] += 1
                _append_issue(
                    {
                        "itemId": str(row["itemId"]),
                        "albumId": str(row["albumId"]),
                        "isShared": bool(row["isShared"]),
                        "fileName": fname,
                        "relPath": rel_path,
                        "logicalPath": rel_path,
                        "status": "unreadable",
                        "expectedSize": expected_size,
                        "actualSize": None,
                        "suspectedCorrupted": False,
                        "defaultAction": "skip",
                        "error": str(exc),
                    }
                )
                continue

            if host_path.is_symlink():
                unreadable_count += 1
                stats["failed"] += 1
                _append_issue(
                    {
                        "itemId": str(row["itemId"]),
                        "albumId": str(row["albumId"]),
                        "isShared": bool(row["isShared"]),
                        "fileName": fname,
                        "relPath": rel_path,
                        "logicalPath": logical_path,
                        "status": "unreadable",
                        "expectedSize": expected_size,
                        "actualSize": None,
                        "suspectedCorrupted": False,
                        "defaultAction": "skip",
                        "error": "目标是符号链接，已拒绝读取",
                    }
                )
                continue

            try:
                st = os.lstat(host_path)
            except FileNotFoundError:
                if row.get("cloudDeleted"):
                    pruned_deleted_ids.append(str(row["itemId"]))
                    continue
                missing_count += 1
                stats["failed"] += 1
                _append_issue(
                    {
                        "itemId": str(row["itemId"]),
                        "albumId": str(row["albumId"]),
                        "isShared": bool(row["isShared"]),
                        "fileName": fname,
                        "relPath": rel_path,
                        "logicalPath": logical_path,
                        "status": "missing",
                        "expectedSize": expected_size,
                        "actualSize": None,
                        "suspectedCorrupted": False,
                        "defaultAction": "skip" if row.get("unboundSidecar") else "redownload",
                        **({"error": "缺少已确认的主文件版本，请先重新同步或重建。"} if row.get("unboundSidecar") else {}),
                    }
                )
                if not row.get("generatedSidecar"):
                    missing_probe_rows.append(row)
                continue
            except OSError as exc:
                unreadable_count += 1
                stats["failed"] += 1
                _append_issue(
                    {
                        "itemId": str(row["itemId"]),
                        "albumId": str(row["albumId"]),
                        "isShared": bool(row["isShared"]),
                        "fileName": fname,
                        "relPath": rel_path,
                        "logicalPath": logical_path,
                        "status": "unreadable",
                        "expectedSize": expected_size,
                        "actualSize": None,
                        "suspectedCorrupted": False,
                        "defaultAction": "skip",
                        "error": f"读取失败：{exc.strerror or type(exc).__name__}",
                    }
                )
                continue

            import stat as _stat

            if not _stat.S_ISREG(st.st_mode):
                unreadable_count += 1
                stats["failed"] += 1
                _append_issue(
                    {
                        "itemId": str(row["itemId"]),
                        "albumId": str(row["albumId"]),
                        "isShared": bool(row["isShared"]),
                        "fileName": fname,
                        "relPath": rel_path,
                        "logicalPath": logical_path,
                        "status": "unreadable",
                        "expectedSize": expected_size,
                        "actualSize": None,
                        "suspectedCorrupted": False,
                        "defaultAction": "skip",
                        "error": "目标不是普通文件",
                    }
                )
                continue

            actual_size = int(st.st_size)
            issue_status = "ok"
            if verify_mode == "deep" and expected_sha1:
                try:
                    actual_sha1 = _file_sha1_cancellable(host_path, cancel_event)
                except TaskCancelledError:
                    raise
                except OSError as exc:
                    unreadable_count += 1
                    stats["failed"] += 1
                    _append_issue(
                        {
                            "itemId": str(row["itemId"]),
                            "albumId": str(row["albumId"]),
                            "isShared": bool(row["isShared"]),
                            "fileName": fname,
                            "relPath": rel_path,
                            "logicalPath": logical_path,
                            "status": "unreadable",
                            "expectedSize": expected_size,
                            "actualSize": actual_size,
                            "suspectedCorrupted": False,
                            "defaultAction": "skip",
                            "error": f"读取失败：{exc.strerror or type(exc).__name__}",
                        }
                    )
                    continue
                if actual_sha1 != expected_sha1:
                    issue_status = "sha1_mismatch"
                elif (expected_size > 0 or expected_sha1 == EMPTY_SHA1) and actual_size != expected_size:
                    issue_status = "size_mismatch"
            else:
                if (expected_size > 0 or expected_sha1 == EMPTY_SHA1) and actual_size != expected_size:
                    issue_status = "size_mismatch"

            if issue_status == "ok" and row["itemId"] in stale_exports:
                # The recorded projection predates the restored master, despite unchanged local bytes.
                issue_status = "sha1_mismatch"
            if issue_status == "ok":
                ok_count += 1
                stats["skipped"] += 1
            else:
                suspected = bool(
                    expected_size >= SUSPECTED_CORRUPT_MIN_EXPECTED_BYTES
                    and (actual_size == 0 or actual_size < expected_size * SUSPECTED_CORRUPT_RATIO)
                )
                mismatch_count += 1
                if suspected:
                    suspected_count += 1
                stats["failed"] += 1
                issue_entry: dict[str, Any] = {
                    "itemId": str(row["itemId"]),
                    "albumId": str(row["albumId"]),
                    "isShared": bool(row["isShared"]),
                    "fileName": fname,
                    "relPath": rel_path,
                    "logicalPath": logical_path,
                    "status": issue_status,
                    "expectedSize": expected_size,
                    "actualSize": actual_size,
                    "suspectedCorrupted": suspected,
                    "defaultAction": "skip" if row.get("cloudDeleted") else ("overwrite" if suspected else "skip"),
                }
                if row["itemId"] in stale_exports:
                    issue_entry["error"] = "主归档已恢复，本导出的内容与主归档不一致。请运行同步或单独补拉。"
                if row.get("cloudDeleted"):
                    issue_entry["cloudDeleted"] = True
                    issue_entry["error"] = "云端文件已删除，无法补拉；本地文件已保留"
                _append_issue(issue_entry)

        # Online cloud probe for locally missing items (fail-open on network/auth errors).
        if (
            missing_probe_rows
            and client_getter is not None
            and not account_auth_expired
            and max_cloud_probes > 0
            and str(task.get("taskType") or "gallery") not in STRUCTURED_TASK_TYPES
        ):
            probe_client: MiCloudClient | None = None
            try:
                probe_client = client_getter()
            except MiCloudError as exc:
                if exc.code == "AUTH_EXPIRED" and on_auth_expired is not None:
                    on_auth_expired(str(exc))
                probe_client = None
            if probe_client is not None:
                probed_deleted_set: set[str] = set()
                # Resume after the last successful probe, including after a service
                # restart; a failed probe remains eligible at the next check.
                missing_probe_rows.sort(key=lambda row: str(row["itemId"]))
                ids = [str(row["itemId"]) for row in missing_probe_rows]
                start = bisect.bisect_right(ids, ledger.get_verify_probe_cursor(task_id))
                rotated = missing_probe_rows[start:] + missing_probe_rows[:start]
                last_probed = ""
                for prow in rotated[:max_cloud_probes]:
                    if cancel_event.is_set():
                        raise TaskCancelledError("任务已停止")
                    pfname = str(prow.get("fileName") or "")
                    piid = str(prow["itemId"])
                    pis_shared = bool(prow["isShared"])
                    pmedia_type, pallow_fallback = _infer_media_type(str(prow.get("mediaType") or ""), pfname)
                    self._update_progress(
                        phase="verifying",
                        currentFile=f"核验云端状态：{pfname}",
                        processed=total,
                        totalItems=total,
                        percent=_compute_progress_percent(total, total, allow_complete=False),
                    )
                    item_payload = {
                        "id": piid,
                        "sharedGalleryId": piid if pis_shared else None,
                        "type": pmedia_type,
                    }
                    try:
                        t_type = str(task.get("taskType") or "gallery")
                        if t_type == "recorder":
                            exists = check_recorder_item_exists_on_cloud(probe_client, piid)
                        elif t_type == "drive":
                            exists = check_drive_item_exists_on_cloud(probe_client, piid)
                        else:
                            exists = check_item_exists_on_cloud(
                                probe_client,
                                item_payload,
                                is_shared=pis_shared,
                                allow_type_fallback=pallow_fallback,
                            )
                    except MiCloudError as exc:
                        if exc.code == "AUTH_EXPIRED" and on_auth_expired is not None:
                            on_auth_expired(str(exc))
                        break
                    last_probed = piid
                    if not exists:
                        probed_deleted_set.add(piid)
                if last_probed:
                    ledger.set_verify_probe_cursor(task_id, last_probed)
                if probed_deleted_set:
                    issues = [it for it in issues if str(it.get("itemId") or "") not in probed_deleted_set]
                    missing_count = max(0, missing_count - len(probed_deleted_set))
                    stats["failed"] = max(0, stats["failed"] - len(probed_deleted_set))
                    pruned_deleted_ids.extend(sorted(probed_deleted_set))

        if pruned_deleted_ids:
            ledger.delete_synced_items(task_id, pruned_deleted_ids)

        # An initialized task's fixed master archive remains a recovery
        # target even when "forget" removed its ledger row. Do not turn an
        # unrelated file under a new/migrated, still-pending root into an owned
        # repair target.
        t_type_verify = str(task.get("taskType") or "gallery")
        if t_type_verify in ("sms", "calllog") and not task.get("targetDirPendingEmptyCheck"):
            canonical_id = f"{t_type_verify}:json"
            canonical_file = self._archive_rel_path(ledger, task_id, t_type_verify)
            if canonical_file is not None and canonical_id not in {str(r.get("itemId") or "") for r in rows}:
                target_dir_v = str(task.get("targetDir") or "").rstrip("/")
                if target_dir_v:
                    can_logical = f"{target_dir_v}/{canonical_file}"
                    issue_status_v = ""
                    issue_error_v = ""
                    default_action_v = "skip"
                    try:
                        choice = ledger.get_rebuild_decision(task_id, canonical_id)
                        digest = hashlib.sha1() if choice else None
                        raw_v = read_existing_json_file(self.sandbox, can_logical,
                                                        digest_update=digest.update if digest else None)
                        if raw_v is None:
                            if self._has_prior_archive_evidence(task_id, ledger, target_dir_v, t_type_verify):
                                issue_status_v = "missing"
                                default_action_v = "redownload"
                                issue_error_v = f"主归档 {canonical_file} 缺失但仍存在历史备份记录或派生产物，请通过「补拉」显式从云端重建"
                        else:
                            validate_existing_archive_payload(
                                raw_v,
                                list_key="messages" if t_type_verify == "sms" else "records",
                                logical_path=can_logical,
                            )
                            if choice and digest.hexdigest() != choice["cloudSha1"]:
                                # A valid JSON file is not necessarily the verified, managed copy.
                                issue_status_v = "sha1_mismatch"
                                default_action_v = "copy"
                                issue_error_v = "缺少上次写入记录，主归档副本与最近一次确认写入的摘要不一致，请确认如何处理。"
                    except MiCloudError as exc:
                        if exc.code == "STRUCTURED_ARCHIVE_CORRUPT":
                            # No expected digest remains after forget; schema
                            # validation, rather than a fabricated digest, proves
                            # this is not a usable master archive.
                            issue_status_v = "sha1_mismatch"
                            default_action_v = "copy"
                        else:
                            issue_status_v = "unreadable"
                        issue_error_v = str(exc)
                    except SecurityBoundaryError as exc:
                        issue_status_v = "unreadable"
                        issue_error_v = str(exc)
                    if issue_status_v:
                        total += 1
                        if issue_status_v == "missing":
                            missing_count += 1
                        elif issue_status_v == "unreadable":
                            unreadable_count += 1
                        else:
                            mismatch_count += 1
                        stats["failed"] += 1
                        _append_issue(
                            {
                                "itemId": canonical_id,
                                "albumId": t_type_verify,
                                "isShared": False,
                                "fileName": Path(canonical_file).name,
                                "relPath": canonical_file,
                                "logicalPath": can_logical,
                                "status": issue_status_v,
                                "expectedSize": 0,
                                "actualSize": None,
                                "suspectedCorrupted": False,
                                "defaultAction": default_action_v,
                                "error": issue_error_v,
                            }
                        )

        effective_total = max(0, total - len(pruned_deleted_ids))
        self._update_progress(
            phase="verifying",
            currentFile="",
            processed=total,
            totalItems=total,
            percent=100.0,
        )
        report = {
            "taskId": task_id,
            "mode": verify_mode,
            "status": "succeeded",
            "checkedAt": _now_ts(),
            "totalChecked": effective_total,
            "okCount": ok_count,
            "missingCount": missing_count,
            "mismatchCount": mismatch_count,
            "suspectedCorruptedCount": suspected_count,
            "unreadableCount": unreadable_count,
            "prunedDeletedCount": len(pruned_deleted_ids),
            "truncated": truncated,
            "items": issues,
        }
        ledger.save_verify_report(task_id, report)
        mode_label = "深度校验" if verify_mode == "deep" else "快速校验"
        anomaly = missing_count + mismatch_count + unreadable_count
        pruned_note = (
            f"（已自动清理 {len(pruned_deleted_ids)} 条云端与本地均已删除的记录）"
            if pruned_deleted_ids
            else ""
        )
        if anomaly == 0:
            return "succeeded", f"{mode_label}完成：共 {effective_total} 项，全部正常{pruned_note}"
        return (
            "partial",
            f"{mode_label}发现 {anomaly} 项异常：缺失 {missing_count}，不匹配 {mismatch_count}（疑似损坏 {suspected_count}），无法读取 {unreadable_count}{pruned_note}",
        )

    def _run_repair_body(
        self,
        *,
        task: dict[str, Any],
        client: MiCloudClient | None,
        ledger: AccountLedger,
        gallery_keys: dict[int, str],
        album_names: dict[str, str],
        actions: list[dict[str, str]],
        cancel_event: threading.Event,
        stats: dict[str, int],
    ) -> tuple[str, str]:
        task_id = str(task["id"])
        task_type = str(task.get("taskType") or "gallery")
        if task_type == "note":
            selected = {e["itemId"] for e in actions}
            parents = {f"note_md:{e['itemId'].split(':', 2)[1]}" for e in actions
                       if e["itemId"].startswith("note_att:") and e["action"] in ("overwrite", "redownload")}
            # Explicit Markdown choices win, including forget/copy. Only refresh an already-managed
            # document for which normal sync explicitly deferred publication due to its attachments.
            actions = sorted(actions, key=lambda e: e["itemId"].startswith("note_md:")) + [
                {"itemId": iid, "action": "refresh_links"} for iid in sorted(parents - selected)
                if ledger.has_failed_item(task_id, iid, "NOTE_LINKS_PENDING") and ledger.get_synced_item(task_id, iid)]
        total = len(actions)
        drive_rows = ledger.iter_synced_items(task_id) if task_type == "drive" else []
        shared_drive_paths = _shared_drive_paths(drive_rows)
        drive_claims = None
        if task_type == "drive":
            cached_nodes = ledger.list_drive_nodes(task_id)
            folder_ids = {str(n["id"]) for n in cached_nodes if n.get("type") == "folder"}
            reservations = ledger.list_drive_path_segments(task_id)
            if cached_nodes and not reservations:
                _drive_segment_map(ledger, task_id, cached_nodes, drive_rows)
            drive_claims = _DrivePathClaims(ledger, task_id, drive_rows,
                                           persist_reservations=bool(cached_nodes or reservations))
        self._update_progress(
            phase="repairing",
            currentFile="",
            processed=0,
            totalItems=total,
            percent=0.0 if total > 0 else 100.0,
        )
        resolved_ids: set[str] = set()
        pruned_ids: set[str] = set()
        deleted_local_kept_ids: set[str] = set()
        failed_errors: dict[str, str] = {}

        cloud_rec_map: dict[str, dict[str, Any]] = {}
        repair_needed = any(str(e.get("action") or "") in ("redownload", "overwrite", "copy") for e in actions)
        if task_type == "recorder" and client is not None and repair_needed:
            try:
                cloud_recs = list_recordings(client, cancel_event=cancel_event)
                cloud_rec_map = {str(r["id"]): r for r in cloud_recs if r.get("id")}
            except TaskCancelledError:
                raise
            except MiCloudError as exc:
                if exc.code == "AUTH_EXPIRED":
                    raise
                cloud_rec_map = {}
            except Exception:
                cloud_rec_map = {}

        # An explicit sidecar action addresses that file only. When both are selected, restore the
        # media first; a primary-only repair may fill a missing companion, never overwrite an edit.
        media_sides = ({r["itemId"]: r for r in ledger.iter_rebuild_sidecars(task_id)}
                       if task_type in ("gallery", "recorder") and (task.get("xmpSidecar") or task.get("metadataSidecar")) else {})
        explicit_ids = {e["itemId"] for e in actions}
        requested_media = {sid.removeprefix("sidecar:") for sid in media_sides
                           if sid in explicit_ids or sid.removeprefix("sidecar:") in explicit_ids}
        if media_sides:
            actions = sorted(actions, key=lambda e: e["itemId"] in media_sides)
        album_cache = {}

        def repair_side(sid, action):
            side = media_sides[sid]
            primary_id = sid.removeprefix("sidecar:")
            primary = ledger.get_synced_item(task_id, primary_id)
            if primary is None:
                kept = ledger.get_rebuild_decision(task_id, primary_id)
                if not kept or kept["action"] != "keep_local" or not valid_sha1(kept["cloudSha1"]):
                    raise MiCloudError("REBUILD_SIDECAR_BOUND", "缺少已确认的主文件版本，请先重新同步或重建。", 409)
                # Local bytes deliberately differ: only use the confirmed cloud digest, never adopt this original.
                primary = dict(itemId=primary_id, relPath=kept["relPath"], sha1=kept["cloudSha1"])
            if action == "forget":
                raise MiCloudError("REBUILD_SIDECAR_BOUND", "伴随文件跟随主文件，请保留其归属并重新校验。", 409)
            logical, host = self._resolve_synced_item_paths(task, side)
            primary_logical, primary_host = self._resolve_synced_item_paths(task, primary)
            if primary_logical.rpartition("/")[0] != logical.rpartition("/")[0]:
                raise MiCloudError("REBUILD_COPY_MOVED", "伴随文件与主文件不在同一目录，未写入。", 409)
            if "diskSha1" in primary and (not primary_host.is_file() or primary_host.is_symlink()
                    or _file_sha1_cancellable(primary_host, cancel_event) != primary["diskSha1"]):
                raise MiCloudError("REBUILD_COPY_CHANGED", "请先恢复与账本一致的主文件，再补拉伴随文件。", 409)
            self._prepare_pending_root_for_write(task, logical)
            with self._lock:
                self._reserve_repair_root_locked(task_id=task_id, logical_root=logical.rpartition("/")[0])
            data = repair_sidecar_payload(client, task, primary, side["diskSha1"], cloud_rec_map, album_names,
                                          album_cache, requested_media, cancel_event)
            def allowed(candidate):
                path = str(Path(side["relPath"]).with_name(candidate.name))
                return not ledger.is_rebuild_path_retained(task_id, path, item_id=sid)
            res = write_structured_for_repair(self.sandbox, logical, data, item_id=sid, repair_mode=action,
                                              cancel_event=cancel_event, path_allowed=allowed)
            if action == "copy":
                copied_canonical_notes[sid] = f"已另存伴随文件至 {res['fileName']}，原文件仍需核对。"
            else:
                resolved_ids.add(sid)
                ledger.remove_failed_item(task_id, sid)
            return res

        # Sort canonical SMS/calllog master archive ahead of sibling derived exports
        # so derived repairs only ever see newly merged cloud records after master commit.
        if task_type in ("sms", "calllog"):
            canonical_sort_id = f"{task_type}:json"
            actions = sorted(actions, key=lambda e: 0 if str(e.get("itemId") or "") == canonical_sort_id else 1)
            if (
                task.get("targetDirPendingEmptyCheck")
                and ledger.get_synced_item(task_id, canonical_sort_id) is None
                and any(
                    str(e.get("itemId") or "") == canonical_sort_id
                    and str(e.get("action") or "") in ("redownload", "overwrite", "copy")
                    for e in actions
                )
            ):
                # A synthetic master recovery is only meaningful for a root
                # already accepted by normal synchronization. Do not read or
                # adopt an unaccepted local archive through a direct repair API.
                can_logical = f"{str(task['targetDir']).rstrip('/')}/{task_type}_archive.json"
                self._prepare_pending_root_for_write(task, can_logical, consume=False)
                raise MiCloudError("TASK_NOT_INITIALIZED", "目标目录尚未建立主归档，请先执行正常备份", 409)

        # Reviewer A #13: Track legacy shared SMB-equivalent paths across ALL structured items.
        structured_path_owners: dict[tuple[tuple[str, ...], str], set[str]] = collections.defaultdict(set)
        if task_type in STRUCTURED_TASK_TYPES:
            for srow in ledger.iter_synced_items(task_id):
                siid = str(srow.get("itemId") or "")
                try:
                    slog, _ = self._resolve_synced_item_paths(task, srow)
                except SecurityBoundaryError:
                    continue
                if "/" not in slog:
                    continue
                sp_key = _smb_path_segments_key(slog.rsplit("/", 1)[0])
                sf_key = drive_smb_name_key(Path(slog).name)
                structured_path_owners[(sp_key, sf_key)].add(siid)

        # Batch-fetched caches for structured repair tasks (avoid repeated full pulls per item).
        cached_note_folders: dict[str, str] | None = None
        note_detail_cache: dict[str, dict[str, Any]] = {}
        cached_todos: list[dict[str, Any]] | None = None
        cached_contact_bundle: tuple[bytes, bytes] | None = None
        # SMS and calllog have the same master/derived repair contract. Keep
        # their cloud fetch/render differences, but use one set of batch states.
        archive_existing: list[dict[str, Any]] | None = None
        archive_candidate: list[dict[str, Any]] | None = None
        archive_candidate_bytes: bytes | None = None
        archive_committed: list[dict[str, Any]] | None = None
        archive_pmap: dict[str, str] = {}
        archive_error: MiCloudError | None = None
        archive_label, archive_key = ("短信", "messages") if task_type == "sms" else ("通话记录", "records")
        archive_name = self._archive_rel_path(ledger, task_id, task_type) if task_type in ("sms", "calllog") else None
        archive_item_id = f"{task_type}:json"
        copied_canonical_notes: dict[str, str] = {}
        if task_type in STRUCTURED_TASK_TYPES and client is not None and repair_needed:
            target_dir = str(task["targetDir"]).rstrip("/")
            if task_type == "contact" and any(str(e.get("itemId") or "") in ("contact:vcf", "contact:json") for e in actions):
                vcf_b, j_b, _, _ = self._fetch_validated_contact_bundle(client, cancel_event)
                cached_contact_bundle = (vcf_b, j_b)
            elif task_type in ("sms", "calllog"):
                master_action = next(
                    (str(e.get("action") or "") for e in actions if str(e.get("itemId") or "") == archive_item_id),
                    "",
                )
                repairing_master = master_action in ("redownload", "overwrite", "copy")
                archive_logical = f"{target_dir}/{archive_name}" if archive_name else None
                try:
                    existing, _ = self._read_archive_baseline(ledger, task_id, task_type, archive_name, archive_logical)
                    if existing is not None:
                        archive_existing = validate_existing_archive_payload(
                            existing, list_key=archive_key, logical_path=archive_logical,
                        )
                    elif archive_logical is not None and self._has_prior_archive_evidence(task_id, ledger, target_dir, task_type):
                        archive_error = MiCloudError(
                            "STRUCTURED_ARCHIVE_MISSING",
                            f"本地{archive_label}主归档 {archive_name} 已缺失但仍存在历史备份记录或派生产物，已拒绝用纯云端数据覆盖其他导出文件；"
                            f"请先恢复或单独重建 {archive_name}",
                            409,
                        )
                        if not repairing_master:
                            raise archive_error
                except MiCloudError as exc:
                    if exc.code not in ("STRUCTURED_ARCHIVE_CORRUPT", "REBUILD_COPY_CHANGED") or master_action not in ("overwrite", "copy"):
                        stats["failed"] += 1
                        raise
                    archive_error = exc
                if bool(task.get(f"{task_type}LookupContacts", True)) and (
                    repairing_master
                    or any(
                        str(e.get("itemId") or "") == f"{task_type}:csv"
                        or (task_type == "sms" and str(e.get("itemId") or "").startswith("sms_conv:"))
                        for e in actions
                        if str(e.get("action") or "") in ("redownload", "overwrite", "copy")
                    )
                ):
                    archive_pmap = fetch_contact_phone_map(client, cancel_event=cancel_event)
                # Only pull new cloud rows when explicitly repairing the master JSON.
                if repairing_master:
                    if task_type == "sms":
                        repair_threads: list[tuple[str, str | None]] = []
                        seen_rt: set[str] = set()
                        for th in list_sms_threads(
                            client,
                            cancel_event=cancel_event,
                            retry_backoff_sec=self._retry_backoff_sec,
                        ):
                            tid = str(th.get("threadId") or th.get("id") or "").strip()
                            if tid and tid not in seen_rt:
                                seen_rt.add(tid)
                                repair_threads.append((tid, sms_thread_fingerprint(th)))
                        repair_workers = (
                            4 if (isinstance(client, MiCloudClient) and getattr(client, "_http_pool", None) is not None) else 1
                        )
                        inc = fetch_sms_threads_messages(
                            client,
                            repair_threads,
                            gallery_keys,
                            cancel_event=cancel_event,
                            max_workers=repair_workers,
                            retry_backoff_sec=self._retry_backoff_sec,
                        )
                        if bool(task.get("smsIncludeLocked", True)):
                            inc.extend(
                                list_locked_sms(
                                    client,
                                    gallery_keys,
                                    cancel_event=cancel_event,
                                    retry_backoff_sec=self._retry_backoff_sec,
                                )
                            )
                        archive_candidate = merge_sms_records(archive_existing or [], inc, archive_pmap)
                    else:
                        inc = list_calllogs(client, gallery_keys, cancel_event=cancel_event)
                        archive_candidate = merge_calllog_records(archive_existing or [], inc, archive_pmap)
                    archive_candidate_bytes = json.dumps(
                        {"count": len(archive_candidate), archive_key: archive_candidate},
                        ensure_ascii=False, indent=2,
                    ).encode("utf-8")
                    assert_structured_json_within_limit(archive_candidate_bytes, archive_logical)
            elif task_type == "note":
                if any(str(e.get("itemId") or "").startswith("note_md:") for e in actions):
                    try:
                        _, cached_note_folders = list_notes_and_folders(client, cancel_event=cancel_event)
                    except MiCloudError as exc:
                        if exc.code == "AUTH_EXPIRED":
                            raise
                        cached_note_folders = {"0": NOTE_DEFAULT_FOLDER_LABEL}
                if any(str(e.get("itemId") or "").startswith("todo:") for e in actions):
                    cached_todos = list_todos(client, gallery_keys, cancel_event=cancel_event)

        try:
            for idx, entry in enumerate(actions):
                if cancel_event.is_set():
                    raise TaskCancelledError("任务已停止")
                item_id = str(entry["itemId"])
                action = str(entry["action"])
                if ledger.is_rebuild_conflict_pending(task_id, item_id):
                    failed_errors[item_id] = "请在重建冲突列表中处理该项"
                    stats["failed"] += 1
                    continue
                if item_id in media_sides:
                    try:
                        result = repair_side(item_id, action)
                        stats["downloaded" if result["status"] == "downloaded" else "skipped"] += 1
                        stats["bytes"] += result["bytes"]
                    except TaskCancelledError:
                        raise
                    except (MiCloudError, SecurityBoundaryError, OSError) as exc:
                        if getattr(exc, "code", "") == "AUTH_EXPIRED":
                            raise
                        failed_errors[item_id] = str(exc)[:300]
                        stats["failed"] += 1
                    continue
                if action == "refresh_links" and not any(
                    iid.startswith("note_att:" + item_id.split(":", 1)[1] + ":") for iid in resolved_ids
                ):
                    continue  # An unsuccessful repair never authorizes publishing a new document.
                if action == "forget":
                    ledger.delete_synced_items(task_id, [item_id])
                    if task_type == "sms" and item_id == "sms:json":
                        ledger.clear_sms_thread_cache(task_id)
                    pruned_ids.add(item_id)
                    stats["skipped"] += 1
                    continue
                row = ledger.get_synced_item(task_id, item_id)
                if (
                    row is None
                    and task_type in ("sms", "calllog")
                    and item_id == f"{task_type}:json"
                    and not task.get("targetDirPendingEmptyCheck")
                ):
                    # Reviewer A #12: Allow explicit recovery of missing canonical master archive
                    # even after `forget` or CSV-only import when prior archive evidence exists.
                    can_file = archive_name
                    td_r = str(task.get("targetDir") or "").rstrip("/")
                    if can_file and td_r and (
                        self._has_prior_archive_evidence(task_id, ledger, td_r, task_type)
                        or (archive_error is not None and archive_error.code == "STRUCTURED_ARCHIVE_CORRUPT")
                    ):
                        row = {
                            "taskId": task_id,
                            "itemId": item_id,
                            "albumId": task_type,
                            "isShared": False,
                            "fileName": Path(can_file).name,
                            "relPath": can_file,
                            "sizeBytes": 0,
                            "sha1": "",
                            "diskSha1": "",
                            "mediaType": "document",
                            "mimeType": "application/json",
                            "dateTakenMs": 0,
                            "cloudDeleted": False,
                            "syncedAt": 0,
                        }
                if row is None:
                    stats["skipped"] += 1
                    continue
                if ledger.is_rebuild_path_retained(task_id, str(row["relPath"])):
                    stats["failed"] += 1
                    failed_errors[item_id] = "原位重建时已保留此本地路径，不会覆盖"
                    continue
                if task_type == "drive" and _drive_rel_key(str(row["relPath"])) in shared_drive_paths:
                    stats["failed"] += 1
                    failed_errors[item_id] = "旧账本中多个云盘文件共用此路径，请先运行一次正常备份以分离文件"
                    continue
                if client is None:
                    stats["failed"] += 1
                    failed_errors[item_id] = "账号客户端不可用，无法执行补拉"
                    continue
                fname = str(row["fileName"])
                alb_id = str(row["albumId"])
                is_shared = bool(row["isShared"])
                media_type, allow_fallback = _infer_media_type(str(row.get("mediaType") or ""), fname)
                disk_sha1_stored = str(row.get("diskSha1") or "").strip().lower()
                known_disk_sha1s = {disk_sha1_stored} if disk_sha1_stored else set()
                item_payload = {
                    "id": item_id,
                    "sharedGalleryId": item_id if is_shared else None,
                    "type": media_type,
                    "mimeType": str(row.get("mimeType") or ""),
                    "fileName": fname,
                    "size": int(row.get("sizeBytes") or 0),
                    "sha1": str(row.get("sha1") or ""),
                    "dateTaken": int(row.get("dateTakenMs") or 0),
                }
                self._update_progress(
                    phase="repairing",
                    currentFile=fname,
                    processed=idx,
                    totalItems=total,
                    percent=_compute_progress_percent(idx, total, allow_complete=False),
                )
                try:
                    logical_path, host_path = self._resolve_synced_item_paths(task, row)
                    parent_logical = (
                        logical_path.rsplit("/", 1)[0]
                        if "/" in logical_path
                        else self.sandbox.default_logical_root
                    )
                    repair_root = parent_logical
                    if alb_id == PRIVATE_ALBUM_ID or (task_type == "note" and alb_id == PRIVATE_NOTE_FOLDER_ID):
                        is_priv_note_att = (
                            task_type == "note"
                            and alb_id == PRIVATE_NOTE_FOLDER_ID
                            and item_id.startswith("note_att:")
                            and parent_logical.endswith("/attachments")
                        )
                        private_root = parent_logical.rsplit("/", 1)[0] if is_priv_note_att else parent_logical
                        if "/" not in private_root:
                            raise SecurityBoundaryError("PRIVATE_PARENT_INVALID", "历史私密相册路径无效", 400)
                        parent_of_private, leaf_name = private_root.rsplit("/", 1)
                        if not parent_of_private or not leaf_name:
                            raise SecurityBoundaryError("PRIVATE_PARENT_INVALID", "历史私密相册路径无效", 400)
                        hide_dot = leaf_name.startswith(".")
                        raw_name = leaf_name[1:] if hide_dot else leaf_name
                        priv_parent_logical, _ = self.sandbox.normalize_logical_and_host_path(parent_of_private)
                        _, target_logical, _ = validate_private_album_target(
                            self.sandbox,
                            priv_parent_logical,
                            raw_name,
                            hide_dot,
                        )

                        repair_root = target_logical

                        def _ensure_dir_priv(
                            pp: str = priv_parent_logical,
                            tl: str = target_logical,
                            pl: str = parent_logical,
                            is_att: bool = is_priv_note_att,
                        ) -> Path:
                            self.sandbox.ensure_host_dir(pp, validate_new_segments=True)
                            _, resolved = self.sandbox.ensure_host_dir(tl, validate_new_segments=False)
                            if is_att:
                                _, resolved = self.sandbox.ensure_host_dir(pl, validate_new_segments=False)
                            return resolved

                        ensure_fn = _ensure_dir_priv
                    else:
                        def _ensure_dir_norm(pl: str = parent_logical) -> Path:
                            # Drive's sanitized paths allow ordinary hidden
                            # directories. Match normal Drive sync, while the
                            # sandbox still enforces the owner data boundary.
                            _, resolved = self.sandbox.ensure_host_dir(
                                pl, validate_new_segments=(task_type != "drive"))
                            return resolved

                        ensure_fn = _ensure_dir_norm

                    # Validate and reserve historical destinations before any
                    # mkdir, download, or sibling-copy write.
                    with self._lock:
                        self._reserve_repair_root_locked(
                            task_id=task_id,
                            logical_root=repair_root,
                        )
                except (SecurityBoundaryError, MiCloudError) as exc:
                    stats["failed"] += 1
                    failed_errors[item_id] = f"{exc}（{exc.code}）"[:300]
                    continue

                # Multiple notes can legitimately reference the same downloaded attachment.
                # Permit in-place repair only for rows that agree on the exact physical target,
                # attachment identity and both expected digests/size; an SMB-key collision alone
                # (or a different attachment with coincidentally identical bytes) is not enough.
                compatible_note_att_owners: set[str] = set()
                note_att_sha1 = str(row.get("sha1") or "").strip().lower()
                note_att_size = int(row.get("sizeBytes") or 0)
                if (
                    task_type == "note"
                    and action in ("redownload", "overwrite")
                    and item_id.startswith("note_att:")
                    and re.fullmatch(r"[0-9a-f]{40}", note_att_sha1)
                    and disk_sha1_stored == note_att_sha1
                ):
                    att_parts = item_id.split(":", 2)
                    if len(att_parts) == 3 and att_parts[2]:
                        owner_key = (_smb_path_segments_key(parent_logical), drive_smb_name_key(host_path.name))
                        for owner_id in structured_path_owners.get(owner_key, set()) - {item_id}:
                            parts = owner_id.split(":", 2)
                            if len(parts) != 3 or parts[0] != "note_att" or parts[2] != att_parts[2]:
                                continue
                            owner_row = ledger.get_synced_item(task_id, owner_id)
                            if owner_row is None or (
                                str(owner_row.get("albumId") or "") != alb_id
                                or str(owner_row.get("sha1") or "").strip().lower() != note_att_sha1
                                or str(owner_row.get("diskSha1") or "").strip().lower() != note_att_sha1
                                or int(owner_row.get("sizeBytes") or 0) != note_att_size
                            ):
                                continue
                            try:
                                owner_logical, owner_host = self._resolve_synced_item_paths(task, owner_row)
                            except SecurityBoundaryError:
                                continue
                            if owner_logical == logical_path and owner_host == host_path:
                                compatible_note_att_owners.add(owner_id)

                def _struct_path_allowed(cand_path: Path, iid: str = item_id, pl: str = parent_logical) -> bool:
                    parent_rel = str(row["relPath"]).rpartition("/")[0]
                    rel = f"{parent_rel}/{cand_path.name}" if parent_rel else cand_path.name
                    if ledger.is_rebuild_path_retained(task_id, rel, item_id=iid):
                        return False
                    pk = _smb_path_segments_key(pl)
                    fk = drive_smb_name_key(cand_path.name)
                    owners = structured_path_owners.get((pk, fk), set())
                    allowed = {iid}
                    if cand_path == host_path:
                        allowed.update(compatible_note_att_owners)
                    return not (owners - allowed)

                try:
                    self._prepare_pending_root_for_write(task, logical_path)
                    rec_item: dict[str, Any] = {}
                    if task_type == "recorder":
                        cloud_rec = cloud_rec_map.get(item_id)
                        if cloud_rec is not None:
                            rec_item = dict(cloud_rec)
                            if not rec_item.get("sha1") and row.get("sha1"):
                                rec_item["sha1"] = str(row.get("sha1") or "")
                            if not rec_item.get("recordedAtMs") and row.get("dateTakenMs"):
                                rec_item["recordedAtMs"] = int(row.get("dateTakenMs") or 0)
                        else:
                            rec_cat = alb_id if alb_id in VALID_RECORDER_CATEGORIES else "recorder"
                            rec_ext = Path(fname).suffix.lstrip(".").lower()
                            rec_item = {
                                "id": item_id,
                                "category": rec_cat,
                                "categoryLabel": RECORDER_CATEGORY_LABELS.get(rec_cat, "普通录音"),
                                "typeCode": {"recorder": 0, "phonecall": 1, "fm": 2, "app": 3}.get(rec_cat, 0),
                                "title": Path(fname).stem,
                                "fileName": fname,
                                "extension": rec_ext,
                                "mimeType": str(row.get("mimeType") or ""),
                                "size": int(row.get("sizeBytes") or 0),
                                "sha1": str(row.get("sha1") or ""),
                                "recordedAtMs": int(row.get("dateTakenMs") or 0),
                            }
                        res = download_and_decrypt_recording(
                            client,
                            rec_item,
                            micloud_keys=gallery_keys,
                            sandbox=self.sandbox,
                            dest_dir=host_path.parent,
                            final_filename=fname,
                            ensure_dest_dir=ensure_fn,
                            speed_limit_kbps=int(task.get("speedLimitKBps") or 0),
                            audio_tag_backfill_mp3=bool(task.get("audioTagBackfillMp3", False)),
                            metadata_sidecar=bool(task.get("metadataSidecar", False))
                                and not ledger.get_rebuild_decision(task_id, "sidecar:" + item_id)
                                and not ledger.is_rebuild_path_retained(task_id, str(row["relPath"]) + ".json"),
                            cancel_event=cancel_event,
                            known_disk_sha1s=known_disk_sha1s,
                            resume_enabled=True,
                            force_target_path=host_path,
                            repair_mode=action,
                        )
                    elif task_type == "drive":
                        drive_prefix = _drive_rel_key(str(row["relPath"]))[:-1]
                        # Repair targets the historical ledger path, not the
                        # node's current cloud parent after a rename or move.
                        drive_parent = drive_claims.parent_for_prefix(drive_prefix, folder_ids) if drive_claims else None
                        # In a pure legacy batch, earlier repairs can add
                        # transient claims without establishing a directory map.
                        if drive_claims is not None and drive_claims.persist_reservations and drive_parent is None:
                            raise MiCloudError("TARGET_NAME_CONFLICT", "无法确认云盘旧路径归属，请先正常同步再补拉", 409)

                        def _allowed_repair(path: Path) -> bool:
                            rel = "/".join((*str(row["relPath"]).split("/")[:-1], path.name))
                            return (not ledger.is_rebuild_path_retained(task_id, rel, item_id=item_id)
                                    and (drive_claims is None or drive_claims.allows(drive_parent, item_id, drive_prefix, path)))

                        res = download_drive_file(
                            client,
                            file_id=item_id,
                            expected_sha1=str(row.get("sha1") or ""),
                            expected_size=int(row.get("sizeBytes") or 0),
                            modify_time_ms=int(row.get("dateTakenMs") or 0),
                            micloud_keys=gallery_keys,
                            sandbox=self.sandbox,
                            dest_dir=host_path.parent,
                            final_filename=fname,
                            ensure_dest_dir=ensure_fn,
                            speed_limit_kbps=int(task.get("speedLimitKBps") or 0),
                            cancel_event=cancel_event,
                            known_disk_sha1s=known_disk_sha1s,
                            force_target_path=host_path,
                            repair_mode=action,
                            path_allowed=_allowed_repair,
                        )
                    elif task_type == "note":
                        # Item 3: Re-verify current cloud classification before repairing any note/attachment.
                        if item_id.startswith(("note_att:", "note_md:", "note_json:")):
                            nid_chk = item_id.split(":", 2)[1]
                            detail_chk = note_detail_cache.get(nid_chk)
                            if detail_chk is None:
                                detail_chk = fetch_note_detail(client, nid_chk)
                                note_detail_cache[nid_chk] = detail_chk
                            _, detail_is_priv = _classify_note_folder(detail_chk)
                            if detail_is_priv is None:
                                raise MiCloudError(
                                    "NOTE_CLASSIFICATION_UNKNOWN",
                                    "无法核验该笔记当前普通/私密归属，已拒绝写入原路径",
                                    409,
                                )
                            row_is_priv = alb_id == PRIVATE_NOTE_FOLDER_ID
                            task_priv_on = bool(task.get("includePrivateNotes", False))
                            task_priv_eff = str(task.get("privateEffectivePath") or "").rstrip("/") if task_priv_on else ""
                            if detail_is_priv:
                                if not task_priv_on or not task_priv_eff:
                                    raise MiCloudError(
                                        "NOTE_SCOPE_CHANGED",
                                        "该笔记在云端已移入私密分类，但当前任务未启用私密笔记备份，已拒绝写回原目录",
                                        409,
                                    )
                                if not row_is_priv or not _is_strict_subpath(logical_path, task_priv_eff):
                                    raise MiCloudError(
                                        "NOTE_SCOPE_CHANGED",
                                        "该笔记在云端已移入私密分类，原普通路径已失效，请重新同步按新范围备份",
                                        409,
                                    )
                            elif row_is_priv:
                                raise MiCloudError(
                                    "NOTE_SCOPE_CHANGED",
                                    "该笔记在云端已移出私密分类，原私密路径已失效，请重新同步按新范围备份",
                                    409,
                                )
                        if item_id.startswith("note_att:"):
                            parts = item_id.split(":", 2)
                            att_fid = parts[2] if len(parts) == 3 else ""
                            res = download_note_attachment(
                                client,
                                file_id=att_fid,
                                mime_type=str(row.get("mimeType") or ""),
                                digest=str(row.get("sha1") or ""),
                                micloud_keys=gallery_keys,
                                sandbox=self.sandbox,
                                dest_dir=host_path.parent,
                                dest_logical_dir=parent_logical,
                                final_filename=fname,
                                ensure_dest_dir=ensure_fn,
                                speed_limit_kbps=int(task.get("speedLimitKBps") or 0),
                                cancel_event=cancel_event,
                                force_target_path=host_path,
                                repair_mode=action,
                                path_allowed=_struct_path_allowed,
                            )
                        elif item_id.startswith("todo:") and cached_todos is not None:
                            data = (
                                json.dumps({"count": len(cached_todos), "todos": cached_todos}, ensure_ascii=False, indent=2).encode("utf-8")
                                if item_id == "todo:json"
                                else render_todos_markdown(cached_todos).encode("utf-8")
                            )
                            res = write_structured_for_repair(
                                self.sandbox,
                                logical_path,
                                data,
                                item_id=item_id,
                                repair_mode=action,
                                cancel_event=cancel_event,
                                path_allowed=_struct_path_allowed,
                            )
                        elif item_id.startswith(("note_md:", "note_json:")):
                            nid = item_id.split(":", 1)[1]
                            detail = note_detail_cache[nid]
                            decrypted = decrypt_note_entry(detail, gallery_keys)
                            source_md_sha1 = None
                            if item_id.startswith("note_json:"):
                                data = json.dumps(decrypted, ensure_ascii=False, indent=2).encode("utf-8")
                            else:
                                is_priv = alb_id == PRIVATE_NOTE_FOLDER_ID
                                current_fid, _ = _classify_note_folder(decrypted)
                                f_name = "私密笔记" if is_priv else ((cached_note_folders or {}).get(current_fid) or NOTE_DEFAULT_FOLDER_LABEL)
                                note_root = (task["privateEffectivePath"] if is_priv else task["targetDir"]).rstrip("/")
                                if not _is_strict_subpath(logical_path, note_root):
                                    raise MiCloudError("NOTE_SCOPE_CHANGED", "笔记正文不在当前任务目录内，未更新。", 409)
                                att_map = {}
                                original_links = {}
                                for a in extract_note_attachments(decrypted):
                                    fid = a["fileId"]
                                    iid = f"note_att:{nid}:{fid}"
                                    choice = ledger.get_rebuild_decision(task_id, iid)
                                    if choice:
                                        original_links[fid] = "attachments/" + choice["relPath"].rsplit("/", 1)[-1]
                                        if choice["action"] == "keep_local":
                                            continue
                                    att_row = ledger.get_synced_item(task_id, iid)
                                    if not att_row or (att_row["albumId"] == PRIVATE_NOTE_FOLDER_ID) != is_priv:
                                        raise MiCloudError("NOTE_LINKS_PENDING", "笔记附件尚未就绪，未更新正文。", 409)
                                    att_logical, att_host = self._resolve_synced_item_paths(task, att_row)
                                    if (not _is_strict_subpath(att_logical, note_root) or att_host.is_symlink()
                                            or not att_host.is_file() or not att_row["diskSha1"]
                                            or _file_sha1_cancellable(att_host, cancel_event) != att_row["diskSha1"]
                                            or (a["digest"] and a["digest"] != att_row["sha1"])):
                                        raise MiCloudError("NOTE_LINKS_PENDING", "笔记附件未通过校验，未更新正文。", 409)
                                    link = posixpath.relpath(att_logical, parent_logical)
                                    canonical = "attachments/" + att_host.name
                                    if link != canonical:
                                        original_links.setdefault(fid, canonical)
                                    att_map[fid] = link
                                data, source_md_sha1 = render_note_markdown_with_source(
                                    decrypted, f_name, att_map, original_links, is_private=is_priv)
                            refresh_guard = None
                            mode = action
                            if action == "refresh_links":
                                # Repairing one attachment is not consent to overwrite an edited Markdown.
                                def refresh_guard(path):
                                    self._check_rebuild_copy(path, disk_sha1_stored, cancel_event)
                                refresh_guard(host_path)
                                mode = ("overwrite" if host_path.exists() and hashlib.sha1(data).hexdigest() != disk_sha1_stored
                                        else "redownload")
                            res = write_structured_for_repair(
                                self.sandbox,
                                logical_path,
                                data,
                                item_id=item_id,
                                repair_mode=mode,
                                cancel_event=cancel_event,
                                mtime_ms=int(row.get("dateTakenMs") or 0),
                                before_commit_hook=refresh_guard,
                                path_allowed=_struct_path_allowed,
                            )
                            if source_md_sha1:
                                res["sha1"] = source_md_sha1
                        else:
                            raise ItemDeletedOnCloudError("不支持的笔记修复项")
                    elif task_type == "contact":
                        if item_id.startswith("contact_avatar:"):
                            av_fid = item_id.split(":", 1)[1]
                            res = download_contact_avatar(
                                client,
                                file_id=av_fid,
                                sandbox=self.sandbox,
                                dest_logical_dir=parent_logical,
                                stem=Path(fname).stem,
                                cancel_event=cancel_event,
                                force_target_path=host_path,
                                repair_mode=action,
                                path_allowed=_struct_path_allowed,
                            )
                        elif cached_contact_bundle is not None and item_id in ("contact:vcf", "contact:json"):
                            data = cached_contact_bundle[0] if item_id == "contact:vcf" else cached_contact_bundle[1]
                            res = write_structured_for_repair(
                                self.sandbox,
                                logical_path,
                                data,
                                item_id=item_id,
                                repair_mode=action,
                                cancel_event=cancel_event,
                                path_allowed=_struct_path_allowed,
                            )
                        else:
                            raise ItemDeletedOnCloudError("未找到可用的通讯录修复数据")
                    elif task_type in ("sms", "calllog"):
                        before_hook: Callable[[Path], None] | None = None
                        if item_id == archive_item_id:
                            if archive_candidate is None or archive_candidate_bytes is None:
                                raise MiCloudError("STRUCTURED_ARCHIVE_MISSING", f"未获取可用的{archive_label}主档修复数据", 500)
                            if archive_error is not None and archive_error.code in ("STRUCTURED_ARCHIVE_CORRUPT", "REBUILD_COPY_CHANGED") and action == "overwrite":
                                def _archive_old_master(hp: Path, td: str = str(task["targetDir"]).rstrip("/")) -> None:
                                    if hp.exists() and not hp.is_symlink() and hp.is_file():
                                        archive_drive_file_to_history(
                                            self.sandbox, td, hp, archive_name,
                                            cancel_event=cancel_event, keep_source=True,
                                        )
                                before_hook = _archive_old_master
                            data = archive_candidate_bytes
                        else:
                            # Derived repairs only use committed master data or strictly
                            # validated existing JSON, never an unpersisted cloud delta.
                            source = archive_committed if archive_committed is not None else archive_existing
                            if source is None:
                                raise archive_error or MiCloudError(
                                    "STRUCTURED_ARCHIVE_MISSING", f"本地{archive_label}主归档不可用，已拒绝生成派生产物", 409,
                                )
                            if item_id == f"{task_type}:csv":
                                render_csv = render_sms_csv if task_type == "sms" else render_calllog_csv
                                data = render_csv(source, archive_pmap)
                            elif task_type == "sms" and item_id.startswith("sms_conv:"):
                                conv_key = item_id.split(":", 1)[1]
                                match = next((md for k, _, md in build_sms_conversation_markdowns(source, archive_pmap) if k == conv_key), None)
                                if match is None:
                                    raise ItemDeletedOnCloudError("未在本地主归档中找到对应短信会话")
                                data = match.encode("utf-8")
                            else:
                                raise ItemDeletedOnCloudError(f"不支持的{archive_label}修复项")
                        res = write_structured_for_repair(
                            self.sandbox,
                            logical_path,
                            data,
                            item_id=item_id,
                            repair_mode=action,
                            cancel_event=cancel_event,
                            before_commit_hook=before_hook,
                            path_allowed=_struct_path_allowed,
                        )
                    else:
                        res = download_and_decrypt_item(
                            client,
                            item_payload,
                            is_shared=is_shared,
                            gallery_keys=gallery_keys,
                            sandbox=self.sandbox,
                            dest_dir=host_path.parent,
                            final_filename=fname,
                            ensure_dest_dir=ensure_fn,
                            speed_limit_kbps=int(task.get("speedLimitKBps") or 0),
                            exif_backfill_jpeg=bool(task.get("exifBackfillJpeg", False)),
                            cancel_event=cancel_event,
                            known_disk_sha1s=known_disk_sha1s,
                            resume_enabled=True,
                            xmp_sidecar=bool(task.get("xmpSidecar", False))
                                and not ledger.get_rebuild_decision(task_id, "sidecar:" + item_id)
                                and not ledger.is_rebuild_path_retained(task_id, str(row["relPath"]) + ".xmp"),
                            album_name=album_names.get(alb_id, ""),
                            force_target_path=host_path,
                            repair_mode=action,
                            allow_type_fallback=allow_fallback,
                        )
                    keep_canonical_anomaly = (
                        action == "copy"
                        and (
                            bool(ledger.get_rebuild_decision(task_id, item_id)) or ("sidecar:" + item_id in media_sides)
                            or (task_type in ("sms", "calllog") and item_id in ("sms:json", "sms:csv", "calllog:json", "calllog:csv"))
                            or (task_type == "note" and (item_id.startswith("note_att:") or item_id in ("todo:json", "todo:md")))
                            or (task_type == "contact" and item_id in ("contact:vcf", "contact:json"))
                        )
                    )
                    if keep_canonical_anomaly:
                        # Keep the ledger pointing at the canonical path AND keep the anomaly
                        # visible in verify reports because the original file (and any note MD link)
                        # remains untouched.
                        copy_name = str(res.get("fileName") or fname)
                        if task_type == "note" and item_id.startswith("note_att:"):
                            copied_canonical_notes[item_id] = (
                                f"已另存云端副本至 {copy_name}，原附件仍异常（正文 Markdown 仍引用原文件；如需替换请选择覆盖）"
                            )
                        else:
                            copied_canonical_notes[item_id] = (
                                f"已另存云端副本至 {copy_name}，原主归档仍异常（如需替换请选择覆盖，或选择移除记录）"
                            )
                        if res["status"] == "downloaded":
                            stats["downloaded"] += 1
                            stats["bytes"] += int(res["bytes"])
                        else:
                            stats["skipped"] += 1
                        continue
                    actual_name = str(res.get("fileName") or fname)
                    old_rel = str(row.get("relPath") or fname)
                    if actual_name != fname and "/" in old_rel:
                        new_rel = f"{old_rel.rsplit('/', 1)[0]}/{actual_name}"
                    else:
                        new_rel = actual_name if actual_name != fname else old_rel
                    if task_type == "drive" and drive_claims is not None:
                        drive_claims.remember(drive_parent, item_id, new_rel)
                    ledger.record_synced_item(
                        task_id=task_id,
                        item_id=item_id,
                        album_id=alb_id,
                        is_shared=is_shared,
                        file_name=actual_name,
                        rel_path=new_rel,
                        size_bytes=int(res.get("fileSize", res["bytes"])),
                        sha1=str(res["sha1"]),
                        disk_sha1=str(res.get("diskSha1") or res["sha1"]),
                        media_type=(
                            "audio"
                            if task_type == "recorder"
                            else (
                                "file"
                                if task_type == "drive"
                                else (
                                    str(row.get("mediaType") or "document")
                                    if task_type in STRUCTURED_TASK_TYPES
                                    else media_type
                                )
                            )
                        ),
                        mime_type=(
                            str(rec_item.get("mimeType") or row.get("mimeType") or "")
                            if task_type == "recorder"
                            else str(row.get("mimeType") or "")
                        ),
                        date_taken_ms=(
                            int(rec_item.get("recordedAtMs") or row.get("dateTakenMs") or 0)
                            if task_type == "recorder"
                            else int(row.get("dateTakenMs") or 0)
                        ),
                    )
                    if item_id == archive_item_id and action in ("redownload", "overwrite"):
                        archive_committed = archive_candidate
                        if task_type == "sms":
                            ledger.clear_sms_thread_cache(task_id)
                    resolved_ids.add(item_id)
                    sid = "sidecar:" + item_id
                    if sid in media_sides and sid not in explicit_ids and action != "copy":
                        _, side_host = self._resolve_synced_item_paths(task, media_sides[sid])
                        if not side_host.exists() and not side_host.is_symlink():
                            try:
                                repair_side(sid, "redownload")
                            except TaskCancelledError:
                                raise
                            except (MiCloudError, SecurityBoundaryError, OSError) as exc:
                                if getattr(exc, "code", "") == "AUTH_EXPIRED":
                                    raise
                                failed_errors[sid] = str(exc)[:300]
                                stats["failed"] += 1
                    # A verified restoration of the shared physical attachment also
                    # fixes the other rows that assert precisely the same file identity.
                    if (
                        compatible_note_att_owners
                        and actual_name == fname
                        and Path(res.get("path") or "") == host_path
                        and int(res.get("fileSize", res["bytes"])) == note_att_size
                        and str(res.get("diskSha1") or res["sha1"]).strip().lower() == note_att_sha1
                    ):
                        resolved_ids.update(compatible_note_att_owners)
                    if res["status"] == "downloaded":
                        stats["downloaded"] += 1
                        stats["bytes"] += int(res["bytes"])
                    else:
                        stats["skipped"] += 1
                except ItemDeletedOnCloudError:
                    purge_staging_parts(host_path.parent, item_ids={item_id})
                    local_exists = host_path.exists() or host_path.is_symlink()
                    if not local_exists:
                        ledger.delete_synced_items(task_id, [item_id])
                        pruned_ids.add(item_id)
                    else:
                        ledger.mark_items_cloud_deleted(task_id, [item_id], deleted=True)
                        deleted_local_kept_ids.add(item_id)
                    stats["skipped"] += 1
                except (TaskCancelledError, SecurityBoundaryError):
                    raise
                except E2eeError as exc:
                    if exc.code == "E2EE_UNLOCK_REQUIRED":
                        raise
                    stats["failed"] += 1
                    failed_errors[item_id] = f"{exc}（{exc.code}）"[:300]
                except MiCloudError as exc:
                    if exc.code == "AUTH_EXPIRED":
                        raise
                    stats["failed"] += 1
                    failed_errors[item_id] = f"{exc}（{exc.code}）"[:300]
                except Exception as exc:
                    stats["failed"] += 1
                    failed_errors[item_id] = f"补拉失败：{exc}"[:300]
        finally:
            if resolved_ids or pruned_ids or deleted_local_kept_ids or failed_errors or copied_canonical_notes:
                try:
                    existing_report = ledger.get_verify_report(task_id, include_items=True)
                    if existing_report is not None:
                        new_items: list[dict[str, Any]] = []
                        resolved_items: list[dict[str, Any]] = []
                        pruned_items: list[dict[str, Any]] = []
                        for it in existing_report.get("items") or []:
                            iid = str(it.get("itemId") or "")
                            if iid in resolved_ids:
                                resolved_items.append(it)
                                continue
                            if iid in pruned_ids:
                                pruned_items.append(it)
                                continue
                            if iid in deleted_local_kept_ids:
                                item_copy = dict(it)
                                item_copy["cloudDeleted"] = True
                                item_copy["defaultAction"] = "skip"
                                item_copy["error"] = (
                                    "云端录音已删除（50202），无法补拉；本地文件已保留"
                                    if task_type == "recorder"
                                    else (
                                        "云端文件已删除或不可用，无法补拉；本地文件已保留"
                                        if task_type == "drive"
                                        else "云端文件已删除（50050），无法补拉；本地文件已保留"
                                    )
                                )
                                new_items.append(item_copy)
                                continue
                            if iid in copied_canonical_notes:
                                item_copy = dict(it)
                                item_copy["error"] = copied_canonical_notes[iid][:300]
                                new_items.append(item_copy)
                                continue
                            if iid in failed_errors:
                                item_copy = dict(it)
                                item_copy["error"] = failed_errors[iid][:300]
                                new_items.append(item_copy)
                                continue
                            new_items.append(it)
                        ledger.save_verify_report(
                            task_id,
                            _recompute_verify_counts(
                                existing_report,
                                new_items,
                                resolved_items=resolved_items,
                                pruned_items=pruned_items,
                            ),
                        )
                except sqlite3.Error:
                    pass

        self._update_progress(
            phase="repairing",
            currentFile="",
            processed=total,
            totalItems=total,
            percent=100.0,
        )
        msg = f"异常补拉完成：成功 {stats['downloaded']}，跳过 {stats['skipped']}，失败 {stats['failed']}"
        notes: list[str] = []
        if archive_committed is not None and ledger.get_rebuild_committed(task_id):
            stale = self._mark_stale_archive_exports(ledger, task, task_type, archive_committed, archive_pmap)
            if stale:
                notes.append(f"{stale} 项导出需要重新同步或补拉")
        if copied_canonical_notes:
            notes.append(f"已另存副本并保留原异常项 {len(copied_canonical_notes)} 项")
        if pruned_ids:
            notes.append(f"已清理失效记录 {len(pruned_ids)} 项")
        if deleted_local_kept_ids:
            notes.append(f"云端已删除但保留本地文件 {len(deleted_local_kept_ids)} 项")
        if notes:
            msg += f"（{'，'.join(notes)}）"
        if stats["failed"] > 0:
            st_out = "failed" if (stats["downloaded"] == 0 and stats["skipped"] == 0) else "partial"
            return st_out, msg
        return "succeeded", msg

    def _execute_job(
        self,
        task_id: str,
        mode: str,
        trigger_type: str,
        cancel_event: threading.Event,
        *,
        extra: dict[str, Any] | None = None,
        task_snapshot: dict[str, Any] | None = None,
    ) -> str:
        with self._lock:
            task = copy.deepcopy(task_snapshot) if task_snapshot is not None else dict(self._tasks.get(task_id) or {})
            account_id = str(task.get("accountId") or "")
            task_name = str(task.get("name") or "")
            task_type = str(task.get("taskType") or "gallery")
            if not task or account_id not in self._accounts_meta:
                return "skipped"
        run_id = f"run_{uuid.uuid4().hex[:12]}"
        ledger = self._get_ledger(account_id)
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
            self.sandbox.ensure_pool_ready()
            is_forget_only_repair = mode == "repair" and all(
                str(a.get("action") or "") == "forget" for a in (extra_data.get("actions") or [])
            )
            if mode != "verify" and not is_forget_only_repair:
                with self._lock:
                    priv_eff = (
                        str(task.get("privateEffectivePath") or "")
                        if (task.get("includePrivateAlbum") or task.get("includePrivateNotes"))
                        else ""
                    )
                    self._assert_no_cross_type_dir_conflict_locked(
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
                    self._prepare_pending_root_for_write(
                        task, str(task.get("targetDir") or ""), consume=False
                    )
            if mode in ("rebuild_sync", "resolve_conflicts"):
                # The worker owns a snapshot of the persisted task. Revalidate
                # its roots before each provider write.
                check_ownership = self._make_rebuild_ownership_checker(task, cancel_event)

                if mode == "rebuild_sync":
                    status, message, completed, report_path = self.rebuild_provider.run(
                        task, ledger=ledger, cancel=cancel_event, check_ownership=check_ownership,
                        progress=self._update_progress, stats=stats, run_id=run_id,
                    )
                    if report_path:
                        ledger.set_run_local_only_report(run_id, report_path)
                        local_only_path = report_path
                    rebuild_completed = completed
                else:
                    status, message = self.rebuild_provider.resolve_conflicts(
                        task, ledger=ledger, cancel=cancel_event, check_ownership=check_ownership,
                        progress=self._update_progress, stats=stats, actions=extra_data.get("actions", []),
                    )
            elif mode == "verify":
                verify_mode = str(extra_data.get("verifyMode") or "quick")
                with self._lock:
                    acct_meta = self._accounts_meta.get(account_id) or {}
                    acct_expired = str(acct_meta.get("status") or "ok") == "auth_expired"
                status, message = self._run_verify_body(
                    task=task,
                    ledger=ledger,
                    verify_mode=verify_mode,
                    cancel_event=cancel_event,
                    stats=stats,
                    client_getter=lambda: self._get_client(account_id),
                    account_auth_expired=acct_expired,
                    on_auth_expired=lambda msg: self._mark_account_auth_expired(account_id, msg),
                )
            elif mode == "repair" and all(
                str(a.get("action") or "") == "forget" for a in (extra_data.get("actions") or [])
            ):
                actions = list(extra_data.get("actions") or [])
                status, message = self._run_repair_body(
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
                client = self._get_client(account_id)
                client.send_auto_renewal()
                if task_type == "recorder":
                    micloud_keys = self._micloud_key_map(account_id)
                    if mode == "repair":
                        actions = list(extra_data.get("actions") or [])
                        status, message = self._run_repair_body(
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
                        handled_incomplete = self._reclassify_incomplete_rebuild_items(task, ledger, cancel_event, stats)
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
                        self._update_progress(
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
                            self._process_single_recording(
                                task=task,
                                client=client,
                                ledger=ledger,
                                micloud_keys=micloud_keys,
                                item=item,
                                cancel_event=cancel_event,
                                stats=stats,
                                total_items=total_items,
                            )
                        if stats["failed"] > 0:
                            status = "failed" if (stats["downloaded"] == 0 and stats["skipped"] == 0) else "partial"
                        message = f"失败项重试完成：成功 {stats['downloaded']}，跳过 {stats['skipped']}，仍失败 {stats['failed']}"
                    else:
                        self._safe_cleanup_stale_staging(str(task.get("targetDir") or ""), "", task=task)
                        self._update_progress(
                            phase="scanning",
                            processed=0,
                            totalItems=None,
                            percent=None,
                        )
                        all_recordings, list_truncated = list_recordings_ex(client, cancel_event=cancel_event)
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
                        self._update_progress(
                            phase="downloading" if total_items > 0 else "scanning",
                            processed=0,
                            totalItems=total_items,
                            percent=_compute_progress_percent(0, total_items, allow_complete=(total_items == 0)),
                        )
                        handled_incomplete = self._reclassify_incomplete_rebuild_items(task, ledger, cancel_event, stats)
                        for item in eligible:
                            if cancel_event.is_set():
                                raise TaskCancelledError("任务已停止")
                            if str(item.get("id") or "").strip() in handled_incomplete:
                                continue
                            self._process_single_recording(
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
                        if stats["failed"] > 0:
                            status = "failed" if (stats["downloaded"] == 0 and stats["skipped"] == 0) else "partial"
                            label = "备份失败" if status == "failed" else "备份完成（部分失败）"
                            message = f"{label}：新增 {stats['downloaded']}，跳过 {stats['skipped']}，失败 {stats['failed']}"
                        else:
                            message = f"备份完成：新增 {stats['downloaded']}，跳过 {stats['skipped']}"
                elif task_type == "drive":
                    micloud_keys = self._micloud_key_map(account_id)
                    if mode == "repair":
                        actions = list(extra_data.get("actions") or [])
                        status, message = self._run_repair_body(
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
                        handled_incomplete = self._reclassify_incomplete_rebuild_items(task, ledger, cancel_event, stats)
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
                        self._update_progress(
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
                            self._process_single_drive_file(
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
                        if stats["failed"] > 0:
                            status = "failed" if (stats["downloaded"] == 0 and stats["skipped"] == 0) else "partial"
                        message = f"失败项重试完成：成功 {stats['downloaded']}，跳过 {stats['skipped']}，仍失败 {stats['failed']}"
                    else:
                        self._safe_cleanup_stale_staging(str(task.get("targetDir") or ""), "", task=task)
                        self._update_progress(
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
                            self._update_progress(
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
                            self._update_progress(
                                phase="downloading" if total_items > 0 else "scanning",
                                processed=0,
                                totalItems=total_items,
                                percent=_compute_progress_percent(0, total_items, allow_complete=(total_items == 0)),
                            )
                            handled_incomplete = self._reclassify_incomplete_rebuild_items(task, ledger, cancel_event, stats)
                            for node, rel_segs, top_fid in eligible_files:
                                if cancel_event.is_set():
                                    raise TaskCancelledError("任务已停止")
                                if str(node.get("id") or "") in handled_incomplete:
                                    continue
                                self._process_single_drive_file(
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
                            if stats["failed"] > 0:
                                status = "failed" if (stats["downloaded"] == 0 and stats["skipped"] == 0) else "partial"
                                label = "备份失败" if status == "failed" else "备份完成（部分失败）"
                                message = f"{label}：新增 {stats['downloaded']}，跳过 {stats['skipped']}，失败 {stats['failed']}"
                            else:
                                message = f"备份完成：新增 {stats['downloaded']}，跳过 {stats['skipped']}"
                elif task_type in STRUCTURED_TASK_TYPES:
                    micloud_keys = self._micloud_key_map(account_id) if task_type != "contact" else {}
                    if mode == "repair":
                        actions = list(extra_data.get("actions") or [])
                        status, message = self._run_repair_body(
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
                        status, message = self._execute_note_sync(
                            task=task,
                            client=client,
                            ledger=ledger,
                            micloud_keys=micloud_keys,
                            cancel_event=cancel_event,
                            stats=stats,
                        )
                    elif task_type == "contact":
                        status, message = self._execute_contact_sync(
                            task=task,
                            client=client,
                            ledger=ledger,
                            cancel_event=cancel_event,
                            stats=stats,
                        )
                    elif task_type == "sms":
                        status, message = self._execute_sms_sync(
                            task=task,
                            client=client,
                            ledger=ledger,
                            micloud_keys=micloud_keys,
                            cancel_event=cancel_event,
                            stats=stats,
                        )
                    else:
                        status, message = self._execute_calllog_sync(
                            task=task,
                            client=client,
                            ledger=ledger,
                            micloud_keys=micloud_keys,
                            cancel_event=cancel_event,
                            stats=stats,
                        )
                else:
                    album_info = self.get_albums(account_id, refresh=False)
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
                    gallery_keys = self._gallery_key_map(account_id)

                    if mode == "repair":
                        actions = list(extra_data.get("actions") or [])
                        status, message = self._run_repair_body(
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
                        handled_incomplete = self._reclassify_incomplete_rebuild_items(task, ledger, cancel_event, stats)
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
                        self._update_progress(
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
                            self._process_single_item(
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
                        if stats["failed"] > 0:
                            status = "failed" if (stats["downloaded"] == 0 and stats["skipped"] == 0) else "partial"
                        message = f"失败项重试完成：成功 {stats['downloaded']}，跳过 {stats['skipped']}，仍失败 {stats['failed']}"
                    else:
                        self._safe_cleanup_stale_staging(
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
                        self._update_progress(
                            phase="scanning",
                            processed=0,
                            totalItems=total_items,
                            percent=(
                                _compute_progress_percent(0, total_items, allow_complete=False)
                                if total_items is not None
                                else None
                            ),
                        )
                        handled_incomplete = self._reclassify_incomplete_rebuild_items(task, ledger, cancel_event, stats)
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
                                self._update_progress(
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
                                    self._process_single_item(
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
                                self._update_progress(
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
                                    self._process_single_item(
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
                            self._update_progress(
                                processed=processed_now,
                                totalItems=total_items,
                                percent=_compute_progress_percent(processed_now, total_items, allow_complete=True),
                            )

                        if stats["failed"] > 0:
                            status = "failed" if (stats["downloaded"] == 0 and stats["skipped"] == 0) else "partial"
                            label = "备份失败" if status == "failed" else "备份完成（部分失败）"
                            message = f"{label}：新增 {stats['downloaded']}，跳过 {stats['skipped']}，失败 {stats['failed']}"
                        else:
                            message = f"备份完成：新增 {stats['downloaded']}，跳过 {stats['skipped']}"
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
            self._log(logging.WARNING, "rebuild_not_completed", error_code=exc.code)
        except E2eeError as exc:
            status = "e2ee_required" if exc.code == "E2EE_UNLOCK_REQUIRED" else "failed"
            message = str(exc)
        except MiCloudError as exc:
            status = "auth_expired" if exc.code == "AUTH_EXPIRED" else "failed"
            message = str(exc)
            if exc.code == "AUTH_EXPIRED":
                self._mark_account_auth_expired(account_id, message)
        except SecurityBoundaryError as exc:
            status = "failed"
            message = str(exc)
        except Exception as exc:
            status = "failed"
            message = f"任务异常中止：{type(exc).__name__}"
            self._log(logging.ERROR, "task_run_exception", task_id=task_id, exc_type=type(exc).__name__)

        retain_limit = self.get_run_history_limit()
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
            self._prune_runs_to_limit(retain_limit)
        except sqlite3.Error as exc:
            self._log(logging.WARNING, "run_finish_ledger_error", task_id=task_id, exc_type=type(exc).__name__)
        if mode not in ("verify", "repair", "resolve_conflicts"):
            with self._lock:
                if task_id in self._tasks:
                    current_task = self._tasks[task_id]
                    current_task["lastRunAt"] = _now_ts()
                    # An explicit stop is durable as soon as the request returns;
                    # a later service shutdown must not turn it into an auto-resume.
                    explicitly_stopped = (mode == "rebuild_sync" and not rebuild_completed
                                          and current_task.get("lastRunStatus") == "cancelled")
                    if not explicitly_stopped:
                        current_task["lastRunStatus"] = ("interrupted" if mode == "rebuild_sync"
                            and status == "cancelled" and self._stop_event.is_set() else status)
                        current_task["lastRunMessage"] = message
                    if mode == "rebuild_sync" and rebuild_completed:
                        current_task.pop("rebuildPending", None)
                    self._save_config_locked()
        if mode == "rebuild_sync" and rebuild_completed and local_only_path and self._notifier is not None:
            try:
                self._notifier.upsert(
                    self._notif_id(task_id, "local_only"), title="原位重建文件清单",
                    status="succeeded", stage="发现仅本地文件", progress_mode="determinate", percent=100.0,
                    detail=f"任务‘{task_name}’重建时发现一些存在于本地，但不包含在云端的文件，可前往‘{local_only_path}’查看文件清单。",
                )
            except Exception:
                pass
        if mode == "rebuild_sync" and rebuild_completed:
            self._reconcile_realtime()
        self._notify_terminal(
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

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            with self._queue_cond:
                while not self._queue and not self._stop_event.is_set():
                    self._queue_cond.wait(timeout=1.0)
                if self._stop_event.is_set():
                    return
            try:
                self.run_next_job_sync()
            except Exception as exc:
                self._log(logging.ERROR, "worker_loop_error", exc_type=type(exc).__name__)

    def _scheduler_loop(self) -> None:
        while not self._stop_event.wait(30.0):
            self._clear_resolved_block_alerts()
            now = _now_ts()
            dt_now = datetime.fromtimestamp(now)
            with self._lock:
                valid_accounts = set(self._accounts_meta.keys())
                snapshot = [dict(t) for t in self._tasks.values()]
            for task in snapshot:
                if not task.get("enabled", True):
                    continue
                if str(task.get("accountId") or "") not in valid_accounts:
                    continue
                schedule = str(task.get("schedule") or "manual")
                last_run = int(task.get("lastRunAt") or 0)
                due = False
                if schedule in SCHEDULE_SECONDS:
                    due = (now - last_run) >= SCHEDULE_SECONDS[schedule]
                elif schedule == "daily":
                    daily_time = str(task.get("dailyTime") or "03:00")
                    if _HHMM_RE.fullmatch(daily_time):
                        hh, mm = (int(x) for x in daily_time.split(":"))
                        target_today = dt_now.replace(hour=hh, minute=mm, second=0, microsecond=0).timestamp()
                        due = now >= target_today and last_run < int(target_today)
                if due:
                    try:
                        self.enqueue_task(str(task["id"]), mode="sync", trigger_type="schedule")
                    except MiCloudError as exc:
                        self._record_auto_trigger_block(str(task["id"]), "schedule", exc)
                        continue

    def _reconcile_realtime(self) -> None:
        """Sync on-demand MiPush listeners with enabled realtime tasks.

        Caller MUST NOT hold self._lock.
        """
        if not self._start_realtime or self._stop_event.is_set():
            return
        with self._reconcile_lock:
            if not self._start_realtime or self._stop_event.is_set():
                return
            desired: dict[str, dict[str, Any]] = {}
            with self._lock:
                needed_accounts: dict[str, set[str]] = {}
                for t in self._tasks.values():
                    t_type = str(t.get("taskType") or "gallery")
                    if t_type not in TASK_TYPE_WATERMARKS:
                        continue
                    if not t.get("enabled", True) or not t.get("realtimeEnabled", False) or t.get("rebuildPending"):
                        continue
                    aid_key = str(t.get("accountId") or "")
                    if aid_key:
                        if t_type == "note" and not bool(t.get("includeTodo", True)):
                            needed_accounts.setdefault(aid_key, set()).add(NOTE_WATERMARK_NAME)
                        else:
                            needed_accounts.setdefault(aid_key, set()).update(TASK_TYPE_WATERMARKS[t_type])
                for aid in sorted(needed_accounts):
                    meta = self._accounts_meta.get(aid)
                    sess = self._sessions.get(aid)
                    if not meta or not sess:
                        continue
                    if str(meta.get("status") or "ok") == "auth_expired":
                        continue
                    user_id = str(meta.get("userId") or sess.get("userId") or "").strip()
                    if not user_id.isdigit():
                        continue
                    device_id = str(sess.get("deviceId") or f"wb_{aid}").strip()

                    session_gen = self._session_gens.get(aid, 0)

                    def _make_token_getter(target_aid: str, gen: int) -> Callable[[], str]:
                        def _get_token() -> str:
                            with self._lock:
                                if self._session_gens.get(target_aid, 0) != gen:
                                    return ""
                                cur = self._sessions.get(target_aid) or {}
                                return str((cur.get("cloudCookies") or {}).get("serviceToken") or "")

                        return _get_token

                    def _make_renew_fn(target_aid: str, gen: int) -> Callable[[], dict[str, Any]]:
                        def _renew() -> dict[str, Any]:
                            try:
                                with self._lock:
                                    if self._stop_event.is_set() or self._session_gens.get(target_aid, 0) != gen:
                                        return {"ok": False, "kind": "auth_expired"}
                                    client = self._get_client(target_aid)
                            except MiCloudError:
                                return {"ok": False, "kind": "auth_expired"}
                            return client.silent_renew()

                        return _renew

                    desired[aid] = {
                        "user_id": user_id,
                        "device_id": device_id,
                        "session_gen": session_gen,
                        "watched_watermarks": frozenset(needed_accounts[aid]),
                        "token_getter": _make_token_getter(aid, session_gen),
                        "renew_fn": _make_renew_fn(aid, session_gen),
                    }
            self._realtime.reconcile(desired)

    def _handle_realtime_trigger(
        self,
        account_id: str,
        changed_watermarks: frozenset[str] | None = None,
    ) -> None:
        if changed_watermarks is not None:
            target_types: set[str] = set()
            for wm in changed_watermarks:
                target_types.update(WATERMARK_TO_TASK_TYPES.get(wm, ()))
            if not target_types:
                return
        else:
            target_types = {"gallery"}
        with self._lock:
            meta = self._accounts_meta.get(account_id)
            if not meta or str(meta.get("status") or "ok") == "auth_expired":
                return
            only_todo_wm = (
                changed_watermarks is not None
                and TODO_WATERMARK_NAME in changed_watermarks
                and NOTE_WATERMARK_NAME not in changed_watermarks
            )
            task_ids = [
                tid
                for tid, t in sorted(self._tasks.items())
                if str(t.get("accountId") or "") == account_id
                and str(t.get("taskType") or "gallery") in target_types
                and bool(t.get("enabled", True))
                and bool(t.get("realtimeEnabled", False))
                and not bool(t.get("rebuildPending", False))
                and not (
                    only_todo_wm
                    and str(t.get("taskType") or "") == "note"
                    and not bool(t.get("includeTodo", True))
                )
            ]
        for tid in task_ids:
            self._enqueue_realtime_task(tid)

    def _enqueue_realtime_task(self, tid: str) -> None:
        """Apply ordinary realtime enqueue/coalescing to a live task."""
        try:
            # Keep validation and enqueue atomic with respect to disabling,
            # rebinding or deleting the task. enqueue_task uses this same RLock.
            with self._lock:
                task = self._tasks.get(tid)
                meta = self._accounts_meta.get(str(task.get("accountId") or "")) if task else None
                if (
                    self._stop_event.is_set()
                    or not task
                    or not meta
                    or str(meta.get("status") or "ok") == "auth_expired"
                    or not bool(task.get("enabled", True))
                    or not bool(task.get("realtimeEnabled", False))
                    or bool(task.get("rebuildPending", False))
                ):
                    return
                res = self.enqueue_task(tid, mode="sync", trigger_type="realtime")
        except MiCloudError as exc:
            self._record_auto_trigger_block(tid, "realtime", exc)
            return
        if res.get("alreadyRunning") or (res.get("alreadyQueued") and res.get("queuedMode") != "sync"):
            retry_now = False
            with self._queue_cond:
                is_active = self._active_job is not None and str(self._active_job.get("taskId") or "") == tid
                queued_match = next((j for j in self._queue if str(j.get("taskId") or "") == tid), None)
                if is_active or (queued_match is not None and str(queued_match.get("mode") or "sync") != "sync"):
                    self._pending_realtime_tasks.add(tid)
                elif queued_match is None:
                    retry_now = True
            if retry_now:
                try:
                    self.enqueue_task(tid, mode="sync", trigger_type="realtime")
                except MiCloudError as exc:
                    self._record_auto_trigger_block(tid, "realtime", exc)

    def _mark_account_auth_expired(self, account_id: str, message: str) -> None:
        """Persist auth_expired status, clear pending realtime triggers, and reconcile listeners.

        Caller MUST NOT hold self._lock or self._queue_cond.
        """
        acct_tids: list[str] = []
        with self._lock:
            meta = self._accounts_meta.get(account_id)
            if not meta:
                return
            meta["status"] = "auth_expired"
            meta["lastError"] = message
            meta["lastCheckAt"] = _now_ts()
            acct_tids = [
                tid for tid, t in self._tasks.items() if str(t.get("accountId") or "") == account_id
            ]
            self._save_config_locked()
        if acct_tids:
            with self._queue_cond:
                self._pending_realtime_tasks.difference_update(acct_tids)
        self._reconcile_realtime()

    def _handle_realtime_auth_expired(self, account_id: str, session_gen: int) -> None:
        acct_tids: list[str] = []
        with self._lock:
            meta = self._accounts_meta.get(account_id)
            if not meta or self._session_gens.get(account_id, 0) != session_gen:
                return
            meta["status"] = "auth_expired"
            meta["lastError"] = "小米账号登录凭据已失效，实时监听已暂停，请重新登录"
            meta["lastCheckAt"] = _now_ts()
            acct_tids = [
                tid for tid, t in self._tasks.items() if str(t.get("accountId") or "") == account_id
            ]
            self._save_config_locked()
            if acct_tids:
                with self._queue_cond:
                    self._pending_realtime_tasks.difference_update(acct_tids)

    def begin_shutdown(self) -> None:
        """Signal work to stop before the SDK drains already accepted requests."""
        with self._lock:
            self._stop_event.set()
        with self._queue_cond:
            if self._active_job is not None:
                self._active_job["cancel"].set()
            self._pending_realtime_tasks.clear()
            self._queue.clear()
            self._queue_cond.notify_all()
        # Release authentication waiters before the SDK drains HTTP requests.
        self._qr_manager.close()
        self._password_manager.close()

    def close(self, timeout: float = 10.0) -> bool:
        """Allow the active job to finish cancellation writes within the budget."""
        deadline = time.monotonic() + max(0.0, float(timeout))
        self.begin_shutdown()

        # The manager's closed flag also prevents an in-flight reconcile from
        # starting new listeners. Signal every listener without waiting per account.
        self._realtime.close(timeout=0.0)
        with self._queue_cond:
            self._queue_cond.wait_for(
                lambda: self._active_job is None, timeout=max(0.0, deadline - time.monotonic())
            )
        current = threading.current_thread()
        threads = (self._worker_thread, self._scheduler_thread)
        for thread in threads:
            if thread is not None and thread is not current:
                thread.join(timeout=max(0.0, deadline - time.monotonic()))
        with self._queue_cond:
            idle = self._active_job is None and not any(t is not None and t.is_alive() for t in threads)
        if not idle:
            # A blocked network operation may outlast the stop budget. Never
            # close a database beneath that operation or claim a clean save.
            self._log(logging.ERROR, "service_shutdown_timeout", persist=True)
            return False

        if self._owns_notifier and self._notifier is not None:
            try:
                self._notifier.close(timeout=min(1.5, max(0.0, deadline - time.monotonic())))
            except Exception:
                pass
        if not self._lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            self._log(logging.ERROR, "service_shutdown_timeout", persist=True)
            return False
        try:
            for client in self._clients.values():
                close_fn = getattr(client, "close", None)
                if callable(close_fn):
                    try:
                        close_fn()
                    except Exception:
                        pass
            self._clients.clear()
            for ledger in self._ledgers.values():
                ledger.close()
            self._ledgers.clear()
        finally:
            self._lock.release()
        return True

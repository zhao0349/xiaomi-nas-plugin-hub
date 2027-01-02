"""Stateful orchestration service for Xiaomi Cloud Backup (`micloudbackup`).

Manages multi-account sessions & E2EE key isolation, task validation (including
strict two-stage Private Album hidden-folder validation), global single-task
FIFO queue, scheduling, retry isolation, and safe 0600 atomic persistence.
"""

from __future__ import annotations

import collections
import json
import os
import re
import sys
import time
from collections.abc import Collection, Iterable, Mapping
from pathlib import Path
from typing import Any

from hub.security import SecurityBoundaryError, read_regular_file_bytes

try:
    from hub import log_utils as _mcb_log_utils
except ImportError:  # pragma: no cover - isolated tests
    _mcb_log_utils = None  # type: ignore[assignment]

try:
    from hub.notification_reporter import HubNotificationReporter as _HubNotificationReporter
except ImportError:  # pragma: no cover - isolated tests
    _HubNotificationReporter = None  # type: ignore[assignment]


from xmhub_micloudbackup.auth import (
    MiCloudError,
)
from xmhub_micloudbackup.drive import (
    DRIVE_ROOT_FOLDER_ID,
    allocate_drive_path_segments,
)
from xmhub_micloudbackup.gallery import (
    item_matches_media_filter as _item_matches_media_filter,
    PRIVATE_ALBUM_ID,
)
from xmhub_micloudbackup.ledger import AccountLedger
from xmhub_micloudbackup.notes import (
    PRIVATE_NOTE_FOLDER_ID,
)
from xmhub_micloudbackup.paths import (
    VALID_RECORDER_CATEGORIES,
    drive_smb_name_key,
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


def _svc() -> Any:
    return sys.modules["xmhub_micloudbackup.service"]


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

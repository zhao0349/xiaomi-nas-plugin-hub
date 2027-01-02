"""Task configuration, root conflict validation, staging, and CRUD for MiCloudBackup."""

from __future__ import annotations

import collections
import json
import logging
import os
import re
import sqlite3
import stat
import time
import uuid
from pathlib import Path
from typing import Any

from hub.security import SecurityBoundaryError

from auth import MiCloudError
from drive import DRIVE_SYNC_CURSOR_KEY, resolve_drive_tree_rel_path
from gallery import (
    PRIVATE_ALBUM_ID,
    cleanup_stale_staging_dirs,
    item_matches_media_filter as _item_matches_media_filter,
    purge_staging_parts,
)
from ledger import rebuild_scope
from mipush import TASK_TYPE_WATERMARKS
from notes import PRIVATE_NOTE_FOLDER_ID
from paths import (
    DRIVE_HISTORY_DIR_NAME,
    VALID_DIR_PRESETS,
    VALID_DRIVE_SCOPES,
    VALID_DRIVE_SYNC_MODES,
    VALID_RECORDER_CATEGORIES,
    VALID_RECORDER_DIR_PRESETS,
    drive_smb_name_key,
    validate_private_album_target,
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
_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{3,64}$")


def _now_ts() -> int:
    return int(time.time())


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



class TaskStore:
    """Collaborator owning task CRUD, root exclusivity, and pending-root staging."""

    def __init__(self, service: Any) -> None:
        self._service = service

    def public_task_view(
        self,
        task_id: str,
        *,
        queue_snapshot: tuple[str | None, dict[str, Any] | None, list[str]] | None = None,
    ) -> dict[str, Any]:
        t = self._service._tasks[task_id]
        account_id = str(t.get("accountId") or "")
        synced_count = 0
        failed_count = 0
        last_verify_summary: dict[str, Any] | None = None
        if account_id in self._service._accounts_meta:
            try:
                ledger = self._service._get_ledger(account_id)
                synced_count = ledger.count_synced(task_id)
                failed_count = ledger.count_failed(task_id)
                last_verify_summary = ledger.get_verify_report(task_id, include_items=False)
            except Exception:
                pass
        active_tid, active_progress, queued_ids = queue_snapshot or self._service._snapshot_queue()
        blocked_code, blocked_reason = self.compute_task_block_locked(task_id)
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
                self._service._public_account_view(account_id)["nickname"]
                if account_id in self._service._accounts_meta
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
        with self._service._lock:
            if account_id not in self._service._accounts_meta:
                raise MiCloudError("ACCOUNT_NOT_FOUND", "请选择有效的小米账号", 400)

        task_type = str(payload.get("taskType") or "gallery").strip()
        if task_type not in VALID_TASK_TYPES:
            raise MiCloudError("TASK_TYPE_UNSUPPORTED", "不支持的任务类型", 400)

        target_dir_raw = str(payload.get("targetDir") or "").strip()
        if not target_dir_raw:
            raise MiCloudError("TASK_INVALID_TARGET", "请选择 NAS 备份目标目录", 400)
        # Validate targetDir WITHOUT creating it on disk during save.
        target_dir, _ = self._service.sandbox.normalize_logical_and_host_path(target_dir_raw)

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
            if account_id not in self._service._accounts_meta:
                raise MiCloudError("ACCOUNT_NOT_FOUND", "请选择有效的小米账号", 400)
            if is_new:
                return {}
            prev = self._service._tasks.get(task_id)
            if prev is None:
                raise MiCloudError("TASK_NOT_FOUND", "要更新的备份任务不存在", 404)
            if prev.get("rebuildReviewRequired"):
                raise MiCloudError("REBUILD_REVIEW_REQUIRED", "这是旧版离线样板留下的任务，不能启动或编辑。请保留本地文件并重新创建任务", 409)
            if str(prev.get("taskType") or "gallery") != task_type:
                raise MiCloudError("TASK_TYPE_IMMUTABLE", "编辑已有备份任务时不支持更换任务类型", 400)
            prev_aid = str(prev.get("accountId") or "")
            if prev_aid != account_id and prev_aid in self._service._accounts_meta:
                raise MiCloudError("TASK_ACCOUNT_IMMUTABLE", "编辑已有备份任务时不支持更换所属小米账号", 400)
            return prev

        with self._service._lock:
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
                    self._service.sandbox,
                    private_parent_raw,
                    private_folder_raw,
                    private_hide_dot,
                )
                private_parent, _ = self._service.sandbox.normalize_logical_and_host_path(private_parent_raw)
                private_folder = private_folder_raw
                private_effective_path = eff_logical
                self.validate_intra_task_private_root(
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
                    self._service.sandbox,
                    private_parent_raw,
                    private_folder_raw,
                    private_hide_dot,
                )
                private_parent, _ = self._service.sandbox.normalize_logical_and_host_path(private_parent_raw)
                private_folder = private_folder_raw
                private_effective_path = eff_logical
                self.validate_intra_task_private_root(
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

        with self._service._lock:
            prev = previous_task_locked()
            target_changed = (
                is_new
                or str(prev.get("accountId") or "") != account_id
                or self.logical_paths_differ(str(prev.get("targetDir") or ""), target_dir)
            )
            private_flag = "includePrivateNotes" if task_type == "note" else "includePrivateAlbum"
            prev_priv_on = task_type in ("gallery", "note") and bool(prev.get(private_flag, False))
            prev_priv_eff = str(prev.get("privateEffectivePath") or "") if prev_priv_on else ""
            next_priv_on = bool(type_options.get(private_flag, False))
            next_priv_eff = str(type_options.get("privateEffectivePath") or "") if next_priv_on else ""
            priv_changed = (
                prev_priv_on != next_priv_on
                or (next_priv_on and bool(prev_priv_eff) and self.logical_paths_differ(prev_priv_eff, next_priv_eff))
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
                self.assert_not_running_root_change_locked(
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
                    prev_key = self.resolve_path_keys(prev_priv_eff)[0]
                    if not any(self.resolve_path_keys(path)[0] == prev_key for path in hist_priv_roots):
                        if not next_priv_on or self.logical_paths_differ(prev_priv_eff, next_priv_eff):
                            hist_priv_roots.append(prev_priv_eff)
                type_options["historicalPrivateRoots"] = hist_priv_roots

            self.assert_no_cross_type_dir_conflict_locked(
                task_id=task_id, task_type=task_type, target_dir=target_dir, private_eff=next_priv_eff,
            )
            if prev.get("rebuildPending") and rebuild_scope(prev) != rebuild_scope({
                    **prev, "accountId": account_id, "targetDir": target_dir, **type_options,
                    "privateEffectivePath": next_priv_eff,
            }):
                raise MiCloudError("REBUILD_PENDING", "请先完成原位重建，再修改备份目录或范围", 409)
            if _start_rebuild:
                self.assert_rebuild_root_readable(target_dir, "目标目录")
                if next_priv_eff:
                    self.assert_rebuild_root_readable(next_priv_eff, "私密目录")
                target_pending = False
            elif target_changed:
                self.assert_dir_empty_or_missing(target_dir, "目标目录")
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
                    or self.logical_paths_differ(prev_priv_eff, next_priv_eff)
                )
                if need_priv_empty:
                    private_album_id = PRIVATE_NOTE_FOLDER_ID if task_type == "note" else PRIVATE_ALBUM_ID
                    has_hist_priv_here = (
                        not is_new
                        and str(prev.get("accountId") or "") == account_id
                        and self.task_has_synced_private_under(account_id, task_id, next_priv_eff, private_album_id)
                    )
                    if not has_hist_priv_here:
                        label = "私密笔记目录" if task_type == "note" else "私密相册目录"
                        self.assert_dir_empty_or_missing(next_priv_eff, label)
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
                    self._service._get_ledger(account_id).set_cursor(task_id, DRIVE_SYNC_CURSOR_KEY, "")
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
                        and self._service._get_ledger(account_id).has_private_rebuild_choices(task_id)
                        and (not target_changed or new_private == old_private)):
                    raise MiCloudError("REBUILD_PRIVATE_SCOPE_CHANGED",
                        "私密目录中有已保留的原位重建文件。请同时选择新的独立目录，或删除任务后重新原位重建。", 409)
            self.persist_task_locked(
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
                        if self._service._get_ledger(account_id).reset_album_cursors(task_id, added_personal) > 0:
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
                self.prune_out_of_scope_failed_items_locked(next_task)

        self.clear_resolved_block_alerts()
        if not enabled or not next_task["realtimeEnabled"]:
            with self._service._queue_cond:
                self._service._pending_realtime_tasks.discard(task_id)
        if not _start_rebuild:
            self._service._reconcile_realtime()
        with self._service._lock:
            view = self.public_task_view(task_id)
        return {"task": view, "privateEffectivePath": next_priv_eff, "cursorReset": cursor_reset}

    def resolve_path_keys(self, logical_path: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
        logical_key = _smb_path_segments_key(logical_path)
        try:
            norm_logical, host_path = self._service.sandbox.normalize_logical_and_host_path(logical_path)
            logical_key = _smb_path_segments_key(norm_logical)
            real_parts = Path(os.path.realpath(str(host_path))).parts
            real_key = tuple(drive_smb_name_key(p) for p in real_parts if p and p not in ("/", "\\"))
        except (SecurityBoundaryError, OSError):
            real_key = logical_key
        return logical_key, real_key

    def logical_paths_differ(self, path_a: str, path_b: str) -> bool:
        """Compare destination identity, not the conservative SMB collision key."""
        a = str(path_a or "").strip()
        b = str(path_b or "").strip()
        if a == b:
            return False
        if not a or not b:
            return True
        try:
            _, host_a = self._service.sandbox.normalize_logical_and_host_path(a)
            _, host_b = self._service.sandbox.normalize_logical_and_host_path(b)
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

    def task_has_synced_private_under(
        self,
        account_id: str,
        task_id: str,
        private_eff: str,
        private_album_id: str,
    ) -> bool:
        if account_id not in self._service._accounts_meta or not private_eff:
            return False
        try:
            ledger = self._service._get_ledger(account_id)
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
                if not self.logical_paths_differ(row_root, private_eff):
                    return True
        except Exception:
            return False
        return False

    def prune_out_of_scope_failed_items_locked(self, task: dict[str, Any]) -> int:
        task_type = str(task.get("taskType") or "gallery")
        if task_type not in ("gallery", "recorder", "drive"):
            return 0
        if task_type == "drive" and str(task.get("driveScope") or "all") != "selected":
            return 0
        task_id = str(task["id"])
        account_id = str(task["accountId"])
        ledger = self._service._get_ledger(account_id)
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

    def persist_task_locked(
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
        previous = self._service._tasks.get(task_id)
        save_started = False
        config_saved = False

        def publish_config() -> None:
            nonlocal save_started, config_saved
            save_started = True
            self._service._tasks[task_id] = next_task
            self._service._save_config_locked()
            config_saved = True

        try:
            if start_rebuild:
                self._service._get_ledger(str(next_task["accountId"])).mark_rebuild_started(
                    task_id, before_commit=publish_config,
                )
            elif reset_target:
                # Hold the SQLite transaction open until the atomic JSON config
                # write succeeds. A config write error rolls the ledger back.
                self._service._get_ledger(str(next_task["accountId"])).reset_task_target_state(
                    task_id, before_commit=publish_config,
                )
            elif reset_private:
                # Hold the SQLite transaction open until the atomic JSON config
                # write succeeds. A config write error rolls the ledger back.
                self._service._get_ledger(str(next_task["accountId"])).reset_task_album_state(
                    task_id,
                    PRIVATE_ALBUM_ID,
                    reset_all_cursors=reset_cursors,
                    before_commit=publish_config,
                )
            elif reset_cursors:
                # Hold the SQLite transaction open until the atomic JSON config
                # write succeeds. A config write error rolls the ledger back.
                self._service._get_ledger(str(next_task["accountId"])).reset_task_cursors(
                    task_id, before_commit=publish_config,
                )
            else:
                publish_config()
        except Exception as exc:
            if previous is None:
                self._service._tasks.pop(task_id, None)
            else:
                self._service._tasks[task_id] = previous
            if config_saved:
                # The only remaining failure is a SQLite commit error after
                # config replacement. Restore the old config after rollback.
                try:
                    self._service._save_config_locked()
                except Exception as restore_exc:
                    self._service._log(logging.ERROR, "task_target_config_rollback_failed", task_id=task_id,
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

    def assert_rebuild_root_readable(self, logical_path: str, label: str) -> None:
        _, host_path = self._service.sandbox.normalize_logical_and_host_path(logical_path)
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

    def assert_dir_empty_or_missing(self, logical_path: str, label: str = "目标目录") -> None:
        """Require that a newly assigned or migrated destination is missing or strictly empty."""
        _, host_path = self._service.sandbox.normalize_logical_and_host_path(logical_path)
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
    def pending_empty_roots(task: dict[str, Any]) -> list[tuple[str, str, str]]:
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

    def prepare_pending_root_for_write(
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
        pending_roots = self.pending_empty_roots(task)
        if not pending_roots:
            return
        with self._service._lock:
            _, dest_host = self._service.sandbox.normalize_logical_and_host_path(logical_path)
            dest_ancestors = (dest_host, *dest_host.parents)
            relevant: list[tuple[str, str, str]] = []
            for flag, root, label in pending_roots:
                _, root_host = self._service.sandbox.normalize_logical_and_host_path(root)
                # SMB-equivalent names need not be the same physical directory.
                if root_host in dest_ancestors or any(_samefile_if_present(p, root_host) for p in dest_ancestors):
                    relevant.append((flag, root, label))
            if not relevant:
                return
            live_task = self._service._tasks.get(str(task["id"]))
            if live_task is None:
                raise MiCloudError("TASK_NOT_FOUND", "备份任务不存在", 404)
            pending_flags: list[str] = []
            for flag, root, label in relevant:
                path_key = "targetDir" if flag == "targetDirPendingEmptyCheck" else "privateEffectivePath"
                if str(live_task.get(path_key) or "") != root:
                    raise MiCloudError("TASK_DIR_CONFLICT", "备份任务目录已变更，请重新运行任务", 409)
                if live_task.get(flag):
                    self.assert_dir_empty_or_missing(root, label)
                    pending_flags.append(flag)
            if not consume:
                return
            # Consume before touching the filesystem. If the state write fails, no
            # writer may proceed, and the in-memory pending flags must be restored.
            if pending_flags:
                for flag in pending_flags:
                    live_task[flag] = False
                try:
                    self._service._save_config_locked()
                except Exception:
                    for flag in pending_flags:
                        live_task[flag] = True
                    raise
            for flag, _, _ in relevant:
                task[flag] = False

    def staging_cleanup_touches_pending_root(
        self, task: dict[str, Any], logical_path: str
    ) -> bool:
        pending = self.pending_empty_roots(task)
        if not pending:
            return False
        logical_key, host_key = self.resolve_path_keys(logical_path)
        for _, root, _ in pending:
            root_l, root_h = self.resolve_path_keys(root)
            if _keys_overlap(logical_key, root_l) or _keys_overlap(host_key, root_h):
                return True
        return False

    def assert_not_running_root_change_locked(
        self,
        task_id: str,
        *,
        target_changed: bool,
        priv_changed: bool,
        extra_scope_changed: bool,
    ) -> None:
        """Caller MUST hold self._service._lock."""
        if not (target_changed or priv_changed or extra_scope_changed):
            return
        with self._service._queue_cond:
            is_running = (
                self._service._active_job is not None
                and str(self._service._active_job.get("taskId") or "") == task_id
            )
        if is_running:
            raise MiCloudError(
                "TASK_RUNNING",
                "任务正在运行，请先停止后再修改目标目录、私密目录或备份范围",
                409,
            )

    def find_cross_type_dir_conflict_locked(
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
        cand_keys = [self.resolve_path_keys(p) for p in cand_roots]
        for other_id, other in self._service._tasks.items():
            if task_id and other_id == task_id:
                continue
            for other_root in _task_root_paths(other):
                ol, oh = self.resolve_path_keys(other_root)
                for cl, ch in cand_keys:
                    if _keys_overlap(cl, ol) or _keys_overlap(ch, oh):
                        return other
        with self._service._queue_cond:
            active_job = self._service._active_job
            active_tid = str(active_job.get("taskId") or "") if active_job is not None else ""
            active_roots = tuple(active_job.get("activeRoots") or ()) if active_job is not None else ()
            active_name = str(active_job.get("taskName") or active_tid) if active_job is not None else ""
            active_type = str(active_job.get("taskType") or "gallery") if active_job is not None else "gallery"
        if active_job is not None and (not task_id or active_tid != task_id):
            for other_root in active_roots:
                ol, oh = self.resolve_path_keys(other_root)
                for cl, ch in cand_keys:
                    if _keys_overlap(cl, ol) or _keys_overlap(ch, oh):
                        return {"id": active_tid, "name": active_name, "taskType": active_type}
        return None

    def assert_no_cross_type_dir_conflict_locked(
        self,
        *,
        task_id: str,
        task_type: str,
        target_dir: str,
        private_eff: str,
    ) -> None:
        conflict = self.find_cross_type_dir_conflict_locked(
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

    def compute_task_block_locked(self, task_id: str) -> tuple[str, str]:
        """Derive live blocking state for legacy overlapping configs. Caller MUST hold self._service._lock."""
        task = self._service._tasks.get(task_id)
        if not task:
            return "", ""
        if task.get("rebuildReviewRequired"):
            return "REBUILD_REVIEW_REQUIRED", "这是旧版离线样板留下的任务，不能启动或编辑。请保留本地文件并重新创建任务。"
        priv_eff = (
            str(task.get("privateEffectivePath") or "")
            if (task.get("includePrivateAlbum") or task.get("includePrivateNotes"))
            else ""
        )
        conflict = self.find_cross_type_dir_conflict_locked(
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

    def clear_resolved_block_alerts(self) -> None:
        cleared: list[str] = []
        catchup: list[str] = []
        with self._service._lock:
            for tid in list(self._service._blocked_alert_state.keys()):
                task = self._service._tasks.get(tid)
                if not task:
                    self._service._blocked_alert_state.pop(tid, None)
                    self._service._blocked_realtime_tasks.discard(tid)
                    cleared.append(tid)
                    continue
                meta = self._service._accounts_meta.get(str(task.get("accountId") or ""))
                if (
                    not meta
                    or str(meta.get("status") or "ok") == "auth_expired"
                    or not bool(task.get("enabled", True))
                    or not bool(task.get("realtimeEnabled", False))
                    or bool(task.get("rebuildPending", False))
                ):
                    self._service._blocked_realtime_tasks.discard(tid)
                bcode, _ = self.compute_task_block_locked(tid)
                if not bcode:
                    self._service._blocked_alert_state.pop(tid, None)
                    cleared.append(tid)
                    if tid in self._service._blocked_realtime_tasks:
                        self._service._blocked_realtime_tasks.discard(tid)
                        catchup.append(tid)
        for tid in cleared:
            self._service._notify_remove(tid, "sync")
        # A received push that could not enqueue because of directory conflict
        # is still actionable after the user resolves it. Coalesce all such
        # events into one ordinary realtime run; use existing queue deduplication.
        for tid in catchup:
            self._service._enqueue_realtime_task(tid)

    def record_auto_trigger_block(self, task_id: str, trigger_type: str, exc: MiCloudError) -> None:
        """Record a deduplicated run/notification when schedule/realtime trigger is blocked."""
        sig = f"{exc.code}:{exc.message}"
        with self._service._lock:
            task = self._service._tasks.get(task_id)
            if self._service._stop_event.is_set() or not task:
                return
            account_id = str(task.get("accountId") or "")
            task_name = str(task.get("name") or "")
            task_type = str(task.get("taskType") or "gallery")
            if account_id not in self._service._accounts_meta:
                return
            if trigger_type == "realtime" and exc.code == "TASK_DIR_CONFLICT":
                self._service._blocked_realtime_tasks.add(task_id)
            if self._service._blocked_alert_state.get(task_id) == sig:
                return
            self._service._blocked_alert_state[task_id] = sig
            try:
                ledger = self._service._get_ledger(account_id)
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
        self._service._notify_terminal(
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

    def validate_intra_task_private_root(
        self,
        *,
        task_type: str,
        target_dir: str,
        private_effective_path: str,
    ) -> None:
        if not private_effective_path:
            return
        priv_l, priv_h = self.resolve_path_keys(private_effective_path)
        tgt_l, tgt_h = self.resolve_path_keys(target_dir)
        same_or_ancestor = (
            not self.logical_paths_differ(private_effective_path, target_dir)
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
                rl, rh = self.resolve_path_keys(f"{target_dir.rstrip('/')}/{reserved}")
                if _keys_overlap(priv_l, rl) or _keys_overlap(priv_h, rh):
                    raise MiCloudError(
                        "PRIVATE_DIR_CONFLICT",
                        f"私密笔记目录不能与主目录内的保留目录（{reserved}）重叠，请更换目录位置或名称",
                        400,
                    )

    def active_job_dirs_locked(self) -> tuple[str, ...]:
        """Return immutable logical roots of the active job. Caller MUST hold self._service._lock and self._service._queue_cond."""
        if self._service._active_job is None:
            return ()
        snap_roots = self._service._active_job.get("activeRoots")
        if snap_roots:
            return tuple(str(p) for p in snap_roots if str(p).strip())
        active_task = self._service._tasks.get(str(self._service._active_job.get("taskId") or ""))
        if not active_task:
            return ()
        return tuple(_task_root_paths(active_task))

    def safe_purge_task_staging(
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
            if not logical or (task is not None and self.staging_cleanup_touches_pending_root(task, logical)):
                continue
            try:
                _, host_dir = self._service.sandbox.normalize_logical_and_host_path(logical)
                purge_staging_parts(
                    host_dir,
                    item_ids=(failed_ids if is_shared else None),
                    include_active_tmp=(not is_shared),
                )
            except (SecurityBoundaryError, OSError):
                continue

    def safe_cleanup_stale_staging(
        self, target_dir: str, private_eff: str, *, task: dict[str, Any] | None = None
    ) -> None:
        for logical in (target_dir, private_eff):
            if not logical or (task is not None and self.staging_cleanup_touches_pending_root(task, logical)):
                continue
            try:
                _, host_dir = self._service.sandbox.normalize_logical_and_host_path(logical)
                cleanup_stale_staging_dirs(host_dir)
            except (SecurityBoundaryError, OSError):
                continue

    def delete_task(self, task_id: str, *, wait_timeout: float = 15.0) -> dict[str, Any]:
        with self._service._lock:
            if task_id not in self._service._tasks:
                raise MiCloudError("TASK_NOT_FOUND", "备份任务不存在", 404)
        self._service.stop_task(task_id)
        if not self._service._wait_task_idle(task_id, timeout=wait_timeout):
            raise MiCloudError("TASK_STOPPING", "任务正在停止中，请稍后重试", 409)
        target_dir = ""
        private_eff = ""
        failed_ids: set[str] = set()
        shared_normal = False
        shared_private = False
        with self._service._lock:
            with self._service._queue_cond:
                if self._service._active_job is not None and self._service._active_job["taskId"] == task_id:
                    raise MiCloudError("TASK_STOPPING", "任务正在停止中，请稍后重试", 409)
                self._service._pending_realtime_tasks.discard(task_id)
                self._service._queue = collections.deque(j for j in self._service._queue if j["taskId"] != task_id)
                task = self._service._tasks.get(task_id)
                active_dirs = self.active_job_dirs_locked()
            if task is None:
                raise MiCloudError("TASK_NOT_FOUND", "备份任务不存在", 404)
            target_dir = str(task.get("targetDir") or "")
            private_eff = (
                str(task.get("privateEffectivePath") or "")
                if (task.get("includePrivateAlbum") or task.get("includePrivateNotes"))
                else ""
            )
            other_dirs: list[str] = []
            for other_id, other in self._service._tasks.items():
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
                self._service._tasks.pop(task_id)
                self._service._save_config_locked()
                config_saved = True

            try:
                if account_id in self._service._accounts_meta:
                    ledger = self._service._get_ledger(account_id)
                    failed_ids = ledger.list_failed_item_ids(task_id)
                    # Only an exclusively owned, normalized saved task can
                    # leave trusted origin evidence. Legacy overlapping tasks
                    # still remain deletable without turning mixed data into
                    # proof of ownership.
                    scope = None
                    if self.find_cross_type_dir_conflict_locked(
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
                self._service._tasks[task_id] = task
                if config_saved:
                    try:
                        self._service._save_config_locked()
                    except Exception as restore_exc:
                        self._service._log(logging.ERROR, "task_delete_config_rollback_failed", task_id=task_id,
                                  exc_type=type(restore_exc).__name__)
                        raise MiCloudError(
                            "TASK_DELETE_ROLLBACK_FAILED", "任务删除失败且无法恢复任务配置，请先检查存储状态", 500,
                        ) from restore_exc
                raise MiCloudError(
                    "TASK_DELETE_SAVE_FAILED", "无法保存任务删除及重建证据，任务未删除，请检查存储状态后重试", 500,
                ) from exc
        self.safe_purge_task_staging(
            purge_target,
            purge_private,
            failed_ids=failed_ids,
            shared_normal=shared_normal,
            shared_private=shared_private,
            task=task,
        )
        self._service._remove_task_notifications(task_id)
        self.clear_resolved_block_alerts()
        self._service._reconcile_realtime()
        return {"deleted": True}

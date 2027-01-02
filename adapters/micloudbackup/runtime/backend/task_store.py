"""Task CRUD, validation, and persistence collaborator for MiCloudBackup."""

from __future__ import annotations

import collections
import logging
import uuid
from typing import Any


from auth import MiCloudError
from drive import DRIVE_SYNC_CURSOR_KEY
from gallery import PRIVATE_ALBUM_ID
from ledger import rebuild_scope
from mipush import TASK_TYPE_WATERMARKS
from notes import PRIVATE_NOTE_FOLDER_ID
from paths import (
    VALID_DIR_PRESETS,
    VALID_DRIVE_SCOPES,
    VALID_DRIVE_SYNC_MODES,
    VALID_RECORDER_CATEGORIES,
    VALID_RECORDER_DIR_PRESETS,
    validate_private_album_target,
)
from task_rules import (
    VALID_MEDIA_FILTERS,
    VALID_SCHEDULES,
    VALID_TASK_TYPES,
    TaskPathGuard,
    _HHMM_RE,
    _SAFE_ID_RE,
    _gallery_personal_scope_ids,
    _media_filter_expands,
    _now_ts,
    _parse_strict_bool,
    _paths_overlap,
    _task_limit,
)


class TaskStore(TaskPathGuard):
    """Collaborator owning task CRUD, validation, and persistence."""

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

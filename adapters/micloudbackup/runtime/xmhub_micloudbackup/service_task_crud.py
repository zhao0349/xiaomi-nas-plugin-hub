"""Task creation, update, root validation, and rebuild start methods."""

from __future__ import annotations



import logging
import os
import stat
import uuid
from pathlib import Path
from typing import Any

from hub.security import SecurityBoundaryError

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
    DRIVE_SYNC_CURSOR_KEY,
    resolve_drive_tree_rel_path,
)
from xmhub_micloudbackup.gallery import (
    PRIVATE_ALBUM_ID,
)
from xmhub_micloudbackup.ledger import rebuild_scope
from xmhub_micloudbackup.notes import (
    PRIVATE_NOTE_FOLDER_ID,
)
from xmhub_micloudbackup.paths import (
    VALID_DIR_PRESETS,
    VALID_DRIVE_SCOPES,
    VALID_DRIVE_SYNC_MODES,
    VALID_RECORDER_CATEGORIES,
    VALID_RECORDER_DIR_PRESETS,
    drive_smb_name_key,
    validate_private_album_target,
)




from xmhub_micloudbackup.service_helpers import (
    VALID_MEDIA_FILTERS,
    VALID_SCHEDULES,
    VALID_TASK_TYPES,
    _HHMM_RE,
    _SAFE_ID_RE,
    _failed_item_in_scope,
    _gallery_personal_scope_ids,
    _is_preserved_rebuild_failure_row,
    _media_filter_expands,
    _now_ts,
    _parse_strict_bool,
    _samefile_if_present,
    _smb_path_segments_key,
    _task_limit,
)


class ServiceTaskCrudMixin:
    """Task creation, update, root validation, and rebuild start methods."""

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

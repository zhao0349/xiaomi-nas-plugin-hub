"""Gallery and recorder item processing and sync execution for MiCloudBackup."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from audio_meta import render_recorder_sidecar
from auth import MiCloudClient
from gallery import (
    PRIVATE_ALBUM_ID,
    TaskCancelledError,
    download_and_decrypt_item,
    item_matches_media_filter as _item_matches_media_filter,
    iter_all_items_batches,
    iter_shared_album_items,
    purge_staging_parts,
    safe_date_taken_ms as _safe_date_taken_ms,
)
from ledger import AccountLedger
from paths import (
    VALID_RECORDER_CATEGORIES,
    compute_recorder_rel_path,
    compute_target_rel_path,
    sanitize_album_dir_name,
    sanitize_media_filename,
    validate_private_album_target,
)
from rebuild import valid_sha1
from recorder import (
    download_and_decrypt_recording,
    list_recordings_ex,
)
from sync_common import (
    _compute_progress_percent,
    format_run_summary,
    make_item_progress_emitter,
    run_item_with_retry,
)
from task_rules import (
    _failed_item_in_scope,
    _gallery_personal_scope_ids,
    _is_preserved_rebuild_failure_row,
    _parse_failed_item_json,
)
from xmp import render_xmp_sidecar


class SyncMediaMixin:
    """Gallery and recorder sync methods mixed into SyncRunner."""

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


    def execute_recorder_job(
        self,
        *,
        task: dict[str, Any],
        task_id: str,
        account_id: str,
        mode: str,
        extra_data: dict[str, Any],
        client: MiCloudClient,
        ledger: AccountLedger,
        cancel_event: threading.Event,
        stats: dict[str, int],
    ) -> tuple[str, str]:
        status = "succeeded"
        message = ""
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
        return status, message

    def execute_gallery_job(
        self,
        *,
        task: dict[str, Any],
        task_id: str,
        account_id: str,
        mode: str,
        extra_data: dict[str, Any],
        client: MiCloudClient,
        ledger: AccountLedger,
        cancel_event: threading.Event,
        stats: dict[str, int],
    ) -> tuple[str, str]:
        status = "succeeded"
        message = ""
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
        return status, message

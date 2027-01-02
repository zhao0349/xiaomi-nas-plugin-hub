"""Top-level job orchestration for MiCloudBackupService."""

from __future__ import annotations



import copy
import logging
import sqlite3
import threading
import uuid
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

from xmhub_micloudbackup.rebuild import RebuildError
from xmhub_micloudbackup.rebuild_provider import RebuildUserError

from xmhub_micloudbackup.auth import (
    MiCloudError,
)
from shared.plugin_families.xiaomi_account.e2ee import E2eeError
from xmhub_micloudbackup.gallery import (
    item_matches_media_filter as _item_matches_media_filter,
    PRIVATE_ALBUM_ID,
    TaskCancelledError,
    iter_all_items_batches,
    iter_shared_album_items,
)
from xmhub_micloudbackup.paths import (
    VALID_RECORDER_CATEGORIES,
)






import sys


from xmhub_micloudbackup.service_helpers import (
    STRUCTURED_TASK_TYPES,
    _compute_progress_percent,
    _failed_item_in_scope,
    _gallery_personal_scope_ids,
    _is_preserved_rebuild_failure_row,
    _now_ts,
    _parse_failed_item_json,
)


def _svc() -> Any:
    return sys.modules["xmhub_micloudbackup.service"]


class ServiceJobMixin:
    """Top-level job orchestration for MiCloudBackupService."""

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
                        all_recordings, list_truncated = _svc().list_recordings_ex(client, cancel_event=cancel_event)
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
                    status, message = self._execute_drive_job(
                        task=task,
                        task_id=task_id,
                        account_id=account_id,
                        mode=mode,
                        extra_data=extra_data,
                        client=client,
                        ledger=ledger,
                        cancel_event=cancel_event,
                        stats=stats,
                    )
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

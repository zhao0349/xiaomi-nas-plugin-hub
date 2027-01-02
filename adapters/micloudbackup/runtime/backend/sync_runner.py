"""Top-level job orchestration for MiCloudBackup sync, verify, repair, and rebuild."""

from __future__ import annotations

import copy
import logging
import sqlite3
import threading
import uuid
from typing import Any

from hub.security import SecurityBoundaryError
from hub.services.xiaomi_e2ee import E2eeError

from auth import MiCloudError
from gallery import TaskCancelledError
from rebuild import RebuildError
from rebuild_provider import RebuildUserError
from sync_common import (
    SyncCommonMixin,
)
from sync_drive import SyncDriveMixin
from sync_media import SyncMediaMixin
from sync_notes import SyncNotesMixin
from sync_structured import SyncStructuredMixin
from task_rules import (
    STRUCTURED_TASK_TYPES,
    _now_ts,
)


class SyncRunner(
    SyncCommonMixin,
    SyncMediaMixin,
    SyncDriveMixin,
    SyncNotesMixin,
    SyncStructuredMixin,
):
    """Collaborator owning job orchestration and delegating per-domain sync pipelines."""

    def __init__(self, service: Any) -> None:
        self._service = service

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
                    status, message = self.execute_recorder_job(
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
                elif task_type == "drive":
                    status, message = self.execute_drive_job(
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
                    status, message = self.execute_gallery_job(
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

"""Core MiCloudBackupService orchestrator composing domain mixins."""

from __future__ import annotations



import collections
import copy
import logging
import os
import re
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from hub.security import DataPoolSandbox, atomic_write_private_json

try:
    from hub import log_utils as _mcb_log_utils
except ImportError:  # pragma: no cover - isolated tests
    _mcb_log_utils = None  # type: ignore[assignment]

try:
    from hub.notification_reporter import HubNotificationReporter as _HubNotificationReporter
except ImportError:  # pragma: no cover - isolated tests
    _HubNotificationReporter = None  # type: ignore[assignment]

from xmhub_micloudbackup.rebuild_provider import TaskRebuildProvider
from xmhub_micloudbackup.rebuild_media import build_source as media_rebuild_source
from xmhub_micloudbackup.rebuild_drive import build_source as drive_rebuild_source
from xmhub_micloudbackup.rebuild_structured import build_source as structured_rebuild_source

from xmhub_micloudbackup.auth import (
    MiCloudClient,
    MiCloudError,
    PasswordLoginManager,
    QrLoginManager,
    mask_user_id,
)
from xmhub_micloudbackup.calllog import list_calllogs
from xmhub_micloudbackup.drive import (  # noqa: F401
    DRIVE_SYNC_CURSOR_KEY,
    archive_drive_file_to_history,
)
from xmhub_micloudbackup.gallery import (  # noqa: F401
    PRIVATE_ALBUM_ID,
    TaskCancelledError,
    download_and_decrypt_item,
)
from xmhub_micloudbackup.ledger import AccountLedger
from xmhub_micloudbackup.mipush import (
    DEFAULT_DEBOUNCE_SEC,
    TASK_TYPE_WATERMARKS,
    RealtimePushManager,
)
from xmhub_micloudbackup.notes import (  # noqa: F401
    PRIVATE_NOTE_FOLDER_ID,
    fetch_note_detail,
    list_notes_and_folders,
    list_private_notes,
    list_todos,
)
from xmhub_micloudbackup.paths import (
    VALID_RECORDER_CATEGORIES,
)
from xmhub_micloudbackup.recorder import (
    download_and_decrypt_recording,
    list_recordings_ex,
)
from xmhub_micloudbackup.sms import (  # noqa: F401
    list_locked_sms,
    list_sms_threads,
    list_thread_messages,
    sms_thread_fingerprint,
)




from xmhub_micloudbackup.service_helpers import (  # noqa: F401
    ALLOWED_RUN_HISTORY_LIMITS,
    DEFAULT_RUN_HISTORY_LIMIT,
    MAX_ITEM_ATTEMPTS,
    VALID_TASK_TYPES,
    _DrivePathClaims,
    _SAFE_ID_RE,
    _drive_segment_map,
    _paths_overlap,
    _safe_load_json,
    _samefile_if_present,
)

from xmhub_micloudbackup.service_accounts import ServiceAccountsMixin
from xmhub_micloudbackup.service_comms_sync import ServiceCommsSyncMixin
from xmhub_micloudbackup.service_drive_job import ServiceDriveJobMixin
from xmhub_micloudbackup.service_drive_sync import ServiceDriveSyncMixin
from xmhub_micloudbackup.service_job import ServiceJobMixin
from xmhub_micloudbackup.service_lifecycle import ServiceLifecycleMixin
from xmhub_micloudbackup.service_media_sync import ServiceMediaSyncMixin
from xmhub_micloudbackup.service_notes_sync import ServiceNotesSyncMixin
from xmhub_micloudbackup.service_repair import ServiceRepairMixin
from xmhub_micloudbackup.service_task_crud import ServiceTaskCrudMixin
from xmhub_micloudbackup.service_task_ops import ServiceTaskOpsMixin
from xmhub_micloudbackup.service_verify import ServiceVerifyMixin

# Re-export test-patched helpers on the service module namespace.
_PATCHABLE_EXPORTS = (
    archive_drive_file_to_history,
    download_and_decrypt_item,
    download_and_decrypt_recording,
    fetch_note_detail,
    list_calllogs,
    list_notes_and_folders,
    list_private_notes,
    list_recordings_ex,
    list_sms_threads,
    list_thread_messages,
    list_todos,
)


class MiCloudBackupService(
    ServiceAccountsMixin,
    ServiceTaskCrudMixin,
    ServiceTaskOpsMixin,
    ServiceMediaSyncMixin,
    ServiceDriveJobMixin,
    ServiceDriveSyncMixin,
    ServiceNotesSyncMixin,
    ServiceCommsSyncMixin,
    ServiceVerifyMixin,
    ServiceRepairMixin,
    ServiceJobMixin,
    ServiceLifecycleMixin,
):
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

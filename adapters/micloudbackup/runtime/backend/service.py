"""Stateful orchestration facade for Xiaomi Cloud Backup (`micloudbackup`).

Wires account auth, E2EE key isolation, global single-task FIFO queue, realtime
push scheduling, and delegates task storage, sync execution, and repair/verify
workflows to focused domain collaborators (`task_store`, `sync_runner`,
`repair_verify`).
"""

from __future__ import annotations

import collections
import copy
import json
import logging
import os
import re
import sqlite3
import stat
import threading
import time
import uuid
from collections.abc import Callable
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
from calllog import list_calllogs
from drive import (
    DRIVE_SYNC_CURSOR_KEY,
    archive_drive_file_to_history,
    list_drive_root_summary,
)
from hub.services.xiaomi_e2ee import E2eeClient, E2eeError
from gallery import (
    PRIVATE_ALBUM_ID,
    TaskCancelledError,
    download_and_decrypt_item,
    fetch_profile_and_quota,
    list_albums,
)
from ledger import AccountLedger
from mipush import (
    DEFAULT_DEBOUNCE_SEC,
    NOTE_WATERMARK_NAME,
    TASK_TYPE_WATERMARKS,
    TODO_WATERMARK_NAME,
    WATERMARK_TO_TASK_TYPES,
    RealtimePushManager,
)
from notes import (
    PRIVATE_NOTE_FOLDER_ID,
    fetch_note_detail,
    list_notes_and_folders,
    list_private_notes,
    list_todos,
    summarize_notes,
)
from rebuild_drive import build_source as drive_rebuild_source
from rebuild_media import build_source as media_rebuild_source
from rebuild_provider import RebuildUserError, TaskRebuildProvider, prepare_conflict_actions
from rebuild_structured import build_source as structured_rebuild_source
from recorder import (
    download_and_decrypt_recording,
    list_recordings_ex,
    summarize_recordings,
)
from repair_verify import (
    MAX_REPAIR_ACTIONS,
    MAX_VERIFY_CLOUD_PROBES,
    MAX_VERIFY_REPORT_ITEMS,
    SUSPECTED_CORRUPT_MIN_EXPECTED_BYTES,
    SUSPECTED_CORRUPT_RATIO,
    VALID_REPAIR_ACTIONS,
    VALID_VERIFY_MODES,
    RepairVerifyRunner,
    _recompute_verify_counts,
)
from sms import (
    list_locked_sms,
    list_sms_threads,
    list_thread_messages,
    sms_thread_fingerprint,
)
from sync_common import (
    MAX_ITEM_ATTEMPTS,
    _DrivePathClaims,
    _compute_progress_percent,
    _drive_segment_map,
    _has_legacy_shared_paths,
)
from sync_runner import SyncRunner
from task_rules import (
    SCHEDULE_SECONDS,
    STRUCTURED_TASK_TYPES,
    VALID_MEDIA_FILTERS,
    VALID_SCHEDULES,
    VALID_TASK_TYPES,
    _HHMM_RE,
    _SAFE_ID_RE,
    _drive_top_folder_in_scope,
    _failed_item_in_scope,
    _gallery_personal_scope_ids,
    _is_preserved_rebuild_failure_row,
    _now_ts,
    _parse_failed_item_json,
    _paths_overlap,
    _samefile_if_present,
    _task_root_paths,
)
from task_store import TaskStore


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
        self._task_store = TaskStore(self)
        self._sync_runner = SyncRunner(self)
        self._repair_verify = RepairVerifyRunner(self)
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
        return {
            "taskId": task_id,
            "items": items,
            "conflictCount": conflict_count,
            "ordinaryCount": max(0, total - conflict_count),
            "offset": offset,
            "nextOffset": next_offset if items and next_offset < total else None,
        }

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
                active_dirs = self._task_store.active_job_dirs_locked()
        purge_target = "" if (target_dir and any(_paths_overlap(target_dir, ad) for ad in active_dirs)) else target_dir
        purge_private = "" if (private_eff and any(_paths_overlap(private_eff, ad) for ad in active_dirs)) else private_eff
        ledger = self._get_ledger(account_id)
        failed_ids = ledger.list_failed_item_ids(task_id, include_conflicts=False)
        removed = ledger.clear_failed_items(task_id)
        if failed_ids and (purge_target or purge_private):
            self._task_store.safe_purge_task_staging(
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
        selected: dict[str, str] = {}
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
            return self.enqueue_task(
                task_id,
                mode="resolve_conflicts",
                trigger_type="resolve_conflicts",
                extra={"actions": [{"itemId": iid, "action": action} for iid, action in selected.items()]},
            )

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
                self._task_store.assert_no_cross_type_dir_conflict_locked(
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

    @staticmethod
    def _op(name: str, default: Any) -> Any:
        """Resolve patchable module-level operation hook for tests without circular imports."""
        return globals().get(name, default)

    # ------------------------------------------------------------------
    # Collaborator Delegations (TaskStore / SyncRunner / RepairVerifyRunner)
    # ------------------------------------------------------------------

    def _public_task_view(
        self,
        task_id: str,
        *,
        queue_snapshot: tuple[str | None, dict[str, Any] | None, list[str]] | None = None,
    ) -> dict[str, Any]:
        return self._task_store.public_task_view(task_id, queue_snapshot=queue_snapshot)

    def save_task(self, payload: dict[str, Any], *, _start_rebuild: bool = False) -> dict[str, Any]:
        return self._task_store.save_task(payload, _start_rebuild=_start_rebuild)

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

    def delete_task(self, task_id: str, *, wait_timeout: float = 15.0) -> dict[str, Any]:
        return self._task_store.delete_task(task_id, wait_timeout=wait_timeout)

    def _prepare_pending_root_for_write(
        self, task: dict[str, Any], logical_path: str, *, consume: bool = True
    ) -> None:
        self._task_store.prepare_pending_root_for_write(task, logical_path, consume=consume)

    def _resolve_path_keys(self, logical_path: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
        return self._task_store.resolve_path_keys(logical_path)

    def _assert_no_cross_type_dir_conflict_locked(self, **kwargs: Any) -> None:
        self._task_store.assert_no_cross_type_dir_conflict_locked(**kwargs)

    def _assert_rebuild_root_readable(self, logical_path: str, label: str) -> None:
        self._task_store.assert_rebuild_root_readable(logical_path, label)

    def _prune_out_of_scope_failed_items_locked(self, task: dict[str, Any]) -> int:
        return self._task_store.prune_out_of_scope_failed_items_locked(task)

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
        self._task_store.persist_task_locked(
            task_id,
            next_task,
            reset_target=reset_target,
            reset_private=reset_private,
            reset_cursors=reset_cursors,
            start_rebuild=start_rebuild,
        )

    def _make_rebuild_ownership_checker(self, task: dict[str, Any], cancel_event: threading.Event):
        return self._sync_runner.make_rebuild_ownership_checker(task, cancel_event)

    @staticmethod
    def _release_if_renamed_keep_local(*args: Any, **kwargs: Any) -> dict[str, str] | None:
        return SyncRunner.release_if_renamed_keep_local(*args, **kwargs)

    def _reclassify_incomplete_rebuild_items(self, *args: Any, **kwargs: Any) -> set[str]:
        return self._sync_runner.reclassify_incomplete_rebuild_items(*args, **kwargs)

    def _resolve_synced_item_paths(self, task: dict[str, Any], row: dict[str, Any]) -> tuple[str, Path]:
        return self._sync_runner.resolve_synced_item_paths(task, row)

    def _clear_resolved_block_alerts(self) -> None:
        self._task_store.clear_resolved_block_alerts()

    def _record_auto_trigger_block(self, task_id: str, trigger_type: str, exc: MiCloudError) -> None:
        self._task_store.record_auto_trigger_block(task_id, trigger_type, exc)

    def _update_progress(self, **fields: Any) -> None:
        self._sync_runner.update_progress(**fields)

    def _process_single_item(self, *args: Any, **kwargs: Any) -> None:
        self._sync_runner.process_single_item(*args, **kwargs)

    def _process_single_recording(self, *args: Any, **kwargs: Any) -> None:
        self._sync_runner.process_single_recording(*args, **kwargs)

    def _process_single_drive_file(self, *args: Any, **kwargs: Any) -> None:
        self._sync_runner.process_single_drive_file(*args, **kwargs)

    def _inspect_existing_structured_file(self, *args: Any, **kwargs: Any) -> Any:
        return self._sync_runner.inspect_existing_structured_file(*args, **kwargs)

    def _write_versioned_structured_file(self, *args: Any, **kwargs: Any) -> Any:
        return self._sync_runner.write_versioned_structured_file(*args, **kwargs)

    def _execute_note_sync(self, *args: Any, **kwargs: Any) -> tuple[str, str]:
        return self._sync_runner.execute_note_sync(*args, **kwargs)

    def _execute_contact_sync(self, *args: Any, **kwargs: Any) -> tuple[str, str]:
        return self._sync_runner.execute_contact_sync(*args, **kwargs)

    def _execute_sms_sync(self, *args: Any, **kwargs: Any) -> tuple[str, str]:
        return self._sync_runner.execute_sms_sync(*args, **kwargs)

    def _execute_calllog_sync(self, *args: Any, **kwargs: Any) -> tuple[str, str]:
        return self._sync_runner.execute_calllog_sync(*args, **kwargs)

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
        return self._sync_runner.execute_job(
            task_id,
            mode,
            trigger_type,
            cancel_event,
            extra=extra,
            task_snapshot=task_snapshot,
        )

    def _run_verify_body(self, *args: Any, **kwargs: Any) -> tuple[str, str]:
        return self._repair_verify.run_verify_body(*args, **kwargs)

    def _run_repair_body(self, *args: Any, **kwargs: Any) -> tuple[str, str]:
        return self._repair_verify.run_repair_body(*args, **kwargs)

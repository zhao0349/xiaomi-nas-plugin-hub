"""Core CloudSyncBackend state persistence, lifecycle, status, and worker loops."""

from __future__ import annotations

import copy
import collections
import contextlib
import re
import urllib.parse
import hashlib
import logging
import os
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from .filters import (
    _default_task_filters,
    _normalize_task_filters,
)
from .gateway import RealHttpCloudProviderGateway
from .io_guard import TransferIoGuard
from .private_io import (
    _read_bounded_private_json,
    _write_bounded_private_json,
)
from .security_bridge import (
    MAX_BACKEND_STATE_JSON_BYTES,
    SAFE_ACCOUNT_ID_RE,
    SCHEDULE_INTERVAL_SECONDS,
    VALID_CONFLICT_POLICIES,
    VALID_PROVIDERS,
    _cs_log,
    create_data_pool_sandbox,
    ensure_private_dir,
    security_error_cls,
)
from .transfer_fs import CloudProviderGateway


class _CloudSyncBackendCore:
    """Account-isolated, checkpoint-safe cloud sync backend for 115sync or aliyundrivesync."""

    PROGRESS_FLUSH_BYTES = 16 * 1024 * 1024
    PROGRESS_FLUSH_SEC = 5.0

    def __init__(
        self,
        *,
        provider_id: str,
        state_dir: Path,
        pool_mount: Path,
        owner_id: str = "u10001",
        gateway: CloudProviderGateway | None = None,
        wall_clock: Callable[[], float] = time.time,
        artifact_remover: Callable[[Path], None] | None = None,
        checkpoint_saver_hook: Callable[[str], None] | None = None,
        start_workers: bool = True,
        scheduler_poll_sec: float = 1.0,
        worker_quiesce_timeout_sec: float = 5.0,
        require_pool_ready: bool = True,
        require_pool_mount: bool = False,
        mount_checker: Callable[[Path], bool] = os.path.ismount,
        free_space_reader: Callable[[Path], tuple[int, int] | None] | None = None,
        min_free_reserve_bytes: int | None = None,
    ) -> None:
        if provider_id not in VALID_PROVIDERS:
            raise ValueError(f"Unsupported cloud sync provider: {provider_id!r}")
        self.provider_id = provider_id
        self.state_dir = ensure_private_dir(state_dir, mode=0o700)
        self.state_file = self.state_dir / "cloudsync-state.json"
        self.sandbox = create_data_pool_sandbox(
            pool_mount=pool_mount,
            owner_id=owner_id,
            require_ready=require_pool_ready,
            require_mount=require_pool_mount,
            mount_checker=mount_checker,
            free_space_reader=free_space_reader,
            min_free_reserve_bytes=min_free_reserve_bytes,
        )
        self.gateway: CloudProviderGateway = gateway or RealHttpCloudProviderGateway()
        self.wall_clock = wall_clock
        self._has_custom_artifact_remover = artifact_remover is not None
        self._artifact_remover = artifact_remover or (lambda p: p.unlink(missing_ok=True))
        self._checkpoint_saver_hook = checkpoint_saver_hook
        self._lock = threading.RLock()
        self._lifecycle_lock = threading.RLock()
        self._app_verify_seq = 0
        self._qr_poll_locks: dict[str, threading.Lock] = {}
        self._job_cond = threading.Condition(self._lock)
        self._active_io_handles: dict[str, int] = {}
        self._active_task_io_handles: dict[tuple[str, str], int] = {}
        self._worker_quiesce_timeout_sec = max(0.2, float(worker_quiesce_timeout_sec))
        self._progress_flush_meta: dict[str, tuple[int, float, int]] = {}
        self._pending_history: dict[tuple[str, str], collections.deque[dict[str, Any]]] = {}
        self._pending_history_counts: dict[tuple[str, str], int] = {}
        self._job_queue: list[tuple[int, str, str, int]] = []
        self._active_job: tuple[int, str, str, int] | None = None
        self._active_job_guard: TransferIoGuard | None = None
        self._active_job_guard_key: tuple[str, str] | None = None
        self._pausing_tasks: set[tuple[str, str]] = set()
        self._pausing_accounts: set[str] = set()
        self._confirmed_checkpoint_progress: dict[tuple[str, str], tuple[int, int, int]] = {}
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._scheduler_poll_sec = max(0.05, float(scheduler_poll_sec))
        self._worker_thread: threading.Thread | None = None
        self._scheduler_thread: threading.Thread | None = None
        self._state = self._load_and_sanitize_state()
        needs_persist = bool(self._state.pop("_needsSanitizePersist", False))
        pool_ready_init = self.sandbox.is_pool_ready()
        for acct_obj in (self._state.get("accounts") or {}).values():
            if isinstance(acct_obj, dict) and self._reclaim_deferred_partials_locked(
                acct_obj, pool_ready=pool_ready_init
            ):
                needs_persist = True
        if needs_persist:
            self._persist_locked()
        if start_workers:
            self.start_background_workers()

    def start_background_workers(self) -> None:
        with self._lock:
            self._stop_event.clear()
            if self._worker_thread is None or not self._worker_thread.is_alive():
                self._worker_thread = threading.Thread(
                    target=self._worker_loop,
                    name=f"{self.provider_id}-transfer-worker",
                    daemon=True,
                )
                self._worker_thread.start()
            if self._scheduler_thread is None or not self._scheduler_thread.is_alive():
                self._scheduler_thread = threading.Thread(
                    target=self._scheduler_loop,
                    name=f"{self.provider_id}-scheduler",
                    daemon=True,
                )
                self._scheduler_thread.start()

    def _flush_active_ledger_unlocked(
        self,
        *,
        account_id: str | None = None,
        task_id: str | None = None,
        allow_pausing: bool = False,
    ) -> bool:
        with self._lock:
            guard = self._active_job_guard
            key = self._active_job_guard_key
        if guard is None or key is None:
            return True
        if account_id is not None and key[0] != account_id:
            return True
        if task_id is not None and key[1] != task_id:
            return True
        try:
            ok = bool(guard.flush_active_ledger(allow_pausing=allow_pausing))
            return ok and not guard.has_pending_ledger_changes() and not guard.has_unflushed_ledger_failure()
        except Exception:
            return False

    def _resolve_confirmed_checkpoint_locked(
        self,
        account_id: str,
        task: dict[str, Any],
        prev_ckpt: dict[str, Any] | None,
    ) -> tuple[int, int]:
        task_id = str(task.get("id") or "")
        run_seq = int(task.get("runSeq", 0))
        conf = self._confirmed_checkpoint_progress.get((account_id, task_id))
        if conf is not None and conf[0] == run_seq:
            return conf[1], conf[2]
        if isinstance(prev_ckpt, dict):
            return int(prev_ckpt.get("offsetBytes", 0)), int(prev_ckpt.get("percent", 0))
        return 0, 0

    def _guard_unconfirmed_shutdown_checkpoint_locked(
        self,
        worker_epoch: int,
        account_id: str,
        task_id: str,
        run_seq: int,
        *,
        ledger_unflushed: bool,
    ) -> tuple[bool, bool]:
        cur_acct = self._state["accounts"].get(account_id)
        if not (
            isinstance(cur_acct, dict)
            and worker_epoch == int(self._state["sessionEpoch"])
            and self._state.get("activeAccountId") == account_id
            and not cur_acct.get("schedulerFrozen")
        ):
            return False, False
        cur_task = next((t for t in cur_acct.get("tasks", []) if t["id"] == task_id), None)
        if not (
            isinstance(cur_task, dict)
            and int(cur_task.get("runSeq", 0)) == run_seq
            and cur_task.get("status") in ("transferring", "confirming")
            and not cur_task.get("serverConfirmedCompleted")
        ):
            return False, False
        rolled_back = False
        if ledger_unflushed:
            ckpts = cur_acct.get("checkpoints")
            prev_ckpt = ckpts.get(task_id) if isinstance(ckpts, dict) else None
            cur_offset, cur_pct = self._resolve_confirmed_checkpoint_locked(
                account_id,
                cur_task,
                prev_ckpt if isinstance(prev_ckpt, dict) else None,
            )
            if (
                int(cur_task.get("checkpointOffsetBytes", 0)) != cur_offset
                or int(cur_task.get("percent", 0)) != cur_pct
            ):
                cur_task["checkpointOffsetBytes"] = cur_offset
                cur_task["percent"] = cur_pct
                rolled_back = True
        return True, rolled_back

    @contextlib.contextmanager
    def _pause_active_account_and_flush_under_lifecycle_lock(self) -> Iterator[bool]:
        pausing_acct: str | None = None
        with self._lock:
            cand_active = self._state.get("activeAccountId")
            if isinstance(cand_active, str) and cand_active in self._state["accounts"]:
                pausing_acct = cand_active
                self._pausing_accounts.add(pausing_acct)
        try:
            flush_ok = True
            if pausing_acct is not None:
                flush_ok = self._flush_active_ledger_unlocked(
                    account_id=pausing_acct,
                    allow_pausing=True,
                )
            yield flush_ok
        finally:
            if pausing_acct is not None:
                with self._lock:
                    self._pausing_accounts.discard(pausing_acct)

    def close(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        with self._lock:
            self._job_cond.notify_all()
        flush_ok = self._flush_active_ledger_unlocked(allow_pausing=True)
        cur = threading.current_thread()
        for th in (self._worker_thread, self._scheduler_thread):
            if th is not None and th.is_alive() and th is not cur:
                th.join(timeout=2.0)

        # One final best-effort attempt for provider-rotated credentials and
        # confirmed checkpoint persistence (or rollback) if a worker did not
        # exit within join timeout.
        # If a lifecycle operation is already committing the state, let it finish.
        if self._lifecycle_lock.acquire(blocking=False):
            try:
                with self._lock:
                    self._flush_all_task_history_locked()
                    has_pending_token = any(
                        acct.get("tokenPersistPending") for acct in self._state["accounts"].values()
                    )
                    rolled_back = False
                    persist_confirmed_progress = False
                    active_job = getattr(self, "_active_job", None)
                    if isinstance(active_job, tuple) and len(active_job) == 4:
                        worker_epoch, account_id, task_id, run_seq = active_job
                        active_guard = getattr(self, "_active_job_guard", None)
                        active_guard_key = getattr(self, "_active_job_guard_key", None)
                        ledger_unflushed = not flush_ok
                        if active_guard is not None and active_guard_key == (account_id, task_id):
                            ledger_unflushed = (
                                ledger_unflushed
                                or active_guard.has_unflushed_ledger_failure()
                                or active_guard.has_pending_ledger_changes()
                            )
                        matched, rolled_back = self._guard_unconfirmed_shutdown_checkpoint_locked(
                            worker_epoch,
                            account_id,
                            task_id,
                            run_seq,
                            ledger_unflushed=ledger_unflushed,
                        )
                        if matched and not ledger_unflushed:
                            persist_confirmed_progress = True
                    if has_pending_token or rolled_back or persist_confirmed_progress:
                        try:
                            self._persist_locked()
                        except (OSError, security_error_cls()):
                            _cs_log(self.provider_id, logging.WARNING, "token_save_pending_at_shutdown")
            finally:
                self._lifecycle_lock.release()

    @staticmethod
    def _account_storage_slug(account_id: str) -> str:
        digest = hashlib.sha256(account_id.encode("utf-8")).hexdigest()[:24]
        prefix = re.sub(r"[^A-Za-z0-9_-]", "_", account_id)[:24]
        return f"{prefix}-{digest}"

    def _account_work_dir(self, account_id: str) -> Path:
        return ensure_private_dir(
            self.state_dir / "accounts" / self._account_storage_slug(account_id),
            mode=0o700,
        )

    def _load_and_sanitize_state(self) -> dict[str, Any]:
        default_state: dict[str, Any] = {
            "providerId": self.provider_id,
            "savedAppId": "",
            "activeAccountId": None,
            "sessionEpoch": 1,
            "pendingQr": None,
            "exceptionType": None,
            "accounts": {},
            "quarantinedRecords": [],
        }
        loaded = _read_bounded_private_json(
            self.state_file,
            default=None,
            max_bytes=MAX_BACKEND_STATE_JSON_BYTES,
        )
        if not isinstance(loaded, dict):
            return default_state

        merged = dict(default_state)
        merged["savedAppId"] = str(loaded.get("savedAppId") or "").strip()
        merged["sessionEpoch"] = max(1, int(loaded.get("sessionEpoch") or 1))
        merged["pendingQr"] = loaded.get("pendingQr") if isinstance(loaded.get("pendingQr"), dict) else None
        exc_type = loaded.get("exceptionType")
        merged["exceptionType"] = (
            exc_type if exc_type in ("app_id_invalid", "auth_expired", "network_unreachable") else None
        )

        # Quarantine any legacy/unattributed top-level tasks that lack a verified account namespace
        quarantined = list(loaded.get("quarantinedRecords") or [])
        legacy_tasks = loaded.get("tasks")
        if isinstance(legacy_tasks, list) and legacy_tasks:
            for item in legacy_tasks:
                quarantined.append({"quarantinedAt": int(self.wall_clock()), "record": item})
        merged["quarantinedRecords"] = quarantined

        raw_accounts = loaded.get("accounts")
        clean_accounts: dict[str, dict[str, Any]] = {}
        sanitized_inflight = False
        now_ts = int(self.wall_clock())
        if isinstance(raw_accounts, dict):
            for acct_id, acct_data in raw_accounts.items():
                if (
                    isinstance(acct_id, str)
                    and SAFE_ACCOUNT_ID_RE.fullmatch(acct_id)
                    and isinstance(acct_data, dict)
                    and acct_data.get("providerId") in (None, self.provider_id)
                ):
                    for t in acct_data.get("tasks") or []:
                        if not isinstance(t, dict):
                            continue
                        # Seamless migration for existing one-way tasks lacking new settings fields
                        if not isinstance(t.get("filters"), dict):
                            t["filters"] = _default_task_filters()
                        else:
                            try:
                                t["filters"] = _normalize_task_filters(t["filters"])
                            except security_error_cls():
                                t["filters"] = _default_task_filters()
                        if type(t.get("uploadLimitKbps")) is not int or t["uploadLimitKbps"] < 0:
                            t["uploadLimitKbps"] = 0
                        if type(t.get("downloadLimitKbps")) is not int or t["downloadLimitKbps"] < 0:
                            t["downloadLimitKbps"] = 0
                        if t.get("conflictPolicy") not in VALID_CONFLICT_POLICIES:
                            t["conflictPolicy"] = "conflict_copy"
                        if t.get("status") in ("transferring", "confirming") and not t.get("serverConfirmedCompleted"):
                            t["status"] = "paused"
                            t["interruptedByRestart"] = True
                            t["lastRunText"] = "服务重启中断 · 已保存断点"
                            tid = str(t.get("id") or "")
                            if tid:
                                acct_data.setdefault("checkpoints", {})[tid] = {
                                    "offsetBytes": int(t.get("checkpointOffsetBytes", 0)),
                                    "percent": int(t.get("percent", 0)),
                                    "savedAt": now_ts,
                                }
                            sanitized_inflight = True
                    acct_data.pop("tokenPersistPending", None)
                    clean_accounts[acct_id] = acct_data
                else:
                    quarantined.append({"quarantinedAt": now_ts, "record": acct_data})
        merged["accounts"] = clean_accounts

        active_id = loaded.get("activeAccountId")
        merged["activeAccountId"] = active_id if isinstance(active_id, str) and active_id in clean_accounts else None
        if sanitized_inflight:
            merged["_needsSanitizePersist"] = True
        return merged

    def _persist_locked(self) -> None:
        accounts = self._state.get("accounts")
        cleared_pending: list[dict[str, Any]] = []
        if isinstance(accounts, dict):
            for acct in accounts.values():
                if isinstance(acct, dict) and acct.pop("tokenPersistPending", False):
                    cleared_pending.append(acct)
        try:
            _write_bounded_private_json(
                self.state_file,
                self._state,
                max_bytes=MAX_BACKEND_STATE_JSON_BYTES,
            )
        except Exception:
            for acct in cleared_pending:
                acct["tokenPersistPending"] = True
            raise

    def current_epoch(self) -> int:
        with self._lock:
            return int(self._state["sessionEpoch"])

    @staticmethod
    def _collect_completed_paths(acct: dict[str, Any]) -> list[dict[str, str]]:
        seen: set[tuple[str, str]] = set()
        result: list[dict[str, str]] = []

        def _add(side: str, path_val: str) -> None:
            key = (side, path_val)
            if path_val and key not in seen:
                seen.add(key)
                result.append({"side": side, "path": path_val})

        for item in acct.get("completedPaths") or []:
            if isinstance(item, dict) and item.get("side") in ("NAS", "CLOUD") and isinstance(item.get("path"), str):
                _add(str(item["side"]), item["path"])
        for task in acct.get("tasks") or []:
            if isinstance(task, dict) and (task.get("serverConfirmedCompleted") or task.get("hasCompletedHistory")):
                if isinstance(task.get("nasPath"), str):
                    _add("NAS", task["nasPath"])
                if isinstance(task.get("cloudPath"), str):
                    _add("CLOUD", task["cloudPath"])
        return result

    @staticmethod
    def _public_task_view(task: dict[str, Any]) -> dict[str, Any]:
        raw_filters = task.get("filters")
        if isinstance(raw_filters, dict):
            pub_filters = {
                "excludeGlobs": list(raw_filters.get("excludeGlobs") or []),
                "excludeExtensions": list(raw_filters.get("excludeExtensions") or []),
                "maxFileSizeBytes": int(raw_filters.get("maxFileSizeBytes") or 0),
            }
        else:
            pub_filters = _default_task_filters()
        conflict_policy = str(task.get("conflictPolicy") or "conflict_copy")
        if conflict_policy not in VALID_CONFLICT_POLICIES:
            conflict_policy = "conflict_copy"
        return {
            "id": task["id"],
            "accountId": task["accountId"],
            "name": task["name"],
            "direction": task["direction"],
            "nasPath": task["nasPath"],
            "cloudPath": task["cloudPath"],
            "schedule": task["schedule"],
            "percent": int(task.get("percent", 0)),
            "serverConfirmedCompleted": bool(task.get("serverConfirmedCompleted", False)),
            "status": task.get("status", "paused"),
            "lastRunText": task.get("lastRunText", "等待调度"),
            "checkpointOffsetBytes": int(task.get("checkpointOffsetBytes", 0)),
            "filters": pub_filters,
            "uploadLimitKbps": max(0, int(task.get("uploadLimitKbps") or 0)),
            "downloadLimitKbps": max(0, int(task.get("downloadLimitKbps") or 0)),
            "conflictPolicy": conflict_policy,
        }

    def _public_account_view(self, acct: dict[str, Any]) -> dict[str, Any]:
        # Strictly strip OAuth accessToken / refreshToken before returning to untrusted frontend!
        return {
            "accountId": acct["accountId"],
            "accountName": acct["accountName"],
            "quotaUsedText": acct.get("quotaUsedText", "0 B"),
            "quotaTotalText": acct.get("quotaTotalText", "--"),
            "completedPaths": self._collect_completed_paths(acct),
        }

    def update_readiness(self) -> tuple[bool, str]:
        with self._lock:
            if self._active_job is not None or bool(self._active_io_handles):
                return True, "正在执行网盘同步任务"
        return False, ""

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            saved_app_id = str(self._state.get("savedAppId") or "")
            active_id = self._state.get("activeAccountId")
            session_epoch = int(self._state.get("sessionEpoch") or 1)
            exc_type = self._state.get("exceptionType")
            pending_qr = self._state.get("pendingQr")
            now = int(self.wall_clock())

            active_acct_view: dict[str, Any] | None = None
            active_tasks_view: list[dict[str, Any]] = []
            cleanup_incomplete = False
            token_persist_pending = False
            if isinstance(active_id, str) and active_id in self._state["accounts"]:
                acct = self._state["accounts"][active_id]
                active_acct_view = self._public_account_view(acct)
                active_tasks_view = [self._public_task_view(t) for t in acct.get("tasks", [])]
                cleanup_incomplete = bool(acct.get("cleanupPendingArtifacts"))
                token_persist_pending = bool(acct.get("tokenPersistPending"))

            if exc_type == "auth_expired" and isinstance(pending_qr, dict) and pending_qr.get("appId") == saved_app_id:
                # The existing account remains attached until reauthorization
                # completes, but the scheduler must still see auth_expired.
                phase = "qr_connecting"
            elif exc_type:
                phase = "exception"
            elif active_acct_view is not None:
                phase = "connected"
            elif saved_app_id:
                phase = "qr_connecting"
            else:
                phase = "unconfigured"

            qr_expired = False
            qr_token = ""
            qr_url = ""
            if isinstance(pending_qr, dict) and pending_qr.get("appId") == saved_app_id:
                qr_token = str(pending_qr.get("qrCodeToken") or "")
                qr_url = str(pending_qr.get("qrUrl") or "")
                if self.provider_id == "aliyundrivesync" and qr_token and qr_url and not qr_url.startswith("data:image/"):
                    # Aliyun's qrCodeUrl serves an image. A locally rendered QR must encode the authorization page.
                    qr_url = "https://www.aliyundrive.com/o/oauth/authorize?" + urllib.parse.urlencode({"sid": qr_token})
                exp_at = int(pending_qr.get("expiresAt") or 0)
                qr_expired = bool(exp_at and exp_at < now)

            return {
                "ok": True,
                "providerId": self.provider_id,
                "poolReady": self.sandbox.is_pool_ready(),
                "phase": phase,
                "savedAppId": saved_app_id,
                "sessionEpoch": session_epoch,
                "qrCodeToken": qr_token,
                "qrUrl": qr_url,
                "qrExpired": qr_expired,
                "activeAccount": active_acct_view,
                "tasks": active_tasks_view,
                "exceptionType": exc_type,
                "reconciliationStatus": (
                    "confirmed_connected" if active_acct_view is not None else "confirmed_logged_out"
                ),
                "cleanupIncomplete": cleanup_incomplete,
                "tokenPersistPending": token_persist_pending,
            }

    def _prepare_task_enqueue_locked(
        self,
        account_id: str,
        acct: dict[str, Any],
        task: dict[str, Any],
        *,
        reset_if_completed: bool,
    ) -> tuple[int, str, str, int]:
        task_id = str(task["id"])
        if reset_if_completed and task.get("serverConfirmedCompleted"):
            task["checkpointOffsetBytes"] = 0
            task["percent"] = 0
            (acct.get("checkpoints") or {}).pop(task_id, None)
        else:
            ckpt = (acct.get("checkpoints") or {}).get(task_id)
            if isinstance(ckpt, dict):
                task["checkpointOffsetBytes"] = int(ckpt.get("offsetBytes", task.get("checkpointOffsetBytes", 0)))

        task.pop("interruptedByRestart", None)
        task.pop("retryOnSchedule", None)
        task["serverConfirmedCompleted"] = False
        task["status"] = "transferring"
        task["runSeq"] = int(task.get("runSeq", 0)) + 1
        offset = int(task.get("checkpointOffsetBytes", 0))
        task["lastRunText"] = (
            f"已从断点 {offset} B 恢复续传" if offset > 0 else "同步任务已启动"
        )
        sched = str(task.get("schedule") or "manual")
        if sched in SCHEDULE_INTERVAL_SECONDS:
            task["nextRunAt"] = int(self.wall_clock()) + SCHEDULE_INTERVAL_SECONDS[sched]

        return (int(self._state["sessionEpoch"]), account_id, task_id, int(task["runSeq"]))

    def tick_scheduler(self) -> list[str]:
        """Evaluate due periodic schedules for the active connected account and dispatch transfers."""
        if self._stop_event.is_set():
            return []
        if not self._lifecycle_lock.acquire(blocking=False):
            return []
        try:
            with self._lock:
                active_id = self._state.get("activeAccountId")
                if not isinstance(active_id, str) or active_id not in self._state["accounts"]:
                    return []
                acct = self._state["accounts"][active_id]
                if acct.get("schedulerFrozen") or acct.get("cleanupPendingArtifacts"):
                    return []
                dirty_reclaim = False
                if self._active_job is None and not self._active_io_handles:
                    dirty_reclaim = self._reclaim_deferred_partials_locked(acct, pool_ready=self.sandbox.is_pool_ready())
                if dirty_reclaim or acct.get("tokenPersistPending"):
                    try:
                        self._persist_locked()
                    except (OSError, security_error_cls()):
                        pass
                if self._state.get("exceptionType") in ("auth_expired", "app_id_invalid") or not acct.get("accessToken"):
                    return []

                now = int(self.wall_clock())
                tasks_snap = copy.deepcopy(acct.get("tasks") or [])
                ckpts_snap = copy.deepcopy(acct.get("checkpoints") or {})
                dirty_schedule = False
                prepared_jobs: list[tuple[int, str, str, int]] = []
                triggered: list[str] = []
                for task in acct.get("tasks", []):
                    sched = str(task.get("schedule") or "manual")
                    if sched not in SCHEDULE_INTERVAL_SECONDS:
                        continue
                    st_cur = task.get("status")
                    if st_cur in ("transferring", "confirming"):
                        continue
                    if st_cur == "paused" and not task.get("interruptedByRestart") and not task.get("retryOnSchedule"):
                        continue
                    next_run = int(task.get("nextRunAt") or 0)
                    if next_run <= 0 or next_run - now > SCHEDULE_INTERVAL_SECONDS[sched]:
                        task["nextRunAt"] = now + SCHEDULE_INTERVAL_SECONDS[sched]
                        dirty_schedule = True
                        continue
                    if now >= next_run:
                        prepared_jobs.append(
                            self._prepare_task_enqueue_locked(active_id, acct, task, reset_if_completed=True)
                        )
                        triggered.append(str(task["id"]))

                if triggered or dirty_schedule:
                    try:
                        self._persist_locked()
                    except Exception:
                        acct["tasks"] = tasks_snap
                        acct["checkpoints"] = ckpts_snap
                        raise
                if prepared_jobs:
                    self._job_queue.extend(prepared_jobs)
                    self._wake_event.set()
                return triggered
        finally:
            self._lifecycle_lock.release()

    def _is_job_live_locked(
        self,
        worker_epoch: int,
        account_id: str,
        task_id: str,
        run_seq: int,
    ) -> bool:
        if self._stop_event.is_set():
            return False
        if account_id in self._pausing_accounts or (account_id, task_id) in self._pausing_tasks:
            return False
        if worker_epoch != int(self._state["sessionEpoch"]) or self._state.get("activeAccountId") != account_id:
            return False
        cur_acct = self._state["accounts"].get(account_id)
        if not isinstance(cur_acct, dict) or cur_acct.get("schedulerFrozen") or cur_acct.get("cleanupPendingArtifacts"):
            return False
        cur_task = next((t for t in cur_acct.get("tasks", []) if t["id"] == task_id), None)
        if cur_task is None or int(cur_task.get("runSeq", 0)) != run_seq:
            return False
        if cur_task.get("status") in ("paused", "completed"):
            return False
        return True

    def _is_job_pausing_flush_allowed_locked(
        self,
        worker_epoch: int,
        account_id: str,
        task_id: str,
        run_seq: int,
    ) -> bool:
        if (
            not self._stop_event.is_set()
            and account_id not in self._pausing_accounts
            and (account_id, task_id) not in self._pausing_tasks
        ):
            return False
        if worker_epoch != int(self._state["sessionEpoch"]) or self._state.get("activeAccountId") != account_id:
            return False
        cur_acct = self._state["accounts"].get(account_id)
        if not isinstance(cur_acct, dict) or cur_acct.get("schedulerFrozen") or cur_acct.get("cleanupPendingArtifacts"):
            return False
        cur_task = next((t for t in cur_acct.get("tasks", []) if t["id"] == task_id), None)
        if cur_task is None or int(cur_task.get("runSeq", 0)) != run_seq:
            return False
        if cur_task.get("status") in ("paused", "completed"):
            return False
        return True

    def _acquire_io_handle_locked(self, account_id: str, task_id: str) -> None:
        self._active_io_handles[account_id] = self._active_io_handles.get(account_id, 0) + 1
        key = (account_id, task_id)
        self._active_task_io_handles[key] = self._active_task_io_handles.get(key, 0) + 1

    def _release_io_handle(self, account_id: str, task_id: str) -> None:
        with self._lock:
            rem_acct = self._active_io_handles.get(account_id, 0) - 1
            if rem_acct > 0:
                self._active_io_handles[account_id] = rem_acct
            else:
                self._active_io_handles.pop(account_id, None)

            key = (account_id, task_id)
            rem_task = self._active_task_io_handles.get(key, 0) - 1
            if rem_task > 0:
                self._active_task_io_handles[key] = rem_task
            else:
                self._active_task_io_handles.pop(key, None)

            self._job_cond.notify_all()

    def _wait_for_account_io_quiescence_locked(self, account_id: str) -> bool:
        if threading.current_thread() is self._worker_thread:
            return self._active_io_handles.get(account_id, 0) == 0
        deadline = time.monotonic() + self._worker_quiesce_timeout_sec
        while self._active_io_handles.get(account_id, 0) > 0:
            rem = deadline - time.monotonic()
            if rem <= 0:
                return False
            self._job_cond.wait(timeout=min(0.1, rem))
        return True

    def _wait_for_task_io_quiescence_locked(self, account_id: str, task_id: str) -> bool:
        key = (account_id, task_id)
        if threading.current_thread() is self._worker_thread:
            return self._active_task_io_handles.get(key, 0) == 0
        deadline = time.monotonic() + self._worker_quiesce_timeout_sec
        while self._active_task_io_handles.get(key, 0) > 0:
            rem = deadline - time.monotonic()
            if rem <= 0:
                return False
            self._job_cond.wait(timeout=min(0.1, rem))
        return True

    def _reconcile_restored_jobs_locked(self, *, only_task_id: str | None = None) -> None:
        active_id = self._state.get("activeAccountId")
        restored_epoch = int(self._state.get("sessionEpoch") or 1)
        if isinstance(active_id, str) and active_id in self._state.get("accounts", {}):
            acct = self._state["accounts"][active_id]
            if (
                isinstance(acct, dict)
                and not acct.get("schedulerFrozen")
                and not acct.get("cleanupPendingArtifacts")
            ):
                live_keys = {(int(j[0]), j[1], j[2], int(j[3])) for j in self._job_queue}
                for task in acct.get("tasks") or []:
                    if (
                        isinstance(task, dict)
                        and task.get("status") in ("transferring", "confirming")
                        and not task.get("serverConfirmedCompleted")
                    ):
                        tid = str(task.get("id") or "")
                        if only_task_id is not None and tid != only_task_id:
                            continue
                        tseq = int(task.get("runSeq", 0))
                        if tid and (restored_epoch, active_id, tid, tseq) not in live_keys:
                            new_seq = tseq + 1
                            task["runSeq"] = new_seq
                            job = (restored_epoch, active_id, tid, new_seq)
                            self._job_queue.append(job)
                            live_keys.add(job)
        if self._job_queue:
            self._wake_event.set()

    def create_nas_subdirectory(self, *, parent_path: str, name: str) -> tuple[str, list[str]]:
        with self._lock:
            created = self.sandbox.create_subdirectory(parent_path, name)
            dirs = self.sandbox.list_directories(parent_path)
            return created, dirs

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            job: tuple[int, str, str, int] | None = None
            with self._lock:
                while self._job_queue:
                    cand = self._job_queue.pop(0)
                    if self._is_job_live_locked(*cand):
                        job = cand
                        self._active_job = cand
                        break
                if job is None:
                    self._wake_event.clear()
            if job is None:
                self._wake_event.wait(timeout=0.5)
                continue
            try:
                self._execute_transfer_job(*job)
            except Exception as exc:
                _cs_log(
                    self.provider_id,
                    logging.ERROR,
                    "cloudsync_worker_error",
                    exc_type=type(exc).__name__,
                    exc_info=True,
                )
            finally:
                with self._lock:
                    if self._active_job == job:
                        self._active_job = None
                        self._job_cond.notify_all()

    def _scheduler_loop(self) -> None:
        while not self._stop_event.wait(timeout=self._scheduler_poll_sec):
            try:
                self.tick_scheduler()
            except Exception as exc:
                _cs_log(
                    self.provider_id,
                    logging.ERROR,
                    "cloudsync_scheduler_error",
                    exc_type=type(exc).__name__,
                )

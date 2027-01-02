"""Worker loop, scheduler, realtime MiPush hooks, and shutdown methods."""

from __future__ import annotations



import logging
import threading
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any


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
from xmhub_micloudbackup.mipush import (
    NOTE_WATERMARK_NAME,
    TASK_TYPE_WATERMARKS,
    TODO_WATERMARK_NAME,
    WATERMARK_TO_TASK_TYPES,
)




from xmhub_micloudbackup.service_helpers import _HHMM_RE




from xmhub_micloudbackup.service_helpers import (
    SCHEDULE_SECONDS,
    _now_ts,
)


class ServiceLifecycleMixin:
    """Worker loop, scheduler, realtime MiPush hooks, and shutdown methods."""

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

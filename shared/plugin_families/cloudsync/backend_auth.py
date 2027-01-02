"""CloudSyncBackend App ID verification, QR OAuth flow, token refresh, and health checks."""

from __future__ import annotations

import logging
import copy
import threading
from http import HTTPStatus
from typing import Any

from .filters import CloudProviderError
from .private_io import _write_bounded_private_json
from .security_bridge import (
    APP_ID_FORMAT_RE,
    MAX_BACKEND_STATE_JSON_BYTES,
    SCHEDULE_INTERVAL_SECONDS,
    SAFE_ACCOUNT_ID_RE,
    _cs_log,
    make_security_error,
    security_error_cls,
)


class _CloudSyncAuthMixin:
    def _fence_and_quiesce_account_locked(self, account_id: str) -> None:
        acct = self._state["accounts"].get(account_id)
        if isinstance(acct, dict):
            acct["schedulerFrozen"] = True
            for task in acct.get("tasks") or []:
                task["runSeq"] = int(task.get("runSeq", 0)) + 1
        self._state["sessionEpoch"] = int(self._state["sessionEpoch"]) + 1
        self._job_queue = [j for j in self._job_queue if j[1] != account_id]
        if not self._wait_for_account_io_quiescence_locked(account_id):
            raise RuntimeError("account io did not quiesce")

    def _transfer_pending_cleanup_to_deferred_locked(self, account_id: str, acct: dict[str, Any]) -> None:
        pending = list(acct.get("cleanupPendingArtifacts") or [])
        if not pending:
            acct["cleanupPendingArtifacts"] = []
            return
        acct_dir = self.state_dir / "accounts" / self._account_storage_slug(account_id)
        protected = {str(acct_dir), str(acct_dir / "checkpoints.json")}
        deferred = list(acct.get("deferredPartialCleanup") or [])
        moved_set: set[str] = set()
        for raw_item in pending:
            if not isinstance(raw_item, str) or not raw_item or raw_item in protected:
                continue
            moved_set.add(raw_item)
            if raw_item not in deferred:
                deferred.append(raw_item)
        if moved_set:
            for task in acct.get("tasks") or []:
                if isinstance(task, dict) and isinstance(task.get("partialArtifacts"), list):
                    task["partialArtifacts"] = [p for p in task["partialArtifacts"] if p not in moved_set]
        acct["deferredPartialCleanup"] = deferred
        acct["cleanupPendingArtifacts"] = []

    def _pause_and_checkpoint_account_locked(
        self,
        account_id: str,
        *,
        bump_run_seq: bool = True,
        ledger_flush_confirmed: bool = True,
    ) -> None:
        acct = self._state["accounts"].get(account_id)
        if not isinstance(acct, dict):
            return
        if self._checkpoint_saver_hook is not None:
            self._checkpoint_saver_hook(account_id)

        acct["schedulerFrozen"] = True
        checkpoints: dict[str, Any] = dict(acct.get("checkpoints") or {})
        for task in acct.get("tasks") or []:
            if task.get("serverConfirmedCompleted"):
                if bump_run_seq:
                    task["runSeq"] = int(task.get("runSeq", 0)) + 1
                continue
            status = task.get("status")
            was_auto_resumable = status in ("queued", "transferring", "confirming") or bool(
                task.get("retryOnSchedule") or task.get("interruptedByRestart")
            )
            if status in ("queued", "transferring", "confirming"):
                if status == "queued" and int(task.get("checkpointOffsetBytes", 0)) == 0:
                    task["wasQueuedBeforeLogout"] = True
                if ledger_flush_confirmed:
                    save_offset = int(task.get("checkpointOffsetBytes", 0))
                    save_pct = int(task.get("percent", 0))
                    task["lastRunText"] = "已暂停并保存断点 · 重新登录可继续"
                else:
                    prev_ckpt = checkpoints.get(task["id"])
                    save_offset, save_pct = self._resolve_confirmed_checkpoint_locked(
                        account_id, task, prev_ckpt if isinstance(prev_ckpt, dict) else None
                    )
                    task["checkpointOffsetBytes"] = save_offset
                    task["percent"] = save_pct
                    task["lastRunText"] = "已暂停 · 账本落盘未确认，断点已回退至上次已保存进度"
                task["status"] = "paused"
                checkpoints[task["id"]] = {
                    "offsetBytes": save_offset,
                    "percent": save_pct,
                    "savedAt": int(self.wall_clock()),
                }
            if bump_run_seq:
                task["runSeq"] = int(task.get("runSeq", 0)) + 1
            if was_auto_resumable and str(task.get("schedule") or "manual") in SCHEDULE_INTERVAL_SECONDS:
                task["scheduleSuspendedOnLogout"] = True
            else:
                task.pop("scheduleSuspendedOnLogout", None)
        acct["checkpoints"] = checkpoints
        ckpt_file = self._account_work_dir(account_id) / "checkpoints.json"
        _write_bounded_private_json(
            ckpt_file,
            checkpoints,
            max_bytes=MAX_BACKEND_STATE_JSON_BYTES,
        )

    def verify_and_save_app_id(self, candidate_app_id: str) -> dict[str, Any]:
        trimmed = (candidate_app_id or "").strip()
        if not APP_ID_FORMAT_RE.fullmatch(trimmed):
            raise make_security_error(
                "invalid_app_id",
                "此 App ID 不可用，请核对后重新输入",
                int(HTTPStatus.BAD_REQUEST),
            )

        with self._lock:
            self._app_verify_seq += 1
            attempt, epoch = self._app_verify_seq, self._state["sessionEpoch"]
        # Step 1: Verify candidate App ID IN MEMORY against provider OAuth device flow first!
        try:
            qr_meta = self.gateway.verify_and_start_device_auth(self.provider_id, trimmed)
        except CloudProviderError as exc:
            status_code = (
                int(HTTPStatus.BAD_REQUEST)
                if exc.reason == "invalid_app_id"
                else int(HTTPStatus.SERVICE_UNAVAILABLE)
            )
            raise make_security_error(exc.reason, exc.message, status_code) from exc

        # Step 2: Candidate App ID confirmed valid! If replacing an active session, pause & save checkpoints first.
        with (
            self._lifecycle_lock,
            self._pause_active_account_and_flush_under_lifecycle_lock() as flush_ok,
            self._lock,
        ):
            if attempt != self._app_verify_seq or epoch != self._state["sessionEpoch"]:
                raise make_security_error("stale_request", "验证期间会话或 App ID 选择已变化，请刷新", 409)
            old_app_id = str(self._state.get("savedAppId") or "")
            active_id = self._state.get("activeAccountId")
            snapshot_before = copy.deepcopy(self._state)
            prev_queue = list(self._job_queue)
            try:
                if isinstance(active_id, str) and active_id in self._state["accounts"]:
                    self._fence_and_quiesce_account_locked(active_id)
                    self._pause_and_checkpoint_account_locked(
                        active_id,
                        bump_run_seq=False,
                        ledger_flush_confirmed=flush_ok,
                    )
                    # Invalidate old app tokens — never carry old app user tokens into new App ID
                    active_acct = self._state["accounts"][active_id]
                    active_acct["accessToken"] = ""
                    active_acct["refreshToken"] = ""
                    active_acct["authorizedAppId"] = old_app_id
                    self._transfer_pending_cleanup_to_deferred_locked(active_id, active_acct)
                else:
                    self._state["sessionEpoch"] = int(self._state["sessionEpoch"]) + 1
                self._state["activeAccountId"] = None
                self._state["savedAppId"] = trimmed
                self._state["exceptionType"] = None
                now = int(self.wall_clock())
                self._state["pendingQr"] = {
                    "appId": trimmed,
                    "qrCodeToken": str(qr_meta["qrCodeToken"]),
                    "qrUrl": str(qr_meta.get("qrUrl") or ""),
                    "qrTime": str(qr_meta.get("qrTime") or ""),
                    "qrSign": str(qr_meta.get("qrSign") or ""),
                    "codeVerifier": str(qr_meta.get("codeVerifier") or ""),
                    "issuedAt": now,
                    "expiresAt": now + max(30, int(qr_meta.get("expiresInSec") or 300)),
                }
                self._persist_locked()
            except Exception as exc:
                self._state = snapshot_before
                self._job_queue = prev_queue
                self._reconcile_restored_jobs_locked()
                raise make_security_error(
                    "pause_failed",
                    "暂停当前传输任务或保存断点失败，已保留原 App ID 与账号会话",
                    int(HTTPStatus.CONFLICT),
                ) from exc
            old_pending = snapshot_before.get("pendingQr")
            old_qr_token = str(old_pending.get("qrCodeToken") or "") if isinstance(old_pending, dict) else ""
            result_status = self.get_status()
        if old_qr_token and old_qr_token != str(qr_meta["qrCodeToken"]):
            self._evict_gateway_qr_meta(old_qr_token)
        return result_status

    def start_qr_session(self) -> dict[str, Any]:
        with self._lock:
            expected_epoch = int(self._state["sessionEpoch"])
            saved_app_id = str(self._state.get("savedAppId") or "").strip()
        if not saved_app_id:
            raise make_security_error(
                "APP_ID_UNCONFIGURED",
                "尚未配置有效 App ID，请先完成验证",
                int(HTTPStatus.BAD_REQUEST),
            )
        try:
            qr_meta = self.gateway.verify_and_start_device_auth(self.provider_id, saved_app_id)
        except CloudProviderError as exc:
            with self._lifecycle_lock, self._lock:
                if (
                    int(self._state["sessionEpoch"]) == expected_epoch
                    and str(self._state.get("savedAppId") or "").strip() == saved_app_id
                ):
                    prev_exc = self._state.get("exceptionType")
                    self._state["exceptionType"] = (
                        "app_id_invalid" if exc.reason == "invalid_app_id" else "network_unreachable"
                    )
                    try:
                        self._persist_locked()
                    except (OSError, security_error_cls()):
                        self._state["exceptionType"] = prev_exc
            status_code = (
                int(HTTPStatus.BAD_REQUEST)
                if exc.reason == "invalid_app_id"
                else int(HTTPStatus.SERVICE_UNAVAILABLE)
            )
            raise make_security_error(exc.reason, exc.message, status_code) from exc

        stale_new_qr_token = ""
        old_qr_token = ""
        with self._lifecycle_lock, self._lock:
            if (
                int(self._state["sessionEpoch"]) != expected_epoch
                or str(self._state.get("savedAppId") or "").strip() != saved_app_id
            ):
                stale_new_qr_token = str(qr_meta.get("qrCodeToken") or "")
                result_status = self.get_status()
            else:
                now = int(self.wall_clock())
                prev_exc = self._state.get("exceptionType")
                prev_pending = copy.deepcopy(self._state.get("pendingQr"))
                self._state["exceptionType"] = prev_exc if prev_exc == "auth_expired" else None
                self._state["pendingQr"] = {
                    "appId": saved_app_id,
                    "qrCodeToken": str(qr_meta["qrCodeToken"]),
                    "qrUrl": str(qr_meta.get("qrUrl") or ""),
                    "qrTime": str(qr_meta.get("qrTime") or ""),
                    "qrSign": str(qr_meta.get("qrSign") or ""),
                    "codeVerifier": str(qr_meta.get("codeVerifier") or ""),
                    "issuedAt": now,
                    "expiresAt": now + max(30, int(qr_meta.get("expiresInSec") or 300)),
                }
                try:
                    self._persist_locked()
                except Exception:
                    self._state["exceptionType"] = prev_exc
                    self._state["pendingQr"] = prev_pending
                    raise
                old_qr_token = str(prev_pending.get("qrCodeToken") or "") if isinstance(prev_pending, dict) else ""
                result_status = self.get_status()
        if stale_new_qr_token:
            self._evict_gateway_qr_meta(stale_new_qr_token)
        elif old_qr_token and old_qr_token != str(qr_meta["qrCodeToken"]):
            self._evict_gateway_qr_meta(old_qr_token)
        return result_status

    def _evict_gateway_qr_meta(self, qr_token: str | None) -> None:
        if not qr_token:
            return
        evict_fn = getattr(self.gateway, "evict_qr_session_meta", None)
        if callable(evict_fn):
            evict_fn(qr_token)

    def _sanitize_expired_pending_qr_locked(self, pending: dict[str, Any]) -> None:
        if pending.get("codeVerifier") or pending.get("qrSign"):
            prev_verifier = pending.get("codeVerifier")
            prev_sign = pending.get("qrSign")
            pending["codeVerifier"] = ""
            pending["qrSign"] = ""
            try:
                self._persist_locked()
            except (OSError, security_error_cls()):
                pending["codeVerifier"] = prev_verifier
                pending["qrSign"] = prev_sign

    def _is_qr_poll_still_current_locked(
        self,
        expected_epoch: int,
        expected_app_id: str,
        expected_qr_token: str,
    ) -> bool:
        cur_pending = self._state.get("pendingQr")
        return (
            int(self._state["sessionEpoch"]) == expected_epoch
            and str(self._state.get("savedAppId") or "").strip() == expected_app_id
            and isinstance(cur_pending, dict)
            and str(cur_pending.get("appId") or "") == expected_app_id
            and str(cur_pending.get("qrCodeToken") or "") == expected_qr_token
        )

    def _get_qr_poll_lock(self, qr_token: str) -> threading.Lock:
        with self._lock:
            lock = self._qr_poll_locks.get(qr_token)
            if lock is None:
                if len(self._qr_poll_locks) >= 64:
                    for stale_k, stale_lock in list(self._qr_poll_locks.items()):
                        if not stale_lock.locked():
                            self._qr_poll_locks.pop(stale_k, None)
                            break
                lock = threading.Lock()
                self._qr_poll_locks[qr_token] = lock
            return lock

    def poll_qr_session(self) -> dict[str, Any]:
        expired_early: tuple[dict[str, Any], str] | None = None
        with self._lifecycle_lock, self._lock:
            expected_epoch = int(self._state["sessionEpoch"])
            saved_app_id = str(self._state.get("savedAppId") or "").strip()
            pending = self._state.get("pendingQr")
            now = int(self.wall_clock())
            if not saved_app_id or not isinstance(pending, dict) or pending.get("appId") != saved_app_id:
                raise make_security_error(
                    "NO_PENDING_QR_SESSION",
                    "当前没有进行中的扫码授权会话",
                    int(HTTPStatus.BAD_REQUEST),
                )
            if int(pending.get("expiresAt") or 0) < now:
                self._sanitize_expired_pending_qr_locked(pending)
                expired_early = (
                    {**self.get_status(), "pollStatus": "expired", "qrExpired": True},
                    str(pending.get("qrCodeToken") or ""),
                )
            else:
                qr_token = str(pending["qrCodeToken"])
        if expired_early is not None:
            status_payload, expired_qr_token = expired_early
            self._evict_gateway_qr_meta(expired_qr_token)
            return status_payload

        with self._get_qr_poll_lock(qr_token):
            expired_in_lock: dict[str, Any] | None = None
            with self._lifecycle_lock, self._lock:
                if not self._is_qr_poll_still_current_locked(expected_epoch, saved_app_id, qr_token):
                    return {**self.get_status(), "pollStatus": "stale"}
                pending_cur = self._state.get("pendingQr")
                assert isinstance(pending_cur, dict)
                now_cur = int(self.wall_clock())
                if int(pending_cur.get("expiresAt") or 0) < now_cur:
                    self._sanitize_expired_pending_qr_locked(pending_cur)
                    expired_in_lock = {**self.get_status(), "pollStatus": "expired", "qrExpired": True}
                else:
                    pending_snapshot = dict(pending_cur)
            if expired_in_lock is not None:
                self._evict_gateway_qr_meta(qr_token)
                return expired_in_lock

            seed_fn = getattr(self.gateway, "seed_qr_session_meta", None)
            if callable(seed_fn):
                seed_fn(qr_token, pending_snapshot)
            try:
                poll_res = self.gateway.poll_device_auth(self.provider_id, saved_app_id, qr_token)
            except CloudProviderError as exc:
                with self._lifecycle_lock, self._lock:
                    if not self._is_qr_poll_still_current_locked(expected_epoch, saved_app_id, qr_token):
                        return {**self.get_status(), "pollStatus": "stale"}
                    if exc.reason == "invalid_app_id":
                        prev_exc = self._state.get("exceptionType")
                        self._state["exceptionType"] = "app_id_invalid"
                        try:
                            self._persist_locked()
                        except (OSError, security_error_cls()):
                            self._state["exceptionType"] = prev_exc
                raise make_security_error(
                    exc.reason,
                    exc.message,
                    int(HTTPStatus.SERVICE_UNAVAILABLE),
                ) from exc

            status_str = str(poll_res.get("status") or "pending")
            if status_str == "expired":
                with self._lifecycle_lock, self._lock:
                    if not self._is_qr_poll_still_current_locked(expected_epoch, saved_app_id, qr_token):
                        return {**self.get_status(), "pollStatus": "stale"}
                    if isinstance(self._state.get("pendingQr"), dict):
                        prev_pending = copy.deepcopy(self._state["pendingQr"])
                        self._state["pendingQr"]["expiresAt"] = int(self.wall_clock()) - 1
                        self._state["pendingQr"]["codeVerifier"] = ""
                        self._state["pendingQr"]["qrSign"] = ""
                        try:
                            self._persist_locked()
                        except Exception:
                            self._state["pendingQr"] = prev_pending
                            raise
                    expired_result = {**self.get_status(), "pollStatus": "expired", "qrExpired": True}
                self._evict_gateway_qr_meta(qr_token)
                return expired_result
            if status_str != "authorized":
                with self._lifecycle_lock, self._lock:
                    if not self._is_qr_poll_still_current_locked(expected_epoch, saved_app_id, qr_token):
                        return {**self.get_status(), "pollStatus": "stale"}
                    return {**self.get_status(), "pollStatus": "pending"}

            acct_id = str(poll_res.get("accountId") or "").strip()
            if not SAFE_ACCOUNT_ID_RE.fullmatch(acct_id):
                raise make_security_error(
                    "INVALID_PROVIDER_ACCOUNT_ID",
                    "云盘平台返回的稳定账号标识无效",
                    int(HTTPStatus.BAD_GATEWAY),
                )

            with (
                self._lifecycle_lock,
                self._pause_active_account_and_flush_under_lifecycle_lock() as flush_ok,
                self._lock,
            ):
                if not self._is_qr_poll_still_current_locked(expected_epoch, saved_app_id, qr_token):
                    return {**self.get_status(), "pollStatus": "stale"}
                state_snapshot = copy.deepcopy(self._state)
                prev_queue = list(self._job_queue)
                old_active_id = self._state.get("activeAccountId")
                epoch_advanced = False
                if isinstance(old_active_id, str) and old_active_id in self._state["accounts"]:
                    try:
                        self._fence_and_quiesce_account_locked(old_active_id)
                        epoch_advanced = True
                        self._pause_and_checkpoint_account_locked(
                            old_active_id,
                            bump_run_seq=False,
                            ledger_flush_confirmed=flush_ok,
                        )
                        if old_active_id != acct_id:
                            old_acct = self._state["accounts"][old_active_id]
                            old_acct["accessToken"] = ""
                            old_acct["refreshToken"] = ""
                            self._transfer_pending_cleanup_to_deferred_locked(old_active_id, old_acct)
                    except Exception as exc:
                        self._state = state_snapshot
                        self._job_queue = prev_queue
                        self._reconcile_restored_jobs_locked()
                        raise make_security_error(
                            "pause_failed",
                            "暂停当前传输任务或保存断点失败，无法完成账号切换或重授权",
                            int(HTTPStatus.CONFLICT),
                        ) from exc

                existing = self._state["accounts"].get(acct_id)
                if isinstance(existing, dict):
                    existing["accountName"] = str(poll_res.get("accountName") or existing.get("accountName") or acct_id)
                    existing["quotaUsedText"] = str(poll_res.get("quotaUsedText") or existing.get("quotaUsedText") or "0 B")
                    existing["quotaTotalText"] = str(poll_res.get("quotaTotalText") or existing.get("quotaTotalText") or "--")
                    existing["accessToken"] = str(poll_res.get("accessToken") or "")
                    existing["refreshToken"] = str(poll_res.get("refreshToken") or "")
                    existing["authorizedAppId"] = saved_app_id
                    existing["schedulerFrozen"] = False
                    self._transfer_pending_cleanup_to_deferred_locked(acct_id, existing)
                    self._reclaim_deferred_partials_locked(existing, pool_ready=self.sandbox.is_pool_ready())
                    existing.pop("tokenPersistPending", None)
                    for t in existing.get("tasks") or []:
                        suspended_sched = bool(t.pop("scheduleSuspendedOnLogout", False))
                        if (
                            t.pop("wasQueuedBeforeLogout", False)
                            and t.get("status") == "paused"
                            and int(t.get("checkpointOffsetBytes", 0)) == 0
                        ):
                            t["status"] = "queued"
                            t["lastRunText"] = "已恢复周期调度"
                        elif (
                            suspended_sched
                            and t.get("status") == "paused"
                            and str(t.get("schedule") or "manual") in SCHEDULE_INTERVAL_SECONDS
                        ):
                            t["retryOnSchedule"] = True
                            t["lastRunText"] = "账号已恢复连接 · 等待周期自动续传"
                else:
                    self._state["accounts"][acct_id] = {
                        "providerId": self.provider_id,
                        "accountId": acct_id,
                        "accountName": str(poll_res.get("accountName") or acct_id),
                        "quotaUsedText": str(poll_res.get("quotaUsedText") or "0 B"),
                        "quotaTotalText": str(poll_res.get("quotaTotalText") or "--"),
                        "accessToken": str(poll_res.get("accessToken") or ""),
                        "refreshToken": str(poll_res.get("refreshToken") or ""),
                        "authorizedAppId": saved_app_id,
                        "schedulerFrozen": False,
                        "completedPaths": [],
                        "tasks": [],
                        "checkpoints": {},
                        "directoryCache": {},
                        "incrementalManifest": {},
                        "logs": [],
                        "cleanupPendingArtifacts": [],
                        "deferredPartialCleanup": [],
                    }

                if not epoch_advanced:
                    self._state["sessionEpoch"] = int(self._state["sessionEpoch"]) + 1
                self._state["activeAccountId"] = acct_id
                self._state["pendingQr"] = None
                self._state["exceptionType"] = None
                acct_work_path = self.state_dir / "accounts" / self._account_storage_slug(acct_id)
                acct_work_existed = acct_work_path.exists() or acct_work_path.is_symlink()
                try:
                    if not isinstance(existing, dict):
                        self._account_work_dir(acct_id)
                    self._persist_locked()
                except Exception:
                    self._state = state_snapshot
                    self._job_queue = prev_queue
                    self._reconcile_restored_jobs_locked()
                    if (
                        not isinstance(existing, dict)
                        and not acct_work_existed
                        and acct_work_path.is_dir()
                        and not acct_work_path.is_symlink()
                    ):
                        try:
                            acct_work_path.rmdir()
                        except OSError:
                            pass
                    raise
                auth_result = {**self.get_status(), "pollStatus": "authorized"}
            self._evict_gateway_qr_meta(qr_token)
            _cs_log(
                self.provider_id,
                logging.INFO,
                "cloudsync_account_bound",
                account_id=acct_id,
                persist=True,
            )
            return auth_result

    def _try_refresh_account_token(
        self,
        *,
        expected_epoch: int,
        account_id: str,
        app_id: str,
        failed_access_token: str,
    ) -> str | None:
        refresh_fn = getattr(self.gateway, "refresh_access_token", None)
        if not callable(refresh_fn):
            return None
        # A provider may rotate a single-use token. Finish that transaction
        # before switching/logging out, so a failed switch cannot restore an
        # already-consumed token. No transfer handle is held by either caller.
        with self._lifecycle_lock:
            with self._lock:
                if (
                    int(self._state["sessionEpoch"]) != expected_epoch
                    or self._state.get("activeAccountId") != account_id
                    or str(self._state.get("savedAppId") or "") != app_id
                ):
                    return None
                acct = self._state["accounts"].get(account_id)
                if not isinstance(acct, dict) or acct.get("schedulerFrozen") or acct.get("cleanupPendingArtifacts"):
                    return None
                cur_access = str(acct.get("accessToken") or "").strip()
                if cur_access and cur_access != failed_access_token:
                    if acct.get("tokenPersistPending"):
                        try:
                            self._persist_locked()
                        except (OSError, security_error_cls()) as persist_exc:
                            raise make_security_error(
                                "TOKEN_PERSIST_FAILED",
                                "云端令牌已刷新，但本地持久化保存失败，请检查存储空间后重试。",
                                int(HTTPStatus.SERVICE_UNAVAILABLE),
                            ) from persist_exc
                    return cur_access
                refresh_tok = str(acct.get("refreshToken") or "").strip()
                if not refresh_tok:
                    return None

            try:
                refreshed = refresh_fn(self.provider_id, app_id, refresh_tok)
            except CloudProviderError as refresh_exc:
                if refresh_exc.reason != "auth_expired":
                    raise
                return None
            if not isinstance(refreshed, dict):
                return None
            new_access = str(refreshed.get("accessToken") or "").strip()
            new_refresh = str(refreshed.get("refreshToken") or refresh_tok).strip()
            if not new_access:
                return None

            with self._lock:
                if (
                    int(self._state["sessionEpoch"]) != expected_epoch
                    or self._state.get("activeAccountId") != account_id
                    or str(self._state.get("savedAppId") or "") != app_id
                ):
                    return None
                acct = self._state["accounts"].get(account_id)
                if not isinstance(acct, dict) or acct.get("schedulerFrozen") or acct.get("cleanupPendingArtifacts"):
                    return None
                latest_access = str(acct.get("accessToken") or "").strip()
                latest_refresh = str(acct.get("refreshToken") or "").strip()
                if latest_access != cur_access or latest_refresh != refresh_tok:
                    if latest_access and latest_access != failed_access_token:
                        if acct.get("tokenPersistPending"):
                            try:
                                self._persist_locked()
                            except (OSError, security_error_cls()) as persist_exc:
                                raise make_security_error(
                                    "TOKEN_PERSIST_FAILED",
                                    "云端令牌已刷新，但本地持久化保存失败，请检查存储空间后重试。",
                                    int(HTTPStatus.SERVICE_UNAVAILABLE),
                                ) from persist_exc
                        return latest_access
                    return None
                # Retain provider-rotated tokens in memory even if disk write fails;
                # reverting would lose a single-use refresh token already consumed on the cloud.
                acct["accessToken"] = new_access
                acct["refreshToken"] = new_refresh
                acct["tokenPersistPending"] = True
                self._state["exceptionType"] = None
                try:
                    self._persist_locked()
                except (OSError, security_error_cls()) as persist_exc:
                    acct["tokenPersistPending"] = True
                    raise make_security_error(
                        "TOKEN_PERSIST_FAILED",
                        "云端令牌已刷新，但本地持久化保存失败，请检查存储空间后重试检查连接以完成落盘。",
                        int(HTTPStatus.SERVICE_UNAVAILABLE),
                    ) from persist_exc
                return new_access

    def check_connection_health(self) -> dict[str, Any]:
        with self._lock:
            expected_epoch = int(self._state["sessionEpoch"])
            saved_app_id = str(self._state.get("savedAppId") or "")
            active_id = self._state.get("activeAccountId")
            if not active_id or active_id not in self._state["accounts"]:
                return self.get_status()
            acct = self._state["accounts"][active_id]
            if not isinstance(acct, dict) or acct.get("schedulerFrozen") or acct.get("cleanupPendingArtifacts"):
                return self.get_status()
            access_tok = str(acct.get("accessToken") or "")

        used_access_tok = access_tok
        try:
            try:
                self.gateway.probe_account_health(self.provider_id, saved_app_id, access_tok)
            except CloudProviderError as probe_exc:
                if probe_exc.reason != "auth_expired":
                    raise
                renewed_tok = self._try_refresh_account_token(
                    expected_epoch=expected_epoch,
                    account_id=active_id,
                    app_id=saved_app_id,
                    failed_access_token=access_tok,
                )
                if not renewed_tok:
                    raise
                used_access_tok = renewed_tok
                self.gateway.probe_account_health(self.provider_id, saved_app_id, renewed_tok)

            with self._lifecycle_lock, self._lock:
                cur_acct = self._state["accounts"].get(active_id)
                if (
                    int(self._state["sessionEpoch"]) == expected_epoch
                    and self._state.get("activeAccountId") == active_id
                    and str(self._state.get("savedAppId") or "") == saved_app_id
                    and isinstance(cur_acct, dict)
                    and not cur_acct.get("schedulerFrozen")
                    and not cur_acct.get("cleanupPendingArtifacts")
                ):
                    prev_exc = self._state.get("exceptionType")
                    self._state["exceptionType"] = None
                    try:
                        self._persist_locked()
                    except Exception as persist_exc:
                        self._state["exceptionType"] = prev_exc
                        cur_acct_health = self._state["accounts"].get(active_id)
                        if isinstance(cur_acct_health, dict) and cur_acct_health.get("tokenPersistPending"):
                            raise make_security_error(
                                "TOKEN_PERSIST_FAILED",
                                "云端令牌已刷新，但本地持久化保存失败，请检查存储空间后重试。",
                                int(HTTPStatus.SERVICE_UNAVAILABLE),
                            ) from persist_exc
                        raise
                return self.get_status()
        except CloudProviderError as exc:
            mapped = {
                "invalid_app_id": "app_id_invalid",
                "auth_expired": "auth_expired",
            }.get(exc.reason, "network_unreachable")
            with self._lifecycle_lock, self._lock:
                cur_acct = self._state["accounts"].get(active_id)
                if (
                    int(self._state["sessionEpoch"]) == expected_epoch
                    and self._state.get("activeAccountId") == active_id
                    and str(self._state.get("savedAppId") or "") == saved_app_id
                    and isinstance(cur_acct, dict)
                    and not cur_acct.get("schedulerFrozen")
                    and not cur_acct.get("cleanupPendingArtifacts")
                ):
                    cur_live_tok = str(cur_acct.get("accessToken") or "").strip()
                    if mapped != "auth_expired" or not cur_live_tok or cur_live_tok == used_access_tok:
                        prev_exc = self._state.get("exceptionType")
                        self._state["exceptionType"] = mapped
                        try:
                            self._persist_locked()
                        except (OSError, security_error_cls()):
                            self._state["exceptionType"] = prev_exc
                return self.get_status()

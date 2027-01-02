"""Authentication, QR login, token refresh, health check, and two-level logout mixin."""

from __future__ import annotations

import contextlib
import copy
import logging
import threading
from http import HTTPStatus
from pathlib import Path
from typing import Any

from shared.plugin_runtime.errors import SecurityBoundaryError
from .policy import (
    APP_ID_FORMAT_RE,
    SAFE_ACCOUNT_ID_RE,
    SCHEDULE_INTERVAL_SECONDS,
    CloudProviderError,
    _cs_log,
)


class CloudSyncAuthMixin:
    """App ID verify-before-save, QR OAuth flow, token refresh, and two-level logout."""

    def verify_and_save_app_id(self, candidate_app_id: str) -> dict[str, Any]:
        trimmed = (candidate_app_id or "").strip()
        if not APP_ID_FORMAT_RE.fullmatch(trimmed):
            raise SecurityBoundaryError(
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
            raise SecurityBoundaryError(exc.reason, exc.message, status_code) from exc

        # Step 2: Candidate App ID confirmed valid! If replacing an active session, pause & save checkpoints first.
        with (
            self._lifecycle_lock,
            self._pause_active_account_and_flush_under_lifecycle_lock() as flush_ok,
            self._lock,
        ):
            if attempt != self._app_verify_seq or epoch != self._state["sessionEpoch"]:
                raise SecurityBoundaryError("stale_request", "验证期间会话或 App ID 选择已变化，请刷新", 409)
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
                raise SecurityBoundaryError(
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
            raise SecurityBoundaryError(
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
                    except (OSError, SecurityBoundaryError):
                        self._state["exceptionType"] = prev_exc
            status_code = (
                int(HTTPStatus.BAD_REQUEST)
                if exc.reason == "invalid_app_id"
                else int(HTTPStatus.SERVICE_UNAVAILABLE)
            )
            raise SecurityBoundaryError(exc.reason, exc.message, status_code) from exc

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
            except (OSError, SecurityBoundaryError):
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
                raise SecurityBoundaryError(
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
                        except (OSError, SecurityBoundaryError):
                            self._state["exceptionType"] = prev_exc
                raise SecurityBoundaryError(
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
                raise SecurityBoundaryError(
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
                        raise SecurityBoundaryError(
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
                        except (OSError, SecurityBoundaryError) as persist_exc:
                            raise SecurityBoundaryError(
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
                            except (OSError, SecurityBoundaryError) as persist_exc:
                                raise SecurityBoundaryError(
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
                except (OSError, SecurityBoundaryError) as persist_exc:
                    acct["tokenPersistPending"] = True
                    raise SecurityBoundaryError(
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
                            raise SecurityBoundaryError(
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
                        except (OSError, SecurityBoundaryError):
                            self._state["exceptionType"] = prev_exc
                return self.get_status()


    def logout_active_account(
        self,
        *,
        wipe_local_data: bool = False,
        expected_account_id: str | None = None,
        expected_session_epoch: int | None = None,
        require_expected_identity: bool = False,
    ) -> dict[str, Any]:
        """Execute Level-1 (pause & save checkpoints) or Level-2 (wipe account metadata & partials) logout."""
        if type(wipe_local_data) is not bool:
            raise SecurityBoundaryError(
                "INVALID_BOOLEAN",
                "wipeLocalData 参数必须为严格的 JSON 布尔值 (true/false)",
                int(HTTPStatus.BAD_REQUEST),
            )
        cleaned_expected_acct, checked_expected_epoch = self._validate_expected_identity_args(
            expected_account_id,
            expected_session_epoch,
            require=require_expected_identity,
        )
        evict_qr_token = ""
        try:
            pause_ctx = (
                self._pause_active_account_and_flush_under_lifecycle_lock()
                if not wipe_local_data
                else contextlib.nullcontext(True)
            )
            with self._lifecycle_lock, pause_ctx as flush_ok, self._lock:
                active_id = self._state.get("activeAccountId")
                if not isinstance(active_id, str) or active_id not in self._state["accounts"]:
                    if cleaned_expected_acct is not None or checked_expected_epoch is not None:
                        raise SecurityBoundaryError(
                            "ACCOUNT_NOT_CONNECTED",
                            "当前无已连接账号或账号已退出，请刷新页面核对",
                            int(HTTPStatus.CONFLICT),
                        )
                    return {
                        **self.get_status(),
                        "alreadyLoggedOut": True,
                    }
                self._assert_expected_identity_locked(
                    active_id=active_id,
                    expected_account_id=cleaned_expected_acct,
                    expected_session_epoch=checked_expected_epoch,
                    require=require_expected_identity,
                    action_hint="执行退出或清理",
                )

                acct = self._state["accounts"][active_id]
                if not wipe_local_data:
                    snapshot_before = copy.deepcopy(self._state)
                    prev_queue = list(self._job_queue)
                    try:
                        self._fence_and_quiesce_account_locked(active_id)
                        self._pause_and_checkpoint_account_locked(
                            active_id,
                            bump_run_seq=False,
                            ledger_flush_confirmed=flush_ok,
                        )
                        acct = self._state["accounts"][active_id]
                        acct["accessToken"] = ""
                        acct["refreshToken"] = ""
                        self._transfer_pending_cleanup_to_deferred_locked(active_id, acct)
                        self._state["activeAccountId"] = None
                        self._state["pendingQr"] = None
                        self._state["exceptionType"] = None
                        self._persist_locked()
                    except Exception as exc:
                        self._state = snapshot_before
                        self._job_queue = prev_queue
                        self._reconcile_restored_jobs_locked()
                        raise SecurityBoundaryError(
                            "pause_failed",
                            "暂停任务或保存断点失败，账号仍保持已连接状态。",
                            int(HTTPStatus.CONFLICT),
                        ) from exc
                    old_pending = snapshot_before.get("pendingQr")
                    if isinstance(old_pending, dict):
                        evict_qr_token = str(old_pending.get("qrCodeToken") or "")
                    _cs_log(
                        self.provider_id,
                        logging.INFO,
                        "cloudsync_account_unbound",
                        account_id=active_id,
                        wipe_local_data=False,
                        persist=True,
                    )
                    return self.get_status()

                # Level 2: Fence off all queued & in-flight transfer jobs for this account under lock BEFORE deleting artifacts
                acct_snapshot = copy.deepcopy(acct)
                prev_epoch = int(self._state["sessionEpoch"])
                prev_queue = list(self._job_queue)
                prev_active = self._state.get("activeAccountId")
                prev_qr = self._state.get("pendingQr")
                prev_exc = self._state.get("exceptionType")

                acct["schedulerFrozen"] = True
                self._state["sessionEpoch"] = prev_epoch + 1
                for task in acct.get("tasks") or []:
                    task["runSeq"] = int(task.get("runSeq", 0)) + 1
                    if not task.get("serverConfirmedCompleted"):
                        task["status"] = "paused"
                self._job_queue = [j for j in self._job_queue if j[1] != active_id]

                self._discard_task_history_buffer_locked(active_id)
                completed_summary = self._collect_completed_paths(acct)
                acct["completedPaths"] = completed_summary

                if not self._wait_for_account_io_quiescence_locked(active_id):
                    pool_ready = self.sandbox.is_pool_ready()
                    pending = self._collect_account_wipe_candidates_locked(active_id, acct, pool_ready=pool_ready)
                    acct["cleanupPendingArtifacts"] = pending or [
                        str(self.state_dir / "accounts" / self._account_storage_slug(active_id))
                    ]
                    try:
                        self._persist_locked()
                    except Exception:
                        acct.clear()
                        acct.update(acct_snapshot)
                        self._state["sessionEpoch"] = prev_epoch
                        self._job_queue = prev_queue
                        self._reconcile_restored_jobs_locked()
                        raise
                    return {
                        "ok": False,
                        "logoutFailure": "cleanup_incomplete",
                        "error": "部分缓存或未完成分片尚未清理完毕，账号暂未退出。",
                        "completedPaths": completed_summary,
                        "remainingArtifactCount": len(acct["cleanupPendingArtifacts"]),
                        "sessionEpoch": int(self._state["sessionEpoch"]),
                        "activeAccountId": active_id,
                    }

                if self._state.get("activeAccountId") != active_id:
                    return {
                        **self.get_status(),
                        "alreadyLoggedOut": True,
                    }

                pool_ready = self.sandbox.is_pool_ready()
                candidate_artifacts = self._collect_account_wipe_candidates_locked(
                    active_id, acct, pool_ready=pool_ready
                )
                dir_candidates: list[Path] = []
                failed_artifacts: list[str] = []
                for artifact_str in candidate_artifacts:
                    artifact_path = Path(artifact_str)
                    if self._is_pool_path(artifact_path):
                        if not pool_ready:
                            failed_artifacts.append(artifact_str)
                            continue
                        try:
                            if not self._verify_pool_artifact_parent_chain(artifact_path):
                                continue
                        except OSError:
                            failed_artifacts.append(artifact_str)
                            continue
                    if artifact_path.is_dir() and not artifact_path.is_symlink():
                        dir_candidates.append(artifact_path)
                        continue
                    try:
                        self._safe_remove_partial_artifact(artifact_path, check_exists=True)
                    except OSError:
                        failed_artifacts.append(artifact_str)
                for dir_path in dir_candidates:
                    if any(Path(f) == dir_path or dir_path in Path(f).parents for f in failed_artifacts):
                        failed_artifacts.append(str(dir_path))
                        continue
                    try:
                        self._remove_managed_dir(dir_path)
                    except OSError:
                        failed_artifacts.append(str(dir_path))

                if failed_artifacts:
                    # Keep activeAccountId bound so user can click "继续清理" (`continue_cleanup`) for the same account!
                    acct["cleanupPendingArtifacts"] = failed_artifacts
                    acct["deferredPartialCleanup"] = []
                    try:
                        self._persist_locked()
                    except Exception:
                        acct.clear()
                        acct.update(acct_snapshot)
                        self._state["sessionEpoch"] = prev_epoch
                        self._job_queue = prev_queue
                        self._reconcile_restored_jobs_locked()
                        raise
                    return {
                        "ok": False,
                        "logoutFailure": "cleanup_incomplete",
                        "error": "部分缓存或未完成分片尚未清理完毕，账号暂未退出。",
                        "completedPaths": completed_summary,
                        "remainingArtifactCount": len(failed_artifacts),
                        "sessionEpoch": int(self._state["sessionEpoch"]),
                        "activeAccountId": active_id,
                    }

                # All managed partials and caches deleted -> clear account metadata while keeping completedPaths summary & savedAppId
                acct["tasks"] = []
                acct["checkpoints"] = {}
                acct["directoryCache"] = {}
                acct["incrementalManifest"] = {}
                acct["logs"] = []
                acct["cleanupPendingArtifacts"] = []
                acct["deferredPartialCleanup"] = []
                acct["accessToken"] = ""
                acct["refreshToken"] = ""
                self._state["activeAccountId"] = None
                self._state["pendingQr"] = None
                self._state["exceptionType"] = None
                try:
                    self._persist_locked()
                except Exception:
                    acct.clear()
                    acct.update(acct_snapshot)
                    self._state["sessionEpoch"] = prev_epoch
                    self._job_queue = prev_queue
                    self._state["activeAccountId"] = prev_active
                    self._state["pendingQr"] = prev_qr
                    self._state["exceptionType"] = prev_exc
                    self._reconcile_restored_jobs_locked()
                    raise
                if isinstance(prev_qr, dict):
                    evict_qr_token = str(prev_qr.get("qrCodeToken") or "")
                _cs_log(
                    self.provider_id,
                    logging.INFO,
                    "cloudsync_account_unbound",
                    account_id=active_id,
                    wipe_local_data=True,
                    persist=True,
                )
                return {
                    **self.get_status(),
                    "completedPaths": completed_summary,
                }
        finally:
            if evict_qr_token:
                self._evict_gateway_qr_meta(evict_qr_token)

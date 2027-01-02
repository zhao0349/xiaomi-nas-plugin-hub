"""Account authentication, E2EE, cloud browsing, and storage directory methods."""

from __future__ import annotations



import collections
import copy
import logging
import os
import time
import uuid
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
    MiCloudClient,
    MiCloudError,
    is_retryable_login_http,
    log_login_stage,
    mask_user_id,
    parse_curl_or_manual_credentials,
    renewal_succeeded,
)
from xmhub_micloudbackup.drive import (
    list_drive_root_summary,
)
from shared.plugin_families.xiaomi_account.e2ee import E2eeClient, E2eeError
from xmhub_micloudbackup.gallery import (
    fetch_profile_and_quota,
    list_albums,
)
from xmhub_micloudbackup.notes import (
    summarize_notes,
)
from xmhub_micloudbackup.recorder import (
    summarize_recordings,
)







from hub.security import (
    validate_subfolder_name,
)

from xmhub_micloudbackup.service_helpers import (
    _now_ts,
)


class ServiceAccountsMixin:
    """Account authentication, E2EE, cloud browsing, and storage directory methods."""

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

    # ------------------------------------------------------------------
    # Storage Browsing (read-only) & Validated mkdir
    # ------------------------------------------------------------------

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

        safe_name = validate_subfolder_name(name)
        target_logical = f"{canonical_parent.rstrip('/')}/{safe_name}"
        final_logical, _ = self.sandbox.ensure_host_dir(target_logical, validate_new_segments=True)
        listing = self.list_storage_dirs(canonical_parent)
        return {
            "path": final_logical,
            "directories": listing["directories"],
        }

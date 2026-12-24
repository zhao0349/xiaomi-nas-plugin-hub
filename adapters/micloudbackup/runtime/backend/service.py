"""Stateful orchestration service for Xiaomi Cloud Backup (`micloudbackup`).

Manages multi-account sessions & E2EE key isolation, task validation (including
strict two-stage Private Album hidden-folder validation), global single-task
FIFO queue, scheduling, retry isolation, and safe 0600 atomic persistence.
"""

from __future__ import annotations

import collections
import json
import logging
import os
import re
import sqlite3
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from hub.security import DataPoolSandbox, SecurityBoundaryError, atomic_write_private_json, read_regular_file_bytes

try:
    from hub import log_utils as _mcb_log_utils
except ImportError:  # pragma: no cover - isolated tests
    _mcb_log_utils = None  # type: ignore[assignment]

from auth import (
    MiCloudClient,
    MiCloudError,
    PasswordLoginManager,
    QrLoginManager,
    mask_user_id,
    parse_curl_or_manual_credentials,
)
from e2ee import E2eeClient, E2eeError
from gallery import (
    PRIVATE_ALBUM_ID,
    ItemDeletedOnCloudError,
    TaskCancelledError,
    download_and_decrypt_item,
    fetch_profile_and_quota,
    iter_all_items_batches,
    iter_shared_album_items,
    list_albums,
)
from ledger import AccountLedger
from paths import (
    compute_target_rel_path,
    sanitize_album_dir_name,
    sanitize_media_filename,
    validate_private_album_target,
)

VALID_SCHEDULES = ("manual", "1h", "6h", "12h", "24h", "daily")
SCHEDULE_SECONDS = {
    "1h": 3600,
    "6h": 21600,
    "12h": 43200,
    "24h": 86400,
}
VALID_DIR_PRESETS = ("album_flat", "album_ym")
MAX_ITEM_ATTEMPTS = 3
_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{3,64}$")


def _compute_progress_percent(
    processed: int,
    total_items: int | None,
    *,
    current_file_bytes: int = 0,
    current_file_total: int = 0,
    allow_complete: bool = True,
) -> float | None:
    if total_items is None or total_items <= 0:
        return None
    if processed >= total_items:
        return 100.0 if allow_complete else 99.5
    file_frac = 0.0
    if current_file_total > 0 and current_file_bytes > 0:
        file_frac = min(0.99, current_file_bytes / current_file_total)
    return round(min(99.5, ((processed + file_frac) / total_items) * 100.0), 1)


def _now_ts() -> int:
    return int(time.time())


def _safe_load_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(read_regular_file_bytes(path, max_bytes=4 * 1024 * 1024).decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, SecurityBoundaryError):
        return {}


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
        self._client_factory = client_factory or (
            lambda session, cb: MiCloudClient(session, on_session_change=cb)
        )
        self._clients: dict[str, MiCloudClient] = {}
        self._ledgers: dict[str, AccountLedger] = {}
        self._album_cache: dict[str, dict[str, Any]] = {}

        cfg = _safe_load_json(self._config_path)
        self._accounts_meta: dict[str, dict[str, Any]] = dict(cfg.get("accounts") or {})
        self._tasks: dict[str, dict[str, Any]] = dict(cfg.get("tasks") or {})

        sec = _safe_load_json(self._secrets_path)
        self._sessions: dict[str, dict[str, Any]] = dict(sec.get("sessions") or {})
        self._e2ee_keys: dict[str, dict[str, Any]] = dict(sec.get("e2eeKeys") or {})

        self._qr_manager = qr_manager or QrLoginManager(on_completed=self._finalize_login)
        self._password_manager = password_manager or PasswordLoginManager(on_completed=self._finalize_login)

        # Global single-task FIFO queue
        self._queue_cond = threading.Condition()
        self._queue: collections.deque[dict[str, Any]] = collections.deque()
        self._active_job: dict[str, Any] | None = None
        self._stop_event = threading.Event()
        self._scheduler_thread: threading.Thread | None = None
        self._worker_thread: threading.Thread | None = None
        if start_scheduler:
            self._worker_thread = threading.Thread(target=self._worker_loop, daemon=True, name="mcb-worker")
            self._worker_thread.start()
            self._scheduler_thread = threading.Thread(target=self._scheduler_loop, daemon=True, name="mcb-scheduler")
            self._scheduler_thread.start()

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

    def _save_config_locked(self) -> None:
        atomic_write_private_json(
            self._config_path,
            {
                "schemaVersion": 1,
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

                def _on_change(updated_session: dict[str, Any], aid: str = account_id) -> None:
                    with self._lock:
                        self._sessions[aid] = updated_session
                        self._save_secrets_locked()

                client = self._client_factory(session, _on_change)
                self._clients[account_id] = client
            return client

    def _get_ledger(self, account_id: str) -> AccountLedger:
        with self._lock:
            if account_id not in self._accounts_meta:
                raise MiCloudError("ACCOUNT_NOT_FOUND", "指定的小米账号不存在", 404)
            ledger = self._ledgers.get(account_id)
            if ledger is None:
                if not _SAFE_ID_RE.fullmatch(account_id):
                    raise MiCloudError("ACCOUNT_INVALID", "账号 ID 格式无效", 400)
                ledger = AccountLedger(self._ledgers_dir / f"{account_id}.db")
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
        return {
            "accountId": account_id,
            "maskedUserId": mask_user_id(meta.get("userId")),
            "nickname": str(meta.get("nickname") or f"小米账号 {mask_user_id(meta.get('userId'))}"),
            "status": str(meta.get("status") or "ok"),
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
        if account_id in self._accounts_meta:
            try:
                ledger = self._get_ledger(account_id)
                synced_count = ledger.count_synced(task_id)
                failed_count = ledger.count_failed(task_id)
            except Exception:
                pass
        active_tid, active_progress, queued_ids = queue_snapshot or self._snapshot_queue()
        runtime_state = "idle"
        progress: dict[str, Any] | None = None
        if active_tid == task_id:
            runtime_state = "running"
            progress = dict(active_progress) if active_progress is not None else None
        elif task_id in queued_ids:
            runtime_state = "queued"
        return {
            "id": task_id,
            "name": str(t.get("name") or ""),
            "accountId": account_id,
            "accountLabel": (
                self._public_account_view(account_id)["nickname"]
                if account_id in self._accounts_meta
                else "已移除账号"
            ),
            "taskType": "gallery",
            "targetDir": str(t.get("targetDir") or ""),
            "selectedAlbumIds": [str(a) for a in (t.get("selectedAlbumIds") or []) if str(a) != PRIVATE_ALBUM_ID],
            "selectedSharedAlbumIds": [str(a) for a in (t.get("selectedSharedAlbumIds") or [])],
            "includePrivateAlbum": bool(t.get("includePrivateAlbum")),
            "privateParentPath": str(t.get("privateParentPath") or ""),
            "privateFolderName": str(t.get("privateFolderName") or ""),
            "privateHideDot": bool(t.get("privateHideDot", True)),
            "privateEffectivePath": str(t.get("privateEffectivePath") or ""),
            "dirPreset": str(t.get("dirPreset") or "album_flat"),
            "schedule": str(t.get("schedule") or "manual"),
            "dailyTime": str(t.get("dailyTime") or "03:00"),
            "speedLimitKBps": int(t.get("speedLimitKBps") or 0),
            "exifBackfillJpeg": bool(t.get("exifBackfillJpeg", False)),
            "enabled": bool(t.get("enabled", True)),
            "syncedCount": synced_count,
            "failedCount": failed_count,
            "lastRunAt": t.get("lastRunAt"),
            "lastRunStatus": str(t.get("lastRunStatus") or ""),
            "lastRunMessage": str(t.get("lastRunMessage") or ""),
            "runtimeState": runtime_state,
            "progress": progress,
        }

    # ------------------------------------------------------------------
    # State & Queries
    # ------------------------------------------------------------------

    def get_state(self) -> dict[str, Any]:
        with self._lock:
            snap = self._snapshot_queue()
            accounts = [self._public_account_view(aid) for aid in sorted(self._accounts_meta)]
            tasks = [self._public_task_view(tid, queue_snapshot=snap) for tid in sorted(self._tasks)]
            active_task_id = snap[0]
            queued_task_ids = snap[2]
        runs = self.list_runs(limit=30)
        return {
            "defaultDataRoot": self.sandbox.default_logical_root,
            "queue": {
                "activeTaskId": active_task_id,
                "queuedTaskIds": queued_task_ids,
            },
            "accounts": accounts,
            "tasks": tasks,
            "recentRuns": runs,
        }

    def defer_update(self) -> tuple[bool, str]:
        with self._queue_cond:
            if self._active_job is not None:
                return True, "正在执行小米云备份任务"
        return False, ""

    # ------------------------------------------------------------------
    # Account Auth & E2EE
    # ------------------------------------------------------------------

    def _finalize_login(self, session: dict[str, Any], relogin_account_id: str | None) -> dict[str, Any]:
        user_id = str(session.get("userId") or "").strip()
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

        def _persist_cb(updated: dict[str, Any], aid: str = account_id) -> None:
            with self._lock:
                self._sessions[aid] = updated
                self._save_secrets_locked()

        client = self._client_factory(session, _persist_cb)
        if not (session.get("cloudCookies") or {}).get("serviceToken"):
            renew = client.silent_renew(force=True)
            if not renew.get("ok"):
                raise MiCloudError("AUTH_RENEW_FAILED", "无法使用 passToken 换取小米云访问凭据，请检查网络或重新登录", 401)
        chk = client.common_check()
        if chk.get("http") != 200 or chk.get("code") != 0:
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

        with self._lock:
            self._sessions[account_id] = session
            self._clients[account_id] = client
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
            view = self._public_account_view(account_id)
        self._log(logging.INFO, "account_authenticated", account_id=account_id, method=session.get("loginMethod"))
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

    def password_login_verify(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._password_manager.verify_2fa(
            str(payload.get("flowId") or "").strip(),
            str(payload.get("code") or "").strip(),
        )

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
                self._save_config_locked()
                return {"account": self._public_account_view(account_id)}
        except (MiCloudError, E2eeError) as exc:
            with self._lock:
                if account_id in self._accounts_meta:
                    meta = self._accounts_meta[account_id]
                    meta["status"] = "auth_expired" if exc.code == "AUTH_EXPIRED" else "error"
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

        with self._lock:
            with self._queue_cond:
                current_task_ids = [tid for tid, t in self._tasks.items() if t.get("accountId") == account_id]
                current_task_set = set(current_task_ids)
                if self._active_job is not None and (
                    str(self._active_job.get("accountId") or "") == account_id
                    or str(self._active_job.get("taskId") or "") in current_task_set
                ):
                    raise MiCloudError("TASK_STOPPING", "该账号仍有正在停止中的备份任务，请稍后重试", 409)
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
                self._accounts_meta.pop(account_id, None)
            self._sessions.pop(account_id, None)
            self._e2ee_keys.pop(account_id, None)
            self._clients.pop(account_id, None)
            self._album_cache.pop(account_id, None)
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
        from hub.security import validate_subfolder_name

        safe_name = validate_subfolder_name(name)
        target_logical = f"{canonical_parent.rstrip('/')}/{safe_name}"
        final_logical, _ = self.sandbox.ensure_host_dir(target_logical, validate_new_segments=True)
        listing = self.list_storage_dirs(canonical_parent)
        return {
            "path": final_logical,
            "directories": listing["directories"],
        }

    # ------------------------------------------------------------------
    # Tasks CRUD
    # ------------------------------------------------------------------

    def save_task(self, payload: dict[str, Any]) -> dict[str, Any]:
        task_id = str(payload.get("id") or "").strip()
        is_new = not task_id
        if not is_new and not _SAFE_ID_RE.fullmatch(task_id):
            raise MiCloudError("TASK_INVALID_ID", "任务 ID 格式无效", 400)

        name = str(payload.get("name") or "").strip()
        if not name or len(name) > 80:
            raise MiCloudError("TASK_INVALID_NAME", "请填写 1 至 80 字的任务名称", 400)

        account_id = str(payload.get("accountId") or "").strip()
        with self._lock:
            if account_id not in self._accounts_meta:
                raise MiCloudError("ACCOUNT_NOT_FOUND", "请选择有效的小米账号", 400)

        task_type = str(payload.get("taskType") or "gallery").strip()
        if task_type != "gallery":
            raise MiCloudError("TASK_TYPE_UNSUPPORTED", "当前版本仅支持云相册备份任务", 400)

        target_dir_raw = str(payload.get("targetDir") or "").strip()
        if not target_dir_raw:
            raise MiCloudError("TASK_INVALID_TARGET", "请选择 NAS 备份目标目录", 400)
        # Validate targetDir WITHOUT creating it on disk during save.
        target_dir, _ = self.sandbox.normalize_logical_and_host_path(target_dir_raw)

        selected_albums = [
            str(a).strip()
            for a in (payload.get("selectedAlbumIds") or [])
            if str(a).strip() and str(a).strip() != PRIVATE_ALBUM_ID
        ]
        selected_shared = [
            str(a).strip()
            for a in (payload.get("selectedSharedAlbumIds") or [])
            if str(a).strip()
        ]
        include_private = bool(payload.get("includePrivateAlbum", False))
        private_confirmed = bool(payload.get("privateAlbumConfirmed", False))
        if not selected_albums and not selected_shared and not include_private:
            raise MiCloudError("TASK_NO_ALBUMS", "请至少选择一个相册或启用私密相册备份", 400)

        private_parent = ""
        private_folder = ""
        private_hide_dot = bool(payload.get("privateHideDot", True))
        private_effective_path = ""
        if include_private:
            with self._lock:
                prev_task = self._tasks.get(task_id) if not is_new else None
            was_enabled = bool(prev_task and prev_task.get("includePrivateAlbum"))
            if not was_enabled and not private_confirmed:
                raise MiCloudError("PRIVATE_CONFIRM_REQUIRED", "首次启用私密相册备份须完成二次确认", 400)
            private_parent_raw = str(payload.get("privateParentPath") or target_dir).strip()
            private_folder_raw = str(payload.get("privateFolderName") or "")
            eff_name, eff_logical, _ = validate_private_album_target(
                self.sandbox,
                private_parent_raw,
                private_folder_raw,
                private_hide_dot,
            )
            private_parent, _ = self.sandbox.normalize_logical_and_host_path(private_parent_raw)
            private_folder = private_folder_raw
            private_effective_path = eff_logical
            _ = eff_name

        dir_preset = str(payload.get("dirPreset") or "album_flat").strip()
        if dir_preset not in VALID_DIR_PRESETS:
            raise MiCloudError("TASK_INVALID_PRESET", "无效的目录结构预设", 400)

        schedule = str(payload.get("schedule") or "manual").strip()
        if schedule not in VALID_SCHEDULES:
            raise MiCloudError("TASK_INVALID_SCHEDULE", "无效的定时策略", 400)

        daily_time = str(payload.get("dailyTime") or "03:00").strip()
        if schedule == "daily" and not _HHMM_RE.fullmatch(daily_time):
            raise MiCloudError("TASK_INVALID_TIME", "每日执行时间格式须为 HH:MM", 400)

        try:
            speed_limit = int(payload.get("speedLimitKBps") or 0)
        except (TypeError, ValueError) as exc:
            raise MiCloudError("TASK_INVALID_SPEED", "限速值须为非负整数（KB/s）", 400) from exc
        if speed_limit < 0 or speed_limit > 1048576:
            raise MiCloudError("TASK_INVALID_SPEED", "限速值范围为 0 至 1048576 KB/s", 400)

        exif_backfill = bool(payload.get("exifBackfillJpeg", False))
        enabled = bool(payload.get("enabled", True))

        with self._lock:
            if is_new:
                task_id = f"task_{uuid.uuid4().hex[:10]}"
                prev = {}
            else:
                if task_id not in self._tasks:
                    raise MiCloudError("TASK_NOT_FOUND", "要更新的备份任务不存在", 404)
                prev = self._tasks[task_id]
                prev_aid = str(prev.get("accountId") or "")
                if prev_aid != account_id and prev_aid in self._accounts_meta:
                    raise MiCloudError("TASK_ACCOUNT_IMMUTABLE", "编辑已有备份任务时不支持更换所属小米账号", 400)
            self._tasks[task_id] = {
                "id": task_id,
                "name": name,
                "accountId": account_id,
                "taskType": "gallery",
                "targetDir": target_dir,
                "selectedAlbumIds": sorted(set(selected_albums)),
                "selectedSharedAlbumIds": sorted(set(selected_shared)),
                "includePrivateAlbum": include_private,
                "privateParentPath": private_parent,
                "privateFolderName": private_folder,
                "privateHideDot": private_hide_dot,
                "privateEffectivePath": private_effective_path,
                "dirPreset": dir_preset,
                "schedule": schedule,
                "dailyTime": daily_time,
                "speedLimitKBps": speed_limit,
                "exifBackfillJpeg": exif_backfill,
                "enabled": enabled,
                "lastRunAt": prev.get("lastRunAt"),
                "lastRunStatus": prev.get("lastRunStatus", ""),
                "lastRunMessage": prev.get("lastRunMessage", ""),
                "createdAt": prev.get("createdAt") or _now_ts(),
                "updatedAt": _now_ts(),
            }
            self._save_config_locked()
            view = self._public_task_view(task_id)
        return {"task": view, "privateEffectivePath": private_effective_path}

    def delete_task(self, task_id: str, *, wait_timeout: float = 15.0) -> dict[str, Any]:
        with self._lock:
            if task_id not in self._tasks:
                raise MiCloudError("TASK_NOT_FOUND", "备份任务不存在", 404)
        self.stop_task(task_id)
        if not self._wait_task_idle(task_id, timeout=wait_timeout):
            raise MiCloudError("TASK_STOPPING", "任务正在停止中，请稍后重试", 409)
        with self._lock:
            with self._queue_cond:
                if self._active_job is not None and self._active_job["taskId"] == task_id:
                    raise MiCloudError("TASK_STOPPING", "任务正在停止中，请稍后重试", 409)
                self._queue = collections.deque(j for j in self._queue if j["taskId"] != task_id)
                task = self._tasks.pop(task_id, None)
            if task is None:
                raise MiCloudError("TASK_NOT_FOUND", "备份任务不存在", 404)
            account_id = str(task.get("accountId") or "")
            if account_id in self._accounts_meta:
                try:
                    self._get_ledger(account_id).delete_task_records(task_id)
                except Exception:
                    pass
            self._save_config_locked()
        return {"deleted": True}

    def list_failed_items(self, task_id: str) -> dict[str, Any]:
        with self._lock:
            task = self._tasks.get(task_id)
            if not task:
                raise MiCloudError("TASK_NOT_FOUND", "备份任务不存在", 404)
            account_id = str(task["accountId"])
        items = self._get_ledger(account_id).list_failed_items(task_id, include_payload=False)
        return {"taskId": task_id, "items": items}

    def clear_failed_items(self, task_id: str) -> dict[str, Any]:
        with self._lock:
            task = self._tasks.get(task_id)
            if not task:
                raise MiCloudError("TASK_NOT_FOUND", "备份任务不存在", 404)
            account_id = str(task["accountId"])
        removed = self._get_ledger(account_id).clear_failed_items(task_id)
        return {"cleared": removed}

    def list_runs(self, *, task_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        with self._lock:
            account_ids = list(self._accounts_meta.keys())
        for aid in account_ids:
            try:
                rows.extend(self._get_ledger(aid).list_runs(task_id=task_id, limit=limit))
            except Exception:
                continue
        rows.sort(key=lambda r: r.get("startedAt", 0), reverse=True)
        return rows[: max(1, min(int(limit), 200))]

    # ------------------------------------------------------------------
    # Global Serial Queue & Execution
    # ------------------------------------------------------------------

    def enqueue_task(self, task_id: str, *, mode: str = "sync", trigger_type: str = "manual") -> dict[str, Any]:
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise MiCloudError("TASK_NOT_FOUND", "备份任务不存在", 404)
            account_id = str(task.get("accountId") or "")
            if account_id not in self._accounts_meta:
                raise MiCloudError(
                    "ACCOUNT_NOT_FOUND",
                    "该任务所属小米账号已移除，请先编辑任务重新绑定账号",
                    404,
                )
            with self._queue_cond:
                if self._active_job is not None and self._active_job["taskId"] == task_id:
                    return {"queued": False, "alreadyRunning": True, "taskId": task_id}
                if any(j["taskId"] == task_id for j in self._queue):
                    return {"queued": False, "alreadyQueued": True, "taskId": task_id}
                self._queue.append(
                    {"taskId": task_id, "accountId": account_id, "mode": mode, "triggerType": trigger_type}
                )
                self._queue_cond.notify_all()
        return {"queued": True, "taskId": task_id, "mode": mode}

    def stop_task(self, task_id: str) -> dict[str, Any]:
        stopped = False
        with self._queue_cond:
            kept = collections.deque(j for j in self._queue if j["taskId"] != task_id)
            if len(kept) != len(self._queue):
                self._queue = kept
                stopped = True
            if self._active_job is not None and self._active_job["taskId"] == task_id:
                self._active_job["cancel"].set()
                stopped = True
        return {"stopped": stopped}

    def run_next_job_sync(self) -> bool:
        """Execute a single queued job synchronously (used by worker thread and tests)."""
        with self._queue_cond:
            if not self._queue or self._active_job is not None:
                return False
            job = self._queue.popleft()
            cancel_ev = threading.Event()
            self._active_job = {
                "taskId": job["taskId"],
                "accountId": str(job.get("accountId") or ""),
                "mode": job["mode"],
                "triggerType": job["triggerType"],
                "cancel": cancel_ev,
                "progress": {
                    "phase": "preparing",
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
        try:
            self._execute_job(job["taskId"], job["mode"], job["triggerType"], cancel_ev)
        finally:
            with self._queue_cond:
                self._active_job = None
                self._queue_cond.notify_all()
        return True

    def _update_progress(self, **kwargs: Any) -> None:
        with self._queue_cond:
            if self._active_job is not None:
                self._active_job["progress"].update(kwargs)

    def _process_single_item(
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
        def _emit_item_progress(
            *,
            phase: str | None = None,
            current_file: str | None = None,
            bytes_val: int | None = None,
            file_bytes: int = 0,
            file_total: int = 0,
        ) -> None:
            processed_now = stats["downloaded"] + stats["skipped"] + stats["failed"]
            payload: dict[str, Any] = {
                "downloaded": stats["downloaded"],
                "skipped": stats["skipped"],
                "failed": stats["failed"],
                "processed": processed_now,
                "totalItems": total_items,
                "percent": _compute_progress_percent(
                    processed_now,
                    total_items,
                    current_file_bytes=file_bytes,
                    current_file_total=file_total,
                    allow_complete=allow_complete,
                ),
            }
            if phase is not None:
                payload["phase"] = phase
            if current_file is not None:
                payload["currentFile"] = current_file
            if bytes_val is not None:
                payload["bytes"] = bytes_val
            self._update_progress(**payload)

        task_id = str(task["id"])
        item_id = str(item.get("id") or item.get("sharedGalleryId") or "").strip()
        if not item_id:
            return
        if ledger.is_item_synced(task_id, item_id):
            stats["skipped"] += 1
            _emit_item_progress()
            return

        file_name = sanitize_media_filename(
            str(item.get("fileName") or ""),
            item_id,
            str(item.get("mimeType") or ""),
        )
        date_taken_raw = item.get("dateTaken")
        date_taken_ms = int(date_taken_raw) if isinstance(date_taken_raw, (int, float)) and date_taken_raw > 0 else 0
        raw_size = item.get("size")
        item_total_bytes = (
            int(raw_size)
            if isinstance(raw_size, (int, float)) and not isinstance(raw_size, bool) and raw_size > 0
            else 0
        )
        _emit_item_progress(phase="downloading", current_file=file_name)

        if album_id == PRIVATE_ALBUM_ID:
            priv_parent_logical, _ = self.sandbox.normalize_logical_and_host_path(str(task["privateParentPath"]))
            _, target_logical, target_host = validate_private_album_target(
                self.sandbox,
                priv_parent_logical,
                str(task["privateFolderName"]),
                bool(task.get("privateHideDot", True)),
            )
            dest_dir = target_host
            rel_path_display = f"{target_logical}/{file_name}"

            def _ensure_dir() -> Path:
                self.sandbox.ensure_host_dir(priv_parent_logical, validate_new_segments=True)
                _, resolved = self.sandbox.ensure_host_dir(target_logical, validate_new_segments=False)
                return resolved
        else:
            root_logical, _ = self.sandbox.normalize_logical_and_host_path(str(task["targetDir"]))
            alb_dir = sanitize_album_dir_name(album_names.get(album_id, f"相册_{album_id[-6:]}"), album_id)
            rel_parts = compute_target_rel_path(str(task.get("dirPreset") or "album_flat"), alb_dir, file_name, date_taken_ms)
            dir_parts = rel_parts[:-1]
            dest_logical = f"{root_logical.rstrip('/')}/{'/'.join(dir_parts)}" if dir_parts else root_logical
            _, dest_dir = self.sandbox.normalize_logical_and_host_path(dest_logical)
            rel_path_display = "/".join(rel_parts)

            def _ensure_dir() -> Path:
                _, resolved = self.sandbox.ensure_host_dir(dest_logical, validate_new_segments=True)
                return resolved

        known_disk_sha1s = ledger.find_known_disk_sha1s(item_id)
        last_exc: Exception | None = None
        for attempt in range(1, MAX_ITEM_ATTEMPTS + 1):
            if cancel_event.is_set():
                raise TaskCancelledError("任务已停止")
            in_flight_lock = threading.Lock()
            in_flight_bytes = 0

            def _on_chunk_bytes(delta: int) -> None:
                nonlocal in_flight_bytes
                with in_flight_lock:
                    in_flight_bytes += int(delta)
                    cur = in_flight_bytes
                _emit_item_progress(
                    bytes_val=stats["bytes"] + cur,
                    file_bytes=cur,
                    file_total=item_total_bytes,
                )

            try:
                res = download_and_decrypt_item(
                    client,
                    item,
                    is_shared=is_shared,
                    gallery_keys=gallery_keys,
                    sandbox=self.sandbox,
                    dest_dir=dest_dir,
                    final_filename=file_name,
                    ensure_dest_dir=_ensure_dir,
                    speed_limit_kbps=int(task.get("speedLimitKBps") or 0),
                    exif_backfill_jpeg=bool(task.get("exifBackfillJpeg", False)),
                    cancel_event=cancel_event,
                    on_bytes=_on_chunk_bytes,
                    known_disk_sha1s=known_disk_sha1s,
                )
                actual_name = str(res.get("fileName") or file_name)
                if actual_name != file_name and "/" in rel_path_display:
                    actual_rel_path = f"{rel_path_display.rsplit('/', 1)[0]}/{actual_name}"
                else:
                    actual_rel_path = actual_name if actual_name != file_name else rel_path_display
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
                    date_taken_ms=date_taken_ms,
                )
                if res["status"] == "downloaded":
                    stats["downloaded"] += 1
                    stats["bytes"] += int(res["bytes"])
                else:
                    stats["skipped"] += 1
                _emit_item_progress(bytes_val=stats["bytes"])
                return
            except ItemDeletedOnCloudError:
                ledger.remove_failed_item(task_id, item_id)
                stats["skipped"] += 1
                _emit_item_progress()
                return
            except (TaskCancelledError, E2eeError) as exc:
                if isinstance(exc, E2eeError) and exc.code == "E2EE_UNLOCK_REQUIRED":
                    raise
                if isinstance(exc, TaskCancelledError):
                    raise
                last_exc = exc
                break
            except MiCloudError as exc:
                if exc.code == "AUTH_EXPIRED":
                    raise
                last_exc = exc
            except SecurityBoundaryError:
                raise
            except Exception as exc:
                last_exc = exc
            _emit_item_progress(bytes_val=stats["bytes"])
            if attempt < MAX_ITEM_ATTEMPTS and self._retry_backoff_sec > 0:
                cancel_event.wait(self._retry_backoff_sec * attempt)

        stats["failed"] += 1
        _emit_item_progress()
        ledger.record_failed_item(
            task_id=task_id,
            item_id=item_id,
            album_id=album_id,
            is_shared=is_shared,
            file_name=file_name,
            error_code=getattr(last_exc, "code", "DOWNLOAD_FAILED"),
            error_message=str(last_exc or "下载失败"),
            attempts=MAX_ITEM_ATTEMPTS,
            item_json=json.dumps(item, ensure_ascii=False),
        )

    def _execute_job(self, task_id: str, mode: str, trigger_type: str, cancel_event: threading.Event) -> None:
        with self._lock:
            task = dict(self._tasks.get(task_id) or {})
            account_id = str(task.get("accountId") or "")
            if not task or account_id not in self._accounts_meta:
                return
        run_id = f"run_{uuid.uuid4().hex[:12]}"
        ledger = self._get_ledger(account_id)
        ledger.record_run_start(
            run_id=run_id,
            task_id=task_id,
            account_id=account_id,
            task_name=str(task.get("name") or ""),
            trigger_type=trigger_type,
        )
        stats = {"downloaded": 0, "skipped": 0, "failed": 0, "bytes": 0}
        status = "succeeded"
        message = ""

        try:
            self.sandbox.ensure_pool_ready()
            client = self._get_client(account_id)
            client.send_auto_renewal()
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

            if mode == "retry_failed":
                failed_rows = ledger.list_failed_items(task_id, include_payload=True, limit=500)
                total_items = len(failed_rows)
                self._update_progress(
                    phase="downloading" if total_items > 0 else "preparing",
                    processed=0,
                    totalItems=total_items,
                    percent=0.0 if total_items > 0 else 100.0,
                )
                for row in failed_rows:
                    if cancel_event.is_set():
                        raise TaskCancelledError("任务已停止")
                    try:
                        item = json.loads(row["itemJson"])
                    except ValueError:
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
                selected_personal = set(task.get("selectedAlbumIds") or [])
                selected_personal.discard(PRIVATE_ALBUM_ID)
                if task.get("includePrivateAlbum"):
                    selected_personal.add(PRIVATE_ALBUM_ID)
                personal_targets = sorted(selected_personal)
                shared_targets = [str(sid) for sid in (task.get("selectedSharedAlbumIds") or [])]
                total_items: int | None = None
                if all(ledger.get_cursor(task_id, a) == "0" for a in personal_targets):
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
                    percent=_compute_progress_percent(0, total_items, allow_complete=False) if total_items is not None else None,
                )
                for t_idx, alb_id in enumerate(personal_targets):
                    is_last_target = (t_idx == len(personal_targets) - 1) and not shared_targets
                    sync_tag = ledger.get_cursor(task_id, alb_id)
                    for batch, next_tag, last_page in iter_all_items_batches(
                        client,
                        album_id=alb_id,
                        sync_tag=sync_tag,
                        limit=100,
                        cancel_event=cancel_event,
                    ):
                        eligible = [it for it in batch if it.get("status") in (None, "custom")]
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
                        ledger.set_cursor(task_id, alb_id, next_tag)

                for shared_id in shared_targets:
                    for batch in iter_shared_album_items(client, shared_id, cancel_event=cancel_event):
                        processed_now = stats["downloaded"] + stats["skipped"] + stats["failed"]
                        if total_items is not None:
                            total_items = max(total_items, processed_now + len(batch))
                        self._update_progress(
                            totalItems=total_items,
                            percent=_compute_progress_percent(
                                processed_now,
                                total_items,
                                allow_complete=False,
                            ),
                        )
                        for item in batch:
                            if cancel_event.is_set():
                                raise TaskCancelledError("任务已停止")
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
            message = f"任务已停止：已完成 {stats['downloaded']}，跳过 {stats['skipped']}"
        except E2eeError as exc:
            status = "e2ee_required" if exc.code == "E2EE_UNLOCK_REQUIRED" else "failed"
            message = str(exc)
        except MiCloudError as exc:
            status = "auth_expired" if exc.code == "AUTH_EXPIRED" else "failed"
            message = str(exc)
            if exc.code == "AUTH_EXPIRED":
                with self._lock:
                    if account_id in self._accounts_meta:
                        self._accounts_meta[account_id]["status"] = "auth_expired"
                        self._accounts_meta[account_id]["lastError"] = message
                        self._save_config_locked()
        except SecurityBoundaryError as exc:
            status = "failed"
            message = str(exc)
        except Exception as exc:
            status = "failed"
            message = f"备份异常中止：{type(exc).__name__}"
            self._log(logging.ERROR, "task_run_exception", task_id=task_id, exc_type=type(exc).__name__)

        try:
            ledger.record_run_finish(
                run_id=run_id,
                status=status,
                downloaded_count=stats["downloaded"],
                skipped_count=stats["skipped"],
                failed_count=stats["failed"],
                bytes_transferred=stats["bytes"],
                message=message,
            )
        except sqlite3.Error as exc:
            self._log(logging.WARNING, "run_finish_ledger_error", task_id=task_id, exc_type=type(exc).__name__)
        with self._lock:
            if task_id in self._tasks:
                self._tasks[task_id]["lastRunAt"] = _now_ts()
                self._tasks[task_id]["lastRunStatus"] = status
                self._tasks[task_id]["lastRunMessage"] = message
                self._save_config_locked()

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
                    except MiCloudError:
                        continue

    def close(self) -> None:
        self._stop_event.set()
        self._qr_manager.close()
        with self._queue_cond:
            if self._active_job is not None:
                self._active_job["cancel"].set()
            self._queue.clear()
            self._queue_cond.notify_all()
        with self._lock:
            for ledger in self._ledgers.values():
                ledger.close()
            self._ledgers.clear()

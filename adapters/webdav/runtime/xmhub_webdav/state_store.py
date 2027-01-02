"""Connection, secret, and state persistence plus directory browsing for WebDAV File Bridge."""

from __future__ import annotations

import copy
import json
import os
import secrets
import tempfile
import threading
import time
from collections.abc import Callable
from http import HTTPStatus
from pathlib import Path
from typing import Any

from hub.security import (
    DataPoolSandbox,
    SecurityBoundaryError,
    atomic_write_private_json,
    ensure_private_dir,
    read_private_json,
    read_regular_file_bytes,
    resolve_data_owner_ids,
    validate_subfolder_name,
)

try:
    from hub import log_utils as _log_utils
except ImportError:  # pragma: no cover - isolated tests without hub.log_utils
    _log_utils = None

from .rclone_runner import (
    _default_rclone_runner,
    _webdav_origin_id,
    normalize_remote_dav_path,
    validate_remote_webdav_url,
)
from .webdav_cloud import (
    CLOUD_SITES,
    DAV_PROVIDERS,
    OAUTH_OPTIONS,
    account_config,
    invalid_account,
    parse_account,
    refreshed_account,
    token_expiry,
)
from .webdav_remote import WebdavRemote
from .webdav_share import WebdavShare


def _log(level: int, event: str, *, persist: bool = False, **fields: Any) -> None:
    if _log_utils is None:
        return
    try:
        logger = _log_utils.get_service_logger("webdav")
        _log_utils.log_event(logger, level, event, persist=persist, **fields)
    except Exception:
        pass


SCHEDULE_LABELS: dict[str, str] = {
    "manual": "仅手动触发",
    "15m": "每 15 分钟",
    "1h": "每 1 小时",
    "6h": "每 6 小时",
    "24h": "每 24 小时",
}
SCHEDULE_INTERVAL_SEC: dict[str, int] = {
    "15m": 900,
    "1h": 3600,
    "6h": 21600,
    "24h": 86400,
}
MAX_WEBDAV_STATE_JSON_BYTES = 16 * 1024 * 1024
MAX_WEBDAV_SECRETS_JSON_BYTES = 16 * 1024 * 1024


def _assert_bounded_private_json(payload: Any, *, max_bytes: int, label: str) -> None:
    encoded = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if len(encoded) > max_bytes:
        raise SecurityBoundaryError(
            "FILE_TOO_LARGE",
            f"WebDAV {label}序列化体积超出安全读写上限",
            int(HTTPStatus.BAD_REQUEST),
        )


def _write_bounded_private_json(path: Path, payload: Any, *, max_bytes: int, label: str) -> None:
    _assert_bounded_private_json(payload, max_bytes=max_bytes, label=label)
    atomic_write_private_json(path, payload, mode=0o600)



class WebdavStateStore:
    """Connection store, secret persistence, and remote directory browser."""

    def __init__(
        self,
        *,
        state_dir: Path,
        pool_mount: Path,
        owner_id: str = "u10001",
        rclone_bin: str = "/data/plugin/webdav/current/bin/rclone",
        rclone_runner: Callable[..., tuple[int, str, str]] = _default_rclone_runner,
        wall_clock: Callable[[], float] = time.time,
        auto_start_scheduler: bool = True,
        scheduler_poll_sec: float = 1.0,
        stall_timeout_sec: float = 300.0,
        require_pool_ready: bool = True,
        require_pool_mount: bool = False,
        mount_checker: Callable[[Path], bool] = os.path.ismount,
        max_state_bytes: int = MAX_WEBDAV_STATE_JSON_BYTES,
        max_secrets_bytes: int = MAX_WEBDAV_SECRETS_JSON_BYTES,
        free_space_reader: Callable[[Path], tuple[int, int] | None] | None = None,
        min_free_reserve_bytes: int | None = None,
    ) -> None:
        if max_state_bytes <= 0 or max_secrets_bytes <= 0:
            raise ValueError("max_state_bytes and max_secrets_bytes must be positive integers")
        self.max_state_bytes = int(max_state_bytes)
        self.max_secrets_bytes = int(max_secrets_bytes)
        self.state_dir = ensure_private_dir(state_dir, mode=0o700)
        self.state_file = self.state_dir / "webdav-state.json"
        self.secrets_file = self.state_dir / "webdav-secrets.json"
        self.sandbox = DataPoolSandbox(
            pool_mount=pool_mount,
            owner_id=owner_id,
            require_ready=require_pool_ready,
            require_mount=require_pool_mount,
            mount_checker=mount_checker,
            free_space_reader=free_space_reader,
            min_free_reserve_bytes=min_free_reserve_bytes,
        )
        self.rclone_bin = rclone_bin
        self.rclone_runner = rclone_runner
        self.wall_clock = wall_clock
        self.scheduler_poll_sec = max(0.05, float(scheduler_poll_sec))
        self.stall_timeout_sec = max(0.05, float(stall_timeout_sec))
        self._lock = threading.RLock()
        self._running_task_ids: set[str] = set()
        self._worker_threads: set[threading.Thread] = set()
        self._active_procs_lock = threading.Lock()
        self._active_procs: set[Any] = set()
        self._stop_event = threading.Event()
        self._state = self._load_state()
        self._secrets, self._disk_secrets = self._load_secrets_for_state(self._state)
        self._scheduler_thread: threading.Thread | None = None
        self._sharing_lock = threading.RLock()
        self.share = WebdavShare(self.state_dir, self.sandbox, self.rclone_bin)
        self.remote = WebdavRemote(self.state_dir, str(Path(self.rclone_bin).with_name("frpc")), self.share.status)
        self.share.restore()
        if auto_start_scheduler:
            self._scheduler_thread = threading.Thread(
                target=self._scheduler_loop,
                name="webdav-sync-scheduler",
                daemon=True,
            )
            self._scheduler_thread.start()

    def close(self) -> None:
        self._stop_event.set()
        with self._sharing_lock:
            self.remote.close()
            self.share.close()
        with self._active_procs_lock:
            procs = list(self._active_procs)
        for proc in procs:
            try:
                if proc.poll() is None:
                    proc.terminate()
            except OSError:
                pass
        t = self._scheduler_thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2.0)
        with self._lock:
            workers = list(self._worker_threads)
        for wt in workers:
            if wt.is_alive() and wt is not threading.current_thread():
                wt.join(timeout=2.0)
        with self._active_procs_lock:
            remaining_procs = list(self._active_procs)
        for proc in remaining_procs:
            try:
                if proc.poll() is None:
                    proc.kill()
            except OSError:
                pass


    def configure_share(self, body: dict[str, Any]) -> dict[str, Any]:
        with self._sharing_lock:
            self.remote.suspend()
            try:
                return self.share.configure(body)
            finally:
                self.remote.tick()

    def configure_remote(self, body: dict[str, Any]) -> dict[str, Any]:
        with self._sharing_lock:
            return self.remote.configure(body)

    def _load_state(self) -> dict[str, Any]:
        loaded = read_private_json(
            self.state_file,
            default=None,
            max_bytes=self.max_state_bytes,
        )
        if isinstance(loaded, dict):
            now = int(self.wall_clock())
            tasks: list[dict[str, Any]] = []
            for raw_t in list(loaded.get("tasks") or []):
                if not isinstance(raw_t, dict):
                    continue
                t = dict(raw_t)
                if t.get("status") == "running":
                    t["status"] = "queued"
                    t["serverConfirmedCompleted"] = False
                    if not str(t.get("lastRunText") or "").strip() or "正在同步" in str(t.get("lastRunText") or ""):
                        t["lastRunText"] = "上次运行未完成 · 等待重新执行"
                t.pop("activeRunTarget", None)
                sched = str(t.get("schedule") or "manual")
                interval = SCHEDULE_INTERVAL_SEC.get(sched)
                if interval and not isinstance(t.get("nextRunAt"), (int, float)):
                    t["nextRunAt"] = now + interval
                tasks.append(t)
            return {
                "connections": list(loaded.get("connections") or []),
                "tasks": tasks,
            }
        return {
            "connections": [],
            "tasks": [],
        }

    def _load_secrets_for_state(
        self, state: dict[str, Any]
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        loaded = read_private_json(
            self.secrets_file,
            default={},
            max_bytes=self.max_secrets_bytes,
        )
        raw_disk: dict[str, Any] = {}
        if isinstance(loaded, dict):
            for k, v in loaded.items():
                if not isinstance(k, str):
                    continue
                if isinstance(v, dict):
                    raw_disk[k] = {
                        "origin": str(v.get("origin") or ""),
                        "password": str(v.get("password") or ""),
                    }
                elif isinstance(v, str):
                    raw_disk[k] = v

        active_secrets: dict[str, Any] = {}
        referenced_disk: dict[str, Any] = {}
        for conn in state.get("connections") or []:
            if not isinstance(conn, dict):
                continue
            cid = str(conn.get("id") or "")
            if not cid:
                continue
            ref = conn.get("secretRef")
            disk_key = str(ref) if isinstance(ref, str) and ref else cid
            if disk_key in raw_disk:
                val = raw_disk[disk_key]
                active_secrets[cid] = copy.deepcopy(val)
                referenced_disk[disk_key] = copy.deepcopy(val)

        if raw_disk != referenced_disk and self.secrets_file.exists():
            try:
                _write_bounded_private_json(
                    self.secrets_file,
                    referenced_disk,
                    max_bytes=self.max_secrets_bytes,
                    label="凭据存储",
                )
                raw_disk = referenced_disk
            except (OSError, SecurityBoundaryError):
                pass
        return active_secrets, raw_disk

    def _resolve_connection_secret_locked(self, conn: dict[str, Any]) -> str:
        entry = self._secrets.get(conn["id"])
        if isinstance(entry, dict):
            if entry.get("origin") == _webdav_origin_id(str(conn.get("url") or "")):
                return str(entry.get("password") or "")
            return ""
        if isinstance(entry, str):
            return entry
        return ""

    def _persist_locked(self) -> None:
        referenced_secrets: dict[str, Any] = {}
        for conn in self._state.get("connections", []):
            if not isinstance(conn, dict):
                continue
            cid = str(conn.get("id") or "")
            if cid in self._secrets:
                ref = conn.get("secretRef")
                disk_key = str(ref) if isinstance(ref, str) and ref else cid
                referenced_secrets[disk_key] = copy.deepcopy(self._secrets[cid])

        new_or_changed = {
            k: v
            for k, v in referenced_secrets.items()
            if self._disk_secrets.get(k) != v
        }
        staged_secrets = (
            {**self._disk_secrets, **new_or_changed}
            if new_or_changed
            else None
        )

        # Pre-validate all candidate files before replacing any persisted file on disk,
        # including the two-phase staged secrets payload that temporarily holds old + new secretRefs.
        if staged_secrets is not None:
            _assert_bounded_private_json(
                staged_secrets,
                max_bytes=self.max_secrets_bytes,
                label="凭据存储",
            )
        _assert_bounded_private_json(
            self._state,
            max_bytes=self.max_state_bytes,
            label="状态配置",
        )
        _assert_bounded_private_json(
            referenced_secrets,
            max_bytes=self.max_secrets_bytes,
            label="凭据存储",
        )

        if staged_secrets is not None:
            _write_bounded_private_json(
                self.secrets_file,
                staged_secrets,
                max_bytes=self.max_secrets_bytes,
                label="凭据存储",
            )
            self._disk_secrets = staged_secrets

        _write_bounded_private_json(
            self.state_file,
            self._state,
            max_bytes=self.max_state_bytes,
            label="状态配置",
        )

        if self._disk_secrets != referenced_secrets:
            try:
                _write_bounded_private_json(
                    self.secrets_file,
                    referenced_secrets,
                    max_bytes=self.max_secrets_bytes,
                    label="凭据存储",
                )
                self._disk_secrets = referenced_secrets
            except (OSError, SecurityBoundaryError):
                pass

    def _public_connection_view(self, conn: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": conn["id"],
            "name": conn["name"],
            "provider": conn.get("provider", "webdav"),
            "url": conn["url"],
            "username": conn.get("username", ""),
            "hasPassword": bool(self._resolve_connection_secret_locked(conn)),
        }

    @staticmethod
    def _format_route_summary(
        *,
        conn_name: str,
        nas_path: str,
        remote_path: str,
        direction: str,
    ) -> str:
        nas_ep = f"NAS ({nas_path})"
        rem_ep = f"{conn_name} ({remote_path})"
        if direction == "upload":
            return f"{nas_ep} → {rem_ep}"
        return f"{rem_ep} → {nas_ep}"

    def _build_next_target_locked(self, task: dict[str, Any]) -> dict[str, Any]:
        cid = str(task.get("connectionId") or "")
        conn = next((c for c in self._state.get("connections", []) if c.get("id") == cid), None)
        conn_name = str(conn.get("name") or "") if isinstance(conn, dict) else ""
        if not conn_name:
            conn_name = cid or "已移除连接"
        nas_path = str(task.get("nasPath") or "")
        remote_path = str(task.get("remotePath") or "")
        direction = str(task.get("direction") or "")
        return {
            "connectionId": cid,
            "connectionName": conn_name,
            "url": str(conn.get("url") or "") if isinstance(conn, dict) else "",
            "username": str(conn.get("username") or "") if isinstance(conn, dict) else "",
            "nasPath": nas_path,
            "remotePath": remote_path,
            "direction": direction,
            "routeSummaryText": self._format_route_summary(
                conn_name=conn_name,
                nas_path=nas_path,
                remote_path=remote_path,
                direction=direction,
            ),
        }

    def _compute_route_summary_locked(self, task: dict[str, Any]) -> str:
        return self._build_next_target_locked(task)["routeSummaryText"]

    def _public_task_view_locked(self, task: dict[str, Any]) -> dict[str, Any]:
        view = copy.deepcopy(task)
        view.setdefault("remoteKind", "directory")
        next_target = self._build_next_target_locked(task)
        view["nextTarget"] = next_target
        active_run = view.get("activeRunTarget")
        if view.get("status") == "running" and isinstance(active_run, dict):
            view["routeSummaryText"] = str(active_run.get("routeSummaryText") or next_target["routeSummaryText"])
        else:
            view.pop("activeRunTarget", None)
            view["routeSummaryText"] = next_target["routeSummaryText"]
        if not isinstance(view.get("lastExecution"), dict):
            view["lastExecution"] = None
        return view

    def update_readiness(self) -> tuple[bool, str]:
        with self._lock:
            running_tasks = bool(self._running_task_ids)
        with self._active_procs_lock:
            running_procs = bool(self._active_procs)
        if running_tasks or running_procs:
            return True, "正在执行 WebDAV 文件传输任务"
        return False, ""

    def list_connections(self) -> list[dict[str, Any]]:
        with self._lock:
            return [self._public_connection_view(c) for c in self._state["connections"]]

    def list_tasks(self) -> list[dict[str, Any]]:
        with self._lock:
            return [self._public_task_view_locked(t) for t in self._state["tasks"]]

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "ok": True,
                "poolReady": self.sandbox.is_pool_ready(),
                "connections": [self._public_connection_view(c) for c in self._state["connections"]],
                "tasks": [self._public_task_view_locked(t) for t in self._state["tasks"]],
                "nasDirectories": self.sandbox.list_directories(),
            }

    def upsert_connection(
        self,
        *,
        name: str,
        url: str = "",
        provider: str = "webdav",
        credential: str = "",
        username: str = "",
        password: str = "",
        connection_id: str | None = None,
    ) -> dict[str, Any]:
        cleaned_name = (name or "").strip()
        if (
            not cleaned_name
            or len(cleaned_name) > 80
            or any(ord(c) < 32 or ord(c) == 127 for c in cleaned_name)
        ):
            raise SecurityBoundaryError(
                "INVALID_CONNECTION_NAME",
                "连接名称长度需在 1 到 80 个字符之间且不得包含控制字符",
                int(HTTPStatus.BAD_REQUEST),
            )
        if not isinstance(username, str) or any(ord(c) < 32 or ord(c) == 127 for c in username):
            raise SecurityBoundaryError(
                "INVALID_CREDENTIALS",
                "远程 WebDAV 用户名不得包含控制字符",
                int(HTTPStatus.BAD_REQUEST),
            )
        if not isinstance(password, str) or any(ord(c) < 32 or ord(c) == 127 for c in password):
            raise SecurityBoundaryError(
                "INVALID_CREDENTIALS",
                "远程 WebDAV 密码不得包含控制字符",
                int(HTTPStatus.BAD_REQUEST),
            )
        if provider in DAV_PROVIDERS:
            valid_url = validate_remote_webdav_url(url)
        elif provider in CLOUD_SITES:
            valid_url = CLOUD_SITES[provider]
            if provider == "pikpak":
                if not username.strip() or (not connection_id and not password):
                    raise invalid_account("请填写 PikPak 用户名和密码")
                if password:
                    password = json.dumps({"password": password, "device_id": secrets.token_hex(16)})
            else:
                if not credential and not connection_id:
                    raise invalid_account("请粘贴已经完成授权的 rclone 网盘配置")
                username = ""
                password = json.dumps(parse_account(provider, credential)) if credential else ""
        else:
            raise invalid_account("不支持所选网盘类型")
        cleaned_user = username.strip()
        if len(cleaned_user) > 128:
            raise SecurityBoundaryError(
                "INVALID_CREDENTIALS",
                "远程 WebDAV 用户名长度不得超过 128 个字符",
                int(HTTPStatus.BAD_REQUEST),
            )

        new_origin = _webdav_origin_id(valid_url)
        with self._lock:
            if connection_id:
                target = next((c for c in self._state["connections"] if c["id"] == connection_id), None)
                if target is None:
                    raise SecurityBoundaryError(
                        "CONNECTION_NOT_FOUND",
                        "未找到指定的远程 WebDAV 连接",
                        int(HTTPStatus.NOT_FOUND),
                    )
                old_name = str(target.get("name") or "")
                if target.get("provider", "webdav") != provider:
                    raise invalid_account("更换网盘类型时请新建连接")
                old_url = str(target.get("url") or "")
                old_origin = _webdav_origin_id(old_url)
                old_user = str(target.get("username") or "")
                endpoint_changed = (old_url != valid_url) or (old_user != cleaned_user) or (
                    provider in OAUTH_OPTIONS and bool(credential)
                )
                had_secret = bool(self._resolve_connection_secret_locked(target))
                if old_origin != new_origin:
                    if (had_secret or cleaned_user) and not password:
                        raise SecurityBoundaryError(
                            "CREDENTIALS_REENTRY_REQUIRED",
                            "更改远程 WebDAV 协议、主机或端口时必须重新输入密码，禁止跨站点复用已保存凭据",
                            int(HTTPStatus.BAD_REQUEST),
                        )
                elif old_user != cleaned_user and had_secret and not password:
                    raise SecurityBoundaryError(
                        "CREDENTIALS_REENTRY_REQUIRED",
                        "更改远程 WebDAV 登录用户名时必须重新输入密码",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                prev_target = dict(target)
                had_prev_secret_key = connection_id in self._secrets
                prev_secret_val = (
                    dict(self._secrets[connection_id])
                    if isinstance(self._secrets.get(connection_id), dict)
                    else self._secrets.get(connection_id)
                )
                if old_origin != new_origin and not password:
                    target.pop("secretRef", None)
                    self._secrets.pop(connection_id, None)
                target["name"] = cleaned_name
                target["url"] = valid_url
                target["username"] = cleaned_user
                if password:
                    target["secretRef"] = f"sec-{secrets.token_hex(8)}"
                    self._secrets[connection_id] = {"origin": new_origin, "password": password}
                elif connection_id in self._secrets and not target.get("secretRef"):
                    target["secretRef"] = f"sec-{secrets.token_hex(8)}"
                prev_task_snaps: list[tuple[dict[str, Any], dict[str, Any]]] = []
                for task_item in self._state["tasks"]:
                    if isinstance(task_item, dict) and task_item.get("connectionId") == connection_id:
                        prev_task_snaps.append((task_item, copy.deepcopy(task_item)))
                        is_running = (
                            task_item.get("id") in self._running_task_ids
                            or task_item.get("status") == "running"
                        )
                        if endpoint_changed:
                            if not is_running and (
                                task_item.get("status") in ("completed", "failed")
                                or bool(task_item.get("serverConfirmedCompleted"))
                            ):
                                if not isinstance(task_item.get("lastExecution"), dict):
                                    old_route = self._format_route_summary(
                                        conn_name=old_name or connection_id,
                                        nas_path=str(task_item.get("nasPath") or ""),
                                        remote_path=str(task_item.get("remotePath") or ""),
                                        direction=str(task_item.get("direction") or ""),
                                    )
                                    task_item["lastExecution"] = {
                                        "connectionId": connection_id,
                                        "connectionName": old_name or connection_id,
                                        "url": old_url,
                                        "username": old_user,
                                        "nasPath": str(task_item.get("nasPath") or ""),
                                        "remotePath": str(task_item.get("remotePath") or ""),
                                        "direction": str(task_item.get("direction") or ""),
                                        "routeSummaryText": old_route,
                                        "status": str(task_item.get("status") or "completed"),
                                        "serverConfirmedCompleted": bool(
                                            task_item.get("serverConfirmedCompleted")
                                        ),
                                        "lastRunAt": task_item.get("lastRunAt"),
                                        "lastRunText": str(task_item.get("lastRunText") or ""),
                                    }
                                task_item["status"] = "queued"
                                task_item["serverConfirmedCompleted"] = False
                                task_item["lastRunText"] = f"连接目标已变更为 {cleaned_name} · 等待执行"
                        else:
                            # Display-name-only update: keep completion/running state live and update matching summaries
                            active_run = task_item.get("activeRunTarget")
                            if (is_running and isinstance(active_run, dict)
                                    and str(active_run.get("url") or "") == valid_url
                                    and str(active_run.get("username") or "") == cleaned_user):
                                active_run["connectionName"] = cleaned_name
                                active_run["routeSummaryText"] = self._format_route_summary(
                                    conn_name=cleaned_name,
                                    nas_path=str(active_run.get("nasPath") or ""),
                                    remote_path=str(active_run.get("remotePath") or ""),
                                    direction=str(active_run.get("direction") or ""),
                                )
                            last_exec = task_item.get("lastExecution")
                            if (
                                isinstance(last_exec, dict)
                                and str(last_exec.get("url") or "") == valid_url
                                and str(last_exec.get("username") or "") == cleaned_user
                                and task_item.get("status") in ("completed", "failed")
                            ):
                                last_exec["connectionName"] = cleaned_name
                                last_exec["routeSummaryText"] = self._format_route_summary(
                                    conn_name=cleaned_name,
                                    nas_path=str(last_exec.get("nasPath") or ""),
                                    remote_path=str(last_exec.get("remotePath") or ""),
                                    direction=str(last_exec.get("direction") or ""),
                                )

                        active_run_cur = task_item.get("activeRunTarget")
                        if is_running and isinstance(active_run_cur, dict):
                            task_item["routeSummaryText"] = str(active_run_cur.get("routeSummaryText") or "")
                        else:
                            task_item["routeSummaryText"] = self._compute_route_summary_locked(task_item)
                try:
                    self._persist_locked()
                except Exception:
                    target.clear()
                    target.update(prev_target)
                    for task_item, prev_snap in prev_task_snaps:
                        task_item.clear()
                        task_item.update(prev_snap)
                    if had_prev_secret_key:
                        self._secrets[connection_id] = prev_secret_val
                    else:
                        self._secrets.pop(connection_id, None)
                    raise
                return self._public_connection_view(target)

            cid = f"conn-{secrets.token_hex(6)}"
            conn: dict[str, Any] = {
                "id": cid,
                "name": cleaned_name,
                "provider": provider,
                "url": valid_url,
                "username": cleaned_user,
            }
            if password:
                conn["secretRef"] = f"sec-{secrets.token_hex(8)}"
                self._secrets[cid] = {"origin": new_origin, "password": password}
            self._state["connections"].append(conn)
            try:
                self._persist_locked()
            except Exception:
                self._state["connections"] = [c for c in self._state["connections"] if c["id"] != cid]
                self._secrets.pop(cid, None)
                raise
            return self._public_connection_view(conn)

    def delete_connection(self, *, connection_id: str) -> dict[str, Any]:
        with self._lock:
            in_use = any(t.get("connectionId") == connection_id for t in self._state["tasks"])
            if in_use:
                raise SecurityBoundaryError(
                    "CONNECTION_IN_USE",
                    "仍有同步任务引用该远程 WebDAV 连接，请先删除关联任务",
                    int(HTTPStatus.CONFLICT),
                )
            prev_conns = list(self._state["connections"])
            self._state["connections"] = [c for c in prev_conns if c["id"] != connection_id]
            if len(self._state["connections"]) == len(prev_conns):
                raise SecurityBoundaryError("CONNECTION_NOT_FOUND", "连接不存在", int(HTTPStatus.NOT_FOUND))
            had_prev_secret = connection_id in self._secrets
            prev_secret_val = (
                dict(self._secrets[connection_id])
                if isinstance(self._secrets.get(connection_id), dict)
                else self._secrets.get(connection_id)
            )
            self._secrets.pop(connection_id, None)
            try:
                self._persist_locked()
            except Exception:
                self._state["connections"] = prev_conns
                if had_prev_secret:
                    self._secrets[connection_id] = prev_secret_val
                raise
            return {"ok": True, "deletedConnectionId": connection_id}

    def _connection_snapshot_locked(self, conn: dict[str, Any]) -> dict[str, str]:
        return {**conn, "password": self._resolve_connection_secret_locked(conn)}

    def _run_connection(self, conn: dict[str, str], args: list[str], **options: Any) -> tuple[int, str, str]:
        provider = conn.get("provider", "webdav")
        kwargs = {"dav_url": conn["url"], "username": conn.get("username", ""), "password": conn["password"], **options}
        if provider in DAV_PROVIDERS:
            return self.rclone_runner(self.rclone_bin, args, **kwargs)

        # rclone rotates tokens in this account's config. The NAS-owner download
        # process needs access to this file, but never to the shared secrets store.
        with self._lock:
            current = next((entry for entry in self._state["connections"] if entry["id"] == conn["id"]), None)
            if current and current.get("secretRef") == conn.get("secretRef"):
                conn["password"] = self._resolve_connection_secret_locked(current)
        fields = json.loads(conn["password"])
        profile = {"type": provider, **fields}
        kwargs["password"] = profile.pop("password", "")
        with tempfile.TemporaryDirectory(prefix="xiaomi-webdav-account-") as tmp:
            config_path = Path(tmp) / "rclone.conf"
            config_path.write_text(account_config(profile), encoding="utf-8")
            config_path.chmod(0o600)
            kwargs.update(provider=provider, config_path=str(config_path))
            if provider == "pikpak" and not fields.get("token"):
                result = self.rclone_runner(self.rclone_bin, [
                    "config", "update", "remote", "config_refresh_token=true", "--no-output",
                ], **{**kwargs, "timeout_sec": 30})
                if result[0]:
                    return result
            download_root = options.get("download_data_root")
            if download_root is not None and os.name == "posix" and os.geteuid() == 0:
                owner_ids = resolve_data_owner_ids(download_root)
                if owner_ids is None:
                    return 1, "", "Cannot determine NAS file owner"
                os.chown(config_path, *owner_ids)
                os.chown(tmp, *owner_ids)
            result = self.rclone_runner(self.rclone_bin, args, **kwargs)
            rotated = refreshed_account(read_regular_file_bytes(config_path, max_bytes=131072).decode("utf-8"))
        if any(fields.get(k) != v for k, v in rotated.items()):
            with self._lock:
                entry = next((c for c in self._state["connections"] if c["id"] == conn["id"]), None)
                if entry and entry.get("secretRef") == conn.get("secretRef"):
                    secret = self._secrets[conn["id"]]
                    previous = secret["password"]
                    latest = json.loads(previous)
                    # Browsing and downloading can independently renew the same token.
                    for key, value in rotated.items():
                        if latest.get(key) == fields.get(key) or (
                            key == "token" and token_expiry(value) > token_expiry(latest.get(key, ""))
                        ):
                            latest[key] = value
                    secret["password"] = json.dumps(latest)
                    try:
                        self._persist_locked()
                    except Exception:
                        secret["password"] = previous
                        raise
        return result

    def list_remote_directories(
        self, *, connection_id: str, parent_path: str = "/", max_entries: int = 500,
    ) -> list[str]:
        return [item["path"] for item in self.list_remote_entries(
            connection_id=connection_id, parent_path=parent_path, directories_only=True, max_entries=max_entries,
        )]

    def list_remote_entries(
        self,
        *,
        connection_id: str,
        parent_path: str = "/",
        max_entries: int = 500,
        directories_only: bool = False,
    ) -> list[dict[str, Any]]:
        norm_parent = normalize_remote_dav_path(parent_path)
        bounded_limit = max(1, min(2000, int(max_entries)))
        with self._lock:
            conn = next((c for c in self._state["connections"] if c["id"] == connection_id), None)
            if conn is None:
                raise SecurityBoundaryError("CONNECTION_NOT_FOUND", "远程连接不存在", int(HTTPStatus.NOT_FOUND))
            snapshot = self._connection_snapshot_locked(conn)
        if snapshot.get("provider", "webdav") in DAV_PROVIDERS:
            snapshot["url"] = validate_remote_webdav_url(snapshot["url"], resolve_dns=True)

        # Use configured `remote:` env profile
        rclone_spec = f"remote:{norm_parent.lstrip('/')}"
        flags = ["--dirs-only"] if directories_only else []
        rc, out, _ = self._run_connection(
            snapshot, ["lsjson", *flags, "--no-modtime", "--no-mimetype", rclone_spec],
            timeout_sec=20.0,
        )
        if rc != 0:
            raise SecurityBoundaryError(
                "REMOTE_WEBDAV_ERROR",
                "读取远端文件列表失败，请检查地址、授权状态和读取权限",
                int(HTTPStatus.BAD_GATEWAY),
            )
        try:
            entries = json.loads(out) if out.strip() else []
        except ValueError as exc:
            raise SecurityBoundaryError(
                "REMOTE_WEBDAV_ERROR",
                "远端 WebDAV 返回的目录数据格式无效",
                int(HTTPStatus.BAD_GATEWAY),
            ) from exc
        if not isinstance(entries, list):
            raise SecurityBoundaryError(
                "REMOTE_WEBDAV_ERROR",
                "远端 WebDAV 返回的目录数据格式无效",
                int(HTTPStatus.BAD_GATEWAY),
            )
        items: dict[str, dict[str, Any]] = {}
        base = "" if norm_parent == "/" else norm_parent
        for item in entries:
            if not isinstance(item, dict):
                continue
            is_dir = bool(item.get("IsDir", directories_only))
            if directories_only and not is_dir:
                continue
            d_name = item.get("Name")
            if d_name is None and isinstance(item.get("Path"), str):
                d_name = item["Path"]
            if not isinstance(d_name, str):
                continue
            if (
                not d_name
                or not d_name.strip()
                or "/" in d_name
                or "\\" in d_name
                or any(ord(c) < 32 or ord(c) == 127 for c in d_name)
                or d_name in (".", "..")
            ):
                continue
            path = f"{base}/{d_name}"
            items[path] = {"name": d_name, "path": path, "isDir": is_dir, "size": item.get("Size", -1)}
            if len(items) >= bounded_limit:
                break
        return sorted(items.values(), key=lambda item: (not item["isDir"], item["path"]))

    def create_nas_subdirectory(self, *, parent_path: str, name: str) -> tuple[str, list[str]]:
        with self._lock:
            created = self.sandbox.create_subdirectory(parent_path, name)
            dirs = self.sandbox.list_directories(parent_path)
            return created, dirs

    def create_remote_subdirectory(self, *, connection_id: str, parent_path: str, name: str) -> str:
        validate_subfolder_name(name)
        norm_parent = normalize_remote_dav_path(parent_path)
        base = "" if norm_parent == "/" else norm_parent
        target_path = normalize_remote_dav_path(f"{base}/{name}")
        with self._lock:
            conn = next((c for c in self._state["connections"] if c["id"] == connection_id), None)
            if conn is None:
                raise SecurityBoundaryError("CONNECTION_NOT_FOUND", "远程连接不存在", int(HTTPStatus.NOT_FOUND))
            raw_url = str(conn["url"])
            if conn.get("provider", "webdav") not in DAV_PROVIDERS:
                raise SecurityBoundaryError("CLOUD_DOWNLOAD_ONLY", "网盘连接仅用于浏览和下载")
            user = str(conn.get("username") or "")
            pw = self._resolve_connection_secret_locked(conn)
        dav_url = validate_remote_webdav_url(raw_url, resolve_dns=True)

        rc, _, _ = self.rclone_runner(
            self.rclone_bin,
            ["mkdir", f"remote:{target_path.lstrip('/')}"],
            dav_url=dav_url,
            username=user,
            password=pw,
            timeout_sec=20.0,
        )
        if rc != 0:
            raise SecurityBoundaryError(
                "REMOTE_MKDIR_FAILED",
                "在远端 WebDAV 创建目录失败，请确认账号具备写入权限",
                int(HTTPStatus.BAD_GATEWAY),
            )
        return target_path

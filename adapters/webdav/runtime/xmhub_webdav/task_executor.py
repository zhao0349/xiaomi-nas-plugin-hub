"""Scheduled transfer task execution and WebdavBackend coordinator."""

from __future__ import annotations

import copy
import json
import logging
import secrets
import threading
from http import HTTPStatus
from pathlib import Path
from typing import Any

from hub.security import SecurityBoundaryError

from .rclone_runner import _default_rclone_runner, normalize_remote_dav_path, validate_remote_webdav_url
from .state_store import (
    SCHEDULE_INTERVAL_SEC,
    SCHEDULE_LABELS,
    WebdavStateStore,
    _log,
)
from .webdav_cloud import DAV_PROVIDERS, OAUTH_OPTIONS


class WebdavBackend(WebdavStateStore):
    """Zero-trust WebDAV server configuration, connection store, and bidirectional rclone sync manager."""

    def _scheduler_loop(self) -> None:
        while not self._stop_event.wait(self.scheduler_poll_sec):
            try:
                self.tick_scheduler()
                with self._sharing_lock:
                    if not self._stop_event.is_set():
                        self.share.tick()
                        self.remote.tick()
            except Exception:
                pass

    def create_task(
        self,
        *,
        name: str,
        direction: str,
        connection_id: str,
        nas_path: str,
        remote_path: str,
        schedule: str = "6h",
        remote_kind: str = "directory",
    ) -> dict[str, Any]:
        cleaned_name = (name or "").strip()
        if (
            not cleaned_name
            or len(cleaned_name) > 120
            or any(ord(c) < 32 or ord(c) == 127 for c in cleaned_name)
        ):
            raise SecurityBoundaryError(
                "INVALID_TASK_NAME",
                "任务名称长度需在 1 到 120 个字符之间且不得包含控制字符",
                int(HTTPStatus.BAD_REQUEST),
            )
        if direction not in ("upload", "download"):
            raise SecurityBoundaryError("INVALID_DIRECTION", "同步方向仅支持 upload 或 download", int(HTTPStatus.BAD_REQUEST))
        if schedule not in SCHEDULE_LABELS:
            raise SecurityBoundaryError("INVALID_SCHEDULE", "调度周期无效", int(HTTPStatus.BAD_REQUEST))

        self.sandbox.ensure_pool_ready()
        self.sandbox.normalize_logical_and_host_path(nas_path)
        norm_remote_path = normalize_remote_dav_path(remote_path)
        if remote_kind not in ("file", "directory") or (
            remote_kind == "file" and (direction != "download" or norm_remote_path == "/")
        ):
            raise SecurityBoundaryError("INVALID_REMOTE_KIND", "单文件下载需要指定远端文件路径", int(HTTPStatus.BAD_REQUEST))

        with self._lock:
            conn = next((c for c in self._state["connections"] if c["id"] == connection_id), None)
            if conn is None:
                raise SecurityBoundaryError(
                    "CONNECTION_NOT_FOUND",
                    "所选远程 WebDAV 连接不存在",
                    int(HTTPStatus.NOT_FOUND),
                )
            created_host_dirs: list[Path] = []
            if direction == "upload" and conn.get("provider", "webdav") not in DAV_PROVIDERS:
                raise SecurityBoundaryError("CLOUD_DOWNLOAD_ONLY", "网盘连接仅用于浏览和下载")
            if direction == "upload":
                norm_nas_path, _ = self.sandbox.require_existing_host_dir(nas_path)
            else:
                _, host_target = self.sandbox.normalize_logical_and_host_path(nas_path)
                rel_segs = host_target.relative_to(self.sandbox.data_root).parts
                probe = self.sandbox.data_root
                missing_segs: list[Path] = []
                for seg in rel_segs:
                    probe = probe / seg
                    if not probe.exists() and not probe.is_symlink():
                        missing_segs.append(probe)
                try:
                    norm_nas_path, _ = self.sandbox.ensure_host_dir(nas_path)
                except Exception:
                    for created_dir in reversed(missing_segs):
                        if created_dir.is_dir() and not created_dir.is_symlink():
                            try:
                                created_dir.rmdir()
                            except OSError:
                                pass
                    raise
                created_host_dirs = [d for d in missing_segs if d.is_dir() and not d.is_symlink()]
            nas_ep = f"NAS ({norm_nas_path})"
            rem_ep = f"{conn['name']} ({norm_remote_path})"
            route_text = f"{nas_ep} → {rem_ep}" if direction == "upload" else f"{rem_ep} → {nas_ep}"
            task_id = f"webdav-task-{secrets.token_hex(6)}"
            interval = SCHEDULE_INTERVAL_SEC.get(schedule)
            now = int(self.wall_clock())
            task = {
                "id": task_id,
                "name": cleaned_name,
                "direction": direction,
                "connectionId": connection_id,
                "nasPath": norm_nas_path,
                "remotePath": norm_remote_path,
                "remoteKind": remote_kind,
                "schedule": schedule,
                "scheduleLabel": SCHEDULE_LABELS[schedule],
                "nextRunAt": (now + interval) if interval else None,
                "routeSummaryText": route_text,
                "status": "queued",
                "serverConfirmedCompleted": False,
                "lastRunText": "已保存 · 等待计划周期触发" if interval else "已保存 · 等待手动执行",
            }
            self._state["tasks"].insert(0, task)
            try:
                self._persist_locked()
            except Exception:
                self._state["tasks"] = [t for t in self._state["tasks"] if t["id"] != task_id]
                for created_dir in reversed(created_host_dirs):
                    try:
                        if created_dir.is_dir() and not created_dir.is_symlink():
                            created_dir.rmdir()
                    except OSError:
                        pass
                raise
            return self._public_task_view_locked(task)

    @staticmethod
    def _is_schedule_due_locked(task: dict[str, Any], now_ts: int) -> bool:
        return (
            str(task.get("schedule") or "") in SCHEDULE_INTERVAL_SEC
            and isinstance(task.get("nextRunAt"), (int, float))
            and now_ts >= int(task["nextRunAt"])
        )

    def _prepare_task_run(
        self,
        task_id: str,
        *,
        raise_on_error: bool,
        scheduled: bool = False,
    ) -> tuple[dict[str, Any], Path, str, dict[str, str]] | None:
        raw_url = ""
        dav_url = ""
        dns_err: SecurityBoundaryError | None = None
        for _attempt in range(3):
            with self._lock:
                if self._stop_event.is_set():
                    if raise_on_error:
                        raise SecurityBoundaryError(
                            "SERVICE_STOPPING",
                            "WebDAV 服务正在停止，已拒绝启动新同步任务",
                            int(HTTPStatus.SERVICE_UNAVAILABLE),
                        )
                    return None
                task = next((t for t in self._state["tasks"] if t["id"] == task_id), None)
                if task is None:
                    if raise_on_error:
                        raise SecurityBoundaryError("TASK_NOT_FOUND", "同步任务不存在", int(HTTPStatus.NOT_FOUND))
                    return None
                if task_id in self._running_task_ids or task.get("status") == "running":
                    if raise_on_error:
                        raise SecurityBoundaryError("TASK_ALREADY_RUNNING", "该同步任务正在执行中", int(HTTPStatus.CONFLICT))
                    return None
                if scheduled and not self._is_schedule_due_locked(task, int(self.wall_clock())):
                    return None
                conn = next((c for c in self._state["connections"] if c["id"] == task["connectionId"]), None)
                if conn is None:
                    if scheduled:
                        interval = SCHEDULE_INTERVAL_SEC.get(str(task.get("schedule") or ""))
                        if interval:
                            task["nextRunAt"] = int(self.wall_clock()) + interval
                        task["status"] = "failed"
                        task["serverConfirmedCompleted"] = False
                        task["lastRunText"] = "关联的远程连接已被移除"
                        try:
                            self._persist_locked()
                        except Exception:
                            if raise_on_error:
                                raise
                    if raise_on_error:
                        raise SecurityBoundaryError("CONNECTION_NOT_FOUND", "关联的远程连接已被移除", int(HTTPStatus.CONFLICT))
                    return None
                raw_url = str(conn["url"])
                provider = conn.get("provider", "webdav")

            dns_err = None
            dav_url = ""
            try:
                dav_url = validate_remote_webdav_url(raw_url, resolve_dns=True) if provider in DAV_PROVIDERS else raw_url
            except SecurityBoundaryError as exc:
                dns_err = exc

            with self._lock:
                if self._stop_event.is_set():
                    if raise_on_error:
                        raise SecurityBoundaryError(
                            "SERVICE_STOPPING",
                            "WebDAV 服务正在停止，已拒绝启动新同步任务",
                            int(HTTPStatus.SERVICE_UNAVAILABLE),
                        )
                    return None
                task = next((t for t in self._state["tasks"] if t["id"] == task_id), None)
                if task is None:
                    if raise_on_error:
                        raise SecurityBoundaryError("TASK_NOT_FOUND", "同步任务不存在", int(HTTPStatus.NOT_FOUND))
                    return None
                if task_id in self._running_task_ids or task.get("status") == "running":
                    if raise_on_error:
                        raise SecurityBoundaryError("TASK_ALREADY_RUNNING", "该同步任务正在执行中", int(HTTPStatus.CONFLICT))
                    return None
                if scheduled and not self._is_schedule_due_locked(task, int(self.wall_clock())):
                    return None
                conn = next((c for c in self._state["connections"] if c["id"] == task["connectionId"]), None)
                if conn is None:
                    if scheduled:
                        interval = SCHEDULE_INTERVAL_SEC.get(str(task.get("schedule") or ""))
                        if interval:
                            task["nextRunAt"] = int(self.wall_clock()) + interval
                        task["status"] = "failed"
                        task["serverConfirmedCompleted"] = False
                        task["lastRunText"] = "关联的远程连接已被移除"
                        try:
                            self._persist_locked()
                        except Exception:
                            if raise_on_error:
                                raise
                    if raise_on_error:
                        raise SecurityBoundaryError("CONNECTION_NOT_FOUND", "关联的远程连接已被移除", int(HTTPStatus.CONFLICT))
                    return None
                if str(conn["url"]) != raw_url:
                    continue

                try:
                    if dns_err is not None:
                        raise dns_err
                    if str(task.get("direction")) == "upload":
                        _, host_nas_dir = self.sandbox.require_existing_host_dir(task["nasPath"])
                    else:
                        _, host_nas_dir = self.sandbox.ensure_host_dir(task["nasPath"])
                        if task.get("remoteKind") == "file":
                            filename = task["remotePath"].rsplit("/", 1)[1]
                            _, host_file = self.sandbox.normalize_logical_and_host_path(task["nasPath"] + "/" + filename)
                            if host_file.is_dir():
                                raise SecurityBoundaryError("TARGET_IS_DIRECTORY", "NAS 目标位置已有同名目录")
                        self.sandbox.assert_pool_space_available(0)
                except SecurityBoundaryError as exc:
                    if scheduled:
                        interval = SCHEDULE_INTERVAL_SEC.get(str(task.get("schedule") or ""))
                        if exc.code == "DATA_POOL_NOT_READY":
                            if interval:
                                task["nextRunAt"] = int(self.wall_clock()) + min(interval, 60)
                            task["status"] = "queued"
                            task["serverConfirmedCompleted"] = False
                            task["lastRunText"] = exc.message
                        elif exc.code in ("SOURCE_DIR_MISSING", "SOURCE_DIR_UNREADABLE"):
                            if interval:
                                task["nextRunAt"] = int(self.wall_clock()) + interval
                            task["status"] = "failed"
                            task["serverConfirmedCompleted"] = False
                            task["lastRunText"] = exc.message
                        else:
                            if interval:
                                task["nextRunAt"] = int(self.wall_clock()) + interval
                            task["status"] = "failed"
                            task["serverConfirmedCompleted"] = False
                            task["lastRunText"] = "同步预检未通过 · 请检查路径或远端连接配置"
                        try:
                            self._persist_locked()
                        except Exception:
                            if raise_on_error:
                                raise
                    if raise_on_error:
                        raise
                    return None

                user = str(conn.get("username") or "")
                snapshot = self._connection_snapshot_locked(conn)
                snapshot["url"] = dav_url
                remote_spec = f"remote:{task['remotePath'].lstrip('/')}"
                direction = str(task["direction"])
                prev_task = copy.deepcopy(task)
                active_target = {
                    "connectionId": str(conn["id"]),
                    "connectionName": str(conn["name"]),
                    "url": str(conn["url"]),
                    "username": user,
                    "nasPath": str(task["nasPath"]),
                    "remotePath": str(task["remotePath"]),
                    "direction": direction,
                    "routeSummaryText": self._format_route_summary(
                        conn_name=str(conn["name"]),
                        nas_path=str(task["nasPath"]),
                        remote_path=str(task["remotePath"]),
                        direction=direction,
                    ),
                }
                self._running_task_ids.add(task_id)
                try:
                    task["activeRunTarget"] = active_target
                    task["routeSummaryText"] = active_target["routeSummaryText"]
                    task["status"] = "running"
                    task["serverConfirmedCompleted"] = False
                    task["lastRunText"] = "正在同步 · 后台执行 rclone 传输中"
                    self._persist_locked()
                except Exception:
                    self._running_task_ids.discard(task_id)
                    task.clear()
                    task.update(prev_task)
                    if raise_on_error:
                        raise
                    return None
                return self._public_task_view_locked(task), host_nas_dir, remote_spec, snapshot

        if raise_on_error:
            raise SecurityBoundaryError(
                "CONNECTION_CHANGED",
                "远端 WebDAV 连接配置在任务准备期间发生变更，请重试",
                int(HTTPStatus.CONFLICT),
            )
        return None

    def _finish_prepared_task(
        self,
        *,
        task_id: str,
        host_nas_dir: Path,
        remote_spec: str,
        task_snapshot: dict[str, Any],
        connection: dict[str, str],
        raise_on_error: bool,
        scheduled: bool,
    ) -> dict[str, Any] | None:
        direction = task_snapshot["direction"]
        dav_url = connection["url"]
        user = connection.get("username", "")
        src, dst = (str(host_nas_dir), remote_spec) if direction == "upload" else (remote_spec, str(host_nas_dir))

        def _build_exec_record(
            task_ref: dict[str, Any],
            *,
            exec_status: str,
            confirmed: bool,
            now_ts: int,
            exec_text: str,
        ) -> tuple[dict[str, Any], bool]:
            active_target = task_ref.get("activeRunTarget")
            if not isinstance(active_target, dict):
                active_target = {
                    "connectionId": str(task_ref.get("connectionId") or ""),
                    "connectionName": str(task_ref.get("connectionId") or "已移除连接"),
                    "url": dav_url,
                    "username": user,
                    "nasPath": str(task_ref.get("nasPath") or ""),
                    "remotePath": str(task_ref.get("remotePath") or ""),
                    "direction": direction,
                    "routeSummaryText": str(task_ref.get("routeSummaryText") or ""),
                }
            cur_conn = next(
                (c for c in self._state["connections"] if c["id"] == task_ref.get("connectionId")),
                None,
            )
            target_matches = (
                isinstance(cur_conn, dict)
                and str(cur_conn.get("url") or "") == str(active_target.get("url") or "")
                and str(cur_conn.get("username") or "") == str(active_target.get("username") or "")
                and (connection.get("provider") not in OAUTH_OPTIONS
                     or cur_conn.get("secretRef") == connection.get("secretRef"))
            )
            record = {
                "connectionId": str(active_target.get("connectionId") or task_ref.get("connectionId") or ""),
                "connectionName": str(active_target.get("connectionName") or ""),
                "url": str(active_target.get("url") or dav_url),
                "username": str(active_target.get("username") or user),
                "nasPath": str(active_target.get("nasPath") or task_ref.get("nasPath") or ""),
                "remotePath": str(active_target.get("remotePath") or task_ref.get("remotePath") or ""),
                "direction": str(active_target.get("direction") or direction),
                "routeSummaryText": str(active_target.get("routeSummaryText") or ""),
                "status": exec_status,
                "serverConfirmedCompleted": confirmed,
                "lastRunAt": now_ts,
                "lastRunText": exec_text,
            }
            return record, target_matches

        try:
            runner_kwargs: dict[str, Any] = {"timeout_sec": self.stall_timeout_sec}
            if self.rclone_runner is _default_rclone_runner:
                # Both transfer directions access the user's local files.
                runner_kwargs["download_data_root"] = self.sandbox.data_root
                runner_kwargs["stop_event"] = self._stop_event
                runner_kwargs["active_procs"] = self._active_procs
                runner_kwargs["active_procs_lock"] = self._active_procs_lock
            try:
                if task_snapshot.get("remoteKind") == "file":
                    rc, raw, _ = self._run_connection(connection, ["lsjson", "--stat", src], timeout_sec=20.0)
                    if rc == 0 and json.loads(raw).get("IsDir") is False:
                        filename = task_snapshot["remotePath"].rsplit("/", 1)[1]
                        rc, _, _ = self._run_connection(connection, [
                            "copyto", "--links=false", src, str(host_nas_dir / filename),
                        ], **runner_kwargs)
                    else:
                        rc = 1
                else:
                    rc, _, _ = self._run_connection(connection, ["copy", "--links=false", src, dst], **runner_kwargs)
            except Exception:
                if raise_on_error:
                    with self._lock:
                        task_ref = next((t for t in self._state["tasks"] if t["id"] == task_id), None)
                        if task_ref is not None:
                            now = int(self.wall_clock())
                            interval = SCHEDULE_INTERVAL_SEC.get(str(task_ref.get("schedule") or ""))
                            if interval:
                                task_ref["nextRunAt"] = now + interval
                            exec_text = "同步失败 · 请核对远端 WebDAV 连通性或读写权限"
                            exec_rec, target_matches = _build_exec_record(
                                task_ref,
                                exec_status="failed",
                                confirmed=False,
                                now_ts=now,
                                exec_text=exec_text,
                            )
                            task_ref["lastExecution"] = exec_rec
                            task_ref.pop("activeRunTarget", None)
                            task_ref["lastRunAt"] = now
                            task_ref["serverConfirmedCompleted"] = False
                            if target_matches:
                                task_ref["status"] = "failed"
                                task_ref["lastRunText"] = exec_text
                            else:
                                task_ref["status"] = "queued"
                                task_ref["lastRunText"] = "旧目标同步失败 · 新目标等待执行"
                            task_ref["routeSummaryText"] = self._compute_route_summary_locked(task_ref)
                            try:
                                self._persist_locked()
                            except Exception:
                                pass
                    raise
                rc = 1

            with self._lock:
                task_ref = next((t for t in self._state["tasks"] if t["id"] == task_id), None)
                if task_ref is None:
                    if raise_on_error:
                        raise SecurityBoundaryError("TASK_NOT_FOUND", "同步任务不存在", int(HTTPStatus.NOT_FOUND))
                    return None
                prev_task_snap = copy.deepcopy(task_ref)
                now = int(self.wall_clock())
                if rc == 130 and self._stop_event.is_set():
                    task_ref.pop("activeRunTarget", None)
                    task_ref["status"] = "queued"
                    task_ref["serverConfirmedCompleted"] = False
                    task_ref["lastRunText"] = "服务正在停止 · 同步任务已安全中断，等待重新执行"
                    task_ref["routeSummaryText"] = self._compute_route_summary_locked(task_ref)
                    try:
                        self._persist_locked()
                    except Exception:
                        pass
                    if raise_on_error:
                        raise SecurityBoundaryError(
                            "SERVICE_STOPPING",
                            "WebDAV 服务正在停止，同步任务已安全中断",
                            int(HTTPStatus.SERVICE_UNAVAILABLE),
                        )
                    self._running_task_ids.discard(task_id)
                    return self._public_task_view_locked(task_ref)
                interval = SCHEDULE_INTERVAL_SEC.get(str(task_ref.get("schedule") or ""))
                if interval:
                    task_ref["nextRunAt"] = now + interval
                task_ref["lastRunAt"] = now
                if rc != 0:
                    exec_text = (
                        "同步中断 · 传输长时间无进展已中止"
                        if rc == 124
                        else "传输失败 · 请检查远端路径、授权状态和目标目录权限"
                    )
                    exec_rec, target_matches = _build_exec_record(
                        task_ref,
                        exec_status="failed",
                        confirmed=False,
                        now_ts=now,
                        exec_text=exec_text,
                    )
                    task_ref["lastExecution"] = exec_rec
                    task_ref.pop("activeRunTarget", None)
                    task_ref["serverConfirmedCompleted"] = False
                    if target_matches:
                        task_ref["status"] = "failed"
                        task_ref["lastRunText"] = exec_text
                    else:
                        task_ref["status"] = "queued"
                        task_ref["lastRunText"] = "旧目标同步失败 · 新目标等待执行"
                    task_ref["routeSummaryText"] = self._compute_route_summary_locked(task_ref)
                    try:
                        self._persist_locked()
                    except Exception:
                        task_ref.clear()
                        task_ref.update(prev_task_snap)
                        if interval:
                            task_ref["nextRunAt"] = now + interval
                        task_ref["lastRunAt"] = now
                        task_ref.pop("activeRunTarget", None)
                        task_ref["status"] = "failed"
                        task_ref["serverConfirmedCompleted"] = False
                        task_ref["lastRunText"] = "同步失败且状态写入失败 · 请检查宿主机存储空间"
                        task_ref["routeSummaryText"] = self._compute_route_summary_locked(task_ref)
                        if raise_on_error:
                            raise
                    _log(
                        logging.WARNING,
                        "webdav_task_failed",
                        task_id=task_id,
                        rc=rc,
                        scheduled=bool(scheduled),
                    )
                    if raise_on_error:
                        raise SecurityBoundaryError(
                            "RCLONE_SYNC_FAILED",
                            "WebDAV 同步传输失败，请检查远端节点与凭据设置",
                            int(HTTPStatus.BAD_GATEWAY),
                        )
                    self._running_task_ids.discard(task_id)
                    return self._public_task_view_locked(task_ref)

                exec_text = (
                    "计划周期完成 · rclone 双向比对校验通过"
                    if scheduled
                    else "刚刚完成 · rclone 双向比对校验通过"
                )
                exec_rec, target_matches = _build_exec_record(
                    task_ref,
                    exec_status="completed",
                    confirmed=True,
                    now_ts=now,
                    exec_text=exec_text,
                )
                task_ref["lastExecution"] = exec_rec
                task_ref.pop("activeRunTarget", None)
                if target_matches:
                    task_ref["status"] = "completed"
                    task_ref["serverConfirmedCompleted"] = True
                    task_ref["lastRunText"] = exec_text
                else:
                    task_ref["status"] = "queued"
                    task_ref["serverConfirmedCompleted"] = False
                    task_ref["lastRunText"] = "旧目标已完成同步 · 新目标等待执行"
                task_ref["routeSummaryText"] = self._compute_route_summary_locked(task_ref)
                try:
                    self._persist_locked()
                except Exception:
                    task_ref.clear()
                    task_ref.update(prev_task_snap)
                    if interval:
                        task_ref["nextRunAt"] = now + interval
                    task_ref["lastRunAt"] = now
                    task_ref.pop("activeRunTarget", None)
                    task_ref["status"] = "failed"
                    task_ref["serverConfirmedCompleted"] = False
                    task_ref["lastRunText"] = "同步结果写入状态失败 · 请检查宿主机存储空间"
                    task_ref["routeSummaryText"] = self._compute_route_summary_locked(task_ref)
                    if raise_on_error:
                        raise
                    self._running_task_ids.discard(task_id)
                    return self._public_task_view_locked(task_ref)
                self._running_task_ids.discard(task_id)
                _log(
                    logging.INFO,
                    "webdav_task_completed",
                    task_id=task_id,
                    scheduled=bool(scheduled),
                )
                return {"ok": True, "task": self._public_task_view_locked(task_ref)}
        finally:
            with self._lock:
                self._running_task_ids.discard(task_id)

    def _execute_task_sync(self, task_id: str, *, raise_on_error: bool, scheduled: bool = False) -> dict[str, Any] | None:
        prepared = self._prepare_task_run(task_id, raise_on_error=raise_on_error, scheduled=scheduled)
        if prepared is None:
            return None
        task_snapshot, host_nas_dir, remote_spec, connection = prepared
        return self._finish_prepared_task(
            task_id=task_id,
            host_nas_dir=host_nas_dir,
            remote_spec=remote_spec,
            task_snapshot=task_snapshot,
            connection=connection,
            raise_on_error=raise_on_error,
            scheduled=scheduled,
        )

    def _start_task_async(self, task_id: str, *, raise_on_error: bool, scheduled: bool = False) -> dict[str, Any] | None:
        prepared = self._prepare_task_run(task_id, raise_on_error=raise_on_error, scheduled=scheduled)
        if prepared is None:
            return None
        task_snapshot, host_nas_dir, remote_spec, connection = prepared

        def _worker() -> None:
            try:
                self._finish_prepared_task(
                    task_id=task_id,
                    host_nas_dir=host_nas_dir,
                    remote_spec=remote_spec,
                    task_snapshot=task_snapshot,
                    connection=connection,
                    raise_on_error=False,
                    scheduled=scheduled,
                )
            finally:
                with self._lock:
                    self._worker_threads.discard(threading.current_thread())

        worker = threading.Thread(
            target=_worker,
            name=f"webdav-task-{task_id}",
            daemon=True,
        )
        with self._lock:
            if self._stop_event.is_set():
                self._running_task_ids.discard(task_id)
                task_ref = next((t for t in self._state["tasks"] if t["id"] == task_id), None)
                if task_ref is not None:
                    task_ref.pop("activeRunTarget", None)
                    task_ref["status"] = "queued"
                    task_ref["serverConfirmedCompleted"] = False
                    task_ref["lastRunText"] = "服务已停止 · 等待下次执行"
                    task_ref["routeSummaryText"] = self._compute_route_summary_locked(task_ref)
                    try:
                        self._persist_locked()
                    except Exception:
                        pass
                if raise_on_error:
                    raise SecurityBoundaryError(
                        "SERVICE_STOPPING",
                        "WebDAV 服务正在停止，已拒绝启动新同步任务",
                        int(HTTPStatus.SERVICE_UNAVAILABLE),
                    )
                return None
            self._worker_threads.add(worker)
            try:
                worker.start()
            except Exception as exc:
                self._worker_threads.discard(worker)
                self._running_task_ids.discard(task_id)
                _log(
                    logging.ERROR,
                    "webdav_task_start_failed",
                    task_id=task_id,
                    scheduled=bool(scheduled),
                    exc_type=type(exc).__name__,
                )
                task_ref = next((t for t in self._state["tasks"] if t["id"] == task_id), None)
                if task_ref is not None:
                    task_ref.pop("activeRunTarget", None)
                    task_ref["status"] = "failed"
                    task_ref["serverConfirmedCompleted"] = False
                    task_ref["lastRunText"] = "同步启动失败 · 无法启动后台工作线程"
                    task_ref["routeSummaryText"] = self._compute_route_summary_locked(task_ref)
                    if scheduled:
                        interval = SCHEDULE_INTERVAL_SEC.get(str(task_ref.get("schedule") or ""))
                        if interval:
                            task_ref["nextRunAt"] = int(self.wall_clock()) + interval
                    try:
                        self._persist_locked()
                    except Exception:
                        pass
                if raise_on_error:
                    raise
                return None
        return {"ok": True, "accepted": True, "task": task_snapshot}

    def tick_scheduler(self) -> list[str]:
        now = int(self.wall_clock())
        with self._lock:
            due_ids = [
                str(t["id"])
                for t in self._state["tasks"]
                if str(t.get("id") or "") not in self._running_task_ids
                and t.get("status") != "running"
                and self._is_schedule_due_locked(t, now)
            ]
        triggered: list[str] = []
        for tid in due_ids:
            res = self._start_task_async(tid, raise_on_error=False, scheduled=True)
            if res is not None:
                triggered.append(tid)
        return triggered

    def run_or_delete_task(self, *, task_id: str, action: str) -> dict[str, Any]:
        if action not in ("run_now", "delete"):
            raise SecurityBoundaryError("INVALID_ACTION", "不支持的任务操作", int(HTTPStatus.BAD_REQUEST))
        if action == "delete":
            with self._lock:
                target = next((t for t in self._state["tasks"] if t["id"] == task_id), None)
                if target is None:
                    raise SecurityBoundaryError("TASK_NOT_FOUND", "同步任务不存在", int(HTTPStatus.NOT_FOUND))
                if task_id in self._running_task_ids or target.get("status") == "running":
                    raise SecurityBoundaryError(
                        "TASK_ALREADY_RUNNING",
                        "该同步任务正在后台执行中，请等待当前传输结束后再删除",
                        int(HTTPStatus.CONFLICT),
                    )
                prev_tasks = list(self._state["tasks"])
                self._state["tasks"] = [t for t in prev_tasks if t["id"] != task_id]
                try:
                    self._persist_locked()
                except Exception:
                    self._state["tasks"] = prev_tasks
                    raise
                return {"ok": True, "deletedTaskId": task_id}
        res = self._start_task_async(task_id, raise_on_error=True, scheduled=False)
        assert res is not None
        return res

"""Core DownloadBackend orchestrator combining family domain mixins."""

from __future__ import annotations

import copy
import json
import logging
import os
import shutil
import threading
import time
from collections.abc import Callable
from http import HTTPStatus
from pathlib import Path
from typing import Any

from hub.notification_reporter import HubNotificationReporter
from shared.plugin_runtime.operations import reconcile_interrupted_operations
from shared.plugin_runtime.sandbox import DataPoolSandbox
from shared.plugin_runtime.security_io import (
    SecurityBoundaryError,
    atomic_write_private_bytes,
    ensure_private_dir,
    read_private_json,
)

from .cancel_reconcile import DownloadCancelReconcileMixin
from .cleanup import DownloadCleanupMixin
from .driver_protocol import DownloadEngineDriver, build_default_download_driver
from .engine_ops import DownloadEngineOpsMixin
from .managed_engine import DownloadManagedEngineMixin
from .manifest import _format_bytes_compact
from .reconcile import DownloadReconcileMixin
from .task_create import DownloadTaskCreateMixin
from .task_mutate import DownloadTaskMutateMixin
from .validation import (
    DEFAULT_DOCKER_DAEMON_JSON,
    DEFAULT_IP_FORWARD_PROC,
    MAX_DOWNLOAD_STATE_BYTES,
    MAX_RETAINED_ENGINE_OPERATIONS,
    MAX_TASK_SNAPSHOT_BYTES,
    MAX_VERIFIED_MANIFEST_BYTES,
    PENDING_TAG_PREFIX,
    SAFE_TASK_ID_RE,
    VALID_DOWNLOAD_PROVIDERS,
    VALID_FILTERS,
    _default_speed_schedule,
    _default_sys_cmd_runner,
    _dl_log,
    _normalize_speed_schedule,
    _path_present,
    _safe_int,
    _validate_speed_schedule,
)

class DownloadBackend(
    DownloadCancelReconcileMixin,
    DownloadReconcileMixin,
    DownloadTaskCreateMixin,
    DownloadTaskMutateMixin,
    DownloadCleanupMixin,
    DownloadEngineOpsMixin,
    DownloadManagedEngineMixin,
):
    """Zero-trust download task & speed limit backend for `qbittorrent` or `motrix`."""

    def __init__(
        self,
        *,
        provider_id: str,
        state_dir: Path,
        pool_mount: Path,
        owner_id: str = "u10001",
        driver: DownloadEngineDriver | None = None,
        wall_clock: Callable[[], float] = time.time,
        require_pool_ready: bool = True,
        require_pool_mount: bool = False,
        mount_checker: Callable[[Path], bool] = os.path.ismount,
        start_reconciler: bool = False,
        reconcile_poll_sec: float = 2.0,
        docker_bin: str = "/data/docker/docker",
        iptables_bin: str = "/usr/sbin/iptables",
        ip_bin: str = "/usr/sbin/ip",
        engine_config_dir: Path | None = None,
        data_partition_probe_path: Path | None = None,
        nat_state_file: Path | None = None,
        docker_daemon_json: Path = DEFAULT_DOCKER_DAEMON_JSON,
        ip_forward_file: Path = DEFAULT_IP_FORWARD_PROC,
        cmd_runner: Callable[[list[str], float], tuple[int, str, str]] = _default_sys_cmd_runner,
        disk_usage_fn: Callable[[Path], Any] = shutil.disk_usage,
        http_long_op_wait_sec: float = 3.0,
        notification_reporter: HubNotificationReporter | None = None,
        engine_spec: dict[str, Any] | None = None,
    ) -> None:
        if provider_id not in VALID_DOWNLOAD_PROVIDERS:
            raise ValueError(f"Unsupported download provider: {provider_id!r}")
        self.provider_id = provider_id
        self._engine_spec_override = dict(engine_spec) if engine_spec is not None else None
        self.state_dir = ensure_private_dir(state_dir, mode=0o700)
        self.snapshots_dir = ensure_private_dir(self.state_dir / "snapshots", mode=0o700)
        self.verified_dir = ensure_private_dir(self.state_dir / "verified", mode=0o700)
        self.cleanup_manifests_dir = ensure_private_dir(self.state_dir / "cleanup_manifests", mode=0o700)
        self.state_file = self.state_dir / f"{provider_id}-state.json"
        self.managed_engine_meta_file = self.state_dir / "managed-engine.json"
        self.engine_config_dir = (
            engine_config_dir if engine_config_dir is not None else (self.state_dir / "engine-config")
        )
        self.data_partition_probe_path = (
            data_partition_probe_path if data_partition_probe_path is not None else self.state_dir
        )
        self.nat_state_file = (
            nat_state_file
            if nat_state_file is not None
            else (self.state_dir / "xiaomi-docker-bridge-nat.json")
        )
        self.docker_bin = docker_bin
        self.iptables_bin = iptables_bin
        self.ip_bin = ip_bin
        self.docker_daemon_json = docker_daemon_json
        self.ip_forward_file = ip_forward_file
        self.cmd_runner = cmd_runner
        self.disk_usage_fn = disk_usage_fn
        self.http_long_op_wait_sec = max(0.0, float(http_long_op_wait_sec))
        self._engine_mutation_lock = threading.Lock()
        self._engine_ops_lock = threading.Lock()
        self.wall_clock = wall_clock
        self.operations_state_file = self.state_dir / "operations-state.json"
        self._engine_operations: dict[str, dict[str, Any]] = {}
        self._engine_op_order: list[str] = []
        self._engine_op_events: dict[str, threading.Event] = {}
        self._engine_op_threads: set[threading.Thread] = set()
        self._owns_notifier = notification_reporter is None
        owner_label = "qBittorrent" if provider_id == "qbittorrent" else "Motrix"
        self._notifier = notification_reporter or HubNotificationReporter(provider_id, owner_label)
        interrupted_ids: list[str] = []
        reconciled_ops = reconcile_interrupted_operations(
            self.operations_state_file,
            wall_clock=self.wall_clock,
            max_records=MAX_RETAINED_ENGINE_OPERATIONS,
            interrupted_ids=interrupted_ids,
        )
        interrupted_id_set = set(interrupted_ids)
        for item in reconciled_ops:
            oid = item["operationId"]
            self._engine_operations[oid] = {
                **item,
                "status": item["operationStatus"],
                "createdAtMs": item["startedAtMs"],
                "errorMessage": item.get("error") or "",
            }
            self._engine_op_order.append(oid)
            if oid in interrupted_id_set:
                self._report_engine_op_notification(item)
        self.sandbox = DataPoolSandbox(
            pool_mount=pool_mount,
            owner_id=owner_id,
            require_ready=require_pool_ready,
            require_mount=require_pool_mount,
            mount_checker=mount_checker,
        )
        self.driver: DownloadEngineDriver = driver or build_default_download_driver(
            provider_id, state_dir=self.state_dir, engine_config_dir=self.engine_config_dir,
            host_data_root=self.sandbox.data_root,
        )
        self._lock = threading.RLock()
        self._mutation_gen = 0
        self._task_mutation_gen: dict[str, int] = {}
        self._reconcile_seq = 0
        self._task_reconcile_seq: dict[str, int] = {}
        self._last_list_reconcile_seq = 0
        self._engine_list_rev = 0
        self._last_list_rev = 0
        self._recent_deleted_engine_ids: dict[str, int] = {}
        self._last_prefetched_tasks: list[dict[str, Any]] | None = None
        self._stop_event = threading.Event()
        self._wake_reconciler = threading.Event()
        self._reconcile_poll_sec = max(0.02, float(reconcile_poll_sec))
        self._needs_persist_flush = False
        self._applied_speed_mode: str | None = None
        self._applied_speed_limits: tuple[int, int] | None = None
        self._speed_schedule_apply_error: str | None = None
        self._state = self._load_state()
        dirty_init = bool(self._state.pop("_promotedPendingSubmissions", False))
        if self._state.pop("_migratedLegacyState", False):
            dirty_init = True
        init_prev_state = copy.deepcopy(self._state)
        init_cleanup_ids: set[str] = set()
        if self._state.get("cancelledPending"):
            if self._resolve_active_pending_tasks_locked(cleanup_ids=init_cleanup_ids):
                dirty_init = True
            if self._reconcile_cancelled_pending_locked(cleanup_ids=init_cleanup_ids):
                dirty_init = True
        if self._state.get("pendingFileCleanup"):
            if self._reconcile_pending_file_cleanup_locked(cleanup_ids=init_cleanup_ids):
                dirty_init = True
        if dirty_init:
            try:
                self._persist_locked()
            except Exception:
                self._state = init_prev_state
            else:
                self._purge_task_artifacts_locked(init_cleanup_ids)
        if bool((self._state.get("speedSchedule") or {}).get("enabled")):
            try:
                self._apply_active_speed_schedule_locked(force=True)
            except Exception:
                _dl_log(self.provider_id, logging.WARNING, "speed_schedule_startup_apply_failed")
        self._reconciler_thread: threading.Thread | None = None
        if start_reconciler:
            if (
                self._state.get("cancelledPending")
                or self._state.get("pendingFileCleanup")
                or bool((self._state.get("speedSchedule") or {}).get("enabled"))
            ):
                self._wake_reconciler.set()
            self._reconciler_thread = threading.Thread(
                target=self._reconciler_loop,
                name=f"{provider_id}-pending-reaper",
                daemon=True,
            )
            self._reconciler_thread.start()

    def close(self) -> None:
        self._stop_event.set()
        self._wake_reconciler.set()
        if self._reconciler_thread is not None and self._reconciler_thread.is_alive():
            self._reconciler_thread.join(timeout=2.0)
        with self._engine_ops_lock:
            threads = list(self._engine_op_threads)
        cur = threading.current_thread()
        deadline = time.monotonic() + 2.0
        for t in threads:
            if t is cur:
                continue
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            if t.is_alive():
                t.join(timeout=rem)
        if self._owns_notifier:
            self._notifier.close(timeout=1.5)

    def _report_engine_op_notification(self, op_view: dict[str, Any] | None) -> None:
        if not op_view:
            return
        self._notifier.report_operation(
            op_view,
            id_prefix=f"{self.provider_id}:op",
            test_id="download-engine-operation-card",
        )

    def _reconciler_loop(self) -> None:
        while not self._stop_event.is_set():
            self._wake_reconciler.wait()
            if self._stop_event.is_set():
                return
            has_pending = False
            with self._lock:
                prev_state = copy.deepcopy(self._state)
                cleanup_ids: set[str] = set()
                try:
                    dirty_active = self._resolve_active_pending_tasks_locked(cleanup_ids=cleanup_ids)
                    dirty_cancel = self._reconcile_cancelled_pending_locked(cleanup_ids=cleanup_ids)
                    dirty_fcl = self._reconcile_pending_file_cleanup_locked(cleanup_ids=cleanup_ids)
                    if dirty_active or dirty_cancel or dirty_fcl:
                        self._persist_locked()
                except Exception:
                    self._state = prev_state
                else:
                    self._purge_task_artifacts_locked(cleanup_ids)
                if bool((self._state.get("speedSchedule") or {}).get("enabled")):
                    try:
                        self._apply_active_speed_schedule_locked()
                    except Exception:
                        _dl_log(self.provider_id, logging.WARNING, "speed_schedule_reconcile_failed")
                has_pending = bool(
                    self._state.get("cancelledPending")
                    or self._state.get("pendingFileCleanup")
                    or (self._state.get("speedSchedule") or {}).get("enabled")
                )
                if not has_pending:
                    self._wake_reconciler.clear()
            if has_pending:
                self._stop_event.wait(self._reconcile_poll_sec)

    def _task_snapshot_file(self, task_id: str) -> Path:
        if not SAFE_TASK_ID_RE.fullmatch(task_id):
            raise SecurityBoundaryError("INVALID_TASK_ID", "下载任务标识格式非法", int(HTTPStatus.BAD_REQUEST))
        return self.snapshots_dir / f"{task_id}.json"

    def _save_task_snapshot_locked(
        self,
        task_id: str,
        preexisting_entries: dict[str, list[int]],
        snapshot_complete: bool,
    ) -> None:
        snap_doc = {"complete": bool(snapshot_complete), "entries": preexisting_entries}
        encoded = (json.dumps(snap_doc, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        if len(encoded) > MAX_TASK_SNAPSHOT_BYTES:
            snap_doc = {"complete": False, "entries": {}}
            encoded = (json.dumps(snap_doc, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        atomic_write_private_bytes(self._task_snapshot_file(task_id), encoded, mode=0o600)

    def _load_task_snapshot_locked(self, task: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        task_id = str(task.get("id") or "")
        if SAFE_TASK_ID_RE.fullmatch(task_id):
            snap_path = self._task_snapshot_file(task_id)
            if _path_present(snap_path):
                try:
                    loaded = read_private_json(snap_path, default=None, max_bytes=MAX_TASK_SNAPSHOT_BYTES)
                    if isinstance(loaded, dict) and isinstance(loaded.get("entries"), dict):
                        return loaded["entries"], bool(loaded.get("complete", False))
                except SecurityBoundaryError:
                    return {}, False
        return {}, False

    def _unlink_unused_artifact(self, path: Path) -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            # No task refers to this artifact; startup will retry collection.
            _dl_log(self.provider_id, logging.WARNING, "task_artifact_cleanup_deferred",
                    artifact=path.parent.name, errno=exc.errno)

    def _delete_task_artifacts_locked(self, task_id: str) -> None:
        if SAFE_TASK_ID_RE.fullmatch(task_id):
            for path in (self._task_snapshot_file(task_id), self._task_verified_file(task_id),
                         self._task_cleanup_manifest_file(task_id)):
                self._unlink_unused_artifact(path)

    def _purge_task_artifacts_locked(self, task_ids: set[str]) -> None:
        if not task_ids:
            return
        retained_ids = (
            {str(t.get("id") or "") for t in (self._state.get("tasks") or [])}
            | {str(f.get("id") or "") for f in (self._state.get("pendingFileCleanup") or [])}
            | {
                str(c.get("id") or "")
                for c in (self._state.get("cancelledPending") or [])
                if c.get("deleteWithFiles")
            }
        )
        for tid in task_ids:
            if tid and tid not in retained_ids:
                self._delete_task_artifacts_locked(tid)

    def _task_verified_file(self, task_id: str) -> Path:
        if not SAFE_TASK_ID_RE.fullmatch(task_id):
            raise SecurityBoundaryError("INVALID_TASK_ID", "下载任务标识格式非法", int(HTTPStatus.BAD_REQUEST))
        return self.verified_dir / f"{task_id}.json"

    def _save_task_verified_stats_locked(
        self,
        task_id: str,
        verified_file_stats: dict[str, list[int]],
        excluded: list[str],
    ) -> bool:
        doc = {"stats": verified_file_stats}
        encoded = (json.dumps(doc, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        if len(encoded) > MAX_VERIFIED_MANIFEST_BYTES:
            raise SecurityBoundaryError(
                "STATE_CAPACITY_EXCEEDED",
                "单任务完成校验清单超出有界存储上限",
                int(HTTPStatus.CONFLICT),
            )
        # Optional protection evidence must never evict verified stats or block completion.
        exclusions_fit = True
        if excluded:
            extended = (json.dumps({**doc, "unselectedPaths": excluded}, ensure_ascii=False,
                                   separators=(",", ":")) + "\n").encode("utf-8")
            exclusions_fit = len(extended) <= MAX_VERIFIED_MANIFEST_BYTES
            if exclusions_fit:
                encoded = extended
        atomic_write_private_bytes(self._task_verified_file(task_id), encoded, mode=0o600)
        return exclusions_fit

    def _load_task_verified_manifest_locked(self, task: dict[str, Any]) -> tuple[dict[str, list[int]], list[str]]:
        task_id = str(task.get("id") or "")
        if SAFE_TASK_ID_RE.fullmatch(task_id):
            v_path = self._task_verified_file(task_id)
            if _path_present(v_path):
                try:
                    loaded = read_private_json(v_path, default=None, max_bytes=MAX_VERIFIED_MANIFEST_BYTES)
                    if isinstance(loaded, dict) and isinstance(loaded.get("stats"), dict):
                        return loaded["stats"], loaded.get("unselectedPaths") or []
                except SecurityBoundaryError:
                    return {}, []
        inline_stats = task.get("verifiedFileStats")
        return (inline_stats if isinstance(inline_stats, dict) else {}), []

    def _delete_task_verified_stats_locked(self, task_id: str) -> None:
        if SAFE_TASK_ID_RE.fullmatch(task_id):
            self._task_verified_file(task_id).unlink(missing_ok=True)

    def _load_state(self) -> dict[str, Any]:
        default_dl = 80 if self.provider_id == "qbittorrent" else 120
        default_ul = 20 if self.provider_id == "qbittorrent" else 30
        loaded = read_private_json(self.state_file, default=None, max_bytes=MAX_DOWNLOAD_STATE_BYTES)
        if isinstance(loaded, dict):
            tasks = [t for t in list(loaded.get("tasks") or []) if isinstance(t, dict)]
            active_task_ids = {str(t.get("id") or "") for t in tasks}
            cancelled_pending = [
                dict(c)
                for c in list(loaded.get("cancelledPending") or [])
                if isinstance(c, dict) and str(c.get("pendingGid") or "").startswith(PENDING_TAG_PREFIX)
            ]
            seen_cancel_gids = {str(c.get("pendingGid") or "") for c in cancelled_pending}
            promoted_sub = False
            for sub in list(loaded.get("pendingSubmissions") or []):
                if not isinstance(sub, dict):
                    continue
                sub_gid = str(sub.get("pendingGid") or "")
                sub_id = str(sub.get("id") or "")
                if (
                    sub_gid.startswith(PENDING_TAG_PREFIX)
                    and sub_id not in active_task_ids
                    and sub_gid not in seen_cancel_gids
                ):
                    cancelled_pending.append(
                        {
                            "id": sub_id,
                            "pendingGid": sub_gid,
                            "savePath": str(sub.get("savePath") or ""),
                            "deleteWithFiles": False,
                            "cancelledAt": _safe_int(sub.get("cancelledAt"), 0),
                        }
                    )
                    seen_cancel_gids.add(sub_gid)
                    promoted_sub = True
            pending_file_cleanup = [
                dict(f)
                for f in list(loaded.get("pendingFileCleanup") or [])
                if isinstance(f, dict) and str(f.get("id") or "")
            ]
            migrated_legacy = False
            for entry in [*cancelled_pending, *pending_file_cleanup]:
                if "preDeleteManifest" in entry:
                    inline_manifest = entry.pop("preDeleteManifest", None)
                    eid = str(entry.get("id") or "")
                    if (
                        isinstance(inline_manifest, dict)
                        and inline_manifest
                        and SAFE_TASK_ID_RE.fullmatch(eid)
                    ):
                        cm_path = self._task_cleanup_manifest_file(eid)
                        if not _path_present(cm_path):
                            self._save_task_cleanup_manifest_locked(eid, inline_manifest)
                            migrated_legacy = True
                        elif cm_path.is_symlink():
                            entry["preDeleteManifest"] = inline_manifest
                        else:
                            migrated_legacy = True
                    else:
                        migrated_legacy = True
            retained_cleanup_ids = (
                {str(c.get("id") or "") for c in cancelled_pending if c.get("deleteWithFiles")}
                | {str(f.get("id") or "") for f in pending_file_cleanup}
            )
            retained_snap_ids = {str(t.get("id") or "") for t in tasks} | retained_cleanup_ids
            for snap_file in self.snapshots_dir.glob("*.json"):
                if snap_file.stem not in retained_snap_ids and (
                    snap_file.is_symlink() or snap_file.is_file()
                ):
                    self._unlink_unused_artifact(snap_file)
            for ver_file in self.verified_dir.glob("*.json"):
                if ver_file.stem not in retained_snap_ids and (
                    ver_file.is_symlink() or ver_file.is_file()
                ):
                    self._unlink_unused_artifact(ver_file)
            for cm_file in self.cleanup_manifests_dir.glob("*.json"):
                if cm_file.stem not in retained_cleanup_ids and (
                    cm_file.is_symlink() or cm_file.is_file()
                ):
                    self._unlink_unused_artifact(cm_file)
            return {
                "downloadLimitMib": max(5, min(500, _safe_int(loaded.get("downloadLimitMib"), default_dl))),
                "uploadLimitMib": max(1, min(200, _safe_int(loaded.get("uploadLimitMib"), default_ul))),
                "speedSchedule": _normalize_speed_schedule(loaded.get("speedSchedule"), default_dl, default_ul),
                "tasks": tasks,
                "cancelledPending": cancelled_pending,
                "pendingFileCleanup": pending_file_cleanup,
                "_promotedPendingSubmissions": promoted_sub,
                "_migratedLegacyState": migrated_legacy,
            }
        return {
            "downloadLimitMib": default_dl,
            "uploadLimitMib": default_ul,
            "speedSchedule": _default_speed_schedule(default_dl, default_ul),
            "tasks": [],
            "cancelledPending": [],
            "pendingFileCleanup": [],
        }

    def _persist_locked(self) -> None:
        encoded = (json.dumps(self._state, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        if len(encoded) > MAX_DOWNLOAD_STATE_BYTES:
            raise SecurityBoundaryError(
                "STATE_CAPACITY_EXCEEDED",
                "下载任务状态超出单文件安全存储上限，请先清理历史任务",
                int(HTTPStatus.CONFLICT),
            )
        atomic_write_private_bytes(self.state_file, encoded, mode=0o600)
        self._needs_persist_flush = False

    @staticmethod
    def _public_task_view(task: dict[str, Any]) -> dict[str, Any]:
        dl_bytes = max(0, _safe_int(task.get("downloadedBytes"), 0))
        total_bytes = max(
            0,
            _safe_int(task.get("totalBytes"), _safe_int(task.get("expectedBytes"), 0)),
        )
        size_text = str(task.get("sizeText") or "--")
        raw_dl_text = task.get("downloadedSizeText")
        if isinstance(raw_dl_text, str) and raw_dl_text.strip():
            dl_text = raw_dl_text.strip()
        elif dl_bytes > 0:
            dl_text = _format_bytes_compact(dl_bytes)
        elif bool(task.get("serverConfirmedCompleted")) and size_text not in ("", "--", "待解析"):
            dl_text = size_text
        else:
            dl_text = "0 B"
        return {
            "id": task["id"],
            "name": task["name"],
            "sourceUri": str(task.get("sourceUri") or ""),
            "sizeText": size_text,
            "downloadedBytes": dl_bytes,
            "totalBytes": total_bytes,
            "downloadedSizeText": dl_text,
            "downloadSpeedText": task.get("downloadSpeedText", "0 B/s"),
            "uploadSpeedText": task.get("uploadSpeedText", "0 B/s"),
            "etaText": task.get("etaText", "等待连接节点"),
            "errorMessage": task.get("etaText", "") if task.get("status") == "error" else "",
            "percent": int(task.get("percent", 0)),
            "serverConfirmedCompleted": bool(task.get("serverConfirmedCompleted", False)),
            "status": task.get("status", "queued"),
            "category": task.get("category", "downloading"),
            "engineStatus": str(task.get("engineStatus") or ""),
            "savePath": task["savePath"],
            "peersText": task.get("peersText", "等待节点响应"),
        }


    def _build_status_response_locked(
        self,
        task_filter: str,
        snapshot: dict[str, Any],
        fetched: dict[str, Any],
    ) -> dict[str, Any]:
        all_views = [self._public_task_view(t) for t in self._state["tasks"]]
        filtered = (
            all_views
            if task_filter == "all"
            else [t for t in all_views if t["category"] == task_filter]
        )
        snap_seq = int(snapshot.get("reconcileSeq") or 0)
        snap_list_rev = int(snapshot.get("engineListRev") or 0)
        list_rev_matches = snap_list_rev == self._engine_list_rev
        if not fetched["listFailed"] and fetched["prefetchedTasks"] is not None:
            if list_rev_matches and snap_seq >= self._last_list_reconcile_seq:
                self._last_list_reconcile_seq = snap_seq
                self._last_list_rev = snap_list_rev
                self._last_prefetched_tasks = fetched["prefetchedTasks"]
        if fetched["listFailed"]:
            orphan_tasks = []
        else:
            if (
                snap_seq < self._last_list_reconcile_seq
                and self._last_prefetched_tasks is not None
            ):
                orphan_prefetched = self._filter_recently_deleted_engine_tasks_locked(
                    self._last_prefetched_tasks,
                    self._last_list_rev,
                )
            else:
                orphan_prefetched = self._filter_recently_deleted_engine_tasks_locked(
                    fetched["prefetchedTasks"],
                    snap_list_rev,
                )
            orphan_tasks = self._detect_orphan_engine_tasks_locked(
                raise_on_error=False,
                prefetched_tasks=orphan_prefetched,
            )
        schedule_fields = self._speed_schedule_status_fields_locked()
        return {
            "ok": True,
            "providerId": self.provider_id,
            "poolReady": self.sandbox.is_pool_ready(),
            "speedLimits": {
                "downloadLimitMib": int(self._state["downloadLimitMib"]),
                "uploadLimitMib": int(self._state["uploadLimitMib"]),
            },
            **schedule_fields,
            "tasks": filtered,
            "totalCount": len(all_views),
            "orphanTasks": orphan_tasks,
            "directories": self.sandbox.list_directories(),
            "operations": self.list_engine_operations(),
        }

    def get_status(self, task_filter: str = "all") -> dict[str, Any]:
        if task_filter not in VALID_FILTERS:
            raise SecurityBoundaryError("INVALID_FILTER", "无效的任务状态过滤条件", int(HTTPStatus.BAD_REQUEST))
        with self._lock:
            snapshot = self._capture_reconcile_snapshot_locked()
        # Execute active-task reconciliation network I/O outside self._lock so concurrent mutations
        # do not stall behind status polling (deferred cancelledPending cleanup still runs under self._lock).
        fetched = self._fetch_reconcile_snapshot(snapshot, fetch_engine_list=True)
        list_tasks_fn = getattr(self.driver, "list_engine_tasks", None)
        refresh_rev = 0
        refresh_seq = 0
        with self._lock:
            self._merge_reconcile_snapshot_locked(snapshot, fetched, poll_cancelled=True)
            need_list_refresh = (
                not fetched["listFailed"]
                and fetched["prefetchedTasks"] is not None
                and int(snapshot.get("engineListRev") or 0) != self._engine_list_rev
                and callable(list_tasks_fn)
            )
            if not need_list_refresh:
                return self._build_status_response_locked(task_filter, snapshot, fetched)
            refresh_rev = self._engine_list_rev
            self._reconcile_seq += 1
            refresh_seq = self._reconcile_seq

        # Engine membership changed while in-flight (e.g. concurrent task delete or clear_orphan_tasks);
        # refresh the engine list once outside self._lock without discarding merged task progress.
        try:
            refreshed_raw = list_tasks_fn()
        except Exception:
            fetched["listFailed"] = True
            fetched["prefetchedTasks"] = None
        else:
            fetched["prefetchedTasks"] = refreshed_raw if isinstance(refreshed_raw, list) else []
            snapshot["engineListRev"] = refresh_rev
            snapshot["reconcileSeq"] = refresh_seq

        with self._lock:
            return self._build_status_response_locked(task_filter, snapshot, fetched)

    def update_speed_limits(
        self,
        *,
        download_limit_mib: int | None = None,
        upload_limit_mib: int | None = None,
    ) -> dict[str, int]:
        with self._lock:
            next_dl = int(self._state["downloadLimitMib"])
            next_ul = int(self._state["uploadLimitMib"])
            if download_limit_mib is not None:
                if isinstance(download_limit_mib, bool) or not isinstance(download_limit_mib, int):
                    raise SecurityBoundaryError("INVALID_LIMIT", "下载限速必须为整数 MiB/s", int(HTTPStatus.BAD_REQUEST))
                if not (5 <= download_limit_mib <= 500):
                    raise SecurityBoundaryError(
                        "LIMIT_OUT_OF_RANGE",
                        "全局下载限速范围需在 5 到 500 MiB/s 之间",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                next_dl = download_limit_mib
            if upload_limit_mib is not None:
                if isinstance(upload_limit_mib, bool) or not isinstance(upload_limit_mib, int):
                    raise SecurityBoundaryError("INVALID_LIMIT", "上传限速必须为整数 MiB/s", int(HTTPStatus.BAD_REQUEST))
                if not (1 <= upload_limit_mib <= 200):
                    raise SecurityBoundaryError(
                        "LIMIT_OUT_OF_RANGE",
                        "全局上传限速范围需在 1 到 200 MiB/s 之间",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                next_ul = upload_limit_mib

            prev_dl = int(self._state["downloadLimitMib"])
            prev_ul = int(self._state["uploadLimitMib"])
            schedule = self._state.get("speedSchedule")
            if isinstance(schedule, dict) and schedule.get("enabled"):
                active_mode, _, _ = self._evaluate_speed_schedule_locked()
            else:
                active_mode = "default"
            applied_to_driver = active_mode == "default"
            if applied_to_driver:
                self.driver.apply_speed_limits(next_dl, next_ul)
                self._applied_speed_mode = "default"
                self._applied_speed_limits = (next_dl, next_ul)
                self._speed_schedule_apply_error = None
            self._state["downloadLimitMib"] = next_dl
            self._state["uploadLimitMib"] = next_ul
            try:
                self._persist_locked()
            except Exception:
                self._state["downloadLimitMib"] = prev_dl
                self._state["uploadLimitMib"] = prev_ul
                if applied_to_driver:
                    try:
                        self.driver.apply_speed_limits(prev_dl, prev_ul)
                        self._applied_speed_limits = (prev_dl, prev_ul)
                    except Exception:
                        _dl_log(self.provider_id, logging.ERROR, "speed_limits_rollback_failed", persist=True)
                raise
            return {"downloadLimitMib": next_dl, "uploadLimitMib": next_ul}

    def update_speed_schedule(
        self,
        *,
        enabled: bool,
        alt_download_limit_mib: int,
        alt_upload_limit_mib: int,
        windows: list[dict[str, Any]],
    ) -> dict[str, Any]:
        validated = _validate_speed_schedule(
            enabled=enabled,
            alt_download_limit_mib=alt_download_limit_mib,
            alt_upload_limit_mib=alt_upload_limit_mib,
            windows=windows,
        )
        with self._lock:
            prev_schedule = copy.deepcopy(self._state.get("speedSchedule"))
            prev_mode = self._applied_speed_mode
            prev_limits = self._applied_speed_limits
            prev_error = self._speed_schedule_apply_error
            _, prev_eff_dl, prev_eff_ul = self._evaluate_speed_schedule_locked()
            self._state["speedSchedule"] = validated
            next_mode, next_eff_dl, next_eff_ul = self._evaluate_speed_schedule_locked()
            try:
                self.driver.apply_speed_limits(next_eff_dl, next_eff_ul)
                self._applied_speed_mode = next_mode
                self._applied_speed_limits = (next_eff_dl, next_eff_ul)
                self._speed_schedule_apply_error = None
                self._persist_locked()
            except Exception:
                self._state["speedSchedule"] = prev_schedule
                self._applied_speed_mode = prev_mode
                self._applied_speed_limits = prev_limits
                self._speed_schedule_apply_error = prev_error
                try:
                    self.driver.apply_speed_limits(prev_eff_dl, prev_eff_ul)
                except Exception:
                    _dl_log(self.provider_id, logging.ERROR, "speed_schedule_rollback_failed", persist=True)
                raise
            if validated["enabled"]:
                self._wake_reconciler.set()
            return self._speed_schedule_status_fields_locked()

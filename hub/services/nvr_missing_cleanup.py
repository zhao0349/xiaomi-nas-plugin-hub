"""Owner-started, paced filename checks across all known recording libraries."""

from contextlib import closing
from pathlib import Path
import logging
import os
import secrets
import sqlite3
import threading

from shared.plugin_runtime.notification_reporter import HubNotificationReporter
from shared.plugin_runtime.security import SecurityBoundaryError, atomic_write_private_json, read_private_json
from .nvr_history import RecordingHistory

try:
    from shared.plugin_runtime import log_utils as _log_utils
except ImportError:  # pragma: no cover - isolated tests without hub.log_utils
    _log_utils = None


def _log(level: int, event: str, *, persist: bool = False, **fields: object) -> None:
    if _log_utils is None:
        return
    try:
        logger = _log_utils.get_service_logger("nvr")
        _log_utils.log_event(logger, level, event, persist=persist, **fields)
    except Exception:
        pass


class MissingRecordingCleanup:
    batch_size = 32
    batch_pause = 0.5
    tracked = "format IN ('h264','h265') AND ended_at IS NOT NULL"

    def __init__(
        self,
        engine,
        sandbox,
        *,
        notification_reporter: HubNotificationReporter | None = None,
    ):
        self.engine = engine
        self.sandbox = sandbox
        self.path = engine.state_dir / "missing-recording-cleanup.json"
        self.state = read_private_json(self.path, {"job": None, "notice": None})
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.worker = None
        self._owns_notifier = notification_reporter is None
        self._notifier = notification_reporter or HubNotificationReporter("nvr", "摄像头录像")
        self._interrupted_save_pending = False
        self._interrupted_notif_id: str | None = None
        self._interrupted_notif_gen = 0
        job = self.state["job"]
        if job and job["status"] == "running":
            job.update(status="failed", error="上次清理因服务重启中断，已提交的清理仍然有效。")
            self._save()
            self._report_interrupted(job)

    @staticmethod
    def _notif_id(job_id: str) -> str:
        safe = "".join(c if (c.isalnum() or c in ":._-") else "_" for c in str(job_id or ""))
        return f"nvr:missing-cleanup:{safe}"[:96]

    def _report_running(self, job_snapshot: dict) -> None:
        scanned = int(job_snapshot.get("scanned") or 0)
        self._notifier.upsert(
            self._notif_id(job_snapshot["id"]),
            title="清理失效录像记录",
            status="running",
            stage="正在扫描失效记录",
            progress_mode="indeterminate",
            detail=f"正在清理失效录像记录，已检查 {scanned} 条。",
            test_id="nvr-missing-job",
        )

    def _report_completed(self, job_id: str, removed_count: int) -> None:
        self._notifier.upsert(
            self._notif_id(job_id),
            title="清理失效录像记录",
            status="succeeded",
            stage="已完成",
            progress_mode="determinate",
            percent=100.0,
            detail=f"已清除 {removed_count} 条失效录像记录",
            test_id="nvr-missing-notice",
        )

    def _report_failed(self, job_id: str, error: str) -> None:
        self._notifier.upsert(
            self._notif_id(job_id),
            title="清理失效录像记录",
            status="failed",
            stage="清理失败",
            progress_mode="indeterminate",
            detail="失效录像记录清理失败，请重新检查录像库。",
            error=error,
            test_id="nvr-missing-job",
        )

    def _report_interrupted(self, job_snapshot: dict) -> int:
        err = str(job_snapshot.get("error") or "上次清理因服务重启中断，已提交的清理仍然有效。")
        return self._notifier.upsert(
            self._notif_id(job_snapshot["id"]),
            title="清理失效录像记录",
            status="interrupted",
            stage="服务重启中断",
            progress_mode="indeterminate",
            detail=err,
            error=err,
            test_id="nvr-missing-job",
        )

    def _save(self):
        atomic_write_private_json(self.path, self.state)

    def status(self):
        with self.lock:
            return {key: value.copy() if value else None for key, value in self.state.items()}

    def start(self, body):
        if body.get("confirmed") is not True:
            raise SecurityBoundaryError("NVR_CONFIRM_REQUIRED", "请先确认清理失效记录", 400)
        with self.lock:
            if self.stop.is_set():
                raise SecurityBoundaryError("NVR_CLEANUP_UNAVAILABLE", "服务正在停止", 503)
            if self.state["job"] and self.state["job"]["status"] == "running":
                return self.status()
            job = {"id": secrets.token_hex(16), "status": "running", "scanned": 0, "removed": 0}
            self.state["job"] = job
            self._interrupted_save_pending = False
            self._interrupted_notif_id = None
            self._interrupted_notif_gen = 0
            job_snapshot = job.copy()
            self._save()
            # Enqueue before spawning worker so fast completion/failure cannot be overwritten by "running".
            self._report_running(job_snapshot)
            self.worker = threading.Thread(target=self._run, name="nvr-missing-cleanup", daemon=True)
            self.worker.start()
            return self.status()

    def dismiss(self, body):
        job_id = body.get("jobId")
        if not isinstance(job_id, str) or not job_id:
            raise SecurityBoundaryError("NVR_INVALID_QUERY", "需要清理任务编号", 400)
        with self.lock:
            notice, job = self.state["notice"], self.state["job"]
            changed = False
            if notice and notice["id"] == job_id:
                self.state["notice"] = None
                changed = True
            if job and job["id"] == job_id and job["status"] != "running":
                self.state["job"] = None
                changed = True
            if changed:
                self._save()
            return self.status()

    def close(self):
        with self.lock:
            self.stop.set()
            worker = self.worker
        if worker:
            worker.join()
        with self.lock:
            pending_save = self._interrupted_save_pending
            interrupted_nid = self._interrupted_notif_id
            interrupted_gen = self._interrupted_notif_gen
        if pending_save and interrupted_nid:
            delivered = self._notifier.wait_delivered(
                interrupted_nid,
                timeout=1.5,
                target_gen=interrupted_gen,
            )
            if delivered:
                with self.lock:
                    if self._interrupted_save_pending:
                        self._save()
                        self._interrupted_save_pending = False
                        self._interrupted_notif_id = None
                        self._interrupted_notif_gen = 0
            if self._owns_notifier:
                self._notifier.close(timeout=0.5 if delivered else 0.2)
                with self.lock:
                    self._interrupted_save_pending = False
                    self._interrupted_notif_id = None
                    self._interrupted_notif_gen = 0
        elif self._owns_notifier:
            self._notifier.close(timeout=1.5)

    def _run(self):
        try:
            for library, index in self.engine.recording_indexes():
                if index.is_symlink():
                    raise OSError("unsafe recording index")
                try:
                    index.stat()
                except FileNotFoundError:
                    continue  # An unused library need not have an index yet.
                self._require_storage()
                _, root = self.sandbox.require_existing_host_dir(library)
                with closing(self.engine.open_sqlite(index, writable=True)) as db:
                    self._scan_index(db, root)
        except (OSError, sqlite3.Error, SecurityBoundaryError, ValueError) as exc:
            stopped = self.stop.is_set()
            if stopped:
                error = "清理因服务停止而中断，已提交的清理仍然有效。"
            elif isinstance(exc, SecurityBoundaryError):
                error = exc.message
            else:
                error = "无法继续检查录像库，请检查存储与索引状态后重试。"
            with self.lock:
                self.state["job"].update(status="failed", error=error)
                job_snapshot = self.state["job"].copy()
                if stopped:
                    # Keep status="running" on disk until interrupted notification is confirmed delivered.
                    self._interrupted_save_pending = True
                    self._interrupted_notif_id = self._notif_id(job_snapshot["id"])
                    self._interrupted_notif_gen = self._report_interrupted(job_snapshot)
                else:
                    self._save()
                    self._report_failed(job_snapshot["id"], error)
            _log(
                logging.WARNING,
                "nvr_missing_cleanup_failed",
                error_code=getattr(exc, "code", None),
                exc_type=type(exc).__name__,
                sqlite_errorcode=getattr(exc, "sqlite_errorcode", None),
                sqlite_errorname=getattr(exc, "sqlite_errorname", None),
            )
            return
        with self.lock:
            job = self.state["job"]
            job["status"] = "completed"
            job_id = str(job["id"])
            removed_count = int(job.get("removed") or 0)
            previous = self.state["notice"] or {"removed": 0, "runs": 0}
            self.state["notice"] = {"id": job["id"], "removed": previous["removed"] + job["removed"],
                                    "runs": previous["runs"] + 1}
            self._save()
            self._report_completed(job_id, removed_count)
        if removed_count > 0:
            _log(logging.INFO, "nvr_missing_cleanup_completed", removed=removed_count)

    def _scan_index(self, db, root):
        self.sandbox._verify_no_symlink_escape(root)
        root_identity = os.stat(root)
        def require_library():
            self._require_storage()
            self.sandbox._verify_no_symlink_escape(root)
            if not root.is_dir() or not os.path.samestat(root_identity, os.stat(root)):
                raise SecurityBoundaryError("DATA_POOL_NOT_READY", "录像库暂不可用或已改变，请恢复后重试", 503)
        last = 0
        high = db.execute("SELECT max(rowid) FROM recordings").fetchone()[0] or 0
        while last < high:
            if self.stop.is_set():
                raise InterruptedError()
            require_library()
            rows = db.execute("SELECT rowid,id,file_path FROM recordings WHERE rowid>? AND rowid<=? AND "
                              + self.tracked + " ORDER BY rowid LIMIT ?", (last, high, self.batch_size)).fetchall()
            if not rows:
                break
            missing = []
            parents = set()
            for rowid, recording_id, raw_path in rows:
                # Do not touch old malformed or cross-library rows. They are
                # excluded by normal recording queries too.
                if not isinstance(raw_path, str):
                    continue
                path = Path(raw_path)
                if root not in path.parents or ".." in path.parts:
                    continue
                if path.parent not in parents:
                    self.sandbox._verify_no_symlink_escape(path.parent)
                    parents.add(path.parent)
                if self._absent(path):
                    missing.append((rowid, recording_id, raw_path))
            removed = 0
            if missing:
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    RecordingHistory._protect_originals(db)
                    require_library()
                    for record in missing:
                        if self._absent(record[2]):
                            removed += db.execute("UPDATE recordings SET archived=1,format='hub_untracked' "
                                                  "WHERE rowid=? AND id=? AND file_path=? AND " + self.tracked,
                                                  record).rowcount
            with self.lock:
                self.state["job"]["scanned"] += len(rows)
                self.state["job"]["removed"] += removed
                job_snapshot = self.state["job"].copy()
                if removed:
                    self._save()
                self._report_running(job_snapshot)
            last = rows[-1][0]
            if self.stop.wait(self.batch_pause * len(rows) / self.batch_size):
                raise InterruptedError()

    @staticmethod
    def _absent(path):
        try:
            os.lstat(path)
        except FileNotFoundError:
            return True
        return False

    def _require_storage(self):
        self.sandbox.ensure_pool_ready()
        if not self.sandbox.data_root.is_dir():
            raise SecurityBoundaryError("DATA_POOL_NOT_READY", "录像库所在的数据目录不可用", 503)

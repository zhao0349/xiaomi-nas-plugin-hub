"""Periodic retention and gigabyte archive quota pruner for closed NVR recordings."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
import logging
import os
from pathlib import Path
import sqlite3
from typing import Any, Callable

from ..security import SecurityBoundaryError

try:
    from .. import log_utils as _log_utils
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


BYTES_PER_GB = 1024 * 1024 * 1024
_CLOSED_TRACKED = "format IN ('h264','h265') AND ended_at IS NOT NULL"


def _db_time(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f").rstrip("0").rstrip(".")


def _safe_recording_path(sandbox: Any, root: Path, raw_path: Any) -> Path | None:
    if not isinstance(raw_path, str) or not raw_path:
        return None
    path = Path(raw_path)
    if ".." in path.parts or root not in path.parents or path.suffix.lower() != ".mp4":
        return None
    try:
        sandbox._verify_no_symlink_escape(path.parent)
        if path.is_symlink():
            return None
    except (OSError, SecurityBoundaryError):
        return None
    return path


class NvrQuotaPruner:
    """Prunes expired per-camera recordings and enforces global maxArchiveGb caps.

    Always skips open recordings (``ended_at IS NULL``), untracked/protected
    originals, and any segment IDs currently locked by playback/export jobs.
    """

    def __init__(
        self,
        engine: Any,
        *,
        locked_ids_provider: Callable[[], set[str]] | None = None,
        now_provider: Callable[[], datetime] | None = None,
        bytes_per_gb: int = BYTES_PER_GB,
    ) -> None:
        self.engine = engine
        self._locked_ids_provider = locked_ids_provider
        self._now_provider = now_provider or (lambda: datetime.now(timezone.utc))
        self._bytes_per_gb = max(1, int(bytes_per_gb))

    def set_locked_ids_provider(self, provider: Callable[[], set[str]] | None) -> None:
        self._locked_ids_provider = provider

    def _locked_ids(self) -> set[str]:
        provider = self._locked_ids_provider
        if provider is None:
            return set()
        try:
            return {str(item) for item in (provider() or ())}
        except Exception:
            return set()

    def _delete_candidate(self, db: Any, root: Path, rec_id: str, raw_path: str) -> tuple[bool, int]:
        safe_path = _safe_recording_path(self.engine.sandbox, root, raw_path)
        if safe_path is None:
            return False, 0
        try:
            with db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute(
                    "SELECT file_size FROM recordings WHERE id=? AND file_path=? AND " + _CLOSED_TRACKED,
                    (rec_id, raw_path),
                ).fetchone()
                if row is None:
                    return False, 0
                file_size = int(row[0] or 0)
                cur = db.execute(
                    "DELETE FROM recordings WHERE id=? AND file_path=? AND " + _CLOSED_TRACKED,
                    (rec_id, raw_path),
                )
                if cur.rowcount != 1:
                    return False, 0
        except sqlite3.IntegrityError:
            # Protected original marker (hub_protect_untracked_path); leave untouched.
            return False, 0
        try:
            os.unlink(safe_path)
        except FileNotFoundError:
            pass
        except OSError as exc:
            _log(logging.WARNING, "nvr_quota_unlink_failed", errno=exc.errno)
        return True, max(0, file_size)

    def prune_once(self) -> dict[str, int]:
        """Run one pass of per-camera retention and global GB quota pruning."""
        with self.engine.lock:
            recording_dir = self.engine.config.get("recordingDir") or ""
            global_days = int(self.engine.config.get("retentionDays") or 30)
            max_archive_gb = self.engine.config.get("maxArchiveGb")
            cameras = {
                cid: row.get("retentionDays")
                for cid, row in (self.engine.config.get("cameras") or {}).items()
            }
            db_path = self.engine.database_path

        if not recording_dir or not db_path.is_file() or db_path.is_symlink():
            return {"removed": 0, "freedBytes": 0, "retentionRemoved": 0, "quotaRemoved": 0}
        if not self.engine.sandbox.is_pool_ready():
            return {"removed": 0, "freedBytes": 0, "retentionRemoved": 0, "quotaRemoved": 0}

        try:
            _, root = self.engine.sandbox.require_existing_host_dir(recording_dir)
        except (OSError, SecurityBoundaryError):
            return {"removed": 0, "freedBytes": 0, "retentionRemoved": 0, "quotaRemoved": 0}

        prefix = str(root) + os.sep
        now = self._now_provider()
        locked = self._locked_ids()
        retention_removed = 0
        quota_removed = 0
        freed_bytes = 0

        try:
            with closing(self.engine.open_sqlite(db_path, writable=True, timeout_ms=5000)) as db:
                # Phase 1: Per-camera retention days (and global default for cameras without override)
                camera_ids_in_db = [
                    row[0]
                    for row in db.execute(
                        "SELECT DISTINCT camera_id FROM recordings WHERE "
                        + _CLOSED_TRACKED
                        + " AND substr(file_path,1,?)=?",
                        (len(prefix), prefix),
                    ).fetchall()
                ]
                for cam_id in camera_ids_in_db:
                    cam_days = cameras.get(cam_id)
                    eff_days = int(cam_days) if isinstance(cam_days, int) and cam_days >= 1 else global_days
                    cutoff = _db_time(now - timedelta(days=eff_days))
                    expired = db.execute(
                        "SELECT id, file_path FROM recordings WHERE camera_id=? AND "
                        + _CLOSED_TRACKED
                        + " AND ended_at < ? AND substr(file_path,1,?)=? ORDER BY started_at ASC, id ASC",
                        (cam_id, cutoff, len(prefix), prefix),
                    ).fetchall()
                    for rec_id, raw_path in expired:
                        if str(rec_id) in locked:
                            continue
                        deleted, size = self._delete_candidate(db, root, rec_id, raw_path)
                        if deleted:
                            retention_removed += 1
                            freed_bytes += size

                # Phase 2: Global gigabyte archive cap (oldest closed segments first)
                if isinstance(max_archive_gb, int) and max_archive_gb > 0:
                    max_bytes = max_archive_gb * self._bytes_per_gb
                    total_bytes = int(
                        db.execute(
                            "SELECT COALESCE(SUM(file_size), 0) FROM recordings WHERE "
                            + _CLOSED_TRACKED
                            + " AND substr(file_path,1,?)=?",
                            (len(prefix), prefix),
                        ).fetchone()[0]
                        or 0
                    )
                    if total_bytes > max_bytes:
                        candidates = db.execute(
                            "SELECT id, file_path, file_size FROM recordings WHERE "
                            + _CLOSED_TRACKED
                            + " AND substr(file_path,1,?)=? ORDER BY started_at ASC, id ASC",
                            (len(prefix), prefix),
                        ).fetchall()
                        for rec_id, raw_path, _size in candidates:
                            if total_bytes <= max_bytes:
                                break
                            if str(rec_id) in locked:
                                continue
                            deleted, size = self._delete_candidate(db, root, rec_id, raw_path)
                            if deleted:
                                quota_removed += 1
                                freed_bytes += size
                                total_bytes = max(0, total_bytes - size)
        except (sqlite3.Error, OSError, SecurityBoundaryError) as exc:
            _log(
                logging.WARNING,
                "nvr_quota_prune_failed",
                exc_type=type(exc).__name__,
                error_code=getattr(exc, "code", None),
            )
            return {"removed": 0, "freedBytes": 0, "retentionRemoved": 0, "quotaRemoved": 0}

        total_removed = retention_removed + quota_removed
        if total_removed > 0:
            self.engine.invalidate_storage_cache()
            reasons = []
            if quota_removed > 0:
                reasons.append("超出录像空间上限")
            if retention_removed > 0:
                reasons.append("超出保留天数")
            alert_manager = getattr(self.engine, "alert_manager", None)
            if alert_manager is not None:
                alert_manager.notify_storage_quota_pruned(
                    removed_count=total_removed,
                    freed_bytes=freed_bytes,
                    reason="、".join(reasons),
                )
            _log(
                logging.INFO,
                "nvr_quota_pruned",
                persist=True,
                removed=total_removed,
                retention_removed=retention_removed,
                quota_removed=quota_removed,
                freed_bytes=freed_bytes,
            )
        return {
            "removed": total_removed,
            "freedBytes": freed_bytes,
            "retentionRemoved": retention_removed,
            "quotaRemoved": quota_removed,
        }

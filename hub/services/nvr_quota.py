"""Periodic retention and gigabyte archive quota pruner for closed NVR recordings."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
import logging
import os
from pathlib import Path
import sqlite3
import stat
from typing import Any, Callable

from shared.plugin_runtime.security import SecurityBoundaryError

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


BYTES_PER_GIB = 1024 * 1024 * 1024
BYTES_PER_GB = BYTES_PER_GIB
_CLOSED_TRACKED = "format IN ('h264','h265') AND ended_at IS NOT NULL"


class _RetentionStateUnavailable(Exception):
    """Raised when live playback/export retention state cannot be read safely."""


def _db_time(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f").rstrip("0").rstrip(".")


def _inspect_recording_file(sandbox: Any, root: Path, raw_path: Any) -> tuple[str, Path | None, int | None]:
    """Classify a recording path as 'exists', 'missing', 'stat_error', or 'unsafe'."""
    if not isinstance(raw_path, str) or not raw_path:
        return "unsafe", None, None
    path = Path(raw_path)
    if ".." in path.parts or root not in path.parents or path.suffix.lower() != ".mp4":
        return "unsafe", None, None
    try:
        sandbox._verify_no_symlink_escape(path.parent)
    except SecurityBoundaryError:
        return "unsafe", None, None
    except OSError as exc:
        _log(logging.WARNING, "nvr_quota_stat_failed", errno=exc.errno)
        return "stat_error", None, None
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return "missing", None, None
    except OSError as exc:
        _log(logging.WARNING, "nvr_quota_stat_failed", errno=exc.errno)
        return "stat_error", None, None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return "unsafe", None, None
    return "exists", path, max(0, int(st.st_size))


def _size_changed(indexed_size: Any, actual_size: int) -> bool:
    if indexed_size is None:
        return False
    try:
        return actual_size != int(indexed_size)
    except (TypeError, ValueError):
        return True


class NvrQuotaPruner:
    """Prunes expired per-camera recordings and enforces global maxArchiveGb (GiB) caps.

    Always skips open recordings (``ended_at IS NULL``), untracked/protected
    originals, temporarily missing originals, and any segment IDs currently
    locked by playback/export jobs.
    """

    def __init__(
        self,
        engine: Any,
        *,
        locked_ids_provider: Callable[[], set[str]] | None = None,
        now_provider: Callable[[], datetime] | None = None,
        bytes_per_gib: int | None = None,
        bytes_per_gb: int = BYTES_PER_GIB,
    ) -> None:
        self.engine = engine
        self._locked_ids_provider = locked_ids_provider
        self._now_provider = now_provider or (lambda: datetime.now(timezone.utc))
        unit_bytes = bytes_per_gib if bytes_per_gib is not None else bytes_per_gb
        self._bytes_per_gib = max(1, int(unit_bytes))

    def set_locked_ids_provider(self, provider: Callable[[], set[str]] | None) -> None:
        self._locked_ids_provider = provider

    def _read_locked_ids(self) -> set[str]:
        provider = self._locked_ids_provider
        if provider is None:
            return set()
        try:
            raw = provider()
            if not isinstance(raw, (set, frozenset, list, tuple)):
                raise TypeError("invalid locked_ids_provider result")
            return {str(item) for item in raw}
        except Exception as exc:
            _log(
                logging.WARNING,
                "nvr_quota_locked_ids_failed",
                exc_type=type(exc).__name__,
            )
            raise _RetentionStateUnavailable() from exc

    def _measure_existing_candidates(
        self,
        root: Path,
        rows: list[tuple[Any, Any, Any]],
    ) -> tuple[int, list[tuple[Any, str, int]]] | None:
        """Sum actual on-disk bytes of confirmed-existing regular files only.

        Confirmed-missing originals are excluded from usage while keeping their
        index rows. Existing files whose on-disk ``st_size`` differs from their
        recorded ``file_size`` still count their actual on-disk bytes toward
        current usage, but are preserved (excluded from pruning candidates). If
        any row's filesystem status cannot be determined due to an OSError,
        returns ``None`` so this round is not treated as over-quota.
        """
        total_bytes = 0
        existing: list[tuple[Any, str, int]] = []
        for rec_id, raw_path, raw_size in rows:
            status, _, actual_size = _inspect_recording_file(self.engine.sandbox, root, raw_path)
            if status == "stat_error":
                return None
            if status != "exists" or actual_size is None:
                continue
            total_bytes += actual_size
            if _size_changed(raw_size, actual_size):
                continue
            existing.append((rec_id, raw_path, actual_size))
        return total_bytes, existing

    def _delete_candidate(self, db: Any, root: Path, rec_id: str, raw_path: str) -> tuple[bool, int, str]:
        status, safe_path, actual_size = _inspect_recording_file(self.engine.sandbox, root, raw_path)
        if status != "exists" or safe_path is None or actual_size is None:
            # Preserve index entries for temporarily missing originals (handled by missing-cleanup).
            return False, 0, status

        # Re-read live playback/export retention immediately before deletion so jobs
        # started mid-pass protect subsequent candidates, and fail closed on error.
        if str(rec_id) in self._read_locked_ids():
            return False, 0, "locked"

        committed = False
        try:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT file_size FROM recordings WHERE id=? AND file_path=? AND " + _CLOSED_TRACKED,
                (rec_id, raw_path),
            ).fetchone()
            if row is None:
                db.rollback()
                return False, 0, "missing_row"
            if _size_changed(row[0], actual_size):
                # Preserve originals whose on-disk length no longer matches the recorded index.
                db.rollback()
                return False, 0, "size_mismatch"
            cur = db.execute(
                "DELETE FROM recordings WHERE id=? AND file_path=? AND " + _CLOSED_TRACKED,
                (rec_id, raw_path),
            )
            if cur.rowcount != 1:
                db.rollback()
                return False, 0, "missing_row"
            try:
                os.unlink(safe_path)
            except FileNotFoundError:
                # File vanished concurrently; preserve index and do not report freed space.
                db.rollback()
                return False, 0, "missing"
            except OSError as exc:
                _log(logging.WARNING, "nvr_quota_unlink_failed", errno=exc.errno)
                db.rollback()
                return False, 0, "unlink_error"
            db.commit()
            committed = True
        except sqlite3.IntegrityError:
            # Protected original marker (hub_protect_untracked_path); rollback & leave untouched.
            if not committed:
                try:
                    db.rollback()
                except sqlite3.Error:
                    pass
            return False, 0, "protected"
        except Exception:
            if not committed:
                try:
                    db.rollback()
                except sqlite3.Error:
                    pass
            raise
        return True, actual_size, "deleted"

    def prune_once(self) -> dict[str, int]:
        """Run one pass of per-camera retention and global GiB quota pruning."""
        empty = {"removed": 0, "freedBytes": 0, "retentionRemoved": 0, "quotaRemoved": 0}
        with self.engine.lock:
            recording_dir = self.engine.config.get("recordingDir") or ""
            global_days = int(self.engine.config.get("retentionDays") or 30)
            max_archive_gb = self.engine.config.get("maxArchiveGb")
            cameras = {
                cid: row.get("retentionDays")
                for cid, row in (self.engine.config.get("cameras") or {}).items()
            }
            db_path = self.engine.database_path

        camera_retentions = [
            int(days) for days in cameras.values() if isinstance(days, int) and days >= 1
        ]
        engine_retention_days = max([global_days, *camera_retentions])
        has_max_archive = isinstance(max_archive_gb, int) and max_archive_gb > 0
        has_shorter_retention = (
            any(days < engine_retention_days for days in camera_retentions)
            or global_days < engine_retention_days
        )
        # When neither maxArchiveGb nor per-camera retention overrides require extra
        # pruning beyond MiBeeNvr's native cleanup.retention_days, do not run a
        # second unconditional cleanup pass.
        if not has_max_archive and not has_shorter_retention:
            return empty

        if not recording_dir or not db_path.is_file() or db_path.is_symlink():
            return empty
        if not self.engine.sandbox.is_pool_ready():
            return empty

        try:
            _, root = self.engine.sandbox.require_existing_host_dir(recording_dir)
        except (OSError, SecurityBoundaryError):
            return empty

        # Verify retention state is readable before opening the database.
        try:
            self._read_locked_ids()
        except _RetentionStateUnavailable:
            return empty

        prefix = str(root) + os.sep
        now = self._now_provider()
        retention_removed = 0
        quota_removed = 0
        freed_bytes = 0

        try:
            with closing(self.engine.open_sqlite(db_path, writable=True, timeout_ms=5000)) as db:
                # Phase 1: Enforce retention strictly shorter than MiBeeNvr's native retention_days
                if has_shorter_retention:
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
                        if eff_days >= engine_retention_days:
                            continue
                        cutoff = _db_time(now - timedelta(days=eff_days))
                        expired = db.execute(
                            "SELECT id, file_path FROM recordings WHERE camera_id=? AND "
                            + _CLOSED_TRACKED
                            + " AND ended_at < ? AND substr(file_path,1,?)=? ORDER BY started_at ASC, id ASC",
                            (cam_id, cutoff, len(prefix), prefix),
                        ).fetchall()
                        for rec_id, raw_path in expired:
                            deleted, size, _outcome = self._delete_candidate(db, root, rec_id, raw_path)
                            if deleted:
                                retention_removed += 1
                                freed_bytes += size

                # Phase 2: Global GiB archive cap (oldest closed segments first)
                if has_max_archive:
                    max_bytes = max_archive_gb * self._bytes_per_gib
                    rows = db.execute(
                        "SELECT id, file_path, file_size FROM recordings WHERE "
                        + _CLOSED_TRACKED
                        + " AND substr(file_path,1,?)=? ORDER BY started_at ASC, id ASC",
                        (len(prefix), prefix),
                    ).fetchall()
                    measured = self._measure_existing_candidates(root, rows)
                    if measured is not None:
                        total_bytes, candidates = measured
                        if total_bytes > max_bytes:
                            for rec_id, raw_path, measured_size in candidates:
                                if total_bytes <= max_bytes:
                                    break
                                deleted, size, outcome = self._delete_candidate(db, root, rec_id, raw_path)
                                if deleted:
                                    quota_removed += 1
                                    freed_bytes += size
                                    total_bytes = max(0, total_bytes - size)
                                elif outcome == "missing":
                                    # File vanished concurrently between scan and unlink; keep index
                                    # and stop counting its size toward existing usage.
                                    total_bytes = max(0, total_bytes - measured_size)
                                elif outcome in ("stat_error", "size_mismatch"):
                                    # Cannot rely on the pre-pass total after a stat error or
                                    # concurrent file-size change; end this quota pass and
                                    # recalculate on the next scheduled round.
                                    break
        except _RetentionStateUnavailable:
            # Stop pruning immediately if retention state becomes unreadable mid-pass.
            pass
        except (sqlite3.Error, OSError, SecurityBoundaryError) as exc:
            _log(
                logging.WARNING,
                "nvr_quota_prune_failed",
                exc_type=type(exc).__name__,
                error_code=getattr(exc, "code", None),
            )
            if retention_removed == 0 and quota_removed == 0:
                return empty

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

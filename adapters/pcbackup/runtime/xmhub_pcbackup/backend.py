"""Composed zero-trust NAS backend for PC Incremental Backup (`pcbackup`)."""

from __future__ import annotations

import contextlib
import hashlib
import os
import threading
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from hub.security import DataPoolSandbox, ensure_private_dir

from .constants import COMMAND_IDLE_TTL_SEC, _tracked_transfer_call
from .jobs import JobManager
from .manifest_store import ManifestStore
from .pairing import PairingService
from .restore import RestoreService
from .staging import StagingManager
from .state_store import StateStore
from .sync_commit import SyncCommitter
from .sync_fs import SyncFilesystem
from .sync_plan import SyncPlanner
from .versions import VersionManager


class PcBackupBackend:
    """Zero-trust incremental backup engine running on the Xiaomi NAS."""

    MAX_CHUNK_BYTES = 8 * 1024 * 1024
    STREAM_BUFFER_BYTES = 65536
    MAX_STATE_JSON_BYTES = 48 * 1024 * 1024
    MAX_COMMIT_JOURNAL_BYTES = 48 * 1024 * 1024
    MANIFEST_DELTA_MAX_BYTES = 1 * 1024 * 1024
    MANIFEST_DELTA_MAX_ENTRIES = 5000
    CHECKPOINT_FLUSH_BYTES = 16 * 1024 * 1024
    CHECKPOINT_FLUSH_SEC = 5.0
    MAX_CONCURRENT_HEAVY_IO = 2
    _COMMIT_JOURNAL_KEYS = (
        "commitStarted",
        "commitGeneration",
        "excludedRelPaths",
        "deletePlan",
        "dirDeletePlan",
        "archivedDeletes",
        "archivedDirDeletes",
        "archivedVersions",
        "publishedFiles",
        "zeroPublishIntents",
    )
    EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()

    def __init__(
        self,
        *,
        state_dir: Path,
        pool_mount: Path,
        owner_id: str = "u10001",
        wall_clock: Callable[[], float] = time.time,
        require_pool_ready: bool = True,
        require_pool_mount: bool = False,
        mount_checker: Callable[[Path], bool] = os.path.ismount,
        free_space_reader: Callable[[Path], tuple[int, int] | None] | None = None,
        min_free_reserve_bytes: int | None = None,
        max_concurrent_heavy_io: int = MAX_CONCURRENT_HEAVY_IO,
        command_idle_ttl_sec: int = COMMAND_IDLE_TTL_SEC,
    ) -> None:
        self.state_dir = ensure_private_dir(state_dir, mode=0o700)
        self.manifests_dir = ensure_private_dir(self.state_dir / "manifests", mode=0o700)
        self.sessions_dir = ensure_private_dir(self.state_dir / "sessions", mode=0o700)
        self.state_file = self.state_dir / "pcbackup-jobs.json"
        self.sandbox = DataPoolSandbox(
            pool_mount=pool_mount,
            owner_id=owner_id,
            require_ready=require_pool_ready,
            require_mount=require_pool_mount,
            mount_checker=mount_checker,
            free_space_reader=free_space_reader,
            min_free_reserve_bytes=min_free_reserve_bytes,
        )
        self.wall_clock = wall_clock
        self.command_idle_ttl_sec = max(1, int(command_idle_ttl_sec))
        self._lock = threading.RLock()
        self._job_locks_guard = threading.Lock()
        self._job_locks: dict[str, list[Any]] = {}
        self._heavy_io_sem = threading.BoundedSemaphore(max(1, int(max_concurrent_heavy_io)))
        self._orphan_cleanup_lock = threading.Lock()
        self._manifests: dict[str, dict[str, dict[str, Any]]] = {}
        self._manifest_delta_bytes: dict[str, int] = {}
        self._manifest_delta_entries: dict[str, int] = {}
        self._manifest_base_hash: dict[str, str | None] = {}
        self._manifest_encoded_meta: dict[str, tuple[int, int]] = {}
        self._tombstones: dict[str, dict[str, Any]] = {}
        self._versions: dict[str, dict[str, list[dict[str, Any]]]] = {}
        self._sessions: dict[str, dict[str, Any]] = {}
        self._session_flush_meta: dict[str, tuple[int, float]] = {}
        self._session_dirty_parts: dict[str, set[Path]] = {}
        self._device_last_seen_mem: dict[str, int] = {}
        self._live_job_overlay: dict[str, dict[str, Any]] = {}
        self._transfer_guard_lock = threading.Lock()
        self._active_transfer_calls = 0
        self._last_transfer_activity_at: float | None = None
        self._active_transfer_calls_by_job: dict[str, int] = {}
        self._last_transfer_activity_by_job: dict[str, float] = {}
        self._manifest_store_svc = ManifestStore(self)
        self._state_store_svc = StateStore(self)
        self._pairing_svc = PairingService(self)
        self._jobs_svc = JobManager(self)
        self._staging_svc = StagingManager(self)
        self._sync_plan_svc = SyncPlanner(self)
        self._sync_fs_svc = SyncFilesystem(self)
        self._sync_commit_svc = SyncCommitter(self)
        self._versions_svc = VersionManager(self)
        self._restore_svc = RestoreService(self)
        self._state = self._load_state()
        if self._reclaim_orphan_staging_locked():
            self._persist_locked()

    @contextlib.contextmanager
    def _job_lock(self, job_id: str):
        """Acquire a per-job reentrant lock.

        Strict lock order: `_job_lock(job_id)` -> `_heavy_io_sem` -> `_lock`.
        Never acquire `_job_lock` while holding `_lock`.
        """
        with self._job_locks_guard:
            entry = self._job_locks.get(job_id)
            if entry is None:
                entry = [threading.RLock(), 0]
                self._job_locks[job_id] = entry
            entry[1] += 1
            lock = entry[0]
        try:
            with lock:
                yield
        finally:
            with self._job_locks_guard:
                entry[1] -= 1
                if entry[1] <= 0 and self._job_locks.get(job_id) is entry:
                    self._job_locks.pop(job_id, None)

    @contextlib.contextmanager
    def _job_locks_ordered(self, job_ids: Iterable[str]):
        """Acquire multiple per-job locks in deterministic ascending order to prevent deadlocks."""
        ordered_ids = sorted({str(jid) for jid in job_ids if isinstance(jid, str) and jid})
        with contextlib.ExitStack() as stack:
            for jid in ordered_ids:
                stack.enter_context(self._job_lock(jid))
            yield

    def update_readiness(self) -> tuple[bool, str]:
        with self._transfer_guard_lock:
            active_calls = self._active_transfer_calls
            last_at = self._last_transfer_activity_at
        if active_calls > 0:
            return True, "正在执行 PC 增量备份传输"
        now = float(self.wall_clock())
        with self._lock:
            jobs = self._state.get("jobs") or []
            transferring = any(
                isinstance(j, dict) and j.get("status") in ("transferring", "confirming")
                for j in jobs
            )
        if transferring and last_at is not None and (now - last_at) < 180.0:
            return True, "PC 增量备份传输尚未结束"
        return False, ""

    @property
    def staging_root(self) -> Path:
        return self.sandbox.pool_staging_dir("pcbackup")

    def _pool_staging_root(self, *args: Any, **kwargs: Any) -> Any:
        return self._manifest_store_svc._pool_staging_root(*args, **kwargs)

    _verify_existing_target_staging_root = staticmethod(ManifestStore._verify_existing_target_staging_root)

    _ensure_target_staging_root = staticmethod(ManifestStore._ensure_target_staging_root)

    def _target_session_staging_dir(self, *args: Any, **kwargs: Any) -> Any:
        return self._manifest_store_svc._target_session_staging_dir(*args, **kwargs)

    def _locate_existing_session_staging_dir(self, *args: Any, **kwargs: Any) -> Any:
        return self._manifest_store_svc._locate_existing_session_staging_dir(*args, **kwargs)

    def _resolve_session_target_logical_locked(self, *args: Any, **kwargs: Any) -> Any:
        return self._manifest_store_svc._resolve_session_target_logical_locked(*args, **kwargs)

    @classmethod
    def _write_bounded_json(cls, *args: Any, **kwargs: Any) -> Any:
        return ManifestStore._write_bounded_json(cls, *args, **kwargs)

    @classmethod
    def _read_bounded_json(cls, *args: Any, **kwargs: Any) -> Any:
        return ManifestStore._read_bounded_json(cls, *args, **kwargs)

    @classmethod
    def _write_commit_journal_json(cls, *args: Any, **kwargs: Any) -> Any:
        return ManifestStore._write_commit_journal_json(cls, *args, **kwargs)

    @classmethod
    def _read_commit_journal_json(cls, *args: Any, **kwargs: Any) -> Any:
        return ManifestStore._read_commit_journal_json(cls, *args, **kwargs)

    @classmethod
    def _extract_session_commit_doc(cls, *args: Any, **kwargs: Any) -> Any:
        return ManifestStore._extract_session_commit_doc(cls, *args, **kwargs)

    def _manifest_file(self, *args: Any, **kwargs: Any) -> Any:
        return self._manifest_store_svc._manifest_file(*args, **kwargs)

    def _manifest_delta_file(self, *args: Any, **kwargs: Any) -> Any:
        return self._manifest_store_svc._manifest_delta_file(*args, **kwargs)

    @classmethod
    def _append_manifest_delta_bytes(cls, *args: Any, **kwargs: Any) -> Any:
        return ManifestStore._append_manifest_delta_bytes(cls, *args, **kwargs)

    def _unlink_manifest_delta_locked(self, *args: Any, **kwargs: Any) -> Any:
        return self._manifest_store_svc._unlink_manifest_delta_locked(*args, **kwargs)

    def _write_manifest_snapshot_locked(self, *args: Any, **kwargs: Any) -> Any:
        return self._manifest_store_svc._write_manifest_snapshot_locked(*args, **kwargs)

    def _compact_manifest_locked(self, *args: Any, **kwargs: Any) -> Any:
        return self._manifest_store_svc._compact_manifest_locked(*args, **kwargs)

    def _read_manifest_snapshot_with_hash(self, *args: Any, **kwargs: Any) -> Any:
        return self._manifest_store_svc._read_manifest_snapshot_with_hash(*args, **kwargs)

    def _manifest_base_hash_locked(self, *args: Any, **kwargs: Any) -> Any:
        return self._manifest_store_svc._manifest_base_hash_locked(*args, **kwargs)

    _manifest_entry_encoded_bytes = staticmethod(ManifestStore._manifest_entry_encoded_bytes)

    def _current_manifest_encoded_meta_locked(self, *args: Any, **kwargs: Any) -> Any:
        return self._manifest_store_svc._current_manifest_encoded_meta_locked(*args, **kwargs)

    def _project_manifest_encoded_meta_locked(self, *args: Any, **kwargs: Any) -> Any:
        return self._manifest_store_svc._project_manifest_encoded_meta_locked(*args, **kwargs)

    def _replay_manifest_delta(self, *args: Any, **kwargs: Any) -> Any:
        return self._manifest_store_svc._replay_manifest_delta(*args, **kwargs)

    def _tombstones_file(self, *args: Any, **kwargs: Any) -> Any:
        return self._manifest_store_svc._tombstones_file(*args, **kwargs)

    def _versions_file(self, *args: Any, **kwargs: Any) -> Any:
        return self._manifest_store_svc._versions_file(*args, **kwargs)

    def _restore_intent_file(self, *args: Any, **kwargs: Any) -> Any:
        return self._manifest_store_svc._restore_intent_file(*args, **kwargs)

    def _session_plan_file(self, *args: Any, **kwargs: Any) -> Any:
        return self._manifest_store_svc._session_plan_file(*args, **kwargs)

    def _session_offsets_file(self, *args: Any, **kwargs: Any) -> Any:
        return self._manifest_store_svc._session_offsets_file(*args, **kwargs)

    def _session_commit_file(self, *args: Any, **kwargs: Any) -> Any:
        return self._manifest_store_svc._session_commit_file(*args, **kwargs)

    def _load_state(self, *args: Any, **kwargs: Any) -> Any:
        return self._state_store_svc._load_state(*args, **kwargs)

    _normalize_tombstones_doc = staticmethod(StateStore._normalize_tombstones_doc)

    _lstat_file_triple = staticmethod(StateStore._lstat_file_triple)

    _write_zero_byte_part_file = staticmethod(StateStore._write_zero_byte_part_file)

    _lstat_matches_file_tombstone = staticmethod(StateStore._lstat_matches_file_tombstone)

    _lstat_matches_dir_tombstone = staticmethod(StateStore._lstat_matches_dir_tombstone)

    def _persist_locked(self, *args: Any, **kwargs: Any) -> Any:
        return self._state_store_svc._persist_locked(*args, **kwargs)

    _normalize_authorized_sources = staticmethod(StateStore._normalize_authorized_sources)

    def _public_device_view(self, *args: Any, **kwargs: Any) -> Any:
        return self._state_store_svc._public_device_view(*args, **kwargs)

    def _public_job_view(self, *args: Any, **kwargs: Any) -> Any:
        return self._state_store_svc._public_job_view(*args, **kwargs)

    def _command_is_expired_locked(self, *args: Any, **kwargs: Any) -> Any:
        return self._state_store_svc._command_is_expired_locked(*args, **kwargs)

    def _reconcile_stale_commands(self, *args: Any, **kwargs: Any) -> Any:
        return self._state_store_svc._reconcile_stale_commands(*args, **kwargs)

    def list_jobs(self, *args: Any, **kwargs: Any) -> Any:
        return self._state_store_svc.list_jobs(*args, **kwargs)

    def list_jobs_for_device(self, *args: Any, **kwargs: Any) -> Any:
        return self._state_store_svc.list_jobs_for_device(*args, **kwargs)

    def list_devices(self, *args: Any, **kwargs: Any) -> Any:
        return self._state_store_svc.list_devices(*args, **kwargs)

    _validate_nas_https_url = staticmethod(PairingService._validate_nas_https_url)

    def create_pairing(self, *args: Any, **kwargs: Any) -> Any:
        return self._pairing_svc.create_pairing(*args, **kwargs)

    def exchange_pairing(self, *args: Any, **kwargs: Any) -> Any:
        return self._pairing_svc.exchange_pairing(*args, **kwargs)

    def authenticate_device_token(self, *args: Any, **kwargs: Any) -> Any:
        return self._pairing_svc.authenticate_device_token(*args, **kwargs)

    def companion_heartbeat(self, *args: Any, **kwargs: Any) -> Any:
        return self._pairing_svc.companion_heartbeat(*args, **kwargs)

    def revoke_device(self, *args: Any, **kwargs: Any) -> Any:
        return self._pairing_svc.revoke_device(*args, **kwargs)

    def create_job(self, *args: Any, **kwargs: Any) -> Any:
        return self._jobs_svc.create_job(*args, **kwargs)

    _paths_overlap = staticmethod(JobManager._paths_overlap)

    _host_paths_overlap = staticmethod(JobManager._host_paths_overlap)

    def _ensure_no_target_conflict_against(self, *args: Any, **kwargs: Any) -> Any:
        return self._jobs_svc._ensure_no_target_conflict_against(*args, **kwargs)

    def _ensure_no_target_conflict_locked(self, *args: Any, **kwargs: Any) -> Any:
        return self._jobs_svc._ensure_no_target_conflict_locked(*args, **kwargs)

    @classmethod
    def _verify_target_regular_file(cls, *args: Any, **kwargs: Any) -> Any:
        return JobManager._verify_target_regular_file(cls, *args, **kwargs)

    def _find_job_locked(self, *args: Any, **kwargs: Any) -> Any:
        return self._jobs_svc._find_job_locked(*args, **kwargs)

    def _verify_job_ownership_locked(self, *args: Any, **kwargs: Any) -> Any:
        return self._jobs_svc._verify_job_ownership_locked(*args, **kwargs)

    def report_job_state(self, *args: Any, **kwargs: Any) -> Any:
        return self._jobs_svc.report_job_state(*args, **kwargs)

    def mutate_job(self, *args: Any, **kwargs: Any) -> Any:
        return self._jobs_svc.mutate_job(*args, **kwargs)

    def _purge_staging_dir_if_exists(self, *args: Any, **kwargs: Any) -> Any:
        return self._staging_svc._purge_staging_dir_if_exists(*args, **kwargs)

    def _purge_target_staging_if_exists(self, *args: Any, **kwargs: Any) -> Any:
        return self._staging_svc._purge_target_staging_if_exists(*args, **kwargs)

    def _reclaim_orphan_staging_locked(self, *args: Any, **kwargs: Any) -> Any:
        return self._staging_svc._reclaim_orphan_staging_locked(*args, **kwargs)

    def _reclaim_orphan_staging_unlocked(self, *args: Any, **kwargs: Any) -> Any:
        return self._staging_svc._reclaim_orphan_staging_unlocked(*args, **kwargs)

    _fsync_part_paths = staticmethod(StagingManager._fsync_part_paths)

    def _discard_dirty_parts_locked(self, *args: Any, **kwargs: Any) -> Any:
        return self._staging_svc._discard_dirty_parts_locked(*args, **kwargs)

    def _detach_session_mem_locked(self, *args: Any, **kwargs: Any) -> Any:
        return self._staging_svc._detach_session_mem_locked(*args, **kwargs)

    def _purge_session_disk_artifacts(self, *args: Any, **kwargs: Any) -> Any:
        return self._staging_svc._purge_session_disk_artifacts(*args, **kwargs)

    def _record_staging_cleanup_result_locked(self, *args: Any, **kwargs: Any) -> Any:
        return self._staging_svc._record_staging_cleanup_result_locked(*args, **kwargs)

    def _finish_session_artifact_cleanup(self, *args: Any, **kwargs: Any) -> Any:
        return self._staging_svc._finish_session_artifact_cleanup(*args, **kwargs)

    @classmethod
    def _locate_matching_tombstone_file(cls, *args: Any, **kwargs: Any) -> Any:
        return StagingManager._locate_matching_tombstone_file(cls, *args, **kwargs)

    def _reconcile_interrupted_commit(self, *args: Any, **kwargs: Any) -> Any:
        return self._staging_svc._reconcile_interrupted_commit(*args, **kwargs)

    def get_resumable_session(self, *args: Any, **kwargs: Any) -> Any:
        return self._sync_plan_svc.get_resumable_session(*args, **kwargs)

    @_tracked_transfer_call
    def plan_incremental_sync(self, *args: Any, **kwargs: Any) -> Any:
        return self._sync_plan_svc.plan_incremental_sync(*args, **kwargs)

    @_tracked_transfer_call
    def upload_chunk(self, *args: Any, **kwargs: Any) -> Any:
        return self._sync_plan_svc.upload_chunk(*args, **kwargs)

    _preflight_verify_no_symlinks = staticmethod(SyncFilesystem._preflight_verify_no_symlinks)

    _locate_existing_regular_file_no_symlink = staticmethod(SyncFilesystem._locate_existing_regular_file_no_symlink)

    _locate_existing_dir_no_symlink = staticmethod(SyncFilesystem._locate_existing_dir_no_symlink)

    @classmethod
    def _ensure_no_foreign_path_type_conflict(cls, *args: Any, **kwargs: Any) -> Any:
        return SyncFilesystem._ensure_no_foreign_path_type_conflict(cls, *args, **kwargs)

    _bounded_tombstone_name = staticmethod(SyncFilesystem._bounded_tombstone_name)

    @classmethod
    def _plan_dir_tombstone(cls, *args: Any, **kwargs: Any) -> Any:
        return SyncFilesystem._plan_dir_tombstone(cls, *args, **kwargs)

    @classmethod
    def _tombstone_directory_for_file_transition(cls, *args: Any, **kwargs: Any) -> Any:
        return SyncFilesystem._tombstone_directory_for_file_transition(cls, *args, **kwargs)

    _verify_safe_subpath = staticmethod(SyncFilesystem._verify_safe_subpath)

    @classmethod
    def _stream_verify_part_file(cls, *args: Any, **kwargs: Any) -> Any:
        return SyncFilesystem._stream_verify_part_file(cls, *args, **kwargs)

    @classmethod
    def _stream_atomic_replace(cls, *args: Any, **kwargs: Any) -> Any:
        return SyncFilesystem._stream_atomic_replace(cls, *args, **kwargs)

    _normalize_exclude_rel_paths = staticmethod(SyncFilesystem._normalize_exclude_rel_paths)

    @_tracked_transfer_call
    def commit_incremental_sync(self, *args: Any, **kwargs: Any) -> Any:
        return self._sync_commit_svc.commit_incremental_sync(*args, **kwargs)

    def _persist_commit_manifest(self, *args: Any, **kwargs: Any) -> Any:
        return self._sync_commit_svc._persist_commit_manifest(*args, **kwargs)

    _version_sort_key = staticmethod(VersionManager._version_sort_key)

    def _next_version_seq_locked(self, *args: Any, **kwargs: Any) -> Any:
        return self._versions_svc._next_version_seq_locked(*args, **kwargs)

    @classmethod
    def _normalize_versions_doc(cls, *args: Any, **kwargs: Any) -> Any:
        return VersionManager._normalize_versions_doc(cls, *args, **kwargs)

    _compute_versions_totals = staticmethod(VersionManager._compute_versions_totals)

    _verify_existing_versions_dir = staticmethod(VersionManager._verify_existing_versions_dir)

    _ensure_versions_dir = staticmethod(VersionManager._ensure_versions_dir)

    def _version_blob_exists(self, *args: Any, **kwargs: Any) -> Any:
        return self._versions_svc._version_blob_exists(*args, **kwargs)

    def _verified_existing_file_sha(self, *args: Any, **kwargs: Any) -> Any:
        return self._versions_svc._verified_existing_file_sha(*args, **kwargs)

    def _persist_versions_index_locked(self, *args: Any, **kwargs: Any) -> Any:
        return self._versions_svc._persist_versions_index_locked(*args, **kwargs)

    def _archive_file_revision_locked(self, *args: Any, **kwargs: Any) -> Any:
        return self._versions_svc._archive_file_revision_locked(*args, **kwargs)

    def _merge_archived_versions_locked(self, *args: Any, **kwargs: Any) -> Any:
        return self._versions_svc._merge_archived_versions_locked(*args, **kwargs)

    def _unlink_version_blob_safe(self, *args: Any, **kwargs: Any) -> Any:
        return self._versions_svc._unlink_version_blob_safe(*args, **kwargs)

    def _prune_versions_locked(self, *args: Any, **kwargs: Any) -> Any:
        return self._versions_svc._prune_versions_locked(*args, **kwargs)

    def update_job_retention(self, *args: Any, **kwargs: Any) -> Any:
        return self._versions_svc.update_job_retention(*args, **kwargs)

    _resolve_browse_dir_no_symlink = staticmethod(RestoreService._resolve_browse_dir_no_symlink)

    def browse_job_files(self, *args: Any, **kwargs: Any) -> Any:
        return self._restore_svc.browse_job_files(*args, **kwargs)

    def list_file_versions(self, *args: Any, **kwargs: Any) -> Any:
        return self._restore_svc.list_file_versions(*args, **kwargs)

    def _resolve_source_file_locked(self, *args: Any, **kwargs: Any) -> Any:
        return self._restore_svc._resolve_source_file_locked(*args, **kwargs)

    def open_download_file(self, *args: Any, **kwargs: Any) -> Any:
        return self._restore_svc.open_download_file(*args, **kwargs)

    def _record_pre_restore_version(self, *args: Any, **kwargs: Any) -> Any:
        return self._restore_svc._record_pre_restore_version(*args, **kwargs)

    def _complete_restore_intent(self, *args: Any, **kwargs: Any) -> Any:
        return self._restore_svc._complete_restore_intent(*args, **kwargs)

    def _reconcile_pending_restore(self, *args: Any, **kwargs: Any) -> Any:
        return self._restore_svc._reconcile_pending_restore(*args, **kwargs)

    def restore_file_version(self, *args: Any, **kwargs: Any) -> Any:
        return self._restore_svc.restore_file_version(*args, **kwargs)

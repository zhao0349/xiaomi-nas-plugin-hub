"""Transfer execution engine mixin for CloudSyncBackend."""

from __future__ import annotations

import contextlib
import copy
import re
import stat
from shared.plugin_runtime.private_io import read_regular_file_bytes
from .policy import (
    MAX_BACKEND_STATE_JSON_BYTES,
    PROGRESS_PERSIST_INTERVAL_BYTES,
    PROGRESS_PERSIST_INTERVAL_SEC,
    _append_bounded_private_bytes,
    _default_task_filters,
    _encode_bounded_private_json,
    _read_bounded_private_json,
    _write_bounded_private_json,
)

import hashlib
import logging
import os
import time
from collections.abc import Callable, Iterator
from http import HTTPStatus
from pathlib import Path
from typing import Any, BinaryIO

from shared.plugin_runtime.errors import SecurityBoundaryError
from shared.plugin_runtime.private_io import atomic_write_private_bytes, ensure_private_dir
from .files import _prepare_safe_dest_path
from .io_guard import TransferIoGuard, _open_regular_file_rb, _publish_download, _verify_part
from .policy import (
    SCHEDULE_INTERVAL_SECONDS,
    CloudProviderError,
    _TransferJobAborted,
    _cs_log,
)


class CloudSyncTransferMixin:
    """Executes queued upload, download, and bidirectional transfer jobs with checkpoint fencing."""

    def _execute_transfer_job(
        self,
        worker_epoch: int,
        account_id: str,
        task_id: str,
        run_seq: int,
    ) -> None:
        if self._stop_event.is_set():
            return
        job_key = (worker_epoch, account_id, task_id, run_seq)
        with self._lock:
            if not self._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                return
            self._active_job = job_key
            acct = self._state["accounts"][account_id]
            task = next(t for t in acct.get("tasks", []) if t["id"] == task_id)
            saved_app_id = str(self._state.get("savedAppId") or "")
            access_token = str(acct.get("accessToken") or "")
            direction = str(task["direction"])
            nas_path = str(task["nasPath"])
            cloud_path = str(task["cloudPath"])
            resume_offset = int(task.get("checkpointOffsetBytes", 0))
            task_filters = copy.deepcopy(task.get("filters") or _default_task_filters())
            task_upload_limit_kbps = max(0, int(task.get("uploadLimitKbps") or 0))
            task_download_limit_kbps = max(0, int(task.get("downloadLimitKbps") or 0))
            task_conflict_policy = str(task.get("conflictPolicy") or "conflict_copy")
            self._confirmed_checkpoint_progress[(account_id, task_id)] = (
                run_seq,
                resume_offset,
                int(task.get("percent", 0)),
            )
            self._acquire_io_handle_locked(account_id, task_id)

        dirty_progress = False
        dir_io_held = True
        job_io_guard: TransferIoGuard | None = None
        try:
            try:
                try:
                    if direction == "upload":
                        _, host_nas_dir = self.sandbox.require_existing_host_dir(nas_path)
                    else:
                        _, host_nas_dir = self.sandbox.ensure_host_dir(nas_path)
                        download_owner = self.sandbox.data_owner_ids()
                finally:
                    dir_io_held = False
                    self._release_io_handle(account_id, task_id)
            except SecurityBoundaryError as exc:
                with self._lock:
                    if not self._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                        return
                    cur_acct = self._state["accounts"][account_id]
                    cur_task = next(t for t in cur_acct.get("tasks", []) if t["id"] == task_id)
                    cur_offset = int(cur_task.get("checkpointOffsetBytes", 0))
                    cur_pct = int(cur_task.get("percent", 0))
                    cur_task["status"] = "paused"
                    cur_task["serverConfirmedCompleted"] = False
                    cur_task["lastRunText"] = f"同步中断已保存断点：{exc.message}"
                    if (
                        exc.code == "DATA_POOL_NOT_READY"
                        and str(cur_task.get("schedule") or "manual") in SCHEDULE_INTERVAL_SECONDS
                    ):
                        cur_task["retryOnSchedule"] = True
                    cur_acct.setdefault("checkpoints", {})[task_id] = {
                        "offsetBytes": cur_offset,
                        "percent": cur_pct,
                        "savedAt": int(self.wall_clock()),
                    }
                    try:
                        ckpt_file = self._account_work_dir(account_id) / "checkpoints.json"
                        _write_bounded_private_json(
                            ckpt_file,
                            cur_acct["checkpoints"],
                            max_bytes=MAX_BACKEND_STATE_JSON_BYTES,
                        )
                    except (OSError, SecurityBoundaryError):
                        pass
                    try:
                        self._persist_locked()
                    except (OSError, SecurityBoundaryError):
                        cur_task["lastRunText"] = f"{cur_task['lastRunText']}（状态落盘失败，请检查存储空间）"
                _cs_log(
                    self.provider_id,
                    logging.WARNING,
                    "cloudsync_job_paused",
                    task_id=task_id,
                    direction=direction,
                    error_code=exc.code,
                )
                return
            acct_slug = self._account_storage_slug(account_id)
            backend_ref = self

            def _record_partial_locked(artifact_path: Path) -> None:
                cur_acct = backend_ref._state["accounts"].get(account_id)
                if not isinstance(cur_acct, dict):
                    return
                cur_task = next((t for t in cur_acct.get("tasks", []) if t["id"] == task_id), None)
                if cur_task is None or int(cur_task.get("runSeq", 0)) != run_seq:
                    return
                prev_partials = list(cur_task.get("partialArtifacts") or [])
                p_str = str(artifact_path)
                if p_str not in prev_partials:
                    cur_task["partialArtifacts"] = [*prev_partials, p_str]
                    try:
                        backend_ref._persist_locked()
                    except Exception:
                        cur_task["partialArtifacts"] = prev_partials
                        raise

            def _unrecord_partial_locked(artifact_path: Path) -> None:
                cur_acct = backend_ref._state["accounts"].get(account_id)
                if not isinstance(cur_acct, dict):
                    return
                cur_task = next((t for t in cur_acct.get("tasks", []) if t["id"] == task_id), None)
                if cur_task is None or int(cur_task.get("runSeq", 0)) != run_seq:
                    return
                p_str = str(artifact_path)
                prev_partials = list(cur_task.get("partialArtifacts") or [])
                if p_str in prev_partials:
                    cur_task["partialArtifacts"] = [x for x in prev_partials if x != p_str]
                    try:
                        backend_ref._persist_locked()
                    except (OSError, SecurityBoundaryError):
                        cur_task["partialArtifacts"] = prev_partials

            def _upload_session_path_unlocked(session_key: str) -> Path:
                cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", session_key)
                if len(session_key) <= 64 and cleaned == session_key:
                    safe_key = cleaned or "upload"
                else:
                    digest = hashlib.sha256(session_key.encode("utf-8")).hexdigest()[:16]
                    safe_key = f"{(cleaned[:56] or 'upload')}-{digest}"
                return backend_ref.state_dir / "accounts" / acct_slug / "partials" / f"{task_id}-{safe_key}.upload-session.json"

            class _BackendJobIoGuard(TransferIoGuard):
                @contextlib.contextmanager
                def upload_read(self):
                    # Count local reads, not the network wait between HTTP body reads.
                    with backend_ref._lock:
                        if not backend_ref._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                            raise _TransferJobAborted()
                        backend_ref._acquire_io_handle_locked(account_id, task_id)
                    try:
                        yield
                    finally:
                        backend_ref._release_io_handle(account_id, task_id)

                def ensure_download_space(self, needed_bytes: int) -> None:
                    backend_ref.sandbox.assert_pool_space_available(needed_bytes)

                def is_live(self) -> bool:
                    with backend_ref._lock:
                        return backend_ref._is_job_live_locked(worker_epoch, account_id, task_id, run_seq)

                @contextlib.contextmanager
                def open_part_writer(
                    self,
                    part_path: Path,
                    dest_file: Path,
                    *,
                    save_root: Path,
                    rel_posix: str,
                ) -> Iterator[BinaryIO | None]:
                    pfh: BinaryIO | None = None
                    with backend_ref._lock:
                        if not backend_ref._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                            pfh = None
                        else:
                            backend_ref.sandbox.ensure_pool_ready()
                            target = _prepare_safe_dest_path(save_root, rel_posix, create_dirs=False)
                            backend_ref.sandbox._mkdir_segments_below_pool(target.parent)
                            if part_path.is_symlink():
                                raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "断点分片文件包含非法符号链接")
                            _record_partial_locked(part_path)
                            open_flags = (
                                os.O_RDWR
                                | os.O_CREAT
                                | getattr(os, "O_NOFOLLOW", 0)
                                | getattr(os, "O_CLOEXEC", 0)
                                | getattr(os, "O_BINARY", 0)
                            )
                            fd = os.open(part_path, open_flags, 0o600)
                            try:
                                st_fd = os.fstat(fd)
                                if not stat.S_ISREG(st_fd.st_mode):
                                    raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "断点分片文件必须为常规文件")
                                if hasattr(os, "fchmod") and stat.S_IMODE(st_fd.st_mode) != 0o600:
                                    os.fchmod(fd, 0o600)
                                pfh = os.fdopen(fd, "r+b")
                            except Exception:
                                os.close(fd)
                                raise
                            backend_ref._acquire_io_handle_locked(account_id, task_id)

                    if pfh is None:
                        yield None
                        return
                    try:
                        yield pfh
                    finally:
                        try:
                            pfh.close()
                        finally:
                            backend_ref._release_io_handle(account_id, task_id)

                def verify_and_commit_part(
                    self,
                    part_path: Path,
                    dest_file: Path,
                    *,
                    expected_size: int,
                    expected_sha1_lower: str,
                ) -> bool:
                    with backend_ref._lock:
                        if not backend_ref._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                            return False
                        backend_ref._acquire_io_handle_locked(account_id, task_id)

                    try:
                        with _open_regular_file_rb(part_path) as part:
                            verified = _verify_part(part, expected_size, expected_sha1_lower, self.is_live)
                            if verified is None:
                                return False
                            with backend_ref._lock:
                                if not backend_ref._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                                    return False
                                _publish_download(part, part_path, dest_file, verified, download_owner,
                                                  provider_id=backend_ref.provider_id)
                                _unrecord_partial_locked(part_path)
                                return True
                    finally:
                        backend_ref._release_io_handle(account_id, task_id)

                def read_upload_state(
                    self,
                    session_key: str,
                    *,
                    upload_state_factory: Callable[[str], Path] | None,
                ) -> dict[str, Any] | None:
                    with backend_ref._lock:
                        if not backend_ref._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                            return None
                        sess_path = _upload_session_path_unlocked(session_key)
                        loaded = _read_bounded_private_json(
                            sess_path, default=None, max_bytes=self.max_state_bytes
                        )
                        return loaded if isinstance(loaded, dict) else None

                def _is_ledger_state_op_allowed_locked(self) -> bool:
                    if backend_ref._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                        return True
                    if bool(getattr(self._allow_pausing_flush_local, "active", False)):
                        return backend_ref._is_job_pausing_flush_allowed_locked(
                            worker_epoch, account_id, task_id, run_seq
                        )
                    return False

                def is_ledger_flush_live(self) -> bool:
                    with backend_ref._lock:
                        return self._is_ledger_state_op_allowed_locked()

                def save_upload_state(
                    self,
                    session_key: str,
                    payload: dict[str, Any],
                    *,
                    upload_state_factory: Callable[[str], Path] | None,
                ) -> bool:
                    encoded = _encode_bounded_private_json(payload, max_bytes=self.max_state_bytes)
                    with backend_ref._lock:
                        if not self._is_ledger_state_op_allowed_locked():
                            return False
                        sess_path = _upload_session_path_unlocked(session_key)
                        ensure_private_dir(sess_path.parent, mode=0o700)
                        _record_partial_locked(sess_path)
                        try:
                            atomic_write_private_bytes(sess_path, encoded, mode=0o600)
                        except Exception:
                            if not sess_path.exists():
                                _unrecord_partial_locked(sess_path)
                            raise
                        return True

                def read_upload_state_bytes(
                    self,
                    session_key: str,
                    *,
                    upload_state_factory: Callable[[str], Path] | None,
                ) -> bytes | None:
                    with backend_ref._lock:
                        if not self._is_ledger_state_op_allowed_locked():
                            return None
                        sess_path = _upload_session_path_unlocked(session_key)
                        if not sess_path.exists() and not sess_path.is_symlink():
                            return None
                        return read_regular_file_bytes(sess_path, max_bytes=self.max_state_bytes)

                def get_upload_state_size(
                    self,
                    session_key: str,
                    *,
                    upload_state_factory: Callable[[str], Path] | None,
                ) -> int:
                    with backend_ref._lock:
                        if not self._is_ledger_state_op_allowed_locked():
                            return 0
                        sess_path = _upload_session_path_unlocked(session_key)
                        try:
                            st = os.lstat(sess_path)
                            return int(st.st_size) if stat.S_ISREG(st.st_mode) else 0
                        except FileNotFoundError:
                            return 0

                def append_upload_state_bytes(
                    self,
                    session_key: str,
                    data: bytes,
                    *,
                    upload_state_factory: Callable[[str], Path] | None,
                ) -> int | None:
                    if len(data) > self.max_state_bytes:
                        raise SecurityBoundaryError(
                            "FILE_TOO_LARGE",
                            "云同步状态元数据序列化体积超出安全读写上限",
                            int(HTTPStatus.BAD_REQUEST),
                        )
                    with backend_ref._lock:
                        if not self._is_ledger_state_op_allowed_locked():
                            return None
                        sess_path = _upload_session_path_unlocked(session_key)
                        ensure_private_dir(sess_path.parent, mode=0o700)
                        _record_partial_locked(sess_path)
                        try:
                            return _append_bounded_private_bytes(
                                sess_path,
                                data,
                                max_bytes=self.max_state_bytes,
                                mode=0o600,
                            )
                        except Exception:
                            if not sess_path.exists():
                                _unrecord_partial_locked(sess_path)
                            raise

                def clear_upload_state(
                    self,
                    session_key: str,
                    *,
                    upload_state_factory: Callable[[str], Path] | None,
                ) -> None:
                    with backend_ref._lock:
                        if not self._is_ledger_state_op_allowed_locked():
                            return
                        sess_path = _upload_session_path_unlocked(session_key)
                        try:
                            backend_ref._artifact_remover(sess_path)
                        except OSError:
                            pass
                        _unrecord_partial_locked(sess_path)

                def _read_manifest_doc(
                    self,
                    manifest_key: str,
                    *,
                    upload_state_factory: Callable[[str], Path] | None = None,
                ) -> dict[str, Any] | None:
                    with backend_ref._lock:
                        if not backend_ref._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                            return None
                        m_path = (
                            backend_ref.state_dir
                            / "accounts"
                            / acct_slug
                            / "manifests"
                            / f"{task_id}-{manifest_key}.manifest.json"
                        )
                        loaded = _read_bounded_private_json(
                            m_path, default=None, max_bytes=self.max_state_bytes
                        )
                        return loaded if isinstance(loaded, dict) else None

                def _save_manifest_doc(
                    self,
                    manifest_key: str,
                    payload: dict[str, Any],
                    *,
                    upload_state_factory: Callable[[str], Path] | None = None,
                ) -> bool:
                    encoded = _encode_bounded_private_json(payload, max_bytes=self.max_state_bytes)
                    with backend_ref._lock:
                        if not backend_ref._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                            return False
                        m_dir = ensure_private_dir(
                            backend_ref.state_dir / "accounts" / acct_slug / "manifests",
                            mode=0o700,
                        )
                        atomic_write_private_bytes(
                            m_dir / f"{task_id}-{manifest_key}.manifest.json",
                            encoded,
                            mode=0o600,
                        )
                        return True

                def _find_legacy_manifest_scopes(
                    self,
                    *, norm_cloud: str, target_root_id: str, exclude_scope: str,
                    upload_state_factory: Callable[[str], Path] | None = None,
                ) -> list[tuple[str, dict[str, Any]]]:
                    if not self.is_live() or not target_root_id:
                        return []
                    m_dir = backend_ref.state_dir / "accounts" / acct_slug / "manifests"
                    if m_dir.is_symlink() or not m_dir.is_dir():
                        return []
                    matches = []
                    prefix = f"{task_id}-"
                    suffix = "-header.manifest.json"
                    for path in sorted(m_dir.glob(f"{prefix}*{suffix}")):
                        scope = path.name[len(prefix):-len(suffix)]
                        if scope == exclude_scope or not re.fullmatch(r"[0-9a-f]{16}", scope):
                            continue
                        doc = self._read_manifest_doc(f"{scope}-header")
                        if isinstance(doc, dict) and doc.get("cloudPath") == norm_cloud and doc.get("targetRootId") == target_root_id:
                            matches.append((scope, doc))
                    return matches

                def _clear_manifest_doc(
                    self,
                    manifest_key: str,
                    *,
                    upload_state_factory: Callable[[str], Path] | None = None,
                ) -> None:
                    with backend_ref._lock:
                        if not backend_ref._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                            return
                        m_path = (
                            backend_ref.state_dir
                            / "accounts"
                            / acct_slug
                            / "manifests"
                            / f"{task_id}-{manifest_key}.manifest.json"
                        )
                        try:
                            backend_ref._artifact_remover(m_path)
                        except OSError:
                            pass

                def record_transfer_event(
                    self,
                    *,
                    path: str,
                    direction: str,
                    status: str,
                    bytes_count: int,
                    reason: str = "",
                ) -> None:
                    backend_ref._append_task_history(
                        account_id,
                        task_id,
                        path=path,
                        direction=direction,
                        status=status,
                        bytes_count=bytes_count,
                        reason=reason,
                    )

                def read_baseline_ledger(
                    self,
                    *,
                    cloud_path: str,
                    upload_state_factory: Callable[[str], Path] | None = None,
                ) -> dict[str, dict[str, Any]]:
                    with backend_ref._lock:
                        if not backend_ref._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                            return {}
                        b_path = backend_ref._task_baseline_path(account_id, task_id)
                        loaded = _read_bounded_private_json(
                            b_path, default=None, max_bytes=MAX_BACKEND_STATE_JSON_BYTES
                        )
                        if (
                            isinstance(loaded, dict)
                            and loaded.get("cloudPath") == ((cloud_path or "/").rstrip("/") or "/")
                            and isinstance(loaded.get("files"), dict)
                        ):
                            return {
                                str(k): dict(v)
                                for k, v in loaded["files"].items()
                                if isinstance(k, str) and isinstance(v, dict)
                            }
                        return {}

                def save_baseline_ledger(
                    self,
                    files_map: dict[str, dict[str, Any]],
                    *,
                    cloud_path: str,
                    upload_state_factory: Callable[[str], Path] | None = None,
                ) -> bool:
                    norm_cloud = (cloud_path or "/").rstrip("/") or "/"
                    payload = {
                        "version": 1,
                        "cloudPath": norm_cloud,
                        "updatedAt": int(backend_ref.wall_clock()),
                        "files": {str(k): dict(v) for k, v in (files_map or {}).items()},
                    }
                    encoded = _encode_bounded_private_json(payload, max_bytes=MAX_BACKEND_STATE_JSON_BYTES)
                    with backend_ref._lock:
                        if not backend_ref._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                            return False
                        b_path = backend_ref._task_baseline_path(account_id, task_id)
                        ensure_private_dir(b_path.parent, mode=0o700)
                        atomic_write_private_bytes(b_path, encoded, mode=0o600)
                        return True

                def clear_baseline_ledger(
                    self,
                    *,
                    upload_state_factory: Callable[[str], Path] | None = None,
                ) -> None:
                    with backend_ref._lock:
                        if not backend_ref._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                            return
                        b_path = backend_ref._task_baseline_path(account_id, task_id)
                        try:
                            backend_ref._artifact_remover(b_path)
                        except OSError:
                            pass

            job_io_guard = _BackendJobIoGuard(
                filters=task_filters,
                upload_limit_kbps=task_upload_limit_kbps,
                download_limit_kbps=task_download_limit_kbps,
                conflict_policy=task_conflict_policy,
                wall_clock=self.wall_clock,
            )
            with self._lock:
                self._active_job_guard = job_io_guard
                self._active_job_guard_key = (account_id, task_id)

            def _make_partial_file(rel_name: str) -> Path:
                safe_rel = re.sub(r"[^A-Za-z0-9._-]", "_", rel_name)[:56] or "chunk"
                rel_digest = hashlib.sha1(rel_name.encode("utf-8")).hexdigest()[:16]
                part_path = (
                    host_nas_dir.resolve()
                    / f".{self.provider_id}.{acct_slug}.{task_id}.{safe_rel}.{rel_digest}.part"
                )
                with self._lock:
                    if not self._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                        raise _TransferJobAborted()
                    _record_partial_locked(part_path)
                return part_path

            last_persisted_offset = max(0, int(resume_offset))
            last_persisted_mono = time.monotonic()

            def _on_progress(pct: int, offset_b: int, confirmed: bool) -> bool:
                nonlocal last_persisted_offset, last_persisted_mono, dirty_progress
                if self._stop_event.is_set():
                    return False
                clamped_pct = max(0, min(100, int(pct)))
                cur_offset = max(0, int(offset_b))
                now_mono = time.monotonic()
                should_persist = (
                    clamped_pct >= 100
                    or cur_offset < last_persisted_offset
                    or (cur_offset - last_persisted_offset) >= PROGRESS_PERSIST_INTERVAL_BYTES
                    or (now_mono - last_persisted_mono) >= PROGRESS_PERSIST_INTERVAL_SEC
                )
                ledger_confirmed_now = False
                if should_persist and not confirmed:
                    if not job_io_guard.flush_active_ledger():
                        return False
                    ledger_confirmed_now = True
                elif not confirmed and not job_io_guard.has_pending_ledger_changes():
                    ledger_confirmed_now = True
                with self._lock:
                    if not self._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                        return False
                    cur_acct = self._state["accounts"][account_id]
                    cur_task = next(t for t in cur_acct.get("tasks", []) if t["id"] == task_id)
                    if clamped_pct >= 100 and confirmed:
                        prev_task = copy.deepcopy(cur_task)
                        prev_ckpts = copy.deepcopy(cur_acct.get("checkpoints") or {})
                        prev_deferred = list(cur_acct.get("deferredPartialCleanup") or [])
                        prev_completed = copy.deepcopy(cur_acct.get("completedPaths") or [])
                        prev_exc = self._state.get("exceptionType")
                        updated = self.update_worker_progress(
                            worker_epoch=worker_epoch,
                            account_id=account_id,
                            task_id=task_id,
                            percent=clamped_pct,
                            offset_bytes=cur_offset,
                            remote_confirmed=True,
                            persist=False,
                        )
                        if updated:
                            (cur_acct.get("checkpoints") or {}).pop(task_id, None)
                            sched = str(cur_task.get("schedule") or "manual")
                            if sched in SCHEDULE_INTERVAL_SECONDS:
                                cur_task["nextRunAt"] = int(self.wall_clock()) + SCHEDULE_INTERVAL_SECONDS[sched]
                            if self._state.get("exceptionType") == "network_unreachable":
                                self._state["exceptionType"] = None
                            try:
                                self._persist_locked()
                            except Exception:
                                cur_task.clear()
                                cur_task.update(prev_task)
                                cur_acct["checkpoints"] = prev_ckpts
                                cur_acct["deferredPartialCleanup"] = prev_deferred
                                cur_acct["completedPaths"] = prev_completed
                                self._state["exceptionType"] = prev_exc
                                raise
                            last_persisted_offset = cur_offset
                            last_persisted_mono = now_mono
                            dirty_progress = False
                            _cs_log(
                                self.provider_id,
                                logging.INFO,
                                "cloudsync_job_completed",
                                task_id=task_id,
                                direction=direction,
                                bytes=cur_offset,
                            )
                        return updated
                    if clamped_pct >= 100:
                        updated = self.update_worker_progress(
                            worker_epoch=worker_epoch,
                            account_id=account_id,
                            task_id=task_id,
                            percent=clamped_pct,
                            offset_bytes=cur_offset,
                            remote_confirmed=False,
                            persist=True,
                        )
                        if updated:
                            last_persisted_offset = cur_offset
                            last_persisted_mono = now_mono
                            dirty_progress = False
                            if ledger_confirmed_now:
                                self._confirmed_checkpoint_progress[(account_id, task_id)] = (
                                    run_seq,
                                    cur_offset,
                                    clamped_pct,
                                )
                        return updated
                    updated = self.update_worker_progress(
                        worker_epoch=worker_epoch,
                        account_id=account_id,
                        task_id=task_id,
                        percent=clamped_pct,
                        offset_bytes=cur_offset,
                        remote_confirmed=False,
                        persist=should_persist,
                    )
                    if updated:
                        if ledger_confirmed_now:
                            self._confirmed_checkpoint_progress[(account_id, task_id)] = (
                                run_seq,
                                cur_offset,
                                clamped_pct,
                            )
                        if should_persist:
                            last_persisted_offset = cur_offset
                            last_persisted_mono = now_mono
                            dirty_progress = False
                        elif cur_offset != last_persisted_offset:
                            dirty_progress = True
                    return updated

            def _make_upload_state_file(session_key: str) -> Path:
                with self._lock:
                    if not self._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                        raise _TransferJobAborted()
                    sess_path = _upload_session_path_unlocked(session_key)
                    ensure_private_dir(sess_path.parent, mode=0o700)
                    _record_partial_locked(sess_path)
                    return sess_path

            with self._lock:
                if not self._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                    return
            used_access_token = access_token
            try:
                try:
                    sync_res = self.gateway.execute_resumable_sync(
                        provider_id=self.provider_id,
                        app_id=saved_app_id,
                        access_token=access_token,
                        direction=direction,
                        host_nas_dir=host_nas_dir,
                        cloud_path=cloud_path,
                        resume_offset_bytes=resume_offset,
                        partial_file_factory=_make_partial_file,
                        progress_callback=_on_progress,
                        upload_state_factory=_make_upload_state_file,
                        io_guard=job_io_guard,
                    )
                except CloudProviderError as sync_exc:
                    if sync_exc.reason != "auth_expired":
                        raise
                    renewed_access = self._try_refresh_account_token(
                        expected_epoch=worker_epoch,
                        account_id=account_id,
                        app_id=saved_app_id,
                        failed_access_token=access_token,
                    )
                    if not renewed_access:
                        raise
                    used_access_token = renewed_access
                    with self._lock:
                        if not self._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                            return
                        cur_acct_retry = self._state["accounts"][account_id]
                        cur_task_retry = next(t for t in cur_acct_retry.get("tasks", []) if t["id"] == task_id)
                        retry_offset = int(cur_task_retry.get("checkpointOffsetBytes", resume_offset))
                    sync_res = self.gateway.execute_resumable_sync(
                        provider_id=self.provider_id,
                        app_id=saved_app_id,
                        access_token=renewed_access,
                        direction=direction,
                        host_nas_dir=host_nas_dir,
                        cloud_path=cloud_path,
                        resume_offset_bytes=retry_offset,
                        partial_file_factory=_make_partial_file,
                        progress_callback=_on_progress,
                        upload_state_factory=_make_upload_state_file,
                        io_guard=job_io_guard,
                    )
                if isinstance(sync_res, dict) and sync_res.get("verificationRequired"):
                    unverified_list = sync_res.get("unverifiedPaths") or []
                    with self._lock:
                        if self._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                            cur_acct = self._state["accounts"][account_id]
                            cur_task = next(t for t in cur_acct.get("tasks", []) if t["id"] == task_id)
                            cur_task["status"] = "paused"
                            cur_task["serverConfirmedCompleted"] = False
                            cur_task["lastRunText"] = (
                                f"双向同步待核实：有 {len(unverified_list)} 个文件未能确认云端内容一致，已保留原基线"
                            )
                            try:
                                self._persist_locked()
                                dirty_progress = False
                            except (OSError, SecurityBoundaryError):
                                pass
            except _TransferJobAborted:
                return
            except (CloudProviderError, SecurityBoundaryError, OSError) as exc:
                with self._lock:
                    if not self._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                        return
                    cur_acct = self._state["accounts"][account_id]
                    cur_task = next(t for t in cur_acct.get("tasks", []) if t["id"] == task_id)
                    ckpts = cur_acct.setdefault("checkpoints", {})
                    prev_ckpt = ckpts.get(task_id)
                    ledger_unflushed = (
                        job_io_guard.has_unflushed_ledger_failure()
                        or job_io_guard.has_pending_ledger_changes()
                    )
                    if ledger_unflushed:
                        cur_offset, cur_pct = self._resolve_confirmed_checkpoint_locked(
                            account_id,
                            cur_task,
                            prev_ckpt if isinstance(prev_ckpt, dict) else None,
                        )
                        cur_task["checkpointOffsetBytes"] = cur_offset
                        cur_task["percent"] = cur_pct
                    else:
                        cur_offset = int(cur_task.get("checkpointOffsetBytes", 0))
                        cur_pct = int(cur_task.get("percent", 0))
                    cur_task["status"] = "paused"
                    cur_task["serverConfirmedCompleted"] = False
                    if isinstance(exc, (CloudProviderError, SecurityBoundaryError)):
                        err_summary = exc.message
                    else:
                        err_summary = f"本地文件或存储读写异常 ({exc.strerror or type(exc).__name__})"
                    if ledger_unflushed:
                        cur_task["lastRunText"] = (
                            f"同步中断（账本落盘未确认，断点已回退至上次已保存进度）：{err_summary}"
                        )
                    else:
                        cur_task["lastRunText"] = f"同步中断已保存断点：{err_summary}"
                    self._append_task_history(
                        account_id,
                        task_id,
                        path=cloud_path if direction == "download" else nas_path,
                        direction=direction,
                        status="failed",
                        bytes_count=cur_offset,
                        reason=err_summary,
                        flush=True,
                    )
                    ckpts[task_id] = {
                        "offsetBytes": cur_offset,
                        "percent": cur_pct,
                        "savedAt": int(self.wall_clock()),
                    }
                    if isinstance(exc, CloudProviderError):
                        mapped_exc = {
                            "invalid_app_id": "app_id_invalid",
                            "auth_expired": "auth_expired",
                        }.get(exc.reason, "network_unreachable")
                        if str(cur_task.get("schedule") or "manual") in SCHEDULE_INTERVAL_SECONDS:
                            cur_task["retryOnSchedule"] = True
                        cur_live_tok = str(cur_acct.get("accessToken") or "").strip()
                        if mapped_exc != "auth_expired" or not cur_live_tok or cur_live_tok == used_access_token:
                            self._state["exceptionType"] = mapped_exc
                    elif (
                        isinstance(exc, SecurityBoundaryError)
                        and exc.code in ("DATA_POOL_NOT_READY", "TOKEN_PERSIST_FAILED")
                        and str(cur_task.get("schedule") or "manual") in SCHEDULE_INTERVAL_SECONDS
                    ):
                        cur_task["retryOnSchedule"] = True
                    elif isinstance(exc, OSError) and not isinstance(exc, SecurityBoundaryError):
                        if str(cur_task.get("schedule") or "manual") in SCHEDULE_INTERVAL_SECONDS:
                            cur_task["retryOnSchedule"] = True
                    try:
                        ckpt_file = self._account_work_dir(account_id) / "checkpoints.json"
                        _write_bounded_private_json(
                            ckpt_file,
                            cur_acct["checkpoints"],
                            max_bytes=MAX_BACKEND_STATE_JSON_BYTES,
                        )
                    except (OSError, SecurityBoundaryError):
                        pass
                    try:
                        self._persist_locked()
                        dirty_progress = False
                    except (OSError, SecurityBoundaryError):
                        cur_task["lastRunText"] = f"{cur_task['lastRunText']}（状态落盘失败，请检查存储空间）"
                _cs_log(
                    self.provider_id,
                    logging.WARNING,
                    "cloudsync_job_failed",
                    task_id=task_id,
                    direction=direction,
                    exc_type=type(exc).__name__,
                    reason=getattr(exc, "reason", None) or getattr(exc, "code", None),
                )
            except Exception as exc:
                with self._lock:
                    if not self._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                        return
                    cur_acct = self._state["accounts"][account_id]
                    cur_task = next(t for t in cur_acct.get("tasks", []) if t["id"] == task_id)
                    ckpts = cur_acct.setdefault("checkpoints", {})
                    prev_ckpt = ckpts.get(task_id)
                    ledger_unflushed = (
                        job_io_guard.has_unflushed_ledger_failure()
                        or job_io_guard.has_pending_ledger_changes()
                    )
                    if ledger_unflushed:
                        cur_offset, cur_pct = self._resolve_confirmed_checkpoint_locked(
                            account_id,
                            cur_task,
                            prev_ckpt if isinstance(prev_ckpt, dict) else None,
                        )
                        cur_task["checkpointOffsetBytes"] = cur_offset
                        cur_task["percent"] = cur_pct
                    else:
                        cur_offset = int(cur_task.get("checkpointOffsetBytes", 0))
                        cur_pct = int(cur_task.get("percent", 0))
                    cur_task["status"] = "paused"
                    cur_task["serverConfirmedCompleted"] = False
                    if ledger_unflushed:
                        cur_task["lastRunText"] = (
                            f"同步中断（账本落盘未确认，断点已回退至上次已保存进度）：后台传输出现未预期异常 ({type(exc).__name__})"
                        )
                    else:
                        cur_task["lastRunText"] = f"同步中断已保存断点：后台传输出现未预期异常 ({type(exc).__name__})"
                    ckpts[task_id] = {
                        "offsetBytes": cur_offset,
                        "percent": cur_pct,
                        "savedAt": int(self.wall_clock()),
                    }
                    try:
                        ckpt_file = self._account_work_dir(account_id) / "checkpoints.json"
                        _write_bounded_private_json(
                            ckpt_file,
                            cur_acct["checkpoints"],
                            max_bytes=MAX_BACKEND_STATE_JSON_BYTES,
                        )
                    except (OSError, SecurityBoundaryError):
                        pass
                    try:
                        self._persist_locked()
                        dirty_progress = False
                    except (OSError, SecurityBoundaryError):
                        cur_task["lastRunText"] = f"{cur_task['lastRunText']}（状态落盘失败，请检查存储空间）"
                _cs_log(
                    self.provider_id,
                    logging.ERROR,
                    "cloudsync_job_crashed",
                    task_id=task_id,
                    direction=direction,
                    exc_type=type(exc).__name__,
                    exc_info=True,
                )
        finally:
            if dir_io_held:
                self._release_io_handle(account_id, task_id)
            with self._lock:
                self._flush_task_history_locked(account_id, task_id)
                if self._active_job_guard is job_io_guard:
                    self._active_job_guard = None
                    self._active_job_guard_key = None
                if self._active_job == job_key:
                    self._active_job = None
                    self._job_cond.notify_all()
                if dirty_progress and self._stop_event.is_set():
                    ledger_unflushed = (
                        job_io_guard.has_unflushed_ledger_failure()
                        or job_io_guard.has_pending_ledger_changes()
                    )
                    matched, _ = self._guard_unconfirmed_shutdown_checkpoint_locked(
                        worker_epoch,
                        account_id,
                        task_id,
                        run_seq,
                        ledger_unflushed=ledger_unflushed,
                    )
                    if matched:
                        try:
                            self._persist_locked()
                        except (OSError, SecurityBoundaryError):
                            pass

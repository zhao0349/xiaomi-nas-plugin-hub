"""CloudSyncBackend two-level logout, managed partial cleanup, and account wipe."""

from __future__ import annotations

import copy
import contextlib
import errno
import logging
import os
import shutil
import stat
from http import HTTPStatus
from pathlib import Path
from typing import Any

from .security_bridge import (
    _cs_log,
    make_security_error,
    security_error_cls,
)


class _CloudSyncCleanupMixin:
    def _is_pool_path(self, candidate: Path) -> bool:
        raw_cand = Path(os.path.abspath(os.fspath(candidate)))
        try:
            res_cand = candidate.resolve()
        except OSError:
            res_cand = raw_cand
        for base in (self.sandbox._raw_pool_mount, self.sandbox.pool_mount):
            for cand in (raw_cand, res_cand):
                try:
                    cand.relative_to(base)
                    return True
                except ValueError:
                    pass
        return False

    def _verify_pool_artifact_parent_chain(self, candidate: Path) -> bool:
        """Verify pool artifact sits strictly under `sandbox.data_root` or provider pool staging with zero symlinked parents.

        Returns False when any parent directory is missing (nothing on disk to unlink);
        raises OSError(ELOOP/EACCES) if any component is a symlink or escapes verified pool roots.
        """
        if not self._is_pool_path(candidate):
            return True
        raw_abs = Path(os.path.abspath(os.fspath(candidate)))
        staging_root = self.sandbox.pool_staging_dir(self.provider_id)
        raw_staging_root = (
            self.sandbox._raw_pool_mount
            / ".xiaomi-plugin-hub-staging"
            / self.sandbox.owner_id
            / self.provider_id
        )
        candidate_bases: list[tuple[Path, Path, tuple[Path, ...]]] = [
            (
                self.sandbox.data_root,
                self.sandbox._raw_pool_mount / self.sandbox.owner_id / "data",
                (
                    self.sandbox._raw_pool_mount / self.sandbox.owner_id,
                    self.sandbox._raw_pool_mount / self.sandbox.owner_id / "data",
                    self.sandbox.pool_mount / self.sandbox.owner_id,
                    self.sandbox.data_root,
                ),
            ),
            (
                staging_root,
                raw_staging_root,
                (
                    self.sandbox._raw_pool_mount / ".xiaomi-plugin-hub-staging",
                    self.sandbox._raw_pool_mount / ".xiaomi-plugin-hub-staging" / self.sandbox.owner_id,
                    raw_staging_root,
                    self.sandbox.pool_mount / ".xiaomi-plugin-hub-staging",
                    self.sandbox.pool_mount / ".xiaomi-plugin-hub-staging" / self.sandbox.owner_id,
                    staging_root,
                ),
            ),
        ]
        matched_root: Path | None = None
        matched_bases: tuple[Path, ...] = ()
        rel: Path | None = None
        for canonical_root, raw_root, base_dirs in candidate_bases:
            for probe_root in (canonical_root, raw_root):
                try:
                    rel = raw_abs.relative_to(probe_root)
                    matched_root = canonical_root
                    matched_bases = base_dirs
                    break
                except ValueError:
                    continue
            if rel is not None:
                break
        if rel is None or not rel.parts or matched_root is None:
            raise OSError(errno.EACCES, "Refusing pool artifact outside owner data_root", str(candidate))

        for base_dir in matched_bases:
            try:
                st = os.lstat(base_dir)
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                raise OSError(errno.ELOOP, "Refusing symlinked pool root directory", str(candidate))

        curr = matched_root
        if not curr.exists():
            return False
        for seg in rel.parts[:-1]:
            curr = curr / seg
            try:
                st = os.lstat(curr)
            except FileNotFoundError:
                return False
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                raise OSError(errno.ELOOP, "Refusing symlinked parent directory for pool partial cleanup", str(candidate))

        try:
            resolved_root = matched_root.resolve(strict=True)
            resolved_parent = curr.resolve(strict=True)
            resolved_parent.relative_to(resolved_root)
        except (OSError, ValueError) as exc:
            raise OSError(errno.ELOOP, "Pool partial parent escaped owner data_root", str(candidate)) from exc
        return True

    def _safe_remove_partial_artifact(self, candidate: Path, *, check_exists: bool = False) -> None:
        if not self._verify_pool_artifact_parent_chain(candidate):
            return
        if check_exists:
            try:
                os.lstat(candidate)
            except FileNotFoundError:
                return
        self._artifact_remover(candidate)

    def _remove_managed_dir(self, dir_path: Path) -> None:
        if not (dir_path.exists() and not dir_path.is_symlink()):
            return
        if self._has_custom_artifact_remover:
            try:
                self._artifact_remover(dir_path)
            except IsADirectoryError:
                shutil.rmtree(dir_path)
        else:
            shutil.rmtree(dir_path)

    def _reclaim_deferred_partials_locked(self, acct: dict[str, Any], *, pool_ready: bool) -> bool:
        pending = list(acct.get("deferredPartialCleanup") or [])
        if not pending:
            return False
        remaining: list[str] = []
        dir_candidates: list[Path] = []
        for raw_p in pending:
            if not isinstance(raw_p, str) or not raw_p:
                continue
            p_obj = Path(raw_p)
            if self._is_pool_path(p_obj):
                if not pool_ready:
                    remaining.append(raw_p)
                    continue
                try:
                    if not self._verify_pool_artifact_parent_chain(p_obj):
                        continue
                except OSError:
                    remaining.append(raw_p)
                    continue
            if p_obj.is_dir() and not p_obj.is_symlink():
                dir_candidates.append(p_obj)
                continue
            try:
                self._safe_remove_partial_artifact(p_obj, check_exists=True)
            except OSError:
                remaining.append(raw_p)
        for dir_path in dir_candidates:
            if any(Path(f) == dir_path or dir_path in Path(f).parents for f in remaining):
                remaining.append(str(dir_path))
                continue
            try:
                self._remove_managed_dir(dir_path)
            except OSError:
                remaining.append(str(dir_path))
        if remaining != pending:
            acct["deferredPartialCleanup"] = remaining
            return True
        return False

    def _collect_account_wipe_candidates_locked(
        self,
        account_id: str,
        acct: dict[str, Any],
        *,
        pool_ready: bool | None = None,
    ) -> list[str]:
        if pool_ready is None:
            pool_ready = self.sandbox.is_pool_ready()
        candidate_artifacts: list[str] = list(acct.get("cleanupPendingArtifacts") or [])
        for raw_def in acct.get("deferredPartialCleanup") or []:
            if isinstance(raw_def, str) and raw_def not in candidate_artifacts:
                candidate_artifacts.append(raw_def)
        acct_slug = self._account_storage_slug(account_id)
        part_prefix = f".{self.provider_id}.{acct_slug}."

        for task in acct.get("tasks") or []:
            for p_str in task.get("partialArtifacts") or []:
                if isinstance(p_str, str) and p_str not in candidate_artifacts:
                    candidate_artifacts.append(p_str)
            nas_path_str = task.get("nasPath")
            if pool_ready and isinstance(nas_path_str, str):
                try:
                    _, host_nas = self.sandbox.normalize_logical_and_host_path(nas_path_str)
                    if host_nas.is_dir() and not host_nas.is_symlink():
                        for root_dir, dir_names, file_names in os.walk(host_nas, followlinks=False):
                            dir_names[:] = [
                                d for d in dir_names if not os.path.islink(os.path.join(root_dir, d))
                            ]
                            for fn in file_names:
                                if fn.startswith(part_prefix) and fn.endswith(".part"):
                                    found_p = str(Path(root_dir) / fn)
                                    if found_p not in candidate_artifacts:
                                        candidate_artifacts.append(found_p)
                except security_error_cls():
                    pass

        acct_dir = self.state_dir / "accounts" / acct_slug
        for managed_file in (
            acct_dir / "checkpoints.json",
            acct_dir / "dir-cache.json",
            acct_dir / "incremental-manifest.json",
            acct_dir / "sync.log",
        ):
            if (managed_file.exists() or managed_file.is_symlink()) and str(managed_file) not in candidate_artifacts:
                candidate_artifacts.append(str(managed_file))
        for sub_dir_name in ("partials", "manifests", "history", "baselines"):
            sub_dir = acct_dir / sub_dir_name
            if sub_dir.is_dir() and not sub_dir.is_symlink():
                for walk_root, dir_names, file_names in os.walk(sub_dir, followlinks=False):
                    kept_dirs: list[str] = []
                    for d_name in dir_names:
                        d_path = Path(walk_root) / d_name
                        if str(d_path) not in candidate_artifacts:
                            candidate_artifacts.append(str(d_path))
                        if not d_path.is_symlink():
                            kept_dirs.append(d_name)
                    dir_names[:] = kept_dirs
                    for f_name in file_names:
                        f_path = Path(walk_root) / f_name
                        if str(f_path) not in candidate_artifacts:
                            candidate_artifacts.append(str(f_path))
        if pool_ready:
            try:
                pool_partials_dir = self.sandbox.verify_existing_pool_staging_dir(
                    f"{self.provider_id}/{acct_slug}/partials"
                )
            except security_error_cls():
                pool_partials_dir = None
            if pool_partials_dir is not None and pool_partials_dir.is_dir() and not pool_partials_dir.is_symlink():
                for walk_root, dir_names, file_names in os.walk(pool_partials_dir, followlinks=False):
                    kept_dirs: list[str] = []
                    for d_name in dir_names:
                        d_path = Path(walk_root) / d_name
                        if str(d_path) not in candidate_artifacts:
                            candidate_artifacts.append(str(d_path))
                        if not d_path.is_symlink():
                            kept_dirs.append(d_name)
                    dir_names[:] = kept_dirs
                    for f_name in file_names:
                        f_path = Path(walk_root) / f_name
                        if str(f_path) not in candidate_artifacts:
                            candidate_artifacts.append(str(f_path))
        return candidate_artifacts

    def logout_active_account(
        self,
        *,
        wipe_local_data: bool = False,
        expected_account_id: str | None = None,
        expected_session_epoch: int | None = None,
        require_expected_identity: bool = False,
    ) -> dict[str, Any]:
        """Execute Level-1 (pause & save checkpoints) or Level-2 (wipe account metadata & partials) logout."""
        if type(wipe_local_data) is not bool:
            raise make_security_error(
                "INVALID_BOOLEAN",
                "wipeLocalData 参数必须为严格的 JSON 布尔值 (true/false)",
                int(HTTPStatus.BAD_REQUEST),
            )
        cleaned_expected_acct, checked_expected_epoch = self._validate_expected_identity_args(
            expected_account_id,
            expected_session_epoch,
            require=require_expected_identity,
        )
        evict_qr_token = ""
        try:
            pause_ctx = (
                self._pause_active_account_and_flush_under_lifecycle_lock()
                if not wipe_local_data
                else contextlib.nullcontext(True)
            )
            with self._lifecycle_lock, pause_ctx as flush_ok, self._lock:
                active_id = self._state.get("activeAccountId")
                if not isinstance(active_id, str) or active_id not in self._state["accounts"]:
                    if cleaned_expected_acct is not None or checked_expected_epoch is not None:
                        raise make_security_error(
                            "ACCOUNT_NOT_CONNECTED",
                            "当前无已连接账号或账号已退出，请刷新页面核对",
                            int(HTTPStatus.CONFLICT),
                        )
                    return {
                        **self.get_status(),
                        "alreadyLoggedOut": True,
                    }
                self._assert_expected_identity_locked(
                    active_id=active_id,
                    expected_account_id=cleaned_expected_acct,
                    expected_session_epoch=checked_expected_epoch,
                    require=require_expected_identity,
                    action_hint="执行退出或清理",
                )

                acct = self._state["accounts"][active_id]
                if not wipe_local_data:
                    snapshot_before = copy.deepcopy(self._state)
                    prev_queue = list(self._job_queue)
                    try:
                        self._fence_and_quiesce_account_locked(active_id)
                        self._pause_and_checkpoint_account_locked(
                            active_id,
                            bump_run_seq=False,
                            ledger_flush_confirmed=flush_ok,
                        )
                        acct = self._state["accounts"][active_id]
                        acct["accessToken"] = ""
                        acct["refreshToken"] = ""
                        self._transfer_pending_cleanup_to_deferred_locked(active_id, acct)
                        self._state["activeAccountId"] = None
                        self._state["pendingQr"] = None
                        self._state["exceptionType"] = None
                        self._persist_locked()
                    except Exception as exc:
                        self._state = snapshot_before
                        self._job_queue = prev_queue
                        self._reconcile_restored_jobs_locked()
                        raise make_security_error(
                            "pause_failed",
                            "暂停任务或保存断点失败，账号仍保持已连接状态。",
                            int(HTTPStatus.CONFLICT),
                        ) from exc
                    old_pending = snapshot_before.get("pendingQr")
                    if isinstance(old_pending, dict):
                        evict_qr_token = str(old_pending.get("qrCodeToken") or "")
                    _cs_log(
                        self.provider_id,
                        logging.INFO,
                        "cloudsync_account_unbound",
                        account_id=active_id,
                        wipe_local_data=False,
                        persist=True,
                    )
                    return self.get_status()

                # Level 2: Fence off all queued & in-flight transfer jobs for this account under lock BEFORE deleting artifacts
                acct_snapshot = copy.deepcopy(acct)
                prev_epoch = int(self._state["sessionEpoch"])
                prev_queue = list(self._job_queue)
                prev_active = self._state.get("activeAccountId")
                prev_qr = self._state.get("pendingQr")
                prev_exc = self._state.get("exceptionType")

                acct["schedulerFrozen"] = True
                self._state["sessionEpoch"] = prev_epoch + 1
                for task in acct.get("tasks") or []:
                    task["runSeq"] = int(task.get("runSeq", 0)) + 1
                    if not task.get("serverConfirmedCompleted"):
                        task["status"] = "paused"
                self._job_queue = [j for j in self._job_queue if j[1] != active_id]

                self._discard_task_history_buffer_locked(active_id)
                completed_summary = self._collect_completed_paths(acct)
                acct["completedPaths"] = completed_summary

                if not self._wait_for_account_io_quiescence_locked(active_id):
                    pool_ready = self.sandbox.is_pool_ready()
                    pending = self._collect_account_wipe_candidates_locked(active_id, acct, pool_ready=pool_ready)
                    acct["cleanupPendingArtifacts"] = pending or [
                        str(self.state_dir / "accounts" / self._account_storage_slug(active_id))
                    ]
                    try:
                        self._persist_locked()
                    except Exception:
                        acct.clear()
                        acct.update(acct_snapshot)
                        self._state["sessionEpoch"] = prev_epoch
                        self._job_queue = prev_queue
                        self._reconcile_restored_jobs_locked()
                        raise
                    return {
                        "ok": False,
                        "logoutFailure": "cleanup_incomplete",
                        "error": "部分缓存或未完成分片尚未清理完毕，账号暂未退出。",
                        "completedPaths": completed_summary,
                        "remainingArtifactCount": len(acct["cleanupPendingArtifacts"]),
                        "sessionEpoch": int(self._state["sessionEpoch"]),
                        "activeAccountId": active_id,
                    }

                if self._state.get("activeAccountId") != active_id:
                    return {
                        **self.get_status(),
                        "alreadyLoggedOut": True,
                    }

                pool_ready = self.sandbox.is_pool_ready()
                candidate_artifacts = self._collect_account_wipe_candidates_locked(
                    active_id, acct, pool_ready=pool_ready
                )
                dir_candidates: list[Path] = []
                failed_artifacts: list[str] = []
                for artifact_str in candidate_artifacts:
                    artifact_path = Path(artifact_str)
                    if self._is_pool_path(artifact_path):
                        if not pool_ready:
                            failed_artifacts.append(artifact_str)
                            continue
                        try:
                            if not self._verify_pool_artifact_parent_chain(artifact_path):
                                continue
                        except OSError:
                            failed_artifacts.append(artifact_str)
                            continue
                    if artifact_path.is_dir() and not artifact_path.is_symlink():
                        dir_candidates.append(artifact_path)
                        continue
                    try:
                        self._safe_remove_partial_artifact(artifact_path, check_exists=True)
                    except OSError:
                        failed_artifacts.append(artifact_str)
                for dir_path in dir_candidates:
                    if any(Path(f) == dir_path or dir_path in Path(f).parents for f in failed_artifacts):
                        failed_artifacts.append(str(dir_path))
                        continue
                    try:
                        self._remove_managed_dir(dir_path)
                    except OSError:
                        failed_artifacts.append(str(dir_path))

                if failed_artifacts:
                    # Keep activeAccountId bound so user can click "继续清理" (`continue_cleanup`) for the same account!
                    acct["cleanupPendingArtifacts"] = failed_artifacts
                    acct["deferredPartialCleanup"] = []
                    try:
                        self._persist_locked()
                    except Exception:
                        acct.clear()
                        acct.update(acct_snapshot)
                        self._state["sessionEpoch"] = prev_epoch
                        self._job_queue = prev_queue
                        self._reconcile_restored_jobs_locked()
                        raise
                    return {
                        "ok": False,
                        "logoutFailure": "cleanup_incomplete",
                        "error": "部分缓存或未完成分片尚未清理完毕，账号暂未退出。",
                        "completedPaths": completed_summary,
                        "remainingArtifactCount": len(failed_artifacts),
                        "sessionEpoch": int(self._state["sessionEpoch"]),
                        "activeAccountId": active_id,
                    }

                # All managed partials and caches deleted -> clear account metadata while keeping completedPaths summary & savedAppId
                acct["tasks"] = []
                acct["checkpoints"] = {}
                acct["directoryCache"] = {}
                acct["incrementalManifest"] = {}
                acct["logs"] = []
                acct["cleanupPendingArtifacts"] = []
                acct["deferredPartialCleanup"] = []
                acct["accessToken"] = ""
                acct["refreshToken"] = ""
                self._state["activeAccountId"] = None
                self._state["pendingQr"] = None
                self._state["exceptionType"] = None
                try:
                    self._persist_locked()
                except Exception:
                    acct.clear()
                    acct.update(acct_snapshot)
                    self._state["sessionEpoch"] = prev_epoch
                    self._job_queue = prev_queue
                    self._state["activeAccountId"] = prev_active
                    self._state["pendingQr"] = prev_qr
                    self._state["exceptionType"] = prev_exc
                    self._reconcile_restored_jobs_locked()
                    raise
                if isinstance(prev_qr, dict):
                    evict_qr_token = str(prev_qr.get("qrCodeToken") or "")
                _cs_log(
                    self.provider_id,
                    logging.INFO,
                    "cloudsync_account_unbound",
                    account_id=active_id,
                    wipe_local_data=True,
                    persist=True,
                )
                return {
                    **self.get_status(),
                    "completedPaths": completed_summary,
                }
        finally:
            if evict_qr_token:
                self._evict_gateway_qr_meta(evict_qr_token)

"""Staging directory cleanup, orphan reclamation, session artifact teardown, and interrupted commit recovery."""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hub.security import SecurityBoundaryError

from .constants import (
    SAFE_STATE_ID_RE,
    SAFE_VERSION_ID_RE,
    _safe_int,
)

if TYPE_CHECKING:
    from .backend import PcBackupBackend


class StagingManager:
    """Staging directory cleanup, orphan reclamation, session artifact teardown, and interrupted commit recovery."""

    def __init__(self, backend: PcBackupBackend) -> None:
        self._b = backend

    def _purge_staging_dir_if_exists(
        self,
        staging_parent: Path,
        session_id: str,
        *,
        remove_empty_parent: bool = False,
    ) -> bool:
        if not SAFE_STATE_ID_RE.fullmatch(session_id):
            return True
        staging_dir = staging_parent / session_id
        try:
            lst = os.lstat(staging_dir)
        except FileNotFoundError:
            if remove_empty_parent:
                try:
                    staging_parent.rmdir()
                except OSError:
                    pass
            return True
        except OSError:
            return False
        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
            return False
        try:
            for child in staging_dir.iterdir():
                clst = os.lstat(child)
                if not stat.S_ISLNK(clst.st_mode) and stat.S_ISREG(clst.st_mode) and child.suffix == ".part":
                    child.unlink(missing_ok=True)
            staging_dir.rmdir()
            if remove_empty_parent:
                try:
                    staging_parent.rmdir()
                except OSError:
                    pass
            return True
        except OSError:
            return False

    def _purge_target_staging_if_exists(
        self,
        target_logical: str | None,
        session_id: str,
        *,
        remove_empty_parent: bool = True,
    ) -> bool:
        if not target_logical:
            return True
        try:
            self._b.sandbox.ensure_pool_ready()
            _, host_target_root = self._b.sandbox.normalize_logical_and_host_path(target_logical)
        except SecurityBoundaryError:
            return False
        try:
            t_lst = os.lstat(host_target_root)
        except FileNotFoundError:
            return True
        except OSError:
            return False
        if stat.S_ISLNK(t_lst.st_mode) or not stat.S_ISDIR(t_lst.st_mode):
            return False
        try:
            target_staging = self._b._verify_existing_target_staging_root(host_target_root)
        except SecurityBoundaryError:
            return False
        if target_staging is None:
            return True
        return self._b._purge_staging_dir_if_exists(
            target_staging,
            session_id,
            remove_empty_parent=remove_empty_parent,
        )

    def _reclaim_orphan_staging_locked(self) -> bool:
        try:
            pool_staging = self._b.sandbox.verify_existing_pool_staging_dir("pcbackup")
        except SecurityBoundaryError:
            return False
        pending = list(self._b._state.get("pendingStagingCleanup") or [])
        pending_targets = dict(self._b._state.get("pendingStagingTargets") or {})
        still_pending: list[str] = []
        still_targets: dict[str, str] = {}
        dirty = False

        for sid in pending:
            if sid in self._b._sessions:
                dirty = True
                continue
            target_logical = pending_targets.get(sid)
            target_ok = self._b._purge_target_staging_if_exists(target_logical, sid)
            pool_ok = (
                True
                if pool_staging is None
                else self._b._purge_staging_dir_if_exists(pool_staging, sid)
            )
            if target_ok and pool_ok:
                dirty = True
            else:
                still_pending.append(sid)
                if isinstance(target_logical, str) and target_logical:
                    still_targets[sid] = target_logical

        if pool_staging is not None:
            try:
                children = list(pool_staging.iterdir())
            except OSError:
                children = []
            for child in children:
                cname = child.name
                if SAFE_STATE_ID_RE.fullmatch(cname) and cname not in self._b._sessions and cname not in still_pending:
                    self._b._purge_staging_dir_if_exists(pool_staging, cname)

        if not self._b.sandbox.is_pool_ready():
            if still_pending != pending or still_targets != pending_targets:
                self._b._state["pendingStagingCleanup"] = still_pending
                self._b._state["pendingStagingTargets"] = still_targets
                dirty = True
            return dirty
        seen_targets: set[str] = set()
        for job in self._b._state.get("jobs") or []:
            tp = job.get("nasTargetPath")
            if not isinstance(tp, str) or not tp or tp in seen_targets:
                continue
            seen_targets.add(tp)
            try:
                _, host_target_root = self._b.sandbox.normalize_logical_and_host_path(tp)
                target_staging = self._b._verify_existing_target_staging_root(host_target_root)
            except (SecurityBoundaryError, OSError):
                continue
            if target_staging is None:
                continue
            try:
                t_children = list(target_staging.iterdir())
            except OSError:
                t_children = []
            for child in t_children:
                cname = child.name
                if SAFE_STATE_ID_RE.fullmatch(cname) and cname not in self._b._sessions and cname not in still_pending:
                    self._b._purge_staging_dir_if_exists(target_staging, cname, remove_empty_parent=True)
            try:
                target_staging.rmdir()
            except OSError:
                pass

        if still_pending != pending or still_targets != pending_targets:
            self._b._state["pendingStagingCleanup"] = still_pending
            self._b._state["pendingStagingTargets"] = still_targets
            dirty = True
        return dirty

    def _reclaim_orphan_staging_unlocked(self) -> set[str]:
        """Reclaim orphan staging directories without holding `self._lock` during filesystem I/O.

        Returns the set of `pendingStagingCleanup` session IDs that were resolved and can be removed.
        """
        try:
            pool_staging = self._b.sandbox.verify_existing_pool_staging_dir("pcbackup")
        except SecurityBoundaryError:
            return set()
        with self._b._lock:
            pending = list(self._b._state.get("pendingStagingCleanup") or [])
            pending_targets = dict(self._b._state.get("pendingStagingTargets") or {})
            job_targets: list[str] = []
            seen_targets: set[str] = set()
            for job in self._b._state.get("jobs") or []:
                tp = job.get("nasTargetPath")
                if isinstance(tp, str) and tp and tp not in seen_targets:
                    seen_targets.add(tp)
                    job_targets.append(tp)

        cleaned_pending: set[str] = set()
        still_pending_set: set[str] = set()
        for sid in pending:
            with self._b._lock:
                if sid in self._b._sessions:
                    cleaned_pending.add(sid)
                    continue
            target_logical = pending_targets.get(sid)
            target_ok = self._b._purge_target_staging_if_exists(
                target_logical,
                sid,
                remove_empty_parent=False,
            )
            pool_ok = (
                True
                if pool_staging is None
                else self._b._purge_staging_dir_if_exists(pool_staging, sid)
            )
            if target_ok and pool_ok:
                cleaned_pending.add(sid)
            else:
                still_pending_set.add(sid)

        if pool_staging is not None:
            try:
                children = list(pool_staging.iterdir())
            except OSError:
                children = []
            for child in children:
                cname = child.name
                if not SAFE_STATE_ID_RE.fullmatch(cname) or cname in still_pending_set:
                    continue
                with self._b._lock:
                    if cname in self._b._sessions:
                        continue
                self._b._purge_staging_dir_if_exists(pool_staging, cname)

        if not self._b.sandbox.is_pool_ready():
            return cleaned_pending

        for tp in job_targets:
            try:
                _, host_target_root = self._b.sandbox.normalize_logical_and_host_path(tp)
                target_staging = self._b._verify_existing_target_staging_root(host_target_root)
            except (SecurityBoundaryError, OSError):
                continue
            if target_staging is None:
                continue
            try:
                t_children = list(target_staging.iterdir())
            except OSError:
                t_children = []
            for child in t_children:
                cname = child.name
                if not SAFE_STATE_ID_RE.fullmatch(cname) or cname in still_pending_set:
                    continue
                with self._b._lock:
                    if cname in self._b._sessions:
                        continue
                self._b._purge_staging_dir_if_exists(target_staging, cname, remove_empty_parent=False)

        return cleaned_pending

    @staticmethod
    def _fsync_part_paths(part_paths: list[Path]) -> list[Path]:
        """Fsync the given `.part` files on disk without holding `self._lock`."""
        if not part_paths:
            return []
        sync_flags = (
            os.O_RDWR
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        if hasattr(os, "O_BINARY"):
            sync_flags |= getattr(os, "O_BINARY")
        synced: list[Path] = []
        for part_path in sorted(set(part_paths), key=str):
            if not part_path.exists() and not part_path.is_symlink():
                synced.append(part_path)
                continue
            fd = os.open(part_path, sync_flags)
            try:
                fst = os.fstat(fd)
                if not stat.S_ISREG(fst.st_mode):
                    raise SecurityBoundaryError("NON_REGULAR_STAGING_FILE", "分片暂存目标不是常规文件")
                os.fsync(fd)
            finally:
                os.close(fd)
            synced.append(part_path)
        return synced

    def _discard_dirty_parts_locked(self, session_id: str, synced_paths: list[Path]) -> None:
        if not synced_paths:
            return
        dirty = self._b._session_dirty_parts.get(session_id)
        if dirty is None:
            return
        for part_path in synced_paths:
            dirty.discard(part_path)
        if not dirty:
            self._b._session_dirty_parts.pop(session_id, None)

    def _detach_session_mem_locked(
        self,
        session_id: str,
        *,
        nas_target_path: str | None = None,
    ) -> str | None:
        target_logical = self._b._resolve_session_target_logical_locked(session_id, nas_target_path)
        self._b._sessions.pop(session_id, None)
        self._b._session_flush_meta.pop(session_id, None)
        self._b._session_dirty_parts.pop(session_id, None)
        return target_logical

    def _purge_session_disk_artifacts(
        self,
        session_id: str,
        target_logical: str | None,
        *,
        remove_empty_parent: bool = True,
    ) -> bool:
        """Remove staging dirs and session JSON files on disk without holding `self._lock`."""
        if not SAFE_STATE_ID_RE.fullmatch(session_id):
            return True
        cleaned_target = self._b._purge_target_staging_if_exists(
            target_logical,
            session_id,
            remove_empty_parent=remove_empty_parent,
        )
        cleaned_on_pool = False
        try:
            pool_staging = self._b.sandbox.verify_existing_pool_staging_dir("pcbackup")
        except SecurityBoundaryError:
            cleaned_on_pool = False
        else:
            cleaned_on_pool = (
                True
                if pool_staging is None
                else self._b._purge_staging_dir_if_exists(pool_staging, session_id)
            )
        self._b._session_plan_file(session_id).unlink(missing_ok=True)
        self._b._session_offsets_file(session_id).unlink(missing_ok=True)
        self._b._session_commit_file(session_id).unlink(missing_ok=True)
        return cleaned_target and cleaned_on_pool

    def _record_staging_cleanup_result_locked(
        self,
        session_id: str,
        target_logical: str | None,
        cleaned: bool,
    ) -> bool:
        if not SAFE_STATE_ID_RE.fullmatch(session_id):
            return False
        pending = list(self._b._state.get("pendingStagingCleanup") or [])
        pending_targets = dict(self._b._state.get("pendingStagingTargets") or {})
        changed = False
        if cleaned:
            if session_id in pending:
                self._b._state["pendingStagingCleanup"] = [s for s in pending if s != session_id]
                changed = True
            if session_id in pending_targets:
                pending_targets.pop(session_id, None)
                self._b._state["pendingStagingTargets"] = pending_targets
                changed = True
        else:
            if session_id not in pending:
                pending.append(session_id)
                self._b._state["pendingStagingCleanup"] = pending
                changed = True
            if target_logical and pending_targets.get(session_id) != target_logical:
                pending_targets[session_id] = target_logical
                self._b._state["pendingStagingTargets"] = pending_targets
                changed = True
        return changed

    def _finish_session_artifact_cleanup(
        self,
        session_id: str,
        target_logical: str | None,
        *,
        persist_on_change: bool = True,
        remove_empty_parent: bool = True,
    ) -> None:
        cleaned = self._b._purge_session_disk_artifacts(
            session_id,
            target_logical,
            remove_empty_parent=remove_empty_parent,
        )
        with self._b._lock:
            changed = self._b._record_staging_cleanup_result_locked(session_id, target_logical, cleaned)
            if changed and persist_on_change:
                try:
                    self._b._persist_locked()
                except (OSError, SecurityBoundaryError):
                    pass

    @staticmethod
    def _locate_matching_tombstone_file(
        cls,
        host_target_root: Path,
        rec_path: str,
        expected_stat: Any,
    ) -> Path | None:
        if not isinstance(rec_path, str) or not rec_path:
            return None
        try:
            cand = cls._locate_existing_regular_file_no_symlink(host_target_root, rec_path)
        except SecurityBoundaryError:
            return None
        if cand is None or not cls._lstat_matches_file_tombstone(cand, expected_stat):
            return None
        return cand

    def _reconcile_interrupted_commit(self, job_id: str, host_target_root: Path) -> None:
        """Reconcile an interrupted commit journal without holding `self._lock` during disk I/O.

        Caller MUST hold `self._job_lock(job_id)` and MUST NOT hold `self._lock`.
        """
        self._b._reconcile_pending_restore(job_id, host_target_root)
        with self._b._lock:
            job = next((j for j in self._b._state["jobs"] if j["id"] == job_id), None)
            if job is None:
                return
            active_sid = str(job.get("activeSessionId") or "")
            if not active_sid:
                return
            active_sess_live = self._b._sessions.get(active_sid)
            if (
                not isinstance(active_sess_live, dict)
                or active_sess_live.get("jobId") != job_id
                or not active_sess_live.get("commitStarted")
            ):
                return
            active_sess = {
                **active_sess_live,
                "deletePlan": dict(active_sess_live.get("deletePlan"))
                if isinstance(active_sess_live.get("deletePlan"), dict)
                else {},
                "dirDeletePlan": dict(active_sess_live.get("dirDeletePlan"))
                if isinstance(active_sess_live.get("dirDeletePlan"), dict)
                else {},
                "archivedDeletes": dict(active_sess_live.get("archivedDeletes"))
                if isinstance(active_sess_live.get("archivedDeletes"), dict)
                else {},
                "archivedDirDeletes": dict(active_sess_live.get("archivedDirDeletes"))
                if isinstance(active_sess_live.get("archivedDirDeletes"), dict)
                else {},
                "archivedVersions": dict(active_sess_live.get("archivedVersions"))
                if isinstance(active_sess_live.get("archivedVersions"), dict)
                else {},
                "publishedFiles": dict(active_sess_live.get("publishedFiles"))
                if isinstance(active_sess_live.get("publishedFiles"), dict)
                else {},
                "zeroPublishIntents": dict(active_sess_live.get("zeroPublishIntents"))
                if isinstance(active_sess_live.get("zeroPublishIntents"), dict)
                else {},
            }
            committed = dict(self._b._manifests.get(job_id) or {})
            tombs_doc = self._b._normalize_tombstones_doc(self._b._tombstones.get(job_id))

        try:
            sess_staging_dir = self._b._locate_existing_session_staging_dir(host_target_root, active_sid)
        except SecurityBoundaryError:
            sess_staging_dir = None
        staging_accessible = sess_staging_dir is not None

        target_manifest = active_sess.get("targetManifest") or {}
        delete_plan = active_sess["deletePlan"]
        dir_delete_plan = active_sess["dirDeletePlan"]
        archived_deletes = active_sess["archivedDeletes"]
        archived_dir_deletes = active_sess["archivedDirDeletes"]
        published_files = active_sess["publishedFiles"]
        file_tombs: dict[str, dict[str, Any]] = dict(tombs_doc["files"])
        dir_tombs: dict[str, list[int]] = dict(tombs_doc["dirs"])
        dirty = False
        tombs_dirty = False
        sess_dirty = False

        if isinstance(archived_dir_deletes, dict):
            for d_rel, d_stat in archived_dir_deletes.items():
                if not isinstance(d_rel, str) or not isinstance(d_stat, list) or len(d_stat) != 2:
                    continue
                try:
                    norm_dstat = [int(d_stat[0]), int(d_stat[1])]
                except (TypeError, ValueError):
                    continue
                tomb_dir = self._b._locate_existing_dir_no_symlink(host_target_root, d_rel)
                if tomb_dir is not None and self._b._lstat_matches_dir_tombstone(tomb_dir, norm_dstat):
                    if dir_tombs.get(d_rel) != norm_dstat:
                        dir_tombs[d_rel] = norm_dstat
                        tombs_dirty = True

        for orig_rel, dplan in dir_delete_plan.items():
            if not isinstance(orig_rel, str) or not isinstance(dplan, dict):
                continue
            target_rel = dplan.get("targetRel")
            src_stat = dplan.get("sourceStat")
            if not isinstance(target_rel, str) or not isinstance(src_stat, list) or len(src_stat) != 2:
                continue
            try:
                expected_mtime = int(src_stat[0])
                expected_ino = int(src_stat[1])
            except (TypeError, ValueError):
                continue
            tomb_dir = self._b._locate_existing_dir_no_symlink(host_target_root, target_rel)
            if tomb_dir is None:
                continue
            try:
                tomb_st = os.lstat(tomb_dir)
            except OSError:
                continue
            if stat.S_ISLNK(tomb_st.st_mode) or not stat.S_ISDIR(tomb_st.st_mode):
                continue
            tomb_vec = [int(tomb_st.st_mtime_ns), int(tomb_st.st_ino)]
            if tomb_vec != [expected_mtime, expected_ino] and not (
                expected_ino > 0 and int(tomb_st.st_ino) == expected_ino
            ):
                continue
            prefix = f"{orig_rel}/"
            for child in [k for k in committed if k.startswith(prefix)]:
                committed.pop(child)
                dirty = True
            for child_key in [k for k in file_tombs if k.startswith(prefix)]:
                file_tombs.pop(child_key, None)
                tombs_dirty = True
            for child_dir_key in [k for k in dir_tombs if k.startswith(prefix)]:
                dir_tombs.pop(child_dir_key, None)
                tombs_dirty = True
            if dir_tombs.get(target_rel) != tomb_vec:
                dir_tombs[target_rel] = tomb_vec
                tombs_dirty = True
            if archived_dir_deletes.get(target_rel) != tomb_vec:
                archived_dir_deletes[target_rel] = tomb_vec
                sess_dirty = True

        for del_rel in active_sess.get("deletedPaths") or []:
            if not isinstance(del_rel, str):
                continue
            dplan = delete_plan.get(del_rel)
            if isinstance(dplan, dict) and dplan.get("noop"):
                if del_rel in committed:
                    committed.pop(del_rel, None)
                    dirty = True
                continue
            existing_file = self._b._locate_existing_regular_file_no_symlink(host_target_root, del_rel)
            cur_src_triple = self._b._lstat_file_triple(existing_file)
            already_archived = (
                del_rel in archived_deletes
                or existing_file is None
                or (isinstance(dplan, dict) and cur_src_triple != dplan.get("sourceStat"))
            )
            if not already_archived:
                continue
            if del_rel in committed:
                committed.pop(del_rel, None)
                dirty = True
            rec_entry = archived_deletes.get(del_rel)
            if isinstance(rec_entry, dict) and isinstance(rec_entry.get("path"), str):
                rec_path = str(rec_entry["path"])
                rec_stat = rec_entry.get("stat")
                rec_vec: list[int] | None = None
                if isinstance(rec_stat, list) and len(rec_stat) == 3:
                    try:
                        rec_vec = [int(rec_stat[0]), int(rec_stat[1]), int(rec_stat[2])]
                    except (TypeError, ValueError):
                        rec_vec = None
                if (
                    rec_vec is not None
                    and self._b._locate_matching_tombstone_file(host_target_root, rec_path, rec_vec) is not None
                ):
                    norm_rec = {"path": rec_path, "stat": rec_vec}
                    if file_tombs.get(del_rel) != norm_rec:
                        file_tombs[del_rel] = norm_rec
                        tombs_dirty = True
                elif file_tombs.get(del_rel) == rec_entry:
                    file_tombs.pop(del_rel, None)
                    tombs_dirty = True
            elif isinstance(dplan, dict) and isinstance(dplan.get("targetRel"), str):
                target_rel = str(dplan["targetRel"])
                dplan_sz = _safe_int(dplan.get("sourceSize"), None)
                dplan_sha = dplan.get("sourceSha256")
                tomb_verified = (
                    self._b._verify_target_regular_file(
                        host_target_root,
                        target_rel,
                        dplan_sz,
                        str(dplan_sha),
                        None,
                    )
                    if dplan_sz is not None and isinstance(dplan_sha, str) and dplan_sha
                    else None
                )
                if tomb_verified is not None:
                    tomb_file = self._b._locate_existing_regular_file_no_symlink(host_target_root, target_rel)
                    tomb_triple = self._b._lstat_file_triple(tomb_file)
                    if tomb_triple is not None:
                        rec = {"path": target_rel, "stat": tomb_triple}
                        archived_deletes[del_rel] = rec
                        sess_dirty = True
                        if file_tombs.get(del_rel) != rec:
                            file_tombs[del_rel] = rec
                            tombs_dirty = True

        excluded_set = {
            p for p in (active_sess.get("excludedRelPaths") or []) if isinstance(p, str)
        }
        for rel in active_sess.get("uploadPaths") or []:
            if not isinstance(rel, str) or rel in excluded_set:
                continue
            meta = target_manifest.get(rel)
            if not isinstance(meta, dict):
                continue
            exp_sz = _safe_int(meta.get("size"), None)
            exp_sha = meta.get("sha256")
            if exp_sz is None or not isinstance(exp_sha, str) or not exp_sha:
                continue
            part_key = hashlib.sha256(rel.encode("utf-8")).hexdigest()
            part_exists = bool(
                staging_accessible
                and sess_staging_dir is not None
                and (sess_staging_dir / f"{part_key}.part").exists()
            )
            was_published_by_session = (rel in published_files) or (staging_accessible and not part_exists)
            if exp_sz == 0 and not was_published_by_session:
                intent = (active_sess.get("zeroPublishIntents") or {}).get(rel)
                if isinstance(intent, list) and len(intent) == 3:
                    existing = self._b._locate_existing_regular_file_no_symlink(host_target_root, rel)
                    if existing is not None:
                        try:
                            identity = os.lstat(existing)
                            was_published_by_session = (
                                [identity.st_dev, identity.st_ino, identity.st_mtime_ns] == intent
                            )
                        except OSError:
                            pass
            if not was_published_by_session:
                continue
            cur_stat = self._b._verify_target_regular_file(
                host_target_root, rel, exp_sz, exp_sha, published_files.get(rel)
            )
            if cur_stat is not None:
                if published_files.get(rel) != cur_stat:
                    published_files[rel] = cur_stat
                    sess_dirty = True
                new_entry = {"size": exp_sz, "sha256": exp_sha, "nasStat": cur_stat}
                if committed.get(rel) != new_entry:
                    committed[rel] = new_entry
                    dirty = True
                if rel in file_tombs:
                    t_entry = file_tombs.pop(rel, None)
                    tombs_dirty = True
                    if isinstance(t_entry, dict):
                        t_path = str(t_entry.get("path") or "")
                        t_stat = t_entry.get("stat")
                        if t_path:
                            stale_tomb = self._b._locate_matching_tombstone_file(
                                host_target_root, t_path, t_stat
                            )
                            if stale_tomb is not None:
                                stale_tomb.unlink(missing_ok=True)

        versions_dirty = False
        archived_versions_rec = active_sess.get("archivedVersions")
        if isinstance(archived_versions_rec, dict) and archived_versions_rec:
            reconciled_vers: dict[str, dict[str, Any]] = {}
            existing_vers_map = self._b._versions.get(job_id) or {}
            for v_rel, v_rec in archived_versions_rec.items():
                if not isinstance(v_rel, str) or not isinstance(v_rec, dict):
                    continue
                if v_rel not in published_files and v_rel not in archived_deletes:
                    continue
                vid = str(v_rec.get("versionId") or "").strip()
                if not SAFE_VERSION_ID_RE.fullmatch(vid):
                    continue
                if any(item.get("versionId") == vid for item in (existing_vers_map.get(v_rel) or [])):
                    continue
                if self._b._version_blob_exists(host_target_root, v_rec):
                    reconciled_vers[v_rel] = v_rec
            if reconciled_vers:
                self._b._merge_archived_versions_locked(job_id, reconciled_vers)
                versions_dirty = True

        if not (tombs_dirty or dirty or sess_dirty or versions_dirty):
            return
        owner_ids = self._b.sandbox.data_owner_ids() if os.name == "posix" and os.geteuid() == 0 else None
        if versions_dirty:
            self._b._persist_versions_index_locked(job_id, host_target_root, owner_ids=owner_ids)
        updated_tombs = {"files": file_tombs, "dirs": dir_tombs}
        commit_doc_out = self._b._extract_session_commit_doc(active_sess)
        with self._b._lock:
            job_now = next((j for j in self._b._state["jobs"] if j["id"] == job_id), None)
            if job_now is None or str(job_now.get("activeSessionId") or "") != active_sid:
                return
            live_sess = self._b._sessions.get(active_sid)
            if not isinstance(live_sess, dict) or live_sess.get("jobId") != job_id:
                return
            if sess_dirty:
                for ck, cv in commit_doc_out.items():
                    live_sess[ck] = cv
            if versions_dirty:
                ver_bytes, ver_count = self._b._compute_versions_totals(self._b._versions.get(job_id) or {})
                job_now["versionArchiveBytes"] = ver_bytes
                job_now["versionArchiveCount"] = ver_count
                self._b._persist_locked()
        if tombs_dirty:
            self._b._write_bounded_json(self._b._tombstones_file(job_id), updated_tombs)
            self._b._tombstones[job_id] = updated_tombs
        if sess_dirty and SAFE_STATE_ID_RE.fullmatch(active_sid):
            try:
                self._b._write_commit_journal_json(
                    self._b._session_commit_file(active_sid),
                    commit_doc_out,
                )
            except (OSError, SecurityBoundaryError):
                pass

        if dirty:
            self._b._write_manifest_snapshot_locked(job_id, committed)
            self._b._manifests[job_id] = committed

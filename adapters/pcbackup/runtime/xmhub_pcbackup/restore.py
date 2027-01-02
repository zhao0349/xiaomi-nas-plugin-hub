"""Web file browsing, version listing, download streaming, and atomic/copy-new restore flows."""

from __future__ import annotations

import errno
import os
import secrets
import stat
from http import HTTPStatus
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from hub.security import SecurityBoundaryError

from .constants import (
    RESERVED_PCBACKUP_STAGING_NAMES,
    SAFE_STATE_ID_RE,
    SAFE_VERSION_ID_RE,
    SHA256_HEX_RE,
    _safe_int,
    normalize_retention_policy,
    validate_backup_rel_path,
)

if TYPE_CHECKING:
    from .backend import PcBackupBackend


class RestoreService:
    """Web file browsing, version listing, download streaming, and atomic/copy-new restore flows."""

    def __init__(self, backend: PcBackupBackend) -> None:
        self._b = backend

    @staticmethod
    def _resolve_browse_dir_no_symlink(host_target_root: Path, rel_dir: str) -> Path | None:
        curr = host_target_root
        try:
            root_st = os.lstat(curr)
        except OSError:
            return None
        if stat.S_ISLNK(root_st.st_mode) or not stat.S_ISDIR(root_st.st_mode):
            raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "备份目标根目录不允许为符号链接")
        if not rel_dir:
            return curr
        for seg in PurePosixPath(rel_dir).parts:
            curr = curr / seg
            try:
                st = os.lstat(curr)
            except FileNotFoundError:
                return None
            except OSError as exc:
                raise SecurityBoundaryError("BROWSE_PATH_UNAVAILABLE", "无法访问目标目录") from exc
            if stat.S_ISLNK(st.st_mode):
                raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "拒绝访问符号链接目录")
            if not stat.S_ISDIR(st.st_mode):
                raise SecurityBoundaryError("NOT_A_DIRECTORY", "指定路径不是目录", int(HTTPStatus.BAD_REQUEST))
        try:
            curr.resolve().relative_to(host_target_root.resolve())
        except ValueError as exc:
            raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "目录路径解析越界") from exc
        return curr

    def browse_job_files(
        self,
        *,
        job_id: str,
        rel_dir: str = "",
        include_deleted: bool = False,
    ) -> dict[str, Any]:
        cleaned_dir = (rel_dir or "").strip().strip("/")
        norm_dir = validate_backup_rel_path(cleaned_dir) if cleaned_dir else ""
        with self._b._job_lock(job_id):
            with self._b._lock:
                job = self._b._find_job_locked(job_id)
                nas_target_path = str(job["nasTargetPath"])
            self._b.sandbox.ensure_pool_ready()
            norm_target, host_target_root = self._b.sandbox.normalize_logical_and_host_path(nas_target_path)
            if host_target_root.exists() and not host_target_root.is_symlink() and host_target_root.is_dir():
                self._b._reconcile_pending_restore(job_id, host_target_root)
            with self._b._lock:
                versions_map = self._b._versions.get(job_id) or {}
                tombs_doc = self._b._normalize_tombstones_doc(self._b._tombstones.get(job_id))
                file_tombs = tombs_doc["files"]

            entries_by_name: dict[str, dict[str, Any]] = {}
            target_dir = self._b._resolve_browse_dir_no_symlink(host_target_root, norm_dir)
            if target_dir is not None:
                try:
                    with os.scandir(target_dir) as it:
                        for sc in it:
                            name = sc.name
                            if not norm_dir and name in RESERVED_PCBACKUP_STAGING_NAMES:
                                continue
                            if name.endswith(".del"):
                                continue
                            try:
                                st = os.lstat(sc.path)
                            except OSError:
                                continue
                            if stat.S_ISLNK(st.st_mode):
                                continue
                            child_rel = f"{norm_dir}/{name}" if norm_dir else name
                            if stat.S_ISDIR(st.st_mode):
                                entries_by_name[name] = {
                                    "name": name,
                                    "relPath": child_rel,
                                    "kind": "dir",
                                    "deleted": False,
                                    "size": 0,
                                    "mtime": int(st.st_mtime),
                                    "versionCount": 0,
                                    "latestVersionId": None,
                                }
                            elif stat.S_ISREG(st.st_mode):
                                vers = versions_map.get(child_rel) or []
                                entries_by_name[name] = {
                                    "name": name,
                                    "relPath": child_rel,
                                    "kind": "file",
                                    "deleted": False,
                                    "size": int(st.st_size),
                                    "mtime": int(st.st_mtime),
                                    "versionCount": len(vers),
                                    "latestVersionId": vers[0]["versionId"] if vers else None,
                                }
                except OSError as exc:
                    raise SecurityBoundaryError("BROWSE_FAILED", f"读取备份目录失败: {exc}") from exc

            if include_deleted:
                prefix = f"{norm_dir}/" if norm_dir else ""
                candidate_rels = set(versions_map.keys()) | set(file_tombs.keys())
                for cand_rel in sorted(candidate_rels):
                    if prefix and not cand_rel.startswith(prefix):
                        continue
                    remainder = cand_rel[len(prefix):] if prefix else cand_rel
                    if not remainder:
                        continue
                    parts = remainder.split("/")
                    head = parts[0]
                    if len(parts) == 1:
                        if head in entries_by_name:
                            continue
                        vers = versions_map.get(cand_rel) or []
                        if vers:
                            latest = vers[0]
                            entries_by_name[head] = {
                                "name": head,
                                "relPath": cand_rel,
                                "kind": "file",
                                "deleted": True,
                                "size": _safe_int(latest.get("size"), 0) or 0,
                                "mtime": _safe_int(latest.get("archivedAt"), 0) or 0,
                                "versionCount": len(vers),
                                "latestVersionId": latest.get("versionId"),
                            }
                        else:
                            tomb = file_tombs.get(cand_rel)
                            if isinstance(tomb, dict) and isinstance(tomb.get("path"), str):
                                tomb_file = self._b._locate_existing_regular_file_no_symlink(
                                    host_target_root, str(tomb["path"])
                                )
                                if tomb_file is not None:
                                    tst = os.lstat(tomb_file)
                                    entries_by_name[head] = {
                                        "name": head,
                                        "relPath": cand_rel,
                                        "kind": "file",
                                        "deleted": True,
                                        "size": int(tst.st_size),
                                        "mtime": int(tst.st_mtime),
                                        "versionCount": 0,
                                        "latestVersionId": None,
                                    }
                    else:
                        if head not in entries_by_name:
                            dir_rel = f"{norm_dir}/{head}" if norm_dir else head
                            entries_by_name[head] = {
                                "name": head,
                                "relPath": dir_rel,
                                "kind": "dir",
                                "deleted": True,
                                "size": 0,
                                "mtime": 0,
                                "versionCount": 0,
                                "latestVersionId": None,
                            }

            sorted_entries = sorted(
                entries_by_name.values(),
                key=lambda item: (0 if item["kind"] == "dir" else 1, item["deleted"], item["name"].lower()),
            )
            return {
                "ok": True,
                "jobId": job_id,
                "path": norm_dir,
                "nasTargetPath": norm_target,
                "entries": sorted_entries,
            }

    def list_file_versions(self, *, job_id: str, rel_path: str) -> dict[str, Any]:
        norm_rel = validate_backup_rel_path(rel_path)
        with self._b._job_lock(job_id):
            with self._b._lock:
                job = self._b._find_job_locked(job_id)
                nas_target_path = str(job["nasTargetPath"])
            self._b.sandbox.ensure_pool_ready()
            _, host_target_root = self._b.sandbox.normalize_logical_and_host_path(nas_target_path)
            if host_target_root.exists() and not host_target_root.is_symlink() and host_target_root.is_dir():
                self._b._reconcile_pending_restore(job_id, host_target_root)
            with self._b._lock:
                manifest_entry = (self._b._manifests.get(job_id) or {}).get(norm_rel)
                raw_versions = list((self._b._versions.get(job_id) or {}).get(norm_rel) or [])
            current_file = self._b._locate_existing_regular_file_no_symlink(host_target_root, norm_rel)
            if current_file is not None:
                st = os.lstat(current_file)
                current_info: dict[str, Any] = {
                    "exists": True,
                    "size": int(st.st_size),
                    "mtime": int(st.st_mtime),
                    "sha256": str(manifest_entry.get("sha256") or "") if isinstance(manifest_entry, dict) else "",
                }
            else:
                current_info = {"exists": False, "size": 0, "mtime": 0, "sha256": ""}

            versions_dir = self._b._verify_existing_versions_dir(host_target_root)
            versions_out: list[dict[str, Any]] = []
            for item in raw_versions:
                blob_name = str(item.get("blobName") or "")
                available = False
                if versions_dir is not None and blob_name:
                    cand = versions_dir / blob_name
                    try:
                        cst = os.lstat(cand)
                        available = (not stat.S_ISLNK(cst.st_mode)) and stat.S_ISREG(cst.st_mode)
                    except OSError:
                        available = False
                versions_out.append({
                    "versionId": item["versionId"],
                    "generation": item["generation"],
                    "archivedAt": item["archivedAt"],
                    "size": item["size"],
                    "sha256": item["sha256"],
                    "reason": item["reason"],
                    "available": available,
                })

            return {
                "ok": True,
                "jobId": job_id,
                "relPath": norm_rel,
                "current": current_info,
                "versions": versions_out,
            }

    def _resolve_source_file_locked(
        self,
        job_id: str,
        host_target_root: Path,
        norm_rel: str,
        version_id: str | None,
    ) -> tuple[Path, str, str]:
        cleaned_vid = (version_id or "").strip()
        if not cleaned_vid or cleaned_vid == "current":
            current_file = self._b._locate_existing_regular_file_no_symlink(host_target_root, norm_rel)
            if current_file is None:
                raise SecurityBoundaryError(
                    "FILE_NOT_FOUND",
                    "当前备份目录中不存在该文件，请选择历史版本",
                    int(HTTPStatus.NOT_FOUND),
                )
            manifest_entry = (self._b._manifests.get(job_id) or {}).get(norm_rel)
            expected_sha = str(manifest_entry.get("sha256") or "") if isinstance(manifest_entry, dict) else ""
            return current_file, "current", expected_sha

        if not SAFE_VERSION_ID_RE.fullmatch(cleaned_vid):
            raise SecurityBoundaryError("INVALID_VERSION_ID", "历史版本标识格式非法", int(HTTPStatus.BAD_REQUEST))
        vers = (self._b._versions.get(job_id) or {}).get(norm_rel) or []
        match = next((v for v in vers if v.get("versionId") == cleaned_vid), None)
        if match is None:
            raise SecurityBoundaryError("VERSION_NOT_FOUND", "找不到指定的历史版本记录", int(HTTPStatus.NOT_FOUND))
        versions_dir = self._b._verify_existing_versions_dir(host_target_root)
        if versions_dir is None:
            raise SecurityBoundaryError("VERSION_BLOB_MISSING", "历史版本归档文件不存在", int(HTTPStatus.NOT_FOUND))
        blob_path = versions_dir / str(match["blobName"])
        try:
            st = os.lstat(blob_path)
        except FileNotFoundError as exc:
            raise SecurityBoundaryError("VERSION_BLOB_MISSING", "历史版本归档文件已丢失", int(HTTPStatus.NOT_FOUND)) from exc
        if stat.S_ISLNK(st.st_mode):
            raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "拒绝访问符号链接归档文件")
        if not stat.S_ISREG(st.st_mode):
            raise SecurityBoundaryError("NON_REGULAR_FILE", "历史版本归档目标不是常规文件")
        try:
            blob_path.resolve().relative_to(versions_dir.resolve())
        except ValueError as exc:
            raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "归档文件路径解析越界") from exc
        return blob_path, cleaned_vid, str(match.get("sha256") or "")

    def open_download_file(
        self,
        *,
        job_id: str,
        rel_path: str,
        version_id: str | None = None,
    ) -> tuple[int, int, str]:
        norm_rel = validate_backup_rel_path(rel_path)
        with self._b._job_lock(job_id):
            with self._b._lock:
                job = self._b._find_job_locked(job_id)
                nas_target_path = str(job["nasTargetPath"])
            self._b.sandbox.ensure_pool_ready()
            _, host_target_root = self._b.sandbox.normalize_logical_and_host_path(nas_target_path)
            if host_target_root.exists() and not host_target_root.is_symlink() and host_target_root.is_dir():
                self._b._reconcile_pending_restore(job_id, host_target_root)
            source_path, resolved_vid, _ = self._b._resolve_source_file_locked(
                job_id, host_target_root, norm_rel, version_id
            )
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
            if hasattr(os, "O_BINARY"):
                flags |= getattr(os, "O_BINARY")
            try:
                fd = os.open(source_path, flags)
            except OSError as exc:
                if exc.errno == getattr(errno, "ELOOP", -1):
                    raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "拒绝下载符号链接文件") from exc
                raise SecurityBoundaryError("FILE_UNREADABLE", "无法打开待下载文件", int(HTTPStatus.NOT_FOUND)) from exc
            try:
                fst = os.fstat(fd)
                if not stat.S_ISREG(fst.st_mode):
                    raise SecurityBoundaryError("NON_REGULAR_FILE", "仅支持下载常规文件")
                size = int(fst.st_size)
            except Exception:
                os.close(fd)
                raise
            base_name = PurePosixPath(norm_rel).name
            if resolved_vid != "current":
                stem = Path(base_name).stem
                suffix = Path(base_name).suffix
                download_name = f"{stem}.{resolved_vid}{suffix}"
            else:
                download_name = base_name
            return fd, size, download_name

    def _record_pre_restore_version(
        self,
        job_id: str,
        host_target_root: Path,
        norm_rel: str,
        pre_restore_rec: dict[str, Any] | None,
        policy: dict[str, Any],
        *,
        owner_ids: tuple[int, int] | None = None,
    ) -> dict[str, Any]:
        """Persist a pre_restore archive entry, prune if configured, and update job archive totals.

        Caller MUST hold `self._job_lock(job_id)` and MUST NOT hold `self._lock`.
        """
        versions_updated = False
        if pre_restore_rec is not None and self._b._version_blob_exists(host_target_root, pre_restore_rec):
            self._b._merge_archived_versions_locked(job_id, {norm_rel: pre_restore_rec})
            if policy["mode"] != "off":
                self._b._prune_versions_locked(
                    {"id": job_id, "retentionPolicy": policy},
                    host_target_root,
                )
            self._b._persist_versions_index_locked(job_id, host_target_root, owner_ids=owner_ids)
            versions_updated = True

        with self._b._lock:
            job = self._b._find_job_locked(job_id)
            if versions_updated:
                ver_bytes, ver_count = self._b._compute_versions_totals(self._b._versions.get(job_id) or {})
                job["versionArchiveBytes"] = ver_bytes
                job["versionArchiveCount"] = ver_count
                self._b._persist_locked()
            return self._b._public_job_view(job)

    def _complete_restore_intent(
        self,
        job_id: str,
        host_target_root: Path,
        intent: dict[str, Any],
        *,
        owner_ids: tuple[int, int] | None = None,
    ) -> dict[str, Any]:
        """Finalize an in-place restore after the target file has been published on disk.

        Caller MUST hold `self._job_lock(job_id)` and MUST NOT hold `self._lock`.
        """
        norm_rel = validate_backup_rel_path(str(intent.get("relPath") or ""))
        src_size = max(0, _safe_int(intent.get("restoredSize"), 0) or 0)
        actual_sha = str(intent.get("restoredSha256") or "").strip().lower()
        policy = normalize_retention_policy(intent.get("policy"))
        pre_restore_rec = intent.get("preRestore") if isinstance(intent.get("preRestore"), dict) else None

        dest_file = self._b._locate_existing_regular_file_no_symlink(host_target_root, norm_rel)
        if dest_file is None:
            raise SecurityBoundaryError("FILE_NOT_FOUND", "恢复目标文件不存在", int(HTTPStatus.NOT_FOUND))
        dest_st = os.lstat(dest_file)
        stat_vec = [
            int(dest_st.st_ino),
            int(dest_st.st_mtime_ns),
            int(getattr(dest_st, "st_ctime_ns", dest_st.st_mtime_ns)),
        ]
        with self._b._lock:
            committed_prev = dict(self._b._manifests.get(job_id) or {})
            tombs_doc = self._b._normalize_tombstones_doc(self._b._tombstones.get(job_id))
        self._b._persist_commit_manifest(
            job_id,
            committed_prev,
            {norm_rel: {"size": src_size, "sha256": actual_sha}},
            {norm_rel: stat_vec},
            {norm_rel},
            batch=True,
        )
        owned_tomb = tombs_doc["files"].pop(norm_rel, None)
        if isinstance(owned_tomb, dict):
            if isinstance(owned_tomb.get("path"), str):
                stale_del = self._b._locate_existing_regular_file_no_symlink(
                    host_target_root, str(owned_tomb["path"])
                )
                if stale_del is not None and self._b._lstat_matches_file_tombstone(
                    stale_del, owned_tomb.get("stat")
                ):
                    stale_del.unlink(missing_ok=True)
            self._b._tombstones[job_id] = tombs_doc
            self._b._write_bounded_json(self._b._tombstones_file(job_id), tombs_doc)

        job_view = self._b._record_pre_restore_version(
            job_id,
            host_target_root,
            norm_rel,
            pre_restore_rec,
            policy,
            owner_ids=owner_ids,
        )
        self._b._restore_intent_file(job_id).unlink(missing_ok=True)
        return job_view

    def _reconcile_pending_restore(self, job_id: str, host_target_root: Path) -> dict[str, Any] | None:
        """Reconcile an interrupted in-place restore intent before any further job mutation or read.

        Caller MUST hold `self._job_lock(job_id)` and MUST NOT hold `self._lock`.
        Returns the reconciled intent dict if the interrupted restore had already published and was
        completed; otherwise returns None (including when rolled back or superseded by external edits).
        """
        if not SAFE_STATE_ID_RE.fullmatch(job_id):
            return None
        intent_path = self._b._restore_intent_file(job_id)
        if not intent_path.is_file() or intent_path.is_symlink():
            return None
        intent = self._b._read_bounded_json(intent_path, default=None)
        if not isinstance(intent, dict) or str(intent.get("jobId") or "") != job_id:
            intent_path.unlink(missing_ok=True)
            return None
        try:
            norm_rel = validate_backup_rel_path(str(intent.get("relPath") or ""))
        except SecurityBoundaryError:
            intent_path.unlink(missing_ok=True)
            return None
        restored_size = _safe_int(intent.get("restoredSize"), None)
        restored_sha = str(intent.get("restoredSha256") or "").strip().lower()
        if restored_size is None or restored_size < 0 or not SHA256_HEX_RE.fullmatch(restored_sha):
            intent_path.unlink(missing_ok=True)
            return None

        existing = self._b._locate_existing_regular_file_no_symlink(host_target_root, norm_rel)
        cur_triple = self._b._lstat_file_triple(existing)
        prev_triple = intent.get("prevStat")
        pre_restore_rec = intent.get("preRestore") if isinstance(intent.get("preRestore"), dict) else None
        published = False
        if existing is not None and (prev_triple is None or cur_triple != prev_triple):
            verified = self._b._verify_target_regular_file(
                host_target_root, norm_rel, restored_size, restored_sha, None
            )
            published = verified is not None

        owner_ids = self._b.sandbox.data_owner_ids() if os.name == "posix" and os.geteuid() == 0 else None
        if published:
            self._b._complete_restore_intent(job_id, host_target_root, intent, owner_ids=owner_ids)
            return intent

        still_pre_restore = False
        if prev_triple is None:
            still_pre_restore = existing is None
        elif existing is not None and cur_triple == prev_triple:
            if pre_restore_rec is not None:
                pre_size = _safe_int(pre_restore_rec.get("size"), None)
                pre_sha = str(pre_restore_rec.get("sha256") or "").strip().lower()
                if pre_size is not None and pre_size >= 0 and SHA256_HEX_RE.fullmatch(pre_sha):
                    still_pre_restore = (
                        self._b._verify_target_regular_file(
                            host_target_root, norm_rel, pre_size, pre_sha, None
                        )
                        is not None
                    )
                else:
                    still_pre_restore = True
            else:
                still_pre_restore = True

        if still_pre_restore:
            if pre_restore_rec is not None:
                pre_vid = str(pre_restore_rec.get("versionId") or "").strip()
                existing_vers = (self._b._versions.get(job_id) or {}).get(norm_rel) or []
                if pre_vid and not any(item.get("versionId") == pre_vid for item in existing_vers):
                    self._b._unlink_version_blob_safe(
                        self._b._verify_existing_versions_dir(host_target_root),
                        str(pre_restore_rec.get("blobName") or ""),
                    )
            intent_path.unlink(missing_ok=True)
            return None

        if pre_restore_rec is not None:
            policy = normalize_retention_policy(intent.get("policy"))
            self._b._record_pre_restore_version(
                job_id,
                host_target_root,
                norm_rel,
                pre_restore_rec,
                policy,
                owner_ids=owner_ids,
            )
        intent_path.unlink(missing_ok=True)
        return None

    def restore_file_version(
        self,
        *,
        job_id: str,
        rel_path: str,
        version_id: str | None = None,
        target_mode: str = "original",
        target_dir: str | None = None,
    ) -> dict[str, Any]:
        norm_rel = validate_backup_rel_path(rel_path)
        mode = (target_mode or "original").strip().lower()
        if mode not in ("original", "custom"):
            raise SecurityBoundaryError(
                "INVALID_RESTORE_MODE",
                "恢复目标模式仅支持 original 或 custom",
                int(HTTPStatus.BAD_REQUEST),
            )
        with self._b._job_lock(job_id):
            with self._b._lock:
                job = self._b._find_job_locked(job_id)
                nas_target_path = str(job["nasTargetPath"])
            with self._b._heavy_io_sem:
                self._b.sandbox.ensure_pool_ready()
                norm_job_root, host_target_root = self._b.sandbox.ensure_host_dir(nas_target_path)
                reconciled_intent = self._b._reconcile_pending_restore(job_id, host_target_root)
                cleaned_req_vid = (version_id or "").strip()
                if (
                    mode == "original"
                    and isinstance(reconciled_intent, dict)
                    and str(reconciled_intent.get("relPath") or "") == norm_rel
                    and str(reconciled_intent.get("sourceVersionId") or "") == cleaned_req_vid
                ):
                    with self._b._lock:
                        job = self._b._find_job_locked(job_id)
                        job_view = self._b._public_job_view(job)
                    return {
                        "ok": True,
                        "restoredPath": f"{norm_job_root}/{norm_rel}",
                        "size": max(0, _safe_int(reconciled_intent.get("restoredSize"), 0) or 0),
                        "sha256": str(reconciled_intent.get("restoredSha256") or ""),
                        "job": job_view,
                    }

                with self._b._lock:
                    job = self._b._find_job_locked(job_id)
                    policy = normalize_retention_policy(job.get("retentionPolicy"))
                    cur_gen = _safe_int(job.get("manifestGeneration"), 0) or 0
                    committed_prev = dict(self._b._manifests.get(job_id) or {})

                source_path, resolved_vid, expected_sha = self._b._resolve_source_file_locked(
                    job_id, host_target_root, norm_rel, version_id
                )
                if mode == "original" and resolved_vid == "current":
                    raise SecurityBoundaryError(
                        "INVALID_RESTORE_TARGET",
                        "当前版本已位于原备份路径，请选择历史版本或指定其他 NAS 恢复目录",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                src_st = os.lstat(source_path)
                if stat.S_ISLNK(src_st.st_mode) or not stat.S_ISREG(src_st.st_mode):
                    raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "拒绝从符号链接或非常规文件恢复")
                src_size = int(src_st.st_size)
                self._b.sandbox.assert_pool_space_available(src_size)
                actual_sha = self._b._stream_verify_part_file(source_path, src_size)
                if expected_sha and actual_sha != expected_sha:
                    raise SecurityBoundaryError(
                        "CHECKSUM_MISMATCH",
                        "待恢复文件的 SHA-256 校验未通过",
                        int(HTTPStatus.CONFLICT),
                    )

                owner_ids = self._b.sandbox.data_owner_ids() if os.name == "posix" and os.geteuid() == 0 else None
                if mode == "original":
                    dest_file = self._b._verify_safe_subpath(host_target_root, norm_rel, owner_ids)
                    prev_existing = self._b._locate_existing_regular_file_no_symlink(host_target_root, norm_rel)
                    prev_stat_triple = self._b._lstat_file_triple(prev_existing)
                    pre_restore_rec: dict[str, Any] | None = None
                    if policy["mode"] != "off" and prev_existing is not None:
                        prev_sha = self._b._verified_existing_file_sha(
                            host_target_root, norm_rel, committed_prev.get(norm_rel)
                        )
                        pre_restore_rec = self._b._archive_file_revision_locked(
                            host_target_root,
                            prev_existing,
                            rel_path=norm_rel,
                            generation=cur_gen,
                            reason="pre_restore",
                            expected_sha=prev_sha,
                            owner_ids=owner_ids,
                            seq=self._b._next_version_seq_locked(job_id, norm_rel),
                        )

                    restore_intent = {
                        "jobId": job_id,
                        "relPath": norm_rel,
                        "sourceVersionId": resolved_vid,
                        "restoredSize": src_size,
                        "restoredSha256": actual_sha,
                        "preRestore": pre_restore_rec,
                        "policy": policy,
                        "prevStat": prev_stat_triple,
                    }
                    intent_path = self._b._restore_intent_file(job_id)
                    try:
                        self._b._write_bounded_json(intent_path, restore_intent)
                    except Exception:
                        if pre_restore_rec is not None:
                            self._b._unlink_version_blob_safe(
                                self._b._verify_existing_versions_dir(host_target_root),
                                str(pre_restore_rec.get("blobName") or ""),
                            )
                        raise

                    try:
                        self._b._stream_atomic_replace(
                            source_path,
                            dest_file,
                            src_size,
                            actual_sha,
                            owner_ids=owner_ids,
                            unlink_part=False,
                        )
                    except Exception:
                        if pre_restore_rec is not None:
                            self._b._unlink_version_blob_safe(
                                self._b._verify_existing_versions_dir(host_target_root),
                                str(pre_restore_rec.get("blobName") or ""),
                            )
                        intent_path.unlink(missing_ok=True)
                        raise

                    job_view = self._b._complete_restore_intent(
                        job_id,
                        host_target_root,
                        restore_intent,
                        owner_ids=owner_ids,
                    )
                    restored_logical = f"{norm_job_root}/{norm_rel}"
                else:
                    raw_target_dir = (target_dir or "").strip()
                    if not raw_target_dir:
                        raise SecurityBoundaryError(
                            "TARGET_DIR_REQUIRED",
                            "请选择有效的 NAS 恢复目标目录",
                            int(HTTPStatus.BAD_REQUEST),
                        )
                    norm_dest_dir, host_dest_dir = self._b.sandbox.ensure_host_dir(raw_target_dir)
                    dest_owner_ids = owner_ids
                    base_name = PurePosixPath(norm_rel).name
                    dest_name = base_name
                    cand = host_dest_dir / dest_name
                    if cand.exists() or cand.is_symlink():
                        stem = Path(base_name).stem
                        suffix = Path(base_name).suffix
                        ts_tag = int(self._b.wall_clock())
                        dest_name = f"{stem}.restored-{ts_tag}{suffix}"
                        cand = host_dest_dir / dest_name
                        while cand.exists() or cand.is_symlink():
                            dest_name = f"{stem}.restored-{ts_tag}-{secrets.token_hex(3)}{suffix}"
                            cand = host_dest_dir / dest_name
                    dest_file = self._b._verify_safe_subpath(host_dest_dir, dest_name, dest_owner_ids)
                    self._b._stream_atomic_replace(
                        source_path,
                        dest_file,
                        src_size,
                        actual_sha,
                        owner_ids=dest_owner_ids,
                        unlink_part=False,
                    )
                    with self._b._lock:
                        job = self._b._find_job_locked(job_id)
                        job_view = self._b._public_job_view(job)
                    restored_logical = f"{norm_dest_dir}/{dest_name}"

            return {
                "ok": True,
                "restoredPath": restored_logical,
                "size": src_size,
                "sha256": actual_sha,
                "job": job_view,
            }

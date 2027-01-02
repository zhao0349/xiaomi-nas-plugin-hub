"""Historical version indexing, content archiving, safe blob unlinking, and retention pruning."""

from __future__ import annotations

import copy
import errno
import hashlib
import os
import secrets
import stat
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hub.security import SecurityBoundaryError, ensure_private_dir

from .constants import (
    PCBACKUP_VERSIONS_DIRNAME,
    PCBACKUP_VERSIONS_INDEX_FILENAME,
    SAFE_STATE_ID_RE,
    SAFE_VERSION_ID_RE,
    SHA256_HEX_RE,
    _safe_int,
    normalize_retention_policy,
    validate_backup_rel_path,
    validate_retention_policy,
)

if TYPE_CHECKING:
    from .backend import PcBackupBackend


class VersionManager:
    """Historical version indexing, content archiving, safe blob unlinking, and retention pruning."""

    def __init__(self, backend: PcBackupBackend) -> None:
        self._b = backend

    @staticmethod
    def _version_sort_key(rec: dict[str, Any]) -> tuple[int, int, int, str]:
        return (
            _safe_int(rec.get("seq"), 0) or 0,
            _safe_int(rec.get("archivedAt"), 0) or 0,
            _safe_int(rec.get("generation"), 0) or 0,
            str(rec.get("versionId") or ""),
        )

    def _next_version_seq_locked(
        self,
        job_id: str,
        rel_path: str,
        extra_records: dict[str, dict[str, Any]] | None = None,
    ) -> int:
        max_seq = 0
        for item in (self._b._versions.get(job_id) or {}).get(rel_path) or []:
            if isinstance(item, dict):
                s = _safe_int(item.get("seq"), 0) or 0
                if s > max_seq:
                    max_seq = s
        if isinstance(extra_records, dict):
            extra = extra_records.get(rel_path)
            if isinstance(extra, dict):
                s = _safe_int(extra.get("seq"), 0) or 0
                if s > max_seq:
                    max_seq = s
        return max_seq + 1

    @staticmethod
    def _normalize_versions_doc(cls, raw: Any) -> dict[str, list[dict[str, Any]]]:
        if not isinstance(raw, dict):
            return {}
        files_map = raw.get("files") if isinstance(raw.get("files"), dict) else raw
        out: dict[str, list[dict[str, Any]]] = {}
        for rel, entries in files_map.items():
            if not isinstance(rel, str) or not isinstance(entries, list):
                continue
            try:
                norm_rel = validate_backup_rel_path(rel)
            except SecurityBoundaryError:
                continue
            cleaned: list[dict[str, Any]] = []
            seen_ids: set[str] = set()
            for item in entries:
                if not isinstance(item, dict):
                    continue
                vid = str(item.get("versionId") or "").strip()
                if not SAFE_VERSION_ID_RE.fullmatch(vid) or vid in seen_ids:
                    continue
                seen_ids.add(vid)
                blob_name = str(item.get("blobName") or f"{vid}.ver").strip()
                if blob_name != f"{vid}.ver":
                    continue
                size_val = max(0, _safe_int(item.get("size"), 0) or 0)
                gen_val = max(0, _safe_int(item.get("generation"), 0) or 0)
                ts_val = max(0, _safe_int(item.get("archivedAt"), 0) or 0)
                seq_val = max(0, _safe_int(item.get("seq"), 0) or 0)
                sha_val = str(item.get("sha256") or "").strip().lower()
                if sha_val and not SHA256_HEX_RE.fullmatch(sha_val):
                    sha_val = ""
                reason = str(item.get("reason") or "modified").strip()
                if reason not in ("modified", "deleted", "pre_restore"):
                    reason = "modified"
                cleaned.append({
                    "versionId": vid,
                    "relPath": norm_rel,
                    "seq": seq_val,
                    "generation": gen_val,
                    "archivedAt": ts_val,
                    "size": size_val,
                    "sha256": sha_val,
                    "reason": reason,
                    "blobName": blob_name,
                })
            if cleaned:
                cleaned.sort(key=cls._version_sort_key, reverse=True)
                out[norm_rel] = cleaned
        return out

    @staticmethod
    def _compute_versions_totals(versions_map: dict[str, list[dict[str, Any]]]) -> tuple[int, int]:
        total_bytes = 0
        total_count = 0
        for entries in versions_map.values():
            for item in entries:
                total_bytes += max(0, _safe_int(item.get("size"), 0) or 0)
                total_count += 1
        return total_bytes, total_count

    @staticmethod
    def _verify_existing_versions_dir(host_target_root: Path) -> Path | None:
        versions_root = host_target_root / PCBACKUP_VERSIONS_DIRNAME
        try:
            lst = os.lstat(versions_root)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise SecurityBoundaryError("VERSION_ARCHIVE_UNAVAILABLE", "无法访问历史版本归档目录") from exc
        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
            raise SecurityBoundaryError("SYMLINK_ESCAPE_DENIED", "历史版本归档目录不允许为符号链接或非常规目录")
        return versions_root

    @staticmethod
    def _ensure_versions_dir(host_target_root: Path, owner_ids: tuple[int, int] | None = None) -> Path:
        try:
            target_lst = os.lstat(host_target_root)
        except OSError as exc:
            raise SecurityBoundaryError("TARGET_DIR_UNAVAILABLE", "备份目标目录不可访问") from exc
        if stat.S_ISLNK(target_lst.st_mode) or not stat.S_ISDIR(target_lst.st_mode):
            raise SecurityBoundaryError("SYMLINK_ESCAPE_DENIED", "备份目标根目录不允许为符号链接或非常规目录")
        versions_root = ensure_private_dir(host_target_root / PCBACKUP_VERSIONS_DIRNAME, mode=0o700)
        if owner_ids is not None:
            try:
                fd = os.open(versions_root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
                try:
                    os.fchown(fd, *owner_ids)
                finally:
                    os.close(fd)
            except OSError:
                pass
        return versions_root

    def _version_blob_exists(self, host_target_root: Path, rec: Any) -> bool:
        if not isinstance(rec, dict):
            return False
        blob_name = str(rec.get("blobName") or "").strip()
        if not blob_name.endswith(".ver"):
            return False
        if not SAFE_VERSION_ID_RE.fullmatch(blob_name[:-4]):
            return False
        versions_dir = self._b._verify_existing_versions_dir(host_target_root)
        if versions_dir is None:
            return False
        cand = versions_dir / blob_name
        try:
            st = os.lstat(cand)
        except OSError:
            return False
        return (not stat.S_ISLNK(st.st_mode)) and stat.S_ISREG(st.st_mode)

    def _verified_existing_file_sha(
        self,
        host_target_root: Path,
        rel_path: str,
        prev_meta: Any,
    ) -> str | None:
        if not isinstance(prev_meta, dict):
            return None
        prev_size = _safe_int(prev_meta.get("size"), None)
        prev_sha = str(prev_meta.get("sha256") or "").strip().lower()
        if prev_size is None or prev_size < 0 or not SHA256_HEX_RE.fullmatch(prev_sha):
            return None
        verified = self._b._verify_target_regular_file(
            host_target_root,
            rel_path,
            prev_size,
            prev_sha,
            prev_meta.get("nasStat"),
        )
        return prev_sha if verified is not None else None

    def _persist_versions_index_locked(
        self,
        job_id: str,
        host_target_root: Path | None,
        owner_ids: tuple[int, int] | None = None,
    ) -> None:
        versions_map = self._b._versions.get(job_id) or {}
        self._b._write_bounded_json(self._b._versions_file(job_id), versions_map)
        if host_target_root is None:
            return
        versions_dir = (
            self._b._ensure_versions_dir(host_target_root, owner_ids=owner_ids)
            if versions_map
            else self._b._verify_existing_versions_dir(host_target_root)
        )
        if versions_dir is None:
            return

        def _fchown_if_needed(path: Path) -> None:
            if owner_ids is not None:
                try:
                    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
                    try:
                        os.fchown(fd, *owner_ids)
                    finally:
                        os.close(fd)
                except OSError:
                    pass

        job_index_name = f"index-{job_id}.json"
        job_index_path = versions_dir / job_index_name
        if versions_map or (job_index_path.is_file() and not job_index_path.is_symlink()):
            self._b._write_bounded_json(
                job_index_path,
                {
                    "schemaVersion": 1,
                    "jobId": job_id,
                    "files": versions_map,
                },
            )
            _fchown_if_needed(job_index_path)

        index_path = versions_dir / PCBACKUP_VERSIONS_INDEX_FILENAME
        existing_index = self._b._read_bounded_json(index_path, default=None)
        jobs_map: dict[str, dict[str, Any]] = {}
        if isinstance(existing_index, dict):
            if isinstance(existing_index.get("jobs"), dict):
                for raw_jid, raw_jdoc in existing_index["jobs"].items():
                    if (
                        isinstance(raw_jid, str)
                        and SAFE_STATE_ID_RE.fullmatch(raw_jid)
                        and isinstance(raw_jdoc, dict)
                        and isinstance(raw_jdoc.get("files"), dict)
                    ):
                        jobs_map[raw_jid] = {
                            "jobId": raw_jid,
                            "indexFile": str(raw_jdoc.get("indexFile") or f"index-{raw_jid}.json"),
                            "files": raw_jdoc["files"],
                        }
            elif (
                isinstance(existing_index.get("jobId"), str)
                and SAFE_STATE_ID_RE.fullmatch(existing_index["jobId"])
                and isinstance(existing_index.get("files"), dict)
            ):
                old_jid = str(existing_index["jobId"])
                jobs_map[old_jid] = {
                    "jobId": old_jid,
                    "indexFile": f"index-{old_jid}.json",
                    "files": existing_index["files"],
                }

        should_update_shared = bool(versions_map) or (job_id in jobs_map)
        if should_update_shared:
            jobs_map[job_id] = {
                "jobId": job_id,
                "indexFile": job_index_name,
                "files": versions_map,
            }
            merged_files: dict[str, list[dict[str, Any]]] = {}
            for j_entry in jobs_map.values():
                j_files = j_entry.get("files") if isinstance(j_entry, dict) else None
                if not isinstance(j_files, dict):
                    continue
                for rel_k, recs in j_files.items():
                    if not isinstance(rel_k, str) or not isinstance(recs, list):
                        continue
                    bucket = merged_files.setdefault(rel_k, [])
                    seen_vids = {str(x.get("versionId") or "") for x in bucket if isinstance(x, dict)}
                    for rec in recs:
                        if isinstance(rec, dict):
                            vid = str(rec.get("versionId") or "")
                            if vid and vid not in seen_vids:
                                seen_vids.add(vid)
                                bucket.append(rec)
            self._b._write_bounded_json(
                index_path,
                {
                    "schemaVersion": 2,
                    "jobs": jobs_map,
                    "files": merged_files,
                },
            )
            _fchown_if_needed(index_path)

    def _archive_file_revision_locked(
        self,
        host_target_root: Path,
        existing_file: Path,
        *,
        rel_path: str,
        generation: int,
        reason: str,
        expected_sha: str | None = None,
        owner_ids: tuple[int, int] | None = None,
        seq: int | None = None,
    ) -> dict[str, Any] | None:
        try:
            src_st = os.lstat(existing_file)
        except OSError:
            return None
        if stat.S_ISLNK(src_st.st_mode):
            raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "拒绝归档符号链接目标")
        if not stat.S_ISREG(src_st.st_mode):
            return None
        size = int(src_st.st_size)
        now_ts = int(self._b.wall_clock())
        version_id = f"v{max(0, int(generation))}-{now_ts}-{secrets.token_hex(6)}"
        blob_name = f"{version_id}.ver"
        versions_dir = self._b._ensure_versions_dir(host_target_root, owner_ids=owner_ids)
        dest_blob = versions_dir / blob_name
        sha_hex = expected_sha if (isinstance(expected_sha, str) and SHA256_HEX_RE.fullmatch(expected_sha)) else ""

        linked = False
        try:
            os.link(existing_file, dest_blob)
            linked = True
        except OSError:
            linked = False

        if not linked:
            tmp_blob = versions_dir / f".{version_id}.{secrets.token_hex(4)}.tmp"
            rflags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
            wflags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
            if hasattr(os, "O_BINARY"):
                rflags |= getattr(os, "O_BINARY")
                wflags |= getattr(os, "O_BINARY")
            hasher = hashlib.sha256()
            try:
                rfd = os.open(existing_file, rflags)
            except OSError as exc:
                if exc.errno == getattr(errno, "ELOOP", -1):
                    raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "拒绝归档符号链接目标") from exc
                raise
            try:
                rfst = os.fstat(rfd)
                if not stat.S_ISREG(rfst.st_mode):
                    return None
                size = int(rfst.st_size)
                wfd = os.open(tmp_blob, wflags, 0o600)
                try:
                    while True:
                        buf = os.read(rfd, self._b.STREAM_BUFFER_BYTES)
                        if not buf:
                            break
                        hasher.update(buf)
                        view = memoryview(buf)
                        written = 0
                        while written < len(view):
                            n = os.write(wfd, view[written:])
                            if n <= 0:
                                raise OSError("short write while archiving version")
                            written += n
                    os.fsync(wfd)
                    if owner_ids is not None:
                        try:
                            os.fchown(wfd, *owner_ids)
                        except OSError:
                            pass
                except Exception:
                    try:
                        os.close(wfd)
                    except OSError:
                        pass
                    tmp_blob.unlink(missing_ok=True)
                    raise
                os.close(wfd)
                os.replace(tmp_blob, dest_blob)
                sha_hex = hasher.hexdigest()
            finally:
                os.close(rfd)
        else:
            dest_st = os.lstat(dest_blob)
            size = int(dest_st.st_size)
            if not sha_hex:
                sha_hex = self._b._stream_verify_part_file(dest_blob, size)

        return {
            "versionId": version_id,
            "relPath": rel_path,
            "seq": max(0, int(seq)) if seq is not None else 0,
            "generation": max(0, int(generation)),
            "archivedAt": now_ts,
            "size": size,
            "sha256": sha_hex,
            "reason": reason,
            "blobName": blob_name,
        }

    def _merge_archived_versions_locked(self, job_id: str, archived_versions: dict[str, dict[str, Any]]) -> None:
        if not archived_versions:
            return
        versions_map = self._b._versions.setdefault(job_id, {})
        for rel, rec in archived_versions.items():
            if not isinstance(rec, dict):
                continue
            vid = str(rec.get("versionId") or "").strip()
            if not SAFE_VERSION_ID_RE.fullmatch(vid):
                continue
            existing_list = versions_map.setdefault(rel, [])
            if any(item.get("versionId") == vid for item in existing_list):
                continue
            existing_list.append(dict(rec))
            existing_list.sort(key=self._b._version_sort_key, reverse=True)

    def _unlink_version_blob_safe(self, versions_dir: Path | None, blob_name: str) -> bool:
        if versions_dir is None or not blob_name.endswith(".ver"):
            return False
        vid = blob_name[:-4]
        if not SAFE_VERSION_ID_RE.fullmatch(vid):
            return False
        blob_path = versions_dir / blob_name
        try:
            st = os.lstat(blob_path)
        except FileNotFoundError:
            return True
        except OSError:
            return False
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return False
        try:
            blob_path.resolve().relative_to(versions_dir.resolve())
        except (ValueError, OSError):
            return False
        try:
            blob_path.unlink()
        except FileNotFoundError:
            return True
        except OSError:
            return False
        return True

    def _prune_versions_locked(self, job: dict[str, Any], host_target_root: Path) -> int:
        job_id = str(job["id"])
        policy = normalize_retention_policy(job.get("retentionPolicy"))
        mode = policy["mode"]
        if mode not in ("count", "days"):
            return 0
        versions_map = self._b._versions.get(job_id)
        if not versions_map:
            return 0
        versions_dir = self._b._verify_existing_versions_dir(host_target_root)
        pruned_count = 0
        now_ts = int(self._b.wall_clock())
        cutoff_ts = now_ts - int(policy["retentionDays"]) * 86400

        for rel in list(versions_map.keys()):
            entries = list(versions_map.get(rel) or [])
            entries.sort(key=self._b._version_sort_key, reverse=True)
            if mode == "count":
                limit = max(1, int(policy["maxVersions"]))
                kept = entries[:limit]
                expired = entries[limit:]
            else:
                kept = [e for e in entries if (_safe_int(e.get("archivedAt"), 0) or 0) >= cutoff_ts]
                expired = [e for e in entries if (_safe_int(e.get("archivedAt"), 0) or 0) < cutoff_ts]
            retained_expired: list[dict[str, Any]] = []
            for exp in expired:
                removed = versions_dir is None or self._b._unlink_version_blob_safe(
                    versions_dir, str(exp.get("blobName") or "")
                )
                if removed:
                    pruned_count += 1
                else:
                    retained_expired.append(exp)
            remaining = kept + retained_expired
            if retained_expired:
                remaining.sort(key=self._b._version_sort_key, reverse=True)
            if remaining:
                versions_map[rel] = remaining
            else:
                versions_map.pop(rel, None)
        return pruned_count

    def update_job_retention(self, *, job_id: str, retention_policy: dict[str, Any]) -> dict[str, Any]:
        validated = validate_retention_policy(retention_policy)
        with self._b._job_lock(job_id):
            with self._b._lock:
                job = self._b._find_job_locked(job_id)
                nas_target_path = str(job["nasTargetPath"])
            pruned_count = 0
            if validated["mode"] in ("count", "days") and self._b.sandbox.is_pool_ready():
                try:
                    _, host_target_root = self._b.sandbox.normalize_logical_and_host_path(nas_target_path)
                    if host_target_root.exists() and not host_target_root.is_symlink() and host_target_root.is_dir():
                        self._b._reconcile_pending_restore(job_id, host_target_root)
                        owner_ids = (
                            self._b.sandbox.data_owner_ids() if os.name == "posix" and os.geteuid() == 0 else None
                        )
                        pruned_count = self._b._prune_versions_locked(
                            {"id": job_id, "retentionPolicy": validated},
                            host_target_root,
                        )
                        if pruned_count > 0:
                            self._b._persist_versions_index_locked(job_id, host_target_root, owner_ids=owner_ids)
                except SecurityBoundaryError:
                    pass
            with self._b._lock:
                job = self._b._find_job_locked(job_id)
                prev_policy = copy.deepcopy(job.get("retentionPolicy"))
                prev_bytes = job.get("versionArchiveBytes", 0)
                prev_count = job.get("versionArchiveCount", 0)
                job["retentionPolicy"] = validated
                ver_bytes, ver_count = self._b._compute_versions_totals(self._b._versions.get(job_id) or {})
                job["versionArchiveBytes"] = ver_bytes
                job["versionArchiveCount"] = ver_count
                try:
                    self._b._persist_locked()
                except Exception:
                    job["retentionPolicy"] = prev_policy
                    job["versionArchiveBytes"] = prev_bytes
                    job["versionArchiveCount"] = prev_count
                    raise
                return {
                    "ok": True,
                    "job": self._b._public_job_view(job),
                    "prunedCount": pruned_count,
                }

"""Staging paths, bounded JSON/journal I/O, and manifest snapshot/delta persistence."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import stat
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hub.security import (
    SecurityBoundaryError,
    atomic_write_private_bytes,
    ensure_private_dir,
    read_private_json,
    read_regular_file_bytes,
)

from .constants import (
    PCBACKUP_STAGING_DIRNAME,
    SAFE_STATE_ID_RE,
    _pcb_log,
    _safe_int,
)

if TYPE_CHECKING:
    from .backend import PcBackupBackend


class ManifestStore:
    """Staging paths, bounded JSON/journal I/O, and manifest snapshot/delta persistence."""

    def __init__(self, backend: PcBackupBackend) -> None:
        self._b = backend

    def _pool_staging_root(self) -> Path:
        return self._b.sandbox.ensure_pool_staging_dir("pcbackup", mode=0o700)

    @staticmethod
    def _verify_existing_target_staging_root(host_target_root: Path) -> Path | None:
        staging_root = host_target_root / PCBACKUP_STAGING_DIRNAME
        try:
            lst = os.lstat(staging_root)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise SecurityBoundaryError("STAGING_DIR_UNACCESSIBLE", "无法访问备份目标暂存目录") from exc
        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
            raise SecurityBoundaryError("SYMLINK_ESCAPE_DENIED", "备份目标暂存路径不允许为符号链接或非常规目录")
        return staging_root

    @staticmethod
    def _ensure_target_staging_root(host_target_root: Path) -> Path:
        try:
            target_lst = os.lstat(host_target_root)
        except OSError as exc:
            raise SecurityBoundaryError("TARGET_DIR_UNAVAILABLE", "备份目标目录不可访问") from exc
        if stat.S_ISLNK(target_lst.st_mode) or not stat.S_ISDIR(target_lst.st_mode):
            raise SecurityBoundaryError("SYMLINK_ESCAPE_DENIED", "备份目标根目录不允许为符号链接或非常规目录")
        return ensure_private_dir(host_target_root / PCBACKUP_STAGING_DIRNAME, mode=0o700)

    def _target_session_staging_dir(
        self,
        host_target_root: Path,
        session_id: str,
        *,
        create: bool = True,
    ) -> Path | None:
        if not SAFE_STATE_ID_RE.fullmatch(session_id):
            raise SecurityBoundaryError("SESSION_NOT_FOUND", "同步会话标识格式非法", int(HTTPStatus.BAD_REQUEST))
        if create:
            root = self._b._ensure_target_staging_root(host_target_root)
            return ensure_private_dir(root / session_id, mode=0o700)
        root = self._b._verify_existing_target_staging_root(host_target_root)
        if root is None:
            return None
        cand = root / session_id
        try:
            lst = os.lstat(cand)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise SecurityBoundaryError("STAGING_DIR_UNACCESSIBLE", "无法访问会话暂存目录") from exc
        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
            raise SecurityBoundaryError("SYMLINK_ESCAPE_DENIED", "会话暂存目录不允许为符号链接或非常规目录")
        return cand

    def _locate_existing_session_staging_dir(
        self,
        host_target_root: Path | None,
        session_id: str,
    ) -> Path | None:
        if not SAFE_STATE_ID_RE.fullmatch(session_id):
            return None
        if host_target_root is not None:
            local_dir = self._b._target_session_staging_dir(host_target_root, session_id, create=False)
            if local_dir is not None:
                return local_dir
        try:
            pool_staging = self._b.sandbox.verify_existing_pool_staging_dir("pcbackup")
        except SecurityBoundaryError:
            pool_staging = None
        if pool_staging is not None:
            cand = pool_staging / session_id
            try:
                lst = os.lstat(cand)
            except OSError:
                return None
            if not stat.S_ISLNK(lst.st_mode) and stat.S_ISDIR(lst.st_mode):
                return cand
        return None

    def _resolve_session_target_logical_locked(
        self,
        session_id: str,
        explicit_target: str | None = None,
    ) -> str | None:
        if isinstance(explicit_target, str) and explicit_target.strip():
            return explicit_target.strip()
        sess = self._b._sessions.get(session_id)
        if isinstance(sess, dict):
            nas_tp = sess.get("nasTargetPath")
            if isinstance(nas_tp, str) and nas_tp.strip():
                return nas_tp.strip()
            jid = sess.get("jobId")
            if isinstance(jid, str):
                for j in self._b._state.get("jobs") or []:
                    if j.get("id") == jid and isinstance(j.get("nasTargetPath"), str):
                        return str(j["nasTargetPath"])
        pending_targets = self._b._state.get("pendingStagingTargets")
        if isinstance(pending_targets, dict):
            mapped = pending_targets.get(session_id)
            if isinstance(mapped, str) and mapped.strip():
                return mapped.strip()
        return None

    @staticmethod
    def _write_bounded_json(cls, path: Path, payload: Any) -> None:
        encoded = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        if len(encoded) > cls.MAX_STATE_JSON_BYTES:
            raise SecurityBoundaryError(
                "MANIFEST_TOO_LARGE",
                "备份元数据序列化体积超出安全持久化上限",
                int(HTTPStatus.BAD_REQUEST),
            )
        atomic_write_private_bytes(path, encoded, mode=0o600)

    @staticmethod
    def _read_bounded_json(cls, path: Path, default: Any = None) -> Any:
        return read_private_json(path, default=default, max_bytes=cls.MAX_STATE_JSON_BYTES)

    @staticmethod
    def _write_commit_journal_json(cls, path: Path, payload: Any) -> None:
        encoded = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        if len(encoded) > cls.MAX_COMMIT_JOURNAL_BYTES:
            raise SecurityBoundaryError(
                "MANIFEST_TOO_LARGE",
                "备份提交日志序列化体积超出安全持久化上限",
                int(HTTPStatus.BAD_REQUEST),
            )
        atomic_write_private_bytes(path, encoded, mode=0o600)

    @staticmethod
    def _read_commit_journal_json(cls, path: Path, default: Any = None) -> Any:
        return read_private_json(path, default=default, max_bytes=cls.MAX_COMMIT_JOURNAL_BYTES)

    @staticmethod
    def _extract_session_commit_doc(cls, sess: dict[str, Any]) -> dict[str, Any]:
        raw_excluded = sess.get("excludedRelPaths")
        return {
            "commitStarted": bool(sess.get("commitStarted", False)),
            "commitGeneration": _safe_int(sess.get("commitGeneration"), None),
            "excludedRelPaths": (
                [p for p in raw_excluded if isinstance(p, str)] if isinstance(raw_excluded, list) else []
            ),
            "deletePlan": dict(sess.get("deletePlan")) if isinstance(sess.get("deletePlan"), dict) else {},
            "dirDeletePlan": dict(sess.get("dirDeletePlan")) if isinstance(sess.get("dirDeletePlan"), dict) else {},
            "archivedDeletes": (
                dict(sess.get("archivedDeletes")) if isinstance(sess.get("archivedDeletes"), dict) else {}
            ),
            "archivedDirDeletes": (
                dict(sess.get("archivedDirDeletes"))
                if isinstance(sess.get("archivedDirDeletes"), dict)
                else {}
            ),
            "archivedVersions": (
                dict(sess.get("archivedVersions"))
                if isinstance(sess.get("archivedVersions"), dict)
                else {}
            ),
            "publishedFiles": (
                dict(sess.get("publishedFiles")) if isinstance(sess.get("publishedFiles"), dict) else {}
            ),
            "zeroPublishIntents": (
                dict(sess.get("zeroPublishIntents")) if isinstance(sess.get("zeroPublishIntents"), dict) else {}
            ),
        }

    def _manifest_file(self, job_id: str) -> Path:
        if not SAFE_STATE_ID_RE.fullmatch(job_id):
            raise SecurityBoundaryError("JOB_NOT_FOUND", "备份任务标识格式非法", int(HTTPStatus.BAD_REQUEST))
        return self._b.manifests_dir / f"{job_id}.json"

    def _manifest_delta_file(self, job_id: str) -> Path:
        if not SAFE_STATE_ID_RE.fullmatch(job_id):
            raise SecurityBoundaryError("JOB_NOT_FOUND", "备份任务标识格式非法", int(HTTPStatus.BAD_REQUEST))
        return self._b.manifests_dir / f"{job_id}-delta.jsonl"

    @staticmethod
    def _append_manifest_delta_bytes(cls, path: Path, payload: bytes, confirmed_size: int) -> int:
        ensure_private_dir(path.parent, mode=0o700)
        try:
            existing = os.lstat(path)
            if stat.S_ISLNK(existing.st_mode) or stat.S_ISDIR(existing.st_mode):
                raise SecurityBoundaryError(
                    "UNSAFE_TARGET_FILE",
                    "拒绝覆盖符号链接或目录目标",
                )
        except FileNotFoundError:
            pass
        if confirmed_size + len(payload) > cls.MAX_STATE_JSON_BYTES:
            raise SecurityBoundaryError(
                "MANIFEST_TOO_LARGE",
                "备份元数据增量日志体积超出安全持久化上限",
                int(HTTPStatus.BAD_REQUEST),
            )
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_APPEND
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        if hasattr(os, "O_BINARY"):
            flags |= getattr(os, "O_BINARY")
        fd = os.open(path, flags, 0o600)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise SecurityBoundaryError(
                    "UNSAFE_TARGET_FILE",
                    "拒绝写入非常规增量日志文件",
                )
            if st.st_size < confirmed_size:
                raise SecurityBoundaryError(
                    "CORRUPTED_STATE_JSON", "增量日志缺少已确认的记录", int(HTTPStatus.INTERNAL_SERVER_ERROR)
                )
            if st.st_size > confirmed_size:
                # An earlier write/fsync failed. Never append after its unconfirmed suffix.
                os.ftruncate(fd, confirmed_size)
            if os.name != "nt" and hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            written = 0
            while written < len(payload):
                n = os.write(fd, payload[written:])
                if n <= 0:
                    raise OSError("short write while appending manifest delta")
                written += n
            os.fsync(fd)
            final_size = int(os.fstat(fd).st_size)
        finally:
            os.close(fd)
        if os.name == "nt":
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        return final_size

    def _unlink_manifest_delta_locked(self, job_id: str) -> None:
        if SAFE_STATE_ID_RE.fullmatch(job_id):
            delta_path = self._b._manifest_delta_file(job_id)
            if delta_path.is_file() and not delta_path.is_symlink():
                delta_path.unlink(missing_ok=True)
        self._b._manifest_delta_bytes.pop(job_id, None)
        self._b._manifest_delta_entries.pop(job_id, None)

    def _write_manifest_snapshot_locked(
        self, job_id: str, manifest: dict[str, dict[str, Any]]
    ) -> None:
        self._b._write_bounded_json(self._b._manifest_file(job_id), manifest)
        self._b._manifest_base_hash.pop(job_id, None)
        self._b._manifest_encoded_meta.pop(job_id, None)
        self._b._unlink_manifest_delta_locked(job_id)

    def _compact_manifest_locked(self, job_id: str) -> bool:
        delta_path = self._b._manifest_delta_file(job_id)
        has_delta = (
            self._b._manifest_delta_bytes.get(job_id, 0) > 0
            or self._b._manifest_delta_entries.get(job_id, 0) > 0
            or delta_path.exists()
            or delta_path.is_symlink()
        )
        if not has_delta:
            return False
        manifest = self._b._manifests.get(job_id)
        if not isinstance(manifest, dict):
            manifest = {}
            self._b._manifests[job_id] = manifest
        self._b._write_manifest_snapshot_locked(job_id, manifest)
        return True

    def _read_manifest_snapshot_with_hash(
        self, job_id: str
    ) -> tuple[dict[str, dict[str, Any]], str | None]:
        path = self._b._manifest_file(job_id)
        if not path.exists() and not path.is_symlink():
            return {}, None
        raw = read_regular_file_bytes(path, max_bytes=self._b.MAX_STATE_JSON_BYTES)
        try:
            loaded = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SecurityBoundaryError(
                "CORRUPTED_STATE_JSON",
                "敏感状态配置文件内容损坏或编码无效，系统已拒绝静默降级或覆盖",
                int(HTTPStatus.INTERNAL_SERVER_ERROR),
            ) from exc
        base_sha = hashlib.sha256(raw).hexdigest()
        return (loaded if isinstance(loaded, dict) else {}), base_sha

    def _manifest_base_hash_locked(self, job_id: str) -> str | None:
        if job_id in self._b._manifest_base_hash:
            return self._b._manifest_base_hash[job_id]
        manifest_path = self._b._manifest_file(job_id)
        if not manifest_path.exists() and not manifest_path.is_symlink():
            self._b._manifest_base_hash[job_id] = None
            return None
        raw = read_regular_file_bytes(manifest_path, max_bytes=self._b.MAX_STATE_JSON_BYTES)
        digest = hashlib.sha256(raw).hexdigest()
        self._b._manifest_base_hash[job_id] = digest
        return digest

    @staticmethod
    def _manifest_entry_encoded_bytes(rel: str, entry: dict[str, Any]) -> int:
        return (
            len(json.dumps(rel, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            + 1
            + len(json.dumps(entry, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        )

    def _current_manifest_encoded_meta_locked(
        self, job_id: str, committed_prev: dict[str, dict[str, Any]]
    ) -> tuple[int, int]:
        count = len(committed_prev)
        cached = self._b._manifest_encoded_meta.get(job_id)
        if cached is not None and cached[0] == count:
            return cached
        if count == 0:
            meta = (0, 3)
        else:
            encoded_len = len(
                (json.dumps(committed_prev, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
            )
            meta = (count, encoded_len)
        self._b._manifest_encoded_meta[job_id] = meta
        return meta

    def _project_manifest_encoded_meta_locked(
        self,
        job_id: str,
        committed_prev: dict[str, dict[str, Any]],
        delta_set: dict[str, dict[str, Any]],
        delta_remove: list[str],
    ) -> tuple[int, int]:
        cur_count, cur_bytes = self._b._current_manifest_encoded_meta_locked(job_id, committed_prev)
        new_count = cur_count
        byte_delta = 0
        removed_seen: set[str] = set()
        for rem in delta_remove:
            if rem in removed_seen or rem in delta_set:
                continue
            removed_seen.add(rem)
            old_entry = committed_prev.get(rem)
            if old_entry is not None:
                byte_delta -= self._b._manifest_entry_encoded_bytes(rem, old_entry)
                new_count -= 1
        for rel, new_entry in delta_set.items():
            old_entry = committed_prev.get(rel)
            if old_entry is not None:
                byte_delta += (
                    self._b._manifest_entry_encoded_bytes(rel, new_entry)
                    - self._b._manifest_entry_encoded_bytes(rel, old_entry)
                )
            else:
                byte_delta += self._b._manifest_entry_encoded_bytes(rel, new_entry)
                new_count += 1
        old_commas = max(0, cur_count - 1)
        new_commas = max(0, new_count - 1)
        projected_bytes = cur_bytes + byte_delta + (new_commas - old_commas)
        return new_count, projected_bytes

    def _replay_manifest_delta(
        self,
        job_id: str,
        manifest: dict[str, dict[str, Any]],
        *,
        cur_base_sha: str | None = None,
    ) -> tuple[int, int]:
        delta_path = self._b._manifest_delta_file(job_id)
        if not delta_path.exists() and not delta_path.is_symlink():
            return 0, 0
        raw = read_regular_file_bytes(delta_path, max_bytes=self._b.MAX_STATE_JSON_BYTES)
        if not raw:
            delta_path.unlink(missing_ok=True)
            return 0, 0
        missing_trailing_newline = not raw.endswith(b"\n")
        lines = raw.splitlines()
        while lines and not lines[-1].strip():
            lines.pop()
        applied_entries = 0
        valid_records = 0
        obsolete_records = 0
        truncated_tail = False
        for idx, raw_line in enumerate(lines):
            if not raw_line.strip():
                continue
            is_last = idx == len(lines) - 1
            try:
                rec = json.loads(raw_line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                if is_last:
                    truncated_tail = True
                    _pcb_log(logging.WARNING, "pcbackup_delta_truncated_tail", job_id=job_id)
                    break
                raise SecurityBoundaryError(
                    "CORRUPTED_STATE_JSON",
                    "备份增量日志文件损坏，系统已拒绝静默降级或覆盖",
                    int(HTTPStatus.INTERNAL_SERVER_ERROR),
                ) from exc
            if not isinstance(rec, dict):
                if is_last:
                    truncated_tail = True
                    _pcb_log(logging.WARNING, "pcbackup_delta_truncated_tail", job_id=job_id)
                    break
                raise SecurityBoundaryError(
                    "CORRUPTED_STATE_JSON",
                    "备份增量日志记录格式损坏，系统已拒绝静默降级或覆盖",
                    int(HTTPStatus.INTERNAL_SERVER_ERROR),
                )
            has_base_sha = "baseSha256" in rec
            rec_base_sha = rec.get("baseSha256")
            if (
                has_base_sha
                and cur_base_sha is not None
                and (rec_base_sha is None or isinstance(rec_base_sha, str))
                and rec_base_sha != cur_base_sha
            ):
                obsolete_records += 1
                continue
            valid_records += 1
            raw_remove = rec.get("remove")
            if isinstance(raw_remove, list):
                for rel in raw_remove:
                    if isinstance(rel, str):
                        manifest.pop(rel, None)
                        applied_entries += 1
            raw_set = rec.get("set")
            if isinstance(raw_set, dict):
                for rel, entry in raw_set.items():
                    if isinstance(rel, str) and isinstance(entry, dict):
                        manifest[rel] = entry
                        applied_entries += 1
        if obsolete_records > 0 and valid_records == 0:
            self._b._unlink_manifest_delta_locked(job_id)
            return 0, 0
        if truncated_tail or missing_trailing_newline:
            if missing_trailing_newline and not truncated_tail:
                _pcb_log(logging.WARNING, "pcbackup_delta_missing_newline", job_id=job_id)
            self._b._write_manifest_snapshot_locked(job_id, manifest)
            return 0, 0
        return applied_entries, len(raw)

    def _tombstones_file(self, job_id: str) -> Path:
        if not SAFE_STATE_ID_RE.fullmatch(job_id):
            raise SecurityBoundaryError("JOB_NOT_FOUND", "备份任务标识格式非法", int(HTTPStatus.BAD_REQUEST))
        return self._b.manifests_dir / f"{job_id}-tombstones.json"

    def _versions_file(self, job_id: str) -> Path:
        if not SAFE_STATE_ID_RE.fullmatch(job_id):
            raise SecurityBoundaryError("JOB_NOT_FOUND", "备份任务标识格式非法", int(HTTPStatus.BAD_REQUEST))
        return self._b.manifests_dir / f"{job_id}-versions.json"

    def _restore_intent_file(self, job_id: str) -> Path:
        if not SAFE_STATE_ID_RE.fullmatch(job_id):
            raise SecurityBoundaryError("JOB_NOT_FOUND", "备份任务标识格式非法", int(HTTPStatus.BAD_REQUEST))
        return self._b.manifests_dir / f"{job_id}-restore.json"

    def _session_plan_file(self, session_id: str) -> Path:
        if not SAFE_STATE_ID_RE.fullmatch(session_id):
            raise SecurityBoundaryError("SESSION_NOT_FOUND", "同步会话标识格式非法", int(HTTPStatus.BAD_REQUEST))
        return self._b.sessions_dir / f"{session_id}-plan.json"

    def _session_offsets_file(self, session_id: str) -> Path:
        if not SAFE_STATE_ID_RE.fullmatch(session_id):
            raise SecurityBoundaryError("SESSION_NOT_FOUND", "同步会话标识格式非法", int(HTTPStatus.BAD_REQUEST))
        return self._b.sessions_dir / f"{session_id}-offsets.json"

    def _session_commit_file(self, session_id: str) -> Path:
        if not SAFE_STATE_ID_RE.fullmatch(session_id):
            raise SecurityBoundaryError("SESSION_NOT_FOUND", "同步会话标识格式非法", int(HTTPStatus.BAD_REQUEST))
        return self._b.sessions_dir / f"{session_id}-commit.json"

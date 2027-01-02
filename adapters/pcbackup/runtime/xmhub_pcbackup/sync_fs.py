"""No-symlink path verification, foreign conflict detection, tombstoning, and streaming atomic replace."""

from __future__ import annotations

import errno
import hashlib
import os
import secrets
import stat
from http import HTTPStatus
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from hub.security import SecurityBoundaryError

from .constants import (
    PCBACKUP_STAGING_DIRNAME,
    PCBACKUP_VERSIONS_DIRNAME,
    validate_backup_rel_path,
)

if TYPE_CHECKING:
    from .backend import PcBackupBackend


class SyncFilesystem:
    """No-symlink path verification, foreign conflict detection, tombstoning, and streaming atomic replace."""

    def __init__(self, backend: PcBackupBackend) -> None:
        self._b = backend

    @staticmethod
    def _preflight_verify_no_symlinks(root_dir: Path, rel_posix: str) -> None:
        parts = PurePosixPath(rel_posix).parts
        curr = root_dir
        for idx, seg in enumerate(parts):
            curr = curr / seg
            try:
                lst = os.lstat(curr)
            except (FileNotFoundError, NotADirectoryError):
                return
            if stat.S_ISLNK(lst.st_mode):
                raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "备份目标路径不允许包含符号链接")
            if idx < len(parts) - 1 and not stat.S_ISDIR(lst.st_mode):
                return
            if idx == len(parts) - 1 and stat.S_ISDIR(lst.st_mode):
                for walk_root, dirnames, filenames in os.walk(curr, followlinks=False):
                    wpath = Path(walk_root)
                    if wpath == root_dir:
                        for hidden_dir in (PCBACKUP_STAGING_DIRNAME, PCBACKUP_VERSIONS_DIRNAME):
                            if hidden_dir in dirnames:
                                dirnames.remove(hidden_dir)
                    for name in (*dirnames, *filenames):
                        entry_st = os.lstat(wpath / name)
                        if stat.S_ISLNK(entry_st.st_mode):
                            raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "待转换目录内包含符号链接，拒绝操作")

    @staticmethod
    def _locate_existing_regular_file_no_symlink(root_dir: Path, rel_posix: str) -> Path | None:
        if not rel_posix or rel_posix.startswith("/"):
            return None
        parts = PurePosixPath(rel_posix).parts
        if not parts or any(seg in ("", ".", "..", "/") or "/" in seg or "\\" in seg for seg in parts):
            return None
        curr = root_dir
        for seg in parts[:-1]:
            curr = curr / seg
            try:
                lst = os.lstat(curr)
            except OSError:
                return None
            if stat.S_ISLNK(lst.st_mode):
                raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "备份目标子目录不允许包含符号链接")
            if not stat.S_ISDIR(lst.st_mode):
                return None
        leaf = curr / parts[-1]
        try:
            leaf_st = os.lstat(leaf)
        except OSError:
            return None
        if stat.S_ISLNK(leaf_st.st_mode):
            raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "拒绝操作符号链接目标")
        if stat.S_ISREG(leaf_st.st_mode):
            return leaf
        return None

    @staticmethod
    def _locate_existing_dir_no_symlink(root_dir: Path, rel_posix: str) -> Path | None:
        if not rel_posix or rel_posix.startswith("/"):
            return None
        parts = PurePosixPath(rel_posix).parts
        if not parts or any(seg in ("", ".", "..", "/") or "/" in seg or "\\" in seg for seg in parts):
            return None
        curr = root_dir
        for seg in parts[:-1]:
            curr = curr / seg
            try:
                lst = os.lstat(curr)
            except OSError:
                return None
            if stat.S_ISLNK(lst.st_mode):
                raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "备份目标子目录不允许包含符号链接")
            if not stat.S_ISDIR(lst.st_mode):
                return None
        leaf = curr / parts[-1]
        try:
            leaf_st = os.lstat(leaf)
        except OSError:
            return None
        if stat.S_ISLNK(leaf_st.st_mode):
            raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "拒绝操作符号链接目标")
        if stat.S_ISDIR(leaf_st.st_mode):
            return leaf
        return None

    @staticmethod
    def _ensure_no_foreign_path_type_conflict(
        cls,
        root_dir: Path,
        *,
        upload_paths: list[str],
        deleted_set: set[str],
        committed_manifest: dict[str, dict[str, Any]],
        file_tombstones: dict[str, dict[str, Any]],
        dir_tombstones: dict[str, list[int]],
    ) -> None:
        if not upload_paths:
            return
        owned_tombstone_files: dict[str, list[int]] | None = None
        tracked_dirs: set[str] | None = None

        for rel in upload_paths:
            parts = PurePosixPath(rel).parts
            curr = root_dir
            ancestor_will_be_archived = False
            for idx, seg in enumerate(parts[:-1]):
                anc_rel = "/".join(parts[: idx + 1])
                curr = curr / seg
                try:
                    lst = os.lstat(curr)
                except OSError:
                    ancestor_will_be_archived = True
                    break
                if stat.S_ISLNK(lst.st_mode):
                    raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "备份目标子目录不允许包含符号链接")
                if not stat.S_ISDIR(lst.st_mode):
                    if anc_rel not in deleted_set:
                        raise SecurityBoundaryError(
                            "PATH_TYPE_CONFLICT",
                            f"备份目标父路径 {anc_rel} 已被非本任务同名文件占用，拒绝覆盖",
                            int(HTTPStatus.CONFLICT),
                        )
                    ancestor_will_be_archived = True
                    break
            if ancestor_will_be_archived:
                continue

            leaf = curr / parts[-1]
            try:
                leaf_st = os.lstat(leaf)
            except OSError:
                continue
            if stat.S_ISLNK(leaf_st.st_mode):
                raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "拒绝覆盖符号链接")
            if not stat.S_ISDIR(leaf_st.st_mode):
                if rel not in committed_manifest:
                    raise SecurityBoundaryError(
                        "PATH_TYPE_CONFLICT",
                        f"备份目标路径 {rel} 已被非本任务既有文件占用，拒绝覆盖",
                        int(HTTPStatus.CONFLICT),
                    )
                continue
            if tracked_dirs is None:
                owned_tombstone_files = {
                    str(entry["path"]): list(entry["stat"])
                    for entry in file_tombstones.values()
                    if isinstance(entry, dict)
                    and isinstance(entry.get("path"), str)
                    and isinstance(entry.get("stat"), list)
                }
                tracked_dirs = set()
                for source_keys in (committed_manifest, owned_tombstone_files, dir_tombstones):
                    for prev_rel in source_keys:
                        prev_parts = PurePosixPath(prev_rel).parts
                        for depth in range(1, len(prev_parts)):
                            tracked_dirs.add("/".join(prev_parts[:depth]))
            assert owned_tombstone_files is not None
            if rel not in tracked_dirs:
                raise SecurityBoundaryError(
                    "PATH_TYPE_CONFLICT",
                    f"备份目标路径 {rel} 已被非本任务既有目录占用，拒绝搬移独立目录",
                    int(HTTPStatus.CONFLICT),
                )
            for walk_root, dirnames, filenames in os.walk(leaf, followlinks=False):
                wpath = Path(walk_root)
                pruned_dirs: list[str] = []
                for dname in dirnames:
                    if wpath == root_dir and dname in (PCBACKUP_STAGING_DIRNAME, PCBACKUP_VERSIONS_DIRNAME):
                        continue
                    d_full = wpath / dname
                    d_st = os.lstat(d_full)
                    if stat.S_ISLNK(d_st.st_mode):
                        raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "待转换目录内包含符号链接，拒绝操作")
                    d_rel = d_full.relative_to(root_dir).as_posix()
                    if d_rel in dir_tombstones and cls._lstat_matches_dir_tombstone(d_full, dir_tombstones[d_rel]):
                        continue
                    if d_rel not in tracked_dirs:
                        raise SecurityBoundaryError(
                            "PATH_TYPE_CONFLICT",
                            f"备份目标目录 {rel} 内包含非本任务子目录 ({d_rel})，拒绝搬移",
                            int(HTTPStatus.CONFLICT),
                        )
                    pruned_dirs.append(dname)
                dirnames[:] = pruned_dirs
                for fname in filenames:
                    f_full = wpath / fname
                    f_st = os.lstat(f_full)
                    if stat.S_ISLNK(f_st.st_mode):
                        raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "待转换目录内包含符号链接，拒绝操作")
                    f_rel = f_full.relative_to(root_dir).as_posix()
                    if f_rel in committed_manifest:
                        continue
                    if f_rel in owned_tombstone_files and cls._lstat_matches_file_tombstone(
                        f_full, owned_tombstone_files[f_rel]
                    ):
                        continue
                    raise SecurityBoundaryError(
                        "PATH_TYPE_CONFLICT",
                        f"备份目标目录 {rel} 内存在非本任务独立文件 ({f_rel})，拒绝搬移",
                        int(HTTPStatus.CONFLICT),
                    )

    @staticmethod
    def _bounded_tombstone_name(base_name: str, suffix: str) -> str:
        candidate = f"{base_name}{suffix}"
        if len(candidate.encode("utf-8")) <= 255:
            return candidate
        digest = hashlib.sha256(base_name.encode("utf-8")).hexdigest()[:8]
        tagged_suffix = f".{digest}{suffix}"
        max_prefix = max(1, 255 - len(tagged_suffix.encode("utf-8")))
        prefix = base_name.encode("utf-8")[:max_prefix].decode("utf-8", errors="ignore")
        return f"{prefix}{tagged_suffix}"

    @staticmethod
    def _plan_dir_tombstone(
        cls,
        root_dir: Path,
        rel_posix: str,
        generation: int,
    ) -> dict[str, Any] | None:
        leaf = cls._locate_existing_dir_no_symlink(root_dir, rel_posix)
        if leaf is None:
            return None
        cls._preflight_verify_no_symlinks(root_dir, rel_posix)
        try:
            leaf_st = os.lstat(leaf)
        except OSError:
            return None
        if stat.S_ISLNK(leaf_st.st_mode) or not stat.S_ISDIR(leaf_st.st_mode):
            return None
        dir_tombstone = leaf.with_name(cls._bounded_tombstone_name(leaf.name, ".dir.del"))
        if dir_tombstone.exists() or dir_tombstone.is_symlink():
            dir_tombstone = leaf.with_name(
                cls._bounded_tombstone_name(leaf.name, f".dir.{generation}.{secrets.token_hex(3)}.del")
            )
            while dir_tombstone.exists() or dir_tombstone.is_symlink():
                dir_tombstone = leaf.with_name(
                    cls._bounded_tombstone_name(leaf.name, f".dir.{generation}.{secrets.token_hex(3)}.del")
                )
        return {
            "sourceStat": [int(leaf_st.st_mtime_ns), int(leaf_st.st_ino)],
            "targetRel": dir_tombstone.relative_to(root_dir).as_posix(),
        }

    @staticmethod
    def _tombstone_directory_for_file_transition(
        cls,
        root_dir: Path,
        rel_posix: str,
        generation: int,
        *,
        preferred_target_rel: str | None = None,
        before_rename: Callable[[str, list[int]], None] | None = None,
    ) -> tuple[str, list[int]] | None:
        parts = PurePosixPath(rel_posix).parts
        curr = root_dir
        for seg in parts[:-1]:
            curr = curr / seg
            try:
                lst = os.lstat(curr)
            except OSError:
                return None
            if stat.S_ISLNK(lst.st_mode):
                raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "备份目标子目录不允许包含符号链接")
            if not stat.S_ISDIR(lst.st_mode):
                return None
        leaf = curr / parts[-1]
        try:
            leaf_st = os.lstat(leaf)
        except OSError:
            return None
        if stat.S_ISLNK(leaf_st.st_mode):
            raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "拒绝覆盖符号链接")
        if not stat.S_ISDIR(leaf_st.st_mode):
            return None
        cls._preflight_verify_no_symlinks(root_dir, rel_posix)
        dir_tombstone: Path | None = None
        if preferred_target_rel:
            preferred_cand = cls._verify_safe_subpath(root_dir, preferred_target_rel)
            if not preferred_cand.exists() and not preferred_cand.is_symlink():
                dir_tombstone = preferred_cand
        if dir_tombstone is None:
            dir_tombstone = leaf.with_name(cls._bounded_tombstone_name(leaf.name, ".dir.del"))
            if dir_tombstone.exists() or dir_tombstone.is_symlink():
                dir_tombstone = leaf.with_name(
                    cls._bounded_tombstone_name(leaf.name, f".dir.{generation}.{secrets.token_hex(3)}.del")
                )
                while dir_tombstone.exists() or dir_tombstone.is_symlink():
                    dir_tombstone = leaf.with_name(
                        cls._bounded_tombstone_name(leaf.name, f".dir.{generation}.{secrets.token_hex(3)}.del")
                    )
        resolved_tomb_rel = dir_tombstone.relative_to(root_dir).as_posix()
        if before_rename is not None and resolved_tomb_rel != preferred_target_rel:
            before_rename(resolved_tomb_rel, [int(leaf_st.st_mtime_ns), int(leaf_st.st_ino)])
        os.rename(leaf, dir_tombstone)
        dir_st = os.lstat(dir_tombstone)
        return (
            dir_tombstone.relative_to(root_dir).as_posix(),
            [int(dir_st.st_mtime_ns), int(dir_st.st_ino)],
        )

    @staticmethod
    def _verify_safe_subpath(root_dir: Path, rel_posix: str, owner_ids=None) -> Path:
        parts = PurePosixPath(rel_posix).parts
        curr = root_dir
        for seg in parts[:-1]:
            curr = curr / seg
            if curr.exists() or curr.is_symlink():
                lst = os.lstat(curr)
                if stat.S_ISLNK(lst.st_mode):
                    raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "备份目标子目录不允许包含符号链接")
                if not stat.S_ISDIR(lst.st_mode):
                    raise SecurityBoundaryError(
                        "PATH_TYPE_CONFLICT",
                        "备份目标父路径已被同名非目录文件占用",
                        int(HTTPStatus.CONFLICT),
                    )
            else:
                created_here = False
                try:
                    curr.mkdir(mode=0o755)
                    created_here = True
                except FileExistsError:
                    pass
                lst_created = os.lstat(curr)
                if stat.S_ISLNK(lst_created.st_mode) or not stat.S_ISDIR(lst_created.st_mode):
                    raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "备份目标子目录不允许包含符号链接")
                if created_here:
                    if owner_ids is not None:
                        fd = os.open(curr, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
                        try:
                            os.fchown(fd, *owner_ids)
                        finally:
                            os.close(fd)
                    try:
                        os.chmod(curr, 0o755)
                    except OSError:
                        pass
        leaf = curr / parts[-1]
        if leaf.exists() or leaf.is_symlink():
            lst_leaf = os.lstat(leaf)
            if stat.S_ISLNK(lst_leaf.st_mode):
                raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "拒绝覆盖符号链接")
            if stat.S_ISDIR(lst_leaf.st_mode):
                raise SecurityBoundaryError(
                    "PATH_TYPE_CONFLICT",
                    "备份目标路径已被同名目录占用",
                    int(HTTPStatus.CONFLICT),
                )
        resolved_parent = curr.resolve()
        try:
            resolved_parent.relative_to(root_dir.resolve())
        except ValueError as exc:
            raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "备份目标子目录解析越界或包含符号链接") from exc
        return leaf

    @staticmethod
    def _stream_verify_part_file(cls, part_file: Path, expected_size: int) -> str:
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        if hasattr(os, "O_BINARY"):
            flags |= getattr(os, "O_BINARY")
        if part_file.is_symlink() or not part_file.exists():
            raise SecurityBoundaryError(
                "INCOMPLETE_UPLOAD",
                "分片暂存文件缺失或存在非法符号链接",
                int(HTTPStatus.CONFLICT),
            )
        try:
            fd = os.open(part_file, flags)
        except OSError as exc:
            if exc.errno == getattr(errno, "ELOOP", -1):
                raise SecurityBoundaryError(
                    "SYMLINK_TARGET_DENIED",
                    "分片暂存文件不允许为符号链接",
                ) from exc
            raise
        try:
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode):
                raise SecurityBoundaryError("NON_REGULAR_STAGING_FILE", "分片暂存目标不是常规文件")
            if int(fst.st_size) != expected_size:
                raise SecurityBoundaryError(
                    "INCOMPLETE_UPLOAD",
                    f"分片暂存文件大小 ({fst.st_size} B) 与预期 ({expected_size} B) 不一致",
                    int(HTTPStatus.CONFLICT),
                )
            hasher = hashlib.sha256()
            remaining = expected_size
            while remaining > 0:
                chunk = os.read(fd, min(cls.STREAM_BUFFER_BYTES, remaining))
                if not chunk:
                    raise SecurityBoundaryError(
                        "INCOMPLETE_UPLOAD",
                        "分片暂存文件读取提前结束",
                        int(HTTPStatus.CONFLICT),
                    )
                hasher.update(chunk)
                remaining -= len(chunk)
            return hasher.hexdigest()
        finally:
            os.close(fd)

    @staticmethod
    def _stream_atomic_replace(
        cls,
        part_file: Path | None,
        dest_file: Path,
        expected_size: int,
        expected_sha256: str,
        *, owner_ids=None, before_publish=None, unlink_part: bool = True,
    ) -> None:
        tmp_dest = dest_file.parent / f".pcbackup.{secrets.token_hex(12)}.tmp"
        wflags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        rflags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        if hasattr(os, "O_BINARY"):
            wflags |= getattr(os, "O_BINARY")
            rflags |= getattr(os, "O_BINARY")

        try:
            wfd = os.open(tmp_dest, wflags, 0o644)
        except OSError as exc:
            if exc.errno == getattr(errno, "ELOOP", -1):
                raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "暂存目标不允许为符号链接") from exc
            raise
        try:
            hasher = hashlib.sha256()
            copied = 0
            if part_file is not None and expected_size > 0:
                if part_file.is_symlink():
                    raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "分片暂存目标不允许为符号链接")
                try:
                    rfd = os.open(part_file, rflags)
                except OSError as exc:
                    if exc.errno == getattr(errno, "ELOOP", -1):
                        raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "分片暂存目标不允许为符号链接") from exc
                    raise
                try:
                    fst = os.fstat(rfd)
                    if not stat.S_ISREG(fst.st_mode):
                        raise SecurityBoundaryError("NON_REGULAR_STAGING_FILE", "分片暂存目标不是常规文件")
                    while True:
                        buf = os.read(rfd, cls.STREAM_BUFFER_BYTES)
                        if not buf:
                            break
                        hasher.update(buf)
                        view = memoryview(buf)
                        written = 0
                        while written < len(view):
                            n = os.write(wfd, view[written:])
                            if n <= 0:
                                raise OSError("short stream write")
                            written += n
                        copied += len(buf)
                finally:
                    os.close(rfd)
            if copied != expected_size or hasher.hexdigest() != expected_sha256:
                raise SecurityBoundaryError(
                    "CHECKSUM_MISMATCH",
                    "落盘阶段流式完整性复核未通过",
                    int(HTTPStatus.BAD_REQUEST),
                )
            os.fsync(wfd)
            if owner_ids is not None:
                os.fchown(wfd, *owner_ids)
            if os.name != "nt" and hasattr(os, "fchmod"):
                os.fchmod(wfd, 0o644)
            if before_publish is not None:
                before_publish(os.fstat(wfd))
        except Exception:
            try:
                os.close(wfd)
            except OSError:
                pass
            tmp_dest.unlink(missing_ok=True)
            raise
        os.close(wfd)
        try:
            if os.name == "nt":
                try:
                    os.chmod(tmp_dest, 0o644)
                except OSError:
                    pass
            if dest_file.is_symlink():
                raise SecurityBoundaryError("SYMLINK_TARGET_DENIED", "拒绝覆盖符号链接")
            os.replace(tmp_dest, dest_file)
        except Exception:
            tmp_dest.unlink(missing_ok=True)
            raise
        if part_file is not None and unlink_part:
            try:
                part_file.unlink(missing_ok=True)
            except OSError:
                pass

    @staticmethod
    def _normalize_exclude_rel_paths(exclude_rel_paths: list[str] | None) -> tuple[bool, list[str]]:
        if exclude_rel_paths is None:
            return False, []
        if not isinstance(exclude_rel_paths, list) or len(exclude_rel_paths) > 1000:
            raise SecurityBoundaryError(
                "INVALID_EXCLUDE_PATHS",
                "excludeRelPaths 必须是不超过 1000 项的相对路径数组",
                int(HTTPStatus.BAD_REQUEST),
            )
        seen: set[str] = set()
        total_utf8_bytes = 0
        for raw in exclude_rel_paths:
            if not isinstance(raw, str):
                raise SecurityBoundaryError(
                    "INVALID_EXCLUDE_PATHS",
                    "excludeRelPaths 中的每一项都必须是字符串相对路径",
                    int(HTTPStatus.BAD_REQUEST),
                )
            rel = validate_backup_rel_path(raw)
            total_utf8_bytes += len(rel.encode("utf-8"))
            if total_utf8_bytes > 48 * 1024:
                raise SecurityBoundaryError(
                    "INVALID_EXCLUDE_PATHS",
                    "excludeRelPaths 路径总字节数超出限制",
                    int(HTTPStatus.BAD_REQUEST),
                )
            seen.add(rel)
        return True, sorted(seen)

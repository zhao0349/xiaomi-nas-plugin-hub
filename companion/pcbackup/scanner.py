"""Streaming, containment-checked local directory scanner with SQLite hash caching."""

from __future__ import annotations

import fnmatch
import hashlib
import os
import stat
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from collections.abc import Callable, Sequence

from .cache_db import CacheDB
from .config import AuthorizedSource
from .paths import (
    OS_PROTECTED_DIR_NAMES,
    LocalPathSecurityError,
    canonicalize_directory,
    is_cloud_placeholder_or_offline,
    is_reparse_or_symlink,
    safe_open_regular_file,
)

if os.name == "nt":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class _FileBasicInfo(ctypes.Structure):
        _fields_ = [(name, ctypes.c_int64) for name in
                    ("CreationTime", "LastAccessTime", "LastWriteTime", "ChangeTime")] + [
                        ("FileAttributes", wintypes.DWORD)]

    _get_file_info = ctypes.WinDLL("kernel32").GetFileInformationByHandleEx
    _get_file_info.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
    _get_file_info.restype = wintypes.BOOL


def _file_identity(st: os.stat_result, fd: int | None = None) -> str | None:
    if os.name != "nt":
        return f"{st.st_dev}:{st.st_ino}:{st.st_ctime_ns}"
    # Python 3.12 exposes Windows creation time as st_ctime_ns. Use the NT
    # change time of the already-validated open handle, never a second path.
    if fd is None or not st.st_ino:
        return None
    info = _FileBasicInfo()
    if not _get_file_info(msvcrt.get_osfhandle(fd), 0, ctypes.byref(info), ctypes.sizeof(info)) or not info.ChangeTime:
        return None
    return f"win-change:{st.st_dev}:{st.st_ino}:{info.ChangeTime}"


STREAM_BUFFER_BYTES = 1024 * 1024
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()


class ScanInterruptedError(RuntimeError):
    """Raised when a scan is canceled by pause or shutdown."""


@dataclass
class ScannedFile:
    rel_path: str
    full_path: Path
    size: int
    mtime_ns: int
    sha256: str


@dataclass
class ScanIssue:
    path: str
    kind: str  # "filtered" | "skipped" | "failed"
    reason: str


@dataclass
class ScanResult:
    root_dir: Path
    files: list[ScannedFile] = field(default_factory=list)
    filtered_count: int = 0
    skipped_count: int = 0
    failed_count: int = 0
    issues: list[ScanIssue] = field(default_factory=list)
    total_bytes: int = 0


def _matches_filter_pattern(
    name: str,
    patterns: Sequence[str],
    rel_posix: str = "",
    is_dir: bool = False,
) -> bool:
    if not patterns:
        return False
    case_insensitive = os.name == "nt"
    target_name = name.lower() if case_insensitive else name
    target_rel = rel_posix.lower() if case_insensitive else rel_posix
    rel_parts = target_rel.split("/") if target_rel else ()
    for pat in patterns:
        cleaned = pat.strip().replace("\\", "/")
        if not cleaned:
            continue
        dir_only = cleaned.endswith("/")
        if dir_only:
            if not is_dir:
                continue
            cleaned = cleaned.rstrip("/")
            if not cleaned:
                continue
        elif is_dir:
            continue
        p = cleaned.lower() if case_insensitive else cleaned
        if "/" in p:
            rule_parts = p.split("/")
            if (
                rel_parts
                and len(rel_parts) == len(rule_parts)
                and all(fnmatch.fnmatchcase(seg, rule) for seg, rule in zip(rel_parts, rule_parts))
            ):
                return True
        elif fnmatch.fnmatchcase(target_name, p):
            return True
    return False


def _validate_nas_rel_constraints(rel_posix: str, seg_name: str) -> str | None:
    if any(ord(c) < 32 or ord(c) == 127 for c in seg_name):
        return "文件名包含控制字符，不支持备份"
    if seg_name.endswith(".del"):
        return "文件名以保留墓碑后缀 .del 结尾，暂不支持直接上传"
    try:
        seg_bytes = len(seg_name.encode("utf-8"))
        full_bytes = len(rel_posix.encode("utf-8"))
    except UnicodeEncodeError:
        return "文件名包含无效 UTF-8 字符"
    if seg_bytes > 255:
        return "单级文件名长度超出 255 字节限制"
    if len(rel_posix) > 512 or full_bytes > 1024:
        return "相对路径总长度超出 NAS 备份限制"
    return None


def _hash_open_fd(fd: int, expected_size: int, check_allowed: Callable[[], None] | None = None) -> str:
    if expected_size == 0:
        return EMPTY_SHA256
    hasher = hashlib.sha256()
    while True:
        if check_allowed is not None:
            check_allowed()
        buf = os.read(fd, STREAM_BUFFER_BYTES)
        if not buf:
            break
        hasher.update(buf)
    return hasher.hexdigest()


def scan_authorized_directory(
    source: AuthorizedSource,
    *,
    cache_db: CacheDB | None = None,
    filter_patterns: Sequence[str] = (),
    full_verify: bool = False,
    stop_event: threading.Event | None = None,
    check_allowed: Callable[[], None] | None = None,
    progress_cb: Callable[[int, int], None] | None = None,
) -> ScanResult:
    """Walk `source.rootPath` without following symlinks/junctions/reparse points."""
    root_dir = canonicalize_directory(source.rootPath)
    result = ScanResult(root_dir=root_dir)
    queue: deque[tuple[Path, str]] = deque([(root_dir, "")])
    pending_cache_rows: list[tuple[str, str, int, int, str, int, str]] = []
    seen_files = 0

    def cached(rel_path: str, st: os.stat_result, file_id: str | None) -> str | None:
        if (cache_db is None or full_verify or file_id is None
                or abs(time.time_ns() - st.st_mtime_ns) < 200_000_000):
            return None
        return cache_db.get_cached_hash(
            source_id=source.sourceId, rel_path=rel_path, size=st.st_size,
            mtime_ns=st.st_mtime_ns, identity=file_id,
        )

    while queue:
        if stop_event is not None and stop_event.is_set():
            raise ScanInterruptedError("扫描已停止")
        curr_dir, rel_prefix = queue.popleft()
        try:
            with os.scandir(curr_dir) as it:
                entries = sorted(it, key=lambda e: e.name)
        except PermissionError as exc:
            result.failed_count += 1
            result.issues.append(ScanIssue(path=rel_prefix or ".", kind="failed", reason=f"目录无权限访问: {exc}"))
            continue
        except OSError as exc:
            result.failed_count += 1
            result.issues.append(ScanIssue(path=rel_prefix or ".", kind="failed", reason=f"目录读取失败: {exc}"))
            continue

        for entry in entries:
            if check_allowed is not None:
                check_allowed()
            if stop_event is not None and stop_event.is_set():
                raise ScanInterruptedError("扫描已停止")
            name = entry.name
            entry_path = Path(entry.path)
            rel_posix = f"{rel_prefix}/{name}" if rel_prefix else name

            if name.lower() in OS_PROTECTED_DIR_NAMES:
                result.filtered_count += 1
                continue

            try:
                lst = os.lstat(entry_path)
            except OSError as exc:
                result.skipped_count += 1
                result.issues.append(ScanIssue(path=rel_posix, kind="skipped", reason=f"扫描期间文件状态不可读: {exc}"))
                continue

            if is_reparse_or_symlink(entry_path, lst):
                result.skipped_count += 1
                result.issues.append(ScanIssue(path=rel_posix, kind="skipped", reason="跳过符号链接 / NTFS 联接点 / 重解析点"))
                continue

            if stat.S_ISDIR(lst.st_mode):
                if _matches_filter_pattern(name, filter_patterns, rel_posix=rel_posix, is_dir=True):
                    result.filtered_count += 1
                    continue
                invalid_reason = _validate_nas_rel_constraints(rel_posix, name)
                if invalid_reason:
                    result.skipped_count += 1
                    result.issues.append(ScanIssue(path=rel_posix, kind="skipped", reason=invalid_reason))
                    continue
                queue.append((entry_path, rel_posix))
                continue

            if not stat.S_ISREG(lst.st_mode):
                result.skipped_count += 1
                result.issues.append(ScanIssue(path=rel_posix, kind="skipped", reason="跳过非常规文件对象"))
                continue

            if is_cloud_placeholder_or_offline(entry_path, lst):
                result.skipped_count += 1
                result.issues.append(ScanIssue(path=rel_posix, kind="skipped", reason="跳过未脱机下载的云盘占位文件"))
                continue

            # Ordinary hidden dotfiles are NOT excluded by default; only explicit temp filter rules apply.
            if _matches_filter_pattern(name, filter_patterns, rel_posix=rel_posix, is_dir=False):
                result.filtered_count += 1
                continue

            invalid_reason = _validate_nas_rel_constraints(rel_posix, name)
            if invalid_reason:
                result.skipped_count += 1
                result.issues.append(ScanIssue(path=rel_posix, kind="skipped", reason=invalid_reason))
                continue

            file_size = int(lst.st_size)
            mtime_ns = int(lst.st_mtime_ns)
            identity = _file_identity(lst)

            digest = cached(rel_posix, lst, identity)
            if digest is None:
                try:
                    computed_ok = False
                    for _ in range(2):
                        fd, fst_before = safe_open_regular_file(root_dir, entry_path)
                        try:
                            before_id = _file_identity(fst_before, fd)
                            if os.name == "nt":
                                digest = cached(rel_posix, fst_before, before_id)
                                if digest is not None:
                                    file_size, mtime_ns = fst_before.st_size, fst_before.st_mtime_ns
                                    break
                            digest_cand = _hash_open_fd(fd, int(fst_before.st_size), check_allowed)
                            fst_after = os.fstat(fd)
                            after_id = _file_identity(fst_after, fd)
                        finally:
                            os.close(fd)
                        if (
                            int(fst_before.st_size) == int(fst_after.st_size)
                            and int(fst_before.st_mtime_ns) == int(fst_after.st_mtime_ns)
                            and before_id == after_id
                        ):
                            file_size = int(fst_after.st_size)
                            mtime_ns = int(fst_after.st_mtime_ns)
                            identity = after_id
                            digest = digest_cand
                            computed_ok = True
                            break
                    if digest is None:
                        result.skipped_count += 1
                        result.issues.append(
                            ScanIssue(path=rel_posix, kind="skipped", reason="计算摘要期间文件正在被写入")
                        )
                        continue
                except LocalPathSecurityError as exc:
                    if exc.code in ("SOURCE_REVOKED", "SOURCE_NOT_AUTHORIZED"):
                        raise
                    result.skipped_count += 1
                    result.issues.append(ScanIssue(path=rel_posix, kind="skipped", reason=exc.message))
                    continue
                except PermissionError as exc:
                    result.failed_count += 1
                    result.issues.append(ScanIssue(path=rel_posix, kind="failed", reason=f"文件被占用或权限不足: {exc}"))
                    continue
                except OSError as exc:
                    result.failed_count += 1
                    result.issues.append(ScanIssue(path=rel_posix, kind="failed", reason=f"文件读取失败: {exc}"))
                    continue

                if computed_ok and cache_db is not None and identity is not None:
                    pending_cache_rows.append(
                        (source.sourceId, rel_posix, file_size, mtime_ns, digest, int(time.time()), identity)
                    )
                    if len(pending_cache_rows) >= 256:
                        cache_db.upsert_hashes(pending_cache_rows)
                        pending_cache_rows.clear()

            result.files.append(
                ScannedFile(
                    rel_path=rel_posix,
                    full_path=entry_path,
                    size=file_size,
                    mtime_ns=mtime_ns,
                    sha256=digest,
                )
            )
            result.total_bytes += file_size
            seen_files += 1
            if progress_cb is not None and (seen_files % 100 == 0):
                progress_cb(seen_files, result.total_bytes)

    if cache_db is not None and pending_cache_rows:
        cache_db.upsert_hashes(pending_cache_rows)
        pending_cache_rows.clear()

    result.files.sort(key=lambda item: item.rel_path)
    return result

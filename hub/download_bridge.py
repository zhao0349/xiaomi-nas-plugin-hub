"""Shared NAS-to-local download capability flags and safe pool export staging."""

from __future__ import annotations

import ctypes
import errno
import os
import re
import secrets
import shutil
import stat
import time
from http import HTTPStatus
from pathlib import Path
from typing import Any, BinaryIO

from .security import DataPoolSandbox, SecurityBoundaryError

EXPORT_ROOT_NAME = "PluginHub-Exports"
DEFAULT_MAX_RETAINED_FILES = 10
DEFAULT_MAX_AGE_SECONDS = 7 * 24 * 3600
DEFAULT_MIN_FREE_BYTES = 16 * 1024 * 1024
_CATEGORY_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
_UNSAFE_FILENAME_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')


def build_download_bridge_capabilities(*, is_lan_direct: bool) -> dict[str, bool]:
    """Return channel-appropriate download bridge flags for frontend clients."""
    lan = bool(is_lan_direct)
    return {
        "androidNormalDownload": not lan,
        "windowsMicroApp": not lan,
        "browserHttp": lan,
    }


def sanitize_export_filename(
    raw_name: str | None,
    *,
    default_stem: str,
    extension: str,
) -> str:
    """Normalize an export filename to a safe single-segment basename with the required extension."""
    norm_ext = extension if extension.startswith(".") else f".{extension}"
    norm_ext_lower = norm_ext.lower()
    raw = str(raw_name or "").replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = _UNSAFE_FILENAME_CHARS_RE.sub("_", raw).strip(" .")
    if cleaned.lower().endswith(norm_ext_lower):
        stem = cleaned[: -len(norm_ext_lower)].strip(" .")
    else:
        stem = cleaned
    if not stem or stem in (".", ".."):
        stem = default_stem
    max_stem_len = max(1, 120 - len(norm_ext))
    stem = stem[:max_stem_len].rstrip(" .") or default_stem[:max_stem_len]
    if re.fullmatch(r"(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])", stem.split(".", 1)[0], re.I):
        stem = "_" + stem
    # Component limits are in bytes, including collision suffix and extension.
    stem = stem.encode("utf-8")[:max(1, 240 - len(norm_ext.encode("utf-8")))].decode("utf-8", errors="ignore").rstrip(" .") or "export"
    return f"{stem}{norm_ext}"


def _publish_noreplace_posix(dir_fd: int, source_name: str, target_name: str) -> None:
    """Atomically publish `source_name` to `target_name` inside `dir_fd` without overwriting."""
    libc = ctypes.CDLL(None, use_errno=True)
    renameat2 = getattr(libc, "renameat2", None)
    if renameat2 is not None:
        rc = renameat2(dir_fd, os.fsencode(source_name), dir_fd, os.fsencode(target_name), 1)
        if rc == 0:
            return
        err = ctypes.get_errno()
        if err == errno.EEXIST:
            raise FileExistsError(err, os.strerror(err), target_name)
        if err not in (errno.ENOSYS, errno.EINVAL, errno.ENOTSUP):
            raise OSError(err, os.strerror(err))
    os.link(
        source_name,
        target_name,
        src_dir_fd=dir_fd,
        dst_dir_fd=dir_fd,
        follow_symlinks=False,
    )
    os.unlink(source_name, dir_fd=dir_fd)


def _write_all_fd(fd: int, payload: bytes) -> None:
    view = memoryview(payload)
    written = 0
    total = len(view)
    while written < total:
        n = os.write(fd, view[written:])
        if n <= 0:
            raise OSError(errno.EIO, "Short write while staging export file")
        written += n


def _write_payload_fd(fd: int, payload: bytes | BinaryIO) -> None:
    if isinstance(payload, bytes):
        _write_all_fd(fd, payload)
    else:
        while chunk := payload.read(64 * 1024):
            _write_all_fd(fd, chunk)


def _cleanup_category_dir(
    category_dir: Path,
    *,
    allowed_extensions: tuple[str, ...],
    keep_name: str,
    max_retained: int,
    max_age_seconds: int,
    now: float | None = None,
) -> None:
    """Best-effort bounded cleanup inside `PluginHub-Exports/<category>` only."""
    ext_set = tuple(e.lower() for e in allowed_extensions)
    now_ts = time.time() if now is None else float(now)
    survivors: list[tuple[float, str, Path]] = []

    try:
        entries = list(os.scandir(category_dir))
    except OSError:
        return

    for entry in entries:
        name = entry.name
        if name == keep_name or name.startswith("."):
            continue
        if not name.lower().endswith(ext_set):
            continue
        try:
            if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                continue
            st = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if max_age_seconds > 0 and (now_ts - st.st_mtime) > max_age_seconds:
            try:
                Path(entry.path).unlink()
            except OSError:
                pass
            continue
        survivors.append((float(st.st_mtime), name, Path(entry.path)))

    keep_existing = max(0, int(max_retained) - 1)
    if len(survivors) <= keep_existing:
        return
    survivors.sort(key=lambda item: (item[0], item[1]), reverse=True)
    for _mtime, _name, path in survivors[keep_existing:]:
        try:
            path.unlink()
        except OSError:
            pass


def stage_export_file(
    sandbox: DataPoolSandbox,
    *,
    category: str,
    filename: str,
    payload: bytes | BinaryIO,
    mime_type: str,
    allowed_extensions: tuple[str, ...],
    max_retained: int = DEFAULT_MAX_RETAINED_FILES,
    max_age_seconds: int = DEFAULT_MAX_AGE_SECONDS,
    min_free_bytes: int = DEFAULT_MIN_FREE_BYTES,
    now: float | None = None,
) -> dict[str, Any]:
    """Safely stage `payload` into `/nas/pool0/<owner>/data/PluginHub-Exports/<category>/`."""
    if not _CATEGORY_RE.fullmatch(category):
        raise SecurityBoundaryError(
            "INVALID_EXPORT_CATEGORY",
            "导出目录分类名非法",
            int(HTTPStatus.BAD_REQUEST),
        )
    if not allowed_extensions:
        raise ValueError("allowed_extensions must not be empty")
    norm_exts = tuple(e.lower() if e.startswith(".") else f".{e.lower()}" for e in allowed_extensions)
    if "/" in filename or "\\" in filename or filename.startswith(".") or filename in ("", ".", ".."):
        raise SecurityBoundaryError(
            "INVALID_EXPORT_FILENAME",
            "导出文件名非法",
            int(HTTPStatus.BAD_REQUEST),
        )
    matched_ext = next((ext for ext in norm_exts if filename.lower().endswith(ext)), None)
    if matched_ext is None:
        raise SecurityBoundaryError(
            "INVALID_EXPORT_EXTENSION",
            "导出文件扩展名不受支持",
            int(HTTPStatus.BAD_REQUEST),
        )
    stem = filename[: -len(matched_ext)]
    ext = filename[-len(matched_ext) :]
    if not stem or _UNSAFE_FILENAME_CHARS_RE.search(filename):
        raise SecurityBoundaryError(
            "INVALID_EXPORT_FILENAME",
            "导出文件名包含非法字符",
            int(HTTPStatus.BAD_REQUEST),
        )

    logical_dir = f"{sandbox.default_logical_root}/{EXPORT_ROOT_NAME}/{category}"
    sandbox.ensure_pool_ready()
    try:
        data_lst = os.lstat(sandbox.data_root)
    except OSError as exc:
        raise SecurityBoundaryError(
            "DATA_POOL_NOT_READY",
            "外挂存储数据目录尚未就绪，任务保留待执行状态",
            int(HTTPStatus.SERVICE_UNAVAILABLE),
        ) from exc
    if stat.S_ISLNK(data_lst.st_mode) or not stat.S_ISDIR(data_lst.st_mode):
        raise SecurityBoundaryError(
            "SYMLINK_ESCAPE_DENIED",
            "机主数据目录状态异常",
            int(HTTPStatus.CONFLICT),
        )
    _, category_dir = sandbox.ensure_host_dir(logical_dir)
    base_dir = os.path.normpath(os.fspath(category_dir))
    base_prefix = base_dir if base_dir.endswith(os.sep) else f"{base_dir}{os.sep}"

    try:
        free_bytes = shutil.disk_usage(category_dir).free
    except OSError:
        free_bytes = None
    if isinstance(payload, bytes):
        payload_size = len(payload)
    else:
        pos = payload.tell()
        payload_size = payload.seek(0, os.SEEK_END) - pos
        payload.seek(pos)
    if free_bytes is not None and free_bytes < payload_size + max(0, int(min_free_bytes)):
        raise SecurityBoundaryError(
            "EXPORT_INSUFFICIENT_SPACE",
            "数据池剩余空间不足，无法暂存导出文件",
            int(HTTPStatus.INSUFFICIENT_STORAGE),
        )

    owner_ids = sandbox.data_owner_ids()
    final_name: str | None = None
    final_mtime: int = int(time.time())
    final_size: int = payload_size

    if os.name == "posix":
        dir_flags = os.O_RDONLY
        if hasattr(os, "O_DIRECTORY"):
            dir_flags |= os.O_DIRECTORY
        if hasattr(os, "O_NOFOLLOW"):
            dir_flags |= os.O_NOFOLLOW
        dir_fd = os.open(category_dir, dir_flags)
        tmp_name = f".tmp-{secrets.token_hex(12)}"
        tmp_fd: int | None = None
        published = False
        try:
            file_flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
            if hasattr(os, "O_NOFOLLOW"):
                file_flags |= os.O_NOFOLLOW
            tmp_fd = os.open(tmp_name, file_flags, 0o600, dir_fd=dir_fd)
            _write_payload_fd(tmp_fd, payload)
            if os.geteuid() == 0 and owner_ids is not None:
                os.fchown(tmp_fd, *owner_ids)
            os.fchmod(tmp_fd, 0o660)
            os.fsync(tmp_fd)
            st = os.fstat(tmp_fd)
            final_size = int(st.st_size)
            final_mtime = int(st.st_mtime)
            os.close(tmp_fd)
            tmp_fd = None

            for idx in range(1, 1000):
                raw_candidate = filename if idx == 1 else f"{stem}-{idx:02d}{ext}"
                candidate_full = os.path.normpath(os.path.join(base_dir, raw_candidate))
                if not candidate_full.startswith(base_prefix):
                    raise SecurityBoundaryError(
                        "INVALID_EXPORT_FILENAME",
                        "导出文件名非法",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                if os.path.dirname(candidate_full) != base_dir:
                    raise SecurityBoundaryError(
                        "INVALID_EXPORT_FILENAME",
                        "导出文件名非法",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                safe_target = os.path.basename(candidate_full)
                try:
                    _publish_noreplace_posix(dir_fd, tmp_name, safe_target)
                    final_name = safe_target
                    published = True
                    break
                except FileExistsError:
                    continue
            if not published or final_name is None:
                raise SecurityBoundaryError(
                    "EXPORT_CONFLICT",
                    "同名导出文件过多，请稍后重试或清理导出目录",
                    int(HTTPStatus.CONFLICT),
                )
        except OSError as exc:
            if isinstance(exc, SecurityBoundaryError):
                raise
            raise SecurityBoundaryError(
                "EXPORT_STAGE_FAILED",
                "无法将导出文件写入机主数据池",
                int(HTTPStatus.SERVICE_UNAVAILABLE),
            ) from exc
        finally:
            if tmp_fd is not None:
                try:
                    os.close(tmp_fd)
                except OSError:
                    pass
            if not published:
                try:
                    os.unlink(tmp_name, dir_fd=dir_fd)
                except OSError:
                    pass
            os.close(dir_fd)
    else:
        for idx in range(1, 1000):
            raw_candidate = filename if idx == 1 else f"{stem}-{idx:02d}{ext}"
            candidate_full = os.path.normpath(os.path.join(base_dir, raw_candidate))
            if not candidate_full.startswith(base_prefix):
                raise SecurityBoundaryError(
                    "INVALID_EXPORT_FILENAME",
                    "导出文件名非法",
                    int(HTTPStatus.BAD_REQUEST),
                )
            if os.path.dirname(candidate_full) != base_dir:
                raise SecurityBoundaryError(
                    "INVALID_EXPORT_FILENAME",
                    "导出文件名非法",
                    int(HTTPStatus.BAD_REQUEST),
                )
            if os.path.islink(candidate_full):
                continue
            try:
                fd = os.open(candidate_full, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o660)
            except FileExistsError:
                continue
            except OSError as exc:
                raise SecurityBoundaryError(
                    "EXPORT_STAGE_FAILED",
                    "无法将导出文件写入机主数据池",
                    int(HTTPStatus.SERVICE_UNAVAILABLE),
                ) from exc
            try:
                _write_payload_fd(fd, payload)
                st = os.fstat(fd)
                final_size = int(st.st_size)
                final_mtime = int(st.st_mtime)
                final_name = os.path.basename(candidate_full)
                break
            finally:
                os.close(fd)
        if final_name is None:
            raise SecurityBoundaryError(
                "EXPORT_CONFLICT",
                "同名导出文件过多，请稍后重试或清理导出目录",
                int(HTTPStatus.CONFLICT),
            )

    _cleanup_category_dir(
        category_dir,
        allowed_extensions=norm_exts,
        keep_name=final_name,
        max_retained=max_retained,
        max_age_seconds=max_age_seconds,
        now=now,
    )

    rel_from_data = (category_dir / final_name).relative_to(sandbox.data_root).as_posix()
    return {
        "fileServicePath": f"/pool0/data/{rel_from_data}",
        "filename": final_name,
        "size": final_size,
        "mtime": final_mtime,
        "mimeType": mime_type,
        "browserDownloadUrl": "",
    }

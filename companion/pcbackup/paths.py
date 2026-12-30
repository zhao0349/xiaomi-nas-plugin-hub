"""Separated OS storage paths and strict Windows/POSIX filesystem safety helpers."""

from __future__ import annotations

import errno
import os
import stat
import secrets
import time
from dataclasses import dataclass
from pathlib import Path

from . import APP_KEY

FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
FILE_ATTRIBUTE_SYSTEM = 0x0004
FILE_ATTRIBUTE_OFFLINE = 0x1000
FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS = 0x00400000
FILE_ATTRIBUTE_RECALL_ON_OPEN = 0x00040000

OS_PROTECTED_DIR_NAMES = frozenset({
    "$recycle.bin",
    "system volume information",
    "$sysreset",
    "recovery",
    ".xiaomi-pcbackup-staging",
})


class LocalPathSecurityError(RuntimeError):
    """Raised when a local PC path violates containment or reparse-point safety."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class CompanionPaths:
    data_dir: Path
    config_file: Path
    secrets_file: Path
    state_dir: Path
    cache_db: Path
    logs_dir: Path
    log_file: Path
    lock_file: Path


def resolve_companion_paths(data_dir: Path | str | None = None) -> CompanionPaths:
    raw = data_dir or os.environ.get("PCBACKUP_COMPANION_DATA_DIR", "").strip()
    if raw:
        base = Path(raw).expanduser()
    elif os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app:
            base = Path(local_app) / APP_KEY
        else:
            base = Path.home() / "AppData" / "Local" / APP_KEY
    else:
        xdg = os.environ.get("XDG_DATA_HOME", "").strip()
        base = (Path(xdg) if xdg else (Path.home() / ".local" / "share")) / "xiaomi-nas-pcbackup"

    state_dir = base / "state"
    logs_dir = base / "logs"
    ensure_private_dir(base)
    ensure_private_dir(state_dir)
    ensure_private_dir(logs_dir)
    return CompanionPaths(
        data_dir=base,
        config_file=base / "config.json",
        secrets_file=base / "secrets.dpapi",
        state_dir=state_dir,
        cache_db=state_dir / "cache.sqlite3",
        logs_dir=logs_dir,
        log_file=logs_dir / "companion.log",
        lock_file=base / "companion.lock",
    )


def ensure_private_dir(path: Path, mode: int = 0o700) -> Path:
    if path.is_symlink():
        raise LocalPathSecurityError("SYMLINK_DIR_DENIED", f"Refusing symlink directory: {path}")
    path.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        try:
            os.chmod(path, mode)
        except OSError:
            pass
    return path


def _windows_file_attributes(path: Path, st_res: os.stat_result | None = None) -> int:
    if st_res is not None:
        attrs = getattr(st_res, "st_file_attributes", None)
        if isinstance(attrs, int):
            return attrs
    if os.name == "nt":
        try:
            import ctypes

            res = ctypes.windll.kernel32.GetFileAttributesW(str(path))  # type: ignore[attr-defined]
            if res != -1 and res != 0xFFFFFFFF:
                return int(res)
        except Exception:
            pass
    return 0


def is_reparse_or_symlink(path: Path, st_res: os.stat_result | None = None) -> bool:
    try:
        lst = st_res if st_res is not None else os.lstat(path)
    except OSError:
        return True
    if stat.S_ISLNK(lst.st_mode):
        return True
    if os.name == "nt":
        attrs = _windows_file_attributes(path, lst)
        if attrs & FILE_ATTRIBUTE_REPARSE_POINT:
            return True
    return False


def is_cloud_placeholder_or_offline(path: Path, st_res: os.stat_result | None = None) -> bool:
    if os.name != "nt":
        return False
    attrs = _windows_file_attributes(path, st_res)
    return bool(
        attrs
        & (
            FILE_ATTRIBUTE_OFFLINE
            | FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS
            | FILE_ATTRIBUTE_RECALL_ON_OPEN
        )
    )


def canonicalize_directory(raw_path: str | Path) -> Path:
    text = str(raw_path or "").strip()
    if not text or any(ord(c) < 32 or ord(c) == 127 for c in text):
        raise LocalPathSecurityError("INVALID_PATH", "目录路径不能为空或包含控制字符")
    p = Path(text).expanduser()
    if not p.is_absolute():
        raise LocalPathSecurityError("RELATIVE_PATH_DENIED", "授权源目录必须为绝对路径")
    if is_reparse_or_symlink(p):
        raise LocalPathSecurityError("REPARSE_POINT_DENIED", "不支持授权符号链接、NTFS 联接点或重解析点目录")
    try:
        resolved = Path(os.path.realpath(p))
    except OSError as exc:
        raise LocalPathSecurityError("PATH_UNAVAILABLE", f"无法解析目录路径: {exc}") from exc

    # Verify every ancestor component from anchor/drive root down is not a symlink or reparse point
    cur = Path(p.anchor)
    for part in p.parts[1:]:
        cur = cur / part
        if is_reparse_or_symlink(cur):
            raise LocalPathSecurityError("REPARSE_POINT_DENIED", f"目录路径包含不受支持的链接或重解析点: {cur}")

    try:
        lst = os.lstat(resolved)
    except OSError as exc:
        raise LocalPathSecurityError("PATH_UNAVAILABLE", f"目录不存在或不可访问: {exc}") from exc
    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
        raise LocalPathSecurityError("NOT_A_DIRECTORY", "授权目标不是常规文件夹")
    if is_reparse_or_symlink(resolved, lst):
        raise LocalPathSecurityError("REPARSE_POINT_DENIED", "不支持授权符号链接、NTFS 联接点或重解析点目录")
    return resolved


def is_subpath(child: Path, root: Path) -> bool:
    try:
        c_norm = os.path.normcase(os.path.realpath(child))
        # root is the canonical path recorded at authorization time.
        r_norm = os.path.normcase(os.path.abspath(root))
        return os.path.commonpath([c_norm, r_norm]) == r_norm
    except (ValueError, OSError):
        return False


def safe_open_regular_file(root_dir: Path, file_path: Path) -> tuple[int, os.stat_result]:
    if not is_subpath(file_path, root_dir):
        raise LocalPathSecurityError("PATH_ESCAPE", f"路径超出已授权目录边界: {file_path}")
    try:
        lst = os.lstat(file_path)
    except OSError as exc:
        raise LocalPathSecurityError("FILE_UNAVAILABLE", f"文件不可访问: {exc}") from exc
    if is_reparse_or_symlink(file_path, lst):
        raise LocalPathSecurityError("REPARSE_POINT_DENIED", "跳过符号链接或重解析点文件")
    if not stat.S_ISREG(lst.st_mode):
        raise LocalPathSecurityError("NON_REGULAR_FILE", "跳过非常规文件")
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        fd = os.open(file_path, flags)
    except OSError as exc:
        if exc.errno == getattr(errno, "ELOOP", -1):
            raise LocalPathSecurityError("REPARSE_POINT_DENIED", "拒绝打开符号链接目标") from exc
        raise
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise LocalPathSecurityError("NON_REGULAR_FILE", "打开目标不是常规文件")
        if not os.path.samestat(fst, lst):
            raise LocalPathSecurityError("PATH_RACE_DETECTED", "文件在打开瞬间被替换")
        if not is_subpath(file_path, root_dir):
            raise LocalPathSecurityError("PATH_ESCAPE", "路径校验逃逸")
        return fd, fst
    except Exception:
        os.close(fd)
        raise


def atomic_write_bytes(path: Path, data: bytes, *, mode: int = 0o600) -> None:
    if path.is_symlink():
        raise LocalPathSecurityError("SYMLINK_DENIED", f"Refusing symlink file: {path}")
    ensure_private_dir(path.parent)
    tmp_path = path.parent / f".{path.name}.{secrets.token_hex(8)}.tmp"
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_BINARY", 0)
    )
    fd = os.open(tmp_path, flags, mode)
    try:
        view = memoryview(data)
        written = 0
        while written < len(view):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("short write")
            written += n
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        tmp_path.unlink(missing_ok=True)
        raise
    else:
        os.close(fd)
    try:
        if os.name != "nt":
            try:
                os.chmod(tmp_path, mode)
            except OSError:
                pass
        # Windows can temporarily deny atomic replacement while another
        # writer, reader or process holds a conflicting file handle. Retry the
        # same staged file for a short, bounded period; never remove the target
        # or hide a persistent filesystem error.
        for attempt in range(6):
            try:
                os.replace(tmp_path, path)
                break
            except PermissionError as exc:
                if getattr(exc, "winerror", None) not in (5, 32) or attempt == 5:
                    raise
                time.sleep(0.05 * 2 ** attempt)
    finally:
        tmp_path.unlink(missing_ok=True)

"""Atomic file persistence helpers shared across Hub core and first-party plugins."""

from __future__ import annotations

import json
import os
import stat
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any


def _default_ensure_private_dir(dir_path: Path, mode: int = 0o700) -> Path:
    path = Path(dir_path)
    if path.is_symlink():
        raise OSError(f"Refusing symlink directory: {path}")
    path.mkdir(parents=True, exist_ok=True, mode=mode)
    if path.is_symlink() or not path.is_dir():
        raise OSError(f"Target path is not a regular directory: {path}")
    if os.name != "nt":
        try:
            os.chmod(path, mode)
        except OSError:
            pass
    return path


def write_temp_file_bytes(
    directory: Path,
    payload: bytes,
    *,
    prefix: str = ".tmp-",
    suffix: str = ".tmp",
    mode: int = 0o600,
    fsync: bool = True,
) -> Path:
    """Create a unique same-directory temp file via tempfile.mkstemp, write payload, and optionally fsync."""
    safe_prefix = prefix if len(f"{prefix}00000000{suffix}".encode("utf-8")) <= 255 else ".tmp-"
    fd, raw_tmp_path = tempfile.mkstemp(prefix=safe_prefix, suffix=suffix, dir=str(directory))
    tmp_path = Path(raw_tmp_path)

    view = memoryview(payload)
    try:
        written = 0
        while written < len(view):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError(f"Short write while persisting {tmp_path}")
            written += n
        if fsync:
            os.fsync(fd)
        if os.name != "nt" and hasattr(os, "fchmod"):
            try:
                os.fchmod(fd, mode)
            except OSError:
                pass
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        tmp_path.unlink(missing_ok=True)
        raise
    os.close(fd)
    return tmp_path


def atomic_write_bytes(
    path: Path,
    payload: bytes,
    *,
    mode: int = 0o600,
    ensure_parent: Callable[[Path], Any] | None = None,
    fsync_dir: bool = False,
    on_non_regular: Callable[[Path], Exception] | None = None,
    temp_prefix: str = "",
) -> None:
    """Atomically write bytes via O_CREAT|O_EXCL|O_NOFOLLOW temp file, fsync, and os.replace."""
    target = Path(path)
    if ensure_parent is not None:
        ensure_parent(target.parent)
    else:
        target.parent.mkdir(parents=True, exist_ok=True)

    try:
        existing = os.lstat(target)
        if stat.S_ISLNK(existing.st_mode) or stat.S_ISDIR(existing.st_mode):
            if on_non_regular is not None:
                raise on_non_regular(target)
            raise OSError(f"Refusing to overwrite non-regular target: {target}")
    except FileNotFoundError:
        pass

    prefix = temp_prefix or f".{target.name}."
    tmp_path = write_temp_file_bytes(
        target.parent,
        payload,
        prefix=prefix,
        suffix=".tmp",
        mode=mode,
        fsync=True,
    )
    try:
        if os.name == "nt":
            try:
                os.chmod(tmp_path, mode)
            except OSError:
                pass
        os.replace(tmp_path, target)
        if os.name == "nt":
            try:
                os.chmod(target, mode)
            except OSError:
                pass
        if fsync_dir and os.name != "nt":
            try:
                dir_fd = os.open(str(target.parent), os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError:
                pass
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def atomic_write_private_bytes(
    path: Path,
    payload: bytes,
    mode: int = 0o600,
    *,
    ensure_parent: Callable[[Path], Any] | None = None,
    on_non_regular: Callable[[Path], Exception] | None = None,
) -> None:
    """Atomically persist private file bytes with a 0700 parent directory."""
    parent_fn = ensure_parent if ensure_parent is not None else _default_ensure_private_dir
    atomic_write_bytes(
        path,
        payload,
        mode=mode,
        ensure_parent=parent_fn,
        on_non_regular=on_non_regular,
    )


def atomic_write_private_json(
    path: Path,
    payload: Any,
    mode: int = 0o600,
    *,
    compact: bool = False,
    ensure_parent: Callable[[Path], Any] | None = None,
    on_non_regular: Callable[[Path], Exception] | None = None,
) -> None:
    """Atomically persist JSON payload as UTF-8 with trailing newline."""
    if compact:
        encoded = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    else:
        encoded = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    atomic_write_private_bytes(
        path,
        encoded,
        mode=mode,
        ensure_parent=ensure_parent,
        on_non_regular=on_non_regular,
    )

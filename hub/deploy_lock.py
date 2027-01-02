"""Shared Hub deploy lock, safe path target resolution, and anchor permission checks."""

from __future__ import annotations

import contextlib
import os
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows local test fallback
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore[assignment]

from .fs_primitives import _mkdir_traversable

DEPLOY_LOCK_POSIX = "/run/lock/xiaomi-plugin-hub-deploy.lock"


class DeployError(RuntimeError):
    """Structured fail-closed deployment error with stable machine code and exit code."""

    def __init__(self, code: str, message: str, *, exit_code: int = 1, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code
        self.details = details or {}


def _safe_target(resolved_root: Path, abs_posix: str) -> Path:
    if not abs_posix.startswith("/"):
        raise DeployError("INVALID_PATH", f"Expected absolute POSIX path, got {abs_posix!r}")
    parts = [p for p in abs_posix.lstrip("/").split("/") if p]
    if any(p in (".", "..") for p in parts):
        raise DeployError("INVALID_PATH", f"Traversal segment not allowed in {abs_posix!r}")
    cur = resolved_root
    for part in parts:
        cur = cur / part
        if cur.is_symlink():
            raise DeployError("UNSAFE_SYMLINK", f"Refusing symlink along managed path: {cur}")
    try:
        cur.resolve(strict=False).relative_to(resolved_root)
    except ValueError as exc:
        raise DeployError("PATH_ESCAPE", f"Path escaped managed root: {abs_posix}") from exc
    return cur


def _verify_anchor_permissions(anchor_path: Path, *, isolated_root: bool) -> None:
    if os.name == "nt":
        return
    try:
        parent_st = os.lstat(anchor_path.parent)
        file_st = os.lstat(anchor_path)
    except OSError as exc:
        raise DeployError("TRUST_ANCHOR_UNREADABLE", f"Cannot stat trust anchor: {exc}") from exc
    if stat.S_ISLNK(file_st.st_mode) or not stat.S_ISREG(file_st.st_mode):
        raise DeployError("UNSAFE_SYMLINK", f"Trust anchor must be a regular file: {anchor_path}")
    if (parent_st.st_mode & 0o022) != 0:
        raise DeployError(
            "UNSAFE_TRUST_ANCHOR_PERMISSIONS",
            f"Trust anchor parent directory {anchor_path.parent} must not be group/world-writable",
        )
    if (file_st.st_mode & 0o022) != 0:
        raise DeployError(
            "UNSAFE_TRUST_ANCHOR_PERMISSIONS",
            f"Trust anchor file {anchor_path} must not be group/world-writable",
        )
    if not isolated_root and os.geteuid() == 0:
        if parent_st.st_uid != 0 or file_st.st_uid != 0:
            raise DeployError(
                "UNSAFE_TRUST_ANCHOR_OWNER",
                f"Trust anchor and {anchor_path.parent} must be owned by root (uid=0)",
            )


@contextlib.contextmanager
def _deploy_lock(resolved_root: Path) -> Iterator[None]:
    lock_path = _safe_target(resolved_root, DEPLOY_LOCK_POSIX)
    _mkdir_traversable(lock_path.parent, 0o755)
    flags = (
        os.O_CREAT
        | os.O_RDWR
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    if hasattr(os, "O_BINARY"):
        flags |= getattr(os, "O_BINARY")
    try:
        fd = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        raise DeployError("DEPLOY_LOCK_ERROR", f"Unable to open deploy lock file: {exc}", exit_code=2) from exc

    locked = False
    try:
        if fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except OSError as exc:
                raise DeployError(
                    "DEPLOY_LOCKED",
                    "Another deployment or maintenance operation is currently in progress",
                    exit_code=2,
                ) from exc
        elif msvcrt is not None:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"\0")
                    os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                locked = True
            except OSError as exc:
                raise DeployError(
                    "DEPLOY_LOCKED",
                    "Another deployment or maintenance operation is currently in progress",
                    exit_code=2,
                ) from exc
        yield
    finally:
        if locked:
            try:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                elif msvcrt is not None:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        try:
            os.close(fd)
        except OSError:
            pass

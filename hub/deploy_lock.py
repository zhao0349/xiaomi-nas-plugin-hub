"""Shared deployment lock, safe managed target resolution, and catalog/signer sync helpers."""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows local test fallback
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore[assignment]

from .installer_primitives import (
    EMBEDDED_OFFICIAL_PUBLIC_KEY_SHA256,
    SOURCE_PUBLISHER_FILE,
    _atomic_write_file_bytes,
    _mkdir_traversable,
    _read_state_file,
    _remove_path,
    get_embedded_official_public_key_sha256,
)
from .manifest import copy_catalog_index, validate_manifest
from .registry import atomic_write_json
from .security import read_regular_file_bytes

HUB_BASE_POSIX = "/data/plugin/plugin-hub"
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


def _list_valid_managed_plugin_ids(resolved_root: Path, user_id: str | None = None) -> list[str]:
    state_dir = _safe_target(resolved_root, f"{HUB_BASE_POSIX}/state")
    if not state_dir.is_dir():
        return []
    out: list[str] = []
    for state_file in sorted(state_dir.glob("*.json")):
        if state_file.is_symlink() or not state_file.is_file():
            continue
        try:
            raw = read_regular_file_bytes(state_file, max_bytes=1024 * 1024)
            state = json.loads(raw.decode("utf-8"))
            if not isinstance(state, dict) or state.get("managed") is not True:
                continue
            raw_uid = str(state.get("userId") or "").strip()
            norm_uid = raw_uid if raw_uid.startswith("u") else (f"u{raw_uid}" if raw_uid else "")
            if user_id is not None and norm_uid != user_id:
                continue
            manifest = validate_manifest(state.get("manifest"))
            if manifest["id"] == state_file.stem:
                out.append(manifest["id"])
        except Exception:
            continue
    return out


def _record_legacy_plugin_signers(root: Path, managed_ids: list[str], fingerprint: str) -> None:
    publisher = get_embedded_official_public_key_sha256()
    if not publisher:
        # A source deployment initially uses the owner's first pinned key as its publisher.
        # Keep its identity when root changes or withdraws the active market key.
        origin = _safe_target(root, f"{HUB_BASE_POSIX}/{SOURCE_PUBLISHER_FILE}")
        if origin.exists():
            publisher = read_regular_file_bytes(origin, max_bytes=128).decode("ascii").strip()
        else:
            _atomic_write_file_bytes(origin, (fingerprint + "\n").encode("ascii"))
            publisher = fingerprint
    # Older Hub versions recorded the verified manifest but omitted the signer's
    # fingerprint. Preserve that identity before replacing or removing its only key.
    for plugin_id in managed_ids:
        path = _safe_target(root, f"{HUB_BASE_POSIX}/state/{plugin_id}.json")
        state = _read_state_file(path)
        if "signerFingerprint" not in state:
            state.update(
                signatureStatus="official" if fingerprint == publisher else "thirdParty",
                signerFingerprint=fingerprint,
            )
            atomic_write_json(path, state, mode=0o600)


def _sync_clean_catalog_dir(source_catalog: Path, dest_catalog: Path) -> None:
    if source_catalog.resolve() == dest_catalog.resolve():
        return
    if dest_catalog.is_symlink():
        raise DeployError("UNSAFE_SYMLINK", f"Refusing symlink catalog directory: {dest_catalog}")
    _mkdir_traversable(dest_catalog.parent, 0o755)
    staging = Path(tempfile.mkdtemp(prefix=".catalog.stage-", dir=dest_catalog.parent))
    stage_dir = staging / "new"
    backup = staging / "previous"
    keep_backup = False
    try:
        copy_catalog_index(source_catalog, stage_dir)
        for item in (stage_dir, *stage_dir.rglob("*")):
            if not item.is_symlink():
                os.chmod(item, 0o755 if item.is_dir() else 0o644)
        if dest_catalog.exists():
            os.replace(dest_catalog, backup)
            keep_backup = True
        try:
            os.replace(stage_dir, dest_catalog)
        except OSError:
            if keep_backup:
                try:
                    os.replace(backup, dest_catalog)
                    keep_backup = False
                except OSError as exc:
                    raise DeployError(
                        "CATALOG_RESTORE_FAILED",
                        f"Could not restore previous catalog; backup retained at {backup}",
                    ) from exc
            raise
        keep_backup = False
    finally:
        # A normal failed publish restores the old catalog. If the restore
        # itself failed, do not destroy the only remaining previous copy.
        _remove_path(stage_dir if keep_backup else staging)

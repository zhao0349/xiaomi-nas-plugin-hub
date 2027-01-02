"""Shared low-level installer primitives, atomic file helpers, and publisher constants."""

from __future__ import annotations

import ipaddress
import json
import os
import secrets
import shutil
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any

from .security import read_regular_file_bytes

# The signed bootstrap carries the release key's SPKI fingerprint. Source builds leave it empty.
EMBEDDED_OFFICIAL_PUBLIC_KEY_SHA256 = (
    Path(__file__).with_name("official-release-key.sha256").read_text(encoding="ascii").strip() or None
)
SOURCE_PUBLISHER_FILE = "initial-publisher.sha256"


def get_embedded_official_public_key_sha256() -> str | None:
    """Return the embedded release key fingerprint, honoring hub.deploy test patches without importing it."""
    deploy_mod = sys.modules.get("hub.deploy")
    if deploy_mod is not None:
        val = getattr(deploy_mod, "EMBEDDED_OFFICIAL_PUBLIC_KEY_SHA256", EMBEDDED_OFFICIAL_PUBLIC_KEY_SHA256)
        if val != EMBEDDED_OFFICIAL_PUBLIC_KEY_SHA256:
            return val
    return EMBEDDED_OFFICIAL_PUBLIC_KEY_SHA256

DEFAULT_HUB_POOL_HOTPLUG_TEMPLATE = """#!/bin/sh
set -u

PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export PATH

[ "${ACTION:-}" = "mounted" ] || exit 0
[ -x /data/plugin/plugin-hub/boot-restore.sh ] || exit 0

if command -v setsid >/dev/null 2>&1; then
  setsid /data/plugin/plugin-hub/boot-restore.sh --pool-mounted >/dev/null 2>&1 </dev/null &
else
  /data/plugin/plugin-hub/boot-restore.sh --pool-mounted >/dev/null 2>&1 </dev/null &
fi
exit 0
"""

_RFC1918_NETWORKS = (
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
)


class HubError(RuntimeError):
    """Raised when a hub install, uninstall, or restore operation fails."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "",
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def _mkdir_traversable(dir_path: Path, mode: int = 0o755) -> None:
    missing: list[Path] = []
    curr = dir_path
    while not curr.exists() and not curr.is_symlink():
        missing.append(curr)
        if curr.parent == curr:
            break
        curr = curr.parent
    for new_dir in reversed(missing):
        new_dir.mkdir(mode=mode, exist_ok=True)
        try:
            os.chmod(new_dir, mode)
        except OSError:
            pass


def validate_rfc1918_ipv4_cidr(raw_cidr: Any) -> str | None:
    """Validate and canonicalize an RFC1918 IPv4 subnet CIDR (prefix /8../30)."""
    if not isinstance(raw_cidr, str):
        return None
    cleaned = raw_cidr.strip()
    if not cleaned or "/" not in cleaned or any(ch.isspace() for ch in cleaned):
        return None
    try:
        net = ipaddress.IPv4Network(cleaned, strict=False)
    except ValueError:
        return None
    if net.prefixlen < 8 or net.prefixlen > 30:
        return None
    if not any(net.subnet_of(priv) for priv in _RFC1918_NETWORKS):
        return None
    return str(net)


def _atomic_write_file_bytes(path: Path, payload: bytes, *, mode: int = 0o644) -> None:
    """Atomically write a regular file via a same-directory temp file without altering parent perms."""
    if path.is_symlink():
        raise HubError(f"Refusing symlink target path: {path}")
    _mkdir_traversable(path.parent, 0o755)
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_BINARY", 0)
    )
    tmp_path: Path | None = None
    fd: int | None = None
    try:
        for _ in range(16):
            candidate = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
            try:
                fd = os.open(str(candidate), flags, mode)
                tmp_path = candidate
                break
            except FileExistsError:
                continue
        if fd is None or tmp_path is None:
            raise OSError(f"Failed to create unique temp file for {path}")
        view = memoryview(payload)
        written = 0
        while written < len(view):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError(f"Short write while writing {tmp_path}")
            written += n
        os.fsync(fd)
        try:
            os.fchmod(fd, mode)
        except (AttributeError, OSError):
            pass
        os.close(fd)
        fd = None
        try:
            os.chmod(tmp_path, mode)
        except OSError:
            pass
        os.replace(tmp_path, path)
        tmp_path = None
        try:
            dir_fd = os.open(str(path.parent), os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _copy_owned_snapshot(src: Path, dst: Path) -> None:
    """Copy rollback data on a root-run POSIX installer, including link ownership."""
    source = src.lstat()
    if stat.S_ISDIR(source.st_mode):
        dst.mkdir(mode=0o700)
        for child in src.iterdir():
            _copy_owned_snapshot(child, dst / child.name)
    elif stat.S_ISLNK(source.st_mode):
        dst.symlink_to(os.readlink(src))
    elif stat.S_ISREG(source.st_mode):
        dst.touch(mode=0o600, exist_ok=False)
        shutil.copyfile(src, dst, follow_symlinks=False)
    else:
        raise HubError(f"Unsupported special file in rollback snapshot: {src}")
    target = dst.lstat()
    if (source.st_uid, source.st_gid) != (target.st_uid, target.st_gid):
        os.chown(dst, source.st_uid, source.st_gid, follow_symlinks=False)
    # chown can clear set-ID bits and capabilities; restore mode and xattrs last.
    shutil.copystat(src, dst, follow_symlinks=False)


def _copy_tree_or_file(src: Path, dst: Path, *, snapshot: bool) -> None:
    if snapshot and os.name == "posix" and os.geteuid() == 0:
        _copy_owned_snapshot(src, dst)
        return
    if src.is_symlink():
        dst.symlink_to(os.readlink(src), target_is_directory=src.is_dir())
        return
    if src.is_dir():
        shutil.copytree(
            src,
            dst,
            symlinks=True,
            ignore=None if snapshot else shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
        )
        if snapshot:
            return  # copytree preserves directory modes and timestamps.
        for sub_dir in (dst, *(p for p in dst.rglob("*") if p.is_dir() and not p.is_symlink())):
            try:
                os.chmod(sub_dir, 0o755)
            except OSError:
                pass
    else:
        shutil.copy2(src, dst, follow_symlinks=False)


def _remove_path(target: Path) -> None:
    if target.is_symlink() or target.is_file():
        target.unlink()
    elif target.is_dir():
        shutil.rmtree(target)


def _replace_tree_or_file(
    src: Path,
    dst: Path,
    *,
    snapshot: bool = False,
    copy_fn: Any = None,
) -> None:
    _mkdir_traversable(dst.parent, 0o755)
    # Finish the copy on the destination filesystem before touching the live path.
    stage = Path(tempfile.mkdtemp(prefix=".hub-copy-", dir=dst.parent))
    new, old = stage / "new", stage / "previous"
    retain_old = False
    try:
        (copy_fn or _copy_tree_or_file)(src, new, snapshot=snapshot)
        if (dst.exists() or dst.is_symlink()) and (
            (new.is_dir() and not new.is_symlink()) or (dst.is_dir() and not dst.is_symlink())
        ):
            os.replace(dst, old)  # A non-empty directory cannot be replaced in one rename.
            retain_old = True
        try:
            os.replace(new, dst)
        except OSError:
            if retain_old:
                try:
                    os.replace(old, dst)
                except OSError as exc:
                    raise HubError(f"Could not restore {dst}; previous copy retained at {old}") from exc
                retain_old = False
            raise
        retain_old = False
    finally:
        _remove_path(new if retain_old else stage)


def _link_or_copy_dir(target_dir: Path, link_path: Path) -> None:
    _mkdir_traversable(link_path.parent, 0o755)
    tmp_link = link_path.parent / f".{link_path.name}.tmp-{os.getpid()}-{secrets.token_hex(4)}"
    try:
        tmp_link.symlink_to(target_dir, target_is_directory=True)
    except OSError:
        _remove_path(link_path)
        shutil.copytree(
            target_dir,
            link_path,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
        )
        for item in (link_path, *(p for p in link_path.rglob("*"))):
            if item.is_symlink():
                continue
            try:
                if item.is_dir():
                    os.chmod(item, 0o755)
                elif item.is_file():
                    cur_mode = stat.S_IMODE(item.stat().st_mode)
                    os.chmod(item, 0o755 if (cur_mode & 0o111) else 0o644)
            except OSError:
                pass
        return
    try:
        os.replace(tmp_link, link_path)
    except OSError:
        try:
            _remove_path(link_path)
            os.replace(tmp_link, link_path)
        except Exception:
            tmp_link.unlink(missing_ok=True)
            raise


def _is_same_dir(path_a: Path, path_b: Path) -> bool:
    if not path_a.exists() or not path_b.exists():
        return False
    try:
        return os.path.samefile(path_a, path_b)
    except OSError:
        return path_a.resolve() == path_b.resolve()


def _read_state_file(state_file: Path) -> dict[str, Any]:
    raw = read_regular_file_bytes(state_file, max_bytes=1024 * 1024)
    parsed = json.loads(raw.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError("Plugin state root must be a JSON object")
    return parsed

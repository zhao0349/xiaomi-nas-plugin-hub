"""Provider gateway protocol and local filesystem scan/hash/verify helpers."""

from __future__ import annotations

import hashlib
import contextlib
import os
import stat
from collections.abc import Callable
from http import HTTPStatus
from pathlib import Path
from typing import Any, Protocol

from .filters import CloudProviderError, _TransferJobAborted, _match_exclusion_reason
from .io_guard import TransferIoGuard
from .private_io import (
    _open_regular_file_rb,
    _file_identity,
    _require_same_file,
)
from .security_bridge import (
    INTERNAL_STAGING_DIR_NAMES,
    PRE_HASH_115_BYTES,
    TRANSFER_CHUNK_BYTES,
    make_security_error,
)

class CloudProviderGateway(Protocol):
    """Pluggable OAuth device-flow, health probe, and resumable transfer gateway (never fakes OAuth/transfer)."""

    def verify_and_start_device_auth(self, provider_id: str, app_id: str) -> dict[str, Any]:
        """Verify candidate App ID with official OAuth device endpoint and return QR session metadata.

        Must return `{"qrCodeToken": str, "qrUrl": str, "expiresInSec": int}` or raise `CloudProviderError`
        with `reason="invalid_app_id"` or `reason="network_error"`.
        """

    def poll_device_auth(
        self,
        provider_id: str,
        app_id: str,
        qr_code_token: str,
    ) -> dict[str, Any]:
        """Poll pending device QR session.

        Returns one of:
        - `{"status": "pending"}`
        - `{"status": "expired"}`
        - `{"status": "authorized", "accountId": str, "accountName": str, "quotaUsedText": str,
            "quotaTotalText": str, "accessToken": str, "refreshToken": str}`
        or raises `CloudProviderError`.
        """

    def probe_account_health(
        self,
        provider_id: str,
        app_id: str,
        access_token: str,
    ) -> dict[str, Any]:
        """Verify active account token & App ID validity against provider API."""

    def refresh_access_token(
        self,
        provider_id: str,
        app_id: str,
        refresh_token: str,
    ) -> dict[str, str]:
        """Exchange a valid refresh token for a fresh `{accessToken, refreshToken}` pair."""

    def execute_resumable_sync(
        self,
        *,
        provider_id: str,
        app_id: str,
        access_token: str,
        direction: str,
        host_nas_dir: Path,
        cloud_path: str,
        resume_offset_bytes: int,
        partial_file_factory: Callable[[str], Path],
        progress_callback: Callable[[int, int, bool], bool],
        upload_state_factory: Callable[[str], Path] | None = None,
        io_guard: TransferIoGuard | None = None,
        verify_content: bool = False,
    ) -> dict[str, Any]:
        """Execute a real resumable upload or download batch with 64 KiB streaming buffers.

        Regular incremental uploads (verify_content=False) may fast-skip re-reading unchanged local
        files when persisted stat identity and live remote confirmation match. Callers requesting
        explicit full content verification (verify_content=True) bypass the stat cache and always
        read local file bytes.
        """


def _collect_local_regular_files(
    host_nas_dir: Path,
    *,
    filters: dict[str, Any] | None = None,
    on_excluded: Callable[[str, int, str], None] | None = None,
) -> list[tuple[str, Path, int, os.stat_result]]:
    try:
        raw_st = os.lstat(host_nas_dir)
    except FileNotFoundError as exc:
        raise make_security_error(
            "SOURCE_DIR_MISSING",
            "NAS 同步源目录不存在或已移除，请确认目录存在后再启动上传",
            int(HTTPStatus.CONFLICT),
        ) from exc
    except OSError as exc:
        raise make_security_error(
            "SOURCE_DIR_UNREADABLE",
            "无法读取 NAS 同步源目录，请检查目录权限或存储状态",
            int(HTTPStatus.CONFLICT),
        ) from exc
    if stat.S_ISLNK(raw_st.st_mode):
        raise make_security_error("SYMLINK_FORBIDDEN", "本地同步源目录存在非法符号链接")
    if not stat.S_ISDIR(raw_st.st_mode):
        raise make_security_error(
            "SOURCE_DIR_MISSING",
            "NAS 同步源路径不是目录，请重新选择目录",
            int(HTTPStatus.CONFLICT),
        )
    save_root = host_nas_dir.resolve()
    try:
        root_st = os.lstat(save_root)
    except FileNotFoundError as exc:
        raise make_security_error(
            "SOURCE_DIR_MISSING",
            "NAS 同步源目录不存在或已移除，请确认目录存在后再启动上传",
            int(HTTPStatus.CONFLICT),
        ) from exc
    except OSError as exc:
        raise make_security_error(
            "SOURCE_DIR_UNREADABLE",
            "无法读取 NAS 同步源目录，请检查目录权限或存储状态",
            int(HTTPStatus.CONFLICT),
        ) from exc
    if stat.S_ISLNK(root_st.st_mode) or not stat.S_ISDIR(root_st.st_mode):
        raise make_security_error("SYMLINK_FORBIDDEN", "本地同步源目录存在非法符号链接")

    collected: list[tuple[str, Path, int, os.stat_result]] = []

    def _walk(cur_dir: Path, rel_prefix: str) -> None:
        try:
            entries = sorted(cur_dir.iterdir(), key=lambda p: p.name)
        except FileNotFoundError as exc:
            if not rel_prefix:
                raise make_security_error(
                    "SOURCE_DIR_MISSING",
                    "NAS 同步源目录不存在或已移除，请确认目录存在后再启动上传",
                    int(HTTPStatus.CONFLICT),
                ) from exc
            raise
        except OSError as exc:
            if not rel_prefix:
                raise make_security_error(
                    "SOURCE_DIR_UNREADABLE",
                    "无法读取 NAS 同步源目录，请检查目录权限或存储状态",
                    int(HTTPStatus.CONFLICT),
                ) from exc
            raise
        for child in entries:
            name = child.name
            if name in INTERNAL_STAGING_DIR_NAMES:
                continue
            if (name.startswith(".") and (name.endswith(".part") or name.endswith(".tmp"))) or name.endswith(
                (".!qB", ".aria2")
            ):
                continue
            lst = os.lstat(child)
            if stat.S_ISLNK(lst.st_mode):
                raise make_security_error("SYMLINK_FORBIDDEN", f"拒绝同步符号链接节点: {name}")
            rel_posix = f"{rel_prefix}/{name}" if rel_prefix else name
            if stat.S_ISDIR(lst.st_mode):
                _walk(child, rel_posix)
            elif stat.S_ISREG(lst.st_mode):
                f_size = int(lst.st_size)
                excl_reason = _match_exclusion_reason(rel_posix, f_size, filters)
                if excl_reason is not None:
                    if on_excluded is not None:
                        on_excluded(rel_posix, f_size, excl_reason)
                    continue
                collected.append((rel_posix, child, f_size, lst))

    _walk(save_root, "")
    return collected


class _BoundedFileSliceReader:
    """Streams `[start_offset, start_offset + length)` from a file in <= 64 KiB chunks with O(1) memory."""

    def __init__(
        self,
        file_path: Path,
        start_offset: int,
        length: int,
        guard: TransferIoGuard | None = None,
        expected: os.stat_result | None = None,
        *,
        throttle: bool = True,
    ) -> None:
        self._guard = guard
        self._throttle = throttle
        self._fh = _open_regular_file_rb(file_path)
        self._expected = expected or os.fstat(self._fh.fileno())
        try:
            _require_same_file(os.fstat(self._fh.fileno()), self._expected)
            self._fh.seek(start_offset)
        except BaseException:
            self._fh.close()
            raise
        self._remaining = max(0, int(length))

    def __len__(self) -> int:
        return self._remaining

    def read(self, amt: int = TRANSFER_CHUNK_BYTES) -> bytes:
        if self._guard is not None and not self._guard.is_live():
            raise _TransferJobAborted()
        if self._remaining <= 0:
            return b""
        max_chunk = (
            self._guard.recommended_chunk_bytes("upload")
            if (self._throttle and self._guard is not None)
            else TRANSFER_CHUNK_BYTES
        )
        want = max_chunk if amt is None or amt < 0 else min(int(amt), max_chunk)
        want = min(want, self._remaining)
        with self._guard.upload_read() if self._guard is not None else contextlib.nullcontext():
            chunk = self._fh.read(want)
        if not chunk:
            raise CloudProviderError("local_file_changed", "本地上传文件已截短，请稍后重试")
        self._remaining -= len(chunk)
        if self._remaining == 0:
            _require_same_file(os.fstat(self._fh.fileno()), self._expected)
        if self._throttle and self._guard is not None:
            self._guard.pace_upload(len(chunk))
        return chunk

    def close(self) -> None:
        self._fh.close()

    def __enter__(self) -> "_BoundedFileSliceReader":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()


def _compute_file_sha1_and_pre128k_upper(file_path: Path, guard: TransferIoGuard | None = None, expected: os.stat_result | None = None) -> tuple[str, str]:
    full_sha1 = hashlib.sha1()
    pre_sha1 = hashlib.sha1()
    pre_remaining = PRE_HASH_115_BYTES
    with guard.upload_read() if guard is not None else contextlib.nullcontext(), _open_regular_file_rb(file_path) as fh:
        initial = expected or os.fstat(fh.fileno())
        _require_same_file(os.fstat(fh.fileno()), initial)
        while True:
            if guard is not None and not guard.is_live():
                raise _TransferJobAborted()
            buf = fh.read(TRANSFER_CHUNK_BYTES)
            if not buf:
                break
            full_sha1.update(buf)
            if pre_remaining > 0:
                take = min(len(buf), pre_remaining)
                pre_sha1.update(buf[:take])
                pre_remaining -= take
        _require_same_file(os.fstat(fh.fileno()), initial)
    return full_sha1.hexdigest().upper(), pre_sha1.hexdigest().upper()


def _compute_range_sha1_upper(file_path: Path, start_inclusive: int, end_inclusive: int, guard: TransferIoGuard | None = None, expected: os.stat_result | None = None) -> str:
    if start_inclusive < 0 or end_inclusive < start_inclusive:
        raise CloudProviderError("provider_error", "115 二次签名挑战区间非法")
    length = end_inclusive - start_inclusive + 1
    digest = hashlib.sha1()
    with _BoundedFileSliceReader(file_path, start_inclusive, length, guard, expected, throttle=False) as reader:
        while True:
            buf = reader.read(TRANSFER_CHUNK_BYTES)
            if not buf:
                break
            digest.update(buf)
    return digest.hexdigest().upper()


def _validate_safe_remote_entry_name(raw_name: str) -> str:
    if (
        not isinstance(raw_name, str)
        or not raw_name
        or not raw_name.strip()
        or "\x00" in raw_name
        or "/" in raw_name
        or "\\" in raw_name
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_name)
        or raw_name in (".", "..")
    ):
        raise make_security_error("CLOUD_PATH_TRAVERSAL_DENIED", f"远端文件或目录名称非法: {raw_name!r}")
    if raw_name in INTERNAL_STAGING_DIR_NAMES or (raw_name.startswith((".115sync.", ".aliyundrivesync.")) and raw_name.endswith(".part")):
        raise make_security_error("CLOUD_RESERVED_LOCAL_NAME", f"云端条目使用本地插件保留名称: {raw_name!r}")
    return raw_name


def _prepare_safe_dest_path(save_root: Path, rel_posix: str, *, create_dirs: bool = True) -> Path:
    rel_obj = Path(rel_posix)
    if rel_obj.is_absolute() or ".." in rel_obj.parts or not rel_obj.parts:
        raise make_security_error("CLOUD_PATH_TRAVERSAL_DENIED", "远端文件路径包含越权路径段")
    walk_dir = save_root
    for seg in rel_obj.parts[:-1]:
        walk_dir = walk_dir / seg
        if walk_dir.exists() or walk_dir.is_symlink():
            st_dir = os.lstat(walk_dir)
            if stat.S_ISLNK(st_dir.st_mode):
                raise make_security_error("SYMLINK_FORBIDDEN", "目标子目录包含非法符号链接")
            if not stat.S_ISDIR(st_dir.st_mode):
                raise make_security_error(
                    "CLOUD_PATH_CONFLICT",
                    f"目标父目录 {seg!r} 与现有本地文件冲突",
                    int(HTTPStatus.CONFLICT),
                )
        elif create_dirs:
            created_here = False
            try:
                walk_dir.mkdir(mode=0o755)
                created_here = True
            except FileExistsError:
                pass
            st_created = os.lstat(walk_dir)
            if stat.S_ISLNK(st_created.st_mode) or not stat.S_ISDIR(st_created.st_mode):
                raise make_security_error("SYMLINK_FORBIDDEN", "目标子目录包含非法符号链接")
            if created_here:
                try:
                    os.chmod(walk_dir, 0o755)
                except OSError:
                    pass
    dest_file = walk_dir / rel_obj.parts[-1]
    if dest_file.exists() or dest_file.is_symlink():
        st_dest = os.lstat(dest_file)
        if stat.S_ISLNK(st_dest.st_mode):
            raise make_security_error("SYMLINK_FORBIDDEN", "目标文件包含非法符号链接")
        if stat.S_ISDIR(st_dest.st_mode):
            raise make_security_error(
                "CLOUD_PATH_CONFLICT",
                f"目标文件 {rel_posix!r} 与现有本地目录冲突",
                int(HTTPStatus.CONFLICT),
            )
    return dest_file


def _validate_download_manifest_targets(
    save_root: Path,
    remote_entries: list[dict[str, Any]],
    remote_folders: set[str],
) -> None:
    seen_files: set[str] = set()
    seen_dest_keys: dict[str, str] = {}
    seen_win_keys: dict[str, str] = {}
    for entry in remote_entries:
        rel_posix = str(entry["relPosix"])
        if rel_posix in seen_files:
            raise make_security_error(
                "CLOUD_PATH_CONFLICT",
                f"云端目录存在重名文件冲突，无法安全下载到同一本地路径: {rel_posix!r}",
                int(HTTPStatus.CONFLICT),
            )
        if rel_posix in remote_folders:
            raise make_security_error(
                "CLOUD_PATH_CONFLICT",
                f"云端文件与同名目录冲突，无法同时落盘: {rel_posix!r}",
                int(HTTPStatus.CONFLICT),
            )
        seen_files.add(rel_posix)

    for rel_path in list(seen_files) + list(remote_folders):
        parts = rel_path.split("/")
        for i in range(1, len(parts)):
            anc = "/".join(parts[:i])
            if anc in seen_files:
                raise make_security_error(
                    "CLOUD_PATH_CONFLICT",
                    f"云端路径 {rel_path!r} 的上级路径与同名文件 {anc!r} 冲突",
                    int(HTTPStatus.CONFLICT),
                )

    for entry in remote_entries:
        rel_posix = str(entry["relPosix"])
        dest_file = _prepare_safe_dest_path(save_root, rel_posix, create_dirs=False)
        dest_key = os.path.normcase(os.path.abspath(os.fspath(dest_file)))
        prev_rel = seen_dest_keys.get(dest_key)
        if prev_rel is not None:
            raise make_security_error(
                "CLOUD_PATH_CONFLICT",
                f"云端条目 {prev_rel!r} 与 {rel_posix!r} 映射到同一本地目标路径，已拒绝覆盖下载",
                int(HTTPStatus.CONFLICT),
            )
        seen_dest_keys[dest_key] = rel_posix
        if os.name == "nt":
            win_key = "/".join(seg.rstrip(" .").lower() for seg in Path(rel_posix).parts)
            prev_win = seen_win_keys.get(win_key)
            if prev_win is not None:
                raise make_security_error(
                    "CLOUD_PATH_CONFLICT",
                    f"云端条目 {prev_win!r} 与 {rel_posix!r} 在当前文件系统映射到同一目标路径，已拒绝覆盖下载",
                    int(HTTPStatus.CONFLICT),
                )
            seen_win_keys[win_key] = rel_posix


def _verify_downloaded_local_file(
    dest_file: Path,
    *,
    expected_size: int,
    expected_sha1_lower: str,
    recorded_stat: Any,
    is_live: Callable[[], bool] | None = None,
) -> bool:
    try:
        lst = os.lstat(dest_file)
    except OSError:
        return False
    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
        return False
    if int(lst.st_size) != int(expected_size):
        return False
    cur_stat = [int(lst.st_size), int(lst.st_mtime_ns), int(lst.st_ino)]
    stat_matches = False
    if isinstance(recorded_stat, list) and len(recorded_stat) == 3:
        try:
            stat_matches = cur_stat == [
                int(recorded_stat[0]),
                int(recorded_stat[1]),
                int(recorded_stat[2]),
            ]
        except (TypeError, ValueError):
            stat_matches = False
    if not expected_sha1_lower:
        return stat_matches
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    if hasattr(os, "O_BINARY"):
        flags |= getattr(os, "O_BINARY")
    try:
        fd = os.open(dest_file, flags)
    except OSError:
        return False
    try:
        fst = os.fstat(fd)
        if (
            not stat.S_ISREG(fst.st_mode)
            or int(fst.st_size) != int(expected_size)
            or int(fst.st_ino) != int(lst.st_ino)
        ):
            return False
        hasher = hashlib.sha1()
        remaining = int(expected_size)
        while remaining > 0:
            if is_live is not None and not is_live():
                return False
            chunk = os.read(fd, min(TRANSFER_CHUNK_BYTES, remaining))
            if not chunk:
                return False
            hasher.update(chunk)
            remaining -= len(chunk)
        return (_file_identity(os.fstat(fd)) == _file_identity(lst)
                and _file_identity(os.lstat(dest_file)) == _file_identity(lst)
                and hasher.hexdigest().lower() == expected_sha1_lower.lower())
    except OSError:
        return False
    finally:
        os.close(fd)

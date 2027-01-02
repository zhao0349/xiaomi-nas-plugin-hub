"""Bounded private JSON/journal IO, file identity verification, and atomic publish."""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import re
import stat
from http import HTTPStatus
from collections.abc import Callable
from pathlib import Path
from typing import Any, BinaryIO

from .filters import CloudProviderError
from .security_bridge import (
    TRANSFER_CHUNK_BYTES,
    _cs_log,
    atomic_write_private_bytes,
    ensure_private_dir,
    make_security_error,
    read_private_json,
)

def _encode_bounded_private_json(payload: Any, *, max_bytes: int) -> bytes:
    encoded = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    if len(encoded) > max_bytes:
        raise make_security_error(
            "FILE_TOO_LARGE",
            "云同步状态元数据序列化体积超出安全读写上限",
            int(HTTPStatus.BAD_REQUEST),
        )
    return encoded


def _write_bounded_private_json(path: Path, payload: Any, *, max_bytes: int) -> None:
    encoded = _encode_bounded_private_json(payload, max_bytes=max_bytes)
    atomic_write_private_bytes(path, encoded, mode=0o600)


def _append_bounded_private_bytes(
    path: Path,
    payload: bytes,
    *,
    max_bytes: int,
    mode: int = 0o600,
) -> int:
    """Safely append bytes to a private regular file (0600) with O_NOFOLLOW, size cap, and fsync."""
    if len(payload) > max_bytes:
        raise make_security_error(
            "FILE_TOO_LARGE",
            "云同步状态元数据序列化体积超出安全读写上限",
            int(HTTPStatus.BAD_REQUEST),
        )
    ensure_private_dir(path.parent, mode=0o700)
    try:
        existing = os.lstat(path)
        if stat.S_ISLNK(existing.st_mode) or not stat.S_ISREG(existing.st_mode):
            raise make_security_error(
                "UNSAFE_TARGET_FILE",
                "拒绝向符号链接或非常规文件追加状态日志",
            )
        if os.name != "nt" and existing.st_nlink != 1:
            raise make_security_error(
                "HARDLINK_FILE_DENIED",
                "拒绝向存在额外硬链接的敏感文件追加状态日志",
            )
    except FileNotFoundError:
        pass

    flags = (
        os.O_RDWR
        | os.O_CREAT
        | os.O_APPEND
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    if hasattr(os, "O_BINARY"):
        flags |= getattr(os, "O_BINARY")
    fd = os.open(path, flags, mode)
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise make_security_error("NON_REGULAR_FILE", "文件描述符不是常规文件")
        if os.name != "nt" and fst.st_nlink != 1:
            raise make_security_error("HARDLINK_FILE_DENIED", "拒绝向存在额外硬链接的敏感文件追加状态日志")
        if os.name != "nt" and hasattr(os, "fchmod") and stat.S_IMODE(fst.st_mode) != mode:
            os.fchmod(fd, mode)
        prefix = b""
        if fst.st_size > 0:
            if hasattr(os, "pread"):
                last_byte = os.pread(fd, 1, fst.st_size - 1)
            else:
                os.lseek(fd, fst.st_size - 1, os.SEEK_SET)
                last_byte = os.read(fd, 1)
            if last_byte != b"\n":
                prefix = b"\n"
        to_write = prefix + payload
        if fst.st_size + len(to_write) > max_bytes:
            raise make_security_error(
                "FILE_TOO_LARGE",
                "云同步状态元数据序列化体积超出安全读写上限",
                int(HTTPStatus.BAD_REQUEST),
            )
        written = 0
        while written < len(to_write):
            n = os.write(fd, to_write[written:])
            if n <= 0:
                raise OSError("short write while appending private journal file")
            written += n
        os.fsync(fd)
        return int(fst.st_size + len(to_write))
    finally:
        os.close(fd)


def _apply_ledger_journal_op(
    op_item: Any,
    completed_files: dict[str, dict[str, Any]],
) -> None:
    if isinstance(op_item, (list, tuple)) and len(op_item) >= 2:
        op = op_item[0]
        key = op_item[1]
        if op == "set" and len(op_item) >= 3 and isinstance(key, str) and isinstance(op_item[2], dict):
            completed_files[key] = dict(op_item[2])
        elif op == "del" and isinstance(key, str):
            completed_files.pop(key, None)
    elif isinstance(op_item, dict):
        op = op_item.get("op")
        key = op_item.get("k")
        if op == "set" and isinstance(key, str) and isinstance(op_item.get("v"), dict):
            completed_files[key] = dict(op_item["v"])
        elif op == "del" and isinstance(key, str):
            completed_files.pop(key, None)


def _journal_has_truncated_tail(raw_bytes: bytes) -> bool:
    """Return True if the last non-empty line in a ledger journal is truncated or invalid JSON."""
    if not raw_bytes:
        return False
    raw_lines = raw_bytes.split(b"\n")
    non_empty_indices = [idx for idx, line in enumerate(raw_lines) if line.strip()]
    if not non_empty_indices:
        return False
    last_line = raw_lines[non_empty_indices[-1]]
    try:
        json.loads(last_line.decode("utf-8"))
        return False
    except (UnicodeDecodeError, json.JSONDecodeError):
        return True


def _replay_transfer_ledger_journal(
    raw_bytes: bytes,
    completed_files: dict[str, dict[str, Any]],
) -> None:
    """Replay NDJSON delta entries onto `completed_files`, ignoring a truncated trailing line."""
    if not raw_bytes:
        return
    raw_lines = raw_bytes.split(b"\n")
    non_empty_indices = [idx for idx, line in enumerate(raw_lines) if line.strip()]
    if not non_empty_indices:
        return
    last_non_empty = non_empty_indices[-1]
    for idx in non_empty_indices:
        raw_line = raw_lines[idx]
        try:
            parsed = json.loads(raw_line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            if idx == last_non_empty:
                # Unclean shutdown mid-append can leave a truncated trailing line; ignore it safely.
                break
            raise make_security_error(
                "CORRUPTED_STATE_JSON",
                "云同步增量日志中间记录损坏，系统已拒绝静默跳过",
                int(HTTPStatus.INTERNAL_SERVER_ERROR),
            ) from exc
        if isinstance(parsed, dict):
            if isinstance(parsed.get("ops"), list):
                for op_item in parsed["ops"]:
                    _apply_ledger_journal_op(op_item, completed_files)
            else:
                _apply_ledger_journal_op(parsed, completed_files)
        elif isinstance(parsed, list):
            for op_item in parsed:
                _apply_ledger_journal_op(op_item, completed_files)


def _read_bounded_private_json(path: Path, *, default: Any = None, max_bytes: int) -> Any:
    return read_private_json(path, default=default, max_bytes=max_bytes)


def _ledger_shard_index(rel_posix: str) -> int:
    return hashlib.sha1(rel_posix.encode("utf-8")).digest()[0] & 0x0F


def _ledger_shard_key(shard_idx: int) -> str:
    return f"__transfer_ledger_s{shard_idx:02x}__"


def _open_regular_file_rb(file_path: Path) -> BinaryIO:
    if file_path.is_symlink():
        raise make_security_error("SYMLINK_FORBIDDEN", "拒绝读取符号链接文件")
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        fd = os.open(file_path, flags)
    except OSError as exc:
        if exc.errno == getattr(errno, "ELOOP", -1):
            raise make_security_error("SYMLINK_FORBIDDEN", "拒绝读取符号链接文件") from exc
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise make_security_error("NON_REGULAR_FILE", "目标不是常规文件")
        return os.fdopen(fd, "rb")
    except Exception:
        os.close(fd)
        raise


_SHA1_HEX_RE = re.compile(r"^[0-9A-Fa-f]{40}$")


def _file_identity(st: os.stat_result) -> tuple[int, int, int, int, int]:
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _file_identity_fields(st: os.stat_result) -> dict[str, int]:
    st_dev, st_ino, st_size, st_mtime_ns, st_ctime_ns = _file_identity(st)
    return {
        "st_dev": int(st_dev),
        "st_ino": int(st_ino),
        "st_size": int(st_size),
        "st_mtime_ns": int(st_mtime_ns),
        "st_ctime_ns": int(st_ctime_ns),
    }


def _record_matches_file_identity(record: dict[str, Any], st: os.stat_result) -> bool:
    st_dev, st_ino, st_size, st_mtime_ns, st_ctime_ns = _file_identity(st)
    for key, want in (
        ("st_dev", int(st_dev)),
        ("st_ino", int(st_ino)),
        ("st_size", int(st_size)),
        ("st_mtime_ns", int(st_mtime_ns)),
        ("st_ctime_ns", int(st_ctime_ns)),
    ):
        val = record.get(key)
        if not isinstance(val, int) or isinstance(val, bool) or val != want:
            return False
    return True


def _valid_sha1_upper(raw: Any) -> str:
    text = str(raw or "").strip()
    return text.upper() if _SHA1_HEX_RE.fullmatch(text) else ""


def _confirm_remote_upload_entry(
    dir_idx: dict[str, Any],
    done_rec: dict[str, Any],
    leaf_name: str,
    file_size: int,
    expected_sha1: str,
) -> bool:
    saved_fid = str(done_rec.get("remoteFileId") or "").strip()
    if saved_fid:
        matched_by_id = dir_idx["by_fid"].get(saved_fid)
        return (
            isinstance(matched_by_id, dict)
            and matched_by_id["size"] == file_size
            and (not matched_by_id["sha1"] or matched_by_id["sha1"] == expected_sha1)
        )
    for r_item in dir_idx["by_name"].get(leaf_name, ()):
        if (
            r_item["size"] == file_size
            and (not r_item["sha1"] or r_item["sha1"] == expected_sha1)
        ):
            return True
    return False


def _require_same_file(st: os.stat_result, expected: os.stat_result) -> None:
    if not stat.S_ISREG(st.st_mode) or _file_identity(st) != _file_identity(expected):
        raise CloudProviderError("local_file_changed", "本地文件在同步期间发生变化，请稍后重试")


def _require_same_file_path(file_path: Path, expected: os.stat_result) -> None:
    try:
        current_st = os.lstat(file_path)
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise CloudProviderError("local_file_changed", "本地文件在同步期间发生变化，请稍后重试") from exc
    _require_same_file(current_st, expected)


def _verify_part(
    part: BinaryIO, expected_size: int, expected_sha1_lower: str, is_live: Callable[[], bool]
) -> os.stat_result | None:
    initial = os.fstat(part.fileno())
    hasher = hashlib.sha1()
    verified_len = 0
    while True:
        if not is_live():
            return None
        buf = part.read(TRANSFER_CHUNK_BYTES)
        if not buf:
            break
        hasher.update(buf)
        verified_len += len(buf)
    _require_same_file(os.fstat(part.fileno()), initial)
    if verified_len != expected_size:
        raise CloudProviderError("network_error", f"下载文件大小不完整 ({verified_len}/{expected_size} B)，已保留断点供后续重试")
    if expected_sha1_lower and hasher.hexdigest().lower() != expected_sha1_lower:
        raise CloudProviderError("network_error", "下载文件 SHA-1 完整性校验不一致")
    return initial


def _publish_download(
    part: BinaryIO, part_path: Path, dest_file: Path, verified: os.stat_result,
    owner_ids: tuple[int, int] | None, *, provider_id: str = "",
) -> None:
    fd = part.fileno()
    _require_same_file(os.fstat(fd), verified)
    _require_same_file(os.lstat(part_path), verified)
    if dest_file.is_symlink():
        raise make_security_error("SYMLINK_FORBIDDEN", "目标文件被替换为非法符号链接")
    # Verify and publish while the part is still private; only the complete file
    # acquires the owner's public download mode. Own chmod/chown no longer alter
    # ctime before the last integrity check.
    os.fsync(fd)
    _require_same_file(os.lstat(part_path), verified)
    os.replace(part_path, dest_file)
    try:
        if owner_ids is not None:
            os.fchown(fd, *owner_ids)
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o644)
        else:
            os.chmod(dest_file, 0o644)
    except OSError as exc:
        # The complete bytes are in place, but the final access mode is not
        # established. Do not report completion; retain the transfer ledger so
        # the ordinary retry path revalidates and publishes with correct access.
        raise make_security_error(
            "DOWNLOAD_PUBLISHED_PERMISSIONS_FAILED",
            "完整下载文件已发布，但权限设置失败，请检查数据池权限后重试",
            int(HTTPStatus.CONFLICT),
        ) from exc
    if os.name == "posix":
        # The rename has already committed. A filesystem that cannot sync
        # directories must not make the caller treat it as an uncommitted part.
        try:
            dfd = os.open(dest_file.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError as exc:
            _cs_log(provider_id, logging.WARNING, "download_directory_sync_failed",
                    exc_type=type(exc).__name__, errno=exc.errno)

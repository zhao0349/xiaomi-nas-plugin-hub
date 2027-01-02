"""Shared safe atomic I/O and formatting helpers for structured backup modules."""

from __future__ import annotations

import csv
import errno
import hashlib
import http.client
import io
import json
import math
import os
import re
import stat as _stat
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, BinaryIO
from collections.abc import Callable, Iterator

from auth import MiCloudError
from drive import _apply_mtime, _ensure_staging_dir
from gallery import (
    TaskCancelledError,
    _apply_owner_mode,
    _choose_copy_path,
    _file_sha1,
    _publish_verified_file,
)
from shared.plugin_runtime.security import (
    FORBIDDEN_CONTROL_OR_INVISIBLE_NAME_RE,
    DataPoolSandbox,
    SecurityBoundaryError,
    validate_subfolder_name,
)
from paths import (
    RESERVED_HIDDEN_PREFIXES,
    is_reserved_internal_dir_name,
    _drive_device_name,
    _is_windows_reserved_name,
    _safe_local_datetime_from_ms,
    sanitize_id_segment,
)

_WINDOWS_ILLEGAL_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
_PHONE_CLEAN_RE = re.compile(r"[\s\-().\u00a0]+")
_NON_DIGIT_PLUS_RE = re.compile(r"[^\d+]")
_CSV_SAFE_INTL_PHONE_RE = re.compile(r"^\+\d+$")
_CSV_SAFE_NEG_NUM_RE = re.compile(r"^-\d+(?:\.\d+)?$")
MAX_STRUCTURED_JSON_BYTES = 64 * 1024 * 1024


def safe_int(val: Any, default: int = 0) -> int:
    """Parse ints from int/float/bool/numeric strings without raising."""
    if val is None or isinstance(val, bool):
        return default
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return int(val) if math.isfinite(val) else default
    text = str(val).strip()
    if not text:
        return default
    try:
        return int(text)
    except ValueError:
        try:
            fv = float(text)
            return int(fv) if math.isfinite(fv) else default
        except ValueError:
            return default


def safe_bool(val: Any, default: bool = False) -> bool:
    """Parse booleans safely (e.g., string `"false"` evaluates to `False`)."""
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val) if (not isinstance(val, float) or math.isfinite(val)) else default
    text = str(val).strip().lower()
    if text in ("true", "1", "yes", "y", "on"):
        return True
    if text in ("false", "0", "no", "n", "off", ""):
        return False
    return default


def parse_optional_strict_bool(val: Any, *, field_name: str = "分页标志") -> bool | None:
    """Parse an optional pagination boolean strictly; raise PAGINATION_INCOMPLETE on malformed values."""
    if val is None:
        return None
    if isinstance(val, bool):
        return val
    if isinstance(val, int):
        if val == 0:
            return False
        if val == 1:
            return True
        raise MiCloudError("PAGINATION_INCOMPLETE", f"云端响应的{field_name}字段值无效，已中止覆盖", 502)
    if isinstance(val, str):
        text = val.strip().lower()
        if text in ("true", "1"):
            return True
        if text in ("false", "0"):
            return False
    raise MiCloudError("PAGINATION_INCOMPLETE", f"云端响应的{field_name}字段类型无效，已中止覆盖", 502)


def iter_stream_chunks_checked(
    resp: Any,
    *,
    max_bytes: int,
    cancel_event: threading.Event | None = None,
    too_large_code: str = "STREAM_TOO_LARGE",
    too_large_msg: str = "响应内容超过允许的大小上限",
    incomplete_code: str = "STREAM_INCOMPLETE",
    incomplete_msg: str = "响应传输被截断或不完整，已拒绝覆盖本地备份",
) -> Iterator[bytes]:
    """Read a complete, non-range HTTP stream and verify its length where known."""
    if int(getattr(resp, "status", 200)) == 206:
        raise MiCloudError(incomplete_code, f"{incomplete_msg}（HTTP 206）", 502)

    headers = getattr(resp, "headers", None)
    expected_len: int | None = None
    if headers is not None:
        get_hdr = getattr(headers, "get", None)
        if callable(get_hdr):
            ce = str(get_hdr("Content-Encoding") or get_hdr("content-encoding") or "").strip().lower()
            te = str(get_hdr("Transfer-Encoding") or get_hdr("transfer-encoding") or "").strip().lower()
            content_range = get_hdr("Content-Range")
            if content_range is None:
                content_range = get_hdr("content-range")
            if content_range is not None:
                raise MiCloudError(incomplete_code, f"{incomplete_msg}（意外的 Content-Range）", 502)

            raw_cl = get_hdr("Content-Length")
            if raw_cl is None:
                raw_cl = get_hdr("content-length")
            if raw_cl is not None and (not ce or ce == "identity") and "chunked" not in te:
                cl_text = str(raw_cl).strip()
                if not cl_text.isascii() or not cl_text.isdigit():
                    raise MiCloudError(incomplete_code, f"{incomplete_msg}（Content-Length 无效）", 502)
                try:
                    expected_len = int(cl_text)
                except ValueError as exc:
                    raise MiCloudError(incomplete_code, f"{incomplete_msg}（Content-Length 无效）", 502) from exc
                if expected_len > max_bytes:
                    raise MiCloudError(too_large_code, too_large_msg, 502)

    total = 0
    try:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise TaskCancelledError("任务已停止")
            chunk = resp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise MiCloudError(too_large_code, too_large_msg, 502)
            yield chunk
    except TaskCancelledError:
        raise
    except (http.client.IncompleteRead, OSError) as exc:
        raise MiCloudError(incomplete_code, incomplete_msg, 502) from exc

    if expected_len is not None and total != expected_len:
        raise MiCloudError(
            incomplete_code,
            f"{incomplete_msg}（期望 {expected_len} 字节，实际接收 {total} 字节）",
            502,
        )


def read_stream_bytes_checked(resp: Any, **limits: Any) -> bytes:
    """Buffer small structured responses; binary downloads consume the checked iterator directly."""
    return b"".join(iter_stream_chunks_checked(resp, **limits))


def validate_existing_archive_payload(
    existing_raw: Any,
    *,
    list_key: str,
    logical_path: str,
) -> list[dict[str, Any]]:
    """Validate an existing structured master archive JSON payload before merging."""
    if not isinstance(existing_raw, dict) or not isinstance(existing_raw.get(list_key), list):
        raise MiCloudError(
            "STRUCTURED_ARCHIVE_CORRUPT",
            f"本地归档 JSON 结构异常，已中止覆盖以保护历史数据：{logical_path}",
            500,
        )
    items = existing_raw[list_key]
    for elem in items:
        if not isinstance(elem, dict):
            raise MiCloudError(
                "STRUCTURED_ARCHIVE_CORRUPT",
                f"本地归档 JSON 含非对象记录元素，已中止覆盖以保护历史数据：{logical_path}",
                500,
            )
    if "count" in existing_raw:
        cnt = existing_raw.get("count")
        if not isinstance(cnt, int) or isinstance(cnt, bool) or cnt < 0 or cnt != len(items):
            raise MiCloudError(
                "STRUCTURED_ARCHIVE_CORRUPT",
                f"本地归档 JSON 计数与实际记录数不一致，已中止覆盖以保护历史数据：{logical_path}",
                500,
            )
    return items


def _assert_regular_or_missing(path: Path, *, unsafe_error: MiCloudError | None = None) -> bool:
    """Return True if path exists and is a regular non-symlink file; raise if symlink/dir."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    if not _stat.S_ISREG(st.st_mode):
        raise (unsafe_error or MiCloudError("STRUCTURED_TARGET_UNSAFE", "目标路径为符号链接或非普通文件，已拒绝写入", 400))
    return True


@contextmanager
def open_regular_read(
    path: Path, *, unsafe_error: MiCloudError
) -> Iterator[tuple[BinaryIO, os.stat_result] | None]:
    """Read an existing regular file without following symlinks or blocking on a FIFO.

    Only absence before opening yields None; errors during inspection or reading
    remain errors. One descriptor is owned and closed here, even on failure.
    """
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(path), flags) if _assert_regular_or_missing(path, unsafe_error=unsafe_error) else None
    except FileNotFoundError:
        fd = None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise unsafe_error from exc
        raise
    if fd is None:
        yield None
        return
    try:
        st = os.fstat(fd)
        if not _stat.S_ISREG(st.st_mode):
            raise unsafe_error
        with os.fdopen(fd, "rb", closefd=False) as stream:
            yield stream, st
    finally:
        os.close(fd)


def assert_structured_json_within_limit(
    data: bytes,
    logical_path: str,
    max_bytes: int | None = None,
) -> None:
    """Enforce symmetric read/write capacity limit for structured JSON archives."""
    limit = MAX_STRUCTURED_JSON_BYTES if max_bytes is None else int(max_bytes)
    if len(data) > limit:
        raise MiCloudError(
            "STRUCTURED_ARCHIVE_TOO_LARGE",
            f"归档 JSON 大小（{len(data)} 字节）超过单文件容量上限（{limit} 字节），已中止发布以保留原有备份；"
            f"请先手工完整备份原任务目录后新建或切换至独立空目标目录（若云端当前数据本身已超过上限，仅移走旧文件无法解决）：{logical_path}",
            400,
        )


def atomic_write_bytes_file(
    sandbox: DataPoolSandbox,
    logical_path: str,
    data: bytes,
    *,
    cancel_event: threading.Event | None = None,
    overwrite: bool = True,
    mtime_ms: int = 0,
    before_commit_hook: Callable[[Path], None] | None = None,
) -> tuple[Path, int, str]:
    """Atomically write bytes via `.xmhub-staging` inside `DataPoolSandbox`."""
    if cancel_event is not None and cancel_event.is_set():
        raise TaskCancelledError("任务已停止")
    norm_logical, host_path = sandbox.normalize_logical_and_host_path(logical_path)
    _assert_regular_or_missing(host_path)
    parent_logical = norm_logical.rsplit("/", 1)[0]
    sandbox.ensure_host_dir(parent_logical, validate_new_segments=False)
    owner_ids = sandbox.data_owner_ids()
    staging_dir = _ensure_staging_dir(host_path.parent, owner_ids)
    fd, tmp_name = tempfile.mkstemp(prefix=".xmhub-struct-", suffix=".drive.tmp", dir=staging_dir)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as wf:
            wf.write(data)
            wf.flush()
        if os.lstat(tmp_path).st_size != len(data):
            raise MiCloudError("STRUCTURED_WRITE_INCOMPLETE", "暂存文件写入长度校验失败，已中止覆盖", 500)
        _apply_mtime(tmp_path, int(mtime_ms or 0))
        _apply_owner_mode(tmp_path, owner_ids, is_dir=False)
        if cancel_event is not None and cancel_event.is_set():
            raise TaskCancelledError("任务已停止")
        if before_commit_hook is not None:
            before_commit_hook(host_path)
        _publish_verified_file(tmp_path, host_path, owner_ids, cancel_event, overwrite=overwrite)
    finally:
        tmp_path.unlink(missing_ok=True)
        try:
            if staging_dir.is_dir() and not any(staging_dir.iterdir()):
                staging_dir.rmdir()
        except OSError:
            pass
    return host_path, len(data), hashlib.sha1(data).hexdigest()


def atomic_write_text_file(
    sandbox: DataPoolSandbox,
    logical_path: str,
    text: str,
    *,
    encoding: str = "utf-8",
    cancel_event: threading.Event | None = None,
    overwrite: bool = True,
    mtime_ms: int = 0,
) -> tuple[Path, int, str]:
    return atomic_write_bytes_file(
        sandbox,
        logical_path,
        text.encode(encoding),
        cancel_event=cancel_event,
        overwrite=overwrite,
        mtime_ms=mtime_ms,
    )


def write_structured_for_repair(
    sandbox: DataPoolSandbox,
    target_logical: str,
    data: bytes,
    *,
    item_id: str,
    repair_mode: str,
    cancel_event: threading.Event | None = None,
    mtime_ms: int = 0,
    before_commit_hook: Callable[[Path], None] | None = None,
    path_allowed: Callable[[Path], bool] | None = None,
) -> dict[str, Any]:
    """Commit regenerated structured archive bytes honoring redownload/overwrite/copy rules."""
    if cancel_event is not None and cancel_event.is_set():
        raise TaskCancelledError("任务已停止")
    norm_logical, target_host = sandbox.normalize_logical_and_host_path(target_logical)
    data_sha1 = hashlib.sha1(data).hexdigest()

    if repair_mode in ("redownload", "overwrite") and path_allowed is not None and not path_allowed(target_host):
        raise MiCloudError(
            "SHARED_LEGACY_PATH_CONFLICT",
            "目标路径与旧账本中的其他备份条目共用，已拒绝就地覆盖；请选择另存副本或先运行一次全量同步分离文件",
            409,
        )

    if repair_mode == "redownload":
        if _assert_regular_or_missing(target_host):
            if _file_sha1(target_host) == data_sha1:
                return {
                    "status": "skipped_duplicate",
                    "path": target_host,
                    "bytes": 0,
                    "fileSize": len(data),
                    "sha1": data_sha1,
                    "diskSha1": data_sha1,
                    "fileName": target_host.name,
                }
            raise MiCloudError(
                "REPAIR_TARGET_EXISTS",
                "目标文件已存在且内容不一致，已拒绝静默覆盖，请重新校验后选择覆盖或另存副本",
                409,
            )
        written_path, size, sha = atomic_write_bytes_file(
            sandbox,
            norm_logical,
            data,
            cancel_event=cancel_event,
            overwrite=False,
            mtime_ms=mtime_ms,
        )
    elif repair_mode == "copy":
        copy_host = _choose_copy_path(target_host, item_id, path_allowed=path_allowed)
        parent_logical = norm_logical.rsplit("/", 1)[0]
        copy_logical = f"{parent_logical}/{copy_host.name}"
        written_path, size, sha = atomic_write_bytes_file(
            sandbox,
            copy_logical,
            data,
            cancel_event=cancel_event,
            overwrite=False,
            mtime_ms=mtime_ms,
        )
    else:
        written_path, size, sha = atomic_write_bytes_file(
            sandbox,
            norm_logical,
            data,
            cancel_event=cancel_event,
            overwrite=True,
            mtime_ms=mtime_ms,
            before_commit_hook=before_commit_hook,
        )

    return {
        "status": "downloaded",
        "path": written_path,
        "bytes": size,
        "fileSize": size,
        "sha1": sha,
        "diskSha1": sha,
        "fileName": written_path.name,
    }


def read_existing_json_file(
    sandbox: DataPoolSandbox,
    logical_path: str,
    max_bytes: int | None = None,
    *,
    digest_update: Callable[[bytes], None] | None = None,
) -> Any | None:
    """Safely read an existing regular JSON file inside `DataPoolSandbox`.

    Returns `None` ONLY when the file does not exist. Symlinks, non-regular files,
    oversized files, unreadable files, JSON `null`, and malformed JSON raise
    `MiCloudError` so append-only archives never silently wipe local history.
    """
    limit = MAX_STRUCTURED_JSON_BYTES if max_bytes is None else int(max_bytes)
    _, host_path = sandbox.normalize_logical_and_host_path(logical_path)
    unsafe = MiCloudError(
        "STRUCTURED_ARCHIVE_INVALID", f"本地归档路径为符号链接或非普通文件，已中止覆盖：{logical_path}", 400
    )
    too_large = MiCloudError(
        "STRUCTURED_ARCHIVE_TOO_LARGE",
        f"本地归档文件超过单文件大小上限（{limit} 字节），已原样保留未覆盖；"
        f"请先手工完整备份原任务目录后新建或切换至独立空目标目录（若云端当前数据本身已超过上限，仅移走旧文件无法解决）：{logical_path}",
        400,
    )
    try:
        with open_regular_read(host_path, unsafe_error=unsafe) as opened:
            if opened is None:
                return None
            rf, st = opened
            if st.st_size > limit:
                raise too_large
            if st.st_size <= 0:
                raise MiCloudError("STRUCTURED_ARCHIVE_CORRUPT", f"本地归档 JSON 为空或已损坏，已中止覆盖以保护历史数据：{logical_path}", 500)
            raw = rf.read(limit + 1)
        if len(raw) > limit:
            raise too_large
        parsed = json.loads(raw.decode("utf-8"))
        if parsed is None:
            raise MiCloudError(
                "STRUCTURED_ARCHIVE_CORRUPT",
                f"本地归档 JSON 根节点为空（null），已中止覆盖以保护历史数据：{logical_path}",
                500,
            )
        if digest_update is not None:
            digest_update(raw)
        return parsed
    except OSError as exc:
        raise MiCloudError("STRUCTURED_ARCHIVE_CORRUPT", f"读取本地归档文件失败，已中止覆盖以保护历史数据：{logical_path}", 500) from exc
    except ValueError as exc:
        raise MiCloudError("STRUCTURED_ARCHIVE_CORRUPT", f"本地归档 JSON 损坏，已中止覆盖以保护历史数据：{logical_path}", 500) from exc



def format_local_ts(ts_ms: int | float | None) -> str:
    if not isinstance(ts_ms, (int, float)) or isinstance(ts_ms, bool) or ts_ms <= 0:
        return ""
    dt = _safe_local_datetime_from_ms(int(ts_ms))
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def format_duration_hms(seconds: int | float | None) -> str:
    try:
        total = max(0, int(seconds or 0))
    except (TypeError, ValueError):
        total = 0
    hh, rem = divmod(total, 3600)
    mm, ss = divmod(rem, 60)
    if hh > 0:
        return f"{hh}:{mm:02d}:{ss:02d}"
    return f"{mm}:{ss:02d}"


def normalize_phone_keys(raw_number: str) -> list[str]:
    text = str(raw_number or "").strip()
    if not text:
        return []
    compact = _PHONE_CLEAN_RE.sub("", text)
    compact = _NON_DIGIT_PLUS_RE.sub("", compact)
    if not compact:
        return []
    keys: list[str] = [compact]
    digits = compact.lstrip("+")
    if digits and digits not in keys:
        keys.append(digits)
    for prefix in ("0086", "86"):
        if digits.startswith(prefix) and len(digits) - len(prefix) >= 10:
            local = digits[len(prefix) :]
            if local not in keys:
                keys.append(local)
    return keys


def format_contact_display(number: str, phone_map: dict[str, str]) -> str:
    raw = str(number or "").strip()
    if not raw:
        return "未知号码"
    for key in normalize_phone_keys(raw):
        name = phone_map.get(key)
        if name:
            return f"{name} ({raw})"
    return raw


def lookup_contact_name(number: str, phone_map: dict[str, str]) -> str:
    for key in normalize_phone_keys(number):
        name = phone_map.get(key)
        if name:
            return name
    return ""


def _neutralize_csv_cell(val: Any) -> str:
    if val is None:
        return ""
    s = str(val)
    if not s:
        return ""
    if s[0] in ("=", "@", "\t", "\r", "\n"):
        return f"'{s}"
    if s[0].isspace():
        stripped = s.lstrip(" \t\r\n")
        if stripped and stripped[0] in ("=", "@", "+", "-"):
            if _CSV_SAFE_INTL_PHONE_RE.fullmatch(stripped) or _CSV_SAFE_NEG_NUM_RE.fullmatch(stripped):
                return s
            return f"'{s}"
    if s[0] in ("+", "-"):
        if _CSV_SAFE_INTL_PHONE_RE.fullmatch(s) or _CSV_SAFE_NEG_NUM_RE.fullmatch(s):
            return s
        return f"'{s}"
    return s


def build_utf8_bom_csv(headers: list[str], rows: list[list[Any]]) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(headers)
    for row in rows:
        writer.writerow([_neutralize_csv_cell(val) for val in row])
    return buf.getvalue().encode("utf-8-sig")


def sanitize_structured_name(
    raw_name: str,
    item_id: str,
    *,
    default_prefix: str = "item",
    max_chars: int = 80,
    reserved_names: frozenset[str] = frozenset(),
) -> str:
    """Convert a note title, folder name, or contact display string into one safe path segment."""
    safe_id = sanitize_id_segment(item_id, default=default_prefix)
    tail = safe_id[-6:] if len(safe_id) >= 6 else safe_id
    cleaned = FORBIDDEN_CONTROL_OR_INVISIBLE_NAME_RE.sub("", str(raw_name or ""))
    cleaned = _WINDOWS_ILLEGAL_RE.sub("_", cleaned).replace("\r", " ").replace("\n", " ")
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if cleaned.startswith("."):
        cleaned = cleaned.lstrip(".").strip(" .")
    if not cleaned or cleaned in (".", ".."):
        return f"{default_prefix}_{tail}"
    while len(cleaned) > max_chars or len(cleaned.encode("utf-8")) > 180:
        cleaned = cleaned[:-1].rstrip(" .")
    if not cleaned or cleaned in (".", ".."):
        return f"{default_prefix}_{tail}"
    lower = cleaned.lower()
    reserved_lower = {r.lower() for r in reserved_names}
    if (
        is_reserved_internal_dir_name(cleaned)
        or lower in reserved_lower
        or any(lower.startswith(prefix) for prefix in RESERVED_HIDDEN_PREFIXES)
    ):
        cleaned = f"{cleaned}_{tail}"
    elif _is_windows_reserved_name(cleaned):
        cleaned = _drive_device_name(cleaned, tail)
    if len(cleaned) > 120 or len(cleaned.encode("utf-8")) > 255:
        cleaned = f"{default_prefix}_{tail}"
    try:
        validate_subfolder_name(cleaned)
    except SecurityBoundaryError:
        return f"{default_prefix}_{tail}"
    return cleaned


def strip_encrypt_info(obj: Any) -> Any:
    """Recursively remove `encryptInfo` keys so exported JSON archives stay clean."""
    if isinstance(obj, dict):
        return {k: strip_encrypt_info(v) for k, v in obj.items() if k != "encryptInfo"}
    if isinstance(obj, list):
        return [strip_encrypt_info(item) for item in obj]
    return obj


def detect_image_extension(data: bytes, default_ext: str = ".jpg") -> str:
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if len(data) >= 26 and data[:2] == b"BM":
        return ".bmp"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        brand = data[8:12]
        if brand in (b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1"):
            return ".heic"
        if brand in (b"avif", b"avis"):
            return ".avif"
    return default_ext


def validate_image_bytes(data: bytes) -> str:
    """Validate supported image magic bytes and return canonical extension; reject HTML/JSON/text errors."""
    ext = detect_image_extension(data, "")
    if not ext:
        raise MiCloudError(
            "CONTACT_AVATAR_INVALID",
            "联系人头像响应内容不是有效图片格式（可能为错误页或维护页），已拒绝覆盖本地文件",
            502,
        )
    return ext

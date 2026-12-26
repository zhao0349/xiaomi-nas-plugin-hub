"""Shared safe atomic I/O and formatting helpers for structured backup modules."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import stat as _stat
import tempfile
import threading
from pathlib import Path
from typing import Any

from auth import MiCloudError
from drive import _apply_mtime, _ensure_staging_dir
from gallery import (
    TaskCancelledError,
    _apply_owner_mode,
    _choose_copy_path,
    _file_sha1,
    _publish_verified_file,
)
from hub.security import DataPoolSandbox
from paths import (
    RESERVED_HIDDEN_PREFIXES,
    RESERVED_INTERNAL_DIR_NAMES,
    _is_windows_reserved_name,
    _safe_local_datetime_from_ms,
    sanitize_id_segment,
)

_WINDOWS_ILLEGAL_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
_PHONE_CLEAN_RE = re.compile(r"[\s\-().\u00a0]+")
_NON_DIGIT_PLUS_RE = re.compile(r"[^\d+]")
MAX_STRUCTURED_JSON_BYTES = 64 * 1024 * 1024


def _assert_regular_or_missing(path: Path) -> bool:
    """Return True if path exists and is a regular non-symlink file; raise if symlink/dir."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    if _stat.S_ISLNK(st.st_mode) or not _stat.S_ISREG(st.st_mode):
        raise MiCloudError("STRUCTURED_TARGET_UNSAFE", "目标路径为符号链接或非普通文件，已拒绝写入", 400)
    return True


def atomic_write_bytes_file(
    sandbox: DataPoolSandbox,
    logical_path: str,
    data: bytes,
    *,
    cancel_event: threading.Event | None = None,
    overwrite: bool = True,
    mtime_ms: int = 0,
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
        _apply_mtime(tmp_path, int(mtime_ms or 0))
        _apply_owner_mode(tmp_path, owner_ids, is_dir=False)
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
) -> dict[str, Any]:
    """Commit regenerated structured archive bytes honoring redownload/overwrite/copy rules."""
    if cancel_event is not None and cancel_event.is_set():
        raise TaskCancelledError("任务已停止")
    norm_logical, target_host = sandbox.normalize_logical_and_host_path(target_logical)
    data_sha1 = hashlib.sha1(data).hexdigest()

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
        copy_host = _choose_copy_path(target_host, item_id)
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
    max_bytes: int = MAX_STRUCTURED_JSON_BYTES,
) -> Any | None:
    """Safely read an existing regular JSON file inside `DataPoolSandbox`, or return None."""
    try:
        _, host_path = sandbox.normalize_logical_and_host_path(logical_path)
        st = os.lstat(host_path)
    except Exception:
        return None
    if _stat.S_ISLNK(st.st_mode) or not _stat.S_ISREG(st.st_mode):
        return None
    if st.st_size <= 0 or st.st_size > max_bytes:
        return None
    try:
        raw = host_path.read_bytes()
        return json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None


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


def build_utf8_bom_csv(headers: list[str], rows: list[list[Any]]) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(headers)
    for row in rows:
        writer.writerow(["" if val is None else str(val) for val in row])
    return buf.getvalue().encode("utf-8-sig")


def sanitize_structured_name(
    raw_name: str,
    item_id: str,
    *,
    default_prefix: str = "item",
    max_chars: int = 80,
) -> str:
    """Convert a note title, folder name, or contact display string into one safe path segment."""
    safe_id = sanitize_id_segment(item_id, default=default_prefix)
    tail = safe_id[-6:] if len(safe_id) >= 6 else safe_id
    cleaned = _WINDOWS_ILLEGAL_RE.sub("_", str(raw_name or "")).replace("\r", " ").replace("\n", " ")
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned or cleaned in (".", ".."):
        return f"{default_prefix}_{tail}"
    while len(cleaned) > max_chars or len(cleaned.encode("utf-8")) > 180:
        cleaned = cleaned[:-1].rstrip(" .")
    if not cleaned or cleaned in (".", ".."):
        return f"{default_prefix}_{tail}"
    lower = cleaned.lower()
    if (
        cleaned in RESERVED_INTERNAL_DIR_NAMES
        or any(lower.startswith(prefix) for prefix in RESERVED_HIDDEN_PREFIXES)
        or _is_windows_reserved_name(cleaned)
    ):
        return f"{cleaned}_{tail}"
    if cleaned.startswith("."):
        cleaned = cleaned.lstrip(".").strip() or f"{default_prefix}_{tail}"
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
    return default_ext

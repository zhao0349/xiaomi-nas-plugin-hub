"""Path validation and naming rules for Xiaomi Cloud Backup.

Enforces hub.security.DataPoolSandbox boundaries and the strict two-stage
Private Album (1000) hidden-folder validation contract:
  - Stage 1: validate raw folderName via validate_subfolder_name AND reject any `.`
  - Stage 2: validate effective name (with optional `.` prefix) against length,
    UTF-8 byte length, reserved prefixes/names, case-insensitive conflicts, and
    DataPoolSandbox containment WITHOUT creating any directory.
"""

from __future__ import annotations

import hashlib
import mimetypes
import re
from datetime import datetime, timezone
from http import HTTPStatus
from pathlib import Path

from hub.security import (
    MAX_SUBFOLDER_NAME_CHARS,
    MAX_SUBFOLDER_NAME_UTF8_BYTES,
    RESERVED_INTERNAL_DIR_NAMES,
    DataPoolSandbox,
    SecurityBoundaryError,
    validate_subfolder_name,
)

RESERVED_HIDDEN_PREFIXES = (".xmhub-", ".xiaomi-")
VALID_DIR_PRESETS = ("album_flat", "album_ym", "ym_flat", "ym_album", "album_ym_dash")
VALID_RECORDER_CATEGORIES = ("recorder", "phonecall", "fm", "app")
RECORDER_CATEGORY_LABELS = {
    "recorder": "普通录音",
    "phonecall": "通话录音",
    "fm": "FM 录音",
    "app": "应用录音",
}
VALID_RECORDER_DIR_PRESETS = ("category_ym", "category_flat", "ym_category", "ym_flat", "flat")
_WINDOWS_ILLEGAL_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
_MIME_EXT_MAP = {
    "image/jpeg": ".jpg",
    "image/heic": ".heic",
    "image/heif": ".heif",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
}


def validate_private_album_target(
    sandbox: DataPoolSandbox,
    parent_path: str,
    folder_name: str,
    hide_dot: bool,
) -> tuple[str, str, Path]:
    """Validate Private Album (1000) destination without creating any directory.

    Returns (effective_folder_name, target_logical_path, target_host_path).
    """
    parent_logical, parent_host = sandbox.normalize_logical_and_host_path(parent_path)

    # Stage 1: raw user input MUST pass validate_subfolder_name AND contain NO dot anywhere.
    if not isinstance(folder_name, str) or not folder_name:
        raise SecurityBoundaryError(
            "PRIVATE_FOLDER_INVALID",
            "私密相册子文件夹名称不能为空",
            int(HTTPStatus.BAD_REQUEST),
        )
    if folder_name != folder_name.strip():
        raise SecurityBoundaryError(
            "PRIVATE_FOLDER_INVALID",
            "私密相册子文件夹名称首尾不能包含空白字符",
            int(HTTPStatus.BAD_REQUEST),
        )
    if "." in folder_name:
        raise SecurityBoundaryError(
            "PRIVATE_FOLDER_DOT_FORBIDDEN",
            "子文件夹名称禁止包含点号（.）；如需存为隐藏目录，请勾选「存为隐藏目录」由系统自动添加前缀",
            int(HTTPStatus.BAD_REQUEST),
        )
    validate_subfolder_name(folder_name)

    # Stage 2: effective directory name after optional backend-controlled dot prefix.
    effective_name = f".{folder_name}" if hide_dot else folder_name
    if effective_name in (".", ".."):
        raise SecurityBoundaryError(
            "PRIVATE_FOLDER_INVALID",
            "生效目录名不能为 . 或 ..",
            int(HTTPStatus.BAD_REQUEST),
        )
    if effective_name in RESERVED_INTERNAL_DIR_NAMES or any(
        effective_name.lower().startswith(prefix) for prefix in RESERVED_HIDDEN_PREFIXES
    ):
        raise SecurityBoundaryError(
            "RESERVED_INTERNAL_DIR_DENIED",
            "生效目录名命中系统或插件保留前缀，请更换名称",
            int(HTTPStatus.BAD_REQUEST),
        )
    try:
        utf8_len = len(effective_name.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise SecurityBoundaryError(
            "PRIVATE_FOLDER_INVALID",
            "生效目录名包含无效 Unicode 字符",
            int(HTTPStatus.BAD_REQUEST),
        ) from exc
    if len(effective_name) > MAX_SUBFOLDER_NAME_CHARS or utf8_len > MAX_SUBFOLDER_NAME_UTF8_BYTES:
        raise SecurityBoundaryError(
            "PRIVATE_FOLDER_TOO_LONG",
            "生效目录名过长（最多 120 个字符且 UTF-8 不超过 255 字节）",
            int(HTTPStatus.BAD_REQUEST),
        )
    if not hide_dot:
        validate_subfolder_name(effective_name)

    sandbox._assert_no_case_insensitive_conflict(parent_host, effective_name)

    candidate_logical = f"{parent_logical.rstrip('/')}/{effective_name}"
    target_logical, target_host = sandbox.normalize_logical_and_host_path(candidate_logical)
    if target_host.parent != parent_host or target_host.name != effective_name:
        raise SecurityBoundaryError(
            "SYMLINK_ESCAPE_DENIED",
            "私密相册目标目录解析异常，已拒绝越界路径",
            int(HTTPStatus.FORBIDDEN),
        )
    return effective_name, target_logical, target_host


def sanitize_id_segment(raw_id: str, *, default: str = "item", max_len: int = 48) -> str:
    """Normalize an external ID into a single safe ASCII filename/dir segment."""
    raw = str(raw_id or "")
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "_", raw)[:max_len].strip("_")
    if not cleaned:
        cleaned = default
    if cleaned != raw:
        suffix = hashlib.sha1(raw.encode("utf-8", errors="replace")).hexdigest()[:10]
        head_max = max(1, max_len - len(suffix) - 1)
        return f"{cleaned[:head_max]}_{suffix}"
    return cleaned


def sanitize_album_dir_name(name: str, album_id: str) -> str:
    """Convert a cloud album name into a single safe SMB/Linux directory segment."""
    safe_aid = sanitize_id_segment(album_id, default="album")
    cleaned = _WINDOWS_ILLEGAL_RE.sub("_", str(name or "")).strip(" .")
    if not cleaned or cleaned in (".", ".."):
        cleaned = f"album_{safe_aid}"
    while len(cleaned.encode("utf-8")) > 180 or len(cleaned) > 100:
        cleaned = cleaned[:-1].rstrip(" .")
    if cleaned.startswith("."):
        cleaned = cleaned.lstrip(".") or f"album_{safe_aid}"
    if cleaned in RESERVED_INTERNAL_DIR_NAMES:
        cleaned = f"{cleaned}_{safe_aid[-4:]}"
    try:
        validate_subfolder_name(cleaned)
    except SecurityBoundaryError:
        cleaned = f"album_{safe_aid}"
    return cleaned


def sanitize_media_filename(name: str, item_id: str, mime_type: str = "") -> str:
    """Produce a safe single-segment filename preserving extension."""
    safe_iid = sanitize_id_segment(item_id, default="item")
    raw = str(name or "").strip()
    cleaned = _WINDOWS_ILLEGAL_RE.sub("_", raw).strip(" .")
    if not cleaned or cleaned in (".", ".."):
        ext = _MIME_EXT_MAP.get(str(mime_type or "").lower()) or mimetypes.guess_extension(mime_type or "") or ".bin"
        return f"media_{safe_iid}{ext}"
    if len(cleaned) > 180 or len(cleaned.encode("utf-8")) > 220:
        dot = cleaned.rfind(".")
        if 0 < dot and len(cleaned) - dot <= 12:
            ext = cleaned[dot:]
            stem = cleaned[:dot]
        else:
            ext = ""
            stem = cleaned
        while stem and (len(stem + ext) > 180 or len((stem + ext).encode("utf-8")) > 220):
            stem = stem[:-1]
        cleaned = (stem or f"media_{safe_iid[-8:]}") + ext
    return cleaned


def _safe_local_datetime_from_ms(ts_ms: int | None) -> datetime:
    if isinstance(ts_ms, (int, float)) and not isinstance(ts_ms, bool) and ts_ms > 0:
        try:
            return datetime.fromtimestamp(ts_ms / 1000.0).astimezone()
        except (OSError, OverflowError, ValueError):
            pass
    return datetime.fromtimestamp(0, tz=timezone.utc)


def compute_target_rel_path(preset: str, album_dir: str, file_name: str, date_taken_ms: int | None) -> tuple[str, ...]:
    """Return relative path segments below the task root directory."""
    if preset == "album_flat":
        return (album_dir, file_name)
    dt = _safe_local_datetime_from_ms(date_taken_ms)
    yyyy = f"{dt.year:04d}"
    mm = f"{dt.month:02d}"
    if preset == "album_ym":
        return (album_dir, yyyy, mm, file_name)
    if preset == "ym_flat":
        return (yyyy, mm, file_name)
    if preset == "ym_album":
        return (yyyy, mm, album_dir, file_name)
    if preset == "album_ym_dash":
        return (album_dir, f"{yyyy}-{mm}", file_name)
    return (album_dir, file_name)


def compute_recorder_rel_path(
    preset: str,
    category: str,
    file_name: str,
    recorded_at_ms: int | None,
) -> tuple[str, ...]:
    """Return relative path segments below the recorder task root directory."""
    cat_dir = RECORDER_CATEGORY_LABELS.get(str(category or "").strip(), "普通录音")
    if preset == "category_flat":
        return (cat_dir, file_name)
    if preset == "flat":
        return (file_name,)
    dt = _safe_local_datetime_from_ms(recorded_at_ms)
    ym = f"{dt.year:04d}-{dt.month:02d}"
    if preset == "ym_category":
        return (ym, cat_dir, file_name)
    if preset == "ym_flat":
        return (ym, file_name)
    return (cat_dir, ym, file_name)

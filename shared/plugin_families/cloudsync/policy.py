"""Provider-agnostic CloudSync policies, filters, rate pacing, bounded JSON IO, and errors."""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import stat
import threading
import time
from collections.abc import Callable
from http import HTTPStatus
from pathlib import Path, PurePosixPath
from typing import Any

from shared.plugin_runtime.errors import SecurityBoundaryError
from shared.plugin_runtime.private_io import (
    atomic_write_private_bytes,
    ensure_private_dir,
    read_private_json,
)

try:
    from hub import log_utils as _cs_log_utils
except ImportError:  # pragma: no cover - isolated fallback
    _cs_log_utils = None  # type: ignore[assignment]


def _cs_log(
    provider_id: str,
    level: int,
    event: str,
    *,
    persist: bool = False,
    exc_info: Any = False,
    **fields: Any,
) -> None:
    if _cs_log_utils is not None and _cs_log_utils.persistent_log_filename(provider_id):
        _cs_log_utils.log_event(
            _cs_log_utils.get_service_logger(provider_id),
            level,
            event,
            persist=persist,
            exc_info=exc_info,
            **fields,
        )


VALID_PROVIDERS = ("115sync", "aliyundrivesync")
VALID_DIRECTIONS = ("upload", "download", "bidirectional")
VALID_CONFLICT_POLICIES = ("conflict_copy", "prefer_local", "prefer_remote")
VALID_SCHEDULES = ("manual", "15m", "1h", "6h", "24h")
SCHEDULE_INTERVAL_SECONDS: dict[str, int] = {
    "15m": 900,
    "1h": 3600,
    "6h": 21600,
    "24h": 86400,
}
TRANSFER_CHUNK_BYTES = 65536
MIN_THROTTLED_CHUNK_BYTES = 4096
PROGRESS_PERSIST_INTERVAL_BYTES = 4 * 1024 * 1024
PROGRESS_PERSIST_INTERVAL_SEC = 2.0
MAX_UPLOAD_STATE_JSON_BYTES = 16 * 1024 * 1024
MAX_BACKEND_STATE_JSON_BYTES = 16 * 1024 * 1024
MAX_TRANSFER_HISTORY_ENTRIES = 500
MAX_TRANSFER_HISTORY_JSON_BYTES = min(512 * 1024, MAX_BACKEND_STATE_JSON_BYTES)
MAX_FILTER_RULES = 64
MAX_FILTER_PATTERN_LEN = 256
MAX_FILE_SIZE_LIMIT_BYTES = 100 * 1024 * 1024 * 1024 * 1024  # 100 TiB
MAX_RATE_LIMIT_KBPS = 10 * 1024 * 1024  # 10 GB/s
TRANSFER_LEDGER_SHARD_COUNT = 16
TRANSFER_LEDGER_JOURNAL_KEY = "__ledger_journal__"
TRANSFER_LEDGER_JOURNAL_FLUSH_ENTRIES = 64
TRANSFER_LEDGER_JOURNAL_FLUSH_BYTES = 64 * 1024
TRANSFER_LEDGER_JOURNAL_FLUSH_SEC = PROGRESS_PERSIST_INTERVAL_SEC
TRANSFER_LEDGER_COMPACT_MAX_BYTES = 2 * 1024 * 1024
TRANSFER_LEDGER_COMPACT_MAX_ENTRIES = 4096
APP_ID_FORMAT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{3,63}$")
SAFE_ACCOUNT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@-]{1,127}$")
VALID_HISTORY_STATUSES = ("transferred", "skipped", "conflicted", "failed")
PROVIDER_USER_AGENT = "XiaomiNASPluginHub/1.0"
INTERNAL_STAGING_DIR_NAMES = frozenset({
    ".xiaomi-plugin-hub-staging",
    ".xiaomi-pcbackup-staging",
    ".pcbackup-staging",
    ".webdav-history",
})


def _default_task_filters() -> dict[str, Any]:
    return {
        "excludeGlobs": [],
        "excludeExtensions": [],
        "maxFileSizeBytes": 0,
    }


def _normalize_task_filters(raw_filters: Any) -> dict[str, Any]:
    if raw_filters is None:
        return _default_task_filters()
    if not isinstance(raw_filters, dict):
        raise SecurityBoundaryError(
            "INVALID_FILTERS",
            "过滤规则 filters 必须为 JSON 对象",
            int(HTTPStatus.BAD_REQUEST),
        )
    allowed = {"excludeGlobs", "excludeExtensions", "maxFileSizeBytes", "maxFileSizeMb"}
    unknown = sorted(k for k in raw_filters.keys() if k not in allowed)
    if unknown:
        raise SecurityBoundaryError(
            "INVALID_FILTERS",
            f"过滤规则包含未知字段: {', '.join(unknown)}",
            int(HTTPStatus.BAD_REQUEST),
        )

    raw_globs = raw_filters.get("excludeGlobs", [])
    if raw_globs is None:
        raw_globs = []
    if not isinstance(raw_globs, list):
        raise SecurityBoundaryError(
            "INVALID_FILTERS",
            "excludeGlobs 必须为字符串数组",
            int(HTTPStatus.BAD_REQUEST),
        )
    globs: list[str] = []
    seen_globs: set[str] = set()
    for item in raw_globs:
        if not isinstance(item, str) or any(ord(ch) < 32 or ord(ch) == 127 for ch in item):
            raise SecurityBoundaryError(
                "INVALID_FILTERS",
                "通配符过滤规则必须为不含控制字符的字符串",
                int(HTTPStatus.BAD_REQUEST),
            )
        cleaned = item.strip()
        if not cleaned:
            continue
        if len(cleaned) > MAX_FILTER_PATTERN_LEN:
            raise SecurityBoundaryError(
                "INVALID_FILTERS",
                f"单条通配符规则长度不得超过 {MAX_FILTER_PATTERN_LEN} 字符",
                int(HTTPStatus.BAD_REQUEST),
            )
        if cleaned not in seen_globs:
            seen_globs.add(cleaned)
            globs.append(cleaned)
    if len(globs) > MAX_FILTER_RULES:
        raise SecurityBoundaryError(
            "INVALID_FILTERS",
            f"通配符过滤规则数量不得超过 {MAX_FILTER_RULES} 条",
            int(HTTPStatus.BAD_REQUEST),
        )

    raw_exts = raw_filters.get("excludeExtensions", [])
    if raw_exts is None:
        raw_exts = []
    if not isinstance(raw_exts, list):
        raise SecurityBoundaryError(
            "INVALID_FILTERS",
            "excludeExtensions 必须为字符串数组",
            int(HTTPStatus.BAD_REQUEST),
        )
    exts: list[str] = []
    seen_exts: set[str] = set()
    for item in raw_exts:
        if not isinstance(item, str) or any(ord(ch) < 32 or ord(ch) == 127 for ch in item):
            raise SecurityBoundaryError(
                "INVALID_FILTERS",
                "扩展名过滤规则必须为不含控制字符的字符串",
                int(HTTPStatus.BAD_REQUEST),
            )
        cleaned = item.strip().lower()
        if not cleaned:
            continue
        cleaned = cleaned.lstrip("*")
        if not cleaned.startswith("."):
            cleaned = f".{cleaned}"
        if (
            len(cleaned) < 2
            or len(cleaned) > 32
            or "/" in cleaned
            or "\\" in cleaned
            or " " in cleaned
            or cleaned == ".."
        ):
            raise SecurityBoundaryError(
                "INVALID_FILTERS",
                f"扩展名过滤规则格式非法: {item!r}",
                int(HTTPStatus.BAD_REQUEST),
            )
        if cleaned not in seen_exts:
            seen_exts.add(cleaned)
            exts.append(cleaned)
    if len(exts) > MAX_FILTER_RULES:
        raise SecurityBoundaryError(
            "INVALID_FILTERS",
            f"扩展名过滤规则数量不得超过 {MAX_FILTER_RULES} 条",
            int(HTTPStatus.BAD_REQUEST),
        )

    max_bytes = 0
    if "maxFileSizeBytes" in raw_filters and raw_filters["maxFileSizeBytes"] is not None:
        raw_max_b = raw_filters["maxFileSizeBytes"]
        if type(raw_max_b) is not int or raw_max_b < 0 or raw_max_b > MAX_FILE_SIZE_LIMIT_BYTES:
            raise SecurityBoundaryError(
                "INVALID_FILTERS",
                "maxFileSizeBytes 必须为非负整数",
                int(HTTPStatus.BAD_REQUEST),
            )
        max_bytes = raw_max_b
    elif "maxFileSizeMb" in raw_filters and raw_filters["maxFileSizeMb"] is not None:
        raw_max_mb = raw_filters["maxFileSizeMb"]
        if type(raw_max_mb) is not int or raw_max_mb < 0 or raw_max_mb * 1024 * 1024 > MAX_FILE_SIZE_LIMIT_BYTES:
            raise SecurityBoundaryError(
                "INVALID_FILTERS",
                "maxFileSizeMb 必须为非负整数",
                int(HTTPStatus.BAD_REQUEST),
            )
        max_bytes = raw_max_mb * 1024 * 1024

    return {
        "excludeGlobs": globs,
        "excludeExtensions": exts,
        "maxFileSizeBytes": max_bytes,
    }


def _normalize_rate_limit_kbps(raw_value: Any, *, field_name: str) -> int:
    if raw_value is None:
        return 0
    if type(raw_value) is not int or raw_value < 0 or raw_value > MAX_RATE_LIMIT_KBPS:
        raise SecurityBoundaryError(
            "INVALID_RATE_LIMIT",
            f"字段 {field_name} 必须为 0 到 {MAX_RATE_LIMIT_KBPS} 之间的整数（0 表示不限速）",
            int(HTTPStatus.BAD_REQUEST),
        )
    return raw_value


def _normalize_conflict_policy(raw_value: Any) -> str:
    if raw_value is None or raw_value == "":
        return "conflict_copy"
    if not isinstance(raw_value, str) or raw_value not in VALID_CONFLICT_POLICIES:
        raise SecurityBoundaryError(
            "INVALID_CONFLICT_POLICY",
            f"冲突策略仅支持 {', '.join(VALID_CONFLICT_POLICIES)}",
            int(HTTPStatus.BAD_REQUEST),
        )
    return raw_value


def _match_exclusion_reason(
    rel_posix: str,
    file_size: int,
    filters: dict[str, Any] | None,
) -> str | None:
    if not isinstance(filters, dict):
        return None
    norm_rel = rel_posix.lstrip("/")
    p = PurePosixPath(norm_rel)
    leaf = p.name
    max_bytes = int(filters.get("maxFileSizeBytes") or 0)
    if max_bytes > 0 and int(file_size) > max_bytes:
        return f"超过单文件大小上限 ({int(file_size)} B > {max_bytes} B)"
    exts = filters.get("excludeExtensions") or []
    if exts:
        leaf_lower = leaf.lower()
        for ext in exts:
            if isinstance(ext, str) and ext and leaf_lower.endswith(ext.lower()):
                return f"匹配排除扩展名 ({ext})"
    globs = filters.get("excludeGlobs") or []
    for pat in globs:
        if not isinstance(pat, str) or not pat:
            continue
        if fnmatch.fnmatch(norm_rel, pat) or fnmatch.fnmatch(leaf, pat):
            return f"匹配排除通配符 ({pat})"
        if "/" in pat:
            try:
                if p.match(pat):
                    return f"匹配排除通配符 ({pat})"
            except ValueError:
                pass
            if pat.endswith("/**"):
                prefix = pat[:-3].rstrip("/")
                if prefix and (norm_rel == prefix or norm_rel.startswith(prefix + "/")):
                    return f"匹配排除通配符 ({pat})"
    return None


def _build_conflict_copy_rel_path(
    rel_posix: str,
    timestamp_str: str,
    side_label: str,
    existing_paths: set[str],
) -> str:
    p = PurePosixPath(rel_posix)
    parent = p.parent.as_posix()
    stem = p.stem if p.suffix else p.name
    suffix = p.suffix
    base_name = f"{stem}.conflict-{timestamp_str}-{side_label}{suffix}"
    candidate = f"{parent}/{base_name}" if parent and parent != "." else base_name
    counter = 2
    while candidate in existing_paths:
        numbered = f"{stem}.conflict-{timestamp_str}-{side_label}-{counter}{suffix}"
        candidate = f"{parent}/{numbered}" if parent and parent != "." else numbered
        counter += 1
    existing_paths.add(candidate)
    return candidate


class _BandwidthPacer:
    """Monotonic leaky-bucket bandwidth pacer (KB/s, 0 = unlimited) that never blocks pause/abort."""

    def __init__(self, limit_kbps: int = 0) -> None:
        self._limit_kbps = max(0, int(limit_kbps))
        self._lock = threading.Lock()
        self._next_allowed_mono: float = 0.0

    @property
    def limit_kbps(self) -> int:
        return self._limit_kbps

    def recommended_chunk_bytes(self) -> int:
        if self._limit_kbps <= 0:
            return TRANSFER_CHUNK_BYTES
        quarter_sec_bytes = (self._limit_kbps * 1024) // 4
        return max(MIN_THROTTLED_CHUNK_BYTES, min(TRANSFER_CHUNK_BYTES, quarter_sec_bytes))

    def pace(self, num_bytes: int, *, is_live: Callable[[], bool] | None = None) -> None:
        if self._limit_kbps <= 0 or num_bytes <= 0:
            return
        rate_bps = float(self._limit_kbps) * 1024.0
        delay_sec = float(num_bytes) / rate_bps
        with self._lock:
            now = time.monotonic()
            base = now if self._next_allowed_mono <= now else self._next_allowed_mono
            target = base + delay_sec
            self._next_allowed_mono = target
        while True:
            if is_live is not None and not is_live():
                raise _TransferJobAborted()
            remaining = target - time.monotonic()
            if remaining <= 0.0:
                return
            time.sleep(min(0.05, remaining))


def _encode_bounded_private_json(payload: Any, *, max_bytes: int) -> bytes:
    encoded = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    if len(encoded) > max_bytes:
        raise SecurityBoundaryError(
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
        raise SecurityBoundaryError(
            "FILE_TOO_LARGE",
            "云同步状态元数据序列化体积超出安全读写上限",
            int(HTTPStatus.BAD_REQUEST),
        )
    ensure_private_dir(path.parent, mode=0o700)
    try:
        existing = os.lstat(path)
        if stat.S_ISLNK(existing.st_mode) or not stat.S_ISREG(existing.st_mode):
            raise SecurityBoundaryError(
                "UNSAFE_TARGET_FILE",
                "拒绝向符号链接或非常规文件追加状态日志",
            )
        if os.name != "nt" and existing.st_nlink != 1:
            raise SecurityBoundaryError(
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
            raise SecurityBoundaryError("NON_REGULAR_FILE", "文件描述符不是常规文件")
        if os.name != "nt" and fst.st_nlink != 1:
            raise SecurityBoundaryError("HARDLINK_FILE_DENIED", "拒绝向存在额外硬链接的敏感文件追加状态日志")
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
            raise SecurityBoundaryError(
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
            raise SecurityBoundaryError(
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


def _parse_provider_int(
    raw_value: Any,
    *,
    field_name: str,
    default: int | None = None,
) -> int:
    if raw_value is None or (isinstance(raw_value, str) and not raw_value.strip()):
        if default is not None:
            return default
        raise CloudProviderError("provider_error", f"云盘接口响应缺少整数参数 {field_name}")
    if isinstance(raw_value, bool):
        raise CloudProviderError("provider_error", f"云盘接口响应参数 {field_name} 类型非法")
    try:
        return int(raw_value)
    except (TypeError, ValueError) as exc:
        raise CloudProviderError("provider_error", f"云盘接口响应参数 {field_name} 不是有效整数") from exc


def _parse_strict_non_negative_int(raw_value: Any, *, field_name: str) -> int:
    """Strictly parse a non-negative integer (exact int or ASCII digit string only).

    Rejects None, booleans, floats (e.g. 0.5), negative numbers, empty strings, and
    non-digit strings so malformed pagination counts can never coerce to 0.
    """
    if type(raw_value) is int:
        if raw_value < 0:
            raise CloudProviderError("provider_error", f"115 文件列表返回非法负数 {field_name}={raw_value}")
        return raw_value
    if isinstance(raw_value, str):
        stripped = raw_value.strip()
        if stripped and stripped.isascii() and stripped.isdigit():
            return int(stripped)
    raise CloudProviderError("provider_error", f"115 文件列表返回非法 {field_name}={raw_value!r}")


def _safe_int(raw_value: Any, default: int = -1) -> int:
    if isinstance(raw_value, bool):
        return default
    try:
        return int(raw_value)
    except (TypeError, ValueError):
        return default


def _ledger_shard_index(rel_posix: str) -> int:
    return hashlib.sha1(rel_posix.encode("utf-8")).digest()[0] & 0x0F


def _ledger_shard_key(shard_idx: int) -> str:
    return f"__transfer_ledger_s{shard_idx:02x}__"


def _invalid_client_code(value: str) -> bool:
    return bool(re.search(r"\b(?:invalid[_-]?(?:client(?:[_-]?id)?|app[_-]?id)|(?:app|client)[_-]?id[_-]?invalid)\b", value, re.I))


class CloudProviderError(RuntimeError):
    """Structured error from the upstream cloud provider OAuth / API gateway."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        # reason in {"invalid_app_id", "network_error", "auth_expired", "qr_expired", "provider_error"}
        self.reason = reason
        self.message = message


def normalize_cloud_remote_path(raw_path: str) -> str:
    if not isinstance(raw_path, str):
        raise SecurityBoundaryError("INVALID_CLOUD_PATH", "云端目录路径必须为字符串", int(HTTPStatus.BAD_REQUEST))
    if (
        not raw_path
        or not raw_path.strip()
        or "\x00" in raw_path
        or "\\" in raw_path
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_path)
        or not raw_path.startswith("/")
    ):
        raise SecurityBoundaryError(
            "INVALID_CLOUD_PATH",
            "云端目录路径必须以 / 开头且不包含非法字符",
            int(HTTPStatus.BAD_REQUEST),
        )
    parts = [seg for seg in raw_path.split("/") if seg != ""]
    if any(seg in (".", "..") for seg in parts):
        raise SecurityBoundaryError("CLOUD_PATH_TRAVERSAL_DENIED", "云端路径禁止包含路径穿越段 (..)")
    if any(not seg.strip() for seg in parts):
        raise SecurityBoundaryError(
            "INVALID_CLOUD_PATH",
            "云端目录段名不能仅为空白字符",
            int(HTTPStatus.BAD_REQUEST),
        )
    return "/" + "/".join(parts) if parts else "/"


class _TransferJobAborted(RuntimeError):
    """Internal signal raised when an invalidated background job tries to allocate local artifacts."""

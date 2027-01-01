"""First-party zero-trust backend for 115sync and aliyundrivesync workbenches.

Implements the authoritative contracts from docs/HANDOFF.md and docs/SECURITY_ARCHITECTURE.md:
1. Account ownership & strict `(provider_id, account_id)` namespace isolation for tasks, checkpoints,
   logs, directory caches, incremental manifests, and managed partial artifacts. Unattributed legacy
   records are quarantined and never exposed or scheduled.
2. In-memory App ID verify-before-save: candidate App ID is verified against the provider's official
   OAuth device-code initiation flow BEFORE overwriting savedAppId. Invalid IDs or network timeouts
   never clobber existing configuration or active account sessions. Replacing a saved App ID pauses
   active transfers and saves checkpoints first; if pausing fails, replacement aborts cleanly.
3. Two-level logout (`wipeLocalData: false | true`):
   - Level 1 (normal logout): freezes new schedules, fences off old worker epochs, pauses active/queued
     tasks with persisted checkpoints, invalidates local tokens/QR sessions, keeps savedAppId and
     per-account checkpoints so Account A can resume on re-login while Account B sees nothing of A.
   - Level 2 (wipe current account): summarizes `completedPaths` (NAS & CLOUD), stops tasks, deletes
     ONLY tracked partial artifacts/caches/manifests/checkpoints/tasks owned by `(provider_id, account_id)`
     without touching completed NAS/Cloud files, shared directories, savedAppId, or other accounts.
     Partial cleanup failures preserve account binding for `continue_cleanup` retry until 100% cleaned.
4. Zero-trust path sandboxing via `DataPoolSandbox` (`/nas/pool0/<owner>/data`) and `0600`
   atomic state persistence without ever echoing OAuth tokens to the frontend.
"""

from __future__ import annotations

import argparse
import base64
import collections
import contextlib
import copy
import email.utils
import errno
import fnmatch
import hashlib
import hmac
import http.client
import ipaddress
import json
import logging
import os
import re
import secrets
import shutil
import socket
import stat
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape as _xml_escape
from http import HTTPStatus
from collections.abc import Callable, Iterator
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO, Protocol

from ..security import (
    DataPoolSandbox,
    SecurityBoundaryError,
    ZeroTrustPluginHTTPServer,
    ZeroTrustPluginRequestHandler,
    atomic_write_private_bytes,
    ensure_private_dir,
    is_forbidden_ssrf_ip,
    load_native_access_and_proxy_token,
    read_private_json,
    read_regular_file_bytes,
    sigterm_shutdown_context,
    unwrap_ip_addresses,
)

try:
    from .. import log_utils as _cs_log_utils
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
VALID_BIDIRECTIONAL_CONFLICT_POLICIES = ("conflict_copy", "prefer_local", "prefer_remote")
DEFAULT_BIDIRECTIONAL_CONFLICT_POLICY = "conflict_copy"
VALID_DOWNLOAD_CONFLICT_POLICIES = ("keep_both", "skip", "overwrite")
DEFAULT_DOWNLOAD_CONFLICT_POLICY = "keep_both"
VALID_CONFLICT_POLICIES = VALID_BIDIRECTIONAL_CONFLICT_POLICIES + VALID_DOWNLOAD_CONFLICT_POLICIES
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


def _allowed_conflict_policies_for_direction(direction: Any) -> tuple[str, ...]:
    if direction == "download":
        return VALID_DOWNLOAD_CONFLICT_POLICIES
    if direction in ("bidirectional", "upload"):
        return VALID_BIDIRECTIONAL_CONFLICT_POLICIES
    return VALID_CONFLICT_POLICIES


def _default_conflict_policy_for_direction(direction: Any) -> str:
    if direction == "download":
        return DEFAULT_DOWNLOAD_CONFLICT_POLICY
    return DEFAULT_BIDIRECTIONAL_CONFLICT_POLICY


def _resolve_conflict_policy_for_direction(raw_value: Any, direction: Any) -> str:
    cleaned = raw_value.strip() if isinstance(raw_value, str) else ""
    if cleaned in _allowed_conflict_policies_for_direction(direction):
        return cleaned
    return _default_conflict_policy_for_direction(direction)


def _normalize_conflict_policy(raw_value: Any, *, direction: str | None = None) -> str:
    if raw_value is None:
        return _default_conflict_policy_for_direction(direction)
    if not isinstance(raw_value, str):
        raise SecurityBoundaryError(
            "INVALID_CONFLICT_POLICY",
            "字段 conflictPolicy 必须为字符串",
            int(HTTPStatus.BAD_REQUEST),
        )
    cleaned = raw_value.strip()
    allowed = _allowed_conflict_policies_for_direction(direction)
    if not cleaned or cleaned not in allowed:
        if direction == "download":
            msg = f"下载任务冲突策略仅支持 {', '.join(allowed)}"
        elif direction == "bidirectional":
            msg = f"双向同步冲突策略仅支持 {', '.join(allowed)}"
        elif direction == "upload":
            msg = f"上传任务冲突策略仅支持 {', '.join(allowed)}"
        else:
            msg = f"冲突策略仅支持 {', '.join(allowed)}"
        raise SecurityBoundaryError(
            "INVALID_CONFLICT_POLICY",
            msg,
            int(HTTPStatus.BAD_REQUEST),
        )
    return cleaned


def _resolve_download_conflict_policy(raw_value: Any) -> str:
    return _resolve_conflict_policy_for_direction(raw_value, "download")


def _resolve_bidirectional_conflict_policy(raw_value: Any) -> str:
    return _resolve_conflict_policy_for_direction(raw_value, "bidirectional")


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
        _write_all_fd(fd, to_write, context="appending private journal file")
        os.fsync(fd)
        return int(fst.st_size + len(to_write))
    finally:
        os.close(fd)


def _write_all_fd(fd: int, data: bytes | bytearray | memoryview, *, context: str = "file descriptor") -> int:
    """Write all bytes in `data` to `fd`, retrying on short writes and failing on zero-byte writes."""
    view = memoryview(data)
    written = 0
    total = len(view)
    while written < total:
        n = os.write(fd, view[written:])
        if n <= 0:
            raise OSError(f"short write while {context}")
        written += n
    return written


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


def validate_115_api_envelope(
    payload: Any,
    *,
    context: str,
    allow_empty_list_when_zero_count: bool = False,
) -> Any:
    """Fail-closed validator for 115 Open API JSON envelopes (`{"state": true, "code": 0, "data": ...}`).

    Rejects HTTP 200 business errors (e.g. `{"state": false, "code": 40100000, ...}`), non-dict bodies,
    missing `state` markers, and missing `data` fields so business errors never masquerade as success.
    """
    if not isinstance(payload, dict):
        raise CloudProviderError("provider_error", f"115 接口 ({context}) 返回了非对象响应")

    state_val = payload.get("state")
    state_ok = state_val is True or (type(state_val) is int and state_val == 1)
    raw_code = payload.get("code", 0)
    raw_errno = payload.get("errno", 0)
    err_str = str(payload.get("error") or "").strip()
    msg_str = str(payload.get("message") or err_str or f"115 接口 ({context}) 调用失败").strip()

    code_str = "" if raw_code is None else str(raw_code).strip()
    errno_str = "" if raw_errno is None else str(raw_errno).strip()
    has_error_code = bool(code_str and code_str != "0") or bool(errno_str and errno_str != "0") or bool(err_str)

    if not state_ok or has_error_code:
        combined_lower = f"{code_str} {errno_str} {err_str} {msg_str}".lower()
        if (
            code_str == "99"
            or code_str.startswith("401")
            or errno_str.startswith("401")
            or "auth" in combined_lower
            or "token" in combined_lower
            or "unauthorized" in combined_lower
        ):
            if "client_id" in combined_lower or "app_id" in combined_lower or "invalid_client" in combined_lower:
                raise CloudProviderError("invalid_app_id", "此 App ID 不可用，请核对后重新输入")
            raise CloudProviderError("auth_expired", f"115 登录授权已失效 ({code_str or err_str or 'unauthorized'})")
        if "client_id" in combined_lower or "app_id" in combined_lower or "invalid_app" in combined_lower:
            raise CloudProviderError("invalid_app_id", "此 App ID 不可用，请核对后重新输入")
        raise CloudProviderError("provider_error", f"115 业务接口返回错误：{msg_str}")

    if "data" not in payload:
        raise CloudProviderError("provider_error", f"115 接口 ({context}) 缺少必要的 data 字段")
    data_val = payload["data"]
    if data_val is None and allow_empty_list_when_zero_count:
        if type(payload.get("count")) is int and int(payload["count"]) == 0:
            return []
        raise CloudProviderError("provider_error", f"115 目录列表 ({context}) 返回空 data 但未声明 count=0")
    if data_val is None:
        raise CloudProviderError("provider_error", f"115 接口 ({context}) 返回了空 data")
    return data_val


def validate_alipan_api_payload(
    payload: Any,
    *,
    context: str,
    required_keys: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Fail-closed validator for AliyunDrive Open API JSON responses.

    Rejects HTTP 200 error payloads (`code` / `error` / `state: false`) and responses missing
    explicit schema fields (`default_drive_id`, `items`, `file_id`, `url`, etc.).
    """
    if not isinstance(payload, dict):
        raise CloudProviderError("provider_error", f"阿里云盘接口 ({context}) 返回了非对象响应")

    state_val = payload.get("state")
    raw_code = payload.get("code")
    err_str = str(payload.get("error") or "").strip()
    code_str = "" if raw_code is None else str(raw_code).strip()
    msg_str = str(payload.get("message") or err_str or code_str or f"阿里云盘接口 ({context}) 调用失败").strip()

    if state_val is False or err_str or (code_str and code_str not in ("0", "200")):
        combined_lower = f"{code_str} {err_str} {msg_str}".lower()
        if (
            "accesstoken" in combined_lower
            or "tokenexpired" in combined_lower
            or "invalid_token" in combined_lower
            or "refreshtoken" in combined_lower
            or "invalid_grant" in combined_lower
            or "invalidgrant" in combined_lower
            or "unauthorized" in combined_lower
            or code_str.startswith("401")
        ):
            raise CloudProviderError("auth_expired", f"阿里云盘登录授权已失效 ({code_str or err_str})")
        if "clientid" in combined_lower or "client_id" in combined_lower or "appid" in combined_lower or "invalid_client" in combined_lower:
            raise CloudProviderError("invalid_app_id", "此 App ID 不可用，请核对后重新输入")
        if code_str in (
            "NotFound.File",
            "NotFound.FileId",
            "NotFound.ParentFileId",
            "NotFound.UploadId",
            "UploadIdNotExist",
        ):
            raise CloudProviderError("not_found", msg_str)
        raise CloudProviderError("provider_error", f"阿里云盘业务接口返回错误：{msg_str}")

    for req_key in required_keys:
        if req_key not in payload or payload[req_key] is None:
            raise CloudProviderError(
                "provider_error",
                f"阿里云盘接口 ({context}) 响应缺少必要字段 {req_key}",
            )
    return payload


def _open_regular_file_rb(file_path: Path) -> BinaryIO:
    if file_path.is_symlink():
        raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "拒绝读取符号链接文件")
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
            raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "拒绝读取符号链接文件") from exc
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise SecurityBoundaryError("NON_REGULAR_FILE", "目标不是常规文件")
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


def _safe_unlink_regular_file(path: Path) -> None:
    """Unlink a regular file without ever following symlinks; ignore already-missing files."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "拒绝删除或跟随符号链接文件")
    if not stat.S_ISREG(st.st_mode):
        raise SecurityBoundaryError("NON_REGULAR_FILE", "目标不是常规文件")
    try:
        os.unlink(path)
    except FileNotFoundError:
        return


def _require_same_file_path(file_path: Path, expected: os.stat_result) -> None:
    try:
        current_st = os.lstat(file_path)
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise CloudProviderError("local_file_changed", "本地文件在同步期间发生变化，请稍后重试") from exc
    _require_same_file(current_st, expected)


def _verify_part_with_sha1(
    part: BinaryIO, expected_size: int, expected_sha1_lower: str, is_live: Callable[[], bool]
) -> tuple[os.stat_result, str] | None:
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
    actual_sha1_lower = hasher.hexdigest().lower()
    if expected_sha1_lower and actual_sha1_lower != expected_sha1_lower:
        raise CloudProviderError("network_error", "下载文件 SHA-1 完整性校验不一致")
    return initial, actual_sha1_lower


def _verify_part(
    part: BinaryIO, expected_size: int, expected_sha1_lower: str, is_live: Callable[[], bool]
) -> os.stat_result | None:
    verified = _verify_part_with_sha1(part, expected_size, expected_sha1_lower, is_live)
    return verified[0] if verified is not None else None


def _dest_file_matches_verified(
    dest_file: Path,
    *,
    expected_size: int,
    verified_sha1_lower: str,
    is_live: Callable[[], bool] | None = None,
) -> tuple[bool, bool]:
    """Check without following symlinks whether `dest_file` exists as a regular file and matches content."""
    try:
        lst = os.lstat(dest_file)
    except FileNotFoundError:
        return False, False
    if stat.S_ISLNK(lst.st_mode):
        raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "目标文件被替换为非法符号链接")
    if not stat.S_ISREG(lst.st_mode):
        raise SecurityBoundaryError("NON_REGULAR_FILE", "目标路径不是常规文件")
    if int(lst.st_size) != int(expected_size):
        return True, False
    if not verified_sha1_lower:
        return True, False
    try:
        with _open_regular_file_rb(dest_file) as existing:
            fst = os.fstat(existing.fileno())
            if int(fst.st_ino) != int(lst.st_ino) or int(fst.st_size) != int(expected_size):
                return True, False
            hasher = hashlib.sha1()
            while True:
                if is_live is not None and not is_live():
                    return True, False
                buf = existing.read(TRANSFER_CHUNK_BYTES)
                if not buf:
                    break
                hasher.update(buf)
            return True, hasher.hexdigest().lower() == verified_sha1_lower
    except FileNotFoundError:
        return False, False


def _build_conflict_candidate(dest_file: Path, attempt: int) -> Path:
    stem = dest_file.stem
    suffix = dest_file.suffix
    if attempt == 1:
        name = f"{stem}.conflict{suffix}"
    elif attempt <= 999:
        name = f"{stem}.conflict-{attempt}{suffix}"
    else:
        name = f"{stem}.conflict-{secrets.token_hex(4)}{suffix}"
    return dest_file.parent / name


def _candidate_matches_verified(
    candidate: Path,
    *,
    expected_size: int,
    verified_sha1_lower: str,
    is_live: Callable[[], bool] | None = None,
) -> bool:
    """Check without following symlinks whether an existing conflict candidate matches size and SHA-1."""
    if not verified_sha1_lower:
        return False
    try:
        lst = os.lstat(candidate)
    except OSError:
        return False
    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
        return False
    if int(lst.st_size) != int(expected_size):
        return False
    try:
        with _open_regular_file_rb(candidate) as existing:
            fst = os.fstat(existing.fileno())
            if int(fst.st_ino) != int(lst.st_ino) or int(fst.st_size) != int(expected_size):
                return False
            hasher = hashlib.sha1()
            while True:
                if is_live is not None and not is_live():
                    return False
                buf = existing.read(TRANSFER_CHUNK_BYTES)
                if not buf:
                    break
                hasher.update(buf)
            return hasher.hexdigest().lower() == verified_sha1_lower
    except (OSError, SecurityBoundaryError):
        return False


def _conflict_candidate_sort_key(
    name: str,
    *,
    stem: str,
    suffix: str,
) -> tuple[int, int, str] | None:
    """Return a deterministic sort key if `name` is a conflict copy filename for `(stem, suffix)`."""
    if name == f"{stem}.conflict{suffix}":
        return (0, 1, name)
    prefix = f"{stem}.conflict-"
    if not name.startswith(prefix):
        return None
    if suffix and not name.endswith(suffix):
        return None
    end = len(name) - len(suffix)
    if end <= len(prefix):
        return None
    token = name[len(prefix):end]
    if 1 <= len(token) <= 3 and token.isascii() and token.isdigit() and not token.startswith("0"):
        num = int(token)
        if 2 <= num <= 999:
            return (0, num, name)
        return None
    if len(token) == 8 and all(ch in "0123456789abcdef" for ch in token):
        return (1, 0, name)
    return None


def _find_matching_conflict_copy(
    dest_file: Path,
    *,
    expected_size: int,
    verified_sha1_lower: str,
    is_live: Callable[[], bool] | None = None,
) -> Path | None:
    """Return an existing regular conflict sibling matching size & SHA-1, never following symlinks."""
    if not verified_sha1_lower:
        return None
    stem = dest_file.stem
    suffix = dest_file.suffix
    candidates: list[tuple[tuple[int, int, str], Path]] = []
    try:
        with os.scandir(dest_file.parent) as entries:
            for entry in entries:
                if is_live is not None and not is_live():
                    return None
                sort_key = _conflict_candidate_sort_key(entry.name, stem=stem, suffix=suffix)
                if sort_key is None:
                    continue
                try:
                    lst = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
                    continue
                if int(lst.st_size) != int(expected_size):
                    continue
                candidates.append((sort_key, Path(entry.path)))
    except OSError:
        return None
    candidates.sort(key=lambda item: item[0])
    for _, candidate in candidates:
        if is_live is not None and not is_live():
            return None
        if _candidate_matches_verified(
            candidate,
            expected_size=expected_size,
            verified_sha1_lower=verified_sha1_lower,
            is_live=is_live,
        ):
            return candidate
    return None


def _apply_published_permissions_and_sync(
    fd: int,
    final_path: Path,
    owner_ids: tuple[int, int] | None,
    *,
    provider_id: str = "",
) -> None:
    try:
        if owner_ids is not None:
            os.fchown(fd, *owner_ids)
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o644)
        else:
            os.chmod(final_path, 0o644)
    except OSError as exc:
        # The complete bytes are in place, but the final access mode is not
        # established. Do not report completion; retain the transfer ledger so
        # the ordinary retry path revalidates and publishes with correct access.
        raise SecurityBoundaryError(
            "DOWNLOAD_PUBLISHED_PERMISSIONS_FAILED",
            "完整下载文件已发布，但权限设置失败，请检查数据池权限后重试",
            int(HTTPStatus.CONFLICT),
        ) from exc
    if os.name == "posix":
        # The rename/link has already committed. A filesystem that cannot sync
        # directories must not make the caller treat it as an uncommitted part.
        try:
            dfd = os.open(final_path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError as exc:
            _cs_log(provider_id, logging.WARNING, "download_directory_sync_failed",
                    exc_type=type(exc).__name__, errno=exc.errno)


def _publish_conflict_copy(
    part: BinaryIO,
    part_path: Path,
    dest_file: Path,
    verified: os.stat_result,
    owner_ids: tuple[int, int] | None,
    *,
    provider_id: str = "",
    verified_sha1_lower: str = "",
    is_live: Callable[[], bool] | None = None,
) -> tuple[Path, bool]:
    fd = part.fileno()
    os.fsync(fd)
    _require_same_file(os.lstat(part_path), verified)
    expected_size = int(verified.st_size)
    no_hardlink_errnos = {
        errno.EPERM,
        errno.EXDEV,
        getattr(errno, "EOPNOTSUPP", -1),
        getattr(errno, "ENOSYS", -1),
        getattr(errno, "ENOTSUP", -1),
    }
    excl_flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_BINARY", 0)
    )
    for attempt in range(1, 1011):
        candidate = _build_conflict_candidate(dest_file, attempt)
        try:
            os.link(part_path, candidate)
        except FileExistsError:
            if _candidate_matches_verified(
                candidate,
                expected_size=expected_size,
                verified_sha1_lower=verified_sha1_lower,
                is_live=is_live,
            ):
                _safe_unlink_regular_file(part_path)
                return candidate, True
            continue
        except OSError as exc:
            if exc.errno not in no_hardlink_errnos:
                raise
            try:
                cfd = os.open(candidate, excl_flags, 0o600)
            except FileExistsError:
                if _candidate_matches_verified(
                    candidate,
                    expected_size=expected_size,
                    verified_sha1_lower=verified_sha1_lower,
                    is_live=is_live,
                ):
                    _safe_unlink_regular_file(part_path)
                    return candidate, True
                continue
            try:
                part.seek(0)
                copied_bytes = 0
                while True:
                    chunk = part.read(TRANSFER_CHUNK_BYTES)
                    if not chunk:
                        break
                    copied_bytes += _write_all_fd(cfd, chunk, context="writing conflict copy")
                _require_same_file(os.fstat(fd), verified)
                if copied_bytes != expected_size:
                    raise OSError(
                        f"conflict copy byte count mismatch ({copied_bytes}/{expected_size} B)"
                    )
                os.fsync(cfd)
                written_size = int(os.fstat(cfd).st_size)
                if written_size != expected_size:
                    raise OSError(
                        f"conflict copy persisted size mismatch ({written_size}/{expected_size} B)"
                    )
                _apply_published_permissions_and_sync(cfd, candidate, owner_ids, provider_id=provider_id)
            except Exception:
                try:
                    os.close(cfd)
                finally:
                    try:
                        _safe_unlink_regular_file(candidate)
                    except OSError:
                        pass
                raise
            os.close(cfd)
            _safe_unlink_regular_file(part_path)
            return candidate, False
        _apply_published_permissions_and_sync(fd, candidate, owner_ids, provider_id=provider_id)
        _safe_unlink_regular_file(part_path)
        return candidate, False
    raise CloudProviderError("local_file_changed", "无法为冲突文件分配唯一副本名称")


def _publish_download(
    part: BinaryIO, part_path: Path, dest_file: Path, verified: os.stat_result,
    owner_ids: tuple[int, int] | None, *, provider_id: str = "",
    conflict_policy: str = "overwrite",
    verified_sha1_lower: str = "",
    is_live: Callable[[], bool] | None = None,
) -> tuple[str, Path | None]:
    fd = part.fileno()
    _require_same_file(os.fstat(fd), verified)
    _require_same_file(os.lstat(part_path), verified)
    if dest_file.is_symlink():
        raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "目标文件被替换为非法符号链接")
    if conflict_policy != "overwrite":
        exists_reg, matches = _dest_file_matches_verified(
            dest_file,
            expected_size=int(verified.st_size),
            verified_sha1_lower=verified_sha1_lower,
            is_live=is_live,
        )
        if exists_reg:
            if matches:
                _safe_unlink_regular_file(part_path)
                return ("unchanged", dest_file)
            if conflict_policy == "skip":
                _safe_unlink_regular_file(part_path)
                return ("skipped", dest_file)
            if conflict_policy == "keep_both":
                reused_conflict = _find_matching_conflict_copy(
                    dest_file,
                    expected_size=int(verified.st_size),
                    verified_sha1_lower=verified_sha1_lower,
                    is_live=is_live,
                )
                if reused_conflict is not None:
                    _safe_unlink_regular_file(part_path)
                    return ("unchanged", reused_conflict)
                conflict_path, reused = _publish_conflict_copy(
                    part,
                    part_path,
                    dest_file,
                    verified,
                    owner_ids,
                    provider_id=provider_id,
                    verified_sha1_lower=verified_sha1_lower,
                    is_live=is_live,
                )
                return ("unchanged" if reused else "conflict_kept_both", conflict_path)
    # Verify and publish while the part is still private; only the complete file
    # acquires the owner's public download mode. Own chmod/chown no longer alter
    # ctime before the last integrity check.
    os.fsync(fd)
    _require_same_file(os.lstat(part_path), verified)
    os.replace(part_path, dest_file)
    _apply_published_permissions_and_sync(fd, dest_file, owner_ids, provider_id=provider_id)
    return ("published", dest_file)

class TransferIoGuard:
    """Coordinates local partial-artifact file descriptors and upload-session writes with session epochs.

    Standalone gateway calls fall back to this permissive base implementation; `CloudSyncBackend`
    supplies an epoch-locked subclass so `logout_active_account(wipe_local_data=True)` and task
    deletion never race an open `.part` file handle or recreate `.part` / `.upload-session.json`
    artifacts after an account has been fenced off.
    """

    def __init__(
        self,
        *,
        max_state_bytes: int = MAX_UPLOAD_STATE_JSON_BYTES,
        filters: dict[str, Any] | None = None,
        upload_limit_kbps: int = 0,
        download_limit_kbps: int = 0,
        conflict_policy: str = "conflict_copy",
        direction: str | None = None,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self.max_state_bytes = max(4096, int(max_state_bytes))
        self.filters: dict[str, Any] = _normalize_task_filters(filters) if filters is not None else _default_task_filters()
        self._upload_pacer = _BandwidthPacer(upload_limit_kbps)
        self._download_pacer = _BandwidthPacer(download_limit_kbps)
        self.conflict_policy: str = _normalize_conflict_policy(conflict_policy, direction=direction)
        self.wall_clock = wall_clock
        self._active_ledger: _ShardedTransferLedger | None = None
        self._ledger_ref_lock = threading.Lock()
        self._allow_pausing_flush_local = threading.local()
        self._last_ledger_flush_failed = False
        self.last_commit_result: tuple[str, Path | None] = ("published", None)

    def match_exclusion(self, rel_posix: str, file_size: int) -> str | None:
        return _match_exclusion_reason(rel_posix, file_size, self.filters)

    def recommended_chunk_bytes(self, direction: str) -> int:
        if direction == "upload":
            return self._upload_pacer.recommended_chunk_bytes()
        if direction == "download":
            return self._download_pacer.recommended_chunk_bytes()
        return TRANSFER_CHUNK_BYTES

    def pace_upload(self, num_bytes: int) -> None:
        self._upload_pacer.pace(num_bytes, is_live=self.is_live)

    def pace_download(self, num_bytes: int) -> None:
        self._download_pacer.pace(num_bytes, is_live=self.is_live)

    def record_transfer_event(
        self,
        *,
        path: str,
        direction: str,
        status: str,
        bytes_count: int,
        reason: str = "",
    ) -> None:
        """Record a per-file transfer history entry (no-op for standalone callers)."""

    def read_baseline_ledger(
        self,
        *,
        cloud_path: str,
        upload_state_factory: Callable[[str], Path] | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Read bidirectional sync baseline snapshot ledger."""
        return {}

    def save_baseline_ledger(
        self,
        files_map: dict[str, dict[str, Any]],
        *,
        cloud_path: str,
        upload_state_factory: Callable[[str], Path] | None = None,
    ) -> bool:
        """Persist bidirectional sync baseline snapshot ledger."""
        return self.is_live()

    def clear_baseline_ledger(
        self,
        *,
        upload_state_factory: Callable[[str], Path] | None = None,
    ) -> None:
        """Clear bidirectional sync baseline snapshot ledger."""

    def is_ledger_flush_live(self) -> bool:
        return self.is_live()

    def has_pending_ledger_changes(self) -> bool:
        with self._ledger_ref_lock:
            ledger = self._active_ledger
        if ledger is None:
            return False
        return ledger.has_pending_changes()

    def has_unflushed_ledger_failure(self) -> bool:
        with self._ledger_ref_lock:
            return self._last_ledger_flush_failed

    @contextlib.contextmanager
    def bind_transfer_ledger(self, ledger: _ShardedTransferLedger) -> Iterator[None]:
        with self._ledger_ref_lock:
            prev = self._active_ledger
            self._active_ledger = ledger
            self._last_ledger_flush_failed = False
        try:
            yield
        finally:
            flush_ok = True
            try:
                if ledger.has_pending_changes():
                    flush_ok = self.flush_active_ledger(allow_pausing=True)
            except Exception:
                flush_ok = False
            with self._ledger_ref_lock:
                if not flush_ok or ledger.has_pending_changes():
                    self._last_ledger_flush_failed = True
                self._active_ledger = prev

    def flush_active_ledger(self, *, allow_pausing: bool = False) -> bool:
        with self._ledger_ref_lock:
            ledger = self._active_ledger
        if ledger is None:
            return not self.has_unflushed_ledger_failure()
        prev_allow = bool(getattr(self._allow_pausing_flush_local, "active", False))
        if allow_pausing:
            self._allow_pausing_flush_local.active = True
        try:
            ok = bool(ledger.flush()) and not ledger.has_pending_changes()
            if ok:
                with self._ledger_ref_lock:
                    self._last_ledger_flush_failed = False
            return ok
        except Exception:
            with self._ledger_ref_lock:
                self._last_ledger_flush_failed = True
            raise
        finally:
            if allow_pausing:
                self._allow_pausing_flush_local.active = prev_allow

    def upload_read(self):
        """Standalone transfers don't need account/task quiescence tracking."""
        return contextlib.nullcontext()

    def ensure_download_space(self, needed_bytes: int) -> None:
        """Production checks its data pool; standalone callers may supply their own policy."""

    def is_live(self) -> bool:
        return True

    @contextlib.contextmanager
    def open_part_writer(
        self,
        part_path: Path,
        dest_file: Path,
        *,
        save_root: Path,
        rel_posix: str,
    ) -> Iterator[BinaryIO | None]:
        if not self.is_live():
            yield None
            return
        missing_root: list[Path] = []
        curr_root = save_root
        while not curr_root.exists() and not curr_root.is_symlink():
            missing_root.append(curr_root)
            if curr_root.parent == curr_root:
                break
            curr_root = curr_root.parent
        for new_dir in reversed(missing_root):
            new_dir.mkdir(mode=0o755, exist_ok=True)
            try:
                os.chmod(new_dir, 0o755)
            except OSError:
                pass
        _prepare_safe_dest_path(save_root, rel_posix, create_dirs=True)
        if part_path.is_symlink():
            raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "断点分片文件包含非法符号链接")
        open_flags = (
            os.O_RDWR
            | os.O_CREAT
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_BINARY", 0)
        )
        fd = os.open(part_path, open_flags, 0o600)
        try:
            st_fd = os.fstat(fd)
            if not stat.S_ISREG(st_fd.st_mode):
                raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "断点分片文件必须为常规文件")
            if hasattr(os, "fchmod") and stat.S_IMODE(st_fd.st_mode) != 0o600:
                os.fchmod(fd, 0o600)
            pfh = os.fdopen(fd, "r+b")
        except Exception:
            os.close(fd)
            raise
        with pfh:
            yield pfh

    def discard_partial_file(self, part_path: Path) -> bool:
        if not self.is_live():
            return False
        _safe_unlink_regular_file(part_path)
        return True

    def verify_and_commit_part(
        self,
        part_path: Path,
        dest_file: Path,
        *,
        expected_size: int,
        expected_sha1_lower: str,
        conflict_policy: str = "overwrite",
    ) -> bool:
        if not self.is_live():
            return False
        with _open_regular_file_rb(part_path) as part:
            verified_pair = _verify_part_with_sha1(part, expected_size, expected_sha1_lower, self.is_live)
            if verified_pair is None or not self.is_live():
                return False
            verified, actual_sha1 = verified_pair
            self.last_commit_result = _publish_download(
                part,
                part_path,
                dest_file,
                verified,
                None,
                conflict_policy=conflict_policy,
                verified_sha1_lower=actual_sha1,
                is_live=self.is_live,
            )
            return True

    def read_upload_state(
        self,
        session_key: str,
        *,
        upload_state_factory: Callable[[str], Path] | None,
    ) -> dict[str, Any] | None:
        if not self.is_live() or upload_state_factory is None:
            return None
        sess_file = upload_state_factory(session_key)
        loaded = _read_bounded_private_json(sess_file, default=None, max_bytes=self.max_state_bytes)
        return loaded if isinstance(loaded, dict) else None

    def save_upload_state(
        self,
        session_key: str,
        payload: dict[str, Any],
        *,
        upload_state_factory: Callable[[str], Path] | None,
    ) -> bool:
        if not self.is_live():
            return False
        encoded = _encode_bounded_private_json(payload, max_bytes=self.max_state_bytes)
        if upload_state_factory is not None:
            sess_file = upload_state_factory(session_key)
            atomic_write_private_bytes(sess_file, encoded, mode=0o600)
        return True

    def read_upload_state_bytes(
        self,
        session_key: str,
        *,
        upload_state_factory: Callable[[str], Path] | None,
    ) -> bytes | None:
        if not self.is_live() or upload_state_factory is None:
            return None
        sess_file = upload_state_factory(session_key)
        if not sess_file.exists() and not sess_file.is_symlink():
            return None
        return read_regular_file_bytes(sess_file, max_bytes=self.max_state_bytes)

    def get_upload_state_size(
        self,
        session_key: str,
        *,
        upload_state_factory: Callable[[str], Path] | None,
    ) -> int:
        if not self.is_live() or upload_state_factory is None:
            return 0
        sess_file = upload_state_factory(session_key)
        try:
            st = os.lstat(sess_file)
            return int(st.st_size) if stat.S_ISREG(st.st_mode) else 0
        except FileNotFoundError:
            return 0

    def append_upload_state_bytes(
        self,
        session_key: str,
        data: bytes,
        *,
        upload_state_factory: Callable[[str], Path] | None,
    ) -> int | None:
        if not self.is_live():
            return None
        if len(data) > self.max_state_bytes:
            raise SecurityBoundaryError(
                "FILE_TOO_LARGE",
                "云同步状态元数据序列化体积超出安全读写上限",
                int(HTTPStatus.BAD_REQUEST),
            )
        if upload_state_factory is None:
            return len(data)
        sess_file = upload_state_factory(session_key)
        return _append_bounded_private_bytes(sess_file, data, max_bytes=self.max_state_bytes, mode=0o600)

    def clear_upload_state(
        self,
        session_key: str,
        *,
        upload_state_factory: Callable[[str], Path] | None,
    ) -> None:
        if not self.is_live() or upload_state_factory is None:
            return
        sess_file = upload_state_factory(session_key)
        sess_file.unlink(missing_ok=True)

    def read_transfer_ledger(
        self,
        *,
        upload_state_factory: Callable[[str], Path] | None = None,
    ) -> dict[str, Any]:
        header = self.read_upload_state("__transfer_ledger__", upload_state_factory=upload_state_factory)
        journal_raw = self.read_upload_state_bytes(
            TRANSFER_LEDGER_JOURNAL_KEY,
            upload_state_factory=upload_state_factory,
        )
        if not isinstance(header, dict) or not header:
            if not journal_raw:
                return {}
            merged_journal_only: dict[str, dict[str, Any]] = {}
            _replay_transfer_ledger_journal(journal_raw, merged_journal_only)
            if not merged_journal_only:
                return {}
            return {
                "version": 2,
                "direction": "",
                "completedFiles": merged_journal_only,
            }
        if header.get("version") == 2 and isinstance(header.get("shards"), list):
            merged_completed: dict[str, dict[str, Any]] = {}
            for raw_idx in header.get("shards", []):
                try:
                    idx = int(raw_idx)
                except (TypeError, ValueError):
                    continue
                if 0 <= idx < TRANSFER_LEDGER_SHARD_COUNT:
                    shard_doc = self.read_upload_state(
                        _ledger_shard_key(idx),
                        upload_state_factory=upload_state_factory,
                    )
                    if isinstance(shard_doc, dict) and isinstance(shard_doc.get("completedFiles"), dict):
                        for k, v in shard_doc["completedFiles"].items():
                            if isinstance(k, str) and isinstance(v, dict):
                                merged_completed[k] = dict(v)
            if journal_raw:
                _replay_transfer_ledger_journal(journal_raw, merged_completed)
            out: dict[str, Any] = {
                "version": 2,
                "direction": str(header.get("direction") or ""),
                "completedFiles": merged_completed,
            }
            if "partialFiles" in header:
                out["partialFiles"] = header["partialFiles"]
            return out
        v1_out = {**header, "version": 1}
        if journal_raw:
            raw_v1_completed = header.get("completedFiles") if isinstance(header.get("completedFiles"), dict) else {}
            merged_v1: dict[str, dict[str, Any]] = {
                k: dict(v)
                for k, v in raw_v1_completed.items()
                if isinstance(k, str) and isinstance(v, dict)
            }
            _replay_transfer_ledger_journal(journal_raw, merged_v1)
            v1_out["completedFiles"] = merged_v1
        return v1_out

    def save_transfer_ledger(
        self,
        payload: dict[str, Any],
        *,
        upload_state_factory: Callable[[str], Path] | None = None,
    ) -> bool:
        raw_completed = payload.get("completedFiles") if isinstance(payload.get("completedFiles"), dict) else {}
        buckets: list[dict[str, dict[str, Any]]] = [{} for _ in range(TRANSFER_LEDGER_SHARD_COUNT)]
        for k, v in raw_completed.items():
            if isinstance(k, str) and isinstance(v, dict):
                buckets[_ledger_shard_index(k)][k] = dict(v)
        active_shards = [idx for idx in range(TRANSFER_LEDGER_SHARD_COUNT) if buckets[idx]]
        header_doc: dict[str, Any] = {
            "version": 2,
            "direction": str(payload.get("direction") or ""),
            "shards": active_shards,
        }
        if "partialFiles" in payload:
            header_doc["partialFiles"] = payload["partialFiles"]

        # Pre-validate all shard & header payloads against `self.max_state_bytes` before writing any file
        for idx in active_shards:
            _encode_bounded_private_json({"completedFiles": buckets[idx]}, max_bytes=self.max_state_bytes)
        _encode_bounded_private_json(header_doc, max_bytes=self.max_state_bytes)

        for idx in active_shards:
            if not self.save_upload_state(
                _ledger_shard_key(idx),
                {"completedFiles": buckets[idx]},
                upload_state_factory=upload_state_factory,
            ):
                return False
        if not self.save_upload_state(
            "__transfer_ledger__",
            header_doc,
            upload_state_factory=upload_state_factory,
        ):
            return False
        active_set = set(active_shards)
        for idx in range(TRANSFER_LEDGER_SHARD_COUNT):
            if idx not in active_set:
                self.clear_upload_state(_ledger_shard_key(idx), upload_state_factory=upload_state_factory)
        self.clear_upload_state(TRANSFER_LEDGER_JOURNAL_KEY, upload_state_factory=upload_state_factory)
        return True

    def clear_transfer_ledger(
        self,
        *,
        upload_state_factory: Callable[[str], Path] | None = None,
    ) -> None:
        self.clear_upload_state("__transfer_ledger__", upload_state_factory=upload_state_factory)
        self.clear_upload_state(TRANSFER_LEDGER_JOURNAL_KEY, upload_state_factory=upload_state_factory)
        for idx in range(TRANSFER_LEDGER_SHARD_COUNT):
            self.clear_upload_state(_ledger_shard_key(idx), upload_state_factory=upload_state_factory)

    def _read_manifest_doc(
        self,
        manifest_key: str,
        *,
        upload_state_factory: Callable[[str], Path] | None = None,
    ) -> dict[str, Any] | None:
        if not self.is_live() or upload_state_factory is None:
            return None
        probe = upload_state_factory("__manifest_probe__")
        m_file = probe.parent / ".committed_manifests" / f"{manifest_key}.manifest.json"
        loaded = _read_bounded_private_json(m_file, default=None, max_bytes=self.max_state_bytes)
        return loaded if isinstance(loaded, dict) else None

    def _save_manifest_doc(
        self,
        manifest_key: str,
        payload: dict[str, Any],
        *,
        upload_state_factory: Callable[[str], Path] | None = None,
    ) -> bool:
        if not self.is_live():
            return False
        encoded = _encode_bounded_private_json(payload, max_bytes=self.max_state_bytes)
        if upload_state_factory is not None:
            probe = upload_state_factory("__manifest_probe__")
            m_dir = ensure_private_dir(probe.parent / ".committed_manifests", mode=0o700)
            atomic_write_private_bytes(m_dir / f"{manifest_key}.manifest.json", encoded, mode=0o600)
        return True

    def _clear_manifest_doc(
        self,
        manifest_key: str,
        *,
        upload_state_factory: Callable[[str], Path] | None = None,
    ) -> None:
        if not self.is_live() or upload_state_factory is None:
            return
        probe = upload_state_factory("__manifest_probe__")
        (probe.parent / ".committed_manifests" / f"{manifest_key}.manifest.json").unlink(missing_ok=True)

    def _find_legacy_manifest_scopes(
        self,
        *,
        norm_cloud: str,
        target_root_id: str,
        exclude_scope: str,
        upload_state_factory: Callable[[str], Path] | None = None,
    ) -> list[tuple[str, dict[str, Any]]]:
        if not self.is_live() or upload_state_factory is None or not target_root_id:
            return []
        probe = upload_state_factory("__manifest_probe__")
        m_dir = probe.parent / ".committed_manifests"
        if m_dir.is_symlink() or not m_dir.is_dir():
            return []
        matches: list[tuple[str, dict[str, Any]]] = []
        for header_path in sorted(m_dir.glob("*-header.manifest.json")):
            stem = header_path.name
            if not stem.endswith("-header.manifest.json"):
                continue
            scope = stem.removesuffix("-header.manifest.json")
            if not re.fullmatch(r"[0-9a-f]{16}", scope) or scope == exclude_scope:
                continue
            doc = self._read_manifest_doc(f"{scope}-header", upload_state_factory=upload_state_factory)
            if (
                isinstance(doc, dict)
                and doc.get("cloudPath") == norm_cloud
                and doc.get("targetRootId") == target_root_id
            ):
                matches.append((scope, doc))
        return matches

    def read_committed_upload_manifest(
        self,
        *,
        cloud_path: str,
        target_root_id: str,
        upload_state_factory: Callable[[str], Path] | None = None,
    ) -> dict[str, dict[str, Any]]:
        norm_cloud = (cloud_path or "/").rstrip("/") or "/"
        scope_digest = hashlib.sha256(norm_cloud.encode("utf-8")).hexdigest()[:16]
        active_scope = scope_digest
        header = self._read_manifest_doc(f"{scope_digest}-header", upload_state_factory=upload_state_factory)
        if (
            not isinstance(header, dict)
            or header.get("cloudPath") != norm_cloud
            or not target_root_id
            or header.get("targetRootId") != target_root_id
        ):
            legacy = self._find_legacy_manifest_scopes(
                norm_cloud=norm_cloud,
                target_root_id=target_root_id,
                exclude_scope=scope_digest,
                upload_state_factory=upload_state_factory,
            )
            if not legacy:
                return {}
            active_scope, header = legacy[0]
        merged: dict[str, dict[str, Any]] = {}
        for raw_idx in header.get("shards") or []:
            try:
                idx = int(raw_idx)
            except (TypeError, ValueError):
                continue
            if 0 <= idx < TRANSFER_LEDGER_SHARD_COUNT:
                shard_doc = self._read_manifest_doc(
                    f"{active_scope}-s{idx:02x}",
                    upload_state_factory=upload_state_factory,
                )
                if isinstance(shard_doc, dict) and isinstance(shard_doc.get("completedFiles"), dict):
                    for k, v in shard_doc["completedFiles"].items():
                        if isinstance(k, str) and isinstance(v, dict):
                            merged[k] = dict(v)
        return merged

    def save_committed_upload_manifest(
        self,
        completed_files: dict[str, dict[str, Any]],
        *,
        cloud_path: str,
        target_root_id: str,
        upload_state_factory: Callable[[str], Path] | None = None,
    ) -> bool:
        norm_cloud = (cloud_path or "/").rstrip("/") or "/"
        scope_digest = hashlib.sha256(norm_cloud.encode("utf-8")).hexdigest()[:16]
        buckets: list[dict[str, dict[str, Any]]] = [{} for _ in range(TRANSFER_LEDGER_SHARD_COUNT)]
        for k, v in (completed_files or {}).items():
            if isinstance(k, str) and isinstance(v, dict):
                buckets[_ledger_shard_index(k)][k] = dict(v)
        active_shards = [idx for idx in range(TRANSFER_LEDGER_SHARD_COUNT) if buckets[idx]]
        header_doc: dict[str, Any] = {
            "version": 2,
            "cloudPath": norm_cloud,
            "targetRootId": target_root_id,
            "shards": active_shards,
        }
        for idx in active_shards:
            _encode_bounded_private_json({"completedFiles": buckets[idx]}, max_bytes=self.max_state_bytes)
        _encode_bounded_private_json(header_doc, max_bytes=self.max_state_bytes)
        for idx in active_shards:
            if not self._save_manifest_doc(
                f"{scope_digest}-s{idx:02x}",
                {"completedFiles": buckets[idx]},
                upload_state_factory=upload_state_factory,
            ):
                return False
        if not self._save_manifest_doc(
            f"{scope_digest}-header",
            header_doc,
            upload_state_factory=upload_state_factory,
        ):
            return False
        active_set = set(active_shards)
        for idx in range(TRANSFER_LEDGER_SHARD_COUNT):
            if idx not in active_set:
                self._clear_manifest_doc(
                    f"{scope_digest}-s{idx:02x}",
                    upload_state_factory=upload_state_factory,
                )
        for legacy_scope, _ in self._find_legacy_manifest_scopes(
            norm_cloud=norm_cloud,
            target_root_id=target_root_id,
            exclude_scope=scope_digest,
            upload_state_factory=upload_state_factory,
        ):
            self._clear_manifest_doc(f"{legacy_scope}-header", upload_state_factory=upload_state_factory)
            for idx in range(TRANSFER_LEDGER_SHARD_COUNT):
                self._clear_manifest_doc(f"{legacy_scope}-s{idx:02x}", upload_state_factory=upload_state_factory)
        return True


class _ShardedTransferLedger:
    """Hash-sharded transfer ledger with batched append-only journal and periodic shard compaction."""

    def __init__(
        self,
        *,
        direction: str,
        guard: TransferIoGuard,
        upload_state_factory: Callable[[str], Path] | None,
        completed_files: dict[str, dict[str, Any]],
        partial_files: Any,
        journal_flush_entries: int = TRANSFER_LEDGER_JOURNAL_FLUSH_ENTRIES,
        journal_flush_bytes: int = TRANSFER_LEDGER_JOURNAL_FLUSH_BYTES,
        journal_flush_sec: float = TRANSFER_LEDGER_JOURNAL_FLUSH_SEC,
        compact_max_bytes: int = TRANSFER_LEDGER_COMPACT_MAX_BYTES,
        compact_max_entries: int = TRANSFER_LEDGER_COMPACT_MAX_ENTRIES,
    ) -> None:
        self.direction = direction
        self.guard = guard
        self.upload_state_factory = upload_state_factory
        self.completed_files = completed_files
        self.partial_files = partial_files
        self.journal_flush_entries = max(1, int(journal_flush_entries))
        self.journal_flush_bytes = max(256, int(journal_flush_bytes))
        self.journal_flush_sec = max(0.0, float(journal_flush_sec))
        self.compact_max_bytes = max(1024, int(compact_max_bytes))
        self.compact_max_entries = max(1, int(compact_max_entries))
        self._lock = threading.RLock()
        self._buckets: list[dict[str, dict[str, Any]]] = [{} for _ in range(TRANSFER_LEDGER_SHARD_COUNT)]
        for k, v in completed_files.items():
            self._buckets[_ledger_shard_index(k)][k] = v
        self._persisted_shards: list[int] = self._active_shards()
        self._persisted_header_written: bool = False
        self._persisted_partials_snapshot: Any = None
        self._pending_ops: list[list[Any]] = []
        self._pending_bytes: int = 0
        self._pending_transferred_bytes: int = 0
        self._last_flush_mono: float = time.monotonic()
        self._dirty_shards: set[int] = set()
        initial_journal_bytes = self.guard.get_upload_state_size(
            TRANSFER_LEDGER_JOURNAL_KEY,
            upload_state_factory=self.upload_state_factory,
        )
        self._journal_bytes: int = initial_journal_bytes
        self._journal_entries: int = 0
        self._journal_tail_verified: bool = initial_journal_bytes == 0
        if initial_journal_bytes > 0:
            # Existing uncompacted journal on disk may hold deltas for any shard.
            self._dirty_shards.update(range(TRANSFER_LEDGER_SHARD_COUNT))

    def _active_shards(self) -> list[int]:
        return [idx for idx in range(TRANSFER_LEDGER_SHARD_COUNT) if self._buckets[idx]]

    def _effective_compact_bytes(self) -> int:
        return min(self.compact_max_bytes, max(512, self.guard.max_state_bytes // 2))

    def _snapshot_partials(self) -> Any:
        if isinstance(self.partial_files, set):
            return sorted(self.partial_files)
        if isinstance(self.partial_files, dict):
            return {
                k: (dict(v) if isinstance(v, dict) else copy.deepcopy(v))
                for k, v in self.partial_files.items()
            }
        if isinstance(self.partial_files, list):
            return list(self.partial_files)
        return copy.deepcopy(self.partial_files)

    def _partial_files_changed(self) -> bool:
        if not self._persisted_header_written:
            return True
        snap = self._persisted_partials_snapshot
        pf = self.partial_files
        if isinstance(pf, set):
            if not isinstance(snap, list) or len(pf) != len(snap):
                return True
            return sorted(pf) != snap
        if isinstance(pf, dict):
            if not isinstance(snap, dict) or len(pf) != len(snap):
                return True
            if not pf:
                return False
            return pf != snap
        return pf != snap

    def _header_doc(self, *, shards: list[int] | None = None, partial_snapshot: Any = None) -> dict[str, Any]:
        resolved_partials = (
            self._snapshot_partials()
            if partial_snapshot is None
            else partial_snapshot
        )
        return {
            "version": 2,
            "direction": self.direction,
            "shards": list(self._persisted_shards if shards is None else shards),
            "partialFiles": resolved_partials,
        }

    def has_pending_changes(self) -> bool:
        with self._lock:
            return bool(self._pending_ops)

    @staticmethod
    def _estimate_op_bytes(rel_posix: str, record: dict[str, Any] | None = None) -> int:
        # Lightweight O(1) estimate avoiding per-file json.dumps while keeping byte-interval flushing accurate.
        est = len(rel_posix.encode("utf-8")) + 24
        if record is not None:
            est += len(record) * 28
            for v in record.values():
                if isinstance(v, str):
                    est += len(v)
                elif isinstance(v, list):
                    est += len(v) * 16
        return est

    def _should_auto_flush_locked(self, now_mono: float) -> bool:
        if not self._pending_ops:
            return False
        return (
            len(self._pending_ops) >= self.journal_flush_entries
            or self._pending_bytes >= self.journal_flush_bytes
            or self._pending_transferred_bytes >= PROGRESS_PERSIST_INTERVAL_BYTES
            or (now_mono - self._last_flush_mono) >= self.journal_flush_sec
        )

    def _ensure_header_persisted_locked(self) -> bool:
        if self._persisted_header_written:
            return True
        snap = self._snapshot_partials()
        hdr = self._header_doc(shards=self._persisted_shards, partial_snapshot=snap)
        if not self.guard.save_upload_state(
            "__transfer_ledger__",
            hdr,
            upload_state_factory=self.upload_state_factory,
        ):
            return False
        self._persisted_header_written = True
        self._persisted_partials_snapshot = snap
        return True

    def flush_all(self) -> bool:
        with self._lock:
            active = self._active_shards()
            snap = self._snapshot_partials()
            hdr = self._header_doc(shards=active, partial_snapshot=snap)
            for idx in active:
                _encode_bounded_private_json({"completedFiles": self._buckets[idx]}, max_bytes=self.guard.max_state_bytes)
            _encode_bounded_private_json(hdr, max_bytes=self.guard.max_state_bytes)
            for idx in active:
                if not self.guard.save_upload_state(
                    _ledger_shard_key(idx),
                    {"completedFiles": self._buckets[idx]},
                    upload_state_factory=self.upload_state_factory,
                ):
                    return False
            if not self.guard.save_upload_state(
                "__transfer_ledger__",
                hdr,
                upload_state_factory=self.upload_state_factory,
            ):
                return False
            self._persisted_shards = active
            self._persisted_header_written = True
            self._persisted_partials_snapshot = snap
            active_set = set(active)
            for idx in range(TRANSFER_LEDGER_SHARD_COUNT):
                if idx not in active_set:
                    self.guard.clear_upload_state(
                        _ledger_shard_key(idx),
                        upload_state_factory=self.upload_state_factory,
                    )
            self.guard.clear_upload_state(
                TRANSFER_LEDGER_JOURNAL_KEY,
                upload_state_factory=self.upload_state_factory,
            )
            self._pending_ops.clear()
            self._pending_bytes = 0
            self._pending_transferred_bytes = 0
            self._dirty_shards.clear()
            self._journal_bytes = 0
            self._journal_entries = 0
            self._journal_tail_verified = True
            self._last_flush_mono = time.monotonic()
            return True

    def compact(self) -> bool:
        """Compact dirty shards into v2 snapshot files and header before clearing the journal."""
        with self._lock:
            dirty = sorted(self._dirty_shards)
            active = self._active_shards()
            snap = self._snapshot_partials()
            hdr = self._header_doc(shards=active, partial_snapshot=snap)
            # Pre-validate all dirty non-empty shards and header before modifying disk.
            for idx in dirty:
                if self._buckets[idx]:
                    _encode_bounded_private_json(
                        {"completedFiles": self._buckets[idx]},
                        max_bytes=self.guard.max_state_bytes,
                    )
            _encode_bounded_private_json(hdr, max_bytes=self.guard.max_state_bytes)

            # 1. Write all dirty non-empty shards first.
            for idx in dirty:
                if self._buckets[idx]:
                    if not self.guard.save_upload_state(
                        _ledger_shard_key(idx),
                        {"completedFiles": self._buckets[idx]},
                        upload_state_factory=self.upload_state_factory,
                    ):
                        return False
            # 2. Write v2 header referencing all active shards.
            if not self.guard.save_upload_state(
                "__transfer_ledger__",
                hdr,
                upload_state_factory=self.upload_state_factory,
            ):
                return False
            self._persisted_shards = active
            self._persisted_header_written = True
            self._persisted_partials_snapshot = snap
            # 3. Clear any dirty shards that became empty.
            for idx in dirty:
                if not self._buckets[idx]:
                    self.guard.clear_upload_state(
                        _ledger_shard_key(idx),
                        upload_state_factory=self.upload_state_factory,
                    )
            # 4. Only after shards and header are safely persisted, clear/truncate the journal.
            self.guard.clear_upload_state(
                TRANSFER_LEDGER_JOURNAL_KEY,
                upload_state_factory=self.upload_state_factory,
            )
            self._pending_ops.clear()
            self._pending_bytes = 0
            self._pending_transferred_bytes = 0
            self._dirty_shards.clear()
            self._journal_bytes = 0
            self._journal_entries = 0
            self._journal_tail_verified = True
            self._last_flush_mono = time.monotonic()
            return True

    def flush(self) -> bool:
        """Flush buffered delta entries to the append-only journal and compact when bounded threshold is reached."""
        with self._lock:
            if not self._pending_ops:
                return True
            if not self._ensure_header_persisted_locked():
                return False
            if not self._journal_tail_verified:
                existing_raw = self.guard.read_upload_state_bytes(
                    TRANSFER_LEDGER_JOURNAL_KEY,
                    upload_state_factory=self.upload_state_factory,
                )
                if existing_raw is None:
                    if not self.guard.is_ledger_flush_live():
                        return False
                    self._journal_bytes = 0
                    self._journal_tail_verified = True
                else:
                    self._journal_bytes = len(existing_raw)
                    if _journal_has_truncated_tail(existing_raw):
                        # Compact recovered valid state + pending ops into v2 shards before removing the broken tail,
                        # so a truncated trailing record can never become an unrecoverable middle record on future appends.
                        return self.compact()
                    self._journal_tail_verified = True
            batch = self._pending_ops
            encoded_line = _encode_bounded_private_json(
                {"ops": batch},
                max_bytes=self.guard.max_state_bytes,
            )
            prefix_bytes = 1 if self._journal_bytes > 0 else 0
            if self._journal_bytes + prefix_bytes + len(encoded_line) > self.guard.max_state_bytes:
                return self.compact()
            try:
                new_size = self.guard.append_upload_state_bytes(
                    TRANSFER_LEDGER_JOURNAL_KEY,
                    encoded_line,
                    upload_state_factory=self.upload_state_factory,
                )
            except OSError:
                self._journal_tail_verified = False
                raise
            if new_size is None:
                return False
            self._journal_bytes = new_size
            self._journal_entries += len(batch)
            self._journal_tail_verified = True
            self._pending_ops = []
            self._pending_bytes = 0
            self._pending_transferred_bytes = 0
            self._last_flush_mono = time.monotonic()
            if (
                self._journal_bytes >= self._effective_compact_bytes()
                or self._journal_entries >= self.compact_max_entries
            ):
                return self.compact()
            return True

    def flush_header_if_changed(self) -> bool:
        with self._lock:
            if not self._partial_files_changed():
                return True
            snap = self._snapshot_partials()
            hdr = self._header_doc(shards=self._persisted_shards, partial_snapshot=snap)
            if not self.guard.save_upload_state(
                "__transfer_ledger__",
                hdr,
                upload_state_factory=self.upload_state_factory,
            ):
                return False
            self._persisted_header_written = True
            self._persisted_partials_snapshot = snap
            return True

    def record_completed(self, rel_posix: str, record: dict[str, Any]) -> bool:
        with self._lock:
            idx = _ledger_shard_index(rel_posix)
            self.completed_files[rel_posix] = record
            self._buckets[idx][rel_posix] = record
            self._dirty_shards.add(idx)
            self._pending_ops.append(["set", rel_posix, record])
            self._pending_bytes += self._estimate_op_bytes(rel_posix, record)
            rec_size = record.get("size")
            if isinstance(rec_size, int) and not isinstance(rec_size, bool) and rec_size > 0:
                self._pending_transferred_bytes += rec_size
            if self._should_auto_flush_locked(time.monotonic()):
                return self.flush()
            return True

    def remove_completed(self, rel_posix: str) -> bool:
        with self._lock:
            if rel_posix not in self.completed_files:
                return True
            idx = _ledger_shard_index(rel_posix)
            self.completed_files.pop(rel_posix, None)
            self._buckets[idx].pop(rel_posix, None)
            self._dirty_shards.add(idx)
            self._pending_ops.append(["del", rel_posix])
            self._pending_bytes += self._estimate_op_bytes(rel_posix)
            if self._should_auto_flush_locked(time.monotonic()):
                return self.flush()
            return True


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
        conflict_policy: str = DEFAULT_DOWNLOAD_CONFLICT_POLICY,
        verify_content: bool = False,
    ) -> dict[str, Any]:
        """Execute a real resumable upload or download batch with 64 KiB streaming buffers.

        Regular incremental uploads (verify_content=False) may fast-skip re-reading unchanged local
        files when persisted stat identity and live remote confirmation match. Callers requesting
        explicit full content verification (verify_content=True) bypass the stat cache and always
        read local file bytes.
        """


INTERNAL_STAGING_DIR_NAMES = frozenset(
    {
        ".xiaomi-plugin-hub-staging", ".xiaomi-pcbackup-staging",
        ".pcbackup-staging",
        ".webdav-history",
    }
)


def _collect_local_regular_files(
    host_nas_dir: Path,
    *,
    filters: dict[str, Any] | None = None,
    on_excluded: Callable[[str, int, str], None] | None = None,
) -> list[tuple[str, Path, int, os.stat_result]]:
    try:
        raw_st = os.lstat(host_nas_dir)
    except FileNotFoundError as exc:
        raise SecurityBoundaryError(
            "SOURCE_DIR_MISSING",
            "NAS 同步源目录不存在或已移除，请确认目录存在后再启动上传",
            int(HTTPStatus.CONFLICT),
        ) from exc
    except OSError as exc:
        raise SecurityBoundaryError(
            "SOURCE_DIR_UNREADABLE",
            "无法读取 NAS 同步源目录，请检查目录权限或存储状态",
            int(HTTPStatus.CONFLICT),
        ) from exc
    if stat.S_ISLNK(raw_st.st_mode):
        raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "本地同步源目录存在非法符号链接")
    if not stat.S_ISDIR(raw_st.st_mode):
        raise SecurityBoundaryError(
            "SOURCE_DIR_MISSING",
            "NAS 同步源路径不是目录，请重新选择目录",
            int(HTTPStatus.CONFLICT),
        )
    save_root = host_nas_dir.resolve()
    try:
        root_st = os.lstat(save_root)
    except FileNotFoundError as exc:
        raise SecurityBoundaryError(
            "SOURCE_DIR_MISSING",
            "NAS 同步源目录不存在或已移除，请确认目录存在后再启动上传",
            int(HTTPStatus.CONFLICT),
        ) from exc
    except OSError as exc:
        raise SecurityBoundaryError(
            "SOURCE_DIR_UNREADABLE",
            "无法读取 NAS 同步源目录，请检查目录权限或存储状态",
            int(HTTPStatus.CONFLICT),
        ) from exc
    if stat.S_ISLNK(root_st.st_mode) or not stat.S_ISDIR(root_st.st_mode):
        raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "本地同步源目录存在非法符号链接")

    collected: list[tuple[str, Path, int, os.stat_result]] = []

    def _walk(cur_dir: Path, rel_prefix: str) -> None:
        try:
            entries = sorted(cur_dir.iterdir(), key=lambda p: p.name)
        except FileNotFoundError as exc:
            if not rel_prefix:
                raise SecurityBoundaryError(
                    "SOURCE_DIR_MISSING",
                    "NAS 同步源目录不存在或已移除，请确认目录存在后再启动上传",
                    int(HTTPStatus.CONFLICT),
                ) from exc
            raise
        except OSError as exc:
            if not rel_prefix:
                raise SecurityBoundaryError(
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
                raise SecurityBoundaryError("SYMLINK_FORBIDDEN", f"拒绝同步符号链接节点: {name}")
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


PRE_HASH_115_BYTES = 128 * 1024
DEFAULT_115_PART_BYTES = 20 * 1024 * 1024
DEFAULT_ALIPAN_PART_BYTES = 4 * 1024 * 1024
PROVIDER_USER_AGENT = "XiaomiNASPluginHub/1.0"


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
        raise SecurityBoundaryError("CLOUD_PATH_TRAVERSAL_DENIED", f"远端文件或目录名称非法: {raw_name!r}")
    if raw_name in INTERNAL_STAGING_DIR_NAMES or (raw_name.startswith((".115sync.", ".aliyundrivesync.")) and raw_name.endswith(".part")):
        raise SecurityBoundaryError("CLOUD_RESERVED_LOCAL_NAME", f"云端条目使用本地插件保留名称: {raw_name!r}")
    return raw_name


def _prepare_safe_dest_path(save_root: Path, rel_posix: str, *, create_dirs: bool = True) -> Path:
    rel_obj = Path(rel_posix)
    if rel_obj.is_absolute() or ".." in rel_obj.parts or not rel_obj.parts:
        raise SecurityBoundaryError("CLOUD_PATH_TRAVERSAL_DENIED", "远端文件路径包含越权路径段")
    walk_dir = save_root
    for seg in rel_obj.parts[:-1]:
        walk_dir = walk_dir / seg
        if walk_dir.exists() or walk_dir.is_symlink():
            st_dir = os.lstat(walk_dir)
            if stat.S_ISLNK(st_dir.st_mode):
                raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "目标子目录包含非法符号链接")
            if not stat.S_ISDIR(st_dir.st_mode):
                raise SecurityBoundaryError(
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
                raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "目标子目录包含非法符号链接")
            if created_here:
                try:
                    os.chmod(walk_dir, 0o755)
                except OSError:
                    pass
    dest_file = walk_dir / rel_obj.parts[-1]
    if dest_file.exists() or dest_file.is_symlink():
        st_dest = os.lstat(dest_file)
        if stat.S_ISLNK(st_dest.st_mode):
            raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "目标文件包含非法符号链接")
        if stat.S_ISDIR(st_dest.st_mode):
            raise SecurityBoundaryError(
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
            raise SecurityBoundaryError(
                "CLOUD_PATH_CONFLICT",
                f"云端目录存在重名文件冲突，无法安全下载到同一本地路径: {rel_posix!r}",
                int(HTTPStatus.CONFLICT),
            )
        if rel_posix in remote_folders:
            raise SecurityBoundaryError(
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
                raise SecurityBoundaryError(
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
            raise SecurityBoundaryError(
                "CLOUD_PATH_CONFLICT",
                f"云端条目 {prev_rel!r} 与 {rel_posix!r} 映射到同一本地目标路径，已拒绝覆盖下载",
                int(HTTPStatus.CONFLICT),
            )
        seen_dest_keys[dest_key] = rel_posix
        if os.name == "nt":
            win_key = "/".join(seg.rstrip(" .").lower() for seg in Path(rel_posix).parts)
            prev_win = seen_win_keys.get(win_key)
            if prev_win is not None:
                raise SecurityBoundaryError(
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


def _read_http_error_body_safe(
    exc: urllib.error.HTTPError,
    *,
    max_bytes: int = 8192,
) -> bytes:
    """Safely read an HTTPError body once while always closing the underlying response socket."""
    try:
        raw = exc.read(max_bytes)
        return bytes(raw) if isinstance(raw, (bytes, bytearray)) else b""
    except (ValueError, OSError, AttributeError):
        return b""
    finally:
        try:
            exc.close()
        except Exception:
            pass


def _map_storage_http_error(
    exc: Exception,
    *,
    fallback_mapper: Callable[[Exception], CloudProviderError] | None = None,
    allow_not_found: bool = False,
) -> CloudProviderError:
    """Map OSS / CDN storage node errors without falsely treating presigned 401/403 as OAuth expiry."""
    if isinstance(exc, CloudProviderError):
        return exc
    if isinstance(exc, urllib.error.HTTPError):
        code = exc.code
        err_body = _read_http_error_body_safe(exc, max_bytes=8192).decode("utf-8", errors="ignore").lower()
        if allow_not_found and (code == 404 or "nosuchupload" in err_body):
            return CloudProviderError("not_found", f"远端上传会话或文件不存在或已过期 (HTTP {code})")
        return CloudProviderError("network_error", f"云端存储节点响应异常 (HTTP {code})")
    if fallback_mapper is not None:
        return fallback_mapper(exc)
    return CloudProviderError("network_error", "暂时无法连接云端存储传输节点")


def _origin_key(parsed: urllib.parse.SplitResult) -> tuple[str, str, int]:
    scheme = parsed.scheme.lower()
    raw_host = (parsed.hostname or "").strip("[]")
    try:
        host = raw_host.encode("idna").decode("ascii").lower().rstrip(".") if raw_host else ""
    except UnicodeError:
        host = raw_host.lower().rstrip(".")
    port = parsed.port if parsed.port is not None else (443 if scheme == "https" else 80)
    return (scheme, host, port)


def _extract_loopback_test_origins(api_base: str) -> frozenset[tuple[str, str, int]]:
    try:
        parsed = urllib.parse.urlsplit(str(api_base or "").strip())
        _ = parsed.port
    except ValueError:
        return frozenset()
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc or not parsed.hostname:
        return frozenset()
    host = parsed.hostname.lower().rstrip(".")
    if host in ("127.0.0.1", "::1", "localhost"):
        return frozenset({_origin_key(parsed)})
    return frozenset()


def _validate_provider_transfer_url(
    raw_url: str,
    *,
    context: str = "transfer",
    resolve_dns: bool = True,
    allowed_origins: frozenset[tuple[str, str, int]] = frozenset(),
) -> str:
    cleaned = str(raw_url or "").strip()
    if not cleaned or any(ord(c) < 32 or ord(c) == 127 for c in cleaned):
        raise CloudProviderError("provider_error", f"{context} URL 包含非法控制字符或为空")
    try:
        parsed = urllib.parse.urlsplit(cleaned)
        raw_port = parsed.port
    except ValueError as exc:
        raise CloudProviderError("provider_error", f"{context} URL 格式非法") from exc
    if raw_port is not None and not (1 <= raw_port <= 65535):
        raise CloudProviderError("provider_error", f"{context} URL 端口超出合法范围")
    scheme = parsed.scheme.lower()
    raw_hostname = parsed.hostname
    if scheme not in ("http", "https") or not parsed.netloc or not raw_hostname:
        raise CloudProviderError("provider_error", f"{context} URL 仅允许 http/https 协议且必须包含主机名")
    if "\\" in parsed.netloc or "\\" in raw_hostname:
        raise CloudProviderError("provider_error", f"{context} URL 主机名包含非法反斜杠字符")
    if parsed.username or parsed.password:
        raise CloudProviderError("provider_error", f"{context} URL 不允许内嵌认证凭据")
    try:
        host = raw_hostname.strip("[]").encode("idna").decode("ascii").lower().rstrip(".")
    except UnicodeError as exc:
        raise CloudProviderError("provider_error", f"{context} URL 主机名编码无效") from exc
    if not host or "%" in raw_hostname or "%" in host:
        raise CloudProviderError("provider_error", f"{context} URL 包含非法主机名或作用域标识")
    if allowed_origins and _origin_key(parsed) in allowed_origins:
        return cleaned
    if (
        host in ("localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback")
        or host.endswith(".localhost")
        or host.endswith(".local")
        or host.endswith(".lan")
    ):
        raise CloudProviderError("provider_error", f"{context} URL 指向本地或局域网内部域名，已拒绝")

    def _check_ip(ip_str: str) -> None:
        clean_ip = ip_str.split("%", 1)[0]
        ip_obj = ipaddress.ip_address(clean_ip)
        if any(is_forbidden_ssrf_ip(cand) for cand in unwrap_ip_addresses(ip_obj)):
            raise CloudProviderError("provider_error", f"{context} URL 指向内网、回环或保留地址，已拒绝")

    try:
        _check_ip(host)
    except ValueError:
        labels = [lbl for lbl in host.split(".") if lbl]
        if labels and all(re.fullmatch(r"(?:[0-9]+|0x[0-9a-f]+)", lbl) for lbl in labels):
            raise CloudProviderError("provider_error", f"{context} URL 使用非规范数字 IPv4 地址，已拒绝")
        try:
            packed = socket.inet_aton(host)
            _check_ip(str(ipaddress.IPv4Address(packed)))
            raise CloudProviderError("provider_error", f"{context} URL 使用非标准编码 IPv4 地址，已拒绝")
        except OSError:
            pass
        if resolve_dns:
            eff_port = raw_port or (443 if scheme == "https" else 80)
            try:
                infos = socket.getaddrinfo(host, eff_port, type=socket.SOCK_STREAM)
                for info in infos:
                    _check_ip(info[4][0])
            except CloudProviderError:
                raise
            except OSError:
                pass
    return cleaned


def _resolve_validated_transfer_infos(
    host: str,
    port: int,
    *,
    scheme: str,
    context: str,
    allowed_origins: frozenset[tuple[str, str, int]],
    fail_on_dns_error: bool,
) -> list[tuple[Any, ...]]:
    try:
        clean_host = host.strip("[]").encode("idna").decode("ascii").lower().rstrip(".")
    except UnicodeError as exc:
        raise CloudProviderError("provider_error", f"{context} 连接主机名编码无效") from exc
    if not clean_host or "%" in host or "%" in clean_host or "\\" in host:
        raise CloudProviderError("provider_error", f"{context} 连接包含非法主机名或作用域标识")

    if allowed_origins and (scheme, clean_host, int(port)) in allowed_origins:
        if clean_host in ("127.0.0.1", "::1"):
            af = socket.AF_INET6 if ":" in clean_host else socket.AF_INET
            sa: tuple[Any, ...] = (clean_host, int(port), 0, 0) if ":" in clean_host else (clean_host, int(port))
            return [(af, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sa)]
        infos = socket.getaddrinfo(clean_host, int(port), type=socket.SOCK_STREAM)
        if not infos:
            raise OSError(f"No address info returned for {clean_host!r}")
        for info in infos:
            raw_ip = str(info[4][0])
            if "%" in raw_ip:
                raise CloudProviderError("provider_error", f"{context} 测试回环白名单域名解析为带作用域地址，已拒绝")
            ip_obj = ipaddress.ip_address(raw_ip)
            if not any(cand.is_loopback for cand in unwrap_ip_addresses(ip_obj)):
                raise CloudProviderError("provider_error", f"{context} 测试回环白名单域名解析为非回环地址，已拒绝")
        return list(infos)

    host_netloc = f"[{clean_host}]" if ":" in clean_host else clean_host
    _validate_provider_transfer_url(
        f"{scheme}://{host_netloc}:{int(port)}/",
        context=context,
        resolve_dns=False,
        allowed_origins=allowed_origins,
    )

    try:
        ip_literal = ipaddress.ip_address(clean_host)
    except ValueError:
        ip_literal = None

    if ip_literal is not None:
        af = socket.AF_INET6 if ip_literal.version == 6 else socket.AF_INET
        sa = (str(ip_literal), int(port), 0, 0) if ip_literal.version == 6 else (str(ip_literal), int(port))
        return [(af, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sa)]

    try:
        infos = socket.getaddrinfo(clean_host, int(port), type=socket.SOCK_STREAM)
    except OSError:
        if fail_on_dns_error:
            raise
        return []

    if not infos:
        if fail_on_dns_error:
            raise OSError(f"No address info returned for {clean_host!r}")
        return []

    for info in infos:
        raw_ip = str(info[4][0])
        if "%" in raw_ip:
            raise CloudProviderError("provider_error", f"{context} URL 解析到带作用域标识的地址，已拒绝")
        resolved_ip = ipaddress.ip_address(raw_ip)
        if any(is_forbidden_ssrf_ip(cand) for cand in unwrap_ip_addresses(resolved_ip)):
            raise CloudProviderError("provider_error", f"{context} URL 指向内网、回环或保留地址，已拒绝")
    return list(infos)


def _connect_pinned_transfer_socket(
    address: tuple[str, int],
    timeout: Any = socket._GLOBAL_DEFAULT_TIMEOUT,
    source_address: tuple[str, int] | None = None,
    *,
    scheme: str,
    allowed_origins: frozenset[tuple[str, str, int]],
    pinned_addrs: tuple[tuple[str, str, int], list[tuple[Any, ...]]] | None = None,
) -> socket.socket:
    host, port = address
    raw_clean_host = host.strip("[]").lower().rstrip(".")
    try:
        clean_host = raw_clean_host.encode("idna").decode("ascii").lower().rstrip(".")
    except UnicodeError:
        clean_host = raw_clean_host
    target_key = (scheme, clean_host, int(port))
    if pinned_addrs is not None and pinned_addrs[0] == target_key and pinned_addrs[1]:
        infos = pinned_addrs[1]
        for info in infos:
            raw_ip = str(info[4][0])
            if "%" in raw_ip:
                raise CloudProviderError("provider_error", f"{scheme} 连接目标包含作用域标识，已拒绝")
            ip_obj = ipaddress.ip_address(raw_ip)
            candidates = unwrap_ip_addresses(ip_obj)
            if not (allowed_origins and target_key in allowed_origins and any(c.is_loopback for c in candidates)):
                if any(is_forbidden_ssrf_ip(cand) for cand in candidates):
                    raise CloudProviderError("provider_error", f"{scheme} 连接目标指向内网、回环或保留地址，已拒绝")
    else:
        infos = _resolve_validated_transfer_infos(
            host,
            int(port),
            scheme=scheme,
            context=f"{scheme} connect",
            allowed_origins=allowed_origins,
            fail_on_dns_error=True,
        )

    last_err: OSError | None = None
    for af, socktype, proto, _canonname, sa in infos:
        sock: socket.socket | None = None
        try:
            sock = socket.socket(af, socktype, proto)
            if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(sa)
            return sock
        except OSError as exc:
            last_err = exc
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
    if last_err is not None:
        raise last_err
    raise OSError(f"No address info returned for {clean_host!r}")


class _PinnedHTTPHandler(urllib.request.HTTPHandler):
    def __init__(
        self,
        debuglevel: int = 0,
        *,
        allowed_origins: frozenset[tuple[str, str, int]] = frozenset(),
    ) -> None:
        super().__init__(debuglevel=debuglevel)
        self.allowed_origins = allowed_origins

    def http_open(self, req: urllib.request.Request) -> Any:
        if getattr(req, "_tunnel_host", None) or (req.selector and not str(req.selector).startswith("/")):
            raise CloudProviderError("provider_error", "禁止通过外部 HTTP 代理转发云盘请求")
        allowed = self.allowed_origins
        pinned = getattr(req, "_pinned_transfer_addrs", None)

        class _PinnedHTTPConn(http.client.HTTPConnection):
            def __init__(self, host: str, port: int | None = None, **kwargs: Any) -> None:
                super().__init__(host, port, **kwargs)
                self._create_connection = (
                    lambda addr, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None: (
                        _connect_pinned_transfer_socket(
                            addr,
                            timeout,
                            source_address,
                            scheme="http",
                            allowed_origins=allowed,
                            pinned_addrs=pinned,
                        )
                    )
                )

        return self.do_open(_PinnedHTTPConn, req)


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(
        self,
        debuglevel: int | None = None,
        context: Any = None,
        check_hostname: bool | None = None,
        *,
        allowed_origins: frozenset[tuple[str, str, int]] = frozenset(),
    ) -> None:
        super().__init__(debuglevel=debuglevel, context=context, check_hostname=check_hostname)
        self.allowed_origins = allowed_origins

    def https_open(self, req: urllib.request.Request) -> Any:
        if getattr(req, "_tunnel_host", None) or (req.selector and not str(req.selector).startswith("/")):
            raise CloudProviderError("provider_error", "禁止通过外部 HTTPS 代理隧道转发云盘请求")
        allowed = self.allowed_origins
        pinned = getattr(req, "_pinned_transfer_addrs", None)

        class _PinnedHTTPSConn(http.client.HTTPSConnection):
            def __init__(self, host: str, port: int | None = None, **kwargs: Any) -> None:
                super().__init__(host, port, **kwargs)
                self._create_connection = (
                    lambda addr, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None: (
                        _connect_pinned_transfer_socket(
                            addr,
                            timeout,
                            source_address,
                            scheme="https",
                            allowed_origins=allowed,
                            pinned_addrs=pinned,
                        )
                    )
                )

        return self.do_open(_PinnedHTTPSConn, req, context=self._context)


class _BlockedNonHttpSchemeHandler(
    urllib.request.FTPHandler,
    urllib.request.FileHandler,
    urllib.request.DataHandler,
    urllib.request.UnknownHandler,
):
    def _reject(self, req: urllib.request.Request) -> Any:
        raise CloudProviderError("provider_error", f"禁止访问非 http/https 协议目标 ({req.type!r})")

    ftp_open = _reject
    file_open = _reject
    data_open = _reject
    unknown_open = _reject


class _HttpHttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, *, allowed_origins: frozenset[tuple[str, str, int]] = frozenset()) -> None:
        self.allowed_origins = allowed_origins
        super().__init__()

    def http_error_302(self, req, fp, code, msg, headers):
        # The stdlib drains redirect bodies with read() before following a hop.
        # We use a fresh connection per hop; closing is enough, regardless of body size.
        class NoDrain:
            def read(self, size=-1):
                return b"" if size < 0 else fp.read(size)

            def __getattr__(self, name):
                return getattr(fp, name)

        return super().http_error_302(req, NoDrain(), code, msg, headers)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302

    def redirect_request(  # type: ignore[override]
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        try:
            orig_parsed = urllib.parse.urlsplit(req.full_url)
            orig_scheme = orig_parsed.scheme.lower()
            orig_origin = _origin_key(orig_parsed)
            cleaned_url = _validate_provider_transfer_url(
                newurl,
                context=f"{req.get_method()} redirect",
                resolve_dns=False,
                allowed_origins=self.allowed_origins,
            )
            parsed = urllib.parse.urlsplit(cleaned_url)
            scheme = parsed.scheme.lower()
            if orig_scheme == "https" and scheme != "https":
                raise CloudProviderError("network_error", "拒绝从 HTTPS 降级重定向到明文 HTTP")
            host = (parsed.hostname or "").strip("[]").encode("idna").decode("ascii").lower().rstrip(".")
            port = parsed.port if parsed.port is not None else (443 if scheme == "https" else 80)
            pinned_infos = _resolve_validated_transfer_infos(
                host,
                port,
                scheme=scheme,
                context=f"{req.get_method()} redirect",
                allowed_origins=self.allowed_origins,
                fail_on_dns_error=False,
            )
            new_req = super().redirect_request(req, fp, code, msg, headers, cleaned_url)
            if new_req is not None:
                if _origin_key(parsed) != orig_origin:
                    sensitive = frozenset(
                        {
                            "authorization",
                            "proxy-authorization",
                            "cookie",
                            "x-oss-security-token",
                            "x-oss-callback",
                            "x-oss-callback-var",
                        }
                    )
                    for hdr_map in (new_req.headers, new_req.unredirected_hdrs):
                        for hk in [k for k in hdr_map if k.lower() in sensitive]:
                            hdr_map.pop(hk, None)
                if pinned_infos:
                    setattr(new_req, "_pinned_transfer_addrs", ((scheme, host, int(port)), pinned_infos))
            return new_req
        except Exception as exc:
            if not isinstance(exc, urllib.error.HTTPError) and fp is not None and hasattr(fp, "close"):
                try:
                    fp.close()
                except Exception:
                    pass
            raise


def _build_transfer_opener(
    allowed_origins: frozenset[tuple[str, str, int]] = frozenset(),
) -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _PinnedHTTPHandler(allowed_origins=allowed_origins),
        _PinnedHTTPSHandler(allowed_origins=allowed_origins),
        _HttpHttpsOnlyRedirectHandler(allowed_origins=allowed_origins),
        _BlockedNonHttpSchemeHandler(),
    )


_HTTP_ONLY_TRANSFER_OPENER = _build_transfer_opener()


def _urlopen_transfer(
    req: urllib.request.Request,
    *,
    timeout: float,
    opener: urllib.request.OpenerDirector | None = None,
) -> Any:
    return (opener or _HTTP_ONLY_TRANSFER_OPENER).open(req, timeout=timeout)


def _stream_download_with_range_and_verify(
    *,
    dl_url: str,
    dl_headers: dict[str, str],
    save_root: Path,
    rel_posix: str,
    dest_file: Path,
    part_path: Path,
    expected_size: int,
    expected_sha1_lower: str,
    local_start: int,
    global_cursor: int,
    total_bytes: int,
    timeout_sec: float,
    progress_callback: Callable[[int, int, bool], bool],
    map_http_error: Callable[[Exception], CloudProviderError],
    io_guard: TransferIoGuard | None = None,
    allowed_origins: frozenset[tuple[str, str, int]] = frozenset(),
    transfer_opener: urllib.request.OpenerDirector | None = None,
    conflict_policy: str = DEFAULT_DOWNLOAD_CONFLICT_POLICY,
) -> dict[str, Any] | None:
    guard = io_guard or TransferIoGuard()
    if not guard.is_live():
        return {"aborted": True, "offsetBytes": global_cursor + local_start}

    dl_url = _validate_provider_transfer_url(
        dl_url,
        context="download",
        resolve_dns=False,
        allowed_origins=allowed_origins,
    )
    req_headers = dict(dl_headers)
    if local_start > 0:
        req_headers["Range"] = f"bytes={local_start}-"
    dl_req = urllib.request.Request(dl_url, headers=req_headers, method="GET")
    effective_opener = transfer_opener or (_build_transfer_opener(allowed_origins) if allowed_origins else None)

    try:
        with _urlopen_transfer(dl_req, timeout=timeout_sec, opener=effective_opener) as resp:
            if not guard.is_live():
                return {"aborted": True, "offsetBytes": global_cursor + local_start}
            status_code = int(getattr(resp, "status", 200))
            if status_code not in (200, 206):
                raise CloudProviderError("network_error", f"下载数据流返回非预期状态码 ({status_code})")

            write_offset = local_start if status_code == 206 else 0
            raw_cl = resp.headers.get("Content-Length") if getattr(resp, "headers", None) is not None else None
            declared_len = -1
            if raw_cl is not None:
                try:
                    declared_len = int(str(raw_cl).strip())
                except ValueError:
                    declared_len = -1
                if declared_len >= 0 and (write_offset + declared_len) > expected_size:
                    raise CloudProviderError(
                        "provider_error",
                        f"远端下载响应头 Content-Length 超出声明大小 ({write_offset + declared_len}/{expected_size} B)",
                    )
            write_limit = expected_size
            if status_code == 206:
                if local_start <= 0:
                    raise CloudProviderError(
                        "provider_error",
                        "未请求断点续传但存储节点返回 206 Partial Content",
                    )
                raw_cr = resp.headers.get("Content-Range") if getattr(resp, "headers", None) is not None else None
                if raw_cr is None:
                    raise CloudProviderError("provider_error", "断点下载响应缺少 Content-Range")
                if raw_cr is not None:
                    m_cr = re.fullmatch(
                        r"bytes\s+([0-9]+)-([0-9]+)/([0-9]+|\*)",
                        str(raw_cr).strip(),
                        re.IGNORECASE,
                    )
                    if not m_cr:
                        raise CloudProviderError("provider_error", "远端下载响应头 Content-Range 格式非法")
                    cr_start = int(m_cr.group(1))
                    cr_end = int(m_cr.group(2))
                    cr_total_raw = m_cr.group(3)
                    if cr_start != local_start or cr_end < cr_start:
                        raise CloudProviderError(
                            "provider_error",
                            f"远端下载断点范围与请求偏移不一致 ({cr_start}-{cr_end} != {local_start})",
                        )
                    if cr_total_raw != "*" and int(cr_total_raw) != expected_size:
                        raise CloudProviderError(
                            "provider_error",
                            f"远端下载声明总长度与文件元信息不一致 ({cr_total_raw}/{expected_size} B)",
                        )
                    if cr_end >= expected_size:
                        raise CloudProviderError(
                            "provider_error",
                            f"远端下载 Content-Range 结束偏移超出文件大小 ({cr_end}/{expected_size} B)",
                        )
                    write_limit = cr_end + 1
                    if raw_cl is not None and declared_len >= 0 and declared_len != (cr_end - cr_start + 1):
                        raise CloudProviderError(
                            "provider_error",
                            "远端下载 Content-Length 与 Content-Range 区间长度不一致",
                        )
            with guard.open_part_writer(
                part_path,
                dest_file,
                save_root=save_root,
                rel_posix=rel_posix,
            ) as pfh:
                if pfh is None:
                    return {"aborted": True, "offsetBytes": global_cursor + local_start}
                previous_size = os.fstat(pfh.fileno()).st_size
                if write_offset > previous_size:
                    raise CloudProviderError("provider_error", "本地断点大小与云端响应不一致")
                guard.ensure_download_space(max(0, expected_size - previous_size))
                pfh.seek(write_offset)
                pfh.truncate(write_offset)
                cur_pos = write_offset

                is_chunked = bool(getattr(resp, "chunked", False))
                sock_io = getattr(getattr(resp, "fp", None), "raw", None)
                raw_sock = getattr(sock_io, "_sock", None)
                if raw_sock is not None and not is_chunked:
                    try:
                        raw_sock.settimeout(min(0.1, max(0.02, timeout_sec)))
                    except OSError:
                        pass

                chunk_deadline = time.monotonic() + timeout_sec
                dl_chunk_size = guard.recommended_chunk_bytes("download")
                while True:
                    if not guard.is_live():
                        pfh.flush()
                        return {"aborted": True, "offsetBytes": global_cursor + cur_pos}
                    try:
                        chunk = (
                            resp.read1(dl_chunk_size)
                            if hasattr(resp, "read1")
                            else resp.read(dl_chunk_size)
                        )
                    except TimeoutError:
                        if sock_io is not None and hasattr(sock_io, "_timeout_occurred"):
                            sock_io._timeout_occurred = False
                        if not guard.is_live():
                            pfh.flush()
                            return {"aborted": True, "offsetBytes": global_cursor + cur_pos}
                        if time.monotonic() >= chunk_deadline:
                            raise
                        continue
                    if not chunk:
                        break
                    if cur_pos + len(chunk) > write_limit:
                        pfh.flush()
                        raise CloudProviderError(
                            "provider_error",
                            f"远端下载数据流超出声明范围 ({cur_pos + len(chunk)}/{write_limit} B)",
                        )
                    chunk_deadline = time.monotonic() + timeout_sec
                    pfh.write(chunk)
                    pfh.flush()
                    cur_pos += len(chunk)
                    guard.pace_download(len(chunk))
                    pct_cur = int((global_cursor + cur_pos) * 100 // max(1, total_bytes))
                    if not progress_callback(min(99, pct_cur), global_cursor + cur_pos, False):
                        return {"aborted": True, "offsetBytes": global_cursor + cur_pos}
                pfh.flush()
    except _TransferJobAborted:
        return {"aborted": True, "offsetBytes": global_cursor + local_start}
    except (SecurityBoundaryError, CloudProviderError):
        raise
    except OSError as exc:
        if exc.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)):
            raise SecurityBoundaryError("INSUFFICIENT_POOL_STORAGE", "数据池空间或存储配额不足", 507) from exc
        raise _map_storage_http_error(exc, fallback_mapper=map_http_error) from exc
    except Exception as exc:
        raise _map_storage_http_error(exc, fallback_mapper=map_http_error) from exc

    if not guard.verify_and_commit_part(
        part_path,
        dest_file,
        expected_size=expected_size,
        expected_sha1_lower=expected_sha1_lower,
        conflict_policy=conflict_policy,
    ):
        return {"aborted": True, "offsetBytes": global_cursor + local_start}
    return None


def _build_oss_v1_url_and_headers(
    *,
    endpoint: str,
    bucket: str,
    object_key: str,
    subresource: str,
    method: str,
    access_key_id: str,
    access_key_secret: str,
    security_token: str,
    content_type: str = "",
    extra_oss_headers: dict[str, str] | None = None,
    allowed_origins: frozenset[tuple[str, str, int]] = frozenset(),
) -> tuple[str, dict[str, str]]:
    ep_norm = endpoint.strip()
    if "://" not in ep_norm:
        ep_norm = f"https://{ep_norm}"
    try:
        parsed = urllib.parse.urlsplit(ep_norm)
        _ = parsed.port
    except ValueError as exc:
        raise CloudProviderError("provider_error", "OSS Endpoint 地址格式非法") from exc
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise CloudProviderError("provider_error", "OSS Endpoint 地址协议或主机名无效")
    _validate_provider_transfer_url(
        f"{parsed.scheme}://{parsed.netloc}/",
        context="115 OSS endpoint",
        allowed_origins=allowed_origins,
    )
    if not bucket or any(ch in bucket for ch in "/\\?#@") or any(ord(ch) <= 32 or ord(ch) == 127 for ch in bucket):
        raise CloudProviderError("provider_error", "OSS Bucket 名称格式非法")
    host_only = (parsed.hostname or "").lower()
    clean_obj = object_key.lstrip("/")
    quoted_obj = urllib.parse.quote(clean_obj, safe="/")

    is_ip_or_local = host_only in ("localhost", "ip6-localhost")
    if not is_ip_or_local:
        try:
            ipaddress.ip_address(host_only)
            is_ip_or_local = True
        except ValueError:
            is_ip_or_local = False

    if is_ip_or_local:
        base_url = f"{parsed.scheme}://{parsed.netloc}/{urllib.parse.quote(bucket, safe='')}/{quoted_obj}"
    else:
        base_url = f"{parsed.scheme}://{bucket}.{parsed.netloc}/{quoted_obj}"
    full_url = f"{base_url}?{subresource}" if subresource else base_url
    _validate_provider_transfer_url(
        full_url,
        context="115 OSS upload",
        allowed_origins=allowed_origins,
    )

    date_gmt = email.utils.formatdate(usegmt=True)
    oss_headers: dict[str, str] = {"x-oss-security-token": security_token}
    for k, v in (extra_oss_headers or {}).items():
        if v:
            oss_headers[k.lower()] = v

    canon_oss = "".join(
        f"{k.lower()}:{v.strip()}\n" for k, v in sorted(oss_headers.items(), key=lambda kv: kv[0].lower())
    )
    canon_res = f"/{bucket}/{clean_obj}" + (f"?{subresource}" if subresource else "")
    string_to_sign = f"{method.upper()}\n\n{content_type}\n{date_gmt}\n{canon_oss}{canon_res}"
    sig = base64.b64encode(
        hmac.new(access_key_secret.encode("utf-8"), string_to_sign.encode("utf-8"), hashlib.sha1).digest()
    ).decode("ascii")

    headers: dict[str, str] = {
        "Date": date_gmt,
        "Authorization": f"OSS {access_key_id}:{sig}",
        "User-Agent": PROVIDER_USER_AGENT,
        **oss_headers,
    }
    if content_type:
        headers["Content-Type"] = content_type
    return full_url, headers


def _parse_oss_initiate_upload_id(xml_bytes: bytes) -> str:
    txt = xml_bytes.decode("utf-8", errors="replace")
    if "<!DOCTYPE" in txt.upper() or "<!ENTITY" in txt.upper():
        raise CloudProviderError("provider_error", "拒绝解析包含 DTD/实体声明的异常 XML 响应")
    try:
        root = ET.fromstring(txt)
    except Exception as exc:
        raise CloudProviderError("provider_error", "无法解析 OSS 分片初始化 XML 响应") from exc
    root_name = root.tag.rsplit("}", 1)[-1]
    if root_name == "Error":
        msg = next((el.text for el in root if el.tag.rsplit("}", 1)[-1] == "Message" and el.text), "OSS Error")
        raise CloudProviderError("provider_error", f"OSS 分片初始化失败：{msg}")
    for el in root.iter():
        if el.tag.rsplit("}", 1)[-1] == "UploadId" and el.text and el.text.strip():
            return el.text.strip()
    raise CloudProviderError("provider_error", "OSS 分片初始化响应缺少 UploadId")


class Open115TransferAdapter:
    """Authentic 115 Open API (`proapi.115.com` + Aliyun OSS callback) transfer implementation."""

    def __init__(
        self,
        *,
        api_base: str,
        timeout_sec: float,
        part_bytes: int,
        map_http_error: Callable[[Exception], CloudProviderError],
        opener_factory: Callable[[frozenset[tuple[str, str, int]]], urllib.request.OpenerDirector] = _build_transfer_opener,
    ) -> None:
        self.api_base = api_base.rstrip("/")
        self.timeout_sec = timeout_sec
        self.part_bytes = max(TRANSFER_CHUNK_BYTES, int(part_bytes))
        self._map_http_error = map_http_error
        self._allowed_test_origins = _extract_loopback_test_origins(self.api_base)
        self._opener_factory = opener_factory
        self._transfer_opener = opener_factory(self._allowed_test_origins)

    def _request_115(
        self,
        method: str,
        route: str,
        access_token: str,
        *,
        query: dict[str, Any] | None = None,
        form: dict[str, Any] | None = None,
        allow_empty_list_when_zero_count: bool = False,
    ) -> tuple[dict[str, Any], Any]:
        url = f"{self.api_base}{route}"
        if query:
            url = f"{url}?{urllib.parse.urlencode(query)}"
        body = urllib.parse.urlencode(form).encode("utf-8") if form is not None else (b"" if method == "POST" else None)
        headers: dict[str, str] = {
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json",
            "User-Agent": PROVIDER_USER_AGENT,
        }
        if body is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with _urlopen_transfer(req, timeout=self.timeout_sec, opener=self._transfer_opener) as resp:
                raw = resp.read(524288)
        except urllib.error.HTTPError as exc:
            http_code = exc.code
            err_raw = _read_http_error_body_safe(exc, max_bytes=16384)
            if err_raw:
                try:
                    validate_115_api_envelope(json.loads(err_raw.decode("utf-8")), context=route)
                except CloudProviderError:
                    raise
                except Exception:
                    pass
                err_lower = err_raw.decode("utf-8", errors="ignore").lower()
                if "client_id" in err_lower or "invalid_app" in err_lower or "app_id" in err_lower:
                    raise CloudProviderError("invalid_app_id", "此 App ID 不可用，请核对后重新输入") from exc
            if http_code in (401, 403):
                raise CloudProviderError("auth_expired", "登录授权已过期，请重新扫码授权") from exc
            if http_code == 404:
                raise CloudProviderError("not_found", f"115 接口 ({route}) 返回资源不存在 (HTTP 404)") from exc
            raise CloudProviderError("network_error", f"远端云盘接口响应异常 (HTTP {http_code})") from exc
        except Exception as exc:
            raise self._map_http_error(exc) from exc
        if not raw:
            raise CloudProviderError("provider_error", f"115 接口 ({route}) 返回空响应")
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise CloudProviderError("provider_error", f"115 接口 ({route}) 返回非法 JSON") from exc
        data = validate_115_api_envelope(
            parsed,
            context=route,
            allow_empty_list_when_zero_count=allow_empty_list_when_zero_count,
        )
        return parsed, data

    def _list_children(self, access_token: str, cid: str) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        offset = 0
        limit = 200
        while True:
            envelope, data = self._request_115(
                "GET",
                "/open/ufile/files",
                access_token,
                query={"cid": cid, "limit": str(limit), "offset": str(offset), "show_dir": "1"},
                allow_empty_list_when_zero_count=True,
            )
            if "count" not in envelope:
                raise CloudProviderError("provider_error", "115 文件列表响应缺少 count 字段")
            total_count = _parse_strict_non_negative_int(envelope.get("count"), field_name="count")
            if not isinstance(data, list):
                raise CloudProviderError("provider_error", "115 文件列表 data 不是数组")
            for item in data:
                if not isinstance(item, dict):
                    raise CloudProviderError("provider_error", "115 文件列表包含非对象条目")
                results.append(item)
            if len(results) >= total_count:
                break
            if not data:
                raise CloudProviderError(
                    "provider_error",
                    f"115 目录列表提前返回空页（已获取 {len(results)} / 声明总数 {total_count}）",
                )
            offset += len(data)
        return results

    def _list_remote_file_index(self, access_token: str, cid: str) -> dict[str, Any]:
        by_name: dict[str, list[dict[str, Any]]] = {}
        by_fid: dict[str, dict[str, Any]] = {}
        for item in self._list_children(access_token, cid):
            raw_fc = item.get("fc")
            fc_str = str(raw_fc).strip() if raw_fc is not None else ""
            if fc_str != "1":
                continue
            fname = str(item.get("fn") or "")
            if not fname:
                continue
            raw_size = item.get("fs") if item.get("fs") is not None else item.get("file_size")
            try:
                fsize = int(raw_size) if raw_size is not None else -1
            except (TypeError, ValueError):
                fsize = -1
            fid = str(item.get("fid") or item.get("file_id") or "").strip()
            entry = {
                "fid": fid,
                "name": fname,
                "size": fsize,
                "sha1": str(item.get("sha1") or "").strip().upper(),
            }
            by_name.setdefault(fname, []).append(entry)
            if fid:
                by_fid[fid] = entry
        return {"by_name": by_name, "by_fid": by_fid}

    def _resolve_folder_cid(self, access_token: str, cloud_path: str, *, ensure_create: bool) -> str:
        norm = normalize_cloud_remote_path(cloud_path)
        if norm == "/":
            return "0"
        segments = [s for s in norm.split("/") if s]
        if not ensure_create:
            _, info = self._request_115(
                "POST",
                "/open/folder/get_info",
                access_token,
                form={"path": norm},
            )
            if isinstance(info, list):
                info = info[0] if info else {}
            if not isinstance(info, dict):
                raise CloudProviderError("provider_error", "115 目录详情格式非法")
            raw_cat = info.get("file_category") if info.get("file_category") is not None else info.get("fc")
            if raw_cat is not None and str(raw_cat).strip() != "0":
                raise CloudProviderError("provider_error", f"115 云端路径不是目录: {norm}")
            cid = str(info.get("file_id") or "").strip()
            if not cid:
                raise CloudProviderError("provider_error", f"115 云端目录不存在: {norm}")
            return cid

        cur_cid = "0"
        built_segments: list[str] = []
        for seg in segments:
            built_segments.append(seg)
            cur_path = "/" + "/".join(built_segments)
            found_cid = ""
            try:
                _, info = self._request_115(
                    "POST",
                    "/open/folder/get_info",
                    access_token,
                    form={"path": cur_path},
                )
                if isinstance(info, list) and info:
                    info = info[0]
                if isinstance(info, dict):
                    raw_cat = info.get("file_category") if info.get("file_category") is not None else info.get("fc")
                    if raw_cat is not None and str(raw_cat).strip() != "0":
                        raise CloudProviderError("provider_error", f"115 云端路径存在同名非目录文件: {cur_path}")
                    found_cid = str(info.get("file_id") or "").strip()
            except CloudProviderError as exc:
                if exc.reason in ("auth_expired", "invalid_app_id") or "同名非目录文件" in exc.message:
                    raise
            if not found_cid:
                children = self._list_children(access_token, cur_cid)
                for child in children:
                    raw_fc = child.get("fc")
                    fc_str = str(raw_fc).strip() if raw_fc is not None else ""
                    if str(child.get("fn") or "") == seg:
                        if fc_str == "0":
                            found_cid = str(child.get("fid") or "").strip()
                            break
                        if fc_str:
                            raise CloudProviderError("provider_error", f"115 云端路径存在同名非目录文件: {cur_path}")
            if not found_cid:
                _, mk_data = self._request_115(
                    "POST",
                    "/open/folder/add",
                    access_token,
                    form={"pid": cur_cid, "file_name": seg},
                )
                if not isinstance(mk_data, dict) or not str(mk_data.get("file_id") or "").strip():
                    raise CloudProviderError("provider_error", f"115 创建云端目录失败: {cur_path}")
                found_cid = str(mk_data["file_id"]).strip()
            cur_cid = found_cid
        return cur_cid

    @staticmethod
    def _extract_callback_pair(raw_cb: Any) -> tuple[str, str]:
        cb_obj = raw_cb[0] if isinstance(raw_cb, list) and raw_cb else raw_cb
        if not isinstance(cb_obj, dict):
            raise CloudProviderError("provider_error", "115 上传初始化缺少 callback 配置")
        cb_str = str(cb_obj.get("callback") or "").strip()
        cb_var_str = str(cb_obj.get("callback_var") or "{}").strip()
        if not cb_str:
            raise CloudProviderError("provider_error", "115 上传初始化返回的 callback 为空")
        return (
            base64.b64encode(cb_str.encode("utf-8")).decode("ascii"),
            base64.b64encode(cb_var_str.encode("utf-8")).decode("ascii"),
        )

    def _get_oss_sts_token(self, access_token: str) -> dict[str, str]:
        _, tok_data = self._request_115("GET", "/open/upload/get_token", access_token)
        if not isinstance(tok_data, dict):
            raise CloudProviderError("provider_error", "115 上传临时凭据响应格式非法")
        required = ("endpoint", "AccessKeyId", "AccessKeySecret", "SecurityToken")
        out: dict[str, str] = {}
        for k in required:
            val = str(tok_data.get(k) or "").strip()
            if not val:
                raise CloudProviderError("provider_error", f"115 上传临时凭据缺少字段 {k}")
            out[k] = val
        return out

    def execute_upload(
        self,
        *,
        access_token: str,
        host_nas_dir: Path,
        cloud_path: str,
        resume_offset_bytes: int,
        progress_callback: Callable[[int, int, bool], bool],
        upload_state_factory: Callable[[str], Path] | None,
        io_guard: TransferIoGuard | None = None,
        verify_content: bool = False,
        only_rel_paths: set[str] | None = None,
        finalize_progress: bool = True,
        skip_exclusion_record: bool = False,
    ) -> dict[str, Any]:
        guard = io_guard or TransferIoGuard()
        if not guard.is_live():
            return {"aborted": True, "offsetBytes": resume_offset_bytes}

        def _on_local_excluded(rel_p: str, f_sz: int, reason: str) -> None:
            if not skip_exclusion_record:
                guard.record_transfer_event(
                    path=rel_p,
                    direction="upload",
                    status="skipped",
                    bytes_count=f_sz,
                    reason=reason,
                )

        local_entries = _collect_local_regular_files(
            host_nas_dir,
            filters=guard.filters,
            on_excluded=_on_local_excluded,
        )
        if only_rel_paths is not None:
            local_entries = [e for e in local_entries if e[0] in only_rel_paths]
        total_bytes = sum(sz for _, _, sz, _ in local_entries)
        root_cid = self._resolve_folder_cid(access_token, cloud_path, ensure_create=True)
        if not guard.is_live():
            return {"aborted": True, "offsetBytes": resume_offset_bytes}
        target_root_id = f"115:{root_cid}"

        committed_prev = guard.read_committed_upload_manifest(
            cloud_path=cloud_path,
            target_root_id=target_root_id,
            upload_state_factory=upload_state_factory,
        )
        ledger = guard.read_transfer_ledger(upload_state_factory=upload_state_factory)
        raw_completed = ledger.get("completedFiles") if isinstance(ledger.get("completedFiles"), dict) else {}
        raw_partials = ledger.get("partialFiles") if isinstance(ledger.get("partialFiles"), list) else []
        current_paths = {rel_p for rel_p, _, _, _ in local_entries}
        for stale_rel in raw_partials:
            if isinstance(stale_rel, str) and stale_rel not in current_paths:
                guard.clear_upload_state(f"115-up-{stale_rel}", upload_state_factory=upload_state_factory)
        active_partials: set[str] = {
            str(p) for p in raw_partials if isinstance(p, str) and p in current_paths
        }
        merged_completed_115 = {**committed_prev, **raw_completed}
        completed_files: dict[str, dict[str, Any]] = {
            str(k): dict(v)
            for k, v in merged_completed_115.items()
            if isinstance(k, str) and k in current_paths and isinstance(v, dict)
        }
        ledger_state = _ShardedTransferLedger(
            direction="upload",
            guard=guard,
            upload_state_factory=upload_state_factory,
            completed_files=completed_files,
            partial_files=active_partials,
        )
        if (
            any(k not in current_paths for k in raw_completed)
            or len(active_partials) != len(raw_partials)
            or (ledger.get("version") == 1 and raw_completed)
            or any(k in current_paths and k not in raw_completed for k in committed_prev)
        ):
            if not ledger_state.flush_all():
                return {"aborted": True, "offsetBytes": 0}

        with guard.bind_transfer_ledger(ledger_state):
            folder_cache: dict[str, str] = {"": root_cid}
            remote_dir_cache: dict[str, dict[str, Any]] = {}
            global_cursor = 0
            last_skip_pct = -1

            for rel_posix, file_path, file_size, file_identity in local_entries:
                if not guard.is_live():
                    return {"aborted": True, "offsetBytes": global_cursor}
                sess_key = f"115-up-{rel_posix}"
                saved_sess = (
                    guard.read_upload_state(sess_key, upload_state_factory=upload_state_factory)
                    if (rel_posix in active_partials or rel_posix not in completed_files)
                    else None
                )

                rel_obj = Path(rel_posix)
                parent_rel = rel_obj.parent.as_posix() if rel_obj.parent.as_posix() != "." else ""
                if parent_rel not in folder_cache:
                    sub_cloud = f"{cloud_path.rstrip('/')}/{parent_rel}"
                    folder_cache[parent_rel] = self._resolve_folder_cid(access_token, sub_cloud, ensure_create=True)
                    if not guard.is_live():
                        return {"aborted": True, "offsetBytes": global_cursor}
                target_cid = folder_cache[parent_rel]
                leaf_name = rel_obj.name

                # Fast-skip unchanged files in regular incremental runs using stored stat identity
                # + live remote confirmation without reading local bytes; explicit full content
                # verification (verify_content=True) always reads file bytes instead of trusting cache.
                done_rec = completed_files.get(rel_posix)
                done_sha1 = _valid_sha1_upper(done_rec.get("sha1")) if isinstance(done_rec, dict) else ""
                done_candidate = (
                    isinstance(done_rec, dict)
                    and not isinstance(saved_sess, dict)
                    and _safe_int(done_rec.get("size"), -1) == file_size
                    and bool(done_sha1)
                    and str(done_rec.get("parentDirId") or "") == target_cid
                )
                stat_matched = (
                    not verify_content
                    and done_candidate
                    and _record_matches_file_identity(done_rec, file_identity)
                )
                remote_confirmed = False
                if stat_matched:
                    assert isinstance(done_rec, dict)
                    if target_cid not in remote_dir_cache:
                        remote_dir_cache[target_cid] = self._list_remote_file_index(access_token, target_cid)
                        if not guard.is_live():
                            return {"aborted": True, "offsetBytes": global_cursor}
                    remote_confirmed = _confirm_remote_upload_entry(
                        remote_dir_cache[target_cid], done_rec, leaf_name, file_size, done_sha1
                    )
                if remote_confirmed:
                    _require_same_file_path(file_path, file_identity)
                    global_cursor += file_size
                    pct_done = min(99, int(global_cursor * 100 // max(1, total_bytes)))
                    if pct_done != last_skip_pct:
                        last_skip_pct = pct_done
                        if not progress_callback(pct_done, global_cursor, False):
                            return {"aborted": True, "offsetBytes": global_cursor}
                    continue

                file_sha1, pre_sha1 = _compute_file_sha1_and_pre128k_upper(file_path, guard, file_identity)
                if done_candidate and not stat_matched and done_sha1 == file_sha1:
                    assert isinstance(done_rec, dict)
                    if target_cid not in remote_dir_cache:
                        remote_dir_cache[target_cid] = self._list_remote_file_index(access_token, target_cid)
                        if not guard.is_live():
                            return {"aborted": True, "offsetBytes": global_cursor}
                    if _confirm_remote_upload_entry(
                        remote_dir_cache[target_cid], done_rec, leaf_name, file_size, file_sha1
                    ):
                        refreshed_rec = {
                            **done_rec,
                            "sha1": file_sha1,
                            **_file_identity_fields(file_identity),
                        }
                        if not ledger_state.record_completed(rel_posix, refreshed_rec):
                            return {"aborted": True, "offsetBytes": global_cursor}
                        global_cursor += file_size
                        pct_done = min(99, int(global_cursor * 100 // max(1, total_bytes)))
                        if pct_done != last_skip_pct:
                            last_skip_pct = pct_done
                            if not progress_callback(pct_done, global_cursor, False):
                                return {"aborted": True, "offsetBytes": global_cursor}
                        continue
                if rel_posix in completed_files:
                    if not ledger_state.remove_completed(rel_posix):
                        return {"aborted": True, "offsetBytes": global_cursor}

                resuming_multipart = (
                    isinstance(saved_sess, dict)
                    and saved_sess.get("sha1") == file_sha1
                    and _safe_int(saved_sess.get("fileSize"), -1) == file_size
                    and saved_sess.get("targetCid") == target_cid
                    and bool(saved_sess.get("uploadId"))
                )
                part_bytes = (
                    max(
                        TRANSFER_CHUNK_BYTES,
                        _parse_provider_int(
                            saved_sess.get("partBytes"),
                            field_name="partBytes",
                            default=self.part_bytes,
                        ),
                    )
                    if resuming_multipart and isinstance(saved_sess, dict)
                    else self.part_bytes
                )
                num_parts = max(1, (file_size + part_bytes - 1) // part_bytes) if file_size > 0 else 1
                completed_parts: dict[int, str] = {}
                completed_bytes_init = 0
                if resuming_multipart:
                    assert isinstance(saved_sess, dict)
                    raw_saved_parts = saved_sess.get("parts") or {}
                    if not isinstance(raw_saved_parts, dict):
                        raise CloudProviderError("provider_error", "115 续传分片记录格式非法")
                    completed_parts = {
                        _parse_provider_int(k, field_name="partNumber"): str(v)
                        for k, v in raw_saved_parts.items()
                    }
                    completed_bytes_init = sum(
                        min(part_bytes, max(0, file_size - (pnum - 1) * part_bytes))
                        for pnum in completed_parts
                        if 1 <= pnum <= num_parts
                    )
                init_offset = min(global_cursor + file_size, global_cursor + completed_bytes_init)
                pct_start = int(init_offset * 100 // max(1, total_bytes))
                if not progress_callback(min(99, pct_start), init_offset, False):
                    return {"aborted": True, "offsetBytes": init_offset}

                if resuming_multipart:
                    assert isinstance(saved_sess, dict)
                    pick_code = str(saved_sess.get("pickCode") or "")
                    try:
                        _, resume_data = self._request_115(
                            "POST",
                            "/open/upload/resume",
                            access_token,
                            form={
                                "file_size": str(file_size),
                                "target": f"U_1_{target_cid}",
                                "fileid": file_sha1,
                                "pick_code": pick_code,
                            },
                        )
                    except CloudProviderError as exc:
                        if exc.reason == "not_found":
                            guard.clear_upload_state(sess_key, upload_state_factory=upload_state_factory)
                            active_partials.discard(rel_posix)
                            ledger_state.flush_header_if_changed()
                        raise
                    if not isinstance(resume_data, dict):
                        raise CloudProviderError("provider_error", "115 续传初始化响应格式非法")
                    bucket = str(resume_data.get("bucket") or saved_sess.get("bucket") or "").strip()
                    object_key = str(resume_data.get("object") or saved_sess.get("object") or "").strip()
                    cb_b64, cb_var_b64 = self._extract_callback_pair(resume_data.get("callback"))
                    upload_id = str(saved_sess["uploadId"])
                else:
                    init_form: dict[str, str] = {
                        "file_name": leaf_name,
                        "file_size": str(file_size),
                        "target": f"U_1_{target_cid}",
                        "fileid": file_sha1,
                        "preid": pre_sha1,
                    }
                    _, init_data = self._request_115("POST", "/open/upload/init", access_token, form=init_form)
                    if not isinstance(init_data, dict):
                        raise CloudProviderError("provider_error", "115 上传初始化响应格式非法")
                    init_status = _parse_provider_int(init_data.get("status"), field_name="status", default=0)

                    if init_status in (6, 7, 8):
                        sign_check = str(init_data.get("sign_check") or "").strip()
                        sign_key = str(init_data.get("sign_key") or "").strip()
                        if "-" not in sign_check or not sign_key:
                            raise CloudProviderError("provider_error", "115 二次签名挑战缺少 sign_check 或 sign_key")
                        s_raw, e_raw = sign_check.split("-", 1)
                        sign_val = _compute_range_sha1_upper(
                            file_path,
                            _parse_provider_int(s_raw, field_name="sign_check.start"),
                            _parse_provider_int(e_raw, field_name="sign_check.end"), guard, file_identity,
                        )
                        init_form["sign_key"] = sign_key
                        init_form["sign_val"] = sign_val
                        _, init_data = self._request_115("POST", "/open/upload/init", access_token, form=init_form)
                        if not isinstance(init_data, dict):
                            raise CloudProviderError("provider_error", "115 二次签名上传初始化响应格式非法")
                        init_status = _parse_provider_int(init_data.get("status"), field_name="status", default=0)

                    if init_status == 2:
                        # Server-confirmed rapid upload (秒传)
                        rapid_fid = str(init_data.get("file_id") or init_data.get("fid") or "").strip()
                        rec_115: dict[str, Any] = {
                            "size": file_size,
                            "sha1": file_sha1,
                            "parentDirId": target_cid,
                            **_file_identity_fields(file_identity),
                        }
                        if rapid_fid:
                            rec_115["remoteFileId"] = rapid_fid
                        guard.clear_upload_state(sess_key, upload_state_factory=upload_state_factory)
                        active_partials.discard(rel_posix)
                        if not ledger_state.record_completed(rel_posix, rec_115):
                            return {"aborted": True, "offsetBytes": global_cursor}
                        guard.record_transfer_event(
                            path=rel_posix,
                            direction="upload",
                            status="transferred",
                            bytes_count=file_size,
                        )
                        global_cursor += file_size
                        pct_rapid = int(global_cursor * 100 // max(1, total_bytes))
                        if not progress_callback(min(99, pct_rapid), global_cursor, False):
                            return {"aborted": True, "offsetBytes": global_cursor}
                        continue

                    if init_status != 1:
                        raise CloudProviderError("provider_error", f"115 上传初始化返回未知状态 status={init_status}")

                    bucket = str(init_data.get("bucket") or "").strip()
                    object_key = str(init_data.get("object") or "").strip()
                    pick_code = str(init_data.get("pick_code") or "").strip()
                    if not bucket or not object_key:
                        raise CloudProviderError("provider_error", "115 上传初始化缺少 bucket 或 object")
                    cb_b64, cb_var_b64 = self._extract_callback_pair(init_data.get("callback"))
                    upload_id = ""
                    completed_parts = {}

                sts = self._get_oss_sts_token(access_token)

                if file_size == 0:
                    put_url, put_headers = _build_oss_v1_url_and_headers(
                        endpoint=sts["endpoint"],
                        bucket=bucket,
                        object_key=object_key,
                        subresource="",
                        method="PUT",
                        access_key_id=sts["AccessKeyId"],
                        access_key_secret=sts["AccessKeySecret"],
                        security_token=sts["SecurityToken"],
                        content_type="application/octet-stream",
                        extra_oss_headers={"x-oss-callback": cb_b64, "x-oss-callback-var": cb_var_b64},
                        allowed_origins=self._allowed_test_origins,
                    )
                    put_headers["Content-Length"] = "0"
                    req_zero = urllib.request.Request(put_url, data=b"", headers=put_headers, method="PUT")
                    try:
                        with _urlopen_transfer(
                            req_zero, timeout=self.timeout_sec, opener=self._transfer_opener
                        ) as resp_zero:
                            cb_raw = resp_zero.read(65536)
                        cb_parsed = json.loads(cb_raw.decode("utf-8")) if cb_raw else None
                        cb_data = validate_115_api_envelope(cb_parsed, context="oss/callback")
                        if not isinstance(cb_data, dict):
                            raise CloudProviderError("provider_error", "115 OSS 回调未返回文件元数据对象")
                    except CloudProviderError:
                        raise
                    except Exception as exc:
                        raise _map_storage_http_error(exc, fallback_mapper=self._map_http_error) from exc
                    guard.clear_upload_state(sess_key, upload_state_factory=upload_state_factory)
                    active_partials.discard(rel_posix)
                    done_zero_meta: dict[str, Any] = {
                        "size": 0,
                        "sha1": file_sha1,
                        "parentDirId": target_cid,
                        **_file_identity_fields(file_identity),
                    }
                    zero_fid = str(cb_data.get("file_id") or cb_data.get("fid") or "").strip()
                    if zero_fid:
                        done_zero_meta["remoteFileId"] = zero_fid
                    if not ledger_state.record_completed(
                        rel_posix,
                        done_zero_meta,
                    ):
                        return {"aborted": True, "offsetBytes": global_cursor}
                    guard.record_transfer_event(
                        path=rel_posix,
                        direction="upload",
                        status="transferred",
                        bytes_count=0,
                    )
                    continue

                if not upload_id:
                    init_mp_url, init_mp_headers = _build_oss_v1_url_and_headers(
                        endpoint=sts["endpoint"],
                        bucket=bucket,
                        object_key=object_key,
                        subresource="uploads",
                        method="POST",
                        access_key_id=sts["AccessKeyId"],
                        access_key_secret=sts["AccessKeySecret"],
                        security_token=sts["SecurityToken"],
                        allowed_origins=self._allowed_test_origins,
                    )
                    init_mp_headers["Content-Length"] = "0"
                    req_mp = urllib.request.Request(init_mp_url, data=b"", headers=init_mp_headers, method="POST")
                    try:
                        with _urlopen_transfer(
                            req_mp, timeout=self.timeout_sec, opener=self._transfer_opener
                        ) as resp_mp:
                            upload_id = _parse_oss_initiate_upload_id(resp_mp.read(65536))
                    except CloudProviderError:
                        raise
                    except Exception as exc:
                        raise _map_storage_http_error(exc, fallback_mapper=self._map_http_error) from exc
                    if not guard.save_upload_state(
                        sess_key,
                        {
                            "sha1": file_sha1,
                            "fileSize": file_size,
                            "targetCid": target_cid,
                            "pickCode": pick_code,
                            "bucket": bucket,
                            "object": object_key,
                            "uploadId": upload_id,
                            "partBytes": self.part_bytes,
                            "parts": {},
                        },
                        upload_state_factory=upload_state_factory,
                    ):
                        return {"aborted": True, "offsetBytes": global_cursor}
                    if rel_posix not in active_partials:
                        active_partials.add(rel_posix)
                        if not ledger_state.flush_header_if_changed():
                            return {"aborted": True, "offsetBytes": global_cursor}

                for part_num in range(1, num_parts + 1):
                    part_offset = (part_num - 1) * part_bytes
                    part_len = min(part_bytes, file_size - part_offset)
                    if part_num in completed_parts:
                        pct_skip = int((global_cursor + part_offset + part_len) * 100 // max(1, total_bytes))
                        if not progress_callback(min(99, pct_skip), global_cursor + part_offset + part_len, False):
                            return {"aborted": True, "offsetBytes": global_cursor + part_offset + part_len}
                        continue

                    pct_before = int((global_cursor + part_offset) * 100 // max(1, total_bytes))
                    if not progress_callback(min(99, pct_before), global_cursor + part_offset, False):
                        return {"aborted": True, "offsetBytes": global_cursor + part_offset}

                    subres = f"partNumber={part_num}&uploadId={urllib.parse.quote(upload_id, safe='')}"
                    part_url, part_headers = _build_oss_v1_url_and_headers(
                        endpoint=sts["endpoint"],
                        bucket=bucket,
                        object_key=object_key,
                        subresource=subres,
                        method="PUT",
                        access_key_id=sts["AccessKeyId"],
                        access_key_secret=sts["AccessKeySecret"],
                        security_token=sts["SecurityToken"],
                        content_type="application/octet-stream",
                        allowed_origins=self._allowed_test_origins,
                    )
                    part_headers["Content-Length"] = str(part_len)
                    try:
                        with _BoundedFileSliceReader(file_path, part_offset, part_len, guard, file_identity) as slice_reader:
                            part_req = urllib.request.Request(
                                part_url,
                                data=slice_reader,  # type: ignore[arg-type]
                                headers=part_headers,
                                method="PUT",
                            )
                            with _urlopen_transfer(
                                part_req, timeout=self.timeout_sec, opener=self._transfer_opener
                            ) as resp_part:
                                etag = str(resp_part.headers.get("ETag") or "").strip()
                                resp_part.read(4096)
                    except _TransferJobAborted:
                        raise
                    except Exception as exc:
                        mapped_part_exc = _map_storage_http_error(
                            exc,
                            fallback_mapper=self._map_http_error,
                            allow_not_found=resuming_multipart,
                        )
                        if resuming_multipart and mapped_part_exc.reason == "not_found":
                            guard.clear_upload_state(sess_key, upload_state_factory=upload_state_factory)
                            active_partials.discard(rel_posix)
                            ledger_state.flush_header_if_changed()
                        raise mapped_part_exc from exc

                    if not etag:
                        raise CloudProviderError("provider_error", f"OSS 分片 {part_num} 响应缺少 ETag")
                    completed_parts[part_num] = etag
                    if not guard.save_upload_state(
                        sess_key,
                        {
                            "sha1": file_sha1,
                            "fileSize": file_size,
                            "targetCid": target_cid,
                            "pickCode": pick_code,
                            "bucket": bucket,
                            "object": object_key,
                            "uploadId": upload_id,
                            "partBytes": part_bytes,
                            "parts": {str(k): v for k, v in sorted(completed_parts.items())},
                        },
                        upload_state_factory=upload_state_factory,
                    ):
                        return {"aborted": True, "offsetBytes": global_cursor + part_offset}
                    done_in_file = part_offset + part_len
                    pct_after = int((global_cursor + done_in_file) * 100 // max(1, total_bytes))
                    if not progress_callback(min(99, pct_after), global_cursor + done_in_file, False):
                        return {"aborted": True, "offsetBytes": global_cursor + done_in_file}

                parts_xml = "".join(
                    f"<Part><PartNumber>{pn}</PartNumber><ETag>{_xml_escape(str(completed_parts[pn]))}</ETag></Part>"
                    for pn in range(1, num_parts + 1)
                )
                complete_xml = f"<CompleteMultipartUpload>{parts_xml}</CompleteMultipartUpload>".encode("utf-8")
                comp_url, comp_headers = _build_oss_v1_url_and_headers(
                    endpoint=sts["endpoint"],
                    bucket=bucket,
                    object_key=object_key,
                    subresource=f"uploadId={urllib.parse.quote(upload_id, safe='')}",
                    method="POST",
                    access_key_id=sts["AccessKeyId"],
                    access_key_secret=sts["AccessKeySecret"],
                    security_token=sts["SecurityToken"],
                    content_type="application/xml",
                    extra_oss_headers={"x-oss-callback": cb_b64, "x-oss-callback-var": cb_var_b64},
                    allowed_origins=self._allowed_test_origins,
                )
                comp_headers["Content-Length"] = str(len(complete_xml))
                comp_req = urllib.request.Request(comp_url, data=complete_xml, headers=comp_headers, method="POST")
                try:
                    with _urlopen_transfer(
                        comp_req, timeout=self.timeout_sec, opener=self._transfer_opener
                    ) as resp_comp:
                        cb_body = resp_comp.read(65536)
                    cb_json = json.loads(cb_body.decode("utf-8")) if cb_body else None
                    cb_data = validate_115_api_envelope(cb_json, context="oss/callback")
                    if not isinstance(cb_data, dict):
                        raise CloudProviderError("provider_error", "115 OSS 回调未返回文件元数据对象")
                except CloudProviderError:
                    raise
                except Exception as exc:
                    mapped_comp_exc = _map_storage_http_error(
                        exc,
                        fallback_mapper=self._map_http_error,
                        allow_not_found=resuming_multipart,
                    )
                    if resuming_multipart and mapped_comp_exc.reason == "not_found":
                        guard.clear_upload_state(sess_key, upload_state_factory=upload_state_factory)
                        active_partials.discard(rel_posix)
                        ledger_state.flush_header_if_changed()
                    raise mapped_comp_exc from exc

                cb_fid = str(cb_data.get("file_id") or cb_data.get("fid") or "").strip()
                done_meta_115: dict[str, Any] = {
                    "size": file_size,
                    "sha1": file_sha1,
                    "parentDirId": target_cid,
                    **_file_identity_fields(file_identity),
                }
                if cb_fid:
                    done_meta_115["remoteFileId"] = cb_fid
                guard.clear_upload_state(sess_key, upload_state_factory=upload_state_factory)
                active_partials.discard(rel_posix)
                if not ledger_state.record_completed(rel_posix, done_meta_115):
                    return {"aborted": True, "offsetBytes": global_cursor}
                guard.record_transfer_event(
                    path=rel_posix,
                    direction="upload",
                    status="transferred",
                    bytes_count=file_size,
                )
                global_cursor += file_size

            if not ledger_state.flush():
                return {"aborted": True, "offsetBytes": total_bytes}
            if finalize_progress:
                if not progress_callback(100, total_bytes, False):
                    return {"aborted": True, "offsetBytes": total_bytes}
            if only_rel_paths is None:
                if not guard.save_committed_upload_manifest(
                    completed_files,
                    cloud_path=cloud_path,
                    target_root_id=target_root_id,
                    upload_state_factory=upload_state_factory,
                ):
                    return {"aborted": True, "offsetBytes": total_bytes}
        if only_rel_paths is None:
            guard.clear_transfer_ledger(upload_state_factory=upload_state_factory)
        if finalize_progress:
            progress_callback(100, total_bytes, True)
        return {"completed": True, "transferredBytes": total_bytes}

    def list_remote_snapshot(
        self,
        *,
        access_token: str,
        cloud_path: str,
        io_guard: TransferIoGuard | None = None,
        ensure_root: bool = True,
        skip_exclusion_record: bool = False,
        excluded_paths: set[str] | None = None,
    ) -> tuple[list[dict[str, Any]], set[str]]:
        guard = io_guard or TransferIoGuard()
        root_cid = self._resolve_folder_cid(access_token, cloud_path, ensure_create=ensure_root)
        remote_entries: list[dict[str, Any]] = []
        remote_folders: set[str] = set()
        seen_folder_ids: set[str] = {root_cid}

        def _walk_115(cid: str, rel_prefix: str) -> None:
            if not guard.is_live():
                return
            for item in self._list_children(access_token, cid):
                if not guard.is_live():
                    return
                name = _validate_safe_remote_entry_name(str(item.get("fn") or ""))
                rel_posix = f"{rel_prefix}/{name}" if rel_prefix else name
                raw_fc = item.get("fc")
                if isinstance(raw_fc, bool) or raw_fc is None:
                    raise CloudProviderError(
                        "provider_error",
                        f"115 目录项 ({rel_posix}) 缺少或包含非法类型字段 fc={raw_fc!r}",
                    )
                fc = str(raw_fc).strip()
                fid = str(item.get("fid") or "").strip()
                if not fid:
                    raise CloudProviderError("provider_error", f"115 目录项 ({rel_posix}) 缺少 fid")
                if fc == "0":
                    if fid in seen_folder_ids:
                        raise CloudProviderError("provider_error", f"115 目录树存在循环引用 ({rel_posix})")
                    if rel_posix in remote_folders:
                        raise SecurityBoundaryError(
                            "CLOUD_PATH_CONFLICT",
                            f"115 云端目录存在重名子目录冲突: {rel_posix!r}",
                            int(HTTPStatus.CONFLICT),
                        )
                    remote_folders.add(rel_posix)
                    seen_folder_ids.add(fid)
                    try:
                        _walk_115(fid, rel_posix)
                    finally:
                        seen_folder_ids.discard(fid)
                elif fc == "1":
                    pc = str(item.get("pc") or "").strip()
                    if not pc:
                        raise CloudProviderError("provider_error", f"115 文件 ({rel_posix}) 缺少提取码 pc")
                    f_size = max(0, _parse_provider_int(item.get("fs"), field_name="fs", default=0))
                    excl_reason = guard.match_exclusion(rel_posix, f_size)
                    if excl_reason is not None:
                        if excluded_paths is not None:
                            excluded_paths.add(rel_posix)
                        if not skip_exclusion_record:
                            guard.record_transfer_event(
                                path=rel_posix,
                                direction="download",
                                status="skipped",
                                bytes_count=f_size,
                                reason=excl_reason,
                            )
                        continue
                    mtime_sec = _safe_int(item.get("te") or item.get("tp") or item.get("t"), 0)
                    remote_entries.append(
                        {
                            "fid": fid,
                            "remoteId": fid,
                            "pickCode": pc,
                            "relPosix": rel_posix,
                            "size": f_size,
                            "sha1": str(item.get("sha1") or "").strip().lower(),
                            "mtimeSec": max(0, mtime_sec),
                        }
                    )
                else:
                    raise CloudProviderError(
                        "provider_error",
                        f"115 目录项 ({rel_posix}) 包含未知类型字段 fc={raw_fc!r}",
                    )

        _walk_115(root_cid, "")
        return remote_entries, remote_folders

    def execute_download(
        self,
        *,
        access_token: str,
        host_nas_dir: Path,
        cloud_path: str,
        resume_offset_bytes: int,
        partial_file_factory: Callable[[str], Path],
        progress_callback: Callable[[int, int, bool], bool],
        upload_state_factory: Callable[[str], Path] | None = None,
        io_guard: TransferIoGuard | None = None,
        only_rel_paths: set[str] | None = None,
        dest_rel_overrides: dict[str, str] | None = None,
        finalize_progress: bool = True,
        skip_exclusion_record: bool = False,
        conflict_policy: str = DEFAULT_DOWNLOAD_CONFLICT_POLICY,
    ) -> dict[str, Any]:
        effective_conflict_policy = _resolve_download_conflict_policy(conflict_policy)
        guard = io_guard or TransferIoGuard()
        if not guard.is_live():
            return {"aborted": True, "offsetBytes": resume_offset_bytes}
        remote_entries, remote_folders = self.list_remote_snapshot(
            access_token=access_token,
            cloud_path=cloud_path,
            io_guard=guard,
            ensure_root=False,
            skip_exclusion_record=skip_exclusion_record,
        )
        if not guard.is_live():
            return {"aborted": True, "offsetBytes": resume_offset_bytes}
        if only_rel_paths is not None:
            remote_entries = [e for e in remote_entries if str(e["relPosix"]) in only_rel_paths]
        save_root = host_nas_dir.resolve()
        if only_rel_paths is None:
            _validate_download_manifest_targets(save_root, remote_entries, remote_folders)
        remote_entries.sort(key=lambda e: str(e["relPosix"]))
        total_bytes = sum(int(e["size"]) for e in remote_entries)
        if not remote_entries:
            if only_rel_paths is None:
                empty_ledger = guard.read_transfer_ledger(upload_state_factory=upload_state_factory)
                empty_raw_partials = empty_ledger.get("partialFiles") if isinstance(empty_ledger.get("partialFiles"), dict) else {}
                for stale_rel in empty_raw_partials:
                    if isinstance(stale_rel, str):
                        stale_part = partial_file_factory(stale_rel)
                        if not guard.discard_partial_file(stale_part):
                            return {"aborted": True, "offsetBytes": 0}
                guard.clear_transfer_ledger(upload_state_factory=upload_state_factory)
            if finalize_progress:
                progress_callback(100, 0, True)
            return {"completed": True, "transferredBytes": 0}

        ledger = guard.read_transfer_ledger(upload_state_factory=upload_state_factory)
        raw_completed = ledger.get("completedFiles") if isinstance(ledger.get("completedFiles"), dict) else {}
        raw_partials = ledger.get("partialFiles") if isinstance(ledger.get("partialFiles"), dict) else {}
        current_remote_paths = {str(e["relPosix"]) for e in remote_entries}
        if only_rel_paths is None:
            for stale_rel in raw_partials:
                if isinstance(stale_rel, str) and stale_rel not in current_remote_paths:
                    stale_part = partial_file_factory(stale_rel)
                    if not guard.discard_partial_file(stale_part):
                        return {"aborted": True, "offsetBytes": 0}
        completed_files: dict[str, dict[str, Any]] = {
            str(k): dict(v)
            for k, v in raw_completed.items()
            if isinstance(k, str) and k in current_remote_paths and isinstance(v, dict)
        }
        partial_files: dict[str, dict[str, Any]] = {
            str(k): dict(v)
            for k, v in raw_partials.items()
            if isinstance(k, str) and k in current_remote_paths and isinstance(v, dict)
        }
        dl_ledger_state = _ShardedTransferLedger(
            direction="download",
            guard=guard,
            upload_state_factory=upload_state_factory,
            completed_files=completed_files,
            partial_files=partial_files,
        )
        if (
            len(completed_files) != len(raw_completed)
            or len(partial_files) != len(raw_partials)
            or (ledger.get("version") == 1 and completed_files)
        ):
            if not dl_ledger_state.flush_all():
                return {"aborted": True, "offsetBytes": 0}

        save_root = host_nas_dir.resolve()
        global_cursor = 0
        last_skip_pct = -1
        conflict_count = 0
        skipped_count = 0
        with guard.bind_transfer_ledger(dl_ledger_state):
            for entry in remote_entries:
                if not guard.is_live():
                    return {"aborted": True, "offsetBytes": global_cursor}
                rel_posix = str(entry["relPosix"])
                dest_rel = (dest_rel_overrides or {}).get(rel_posix, rel_posix)
                entry_fid = str(entry["fid"])
                f_size = int(entry["size"])
                entry_sha1 = str(entry["sha1"] or "").lower()
                dest_file = _prepare_safe_dest_path(save_root, dest_rel, create_dirs=False)

                done_rec = completed_files.get(rel_posix)
                rec_sha1_115 = (
                    str(done_rec.get("sha1") or "").strip().lower() if isinstance(done_rec, dict) else ""
                )
                check_sha1_115 = entry_sha1 or rec_sha1_115
                exact_local_match = (
                    rel_posix not in partial_files and re.fullmatch(r"[0-9a-f]{40}", entry_sha1) is not None
                    and _verify_downloaded_local_file(dest_file, expected_size=f_size,
                        expected_sha1_lower=entry_sha1, recorded_stat=None, is_live=guard.is_live)
                )
                if exact_local_match or (
                    not exact_local_match and isinstance(done_rec, dict)
                    and str(done_rec.get("fileId") or "") == entry_fid
                    and int(done_rec.get("size", -1)) == f_size
                    and (not entry_sha1 or not rec_sha1_115 or rec_sha1_115 == entry_sha1)
                    and _verify_downloaded_local_file(
                        dest_file,
                        expected_size=f_size,
                        expected_sha1_lower=check_sha1_115,
                        recorded_stat=done_rec.get("nasStat"),
                        is_live=guard.is_live,
                    )
                ):
                    if rel_posix in partial_files:
                        if not guard.discard_partial_file(partial_file_factory(rel_posix)):
                            return {"aborted": True, "offsetBytes": global_cursor}
                        partial_files.pop(rel_posix, None)
                        if not dl_ledger_state.flush_header_if_changed():
                            return {"aborted": True, "offsetBytes": global_cursor}
                    global_cursor += f_size
                    pct_done = min(99, int(global_cursor * 100 // max(1, total_bytes)))
                    if pct_done != last_skip_pct:
                        last_skip_pct = pct_done
                        if not progress_callback(pct_done, global_cursor, False):
                            return {"aborted": True, "offsetBytes": global_cursor}
                    continue
                if not guard.is_live():
                    return {"aborted": True, "offsetBytes": global_cursor}
                if rel_posix in completed_files:
                    if not dl_ledger_state.remove_completed(rel_posix):
                        return {"aborted": True, "offsetBytes": global_cursor}

                if effective_conflict_policy == "keep_both":
                    dest_lstat_kb_115: os.stat_result | None = None
                    try:
                        dest_lstat_kb_115 = os.lstat(dest_file)
                    except FileNotFoundError:
                        dest_lstat_kb_115 = None
                    if dest_lstat_kb_115 is not None:
                        if stat.S_ISLNK(dest_lstat_kb_115.st_mode):
                            raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "目标文件被替换为非法符号链接")
                        if stat.S_ISREG(dest_lstat_kb_115.st_mode):
                            conflict_sha1_115 = (
                                entry_sha1
                                if re.fullmatch(r"[0-9a-f]{40}", entry_sha1) is not None
                                else (
                                    rec_sha1_115
                                    if isinstance(done_rec, dict)
                                    and str(done_rec.get("fileId") or "") == entry_fid
                                    and int(done_rec.get("size", -1)) == f_size
                                    and re.fullmatch(r"[0-9a-f]{40}", rec_sha1_115) is not None
                                    else ""
                                )
                            )
                            if conflict_sha1_115:
                                matched_conflict_115 = _find_matching_conflict_copy(
                                    dest_file,
                                    expected_size=f_size,
                                    verified_sha1_lower=conflict_sha1_115,
                                    is_live=guard.is_live,
                                )
                                if not guard.is_live():
                                    return {"aborted": True, "offsetBytes": global_cursor}
                                if matched_conflict_115 is not None:
                                    if not guard.discard_partial_file(partial_file_factory(rel_posix)):
                                        return {"aborted": True, "offsetBytes": global_cursor}
                                    if rel_posix in partial_files:
                                        partial_files.pop(rel_posix, None)
                                        if not dl_ledger_state.flush_header_if_changed():
                                            return {"aborted": True, "offsetBytes": global_cursor}
                                    global_cursor += f_size
                                    pct_done = min(99, int(global_cursor * 100 // max(1, total_bytes)))
                                    if pct_done != last_skip_pct:
                                        last_skip_pct = pct_done
                                        if not progress_callback(pct_done, global_cursor, False):
                                            return {"aborted": True, "offsetBytes": global_cursor}
                                    continue

                if effective_conflict_policy == "skip":
                    dest_lstat_115: os.stat_result | None = None
                    try:
                        dest_lstat_115 = os.lstat(dest_file)
                    except FileNotFoundError:
                        dest_lstat_115 = None
                    if dest_lstat_115 is not None:
                        if stat.S_ISLNK(dest_lstat_115.st_mode):
                            raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "目标文件被替换为非法符号链接")
                        if stat.S_ISREG(dest_lstat_115.st_mode):
                            if not guard.discard_partial_file(partial_file_factory(rel_posix)):
                                return {"aborted": True, "offsetBytes": global_cursor}
                            if rel_posix in partial_files:
                                partial_files.pop(rel_posix, None)
                                if not dl_ledger_state.flush_header_if_changed():
                                    return {"aborted": True, "offsetBytes": global_cursor}
                            skipped_count += 1
                            global_cursor += f_size
                            pct_done = min(99, int(global_cursor * 100 // max(1, total_bytes)))
                            if pct_done != last_skip_pct:
                                last_skip_pct = pct_done
                                if not progress_callback(pct_done, global_cursor, False):
                                    return {"aborted": True, "offsetBytes": global_cursor}
                            continue

                part_path = partial_file_factory(rel_posix)
                if part_path.is_symlink():
                    raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "断点分片文件包含非法符号链接")

                local_start = 0
                if part_path.is_file():
                    part_size = int(part_path.stat().st_size)
                    part_rec = partial_files.get(rel_posix)
                    if isinstance(part_rec, dict):
                        part_matches = (
                            str(part_rec.get("fileId") or "") == entry_fid
                            and int(part_rec.get("size", -1)) == f_size
                            and (not entry_sha1 or not part_rec.get("sha1") or str(part_rec.get("sha1")).lower() == entry_sha1)
                        )
                        if part_matches and 0 < part_size < f_size:
                            local_start = part_size

                partial_files[rel_posix] = {"fileId": entry_fid, "size": f_size, "sha1": entry_sha1}
                if not dl_ledger_state.flush_header_if_changed():
                    return {"aborted": True, "offsetBytes": global_cursor + local_start}

                pct_init = int((global_cursor + local_start) * 100 // max(1, total_bytes))
                if not progress_callback(min(99, pct_init), global_cursor + local_start, False):
                    return {"aborted": True, "offsetBytes": global_cursor + local_start}

                _, down_data = self._request_115(
                    "POST",
                    "/open/ufile/downurl",
                    access_token,
                    form={"pick_code": str(entry["pickCode"])},
                )
                if not guard.is_live():
                    return {"aborted": True, "offsetBytes": global_cursor + local_start}
                if not isinstance(down_data, dict) or not down_data:
                    raise CloudProviderError("provider_error", "115 下载链接接口返回空对象")
                fid_entry = down_data.get(entry_fid)
                if not isinstance(fid_entry, dict):
                    raise CloudProviderError("provider_error", "115 下载链接详情格式非法")
                url_holder = fid_entry.get("url")
                dl_url = _validate_provider_transfer_url(
                    str(url_holder.get("url") if isinstance(url_holder, dict) else (url_holder or "")),
                    context="115 download",
                    resolve_dns=False,
                    allowed_origins=self._allowed_test_origins,
                )
                resolved_sha1 = str(entry_sha1 or str(fid_entry.get("sha1") or "").lower())

                aborted = _stream_download_with_range_and_verify(
                    dl_url=dl_url,
                    dl_headers={"User-Agent": PROVIDER_USER_AGENT},
                    save_root=save_root,
                    rel_posix=dest_rel,
                    dest_file=dest_file,
                    part_path=part_path,
                    expected_size=f_size,
                    expected_sha1_lower=resolved_sha1,
                    local_start=local_start,
                    global_cursor=global_cursor,
                    total_bytes=total_bytes,
                    timeout_sec=self.timeout_sec,
                    progress_callback=progress_callback,
                    map_http_error=self._map_http_error,
                    io_guard=guard,
                    allowed_origins=self._allowed_test_origins,
                    transfer_opener=self._transfer_opener,
                    conflict_policy=effective_conflict_policy,
                )
                if aborted is not None:
                    return aborted
                partial_files.pop(rel_posix, None)
                commit_outcome_115, published_path_115 = guard.last_commit_result
                if commit_outcome_115 == "conflict_kept_both":
                    conflict_count += 1
                elif commit_outcome_115 == "skipped":
                    skipped_count += 1
                if commit_outcome_115 == "skipped":
                    if not dl_ledger_state.flush_header_if_changed():
                        return {"aborted": True, "offsetBytes": global_cursor}
                    guard.record_transfer_event(
                        path=dest_rel,
                        direction="download",
                        status="skipped",
                        bytes_count=f_size,
                        reason="本地文件已存在（按跳过策略保留本地文件）",
                    )
                else:
                    stat_path_115 = published_path_115 if published_path_115 is not None else dest_file
                    dest_st_115 = os.lstat(stat_path_115)
                    if not dl_ledger_state.record_completed(
                        rel_posix,
                        {
                            "fileId": entry_fid,
                            "size": f_size,
                            "sha1": resolved_sha1,
                            "nasStat": [
                                int(dest_st_115.st_size),
                                int(dest_st_115.st_mtime_ns),
                                int(dest_st_115.st_ino),
                            ],
                        },
                    ):
                        return {"aborted": True, "offsetBytes": global_cursor}
                    guard.record_transfer_event(
                        path=dest_rel,
                        direction="download",
                        status="conflicted" if commit_outcome_115 == "conflict_kept_both" else "transferred",
                        bytes_count=f_size,
                        reason="本地存在不同内容文件，已保留冲突副本" if commit_outcome_115 == "conflict_kept_both" else "",
                    )
                global_cursor += f_size

            if not dl_ledger_state.flush():
                return {"aborted": True, "offsetBytes": total_bytes}
            if finalize_progress:
                if not progress_callback(100, total_bytes, False):
                    return {"aborted": True, "offsetBytes": total_bytes}
        if only_rel_paths is None:
            guard.clear_transfer_ledger(upload_state_factory=upload_state_factory)
        if finalize_progress:
            progress_callback(100, total_bytes, True)
        result_115: dict[str, Any] = {"completed": True, "transferredBytes": total_bytes}
        if conflict_count > 0:
            result_115["conflictCount"] = conflict_count
        if skipped_count > 0:
            result_115["skippedCount"] = skipped_count
        return result_115


class AliyunDriveOpenTransferAdapter:
    """Authentic AliyunDrive Open API (`openapi.alipan.com/adrive/v1.0/...`) transfer implementation."""

    def __init__(
        self,
        *,
        api_base: str,
        timeout_sec: float,
        part_bytes: int,
        map_http_error: Callable[[Exception], CloudProviderError],
        opener_factory: Callable[[frozenset[tuple[str, str, int]]], urllib.request.OpenerDirector] = _build_transfer_opener,
    ) -> None:
        self.api_base = api_base.rstrip("/")
        self.timeout_sec = timeout_sec
        self.part_bytes = max(TRANSFER_CHUNK_BYTES, int(part_bytes))
        self._map_http_error = map_http_error
        self._allowed_test_origins = _extract_loopback_test_origins(self.api_base)
        self._opener_factory = opener_factory
        self._transfer_opener = opener_factory(self._allowed_test_origins)

    def _post_alipan(
        self,
        route: str,
        access_token: str,
        payload: dict[str, Any],
        *,
        required_keys: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        req = urllib.request.Request(
            f"{self.api_base}{route}",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": PROVIDER_USER_AGENT,
            },
            method="POST",
        )
        try:
            with _urlopen_transfer(req, timeout=self.timeout_sec, opener=self._transfer_opener) as resp:
                raw = resp.read(524288)
        except urllib.error.HTTPError as exc:
            code = exc.code
            err_raw = _read_http_error_body_safe(exc, max_bytes=16384)
            if err_raw:
                try:
                    err_json = json.loads(err_raw.decode("utf-8"))
                    validate_alipan_api_payload(err_json, context=route)
                except CloudProviderError:
                    raise
                except Exception:
                    pass
            if code in (401, 403):
                raise CloudProviderError("auth_expired", f"阿里云盘授权已失效 (HTTP {code})") from exc
            if code == 404:
                raise CloudProviderError("not_found", f"阿里云盘远端资源或上传会话不存在或已过期 (HTTP {code})") from exc
            raise CloudProviderError("network_error", f"阿里云盘接口响应异常 (HTTP {code})") from exc
        except Exception as exc:
            raise self._map_http_error(exc) from exc

        if not raw:
            raise CloudProviderError("provider_error", f"阿里云盘接口 ({route}) 返回空响应")
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise CloudProviderError("provider_error", f"阿里云盘接口 ({route}) 返回非法 JSON") from exc
        return validate_alipan_api_payload(parsed, context=route, required_keys=required_keys)

    def get_default_drive_id(self, access_token: str) -> str:
        info = self._post_alipan(
            "/adrive/v1.0/user/getDriveInfo",
            access_token,
            {},
            required_keys=("default_drive_id",),
        )
        drive_id = str(info.get("default_drive_id") or "").strip()
        if not drive_id:
            raise CloudProviderError("provider_error", "阿里云盘未返回有效的 default_drive_id")
        return drive_id

    def _resolve_folder_id(
        self,
        access_token: str,
        drive_id: str,
        cloud_path: str,
        *,
        ensure_create: bool,
    ) -> str:
        norm = normalize_cloud_remote_path(cloud_path)
        if norm == "/":
            return "root"
        if not ensure_create:
            try:
                res = self._post_alipan(
                    "/adrive/v1.0/openFile/get_by_path",
                    access_token,
                    {"drive_id": drive_id, "file_path": norm},
                    required_keys=("file_id", "type"),
                )
            except CloudProviderError as exc:
                if exc.reason == "not_found":
                    raise CloudProviderError("provider_error", f"阿里云盘目录不存在: {norm}") from exc
                raise
            if str(res.get("type") or "") != "folder" or not str(res.get("file_id") or "").strip():
                raise CloudProviderError("provider_error", f"阿里云盘目标路径不是目录: {norm}")
            return str(res["file_id"]).strip()

        parent_id = "root"
        for seg in [s for s in norm.split("/") if s]:
            created = self._post_alipan(
                "/adrive/v1.0/openFile/create",
                access_token,
                {
                    "drive_id": drive_id,
                    "parent_file_id": parent_id,
                    "name": seg,
                    "type": "folder",
                    "check_name_mode": "refuse",
                },
                required_keys=("file_id",),
            )
            if created.get("type") is not None and str(created.get("type")).strip() != "folder":
                raise CloudProviderError("provider_error", f"阿里云盘目标路径不是目录: {seg}")
            fid = str(created.get("file_id") or "").strip()
            if not fid:
                raise CloudProviderError("provider_error", f"阿里云盘目录创建未返回 file_id: {seg}")
            parent_id = fid
        return parent_id

    def _get_part_upload_url(
        self,
        access_token: str,
        drive_id: str,
        file_id: str,
        upload_id: str,
        part_number: int,
    ) -> str:
        res = self._post_alipan(
            "/adrive/v1.0/openFile/getUploadUrl",
            access_token,
            {
                "drive_id": drive_id,
                "file_id": file_id,
                "upload_id": upload_id,
                "part_info_list": [{"part_number": part_number}],
            },
            required_keys=("part_info_list",),
        )
        plist = res.get("part_info_list")
        if not isinstance(plist, list) or not plist or not isinstance(plist[0], dict):
            raise CloudProviderError("provider_error", "阿里云盘 getUploadUrl 未返回有效分片地址")
        upload_url = _validate_provider_transfer_url(
            str(plist[0].get("upload_url") or ""),
            context="aliyundrive upload",
            allowed_origins=self._allowed_test_origins,
        )
        return upload_url

    def _list_remote_file_index(
        self, access_token: str, drive_id: str, folder_id: str
    ) -> dict[str, Any]:
        by_name: dict[str, list[dict[str, Any]]] = {}
        by_fid: dict[str, dict[str, Any]] = {}
        marker: str | None = None
        seen_markers: set[str] = set()
        while True:
            req_body: dict[str, Any] = {
                "drive_id": drive_id,
                "parent_file_id": folder_id,
                "limit": 200,
            }
            if marker:
                req_body["marker"] = marker
            res = self._post_alipan(
                "/adrive/v1.0/openFile/list",
                access_token,
                req_body,
                required_keys=("items",),
            )
            items = res.get("items")
            if not isinstance(items, list):
                raise CloudProviderError("provider_error", "阿里云盘文件列表 items 不是数组")
            for item in items:
                if not isinstance(item, dict) or str(item.get("type") or "").strip() != "file":
                    continue
                fname = str(item.get("name") or "")
                if not fname:
                    continue
                try:
                    fsize = int(item["size"]) if item.get("size") is not None else -1
                except (TypeError, ValueError):
                    fsize = -1
                hash_name = str(item.get("content_hash_name") or "sha1").lower()
                c_hash = str(item.get("content_hash") or "").strip().upper() if hash_name == "sha1" else ""
                fid = str(item.get("file_id") or "").strip()
                entry = {
                    "fid": fid,
                    "name": fname,
                    "size": fsize,
                    "sha1": c_hash,
                }
                by_name.setdefault(fname, []).append(entry)
                if fid:
                    by_fid[fid] = entry
            next_marker = str(res.get("next_marker") or "").strip()
            if not next_marker:
                break
            if next_marker in seen_markers:
                raise CloudProviderError("provider_error", "阿里云盘文件列表分页游标出现重复循环")
            seen_markers.add(next_marker)
            marker = next_marker
        return {"by_name": by_name, "by_fid": by_fid}

    def execute_upload(
        self,
        *,
        access_token: str,
        host_nas_dir: Path,
        cloud_path: str,
        resume_offset_bytes: int,
        progress_callback: Callable[[int, int, bool], bool],
        upload_state_factory: Callable[[str], Path] | None,
        io_guard: TransferIoGuard | None = None,
        verify_content: bool = False,
        only_rel_paths: set[str] | None = None,
        finalize_progress: bool = True,
        skip_exclusion_record: bool = False,
    ) -> dict[str, Any]:
        guard = io_guard or TransferIoGuard()
        if not guard.is_live():
            return {"aborted": True, "offsetBytes": resume_offset_bytes}

        def _on_local_excluded(rel_p: str, f_sz: int, reason: str) -> None:
            if not skip_exclusion_record:
                guard.record_transfer_event(
                    path=rel_p,
                    direction="upload",
                    status="skipped",
                    bytes_count=f_sz,
                    reason=reason,
                )

        local_entries = _collect_local_regular_files(
            host_nas_dir,
            filters=guard.filters,
            on_excluded=_on_local_excluded,
        )
        if only_rel_paths is not None:
            local_entries = [e for e in local_entries if e[0] in only_rel_paths]
        total_bytes = sum(sz for _, _, sz, _ in local_entries)
        drive_id = self.get_default_drive_id(access_token)
        root_folder_id = self._resolve_folder_id(access_token, drive_id, cloud_path, ensure_create=True)
        if not guard.is_live():
            return {"aborted": True, "offsetBytes": resume_offset_bytes}
        target_root_id = f"alipan:{drive_id}:{root_folder_id}"

        committed_prev = guard.read_committed_upload_manifest(
            cloud_path=cloud_path,
            target_root_id=target_root_id,
            upload_state_factory=upload_state_factory,
        )
        ledger = guard.read_transfer_ledger(upload_state_factory=upload_state_factory)
        raw_completed = ledger.get("completedFiles") if isinstance(ledger.get("completedFiles"), dict) else {}
        raw_partials = ledger.get("partialFiles") if isinstance(ledger.get("partialFiles"), list) else []
        current_paths = {rel_p for rel_p, _, _, _ in local_entries}
        for stale_rel in raw_partials:
            if isinstance(stale_rel, str) and stale_rel not in current_paths:
                guard.clear_upload_state(f"ali-up-{stale_rel}", upload_state_factory=upload_state_factory)
        active_partials: set[str] = {
            str(p) for p in raw_partials if isinstance(p, str) and p in current_paths
        }
        merged_completed_ali = {**committed_prev, **raw_completed}
        completed_files: dict[str, dict[str, Any]] = {
            str(k): dict(v)
            for k, v in merged_completed_ali.items()
            if isinstance(k, str) and k in current_paths and isinstance(v, dict)
        }
        ali_up_ledger = _ShardedTransferLedger(
            direction="upload",
            guard=guard,
            upload_state_factory=upload_state_factory,
            completed_files=completed_files,
            partial_files=active_partials,
        )
        if (
            any(k not in current_paths for k in raw_completed)
            or len(active_partials) != len(raw_partials)
            or (ledger.get("version") == 1 and raw_completed)
            or any(k in current_paths and k not in raw_completed for k in committed_prev)
        ):
            if not ali_up_ledger.flush_all():
                return {"aborted": True, "offsetBytes": 0}

        with guard.bind_transfer_ledger(ali_up_ledger):
            folder_cache: dict[str, str] = {"": root_folder_id}
            remote_dir_cache: dict[str, dict[str, Any]] = {}
            global_cursor = 0
            last_skip_pct = -1

            for rel_posix, file_path, file_size, file_identity in local_entries:
                if not guard.is_live():
                    return {"aborted": True, "offsetBytes": global_cursor}

                sess_key = f"ali-up-{rel_posix}"
                saved_sess = (
                    guard.read_upload_state(sess_key, upload_state_factory=upload_state_factory)
                    if (rel_posix in active_partials or rel_posix not in completed_files)
                    else None
                )

                rel_obj = Path(rel_posix)
                parent_rel = rel_obj.parent.as_posix() if rel_obj.parent.as_posix() != "." else ""
                if parent_rel not in folder_cache:
                    sub_cloud = f"{cloud_path.rstrip('/')}/{parent_rel}"
                    folder_cache[parent_rel] = self._resolve_folder_id(
                        access_token, drive_id, sub_cloud, ensure_create=True
                    )
                    if not guard.is_live():
                        return {"aborted": True, "offsetBytes": global_cursor}
                parent_folder_id = folder_cache[parent_rel]

                # Fast-skip unchanged files in regular incremental runs using stored stat identity
                # + live remote confirmation without reading local bytes; explicit full content
                # verification (verify_content=True) always reads file bytes instead of trusting cache.
                done_rec = completed_files.get(rel_posix)
                done_sha1 = _valid_sha1_upper(done_rec.get("sha1")) if isinstance(done_rec, dict) else ""
                done_candidate = (
                    isinstance(done_rec, dict)
                    and not isinstance(saved_sess, dict)
                    and _safe_int(done_rec.get("size"), -1) == file_size
                    and bool(done_sha1)
                    and str(done_rec.get("driveId") or "") == drive_id
                    and str(done_rec.get("parentDirId") or "") == parent_folder_id
                )
                stat_matched = (
                    not verify_content
                    and done_candidate
                    and _record_matches_file_identity(done_rec, file_identity)
                )
                remote_confirmed = False
                if stat_matched:
                    assert isinstance(done_rec, dict)
                    if parent_folder_id not in remote_dir_cache:
                        remote_dir_cache[parent_folder_id] = self._list_remote_file_index(
                            access_token, drive_id, parent_folder_id
                        )
                        if not guard.is_live():
                            return {"aborted": True, "offsetBytes": global_cursor}
                    remote_confirmed = _confirm_remote_upload_entry(
                        remote_dir_cache[parent_folder_id], done_rec, rel_obj.name, file_size, done_sha1
                    )
                if remote_confirmed:
                    _require_same_file_path(file_path, file_identity)
                    global_cursor += file_size
                    pct_done = min(99, int(global_cursor * 100 // max(1, total_bytes)))
                    if pct_done != last_skip_pct:
                        last_skip_pct = pct_done
                        if not progress_callback(pct_done, global_cursor, False):
                            return {"aborted": True, "offsetBytes": global_cursor}
                    continue

                file_sha1, _ = _compute_file_sha1_and_pre128k_upper(file_path, guard, file_identity)
                if done_candidate and not stat_matched and done_sha1 == file_sha1:
                    assert isinstance(done_rec, dict)
                    if parent_folder_id not in remote_dir_cache:
                        remote_dir_cache[parent_folder_id] = self._list_remote_file_index(
                            access_token, drive_id, parent_folder_id
                        )
                        if not guard.is_live():
                            return {"aborted": True, "offsetBytes": global_cursor}
                    if _confirm_remote_upload_entry(
                        remote_dir_cache[parent_folder_id], done_rec, rel_obj.name, file_size, file_sha1
                    ):
                        refreshed_rec = {
                            **done_rec,
                            "sha1": file_sha1,
                            **_file_identity_fields(file_identity),
                        }
                        if not ali_up_ledger.record_completed(rel_posix, refreshed_rec):
                            return {"aborted": True, "offsetBytes": global_cursor}
                        global_cursor += file_size
                        pct_done = min(99, int(global_cursor * 100 // max(1, total_bytes)))
                        if pct_done != last_skip_pct:
                            last_skip_pct = pct_done
                            if not progress_callback(pct_done, global_cursor, False):
                                return {"aborted": True, "offsetBytes": global_cursor}
                        continue
                if rel_posix in completed_files:
                    if not ali_up_ledger.remove_completed(rel_posix):
                        return {"aborted": True, "offsetBytes": global_cursor}

                resuming_file = (
                    isinstance(saved_sess, dict)
                    and saved_sess.get("driveId") == drive_id
                    and saved_sess.get("parentFolderId") == parent_folder_id
                    and saved_sess.get("sha1") == file_sha1
                    and _safe_int(saved_sess.get("fileSize"), -1) == file_size
                    and bool(saved_sess.get("fileId"))
                    and bool(saved_sess.get("uploadId"))
                )
                part_bytes = (
                    max(
                        TRANSFER_CHUNK_BYTES,
                        _parse_provider_int(
                            saved_sess.get("partBytes"),
                            field_name="partBytes",
                            default=self.part_bytes,
                        ),
                    )
                    if resuming_file and isinstance(saved_sess, dict)
                    else self.part_bytes
                )
                num_parts = max(1, (file_size + part_bytes - 1) // part_bytes) if file_size > 0 else 1

                completed_parts: set[int] = set()
                completed_bytes_init = 0
                if resuming_file:
                    assert isinstance(saved_sess, dict)
                    raw_completed_parts = saved_sess.get("completedParts") or []
                    if not isinstance(raw_completed_parts, list):
                        raise CloudProviderError("provider_error", "阿里云盘续传分片记录格式非法")
                    completed_parts = {
                        _parse_provider_int(x, field_name="partNumber")
                        for x in raw_completed_parts
                    }
                    completed_bytes_init = sum(
                        min(part_bytes, max(0, file_size - (pnum - 1) * part_bytes))
                        for pnum in completed_parts
                        if 1 <= pnum <= num_parts
                    )
                init_offset = min(global_cursor + file_size, global_cursor + completed_bytes_init)
                pct_start = int(init_offset * 100 // max(1, total_bytes))
                if not progress_callback(min(99, pct_start), init_offset, False):
                    return {"aborted": True, "offsetBytes": init_offset}

                part_urls: dict[int, str] = {}
                if resuming_file:
                    assert isinstance(saved_sess, dict)
                    file_id = str(saved_sess["fileId"])
                    upload_id = str(saved_sess["uploadId"])
                else:
                    create_res = self._post_alipan(
                        "/adrive/v1.0/openFile/create",
                        access_token,
                        {
                            "drive_id": drive_id,
                            "parent_file_id": parent_folder_id,
                            "name": rel_obj.name,
                            "type": "file",
                            "check_name_mode": "auto_rename",
                            "size": file_size,
                            "content_hash": file_sha1.lower(),
                            "content_hash_name": "sha1",
                            "part_info_list": [{"part_number": i} for i in range(1, num_parts + 1)],
                        },
                        required_keys=("file_id",),
                    )
                    file_id = str(create_res.get("file_id") or "").strip()
                    if not file_id:
                        raise CloudProviderError("provider_error", "阿里云盘创建文件未返回 file_id")
                    is_rapid = create_res.get("rapid_upload") is True
                    is_exist = create_res.get("exist") is True
                    if is_rapid or is_exist:
                        if is_rapid:
                            rapid_hash_name = str(create_res.get("content_hash_name") or "sha1").strip().lower()
                            rapid_hash = str(create_res.get("content_hash") or "").strip().upper()
                            if rapid_hash and (rapid_hash_name != "sha1" or rapid_hash != file_sha1):
                                raise CloudProviderError(
                                    "provider_error",
                                    f"阿里云盘秒传校验哈希不一致: {rel_obj.name}",
                                )
                        else:
                            meta_doc = create_res
                            if "content_hash" not in meta_doc or "size" not in meta_doc:
                                meta_doc = self._post_alipan(
                                    "/adrive/v1.0/openFile/get",
                                    access_token,
                                    {"drive_id": drive_id, "file_id": file_id},
                                    required_keys=("file_id",),
                                )
                            meta_type = str(meta_doc.get("type") or "file").strip()
                            meta_size = _safe_int(meta_doc.get("size"), -1)
                            meta_hash_name = str(meta_doc.get("content_hash_name") or "sha1").strip().lower()
                            meta_hash = str(meta_doc.get("content_hash") or "").strip().upper()
                            if (
                                meta_type != "file"
                                or meta_size != file_size
                                or meta_hash_name != "sha1"
                                or meta_hash != file_sha1
                            ):
                                raise CloudProviderError(
                                    "provider_error",
                                    f"阿里云盘远端已存在同名条目且内容校验不一致: {rel_obj.name}",
                                )
                        guard.clear_upload_state(sess_key, upload_state_factory=upload_state_factory)
                        active_partials.discard(rel_posix)
                        if not ali_up_ledger.record_completed(
                            rel_posix,
                            {
                                "size": file_size,
                                "sha1": file_sha1,
                                "driveId": drive_id,
                                "parentDirId": parent_folder_id,
                                "remoteFileId": file_id,
                                **_file_identity_fields(file_identity),
                            },
                        ):
                            return {"aborted": True, "offsetBytes": global_cursor}
                        guard.record_transfer_event(
                            path=rel_posix,
                            direction="upload",
                            status="transferred",
                            bytes_count=file_size,
                        )
                        global_cursor += file_size
                        pct_rapid = int(global_cursor * 100 // max(1, total_bytes))
                        if not progress_callback(min(99, pct_rapid), global_cursor, False):
                            return {"aborted": True, "offsetBytes": global_cursor}
                        continue

                    upload_id = str(create_res.get("upload_id") or "").strip()
                    if not upload_id:
                        raise CloudProviderError("provider_error", "阿里云盘创建分片上传未返回 upload_id")
                    for p_item in create_res.get("part_info_list") or []:
                        if isinstance(p_item, dict) and p_item.get("part_number") and p_item.get("upload_url"):
                            part_urls[_parse_provider_int(p_item["part_number"], field_name="part_number")] = (
                                _validate_provider_transfer_url(
                                    str(p_item["upload_url"]),
                                    context="aliyundrive upload",
                                    allowed_origins=self._allowed_test_origins,
                                )
                            )
                    completed_parts = set()
                    if not guard.save_upload_state(
                        sess_key,
                        {
                            "driveId": drive_id,
                            "parentFolderId": parent_folder_id,
                            "fileId": file_id,
                            "uploadId": upload_id,
                            "sha1": file_sha1,
                            "fileSize": file_size,
                            "partBytes": part_bytes,
                            "completedParts": [],
                        },
                        upload_state_factory=upload_state_factory,
                    ):
                        return {"aborted": True, "offsetBytes": global_cursor}
                    if rel_posix not in active_partials:
                        active_partials.add(rel_posix)
                        if not ali_up_ledger.flush_header_if_changed():
                            return {"aborted": True, "offsetBytes": global_cursor}

                try:
                    for part_num in range(1, num_parts + 1):
                        part_offset = (part_num - 1) * part_bytes
                        part_len = min(part_bytes, file_size - part_offset) if file_size > 0 else 0
                        if part_num in completed_parts:
                            pct_skip = int((global_cursor + part_offset + part_len) * 100 // max(1, total_bytes))
                            if not progress_callback(min(99, pct_skip), global_cursor + part_offset + part_len, False):
                                return {"aborted": True, "offsetBytes": global_cursor + part_offset + part_len}
                            continue

                        pct_before = int((global_cursor + part_offset) * 100 // max(1, total_bytes))
                        if not progress_callback(min(99, pct_before), global_cursor + part_offset, False):
                            return {"aborted": True, "offsetBytes": global_cursor + part_offset}

                        upload_url = _validate_provider_transfer_url(
                            part_urls.get(part_num)
                            or self._get_part_upload_url(access_token, drive_id, file_id, upload_id, part_num),
                            context="aliyundrive upload",
                            resolve_dns=False,
                            allowed_origins=self._allowed_test_origins,
                        )
                        put_headers = {
                            "Content-Type": "application/octet-stream",
                            "Content-Length": str(part_len),
                            "User-Agent": PROVIDER_USER_AGENT,
                        }
                        try:
                            with _BoundedFileSliceReader(file_path, part_offset, part_len, guard, file_identity) as slice_reader:
                                put_req = urllib.request.Request(
                                    upload_url,
                                    data=slice_reader,  # type: ignore[arg-type]
                                    headers=put_headers,
                                    method="PUT",
                                )
                                with _urlopen_transfer(
                                    put_req, timeout=self.timeout_sec, opener=self._transfer_opener
                                ) as resp_put:
                                    resp_put.read(4096)
                        except _TransferJobAborted:
                            raise
                        except Exception as exc:
                            raise _map_storage_http_error(
                                exc,
                                fallback_mapper=self._map_http_error,
                                allow_not_found=resuming_file,
                            ) from exc

                        completed_parts.add(part_num)
                        if not guard.save_upload_state(
                            sess_key,
                            {
                                "driveId": drive_id,
                                "parentFolderId": parent_folder_id,
                                "fileId": file_id,
                                "uploadId": upload_id,
                                "sha1": file_sha1,
                                "fileSize": file_size,
                                "partBytes": part_bytes,
                                "completedParts": sorted(completed_parts),
                            },
                            upload_state_factory=upload_state_factory,
                        ):
                            return {"aborted": True, "offsetBytes": global_cursor + part_offset}
                        done_in_file = part_offset + part_len
                        pct_after = int((global_cursor + done_in_file) * 100 // max(1, total_bytes))
                        if not progress_callback(min(99, pct_after), global_cursor + done_in_file, False):
                            return {"aborted": True, "offsetBytes": global_cursor + done_in_file}

                    comp_res = self._post_alipan(
                        "/adrive/v1.0/openFile/complete",
                        access_token,
                        {"drive_id": drive_id, "file_id": file_id, "upload_id": upload_id},
                        required_keys=("file_id",),
                    )
                except CloudProviderError as exc:
                    if resuming_file and exc.reason == "not_found":
                        guard.clear_upload_state(sess_key, upload_state_factory=upload_state_factory)
                        active_partials.discard(rel_posix)
                        ali_up_ledger.flush_header_if_changed()
                    raise
                comp_fid = str(comp_res.get("file_id") or "").strip()
                if comp_fid != file_id:
                    raise CloudProviderError("provider_error", "阿里云盘合并完成回执 file_id 不一致")
                if comp_res.get("size") is not None and _parse_provider_int(
                    comp_res["size"], field_name="size"
                ) != file_size:
                    raise CloudProviderError("provider_error", "阿里云盘合并完成回执大小不一致")
                comp_hash = str(comp_res.get("content_hash") or "").strip().upper()
                if comp_hash and (str(comp_res.get("content_hash_name") or "sha1").strip().lower() != "sha1"
                                  or comp_hash != file_sha1):
                    raise CloudProviderError("provider_error", "阿里云盘合并完成回执 SHA-1 不一致")
                guard.clear_upload_state(sess_key, upload_state_factory=upload_state_factory)
                active_partials.discard(rel_posix)
                if not ali_up_ledger.record_completed(
                    rel_posix,
                    {
                        "size": file_size,
                        "sha1": file_sha1,
                        "driveId": drive_id,
                        "parentDirId": parent_folder_id,
                        "remoteFileId": comp_fid,
                        **_file_identity_fields(file_identity),
                    },
                ):
                    return {"aborted": True, "offsetBytes": global_cursor}
                guard.record_transfer_event(
                    path=rel_posix,
                    direction="upload",
                    status="transferred",
                    bytes_count=file_size,
                )
                global_cursor += file_size

            if not ali_up_ledger.flush():
                return {"aborted": True, "offsetBytes": total_bytes}
            if finalize_progress:
                if not progress_callback(100, total_bytes, False):
                    return {"aborted": True, "offsetBytes": total_bytes}
            if only_rel_paths is None:
                if not guard.save_committed_upload_manifest(
                    completed_files,
                    cloud_path=cloud_path,
                    target_root_id=target_root_id,
                    upload_state_factory=upload_state_factory,
                ):
                    return {"aborted": True, "offsetBytes": total_bytes}
        if only_rel_paths is None:
            guard.clear_transfer_ledger(upload_state_factory=upload_state_factory)
        if finalize_progress:
            progress_callback(100, total_bytes, True)
        return {"completed": True, "transferredBytes": total_bytes}

    def list_remote_snapshot(
        self,
        *,
        access_token: str,
        cloud_path: str,
        io_guard: TransferIoGuard | None = None,
        ensure_root: bool = True,
        skip_exclusion_record: bool = False,
        excluded_paths: set[str] | None = None,
    ) -> tuple[list[dict[str, Any]], set[str], str]:
        guard = io_guard or TransferIoGuard()
        drive_id = self.get_default_drive_id(access_token)
        if not guard.is_live():
            return [], set(), drive_id
        root_folder_id = self._resolve_folder_id(access_token, drive_id, cloud_path, ensure_create=ensure_root)
        remote_entries: list[dict[str, Any]] = []
        remote_folders: set[str] = set()
        seen_folder_ids: set[str] = {root_folder_id}

        def _parse_iso_epoch(raw_ts: Any) -> int:
            if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool):
                return max(0, int(raw_ts))
            if isinstance(raw_ts, str) and raw_ts.strip():
                s = raw_ts.strip()
                if s.isdigit():
                    return max(0, int(s))
                try:
                    import datetime as _dt

                    iso = s[:-1] + "+00:00" if s.endswith("Z") else s
                    return max(0, int(_dt.datetime.fromisoformat(iso).timestamp()))
                except ValueError:
                    return 0
            return 0

        def _walk_alipan(folder_id: str, rel_prefix: str) -> None:
            marker: str | None = None
            seen_markers: set[str] = set()
            while True:
                if not guard.is_live():
                    return
                req_body: dict[str, Any] = {
                    "drive_id": drive_id,
                    "parent_file_id": folder_id,
                    "limit": 200,
                }
                if marker:
                    req_body["marker"] = marker
                res = self._post_alipan(
                    "/adrive/v1.0/openFile/list",
                    access_token,
                    req_body,
                    required_keys=("items",),
                )
                items = res.get("items")
                if not isinstance(items, list):
                    raise CloudProviderError("provider_error", "阿里云盘文件列表 items 不是数组")
                for item in items:
                    if not isinstance(item, dict):
                        raise CloudProviderError("provider_error", "阿里云盘文件列表包含非对象条目")
                    name = _validate_safe_remote_entry_name(str(item.get("name") or ""))
                    fid = str(item.get("file_id") or "").strip()
                    if not fid:
                        raise CloudProviderError("provider_error", f"阿里云盘目录项 ({name}) 缺少 file_id")
                    rel_posix = f"{rel_prefix}/{name}" if rel_prefix else name
                    raw_type = item.get("type")
                    if not isinstance(raw_type, str):
                        raise CloudProviderError(
                            "provider_error",
                            f"阿里云盘目录项 ({rel_posix}) 缺少或包含非法类型字段 type={raw_type!r}",
                        )
                    item_type = raw_type.strip()
                    if item_type == "folder":
                        if fid in seen_folder_ids:
                            raise CloudProviderError("provider_error", f"阿里云盘目录树存在循环引用 ({rel_posix})")
                        if rel_posix in remote_folders:
                            raise SecurityBoundaryError(
                                "CLOUD_PATH_CONFLICT",
                                f"阿里云盘目录存在重名子目录冲突: {rel_posix!r}",
                                int(HTTPStatus.CONFLICT),
                            )
                        remote_folders.add(rel_posix)
                        seen_folder_ids.add(fid)
                        try:
                            _walk_alipan(fid, rel_posix)
                        finally:
                            seen_folder_ids.discard(fid)
                    elif item_type == "file":
                        hash_name = str(item.get("content_hash_name") or "sha1").lower()
                        c_hash = str(item.get("content_hash") or "").strip().lower() if hash_name == "sha1" else ""
                        f_size = max(0, _parse_provider_int(item.get("size"), field_name="size", default=0))
                        excl_reason = guard.match_exclusion(rel_posix, f_size)
                        if excl_reason is not None:
                            if excluded_paths is not None:
                                excluded_paths.add(rel_posix)
                            if not skip_exclusion_record:
                                guard.record_transfer_event(
                                    path=rel_posix,
                                    direction="download",
                                    status="skipped",
                                    bytes_count=f_size,
                                    reason=excl_reason,
                                )
                            continue
                        mtime_sec = _parse_iso_epoch(item.get("updated_at") or item.get("created_at"))
                        remote_entries.append(
                            {
                                "fileId": fid,
                                "remoteId": fid,
                                "relPosix": rel_posix,
                                "size": f_size,
                                "sha1": c_hash,
                                "mtimeSec": mtime_sec,
                            }
                        )
                    else:
                        raise CloudProviderError(
                            "provider_error",
                            f"阿里云盘目录项 ({rel_posix}) 包含未知类型字段 type={raw_type!r}",
                        )
                next_marker = str(res.get("next_marker") or "").strip()
                if not next_marker:
                    break
                if next_marker in seen_markers:
                    raise CloudProviderError("provider_error", "阿里云盘目录分页游标出现重复循环")
                seen_markers.add(next_marker)
                marker = next_marker

        _walk_alipan(root_folder_id, "")
        return remote_entries, remote_folders, drive_id

    def execute_download(
        self,
        *,
        access_token: str,
        host_nas_dir: Path,
        cloud_path: str,
        resume_offset_bytes: int,
        partial_file_factory: Callable[[str], Path],
        progress_callback: Callable[[int, int, bool], bool],
        upload_state_factory: Callable[[str], Path] | None = None,
        io_guard: TransferIoGuard | None = None,
        only_rel_paths: set[str] | None = None,
        dest_rel_overrides: dict[str, str] | None = None,
        finalize_progress: bool = True,
        skip_exclusion_record: bool = False,
        conflict_policy: str = DEFAULT_DOWNLOAD_CONFLICT_POLICY,
    ) -> dict[str, Any]:
        effective_conflict_policy = _resolve_download_conflict_policy(conflict_policy)
        guard = io_guard or TransferIoGuard()
        if not guard.is_live():
            return {"aborted": True, "offsetBytes": resume_offset_bytes}
        remote_entries, remote_folders, drive_id = self.list_remote_snapshot(
            access_token=access_token,
            cloud_path=cloud_path,
            io_guard=guard,
            ensure_root=False,
            skip_exclusion_record=skip_exclusion_record,
        )
        if not guard.is_live():
            return {"aborted": True, "offsetBytes": resume_offset_bytes}
        if only_rel_paths is not None:
            remote_entries = [e for e in remote_entries if str(e["relPosix"]) in only_rel_paths]
        save_root = host_nas_dir.resolve()
        if only_rel_paths is None:
            _validate_download_manifest_targets(save_root, remote_entries, remote_folders)
        remote_entries.sort(key=lambda e: str(e["relPosix"]))
        total_bytes = sum(int(e["size"]) for e in remote_entries)
        if not remote_entries:
            if only_rel_paths is None:
                empty_ali_ledger = guard.read_transfer_ledger(upload_state_factory=upload_state_factory)
                empty_ali_partials = empty_ali_ledger.get("partialFiles") if isinstance(empty_ali_ledger.get("partialFiles"), dict) else {}
                for stale_rel in empty_ali_partials:
                    if isinstance(stale_rel, str):
                        stale_part = partial_file_factory(stale_rel)
                        if not guard.discard_partial_file(stale_part):
                            return {"aborted": True, "offsetBytes": 0}
                guard.clear_transfer_ledger(upload_state_factory=upload_state_factory)
            if finalize_progress:
                progress_callback(100, 0, True)
            return {"completed": True, "transferredBytes": 0}

        ledger = guard.read_transfer_ledger(upload_state_factory=upload_state_factory)
        raw_completed = ledger.get("completedFiles") if isinstance(ledger.get("completedFiles"), dict) else {}
        raw_partials = ledger.get("partialFiles") if isinstance(ledger.get("partialFiles"), dict) else {}
        current_remote_paths = {str(e["relPosix"]) for e in remote_entries}
        if only_rel_paths is None:
            for stale_rel in raw_partials:
                if isinstance(stale_rel, str) and stale_rel not in current_remote_paths:
                    stale_part = partial_file_factory(stale_rel)
                    if not guard.discard_partial_file(stale_part):
                        return {"aborted": True, "offsetBytes": 0}
        completed_files: dict[str, dict[str, Any]] = {
            str(k): dict(v)
            for k, v in raw_completed.items()
            if isinstance(k, str) and k in current_remote_paths and isinstance(v, dict)
        }
        partial_files: dict[str, dict[str, Any]] = {
            str(k): dict(v)
            for k, v in raw_partials.items()
            if isinstance(k, str) and k in current_remote_paths and isinstance(v, dict)
        }
        ali_dl_ledger = _ShardedTransferLedger(
            direction="download",
            guard=guard,
            upload_state_factory=upload_state_factory,
            completed_files=completed_files,
            partial_files=partial_files,
        )
        if (
            len(completed_files) != len(raw_completed)
            or len(partial_files) != len(raw_partials)
            or (ledger.get("version") == 1 and completed_files)
        ):
            if not ali_dl_ledger.flush_all():
                return {"aborted": True, "offsetBytes": 0}

        save_root = host_nas_dir.resolve()
        global_cursor = 0
        last_skip_pct = -1
        conflict_count = 0
        skipped_count = 0
        with guard.bind_transfer_ledger(ali_dl_ledger):
            for entry in remote_entries:
                if not guard.is_live():
                    return {"aborted": True, "offsetBytes": global_cursor}
                rel_posix = str(entry["relPosix"])
                dest_rel = (dest_rel_overrides or {}).get(rel_posix, rel_posix)
                entry_fid = str(entry["fileId"])
                f_size = int(entry["size"])
                entry_sha1 = str(entry["sha1"] or "").lower()
                dest_file = _prepare_safe_dest_path(save_root, dest_rel, create_dirs=False)

                done_rec = completed_files.get(rel_posix)
                rec_sha1_ali = (
                    str(done_rec.get("sha1") or "").strip().lower() if isinstance(done_rec, dict) else ""
                )
                check_sha1_ali = entry_sha1 or rec_sha1_ali
                exact_local_match = (
                    rel_posix not in partial_files and re.fullmatch(r"[0-9a-f]{40}", entry_sha1) is not None
                    and _verify_downloaded_local_file(dest_file, expected_size=f_size,
                        expected_sha1_lower=entry_sha1, recorded_stat=None, is_live=guard.is_live)
                )
                if exact_local_match or (
                    not exact_local_match and isinstance(done_rec, dict)
                    and str(done_rec.get("fileId") or "") == entry_fid
                    and int(done_rec.get("size", -1)) == f_size
                    and (not entry_sha1 or not rec_sha1_ali or rec_sha1_ali == entry_sha1)
                    and _verify_downloaded_local_file(
                        dest_file,
                        expected_size=f_size,
                        expected_sha1_lower=check_sha1_ali,
                        recorded_stat=done_rec.get("nasStat"),
                        is_live=guard.is_live,
                    )
                ):
                    if rel_posix in partial_files:
                        if not guard.discard_partial_file(partial_file_factory(rel_posix)):
                            return {"aborted": True, "offsetBytes": global_cursor}
                        partial_files.pop(rel_posix, None)
                        if not ali_dl_ledger.flush_header_if_changed():
                            return {"aborted": True, "offsetBytes": global_cursor}
                    global_cursor += f_size
                    pct_done = min(99, int(global_cursor * 100 // max(1, total_bytes)))
                    if pct_done != last_skip_pct:
                        last_skip_pct = pct_done
                        if not progress_callback(pct_done, global_cursor, False):
                            return {"aborted": True, "offsetBytes": global_cursor}
                    continue
                if not guard.is_live():
                    return {"aborted": True, "offsetBytes": global_cursor}
                if rel_posix in completed_files:
                    if not ali_dl_ledger.remove_completed(rel_posix):
                        return {"aborted": True, "offsetBytes": global_cursor}

                if effective_conflict_policy == "keep_both":
                    dest_lstat_kb_ali: os.stat_result | None = None
                    try:
                        dest_lstat_kb_ali = os.lstat(dest_file)
                    except FileNotFoundError:
                        dest_lstat_kb_ali = None
                    if dest_lstat_kb_ali is not None:
                        if stat.S_ISLNK(dest_lstat_kb_ali.st_mode):
                            raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "目标文件被替换为非法符号链接")
                        if stat.S_ISREG(dest_lstat_kb_ali.st_mode):
                            conflict_sha1_ali = (
                                entry_sha1
                                if re.fullmatch(r"[0-9a-f]{40}", entry_sha1) is not None
                                else (
                                    rec_sha1_ali
                                    if isinstance(done_rec, dict)
                                    and str(done_rec.get("fileId") or "") == entry_fid
                                    and int(done_rec.get("size", -1)) == f_size
                                    and re.fullmatch(r"[0-9a-f]{40}", rec_sha1_ali) is not None
                                    else ""
                                )
                            )
                            if conflict_sha1_ali:
                                matched_conflict_ali = _find_matching_conflict_copy(
                                    dest_file,
                                    expected_size=f_size,
                                    verified_sha1_lower=conflict_sha1_ali,
                                    is_live=guard.is_live,
                                )
                                if not guard.is_live():
                                    return {"aborted": True, "offsetBytes": global_cursor}
                                if matched_conflict_ali is not None:
                                    if not guard.discard_partial_file(partial_file_factory(rel_posix)):
                                        return {"aborted": True, "offsetBytes": global_cursor}
                                    if rel_posix in partial_files:
                                        partial_files.pop(rel_posix, None)
                                        if not ali_dl_ledger.flush_header_if_changed():
                                            return {"aborted": True, "offsetBytes": global_cursor}
                                    global_cursor += f_size
                                    pct_done = min(99, int(global_cursor * 100 // max(1, total_bytes)))
                                    if pct_done != last_skip_pct:
                                        last_skip_pct = pct_done
                                        if not progress_callback(pct_done, global_cursor, False):
                                            return {"aborted": True, "offsetBytes": global_cursor}
                                    continue

                if effective_conflict_policy == "skip":
                    dest_lstat_ali: os.stat_result | None = None
                    try:
                        dest_lstat_ali = os.lstat(dest_file)
                    except FileNotFoundError:
                        dest_lstat_ali = None
                    if dest_lstat_ali is not None:
                        if stat.S_ISLNK(dest_lstat_ali.st_mode):
                            raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "目标文件被替换为非法符号链接")
                        if stat.S_ISREG(dest_lstat_ali.st_mode):
                            if not guard.discard_partial_file(partial_file_factory(rel_posix)):
                                return {"aborted": True, "offsetBytes": global_cursor}
                            if rel_posix in partial_files:
                                partial_files.pop(rel_posix, None)
                                if not ali_dl_ledger.flush_header_if_changed():
                                    return {"aborted": True, "offsetBytes": global_cursor}
                            skipped_count += 1
                            global_cursor += f_size
                            pct_done = min(99, int(global_cursor * 100 // max(1, total_bytes)))
                            if pct_done != last_skip_pct:
                                last_skip_pct = pct_done
                                if not progress_callback(pct_done, global_cursor, False):
                                    return {"aborted": True, "offsetBytes": global_cursor}
                            continue

                part_path = partial_file_factory(rel_posix)
                if part_path.is_symlink():
                    raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "断点分片文件包含非法符号链接")

                local_start = 0
                if part_path.is_file():
                    part_size = int(part_path.stat().st_size)
                    part_rec = partial_files.get(rel_posix)
                    if isinstance(part_rec, dict):
                        part_matches = (
                            str(part_rec.get("fileId") or "") == entry_fid
                            and int(part_rec.get("size", -1)) == f_size
                            and (not entry_sha1 or not part_rec.get("sha1") or str(part_rec.get("sha1")).lower() == entry_sha1)
                        )
                        if part_matches and 0 < part_size < f_size:
                            local_start = part_size

                partial_files[rel_posix] = {"fileId": entry_fid, "size": f_size, "sha1": entry_sha1}
                if not ali_dl_ledger.flush_header_if_changed():
                    return {"aborted": True, "offsetBytes": global_cursor + local_start}

                pct_init = int((global_cursor + local_start) * 100 // max(1, total_bytes))
                if not progress_callback(min(99, pct_init), global_cursor + local_start, False):
                    return {"aborted": True, "offsetBytes": global_cursor + local_start}

                dl_res = self._post_alipan(
                    "/adrive/v1.0/openFile/getDownloadUrl",
                    access_token,
                    {"drive_id": drive_id, "file_id": entry_fid},
                    required_keys=("url",),
                )
                if not guard.is_live():
                    return {"aborted": True, "offsetBytes": global_cursor + local_start}
                dl_url = _validate_provider_transfer_url(
                    str(dl_res.get("url") or ""),
                    context="aliyundrive download",
                    resolve_dns=False,
                    allowed_origins=self._allowed_test_origins,
                )

                aborted = _stream_download_with_range_and_verify(
                    dl_url=dl_url,
                    dl_headers={"User-Agent": PROVIDER_USER_AGENT},
                    save_root=save_root,
                    rel_posix=dest_rel,
                    dest_file=dest_file,
                    part_path=part_path,
                    expected_size=f_size,
                    expected_sha1_lower=entry_sha1,
                    local_start=local_start,
                    global_cursor=global_cursor,
                    total_bytes=total_bytes,
                    timeout_sec=self.timeout_sec,
                    progress_callback=progress_callback,
                    map_http_error=self._map_http_error,
                    io_guard=guard,
                    allowed_origins=self._allowed_test_origins,
                    transfer_opener=self._transfer_opener,
                    conflict_policy=effective_conflict_policy,
                )
                if aborted is not None:
                    return aborted
                partial_files.pop(rel_posix, None)
                commit_outcome_ali, published_path_ali = guard.last_commit_result
                if commit_outcome_ali == "conflict_kept_both":
                    conflict_count += 1
                elif commit_outcome_ali == "skipped":
                    skipped_count += 1
                if commit_outcome_ali == "skipped":
                    if not ali_dl_ledger.flush_header_if_changed():
                        return {"aborted": True, "offsetBytes": global_cursor}
                    guard.record_transfer_event(
                        path=dest_rel,
                        direction="download",
                        status="skipped",
                        bytes_count=f_size,
                        reason="本地文件已存在（按跳过策略保留本地文件）",
                    )
                else:
                    stat_path_ali = published_path_ali if published_path_ali is not None else dest_file
                    dest_st_ali = os.lstat(stat_path_ali)
                    if not ali_dl_ledger.record_completed(
                        rel_posix,
                        {
                            "fileId": entry_fid,
                            "size": f_size,
                            "sha1": entry_sha1,
                            "nasStat": [
                                int(dest_st_ali.st_size),
                                int(dest_st_ali.st_mtime_ns),
                                int(dest_st_ali.st_ino),
                            ],
                        },
                    ):
                        return {"aborted": True, "offsetBytes": global_cursor}
                    guard.record_transfer_event(
                        path=dest_rel,
                        direction="download",
                        status="conflicted" if commit_outcome_ali == "conflict_kept_both" else "transferred",
                        bytes_count=f_size,
                        reason="本地存在不同内容文件，已保留冲突副本" if commit_outcome_ali == "conflict_kept_both" else "",
                    )
                global_cursor += f_size

            if not ali_dl_ledger.flush():
                return {"aborted": True, "offsetBytes": total_bytes}
            if finalize_progress:
                if not progress_callback(100, total_bytes, False):
                    return {"aborted": True, "offsetBytes": total_bytes}
        if only_rel_paths is None:
            guard.clear_transfer_ledger(upload_state_factory=upload_state_factory)
        if finalize_progress:
            progress_callback(100, total_bytes, True)
        result_ali: dict[str, Any] = {"completed": True, "transferredBytes": total_bytes}
        if conflict_count > 0:
            result_ali["conflictCount"] = conflict_count
        if skipped_count > 0:
            result_ali["skippedCount"] = skipped_count
        return result_ali


class RealHttpCloudProviderGateway:
    """Production HTTPS gateway calling official 115 Open & AliyunDrive Open OAuth and transfer APIs.

    Follows AGENTS.md boundary: never fabricates authorization completion or fake transfers when
    external OAuth credentials or network reachability are absent.
    """

    ENDPOINTS: dict[str, tuple[str, str]] = {
        "115sync": (
            "https://passportapi.115.com/open/authDeviceCode",
            "https://passportapi.115.com/open/deviceCodeToToken",
        ),
        "aliyundrivesync": (
            "https://openapi.alipan.com/oauth/authorize/qrcode",
            "https://openapi.alipan.com/oauth/access_token",
        ),
    }
    TRANSFER_BASES: dict[str, str] = {
        "115sync": "https://proapi.115.com",
        "aliyundrivesync": "https://openapi.alipan.com",
    }
    OPEN115_QRCODE_BASE = "https://qrcodeapi.115.com"

    def __init__(
        self,
        timeout_sec: float = 8.0,
        api_base_overrides: dict[str, str] | None = None,
        upload_part_bytes: int | None = None,
        opener_factory: Callable[[frozenset[tuple[str, str, int]]], urllib.request.OpenerDirector] = _build_transfer_opener,
    ) -> None:
        self.timeout_sec = timeout_sec
        self.api_base_overrides = {
            k: v.rstrip("/") for k, v in (api_base_overrides or {}).items() if v
        }
        self.upload_part_bytes = upload_part_bytes
        allowed_origins: set[tuple[str, str, int]] = set()
        for override_base in self.api_base_overrides.values():
            allowed_origins.update(_extract_loopback_test_origins(override_base))
        self._allowed_test_origins = frozenset(allowed_origins)
        self._opener_factory = opener_factory
        self._transfer_opener = opener_factory(self._allowed_test_origins)
        self._pkce_verifiers: dict[str, str] = {}
        self._qr_115_meta: dict[str, dict[str, str]] = {}
        self._pkce_lock = threading.Lock()

    def evict_qr_session_meta(self, qr_code_token: str) -> None:
        if not qr_code_token:
            return
        with self._pkce_lock:
            self._pkce_verifiers.pop(qr_code_token, None)
            self._qr_115_meta.pop(qr_code_token, None)

    def seed_qr_session_meta(self, qr_code_token: str, meta: dict[str, Any]) -> None:
        if not qr_code_token or not isinstance(meta, dict):
            return
        qr_time = str(meta.get("qrTime") or "").strip()
        qr_sign = str(meta.get("qrSign") or "").strip()
        code_verifier = str(meta.get("codeVerifier") or "").strip()
        if qr_time or qr_sign or code_verifier:
            with self._pkce_lock:
                if code_verifier:
                    if qr_code_token in self._pkce_verifiers:
                        existing_v = self._pkce_verifiers.pop(qr_code_token)
                        self._pkce_verifiers[qr_code_token] = existing_v or code_verifier
                    else:
                        if len(self._pkce_verifiers) >= 64:
                            self._pkce_verifiers.pop(next(iter(self._pkce_verifiers)))
                        self._pkce_verifiers[qr_code_token] = code_verifier
                if qr_time or qr_sign:
                    if qr_code_token in self._qr_115_meta:
                        entry = self._qr_115_meta.pop(qr_code_token)
                    else:
                        if len(self._qr_115_meta) >= 64:
                            self._qr_115_meta.pop(next(iter(self._qr_115_meta)))
                        entry = {}
                    if qr_time and not entry.get("time"):
                        entry["time"] = qr_time
                    if qr_sign and not entry.get("sign"):
                        entry["sign"] = qr_sign
                    self._qr_115_meta[qr_code_token] = entry

    def _oauth_urls(self, provider_id: str) -> tuple[str, str]:
        if provider_id not in self.ENDPOINTS:
            raise CloudProviderError("provider_error", f"不支持的云盘提供商: {provider_id}")
        override = self.api_base_overrides.get(provider_id)
        if override:
            default_auth, default_token = self.ENDPOINTS[provider_id]
            auth_path = urllib.parse.urlsplit(default_auth).path
            token_path = urllib.parse.urlsplit(default_token).path
            return f"{override}{auth_path}", f"{override}{token_path}"
        return self.ENDPOINTS[provider_id]

    def _transfer_base(self, provider_id: str) -> str:
        if provider_id not in self.TRANSFER_BASES:
            raise CloudProviderError("provider_error", f"不支持的云盘提供商: {provider_id}")
        return self.api_base_overrides.get(provider_id) or self.TRANSFER_BASES[provider_id]

    @staticmethod
    def _map_http_error(exc: Exception, *, err_body_bytes: bytes | None = None) -> CloudProviderError:
        if isinstance(exc, CloudProviderError):
            return exc
        if isinstance(exc, urllib.error.HTTPError):
            raw_bytes = (
                err_body_bytes
                if err_body_bytes is not None
                else _read_http_error_body_safe(exc, max_bytes=8192)
            )
            err_body = raw_bytes.decode("utf-8", errors="ignore").lower()
            if exc.code in (400, 401, 403) and _invalid_client_code(err_body):
                return CloudProviderError("invalid_app_id", "此 App ID 不可用，请核对后重新输入")
            if exc.code in (401, 403):
                return CloudProviderError("auth_expired", "登录授权已过期，请重新扫码授权")
            return CloudProviderError("network_error", f"远端云盘接口响应异常 (HTTP {exc.code})")
        return CloudProviderError("network_error", "暂时无法连接远端云盘服务")

    def verify_and_start_device_auth(self, provider_id: str, app_id: str) -> dict[str, Any]:
        auth_url, _ = self._oauth_urls(provider_id)
        code_verifier = ""
        if provider_id == "115sync":
            code_verifier = secrets.token_urlsafe(32)[:48]
            code_challenge = base64.b64encode(hashlib.sha256(code_verifier.encode("ascii")).digest()).decode("ascii")
            payload = urllib.parse.urlencode(
                {
                    "client_id": app_id,
                    "code_challenge": code_challenge,
                    "code_challenge_method": "sha256",
                }
            ).encode("utf-8")
            headers = {
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
                "User-Agent": PROVIDER_USER_AGENT,
            }
        else:
            code_verifier = secrets.token_urlsafe(48)[:64]
            payload = json.dumps(
                {
                    "client_id": app_id,
                    "scopes": ["user:base", "file:all:read", "file:all:write"],
                    "code_challenge": code_verifier,
                    "code_challenge_method": "plain",
                }
            ).encode("utf-8")
            headers = {
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": PROVIDER_USER_AGENT,
            }

        req = urllib.request.Request(auth_url, data=payload, headers=headers, method="POST")
        try:
            with _urlopen_transfer(req, timeout=self.timeout_sec, opener=self._transfer_opener) as resp:
                data = json.loads(resp.read(65536).decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err_body = _read_http_error_body_safe(exc, max_bytes=8192).decode("utf-8", errors="ignore").lower()
            if exc.code in (400, 401, 403) and _invalid_client_code(err_body):
                raise CloudProviderError("invalid_app_id", "此 App ID 不可用，请核对后重新输入") from exc
            raise CloudProviderError("network_error", "暂时无法验证，请重试") from exc
        except CloudProviderError:
            raise
        except Exception as exc:
            raise CloudProviderError("network_error", "暂时无法验证，请重试") from exc

        if isinstance(data, dict):
            err_code = str(data.get("code") or data.get("error") or "").lower()
            if data.get("state") in (False, 0) or (err_code and err_code not in ("0", "200", "ok")):
                if _invalid_client_code(err_code):
                    raise CloudProviderError("invalid_app_id", "此 App ID 不可用，请核对后重新输入")
                raise CloudProviderError("provider_error", "服务商暂未允许生成登录二维码，请稍后重试")
            inner = data.get("data") if isinstance(data.get("data"), dict) else data
            token = str(inner.get("uid") or inner.get("sid") or inner.get("device_code") or "").strip()
            qr_url = str(inner.get("qrcode") or inner.get("qrCodeUrl") or "").strip()
            qr_time = "" if inner.get("time") is None else str(inner.get("time")).strip()
            qr_sign = str(inner.get("sign") or "").strip()
            if provider_id == "115sync" and (not qr_time or not qr_sign):
                raise CloudProviderError("provider_error", "服务商返回的二维码信息不完整")
            if token and qr_url:
                with self._pkce_lock:
                    if code_verifier:
                        if len(self._pkce_verifiers) >= 64:
                            self._pkce_verifiers.pop(next(iter(self._pkce_verifiers)))
                        self._pkce_verifiers[token] = code_verifier
                    if provider_id == "115sync":
                        if len(self._qr_115_meta) >= 64:
                            self._qr_115_meta.pop(next(iter(self._qr_115_meta)))
                        self._qr_115_meta[token] = {"time": qr_time, "sign": qr_sign}
                out_meta: dict[str, Any] = {
                    "qrCodeToken": token,
                    "qrUrl": qr_url,
                    "expiresInSec": _parse_provider_int(inner.get("expires_in"), field_name="expires_in", default=300),
                    "codeVerifier": code_verifier,
                }
                if provider_id == "115sync":
                    out_meta["qrTime"] = qr_time
                    out_meta["qrSign"] = qr_sign
                return out_meta
        raise CloudProviderError("provider_error", "服务商返回的二维码信息不完整")

    def _fetch_account_profile(
        self,
        provider_id: str,
        access_token: str,
        fallback_user_id: str,
        fallback_user_name: str,
    ) -> tuple[str, str, str, str]:
        if provider_id == "115sync":
            adapter = Open115TransferAdapter(
                api_base=self._transfer_base("115sync"),
                timeout_sec=self.timeout_sec,
                part_bytes=self.upload_part_bytes or DEFAULT_115_PART_BYTES,
                map_http_error=self._map_http_error,
                opener_factory=self._opener_factory,
            )
            _, info = adapter._request_115("GET", "/open/user/info", access_token)
            if not isinstance(info, dict):
                raise CloudProviderError("provider_error", "115 用户资料响应格式非法")
            uid = str(info.get("user_id") or fallback_user_id).strip()
            uname = str(info.get("user_name") or fallback_user_name or uid).strip()
            space = info.get("rt_space_info") if isinstance(info.get("rt_space_info"), dict) else {}
            used = str(((space.get("all_use") or {}) if isinstance(space.get("all_use"), dict) else {}).get("size_format") or "已授权")
            total = str(((space.get("all_total") or {}) if isinstance(space.get("all_total"), dict) else {}).get("size_format") or "云端配额已连接")
            if not uid:
                raise CloudProviderError("provider_error", "115 用户资料缺少稳定 user_id")
            return uid, uname, used, total

        ali_adapter = AliyunDriveOpenTransferAdapter(
            api_base=self._transfer_base("aliyundrivesync"),
            timeout_sec=self.timeout_sec,
            part_bytes=self.upload_part_bytes or DEFAULT_ALIPAN_PART_BYTES,
            map_http_error=self._map_http_error,
            opener_factory=self._opener_factory,
        )
        info = ali_adapter._post_alipan(
            "/adrive/v1.0/user/getDriveInfo",
            access_token,
            {},
            required_keys=("default_drive_id",),
        )
        uid = str(info.get("user_id") or fallback_user_id).strip()
        uname = str(info.get("nick_name") or info.get("name") or fallback_user_name or uid).strip()
        if not uid:
            raise CloudProviderError("provider_error", "阿里云盘用户资料缺少稳定 user_id")
        return uid, uname, "已授权", "云端配额已连接"

    def poll_device_auth(
        self,
        provider_id: str,
        app_id: str,
        qr_code_token: str,
    ) -> dict[str, Any]:
        _, token_url = self._oauth_urls(provider_id)
        if provider_id == "115sync":
            with self._pkce_lock:
                verifier = self._pkce_verifiers.get(qr_code_token, "")
                qr_meta_115 = dict(self._qr_115_meta.get(qr_code_token) or {})
            qr_time = str(qr_meta_115.get("time") or "").strip()
            qr_sign = str(qr_meta_115.get("sign") or "").strip()
            if not qr_time or not qr_sign:
                raise CloudProviderError("provider_error", "115 扫码会话缺少签名参数 (time/sign)")
            if not verifier:
                raise CloudProviderError("provider_error", "115 扫码会话缺少 PKCE 校验参数 (code_verifier)")

            qrcode_base = (
                self.api_base_overrides.get("115sync_qrcode")
                or self.api_base_overrides.get("115sync")
                or self.OPEN115_QRCODE_BASE
            )
            status_qs = urllib.parse.urlencode({"uid": qr_code_token, "time": qr_time, "sign": qr_sign})
            st_115_req = urllib.request.Request(
                f"{qrcode_base}/get/status/?{status_qs}",
                headers={"Accept": "application/json", "User-Agent": PROVIDER_USER_AGENT},
                method="GET",
            )
            try:
                with _urlopen_transfer(st_115_req, timeout=self.timeout_sec, opener=self._transfer_opener) as st_115_resp:
                    st_115_raw = st_115_resp.read(32768)
                st_115_doc = json.loads(st_115_raw.decode("utf-8")) if st_115_raw else None
            except urllib.error.HTTPError as exc:
                http_code = exc.code
                try:
                    exc.close()
                except Exception:
                    pass
                raise CloudProviderError(
                    "network_error",
                    f"115 扫码状态查询异常 (HTTP {http_code})",
                ) from exc
            except CloudProviderError:
                raise
            except Exception as exc:
                raise CloudProviderError("network_error", "暂时无法连接远端授权服务") from exc

            if not isinstance(st_115_doc, dict):
                raise CloudProviderError("provider_error", "115 扫码状态接口返回非对象响应")
            st_115_code = str(st_115_doc.get("code") or st_115_doc.get("errno") or "").strip()
            st_115_raw_inner = st_115_doc.get("data") if isinstance(st_115_doc.get("data"), dict) else {}
            raw_115_status = st_115_raw_inner.get("status")
            if st_115_code in ("40199002", "40140119") or (type(raw_115_status) is int and raw_115_status < 0):
                with self._pkce_lock:
                    self._pkce_verifiers.pop(qr_code_token, None)
                    self._qr_115_meta.pop(qr_code_token, None)
                return {"status": "expired"}

            st_115_inner = validate_115_api_envelope(st_115_doc, context="qrcode/get/status")
            if not isinstance(st_115_inner, dict) or type(st_115_inner.get("status")) is not int:
                raise CloudProviderError("provider_error", "115 扫码状态响应缺少有效的 data.status 整型字段")
            qr_115_status_num = int(st_115_inner["status"])
            if qr_115_status_num in (0, 1):
                return {"status": "pending"}
            if qr_115_status_num < 0:
                with self._pkce_lock:
                    self._pkce_verifiers.pop(qr_code_token, None)
                    self._qr_115_meta.pop(qr_code_token, None)
                return {"status": "expired"}
            if qr_115_status_num != 2:
                raise CloudProviderError("provider_error", f"115 扫码状态未知: {qr_115_status_num}")

            form_fields = {"uid": qr_code_token, "client_id": app_id}
            if verifier:
                form_fields["code_verifier"] = verifier
            req = urllib.request.Request(
                token_url,
                data=urllib.parse.urlencode(form_fields).encode("utf-8"),
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Accept": "application/json",
                    "User-Agent": PROVIDER_USER_AGENT,
                },
                method="POST",
            )
            try:
                with _urlopen_transfer(req, timeout=self.timeout_sec, opener=self._transfer_opener) as resp:
                    raw_115_tok = resp.read(65536)
                data = json.loads(raw_115_tok.decode("utf-8")) if raw_115_tok else None
            except urllib.error.HTTPError as exc:
                http_code = exc.code
                err_raw = _read_http_error_body_safe(exc, max_bytes=16384)
                if err_raw:
                    try:
                        validate_115_api_envelope(json.loads(err_raw.decode("utf-8")), context="open/deviceCodeToToken")
                    except CloudProviderError:
                        raise
                    except Exception:
                        pass
                raise CloudProviderError(
                    "network_error",
                    f"115 授权码换取令牌失败 (HTTP {http_code})",
                ) from exc
            except CloudProviderError:
                raise
            except Exception as exc:
                raise CloudProviderError("network_error", "暂时无法连接远端授权服务") from exc

            if isinstance(data, dict) and str(data.get("code") or data.get("errno") or "").strip() in (
                "40140119",
                "40199002",
            ):
                with self._pkce_lock:
                    self._pkce_verifiers.pop(qr_code_token, None)
                    self._qr_115_meta.pop(qr_code_token, None)
                return {"status": "expired"}
            tok_115_inner = validate_115_api_envelope(data, context="open/deviceCodeToToken")
            if not isinstance(tok_115_inner, dict) or not str(tok_115_inner.get("access_token") or "").strip():
                raise CloudProviderError("provider_error", "115 deviceCodeToToken 缺少有效的 access_token")
        else:
            oauth_base = self.api_base_overrides.get("aliyundrivesync") or "https://openapi.alipan.com"
            status_url = f"{oauth_base}/oauth/qrcode/{urllib.parse.quote(qr_code_token, safe='')}/status"
            st_req = urllib.request.Request(
                status_url,
                headers={"Accept": "application/json", "User-Agent": PROVIDER_USER_AGENT},
                method="GET",
            )
            try:
                with _urlopen_transfer(st_req, timeout=self.timeout_sec, opener=self._transfer_opener) as st_resp:
                    st_raw = st_resp.read(32768)
                st_data = json.loads(st_raw.decode("utf-8")) if st_raw else None
            except urllib.error.HTTPError as exc:
                http_code = exc.code
                err_raw = _read_http_error_body_safe(exc, max_bytes=16384)
                err_text = err_raw.decode("utf-8", errors="ignore")
                err_lower = err_text.lower()
                if "qrcodeexpired" in err_lower or "invalidresource.qrcode" in err_lower:
                    with self._pkce_lock:
                        self._pkce_verifiers.pop(qr_code_token, None)
                    return {"status": "expired"}
                if http_code in (400, 401, 403) and _invalid_client_code(err_lower):
                    raise CloudProviderError("invalid_app_id", "此 App ID 不可用，请核对后重新输入") from exc
                raise CloudProviderError(
                    "network_error",
                    f"阿里云盘扫码状态查询异常 (HTTP {http_code})",
                ) from exc
            except CloudProviderError:
                raise
            except Exception as exc:
                raise CloudProviderError("network_error", "暂时无法连接远端授权服务") from exc

            if not isinstance(st_data, dict):
                raise CloudProviderError("provider_error", "阿里云盘扫码状态接口返回非对象响应")
            raw_err_code = str(st_data.get("code") or "").strip()
            raw_qr_status = str(st_data.get("status") or "").strip()
            if raw_err_code == "QRCodeExpired" or raw_qr_status == "QRCodeExpired":
                with self._pkce_lock:
                    self._pkce_verifiers.pop(qr_code_token, None)
                return {"status": "expired"}

            validate_alipan_api_payload(st_data, context="oauth/qrcode/status", required_keys=("status",))
            if raw_qr_status in ("WaitLogin", "NotLoggedIn", "ScanSuccess"):
                return {"status": "pending"}
            if raw_qr_status != "LoginSuccess":
                raise CloudProviderError("provider_error", f"阿里云盘扫码状态未知: {raw_qr_status}")

            auth_code = str(st_data.get("authCode") or "").strip()
            if not auth_code:
                raise CloudProviderError("provider_error", "阿里云盘扫码确认回执缺少有效的 authCode")

            with self._pkce_lock:
                ali_verifier = self._pkce_verifiers.get(qr_code_token, "")
            if not ali_verifier:
                raise CloudProviderError("provider_error", "阿里云盘扫码会话缺少 PKCE 校验参数 (code_verifier)")
            token_body: dict[str, Any] = {
                "client_id": app_id,
                "grant_type": "authorization_code",
                "code": auth_code,
                "code_verifier": ali_verifier,
            }

            req = urllib.request.Request(
                token_url,
                data=json.dumps(token_body).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "User-Agent": PROVIDER_USER_AGENT,
                },
                method="POST",
            )
            try:
                with _urlopen_transfer(req, timeout=self.timeout_sec, opener=self._transfer_opener) as resp:
                    raw_tok = resp.read(65536)
                data = json.loads(raw_tok.decode("utf-8")) if raw_tok else None
            except urllib.error.HTTPError as exc:
                http_code = exc.code
                err_raw = _read_http_error_body_safe(exc, max_bytes=16384)
                if err_raw:
                    try:
                        validate_alipan_api_payload(json.loads(err_raw.decode("utf-8")), context="oauth/access_token")
                    except CloudProviderError:
                        raise
                    except Exception:
                        pass
                raise CloudProviderError(
                    "network_error",
                    f"阿里云盘授权码换取令牌失败 (HTTP {http_code})",
                ) from exc
            except CloudProviderError:
                raise
            except Exception as exc:
                raise CloudProviderError("network_error", "暂时无法连接远端授权服务") from exc
            validate_alipan_api_payload(data, context="oauth/access_token", required_keys=("access_token",))

        if isinstance(data, dict):
            status_str = str(data.get("status") or "").lower()
            code_str = str(data.get("code") or data.get("errno") or "").strip()
            if status_str in ("expired", "qrcodeexpired") or code_str in ("40140119",):
                with self._pkce_lock:
                    self._pkce_verifiers.pop(qr_code_token, None)
                    self._qr_115_meta.pop(qr_code_token, None)
                return {"status": "expired"}
            inner = data.get("data") if isinstance(data.get("data"), dict) else data
            access_tok = str(inner.get("access_token") or data.get("access_token") or "").strip()
            refresh_tok = str(inner.get("refresh_token") or data.get("refresh_token") or "").strip()
            if access_tok:
                raw_uid = str(inner.get("user_id") or data.get("user_id") or "").strip()
                raw_uname = str(inner.get("user_name") or data.get("user_name") or "").strip()
                if raw_uid:
                    acct_id, acct_name, q_used, q_total = raw_uid, (raw_uname or raw_uid), "已授权", "云端配额已连接"
                else:
                    acct_id, acct_name, q_used, q_total = self._fetch_account_profile(
                        provider_id, access_tok, raw_uid, raw_uname
                    )
                with self._pkce_lock:
                    self._pkce_verifiers.pop(qr_code_token, None)
                    self._qr_115_meta.pop(qr_code_token, None)
                return {
                    "status": "authorized",
                    "accountId": acct_id,
                    "accountName": acct_name,
                    "quotaUsedText": q_used,
                    "quotaTotalText": q_total,
                    "accessToken": access_tok,
                    "refreshToken": refresh_tok,
                }
        return {"status": "pending"}

    def probe_account_health(
        self,
        provider_id: str,
        app_id: str,
        access_token: str,
    ) -> dict[str, Any]:
        if not app_id or not access_token:
            raise CloudProviderError("auth_expired", "登录授权已过期")
        if provider_id == "115sync":
            adapter_115 = Open115TransferAdapter(
                api_base=self._transfer_base("115sync"),
                timeout_sec=self.timeout_sec,
                part_bytes=self.upload_part_bytes or DEFAULT_115_PART_BYTES,
                map_http_error=self._map_http_error,
                opener_factory=self._opener_factory,
            )
            _, info = adapter_115._request_115("GET", "/open/user/info", access_token)
            if not isinstance(info, dict):
                raise CloudProviderError("provider_error", "115 用户健康探针缺少对象负载")
            return {"ok": True}
        if provider_id == "aliyundrivesync":
            adapter_ali = AliyunDriveOpenTransferAdapter(
                api_base=self._transfer_base("aliyundrivesync"),
                timeout_sec=self.timeout_sec,
                part_bytes=self.upload_part_bytes or DEFAULT_ALIPAN_PART_BYTES,
                map_http_error=self._map_http_error,
                opener_factory=self._opener_factory,
            )
            adapter_ali.get_default_drive_id(access_token)
            return {"ok": True}
        raise CloudProviderError("provider_error", f"不支持的云盘提供商: {provider_id}")

    def refresh_access_token(
        self,
        provider_id: str,
        app_id: str,
        refresh_token: str,
    ) -> dict[str, str]:
        cleaned_refresh = (refresh_token or "").strip()
        if not app_id or not cleaned_refresh:
            raise CloudProviderError("auth_expired", "缺少有效的刷新令牌，请重新扫码授权")

        if provider_id == "115sync":
            passport_base = self.api_base_overrides.get("115sync") or "https://passportapi.115.com"
            req_115 = urllib.request.Request(
                f"{passport_base}/open/refreshToken",
                data=urllib.parse.urlencode({"refresh_token": cleaned_refresh}).encode("utf-8"),
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Accept": "application/json",
                    "User-Agent": PROVIDER_USER_AGENT,
                },
                method="POST",
            )
            try:
                with _urlopen_transfer(req_115, timeout=self.timeout_sec, opener=self._transfer_opener) as resp_115:
                    raw_115 = resp_115.read(65536)
                doc_115 = json.loads(raw_115.decode("utf-8")) if raw_115 else None
            except urllib.error.HTTPError as exc:
                err_raw = _read_http_error_body_safe(exc, max_bytes=16384)
                if err_raw:
                    try:
                        validate_115_api_envelope(json.loads(err_raw.decode("utf-8")), context="open/refreshToken")
                    except CloudProviderError:
                        raise
                    except Exception:
                        pass
                raise self._map_http_error(exc, err_body_bytes=err_raw) from exc
            except Exception as exc:
                raise self._map_http_error(exc) from exc

            tok_inner = validate_115_api_envelope(doc_115, context="open/refreshToken")
            if not isinstance(tok_inner, dict):
                raise CloudProviderError("provider_error", "115 refreshToken 响应缺少对象负载")
            new_access = str(tok_inner.get("access_token") or "").strip()
            new_refresh = str(tok_inner.get("refresh_token") or cleaned_refresh).strip()
            if not new_access:
                raise CloudProviderError("auth_expired", "115 refreshToken 未返回有效的 access_token")
            return {"accessToken": new_access, "refreshToken": new_refresh}

        if provider_id == "aliyundrivesync":
            _, token_url = self._oauth_urls("aliyundrivesync")
            req_ali = urllib.request.Request(
                token_url,
                data=json.dumps(
                    {
                        "client_id": app_id,
                        "grant_type": "refresh_token",
                        "refresh_token": cleaned_refresh,
                    }
                ).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "User-Agent": PROVIDER_USER_AGENT,
                },
                method="POST",
            )
            try:
                with _urlopen_transfer(req_ali, timeout=self.timeout_sec, opener=self._transfer_opener) as resp_ali:
                    raw_ali = resp_ali.read(65536)
                doc_ali = json.loads(raw_ali.decode("utf-8")) if raw_ali else None
            except urllib.error.HTTPError as exc:
                err_raw = _read_http_error_body_safe(exc, max_bytes=16384)
                if err_raw:
                    try:
                        validate_alipan_api_payload(
                            json.loads(err_raw.decode("utf-8")),
                            context="oauth/access_token/refresh",
                        )
                    except CloudProviderError:
                        raise
                    except Exception:
                        pass
                raise self._map_http_error(exc, err_body_bytes=err_raw) from exc
            except Exception as exc:
                raise self._map_http_error(exc) from exc

            validate_alipan_api_payload(
                doc_ali,
                context="oauth/access_token/refresh",
                required_keys=("access_token",),
            )
            assert isinstance(doc_ali, dict)
            new_access = str(doc_ali.get("access_token") or "").strip()
            new_refresh = str(doc_ali.get("refresh_token") or cleaned_refresh).strip()
            if not new_access:
                raise CloudProviderError("auth_expired", "阿里云盘刷新令牌未返回有效的 access_token")
            return {"accessToken": new_access, "refreshToken": new_refresh}

        raise CloudProviderError("provider_error", f"不支持的云盘提供商: {provider_id}")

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
        conflict_policy: str = DEFAULT_DOWNLOAD_CONFLICT_POLICY,
        verify_content: bool = False,
    ) -> dict[str, Any]:
        if not app_id or not access_token:
            raise CloudProviderError("auth_expired", "登录授权已失效，无法执行同步任务")
        if direction not in VALID_DIRECTIONS:
            raise CloudProviderError("provider_error", f"不支持的同步方向: {direction}")

        if provider_id == "115sync":
            adapter_115 = Open115TransferAdapter(
                api_base=self._transfer_base("115sync"),
                timeout_sec=self.timeout_sec,
                part_bytes=self.upload_part_bytes or DEFAULT_115_PART_BYTES,
                map_http_error=self._map_http_error,
                opener_factory=self._opener_factory,
            )
            if direction == "bidirectional":
                return _execute_bidirectional_sync(
                    adapter=adapter_115,
                    access_token=access_token,
                    host_nas_dir=host_nas_dir,
                    cloud_path=cloud_path,
                    resume_offset_bytes=resume_offset_bytes,
                    partial_file_factory=partial_file_factory,
                    progress_callback=progress_callback,
                    upload_state_factory=upload_state_factory,
                    io_guard=io_guard,
                )
            if direction == "upload":
                return adapter_115.execute_upload(
                    access_token=access_token,
                    host_nas_dir=host_nas_dir,
                    cloud_path=cloud_path,
                    resume_offset_bytes=resume_offset_bytes,
                    progress_callback=progress_callback,
                    upload_state_factory=upload_state_factory,
                    io_guard=io_guard,
                    verify_content=verify_content,
                )
            return adapter_115.execute_download(
                access_token=access_token,
                host_nas_dir=host_nas_dir,
                cloud_path=cloud_path,
                resume_offset_bytes=resume_offset_bytes,
                partial_file_factory=partial_file_factory,
                progress_callback=progress_callback,
                upload_state_factory=upload_state_factory,
                io_guard=io_guard,
                conflict_policy=conflict_policy,
            )

        if provider_id == "aliyundrivesync":
            adapter_ali = AliyunDriveOpenTransferAdapter(
                api_base=self._transfer_base("aliyundrivesync"),
                timeout_sec=self.timeout_sec,
                part_bytes=self.upload_part_bytes or DEFAULT_ALIPAN_PART_BYTES,
                map_http_error=self._map_http_error,
                opener_factory=self._opener_factory,
            )
            if direction == "bidirectional":
                return _execute_bidirectional_sync(
                    adapter=adapter_ali,
                    access_token=access_token,
                    host_nas_dir=host_nas_dir,
                    cloud_path=cloud_path,
                    resume_offset_bytes=resume_offset_bytes,
                    partial_file_factory=partial_file_factory,
                    progress_callback=progress_callback,
                    upload_state_factory=upload_state_factory,
                    io_guard=io_guard,
                )
            if direction == "upload":
                return adapter_ali.execute_upload(
                    access_token=access_token,
                    host_nas_dir=host_nas_dir,
                    cloud_path=cloud_path,
                    resume_offset_bytes=resume_offset_bytes,
                    progress_callback=progress_callback,
                    upload_state_factory=upload_state_factory,
                    io_guard=io_guard,
                    verify_content=verify_content,
                )
            return adapter_ali.execute_download(
                access_token=access_token,
                host_nas_dir=host_nas_dir,
                cloud_path=cloud_path,
                resume_offset_bytes=resume_offset_bytes,
                partial_file_factory=partial_file_factory,
                progress_callback=progress_callback,
                upload_state_factory=upload_state_factory,
                io_guard=io_guard,
                conflict_policy=conflict_policy,
            )

        raise CloudProviderError("provider_error", f"不支持的云盘提供商: {provider_id}")


def _execute_bidirectional_sync(
    *,
    adapter: Open115TransferAdapter | AliyunDriveOpenTransferAdapter,
    access_token: str,
    host_nas_dir: Path,
    cloud_path: str,
    resume_offset_bytes: int,
    partial_file_factory: Callable[[str], Path],
    progress_callback: Callable[[int, int, bool], bool],
    upload_state_factory: Callable[[str], Path] | None = None,
    io_guard: TransferIoGuard | None = None,
) -> dict[str, Any]:
    """Three-way bidirectional sync backed by a per-task baseline snapshot ledger.

    - Propagates local-only and remote-only additions/modifications.
    - Never auto-propagates deletions by default (protects against accidental erasure).
    - Resolves two-sided conflicts safely by keeping the winning version at the canonical
      path and writing a deterministic timestamped conflict copy for the losing version,
      recording a `conflicted` entry in transfer history.
    """
    guard = io_guard or TransferIoGuard()
    if not guard.is_live():
        return {"aborted": True, "offsetBytes": resume_offset_bytes}

    local_excluded_paths: set[str] = set()

    def _on_local_excluded(rel_p: str, f_sz: int, reason: str) -> None:
        local_excluded_paths.add(rel_p)
        guard.record_transfer_event(
            path=rel_p,
            direction="bidirectional",
            status="skipped",
            bytes_count=f_sz,
            reason=reason,
        )

    local_entries = _collect_local_regular_files(
        host_nas_dir,
        filters=guard.filters,
        on_excluded=_on_local_excluded,
    )
    if not guard.is_live():
        return {"aborted": True, "offsetBytes": resume_offset_bytes}

    local_map: dict[str, dict[str, Any]] = {}
    for rel_posix, file_path, file_size, st_res in local_entries:
        if not guard.is_live():
            return {"aborted": True, "offsetBytes": resume_offset_bytes}
        sha1_upper, _ = _compute_file_sha1_and_pre128k_upper(file_path, guard, st_res)
        local_map[rel_posix] = {
            "path": file_path,
            "size": file_size,
            "sha1": sha1_upper,
            "mtimeSec": int(getattr(st_res, "st_mtime", 0)),
            "mtimeNs": int(getattr(st_res, "st_mtime_ns", 0)),
        }

    remote_excluded_paths: set[str] = set()
    snap_res = adapter.list_remote_snapshot(
        access_token=access_token,
        cloud_path=cloud_path,
        io_guard=guard,
        ensure_root=True,
        skip_exclusion_record=False,
        excluded_paths=remote_excluded_paths,
    )
    remote_entries = snap_res[0]
    if not guard.is_live():
        return {"aborted": True, "offsetBytes": resume_offset_bytes}

    remote_map: dict[str, dict[str, Any]] = {}
    remote_duplicates: set[str] = set()
    for entry in remote_entries:
        rel_p = str(entry["relPosix"])
        if rel_p in remote_map:
            remote_duplicates.add(rel_p)
        remote_map[rel_p] = {
            "size": int(entry["size"]),
            "sha1": str(entry.get("sha1") or "").strip().upper(),
            "remoteId": str(entry.get("remoteId") or entry.get("fid") or entry.get("fileId") or ""),
            "mtimeSec": int(entry.get("mtimeSec") or 0),
        }

    baseline_files = guard.read_baseline_ledger(
        cloud_path=cloud_path,
        upload_state_factory=upload_state_factory,
    )

    to_upload: set[str] = set()
    to_download: set[str] = set()
    remote_conflict_downloads: dict[str, str] = {}  # remote_rel -> local_conflict_rel
    unverified_paths: list[str] = []
    excluded_any_side: set[str] = local_excluded_paths | remote_excluded_paths
    existing_paths: set[str] = set(local_map.keys()) | set(remote_map.keys()) | excluded_any_side
    conflict_policy = _resolve_bidirectional_conflict_policy(guard.conflict_policy)
    now_ts = int(guard.wall_clock())
    ts_str = time.strftime("%Y%m%d-%H%M%S", time.gmtime(now_ts))
    save_root = host_nas_dir.resolve()
    next_baseline: dict[str, dict[str, Any]] = {}

    for rel in sorted(existing_paths):
        loc = local_map.get(rel)
        rem = remote_map.get(rel)
        base = baseline_files.get(rel) if isinstance(baseline_files.get(rel), dict) else None

        if rel in excluded_any_side:
            # At least one side has an existing file at `rel` that was filtered out
            # (e.g. exceeded maxFileSizeBytes). Never treat a filtered path as absent
            # and never upload/download to overwrite it; preserve any prior baseline.
            if base is not None:
                next_baseline[rel] = dict(base)
            continue

        if loc is not None and rem is None:
            # Local-only: upload ONLY when the path has no existing baseline (new file).
            # When a baseline exists, remote was deleted: keep the local file and preserve
            # the original baseline without auto-recreating the deleted remote side even if
            # the surviving local file is subsequently modified.
            if base is None:
                to_upload.add(rel)
            else:
                next_baseline[rel] = dict(base)
        elif rem is not None and loc is None:
            # Remote-only: download ONLY when the path has no existing baseline (new file).
            # When a baseline exists, local was deleted: keep the remote file and preserve
            # the original baseline without auto-recreating the deleted local side even if
            # the surviving remote file is subsequently modified.
            if base is None:
                to_download.add(rel)
            else:
                next_baseline[rel] = dict(base)
        elif loc is not None and rem is not None:
            if rel in remote_duplicates:
                if base is not None:
                    next_baseline[rel] = dict(base)
                unverified_paths.append(rel)
                guard.record_transfer_event(
                    path=rel,
                    direction="bidirectional",
                    status="conflicted",
                    bytes_count=loc["size"],
                    reason="云端存在同名重复文件，无法可靠比对原路径内容，已保留原基线待核实",
                )
                continue

            has_remote_digest = bool(rem["sha1"])
            same_content = (
                has_remote_digest
                and loc["size"] == rem["size"]
                and loc["sha1"] == rem["sha1"]
            )
            if same_content:
                next_baseline[rel] = {
                    "size": loc["size"],
                    "sha1": loc["sha1"],
                    "localMtimeNs": loc["mtimeNs"],
                    "remoteId": rem["remoteId"],
                    "remoteUpdatedAt": rem["mtimeSec"],
                }
                continue

            if not has_remote_digest:
                if base is not None:
                    next_baseline[rel] = dict(base)
                unverified_paths.append(rel)
                guard.record_transfer_event(
                    path=rel,
                    direction="bidirectional",
                    status="conflicted",
                    bytes_count=loc["size"],
                    reason="云端缺少可靠内容摘要（SHA-1），无法可靠核实内容一致性，已保留原基线待核实",
                )
                continue

            if base is None:
                local_changed = True
                remote_changed = True
            else:
                base_sha1 = str(base.get("sha1") or "").upper()
                base_size = int(base.get("size", -1))
                local_changed = (loc["size"] != base_size) or (loc["sha1"] != base_sha1)
                remote_changed = (rem["size"] != base_size) or (rem["sha1"] != base_sha1)

            if local_changed and not remote_changed:
                to_upload.add(rel)
            elif remote_changed and not local_changed:
                to_download.add(rel)
            else:
                # Two-sided conflict: preserve BOTH versions deterministically!
                if conflict_policy == "prefer_local":
                    winner = "local"
                elif conflict_policy == "prefer_remote":
                    winner = "remote"
                else:
                    winner = "local" if loc["mtimeSec"] >= rem["mtimeSec"] else "remote"

                if winner == "remote":
                    conflict_rel = _build_conflict_copy_rel_path(rel, ts_str, "local", existing_paths)
                    conflict_dest = _prepare_safe_dest_path(save_root, conflict_rel, create_dirs=True)
                    shutil.copy2(loc["path"], conflict_dest)
                    to_download.add(rel)
                    to_upload.add(conflict_rel)
                    guard.record_transfer_event(
                        path=rel,
                        direction="bidirectional",
                        status="conflicted",
                        bytes_count=loc["size"],
                        reason=f"双向冲突（保留云端较新版本），本地版本已另存为 {conflict_rel}",
                    )
                else:
                    conflict_rel = _build_conflict_copy_rel_path(rel, ts_str, "remote", existing_paths)
                    remote_conflict_downloads[rel] = conflict_rel
                    to_upload.add(rel)
                    to_upload.add(conflict_rel)
                    guard.record_transfer_event(
                        path=rel,
                        direction="bidirectional",
                        status="conflicted",
                        bytes_count=rem["size"],
                        reason=f"双向冲突（保留本地较新版本），云端版本已另存为 {conflict_rel}",
                    )

    transferred_total = 0

    def _sub_progress(pct: int, offset_b: int, _confirmed: bool) -> bool:
        return progress_callback(min(99, max(0, pct)), transferred_total + offset_b, False)

    # Phase 1a: Download remote conflict copies to conflict-copy paths
    if remote_conflict_downloads:
        res_rc = adapter.execute_download(
            access_token=access_token,
            host_nas_dir=host_nas_dir,
            cloud_path=cloud_path,
            resume_offset_bytes=0,
            partial_file_factory=partial_file_factory,
            progress_callback=_sub_progress,
            upload_state_factory=upload_state_factory,
            io_guard=guard,
            only_rel_paths=set(remote_conflict_downloads.keys()),
            dest_rel_overrides=remote_conflict_downloads,
            finalize_progress=False,
            skip_exclusion_record=True,
            conflict_policy="overwrite",
        )
        if res_rc.get("aborted"):
            return res_rc
        transferred_total += int(res_rc.get("transferredBytes") or 0)

    # Phase 1b: Download remote-only / remote-newer / remote-winning canonical files
    if to_download:
        res_dl = adapter.execute_download(
            access_token=access_token,
            host_nas_dir=host_nas_dir,
            cloud_path=cloud_path,
            resume_offset_bytes=0,
            partial_file_factory=partial_file_factory,
            progress_callback=_sub_progress,
            upload_state_factory=upload_state_factory,
            io_guard=guard,
            only_rel_paths=to_download,
            finalize_progress=False,
            skip_exclusion_record=True,
            conflict_policy="overwrite",
        )
        if res_dl.get("aborted"):
            return res_dl
        transferred_total += int(res_dl.get("transferredBytes") or 0)

    # Phase 2: Upload local-only / local-newer / conflict copies
    post_remote_by_rel: dict[str, list[dict[str, Any]]] = {}
    if to_upload:
        res_ul = adapter.execute_upload(
            access_token=access_token,
            host_nas_dir=host_nas_dir,
            cloud_path=cloud_path,
            resume_offset_bytes=0,
            progress_callback=_sub_progress,
            upload_state_factory=upload_state_factory,
            io_guard=guard,
            only_rel_paths=to_upload,
            finalize_progress=False,
            skip_exclusion_record=True,
        )
        if res_ul.get("aborted"):
            return res_ul
        transferred_total += int(res_ul.get("transferredBytes") or 0)
        if not guard.is_live():
            return {"aborted": True, "offsetBytes": transferred_total}
        post_snap_res = adapter.list_remote_snapshot(
            access_token=access_token,
            cloud_path=cloud_path,
            io_guard=guard,
            ensure_root=False,
            skip_exclusion_record=True,
        )
        for post_entry in post_snap_res[0]:
            p_rel = str(post_entry["relPosix"])
            post_remote_by_rel.setdefault(p_rel, []).append({
                "size": int(post_entry["size"]),
                "sha1": str(post_entry.get("sha1") or "").strip().upper(),
                "remoteId": str(post_entry.get("remoteId") or post_entry.get("fid") or post_entry.get("fileId") or ""),
                "mtimeSec": int(post_entry.get("mtimeSec") or 0),
            })

    # Refresh baseline ledger ONLY for reliably confirmed synced state
    for rel_p in sorted(to_download | to_upload | set(remote_conflict_downloads.values())):
        target_p = _prepare_safe_dest_path(save_root, rel_p, create_dirs=False)
        if not (target_p.is_file() and not target_p.is_symlink()):
            continue
        st_now = os.lstat(target_p)
        sha1_now, _ = _compute_file_sha1_and_pre128k_upper(target_p, guard, st_now)
        if rel_p in to_upload:
            candidates = post_remote_by_rel.get(rel_p, [])
            confirmed = (
                len(candidates) == 1
                and int(candidates[0]["size"]) == int(st_now.st_size)
                and bool(candidates[0]["sha1"])
                and candidates[0]["sha1"] == sha1_now
            )
            if confirmed:
                next_baseline[rel_p] = {
                    "size": int(st_now.st_size),
                    "sha1": sha1_now,
                    "localMtimeNs": int(st_now.st_mtime_ns),
                    "remoteId": candidates[0]["remoteId"],
                    "remoteUpdatedAt": candidates[0]["mtimeSec"] or int(guard.wall_clock()),
                }
            else:
                prev_base = baseline_files.get(rel_p)
                if isinstance(prev_base, dict):
                    next_baseline[rel_p] = dict(prev_base)
                else:
                    next_baseline.pop(rel_p, None)
                unverified_paths.append(rel_p)
                guard.record_transfer_event(
                    path=rel_p,
                    direction="bidirectional",
                    status="conflicted",
                    bytes_count=int(st_now.st_size),
                    reason="上传后未确认云端原路径已替换为最新内容（可能生成了云端副本或缺少摘要），已保留原基线待核实",
                )
        else:
            next_baseline[rel_p] = {
                "size": int(st_now.st_size),
                "sha1": sha1_now,
                "localMtimeNs": int(st_now.st_mtime_ns),
                "remoteId": remote_map.get(rel_p, {}).get("remoteId", ""),
                "remoteUpdatedAt": int(remote_map.get(rel_p, {}).get("mtimeSec") or guard.wall_clock()),
            }

    if not guard.save_baseline_ledger(
        next_baseline,
        cloud_path=cloud_path,
        upload_state_factory=upload_state_factory,
    ):
        return {"aborted": True, "offsetBytes": transferred_total}
    if unverified_paths:
        return {
            "completed": False,
            "verificationRequired": True,
            "unverifiedPaths": sorted(set(unverified_paths)),
            "transferredBytes": transferred_total,
        }
    if not progress_callback(100, transferred_total, False):
        return {"aborted": True, "offsetBytes": transferred_total}
    guard.clear_transfer_ledger(upload_state_factory=upload_state_factory)
    progress_callback(100, transferred_total, True)
    return {"completed": True, "transferredBytes": transferred_total}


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


class CloudSyncBackend:
    """Account-isolated, checkpoint-safe cloud sync backend for 115sync or aliyundrivesync."""

    PROGRESS_FLUSH_BYTES = 16 * 1024 * 1024
    PROGRESS_FLUSH_SEC = 5.0

    def __init__(
        self,
        *,
        provider_id: str,
        state_dir: Path,
        pool_mount: Path,
        owner_id: str = "u10001",
        gateway: CloudProviderGateway | None = None,
        wall_clock: Callable[[], float] = time.time,
        artifact_remover: Callable[[Path], None] | None = None,
        checkpoint_saver_hook: Callable[[str], None] | None = None,
        start_workers: bool = True,
        scheduler_poll_sec: float = 1.0,
        worker_quiesce_timeout_sec: float = 5.0,
        require_pool_ready: bool = True,
        require_pool_mount: bool = False,
        mount_checker: Callable[[Path], bool] = os.path.ismount,
        free_space_reader: Callable[[Path], tuple[int, int] | None] | None = None,
        min_free_reserve_bytes: int | None = None,
    ) -> None:
        if provider_id not in VALID_PROVIDERS:
            raise ValueError(f"Unsupported cloud sync provider: {provider_id!r}")
        self.provider_id = provider_id
        self.state_dir = ensure_private_dir(state_dir, mode=0o700)
        self.state_file = self.state_dir / "cloudsync-state.json"
        self.sandbox = DataPoolSandbox(
            pool_mount=pool_mount,
            owner_id=owner_id,
            require_ready=require_pool_ready,
            require_mount=require_pool_mount,
            mount_checker=mount_checker,
            free_space_reader=free_space_reader,
            min_free_reserve_bytes=min_free_reserve_bytes,
        )
        self.gateway: CloudProviderGateway = gateway or RealHttpCloudProviderGateway()
        self.wall_clock = wall_clock
        self._has_custom_artifact_remover = artifact_remover is not None
        self._artifact_remover = artifact_remover or (lambda p: p.unlink(missing_ok=True))
        self._checkpoint_saver_hook = checkpoint_saver_hook
        self._lock = threading.RLock()
        self._lifecycle_lock = threading.RLock()
        self._app_verify_seq = 0
        self._qr_poll_locks: dict[str, threading.Lock] = {}
        self._job_cond = threading.Condition(self._lock)
        self._active_io_handles: dict[str, int] = {}
        self._active_task_io_handles: dict[tuple[str, str], int] = {}
        self._worker_quiesce_timeout_sec = max(0.2, float(worker_quiesce_timeout_sec))
        self._progress_flush_meta: dict[str, tuple[int, float, int]] = {}
        self._pending_history: dict[tuple[str, str], collections.deque[dict[str, Any]]] = {}
        self._pending_history_counts: dict[tuple[str, str], int] = {}
        self._job_queue: list[tuple[int, str, str, int]] = []
        self._active_job: tuple[int, str, str, int] | None = None
        self._active_job_guard: TransferIoGuard | None = None
        self._active_job_guard_key: tuple[str, str] | None = None
        self._pausing_tasks: set[tuple[str, str]] = set()
        self._pausing_accounts: set[str] = set()
        self._confirmed_checkpoint_progress: dict[tuple[str, str], tuple[int, int, int]] = {}
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._scheduler_poll_sec = max(0.05, float(scheduler_poll_sec))
        self._worker_thread: threading.Thread | None = None
        self._scheduler_thread: threading.Thread | None = None
        self._state = self._load_and_sanitize_state()
        needs_persist = bool(self._state.pop("_needsSanitizePersist", False))
        pool_ready_init = self.sandbox.is_pool_ready()
        for acct_obj in (self._state.get("accounts") or {}).values():
            if isinstance(acct_obj, dict) and self._reclaim_deferred_partials_locked(
                acct_obj, pool_ready=pool_ready_init
            ):
                needs_persist = True
        if needs_persist:
            self._persist_locked()
        if start_workers:
            self.start_background_workers()

    def start_background_workers(self) -> None:
        with self._lock:
            self._stop_event.clear()
            if self._worker_thread is None or not self._worker_thread.is_alive():
                self._worker_thread = threading.Thread(
                    target=self._worker_loop,
                    name=f"{self.provider_id}-transfer-worker",
                    daemon=True,
                )
                self._worker_thread.start()
            if self._scheduler_thread is None or not self._scheduler_thread.is_alive():
                self._scheduler_thread = threading.Thread(
                    target=self._scheduler_loop,
                    name=f"{self.provider_id}-scheduler",
                    daemon=True,
                )
                self._scheduler_thread.start()

    def _flush_active_ledger_unlocked(
        self,
        *,
        account_id: str | None = None,
        task_id: str | None = None,
        allow_pausing: bool = False,
    ) -> bool:
        with self._lock:
            guard = self._active_job_guard
            key = self._active_job_guard_key
        if guard is None or key is None:
            return True
        if account_id is not None and key[0] != account_id:
            return True
        if task_id is not None and key[1] != task_id:
            return True
        try:
            ok = bool(guard.flush_active_ledger(allow_pausing=allow_pausing))
            return ok and not guard.has_pending_ledger_changes() and not guard.has_unflushed_ledger_failure()
        except Exception:
            return False

    def _resolve_confirmed_checkpoint_locked(
        self,
        account_id: str,
        task: dict[str, Any],
        prev_ckpt: dict[str, Any] | None,
    ) -> tuple[int, int]:
        task_id = str(task.get("id") or "")
        run_seq = int(task.get("runSeq", 0))
        conf = self._confirmed_checkpoint_progress.get((account_id, task_id))
        if conf is not None and conf[0] == run_seq:
            return conf[1], conf[2]
        if isinstance(prev_ckpt, dict):
            return int(prev_ckpt.get("offsetBytes", 0)), int(prev_ckpt.get("percent", 0))
        return 0, 0

    def _guard_unconfirmed_shutdown_checkpoint_locked(
        self,
        worker_epoch: int,
        account_id: str,
        task_id: str,
        run_seq: int,
        *,
        ledger_unflushed: bool,
    ) -> tuple[bool, bool]:
        cur_acct = self._state["accounts"].get(account_id)
        if not (
            isinstance(cur_acct, dict)
            and worker_epoch == int(self._state["sessionEpoch"])
            and self._state.get("activeAccountId") == account_id
            and not cur_acct.get("schedulerFrozen")
        ):
            return False, False
        cur_task = next((t for t in cur_acct.get("tasks", []) if t["id"] == task_id), None)
        if not (
            isinstance(cur_task, dict)
            and int(cur_task.get("runSeq", 0)) == run_seq
            and cur_task.get("status") in ("transferring", "confirming")
            and not cur_task.get("serverConfirmedCompleted")
        ):
            return False, False
        rolled_back = False
        if ledger_unflushed:
            ckpts = cur_acct.get("checkpoints")
            prev_ckpt = ckpts.get(task_id) if isinstance(ckpts, dict) else None
            cur_offset, cur_pct = self._resolve_confirmed_checkpoint_locked(
                account_id,
                cur_task,
                prev_ckpt if isinstance(prev_ckpt, dict) else None,
            )
            if (
                int(cur_task.get("checkpointOffsetBytes", 0)) != cur_offset
                or int(cur_task.get("percent", 0)) != cur_pct
            ):
                cur_task["checkpointOffsetBytes"] = cur_offset
                cur_task["percent"] = cur_pct
                rolled_back = True
        return True, rolled_back

    @contextlib.contextmanager
    def _pause_active_account_and_flush_under_lifecycle_lock(self) -> Iterator[bool]:
        pausing_acct: str | None = None
        with self._lock:
            cand_active = self._state.get("activeAccountId")
            if isinstance(cand_active, str) and cand_active in self._state["accounts"]:
                pausing_acct = cand_active
                self._pausing_accounts.add(pausing_acct)
        try:
            flush_ok = True
            if pausing_acct is not None:
                flush_ok = self._flush_active_ledger_unlocked(
                    account_id=pausing_acct,
                    allow_pausing=True,
                )
            yield flush_ok
        finally:
            if pausing_acct is not None:
                with self._lock:
                    self._pausing_accounts.discard(pausing_acct)

    def close(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        with self._lock:
            self._job_cond.notify_all()
        flush_ok = self._flush_active_ledger_unlocked(allow_pausing=True)
        cur = threading.current_thread()
        for th in (self._worker_thread, self._scheduler_thread):
            if th is not None and th.is_alive() and th is not cur:
                th.join(timeout=2.0)

        # One final best-effort attempt for provider-rotated credentials and
        # confirmed checkpoint persistence (or rollback) if a worker did not
        # exit within join timeout.
        # If a lifecycle operation is already committing the state, let it finish.
        if self._lifecycle_lock.acquire(blocking=False):
            try:
                with self._lock:
                    self._flush_all_task_history_locked()
                    has_pending_token = any(
                        acct.get("tokenPersistPending") for acct in self._state["accounts"].values()
                    )
                    rolled_back = False
                    persist_confirmed_progress = False
                    active_job = getattr(self, "_active_job", None)
                    if isinstance(active_job, tuple) and len(active_job) == 4:
                        worker_epoch, account_id, task_id, run_seq = active_job
                        active_guard = getattr(self, "_active_job_guard", None)
                        active_guard_key = getattr(self, "_active_job_guard_key", None)
                        ledger_unflushed = not flush_ok
                        if active_guard is not None and active_guard_key == (account_id, task_id):
                            ledger_unflushed = (
                                ledger_unflushed
                                or active_guard.has_unflushed_ledger_failure()
                                or active_guard.has_pending_ledger_changes()
                            )
                        matched, rolled_back = self._guard_unconfirmed_shutdown_checkpoint_locked(
                            worker_epoch,
                            account_id,
                            task_id,
                            run_seq,
                            ledger_unflushed=ledger_unflushed,
                        )
                        if matched and not ledger_unflushed:
                            persist_confirmed_progress = True
                    if has_pending_token or rolled_back or persist_confirmed_progress:
                        try:
                            self._persist_locked()
                        except (OSError, SecurityBoundaryError):
                            _cs_log(self.provider_id, logging.WARNING, "token_save_pending_at_shutdown")
            finally:
                self._lifecycle_lock.release()

    @staticmethod
    def _account_storage_slug(account_id: str) -> str:
        digest = hashlib.sha256(account_id.encode("utf-8")).hexdigest()[:24]
        prefix = re.sub(r"[^A-Za-z0-9_-]", "_", account_id)[:24]
        return f"{prefix}-{digest}"

    def _account_work_dir(self, account_id: str) -> Path:
        return ensure_private_dir(
            self.state_dir / "accounts" / self._account_storage_slug(account_id),
            mode=0o700,
        )

    def _load_and_sanitize_state(self) -> dict[str, Any]:
        default_state: dict[str, Any] = {
            "providerId": self.provider_id,
            "savedAppId": "",
            "activeAccountId": None,
            "sessionEpoch": 1,
            "pendingQr": None,
            "exceptionType": None,
            "accounts": {},
            "quarantinedRecords": [],
        }
        loaded = _read_bounded_private_json(
            self.state_file,
            default=None,
            max_bytes=MAX_BACKEND_STATE_JSON_BYTES,
        )
        if not isinstance(loaded, dict):
            return default_state

        merged = dict(default_state)
        merged["savedAppId"] = str(loaded.get("savedAppId") or "").strip()
        merged["sessionEpoch"] = max(1, int(loaded.get("sessionEpoch") or 1))
        merged["pendingQr"] = loaded.get("pendingQr") if isinstance(loaded.get("pendingQr"), dict) else None
        exc_type = loaded.get("exceptionType")
        merged["exceptionType"] = (
            exc_type if exc_type in ("app_id_invalid", "auth_expired", "network_unreachable") else None
        )

        # Quarantine any legacy/unattributed top-level tasks that lack a verified account namespace
        quarantined = list(loaded.get("quarantinedRecords") or [])
        legacy_tasks = loaded.get("tasks")
        if isinstance(legacy_tasks, list) and legacy_tasks:
            for item in legacy_tasks:
                quarantined.append({"quarantinedAt": int(self.wall_clock()), "record": item})
        merged["quarantinedRecords"] = quarantined

        raw_accounts = loaded.get("accounts")
        clean_accounts: dict[str, dict[str, Any]] = {}
        sanitized_inflight = False
        now_ts = int(self.wall_clock())
        if isinstance(raw_accounts, dict):
            for acct_id, acct_data in raw_accounts.items():
                if (
                    isinstance(acct_id, str)
                    and SAFE_ACCOUNT_ID_RE.fullmatch(acct_id)
                    and isinstance(acct_data, dict)
                    and acct_data.get("providerId") in (None, self.provider_id)
                ):
                    for t in acct_data.get("tasks") or []:
                        if not isinstance(t, dict):
                            continue
                        # Seamless migration for existing one-way tasks lacking new settings fields
                        if not isinstance(t.get("filters"), dict):
                            t["filters"] = _default_task_filters()
                        else:
                            try:
                                t["filters"] = _normalize_task_filters(t["filters"])
                            except SecurityBoundaryError:
                                t["filters"] = _default_task_filters()
                        if type(t.get("uploadLimitKbps")) is not int or t["uploadLimitKbps"] < 0:
                            t["uploadLimitKbps"] = 0
                        if type(t.get("downloadLimitKbps")) is not int or t["downloadLimitKbps"] < 0:
                            t["downloadLimitKbps"] = 0
                        t["conflictPolicy"] = _resolve_conflict_policy_for_direction(
                            t.get("conflictPolicy"),
                            t.get("direction"),
                        )
                        if t.get("status") in ("transferring", "confirming") and not t.get("serverConfirmedCompleted"):
                            t["status"] = "paused"
                            t["interruptedByRestart"] = True
                            t["lastRunText"] = "服务重启中断 · 已保存断点"
                            tid = str(t.get("id") or "")
                            if tid:
                                acct_data.setdefault("checkpoints", {})[tid] = {
                                    "offsetBytes": int(t.get("checkpointOffsetBytes", 0)),
                                    "percent": int(t.get("percent", 0)),
                                    "savedAt": now_ts,
                                }
                            sanitized_inflight = True
                    acct_data.pop("tokenPersistPending", None)
                    clean_accounts[acct_id] = acct_data
                else:
                    quarantined.append({"quarantinedAt": now_ts, "record": acct_data})
        merged["accounts"] = clean_accounts

        active_id = loaded.get("activeAccountId")
        merged["activeAccountId"] = active_id if isinstance(active_id, str) and active_id in clean_accounts else None
        if sanitized_inflight:
            merged["_needsSanitizePersist"] = True
        return merged

    def _persist_locked(self) -> None:
        accounts = self._state.get("accounts")
        cleared_pending: list[dict[str, Any]] = []
        if isinstance(accounts, dict):
            for acct in accounts.values():
                if isinstance(acct, dict) and acct.pop("tokenPersistPending", False):
                    cleared_pending.append(acct)
        try:
            _write_bounded_private_json(
                self.state_file,
                self._state,
                max_bytes=MAX_BACKEND_STATE_JSON_BYTES,
            )
        except Exception:
            for acct in cleared_pending:
                acct["tokenPersistPending"] = True
            raise

    def current_epoch(self) -> int:
        with self._lock:
            return int(self._state["sessionEpoch"])

    @staticmethod
    def _collect_completed_paths(acct: dict[str, Any]) -> list[dict[str, str]]:
        seen: set[tuple[str, str]] = set()
        result: list[dict[str, str]] = []

        def _add(side: str, path_val: str) -> None:
            key = (side, path_val)
            if path_val and key not in seen:
                seen.add(key)
                result.append({"side": side, "path": path_val})

        for item in acct.get("completedPaths") or []:
            if isinstance(item, dict) and item.get("side") in ("NAS", "CLOUD") and isinstance(item.get("path"), str):
                _add(str(item["side"]), item["path"])
        for task in acct.get("tasks") or []:
            if isinstance(task, dict) and (task.get("serverConfirmedCompleted") or task.get("hasCompletedHistory")):
                if isinstance(task.get("nasPath"), str):
                    _add("NAS", task["nasPath"])
                if isinstance(task.get("cloudPath"), str):
                    _add("CLOUD", task["cloudPath"])
        return result

    @staticmethod
    def _public_task_view(task: dict[str, Any]) -> dict[str, Any]:
        raw_filters = task.get("filters")
        if isinstance(raw_filters, dict):
            pub_filters = {
                "excludeGlobs": list(raw_filters.get("excludeGlobs") or []),
                "excludeExtensions": list(raw_filters.get("excludeExtensions") or []),
                "maxFileSizeBytes": int(raw_filters.get("maxFileSizeBytes") or 0),
            }
        else:
            pub_filters = _default_task_filters()
        conflict_policy = _resolve_conflict_policy_for_direction(
            task.get("conflictPolicy"),
            task.get("direction"),
        )
        return {
            "id": task["id"],
            "accountId": task["accountId"],
            "name": task["name"],
            "direction": task["direction"],
            "nasPath": task["nasPath"],
            "cloudPath": task["cloudPath"],
            "schedule": task["schedule"],
            "percent": int(task.get("percent", 0)),
            "serverConfirmedCompleted": bool(task.get("serverConfirmedCompleted", False)),
            "status": task.get("status", "paused"),
            "lastRunText": task.get("lastRunText", "等待调度"),
            "checkpointOffsetBytes": int(task.get("checkpointOffsetBytes", 0)),
            "filters": pub_filters,
            "uploadLimitKbps": max(0, int(task.get("uploadLimitKbps") or 0)),
            "downloadLimitKbps": max(0, int(task.get("downloadLimitKbps") or 0)),
            "conflictPolicy": conflict_policy,
        }

    def _public_account_view(self, acct: dict[str, Any]) -> dict[str, Any]:
        # Strictly strip OAuth accessToken / refreshToken before returning to untrusted frontend!
        return {
            "accountId": acct["accountId"],
            "accountName": acct["accountName"],
            "quotaUsedText": acct.get("quotaUsedText", "0 B"),
            "quotaTotalText": acct.get("quotaTotalText", "--"),
            "completedPaths": self._collect_completed_paths(acct),
        }

    def update_readiness(self) -> tuple[bool, str]:
        with self._lock:
            if self._active_job is not None or bool(self._active_io_handles):
                return True, "正在执行网盘同步任务"
        return False, ""

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            saved_app_id = str(self._state.get("savedAppId") or "")
            active_id = self._state.get("activeAccountId")
            session_epoch = int(self._state.get("sessionEpoch") or 1)
            exc_type = self._state.get("exceptionType")
            pending_qr = self._state.get("pendingQr")
            now = int(self.wall_clock())

            active_acct_view: dict[str, Any] | None = None
            active_tasks_view: list[dict[str, Any]] = []
            cleanup_incomplete = False
            token_persist_pending = False
            if isinstance(active_id, str) and active_id in self._state["accounts"]:
                acct = self._state["accounts"][active_id]
                active_acct_view = self._public_account_view(acct)
                active_tasks_view = [self._public_task_view(t) for t in acct.get("tasks", [])]
                cleanup_incomplete = bool(acct.get("cleanupPendingArtifacts"))
                token_persist_pending = bool(acct.get("tokenPersistPending"))

            if exc_type == "auth_expired" and isinstance(pending_qr, dict) and pending_qr.get("appId") == saved_app_id:
                # The existing account remains attached until reauthorization
                # completes, but the scheduler must still see auth_expired.
                phase = "qr_connecting"
            elif exc_type:
                phase = "exception"
            elif active_acct_view is not None:
                phase = "connected"
            elif saved_app_id:
                phase = "qr_connecting"
            else:
                phase = "unconfigured"

            qr_expired = False
            qr_token = ""
            qr_url = ""
            if isinstance(pending_qr, dict) and pending_qr.get("appId") == saved_app_id:
                qr_token = str(pending_qr.get("qrCodeToken") or "")
                qr_url = str(pending_qr.get("qrUrl") or "")
                if self.provider_id == "aliyundrivesync" and qr_token and qr_url and not qr_url.startswith("data:image/"):
                    # Aliyun's qrCodeUrl serves an image. A locally rendered QR must encode the authorization page.
                    qr_url = "https://www.aliyundrive.com/o/oauth/authorize?" + urllib.parse.urlencode({"sid": qr_token})
                exp_at = int(pending_qr.get("expiresAt") or 0)
                qr_expired = bool(exp_at and exp_at < now)

            return {
                "ok": True,
                "providerId": self.provider_id,
                "poolReady": self.sandbox.is_pool_ready(),
                "phase": phase,
                "savedAppId": saved_app_id,
                "sessionEpoch": session_epoch,
                "qrCodeToken": qr_token,
                "qrUrl": qr_url,
                "qrExpired": qr_expired,
                "activeAccount": active_acct_view,
                "tasks": active_tasks_view,
                "exceptionType": exc_type,
                "reconciliationStatus": (
                    "confirmed_connected" if active_acct_view is not None else "confirmed_logged_out"
                ),
                "cleanupIncomplete": cleanup_incomplete,
                "tokenPersistPending": token_persist_pending,
            }

    def _fence_and_quiesce_account_locked(self, account_id: str) -> None:
        acct = self._state["accounts"].get(account_id)
        if isinstance(acct, dict):
            acct["schedulerFrozen"] = True
            for task in acct.get("tasks") or []:
                task["runSeq"] = int(task.get("runSeq", 0)) + 1
        self._state["sessionEpoch"] = int(self._state["sessionEpoch"]) + 1
        self._job_queue = [j for j in self._job_queue if j[1] != account_id]
        if not self._wait_for_account_io_quiescence_locked(account_id):
            raise RuntimeError("account io did not quiesce")

    def _transfer_pending_cleanup_to_deferred_locked(self, account_id: str, acct: dict[str, Any]) -> None:
        pending = list(acct.get("cleanupPendingArtifacts") or [])
        if not pending:
            acct["cleanupPendingArtifacts"] = []
            return
        acct_dir = self.state_dir / "accounts" / self._account_storage_slug(account_id)
        protected = {str(acct_dir), str(acct_dir / "checkpoints.json")}
        deferred = list(acct.get("deferredPartialCleanup") or [])
        moved_set: set[str] = set()
        for raw_item in pending:
            if not isinstance(raw_item, str) or not raw_item or raw_item in protected:
                continue
            moved_set.add(raw_item)
            if raw_item not in deferred:
                deferred.append(raw_item)
        if moved_set:
            for task in acct.get("tasks") or []:
                if isinstance(task, dict) and isinstance(task.get("partialArtifacts"), list):
                    task["partialArtifacts"] = [p for p in task["partialArtifacts"] if p not in moved_set]
        acct["deferredPartialCleanup"] = deferred
        acct["cleanupPendingArtifacts"] = []

    def _pause_and_checkpoint_account_locked(
        self,
        account_id: str,
        *,
        bump_run_seq: bool = True,
        ledger_flush_confirmed: bool = True,
    ) -> None:
        acct = self._state["accounts"].get(account_id)
        if not isinstance(acct, dict):
            return
        if self._checkpoint_saver_hook is not None:
            self._checkpoint_saver_hook(account_id)

        acct["schedulerFrozen"] = True
        checkpoints: dict[str, Any] = dict(acct.get("checkpoints") or {})
        for task in acct.get("tasks") or []:
            if task.get("serverConfirmedCompleted"):
                if bump_run_seq:
                    task["runSeq"] = int(task.get("runSeq", 0)) + 1
                continue
            status = task.get("status")
            was_auto_resumable = status in ("queued", "transferring", "confirming") or bool(
                task.get("retryOnSchedule") or task.get("interruptedByRestart")
            )
            if status in ("queued", "transferring", "confirming"):
                if status == "queued" and int(task.get("checkpointOffsetBytes", 0)) == 0:
                    task["wasQueuedBeforeLogout"] = True
                if ledger_flush_confirmed:
                    save_offset = int(task.get("checkpointOffsetBytes", 0))
                    save_pct = int(task.get("percent", 0))
                    task["lastRunText"] = "已暂停并保存断点 · 重新登录可继续"
                else:
                    prev_ckpt = checkpoints.get(task["id"])
                    save_offset, save_pct = self._resolve_confirmed_checkpoint_locked(
                        account_id, task, prev_ckpt if isinstance(prev_ckpt, dict) else None
                    )
                    task["checkpointOffsetBytes"] = save_offset
                    task["percent"] = save_pct
                    task["lastRunText"] = "已暂停 · 账本落盘未确认，断点已回退至上次已保存进度"
                task["status"] = "paused"
                checkpoints[task["id"]] = {
                    "offsetBytes": save_offset,
                    "percent": save_pct,
                    "savedAt": int(self.wall_clock()),
                }
            if bump_run_seq:
                task["runSeq"] = int(task.get("runSeq", 0)) + 1
            if was_auto_resumable and str(task.get("schedule") or "manual") in SCHEDULE_INTERVAL_SECONDS:
                task["scheduleSuspendedOnLogout"] = True
            else:
                task.pop("scheduleSuspendedOnLogout", None)
        acct["checkpoints"] = checkpoints
        ckpt_file = self._account_work_dir(account_id) / "checkpoints.json"
        _write_bounded_private_json(
            ckpt_file,
            checkpoints,
            max_bytes=MAX_BACKEND_STATE_JSON_BYTES,
        )

    def verify_and_save_app_id(self, candidate_app_id: str) -> dict[str, Any]:
        trimmed = (candidate_app_id or "").strip()
        if not APP_ID_FORMAT_RE.fullmatch(trimmed):
            raise SecurityBoundaryError(
                "invalid_app_id",
                "此 App ID 不可用，请核对后重新输入",
                int(HTTPStatus.BAD_REQUEST),
            )

        with self._lock:
            self._app_verify_seq += 1
            attempt, epoch = self._app_verify_seq, self._state["sessionEpoch"]
        # Step 1: Verify candidate App ID IN MEMORY against provider OAuth device flow first!
        try:
            qr_meta = self.gateway.verify_and_start_device_auth(self.provider_id, trimmed)
        except CloudProviderError as exc:
            status_code = (
                int(HTTPStatus.BAD_REQUEST)
                if exc.reason == "invalid_app_id"
                else int(HTTPStatus.SERVICE_UNAVAILABLE)
            )
            raise SecurityBoundaryError(exc.reason, exc.message, status_code) from exc

        # Step 2: Candidate App ID confirmed valid! If replacing an active session, pause & save checkpoints first.
        with (
            self._lifecycle_lock,
            self._pause_active_account_and_flush_under_lifecycle_lock() as flush_ok,
            self._lock,
        ):
            if attempt != self._app_verify_seq or epoch != self._state["sessionEpoch"]:
                raise SecurityBoundaryError("stale_request", "验证期间会话或 App ID 选择已变化，请刷新", 409)
            old_app_id = str(self._state.get("savedAppId") or "")
            active_id = self._state.get("activeAccountId")
            snapshot_before = copy.deepcopy(self._state)
            prev_queue = list(self._job_queue)
            try:
                if isinstance(active_id, str) and active_id in self._state["accounts"]:
                    self._fence_and_quiesce_account_locked(active_id)
                    self._pause_and_checkpoint_account_locked(
                        active_id,
                        bump_run_seq=False,
                        ledger_flush_confirmed=flush_ok,
                    )
                    # Invalidate old app tokens — never carry old app user tokens into new App ID
                    active_acct = self._state["accounts"][active_id]
                    active_acct["accessToken"] = ""
                    active_acct["refreshToken"] = ""
                    active_acct["authorizedAppId"] = old_app_id
                    self._transfer_pending_cleanup_to_deferred_locked(active_id, active_acct)
                else:
                    self._state["sessionEpoch"] = int(self._state["sessionEpoch"]) + 1
                self._state["activeAccountId"] = None
                self._state["savedAppId"] = trimmed
                self._state["exceptionType"] = None
                now = int(self.wall_clock())
                self._state["pendingQr"] = {
                    "appId": trimmed,
                    "qrCodeToken": str(qr_meta["qrCodeToken"]),
                    "qrUrl": str(qr_meta.get("qrUrl") or ""),
                    "qrTime": str(qr_meta.get("qrTime") or ""),
                    "qrSign": str(qr_meta.get("qrSign") or ""),
                    "codeVerifier": str(qr_meta.get("codeVerifier") or ""),
                    "issuedAt": now,
                    "expiresAt": now + max(30, int(qr_meta.get("expiresInSec") or 300)),
                }
                self._persist_locked()
            except Exception as exc:
                self._state = snapshot_before
                self._job_queue = prev_queue
                self._reconcile_restored_jobs_locked()
                raise SecurityBoundaryError(
                    "pause_failed",
                    "暂停当前传输任务或保存断点失败，已保留原 App ID 与账号会话",
                    int(HTTPStatus.CONFLICT),
                ) from exc
            old_pending = snapshot_before.get("pendingQr")
            old_qr_token = str(old_pending.get("qrCodeToken") or "") if isinstance(old_pending, dict) else ""
            result_status = self.get_status()
        if old_qr_token and old_qr_token != str(qr_meta["qrCodeToken"]):
            self._evict_gateway_qr_meta(old_qr_token)
        return result_status

    def start_qr_session(self) -> dict[str, Any]:
        with self._lock:
            expected_epoch = int(self._state["sessionEpoch"])
            saved_app_id = str(self._state.get("savedAppId") or "").strip()
        if not saved_app_id:
            raise SecurityBoundaryError(
                "APP_ID_UNCONFIGURED",
                "尚未配置有效 App ID，请先完成验证",
                int(HTTPStatus.BAD_REQUEST),
            )
        try:
            qr_meta = self.gateway.verify_and_start_device_auth(self.provider_id, saved_app_id)
        except CloudProviderError as exc:
            with self._lifecycle_lock, self._lock:
                if (
                    int(self._state["sessionEpoch"]) == expected_epoch
                    and str(self._state.get("savedAppId") or "").strip() == saved_app_id
                ):
                    prev_exc = self._state.get("exceptionType")
                    self._state["exceptionType"] = (
                        "app_id_invalid" if exc.reason == "invalid_app_id" else "network_unreachable"
                    )
                    try:
                        self._persist_locked()
                    except (OSError, SecurityBoundaryError):
                        self._state["exceptionType"] = prev_exc
            status_code = (
                int(HTTPStatus.BAD_REQUEST)
                if exc.reason == "invalid_app_id"
                else int(HTTPStatus.SERVICE_UNAVAILABLE)
            )
            raise SecurityBoundaryError(exc.reason, exc.message, status_code) from exc

        stale_new_qr_token = ""
        old_qr_token = ""
        with self._lifecycle_lock, self._lock:
            if (
                int(self._state["sessionEpoch"]) != expected_epoch
                or str(self._state.get("savedAppId") or "").strip() != saved_app_id
            ):
                stale_new_qr_token = str(qr_meta.get("qrCodeToken") or "")
                result_status = self.get_status()
            else:
                now = int(self.wall_clock())
                prev_exc = self._state.get("exceptionType")
                prev_pending = copy.deepcopy(self._state.get("pendingQr"))
                self._state["exceptionType"] = prev_exc if prev_exc == "auth_expired" else None
                self._state["pendingQr"] = {
                    "appId": saved_app_id,
                    "qrCodeToken": str(qr_meta["qrCodeToken"]),
                    "qrUrl": str(qr_meta.get("qrUrl") or ""),
                    "qrTime": str(qr_meta.get("qrTime") or ""),
                    "qrSign": str(qr_meta.get("qrSign") or ""),
                    "codeVerifier": str(qr_meta.get("codeVerifier") or ""),
                    "issuedAt": now,
                    "expiresAt": now + max(30, int(qr_meta.get("expiresInSec") or 300)),
                }
                try:
                    self._persist_locked()
                except Exception:
                    self._state["exceptionType"] = prev_exc
                    self._state["pendingQr"] = prev_pending
                    raise
                old_qr_token = str(prev_pending.get("qrCodeToken") or "") if isinstance(prev_pending, dict) else ""
                result_status = self.get_status()
        if stale_new_qr_token:
            self._evict_gateway_qr_meta(stale_new_qr_token)
        elif old_qr_token and old_qr_token != str(qr_meta["qrCodeToken"]):
            self._evict_gateway_qr_meta(old_qr_token)
        return result_status

    def _evict_gateway_qr_meta(self, qr_token: str | None) -> None:
        if not qr_token:
            return
        evict_fn = getattr(self.gateway, "evict_qr_session_meta", None)
        if callable(evict_fn):
            evict_fn(qr_token)

    def _sanitize_expired_pending_qr_locked(self, pending: dict[str, Any]) -> None:
        if pending.get("codeVerifier") or pending.get("qrSign"):
            prev_verifier = pending.get("codeVerifier")
            prev_sign = pending.get("qrSign")
            pending["codeVerifier"] = ""
            pending["qrSign"] = ""
            try:
                self._persist_locked()
            except (OSError, SecurityBoundaryError):
                pending["codeVerifier"] = prev_verifier
                pending["qrSign"] = prev_sign

    def _is_qr_poll_still_current_locked(
        self,
        expected_epoch: int,
        expected_app_id: str,
        expected_qr_token: str,
    ) -> bool:
        cur_pending = self._state.get("pendingQr")
        return (
            int(self._state["sessionEpoch"]) == expected_epoch
            and str(self._state.get("savedAppId") or "").strip() == expected_app_id
            and isinstance(cur_pending, dict)
            and str(cur_pending.get("appId") or "") == expected_app_id
            and str(cur_pending.get("qrCodeToken") or "") == expected_qr_token
        )

    def _get_qr_poll_lock(self, qr_token: str) -> threading.Lock:
        with self._lock:
            lock = self._qr_poll_locks.get(qr_token)
            if lock is None:
                if len(self._qr_poll_locks) >= 64:
                    for stale_k, stale_lock in list(self._qr_poll_locks.items()):
                        if not stale_lock.locked():
                            self._qr_poll_locks.pop(stale_k, None)
                            break
                lock = threading.Lock()
                self._qr_poll_locks[qr_token] = lock
            return lock

    def poll_qr_session(self) -> dict[str, Any]:
        expired_early: tuple[dict[str, Any], str] | None = None
        with self._lifecycle_lock, self._lock:
            expected_epoch = int(self._state["sessionEpoch"])
            saved_app_id = str(self._state.get("savedAppId") or "").strip()
            pending = self._state.get("pendingQr")
            now = int(self.wall_clock())
            if not saved_app_id or not isinstance(pending, dict) or pending.get("appId") != saved_app_id:
                raise SecurityBoundaryError(
                    "NO_PENDING_QR_SESSION",
                    "当前没有进行中的扫码授权会话",
                    int(HTTPStatus.BAD_REQUEST),
                )
            if int(pending.get("expiresAt") or 0) < now:
                self._sanitize_expired_pending_qr_locked(pending)
                expired_early = (
                    {**self.get_status(), "pollStatus": "expired", "qrExpired": True},
                    str(pending.get("qrCodeToken") or ""),
                )
            else:
                qr_token = str(pending["qrCodeToken"])
        if expired_early is not None:
            status_payload, expired_qr_token = expired_early
            self._evict_gateway_qr_meta(expired_qr_token)
            return status_payload

        with self._get_qr_poll_lock(qr_token):
            expired_in_lock: dict[str, Any] | None = None
            with self._lifecycle_lock, self._lock:
                if not self._is_qr_poll_still_current_locked(expected_epoch, saved_app_id, qr_token):
                    return {**self.get_status(), "pollStatus": "stale"}
                pending_cur = self._state.get("pendingQr")
                assert isinstance(pending_cur, dict)
                now_cur = int(self.wall_clock())
                if int(pending_cur.get("expiresAt") or 0) < now_cur:
                    self._sanitize_expired_pending_qr_locked(pending_cur)
                    expired_in_lock = {**self.get_status(), "pollStatus": "expired", "qrExpired": True}
                else:
                    pending_snapshot = dict(pending_cur)
            if expired_in_lock is not None:
                self._evict_gateway_qr_meta(qr_token)
                return expired_in_lock

            seed_fn = getattr(self.gateway, "seed_qr_session_meta", None)
            if callable(seed_fn):
                seed_fn(qr_token, pending_snapshot)
            try:
                poll_res = self.gateway.poll_device_auth(self.provider_id, saved_app_id, qr_token)
            except CloudProviderError as exc:
                with self._lifecycle_lock, self._lock:
                    if not self._is_qr_poll_still_current_locked(expected_epoch, saved_app_id, qr_token):
                        return {**self.get_status(), "pollStatus": "stale"}
                    if exc.reason == "invalid_app_id":
                        prev_exc = self._state.get("exceptionType")
                        self._state["exceptionType"] = "app_id_invalid"
                        try:
                            self._persist_locked()
                        except (OSError, SecurityBoundaryError):
                            self._state["exceptionType"] = prev_exc
                raise SecurityBoundaryError(
                    exc.reason,
                    exc.message,
                    int(HTTPStatus.SERVICE_UNAVAILABLE),
                ) from exc

            status_str = str(poll_res.get("status") or "pending")
            if status_str == "expired":
                with self._lifecycle_lock, self._lock:
                    if not self._is_qr_poll_still_current_locked(expected_epoch, saved_app_id, qr_token):
                        return {**self.get_status(), "pollStatus": "stale"}
                    if isinstance(self._state.get("pendingQr"), dict):
                        prev_pending = copy.deepcopy(self._state["pendingQr"])
                        self._state["pendingQr"]["expiresAt"] = int(self.wall_clock()) - 1
                        self._state["pendingQr"]["codeVerifier"] = ""
                        self._state["pendingQr"]["qrSign"] = ""
                        try:
                            self._persist_locked()
                        except Exception:
                            self._state["pendingQr"] = prev_pending
                            raise
                    expired_result = {**self.get_status(), "pollStatus": "expired", "qrExpired": True}
                self._evict_gateway_qr_meta(qr_token)
                return expired_result
            if status_str != "authorized":
                with self._lifecycle_lock, self._lock:
                    if not self._is_qr_poll_still_current_locked(expected_epoch, saved_app_id, qr_token):
                        return {**self.get_status(), "pollStatus": "stale"}
                    return {**self.get_status(), "pollStatus": "pending"}

            acct_id = str(poll_res.get("accountId") or "").strip()
            if not SAFE_ACCOUNT_ID_RE.fullmatch(acct_id):
                raise SecurityBoundaryError(
                    "INVALID_PROVIDER_ACCOUNT_ID",
                    "云盘平台返回的稳定账号标识无效",
                    int(HTTPStatus.BAD_GATEWAY),
                )

            with (
                self._lifecycle_lock,
                self._pause_active_account_and_flush_under_lifecycle_lock() as flush_ok,
                self._lock,
            ):
                if not self._is_qr_poll_still_current_locked(expected_epoch, saved_app_id, qr_token):
                    return {**self.get_status(), "pollStatus": "stale"}
                state_snapshot = copy.deepcopy(self._state)
                prev_queue = list(self._job_queue)
                old_active_id = self._state.get("activeAccountId")
                epoch_advanced = False
                if isinstance(old_active_id, str) and old_active_id in self._state["accounts"]:
                    try:
                        self._fence_and_quiesce_account_locked(old_active_id)
                        epoch_advanced = True
                        self._pause_and_checkpoint_account_locked(
                            old_active_id,
                            bump_run_seq=False,
                            ledger_flush_confirmed=flush_ok,
                        )
                        if old_active_id != acct_id:
                            old_acct = self._state["accounts"][old_active_id]
                            old_acct["accessToken"] = ""
                            old_acct["refreshToken"] = ""
                            self._transfer_pending_cleanup_to_deferred_locked(old_active_id, old_acct)
                    except Exception as exc:
                        self._state = state_snapshot
                        self._job_queue = prev_queue
                        self._reconcile_restored_jobs_locked()
                        raise SecurityBoundaryError(
                            "pause_failed",
                            "暂停当前传输任务或保存断点失败，无法完成账号切换或重授权",
                            int(HTTPStatus.CONFLICT),
                        ) from exc

                existing = self._state["accounts"].get(acct_id)
                if isinstance(existing, dict):
                    existing["accountName"] = str(poll_res.get("accountName") or existing.get("accountName") or acct_id)
                    existing["quotaUsedText"] = str(poll_res.get("quotaUsedText") or existing.get("quotaUsedText") or "0 B")
                    existing["quotaTotalText"] = str(poll_res.get("quotaTotalText") or existing.get("quotaTotalText") or "--")
                    existing["accessToken"] = str(poll_res.get("accessToken") or "")
                    existing["refreshToken"] = str(poll_res.get("refreshToken") or "")
                    existing["authorizedAppId"] = saved_app_id
                    existing["schedulerFrozen"] = False
                    self._transfer_pending_cleanup_to_deferred_locked(acct_id, existing)
                    self._reclaim_deferred_partials_locked(existing, pool_ready=self.sandbox.is_pool_ready())
                    existing.pop("tokenPersistPending", None)
                    for t in existing.get("tasks") or []:
                        suspended_sched = bool(t.pop("scheduleSuspendedOnLogout", False))
                        if (
                            t.pop("wasQueuedBeforeLogout", False)
                            and t.get("status") == "paused"
                            and int(t.get("checkpointOffsetBytes", 0)) == 0
                        ):
                            t["status"] = "queued"
                            t["lastRunText"] = "已恢复周期调度"
                        elif (
                            suspended_sched
                            and t.get("status") == "paused"
                            and str(t.get("schedule") or "manual") in SCHEDULE_INTERVAL_SECONDS
                        ):
                            t["retryOnSchedule"] = True
                            t["lastRunText"] = "账号已恢复连接 · 等待周期自动续传"
                else:
                    self._state["accounts"][acct_id] = {
                        "providerId": self.provider_id,
                        "accountId": acct_id,
                        "accountName": str(poll_res.get("accountName") or acct_id),
                        "quotaUsedText": str(poll_res.get("quotaUsedText") or "0 B"),
                        "quotaTotalText": str(poll_res.get("quotaTotalText") or "--"),
                        "accessToken": str(poll_res.get("accessToken") or ""),
                        "refreshToken": str(poll_res.get("refreshToken") or ""),
                        "authorizedAppId": saved_app_id,
                        "schedulerFrozen": False,
                        "completedPaths": [],
                        "tasks": [],
                        "checkpoints": {},
                        "directoryCache": {},
                        "incrementalManifest": {},
                        "logs": [],
                        "cleanupPendingArtifacts": [],
                        "deferredPartialCleanup": [],
                    }

                if not epoch_advanced:
                    self._state["sessionEpoch"] = int(self._state["sessionEpoch"]) + 1
                self._state["activeAccountId"] = acct_id
                self._state["pendingQr"] = None
                self._state["exceptionType"] = None
                acct_work_path = self.state_dir / "accounts" / self._account_storage_slug(acct_id)
                acct_work_existed = acct_work_path.exists() or acct_work_path.is_symlink()
                try:
                    if not isinstance(existing, dict):
                        self._account_work_dir(acct_id)
                    self._persist_locked()
                except Exception:
                    self._state = state_snapshot
                    self._job_queue = prev_queue
                    self._reconcile_restored_jobs_locked()
                    if (
                        not isinstance(existing, dict)
                        and not acct_work_existed
                        and acct_work_path.is_dir()
                        and not acct_work_path.is_symlink()
                    ):
                        try:
                            acct_work_path.rmdir()
                        except OSError:
                            pass
                    raise
                auth_result = {**self.get_status(), "pollStatus": "authorized"}
            self._evict_gateway_qr_meta(qr_token)
            _cs_log(
                self.provider_id,
                logging.INFO,
                "cloudsync_account_bound",
                account_id=acct_id,
                persist=True,
            )
            return auth_result

    def _try_refresh_account_token(
        self,
        *,
        expected_epoch: int,
        account_id: str,
        app_id: str,
        failed_access_token: str,
    ) -> str | None:
        refresh_fn = getattr(self.gateway, "refresh_access_token", None)
        if not callable(refresh_fn):
            return None
        # A provider may rotate a single-use token. Finish that transaction
        # before switching/logging out, so a failed switch cannot restore an
        # already-consumed token. No transfer handle is held by either caller.
        with self._lifecycle_lock:
            with self._lock:
                if (
                    int(self._state["sessionEpoch"]) != expected_epoch
                    or self._state.get("activeAccountId") != account_id
                    or str(self._state.get("savedAppId") or "") != app_id
                ):
                    return None
                acct = self._state["accounts"].get(account_id)
                if not isinstance(acct, dict) or acct.get("schedulerFrozen") or acct.get("cleanupPendingArtifacts"):
                    return None
                cur_access = str(acct.get("accessToken") or "").strip()
                if cur_access and cur_access != failed_access_token:
                    if acct.get("tokenPersistPending"):
                        try:
                            self._persist_locked()
                        except (OSError, SecurityBoundaryError) as persist_exc:
                            raise SecurityBoundaryError(
                                "TOKEN_PERSIST_FAILED",
                                "云端令牌已刷新，但本地持久化保存失败，请检查存储空间后重试。",
                                int(HTTPStatus.SERVICE_UNAVAILABLE),
                            ) from persist_exc
                    return cur_access
                refresh_tok = str(acct.get("refreshToken") or "").strip()
                if not refresh_tok:
                    return None

            try:
                refreshed = refresh_fn(self.provider_id, app_id, refresh_tok)
            except CloudProviderError as refresh_exc:
                if refresh_exc.reason != "auth_expired":
                    raise
                return None
            if not isinstance(refreshed, dict):
                return None
            new_access = str(refreshed.get("accessToken") or "").strip()
            new_refresh = str(refreshed.get("refreshToken") or refresh_tok).strip()
            if not new_access:
                return None

            with self._lock:
                if (
                    int(self._state["sessionEpoch"]) != expected_epoch
                    or self._state.get("activeAccountId") != account_id
                    or str(self._state.get("savedAppId") or "") != app_id
                ):
                    return None
                acct = self._state["accounts"].get(account_id)
                if not isinstance(acct, dict) or acct.get("schedulerFrozen") or acct.get("cleanupPendingArtifacts"):
                    return None
                latest_access = str(acct.get("accessToken") or "").strip()
                latest_refresh = str(acct.get("refreshToken") or "").strip()
                if latest_access != cur_access or latest_refresh != refresh_tok:
                    if latest_access and latest_access != failed_access_token:
                        if acct.get("tokenPersistPending"):
                            try:
                                self._persist_locked()
                            except (OSError, SecurityBoundaryError) as persist_exc:
                                raise SecurityBoundaryError(
                                    "TOKEN_PERSIST_FAILED",
                                    "云端令牌已刷新，但本地持久化保存失败，请检查存储空间后重试。",
                                    int(HTTPStatus.SERVICE_UNAVAILABLE),
                                ) from persist_exc
                        return latest_access
                    return None
                # Retain provider-rotated tokens in memory even if disk write fails;
                # reverting would lose a single-use refresh token already consumed on the cloud.
                acct["accessToken"] = new_access
                acct["refreshToken"] = new_refresh
                acct["tokenPersistPending"] = True
                self._state["exceptionType"] = None
                try:
                    self._persist_locked()
                except (OSError, SecurityBoundaryError) as persist_exc:
                    acct["tokenPersistPending"] = True
                    raise SecurityBoundaryError(
                        "TOKEN_PERSIST_FAILED",
                        "云端令牌已刷新，但本地持久化保存失败，请检查存储空间后重试检查连接以完成落盘。",
                        int(HTTPStatus.SERVICE_UNAVAILABLE),
                    ) from persist_exc
                return new_access

    def check_connection_health(self) -> dict[str, Any]:
        with self._lock:
            expected_epoch = int(self._state["sessionEpoch"])
            saved_app_id = str(self._state.get("savedAppId") or "")
            active_id = self._state.get("activeAccountId")
            if not active_id or active_id not in self._state["accounts"]:
                return self.get_status()
            acct = self._state["accounts"][active_id]
            if not isinstance(acct, dict) or acct.get("schedulerFrozen") or acct.get("cleanupPendingArtifacts"):
                return self.get_status()
            access_tok = str(acct.get("accessToken") or "")

        used_access_tok = access_tok
        try:
            try:
                self.gateway.probe_account_health(self.provider_id, saved_app_id, access_tok)
            except CloudProviderError as probe_exc:
                if probe_exc.reason != "auth_expired":
                    raise
                renewed_tok = self._try_refresh_account_token(
                    expected_epoch=expected_epoch,
                    account_id=active_id,
                    app_id=saved_app_id,
                    failed_access_token=access_tok,
                )
                if not renewed_tok:
                    raise
                used_access_tok = renewed_tok
                self.gateway.probe_account_health(self.provider_id, saved_app_id, renewed_tok)

            with self._lifecycle_lock, self._lock:
                cur_acct = self._state["accounts"].get(active_id)
                if (
                    int(self._state["sessionEpoch"]) == expected_epoch
                    and self._state.get("activeAccountId") == active_id
                    and str(self._state.get("savedAppId") or "") == saved_app_id
                    and isinstance(cur_acct, dict)
                    and not cur_acct.get("schedulerFrozen")
                    and not cur_acct.get("cleanupPendingArtifacts")
                ):
                    prev_exc = self._state.get("exceptionType")
                    self._state["exceptionType"] = None
                    try:
                        self._persist_locked()
                    except Exception as persist_exc:
                        self._state["exceptionType"] = prev_exc
                        cur_acct_health = self._state["accounts"].get(active_id)
                        if isinstance(cur_acct_health, dict) and cur_acct_health.get("tokenPersistPending"):
                            raise SecurityBoundaryError(
                                "TOKEN_PERSIST_FAILED",
                                "云端令牌已刷新，但本地持久化保存失败，请检查存储空间后重试。",
                                int(HTTPStatus.SERVICE_UNAVAILABLE),
                            ) from persist_exc
                        raise
                return self.get_status()
        except CloudProviderError as exc:
            mapped = {
                "invalid_app_id": "app_id_invalid",
                "auth_expired": "auth_expired",
            }.get(exc.reason, "network_unreachable")
            with self._lifecycle_lock, self._lock:
                cur_acct = self._state["accounts"].get(active_id)
                if (
                    int(self._state["sessionEpoch"]) == expected_epoch
                    and self._state.get("activeAccountId") == active_id
                    and str(self._state.get("savedAppId") or "") == saved_app_id
                    and isinstance(cur_acct, dict)
                    and not cur_acct.get("schedulerFrozen")
                    and not cur_acct.get("cleanupPendingArtifacts")
                ):
                    cur_live_tok = str(cur_acct.get("accessToken") or "").strip()
                    if mapped != "auth_expired" or not cur_live_tok or cur_live_tok == used_access_tok:
                        prev_exc = self._state.get("exceptionType")
                        self._state["exceptionType"] = mapped
                        try:
                            self._persist_locked()
                        except (OSError, SecurityBoundaryError):
                            self._state["exceptionType"] = prev_exc
                return self.get_status()

    @staticmethod
    def _validate_expected_identity_args(
        expected_account_id: str | None,
        expected_session_epoch: int | None,
        *,
        require: bool = False,
    ) -> tuple[str | None, int | None]:
        cleaned_acct: str | None = None
        if expected_account_id is None:
            if require:
                raise SecurityBoundaryError(
                    "MISSING_EXPECTED_ACCOUNT",
                    "请求必须携带目标云盘账号标识 expectedAccountId",
                    int(HTTPStatus.BAD_REQUEST),
                )
        else:
            if not isinstance(expected_account_id, str):
                raise SecurityBoundaryError(
                    "INVALID_FIELD_TYPE",
                    "字段 expectedAccountId 必须为字符串",
                    int(HTTPStatus.BAD_REQUEST),
                )
            cleaned_acct = expected_account_id.strip()
            if not cleaned_acct:
                raise SecurityBoundaryError(
                    "MISSING_EXPECTED_ACCOUNT",
                    "字段 expectedAccountId 不能为空",
                    int(HTTPStatus.BAD_REQUEST),
                )
        if expected_session_epoch is None:
            if require:
                raise SecurityBoundaryError(
                    "MISSING_EXPECTED_SESSION_EPOCH",
                    "请求必须携带目标账号会话序号 expectedSessionEpoch",
                    int(HTTPStatus.BAD_REQUEST),
                )
        elif type(expected_session_epoch) is not int or expected_session_epoch < 1:
            raise SecurityBoundaryError(
                "INVALID_FIELD_TYPE",
                "字段 expectedSessionEpoch 必须为正整数",
                int(HTTPStatus.BAD_REQUEST),
            )
        return cleaned_acct, expected_session_epoch

    def _assert_expected_identity_locked(
        self,
        *,
        active_id: str,
        expected_account_id: str | None,
        expected_session_epoch: int | None,
        require: bool,
        action_hint: str,
    ) -> None:
        if require and (not expected_account_id or expected_session_epoch is None):
            raise SecurityBoundaryError(
                "MISSING_EXPECTED_ACCOUNT" if not expected_account_id else "MISSING_EXPECTED_SESSION_EPOCH",
                "请求缺少有效的目标账号或会话身份标识",
                int(HTTPStatus.BAD_REQUEST),
            )
        if expected_account_id is not None and expected_account_id != active_id:
            raise SecurityBoundaryError(
                "ACCOUNT_CHANGED",
                f"当前云盘账号已切换，请刷新页面核对后再{action_hint}",
                int(HTTPStatus.CONFLICT),
            )
        current_epoch = int(self._state.get("sessionEpoch") or 1)
        if expected_session_epoch is not None and expected_session_epoch != current_epoch:
            raise SecurityBoundaryError(
                "ACCOUNT_SESSION_CHANGED",
                f"当前云盘账号会话已更新，请刷新页面核对后再{action_hint}",
                int(HTTPStatus.CONFLICT),
            )

    def create_task(
        self,
        *,
        name: str,
        direction: str,
        nas_path: str,
        cloud_path: str,
        schedule: str = "6h",
        filters: dict[str, Any] | None = None,
        upload_limit_kbps: int = 0,
        download_limit_kbps: int = 0,
        conflict_policy: str | None = None,
        expected_account_id: str | None = None,
        expected_session_epoch: int | None = None,
        require_expected_identity: bool = False,
    ) -> dict[str, Any]:
        cleaned_expected_acct, checked_expected_epoch = self._validate_expected_identity_args(
            expected_account_id,
            expected_session_epoch,
            require=require_expected_identity,
        )
        if not isinstance(name, str) or any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
            raise SecurityBoundaryError(
                "INVALID_TASK_NAME",
                "同步任务名称长度需在 1 到 120 个字符之间且不得包含控制字符",
                int(HTTPStatus.BAD_REQUEST),
            )
        cleaned_name = name.strip()
        if not cleaned_name or len(cleaned_name) > 120:
            raise SecurityBoundaryError(
                "INVALID_TASK_NAME",
                "同步任务名称长度需在 1 到 120 个字符之间",
                int(HTTPStatus.BAD_REQUEST),
            )
        if direction not in VALID_DIRECTIONS:
            raise SecurityBoundaryError(
                "INVALID_DIRECTION",
                "同步方向仅支持 upload、download 或 bidirectional",
                int(HTTPStatus.BAD_REQUEST),
            )
        if schedule not in VALID_SCHEDULES:
            raise SecurityBoundaryError(
                "INVALID_SCHEDULE",
                "调度周期不在允许列表中",
                int(HTTPStatus.BAD_REQUEST),
            )
        norm_filters = _normalize_task_filters(filters)
        norm_upload_kbps = _normalize_rate_limit_kbps(upload_limit_kbps, field_name="uploadLimitKbps")
        norm_download_kbps = _normalize_rate_limit_kbps(download_limit_kbps, field_name="downloadLimitKbps")
        norm_conflict_policy = _normalize_conflict_policy(conflict_policy, direction=direction)
        self.sandbox.normalize_logical_and_host_path(nas_path)
        norm_cloud_path = normalize_cloud_remote_path(cloud_path)
        self.sandbox.ensure_pool_ready()

        with self._lifecycle_lock, self._lock:
            active_id = self._state.get("activeAccountId")
            if not isinstance(active_id, str) or active_id not in self._state["accounts"]:
                raise SecurityBoundaryError(
                    "ACCOUNT_NOT_CONNECTED",
                    "请先扫码连接云盘账号后再创建任务",
                    int(HTTPStatus.CONFLICT),
                )
            self._assert_expected_identity_locked(
                active_id=active_id,
                expected_account_id=cleaned_expected_acct,
                expected_session_epoch=checked_expected_epoch,
                require=require_expected_identity,
                action_hint="创建任务",
            )
            acct = self._state["accounts"][active_id]
            if acct.get("cleanupPendingArtifacts") or acct.get("schedulerFrozen"):
                raise SecurityBoundaryError(
                    "CLEANUP_INCOMPLETE_LOCKED",
                    "当前账号正在等待继续清理未完成缓存或切换状态，暂不能新增任务",
                    int(HTTPStatus.CONFLICT),
                )
            created_host_dirs: list[Path] = []
            if direction == "upload":
                norm_nas_path, _ = self.sandbox.require_existing_host_dir(nas_path)
            else:
                _, host_target = self.sandbox.normalize_logical_and_host_path(nas_path)
                rel_segs = host_target.relative_to(self.sandbox.data_root).parts
                probe = self.sandbox.data_root
                missing_segs: list[Path] = []
                for seg in rel_segs:
                    probe = probe / seg
                    if not probe.exists() and not probe.is_symlink():
                        missing_segs.append(probe)
                try:
                    norm_nas_path, _ = self.sandbox.ensure_host_dir(nas_path)
                except Exception:
                    for created_dir in reversed(missing_segs):
                        if created_dir.is_dir() and not created_dir.is_symlink():
                            try:
                                created_dir.rmdir()
                            except OSError:
                                pass
                    raise
                created_host_dirs = [d for d in missing_segs if d.is_dir() and not d.is_symlink()]
            task_id = f"{self.provider_id}-task-{secrets.token_hex(6)}"
            now = int(self.wall_clock())
            next_run_at = (
                now + SCHEDULE_INTERVAL_SECONDS[schedule]
                if schedule in SCHEDULE_INTERVAL_SECONDS
                else None
            )
            task = {
                "id": task_id,
                "accountId": active_id,
                "name": cleaned_name,
                "direction": direction,
                "nasPath": norm_nas_path,
                "cloudPath": norm_cloud_path,
                "schedule": schedule,
                "nextRunAt": next_run_at,
                "runSeq": 0,
                "percent": 0,
                "checkpointOffsetBytes": 0,
                "serverConfirmedCompleted": False,
                "hasCompletedHistory": False,
                "status": "queued",
                "lastRunText": "新建任务 · 等待首次调度",
                "partialArtifacts": [],
                "filters": norm_filters,
                "uploadLimitKbps": norm_upload_kbps,
                "downloadLimitKbps": norm_download_kbps,
                "conflictPolicy": norm_conflict_policy,
            }
            acct.setdefault("tasks", []).insert(0, task)
            try:
                self._persist_locked()
            except Exception:
                acct["tasks"] = [t for t in acct["tasks"] if t.get("id") != task_id]
                for created_dir in reversed(created_host_dirs):
                    try:
                        created_dir.rmdir()
                    except OSError:
                        pass
                raise
            return self._public_task_view(task)

    def _task_history_path(self, account_id: str, task_id: str) -> Path:
        acct_slug = self._account_storage_slug(account_id)
        safe_tid = re.sub(r"[^A-Za-z0-9._-]", "_", task_id)
        return self.state_dir / "accounts" / acct_slug / "history" / f"{safe_tid}.history.json"

    def _task_baseline_path(self, account_id: str, task_id: str) -> Path:
        acct_slug = self._account_storage_slug(account_id)
        safe_tid = re.sub(r"[^A-Za-z0-9._-]", "_", task_id)
        return self.state_dir / "accounts" / acct_slug / "baselines" / f"{safe_tid}.baseline.json"

    def _discard_task_history_buffer_locked(self, account_id: str, task_id: str | None = None) -> None:
        if task_id is None:
            keys = [k for k in self._pending_history if k[0] == account_id]
        else:
            keys = [(account_id, task_id)]
        for key in keys:
            self._pending_history.pop(key, None)
            self._pending_history_counts.pop(key, None)

    def _flush_task_history_locked(self, account_id: str, task_id: str) -> None:
        key = (account_id, task_id)
        pending_buf = self._pending_history.pop(key, None)
        self._pending_history_counts.pop(key, None)
        if not pending_buf:
            return
        acct = self._state["accounts"].get(account_id)
        if not isinstance(acct, dict):
            return
        if not any(t.get("id") == task_id for t in acct.get("tasks") or []):
            return
        pending_entries = list(pending_buf)
        hist_path = self._task_history_path(account_id, task_id)
        ensure_private_dir(hist_path.parent, mode=0o700)
        if len(pending_entries) >= MAX_TRANSFER_HISTORY_ENTRIES:
            entries = pending_entries[:MAX_TRANSFER_HISTORY_ENTRIES]
        else:
            loaded = _read_bounded_private_json(
                hist_path, default=None, max_bytes=MAX_BACKEND_STATE_JSON_BYTES
            )
            existing: list[dict[str, Any]] = (
                list(loaded.get("entries") or [])
                if isinstance(loaded, dict) and isinstance(loaded.get("entries"), list)
                else []
            )
            entries = (pending_entries + existing)[:MAX_TRANSFER_HISTORY_ENTRIES]
        payload: dict[str, Any] = {"version": 1, "taskId": task_id, "entries": entries}
        # Rotate/trim oldest entries if serialized payload exceeds bounded history cap
        while len(entries) > 1:
            encoded = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
            if len(encoded) <= MAX_TRANSFER_HISTORY_JSON_BYTES:
                break
            entries = entries[: max(1, (len(entries) * 3) // 4)]
            payload["entries"] = entries
        try:
            _write_bounded_private_json(
                hist_path,
                payload,
                max_bytes=MAX_BACKEND_STATE_JSON_BYTES,
            )
        except (OSError, SecurityBoundaryError):
            pass

    def _flush_all_task_history_locked(self) -> None:
        for account_id, task_id in list(self._pending_history.keys()):
            self._flush_task_history_locked(account_id, task_id)

    def _append_task_history(
        self,
        account_id: str,
        task_id: str,
        *,
        path: str,
        direction: str,
        status: str,
        bytes_count: int,
        reason: str = "",
        flush: bool = False,
    ) -> None:
        if status not in VALID_HISTORY_STATUSES:
            return
        entry = {
            "id": secrets.token_hex(6),
            "timestamp": int(self.wall_clock()),
            "path": str(path)[:1024],
            "direction": direction if direction in VALID_DIRECTIONS else "upload",
            "status": status,
            "bytes": max(0, int(bytes_count)),
            "reason": str(reason or "")[:512],
        }
        with self._lock:
            acct = self._state["accounts"].get(account_id)
            if not isinstance(acct, dict):
                return
            if not any(t.get("id") == task_id for t in acct.get("tasks") or []):
                return
            key = (account_id, task_id)
            buf = self._pending_history.get(key)
            if buf is None:
                buf = collections.deque(maxlen=MAX_TRANSFER_HISTORY_ENTRIES)
                self._pending_history[key] = buf
            buf.appendleft(entry)
            new_count = self._pending_history_counts.get(key, 0) + 1
            self._pending_history_counts[key] = new_count
            if flush or new_count >= MAX_TRANSFER_HISTORY_ENTRIES:
                self._flush_task_history_locked(account_id, task_id)

    def get_task_history(
        self,
        *,
        task_id: str,
        page: int = 1,
        page_size: int = 20,
        status_filter: str = "",
    ) -> dict[str, Any]:
        if not isinstance(task_id, str) or not task_id.strip():
            raise SecurityBoundaryError(
                "INVALID_TASK_ID",
                "缺少有效的任务标识 taskId",
                int(HTTPStatus.BAD_REQUEST),
            )
        if page < 1:
            raise SecurityBoundaryError(
                "INVALID_PAGINATION",
                "页码 page 必须为大于等于 1 的整数",
                int(HTTPStatus.BAD_REQUEST),
            )
        if page_size < 1 or page_size > 100:
            raise SecurityBoundaryError(
                "INVALID_PAGINATION",
                "每页条数 pageSize 必须在 1 到 100 之间",
                int(HTTPStatus.BAD_REQUEST),
            )
        if status_filter and status_filter not in VALID_HISTORY_STATUSES:
            raise SecurityBoundaryError(
                "INVALID_HISTORY_STATUS",
                f"历史状态筛选仅支持 {', '.join(VALID_HISTORY_STATUSES)}",
                int(HTTPStatus.BAD_REQUEST),
            )
        with self._lock:
            active_id = self._state.get("activeAccountId")
            if not isinstance(active_id, str) or active_id not in self._state["accounts"]:
                raise SecurityBoundaryError(
                    "ACCOUNT_NOT_CONNECTED",
                    "当前无已连接账号",
                    int(HTTPStatus.CONFLICT),
                )
            acct = self._state["accounts"][active_id]
            task = next(
                (t for t in acct.get("tasks") or [] if t.get("id") == task_id and t.get("accountId") == active_id),
                None,
            )
            if task is None:
                raise SecurityBoundaryError(
                    "TASK_NOT_FOUND",
                    "未找到属于当前活跃账号的指定任务",
                    int(HTTPStatus.NOT_FOUND),
                )
            self._flush_task_history_locked(active_id, task_id)
            hist_path = self._task_history_path(active_id, task_id)
            loaded = _read_bounded_private_json(
                hist_path, default=None, max_bytes=MAX_BACKEND_STATE_JSON_BYTES
            )
            all_entries: list[dict[str, Any]] = (
                list(loaded.get("entries") or [])
                if isinstance(loaded, dict) and isinstance(loaded.get("entries"), list)
                else []
            )
        if status_filter:
            filtered = [e for e in all_entries if isinstance(e, dict) and e.get("status") == status_filter]
        else:
            filtered = [e for e in all_entries if isinstance(e, dict)]
        total = len(filtered)
        total_pages = max(1, (total + page_size - 1) // page_size)
        start = (page - 1) * page_size
        end = start + page_size
        entries = filtered[start:end]
        return {
            "ok": True,
            "taskId": task_id,
            "entries": entries,
            "page": page,
            "pageSize": page_size,
            "total": total,
            "totalPages": total_pages,
            "hasMore": page < total_pages,
        }

    def update_task(
        self,
        *,
        task_id: str,
        name: str | None = None,
        direction: str | None = None,
        nas_path: str | None = None,
        cloud_path: str | None = None,
        schedule: str | None = None,
        filters: dict[str, Any] | None = None,
        upload_limit_kbps: int | None = None,
        download_limit_kbps: int | None = None,
        conflict_policy: str | None = None,
        expected_account_id: str | None = None,
        expected_session_epoch: int | None = None,
        require_expected_identity: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(task_id, str) or not task_id.strip():
            raise SecurityBoundaryError(
                "INVALID_TASK_ID",
                "缺少有效的任务标识 taskId",
                int(HTTPStatus.BAD_REQUEST),
            )
        cleaned_expected_acct, checked_expected_epoch = self._validate_expected_identity_args(
            expected_account_id,
            expected_session_epoch,
            require=require_expected_identity,
        )
        cleaned_name: str | None = None
        if name is not None:
            if not isinstance(name, str) or any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
                raise SecurityBoundaryError(
                    "INVALID_TASK_NAME",
                    "同步任务名称长度需在 1 到 120 个字符之间且不得包含控制字符",
                    int(HTTPStatus.BAD_REQUEST),
                )
            cleaned_name = name.strip()
            if not cleaned_name or len(cleaned_name) > 120:
                raise SecurityBoundaryError(
                    "INVALID_TASK_NAME",
                    "同步任务名称长度需在 1 到 120 个字符之间",
                    int(HTTPStatus.BAD_REQUEST),
                )
        if direction is not None and direction not in VALID_DIRECTIONS:
            raise SecurityBoundaryError(
                "INVALID_DIRECTION",
                "同步方向仅支持 upload、download 或 bidirectional",
                int(HTTPStatus.BAD_REQUEST),
            )
        if schedule is not None and schedule not in VALID_SCHEDULES:
            raise SecurityBoundaryError(
                "INVALID_SCHEDULE",
                "调度周期不在允许列表中",
                int(HTTPStatus.BAD_REQUEST),
            )
        norm_filters = _normalize_task_filters(filters) if filters is not None else None
        norm_upload_kbps = (
            _normalize_rate_limit_kbps(upload_limit_kbps, field_name="uploadLimitKbps")
            if upload_limit_kbps is not None
            else None
        )
        norm_download_kbps = (
            _normalize_rate_limit_kbps(download_limit_kbps, field_name="downloadLimitKbps")
            if download_limit_kbps is not None
            else None
        )
        if conflict_policy is not None and not isinstance(conflict_policy, str):
            raise SecurityBoundaryError(
                "INVALID_CONFLICT_POLICY",
                "字段 conflictPolicy 必须为字符串",
                int(HTTPStatus.BAD_REQUEST),
            )
        if nas_path is not None:
            self.sandbox.normalize_logical_and_host_path(nas_path)
        norm_cloud_arg = normalize_cloud_remote_path(cloud_path) if cloud_path is not None else None

        with self._lifecycle_lock, self._lock:
            active_id = self._state.get("activeAccountId")
            if not isinstance(active_id, str) or active_id not in self._state["accounts"]:
                raise SecurityBoundaryError(
                    "ACCOUNT_NOT_CONNECTED",
                    "当前无已连接账号",
                    int(HTTPStatus.CONFLICT),
                )
            self._assert_expected_identity_locked(
                active_id=active_id,
                expected_account_id=cleaned_expected_acct,
                expected_session_epoch=checked_expected_epoch,
                require=require_expected_identity,
                action_hint="编辑任务",
            )
            acct = self._state["accounts"][active_id]
            if acct.get("cleanupPendingArtifacts") or acct.get("schedulerFrozen"):
                raise SecurityBoundaryError(
                    "CLEANUP_INCOMPLETE_LOCKED",
                    "当前账号正在等待继续清理未完成缓存或切换状态，暂不能编辑同步任务",
                    int(HTTPStatus.CONFLICT),
                )
            tasks: list[dict[str, Any]] = acct.get("tasks", [])
            task = next((t for t in tasks if t["id"] == task_id and t["accountId"] == active_id), None)
            if task is None:
                raise SecurityBoundaryError(
                    "TASK_NOT_FOUND",
                    "未找到属于当前活跃账号的指定任务",
                    int(HTTPStatus.NOT_FOUND),
                )

            target_direction = direction if direction is not None else str(task["direction"])
            if conflict_policy is not None:
                norm_conflict_policy = _normalize_conflict_policy(conflict_policy, direction=target_direction)
            elif target_direction != str(task["direction"]):
                norm_conflict_policy = _default_conflict_policy_for_direction(target_direction)
            else:
                norm_conflict_policy = _resolve_conflict_policy_for_direction(
                    task.get("conflictPolicy"),
                    target_direction,
                )
            target_nas_raw = nas_path if nas_path is not None else str(task["nasPath"])
            target_cloud = norm_cloud_arg if norm_cloud_arg is not None else str(task["cloudPath"])
            target_schedule = schedule if schedule is not None else str(task["schedule"])

            # Validate/prepare NAS path before pausing/mutating if paths or direction changed
            paths_or_dir_changed = (
                target_direction != str(task["direction"])
                or target_cloud != str(task["cloudPath"])
                or (nas_path is not None and self.sandbox.normalize_logical_and_host_path(target_nas_raw)[0] != str(task["nasPath"]))
            )
            created_host_dirs: list[Path] = []
            if paths_or_dir_changed or nas_path is not None:
                self.sandbox.ensure_pool_ready()
                if target_direction == "upload":
                    target_nas_norm, _ = self.sandbox.require_existing_host_dir(target_nas_raw)
                else:
                    _, host_target = self.sandbox.normalize_logical_and_host_path(target_nas_raw)
                    rel_segs = host_target.relative_to(self.sandbox.data_root).parts
                    probe = self.sandbox.data_root
                    missing_segs: list[Path] = []
                    for seg in rel_segs:
                        probe = probe / seg
                        if not probe.exists() and not probe.is_symlink():
                            missing_segs.append(probe)
                    try:
                        target_nas_norm, _ = self.sandbox.ensure_host_dir(target_nas_raw)
                    except Exception:
                        for created_dir in reversed(missing_segs):
                            if created_dir.is_dir() and not created_dir.is_symlink():
                                try:
                                    created_dir.rmdir()
                                except OSError:
                                    pass
                        raise
                    created_host_dirs = [d for d in missing_segs if d.is_dir() and not d.is_symlink()]
                paths_or_dir_changed = (
                    target_direction != str(task["direction"])
                    or target_cloud != str(task["cloudPath"])
                    or target_nas_norm != str(task["nasPath"])
                )
            else:
                target_nas_norm = str(task["nasPath"])

            # Quiesce active I/O for this task before mutating state
            prev_task = copy.deepcopy(task)
            prev_ckpts = copy.deepcopy(acct.get("checkpoints") or {})
            prev_deferred = list(acct.get("deferredPartialCleanup") or [])
            was_active = str(task.get("status") or "") in ("queued", "transferring", "confirming")
            removed_task_jobs = [
                j for j in self._job_queue if j[1] == active_id and j[2] == task_id
            ]
            task["runSeq"] = int(task.get("runSeq", 0)) + 1
            if was_active:
                task["status"] = "paused"
            self._job_queue = [
                j for j in self._job_queue if not (j[1] == active_id and j[2] == task_id)
            ]
            if not self._wait_for_task_io_quiescence_locked(active_id, task_id):
                task.clear()
                task.update(prev_task)
                for j in removed_task_jobs:
                    if j not in self._job_queue:
                        self._job_queue.append(j)
                self._reconcile_restored_jobs_locked(only_task_id=task_id)
                for created_dir in reversed(created_host_dirs):
                    try:
                        created_dir.rmdir()
                    except OSError:
                        pass
                raise SecurityBoundaryError(
                    "TASK_IO_BUSY",
                    "该任务当前仍有正在读写磁盘的传输句柄未能停止，请稍后重试编辑",
                    int(HTTPStatus.CONFLICT),
                )

            if cleaned_name is not None:
                task["name"] = cleaned_name
            task["direction"] = target_direction
            task["nasPath"] = target_nas_norm
            task["cloudPath"] = target_cloud
            task["schedule"] = target_schedule
            if norm_filters is not None:
                task["filters"] = norm_filters
            if norm_upload_kbps is not None:
                task["uploadLimitKbps"] = norm_upload_kbps
            if norm_download_kbps is not None:
                task["downloadLimitKbps"] = norm_download_kbps
            task["conflictPolicy"] = norm_conflict_policy

            now = int(self.wall_clock())
            task["nextRunAt"] = (
                now + SCHEDULE_INTERVAL_SECONDS[target_schedule]
                if target_schedule in SCHEDULE_INTERVAL_SECONDS
                else None
            )

            online_removals: list[Path] = []
            if paths_or_dir_changed:
                pool_ready = self.sandbox.is_pool_ready()
                self._reclaim_deferred_partials_locked(acct, pool_ready=pool_ready)
                deferred = list(acct.get("deferredPartialCleanup") or [])
                for raw_p in list(task.get("partialArtifacts") or []):
                    p_obj = Path(raw_p)
                    if self._is_pool_path(p_obj) and not pool_ready:
                        if raw_p not in deferred:
                            deferred.append(raw_p)
                    else:
                        online_removals.append(p_obj)
                acct["deferredPartialCleanup"] = deferred
                task["checkpointOffsetBytes"] = 0
                task["percent"] = 0
                task["serverConfirmedCompleted"] = False
                task["partialArtifacts"] = []
                acct.get("checkpoints", {}).pop(task_id, None)
                self._confirmed_checkpoint_progress.pop((active_id, task_id), None)
                task["status"] = "queued" if was_active else "paused"
                task["lastRunText"] = "任务路径或方向已更新 · 已重置断点等待下次同步"
            else:
                if was_active:
                    task["status"] = "queued"
                    task["lastRunText"] = "任务配置已更新 · 已重新排队继续同步"
                else:
                    task["status"] = str(prev_task.get("status") or "paused")
                    if task["status"] == "paused":
                        task["lastRunText"] = "任务配置已更新 · 已保留断点进度"

            try:
                self._persist_locked()
            except Exception:
                task.clear()
                task.update(prev_task)
                acct["checkpoints"] = prev_ckpts
                acct["deferredPartialCleanup"] = prev_deferred
                for j in removed_task_jobs:
                    if j not in self._job_queue:
                        self._job_queue.append(j)
                self._reconcile_restored_jobs_locked(only_task_id=task_id)
                for created_dir in reversed(created_host_dirs):
                    try:
                        created_dir.rmdir()
                    except OSError:
                        pass
                raise

            if paths_or_dir_changed:
                post_deferred = list(acct.get("deferredPartialCleanup") or [])
                for p_obj in online_removals:
                    try:
                        self._safe_remove_partial_artifact(p_obj, check_exists=True)
                    except OSError:
                        p_str = str(p_obj)
                        if p_str not in post_deferred:
                            post_deferred.append(p_str)
                if post_deferred != list(acct.get("deferredPartialCleanup") or []):
                    acct["deferredPartialCleanup"] = post_deferred
                    try:
                        self._persist_locked()
                    except (OSError, SecurityBoundaryError):
                        pass
                acct_dir = self.state_dir / "accounts" / self._account_storage_slug(active_id)
                for sub_dir_name, pattern in (
                    ("partials", f"{task_id}-*.upload-session.json"),
                    ("manifests", f"{task_id}-*.manifest.json"),
                ):
                    sub_dir = acct_dir / sub_dir_name
                    if sub_dir.is_dir() and not sub_dir.is_symlink():
                        for fp in sub_dir.glob(pattern):
                            try:
                                self._safe_remove_partial_artifact(fp, check_exists=True)
                            except OSError:
                                pass
                try:
                    self._safe_remove_partial_artifact(
                        self._task_baseline_path(active_id, task_id),
                        check_exists=True,
                    )
                except OSError:
                    pass

            if task.get("status") == "queued":
                job_item = (int(self._state["sessionEpoch"]), active_id, task_id, int(task["runSeq"]))
                if job_item not in self._job_queue:
                    self._job_queue.append(job_item)
                self._wake_event.set()
                self._job_cond.notify_all()
            return {"ok": True, "task": self._public_task_view(task)}

    def create_tracked_partial_artifact(
        self,
        *,
        task_id: str,
        filename: str,
        content: bytes,
        in_nas_dir: bool = False,
    ) -> Path:
        """Record an account-owned incomplete chunk/temp artifact for resumable transfer & clean wipe."""
        safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", filename)[:56]
        if not safe_name:
            raise ValueError("Invalid partial artifact filename")
        name_digest = hashlib.sha1(filename.encode("utf-8")).hexdigest()[:16]
        with self._lifecycle_lock, self._lock:
            active_id = self._state.get("activeAccountId")
            if not isinstance(active_id, str) or active_id not in self._state["accounts"]:
                raise SecurityBoundaryError("ACCOUNT_NOT_CONNECTED", "当前无活跃账号")
            acct = self._state["accounts"][active_id]
            task = next((t for t in acct.get("tasks", []) if t["id"] == task_id), None)
            if task is None:
                raise SecurityBoundaryError("TASK_NOT_FOUND", "找不到属于当前账号的同步任务", int(HTTPStatus.NOT_FOUND))

            acct_slug = self._account_storage_slug(active_id)
            if in_nas_dir:
                _, host_nas = self.sandbox.ensure_host_dir(task["nasPath"])
                part_path = host_nas / f".{self.provider_id}.{acct_slug}.{task_id}.{safe_name}.{name_digest}.part"
            else:
                # Stage non-inline partial payloads on external `/nas/pool0` staging, NEVER `/data` eMMC!
                partials_dir = self.sandbox.ensure_pool_staging_dir(f"{self.provider_id}/{acct_slug}/partials")
                part_path = partials_dir / f"{task_id}-{safe_name}-{name_digest}.part"

            self.sandbox.assert_pool_space_available(len(content))
            atomic_write_private_bytes(part_path, content, mode=0o600)
            recorded = str(part_path)
            prev_partials = list(task.get("partialArtifacts") or [])
            partials = list(prev_partials)
            if recorded not in partials:
                partials.append(recorded)
            task["partialArtifacts"] = partials
            try:
                self._persist_locked()
            except Exception:
                task["partialArtifacts"] = prev_partials
                raise
            return part_path

    def update_worker_progress(
        self,
        *,
        worker_epoch: int,
        account_id: str,
        task_id: str,
        percent: int,
        offset_bytes: int,
        remote_confirmed: bool = False,
        persist: bool = True,
    ) -> bool:
        """Update in-flight transfer progress ONLY if `worker_epoch` matches current active sessionEpoch."""
        with self._lock:
            if worker_epoch != int(self._state["sessionEpoch"]):
                return False
            if self._state.get("activeAccountId") != account_id:
                return False
            acct = self._state["accounts"].get(account_id)
            if not isinstance(acct, dict) or acct.get("schedulerFrozen"):
                return False
            task = next((t for t in acct.get("tasks", []) if t["id"] == task_id), None)
            if task is None:
                return False

            prev_task = copy.deepcopy(task)
            prev_deferred = list(acct.get("deferredPartialCleanup") or [])
            prev_completed = copy.deepcopy(acct.get("completedPaths") or [])
            prev_status = str(task.get("status") or "")
            clamped = max(0, min(100, int(percent)))
            safe_offset = max(0, int(offset_bytes))
            task["percent"] = clamped
            task["checkpointOffsetBytes"] = safe_offset
            if clamped >= 100 and remote_confirmed:
                task["serverConfirmedCompleted"] = True
                task["hasCompletedHistory"] = True
                task["status"] = "completed"
                task["lastRunText"] = "刚刚完成 · 远端完整性校验通过"
                raw_partials = list(task.get("partialArtifacts") or [])
                if raw_partials:
                    pool_ready = self.sandbox.is_pool_ready()
                    deferred = list(acct.get("deferredPartialCleanup") or [])
                    for raw_p in raw_partials:
                        p_obj = Path(raw_p)
                        if self._is_pool_path(p_obj) and not pool_ready:
                            if raw_p not in deferred:
                                deferred.append(raw_p)
                            continue
                        try:
                            self._safe_remove_partial_artifact(p_obj)
                        except OSError:
                            if raw_p not in deferred:
                                deferred.append(raw_p)
                    acct["deferredPartialCleanup"] = deferred
                task["partialArtifacts"] = []
                acct["completedPaths"] = self._collect_completed_paths(acct)
            elif clamped >= 100:
                task["serverConfirmedCompleted"] = False
                task["status"] = "confirming"
                task["lastRunText"] = "分块传输已完成 · 等待远端合并校验"
            else:
                task["serverConfirmedCompleted"] = False
                task["status"] = "transferring"
                task["lastRunText"] = f"同步传输中 · {clamped}%"
            if persist:
                now_ts = float(self.wall_clock())
                run_seq = int(task.get("runSeq", 0))
                meta_key = f"{account_id}:{task_id}"
                prev_flush = self._progress_flush_meta.get(meta_key)
                should_flush = (
                    prev_flush is None
                    or prev_flush[2] != run_seq
                    or prev_status != task["status"]
                    or clamped >= 100
                    or remote_confirmed
                    or abs(safe_offset - prev_flush[0]) >= self.PROGRESS_FLUSH_BYTES
                    or (now_ts - prev_flush[1]) >= self.PROGRESS_FLUSH_SEC
                )
                if should_flush:
                    try:
                        self._persist_locked()
                    except Exception:
                        task.clear()
                        task.update(prev_task)
                        acct["deferredPartialCleanup"] = prev_deferred
                        acct["completedPaths"] = prev_completed
                        raise
                    self._progress_flush_meta[meta_key] = (safe_offset, now_ts, run_seq)
            return True

    def _prepare_task_enqueue_locked(
        self,
        account_id: str,
        acct: dict[str, Any],
        task: dict[str, Any],
        *,
        reset_if_completed: bool,
    ) -> tuple[int, str, str, int]:
        task_id = str(task["id"])
        if reset_if_completed and task.get("serverConfirmedCompleted"):
            task["checkpointOffsetBytes"] = 0
            task["percent"] = 0
            (acct.get("checkpoints") or {}).pop(task_id, None)
        else:
            ckpt = (acct.get("checkpoints") or {}).get(task_id)
            if isinstance(ckpt, dict):
                task["checkpointOffsetBytes"] = int(ckpt.get("offsetBytes", task.get("checkpointOffsetBytes", 0)))

        task.pop("interruptedByRestart", None)
        task.pop("retryOnSchedule", None)
        task["serverConfirmedCompleted"] = False
        task["status"] = "transferring"
        task["runSeq"] = int(task.get("runSeq", 0)) + 1
        offset = int(task.get("checkpointOffsetBytes", 0))
        task["lastRunText"] = (
            f"已从断点 {offset} B 恢复续传" if offset > 0 else "同步任务已启动"
        )
        sched = str(task.get("schedule") or "manual")
        if sched in SCHEDULE_INTERVAL_SECONDS:
            task["nextRunAt"] = int(self.wall_clock()) + SCHEDULE_INTERVAL_SECONDS[sched]

        return (int(self._state["sessionEpoch"]), account_id, task_id, int(task["runSeq"]))

    def tick_scheduler(self) -> list[str]:
        """Evaluate due periodic schedules for the active connected account and dispatch transfers."""
        if self._stop_event.is_set():
            return []
        if not self._lifecycle_lock.acquire(blocking=False):
            return []
        try:
            with self._lock:
                active_id = self._state.get("activeAccountId")
                if not isinstance(active_id, str) or active_id not in self._state["accounts"]:
                    return []
                acct = self._state["accounts"][active_id]
                if acct.get("schedulerFrozen") or acct.get("cleanupPendingArtifacts"):
                    return []
                dirty_reclaim = False
                if self._active_job is None and not self._active_io_handles:
                    dirty_reclaim = self._reclaim_deferred_partials_locked(acct, pool_ready=self.sandbox.is_pool_ready())
                if dirty_reclaim or acct.get("tokenPersistPending"):
                    try:
                        self._persist_locked()
                    except (OSError, SecurityBoundaryError):
                        pass
                if self._state.get("exceptionType") in ("auth_expired", "app_id_invalid") or not acct.get("accessToken"):
                    return []

                now = int(self.wall_clock())
                tasks_snap = copy.deepcopy(acct.get("tasks") or [])
                ckpts_snap = copy.deepcopy(acct.get("checkpoints") or {})
                dirty_schedule = False
                prepared_jobs: list[tuple[int, str, str, int]] = []
                triggered: list[str] = []
                for task in acct.get("tasks", []):
                    sched = str(task.get("schedule") or "manual")
                    if sched not in SCHEDULE_INTERVAL_SECONDS:
                        continue
                    st_cur = task.get("status")
                    if st_cur in ("transferring", "confirming"):
                        continue
                    if st_cur == "paused" and not task.get("interruptedByRestart") and not task.get("retryOnSchedule"):
                        continue
                    next_run = int(task.get("nextRunAt") or 0)
                    if next_run <= 0 or next_run - now > SCHEDULE_INTERVAL_SECONDS[sched]:
                        task["nextRunAt"] = now + SCHEDULE_INTERVAL_SECONDS[sched]
                        dirty_schedule = True
                        continue
                    if now >= next_run:
                        prepared_jobs.append(
                            self._prepare_task_enqueue_locked(active_id, acct, task, reset_if_completed=True)
                        )
                        triggered.append(str(task["id"]))

                if triggered or dirty_schedule:
                    try:
                        self._persist_locked()
                    except Exception:
                        acct["tasks"] = tasks_snap
                        acct["checkpoints"] = ckpts_snap
                        raise
                if prepared_jobs:
                    self._job_queue.extend(prepared_jobs)
                    self._wake_event.set()
                return triggered
        finally:
            self._lifecycle_lock.release()

    def _is_job_live_locked(
        self,
        worker_epoch: int,
        account_id: str,
        task_id: str,
        run_seq: int,
    ) -> bool:
        if self._stop_event.is_set():
            return False
        if account_id in self._pausing_accounts or (account_id, task_id) in self._pausing_tasks:
            return False
        if worker_epoch != int(self._state["sessionEpoch"]) or self._state.get("activeAccountId") != account_id:
            return False
        cur_acct = self._state["accounts"].get(account_id)
        if not isinstance(cur_acct, dict) or cur_acct.get("schedulerFrozen") or cur_acct.get("cleanupPendingArtifacts"):
            return False
        cur_task = next((t for t in cur_acct.get("tasks", []) if t["id"] == task_id), None)
        if cur_task is None or int(cur_task.get("runSeq", 0)) != run_seq:
            return False
        if cur_task.get("status") in ("paused", "completed"):
            return False
        return True

    def _is_job_pausing_flush_allowed_locked(
        self,
        worker_epoch: int,
        account_id: str,
        task_id: str,
        run_seq: int,
    ) -> bool:
        if (
            not self._stop_event.is_set()
            and account_id not in self._pausing_accounts
            and (account_id, task_id) not in self._pausing_tasks
        ):
            return False
        if worker_epoch != int(self._state["sessionEpoch"]) or self._state.get("activeAccountId") != account_id:
            return False
        cur_acct = self._state["accounts"].get(account_id)
        if not isinstance(cur_acct, dict) or cur_acct.get("schedulerFrozen") or cur_acct.get("cleanupPendingArtifacts"):
            return False
        cur_task = next((t for t in cur_acct.get("tasks", []) if t["id"] == task_id), None)
        if cur_task is None or int(cur_task.get("runSeq", 0)) != run_seq:
            return False
        if cur_task.get("status") in ("paused", "completed"):
            return False
        return True

    def _acquire_io_handle_locked(self, account_id: str, task_id: str) -> None:
        self._active_io_handles[account_id] = self._active_io_handles.get(account_id, 0) + 1
        key = (account_id, task_id)
        self._active_task_io_handles[key] = self._active_task_io_handles.get(key, 0) + 1

    def _release_io_handle(self, account_id: str, task_id: str) -> None:
        with self._lock:
            rem_acct = self._active_io_handles.get(account_id, 0) - 1
            if rem_acct > 0:
                self._active_io_handles[account_id] = rem_acct
            else:
                self._active_io_handles.pop(account_id, None)

            key = (account_id, task_id)
            rem_task = self._active_task_io_handles.get(key, 0) - 1
            if rem_task > 0:
                self._active_task_io_handles[key] = rem_task
            else:
                self._active_task_io_handles.pop(key, None)

            self._job_cond.notify_all()

    def _wait_for_account_io_quiescence_locked(self, account_id: str) -> bool:
        if threading.current_thread() is self._worker_thread:
            return self._active_io_handles.get(account_id, 0) == 0
        deadline = time.monotonic() + self._worker_quiesce_timeout_sec
        while self._active_io_handles.get(account_id, 0) > 0:
            rem = deadline - time.monotonic()
            if rem <= 0:
                return False
            self._job_cond.wait(timeout=min(0.1, rem))
        return True

    def _wait_for_task_io_quiescence_locked(self, account_id: str, task_id: str) -> bool:
        key = (account_id, task_id)
        if threading.current_thread() is self._worker_thread:
            return self._active_task_io_handles.get(key, 0) == 0
        deadline = time.monotonic() + self._worker_quiesce_timeout_sec
        while self._active_task_io_handles.get(key, 0) > 0:
            rem = deadline - time.monotonic()
            if rem <= 0:
                return False
            self._job_cond.wait(timeout=min(0.1, rem))
        return True

    def _reconcile_restored_jobs_locked(self, *, only_task_id: str | None = None) -> None:
        active_id = self._state.get("activeAccountId")
        restored_epoch = int(self._state.get("sessionEpoch") or 1)
        if isinstance(active_id, str) and active_id in self._state.get("accounts", {}):
            acct = self._state["accounts"][active_id]
            if (
                isinstance(acct, dict)
                and not acct.get("schedulerFrozen")
                and not acct.get("cleanupPendingArtifacts")
            ):
                live_keys = {(int(j[0]), j[1], j[2], int(j[3])) for j in self._job_queue}
                for task in acct.get("tasks") or []:
                    if (
                        isinstance(task, dict)
                        and task.get("status") in ("transferring", "confirming")
                        and not task.get("serverConfirmedCompleted")
                    ):
                        tid = str(task.get("id") or "")
                        if only_task_id is not None and tid != only_task_id:
                            continue
                        tseq = int(task.get("runSeq", 0))
                        if tid and (restored_epoch, active_id, tid, tseq) not in live_keys:
                            new_seq = tseq + 1
                            task["runSeq"] = new_seq
                            job = (restored_epoch, active_id, tid, new_seq)
                            self._job_queue.append(job)
                            live_keys.add(job)
        if self._job_queue:
            self._wake_event.set()

    def _is_pool_path(self, candidate: Path) -> bool:
        raw_cand = Path(os.path.abspath(os.fspath(candidate)))
        try:
            res_cand = candidate.resolve()
        except OSError:
            res_cand = raw_cand
        for base in (self.sandbox._raw_pool_mount, self.sandbox.pool_mount):
            for cand in (raw_cand, res_cand):
                try:
                    cand.relative_to(base)
                    return True
                except ValueError:
                    pass
        return False

    def _verify_pool_artifact_parent_chain(self, candidate: Path) -> bool:
        """Verify pool artifact sits strictly under `sandbox.data_root` or provider pool staging with zero symlinked parents.

        Returns False when any parent directory is missing (nothing on disk to unlink);
        raises OSError(ELOOP/EACCES) if any component is a symlink or escapes verified pool roots.
        """
        if not self._is_pool_path(candidate):
            return True
        raw_abs = Path(os.path.abspath(os.fspath(candidate)))
        staging_root = self.sandbox.pool_staging_dir(self.provider_id)
        raw_staging_root = (
            self.sandbox._raw_pool_mount
            / ".xiaomi-plugin-hub-staging"
            / self.sandbox.owner_id
            / self.provider_id
        )
        candidate_bases: list[tuple[Path, Path, tuple[Path, ...]]] = [
            (
                self.sandbox.data_root,
                self.sandbox._raw_pool_mount / self.sandbox.owner_id / "data",
                (
                    self.sandbox._raw_pool_mount / self.sandbox.owner_id,
                    self.sandbox._raw_pool_mount / self.sandbox.owner_id / "data",
                    self.sandbox.pool_mount / self.sandbox.owner_id,
                    self.sandbox.data_root,
                ),
            ),
            (
                staging_root,
                raw_staging_root,
                (
                    self.sandbox._raw_pool_mount / ".xiaomi-plugin-hub-staging",
                    self.sandbox._raw_pool_mount / ".xiaomi-plugin-hub-staging" / self.sandbox.owner_id,
                    raw_staging_root,
                    self.sandbox.pool_mount / ".xiaomi-plugin-hub-staging",
                    self.sandbox.pool_mount / ".xiaomi-plugin-hub-staging" / self.sandbox.owner_id,
                    staging_root,
                ),
            ),
        ]
        matched_root: Path | None = None
        matched_bases: tuple[Path, ...] = ()
        rel: Path | None = None
        for canonical_root, raw_root, base_dirs in candidate_bases:
            for probe_root in (canonical_root, raw_root):
                try:
                    rel = raw_abs.relative_to(probe_root)
                    matched_root = canonical_root
                    matched_bases = base_dirs
                    break
                except ValueError:
                    continue
            if rel is not None:
                break
        if rel is None or not rel.parts or matched_root is None:
            raise OSError(errno.EACCES, "Refusing pool artifact outside owner data_root", str(candidate))

        for base_dir in matched_bases:
            try:
                st = os.lstat(base_dir)
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                raise OSError(errno.ELOOP, "Refusing symlinked pool root directory", str(candidate))

        curr = matched_root
        if not curr.exists():
            return False
        for seg in rel.parts[:-1]:
            curr = curr / seg
            try:
                st = os.lstat(curr)
            except FileNotFoundError:
                return False
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                raise OSError(errno.ELOOP, "Refusing symlinked parent directory for pool partial cleanup", str(candidate))

        try:
            resolved_root = matched_root.resolve(strict=True)
            resolved_parent = curr.resolve(strict=True)
            resolved_parent.relative_to(resolved_root)
        except (OSError, ValueError) as exc:
            raise OSError(errno.ELOOP, "Pool partial parent escaped owner data_root", str(candidate)) from exc
        return True

    def _safe_remove_partial_artifact(self, candidate: Path, *, check_exists: bool = False) -> None:
        if not self._verify_pool_artifact_parent_chain(candidate):
            return
        if check_exists:
            try:
                os.lstat(candidate)
            except FileNotFoundError:
                return
        self._artifact_remover(candidate)

    def create_nas_subdirectory(self, *, parent_path: str, name: str) -> tuple[str, list[str]]:
        with self._lock:
            created = self.sandbox.create_subdirectory(parent_path, name)
            dirs = self.sandbox.list_directories(parent_path)
            return created, dirs

    def _remove_managed_dir(self, dir_path: Path) -> None:
        if not (dir_path.exists() and not dir_path.is_symlink()):
            return
        if self._has_custom_artifact_remover:
            try:
                self._artifact_remover(dir_path)
            except IsADirectoryError:
                shutil.rmtree(dir_path)
        else:
            shutil.rmtree(dir_path)

    def _reclaim_deferred_partials_locked(self, acct: dict[str, Any], *, pool_ready: bool) -> bool:
        pending = list(acct.get("deferredPartialCleanup") or [])
        if not pending:
            return False
        remaining: list[str] = []
        dir_candidates: list[Path] = []
        for raw_p in pending:
            if not isinstance(raw_p, str) or not raw_p:
                continue
            p_obj = Path(raw_p)
            if self._is_pool_path(p_obj):
                if not pool_ready:
                    remaining.append(raw_p)
                    continue
                try:
                    if not self._verify_pool_artifact_parent_chain(p_obj):
                        continue
                except OSError:
                    remaining.append(raw_p)
                    continue
            if p_obj.is_dir() and not p_obj.is_symlink():
                dir_candidates.append(p_obj)
                continue
            try:
                self._safe_remove_partial_artifact(p_obj, check_exists=True)
            except OSError:
                remaining.append(raw_p)
        for dir_path in dir_candidates:
            if any(Path(f) == dir_path or dir_path in Path(f).parents for f in remaining):
                remaining.append(str(dir_path))
                continue
            try:
                self._remove_managed_dir(dir_path)
            except OSError:
                remaining.append(str(dir_path))
        if remaining != pending:
            acct["deferredPartialCleanup"] = remaining
            return True
        return False

    def _collect_account_wipe_candidates_locked(
        self,
        account_id: str,
        acct: dict[str, Any],
        *,
        pool_ready: bool | None = None,
    ) -> list[str]:
        if pool_ready is None:
            pool_ready = self.sandbox.is_pool_ready()
        candidate_artifacts: list[str] = list(acct.get("cleanupPendingArtifacts") or [])
        for raw_def in acct.get("deferredPartialCleanup") or []:
            if isinstance(raw_def, str) and raw_def not in candidate_artifacts:
                candidate_artifacts.append(raw_def)
        acct_slug = self._account_storage_slug(account_id)
        part_prefix = f".{self.provider_id}.{acct_slug}."

        for task in acct.get("tasks") or []:
            for p_str in task.get("partialArtifacts") or []:
                if isinstance(p_str, str) and p_str not in candidate_artifacts:
                    candidate_artifacts.append(p_str)
            nas_path_str = task.get("nasPath")
            if pool_ready and isinstance(nas_path_str, str):
                try:
                    _, host_nas = self.sandbox.normalize_logical_and_host_path(nas_path_str)
                    if host_nas.is_dir() and not host_nas.is_symlink():
                        for root_dir, dir_names, file_names in os.walk(host_nas, followlinks=False):
                            dir_names[:] = [
                                d for d in dir_names if not os.path.islink(os.path.join(root_dir, d))
                            ]
                            for fn in file_names:
                                if fn.startswith(part_prefix) and fn.endswith(".part"):
                                    found_p = str(Path(root_dir) / fn)
                                    if found_p not in candidate_artifacts:
                                        candidate_artifacts.append(found_p)
                except SecurityBoundaryError:
                    pass

        acct_dir = self.state_dir / "accounts" / acct_slug
        for managed_file in (
            acct_dir / "checkpoints.json",
            acct_dir / "dir-cache.json",
            acct_dir / "incremental-manifest.json",
            acct_dir / "sync.log",
        ):
            if (managed_file.exists() or managed_file.is_symlink()) and str(managed_file) not in candidate_artifacts:
                candidate_artifacts.append(str(managed_file))
        for sub_dir_name in ("partials", "manifests", "history", "baselines"):
            sub_dir = acct_dir / sub_dir_name
            if sub_dir.is_dir() and not sub_dir.is_symlink():
                for walk_root, dir_names, file_names in os.walk(sub_dir, followlinks=False):
                    kept_dirs: list[str] = []
                    for d_name in dir_names:
                        d_path = Path(walk_root) / d_name
                        if str(d_path) not in candidate_artifacts:
                            candidate_artifacts.append(str(d_path))
                        if not d_path.is_symlink():
                            kept_dirs.append(d_name)
                    dir_names[:] = kept_dirs
                    for f_name in file_names:
                        f_path = Path(walk_root) / f_name
                        if str(f_path) not in candidate_artifacts:
                            candidate_artifacts.append(str(f_path))
        if pool_ready:
            try:
                pool_partials_dir = self.sandbox.verify_existing_pool_staging_dir(
                    f"{self.provider_id}/{acct_slug}/partials"
                )
            except SecurityBoundaryError:
                pool_partials_dir = None
            if pool_partials_dir is not None and pool_partials_dir.is_dir() and not pool_partials_dir.is_symlink():
                for walk_root, dir_names, file_names in os.walk(pool_partials_dir, followlinks=False):
                    kept_dirs: list[str] = []
                    for d_name in dir_names:
                        d_path = Path(walk_root) / d_name
                        if str(d_path) not in candidate_artifacts:
                            candidate_artifacts.append(str(d_path))
                        if not d_path.is_symlink():
                            kept_dirs.append(d_name)
                    dir_names[:] = kept_dirs
                    for f_name in file_names:
                        f_path = Path(walk_root) / f_name
                        if str(f_path) not in candidate_artifacts:
                            candidate_artifacts.append(str(f_path))
        return candidate_artifacts

    def _execute_transfer_job(
        self,
        worker_epoch: int,
        account_id: str,
        task_id: str,
        run_seq: int,
    ) -> None:
        if self._stop_event.is_set():
            return
        job_key = (worker_epoch, account_id, task_id, run_seq)
        with self._lock:
            if not self._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                return
            self._active_job = job_key
            acct = self._state["accounts"][account_id]
            task = next(t for t in acct.get("tasks", []) if t["id"] == task_id)
            saved_app_id = str(self._state.get("savedAppId") or "")
            access_token = str(acct.get("accessToken") or "")
            direction = str(task["direction"])
            nas_path = str(task["nasPath"])
            cloud_path = str(task["cloudPath"])
            task_conflict_policy = _resolve_conflict_policy_for_direction(
                task.get("conflictPolicy"),
                direction,
            )
            conflict_policy = _resolve_download_conflict_policy(task_conflict_policy)
            resume_offset = int(task.get("checkpointOffsetBytes", 0))
            task_filters = copy.deepcopy(task.get("filters") or _default_task_filters())
            task_upload_limit_kbps = max(0, int(task.get("uploadLimitKbps") or 0))
            task_download_limit_kbps = max(0, int(task.get("downloadLimitKbps") or 0))
            self._confirmed_checkpoint_progress[(account_id, task_id)] = (
                run_seq,
                resume_offset,
                int(task.get("percent", 0)),
            )
            self._acquire_io_handle_locked(account_id, task_id)

        dirty_progress = False
        dir_io_held = True
        job_io_guard: TransferIoGuard | None = None
        try:
            try:
                try:
                    if direction == "upload":
                        _, host_nas_dir = self.sandbox.require_existing_host_dir(nas_path)
                    else:
                        _, host_nas_dir = self.sandbox.ensure_host_dir(nas_path)
                        download_owner = self.sandbox.data_owner_ids()
                finally:
                    dir_io_held = False
                    self._release_io_handle(account_id, task_id)
            except SecurityBoundaryError as exc:
                with self._lock:
                    if not self._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                        return
                    cur_acct = self._state["accounts"][account_id]
                    cur_task = next(t for t in cur_acct.get("tasks", []) if t["id"] == task_id)
                    cur_offset = int(cur_task.get("checkpointOffsetBytes", 0))
                    cur_pct = int(cur_task.get("percent", 0))
                    cur_task["status"] = "paused"
                    cur_task["serverConfirmedCompleted"] = False
                    cur_task["lastRunText"] = f"同步中断已保存断点：{exc.message}"
                    if (
                        exc.code == "DATA_POOL_NOT_READY"
                        and str(cur_task.get("schedule") or "manual") in SCHEDULE_INTERVAL_SECONDS
                    ):
                        cur_task["retryOnSchedule"] = True
                    cur_acct.setdefault("checkpoints", {})[task_id] = {
                        "offsetBytes": cur_offset,
                        "percent": cur_pct,
                        "savedAt": int(self.wall_clock()),
                    }
                    try:
                        ckpt_file = self._account_work_dir(account_id) / "checkpoints.json"
                        _write_bounded_private_json(
                            ckpt_file,
                            cur_acct["checkpoints"],
                            max_bytes=MAX_BACKEND_STATE_JSON_BYTES,
                        )
                    except (OSError, SecurityBoundaryError):
                        pass
                    try:
                        self._persist_locked()
                    except (OSError, SecurityBoundaryError):
                        cur_task["lastRunText"] = f"{cur_task['lastRunText']}（状态落盘失败，请检查存储空间）"
                _cs_log(
                    self.provider_id,
                    logging.WARNING,
                    "cloudsync_job_paused",
                    task_id=task_id,
                    direction=direction,
                    error_code=exc.code,
                )
                return
            acct_slug = self._account_storage_slug(account_id)
            backend_ref = self

            def _record_partial_locked(artifact_path: Path) -> None:
                cur_acct = backend_ref._state["accounts"].get(account_id)
                if not isinstance(cur_acct, dict):
                    return
                cur_task = next((t for t in cur_acct.get("tasks", []) if t["id"] == task_id), None)
                if cur_task is None or int(cur_task.get("runSeq", 0)) != run_seq:
                    return
                prev_partials = list(cur_task.get("partialArtifacts") or [])
                p_str = str(artifact_path)
                if p_str not in prev_partials:
                    cur_task["partialArtifacts"] = [*prev_partials, p_str]
                    try:
                        backend_ref._persist_locked()
                    except Exception:
                        cur_task["partialArtifacts"] = prev_partials
                        raise

            def _unrecord_partial_locked(artifact_path: Path) -> None:
                cur_acct = backend_ref._state["accounts"].get(account_id)
                if not isinstance(cur_acct, dict):
                    return
                cur_task = next((t for t in cur_acct.get("tasks", []) if t["id"] == task_id), None)
                if cur_task is None or int(cur_task.get("runSeq", 0)) != run_seq:
                    return
                p_str = str(artifact_path)
                prev_partials = list(cur_task.get("partialArtifacts") or [])
                if p_str in prev_partials:
                    cur_task["partialArtifacts"] = [x for x in prev_partials if x != p_str]
                    try:
                        backend_ref._persist_locked()
                    except (OSError, SecurityBoundaryError):
                        cur_task["partialArtifacts"] = prev_partials

            def _upload_session_path_unlocked(session_key: str) -> Path:
                cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", session_key)
                if len(session_key) <= 64 and cleaned == session_key:
                    safe_key = cleaned or "upload"
                else:
                    digest = hashlib.sha256(session_key.encode("utf-8")).hexdigest()[:16]
                    safe_key = f"{(cleaned[:56] or 'upload')}-{digest}"
                return backend_ref.state_dir / "accounts" / acct_slug / "partials" / f"{task_id}-{safe_key}.upload-session.json"

            class _BackendJobIoGuard(TransferIoGuard):
                @contextlib.contextmanager
                def upload_read(self):
                    # Count local reads, not the network wait between HTTP body reads.
                    with backend_ref._lock:
                        if not backend_ref._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                            raise _TransferJobAborted()
                        backend_ref._acquire_io_handle_locked(account_id, task_id)
                    try:
                        yield
                    finally:
                        backend_ref._release_io_handle(account_id, task_id)

                def ensure_download_space(self, needed_bytes: int) -> None:
                    backend_ref.sandbox.assert_pool_space_available(needed_bytes)

                def is_live(self) -> bool:
                    with backend_ref._lock:
                        return backend_ref._is_job_live_locked(worker_epoch, account_id, task_id, run_seq)

                @contextlib.contextmanager
                def open_part_writer(
                    self,
                    part_path: Path,
                    dest_file: Path,
                    *,
                    save_root: Path,
                    rel_posix: str,
                ) -> Iterator[BinaryIO | None]:
                    pfh: BinaryIO | None = None
                    with backend_ref._lock:
                        if not backend_ref._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                            pfh = None
                        else:
                            backend_ref.sandbox.ensure_pool_ready()
                            target = _prepare_safe_dest_path(save_root, rel_posix, create_dirs=False)
                            backend_ref.sandbox._mkdir_segments_below_pool(target.parent)
                            if part_path.is_symlink():
                                raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "断点分片文件包含非法符号链接")
                            _record_partial_locked(part_path)
                            open_flags = (
                                os.O_RDWR
                                | os.O_CREAT
                                | getattr(os, "O_NOFOLLOW", 0)
                                | getattr(os, "O_CLOEXEC", 0)
                                | getattr(os, "O_BINARY", 0)
                            )
                            fd = os.open(part_path, open_flags, 0o600)
                            try:
                                st_fd = os.fstat(fd)
                                if not stat.S_ISREG(st_fd.st_mode):
                                    raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "断点分片文件必须为常规文件")
                                if hasattr(os, "fchmod") and stat.S_IMODE(st_fd.st_mode) != 0o600:
                                    os.fchmod(fd, 0o600)
                                pfh = os.fdopen(fd, "r+b")
                            except Exception:
                                os.close(fd)
                                raise
                            backend_ref._acquire_io_handle_locked(account_id, task_id)

                    if pfh is None:
                        yield None
                        return
                    try:
                        yield pfh
                    finally:
                        try:
                            pfh.close()
                        finally:
                            backend_ref._release_io_handle(account_id, task_id)

                def discard_partial_file(self, part_path: Path) -> bool:
                    with backend_ref._lock:
                        if not backend_ref._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                            return False
                        backend_ref._acquire_io_handle_locked(account_id, task_id)
                    try:
                        _safe_unlink_regular_file(part_path)
                        with backend_ref._lock:
                            if not backend_ref._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                                return False
                            _unrecord_partial_locked(part_path)
                            return True
                    finally:
                        backend_ref._release_io_handle(account_id, task_id)

                def verify_and_commit_part(
                    self,
                    part_path: Path,
                    dest_file: Path,
                    *,
                    expected_size: int,
                    expected_sha1_lower: str,
                    conflict_policy: str = "overwrite",
                ) -> bool:
                    with backend_ref._lock:
                        if not backend_ref._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                            return False
                        backend_ref._acquire_io_handle_locked(account_id, task_id)

                    try:
                        with _open_regular_file_rb(part_path) as part:
                            verified_pair = _verify_part_with_sha1(
                                part, expected_size, expected_sha1_lower, self.is_live
                            )
                            if verified_pair is None:
                                return False
                            verified, actual_sha1 = verified_pair
                            with backend_ref._lock:
                                if not backend_ref._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                                    return False
                                self.last_commit_result = _publish_download(
                                    part,
                                    part_path,
                                    dest_file,
                                    verified,
                                    download_owner,
                                    provider_id=backend_ref.provider_id,
                                    conflict_policy=conflict_policy,
                                    verified_sha1_lower=actual_sha1,
                                    is_live=self.is_live,
                                )
                                _unrecord_partial_locked(part_path)
                                return True
                    finally:
                        backend_ref._release_io_handle(account_id, task_id)

                def read_upload_state(
                    self,
                    session_key: str,
                    *,
                    upload_state_factory: Callable[[str], Path] | None,
                ) -> dict[str, Any] | None:
                    with backend_ref._lock:
                        if not backend_ref._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                            return None
                        sess_path = _upload_session_path_unlocked(session_key)
                        loaded = _read_bounded_private_json(
                            sess_path, default=None, max_bytes=self.max_state_bytes
                        )
                        return loaded if isinstance(loaded, dict) else None

                def _is_ledger_state_op_allowed_locked(self) -> bool:
                    if backend_ref._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                        return True
                    if bool(getattr(self._allow_pausing_flush_local, "active", False)):
                        return backend_ref._is_job_pausing_flush_allowed_locked(
                            worker_epoch, account_id, task_id, run_seq
                        )
                    return False

                def is_ledger_flush_live(self) -> bool:
                    with backend_ref._lock:
                        return self._is_ledger_state_op_allowed_locked()

                def save_upload_state(
                    self,
                    session_key: str,
                    payload: dict[str, Any],
                    *,
                    upload_state_factory: Callable[[str], Path] | None,
                ) -> bool:
                    encoded = _encode_bounded_private_json(payload, max_bytes=self.max_state_bytes)
                    with backend_ref._lock:
                        if not self._is_ledger_state_op_allowed_locked():
                            return False
                        sess_path = _upload_session_path_unlocked(session_key)
                        ensure_private_dir(sess_path.parent, mode=0o700)
                        _record_partial_locked(sess_path)
                        try:
                            atomic_write_private_bytes(sess_path, encoded, mode=0o600)
                        except Exception:
                            if not sess_path.exists():
                                _unrecord_partial_locked(sess_path)
                            raise
                        return True

                def read_upload_state_bytes(
                    self,
                    session_key: str,
                    *,
                    upload_state_factory: Callable[[str], Path] | None,
                ) -> bytes | None:
                    with backend_ref._lock:
                        if not self._is_ledger_state_op_allowed_locked():
                            return None
                        sess_path = _upload_session_path_unlocked(session_key)
                        if not sess_path.exists() and not sess_path.is_symlink():
                            return None
                        return read_regular_file_bytes(sess_path, max_bytes=self.max_state_bytes)

                def get_upload_state_size(
                    self,
                    session_key: str,
                    *,
                    upload_state_factory: Callable[[str], Path] | None,
                ) -> int:
                    with backend_ref._lock:
                        if not self._is_ledger_state_op_allowed_locked():
                            return 0
                        sess_path = _upload_session_path_unlocked(session_key)
                        try:
                            st = os.lstat(sess_path)
                            return int(st.st_size) if stat.S_ISREG(st.st_mode) else 0
                        except FileNotFoundError:
                            return 0

                def append_upload_state_bytes(
                    self,
                    session_key: str,
                    data: bytes,
                    *,
                    upload_state_factory: Callable[[str], Path] | None,
                ) -> int | None:
                    if len(data) > self.max_state_bytes:
                        raise SecurityBoundaryError(
                            "FILE_TOO_LARGE",
                            "云同步状态元数据序列化体积超出安全读写上限",
                            int(HTTPStatus.BAD_REQUEST),
                        )
                    with backend_ref._lock:
                        if not self._is_ledger_state_op_allowed_locked():
                            return None
                        sess_path = _upload_session_path_unlocked(session_key)
                        ensure_private_dir(sess_path.parent, mode=0o700)
                        _record_partial_locked(sess_path)
                        try:
                            return _append_bounded_private_bytes(
                                sess_path,
                                data,
                                max_bytes=self.max_state_bytes,
                                mode=0o600,
                            )
                        except Exception:
                            if not sess_path.exists():
                                _unrecord_partial_locked(sess_path)
                            raise

                def clear_upload_state(
                    self,
                    session_key: str,
                    *,
                    upload_state_factory: Callable[[str], Path] | None,
                ) -> None:
                    with backend_ref._lock:
                        if not self._is_ledger_state_op_allowed_locked():
                            return
                        sess_path = _upload_session_path_unlocked(session_key)
                        try:
                            backend_ref._artifact_remover(sess_path)
                        except OSError:
                            pass
                        _unrecord_partial_locked(sess_path)

                def _read_manifest_doc(
                    self,
                    manifest_key: str,
                    *,
                    upload_state_factory: Callable[[str], Path] | None = None,
                ) -> dict[str, Any] | None:
                    with backend_ref._lock:
                        if not backend_ref._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                            return None
                        m_path = (
                            backend_ref.state_dir
                            / "accounts"
                            / acct_slug
                            / "manifests"
                            / f"{task_id}-{manifest_key}.manifest.json"
                        )
                        loaded = _read_bounded_private_json(
                            m_path, default=None, max_bytes=self.max_state_bytes
                        )
                        return loaded if isinstance(loaded, dict) else None

                def _save_manifest_doc(
                    self,
                    manifest_key: str,
                    payload: dict[str, Any],
                    *,
                    upload_state_factory: Callable[[str], Path] | None = None,
                ) -> bool:
                    encoded = _encode_bounded_private_json(payload, max_bytes=self.max_state_bytes)
                    with backend_ref._lock:
                        if not backend_ref._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                            return False
                        m_dir = ensure_private_dir(
                            backend_ref.state_dir / "accounts" / acct_slug / "manifests",
                            mode=0o700,
                        )
                        atomic_write_private_bytes(
                            m_dir / f"{task_id}-{manifest_key}.manifest.json",
                            encoded,
                            mode=0o600,
                        )
                        return True

                def _find_legacy_manifest_scopes(
                    self,
                    *, norm_cloud: str, target_root_id: str, exclude_scope: str,
                    upload_state_factory: Callable[[str], Path] | None = None,
                ) -> list[tuple[str, dict[str, Any]]]:
                    if not self.is_live() or not target_root_id:
                        return []
                    m_dir = backend_ref.state_dir / "accounts" / acct_slug / "manifests"
                    if m_dir.is_symlink() or not m_dir.is_dir():
                        return []
                    matches = []
                    prefix = f"{task_id}-"
                    suffix = "-header.manifest.json"
                    for path in sorted(m_dir.glob(f"{prefix}*{suffix}")):
                        scope = path.name[len(prefix):-len(suffix)]
                        if scope == exclude_scope or not re.fullmatch(r"[0-9a-f]{16}", scope):
                            continue
                        doc = self._read_manifest_doc(f"{scope}-header")
                        if isinstance(doc, dict) and doc.get("cloudPath") == norm_cloud and doc.get("targetRootId") == target_root_id:
                            matches.append((scope, doc))
                    return matches

                def _clear_manifest_doc(
                    self,
                    manifest_key: str,
                    *,
                    upload_state_factory: Callable[[str], Path] | None = None,
                ) -> None:
                    with backend_ref._lock:
                        if not backend_ref._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                            return
                        m_path = (
                            backend_ref.state_dir
                            / "accounts"
                            / acct_slug
                            / "manifests"
                            / f"{task_id}-{manifest_key}.manifest.json"
                        )
                        try:
                            backend_ref._artifact_remover(m_path)
                        except OSError:
                            pass

                def record_transfer_event(
                    self,
                    *,
                    path: str,
                    direction: str,
                    status: str,
                    bytes_count: int,
                    reason: str = "",
                ) -> None:
                    backend_ref._append_task_history(
                        account_id,
                        task_id,
                        path=path,
                        direction=direction,
                        status=status,
                        bytes_count=bytes_count,
                        reason=reason,
                    )

                def read_baseline_ledger(
                    self,
                    *,
                    cloud_path: str,
                    upload_state_factory: Callable[[str], Path] | None = None,
                ) -> dict[str, dict[str, Any]]:
                    with backend_ref._lock:
                        if not backend_ref._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                            return {}
                        b_path = backend_ref._task_baseline_path(account_id, task_id)
                        loaded = _read_bounded_private_json(
                            b_path, default=None, max_bytes=MAX_BACKEND_STATE_JSON_BYTES
                        )
                        if (
                            isinstance(loaded, dict)
                            and loaded.get("cloudPath") == ((cloud_path or "/").rstrip("/") or "/")
                            and isinstance(loaded.get("files"), dict)
                        ):
                            return {
                                str(k): dict(v)
                                for k, v in loaded["files"].items()
                                if isinstance(k, str) and isinstance(v, dict)
                            }
                        return {}

                def save_baseline_ledger(
                    self,
                    files_map: dict[str, dict[str, Any]],
                    *,
                    cloud_path: str,
                    upload_state_factory: Callable[[str], Path] | None = None,
                ) -> bool:
                    norm_cloud = (cloud_path or "/").rstrip("/") or "/"
                    payload = {
                        "version": 1,
                        "cloudPath": norm_cloud,
                        "updatedAt": int(backend_ref.wall_clock()),
                        "files": {str(k): dict(v) for k, v in (files_map or {}).items()},
                    }
                    encoded = _encode_bounded_private_json(payload, max_bytes=MAX_BACKEND_STATE_JSON_BYTES)
                    with backend_ref._lock:
                        if not backend_ref._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                            return False
                        b_path = backend_ref._task_baseline_path(account_id, task_id)
                        ensure_private_dir(b_path.parent, mode=0o700)
                        atomic_write_private_bytes(b_path, encoded, mode=0o600)
                        return True

                def clear_baseline_ledger(
                    self,
                    *,
                    upload_state_factory: Callable[[str], Path] | None = None,
                ) -> None:
                    with backend_ref._lock:
                        if not backend_ref._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                            return
                        b_path = backend_ref._task_baseline_path(account_id, task_id)
                        try:
                            backend_ref._artifact_remover(b_path)
                        except OSError:
                            pass

            job_io_guard = _BackendJobIoGuard(
                filters=task_filters,
                upload_limit_kbps=task_upload_limit_kbps,
                download_limit_kbps=task_download_limit_kbps,
                conflict_policy=task_conflict_policy,
                direction=direction,
                wall_clock=self.wall_clock,
            )
            with self._lock:
                self._active_job_guard = job_io_guard
                self._active_job_guard_key = (account_id, task_id)

            def _make_partial_file(rel_name: str) -> Path:
                safe_rel = re.sub(r"[^A-Za-z0-9._-]", "_", rel_name)[:56] or "chunk"
                rel_digest = hashlib.sha1(rel_name.encode("utf-8")).hexdigest()[:16]
                part_path = (
                    host_nas_dir.resolve()
                    / f".{self.provider_id}.{acct_slug}.{task_id}.{safe_rel}.{rel_digest}.part"
                )
                with self._lock:
                    if not self._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                        raise _TransferJobAborted()
                    _record_partial_locked(part_path)
                return part_path

            last_persisted_offset = max(0, int(resume_offset))
            last_persisted_mono = time.monotonic()

            def _on_progress(pct: int, offset_b: int, confirmed: bool) -> bool:
                nonlocal last_persisted_offset, last_persisted_mono, dirty_progress
                if self._stop_event.is_set():
                    return False
                clamped_pct = max(0, min(100, int(pct)))
                cur_offset = max(0, int(offset_b))
                now_mono = time.monotonic()
                should_persist = (
                    clamped_pct >= 100
                    or cur_offset < last_persisted_offset
                    or (cur_offset - last_persisted_offset) >= PROGRESS_PERSIST_INTERVAL_BYTES
                    or (now_mono - last_persisted_mono) >= PROGRESS_PERSIST_INTERVAL_SEC
                )
                ledger_confirmed_now = False
                if should_persist and not confirmed:
                    if not job_io_guard.flush_active_ledger():
                        return False
                    ledger_confirmed_now = True
                elif not confirmed and not job_io_guard.has_pending_ledger_changes():
                    ledger_confirmed_now = True
                with self._lock:
                    if not self._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                        return False
                    cur_acct = self._state["accounts"][account_id]
                    cur_task = next(t for t in cur_acct.get("tasks", []) if t["id"] == task_id)
                    if clamped_pct >= 100 and confirmed:
                        prev_task = copy.deepcopy(cur_task)
                        prev_ckpts = copy.deepcopy(cur_acct.get("checkpoints") or {})
                        prev_deferred = list(cur_acct.get("deferredPartialCleanup") or [])
                        prev_completed = copy.deepcopy(cur_acct.get("completedPaths") or [])
                        prev_exc = self._state.get("exceptionType")
                        updated = self.update_worker_progress(
                            worker_epoch=worker_epoch,
                            account_id=account_id,
                            task_id=task_id,
                            percent=clamped_pct,
                            offset_bytes=cur_offset,
                            remote_confirmed=True,
                            persist=False,
                        )
                        if updated:
                            (cur_acct.get("checkpoints") or {}).pop(task_id, None)
                            sched = str(cur_task.get("schedule") or "manual")
                            if sched in SCHEDULE_INTERVAL_SECONDS:
                                cur_task["nextRunAt"] = int(self.wall_clock()) + SCHEDULE_INTERVAL_SECONDS[sched]
                            if self._state.get("exceptionType") == "network_unreachable":
                                self._state["exceptionType"] = None
                            try:
                                self._persist_locked()
                            except Exception:
                                cur_task.clear()
                                cur_task.update(prev_task)
                                cur_acct["checkpoints"] = prev_ckpts
                                cur_acct["deferredPartialCleanup"] = prev_deferred
                                cur_acct["completedPaths"] = prev_completed
                                self._state["exceptionType"] = prev_exc
                                raise
                            last_persisted_offset = cur_offset
                            last_persisted_mono = now_mono
                            dirty_progress = False
                            _cs_log(
                                self.provider_id,
                                logging.INFO,
                                "cloudsync_job_completed",
                                task_id=task_id,
                                direction=direction,
                                bytes=cur_offset,
                            )
                        return updated
                    if clamped_pct >= 100:
                        updated = self.update_worker_progress(
                            worker_epoch=worker_epoch,
                            account_id=account_id,
                            task_id=task_id,
                            percent=clamped_pct,
                            offset_bytes=cur_offset,
                            remote_confirmed=False,
                            persist=True,
                        )
                        if updated:
                            last_persisted_offset = cur_offset
                            last_persisted_mono = now_mono
                            dirty_progress = False
                            if ledger_confirmed_now:
                                self._confirmed_checkpoint_progress[(account_id, task_id)] = (
                                    run_seq,
                                    cur_offset,
                                    clamped_pct,
                                )
                        return updated
                    updated = self.update_worker_progress(
                        worker_epoch=worker_epoch,
                        account_id=account_id,
                        task_id=task_id,
                        percent=clamped_pct,
                        offset_bytes=cur_offset,
                        remote_confirmed=False,
                        persist=should_persist,
                    )
                    if updated:
                        if ledger_confirmed_now:
                            self._confirmed_checkpoint_progress[(account_id, task_id)] = (
                                run_seq,
                                cur_offset,
                                clamped_pct,
                            )
                        if should_persist:
                            last_persisted_offset = cur_offset
                            last_persisted_mono = now_mono
                            dirty_progress = False
                        elif cur_offset != last_persisted_offset:
                            dirty_progress = True
                    return updated

            def _make_upload_state_file(session_key: str) -> Path:
                with self._lock:
                    if not self._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                        raise _TransferJobAborted()
                    sess_path = _upload_session_path_unlocked(session_key)
                    ensure_private_dir(sess_path.parent, mode=0o700)
                    _record_partial_locked(sess_path)
                    return sess_path

            with self._lock:
                if not self._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                    return
            used_access_token = access_token
            try:
                try:
                    sync_res = self.gateway.execute_resumable_sync(
                        provider_id=self.provider_id,
                        app_id=saved_app_id,
                        access_token=access_token,
                        direction=direction,
                        host_nas_dir=host_nas_dir,
                        cloud_path=cloud_path,
                        resume_offset_bytes=resume_offset,
                        partial_file_factory=_make_partial_file,
                        progress_callback=_on_progress,
                        upload_state_factory=_make_upload_state_file,
                        io_guard=job_io_guard,
                        conflict_policy=conflict_policy,
                    )
                except CloudProviderError as sync_exc:
                    if sync_exc.reason != "auth_expired":
                        raise
                    renewed_access = self._try_refresh_account_token(
                        expected_epoch=worker_epoch,
                        account_id=account_id,
                        app_id=saved_app_id,
                        failed_access_token=access_token,
                    )
                    if not renewed_access:
                        raise
                    used_access_token = renewed_access
                    with self._lock:
                        if not self._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                            return
                        cur_acct_retry = self._state["accounts"][account_id]
                        cur_task_retry = next(t for t in cur_acct_retry.get("tasks", []) if t["id"] == task_id)
                        retry_offset = int(cur_task_retry.get("checkpointOffsetBytes", resume_offset))
                    sync_res = self.gateway.execute_resumable_sync(
                        provider_id=self.provider_id,
                        app_id=saved_app_id,
                        access_token=renewed_access,
                        direction=direction,
                        host_nas_dir=host_nas_dir,
                        cloud_path=cloud_path,
                        resume_offset_bytes=retry_offset,
                        partial_file_factory=_make_partial_file,
                        progress_callback=_on_progress,
                        upload_state_factory=_make_upload_state_file,
                        io_guard=job_io_guard,
                        conflict_policy=conflict_policy,
                    )
                if direction == "download" and isinstance(sync_res, dict):
                    res_conflicts = int(sync_res.get("conflictCount") or 0)
                    res_skipped = int(sync_res.get("skippedCount") or 0)
                    if res_conflicts > 0 or res_skipped > 0:
                        with self._lock:
                            if (
                                int(self._state.get("sessionEpoch") or 0) == worker_epoch
                                and self._state.get("activeAccountId") == account_id
                            ):
                                cur_acct_done = self._state["accounts"].get(account_id)
                                cur_task_done = (
                                    next(
                                        (t for t in cur_acct_done.get("tasks", []) if t["id"] == task_id),
                                        None,
                                    )
                                    if isinstance(cur_acct_done, dict)
                                    else None
                                )
                                if (
                                    cur_task_done is not None
                                    and int(cur_task_done.get("runSeq", 0)) == run_seq
                                    and cur_task_done.get("status") == "completed"
                                ):
                                    notes: list[str] = []
                                    if res_conflicts > 0:
                                        notes.append(f"已保留冲突副本 {res_conflicts} 个")
                                    if res_skipped > 0:
                                        notes.append(f"已跳过本地冲突文件 {res_skipped} 个")
                                    cur_task_done["lastRunText"] = (
                                        f"刚刚完成 · {' · '.join(notes)}"
                                    )
                                    try:
                                        self._persist_locked()
                                    except (OSError, SecurityBoundaryError):
                                        pass
                if isinstance(sync_res, dict) and sync_res.get("verificationRequired"):
                    unverified_list = sync_res.get("unverifiedPaths") or []
                    with self._lock:
                        if self._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                            cur_acct = self._state["accounts"][account_id]
                            cur_task = next(t for t in cur_acct.get("tasks", []) if t["id"] == task_id)
                            cur_task["status"] = "paused"
                            cur_task["serverConfirmedCompleted"] = False
                            cur_task["lastRunText"] = (
                                f"双向同步待核实：有 {len(unverified_list)} 个文件未能确认云端内容一致，已保留原基线"
                            )
                            try:
                                self._persist_locked()
                                dirty_progress = False
                            except (OSError, SecurityBoundaryError):
                                pass
            except _TransferJobAborted:
                return
            except (CloudProviderError, SecurityBoundaryError, OSError) as exc:
                with self._lock:
                    if not self._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                        return
                    cur_acct = self._state["accounts"][account_id]
                    cur_task = next(t for t in cur_acct.get("tasks", []) if t["id"] == task_id)
                    ckpts = cur_acct.setdefault("checkpoints", {})
                    prev_ckpt = ckpts.get(task_id)
                    ledger_unflushed = (
                        job_io_guard.has_unflushed_ledger_failure()
                        or job_io_guard.has_pending_ledger_changes()
                    )
                    if ledger_unflushed:
                        cur_offset, cur_pct = self._resolve_confirmed_checkpoint_locked(
                            account_id,
                            cur_task,
                            prev_ckpt if isinstance(prev_ckpt, dict) else None,
                        )
                        cur_task["checkpointOffsetBytes"] = cur_offset
                        cur_task["percent"] = cur_pct
                    else:
                        cur_offset = int(cur_task.get("checkpointOffsetBytes", 0))
                        cur_pct = int(cur_task.get("percent", 0))
                    cur_task["status"] = "paused"
                    cur_task["serverConfirmedCompleted"] = False
                    if isinstance(exc, (CloudProviderError, SecurityBoundaryError)):
                        err_summary = exc.message
                    else:
                        err_summary = f"本地文件或存储读写异常 ({exc.strerror or type(exc).__name__})"
                    if ledger_unflushed:
                        cur_task["lastRunText"] = (
                            f"同步中断（账本落盘未确认，断点已回退至上次已保存进度）：{err_summary}"
                        )
                    else:
                        cur_task["lastRunText"] = f"同步中断已保存断点：{err_summary}"
                    self._append_task_history(
                        account_id,
                        task_id,
                        path=cloud_path if direction == "download" else nas_path,
                        direction=direction,
                        status="failed",
                        bytes_count=cur_offset,
                        reason=err_summary,
                        flush=True,
                    )
                    ckpts[task_id] = {
                        "offsetBytes": cur_offset,
                        "percent": cur_pct,
                        "savedAt": int(self.wall_clock()),
                    }
                    if isinstance(exc, CloudProviderError):
                        mapped_exc = {
                            "invalid_app_id": "app_id_invalid",
                            "auth_expired": "auth_expired",
                        }.get(exc.reason, "network_unreachable")
                        if str(cur_task.get("schedule") or "manual") in SCHEDULE_INTERVAL_SECONDS:
                            cur_task["retryOnSchedule"] = True
                        cur_live_tok = str(cur_acct.get("accessToken") or "").strip()
                        if mapped_exc != "auth_expired" or not cur_live_tok or cur_live_tok == used_access_token:
                            self._state["exceptionType"] = mapped_exc
                    elif (
                        isinstance(exc, SecurityBoundaryError)
                        and exc.code in ("DATA_POOL_NOT_READY", "TOKEN_PERSIST_FAILED")
                        and str(cur_task.get("schedule") or "manual") in SCHEDULE_INTERVAL_SECONDS
                    ):
                        cur_task["retryOnSchedule"] = True
                    elif isinstance(exc, OSError) and not isinstance(exc, SecurityBoundaryError):
                        if str(cur_task.get("schedule") or "manual") in SCHEDULE_INTERVAL_SECONDS:
                            cur_task["retryOnSchedule"] = True
                    try:
                        ckpt_file = self._account_work_dir(account_id) / "checkpoints.json"
                        _write_bounded_private_json(
                            ckpt_file,
                            cur_acct["checkpoints"],
                            max_bytes=MAX_BACKEND_STATE_JSON_BYTES,
                        )
                    except (OSError, SecurityBoundaryError):
                        pass
                    try:
                        self._persist_locked()
                        dirty_progress = False
                    except (OSError, SecurityBoundaryError):
                        cur_task["lastRunText"] = f"{cur_task['lastRunText']}（状态落盘失败，请检查存储空间）"
                _cs_log(
                    self.provider_id,
                    logging.WARNING,
                    "cloudsync_job_failed",
                    task_id=task_id,
                    direction=direction,
                    exc_type=type(exc).__name__,
                    reason=getattr(exc, "reason", None) or getattr(exc, "code", None),
                )
            except Exception as exc:
                with self._lock:
                    if not self._is_job_live_locked(worker_epoch, account_id, task_id, run_seq):
                        return
                    cur_acct = self._state["accounts"][account_id]
                    cur_task = next(t for t in cur_acct.get("tasks", []) if t["id"] == task_id)
                    ckpts = cur_acct.setdefault("checkpoints", {})
                    prev_ckpt = ckpts.get(task_id)
                    ledger_unflushed = (
                        job_io_guard.has_unflushed_ledger_failure()
                        or job_io_guard.has_pending_ledger_changes()
                    )
                    if ledger_unflushed:
                        cur_offset, cur_pct = self._resolve_confirmed_checkpoint_locked(
                            account_id,
                            cur_task,
                            prev_ckpt if isinstance(prev_ckpt, dict) else None,
                        )
                        cur_task["checkpointOffsetBytes"] = cur_offset
                        cur_task["percent"] = cur_pct
                    else:
                        cur_offset = int(cur_task.get("checkpointOffsetBytes", 0))
                        cur_pct = int(cur_task.get("percent", 0))
                    cur_task["status"] = "paused"
                    cur_task["serverConfirmedCompleted"] = False
                    if ledger_unflushed:
                        cur_task["lastRunText"] = (
                            f"同步中断（账本落盘未确认，断点已回退至上次已保存进度）：后台传输出现未预期异常 ({type(exc).__name__})"
                        )
                    else:
                        cur_task["lastRunText"] = f"同步中断已保存断点：后台传输出现未预期异常 ({type(exc).__name__})"
                    ckpts[task_id] = {
                        "offsetBytes": cur_offset,
                        "percent": cur_pct,
                        "savedAt": int(self.wall_clock()),
                    }
                    try:
                        ckpt_file = self._account_work_dir(account_id) / "checkpoints.json"
                        _write_bounded_private_json(
                            ckpt_file,
                            cur_acct["checkpoints"],
                            max_bytes=MAX_BACKEND_STATE_JSON_BYTES,
                        )
                    except (OSError, SecurityBoundaryError):
                        pass
                    try:
                        self._persist_locked()
                        dirty_progress = False
                    except (OSError, SecurityBoundaryError):
                        cur_task["lastRunText"] = f"{cur_task['lastRunText']}（状态落盘失败，请检查存储空间）"
                _cs_log(
                    self.provider_id,
                    logging.ERROR,
                    "cloudsync_job_crashed",
                    task_id=task_id,
                    direction=direction,
                    exc_type=type(exc).__name__,
                    exc_info=True,
                )
        finally:
            if dir_io_held:
                self._release_io_handle(account_id, task_id)
            with self._lock:
                self._flush_task_history_locked(account_id, task_id)
                if self._active_job_guard is job_io_guard:
                    self._active_job_guard = None
                    self._active_job_guard_key = None
                if self._active_job == job_key:
                    self._active_job = None
                    self._job_cond.notify_all()
                if dirty_progress and self._stop_event.is_set():
                    ledger_unflushed = (
                        job_io_guard.has_unflushed_ledger_failure()
                        or job_io_guard.has_pending_ledger_changes()
                    )
                    matched, _ = self._guard_unconfirmed_shutdown_checkpoint_locked(
                        worker_epoch,
                        account_id,
                        task_id,
                        run_seq,
                        ledger_unflushed=ledger_unflushed,
                    )
                    if matched:
                        try:
                            self._persist_locked()
                        except (OSError, SecurityBoundaryError):
                            pass

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            job: tuple[int, str, str, int] | None = None
            with self._lock:
                while self._job_queue:
                    cand = self._job_queue.pop(0)
                    if self._is_job_live_locked(*cand):
                        job = cand
                        self._active_job = cand
                        break
                if job is None:
                    self._wake_event.clear()
            if job is None:
                self._wake_event.wait(timeout=0.5)
                continue
            try:
                self._execute_transfer_job(*job)
            except Exception as exc:
                _cs_log(
                    self.provider_id,
                    logging.ERROR,
                    "cloudsync_worker_error",
                    exc_type=type(exc).__name__,
                    exc_info=True,
                )
            finally:
                with self._lock:
                    if self._active_job == job:
                        self._active_job = None
                        self._job_cond.notify_all()

    def _scheduler_loop(self) -> None:
        while not self._stop_event.wait(timeout=self._scheduler_poll_sec):
            try:
                self.tick_scheduler()
            except Exception as exc:
                _cs_log(
                    self.provider_id,
                    logging.ERROR,
                    "cloudsync_scheduler_error",
                    exc_type=type(exc).__name__,
                )

    def mutate_task(
        self,
        *,
        task_id: str,
        action: str,
        expected_account_id: str | None = None,
        expected_session_epoch: int | None = None,
        require_expected_identity: bool = False,
    ) -> dict[str, Any]:
        if action not in ("pause", "resume", "run_now", "delete"):
            raise SecurityBoundaryError(
                "INVALID_TASK_ACTION",
                "不支持的任务操作意图",
                int(HTTPStatus.BAD_REQUEST),
            )
        cleaned_expected_acct, checked_expected_epoch = self._validate_expected_identity_args(
            expected_account_id,
            expected_session_epoch,
            require=require_expected_identity,
        )
        if action == "pause":
            with self._lifecycle_lock:
                pausing_key: tuple[str, str] | None = None
                with self._lock:
                    active_id = self._state.get("activeAccountId")
                    if not isinstance(active_id, str) or active_id not in self._state["accounts"]:
                        raise SecurityBoundaryError(
                            "ACCOUNT_NOT_CONNECTED",
                            "当前无已连接账号",
                            int(HTTPStatus.CONFLICT),
                        )
                    self._assert_expected_identity_locked(
                        active_id=active_id,
                        expected_account_id=cleaned_expected_acct,
                        expected_session_epoch=checked_expected_epoch,
                        require=require_expected_identity,
                        action_hint="操作任务",
                    )
                    acct = self._state["accounts"][active_id]
                    if acct.get("cleanupPendingArtifacts") or acct.get("schedulerFrozen"):
                        raise SecurityBoundaryError(
                            "CLEANUP_INCOMPLETE_LOCKED",
                            "当前账号正在等待继续清理未完成缓存或切换状态，暂不能操作同步任务",
                            int(HTTPStatus.CONFLICT),
                        )
                    tasks: list[dict[str, Any]] = acct.get("tasks", [])
                    task = next((t for t in tasks if t["id"] == task_id and t["accountId"] == active_id), None)
                    if task is None:
                        raise SecurityBoundaryError(
                            "TASK_NOT_FOUND",
                            "未找到属于当前活跃账号的指定任务",
                            int(HTTPStatus.NOT_FOUND),
                        )
                    if task.get("serverConfirmedCompleted"):
                        raise SecurityBoundaryError(
                            "TASK_ALREADY_COMPLETED",
                            "已完成同步校验的任务不可暂停",
                            int(HTTPStatus.CONFLICT),
                        )
                    pausing_key = (active_id, task_id)
                    self._pausing_tasks.add(pausing_key)
                try:
                    # With pausing_key set, the worker can no longer advance checkpointOffsetBytes
                    # or start new transfer I/O, while this final flush still commits already-recorded
                    # ledger ops under the active runSeq before fencing.
                    flush_ok = self._flush_active_ledger_unlocked(
                        account_id=pausing_key[0],
                        task_id=task_id,
                        allow_pausing=True,
                    )
                    with self._lock:
                        acct = self._state["accounts"][pausing_key[0]]
                        task = next((t for t in acct.get("tasks", []) if t["id"] == task_id), None)
                        if task is None:
                            raise SecurityBoundaryError(
                                "TASK_NOT_FOUND",
                                "未找到属于当前活跃账号的指定任务",
                                int(HTTPStatus.NOT_FOUND),
                            )
                        if task.get("serverConfirmedCompleted"):
                            raise SecurityBoundaryError(
                                "TASK_ALREADY_COMPLETED",
                                "已完成同步校验的任务不可暂停",
                                int(HTTPStatus.CONFLICT),
                            )
                        prev_task = copy.deepcopy(task)
                        prev_queue = list(self._job_queue)
                        ckpts = acct.setdefault("checkpoints", {})
                        had_ckpt = task_id in ckpts
                        prev_ckpt = copy.deepcopy(ckpts.get(task_id)) if had_ckpt else None
                        if flush_ok:
                            save_offset = int(task.get("checkpointOffsetBytes", 0))
                            save_pct = int(task.get("percent", 0))
                            last_run_text = "已手动暂停 · 断点已保存"
                            self._confirmed_checkpoint_progress[pausing_key] = (
                                int(task.get("runSeq", 0)),
                                save_offset,
                                save_pct,
                            )
                        else:
                            save_offset, save_pct = self._resolve_confirmed_checkpoint_locked(
                                pausing_key[0], task, prev_ckpt
                            )
                            task["checkpointOffsetBytes"] = save_offset
                            task["percent"] = save_pct
                            last_run_text = "已手动暂停 · 账本落盘未确认，断点已回退至上次已保存进度"
                        task.pop("interruptedByRestart", None)
                        task.pop("retryOnSchedule", None)
                        task.pop("scheduleSuspendedOnLogout", None)
                        task.pop("wasQueuedBeforeLogout", None)
                        task["runSeq"] = int(task.get("runSeq", 0)) + 1
                        task["status"] = "paused"
                        task["lastRunText"] = last_run_text
                        self._job_queue = [
                            j for j in self._job_queue if not (j[1] == pausing_key[0] and j[2] == task_id)
                        ]
                        ckpts[task_id] = {
                            "offsetBytes": save_offset,
                            "percent": save_pct,
                            "savedAt": int(self.wall_clock()),
                        }
                        try:
                            self._persist_locked()
                        except Exception:
                            task.clear()
                            task.update(prev_task)
                            self._job_queue = prev_queue
                            if had_ckpt:
                                ckpts[task_id] = prev_ckpt
                            else:
                                ckpts.pop(task_id, None)
                            raise
                        return {"ok": True, "task": self._public_task_view(task)}
                finally:
                    if pausing_key is not None:
                        with self._lock:
                            self._pausing_tasks.discard(pausing_key)
        with self._lifecycle_lock, self._lock:
            active_id = self._state.get("activeAccountId")
            if not isinstance(active_id, str) or active_id not in self._state["accounts"]:
                raise SecurityBoundaryError(
                    "ACCOUNT_NOT_CONNECTED",
                    "当前无已连接账号",
                    int(HTTPStatus.CONFLICT),
                )
            self._assert_expected_identity_locked(
                active_id=active_id,
                expected_account_id=cleaned_expected_acct,
                expected_session_epoch=checked_expected_epoch,
                require=require_expected_identity,
                action_hint="操作任务",
            )
            acct = self._state["accounts"][active_id]
            if acct.get("cleanupPendingArtifacts") or acct.get("schedulerFrozen"):
                raise SecurityBoundaryError(
                    "CLEANUP_INCOMPLETE_LOCKED",
                    "当前账号正在等待继续清理未完成缓存或切换状态，暂不能操作同步任务",
                    int(HTTPStatus.CONFLICT),
                )
            tasks: list[dict[str, Any]] = acct.get("tasks", [])
            task = next((t for t in tasks if t["id"] == task_id and t["accountId"] == active_id), None)
            if task is None:
                raise SecurityBoundaryError(
                    "TASK_NOT_FOUND",
                    "未找到属于当前活跃账号的指定任务",
                    int(HTTPStatus.NOT_FOUND),
                )
            if action == "delete":
                prev_task = copy.deepcopy(task)
                removed_task_jobs = [
                    j for j in self._job_queue if j[1] == active_id and j[2] == task_id
                ]
                task["runSeq"] = int(task.get("runSeq", 0)) + 1
                task["status"] = "paused"
                self._job_queue = [
                    j for j in self._job_queue if not (j[1] == active_id and j[2] == task_id)
                ]
                if not self._wait_for_task_io_quiescence_locked(active_id, task_id):
                    task.clear()
                    task.update(prev_task)
                    for j in removed_task_jobs:
                        if j not in self._job_queue:
                            self._job_queue.append(j)
                    self._reconcile_restored_jobs_locked(only_task_id=task_id)
                    raise SecurityBoundaryError(
                        "TASK_IO_BUSY",
                        "该任务当前仍有正在写入磁盘的传输句柄未能停止，请稍后重试删除",
                        int(HTTPStatus.CONFLICT),
                    )
                acct = self._state["accounts"].get(active_id)
                if not isinstance(acct, dict):
                    return {"ok": True, "deletedTaskId": task_id}
                cur_tasks: list[dict[str, Any]] = acct.get("tasks", [])
                cur_task = next((t for t in cur_tasks if t["id"] == task_id), task)
                prev_tasks = list(cur_tasks)
                prev_ckpts = copy.deepcopy(acct.get("checkpoints") or {})
                prev_deferred = list(acct.get("deferredPartialCleanup") or [])
                pool_ready = self.sandbox.is_pool_ready()
                self._reclaim_deferred_partials_locked(acct, pool_ready=pool_ready)
                deferred = list(acct.get("deferredPartialCleanup") or [])
                online_removals: list[Path] = []
                for raw_p in list(cur_task.get("partialArtifacts") or []):
                    p_obj = Path(raw_p)
                    if self._is_pool_path(p_obj) and not pool_ready:
                        if raw_p not in deferred:
                            deferred.append(raw_p)
                    else:
                        online_removals.append(p_obj)
                acct["deferredPartialCleanup"] = deferred
                acct["tasks"] = [t for t in cur_tasks if t["id"] != task_id]
                acct.get("checkpoints", {}).pop(task_id, None)
                try:
                    self._persist_locked()
                except Exception:
                    cur_task.clear()
                    cur_task.update(prev_task)
                    acct["tasks"] = prev_tasks
                    acct["checkpoints"] = prev_ckpts
                    acct["deferredPartialCleanup"] = prev_deferred
                    for j in removed_task_jobs:
                        if j not in self._job_queue:
                            self._job_queue.append(j)
                    self._reconcile_restored_jobs_locked(only_task_id=task_id)
                    raise
                post_deferred = list(acct.get("deferredPartialCleanup") or [])
                for p_obj in online_removals:
                    try:
                        self._safe_remove_partial_artifact(p_obj, check_exists=True)
                    except OSError:
                        p_str = str(p_obj)
                        if p_str not in post_deferred:
                            post_deferred.append(p_str)
                if post_deferred != list(acct.get("deferredPartialCleanup") or []):
                    acct["deferredPartialCleanup"] = post_deferred
                    try:
                        self._persist_locked()
                    except (OSError, SecurityBoundaryError):
                        pass
                acct_dir = self.state_dir / "accounts" / self._account_storage_slug(active_id)
                cleanup_failures: list[str] = []
                partials_dir = acct_dir / "partials"
                if partials_dir.is_dir() and not partials_dir.is_symlink():
                    for sp in partials_dir.glob(f"{task_id}-*.upload-session.json"):
                        try:
                            self._safe_remove_partial_artifact(sp, check_exists=True)
                        except OSError:
                            cleanup_failures.append(str(sp))
                manifests_dir = acct_dir / "manifests"
                if manifests_dir.is_dir() and not manifests_dir.is_symlink():
                    for mf in manifests_dir.glob(f"{task_id}-*.manifest.json"):
                        try:
                            self._safe_remove_partial_artifact(mf, check_exists=True)
                        except OSError:
                            cleanup_failures.append(str(mf))
                self._discard_task_history_buffer_locked(active_id, task_id)
                for extra_file in (
                    self._task_history_path(active_id, task_id),
                    self._task_baseline_path(active_id, task_id),
                ):
                    if extra_file.exists() or extra_file.is_symlink():
                        try:
                            self._safe_remove_partial_artifact(extra_file, check_exists=True)
                        except OSError:
                            cleanup_failures.append(str(extra_file))
                if cleanup_failures:
                    deferred_after = list(acct.get("deferredPartialCleanup") or [])
                    changed = False
                    for cf in cleanup_failures:
                        if cf not in deferred_after:
                            deferred_after.append(cf)
                            changed = True
                    if changed:
                        acct["deferredPartialCleanup"] = deferred_after
                        try:
                            self._persist_locked()
                        except (OSError, SecurityBoundaryError):
                            pass
                return {"ok": True, "deletedTaskId": task_id}
            if action in ("resume", "run_now"):
                if action == "resume" and task.get("serverConfirmedCompleted"):
                    raise SecurityBoundaryError(
                        "TASK_ALREADY_COMPLETED",
                        "已完成同步校验的任务不可恢复续传，请改用立即运行",
                        int(HTTPStatus.CONFLICT),
                    )
                if action == "resume" and task.get("status") in ("transferring", "confirming"):
                    cur_job_key = (
                        int(self._state["sessionEpoch"]),
                        active_id,
                        task_id,
                        int(task.get("runSeq", 0)),
                    )
                    if self._active_job == cur_job_key or any(j == cur_job_key for j in self._job_queue):
                        return {"ok": True, "task": self._public_task_view(task)}
                prev_task = copy.deepcopy(task)
                ckpts = acct.setdefault("checkpoints", {})
                had_ckpt = task_id in ckpts
                prev_ckpt = copy.deepcopy(ckpts.get(task_id)) if had_ckpt else None
                job_item = self._prepare_task_enqueue_locked(
                    active_id,
                    acct,
                    task,
                    reset_if_completed=(action == "run_now"),
                )
                try:
                    self._persist_locked()
                except Exception:
                    task.clear()
                    task.update(prev_task)
                    if had_ckpt:
                        ckpts[task_id] = prev_ckpt
                    else:
                        ckpts.pop(task_id, None)
                    raise
                self._job_queue.append(job_item)
                self._wake_event.set()
            return {"ok": True, "task": self._public_task_view(task)}

    def logout_active_account(
        self,
        *,
        wipe_local_data: bool = False,
        expected_account_id: str | None = None,
        expected_session_epoch: int | None = None,
        require_expected_identity: bool = False,
    ) -> dict[str, Any]:
        """Execute Level-1 (pause & save checkpoints) or Level-2 (wipe account metadata & partials) logout."""
        if type(wipe_local_data) is not bool:
            raise SecurityBoundaryError(
                "INVALID_BOOLEAN",
                "wipeLocalData 参数必须为严格的 JSON 布尔值 (true/false)",
                int(HTTPStatus.BAD_REQUEST),
            )
        cleaned_expected_acct, checked_expected_epoch = self._validate_expected_identity_args(
            expected_account_id,
            expected_session_epoch,
            require=require_expected_identity,
        )
        evict_qr_token = ""
        try:
            pause_ctx = (
                self._pause_active_account_and_flush_under_lifecycle_lock()
                if not wipe_local_data
                else contextlib.nullcontext(True)
            )
            with self._lifecycle_lock, pause_ctx as flush_ok, self._lock:
                active_id = self._state.get("activeAccountId")
                if not isinstance(active_id, str) or active_id not in self._state["accounts"]:
                    if cleaned_expected_acct is not None or checked_expected_epoch is not None:
                        raise SecurityBoundaryError(
                            "ACCOUNT_NOT_CONNECTED",
                            "当前无已连接账号或账号已退出，请刷新页面核对",
                            int(HTTPStatus.CONFLICT),
                        )
                    return {
                        **self.get_status(),
                        "alreadyLoggedOut": True,
                    }
                self._assert_expected_identity_locked(
                    active_id=active_id,
                    expected_account_id=cleaned_expected_acct,
                    expected_session_epoch=checked_expected_epoch,
                    require=require_expected_identity,
                    action_hint="执行退出或清理",
                )

                acct = self._state["accounts"][active_id]
                if not wipe_local_data:
                    snapshot_before = copy.deepcopy(self._state)
                    prev_queue = list(self._job_queue)
                    try:
                        self._fence_and_quiesce_account_locked(active_id)
                        self._pause_and_checkpoint_account_locked(
                            active_id,
                            bump_run_seq=False,
                            ledger_flush_confirmed=flush_ok,
                        )
                        acct = self._state["accounts"][active_id]
                        acct["accessToken"] = ""
                        acct["refreshToken"] = ""
                        self._transfer_pending_cleanup_to_deferred_locked(active_id, acct)
                        self._state["activeAccountId"] = None
                        self._state["pendingQr"] = None
                        self._state["exceptionType"] = None
                        self._persist_locked()
                    except Exception as exc:
                        self._state = snapshot_before
                        self._job_queue = prev_queue
                        self._reconcile_restored_jobs_locked()
                        raise SecurityBoundaryError(
                            "pause_failed",
                            "暂停任务或保存断点失败，账号仍保持已连接状态。",
                            int(HTTPStatus.CONFLICT),
                        ) from exc
                    old_pending = snapshot_before.get("pendingQr")
                    if isinstance(old_pending, dict):
                        evict_qr_token = str(old_pending.get("qrCodeToken") or "")
                    _cs_log(
                        self.provider_id,
                        logging.INFO,
                        "cloudsync_account_unbound",
                        account_id=active_id,
                        wipe_local_data=False,
                        persist=True,
                    )
                    return self.get_status()

                # Level 2: Fence off all queued & in-flight transfer jobs for this account under lock BEFORE deleting artifacts
                acct_snapshot = copy.deepcopy(acct)
                prev_epoch = int(self._state["sessionEpoch"])
                prev_queue = list(self._job_queue)
                prev_active = self._state.get("activeAccountId")
                prev_qr = self._state.get("pendingQr")
                prev_exc = self._state.get("exceptionType")

                acct["schedulerFrozen"] = True
                self._state["sessionEpoch"] = prev_epoch + 1
                for task in acct.get("tasks") or []:
                    task["runSeq"] = int(task.get("runSeq", 0)) + 1
                    if not task.get("serverConfirmedCompleted"):
                        task["status"] = "paused"
                self._job_queue = [j for j in self._job_queue if j[1] != active_id]

                self._discard_task_history_buffer_locked(active_id)
                completed_summary = self._collect_completed_paths(acct)
                acct["completedPaths"] = completed_summary

                if not self._wait_for_account_io_quiescence_locked(active_id):
                    pool_ready = self.sandbox.is_pool_ready()
                    pending = self._collect_account_wipe_candidates_locked(active_id, acct, pool_ready=pool_ready)
                    acct["cleanupPendingArtifacts"] = pending or [
                        str(self.state_dir / "accounts" / self._account_storage_slug(active_id))
                    ]
                    try:
                        self._persist_locked()
                    except Exception:
                        acct.clear()
                        acct.update(acct_snapshot)
                        self._state["sessionEpoch"] = prev_epoch
                        self._job_queue = prev_queue
                        self._reconcile_restored_jobs_locked()
                        raise
                    return {
                        "ok": False,
                        "logoutFailure": "cleanup_incomplete",
                        "error": "部分缓存或未完成分片尚未清理完毕，账号暂未退出。",
                        "completedPaths": completed_summary,
                        "remainingArtifactCount": len(acct["cleanupPendingArtifacts"]),
                        "sessionEpoch": int(self._state["sessionEpoch"]),
                        "activeAccountId": active_id,
                    }

                if self._state.get("activeAccountId") != active_id:
                    return {
                        **self.get_status(),
                        "alreadyLoggedOut": True,
                    }

                pool_ready = self.sandbox.is_pool_ready()
                candidate_artifacts = self._collect_account_wipe_candidates_locked(
                    active_id, acct, pool_ready=pool_ready
                )
                dir_candidates: list[Path] = []
                failed_artifacts: list[str] = []
                for artifact_str in candidate_artifacts:
                    artifact_path = Path(artifact_str)
                    if self._is_pool_path(artifact_path):
                        if not pool_ready:
                            failed_artifacts.append(artifact_str)
                            continue
                        try:
                            if not self._verify_pool_artifact_parent_chain(artifact_path):
                                continue
                        except OSError:
                            failed_artifacts.append(artifact_str)
                            continue
                    if artifact_path.is_dir() and not artifact_path.is_symlink():
                        dir_candidates.append(artifact_path)
                        continue
                    try:
                        self._safe_remove_partial_artifact(artifact_path, check_exists=True)
                    except OSError:
                        failed_artifacts.append(artifact_str)
                for dir_path in dir_candidates:
                    if any(Path(f) == dir_path or dir_path in Path(f).parents for f in failed_artifacts):
                        failed_artifacts.append(str(dir_path))
                        continue
                    try:
                        self._remove_managed_dir(dir_path)
                    except OSError:
                        failed_artifacts.append(str(dir_path))

                if failed_artifacts:
                    # Keep activeAccountId bound so user can click "继续清理" (`continue_cleanup`) for the same account!
                    acct["cleanupPendingArtifacts"] = failed_artifacts
                    acct["deferredPartialCleanup"] = []
                    try:
                        self._persist_locked()
                    except Exception:
                        acct.clear()
                        acct.update(acct_snapshot)
                        self._state["sessionEpoch"] = prev_epoch
                        self._job_queue = prev_queue
                        self._reconcile_restored_jobs_locked()
                        raise
                    return {
                        "ok": False,
                        "logoutFailure": "cleanup_incomplete",
                        "error": "部分缓存或未完成分片尚未清理完毕，账号暂未退出。",
                        "completedPaths": completed_summary,
                        "remainingArtifactCount": len(failed_artifacts),
                        "sessionEpoch": int(self._state["sessionEpoch"]),
                        "activeAccountId": active_id,
                    }

                # All managed partials and caches deleted -> clear account metadata while keeping completedPaths summary & savedAppId
                acct["tasks"] = []
                acct["checkpoints"] = {}
                acct["directoryCache"] = {}
                acct["incrementalManifest"] = {}
                acct["logs"] = []
                acct["cleanupPendingArtifacts"] = []
                acct["deferredPartialCleanup"] = []
                acct["accessToken"] = ""
                acct["refreshToken"] = ""
                self._state["activeAccountId"] = None
                self._state["pendingQr"] = None
                self._state["exceptionType"] = None
                try:
                    self._persist_locked()
                except Exception:
                    acct.clear()
                    acct.update(acct_snapshot)
                    self._state["sessionEpoch"] = prev_epoch
                    self._job_queue = prev_queue
                    self._state["activeAccountId"] = prev_active
                    self._state["pendingQr"] = prev_qr
                    self._state["exceptionType"] = prev_exc
                    self._reconcile_restored_jobs_locked()
                    raise
                if isinstance(prev_qr, dict):
                    evict_qr_token = str(prev_qr.get("qrCodeToken") or "")
                _cs_log(
                    self.provider_id,
                    logging.INFO,
                    "cloudsync_account_unbound",
                    account_id=active_id,
                    wipe_local_data=True,
                    persist=True,
                )
                return {
                    **self.get_status(),
                    "completedPaths": completed_summary,
                }
        finally:
            if evict_qr_token:
                self._evict_gateway_qr_meta(evict_qr_token)


# CloudSync is vendored without hub.deploy. Probe the installer's existing lock
# only at service startup, while the previous plugin may still be restored.
_HUB_DEPLOY_LOCK = Path("/run/lock/xiaomi-plugin-hub-deploy.lock")


def _hub_deploy_in_progress() -> bool:
    if os.name != "posix":
        return False
    import fcntl

    try:
        with _open_regular_file_rb(_HUB_DEPLOY_LOCK) as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except FileNotFoundError:
        return False
    except BlockingIOError:
        return True
    return False


class CloudSyncHTTPServer(ZeroTrustPluginHTTPServer):
    """Zero-trust HTTP/Unix-socket server for 115sync or aliyundrivesync."""

    def __init__(
        self,
        address: tuple[str, int] | str | Path,
        *,
        backend: CloudSyncBackend,
        ui_dir: Path | None = None,
        user_id: str = "u10001",
        admin_users: set[str] | None = None,
        dev: bool = False,
        trusted_proxy: bool | None = None,
        proxy_token: str | None = None,
        cgi_proxy_token: str | None = None,
        socket_group: str | int | None = None,
        require_account_header: bool = False,
        health_only: bool = False,
        default_dedicated_socket: str | Path | None = None,
        defer_workers: bool = False,
        install_state: Path | None = None,
    ) -> None:
        self._install_state = install_state
        self.backend = backend
        self._defer_workers = defer_workers
        pid = backend.provider_id
        hdr_name = "X-115sync-Session" if pid == "115sync" else "X-Aliyundrivesync-Session"
        super().__init__(
            address,
            CloudSyncRequestHandler,
            plugin_id=pid,
            ui_key=pid,
            cookie_name=f"xiaomi_{pid}_session",
            session_header_name=hdr_name,
            state_dir=backend.state_dir,
            ui_dir=ui_dir,
            user_id=user_id,
            admin_users=admin_users,
            dev=dev,
            trusted_proxy=trusted_proxy,
            proxy_token=proxy_token,
            cgi_proxy_token=cgi_proxy_token,
            socket_group=socket_group,
            require_account_header=require_account_header,
            health_only=health_only,
            health_paths=("/healthz", "/api/status"),
            default_dedicated_socket=default_dedicated_socket,
            update_readiness_provider=(None if health_only else backend.update_readiness),
        )

    def service_actions(self) -> None:
        super().service_actions()
        # Hub probes health before committing an install. Keep serving the probe,
        # but don't let a due task write a journal that a rollback cannot read.
        if self._defer_workers and not _hub_deploy_in_progress():
            self._defer_workers = False
            if self._install_state is not None:
                # A failed rollback may release the lock without stopping this process.
                # Only a published journal-capable installation may dispatch transfers.
                try:
                    state = read_private_json(self._install_state)
                except (OSError, SecurityBoundaryError):
                    state = None
                manifest = state.get("manifest") if isinstance(state, dict) and state.get("managed") is True else None
                if (not isinstance(manifest, dict) or manifest.get("id") != self.backend.provider_id
                        or manifest.get("dataVersion") != 2):
                    _cs_log(self.backend.provider_id, logging.WARNING, "cloudsync_install_not_published")
                    return
            self.backend.start_background_workers()


class CloudSyncRequestHandler(ZeroTrustPluginRequestHandler):
    @property
    def cs_server(self) -> CloudSyncHTTPServer:
        return self.server  # type: ignore[return-value]

    @staticmethod
    def _opt_str(body: dict[str, Any], key: str, *, default: str = "") -> str:
        if key not in body or body[key] is None:
            return default
        val = body[key]
        if not isinstance(val, str):
            raise SecurityBoundaryError("INVALID_FIELD_TYPE", f"字段 {key} 必须为字符串", int(HTTPStatus.BAD_REQUEST))
        return val

    @staticmethod
    def _req_expected_identity(body: dict[str, Any]) -> tuple[str, int]:
        if "expectedAccountId" not in body or body["expectedAccountId"] is None:
            raise SecurityBoundaryError(
                "MISSING_EXPECTED_ACCOUNT",
                "请求必须携带目标云盘账号标识 expectedAccountId",
                int(HTTPStatus.BAD_REQUEST),
            )
        raw_acct = body["expectedAccountId"]
        if not isinstance(raw_acct, str):
            raise SecurityBoundaryError(
                "INVALID_FIELD_TYPE",
                "字段 expectedAccountId 必须为字符串",
                int(HTTPStatus.BAD_REQUEST),
            )
        cleaned_acct = raw_acct.strip()
        if not cleaned_acct:
            raise SecurityBoundaryError(
                "MISSING_EXPECTED_ACCOUNT",
                "字段 expectedAccountId 不能为空",
                int(HTTPStatus.BAD_REQUEST),
            )
        if "expectedSessionEpoch" not in body or body["expectedSessionEpoch"] is None:
            raise SecurityBoundaryError(
                "MISSING_EXPECTED_SESSION_EPOCH",
                "请求必须携带目标账号会话序号 expectedSessionEpoch",
                int(HTTPStatus.BAD_REQUEST),
            )
        raw_epoch = body["expectedSessionEpoch"]
        if type(raw_epoch) is not int or raw_epoch < 1:
            raise SecurityBoundaryError(
                "INVALID_FIELD_TYPE",
                "字段 expectedSessionEpoch 必须为正整数",
                int(HTTPStatus.BAD_REQUEST),
            )
        return cleaned_acct, raw_epoch

    def handle_api_get(self, base_prefix: str, sub_path: str, query: str) -> None:
        if sub_path == "/api/status":
            if not self._require_auth(mutate=False):
                return
            self._send_json(HTTPStatus.OK, self.cs_server.backend.get_status())
            return
        if sub_path == "/api/auth/reconcile":
            if not self._require_auth(mutate=False):
                return
            st = self.cs_server.backend.get_status()
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "reconciliationStatus": st["reconciliationStatus"],
                    "cleanupIncomplete": st["cleanupIncomplete"],
                    "phase": st["phase"],
                    "sessionEpoch": st["sessionEpoch"],
                    "activeAccount": st["activeAccount"],
                },
            )
            return
        if sub_path == "/api/tasks":
            if not self._require_auth(mutate=False):
                return
            st = self.cs_server.backend.get_status()
            self._send_json(HTTPStatus.OK, {"ok": True, "tasks": st["tasks"]})
            return
        if sub_path == "/api/tasks/history":
            if not self._require_auth(mutate=False):
                return
            params = urllib.parse.parse_qs(query)
            task_id_val = params.get("taskId", [""])[0].strip()
            raw_page = params.get("page", ["1"])[0].strip()
            raw_page_size = params.get("pageSize", ["20"])[0].strip()
            status_val = params.get("status", [""])[0].strip()
            try:
                page_num = int(raw_page) if raw_page else 1
                page_size_num = int(raw_page_size) if raw_page_size else 20
            except ValueError as exc:
                raise SecurityBoundaryError(
                    "INVALID_PAGINATION",
                    "分页参数 page 和 pageSize 必须为整数",
                    int(HTTPStatus.BAD_REQUEST),
                ) from exc
            res = self.cs_server.backend.get_task_history(
                task_id=task_id_val,
                page=page_num,
                page_size=page_size_num,
                status_filter=status_val,
            )
            self._send_json(HTTPStatus.OK, res)
            return
        if sub_path == "/api/directories":
            if not self._require_auth(mutate=False):
                return
            params = urllib.parse.parse_qs(query)
            parent = params.get("parent", [""])[0]
            dirs = self.cs_server.backend.sandbox.list_directories(parent)
            self._send_json(HTTPStatus.OK, {"ok": True, "directories": dirs})
            return
        super().handle_api_get(base_prefix, sub_path, query)

    def _read_optional_empty_json_object(self, *, max_bytes: int = 4096) -> None:
        if self._header_values("Transfer-Encoding"):
            self.close_connection = True
            raise SecurityBoundaryError(
                "INVALID_CONTENT_LENGTH",
                "不支持分块传输请求体",
                int(HTTPStatus.BAD_REQUEST),
            )
        cl_values = self._header_values("Content-Length")
        if len(cl_values) > 1:
            self.close_connection = True
            raise SecurityBoundaryError(
                "INVALID_CONTENT_LENGTH",
                "请求长度头重复",
                int(HTTPStatus.BAD_REQUEST),
            )
        if not cl_values:
            return
        raw_cl = cl_values[0].strip()
        if not raw_cl or not raw_cl.isascii() or not raw_cl.isdigit():
            self.close_connection = True
            raise SecurityBoundaryError(
                "INVALID_CONTENT_LENGTH",
                "请求长度头格式无效",
                int(HTTPStatus.BAD_REQUEST),
            )
        content_len = int(raw_cl)
        if content_len > max_bytes:
            self._drain_small_request_body(max_bytes=65536)
            self.close_connection = True
            raise SecurityBoundaryError(
                "PAYLOAD_OUT_OF_BOUNDS",
                f"请求体大小不得超过 {max_bytes} 字节",
                int(HTTPStatus.BAD_REQUEST),
            )
        if content_len > 0:
            self._read_json_object(max_bytes=max_bytes, allowed_keys=set())

    def handle_api_post(self, base_prefix: str, sub_path: str) -> None:
        if sub_path == "/api/appid/verify":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(allowed_keys={"appId"})
            res = self.cs_server.backend.verify_and_save_app_id(self._opt_str(body, "appId"))
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/auth/qr/start":
            if not self._require_auth(mutate=True):
                return
            self._read_optional_empty_json_object()
            res = self.cs_server.backend.start_qr_session()
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/auth/qr/poll":
            if not self._require_auth(mutate=True):
                return
            self._read_optional_empty_json_object()
            res = self.cs_server.backend.poll_qr_session()
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/auth/health-check":
            if not self._require_auth(mutate=True):
                return
            self._read_optional_empty_json_object()
            res = self.cs_server.backend.check_connection_health()
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path in ("/api/auth/logout", "/api/auth/unbind"):
            body_preview_wipe = False
            # Authenticate before reading body
            if not self._require_auth(mutate=True):
                return
            if self._header_values("Transfer-Encoding"):
                self.close_connection = True
                raise SecurityBoundaryError(
                    "INVALID_CONTENT_LENGTH",
                    "不支持分块传输请求体",
                    int(HTTPStatus.BAD_REQUEST),
                )
            cl_values = self._header_values("Content-Length")
            if len(cl_values) > 1:
                self.close_connection = True
                raise SecurityBoundaryError(
                    "INVALID_CONTENT_LENGTH",
                    "请求长度头重复",
                    int(HTTPStatus.BAD_REQUEST),
                )
            raw_cl = cl_values[0].strip() if cl_values else "0"
            if not raw_cl or not raw_cl.isascii() or not raw_cl.isdigit():
                self.close_connection = True
                raise SecurityBoundaryError(
                    "INVALID_CONTENT_LENGTH",
                    "请求长度头无效",
                    int(HTTPStatus.BAD_REQUEST),
                )
            content_len = int(raw_cl)
            if content_len == 0:
                raise SecurityBoundaryError(
                    "MISSING_EXPECTED_ACCOUNT",
                    "请求必须携带目标云盘账号标识 expectedAccountId",
                    int(HTTPStatus.BAD_REQUEST),
                )
            body = self._read_json_object(
                allowed_keys={"wipeLocalData", "actionType", "expectedAccountId", "expectedSessionEpoch"}
            )
            if "wipeLocalData" in body:
                raw_wipe = body["wipeLocalData"]
                if type(raw_wipe) is not bool:
                    raise SecurityBoundaryError(
                        "INVALID_BOOLEAN",
                        "wipeLocalData 参数必须为严格的 JSON 布尔值 (true/false)",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                body_preview_wipe = raw_wipe
            if "actionType" in body:
                raw_action = body["actionType"]
                if not isinstance(raw_action, str) or raw_action not in ("", "logout", "continue_cleanup"):
                    raise SecurityBoundaryError(
                        "INVALID_ACTION_TYPE",
                        "actionType 参数无效",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                if raw_action == "continue_cleanup":
                    if "wipeLocalData" in body and body["wipeLocalData"] is False:
                        raise SecurityBoundaryError(
                            "CONFLICTING_LOGOUT_INTENT",
                            "continue_cleanup 仅可用于继续执行清理并退出，不能与 wipeLocalData=false 同时指定",
                            int(HTTPStatus.BAD_REQUEST),
                        )
                    body_preview_wipe = True
            expected_acct, expected_epoch = self._req_expected_identity(body)
            try:
                res = self.cs_server.backend.logout_active_account(
                    wipe_local_data=body_preview_wipe,
                    expected_account_id=expected_acct,
                    expected_session_epoch=expected_epoch,
                    require_expected_identity=True,
                )
            except SecurityBoundaryError as exc:
                self._send_json(
                    exc.status,
                    {"ok": False, "logoutFailure": exc.code, "errorCode": exc.code, "error": exc.message},
                )
                return
            if res.get("ok") is False:
                self._send_json(HTTPStatus.CONFLICT, res)
                return
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/directories/mkdir":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(allowed_keys={"parentPath", "name"})
            parent = (
                self._opt_str(body, "parentPath")
                or self.cs_server.backend.sandbox.default_logical_root
            )
            created, dirs = self.cs_server.backend.create_nas_subdirectory(
                parent_path=parent,
                name=self._opt_str(body, "name"),
            )
            self._send_json(HTTPStatus.OK, {"ok": True, "path": created, "directories": dirs})
            return

        if sub_path == "/api/tasks":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                allowed_keys={
                    "name",
                    "direction",
                    "nasPath",
                    "cloudPath",
                    "schedule",
                    "filters",
                    "uploadLimitKbps",
                    "downloadLimitKbps",
                    "conflictPolicy",
                    "expectedAccountId",
                    "expectedSessionEpoch",
                }
            )
            expected_acct, expected_epoch = self._req_expected_identity(body)
            raw_conflict_policy = body.get("conflictPolicy") if "conflictPolicy" in body else None
            task = self.cs_server.backend.create_task(
                name=self._opt_str(body, "name"),
                direction=self._opt_str(body, "direction", default="upload"),
                nas_path=self._opt_str(body, "nasPath"),
                cloud_path=self._opt_str(body, "cloudPath"),
                schedule=self._opt_str(body, "schedule", default="6h"),
                filters=body.get("filters"),
                upload_limit_kbps=body.get("uploadLimitKbps", 0),
                download_limit_kbps=body.get("downloadLimitKbps", 0),
                conflict_policy=raw_conflict_policy,
                expected_account_id=expected_acct,
                expected_session_epoch=expected_epoch,
                require_expected_identity=True,
            )
            self._send_json(HTTPStatus.OK, {"ok": True, "task": task})
            return

        if sub_path == "/api/tasks/update":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                allowed_keys={
                    "taskId",
                    "name",
                    "direction",
                    "nasPath",
                    "cloudPath",
                    "schedule",
                    "filters",
                    "uploadLimitKbps",
                    "downloadLimitKbps",
                    "conflictPolicy",
                    "expectedAccountId",
                    "expectedSessionEpoch",
                }
            )
            expected_acct, expected_epoch = self._req_expected_identity(body)
            res = self.cs_server.backend.update_task(
                task_id=self._opt_str(body, "taskId"),
                name=body["name"] if "name" in body else None,
                direction=body["direction"] if "direction" in body else None,
                nas_path=body["nasPath"] if "nasPath" in body else None,
                cloud_path=body["cloudPath"] if "cloudPath" in body else None,
                schedule=body["schedule"] if "schedule" in body else None,
                filters=body["filters"] if "filters" in body else None,
                upload_limit_kbps=body["uploadLimitKbps"] if "uploadLimitKbps" in body else None,
                download_limit_kbps=body["downloadLimitKbps"] if "downloadLimitKbps" in body else None,
                conflict_policy=body["conflictPolicy"] if "conflictPolicy" in body else None,
                expected_account_id=expected_acct,
                expected_session_epoch=expected_epoch,
                require_expected_identity=True,
            )
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/tasks/action":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                allowed_keys={"taskId", "action", "expectedAccountId", "expectedSessionEpoch"}
            )
            task_id_val = self._opt_str(body, "taskId")
            action_val = self._opt_str(body, "action")
            expected_acct, expected_epoch = self._req_expected_identity(body)
            res = self.cs_server.backend.mutate_task(
                task_id=task_id_val,
                action=action_val,
                expected_account_id=expected_acct,
                expected_session_epoch=expected_epoch,
                require_expected_identity=True,
            )
            self._send_json(HTTPStatus.OK, res)
            return

        super().handle_api_post(base_prefix, sub_path)


def run_cloudsync_cli(provider_id: str, default_port: int, default_socket: str, argv: list[str] | None = None) -> int:
    default_ui_slug = "115-sync" if provider_id == "115sync" else "aliyundrive-sync"
    parser = argparse.ArgumentParser(description=f"Xiaomi NAS First-Party {provider_id} Service")
    parser.add_argument("--host", default=os.environ.get("HOST", "").strip() or "127.0.0.1")
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--unix-socket", default=os.environ.get("UNIX_SOCKET", default_socket).strip())
    parser.add_argument("--socket-group", default=os.environ.get("SOCKET_GROUP", "").strip() or "www-data")
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=Path(os.environ.get("STATE_DIR", "").strip() or f"/data/backup/plugins/{provider_id}/state"),
    )
    parser.add_argument(
        "--ui-dir",
        type=Path,
        default=Path(os.environ.get("STATIC_DIR", "").strip() or f"/data/plugin/{default_ui_slug}/current/ui"),
    )
    parser.add_argument("--pool-mount", type=Path, default=Path(os.environ.get("POOL_MOUNT", "").strip() or "/nas/pool0"))
    parser.add_argument("--user-id", default=os.environ.get("NAS_USER_ID", "").strip() or "u10001")
    _raw_na = os.environ.get("NATIVE_ACCESS_FILE", "").strip()
    parser.add_argument("--native-access-file", type=Path, default=None)
    parser.add_argument("--install-state", type=Path)
    _raw_pt = os.environ.get("GATEWAY_PROXY_TOKEN_FILE", "").strip()
    parser.add_argument("--proxy-token-file", type=Path, default=Path(_raw_pt) if _raw_pt else None)
    parser.add_argument("--dev", action="store_true")
    args = parser.parse_args(argv)
    if args.port is None:
        raw_port = os.environ.get("PORT", "").strip()
        if raw_port:
            try:
                args.port = int(raw_port)
            except ValueError:
                parser.error(f"Invalid PORT environment value: {raw_port!r}")
        else:
            args.port = default_port
    if not (0 <= int(args.port) <= 65535):
        parser.error(f"Port out of range (0..65535): {args.port}")
    args.unix_socket = str(args.unix_socket or "").strip()
    os.umask(0o077)

    raw_uid = (args.user_id or "").strip() or "u10001"
    owner_uid = raw_uid if raw_uid.startswith("u") else f"u{raw_uid}"
    effective_na = (
        args.native_access_file
        if args.native_access_file is not None
        else (Path(_raw_na) if _raw_na else None)
    )
    admin_users, proxy_token = load_native_access_and_proxy_token(
        native_access_file=effective_na,
        proxy_token_file=args.proxy_token_file,
        owner_uid=owner_uid,
        optional_native_access=(args.native_access_file is None and bool(_raw_na)),
    )

    defer_workers = not args.dev and (args.install_state is not None or _hub_deploy_in_progress())
    backend = CloudSyncBackend(
        provider_id=provider_id,
        state_dir=args.state_dir,
        pool_mount=args.pool_mount,
        owner_id=owner_uid,
        require_pool_ready=True,
        require_pool_mount=not args.dev,
        start_workers=not defer_workers,
    )

    try:
        with sigterm_shutdown_context() as (stop_requested, register_active_server, dispatched_box):
            if not args.dev and args.unix_socket and hasattr(socket, "AF_UNIX"):
                unix_srv: CloudSyncHTTPServer | None = None
                health_srv: CloudSyncHTTPServer | None = None
                health_thread: threading.Thread | None = None
                health_started = False
                try:
                    unix_srv = CloudSyncHTTPServer(
                        args.unix_socket,
                        backend=backend,
                        ui_dir=args.ui_dir,
                        user_id=owner_uid,
                        admin_users=admin_users,
                        dev=False,
                        trusted_proxy=True,
                        proxy_token=None,
                        cgi_proxy_token=proxy_token,
                        socket_group=args.socket_group,
                        require_account_header=bool(admin_users is not None),
                        default_dedicated_socket=default_socket,
                        defer_workers=defer_workers,
                        install_state=args.install_state,
                    )
                    health_srv = CloudSyncHTTPServer(
                        (args.host, args.port),
                        backend=backend,
                        ui_dir=args.ui_dir,
                        user_id=owner_uid,
                        dev=False,
                        trusted_proxy=False,
                        health_only=True,
                    )
                    health_thread = threading.Thread(
                        target=health_srv.serve_forever,
                        name=f"{provider_id}-health",
                        daemon=True,
                    )
                    health_thread.start()
                    health_started = True
                    register_active_server(unix_srv)
                    if not stop_requested.is_set() or dispatched_box[0]:
                        try:
                            unix_srv.serve_forever()
                        except KeyboardInterrupt:
                            pass
                finally:
                    register_active_server(None)
                    try:
                        if unix_srv is not None:
                            unix_srv.server_close()
                    finally:
                        try:
                            if health_started and health_srv is not None:
                                health_srv.shutdown()
                        finally:
                            try:
                                if health_started and health_thread is not None:
                                    health_thread.join(timeout=2.0)
                            finally:
                                if health_srv is not None:
                                    health_srv.server_close()
                return 0

            srv: CloudSyncHTTPServer | None = None
            try:
                srv = CloudSyncHTTPServer(
                    (args.host, args.port),
                    backend=backend,
                    ui_dir=args.ui_dir,
                    user_id=owner_uid,
                    admin_users=admin_users,
                    dev=args.dev,
                    trusted_proxy=bool(args.dev),
                    proxy_token=None,
                    cgi_proxy_token=None,
                    defer_workers=defer_workers,
                    install_state=args.install_state,
                )
                register_active_server(srv)
                if not stop_requested.is_set() or dispatched_box[0]:
                    try:
                        srv.serve_forever()
                    except KeyboardInterrupt:
                        pass
            finally:
                register_active_server(None)
                if srv is not None:
                    srv.server_close()
            return 0
    finally:
        backend.close()

"""Unified read-only, allowlist-based diagnostics export for CLI and Hub Web API."""

from __future__ import annotations

import base64
import json
import os
import platform
import re
import selectors
from contextlib import closing
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any
from collections.abc import Callable

try:
    import grp
except ImportError:  # pragma: no cover - non-POSIX fallback (e.g. Windows dev tests)
    grp = None  # type: ignore[assignment]

from . import deploy as deploy_mod
from . import native_entry
from .developer_mode import DeveloperModeStore
from .docker_mount_guard import read_docker_mount_guard_status
from shared.plugin_runtime.log_utils import (HUB_CORE_LOG_FILENAMES,
                        SECRET_FIELD_PATTERN, redact_secret_fields, redact_url_queries)
from .manifest import (LEGACY_V16_MANIFEST_FALLBACKS, PLUGIN_ID_RE,
                       RESERVED_FIRST_PARTY_PROJECTION_KEYS, load_verified_catalog,
                       resolve_manifest_bridge, resolve_manifest_diagnostics,
                       resolve_manifest_logging, validate_github_mirrors, validate_manifest)
from .market_sources import DEFAULT_GITHUB_MIRROR_PREFIXES, OFFICIAL, OFFICIAL_NAME, RAW_CATALOG
from shared.plugin_runtime.security import SecurityBoundaryError, read_regular_file_bytes
from .signing import SignatureError, public_key_der_sha256, require_p256_public_key
from .version import HUB_VERSION

if TYPE_CHECKING:
    from .installer import HubInstaller

DIAGNOSTICS_SCHEMA_VERSION = 2
MAX_DIAGNOSTICS_BYTES = 512 * 1024
MAX_FULL_DIAGNOSTICS_BYTES = 16 * 1024 * 1024
MIN_LOG_WINDOW_MINUTES = 5
MAX_LOG_WINDOW_MINUTES = 180
DEFAULT_LOG_WINDOW_MINUTES = 60
MAX_LOG_FETCH_ENTRIES_PER_UNIT = 2000
MAX_FULL_LOG_FETCH_ENTRIES_PER_UNIT = 20000
MAX_LOG_MESSAGE_CHARS = 320
PER_UNIT_LOG_TIMEOUT_SEC = 2.5
TOTAL_LOG_DEADLINE_SEC = 10.0
FULL_PER_UNIT_LOG_TIMEOUT_SEC = 5.0
FULL_TOTAL_LOG_DEADLINE_SEC = 25.0
PER_PLUGIN_HEALTHZ_TIMEOUT_SEC = 1.0
TOTAL_HEALTHZ_DEADLINE_SEC = 4.0
MAX_RECENT_OPERATIONS = 10
MAX_AUTO_UPDATE_PAUSED = 10
MAX_AUTO_UPDATE_HISTORY = 5
MAX_PERSISTENT_TAIL_BYTES_PER_FILE = 256 * 1024
JOURNAL_LOG_BASE_RATIO = 0.70
_PERSISTENT_LINE_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)\s+\[([A-Z]+)\]\s+\[([a-z0-9-]+)\]\s+(.*)$"
)
_LEVEL_TO_PRIORITY: dict[str, str] = {
    "CRITICAL": "2",
    "ERROR": "3",
    "WARNING": "4",
    "WARN": "4",
    "INFO": "6",
    "DEBUG": "7",
}

HUB_CORE_DIAGNOSTIC_UNITS = frozenset({
    "xiaomi-plugin-hub.service",
    "xiaomi-plugin-hub-restore.service",
    "xiaomi-plugin-hub-update.service",
})
_LEGACY_FIRST_PARTY_UNITS = frozenset(
    str(entry["service"]) for entry in LEGACY_V16_MANIFEST_FALLBACKS.values()
)
_LEGACY_FIRST_PARTY_LOG_FILENAMES: dict[str, str] = {
    pid: str(entry["logging"]["filename"])
    for pid, entry in LEGACY_V16_MANIFEST_FALLBACKS.items()
    if entry.get("logging", {}).get("persistent") and entry.get("logging", {}).get("filename")
}

EXTERNAL_SERVICE_UNIT_RE = re.compile(r"^xmhub-[a-z0-9][a-z0-9-]{2,39}\.service$")
DEPENDENCY_DIAGNOSTIC_UNITS: dict[str, str] = {
    "nginx": "nginx.service",
    "docker": "docker.service",
    "crond": "crond.service",
}
BOOT_RESTORE_SYSLOG_TAG = "xiaomi-plugin-hub-restore"
BOOT_RESTORE_SYSLOG_TARGET = f"syslog:{BOOT_RESTORE_SYSLOG_TAG}"
_EXTERNAL_PROJ_RE = re.compile(native_entry.EXTERNAL_PROJECTION_PATTERN)
_WEB_APP_PROJ_RE = re.compile(native_entry.WEB_APP_PROJECTION_PATTERN)
_SOURCE_ID_RE = re.compile(r"^[0-9a-f]{64}$")

REVIEW_NOTICE = (
    "本诊断快照仅按允许字段白名单采集宿主机概要、环境预检、Hub 版本与更新状态、软件源公开元信息、近期任务摘要、"
    "受管与依赖服务 systemd 状态、Unix Socket 及只读 /healthz 探活（日志默认关闭；仅在您主动勾选时采集受管服务"
    "近期日志、本次开机恢复日志及跨重启关键日志，并经双阶段过滤与强脱敏）。严禁采集凭据、Token、Cookie、私钥、完整环境变量、"
    "软件源 PEM 公钥正文、开发者模式批准码、原始配置文件及 /nas/pool0 用户业务文件。"
    "文件仅本地保存且不会自动上传；公开分享或发送给他人协助排查前，请先预览并自行复核内容"
    "（弹窗预览与复制按 512 KiB 动态分配日志空间，下载版在勾选日志后默认保留完整脱敏日志）。"
)

_DROP_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(rf"""["'](?:{SECRET_FIELD_PATTERN})["']\s*:""", re.IGNORECASE), "structured_secret"),
    (re.compile(r"-----BEGIN\s+[A-Z0-9 ]*(?:PRIVATE|EC|RSA|OPENSSH|ENCRYPTED|CERTIFICATE)", re.IGNORECASE), "pem_block"),
    (re.compile(r"(?:^|[\s,{;])(?:cookie|set-cookie|authorization)\s*:", re.IGNORECASE), "raw_auth_header"),
    (re.compile(r"\bXMHUB-PAIR-V\d+:[A-Za-z0-9_-]{8,}", re.IGNORECASE), "pairing_bundle"),
    (
        re.compile(
            r"\bX-[A-Za-z0-9-]+-Session\b"
            r"|\bX-Xiaomi-(?:LAN-)?Proxy-Token\b"
            r"|\bX-CSRF-Token\b",
            re.IGNORECASE,
        ),
        "internal_session_header",
    ),
    (re.compile(r"\bxiaomi_[a-z0-9_]*_session\s*=", re.IGNORECASE), "session_cookie"),
    (re.compile(r"\brtsps?://", re.IGNORECASE), "camera_source"),
    (
        re.compile(
            r"\b(?:ADMIN_TOKEN|SESSION_SECRET|GATEWAY_PROXY_TOKEN|REFRESH_TOKEN|ACCESS_TOKEN|"
            r"PRIVATE_KEY|PASSWORD|PASSWD)\s*=",
            re.IGNORECASE,
        ),
        "env_secret",
    ),
)

_URL_CREDS_RE = re.compile(r"\b(https?|ftps?|socks5h?)://[^/\s@]+@", re.IGNORECASE)
_AUTH_SCHEME_RE = re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{4,}", re.IGNORECASE)
_POOL_PATH_RE = re.compile(r"(/nas/pool\d+)/[^\r\n]*")
_TOKEN_PREFIX_RE = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-(?:proj-)?[A-Za-z0-9_-]{20,})\b")


def sanitize_log_message(raw: Any, *, max_chars: int | None = MAX_LOG_MESSAGE_CHARS) -> tuple[str | None, str | None]:
    """Sanitize a journald log line or drop it completely if unsafe secrets/headers are suspected."""
    if not isinstance(raw, str):
        return None, "non_string"
    # Drop the whole record: clipping input before redaction can retain a credential fragment.
    if len(raw) > 1024 * 1024:
        return None, "record_too_large"
    if not raw.strip():
        return None, "empty"

    ctrl_count = sum(1 for ch in raw if (ord(ch) < 32 and ch not in "\r\n\t") or ord(ch) == 127)
    if ctrl_count > 4 or (ctrl_count / max(1, len(raw))) > 0.10:
        return None, "binary_or_control_heavy"

    for pat, reason in _DROP_PATTERNS:
        if pat.search(raw):
            return None, reason

    cleaned = raw.replace("\r", " ").replace("\n", " ").replace("\t", " ")
    cleaned = "".join(ch for ch in cleaned if ord(ch) >= 32 and ord(ch) != 127)
    cleaned = _URL_CREDS_RE.sub(r"\1://[REDACTED]@", cleaned)
    cleaned = redact_url_queries(cleaned)
    cleaned = _AUTH_SCHEME_RE.sub(r"\1 [REDACTED]", cleaned)
    cleaned = redact_secret_fields(cleaned)
    cleaned = _POOL_PATH_RE.sub(r"\1/[REDACTED_USER_PATH]", cleaned)
    cleaned = _TOKEN_PREFIX_RE.sub("[REDACTED_TOKEN]", cleaned)
    cleaned = " ".join(cleaned.split())
    if not cleaned:
        return None, "empty"

    # Second pass fail-closed check after normalization
    for pat, reason in _DROP_PATTERNS:
        if pat.search(cleaned):
            return None, reason

    if max_chars is not None and len(cleaned) > max_chars:
        cleaned = cleaned[: max_chars - 1] + "…"
    return cleaned, None


def sanitize_diagnostic_text(raw: Any, *, max_chars: int = 200) -> str | None:
    """Sanitize free-form diagnostic messages from state files or /healthz payloads."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        text = str(raw)
    else:
        text = raw
    if not text.strip():
        return None
    cleaned, drop_reason = sanitize_log_message(text)
    if cleaned is None:
        return None if drop_reason in ("empty", "non_string") else "[REDACTED]"
    if max_chars > 1 and len(cleaned) > max_chars:
        return cleaned[: max_chars - 1] + "…"
    return cleaned


def build_diagnostics_filename(generated_at: str | None = None, plugin_id: str | None = None) -> str:
    if plugin_id is not None and not PLUGIN_ID_RE.fullmatch(plugin_id):
        raise ValueError("无效的插件 ID")
    prefix = f"xmhub-{plugin_id}-diagnostics" if plugin_id else "xiaomi-nas-plugin-hub-diagnostics"
    if generated_at:
        compact = "".join(ch for ch in generated_at if ch.isalnum() or ch in ("T", "Z"))
        if len(compact) >= 16:
            return f"{prefix}-{compact[:16]}.json"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{prefix}-{stamp}.json"


def _is_regular_present(path: Path) -> bool:
    return not path.is_symlink() and path.is_file()


def _has_non_symlink_ancestors(target: Path, stop_at: Path) -> bool:
    curr = target
    while True:
        if curr.is_symlink():
            return False
        if curr == stop_at or curr.parent == curr:
            return True
        curr = curr.parent


def _read_json_safe(
    path: Path,
    *,
    stop_at: Path | None = None,
    max_bytes: int = 256 * 1024,
) -> tuple[Any, str | None]:
    if path.is_symlink():
        return None, "unsafe_symlink"
    if stop_at is not None and not _has_non_symlink_ancestors(path.parent, stop_at):
        return None, "unsafe_symlink"
    if not path.is_file():
        return None, "absent"
    try:
        raw = read_regular_file_bytes(path, max_bytes=max_bytes)
        return json.loads(raw.decode("utf-8")), None
    except SecurityBoundaryError as exc:
        return None, exc.code
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, type(exc).__name__


def _read_os_release_allowlist(resolved_root: Path) -> dict[str, str]:
    target = resolved_root / "etc/os-release"
    out: dict[str, str] = {}
    # Linux permits /etc/os-release to be a link to the standard fallback.
    # Read that known file directly; do not follow arbitrary link targets.
    if target.is_symlink() or not target.is_file():
        target = resolved_root / "usr/lib/os-release"
    if not _has_non_symlink_ancestors(target, stop_at=resolved_root) or not target.is_file():
        return out
    try:
        text = read_regular_file_bytes(target, max_bytes=16 * 1024).decode("utf-8", errors="replace")
    except (OSError, SecurityBoundaryError):
        return out
    for line in text.splitlines():
        if "=" not in line or line.lstrip().startswith("#"):
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        if k in ("ID", "VERSION_ID", "PRETTY_NAME"):
            out[k] = v.strip().strip('"').strip("'")[:96]
    return out


def _read_proc_mem_allowlist() -> dict[str, int] | None:
    meminfo = Path("/proc/meminfo")
    if meminfo.is_symlink() or not meminfo.is_file():
        return None
    try:
        text = meminfo.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    out: dict[str, int] = {}
    for line in text.splitlines():
        for key, out_key in (("MemTotal:", "totalBytes"), ("MemAvailable:", "availableBytes")):
            if line.startswith(key):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    out[out_key] = int(parts[1]) * 1024
    return out or None


def _read_proc_uptime_sec() -> int | None:
    uptime_path = Path("/proc/uptime")
    if uptime_path.is_symlink() or not uptime_path.is_file():
        return None
    try:
        text = uptime_path.read_text(encoding="utf-8", errors="replace").strip()
        if not text:
            return None
        return max(0, int(float(text.split()[0])))
    except (OSError, ValueError):
        return None


def _read_proc_loadavg() -> dict[str, float] | None:
    load_path = Path("/proc/loadavg")
    if load_path.is_symlink() or not load_path.is_file():
        return None
    try:
        parts = load_path.read_text(encoding="utf-8", errors="replace").split()
        if len(parts) < 3:
            return None
        return {
            "1m": round(float(parts[0]), 2),
            "5m": round(float(parts[1]), 2),
            "15m": round(float(parts[2]), 2),
        }
    except (OSError, ValueError):
        return None


def _read_proc_pool0_mount() -> tuple[bool, str | None]:
    """Check /proc/mounts without touching /nas/pool0 so sleeping HDDs are never woken."""
    mounts_path = Path("/proc/mounts")
    if mounts_path.is_symlink() or not mounts_path.is_file():
        return False, None
    try:
        text = mounts_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False, None
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[1] == "/nas/pool0":
            return True, parts[2][:48] or None
    return False, None


def _safe_disk_usage(path: Path) -> dict[str, int] | None:
    try:
        if path.is_symlink() or not path.exists():
            return None
        usage = shutil.disk_usage(path)
        return {
            "totalBytes": int(usage.total),
            "freeBytes": int(usage.free),
        }
    except OSError:
        return None


def _is_allowed_managed_unit(
    unit_name: Any,
    plugin_id: str | None = None,
    *,
    manifest: dict[str, Any] | None = None,
    signature_status: str | None = None,
) -> bool:
    if not isinstance(unit_name, str) or not unit_name:
        return False
    if plugin_id and PLUGIN_ID_RE.fullmatch(plugin_id):
        expected = resolve_manifest_diagnostics(
            manifest,
            plugin_id=plugin_id,
            signature_status=signature_status,
        )["unit"]
        return unit_name == expected
    return unit_name in HUB_CORE_DIAGNOSTIC_UNITS or unit_name in _LEGACY_FIRST_PARTY_UNITS


def _is_allowed_log_target(
    target: Any,
    *,
    extra_allowed_units: set[str] | frozenset[str] = frozenset(),
) -> bool:
    if not isinstance(target, str) or not target:
        return False
    return (
        target in HUB_CORE_DIAGNOSTIC_UNITS
        or target in _LEGACY_FIRST_PARTY_UNITS
        or target in extra_allowed_units
        or target == BOOT_RESTORE_SYSLOG_TARGET
        or bool(EXTERNAL_SERVICE_UNIT_RE.fullmatch(target))
    )


def _parse_optional_int(raw: Any, *, min_value: int | None = None, max_exclusive: int | None = None) -> int | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        val = raw
    elif isinstance(raw, str):
        text = raw.strip()
        if not text or not re.fullmatch(r"-?\d+", text):
            return None
        val = int(text)
    else:
        return None
    if min_value is not None and val < min_value:
        return None
    if max_exclusive is not None and val >= max_exclusive:
        return None
    return val


def _make_service_status(
    unit: str | None,
    *,
    load_state: str | None = None,
    active_state: str = "unknown",
    sub_state: str | None = None,
    result: str | None = None,
    exec_main_status: int | None = None,
    n_restarts: int | None = None,
    memory_current_bytes: int | None = None,
    allowed: bool | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "unit": unit,
        "loadState": load_state,
        "activeState": active_state or "unknown",
        "subState": sub_state,
        "result": result,
        "execMainStatus": exec_main_status,
        "nRestarts": n_restarts,
        "memoryCurrentBytes": memory_current_bytes,
    }
    if allowed is False:
        out["allowed"] = False
    return out


def _normalize_service_inspector_result(unit_name: str, raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        active = str(raw.get("activeState") or raw.get("active") or "unknown").strip() or "unknown"
        return _make_service_status(
            unit_name,
            load_state=str(raw["loadState"]).strip() if raw.get("loadState") else None,
            active_state=active,
            sub_state=str(raw["subState"]).strip() if raw.get("subState") else None,
            result=str(raw["result"]).strip() if raw.get("result") else None,
            exec_main_status=_parse_optional_int(raw.get("execMainStatus")),
            n_restarts=_parse_optional_int(raw.get("nRestarts"), min_value=0),
            memory_current_bytes=_parse_optional_int(
                raw.get("memoryCurrentBytes"), min_value=0, max_exclusive=(1 << 62)
            ),
        )
    if isinstance(raw, str):
        return _make_service_status(unit_name, active_state=raw.strip() or "unknown")
    return _make_service_status(unit_name)


def _parse_systemctl_show_output(stdout: str, requested_units: list[str]) -> dict[str, dict[str, Any]]:
    blocks: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in stdout.splitlines():
        if not line.strip():
            if current:
                blocks.append(current)
                current = {}
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            current[k.strip()] = v.strip()
    if current:
        blocks.append(current)

    by_id: dict[str, dict[str, str]] = {}
    for idx, block in enumerate(blocks):
        unit_id = block.get("Id")
        if unit_id and unit_id in requested_units:
            by_id[unit_id] = block
        elif idx < len(requested_units) and requested_units[idx] not in by_id:
            by_id[requested_units[idx]] = block

    parsed: dict[str, dict[str, Any]] = {}
    for unit in requested_units:
        block = by_id.get(unit)
        if not block:
            parsed[unit] = _make_service_status(unit)
            continue
        parsed[unit] = _make_service_status(
            unit,
            load_state=block.get("LoadState") or None,
            active_state=block.get("ActiveState") or "unknown",
            sub_state=block.get("SubState") or None,
            result=block.get("Result") or None,
            exec_main_status=_parse_optional_int(block.get("ExecMainStatus")),
            n_restarts=_parse_optional_int(block.get("NRestarts"), min_value=0),
            memory_current_bytes=_parse_optional_int(
                block.get("MemoryCurrent"), min_value=0, max_exclusive=(1 << 62)
            ),
        )
    return parsed


def _batch_inspect_services(
    units: list[str],
    execute_system: bool,
    *,
    extra_allowed_units: set[str] | frozenset[str] = frozenset(),
) -> dict[str, dict[str, Any]]:
    allowed_set = (
        HUB_CORE_DIAGNOSTIC_UNITS
        | _LEGACY_FIRST_PARTY_UNITS
        | set(DEPENDENCY_DIAGNOSTIC_UNITS.values())
        | set(extra_allowed_units)
    )
    deduped: list[str] = []
    seen: set[str] = set()
    for u in units:
        if u in seen:
            continue
        if u in allowed_set or EXTERNAL_SERVICE_UNIT_RE.fullmatch(u):
            seen.add(u)
            deduped.append(u)
    results = {u: _make_service_status(u) for u in deduped}
    if not execute_system or not deduped:
        return results
    try:
        res = subprocess.run(
            [
                "systemctl",
                "show",
                "--no-pager",
                "--property=Id,LoadState,ActiveState,SubState,Result,ExecMainStatus,NRestarts,MemoryCurrent",
                *deduped,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3.0,
            check=False,
        )
        if res.stdout:
            return _parse_systemctl_show_output(res.stdout, deduped)
    except (OSError, subprocess.SubprocessError):
        pass
    return results


def _resolve_host_path(resolved_root: Path, posix_path: str) -> Path:
    return resolved_root / posix_path.lstrip("/")


def _inspect_unix_socket(
    resolved_root: Path,
    sock_posix: str,
    *,
    proxy_user: str = "www-data",
) -> dict[str, Any]:
    """Inspect a Unix socket against the identity of the proxy that actually connects to it.

    ``proxy_user="www-data"`` covers sockets reached directly by Nginx workers. SDK
    ``unix-http`` plugins listen on ``/run/xmhub-<id>/http.sock`` with mode 0600 by design
    and are only reached through the root-run Hub gateway, so ``proxy_user="root"``
    treats any present socket as reachable instead of applying the www-data rule.
    """
    host_sock = _resolve_host_path(resolved_root, sock_posix)
    out: dict[str, Any] = {
        "path": sock_posix,
        "present": False,
        "mode": None,
        "group": None,
        "proxyUser": proxy_user,
        "proxyAccessible": False,
    }
    if not _has_non_symlink_ancestors(host_sock.parent, resolved_root) or host_sock.is_symlink():
        return out
    try:
        st = os.lstat(host_sock)
    except OSError:
        return out
    if not stat.S_ISSOCK(st.st_mode):
        return out
    sock_mode = stat.S_IMODE(st.st_mode)
    group_name: str | None = None
    if grp is not None:
        try:
            group_name = grp.getgrgid(st.st_gid).gr_name
        except KeyError:
            group_name = str(st.st_gid)
    else:
        group_name = str(st.st_gid)

    parent_traversable = False
    try:
        pst = os.lstat(host_sock.parent)
        p_mode = stat.S_IMODE(pst.st_mode)
        parent_group: str | None = None
        if grp is not None:
            try:
                parent_group = grp.getgrgid(pst.st_gid).gr_name
            except KeyError:
                parent_group = None
        parent_traversable = bool(p_mode & stat.S_IXOTH) or (
            parent_group == "www-data" and bool(p_mode & stat.S_IXGRP)
        )
    except OSError:
        parent_traversable = False

    sock_rw = bool((sock_mode & 0o006) == 0o006) or (
        group_name == "www-data" and bool((sock_mode & 0o060) == 0o060)
    )
    out.update(
        {
            "present": True,
            "mode": f"{sock_mode:04o}",
            "group": group_name,
            "proxyAccessible": True if proxy_user == "root" else bool(parent_traversable and sock_rw),
        }
    )
    return out


def _safe_health_path(raw_path: Any) -> str:
    if isinstance(raw_path, str) and raw_path.startswith("/") and not any(
        ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw_path
    ):
        return raw_path[:128]
    return "/healthz"


def _normalize_healthz_result(
    raw: Any,
    *,
    default_status: str = "error",
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {
            "status": default_status,
            "reachable": None,
            "httpStatus": None,
            "latencyMs": None,
            "deferUpdate": None,
            "deferReason": None,
            "error": "invalid_probe_result",
        }
    status = str(raw.get("status") or default_status)
    http_status = _parse_optional_int(raw.get("httpStatus"), min_value=100, max_exclusive=600)
    latency_ms = _parse_optional_int(raw.get("latencyMs"), min_value=0)
    reachable = raw.get("reachable") if isinstance(raw.get("reachable"), bool) else None
    defer_update = raw.get("deferUpdate") if isinstance(raw.get("deferUpdate"), bool) else None
    defer_reason = sanitize_diagnostic_text(raw.get("deferReason"), max_chars=120) if defer_update else None
    error = sanitize_diagnostic_text(raw.get("error"), max_chars=120)
    return {
        "status": status,
        "reachable": reachable,
        "httpStatus": http_status,
        "latencyMs": latency_ms,
        "deferUpdate": defer_update,
        "deferReason": defer_reason,
        "error": error,
    }


def _default_healthz_prober(sock_posix: str, health_path: str, timeout_sec: float) -> dict[str, Any]:
    sock_path = Path(sock_posix)
    if sock_path.is_symlink() or not sock_path.is_socket():
        return {
            "status": "socket_missing",
            "reachable": False,
            "httpStatus": None,
            "latencyMs": None,
            "deferUpdate": None,
            "deferReason": None,
            "error": None,
        }
    req_path = _safe_health_path(health_path)
    started = time.monotonic()
    conn: native_entry.UnixConnection | None = None
    try:
        conn = native_entry.UnixConnection("localhost", timeout=timeout_sec, socket_path=str(sock_path))
        conn.request("GET", req_path, headers={"Host": "localhost"})
        resp = conn.getresponse()
        body = resp.read(8192)
        latency_ms = max(0, int(round((time.monotonic() - started) * 1000)))
        parsed: dict[str, Any] | None = None
        try:
            cand = json.loads(body.decode("utf-8"))
            if isinstance(cand, dict):
                parsed = cand
        except (UnicodeDecodeError, ValueError):
            parsed = None

        if 200 <= resp.status < 300:
            ok_flag = parsed.get("ok") if parsed and isinstance(parsed.get("ok"), bool) else True
            defer = parsed.get("deferUpdate") is True if parsed else False
            reason = parsed.get("deferReason") if parsed and defer else None
            return {
                "status": "ok" if ok_flag else "unhealthy",
                "reachable": True,
                "httpStatus": int(resp.status),
                "latencyMs": latency_ms,
                "deferUpdate": defer,
                "deferReason": sanitize_diagnostic_text(reason, max_chars=120) if defer else None,
                "error": None if ok_flag else "health_reported_not_ok",
            }
        return {
            "status": "unhealthy",
            "reachable": True,
            "httpStatus": int(resp.status),
            "latencyMs": latency_ms,
            "deferUpdate": None,
            "deferReason": None,
            "error": f"HTTP {resp.status}",
        }
    except Exception as exc:
        latency_ms = max(0, int(round((time.monotonic() - started) * 1000)))
        return {
            "status": "error",
            "reachable": False,
            "httpStatus": None,
            "latencyMs": latency_ms,
            "deferUpdate": None,
            "deferReason": None,
            "error": type(exc).__name__,
        }
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _journal_output_chunks(args: list[str], end: float):
    with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        assert proc.stdout is not None
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                while True:
                    remain = end - time.monotonic()
                    if remain <= 0 or not selector.select(remain):
                        raise TimeoutError("journal timeout")
                    data = os.read(proc.stdout.fileno(), 64 * 1024)
                    if not data:
                        break
                    yield data
            if proc.wait(timeout=max(0.01, end - time.monotonic())):
                raise subprocess.CalledProcessError(proc.returncode, args)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()


def _default_log_runner(
    target: str,
    window_minutes: int,
    timeout_sec: float,
    *,
    max_entries: int = MAX_LOG_FETCH_ENTRIES_PER_UNIT,
    extra_allowed_units: set[str] | frozenset[str] = frozenset(),
) -> subprocess.CompletedProcess[str]:
    if not _is_allowed_log_target(target, extra_allowed_units=extra_allowed_units):
        raise ValueError(f"Disallowed diagnostic log target: {target}")
    bounded_entries = str(max(1, int(max_entries)))
    if target == BOOT_RESTORE_SYSLOG_TARGET:
        cmd = [
            "journalctl",
            "--no-pager",
            "--output=json",
            "-b",
            f"--identifier={BOOT_RESTORE_SYSLOG_TAG}",
            "-n",
            bounded_entries,
        ]
    elif target == "xiaomi-plugin-hub-restore.service":
        cmd = [
            "journalctl",
            "--no-pager",
            "--output=json",
            "-b",
            f"--unit={target}",
            "-n",
            bounded_entries,
        ]
    else:
        cmd = [
            "journalctl",
            "--no-pager",
            "--output=json",
            f"--unit={target}",
            f"--since=-{int(window_minutes)}m",
            "-n",
            bounded_entries,
        ]
    # Read newest first so the byte cap keeps the latest failure, not the oldest rows.
    cmd.append("--reverse")
    limit = MAX_FULL_DIAGNOSTICS_BYTES if max_entries > MAX_LOG_FETCH_ENTRIES_PER_UNIT + 1 else MAX_DIAGNOSTICS_BYTES
    output = bytearray()
    reason = ""
    try:
        with closing(_journal_output_chunks(cmd, time.monotonic() + timeout_sec)) as chunks:
            for chunk in chunks:
                if len(output) + len(chunk) > limit:
                    output.extend(chunk[:limit - len(output)])
                    last = output.rfind(b"\n")
                    del output[last + 1:]
                    reason = "byte_limit"
                    break
                output.extend(chunk)
    except subprocess.CalledProcessError as exc:
        return subprocess.CompletedProcess(cmd, exc.returncode, "", "")
    # Keep the legacy output chronological; only LF delimits JSON journal records.
    lines = output.decode("utf-8", "replace").removesuffix("\n").split("\n")
    lines.reverse()
    if output.endswith(b"\n"):
        lines.append("")
    return subprocess.CompletedProcess(cmd, 0, "\n".join(lines), reason)


def _format_journal_timestamp(raw_usec: Any) -> str:
    try:
        usec = int(str(raw_usec))
        return datetime.fromtimestamp(usec / 1_000_000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        return ""


def _read_states_readonly(resolved_root: Path, user_id: str, plugin_id: str | None = None) -> dict[str, tuple[dict[str, Any], dict[str, Any]]]:
    hub_base = resolved_root / "data/plugin/plugin-hub"
    state_dir = hub_base / "state"
    states: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    if not _has_non_symlink_ancestors(state_dir, resolved_root) or not state_dir.is_dir():
        return states
    if plugin_id is not None:
        if not isinstance(plugin_id, str) or "\x00" in plugin_id or not PLUGIN_ID_RE.fullmatch(plugin_id):
            return states
        state_base = os.path.normpath(str(state_dir))
        state_prefix = state_base if state_base.endswith(os.sep) else state_base + os.sep
        state_norm = os.path.normpath(os.path.join(state_base, f"{plugin_id}.json"))
        if not state_norm.startswith(state_prefix):
            return states
        files = [Path(state_norm)]
    else:
        files = sorted(state_dir.glob("*.json"))
    for state_file in files:
        if state_file.is_symlink() or not state_file.is_file():
            continue
        try:
            raw = read_regular_file_bytes(state_file, max_bytes=1024 * 1024)
            state = json.loads(raw.decode("utf-8"))
            if not isinstance(state, dict) or state.get("managed") is not True:
                continue
            raw_uid = str(state.get("userId") or "").strip()
            norm_uid = raw_uid if raw_uid.startswith("u") else (f"u{raw_uid}" if raw_uid else "")
            if norm_uid != user_id:
                continue
            manifest = validate_manifest(state.get("manifest"))
            if manifest["id"] == state_file.stem:
                states[manifest["id"]] = (state, manifest)
        except Exception:
            continue
    return states


def _read_registry_readonly(resolved_root: Path, user_id: str) -> dict[str, Any]:
    reg_file = resolved_root / f"data/plugin/{user_id}.list"
    if reg_file.is_symlink() or not reg_file.is_file():
        return {}
    try:
        raw = read_regular_file_bytes(reg_file, max_bytes=4 * 1024 * 1024)
        parsed = json.loads(raw.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _read_retained_watermarks_readonly(hub_base: Path, user_id: str) -> dict[str, dict[str, Any]]:
    retained_dir = hub_base / "retained-data"
    out: dict[str, dict[str, Any]] = {}
    if hub_base.is_symlink() or retained_dir.is_symlink() or not retained_dir.is_dir():
        return out
    for rec_file in sorted(retained_dir.glob("*.json")):
        pid = rec_file.stem
        if not PLUGIN_ID_RE.fullmatch(pid):
            continue
        parsed, err = _read_json_safe(rec_file, stop_at=retained_dir, max_bytes=64 * 1024)
        if err or not isinstance(parsed, dict) or parsed.get("id") != pid:
            continue
        raw_uid = str(parsed.get("userId") or "").strip()
        if raw_uid:
            norm_uid = raw_uid if raw_uid.startswith("u") else f"u{raw_uid}"
            if norm_uid != user_id:
                continue
        dv = parsed.get("dataVersion")
        out[pid] = {
            "storedDataVersion": dv if type(dv) is int and dv >= 1 else None,
            "dataVersionExplicit": bool(parsed.get("dataVersionExplicit")),
        }
    return out


def _resolve_publisher_fingerprint(hub_base: Path, trust_sha256: str | None) -> str | None:
    if deploy_mod.EMBEDDED_OFFICIAL_PUBLIC_KEY_SHA256:
        return deploy_mod.EMBEDDED_OFFICIAL_PUBLIC_KEY_SHA256
    pub_file = hub_base / deploy_mod.SOURCE_PUBLISHER_FILE
    if not hub_base.is_symlink() and not pub_file.is_symlink() and pub_file.is_file():
        try:
            stored = read_regular_file_bytes(pub_file, max_bytes=128).decode("ascii").strip()
            if re.fullmatch(r"[0-9a-f]{64}", stored):
                return stored
        except (OSError, UnicodeDecodeError, SecurityBoundaryError):
            pass
    return trust_sha256


def _state_signer_and_source(
    state: dict[str, Any],
    publisher_fp: str | None,
    legacy_fp: str | None,
) -> tuple[str | None, str | None, str, str | None]:
    if "signerFingerprint" in state:
        raw_fp = state.get("signerFingerprint")
        fingerprint = str(raw_fp) if isinstance(raw_fp, str) and raw_fp else None
        if raw_fp is None:
            sig_status: str | None = "unsigned"
        elif fingerprint and publisher_fp:
            sig_status = "official" if fingerprint == publisher_fp else "thirdParty"
        else:
            sig_status = None
    else:
        fingerprint = legacy_fp
        if fingerprint and publisher_fp:
            sig_status = "official" if fingerprint == publisher_fp else "thirdParty"
        else:
            sig_status = None

    raw_source_id = state.get("sourceId")
    if isinstance(raw_source_id, str) and raw_source_id.strip():
        source_id = raw_source_id.strip()[:80]
    else:
        source_id = "official" if fingerprint and fingerprint == legacy_fp else "manual"

    raw_source_name = state.get("sourceName")
    if isinstance(raw_source_name, str) and raw_source_name.strip():
        source_name: str | None = sanitize_diagnostic_text(raw_source_name, max_chars=80)
    elif source_id == "official":
        source_name = OFFICIAL_NAME
    elif source_id == "manual":
        source_name = "手动安装"
    else:
        source_name = None
    return sig_status, fingerprint, source_id, source_name


def _verify_cached_catalog_blob(data: Any, public_key: Path) -> dict[str, Any] | None:
    if not (isinstance(data, list) and len(data) == 2 and all(isinstance(item, str) for item in data)):
        return None
    try:
        payload, signature = (base64.b64decode(item, validate=True) for item in data)
        with tempfile.TemporaryDirectory() as tmp:
            temp_dir = Path(tmp)
            (temp_dir / "catalog.json").write_bytes(payload)
            (temp_dir / "catalog.json.sig").write_bytes(signature)
            return load_verified_catalog(temp_dir, public_key)
    except Exception:
        return None


def _verify_third_party_cached_catalog(data: Any, pem: str) -> dict[str, Any] | None:
    if not pem.strip() or not (isinstance(data, list) and len(data) == 2 and all(isinstance(item, str) for item in data)):
        return None
    try:
        payload, signature = (base64.b64decode(item, validate=True) for item in data)
        with tempfile.TemporaryDirectory() as tmp:
            temp_dir = Path(tmp)
            key = temp_dir / "source.pem"
            key.write_text(pem, encoding="ascii")
            require_p256_public_key(key)
            (temp_dir / "catalog.json").write_bytes(payload)
            (temp_dir / "catalog.json.sig").write_bytes(signature)
            return load_verified_catalog(temp_dir, key)
    except Exception:
        return None


def _read_market_sources_readonly(
    hub_base: Path,
    eff_catalog_dir: Path,
    eff_public_key: Path,
    trust_info: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[tuple[str, str], str], dict[str, Any] | None]:
    """Read official and subscribed market source metadata without ever exposing PEM text."""
    sources_dir = hub_base / "market-sources"
    sources_out: list[dict[str, Any]] = []
    source_pkg_versions: dict[tuple[str, str], str] = {}

    official_cache_file = sources_dir / f"{OFFICIAL}.json"
    official_cache_present = (
        not hub_base.is_symlink()
        and not sources_dir.is_symlink()
        and _is_regular_present(official_cache_file)
    )
    official_cat: dict[str, Any] | None = None
    if official_cache_present and trust_info.get("valid"):
        raw_official, err = _read_json_safe(official_cache_file, stop_at=sources_dir, max_bytes=3 * 1024 * 1024)
        if not err:
            official_cat = _verify_cached_catalog_blob(raw_official, eff_public_key)

    mirrors = list(DEFAULT_GITHUB_MIRROR_PREFIXES)
    mirror_src_cat = official_cat
    if mirror_src_cat is None and trust_info.get("valid") and not eff_catalog_dir.is_symlink():
        try:
            mirror_src_cat = load_verified_catalog(eff_catalog_dir, eff_public_key)
        except Exception:
            mirror_src_cat = None
    if isinstance(mirror_src_cat, dict) and "githubMirrors" in mirror_src_cat:
        try:
            mirrors = validate_github_mirrors(mirror_src_cat["githubMirrors"])
        except ValueError:
            pass

    official_gen = official_cat.get("generatedAt") if isinstance(official_cat, dict) else None
    official_pkgs = official_cat.get("packages") if isinstance(official_cat, dict) else None
    sources_out.append({
        "id": OFFICIAL,
        "name": OFFICIAL_NAME,
        "url": f"{RAW_CATALOG}/catalog.json",
        "fingerprint": trust_info.get("sha256"),
        "enabled": True,
        "cachePresent": official_cache_present,
        "cacheVerified": official_cat is not None,
        "cachedGeneratedAt": int(official_gen) if isinstance(official_gen, (int, float)) and not isinstance(official_gen, bool) else None,
        "cachedPackageCount": len(official_pkgs) if isinstance(official_pkgs, list) else None,
        "githubMirrors": mirrors,
    })

    subs_file = sources_dir / "subscriptions.json"
    if not hub_base.is_symlink() and not sources_dir.is_symlink() and subs_file.is_file() and not subs_file.is_symlink():
        subs, err = _read_json_safe(subs_file, stop_at=sources_dir, max_bytes=512 * 1024)
        if not err and isinstance(subs, list):
            for item in subs:
                if not isinstance(item, dict):
                    continue
                sid = str(item.get("id") or "").strip()
                if not _SOURCE_ID_RE.fullmatch(sid):
                    continue
                cache_file = sources_dir / f"{sid}.json"
                cache_present = _is_regular_present(cache_file)
                verified_cat: dict[str, Any] | None = None
                if cache_present and isinstance(item.get("pem"), str):
                    raw_cache, c_err = _read_json_safe(cache_file, stop_at=sources_dir, max_bytes=3 * 1024 * 1024)
                    if not c_err:
                        verified_cat = _verify_third_party_cached_catalog(raw_cache, item["pem"])
                if isinstance(verified_cat, dict):
                    for pkg in verified_cat.get("packages") or []:
                        if isinstance(pkg, dict) and isinstance(pkg.get("id"), str) and isinstance(pkg.get("version"), str):
                            source_pkg_versions[(sid, pkg["id"])] = pkg["version"]
                gen_at = verified_cat.get("generatedAt") if isinstance(verified_cat, dict) else None
                pkgs = verified_cat.get("packages") if isinstance(verified_cat, dict) else None
                sources_out.append({
                    "id": sid,
                    "name": sanitize_diagnostic_text(item.get("name"), max_chars=120) or sid[:12],
                    "url": sanitize_diagnostic_text(item.get("url"), max_chars=240) or "",
                    "fingerprint": str(item.get("fingerprint") or "")[:64] or None,
                    "enabled": item.get("enabled") is not False,
                    "cachePresent": cache_present,
                    "cacheVerified": verified_cat is not None,
                    "cachedGeneratedAt": int(gen_at) if isinstance(gen_at, (int, float)) and not isinstance(gen_at, bool) else None,
                    "cachedPackageCount": len(pkgs) if isinstance(pkgs, list) else None,
                })
    return sources_out, source_pkg_versions, official_cat


def _read_recent_operations_readonly(hub_base: Path) -> list[dict[str, Any]]:
    sec_dir = hub_base / "security"
    ops_file = sec_dir / "operations-state.json"
    if hub_base.is_symlink() or sec_dir.is_symlink():
        return []
    parsed, err = _read_json_safe(ops_file, stop_at=sec_dir, max_bytes=512 * 1024)
    if err or not isinstance(parsed, dict):
        return []
    raw_ops = parsed.get("operations")
    if not isinstance(raw_ops, list):
        return []
    items: list[dict[str, Any]] = []
    for rec in raw_ops:
        if not isinstance(rec, dict) or not rec.get("operationId"):
            continue
        status = str(rec.get("operationStatus") or rec.get("status") or "unknown")[:32]
        err_status = _parse_optional_int(rec.get("errorStatus"), min_value=100, max_exclusive=600)
        items.append({
            "operationId": str(rec.get("operationId"))[:64],
            "kind": str(rec.get("kind") or "")[:40],
            "target": str(rec.get("target") or "")[:64],
            "operationStatus": status,
            "stage": str(rec.get("stage") or "")[:64],
            "errorCode": str(rec.get("errorCode"))[:64] if rec.get("errorCode") else None,
            "error": sanitize_diagnostic_text(rec.get("error") or rec.get("errorMessage"), max_chars=200),
            "errorStatus": err_status,
            "startedAtMs": _parse_optional_int(rec.get("startedAtMs"), min_value=0),
            "updatedAtMs": _parse_optional_int(rec.get("updatedAtMs"), min_value=0),
            "finishedAtMs": _parse_optional_int(rec.get("finishedAtMs"), min_value=0),
        })
    items.sort(key=lambda x: x.get("updatedAtMs") or x.get("startedAtMs") or 0, reverse=True)
    return items[:MAX_RECENT_OPERATIONS]


def _read_hub_update_readonly(hub_base: Path) -> dict[str, Any]:
    update_dir = hub_base / "update"
    status_file = update_dir / "status.json"
    out: dict[str, Any] = {"status": "idle", "latestVersion": None, "message": None}
    if hub_base.is_symlink() or update_dir.is_symlink():
        return out
    parsed, err = _read_json_safe(status_file, stop_at=update_dir, max_bytes=64 * 1024)
    if err or not isinstance(parsed, dict):
        return out
    raw_st = str(parsed.get("status") or "idle").strip()[:32] or "idle"
    latest = parsed.get("latestVersion")
    out["status"] = raw_st
    out["latestVersion"] = str(latest).strip()[:32] if isinstance(latest, str) and latest.strip() else None
    out["message"] = sanitize_diagnostic_text(parsed.get("message"), max_chars=200)
    return out


def _read_auto_update_readonly(hub_base: Path) -> dict[str, Any]:
    update_dir = hub_base / "update"
    auto_cfg_file = update_dir / "auto-update-config.json"
    auto_state_file = update_dir / "auto-update-state.json"
    summary: dict[str, Any] = {
        "autoUpdateHub": False,
        "autoUpdatePlugins": False,
        "includeThirdPartySources": False,
        "learning": True,
        "sampleHours": 0,
        "lastCheckAt": None,
        "nextCheckAt": None,
        "pausedCount": 0,
        "pausedTargets": [],
        "historyCount": 0,
        "recentHistory": [],
    }
    if hub_base.is_symlink() or update_dir.is_symlink():
        return summary

    raw_cfg, cfg_err = _read_json_safe(auto_cfg_file, stop_at=update_dir, max_bytes=16 * 1024)
    if not cfg_err and isinstance(raw_cfg, dict):
        summary["autoUpdateHub"] = raw_cfg.get("autoUpdateHub") is True
        summary["autoUpdatePlugins"] = raw_cfg.get("autoUpdatePlugins") is True
        summary["includeThirdPartySources"] = raw_cfg.get("includeThirdPartySources") is True

    raw_st, st_err = _read_json_safe(auto_state_file, stop_at=update_dir, max_bytes=256 * 1024)
    if not st_err and isinstance(raw_st, dict):
        sample_hours = _parse_optional_int(raw_st.get("totalSampleHours"), min_value=0) or 0
        summary["sampleHours"] = sample_hours
        summary["learning"] = sample_hours < 48
        last_chk = raw_st.get("lastCheckAt")
        next_chk = raw_st.get("nextCheckAt")
        summary["lastCheckAt"] = int(last_chk) if isinstance(last_chk, (int, float)) and not isinstance(last_chk, bool) else None
        summary["nextCheckAt"] = int(next_chk) if isinstance(next_chk, (int, float)) and not isinstance(next_chk, bool) else None

        failures = raw_st.get("failures")
        if isinstance(failures, dict):
            paused: list[dict[str, Any]] = []
            for target_key, rec in sorted(failures.items()):
                if not isinstance(rec, dict) or rec.get("paused") is not True:
                    continue
                paused.append({
                    "targetKey": str(target_key)[:64],
                    "targetName": sanitize_diagnostic_text(rec.get("targetName") or target_key, max_chars=80) or str(target_key)[:64],
                    "version": str(rec.get("version") or "")[:32],
                    "count": _parse_optional_int(rec.get("count"), min_value=0) or 0,
                    "errorCode": str(rec.get("errorCode"))[:64] if rec.get("errorCode") else None,
                    "reason": sanitize_diagnostic_text(rec.get("reason"), max_chars=160),
                    "pausedAt": int(rec["pausedAt"]) if isinstance(rec.get("pausedAt"), (int, float)) and not isinstance(rec.get("pausedAt"), bool) else None,
                })
            summary["pausedCount"] = len(paused)
            summary["pausedTargets"] = paused[:MAX_AUTO_UPDATE_PAUSED]

        history = raw_st.get("history")
        if isinstance(history, list):
            summary["historyCount"] = len(history)
            recent_hist: list[dict[str, Any]] = []
            for item in history[:MAX_AUTO_UPDATE_HISTORY]:
                if not isinstance(item, dict):
                    continue
                ts = item.get("timestamp")
                recent_hist.append({
                    "timestamp": int(ts) if isinstance(ts, (int, float)) and not isinstance(ts, bool) else None,
                    "targetType": str(item.get("targetType") or "")[:16],
                    "targetId": str(item.get("targetId") or "")[:48],
                    "targetName": sanitize_diagnostic_text(item.get("targetName") or item.get("targetId"), max_chars=80) or "",
                    "fromVersion": str(item.get("fromVersion") or "")[:32],
                    "toVersion": str(item.get("toVersion") or "")[:32],
                    "status": str(item.get("status") or "")[:24],
                    "reason": sanitize_diagnostic_text(item.get("reason"), max_chars=160),
                })
            summary["recentHistory"] = recent_hist
    return summary


def _read_developer_mode_readonly(hub_base: Path) -> dict[str, Any]:
    sec_dir = hub_base / "security"
    if hub_base.is_symlink() or sec_dir.is_symlink():
        return {"state": "DISABLED", "enabled": False, "enabledAtMs": None, "expiresAtMs": None}
    raw_status = DeveloperModeStore(sec_dir).get_status()
    return {
        "state": str(raw_status.get("state") or "DISABLED"),
        "enabled": raw_status.get("enabled") is True,
        "enabledAtMs": raw_status.get("enabledAtMs") if type(raw_status.get("enabledAtMs")) is int else None,
        "expiresAtMs": raw_status.get("expiresAtMs") if type(raw_status.get("expiresAtMs")) is int else None,
    }


def _utf8_json_bytes(obj: Any) -> int:
    return len(json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")) + 1


def _read_tail_regular_file(path: Path, *, max_bytes: int) -> tuple[str, bool]:
    """Read up to the tail `max_bytes` of a regular file without following symlinks."""
    if path.is_symlink():
        raise SecurityBoundaryError("UNSAFE_SYMLINK", f"Refusing symlink: {path}", 400)
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags)
    read_from = 0
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise SecurityBoundaryError("NOT_REGULAR_FILE", f"Expected regular file: {path}", 400)
        size = max(0, int(st.st_size))
        read_from = max(0, size - max_bytes)
        clipped = read_from > 0
        starts_mid_line = False
        if clipped:
            os.lseek(fd, read_from - 1, os.SEEK_SET)
            starts_mid_line = os.read(fd, 1) != b"\n"
        chunks: list[bytes] = []
        remaining = min(size, max_bytes)
        while remaining > 0:
            chunk = os.read(fd, min(16384, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
    finally:
        os.close(fd)
    text = b"".join(chunks).decode("utf-8", errors="replace")
    if starts_mid_line:
        nl = text.find("\n")
        text = text[nl + 1 :] if nl >= 0 else ""
    return text, clipped


def _resolve_allowed_persistent_log_files(
    states: dict[str, tuple[dict[str, Any], dict[str, Any]]] | None = None,
    *,
    plugin_id: str | None = None,
) -> dict[str, str]:
    if plugin_id is not None:
        if states and plugin_id in states:
            st_obj, manifest = states[plugin_id]
            sig_status = st_obj.get("signatureStatus") if isinstance(st_obj, dict) else None
            diag_cfg = resolve_manifest_diagnostics(manifest, plugin_id=plugin_id, signature_status=sig_status)
            log_cfg = resolve_manifest_logging(manifest, plugin_id=plugin_id, signature_status=sig_status)
            if diag_cfg["persistentLog"] and log_cfg["persistent"] and log_cfg["filename"]:
                return {plugin_id: log_cfg["filename"]}
            return {}
        if plugin_id in _LEGACY_FIRST_PARTY_LOG_FILENAMES:
            return {plugin_id: _LEGACY_FIRST_PARTY_LOG_FILENAMES[plugin_id]}
        return {}
    allowed: dict[str, str] = dict(HUB_CORE_LOG_FILENAMES)
    allowed.update(_LEGACY_FIRST_PARTY_LOG_FILENAMES)
    if states:
        for pid, (st_obj, manifest) in states.items():
            sig_status = st_obj.get("signatureStatus") if isinstance(st_obj, dict) else None
            diag_cfg = resolve_manifest_diagnostics(manifest, plugin_id=pid, signature_status=sig_status)
            log_cfg = resolve_manifest_logging(manifest, plugin_id=pid, signature_status=sig_status)
            if diag_cfg["persistentLog"] and log_cfg["persistent"] and log_cfg["filename"]:
                allowed[pid] = log_cfg["filename"]
    return allowed


def _collect_persistent_logs(
    resolved_root: Path,
    hub_base: Path,
    *,
    logs_section: dict[str, Any],
    trunc_reasons: list[str],
    plugin_id: str | None = None,
    allowed_log_files: dict[str, str] | None = None,
) -> bool:
    """Collect and strictly sanitize allowlisted persistent `/data` log entries."""
    effective_files = (
        allowed_log_files
        if allowed_log_files is not None
        else _resolve_allowed_persistent_log_files(plugin_id=plugin_id)
    )
    if plugin_id is not None and plugin_id not in effective_files:
        return False  # Community services use the journal, not private files.
    logs_dir = hub_base / "logs"
    if logs_dir.is_symlink() or not _has_non_symlink_ancestors(logs_dir, resolved_root):
        if logs_dir.is_symlink() or logs_dir.exists():
            logs_section["persistentOmittedFiles"].append({"file": "logs", "reason": "unsafe_symlink"})
            return True
        return False
    if not logs_dir.is_dir():
        return False

    try:
        real_logs_dir = Path(os.path.realpath(logs_dir))
    except OSError:
        logs_section["persistentOmittedFiles"].append({"file": "logs", "reason": "unreadable_dir"})
        return True

    degraded = False
    collected: list[dict[str, Any]] = []
    for service_id, base_name in effective_files.items():
        if plugin_id is not None and plugin_id != service_id:
            continue
        service_entries: list[dict[str, Any]] = []
        for fname in (f"{base_name}.1", base_name):
            candidate = logs_dir / fname
            if candidate.is_symlink():
                logs_section["persistentOmittedFiles"].append({"file": fname, "reason": "unsafe_symlink"})
                degraded = True
                continue
            try:
                real_candidate = Path(os.path.realpath(candidate))
            except OSError:
                logs_section["persistentOmittedFiles"].append({"file": fname, "reason": "unreadable_path"})
                degraded = True
                continue
            if real_candidate.parent != real_logs_dir or real_candidate.name != fname:
                logs_section["persistentOmittedFiles"].append({"file": fname, "reason": "unsafe_symlink"})
                degraded = True
                continue
            if not candidate.exists():
                continue
            if not candidate.is_file():
                logs_section["persistentOmittedFiles"].append({"file": fname, "reason": "not_regular_file"})
                degraded = True
                continue
            try:
                raw_text, clipped = _read_tail_regular_file(candidate, max_bytes=MAX_PERSISTENT_TAIL_BYTES_PER_FILE)
                if clipped and "persistent_tail_limit" not in trunc_reasons:
                    trunc_reasons.append("persistent_tail_limit")
            except PermissionError:
                logs_section["persistentOmittedFiles"].append({"file": fname, "reason": "permission_denied"})
                degraded = True
                continue
            except (SecurityBoundaryError, OSError) as exc:
                reason = exc.code.lower() if isinstance(exc, SecurityBoundaryError) else type(exc).__name__
                logs_section["persistentOmittedFiles"].append({"file": fname, "reason": reason})
                degraded = True
                continue

            logs_section["persistentFilesRead"].append(fname)
            for raw_line in raw_text.splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                match = _PERSISTENT_LINE_RE.match(line)
                if match:
                    ts, lvl, _parsed_svc, msg_body = match.groups()
                else:
                    ts, lvl, msg_body = "", "INFO", line
                sanitized, _drop_reason = sanitize_log_message(msg_body)
                if sanitized is None:
                    logs_section["droppedUnsafeCount"] += 1
                    continue
                service_entries.append({
                    "timestamp": ts,
                    "service": service_id,
                    "level": lvl,
                    "priority": _LEVEL_TO_PRIORITY.get(lvl, "6"),
                    "file": fname,
                    "message": sanitized,
                })

        collected.extend(service_entries)

    logs_section["persistentEntries"].extend(collected)
    return degraded


def _indented_entry_bytes(item: dict[str, Any], indent_spaces: int = 6) -> int:
    pad = " " * indent_spaces
    rendered = "\n".join(pad + ln for ln in json.dumps(item, ensure_ascii=False, indent=2).splitlines()) + ",\n"
    return len(rendered.encode("utf-8"))


def _waterfill_groups_by_bytes(
    items: list[dict[str, Any]],
    group_key: str,
    budget_bytes: int,
) -> tuple[list[dict[str, Any]], int, bool]:
    """Allocate `budget_bytes` across active groups via max-min fair water-filling, retaining newest entries."""
    if not items:
        return [], 0, False
    if budget_bytes <= 0:
        return [], 0, True

    group_order: list[str] = []
    groups: dict[str, list[tuple[int, dict[str, Any], int]]] = {}
    total_demand = 0
    for idx, item in enumerate(items):
        grp_val = str(item.get(group_key) or "")
        cost = _indented_entry_bytes(item)
        total_demand += cost
        if grp_val not in groups:
            groups[grp_val] = []
            group_order.append(grp_val)
        groups[grp_val].append((idx, item, cost))

    if total_demand <= budget_bytes:
        return list(items), total_demand, False

    demands = {g: sum(entry[2] for entry in groups[g]) for g in group_order}
    sorted_groups = sorted(demands.items(), key=lambda kv: kv[1])
    quota: dict[str, int] = {}
    remaining = budget_bytes
    for pos, (grp_val, demand_g) in enumerate(sorted_groups):
        left_count = len(sorted_groups) - pos
        fair_share = remaining // left_count
        if demand_g <= fair_share:
            quota[grp_val] = demand_g
            remaining -= demand_g
        else:
            extra = remaining % left_count
            for rem_pos in range(pos, len(sorted_groups)):
                rem_grp = sorted_groups[rem_pos][0]
                quota[rem_grp] = fair_share + (1 if (rem_pos - pos) < extra else 0)
            remaining = 0
            break

    kept_start: dict[str, int] = {}
    used_by_group: dict[str, int] = {}
    for grp_val in group_order:
        grp_entries = groups[grp_val]
        grp_quota = quota.get(grp_val, 0)
        used = 0
        start_idx = len(grp_entries)
        for cur_idx in range(len(grp_entries) - 1, -1, -1):
            cost = grp_entries[cur_idx][2]
            if used + cost <= grp_quota:
                used += cost
                start_idx = cur_idx
            else:
                break
        kept_start[grp_val] = start_idx
        used_by_group[grp_val] = used

    total_used = sum(used_by_group.values())
    leftover = budget_bytes - total_used
    while leftover > 0:
        candidates: list[tuple[int, str, int]] = []
        for grp_val in group_order:
            start_idx = kept_start[grp_val]
            if start_idx > 0:
                next_cost = groups[grp_val][start_idx - 1][2]
                if next_cost <= leftover:
                    candidates.append((used_by_group[grp_val], grp_val, next_cost))
        if not candidates:
            break
        candidates.sort(key=lambda cand: cand[0])
        _, chosen_grp, chosen_cost = candidates[0]
        kept_start[chosen_grp] -= 1
        used_by_group[chosen_grp] += chosen_cost
        total_used += chosen_cost
        leftover -= chosen_cost

    kept_indexed: list[tuple[int, dict[str, Any]]] = []
    for grp_val in group_order:
        for idx, item, _cost in groups[grp_val][kept_start[grp_val] :]:
            kept_indexed.append((idx, item))
    kept_indexed.sort(key=lambda pair: pair[0])
    kept_items = [item for _idx, item in kept_indexed]
    trimmed = len(kept_items) < len(items)
    return kept_items, total_used, trimmed


def _drop_oldest_from_largest_byte_group(items: list[dict[str, Any]], group_key: str) -> None:
    byte_totals: dict[str, int] = {}
    for item in items:
        grp_val = str(item.get(group_key) or "")
        byte_totals[grp_val] = byte_totals.get(grp_val, 0) + _indented_entry_bytes(item)
    if not byte_totals:
        items.pop(0)
        return
    target_grp = max(byte_totals.items(), key=lambda kv: kv[1])[0]
    for idx, item in enumerate(items):
        if str(item.get(group_key) or "") == target_grp:
            items.pop(idx)
            return
    items.pop(0)


def _enforce_size_budget(
    report: dict[str, Any],
    *,
    max_bytes: int | None = None,
    full_logs: bool = False,
) -> None:
    eff_max_bytes = MAX_DIAGNOSTICS_BYTES if max_bytes is None else max(0, int(max_bytes))
    trunc_reasons: list[str] = report["truncationReasons"]
    logs_obj = report.get("logs") if isinstance(report.get("logs"), dict) else None
    entries = list(logs_obj.get("entries")) if logs_obj and isinstance(logs_obj.get("entries"), list) else []
    persistent_entries = (
        list(logs_obj.get("persistentEntries"))
        if logs_obj and isinstance(logs_obj.get("persistentEntries"), list)
        else []
    )

    if _utf8_json_bytes(report) > eff_max_bytes and logs_obj is not None and (entries or persistent_entries):
        log_trim_reason = "full_log_budget_16mib_trimmed" if full_logs else "log_budget_dynamic_trimmed"
        if log_trim_reason not in trunc_reasons:
            trunc_reasons.append(log_trim_reason)
        report["truncated"] = True

        logs_obj["entries"] = []
        logs_obj["persistentEntries"] = []
        base_non_log_bytes = _utf8_json_bytes(report)
        log_budget = max(0, eff_max_bytes - base_non_log_bytes)

        array_framing_bytes = 8
        j_raw_demand = sum(_indented_entry_bytes(it) for it in entries)
        p_raw_demand = sum(_indented_entry_bytes(it) for it in persistent_entries)
        j_total_demand = (j_raw_demand + array_framing_bytes) if entries else 0
        p_total_demand = (p_raw_demand + array_framing_bytes) if persistent_entries else 0

        if j_total_demand + p_total_demand <= log_budget:
            kept_j = entries
            kept_p = persistent_entries
        else:
            j_base = int(log_budget * JOURNAL_LOG_BASE_RATIO)
            p_base = log_budget - j_base
            if j_total_demand <= j_base:
                j_alloc = j_total_demand
                p_alloc = log_budget - j_alloc
            elif p_total_demand <= p_base:
                p_alloc = p_total_demand
                j_alloc = log_budget - p_alloc
            else:
                j_alloc = j_base
                p_alloc = p_base

            kept_j, used_j, trimmed_j = _waterfill_groups_by_bytes(
                entries, "unit", max(0, j_alloc - array_framing_bytes)
            )
            kept_p, used_p, trimmed_p = _waterfill_groups_by_bytes(
                persistent_entries, "service", max(0, p_alloc - array_framing_bytes)
            )

            actual_j = (used_j + array_framing_bytes) if kept_j else 0
            actual_p = (used_p + array_framing_bytes) if kept_p else 0
            if trimmed_p and actual_j + actual_p < log_budget:
                kept_p, used_p, trimmed_p = _waterfill_groups_by_bytes(
                    persistent_entries,
                    "service",
                    max(0, log_budget - actual_j - array_framing_bytes),
                )
                actual_p = (used_p + array_framing_bytes) if kept_p else 0
            if trimmed_j and actual_j + actual_p < log_budget:
                kept_j, used_j, trimmed_j = _waterfill_groups_by_bytes(
                    entries,
                    "unit",
                    max(0, log_budget - actual_p - array_framing_bytes),
                )

        logs_obj["entries"] = kept_j
        logs_obj["persistentEntries"] = kept_p
        entries = kept_j
        persistent_entries = kept_p

        while _utf8_json_bytes(report) > eff_max_bytes and (entries or persistent_entries):
            j_bytes_now = sum(_indented_entry_bytes(it) for it in entries)
            p_bytes_now = sum(_indented_entry_bytes(it) for it in persistent_entries)
            if entries and (not persistent_entries or j_bytes_now * (1.0 - JOURNAL_LOG_BASE_RATIO) >= p_bytes_now * JOURNAL_LOG_BASE_RATIO):
                _drop_oldest_from_largest_byte_group(entries, "unit")
            else:
                _drop_oldest_from_largest_byte_group(persistent_entries, "service")

    hub_obj = report.get("hub") if isinstance(report.get("hub"), dict) else None
    if _utf8_json_bytes(report) > eff_max_bytes and hub_obj is not None:
        recent_ops = hub_obj.get("recentOperations")
        if isinstance(recent_ops, list) and recent_ops:
            while _utf8_json_bytes(report) > eff_max_bytes and recent_ops:
                recent_ops.pop()
            if "global_budget_trimmed_details" not in trunc_reasons:
                trunc_reasons.append("global_budget_trimmed_details")
        auto_obj = hub_obj.get("autoUpdate") if isinstance(hub_obj.get("autoUpdate"), dict) else None
        if _utf8_json_bytes(report) > eff_max_bytes and auto_obj is not None:
            for field in ("recentHistory", "pausedTargets"):
                arr = auto_obj.get(field)
                if isinstance(arr, list) and arr:
                    arr.clear()
                    if "global_budget_trimmed_details" not in trunc_reasons:
                        trunc_reasons.append("global_budget_trimmed_details")

    preflight_obj = report.get("preflight") if isinstance(report.get("preflight"), dict) else None
    if _utf8_json_bytes(report) > eff_max_bytes and preflight_obj and isinstance(preflight_obj.get("checks"), list):
        for chk in preflight_obj["checks"]:
            if isinstance(chk, dict) and isinstance(chk.get("summary"), str) and len(chk["summary"]) > 80:
                chk["summary"] = chk["summary"][:79] + "…"
        if "global_budget_trimmed_details" not in trunc_reasons:
            trunc_reasons.append("global_budget_trimmed_details")
        if _utf8_json_bytes(report) > eff_max_bytes:
            preflight_obj["checks"] = []

    plugins_obj = report.get("plugins") if isinstance(report.get("plugins"), dict) else None
    if _utf8_json_bytes(report) > eff_max_bytes and plugins_obj and isinstance(plugins_obj.get("packages"), list):
        plugins_obj["packages"] = [
            {
                "id": p.get("id"),
                "status": p.get("status"),
                "serviceStatus": (
                    {
                        "unit": p["serviceStatus"].get("unit"),
                        "activeState": p["serviceStatus"].get("activeState"),
                    }
                    if isinstance(p.get("serviceStatus"), dict)
                    else None
                ),
            }
            for p in plugins_obj["packages"]
            if isinstance(p, dict)
        ]
        if "global_budget_trimmed_plugins" not in trunc_reasons:
            trunc_reasons.append("global_budget_trimmed_plugins")
        if _utf8_json_bytes(report) > eff_max_bytes:
            plugins_obj["packages"] = []

    if _utf8_json_bytes(report) > eff_max_bytes and hub_obj is not None:
        for field in ("marketSources", "nativeProjectionKeys"):
            arr = hub_obj.get(field)
            if isinstance(arr, list) and arr:
                arr.clear()
                if "global_budget_trimmed_details" not in trunc_reasons:
                    trunc_reasons.append("global_budget_trimmed_details")
            if _utf8_json_bytes(report) <= eff_max_bytes:
                break
    if trunc_reasons:
        report["truncated"] = True
    if _utf8_json_bytes(report) > eff_max_bytes:
        raise SecurityBoundaryError("DIAGNOSTICS_BUDGET_EXCEEDED", "诊断摘要超过导出上限，请缩小导出范围", int(HTTPStatus.REQUEST_ENTITY_TOO_LARGE))


def _probe_socket_healthz(
    *,
    resolved_root: Path,
    sock_posix: str,
    health_path: str,
    eff_execute: bool,
    healthz_prober: Callable[[str, str, float], dict[str, Any]] | None,
    deadline_monotonic: float,
    proxy_user: str = "www-data",
) -> tuple[dict[str, Any], dict[str, Any]]:
    sock_info = _inspect_unix_socket(resolved_root, sock_posix, proxy_user=proxy_user)
    if healthz_prober is None and not eff_execute:
        return sock_info, {
            "status": "skipped_offline",
            "reachable": None,
            "httpStatus": None,
            "latencyMs": None,
            "deferUpdate": None,
            "deferReason": None,
            "error": None,
        }
    remaining = deadline_monotonic - time.monotonic()
    if remaining <= 0.05:
        return sock_info, {
            "status": "skipped_deadline",
            "reachable": None,
            "httpStatus": None,
            "latencyMs": None,
            "deferUpdate": None,
            "deferReason": None,
            "error": None,
        }
    if healthz_prober is None and not sock_info["present"]:
        return sock_info, {
            "status": "socket_missing",
            "reachable": False,
            "httpStatus": None,
            "latencyMs": None,
            "deferUpdate": None,
            "deferReason": None,
            "error": None,
        }
    timeout_sec = min(PER_PLUGIN_HEALTHZ_TIMEOUT_SEC, remaining)
    prober = healthz_prober or _default_healthz_prober
    try:
        raw = prober(sock_posix, _safe_health_path(health_path), timeout_sec)
        return sock_info, _normalize_healthz_result(raw, default_status="error")
    except Exception as exc:
        return sock_info, {
            "status": "error",
            "reachable": False,
            "httpStatus": None,
            "latencyMs": None,
            "deferUpdate": None,
            "deferReason": None,
            "error": type(exc).__name__,
        }


def _read_web_apps_readonly(hub_base: Path, resolved_root: Path) -> dict[str, Any]:
    proxy_sock = _inspect_unix_socket(resolved_root, native_entry.WEBAPP_PROXY_SOCKET)
    web_apps_file = hub_base / "web-apps.json"
    if hub_base.is_symlink() or web_apps_file.is_symlink():
        return {
            "status": "unsafe_symlink",
            "count": 0,
            "pinnedCount": 0,
            "modes": {},
            "proxySocket": proxy_sock,
            "cards": [],
        }
    if not web_apps_file.exists():
        return {
            "status": "absent",
            "count": 0,
            "pinnedCount": 0,
            "modes": {},
            "proxySocket": proxy_sock,
            "cards": [],
        }
    from .web_apps import load_web_apps_document

    try:
        doc = load_web_apps_document(hub_base)
    except Exception:
        return {
            "status": "corrupted",
            "count": 0,
            "pinnedCount": 0,
            "modes": {},
            "proxySocket": proxy_sock,
            "cards": [],
        }
    cards: list[dict[str, Any]] = []
    modes: dict[str, int] = {}
    pinned_count = 0
    for item in doc.get("apps", []):
        if not isinstance(item, dict):
            continue
        mode = str(item.get("openMode") or "unknown")
        modes[mode] = modes.get(mode, 0) + 1
        pinned = item.get("pinned") is True
        if pinned:
            pinned_count += 1
        target = item.get("target") if isinstance(item.get("target"), dict) else {}
        cards.append(
            {
                "key": str(item.get("key") or ""),
                "id": int(item.get("id") or 0),
                "openMode": mode,
                "scheme": str(target.get("scheme") or "http"),
                "port": int(target.get("port") or 0),
                "pinned": pinned,
            }
        )
    return {
        "status": "ok",
        "count": len(cards),
        "pinnedCount": pinned_count,
        "modes": modes,
        "proxySocket": proxy_sock,
        "cards": cards[:64],
    }


class InvalidDiagnosticPlugin(ValueError):
    """The plugin selector is not a valid manifest ID."""


class DiagnosticPluginNotFound(ValueError):
    """No eligible managed state for this user and plugin."""


def collect_diagnostics(
    *,
    installer: HubInstaller | None = None,
    root: Path = Path("/"),
    catalog_dir: Path | None = None,
    public_key: Path | None = None,
    user_id: str = "u10001",
    execute_system: bool = False,
    plugin_id: str | None = None,
    include_logs: bool = False,
    window_minutes: int = DEFAULT_LOG_WINDOW_MINUTES,
    full_logs: bool = False,
    log_runner: Callable[[str, int, float], Any] | None = None,
    service_inspector: Callable[[str], Any] | None = None,
    healthz_prober: Callable[[str, str, float], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Collect a bounded, strictly read-only, allowlisted diagnostics JSON snapshot."""
    if installer is not None:
        raw_root = installer.root
        eff_catalog_dir = installer.catalog_dir
        eff_public_key = installer.public_key
        eff_uid = installer.user_id
        raw_exec = bool(installer.execute_system)
        svc_fn = service_inspector
    else:
        raw_root = root
        eff_uid = user_id if user_id.startswith("u") else f"u{user_id}"
        eff_catalog_dir = catalog_dir or (raw_root / "data/plugin/plugin-hub/catalog")
        eff_public_key = public_key or (raw_root / "data/plugin/plugin-hub/trusted-repository-public.pem")
        raw_exec = bool(execute_system)
        svc_fn = service_inspector

    resolved_root = raw_root.resolve() if not raw_root.is_symlink() else raw_root
    isolated_root = raw_root.is_symlink() or (resolved_root != Path("/").resolve())
    eff_execute = False if isolated_root else raw_exec

    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if plugin_id is not None:
        if not isinstance(plugin_id, str) or not PLUGIN_ID_RE.fullmatch(plugin_id):
            raise InvalidDiagnosticPlugin("无效的插件 ID")
        state = _read_states_readonly(resolved_root, eff_uid, plugin_id).get(plugin_id)
        if not state:
            raise DiagnosticPluginNotFound("该用户没有可诊断的已安装受管插件")
        st_obj, manifest = state
        unit = manifest["service"]
        sig_status = st_obj.get("signatureStatus") if isinstance(st_obj, dict) else None
        expected_unit = resolve_manifest_diagnostics(manifest, plugin_id=plugin_id, signature_status=sig_status)["unit"]
        unit_allowed = unit == expected_unit
        extra_units = {expected_unit} if unit_allowed else frozenset()
        status = ((_normalize_service_inspector_result(unit, svc_fn(unit)) if svc_fn else
                   _batch_inspect_services([unit], eff_execute, extra_allowed_units=extra_units)[unit]) if unit_allowed else
                  _make_service_status(unit, allowed=False))
        report = {
            "scope": {"pluginId": plugin_id},
            "reviewNotice": "仅包含所选插件的版本、服务状态，以及您主动勾选的日志。"
                            "不会自动上传；分享前请预览并复核内容。",
            "sectionStatus": {"plugins": "ok", "logs": "skipped"},
            "hub": {"version": HUB_VERSION},
            "plugins": {"packages": [{"id": plugin_id, "installedVersion": manifest["version"],
                                      "service": unit, "serviceStatus": status,
                                      "managed": True, "status": "installed"}]},
        }
        scoped_log_files = _resolve_allowed_persistent_log_files({plugin_id: state}, plugin_id=plugin_id)
        return _finish_diagnostics(report, resolved_root, generated_at, [unit] if unit_allowed else [], include_logs,
                                   window_minutes, full_logs, eff_execute, log_runner, plugin_id,
                                   unsupported_unit=None if unit_allowed else unit,
                                   extra_allowed_units=extra_units,
                                   allowed_log_files=scoped_log_files)

    section_status: dict[str, str] = {
        "host": "ok",
        "preflight": "ok",
        "hub": "ok",
        "plugins": "ok",
        "logs": "skipped",
    }

    # 1. Host summary (strictly allowlisted, zero secret/env dumps, zero HDD wakeup)
    host_info: dict[str, Any] = {
        "architecture": platform.machine() or "unknown",
        "kernel": platform.release() or "unknown",
        "pythonVersion": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        "isolatedRoot": isolated_root,
    }
    try:
        os_rel = _read_os_release_allowlist(resolved_root)
        if os_rel:
            host_info["osRelease"] = os_rel
        if not isolated_root:
            uptime_sec = _read_proc_uptime_sec()
            if uptime_sec is not None:
                host_info["uptimeSec"] = uptime_sec
            load_avg = _read_proc_loadavg()
            if load_avg is not None:
                host_info["loadAvg"] = load_avg
            mem = _read_proc_mem_allowlist()
            if mem:
                host_info["memory"] = mem
            tmp_usage = _safe_disk_usage(Path("/tmp"))
            if tmp_usage:
                host_info["tmpDisk"] = tmp_usage
            run_usage = _safe_disk_usage(Path("/run"))
            if run_usage:
                host_info["runDisk"] = run_usage
            pool_mounted, pool_fs = _read_proc_pool0_mount()
            host_info["pool0Mounted"] = pool_mounted
            if pool_fs:
                host_info["pool0FsType"] = pool_fs
        probe_dir = deploy_mod._nearest_existing_dir(resolved_root / "data")
        usage = shutil.disk_usage(probe_dir)
        host_info["dataDisk"] = {
            "totalBytes": int(usage.total),
            "freeBytes": int(usage.free),
        }
    except Exception:
        section_status["host"] = "degraded"

    # 2. Preflight summary (read-only)
    preflight_section: dict[str, Any] = {"ok": False, "summary": {}, "checks": []}
    try:
        pre = deploy_mod.run_preflight(raw_root, user_id=eff_uid)
        preflight_section = {
            "ok": bool(pre.get("ok")),
            "summary": pre.get("summary") or {},
            "checks": [
                {
                    "id": str(c.get("id", "")),
                    "status": str(c.get("status", "")),
                    "summary": str(c.get("summary", ""))[:180],
                }
                for c in (pre.get("checks") or [])
                if isinstance(c, dict)
            ],
        }
    except Exception as exc:
        section_status["preflight"] = "degraded"
        preflight_section = {"ok": False, "error": type(exc).__name__, "summary": {}, "checks": []}

    # 3. Hub state, trust anchor, update/auto-update, market sources, recent operations, sockets & systemd services
    hub_base = resolved_root / "data/plugin/plugin-hub"
    anchor_file = hub_base / native_entry.TRUSTED_PUBLIC_KEY_FILE
    trust_info: dict[str, Any] = {"present": False, "valid": False, "sha256": None, "error": None}
    try:
        if hub_base.is_symlink() or anchor_file.is_symlink():
            trust_info["error"] = "UNSAFE_SYMLINK"
            section_status["hub"] = "degraded"
        elif anchor_file.is_file():
            trust_info["present"] = True
            trust_info["sha256"] = public_key_der_sha256(anchor_file)
            trust_info["valid"] = True
    except (SignatureError, OSError) as exc:
        trust_info["error"] = type(exc).__name__
        section_status["hub"] = "degraded"

    proj_file = hub_base / "native-projections.json"
    proj_keys: list[str] = []
    proj_status = "absent"
    allowed_fixed_proj = set(RESERVED_FIRST_PARTY_PROJECTION_KEYS.values())
    if hub_base.is_symlink() or proj_file.is_symlink():
        proj_status = "unsafe_symlink"
        section_status["hub"] = "degraded"
    elif proj_file.is_file():
        try:
            raw_proj = json.loads(read_regular_file_bytes(proj_file, max_bytes=256 * 1024).decode("utf-8"))
            if isinstance(raw_proj, dict):
                proj_keys = sorted(
                    k
                    for k in raw_proj
                    if isinstance(k, str)
                    and (k in allowed_fixed_proj or _EXTERNAL_PROJ_RE.fullmatch(k) or _WEB_APP_PROJ_RE.fullmatch(k))
                )
                proj_status = "ok"
            else:
                proj_status = "corrupted"
                section_status["hub"] = "degraded"
        except Exception:
            proj_status = "corrupted"
            section_status["hub"] = "degraded"

    files_presence = {
        "nativeEntryJson": _is_regular_present(hub_base / "native-entry.json"),
        "nativeAccessJson": _is_regular_present(hub_base / "native-access.json"),
        "nativeProjectionsJson": _is_regular_present(proj_file),
        "webAppsJson": _is_regular_present(hub_base / "web-apps.json"),
        "trustedPublicKey": _is_regular_present(anchor_file),
        "gatewayProxyToken": _is_regular_present(hub_base / "gateway-proxy-token"),
        "sessionSigningKey": _is_regular_present(hub_base / native_entry.HUB_SESSION_SIGNING_KEY_FILE),
        "lanAuthJson": _is_regular_present(hub_base / "security/lan-auth.json"),
        "lanTlsCert": _is_regular_present(hub_base / "tls/lan-cert.pem"),
        "bootRestoreScript": _is_regular_present(hub_base / "boot-restore.sh"),
        "restoreCron": _is_regular_present(resolved_root / "etc/cron.d/xiaomi-plugin-hub-restore"),
        "poolHotplugHook": _is_regular_present(resolved_root / "etc/syshotplug/pool/50.xiaomi-plugin-hub"),
        "updateService": _is_regular_present(resolved_root / "etc/systemd/system/xiaomi-plugin-hub-update.service"),
        "deployScript": _is_regular_present(hub_base / "current/scripts/deploy.sh"),
        "nginxConf": _is_regular_present(resolved_root / "etc/nginx/conf.d/luci/xiaomi-plugin-hub.conf"),
    }

    developer_mode_summary = _read_developer_mode_readonly(hub_base)
    hub_update_summary = _read_hub_update_readonly(hub_base)
    auto_update_summary = _read_auto_update_readonly(hub_base)
    market_sources_summary, source_pkg_versions, official_cached_cat = _read_market_sources_readonly(
        hub_base, eff_catalog_dir, eff_public_key, trust_info
    )
    recent_operations_summary = _read_recent_operations_readonly(hub_base)
    docker_mount_guard_summary = read_docker_mount_guard_status(resolved_root)
    if isinstance(docker_mount_guard_summary.get("detail"), str):
        docker_mount_guard_summary["detail"] = sanitize_diagnostic_text(
            docker_mount_guard_summary["detail"],
            max_chars=200,
        )
    if isinstance(docker_mount_guard_summary.get("dataRootDisplay"), str):
        docker_mount_guard_summary["dataRootDisplay"] = sanitize_diagnostic_text(
            docker_mount_guard_summary["dataRootDisplay"],
            max_chars=200,
        )
    if docker_mount_guard_summary.get("status") in (
        "restart_failed",
        "already_attempted_still_degraded",
    ):
        section_status["hub"] = "degraded"

    web_apps_summary = _read_web_apps_readonly(hub_base, resolved_root)
    if web_apps_summary.get("status") in ("unsafe_symlink", "corrupted"):
        section_status["hub"] = "degraded"

    # Read managed states early so all systemd service units can be inspected in a single batch call.
    states = _read_states_readonly(resolved_root, eff_uid)
    registry = _read_registry_readonly(resolved_root, eff_uid)
    retained_watermarks = _read_retained_watermarks_readonly(hub_base, eff_uid)

    hub_units = {
        "hub": "xiaomi-plugin-hub.service",
        "restore": "xiaomi-plugin-hub-restore.service",
        "update": "xiaomi-plugin-hub-update.service",
    }
    units_to_inspect: list[str] = [
        *hub_units.values(),
        *DEPENDENCY_DIAGNOSTIC_UNITS.values(),
    ]
    extra_allowed_units: set[str] = set()
    for pid, (st_obj, manifest) in sorted(states.items()):
        unit_name = manifest["service"]
        sig_status = st_obj.get("signatureStatus") if isinstance(st_obj, dict) else None
        if _is_allowed_managed_unit(unit_name, pid, manifest=manifest, signature_status=sig_status):
            units_to_inspect.append(unit_name)
            extra_allowed_units.add(unit_name)

    if svc_fn is not None:
        inspected_services = {
            u: _normalize_service_inspector_result(u, svc_fn(u))
            for u in dict.fromkeys(units_to_inspect)
        }
    else:
        inspected_services = _batch_inspect_services(
            units_to_inspect,
            eff_execute,
            extra_allowed_units=extra_allowed_units,
        )

    healthz_deadline = time.monotonic() + TOTAL_HEALTHZ_DEADLINE_SEC
    hub_sock_info, hub_healthz = _probe_socket_healthz(
        resolved_root=resolved_root,
        sock_posix="/run/xiaomi-plugin-hub/http.sock",
        health_path="/healthz",
        eff_execute=eff_execute,
        healthz_prober=healthz_prober,
        deadline_monotonic=healthz_deadline,
    )

    hub_section: dict[str, Any] = {
        "version": HUB_VERSION,
        "trustAnchor": trust_info,
        "nativeProjectionsStatus": proj_status,
        "nativeProjectionKeys": proj_keys,
        "filesPresence": files_presence,
        "developerMode": developer_mode_summary,
        "update": hub_update_summary,
        "autoUpdate": auto_update_summary,
        "marketSources": market_sources_summary,
        "recentOperations": recent_operations_summary,
        "dockerMountGuard": docker_mount_guard_summary,
        "webApps": web_apps_summary,
        "unixSocket": hub_sock_info,
        "healthz": hub_healthz,
        "services": {
            key: inspected_services.get(unit, _make_service_status(unit))
            for key, unit in hub_units.items()
        },
        "dependencyServices": {
            key: inspected_services.get(unit, _make_service_status(unit))
            for key, unit in DEPENDENCY_DIAGNOSTIC_UNITS.items()
        },
    }

    # 4. Plugins allowlisted summary (official catalog + all remaining managed states)
    packages_summary: list[dict[str, Any]] = []
    official_count = sum(
        1
        for k, rec in registry.items()
        if isinstance(rec, dict) and k not in states and k != "communitystore"
    )
    publisher_fp = _resolve_publisher_fingerprint(hub_base, trust_info.get("sha256"))
    legacy_fp = trust_info.get("sha256")

    def _build_managed_plugin_entry(
        pid: str,
        st_obj: dict[str, Any],
        manifest: dict[str, Any],
        *,
        catalog_version: str | None,
    ) -> dict[str, Any]:
        sig_status, signer_fp, source_id, source_name = _state_signer_and_source(
            st_obj, publisher_fp, legacy_fp
        )
        projected = bool(
            native_entry.socket_bridge_enabled(manifest)
            and st_obj.get("nativeProjected") is True
        )
        proj_key = native_entry.plugin_projection_key(pid, manifest) if projected else None
        unit_name = manifest["service"]
        unit_allowed = _is_allowed_managed_unit(
            unit_name,
            pid,
            manifest=manifest,
            signature_status=sig_status,
        )
        svc_status = (
            inspected_services.get(unit_name, _make_service_status(unit_name))
            if unit_allowed
            else _make_service_status(unit_name, allowed=False)
        )
        wm = retained_watermarks.get(pid) or {}
        stored_dv = wm.get("storedDataVersion")
        if stored_dv is None and type(manifest.get("dataVersion")) is int and manifest["dataVersion"] >= 1:
            stored_dv = manifest["dataVersion"]
        inst_at = st_obj.get("installedAt")
        installed_at = int(inst_at) if isinstance(inst_at, int) and not isinstance(inst_at, bool) else None

        bridge_enabled = native_entry.socket_bridge_enabled(manifest)
        sock_info: dict[str, Any] | None = None
        healthz_info: dict[str, Any] | None = None
        if bridge_enabled:
            sock_posix = native_entry.plugin_socket_path(pid, manifest)
            bridge_cfg = resolve_manifest_bridge(manifest, app_id=pid)
            sock_info, healthz_info = _probe_socket_healthz(
                resolved_root=resolved_root,
                sock_posix=sock_posix,
                health_path=manifest.get("healthPath"),
                eff_execute=eff_execute,
                healthz_prober=healthz_prober,
                deadline_monotonic=healthz_deadline,
                proxy_user="www-data" if bridge_cfg["isLegacyFirstPartyBridge"] else "root",
            )

        eff_cat_ver = (
            catalog_version
            if source_id == OFFICIAL and catalog_version is not None
            else source_pkg_versions.get((source_id, pid))
        )
        return {
            "id": pid,
            "name": str(manifest.get("name") or pid),
            "status": "installed",
            "managed": True,
            "catalogVersion": eff_cat_ver,
            "installedVersion": str(manifest.get("version") or ""),
            "sourceId": source_id,
            "sourceName": source_name,
            "signatureStatus": sig_status,
            "signerFingerprint": signer_fp,
            "installedAt": installed_at,
            "dataVersion": manifest.get("dataVersion") if type(manifest.get("dataVersion")) is int else None,
            "minDataVersion": manifest.get("minDataVersion") if type(manifest.get("minDataVersion")) is int else None,
            "storedDataVersion": stored_dv,
            "nativeProjected": projected,
            "nativeProjectionKey": proj_key,
            "service": unit_name,
            "serviceStatus": svc_status,
            "filesPresence": {
                "serviceUnit": _is_regular_present(resolved_root / f"etc/systemd/system/{unit_name}"),
                "nginxConf": _is_regular_present(resolved_root / f"etc/nginx/conf.d/luci/{manifest['nginx']}"),
            },
            "unixSocket": sock_info,
            "healthz": healthz_info,
        }

    try:
        local_cat: dict[str, Any] | None = None
        local_cat_err: Exception | None = None
        try:
            local_cat = load_verified_catalog(eff_catalog_dir, eff_public_key)
        except Exception as exc:
            local_cat_err = exc
        if eff_catalog_dir in (hub_base / "catalog", raw_root / "data/plugin/plugin-hub/catalog") and official_cached_cat is not None:
            if local_cat is None or int(official_cached_cat.get("generatedAt") or 0) >= int(
                local_cat.get("generatedAt") or 0
            ):
                verified_cat = official_cached_cat
            else:
                verified_cat = local_cat
        elif local_cat is not None:
            verified_cat = local_cat
        else:
            assert local_cat_err is not None
            raise local_cat_err
        seen_plugin_ids: set[str] = set()
        for pkg in verified_cat.get("packages") or []:
            pid = str(pkg.get("id", ""))
            seen_plugin_ids.add(pid)
            st_pair = states.get(pid)
            if st_pair is not None:
                packages_summary.append(
                    _build_managed_plugin_entry(
                        pid,
                        st_pair[0],
                        st_pair[1],
                        catalog_version=str(pkg.get("version", "")) or None,
                    )
                )
            else:
                ext_rec = registry.get(pid)
                is_external = isinstance(ext_rec, dict) and isinstance(ext_rec.get("info"), dict)
                wm = retained_watermarks.get(pid) or {}
                packages_summary.append({
                    "id": pid,
                    "name": str(pkg.get("name", pid)),
                    "status": "external" if is_external else "not_installed",
                    "managed": False,
                    "catalogVersion": str(pkg.get("version", "")) or None,
                    "installedVersion": None,
                    "sourceId": OFFICIAL,
                    "sourceName": OFFICIAL_NAME,
                    "signatureStatus": None,
                    "signerFingerprint": None,
                    "installedAt": None,
                    "dataVersion": pkg.get("dataVersion") if type(pkg.get("dataVersion")) is int else None,
                    "minDataVersion": pkg.get("minDataVersion") if type(pkg.get("minDataVersion")) is int else None,
                    "storedDataVersion": wm.get("storedDataVersion"),
                    "nativeProjected": False,
                    "nativeProjectionKey": None,
                    "service": None,
                    "serviceStatus": None,
                    "filesPresence": None,
                    "unixSocket": None,
                    "healthz": None,
                })

        for pid, (st_obj, manifest) in sorted(states.items()):
            if pid not in seen_plugin_ids:
                packages_summary.append(
                    _build_managed_plugin_entry(pid, st_obj, manifest, catalog_version=None)
                )

        plugins_section: dict[str, Any] = {
            "catalogAvailable": True,
            "officialAppCount": official_count,
            "installedCount": sum(1 for p in packages_summary if p.get("managed") is True),
            "unhealthyCount": 0,
            "packages": packages_summary,
        }
    except Exception as exc:
        section_status["plugins"] = "degraded"
        for pid, (st_obj, manifest) in sorted(states.items()):
            packages_summary.append(
                _build_managed_plugin_entry(pid, st_obj, manifest, catalog_version=None)
            )
        plugins_section = {
            "catalogAvailable": False,
            "catalogErrorCode": type(exc).__name__,
            "officialAppCount": official_count,
            "installedCount": len(packages_summary),
            "unhealthyCount": 0,
            "packages": packages_summary,
        }

    unhealthy_count = 0
    for pkg in packages_summary:
        if pkg.get("managed") is not True:
            continue
        svc_st = pkg.get("serviceStatus") if isinstance(pkg.get("serviceStatus"), dict) else {}
        active_st = str(svc_st.get("activeState") or "unknown")
        hz = pkg.get("healthz") if isinstance(pkg.get("healthz"), dict) else None
        svc_bad = active_st != "active" and active_st != "unknown"
        hz_bad = bool(hz and (hz.get("reachable") is False or hz.get("status") in ("unhealthy", "error", "socket_missing")))
        if svc_bad or hz_bad:
            unhealthy_count += 1
    plugins_section["unhealthyCount"] = unhealthy_count

    targets = ["xiaomi-plugin-hub.service", "xiaomi-plugin-hub-restore.service",
               BOOT_RESTORE_SYSLOG_TARGET, "xiaomi-plugin-hub-update.service"]
    targets.extend(
        manifest["service"]
        for pid, (st_obj, manifest) in sorted(states.items())
        if _is_allowed_managed_unit(
            manifest["service"],
            pid,
            manifest=manifest,
            signature_status=st_obj.get("signatureStatus") if isinstance(st_obj, dict) else None,
        )
    )
    report = {"sectionStatus": section_status, "reviewNotice": REVIEW_NOTICE, "host": host_info,
              "preflight": preflight_section, "hub": hub_section, "plugins": plugins_section}
    allowed_log_files = _resolve_allowed_persistent_log_files(states)
    return _finish_diagnostics(report, resolved_root, generated_at, targets, include_logs,
                               window_minutes, full_logs, eff_execute, log_runner,
                               extra_allowed_units=extra_allowed_units,
                               allowed_log_files=allowed_log_files)


def _finish_diagnostics(
    report: dict[str, Any], resolved_root: Path, generated_at: str, targets: list[str],
    include_logs: bool, window_minutes: int, full_logs: bool, eff_execute: bool,
    log_runner: Callable[[str, int, float], Any] | None, plugin_id: str | None = None,
    unsupported_unit: str | None = None,
    extra_allowed_units: set[str] | frozenset[str] = frozenset(),
    allowed_log_files: dict[str, str] | None = None,
) -> dict[str, Any]:
    section_status = report["sectionStatus"]
    trunc_reasons: list[str] = []
    clamped_window = max(MIN_LOG_WINDOW_MINUTES, min(int(window_minutes), MAX_LOG_WINDOW_MINUTES))
    effective_full_logs = bool(full_logs)
    effective_max_bytes = MAX_FULL_DIAGNOSTICS_BYTES if effective_full_logs else MAX_DIAGNOSTICS_BYTES
    fetch_limit = MAX_FULL_LOG_FETCH_ENTRIES_PER_UNIT if effective_full_logs else MAX_LOG_FETCH_ENTRIES_PER_UNIT
    per_unit_timeout = FULL_PER_UNIT_LOG_TIMEOUT_SEC if effective_full_logs else PER_UNIT_LOG_TIMEOUT_SEC
    total_log_deadline = FULL_TOTAL_LOG_DEADLINE_SEC if effective_full_logs else TOTAL_LOG_DEADLINE_SEC

    logs_section: dict[str, Any] = {
        "enabled": bool(include_logs),
        "windowMinutes": clamped_window,
        "unitsQueried": [],
        "entries": [],
        "persistentFilesRead": [],
        "persistentEntries": [],
        "persistentOmittedFiles": [],
        "droppedUnsafeCount": 0,
        "omittedUnits": [],
    }
    if include_logs:
        target_units = list(
            dict.fromkeys(
                target for target in targets
                if _is_allowed_log_target(target, extra_allowed_units=extra_allowed_units)
            )
        )
        if unsupported_unit is not None:
            logs_section["omittedUnits"].append({"unit": unsupported_unit, "reason": "unsupported_service_unit"})
            section_status["logs"] = "degraded"
        elif not eff_execute and log_runner is None:
            section_status["logs"] = "skipped_offline"
        else:
            section_status["logs"] = "ok"
            start_monotonic = time.monotonic()
            for unit in target_units:
                elapsed = time.monotonic() - start_monotonic
                remaining = total_log_deadline - elapsed
                if remaining <= 0.1:
                    logs_section["omittedUnits"].append({"unit": unit, "reason": "total_deadline_exceeded"})
                    section_status["logs"] = "degraded"
                    if "logs_total_deadline_exceeded" not in trunc_reasons:
                        trunc_reasons.append("logs_total_deadline_exceeded")
                    continue
                logs_section["unitsQueried"].append(unit)
                unit_timeout = min(per_unit_timeout, remaining)
                try:
                    if log_runner is not None:
                        proc = log_runner(unit, clamped_window, unit_timeout)
                    else:
                        proc = _default_log_runner(
                            unit,
                            clamped_window,
                            unit_timeout,
                            max_entries=fetch_limit + 1,  # Lookahead distinguishes an exact fit from truncation.
                            extra_allowed_units=extra_allowed_units,
                        )
                except (subprocess.TimeoutExpired, TimeoutError):
                    logs_section["omittedUnits"].append({"unit": unit, "reason": "timeout"})
                    section_status["logs"] = "degraded"
                    continue
                except FileNotFoundError:
                    logs_section["omittedUnits"].append({"unit": unit, "reason": "journalctl_unavailable"})
                    section_status["logs"] = "degraded"
                    continue
                except PermissionError:
                    logs_section["omittedUnits"].append({"unit": unit, "reason": "permission_denied"})
                    section_status["logs"] = "degraded"
                    continue
                except OSError as exc:
                    logs_section["omittedUnits"].append({"unit": unit, "reason": type(exc).__name__})
                    section_status["logs"] = "degraded"
                    continue

                if getattr(proc, "returncode", 1) != 0:
                    logs_section["omittedUnits"].append({"unit": unit, "reason": f"exit_{getattr(proc, 'returncode', 1)}"})
                    section_status["logs"] = "degraded"
                    continue

                if getattr(proc, "stderr", "") == "byte_limit" and "journal_byte_limit" not in trunc_reasons:
                    trunc_reasons.append("journal_byte_limit")
                raw_stdout = getattr(proc, "stdout", "") or ""
                if isinstance(raw_stdout, bytes):
                    raw_stdout = raw_stdout.decode("utf-8", errors="replace")
                unit_entries: list[dict[str, Any]] = []
                # Journal JSON is LF-delimited; U+2028 or U+0085 inside a JSON string
                # is message content, not another journal entry.
                raw_lines = raw_stdout.removesuffix("\n").split("\n") if raw_stdout else []
                if len(raw_lines) > fetch_limit:
                    raw_lines = raw_lines[-fetch_limit:]
                    if "per_unit_fetch_limit_reached" not in trunc_reasons:
                        trunc_reasons.append("per_unit_fetch_limit_reached")
                for raw_line in raw_lines:
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        logs_section["droppedUnsafeCount"] += 1
                        continue
                    if not isinstance(rec, dict):
                        logs_section["droppedUnsafeCount"] += 1
                        continue
                    sanitized, _drop_reason = sanitize_log_message(rec.get("MESSAGE"))
                    if sanitized is None:
                        logs_section["droppedUnsafeCount"] += 1
                        continue
                    unit_entries.append({
                        "timestamp": _format_journal_timestamp(rec.get("__REALTIME_TIMESTAMP")),
                        "unit": unit,
                        "priority": str(rec.get("PRIORITY", ""))[:4],
                        "message": sanitized,
                    })
                logs_section["entries"].extend(unit_entries)

        if unsupported_unit is None and _collect_persistent_logs(
            resolved_root,
            resolved_root / "data/plugin/plugin-hub",
            logs_section=logs_section,
            plugin_id=plugin_id,
            trunc_reasons=trunc_reasons,
            allowed_log_files=allowed_log_files,
        ):
            section_status["logs"] = "degraded"

    report.update({
        "schemaVersion": DIAGNOSTICS_SCHEMA_VERSION,
        "generatedAt": generated_at,
        "options": {
            "includeLogs": bool(include_logs),
            "windowMinutes": clamped_window,
            "fullLogs": effective_full_logs,
            "maxBytes": effective_max_bytes,
        },
        "truncated": bool(trunc_reasons),
        "truncationReasons": trunc_reasons,
        "logs": logs_section,
    })
    _enforce_size_budget(report, max_bytes=effective_max_bytes, full_logs=effective_full_logs)
    return report

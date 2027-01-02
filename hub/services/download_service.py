"""First-party zero-trust backend for Download Workbenches (`qbittorrent` & `motrix`).

Security & Functional Invariants:
- `savePath` strictly anchored inside the owner's external data pool via `DataPoolSandbox`.
- `sourceUri` protocol allowlist (`magnet:`, `https://`, `http://`) with strict SSRF defense blocking
  `file://`, loopback (`127.0.0.0/8`, `::1`, `localhost`), unspecified (`0.0.0.0`), link-local metadata
  (`169.254.0.0/16`), and private LAN RFC 1918 addresses (including magnet `xs=` / `as=` / `tr=` URLs).
- Zero-secret engine bridge: internal qBittorrent / Motrix RPC credentials (`operator-token`) are loaded
  exclusively on the backend via `read_regular_file_bytes` (`O_NOFOLLOW`) and never exposed to clients.
- Type B completion confirmation (`confirming -> completed` only after disk payload integrity check),
  4-state filtering (`all`, `downloading`, `completed`, `stopped`), and bounded speed limit persistence.
"""

from __future__ import annotations

import argparse
import base64
import copy
import hashlib
import http.cookiejar
import inspect
import ipaddress
import json
import logging
import math
import os
import re
import secrets
import shutil
import socket
import stat
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http import HTTPStatus
from pathlib import Path, PurePosixPath
from typing import Any, Protocol
from collections.abc import Callable

from ..download_labels import MANAGED_CONTAINER_LABEL_KEY, MANAGED_PROVIDER_LABEL_KEY
from ..notification_reporter import HubNotificationReporter
from ..operations import (
    ACTIVE_OP_STATUSES,
    DockerPullProgressParser,
    OperationConflictError,
    build_operation_public_view,
    reconcile_interrupted_operations,
    run_streaming_command,
    save_operation_state_snapshot,
)
from ..security import (
    DataPoolSandbox,
    WINDOWS_RESERVED_DEVICE_NAMES,
    SecurityBoundaryError,
    ZeroTrustPluginHTTPServer,
    ZeroTrustPluginRequestHandler,
    atomic_write_private_bytes,
    ensure_private_dir,
    is_forbidden_ssrf_ip,
    load_native_access_and_proxy_token,
    read_private_json,
    read_regular_file_bytes,
    resolve_data_owner_ids,
    sigterm_shutdown_context,
    unwrap_ip_addresses,
)

try:
    from .. import log_utils as _dl_log_utils
except ImportError:  # pragma: no cover - isolated fallback
    _dl_log_utils = None  # type: ignore[assignment]


def _dl_log(provider_id: str, level: int, event: str, *, persist: bool = False, **fields: Any) -> None:
    if _dl_log_utils is not None and _dl_log_utils.persistent_log_filename(provider_id):
        _dl_log_utils.log_event(_dl_log_utils.get_service_logger(provider_id), level, event, persist=persist, **fields)


VALID_DOWNLOAD_PROVIDERS = ("qbittorrent", "motrix")
VALID_FILTERS = ("all", "downloading", "completed", "stopped")
ENGINE_TASK_ERRORS = {"error": "下载引擎异常", "missingfiles": "文件缺失"}
BTIH_RE = re.compile(r"^urn:btih:(?:[0-9a-fA-F]{40}|[A-Za-z2-7]{32})$")
SAFE_TASK_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
MAX_DOWNLOAD_STATE_BYTES = 1024 * 1024
MAX_TASK_SNAPSHOT_BYTES = 2 * 1024 * 1024
MAX_VERIFIED_MANIFEST_BYTES = 8 * 1024 * 1024
MAX_CLEANUP_MANIFEST_BYTES = 8 * 1024 * 1024
MAX_ENGINE_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_CANCELLED_PENDING_ENTRIES = 1024
MAX_BATCH_ITEMS = 50
MAX_TORRENT_FILE_BYTES = 2 * 1024 * 1024
MAX_TORRENT_EMBEDDED_ENDPOINTS = 128
MAX_TORRENT_REQUEST_BYTES = 16 * 1024 * 1024
MAX_BATCH_URI_REQUEST_BYTES = 256 * 1024
MAX_SPEED_SCHEDULE_WINDOWS = 168
MIN_DATA_PARTITION_FREE_BYTES = 768 * 1024 * 1024
ENGINE_IMAGE_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]{1,255}$")
ENGINE_OP_ID_RE = re.compile(r"^dl-op-[0-9a-f]{12}$")
MAX_RETAINED_ENGINE_OPERATIONS = 32
DEFAULT_BRIDGE_NAT_STATE_FILE = Path("/data/plugin/xiaomi-docker-bridge-nat.json")
DEFAULT_DOCKER_DAEMON_JSON = Path("/etc/docker/daemon.json")
DEFAULT_IP_FORWARD_PROC = Path("/proc/sys/net/ipv4/ip_forward")
MANAGED_IDLE_IO_LABEL_KEY = "io.xiaomi.pluginhub.idle-io-profile"
MANAGED_IDLE_IO_PROFILE_VERSION = "v1"
QB_IDLE_SAVE_PATH = "/var/empty-idle-save"
QB_IDLE_SAVE_TMPFS_SPEC = f"{QB_IDLE_SAVE_PATH}:ro,noexec,nosuid,size=1m"
MOTRIX_IDLE_SESSION_SAVE_INTERVAL_SEC = 3600
_RFC1918_IPV4_NETS = (
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
)
MANAGED_ENGINE_SPECS: dict[str, dict[str, Any]] = {
    "qbittorrent": {
        "containerName": "xiaomi-hub-qbittorrent",
        "defaultImage": "lscr.io/linuxserver/qbittorrent:5.2.3_v2.0.14-ls474",
        "recommendedImages": [
            "lscr.io/linuxserver/qbittorrent:5.2.3_v2.0.14-ls474",
            "lscr.io/linuxserver/qbittorrent:latest",
        ],
        "loopbackBind": "127.0.0.1:18088:18088",
        "port": 18088,
        "memoryLimit": "512m",
        "pidsLimit": "256",
        "readOnly": False,
        "tmpfs": QB_IDLE_SAVE_TMPFS_SPEC,
        "capAdd": ("CHOWN", "SETUID", "SETGID", "DAC_OVERRIDE"),
        "extraEnv": ("WEBUI_PORT=18088", "TZ=Asia/Shanghai"),
        "configMountTarget": "/config",
        "downloadMountTarget": "/nas-data",
        "matchHostDataOwner": False,
    },
    "motrix": {
        "containerName": "xiaomi-hub-motrix",
        "defaultImage": "ghcr.io/agalwood/motrix-server:2.0.0-beta.40",
        "recommendedImages": [
            "ghcr.io/agalwood/motrix-server:2.0.0-beta.40",
            "ghcr.io/agalwood/motrix-server:latest",
        ],
        "loopbackBind": "127.0.0.1:8080:8080",
        "port": 8080,
        "memoryLimit": "384m",
        "pidsLimit": "192",
        "readOnly": True,
        "tmpfs": "/tmp:rw,noexec,nosuid,size=64m",
        "capAdd": (),
        "extraEnv": ("TZ=Asia/Shanghai",),
        "configMountTarget": "/data",
        "downloadMountTarget": "/downloads",
        "matchHostDataOwner": True,
    },
}


def _cleanup_manifest_rows(doc: dict[str, Any]) -> list[dict[str, Any]]:
    # Unselected qBit entries identify real payloads, not completed bytes or permission to delete.
    rows = doc.get("files") or []
    excluded = doc.get("unselectedPaths") or []
    return [*rows, *({"path": path, "selected": False} for path in excluded)] if excluded else rows


def _cleanup_incomplete(entry: dict[str, Any]) -> bool | None:
    if entry.get("selected") is False:
        return False
    size = _safe_int(entry.get("size"), -1)
    done = _safe_int(entry.get("completedBytes"), -1)
    progress = _safe_finite_float(entry.get("progress"), -1)
    if size == 0 or (size > 0 and done >= size) or progress >= 1:
        return False
    if entry.get("cleanupIncomplete", True) is not True:
        return None
    return True if (size > 0 and 0 <= done < size) or 0 <= progress < 1 else None


def _cleanup_identity(st: os.stat_result) -> list[int]:
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]


def _is_engine_unreachable_exc(exc: BaseException) -> bool:
    return isinstance(exc, SecurityBoundaryError) and exc.code in (
        "ENGINE_UNAVAILABLE",
        "ENGINE_UNCONFIGURED",
    )


def _is_pre_connect_network_error(exc: BaseException) -> bool:
    import errno as _errno

    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        if isinstance(reason, BaseException):
            return _is_pre_connect_network_error(reason)
        return False
    if isinstance(exc, (ConnectionRefusedError, FileNotFoundError, socket.gaierror)):
        return True
    if isinstance(exc, OSError):
        return exc.errno in (
            _errno.ECONNREFUSED,
            _errno.ENETUNREACH,
            _errno.EHOSTUNREACH,
            _errno.EADDRNOTAVAIL,
        )
    return False


def _host_dirs_overlap(dir_a: Path, dir_b: Path) -> bool:
    ra = Path(os.path.normcase(str(dir_a)))
    rb = Path(os.path.normcase(str(dir_b)))
    if ra == rb:
        return True
    try:
        ra.relative_to(rb)
        return True
    except ValueError:
        pass
    try:
        rb.relative_to(ra)
        return True
    except ValueError:
        return False


def _safe_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, float) and not math.isfinite(value):
        return default
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _safe_finite_float(
    value: Any,
    default: float = 0.0,
    *,
    lo: float | None = None,
    hi: float | None = None,
) -> float:
    if isinstance(value, bool) or value is None:
        res = default
    else:
        try:
            res = float(value)
        except (TypeError, ValueError, OverflowError):
            res = default
    if not math.isfinite(res):
        res = default
    if lo is not None:
        res = max(lo, res)
    if hi is not None:
        res = min(hi, res)
    return res


_ORIG_URLLIB_URLOPEN = urllib.request.urlopen


def _assert_public_host(
    raw_url: str,
    *,
    resolve_dns: bool = False,
    allowed_schemes: tuple[str, ...] = ("http", "https"),
) -> None:
    if not isinstance(raw_url, str) or any(ord(c) < 32 or ord(c) == 127 for c in raw_url):
        raise SecurityBoundaryError(
            "UNSUPPORTED_DOWNLOAD_SCHEME",
            "下载链接或磁力附属地址包含非法控制字符",
            int(HTTPStatus.BAD_REQUEST),
        )
    try:
        parsed = urllib.parse.urlparse(raw_url)
        raw_hostname = parsed.hostname
        raw_port = parsed.port
    except ValueError as exc:
        raise SecurityBoundaryError(
            "UNSUPPORTED_DOWNLOAD_SCHEME",
            "下载链接或磁力附属地址格式非法",
            int(HTTPStatus.BAD_REQUEST),
        ) from exc
    if raw_port is not None and not (1 <= raw_port <= 65535):
        raise SecurityBoundaryError(
            "UNSUPPORTED_DOWNLOAD_SCHEME",
            "下载链接端口超出合法范围",
            int(HTTPStatus.BAD_REQUEST),
        )
    scheme = parsed.scheme.lower()
    if scheme not in allowed_schemes or not raw_hostname:
        raise SecurityBoundaryError(
            "UNSUPPORTED_DOWNLOAD_SCHEME",
            "下载链接或磁力附属地址协议不受支持",
            int(HTTPStatus.BAD_REQUEST),
        )
    if "\\" in parsed.netloc or "\\" in raw_hostname:
        raise SecurityBoundaryError(
            "SSRF_INTERNAL_ADDRESS_DENIED",
            "下载链接主机名包含非法反斜杠字符",
            int(HTTPStatus.BAD_REQUEST),
        )
    if parsed.username or parsed.password:
        raise SecurityBoundaryError(
            "URL_CREDENTIALS_DENIED",
            "下载链接不允许内嵌敏感账号口令",
            int(HTTPStatus.BAD_REQUEST),
        )
    try:
        host = raw_hostname.strip("[]").encode("idna").decode("ascii").lower().rstrip(".")
    except UnicodeError as exc:
        raise SecurityBoundaryError(
            "INVALID_URI",
            "下载链接主机名编码无效",
            int(HTTPStatus.BAD_REQUEST),
        ) from exc
    if not host or "%" in raw_hostname or "%" in host:
        raise SecurityBoundaryError(
            "SSRF_INTERNAL_ADDRESS_DENIED",
            "安全基线禁止使用包含网卡作用域标识或空主机名的下载链接",
        )
    if (
        host in ("localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback")
        or host.endswith(".localhost")
        or host.endswith(".local")
        or host.endswith(".lan")
    ):
        raise SecurityBoundaryError(
            "SSRF_INTERNAL_HOST_DENIED",
            "安全基线禁止添加指向本机回环或局域网内部管理域名的下载链接",
        )

    def _check_ip(ip_str: str) -> None:
        clean_ip = ip_str.split("%", 1)[0]
        ip_obj = ipaddress.ip_address(clean_ip)
        if any(is_forbidden_ssrf_ip(candidate) for candidate in unwrap_ip_addresses(ip_obj)):
            raise SecurityBoundaryError(
                "SSRF_INTERNAL_ADDRESS_DENIED",
                "安全基线禁止下载引擎访问回环、内网私有网段或云元数据地址",
            )

    try:
        _check_ip(host)
    except ValueError:
        labels = [lbl for lbl in host.split(".") if lbl]
        if labels and all(re.fullmatch(r"(?:[0-9]+|0x[0-9a-f]+)", lbl) for lbl in labels):
            raise SecurityBoundaryError(
                "SSRF_INTERNAL_ADDRESS_DENIED",
                "安全基线禁止使用简写、十进制整数、八进制或十六进制非标准 IPv4 地址",
            )
        try:
            packed = socket.inet_aton(host)
            _check_ip(str(ipaddress.IPv4Address(packed)))
            raise SecurityBoundaryError(
                "SSRF_INTERNAL_ADDRESS_DENIED",
                "安全基线禁止使用非标准编码的 IPv4 字面量地址",
            )
        except OSError:
            pass
        if resolve_dns:
            default_port = {"https": 443, "wss": 443, "udp": 6969}.get(scheme, 80)
            try:
                infos = socket.getaddrinfo(host, raw_port or default_port)
                for info in infos:
                    _check_ip(info[4][0])
            except SecurityBoundaryError:
                raise
            except OSError:
                pass


def validate_download_source_uri(raw_uri: str, *, resolve_dns: bool = False) -> str:
    if not isinstance(raw_uri, str):
        raise SecurityBoundaryError("INVALID_URI", "下载链接必须为字符串", int(HTTPStatus.BAD_REQUEST))
    trimmed = raw_uri.strip()
    if not trimmed or len(trimmed) > 2048 or any(ord(c) < 32 or ord(c) == 127 for c in trimmed):
        raise SecurityBoundaryError(
            "INVALID_URI",
            "下载链接为空、包含控制字符或超出长度上限",
            int(HTTPStatus.BAD_REQUEST),
        )
    if trimmed.lower().startswith("magnet:?"):
        query = trimmed[trimmed.index("?") + 1 :]
        params = urllib.parse.parse_qs(query, keep_blank_values=True)
        xts: list[str] = []
        for raw_k, vals in params.items():
            low_k = raw_k.lower()
            if low_k == "xt" or re.fullmatch(r"xt\.[0-9]+", low_k):
                xts.extend(vals)
        if not any(BTIH_RE.fullmatch(xt.strip()) for xt in xts):
            raise SecurityBoundaryError(
                "INVALID_MAGNET_URI",
                "磁力链接必须包含合法的 xt=urn:btih: 哈希标识",
                int(HTTPStatus.BAD_REQUEST),
            )
        # Inspect supplementary web-seed, tracker (HTTP/HTTPS/UDP/WS/WSS), and BEP-9 peer endpoints for SSRF!
        for raw_k, vals in params.items():
            low_k = raw_k.lower()
            if low_k in ("xs", "as", "ws") or re.fullmatch(r"(?:xs|as|ws)\.[0-9]+", low_k):
                for sub_url in vals:
                    sub_clean = sub_url.strip()
                    if sub_clean:
                        _assert_public_host(sub_clean, resolve_dns=resolve_dns, allowed_schemes=("http", "https"))
            elif low_k == "tr" or re.fullmatch(r"tr\.[0-9]+", low_k):
                for tr_url in vals:
                    tr_clean = tr_url.strip()
                    if tr_clean:
                        _assert_public_host(
                            tr_clean,
                            resolve_dns=resolve_dns,
                            allowed_schemes=("http", "https", "udp", "ws", "wss"),
                        )
            elif low_k == "x.pe" or re.fullmatch(r"x\.pe\.[0-9]+", low_k):
                for pe_addr in vals:
                    pe_clean = pe_addr.strip()
                    if pe_clean:
                        _assert_public_host(f"http://{pe_clean}", resolve_dns=resolve_dns, allowed_schemes=("http",))
        return trimmed

    _assert_public_host(trimmed, resolve_dns=resolve_dns)
    return trimmed


def safe_decode_uri_component(raw: str) -> str:
    if not raw:
        return ""
    try:
        return urllib.parse.unquote(raw)
    except Exception:
        return raw


def _sanitize_inferred_name(raw_name: str, fallback_index: int) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]', "_", raw_name).strip(" .")
    if cleaned.split(".", 1)[0].rstrip().upper() in WINDOWS_RESERVED_DEVICE_NAMES:
        cleaned = "_" + cleaned
    if cleaned.lower().endswith((".aria2", ".motrix", ".!qb")):
        cleaned += "_"
    if not cleaned or cleaned in (".", ".."):
        return f"新建下载任务-{fallback_index}"
    encoded = cleaned.encode("utf-8")
    if len(encoded) > 180:
        cleaned = encoded[:180].decode("utf-8", errors="ignore").rstrip()
    if not cleaned or cleaned in (".", ".."):
        return f"新建下载任务-{fallback_index}"
    return cleaned


def infer_download_task_name(raw_uri: str, fallback_index: int = 1) -> str:
    trimmed = (raw_uri or "").strip()
    if not trimmed:
        return f"新建下载任务-{fallback_index}"
    if trimmed.lower().startswith("magnet:?"):
        query = trimmed[trimmed.index("?") + 1 :]
        for pair in query.split("&"):
            key, eq, val = pair.partition("=")
            if eq and key.lower() == "dn":
                decoded = safe_decode_uri_component(val.replace("+", "%20")).strip()
                if decoded:
                    return _sanitize_inferred_name(decoded, fallback_index)
        return f"新建下载任务-{fallback_index}"
    base_part = trimmed.split("#", 1)[0].split("?", 1)[0]
    without_scheme = re.sub(r"^[A-Za-z][A-Za-z0-9+.-]*://[^/]*", "", base_part)
    segments = [s for s in without_scheme.split("/") if s]
    if segments:
        leaf = safe_decode_uri_component(segments[-1]).strip()
        if leaf:
            return _sanitize_inferred_name(leaf, fallback_index)
    return f"新建下载任务-{fallback_index}"


class DownloadEngineDriver(Protocol):
    """Loopback RPC/WebAPI adapter for qBittorrent or Motrix Server."""

    def add_uri(self, uri: str, host_save_dir: Path, task_name: str) -> str: ...
    def add_torrent(self, torrent_bytes: bytes, filename: str, host_save_dir: Path, task_name: str) -> str: ...
    def apply_action(self, engine_gid: str, action: str) -> None: ...
    def apply_speed_limits(self, download_mib: int, upload_mib: int) -> None: ...
    def query_task_completion(self, engine_gid: str) -> dict[str, Any]: ...
    def query_tasks_batch(self, engine_gids: list[str]) -> dict[str, dict[str, Any]]: ...


def _sanitize_torrent_filename(raw_name: str, fallback_index: int = 1) -> str:
    leaf = PurePosixPath(str(raw_name or "").replace("\\", "/")).name
    cleaned = re.sub(r'[\x00-\x1f\x7f"\\/;]+', "_", leaf).strip(" .")
    if not cleaned:
        cleaned = f"upload-{fallback_index}.torrent"
    if not cleaned.lower().endswith(".torrent"):
        cleaned = f"{cleaned}.torrent"
    return cleaned[:160]


def _bencode_decode_at(data: bytes, offset: int, depth: int = 0) -> tuple[Any, int, tuple[int, int] | None]:
    """Decode one bencoded value starting at `offset`, returning (value, next_offset, info_span)."""
    if depth > 64 or offset >= len(data):
        raise ValueError("invalid bencode")
    tok = data[offset : offset + 1]
    if tok == b"i":
        end = data.find(b"e", offset + 1)
        if end < 0:
            raise ValueError("unterminated bencode int")
        num_bytes = data[offset + 1 : end]
        if not num_bytes or num_bytes == b"-0" or (len(num_bytes) > 1 and num_bytes.startswith(b"0")) or num_bytes.startswith(b"-0"):
            raise ValueError("invalid bencode int")
        if num_bytes.startswith(b"-"):
            if len(num_bytes) == 1 or not num_bytes[1:].isdigit():
                raise ValueError("invalid bencode int")
        elif not num_bytes.isdigit():
            raise ValueError("invalid bencode int")
        return int(num_bytes), end + 1, None
    if tok == b"l":
        cur = offset + 1
        items: list[Any] = []
        while cur < len(data) and data[cur : cur + 1] != b"e":
            val, cur, _ = _bencode_decode_at(data, cur, depth + 1)
            items.append(val)
        if cur >= len(data) or data[cur : cur + 1] != b"e":
            raise ValueError("unterminated bencode list")
        return items, cur + 1, None
    if tok == b"d":
        cur = offset + 1
        mapping: dict[bytes, Any] = {}
        info_span: tuple[int, int] | None = None
        while cur < len(data) and data[cur : cur + 1] != b"e":
            key, cur, _ = _bencode_decode_at(data, cur, depth + 1)
            if not isinstance(key, bytes):
                raise ValueError("bencode dict key must be bytes")
            if key in mapping:
                raise ValueError("duplicate bencode dict key")
            val_start = cur
            val, cur, _ = _bencode_decode_at(data, cur, depth + 1)
            if depth == 0 and key == b"info":
                info_span = (val_start, cur)
            mapping[key] = val
        if cur >= len(data) or data[cur : cur + 1] != b"e":
            raise ValueError("unterminated bencode dict")
        return mapping, cur + 1, info_span
    if b"0" <= tok <= b"9":
        colon = data.find(b":", offset)
        if colon < 0:
            raise ValueError("missing bencode string colon")
        len_bytes = data[offset:colon]
        if not len_bytes.isdigit() or (len(len_bytes) > 1 and len_bytes.startswith(b"0")):
            raise ValueError("invalid bencode string length")
        slen = int(len_bytes)
        end = colon + 1 + slen
        if end > len(data):
            raise ValueError("truncated bencode string")
        return data[colon + 1 : end], end, None
    raise ValueError("unexpected bencode token")


_TORRENT_TRACKER_SCHEMES = ("http", "https", "udp", "ws", "wss")
_TORRENT_WEBSEED_SCHEMES = ("http", "https")


def _decode_torrent_endpoint_text(raw_val: Any, field_name: str) -> str:
    if not isinstance(raw_val, bytes):
        raise SecurityBoundaryError(
            "INVALID_TORRENT_FILE",
            f"种子文件 {field_name} 字段类型无效",
            int(HTTPStatus.BAD_REQUEST),
        )
    try:
        decoded = raw_val.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SecurityBoundaryError(
            "INVALID_TORRENT_FILE",
            f"种子文件 {field_name} 字段包含无效 UTF-8 编码",
            int(HTTPStatus.BAD_REQUEST),
        ) from exc
    if any(ord(c) < 32 or ord(c) == 127 for c in decoded):
        raise SecurityBoundaryError(
            "INVALID_TORRENT_FILE",
            f"种子文件 {field_name} 字段包含非法控制字符",
            int(HTTPStatus.BAD_REQUEST),
        )
    trimmed = decoded.strip()
    if len(trimmed) > 2048:
        raise SecurityBoundaryError(
            "INVALID_TORRENT_FILE",
            f"种子文件 {field_name} 字段超出长度上限",
            int(HTTPStatus.BAD_REQUEST),
        )
    return trimmed


def _validate_torrent_embedded_endpoints(root: dict[bytes, Any], *, resolve_dns: bool = False) -> None:
    inspected_count = 0
    validated_cache: set[tuple[tuple[str, ...], str]] = set()

    def _consume_budget(count: int = 1) -> None:
        nonlocal inspected_count
        inspected_count += count
        if inspected_count > MAX_TORRENT_EMBEDDED_ENDPOINTS:
            raise SecurityBoundaryError(
                "INVALID_TORRENT_FILE",
                f"种子文件内嵌地址数量超出上限（最多 {MAX_TORRENT_EMBEDDED_ENDPOINTS} 条）",
                int(HTTPStatus.BAD_REQUEST),
            )

    def _check_url(url: str, allowed_schemes: tuple[str, ...]) -> None:
        if not url:
            return
        cache_key = (allowed_schemes, url)
        if cache_key in validated_cache:
            return
        _assert_public_host(url, resolve_dns=resolve_dns, allowed_schemes=allowed_schemes)
        validated_cache.add(cache_key)

    if b"announce" in root:
        _consume_budget()
        announce_url = _decode_torrent_endpoint_text(root[b"announce"], "announce")
        _check_url(announce_url, _TORRENT_TRACKER_SCHEMES)

    if b"announce-list" in root:
        raw_announce_list = root[b"announce-list"]
        if not isinstance(raw_announce_list, list):
            raise SecurityBoundaryError(
                "INVALID_TORRENT_FILE",
                "种子文件 announce-list 字段必须为列表",
                int(HTTPStatus.BAD_REQUEST),
            )
        if len(raw_announce_list) > MAX_TORRENT_EMBEDDED_ENDPOINTS:
            raise SecurityBoundaryError(
                "INVALID_TORRENT_FILE",
                f"种子文件内嵌地址数量超出上限（最多 {MAX_TORRENT_EMBEDDED_ENDPOINTS} 条）",
                int(HTTPStatus.BAD_REQUEST),
            )
        for tier in raw_announce_list:
            if not isinstance(tier, list):
                raise SecurityBoundaryError(
                    "INVALID_TORRENT_FILE",
                    "种子文件 announce-list 分组条目必须为列表",
                    int(HTTPStatus.BAD_REQUEST),
                )
            for entry in tier:
                _consume_budget()
                tracker_url = _decode_torrent_endpoint_text(entry, "announce-list")
                _check_url(tracker_url, _TORRENT_TRACKER_SCHEMES)

    if b"url-list" in root:
        raw_url_list = root[b"url-list"]
        if isinstance(raw_url_list, bytes):
            _consume_budget()
            webseed_url = _decode_torrent_endpoint_text(raw_url_list, "url-list")
            _check_url(webseed_url, _TORRENT_WEBSEED_SCHEMES)
        elif isinstance(raw_url_list, list):
            for entry in raw_url_list:
                _consume_budget()
                webseed_url = _decode_torrent_endpoint_text(entry, "url-list")
                _check_url(webseed_url, _TORRENT_WEBSEED_SCHEMES)
        else:
            raise SecurityBoundaryError(
                "INVALID_TORRENT_FILE",
                "种子文件 url-list 字段类型无效",
                int(HTTPStatus.BAD_REQUEST),
            )

    if b"httpseeds" in root:
        raw_httpseeds = root[b"httpseeds"]
        if not isinstance(raw_httpseeds, list):
            raise SecurityBoundaryError(
                "INVALID_TORRENT_FILE",
                "种子文件 httpseeds 字段必须为列表",
                int(HTTPStatus.BAD_REQUEST),
            )
        for entry in raw_httpseeds:
            _consume_budget()
            seed_url = _decode_torrent_endpoint_text(entry, "httpseeds")
            _check_url(seed_url, _TORRENT_WEBSEED_SCHEMES)

    if b"nodes" in root:
        raw_nodes = root[b"nodes"]
        if not isinstance(raw_nodes, list):
            raise SecurityBoundaryError(
                "INVALID_TORRENT_FILE",
                "种子文件 nodes 字段必须为列表",
                int(HTTPStatus.BAD_REQUEST),
            )
        for entry in raw_nodes:
            _consume_budget()
            if not isinstance(entry, list) or len(entry) != 2:
                raise SecurityBoundaryError(
                    "INVALID_TORRENT_FILE",
                    "种子文件 nodes 条目必须为 [host, port] 二元组",
                    int(HTTPStatus.BAD_REQUEST),
                )
            raw_host, raw_port = entry
            host_str = _decode_torrent_endpoint_text(raw_host, "nodes")
            if not host_str or any(ch in host_str for ch in "/?#@ \t"):
                raise SecurityBoundaryError(
                    "INVALID_TORRENT_FILE",
                    "种子文件 nodes 主机名格式无效",
                    int(HTTPStatus.BAD_REQUEST),
                )
            if isinstance(raw_port, bool) or not isinstance(raw_port, int) or not (1 <= raw_port <= 65535):
                raise SecurityBoundaryError(
                    "INVALID_TORRENT_FILE",
                    "种子文件 nodes 端口超出合法范围",
                    int(HTTPStatus.BAD_REQUEST),
                )
            formatted_host = (
                f"[{host_str}]"
                if ":" in host_str and not (host_str.startswith("[") and host_str.endswith("]"))
                else host_str
            )
            _check_url(f"http://{formatted_host}:{raw_port}", ("http",))


def _parse_torrent_metadata(raw_bytes: bytes, *, resolve_dns: bool = False) -> tuple[str | None, str | None]:
    """Validate bencoded .torrent payload and return (info_hash_hex, embedded_name)."""
    if not raw_bytes or len(raw_bytes) > MAX_TORRENT_FILE_BYTES:
        raise SecurityBoundaryError(
            "INVALID_TORRENT_FILE",
            "种子文件为空或超出 2 MiB 大小限制",
            int(HTTPStatus.BAD_REQUEST),
        )
    if not raw_bytes.startswith(b"d") or not raw_bytes.endswith(b"e"):
        raise SecurityBoundaryError(
            "INVALID_TORRENT_FILE",
            "无效的 .torrent 种子文件头（非合法 Bencode 字典）",
            int(HTTPStatus.BAD_REQUEST),
        )
    try:
        root, end_offset, info_span = _bencode_decode_at(raw_bytes, 0, 0)
    except ValueError as exc:
        raise SecurityBoundaryError(
            "INVALID_TORRENT_FILE",
            "无效的 .torrent 种子文件格式",
            int(HTTPStatus.BAD_REQUEST),
        ) from exc
    if end_offset != len(raw_bytes) or not isinstance(root, dict):
        raise SecurityBoundaryError(
            "INVALID_TORRENT_FILE",
            "无效的 .torrent 种子文件结构",
            int(HTTPStatus.BAD_REQUEST),
        )
    info = root.get(b"info")
    if not isinstance(info, dict) or info_span is None:
        raise SecurityBoundaryError(
            "INVALID_TORRENT_FILE",
            "种子文件缺少必需的 info 元数据字典",
            int(HTTPStatus.BAD_REQUEST),
        )
    _validate_torrent_embedded_endpoints(root, resolve_dns=resolve_dns)
    info_hash = hashlib.sha1(raw_bytes[info_span[0] : info_span[1]]).hexdigest().lower()
    raw_name = info.get(b"name.utf-8") or info.get(b"name")
    embedded_name: str | None = None
    if isinstance(raw_name, bytes) and raw_name:
        decoded = raw_name.decode("utf-8", errors="replace").strip()
        if decoded:
            embedded_name = decoded
    return info_hash, embedded_name


def _default_speed_schedule(default_dl: int, default_ul: int) -> dict[str, Any]:
    return {
        "enabled": False,
        "altDownloadLimitMib": max(5, min(500, default_dl // 2)),
        "altUploadLimitMib": max(1, min(200, max(1, default_ul // 2))),
        "windows": [],
    }


def _normalize_speed_schedule(raw: Any, default_dl: int, default_ul: int) -> dict[str, Any]:
    fallback = _default_speed_schedule(default_dl, default_ul)
    if not isinstance(raw, dict):
        return fallback
    enabled = bool(raw.get("enabled", False))
    alt_dl = max(5, min(500, _safe_int(raw.get("altDownloadLimitMib"), fallback["altDownloadLimitMib"])))
    alt_ul = max(1, min(200, _safe_int(raw.get("altUploadLimitMib"), fallback["altUploadLimitMib"])))
    windows: list[dict[str, int]] = []
    raw_windows = raw.get("windows")
    if isinstance(raw_windows, list):
        for item in raw_windows[:MAX_SPEED_SCHEDULE_WINDOWS]:
            if not isinstance(item, dict):
                continue
            day = _safe_int(item.get("day"), -1)
            start_h = _safe_int(item.get("startHour"), -1)
            end_h = _safe_int(item.get("endHour"), -1)
            if 0 <= day <= 6 and 0 <= start_h <= 23 and 1 <= end_h <= 24 and start_h < end_h:
                windows.append({"day": day, "startHour": start_h, "endHour": end_h})
    return {
        "enabled": enabled,
        "altDownloadLimitMib": alt_dl,
        "altUploadLimitMib": alt_ul,
        "windows": windows,
    }


def _validate_speed_schedule(
    *,
    enabled: Any,
    alt_download_limit_mib: Any,
    alt_upload_limit_mib: Any,
    windows: Any,
) -> dict[str, Any]:
    if not isinstance(enabled, bool):
        raise SecurityBoundaryError("INVALID_SCHEDULE", "enabled 必须为布尔值", int(HTTPStatus.BAD_REQUEST))
    if isinstance(alt_download_limit_mib, bool) or not isinstance(alt_download_limit_mib, int):
        raise SecurityBoundaryError("INVALID_LIMIT", "备用下载限速必须为整数 MiB/s", int(HTTPStatus.BAD_REQUEST))
    if not (5 <= alt_download_limit_mib <= 500):
        raise SecurityBoundaryError(
            "LIMIT_OUT_OF_RANGE",
            "备用下载限速范围需在 5 到 500 MiB/s 之间",
            int(HTTPStatus.BAD_REQUEST),
        )
    if isinstance(alt_upload_limit_mib, bool) or not isinstance(alt_upload_limit_mib, int):
        raise SecurityBoundaryError("INVALID_LIMIT", "备用上传限速必须为整数 MiB/s", int(HTTPStatus.BAD_REQUEST))
    if not (1 <= alt_upload_limit_mib <= 200):
        raise SecurityBoundaryError(
            "LIMIT_OUT_OF_RANGE",
            "备用上传限速范围需在 1 到 200 MiB/s 之间",
            int(HTTPStatus.BAD_REQUEST),
        )
    if not isinstance(windows, list):
        raise SecurityBoundaryError("INVALID_SCHEDULE", "windows 必须为时段数组", int(HTTPStatus.BAD_REQUEST))
    if len(windows) > MAX_SPEED_SCHEDULE_WINDOWS:
        raise SecurityBoundaryError(
            "INVALID_SCHEDULE",
            f"每周限速时段最多支持 {MAX_SPEED_SCHEDULE_WINDOWS} 条",
            int(HTTPStatus.BAD_REQUEST),
        )
    clean_windows: list[dict[str, int]] = []
    for item in windows:
        if not isinstance(item, dict):
            raise SecurityBoundaryError("INVALID_SCHEDULE", "限速时段条目格式无效", int(HTTPStatus.BAD_REQUEST))
        day = item.get("day")
        start_h = item.get("startHour")
        end_h = item.get("endHour")
        if (
            isinstance(day, bool) or not isinstance(day, int) or not (0 <= day <= 6)
            or isinstance(start_h, bool) or not isinstance(start_h, int) or not (0 <= start_h <= 23)
            or isinstance(end_h, bool) or not isinstance(end_h, int) or not (1 <= end_h <= 24)
            or start_h >= end_h
        ):
            raise SecurityBoundaryError(
                "INVALID_SCHEDULE",
                "限速时段需满足 day∈[0,6] 且 0 ≤ startHour < endHour ≤ 24",
                int(HTTPStatus.BAD_REQUEST),
            )
        clean_windows.append({"day": day, "startHour": start_h, "endHour": end_h})
    return {
        "enabled": enabled,
        "altDownloadLimitMib": alt_download_limit_mib,
        "altUploadLimitMib": alt_upload_limit_mib,
        "windows": clean_windows,
    }


def _extract_btih_hex(uri: str) -> str | None:
    if not uri.lower().startswith("magnet:?"):
        return None
    params = urllib.parse.parse_qs(uri[uri.index("?") + 1 :])
    for raw_k, vals in params.items():
        low_k = raw_k.lower()
        if low_k != "xt" and not re.fullmatch(r"xt\.[0-9]+", low_k):
            continue
        for xt in vals:
            cleaned = xt.strip()
            if cleaned.lower().startswith("urn:btih:"):
                raw_hash = cleaned[9:]
                if re.fullmatch(r"[0-9a-fA-F]{40}", raw_hash):
                    return raw_hash.lower()
                if re.fullmatch(r"[A-Za-z2-7]{32}", raw_hash):
                    return base64.b32decode(raw_hash.upper()).hex().lower()
    return None


def _path_present(path: Path | None) -> bool:
    if path is None:
        return False
    try:
        os.lstat(path)
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _host_dir_to_container_path(
    host_dir: Path,
    host_data_root: Path | None,
    container_root: str = "/downloads",
) -> str:
    """Translate a host data-pool directory to its in-container mount path when configured."""
    if host_data_root is None:
        return str(host_dir)
    clean_root = "/" + (container_root or "/downloads").strip().strip("/")
    try:
        rel = host_dir.resolve(strict=False).relative_to(host_data_root.resolve(strict=False))
    except ValueError:
        return str(host_dir)
    if not rel.parts:
        return clean_root
    return f"{clean_root.rstrip('/')}/{rel.as_posix()}"


def _container_path_to_host_path(
    raw_path: str,
    host_data_root: Path | None,
    container_root: str = "/downloads",
) -> str:
    """Translate an in-container download path back to the host data pool when configured."""
    raw_clean = raw_path or ""
    if not raw_clean.strip() or host_data_root is None:
        return raw_path
    posix_raw = raw_clean.replace("\\", "/")
    clean_root = "/" + (container_root or "/downloads").strip().strip("/")
    if posix_raw == clean_root:
        return str(host_data_root)
    prefix = clean_root.rstrip("/") + "/"
    if not posix_raw.startswith(prefix):
        return raw_path
    rel_part = posix_raw[len(prefix) :].strip("/")
    if not rel_part:
        return str(host_data_root)
    segs = [seg for seg in rel_part.split("/") if seg and seg != "."]
    if any(seg == ".." for seg in segs):
        return raw_path
    return str(host_data_root.joinpath(*segs)) if segs else str(host_data_root)


def _hash_qbittorrent_pbkdf2(password: str) -> str:
    """Hash a qBittorrent v4.2+/v5 WebUI password in Qt `@ByteArray(salt:digest)` PBKDF2-SHA512 format."""
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha512", password.encode("utf-8"), salt, 100000, dklen=64)
    b64_salt = base64.b64encode(salt).decode("ascii")
    b64_dk = base64.b64encode(dk).decode("ascii")
    return f"@ByteArray({b64_salt}:{b64_dk})"


def _upsert_qbittorrent_ini(existing_text: str, *, password_hash: str | None, username: str = "admin") -> str:
    """Idempotently ensure LegalNotice, WebUI, and idle-IO defaults inside `qBittorrent.conf`."""
    lines = existing_text.splitlines() if existing_text else []
    required_by_section: dict[str, list[tuple[str, str, bool]]] = {
        "BitTorrent": [
            ("Session\\DefaultSavePath", QB_IDLE_SAVE_PATH, True),
            ("Session\\SaveStatisticsInterval", "0", True),
        ],
        "LegalNotice": [("Accepted", "true", True)],
        "Preferences": [
            ("Downloads\\SavePath", QB_IDLE_SAVE_PATH, True),
            ("WebUI\\Address", "*", True),
            ("WebUI\\Port", "18088", True),
            ("WebUI\\ServerDomains", "*", True),
            ("WebUI\\Username", username, True),
        ],
    }
    if password_hash is not None:
        required_by_section["Preferences"].append(
            ("WebUI\\Password_PBKDF2", f'"{password_hash}"', True)
        )

    out_lines: list[str] = []
    cur_section: str | None = None
    seen_sections: set[str] = set()
    seen_keys: dict[str, set[str]] = {sec: set() for sec in required_by_section}

    def _flush_missing(sec: str | None) -> None:
        if sec not in required_by_section:
            return
        for k, val, _force in required_by_section[sec]:
            if k not in seen_keys[sec]:
                out_lines.append(f"{k}={val}")
                seen_keys[sec].add(k)

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]") and len(stripped) > 2:
            _flush_missing(cur_section)
            cur_section = stripped[1:-1].strip()
            seen_sections.add(cur_section)
            out_lines.append(line)
            continue
        if cur_section in required_by_section and "=" in line and not stripped.startswith(("#", ";")):
            key_part, _, _ = line.partition("=")
            key_clean = key_part.strip()
            matched_rule = next(
                (r for r in required_by_section[cur_section] if r[0] == key_clean),
                None,
            )
            if matched_rule is not None:
                seen_keys[cur_section].add(key_clean)
                if matched_rule[2]:
                    out_lines.append(f"{key_clean}={matched_rule[1]}")
                    continue
        out_lines.append(line)

    _flush_missing(cur_section)
    for sec in ("BitTorrent", "LegalNotice", "Preferences"):
        if sec not in seen_sections:
            if out_lines and out_lines[-1].strip():
                out_lines.append("")
            out_lines.append(f"[{sec}]")
            for k, val, _force in required_by_section[sec]:
                out_lines.append(f"{k}={val}")
    return "\n".join(out_lines) + "\n"


def _parse_qbittorrent_ini_kv(ini_text: str) -> dict[str, dict[str, str]]:
    sections: dict[str, dict[str, str]] = {}
    cur_section: str | None = None
    for line in (ini_text or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]") and len(stripped) > 2:
            cur_section = stripped[1:-1].strip()
            sections.setdefault(cur_section, {})
            continue
        if cur_section is not None and "=" in line and not stripped.startswith(("#", ";")):
            k, _, v = line.partition("=")
            sections[cur_section][k.strip()] = v.strip()
    return sections


def _qb_password_matches(ini_text: str, password: str) -> bool:
    raw = _parse_qbittorrent_ini_kv(ini_text).get("Preferences", {}).get("WebUI\\Password_PBKDF2", "").strip('"')
    if not raw.startswith("@ByteArray(") or not raw.endswith(")"):
        return False
    try:
        salt_text, digest_text = raw[11:-1].split(":", 1)
        salt = base64.b64decode(salt_text, validate=True)
        digest = base64.b64decode(digest_text, validate=True)
    except (ValueError, UnicodeError):
        return False
    if len(salt) != 16 or len(digest) != 64:
        return False
    expected = hashlib.pbkdf2_hmac("sha512", password.encode("utf-8"), salt, 100000, dklen=64)
    return secrets.compare_digest(digest, expected)


def _has_qbittorrent_idle_io_ini(ini_text: str) -> bool:
    sections = _parse_qbittorrent_ini_kv(ini_text)
    bt = sections.get("BitTorrent", {})
    prefs = sections.get("Preferences", {})
    bt_save = bt.get("Session\\DefaultSavePath", "").rstrip("/")
    pref_save = prefs.get("Downloads\\SavePath")
    return (
        bt_save == QB_IDLE_SAVE_PATH
        and bt.get("Session\\SaveStatisticsInterval") == "0"
        and (pref_save is None or pref_save.rstrip("/") == QB_IDLE_SAVE_PATH)
    )


def _upsert_motrix_settings_json(existing_text: str) -> str:
    """Idempotently set Motrix `engine.sessionSaveInterval` while keeping all user settings intact."""
    cleaned = (existing_text or "").strip()
    if not cleaned:
        doc: dict[str, Any] = {"version": 13, "engine": {}}
    else:
        try:
            parsed = json.loads(cleaned)
        except ValueError as exc:
            raise SecurityBoundaryError(
                "CORRUPTED_ENGINE_CONFIG",
                "Motrix 引擎配置文件 settings.json 格式异常，请先排查后再重新部署",
                int(HTTPStatus.CONFLICT),
            ) from exc
        if not isinstance(parsed, dict):
            raise SecurityBoundaryError(
                "CORRUPTED_ENGINE_CONFIG",
                "Motrix 引擎配置文件 settings.json 结构异常，请先排查后再重新部署",
                int(HTTPStatus.CONFLICT),
            )
        doc = dict(parsed)
    raw_engine = doc.get("engine")
    if raw_engine is None:
        engine: dict[str, Any] = {}
    elif isinstance(raw_engine, dict):
        engine = dict(raw_engine)
    else:
        raise SecurityBoundaryError(
            "CORRUPTED_ENGINE_CONFIG",
            "Motrix 引擎配置字段 engine 类型异常，请先排查后再重新部署",
            int(HTTPStatus.CONFLICT),
        )
    engine["sessionSaveInterval"] = MOTRIX_IDLE_SESSION_SAVE_INTERVAL_SEC
    doc["engine"] = engine
    return json.dumps(doc, ensure_ascii=False, indent=2) + "\n"


def _has_motrix_idle_io_settings(settings_text: str) -> bool:
    cleaned = (settings_text or "").strip()
    if not cleaned:
        return False
    try:
        doc = json.loads(cleaned)
    except ValueError:
        return False
    if not isinstance(doc, dict) or not isinstance(doc.get("engine"), dict):
        return False
    val = doc["engine"].get("sessionSaveInterval")
    return (
        isinstance(val, int)
        and not isinstance(val, bool)
        and val >= MOTRIX_IDLE_SESSION_SAVE_INTERVAL_SEC
    )


class MotrixServerRpcDriver:
    """Loopback driver for `motrix-server:2.0.0-beta.40` operator HTTP RPC (`/rpc/command/:channel`, `/rpc/query/:channel`).

    Authenticates with `Authorization: Bearer <operatorToken>` loaded via `O_NOFOLLOW` regular-file
    checks and never exposes raw Aria2 `/jsonrpc` credentials or fabricates task handles.
    """

    def __init__(
        self,
        *,
        api_url: str = "http://127.0.0.1:8080",
        operator_token_file: Path | None = None,
        timeout_sec: float = 8.0,
        host_data_root: Path | None = None,
        container_download_root: str = "/downloads",
    ) -> None:
        self.api_url = (api_url or "").strip().rstrip("/")
        self.operator_token_file = operator_token_file
        self.timeout_sec = timeout_sec
        self.host_data_root = host_data_root
        self.container_download_root = container_download_root
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _read_operator_token(self) -> str | None:
        if not _path_present(self.operator_token_file):
            return None
        assert self.operator_token_file is not None
        tok = read_regular_file_bytes(self.operator_token_file, max_bytes=4096).decode("utf-8").strip()
        return tok or None

    def _post_rpc(self, kind: str, channel: str, args: list[Any]) -> Any:
        if not self.api_url:
            raise SecurityBoundaryError(
                "ENGINE_UNCONFIGURED",
                "Motrix Server 控制面地址未配置",
                int(HTTPStatus.SERVICE_UNAVAILABLE),
            )
        encoded_channel = urllib.parse.quote(channel, safe="")
        endpoint = f"{self.api_url}/rpc/{kind}/{encoded_channel}"
        payload = json.dumps({"args": list(args)}, ensure_ascii=False).encode("utf-8")
        # Non-browser operator callers omit Origin and authenticate via Bearer operatorToken.
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        tok = self._read_operator_token()
        if tok:
            headers["Authorization"] = f"Bearer {tok}"

        req = urllib.request.Request(endpoint, data=payload, headers=headers, method="POST")
        try:
            open_cm = (
                urllib.request.urlopen(req, timeout=self.timeout_sec)
                if urllib.request.urlopen is not _ORIG_URLLIB_URLOPEN
                else self._opener.open(req, timeout=self.timeout_sec)
            )
            with open_cm as resp:
                raw_body = resp.read(MAX_ENGINE_RESPONSE_BYTES + 1)
                if len(raw_body) > MAX_ENGINE_RESPONSE_BYTES:
                    raise SecurityBoundaryError(
                        "ENGINE_RESPONSE_TOO_LARGE",
                        "Motrix Server 返回的控制面响应体积超出安全上限",
                        int(HTTPStatus.BAD_GATEWAY),
                    )
        except urllib.error.HTTPError as exc:
            code = exc.code
            try:
                exc.read(16384)
            finally:
                exc.close()
            if code in (401, 403):
                raise SecurityBoundaryError(
                    "ENGINE_RPC_ERROR",
                    f"Motrix Server 拒绝了控制面鉴权 (HTTP {code})",
                    int(HTTPStatus.BAD_GATEWAY),
                ) from exc
            raise SecurityBoundaryError(
                "ENGINE_RPC_ERROR",
                f"Motrix Server 控制面响应异常 (HTTP {code})",
                int(HTTPStatus.BAD_GATEWAY),
            ) from exc
        except SecurityBoundaryError:
            raise
        except Exception as exc:
            raise SecurityBoundaryError(
                "ENGINE_UNAVAILABLE",
                "无法连接本机 Motrix Server，请确认容器正在运行",
                int(HTTPStatus.SERVICE_UNAVAILABLE),
            ) from exc

        try:
            parsed = json.loads(raw_body.decode("utf-8"))
        except Exception as exc:
            raise SecurityBoundaryError(
                "ENGINE_RPC_ERROR",
                "Motrix Server 返回了无法解析的 JSON 响应",
                int(HTTPStatus.BAD_GATEWAY),
            ) from exc

        if isinstance(parsed, dict):
            if parsed.get("protocol") == "motrix-rpc-v1":
                if parsed.get("ok") is True and "value" in parsed:
                    return parsed["value"]
                raise SecurityBoundaryError(
                    "ENGINE_RPC_ERROR",
                    "Motrix Server 返回了协议层错误信封",
                    int(HTTPStatus.BAD_GATEWAY),
                )
            if "error" in parsed or parsed.get("ok") is False:
                raise SecurityBoundaryError(
                    "ENGINE_RPC_ERROR",
                    "Motrix Server 拒绝了该控制面调用",
                    int(HTTPStatus.BAD_GATEWAY),
                )
        return parsed

    def list_engine_tasks(self) -> list[dict[str, Any]]:
        return self._list_engine_tasks()

    def _list_engine_tasks(self) -> list[dict[str, Any]]:
        try:
            raw = self._call_query("query:listTasks", [])
        except SecurityBoundaryError as exc:
            if exc.code == "ENGINE_RPC_ERROR" and "HTTP 404" in exc.message:
                return []
            raise
        if not isinstance(raw, list):
            return []
        return [
            dict(item)
            for item in raw
            if isinstance(item, dict) and str(item.get("id") or "").strip()
        ]

    def _matches_save_dir(self, task_item: dict[str, Any], host_save_dir: Path | None) -> bool:
        if host_save_dir is None:
            return True
        expected_dir = (
            _host_dir_to_container_path(
                host_save_dir,
                self.host_data_root,
                self.container_download_root,
            )
            .replace("\\", "/")
            .rstrip("/")
        )
        if not expected_dir:
            return True
        for key in ("saveDir", "diskPath"):
            raw_val = task_item.get(key)
            if not isinstance(raw_val, str) or not raw_val.strip():
                continue
            norm_val = raw_val.replace("\\", "/").rstrip("/")
            if ".." in PurePosixPath(norm_val).parts:
                continue
            norm_val = str(PurePosixPath(norm_val))
            norm_expected = str(PurePosixPath(expected_dir))
            if norm_val == norm_expected or (key == "diskPath" and norm_val.startswith(norm_expected + "/")):
                return True
        return False

    def resolve_followed_task(
        self,
        engine_gid: str,
        *,
        info_hash: str | None = None,
        source_uri: str | None = None,
        host_save_dir: Path | None = None,
        exclude_task_ids: set[str] | None = None,
        prefetched_tasks: list[dict[str, Any]] | None = None,
    ) -> tuple[str, list[str]]:
        excluded = set(exclude_task_ids or ())
        listed = prefetched_tasks if prefetched_tasks is not None else self._list_engine_tasks()
        if not listed:
            return engine_gid, []

        norm_hash = (info_hash or "").strip().lower()
        if norm_hash:
            matched = [
                item
                for item in listed
                if str(item.get("infoHash") or "").strip().lower() == norm_hash
                and str(item.get("id") or "").strip() not in excluded
            ]
            live = [
                item
                for item in matched
                if str(item.get("status") or "").strip().lower() != "removed"
            ]
            if not live:
                return engine_gid, []

            def _rank(item: dict[str, Any]) -> tuple[int, int, int, int, int]:
                tid = str(item.get("id") or "").strip()
                t_type = str(item.get("type") or "").strip().lower()
                t_status = str(item.get("status") or "").strip().lower()
                return (
                    1 if t_type == "bt" else 0,
                    1 if t_status in ("downloading", "seeding", "paused", "queued", "finalizing") else 0,
                    max(0, _safe_int(item.get("totalBytes"), 0)),
                    max(0, _safe_int(item.get("downloadedBytes"), 0)),
                    1 if tid == engine_gid else 0,
                )

            best_item = max(live, key=_rank)
            best_id = str(best_item.get("id") or "").strip()
            superseded = [
                str(item.get("id") or "").strip()
                for item in matched
                if str(item.get("id") or "").strip() != best_id
                and (
                    str(item.get("id") or "").strip() == engine_gid
                    or str(item.get("type") or "").strip().lower() == "magnet"
                )
            ]
            return best_id, superseded

        clean_uri = (source_uri or "").strip()
        if clean_uri:
            if engine_gid and any(str(item.get("id") or "").strip() == engine_gid for item in listed):
                return engine_gid, []
            candidates = [
                item
                for item in listed
                if str(item.get("status") or "").strip().lower() != "removed"
                and str(item.get("id") or "").strip() not in excluded
                and clean_uri in [str(u) for u in (item.get("uris") or []) if isinstance(u, str)]
                and self._matches_save_dir(item, host_save_dir)
            ]
            if len(candidates) == 1:
                return str(candidates[0].get("id") or "").strip(), []
        return engine_gid, []

    def find_related_task_ids(
        self,
        engine_gid: str,
        *,
        info_hash: str | None = None,
        source_uri: str | None = None,
        host_save_dir: Path | None = None,
        exclude_task_ids: set[str] | None = None,
    ) -> list[str]:
        excluded = set(exclude_task_ids or ())
        listed = self._list_engine_tasks()
        related: list[str] = []
        norm_hash = (info_hash or "").strip().lower()
        clean_uri = (source_uri or "").strip()
        if norm_hash:
            matches = [
                item
                for item in listed
                if str(item.get("infoHash") or "").strip().lower() == norm_hash
                and str(item.get("id") or "").strip() not in excluded
                and str(item.get("status") or "").strip().lower() != "removed"
            ]
            # Stop real BT download tasks before retiring metadata/original handles.
            matches.sort(
                key=lambda item: (
                    0 if str(item.get("type") or "").strip().lower() == "bt" else 1,
                    0 if str(item.get("id") or "").strip() != engine_gid else 1,
                )
            )
            for item in matches:
                tid = str(item.get("id") or "").strip()
                if tid and tid not in related:
                    related.append(tid)
        elif clean_uri and (
            not engine_gid
            or not any(str(item.get("id") or "").strip() == engine_gid for item in listed)
        ):
            for item in listed:
                tid = str(item.get("id") or "").strip()
                if (
                    not tid
                    or tid in excluded
                    or str(item.get("status") or "").strip().lower() == "removed"
                ):
                    continue
                uris = [str(u) for u in (item.get("uris") or []) if isinstance(u, str)]
                if clean_uri in uris and self._matches_save_dir(item, host_save_dir) and tid not in related:
                    related.append(tid)

        if engine_gid and engine_gid not in excluded and engine_gid not in related:
            related.append(engine_gid)
        return related

    def _call_command(self, channel: str, args: list[Any]) -> Any:
        return self._post_rpc("command", channel, args)

    def _call_query(self, channel: str, args: list[Any]) -> Any:
        return self._post_rpc("query", channel, args)

    def add_uri(self, uri: str, host_save_dir: Path, task_name: str) -> str:
        effective_save_dir = _host_dir_to_container_path(
            host_save_dir,
            self.host_data_root,
            self.container_download_root,
        )
        if uri.lower().startswith("magnet:?"):
            req_payload: dict[str, Any] = {
                "type": "bt",
                "payload": {"kind": "magnet", "uri": uri},
                "selectedFiles": [],
                "saveDir": effective_save_dir,
                "displayName": task_name,
            }
        else:
            req_payload = {
                "type": "http",
                "uris": [uri],
                "saveDir": effective_save_dir,
                "filename": task_name,
                "headers": [],
            }
        res = self._call_command("command:createTask", [req_payload])
        if not isinstance(res, dict):
            raise SecurityBoundaryError(
                "ENGINE_RPC_ERROR",
                "Motrix Server 未返回有效的任务创建结果",
                int(HTTPStatus.BAD_GATEWAY),
            )
        outcome = str(res.get("outcome") or "").strip()
        task_id = str(res.get("taskId") or "").strip()
        if outcome not in ("created", "reused", "rechecked") or not task_id:
            raise SecurityBoundaryError(
                "ENGINE_RPC_ERROR",
                f"Motrix Server 未能接纳该下载任务 ({outcome or 'unknown'})",
                int(HTTPStatus.BAD_GATEWAY),
            )
        return task_id

    def add_torrent(self, torrent_bytes: bytes, filename: str, host_save_dir: Path, task_name: str) -> str:
        effective_save_dir = _host_dir_to_container_path(
            host_save_dir,
            self.host_data_root,
            self.container_download_root,
        )
        safe_filename = _sanitize_torrent_filename(filename)
        req_payload: dict[str, Any] = {
            "type": "bt",
            "payload": {
                "kind": "torrent",
                "torrentBase64": base64.b64encode(torrent_bytes).decode("ascii"),
                "filename": safe_filename,
            },
            "selectedFiles": [],
            "saveDir": effective_save_dir,
            "displayName": task_name,
        }
        res = self._call_command("command:createTask", [req_payload])
        if not isinstance(res, dict):
            raise SecurityBoundaryError(
                "ENGINE_RPC_ERROR",
                "Motrix Server 未返回有效的种子任务创建结果",
                int(HTTPStatus.BAD_GATEWAY),
            )
        outcome = str(res.get("outcome") or "").strip()
        task_id = str(res.get("taskId") or "").strip()
        if outcome not in ("created", "reused", "rechecked") or not task_id:
            raise SecurityBoundaryError(
                "ENGINE_RPC_ERROR",
                f"Motrix Server 未能接纳该种子任务 ({outcome or 'unknown'})",
                int(HTTPStatus.BAD_GATEWAY),
            )
        return task_id

    def apply_action(self, engine_gid: str, action: str) -> None:
        if not engine_gid:
            raise SecurityBoundaryError("ENGINE_RPC_ERROR", "任务缺少 Motrix 任务标识", int(HTTPStatus.CONFLICT))
        if action == "pause":
            res = self._call_command("command:pauseTask", [engine_gid])
        elif action == "resume":
            res = self._call_command("command:resumeTask", [engine_gid])
        elif action == "delete":
            res = self._call_command(
                "command:removeTask",
                [{"taskId": engine_gid, "deleteWithFiles": False}],
            )
        else:
            raise ValueError(f"Unsupported engine action: {action!r}")

        if not isinstance(res, dict) or res.get("ok") is not True:
            raise SecurityBoundaryError(
                "ENGINE_RPC_ERROR",
                f"Motrix Server 未确认执行动作 {action}",
                int(HTTPStatus.BAD_GATEWAY),
            )

    def apply_speed_limits(self, download_mib: int, upload_mib: int) -> None:
        res = self._call_command(
            "command:updateSettings",
            [
                {
                    "speedLimit": {
                        "turtle": "off",
                        "base": {
                            "download": int(download_mib) * 1024 * 1024,
                            "upload": int(upload_mib) * 1024 * 1024,
                        },
                    }
                }
            ],
        )
        if not isinstance(res, dict) or res.get("saved") is not True:
            raise SecurityBoundaryError(
                "ENGINE_RPC_ERROR",
                "Motrix Server 未确认保存全局速率上限",
                int(HTTPStatus.BAD_GATEWAY),
            )

    def query_task_completion(self, engine_gid: str) -> dict[str, Any]:
        if not engine_gid:
            return {"engineCompleted": False, "files": []}
        detail = self._call_query("query:getTaskDetail", [engine_gid])
        if not isinstance(detail, dict):
            return {"engineCompleted": False, "files": [], "engineMissing": detail is None}

        status_str = str(detail.get("status") or "").strip().lower()
        transition_phase = str(detail.get("transitionPhase") or "idle").strip().lower()
        detail_type = str(detail.get("type") or "").strip().lower()
        detail_kind = str(detail.get("kind") or "").strip().lower()
        info_hash = str(detail.get("infoHash") or "").strip().lower()
        total_bytes = max(0, _safe_int(detail.get("totalBytes"), 0))
        downloaded_bytes = max(0, _safe_int(detail.get("downloadedBytes"), 0))
        raw_save_dir = detail.get("saveDir")
        save_dir_raw = raw_save_dir if isinstance(raw_save_dir, str) and raw_save_dir.strip() else ""
        save_dir = (
            _container_path_to_host_path(save_dir_raw, self.host_data_root, self.container_download_root)
            if save_dir_raw
            else ""
        )
        raw_disk_path = detail.get("diskPath")
        disk_path_raw = raw_disk_path if isinstance(raw_disk_path, str) and raw_disk_path.strip() else ""
        disk_path = (
            _container_path_to_host_path(disk_path_raw, self.host_data_root, self.container_download_root)
            if disk_path_raw
            else ""
        )
        raw_final_path = detail.get("finalPath")
        final_path_raw = raw_final_path if isinstance(raw_final_path, str) and raw_final_path.strip() else ""
        final_path = (
            _container_path_to_host_path(final_path_raw, self.host_data_root, self.container_download_root)
            if final_path_raw
            else ""
        )
        raw_final_name = detail.get("finalName")
        final_name = raw_final_name if isinstance(raw_final_name, str) and raw_final_name.strip() else ""

        is_bt_detail = detail_kind == "bt" or detail_type in ("bt", "magnet")
        raw_files = self._call_query("query:getTaskFiles", [engine_gid])
        selected_files: list[dict[str, Any]] = []
        if isinstance(raw_files, list):
            for f_entry in raw_files:
                if not isinstance(f_entry, dict):
                    continue
                if f_entry.get("selected", True) is False:
                    continue
                raw_rel_or_abs = f_entry.get("path")
                rel_or_abs = str(raw_rel_or_abs) if raw_rel_or_abs is not None else ""
                if not rel_or_abs or not rel_or_abs.strip():
                    continue
                mapped_path = _container_path_to_host_path(
                    rel_or_abs,
                    self.host_data_root,
                    self.container_download_root,
                )
                f_path_obj = Path(mapped_path)
                if f_path_obj.is_absolute():
                    resolved_str = mapped_path
                elif (
                    is_bt_detail
                    and disk_path
                    and disk_path != save_dir
                    and not disk_path.endswith(".motrix")
                ):
                    dp_obj = Path(disk_path)
                    norm_mapped = mapped_path.replace("\\", "/").lstrip("/")
                    if dp_obj.name == norm_mapped and not dp_obj.is_dir():
                        resolved_str = disk_path
                    elif norm_mapped.startswith(dp_obj.name + "/"):
                        resolved_str = str(dp_obj.parent / mapped_path)
                    elif (dp_obj / mapped_path).exists():
                        resolved_str = str(dp_obj / mapped_path)
                    elif save_dir:
                        resolved_str = str(Path(save_dir) / mapped_path)
                    else:
                        resolved_str = str(dp_obj / mapped_path)
                elif save_dir:
                    resolved_str = str(Path(save_dir) / mapped_path)
                else:
                    resolved_str = mapped_path
                raw_sz = f_entry.get("size")
                parsed_sz = _safe_int(raw_sz, -1)
                has_valid_sz = parsed_sz >= 0
                selected_files.append(
                    {
                        "path": resolved_str,
                        "size": parsed_sz,
                        "hasValidSize": has_valid_sz,
                        "completedBytes": _safe_int(f_entry.get("completedBytes"), -1),
                    }
                )

        if (
            not selected_files
            and (detail_kind == "direct" or detail_type in ("http", "ftp"))
        ):
            direct_target = final_path or (str(Path(save_dir) / final_name) if (save_dir and final_name) else "")
            if direct_target:
                selected_files.append(
                    {
                        "path": direct_target,
                        "size": total_bytes,
                        "hasValidSize": total_bytes > 0,
                        "completedBytes": _safe_int(detail.get("downloadedBytes"), -1),
                    }
                )

        is_metadata_only_magnet = detail_type == "magnet" and (
            not selected_files
            or (
                len(selected_files) == 1
                and (
                    selected_files[0]["path"].lower().endswith(".torrent")
                    or "[metadata]" in Path(selected_files[0]["path"]).name.lower()
                )
            )
        )
        all_files_done = bool(selected_files) and all(
            f["hasValidSize"] and f["completedBytes"] >= f["size"] for f in selected_files
        )
        manifest_total = sum(max(0, f["size"]) for f in selected_files)
        effective_total = manifest_total if manifest_total > 0 else total_bytes
        result_doc: dict[str, Any] = {
            "engineCompleted": (
                not is_metadata_only_magnet
                and status_str == "completed"
                and transition_phase == "idle"
                and effective_total > 0
                and downloaded_bytes >= effective_total
                and all_files_done
            ),
            "status": status_str,
            "totalBytes": effective_total,
            "downloadedBytes": downloaded_bytes,
            "downloadSpeed": max(0, _safe_int(detail.get("downloadSpeed"), 0)),
            "uploadSpeed": max(0, _safe_int(detail.get("uploadSpeed"), 0)),
            "files": [
                {
                    "path": f["path"],
                    "size": f["size"],
                    "completedBytes": f["completedBytes"],
                }
                for f in selected_files
            ],
        }
        if save_dir:
            result_doc["saveDir"] = save_dir
        if disk_path:
            result_doc["diskPath"] = disk_path
        if info_hash:
            result_doc["infoHash"] = info_hash
        return result_doc

    def _build_lightweight_task_state(self, item: dict[str, Any]) -> dict[str, Any]:
        status_str = str(item.get("status") or "").strip().lower()
        total_bytes = max(0, _safe_int(item.get("totalBytes"), 0))
        downloaded_bytes = max(0, _safe_int(item.get("downloadedBytes"), 0))
        raw_save_dir = item.get("saveDir")
        save_dir_raw = raw_save_dir if isinstance(raw_save_dir, str) and raw_save_dir.strip() else ""
        save_dir = (
            _container_path_to_host_path(save_dir_raw, self.host_data_root, self.container_download_root)
            if save_dir_raw
            else ""
        )
        raw_disk_path = item.get("diskPath")
        disk_path_raw = raw_disk_path if isinstance(raw_disk_path, str) and raw_disk_path.strip() else ""
        disk_path = (
            _container_path_to_host_path(disk_path_raw, self.host_data_root, self.container_download_root)
            if disk_path_raw
            else ""
        )
        info_hash = str(item.get("infoHash") or "").strip().lower()
        result_doc: dict[str, Any] = {
            "engineCompleted": False,
            "status": status_str,
            "totalBytes": total_bytes,
            "downloadedBytes": downloaded_bytes,
            "downloadSpeed": max(0, _safe_int(item.get("downloadSpeed"), 0)),
            "uploadSpeed": max(0, _safe_int(item.get("uploadSpeed"), 0)),
            "files": [],
        }
        if save_dir:
            result_doc["saveDir"] = save_dir
        if disk_path:
            result_doc["diskPath"] = disk_path
        if info_hash:
            result_doc["infoHash"] = info_hash
        return result_doc

    def query_tasks_batch(
        self,
        engine_gids: list[str],
        *,
        prefetched_tasks: list[dict[str, Any]] | None = None,
    ) -> dict[str, dict[str, Any]]:
        if not engine_gids:
            return {}
        listed = prefetched_tasks if prefetched_tasks is not None else self._list_engine_tasks()
        by_id: dict[str, dict[str, Any]] = {}
        for item in listed:
            if isinstance(item, dict):
                tid = str(item.get("id") or "").strip()
                if tid:
                    by_id[tid] = item
        results: dict[str, dict[str, Any]] = {}
        seen: set[str] = set()
        detail_gids: list[str] = []
        for raw_gid in engine_gids:
            gid = str(raw_gid or "").strip()
            if not gid or gid in seen:
                continue
            seen.add(gid)
            item = by_id.get(gid)
            if item is None:
                detail_gids.append(gid)
                continue
            status_str = str(item.get("status") or "").strip().lower()
            if status_str == "completed":
                detail_gids.append(gid)
            else:
                results[gid] = self._build_lightweight_task_state(item)

        unreachable_exc: BaseException | None = None
        for gid in detail_gids:
            # Absent from listTasks or completion candidate: lazily query detail/files
            try:
                results[gid] = self.query_task_completion(gid)
            except Exception as exc:
                if _is_engine_unreachable_exc(exc):
                    unreachable_exc = exc
                    break
                continue
        if unreachable_exc is not None and not results:
            raise unreachable_exc
        return results


PENDING_TAG_PREFIX = "pending-tag:"
MOTRIX_BTIH_WATCH_PREFIX = f"{PENDING_TAG_PREFIX}motrix-btih:"
MOTRIX_FOLLOWUP_WATCH_TTL_SEC = 30
CANCEL_PAUSE_RETRY_SEC = 30


class QbittorrentWebApiDriver:
    """Real loopback qBittorrent Web API v2 driver; propagates errors and never fakes success."""

    supports_correlation_tag = True

    def __init__(
        self,
        *,
        api_url: str = "http://127.0.0.1:18088",
        credentials_file: Path | None = None,
        timeout_sec: float = 8.0,
        poll_attempts: int = 16,
        poll_interval_sec: float = 0.15,
        host_data_root: Path | None = None,
        container_download_root: str = "/nas-data",
    ) -> None:
        self.api_url = (api_url or "").strip().rstrip("/")
        self.credentials_file = credentials_file
        self.timeout_sec = timeout_sec
        self.poll_attempts = max(1, int(poll_attempts))
        self.poll_interval_sec = max(0.0, float(poll_interval_sec))
        self.host_data_root = host_data_root
        self.container_download_root = container_download_root
        self._jar = http.cookiejar.CookieJar()
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPCookieProcessor(self._jar),
        )
        self._auth_lock = threading.RLock()
        self._authenticated = False
        self._login_gen = 0

    def _login_if_configured(self) -> None:
        if not _path_present(self.credentials_file):
            return
        assert self.credentials_file is not None
        with self._auth_lock:
            try:
                creds = json.loads(read_regular_file_bytes(self.credentials_file, max_bytes=8192).decode("utf-8"))
            except SecurityBoundaryError:
                raise
            except Exception as exc:
                raise SecurityBoundaryError(
                    "ENGINE_RPC_ERROR",
                    "本机 qBittorrent Web API 凭据文件读取或解析失败",
                    int(HTTPStatus.BAD_GATEWAY),
                ) from exc
            username = str(creds.get("username") or "admin")
            password = str(creds.get("password") or "")
            form = urllib.parse.urlencode({"username": username, "password": password}).encode("utf-8")
            req = urllib.request.Request(
                f"{self.api_url}/api/v2/auth/login",
                data=form,
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Referer": self.api_url,
                },
                method="POST",
            )
            try:
                with self._opener.open(req, timeout=self.timeout_sec) as resp:
                    resp_status = int(getattr(resp, "status", 200) or 200)
                    txt = resp.read(1024).decode("utf-8", errors="replace").strip()
            except Exception as exc:
                if isinstance(exc, urllib.error.HTTPError):
                    exc.close()
                raise SecurityBoundaryError(
                    "ENGINE_UNAVAILABLE",
                    "无法登录本机 qBittorrent Web API，请确认容器已启动",
                    int(HTTPStatus.SERVICE_UNAVAILABLE),
                ) from exc
            # qBittorrent v5.2+ returns HTTP 204 No Content with Set-Cookie on valid login;
            # older versions return HTTP 200 "Ok." while invalid credentials return HTTP 200 "Fails.".
            if not (resp_status == 204 or txt.lower() == "ok."):
                raise SecurityBoundaryError(
                    "ENGINE_RPC_ERROR",
                    "本机 qBittorrent Web API 凭据校验未通过",
                    int(HTTPStatus.BAD_GATEWAY),
                )
            self._login_gen += 1
            self._authenticated = True

    def _request(
        self,
        method: str,
        path: str,
        form_fields: dict[str, Any] | None = None,
        *,
        raw_body: bytes | None = None,
        content_type: str | None = None,
        allow_404_fallback: bool = False,
        mark_add_rejected: bool = False,
    ) -> tuple[int, bytes]:
        if not self.api_url:
            err = SecurityBoundaryError(
                "ENGINE_UNCONFIGURED",
                "qBittorrent Web API 地址未配置",
                int(HTTPStatus.SERVICE_UNAVAILABLE),
            )
            if mark_add_rejected:
                setattr(err, "add_rejected", True)
            raise err
        with self._auth_lock:
            if not self._authenticated and _path_present(self.credentials_file):
                try:
                    self._login_if_configured()
                except Exception as exc:
                    if mark_add_rejected:
                        setattr(exc, "add_rejected", True)
                    raise
            auth_gen = self._login_gen

        if raw_body is not None:
            data: bytes | None = raw_body
        elif form_fields is not None:
            data = urllib.parse.urlencode(form_fields).encode("utf-8")
        else:
            data = b"" if method == "POST" else None
        headers = {"Referer": self.api_url}
        if content_type is not None:
            headers["Content-Type"] = content_type
        elif form_fields is not None or method == "POST":
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        req = urllib.request.Request(f"{self.api_url}{path}", data=data, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=self.timeout_sec) as resp:
                raw_body = resp.read(MAX_ENGINE_RESPONSE_BYTES + 1)
                if len(raw_body) > MAX_ENGINE_RESPONSE_BYTES:
                    raise SecurityBoundaryError(
                        "ENGINE_RESPONSE_TOO_LARGE",
                        "qBittorrent 引擎返回的响应体积超出安全上限",
                        int(HTTPStatus.BAD_GATEWAY),
                    )
                return resp.status, raw_body
        except urllib.error.HTTPError as exc:
            code = exc.code
            exc.close()
            if code == 404 and allow_404_fallback:
                return 404, b""
            if code == 403 and _path_present(self.credentials_file):
                try:
                    with self._auth_lock:
                        if self._login_gen == auth_gen:
                            self._authenticated = False
                            self._login_if_configured()
                except Exception as login_exc:
                    if mark_add_rejected:
                        setattr(login_exc, "add_rejected", True)
                    raise
                req_retry = urllib.request.Request(f"{self.api_url}{path}", data=data, headers=headers, method=method)
                try:
                    with self._opener.open(req_retry, timeout=self.timeout_sec) as resp2:
                        raw_body2 = resp2.read(MAX_ENGINE_RESPONSE_BYTES + 1)
                        if len(raw_body2) > MAX_ENGINE_RESPONSE_BYTES:
                            raise SecurityBoundaryError(
                                "ENGINE_RESPONSE_TOO_LARGE",
                                "qBittorrent 引擎返回的响应体积超出安全上限",
                                int(HTTPStatus.BAD_GATEWAY),
                            )
                        return resp2.status, raw_body2
                except urllib.error.HTTPError as exc2:
                    exc2.close()
                    err2 = SecurityBoundaryError(
                        "ENGINE_RPC_ERROR",
                        f"qBittorrent 引擎拒绝了请求 (HTTP {exc2.code})",
                        int(HTTPStatus.BAD_GATEWAY),
                    )
                    if mark_add_rejected:
                        setattr(err2, "add_rejected", True)
                    raise err2 from exc2
                except SecurityBoundaryError:
                    raise
                except Exception as exc2:
                    err2 = SecurityBoundaryError(
                        "ENGINE_UNAVAILABLE",
                        "无法连接本机 qBittorrent 下载引擎，请确认容器正在运行",
                        int(HTTPStatus.SERVICE_UNAVAILABLE),
                    )
                    if mark_add_rejected and _is_pre_connect_network_error(exc2):
                        setattr(err2, "add_rejected", True)
                    raise err2 from exc2
            err = SecurityBoundaryError(
                "ENGINE_RPC_ERROR",
                f"qBittorrent 引擎响应异常 (HTTP {code})",
                int(HTTPStatus.BAD_GATEWAY),
            )
            if mark_add_rejected:
                setattr(err, "add_rejected", True)
            raise err from exc
        except SecurityBoundaryError:
            raise
        except Exception as exc:
            err = SecurityBoundaryError(
                "ENGINE_UNAVAILABLE",
                "无法连接本机 qBittorrent 下载引擎，请确认容器正在运行",
                int(HTTPStatus.SERVICE_UNAVAILABLE),
            )
            if mark_add_rejected and _is_pre_connect_network_error(exc):
                setattr(err, "add_rejected", True)
            raise err from exc

    @staticmethod
    def _parse_json_response(raw_bytes: bytes, default_empty: str = "[]") -> Any:
        try:
            return json.loads(raw_bytes.decode("utf-8") or default_empty)
        except Exception as exc:
            raise SecurityBoundaryError(
                "ENGINE_RPC_ERROR",
                "qBittorrent 引擎返回了无法解析的 JSON 响应",
                int(HTTPStatus.BAD_GATEWAY),
            ) from exc

    def _resolve_tag_to_hash(self, corr_tag: str) -> str | None:
        if not corr_tag:
            return None
        info_path = f"/api/v2/torrents/info?tag={urllib.parse.quote(corr_tag)}"
        _, raw_after = self._request("GET", info_path)
        parsed = self._parse_json_response(raw_after, "[]")
        if not isinstance(parsed, list):
            return None
        for item in parsed:
            if not isinstance(item, dict) or not item.get("hash"):
                continue
            item_tags = {
                t.strip()
                for t in str(item.get("tags") or "").split(",")
                if t.strip()
            }
            if corr_tag in item_tags:
                return str(item["hash"]).lower()
        return None

    def resolve_pending_gid(self, engine_gid: str) -> str:
        if not engine_gid.startswith(PENDING_TAG_PREFIX):
            return engine_gid
        corr_tag = engine_gid[len(PENDING_TAG_PREFIX) :].strip()
        resolved = self._resolve_tag_to_hash(corr_tag)
        return resolved if resolved else engine_gid

    def _check_add_response(self, body: bytes) -> tuple[bool, list[str]]:
        legacy_reply = body.strip().lower()
        if legacy_reply == b"ok.":
            return False, []
        if legacy_reply != b"fails.":
            # qBittorrent 5.2 reports accepted and asynchronous additions separately.
            result = self._parse_json_response(body)
            if isinstance(result, dict):
                succ = _safe_int(result.get("success_count"))
                pend = _safe_int(result.get("pending_count"))
                if succ > 0 or pend > 0:
                    raw_ids = result.get("added_torrent_ids")
                    added_ids = [
                        str(item).strip().lower()
                        for item in (raw_ids if isinstance(raw_ids, list) else [])
                        if isinstance(item, str) and item.strip()
                    ]
                    return (succ <= 0 and pend > 0), added_ids
            if not isinstance(result, dict) or _safe_int(result.get("failure_count")) <= 0:
                # Keep the submission tag available for reconciliation after an ambiguous reply.
                raise SecurityBoundaryError(
                    "ENGINE_RPC_ERROR", "qBittorrent 引擎未确认添加结果", int(HTTPStatus.BAD_GATEWAY)
                )
        err = SecurityBoundaryError(
            "ENGINE_RPC_ERROR", "qBittorrent 引擎拒绝添加该下载链接", int(HTTPStatus.BAD_GATEWAY)
        )
        setattr(err, "add_rejected", True)
        raise err

    def add_uri(
        self,
        uri: str,
        host_save_dir: Path,
        task_name: str,
        *,
        correlation_tag: str | None = None,
    ) -> str:
        btih = _extract_btih_hex(uri)
        corr_tag = (correlation_tag or "").strip() or f"xmhub-{secrets.token_hex(8)}"

        effective_save_path = _host_dir_to_container_path(
            host_save_dir,
            self.host_data_root,
            self.container_download_root,
        )
        _, body = self._request(
            "POST",
            "/api/v2/torrents/add",
            {
                "urls": uri,
                "savepath": effective_save_path,
                "rename": task_name,
                "tags": corr_tag,
            },
            mark_add_rejected=True,
        )
        is_pending, added_ids = self._check_add_response(body)
        if added_ids:
            return added_ids[0]
        if btih is not None and not is_pending:
            return btih

        for attempt in range(self.poll_attempts):
            resolved = self._resolve_tag_to_hash(corr_tag)
            if resolved:
                return resolved
            if btih is not None:
                _, raw_by_hash = self._request(
                    "GET", f"/api/v2/torrents/info?hashes={urllib.parse.quote(btih)}"
                )
                parsed_h = self._parse_json_response(raw_by_hash, "[]")
                if isinstance(parsed_h, list) and any(
                    isinstance(item, dict) and str(item.get("hash") or "").strip().lower() == btih.lower()
                    for item in parsed_h
                ):
                    return btih.lower()
            if attempt + 1 < self.poll_attempts and self.poll_interval_sec > 0:
                time.sleep(self.poll_interval_sec)

        # The engine accepted the URL, but the torrent may not have arrived yet.
        return f"{PENDING_TAG_PREFIX}{corr_tag}"

    def add_torrent(
        self,
        torrent_bytes: bytes,
        filename: str,
        host_save_dir: Path,
        task_name: str,
        *,
        correlation_tag: str | None = None,
        info_hash: str | None = None,
    ) -> str:
        corr_tag = (correlation_tag or "").strip() or f"xmhub-{secrets.token_hex(8)}"
        safe_filename = _sanitize_torrent_filename(filename)
        effective_save_path = _host_dir_to_container_path(
            host_save_dir,
            self.host_data_root,
            self.container_download_root,
        )
        boundary = f"----xmhub-torrent-{secrets.token_hex(12)}"
        parts: list[bytes] = []
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="torrents"; filename="{safe_filename}"\r\n'
            f"Content-Type: application/x-bittorrent\r\n\r\n".encode("utf-8")
            + torrent_bytes
            + b"\r\n"
        )
        for field_name, field_value in (
            ("savepath", effective_save_path),
            ("rename", task_name),
            ("tags", corr_tag),
        ):
            parts.append(
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{field_name}"\r\n\r\n'
                f"{field_value}\r\n".encode("utf-8")
            )
        parts.append(f"--{boundary}--\r\n".encode("utf-8"))
        multipart_body = b"".join(parts)

        _, body = self._request(
            "POST",
            "/api/v2/torrents/add",
            raw_body=multipart_body,
            content_type=f"multipart/form-data; boundary={boundary}",
            mark_add_rejected=True,
        )
        is_pending, added_ids = self._check_add_response(body)
        if added_ids:
            return added_ids[0]
        clean_hash = (info_hash or "").strip().lower() or None
        if clean_hash is not None and not is_pending:
            return clean_hash

        for attempt in range(self.poll_attempts):
            resolved = self._resolve_tag_to_hash(corr_tag)
            if resolved:
                return resolved
            if clean_hash is not None:
                _, raw_by_hash = self._request(
                    "GET", f"/api/v2/torrents/info?hashes={urllib.parse.quote(clean_hash)}"
                )
                parsed_h = self._parse_json_response(raw_by_hash, "[]")
                if isinstance(parsed_h, list) and any(
                    isinstance(item, dict) and str(item.get("hash") or "").strip().lower() == clean_hash
                    for item in parsed_h
                ):
                    return clean_hash
            if attempt + 1 < self.poll_attempts and self.poll_interval_sec > 0:
                time.sleep(self.poll_interval_sec)

        return f"{PENDING_TAG_PREFIX}{corr_tag}"

    def apply_action(self, engine_gid: str, action: str) -> None:
        if not engine_gid:
            raise SecurityBoundaryError("ENGINE_RPC_ERROR", "任务缺少种子哈希标识", int(HTTPStatus.CONFLICT))
        resolved_gid = self.resolve_pending_gid(engine_gid)
        if resolved_gid.startswith(PENDING_TAG_PREFIX):
            raise SecurityBoundaryError(
                "ENGINE_TASK_PENDING",
                "qBittorrent 正在拉取远端种子文件，待哈希生成后即可操作",
                int(HTTPStatus.CONFLICT),
            )
        engine_gid = resolved_gid
        if action == "pause":
            st, _ = self._request(
                "POST", "/api/v2/torrents/stop", {"hashes": engine_gid}, allow_404_fallback=True
            )
            if st == 404:
                self._request("POST", "/api/v2/torrents/pause", {"hashes": engine_gid})
            return
        if action == "resume":
            st, _ = self._request(
                "POST", "/api/v2/torrents/start", {"hashes": engine_gid}, allow_404_fallback=True
            )
            if st == 404:
                self._request("POST", "/api/v2/torrents/resume", {"hashes": engine_gid})
            return
        if action == "delete":
            self._request(
                "POST",
                "/api/v2/torrents/delete",
                {"hashes": engine_gid, "deleteFiles": "false"},
            )
            return
        raise ValueError(f"Unsupported engine action: {action!r}")

    def apply_speed_limits(self, download_mib: int, upload_mib: int) -> None:
        self._request(
            "POST",
            "/api/v2/transfer/setDownloadLimit",
            {"limit": int(download_mib) * 1024 * 1024},
        )
        self._request(
            "POST",
            "/api/v2/transfer/setUploadLimit",
            {"limit": int(upload_mib) * 1024 * 1024},
        )

    def _build_qb_task_state(
        self,
        engine_gid: str,
        t_info: dict[str, Any],
        *,
        fetch_files: bool,
    ) -> dict[str, Any]:
        progress = _safe_finite_float(t_info.get("progress"), 0.0, lo=0.0, hi=1.0)
        amount_left = _safe_int(t_info.get("amount_left"), -1)
        total_size = max(0, _safe_int(t_info.get("size") or t_info.get("total_size"), 0))
        raw_save_root = t_info.get("save_path")
        save_root_raw = raw_save_root if isinstance(raw_save_root, str) and raw_save_root.strip() else ""
        save_root = (
            _container_path_to_host_path(save_root_raw, self.host_data_root, self.container_download_root)
            if save_root_raw
            else ""
        )

        files_out: list[dict[str, Any]] = []
        unselected_paths: list[str] = []
        if fetch_files:
            _, raw_files = self._request(
                "GET",
                f"/api/v2/torrents/files?hash={urllib.parse.quote(engine_gid)}",
            )
            f_items = self._parse_json_response(raw_files, "[]")
            if isinstance(f_items, list):
                for f_entry in f_items:
                    if isinstance(f_entry, dict) and f_entry.get("name"):
                        rel_name = str(f_entry["name"]).lstrip("/")
                        full_p = str(Path(save_root) / rel_name) if save_root else rel_name
                        raw_prio = f_entry.get("priority")
                        if not isinstance(raw_prio, bool) and _safe_int(raw_prio, -1) == 0:
                            unselected_paths.append(full_p)
                            continue
                        f_sz = _safe_int(f_entry.get("size"), -1)
                        f_prog = _safe_finite_float(f_entry.get("progress"), -1.0)
                        files_out.append(
                            {
                                "path": full_p,
                                "relPath": rel_name,
                                "size": f_sz,
                                "progress": f_prog,
                                "completedBytes": int(round(f_prog * f_sz)) if 0 <= f_prog <= 1 and f_sz >= 0 else -1,
                            }
                        )
        all_files_done = bool(files_out) and all(
            f["size"] >= 0 and f.get("progress", 0.0) >= 1.0 for f in files_out
        )
        selected_total = sum(max(0, f["size"]) for f in files_out if f["size"] >= 0)
        effective_total = selected_total if selected_total > 0 else total_size
        downloaded_bytes = (
            max(0, effective_total - amount_left)
            if effective_total > 0 and amount_left >= 0
            else int(round(progress * effective_total))
        )
        engine_status = str(t_info.get("state") or "").strip()
        qb_result: dict[str, Any] = {
            "resolvedGid": engine_gid,
            "engineCompleted": (
                fetch_files
                and engine_status.lower() not in ENGINE_TASK_ERRORS
                and progress >= 1.0
                and amount_left == 0
                and effective_total > 0
                and all_files_done
            ),
            "status": engine_status,
            "progress": progress,
            "totalBytes": effective_total,
            "downloadedBytes": downloaded_bytes,
            "downloadSpeed": max(0, _safe_int(t_info.get("dlspeed"), 0)),
            "uploadSpeed": max(0, _safe_int(t_info.get("upspeed"), 0)),
            "files": files_out,
        }
        if unselected_paths:
            qb_result["unselectedPaths"] = unselected_paths
        if re.fullmatch(r"[0-9a-fA-F]{40}", engine_gid):
            qb_result["infoHash"] = engine_gid.lower()
        return qb_result

    def query_task_completion(self, engine_gid: str) -> dict[str, Any]:
        if not engine_gid:
            return {"engineCompleted": False, "files": []}
        resolved_gid = self.resolve_pending_gid(engine_gid)
        if resolved_gid.startswith(PENDING_TAG_PREFIX):
            return {"engineCompleted": False, "status": "fetching_metadata", "files": []}
        engine_gid = resolved_gid
        _, raw_info = self._request(
            "GET",
            f"/api/v2/torrents/info?hashes={urllib.parse.quote(engine_gid)}",
        )
        items = self._parse_json_response(raw_info, "[]")
        if not isinstance(items, list) or not items or not isinstance(items[0], dict):
            return {"engineCompleted": False, "files": [], "engineMissing": bool(raw_info.strip()) and items == []}
        return self._build_qb_task_state(engine_gid, items[0], fetch_files=True)

    def query_tasks_batch(self, engine_gids: list[str]) -> dict[str, dict[str, Any]]:
        if not engine_gids:
            return {}
        results: dict[str, dict[str, Any]] = {}
        concrete_gids: list[str] = []
        seen_concrete: set[str] = set()
        original_to_resolved: dict[str, str] = {}
        unreachable_exc: BaseException | None = None
        for raw_gid in engine_gids:
            gid = str(raw_gid or "").strip()
            if not gid or gid in original_to_resolved:
                continue
            if gid.startswith(PENDING_TAG_PREFIX):
                if unreachable_exc is not None:
                    continue
                try:
                    resolved_gid = self.resolve_pending_gid(gid)
                except Exception as exc:
                    if _is_engine_unreachable_exc(exc):
                        unreachable_exc = exc
                    continue
                if resolved_gid.startswith(PENDING_TAG_PREFIX):
                    results[gid] = {"engineCompleted": False, "status": "fetching_metadata", "files": []}
                    continue
                original_to_resolved[gid] = resolved_gid
            else:
                resolved_gid = gid
                original_to_resolved[gid] = resolved_gid
            low = resolved_gid.lower()
            if low not in seen_concrete:
                seen_concrete.add(low)
                concrete_gids.append(resolved_gid)

        if unreachable_exc is not None:
            if not results:
                raise unreachable_exc
            return results

        if not concrete_gids:
            return results

        # Chunk at 100 hashes to keep URL query lengths well within HTTP server limits.
        chunk_size = 100
        by_hash: dict[str, dict[str, Any]] = {}
        queried_hashes: set[str] = set()
        valid_list_by_hash: dict[str, bool] = {}
        for start in range(0, len(concrete_gids), chunk_size):
            chunk = concrete_gids[start : start + chunk_size]
            hashes_param = urllib.parse.quote("|".join(chunk), safe="|")
            try:
                _, raw_info = self._request("GET", f"/api/v2/torrents/info?hashes={hashes_param}")
                items = self._parse_json_response(raw_info, "[]")
            except Exception as exc:
                if _is_engine_unreachable_exc(exc):
                    unreachable_exc = exc
                    break
                continue
            if not isinstance(items, list) or not raw_info.strip():
                continue
            for c_gid in chunk:
                c_low = c_gid.lower()
                queried_hashes.add(c_low)
                valid_list_by_hash[c_low] = True
            for item in items:
                if isinstance(item, dict):
                    h_val = str(item.get("hash") or "").strip().lower()
                    if h_val:
                        by_hash[h_val] = item

        # Pass 1: Build all non-completion states from already-fetched batch info (zero extra I/O).
        completion_candidates: list[tuple[str, str, dict[str, Any]]] = []
        for orig_gid, resolved_gid in original_to_resolved.items():
            low = resolved_gid.lower()
            if low not in queried_hashes:
                continue
            t_info = by_hash.get(low)
            if t_info is None:
                results[orig_gid] = {
                    "engineCompleted": False,
                    "files": [],
                    "engineMissing": bool(valid_list_by_hash.get(low, False)),
                }
                continue
            progress = _safe_finite_float(t_info.get("progress"), 0.0, lo=0.0, hi=1.0)
            amount_left = _safe_int(t_info.get("amount_left"), -1)
            engine_status = str(t_info.get("state") or "").strip()
            is_completion_candidate = (
                engine_status.lower() not in ENGINE_TASK_ERRORS
                and progress >= 1.0
                and amount_left == 0
            )
            if is_completion_candidate:
                completion_candidates.append((orig_gid, resolved_gid, t_info))
            else:
                try:
                    results[orig_gid] = self._build_qb_task_state(
                        resolved_gid,
                        t_info,
                        fetch_files=False,
                    )
                except Exception:
                    continue

        # Pass 2: Lazily fetch /torrents/files for completion candidates; stop on unreachable engine
        # without discarding already-succeeded task states.
        if unreachable_exc is None:
            for orig_gid, resolved_gid, t_info in completion_candidates:
                try:
                    results[orig_gid] = self._build_qb_task_state(
                        resolved_gid,
                        t_info,
                        fetch_files=True,
                    )
                except Exception as exc:
                    if _is_engine_unreachable_exc(exc):
                        unreachable_exc = exc
                        break
                    continue

        if unreachable_exc is not None and not results:
            raise unreachable_exc
        return results


def build_default_download_driver(
    provider_id: str,
    *,
    engine_config_dir: Path | None = None,
    state_dir: Path | None = None,
    host_data_root: Path | None = None,
) -> DownloadEngineDriver:
    if provider_id == "motrix":
        op_tok_env = os.environ.get("MOTRIX_OPERATOR_TOKEN_FILE", "").strip()
        if op_tok_env:
            tok_path: Path | None = Path(op_tok_env)
        elif engine_config_dir is not None:
            tok_path = engine_config_dir / "operator-token"
        else:
            tok_path = Path("/data/plugin/motrix/engine-config/operator-token")
        return MotrixServerRpcDriver(
            api_url=os.environ.get("MOTRIX_API_URL", "").strip() or "http://127.0.0.1:8080",
            operator_token_file=tok_path,
            host_data_root=host_data_root,
            container_download_root=str(MANAGED_ENGINE_SPECS["motrix"]["downloadMountTarget"]),
        )
    if provider_id == "qbittorrent":
        cred_env = os.environ.get("QBITTORRENT_CREDENTIALS_FILE", "").strip()
        if cred_env:
            cred_path: Path | None = Path(cred_env)
        elif state_dir is not None:
            cred_path = state_dir / "qbittorrent-webui-credentials.json"
        else:
            cred_path = None
        return QbittorrentWebApiDriver(
            api_url=os.environ.get("QBITTORRENT_API_URL", "").strip() or "http://127.0.0.1:18088",
            credentials_file=cred_path,
            host_data_root=host_data_root,
            container_download_root=str(MANAGED_ENGINE_SPECS["qbittorrent"]["downloadMountTarget"]),
        )
    raise ValueError(f"Unsupported download provider: {provider_id!r}")


def _format_bytes_compact(num_bytes: int) -> str:
    n = max(0, int(num_bytes))
    if n < 1024:
        return f"{n} B"
    units = ("KiB", "MiB", "GiB", "TiB")
    val = float(n)
    for u in units:
        val /= 1024.0
        if val < 1024.0 or u == units[-1]:
            return f"{val:.1f} {u}"
    return f"{n} B"


def _format_speed_compact(bps: int) -> str:
    if int(bps) <= 0:
        return "0 B/s"
    return f"{_format_bytes_compact(int(bps))}/s"


def _snapshot_preexisting_target(target_path: Path) -> dict[str, int] | None:
    try:
        lst = os.lstat(target_path)
    except OSError:
        return None
    if not stat.S_ISREG(lst.st_mode) or stat.S_ISLNK(lst.st_mode):
        return None
    return {
        "size": int(lst.st_size),
        "mtimeNs": int(lst.st_mtime_ns),
        "ino": int(lst.st_ino),
    }


def _snapshot_save_dir_entries(
    save_dir: Path,
    *,
    max_entries: int = 2048,
    max_depth: int = 4,
) -> tuple[dict[str, list[int]], bool]:
    snap: dict[str, list[int]] = {}
    complete = True
    try:
        save_st = os.lstat(save_dir)
    except FileNotFoundError:
        return snap, True
    except OSError:
        return snap, False
    if stat.S_ISLNK(save_st.st_mode) or not stat.S_ISDIR(save_st.st_mode):
        return snap, True
    try:
        root = save_dir.resolve()
        root_st = os.lstat(root)
    except OSError:
        return snap, False
    if stat.S_ISLNK(root_st.st_mode) or not stat.S_ISDIR(root_st.st_mode):
        return snap, True

    def _walk(cur: Path, depth: int) -> None:
        nonlocal complete
        if len(snap) >= max_entries:
            complete = False
            return
        try:
            with os.scandir(cur) as it:
                for dent in it:
                    if len(snap) >= max_entries:
                        complete = False
                        return
                    try:
                        if dent.is_symlink():
                            continue
                        if dent.is_file(follow_symlinks=False):
                            st = os.lstat(dent.path)
                            rel = Path(dent.path).relative_to(root).as_posix()
                            snap[rel] = [int(st.st_size), int(st.st_mtime_ns), int(st.st_ino)]
                        elif dent.is_dir(follow_symlinks=False):
                            if depth < max_depth:
                                _walk(Path(dent.path), depth + 1)
                            else:
                                complete = False
                    except FileNotFoundError:
                        continue
                    except OSError:
                        complete = False
                        continue
        except OSError:
            complete = False
            return

    _walk(root, 0)
    return snap, complete


def _is_unmodified_preexisting_entry(
    rel_posix: str,
    lst: os.stat_result,
    *,
    preexisting_entries: dict[str, Any],
    snapshot_complete: bool,
    legacy_preexisting_target: dict[str, Any] | None,
    task_name: str,
    created_at_ns: int,
) -> bool:
    rec = preexisting_entries.get(rel_posix) if isinstance(preexisting_entries, dict) else None
    if rec is None and isinstance(legacy_preexisting_target, dict) and rel_posix == task_name:
        rec = legacy_preexisting_target
    if isinstance(rec, (list, tuple)) and len(rec) == 3:
        try:
            return (
                int(lst.st_size) == int(rec[0])
                and int(lst.st_mtime_ns) == int(rec[1])
                and int(lst.st_ino) == int(rec[2])
            )
        except (TypeError, ValueError):
            return False
    if isinstance(rec, dict):
        try:
            return (
                int(lst.st_size) == _safe_int(rec.get("size"), -1)
                and int(lst.st_mtime_ns) == _safe_int(rec.get("mtimeNs"), -1)
                and int(lst.st_ino) == _safe_int(rec.get("ino"), -1)
            )
        except (TypeError, ValueError):
            return False
    if snapshot_complete:
        return False
    if created_at_ns > 0:
        # Allow 20ms coarse kernel filesystem clock lag relative to high-precision time_ns()
        coarse_cutoff_ns = max(0, created_at_ns - 20_000_000)
        ctime_ns = int(getattr(lst, "st_ctime_ns", lst.st_mtime_ns))
        if int(lst.st_mtime_ns) < coarse_cutoff_ns and ctime_ns < coarse_cutoff_ns:
            return True
    return False


def _verify_engine_manifest_on_disk(
    host_save_dir: Path,
    manifest_files: list[dict[str, Any]],
) -> tuple[int, list[str]]:
    if not isinstance(manifest_files, list) or not manifest_files:
        raise SecurityBoundaryError(
            "ENGINE_MANIFEST_INVALID",
            "下载引擎未返回有效的文件清单，拒绝确认完成",
            int(HTTPStatus.CONFLICT),
        )
    save_root = host_save_dir.resolve()
    if not save_root.exists() or save_root.is_symlink():
        raise SecurityBoundaryError(
            "PAYLOAD_NOT_ON_DISK",
            "下载保存目录不存在或存在非法符号链接",
            int(HTTPStatus.CONFLICT),
        )

    total_verified_bytes = 0
    verified_rel_paths: list[str] = []
    verified_set: set[str] = set()
    for entry in manifest_files:
        if not isinstance(entry, dict):
            raise SecurityBoundaryError(
                "ENGINE_MANIFEST_INVALID",
                "下载引擎文件清单项格式非法",
                int(HTTPStatus.CONFLICT),
            )
        raw_path_val = entry.get("path") if entry.get("path") is not None else entry.get("relPath")
        raw_path_str = str(raw_path_val) if raw_path_val is not None else ""
        if not raw_path_str or not raw_path_str.strip() or "\x00" in raw_path_str:
            raise SecurityBoundaryError(
                "ENGINE_MANIFEST_INVALID",
                "下载引擎返回了空文件路径",
                int(HTTPStatus.CONFLICT),
            )
        raw_sz = entry.get("size")
        if raw_sz is None or isinstance(raw_sz, bool):
            raise SecurityBoundaryError(
                "ENGINE_MANIFEST_INVALID",
                "下载引擎文件清单项缺少有效的预期大小",
                int(HTTPStatus.CONFLICT),
            )
        try:
            expected_file_sz = int(raw_sz)
        except (TypeError, ValueError) as exc:
            raise SecurityBoundaryError(
                "ENGINE_MANIFEST_INVALID",
                "下载引擎文件清单项大小格式非法",
                int(HTTPStatus.CONFLICT),
            ) from exc
        if expected_file_sz < 0:
            raise SecurityBoundaryError(
                "ENGINE_MANIFEST_INVALID",
                "下载引擎返回的文件预期大小无效 (< 0 B)",
                int(HTTPStatus.CONFLICT),
            )

        raw_p = Path(raw_path_str)
        cand = raw_p if raw_p.is_absolute() else (save_root / raw_p)
        cand_in_parent = cand
        try:
            rel_to_save = cand_in_parent.relative_to(save_root)
        except ValueError as exc:
            raise SecurityBoundaryError(
                "SANDBOX_VIOLATION",
                "下载引擎报告的文件路径超出任务保存目录沙箱",
                int(HTTPStatus.FORBIDDEN),
            ) from exc
        if not rel_to_save.parts or ".." in rel_to_save.parts:
            raise SecurityBoundaryError(
                "SANDBOX_VIOLATION",
                "下载引擎报告的文件相对路径非法",
                int(HTTPStatus.FORBIDDEN),
            )

        walk_cur = save_root
        for part in rel_to_save.parts[:-1]:
            walk_cur = walk_cur / part
            try:
                dir_st = os.lstat(walk_cur)
            except FileNotFoundError as exc:
                raise SecurityBoundaryError(
                    "PAYLOAD_NOT_ON_DISK",
                    "下载子目录尚未落盘",
                    int(HTTPStatus.CONFLICT),
                ) from exc
            if stat.S_ISLNK(dir_st.st_mode) or not stat.S_ISDIR(dir_st.st_mode):
                raise SecurityBoundaryError(
                    "NON_REGULAR_PAYLOAD",
                    "下载子目录包含符号链接或非常规目录节点",
                    int(HTTPStatus.CONFLICT),
                )

        leaf_target = walk_cur / rel_to_save.parts[-1]
        try:
            lst = os.lstat(leaf_target)
        except FileNotFoundError as exc:
            raise SecurityBoundaryError(
                "PAYLOAD_NOT_ON_DISK",
                "目标文件尚未落盘，拒绝标记为已完成",
                int(HTTPStatus.CONFLICT),
            ) from exc
        if stat.S_ISLNK(lst.st_mode):
            raise SecurityBoundaryError(
                "PAYLOAD_NOT_ON_DISK",
                "目标文件存在非法符号链接，拒绝标记为已完成",
                int(HTTPStatus.CONFLICT),
            )
        if not stat.S_ISREG(lst.st_mode):
            raise SecurityBoundaryError(
                "NON_REGULAR_PAYLOAD",
                "下载落盘目标不是常规文件",
                int(HTTPStatus.CONFLICT),
            )
        if lst.st_size != expected_file_sz:
            raise SecurityBoundaryError(
                "PAYLOAD_SIZE_MISMATCH",
                f"落盘文件大小 ({lst.st_size} B) 与引擎清单预期 ({expected_file_sz} B) 不一致",
                int(HTTPStatus.CONFLICT),
            )
        rel_name = rel_to_save.as_posix()
        if rel_name in verified_set:
            raise SecurityBoundaryError("ENGINE_MANIFEST_INVALID", "引擎文件清单包含重复路径", int(HTTPStatus.CONFLICT))
        verified_set.add(rel_name)
        total_verified_bytes += lst.st_size
        verified_rel_paths.append(rel_name)

    if total_verified_bytes <= 0:
        raise SecurityBoundaryError(
            "ENGINE_MANIFEST_INVALID",
            "下载引擎返回的文件清单总大小无效 (<= 0 B)",
            int(HTTPStatus.CONFLICT),
        )
    return total_verified_bytes, verified_rel_paths



def _default_sys_cmd_runner(argv: list[str], timeout: float = 30.0) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            argv,
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        return int(proc.returncode), proc.stdout or "", proc.stderr or ""
    except FileNotFoundError as exc:
        return 127, "", str(exc)
    except subprocess.TimeoutExpired:
        return 124, "", f"命令执行超时（>{int(timeout)}s）"
    except OSError as exc:
        return 126, "", str(exc)


def validate_engine_image_ref(raw_ref: str) -> str:
    cleaned = str(raw_ref or "").strip()
    if (
        not cleaned
        or cleaned.startswith("-")
        or ".." in cleaned
        or any(ord(c) <= 32 or ord(c) == 127 for c in cleaned)
        or not ENGINE_IMAGE_REF_RE.fullmatch(cleaned)
    ):
        raise SecurityBoundaryError(
            "INVALID_IMAGE_REF",
            "容器镜像名称格式非法（仅允许字母、数字及 . _ / : @ -，且不能以 - 开头）",
            int(HTTPStatus.BAD_REQUEST),
        )
    return cleaned


def validate_rfc1918_bridge_cidr(raw_cidr: str) -> str:
    cleaned = str(raw_cidr or "").strip()
    try:
        net = ipaddress.IPv4Network(cleaned, strict=False)
    except ValueError as exc:
        raise SecurityBoundaryError(
            "INVALID_BRIDGE_CIDR",
            f"docker0 网段格式非法: {cleaned!r}",
            int(HTTPStatus.BAD_REQUEST),
        ) from exc
    if not (8 <= net.prefixlen <= 30) or not any(net.subnet_of(priv) for priv in _RFC1918_IPV4_NETS):
        raise SecurityBoundaryError(
            "INVALID_BRIDGE_CIDR",
            f"docker0 网段 {net} 不在合法 RFC1918 私有地址范围内，已拒绝写入 NAT 规则",
            int(HTTPStatus.BAD_REQUEST),
        )
    return str(net)


def _atomic_write_json_0600_fsync(path: Path, payload: dict[str, Any]) -> None:
    if path.is_symlink():
        raise SecurityBoundaryError("SYMLINK_FORBIDDEN", f"目标状态文件为符号链接: {path}")
    parent = path.parent
    if parent.is_symlink():
        raise SecurityBoundaryError("SYMLINK_FORBIDDEN", f"目标状态目录为符号链接: {parent}")
    parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    tmp_path = parent / f".{path.name}.{secrets.token_hex(6)}.tmp"
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(tmp_path, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as fp:
            fp.write(raw)
            fp.flush()
            os.fsync(fp.fileno())
        os.replace(tmp_path, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _parse_masquerade_rule_active(iptables_s_out: str, cidr: str) -> bool:
    for line in (iptables_s_out or "").splitlines():
        parts = line.strip().split()
        if not parts or parts[0] != "-A" or len(parts) < 2 or parts[1] != "POSTROUTING":
            continue
        has_cidr = False
        has_not_docker0 = False
        has_masq = False
        for idx, tok in enumerate(parts):
            if tok == "-s" and idx + 1 < len(parts):
                try:
                    if str(ipaddress.IPv4Network(parts[idx + 1], strict=False)) == cidr:
                        has_cidr = True
                except ValueError:
                    pass
            if tok == "!" and idx + 2 < len(parts) and parts[idx + 1] == "-o" and parts[idx + 2] == "docker0":
                has_not_docker0 = True
            if tok == "-j" and idx + 1 < len(parts) and parts[idx + 1] == "MASQUERADE":
                has_masq = True
        if has_cidr and has_not_docker0 and has_masq:
            return True
    return False


def _parse_forward_policy(iptables_forward_out: str) -> str:
    for line in (iptables_forward_out or "").splitlines():
        parts = line.strip().split()
        if len(parts) >= 3 and parts[0] == "-P" and parts[1] == "FORWARD":
            return parts[2]
    return "unknown"


class DownloadBackend:
    """Zero-trust download task & speed limit backend for `qbittorrent` or `motrix`."""

    def __init__(
        self,
        *,
        provider_id: str,
        state_dir: Path,
        pool_mount: Path,
        owner_id: str = "u10001",
        driver: DownloadEngineDriver | None = None,
        wall_clock: Callable[[], float] = time.time,
        require_pool_ready: bool = True,
        require_pool_mount: bool = False,
        mount_checker: Callable[[Path], bool] = os.path.ismount,
        start_reconciler: bool = False,
        reconcile_poll_sec: float = 2.0,
        docker_bin: str = "/data/docker/docker",
        iptables_bin: str = "/usr/sbin/iptables",
        ip_bin: str = "/usr/sbin/ip",
        engine_config_dir: Path | None = None,
        data_partition_probe_path: Path | None = None,
        nat_state_file: Path | None = None,
        docker_daemon_json: Path = DEFAULT_DOCKER_DAEMON_JSON,
        ip_forward_file: Path = DEFAULT_IP_FORWARD_PROC,
        cmd_runner: Callable[[list[str], float], tuple[int, str, str]] = _default_sys_cmd_runner,
        disk_usage_fn: Callable[[Path], Any] = shutil.disk_usage,
        http_long_op_wait_sec: float = 3.0,
        notification_reporter: HubNotificationReporter | None = None,
    ) -> None:
        if provider_id not in VALID_DOWNLOAD_PROVIDERS:
            raise ValueError(f"Unsupported download provider: {provider_id!r}")
        self.provider_id = provider_id
        self.state_dir = ensure_private_dir(state_dir, mode=0o700)
        self.snapshots_dir = ensure_private_dir(self.state_dir / "snapshots", mode=0o700)
        self.verified_dir = ensure_private_dir(self.state_dir / "verified", mode=0o700)
        self.cleanup_manifests_dir = ensure_private_dir(self.state_dir / "cleanup_manifests", mode=0o700)
        self.state_file = self.state_dir / f"{provider_id}-state.json"
        self.managed_engine_meta_file = self.state_dir / "managed-engine.json"
        self.engine_config_dir = (
            engine_config_dir if engine_config_dir is not None else (self.state_dir / "engine-config")
        )
        self.data_partition_probe_path = (
            data_partition_probe_path if data_partition_probe_path is not None else self.state_dir
        )
        self.nat_state_file = (
            nat_state_file
            if nat_state_file is not None
            else (self.state_dir / "xiaomi-docker-bridge-nat.json")
        )
        self.docker_bin = docker_bin
        self.iptables_bin = iptables_bin
        self.ip_bin = ip_bin
        self.docker_daemon_json = docker_daemon_json
        self.ip_forward_file = ip_forward_file
        self.cmd_runner = cmd_runner
        self.disk_usage_fn = disk_usage_fn
        self.http_long_op_wait_sec = max(0.0, float(http_long_op_wait_sec))
        self._engine_mutation_lock = threading.Lock()
        self._engine_ops_lock = threading.Lock()
        self.wall_clock = wall_clock
        self.operations_state_file = self.state_dir / "operations-state.json"
        self._engine_operations: dict[str, dict[str, Any]] = {}
        self._engine_op_order: list[str] = []
        self._engine_op_events: dict[str, threading.Event] = {}
        self._engine_op_threads: set[threading.Thread] = set()
        self._owns_notifier = notification_reporter is None
        owner_label = "qBittorrent" if provider_id == "qbittorrent" else "Motrix"
        self._notifier = notification_reporter or HubNotificationReporter(provider_id, owner_label)
        interrupted_ids: list[str] = []
        reconciled_ops = reconcile_interrupted_operations(
            self.operations_state_file,
            wall_clock=self.wall_clock,
            max_records=MAX_RETAINED_ENGINE_OPERATIONS,
            interrupted_ids=interrupted_ids,
        )
        interrupted_id_set = set(interrupted_ids)
        for item in reconciled_ops:
            oid = item["operationId"]
            self._engine_operations[oid] = {
                **item,
                "status": item["operationStatus"],
                "createdAtMs": item["startedAtMs"],
                "errorMessage": item.get("error") or "",
            }
            self._engine_op_order.append(oid)
            if oid in interrupted_id_set:
                self._report_engine_op_notification(item)
        self.sandbox = DataPoolSandbox(
            pool_mount=pool_mount,
            owner_id=owner_id,
            require_ready=require_pool_ready,
            require_mount=require_pool_mount,
            mount_checker=mount_checker,
        )
        self.driver: DownloadEngineDriver = driver or build_default_download_driver(
            provider_id, state_dir=self.state_dir, engine_config_dir=self.engine_config_dir,
            host_data_root=self.sandbox.data_root,
        )
        self._lock = threading.RLock()
        self._mutation_gen = 0
        self._task_mutation_gen: dict[str, int] = {}
        self._reconcile_seq = 0
        self._task_reconcile_seq: dict[str, int] = {}
        self._last_list_reconcile_seq = 0
        self._engine_list_rev = 0
        self._last_list_rev = 0
        self._recent_deleted_engine_ids: dict[str, int] = {}
        self._last_prefetched_tasks: list[dict[str, Any]] | None = None
        self._stop_event = threading.Event()
        self._wake_reconciler = threading.Event()
        self._reconcile_poll_sec = max(0.02, float(reconcile_poll_sec))
        self._needs_persist_flush = False
        self._applied_speed_mode: str | None = None
        self._applied_speed_limits: tuple[int, int] | None = None
        self._speed_schedule_apply_error: str | None = None
        self._state = self._load_state()
        dirty_init = bool(self._state.pop("_promotedPendingSubmissions", False))
        if self._state.pop("_migratedLegacyState", False):
            dirty_init = True
        init_prev_state = copy.deepcopy(self._state)
        init_cleanup_ids: set[str] = set()
        if self._state.get("cancelledPending"):
            if self._resolve_active_pending_tasks_locked(cleanup_ids=init_cleanup_ids):
                dirty_init = True
            if self._reconcile_cancelled_pending_locked(cleanup_ids=init_cleanup_ids):
                dirty_init = True
        if self._state.get("pendingFileCleanup"):
            if self._reconcile_pending_file_cleanup_locked(cleanup_ids=init_cleanup_ids):
                dirty_init = True
        if dirty_init:
            try:
                self._persist_locked()
            except Exception:
                self._state = init_prev_state
            else:
                self._purge_task_artifacts_locked(init_cleanup_ids)
        if bool((self._state.get("speedSchedule") or {}).get("enabled")):
            try:
                self._apply_active_speed_schedule_locked(force=True)
            except Exception:
                _dl_log(self.provider_id, logging.WARNING, "speed_schedule_startup_apply_failed")
        self._reconciler_thread: threading.Thread | None = None
        if start_reconciler:
            if (
                self._state.get("cancelledPending")
                or self._state.get("pendingFileCleanup")
                or bool((self._state.get("speedSchedule") or {}).get("enabled"))
            ):
                self._wake_reconciler.set()
            self._reconciler_thread = threading.Thread(
                target=self._reconciler_loop,
                name=f"{provider_id}-pending-reaper",
                daemon=True,
            )
            self._reconciler_thread.start()

    def close(self) -> None:
        self._stop_event.set()
        self._wake_reconciler.set()
        if self._reconciler_thread is not None and self._reconciler_thread.is_alive():
            self._reconciler_thread.join(timeout=2.0)
        with self._engine_ops_lock:
            threads = list(self._engine_op_threads)
        cur = threading.current_thread()
        deadline = time.monotonic() + 2.0
        for t in threads:
            if t is cur:
                continue
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            if t.is_alive():
                t.join(timeout=rem)
        if self._owns_notifier:
            self._notifier.close(timeout=1.5)

    def _report_engine_op_notification(self, op_view: dict[str, Any] | None) -> None:
        if not op_view:
            return
        self._notifier.report_operation(
            op_view,
            id_prefix=f"{self.provider_id}:op",
            test_id="download-engine-operation-card",
        )

    def _reconciler_loop(self) -> None:
        while not self._stop_event.is_set():
            self._wake_reconciler.wait()
            if self._stop_event.is_set():
                return
            has_pending = False
            with self._lock:
                prev_state = copy.deepcopy(self._state)
                cleanup_ids: set[str] = set()
                try:
                    dirty_active = self._resolve_active_pending_tasks_locked(cleanup_ids=cleanup_ids)
                    dirty_cancel = self._reconcile_cancelled_pending_locked(cleanup_ids=cleanup_ids)
                    dirty_fcl = self._reconcile_pending_file_cleanup_locked(cleanup_ids=cleanup_ids)
                    if dirty_active or dirty_cancel or dirty_fcl:
                        self._persist_locked()
                except Exception:
                    self._state = prev_state
                else:
                    self._purge_task_artifacts_locked(cleanup_ids)
                if bool((self._state.get("speedSchedule") or {}).get("enabled")):
                    try:
                        self._apply_active_speed_schedule_locked()
                    except Exception:
                        _dl_log(self.provider_id, logging.WARNING, "speed_schedule_reconcile_failed")
                has_pending = bool(
                    self._state.get("cancelledPending")
                    or self._state.get("pendingFileCleanup")
                    or (self._state.get("speedSchedule") or {}).get("enabled")
                )
                if not has_pending:
                    self._wake_reconciler.clear()
            if has_pending:
                self._stop_event.wait(self._reconcile_poll_sec)

    def _task_snapshot_file(self, task_id: str) -> Path:
        if not SAFE_TASK_ID_RE.fullmatch(task_id):
            raise SecurityBoundaryError("INVALID_TASK_ID", "下载任务标识格式非法", int(HTTPStatus.BAD_REQUEST))
        return self.snapshots_dir / f"{task_id}.json"

    def _save_task_snapshot_locked(
        self,
        task_id: str,
        preexisting_entries: dict[str, list[int]],
        snapshot_complete: bool,
    ) -> None:
        snap_doc = {"complete": bool(snapshot_complete), "entries": preexisting_entries}
        encoded = (json.dumps(snap_doc, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        if len(encoded) > MAX_TASK_SNAPSHOT_BYTES:
            snap_doc = {"complete": False, "entries": {}}
            encoded = (json.dumps(snap_doc, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        atomic_write_private_bytes(self._task_snapshot_file(task_id), encoded, mode=0o600)

    def _load_task_snapshot_locked(self, task: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        task_id = str(task.get("id") or "")
        if SAFE_TASK_ID_RE.fullmatch(task_id):
            snap_path = self._task_snapshot_file(task_id)
            if _path_present(snap_path):
                try:
                    loaded = read_private_json(snap_path, default=None, max_bytes=MAX_TASK_SNAPSHOT_BYTES)
                    if isinstance(loaded, dict) and isinstance(loaded.get("entries"), dict):
                        return loaded["entries"], bool(loaded.get("complete", False))
                except SecurityBoundaryError:
                    return {}, False
        return {}, False

    def _unlink_unused_artifact(self, path: Path) -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            # No task refers to this artifact; startup will retry collection.
            _dl_log(self.provider_id, logging.WARNING, "task_artifact_cleanup_deferred",
                    artifact=path.parent.name, errno=exc.errno)

    def _delete_task_artifacts_locked(self, task_id: str) -> None:
        if SAFE_TASK_ID_RE.fullmatch(task_id):
            for path in (self._task_snapshot_file(task_id), self._task_verified_file(task_id),
                         self._task_cleanup_manifest_file(task_id)):
                self._unlink_unused_artifact(path)

    def _purge_task_artifacts_locked(self, task_ids: set[str]) -> None:
        if not task_ids:
            return
        retained_ids = (
            {str(t.get("id") or "") for t in (self._state.get("tasks") or [])}
            | {str(f.get("id") or "") for f in (self._state.get("pendingFileCleanup") or [])}
            | {
                str(c.get("id") or "")
                for c in (self._state.get("cancelledPending") or [])
                if c.get("deleteWithFiles")
            }
        )
        for tid in task_ids:
            if tid and tid not in retained_ids:
                self._delete_task_artifacts_locked(tid)

    def _task_verified_file(self, task_id: str) -> Path:
        if not SAFE_TASK_ID_RE.fullmatch(task_id):
            raise SecurityBoundaryError("INVALID_TASK_ID", "下载任务标识格式非法", int(HTTPStatus.BAD_REQUEST))
        return self.verified_dir / f"{task_id}.json"

    def _save_task_verified_stats_locked(
        self,
        task_id: str,
        verified_file_stats: dict[str, list[int]],
        excluded: list[str],
    ) -> bool:
        doc = {"stats": verified_file_stats}
        encoded = (json.dumps(doc, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        if len(encoded) > MAX_VERIFIED_MANIFEST_BYTES:
            raise SecurityBoundaryError(
                "STATE_CAPACITY_EXCEEDED",
                "单任务完成校验清单超出有界存储上限",
                int(HTTPStatus.CONFLICT),
            )
        # Optional protection evidence must never evict verified stats or block completion.
        exclusions_fit = True
        if excluded:
            extended = (json.dumps({**doc, "unselectedPaths": excluded}, ensure_ascii=False,
                                   separators=(",", ":")) + "\n").encode("utf-8")
            exclusions_fit = len(extended) <= MAX_VERIFIED_MANIFEST_BYTES
            if exclusions_fit:
                encoded = extended
        atomic_write_private_bytes(self._task_verified_file(task_id), encoded, mode=0o600)
        return exclusions_fit

    def _load_task_verified_manifest_locked(self, task: dict[str, Any]) -> tuple[dict[str, list[int]], list[str]]:
        task_id = str(task.get("id") or "")
        if SAFE_TASK_ID_RE.fullmatch(task_id):
            v_path = self._task_verified_file(task_id)
            if _path_present(v_path):
                try:
                    loaded = read_private_json(v_path, default=None, max_bytes=MAX_VERIFIED_MANIFEST_BYTES)
                    if isinstance(loaded, dict) and isinstance(loaded.get("stats"), dict):
                        return loaded["stats"], loaded.get("unselectedPaths") or []
                except SecurityBoundaryError:
                    return {}, []
        inline_stats = task.get("verifiedFileStats")
        return (inline_stats if isinstance(inline_stats, dict) else {}), []

    def _delete_task_verified_stats_locked(self, task_id: str) -> None:
        if SAFE_TASK_ID_RE.fullmatch(task_id):
            self._task_verified_file(task_id).unlink(missing_ok=True)

    @staticmethod
    def _merge_cleanup_manifests(base: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(base, dict) or not base:
            merged_out = dict(incoming) if isinstance(incoming, dict) else {}
        elif not isinstance(incoming, dict) or not incoming:
            merged_out = dict(base)
        else:
            merged_files: dict[str, dict[str, Any]] = {}
            order_keys: list[str] = []
            for src_manifest in (base, incoming):
                for f_ent in src_manifest.get("files") or []:
                    if not isinstance(f_ent, dict):
                        continue
                    fk = str(f_ent.get("path") if f_ent.get("path") is not None else (f_ent.get("relPath") or ""))
                    if not fk:
                        continue
                    prev_ent = merged_files.get(fk)
                    if prev_ent is None:
                        merged_files[fk] = dict(f_ent)
                        order_keys.append(fk)
                    else:
                        comb = {**prev_ent, **f_ent}
                        comb["cleanupIncomplete"] = (_cleanup_incomplete(prev_ent) and _cleanup_incomplete(f_ent))
                        comb["size"] = max(_safe_int(prev_ent.get("size"), 0), _safe_int(f_ent.get("size"), 0))
                        comb["completedBytes"] = max(
                            _safe_int(prev_ent.get("completedBytes"), 0),
                            _safe_int(f_ent.get("completedBytes"), 0),
                        )
                        comb["progress"] = max(
                            _safe_finite_float(prev_ent.get("progress"), 0.0, lo=0.0, hi=1.0),
                            _safe_finite_float(f_ent.get("progress"), 0.0, lo=0.0, hi=1.0),
                        )
                        merged_files[fk] = comb
            merged_out = {
                **base,
                **incoming,
                "engineCompleted": bool(base.get("engineCompleted")) or bool(incoming.get("engineCompleted")),
                "downloadedBytes": max(
                    _safe_int(base.get("downloadedBytes"), 0),
                    _safe_int(incoming.get("downloadedBytes"), 0),
                ),
                "progress": max(
                    _safe_finite_float(base.get("progress"), 0.0, lo=0.0, hi=1.0),
                    _safe_finite_float(incoming.get("progress"), 0.0, lo=0.0, hi=1.0),
                ),
                # Never adopt a replacement or a previously missing file on retry.
                "cleanupStats": ({**incoming["cleanupStats"], **base["cleanupStats"]}
                                 if isinstance(base.get("cleanupStats"), dict)
                                 and isinstance(incoming.get("cleanupStats"), dict) else None),
                "files": [merged_files[k] for k in order_keys],
            }

        disk_paths: list[str] = []
        for src in (base, incoming):
            if not isinstance(src, dict):
                continue
            candidates: list[Any] = []
            if isinstance(src.get("diskPaths"), list):
                candidates.extend(src["diskPaths"])
            if src.get("diskPath"):
                candidates.append(src["diskPath"])
            for dp in candidates:
                if isinstance(dp, str) and dp.strip() and dp not in disk_paths:
                    disk_paths.append(dp)
        if disk_paths:
            merged_out["diskPaths"] = disk_paths
            merged_out["diskPath"] = disk_paths[0]
        info_hash = ""
        for src in (incoming, base):
            if isinstance(src, dict) and isinstance(src.get("infoHash"), str) and src["infoHash"].strip():
                info_hash = src["infoHash"].strip().lower()
                break
        if info_hash:
            merged_out["infoHash"] = info_hash
        return merged_out

    @staticmethod
    def _narrow_cancel_scope(first: dict[str, Any], stopped: dict[str, Any]) -> dict[str, Any]:
        """Repeated reads of one GID can revoke cleanup rights, never grant more."""
        if stopped.get("engineMissing"):
            # A lost delete response is recoverable only from a *stopped* snapshot.
            return first if first.get("stopConfirmed") is True else {"files": [], "cleanupStats": {}}
        latest = {}
        for row in _cleanup_manifest_rows(stopped):
            if not isinstance(row, dict):
                continue
            path = str(row.get("path") or row.get("relPath") or "")
            if path not in latest or _cleanup_incomplete(row) is not True:
                latest[path] = row
        files = []
        first_paths = set()
        for row in first.get("files") or []:
            if not isinstance(row, dict):
                continue
            path = str(row.get("path") or row.get("relPath") or "")
            first_paths.add(path)
            current = latest.get(path)
            if _cleanup_incomplete(row) is True:
                row = current if current is not None else {**row, "cleanupIncomplete": False}
            files.append(row)
        # A newly selected payload may have the name (and fingerprint) of an inferred sidecar.
        files.extend({**row, "cleanupIncomplete": False}
                     for path, row in latest.items() if path not in first_paths)
        return {**first, "files": files, "stopConfirmed": True,
                "engineCompleted": bool(first.get("engineCompleted") or stopped.get("engineCompleted"))}

    def _task_cleanup_manifest_file(self, task_id: str) -> Path:
        if not SAFE_TASK_ID_RE.fullmatch(task_id):
            raise SecurityBoundaryError("INVALID_TASK_ID", "下载任务标识格式非法", int(HTTPStatus.BAD_REQUEST))
        return self.cleanup_manifests_dir / f"{task_id}.json"

    def _save_task_cleanup_manifest_locked(
        self,
        task_id: str,
        manifest: dict[str, Any],
    ) -> dict[str, Any]:
        if not SAFE_TASK_ID_RE.fullmatch(task_id) or not isinstance(manifest, dict) or not manifest:
            return {}
        files = list(manifest.get("files") or [])
        base_doc: dict[str, Any] = {
            "engineCompleted": bool(manifest.get("engineCompleted")),
            "downloadedBytes": max(0, _safe_int(manifest.get("downloadedBytes"), 0)),
            "progress": _safe_finite_float(manifest.get("progress"), 0.0, lo=0.0, hi=1.0),
            "files": files,
            "cleanupStats": manifest.get("cleanupStats"),
        }
        if manifest.get("stopConfirmed") is True:
            base_doc["stopConfirmed"] = True
        raw_dp = manifest.get("diskPath")
        if isinstance(raw_dp, str) and raw_dp.strip():
            base_doc["diskPath"] = raw_dp
        raw_dps = manifest.get("diskPaths")
        if isinstance(raw_dps, list):
            clean_dps = [p for p in raw_dps if isinstance(p, str) and p.strip()]
            if clean_dps:
                base_doc["diskPaths"] = list(dict.fromkeys(clean_dps))
        raw_ih = manifest.get("infoHash")
        if isinstance(raw_ih, str) and raw_ih.strip():
            base_doc["infoHash"] = raw_ih.strip().lower()
        encoded = (json.dumps(base_doc, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        if len(encoded) > MAX_CLEANUP_MANIFEST_BYTES:
            # Never keep an unbounded map (or relearn the identities that did not fit).
            base_doc["cleanupStats"] = None
            lo, hi = 0, len(files)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                cand_doc = {**base_doc, "files": files[:mid]}
                cand_enc = (
                    json.dumps(cand_doc, ensure_ascii=False, separators=(",", ":")) + "\n"
                ).encode("utf-8")
                if len(cand_enc) <= MAX_CLEANUP_MANIFEST_BYTES:
                    lo = mid
                else:
                    hi = mid - 1
            base_doc["files"] = files[:lo]
            encoded = (json.dumps(base_doc, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        atomic_write_private_bytes(self._task_cleanup_manifest_file(task_id), encoded, mode=0o600)
        return base_doc  # Only the scope that actually fit on disk can survive a retry.

    def _load_task_cleanup_manifest_locked(self, entry: dict[str, Any]) -> dict[str, Any]:
        task_id = str(entry.get("id") or "")
        if SAFE_TASK_ID_RE.fullmatch(task_id):
            cm_path = self._task_cleanup_manifest_file(task_id)
            if _path_present(cm_path):
                try:
                    loaded = read_private_json(cm_path, default=None, max_bytes=MAX_CLEANUP_MANIFEST_BYTES)
                    if isinstance(loaded, dict):
                        return loaded
                except SecurityBoundaryError:
                    inline_manifest = entry.get("preDeleteManifest")
                    return dict(inline_manifest) if isinstance(inline_manifest, dict) else {}
        inline_manifest = entry.get("preDeleteManifest")
        return dict(inline_manifest) if isinstance(inline_manifest, dict) else {}

    def _delete_task_cleanup_manifest_locked(self, task_id: str) -> None:
        if SAFE_TASK_ID_RE.fullmatch(task_id):
            self._task_cleanup_manifest_file(task_id).unlink(missing_ok=True)

    def _load_state(self) -> dict[str, Any]:
        default_dl = 80 if self.provider_id == "qbittorrent" else 120
        default_ul = 20 if self.provider_id == "qbittorrent" else 30
        loaded = read_private_json(self.state_file, default=None, max_bytes=MAX_DOWNLOAD_STATE_BYTES)
        if isinstance(loaded, dict):
            tasks = [t for t in list(loaded.get("tasks") or []) if isinstance(t, dict)]
            active_task_ids = {str(t.get("id") or "") for t in tasks}
            cancelled_pending = [
                dict(c)
                for c in list(loaded.get("cancelledPending") or [])
                if isinstance(c, dict) and str(c.get("pendingGid") or "").startswith(PENDING_TAG_PREFIX)
            ]
            seen_cancel_gids = {str(c.get("pendingGid") or "") for c in cancelled_pending}
            promoted_sub = False
            for sub in list(loaded.get("pendingSubmissions") or []):
                if not isinstance(sub, dict):
                    continue
                sub_gid = str(sub.get("pendingGid") or "")
                sub_id = str(sub.get("id") or "")
                if (
                    sub_gid.startswith(PENDING_TAG_PREFIX)
                    and sub_id not in active_task_ids
                    and sub_gid not in seen_cancel_gids
                ):
                    cancelled_pending.append(
                        {
                            "id": sub_id,
                            "pendingGid": sub_gid,
                            "savePath": str(sub.get("savePath") or ""),
                            "deleteWithFiles": False,
                            "cancelledAt": _safe_int(sub.get("cancelledAt"), 0),
                        }
                    )
                    seen_cancel_gids.add(sub_gid)
                    promoted_sub = True
            pending_file_cleanup = [
                dict(f)
                for f in list(loaded.get("pendingFileCleanup") or [])
                if isinstance(f, dict) and str(f.get("id") or "")
            ]
            migrated_legacy = False
            for entry in [*cancelled_pending, *pending_file_cleanup]:
                if "preDeleteManifest" in entry:
                    inline_manifest = entry.pop("preDeleteManifest", None)
                    eid = str(entry.get("id") or "")
                    if (
                        isinstance(inline_manifest, dict)
                        and inline_manifest
                        and SAFE_TASK_ID_RE.fullmatch(eid)
                    ):
                        cm_path = self._task_cleanup_manifest_file(eid)
                        if not _path_present(cm_path):
                            self._save_task_cleanup_manifest_locked(eid, inline_manifest)
                            migrated_legacy = True
                        elif cm_path.is_symlink():
                            entry["preDeleteManifest"] = inline_manifest
                        else:
                            migrated_legacy = True
                    else:
                        migrated_legacy = True
            retained_cleanup_ids = (
                {str(c.get("id") or "") for c in cancelled_pending if c.get("deleteWithFiles")}
                | {str(f.get("id") or "") for f in pending_file_cleanup}
            )
            retained_snap_ids = {str(t.get("id") or "") for t in tasks} | retained_cleanup_ids
            for snap_file in self.snapshots_dir.glob("*.json"):
                if snap_file.stem not in retained_snap_ids and (
                    snap_file.is_symlink() or snap_file.is_file()
                ):
                    self._unlink_unused_artifact(snap_file)
            for ver_file in self.verified_dir.glob("*.json"):
                if ver_file.stem not in retained_snap_ids and (
                    ver_file.is_symlink() or ver_file.is_file()
                ):
                    self._unlink_unused_artifact(ver_file)
            for cm_file in self.cleanup_manifests_dir.glob("*.json"):
                if cm_file.stem not in retained_cleanup_ids and (
                    cm_file.is_symlink() or cm_file.is_file()
                ):
                    self._unlink_unused_artifact(cm_file)
            return {
                "downloadLimitMib": max(5, min(500, _safe_int(loaded.get("downloadLimitMib"), default_dl))),
                "uploadLimitMib": max(1, min(200, _safe_int(loaded.get("uploadLimitMib"), default_ul))),
                "speedSchedule": _normalize_speed_schedule(loaded.get("speedSchedule"), default_dl, default_ul),
                "tasks": tasks,
                "cancelledPending": cancelled_pending,
                "pendingFileCleanup": pending_file_cleanup,
                "_promotedPendingSubmissions": promoted_sub,
                "_migratedLegacyState": migrated_legacy,
            }
        return {
            "downloadLimitMib": default_dl,
            "uploadLimitMib": default_ul,
            "speedSchedule": _default_speed_schedule(default_dl, default_ul),
            "tasks": [],
            "cancelledPending": [],
            "pendingFileCleanup": [],
        }

    def _persist_locked(self) -> None:
        encoded = (json.dumps(self._state, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        if len(encoded) > MAX_DOWNLOAD_STATE_BYTES:
            raise SecurityBoundaryError(
                "STATE_CAPACITY_EXCEEDED",
                "下载任务状态超出单文件安全存储上限，请先清理历史任务",
                int(HTTPStatus.CONFLICT),
            )
        atomic_write_private_bytes(self.state_file, encoded, mode=0o600)
        self._needs_persist_flush = False

    @staticmethod
    def _public_task_view(task: dict[str, Any]) -> dict[str, Any]:
        dl_bytes = max(0, _safe_int(task.get("downloadedBytes"), 0))
        total_bytes = max(
            0,
            _safe_int(task.get("totalBytes"), _safe_int(task.get("expectedBytes"), 0)),
        )
        size_text = str(task.get("sizeText") or "--")
        raw_dl_text = task.get("downloadedSizeText")
        if isinstance(raw_dl_text, str) and raw_dl_text.strip():
            dl_text = raw_dl_text.strip()
        elif dl_bytes > 0:
            dl_text = _format_bytes_compact(dl_bytes)
        elif bool(task.get("serverConfirmedCompleted")) and size_text not in ("", "--", "待解析"):
            dl_text = size_text
        else:
            dl_text = "0 B"
        return {
            "id": task["id"],
            "name": task["name"],
            "sourceUri": str(task.get("sourceUri") or ""),
            "sizeText": size_text,
            "downloadedBytes": dl_bytes,
            "totalBytes": total_bytes,
            "downloadedSizeText": dl_text,
            "downloadSpeedText": task.get("downloadSpeedText", "0 B/s"),
            "uploadSpeedText": task.get("uploadSpeedText", "0 B/s"),
            "etaText": task.get("etaText", "等待连接节点"),
            "errorMessage": task.get("etaText", "") if task.get("status") == "error" else "",
            "percent": int(task.get("percent", 0)),
            "serverConfirmedCompleted": bool(task.get("serverConfirmedCompleted", False)),
            "status": task.get("status", "queued"),
            "category": task.get("category", "downloading"),
            "engineStatus": str(task.get("engineStatus") or ""),
            "savePath": task["savePath"],
            "peersText": task.get("peersText", "等待节点响应"),
        }

    def _verify_and_finalize_task_locked(self, task: dict[str, Any], engine_state: dict[str, Any]) -> None:
        _, host_save_dir = self.sandbox.normalize_logical_and_host_path(task["savePath"])
        if not isinstance(engine_state, dict) or not bool(engine_state.get("engineCompleted")):
            raise SecurityBoundaryError(
                "ENGINE_NOT_COMPLETED",
                "下载引擎尚未完成全部数据分片接收，拒绝标记为已完成",
                int(HTTPStatus.CONFLICT),
            )
        engine_total = _safe_int(engine_state.get("totalBytes"), 0)
        if engine_total <= 0:
            raise SecurityBoundaryError(
                "ENGINE_MANIFEST_INVALID",
                "下载引擎未报告有效的已完成总字节数",
                int(HTTPStatus.CONFLICT),
            )
        verified_total, verified_rel_paths = _verify_engine_manifest_on_disk(
            host_save_dir,
            list(engine_state.get("files") or []),
        )
        if verified_total != engine_total:
            raise SecurityBoundaryError(
                "PAYLOAD_SIZE_MISMATCH",
                f"落盘清单总大小 ({verified_total} B) 与引擎报告总大小 ({engine_total} B) 不一致",
                int(HTTPStatus.CONFLICT),
            )
        expected_sz = int(task.get("expectedBytes") or 0)
        if expected_sz > 0 and verified_total != expected_sz:
            raise SecurityBoundaryError(
                "PAYLOAD_SIZE_MISMATCH",
                f"落盘文件大小 ({verified_total} B) 与预期 ({expected_sz} B) 不一致",
                int(HTTPStatus.CONFLICT),
            )

        save_root = host_save_dir.resolve()
        created_at_ns = int(task.get("createdAtNs") or 0)
        preexisting_entries, snapshot_complete = self._load_task_snapshot_locked(task)
        preexisting = task.get("preexistingTarget")
        verified_file_stats: dict[str, list[int]] = {}
        for rel_verified in verified_rel_paths:
            try:
                lst_item = os.lstat(save_root / Path(rel_verified))
            except OSError as exc:
                raise SecurityBoundaryError(
                    "PAYLOAD_NOT_ON_DISK",
                    "目标文件状态校验失败或已从磁盘移除，拒绝标记为已完成",
                    int(HTTPStatus.CONFLICT),
                ) from exc
            if stat.S_ISLNK(lst_item.st_mode) or not stat.S_ISREG(lst_item.st_mode):
                raise SecurityBoundaryError(
                    "NON_REGULAR_PAYLOAD",
                    "下载落盘目标不是常规文件，拒绝标记为已完成",
                    int(HTTPStatus.CONFLICT),
                )
            if _is_unmodified_preexisting_entry(
                rel_verified,
                lst_item,
                preexisting_entries=preexisting_entries,
                snapshot_complete=snapshot_complete,
                legacy_preexisting_target=preexisting if isinstance(preexisting, dict) else None,
                task_name=str(task.get("name") or ""),
                created_at_ns=created_at_ns,
            ):
                raise SecurityBoundaryError(
                    "PREEXISTING_FILE_UNMODIFIED",
                    "目标路径存在创建任务前的同名旧文件且未被引擎更新，拒绝误判为已完成",
                    int(HTTPStatus.CONFLICT),
                )
            verified_file_stats[rel_verified] = [
                int(lst_item.st_size),
                int(lst_item.st_mtime_ns),
                int(lst_item.st_ino),
            ]

        excluded = []
        for path in engine_state.get("unselectedPaths") or []:
            full = save_root / path
            if full.is_relative_to(save_root) and ".." not in full.parts:
                excluded.append(full.relative_to(save_root).as_posix())
        if not self._save_task_verified_stats_locked(str(task["id"]), verified_file_stats, excluded):
            task["needsLiveExclusions"] = True
        task.pop("verifiedFiles", None)
        task.pop("verifiedFileStats", None)
        task["sizeText"] = _format_bytes_compact(verified_total)
        task["expectedBytes"] = verified_total
        task["totalBytes"] = verified_total
        task["downloadedBytes"] = verified_total
        task["downloadedSizeText"] = _format_bytes_compact(verified_total)
        task["percent"] = 100
        task["serverConfirmedCompleted"] = True
        task["status"] = "completed"
        task["category"] = "completed"
        task["engineStatus"] = str(engine_state.get("status") or "").lower()
        task["downloadSpeedText"] = "0 B/s"
        task["uploadSpeedText"] = _format_speed_compact(max(0, _safe_int(engine_state.get("uploadSpeed"), 0)))
        task["etaText"] = "已完成落盘校验"
        task["peersText"] = ""

    def _resolve_active_pending_tasks_locked(self, *, cleanup_ids: set[str] | None = None) -> bool:
        resolver = getattr(self.driver, "resolve_pending_gid", None)
        if not callable(resolver):
            return False
        seen_resolved_gids: set[str] = {
            str(t.get("engineGid") or "")
            for t in self._state["tasks"]
            if str(t.get("engineGid") or "") and not str(t.get("engineGid") or "").startswith(PENDING_TAG_PREFIX)
        }
        deduped_rev: list[dict[str, Any]] = []
        dirty = False
        tasks_list = self._state["tasks"]
        for idx in range(len(tasks_list) - 1, -1, -1):
            task = tasks_list[idx]
            if task.get("serverConfirmedCompleted"):
                deduped_rev.append(task)
                continue
            gid = str(task.get("engineGid") or "")
            if gid.startswith(PENDING_TAG_PREFIX):
                try:
                    resolved_gid = str(resolver(gid) or "")
                except Exception as exc:
                    if _is_engine_unreachable_exc(exc):
                        deduped_rev.extend(tasks_list[idx::-1])
                        break
                    resolved_gid = gid
                if resolved_gid and resolved_gid != gid:
                    if resolved_gid in seen_resolved_gids:
                        tid = str(task.get("id") or "")
                        if cleanup_ids is not None:
                            if tid:
                                cleanup_ids.add(tid)
                        else:
                            self._delete_task_artifacts_locked(tid)
                        dirty = True
                        continue
                    task["engineGid"] = resolved_gid
                    seen_resolved_gids.add(resolved_gid)
                    dirty = True
            deduped_rev.append(task)
        if dirty:
            deduped_rev.reverse()
            self._state["tasks"] = deduped_rev
        return dirty

    def _enqueue_pending_file_cleanup_locked(
        self,
        task: dict[str, Any],
        pre_delete_manifest: dict[str, Any],
    ) -> None:
        cleanup_list = list(self._state.get("pendingFileCleanup") or [])
        task_id = str(task.get("id") or "")
        if not task_id or any(str(f.get("id") or "") == task_id for f in cleanup_list):
            return
        if isinstance(pre_delete_manifest, dict) and pre_delete_manifest and not task.get("serverConfirmedCompleted"):
            self._save_task_cleanup_manifest_locked(task_id, pre_delete_manifest)
        cleanup_list.append(
            {
                "id": task_id,
                "name": str(task.get("name") or ""),
                "savePath": str(task.get("savePath") or ""),
                "createdAtNs": int(task.get("createdAtNs") or 0),
                "preexistingTarget": task.get("preexistingTarget"),
                "serverConfirmedCompleted": bool(task.get("serverConfirmedCompleted")),
                "percent": int(task.get("percent") or 0),
            }
        )
        self._state["pendingFileCleanup"] = cleanup_list
        self._wake_reconciler.set()

    def _reconcile_pending_file_cleanup_locked(self, *, cleanup_ids: set[str] | None = None) -> bool:
        cleanup_list = list(self._state.get("pendingFileCleanup") or [])
        if not cleanup_list:
            return False
        remaining: list[dict[str, Any]] = []
        dirty = False
        for item in cleanup_list:
            item_id = str(item.get("id") or "")
            manifest = self._load_task_cleanup_manifest_locked(item)
            if self._cleanup_task_files_locked(item, manifest) is not None:
                if cleanup_ids is not None:
                    if item_id:
                        cleanup_ids.add(item_id)
                else:
                    self._delete_task_artifacts_locked(item_id)
                dirty = True
            else:
                remaining.append(item)
        if dirty:
            self._state["pendingFileCleanup"] = remaining
        return dirty

    def _check_cancel_capacity_locked(self, *, replacing: str = "") -> None:
        def full() -> bool:
            pending = self._state["cancelledPending"]
            return len(pending) >= MAX_CANCELLED_PENDING_ENTRIES and (
                not replacing or sum(c.get("pendingGid") != replacing for c in pending) >= MAX_CANCELLED_PENDING_ENTRIES
            )

        if not full():
            return
        prev = copy.deepcopy(self._state)
        cleared: set[str] = set()
        try:
            if self._reconcile_cancelled_pending_locked(poll_unresolved=True, cleanup_ids=cleared):
                self._persist_locked()
        except Exception:
            self._state = prev
            raise
        self._purge_task_artifacts_locked(cleared)
        if full():
            raise SecurityBoundaryError("CANCEL_QUEUE_FULL", "待确认撤销的种子任务队列已满，请稍后重试", 409)

    def _reconcile_cancelled_pending_locked(
        self,
        *,
        poll_unresolved: bool = True,
        cleanup_ids: set[str],
        removed_engine_ids: set[str] | None = None,
    ) -> bool:
        pending_list = list(self._state.get("cancelledPending") or [])
        if not pending_list:
            return False
        resolver = getattr(self.driver, "resolve_pending_gid", None)
        remaining: list[dict[str, Any]] = []
        dirty = False
        # A pool can return just as a BT successor appears. While the watch owns
        # this cancellation, a separate disk retry must not unlink a live payload.
        watches = {entry.get("id"): entry for entry in pending_list if entry.get("deleteWithFiles")
                   and str(entry.get("pendingGid") or "").startswith(MOTRIX_BTIH_WATCH_PREFIX)}
        file_retries = self._state.get("pendingFileCleanup") or []
        for retry in file_retries:
            watch = watches.get(retry.get("id"))
            if watch is not None:
                watch["watchCleanupPending"] = True
                dirty = True
        if dirty:
            self._state["pendingFileCleanup"] = [retry for retry in file_retries if retry.get("id") not in watches]
        active_gids = {str(t.get("engineGid") or "") for t in self._state["tasks"]}
        pending_hashes = self._pending_source_hashes(self._state["tasks"])
        allow_network_poll = poll_unresolved or len(pending_list) <= 4

        def retry_pause_or_keep_files(record: dict[str, Any], engine_ids: list[str]) -> None:
            nonlocal dirty
            now = int(self.wall_clock())
            # Ordinary pending tags have no expiry while waiting for their GID.
            # Start their stop-confirmation budget only after a real refusal.
            if "expiresAt" not in record:
                record["expiresAt"] = now + CANCEL_PAUSE_RETRY_SEC
                dirty = True
            if now < _safe_int(record["expiresAt"], 0):
                remaining.append(record)
            else:
                dirty = True
                cleanup_ids.add(str(record.get("id") or ""))
                # Both drivers remove the engine record with file deletion disabled.
                # Only use IDs the caller already checked against active Hub tasks.
                unconfirmed = 0
                for engine_id in engine_ids:
                    try:
                        self.driver.apply_action(engine_id, "delete")
                        if removed_engine_ids is not None:
                            removed_engine_ids.add(engine_id)
                    except Exception as exc:
                        unconfirmed += 1
                        _dl_log(self.provider_id, logging.WARNING, "cancel_engine_record_unconfirmed",
                                persist=True, task_id=record.get("id"), exc_type=type(exc).__name__)
                _dl_log(self.provider_id, logging.WARNING, "cancel_scope_expired_files_kept",
                        persist=True, task_id=record.get("id"), unconfirmed=unconfirmed)

        for idx, item in enumerate(pending_list):
            pending_gid = str(item.get("pendingGid") or "")
            item_id = str(item.get("id") or "")
            if pending_gid.startswith(MOTRIX_BTIH_WATCH_PREFIX):
                watch_btih = pending_gid[len(MOTRIX_BTIH_WATCH_PREFIX) :].strip().lower()
                active_btihs = {
                    h
                    for h in (_extract_btih_hex(str(t.get("sourceUri") or "")) for t in self._state["tasks"])
                    if h
                }
                if not watch_btih or watch_btih in active_btihs:
                    cleanup_ids.add(item_id)
                    dirty = True
                    continue
                find_related = getattr(self.driver, "find_related_task_ids", None)
                if not callable(find_related):
                    cleanup_ids.add(item_id)
                    dirty = True
                    continue
                if not allow_network_poll:
                    remaining.append(item)
                    continue
                try:
                    stray_ids = [
                        sid
                        for sid in find_related("", info_hash=watch_btih, exclude_task_ids=active_gids)
                        if sid and sid not in active_gids
                    ]
                except Exception as exc:
                    remaining.append(item)
                    if _is_engine_unreachable_exc(exc):
                        remaining.extend(pending_list[idx + 1 :])
                        break
                    continue
                if stray_ids:
                    pre_delete_manifest = (
                        self._load_task_cleanup_manifest_locked(item) if item.get("deleteWithFiles") else {}
                    )
                    engine_unreachable = False
                    if item.get("deleteWithFiles") and not item.get("serverConfirmedCompleted"):
                        retry_pause = False
                        for stray_id in stray_ids:
                            try:
                                queried = self._cancel_manifest(item, stray_id)
                                pre_delete_manifest = self._merge_cleanup_manifests(pre_delete_manifest, queried)
                            except Exception as exc:
                                if isinstance(exc, SecurityBoundaryError) and exc.code == "DELETE_SCOPE_CHANGED":
                                    retry_pause = True
                                    break
                                if _is_engine_unreachable_exc(exc):
                                    remaining.append(item)
                                    remaining.extend(pending_list[idx + 1 :])
                                    engine_unreachable = True
                                    break
                        if retry_pause:
                            retry_pause_or_keep_files(item, stray_ids)
                            continue
                        if engine_unreachable:
                            break
                    if pre_delete_manifest and item.get("deleteWithFiles"):
                        self._save_task_cleanup_manifest_locked(item_id, pre_delete_manifest)
                    removed_any = False
                    remove_failed = False
                    for stray_id in stray_ids:
                        try:
                            self.driver.apply_action(stray_id, "delete")
                            removed_any = True
                            if removed_engine_ids is not None:
                                removed_engine_ids.add(stray_id)
                            _dl_log(
                                self.provider_id,
                                logging.INFO,
                                "orphan_engine_task_removed",
                                task_id=item_id,
                                engine_gid=stray_id,
                                info_hash=watch_btih,
                            )
                        except Exception as exc:
                            remove_failed = True
                            if _is_engine_unreachable_exc(exc):
                                remaining.append(item)
                                remaining.extend(pending_list[idx + 1 :])
                                engine_unreachable = True
                                break
                    if remove_failed and item.get("deleteWithFiles"):
                        item["watchCleanupPending"] = True
                        dirty = True
                    if engine_unreachable:
                        if removed_any:
                            dirty = True
                        break
                    if remove_failed:
                        remaining.append(item)
                        continue
                    if item.get("deleteWithFiles"):
                        item.pop("watchCleanupPending", None)
                        if self._cleanup_task_files_locked(item, pre_delete_manifest) is None:
                            self._enqueue_pending_file_cleanup_locked(item, pre_delete_manifest)
                    remaining.append(item)
                    if removed_any:
                        dirty = True
                    continue
                if item.pop("watchCleanupPending", False):
                    if item.get("deleteWithFiles"):
                        manifest = self._load_task_cleanup_manifest_locked(item)
                        if self._cleanup_task_files_locked(item, manifest) is None:
                            self._enqueue_pending_file_cleanup_locked(item, manifest)
                    dirty = True
                if int(self.wall_clock()) >= _safe_int(item.get("expiresAt"), 0):
                    cleanup_ids.add(item_id)
                    dirty = True
                    continue
                remaining.append(item)
                continue

            cached_resolved = str(item.get("resolvedGid") or "")
            if cached_resolved and not cached_resolved.startswith(PENDING_TAG_PREFIX):
                resolved_gid = cached_resolved
            elif allow_network_poll and callable(resolver):
                try:
                    resolved_gid = str(resolver(pending_gid) or "")
                except Exception as exc:
                    remaining.append(item)
                    if _is_engine_unreachable_exc(exc):
                        remaining.extend(pending_list[idx + 1 :])
                        break
                    continue
            else:
                remaining.append(item)
                continue
            if not resolved_gid or resolved_gid.startswith(PENDING_TAG_PREFIX):
                remaining.append(item)
                continue
            if resolved_gid in active_gids:
                cleanup_ids.add(item_id)
                dirty = True
                continue
            if cached_resolved != resolved_gid:
                item = {**item, "resolvedGid": resolved_gid}
                dirty = True
            pre_delete_manifest = {}
            observed = None
            if item.get("deleteWithFiles"):
                try:
                    pre_delete_manifest = self._load_task_cleanup_manifest_locked(item)
                except OSError as exc:
                    _dl_log(self.provider_id, logging.WARNING, "cancel_scope_unreadable_files_kept",
                            persist=True, task_id=item_id, exc_type=type(exc).__name__)
                    remaining.append(item)
                    continue
                if pre_delete_manifest.get("capturePending") is True:
                    try:
                        observed = self.driver.query_task_completion(resolved_gid)
                    except KeyError:
                        observed = {"engineMissing": True}
                    except Exception as exc:
                        remaining.append(item)
                        if _is_engine_unreachable_exc(exc):
                            remaining.extend(pending_list[idx + 1 :])
                            break
                        continue
                    try:
                        # Consume once and save the first read-only file scope before
                        # any stop. A later stop or retry can only narrow this scope.
                        self._task_cleanup_manifest_file(item_id).unlink()
                        pre_delete_manifest = self._save_task_cleanup_manifest_locked(
                            item_id, self._capture_cancel_manifest(item, observed))
                    except (OSError, SecurityBoundaryError) as exc:
                        # Persist the reduced consent before trying any engine action.
                        item["deleteWithFiles"] = False
                        _dl_log(self.provider_id, logging.WARNING, "cancel_scope_not_saved_files_kept",
                                persist=True, task_id=item_id, exc_type=type(exc).__name__)
                        remaining.append(item)
                        dirty = True
                        continue
            # A remote torrent URL may still resolve to this exact GID. Even
            # pausing it would interrupt its other owner; reading above is safe.
            if None in pending_hashes or resolved_gid.lower() in pending_hashes:
                remaining.append(item)
                continue
            if not item.get("serverConfirmedCompleted") and (item.get("deleteWithFiles") or pending_hashes):
                try:
                    stopped = self._stopped_cancel_state(resolved_gid, observed)
                except KeyError:
                    stopped = {"engineMissing": True}
                except Exception as exc:
                    if isinstance(exc, SecurityBoundaryError) and exc.code == "DELETE_SCOPE_CHANGED" and not pending_hashes:
                        retry_pause_or_keep_files(item, [resolved_gid])
                    else:
                        remaining.append(item)
                        if _is_engine_unreachable_exc(exc):
                            remaining.extend(pending_list[idx + 1 :])
                            break
                    continue
                if item.get("deleteWithFiles"):
                    final_scope = self._narrow_cancel_scope(pre_delete_manifest, stopped)
                    if final_scope != pre_delete_manifest:
                        try:
                            final_scope = self._save_task_cleanup_manifest_locked(item_id, final_scope)
                        except (OSError, SecurityBoundaryError) as exc:
                            # Commit record-only consent before we can remove the engine record.
                            item["deleteWithFiles"] = False
                            _dl_log(self.provider_id, logging.WARNING, "cancel_scope_not_saved_files_kept",
                                    persist=True, task_id=item_id, exc_type=type(exc).__name__)
                            remaining.append(item)
                            dirty = True
                            continue
                    pre_delete_manifest = final_scope
            if pending_hashes:
                remaining.append(item)
                continue
            try:
                self.driver.apply_action(resolved_gid, "delete")
                if removed_engine_ids is not None:
                    removed_engine_ids.add(resolved_gid)
            except Exception as exc:
                if _is_engine_unreachable_exc(exc):
                    remaining.append(item)
                    remaining.extend(pending_list[idx + 1 :])
                    break
                missing_in_engine = False
                try:
                    probe = self.driver.query_task_completion(resolved_gid)
                except KeyError:
                    missing_in_engine = True
                except Exception as probe_exc:
                    if _is_engine_unreachable_exc(probe_exc):
                        remaining.append(item)
                        remaining.extend(pending_list[idx + 1 :])
                        break
                    if (
                        isinstance(probe_exc, SecurityBoundaryError)
                        and probe_exc.code == "ENGINE_RPC_ERROR"
                        and "404" in probe_exc.message
                    ):
                        missing_in_engine = True
                else:
                    if isinstance(probe, dict) and not (
                        probe.get("status")
                        or probe.get("files")
                        or probe.get("resolvedGid")
                        or probe.get("engineCompleted")
                        or _safe_int(probe.get("totalBytes"), 0) > 0
                    ):
                        missing_in_engine = True
                if not missing_in_engine:
                    remaining.append(item)
                    continue
                if removed_engine_ids is not None:
                    removed_engine_ids.add(resolved_gid)
            if item.get("deleteWithFiles"):
                if self._cleanup_task_files_locked(item, pre_delete_manifest) is not None:
                    cleanup_ids.add(item_id)
                else:
                    self._enqueue_pending_file_cleanup_locked(item, pre_delete_manifest)
            else:
                cleanup_ids.add(item_id)
            dirty = True
        if dirty:
            self._state["cancelledPending"] = remaining
        return dirty

    def _bump_task_mutation_locked(self, task_id: str | None = None, *, deleted: bool = False) -> None:
        self._mutation_gen += 1
        if task_id:
            if deleted:
                self._task_mutation_gen.pop(task_id, None)
                self._task_reconcile_seq.pop(task_id, None)
            else:
                self._task_mutation_gen[task_id] = self._mutation_gen

    def _record_engine_list_change_locked(self, removed_engine_ids: set[str] | None = None) -> None:
        self._engine_list_rev += 1
        rev = self._engine_list_rev
        if removed_engine_ids:
            normalized_removed = {str(gid or "").strip() for gid in removed_engine_ids if str(gid or "").strip()}
            for gid in normalized_removed:
                self._recent_deleted_engine_ids.pop(gid, None)
                self._recent_deleted_engine_ids[gid] = rev
            if len(self._recent_deleted_engine_ids) > 256:
                excess = len(self._recent_deleted_engine_ids) - 256
                for old_key in list(self._recent_deleted_engine_ids.keys())[:excess]:
                    self._recent_deleted_engine_ids.pop(old_key, None)
            if isinstance(self._last_prefetched_tasks, list):
                self._last_prefetched_tasks = [
                    item
                    for item in self._last_prefetched_tasks
                    if not (isinstance(item, dict) and str(item.get("id") or "").strip() in normalized_removed)
                ]

    def _filter_recently_deleted_engine_tasks_locked(
        self,
        tasks: list[dict[str, Any]] | None,
        since_rev: int,
    ) -> list[dict[str, Any]] | None:
        if not isinstance(tasks, list) or not self._recent_deleted_engine_ids:
            return tasks
        stale_ids = {
            gid
            for gid, del_rev in self._recent_deleted_engine_ids.items()
            if del_rev > since_rev
        }
        if not stale_ids:
            return tasks
        return [
            item
            for item in tasks
            if not (isinstance(item, dict) and str(item.get("id") or "").strip() in stale_ids)
        ]

    @staticmethod
    def _accepts_kwarg(fn: Callable[..., Any], kwarg_name: str) -> bool:
        try:
            sig = inspect.signature(fn)
        except (TypeError, ValueError):
            return False
        for param in sig.parameters.values():
            if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == kwarg_name:
                return True
        return False

    def _capture_reconcile_snapshot_locked(self) -> dict[str, Any]:
        self._reconcile_seq += 1
        reconcile_seq = self._reconcile_seq
        engine_list_rev = self._engine_list_rev
        tasks = self._state.get("tasks") or []
        all_gids_by_task_id: dict[str, str] = {}
        incomplete_tasks: list[dict[str, Any]] = []
        for t in tasks:
            tid = str(t.get("id") or "")
            gid = str(t.get("engineGid") or "")
            if tid:
                all_gids_by_task_id[tid] = gid
            if t.get("serverConfirmedCompleted"):
                continue
            if not gid:
                continue
            incomplete_tasks.append(
                {
                    "id": tid,
                    "engineGid": gid,
                    "sourceUri": str(t.get("sourceUri") or ""),
                    "savePath": str(t.get("savePath") or ""),
                    "taskGen": self._task_mutation_gen.get(tid, 0),
                }
            )
        return {
            "reconcileSeq": reconcile_seq,
            "engineListRev": engine_list_rev,
            "tasks": incomplete_tasks,
            "allGidsByTaskId": all_gids_by_task_id,
        }

    def _fetch_reconcile_snapshot(
        self,
        snapshot: dict[str, Any],
        *,
        fetch_engine_list: bool = True,
    ) -> dict[str, Any]:
        incomplete_tasks: list[dict[str, Any]] = snapshot["tasks"]
        all_gids_by_task_id: dict[str, str] = dict(snapshot["allGidsByTaskId"])
        resolved_pending_gids: dict[str, str] = {}
        duplicate_pending_task_ids: set[str] = set()
        followed_gid_updates: dict[str, str] = {}
        engine_states_by_task_id: dict[str, dict[str, Any]] = {}
        prefetched_engine_tasks: list[dict[str, Any]] | None = None
        removed_engine_ids: set[str] = set()
        list_failed = False
        engine_unreachable = False

        # Step 1: Resolve any pending-tag GIDs outside self._lock
        resolver = getattr(self.driver, "resolve_pending_gid", None)
        if callable(resolver):
            seen_resolved_gids: set[str] = {
                g
                for g in all_gids_by_task_id.values()
                if g and not g.startswith(PENDING_TAG_PREFIX)
            }
            for snap in reversed(incomplete_tasks):
                gid = snap["engineGid"]
                if not gid.startswith(PENDING_TAG_PREFIX):
                    continue
                tid = snap["id"]
                try:
                    resolved_gid = str(resolver(gid) or "")
                except Exception as exc:
                    if _is_engine_unreachable_exc(exc):
                        engine_unreachable = True
                        break
                    resolved_gid = gid
                if resolved_gid and resolved_gid != gid:
                    resolved_pending_gids[tid] = resolved_gid
                    if resolved_gid in seen_resolved_gids:
                        duplicate_pending_task_ids.add(tid)
                    else:
                        seen_resolved_gids.add(resolved_gid)
                        all_gids_by_task_id[tid] = resolved_gid

        # Step 2: Fetch engine task list once if driver supports list_engine_tasks (e.g. Motrix)
        list_tasks_fn = getattr(self.driver, "list_engine_tasks", None)
        if fetch_engine_list and callable(list_tasks_fn) and not engine_unreachable:
            try:
                raw_listed = list_tasks_fn()
            except Exception as exc:
                list_failed = True
                if _is_engine_unreachable_exc(exc):
                    engine_unreachable = True
            else:
                prefetched_engine_tasks = raw_listed if isinstance(raw_listed, list) else []

        # Step 3: Resolve BT followed tasks using prefetched engine list (zero extra listTasks RPCs)
        resolve_followed = getattr(self.driver, "resolve_followed_task", None)
        resolve_accepts_prefetched = (
            callable(resolve_followed) and self._accepts_kwarg(resolve_followed, "prefetched_tasks")
        )
        active_entries: list[tuple[dict[str, Any], str, str | None]] = []
        for snap in incomplete_tasks:
            tid = snap["id"]
            if tid in duplicate_pending_task_ids:
                continue
            gid = resolved_pending_gids.get(tid, snap["engineGid"])
            if not gid or gid.startswith(PENDING_TAG_PREFIX):
                continue
            task_btih = _extract_btih_hex(snap["sourceUri"])
            other_gids = {
                g
                for otid, g in all_gids_by_task_id.items()
                if otid != tid and g
            }
            if callable(resolve_followed) and task_btih and not engine_unreachable:
                try:
                    rf_kwargs: dict[str, Any] = {
                        "info_hash": task_btih,
                        "exclude_task_ids": other_gids,
                    }
                    if resolve_accepts_prefetched and prefetched_engine_tasks is not None:
                        rf_kwargs["prefetched_tasks"] = prefetched_engine_tasks
                    new_gid, superseded = resolve_followed(gid, **rf_kwargs)
                except Exception as exc:
                    if _is_engine_unreachable_exc(exc):
                        engine_unreachable = True
                        break
                else:
                    if new_gid and new_gid != gid:
                        followed_gid_updates[tid] = new_gid
                        all_gids_by_task_id[tid] = new_gid
                        gid = new_gid
                    for sup_id in superseded:
                        if sup_id and sup_id != gid and sup_id not in other_gids:
                            try:
                                self.driver.apply_action(sup_id, "delete")
                                removed_engine_ids.add(sup_id)
                            except Exception:
                                pass
            active_entries.append((snap, gid, task_btih))

        # Step 4: Batch query active tasks (or fall back to per-task query_task_completion for custom drivers)
        batch_fn = getattr(self.driver, "query_tasks_batch", None)
        batch_accepts_prefetched = (
            callable(batch_fn) and self._accepts_kwarg(batch_fn, "prefetched_tasks")
        )
        if active_entries and not engine_unreachable:
            if callable(batch_fn):
                active_gids = [gid for _, gid, _ in active_entries]
                try:
                    b_kwargs: dict[str, Any] = {}
                    if batch_accepts_prefetched and prefetched_engine_tasks is not None:
                        b_kwargs["prefetched_tasks"] = prefetched_engine_tasks
                    batch_results = batch_fn(active_gids, **b_kwargs)
                except Exception as exc:
                    if _is_engine_unreachable_exc(exc):
                        engine_unreachable = True
                    batch_results = {}
                if isinstance(batch_results, dict):
                    for snap, gid, _ in active_entries:
                        state = batch_results.get(gid)
                        if isinstance(state, dict):
                            engine_states_by_task_id[snap["id"]] = state
            else:
                for snap, gid, _ in active_entries:
                    try:
                        state = self.driver.query_task_completion(gid)
                    except Exception as exc:
                        if _is_engine_unreachable_exc(exc):
                            engine_unreachable = True
                            break
                        continue
                    if isinstance(state, dict):
                        engine_states_by_task_id[snap["id"]] = state

        # Step 5: Fallback followed-task resolution for non-BT tasks absent from engine
        if callable(resolve_followed) and not engine_unreachable:
            for snap, gid, task_btih in active_entries:
                if task_btih:
                    continue
                tid = snap["id"]
                engine_state = engine_states_by_task_id.get(tid)
                if not isinstance(engine_state, dict) or (
                    engine_state.get("status")
                    or engine_state.get("files")
                    or engine_state.get("engineCompleted")
                ):
                    continue
                try:
                    _, host_save_dir = self.sandbox.normalize_logical_and_host_path(snap["savePath"])
                except Exception:
                    host_save_dir = None
                other_gids = {
                    g
                    for otid, g in all_gids_by_task_id.items()
                    if otid != tid and g
                }
                try:
                    rf_kwargs = {
                        "source_uri": snap["sourceUri"],
                        "host_save_dir": host_save_dir,
                        "exclude_task_ids": other_gids,
                    }
                    if resolve_accepts_prefetched and prefetched_engine_tasks is not None:
                        rf_kwargs["prefetched_tasks"] = prefetched_engine_tasks
                    new_gid, _ = resolve_followed(gid, **rf_kwargs)
                except Exception as exc:
                    if _is_engine_unreachable_exc(exc):
                        engine_unreachable = True
                        break
                    continue
                if new_gid and new_gid != gid:
                    followed_gid_updates[tid] = new_gid
                    all_gids_by_task_id[tid] = new_gid
                    try:
                        if callable(batch_fn):
                            b_kwargs = {}
                            if batch_accepts_prefetched and prefetched_engine_tasks is not None:
                                b_kwargs["prefetched_tasks"] = prefetched_engine_tasks
                            re_batch = batch_fn([new_gid], **b_kwargs)
                            re_state = re_batch.get(new_gid) if isinstance(re_batch, dict) else None
                        else:
                            re_state = self.driver.query_task_completion(new_gid)
                    except Exception as exc:
                        if _is_engine_unreachable_exc(exc):
                            engine_unreachable = True
                            break
                        continue
                    if isinstance(re_state, dict):
                        engine_states_by_task_id[tid] = re_state

        if removed_engine_ids and isinstance(prefetched_engine_tasks, list):
            prefetched_engine_tasks = [
                item
                for item in prefetched_engine_tasks
                if not (isinstance(item, dict) and str(item.get("id") or "").strip() in removed_engine_ids)
            ]

        return {
            "resolvedPendingGids": resolved_pending_gids,
            "followedGidUpdates": followed_gid_updates,
            "engineStates": engine_states_by_task_id,
            "prefetchedTasks": prefetched_engine_tasks,
            "removedEngineIds": removed_engine_ids,
            "listFailed": list_failed,
        }

    def _merge_reconcile_snapshot_locked(
        self,
        snapshot: dict[str, Any],
        fetched: dict[str, Any],
        *,
        poll_cancelled: bool = True,
    ) -> None:
        prev_state = copy.deepcopy(self._state)
        prev_task_reconcile_seq = dict(self._task_reconcile_seq)
        newly_verified_ids: list[str] = []
        cleanup_ids: set[str] = set()
        removed_engine_ids: set[str] = set(fetched.get("removedEngineIds") or ())
        snap_seq = int(snapshot.get("reconcileSeq") or 0)
        try:
            dirty = False
            resolved_pending_gids: dict[str, str] = fetched["resolvedPendingGids"]
            if resolved_pending_gids:
                snap_by_id = {s["id"]: s for s in snapshot["tasks"]}
                seen_resolved_gids: set[str] = {
                    str(t.get("engineGid") or "")
                    for t in self._state["tasks"]
                    if str(t.get("engineGid") or "") and not str(t.get("engineGid") or "").startswith(PENDING_TAG_PREFIX)
                }
                deduped_rev: list[dict[str, Any]] = []
                tasks_list = self._state["tasks"]
                for idx in range(len(tasks_list) - 1, -1, -1):
                    task = tasks_list[idx]
                    tid = str(task.get("id") or "")
                    resolved_gid = resolved_pending_gids.get(tid)
                    snap = snap_by_id.get(tid)
                    if (
                        resolved_gid
                        and snap is not None
                        and not task.get("serverConfirmedCompleted")
                        and self._task_mutation_gen.get(tid, 0) == snap["taskGen"]
                        and (not snap_seq or snap_seq >= self._task_reconcile_seq.get(tid, 0))
                        and str(task.get("engineGid") or "") == snap["engineGid"]
                    ):
                        if resolved_gid in seen_resolved_gids:
                            if tid:
                                cleanup_ids.add(tid)
                                self._task_reconcile_seq.pop(tid, None)
                            dirty = True
                            continue
                        task["engineGid"] = resolved_gid
                        seen_resolved_gids.add(resolved_gid)
                        if snap_seq:
                            self._task_reconcile_seq[tid] = snap_seq
                        dirty = True
                    deduped_rev.append(task)
                if dirty:
                    deduped_rev.reverse()
                    self._state["tasks"] = deduped_rev

            if self._reconcile_cancelled_pending_locked(
                poll_unresolved=poll_cancelled,
                cleanup_ids=cleanup_ids,
                removed_engine_ids=removed_engine_ids,
            ):
                dirty = True
            if self._reconcile_pending_file_cleanup_locked(cleanup_ids=cleanup_ids):
                dirty = True

            if removed_engine_ids:
                prev_rev = self._engine_list_rev
                self._record_engine_list_change_locked(removed_engine_ids)
                if int(snapshot.get("engineListRev") or 0) == prev_rev:
                    snapshot["engineListRev"] = self._engine_list_rev
                if isinstance(fetched.get("prefetchedTasks"), list):
                    fetched["prefetchedTasks"] = [
                        item
                        for item in fetched["prefetchedTasks"]
                        if not (isinstance(item, dict) and str(item.get("id") or "").strip() in removed_engine_ids)
                    ]

            tasks_by_id = {str(t.get("id") or ""): t for t in self._state["tasks"]}
            followed_gid_updates: dict[str, str] = fetched["followedGidUpdates"]
            engine_states_by_task_id: dict[str, dict[str, Any]] = fetched["engineStates"]

            for snap in snapshot["tasks"]:
                tid = snap["id"]
                task = tasks_by_id.get(tid)
                if task is None:
                    # Task was concurrently deleted or deduplicated while fetch was in flight.
                    continue
                if self._task_mutation_gen.get(tid, 0) != snap["taskGen"]:
                    # Concurrent mutation (pause/resume/verify/progress) supersedes this in-flight snapshot.
                    continue
                if snap_seq and snap_seq < self._task_reconcile_seq.get(tid, 0):
                    # A newer status reconciliation already merged for this task; reject stale snapshot.
                    continue
                if task.get("serverConfirmedCompleted"):
                    continue

                followed_gid = followed_gid_updates.get(tid)
                if followed_gid and followed_gid != str(task.get("engineGid") or ""):
                    task["engineGid"] = followed_gid
                    if snap_seq:
                        self._task_reconcile_seq[tid] = snap_seq
                    dirty = True

                engine_state = engine_states_by_task_id.get(tid)
                if not isinstance(engine_state, dict):
                    continue
                gid = str(task.get("engineGid") or "")
                task_prev = copy.deepcopy(task)
                try:
                    if engine_state.get("engineMissing") is True:
                        task.update(status="error", engineStatus="missing", etaText="引擎中未找到此任务，请核对下载引擎", downloadSpeedText="--", uploadSpeedText="--")
                        if snap_seq:
                            self._task_reconcile_seq[tid] = snap_seq
                        dirty |= task != task_prev
                        continue
                    if engine_state.get("resolvedGid") and str(engine_state["resolvedGid"]) != gid:
                        task["engineGid"] = str(engine_state["resolvedGid"])
                        dirty = True

                    total_bytes = max(0, _safe_int(engine_state.get("totalBytes"), 0))
                    dl_speed = max(0, _safe_int(engine_state.get("downloadSpeed"), 0))
                    ul_speed = max(0, _safe_int(engine_state.get("uploadSpeed"), 0))
                    engine_done = bool(engine_state.get("engineCompleted"))

                    if total_bytes > 0:
                        task["sizeText"] = _format_bytes_compact(total_bytes)
                        task["totalBytes"] = total_bytes

                    if engine_done:
                        try:
                            self._verify_and_finalize_task_locked(task, engine_state)
                            newly_verified_ids.append(str(task["id"]))
                            if snap_seq:
                                self._task_reconcile_seq[tid] = snap_seq
                            dirty = True
                            continue
                        except SecurityBoundaryError as exc:
                            if exc.code == "STATE_CAPACITY_EXCEEDED":
                                raise
                            # Type B invariant: engine finished receiving pieces, awaiting valid on-disk verification
                            task["percent"] = 100
                            task["downloadedBytes"] = total_bytes
                            task["downloadedSizeText"] = (
                                _format_bytes_compact(total_bytes)
                                if total_bytes > 0
                                else str(task.get("sizeText") or "--")
                            )
                            task["serverConfirmedCompleted"] = False
                            task["status"] = "confirming"
                            task["category"] = "downloading"
                            task["engineStatus"] = str(engine_state.get("status") or "").lower()
                            task["downloadSpeedText"] = "0 B/s"
                            task["uploadSpeedText"] = _format_speed_compact(ul_speed)
                            reason = {
                                "ENGINE_MANIFEST_INVALID": "引擎清单无效",
                                "PAYLOAD_NOT_ON_DISK": "尚未找到可校验的文件",
                                "PAYLOAD_SIZE_MISMATCH": "文件大小不符",
                                "PREEXISTING_FILE_UNMODIFIED": "同名旧文件未更新",
                                "NON_REGULAR_PAYLOAD": "目标不是普通文件或目录",
                                "SANDBOX_VIOLATION": "目标超出保存目录",
                            }.get(exc.code, exc.code)
                            task["etaText"] = f"分片接收完成 · 等待落盘完整性校验（{reason}）"
                            if task["etaText"] != task_prev.get("etaText"):
                                _dl_log(self.provider_id, logging.INFO, "download_verify_pending", persist=True,
                                        task_id=task["id"], stage="verify_disk", error_code=exc.code)
                            if snap_seq:
                                self._task_reconcile_seq[tid] = snap_seq
                            if task != task_prev:
                                dirty = True
                            continue

                    eng_status = str(engine_state.get("status") or "").lower()
                    if "downloadedBytes" in engine_state and total_bytes > 0:
                        dl_bytes = max(0, min(total_bytes, _safe_int(engine_state.get("downloadedBytes"), 0)))
                        pct = min(99, (dl_bytes * 100) // total_bytes)
                    elif "progress" in engine_state:
                        pct = min(
                            99,
                            max(0, int(round(_safe_finite_float(engine_state.get("progress"), 0.0, lo=0.0, hi=1.0) * 100))),
                        )
                        dl_bytes = int(round((pct / 100.0) * total_bytes)) if total_bytes > 0 else 0
                    elif "downloadedBytes" in engine_state or eng_status:
                        dl_bytes = 0
                        pct = 0
                    else:
                        if task != task_prev:
                            dirty = True
                        continue

                    task["percent"] = pct
                    task["downloadedBytes"] = dl_bytes
                    task["downloadedSizeText"] = _format_bytes_compact(dl_bytes)
                    task["engineStatus"] = eng_status
                    task["downloadSpeedText"] = _format_speed_compact(dl_speed)
                    task["uploadSpeedText"] = _format_speed_compact(ul_speed)
                    if eng_status in ENGINE_TASK_ERRORS:
                        task["status"] = "error"
                        task["category"] = "stopped"
                        task["downloadSpeedText"] = "0 B/s"
                        task["etaText"] = ENGINE_TASK_ERRORS[eng_status]
                    elif (
                        "paused" in eng_status or "stopped" in eng_status
                        or (not eng_status and task.get("status") == "paused")
                    ):
                        task["status"] = "paused"
                        task["category"] = "stopped"
                        task["downloadSpeedText"] = "0 B/s"
                        task["etaText"] = "已暂停"
                    else:
                        task["status"] = "transferring"
                        task["category"] = "downloading"
                        if dl_speed > 0 and total_bytes > dl_bytes:
                            rem_sec = max(1, (total_bytes - dl_bytes) // dl_speed)
                            task["etaText"] = f"剩余约 {rem_sec} 秒" if rem_sec < 60 else f"剩余约 {rem_sec // 60} 分钟"
                        else:
                            task["etaText"] = ""
                    if snap_seq:
                        self._task_reconcile_seq[tid] = snap_seq
                    if task != task_prev:
                        dirty = True
                except SecurityBoundaryError as exc:
                    if exc.code == "STATE_CAPACITY_EXCEEDED":
                        raise
                    task.clear()
                    task.update(task_prev)
                    continue
                except Exception:
                    task.clear()
                    task.update(task_prev)
                    continue

            if dirty:
                self._persist_locked()
            elif self._needs_persist_flush:
                try:
                    self._persist_locked()
                except Exception:
                    pass
        except Exception:
            for tid in newly_verified_ids:
                self._delete_task_verified_stats_locked(tid)
            self._state = prev_state
            self._task_reconcile_seq = prev_task_reconcile_seq
            raise
        self._purge_task_artifacts_locked(cleanup_ids)

    def _evaluate_speed_schedule_locked(self) -> tuple[str, int, int]:
        base_dl = int(self._state["downloadLimitMib"])
        base_ul = int(self._state["uploadLimitMib"])
        schedule = self._state.get("speedSchedule")
        if not isinstance(schedule, dict) or not schedule.get("enabled"):
            return "default", base_dl, base_ul
        now_local = time.localtime(self.wall_clock())
        wday = int(now_local.tm_wday)
        hour = int(now_local.tm_hour)
        for win in schedule.get("windows") or []:
            if not isinstance(win, dict):
                continue
            if (
                int(win.get("day", -1)) == wday
                and int(win.get("startHour", -1)) <= hour < int(win.get("endHour", -1))
            ):
                return (
                    "alternative",
                    int(schedule.get("altDownloadLimitMib", base_dl)),
                    int(schedule.get("altUploadLimitMib", base_ul)),
                )
        return "default", base_dl, base_ul

    def _apply_active_speed_schedule_locked(self, *, force: bool = False) -> bool:
        mode, eff_dl, eff_ul = self._evaluate_speed_schedule_locked()
        target_limits = (eff_dl, eff_ul)
        if not force and self._applied_speed_mode == mode and self._applied_speed_limits == target_limits:
            self._speed_schedule_apply_error = None
            return False
        try:
            self.driver.apply_speed_limits(eff_dl, eff_ul)
        except Exception as exc:
            self._speed_schedule_apply_error = (
                exc.message
                if isinstance(exc, SecurityBoundaryError) and exc.message
                else (str(exc) or "定时限速下发下载引擎失败")
            )
            raise
        self._applied_speed_mode = mode
        self._applied_speed_limits = target_limits
        self._speed_schedule_apply_error = None
        return True

    def _speed_schedule_status_fields_locked(self) -> dict[str, Any]:
        base_dl = int(self._state["downloadLimitMib"])
        base_ul = int(self._state["uploadLimitMib"])
        schedule = copy.deepcopy(
            self._state.get("speedSchedule")
            or _default_speed_schedule(base_dl, base_ul)
        )
        target_mode, target_dl, target_ul = self._evaluate_speed_schedule_locked()
        enabled = bool(schedule.get("enabled"))
        if enabled:
            if (
                self._applied_speed_mode in ("default", "alternative")
                and self._applied_speed_limits is not None
            ):
                confirmed_mode: str = self._applied_speed_mode
                confirmed_limits: dict[str, int] | None = {
                    "downloadLimitMib": self._applied_speed_limits[0],
                    "uploadLimitMib": self._applied_speed_limits[1],
                }
            else:
                confirmed_mode = "unknown"
                confirmed_limits = None
            if self._speed_schedule_apply_error:
                sync_status = "error"
            elif (
                confirmed_limits is not None
                and confirmed_mode == target_mode
                and self._applied_speed_limits == (target_dl, target_ul)
            ):
                sync_status = "synced"
            else:
                sync_status = "pending"
        else:
            confirmed_mode = "default"
            confirmed_limits = {
                "downloadLimitMib": base_dl,
                "uploadLimitMib": base_ul,
            }
            sync_status = "error" if self._speed_schedule_apply_error else "synced"
        return {
            "speedSchedule": schedule,
            "activeSpeedMode": confirmed_mode,
            "effectiveSpeedLimits": confirmed_limits,
            "scheduledSpeedMode": target_mode,
            "scheduledSpeedLimits": {
                "downloadLimitMib": target_dl,
                "uploadLimitMib": target_ul,
            },
            "speedScheduleSyncStatus": sync_status,
            "speedScheduleError": self._speed_schedule_apply_error,
        }

    def _reconcile_live_tasks_locked(self, *, poll_cancelled: bool = True) -> list[dict[str, Any]] | None:
        snapshot = self._capture_reconcile_snapshot_locked()
        fetched = self._fetch_reconcile_snapshot(snapshot, fetch_engine_list=bool(snapshot["tasks"]))
        self._merge_reconcile_snapshot_locked(snapshot, fetched, poll_cancelled=poll_cancelled)
        return fetched["prefetchedTasks"]

    def _build_status_response_locked(
        self,
        task_filter: str,
        snapshot: dict[str, Any],
        fetched: dict[str, Any],
    ) -> dict[str, Any]:
        all_views = [self._public_task_view(t) for t in self._state["tasks"]]
        filtered = (
            all_views
            if task_filter == "all"
            else [t for t in all_views if t["category"] == task_filter]
        )
        snap_seq = int(snapshot.get("reconcileSeq") or 0)
        snap_list_rev = int(snapshot.get("engineListRev") or 0)
        list_rev_matches = snap_list_rev == self._engine_list_rev
        if not fetched["listFailed"] and fetched["prefetchedTasks"] is not None:
            if list_rev_matches and snap_seq >= self._last_list_reconcile_seq:
                self._last_list_reconcile_seq = snap_seq
                self._last_list_rev = snap_list_rev
                self._last_prefetched_tasks = fetched["prefetchedTasks"]
        if fetched["listFailed"]:
            orphan_tasks = []
        else:
            if (
                snap_seq < self._last_list_reconcile_seq
                and self._last_prefetched_tasks is not None
            ):
                orphan_prefetched = self._filter_recently_deleted_engine_tasks_locked(
                    self._last_prefetched_tasks,
                    self._last_list_rev,
                )
            else:
                orphan_prefetched = self._filter_recently_deleted_engine_tasks_locked(
                    fetched["prefetchedTasks"],
                    snap_list_rev,
                )
            orphan_tasks = self._detect_orphan_engine_tasks_locked(
                raise_on_error=False,
                prefetched_tasks=orphan_prefetched,
            )
        schedule_fields = self._speed_schedule_status_fields_locked()
        return {
            "ok": True,
            "providerId": self.provider_id,
            "poolReady": self.sandbox.is_pool_ready(),
            "speedLimits": {
                "downloadLimitMib": int(self._state["downloadLimitMib"]),
                "uploadLimitMib": int(self._state["uploadLimitMib"]),
            },
            **schedule_fields,
            "tasks": filtered,
            "totalCount": len(all_views),
            "orphanTasks": orphan_tasks,
            "directories": self.sandbox.list_directories(),
            "operations": self.list_engine_operations(),
        }

    def get_status(self, task_filter: str = "all") -> dict[str, Any]:
        if task_filter not in VALID_FILTERS:
            raise SecurityBoundaryError("INVALID_FILTER", "无效的任务状态过滤条件", int(HTTPStatus.BAD_REQUEST))
        with self._lock:
            snapshot = self._capture_reconcile_snapshot_locked()
        # Execute active-task reconciliation network I/O outside self._lock so concurrent mutations
        # do not stall behind status polling (deferred cancelledPending cleanup still runs under self._lock).
        fetched = self._fetch_reconcile_snapshot(snapshot, fetch_engine_list=True)
        list_tasks_fn = getattr(self.driver, "list_engine_tasks", None)
        refresh_rev = 0
        refresh_seq = 0
        with self._lock:
            self._merge_reconcile_snapshot_locked(snapshot, fetched, poll_cancelled=True)
            need_list_refresh = (
                not fetched["listFailed"]
                and fetched["prefetchedTasks"] is not None
                and int(snapshot.get("engineListRev") or 0) != self._engine_list_rev
                and callable(list_tasks_fn)
            )
            if not need_list_refresh:
                return self._build_status_response_locked(task_filter, snapshot, fetched)
            refresh_rev = self._engine_list_rev
            self._reconcile_seq += 1
            refresh_seq = self._reconcile_seq

        # Engine membership changed while in-flight (e.g. concurrent task delete or clear_orphan_tasks);
        # refresh the engine list once outside self._lock without discarding merged task progress.
        try:
            refreshed_raw = list_tasks_fn()
        except Exception:
            fetched["listFailed"] = True
            fetched["prefetchedTasks"] = None
        else:
            fetched["prefetchedTasks"] = refreshed_raw if isinstance(refreshed_raw, list) else []
            snapshot["engineListRev"] = refresh_rev
            snapshot["reconcileSeq"] = refresh_seq

        with self._lock:
            return self._build_status_response_locked(task_filter, snapshot, fetched)

    def update_speed_limits(
        self,
        *,
        download_limit_mib: int | None = None,
        upload_limit_mib: int | None = None,
    ) -> dict[str, int]:
        with self._lock:
            next_dl = int(self._state["downloadLimitMib"])
            next_ul = int(self._state["uploadLimitMib"])
            if download_limit_mib is not None:
                if isinstance(download_limit_mib, bool) or not isinstance(download_limit_mib, int):
                    raise SecurityBoundaryError("INVALID_LIMIT", "下载限速必须为整数 MiB/s", int(HTTPStatus.BAD_REQUEST))
                if not (5 <= download_limit_mib <= 500):
                    raise SecurityBoundaryError(
                        "LIMIT_OUT_OF_RANGE",
                        "全局下载限速范围需在 5 到 500 MiB/s 之间",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                next_dl = download_limit_mib
            if upload_limit_mib is not None:
                if isinstance(upload_limit_mib, bool) or not isinstance(upload_limit_mib, int):
                    raise SecurityBoundaryError("INVALID_LIMIT", "上传限速必须为整数 MiB/s", int(HTTPStatus.BAD_REQUEST))
                if not (1 <= upload_limit_mib <= 200):
                    raise SecurityBoundaryError(
                        "LIMIT_OUT_OF_RANGE",
                        "全局上传限速范围需在 1 到 200 MiB/s 之间",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                next_ul = upload_limit_mib

            prev_dl = int(self._state["downloadLimitMib"])
            prev_ul = int(self._state["uploadLimitMib"])
            schedule = self._state.get("speedSchedule")
            if isinstance(schedule, dict) and schedule.get("enabled"):
                active_mode, _, _ = self._evaluate_speed_schedule_locked()
            else:
                active_mode = "default"
            applied_to_driver = active_mode == "default"
            if applied_to_driver:
                self.driver.apply_speed_limits(next_dl, next_ul)
                self._applied_speed_mode = "default"
                self._applied_speed_limits = (next_dl, next_ul)
                self._speed_schedule_apply_error = None
            self._state["downloadLimitMib"] = next_dl
            self._state["uploadLimitMib"] = next_ul
            try:
                self._persist_locked()
            except Exception:
                self._state["downloadLimitMib"] = prev_dl
                self._state["uploadLimitMib"] = prev_ul
                if applied_to_driver:
                    try:
                        self.driver.apply_speed_limits(prev_dl, prev_ul)
                        self._applied_speed_limits = (prev_dl, prev_ul)
                    except Exception:
                        _dl_log(self.provider_id, logging.ERROR, "speed_limits_rollback_failed", persist=True)
                raise
            return {"downloadLimitMib": next_dl, "uploadLimitMib": next_ul}

    def update_speed_schedule(
        self,
        *,
        enabled: bool,
        alt_download_limit_mib: int,
        alt_upload_limit_mib: int,
        windows: list[dict[str, Any]],
    ) -> dict[str, Any]:
        validated = _validate_speed_schedule(
            enabled=enabled,
            alt_download_limit_mib=alt_download_limit_mib,
            alt_upload_limit_mib=alt_upload_limit_mib,
            windows=windows,
        )
        with self._lock:
            prev_schedule = copy.deepcopy(self._state.get("speedSchedule"))
            prev_mode = self._applied_speed_mode
            prev_limits = self._applied_speed_limits
            prev_error = self._speed_schedule_apply_error
            _, prev_eff_dl, prev_eff_ul = self._evaluate_speed_schedule_locked()
            self._state["speedSchedule"] = validated
            next_mode, next_eff_dl, next_eff_ul = self._evaluate_speed_schedule_locked()
            try:
                self.driver.apply_speed_limits(next_eff_dl, next_eff_ul)
                self._applied_speed_mode = next_mode
                self._applied_speed_limits = (next_eff_dl, next_eff_ul)
                self._speed_schedule_apply_error = None
                self._persist_locked()
            except Exception:
                self._state["speedSchedule"] = prev_schedule
                self._applied_speed_mode = prev_mode
                self._applied_speed_limits = prev_limits
                self._speed_schedule_apply_error = prev_error
                try:
                    self.driver.apply_speed_limits(prev_eff_dl, prev_eff_ul)
                except Exception:
                    _dl_log(self.provider_id, logging.ERROR, "speed_schedule_rollback_failed", persist=True)
                raise
            if validated["enabled"]:
                self._wake_reconciler.set()
            return self._speed_schedule_status_fields_locked()

    def _enqueue_cancelled_pending_locked(
        self,
        *,
        task_id: str,
        pending_gid: str,
        norm_save_path: str,
        resolved_gid: str = "",
    ) -> None:
        enq_cleanup_ids: set[str] = set()
        self._reconcile_cancelled_pending_locked(poll_unresolved=False, cleanup_ids=enq_cleanup_ids)
        cancelled_list = list(self._state.get("cancelledPending") or [])
        if len(cancelled_list) >= MAX_CANCELLED_PENDING_ENTRIES:
            self._reconcile_cancelled_pending_locked(poll_unresolved=True, cleanup_ids=enq_cleanup_ids)
            cancelled_list = list(self._state.get("cancelledPending") or [])
        if (
            not any(str(c.get("pendingGid") or "") == pending_gid for c in cancelled_list)
            and len(cancelled_list) < MAX_CANCELLED_PENDING_ENTRIES
        ):
            entry: dict[str, Any] = {
                "id": task_id,
                "pendingGid": pending_gid,
                "savePath": norm_save_path,
                "deleteWithFiles": False,
                "cancelledAt": int(self.wall_clock()),
            }
            if resolved_gid and not resolved_gid.startswith(PENDING_TAG_PREFIX):
                entry["resolvedGid"] = resolved_gid
            cancelled_list.append(entry)
            self._state["cancelledPending"] = cancelled_list
        self._wake_reconciler.set()
        try:
            self._persist_locked()
        except Exception:
            self._needs_persist_flush = True
        else:
            self._purge_task_artifacts_locked(enq_cleanup_ids)

    def _rollback_newly_added_engine_task_locked(
        self,
        engine_gid: str,
        existing_engine_gids: set[str],
        task_id: str,
        norm_save_path: str,
    ) -> bool:
        if not engine_gid or engine_gid in existing_engine_gids:
            return True
        has_unresolved_active_pending = any(g.startswith(PENDING_TAG_PREFIX) for g in existing_engine_gids)
        if engine_gid.startswith(PENDING_TAG_PREFIX):
            resolver = getattr(self.driver, "resolve_pending_gid", None)
            resolved_gid = ""
            if callable(resolver):
                try:
                    resolved_gid = str(resolver(engine_gid) or "")
                except Exception:
                    resolved_gid = ""
            if resolved_gid and not resolved_gid.startswith(PENDING_TAG_PREFIX):
                if resolved_gid in existing_engine_gids:
                    return True
                if not has_unresolved_active_pending:
                    try:
                        self.driver.apply_action(resolved_gid, "delete")
                        self._record_engine_list_change_locked({resolved_gid})
                        return True
                    except Exception:
                        pass
            self._enqueue_cancelled_pending_locked(
                task_id=task_id,
                pending_gid=engine_gid,
                norm_save_path=norm_save_path,
                resolved_gid=resolved_gid,
            )
            return False
        if has_unresolved_active_pending:
            self._enqueue_cancelled_pending_locked(
                task_id=task_id,
                pending_gid=f"{PENDING_TAG_PREFIX}rollback-{task_id}",
                norm_save_path=norm_save_path,
                resolved_gid=engine_gid,
            )
            return False
        try:
            self.driver.apply_action(engine_gid, "delete")
            self._record_engine_list_change_locked({engine_gid})
            return True
        except Exception:
            self._enqueue_cancelled_pending_locked(
                task_id=task_id,
                pending_gid=f"{PENDING_TAG_PREFIX}rollback-{task_id}",
                norm_save_path=norm_save_path,
                resolved_gid=engine_gid,
            )
            return False

    def create_task(self, *, source_uri: str, save_path: str) -> dict[str, Any]:
        valid_uri = validate_download_source_uri(source_uri, resolve_dns=True)
        norm_save_path, host_save_dir = self.sandbox.normalize_logical_and_host_path(save_path)

        with self._lock:
            self._reconcile_live_tasks_locked(poll_cancelled=False)
            candidate_btih = _extract_btih_hex(valid_uri)
            if candidate_btih is not None:
                for existing in self._state["tasks"]:
                    existing_gid = str(existing.get("engineGid") or "").lower()
                    existing_btih = _extract_btih_hex(str(existing.get("sourceUri") or ""))
                    if existing_gid == candidate_btih or existing_btih == candidate_btih:
                        raise SecurityBoundaryError(
                            "DUPLICATE_DOWNLOAD_TASK",
                            "相同的种子任务已在下载队列中，请勿重复添加",
                            int(HTTPStatus.CONFLICT),
                        )

            self._check_cancel_capacity_locked()

            idx = len(self._state["tasks"]) + 1
            inferred_name = infer_download_task_name(valid_uri, fallback_index=idx)
            preexisting_target = _snapshot_preexisting_target(host_save_dir / inferred_name)
            created_at_ns = time.time_ns()
            prefix = "qb" if self.provider_id == "qbittorrent" else "mx"
            task_id = f"{prefix}-task-{secrets.token_hex(6)}"
            peers_default = (
                "正在检索 DHT 与 Tracker 节点"
                if self.provider_id == "qbittorrent"
                else "Motrix Server 多通道握手中"
            )
            task = {
                "id": task_id,
                "engineGid": f"{PENDING_TAG_PREFIX}{'0' * 40}",
                "name": inferred_name,
                "sourceUri": valid_uri,
                "sizeText": "待解析",
                "expectedBytes": 0,
                "totalBytes": 0,
                "downloadedBytes": 0,
                "downloadedSizeText": "0 B",
                "createdAtNs": created_at_ns,
                "preexistingTarget": preexisting_target,
                "downloadSpeedText": "0 B/s",
                "uploadSpeedText": "0 B/s",
                "etaText": "引擎已接单 · 正在拉取远端种子元数据",
                "percent": 0,
                "serverConfirmedCompleted": False,
                "status": "transferring",
                "category": "downloading",
                "engineStatus": "",
                "savePath": norm_save_path,
                "peersText": peers_default,
            }
            projected_state = {
                **self._state,
                "tasks": [task, *self._state["tasks"]],
            }
            projected_encoded = (
                json.dumps(projected_state, ensure_ascii=False, separators=(",", ":")) + "\n"
            ).encode("utf-8")
            if len(projected_encoded) > MAX_DOWNLOAD_STATE_BYTES:
                raise SecurityBoundaryError(
                    "STATE_CAPACITY_EXCEEDED",
                    "下载任务状态超出单文件安全存储上限，请先清理历史任务",
                    int(HTTPStatus.CONFLICT),
                )

            self.sandbox.ensure_pool_ready()
            _, pre_host_target = self.sandbox.normalize_logical_and_host_path(norm_save_path)
            rel_save_segs = pre_host_target.relative_to(self.sandbox.data_root).parts
            probe_dir = self.sandbox.data_root
            created_save_dirs: list[Path] = []
            for seg in rel_save_segs:
                probe_dir = probe_dir / seg
                if not probe_dir.exists() and not probe_dir.is_symlink():
                    created_save_dirs.append(probe_dir)

            def _rollback_created_save_dirs() -> None:
                for created_dir in reversed(created_save_dirs):
                    try:
                        if not created_dir.is_symlink():
                            created_dir.rmdir()
                    except OSError:
                        pass

            cleared_watch_ids: set[str] = set()
            prev_cancelled_before_watch_clear: list[dict[str, Any]] | None = None
            if candidate_btih is not None:
                watch_gid = f"{MOTRIX_BTIH_WATCH_PREFIX}{candidate_btih}"
                cur_cancelled = list(self._state.get("cancelledPending") or [])
                kept_cancelled = [
                    c for c in cur_cancelled if str(c.get("pendingGid") or "") != watch_gid
                ]
                if len(kept_cancelled) != len(cur_cancelled):
                    prev_cancelled_before_watch_clear = cur_cancelled
                    cleared_watch_ids = {
                        str(c.get("id") or "")
                        for c in cur_cancelled
                        if str(c.get("pendingGid") or "") == watch_gid and str(c.get("id") or "")
                    }
                    self._state["cancelledPending"] = kept_cancelled

            try:
                norm_save_path, host_save_dir = self.sandbox.ensure_host_dir(norm_save_path)
                task["savePath"] = norm_save_path
                preexisting_entries, snapshot_complete = _snapshot_save_dir_entries(host_save_dir)

                existing_engine_gids = {
                    str(t.get("engineGid") or "")
                    for t in self._state["tasks"]
                    if str(t.get("engineGid") or "")
                }
                supports_corr = bool(getattr(self.driver, "supports_correlation_tag", False))
                corr_tag = f"xmhub-{secrets.token_hex(8)}" if supports_corr else ""
                pre_pending_gid = f"{PENDING_TAG_PREFIX}{corr_tag}" if supports_corr else ""
                if supports_corr:
                    prev_subs = list(self._state.get("pendingSubmissions") or [])
                    self._state["pendingSubmissions"] = [
                        *prev_subs,
                        {
                            "id": task_id,
                            "pendingGid": pre_pending_gid,
                            "savePath": norm_save_path,
                            "cancelledAt": int(self.wall_clock()),
                        },
                    ]
                    try:
                        self._persist_locked()
                    except Exception:
                        if prev_subs:
                            self._state["pendingSubmissions"] = prev_subs
                        else:
                            self._state.pop("pendingSubmissions", None)
                        raise

                try:
                    if supports_corr:
                        engine_gid = str(
                            self.driver.add_uri(
                                valid_uri,
                                host_save_dir,
                                inferred_name,
                                correlation_tag=corr_tag,
                            )
                            or ""
                        )
                    else:
                        engine_gid = str(self.driver.add_uri(valid_uri, host_save_dir, inferred_name) or "")
                except SecurityBoundaryError as add_exc:
                    _dl_log(
                        self.provider_id,
                        logging.WARNING,
                        "engine_rpc_failed",
                        op="add_uri",
                        task_id=task_id,
                        error_code=add_exc.code,
                    )
                    if supports_corr:
                        rem_subs = [
                            s for s in (self._state.get("pendingSubmissions") or []) if s.get("id") != task_id
                        ]
                        if rem_subs:
                            self._state["pendingSubmissions"] = rem_subs
                        else:
                            self._state.pop("pendingSubmissions", None)
                        if not getattr(add_exc, "add_rejected", False) and add_exc.code != "ENGINE_UNCONFIGURED":
                            self._enqueue_cancelled_pending_locked(
                                task_id=task_id,
                                pending_gid=pre_pending_gid,
                                norm_save_path=norm_save_path,
                            )
                        else:
                            try:
                                self._persist_locked()
                            except Exception:
                                self._needs_persist_flush = True
                    raise
                except Exception as add_exc:
                    _dl_log(
                        self.provider_id,
                        logging.WARNING,
                        "engine_rpc_failed",
                        op="add_uri",
                        task_id=task_id,
                        exc_type=type(add_exc).__name__,
                    )
                    if supports_corr:
                        rem_subs = [
                            s for s in (self._state.get("pendingSubmissions") or []) if s.get("id") != task_id
                        ]
                        if rem_subs:
                            self._state["pendingSubmissions"] = rem_subs
                        else:
                            self._state.pop("pendingSubmissions", None)
                        self._enqueue_cancelled_pending_locked(
                            task_id=task_id,
                            pending_gid=pre_pending_gid,
                            norm_save_path=norm_save_path,
                        )
                    raise

                if supports_corr:
                    rem_subs = [
                        s for s in (self._state.get("pendingSubmissions") or []) if s.get("id") != task_id
                    ]
                    if rem_subs:
                        self._state["pendingSubmissions"] = rem_subs
                    else:
                        self._state.pop("pendingSubmissions", None)

                engine_gid = engine_gid.strip()
                if not engine_gid:
                    if supports_corr:
                        self._enqueue_cancelled_pending_locked(
                            task_id=task_id,
                            pending_gid=pre_pending_gid,
                            norm_save_path=norm_save_path,
                        )
                    raise SecurityBoundaryError(
                        "ENGINE_RPC_ERROR",
                        "下载引擎未返回有效的任务标识",
                        int(HTTPStatus.BAD_GATEWAY),
                    )

                if not engine_gid.startswith(PENDING_TAG_PREFIX):
                    if engine_gid in existing_engine_gids:
                        if supports_corr:
                            try:
                                self._persist_locked()
                            except Exception:
                                self._needs_persist_flush = True
                        raise SecurityBoundaryError(
                            "DUPLICATE_DOWNLOAD_TASK",
                            "该下载任务已存在于引擎队列中，请勿重复添加",
                            int(HTTPStatus.CONFLICT),
                        )
                task["engineGid"] = engine_gid
                task["etaText"] = (
                    "引擎已接单 · 正在拉取远端种子元数据"
                    if engine_gid.startswith(PENDING_TAG_PREFIX)
                    else "正在建立连接…"
                )
                try:
                    self._save_task_snapshot_locked(task_id, preexisting_entries, snapshot_complete)
                    self._state["tasks"].insert(0, task)
                    self._persist_locked()
                    self._bump_task_mutation_locked(task_id)
                except Exception:
                    self._state["tasks"] = [t for t in self._state["tasks"] if t["id"] != task_id]
                    self._delete_task_artifacts_locked(task_id)
                    deleted_immediately = self._rollback_newly_added_engine_task_locked(
                        engine_gid, existing_engine_gids, task_id, norm_save_path
                    )
                    if supports_corr and deleted_immediately:
                        try:
                            self._persist_locked()
                        except Exception:
                            self._needs_persist_flush = True
                    raise
                if cleared_watch_ids:
                    self._purge_task_artifacts_locked(cleared_watch_ids)
                _dl_log(self.provider_id, logging.INFO, "download_task_created", task_id=task_id, kind=task.get("kind"))
                return self._public_task_view(task)
            except Exception:
                if prev_cancelled_before_watch_clear is not None:
                    self._state["cancelledPending"] = prev_cancelled_before_watch_clear
                    if supports_corr:
                        self._needs_persist_flush = True
                _rollback_created_save_dirs()
                raise

    def create_tasks_batch(self, *, source_uris: list[Any], save_path: str) -> dict[str, Any]:
        if not isinstance(source_uris, list) or len(source_uris) == 0:
            raise SecurityBoundaryError("INVALID_BATCH_SIZE", "批量下载链接列表不能为空", int(HTTPStatus.BAD_REQUEST))
        if len(source_uris) > MAX_BATCH_ITEMS:
            raise SecurityBoundaryError(
                "BATCH_LIMIT_EXCEEDED",
                f"单次最多支持批量添加 {MAX_BATCH_ITEMS} 条下载链接",
                int(HTTPStatus.BAD_REQUEST),
            )
        # Validate save_path upfront so forbidden paths fail immediately.
        self.sandbox.normalize_logical_and_host_path(save_path)
        results: list[dict[str, Any]] = []
        created_tasks: list[dict[str, Any]] = []
        for idx, raw_uri in enumerate(source_uris):
            uri_str = raw_uri if isinstance(raw_uri, str) else ""
            if not isinstance(raw_uri, str) or not raw_uri.strip():
                results.append(
                    {
                        "index": idx,
                        "sourceUri": uri_str,
                        "ok": False,
                        "error": "下载链接必须为非空字符串",
                        "errorCode": "INVALID_DOWNLOAD_URI",
                    }
                )
                continue
            try:
                task = self.create_task(source_uri=uri_str, save_path=save_path)
            except SecurityBoundaryError as exc:
                results.append(
                    {
                        "index": idx,
                        "sourceUri": uri_str.strip(),
                        "ok": False,
                        "error": exc.message,
                        "errorCode": exc.code,
                    }
                )
            else:
                created_tasks.append(task)
                results.append({"index": idx, "sourceUri": uri_str.strip(), "ok": True, "task": task})
        return {
            "ok": True,
            "createdCount": len(created_tasks),
            "failedCount": len(results) - len(created_tasks),
            "tasks": created_tasks,
            "results": results,
        }

    def _create_single_torrent_task(
        self,
        *,
        torrent_bytes: bytes,
        filename: str,
        save_path: str,
        fallback_index: int = 1,
    ) -> dict[str, Any]:
        info_hash, embedded_name = _parse_torrent_metadata(torrent_bytes, resolve_dns=True)
        norm_save_path, host_save_dir = self.sandbox.normalize_logical_and_host_path(save_path)
        safe_filename = _sanitize_torrent_filename(filename, fallback_index=fallback_index)
        stem_fallback = safe_filename[:-8] if safe_filename.lower().endswith(".torrent") else safe_filename
        inferred_name = _sanitize_inferred_name(embedded_name or stem_fallback, fallback_index)
        synthetic_uri = f"magnet:?xt=urn:btih:{info_hash}" if info_hash else ""

        add_torrent_fn = getattr(self.driver, "add_torrent", None)
        if not callable(add_torrent_fn):
            raise SecurityBoundaryError(
                "ENGINE_UNSUPPORTED",
                "当前下载引擎驱动不支持上传 .torrent 种子文件",
                int(HTTPStatus.NOT_IMPLEMENTED),
            )

        with self._lock:
            self._reconcile_live_tasks_locked(poll_cancelled=False)
            if info_hash is not None:
                for existing in self._state["tasks"]:
                    existing_gid = str(existing.get("engineGid") or "").lower()
                    existing_btih = _extract_btih_hex(str(existing.get("sourceUri") or ""))
                    if existing_gid == info_hash or existing_btih == info_hash:
                        raise SecurityBoundaryError(
                            "DUPLICATE_DOWNLOAD_TASK",
                            "相同的种子任务已在下载队列中，请勿重复添加",
                            int(HTTPStatus.CONFLICT),
                        )

            self._check_cancel_capacity_locked()
            preexisting_target = _snapshot_preexisting_target(host_save_dir / inferred_name)
            created_at_ns = time.time_ns()
            prefix = "qb" if self.provider_id == "qbittorrent" else "mx"
            task_id = f"{prefix}-task-{secrets.token_hex(6)}"
            peers_default = (
                "正在检索 DHT 与 Tracker 节点"
                if self.provider_id == "qbittorrent"
                else "Motrix Server 多通道握手中"
            )
            task = {
                "id": task_id,
                "engineGid": f"{PENDING_TAG_PREFIX}{'0' * 40}",
                "name": inferred_name,
                "sourceUri": synthetic_uri,
                "sizeText": "待解析",
                "expectedBytes": 0,
                "totalBytes": 0,
                "downloadedBytes": 0,
                "downloadedSizeText": "0 B",
                "createdAtNs": created_at_ns,
                "preexistingTarget": preexisting_target,
                "downloadSpeedText": "0 B/s",
                "uploadSpeedText": "0 B/s",
                "etaText": "种子文件已提交 · 正在连接节点",
                "percent": 0,
                "serverConfirmedCompleted": False,
                "status": "transferring",
                "category": "downloading",
                "engineStatus": "",
                "savePath": norm_save_path,
                "peersText": peers_default,
            }
            projected_state = {**self._state, "tasks": [task, *self._state["tasks"]]}
            projected_encoded = (
                json.dumps(projected_state, ensure_ascii=False, separators=(",", ":")) + "\n"
            ).encode("utf-8")
            if len(projected_encoded) > MAX_DOWNLOAD_STATE_BYTES:
                raise SecurityBoundaryError(
                    "STATE_CAPACITY_EXCEEDED",
                    "下载任务状态超出单文件安全存储上限，请先清理历史任务",
                    int(HTTPStatus.CONFLICT),
                )

            self.sandbox.ensure_pool_ready()
            _, pre_host_target = self.sandbox.normalize_logical_and_host_path(norm_save_path)
            rel_save_segs = pre_host_target.relative_to(self.sandbox.data_root).parts
            probe_dir = self.sandbox.data_root
            created_save_dirs: list[Path] = []
            for seg in rel_save_segs:
                probe_dir = probe_dir / seg
                if not probe_dir.exists() and not probe_dir.is_symlink():
                    created_save_dirs.append(probe_dir)

            def _rollback_created_save_dirs() -> None:
                for created_dir in reversed(created_save_dirs):
                    try:
                        if not created_dir.is_symlink():
                            created_dir.rmdir()
                    except OSError:
                        pass

            try:
                norm_save_path, host_save_dir = self.sandbox.ensure_host_dir(norm_save_path)
                task["savePath"] = norm_save_path
                preexisting_entries, snapshot_complete = _snapshot_save_dir_entries(host_save_dir)
                existing_engine_gids = {
                    str(t.get("engineGid") or "")
                    for t in self._state["tasks"]
                    if str(t.get("engineGid") or "")
                }
                supports_corr = bool(getattr(self.driver, "supports_correlation_tag", False))
                corr_tag = f"xmhub-{secrets.token_hex(8)}" if supports_corr else ""
                pre_pending_gid = f"{PENDING_TAG_PREFIX}{corr_tag}" if supports_corr else ""
                if supports_corr:
                    prev_subs = list(self._state.get("pendingSubmissions") or [])
                    self._state["pendingSubmissions"] = [
                        *prev_subs,
                        {
                            "id": task_id,
                            "pendingGid": pre_pending_gid,
                            "savePath": norm_save_path,
                            "cancelledAt": int(self.wall_clock()),
                        },
                    ]
                    try:
                        self._persist_locked()
                    except Exception:
                        if prev_subs:
                            self._state["pendingSubmissions"] = prev_subs
                        else:
                            self._state.pop("pendingSubmissions", None)
                        raise

                try:
                    if supports_corr:
                        engine_gid = str(
                            add_torrent_fn(
                                torrent_bytes,
                                safe_filename,
                                host_save_dir,
                                inferred_name,
                                correlation_tag=corr_tag,
                                info_hash=info_hash,
                            )
                            or ""
                        )
                    else:
                        engine_gid = str(
                            add_torrent_fn(torrent_bytes, safe_filename, host_save_dir, inferred_name) or ""
                        )
                except SecurityBoundaryError as add_exc:
                    _dl_log(
                        self.provider_id,
                        logging.WARNING,
                        "engine_rpc_failed",
                        op="add_torrent",
                        task_id=task_id,
                        error_code=add_exc.code,
                    )
                    if supports_corr:
                        rem_subs = [
                            s for s in (self._state.get("pendingSubmissions") or []) if s.get("id") != task_id
                        ]
                        if rem_subs:
                            self._state["pendingSubmissions"] = rem_subs
                        else:
                            self._state.pop("pendingSubmissions", None)
                        if not getattr(add_exc, "add_rejected", False) and add_exc.code != "ENGINE_UNCONFIGURED":
                            self._enqueue_cancelled_pending_locked(
                                task_id=task_id,
                                pending_gid=pre_pending_gid,
                                norm_save_path=norm_save_path,
                            )
                        else:
                            try:
                                self._persist_locked()
                            except Exception:
                                self._needs_persist_flush = True
                    raise
                except Exception as add_exc:
                    _dl_log(
                        self.provider_id,
                        logging.WARNING,
                        "engine_rpc_failed",
                        op="add_torrent",
                        task_id=task_id,
                        exc_type=type(add_exc).__name__,
                    )
                    if supports_corr:
                        rem_subs = [
                            s for s in (self._state.get("pendingSubmissions") or []) if s.get("id") != task_id
                        ]
                        if rem_subs:
                            self._state["pendingSubmissions"] = rem_subs
                        else:
                            self._state.pop("pendingSubmissions", None)
                        self._enqueue_cancelled_pending_locked(
                            task_id=task_id,
                            pending_gid=pre_pending_gid,
                            norm_save_path=norm_save_path,
                        )
                    raise

                if supports_corr:
                    rem_subs = [
                        s for s in (self._state.get("pendingSubmissions") or []) if s.get("id") != task_id
                    ]
                    if rem_subs:
                        self._state["pendingSubmissions"] = rem_subs
                    else:
                        self._state.pop("pendingSubmissions", None)

                engine_gid = engine_gid.strip()
                if not engine_gid:
                    if supports_corr:
                        self._enqueue_cancelled_pending_locked(
                            task_id=task_id,
                            pending_gid=pre_pending_gid,
                            norm_save_path=norm_save_path,
                        )
                    raise SecurityBoundaryError(
                        "ENGINE_RPC_ERROR",
                        "下载引擎未返回有效的种子任务标识",
                        int(HTTPStatus.BAD_GATEWAY),
                    )
                if not engine_gid.startswith(PENDING_TAG_PREFIX) and engine_gid in existing_engine_gids:
                    if supports_corr:
                        try:
                            self._persist_locked()
                        except Exception:
                            self._needs_persist_flush = True
                    raise SecurityBoundaryError(
                        "DUPLICATE_DOWNLOAD_TASK",
                        "该种子任务已存在于引擎队列中，请勿重复添加",
                        int(HTTPStatus.CONFLICT),
                    )
                task["engineGid"] = engine_gid
                task["etaText"] = (
                    "引擎已接单 · 正在解析种子文件"
                    if engine_gid.startswith(PENDING_TAG_PREFIX)
                    else "正在建立连接…"
                )
                try:
                    self._save_task_snapshot_locked(task_id, preexisting_entries, snapshot_complete)
                    self._state["tasks"].insert(0, task)
                    self._persist_locked()
                except Exception:
                    self._state["tasks"] = [t for t in self._state["tasks"] if t["id"] != task_id]
                    self._delete_task_artifacts_locked(task_id)
                    deleted_immediately = self._rollback_newly_added_engine_task_locked(
                        engine_gid, existing_engine_gids, task_id, norm_save_path
                    )
                    if supports_corr and deleted_immediately:
                        try:
                            self._persist_locked()
                        except Exception:
                            self._needs_persist_flush = True
                    raise
                _dl_log(self.provider_id, logging.INFO, "download_torrent_task_created", task_id=task_id)
                return self._public_task_view(task)
            except Exception:
                _rollback_created_save_dirs()
                raise

    def create_torrent_tasks(self, *, torrents: list[Any], save_path: str) -> dict[str, Any]:
        if not isinstance(torrents, list) or len(torrents) == 0:
            raise SecurityBoundaryError("INVALID_BATCH_SIZE", "请至少上传一个 .torrent 种子文件", int(HTTPStatus.BAD_REQUEST))
        if len(torrents) > MAX_BATCH_ITEMS:
            raise SecurityBoundaryError(
                "BATCH_LIMIT_EXCEEDED",
                f"单次最多支持上传 {MAX_BATCH_ITEMS} 个 .torrent 种子文件",
                int(HTTPStatus.BAD_REQUEST),
            )
        self.sandbox.normalize_logical_and_host_path(save_path)
        max_b64_len = (MAX_TORRENT_FILE_BYTES * 4 // 3) + 16
        results: list[dict[str, Any]] = []
        created_tasks: list[dict[str, Any]] = []
        for idx, item in enumerate(torrents):
            if not isinstance(item, dict):
                results.append(
                    {
                        "index": idx,
                        "filename": "",
                        "ok": False,
                        "error": "种子文件条目格式无效",
                        "errorCode": "INVALID_TORRENT_FILE",
                    }
                )
                continue
            raw_fname = item.get("filename")
            fname = str(raw_fname).strip() if isinstance(raw_fname, str) else ""
            raw_b64 = item.get("contentBase64")
            if not isinstance(raw_b64, str) or not raw_b64.strip():
                results.append(
                    {
                        "index": idx,
                        "filename": fname,
                        "ok": False,
                        "error": "缺少种子文件 Base64 内容",
                        "errorCode": "INVALID_TORRENT_FILE",
                    }
                )
                continue
            compact_b64 = "".join(raw_b64.split())
            if len(compact_b64) > max_b64_len:
                results.append(
                    {
                        "index": idx,
                        "filename": fname,
                        "ok": False,
                        "error": "单个 .torrent 文件超出 2 MiB 大小限制",
                        "errorCode": "TORRENT_TOO_LARGE",
                    }
                )
                continue
            try:
                torrent_bytes = base64.b64decode(compact_b64, validate=True)
            except Exception:
                results.append(
                    {
                        "index": idx,
                        "filename": fname,
                        "ok": False,
                        "error": "种子文件 Base64 编码无效",
                        "errorCode": "INVALID_TORRENT_FILE",
                    }
                )
                continue
            try:
                task = self._create_single_torrent_task(
                    torrent_bytes=torrent_bytes,
                    filename=fname,
                    save_path=save_path,
                    fallback_index=idx + 1,
                )
            except SecurityBoundaryError as exc:
                results.append(
                    {
                        "index": idx,
                        "filename": fname,
                        "ok": False,
                        "error": exc.message,
                        "errorCode": exc.code,
                    }
                )
            else:
                created_tasks.append(task)
                results.append({"index": idx, "filename": fname, "ok": True, "task": task})
        return {
            "ok": True,
            "createdCount": len(created_tasks),
            "failedCount": len(results) - len(created_tasks),
            "tasks": created_tasks,
            "results": results,
        }

    def report_engine_progress(
        self,
        *,
        task_id: str,
        percent: int,
        size_text: str | None = None,
        expected_bytes: int | None = None,
        download_speed_text: str = "0 B/s",
        upload_speed_text: str = "0 B/s",
    ) -> dict[str, Any]:
        with self._lock:
            task = next((t for t in self._state["tasks"] if t["id"] == task_id), None)
            if task is None:
                raise SecurityBoundaryError("TASK_NOT_FOUND", "下载任务不存在", int(HTTPStatus.NOT_FOUND))
            prev_task = copy.deepcopy(task)
            clamped = max(0, min(100, int(percent)))
            task["percent"] = clamped
            if size_text is not None:
                task["sizeText"] = size_text
            if expected_bytes is not None:
                task["expectedBytes"] = max(0, int(expected_bytes))
                task["totalBytes"] = max(0, int(expected_bytes))
            eff_total = max(0, _safe_int(task.get("totalBytes"), _safe_int(task.get("expectedBytes"), 0)))
            if eff_total > 0:
                dl_bytes = eff_total if clamped >= 100 else int(round((clamped / 100.0) * eff_total))
                task["downloadedBytes"] = dl_bytes
                task["downloadedSizeText"] = _format_bytes_compact(dl_bytes)
            task["downloadSpeedText"] = download_speed_text
            task["uploadSpeedText"] = upload_speed_text
            if clamped >= 100:
                # Type B contract: 100% downloaded enters `confirming` until disk payload is verified!
                task["serverConfirmedCompleted"] = False
                task["status"] = "confirming"
                task["category"] = "downloading"
                task["etaText"] = "分片接收完成 · 正在执行落盘完整性校验"
            else:
                task["serverConfirmedCompleted"] = False
                task["status"] = "transferring"
                task["category"] = "downloading"
                task["etaText"] = "传输中"
            try:
                self._persist_locked()
                self._bump_task_mutation_locked(task_id)
            except Exception:
                task.clear()
                task.update(prev_task)
                raise
            return self._public_task_view(task)

    @staticmethod
    def _pending_source_hashes(tasks: list[dict[str, Any]]) -> set[str | None]:
        return {_extract_btih_hex(str(t.get("sourceUri") or "")) for t in tasks
                if str(t.get("engineGid") or "").startswith(PENDING_TAG_PREFIX)}

    def _cleanup_file_plan(
        self, task: dict[str, Any], pre_delete_manifest: dict[str, Any], save_root: Path, verified_files_raw: list,
    ) -> tuple[list[tuple[Path, bool, bool]], dict[Path, bool]]:
        confirmed_done = bool(task.get("serverConfirmedCompleted"))
        engine_done = bool(pre_delete_manifest.get("engineCompleted"))
        # Collect (candidate_path, task_wrote_hint, is_temp_sidecar) strictly inside `save_root`
        delete_plan: list[tuple[Path, bool, bool]] = []
        manifest_files_raw = list(pre_delete_manifest.get("files") or [])

        manifest_disk_paths: list[str] = []
        raw_dps = pre_delete_manifest.get("diskPaths")
        if isinstance(raw_dps, list):
            for dp_val in raw_dps:
                if isinstance(dp_val, str) and dp_val.strip() and dp_val not in manifest_disk_paths:
                    manifest_disk_paths.append(dp_val)
        raw_dp_single = pre_delete_manifest.get("diskPath")
        if isinstance(raw_dp_single, str) and raw_dp_single.strip() and raw_dp_single not in manifest_disk_paths:
            manifest_disk_paths.append(raw_dp_single)

        manifest_info_hash = ""
        raw_ih = pre_delete_manifest.get("infoHash")
        if isinstance(raw_ih, str) and raw_ih.strip():
            manifest_info_hash = raw_ih.strip().lower()
        if not manifest_info_hash:
            manifest_info_hash = _extract_btih_hex(str(task.get("sourceUri") or "")) or ""

        def _append_temp_variants(path: Path, eligible: bool = True) -> None:
            if not path.name:
                return
            if self.provider_id == "motrix":
                suffixes = (".aria2",) if path.name.endswith(".motrix") else (".aria2", ".motrix", ".motrix.aria2")
            else:
                suffixes = () if path.name.endswith(".!qB") else (".!qB",)
            delete_plan.extend((path.with_name(path.name + ext), eligible, True) for ext in suffixes)

        if (
            not confirmed_done
            and not engine_done
            and not pre_delete_manifest.get("stopConfirmed")
            and not manifest_files_raw
            and not verified_files_raw
            and not manifest_disk_paths
        ):
            raw_tname = str(task.get("name") or "").strip()
            if raw_tname and "\x00" not in raw_tname and raw_tname not in (".", ".."):
                _append_temp_variants(save_root / raw_tname)

        protected_payloads: dict[Path, bool] = {}  # True = unknown progress, False = known complete
        if not confirmed_done:
            for f_entry in manifest_files_raw:
                if not isinstance(f_entry, dict):
                    continue
                raw_f_val = f_entry.get("path") if f_entry.get("path") is not None else f_entry.get("relPath")
                raw_f = str(raw_f_val) if raw_f_val is not None else ""
                if not raw_f or not raw_f.strip() or "\x00" in raw_f:
                    continue
                raw_p = Path(raw_f)
                cand = raw_p if raw_p.is_absolute() else (save_root / raw_p)
                f_done_b = _safe_int(f_entry.get("completedBytes"), 0)
                f_prog = _safe_finite_float(f_entry.get("progress"), 0.0, lo=0.0, hi=1.0)
                is_temp_file = not engine_done and cand.name.endswith((".motrix", ".aria2", ".!qB"))
                wrote_hint = engine_done or f_done_b > 0 or f_prog > 0.0 or is_temp_file
                incomplete = _cleanup_incomplete(f_entry)
                if incomplete is not True:
                    protected_payloads[cand] = protected_payloads.get(cand, True) and incomplete is None
                    if incomplete is None:
                        delete_plan.append((cand, False, False))  # count only if present and not pre-existing
                    continue
                delete_plan.append((cand, wrote_hint, False))
                _append_temp_variants(cand)

            for raw_dp in manifest_disk_paths:
                if "\x00" in raw_dp:
                    continue
                dp_raw_p = Path(raw_dp)
                dp_cand = dp_raw_p if dp_raw_p.is_absolute() else (save_root / dp_raw_p)
                if not dp_cand.is_relative_to(save_root) or ".." in dp_cand.parts or dp_cand == save_root:
                    continue
                try:
                    mode = dp_cand.lstat().st_mode if dp_cand.parent.resolve() == dp_cand.parent else 0
                except (OSError, RuntimeError):
                    mode = 0
                # Reserve even the absent variants: a later type change must not grant ownership.
                if dp_cand.name.endswith((".motrix", ".aria2", ".!qB")):
                    delete_plan.append((dp_cand, stat.S_ISREG(mode), True))
                if not engine_done:
                    _append_temp_variants(dp_cand, stat.S_ISREG(mode))
                if manifest_info_hash:
                    for ext in (".torrent", ".torrent.aria2"):
                        delete_plan.append((dp_cand / (manifest_info_hash + ext), stat.S_ISDIR(mode), True))
            if manifest_info_hash:
                if self.provider_id == "motrix":
                    delete_plan.append((save_root / f"{manifest_info_hash}.torrent", True, True))
                    delete_plan.append((save_root / f"{manifest_info_hash}.torrent.aria2", True, True))
                else:
                    delete_plan.append((save_root / f".{manifest_info_hash}.parts", True, True))

        for rel_verified in verified_files_raw:
            rel_p = Path(str(rel_verified))
            if not rel_p.is_absolute() and ".." not in rel_p.parts and rel_p.parts:
                cand_v = save_root / rel_p
                delete_plan.append((cand_v, True, False))

        return delete_plan, protected_payloads

    def _cancel_manifest(self, task: dict[str, Any], gid: str) -> dict[str, Any]:
        """Capture scope while the engine still has a record, never on deferred unlink."""
        return self._capture_cancel_manifest(task, self._stopped_cancel_state(gid))

    def _stopped_cancel_state(self, gid: str, doc: dict[str, Any] | None = None) -> dict[str, Any]:
        if doc is None:
            doc = self.driver.query_task_completion(gid)
        idle = {"paused", "stopped", "pauseddl", "stoppeddl", "pausedup", "stoppedup",
                "error", "missingfiles", "completed", "failed"}
        def needs_stop(state: dict[str, Any]) -> bool:
            return not (state.get("engineMissing") or state.get("engineCompleted")
                        or str(state.get("status")).lower() in idle)

        if needs_stop(doc):
            try:
                self.driver.apply_action(gid, "pause")
                doc = self.driver.query_task_completion(gid)
            except Exception as exc:
                if _is_engine_unreachable_exc(exc):
                    raise
                raise SecurityBoundaryError("DELETE_SCOPE_CHANGED", "无法确认引擎已停写，请等待引擎停止后重试", 409) from exc
            if needs_stop(doc):
                raise SecurityBoundaryError("DELETE_SCOPE_CHANGED", "引擎尚未确认停写，请等待引擎停止后重试", 409)
        return doc

    def _capture_cancel_manifest(self, task: dict[str, Any], doc: dict[str, Any]) -> dict[str, Any]:
        doc = dict(doc)
        if "unselectedPaths" in doc:
            doc["files"] = _cleanup_manifest_rows(doc)
            del doc["unselectedPaths"]
        if doc.get("engineMissing"):
            return {**doc, "cleanupStats": {}}
        try:
            self.sandbox.ensure_pool_ready()
            _, root = self.sandbox.normalize_logical_and_host_path(task["savePath"])
        except (OSError, SecurityBoundaryError):
            doc["cleanupStats"] = None
            return doc
        captured = {}
        candidates, protected = self._cleanup_file_plan(task, doc, root, [])
        for path, wrote_hint, is_sidecar in candidates:
            try:
                rel = path.relative_to(root)
                if not rel.parts or ".." in rel.parts or path in protected:
                    continue
                key = rel.as_posix()
                if captured.get(key) is not None:
                    continue
                captured[key] = None
                if (not is_sidecar or wrote_hint) and path.parent.resolve() == path.parent:
                    st = path.lstat()
                    if stat.S_ISREG(st.st_mode):
                        captured[key] = _cleanup_identity(st)
            except (ValueError, OSError, RuntimeError):
                continue
        doc["cleanupStats"] = captured
        return doc

    def _cleanup_task_files_locked(self, task: dict[str, Any], pre_delete_manifest: dict[str, Any]) -> int | None:
        """Number of unverifiable files retained, or None when disk cleanup must be retried."""
        cur_task_id = str(task.get("id") or "")
        try:
            self.sandbox.ensure_pool_ready()
        except SecurityBoundaryError as exc:
            _dl_log(self.provider_id, logging.WARNING, "task_file_cleanup_failed", task_id=cur_task_id, reason=exc.code)
            return None
        try:
            _, host_save_dir = self.sandbox.normalize_logical_and_host_path(task["savePath"])
        except SecurityBoundaryError as exc:
            if exc.code == "SYMLINK_ESCAPE_DENIED":
                return 0
            _dl_log(self.provider_id, logging.WARNING, "task_file_cleanup_failed", task_id=cur_task_id, reason=exc.code)
            return None
        try:
            lst_save_dir = os.lstat(host_save_dir)
        except (FileNotFoundError, NotADirectoryError):
            return 0
        except OSError as exc:
            _dl_log(self.provider_id, logging.WARNING, "task_file_cleanup_failed", task_id=cur_task_id, exc_type=type(exc).__name__)
            return None
        if stat.S_ISLNK(lst_save_dir.st_mode) or not stat.S_ISDIR(lst_save_dir.st_mode):
            return 0
        try:
            save_root = host_save_dir.resolve()
        except OSError:
            return None
        created_at_ns = int(task.get("createdAtNs") or 0)
        preexisting = task.get("preexistingTarget")
        preexisting_map, snapshot_complete = self._load_task_snapshot_locked(task)
        confirmed_done = bool(task.get("serverConfirmedCompleted"))
        engine_done = bool(pre_delete_manifest.get("engineCompleted"))
        if engine_done and not confirmed_done:
            # A deferred cancellation may learn the transfer finished only after
            # the record was removed. Its temporary-file consent is not permission
            # to unlink a finished payload. Leave it (and any sidecars) in place.
            return 0

        own_sidecar_ext = ".!qB" if self.provider_id == "qbittorrent" else ".aria2"

        def _norm_host_leaf(p: Path) -> str:
            return os.path.normcase(str(p.parent.resolve(strict=False) / p.name))

        sibling_protected_paths, has_overlapping_unknown_sibling = self._collect_sibling_protected_paths_locked(
            save_root=save_root,
            exclude_task_id=cur_task_id,
        )

        verified_stats_raw, _ = self._load_task_verified_manifest_locked(task)
        verified_files = list(verified_stats_raw) or list(task.get("verifiedFiles") or [])
        delete_plan, protected_payloads = self._cleanup_file_plan(task, pre_delete_manifest, save_root, verified_files)
        explicit_payloads = set(protected_payloads) | {p for p, _, sidecar in delete_plan if not sidecar}
        captured = pre_delete_manifest.get("cleanupStats") or {}
        seen_resolved: set[Path] = set()
        touched_dirs: set[Path] = set()
        had_unlink_error = False
        unverified_files = 0
        for candidate_file, wrote_hint, _is_sidecar in delete_plan:
            if _is_sidecar and (not wrote_hint or candidate_file in explicit_payloads):
                continue
            try:
                cand_parent = candidate_file.parent
                rel_parent = cand_parent.relative_to(save_root)
                if ".." in rel_parent.parts:
                    continue
                # Ensure no symlink ancestor between `save_root` and `candidate_file`
                walk_dir = save_root
                symlink_ancestor = False
                for seg in rel_parent.parts:
                    walk_dir = walk_dir / seg
                    if walk_dir.is_symlink():
                        symlink_ancestor = True
                        break
                if symlink_ancestor:
                    continue

                target_file = walk_dir / candidate_file.name
                if target_file in seen_resolved:
                    continue
                seen_resolved.add(target_file)

                lst = os.lstat(target_file)
                if not stat.S_ISREG(lst.st_mode) or stat.S_ISLNK(lst.st_mode):
                    continue

                rel_target_posix = target_file.relative_to(save_root).as_posix()
                if _norm_host_leaf(target_file) in sibling_protected_paths:
                    continue
                # Never delete ANY unmodified pre-existing file OR sidecar (.!qB/.aria2)
                # that existed before task creation, even after confirmed_done=True!
                if _is_unmodified_preexisting_entry(
                    rel_target_posix,
                    lst,
                    preexisting_entries=preexisting_map,
                    snapshot_complete=snapshot_complete,
                    legacy_preexisting_target=preexisting if isinstance(preexisting, dict) else None,
                    task_name=str(task.get("name") or ""),
                    created_at_ns=created_at_ns,
                ):
                    continue
                if target_file in protected_payloads:
                    unverified_files += int(protected_payloads[target_file])
                    continue
                if not _is_sidecar and not confirmed_done:
                    # The snapshot is a boundary on our knowledge, not proof
                    # of ownership when it is absent or incomplete.
                    if not snapshot_complete and rel_target_posix not in verified_stats_raw:
                        unverified_files += 1
                        continue
                    if not wrote_hint:
                        # Engines can create empty placeholders before reporting
                        # progress. Retain ordinary payloads, but clean a known
                        # new empty placeholder with corroborating sidecar evidence.
                        sidecar = target_file.with_name(target_file.name + own_sidecar_ext)
                        try:
                            control = os.lstat(sidecar)
                        except OSError:
                            unverified_files += 1
                            continue
                        if (sidecar in explicit_payloads or _norm_host_leaf(sidecar) in sibling_protected_paths
                                or not snapshot_complete or rel_target_posix in preexisting_map
                                or lst.st_size != 0 or not stat.S_ISREG(control.st_mode)
                                or captured.get(sidecar.relative_to(save_root).as_posix()) != _cleanup_identity(control)):
                            unverified_files += 1
                            continue
                if confirmed_done and not _is_sidecar:
                    rec_stat = verified_stats_raw.get(rel_target_posix)
                    if not isinstance(rec_stat, list) or len(rec_stat) != 3:
                        unverified_files += 1
                        continue
                    try:
                        expected_vec = [int(rec_stat[0]), int(rec_stat[1]), int(rec_stat[2])]
                    except (TypeError, ValueError):
                        unverified_files += 1
                        continue
                    if [int(lst.st_size), int(lst.st_mtime_ns), int(lst.st_ino)] != expected_vec:
                        unverified_files += 1
                        continue

                if has_overlapping_unknown_sibling:
                    had_unlink_error = True
                    break

                try:
                    if not confirmed_done and captured.get(rel_target_posix) != _cleanup_identity(target_file.lstat()):
                        unverified_files += 1
                        continue
                    target_file.unlink(missing_ok=True)
                except OSError:
                    had_unlink_error = True
                    continue
                if walk_dir != save_root:
                    touched_dirs.add(walk_dir)
            except (FileNotFoundError, NotADirectoryError, ValueError):
                pass
            except OSError:
                had_unlink_error = True

        if unverified_files:
            _dl_log(self.provider_id, logging.INFO, "task_cleanup_unverified_files_kept",
                    task_id=cur_task_id, count=unverified_files)
        # Best-effort prune empty task subdirectories under `save_root` (deepest first)
        for sub_dir in sorted(touched_dirs, key=lambda p: len(p.parts), reverse=True):
            cur = sub_dir
            while cur != save_root:
                try:
                    cur.rmdir()
                except OSError:
                    break
                cur = cur.parent
        return None if had_unlink_error else unverified_files

    def _collect_sibling_protected_paths_locked(
        self,
        *,
        save_root: Path,
        exclude_task_id: str = "",
    ) -> tuple[set[str], bool]:
        own_sidecar_ext = ".!qB" if self.provider_id == "qbittorrent" else ".aria2"

        def _norm_host_leaf(p: Path) -> str:
            return os.path.normcase(str(p.parent.resolve(strict=False) / p.name))

        sibling_protected_paths: set[str] = set()
        has_overlapping_unknown_sibling = False
        for other in self._state.get("tasks") or []:
            if not isinstance(other, dict):
                continue
            if exclude_task_id and str(other.get("id") or "") == exclude_task_id:
                continue
            try:
                _, other_host_dir = self.sandbox.normalize_logical_and_host_path(
                    str(other.get("savePath") or "")
                )
                other_save_root = other_host_dir.resolve(strict=False)
            except Exception:
                continue
            if not _host_dirs_overlap(save_root, other_save_root):
                continue
            if bool(other.get("serverConfirmedCompleted")):
                verified_stats, excluded = self._load_task_verified_manifest_locked(other)
                other_verified = [*(verified_stats or other.get("verifiedFiles") or []), *excluded]
                if other_verified:
                    for rel_ov in other_verified:
                        rel_op = Path(str(rel_ov))
                        if not rel_op.is_absolute() and ".." not in rel_op.parts and rel_op.parts:
                            try:
                                sibling_protected_paths.add(_norm_host_leaf(other_save_root / rel_op))
                            except Exception:
                                pass
                else:
                    raw_other_name = other.get("name")
                    other_name = str(raw_other_name) if raw_other_name is not None else ""
                    if other_name and other_name.strip() and "\x00" not in other_name:
                        try:
                            sibling_protected_paths.add(_norm_host_leaf(other_save_root / other_name))
                        except Exception:
                            pass
                if not other.get("needsLiveExclusions"):
                    continue
            raw_other_name = other.get("name")
            other_name = str(raw_other_name) if raw_other_name is not None else ""
            if other_name and other_name.strip() and "\x00" not in other_name and other_name not in (".", ".."):
                oname_cand = other_save_root / other_name
                sibling_protected_paths.add(_norm_host_leaf(oname_cand))
                sibling_protected_paths.add(
                    _norm_host_leaf(oname_cand.with_name(f"{oname_cand.name}{own_sidecar_ext}"))
                )
                if self.provider_id == "motrix":
                    sibling_protected_paths.add(
                        _norm_host_leaf(oname_cand.with_name(f"{oname_cand.name}.motrix"))
                    )
                    sibling_protected_paths.add(
                        _norm_host_leaf(oname_cand.with_name(f"{oname_cand.name}.motrix.aria2"))
                    )
            other_gid = str(other.get("engineGid") or "")
            if not other_gid or other_gid.startswith(PENDING_TAG_PREFIX):
                has_overlapping_unknown_sibling = True
                continue
            try:
                other_manifest = self.driver.query_task_completion(other_gid)
            except Exception:
                has_overlapping_unknown_sibling = True
                continue
            other_rows = _cleanup_manifest_rows(other_manifest) if isinstance(other_manifest, dict) else []
            if not other_rows:
                has_overlapping_unknown_sibling = True
                continue
            for of_entry in other_rows:
                if not isinstance(of_entry, dict):
                    continue
                for key_name in ("path", "relPath"):
                    raw_oval = of_entry.get(key_name)
                    oraw = str(raw_oval) if raw_oval is not None else ""
                    if not oraw or not oraw.strip() or "\x00" in oraw:
                        continue
                    op = Path(oraw)
                    ocand = op if op.is_absolute() else (other_save_root / op)
                    try:
                        sibling_protected_paths.add(_norm_host_leaf(ocand))
                        sibling_protected_paths.add(
                            _norm_host_leaf(ocand.with_name(f"{ocand.name}{own_sidecar_ext}"))
                        )
                        if self.provider_id == "motrix":
                            sibling_protected_paths.add(
                                _norm_host_leaf(ocand.with_name(f"{ocand.name}.motrix"))
                            )
                            sibling_protected_paths.add(
                                _norm_host_leaf(ocand.with_name(f"{ocand.name}.motrix.aria2"))
                            )
                    except Exception:
                        pass
            if self.provider_id == "motrix":
                raw_odps: list[Any] = []
                if isinstance(other_manifest.get("diskPaths"), list):
                    raw_odps.extend(other_manifest["diskPaths"])
                if other_manifest.get("diskPath"):
                    raw_odps.append(other_manifest["diskPath"])
                for raw_odp in raw_odps:
                    odp_s = raw_odp if isinstance(raw_odp, str) else ""
                    if not odp_s or "\x00" in odp_s:
                        continue
                    odp_p = Path(odp_s)
                    odp_cand = odp_p if odp_p.is_absolute() else (other_save_root / odp_p)
                    try:
                        sibling_protected_paths.add(_norm_host_leaf(odp_cand))
                        sibling_protected_paths.add(
                            _norm_host_leaf(odp_cand.with_name(f"{odp_cand.name}.aria2"))
                        )
                    except Exception:
                        pass
            else:
                other_ih = str(other_manifest.get("infoHash") or "").strip().lower()
                if not other_ih and re.fullmatch(r"[0-9a-fA-F]{40}", other_gid):
                    other_ih = other_gid.lower()
                if other_ih:
                    try:
                        sibling_protected_paths.add(_norm_host_leaf(other_save_root / f".{other_ih}.parts"))
                    except Exception:
                        pass
        return sibling_protected_paths, has_overlapping_unknown_sibling

    def _detect_orphan_engine_tasks_locked(
        self,
        *,
        raise_on_error: bool = False,
        prefetched_tasks: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        if prefetched_tasks is not None:
            listed = prefetched_tasks
        else:
            list_tasks = getattr(self.driver, "list_engine_tasks", None)
            if not callable(list_tasks):
                return []
            try:
                listed = list_tasks()
            except Exception:
                if raise_on_error:
                    raise
                return []
        if not isinstance(listed, list):
            return []

        tracked_gids = {
            str(t.get("engineGid") or "").strip()
            for t in (self._state.get("tasks") or [])
            if isinstance(t, dict) and str(t.get("engineGid") or "").strip()
        }
        tracked_btihs = {
            h
            for h in (
                _extract_btih_hex(str(t.get("sourceUri") or ""))
                for t in (self._state.get("tasks") or [])
                if isinstance(t, dict)
            )
            if h
        }
        orphans: list[dict[str, Any]] = []
        for item in listed:
            if not isinstance(item, dict):
                continue
            tid = str(item.get("id") or "").strip()
            if not tid or tid in tracked_gids:
                continue
            status_val = str(item.get("status") or "").strip().lower()
            if status_val == "removed":
                continue
            ih = str(item.get("infoHash") or "").strip().lower()
            if ih and ih in tracked_btihs:
                continue
            t_type = str(item.get("type") or "").strip().lower()
            raw_name = item.get("finalName") or item.get("name") or ""
            display_name = str(raw_name).strip() if isinstance(raw_name, str) else ""
            if not display_name:
                display_name = f"BT 任务 ({ih[:8]})" if ih else tid
            orphans.append(
                {
                    "engineTaskId": tid,
                    "name": display_name,
                    "status": status_val or "unknown",
                    "type": t_type,
                    "totalBytes": max(0, _safe_int(item.get("totalBytes"), 0)),
                    "downloadedBytes": max(0, _safe_int(item.get("downloadedBytes"), 0)),
                    "downloadSpeed": max(0, _safe_int(item.get("downloadSpeed"), 0)),
                    "infoHash": ih,
                }
            )
        orphans.sort(
            key=lambda row: (
                0 if row["type"] == "bt" else 1,
                0 if row["status"] != "completed" else 1,
                row["engineTaskId"],
            )
        )
        return orphans

    def _cleanup_orphan_temp_files_locked(self, orphan_manifests: list[dict[str, Any]]) -> tuple[int, bool]:
        if not orphan_manifests:
            return 0, False
        try:
            self.sandbox.ensure_pool_ready()
            data_root = self.sandbox.data_root.resolve()
        except (SecurityBoundaryError, OSError):
            return 0, True

        def _norm_host_leaf(p: Path) -> str:
            return os.path.normcase(str(p.parent.resolve(strict=False) / p.name))

        def _resolve_no_symlink(candidate: Path) -> Path | None:
            try:
                cand_parent = candidate.parent
                rel_parent = cand_parent.relative_to(data_root)
            except (OSError, ValueError):
                return None
            if ".." in rel_parent.parts:
                return None
            walk_dir = data_root
            for seg in rel_parent.parts:
                walk_dir = walk_dir / seg
                if walk_dir.is_symlink():
                    return None
            return walk_dir / candidate.name

        cleaned_count = 0
        temp_cleanup_skipped = False
        seen_unlinked: set[Path] = set()
        touched_dirs: list[tuple[Path, Path]] = []

        for manifest in orphan_manifests:
            raw_ih = str(manifest.get("infoHash") or "").strip().lower()
            manifest_ih = raw_ih if re.fullmatch(r"[0-9a-f]{40}", raw_ih) else ""

            def _is_temp_artifact(name: str) -> bool:
                if name.endswith((".motrix", ".motrix.aria2", ".aria2")):
                    return True
                if manifest_ih and name.lower() in (
                    f"{manifest_ih}.torrent",
                    f"{manifest_ih}.torrent.aria2",
                ):
                    return True
                return False

            save_root = None
            raw_save_dir = manifest.get("saveDir")
            if isinstance(raw_save_dir, str) and raw_save_dir.strip() and "\x00" not in raw_save_dir:
                resolved_sd = _resolve_no_symlink(Path(raw_save_dir) / ".probe")
                if resolved_sd is not None:
                    sd_dir = resolved_sd.parent
                    try:
                        sd_st = os.lstat(sd_dir)
                        if not stat.S_ISLNK(sd_st.st_mode) and stat.S_ISDIR(sd_st.st_mode):
                            save_root = sd_dir
                    except OSError:
                        pass

            if save_root is None:
                temp_cleanup_skipped = True
                continue
            protected_paths, has_unknown_sibling = self._collect_sibling_protected_paths_locked(
                save_root=save_root,
                exclude_task_id="",
            )
            if has_unknown_sibling:
                temp_cleanup_skipped = True
                continue

            delete_candidates: list[Path] = []
            for f_entry in manifest.get("files") or []:
                if not isinstance(f_entry, dict):
                    continue
                raw_f_val = f_entry.get("path") if f_entry.get("path") is not None else f_entry.get("relPath")
                raw_f = str(raw_f_val) if raw_f_val is not None else ""
                if not raw_f or not raw_f.strip() or "\x00" in raw_f:
                    continue
                raw_p = Path(raw_f)
                cand = raw_p if raw_p.is_absolute() else (save_root / raw_p)
                safe_cand = _resolve_no_symlink(cand)
                if safe_cand is None:
                    continue
                if _is_temp_artifact(safe_cand.name):
                    delete_candidates.append(safe_cand)
                direct_aria2 = safe_cand.with_name(f"{safe_cand.name}.aria2")
                try:
                    da_st = os.lstat(direct_aria2)
                    if stat.S_ISREG(da_st.st_mode) and not stat.S_ISLNK(da_st.st_mode):
                        delete_candidates.append(direct_aria2)
                except OSError:
                    pass
                for m_side_name in (f"{safe_cand.name}.motrix", f"{safe_cand.name}.motrix.aria2"):
                    mp = safe_cand.with_name(m_side_name)
                    try:
                        mst = os.lstat(mp)
                        if stat.S_ISREG(mst.st_mode) and not stat.S_ISLNK(mst.st_mode):
                            delete_candidates.append(mp)
                    except OSError:
                        pass
                # An orphan control file alone does not prove the adjacent
                # payload is owned by the orphaned job. Preserve that payload.

            raw_dps: list[str] = []
            if isinstance(manifest.get("diskPaths"), list):
                for dp_v in manifest["diskPaths"]:
                    if isinstance(dp_v, str) and dp_v.strip():
                        raw_dps.append(dp_v)
            if isinstance(manifest.get("diskPath"), str) and manifest["diskPath"].strip():
                raw_dps.append(manifest["diskPath"])
            for raw_dp in raw_dps:
                if "\x00" in raw_dp:
                    continue
                dp_p = Path(raw_dp)
                safe_dp = _resolve_no_symlink(dp_p if dp_p.is_absolute() else (save_root / dp_p))
                if safe_dp is None or safe_dp in (save_root, data_root):
                    continue
                try:
                    dp_st = os.lstat(safe_dp)
                except OSError:
                    continue
                if stat.S_ISLNK(dp_st.st_mode):
                    continue
                if stat.S_ISREG(dp_st.st_mode):
                    if _is_temp_artifact(safe_dp.name):
                        delete_candidates.append(safe_dp)
                    dp_aria2 = safe_dp.with_name(f"{safe_dp.name}.aria2")
                    try:
                        a_st = os.lstat(dp_aria2)
                        if stat.S_ISREG(a_st.st_mode) and not stat.S_ISLNK(a_st.st_mode):
                            delete_candidates.append(dp_aria2)
                    except OSError:
                        pass
                elif stat.S_ISDIR(dp_st.st_mode) and manifest_ih and safe_dp.name.lower() == manifest_ih:
                    touched_dirs.append((safe_dp, save_root))
                    delete_candidates.append(safe_dp / f"{manifest_ih}.torrent")
                    delete_candidates.append(safe_dp / f"{manifest_ih}.torrent.aria2")

            if manifest_ih:
                delete_candidates.append(save_root / f"{manifest_ih}.torrent")
                delete_candidates.append(save_root / f"{manifest_ih}.torrent.aria2")
                hash_dir = _resolve_no_symlink(save_root / manifest_ih)
                if hash_dir is not None and hash_dir not in (save_root, data_root):
                    try:
                        hd_st = os.lstat(hash_dir)
                        if not stat.S_ISLNK(hd_st.st_mode) and stat.S_ISDIR(hd_st.st_mode):
                            touched_dirs.append((hash_dir, save_root))
                    except OSError:
                        pass

            for cand in delete_candidates:
                safe_target = _resolve_no_symlink(cand)
                if safe_target is None or not safe_target.is_relative_to(save_root) or safe_target in seen_unlinked:
                    continue
                seen_unlinked.add(safe_target)
                try:
                    lst = os.lstat(safe_target)
                except (FileNotFoundError, NotADirectoryError, OSError):
                    continue
                if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
                    continue
                if _norm_host_leaf(safe_target) in protected_paths:
                    continue
                try:
                    safe_target.unlink(missing_ok=True)
                    cleaned_count += 1
                    if safe_target.parent not in (save_root, data_root):
                        touched_dirs.append((safe_target.parent, save_root))
                except OSError:
                    continue

        for sub_dir, boundary_root in sorted(
            {(d, b) for d, b in touched_dirs if d not in (b, data_root)},
            key=lambda item: len(item[0].parts),
            reverse=True,
        ):
            cur = sub_dir
            while cur != boundary_root and cur != data_root:
                try:
                    cur.rmdir()
                except OSError:
                    break
                cur = cur.parent
        return cleaned_count, temp_cleanup_skipped

    def mutate_task(
        self,
        *,
        task_id: str,
        action: str,
        delete_with_files: bool = False,
        expected_completed: bool | None = None,
    ) -> dict[str, Any]:
        if action not in ("pause", "resume", "delete", "verify_complete"):
            raise SecurityBoundaryError("INVALID_ACTION", "不支持的下载任务操作", int(HTTPStatus.BAD_REQUEST))

        # Multiple local records may refer to one active engine task. Removing
        # only a record must not report that its shared files were cleaned up.
        skipped_cleanup = {"fileCleanupSkipped": True} if delete_with_files else {}
        with self._lock:
            had_task_before = any(t["id"] == task_id for t in self._state["tasks"])
            pre_state = copy.deepcopy(self._state)
            pre_cleanup_ids: set[str] = set()
            try:
                dirty_active = self._resolve_active_pending_tasks_locked(cleanup_ids=pre_cleanup_ids)
                dirty_cancel = self._reconcile_cancelled_pending_locked(
                    poll_unresolved=False, cleanup_ids=pre_cleanup_ids
                )
                if dirty_active or dirty_cancel:
                    self._persist_locked()
            except Exception:
                self._state = pre_state
                raise
            self._purge_task_artifacts_locked(pre_cleanup_ids)

            task = next((t for t in self._state["tasks"] if t["id"] == task_id), None)
            if task is None:
                if had_task_before and action == "delete":
                    return {"ok": True, "deletedTaskId": task_id, **skipped_cleanup}
                if had_task_before:
                    raise SecurityBoundaryError(
                        "DUPLICATE_DOWNLOAD_TASK",
                        "该下载任务已与队列中既有种子合并",
                        int(HTTPStatus.CONFLICT),
                    )
                raise SecurityBoundaryError("TASK_NOT_FOUND", "下载任务不存在", int(HTTPStatus.NOT_FOUND))
            if (action == "delete" and delete_with_files and expected_completed is not None
                    and expected_completed != bool(task.get("serverConfirmedCompleted"))):
                raise SecurityBoundaryError(
                    "DELETE_SCOPE_CHANGED", "下载状态已变化，请重新确认要清理的文件", int(HTTPStatus.CONFLICT),
                )
            gid = str(task.get("engineGid") or "")
            if gid.startswith(PENDING_TAG_PREFIX):
                resolver = getattr(self.driver, "resolve_pending_gid", None)
                if callable(resolver):
                    if action == "delete":
                        try:
                            resolved_gid = str(resolver(gid) or "")
                        except Exception:
                            resolved_gid = gid
                    else:
                        resolved_gid = str(resolver(gid) or "")
                    if resolved_gid and resolved_gid != gid:
                        if any(
                            t["id"] != task_id and str(t.get("engineGid") or "") == resolved_gid
                            for t in self._state["tasks"]
                        ):
                            dup_prev = copy.deepcopy(self._state)
                            try:
                                self._state["tasks"] = [t for t in self._state["tasks"] if t["id"] != task_id]
                                self._persist_locked()
                                self._bump_task_mutation_locked(task_id, deleted=True)
                            except Exception:
                                self._state = dup_prev
                                raise
                            self._delete_task_artifacts_locked(task_id)
                            if action == "delete":
                                return {"ok": True, "deletedTaskId": task_id, **skipped_cleanup}
                            raise SecurityBoundaryError(
                                "DUPLICATE_DOWNLOAD_TASK",
                                "该下载任务已与队列中既有种子合并",
                                int(HTTPStatus.CONFLICT),
                            )
                        gid_prev = copy.deepcopy(self._state)
                        try:
                            task["engineGid"] = resolved_gid
                            self._persist_locked()
                            self._bump_task_mutation_locked(task_id)
                        except Exception:
                            self._state = gid_prev
                            raise
                        gid = resolved_gid

            if action in ("pause", "resume", "verify_complete") and not gid.startswith(PENDING_TAG_PREFIX):
                resolve_followed = getattr(self.driver, "resolve_followed_task", None)
                task_btih = _extract_btih_hex(str(task.get("sourceUri") or ""))
                if callable(resolve_followed) and task_btih:
                    other_gids = {
                        str(t.get("engineGid") or "")
                        for t in self._state["tasks"]
                        if t["id"] != task_id and str(t.get("engineGid") or "")
                    }
                    new_gid, superseded = resolve_followed(
                        gid,
                        info_hash=task_btih,
                        exclude_task_ids=other_gids,
                    )
                    if new_gid and new_gid != gid:
                        gid_prev = copy.deepcopy(self._state)
                        try:
                            task["engineGid"] = new_gid
                            self._persist_locked()
                            self._bump_task_mutation_locked(task_id)
                        except Exception:
                            self._state = gid_prev
                            raise
                        gid = new_gid
                    for sup_id in superseded:
                        if sup_id and sup_id != gid and sup_id not in other_gids:
                            try:
                                self.driver.apply_action(sup_id, "delete")
                                self._record_engine_list_change_locked({sup_id})
                            except Exception:
                                pass

            if action == "pause":
                if task.get("serverConfirmedCompleted"):
                    raise SecurityBoundaryError(
                        "TASK_ALREADY_COMPLETED",
                        "已完成落盘核验的下载任务不可暂停",
                        int(HTTPStatus.CONFLICT),
                    )
                self.driver.apply_action(gid, "pause")
                prev_state = copy.deepcopy(self._state)
                try:
                    task["category"] = "stopped"
                    task["status"] = "paused"
                    task["downloadSpeedText"] = "0 B/s"
                    task["uploadSpeedText"] = "0 B/s"
                    task["etaText"] = "已手动暂停"
                    self._persist_locked()
                    self._bump_task_mutation_locked(task_id)
                except Exception:
                    self._state = prev_state
                    raise
                return {"ok": True, "task": self._public_task_view(task)}

            if action == "resume":
                self.driver.apply_action(gid, "resume")
                prev_state = copy.deepcopy(self._state)
                try:
                    if not task.get("serverConfirmedCompleted"):
                        task["category"] = "downloading"
                        task["status"] = "confirming" if int(task.get("percent", 0)) >= 100 else "transferring"
                        task["etaText"] = "已恢复传输队列"
                    self._persist_locked()
                    self._bump_task_mutation_locked(task_id)
                except Exception:
                    self._state = prev_state
                    raise
                return {"ok": True, "task": self._public_task_view(task)}

            if action == "verify_complete":
                if task.get("serverConfirmedCompleted"):
                    return {"ok": True, "task": self._public_task_view(task)}
                engine_state = self.driver.query_task_completion(gid)
                prev_task = copy.deepcopy(task)
                try:
                    self._verify_and_finalize_task_locked(task, engine_state)
                    self._persist_locked()
                    self._bump_task_mutation_locked(task_id)
                except Exception:
                    task.clear()
                    task.update(prev_task)
                    if not prev_task.get("serverConfirmedCompleted"):
                        self._delete_task_verified_stats_locked(str(prev_task.get("id") or ""))
                    raise
                return {"ok": True, "task": self._public_task_view(task)}

            # action == "delete"
            fcl_prev = copy.deepcopy(self._state)
            fcl_cleanup_ids: set[str] = set()
            try:
                if self._reconcile_pending_file_cleanup_locked(cleanup_ids=fcl_cleanup_ids):
                    self._persist_locked()
            except Exception:
                self._state = fcl_prev
                raise
            self._purge_task_artifacts_locked(fcl_cleanup_ids)

            other_active_tasks = [t for t in self._state["tasks"] if t["id"] != task_id]
            if not gid.startswith(PENDING_TAG_PREFIX) and any(
                str(t.get("engineGid") or "") == gid for t in other_active_tasks
            ):
                dup_del_prev = copy.deepcopy(self._state)
                try:
                    self._state["tasks"] = other_active_tasks
                    self._persist_locked()
                    self._bump_task_mutation_locked(task_id, deleted=True)
                except Exception:
                    self._state = dup_del_prev
                    raise
                self._delete_task_artifacts_locked(task_id)
                return {"ok": True, "deletedTaskId": task_id, **skipped_cleanup}

            pending_hashes = self._pending_source_hashes(other_active_tasks)
            if gid.startswith(PENDING_TAG_PREFIX) or pending_hashes:
                self._check_cancel_capacity_locked()
                cancelled_list = list(self._state.get("cancelledPending") or [])
                cancel_entry: dict[str, Any] = {
                    "id": task_id,
                    "pendingGid": gid if gid.startswith(PENDING_TAG_PREFIX) else f"{PENDING_TAG_PREFIX}resolved-{task_id}",
                    "savePath": task["savePath"],
                    "name": task["name"],
                    "createdAtNs": int(task.get("createdAtNs") or 0),
                    "preexistingTarget": task.get("preexistingTarget"),
                    "serverConfirmedCompleted": bool(task.get("serverConfirmedCompleted")),
                    "percent": int(task.get("percent") or 0),
                    "deleteWithFiles": bool(delete_with_files),
                    "cancelledAt": int(self.wall_clock()),
                }
                wrote_cleanup_manifest = delete_with_files and not task.get("serverConfirmedCompleted")
                if gid.startswith(PENDING_TAG_PREFIX):
                    if wrote_cleanup_manifest:
                        # Only an unresolved GID needs permission for a first capture.
                        atomic_write_private_bytes(self._task_cleanup_manifest_file(task_id), b'{"capturePending":true}\n')
                else:
                    cancel_entry["resolvedGid"] = gid
                    can_stop = None not in pending_hashes and gid.lower() not in pending_hashes
                    if not task.get("serverConfirmedCompleted") and (wrote_cleanup_manifest or can_stop):
                        try:
                            observed = self.driver.query_task_completion(gid)
                        except KeyError:
                            observed = {"engineMissing": True}
                        if wrote_cleanup_manifest:
                            if expected_completed is False and observed.get("engineCompleted"):
                                raise SecurityBoundaryError("DELETE_SCOPE_CHANGED", "下载引擎已完成，请重新确认", 409)
                            manifest = self._capture_cancel_manifest(task, observed)
                        if can_stop:
                            stopped = self._stopped_cancel_state(gid, observed)
                            if wrote_cleanup_manifest:
                                if expected_completed is False and stopped.get("engineCompleted"):
                                    raise SecurityBoundaryError("DELETE_SCOPE_CHANGED", "下载引擎已完成，请重新确认", 409)
                                manifest = self._narrow_cancel_scope(manifest, stopped)
                        if wrote_cleanup_manifest:
                            try:
                                self._save_task_cleanup_manifest_locked(task_id, manifest)
                            except (OSError, SecurityBoundaryError) as exc:
                                cancel_entry["deleteWithFiles"] = False
                                _dl_log(self.provider_id, logging.WARNING, "cancel_scope_not_saved_files_kept",
                                        persist=True, task_id=task_id, exc_type=type(exc).__name__)
                del_prev = copy.deepcopy(self._state)
                try:
                    self._state["cancelledPending"] = [*cancelled_list, cancel_entry]
                    self._state["tasks"] = other_active_tasks
                    self._persist_locked()
                    self._bump_task_mutation_locked(task_id, deleted=True)
                except Exception:
                    self._state = del_prev
                    if wrote_cleanup_manifest:
                        self._unlink_unused_artifact(self._task_cleanup_manifest_file(task_id))
                    raise
                self._wake_reconciler.set()
                if not delete_with_files:
                    self._delete_task_artifacts_locked(task_id)
                return {"ok": True, "deletedTaskId": task_id, "deferredEngineCancel": True,
                        **({} if cancel_entry["deleteWithFiles"] else skipped_cleanup)}

            task_btih = _extract_btih_hex(str(task.get("sourceUri") or ""))
            other_active_gids = {
                str(t.get("engineGid") or "")
                for t in other_active_tasks
                if str(t.get("engineGid") or "")
            }
            find_related = getattr(self.driver, "find_related_task_ids", None)
            try:
                _, host_save_dir = self.sandbox.normalize_logical_and_host_path(str(task.get("savePath") or ""))
            except Exception:
                host_save_dir = None

            target_engine_ids: list[str]
            if callable(find_related):
                target_engine_ids = [
                    tid
                    for tid in find_related(
                        gid,
                        info_hash=task_btih,
                        source_uri=str(task.get("sourceUri") or ""),
                        host_save_dir=host_save_dir,
                        exclude_task_ids=other_active_gids,
                    )
                    if tid and tid not in other_active_gids
                ]
                if not target_engine_ids and gid and gid not in other_active_gids:
                    target_engine_ids = [gid]
            else:
                target_engine_ids = [gid] if gid else []

            watch_gid = (f"{MOTRIX_BTIH_WATCH_PREFIX}{task_btih}"
                         if self.provider_id == "motrix" and callable(find_related) and task_btih
                         and not task.get("serverConfirmedCompleted") else "")
            if watch_gid:
                # Already under the task lock. Replacing a superseded watch of the
                # same hash consumes no extra slot, but never inherits its files.
                self._check_cancel_capacity_locked(replacing=watch_gid)
                other_watches = [c for c in self._state["cancelledPending"] if c.get("pendingGid") != watch_gid]

            pre_delete_manifest: dict[str, Any] = {}
            if delete_with_files and not task.get("serverConfirmedCompleted"):
                for target_gid in target_engine_ids:
                    try:
                        queried = self._cancel_manifest(task, target_gid)
                        pre_delete_manifest = self._merge_cleanup_manifests(pre_delete_manifest, queried)
                    except Exception as exc:
                        if isinstance(exc, SecurityBoundaryError) or _is_engine_unreachable_exc(exc):
                            raise
                fallback_ih = task_btih or (gid.lower() if re.fullmatch(r"[0-9a-fA-F]{40}", gid) else "")
                if fallback_ih and not pre_delete_manifest.get("infoHash"):
                    pre_delete_manifest = {**pre_delete_manifest, "infoHash": fallback_ih}

            if expected_completed is False and pre_delete_manifest.get("engineCompleted"):
                raise SecurityBoundaryError(
                    "DELETE_SCOPE_CHANGED", "下载引擎已完成，请刷新后重新确认，或取消勾选文件清理",
                    int(HTTPStatus.CONFLICT),
                )

            removed_engine_ids: set[str] = set()
            for target_gid in target_engine_ids:
                self.driver.apply_action(target_gid, "delete")
                removed_engine_ids.add(target_gid)

            defer_to_watch = False
            if callable(find_related) and task_btih:
                try:
                    extra_strays = [sid for sid in find_related("", info_hash=task_btih, exclude_task_ids=other_active_gids)
                                    if sid and sid not in removed_engine_ids and sid not in other_active_gids]
                except Exception:
                    if not watch_gid:
                        raise
                    extra_strays = []
                    defer_to_watch = True
                if extra_strays and watch_gid:
                    # The primary record is gone. A newly materialized BT task cannot
                    # turn that irreversible action into a 409. The durable watcher
                    # must freeze its manifest before applying either file list.
                    defer_to_watch = True
                else:
                    for stray_gid in extra_strays:
                        self.driver.apply_action(stray_gid, "delete")
                        removed_engine_ids.add(stray_gid)

            if removed_engine_ids:
                self._record_engine_list_change_locked(removed_engine_ids)

            del_prev = copy.deepcopy(self._state)
            del_cleanup_ids: set[str] = set()
            had_cm_before = _path_present(self._task_cleanup_manifest_file(task_id))
            try:
                if delete_with_files:
                    if defer_to_watch:
                        self._save_task_cleanup_manifest_locked(task_id, pre_delete_manifest)
                    else:
                        self._enqueue_pending_file_cleanup_locked(task, pre_delete_manifest)
                self._state["tasks"] = other_active_tasks
                if watch_gid:
                    del_cleanup_ids.update(str(c.get("id") or "") for c in self._state["cancelledPending"]
                                           if c.get("pendingGid") == watch_gid)
                    now_watch = int(self.wall_clock())
                    self._state["cancelledPending"] = [*other_watches, {
                        "id": task_id,
                        "pendingGid": watch_gid,
                        "savePath": task["savePath"],
                        "name": task["name"],
                        "createdAtNs": int(task.get("createdAtNs") or 0),
                        "preexistingTarget": task.get("preexistingTarget"),
                        "serverConfirmedCompleted": False,
                        "percent": int(task.get("percent") or 0),
                        "deleteWithFiles": bool(delete_with_files),
                        "watchCleanupPending": defer_to_watch and delete_with_files,
                        "cancelledAt": now_watch,
                        "expiresAt": now_watch + MOTRIX_FOLLOWUP_WATCH_TTL_SEC,
                    }]
                else:
                    self._reconcile_cancelled_pending_locked(poll_unresolved=False, cleanup_ids=del_cleanup_ids)
                self._persist_locked()
                self._bump_task_mutation_locked(task_id, deleted=True)
            except Exception:
                self._state = del_prev
                if not had_cm_before:
                    self._delete_task_cleanup_manifest_locked(task_id)
                raise

            if watch_gid:
                self._wake_reconciler.set()

            _dl_log(
                self.provider_id,
                logging.INFO,
                "download_task_deleted",
                task_id=task_id,
                delete_with_files=bool(delete_with_files),
                engine_targets=len(removed_engine_ids),
            )

            if defer_to_watch:
                self._purge_task_artifacts_locked(del_cleanup_ids)
                return {"ok": True, "deletedTaskId": task_id, "deferredEngineCancel": True,
                        "deferredFileCleanup": bool(delete_with_files)}
            if not delete_with_files:
                del_cleanup_ids.add(task_id)
                self._purge_task_artifacts_locked(del_cleanup_ids)
                return {"ok": True, "deletedTaskId": task_id}

            kept = self._cleanup_task_files_locked(task, pre_delete_manifest)
            if kept is not None:
                prev_fcl = list(self._state.get("pendingFileCleanup") or [])
                self._state["pendingFileCleanup"] = [
                    f for f in prev_fcl if str(f.get("id") or "") != task_id
                ]
                try:
                    self._persist_locked()
                except Exception:
                    self._state["pendingFileCleanup"] = prev_fcl
                    self._purge_task_artifacts_locked(del_cleanup_ids)
                    return {"ok": True, "deletedTaskId": task_id, "deferredFileCleanup": True}
                del_cleanup_ids.add(task_id)
                self._purge_task_artifacts_locked(del_cleanup_ids)
                return {"ok": True, "deletedTaskId": task_id, **({"unverifiedFilesKept": kept} if kept else {})}
            self._purge_task_artifacts_locked(del_cleanup_ids)
            return {"ok": True, "deletedTaskId": task_id, "deferredFileCleanup": True}

    def bulk_mutate_tasks(self, *, task_ids: list[Any], action: str) -> dict[str, Any]:
        if action not in ("pause", "resume"):
            raise SecurityBoundaryError(
                "INVALID_ACTION",
                "批量操作仅支持 pause 或 resume",
                int(HTTPStatus.BAD_REQUEST),
            )
        if not isinstance(task_ids, list) or len(task_ids) == 0:
            raise SecurityBoundaryError("INVALID_BATCH_SIZE", "批量操作的任务列表不能为空", int(HTTPStatus.BAD_REQUEST))
        deduped_ids: list[str] = []
        seen: set[str] = set()
        for raw_id in task_ids:
            if not isinstance(raw_id, str) or not raw_id.strip():
                raise SecurityBoundaryError("INVALID_TASK_ID", "任务标识必须为非空字符串", int(HTTPStatus.BAD_REQUEST))
            tid = raw_id.strip()
            if tid not in seen:
                seen.add(tid)
                deduped_ids.append(tid)
        if len(deduped_ids) > MAX_BATCH_ITEMS:
            raise SecurityBoundaryError(
                "BATCH_LIMIT_EXCEEDED",
                f"单次批量操作最多支持 {MAX_BATCH_ITEMS} 个任务",
                int(HTTPStatus.BAD_REQUEST),
            )
        results: list[dict[str, Any]] = []
        updated_tasks: list[dict[str, Any]] = []
        for tid in deduped_ids:
            try:
                res = self.mutate_task(task_id=tid, action=action)
            except SecurityBoundaryError as exc:
                results.append(
                    {
                        "taskId": tid,
                        "ok": False,
                        "error": exc.message,
                        "errorCode": exc.code,
                    }
                )
            else:
                task_view = res.get("task")
                if isinstance(task_view, dict):
                    updated_tasks.append(task_view)
                results.append({"taskId": tid, "ok": True, **({"task": task_view} if isinstance(task_view, dict) else {})})
        succeeded = sum(1 for r in results if r.get("ok"))
        return {
            "ok": True,
            "action": action,
            "succeededCount": succeeded,
            "failedCount": len(results) - succeeded,
            "tasks": updated_tasks,
            "results": results,
        }

    def clear_orphan_tasks(self, *, delete_temp_files: bool = False) -> dict[str, Any]:
        with self._lock:
            self._reconcile_live_tasks_locked()
            orphans = self._detect_orphan_engine_tasks_locked(raise_on_error=True)
            if not orphans:
                return {
                    "ok": True,
                    "clearedCount": 0,
                    "cleanedFilesCount": 0,
                    "tempCleanupSkipped": False,
                    "orphanTasks": [],
                }

            removed_ids: set[str] = set()
            removed_hashes: set[str] = set()
            orphan_manifests: list[dict[str, Any]] = []
            max_passes = 2
            pending_batch = list(orphans)
            partial_failure = None
            try:
                for _ in range(max_passes):
                    if not pending_batch:
                        break
                    for item in pending_batch:
                        gid = str(item.get("engineTaskId") or "").strip()
                        if not gid or gid in removed_ids:
                            continue
                        ih = str(item.get("infoHash") or "").strip().lower()
                        if delete_temp_files and str(item.get("status") or "").lower() != "completed":
                            try:
                                queried = self.driver.query_task_completion(gid)
                            except Exception as exc:
                                if _is_engine_unreachable_exc(exc):
                                    raise
                                queried = None
                            if isinstance(queried, dict) and not queried.get("engineCompleted"):
                                manifest_entry = dict(queried)
                                if ih and not manifest_entry.get("infoHash"):
                                    manifest_entry["infoHash"] = ih
                                orphan_manifests.append(manifest_entry)
                            elif ih:
                                orphan_manifests.append({"infoHash": ih, "files": []})
                        self.driver.apply_action(gid, "delete")
                        removed_ids.add(gid)
                        if re.fullmatch(r"[0-9a-f]{40}", ih):
                            removed_hashes.add(ih)
                    pending_batch = [
                        row
                        for row in self._detect_orphan_engine_tasks_locked(raise_on_error=True)
                        if str(row.get("engineTaskId") or "").strip() not in removed_ids
                    ]
            except Exception as exc:
                if not removed_ids:
                    raise
                partial_failure = exc
            if removed_ids:
                self._record_engine_list_change_locked(removed_ids)

            if removed_hashes:
                tracked_btihs = {
                    h
                    for h in (
                        _extract_btih_hex(str(t.get("sourceUri") or ""))
                        for t in (self._state.get("tasks") or [])
                        if isinstance(t, dict)
                    )
                    if h
                }
                watch_candidates = sorted(removed_hashes - tracked_btihs)
                if watch_candidates:
                    prev_state = copy.deepcopy(self._state)
                    try:
                        del_cleanup_ids: set[str] = set()
                        cancelled_list = list(self._state.get("cancelledPending") or [])
                        now_watch = int(self.wall_clock())
                        added_watch = False
                        for btih in watch_candidates:
                            watch_gid = f"{MOTRIX_BTIH_WATCH_PREFIX}{btih}"
                            if any(str(c.get("pendingGid") or "") == watch_gid for c in cancelled_list):
                                continue
                            if len(cancelled_list) >= MAX_CANCELLED_PENDING_ENTRIES:
                                self._reconcile_cancelled_pending_locked(
                                    poll_unresolved=True, cleanup_ids=del_cleanup_ids
                                )
                                cancelled_list = list(self._state.get("cancelledPending") or [])
                            if len(cancelled_list) >= MAX_CANCELLED_PENDING_ENTRIES:
                                break
                            cancelled_list.append(
                                {
                                    "id": f"mx-orphan-{secrets.token_hex(4)}",
                                    "pendingGid": watch_gid,
                                    # Engine-only watcher: never infer a filesystem owner.
                                    "savePath": "",
                                    "name": btih,
                                    "createdAtNs": 0,
                                    "preexistingTarget": None,
                                    "serverConfirmedCompleted": False,
                                    "percent": 0,
                                    "deleteWithFiles": False,
                                    "cancelledAt": now_watch,
                                    "expiresAt": now_watch + MOTRIX_FOLLOWUP_WATCH_TTL_SEC,
                                }
                            )
                            added_watch = True
                        if added_watch:
                            self._state["cancelledPending"] = cancelled_list
                            self._persist_locked()
                            self._purge_task_artifacts_locked(del_cleanup_ids)
                            self._wake_reconciler.set()
                    except Exception:
                        self._state = prev_state
                        raise

            cleaned_files_count = 0
            temp_cleanup_skipped = False
            if partial_failure is not None:
                # Keep all local files until the engine inventory is complete.
                raise SecurityBoundaryError("ORPHAN_CLEAR_PARTIAL",
                    f"已清除 {len(removed_ids)} 个引擎任务；其余任务状态未确认，已保留临时文件，请刷新后重试。",
                    409) from partial_failure
            if delete_temp_files and orphan_manifests:
                cleaned_files_count, temp_cleanup_skipped = self._cleanup_orphan_temp_files_locked(
                    orphan_manifests
                )

            remaining_orphans = self._detect_orphan_engine_tasks_locked(raise_on_error=False)
            _dl_log(
                self.provider_id,
                logging.INFO,
                "orphan_tasks_cleared",
                cleared_count=len(removed_ids),
                cleaned_files_count=cleaned_files_count,
                delete_temp_files=bool(delete_temp_files),
            )
            return {
                "ok": True,
                "clearedCount": len(removed_ids),
                "cleanedFilesCount": cleaned_files_count,
                "tempCleanupSkipped": temp_cleanup_skipped,
                "orphanTasks": remaining_orphans,
            }



    # ------------------------------------------------------------------
    # Managed Download Engine Controller & Opt-In docker0 Bridge NAT
    # ------------------------------------------------------------------

    def _engine_spec(self) -> dict[str, Any]:
        return MANAGED_ENGINE_SPECS[self.provider_id]

    @staticmethod
    def _public_engine_op_view(
        op: dict[str, Any],
        *,
        include_result: bool = True,
        include_ok: bool = True,
    ) -> dict[str, Any]:
        view = build_operation_public_view(op, include_result=include_result)
        view["createdAtMs"] = view["startedAtMs"]
        if include_ok:
            view["ok"] = True
        return view

    def _persist_engine_operations_locked(self) -> None:
        try:
            save_operation_state_snapshot(
                self.operations_state_file,
                [
                    self._engine_operations[oid]
                    for oid in self._engine_op_order
                    if oid in self._engine_operations
                ],
                max_records=MAX_RETAINED_ENGINE_OPERATIONS,
            )
        except OSError:
            pass

    def _update_engine_operation_progress(
        self,
        op_id: str | None,
        *,
        stage: str | None = None,
        progress_mode: str | None = None,
        percent: float | None = None,
        detail: str | None = None,
    ) -> None:
        if not op_id:
            return
        now_ms = int(self.wall_clock() * 1000)
        view: dict[str, Any] | None = None
        with self._engine_ops_lock:
            op = self._engine_operations.get(op_id)
            if op is None or op["status"] not in ACTIVE_OP_STATUSES:
                return
            if stage is not None:
                op["stage"] = stage
            if progress_mode is not None:
                op["progressMode"] = progress_mode
            if progress_mode == "indeterminate":
                op["percent"] = None
            elif percent is not None:
                op["percent"] = round(max(0.0, min(100.0, float(percent))), 1)
            if detail is not None:
                op["detail"] = detail
            op["updatedAtMs"] = now_ms
            view = self._public_engine_op_view(op, include_result=False, include_ok=False)
            self._report_engine_op_notification(view)

    def _find_active_engine_operation(
        self,
        *,
        exclude_op_id: str | None = None,
    ) -> dict[str, Any] | None:
        with self._engine_ops_lock:
            for oid in reversed(self._engine_op_order):
                if exclude_op_id and oid == exclude_op_id:
                    continue
                op = self._engine_operations.get(oid)
                if op is not None and op["status"] in ACTIVE_OP_STATUSES:
                    return self._public_engine_op_view(op, include_result=False, include_ok=False)
        return None

    def _create_engine_operation(self, *, kind: str, target: str) -> tuple[str, threading.Event]:
        op_id = f"dl-op-{secrets.token_hex(6)}"
        now_ms = int(self.wall_clock() * 1000)
        ev = threading.Event()
        engine_label = "qBittorrent" if self.provider_id == "qbittorrent" else "Motrix"
        with self._engine_ops_lock:
            self._engine_operations[op_id] = {
                "operationId": op_id,
                "kind": kind,
                "target": target,
                "resourceKey": f"download:{self.provider_id}:engine",
                "title": f"部署受管 {engine_label} 引擎",
                "status": "running",
                "stage": "校验 /data 空间与数据池",
                "progressMode": "indeterminate",
                "percent": None,
                "detail": f"目标镜像：{target}",
                "createdAtMs": now_ms,
                "startedAtMs": now_ms,
                "updatedAtMs": now_ms,
                "finishedAtMs": None,
                "result": None,
                "error": "",
                "errorMessage": "",
                "errorCode": "",
            }
            self._engine_op_order.append(op_id)
            self._engine_op_events[op_id] = ev
            while len(self._engine_op_order) > MAX_RETAINED_ENGINE_OPERATIONS:
                oldest = self._engine_op_order.pop(0)
                self._engine_operations.pop(oldest, None)
                self._engine_op_events.pop(oldest, None)
            self._persist_engine_operations_locked()
            view = self._public_engine_op_view(
                self._engine_operations[op_id],
                include_result=False,
                include_ok=False,
            )
            self._report_engine_op_notification(view)
        return op_id, ev

    def _finish_engine_operation_success(self, op_id: str, result: dict[str, Any]) -> None:
        now_ms = int(self.wall_clock() * 1000)
        view: dict[str, Any] | None = None
        with self._engine_ops_lock:
            op = self._engine_operations.get(op_id)
            if op is not None:
                op["status"] = "succeeded"
                op["stage"] = "已完成"
                if op.get("progressMode") == "determinate":
                    op["percent"] = 100.0
                op["updatedAtMs"] = now_ms
                op["finishedAtMs"] = now_ms
                op["result"] = copy.deepcopy(result)
                self._persist_engine_operations_locked()
                view = self._public_engine_op_view(op, include_result=False, include_ok=False)
                self._report_engine_op_notification(view)
            ev = self._engine_op_events.get(op_id)
        if ev is not None:
            ev.set()

    def _finish_engine_operation_error(self, op_id: str, exc: Exception) -> None:
        code = exc.code if isinstance(exc, SecurityBoundaryError) else "ENGINE_OPERATION_FAILED"
        msg = exc.message if isinstance(exc, SecurityBoundaryError) else str(exc)
        status = exc.status if isinstance(exc, SecurityBoundaryError) else int(HTTPStatus.INTERNAL_SERVER_ERROR)
        now_ms = int(self.wall_clock() * 1000)
        view: dict[str, Any] | None = None
        with self._engine_ops_lock:
            op = self._engine_operations.get(op_id)
            if op is not None:
                op["status"] = "failed"
                op["stage"] = "执行失败"
                op["progressMode"] = "indeterminate"
                op["percent"] = None
                op["updatedAtMs"] = now_ms
                op["finishedAtMs"] = now_ms
                op["error"] = msg
                op["errorMessage"] = msg
                op["errorCode"] = code
                op["errorStatus"] = status
                op["httpStatus"] = status
                self._persist_engine_operations_locked()
                view = self._public_engine_op_view(op, include_result=False, include_ok=False)
                self._report_engine_op_notification(view)
            ev = self._engine_op_events.get(op_id)
        if ev is not None:
            ev.set()

    def get_engine_operation(self, operation_id: str) -> dict[str, Any]:
        cleaned = (operation_id or "").strip()
        if not ENGINE_OP_ID_RE.fullmatch(cleaned):
            raise SecurityBoundaryError(
                "INVALID_OPERATION_ID",
                "下载引擎操作 ID 格式非法",
                int(HTTPStatus.BAD_REQUEST),
            )
        with self._engine_ops_lock:
            op = self._engine_operations.get(cleaned)
            if op is None:
                raise SecurityBoundaryError(
                    "OPERATION_NOT_FOUND",
                    f"未找到下载引擎操作记录: {cleaned}",
                    int(HTTPStatus.NOT_FOUND),
                )
            return self._public_engine_op_view(op, include_result=True, include_ok=True)

    def list_engine_operations(self) -> list[dict[str, Any]]:
        with self._engine_ops_lock:
            return [
                self._public_engine_op_view(self._engine_operations[oid], include_result=False, include_ok=True)
                for oid in reversed(self._engine_op_order)
                if oid in self._engine_operations
            ]

    def _run_tracked_engine_operation(
        self,
        *,
        kind: str,
        target: str,
        runner_fn: Callable[[str], dict[str, Any]],
        wait_timeout_sec: float | None = None,
        on_finally: Callable[[], None] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        worker_started = False
        try:
            op_id, done_event = self._create_engine_operation(kind=kind, target=target)
            err_box: list[Exception] = []
            res_box: list[dict[str, Any]] = []

            def _worker() -> None:
                try:
                    res = runner_fn(op_id)
                    res_box.append(res)
                    self._finish_engine_operation_success(op_id, res)
                except Exception as exc:
                    err_box.append(exc)
                    self._finish_engine_operation_error(op_id, exc)
                finally:
                    with self._engine_ops_lock:
                        self._engine_op_threads.discard(threading.current_thread())
                    if on_finally is not None:
                        on_finally()

            worker = threading.Thread(
                target=_worker,
                name=f"{self.provider_id}-{kind}-{op_id[-6:]}",
                daemon=True,
            )
            with self._engine_ops_lock:
                self._engine_op_threads.add(worker)
            try:
                worker.start()
                worker_started = True
            except Exception as exc:
                with self._engine_ops_lock:
                    self._engine_op_threads.discard(worker)
                self._finish_engine_operation_error(op_id, exc)
                raise
        except Exception:
            if not worker_started and on_finally is not None:
                on_finally()
            raise

        effective_wait = (
            self.http_long_op_wait_sec
            if wait_timeout_sec is None
            else min(30.0, max(0.0, float(wait_timeout_sec)))
        )
        if effective_wait > 0:
            done_event.wait(timeout=effective_wait)
        if done_event.is_set():
            if err_box:
                raise err_box[0]
            if res_box:
                return int(HTTPStatus.OK), res_box[0]
        with self._engine_ops_lock:
            op = self._engine_operations.get(op_id)
            accepted_view = (
                self._public_engine_op_view(op, include_result=False, include_ok=False)
                if op is not None
                else {"operationId": op_id, "operationStatus": "running", "kind": kind, "target": target}
            )
        return int(HTTPStatus.ACCEPTED), {"ok": True, "accepted": True, **accepted_view}

    def _probe_data_partition_space(self) -> dict[str, Any]:
        probe_path = self.data_partition_probe_path
        try:
            usage = self.disk_usage_fn(probe_path)
            free_bytes = max(0, int(usage.free))
            total_bytes = max(0, int(usage.total))
            return {
                "probePath": str(probe_path),
                "freeBytes": free_bytes,
                "totalBytes": total_bytes,
                "freeMiB": free_bytes // (1024 * 1024),
                "minRequiredMiB": MIN_DATA_PARTITION_FREE_BYTES // (1024 * 1024),
                "sufficient": free_bytes >= MIN_DATA_PARTITION_FREE_BYTES,
                "available": True,
            }
        except OSError as exc:
            return {
                "probePath": str(probe_path),
                "freeBytes": 0,
                "totalBytes": 0,
                "freeMiB": 0,
                "minRequiredMiB": MIN_DATA_PARTITION_FREE_BYTES // (1024 * 1024),
                "sufficient": False,
                "available": False,
                "error": str(exc),
            }

    def _inspect_managed_container(self, ref: str | None = None) -> dict[str, Any]:
        spec = self._engine_spec()
        cname = ref or str(spec["containerName"])
        rc, out, err = self.cmd_runner([self.docker_bin, "inspect", cname], 10.0)
        if rc != 0:
            return {
                "exists": False,
                "running": False,
                "status": "not_installed",
                "image": "",
                "ownershipVerified": False,
                "labels": {},
                "tmpfsMounts": {},
                "inspectError": (err or "").strip()[:200],
            }
        try:
            parsed = json.loads(out)
            entry = parsed[0] if isinstance(parsed, list) and parsed else (parsed if isinstance(parsed, dict) else {})
        except ValueError:
            entry = {}
        state_obj = entry.get("State") if isinstance(entry.get("State"), dict) else {}
        cfg_obj = entry.get("Config") if isinstance(entry.get("Config"), dict) else {}
        host_cfg = entry.get("HostConfig") if isinstance(entry.get("HostConfig"), dict) else {}
        tmpfs_raw = host_cfg.get("Tmpfs")
        tmpfs_mounts = (
            {str(k): str(v) for k, v in tmpfs_raw.items()}
            if isinstance(tmpfs_raw, dict)
            else {}
        )
        labels = cfg_obj.get("Labels") if isinstance(cfg_obj.get("Labels"), dict) else {}
        owned = (
            str(labels.get(MANAGED_CONTAINER_LABEL_KEY, "")).strip().lower() == "true"
            and str(labels.get(MANAGED_PROVIDER_LABEL_KEY, "")).strip() == self.provider_id
        )
        running = state_obj.get("Running") is True
        raw_status = str(state_obj.get("Status") or "unknown").strip().lower()
        # Docker's Running flag stays true while paused or restarting. Expose
        # the specific state even if the status string still says "running".
        for flag in ("Dead", "Restarting", "Paused"):
            if state_obj.get(flag):
                raw_status = flag.lower()
                break
        if not isinstance(state_obj.get("Running"), bool):
            raw_status = "unknown"
        return {
            "exists": True,
            "id": str(entry.get("Id") or ""),
            "name": str(entry.get("Name") or "").lstrip("/"),
            "running": running,
            "status": raw_status if owned else "external_conflict",
            "image": str(cfg_obj.get("Image") or ""),
            "ownershipVerified": owned,
            "labels": {str(k): str(v) for k, v in labels.items()},
            "tmpfsMounts": tmpfs_mounts,
            "inspectError": "",
        }

    def _detect_docker0_cidr(self) -> str | None:
        # Primary: /usr/sbin/ip -4 -o addr show dev docker0
        rc, out, _ = self.cmd_runner([self.ip_bin, "-4", "-o", "addr", "show", "dev", "docker0"], 8.0)
        if rc == 0 and out:
            match = re.search(r"\binet\s+(\d+\.\d+\.\d+\.\d+/\d+)", out)
            if match:
                try:
                    return validate_rfc1918_bridge_cidr(match.group(1))
                except SecurityBoundaryError:
                    pass
        # Fallback: /data/docker/docker network inspect bridge
        rc2, out2, _ = self.cmd_runner(
            [self.docker_bin, "network", "inspect", "bridge", "--format", "{{(index .IPAM.Config 0).Subnet}}"],
            8.0,
        )
        if rc2 == 0 and out2.strip():
            first_line = out2.strip().splitlines()[0].strip()
            try:
                return validate_rfc1918_bridge_cidr(first_line)
            except SecurityBoundaryError:
                pass
        return None

    def _read_nat_persisted_state(self) -> dict[str, Any] | None:
        try:
            if self.nat_state_file.is_symlink() or not self.nat_state_file.is_file():
                return None
            raw = read_private_json(self.nat_state_file)
            return raw if isinstance(raw, dict) else None
        except (OSError, SecurityBoundaryError):
            return None

    def probe_bridge_nat_preflight(self) -> dict[str, Any]:
        daemon_iptables_false: bool | None = None
        try:
            if self.docker_daemon_json.is_file() and not self.docker_daemon_json.is_symlink():
                daemon_doc = json.loads(self.docker_daemon_json.read_text(encoding="utf-8"))
                if isinstance(daemon_doc, dict) and "iptables" in daemon_doc:
                    daemon_iptables_false = daemon_doc.get("iptables") is False
        except (OSError, ValueError):
            daemon_iptables_false = None

        ip_forward_enabled: bool | None = None
        try:
            if self.ip_forward_file.is_file() and not self.ip_forward_file.is_symlink():
                ip_forward_enabled = self.ip_forward_file.read_text(encoding="utf-8").strip() == "1"
        except OSError:
            ip_forward_enabled = None

        docker0_cidr = self._detect_docker0_cidr()
        nat_rc, nat_out, _ = self.cmd_runner([self.iptables_bin, "-t", "nat", "-S", "POSTROUTING"], 8.0)
        masquerade_active = (
            _parse_masquerade_rule_active(nat_out, docker0_cidr)
            if (nat_rc == 0 and docker0_cidr)
            else False
        )
        fwd_rc, fwd_out, _ = self.cmd_runner([self.iptables_bin, "-S", "FORWARD"], 8.0)
        forward_policy = _parse_forward_policy(fwd_out) if fwd_rc == 0 else "unknown"
        persisted = self._read_nat_persisted_state()
        persisted_enabled = bool(persisted and persisted.get("enabled") is True)
        nat_needed = bool(daemon_iptables_false is True and not masquerade_active)
        return {
            "daemonIptablesFalse": daemon_iptables_false,
            "ipForwardEnabled": ip_forward_enabled,
            "docker0Cidr": docker0_cidr or "",
            "masqueradeRuleActive": masquerade_active,
            "forwardPolicy": forward_policy,
            "persistedEnabled": persisted_enabled,
            "natNeeded": nat_needed,
            "stateFilePath": str(self.nat_state_file),
        }

    def update_readiness(self) -> tuple[bool, str]:
        if self._find_active_engine_operation() is not None:
            return True, "正在部署或更新下载引擎"
        return False, ""

    def _probe_idle_io_hardening(self, *, container: dict[str, Any]) -> dict[str, Any]:
        """Read-only probe indicating whether idle HDD wake-up / eMMC flash wear hardening is active."""
        owned_exists = bool(container["exists"] and container["ownershipVerified"])
        labels = container.get("labels") if isinstance(container.get("labels"), dict) else {}
        label_ok = labels.get(MANAGED_IDLE_IO_LABEL_KEY) == MANAGED_IDLE_IO_PROFILE_VERSION

        if self.provider_id == "qbittorrent":
            tmpfs_mounts = container.get("tmpfsMounts") if isinstance(container.get("tmpfsMounts"), dict) else {}
            container_hardened = bool(QB_IDLE_SAVE_PATH in tmpfs_mounts)
            cfg_path = self.engine_config_dir / "qBittorrent" / "qBittorrent.conf"
            config_synced = False
            try:
                if _path_present(cfg_path):
                    ini_text = read_regular_file_bytes(cfg_path, max_bytes=256 * 1024).decode("utf-8")
                    config_synced = _has_qbittorrent_idle_io_ini(ini_text)
            except (OSError, SecurityBoundaryError, UnicodeDecodeError):
                config_synced = False
            applied = bool(owned_exists and container_hardened and config_synced)
            needs_redeploy = bool(owned_exists and not applied)
            if applied:
                summary = "已启用闲置降唤醒（空 tmpfs 默认路径 + 关闭统计周期写盘）"
            elif needs_redeploy:
                summary = "当前为旧版部署，点击「重新部署受管容器」即可无损启用闲置降唤醒（保留配置与数据）"
            else:
                summary = "首次部署将默认启用闲置降唤醒（只读空 tmpfs 默认路径 + 关闭统计周期写盘）"
        else:
            container_hardened = bool(label_ok)
            cfg_path = self.engine_config_dir / "settings.json"
            config_synced = False
            try:
                if _path_present(cfg_path):
                    settings_text = read_regular_file_bytes(cfg_path, max_bytes=1024 * 1024).decode("utf-8")
                    config_synced = _has_motrix_idle_io_settings(settings_text)
            except (OSError, SecurityBoundaryError, UnicodeDecodeError):
                config_synced = False
            applied = bool(owned_exists and container_hardened and config_synced)
            needs_redeploy = bool(owned_exists and not applied)
            if applied:
                summary = "已启用闲置减写盘（aria2 会话保存间隔 3600 秒，保留任务切换与停机刷盘）"
            elif needs_redeploy:
                summary = "当前为旧版部署（默认 15 秒刷盘），点击「重新部署受管容器」即可无损切换（保留配置与数据）"
            else:
                summary = "首次部署将默认调整 aria2 会话保存间隔为 3600 秒以减少闲置 eMMC 写入"

        return {
            "profileVersion": MANAGED_IDLE_IO_PROFILE_VERSION,
            "applied": applied,
            "needsRedeploy": needs_redeploy,
            "configSynced": config_synced,
            "containerHardened": container_hardened,
            "summary": summary,
        }

    def get_managed_engine_status(self) -> dict[str, Any]:
        spec = self._engine_spec()
        d_rc, d_out, _ = self.cmd_runner([self.docker_bin, "version", "--format", "{{.Server.Version}}"], 8.0)
        docker_ready = d_rc == 0
        docker_ver = (d_out or "").strip().splitlines()[0].strip() if (docker_ready and d_out.strip()) else ""
        container = self._inspect_managed_container()
        meta = read_private_json(self.managed_engine_meta_file)
        if not isinstance(meta, dict):
            meta = None
        disk = self._probe_data_partition_space()
        bridge_nat = self.probe_bridge_nat_preflight()
        can_manage = bool(container["exists"] and container["ownershipVerified"])
        idle_io_hardening = self._probe_idle_io_hardening(container=container)
        return {
            "ok": True,
            "providerId": self.provider_id,
            "dockerReady": docker_ready,
            "dockerVersion": docker_ver,
            "managedEngine": {
                "providerId": self.provider_id,
                "containerName": spec["containerName"],
                "defaultImage": spec["defaultImage"],
                "recommendedImages": list(spec["recommendedImages"]),
                "loopbackBind": spec["loopbackBind"],
                "port": int(spec["port"]),
                "memoryLimit": spec["memoryLimit"],
                "pidsLimit": spec["pidsLimit"],
                "readOnlyRootFs": bool(spec["readOnly"]),
                "configDir": str(self.engine_config_dir),
                "dataMountLogical": self.sandbox.default_logical_root,
                "exists": bool(container["exists"]),
                "running": bool(container["running"]),
                "status": str(container["status"]),
                "image": str(container["image"] or (meta or {}).get("image") or ""),
                "ownershipVerified": bool(container["ownershipVerified"]),
                "canStart": bool(can_manage and not container["running"]),
                "canStop": bool(can_manage and container["running"]),
                "canUninstall": bool(can_manage or (not container["exists"] and meta is not None)),
                "metadataPresent": meta is not None,
                "idleIoHardening": idle_io_hardening,
            },
            "diskSpace": disk,
            "bridgeNat": bridge_nat,
            "operations": self.list_engine_operations(),
        }

    @staticmethod
    def _set_engine_config_owner(cfg_dir: Path, owner_ids: tuple[int, int]) -> None:
        # The previous engine UID owns private tokens, databases and saved sessions.
        # Walk only the stopped engine's config mount, never its downloads mount.
        for _, _, files, dir_fd in os.fwalk(cfg_dir, topdown=False):
            for name in files:
                st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                if stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and (st.st_uid, st.st_gid) != owner_ids:
                    os.chown(name, *owner_ids, dir_fd=dir_fd, follow_symlinks=False)
            st = os.fstat(dir_fd)
            if (st.st_uid, st.st_gid) != owner_ids:
                os.fchown(dir_fd, *owner_ids)

    def _sync_qbittorrent_managed_credentials(self, cfg_dir: Path) -> None:
        creds_path = (
            self.driver.credentials_file
            if isinstance(self.driver, QbittorrentWebApiDriver) and self.driver.credentials_file is not None
            else (self.state_dir / "qbittorrent-webui-credentials.json")
        )
        qb_dir = cfg_dir / "qBittorrent"
        qb_conf = qb_dir / "qBittorrent.conf"
        for p in (creds_path, cfg_dir, qb_dir, qb_conf):
            if p.is_symlink():
                raise SecurityBoundaryError("SYMLINK_FORBIDDEN", f"qBittorrent 配置路径不允许为符号链接: {p}")
        qb_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(qb_dir, 0o755)
        except OSError:
            pass

        existing_creds = read_private_json(creds_path, default=None) if _path_present(creds_path) else None
        creds_created = False
        if (
            isinstance(existing_creds, dict)
            and isinstance(existing_creds.get("password"), str)
            and existing_creds["password"].strip()
        ):
            username = str(existing_creds.get("username") or "admin").strip() or "admin"
            if any(ord(ch) < 32 or ord(ch) == 127 for ch in username):
                raise SecurityBoundaryError("INVALID_ENGINE_CREDENTIALS", "已保存的引擎用户名格式无效", 400)
            password = str(existing_creds["password"])
        else:
            username = "admin"
            password = secrets.token_urlsafe(24)
            _atomic_write_json_0600_fsync(
                creds_path,
                {"username": username, "password": password},
            )
            creds_created = True

        existing_ini = qb_conf.read_text(encoding="utf-8") if _path_present(qb_conf) else ""
        pw_hash = (
            _hash_qbittorrent_pbkdf2(password)
            if (creds_created or not _qb_password_matches(existing_ini, password))
            else None
        )
        updated_ini = _upsert_qbittorrent_ini(existing_ini, password_hash=pw_hash, username=username)
        atomic_write_private_bytes(qb_conf, updated_ini.encode("utf-8"), mode=0o600)

    def _sync_motrix_idle_settings(self, cfg_dir: Path) -> None:
        settings_path = cfg_dir / "settings.json"
        for p in (cfg_dir, settings_path):
            if p.is_symlink():
                raise SecurityBoundaryError("SYMLINK_FORBIDDEN", f"Motrix 配置路径不允许为符号链接: {p}")
        existing_text = (
            read_regular_file_bytes(settings_path, max_bytes=1024 * 1024).decode("utf-8")
            if _path_present(settings_path)
            else ""
        )
        updated = _upsert_motrix_settings_json(existing_text)
        atomic_write_private_bytes(settings_path, updated.encode("utf-8"), mode=0o644)
        try:
            os.chmod(cfg_dir, 0o750)
        except OSError:
            pass

    def _build_managed_run_argv(
        self,
        *,
        image_ref: str,
        host_data_root: Path,
        config_dir: Path,
        owner_ids: tuple[int, int] | None = None,
    ) -> list[str]:
        spec = self._engine_spec()
        data_posix = host_data_root.as_posix()
        cfg_posix = config_dir.as_posix()
        if "/bak" in f"{data_posix}/" or "/bak" in f"{cfg_posix}/":
            raise SecurityBoundaryError(
                "FORBIDDEN_BAK_MOUNT",
                "严禁挂载或访问 /nas/pool0/<owner>/bak 目录",
                int(HTTPStatus.FORBIDDEN),
            )
        argv: list[str] = [
            self.docker_bin,
            "run",
            "-d",
            "--name",
            str(spec["containerName"]),
            "--restart",
            "unless-stopped",
            "--network",
            "bridge",
            "-p",
            str(spec["loopbackBind"]),
            "--security-opt",
            "no-new-privileges:true",
            "--cap-drop",
            "ALL",
            "--memory",
            str(spec["memoryLimit"]),
            "--pids-limit",
            str(spec["pidsLimit"]),
            "--label",
            f"{MANAGED_CONTAINER_LABEL_KEY}=true",
            "--label",
            f"{MANAGED_PROVIDER_LABEL_KEY}={self.provider_id}",
            "--label",
            f"{MANAGED_IDLE_IO_LABEL_KEY}={MANAGED_IDLE_IO_PROFILE_VERSION}",
        ]
        if owner_ids is not None and spec.get("matchHostDataOwner"):
            argv.extend(["--user", f"{owner_ids[0]}:{owner_ids[1]}"])
        if spec["readOnly"]:
            argv.append("--read-only")
        if spec["tmpfs"]:
            argv.extend(["--tmpfs", str(spec["tmpfs"])])
        for cap in spec["capAdd"]:
            argv.extend(["--cap-add", str(cap)])
        for env_kv in spec["extraEnv"]:
            argv.extend(["-e", str(env_kv)])
        if owner_ids is not None and self.provider_id == "qbittorrent":
            argv.extend(["-e", f"PUID={owner_ids[0]}", "-e", f"PGID={owner_ids[1]}", "-e", "UMASK=007"])
        mount_target = str(spec.get("configMountTarget") or "/config")
        download_target = str(spec.get("downloadMountTarget") or "/downloads")
        argv.extend(
            [
                "-v",
                f"{data_posix}:{download_target}",
                "-v",
                f"{cfg_posix}:{mount_target}",
                image_ref,
            ]
        )
        return argv

    def _resolve_deploy_image(self, *, image_ref: str = "", mirror_prefix: str = "") -> str:
        spec = self._engine_spec()
        base_image = (image_ref or "").strip() or str(spec["defaultImage"])
        prefix = (mirror_prefix or "").strip().strip("/")
        if prefix:
            if "://" in prefix or any(ord(c) <= 32 for c in prefix) or prefix.startswith("-"):
                raise SecurityBoundaryError(
                    "INVALID_IMAGE_REF",
                    "镜像加速前缀格式非法（仅允许域名与路径前缀，不含协议头与空格）",
                    int(HTTPStatus.BAD_REQUEST),
                )
            combined = f"{prefix}/{base_image.lstrip('/')}"
        else:
            combined = base_image
        return validate_engine_image_ref(combined)

    def deploy_managed_engine(
        self,
        *,
        image_ref: str = "",
        mirror_prefix: str = "",
        _operation_id: str | None = None,
        _lock_held: bool = False,
    ) -> dict[str, Any]:
        final_image = self._resolve_deploy_image(image_ref=image_ref, mirror_prefix=mirror_prefix)
        spec = self._engine_spec()
        cname = str(spec["containerName"])
        if not _lock_held:
            acquired = self._engine_mutation_lock.acquire(blocking=False)
            if not acquired:
                active_view = self._find_active_engine_operation()
                raise OperationConflictError(
                    "ENGINE_OP_BUSY",
                    "当前已有下载引擎部署或生命周期任务正在执行，请稍后再试",
                    int(HTTPStatus.TOO_MANY_REQUESTS),
                    active_operation=active_view,
                )

        op_id = _operation_id
        owns_op = False
        try:
            if op_id is None:
                op_id, _ = self._create_engine_operation(kind="engine_deploy", target=final_image)
                owns_op = True
        except Exception:
            if not _lock_held:
                self._engine_mutation_lock.release()
            raise

        try:
            self._update_engine_operation_progress(
                op_id,
                stage="校验 /data 空间与数据池",
                progress_mode="indeterminate",
                detail=f"正在检查 /data 可用空间（最低 {MIN_DATA_PARTITION_FREE_BYTES // (1024 * 1024)} MiB）与数据池挂载",
            )
            # 1. Enforce /data >= 768 MiB free space threshold BEFORE pulling image
            disk = self._probe_data_partition_space()
            if not disk["available"] or not disk["sufficient"]:
                raise SecurityBoundaryError(
                    "INSUFFICIENT_DATA_SPACE",
                    f"/data 分区可用空间不足（当前 {disk['freeMiB']} MiB，低于最低门槛 {disk['minRequiredMiB']} MiB），已阻断镜像拉取以保护内置 eMMC。",
                    int(HTTPStatus.INSUFFICIENT_STORAGE),
                )

            # 2. Enforce data pool readiness and strictly scoped mounts (never bak/)
            self._update_engine_operation_progress(
                op_id,
                stage="准备受管配置目录",
                progress_mode="indeterminate",
                detail=f"配置目录：{self.engine_config_dir}",
            )
            self.sandbox.ensure_pool_ready()
            host_data_root = self.sandbox.data_root
            if self.engine_config_dir.is_symlink():
                raise SecurityBoundaryError(
                    "SYMLINK_FORBIDDEN",
                    "受管下载引擎配置目录不能为符号链接",
                    int(HTTPStatus.BAD_REQUEST),
                )
            owner_ids = resolve_data_owner_ids(host_data_root)
            if os.name == "posix" and owner_ids is None:
                raise SecurityBoundaryError(
                    "DATA_POOL_OWNER_UNKNOWN",
                    "无法解析机主账户及数据目录属组，请检查数据池后再部署下载引擎",
                    int(HTTPStatus.CONFLICT),
                )

            # 3. Refuse touching any pre-existing container lacking ownership labels
            existing = self._inspect_managed_container()
            if existing["exists"] and not existing["ownershipVerified"]:
                raise SecurityBoundaryError(
                    "UNMANAGED_CONTAINER_CONFLICT",
                    f"检测到同名外部容器 {cname} 缺少受管所有权标签，已拒绝覆盖或接管外部自建容器。",
                    int(HTTPStatus.CONFLICT),
                )

            # 4. Pull target image (shell=False, fixed argv)
            parser = DockerPullProgressParser()
            last_emit = [0.0]

            def _on_pull_chunk(stream_name: str, chunk: str) -> None:
                snap = parser.feed_text(chunk, stream=stream_name)
                if snap is None:
                    return
                now_mono = time.monotonic()
                if now_mono - last_emit[0] < 0.2:
                    return
                last_emit[0] = now_mono
                self._update_engine_operation_progress(
                    op_id,
                    stage=snap["stage"],
                    progress_mode=snap["progressMode"],
                    percent=snap["percent"],
                    detail=snap["detail"],
                )

            self._update_engine_operation_progress(
                op_id,
                stage="拉取受管引擎镜像",
                progress_mode="indeterminate",
                detail=f"目标镜像：{final_image}",
            )
            if self.cmd_runner is _default_sys_cmd_runner:
                p_rc, p_out, p_err = run_streaming_command(
                    [self.docker_bin, "pull", final_image],
                    600.0,
                    on_output_chunk=_on_pull_chunk,
                    missing_bin_code="DOCKER_BIN_MISSING",
                    missing_bin_message="未找到宿主机 Docker 客户端二进制或守护进程尚未就绪",
                    timeout_code="ENGINE_IMAGE_PULL_TIMEOUT",
                    timeout_message="拉取下载引擎镜像超时，请检查网络或配置镜像加速前缀后重试",
                )
            else:
                p_rc, p_out, p_err = self.cmd_runner([self.docker_bin, "pull", final_image], 600.0)
                if p_out:
                    parser.feed_text(p_out, stream="stdout")
                if p_err:
                    parser.feed_text(p_err, stream="stderr")
            final_snap = parser.flush() or parser.snapshot()
            if final_snap["progressMode"] == "determinate":
                self._update_engine_operation_progress(
                    op_id,
                    stage=final_snap["stage"],
                    progress_mode=final_snap["progressMode"],
                    percent=final_snap["percent"],
                    detail=final_snap["detail"],
                )
            if p_rc != 0:
                detail = (p_err or p_out or "").strip()[:220]
                raise SecurityBoundaryError(
                    "ENGINE_IMAGE_PULL_FAILED",
                    f"拉取镜像 {final_image} 失败{f': {detail}' if detail else ''}",
                    int(HTTPStatus.BAD_GATEWAY),
                )

            # 5. Replace prior owned container cleanly (preserving /downloads and /config)
            self._update_engine_operation_progress(
                op_id,
                stage="创建并启动受管容器",
                progress_mode="indeterminate",
                detail=f"正在启动受管容器 {cname}",
            )
            cfg_mode = 0o750 if self.provider_id == "motrix" else 0o755
            cfg_dir = ensure_private_dir(self.engine_config_dir, mode=cfg_mode)
            run_argv = self._build_managed_run_argv(
                image_ref=final_image,
                host_data_root=host_data_root,
                config_dir=cfg_dir,
                owner_ids=owner_ids,
            )
            def inspect(ref: str) -> dict[str, Any]:
                seen = self._inspect_managed_container(ref)
                if not seen["exists"]:
                    error = seen.get("inspectError", "").lower()
                    if "no such object" not in error and "no such container" not in error:
                        raise SecurityBoundaryError("ENGINE_RECOVERY_REQUIRED", f"无法确认容器 {ref} 的状态，已停止部署。", 409)
                elif not seen.get("id") or not seen.get("name"):
                    raise SecurityBoundaryError("ENGINE_RECOVERY_REQUIRED", "Docker 未返回可核验的容器身份。", 409)
                return seen

            def docker(*args: str, timeout: float = 30) -> str:
                rc, stdout, err = self.cmd_runner([self.docker_bin, *args], timeout)
                if rc:
                    raise SecurityBoundaryError("ENGINE_DEPLOY_FAILED", f"Docker {args[0]} 失败: {err.strip()[:200]}", 502)
                return stdout.strip()

            # Names may be reused while pulling; mutate a previously verified ID only.
            current = inspect(cname)
            old_id = existing.get("id") or ""
            if (current["exists"] != existing["exists"] or old_id != current.get("id", "")
                    or (current["exists"] and not current["ownershipVerified"])):
                raise SecurityBoundaryError("UNMANAGED_CONTAINER_CONFLICT", "拉取期间同名容器已变化，请刷新后重试。", 409)
            def state_matches(seen: dict[str, Any], running: bool) -> bool:
                return (seen["running"] is running
                        and seen["status"] in (("running",) if running else ("created", "exited")))

            was_running = current["running"]
            if old_id and not state_matches(current, was_running):
                raise SecurityBoundaryError("ENGINE_STATE_CONFLICT",
                    "旧容器不处于正常运行或停止状态，未执行替换；请先确认容器状态。", 409)
            attempt = secrets.token_hex(12)
            backup_name = f"{cname}-previous-{attempt}" if old_id else ""
            attempt_label = "io.xiaomi.pluginhub.deploy-attempt"
            run_argv[2:2] = ["--label", f"{attempt_label}={attempt}"]
            prior_config_owner = None
            old_meta = (read_regular_file_bytes(self.managed_engine_meta_file)
                        if _path_present(self.managed_engine_meta_file) else None)
            metadata_attempted = False
            candidate_id = ""
            def candidate_matches(seen: dict[str, Any]) -> bool:
                return bool(seen.get("ownershipVerified") and seen.get("labels", {}).get(attempt_label) == attempt
                            and (not candidate_id or seen["id"] == candidate_id))

            def confirm_candidate() -> None:
                seen = inspect(cname)
                if not candidate_id or not candidate_matches(seen) or not state_matches(seen, True):
                    raise SecurityBoundaryError("ENGINE_DEPLOY_FAILED", "新容器身份或运行状态未通过确认。", 502)

            try:
                if was_running:
                    docker("stop", old_id)
                if self.provider_id == "qbittorrent":
                    self._sync_qbittorrent_managed_credentials(cfg_dir)
                elif self.provider_id == "motrix":
                    self._sync_motrix_idle_settings(cfg_dir)
                if owner_ids is not None and hasattr(os, "geteuid") and os.geteuid() == 0:
                    if old_id:
                        st = cfg_dir.stat()
                        prior_config_owner = (st.st_uid, st.st_gid)
                    self._set_engine_config_owner(cfg_dir, owner_ids)
                if old_id:
                    docker("rename", old_id, backup_name)
                run_output = docker(*run_argv[1:], timeout=60)
                candidate_id = next((line for line in reversed(run_output.splitlines())
                                     if re.fullmatch(r"[0-9a-f]{12,64}", line)), "")
                confirm_candidate()
                self._update_engine_operation_progress(
                    op_id, stage="核验运行状态", progress_mode="indeterminate",
                    detail=f"正在写入元数据并核验 {cname} 状态",
                )
                metadata_attempted = True
                _atomic_write_json_0600_fsync(self.managed_engine_meta_file, {
                    "providerId": self.provider_id, "containerName": cname, "image": final_image,
                    "loopbackBind": spec["loopbackBind"], "configDir": str(cfg_dir),
                    "dataRoot": str(host_data_root), "deployedAtMs": int(self.wall_clock() * 1000),
                })
                status_payload = self.get_managed_engine_status()
                status_engine = status_payload["managedEngine"]
                if not (status_engine["metadataPresent"] and state_matches(status_engine, True) and status_engine["ownershipVerified"]):
                    raise SecurityBoundaryError("ENGINE_DEPLOY_FAILED", "新引擎最终状态未通过确认。", 502)
                confirm_candidate()
            except Exception:
                try:
                    if metadata_attempted:
                        if old_meta is None:
                            self.managed_engine_meta_file.unlink(missing_ok=True)
                        elif (not _path_present(self.managed_engine_meta_file)
                              or read_regular_file_bytes(self.managed_engine_meta_file) != old_meta):
                            atomic_write_private_bytes(self.managed_engine_meta_file, old_meta, mode=0o600)
                    candidate = inspect(candidate_id or cname)
                    if candidate_matches(candidate):
                        docker("rm", "-f", candidate["id"])
                    if old_id:
                        old = inspect(old_id)
                        if not old.get("ownershipVerified") or old["name"] not in (cname, backup_name):
                            raise RuntimeError("无法确认旧容器位置")
                        if old["name"] == backup_name:
                            docker("rename", old_id, cname)  # occupied names fail without replacing anything
                        if prior_config_owner is not None:
                            self._set_engine_config_owner(cfg_dir, prior_config_owner)
                        if was_running and not old["running"]:
                            docker("start", old_id)
                        restored = inspect(cname)
                        if restored.get("id") != old_id or not state_matches(restored, was_running):
                            raise RuntimeError("旧容器未恢复原运行状态")
                except Exception as recovery_exc:
                    hint = f"旧容器 ID {old_id}，预留名称 {backup_name}。" if old_id else ""
                    raise SecurityBoundaryError("ENGINE_RECOVERY_REQUIRED",
                        f"部署失败，无法确认已恢复。{hint}请查看受管容器状态。", 409) from recovery_exc
                raise

            engine_label = "qBittorrent" if self.provider_id == "qbittorrent" else "Motrix"
            self._update_engine_operation_progress(
                op_id,
                detail=f"受管 {engine_label} 引擎容器（{cname}）已部署并启动",
            )
            res = {
                "ok": True,
                "operationId": op_id,
                "operationStatus": "succeeded",
                "image": final_image,
                "engineStatus": status_payload,
            }
            if backup_name:
                rc, _, _ = self.cmd_runner([self.docker_bin, "rm", old_id], 30.0)
                if rc:
                    res["retainedPreviousContainer"] = backup_name
            if owns_op:
                self._finish_engine_operation_success(op_id, res)
            _dl_log(self.provider_id, logging.INFO, "engine_deploy_ok", image=final_image, container=cname, persist=True)
            return res
        except Exception as exc:
            _dl_log(
                self.provider_id,
                logging.ERROR,
                "engine_deploy_failed",
                image=final_image,
                container=cname,
                error_code=getattr(exc, "code", None),
                exc_type=type(exc).__name__,
                persist=True,
            )
            if owns_op and op_id is not None:
                self._finish_engine_operation_error(op_id, exc)
            raise
        finally:
            if not _lock_held:
                self._engine_mutation_lock.release()

    def start_engine_deploy_operation(
        self,
        *,
        image_ref: str = "",
        mirror_prefix: str = "",
        wait_timeout_sec: float | None = None,
    ) -> tuple[int, dict[str, Any]]:
        final_image = self._resolve_deploy_image(image_ref=image_ref, mirror_prefix=mirror_prefix)
        if not self._engine_mutation_lock.acquire(blocking=False):
            active_view = self._find_active_engine_operation()
            raise OperationConflictError(
                "ENGINE_OP_BUSY",
                "当前已有下载引擎部署或生命周期任务正在执行，请稍后再试",
                int(HTTPStatus.TOO_MANY_REQUESTS),
                active_operation=active_view,
            )
        return self._run_tracked_engine_operation(
            kind="engine_deploy",
            target=final_image,
            wait_timeout_sec=wait_timeout_sec,
            on_finally=self._engine_mutation_lock.release,
            runner_fn=lambda op_id: self.deploy_managed_engine(
                image_ref=final_image,
                _operation_id=op_id,
                _lock_held=True,
            ),
        )

    def managed_engine_action(self, *, action: str) -> dict[str, Any]:
        cleaned = (action or "").strip().lower()
        if cleaned not in ("start", "stop"):
            raise SecurityBoundaryError(
                "INVALID_ENGINE_ACTION",
                "仅支持 start 或 stop 操作",
                int(HTTPStatus.BAD_REQUEST),
            )
        spec = self._engine_spec()
        cname = str(spec["containerName"])
        acquired = self._engine_mutation_lock.acquire(blocking=False)
        if not acquired:
            raise OperationConflictError(
                "ENGINE_OP_BUSY",
                "当前已有下载引擎操作正在执行，请稍后再试",
                int(HTTPStatus.TOO_MANY_REQUESTS),
                active_operation=self._find_active_engine_operation(),
            )
        try:
            existing = self._inspect_managed_container()
            if not existing["exists"]:
                raise SecurityBoundaryError(
                    "ENGINE_NOT_INSTALLED",
                    "当前尚未部署受管下载引擎容器",
                    int(HTTPStatus.CONFLICT),
                )
            if not existing["ownershipVerified"]:
                raise SecurityBoundaryError(
                    "CONTAINER_NOT_MANAGED",
                    f"容器 {cname} 缺少受管所有权标签，已拒绝执行 {cleaned} 以防误操作外部自建容器",
                    int(HTTPStatus.FORBIDDEN),
                )
            rc, _, err = self.cmd_runner([self.docker_bin, cleaned, cname], 30.0)
            if rc != 0:
                _dl_log(self.provider_id, logging.ERROR, "engine_action_failed", action=cleaned, container=cname, rc=rc, persist=True)
                raise SecurityBoundaryError(
                    "ENGINE_ACTION_FAILED",
                    f"执行容器 {cleaned} 失败: {(err or '').strip()[:200]}",
                    int(HTTPStatus.INTERNAL_SERVER_ERROR),
                )
            _dl_log(self.provider_id, logging.INFO, "engine_action_ok", action=cleaned, container=cname, persist=True)
            return {
                "ok": True,
                "action": cleaned,
                "engineStatus": self.get_managed_engine_status(),
            }
        finally:
            self._engine_mutation_lock.release()

    def uninstall_managed_engine(self) -> dict[str, Any]:
        spec = self._engine_spec()
        cname = str(spec["containerName"])
        acquired = self._engine_mutation_lock.acquire(blocking=False)
        if not acquired:
            raise OperationConflictError(
                "ENGINE_OP_BUSY",
                "当前已有下载引擎操作正在执行，请稍后再试",
                int(HTTPStatus.TOO_MANY_REQUESTS),
                active_operation=self._find_active_engine_operation(),
            )
        try:
            existing = self._inspect_managed_container()
            has_meta = self.managed_engine_meta_file.is_file() and not self.managed_engine_meta_file.is_symlink()
            if existing["exists"] and not existing["ownershipVerified"]:
                raise SecurityBoundaryError(
                    "CONTAINER_NOT_MANAGED",
                    f"检测到外部同名容器 {cname} 缺少受管所有权标签，已拒绝卸载以防误删用户自建容器",
                    int(HTTPStatus.FORBIDDEN),
                )
            if not existing["exists"] and not has_meta:
                raise SecurityBoundaryError(
                    "ENGINE_NOT_INSTALLED",
                    "当前未安装由本插件受管的下载引擎容器",
                    int(HTTPStatus.CONFLICT),
                )
            if existing["exists"]:
                rc, _, err = self.cmd_runner([self.docker_bin, "rm", "-f", cname], 30.0)
                if rc != 0:
                    _dl_log(self.provider_id, logging.ERROR, "engine_uninstall_failed", container=cname, rc=rc, persist=True)
                    raise SecurityBoundaryError(
                        "ENGINE_UNINSTALL_FAILED",
                        f"卸载受管容器失败: {(err or '').strip()[:200]}",
                        int(HTTPStatus.INTERNAL_SERVER_ERROR),
                    )
            if has_meta:
                self.managed_engine_meta_file.unlink(missing_ok=True)
            _dl_log(self.provider_id, logging.INFO, "engine_uninstall_ok", container=cname, persist=True)
            return {
                "ok": True,
                "removed": True,
                "preservedDataRoot": self.sandbox.default_logical_root,
                "preservedConfigDir": str(self.engine_config_dir),
                "engineStatus": self.get_managed_engine_status(),
            }
        finally:
            self._engine_mutation_lock.release()

    def set_bridge_nat_enabled(self, *, enabled: bool, confirm_nat_mutation: bool) -> dict[str, Any]:
        if not isinstance(enabled, bool):
            raise SecurityBoundaryError(
                "INVALID_BOOLEAN",
                "字段 enabled 必须为布尔值",
                int(HTTPStatus.BAD_REQUEST),
            )
        if confirm_nat_mutation is not True:
            raise SecurityBoundaryError(
                "NAT_CONFIRMATION_REQUIRED",
                "修改宿主机 docker0 出网 NAT 规则必须经过机主显式二次确认（confirmNatMutation=true）",
                int(HTTPStatus.BAD_REQUEST),
            )
        acquired = self._engine_mutation_lock.acquire(blocking=False)
        if not acquired:
            raise OperationConflictError(
                "ENGINE_OP_BUSY",
                "当前已有引擎或网络配置任务正在执行，请稍后再试",
                int(HTTPStatus.TOO_MANY_REQUESTS),
                active_operation=self._find_active_engine_operation(),
            )
        try:
            persisted = self._read_nat_persisted_state() or {}
            previous = persisted.get("docker0Cidr") if persisted.get("enabled") else None
            cidr = self._detect_docker0_cidr() if enabled or not previous else previous
            if enabled and previous and cidr and previous != cidr:
                raise SecurityBoundaryError("BRIDGE_CIDR_CHANGED", "docker0 网段已更改，请先撤销旧规则再启用。", 409)
            if not cidr:
                raise SecurityBoundaryError(
                    "BRIDGE_CIDR_UNAVAILABLE",
                    "未能探测到合法的 RFC1918 docker0 网段，已中止 NAT 规则变更",
                    int(HTTPStatus.CONFLICT),
                )
            validated_cidr = validate_rfc1918_bridge_cidr(cidr)
            rule_spec = ["-s", validated_cidr, "!", "-o", "docker0", "-j", "MASQUERADE"]
            if enabled:
                chk_rc, _, _ = self.cmd_runner(
                    [self.iptables_bin, "-t", "nat", "-C", "POSTROUTING", *rule_spec],
                    10.0,
                )
                if chk_rc not in (0, 1):
                    raise SecurityBoundaryError("BRIDGE_NAT_CHECK_FAILED", "无法确认 docker0 NAT 规则状态", 503)
                if chk_rc == 1:
                    add_rc, _, add_err = self.cmd_runner(
                        [self.iptables_bin, "-t", "nat", "-A", "POSTROUTING", *rule_spec],
                        10.0,
                    )
                    if add_rc != 0:
                        raise SecurityBoundaryError(
                            "BRIDGE_NAT_APPLY_FAILED",
                            f"写入 docker0 POSTROUTING MASQUERADE 规则失败: {(add_err or '').strip()[:200]}",
                            int(HTTPStatus.INTERNAL_SERVER_ERROR),
                        )
            else:
                for _ in range(8):
                    chk_rc, _, _ = self.cmd_runner(
                        [self.iptables_bin, "-t", "nat", "-C", "POSTROUTING", *rule_spec],
                        10.0,
                    )
                    if chk_rc == 1:
                        break
                    if chk_rc != 0:
                        raise SecurityBoundaryError("BRIDGE_NAT_CHECK_FAILED", "无法确认 docker0 NAT 规则状态", 503)
                    del_rc, _, del_err = self.cmd_runner(
                        [self.iptables_bin, "-t", "nat", "-D", "POSTROUTING", *rule_spec],
                        10.0,
                    )
                    if del_rc != 0:
                        raise SecurityBoundaryError(
                            "BRIDGE_NAT_REVOKE_FAILED",
                            f"撤销 docker0 POSTROUTING MASQUERADE 规则失败: {(del_err or '').strip()[:200]}",
                            int(HTTPStatus.INTERNAL_SERVER_ERROR),
                        )
                else:
                    chk_rc, _, _ = self.cmd_runner(
                        [self.iptables_bin, "-t", "nat", "-C", "POSTROUTING", *rule_spec], 10.0)
                    if chk_rc != 1:
                        raise SecurityBoundaryError("BRIDGE_NAT_REVOKE_FAILED", "未能确认 docker0 NAT 规则已全部撤销", 409)
            try:
                _atomic_write_json_0600_fsync(
                    self.nat_state_file,
                    {
                        "enabled": bool(enabled),
                        "docker0Cidr": validated_cidr,
                        "updatedBy": self.provider_id,
                        "updatedAtMs": int(self.wall_clock() * 1000),
                    },
                )
            except OSError as exc:
                raise SecurityBoundaryError("BRIDGE_NAT_STATE_SAVE_FAILED",
                    "本机 NAT 规则已变更，但状态记录写入失败。请检查存储，并刷新查看实际规则。", 503) from exc
            _dl_log(self.provider_id, logging.INFO, "bridge_nat_updated", enabled=bool(enabled), persist=True)
            return {
                "ok": True,
                "enabled": bool(enabled),
                "docker0Cidr": validated_cidr,
                "bridgeNat": self.probe_bridge_nat_preflight(),
            }
        finally:
            self._engine_mutation_lock.release()


class DownloadHTTPServer(ZeroTrustPluginHTTPServer):
    def __init__(
        self,
        address: tuple[str, int] | str | Path,
        *,
        backend: DownloadBackend,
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
    ) -> None:
        self.backend = backend
        pid = backend.provider_id
        hdr_name = "X-Qbittorrent-Session" if pid == "qbittorrent" else "X-Motrix-Session"
        super().__init__(
            address,
            DownloadRequestHandler,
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
            health_paths=("/healthz",),
            default_dedicated_socket=default_dedicated_socket,
            update_readiness_provider=(None if health_only else backend.update_readiness),
        )


class DownloadRequestHandler(ZeroTrustPluginRequestHandler):
    @property
    def dl_server(self) -> DownloadHTTPServer:
        return self.server  # type: ignore[return-value]

    @staticmethod
    def _opt_str(body: dict[str, Any], key: str, *, default: str = "") -> str:
        if key not in body or body[key] is None:
            return default
        val = body[key]
        if not isinstance(val, str):
            raise SecurityBoundaryError("INVALID_FIELD_TYPE", f"字段 {key} 必须为字符串", int(HTTPStatus.BAD_REQUEST))
        return val

    def handle_api_get(self, base_prefix: str, sub_path: str, query: str) -> None:
        params = urllib.parse.parse_qs(query)
        if sub_path in ("/api/status", "/api/tasks"):
            if not self._require_auth(mutate=False):
                return
            flt = params.get("filter", ["all"])[0]
            self._send_json(HTTPStatus.OK, self.dl_server.backend.get_status(task_filter=flt))
            return
        if sub_path == "/api/directories":
            if not self._require_auth(mutate=False):
                return
            parent = params.get("parent", [""])[0]
            self._send_json(
                HTTPStatus.OK,
                {"ok": True, "directories": self.dl_server.backend.sandbox.list_directories(parent)},
            )
            return
        if sub_path == "/api/engine/status":
            if not self._require_auth(mutate=False):
                return
            self._send_json(HTTPStatus.OK, self.dl_server.backend.get_managed_engine_status())
            return
        if sub_path == "/api/engine/operations":
            if not self._require_auth(mutate=False):
                return
            op_id = (params.get("id", [""])[0] or "").strip()
            if op_id:
                self._send_json(HTTPStatus.OK, self.dl_server.backend.get_engine_operation(op_id))
            else:
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "operations": self.dl_server.backend.list_engine_operations()},
                )
            return
        super().handle_api_get(base_prefix, sub_path, query)

    def handle_api_post(self, base_prefix: str, sub_path: str) -> None:
        if sub_path == "/api/limits":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(allowed_keys={"downloadLimitMib", "uploadLimitMib"})
            limits = self.dl_server.backend.update_speed_limits(
                download_limit_mib=body.get("downloadLimitMib"),
                upload_limit_mib=body.get("uploadLimitMib"),
            )
            self._send_json(HTTPStatus.OK, {"ok": True, "speedLimits": limits})
            return

        if sub_path == "/api/limits/schedule":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                allowed_keys={"enabled", "altDownloadLimitMib", "altUploadLimitMib", "windows"}
            )
            res = self.dl_server.backend.update_speed_schedule(
                enabled=body.get("enabled"),
                alt_download_limit_mib=body.get("altDownloadLimitMib"),
                alt_upload_limit_mib=body.get("altUploadLimitMib"),
                windows=body.get("windows"),
            )
            self._send_json(HTTPStatus.OK, {"ok": True, **res})
            return

        if sub_path == "/api/directories/mkdir":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(allowed_keys={"parentPath", "name"})
            parent = self._opt_str(body, "parentPath") or self.dl_server.backend.sandbox.default_logical_root
            created = self.dl_server.backend.sandbox.create_subdirectory(
                parent,
                self._opt_str(body, "name"),
            )
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "path": created,
                    "directories": self.dl_server.backend.sandbox.list_directories(parent),
                },
            )
            return

        if sub_path == "/api/tasks":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(allowed_keys={"sourceUri", "savePath"})
            task = self.dl_server.backend.create_task(
                source_uri=self._opt_str(body, "sourceUri"),
                save_path=self._opt_str(body, "savePath"),
            )
            self._send_json(HTTPStatus.OK, {"ok": True, "task": task})
            return

        if sub_path == "/api/tasks/batch":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                max_bytes=MAX_BATCH_URI_REQUEST_BYTES,
                allowed_keys={"sourceUris", "savePath"},
            )
            res = self.dl_server.backend.create_tasks_batch(
                source_uris=body.get("sourceUris"),  # type: ignore[arg-type]
                save_path=self._opt_str(body, "savePath"),
            )
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/tasks/torrent":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                max_bytes=MAX_TORRENT_REQUEST_BYTES,
                allowed_keys={"torrents", "savePath"},
            )
            res = self.dl_server.backend.create_torrent_tasks(
                torrents=body.get("torrents"),  # type: ignore[arg-type]
                save_path=self._opt_str(body, "savePath"),
            )
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/tasks/bulk-action":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                max_bytes=64 * 1024,
                allowed_keys={"taskIds", "action"},
            )
            res = self.dl_server.backend.bulk_mutate_tasks(
                task_ids=body.get("taskIds"),  # type: ignore[arg-type]
                action=self._opt_str(body, "action"),
            )
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/tasks/action":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                allowed_keys={"taskId", "action", "deleteWithFiles", "expectedCompleted"}
            )
            task_id_val = self._opt_str(body, "taskId")
            action_val = self._opt_str(body, "action")
            del_files = body.get("deleteWithFiles", False)
            if not isinstance(del_files, bool):
                raise SecurityBoundaryError("INVALID_BOOLEAN", "deleteWithFiles 必须为布尔值", int(HTTPStatus.BAD_REQUEST))
            expected = body.get("expectedCompleted", False)
            if not isinstance(expected, bool):
                raise SecurityBoundaryError("INVALID_BOOLEAN", "expectedCompleted 必须为布尔值", int(HTTPStatus.BAD_REQUEST))
            res = self.dl_server.backend.mutate_task(
                task_id=task_id_val,
                action=action_val,
                delete_with_files=del_files,
                expected_completed=expected,
            )
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/tasks/orphans/clear":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(allowed_keys={"deleteTempFiles"})
            del_temp = body.get("deleteTempFiles", False)
            if not isinstance(del_temp, bool):
                raise SecurityBoundaryError(
                    "INVALID_BOOLEAN", "deleteTempFiles 必须为布尔值", int(HTTPStatus.BAD_REQUEST)
                )
            res = self.dl_server.backend.clear_orphan_tasks(delete_temp_files=del_temp)
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/engine/deploy":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                max_bytes=4096,
                allowed_keys={"image", "mirrorPrefix", "waitTimeoutSec"},
            )
            raw_wait = body.get("waitTimeoutSec")
            wait_sec: float | None = None
            if raw_wait is not None:
                if isinstance(raw_wait, bool) or not isinstance(raw_wait, (int, float)) or not math.isfinite(raw_wait) or raw_wait < 0:
                    raise SecurityBoundaryError("INVALID_FIELD_TYPE", "字段 waitTimeoutSec 必须为非负数字", int(HTTPStatus.BAD_REQUEST))
                wait_sec = float(raw_wait)
            try:
                status_code, res = self.dl_server.backend.start_engine_deploy_operation(
                    image_ref=self._opt_str(body, "image"),
                    mirror_prefix=self._opt_str(body, "mirrorPrefix"),
                    wait_timeout_sec=wait_sec,
                )
            except OperationConflictError as exc:
                self._send_json(
                    exc.status,
                    {
                        "ok": False,
                        "errorCode": exc.code,
                        "error": exc.message,
                        **({"activeOperation": exc.active_operation} if exc.active_operation else {}),
                    },
                )
                return
            self._send_json(status_code, res)
            return

        if sub_path == "/api/engine/action":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(max_bytes=2048, allowed_keys={"action"})
            try:
                res = self.dl_server.backend.managed_engine_action(action=self._opt_str(body, "action"))
            except OperationConflictError as exc:
                self._send_json(
                    exc.status,
                    {
                        "ok": False,
                        "errorCode": exc.code,
                        "error": exc.message,
                        **({"activeOperation": exc.active_operation} if exc.active_operation else {}),
                    },
                )
                return
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/engine/uninstall":
            if not self._require_auth(mutate=True):
                return
            self._read_json_object(max_bytes=1024, allowed_keys=set())
            try:
                res = self.dl_server.backend.uninstall_managed_engine()
            except OperationConflictError as exc:
                self._send_json(
                    exc.status,
                    {
                        "ok": False,
                        "errorCode": exc.code,
                        "error": exc.message,
                        **({"activeOperation": exc.active_operation} if exc.active_operation else {}),
                    },
                )
                return
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/engine/bridge-nat":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                max_bytes=2048,
                allowed_keys={"enabled", "confirmNatMutation"},
            )
            enabled_val = body.get("enabled")
            confirm_val = body.get("confirmNatMutation")
            if not isinstance(enabled_val, bool):
                raise SecurityBoundaryError("INVALID_BOOLEAN", "字段 enabled 必须为布尔值", int(HTTPStatus.BAD_REQUEST))
            try:
                res = self.dl_server.backend.set_bridge_nat_enabled(
                    enabled=enabled_val,
                    confirm_nat_mutation=(confirm_val is True),
                )
            except OperationConflictError as exc:
                self._send_json(
                    exc.status,
                    {
                        "ok": False,
                        "errorCode": exc.code,
                        "error": exc.message,
                        **({"activeOperation": exc.active_operation} if exc.active_operation else {}),
                    },
                )
                return
            self._send_json(HTTPStatus.OK, res)
            return

        super().handle_api_post(base_prefix, sub_path)


def run_download_cli(
    provider_id: str,
    default_port: int,
    default_socket: str,
    argv: list[str] | None = None,
) -> int:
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
        default=Path(os.environ.get("STATIC_DIR", "").strip() or f"/data/plugin/{provider_id}/current/ui"),
    )
    parser.add_argument("--pool-mount", type=Path, default=Path(os.environ.get("POOL_MOUNT", "").strip() or "/nas/pool0"))
    parser.add_argument("--user-id", default=os.environ.get("NAS_USER_ID", "").strip() or "u10001")
    parser.add_argument("--docker-bin", default=os.environ.get("DOCKER_BIN", "").strip() or "/data/docker/docker")
    parser.add_argument(
        "--engine-config-dir",
        type=Path,
        default=Path(os.environ.get("ENGINE_CONFIG_DIR", "").strip() or f"/data/plugin/{provider_id}/engine-config"),
    )
    parser.add_argument(
        "--nat-state-file",
        type=Path,
        default=Path(os.environ.get("BRIDGE_NAT_STATE_FILE", "").strip() or str(DEFAULT_BRIDGE_NAT_STATE_FILE)),
    )
    parser.add_argument(
        "--data-partition-probe",
        type=Path,
        default=Path(os.environ.get("DATA_PARTITION_PROBE", "").strip() or "/data"),
    )
    _raw_na = os.environ.get("NATIVE_ACCESS_FILE", "").strip()
    parser.add_argument("--native-access-file", type=Path, default=None)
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
    effective_na = args.native_access_file if args.native_access_file is not None else (Path(_raw_na) if _raw_na else None)
    admin_users, proxy_token = load_native_access_and_proxy_token(
        native_access_file=effective_na,
        proxy_token_file=args.proxy_token_file,
        owner_uid=owner_uid,
        optional_native_access=(args.native_access_file is None and bool(_raw_na)),
    )

    driver = build_default_download_driver(
        provider_id,
        engine_config_dir=args.engine_config_dir,
        state_dir=args.state_dir,
        host_data_root=args.pool_mount / owner_uid / "data",
    )
    engine_api_url = str(getattr(driver, "api_url", "") or "")
    if engine_api_url:
        try:
            parsed_engine = urllib.parse.urlparse(engine_api_url)
            raw_engine_port = parsed_engine.port
            engine_host = (parsed_engine.hostname or "").lower()
        except ValueError as exc:
            raise SystemExit(
                f"Invalid upstream {provider_id} engine API URL: {engine_api_url}"
            ) from exc
        engine_port = (
            raw_engine_port
            if raw_engine_port is not None
            else (443 if parsed_engine.scheme.lower() == "https" else 80)
        )
        loopback_hosts = {"127.0.0.1", "localhost", "::1", "0.0.0.0", "::"}
        if (
            int(args.port) == int(engine_port)
            and engine_host in loopback_hosts
            and str(args.host).strip().lower() in loopback_hosts
        ):
            raise SystemExit(
                f"Listener port {args.port} collides with upstream {provider_id} engine API ({engine_api_url})"
            )
    backend = DownloadBackend(
        provider_id=provider_id,
        state_dir=args.state_dir,
        pool_mount=args.pool_mount,
        owner_id=owner_uid,
        driver=driver,
        require_pool_ready=True,
        require_pool_mount=not args.dev,
        start_reconciler=True,
        docker_bin=args.docker_bin,
        engine_config_dir=args.engine_config_dir,
        nat_state_file=args.nat_state_file,
        data_partition_probe_path=args.data_partition_probe,
    )

    try:
        with sigterm_shutdown_context() as (stop_requested, register_active_server, dispatched_box):
            if not args.dev and args.unix_socket and hasattr(socket, "AF_UNIX"):
                unix_srv: DownloadHTTPServer | None = None
                health_srv: DownloadHTTPServer | None = None
                health_thread: threading.Thread | None = None
                health_started = False
                try:
                    unix_srv = DownloadHTTPServer(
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
                    )
                    health_srv = DownloadHTTPServer(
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

            srv: DownloadHTTPServer | None = None
            try:
                srv = DownloadHTTPServer(
                    (args.host, args.port),
                    backend=backend,
                    ui_dir=args.ui_dir,
                    user_id=owner_uid,
                    admin_users=admin_users,
                    dev=args.dev,
                    trusted_proxy=bool(args.dev),
                    proxy_token=None,
                    cgi_proxy_token=None,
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

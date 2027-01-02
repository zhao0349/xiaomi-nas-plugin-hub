"""URI, SSRF, bencode, speed schedule, path mapping, and Docker validation helpers."""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import math
import os
import re
import secrets
import socket
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from http import HTTPStatus
from pathlib import Path, PurePosixPath
from typing import Any

from shared.plugin_runtime.security_io import (
    WINDOWS_RESERVED_DEVICE_NAMES,
    SecurityBoundaryError,
    is_forbidden_ssrf_ip,
    unwrap_ip_addresses,
)

try:
    from hub import log_utils as _dl_log_utils
except ImportError:  # pragma: no cover - isolated fallback
    _dl_log_utils = None  # type: ignore[assignment]


def _dl_log(provider_id: str, level: int, event: str, *, persist: bool = False, **fields: Any) -> None:
    if _dl_log_utils is not None and _dl_log_utils.persistent_log_filename(provider_id):
        _dl_log_utils.log_event(_dl_log_utils.get_service_logger(provider_id), level, event, persist=persist, **fields)


PENDING_TAG_PREFIX = "pending-tag:"
MOTRIX_BTIH_WATCH_PREFIX = f"{PENDING_TAG_PREFIX}motrix-btih:"
MOTRIX_FOLLOWUP_WATCH_TTL_SEC = 30
CANCEL_PAUSE_RETRY_SEC = 30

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
_RFC1918_IPV4_NETS = (
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
)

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


def _parse_torrent_metadata(raw_bytes: bytes) -> tuple[str | None, str | None]:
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

"""Custom third-party Docker / local Web app cards, discovery, probe, and signed proxy cookies."""

from __future__ import annotations

import base64
import functools
import hashlib
import hmac
import http.client
import logging
import os
import re
import secrets
import socket
import ssl
import stat
import struct
import threading
import time
import urllib.parse
import zlib
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from types import MappingProxyType
from typing import Any
from collections.abc import Callable, Collection, Iterable, Mapping

from shared.plugin_runtime import log_utils
from .installer import HubError
from .manifest import RESERVED_FIRST_PARTY_PROJECTION_IDS
from .native_entry import _norm_uid
from .registry import atomic_write_json
from shared.plugin_runtime.security import SecurityBoundaryError, derive_domain_key, read_regular_file_bytes

WEB_APP_ID_MIN = 12001
WEB_APP_ID_MAX = 12999
MAX_WEB_APPS = 64
WEB_APP_KEY_PREFIX = "xmhubweb"
WEB_APP_KEY_RE = re.compile(r"^xmhubweb(12[0-9]{3})$")
WEB_APP_SCHEMA_VERSION = 1

OPEN_MODES = frozenset({"proxy_direct", "proxy_rewrite_base", "redirect"})
SCHEMES = frozenset({"http", "https"})

WEB_APP_COOKIE_PREFIX = "xmhub_webapp_"
WEB_APP_COOKIE_TTL_SEC = 12 * 3600
WEB_APP_COOKIE_RENEW_THRESHOLD_SEC = 6 * 3600
WEB_APP_COOKIE_MAX_CHARS = 384

MAX_ICON_UPLOAD_BYTES = 512 * 1024
MAX_ICON_BASE64_CHARS = 720 * 1024
MAX_PROBE_BODY_BYTES = 512 * 1024
MAX_FAVICON_BYTES = 256 * 1024
MAX_WEB_APPS_FILE_BYTES = 1024 * 1024

WEB_APPS_FILENAME = "web-apps.json"
WEBAPP_ICONS_DIRNAME = "webapp-icons"
DEFAULT_DOCKER_SOCKET_CANDIDATES: tuple[str, ...] = ("/var/run/docker.sock", "/run/docker.sock")
DOCKER_ENGINE_API_VERSION = "v1.41"

HUB_RESERVED_PORTS = frozenset({18119, 18443})
RESERVED_PORTS_CACHE_TTL_SEC = 2.0
HUB_SELF_APP_ID = 11002
ENTRY_PATH_RE = re.compile(r"^/[A-Za-z0-9._~/-]{0,127}$")
_SAFE_COOKIE_EPOCH_RE = re.compile(r"^[0-9a-f]{16,64}$")

_ROOT_ASSET_PREFIXES: tuple[str, ...] = (
    "/assets/",
    "/_next/",
    "/static/",
    "/_app/",
    "/dist/",
    "/js/",
    "/css/",
    "/manifest.json",
    "/packs/",
)

_IMAGE_MIME_WHITELIST: frozenset[str] = frozenset({
    "image/png",
    "image/jpeg",
    "image/jpg",
    "image/webp",
    "image/x-icon",
    "image/vnd.microsoft.icon",
    "image/svg+xml",
})

# Built-in presets for well-known self-hosted Docker web apps.
WEB_APP_PRESETS: tuple[dict[str, Any], ...] = (
    {
        "id": "portainer",
        "label": "Portainer",
        "keywords": ("portainer/portainer", "portainer-ce", "portainer-ee", "portainer"),
        "scheme": "https",
        "defaultPort": 9443,
        "entryPath": "/",
        "tlsInsecure": True,
        "recommendedMode": "proxy_direct",
        "sendForwardedPrefix": False,
        "summary": "Docker 容器与堆栈可视化管理面板",
        "note": "Portainer 默认使用 9443 自签 HTTPS，建议开启「忽略回环自签证书校验」。",
    },
    {
        "id": "emby",
        "label": "Emby",
        "keywords": ("emby/embyserver", "linuxserver/emby", "amilys/embyserver", "emby"),
        "scheme": "http",
        "defaultPort": 8096,
        "entryPath": "/web/index.html",
        "tlsInsecure": False,
        "recommendedMode": "proxy_direct",
        "sendForwardedPrefix": False,
        "summary": "家庭影音媒体库与硬件转码服务器",
        "note": "Emby 原生适配相对 /web/ 路径，通常可直接反代。",
    },
    {
        "id": "jellyfin",
        "label": "Jellyfin",
        "keywords": ("jellyfin/jellyfin", "linuxserver/jellyfin", "nyanmisaka/jellyfin", "jellyfin"),
        "scheme": "http",
        "defaultPort": 8096,
        "entryPath": "/web/",
        "tlsInsecure": False,
        "recommendedMode": "proxy_direct",
        "sendForwardedPrefix": False,
        "summary": "开源家庭影音库服务器",
        "note": "如 Jellyfin 未配置 Base URL 且加载根静态资源异常，可改用局域网直连或在 Jellyfin 控制台配置 Base URL。",
    },
    {
        "id": "alist",
        "label": "Alist / OpenList",
        "keywords": ("xhofe/alist", "openlist", "alist"),
        "scheme": "http",
        "defaultPort": 5244,
        "entryPath": "/",
        "tlsInsecure": False,
        "recommendedMode": "proxy_direct",
        "sendForwardedPrefix": False,
        "summary": "多网盘挂载与 Web 文件列表服务",
        "note": "若在根路径反代遇到静态资源 404，可尝试开启「重写 HTML <base>」或在 Alist 中设置 site_url。",
    },
    {
        "id": "homebridge",
        "label": "Homebridge",
        "keywords": ("homebridge/homebridge", "homebridge"),
        "scheme": "http",
        "defaultPort": 8581,
        "entryPath": "/",
        "tlsInsecure": False,
        "recommendedMode": "proxy_rewrite_base",
        "sendForwardedPrefix": True,
        "summary": "智能家居 Apple HomeKit 桥接控制台",
        "note": "Homebridge Config UI X 默认使用 <base href=\"/\">，建议启用「重写 HTML <base>」。",
    },
    {
        "id": "homeassistant",
        "label": "Home Assistant",
        "keywords": ("homeassistant/home-assistant", "ghcr.io/home-assistant/home-assistant", "home-assistant", "homeassistant"),
        "scheme": "http",
        "defaultPort": 8123,
        "entryPath": "/",
        "tlsInsecure": False,
        "recommendedMode": "redirect",
        "sendForwardedPrefix": False,
        "summary": "开源全屋智能家居自动化中枢",
        "note": "Home Assistant 前端与 WebSocket 强制假定根路径，建议使用「局域网直连引导」模式。",
    },
    {
        "id": "navidrome",
        "label": "Navidrome",
        "keywords": ("deluan/navidrome", "navidrome"),
        "scheme": "http",
        "defaultPort": 4533,
        "entryPath": "/",
        "tlsInsecure": False,
        "recommendedMode": "proxy_direct",
        "sendForwardedPrefix": False,
        "summary": "自托管无损音乐服务器与 Subsonic 服务",
        "note": "若未设置 ND_BASEURL，如页面空白可尝试「重写 HTML <base>」或改用局域网直连。",
    },
    {
        "id": "immich",
        "label": "Immich",
        "keywords": ("immich-server", "ghcr.io/immich-app/immich-server", "immich"),
        "scheme": "http",
        "defaultPort": 2283,
        "entryPath": "/",
        "tlsInsecure": False,
        "recommendedMode": "redirect",
        "sendForwardedPrefix": False,
        "summary": "自托管手机照片与视频自动备份相册",
        "note": "Immich 使用 SvelteKit 根路径路由，建议使用「局域网直连引导」模式。",
    },
    {
        "id": "komga",
        "label": "Komga",
        "keywords": ("gotson/komga", "komga"),
        "scheme": "http",
        "defaultPort": 25600,
        "entryPath": "/",
        "tlsInsecure": False,
        "recommendedMode": "proxy_direct",
        "sendForwardedPrefix": True,
        "summary": "自托管漫画与电子书阅读服务器",
        "note": "建议透传 X-Forwarded-Prefix 或在 Komga 配置 server.servlet.context-path。",
    },
    {
        "id": "audiobookshelf",
        "label": "Audiobookshelf",
        "keywords": ("audiobookshelf",),
        "scheme": "http",
        "defaultPort": 13378,
        "entryPath": "/",
        "tlsInsecure": False,
        "recommendedMode": "proxy_direct",
        "sendForwardedPrefix": False,
        "summary": "自托管有声书与播客媒体服务器",
        "note": "支持独立访问；如遇子路径静态资源异常，可改用局域网直连引导。",
    },
    {
        "id": "memos",
        "label": "Memos",
        "keywords": ("usememos/memos", "neosmemo/memos", "memos"),
        "scheme": "http",
        "defaultPort": 5230,
        "entryPath": "/",
        "tlsInsecure": False,
        "recommendedMode": "proxy_rewrite_base",
        "sendForwardedPrefix": False,
        "summary": "轻量级开源卡片式笔记与知识碎片库",
        "note": "Memos 前端为单页应用，通常可尝试「重写 HTML <base>」或直接反代。",
    },
    {
        "id": "gitea",
        "label": "Gitea",
        "keywords": ("gitea/gitea", "gitea"),
        "scheme": "http",
        "defaultPort": 3000,
        "entryPath": "/",
        "tlsInsecure": False,
        "recommendedMode": "proxy_direct",
        "sendForwardedPrefix": True,
        "summary": "轻量级自托管 Git 代码仓库",
        "note": "支持设置 ROOT_URL 或按需切换局域网直连引导。",
    },
    {
        "id": "vaultwarden",
        "label": "Vaultwarden",
        "keywords": ("vaultwarden/server", "vaultwarden"),
        "scheme": "http",
        "defaultPort": 8080,
        "entryPath": "/",
        "tlsInsecure": False,
        "recommendedMode": "proxy_direct",
        "sendForwardedPrefix": False,
        "summary": "自托管 Bitwarden 兼容密码管理器",
        "note": "Vaultwarden 需要 HTTPS 安全上下文，通过 NAS :443 反代访问即可获得安全上下文。",
    },
)

# Palette pairs for stdlib 256x256 squircle icon generation.
_ICON_PALETTE: tuple[tuple[tuple[int, int, int], tuple[int, int, int]], ...] = (
    ((34, 114, 246), (18, 72, 186)),
    ((14, 152, 136), (11, 102, 108)),
    ((96, 84, 232), (62, 48, 172)),
    ((214, 96, 52), (166, 54, 42)),
    ((32, 146, 206), (24, 96, 156)),
    ((168, 74, 186), (116, 42, 144)),
)

# Compact 5x7 bitmap glyphs for default monogram icon rendering.
_GLYPHS_5X7: dict[str, tuple[str, ...]] = {
    "A": ("01110", "10001", "10001", "11111", "10001", "10001", "10001"),
    "B": ("11110", "10001", "10001", "11110", "10001", "10001", "11110"),
    "C": ("01111", "10000", "10000", "10000", "10000", "10000", "01111"),
    "D": ("11110", "10001", "10001", "10001", "10001", "10001", "11110"),
    "E": ("11111", "10000", "10000", "11110", "10000", "10000", "11111"),
    "F": ("11111", "10000", "10000", "11110", "10000", "10000", "10000"),
    "G": ("01111", "10000", "10000", "10111", "10001", "10001", "01110"),
    "H": ("10001", "10001", "10001", "11111", "10001", "10001", "10001"),
    "I": ("01110", "00100", "00100", "00100", "00100", "00100", "01110"),
    "J": ("00111", "00010", "00010", "00010", "10010", "10010", "01100"),
    "K": ("10001", "10010", "10100", "11000", "10100", "10010", "10001"),
    "L": ("10000", "10000", "10000", "10000", "10000", "10000", "11111"),
    "M": ("10001", "11011", "10101", "10101", "10001", "10001", "10001"),
    "N": ("10001", "11001", "10101", "10011", "10001", "10001", "10001"),
    "O": ("01110", "10001", "10001", "10001", "10001", "10001", "01110"),
    "P": ("11110", "10001", "10001", "11110", "10000", "10000", "10000"),
    "Q": ("01110", "10001", "10001", "10001", "10101", "10010", "01101"),
    "R": ("11110", "10001", "10001", "11110", "10100", "10010", "10001"),
    "S": ("01111", "10000", "10000", "01110", "00001", "00001", "11110"),
    "T": ("11111", "00100", "00100", "00100", "00100", "00100", "00100"),
    "U": ("10001", "10001", "10001", "10001", "10001", "10001", "01110"),
    "V": ("10001", "10001", "10001", "10001", "10001", "01010", "00100"),
    "W": ("10001", "10001", "10001", "10101", "10101", "11011", "10001"),
    "X": ("10001", "10001", "01010", "00100", "01010", "10001", "10001"),
    "Y": ("10001", "10001", "01010", "00100", "00100", "00100", "00100"),
    "Z": ("11111", "00001", "00010", "00100", "01000", "10000", "11111"),
    "0": ("01110", "10001", "10011", "10101", "11001", "10001", "01110"),
    "1": ("00100", "01100", "00100", "00100", "00100", "00100", "01110"),
    "2": ("01110", "10001", "00001", "00110", "01000", "10000", "11111"),
    "3": ("11110", "00001", "00001", "01110", "00001", "00001", "11110"),
    "4": ("00010", "00110", "01010", "10010", "11111", "00010", "00010"),
    "5": ("11111", "10000", "10000", "11110", "00001", "00001", "11110"),
    "6": ("01110", "10000", "10000", "11110", "10001", "10001", "01110"),
    "7": ("11111", "00001", "00010", "00100", "01000", "01000", "01000"),
    "8": ("01110", "10001", "10001", "01110", "10001", "10001", "01110"),
    "9": ("01110", "10001", "10001", "01111", "00001", "00001", "01110"),
    "#": ("01110", "10101", "11111", "10101", "11111", "10101", "01110"),
}


class WebAppError(HubError):
    """Structured error raised for custom Web app store, probe, or validation failures."""


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def web_app_key_valid(key: Any) -> bool:
    if not isinstance(key, str):
        return False
    m = WEB_APP_KEY_RE.fullmatch(key)
    if not m:
        return False
    num = int(m.group(1))
    return WEB_APP_ID_MIN <= num <= WEB_APP_ID_MAX


def web_app_id_from_key(key: str) -> int:
    if not web_app_key_valid(key):
        raise WebAppError("无效的自定义 Web 应用卡片标识", code="INVALID_WEB_APP_KEY", status_code=400)
    return int(key[len(WEB_APP_KEY_PREFIX):])


def normalize_entry_path(raw: Any) -> str:
    if raw is None:
        return "/"
    if not isinstance(raw, str):
        raise WebAppError("入口路径必须是字符串", code="INVALID_ENTRY_PATH", status_code=400)
    cleaned = raw.strip()
    if not cleaned:
        return "/"
    if _has_control_chars(cleaned) or "\\" in cleaned or "//" in cleaned:
        raise WebAppError("入口路径包含非法字符", code="INVALID_ENTRY_PATH", status_code=400)
    if not cleaned.startswith("/"):
        cleaned = "/" + cleaned
    if len(cleaned) > 128 or not ENTRY_PATH_RE.fullmatch(cleaned):
        raise WebAppError("入口路径仅允许安全 URL 路径字符且不超过 128 字符", code="INVALID_ENTRY_PATH", status_code=400)
    if any(seg in (".", "..") for seg in cleaned.split("/") if seg):
        raise WebAppError("入口路径不允许包含上级目录跳转", code="INVALID_ENTRY_PATH", status_code=400)
    return cleaned


def _mkdir_mode(dir_path: Path, mode: int) -> None:
    missing: list[Path] = []
    curr = dir_path
    while not curr.exists() and not curr.is_symlink():
        missing.append(curr)
        if curr.parent == curr:
            break
        curr = curr.parent
    for part in reversed(missing):
        part.mkdir(mode=mode, exist_ok=True)
        try:
            os.chmod(part, mode)
        except OSError:
            pass


def _safe_child_path(base_dir: Path, filename: str) -> Path:
    if base_dir.is_symlink():
        raise WebAppError(f"Refusing symlink directory: {base_dir}", code="UNSAFE_PATH", status_code=500)
    if not filename or "/" in filename or "\\" in filename or "\x00" in filename or filename in (".", ".."):
        raise WebAppError("Invalid child filename", code="UNSAFE_PATH", status_code=400)
    base_norm = os.path.normpath(str(base_dir))
    prefix = base_norm if base_norm.endswith(os.sep) else base_norm + os.sep
    target_norm = os.path.normpath(os.path.join(base_norm, filename))
    if not target_norm.startswith(prefix):
        raise WebAppError("Target path escaped base directory", code="UNSAFE_PATH", status_code=400)
    target = Path(target_norm)
    if target.is_symlink():
        raise WebAppError(f"Refusing symlink file: {target}", code="UNSAFE_PATH", status_code=500)
    return target


def _atomic_write_public_bytes(target: Path, payload: bytes, *, mode: int = 0o644) -> None:
    if target.is_symlink():
        raise WebAppError(f"Refusing symlink target: {target}", code="UNSAFE_PATH", status_code=500)
    _mkdir_mode(target.parent, 0o755)
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_BINARY", 0)
    )
    tmp_path: Path | None = None
    fd: int | None = None
    try:
        for _ in range(16):
            cand = target.parent / f".{target.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
            try:
                fd = os.open(str(cand), flags, mode)
                tmp_path = cand
                break
            except FileExistsError:
                continue
        if fd is None or tmp_path is None:
            raise OSError(f"Failed to allocate temp file for {target}")
        written = 0
        while written < len(payload):
            n = os.write(fd, payload[written:])
            if n <= 0:
                raise OSError("Short write while persisting icon bytes")
            written += n
        os.fsync(fd)
        if os.name != "nt" and hasattr(os, "fchmod"):
            os.fchmod(fd, mode)
    except Exception:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise
    os.close(fd)
    try:
        if os.name == "nt":
            try:
                os.chmod(tmp_path, mode)
            except OSError:
                pass
        os.replace(tmp_path, target)
        if os.name == "nt":
            try:
                os.chmod(target, mode)
            except OSError:
                pass
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def validate_png_bytes(data: bytes) -> tuple[int, int]:
    """Verify strict PNG framing, CRC32 checksums, dimensions, and size budget."""
    if not isinstance(data, (bytes, bytearray)):
        raise WebAppError("图标数据必须是 PNG 字节流", code="INVALID_ICON_PNG", status_code=400)
    raw = bytes(data)
    if len(raw) < 33 or len(raw) > MAX_ICON_UPLOAD_BYTES:
        raise WebAppError("图标 PNG 体积超出 512 KiB 限制或文件为空", code="INVALID_ICON_PNG", status_code=400)
    if raw[:8] != b"\x89PNG\r\n\x1a\n":
        raise WebAppError("图标文件头不是有效的 PNG 格式", code="INVALID_ICON_PNG", status_code=400)

    pos = 8
    total = len(raw)
    width = 0
    height = 0
    seen_ihdr = False
    seen_idat = False
    seen_iend = False
    chunk_count = 0

    while pos < total:
        if pos + 12 > total:
            raise WebAppError("PNG 数据块结构不完整", code="INVALID_ICON_PNG", status_code=400)
        chunk_len = struct.unpack("!I", raw[pos : pos + 4])[0]
        ctype = raw[pos + 4 : pos + 8]
        pos += 8
        if chunk_len > total - pos - 4:
            raise WebAppError("PNG 数据块长度越界", code="INVALID_ICON_PNG", status_code=400)
        payload = raw[pos : pos + chunk_len]
        pos += chunk_len
        expected_crc = struct.unpack("!I", raw[pos : pos + 4])[0]
        pos += 4
        if (zlib.crc32(ctype + payload) & 0xFFFFFFFF) != expected_crc:
            raise WebAppError("PNG 校验和无效", code="INVALID_ICON_PNG", status_code=400)
        chunk_count += 1
        if chunk_count > 2048:
            raise WebAppError("PNG 数据块数量异常", code="INVALID_ICON_PNG", status_code=400)
        if not seen_ihdr:
            if ctype != b"IHDR" or chunk_len != 13:
                raise WebAppError("PNG 缺少合法 IHDR 头", code="INVALID_ICON_PNG", status_code=400)
            width, height = struct.unpack("!II", payload[:8])
            if not (16 <= width <= 1024 and 16 <= height <= 1024):
                raise WebAppError("PNG 尺寸须在 16×16 到 1024×1024 之间", code="INVALID_ICON_PNG", status_code=400)
            seen_ihdr = True
        elif ctype == b"IDAT":
            seen_idat = True
        elif ctype == b"IEND":
            if chunk_len != 0 or pos != total:
                raise WebAppError("PNG IEND 结束块异常", code="INVALID_ICON_PNG", status_code=400)
            seen_iend = True
            break

    if not (seen_ihdr and seen_idat and seen_iend):
        raise WebAppError("PNG 缺少必要的图像或结束块", code="INVALID_ICON_PNG", status_code=400)
    return width, height


def _png_chunk(ctype: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(ctype + payload) & 0xFFFFFFFF
    return struct.pack("!I", len(payload)) + ctype + payload + struct.pack("!I", crc)


def generate_default_icon_png(name: str, *, key: str = "") -> bytes:
    """Generate a deterministic 256x256 RGBA squircle monogram PNG using Python stdlib only."""
    size = 256
    seed = hashlib.sha256((key or name or "webapp").encode("utf-8")).digest()
    c_top, c_bottom = _ICON_PALETTE[seed[0] % len(_ICON_PALETTE)]

    monogram = "#"
    for ch in str(name or "").strip():
        up = ch.upper()
        if "A" <= up <= "Z" or "0" <= up <= "9":
            monogram = up
            break
    glyph = _GLYPHS_5X7.get(monogram, _GLYPHS_5X7["#"])

    # Precompute vertical gradient colors and glyph bounding box (scale 16 -> 80x112).
    scale = 16
    gw = 5 * scale
    gh = 7 * scale
    gx0 = (size - gw) // 2
    gy0 = (size - gh) // 2

    margin = 10
    inner_max = size - 1 - margin
    radius = 54
    inner_left = margin + radius
    inner_right = inner_max - radius
    inner_top = margin + radius
    inner_bottom = inner_max - radius
    r_outer_sq = (radius + 0.75) ** 2
    r_inner_sq = (radius - 0.75) ** 2

    rows = bytearray()
    for y in range(size):
        rows.append(0)  # PNG filter type 0
        t = max(0.0, min(1.0, (y - margin) / max(1, size - 2 * margin)))
        base_r = int(c_top[0] + (c_bottom[0] - c_top[0]) * t)
        base_g = int(c_top[1] + (c_bottom[1] - c_top[1]) * t)
        base_b = int(c_top[2] + (c_bottom[2] - c_top[2]) * t)
        # Subtle top glass sheen
        rim_boost = 28 if y in (margin + 1, margin + 2) else (12 if y < margin + 32 else 0)
        bg_r = min(255, base_r + rim_boost)
        bg_g = min(255, base_g + rim_boost)
        bg_b = min(255, base_b + rim_boost)

        glyph_row: str | None = None
        if gy0 <= y < gy0 + gh:
            glyph_row = glyph[(y - gy0) // scale]

        row_bytes = bytearray(size * 4)
        for x in range(size):
            if x < margin or x > inner_max or y < margin or y > inner_max:
                continue
            alpha = 255
            dx = 0
            dy = 0
            if x < inner_left:
                dx = inner_left - x
            elif x > inner_right:
                dx = x - inner_right
            if y < inner_top:
                dy = inner_top - y
            elif y > inner_bottom:
                dy = y - inner_bottom
            if dx and dy:
                dist_sq = dx * dx + dy * dy
                if dist_sq > r_outer_sq:
                    continue
                if dist_sq > r_inner_sq:
                    dist = dist_sq ** 0.5
                    frac = max(0.0, min(1.0, (radius + 0.75 - dist) / 1.5))
                    alpha = int(255 * frac)
            off = x * 4
            if glyph_row is not None and gx0 <= x < gx0 + gw and glyph_row[(x - gx0) // scale] == "1":
                row_bytes[off] = 248
                row_bytes[off + 1] = 251
                row_bytes[off + 2] = 255
                row_bytes[off + 3] = alpha
            else:
                row_bytes[off] = bg_r
                row_bytes[off + 1] = bg_g
                row_bytes[off + 2] = bg_b
                row_bytes[off + 3] = alpha
        rows.extend(row_bytes)

    ihdr = struct.pack("!IIBBBBB", size, size, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(rows), level=6)
    return b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", idat) + _png_chunk(b"IEND", b"")


def _validate_card_dict(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, Mapping):
        return None
    key = raw.get("key")
    card_id = raw.get("id")
    if not web_app_key_valid(key):
        return None
    if type(card_id) is not int or card_id != web_app_id_from_key(key):
        return None
    name = raw.get("name")
    summary = raw.get("summary", "")
    if not isinstance(name, str) or not (1 <= len(name.strip()) <= 40) or _has_control_chars(name):
        return None
    if not isinstance(summary, str) or len(summary.strip()) > 120 or _has_control_chars(summary):
        return None
    target = raw.get("target")
    if not isinstance(target, Mapping):
        return None
    scheme = target.get("scheme")
    port = target.get("port")
    if scheme not in SCHEMES or type(port) is not int or not (1024 <= port <= 65535):
        return None
    try:
        entry_path = normalize_entry_path(target.get("entryPath", "/"))
    except WebAppError:
        return None
    tls_insecure = bool(target.get("tlsInsecure", False))
    open_mode = raw.get("openMode")
    if open_mode not in OPEN_MODES:
        return None
    raw_container = raw.get("container")
    container: dict[str, Any] | None = None
    if isinstance(raw_container, Mapping):
        c_name = str(raw_container.get("name") or "").strip()[:128]
        c_image = str(raw_container.get("image") or "").strip()[:200]
        c_proj = raw_container.get("composeProject")
        c_proj_clean = str(c_proj).strip()[:128] if isinstance(c_proj, str) and c_proj.strip() else None
        if c_name or c_image or c_proj_clean:
            container = {"name": c_name, "image": c_image, "composeProject": c_proj_clean}
    epoch = str(raw.get("epoch") or "").strip()
    if not _SAFE_COOKIE_EPOCH_RE.fullmatch(epoch):
        epoch = secrets.token_hex(16)
    icon_ver = raw.get("iconVersion", 1)
    if type(icon_ver) is not int or icon_ver < 1:
        icon_ver = 1
    now = int(time.time())
    created_at = raw.get("createdAt")
    updated_at = raw.get("updatedAt")
    return {
        "id": card_id,
        "key": key,
        "name": name.strip(),
        "summary": summary.strip(),
        "target": {
            "host": "127.0.0.1",
            "scheme": scheme,
            "port": port,
            "entryPath": entry_path,
            "tlsInsecure": tls_insecure,
        },
        "openMode": open_mode,
        "sendForwardedPrefix": bool(raw.get("sendForwardedPrefix", False)),
        "autoRedirectOnLan": bool(raw.get("autoRedirectOnLan", True)),
        "container": container,
        "iconVersion": icon_ver,
        "pinned": bool(raw.get("pinned", True)),
        "epoch": epoch,
        "createdAt": created_at if type(created_at) is int and created_at > 0 else now,
        "updatedAt": updated_at if type(updated_at) is int and updated_at > 0 else now,
    }


def load_web_apps_document(hub_root: Path, *, for_update: bool = False) -> dict[str, Any]:
    """Safely read `<hub_root>/web-apps.json`, returning valid schema v1 document."""
    if hub_root.is_symlink():
        raise WebAppError(f"Refusing symlink Hub directory: {hub_root}", code="UNSAFE_PATH", status_code=500)
    db_file = hub_root / WEB_APPS_FILENAME
    if db_file.is_symlink():
        raise WebAppError(f"Refusing symlink web apps file: {db_file}", code="UNSAFE_PATH", status_code=500)
    if not db_file.exists():
        return {"schemaVersion": WEB_APP_SCHEMA_VERSION, "apps": []}
    try:
        raw_bytes = read_regular_file_bytes(db_file, max_bytes=MAX_WEB_APPS_FILE_BYTES)
        parsed = json_loads_dict(raw_bytes)
    except (SecurityBoundaryError, ValueError) as exc:
        raise WebAppError("自定义 Web 应用配置文件损坏或不可读", code="WEB_APPS_CORRUPTED", status_code=500) from exc
    if parsed.get("schemaVersion") != WEB_APP_SCHEMA_VERSION or not isinstance(parsed.get("apps"), list):
        raise WebAppError("自定义 Web 应用配置格式版本不支持", code="WEB_APPS_CORRUPTED", status_code=500)
    valid_apps: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for item in parsed["apps"]:
        card = _validate_card_dict(item)
        if card is not None and card["key"] not in seen_keys:
            seen_keys.add(card["key"])
            valid_apps.append(card)
        elif for_update:
            raise WebAppError("卡片配置含损坏或重复条目，已保留原文件；请修复配置后再编辑。",
                              code="WEB_APPS_CORRUPTED", status_code=409)
    return {"schemaVersion": WEB_APP_SCHEMA_VERSION, "apps": valid_apps}


def json_loads_dict(raw_bytes: bytes) -> dict[str, Any]:
    import json

    parsed = json.loads(raw_bytes.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError("Expected JSON object")
    return parsed


def build_web_app_projection_descriptor(card: Mapping[str, Any]) -> dict[str, Any]:
    """Build native-projections.json entry matching Xiaomi firmware NasPluginCenter expectations."""
    key = str(card["key"])
    card_id = int(card["id"])
    name = str(card["name"]).strip()[:40] or key
    summary = str(card.get("summary") or name).strip() or name
    target = card.get("target") if isinstance(card.get("target"), Mapping) else {}
    port_str = str(target.get("port") or 0)
    icon_ver = int(card.get("iconVersion") or 1)
    open_mode = str(card.get("openMode") or "proxy_direct")
    return {
        "status": "running",
        "install": True,
        "enable": True,
        "upgrade": False,
        "icon": f"/icon/{key}.icon?v={icon_ver}",
        "frontend": {
            "title": name,
            "desc": summary[:120],
            "type": "url",
            "permission": ["admin"],
            "dev_type": [1, 2, 3, 4],
            "url": [{"dev_type": [1, 2, 3, 4], "url": "/index.html#/"}],
            "sortid": card_id,
            "widget": [],
        },
        "info": {
            "plugin": key,
            "name": name,
            "id": card_id,
            "version": f"1.0.{icon_ver}",
            "tags": ["community", "webapp"],
            "desc": summary[:200],
            "developer": "Custom Web App",
            "publisher": "community",
            "system": False,
            "port": port_str,
            "type": "standard",
            "ext": {
                "admin": True,
                "webAppKey": key,
                "openMode": open_mode,
            },
        },
    }


def build_web_app_desktop_launcher(card: Mapping[str, Any]) -> dict[str, Any]:
    key = str(card["key"])
    return {
        "id": int(card["id"]),
        "plugin": key,
        "name": str(card["name"]),
        "icon": f"webapp-icons/{key}.png",
    }


def _ensure_safe_dir_chain(root: Path, rel_parts: tuple[str, ...], mode: int) -> Path:
    if root.is_symlink():
        raise WebAppError(f"Refusing symlink root directory: {root}", code="UNSAFE_PATH", status_code=500)
    curr = root
    for part in rel_parts:
        curr = curr / part
        if curr.is_symlink():
            raise WebAppError(f"Refusing symlink path component: {curr}", code="UNSAFE_PATH", status_code=500)
        if not curr.exists():
            curr.mkdir(mode=mode, exist_ok=True)
            try:
                os.chmod(curr, mode)
            except OSError:
                pass
        elif not curr.is_dir():
            raise WebAppError(f"Expected directory at {curr}", code="UNSAFE_PATH", status_code=500)
    return curr


def sync_card_icon_to_www(hub_root: Path, nas_root: Path, card: Mapping[str, Any]) -> Path:
    """Ensure `<hub_root>/webapp-icons/<key>.png` exists and mirror it to `/data/plugin/www/icon/<key>.icon`."""
    key = str(card["key"])
    if not web_app_key_valid(key):
        raise WebAppError("无效的卡片键名", code="INVALID_WEB_APP_KEY", status_code=400)
    if hub_root.is_symlink():
        raise WebAppError(f"Refusing symlink Hub directory: {hub_root}", code="UNSAFE_PATH", status_code=500)
    icons_dir = _ensure_safe_dir_chain(hub_root, (WEBAPP_ICONS_DIRNAME,), 0o755)
    icon_src = _safe_child_path(icons_dir, f"{key}.png")
    png_bytes: bytes | None = None
    if icon_src.is_file():
        try:
            cand = read_regular_file_bytes(icon_src, max_bytes=MAX_ICON_UPLOAD_BYTES)
            validate_png_bytes(cand)
            png_bytes = cand
        except (SecurityBoundaryError, WebAppError):
            png_bytes = None
    if png_bytes is None:
        png_bytes = generate_default_icon_png(str(card.get("name") or key), key=key)
        _atomic_write_public_bytes(icon_src, png_bytes, mode=0o644)

    www_icon_dir = _ensure_safe_dir_chain(nas_root, ("data", "plugin", "www", "icon"), 0o755)
    www_icon = _safe_child_path(www_icon_dir, f"{key}.icon")
    _atomic_write_public_bytes(www_icon, png_bytes, mode=0o644)
    return icon_src


def _remove_card_icon_files(hub_root: Path, nas_root: Path, key: str) -> None:
    if not web_app_key_valid(key):
        return
    icons_dir = hub_root / WEBAPP_ICONS_DIRNAME
    if icons_dir.is_dir() and not icons_dir.is_symlink():
        try:
            src_icon = _safe_child_path(icons_dir, f"{key}.png")
            src_icon.unlink(missing_ok=True)
        except (OSError, WebAppError):
            pass
    www_dir = nas_root / "data" / "plugin" / "www" / "icon"
    if www_dir.is_dir() and not www_dir.is_symlink():
        try:
            dst_icon = _safe_child_path(www_dir, f"{key}.icon")
            dst_icon.unlink(missing_ok=True)
        except (OSError, WebAppError):
            pass


def _decode_icon_base64(raw_b64: Any) -> bytes:
    if not isinstance(raw_b64, str) or not raw_b64.strip():
        raise WebAppError("图标数据不能为空", code="INVALID_ICON_PNG", status_code=400)
    cleaned = raw_b64.strip()
    if cleaned.startswith("data:"):
        header, _, rest = cleaned.partition(",")
        if not header.lower().startswith("data:image/png;base64"):
            raise WebAppError("仅支持上传 PNG 格式图标", code="INVALID_ICON_PNG", status_code=400)
        cleaned = rest.strip()
    if len(cleaned) > MAX_ICON_BASE64_CHARS:
        raise WebAppError("图标编码体积超出限制", code="INVALID_ICON_PNG", status_code=400)
    try:
        raw_bytes = base64.b64decode(cleaned, validate=True)
    except (ValueError, TypeError) as exc:
        raise WebAppError("图标 Base64 编码无效", code="INVALID_ICON_PNG", status_code=400) from exc
    validate_png_bytes(raw_bytes)
    return raw_bytes


def _match_preset(image: str, name: str) -> dict[str, Any] | None:
    hay = f"{image} {name}".lower()
    for preset in WEB_APP_PRESETS:
        if any(kw in hay for kw in preset["keywords"]):
            return preset
    return None


class _ProbeHtmlParser(HTMLParser):
    """Bounded stdlib HTML parser for title, base href, favicon links, and root-absolute paths."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._in_title = False
        self.title_parts: list[str] = []
        self.base_href: str | None = None
        self.icon_hrefs: list[tuple[int, str]] = []
        self.root_asset_hits: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs if k}
        if t == "title":
            self._in_title = True
        elif t == "base" and self.base_href is None and "href" in attr_map:
            self.base_href = attr_map["href"].strip()[:256]
        elif t == "link":
            rel = {part.strip().lower() for part in attr_map.get("rel", "").split() if part.strip()}
            href = attr_map.get("href", "").strip()
            if href and ("icon" in rel or "apple-touch-icon" in rel):
                priority = 0 if "apple-touch-icon" in rel else (1 if "icon" in rel else 2)
                self.icon_hrefs.append((priority, href[:512]))
            if href:
                self._check_root_asset(href)
        elif t in ("script", "img") and attr_map.get("src"):
            self._check_root_asset(attr_map["src"].strip())

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._in_title and len("".join(self.title_parts)) < 160:
            self.title_parts.append(data)

    def _check_root_asset(self, ref: str) -> None:
        if not ref.startswith("/") or ref.startswith("//"):
            return
        for prefix in _ROOT_ASSET_PREFIXES:
            if ref.startswith(prefix) and prefix not in self.root_asset_hits:
                self.root_asset_hits.append(prefix)


class _LoopbackHttpConn(http.client.HTTPConnection):
    def __init__(self, port: int, *, timeout: float = 3.0) -> None:
        super().__init__("127.0.0.1", port, timeout=timeout)


class _LoopbackHttpsConn(http.client.HTTPSConnection):
    def __init__(self, port: int, *, timeout: float = 3.0, context: ssl.SSLContext) -> None:
        super().__init__("127.0.0.1", port, timeout=timeout, context=context)


@functools.lru_cache(maxsize=2)
def _build_loopback_ssl_context(tls_insecure: bool) -> ssl.SSLContext:
    if tls_insecure:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def _read_bounded_http_response(response: http.client.HTTPResponse, max_bytes: int) -> tuple[bytes, bool]:
    chunks: list[bytes] = []
    remaining = max_bytes + 1
    while remaining > 0:
        buf = response.read(min(32768, remaining))
        if not buf:
            break
        chunks.append(buf)
        remaining -= len(buf)
    data = b"".join(chunks)
    truncated = len(data) > max_bytes
    if truncated:
        data = data[:max_bytes]
    return data, truncated


def _safe_gunzip_bounded(raw: bytes, max_bytes: int) -> bytes | None:
    try:
        dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
        out = dec.decompress(raw, max_bytes + 1)
        if len(out) > max_bytes:
            return out[:max_bytes]
        return out
    except zlib.error:
        return None


def _is_safe_svg_bytes(raw: bytes) -> bool:
    if len(raw) > MAX_FAVICON_BYTES or b"\x00" in raw:
        return False
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return False
    low = text.lower()
    if "<svg" not in low:
        return False
    forbidden = ("<script", "javascript:", "vbscript:", "onload=", "onerror=", "onclick=", "<foreignobject")
    return not any(tok in low for tok in forbidden)


def _detect_safe_image_mime(raw: bytes, declared_ct: str) -> str | None:
    media = declared_ct.split(";", 1)[0].strip().lower()
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    if raw.startswith((b"\x00\x00\x01\x00", b"\x00\x00\x02\x00")):
        return "image/x-icon"
    if media == "image/svg+xml" or (not media and b"<svg" in raw[:512].lower()):
        return "image/svg+xml" if _is_safe_svg_bytes(raw) else None
    if media in _IMAGE_MIME_WHITELIST and media != "image/svg+xml":
        return media
    return None


def _loopback_fetch_once(
    scheme: str,
    port: int,
    target_path: str,
    *,
    tls_insecure: bool,
    timeout: float,
    max_bytes: int,
    accept: str,
) -> tuple[int, Mapping[str, str], bytes, bool]:
    if not target_path.startswith("/") or target_path.startswith("//") or _has_control_chars(target_path):
        raise WebAppError("探测路径无效", code="INVALID_ENTRY_PATH", status_code=400)
    if scheme == "https":
        conn: http.client.HTTPConnection = _LoopbackHttpsConn(
            port,
            timeout=timeout,
            context=_build_loopback_ssl_context(tls_insecure),
        )
    else:
        conn = _LoopbackHttpConn(port, timeout=timeout)
    try:
        conn.request(
            "GET",
            target_path,
            headers={
                "Host": f"127.0.0.1:{port}",
                "Accept": accept,
                "Accept-Encoding": "gzip, identity",
                "User-Agent": "Xiaomi-NAS-Plugin-Hub-Probe/1.0",
                "Connection": "close",
            },
        )
        resp = conn.getresponse()
        headers = {k.lower(): v for k, v in resp.getheaders()}
        raw_body, truncated = _read_bounded_http_response(resp, max_bytes)
        return int(resp.status), headers, raw_body, truncated
    finally:
        conn.close()


def _resolve_same_loopback_redirect(current_path: str, location: str, scheme: str, port: int) -> str | None:
    cleaned = location.strip()
    if not cleaned or _has_control_chars(cleaned):
        return None
    base_url = f"{scheme}://127.0.0.1:{port}{current_path}"
    try:
        resolved = urllib.parse.urljoin(base_url, cleaned)
        parsed = urllib.parse.urlsplit(resolved)
        host = (parsed.hostname or "").lower()
        resolved_port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError:
        return None
    if parsed.scheme != scheme or host not in ("127.0.0.1", "localhost"):
        return None
    if resolved_port != port:
        return None
    next_path = parsed.path or "/"
    if parsed.query:
        next_path = f"{next_path}?{parsed.query}"
    return next_path


def probe_loopback_target(
    *,
    scheme: str,
    port: int,
    entry_path: str = "/",
    tls_insecure: bool = False,
    reserved_ports: Collection[int] = HUB_RESERVED_PORTS,
    preset_id: str | None = None,
    timeout_sec: float = 3.0,
) -> dict[str, Any]:
    """Bounded read-only loopback probe (`127.0.0.1:<port>`) with HTML heuristic & favicon fetch."""
    if scheme not in SCHEMES:
        raise WebAppError("仅支持 http 或 https 协议", code="INVALID_SCHEME", status_code=400)
    if type(port) is not int or not (1024 <= port <= 65535):
        raise WebAppError("端口必须在 1024 到 65535 之间", code="INVALID_PORT", status_code=400)
    if port in set(reserved_ports):
        raise WebAppError(f"端口 {port} 为系统或已安装插件保留端口，禁止探测", code="RESERVED_PORT", status_code=409)
    norm_path = normalize_entry_path(entry_path)

    started = time.monotonic()
    curr_path = norm_path
    redirect_blocked = False
    status_code = 0
    headers: Mapping[str, str] = {}
    raw_body = b""
    truncated = False

    try:
        for _ in range(4):
            elapsed = time.monotonic() - started
            rem = max(0.4, timeout_sec - elapsed)
            status_code, headers, raw_body, truncated = _loopback_fetch_once(
                scheme,
                port,
                curr_path,
                tls_insecure=bool(tls_insecure),
                timeout=rem,
                max_bytes=MAX_PROBE_BODY_BYTES,
                accept="text/html,application/xhtml+xml,*/*;q=0.8",
            )
            if status_code in (301, 302, 303, 307, 308) and headers.get("location"):
                nxt = _resolve_same_loopback_redirect(curr_path, headers["location"], scheme, port)
                if nxt is None:
                    redirect_blocked = True
                    break
                curr_path = nxt
                continue
            break
    except ssl.SSLCertVerificationError as exc:
        return {
            "reachable": False,
            "errorCode": "TLS_VERIFY_FAILED",
            "error": f"回环 HTTPS 证书校验失败（如为自签证书请勾选忽略证书校验）：{exc.reason}",
            "latencyMs": int((time.monotonic() - started) * 1000),
            "recommendedMode": "proxy_direct",
            "reason": "检测到自签或不受信任的回环 HTTPS 证书，请勾选「忽略回环自签证书校验」后重新探测。",
            "title": None,
            "baseHref": None,
            "heuristicSignals": [],
            "favicon": None,
        }
    except (OSError, http.client.HTTPException, ssl.SSLError, TimeoutError) as exc:
        return {
            "reachable": False,
            "errorCode": "PROBE_UNREACHABLE",
            "error": f"无法连接 127.0.0.1:{port}：{type(exc).__name__}",
            "latencyMs": int((time.monotonic() - started) * 1000),
            "recommendedMode": "proxy_direct",
            "reason": "目标服务尚未就绪或端口未监听，请确认容器已启动且端口已映射到宿主机。",
            "title": None,
            "baseHref": None,
            "heuristicSignals": [],
            "favicon": None,
        }

    latency_ms = int((time.monotonic() - started) * 1000)
    content_type = headers.get("content-type", "")
    media_type = content_type.split(";", 1)[0].strip().lower()
    body_bytes = raw_body
    if headers.get("content-encoding", "").strip().lower() == "gzip":
        decoded = _safe_gunzip_bounded(raw_body, MAX_PROBE_BODY_BYTES)
        if decoded is not None:
            body_bytes = decoded

    parser = _ProbeHtmlParser()
    if media_type in ("text/html", "application/xhtml+xml") or (
        not media_type and body_bytes.lstrip().startswith(b"<")
    ):
        parser.feed(body_bytes.decode("utf-8", errors="replace"))
        parser.close()

    title = "".join(parser.title_parts).strip()[:80] or None
    base_href = parser.base_href
    signals: list[str] = []
    if base_href is not None:
        signals.append(f"base_href:{base_href}")
    if parser.root_asset_hits:
        signals.append("root_assets:" + ",".join(parser.root_asset_hits[:4]))
    if redirect_blocked:
        signals.append("external_redirect_blocked")

    preset = next((p for p in WEB_APP_PRESETS if p["id"] == preset_id), None) if preset_id else None
    if preset and preset["recommendedMode"] == "redirect":
        recommended = "redirect"
        reason = preset["note"]
    elif redirect_blocked:
        recommended = "redirect"
        reason = "目标应用返回了跨主机或跨端口重定向，建议使用「局域网直连引导」模式。"
    elif base_href == "/" or (base_href is not None and base_href.startswith("/") and not base_href.startswith("//")):
        recommended = "proxy_rewrite_base"
        reason = f"检测到页面声明了 <base href=\"{base_href}\">，建议启用「重写 HTML <base>」反代模式。"
    elif parser.root_asset_hits:
        recommended = "redirect"
        reason = (
            f"检测到根路径静态资源引用（{', '.join(parser.root_asset_hits[:3])}），"
            "若该应用未配置 Base URL，建议选用「局域网直连引导」或尝试「重写 HTML <base>」。"
        )
    elif preset:
        recommended = str(preset["recommendedMode"])
        reason = str(preset["note"])
    else:
        recommended = "proxy_direct"
        reason = "回环服务响应正常且未发现根路径强依赖，可直接使用「标准反代」模式。"

    # Attempt bounded same-origin favicon fetch (<= 2 fetches within remaining budget).
    favicon_obj: dict[str, str] | None = None
    candidate_icon_paths: list[str] = []
    for _prio, href in sorted(parser.icon_hrefs, key=lambda item: item[0]):
        if href.startswith("data:image/png;base64,"):
            b64_part = href.split(",", 1)[1].strip()
            if len(b64_part) <= MAX_ICON_BASE64_CHARS:
                try:
                    raw_inline = base64.b64decode(b64_part, validate=True)
                    validate_png_bytes(raw_inline)
                    favicon_obj = {"mimeType": "image/png", "dataBase64": b64_part}
                    break
                except (ValueError, WebAppError):
                    pass
            continue
        same_target = _resolve_same_loopback_redirect(curr_path, href, scheme, port)
        if same_target and same_target not in candidate_icon_paths:
            candidate_icon_paths.append(same_target)
    for fallback_icon in ("/favicon.png", "/favicon.ico"):
        if fallback_icon not in candidate_icon_paths:
            candidate_icon_paths.append(fallback_icon)

    if favicon_obj is None:
        for icon_path in candidate_icon_paths[:2]:
            rem = timeout_sec - (time.monotonic() - started)
            if rem < 0.25:
                break
            try:
                f_status, f_headers, f_bytes, f_trunc = _loopback_fetch_once(
                    scheme,
                    port,
                    icon_path,
                    tls_insecure=bool(tls_insecure),
                    timeout=min(1.5, max(0.3, rem)),
                    max_bytes=MAX_FAVICON_BYTES,
                    accept="image/png,image/webp,image/jpeg,image/x-icon,image/svg+xml,*/*;q=0.5",
                )
                if f_status == 200 and f_bytes and not f_trunc:
                    if f_headers.get("content-encoding", "").strip().lower() == "gzip":
                        dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
                        try:
                            decoded = dec.decompress(f_bytes, MAX_FAVICON_BYTES + 1)
                        except zlib.error:
                            continue
                        if len(decoded) > MAX_FAVICON_BYTES or not dec.eof or dec.unused_data:
                            continue
                        f_bytes = decoded
                    mime = _detect_safe_image_mime(f_bytes, f_headers.get("content-type", ""))
                    if mime is not None:
                        favicon_obj = {
                            "mimeType": mime,
                            "dataBase64": base64.b64encode(f_bytes).decode("ascii"),
                        }
                        break
            except (OSError, http.client.HTTPException, ssl.SSLError, TimeoutError, WebAppError):
                continue

    return {
        "reachable": True,
        "statusCode": status_code,
        "finalPath": curr_path,
        "latencyMs": latency_ms,
        "contentType": media_type or None,
        "truncated": truncated,
        "redirectBlocked": redirect_blocked,
        "title": title,
        "baseHref": base_href,
        "heuristicSignals": signals,
        "recommendedMode": recommended,
        "reason": reason,
        "favicon": favicon_obj,
    }


class _DockerUnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: str, timeout: float = 3.0) -> None:
        super().__init__("localhost", timeout=timeout)
        self.socket_path = socket_path

    def connect(self) -> None:
        af_unix = getattr(socket, "AF_UNIX", None)
        if af_unix is None:
            raise OSError("AF_UNIX unavailable")
        sock = socket.socket(af_unix, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect(self.socket_path)
        except Exception:
            sock.close()
            raise
        self.sock = sock


def _default_docker_api_get(socket_path: str, api_path: str, timeout: float = 3.0) -> Any:
    import json

    conn = _DockerUnixHTTPConnection(socket_path, timeout=timeout)
    try:
        conn.request("GET", api_path, headers={"Host": "docker", "Connection": "close"})
        resp = conn.getresponse()
        raw, truncated = _read_bounded_http_response(resp, 4 * 1024 * 1024)
        if resp.status != 200 or truncated:
            raise RuntimeError(f"Docker API returned status {resp.status}")
        return json.loads(raw.decode("utf-8"))
    finally:
        conn.close()


def _resolve_docker_socket(candidates: tuple[str, ...] = DEFAULT_DOCKER_SOCKET_CANDIDATES) -> str | None:
    if not hasattr(socket, "AF_UNIX"):
        return None
    for cand in candidates:
        p = Path(cand)
        try:
            st = os.lstat(p)
        except OSError:
            continue
        if stat.S_ISSOCK(st.st_mode):
            return str(p)
    return None


def _is_protected_or_managed_container(name: str, labels: Mapping[str, Any]) -> bool:
    clean_name = name.lstrip("/").strip().lower()
    if clean_name == "miot_central":
        return True
    if str(labels.get("com.xiaomi-nas-plugin-hub.managed") or "").strip().lower() == "true":
        return True
    if str(labels.get("io.xiaomi.pluginhub.managed") or "").strip().lower() == "true":
        return True
    return False


def discover_docker_candidates(
    *,
    existing_apps: Iterable[Mapping[str, Any]] = (),
    reserved_ports: Collection[int] = HUB_RESERVED_PORTS,
    socket_candidates: tuple[str, ...] = DEFAULT_DOCKER_SOCKET_CANDIDATES,
    docker_get: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """Read-only Docker Engine v1.41 container discovery (standalone & Compose)."""
    presets_public = [
        {
            "id": p["id"],
            "label": p["label"],
            "scheme": p["scheme"],
            "defaultPort": p["defaultPort"],
            "entryPath": p["entryPath"],
            "tlsInsecure": p["tlsInsecure"],
            "recommendedMode": p["recommendedMode"],
            "sendForwardedPrefix": p["sendForwardedPrefix"],
            "summary": p["summary"],
            "note": p["note"],
        }
        for p in WEB_APP_PRESETS
    ]

    if docker_get is None:
        sock_path = _resolve_docker_socket(socket_candidates)
        if sock_path is None:
            return {
                "available": False,
                "reason": "未检测到 /var/run/docker.sock，仍可手动填写本机回环端口创建卡片。",
                "candidates": [],
                "presets": presets_public,
            }

        def fetch(api_path: str) -> Any:
            return _default_docker_api_get(sock_path, api_path, timeout=3.0)
    else:
        fetch = docker_get

    try:
        raw_containers = fetch(f"/{DOCKER_ENGINE_API_VERSION}/containers/json?all=1")
    except Exception as exc:
        return {
            "available": False,
            "reason": f"连接 Docker 引擎失败（{type(exc).__name__}），仍可手动填写端口。",
            "candidates": [],
            "presets": presets_public,
        }

    if not isinstance(raw_containers, list):
        return {
            "available": False,
            "reason": "Docker 容器列表响应无效",
            "candidates": [],
            "presets": presets_public,
        }

    reserved = set(reserved_ports)
    existing_by_port: dict[int, str] = {}
    existing_by_container: dict[str, str] = {}
    for card in existing_apps:
        target = card.get("target") if isinstance(card.get("target"), Mapping) else {}
        c_port = target.get("port")
        if isinstance(c_port, int):
            existing_by_port[c_port] = str(card.get("key") or "")
        cont = card.get("container") if isinstance(card.get("container"), Mapping) else {}
        c_name = str(cont.get("name") or "").strip().lower()
        if c_name:
            existing_by_container[c_name] = str(card.get("key") or "")

    candidates: list[dict[str, Any]] = []
    host_inspect_count = 0

    for item in raw_containers:
        if not isinstance(item, Mapping):
            continue
        cid = str(item.get("Id") or "").strip()
        names = item.get("Names") if isinstance(item.get("Names"), list) else []
        raw_name = str(names[0] if names else cid[:12]).lstrip("/").strip()
        labels = item.get("Labels") if isinstance(item.get("Labels"), Mapping) else {}
        if not raw_name or _is_protected_or_managed_container(raw_name, labels):
            continue

        image = str(item.get("Image") or "").strip()
        state = str(item.get("State") or "").strip().lower() or "unknown"
        status_text = str(item.get("Status") or state).strip()
        compose_project = str(labels.get("com.docker.compose.project") or "").strip() or None
        compose_service = str(labels.get("com.docker.compose.service") or "").strip() or None
        preset = _match_preset(image, raw_name)

        host_cfg = item.get("HostConfig") if isinstance(item.get("HostConfig"), Mapping) else {}
        net_mode = str(host_cfg.get("NetworkMode") or "").strip().lower()
        net_settings = item.get("NetworkSettings") if isinstance(item.get("NetworkSettings"), Mapping) else {}
        networks_map = net_settings.get("Networks") if isinstance(net_settings.get("Networks"), Mapping) else {}
        is_host_network = net_mode == "host" or "host" in networks_map

        tcp_ports: list[int] = []
        raw_ports = item.get("Ports") if isinstance(item.get("Ports"), list) else []
        for p_item in raw_ports:
            if not isinstance(p_item, Mapping):
                continue
            if str(p_item.get("Type") or "tcp").lower() != "tcp":
                continue
            pub_port = p_item.get("PublicPort")
            if type(pub_port) is int and 1024 <= pub_port <= 65535 and pub_port not in reserved:
                if pub_port not in tcp_ports:
                    tcp_ports.append(pub_port)

        if not tcp_ports and is_host_network and cid and host_inspect_count < 24:
            host_inspect_count += 1
            try:
                detail = fetch(f"/{DOCKER_ENGINE_API_VERSION}/containers/{urllib.parse.quote(cid, safe='')}/json")
                cfg = detail.get("Config") if isinstance(detail, Mapping) else {}
                exposed = cfg.get("ExposedPorts") if isinstance(cfg, Mapping) else {}
                if isinstance(exposed, Mapping):
                    for spec in exposed:
                        port_part, _, proto = str(spec).partition("/")
                        if proto.lower() in ("", "tcp") and port_part.isdigit():
                            num = int(port_part)
                            if 1024 <= num <= 65535 and num not in reserved and num not in tcp_ports:
                                tcp_ports.append(num)
            except Exception:
                pass

        if not tcp_ports and is_host_network and preset:
            p_def = int(preset["defaultPort"])
            if 1024 <= p_def <= 65535 and p_def not in reserved:
                tcp_ports.append(p_def)

        suggested_port = tcp_ports[0] if tcp_ports else None
        if preset and int(preset["defaultPort"]) in tcp_ports:
            suggested_port = int(preset["defaultPort"])

        linked_key = existing_by_container.get(raw_name.lower())
        if not linked_key and suggested_port is not None:
            linked_key = existing_by_port.get(suggested_port)

        candidates.append({
            "containerId": cid[:12],
            "name": raw_name,
            "image": image,
            "state": state,
            "status": status_text,
            "networkMode": "host" if is_host_network else (net_mode or "bridge"),
            "composeProject": compose_project,
            "composeService": compose_service,
            "ports": sorted(tcp_ports),
            "suggestedPort": suggested_port,
            "suggestedScheme": preset["scheme"] if preset else "http",
            "suggestedEntryPath": preset["entryPath"] if preset else "/",
            "suggestedOpenMode": preset["recommendedMode"] if preset else "proxy_direct",
            "suggestedTlsInsecure": bool(preset["tlsInsecure"]) if preset else False,
            "suggestedSendForwardedPrefix": bool(preset["sendForwardedPrefix"]) if preset else False,
            "presetId": preset["id"] if preset else None,
            "presetLabel": preset["label"] if preset else None,
            "presetNote": preset["note"] if preset else None,
            "alreadyLinkedKey": linked_key,
        })

    candidates.sort(key=lambda c: (0 if c["state"] == "running" else 1, c["name"].lower()))
    return {
        "available": True,
        "reason": None,
        "candidates": candidates,
        "presets": presets_public,
    }


_UNSET = object()
_SYMLINK_FILE_SIG = (-1, -1, -1, -1)
_STALE_FILE_SIG = (-2, -2, -2, -2)
_SYMLINK_DIR_SIG = (-1, -1, -1)


def _freeze_card(card: Mapping[str, Any]) -> Mapping[str, Any]:
    frozen = dict(card)
    target = frozen.get("target")
    if isinstance(target, Mapping):
        frozen["target"] = MappingProxyType(dict(target))
    container = frozen.get("container")
    if isinstance(container, Mapping):
        frozen["container"] = MappingProxyType(dict(container))
    return MappingProxyType(frozen)


def _thaw_card(card: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(card)
    target = out.get("target")
    if isinstance(target, Mapping):
        out["target"] = dict(target)
    container = out.get("container")
    if isinstance(container, Mapping):
        out["container"] = dict(container)
    return out


@dataclass(frozen=True, slots=True)
class _WebAppSnapshot:
    cards_by_key: Mapping[str, Mapping[str, Any]]
    cards_order: tuple[Mapping[str, Any], ...]
    file_signature: tuple[int, int, int, int] | None


@dataclass(frozen=True, slots=True)
class _ReservedPortsSnapshot:
    ports: frozenset[int]
    dir_signature: tuple[int, int, int] | None
    loaded_at: float


class WebAppStore:
    """Thread-safe atomic persistence and HMAC proxy cookie manager for custom Web app cards."""

    def __init__(
        self,
        *,
        hub_root: Path,
        nas_root: Path,
        user_id: str,
        allowed_users: Collection[str] | None = None,
        cookie_secret: bytes | None = None,
        state_dir: Path | None = None,
        registry_path: Path | None = None,
        extra_reserved_ports: Collection[int] = (),
        sync_projections_cb: Callable[[], Any] | None = None,
        reserved_ports_cache_ttl: float = RESERVED_PORTS_CACHE_TTL_SEC,
        logger: logging.Logger | None = None,
    ) -> None:
        self.hub_root = Path(hub_root)
        self.nas_root = Path(nas_root)
        self.user_id = _norm_uid(user_id) or "u10001"
        self.uid_num = self.user_id.lstrip("u") or "10001"
        base_allowed = {_norm_uid(str(u)) for u in (allowed_users or {self.user_id}) if str(u).strip()}
        self.allowed_users = base_allowed or {self.user_id}
        self.state_dir = Path(state_dir) if state_dir is not None else (self.hub_root / "state")
        self.registry_path = Path(registry_path) if registry_path is not None else (self.nas_root / "data" / "plugin" / f"{self.user_id}.list")
        self._extra_reserved_ports = frozenset(int(p) for p in extra_reserved_ports if isinstance(p, int))
        self._sync_projections_cb = sync_projections_cb
        self._logger = logger
        self._lock = threading.RLock()
        self._active_mutations = 0
        self._snapshot: _WebAppSnapshot | None = None
        self._reserved_ports_cache_ttl = max(0.0, float(reserved_ports_cache_ttl))
        self._reserved_ports_lock = threading.Lock()
        self._reserved_ports_snapshot: _ReservedPortsSnapshot | None = None
        key_material = cookie_secret if cookie_secret is not None else secrets.token_bytes(32)
        self._cookie_key = derive_domain_key(key_material, "hub-webapp-proxy-cookie")
        self._try_load_initial_snapshot()
        self.reserved_ports()

    @property
    def db_path(self) -> Path:
        return self.hub_root / WEB_APPS_FILENAME

    @property
    def icons_dir(self) -> Path:
        return self.hub_root / WEBAPP_ICONS_DIRNAME

    def _db_file_signature(self) -> tuple[int, int, int, int] | None:
        if self.hub_root.is_symlink():
            return _SYMLINK_FILE_SIG
        try:
            st = os.lstat(self.db_path)
        except FileNotFoundError:
            return None
        except OSError:
            return _SYMLINK_FILE_SIG
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return _SYMLINK_FILE_SIG
        return (st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)

    def _state_dir_signature(self) -> tuple[int, int, int] | None:
        try:
            st = os.lstat(self.state_dir)
        except FileNotFoundError:
            return None
        except OSError:
            return _SYMLINK_DIR_SIG
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            return _SYMLINK_DIR_SIG
        return (st.st_ino, st.st_mtime_ns, st.st_ctime_ns)

    def _publish_snapshot_unlocked(
        self,
        doc: Mapping[str, Any],
        *,
        file_signature: Any = _UNSET,
    ) -> _WebAppSnapshot:
        frozen_cards = tuple(_freeze_card(item) for item in doc["apps"])
        cards_by_key = MappingProxyType({str(card["key"]): card for card in frozen_cards})
        sig = self._db_file_signature() if file_signature is _UNSET else file_signature
        snap = _WebAppSnapshot(
            cards_by_key=cards_by_key,
            cards_order=frozen_cards,
            file_signature=sig,
        )
        self._snapshot = snap
        return snap

    def _refresh_snapshot_from_disk_unlocked(self) -> _WebAppSnapshot:
        sig_before = self._db_file_signature()
        doc = load_web_apps_document(self.hub_root)
        sig_after = self._db_file_signature()
        return self._publish_snapshot_unlocked(
            doc,
            file_signature=sig_after if sig_before == sig_after else sig_before,
        )

    def _try_load_initial_snapshot(self) -> None:
        try:
            with self._lock:
                self._refresh_snapshot_from_disk_unlocked()
        except WebAppError:
            self._snapshot = None

    def _get_snapshot(self) -> _WebAppSnapshot:
        snap = self._snapshot
        if snap is not None:
            if self._active_mutations > 0:
                return snap
            cur_sig = self._db_file_signature()
            if cur_sig == snap.file_signature:
                return snap
            if not self._lock.acquire(blocking=False):
                return snap
            try:
                latest = self._snapshot
                if self._active_mutations > 0 and latest is not None:
                    return latest
                sig_before = self._db_file_signature()
                if latest is not None and sig_before == latest.file_signature:
                    return latest
                return self._refresh_snapshot_from_disk_unlocked()
            finally:
                self._lock.release()

        with self._lock:
            latest = self._snapshot
            sig_before = self._db_file_signature()
            if latest is not None and sig_before == latest.file_signature:
                return latest
            return self._refresh_snapshot_from_disk_unlocked()

    def _scan_reserved_ports_unlocked(self) -> frozenset[int]:
        reserved = set(HUB_RESERVED_PORTS) | set(self._extra_reserved_ports)
        if self.state_dir.is_dir() and not self.state_dir.is_symlink():
            for state_file in sorted(self.state_dir.glob("*.json")):
                if state_file.is_symlink():
                    continue
                try:
                    raw = read_regular_file_bytes(state_file, max_bytes=256 * 1024)
                    state = json_loads_dict(raw)
                    if state.get("managed") is not True:
                        continue
                    manifest = state.get("manifest")
                    if isinstance(manifest, Mapping):
                        port = manifest.get("port")
                        if type(port) is int and 1024 <= port <= 65535:
                            reserved.add(port)
                except (SecurityBoundaryError, ValueError, OSError):
                    continue
        return frozenset(reserved)

    def reserved_ports(self) -> frozenset[int]:
        snap = self._reserved_ports_snapshot
        cur_sig = self._state_dir_signature()
        now = time.monotonic()
        if (
            snap is not None
            and snap.dir_signature == cur_sig
            and (now - snap.loaded_at) < self._reserved_ports_cache_ttl
        ):
            return snap.ports
        with self._reserved_ports_lock:
            snap = self._reserved_ports_snapshot
            sig_before = self._state_dir_signature()
            now = time.monotonic()
            if (
                snap is not None
                and snap.dir_signature == sig_before
                and (now - snap.loaded_at) < self._reserved_ports_cache_ttl
            ):
                return snap.ports
            ports = self._scan_reserved_ports_unlocked()
            sig_after = self._state_dir_signature()
            self._reserved_ports_snapshot = _ReservedPortsSnapshot(
                ports=ports,
                dir_signature=sig_after if sig_before == sig_after else sig_before,
                loaded_at=time.monotonic(),
            )
            return ports

    def _occupied_numeric_ids(self, current_apps: Iterable[Mapping[str, Any]]) -> set[int]:
        used = {HUB_SELF_APP_ID, *RESERVED_FIRST_PARTY_PROJECTION_IDS.values()}
        for app in current_apps:
            if type(app.get("id")) is int:
                used.add(int(app["id"]))
        if self.state_dir.is_dir() and not self.state_dir.is_symlink():
            for state_file in sorted(self.state_dir.glob("*.json")):
                if state_file.is_symlink():
                    continue
                try:
                    raw = read_regular_file_bytes(state_file, max_bytes=256 * 1024)
                    state = json_loads_dict(raw)
                    manifest = state.get("manifest")
                    if isinstance(manifest, Mapping) and type(manifest.get("pluginId")) is int:
                        used.add(int(manifest["pluginId"]))
                except (SecurityBoundaryError, ValueError, OSError):
                    continue
        if self.registry_path.is_file() and not self.registry_path.is_symlink():
            try:
                raw_reg = read_regular_file_bytes(self.registry_path, max_bytes=2 * 1024 * 1024)
                reg = json_loads_dict(raw_reg)
                for entry in reg.values():
                    if isinstance(entry, Mapping):
                        info = entry.get("info")
                        if isinstance(info, Mapping) and type(info.get("id")) is int:
                            used.add(int(info["id"]))
            except (SecurityBoundaryError, ValueError, OSError):
                pass
        return used

    def _allocate_id_unlocked(self, current_apps: list[dict[str, Any]]) -> int:
        if len(current_apps) >= MAX_WEB_APPS:
            raise WebAppError(
                f"自定义 Web 应用卡片已达上限（{MAX_WEB_APPS} 张），请先删除闲置卡片",
                code="WEB_APP_LIMIT_REACHED",
                status_code=409,
            )
        used = self._occupied_numeric_ids(current_apps)
        for cand in range(WEB_APP_ID_MIN, WEB_APP_ID_MAX + 1):
            if cand not in used:
                return cand
        raise WebAppError("12001–12999 原生卡片保留号段已耗尽", code="WEB_APP_LIMIT_REACHED", status_code=409)

    def _validate_payload(
        self,
        payload: Mapping[str, Any],
        *,
        existing_apps: list[dict[str, Any]],
        editing_key: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(payload, Mapping):
            raise WebAppError("请求体必须是 JSON 对象", code="INVALID_REQUEST", status_code=400)
        name_raw = payload.get("name")
        if not isinstance(name_raw, str) or _has_control_chars(name_raw):
            raise WebAppError("应用名称不能为空且不能包含控制字符", code="INVALID_NAME", status_code=400)
        name = name_raw.strip()
        if not (1 <= len(name) <= 40):
            raise WebAppError("应用名称长度须在 1 到 40 个字符之间", code="INVALID_NAME", status_code=400)

        summary_raw = payload.get("summary", "")
        if summary_raw is None:
            summary_raw = ""
        if not isinstance(summary_raw, str) or _has_control_chars(summary_raw):
            raise WebAppError("应用简介包含非法控制字符", code="INVALID_SUMMARY", status_code=400)
        summary = summary_raw.strip()
        if len(summary) > 120:
            raise WebAppError("应用简介不能超过 120 个字符", code="INVALID_SUMMARY", status_code=400)

        target_raw = payload.get("target")
        if not isinstance(target_raw, Mapping):
            raise WebAppError("缺少目标服务配置 target", code="INVALID_TARGET", status_code=400)
        host_raw = target_raw.get("host", "127.0.0.1")
        if host_raw not in (None, "", "127.0.0.1"):
            raise WebAppError("目标主机仅允许回环地址 127.0.0.1", code="SSRF_HOST_FORBIDDEN", status_code=400)
        scheme = target_raw.get("scheme")
        if scheme not in SCHEMES:
            raise WebAppError("目标协议仅支持 http 或 https", code="INVALID_SCHEME", status_code=400)
        port = target_raw.get("port")
        if type(port) is not int or not (1024 <= port <= 65535):
            raise WebAppError("目标端口必须是 1024 到 65535 之间的整数", code="INVALID_PORT", status_code=400)
        if port in self.reserved_ports():
            raise WebAppError(f"端口 {port} 已被系统或托管插件保留占用", code="RESERVED_PORT", status_code=409)
        entry_path = normalize_entry_path(target_raw.get("entryPath", "/"))
        tls_insecure_raw = target_raw.get("tlsInsecure", False)
        if type(tls_insecure_raw) is not bool:
            raise WebAppError("tlsInsecure 必须是布尔值", code="INVALID_TARGET", status_code=400)
        tls_insecure = tls_insecure_raw if scheme == "https" else False

        open_mode = payload.get("openMode")
        if open_mode not in OPEN_MODES:
            raise WebAppError("接入模式必须是 proxy_direct、proxy_rewrite_base 或 redirect", code="INVALID_OPEN_MODE", status_code=400)

        send_forwarded_prefix = payload.get("sendForwardedPrefix", False)
        if type(send_forwarded_prefix) is not bool:
            raise WebAppError("sendForwardedPrefix 必须是布尔值", code="INVALID_REQUEST", status_code=400)
        auto_redirect_on_lan = payload.get("autoRedirectOnLan", True)
        if type(auto_redirect_on_lan) is not bool:
            raise WebAppError("autoRedirectOnLan 必须是布尔值", code="INVALID_REQUEST", status_code=400)
        pinned = payload.get("pinned", True)
        if type(pinned) is not bool:
            raise WebAppError("pinned 必须是布尔值", code="INVALID_REQUEST", status_code=400)

        for other in existing_apps:
            if editing_key is not None and other["key"] == editing_key:
                continue
            ot = other["target"]
            if ot["scheme"] == scheme and ot["port"] == port and ot["entryPath"] == entry_path:
                raise WebAppError(
                    f"已存在指向 {scheme}://127.0.0.1:{port}{entry_path} 的 Web 应用卡片（{other['name']}）",
                    code="WEB_APP_TARGET_CONFLICT",
                    status_code=409,
                )

        container_out: dict[str, Any] | None = None
        if payload.get("container") is not None:
            c_raw = payload.get("container")
            if not isinstance(c_raw, Mapping):
                raise WebAppError("container 字段格式无效", code="INVALID_REQUEST", status_code=400)
            c_name = str(c_raw.get("name") or "").strip()
            c_image = str(c_raw.get("image") or "").strip()
            c_proj_raw = c_raw.get("composeProject")
            c_proj = str(c_proj_raw).strip() if isinstance(c_proj_raw, str) and c_proj_raw.strip() else None
            if any(_has_control_chars(s) for s in (c_name, c_image, c_proj or "")):
                raise WebAppError("容器信息包含非法控制字符", code="INVALID_REQUEST", status_code=400)
            if c_name or c_image or c_proj:
                container_out = {
                    "name": c_name[:128],
                    "image": c_image[:200],
                    "composeProject": c_proj[:128] if c_proj else None,
                }

        return {
            "name": name,
            "summary": summary,
            "target": {
                "host": "127.0.0.1",
                "scheme": scheme,
                "port": port,
                "entryPath": entry_path,
                "tlsInsecure": tls_insecure,
            },
            "openMode": open_mode,
            "sendForwardedPrefix": bool(send_forwarded_prefix),
            "autoRedirectOnLan": bool(auto_redirect_on_lan),
            "container": container_out,
            "pinned": bool(pinned),
        }

    def list_apps(self) -> list[dict[str, Any]]:
        snap = self._get_snapshot()
        return [_thaw_card(item) for item in snap.cards_order]

    def get_app(self, key: str) -> dict[str, Any] | None:
        if not web_app_key_valid(key):
            return None
        snap = self._get_snapshot()
        card = snap.cards_by_key.get(key)
        return _thaw_card(card) if card is not None else None

    def serialize_public_app(self, card: Mapping[str, Any], uid_num: str | None = None) -> dict[str, Any]:
        key = str(card["key"])
        icon_ver = int(card.get("iconVersion") or 1)
        target = dict(card["target"])
        entry_path = str(target.get("entryPath") or "/")
        pinned = bool(card.get("pinned", True))
        eff_uid = (uid_num or self.uid_num).lstrip("u") or self.uid_num
        open_mode = str(card["openMode"])
        return {
            "id": int(card["id"]),
            "key": key,
            "name": str(card["name"]),
            "summary": str(card.get("summary") or ""),
            "target": target,
            "openMode": open_mode,
            "sendForwardedPrefix": bool(card.get("sendForwardedPrefix", False)),
            "autoRedirectOnLan": bool(card.get("autoRedirectOnLan", True)),
            "container": dict(card["container"]) if isinstance(card.get("container"), Mapping) else None,
            "iconVersion": icon_ver,
            "pinned": pinned,
            "iconUrl": f"catalog/webapp-icons/{key}.png?v={icon_ver}",
            "nativeProjectionUrl": f"/plugin/{eff_uid}/{key}/index.html#/" if pinned else None,
            "lanProxyPreviewUrl": f"web-apps/{key}/app{entry_path}" if open_mode != "redirect" else None,
            "createdAt": int(card.get("createdAt") or 0),
            "updatedAt": int(card.get("updatedAt") or 0),
        }

    def _persist_document_with_projection_sync(
        self,
        previous_doc: dict[str, Any],
        next_doc: dict[str, Any],
        *,
        sync_card: dict[str, Any] | None = None,
        icon_bytes: bytes | None = None,
        removed_key: str | None = None,
    ) -> None:
        with self._lock:
            self._active_mutations += 1
            try:
                _mkdir_mode(self.hub_root, 0o755)
                old_icon_bytes: bytes | None = None
                if sync_card is not None and icon_bytes is not None:
                    _mkdir_mode(self.icons_dir, 0o755)
                    icon_file = _safe_child_path(self.icons_dir, f"{sync_card['key']}.png")
                    if icon_file.is_file():
                        old_icon_bytes = read_regular_file_bytes(icon_file, max_bytes=MAX_ICON_UPLOAD_BYTES)
                committed_document = False
                written_sig: tuple[int, int, int, int] | None = None
                try:
                    if sync_card is not None and icon_bytes is not None:
                        _atomic_write_public_bytes(icon_file, icon_bytes, mode=0o644)
                    if sync_card is not None:
                        sync_card_icon_to_www(self.hub_root, self.nas_root, sync_card)
                    atomic_write_json(self.db_path, next_doc, mode=0o600)
                    written_sig = self._db_file_signature()
                    committed_document = True
                    if self._sync_projections_cb is not None:
                        self._sync_projections_cb()
                except Exception:
                    if committed_document:
                        try:
                            atomic_write_json(self.db_path, previous_doc, mode=0o600)
                            rollback_sig = self._db_file_signature()
                            self._publish_snapshot_unlocked(previous_doc, file_signature=rollback_sig)
                        except Exception:
                            pass  # Keep original failure visible; continue restoring the icon.
                    if sync_card is not None:
                        try:
                            if old_icon_bytes is not None:
                                _atomic_write_public_bytes(
                                    _safe_child_path(self.icons_dir, f"{sync_card['key']}.png"),
                                    old_icon_bytes,
                                    mode=0o644,
                                )
                                sync_card_icon_to_www(self.hub_root, self.nas_root, sync_card)
                            elif icon_bytes is not None:
                                _remove_card_icon_files(self.hub_root, self.nas_root, sync_card["key"])
                        except Exception:
                            pass
                    raise

                if self._sync_projections_cb is not None:
                    try:
                        self._refresh_snapshot_from_disk_unlocked()
                    except WebAppError:
                        self._publish_snapshot_unlocked(next_doc, file_signature=_STALE_FILE_SIG)
                else:
                    self._publish_snapshot_unlocked(next_doc, file_signature=written_sig)
                if removed_key:
                    _remove_card_icon_files(self.hub_root, self.nas_root, removed_key)
            finally:
                self._active_mutations -= 1

    def create_app(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        with self._lock:
            previous_doc = load_web_apps_document(self.hub_root, for_update=True)
            existing = list(previous_doc["apps"])
            clean = self._validate_payload(payload, existing_apps=existing)
            new_id = self._allocate_id_unlocked(existing)
            key = f"{WEB_APP_KEY_PREFIX}{new_id}"
            icon_b64 = payload.get("iconPngBase64")
            icon_bytes = (
                _decode_icon_base64(icon_b64)
                if icon_b64 is not None
                else generate_default_icon_png(clean["name"], key=key)
            )
            now = int(time.time())
            card: dict[str, Any] = {
                "id": new_id,
                "key": key,
                **clean,
                "iconVersion": 1,
                "epoch": secrets.token_hex(16),
                "createdAt": now,
                "updatedAt": now,
            }
            next_doc = {
                "schemaVersion": WEB_APP_SCHEMA_VERSION,
                "apps": [*existing, card],
            }
            self._persist_document_with_projection_sync(
                previous_doc,
                next_doc,
                sync_card=card,
                icon_bytes=icon_bytes,
            )
            if self._logger is not None:
                log_utils.log_event(
                    self._logger,
                    logging.INFO,
                    "web_app_created",
                    web_app_key=key,
                    open_mode=card["openMode"],
                    port=card["target"]["port"],
                    pinned=card["pinned"],
                    persist=True,
                )
            return dict(card)

    def update_app(self, key: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        if not web_app_key_valid(key):
            raise WebAppError("无效的自定义 Web 应用卡片标识", code="INVALID_WEB_APP_KEY", status_code=400)
        with self._lock:
            previous_doc = load_web_apps_document(self.hub_root, for_update=True)
            existing = list(previous_doc["apps"])
            idx = next((i for i, item in enumerate(existing) if item["key"] == key), -1)
            if idx < 0:
                raise WebAppError(f"未找到自定义 Web 应用卡片 {key}", code="WEB_APP_NOT_FOUND", status_code=404)
            prev_card = existing[idx]
            merged_input = {
                "name": payload.get("name", prev_card["name"]),
                "summary": payload.get("summary", prev_card["summary"]),
                "target": payload.get("target", prev_card["target"]),
                "openMode": payload.get("openMode", prev_card["openMode"]),
                "sendForwardedPrefix": payload.get("sendForwardedPrefix", prev_card["sendForwardedPrefix"]),
                "autoRedirectOnLan": payload.get("autoRedirectOnLan", prev_card["autoRedirectOnLan"]),
                "container": payload["container"] if "container" in payload else prev_card.get("container"),
                "pinned": payload.get("pinned", prev_card["pinned"]),
            }
            clean = self._validate_payload(merged_input, existing_apps=existing, editing_key=key)

            icon_bytes: bytes | None = None
            icon_ver = int(prev_card.get("iconVersion") or 1)
            if payload.get("iconPngBase64") is not None:
                icon_bytes = _decode_icon_base64(payload.get("iconPngBase64"))
                icon_ver += 1
            elif payload.get("resetIcon") is True:
                icon_bytes = generate_default_icon_png(clean["name"], key=key)
                icon_ver += 1

            now = int(time.time())
            updated_card: dict[str, Any] = {
                "id": prev_card["id"],
                "key": key,
                **clean,
                "iconVersion": icon_ver,
                "epoch": secrets.token_hex(16),
                "createdAt": int(prev_card.get("createdAt") or now),
                "updatedAt": now,
            }
            next_apps = list(existing)
            next_apps[idx] = updated_card
            next_doc = {"schemaVersion": WEB_APP_SCHEMA_VERSION, "apps": next_apps}
            self._persist_document_with_projection_sync(
                previous_doc,
                next_doc,
                sync_card=updated_card,
                icon_bytes=icon_bytes,
            )
            if self._logger is not None:
                log_utils.log_event(
                    self._logger,
                    logging.INFO,
                    "web_app_updated",
                    web_app_key=key,
                    open_mode=updated_card["openMode"],
                    port=updated_card["target"]["port"],
                    pinned=updated_card["pinned"],
                    persist=True,
                )
            return dict(updated_card)

    def set_pinned(self, key: str, pinned: bool) -> dict[str, Any]:
        if not web_app_key_valid(key):
            raise WebAppError("无效的自定义 Web 应用卡片标识", code="INVALID_WEB_APP_KEY", status_code=400)
        if type(pinned) is not bool:
            raise WebAppError("pinned 必须是布尔值", code="INVALID_REQUEST", status_code=400)
        with self._lock:
            previous_doc = load_web_apps_document(self.hub_root, for_update=True)
            existing = list(previous_doc["apps"])
            idx = next((i for i, item in enumerate(existing) if item["key"] == key), -1)
            if idx < 0:
                raise WebAppError(f"未找到自定义 Web 应用卡片 {key}", code="WEB_APP_NOT_FOUND", status_code=404)
            prev_card = existing[idx]
            updated_card = {
                **prev_card,
                "pinned": pinned,
                "epoch": secrets.token_hex(16),
                "updatedAt": int(time.time()),
            }
            next_apps = list(existing)
            next_apps[idx] = updated_card
            next_doc = {"schemaVersion": WEB_APP_SCHEMA_VERSION, "apps": next_apps}
            self._persist_document_with_projection_sync(
                previous_doc,
                next_doc,
                sync_card=updated_card if pinned else None,
            )
            if self._logger is not None:
                log_utils.log_event(
                    self._logger,
                    logging.INFO,
                    "web_app_pin_changed",
                    web_app_key=key,
                    pinned=pinned,
                    persist=True,
                )
            return dict(updated_card)

    def delete_app(self, key: str) -> dict[str, Any]:
        if not web_app_key_valid(key):
            raise WebAppError("无效的自定义 Web 应用卡片标识", code="INVALID_WEB_APP_KEY", status_code=400)
        with self._lock:
            previous_doc = load_web_apps_document(self.hub_root, for_update=True)
            existing = list(previous_doc["apps"])
            idx = next((i for i, item in enumerate(existing) if item["key"] == key), -1)
            if idx < 0:
                raise WebAppError(f"未找到自定义 Web 应用卡片 {key}", code="WEB_APP_NOT_FOUND", status_code=404)
            removed = existing[idx]
            next_apps = [item for item in existing if item["key"] != key]
            next_doc = {"schemaVersion": WEB_APP_SCHEMA_VERSION, "apps": next_apps}
            self._persist_document_with_projection_sync(
                previous_doc,
                next_doc,
                removed_key=key,
            )
            if self._logger is not None:
                log_utils.log_event(
                    self._logger,
                    logging.INFO,
                    "web_app_deleted",
                    web_app_key=key,
                    persist=True,
                )
            return {"deleted": True, "key": key, "id": int(removed["id"])}

    def read_icon_bytes(self, key: str) -> bytes | None:
        if not web_app_key_valid(key):
            return None
        with self._lock:
            card = self.get_app(key)
            if card is None:
                return None
            _mkdir_mode(self.icons_dir, 0o755)
            icon_path = _safe_child_path(self.icons_dir, f"{key}.png")
            if icon_path.is_file():
                try:
                    raw = read_regular_file_bytes(icon_path, max_bytes=MAX_ICON_UPLOAD_BYTES)
                    validate_png_bytes(raw)
                    return raw
                except (SecurityBoundaryError, WebAppError):
                    pass
            generated = generate_default_icon_png(card["name"], key=key)
            _atomic_write_public_bytes(icon_path, generated, mode=0o644)
            return generated

    def _cookie_sig(self, body: str) -> str:
        return hmac.new(self._cookie_key, body.encode("ascii"), hashlib.sha256).hexdigest()

    def mint_cookie_token(
        self,
        user_id: str,
        card: Mapping[str, Any],
        *,
        now: int | None = None,
    ) -> tuple[str, int]:
        owner_u = _norm_uid(user_id)
        if owner_u not in self.allowed_users:
            raise WebAppError("当前账号不在受信任机主白名单中", code="FORBIDDEN", status_code=403)
        issued = int(time.time() if now is None else now)
        expires = issued + WEB_APP_COOKIE_TTL_SEC
        body = f"v1.{issued}.{expires}.{owner_u}.{card['key']}.{card['epoch']}"
        token = f"{body}.{self._cookie_sig(body)}"
        return token, WEB_APP_COOKIE_TTL_SEC

    def verify_cookie_token(
        self,
        token: str | None,
        *,
        expected_key: str,
        expected_owner_u: str,
        require_pinned: bool = True,
        now: int | None = None,
    ) -> tuple[dict[str, Any] | None, bool]:
        if not isinstance(token, str) or not token or len(token) > WEB_APP_COOKIE_MAX_CHARS or not token.isascii():
            return None, False
        if "." not in token:
            return None, False
        body, sig = token.rsplit(".", 1)
        if not hmac.compare_digest(self._cookie_sig(body), sig):
            return None, False
        parts = body.split(".")
        if len(parts) != 6 or parts[0] != "v1":
            return None, False
        try:
            issued = int(parts[1])
            expires = int(parts[2])
        except ValueError:
            return None, False
        token_owner_u = _norm_uid(parts[3])
        token_key = parts[4]
        token_epoch = parts[5]

        cur_now = int(time.time() if now is None else now)
        if issued > cur_now + 60 or expires <= cur_now:
            return None, False
        if token_owner_u not in self.allowed_users or token_owner_u != _norm_uid(expected_owner_u):
            return None, False
        if token_key != expected_key or not web_app_key_valid(expected_key):
            return None, False

        card = self.get_app(expected_key)
        if card is None or card["openMode"] == "redirect":
            return None, False
        if require_pinned and card["pinned"] is not True:
            return None, False
        if not hmac.compare_digest(str(card["epoch"]), token_epoch):
            return None, False
        needs_renew = (expires - cur_now) < WEB_APP_COOKIE_RENEW_THRESHOLD_SEC
        return card, needs_renew

"""Constants, presets, card validation, icon PNG handling, and launcher helpers for Web apps."""

from __future__ import annotations

import base64
import hashlib
import os
import re
import secrets
import struct
import time
import zlib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .security import SecurityBoundaryError, read_regular_file_bytes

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


class WebAppError(RuntimeError):
    """Structured error raised for custom Web app store, probe, or validation failures."""

    def __init__(self, message: str, *, code: str = "WEB_APP_ERROR", status_code: int = 400):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def register_web_app_error(cls: type[Exception]) -> None:
    """Bind the HubError-backed WebAppError class from hub.web_apps."""
    global WebAppError
    WebAppError = cls  # type: ignore[assignment,misc]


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

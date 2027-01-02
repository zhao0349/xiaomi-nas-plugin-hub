"""Loopback HTTP/HTTPS probing, HTML metadata parsing, and favicon inspection for Web apps."""

from __future__ import annotations

import base64
import functools
import http.client
import ssl
import time
import urllib.parse
import zlib
from collections.abc import Collection, Mapping
from html.parser import HTMLParser
from typing import Any

from . import web_apps_icons as _icons
from .web_apps_icons import (
    _IMAGE_MIME_WHITELIST,
    _ROOT_ASSET_PREFIXES,
    HUB_RESERVED_PORTS,
    MAX_FAVICON_BYTES,
    MAX_ICON_BASE64_CHARS,
    MAX_PROBE_BODY_BYTES,
    SCHEMES,
    WEB_APP_PRESETS,
    _has_control_chars,
    normalize_entry_path,
    validate_png_bytes,
)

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
        raise _icons.WebAppError("探测路径无效", code="INVALID_ENTRY_PATH", status_code=400)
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
        raise _icons.WebAppError("仅支持 http 或 https 协议", code="INVALID_SCHEME", status_code=400)
    if type(port) is not int or not (1024 <= port <= 65535):
        raise _icons.WebAppError("端口必须在 1024 到 65535 之间", code="INVALID_PORT", status_code=400)
    if port in set(reserved_ports):
        raise _icons.WebAppError(f"端口 {port} 为系统或已安装插件保留端口，禁止探测", code="RESERVED_PORT", status_code=409)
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
                except (ValueError, _icons.WebAppError):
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
            except (OSError, http.client.HTTPException, ssl.SSLError, TimeoutError, _icons.WebAppError):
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

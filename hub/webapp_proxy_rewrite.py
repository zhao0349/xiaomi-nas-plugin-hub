"""Header, cookie, HTML <base> rewriting and HTTP/WebSocket stream relays for WebAppProxyServer."""

from __future__ import annotations

import asyncio
import gzip
import html
import io
import re
import urllib.parse
import zlib
from html.parser import HTMLParser

from .web_apps import WEB_APP_COOKIE_PREFIX, _has_control_chars

PROXY_CHUNK_BYTES = 64 * 1024
MAX_HEADER_BLOCK_BYTES = 64 * 1024
MAX_CONCURRENT_PROXY_CONNS = 64
MAX_REWRITE_HTML_BYTES = 1024 * 1024
MAX_REWRITE_GZIP_BYTES = 2 * 1024 * 1024
HEADER_READ_TIMEOUT_SEC = 15.0
UPSTREAM_CONNECT_TIMEOUT_SEC = 10.0

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_ALLOWED_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})

_NATIVE_APP_ROUTE_RE = re.compile(r"^(/plugin/(u?[0-9]+)/(xmhubweb[0-9]+)/app)(/.*)?$")
_LAN_APP_ROUTE_RE = re.compile(r"^(/web-apps/(xmhubweb[0-9]+)/app)(/.*)?$")
_SAFE_PUBLIC_PREFIX_RE = re.compile(r"^/(?:web-apps|plugin/u?[0-9]+)/(?:xmhubweb[0-9]+)/app$")

_HOP_BY_HOP_HEADERS = frozenset({
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "proxy-connection",
})
_STRIP_UPSTREAM_HEADERS = _HOP_BY_HOP_HEADERS | frozenset({
    "x-hub-session",
    "x-csrf-token",
    "x-xmhub-lan-proxy-token",
    "x-xmhub-public-prefix",
    "x-xmhub-webapp-hop",
    "x-forwarded-prefix",
    "x-forwarded-host",
    "x-forwarded-proto",
    "sec-websocket-key",
    "sec-websocket-version",
})
_STRIP_DOWNSTREAM_HEADERS = _HOP_BY_HOP_HEADERS | frozenset({
    "service-worker-allowed",
    "x-frame-options",
})


def _strip_csp_frame_ancestors(raw_csp: str) -> str:
    kept: list[str] = []
    for part in raw_csp.split(";"):
        trimmed = part.strip()
        if not trimmed:
            continue
        directive = trimmed.split(None, 1)[0].lower()
        if directive == "frame-ancestors":
            continue
        kept.append(trimmed)
    return "; ".join(kept)


def _is_gateway_cookie(name: str) -> bool:
    lowered = name.strip().lower()
    return (
        lowered.startswith(WEB_APP_COOKIE_PREFIX)
        or lowered in ("sysauth", "sysauth_https", "stok", "xiaomi_plugin_hub_session")
        or lowered.startswith("xiaomi_") and lowered.endswith("_session")
    )


def _filter_upstream_cookies(raw_cookie: str) -> str:
    kept: list[str] = []
    for segment in raw_cookie.split(";"):
        if "=" not in segment:
            continue
        name, val = segment.split("=", 1)
        cname = name.strip()
        if not cname or _has_control_chars(cname) or _has_control_chars(val):
            continue
        if _is_gateway_cookie(cname):
            continue
        kept.append(f"{cname}={val.strip()}")
    return "; ".join(kept)


def _extract_host_without_port(host_hdr: str) -> str:
    cleaned = host_hdr.strip().lower()
    if not cleaned:
        return ""
    if cleaned.startswith("["):
        end = cleaned.find("]")
        return cleaned[1:end] if end > 0 else cleaned
    return cleaned.split(":", 1)[0]


def _rewrite_location_header(
    location: str,
    *,
    public_app_prefix: str,
    client_host: str,
    target_port: int,
) -> str:
    cleaned = location.strip()
    if not cleaned or _has_control_chars(cleaned):
        return location
    if cleaned.startswith("/") and not cleaned.startswith("//"):
        if (
            cleaned == public_app_prefix
            or cleaned.startswith(public_app_prefix + "/")
            or cleaned.startswith(public_app_prefix + "?")
        ):
            return cleaned
        return f"{public_app_prefix}{cleaned}"

    try:
        parsed = urllib.parse.urlsplit(cleaned)
    except ValueError:
        return cleaned
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return cleaned

    loc_host = parsed.hostname.lower()
    try:
        loc_port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    except ValueError:
        return cleaned
    client_no_port = _extract_host_without_port(client_host)
    same_loopback = loc_host in ("127.0.0.1", "localhost") and loc_port == target_port
    same_proxy_host = bool(client_no_port) and loc_host == client_no_port
    if not (same_loopback or same_proxy_host):
        return cleaned

    rel = parsed.path or "/"
    if not rel.startswith("/"):
        rel = "/" + rel
    if (
        rel != public_app_prefix
        and not rel.startswith(public_app_prefix + "/")
    ):
        rel = f"{public_app_prefix}{rel}"
    if parsed.query:
        rel = f"{rel}?{parsed.query}"
    if parsed.fragment:
        rel = f"{rel}#{parsed.fragment}"
    return rel


def _rewrite_upstream_set_cookie(
    raw_value: str,
    *,
    public_app_prefix: str,
    client_host: str,
    is_https: bool,
) -> str | None:
    parts = [seg.strip() for seg in raw_value.split(";") if seg.strip()]
    if not parts or "=" not in parts[0]:
        return None
    nv = parts[0]
    name, _value = nv.split("=", 1)
    if not name.strip() or _is_gateway_cookie(name):
        return None
    rewritten_attrs: list[str] = []
    seen_path = False

    for attr in parts[1:]:
        attr_name, _sep, value = attr.partition("=")
        low = attr_name.strip().lower()
        if low == "domain":
            # Reverse-proxied application cookies are scoped to this host.
            continue
        elif low == "path":
            seen_path = True
            orig_path = value.strip() or "/"
            if not orig_path.startswith("/"):
                orig_path = "/" + orig_path
            if orig_path == "/":
                new_path = f"{public_app_prefix}/"
            elif orig_path == public_app_prefix or orig_path.startswith(public_app_prefix + "/"):
                new_path = orig_path
            else:
                new_path = f"{public_app_prefix}{orig_path}"
            rewritten_attrs.append(f"Path={new_path}")
        elif is_https and low in ("secure", "partitioned", "samesite"):
            continue
        else:
            rewritten_attrs.append(attr)

    if not seen_path:
        rewritten_attrs.append(f"Path={public_app_prefix}/")
    if is_https:
        rewritten_attrs.extend(["Secure", "SameSite=None", "Partitioned"])
    return "; ".join([nv, *rewritten_attrs])


def rewrite_html_base_href(html_text: str, public_app_prefix: str) -> str:
    """Rewrite existing `<base href>` or inject `<base href>` right after `<head>`."""
    href_val = html.escape(f"{public_app_prefix}/", quote=True)
    base_tag = f'<base href="{href_val}">'

    class Locator(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=False)
            self.base = None
            self.head = None

        def handle_starttag(self, tag, attrs):
            if tag == "base" and self.base is None:
                self.base = (self.getpos(), len(self.get_starttag_text()))
            elif tag == "head" and self.head is None:
                self.head = (self.getpos(), len(self.get_starttag_text()))

        def handle_startendtag(self, tag, attrs):
            self.handle_starttag(tag, attrs)

    locator = Locator()
    locator.feed(html_text)
    match = locator.base or locator.head
    if match is None:
        return base_tag + html_text
    (row, column), length = match
    offset = sum(len(line) + 1 for line in html_text.split("\n", row - 1)[:row - 1]) + column
    end = offset + length
    return html_text[:offset if locator.base else end] + base_tag + html_text[end:]


def _status_reason(status: int) -> str:
    reasons = {
        101: "Switching Protocols",
        200: "OK",
        201: "Created",
        204: "No Content",
        206: "Partial Content",
        301: "Moved Permanently",
        302: "Found",
        304: "Not Modified",
        307: "Temporary Redirect",
        308: "Permanent Redirect",
        400: "Bad Request",
        401: "Unauthorized",
        403: "Forbidden",
        404: "Not Found",
        405: "Method Not Allowed",
        413: "Payload Too Large",
        502: "Bad Gateway",
        503: "Service Unavailable",
        504: "Gateway Timeout",
        508: "Loop Detected",
    }
    return reasons.get(status, "OK")


async def write_response_head(
    writer: asyncio.StreamWriter,
    status_code: int,
    reason: str,
    headers: list[tuple[str, str]],
) -> None:
    head_bytes = (
        f"HTTP/1.1 {status_code} {reason}\r\n"
        + "\r\n".join(f"{k}: {v}" for k, v in headers)
        + "\r\n\r\n"
    ).encode("latin-1")
    writer.write(head_bytes)
    await writer.drain()


async def pump_fixed_length(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    remaining: int,
) -> None:
    while remaining > 0:
        chunk = await reader.read(min(PROXY_CHUNK_BYTES, remaining))
        if not chunk:
            break
        writer.write(chunk)
        await writer.drain()
        remaining -= len(chunk)


def chunk_length(size_line: bytes) -> int:
    text, semicolon, _ = size_line[:-2].partition(b";")
    if semicolon:
        # RFC 9112 §7.1.1 allows BWS immediately before the extension delimiter.
        text = text.rstrip(b" \t")
    if not re.fullmatch(rb"[0-9A-Fa-f]+", text):
        raise ValueError("Invalid HTTP chunk length")
    return int(text, 16)


async def pump_chunked_stream(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
) -> None:
    while True:
        size_line = await reader.readuntil(b"\r\n")
        chunk_len = chunk_length(size_line)
        if chunk_len == 0:
            while True:
                trailer = await reader.readuntil(b"\r\n")
                if trailer == b"\r\n":
                    break
            writer.write(b"0\r\n\r\n")
            await writer.drain()
            break
        writer.write(f"{chunk_len:x}\r\n".encode("ascii"))
        remaining = chunk_len
        while remaining > 0:
            buf = await reader.read(min(PROXY_CHUNK_BYTES, remaining))
            if not buf:
                raise EOFError("Truncated chunked stream")
            writer.write(buf)
            await writer.drain()
            remaining -= len(buf)
        crlf = await reader.readexactly(2)
        if crlf != b"\r\n":
            raise ValueError("Malformed chunk terminator")
        writer.write(b"\r\n")
        await writer.drain()


async def stream_passthrough(
    *,
    upstream_reader: asyncio.StreamReader,
    client_writer: asyncio.StreamWriter,
    status_code: int,
    reason: str,
    rewritten_headers: list[tuple[str, str]],
    resp_cl: int | None,
    resp_chunked: bool,
) -> None:
    headers = list(rewritten_headers)
    headers.append(("Connection", "close"))
    if resp_chunked:
        headers.append(("Transfer-Encoding", "chunked"))
        await write_response_head(client_writer, status_code, reason, headers)
        await pump_chunked_stream(upstream_reader, client_writer)
        return
    if resp_cl is not None:
        headers.append(("Content-Length", str(resp_cl)))
        await write_response_head(client_writer, status_code, reason, headers)
        await pump_fixed_length(upstream_reader, client_writer, resp_cl)
        return
    await write_response_head(client_writer, status_code, reason, headers)
    while True:
        buf = await upstream_reader.read(PROXY_CHUNK_BYTES)
        if not buf:
            break
        client_writer.write(buf)
        await client_writer.drain()


async def stream_or_rewrite_html(
    *,
    upstream_reader: asyncio.StreamReader,
    client_writer: asyncio.StreamWriter,
    status_code: int,
    reason: str,
    rewritten_headers: list[tuple[str, str]],
    resp_cl: int | None,
    resp_chunked: bool,
    resp_encoding: str,
    public_app_prefix: str,
) -> None:
    buffered = bytearray()
    overflowed = False
    remaining_fixed = resp_cl

    if resp_chunked:
        while True:
            size_line = await upstream_reader.readuntil(b"\r\n")
            chunk_len = chunk_length(size_line)
            if chunk_len == 0:
                while True:
                    trailer = await upstream_reader.readuntil(b"\r\n")
                    if trailer == b"\r\n":
                        break
                break
            rem = chunk_len
            while rem > 0:
                buf = await upstream_reader.read(min(PROXY_CHUNK_BYTES, rem))
                if not buf:
                    raise EOFError("Truncated upstream chunk")
                rem -= len(buf)
                if not overflowed:
                    buffered.extend(buf)
                    if len(buffered) > MAX_REWRITE_HTML_BYTES:
                        overflowed = True
                        hdrs = [*rewritten_headers, ("Transfer-Encoding", "chunked"), ("Connection", "close")]
                        await write_response_head(client_writer, status_code, reason, hdrs)
                        raw_buf = bytes(buffered)
                        buffered.clear()
                        client_writer.write(f"{len(raw_buf):x}\r\n".encode("ascii") + raw_buf + b"\r\n")
                        await client_writer.drain()
                else:
                    client_writer.write(f"{len(buf):x}\r\n".encode("ascii") + buf + b"\r\n")
                    await client_writer.drain()
            crlf = await upstream_reader.readexactly(2)
            if crlf != b"\r\n":
                raise ValueError("Malformed upstream chunk ending")
            if overflowed:
                continue
        if overflowed:
            client_writer.write(b"0\r\n\r\n")
            await client_writer.drain()
            return
    else:
        while True:
            to_read = (
                min(PROXY_CHUNK_BYTES, remaining_fixed)
                if remaining_fixed is not None
                else PROXY_CHUNK_BYTES
            )
            if to_read <= 0:
                break
            buf = await upstream_reader.read(to_read)
            if not buf:
                break
            if remaining_fixed is not None:
                remaining_fixed -= len(buf)
            if not overflowed:
                buffered.extend(buf)
                if len(buffered) > MAX_REWRITE_HTML_BYTES:
                    overflowed = True
                    hdrs = list(rewritten_headers)
                    if resp_cl is not None:
                        hdrs.append(("Content-Length", str(resp_cl)))
                    hdrs.append(("Connection", "close"))
                    await write_response_head(client_writer, status_code, reason, hdrs)
                    client_writer.write(bytes(buffered))
                    buffered.clear()
                    await client_writer.drain()
            else:
                client_writer.write(buf)
                await client_writer.drain()
        if overflowed:
            return

    raw_bytes = bytes(buffered)
    plain_bytes = raw_bytes
    did_gunzip = False
    if resp_encoding == "gzip":
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(raw_bytes)) as stream:
                decompressed = stream.read(MAX_REWRITE_GZIP_BYTES + 1)
            if len(decompressed) <= MAX_REWRITE_GZIP_BYTES:
                plain_bytes = decompressed
                did_gunzip = True
            else:
                plain_bytes = raw_bytes
        except (OSError, EOFError, zlib.error):
            plain_bytes = raw_bytes

    if resp_encoding == "gzip" and not did_gunzip:
        # Gzip exceeded decompression cap or was corrupt: pass original compressed bytes untouched.
        out_headers = list(rewritten_headers)
        out_headers.append(("Content-Length", str(len(raw_bytes))))
        out_headers.append(("Connection", "close"))
        await write_response_head(client_writer, status_code, reason, out_headers)
        client_writer.write(raw_bytes)
        await client_writer.drain()
        return

    content_type = next((v for k, v in rewritten_headers if k.lower() == "content-type"), "")
    charset = re.search(r"charset\s*=\s*[\"']?([\w.-]+)", content_type, re.IGNORECASE)
    encoding = charset.group(1) if charset else "utf-8"
    try:
        rewritten_text = rewrite_html_base_href(plain_bytes.decode(encoding), public_app_prefix)
        out_bytes = rewritten_text.encode(encoding)
    except (LookupError, UnicodeError):
        out_headers = list(rewritten_headers)
        out_headers.extend([("Content-Length", str(len(raw_bytes))), ("Connection", "close")])
        await write_response_head(client_writer, status_code, reason, out_headers)
        client_writer.write(raw_bytes)
        await client_writer.drain()
        return
    out_headers = [
        (k, v)
        for k, v in rewritten_headers
        if k.lower() not in {"content-encoding", "etag", "content-md5"}
    ]
    out_headers.append(("Content-Length", str(len(out_bytes))))
    out_headers.append(("Connection", "close"))
    await write_response_head(client_writer, status_code, reason, out_headers)
    client_writer.write(out_bytes)
    await client_writer.drain()


async def tunnel_websocket(
    client_reader: asyncio.StreamReader,
    client_writer: asyncio.StreamWriter,
    upstream_reader: asyncio.StreamReader,
    upstream_writer: asyncio.StreamWriter,
) -> None:
    async def pump(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
        try:
            while True:
                data = await src.read(PROXY_CHUNK_BYTES)
                if not data:
                    break
                dst.write(data)
                await dst.drain()
        except Exception:
            pass
        finally:
            try:
                if dst.can_write_eof():
                    dst.write_eof()
            except Exception:
                pass

    t1 = asyncio.create_task(pump(client_reader, upstream_writer))
    t2 = asyncio.create_task(pump(upstream_reader, client_writer))
    await asyncio.gather(t1, t2, return_exceptions=True)

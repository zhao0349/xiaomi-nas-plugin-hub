"""Shared HTTP static asset caching, ETag revalidation, and runtime gzip negotiation.

Zero external dependencies (Python 3.12 standard library only) so the module can be
imported directly by Hub and vendored into standalone plugin runtimes.
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
import stat
import threading
import zlib
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import parse_qs, urlsplit
from wsgiref.util import FileWrapper

DEFAULT_STATIC_CACHE_MAX_BYTES = 8 * 1024 * 1024
GZIP_MIN_BYTES = 1024
GZIP_LEVEL = 5

COMPRESSIBLE_MEDIA_TYPES: frozenset[str] = frozenset(
    {
        "application/json",
        "application/javascript",
        "text/javascript",
        "text/css",
        "image/svg+xml",
    }
)

IMMUTABLE_CACHE_CONTROL = "private, max-age=31536000, immutable"
REVALIDATE_CACHE_CONTROL = "private, no-cache"
NO_STORE_CACHE_CONTROL = "no-store"

_HEX_VERSION_RE = re.compile(r"^[0-9a-f]{8,64}$")
_QVALUE_RE = re.compile(r"^(?:0(?:\.[0-9]{0,3})?|1(?:\.0{0,3})?)$")


def normalize_media_type(content_type: str) -> str:
    """Return the lowercase media type without parameters (e.g. charset)."""
    return (content_type or "").split(";", 1)[0].strip().lower()


def is_compressible_content_type(content_type: str) -> bool:
    """Return True if the media type is eligible for runtime gzip compression."""
    return normalize_media_type(content_type) in COMPRESSIBLE_MEDIA_TYPES


def guess_static_mime(path: Path) -> str:
    """Return the canonical Content-Type for a static asset path."""
    suffix = path.suffix.lower()
    if suffix in (".js", ".mjs"):
        return "application/javascript; charset=utf-8"
    if suffix == ".css":
        return "text/css; charset=utf-8"
    if suffix == ".svg":
        return "image/svg+xml"
    if suffix == ".woff2":
        return "font/woff2"
    return mimetypes.guess_type(path.name)[0] or "application/octet-stream"


def compress_gzip(data: bytes | bytearray | memoryview, *, level: int = GZIP_LEVEL) -> bytes:
    """Compress raw bytes into a deterministic gzip stream (mtime=0) using stdlib zlib."""
    compressor = zlib.compressobj(level, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
    return compressor.compress(data) + compressor.flush()


def _iter_header_values(values: Sequence[str] | str | None) -> Iterable[str]:
    if values is None:
        return ()
    if isinstance(values, str):
        return (values,)
    return values


def accepts_gzip(accept_encoding: Sequence[str] | str | None) -> bool:
    """Return True if Accept-Encoding allows gzip with a non-zero quality value."""
    gzip_q: float | None = None
    wildcard_q: float | None = None
    for header_value in _iter_header_values(accept_encoding):
        for raw_item in header_value.split(","):
            item = raw_item.strip()
            if not item:
                continue
            parts = [part.strip() for part in item.split(";")]
            coding = parts[0].lower()
            if not coding:
                continue
            q = 1.0
            valid = True
            for param in parts[1:]:
                if not param:
                    continue
                if "=" not in param:
                    continue
                key, val = param.split("=", 1)
                if key.strip().lower() == "q":
                    q_text = val.strip()
                    if not _QVALUE_RE.fullmatch(q_text):
                        valid = False
                        break
                    q = float(q_text)
            if not valid:
                continue
            if coding in ("gzip", "x-gzip"):
                gzip_q = q if gzip_q is None else max(gzip_q, q)
            elif coding == "*":
                wildcard_q = q if wildcard_q is None else max(wildcard_q, q)
    if gzip_q is not None:
        return gzip_q > 0.0
    if wildcard_q is not None:
        return wildcard_q > 0.0
    return False


def _strip_weak_prefix(tag: str) -> str:
    text = tag.strip()
    if text.startswith(("W/", "w/")):
        return text[2:].strip()
    return text


def _split_if_none_match(header_value: str) -> list[str]:
    """Split an If-None-Match header value into individual entity-tag tokens."""
    tokens: list[str] = []
    buf: list[str] = []
    in_quotes = False
    escaped = False
    for ch in header_value:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if ch == "\\" and in_quotes:
            buf.append(ch)
            escaped = True
            continue
        if ch == '"':
            in_quotes = not in_quotes
            buf.append(ch)
            continue
        if ch == "," and not in_quotes:
            token = "".join(buf).strip()
            if token:
                tokens.append(token)
            buf.clear()
            continue
        buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        tokens.append(tail)
    return tokens


def etag_matches(if_none_match: Sequence[str] | str | None, etag: str) -> bool:
    """Evaluate If-None-Match using RFC 9110 weak comparison."""
    target = _strip_weak_prefix(etag)
    if not target:
        return False
    for header_value in _iter_header_values(if_none_match):
        for token in _split_if_none_match(header_value):
            if token == "*":
                return True
            if _strip_weak_prefix(token) == target:
                return True
    return False


def merge_vary(existing: str | None, token: str) -> str:
    """Merge a field name into an existing Vary header without duplication."""
    if not existing or not existing.strip():
        return token
    items = [part.strip() for part in existing.split(",") if part.strip()]
    if "*" in items:
        return "*"
    lower_set = {part.lower() for part in items}
    if token.lower() not in lower_set:
        items.append(token)
    return ", ".join(items)


def version_query_matches(raw_path: str, sha256_hex: str) -> bool:
    """Return True if raw_path carries a ?v=<hex> fingerprint matching sha256_hex."""
    if not raw_path or "?" not in raw_path:
        return False
    try:
        query = urlsplit(raw_path).query
    except ValueError:
        return False
    if not query:
        return False
    versions = parse_qs(query, keep_blank_values=False).get("v")
    if not versions or len(versions) != 1:
        return False
    candidate = versions[0].strip().lower()
    if not _HEX_VERSION_RE.fullmatch(candidate):
        return False
    return sha256_hex.startswith(candidate)


@dataclass(frozen=True)
class CachedStaticAsset:
    """Immutable snapshot of a cached static file with per-representation ETags and optional precompressed gzip."""

    path: str
    mtime_ns: int
    size: int
    content_type: str
    raw_bytes: bytes
    sha256_hex: str
    etag: str
    gzip_bytes: bytes | None
    gzip_etag: str | None
    mem_bytes: int


class StaticAssetCache:
    """Thread-safe, byte-bounded LRU cache for static files validated by (st_mtime_ns, st_size)."""

    def __init__(self, max_bytes: int = DEFAULT_STATIC_CACHE_MAX_BYTES) -> None:
        if max_bytes < 0:
            raise ValueError("max_bytes must be non-negative")
        self._max_bytes = int(max_bytes)
        self._lock = threading.Lock()
        self._entries: OrderedDict[str, CachedStaticAsset] = OrderedDict()
        self._current_bytes = 0

    @property
    def max_bytes(self) -> int:
        return self._max_bytes

    @property
    def current_bytes(self) -> int:
        with self._lock:
            return self._current_bytes

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._current_bytes = 0

    def get(
        self,
        path: Path,
        content_type: str | None = None,
        *,
        max_file_bytes: int | None = None,
    ) -> CachedStaticAsset | None:
        """Return a fresh CachedStaticAsset for path, reading from disk only on cache miss/staleness."""
        try:
            resolved = path.resolve()
            st = resolved.stat()
        except OSError:
            return None
        if not stat.S_ISREG(st.st_mode):
            return None
        if max_file_bytes is not None and st.st_size > max_file_bytes:
            return None

        resolved_key = str(resolved)
        effective_ct = content_type or guess_static_mime(resolved)

        with self._lock:
            cached = self._entries.get(resolved_key)
            if (
                cached is not None
                and cached.mtime_ns == st.st_mtime_ns
                and cached.size == st.st_size
                and cached.content_type == effective_ct
            ):
                self._entries.move_to_end(resolved_key)
                return cached

        try:
            raw = resolved.read_bytes()
            st_after = resolved.stat()
        except OSError:
            return None
        if not stat.S_ISREG(st_after.st_mode):
            return None
        if max_file_bytes is not None and len(raw) > max_file_bytes:
            return None

        sha256_hex = hashlib.sha256(raw).hexdigest()
        etag = f'"{sha256_hex}"'
        gzip_bytes: bytes | None = None
        gzip_etag: str | None = None
        if is_compressible_content_type(effective_ct) and len(raw) >= GZIP_MIN_BYTES:
            compressed = compress_gzip(raw)
            if len(compressed) < len(raw):
                gzip_bytes = compressed
                gzip_etag = f'"{hashlib.sha256(compressed).hexdigest()}"'

        mem_bytes = len(raw) + (len(gzip_bytes) if gzip_bytes is not None else 0)
        asset = CachedStaticAsset(
            path=resolved_key,
            mtime_ns=st_after.st_mtime_ns,
            size=len(raw),
            content_type=effective_ct,
            raw_bytes=raw,
            sha256_hex=sha256_hex,
            etag=etag,
            gzip_bytes=gzip_bytes,
            gzip_etag=gzip_etag,
            mem_bytes=mem_bytes,
        )

        # Only cache when the file did not change mid-read and fits within the ceiling.
        if (
            st_after.st_mtime_ns == st.st_mtime_ns
            and st_after.st_size == len(raw)
            and mem_bytes <= self._max_bytes
        ):
            with self._lock:
                existing = self._entries.pop(resolved_key, None)
                if existing is not None:
                    self._current_bytes -= existing.mem_bytes
                self._entries[resolved_key] = asset
                self._current_bytes += asset.mem_bytes
                while self._current_bytes > self._max_bytes and self._entries:
                    _, evicted = self._entries.popitem(last=False)
                    self._current_bytes -= evicted.mem_bytes

        return asset


_FALLBACK_STATIC_CACHE = StaticAssetCache()


def get_server_static_cache(server: Any) -> StaticAssetCache:
    """Return the server's StaticAssetCache instance, falling back to a process-local cache."""
    cache = getattr(server, "static_asset_cache", None)
    if isinstance(cache, StaticAssetCache):
        return cache
    return _FALLBACK_STATIC_CACHE


def _get_header_ci(headers: Mapping[str, str], target_lower: str) -> tuple[str, str] | None:
    for key, val in headers.items():
        if key.lower() == target_lower:
            return key, val
    return None


def handler_header_values(handler: Any, name: str) -> list[str]:
    """Safely extract all values for an HTTP request header from a BaseHTTPRequestHandler."""
    hdrs = getattr(handler, "headers", None)
    if hdrs is None:
        return []
    if hasattr(hdrs, "get_all"):
        return [str(v) for v in (hdrs.get_all(name) or [])]
    val = hdrs.get(name)
    if val is not None:
        return [str(val)]
    lower = name.lower()
    return [str(v) for k, v in hdrs.items() if str(k).lower() == lower]


def negotiate_payload_delivery(
    status: int,
    payload: bytes | bytearray | memoryview,
    content_type: str,
    extra_headers: Mapping[str, str] | None,
    accept_encoding_values: Sequence[str] | str | None,
    *,
    precompressed_gzip: bytes | None = None,
) -> tuple[bytes, dict[str, str]]:
    """Apply gzip negotiation and header merging while respecting security guardrails.

    Skips compression for:
    - Error responses (status >= 400) or bodyless statuses (< 200, 204, 304)
    - Responses carrying Set-Cookie or an existing Content-Encoding
    - Non-compressible MIME types (including text/html, image/png, video/*, octet-stream)
    - Payloads smaller than GZIP_MIN_BYTES (1,024 bytes)
    """
    headers: dict[str, str] = dict(extra_headers) if extra_headers else {}
    raw = bytes(payload)
    status_int = int(status)

    if status_int < 200 or status_int in (204, 304) or status_int >= 400:
        return raw, headers
    if _get_header_ci(headers, "set-cookie") is not None:
        return raw, headers
    if _get_header_ci(headers, "content-encoding") is not None:
        return raw, headers
    if not is_compressible_content_type(content_type):
        return raw, headers
    if len(raw) < GZIP_MIN_BYTES:
        return raw, headers

    vary_entry = _get_header_ci(headers, "vary")
    if vary_entry is not None:
        headers[vary_entry[0]] = merge_vary(vary_entry[1], "Accept-Encoding")
    else:
        headers["Vary"] = "Accept-Encoding"

    if not accepts_gzip(accept_encoding_values):
        return raw, headers

    if precompressed_gzip is not None:
        compressed = precompressed_gzip
    else:
        compressed = compress_gzip(raw)

    if len(compressed) < len(raw):
        headers["Content-Encoding"] = "gzip"
        return compressed, headers
    return raw, headers


def send_static_file(
    handler: Any,
    target: Path,
    *,
    content_type: str | None = None,
    cache: StaticAssetCache | None = None,
    max_file_bytes: int | None = None,
) -> bool:
    """Serve a static file with bounded LRU caching, ETag revalidation, and precomputed gzip.

    Returns True if the response was sent (200 or 304), or False if the file could not be read
    (caller should respond with 404).
    """
    effective_cache = cache if cache is not None else get_server_static_cache(getattr(handler, "server", None))
    asset = effective_cache.get(target, content_type=content_type, max_file_bytes=max_file_bytes)
    if asset is None:
        return False

    raw_path = str(getattr(handler, "path", "") or "")
    cache_control = (
        IMMUTABLE_CACHE_CONTROL
        if version_query_matches(raw_path, asset.sha256_hex)
        else REVALIDATE_CACHE_CONTROL
    )
    accept_encoding_values = handler_header_values(handler, "Accept-Encoding")
    use_gzip = (
        asset.gzip_bytes is not None
        and asset.gzip_etag is not None
        and accepts_gzip(accept_encoding_values)
    )
    selected_etag = asset.gzip_etag if use_gzip else asset.etag

    extra_headers: dict[str, str] = {
        "Cache-Control": cache_control,
        "ETag": selected_etag,
        "Vary": "Accept-Encoding",
    }

    method = str(getattr(handler, "command", "GET") or "GET").upper()
    if method in ("GET", "HEAD"):
        inm_values = handler_header_values(handler, "If-None-Match")
        if inm_values and etag_matches(inm_values, selected_etag):
            handler._send_bytes(
                HTTPStatus.NOT_MODIFIED,
                b"",
                asset.content_type,
                extra_headers,
            )
            return True

    handler._send_bytes(
        HTTPStatus.OK,
        asset.raw_bytes,
        asset.content_type,
        extra_headers,
        precompressed_gzip=asset.gzip_bytes if use_gzip else None,
    )
    return True


DEFAULT_SHARED_FONTS_DIR = Path("/data/plugin/plugin-hub/fonts")
MISANS_WEB_FAMILY = "MiSans Web"
MISANS_FONT_SPECS: tuple[tuple[str, int, str], ...] = (
    ("MiSans-Regular.woff2", 400, "MiSans/woff2/MiSans-Regular.woff2"),
    ("MiSans-Medium.woff2", 500, "MiSans/woff2/MiSans-Medium.woff2"),
    ("MiSans-Semibold.woff2", 600, "MiSans/woff2/MiSans-Semibold.woff2"),
    ("MiSans-Bold.woff2", 700, "MiSans/woff2/MiSans-Bold.woff2"),
)
MISANS_ALLOWED_FILENAMES: frozenset[str] = frozenset(name for name, _, _ in MISANS_FONT_SPECS)
MISANS_MANIFEST_FILENAME = "manifest.json"
FONT_STREAM_CHUNK_BYTES = 64 * 1024
MAX_FONT_FILE_BYTES = 16 * 1024 * 1024
_MAX_FONT_MANIFEST_BYTES = 64 * 1024
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_EMPTY_FONTS_CSS = b"/* MiSans web fonts pending or unavailable */\n"

_FONT_META_LOCK = threading.Lock()
_FONT_META_CACHE: dict[str, tuple[int, int, list[tuple[str, int, Path, int, str]]]] = {}


def resolve_shared_fonts_dir(
    *,
    explicit: Path | None = None,
    default_dir: Path | None = None,
    dev: bool = False,
) -> Path | None:
    """Resolve the persistent shared MiSans fonts directory, or None when disabled."""
    if explicit is not None:
        return Path(explicit)
    if "XMHUB_FONTS_DIR" in os.environ:
        env_val = os.environ["XMHUB_FONTS_DIR"].strip()
        return Path(env_val) if env_val else None
    if default_dir is not None:
        return Path(default_dir)
    if dev or os.name == "nt":
        return None
    return DEFAULT_SHARED_FONTS_DIR


def _is_safe_regular_file(path: Path, *, max_bytes: int) -> os.stat_result | None:
    try:
        if path.is_symlink():
            return None
        st = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > max_bytes:
        return None
    return st


def inspect_ready_fonts(fonts_dir: Path | None) -> list[tuple[str, int, Path, int, str]]:
    """Return all 4 verified (filename, weight, path, size, sha256) entries, or [] if incomplete."""
    if fonts_dir is None:
        return []
    try:
        if fonts_dir.is_symlink():
            return []
        dir_st = fonts_dir.lstat()
    except OSError:
        return []
    if not stat.S_ISDIR(dir_st.st_mode):
        return []
    manifest_path = fonts_dir / MISANS_MANIFEST_FILENAME
    manifest_st = _is_safe_regular_file(manifest_path, max_bytes=_MAX_FONT_MANIFEST_BYTES)
    if manifest_st is None:
        return []

    cache_key = str(fonts_dir)
    with _FONT_META_LOCK:
        cached = _FONT_META_CACHE.get(cache_key)
        if cached is not None and cached[0] == manifest_st.st_mtime_ns and cached[1] == manifest_st.st_size:
            return list(cached[2])

    try:
        doc = json.loads(manifest_path.read_bytes().decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return []
    if not isinstance(doc, dict):
        return []
    files_map = doc.get("files")
    if not isinstance(files_map, dict):
        return []

    entries: list[tuple[str, int, Path, int, str]] = []
    for filename, weight, _ in MISANS_FONT_SPECS:
        meta = files_map.get(filename)
        if not isinstance(meta, dict):
            return []
        expected_size = meta.get("size")
        expected_sha = meta.get("sha256")
        if (
            not isinstance(expected_size, int)
            or isinstance(expected_size, bool)
            or expected_size <= 0
            or expected_size > MAX_FONT_FILE_BYTES
            or not isinstance(expected_sha, str)
            or not _SHA256_HEX_RE.fullmatch(expected_sha)
        ):
            return []
        target = fonts_dir / filename
        file_st = _is_safe_regular_file(target, max_bytes=MAX_FONT_FILE_BYTES)
        if file_st is None or file_st.st_size != expected_size:
            return []
        entries.append((filename, weight, target, expected_size, expected_sha))

    with _FONT_META_LOCK:
        _FONT_META_CACHE[cache_key] = (manifest_st.st_mtime_ns, manifest_st.st_size, entries)
    return list(entries)


def build_shared_fonts_css(
    fonts_dir: Path | None,
    *,
    url_prefix: str = "./fonts/",
) -> tuple[bytes, str | None]:
    """Build dynamic @font-face CSS for ready MiSans weights, or an empty comment stylesheet."""
    entries = inspect_ready_fonts(fonts_dir)
    if not entries:
        return _EMPTY_FONTS_CSS, None
    prefix = url_prefix if url_prefix.endswith("/") else f"{url_prefix}/"
    blocks: list[str] = []
    for filename, weight, _target, _size, sha256_hex in entries:
        blocks.append(
            "@font-face {\n"
            f'  font-family: "{MISANS_WEB_FAMILY}";\n'
            "  font-style: normal;\n"
            f"  font-weight: {weight};\n"
            "  font-display: swap;\n"
            f'  src: url("{prefix}{filename}?v={sha256_hex[:16]}") format("woff2");\n'
            "}\n"
        )
    css_bytes = "\n".join(blocks).encode("utf-8")
    etag = f'"{hashlib.sha256(css_bytes).hexdigest()}"'
    return css_bytes, etag


def _resolve_ready_font_file(
    fonts_dir: Path | None,
    filename: str,
) -> tuple[Path, int, str] | None:
    if not filename or filename not in MISANS_ALLOWED_FILENAMES or "/" in filename or "\\" in filename or "\x00" in filename:
        return None
    for entry_name, _weight, target, size, sha256_hex in inspect_ready_fonts(fonts_dir):
        if entry_name == filename:
            return target, size, sha256_hex
    return None


def try_serve_shared_font_request(
    handler: Any,
    sub_path: str,
    *,
    fonts_dir: Path | None,
    url_prefix: str = "./fonts/",
) -> bool:
    """Handle /fonts.css and /fonts/<file>.woff2 for BaseHTTPRequestHandler-based servers.

    Streams font files in 64 KiB chunks without inserting them into StaticAssetCache.
    Returns True if the request was handled (including 304/404), False for unrelated paths.
    """
    if sub_path == "/fonts.css":
        css_bytes, etag = build_shared_fonts_css(fonts_dir, url_prefix=url_prefix)
        if etag is None:
            handler._send_bytes(
                HTTPStatus.OK,
                css_bytes,
                "text/css; charset=utf-8",
                {"Cache-Control": NO_STORE_CACHE_CONTROL},
            )
            return True
        headers: dict[str, str] = {
            "Cache-Control": REVALIDATE_CACHE_CONTROL,
            "ETag": etag,
            "Vary": "Accept-Encoding",
        }
        method = str(getattr(handler, "command", "GET") or "GET").upper()
        if method in ("GET", "HEAD"):
            inm = handler_header_values(handler, "If-None-Match")
            if inm and etag_matches(inm, etag):
                handler._send_bytes(HTTPStatus.NOT_MODIFIED, b"", "text/css; charset=utf-8", headers)
                return True
        handler._send_bytes(HTTPStatus.OK, css_bytes, "text/css; charset=utf-8", headers)
        return True

    if not sub_path.startswith("/fonts/"):
        return False

    filename = sub_path.removeprefix("/fonts/")
    resolved = _resolve_ready_font_file(fonts_dir, filename)
    if resolved is None:
        handler._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
        return True

    target, expected_size, sha256_hex = resolved
    raw_path = str(getattr(handler, "path", "") or "")
    etag = f'"{sha256_hex}"'
    cache_control = (
        IMMUTABLE_CACHE_CONTROL
        if version_query_matches(raw_path, sha256_hex)
        else REVALIDATE_CACHE_CONTROL
    )
    headers = {
        "Cache-Control": cache_control,
        "ETag": etag,
    }
    method = str(getattr(handler, "command", "GET") or "GET").upper()
    if method in ("GET", "HEAD"):
        inm = handler_header_values(handler, "If-None-Match")
        if inm and etag_matches(inm, etag):
            handler._send_bytes(HTTPStatus.NOT_MODIFIED, b"", "font/woff2", headers)
            return True

    if method == "HEAD":
        try:
            st = target.lstat()
        except OSError:
            handler._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return True
        if not stat.S_ISREG(st.st_mode) or st.st_size != expected_size:
            handler._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return True
        handler._send_bytes(HTTPStatus.OK, b"", "font/woff2", headers, content_length=expected_size)
        return True

    try:
        fh = target.open("rb")
    except OSError:
        handler._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
        return True
    with fh:
        try:
            st = os.fstat(fh.fileno())
        except OSError:
            handler._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return True
        if not stat.S_ISREG(st.st_mode) or st.st_size != expected_size:
            handler._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return True
        handler._send_bytes(
            HTTPStatus.OK,
            fh,
            "font/woff2",
            headers,
            content_length=expected_size,
        )
    return True


def try_serve_shared_font_wsgi(
    route: str,
    method: str,
    environ: Mapping[str, Any],
    start: Any,
    *,
    fonts_dir: Path | None,
    url_prefix: str = "./fonts/",
) -> Any | None:
    """Handle fonts.css and fonts/<file>.woff2 for WSGI applications, or return None."""
    if route == "fonts.css":
        css_bytes, etag = build_shared_fonts_css(fonts_dir, url_prefix=url_prefix)
        if etag is None:
            start(
                "200 OK",
                [
                    ("Content-Type", "text/css; charset=utf-8"),
                    ("Content-Length", str(len(css_bytes))),
                    ("Cache-Control", NO_STORE_CACHE_CONTROL),
                    ("X-Content-Type-Options", "nosniff"),
                ],
            )
            return [] if method == "HEAD" else [css_bytes]
        if_none_match = environ.get("HTTP_IF_NONE_MATCH")
        if if_none_match and etag_matches(if_none_match, etag):
            start(
                "304 Not Modified",
                [
                    ("Cache-Control", REVALIDATE_CACHE_CONTROL),
                    ("ETag", etag),
                    ("Vary", "Accept-Encoding"),
                    ("X-Content-Type-Options", "nosniff"),
                ],
            )
            return []
        body_out = css_bytes
        hdrs = [
            ("Content-Type", "text/css; charset=utf-8"),
            ("Cache-Control", REVALIDATE_CACHE_CONTROL),
            ("ETag", etag),
            ("Vary", "Accept-Encoding"),
            ("X-Content-Type-Options", "nosniff"),
        ]
        if method != "HEAD":
            body_out, negotiated = negotiate_payload_delivery(
                200,
                css_bytes,
                "text/css; charset=utf-8",
                {"Vary": "Accept-Encoding"},
                environ.get("HTTP_ACCEPT_ENCODING"),
            )
            if negotiated.get("Content-Encoding") == "gzip":
                hdrs.append(("Content-Encoding", "gzip"))
        hdrs.append(("Content-Length", str(len(body_out))))
        start("200 OK", hdrs)
        return [] if method == "HEAD" else [body_out]

    if not route.startswith("fonts/"):
        return None

    filename = route.removeprefix("fonts/")
    resolved = _resolve_ready_font_file(fonts_dir, filename)
    if resolved is None:
        not_found = b'{"ok":false,"error":"not found"}'
        start(
            "404 Not Found",
            [
                ("Content-Type", "application/json; charset=utf-8"),
                ("Content-Length", str(len(not_found))),
                ("Cache-Control", NO_STORE_CACHE_CONTROL),
                ("X-Content-Type-Options", "nosniff"),
            ],
        )
        return [] if method == "HEAD" else [not_found]

    target, expected_size, sha256_hex = resolved
    query_string = str(environ.get("QUERY_STRING", "") or "")
    raw_path = f"/{route}?{query_string}" if query_string else f"/{route}"
    etag = f'"{sha256_hex}"'
    cache_control = (
        IMMUTABLE_CACHE_CONTROL
        if version_query_matches(raw_path, sha256_hex)
        else REVALIDATE_CACHE_CONTROL
    )
    if_none_match = environ.get("HTTP_IF_NONE_MATCH")
    if if_none_match and etag_matches(if_none_match, etag):
        start(
            "304 Not Modified",
            [
                ("Cache-Control", cache_control),
                ("ETag", etag),
                ("X-Content-Type-Options", "nosniff"),
            ],
        )
        return []

    if method == "HEAD":
        try:
            st = target.lstat()
        except OSError:
            st = None
        if st is None or not stat.S_ISREG(st.st_mode) or st.st_size != expected_size:
            start("404 Not Found", [("Content-Type", "text/plain; charset=utf-8"), ("Content-Length", "0")])
            return []
        start(
            "200 OK",
            [
                ("Content-Type", "font/woff2"),
                ("Content-Length", str(expected_size)),
                ("Cache-Control", cache_control),
                ("ETag", etag),
                ("X-Content-Type-Options", "nosniff"),
            ],
        )
        return []

    try:
        fh = target.open("rb")
    except OSError:
        start("404 Not Found", [("Content-Type", "text/plain; charset=utf-8"), ("Content-Length", "0")])
        return []
    try:
        st = os.fstat(fh.fileno())
    except OSError:
        fh.close()
        start("404 Not Found", [("Content-Type", "text/plain; charset=utf-8"), ("Content-Length", "0")])
        return []
    if not stat.S_ISREG(st.st_mode) or st.st_size != expected_size:
        fh.close()
        start("404 Not Found", [("Content-Type", "text/plain; charset=utf-8"), ("Content-Length", "0")])
        return []
    start(
        "200 OK",
        [
            ("Content-Type", "font/woff2"),
            ("Content-Length", str(expected_size)),
            ("Cache-Control", cache_control),
            ("ETag", etag),
            ("X-Content-Type-Options", "nosniff"),
        ],
    )
    return FileWrapper(fh, FONT_STREAM_CHUNK_BYTES)


def send_http_bytes_response(
    handler: Any,
    status: int,
    payload: bytes | BinaryIO,
    content_type: str,
    *,
    validate_header: Callable[..., str],
    csp: str | Callable[[str], str],
    extra_headers: dict[str, str] | None = None,
    content_length: int | None = None,
    precompressed_gzip: bytes | None = None,
    reject_wildcard_cors: bool = False,
) -> None:
    """Send a bytes or fixed-length streaming HTTP response with standard Hub security headers."""
    is_bytes = isinstance(payload, (bytes, bytearray, memoryview))
    if not is_bytes and (content_length is None or content_length < 0):
        raise ValueError("streaming response requires known length")
    safe_content_type = validate_header(content_type, label="Content-Type")
    effective_extra: dict[str, str] = dict(extra_headers) if extra_headers else {}
    body_bytes: bytes | None = None
    if is_bytes:
        body_bytes, effective_extra = negotiate_payload_delivery(
            int(status),
            payload,
            safe_content_type,
            effective_extra,
            handler_header_values(handler, "Accept-Encoding"),
            precompressed_gzip=precompressed_gzip,
        )
    safe_extra = [
        (
            validate_header(header_name, label="header name"),
            validate_header(header_val, label="header value"),
        )
        for header_name, header_val in effective_extra.items()
    ]
    has_cache_control = any(name.lower() == "cache-control" for name, _ in safe_extra)
    status_int = int(status)
    bodyless_status = status_int in (204, 304)
    is_head = getattr(handler, "command", "GET") == "HEAD"
    handler.send_response(status)
    handler.send_header("Content-Type", safe_content_type)
    if not bodyless_status:
        resolved_len = (
            content_length
            if (content_length is not None and (body_bytes is None or (is_head and len(body_bytes) == 0)))
            else len(body_bytes or b"")
        )
        handler.send_header("Content-Length", str(resolved_len))
    if not has_cache_control:
        handler.send_header("Cache-Control", NO_STORE_CACHE_CONTROL)
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("X-Frame-Options", "SAMEORIGIN")
    handler.send_header("Content-Security-Policy", csp(safe_content_type) if callable(csp) else csp)
    for header_name, header_val in safe_extra:
        if reject_wildcard_cors and header_name.lower() == "access-control-allow-origin" and header_val.strip() == "*":
            raise RuntimeError("Wildcard Access-Control-Allow-Origin is prohibited")
        handler.send_header(header_name, header_val)
    try:
        handler.end_headers()
        if bodyless_status or is_head:
            return
        if body_bytes is not None:
            handler.wfile.write(body_bytes)
        else:
            while chunk := payload.read(FONT_STREAM_CHUNK_BYTES):
                handler.wfile.write(chunk)
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
        handler.close_connection = True

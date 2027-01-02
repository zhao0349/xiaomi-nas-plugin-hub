"""Silent background downloader for unmodified official MiSans WOFF2 web fonts.

Fetches only the four required WOFF2 entries from Xiaomi's official MiSans.zip via HTTP Range
requests so the NAS never downloads the full ~228 MiB archive, persists them outside release
directories under /data/plugin/plugin-hub/fonts/, and serves them across Hub and plugins via
hub.http_delivery.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import shutil
import ssl
import stat
import struct
import threading
import time
import urllib.error
import urllib.request
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin, urlsplit

from . import http_delivery, log_utils
from .mirror_transport import _PublicHTTPSHandler

OFFICIAL_MISANS_ZIP_URL = "https://hyperos.mi.com/font-download/MiSans.zip"

ALLOWED_FONT_HOSTS: frozenset[str] = frozenset({"hyperos.mi.com"})
ALLOWED_REDIRECT_SUFFIXES: tuple[str, ...] = (".mi.com", ".xiaomi.com", ".mi-img.com", ".xiaomi.net")

MIN_FREE_DISK_BYTES = 84 * 1024 * 1024
MIN_ZIP_BYTES = 10 * 1024 * 1024
MAX_ZIP_BYTES = 512 * 1024 * 1024
TAIL_PROBE_BYTES = 262144
MAX_CD_BYTES = 2 * 1024 * 1024
MIN_WOFF2_BYTES = 512 * 1024
MAX_WOFF2_BYTES = 16 * 1024 * 1024
LOCAL_EXTRA_PROBE_BYTES = 512
STREAM_CHUNK_BYTES = 64 * 1024
STALE_TMP_MAX_AGE_SEC = 3600.0
REQUEST_TIMEOUT_SEC = 20.0

INITIAL_DELAY_SEC = 5.0
RETRY_BACKOFF_SEC: tuple[float, ...] = (60.0, 300.0, 1800.0, 3600.0, 21600.0)


@dataclass(frozen=True)
class ZipMemberMeta:
    """Minimal central-directory entry metadata required for Range extraction."""

    name: str
    compression_method: int
    crc32: int
    comp_size: int
    uncomp_size: int
    local_header_offset: int
    name_len: int


def _is_allowed_font_host(host: str) -> bool:
    norm = (host or "").strip().lower().rstrip(".")
    if not norm:
        return False
    if norm in ALLOWED_FONT_HOSTS:
        return True
    return any(norm.endswith(suffix) and len(norm) > len(suffix) for suffix in ALLOWED_REDIRECT_SUFFIXES)


class _FontRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Allow only HTTPS redirects within official Xiaomi domains (no credentials, default port)."""

    def __init__(self, *, max_redirections: int = 3) -> None:
        super().__init__()
        self.max_redirections = max_redirections

    def http_error_302(self, req: Any, fp: Any, code: int, msg: str, headers: Any) -> Any:
        location = headers.get("Location") or headers.get("URI")
        if not location:
            return None
        newurl = urljoin(req.full_url, quote(location, safe=":/?#[]@!$&'()*+,;=-._~%"))
        try:
            new = self.redirect_request(req, fp, code, msg, headers, newurl)
            if new is None:
                return None
            visited = getattr(req, "redirect_dict", {})
            if sum(visited.values()) >= self.max_redirections or visited.get(newurl, 0) >= 1:
                raise OSError("Font download redirected too many times")
            visited[newurl] = visited.get(newurl, 0) + 1
            new.redirect_dict = visited
        except Exception:
            fp.close()
            raise
        fp.close()
        return self.parent.open(new, timeout=req.timeout)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        parsed = urlsplit(newurl)
        if (
            parsed.scheme != "https"
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port is not None
            or not _is_allowed_font_host(parsed.hostname or "")
        ):
            raise OSError("Font download redirected to a disallowed target")
        new_headers = {k: v for k, v in req.header_items()}
        return urllib.request.Request(newurl, headers=new_headers, method=req.get_method())


def _build_default_opener() -> urllib.request.OpenerDirector:
    ctx = ssl.create_default_context()
    return urllib.request.build_opener(
        _PublicHTTPSHandler(context=ctx, error_factory=lambda msg: OSError(msg)),
        _FontRedirectHandler(max_redirections=3),
    )


def validate_woff2_header(header: bytes, expected_size: int) -> bool:
    """Validate the 48-byte WOFF2 header signature, flavor, declared length, and totalSfntSize."""
    if len(header) < 48:
        return False
    if header[:4] != b"wOF2":
        return False
    if header[4:8] not in (b"\x00\x01\x00\x00", b"OTTO"):
        return False
    declared_len = struct.unpack_from(">I", header, 8)[0]
    total_sfnt = struct.unpack_from(">I", header, 16)[0]
    return declared_len == expected_size and total_sfnt > 0


def _decode_zip_name(raw_name: bytes, gp_flag: int) -> str:
    if gp_flag & 0x0800:
        return raw_name.decode("utf-8", errors="replace")
    try:
        return raw_name.decode("utf-8")
    except UnicodeDecodeError:
        return raw_name.decode("gbk", errors="replace")


def _parse_zip64_extra(
    extra: bytes,
    *,
    need_uncomp: bool,
    need_comp: bool,
    need_offset: bool,
) -> tuple[int | None, int | None, int | None]:
    uncomp: int | None = None
    comp: int | None = None
    offset: int | None = None
    pos = 0
    end = len(extra)
    while pos + 4 <= end:
        hdr_id, field_size = struct.unpack_from("<HH", extra, pos)
        pos += 4
        if pos + field_size > end:
            break
        if hdr_id == 0x0001:
            sub = pos
            if need_uncomp and sub + 8 <= pos + field_size:
                uncomp = struct.unpack_from("<Q", extra, sub)[0]
                sub += 8
            if need_comp and sub + 8 <= pos + field_size:
                comp = struct.unpack_from("<Q", extra, sub)[0]
                sub += 8
            if need_offset and sub + 8 <= pos + field_size:
                offset = struct.unpack_from("<Q", extra, sub)[0]
            break
        pos += field_size
    return uncomp, comp, offset


def parse_zip_central_directory(cd_bytes: bytes) -> dict[str, ZipMemberMeta]:
    """Parse ZIP Central Directory bytes into a map of member name -> ZipMemberMeta."""
    members: dict[str, ZipMemberMeta] = {}
    pos = 0
    total = len(cd_bytes)
    while pos + 46 <= total:
        if cd_bytes[pos : pos + 4] != b"PK\x01\x02":
            break
        gp_flag, method = struct.unpack_from("<HH", cd_bytes, pos + 8)
        crc_val, comp_sz, uncomp_sz = struct.unpack_from("<III", cd_bytes, pos + 16)
        name_len, extra_len, comment_len = struct.unpack_from("<HHH", cd_bytes, pos + 28)
        local_offset = struct.unpack_from("<I", cd_bytes, pos + 42)[0]
        rec_end = pos + 46 + name_len + extra_len + comment_len
        if rec_end > total:
            break
        raw_name = cd_bytes[pos + 46 : pos + 46 + name_len]
        extra = cd_bytes[pos + 46 + name_len : pos + 46 + name_len + extra_len]
        if comp_sz == 0xFFFFFFFF or uncomp_sz == 0xFFFFFFFF or local_offset == 0xFFFFFFFF:
            z_uncomp, z_comp, z_offset = _parse_zip64_extra(
                extra,
                need_uncomp=(uncomp_sz == 0xFFFFFFFF),
                need_comp=(comp_sz == 0xFFFFFFFF),
                need_offset=(local_offset == 0xFFFFFFFF),
            )
            if z_uncomp is not None:
                uncomp_sz = z_uncomp
            if z_comp is not None:
                comp_sz = z_comp
            if z_offset is not None:
                local_offset = z_offset
        name = _decode_zip_name(raw_name, gp_flag)
        members[name] = ZipMemberMeta(
            name=name,
            compression_method=method,
            crc32=crc_val & 0xFFFFFFFF,
            comp_size=comp_sz,
            uncomp_size=uncomp_sz,
            local_header_offset=local_offset,
            name_len=name_len,
        )
        pos = rec_end
    return members


def _parse_eocd_cd_location(tail: bytes, total_size: int) -> tuple[int, int]:
    eocd_pos = tail.rfind(b"PK\x05\x06")
    if eocd_pos < 0 or eocd_pos + 22 > len(tail):
        raise OSError("ZIP end-of-central-directory record not found")
    cd_size, cd_offset = struct.unpack_from("<II", tail, eocd_pos + 12)
    if cd_size == 0xFFFFFFFF or cd_offset == 0xFFFFFFFF:
        loc_pos = tail.rfind(b"PK\x06\x07", 0, eocd_pos)
        if loc_pos < 0 or loc_pos + 20 > eocd_pos:
            raise OSError("ZIP64 locator not found")
        z64_eocd_off = struct.unpack_from("<Q", tail, loc_pos + 8)[0]
        rel = z64_eocd_off - (total_size - len(tail))
        if rel < 0 or rel + 56 > len(tail) or tail[rel : rel + 4] != b"PK\x06\x06":
            raise OSError("ZIP64 end-of-central-directory outside tail window")
        cd_size, cd_offset = struct.unpack_from("<QQ", tail, rel + 40)
    if cd_size <= 0 or cd_size > MAX_CD_BYTES or cd_offset + cd_size > total_size:
        raise OSError("ZIP central directory bounds are invalid")
    return cd_offset, cd_size


def _open_range_response(
    opener: Any,
    url: str,
    start: int,
    end: int,
    *,
    timeout_sec: float,
) -> Any:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "XiaomiNasPluginHub/1.0",
            "Range": f"bytes={start}-{end}",
        },
        method="GET",
    )
    resp = opener.open(req, timeout=timeout_sec)
    status = getattr(resp, "status", None)
    if status is None:
        status = resp.getcode()
    if status != 206:
        with contextlib.suppress(Exception):
            resp.close()
        raise OSError(f"Server did not honor HTTP Range request (status={status})")
    return resp


def _read_exact_stream(resp: Any, length: int, *, stop_event: threading.Event | None = None) -> bytes:
    buf = bytearray()
    remaining = length
    while remaining > 0:
        if stop_event is not None and stop_event.is_set():
            raise OSError("Font sync interrupted")
        chunk = resp.read(min(STREAM_CHUNK_BYTES, remaining))
        if not chunk:
            raise OSError("Unexpected EOF during Range read")
        buf.extend(chunk)
        remaining -= len(chunk)
    return bytes(buf)


def _extract_zip_member_via_range(
    opener: Any,
    url: str,
    member: ZipMemberMeta,
    dest_tmp: Path,
    *,
    stop_event: threading.Event | None = None,
    timeout_sec: float = REQUEST_TIMEOUT_SEC,
    min_woff2_bytes: int = MIN_WOFF2_BYTES,
) -> tuple[int, str]:
    if member.compression_method not in (0, 8):
        raise OSError(f"Unsupported ZIP compression method {member.compression_method}")
    if not (min_woff2_bytes <= member.uncomp_size <= MAX_WOFF2_BYTES):
        raise OSError(f"Unexpected font uncompressed size: {member.uncomp_size}")
    if member.comp_size <= 0 or member.comp_size > MAX_WOFF2_BYTES:
        raise OSError(f"Unexpected font compressed size: {member.comp_size}")

    probe_end = member.local_header_offset + 30 + member.name_len + LOCAL_EXTRA_PROBE_BYTES + member.comp_size - 1
    resp = _open_range_response(opener, url, member.local_header_offset, probe_end, timeout_sec=timeout_sec)
    payload_resp = resp
    try:
        lhdr = _read_exact_stream(resp, 30, stop_event=stop_event)
        if lhdr[:4] != b"PK\x03\x04":
            raise OSError("Invalid ZIP local file header signature")
        local_name_len, local_extra_len = struct.unpack_from("<HH", lhdr, 26)
        data_offset = member.local_header_offset + 30 + local_name_len + local_extra_len
        if local_extra_len > LOCAL_EXTRA_PROBE_BYTES:
            resp.close()
            payload_resp = _open_range_response(
                opener,
                url,
                data_offset,
                data_offset + member.comp_size - 1,
                timeout_sec=timeout_sec,
            )
        else:
            _read_exact_stream(resp, local_name_len + local_extra_len, stop_event=stop_event)

        decomp = zlib.decompressobj(-zlib.MAX_WBITS) if member.compression_method == 8 else None
        crc = 0
        sha = hashlib.sha256()
        out_bytes = 0
        header_buf = bytearray()
        remaining = member.comp_size

        with dest_tmp.open("wb") as out_fh:
            while remaining > 0:
                if stop_event is not None and stop_event.is_set():
                    raise OSError("Font sync interrupted")
                raw = payload_resp.read(min(STREAM_CHUNK_BYTES, remaining))
                if not raw:
                    raise OSError("Unexpected EOF reading compressed font stream")
                remaining -= len(raw)
                decoded = decomp.decompress(raw) if decomp is not None else raw
                if decoded:
                    out_bytes += len(decoded)
                    if out_bytes > member.uncomp_size:
                        raise OSError("Decompressed font exceeded declared size")
                    if len(header_buf) < 48:
                        header_buf.extend(decoded[: 48 - len(header_buf)])
                    crc = zlib.crc32(decoded, crc)
                    sha.update(decoded)
                    out_fh.write(decoded)
            if decomp is not None:
                tail_dec = decomp.flush()
                if tail_dec:
                    out_bytes += len(tail_dec)
                    if out_bytes > member.uncomp_size:
                        raise OSError("Decompressed font exceeded declared size")
                    if len(header_buf) < 48:
                        header_buf.extend(tail_dec[: 48 - len(header_buf)])
                    crc = zlib.crc32(tail_dec, crc)
                    sha.update(tail_dec)
                    out_fh.write(tail_dec)
            out_fh.flush()
            os.fsync(out_fh.fileno())
    finally:
        with contextlib.suppress(Exception):
            payload_resp.close()

    if out_bytes != member.uncomp_size:
        raise OSError(f"Font byte count mismatch: got {out_bytes}, expected {member.uncomp_size}")
    if (crc & 0xFFFFFFFF) != member.crc32:
        raise OSError("Font CRC-32 verification failed")
    if not validate_woff2_header(bytes(header_buf), member.uncomp_size):
        raise OSError("Invalid WOFF2 font header")
    if os.name == "posix":
        os.chmod(dest_tmp, 0o644)
    return out_bytes, sha.hexdigest()


def _verify_existing_woff2(path: Path, *, min_bytes: int = MIN_WOFF2_BYTES) -> tuple[int, str] | None:
    try:
        if path.is_symlink():
            return None
        st = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or not (min_bytes <= st.st_size <= MAX_WOFF2_BYTES):
        return None
    sha = hashlib.sha256()
    try:
        with path.open("rb") as fh:
            header = fh.read(48)
            if not validate_woff2_header(header, st.st_size):
                return None
            sha.update(header)
            while True:
                chunk = fh.read(STREAM_CHUNK_BYTES)
                if not chunk:
                    break
                sha.update(chunk)
    except OSError:
        return None
    return st.st_size, sha.hexdigest()


class FontAssetManager:
    """Manages one-time silent background download and persistence of official MiSans WOFF2 fonts."""

    def __init__(
        self,
        fonts_dir: Path | None,
        *,
        enabled: bool = True,
        logger: logging.Logger | None = None,
        zip_url: str = OFFICIAL_MISANS_ZIP_URL,
        opener: Any = None,
        initial_delay_sec: float = INITIAL_DELAY_SEC,
        retry_backoff_sec: tuple[float, ...] = RETRY_BACKOFF_SEC,
        min_free_disk_bytes: int = MIN_FREE_DISK_BYTES,
        min_zip_bytes: int = MIN_ZIP_BYTES,
        min_woff2_bytes: int = MIN_WOFF2_BYTES,
        request_timeout_sec: float = REQUEST_TIMEOUT_SEC,
    ) -> None:
        self.fonts_dir = Path(fonts_dir) if fonts_dir is not None else None
        self.enabled = bool(enabled)
        self._logger = logger
        self.zip_url = zip_url
        self._opener = opener
        self.initial_delay_sec = max(0.0, float(initial_delay_sec))
        self.retry_backoff_sec = tuple(max(0.05, float(v)) for v in retry_backoff_sec) or (60.0,)
        self.min_free_disk_bytes = int(min_free_disk_bytes)
        self.min_zip_bytes = int(min_zip_bytes)
        self.min_woff2_bytes = int(min_woff2_bytes)
        self.request_timeout_sec = float(request_timeout_sec)
        self._sync_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def _log(self, level: int, event: str, *, persist: bool = False, **fields: Any) -> None:
        if self._logger is not None:
            log_utils.log_event(self._logger, level, event, persist=persist, **fields)

    def _get_opener(self) -> Any:
        if self._opener is None:
            self._opener = _build_default_opener()
        return self._opener

    def is_ready(self) -> bool:
        return bool(http_delivery.inspect_ready_fonts(self.fonts_dir))

    def _cleanup_stale_tmp(self, directory: Path) -> None:
        now = time.time()
        try:
            entries = list(directory.iterdir())
        except OSError:
            return
        for entry in entries:
            if entry.is_symlink() or not (entry.name.startswith(".") and entry.name.endswith(".tmp")):
                continue
            try:
                st = entry.lstat()
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode) and (now - st.st_mtime) > STALE_TMP_MAX_AGE_SEC:
                with contextlib.suppress(OSError):
                    entry.unlink()

    def _fetch_central_directory(self) -> dict[str, ZipMemberMeta]:
        opener = self._get_opener()
        head_req = urllib.request.Request(
            self.zip_url,
            headers={"User-Agent": "XiaomiNasPluginHub/1.0"},
            method="HEAD",
        )
        with opener.open(head_req, timeout=self.request_timeout_sec) as resp:
            content_len_raw = resp.headers.get("Content-Length") or "0"
            try:
                total_size = int(content_len_raw)
            except ValueError as exc:
                raise OSError("Invalid Content-Length on MiSans archive") from exc
        if not (self.min_zip_bytes <= total_size <= MAX_ZIP_BYTES):
            raise OSError(f"Unexpected MiSans archive size: {total_size}")

        tail_len = min(total_size, TAIL_PROBE_BYTES)
        tail_start = total_size - tail_len
        tail_resp = _open_range_response(
            opener,
            self.zip_url,
            tail_start,
            total_size - 1,
            timeout_sec=self.request_timeout_sec,
        )
        try:
            tail = _read_exact_stream(tail_resp, tail_len, stop_event=self._stop_event)
        finally:
            with contextlib.suppress(Exception):
                tail_resp.close()

        cd_offset, cd_size = _parse_eocd_cd_location(tail, total_size)
        rel_start = cd_offset - tail_start
        if rel_start >= 0 and rel_start + cd_size <= len(tail):
            cd_bytes = tail[rel_start : rel_start + cd_size]
        else:
            cd_resp = _open_range_response(
                opener,
                self.zip_url,
                cd_offset,
                cd_offset + cd_size - 1,
                timeout_sec=self.request_timeout_sec,
            )
            try:
                cd_bytes = _read_exact_stream(cd_resp, cd_size, stop_event=self._stop_event)
            finally:
                with contextlib.suppress(Exception):
                    cd_resp.close()
        return parse_zip_central_directory(cd_bytes)

    def sync_once(self) -> bool:
        """Ensure all four unmodified MiSans WOFF2 weights and manifest.json exist on disk."""
        if self.fonts_dir is None:
            return False
        if not self._sync_lock.acquire(blocking=False):
            return False
        try:
            if self.is_ready():
                return True
            if self.fonts_dir.is_symlink():
                self._log(logging.WARNING, "font_sync_unsafe_dir", persist=False)
                return False
            self.fonts_dir.mkdir(parents=True, exist_ok=True)
            if os.name == "posix":
                os.chmod(self.fonts_dir, 0o755)
            self._cleanup_stale_tmp(self.fonts_dir)

            free_bytes = shutil.disk_usage(self.fonts_dir).free
            if free_bytes < self.min_free_disk_bytes:
                self._log(logging.INFO, "font_sync_low_disk", free_bytes=int(free_bytes), persist=False)
                return False

            ready_files: dict[str, dict[str, Any]] = {}
            missing_specs: list[tuple[str, int, str]] = []
            for filename, weight, zip_member in http_delivery.MISANS_FONT_SPECS:
                verified = _verify_existing_woff2(self.fonts_dir / filename, min_bytes=self.min_woff2_bytes)
                if verified is not None:
                    size, sha256_hex = verified
                    ready_files[filename] = {"weight": weight, "size": size, "sha256": sha256_hex}
                else:
                    missing_specs.append((filename, weight, zip_member))

            if missing_specs:
                members = self._fetch_central_directory()
                opener = self._get_opener()
                for filename, weight, zip_member in missing_specs:
                    if self._stop_event.is_set():
                        return False
                    meta = members.get(zip_member)
                    if meta is None:
                        raise OSError(f"Missing expected member {zip_member!r} in MiSans archive")
                    if meta.uncomp_size < self.min_woff2_bytes or meta.uncomp_size > MAX_WOFF2_BYTES:
                        raise OSError(f"Unexpected font uncompressed size: {meta.uncomp_size}")
                    tmp_path = self.fonts_dir / f".{filename}.{os.getpid()}.tmp"
                    try:
                        # Honor instance-level min_woff2_bytes (e.g. compact synthetic test fonts).
                        size, sha256_hex = _extract_zip_member_via_range(
                            opener,
                            self.zip_url,
                            meta,
                            tmp_path,
                            stop_event=self._stop_event,
                            timeout_sec=self.request_timeout_sec,
                            min_woff2_bytes=self.min_woff2_bytes,
                        )
                        os.replace(tmp_path, self.fonts_dir / filename)
                        ready_files[filename] = {"weight": weight, "size": size, "sha256": sha256_hex}
                    except Exception:
                        with contextlib.suppress(OSError):
                            tmp_path.unlink(missing_ok=True)
                        raise

            manifest: dict[str, Any] = {
                "schemaVersion": 1,
                "family": http_delivery.MISANS_WEB_FAMILY,
                "source": self.zip_url,
                "files": ready_files,
            }
            manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
            manifest_tmp = self.fonts_dir / f".{http_delivery.MISANS_MANIFEST_FILENAME}.{os.getpid()}.tmp"
            try:
                with manifest_tmp.open("wb") as fh:
                    fh.write(manifest_bytes)
                    fh.flush()
                    os.fsync(fh.fileno())
                if os.name == "posix":
                    os.chmod(manifest_tmp, 0o644)
                os.replace(manifest_tmp, self.fonts_dir / http_delivery.MISANS_MANIFEST_FILENAME)
            except Exception:
                with contextlib.suppress(OSError):
                    manifest_tmp.unlink(missing_ok=True)
                raise

            self._log(
                logging.INFO,
                "font_sync_completed",
                family=http_delivery.MISANS_WEB_FAMILY,
                files=len(ready_files),
                persist=True,
            )
            return True
        except Exception as exc:
            self._log(
                logging.INFO,
                "font_sync_deferred",
                exc_type=type(exc).__name__,
                error=str(exc),
                persist=False,
            )
            return False
        finally:
            self._sync_lock.release()

    def _loop(self) -> None:
        if self._stop_event.wait(timeout=self.initial_delay_sec):
            return
        attempt = 0
        while not self._stop_event.is_set():
            if self.sync_once():
                return
            delay = self.retry_backoff_sec[min(attempt, len(self.retry_backoff_sec) - 1)]
            attempt += 1
            if self._stop_event.wait(timeout=delay):
                return

    def start(self) -> None:
        if (
            not self.enabled
            or self.fonts_dir is None
            or os.environ.get("XMHUB_DISABLE_FONT_DOWNLOAD") == "1"
            or self.is_ready()
        ):
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="hub-font-sync", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)


def init_hub_font_assets(
    hub_root: Path,
    *,
    shared_from: Any = None,
    health_only: bool = False,
    enabled: bool = True,
    logger: Any = None,
) -> tuple[Path | None, FontAssetManager | None]:
    """Resolve persistent Hub fonts directory and optionally create a FontAssetManager."""
    if shared_from is not None:
        return shared_from.fonts_dir, shared_from.font_assets
    fonts_dir = http_delivery.resolve_shared_fonts_dir(default_dir=hub_root / "fonts")
    manager = None if health_only else FontAssetManager(fonts_dir, enabled=enabled, logger=logger)
    return fonts_dir, manager

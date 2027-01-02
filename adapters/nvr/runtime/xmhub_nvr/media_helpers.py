"""Shared leaf media helpers: file opening, time/range parsing, inspection, streaming, and atomic publication."""

from __future__ import annotations

import ctypes
from datetime import datetime, timedelta, timezone
import errno
import os
import re
import stat
from urllib.parse import quote

from hub.security import SecurityBoundaryError
from .mp4 import inspect_mp4, media_identity

ID = r"[A-Za-z0-9_-]{1,96}"
HLS_ASSET = r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,170}\.(?:m3u8|m4s|mp4|ts)"
VOD_NATIVE = r"(?:init\.mp4|f\d+-\d+\.m4s)"
VOD_CACHE = r"(aac|none)-(init\.mp4|seg\d+\.m4s)"
CHUNK = 64 * 1024
MAX_MANIFEST = 2 * 1024 * 1024
UTC = timezone.utc
_RECORD = ("SELECT id,camera_id,file_path,format,"
           "CAST(started_at AS TEXT) AS started_at,"
           "CAST(ended_at AS TEXT) AS ended_at,duration,file_size FROM recordings")
INDEX_PAGE_SIZE = 100
MAX_INDEX_PAGE_SIZE = 200
MAX_TIMELINE_HOURS = 48
MAX_COVERAGE_INTERVALS = 4096
MAX_LEGACY_CLIP_SECONDS = 610


def _open_directory(path):
    """Anchor each component before opening the next on the production NAS."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor, flags)
    try:
        for part in path.parts[1:]:
            if part == "..":
                raise OSError("invalid recording path")
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def open_regular(path):
    if os.name == "posix":
        parent = _open_directory(path.parent)
        try:
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        finally:
            os.close(parent)
    else:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError("expected a regular media file")
    return os.fdopen(fd, "rb")



def _denied():
    return SecurityBoundaryError("NVR_MEDIA_FORBIDDEN", "此媒体资源不可访问", 403)


def _param(query, name, default=None, allowed=None):
    value = query.get(name, default)
    if isinstance(value, list) and len(value) == 1:
        value = value[0]
    if not isinstance(value, str) or (allowed and value not in allowed):
        raise SecurityBoundaryError("NVR_INVALID_QUERY", f"参数 {name} 无效", 400)
    return value


def _date_range(q, tz=None):
    try:
        if "date" in q:
            value = _param(q, "date")
            if not re.fullmatch(r"\d{4}-\d\d-\d\d", value):
                raise ValueError()
            # The NAS local calendar is used for date/month UI selection.
            day = datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=tz)
            return day.astimezone(UTC), (day + timedelta(days=1)).astimezone(UTC)
        values = []
        for key in ("from", "to"):
            raw = _param(q, key)
            if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)", raw):
                raise ValueError()
            values.append(datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(UTC))
        if values[1] <= values[0]:
            raise ValueError()
        return tuple(values)
    except (ValueError, OverflowError):
        raise SecurityBoundaryError("NVR_INVALID_RANGE", "请选择有效的日期或 RFC3339 起止时间", 400) from None


def _utc(value):
    return datetime.fromisoformat(value).replace(tzinfo=UTC)


def _iso(value):
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


# A recording nominally set to 600 seconds may close at a late keyframe.
# Keep the normal legacy range cap, allow a bounded overrun only for one clip.
MAX_LEGACY_CLIP_SECONDS = 610


def _db_time(value):
    return value.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f").rstrip("0").rstrip(".")


def _db_time_upper(value):
    # MiBee omits trailing zeros or stores up to nine fractional digits.
    # The padded spelling sorts after every equivalent spelling in the index.
    return value.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f") + "000"


def inspect_original(path, expected):
    """Check the opened recording, then verify its name still points to it."""
    try:
        with open_regular(path) as stream:
            audio = inspect_mp4(stream, expected)
            if media_identity(path.stat()) != media_identity(expected):
                raise SecurityBoundaryError("NVR_RECORDING_CHANGED", "录像文件已变更，请刷新后重试", 409)
            return audio
    except OSError:
        raise _denied() from None


def _playlist_lines(text, change_uri):
    lines = []
    for line in text.splitlines():
        if line.startswith("#"):
            line = re.sub(r'URI="([^"]+)"', lambda m: f'URI="{change_uri(m[1])}"', line)
        elif line:
            line = change_uri(line)
        lines.append(line)
    if not lines or lines[0] != "#EXTM3U":
        raise SecurityBoundaryError("NVR_PLAYLIST_UNAVAILABLE", "媒体引擎返回了无效清单", 502)
    return lines


def _manifest_response(handler, lines):
    data = ("\n".join(lines) + "\n").encode("utf-8")
    if len(data) > MAX_MANIFEST:
        raise SecurityBoundaryError("NVR_PLAYLIST_LIMIT", "播放清单超出容量，请选择更短的时间范围", 400)
    handler.send_response(200)
    handler.send_header("Content-Type", "application/vnd.apple.mpegurl")
    handler.send_header("Content-Length", str(len(data)))
    handler.send_header("Cache-Control", "private, no-store")
    handler.end_headers()
    if handler.command != "HEAD":
        handler.wfile.write(data)


def _stream_file(handler, path, mime, download=False, *, expected=None):
    try:
        stream = open_regular(path)
    except OSError:
        raise _denied() from None
    with stream as f:
        if expected is not None:
            inspect_mp4(f, expected)
        size = f.seek(0, 2)
        start, end = 0, size - 1
        value = handler.headers.get("Range")
        if value is not None:
            match = re.fullmatch(r"bytes=(\d{0,19})-(\d{0,19})", value.strip())
            if match and match[1]:
                start = int(match[1])
                if match[2]:
                    end = min(end, int(match[2]))
            elif match and match[2] and int(match[2]) > 0:
                start = max(0, size - int(match[2]))
            else:
                start = size
            if start > end:
                handler.send_response(416)
                handler.send_header("Content-Range", f"bytes */{size}")
                handler.send_header("Accept-Ranges", "bytes")
                handler.send_header("Content-Length", "0")
                handler.end_headers()
                return
        length = end + 1 - start
        handler.send_response(206 if value is not None else 200)
        handler.send_header("Content-Type", mime)
        handler.send_header("Accept-Ranges", "bytes")
        handler.send_header("Content-Length", str(length))
        handler.send_header("Cache-Control", "private, no-store")
        disposition = "attachment" if download else "inline"
        handler.send_header("Content-Disposition", f"{disposition}; filename*=UTF-8''{quote(path.name, safe='')}")
        if value is not None:
            handler.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        handler.end_headers()
        if handler.command == "HEAD":
            return
        f.seek(start)
        while length:
            chunk = f.read(min(CHUNK, length))
            if not chunk:
                handler.close_connection = True
                break
            handler.wfile.write(chunk)
            length -= len(chunk)



def _friendly(value):
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', str(value)).strip(' .')[:80] or '摄像头'


def _publish(directory_fd, source, target):
    """Publish in the same anchored directory without overwriting any user file."""
    if os.name == 'posix':
        libc = ctypes.CDLL(None, use_errno=True)
        rename = getattr(libc, 'renameat2', None)
        if rename is not None:
            result = rename(directory_fd, os.fsencode(source), directory_fd, os.fsencode(target), 1)
            if result == 0:
                return
            error = ctypes.get_errno()
            if error not in (errno.ENOSYS, errno.EINVAL, errno.ENOTSUP):
                raise OSError(error, os.strerror(error))
        # A hard-link publication also has no-replace semantics. If this pool
        # supports neither operation, fail explicitly instead of copying or
        # silently overwriting an existing archive.
        os.link(source, target, src_dir_fd=directory_fd, dst_dir_fd=directory_fd, follow_symlinks=False)
        os.unlink(source, dir_fd=directory_fd)
    else:
        raise SecurityBoundaryError('NVR_EXPORT_UNAVAILABLE', '此运行环境不支持安全发布导出文件', 503)

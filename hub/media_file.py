"""Byte delivery for an already authorized, open regular file."""

import errno
import os
import re
import socket
import ssl

CHUNK = 64 * 1024
SENDFILE_CHUNK = 256 * 1024
_SENDFILE_FALLBACK_ERRNOS = (errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP, errno.EBADF)


def _sendfile_stream(handler, f, start, length, allowed):
    conn = getattr(handler, "connection", None)
    if (
        not hasattr(os, "sendfile")
        or not isinstance(conn, socket.socket)
        or isinstance(conn, ssl.SSLSocket)
    ):
        return False
    try:
        out_fd = conn.fileno()
        in_fd = f.fileno()
    except (OSError, ValueError):
        return False
    if hasattr(handler.wfile, "flush"):
        handler.wfile.flush()
    offset = start
    remaining = length
    while remaining:
        if allowed is not None and not allowed():
            handler.close_connection = True
            return True
        want = min(SENDFILE_CHUNK, remaining)
        try:
            sent = os.sendfile(out_fd, in_fd, offset, want)
        except InterruptedError:
            continue
        except OSError as exc:
            if offset == start and exc.errno in _SENDFILE_FALLBACK_ERRNOS:
                return False
            raise
        if sent == 0:
            handler.close_connection = True
            return True
        offset += sent
        remaining -= sent
    return True


def send_file_range(handler, f, mime, disposition, value, *, allowed=None):
    """Callers select Range/HEAD policy and own the descriptor and authorization."""
    size = f.seek(0, 2)
    start, end = 0, size - 1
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
            handler.send_header("Cache-Control", "private, no-store")
            handler.send_header("X-Content-Type-Options", "nosniff")
            handler.end_headers()
            return
    length = end + 1 - start
    handler.send_response(206 if value is not None else 200)
    handler.send_header("Content-Type", mime)
    handler.send_header("Accept-Ranges", "bytes")
    handler.send_header("Content-Length", str(length))
    handler.send_header("Cache-Control", "private, no-store")
    handler.send_header("Content-Disposition", disposition)
    handler.send_header("X-Content-Type-Options", "nosniff")
    if value is not None:
        handler.send_header("Content-Range", f"bytes {start}-{end}/{size}")
    handler.end_headers()
    if handler.command == "HEAD":
        return
    if _sendfile_stream(handler, f, start, length, allowed):
        return
    f.seek(start)
    while length:
        if allowed is not None and not allowed():
            handler.close_connection = True
            break
        chunk = f.read(min(CHUNK, length))
        if not chunk:
            handler.close_connection = True
            break
        handler.wfile.write(chunk)
        length -= len(chunk)

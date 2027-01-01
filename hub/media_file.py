"""Byte delivery for an already authorized, open regular file."""

import errno
import os
import re
import selectors
import socket
import ssl
import time

CHUNK = 64 * 1024
SENDFILE_CHUNK = 256 * 1024
_SENDFILE_FALLBACK_ERRNOS = (errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP, errno.EBADF)


def _wait_writable(conn, allowed):
    # settimeout() makes the underlying fd nonblocking. Unlike socket.sendall,
    # os.sendfile does not wait for buffer space on our behalf.
    timeout = conn.gettimeout()
    deadline = None if timeout is None else time.monotonic() + timeout
    with getattr(selectors, "PollSelector", selectors.SelectSelector)() as poller:
        poller.register(conn, selectors.EVENT_WRITE)
        while True:
            wait = None if deadline is None else deadline - time.monotonic()
            if wait is not None and wait <= 0:
                raise TimeoutError("media send timed out")
            if allowed is not None:
                wait = 2.0 if wait is None else min(2.0, wait)
            if poller.select(wait):
                return True
            if allowed is not None and not allowed():
                return False


def _sendfile_stream(handler, f, start, length, allowed):
    """Return the first unsent offset for buffered fallback, or None when done."""
    conn = getattr(handler, "connection", None)
    if (
        not hasattr(os, "sendfile")
        or not isinstance(conn, socket.socket)
        or isinstance(conn, ssl.SSLSocket)
    ):
        return start
    try:
        out_fd = conn.fileno()
        in_fd = f.fileno()
    except (AttributeError, OSError, ValueError):
        return start
    if hasattr(handler.wfile, "flush"):
        handler.wfile.flush()
    offset = start
    remaining = length
    while remaining:
        if allowed is not None and not allowed():
            handler.close_connection = True
            return None
        want = min(SENDFILE_CHUNK, remaining)
        try:
            sent = os.sendfile(out_fd, in_fd, offset, want)
        except InterruptedError:
            continue
        except BlockingIOError:
            if not _wait_writable(conn, allowed):
                handler.close_connection = True
                return None
            continue
        except OSError as exc:
            if exc.errno in _SENDFILE_FALLBACK_ERRNOS:
                return offset
            raise
        if sent == 0:
            handler.close_connection = True
            return None
        offset += sent
        remaining -= sent
    return None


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
    offset = _sendfile_stream(handler, f, start, length, allowed)
    if offset is None:
        return
    f.seek(offset)
    length = end + 1 - offset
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

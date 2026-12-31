"""Byte delivery for an already authorized, open regular file."""

import re

CHUNK = 64 * 1024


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

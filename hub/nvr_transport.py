"""Streaming transport shared by the NVR socket gateway and Hub LAN listener."""

from __future__ import annotations

import base64
import binascii
import hashlib
import http.client
from pathlib import Path
import secrets
import select
import socket
import ssl
import threading
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlsplit

from .security import atomic_write_private_json, read_private_json


CHUNK = 64 * 1024
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_RESPONSE_HEADERS = {
    "content-type", "content-length", "content-range", "accept-ranges", "content-disposition", "x-stream-quality",
}


class FlvStreamNormalizer:
    """Normalize upstream FLV byte streams in-place without changing byte offsets.

    MiBeeNvr hardcodes TypeFlags=0x05 (audio+video) in the FLV header even when
    no FLV audio tags follow (causing mpegts.js FLVDemuxer to deadlock waiting
    for audio metadata), and encodes an ingest wallclock delta inside the
    tag StreamID bytes (triggering continuous StreamID != 0 warnings).
    """

    _STATE_FILE_HEADER = 0
    _STATE_SKIP_BYTES = 1
    _STATE_TAG_HEADER = 2
    _STATE_PASSTHROUGH = 3

    def __init__(self, *, clear_audio_flag: bool = True) -> None:
        self._clear_audio_flag = clear_audio_flag
        self._state = self._STATE_FILE_HEADER
        self._buf = bytearray()
        self._skip = 0

    def feed(self, chunk: bytes) -> bytes:
        if not chunk:
            return b""
        if self._state == self._STATE_PASSTHROUGH:
            return chunk
        length = len(chunk)
        if self._state == self._STATE_SKIP_BYTES and self._skip >= length:
            self._skip -= length
            if self._skip == 0:
                self._state = self._STATE_TAG_HEADER
            return chunk

        pos = 0
        out: list[bytes] = []
        while pos < length:
            if self._state == self._STATE_FILE_HEADER:
                need = 9 - len(self._buf)
                take = min(need, length - pos)
                self._buf.extend(chunk[pos:pos + take])
                pos += take
                if len(self._buf) < 9:
                    break
                data_offset = int.from_bytes(self._buf[5:9], "big")
                if self._buf[:4] != b"FLV\x01" or not (9 <= data_offset <= 65536):
                    self._state = self._STATE_PASSTHROUGH
                    out.append(bytes(self._buf))
                    self._buf.clear()
                    if pos < length:
                        out.append(chunk[pos:])
                    break
                if self._clear_audio_flag and (self._buf[4] & 0x01):
                    self._buf[4] &= ~0x04
                out.append(bytes(self._buf))
                self._buf.clear()
                self._skip = (data_offset - 9) + 4
                self._state = self._STATE_SKIP_BYTES
            elif self._state == self._STATE_SKIP_BYTES:
                take = min(self._skip, length - pos)
                if take:
                    out.append(chunk if pos == 0 and take == length else chunk[pos:pos + take])
                    pos += take
                    self._skip -= take
                if self._skip == 0:
                    self._state = self._STATE_TAG_HEADER
            elif self._state == self._STATE_TAG_HEADER:
                if not self._buf and pos + 11 <= length:
                    hdr = chunk[pos:pos + 11]
                    pos += 11
                else:
                    need = 11 - len(self._buf)
                    take = min(need, length - pos)
                    self._buf.extend(chunk[pos:pos + take])
                    pos += take
                    if len(self._buf) < 11:
                        break
                    hdr = bytes(self._buf)
                    self._buf.clear()
                if hdr[0] not in (8, 9, 18):
                    self._state = self._STATE_PASSTHROUGH
                    out.append(hdr)
                    if pos < length:
                        out.append(chunk[pos:])
                    break
                data_size = (hdr[1] << 16) | (hdr[2] << 8) | hdr[3]
                if hdr[8] or hdr[9] or hdr[10]:
                    out.append(hdr[:8] + b"\x00\x00\x00")
                else:
                    out.append(hdr)
                self._skip = data_size + 4
                self._state = self._STATE_SKIP_BYTES
            else:
                out.append(chunk[pos:])
                break

        if not out:
            return b""
        if len(out) == 1:
            return out[0]
        return b"".join(out)

    def flush(self) -> bytes:
        """Emit any buffered header bytes if upstream closes mid-header."""
        if not self._buf:
            return b""
        trailing = bytes(self._buf)
        self._buf.clear()
        return trailing


def native_media_epoch(install_state: Path) -> str:
    return read_private_json(install_state.with_suffix(".media-epoch"), "0", max_bytes=128)


def revoke_native_media(install_state: Path) -> None:
    if install_state.is_file():
        atomic_write_private_json(install_state.with_suffix(".media-epoch"), secrets.token_hex(16))


def _shutdown(sock: socket.socket) -> None:
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def _stream_allowed(handler) -> bool:
    checker = getattr(handler, "_media_stream_allowed", None)
    return checker() if callable(checker) else True


def _tunnel(handler, response, upstream) -> None:
    # Both HTTP parsers can read past the handshake. Drain their buffered
    # readers, including the first frame already received with the 101.
    client = handler.connection
    timeout = client.gettimeout()
    client.setblocking(False)
    try:
        buffered = handler.rfile.read1(CHUNK)
    except (BlockingIOError, ssl.SSLWantReadError):
        buffered = b""
    finally:
        client.settimeout(timeout)
    if buffered:
        upstream.sendall(buffered)

    def client_to_engine():
        try:
            while True:
                # A viewer may receive video for hours without sending a frame.
                # Apply the socket timeout to I/O, not the wait for client input.
                if not isinstance(client, ssl.SSLSocket) or not client.pending():
                    select.select([client], [], [])
                data = handler.rfile.read1(CHUNK)
                if not data:
                    break
                upstream.sendall(data)
        except (ValueError, OSError):
            pass
        finally:
            _shutdown(upstream)

    incoming = threading.Thread(target=client_to_engine, daemon=True, name="nvr-ws-upload")
    incoming.start()
    try:
        while data := response.fp.read1(CHUNK):
            if not _stream_allowed(handler):
                break
            handler.wfile.write(data)
    finally:
        _shutdown(handler.connection)
        incoming.join(timeout=2)


def relay(handler: BaseHTTPRequestHandler, conn: http.client.HTTPConnection, path: str, headers: dict,
          *, upstream_method: str | None = None, body_filter=None) -> None:
    """Forward a GET/HEAD or WebSocket to an already authorized, fixed peer."""
    handler.close_connection = True
    if (
        not isinstance(path, str)
        or not path.startswith("/")
        or path.startswith("//")
        or "\\" in path
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in path)
    ):
        handler.send_error(400, "Invalid media request")
        return
    parsed_target = urlsplit(path)
    if parsed_target.scheme or parsed_target.netloc:
        handler.send_error(400, "Invalid media request")
        return
    headers = dict(headers)
    if handler.headers.get("Range"):
        headers["Range"] = handler.headers["Range"]
    upgrade = handler.headers.get("Upgrade", "").lower()
    expected = None
    if upgrade:
        key = handler.headers.get("Sec-WebSocket-Key", "")
        try:
            valid_key = len(base64.b64decode(key, validate=True)) == 16
        except (ValueError, binascii.Error):
            valid_key = False
        if (handler.command != "GET" or upgrade != "websocket" or not valid_key
                or handler.headers.get("Sec-WebSocket-Version") != "13"
                or "upgrade" not in [p.strip().lower() for p in handler.headers.get("Connection", "").split(",")]):
            handler.send_error(400, "Invalid WebSocket handshake")
            return
        headers.update({"Upgrade": "websocket", "Connection": "Upgrade",
                        "Sec-WebSocket-Key": key, "Sec-WebSocket-Version": "13"})
        expected = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()).decode()
    sent = False
    try:
        conn.request(upstream_method or handler.command, path, headers=headers)
        upstream = conn.sock
        with conn.getresponse() as response:
            if response.status == 101:
                if (not expected or not upstream or response.getheader("Sec-WebSocket-Accept") != expected
                        or response.getheader("Upgrade", "").lower() != "websocket"):
                    handler.send_error(502, "Invalid upstream handshake")
                    return
                handler.protocol_version = "HTTP/1.1"
                handler.send_response(101)
                handler.send_header("Upgrade", "websocket")
                handler.send_header("Connection", "Upgrade")
                handler.send_header("Sec-WebSocket-Accept", expected)
                sent = True
                handler.end_headers()
                _tunnel(handler, response, upstream)
                return
            handler.send_response(response.status)
            for name, value in response.getheaders():
                if name.lower() in _RESPONSE_HEADERS:
                    name_text = str(name)
                    value_text = str(value)
                    if (
                        "\r" in name_text or "\n" in name_text or "\x00" in name_text
                        or "\r" in value_text or "\n" in value_text or "\x00" in value_text
                    ):
                        continue
                    handler.send_header(
                        name_text.replace("\r", "").replace("\n", ""),
                        value_text.replace("\r", "").replace("\n", ""),
                    )
            handler.send_header("Cache-Control", "private, no-store")
            handler.send_header("Connection", "close")
            sent = True
            handler.end_headers()
            if handler.command != "HEAD":
                active_filter = body_filter if response.status == 200 else None
                while data := response.read1(CHUNK):
                    if not _stream_allowed(handler):
                        active_filter = None
                        break
                    if active_filter is not None:
                        data = active_filter.feed(data)
                        if not data:
                            continue
                    handler.wfile.write(data)
                if active_filter is not None:
                    trailing = active_filter.flush()
                    if trailing:
                        handler.wfile.write(trailing)
    except (OSError, http.client.HTTPException):
        if not sent:
            handler.send_error(502, "Media service unavailable")
    finally:
        conn.close()

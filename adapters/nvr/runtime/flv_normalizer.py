"""NVR-specific FLV byte-stream normalizer for MiBeeNvr upstream streams."""

from __future__ import annotations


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


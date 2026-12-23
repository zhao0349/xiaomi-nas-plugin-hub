"""Minimal pure-Python JPEG-only DateTimeOriginal EXIF backfill helper.

When enabled by the owner (default OFF), inserts an APP1 Exif segment carrying
DateTimeOriginal (0x9003) and DateTimeDigitized (0x9004) ONLY into valid JPEG
files that do not already contain DateTimeOriginal. Never modifies videos,
HEIC, PNG, or RAW files.
"""

from __future__ import annotations

import struct
from datetime import datetime, timezone

_SOI = b"\xff\xd8"
_EXIF_HEADER = b"Exif\x00\x00"


def _has_datetime_original_in_tiff(tiff: bytes) -> bool:
    if len(tiff) < 8:
        return False
    endian = tiff[:2]
    if endian == b"MM":
        fmt_u16, fmt_u32 = ">H", ">I"
    elif endian == b"II":
        fmt_u16, fmt_u32 = "<H", "<I"
    else:
        return False
    if struct.unpack(fmt_u16, tiff[2:4])[0] != 0x002A:
        return False
    ifd0_off = struct.unpack(fmt_u32, tiff[4:8])[0]
    if ifd0_off + 2 > len(tiff):
        return False
    n_entries = struct.unpack(fmt_u16, tiff[ifd0_off : ifd0_off + 2])[0]
    exif_ifd_off = None
    for i in range(n_entries):
        pos = ifd0_off + 2 + i * 12
        if pos + 12 > len(tiff):
            break
        tag = struct.unpack(fmt_u16, tiff[pos : pos + 2])[0]
        if tag == 0x8769:  # ExifIFD pointer
            exif_ifd_off = struct.unpack(fmt_u32, tiff[pos + 8 : pos + 12])[0]
            break
        if tag == 0x9003:
            return True
    if exif_ifd_off is None or exif_ifd_off + 2 > len(tiff):
        return False
    n_exif = struct.unpack(fmt_u16, tiff[exif_ifd_off : exif_ifd_off + 2])[0]
    for i in range(n_exif):
        pos = exif_ifd_off + 2 + i * 12
        if pos + 12 > len(tiff):
            break
        tag = struct.unpack(fmt_u16, tiff[pos : pos + 2])[0]
        if tag == 0x9003:
            return True
    return False


def _build_minimal_exif_app1(date_taken_ms: int) -> bytes:
    dt = datetime.fromtimestamp(date_taken_ms / 1000.0, tz=timezone.utc)
    dt_bytes = dt.strftime("%Y:%m:%d %H:%M:%S\x00").encode("ascii")  # 20 bytes
    # Big-endian TIFF layout:
    # 0..7:   header ("MM", 0x002a, IFD0 offset=8)
    # 8..25:  IFD0 (1 entry: ExifIFD pointer 0x8769 -> offset 26, nextIFD=0)
    # 26..55: ExifIFD (2 entries: 0x9003 DateTimeOriginal -> 56, 0x9004 DateTimeDigitized -> 56, nextIFD=0)
    # 56..75: ASCII datetime string (20 bytes)
    tiff_header = b"MM" + struct.pack(">HI", 0x002A, 8)
    ifd0 = struct.pack(">H", 1) + struct.pack(">HHII", 0x8769, 4, 1, 26) + struct.pack(">I", 0)
    exif_ifd = (
        struct.pack(">H", 2)
        + struct.pack(">HHII", 0x9003, 2, len(dt_bytes), 56)
        + struct.pack(">HHII", 0x9004, 2, len(dt_bytes), 56)
        + struct.pack(">I", 0)
    )
    payload = _EXIF_HEADER + tiff_header + ifd0 + exif_ifd + dt_bytes
    return b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload


def ensure_jpeg_datetime_original(data: bytes, date_taken_ms: int | None) -> tuple[bytes, bool]:
    """Insert DateTimeOriginal EXIF into a JPEG when missing. Returns (bytes, modified)."""
    if not date_taken_ms or date_taken_ms <= 0:
        return data, False
    if len(data) < 4 or not data.startswith(_SOI):
        return data, False

    pos = 2
    insert_at = 2
    length = len(data)
    while pos + 4 <= length and data[pos] == 0xFF:
        marker = data[pos + 1]
        if marker == 0xFF:
            pos += 1
            continue
        if marker in (0xDA, 0xD9):  # SOS or EOI
            break
        if 0xD0 <= marker <= 0xD7 or marker == 0x01:
            pos += 2
            continue
        seg_len = struct.unpack(">H", data[pos + 2 : pos + 4])[0]
        if seg_len < 2 or pos + 2 + seg_len > length:
            return data, False
        seg_data = data[pos + 4 : pos + 2 + seg_len]
        if marker == 0xE0 and insert_at == 2:
            insert_at = pos + 2 + seg_len
        elif marker == 0xE1 and seg_data.startswith(_EXIF_HEADER):
            if _has_datetime_original_in_tiff(seg_data[len(_EXIF_HEADER) :]):
                return data, False
            # Avoid corrupting existing complex EXIF segments; only backfill when absent.
            return data, False
        pos += 2 + seg_len

    app1 = _build_minimal_exif_app1(date_taken_ms)
    return data[:insert_at] + app1 + data[insert_at:], True

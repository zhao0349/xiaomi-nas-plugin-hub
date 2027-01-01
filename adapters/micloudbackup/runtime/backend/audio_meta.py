"""Lossless JSON sidecar and MP3-only ID3v2.3 tag backfill for Cloud Recorder.

Strictly zero third-party dependencies (Python 3.12 stdlib only).
  - Sidecar JSON (`<audio_filename>.json`) uses a strict metadata whitelist and
    NEVER emits `encryptInfo` or unknown `extraInfo` fields.
  - Optional ID3v2.3 backfill ONLY runs on valid raw MPEG Layer III (MP3) files
    that do not already start with an `ID3` header; non-MP3 formats (M4A, AAC,
    ADTS, AMR, WAV, etc.) are untouched byte-for-byte.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import struct
from datetime import datetime
from pathlib import Path
from typing import Any
from collections.abc import Callable

_TEMP_STAGING_DIR_NAME = ".xmhub-micloud-tmp"
_COPY_CHUNK_SIZE = 256 * 1024


def _safe_int(raw: Any, default: int = 0) -> int:
    if isinstance(raw, bool) or raw is None:
        return default
    if isinstance(raw, (int, float)):
        if math.isfinite(raw):
            return int(raw)
        return default
    text = str(raw).strip()
    if text and text.lstrip("-").isdigit():
        return int(text)
    return default


def _default_apply_mode(path: Path, owner_ids: tuple[int, int] | None, *, is_dir: bool = False) -> None:
    if os.name != "posix":
        return
    try:
        os.chmod(path, 0o775 if is_dir else 0o664)
        if owner_ids is not None:
            os.chown(path, owner_ids[0], owner_ids[1])
    except OSError:
        pass


def metadata_sidecar_path_for(audio_path: Path) -> Path:
    return audio_path.with_name(f"{audio_path.name}.json")


def build_recorder_sidecar_dict(item: dict[str, Any]) -> dict[str, Any]:
    """Build a strictly whitelisted JSON metadata object for a recording."""
    recorded_at_ms = _safe_int(item.get("recordedAtMs"), 0)
    uploaded_at_ms = _safe_int(item.get("uploadedAtMs"), 0)
    recorded_iso = ""
    if recorded_at_ms > 0:
        try:
            recorded_iso = datetime.fromtimestamp(recorded_at_ms / 1000.0).astimezone().isoformat(timespec="seconds")
        except (OSError, OverflowError, ValueError):
            recorded_iso = ""

    doc: dict[str, Any] = {
        "schema": "xmhub.micloudbackup.recorder.v1",
        "id": str(item.get("id") or ""),
        "category": str(item.get("category") or "recorder"),
        "categoryLabel": str(item.get("categoryLabel") or "普通录音"),
        "typeCode": _safe_int(item.get("typeCode"), 0),
        "title": str(item.get("title") or ""),
        "fileName": str(item.get("fileName") or ""),
        "extension": str(item.get("extension") or ""),
        "durationSec": max(0, _safe_int(item.get("durationSec"), 0)),
        "sizeBytes": max(0, _safe_int(item.get("size"), 0)),
        "sha1": str(item.get("sha1") or "").lower(),
        "recordedAtMs": recorded_at_ms,
    }
    if recorded_iso:
        doc["recordedAt"] = recorded_iso
    if uploaded_at_ms > 0:
        doc["uploadedAtMs"] = uploaded_at_ms

    contact_name = str(item.get("contactName") or "").strip()
    phone_number = str(item.get("phoneNumber") or "").strip()
    app_type = _safe_int(item.get("appType"), 0)
    app_label = str(item.get("appLabel") or "").strip()
    mark = str(item.get("mark") or "").strip()

    if contact_name:
        doc["contactName"] = contact_name
    if phone_number:
        doc["phoneNumber"] = phone_number
    if app_type > 0:
        doc["appType"] = app_type
    if app_label:
        doc["appLabel"] = app_label
    if mark:
        doc["mark"] = mark
    return doc


def _write_bytes_nofollow(path: Path, data: bytes) -> None:
    if hasattr(os, "O_NOFOLLOW") and os.name == "posix":
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW
        fd = os.open(str(path), flags, 0o664)
        with os.fdopen(fd, "wb") as wf:
            wf.write(data)
    else:
        if path.is_symlink():
            raise OSError(f"Refusing to write temp file through symlink: {path.name}")
        path.write_bytes(data)


def render_recorder_sidecar(item: dict[str, Any]) -> bytes:
    return (json.dumps(build_recorder_sidecar_dict(item), ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def write_recorder_sidecar(
    audio_path: Path,
    item: dict[str, Any],
    *,
    staging_dir: Path | None = None,
    owner_ids: tuple[int, int] | None = None,
    apply_mode_fn: Callable[..., None] | None = None,
) -> Path:
    """Atomically write `<audio_path>.json` without modifying `audio_path`."""
    sidecar_path = metadata_sidecar_path_for(audio_path)
    if sidecar_path.is_symlink() or (sidecar_path.exists() and not sidecar_path.is_file()):
        raise OSError(f"Refusing to write recorder sidecar to non-regular or symlink path: {sidecar_path.name}")

    payload = render_recorder_sidecar(item)
    apply_fn = apply_mode_fn or _default_apply_mode

    created_staging = False
    eff_staging = staging_dir if staging_dir is not None else (audio_path.parent / _TEMP_STAGING_DIR_NAME)
    if eff_staging.is_symlink() or (eff_staging.exists() and not eff_staging.is_dir()):
        raise OSError(f"Refusing to use non-directory or symlink staging path: {eff_staging.name}")
    if not eff_staging.exists():
        eff_staging.mkdir(parents=True, exist_ok=True)
        apply_fn(eff_staging, owner_ids, is_dir=True)
        created_staging = True

    tmp_path = eff_staging / f"{audio_path.name}.json.tmp"
    if tmp_path.is_symlink():
        raise OSError(f"Refusing to write recorder sidecar temp file through symlink: {tmp_path.name}")
    recorded_at_ms = _safe_int(item.get("recordedAtMs"), 0)

    try:
        _write_bytes_nofollow(tmp_path, payload)
        if recorded_at_ms > 0:
            ts = recorded_at_ms / 1000.0
            try:
                os.utime(tmp_path, (ts, ts))
            except (OSError, OverflowError, ValueError):
                pass
        apply_fn(tmp_path, owner_ids, is_dir=False)
        try:
            os.replace(tmp_path, sidecar_path)
        except OSError:
            if sidecar_path.is_symlink() or (sidecar_path.exists() and not sidecar_path.is_file()):
                raise OSError(
                    f"Refusing to copy recorder sidecar to non-regular or symlink path: {sidecar_path.name}"
                )
            _write_bytes_nofollow(sidecar_path, payload)
            apply_fn(sidecar_path, owner_ids, is_dir=False)
            if recorded_at_ms > 0:
                ts = recorded_at_ms / 1000.0
                try:
                    os.utime(sidecar_path, (ts, ts))
                except (OSError, OverflowError, ValueError):
                    pass
            try:
                tmp_path.unlink()
            except OSError:
                pass
        return sidecar_path
    finally:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        if created_staging:
            try:
                if eff_staging.is_dir() and not any(eff_staging.iterdir()):
                    eff_staging.rmdir()
            except OSError:
                pass


def is_raw_mp3_without_id3v2(head: bytes) -> bool:
    """Return True only when `head` begins with a raw MPEG Layer III sync frame.

    Explicitly rejects existing ID3v2 headers, AMR, ISOBMFF (M4A/MP4/3GPP),
    RIFF/WAVE, and ADTS AAC (where MPEG layer bits are 0b00).
    """
    if len(head) < 4:
        return False
    if head.startswith(b"ID3") or head.startswith(b"#!AMR") or head[:4] == b"RIFF":
        return False
    if len(head) >= 8 and head[4:8] == b"ftyp":
        return False
    return head[0] == 0xFF and (head[1] & 0xE6) == 0xE2


def _encode_synchsafe_u32(value: int) -> bytes:
    n = max(0, int(value))
    return bytes(
        (
            (n >> 21) & 0x7F,
            (n >> 14) & 0x7F,
            (n >> 7) & 0x7F,
            n & 0x7F,
        )
    )


def _id3v23_frame(frame_id: bytes, body: bytes) -> bytes:
    # ID3v2.3 frame sizes are regular big-endian uint32 (NOT synchsafe).
    return frame_id + struct.pack(">I", len(body)) + b"\x00\x00" + body


def _id3v23_text_utf16(frame_id: bytes, text: str) -> bytes:
    clean = str(text or "").strip()
    if not clean:
        return b""
    encoded = b"\x01" + clean.encode("utf-16")
    return _id3v23_frame(frame_id, encoded)


def _id3v23_text_latin1(frame_id: bytes, text: str) -> bytes:
    clean = str(text or "").strip()
    if not clean:
        return b""
    encoded = b"\x00" + clean.encode("latin-1", errors="ignore")
    return _id3v23_frame(frame_id, encoded)


def _id3v23_comm_utf16(comment: str) -> bytes:
    clean = str(comment or "").strip()
    if not clean:
        return b""
    # Encoding(0x01) + Lang("zho") + Empty description(UTF-16 BOM + NUL) + Comment(UTF-16 BOM)
    body = b"\x01zho\xff\xfe\x00\x00" + clean.encode("utf-16")
    return _id3v23_frame(b"COMM", body)


def build_id3v23_tag(item: dict[str, Any]) -> bytes:
    """Construct an ID3v2.3 header containing whitelisted recording metadata."""
    frames: list[bytes] = []
    title = str(item.get("title") or "").strip()
    if not title:
        fname = str(item.get("fileName") or "").strip()
        title = Path(fname).stem if fname else ""
    cat_label = str(item.get("categoryLabel") or "普通录音").strip()
    contact = str(item.get("contactName") or "").strip()
    phone = str(item.get("phoneNumber") or "").strip()
    app_label = str(item.get("appLabel") or "").strip()
    mark = str(item.get("mark") or "").strip()
    duration_sec = max(0, _safe_int(item.get("durationSec"), 0))
    recorded_at_ms = _safe_int(item.get("recordedAtMs"), 0)

    if title:
        frames.append(_id3v23_text_utf16(b"TIT2", title))
    artist = contact or phone or app_label or cat_label
    if artist:
        frames.append(_id3v23_text_utf16(b"TPE1", artist))
    frames.append(_id3v23_text_utf16(b"TALB", f"小米云录音 - {cat_label}"))

    if recorded_at_ms > 0:
        try:
            dt = datetime.fromtimestamp(recorded_at_ms / 1000.0).astimezone()
            frames.append(_id3v23_text_latin1(b"TYER", f"{dt.year:04d}"))
            frames.append(_id3v23_text_latin1(b"TDAT", f"{dt.day:02d}{dt.month:02d}"))
            frames.append(_id3v23_text_latin1(b"TIME", f"{dt.hour:02d}{dt.minute:02d}"))
        except (OSError, OverflowError, ValueError):
            pass

    comment_parts: list[str] = [f"分类：{cat_label}"]
    if duration_sec > 0:
        comment_parts.append(f"时长：{duration_sec} 秒")
    if app_label:
        comment_parts.append(f"应用：{app_label}")
    if mark:
        comment_parts.append(f"备注：{mark}")
    comment_text = "；".join(comment_parts)
    if comment_text:
        frames.append(_id3v23_comm_utf16(comment_text))

    blob = b"".join(f for f in frames if f)
    if not blob:
        return b""
    return b"ID3\x03\x00\x00" + _encode_synchsafe_u32(len(blob)) + blob


def _file_sha1(path: Path) -> str:
    h = hashlib.sha1()
    with path.open("rb") as rf:
        while True:
            buf = rf.read(_COPY_CHUNK_SIZE)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest().lower()


def backfill_mp3_id3v23_file(
    src_path: Path,
    staging_dir: Path,
    item: dict[str, Any],
) -> tuple[bool, int, str]:
    """Prepend an ID3v2.3 tag onto a raw MP3 file using constant-RAM streaming.

    Returns `(modified, new_size_bytes, new_sha1_hex)`.
    """
    if src_path.is_symlink() or not src_path.is_file():
        return False, 0, ""
    if staging_dir.is_symlink() or not staging_dir.is_dir():
        return False, 0, ""

    with src_path.open("rb") as rf:
        head = rf.read(16)
    if not is_raw_mp3_without_id3v2(head):
        return False, 0, ""

    tag_bytes = build_id3v23_tag(item)
    if not tag_bytes:
        return False, 0, ""

    patched_tmp = staging_dir / f"{src_path.name}.id3.tmp"
    if patched_tmp.is_symlink():
        return False, 0, ""

    total_size = 0
    try:
        if hasattr(os, "O_NOFOLLOW") and os.name == "posix":
            flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW
            fd = os.open(str(patched_tmp), flags, 0o600)
            wf_cm = os.fdopen(fd, "wb")
        else:
            wf_cm = patched_tmp.open("wb")
        with wf_cm as wf, src_path.open("rb") as rf:
            wf.write(tag_bytes)
            total_size += len(tag_bytes)
            while True:
                buf = rf.read(_COPY_CHUNK_SIZE)
                if not buf:
                    break
                wf.write(buf)
                total_size += len(buf)
        os.replace(patched_tmp, src_path)
        return True, total_size, _file_sha1(src_path)
    finally:
        try:
            if patched_tmp.exists():
                patched_tmp.unlink()
        except OSError:
            pass

"""Lossless RDF/XMP sidecar generator for Xiaomi Cloud Backup.

Writes `<media_filename>.xmp` (preserving the original media extension for
compatibility with Immich, DigiKam, and mixed photo/video stems) without ever
modifying the original media bytes.
"""

from __future__ import annotations

import math
import os
import re
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any
from collections.abc import Callable
from xml.sax.saxutils import escape

_XML_ILLEGAL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_RATIONAL_RE = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)\s*$")
_TEMP_STAGING_DIR_NAME = ".xmhub-micloud-tmp"


def _clean_xml_text(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return ""
    return _XML_ILLEGAL_RE.sub("", str(value)).strip()


def _parse_number(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if math.isfinite(val) else None
    text = str(raw).strip()
    if not text:
        return None
    m = _RATIONAL_RE.fullmatch(text)
    if m:
        num = float(m.group(1))
        den = float(m.group(2))
        if den == 0:
            return None
        val = num / den
        return val if math.isfinite(val) else None
    try:
        val = float(text)
        return val if math.isfinite(val) else None
    except ValueError:
        return None


def _parse_positive_int(raw: Any) -> int | None:
    num = _parse_number(raw)
    if num is None or not math.isfinite(num):
        return None
    val = int(round(num))
    return val if val > 0 else None


def _format_xmp_gps(value: Any, ref: Any, *, is_lat: bool) -> str | None:
    """Format decimal or DMS/rational GPS coordinates into XMP `DD,MM.mmmmN/S` form."""
    max_abs = 90.0 if is_lat else 180.0
    deg_width = 2 if is_lat else 3
    pos_ref, neg_ref = ("N", "S") if is_lat else ("E", "W")

    decimal: float | None = None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        decimal = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        parts = [p.strip() for p in text.split(",") if p.strip()]
        if len(parts) == 3:
            d = _parse_number(parts[0])
            m = _parse_number(parts[1])
            s = _parse_number(parts[2])
            if d is None or m is None or s is None:
                return None
            sign = -1.0 if d < 0 else 1.0
            decimal = sign * (abs(d) + abs(m) / 60.0 + abs(s) / 3600.0)
        elif len(parts) == 1:
            decimal = _parse_number(parts[0])
        else:
            return None
    else:
        return None

    if decimal is None or not math.isfinite(decimal) or abs(decimal) > max_abs:
        return None

    ref_text = _clean_xml_text(ref).upper()
    if ref_text.startswith(neg_ref):
        hemi = neg_ref
        abs_val = abs(decimal)
    elif ref_text.startswith(pos_ref):
        hemi = pos_ref
        abs_val = abs(decimal)
    else:
        hemi = neg_ref if decimal < 0 else pos_ref
        abs_val = abs(decimal)

    degrees = int(abs_val)
    minutes = (abs_val - degrees) * 60.0
    if minutes >= 59.99995:
        degrees += 1
        minutes = 0.0
    if degrees > max_abs or (degrees == max_abs and minutes > 0):
        return None
    return f"{degrees:0{deg_width}d},{minutes:07.4f}{hemi}"


def xmp_sidecar_path_for(media_path: Path) -> Path:
    """Return `<media_filename>.xmp` keeping the original extension intact."""
    return media_path.with_name(f"{media_path.name}.xmp")


def render_xmp_sidecar(item: dict[str, Any], *, album_name: str = "") -> bytes:
    """Render a UTF-8 RDF/XMP sidecar document from Xiaomi Cloud gallery metadata."""
    lines: list[str] = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<x:xmpmeta xmlns:x="adobe:ns:meta/">',
        '  <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">',
        '    <rdf:Description rdf:about=""',
        '      xmlns:xmp="http://ns.adobe.com/xap/1.0/"',
        '      xmlns:photoshop="http://ns.adobe.com/photoshop/1.0/"',
        '      xmlns:dc="http://purl.org/dc/elements/1.1/"',
        '      xmlns:lr="http://ns.adobe.com/lightroom/1.0/"',
        '      xmlns:tiff="http://ns.adobe.com/tiff/1.0/"',
        '      xmlns:exif="http://ns.adobe.com/exif/1.0/"',
        '      xmlns:Iptc4xmpCore="http://iptc.org/std/Iptc4xmpCore/1.0/xmlns/">',
    ]

    def _elem(tag: str, val: str) -> None:
        lines.append(f"      <{tag}>{escape(val)}</{tag}>")

    date_taken_raw = item.get("dateTaken")
    if (
        isinstance(date_taken_raw, (int, float))
        and not isinstance(date_taken_raw, bool)
        and math.isfinite(date_taken_raw)
        and date_taken_raw > 0
    ):
        try:
            iso_ts = datetime.fromtimestamp(date_taken_raw / 1000.0).astimezone().isoformat(timespec="seconds")
            _elem("xmp:CreateDate", iso_ts)
            _elem("photoshop:DateCreated", iso_ts)
            _elem("exif:DateTimeOriginal", iso_ts)
        except (OverflowError, OSError, ValueError):
            pass

    exif_raw = item.get("exifInfo")
    exif_info = exif_raw if isinstance(exif_raw, dict) and not exif_raw.get("default") else {}
    if exif_info:
        make = _clean_xml_text(exif_info.get("make"))
        if make:
            _elem("tiff:Make", make)
        model = _clean_xml_text(exif_info.get("model"))
        if model:
            _elem("tiff:Model", model)
        orientation = _parse_positive_int(exif_info.get("orientation"))
        if orientation is not None and 1 <= orientation <= 8:
            _elem("tiff:Orientation", str(orientation))
        width = _parse_positive_int(exif_info.get("imageWidth"))
        if width is not None:
            _elem("exif:PixelXDimension", str(width))
        height = _parse_positive_int(exif_info.get("imageLength"))
        if height is not None:
            _elem("exif:PixelYDimension", str(height))
        focal = _clean_xml_text(exif_info.get("focalLength"))
        if focal:
            _elem("exif:FocalLength", focal)
        exposure = _clean_xml_text(exif_info.get("exposureTime"))
        if exposure:
            _elem("exif:ExposureTime", exposure)
        iso_val = _parse_positive_int(exif_info.get("ISOSpeedRatings"))
        if iso_val is not None:
            lines.append("      <exif:ISOSpeedRatings>")
            lines.append("        <rdf:Seq>")
            lines.append(f"          <rdf:li>{escape(str(iso_val))}</rdf:li>")
            lines.append("        </rdf:Seq>")
            lines.append("      </exif:ISOSpeedRatings>")

        gps_lat = _format_xmp_gps(exif_info.get("GPSLatitude"), exif_info.get("GPSLatitudeRef"), is_lat=True)
        gps_lon = _format_xmp_gps(exif_info.get("GPSLongitude"), exif_info.get("GPSLongitudeRef"), is_lat=False)
        if gps_lat and gps_lon:
            _elem("exif:GPSLatitude", gps_lat)
            _elem("exif:GPSLongitude", gps_lon)

    geo_raw = item.get("geoInfo")
    if isinstance(geo_raw, dict):
        address = _clean_xml_text(geo_raw.get("address"))
        if address:
            _elem("Iptc4xmpCore:Location", address)

    clean_album = _clean_xml_text(album_name)
    if clean_album:
        esc_album = escape(clean_album)
        lines.append("      <dc:subject>")
        lines.append("        <rdf:Bag>")
        lines.append(f"          <rdf:li>{esc_album}</rdf:li>")
        lines.append("        </rdf:Bag>")
        lines.append("      </dc:subject>")
        lines.append("      <lr:hierarchicalSubject>")
        lines.append("        <rdf:Bag>")
        lines.append(f"          <rdf:li>{escape(f'小米云相册|{clean_album}')}</rdf:li>")
        lines.append("        </rdf:Bag>")
        lines.append("      </lr:hierarchicalSubject>")

    lines.extend(
        [
            "    </rdf:Description>",
            "  </rdf:RDF>",
            "</x:xmpmeta>",
            "",
        ]
    )
    return "\n".join(lines).encode("utf-8")


def _default_apply_mode(path: Path, owner_ids: tuple[int, int] | None, *, is_dir: bool = False) -> None:
    if os.name != "posix" or owner_ids is None or path.is_symlink():
        return
    try:
        os.chmod(path, 0o770 if is_dir else 0o660)
        if os.geteuid() == 0:
            os.chown(path, owner_ids[0], owner_ids[1])
    except OSError:
        pass


def write_xmp_sidecar(
    media_path: Path,
    item: dict[str, Any],
    *,
    album_name: str = "",
    staging_dir: Path | None = None,
    owner_ids: tuple[int, int] | None = None,
    apply_mode_fn: Callable[..., None] | None = None,
) -> Path:
    """Atomically write `<media_path>.xmp` without modifying `media_path`."""
    sidecar_path = xmp_sidecar_path_for(media_path)
    if sidecar_path.is_symlink() or (sidecar_path.exists() and not sidecar_path.is_file()):
        raise OSError(f"Refusing to write XMP sidecar to non-regular or symlink path: {sidecar_path.name}")
    data = render_xmp_sidecar(item, album_name=album_name)
    apply_fn = apply_mode_fn or _default_apply_mode

    created_staging = False
    eff_staging = staging_dir if staging_dir is not None else (media_path.parent / _TEMP_STAGING_DIR_NAME)
    if eff_staging.is_symlink() or (eff_staging.exists() and not eff_staging.is_dir()):
        raise OSError(f"Refusing to use non-directory or symlink staging path: {eff_staging.name}")
    if not eff_staging.exists():
        eff_staging.mkdir(parents=True, exist_ok=True)
        apply_fn(eff_staging, owner_ids, is_dir=True)
        created_staging = True

    tmp_path = eff_staging / f"{media_path.name}.xmp.tmp"
    if tmp_path.is_symlink():
        raise OSError(f"Refusing to write XMP temp file through symlink: {tmp_path.name}")
    date_taken_raw = item.get("dateTaken")
    date_taken_ms = 0
    if (
        isinstance(date_taken_raw, (int, float))
        and not isinstance(date_taken_raw, bool)
        and math.isfinite(date_taken_raw)
        and date_taken_raw > 0
    ):
        try:
            date_taken_ms = int(date_taken_raw)
        except (OverflowError, ValueError):
            date_taken_ms = 0
    try:
        tmp_path.write_bytes(data)
        if date_taken_ms > 0:
            ts = date_taken_ms / 1000.0
            try:
                os.utime(tmp_path, (ts, ts))
            except (OSError, OverflowError, ValueError):
                pass
        apply_fn(tmp_path, owner_ids, is_dir=False)
        try:
            os.replace(tmp_path, sidecar_path)
        except OSError:
            if sidecar_path.is_symlink() or (sidecar_path.exists() and not sidecar_path.is_file()):
                raise OSError(f"Refusing to copy XMP sidecar to non-regular or symlink path: {sidecar_path.name}")
            shutil.copyfile(tmp_path, sidecar_path)
            apply_fn(sidecar_path, owner_ids, is_dir=False)
            if date_taken_ms > 0:
                ts = date_taken_ms / 1000.0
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

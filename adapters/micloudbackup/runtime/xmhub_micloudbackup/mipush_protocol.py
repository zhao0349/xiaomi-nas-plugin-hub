"""Pure-stdlib Xiaomi MiPush v7 TLS client and gallery realtime push manager.

Connects to Xiaomi's official push gateway (app.chat.xiaomi.net) using the
reverse-engineered MiPush v7 binary framing, XIAOMI-PASS authentication, and
XML watermark/ACK protocol. Strictly zero third-party dependencies.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import ipaddress
import json
import logging
import socket
import ssl
import struct
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET
import xml.parsers.expat as _expat
import zlib
from typing import Any

try:
    from hub import log_utils as _mcb_log_utils
except ImportError:  # pragma: no cover - isolated tests
    _mcb_log_utils = None  # type: ignore[assignment]

MIPUSH_MAGIC = 0xC2FE
MIPUSH_VERSION = 6
MIPUSH_PACKET_TYPE = 2
MIPUSH_HEADER_LEN = 12
MIPUSH_DEFAULT_HOST = "app.chat.xiaomi.net"
MIPUSH_DEFAULT_PORT = 5170
ALLOWED_MIPUSH_PORTS = frozenset({5170, 5222, 443})
MIPUSH_CHID = 2
MIPUSH_CLIENT_VERSION = 106  # 0x6a
MIPUSH_SDK_VERSION = 33  # 0x21
MIPUSH_AUTH_METHOD = "XIAOMI-PASS"
MIPUSH_GSLB_URL = (
    "https://resolver.msg.xiaomi.net/gslb/"
    "?list=app.chat.xiaomi.net&mi=2&os=MI%204LTE%3A1.1.1"
    "&osver=23&protocol=TLS&sdkver=35&type=wifi&uuid=0&ver=4.0"
)
GALLERY_WATERMARK_NAME = "micloud.gallery.sync"
DRIVE_WATERMARK_NAME = "micloud.cloud.disk.sync"
NOTE_WATERMARK_NAME = "micloud.note.sync"
TODO_WATERMARK_NAME = "micloud.todo.sync"
CONTACT_WATERMARK_NAME = "micloud.contact.sync"
SMS_WATERMARK_NAME = "micloud.sms.sync"
TASK_TYPE_WATERMARKS: dict[str, tuple[str, ...]] = {
    "gallery": (GALLERY_WATERMARK_NAME,),
    "drive": (DRIVE_WATERMARK_NAME,),
    "note": (NOTE_WATERMARK_NAME, TODO_WATERMARK_NAME),
    "contact": (CONTACT_WATERMARK_NAME,),
    "sms": (SMS_WATERMARK_NAME,),
}
WATERMARK_TO_TASK_TYPES: dict[str, tuple[str, ...]] = {
    GALLERY_WATERMARK_NAME: ("gallery",),
    DRIVE_WATERMARK_NAME: ("drive",),
    NOTE_WATERMARK_NAME: ("note",),
    TODO_WATERMARK_NAME: ("note",),
    CONTACT_WATERMARK_NAME: ("contact",),
    SMS_WATERMARK_NAME: ("sms",),
}

DEFAULT_PING_INTERVAL_SEC = 180.0
DEFAULT_PONG_TIMEOUT_SEC = 30.0
SOCKET_IDLE_POLL_SEC = 2.0
FRAME_READ_TIMEOUT_SEC = 30.0
DEFAULT_DEBOUNCE_SEC = 60.0
DEFAULT_DEBOUNCE_MAX_WAIT_SEC = 300.0
MAX_BACKOFF_SEC = 300.0

MAX_PACKET_LEN = 2 * 1024 * 1024  # 2 MiB hard guard
MAX_XML_BYTES = 64 * 1024
_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36"
)


# ---------------------------------------------------------------------------
# Minimal Protobuf Codec (zero external deps)
# ---------------------------------------------------------------------------


def _encode_varint(val: int) -> bytes:
    if val < 0:
        val &= (1 << 64) - 1
    out = bytearray()
    while True:
        byte = val & 0x7F
        val >>= 7
        if val:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            break
    return bytes(out)


def _pb_varint(field_num: int, val: int) -> bytes:
    return _encode_varint((field_num << 3) | 0) + _encode_varint(val)


def _pb_bytes(field_num: int, data: bytes) -> bytes:
    return _encode_varint((field_num << 3) | 2) + _encode_varint(len(data)) + data


def _pb_str(field_num: int, text: str) -> bytes:
    return _pb_bytes(field_num, text.encode("utf-8"))


def _read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    shift = 0
    result = 0
    n = len(buf)
    while pos < n:
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7
        if shift >= 70:
            raise ValueError("protobuf varint overflow")
    raise ValueError("truncated protobuf varint")


def _iter_pb_fields(buf: bytes) -> list[tuple[int, int, int | bytes]]:
    pos = 0
    n = len(buf)
    fields: list[tuple[int, int, int | bytes]] = []
    while pos < n:
        tag, pos = _read_varint(buf, pos)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if wire_type == 0:
            val, pos = _read_varint(buf, pos)
            fields.append((field_num, wire_type, val))
        elif wire_type == 1:
            if pos + 8 > n:
                raise ValueError("truncated protobuf fixed64")
            fields.append((field_num, wire_type, buf[pos : pos + 8]))
            pos += 8
        elif wire_type == 2:
            length, pos = _read_varint(buf, pos)
            if pos + length > n:
                raise ValueError("truncated protobuf length-delimited field")
            fields.append((field_num, wire_type, buf[pos : pos + length]))
            pos += length
        elif wire_type == 5:
            if pos + 4 > n:
                raise ValueError("truncated protobuf fixed32")
            fields.append((field_num, wire_type, buf[pos : pos + 4]))
            pos += 4
        else:
            raise ValueError(f"unsupported protobuf wire type: {wire_type}")
    return fields


def encode_client_header(
    chid: int,
    uuid_int: int,
    resource: str,
    cmd: str,
    pkt_id: str,
    *,
    server: str = "xiaomi.com",
    cipher: int = 2,
    err_code: int = 0,
) -> bytes:
    """Encode ims.ClientHeader matching Xiaomi's MiPush v7 protobuf schema."""
    parts = [
        _pb_varint(1, chid),
        _pb_varint(2, uuid_int),
        _pb_str(3, server),
        _pb_str(4, resource),
        _pb_str(5, cmd),
        _pb_str(7, pkt_id),
        _pb_varint(8, cipher),
    ]
    if err_code:
        parts.append(_pb_varint(9, err_code))
    return b"".join(parts)


def decode_client_header(data: bytes) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for fnum, wtype, val in _iter_pb_fields(data):
        if fnum == 1 and wtype == 0:
            out["chid"] = int(val)
        elif fnum == 2 and wtype == 0:
            out["uuid"] = int(val)
        elif fnum == 3 and wtype == 2:
            out["server"] = bytes(val).decode("utf-8", errors="replace")
        elif fnum == 4 and wtype == 2:
            out["resource"] = bytes(val).decode("utf-8", errors="replace")
        elif fnum == 5 and wtype == 2:
            out["cmd"] = bytes(val).decode("utf-8", errors="replace")
        elif fnum == 6 and wtype == 2:
            out["subcmd"] = bytes(val).decode("utf-8", errors="replace")
        elif fnum == 7 and wtype == 2:
            out["id"] = bytes(val).decode("utf-8", errors="replace")
        elif fnum == 8 and wtype == 0:
            out["cipher"] = int(val)
        elif fnum == 9 and wtype == 0:
            out["err_code"] = int(val)
        elif fnum == 10 and wtype == 0:
            out["err_sub_code"] = int(val)
        elif fnum == 11 and wtype == 2:
            out["err_str"] = bytes(val).decode("utf-8", errors="replace")
    return out


def encode_xm_msg_conn_bind(
    token: str,
    sig: str,
    udid: str,
    *,
    version: int = MIPUSH_CLIENT_VERSION,
    model: str = "pc",
    os_str: str = "",
    sdk: int = MIPUSH_SDK_VERSION,
    connpt: str = "",
    locale: str = "",
    andver: int = 0,
    kick: str = "0",
    method: str = MIPUSH_AUTH_METHOD,
) -> bytes:
    """Encode ims.XMMsgConnBind matching Xiaomi's MiPush v7 protobuf schema."""
    return b"".join(
        [
            _pb_varint(1, version),
            _pb_str(2, model),
            _pb_str(3, os_str),
            _pb_str(4, udid),
            _pb_varint(5, sdk),
            _pb_str(6, connpt),
            _pb_str(8, locale),
            _pb_varint(10, andver),
            _pb_str(11, token),
            _pb_str(12, kick),
            _pb_str(13, method),
            _pb_str(16, sig),
        ]
    )


def decode_conn_bind_resp(data: bytes) -> dict[str, Any]:
    out: dict[str, Any] = {
        "challenge": "",
        "host": "",
        "ok": False,
        "error_type": "",
        "error_reason": "",
        "error_desc": "",
    }
    for fnum, wtype, val in _iter_pb_fields(data):
        if fnum == 1 and wtype == 2:
            out["challenge"] = bytes(val).decode("utf-8", errors="replace")
        elif fnum == 2 and wtype == 2:
            out["host"] = bytes(val).decode("utf-8", errors="replace")
        elif fnum == 4 and wtype == 0:
            out["ok"] = bool(val)
        elif fnum == 5 and wtype == 2:
            out["error_type"] = bytes(val).decode("utf-8", errors="replace")
        elif fnum == 6 and wtype == 2:
            out["error_reason"] = bytes(val).decode("utf-8", errors="replace")
        elif fnum == 7 and wtype == 2:
            out["error_desc"] = bytes(val).decode("utf-8", errors="replace")
    return out


def decode_kick(data: bytes) -> dict[str, str]:
    out = {"type": "", "reason": "", "desc": ""}
    for fnum, wtype, val in _iter_pb_fields(data):
        if fnum == 1 and wtype == 2:
            out["type"] = bytes(val).decode("utf-8", errors="replace")
        elif fnum == 2 and wtype == 2:
            out["reason"] = bytes(val).decode("utf-8", errors="replace")
        elif fnum == 3 and wtype == 2:
            out["desc"] = bytes(val).decode("utf-8", errors="replace")
    return out


# ---------------------------------------------------------------------------
# XIAOMI-PASS Signature, v7 Framing & XML Watermark / ACK
# ---------------------------------------------------------------------------


def compute_cbind_sig(
    user_id: str | int,
    device_id: str,
    pkt_id: str,
    service_token: str,
    *,
    chid: int = MIPUSH_CHID,
    kick: str = "0",
    client_attrs: str = "",
    cloud_attrs: str = "",
    method: str = MIPUSH_AUTH_METHOD,
) -> str:
    """Compute the MiPush CBIND signature.

    SHA-1 is mandated by Xiaomi's server-side XIAOMI-PASS wire protocol.
    """
    params = {
        "chid": str(chid),
        "client_attrs": client_attrs,
        "cloud_attrs": cloud_attrs,
        "from": f"{user_id}@xiaomi.com/{device_id}",
        "id": pkt_id,
        "kick": kick,
        "to": "xiaomi.com",
        "token": service_token,
    }
    preimage = f"{method.upper()}&" + "".join(f"{k}={params[k]}&" for k in sorted(params))
    digest = hashlib.sha1(preimage.encode("utf-8")).digest()  # noqa: S324 - protocol requirement
    return base64.b64encode(digest).decode("ascii")


def encode_packet_v7(header_bytes: bytes, payload_bytes: bytes) -> bytes:
    if len(header_bytes) > 0x7FFF:
        raise ValueError("ClientHeader too large for v7 int16 header length")
    if len(payload_bytes) > MAX_PACKET_LEN:
        raise ValueError("v7 payload exceeds MAX_PACKET_LEN")
    hdr = struct.pack(
        ">HHHHI",
        MIPUSH_MAGIC,
        MIPUSH_VERSION,
        MIPUSH_PACKET_TYPE,
        len(header_bytes),
        len(payload_bytes),
    )
    body = hdr + header_bytes + payload_bytes
    checksum = zlib.adler32(body, 1) & 0xFFFFFFFF
    return body + struct.pack(">I", checksum)


def encode_ping_packet() -> bytes:
    return encode_packet_v7(b"", b"")


def decode_packet_v7_bytes(raw: bytes) -> tuple[bytes, bytes]:
    """Validate and split a complete MiPush v7 frame into (header, payload)."""
    if len(raw) < MIPUSH_HEADER_LEN + 4:
        raise ValueError(f"v7 frame too short: {len(raw)}")
    magic, ver, _ptype, hdr_len, payload_len = struct.unpack_from(">HHHHI", raw, 0)
    if magic != MIPUSH_MAGIC:
        raise ValueError(f"unexpected v7 magic: 0x{magic:04x}")
    if ver != MIPUSH_VERSION:
        raise ValueError(f"unexpected v7 version: {ver}")
    expected_total = MIPUSH_HEADER_LEN + hdr_len + payload_len + 4
    if len(raw) != expected_total:
        raise ValueError(f"v7 frame size mismatch: got {len(raw)}, expected {expected_total}")
    body = raw[: expected_total - 4]
    got_crc = struct.unpack_from(">I", raw, expected_total - 4)[0]
    calc_crc = zlib.adler32(body, 1) & 0xFFFFFFFF
    if got_crc != calc_crc:
        raise ValueError(f"v7 Adler-32 mismatch: got 0x{got_crc:08x}, calc 0x{calc_crc:08x}")
    hdr_end = MIPUSH_HEADER_LEN + hdr_len
    return raw[MIPUSH_HEADER_LEN:hdr_end], raw[hdr_end : hdr_end + payload_len]


def _recv_exact(
    sock: socket.socket,
    n: int,
    *,
    stop_event: threading.Event,
    idle_before_first_byte: bool = False,
    frame_deadline: float | None = None,
) -> bytes | None:
    buf = bytearray()
    while len(buf) < n:
        if stop_event.is_set():
            return None
        if frame_deadline is not None and time.monotonic() >= frame_deadline:
            raise TimeoutError("timed out reading MiPush frame body")
        try:
            chunk = sock.recv(n - len(buf))
        except TimeoutError:
            if idle_before_first_byte and not buf:
                return b""
            if frame_deadline is not None and time.monotonic() < frame_deadline:
                continue
            raise
        if not chunk:
            raise EOFError("socket closed by peer")
        buf.extend(chunk)
    return bytes(buf)


def read_packet_v7(
    sock: socket.socket,
    stop_event: threading.Event,
    *,
    body_timeout_sec: float = FRAME_READ_TIMEOUT_SEC,
) -> tuple[str, bytes, bytes]:
    """Read one MiPush v7 frame with non-blocking idle wakeups.

    Returns one of:
      ("idle", b"", b"")      - socket timed out cleanly before first byte
      ("stopped", b"", b"")   - stop_event was set
      ("packet", hdr, body)   - complete validated frame
    """
    hdr = _recv_exact(
        sock,
        MIPUSH_HEADER_LEN,
        stop_event=stop_event,
        idle_before_first_byte=True,
    )
    if hdr is None:
        return "stopped", b"", b""
    if hdr == b"":
        return "idle", b"", b""

    magic, ver, _ptype, hdr_len, payload_len = struct.unpack(">HHHHI", hdr)
    if magic != MIPUSH_MAGIC:
        raise ValueError(f"unexpected v7 magic: 0x{magic:04x}")
    if ver != MIPUSH_VERSION:
        raise ValueError(f"unexpected v7 version: {ver}")
    if hdr_len >= 0x8000 or hdr_len + payload_len > MAX_PACKET_LEN:
        raise ValueError(f"v7 frame length out of bounds: hdr={hdr_len}, payload={payload_len}")

    deadline = time.monotonic() + max(5.0, float(body_timeout_sec))
    rest = _recv_exact(
        sock,
        hdr_len + payload_len + 4,
        stop_event=stop_event,
        idle_before_first_byte=False,
        frame_deadline=deadline,
    )
    if rest is None:
        return "stopped", b"", b""
    hdr_bytes, payload_bytes = decode_packet_v7_bytes(hdr + rest)
    return "packet", hdr_bytes, payload_bytes


def _strip_ns(tag: str) -> str:
    if "}" in tag:
        return tag.split("}", 1)[1]
    return tag


def parse_watermarks_xml_and_build_ack(xml_bytes: bytes) -> tuple[str, dict[str, str], bytes | None]:
    """Safely parse all watermark items from a MiPush SECMSG XML payload.

    Returns (iq_type, watermarks_dict, ack_bytes_or_none).
    Rejects oversized payloads, non-UTF-8 encodings, and DTD/ENTITY/NOTATION declarations.
    """
    if len(xml_bytes) > MAX_XML_BYTES:
        raise ValueError(f"SECMSG XML exceeds limit ({len(xml_bytes)} bytes)")
    clean = xml_bytes.rstrip(b"\x00")
    xml_text = clean.decode("utf-8")

    def _forbid_dtd(*_args: Any) -> None:
        raise ValueError("rejected XML containing DTD/ENTITY/NOTATION declaration")

    parser = _expat.ParserCreate("utf-8")
    parser.StartDoctypeDeclHandler = _forbid_dtd
    parser.EntityDeclHandler = _forbid_dtd
    parser.UnparsedEntityDeclHandler = _forbid_dtd
    parser.NotationDeclHandler = _forbid_dtd
    try:
        parser.Parse(clean, True)
    except _expat.ExpatError as exc:
        raise ET.ParseError(str(exc)) from exc

    root = ET.fromstring(xml_text)
    iq_type = str(root.attrib.get("type") or "")
    watermarks: dict[str, str] = {}
    for elem in root.iter():
        if _strip_ns(elem.tag) == "item":
            name = str(elem.attrib.get("name") or "").strip()
            if name:
                val = str(elem.text or "").strip()
                if val:
                    watermarks[name] = val

    ack_bytes: bytes | None = None
    if iq_type == "set":
        ack_root = copy.deepcopy(root)
        ack_root.attrib["type"] = "ack"
        ack_root.attrib.pop("from", None)
        for elem in ack_root.iter():
            if "}" in elem.tag:
                elem.tag = _strip_ns(elem.tag)
        ack_bytes = ET.tostring(ack_root, encoding="unicode", xml_declaration=False).encode("utf-8")

    return iq_type, watermarks, ack_bytes


def parse_watermark_xml_and_build_ack(xml_bytes: bytes) -> tuple[str, str | None, bytes | None]:
    """Backward-compatible wrapper returning (iq_type, gallery_watermark_or_none, ack_bytes_or_none)."""
    iq_type, watermarks, ack_bytes = parse_watermarks_xml_and_build_ack(xml_bytes)
    return iq_type, watermarks.get(GALLERY_WATERMARK_NAME), ack_bytes


# ---------------------------------------------------------------------------
# GSLB Endpoint Resolution with Public-IP SSRF Guard
# ---------------------------------------------------------------------------


def _parse_and_validate_endpoint(entry: str) -> tuple[str, int] | None:
    s = str(entry or "").strip()
    if not s:
        return None
    if s.startswith("[") and "]:" in s:
        host, port_s = s[1:].rsplit("]:", 1)
    elif ":" in s:
        host, port_s = s.rsplit(":", 1)
    else:
        return None
    try:
        port = int(port_s)
    except ValueError:
        return None
    if port not in ALLOWED_MIPUSH_PORTS or not host:
        return None
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return None
    addr = getattr(addr, "ipv4_mapped", None) or addr
    if (
        not addr.is_global
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_unspecified
    ):
        return None
    return str(addr), port


def parse_gslb_endpoints_payload(data: dict[str, Any]) -> list[tuple[str, int]]:
    """Extract validated public-IP MiPush endpoints from a GSLB JSON response."""
    if not isinstance(data, dict) or data.get("S") != "Ok":
        return []
    r_obj = data.get("R")
    if not isinstance(r_obj, dict):
        return []
    wifi_map = r_obj.get("wifi")
    if not isinstance(wifi_map, dict):
        return []
    raw_list = wifi_map.get(MIPUSH_DEFAULT_HOST)
    if not isinstance(raw_list, list):
        return []
    endpoints: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()
    for entry in raw_list:
        hp = _parse_and_validate_endpoint(str(entry))
        if hp is not None and hp not in seen:
            seen.add(hp)
            endpoints.append(hp)
    return endpoints


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        return None


def resolve_mipush_endpoints(
    timeout: float = 10.0,
    logger: logging.Logger | None = None,
) -> list[tuple[str, int]]:
    """Resolve Xiaomi MiPush endpoints via HTTPS GSLB (no redirects), falling back to the official hostname."""
    try:
        ctx = ssl.create_default_context()
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.check_hostname = True
        ctx.verify_mode = ssl.CERT_REQUIRED
        opener = urllib.request.build_opener(
            _NoRedirectHandler(),
            urllib.request.HTTPSHandler(context=ctx),
        )
        req = urllib.request.Request(
            MIPUSH_GSLB_URL,
            headers={"Content-Type": "application/json", "User-Agent": _DEFAULT_UA},
        )
        with opener.open(req, timeout=timeout) as resp:
            if resp.status == 200:
                raw = resp.read(256 * 1024)
                data = json.loads(raw.decode("utf-8", errors="replace"))
                endpoints = parse_gslb_endpoints_payload(data)
                if endpoints:
                    return endpoints
    except Exception as exc:
        if logger is not None and _mcb_log_utils is not None:
            _mcb_log_utils.log_event(logger, logging.DEBUG, "mipush_gslb_fallback", exc_type=type(exc).__name__)
    return [(MIPUSH_DEFAULT_HOST, MIPUSH_DEFAULT_PORT)]

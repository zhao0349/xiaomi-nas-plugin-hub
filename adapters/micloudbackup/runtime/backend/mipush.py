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
import random
import secrets
import socket
import ssl
import string
import struct
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET
import xml.parsers.expat as _expat
import zlib
from typing import Any
from collections.abc import Callable, Iterable

try:
    from shared.plugin_runtime import log_utils as _mcb_log_utils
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


# ---------------------------------------------------------------------------
# Per-Account MiPush Listener & Multi-Account Debounce Manager
# ---------------------------------------------------------------------------


class MiPushAccountListener:
    """Single daemon-thread MiPush v7 listener bound to one Xiaomi account."""

    def __init__(
        self,
        *,
        account_id: str,
        user_id: str,
        device_id: str,
        token_getter: Callable[[], str],
        renew_fn: Callable[[], dict[str, Any]],
        on_gallery_change: Callable[[str], None] | None = None,
        on_auth_expired: Callable[[str], None],
        on_watermark_change: Callable[[str, frozenset[str]], None] | None = None,
        watched_watermarks: Iterable[str] | None = None,
        ping_interval_sec: float = DEFAULT_PING_INTERVAL_SEC,
        pong_timeout_sec: float = DEFAULT_PONG_TIMEOUT_SEC,
        endpoint_resolver: Callable[[], list[tuple[str, int]]] = resolve_mipush_endpoints,
        logger: logging.Logger | None = None,
    ) -> None:
        self.account_id = account_id
        self.user_id = str(user_id)
        try:
            self._uuid_int = int(self.user_id)
        except ValueError as exc:
            raise ValueError("user_id must be an integer") from exc
        if self._uuid_int < 0:
            raise ValueError("user_id must be non-negative")
        self.device_id = str(device_id)
        self._token_getter = token_getter
        self._renew_fn = renew_fn
        self._on_gallery_change = on_gallery_change
        self._on_watermark_change = on_watermark_change
        self._on_auth_expired = on_auth_expired
        self._watched_watermarks: frozenset[str] = (
            frozenset(str(w).strip() for w in watched_watermarks if str(w).strip())
            if watched_watermarks is not None
            else frozenset(WATERMARK_TO_TASK_TYPES.keys())
        )
        self.ping_interval_sec = max(10.0, float(ping_interval_sec))
        self.pong_timeout_sec = max(5.0, float(pong_timeout_sec))
        self._endpoint_resolver = endpoint_resolver
        self._logger = logger

        self._stop_event = threading.Event()
        self._state_lock = threading.Lock()
        self._sock_lock = threading.Lock()
        self._active_sock: socket.socket | None = None

        self._status = "connecting"
        self._last_event_at: int | None = None
        self._last_watermark: str | None = None
        self._last_watermarks: dict[str, str] = {}
        self._seq = 0
        self._rand5 = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(5))
        self._udid = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(10))
        self._thread: threading.Thread | None = None

    def _log(self, level: int, event: str, **fields: Any) -> None:
        if self._logger is None:
            return
        if _mcb_log_utils is not None:
            _mcb_log_utils.log_event(self._logger, level, event, account_id=self.account_id, **fields)

    def _set_status(self, status: str) -> None:
        with self._state_lock:
            self._status = status

    def snapshot(self) -> dict[str, Any]:
        with self._state_lock:
            return {
                "status": self._status,
                "lastEventAt": self._last_event_at,
            }

    def is_alive(self) -> bool:
        with self._state_lock:
            t = self._thread
        return t is not None and t.is_alive()

    def _safe_on_gallery_change(self) -> None:
        if self._on_gallery_change is None:
            return
        try:
            self._on_gallery_change(self.account_id)
        except Exception as exc:
            self._log(logging.WARNING, "mipush_gallery_callback_error", exc_type=type(exc).__name__)

    def _safe_on_watermark_change(self, changed: frozenset[str]) -> None:
        if self._on_watermark_change is None:
            if GALLERY_WATERMARK_NAME in changed:
                self._safe_on_gallery_change()
            return
        try:
            self._on_watermark_change(self.account_id, changed)
        except Exception as exc:
            self._log(logging.WARNING, "mipush_watermark_callback_error", exc_type=type(exc).__name__)

    def _safe_on_auth_expired(self) -> None:
        try:
            self._on_auth_expired(self.account_id)
        except Exception as exc:
            self._log(logging.WARNING, "mipush_auth_expired_callback_error", exc_type=type(exc).__name__)

    def start(self) -> None:
        with self._state_lock:
            if self._thread is not None:
                return
            t = threading.Thread(
                target=self._run,
                daemon=True,
                name=f"mcb-mipush-{self.account_id[:8]}",
            )
            self._thread = t
            t.start()

    def stop(self, timeout: float = 3.0) -> None:
        self._stop_event.set()
        with self._sock_lock:
            sock = self._active_sock
            self._active_sock = None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
        with self._state_lock:
            t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout=timeout)

    def _next_pkt_id(self) -> str:
        self._seq += 1
        return f"{self._rand5}_{self._seq}"

    def _send_frame(self, sock: socket.socket, raw: bytes) -> None:
        sock.sendall(raw)

    def _send_cbind(self, sock: socket.socket, token: str) -> None:
        pkt_id = self._next_pkt_id()
        hdr = encode_client_header(
            chid=MIPUSH_CHID,
            uuid_int=self._uuid_int,
            resource=self.device_id,
            cmd="CBIND",
            pkt_id=pkt_id,
        )
        sig = compute_cbind_sig(
            user_id=self.user_id,
            device_id=self.device_id,
            pkt_id=pkt_id,
            service_token=token,
            chid=MIPUSH_CHID,
        )
        payload = encode_xm_msg_conn_bind(token=token, sig=sig, udid=self._udid)
        self._send_frame(sock, encode_packet_v7(hdr, payload))

    def _send_secmsg(self, sock: socket.socket, xml_bytes: bytes) -> None:
        pkt_id = self._next_pkt_id()
        hdr = encode_client_header(
            chid=MIPUSH_CHID,
            uuid_int=self._uuid_int,
            resource=self.device_id,
            cmd="SECMSG",
            pkt_id=pkt_id,
        )
        self._send_frame(sock, encode_packet_v7(hdr, xml_bytes))

    def _open_tls(self, endpoints: list[tuple[str, int]]) -> ssl.SSLSocket:
        ctx = ssl.create_default_context()
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.check_hostname = True
        ctx.verify_mode = ssl.CERT_REQUIRED
        candidates = list(endpoints)
        random.shuffle(candidates)
        last_exc: Exception | None = None
        for host, port in candidates[:3]:
            if self._stop_event.is_set():
                raise ConnectionAbortedError("stopped")
            try:
                infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
            except OSError as exc:
                last_exc = exc
                continue
            for family, socktype, proto, _canon, sockaddr in infos:
                if self._stop_event.is_set():
                    raise ConnectionAbortedError("stopped")
                raw_sock: socket.socket | None = None
                tls_sock: ssl.SSLSocket | None = None
                try:
                    raw_sock = socket.socket(family, socktype, proto)
                    raw_sock.settimeout(10.0)
                    with self._sock_lock:
                        if self._stop_event.is_set():
                            try:
                                raw_sock.close()
                            except OSError:
                                pass
                            raise ConnectionAbortedError("stopped")
                        self._active_sock = raw_sock
                    raw_sock.connect(sockaddr)
                    tls_sock = ctx.wrap_socket(raw_sock, server_hostname=MIPUSH_DEFAULT_HOST)
                    tls_sock.settimeout(SOCKET_IDLE_POLL_SEC)
                    with self._sock_lock:
                        if self._stop_event.is_set():
                            self._active_sock = None
                            try:
                                tls_sock.close()
                            except OSError:
                                pass
                            raise ConnectionAbortedError("stopped")
                        self._active_sock = tls_sock
                    return tls_sock
                except ConnectionAbortedError:
                    raise
                except Exception as exc:
                    last_exc = exc
                    sock_to_close = tls_sock if tls_sock is not None else raw_sock
                    with self._sock_lock:
                        if self._active_sock is raw_sock or (tls_sock is not None and self._active_sock is tls_sock):
                            self._active_sock = None
                    if sock_to_close is not None:
                        try:
                            sock_to_close.close()
                        except OSError:
                            pass
        raise RuntimeError(f"mipush_connect_failed:{type(last_exc).__name__ if last_exc else 'none'}")

    def set_watched_watermarks(self, watermarks: Iterable[str]) -> None:
        cleaned = frozenset(str(w).strip() for w in watermarks if str(w).strip())
        with self._state_lock:
            self._watched_watermarks = cleaned

    def _handle_watermarks(self, iq_type: str, watermarks: dict[str, str]) -> frozenset[str]:
        """Update in-memory watermark baselines and return the set of changed watched watermarks."""
        if not watermarks:
            return frozenset()
        changed: set[str] = set()
        now_ts = int(time.time())
        with self._state_lock:
            tracked_names = self._watched_watermarks | frozenset(WATERMARK_TO_TASK_TYPES.keys())
            for name, raw_val in watermarks.items():
                if name not in tracked_names:
                    continue
                val = str(raw_val or "").strip()
                if not val:
                    continue
                is_watched = name in self._watched_watermarks
                prev = self._last_watermarks.get(name)
                if name == GALLERY_WATERMARK_NAME and prev is None and self._last_watermark is not None:
                    prev = self._last_watermark
                if iq_type == "result":
                    if prev is None:
                        self._last_watermarks[name] = val
                        if name == GALLERY_WATERMARK_NAME:
                            self._last_watermark = val
                    elif prev != val:
                        self._last_watermarks[name] = val
                        if name == GALLERY_WATERMARK_NAME:
                            self._last_watermark = val
                        if is_watched:
                            self._last_event_at = now_ts
                            changed.add(name)
                elif iq_type == "set":
                    if prev != val:
                        self._last_watermarks[name] = val
                        if name == GALLERY_WATERMARK_NAME:
                            self._last_watermark = val
                        if is_watched:
                            self._last_event_at = now_ts
                            changed.add(name)
        return frozenset(changed)

    def _handle_gallery_watermark(self, iq_type: str, gallery_wm: str | None) -> bool:
        """Backward-compatible helper for gallery watermark baseline updates."""
        if not gallery_wm:
            return False
        return GALLERY_WATERMARK_NAME in self._handle_watermarks(iq_type, {GALLERY_WATERMARK_NAME: gallery_wm})

    def _run(self) -> None:
        backoff = 2.0
        while not self._stop_event.is_set():
            sock: ssl.SSLSocket | None = None
            token_retry = False
            try:
                self._set_status("connecting" if backoff <= 2.0 else "reconnecting")
                token = str(self._token_getter() or "")
                if not token:
                    res = self._renew_fn()
                    if res.get("ok"):
                        token = str(self._token_getter() or "")
                    elif res.get("kind") == "auth_expired":
                        self._set_status("auth_expired")
                        self._safe_on_auth_expired()
                        return
                    if not token:
                        self._set_status("reconnecting")
                        self._wait_backoff(backoff)
                        backoff = min(backoff * 2.0, MAX_BACKOFF_SEC)
                        continue

                if self._endpoint_resolver is resolve_mipush_endpoints:
                    endpoints = resolve_mipush_endpoints(logger=self._logger) or [
                        (MIPUSH_DEFAULT_HOST, MIPUSH_DEFAULT_PORT)
                    ]
                else:
                    endpoints = self._endpoint_resolver() or [(MIPUSH_DEFAULT_HOST, MIPUSH_DEFAULT_PORT)]
                sock = self._open_tls(endpoints)
                with self._sock_lock:
                    if self._stop_event.is_set():
                        return
                    if self._active_sock is None:
                        self._active_sock = sock

                self._send_cbind(sock, token)
                bound = False
                last_activity = time.monotonic()
                pending_ping_since: float | None = None
                cbind_deadline = time.monotonic() + 15.0

                while not self._stop_event.is_set():
                    kind, hdr_bytes, payload_bytes = read_packet_v7(sock, self._stop_event)
                    if kind == "stopped":
                        break
                    now = time.monotonic()
                    if not bound and now >= cbind_deadline:
                        raise TimeoutError("CBIND response timed out")
                    if pending_ping_since is not None and (now - pending_ping_since) >= self.pong_timeout_sec:
                        raise TimeoutError("MiPush PONG timed out")
                    if kind == "idle":
                        if bound and pending_ping_since is None and (now - last_activity) >= self.ping_interval_sec:
                            self._send_frame(sock, encode_ping_packet())
                            pending_ping_since = now
                        continue

                    if not hdr_bytes and not payload_bytes:
                        # Bare 16-byte heartbeat frame (empty header + empty payload).
                        last_activity = now
                        pending_ping_since = None
                        continue

                    try:
                        ch = decode_client_header(hdr_bytes)
                    except ValueError:
                        self._log(logging.WARNING, "mipush_malformed_protobuf", field="ClientHeader")
                        continue

                    last_activity = now
                    cmd = ch.get("cmd", "")
                    if not payload_bytes and cmd in ("", "PING"):
                        pending_ping_since = None
                        continue
                    if cmd == "PING":
                        # RP05 probe confirmed server replies cmd='PING' with a 2-byte payload.
                        pending_ping_since = None
                        continue
                    if cmd == "CBIND":
                        try:
                            resp = decode_conn_bind_resp(payload_bytes)
                        except ValueError:
                            self._log(logging.WARNING, "mipush_malformed_protobuf", field="XMMsgConnBindResp")
                            continue
                        err_code = int(ch.get("err_code") or 0)
                        err_t = str(resp.get("error_type") or "").strip()
                        err_r = str(resp.get("error_reason") or "").strip()
                        err_d = str(resp.get("error_desc") or "").strip()
                        if err_code == 0 and (resp["ok"] or (not err_t and not err_r and not err_d)):
                            bound = True
                            backoff = 2.0
                            pending_ping_since = None
                            self._set_status("connected")
                            self._log(logging.INFO, "mipush_bound")
                        else:
                            self._log(
                                logging.WARNING,
                                "mipush_cbind_error",
                                err_code=err_code,
                                error_type=err_t,
                                error_reason=err_r,
                            )
                            if (
                                err_t.lower() in ("token-expired", "invalid-token")
                                or err_r.lower() in ("token-expired", "invalid-token")
                            ):
                                token_retry = True
                            break
                    elif cmd == "KICK":
                        try:
                            kick = decode_kick(payload_bytes)
                        except ValueError:
                            self._log(logging.WARNING, "mipush_malformed_protobuf", field="XMMsgKick")
                            continue
                        kick_t = str(kick.get("type") or "").strip()
                        kick_r = str(kick.get("reason") or "").strip()
                        self._log(
                            logging.WARNING,
                            "mipush_kicked",
                            kick_type=kick_t,
                            kick_reason=kick_r,
                        )
                        if (
                            kick_t.lower() in ("token-expired", "invalid-token")
                            or kick_r.lower() in ("token-expired", "invalid-token")
                        ):
                            token_retry = True
                        break
                    elif cmd == "SECMSG":
                        try:
                            iq_type, watermarks, ack_bytes = parse_watermarks_xml_and_build_ack(payload_bytes)
                        except ValueError:
                            continue
                        except ET.ParseError:
                            continue
                        if ack_bytes is not None:
                            self._send_secmsg(sock, ack_bytes)
                        changed = self._handle_watermarks(iq_type, watermarks)
                        if changed:
                            self._safe_on_watermark_change(changed)

                if token_retry and not self._stop_event.is_set():
                    res = self._renew_fn()
                    if res.get("kind") == "auth_expired":
                        self._set_status("auth_expired")
                        self._safe_on_auth_expired()
                        return
                    self._set_status("reconnecting")
                    self._wait_backoff(backoff)
                    backoff = min(backoff * 2.0, MAX_BACKOFF_SEC)
                    continue
            except Exception as exc:
                if not self._stop_event.is_set():
                    self._set_status("reconnecting")
                    self._log(logging.WARNING, "mipush_disconnected", exc_type=type(exc).__name__)
            finally:
                close_sock = False
                with self._sock_lock:
                    if self._active_sock is sock:
                        self._active_sock = None
                        close_sock = True
                if close_sock and sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass

            if not self._stop_event.is_set():
                self._set_status("reconnecting")
                self._wait_backoff(backoff)
                backoff = min(backoff * 2.0, MAX_BACKOFF_SEC)

    def _wait_backoff(self, base_sec: float) -> None:
        jitter = random.uniform(0.0, min(5.0, base_sec * 0.2))
        self._stop_event.wait(base_sec + jitter)


class RealtimePushManager:
    """Manages on-demand per-account MiPush listeners with trailing-edge debounce."""

    def __init__(
        self,
        *,
        on_trigger: Callable[[str], None] | None = None,
        on_auth_expired: Callable[[str, int], None],
        on_watermark_trigger: Callable[[str, frozenset[str]], None] | None = None,
        debounce_sec: float = DEFAULT_DEBOUNCE_SEC,
        max_wait_sec: float = DEFAULT_DEBOUNCE_MAX_WAIT_SEC,
        listener_factory: Callable[..., Any] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self._on_trigger = on_trigger
        self._on_watermark_trigger = on_watermark_trigger
        self._on_auth_expired = on_auth_expired
        self.debounce_sec = max(0.01, float(debounce_sec))
        self.max_wait_sec = max(self.debounce_sec, float(max_wait_sec))
        self._listener_factory = listener_factory
        self._logger = logger

        self._lock = threading.Lock()
        self._entries: dict[str, dict[str, Any]] = {}
        self._timers: dict[str, threading.Timer] = {}
        self._first_event_mono: dict[str, float] = {}
        self._timer_gens: dict[str, int] = {}
        self._pending_watermarks: dict[str, set[str]] = {}
        self._closed = False

    def _create_listener(self, account_id: str, spec: dict[str, Any], token: object) -> Any:
        kwargs: dict[str, Any] = {
            "account_id": account_id,
            "user_id": str(spec["user_id"]),
            "device_id": str(spec["device_id"]),
            "token_getter": spec["token_getter"],
            "renew_fn": spec["renew_fn"],
            "on_gallery_change": lambda aid: self.notify_event(
                aid, token, watermarks=frozenset({GALLERY_WATERMARK_NAME})
            ),
            "on_auth_expired": lambda aid: self._handle_auth_expired(aid, token),
            "logger": self._logger,
        }
        if self._listener_factory is not None:
            return self._listener_factory(**kwargs)
        kwargs["on_watermark_change"] = lambda aid, wms: self.notify_event(aid, token, watermarks=wms)
        if spec.get("watched_watermarks") is not None:
            kwargs["watched_watermarks"] = spec["watched_watermarks"]
        return MiPushAccountListener(**kwargs)

    def _handle_auth_expired(self, account_id: str, token: object) -> None:
        with self._lock:
            entry = self._entries.get(account_id)
            if self._closed or entry is None or entry["token"] is not token:
                return
            session_gen = int(entry["session_gen"])
            timer = self._timers.pop(account_id, None)
            self._first_event_mono.pop(account_id, None)
            self._pending_watermarks.pop(account_id, None)
            self._timer_gens[account_id] = self._timer_gens.get(account_id, 0) + 1
        if timer is not None:
            timer.cancel()
        try:
            self._on_auth_expired(account_id, session_gen)
        except Exception as exc:
            if self._logger is not None and _mcb_log_utils is not None:
                _mcb_log_utils.log_event(
                    self._logger,
                    logging.WARNING,
                    "mipush_auth_expired_callback_error",
                    account_id=account_id,
                    exc_type=type(exc).__name__,
                )

    def notify_event(
        self,
        account_id: str,
        token: object | None = None,
        *,
        watermarks: Iterable[str] | None = None,
    ) -> None:
        """Coalesce burst watermark events with a trailing-edge debounce capped by max_wait_sec."""
        old_timer: threading.Timer | None = None
        incoming = (
            {str(w).strip() for w in watermarks if str(w).strip()}
            if watermarks is not None
            else {GALLERY_WATERMARK_NAME}
        )
        if not incoming:
            return
        with self._lock:
            entry = self._entries.get(account_id)
            if self._closed or entry is None or (token is not None and entry["token"] is not token):
                return
            self._pending_watermarks.setdefault(account_id, set()).update(incoming)
            now = time.monotonic()
            first = self._first_event_mono.get(account_id)
            if first is None:
                first = now
                self._first_event_mono[account_id] = first
            elapsed = max(0.0, now - first)
            delay = min(self.debounce_sec, max(0.01, self.max_wait_sec - elapsed))
            old_timer = self._timers.pop(account_id, None)
            gen = self._timer_gens.get(account_id, 0) + 1
            self._timer_gens[account_id] = gen
            timer = threading.Timer(delay, self._fire_debounced, args=(account_id, gen))
            timer.daemon = True
            self._timers[account_id] = timer
            timer.start()
        if old_timer is not None:
            old_timer.cancel()

    def _fire_debounced(self, account_id: str, gen: int) -> None:
        with self._lock:
            if self._closed or self._timer_gens.get(account_id) != gen:
                return
            self._timers.pop(account_id, None)
            self._first_event_mono.pop(account_id, None)
            changed = frozenset(self._pending_watermarks.pop(account_id, set())) or frozenset(
                {GALLERY_WATERMARK_NAME}
            )
            if account_id not in self._entries:
                return
        try:
            if self._on_watermark_trigger is not None:
                self._on_watermark_trigger(account_id, changed)
            elif self._on_trigger is not None:
                self._on_trigger(account_id)
        except Exception as exc:
            if self._logger is not None and _mcb_log_utils is not None:
                _mcb_log_utils.log_event(
                    self._logger,
                    logging.WARNING,
                    "mipush_trigger_callback_error",
                    account_id=account_id,
                    exc_type=type(exc).__name__,
                )

    def reconcile(self, desired_accounts: dict[str, dict[str, Any]]) -> None:
        """Ensure active listeners match desired_accounts. Stops listeners outside lock."""
        to_stop: list[Any] = []
        timers_to_cancel: list[threading.Timer] = []

        with self._lock:
            if self._closed:
                return
            # Stop removed listeners
            for aid in list(self._entries.keys()):
                if aid not in desired_accounts:
                    entry = self._entries.pop(aid)
                    to_stop.append(entry["listener"])
                    t = self._timers.pop(aid, None)
                    self._first_event_mono.pop(aid, None)
                    self._pending_watermarks.pop(aid, None)
                    self._timer_gens[aid] = self._timer_gens.get(aid, 0) + 1
                    if t is not None:
                        timers_to_cancel.append(t)

            # Start missing or stale-generation listeners
            for aid, spec in desired_accounts.items():
                want_gen = int(spec.get("session_gen") or 0)
                existing = self._entries.get(aid)
                if existing is not None:
                    listener = existing["listener"]
                    snap_status = str((listener.snapshot() or {}).get("status") or "")
                    same_gen = int(existing["session_gen"]) == want_gen
                    alive = bool(listener.is_alive())
                    if same_gen and (alive or snap_status == "auth_expired"):
                        if spec.get("watched_watermarks") is not None and hasattr(
                            listener, "set_watched_watermarks"
                        ):
                            listener.set_watched_watermarks(spec["watched_watermarks"])
                        continue
                    to_stop.append(listener)
                    self._entries.pop(aid, None)
                    t = self._timers.pop(aid, None)
                    self._first_event_mono.pop(aid, None)
                    self._pending_watermarks.pop(aid, None)
                    self._timer_gens[aid] = self._timer_gens.get(aid, 0) + 1
                    if t is not None:
                        timers_to_cancel.append(t)
                token = object()
                new_listener = self._create_listener(aid, spec, token)
                try:
                    new_listener.start()
                except Exception as exc:
                    if self._logger is not None and _mcb_log_utils is not None:
                        _mcb_log_utils.log_event(
                            self._logger,
                            logging.WARNING,
                            "mipush_listener_start_error",
                            account_id=aid,
                            exc_type=type(exc).__name__,
                        )
                    continue
                self._entries[aid] = {"listener": new_listener, "session_gen": want_gen, "token": token}

        for t in timers_to_cancel:
            t.cancel()
        for listener in to_stop:
            try:
                listener.stop()
            except Exception:
                pass

    def status_for(self, account_id: str) -> dict[str, Any]:
        with self._lock:
            entry = self._entries.get(account_id)
            listener = entry["listener"] if entry is not None else None
        if listener is None:
            return {"status": "disabled", "lastEventAt": None}
        snap = listener.snapshot() or {}
        return {
            "status": str(snap.get("status") or "disabled"),
            "lastEventAt": snap.get("lastEventAt"),
        }

    def close(self, timeout: float | None = None) -> None:
        deadline = None if timeout is None else time.monotonic() + max(0.0, float(timeout))
        with self._lock:
            self._closed = True
            timers = list(self._timers.values())
            self._timers.clear()
            self._first_event_mono.clear()
            self._pending_watermarks.clear()
            listeners = [e["listener"] for e in self._entries.values()]
            self._entries.clear()
        for t in timers:
            t.cancel()
        for listener in listeners:
            try:
                if deadline is None:
                    listener.stop()
                else:
                    listener.stop(timeout=min(3.0, max(0.0, deadline - time.monotonic())))
            except Exception:
                pass

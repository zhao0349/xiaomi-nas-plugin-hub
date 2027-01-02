"""Zero-dependency ONVIF WS-Discovery, bounded RFC1918 IP scanner, and Profile S SOAP resolver."""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import http.client
import ipaddress
import re
import secrets
import socket
import ssl
import time
from urllib.parse import unquote, urlsplit, urlunsplit
import uuid
import xml.etree.ElementTree as ET

from hub.security import SecurityBoundaryError
from .rtsp import _invalid, _resolved_host, _text


WS_DISCOVERY_MCAST_ADDR = "239.255.255.250"
WS_DISCOVERY_PORT = 3702
DEFAULT_ONVIF_PORTS = (80, 8000, 8080, 8899, 2020, 5000)
MAX_RANGE_HOSTS = 254
MAX_SCAN_PORTS = 8
MAX_SCAN_WORKERS = 16
MAX_SOAP_RESPONSE_BYTES = 512 * 1024
DEFAULT_DISCOVERY_TIMEOUT_SEC = 2.0
DEFAULT_RANGE_HOST_TIMEOUT_SEC = 0.6
DEFAULT_SOAP_TIMEOUT_SEC = 5.0

RFC1918_NETWORKS = (
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
)

_MEDIA_V1_NS = "http://www.onvif.org/ver10/media/wsdl"
_MEDIA_V2_NS = "http://www.onvif.org/ver20/media/wsdl"


def _is_rfc1918_ipv4(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    mapped = getattr(ip, "ipv4_mapped", None) or ip
    if not isinstance(mapped, ipaddress.IPv4Address):
        return False
    if (
        mapped.is_loopback
        or mapped.is_link_local
        or mapped.is_unspecified
        or mapped.is_multicast
        or str(mapped) == "255.255.255.255"
    ):
        return False
    return any(mapped in net for net in RFC1918_NETWORKS)


def validate_onvif_target_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> str:
    """Enforce RFC1918-only unicast IPv4 target policy matching NVR SSRF boundaries."""
    mapped = getattr(ip, "ipv4_mapped", None) or ip
    if (
        mapped.is_loopback
        or mapped.is_link_local
        or mapped.is_unspecified
        or mapped.is_multicast
        or str(mapped) == "255.255.255.255"
    ):
        raise SecurityBoundaryError(
            "RTSP_HOST_DENIED",
            "禁止扫描或连接回环、链路本地、广播或非单播地址",
            403,
        )
    if not _is_rfc1918_ipv4(mapped):
        raise SecurityBoundaryError(
            "RTSP_HOST_DENIED",
            "仅允许扫描或连接局域网 RFC1918 私有 IPv4 地址（10/8、172.16/12、192.168/16）",
            403,
        )
    return str(mapped)


def validate_onvif_endpoint_url(raw_url: str) -> dict:
    """Validate an ONVIF HTTP/HTTPS service endpoint against SSRF and RFC1918 rules."""
    cleaned = _text(raw_url, 2048).strip()
    try:
        parsed = urlsplit(cleaned)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.fragment
            or "\\" in cleaned
            or any(c.isspace() for c in cleaned)
            or "%" in parsed.hostname
            or parsed.port == 0
        ):
            raise ValueError
    except ValueError:
        raise _invalid("请输入有效的 ONVIF HTTP 或 HTTPS 服务地址") from None

    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    resolved_str = _resolved_host(parsed.hostname, port)
    resolved_ip = validate_onvif_target_ip(ipaddress.ip_address(resolved_str))
    host_display = parsed.hostname
    authority = f"{host_display}:{port}" if parsed.port is not None else host_display
    path = parsed.path or "/onvif/device_service"
    normalized_url = urlunsplit((parsed.scheme, authority, path, parsed.query, ""))
    path_and_query = f"{path}?{parsed.query}" if parsed.query else path
    return {
        "url": normalized_url,
        "scheme": parsed.scheme,
        "hostname": host_display,
        "ip": resolved_ip,
        "port": port,
        "path": path_and_query,
    }


def parse_rfc1918_ip_range(raw_range: str, *, max_hosts: int = MAX_RANGE_HOSTS) -> list[str]:
    """Parse and validate a bounded RFC1918 IPv4 range before sending any packets.

    Supported formats:
    - Single IP: `192.168.31.120`
    - CIDR: `192.168.31.0/24`
    - Full hyphen range: `192.168.31.100-192.168.31.150`
    - Short end-octet range: `192.168.31.100-150`
    """
    text = _text(raw_range, 128).strip()
    if not text:
        raise _invalid("请输入有效的局域网 IPv4 地址或网段")

    if "/" in text:
        try:
            network = ipaddress.IPv4Network(text, strict=False)
        except ValueError:
            raise _invalid("IP 网段格式无效，例如 192.168.31.0/24 或 192.168.31.100-150") from None
        # Validate network/broadcast bounds first so public/loopback/link-local ranges always return 403.
        validate_onvif_target_ip(network.network_address)
        validate_onvif_target_ip(network.broadcast_address)
        host_count = network.num_addresses if network.prefixlen >= 31 else max(0, network.num_addresses - 2)
        if host_count < 1:
            raise _invalid("该网段不包含可扫描的主机地址")
        if host_count > max_hosts:
            raise SecurityBoundaryError(
                "ONVIF_RANGE_TOO_LARGE",
                f"单次 IP 段扫描最多支持 {max_hosts} 个主机（当前为 {host_count} 个），请缩小范围",
                400,
            )
        hosts = list(network) if network.prefixlen >= 31 else list(network.hosts())
        return [validate_onvif_target_ip(ip) for ip in hosts]

    if "-" in text:
        parts = [part.strip() for part in text.split("-", 1)]
        if len(parts) != 2 or not parts[0] or not parts[1]:
            raise _invalid("IP 范围格式无效，例如 192.168.31.100-150 或 192.168.31.100-192.168.31.150")
        try:
            start_ip = ipaddress.IPv4Address(parts[0])
        except ValueError:
            raise _invalid("起始 IPv4 地址无效") from None
        if "." not in parts[1] and parts[1].isdigit():
            last_octet = int(parts[1])
            if not 0 <= last_octet <= 255:
                raise _invalid("结束主机号必须在 0 至 255 之间")
            prefix = ".".join(parts[0].split(".")[:3])
            end_ip = ipaddress.IPv4Address(f"{prefix}.{last_octet}")
        else:
            try:
                end_ip = ipaddress.IPv4Address(parts[1])
            except ValueError:
                raise _invalid("结束 IPv4 地址无效") from None

        validate_onvif_target_ip(start_ip)
        validate_onvif_target_ip(end_ip)
        start_int, end_int = int(start_ip), int(end_ip)
        if end_int < start_int:
            raise _invalid("结束 IP 地址不能小于起始 IP 地址")
        count = end_int - start_int + 1
        if count > max_hosts:
            raise SecurityBoundaryError(
                "ONVIF_RANGE_TOO_LARGE",
                f"单次 IP 段扫描最多支持 {max_hosts} 个主机（当前为 {count} 个），请缩小范围",
                400,
            )
        result = []
        for value in range(start_int, end_int + 1):
            result.append(validate_onvif_target_ip(ipaddress.IPv4Address(value)))
        return result

    try:
        single = ipaddress.IPv4Address(text)
    except ValueError:
        raise _invalid("IP 地址格式无效，请输入私有 IPv4 地址、范围或 CIDR 网段") from None
    return [validate_onvif_target_ip(single)]


def _validate_ports(raw_ports) -> tuple[int, ...]:
    if raw_ports is None:
        return DEFAULT_ONVIF_PORTS
    if not isinstance(raw_ports, list) or not raw_ports or len(raw_ports) > MAX_SCAN_PORTS:
        raise _invalid(f"扫描端口列表须包含 1 至 {MAX_SCAN_PORTS} 个有效端口")
    ports: list[int] = []
    for item in raw_ports:
        if type(item) is not int or not 1 <= item <= 65535:
            raise _invalid("端口号必须为 1 至 65535 的整数")
        if item not in ports:
            ports.append(item)
    return tuple(ports)


def _validate_timeout(raw_timeout, *, default: float, minimum: float = 0.3, maximum: float = 5.0) -> float:
    if raw_timeout is None:
        return default
    if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)):
        raise _invalid("超时时间必须为数字")
    val = float(raw_timeout)
    if not minimum <= val <= maximum:
        raise _invalid(f"超时时间须在 {minimum} 至 {maximum} 秒之间")
    return val


def _local_name(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1]
    return tag


def _parse_xml_safe(raw: bytes) -> ET.Element:
    if len(raw) > MAX_SOAP_RESPONSE_BYTES:
        raise ValueError("XML payload exceeds maximum allowed size")
    head = raw[:4096].upper()
    if b"<!DOCTYPE" in head or b"<!ENTITY" in head:
        raise ValueError("XML DTD/ENTITY declarations are not permitted")
    return ET.fromstring(raw)


def _xml_escape(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def _parse_onvif_scopes(scopes_text: str) -> dict[str, str]:
    meta: dict[str, str] = {}
    for token in scopes_text.split():
        parsed = urlsplit(token)
        if parsed.scheme.lower() != "onvif" or (parsed.hostname or "").lower() != "www.onvif.org":
            continue
        remainder = parsed.path.lstrip("/")
        if "/" not in remainder:
            continue
        kind, raw_val = remainder.split("/", 1)
        val = unquote(raw_val).strip()
        if not val:
            continue
        key = kind.lower()
        if key == "name" and "name" not in meta:
            meta["name"] = val
        elif key == "hardware" and "hardware" not in meta:
            meta["hardware"] = val
        elif key in ("manufacturer", "mfr") and "manufacturer" not in meta:
            meta["manufacturer"] = val
        elif key == "location" and "location" not in meta:
            meta["location"] = val
    return meta


def parse_ws_discovery_response(raw_xml: bytes) -> list[dict]:
    """Parse a WS-Discovery ProbeMatches XML datagram into safe ONVIF device entries."""
    try:
        root = _parse_xml_safe(raw_xml)
    except (ET.ParseError, ValueError):
        return []

    devices: list[dict] = []
    for elem in root.iter():
        if _local_name(elem.tag) != "ProbeMatch":
            continue
        epr_addr = ""
        xaddrs_text = ""
        scopes_text = ""
        types_text = ""
        for child in elem.iter():
            name = _local_name(child.tag)
            text = (child.text or "").strip()
            if not text:
                continue
            if name == "Address" and not epr_addr:
                epr_addr = text
            elif name == "XAddrs" and not xaddrs_text:
                xaddrs_text = text
            elif name == "Scopes" and not scopes_text:
                scopes_text = text
            elif name == "Types" and not types_text:
                types_text = text

        if not xaddrs_text:
            continue
        # Prefer http/https RFC1918 IPv4 endpoints from XAddrs.
        chosen = None
        for candidate in xaddrs_text.split():
            try:
                info = validate_onvif_endpoint_url(candidate)
            except SecurityBoundaryError:
                continue
            chosen = info
            if info["scheme"] == "http":
                break
        if chosen is None:
            continue

        scope_meta = _parse_onvif_scopes(scopes_text)
        model = scope_meta.get("hardware", "")
        manufacturer = scope_meta.get("manufacturer", "")
        name = scope_meta.get("name") or model or f"ONVIF {chosen['ip']}"
        devices.append({
            "id": epr_addr or chosen["url"],
            "ip": chosen["ip"],
            "port": chosen["port"],
            "xaddr": chosen["url"],
            "name": name[:80],
            "manufacturer": manufacturer[:80],
            "model": model[:80],
            "hardware": model[:80],
            "source": "ws-discovery",
        })
    return devices


def build_ws_discovery_probe(message_id: str | None = None) -> bytes:
    msg_id = message_id or f"urn:uuid:{uuid.uuid4()}"
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<e:Envelope xmlns:e="http://www.w3.org/2003/05/soap-envelope" '
        'xmlns:w="http://schemas.xmlsoap.org/ws/2004/08/addressing" '
        'xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery" '
        'xmlns:dn="http://www.onvif.org/ver10/network/wsdl">'
        "<e:Header>"
        f"<w:MessageID>{msg_id}</w:MessageID>"
        "<w:To e:mustUnderstand=\"true\">urn:schemas-xmlsoap-org:ws:2005:04:discovery</w:To>"
        "<w:Action a:mustUnderstand=\"true\" "
        'xmlns:a="http://www.w3.org/2003/05/soap-envelope">'
        "http://schemas.xmlsoap.org/ws/2005/04/discovery/Probe</w:Action>"
        "</e:Header>"
        "<e:Body>"
        "<d:Probe>"
        "<d:Types>dn:NetworkVideoTransmitter</d:Types>"
        "</d:Probe>"
        "</e:Body>"
        "</e:Envelope>"
    )
    return xml.encode("utf-8")


def discover_ws_discovery(*, timeout_sec: float = DEFAULT_DISCOVERY_TIMEOUT_SEC) -> list[dict]:
    """Send UDP multicast WS-Discovery probe to 239.255.255.250:3702 and collect ONVIF responses."""
    probe = build_ws_discovery_probe()
    found: dict[tuple[str, int], dict] = {}
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    except OSError:
        return []
    try:
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        sock.settimeout(min(0.4, timeout_sec))
        try:
            sock.sendto(probe, (WS_DISCOVERY_MCAST_ADDR, WS_DISCOVERY_PORT))
        except OSError:
            return []
        deadline = time.monotonic() + timeout_sec
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            sock.settimeout(min(0.4, remaining))
            try:
                data, _addr = sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                break
            for device in parse_ws_discovery_response(data):
                key = (device["ip"], device["port"])
                if key not in found:
                    found[key] = device
    finally:
        sock.close()
    return sorted(found.values(), key=lambda d: (ipaddress.IPv4Address(d["ip"]), d["port"]))


def _onvif_protocol_digest(algorithm: str, data: bytes) -> bytes:
    """Compute a wire-protocol digest mandated by ONVIF WS-Security (SHA-1) or RFC 2617/7616 HTTP Digest.

    These digests are ephemeral challenge-response tokens required by LAN IP cameras and are never used for password storage.
    """
    alg = algorithm.lower().replace("-", "")
    if alg not in ("sha1", "md5", "sha256"):
        raise ValueError(f"Unsupported ONVIF protocol digest algorithm: {algorithm}")
    return hashlib.new(alg, data).digest()


def build_wsse_header(username: str, password: str, *, now_utc: datetime | None = None,
                      raw_nonce: bytes | None = None) -> str:
    """Build ONVIF WS-Security UsernameToken PasswordDigest SOAP header."""
    if not username:
        return ""
    nonce_bytes = raw_nonce if raw_nonce is not None else secrets.token_bytes(16)
    created_dt = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    created = created_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    digest_bytes = _onvif_protocol_digest("sha1", nonce_bytes + created.encode("utf-8") + password.encode("utf-8"))
    password_digest = base64.b64encode(digest_bytes).decode("ascii")
    nonce_b64 = base64.b64encode(nonce_bytes).decode("ascii")
    return (
        '<wsse:Security s:mustUnderstand="1" '
        'xmlns:wsse="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd" '
        'xmlns:wsu="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd">'
        "<wsse:UsernameToken>"
        f"<wsse:Username>{_xml_escape(username)}</wsse:Username>"
        '<wsse:Password Type="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordDigest">'
        f"{password_digest}</wsse:Password>"
        '<wsse:Nonce EncodingType="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-soap-message-security-1.0#Base64Binary">'
        f"{nonce_b64}</wsse:Nonce>"
        f"<wsu:Created>{created}</wsu:Created>"
        "</wsse:UsernameToken>"
        "</wsse:Security>"
    )


def _soap_envelope(body_xml: str, *, username: str = "", password: str = "",
                   now_utc: datetime | None = None) -> bytes:
    header_inner = build_wsse_header(username, password, now_utc=now_utc) if username else ""
    header = f"<s:Header>{header_inner}</s:Header>" if header_inner else ""
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" '
        'xmlns:tds="http://www.onvif.org/ver10/device/wsdl" '
        'xmlns:trt="http://www.onvif.org/ver10/media/wsdl" '
        'xmlns:tr2="http://www.onvif.org/ver20/media/wsdl" '
        'xmlns:tt="http://www.onvif.org/ver10/schema">'
        f"{header}"
        f"<s:Body>{body_xml}</s:Body>"
        "</s:Envelope>"
    )
    return xml.encode("utf-8")


def _parse_digest_challenge(header_val: str) -> dict[str, str] | None:
    if not header_val or "digest" not in header_val.lower():
        return None
    idx = header_val.lower().find("digest ")
    if idx < 0:
        return None
    rest = header_val[idx + 7:]
    params: dict[str, str] = {}
    for match in re.finditer(r'([A-Za-z0-9_-]+)\s*=\s*(?:"([^"]*)"|([^,\s]*))', rest):
        key = match.group(1).lower()
        val = match.group(2) if match.group(2) is not None else match.group(3)
        params[key] = val
    if "realm" not in params or "nonce" not in params:
        return None
    return params


def build_http_digest_authorization(
    *,
    method: str,
    uri: str,
    username: str,
    password: str,
    challenge: dict[str, str],
    cnonce: str | None = None,
    nc: str = "00000001",
) -> str:
    """Compute RFC 2617 / RFC 7616 HTTP Digest Authorization header value."""
    realm = challenge["realm"]
    nonce = challenge["nonce"]
    algorithm = challenge.get("algorithm", "MD5").upper()
    digest_alg = "sha256" if algorithm in ("SHA-256", "SHA256") else "md5"

    def h(data: str) -> str:
        return _onvif_protocol_digest(digest_alg, data.encode("utf-8")).hex()

    ha1 = h(f"{username}:{realm}:{password}")
    ha2 = h(f"{method}:{uri}")
    qop_raw = challenge.get("qop", "")
    qop_tokens = [tok.strip().lower() for tok in qop_raw.split(",") if tok.strip()]
    use_qop = "auth" if "auth" in qop_tokens else ""
    client_nonce = cnonce or secrets.token_hex(8)
    if use_qop:
        response = h(f"{ha1}:{nonce}:{nc}:{client_nonce}:{use_qop}:{ha2}")
    else:
        response = h(f"{ha1}:{nonce}:{ha2}")

    parts = [
        f'username="{username}"',
        f'realm="{realm}"',
        f'nonce="{nonce}"',
        f'uri="{uri}"',
        f'response="{response}"',
    ]
    if "algorithm" in challenge:
        parts.append(f'algorithm={challenge["algorithm"]}')
    if "opaque" in challenge:
        parts.append(f'opaque="{challenge["opaque"]}"')
    if use_qop:
        parts.append(f"qop={use_qop}")
        parts.append(f"nc={nc}")
        parts.append(f'cnonce="{client_nonce}"')
    return "Digest " + ", ".join(parts)


def _http_post_pinned(endpoint: dict, payload: bytes, headers: dict[str, str], timeout_sec: float) -> tuple[int, dict[str, str], bytes]:
    host_header = f"{endpoint['hostname']}:{endpoint['port']}"
    req_headers = {"Host": host_header, **headers}
    if endpoint["scheme"] == "https":
        ctx = ssl.create_default_context()
        # Local LAN cameras almost always use self-signed certificates.
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        conn: http.client.HTTPConnection = http.client.HTTPSConnection(
            endpoint["ip"], endpoint["port"], timeout=timeout_sec, context=ctx
        )
    else:
        conn = http.client.HTTPConnection(endpoint["ip"], endpoint["port"], timeout=timeout_sec)
    try:
        conn.request("POST", endpoint["path"], body=payload, headers=req_headers)
        resp = conn.getresponse()
        body = resp.read(MAX_SOAP_RESPONSE_BYTES + 1)
        if len(body) > MAX_SOAP_RESPONSE_BYTES:
            raise SecurityBoundaryError("ONVIF_RESPONSE_TOO_LARGE", "摄像机 ONVIF 响应体过大", 502)
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, body
    finally:
        conn.close()


def _is_soap_auth_fault(root: ET.Element) -> bool:
    for elem in root.iter():
        if _local_name(elem.tag) == "Fault":
            fault_text = " ".join(t.strip() for t in elem.itertext() if t and t.strip()).lower()
            for marker in ("notauthorized", "failedauthentication", "unauthorized", "invalidsecurity"):
                if marker in fault_text:
                    return True
    return False


def _has_soap_fault(root: ET.Element) -> str | None:
    for elem in root.iter():
        if _local_name(elem.tag) == "Fault":
            texts = [t.strip() for t in elem.itertext() if t and t.strip()]
            return " ".join(texts)[:200] if texts else "SOAP Fault"
    return None


def _soap_call(
    endpoint: dict,
    body_xml: str,
    *,
    action: str = "",
    username: str = "",
    password: str = "",
    now_utc: datetime | None = None,
    timeout_sec: float = DEFAULT_SOAP_TIMEOUT_SEC,
) -> ET.Element:
    payload = _soap_envelope(body_xml, username=username, password=password, now_utc=now_utc)
    content_type = f'application/soap+xml; charset=utf-8; action="{action}"' if action else "application/soap+xml; charset=utf-8"
    headers = {
        "Content-Type": content_type,
        "Content-Length": str(len(payload)),
        "Connection": "close",
    }
    try:
        status, resp_headers, resp_body = _http_post_pinned(endpoint, payload, headers, timeout_sec)
    except (OSError, http.client.HTTPException) as exc:
        raise SecurityBoundaryError("ONVIF_UNREACHABLE", f"无法连接 ONVIF 设备（{endpoint['ip']}:{endpoint['port']}）", 502) from exc

    # HTTP Digest fallback on 401 when credentials were provided.
    if status == 401 and username:
        challenge = _parse_digest_challenge(resp_headers.get("www-authenticate", ""))
        if challenge:
            auth_header = build_http_digest_authorization(
                method="POST",
                uri=endpoint["path"],
                username=username,
                password=password,
                challenge=challenge,
            )
            retry_headers = {**headers, "Authorization": auth_header}
            try:
                status, resp_headers, resp_body = _http_post_pinned(endpoint, payload, retry_headers, timeout_sec)
            except (OSError, http.client.HTTPException) as exc:
                raise SecurityBoundaryError("ONVIF_UNREACHABLE", f"无法连接 ONVIF 设备（{endpoint['ip']}:{endpoint['port']}）", 502) from exc

    if status == 401:
        raise SecurityBoundaryError(
            "ONVIF_AUTH_FAILED",
            "摄像机认证失败，请检查 ONVIF 用户名或密码是否正确",
            401,
        )

    try:
        root = _parse_xml_safe(resp_body)
    except (ET.ParseError, ValueError):
        if status >= 400:
            raise SecurityBoundaryError(
                "ONVIF_REQUEST_FAILED",
                f"摄像机 ONVIF 接口返回 HTTP {status}",
                502,
            ) from None
        raise SecurityBoundaryError("ONVIF_INVALID_RESPONSE", "摄像机返回的 ONVIF XML 无法解析", 502) from None

    if _is_soap_auth_fault(root):
        raise SecurityBoundaryError(
            "ONVIF_AUTH_FAILED",
            "摄像机认证失败，请检查 ONVIF 用户名或密码是否正确",
            401,
        )
    fault = _has_soap_fault(root)
    if fault or status >= 400:
        raise SecurityBoundaryError(
            "ONVIF_REQUEST_FAILED",
            f"摄像机 ONVIF 请求失败：{fault or f'HTTP {status}'}",
            502,
        )
    return root

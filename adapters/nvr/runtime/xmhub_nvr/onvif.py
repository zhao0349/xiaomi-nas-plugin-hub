"""ONVIF camera discovery orchestration and Profile S/T RTSP stream resolution."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import http.client
import ipaddress
from urllib.parse import urlunsplit
import xml.etree.ElementTree as ET

from hub.security import SecurityBoundaryError
from .onvif_transport import (
    DEFAULT_DISCOVERY_TIMEOUT_SEC,
    DEFAULT_ONVIF_PORTS,
    DEFAULT_RANGE_HOST_TIMEOUT_SEC,
    MAX_RANGE_HOSTS,
    MAX_SCAN_WORKERS,
    _MEDIA_V1_NS,
    _MEDIA_V2_NS,
    _http_post_pinned,
    _local_name,
    _soap_call,
    _soap_envelope,
    _validate_ports,
    _validate_timeout,
    _xml_escape,
    discover_ws_discovery,
    parse_rfc1918_ip_range,
    validate_onvif_endpoint_url,
)
from .rtsp import _invalid, _resolved_host, _rtsp_port, _split_rtsp, _text


def _probe_single_ip_for_onvif(ip_str: str, ports: tuple[int, ...], timeout_sec: float) -> dict | None:
    body = "<tds:GetSystemDateAndTime/>"
    payload = _soap_envelope(body)
    headers = {
        "Content-Type": 'application/soap+xml; charset=utf-8; action="http://www.onvif.org/ver10/device/wsdl/GetSystemDateAndTime"',
        "Content-Length": str(len(payload)),
        "Connection": "close",
    }
    for port in ports:
        endpoint = {
            "url": f"http://{ip_str}:{port}/onvif/device_service",
            "scheme": "http",
            "hostname": ip_str,
            "ip": ip_str,
            "port": port,
            "path": "/onvif/device_service",
        }
        try:
            status, _resp_headers, resp_body = _http_post_pinned(endpoint, payload, headers, timeout_sec)
        except (OSError, http.client.HTTPException, SecurityBoundaryError):
            continue
        if status in (200, 401, 500):
            # Confirm response looks like ONVIF SOAP (or HTTP 401 Digest/Basic on /onvif/device_service).
            snippet = resp_body[:2048].lower()
            is_soap = b"envelope" in snippet and (b"onvif" in snippet or b"soap" in snippet)
            if is_soap or (status == 401 and b"unauthorized" in snippet):
                return {
                    "id": endpoint["url"],
                    "ip": ip_str,
                    "port": port,
                    "xaddr": endpoint["url"],
                    "name": f"ONVIF {ip_str}",
                    "manufacturer": "",
                    "model": "",
                    "hardware": "",
                    "source": "ip-scan",
                }
    return None


def scan_ip_range(
    ip_range: str,
    *,
    ports: tuple[int, ...] = DEFAULT_ONVIF_PORTS,
    timeout_sec: float = DEFAULT_RANGE_HOST_TIMEOUT_SEC,
) -> tuple[list[dict], int]:
    """Scan a bounded RFC1918 IPv4 range for ONVIF device_service endpoints."""
    hosts = parse_rfc1918_ip_range(ip_range, max_hosts=MAX_RANGE_HOSTS)
    found: list[dict] = []
    workers = min(MAX_SCAN_WORKERS, max(1, len(hosts)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_probe_single_ip_for_onvif, ip_str, ports, timeout_sec) for ip_str in hosts]
        for fut in as_completed(futures):
            try:
                device = fut.result()
            except Exception:
                device = None
            if device is not None:
                found.append(device)
    found.sort(key=lambda d: (ipaddress.IPv4Address(d["ip"]), d["port"]))
    return found, len(hosts)


def _annotate_existing_cameras(devices: list[dict], existing_hosts: dict[str, dict[str, str]]) -> list[dict]:
    annotated: list[dict] = []
    for dev in devices:
        item = dict(dev)
        match = existing_hosts.get(item["ip"])
        if match:
            item["alreadyAdded"] = True
            item["existingCameraId"] = match["id"]
            item["existingCameraName"] = match["name"]
        else:
            item["alreadyAdded"] = False
            item["existingCameraId"] = None
            item["existingCameraName"] = None
        annotated.append(item)
    return annotated


def discover_cameras(payload: dict, *, existing_hosts: dict[str, dict[str, str]] | None = None) -> dict:
    """Handle POST /api/cameras/discover for LAN WS-Discovery and/or bounded RFC1918 IP range scan."""
    mode = payload.get("mode", "lan")
    if mode not in ("lan", "range", "auto"):
        raise _invalid("发现模式须为 lan、range 或 auto")
    raw_range = payload.get("ipRange")
    if raw_range is not None and not isinstance(raw_range, str):
        raise _invalid("IP 段参数必须为字符串")
    ports = _validate_ports(payload.get("ports"))
    timeout_sec = _validate_timeout(
        payload.get("timeoutSec"),
        default=DEFAULT_DISCOVERY_TIMEOUT_SEC if mode != "range" else DEFAULT_RANGE_HOST_TIMEOUT_SEC,
    )

    # Validate IP range eagerly BEFORE any network packets are sent.
    validated_range: str | None = None
    if mode == "range":
        if not raw_range or not raw_range.strip():
            raise _invalid("请填写要扫描的局域网 IPv4 地址段")
        parse_rfc1918_ip_range(raw_range, max_hosts=MAX_RANGE_HOSTS)
        validated_range = raw_range.strip()
    elif raw_range and raw_range.strip():
        parse_rfc1918_ip_range(raw_range, max_hosts=MAX_RANGE_HOSTS)
        validated_range = raw_range.strip()

    merged: dict[tuple[str, int], dict] = {}
    scanned_hosts = 0
    if mode in ("lan", "auto"):
        for dev in discover_ws_discovery(timeout_sec=timeout_sec):
            merged[(dev["ip"], dev["port"])] = dev
    if mode == "range" or (mode == "auto" and not merged and validated_range):
        range_timeout = min(timeout_sec, 1.5)
        range_devices, scanned_hosts = scan_ip_range(validated_range or "", ports=ports, timeout_sec=range_timeout)
        for dev in range_devices:
            key = (dev["ip"], dev["port"])
            if key not in merged:
                merged[key] = dev

    ordered = sorted(merged.values(), key=lambda d: (ipaddress.IPv4Address(d["ip"]), d["port"]))
    devices = _annotate_existing_cameras(ordered, existing_hosts or {})
    return {
        "mode": mode,
        "scannedHosts": scanned_hosts,
        "devices": devices,
    }


def _find_child_text(root: ET.Element, *names: str) -> str:
    wanted = set(names)
    for elem in root.iter():
        if _local_name(elem.tag) in wanted and elem.text and elem.text.strip():
            return elem.text.strip()
    return ""


def _parse_system_utc_time(root: ET.Element) -> datetime | None:
    utc_elem = None
    for elem in root.iter():
        if _local_name(elem.tag) == "UTCDateTime":
            utc_elem = elem
            break
    if utc_elem is None:
        return None
    try:
        year = int(_find_child_text(utc_elem, "Year"))
        month = int(_find_child_text(utc_elem, "Month"))
        day = int(_find_child_text(utc_elem, "Day"))
        hour = int(_find_child_text(utc_elem, "Hour"))
        minute = int(_find_child_text(utc_elem, "Minute"))
        second = int(_find_child_text(utc_elem, "Second"))
        return datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return None


def _parse_device_information(root: ET.Element) -> dict[str, str]:
    return {
        "manufacturer": _find_child_text(root, "Manufacturer")[:80],
        "model": _find_child_text(root, "Model")[:80],
        "firmwareVersion": _find_child_text(root, "FirmwareVersion")[:80],
        "serialNumber": _find_child_text(root, "SerialNumber")[:80],
        "hardwareId": _find_child_text(root, "HardwareId")[:80],
    }


def _parse_media_service_xaddr(root: ET.Element) -> tuple[str, str]:
    """Extract (media_xaddr, media_version) from GetServices or GetCapabilities XML."""
    v1_xaddr = ""
    v2_xaddr = ""
    for elem in root.iter():
        local = _local_name(elem.tag)
        if local == "Service":
            ns = _find_child_text(elem, "Namespace")
            xaddr = _find_child_text(elem, "XAddr")
            if ns == _MEDIA_V1_NS and xaddr and not v1_xaddr:
                v1_xaddr = xaddr
            elif ns == _MEDIA_V2_NS and xaddr and not v2_xaddr:
                v2_xaddr = xaddr
        elif local == "Media":
            xaddr = _find_child_text(elem, "XAddr")
            if xaddr and not v1_xaddr:
                v1_xaddr = xaddr
    if v1_xaddr:
        return v1_xaddr, "v1"
    if v2_xaddr:
        return v2_xaddr, "v2"
    return "", "v1"


def _parse_profiles(root: ET.Element) -> list[dict]:
    profiles: list[dict] = []
    for elem in root.iter():
        if _local_name(elem.tag) != "Profiles":
            continue
        token = (elem.attrib.get("token") or "").strip()
        if not token:
            continue
        name = ""
        video_codec = None
        width = None
        height = None
        fps = None
        bitrate = None
        for child in elem:
            cname = _local_name(child.tag)
            if cname == "Name" and child.text:
                name = child.text.strip()
            elif cname == "VideoEncoderConfiguration":
                enc = _find_child_text(child, "Encoding")
                if enc:
                    video_codec = enc.lower()
                w = _find_child_text(child, "Width")
                h = _find_child_text(child, "Height")
                fr = _find_child_text(child, "FrameRateLimit")
                br = _find_child_text(child, "BitrateLimit")
                try:
                    width = int(w) if w else None
                except ValueError:
                    pass
                try:
                    height = int(h) if h else None
                except ValueError:
                    pass
                try:
                    fps = float(fr) if fr else None
                except ValueError:
                    pass
                try:
                    bitrate = int(br) if br else None
                except ValueError:
                    pass
        profiles.append({
            "token": token,
            "name": name or token,
            "videoCodec": video_codec,
            "width": width,
            "height": height,
            "fps": fps,
            "bitrate": bitrate,
        })
    return profiles


def select_main_and_sub_profiles(profiles: list[dict]) -> tuple[dict | None, dict | None]:
    """Select main (highest resolution) and sub (lower resolution, preferring H.264) profiles."""
    if not profiles:
        return None, None

    def main_rank(p: dict) -> tuple[int, int, float]:
        area = (p.get("width") or 0) * (p.get("height") or 0)
        br = p.get("bitrate") or 0
        fps = p.get("fps") or 0.0
        return (area, br, fps)

    ordered = sorted(profiles, key=main_rank, reverse=True)
    main = ordered[0]
    if len(ordered) == 1:
        return main, None

    rest = [p for p in ordered[1:] if p["token"] != main["token"]]
    if not rest:
        return main, None

    def sub_rank(p: dict) -> tuple[int, int, int]:
        is_h264 = 1 if (p.get("videoCodec") or "").lower() in ("h264", "h.264") else 0
        area = (p.get("width") or 0) * (p.get("height") or 0)
        # Prefer H.264, then smaller non-zero resolution suitable for mobile/HEVC fallback.
        non_zero = 1 if area > 0 else 0
        return (is_h264, non_zero, -area)

    sub = max(rest, key=sub_rank)
    return main, sub


def _sanitize_resolved_rtsp_uri(raw_uri: str) -> str:
    """Validate resolved RTSP URI against SSRF rules and strip any embedded userinfo."""
    parts = _split_rtsp(raw_uri.strip())
    _resolved_host(parts.hostname, _rtsp_port(parts))
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    authority = f"{host}:{parts.port}" if parts.port is not None else host
    return urlunsplit((parts.scheme, authority, parts.path, parts.query, ""))


def _get_stream_uri(
    media_endpoint: dict,
    media_version: str,
    profile_token: str,
    *,
    username: str,
    password: str,
    now_utc: datetime,
) -> str:
    escaped_token = _xml_escape(profile_token)
    if media_version == "v2":
        body = (
            "<tr2:GetStreamUri>"
            "<tr2:Protocol>RTSP</tr2:Protocol>"
            f"<tr2:ProfileToken>{escaped_token}</tr2:ProfileToken>"
            "</tr2:GetStreamUri>"
        )
        action = "http://www.onvif.org/ver20/media/wsdl/GetStreamUri"
    else:
        body = (
            "<trt:GetStreamUri>"
            "<trt:StreamSetup>"
            "<tt:Stream>RTP-Unicast</tt:Stream>"
            "<tt:Transport><tt:Protocol>RTSP</tt:Protocol></tt:Transport>"
            "</trt:StreamSetup>"
            f"<trt:ProfileToken>{escaped_token}</trt:ProfileToken>"
            "</trt:GetStreamUri>"
        )
        action = "http://www.onvif.org/ver10/media/wsdl/GetStreamUri"
    root = _soap_call(
        media_endpoint,
        body,
        action=action,
        username=username,
        password=password,
        now_utc=now_utc,
    )
    uri = _find_child_text(root, "Uri")
    if not uri:
        raise SecurityBoundaryError("ONVIF_NO_STREAMS", "ONVIF 设备未返回有效的 RTSP 流地址", 502)
    return _sanitize_resolved_rtsp_uri(uri)


def resolve_onvif_camera(payload: dict) -> dict:
    """Resolve ONVIF Profile S device info and main/sub RTSP stream URIs."""
    raw_xaddr = payload.get("xaddr")
    if not isinstance(raw_xaddr, str) or not raw_xaddr.strip():
        raise _invalid("请提供有效的 ONVIF 设备服务地址")
    endpoint = validate_onvif_endpoint_url(raw_xaddr)

    username = _text(payload.get("username", ""), 256).strip()
    password = _text(payload.get("password", ""), 1024)
    if password and not username:
        raise _invalid("ONVIF 密码需要对应的用户名")

    # Step 0: Optional clock sync via unauthenticated GetSystemDateAndTime.
    now_utc = datetime.now(timezone.utc)
    try:
        dt_root = _soap_call(
            endpoint,
            "<tds:GetSystemDateAndTime/>",
            action="http://www.onvif.org/ver10/device/wsdl/GetSystemDateAndTime",
            timeout_sec=3.0,
        )
        cam_utc = _parse_system_utc_time(dt_root)
        if cam_utc is not None:
            offset = cam_utc - datetime.now(timezone.utc)
            now_utc = datetime.now(timezone.utc) + offset
    except SecurityBoundaryError as exc:
        if exc.code == "ONVIF_UNREACHABLE":
            raise
        # Ignore clock sync faults on cameras that restrict GetSystemDateAndTime.
        pass

    # Step 1: GetDeviceInformation.
    dev_root = _soap_call(
        endpoint,
        "<tds:GetDeviceInformation/>",
        action="http://www.onvif.org/ver10/device/wsdl/GetDeviceInformation",
        username=username,
        password=password,
        now_utc=now_utc,
    )
    info = _parse_device_information(dev_root)

    # Step 2: Locate Media service via GetCapabilities (fallback to GetServices).
    media_xaddr = ""
    media_version = "v1"
    try:
        cap_root = _soap_call(
            endpoint,
            "<tds:GetCapabilities><tds:Category>Media</tds:Category></tds:GetCapabilities>",
            action="http://www.onvif.org/ver10/device/wsdl/GetCapabilities",
            username=username,
            password=password,
            now_utc=now_utc,
        )
        media_xaddr, media_version = _parse_media_service_xaddr(cap_root)
    except SecurityBoundaryError as exc:
        if exc.code == "ONVIF_AUTH_FAILED":
            raise

    if not media_xaddr:
        svc_root = _soap_call(
            endpoint,
            "<tds:GetServices><tds:IncludeCapability>false</tds:IncludeCapability></tds:GetServices>",
            action="http://www.onvif.org/ver10/device/wsdl/GetServices",
            username=username,
            password=password,
            now_utc=now_utc,
        )
        media_xaddr, media_version = _parse_media_service_xaddr(svc_root)

    if media_xaddr:
        media_endpoint = validate_onvif_endpoint_url(media_xaddr)
    else:
        media_endpoint = endpoint

    # Step 3: GetProfiles.
    profiles_body = "<tr2:GetProfiles/>" if media_version == "v2" else "<trt:GetProfiles/>"
    profiles_action = (
        "http://www.onvif.org/ver20/media/wsdl/GetProfiles"
        if media_version == "v2"
        else "http://www.onvif.org/ver10/media/wsdl/GetProfiles"
    )
    prof_root = _soap_call(
        media_endpoint,
        profiles_body,
        action=profiles_action,
        username=username,
        password=password,
        now_utc=now_utc,
    )
    profiles = _parse_profiles(prof_root)
    main_profile, sub_profile = select_main_and_sub_profiles(profiles)
    if main_profile is None:
        raise SecurityBoundaryError("ONVIF_NO_STREAMS", "ONVIF 设备未提供可用的视频媒体配置（Profile）", 502)

    # Step 4: GetStreamUri for main and optional sub profiles.
    main_url = _get_stream_uri(
        media_endpoint,
        media_version,
        main_profile["token"],
        username=username,
        password=password,
        now_utc=now_utc,
    )
    sub_url = ""
    if sub_profile is not None:
        try:
            candidate_sub = _get_stream_uri(
                media_endpoint,
                media_version,
                sub_profile["token"],
                username=username,
                password=password,
                now_utc=now_utc,
            )
            if candidate_sub and candidate_sub != main_url:
                sub_url = candidate_sub
        except SecurityBoundaryError as exc:
            if exc.code in ("ONVIF_AUTH_FAILED", "RTSP_HOST_DENIED"):
                raise
            # Sub stream is optional; do not fail if secondary profile URI cannot be resolved.
            sub_url = ""

    name_parts = [p for p in (info["manufacturer"], info["model"]) if p]
    suggested_name = " ".join(name_parts)[:60] if name_parts else f"ONVIF {endpoint['ip']}"

    profile_summaries = []
    for p in profiles:
        role = None
        if p["token"] == main_profile["token"]:
            role = "main"
        elif sub_profile is not None and p["token"] == sub_profile["token"] and sub_url:
            role = "sub"
        profile_summaries.append({
            "token": p["token"],
            "name": p["name"],
            "videoCodec": p["videoCodec"],
            "width": p["width"],
            "height": p["height"],
            "fps": p["fps"],
            "role": role,
        })

    return {
        "device": {
            "ip": endpoint["ip"],
            "port": endpoint["port"],
            "xaddr": endpoint["url"],
            "manufacturer": info["manufacturer"],
            "model": info["model"],
            "firmwareVersion": info["firmwareVersion"],
            "serialNumber": info["serialNumber"],
            "suggestedName": suggested_name,
        },
        "mainUrl": main_url,
        "subUrl": sub_url,
        "profiles": profile_summaries,
    }

"""An IPv4 SSDP control point for native UPnP AVTransport speakers on the NAS LAN."""
from dataclasses import dataclass, replace
import hashlib
import http.client
import ipaddress
from pathlib import Path
import socket
import struct
import threading
import time
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree as ET

GROUP = ("239.255.255.250", 1900)
RENDERER = "urn:schemas-upnp-org:device:MediaRenderer:"
TRANSPORT = "urn:schemas-upnp-org:service:AVTransport:"
SOAP = "http://schemas.xmlsoap.org/soap/envelope/"
XML_LIMIT = 128 * 1024


class DlnaError(RuntimeError):
    pass


def _network(local_ip):
    # The interface that owns Songloft's LAN address also sets the SSDP peer boundary.
    import fcntl
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            for _, name in socket.if_nameindex():
                interface = struct.pack("256s", name.encode()[:15])
                try:
                    addr = fcntl.ioctl(sock, 0x8915, interface)[20:24]  # SIOCGIFADDR
                    if socket.inet_ntoa(addr) != local_ip:
                        continue
                    mask = fcntl.ioctl(sock, 0x891b, interface)[20:24]  # SIOCGIFNETMASK
                    return ipaddress.IPv4Network((local_ip, socket.inet_ntoa(mask)), strict=False)
                except OSError:
                    continue
    except (OSError, ValueError):
        pass
    raise DlnaError("无法确定 NAS 媒体地址所在的局域网，请检查地址设置")


def _endpoint(url, peer):
    parts = urlsplit(url)
    if (parts.scheme != "http" or parts.hostname != peer or parts.username is not None
            or parts.password is not None or parts.fragment):
        raise DlnaError("音箱公告的服务地址与实际设备不符")
    return parts.port or 80, (parts.path or "/") + ("?" + parts.query if parts.query else "")


def _xml_request(peer, local_ip, url, *, body=None, headers=None):
    port, path = _endpoint(url, peer)
    conn = http.client.HTTPConnection(peer, port, timeout=2.5, source_address=(local_ip, 0))
    try:
        conn.request("POST" if body is not None else "GET", path, body=body, headers=headers or {})
        response = conn.getresponse()
        data = response.read(XML_LIMIT + 1)
        if len(data) > XML_LIMIT or b"<!DOCTYPE" in data.upper():
            raise DlnaError("音箱返回了无效的 UPnP 文档")
        xml = ET.fromstring(data)
        if response.status != 200:
            detail = xml.findtext(".//{*}errorCode", str(response.status))
            raise DlnaError(f"音箱拒绝了本地播放请求（{detail[:12]}）")
        return xml
    except (ValueError, TypeError, OSError, ET.ParseError, http.client.HTTPException) as exc:
        raise DlnaError("无法读取音箱响应，请检查音箱是否在线并已启用 DLNA") from exc
    finally:
        conn.close()


def _seconds(value, default=0):
    try:
        hours, minutes, seconds = value.split(":")
        hours, minutes, seconds = int(hours), int(minutes), float(seconds)
        if hours >= 0 and 0 <= minutes < 60 and 0 <= seconds < 60:
            return hours * 3600 + minutes * 60 + int(seconds)
    except (ValueError, AttributeError, OverflowError):
        pass
    return default


@dataclass(frozen=True)
class Device:
    id: str
    name: str
    peer: str
    local_ip: str
    control: str
    service: str

    def renderer_mac(self):
        try:
            rows = Path("/proc/net/arp").read_text().splitlines()[1:]
        except OSError:
            return ""
        for row in rows:
            fields = row.split()
            if len(fields) != 6 or fields[0] != self.peer:
                continue
            try:
                flags = int(fields[2], 16)
            except ValueError:
                continue
            if not (flags & 2):
                continue
            mac = fields[3].replace(":", "").replace("-", "").lower()
            if (len(mac) == 12 and all(ch in "0123456789abcdef" for ch in mac)
                    and mac not in ("000000000000", "ffffffffffff")):
                return mac
        return ""

    def _soap(self, action, **args):
        envelope = ET.Element("s:Envelope", {"xmlns:s": SOAP,
                              "s:encodingStyle": "http://schemas.xmlsoap.org/soap/encoding/"})
        call = ET.SubElement(ET.SubElement(envelope, "s:Body"), "u:" + action, {"xmlns:u": self.service})
        ET.SubElement(call, "InstanceID").text = "0"
        for key, value in args.items():
            ET.SubElement(call, key).text = value
        xml = _xml_request(self.peer, self.local_ip, self.control, body=ET.tostring(envelope, encoding="utf-8"),
                           headers={"Content-Type": 'text/xml; charset="utf-8"',
                                    "SOAPAction": f'"{self.service}#{action}"'})
        response = xml.find(f".//{{{self.service}}}{action}Response")
        if response is None:
            raise DlnaError("音箱未确认本地播放请求")
        return {child.tag.split("}")[-1]: child.text or "" for child in response}

    def set_uri(self, url, title, mime):
        metadata = ET.Element("DIDL-Lite", {"xmlns": "urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/",
                              "xmlns:dc": "http://purl.org/dc/elements/1.1/",
                              "xmlns:upnp": "urn:schemas-upnp-org:metadata-1-0/upnp/"})
        item = ET.SubElement(metadata, "item", {"id": "1", "parentID": "0", "restricted": "1"})
        ET.SubElement(item, "dc:title").text = title
        ET.SubElement(item, "upnp:class").text = "object.item.audioItem.musicTrack"
        ET.SubElement(item, "res", {"protocolInfo": f"http-get:*:{mime}:*"}).text = url
        self._soap("SetAVTransportURI", CurrentURI=url, CurrentURIMetaData=ET.tostring(metadata, encoding="unicode"))

    def play(self):
        self._soap("Play", Speed="1")

    def pause(self):
        self._soap("Pause")

    def seek(self, seconds):
        hours, remainder = divmod(max(0, int(seconds)), 3600)
        minutes, seconds = divmod(remainder, 60)
        self._soap("Seek", Unit="REL_TIME", Target=f"{hours:02d}:{minutes:02d}:{seconds:02d}")

    def stop(self):
        self._soap("Stop")

    def state(self):
        transport = self._soap("GetTransportInfo")
        position = self._soap("GetPositionInfo")
        return {"state": transport.get("CurrentTransportState", "UNKNOWN"),
                "position": _seconds(position.get("RelTime"), None), "duration": _seconds(position.get("TrackDuration")),
                "uri": position.get("TrackURI", "")}


def _describe(local_ip, peer, location):
    root = _xml_request(peer, local_ip, location)
    base = urljoin(location, root.findtext("{*}URLBase", location))
    for node in root.findall(".//{*}device"):
        if not node.findtext("{*}deviceType", "").startswith(RENDERER):
            continue
        udn = node.findtext("{*}UDN", "").strip()
        if not udn:
            continue
        for entry in node.findall("./{*}serviceList/{*}service"):
            service = entry.findtext("{*}serviceType", "")
            control = entry.findtext("{*}controlURL", "")
            if not service.startswith(TRANSPORT) or not service[len(TRANSPORT):].isdigit() or not control:
                continue
            url = urljoin(base, control)
            _endpoint(url, peer)
            key = "dlna:" + hashlib.sha256(udn.encode()).hexdigest()[:32]
            yield Device(key, node.findtext("{*}friendlyName") or peer, peer, local_ip, url, service)


def _index_devices(candidates):
    by_id = {}
    for device in candidates:
        by_id.setdefault(device.id, {})[device.peer] = device
    devices = {}
    for peers in by_id.values():
        for device in peers.values():
            # Bind the public ID to the peer even when only one renderer has
            # this UDN. A stale request must not silently target a different
            # renderer after older peers leave discovery.
            name = f"{device.name} ({device.peer})" if len(peers) > 1 else device.name
            device = replace(device, id=f"{device.id}@{device.peer}", name=name)
            devices[device.id] = device
    return devices


class Controller:
    def __init__(self):
        self._devices = {}
        self._lock = threading.Lock()

    def discover(self, local_ip):
        subnet = _network(local_ip)
        locations = set()
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.bind((local_ip, 0))
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(local_ip))
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
                for target in (RENDERER + "1", TRANSPORT + "1"):
                    probe = ('M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\n'
                             f'MAN: "ssdp:discover"\r\nMX: 2\r\nST: {target}\r\n\r\n')
                    sock.sendto(probe.encode("ascii"), GROUP)
                end = time.monotonic() + 2.5
                while time.monotonic() < end and len(locations) < 32:
                    sock.settimeout(max(.001, end - time.monotonic()))
                    try:
                        data, (peer, _) = sock.recvfrom(8192)
                    except socket.timeout:
                        break
                    # MIoT can advertise virtual renderers on this NAS which drive
                    # Xiaomi Cloud. They cannot deliver offline playback.
                    if peer == local_ip or ipaddress.IPv4Address(peer) not in subnet:
                        continue
                    lines = data.decode("latin1").splitlines()
                    if not lines or not lines[0].startswith("HTTP/1.1 200"):
                        continue
                    headers = {key.lower(): value.strip() for key, sep, value in
                               (line.partition(":") for line in lines[1:]) if sep}
                    location = headers.get("location", "")
                    if location and headers.get("st") in (RENDERER + "1", TRANSPORT + "1"):
                        locations.add((peer, location))
        except OSError as exc:
            raise DlnaError("无法在 NAS 的局域网接口上搜索音箱") from exc
        candidates = []
        for peer, location in sorted(locations):
            try:
                candidates.extend(_describe(local_ip, peer, location))
            except (DlnaError, ValueError):
                continue  # A broken advertisement must not hide the other renderers.
        devices = _index_devices(candidates)
        with self._lock:
            self._devices = devices
        return sorted(devices.values(), key=lambda dev: (dev.name, dev.id))

    def get(self, device_id):
        with self._lock:
            device = self._devices.get(device_id)
        if device is None:
            raise DlnaError("未找到所选局域网音箱，请重新搜索")
        return device

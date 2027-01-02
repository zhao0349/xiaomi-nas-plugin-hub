"""Tests for zero-dependency ONVIF WS-Discovery, bounded RFC1918 scanner, and Profile S SOAP resolver."""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
import unittest
from unittest.mock import patch

from hub.security import SecurityBoundaryError
import tests._nvr_fixtures  # noqa: F401
from xmhub_nvr import onvif as nvr_onvif, onvif_transport as nvr_onvif_transport


SAMPLE_WS_DISCOVERY_RESPONSE = b"""<?xml version="1.0" encoding="UTF-8"?>
<e:Envelope xmlns:e="http://www.w3.org/2003/05/soap-envelope"
            xmlns:w="http://schemas.xmlsoap.org/ws/2004/08/addressing"
            xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery"
            xmlns:dn="http://www.onvif.org/ver10/network/wsdl">
  <e:Body>
    <d:ProbeMatches>
      <d:ProbeMatch>
        <w:EndpointReference><w:Address>urn:uuid:11111111-2222-3333-4444-555555555555</w:Address></w:EndpointReference>
        <d:Types>dn:NetworkVideoTransmitter</d:Types>
        <d:Scopes>onvif://www.onvif.org/name/Front%20Door onvif://www.onvif.org/hardware/IPC-T240H onvif://www.onvif.org/manufacturer/Acme</d:Scopes>
        <d:XAddrs>http://192.168.31.120:8000/onvif/device_service http://127.0.0.1:80/onvif/device_service</d:XAddrs>
      </d:ProbeMatch>
      <d:ProbeMatch>
        <w:EndpointReference><w:Address>urn:uuid:blocked-public</w:Address></w:EndpointReference>
        <d:Types>dn:NetworkVideoTransmitter</d:Types>
        <d:Scopes>onvif://www.onvif.org/name/PublicCam</d:Scopes>
        <d:XAddrs>http://8.8.8.8:80/onvif/device_service http://169.254.1.2:80/onvif/device_service</d:XAddrs>
      </d:ProbeMatch>
    </d:ProbeMatches>
  </e:Body>
</e:Envelope>
"""


class NvrOnvifTest(unittest.TestCase):
    def test_parse_rfc1918_ip_range_valid_formats_and_bounds(self):
        self.assertEqual(nvr_onvif.parse_rfc1918_ip_range("192.168.31.120"), ["192.168.31.120"])
        self.assertEqual(
            nvr_onvif.parse_rfc1918_ip_range("192.168.31.100-102"),
            ["192.168.31.100", "192.168.31.101", "192.168.31.102"],
        )
        self.assertEqual(
            nvr_onvif.parse_rfc1918_ip_range("10.0.1.5 - 10.0.1.7"),
            ["10.0.1.5", "10.0.1.6", "10.0.1.7"],
        )
        cidr_24 = nvr_onvif.parse_rfc1918_ip_range("172.16.5.0/24")
        self.assertEqual(len(cidr_24), 254)
        self.assertEqual(cidr_24[0], "172.16.5.1")
        self.assertEqual(cidr_24[-1], "172.16.5.254")

    def test_parse_rfc1918_ip_range_rejects_invalid_public_loopback_and_oversized_before_network(self):
        for bad_syntax in ("", "not-an-ip", "192.168.31.10-5", "192.168.31.10-300", "192.168.31.0/33"):
            with self.subTest(bad_syntax=bad_syntax), self.assertRaises(SecurityBoundaryError) as ctx:
                nvr_onvif.parse_rfc1918_ip_range(bad_syntax)
            self.assertEqual(ctx.exception.status, 400)

        for oversized in ("192.168.0.0/23", "10.0.0.0/16", "192.168.1.1-192.168.2.5"):
            with self.subTest(oversized=oversized), self.assertRaises(SecurityBoundaryError) as ctx:
                nvr_onvif.parse_rfc1918_ip_range(oversized)
            self.assertEqual(ctx.exception.status, 400)
            self.assertEqual(ctx.exception.code, "ONVIF_RANGE_TOO_LARGE")

        for forbidden in (
            "127.0.0.1",
            "127.0.0.1-127.0.0.5",
            "169.254.1.1-169.254.1.10",
            "0.0.0.0",
            "224.0.0.1",
            "255.255.255.255",
            "8.8.8.8",
            "8.8.8.0/28",
            "192.0.2.1-192.0.2.5",
            "172.32.0.1",
            "10.255.255.254-11.0.0.2",
        ):
            with self.subTest(forbidden=forbidden), self.assertRaises(SecurityBoundaryError) as ctx:
                nvr_onvif.parse_rfc1918_ip_range(forbidden)
            self.assertEqual(ctx.exception.status, 403)
            self.assertEqual(ctx.exception.code, "RTSP_HOST_DENIED")

    def test_discover_cameras_rejects_bad_range_without_opening_sockets(self):
        with patch.object(nvr_onvif, "discover_ws_discovery") as ws, patch.object(nvr_onvif, "scan_ip_range") as scan:
            with self.assertRaises(SecurityBoundaryError) as ctx:
                nvr_onvif.discover_cameras({"mode": "range", "ipRange": "8.8.8.0/28"})
            self.assertEqual(ctx.exception.status, 403)
            ws.assert_not_called()
            scan.assert_not_called()

            with self.assertRaises(SecurityBoundaryError) as ctx2:
                nvr_onvif.discover_cameras({"mode": "range", "ipRange": "192.168.0.0/22"})
            self.assertEqual(ctx2.exception.status, 400)
            ws.assert_not_called()
            scan.assert_not_called()

    def test_ws_discovery_parser_extracts_metadata_and_filters_unsafe_xaddrs(self):
        devices = nvr_onvif_transport.parse_ws_discovery_response(SAMPLE_WS_DISCOVERY_RESPONSE)
        self.assertEqual(len(devices), 1)
        dev = devices[0]
        self.assertEqual(dev["ip"], "192.168.31.120")
        self.assertEqual(dev["port"], 8000)
        self.assertEqual(dev["xaddr"], "http://192.168.31.120:8000/onvif/device_service")
        self.assertEqual(dev["name"], "Front Door")
        self.assertEqual(dev["manufacturer"], "Acme")
        self.assertEqual(dev["model"], "IPC-T240H")
        self.assertEqual(dev["source"], "ws-discovery")

    def test_wsse_password_digest_matches_onvif_specification(self):
        nonce = b"0123456789abcdef"
        dt = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
        header = nvr_onvif_transport.build_wsse_header("admin", "secret123", now_utc=dt, raw_nonce=nonce)
        expected_digest = base64.b64encode(
            hashlib.sha1(nonce + b"2026-12-01T12:00:00Z" + b"secret123").digest()
        ).decode("ascii")
        self.assertIn(expected_digest, header)
        self.assertIn(base64.b64encode(nonce).decode("ascii"), header)
        self.assertIn("<wsu:Created>2026-12-01T12:00:00Z</wsu:Created>", header)
        self.assertNotIn("secret123", header)

    def test_select_main_and_sub_profiles_prefers_highest_res_main_and_h264_sub(self):
        profiles = [
            {"token": "p_sub_h265", "name": "SubHEVC", "videoCodec": "h265", "width": 640, "height": 360, "fps": 15, "bitrate": 512},
            {"token": "p_main", "name": "Main", "videoCodec": "h265", "width": 2560, "height": 1440, "fps": 20, "bitrate": 4096},
            {"token": "p_sub_h264", "name": "SubH264", "videoCodec": "h264", "width": 704, "height": 480, "fps": 15, "bitrate": 768},
        ]
        main, sub = nvr_onvif.select_main_and_sub_profiles(profiles)
        self.assertEqual(main["token"], "p_main")
        self.assertEqual(sub["token"], "p_sub_h264")

    def test_resolve_onvif_camera_full_profile_s_flow_with_http_digest_fallback_and_auth_error(self):
        expected_user = "admin"
        expected_pass = "cam-pass-42"
        realm = "ONVIF-Test"
        nonce = "deadbeef1234"
        seen_actions: list[str] = []

        class MockOnvifHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length).decode("utf-8", "replace")
                if "GetSystemDateAndTime" in body:
                    seen_actions.append("GetSystemDateAndTime")
                    xml = (
                        '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" '
                        'xmlns:tds="http://www.onvif.org/ver10/device/wsdl" '
                        'xmlns:tt="http://www.onvif.org/ver10/schema">'
                        "<s:Body><tds:GetSystemDateAndTimeResponse><tds:SystemDateAndTime>"
                        "<tt:UTCDateTime><tt:Time><tt:Hour>12</tt:Hour><tt:Minute>0</tt:Minute><tt:Second>0</tt:Second></tt:Time>"
                        "<tt:Date><tt:Year>2026</tt:Year><tt:Month>12</tt:Month><tt:Day>1</tt:Day></tt:Date></tt:UTCDateTime>"
                        "</tds:SystemDateAndTime></tds:GetSystemDateAndTimeResponse></s:Body></s:Envelope>"
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/soap+xml")
                    self.send_header("Content-Length", str(len(xml)))
                    self.end_headers()
                    self.wfile.write(xml)
                    return

                # Require HTTP Digest authentication to verify Digest fallback.
                auth = self.headers.get("Authorization", "")
                if not auth.startswith("Digest "):
                    self.send_response(401)
                    self.send_header("WWW-Authenticate", f'Digest realm="{realm}", nonce="{nonce}", qop="auth"')
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

                # Validate Digest response matches expected_user/expected_pass.
                expected_auth = nvr_onvif_transport.build_http_digest_authorization(
                    method="POST",
                    uri=self.path,
                    username=expected_user,
                    password=expected_pass,
                    challenge={"realm": realm, "nonce": nonce, "qop": "auth"},
                    cnonce=self._extract_param(auth, "cnonce"),
                    nc=self._extract_param(auth, "nc") or "00000001",
                )
                if self._extract_param(auth, "response") != self._extract_param(expected_auth, "response"):
                    fault = (
                        '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" '
                        'xmlns:ter="http://www.onvif.org/ver10/error">'
                        "<s:Body><s:Fault><s:Code><s:Value>s:Sender</s:Value>"
                        "<s:Subcode><s:Value>ter:NotAuthorized</s:Value></s:Subcode></s:Code>"
                        "<s:Reason><s:Text>NotAuthorized</s:Text></s:Reason></s:Fault></s:Body></s:Envelope>"
                    ).encode("utf-8")
                    self.send_response(401)
                    self.send_header("Content-Type", "application/soap+xml")
                    self.send_header("Content-Length", str(len(fault)))
                    self.end_headers()
                    self.wfile.write(fault)
                    return

                if "GetDeviceInformation" in body:
                    seen_actions.append("GetDeviceInformation")
                    xml = (
                        '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" '
                        'xmlns:tds="http://www.onvif.org/ver10/device/wsdl">'
                        "<s:Body><tds:GetDeviceInformationResponse>"
                        "<tds:Manufacturer>Hikvision</tds:Manufacturer>"
                        "<tds:Model>DS-2CD2143G2</tds:Model>"
                        "<tds:FirmwareVersion>V5.7.13</tds:FirmwareVersion>"
                        "<tds:SerialNumber>SN-TEST-01</tds:SerialNumber>"
                        "</tds:GetDeviceInformationResponse></s:Body></s:Envelope>"
                    )
                elif "GetCapabilities" in body:
                    seen_actions.append("GetCapabilities")
                    xml = (
                        '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" '
                        'xmlns:tds="http://www.onvif.org/ver10/device/wsdl" '
                        'xmlns:tt="http://www.onvif.org/ver10/schema">'
                        "<s:Body><tds:GetCapabilitiesResponse><tds:Capabilities>"
                        f"<tt:Media><tt:XAddr>http://192.168.31.120:{self.server.server_port}/onvif/media_service</tt:XAddr></tt:Media>"
                        "</tds:Capabilities></tds:GetCapabilitiesResponse></s:Body></s:Envelope>"
                    )
                elif "GetProfiles" in body:
                    seen_actions.append("GetProfiles")
                    xml = (
                        '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" '
                        'xmlns:trt="http://www.onvif.org/ver10/media/wsdl" '
                        'xmlns:tt="http://www.onvif.org/ver10/schema">'
                        "<s:Body><trt:GetProfilesResponse>"
                        '<trt:Profiles token="Profile_1"><tt:Name>mainStream</tt:Name>'
                        "<tt:VideoEncoderConfiguration><tt:Encoding>H265</tt:Encoding>"
                        "<tt:Resolution><tt:Width>2560</tt:Width><tt:Height>1440</tt:Height></tt:Resolution>"
                        "<tt:RateControl><tt:FrameRateLimit>20</tt:FrameRateLimit><tt:BitrateLimit>4096</tt:BitrateLimit></tt:RateControl>"
                        "</tt:VideoEncoderConfiguration></trt:Profiles>"
                        '<trt:Profiles token="Profile_2"><tt:Name>subStream</tt:Name>'
                        "<tt:VideoEncoderConfiguration><tt:Encoding>H264</tt:Encoding>"
                        "<tt:Resolution><tt:Width>640</tt:Width><tt:Height>360</tt:Height></tt:Resolution>"
                        "<tt:RateControl><tt:FrameRateLimit>15</tt:FrameRateLimit><tt:BitrateLimit>512</tt:BitrateLimit></tt:RateControl>"
                        "</tt:VideoEncoderConfiguration></trt:Profiles>"
                        "</trt:GetProfilesResponse></s:Body></s:Envelope>"
                    )
                elif "GetStreamUri" in body:
                    seen_actions.append("GetStreamUri")
                    if "Profile_2" in body:
                        uri = "rtsp://admin:cam-pass-42@192.168.31.120:554/Streaming/Channels/102"
                    else:
                        uri = "rtsp://admin:cam-pass-42@192.168.31.120:554/Streaming/Channels/101"
                    xml = (
                        '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" '
                        'xmlns:trt="http://www.onvif.org/ver10/media/wsdl" '
                        'xmlns:tt="http://www.onvif.org/ver10/schema">'
                        f"<s:Body><trt:GetStreamUriResponse><trt:MediaUri><tt:Uri>{uri}</tt:Uri></trt:MediaUri></trt:GetStreamUriResponse></s:Body></s:Envelope>"
                    )
                else:
                    self.send_response(404)
                    self.end_headers()
                    return

                raw = xml.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/soap+xml")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            @staticmethod
            def _extract_param(header: str, key: str) -> str:
                parsed = nvr_onvif_transport._parse_digest_challenge(header) or {}
                return parsed.get(key, "")

        server = ThreadingHTTPServer(("127.0.0.1", 0), MockOnvifHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        real_http_post = nvr_onvif_transport._http_post_pinned

        def routed_post(endpoint, payload, headers, timeout_sec):
            # Route the validated RFC1918 endpoint to our local mock server in-process.
            local_ep = {**endpoint, "ip": "127.0.0.1", "port": server.server_port}
            return real_http_post(local_ep, payload, headers, timeout_sec)

        xaddr = f"http://192.168.31.120:{server.server_port}/onvif/device_service"
        with patch.object(nvr_onvif_transport, "_http_post_pinned", side_effect=routed_post):
            # 1. Wrong password returns 401 ONVIF_AUTH_FAILED.
            with self.assertRaises(SecurityBoundaryError) as auth_err:
                nvr_onvif.resolve_onvif_camera({
                    "xaddr": xaddr,
                    "username": expected_user,
                    "password": "wrong-password",
                })
            self.assertEqual(auth_err.exception.status, 401)
            self.assertEqual(auth_err.exception.code, "ONVIF_AUTH_FAILED")

            # 2. Valid credentials resolve device info and clean main/sub RTSP URLs (no embedded credentials).
            resolved = nvr_onvif.resolve_onvif_camera({
                "xaddr": xaddr,
                "username": expected_user,
                "password": expected_pass,
            })
            self.assertEqual(resolved["device"]["manufacturer"], "Hikvision")
            self.assertEqual(resolved["device"]["model"], "DS-2CD2143G2")
            self.assertEqual(resolved["device"]["suggestedName"], "Hikvision DS-2CD2143G2")
            self.assertEqual(resolved["mainUrl"], "rtsp://192.168.31.120:554/Streaming/Channels/101")
            self.assertEqual(resolved["subUrl"], "rtsp://192.168.31.120:554/Streaming/Channels/102")
            self.assertEqual(len(resolved["profiles"]), 2)
            self.assertIn("GetDeviceInformation", seen_actions)
            self.assertIn("GetCapabilities", seen_actions)
            self.assertIn("GetProfiles", seen_actions)
            self.assertIn("GetStreamUri", seen_actions)

    def test_resolve_onvif_camera_rejects_loopback_and_public_xaddrs(self):
        for bad_xaddr in (
            "http://127.0.0.1:80/onvif/device_service",
            "http://169.254.1.10:80/onvif/device_service",
            "http://8.8.8.8:80/onvif/device_service",
        ):
            with self.subTest(bad_xaddr=bad_xaddr), self.assertRaises(SecurityBoundaryError) as ctx:
                nvr_onvif.resolve_onvif_camera({"xaddr": bad_xaddr})
            self.assertEqual(ctx.exception.status, 403)
            self.assertEqual(ctx.exception.code, "RTSP_HOST_DENIED")


if __name__ == "__main__":
    unittest.main()

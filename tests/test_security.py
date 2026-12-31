from __future__ import annotations

import ipaddress
import unittest

from hub.security import (
    IPV4_THIS_NETWORK,
    IPV6_COMPAT_NETWORK,
    IPV6_LOCAL_NAT64_NETWORK,
    is_forbidden_ssrf_ip,
    unwrap_ip_addresses,
)


class SsrfIpHelpersTest(unittest.TestCase):
    def test_reserved_network_constants(self) -> None:
        self.assertEqual(IPV4_THIS_NETWORK, ipaddress.IPv4Network("0.0.0.0/8"))
        self.assertEqual(IPV6_COMPAT_NETWORK, ipaddress.IPv6Network("::/96"))
        self.assertEqual(IPV6_LOCAL_NAT64_NETWORK, ipaddress.IPv6Network("64:ff9b:1::/48"))

    def test_unwrap_plain_ipv4_and_ipv6(self) -> None:
        v4 = ipaddress.ip_address("93.184.216.34")
        v6 = ipaddress.ip_address("2606:2800:220:1:248:1893:25c8:1946")
        self.assertEqual(unwrap_ip_addresses(v4), [v4])
        self.assertEqual(unwrap_ip_addresses(v6), [v6])

    def test_unwrap_ipv4_mapped_ipv6(self) -> None:
        addr = ipaddress.ip_address("::ffff:127.0.0.1")
        unwrapped = unwrap_ip_addresses(addr)
        self.assertEqual(unwrapped, [addr, ipaddress.IPv4Address("127.0.0.1")])

    def test_unwrap_sixtofour_ipv6(self) -> None:
        # 2002:7f00:0001::1 embeds 127.0.0.1
        addr = ipaddress.ip_address("2002:7f00:0001::1")
        unwrapped = unwrap_ip_addresses(addr)
        self.assertEqual(unwrapped, [addr, ipaddress.IPv4Address("127.0.0.1")])

    def test_unwrap_teredo_ipv6(self) -> None:
        # RFC 4380 Teredo example: server 65.54.227.120, client 192.0.2.45
        addr = ipaddress.ip_address("2001:0000:4136:e378:8000:63bf:3fff:fdd2")
        unwrapped = unwrap_ip_addresses(addr)
        self.assertEqual(
            unwrapped,
            [
                addr,
                ipaddress.IPv4Address("65.54.227.120"),
                ipaddress.IPv4Address("192.0.2.45"),
            ],
        )

    def test_unwrap_siit_ipv6(self) -> None:
        # ::ffff:0:127.0.0.1 has upper 96 bits == 0xFFFF_0000
        addr = ipaddress.ip_address("::ffff:0:127.0.0.1")
        unwrapped = unwrap_ip_addresses(addr)
        self.assertEqual(unwrapped, [addr, ipaddress.IPv4Address("127.0.0.1")])

    def test_unwrap_well_known_nat64_ipv6(self) -> None:
        # 64:ff9b::127.0.0.1 has upper 96 bits == 0x0064FF9B_00000000_00000000
        addr = ipaddress.ip_address("64:ff9b::127.0.0.1")
        unwrapped = unwrap_ip_addresses(addr)
        self.assertEqual(unwrapped, [addr, ipaddress.IPv4Address("127.0.0.1")])

    def test_strict_mode_allows_public_ips_and_blocks_private_and_reserved(self) -> None:
        allowed_public = [
            "8.8.8.8",
            "93.184.216.34",
            "2606:2800:220:1:248:1893:25c8:1946",
        ]
        for raw in allowed_public:
            with self.subTest(allowed=raw):
                self.assertFalse(is_forbidden_ssrf_ip(ipaddress.ip_address(raw)))

        blocked_strict = [
            "127.0.0.1",
            "::1",
            "0.0.0.0",
            "0.1.2.3",
            "::",
            "10.0.0.1",
            "172.16.0.1",
            "192.168.1.10",
            "100.64.0.1",
            "169.254.169.254",
            "fe80::1",
            "fc00::1",
            "fd12:3456::1",
            "fec0::1",
            "224.0.0.1",
            "ff02::1",
            "240.0.0.1",
            "192.0.2.1",
            "::8.8.8.8",
            "64:ff9b:1::8.8.8.8",
        ]
        for raw in blocked_strict:
            with self.subTest(blocked=raw):
                self.assertTrue(is_forbidden_ssrf_ip(ipaddress.ip_address(raw)))

    def test_allow_private_mode_allows_lan_but_blocks_loopback_link_local_and_reserved_compat(self) -> None:
        allowed_lan = [
            "8.8.8.8",
            "93.184.216.34",
            "2606:2800:220:1:248:1893:25c8:1946",
            "10.0.0.1",
            "172.16.0.1",
            "192.168.1.10",
            "100.64.0.1",
            "fc00::1",
            "fd12:3456::1",
            "fec0::1",
            "240.0.0.1",
        ]
        for raw in allowed_lan:
            with self.subTest(allowed=raw):
                self.assertFalse(is_forbidden_ssrf_ip(ipaddress.ip_address(raw), allow_private=True))

        blocked_even_with_allow_private = [
            "127.0.0.1",
            "::1",
            "0.0.0.0",
            "0.1.2.3",
            "::",
            "169.254.169.254",
            "fe80::1",
            "224.0.0.1",
            "ff02::1",
            "::8.8.8.8",
            "64:ff9b:1::8.8.8.8",
        ]
        for raw in blocked_even_with_allow_private:
            with self.subTest(blocked=raw):
                self.assertTrue(is_forbidden_ssrf_ip(ipaddress.ip_address(raw), allow_private=True))

    def test_unwrapped_transition_ips_rejected_for_embedded_forbidden_targets(self) -> None:
        # Loopback wrapped in all five IPv6 transition formats must be blocked in both modes.
        # Teredo encoding for server=8.8.8.8 (0808:0808), client=127.0.0.1 (~0x7f000001 = 0x80fffffe)
        wrapped_loopback = [
            "::ffff:127.0.0.1",
            "2002:7f00:0001::1",
            "2001:0000:0808:0808:0000:ffff:80ff:fffe",
            "::ffff:0:127.0.0.1",
            "64:ff9b::127.0.0.1",
        ]
        for raw in wrapped_loopback:
            ip_obj = ipaddress.ip_address(raw)
            with self.subTest(loopback_strict=raw):
                self.assertTrue(any(is_forbidden_ssrf_ip(c) for c in unwrap_ip_addresses(ip_obj)))
            with self.subTest(loopback_allow_private=raw):
                self.assertTrue(
                    any(is_forbidden_ssrf_ip(c, allow_private=True) for c in unwrap_ip_addresses(ip_obj))
                )

        # Private LAN IPv4 wrapped in IPv4-mapped / NAT64: blocked in strict mode, allowed in allow_private mode.
        wrapped_private = [
            "::ffff:192.168.1.10",
            "64:ff9b::192.168.1.10",
        ]
        for raw in wrapped_private:
            ip_obj = ipaddress.ip_address(raw)
            with self.subTest(private_strict=raw):
                self.assertTrue(any(is_forbidden_ssrf_ip(c) for c in unwrap_ip_addresses(ip_obj)))
            with self.subTest(private_allow_private=raw):
                self.assertFalse(
                    any(is_forbidden_ssrf_ip(c, allow_private=True) for c in unwrap_ip_addresses(ip_obj))
                )


if __name__ == "__main__":
    unittest.main()

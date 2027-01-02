"""Shared SSRF IP validation and HTTP header safety primitives."""

from __future__ import annotations

import ipaddress


IPV4_THIS_NETWORK = ipaddress.IPv4Network("0.0.0.0/8")
IPV6_COMPAT_NETWORK = ipaddress.IPv6Network("::/96")
IPV6_LOCAL_NAT64_NETWORK = ipaddress.IPv6Network("64:ff9b:1::/48")


def unwrap_ip_addresses(
    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """Return an IP address along with any IPv4 addresses embedded in IPv6 transition formats."""
    out: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = [ip_obj]
    if isinstance(ip_obj, ipaddress.IPv6Address):
        if ip_obj.ipv4_mapped is not None:
            out.append(ip_obj.ipv4_mapped)
        if ip_obj.sixtofour is not None:
            out.append(ip_obj.sixtofour)
        if ip_obj.teredo is not None:
            out.append(ip_obj.teredo[0])
            out.append(ip_obj.teredo[1])
        ip_int = int(ip_obj)
        if (ip_int >> 32) == 0xFFFF_0000:
            out.append(ipaddress.IPv4Address(ip_int & 0xFFFFFFFF))
        if (ip_int >> 32) == 0x0064FF9B_00000000_00000000:
            out.append(ipaddress.IPv4Address(ip_int & 0xFFFFFFFF))
    return out


def is_forbidden_ssrf_ip(
    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address,
    *,
    allow_private: bool = False,
) -> bool:
    """Return True if an IP address is disallowed for outbound SSRF-protected requests.

    Strict mode (``allow_private=False``) rejects non-global, loopback, private,
    link-local, unspecified, multicast, reserved, site-local, and reserved
    compatibility/NAT64 ranges.

    Permissive mode (``allow_private=True``) omits ``is_global``, ``is_private``,
    ``is_reserved``, and ``is_site_local`` checks so LAN targets remain reachable
    while loopback, unspecified, link-local, multicast, and reserved compatibility
    ranges stay blocked.
    """
    if (
        ip_obj.is_loopback
        or ip_obj.is_unspecified
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or (isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in IPV4_THIS_NETWORK)
        or (
            isinstance(ip_obj, ipaddress.IPv6Address)
            and (ip_obj in IPV6_COMPAT_NETWORK or ip_obj in IPV6_LOCAL_NAT64_NETWORK)
        )
    ):
        return True
    if allow_private:
        return False
    return bool(
        not ip_obj.is_global
        or ip_obj.is_private
        or ip_obj.is_reserved
        or getattr(ip_obj, "is_site_local", False)
    )


def validate_http_header_part(value: str, *, label: str = "header") -> str:
    """Reject CR, LF, and NUL in HTTP header names or values (fail-closed)."""
    text = str(value)
    if "\r" in text or "\n" in text or "\x00" in text:
        raise ValueError(f"Invalid HTTP {label}: control characters prohibited")
    return text.replace("\r", "").replace("\n", "")

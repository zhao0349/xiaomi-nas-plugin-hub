"""Shared Unix-socket HTTP client, no-redirect handler, and SSRF pinned transport primitives."""

from __future__ import annotations

import http.client
import ipaddress
import socket
import ssl
import urllib.request
from collections.abc import Callable, Sequence
from contextlib import suppress
from typing import Any

IPV4_THIS_NETWORK = ipaddress.IPv4Network("0.0.0.0/8")
IPV6_COMPAT_NETWORK = ipaddress.IPv6Network("::/96")
IPV6_LOCAL_NAT64_NETWORK = ipaddress.IPv6Network("64:ff9b:1::/48")


class UnixHTTPConnection(http.client.HTTPConnection):
    """HTTP/1.1 client connection over a local Unix domain socket."""

    def __init__(
        self,
        socket_path: str,
        timeout: float = 30.0,
        *,
        host: str = "localhost",
    ) -> None:
        super().__init__(host, timeout=timeout)
        self.socket_path = str(socket_path)

    def connect(self) -> None:
        af_unix = getattr(socket, "AF_UNIX", None)
        if af_unix is None:
            raise OSError("AF_UNIX socket is unavailable on this platform")
        sock = socket.socket(af_unix, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect(self.socket_path)
        except Exception:
            with suppress(OSError):
                sock.close()
            raise
        self.sock = sock


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """URLLib redirect handler that disables automatic HTTP redirects."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        return None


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
    """Return True if an IP address is disallowed for outbound SSRF-protected requests."""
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


def connect_pinned_addresses(
    addresses: Sequence[tuple[Any, ...]],
    timeout: Any = socket._GLOBAL_DEFAULT_TIMEOUT,
    source_address: tuple[str, int] | None = None,
    *,
    cancelled: Callable[[], bool] | None = None,
    empty_error: str = "No verified addresses available to connect",
) -> socket.socket:
    """Connect a TCP socket to the first reachable pre-validated `getaddrinfo` entry."""
    if cancelled is not None and cancelled():
        raise TimeoutError
    last_exc: OSError | None = None
    for family, socktype, protocol, _, sockaddr in addresses:
        if cancelled is not None and cancelled():
            raise TimeoutError
        candidate: socket.socket | None = None
        try:
            candidate = socket.socket(family, socktype, protocol)
            if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT and timeout is not None:
                candidate.settimeout(timeout)
            if source_address is not None:
                candidate.bind(source_address)
            candidate.connect(sockaddr)
            return candidate
        except OSError as exc:
            last_exc = exc
            if candidate is not None:
                with suppress(OSError):
                    candidate.close()
    if last_exc is not None:
        raise last_exc
    raise OSError(empty_error)


class PinnedHTTPConnection(http.client.HTTPConnection):
    """HTTP connection dialing pre-validated or resolver-validated IP addresses."""

    def __init__(
        self,
        host: str,
        port: int | None = None,
        *,
        timeout: Any = socket._GLOBAL_DEFAULT_TIMEOUT,
        source_address: tuple[str, int] | None = None,
        blocksize: int = 8192,
        pinned_addresses: Sequence[tuple[Any, ...]] | None = None,
        address_resolver: Callable[[str, int], Sequence[tuple[Any, ...]]] | None = None,
        cancelled: Callable[[], bool] | None = None,
        empty_error: str = "No verified addresses available to connect",
    ) -> None:
        super().__init__(
            host,
            port=port,
            timeout=timeout,
            source_address=source_address,
            blocksize=blocksize,
        )
        self._pinned_addresses = pinned_addresses
        self._address_resolver = address_resolver
        self._cancelled = cancelled
        self._empty_error = empty_error

    def connect(self) -> None:
        port = 80 if self.port is None else int(self.port)
        addresses = (
            self._pinned_addresses
            if self._pinned_addresses is not None
            else (self._address_resolver(self.host, port) if self._address_resolver is not None else ())
        )
        self.sock = connect_pinned_addresses(
            addresses,
            timeout=self.timeout,
            source_address=self.source_address,
            cancelled=self._cancelled,
            empty_error=self._empty_error,
        )


_BASE_HTTPS_CONNECTION = http.client.HTTPSConnection


class PinnedHTTPSConnection(_BASE_HTTPS_CONNECTION):
    """HTTPS connection dialing pre-validated IP addresses while preserving TLS SNI."""

    def __new__(
        cls,
        host: str,
        port: int | None = None,
        *,
        timeout: Any = socket._GLOBAL_DEFAULT_TIMEOUT,
        source_address: tuple[str, int] | None = None,
        context: ssl.SSLContext | None = None,
        blocksize: int = 8192,
        **_kwargs: Any,
    ) -> Any:
        if cls is PinnedHTTPSConnection and http.client.HTTPSConnection is not _BASE_HTTPS_CONNECTION:
            return http.client.HTTPSConnection(
                host,
                port=port,
                timeout=timeout,
                source_address=source_address,
                context=context,
                blocksize=blocksize,
            )
        return super().__new__(cls)

    def __init__(
        self,
        host: str,
        port: int | None = None,
        *,
        timeout: Any = socket._GLOBAL_DEFAULT_TIMEOUT,
        source_address: tuple[str, int] | None = None,
        context: ssl.SSLContext | None = None,
        blocksize: int = 8192,
        pinned_addresses: Sequence[tuple[Any, ...]] | None = None,
        address_resolver: Callable[[str, int], Sequence[tuple[Any, ...]]] | None = None,
        server_hostname: str | None = None,
        cancelled: Callable[[], bool] | None = None,
        empty_error: str = "No verified addresses available to connect",
    ) -> None:
        super().__init__(
            host,
            port=port,
            timeout=timeout,
            source_address=source_address,
            context=context,
            blocksize=blocksize,
        )
        self._pinned_addresses = pinned_addresses
        self._address_resolver = address_resolver
        self._server_hostname = server_hostname
        self._cancelled = cancelled
        self._empty_error = empty_error

    def connect(self) -> None:
        port = 443 if self.port is None else int(self.port)
        if self._pinned_addresses is not None or self._address_resolver is not None:
            addresses = (
                self._pinned_addresses
                if self._pinned_addresses is not None
                else self._address_resolver(self.host, port)  # type: ignore[misc]
            )
            raw_sock = connect_pinned_addresses(
                addresses,
                timeout=self.timeout,
                source_address=self.source_address,
                cancelled=self._cancelled,
                empty_error=self._empty_error,
            )
        else:
            if self._cancelled is not None and self._cancelled():
                raise TimeoutError
            raw_sock = socket.create_connection((self.host, port), self.timeout, self.source_address)
        try:
            sni = self._server_hostname if self._server_hostname is not None else self.host
            self.sock = self._context.wrap_socket(raw_sock, server_hostname=sni)
        except Exception:
            with suppress(OSError):
                raw_sock.close()
            raise


class PinnedHTTPHandler(urllib.request.HTTPHandler):
    """URLLib HTTP handler that rejects proxy/tunnel requests and dials via a pinned connection factory."""

    def __init__(
        self,
        debuglevel: int = 0,
        *,
        connection_factory: Callable[[urllib.request.Request], type[http.client.HTTPConnection] | Callable[..., http.client.HTTPConnection]],
        proxy_error_factory: Callable[[], Exception],
    ) -> None:
        super().__init__(debuglevel=debuglevel)
        self._connection_factory = connection_factory
        self._proxy_error_factory = proxy_error_factory

    def http_open(self, req: urllib.request.Request) -> Any:
        if getattr(req, "_tunnel_host", None) or (req.selector and not str(req.selector).startswith("/")):
            raise self._proxy_error_factory()
        return self.do_open(self._connection_factory(req), req)


class PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    """URLLib HTTPS handler that rejects proxy/tunnel requests and dials via a pinned connection factory."""

    def __init__(
        self,
        debuglevel: int = 0,
        context: ssl.SSLContext | None = None,
        check_hostname: bool | None = None,
        *,
        connection_factory: Callable[[urllib.request.Request], type[http.client.HTTPSConnection] | Callable[..., http.client.HTTPSConnection]],
        proxy_error_factory: Callable[[], Exception] | None = None,
    ) -> None:
        super().__init__(debuglevel=debuglevel, context=context, check_hostname=check_hostname)
        self._connection_factory = connection_factory
        self._proxy_error_factory = proxy_error_factory

    def https_open(self, req: urllib.request.Request) -> Any:
        if self._proxy_error_factory is not None and (
            getattr(req, "_tunnel_host", None) or (req.selector and not str(req.selector).startswith("/"))
        ):
            raise self._proxy_error_factory()
        return self.do_open(self._connection_factory(req), req, context=self._context)


def open_pinned_http_connection(
    scheme: str,
    target_ip: str,
    port: int,
    *,
    server_hostname: str | None = None,
    timeout: float = 10.0,
    ssl_context: ssl.SSLContext | None = None,
    verify_tls: bool = True,
) -> http.client.HTTPConnection:
    """Open an HTTP or HTTPS connection directly to a pre-validated IP while preserving SNI."""
    if scheme.lower() == "https":
        ctx = ssl_context if ssl_context is not None else ssl.create_default_context()
        if ssl_context is None and not verify_tls:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        return PinnedHTTPSConnection(
            target_ip,
            port=port,
            timeout=timeout,
            context=ctx,
            server_hostname=server_hostname if server_hostname is not None else target_ip,
        )
    return http.client.HTTPConnection(target_ip, port=port, timeout=timeout)

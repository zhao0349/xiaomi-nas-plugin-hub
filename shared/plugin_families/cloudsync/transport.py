"""SSRF-pinned HTTP/HTTPS transfer transport, range download streaming, and OSS v1 helpers."""

from __future__ import annotations

import base64
import email.utils
import errno
import hashlib
import hmac
import http.client
import ipaddress
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable
from pathlib import Path
from typing import Any

from shared.plugin_runtime.errors import SecurityBoundaryError
from shared.plugin_runtime.ssrf import is_forbidden_ssrf_ip, unwrap_ip_addresses
from .io_guard import TransferIoGuard
from .policy import (
    PROVIDER_USER_AGENT,
    CloudProviderError,
    _TransferJobAborted,
)


def _read_http_error_body_safe(
    exc: urllib.error.HTTPError,
    *,
    max_bytes: int = 8192,
) -> bytes:
    """Safely read an HTTPError body once while always closing the underlying response socket."""
    try:
        raw = exc.read(max_bytes)
        return bytes(raw) if isinstance(raw, (bytes, bytearray)) else b""
    except (ValueError, OSError, AttributeError):
        return b""
    finally:
        try:
            exc.close()
        except Exception:
            pass


def _map_storage_http_error(
    exc: Exception,
    *,
    fallback_mapper: Callable[[Exception], CloudProviderError] | None = None,
    allow_not_found: bool = False,
) -> CloudProviderError:
    """Map OSS / CDN storage node errors without falsely treating presigned 401/403 as OAuth expiry."""
    if isinstance(exc, CloudProviderError):
        return exc
    if isinstance(exc, urllib.error.HTTPError):
        code = exc.code
        err_body = _read_http_error_body_safe(exc, max_bytes=8192).decode("utf-8", errors="ignore").lower()
        if allow_not_found and (code == 404 or "nosuchupload" in err_body):
            return CloudProviderError("not_found", f"远端上传会话或文件不存在或已过期 (HTTP {code})")
        return CloudProviderError("network_error", f"云端存储节点响应异常 (HTTP {code})")
    if fallback_mapper is not None:
        return fallback_mapper(exc)
    return CloudProviderError("network_error", "暂时无法连接云端存储传输节点")


def _origin_key(parsed: urllib.parse.SplitResult) -> tuple[str, str, int]:
    scheme = parsed.scheme.lower()
    raw_host = (parsed.hostname or "").strip("[]")
    try:
        host = raw_host.encode("idna").decode("ascii").lower().rstrip(".") if raw_host else ""
    except UnicodeError:
        host = raw_host.lower().rstrip(".")
    port = parsed.port if parsed.port is not None else (443 if scheme == "https" else 80)
    return (scheme, host, port)


def _extract_loopback_test_origins(api_base: str) -> frozenset[tuple[str, str, int]]:
    try:
        parsed = urllib.parse.urlsplit(str(api_base or "").strip())
        _ = parsed.port
    except ValueError:
        return frozenset()
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc or not parsed.hostname:
        return frozenset()
    host = parsed.hostname.lower().rstrip(".")
    if host in ("127.0.0.1", "::1", "localhost"):
        return frozenset({_origin_key(parsed)})
    return frozenset()


def _validate_provider_transfer_url(
    raw_url: str,
    *,
    context: str = "transfer",
    resolve_dns: bool = True,
    allowed_origins: frozenset[tuple[str, str, int]] = frozenset(),
) -> str:
    cleaned = str(raw_url or "").strip()
    if not cleaned or any(ord(c) < 32 or ord(c) == 127 for c in cleaned):
        raise CloudProviderError("provider_error", f"{context} URL 包含非法控制字符或为空")
    try:
        parsed = urllib.parse.urlsplit(cleaned)
        raw_port = parsed.port
    except ValueError as exc:
        raise CloudProviderError("provider_error", f"{context} URL 格式非法") from exc
    if raw_port is not None and not (1 <= raw_port <= 65535):
        raise CloudProviderError("provider_error", f"{context} URL 端口超出合法范围")
    scheme = parsed.scheme.lower()
    raw_hostname = parsed.hostname
    if scheme not in ("http", "https") or not parsed.netloc or not raw_hostname:
        raise CloudProviderError("provider_error", f"{context} URL 仅允许 http/https 协议且必须包含主机名")
    if "\\" in parsed.netloc or "\\" in raw_hostname:
        raise CloudProviderError("provider_error", f"{context} URL 主机名包含非法反斜杠字符")
    if parsed.username or parsed.password:
        raise CloudProviderError("provider_error", f"{context} URL 不允许内嵌认证凭据")
    try:
        host = raw_hostname.strip("[]").encode("idna").decode("ascii").lower().rstrip(".")
    except UnicodeError as exc:
        raise CloudProviderError("provider_error", f"{context} URL 主机名编码无效") from exc
    if not host or "%" in raw_hostname or "%" in host:
        raise CloudProviderError("provider_error", f"{context} URL 包含非法主机名或作用域标识")
    if allowed_origins and _origin_key(parsed) in allowed_origins:
        return cleaned
    if (
        host in ("localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback")
        or host.endswith(".localhost")
        or host.endswith(".local")
        or host.endswith(".lan")
    ):
        raise CloudProviderError("provider_error", f"{context} URL 指向本地或局域网内部域名，已拒绝")

    def _check_ip(ip_str: str) -> None:
        clean_ip = ip_str.split("%", 1)[0]
        ip_obj = ipaddress.ip_address(clean_ip)
        if any(is_forbidden_ssrf_ip(cand) for cand in unwrap_ip_addresses(ip_obj)):
            raise CloudProviderError("provider_error", f"{context} URL 指向内网、回环或保留地址，已拒绝")

    try:
        _check_ip(host)
    except ValueError:
        labels = [lbl for lbl in host.split(".") if lbl]
        if labels and all(re.fullmatch(r"(?:[0-9]+|0x[0-9a-f]+)", lbl) for lbl in labels):
            raise CloudProviderError("provider_error", f"{context} URL 使用非规范数字 IPv4 地址，已拒绝")
        try:
            packed = socket.inet_aton(host)
            _check_ip(str(ipaddress.IPv4Address(packed)))
            raise CloudProviderError("provider_error", f"{context} URL 使用非标准编码 IPv4 地址，已拒绝")
        except OSError:
            pass
        if resolve_dns:
            eff_port = raw_port or (443 if scheme == "https" else 80)
            try:
                infos = socket.getaddrinfo(host, eff_port, type=socket.SOCK_STREAM)
                for info in infos:
                    _check_ip(info[4][0])
            except CloudProviderError:
                raise
            except OSError:
                pass
    return cleaned


def _resolve_validated_transfer_infos(
    host: str,
    port: int,
    *,
    scheme: str,
    context: str,
    allowed_origins: frozenset[tuple[str, str, int]],
    fail_on_dns_error: bool,
) -> list[tuple[Any, ...]]:
    try:
        clean_host = host.strip("[]").encode("idna").decode("ascii").lower().rstrip(".")
    except UnicodeError as exc:
        raise CloudProviderError("provider_error", f"{context} 连接主机名编码无效") from exc
    if not clean_host or "%" in host or "%" in clean_host or "\\" in host:
        raise CloudProviderError("provider_error", f"{context} 连接包含非法主机名或作用域标识")

    if allowed_origins and (scheme, clean_host, int(port)) in allowed_origins:
        if clean_host in ("127.0.0.1", "::1"):
            af = socket.AF_INET6 if ":" in clean_host else socket.AF_INET
            sa: tuple[Any, ...] = (clean_host, int(port), 0, 0) if ":" in clean_host else (clean_host, int(port))
            return [(af, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sa)]
        infos = socket.getaddrinfo(clean_host, int(port), type=socket.SOCK_STREAM)
        if not infos:
            raise OSError(f"No address info returned for {clean_host!r}")
        for info in infos:
            raw_ip = str(info[4][0])
            if "%" in raw_ip:
                raise CloudProviderError("provider_error", f"{context} 测试回环白名单域名解析为带作用域地址，已拒绝")
            ip_obj = ipaddress.ip_address(raw_ip)
            if not any(cand.is_loopback for cand in unwrap_ip_addresses(ip_obj)):
                raise CloudProviderError("provider_error", f"{context} 测试回环白名单域名解析为非回环地址，已拒绝")
        return list(infos)

    host_netloc = f"[{clean_host}]" if ":" in clean_host else clean_host
    _validate_provider_transfer_url(
        f"{scheme}://{host_netloc}:{int(port)}/",
        context=context,
        resolve_dns=False,
        allowed_origins=allowed_origins,
    )

    try:
        ip_literal = ipaddress.ip_address(clean_host)
    except ValueError:
        ip_literal = None

    if ip_literal is not None:
        af = socket.AF_INET6 if ip_literal.version == 6 else socket.AF_INET
        sa = (str(ip_literal), int(port), 0, 0) if ip_literal.version == 6 else (str(ip_literal), int(port))
        return [(af, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sa)]

    try:
        infos = socket.getaddrinfo(clean_host, int(port), type=socket.SOCK_STREAM)
    except OSError:
        if fail_on_dns_error:
            raise
        return []

    if not infos:
        if fail_on_dns_error:
            raise OSError(f"No address info returned for {clean_host!r}")
        return []

    for info in infos:
        raw_ip = str(info[4][0])
        if "%" in raw_ip:
            raise CloudProviderError("provider_error", f"{context} URL 解析到带作用域标识的地址，已拒绝")
        resolved_ip = ipaddress.ip_address(raw_ip)
        if any(is_forbidden_ssrf_ip(cand) for cand in unwrap_ip_addresses(resolved_ip)):
            raise CloudProviderError("provider_error", f"{context} URL 指向内网、回环或保留地址，已拒绝")
    return list(infos)


def _connect_pinned_transfer_socket(
    address: tuple[str, int],
    timeout: Any = socket._GLOBAL_DEFAULT_TIMEOUT,
    source_address: tuple[str, int] | None = None,
    *,
    scheme: str,
    allowed_origins: frozenset[tuple[str, str, int]],
    pinned_addrs: tuple[tuple[str, str, int], list[tuple[Any, ...]]] | None = None,
) -> socket.socket:
    host, port = address
    raw_clean_host = host.strip("[]").lower().rstrip(".")
    try:
        clean_host = raw_clean_host.encode("idna").decode("ascii").lower().rstrip(".")
    except UnicodeError:
        clean_host = raw_clean_host
    target_key = (scheme, clean_host, int(port))
    if pinned_addrs is not None and pinned_addrs[0] == target_key and pinned_addrs[1]:
        infos = pinned_addrs[1]
        for info in infos:
            raw_ip = str(info[4][0])
            if "%" in raw_ip:
                raise CloudProviderError("provider_error", f"{scheme} 连接目标包含作用域标识，已拒绝")
            ip_obj = ipaddress.ip_address(raw_ip)
            candidates = unwrap_ip_addresses(ip_obj)
            if not (allowed_origins and target_key in allowed_origins and any(c.is_loopback for c in candidates)):
                if any(is_forbidden_ssrf_ip(cand) for cand in candidates):
                    raise CloudProviderError("provider_error", f"{scheme} 连接目标指向内网、回环或保留地址，已拒绝")
    else:
        infos = _resolve_validated_transfer_infos(
            host,
            int(port),
            scheme=scheme,
            context=f"{scheme} connect",
            allowed_origins=allowed_origins,
            fail_on_dns_error=True,
        )

    last_err: OSError | None = None
    for af, socktype, proto, _canonname, sa in infos:
        sock: socket.socket | None = None
        try:
            sock = socket.socket(af, socktype, proto)
            if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(sa)
            return sock
        except OSError as exc:
            last_err = exc
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
    if last_err is not None:
        raise last_err
    raise OSError(f"No address info returned for {clean_host!r}")


class _PinnedHTTPHandler(urllib.request.HTTPHandler):
    def __init__(
        self,
        debuglevel: int = 0,
        *,
        allowed_origins: frozenset[tuple[str, str, int]] = frozenset(),
    ) -> None:
        super().__init__(debuglevel=debuglevel)
        self.allowed_origins = allowed_origins

    def http_open(self, req: urllib.request.Request) -> Any:
        if getattr(req, "_tunnel_host", None) or (req.selector and not str(req.selector).startswith("/")):
            raise CloudProviderError("provider_error", "禁止通过外部 HTTP 代理转发云盘请求")
        allowed = self.allowed_origins
        pinned = getattr(req, "_pinned_transfer_addrs", None)

        class _PinnedHTTPConn(http.client.HTTPConnection):
            def __init__(self, host: str, port: int | None = None, **kwargs: Any) -> None:
                super().__init__(host, port, **kwargs)
                self._create_connection = (
                    lambda addr, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None: (
                        _connect_pinned_transfer_socket(
                            addr,
                            timeout,
                            source_address,
                            scheme="http",
                            allowed_origins=allowed,
                            pinned_addrs=pinned,
                        )
                    )
                )

        return self.do_open(_PinnedHTTPConn, req)


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(
        self,
        debuglevel: int | None = None,
        context: Any = None,
        check_hostname: bool | None = None,
        *,
        allowed_origins: frozenset[tuple[str, str, int]] = frozenset(),
    ) -> None:
        super().__init__(debuglevel=debuglevel, context=context, check_hostname=check_hostname)
        self.allowed_origins = allowed_origins

    def https_open(self, req: urllib.request.Request) -> Any:
        if getattr(req, "_tunnel_host", None) or (req.selector and not str(req.selector).startswith("/")):
            raise CloudProviderError("provider_error", "禁止通过外部 HTTPS 代理隧道转发云盘请求")
        allowed = self.allowed_origins
        pinned = getattr(req, "_pinned_transfer_addrs", None)

        class _PinnedHTTPSConn(http.client.HTTPSConnection):
            def __init__(self, host: str, port: int | None = None, **kwargs: Any) -> None:
                super().__init__(host, port, **kwargs)
                self._create_connection = (
                    lambda addr, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None: (
                        _connect_pinned_transfer_socket(
                            addr,
                            timeout,
                            source_address,
                            scheme="https",
                            allowed_origins=allowed,
                            pinned_addrs=pinned,
                        )
                    )
                )

        return self.do_open(_PinnedHTTPSConn, req, context=self._context)


class _BlockedNonHttpSchemeHandler(
    urllib.request.FTPHandler,
    urllib.request.FileHandler,
    urllib.request.DataHandler,
    urllib.request.UnknownHandler,
):
    def _reject(self, req: urllib.request.Request) -> Any:
        raise CloudProviderError("provider_error", f"禁止访问非 http/https 协议目标 ({req.type!r})")

    ftp_open = _reject
    file_open = _reject
    data_open = _reject
    unknown_open = _reject


class _HttpHttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, *, allowed_origins: frozenset[tuple[str, str, int]] = frozenset()) -> None:
        self.allowed_origins = allowed_origins
        super().__init__()

    def http_error_302(self, req, fp, code, msg, headers):
        # The stdlib drains redirect bodies with read() before following a hop.
        # We use a fresh connection per hop; closing is enough, regardless of body size.
        class NoDrain:
            def read(self, size=-1):
                return b"" if size < 0 else fp.read(size)

            def __getattr__(self, name):
                return getattr(fp, name)

        return super().http_error_302(req, NoDrain(), code, msg, headers)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302

    def redirect_request(  # type: ignore[override]
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        try:
            orig_parsed = urllib.parse.urlsplit(req.full_url)
            orig_scheme = orig_parsed.scheme.lower()
            orig_origin = _origin_key(orig_parsed)
            cleaned_url = _validate_provider_transfer_url(
                newurl,
                context=f"{req.get_method()} redirect",
                resolve_dns=False,
                allowed_origins=self.allowed_origins,
            )
            parsed = urllib.parse.urlsplit(cleaned_url)
            scheme = parsed.scheme.lower()
            if orig_scheme == "https" and scheme != "https":
                raise CloudProviderError("network_error", "拒绝从 HTTPS 降级重定向到明文 HTTP")
            host = (parsed.hostname or "").strip("[]").encode("idna").decode("ascii").lower().rstrip(".")
            port = parsed.port if parsed.port is not None else (443 if scheme == "https" else 80)
            pinned_infos = _resolve_validated_transfer_infos(
                host,
                port,
                scheme=scheme,
                context=f"{req.get_method()} redirect",
                allowed_origins=self.allowed_origins,
                fail_on_dns_error=False,
            )
            new_req = super().redirect_request(req, fp, code, msg, headers, cleaned_url)
            if new_req is not None:
                if _origin_key(parsed) != orig_origin:
                    sensitive = frozenset(
                        {
                            "authorization",
                            "proxy-authorization",
                            "cookie",
                            "x-oss-security-token",
                            "x-oss-callback",
                            "x-oss-callback-var",
                        }
                    )
                    for hdr_map in (new_req.headers, new_req.unredirected_hdrs):
                        for hk in [k for k in hdr_map if k.lower() in sensitive]:
                            hdr_map.pop(hk, None)
                if pinned_infos:
                    setattr(new_req, "_pinned_transfer_addrs", ((scheme, host, int(port)), pinned_infos))
            return new_req
        except Exception as exc:
            if not isinstance(exc, urllib.error.HTTPError) and fp is not None and hasattr(fp, "close"):
                try:
                    fp.close()
                except Exception:
                    pass
            raise


def _build_transfer_opener(
    allowed_origins: frozenset[tuple[str, str, int]] = frozenset(),
) -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _PinnedHTTPHandler(allowed_origins=allowed_origins),
        _PinnedHTTPSHandler(allowed_origins=allowed_origins),
        _HttpHttpsOnlyRedirectHandler(allowed_origins=allowed_origins),
        _BlockedNonHttpSchemeHandler(),
    )


_HTTP_ONLY_TRANSFER_OPENER = _build_transfer_opener()


def _urlopen_transfer(
    req: urllib.request.Request,
    *,
    timeout: float,
    opener: urllib.request.OpenerDirector | None = None,
) -> Any:
    return (opener or _HTTP_ONLY_TRANSFER_OPENER).open(req, timeout=timeout)


def _stream_download_with_range_and_verify(
    *,
    dl_url: str,
    dl_headers: dict[str, str],
    save_root: Path,
    rel_posix: str,
    dest_file: Path,
    part_path: Path,
    expected_size: int,
    expected_sha1_lower: str,
    local_start: int,
    global_cursor: int,
    total_bytes: int,
    timeout_sec: float,
    progress_callback: Callable[[int, int, bool], bool],
    map_http_error: Callable[[Exception], CloudProviderError],
    io_guard: TransferIoGuard | None = None,
    allowed_origins: frozenset[tuple[str, str, int]] = frozenset(),
    transfer_opener: urllib.request.OpenerDirector | None = None,
) -> dict[str, Any] | None:
    guard = io_guard or TransferIoGuard()
    if not guard.is_live():
        return {"aborted": True, "offsetBytes": global_cursor + local_start}

    dl_url = _validate_provider_transfer_url(
        dl_url,
        context="download",
        resolve_dns=False,
        allowed_origins=allowed_origins,
    )
    req_headers = dict(dl_headers)
    if local_start > 0:
        req_headers["Range"] = f"bytes={local_start}-"
    dl_req = urllib.request.Request(dl_url, headers=req_headers, method="GET")
    effective_opener = transfer_opener or (_build_transfer_opener(allowed_origins) if allowed_origins else None)

    try:
        with _urlopen_transfer(dl_req, timeout=timeout_sec, opener=effective_opener) as resp:
            if not guard.is_live():
                return {"aborted": True, "offsetBytes": global_cursor + local_start}
            status_code = int(getattr(resp, "status", 200))
            if status_code not in (200, 206):
                raise CloudProviderError("network_error", f"下载数据流返回非预期状态码 ({status_code})")

            write_offset = local_start if status_code == 206 else 0
            raw_cl = resp.headers.get("Content-Length") if getattr(resp, "headers", None) is not None else None
            declared_len = -1
            if raw_cl is not None:
                try:
                    declared_len = int(str(raw_cl).strip())
                except ValueError:
                    declared_len = -1
                if declared_len >= 0 and (write_offset + declared_len) > expected_size:
                    raise CloudProviderError(
                        "provider_error",
                        f"远端下载响应头 Content-Length 超出声明大小 ({write_offset + declared_len}/{expected_size} B)",
                    )
            write_limit = expected_size
            if status_code == 206:
                if local_start <= 0:
                    raise CloudProviderError(
                        "provider_error",
                        "未请求断点续传但存储节点返回 206 Partial Content",
                    )
                raw_cr = resp.headers.get("Content-Range") if getattr(resp, "headers", None) is not None else None
                if raw_cr is None:
                    raise CloudProviderError("provider_error", "断点下载响应缺少 Content-Range")
                if raw_cr is not None:
                    m_cr = re.fullmatch(
                        r"bytes\s+([0-9]+)-([0-9]+)/([0-9]+|\*)",
                        str(raw_cr).strip(),
                        re.IGNORECASE,
                    )
                    if not m_cr:
                        raise CloudProviderError("provider_error", "远端下载响应头 Content-Range 格式非法")
                    cr_start = int(m_cr.group(1))
                    cr_end = int(m_cr.group(2))
                    cr_total_raw = m_cr.group(3)
                    if cr_start != local_start or cr_end < cr_start:
                        raise CloudProviderError(
                            "provider_error",
                            f"远端下载断点范围与请求偏移不一致 ({cr_start}-{cr_end} != {local_start})",
                        )
                    if cr_total_raw != "*" and int(cr_total_raw) != expected_size:
                        raise CloudProviderError(
                            "provider_error",
                            f"远端下载声明总长度与文件元信息不一致 ({cr_total_raw}/{expected_size} B)",
                        )
                    if cr_end >= expected_size:
                        raise CloudProviderError(
                            "provider_error",
                            f"远端下载 Content-Range 结束偏移超出文件大小 ({cr_end}/{expected_size} B)",
                        )
                    write_limit = cr_end + 1
                    if raw_cl is not None and declared_len >= 0 and declared_len != (cr_end - cr_start + 1):
                        raise CloudProviderError(
                            "provider_error",
                            "远端下载 Content-Length 与 Content-Range 区间长度不一致",
                        )
            with guard.open_part_writer(
                part_path,
                dest_file,
                save_root=save_root,
                rel_posix=rel_posix,
            ) as pfh:
                if pfh is None:
                    return {"aborted": True, "offsetBytes": global_cursor + local_start}
                previous_size = os.fstat(pfh.fileno()).st_size
                if write_offset > previous_size:
                    raise CloudProviderError("provider_error", "本地断点大小与云端响应不一致")
                guard.ensure_download_space(max(0, expected_size - previous_size))
                pfh.seek(write_offset)
                pfh.truncate(write_offset)
                cur_pos = write_offset

                is_chunked = bool(getattr(resp, "chunked", False))
                sock_io = getattr(getattr(resp, "fp", None), "raw", None)
                raw_sock = getattr(sock_io, "_sock", None)
                if raw_sock is not None and not is_chunked:
                    try:
                        raw_sock.settimeout(min(0.1, max(0.02, timeout_sec)))
                    except OSError:
                        pass

                chunk_deadline = time.monotonic() + timeout_sec
                dl_chunk_size = guard.recommended_chunk_bytes("download")
                while True:
                    if not guard.is_live():
                        pfh.flush()
                        return {"aborted": True, "offsetBytes": global_cursor + cur_pos}
                    try:
                        chunk = (
                            resp.read1(dl_chunk_size)
                            if hasattr(resp, "read1")
                            else resp.read(dl_chunk_size)
                        )
                    except TimeoutError:
                        if sock_io is not None and hasattr(sock_io, "_timeout_occurred"):
                            sock_io._timeout_occurred = False
                        if not guard.is_live():
                            pfh.flush()
                            return {"aborted": True, "offsetBytes": global_cursor + cur_pos}
                        if time.monotonic() >= chunk_deadline:
                            raise
                        continue
                    if not chunk:
                        break
                    if cur_pos + len(chunk) > write_limit:
                        pfh.flush()
                        raise CloudProviderError(
                            "provider_error",
                            f"远端下载数据流超出声明范围 ({cur_pos + len(chunk)}/{write_limit} B)",
                        )
                    chunk_deadline = time.monotonic() + timeout_sec
                    pfh.write(chunk)
                    pfh.flush()
                    cur_pos += len(chunk)
                    guard.pace_download(len(chunk))
                    pct_cur = int((global_cursor + cur_pos) * 100 // max(1, total_bytes))
                    if not progress_callback(min(99, pct_cur), global_cursor + cur_pos, False):
                        return {"aborted": True, "offsetBytes": global_cursor + cur_pos}
                pfh.flush()
    except _TransferJobAborted:
        return {"aborted": True, "offsetBytes": global_cursor + local_start}
    except (SecurityBoundaryError, CloudProviderError):
        raise
    except OSError as exc:
        if exc.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)):
            raise SecurityBoundaryError("INSUFFICIENT_POOL_STORAGE", "数据池空间或存储配额不足", 507) from exc
        raise _map_storage_http_error(exc, fallback_mapper=map_http_error) from exc
    except Exception as exc:
        raise _map_storage_http_error(exc, fallback_mapper=map_http_error) from exc

    if not guard.verify_and_commit_part(
        part_path,
        dest_file,
        expected_size=expected_size,
        expected_sha1_lower=expected_sha1_lower,
    ):
        return {"aborted": True, "offsetBytes": global_cursor + local_start}
    return None


def _build_oss_v1_url_and_headers(
    *,
    endpoint: str,
    bucket: str,
    object_key: str,
    subresource: str,
    method: str,
    access_key_id: str,
    access_key_secret: str,
    security_token: str,
    content_type: str = "",
    extra_oss_headers: dict[str, str] | None = None,
    allowed_origins: frozenset[tuple[str, str, int]] = frozenset(),
) -> tuple[str, dict[str, str]]:
    ep_norm = endpoint.strip()
    if "://" not in ep_norm:
        ep_norm = f"https://{ep_norm}"
    try:
        parsed = urllib.parse.urlsplit(ep_norm)
        _ = parsed.port
    except ValueError as exc:
        raise CloudProviderError("provider_error", "OSS Endpoint 地址格式非法") from exc
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise CloudProviderError("provider_error", "OSS Endpoint 地址协议或主机名无效")
    _validate_provider_transfer_url(
        f"{parsed.scheme}://{parsed.netloc}/",
        context="115 OSS endpoint",
        allowed_origins=allowed_origins,
    )
    if not bucket or any(ch in bucket for ch in "/\\?#@") or any(ord(ch) <= 32 or ord(ch) == 127 for ch in bucket):
        raise CloudProviderError("provider_error", "OSS Bucket 名称格式非法")
    host_only = (parsed.hostname or "").lower()
    clean_obj = object_key.lstrip("/")
    quoted_obj = urllib.parse.quote(clean_obj, safe="/")

    is_ip_or_local = host_only in ("localhost", "ip6-localhost")
    if not is_ip_or_local:
        try:
            ipaddress.ip_address(host_only)
            is_ip_or_local = True
        except ValueError:
            is_ip_or_local = False

    if is_ip_or_local:
        base_url = f"{parsed.scheme}://{parsed.netloc}/{urllib.parse.quote(bucket, safe='')}/{quoted_obj}"
    else:
        base_url = f"{parsed.scheme}://{bucket}.{parsed.netloc}/{quoted_obj}"
    full_url = f"{base_url}?{subresource}" if subresource else base_url
    _validate_provider_transfer_url(
        full_url,
        context="115 OSS upload",
        allowed_origins=allowed_origins,
    )

    date_gmt = email.utils.formatdate(usegmt=True)
    oss_headers: dict[str, str] = {"x-oss-security-token": security_token}
    for k, v in (extra_oss_headers or {}).items():
        if v:
            oss_headers[k.lower()] = v

    canon_oss = "".join(
        f"{k.lower()}:{v.strip()}\n" for k, v in sorted(oss_headers.items(), key=lambda kv: kv[0].lower())
    )
    canon_res = f"/{bucket}/{clean_obj}" + (f"?{subresource}" if subresource else "")
    string_to_sign = f"{method.upper()}\n\n{content_type}\n{date_gmt}\n{canon_oss}{canon_res}"
    sig = base64.b64encode(
        hmac.new(access_key_secret.encode("utf-8"), string_to_sign.encode("utf-8"), hashlib.sha1).digest()
    ).decode("ascii")

    headers: dict[str, str] = {
        "Date": date_gmt,
        "Authorization": f"OSS {access_key_id}:{sig}",
        "User-Agent": PROVIDER_USER_AGENT,
        **oss_headers,
    }
    if content_type:
        headers["Content-Type"] = content_type
    return full_url, headers


def _parse_oss_initiate_upload_id(xml_bytes: bytes) -> str:
    txt = xml_bytes.decode("utf-8", errors="replace")
    if "<!DOCTYPE" in txt.upper() or "<!ENTITY" in txt.upper():
        raise CloudProviderError("provider_error", "拒绝解析包含 DTD/实体声明的异常 XML 响应")
    try:
        root = ET.fromstring(txt)
    except Exception as exc:
        raise CloudProviderError("provider_error", "无法解析 OSS 分片初始化 XML 响应") from exc
    root_name = root.tag.rsplit("}", 1)[-1]
    if root_name == "Error":
        msg = next((el.text for el in root if el.tag.rsplit("}", 1)[-1] == "Message" and el.text), "OSS Error")
        raise CloudProviderError("provider_error", f"OSS 分片初始化失败：{msg}")
    for el in root.iter():
        if el.tag.rsplit("}", 1)[-1] == "UploadId" and el.text and el.text.strip():
            return el.text.strip()
    raise CloudProviderError("provider_error", "OSS 分片初始化响应缺少 UploadId")

"""Docker Compose binary download, probe racing, and ELF64/SHA256 verification."""

from __future__ import annotations

import queue
from hub.security import is_forbidden_ssrf_ip, unwrap_ip_addresses

import hashlib
import http.client
import ipaddress
import os
import posixpath
import re
import socket
import ssl
import stat
import threading
import time
import urllib.parse
from contextlib import closing, contextmanager
from http import HTTPStatus
from pathlib import Path
from typing import Any
from collections.abc import Callable, Iterator

from hub.security import SecurityBoundaryError

DEFAULT_COMPOSE_VERSION = "v2.40.3"
DEFAULT_COMPOSE_ARM64_URL = (
    "https://github.com/docker/compose/releases/download/v2.40.3/docker-compose-linux-aarch64"
)
DEFAULT_COMPOSE_DAOCLOUD_URL = "https://files.m.daocloud.io/" + DEFAULT_COMPOSE_ARM64_URL.removeprefix("https://")
COMPOSE_DOWNLOAD_SOURCES = {
    DEFAULT_COMPOSE_ARM64_URL: "GitHub",
    DEFAULT_COMPOSE_DAOCLOUD_URL: "DaoCloud",
}
COMPOSE_PROBE_BYTES = 256 * 1024
COMPOSE_PROBE_TIMEOUT_SEC = 8.0
DEFAULT_COMPOSE_ARM64_SHA256 = "d26373b19e89160546d15407516cc59f453030d9bc5b43ba7faf16f7b4980137"
TRUSTED_COMPOSE_ARM64_SHA256S: frozenset[str] = frozenset({DEFAULT_COMPOSE_ARM64_SHA256})
TRUSTED_NATIVE_COMPOSE_PLUGIN_DIRS: tuple[str, ...] = (
    "/data/docker/cli-plugins",
    "/usr/libexec/docker/cli-plugins",
    "/usr/lib/docker/cli-plugins",
    "/usr/local/libexec/docker/cli-plugins",
    "/usr/local/lib/docker/cli-plugins",
)
TRUSTED_EXTERNAL_COMPOSE_DIRS: tuple[str, ...] = (
    "/data/docker",
    "/data/docker/cli-plugins",
    "/usr/local/sbin",
    "/usr/local/bin",
    "/usr/sbin",
    "/usr/bin",
    "/sbin",
    "/bin",
    "/usr/libexec/docker/cli-plugins",
    "/usr/lib/docker/cli-plugins",
    "/usr/local/libexec/docker/cli-plugins",
    "/usr/local/lib/docker/cli-plugins",
)
MAX_COMPOSE_DOWNLOAD_BYTES = 128 * 1024 * 1024
MAX_COMPOSE_REDIRECTS = 5
EXTERNAL_COMPOSE_SEARCH_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
COMPOSE_VERSION_TOKEN_RE = re.compile(r"\bv?\d+\.\d+\.\d+(?:[-+._A-Za-z0-9]+)?\b")

def normalize_optional_sha256(raw: str | None) -> str | None:
    cleaned = str(raw or "").strip()
    if not cleaned:
        return None
    if cleaned.lower().startswith("sha256:"):
        cleaned = cleaned[7:].strip()
    cleaned = cleaned.lower()
    if not SHA256_HEX_RE.fullmatch(cleaned):
        raise SecurityBoundaryError(
            "INVALID_SHA256",
            "SHA-256 校验摘要格式无效（必须为 64 位十六进制字符，可带 sha256: 前缀）",
            int(HTTPStatus.BAD_REQUEST),
        )
    return cleaned


def validate_compose_download_url(
    raw_url: str,
    *,
    resolve_dns: bool = True,
    dns_resolver: Callable[..., Any] = socket.getaddrinfo,
) -> tuple[str, str, int, str, list[tuple[int, int, int, str, tuple[Any, ...]]]]:
    cleaned = str(raw_url or "").strip()
    if not cleaned or len(cleaned) > 2048 or any(ord(c) < 32 or ord(c) == 127 for c in cleaned):
        raise SecurityBoundaryError(
            "INVALID_COMPOSE_URL",
            "Compose 下载地址为空、过长或包含非法控制字符",
            int(HTTPStatus.BAD_REQUEST),
        )
    try:
        parsed = urllib.parse.urlsplit(cleaned)
        raw_port = parsed.port
    except ValueError as exc:
        raise SecurityBoundaryError(
            "INVALID_COMPOSE_URL",
            "Compose 下载地址格式无效",
            int(HTTPStatus.BAD_REQUEST),
        ) from exc
    if parsed.scheme.lower() != "https" or not parsed.netloc or not parsed.hostname:
        raise SecurityBoundaryError(
            "INVALID_COMPOSE_URL",
            "Compose 下载地址仅允许 https:// 协议且必须包含有效主机名",
            int(HTTPStatus.BAD_REQUEST),
        )
    if raw_port is not None and not (1 <= raw_port <= 65535):
        raise SecurityBoundaryError(
            "INVALID_COMPOSE_URL",
            "Compose 下载地址端口超出合法范围",
            int(HTTPStatus.BAD_REQUEST),
        )
    if "\\" in parsed.netloc or "\\" in parsed.hostname:
        raise SecurityBoundaryError(
            "INVALID_COMPOSE_URL",
            "Compose 下载地址主机名包含非法反斜杠",
            int(HTTPStatus.BAD_REQUEST),
        )
    if parsed.username or parsed.password:
        raise SecurityBoundaryError(
            "INVALID_COMPOSE_URL",
            "Compose 下载地址不允许内嵌认证凭据",
            int(HTTPStatus.BAD_REQUEST),
        )
    raw_host = parsed.hostname
    try:
        host = raw_host.strip("[]").encode("idna").decode("ascii").lower().rstrip(".")
    except UnicodeError as exc:
        raise SecurityBoundaryError(
            "INVALID_COMPOSE_URL",
            "Compose 下载地址主机名编码无效",
            int(HTTPStatus.BAD_REQUEST),
        ) from exc
    if not host or "%" in raw_host or "%" in host:
        raise SecurityBoundaryError(
            "INVALID_COMPOSE_URL",
            "Compose 下载地址主机名包含非法字符或作用域标识",
            int(HTTPStatus.BAD_REQUEST),
        )
    if (
        host in ("localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback")
        or host.endswith(".localhost")
        or host.endswith(".local")
        or host.endswith(".lan")
    ):
        raise SecurityBoundaryError(
            "SSRF_DOWNLOAD_DENIED",
            "禁止从本机或局域网内部域名下载 Compose 二进制文件",
            int(HTTPStatus.BAD_REQUEST),
        )

    def _assert_public_ip(ip_str: str) -> None:
        clean_ip = ip_str.split("%", 1)[0]
        ip_obj = ipaddress.ip_address(clean_ip)
        if any(is_forbidden_ssrf_ip(cand) for cand in unwrap_ip_addresses(ip_obj)):
            raise SecurityBoundaryError(
                "SSRF_DOWNLOAD_DENIED",
                "禁止向回环、私网、链路本地或非公网地址发起 Compose 下载请求",
                int(HTTPStatus.BAD_REQUEST),
            )

    port = int(raw_port) if raw_port is not None else 443
    # Preserve existing percent escapes and URL separators; http.client needs ASCII.
    request_target = urllib.parse.quote(parsed.path or "/", safe="/%:@!$&'()*+,;=-._~")
    if parsed.query:
        request_target += "?" + urllib.parse.quote(parsed.query, safe="/?%:@!$&'()*+,;=-._~")

    is_ip_literal = False
    try:
        _assert_public_ip(host)
        is_ip_literal = True
    except ValueError:
        pass

    pinned_addrs: list[tuple[int, int, int, str, tuple[Any, ...]]] = []
    if resolve_dns:
        try:
            infos = list(dns_resolver(host, port, 0, socket.SOCK_STREAM))
        except OSError as exc:
            raise SecurityBoundaryError(
                "COMPOSE_DOWNLOAD_FAILED",
                f"无法解析 Compose 下载源域名 {host}: {exc}",
                int(HTTPStatus.BAD_GATEWAY),
            ) from exc
        if not infos:
            raise SecurityBoundaryError(
                "COMPOSE_DOWNLOAD_FAILED",
                f"Compose 下载源域名 {host} 未返回可用 IP 地址",
                int(HTTPStatus.BAD_GATEWAY),
            )
        for family, socktype, proto, canonname, sockaddr in infos:
            if not sockaddr:
                continue
            raw_ip = str(sockaddr[0])
            _assert_public_ip(raw_ip)
            pinned_addrs.append((family, socktype, proto, canonname, sockaddr))
        if not pinned_addrs:
            raise SecurityBoundaryError(
                "COMPOSE_DOWNLOAD_FAILED",
                f"Compose 下载源域名 {host} 未解析到可连接地址",
                int(HTTPStatus.BAD_GATEWAY),
            )
    elif is_ip_literal:
        ip_obj = ipaddress.ip_address(host)
        fam = socket.AF_INET6 if isinstance(ip_obj, ipaddress.IPv6Address) else socket.AF_INET
        sockaddr = (host, port, 0, 0) if fam == socket.AF_INET6 else (host, port)
        pinned_addrs.append((fam, socket.SOCK_STREAM, 0, "", sockaddr))

    return cleaned, host, port, request_target, pinned_addrs


def _connect_pinned_compose_socket(
    pinned_addrs: list[tuple[int, int, int, str, tuple[Any, ...]]],
    timeout: float | None,
    source_address: tuple[str, int] | None = None,
) -> socket.socket:
    last_err: OSError | None = None
    for family, socktype, proto, _, sockaddr in pinned_addrs:
        sock: socket.socket | None = None
        try:
            sock = socket.socket(family, socktype, proto)
            if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT and timeout is not None:
                sock.settimeout(timeout)
            if source_address is not None:
                sock.bind(source_address)
            sock.connect(sockaddr)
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
    raise OSError("未找到可连接的已校验地址")


def _sha256_regular_file(path: Path, max_bytes: int = MAX_COMPOSE_DOWNLOAD_BYTES) -> str:
    """Stream-compute SHA-256 of an existing regular non-symlink file using O_NOFOLLOW + fstat parity."""
    try:
        st = path.lstat()
    except OSError as exc:
        raise SecurityBoundaryError(
            "COMPOSE_BINARY_INVALID_ARCH",
            f"无法读取 Compose 二进制元数据: {exc}",
            int(HTTPStatus.BAD_REQUEST),
        ) from exc
    if stat.S_ISLNK(st.st_mode):
        raise SecurityBoundaryError(
            "SYMLINK_FORBIDDEN",
            "Compose 二进制不能为符号链接",
            int(HTTPStatus.BAD_REQUEST),
        )
    if not stat.S_ISREG(st.st_mode):
        raise SecurityBoundaryError(
            "COMPOSE_BINARY_INVALID_ARCH",
            "Compose 目标不是有效的常规文件",
            int(HTTPStatus.BAD_REQUEST),
        )
    open_flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        open_flags |= os.O_NOFOLLOW
    if hasattr(os, "O_BINARY"):
        open_flags |= os.O_BINARY
    try:
        fd = os.open(path, open_flags)
    except OSError as exc:
        raise SecurityBoundaryError(
            "COMPOSE_BINARY_INVALID_ARCH",
            f"无法安全打开 Compose 二进制进行摘要校验: {exc}",
            int(HTTPStatus.BAD_REQUEST),
        ) from exc
    try:
        with os.fdopen(fd, "rb") as fp:
            fst = os.fstat(fp.fileno())
            if not stat.S_ISREG(fst.st_mode):
                raise SecurityBoundaryError(
                    "COMPOSE_BINARY_INVALID_ARCH",
                    "Compose 目标文件句柄不是常规文件",
                    int(HTTPStatus.BAD_REQUEST),
                )
            if st.st_ino and fst.st_ino and (st.st_dev, st.st_ino) != (fst.st_dev, fst.st_ino):
                raise SecurityBoundaryError(
                    "SYMLINK_FORBIDDEN",
                    "Compose 目标文件在摘要校验期间发生替换",
                    int(HTTPStatus.BAD_REQUEST),
                )
            if fst.st_size > max_bytes:
                raise SecurityBoundaryError(
                    "COMPOSE_DOWNLOAD_TOO_LARGE",
                    f"Compose 二进制体积超过上限（最大允许 {max_bytes // (1024 * 1024)} MiB）",
                    int(HTTPStatus.REQUEST_ENTITY_TOO_LARGE),
                )
            hasher = hashlib.sha256()
            total_bytes = 0
            while True:
                chunk = fp.read(65536)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > max_bytes:
                    raise SecurityBoundaryError(
                        "COMPOSE_DOWNLOAD_TOO_LARGE",
                        f"Compose 二进制体积超过上限（最大允许 {max_bytes // (1024 * 1024)} MiB）",
                        int(HTTPStatus.REQUEST_ENTITY_TOO_LARGE),
                    )
                hasher.update(chunk)
            return hasher.hexdigest().lower()
    except OSError as exc:
        raise SecurityBoundaryError(
            "COMPOSE_BINARY_INVALID_ARCH",
            f"读取 Compose 二进制计算 SHA-256 失败: {exc}",
            int(HTTPStatus.BAD_REQUEST),
        ) from exc


def _is_posix_ancestors_root_owned(start_dir: str) -> bool:
    """Verify every directory (or usr-merge symlink) from start_dir up to `/` is root-owned and non-writable."""
    seen: set[str] = set()
    cur = posixpath.normpath(start_dir)
    while cur and cur not in seen:
        seen.add(cur)
        st = os.lstat(cur)
        if st.st_uid != 0:
            return False
        if stat.S_ISDIR(st.st_mode):
            if (st.st_mode & 0o022) != 0:
                return False
        elif not stat.S_ISLNK(st.st_mode):
            return False
        if cur == "/":
            break
        cur = posixpath.dirname(cur)
    return "/" in seen


def _is_trusted_host_compose_binary(
    raw_path: str,
    allowed_dirs: tuple[str, ...],
    *,
    exclude_dir: Path | None = None,
    enforce_posix_ownership: bool | None = None,
) -> bool:
    """Verify host Docker/Compose CLI binary resides in an allowed system dir with root-only write chain."""
    cleaned = (raw_path or "").strip()
    if not cleaned or "\x00" in cleaned or not cleaned.startswith("/"):
        return False
    raw_norm = posixpath.normpath(cleaned)
    raw_parent = posixpath.dirname(raw_norm)
    allowed_norm = {posixpath.normpath(d) for d in allowed_dirs}
    if raw_parent not in allowed_norm:
        return False

    try:
        real_candidate = os.path.realpath(raw_norm)
        real_norm = posixpath.normpath(real_candidate) if real_candidate.startswith("/") else real_candidate
        allowed_real = set(allowed_norm)
        for d in allowed_norm:
            resolved_d = os.path.realpath(d)
            if resolved_d.startswith("/"):
                allowed_real.add(posixpath.normpath(resolved_d))
        if not real_norm.startswith("/") or posixpath.dirname(real_norm) not in allowed_real:
            return False

        if exclude_dir is not None:
            ex_candidates: list[str] = []
            raw_ex = str(exclude_dir).replace("\\", "/")
            if raw_ex.startswith("/"):
                ex_candidates.append(posixpath.normpath(raw_ex))
            real_ex = os.path.realpath(str(exclude_dir)).replace("\\", "/")
            if real_ex.startswith("/"):
                ex_candidates.append(posixpath.normpath(real_ex))
            for ex in ex_candidates:
                ex_prefix = "/" if ex == "/" else ex.rstrip("/") + "/"
                if raw_norm == ex or raw_norm.startswith(ex_prefix) or real_norm == ex or real_norm.startswith(ex_prefix):
                    return False

        lstat_raw = os.lstat(raw_norm)
        st_real = os.lstat(real_norm)
        if not stat.S_ISREG(st_real.st_mode):
            return False
        if not os.access(real_norm, os.X_OK):
            return False

        check_posix = (os.name == "posix") if enforce_posix_ownership is None else bool(enforce_posix_ownership)
        if check_posix:
            if stat.S_ISLNK(lstat_raw.st_mode) and lstat_raw.st_uid != 0:
                return False
            if (
                st_real.st_uid != 0
                or (st_real.st_mode & 0o022) != 0
                or (st_real.st_mode & 0o6000) != 0
                or (st_real.st_mode & 0o111) == 0
            ):
                return False
            if not _is_posix_ancestors_root_owned(raw_parent):
                return False
            real_parent = posixpath.dirname(real_norm)
            if real_parent != raw_parent and not _is_posix_ancestors_root_owned(real_parent):
                return False
        return True
    except OSError:
        return False


def verify_elf64_aarch64_binary(binary_path: Path) -> None:
    if binary_path.is_symlink() or not binary_path.is_file():
        raise SecurityBoundaryError(
            "COMPOSE_BINARY_INVALID_ARCH",
            "下载的 Compose 文件缺失或为非法符号链接",
            int(HTTPStatus.BAD_REQUEST),
        )
    try:
        with binary_path.open("rb") as fp:
            header = fp.read(20)
    except OSError as exc:
        raise SecurityBoundaryError(
            "COMPOSE_BINARY_INVALID_ARCH",
            f"无法读取已下载的 Compose 二进制头: {exc}",
            int(HTTPStatus.BAD_REQUEST),
        ) from exc
    _verify_elf64_aarch64_header(header)


def _verify_elf64_aarch64_header(header: bytes) -> None:
    if len(header) < 20 or header[:4] != b"\x7fELF":
        raise SecurityBoundaryError(
            "COMPOSE_BINARY_INVALID_ARCH",
            "下载的文件不是有效的 ELF 可执行文件（魔数校验失败）",
            int(HTTPStatus.BAD_REQUEST),
        )
    ei_class = header[4]
    ei_data = header[5]
    if ei_class != 2 or ei_data not in (1, 2):
        raise SecurityBoundaryError(
            "COMPOSE_BINARY_INVALID_ARCH",
            "下载的文件不是 64 位 ELF 可执行文件（EI_CLASS 必须为 ELFCLASS64）",
            int(HTTPStatus.BAD_REQUEST),
        )
    endian = "little" if ei_data == 1 else "big"
    e_machine = int.from_bytes(header[18:20], endian)
    if e_machine != 183:
        raise SecurityBoundaryError(
            "COMPOSE_BINARY_INVALID_ARCH",
            f"下载的 ELF 二进制架构不匹配（期望 AArch64/e_machine=183，实际 {e_machine}）",
            int(HTTPStatus.BAD_REQUEST),
        )


@contextmanager
def _open_compose_response(
    url: str,
    timeout_sec: float,
    dns_resolver: Callable[..., Any],
    *,
    byte_range: str = "",
    cancelled: Callable[[], bool] | None = None,
) -> Iterator[tuple[http.client.HTTPResponse, str]]:
    current_url = url
    ssl_ctx = ssl.create_default_context()
    headers = {"User-Agent": "xiaomi-nas-plugin-hub-dockerctl/1.0", "Accept": "application/octet-stream, */*",
               "Accept-Encoding": "identity", "Connection": "close"}
    if byte_range:
        headers["Range"] = byte_range
    for hop in range(MAX_COMPOSE_REDIRECTS + 1):
        if cancelled and cancelled():
            raise TimeoutError
        clean_url, host, port, req_target, pinned_addrs = validate_compose_download_url(
            current_url,
            resolve_dns=True,
            dns_resolver=dns_resolver,
        )

        class _PinnedHTTPSConnection(http.client.HTTPSConnection):
            def connect(self) -> None:
                if cancelled and cancelled():
                    raise TimeoutError
                raw_sock = _connect_pinned_compose_socket(
                    pinned_addrs,
                    self.timeout,
                    self.source_address,
                )
                self.sock = self._context.wrap_socket(raw_sock, server_hostname=self.host)

        conn = _PinnedHTTPSConnection(host, port, timeout=timeout_sec, context=ssl_ctx)
        try:
            conn.request("GET", req_target, headers=headers)
            with closing(conn.getresponse()) as resp:
                if resp.status in (301, 302, 303, 307, 308):
                    location = (resp.getheader("Location") or "").strip()
                    if not location or hop >= MAX_COMPOSE_REDIRECTS:
                        raise SecurityBoundaryError(
                            "COMPOSE_DOWNLOAD_FAILED", "Compose 下载重定向次数过多或缺少目标地址",
                            int(HTTPStatus.BAD_GATEWAY),
                        )
                    current_url = urllib.parse.urljoin(clean_url, location)
                    continue
                if resp.status != 200 and not (byte_range and resp.status == 206):
                    raise SecurityBoundaryError(
                        "COMPOSE_DOWNLOAD_FAILED", f"下载 Compose 二进制失败（上游 HTTP {resp.status}）",
                        int(HTTPStatus.BAD_GATEWAY),
                    )
                yield resp, clean_url
                return
        except SecurityBoundaryError:
            raise
        except ssl.SSLError as exc:
            raise SecurityBoundaryError(
                "COMPOSE_TLS_VERIFY_FAILED",
                f"Compose 下载源 TLS 证书校验失败: {exc}",
                int(HTTPStatus.BAD_GATEWAY),
            ) from exc
        except (OSError, http.client.HTTPException) as exc:
            raise SecurityBoundaryError(
                "COMPOSE_DOWNLOAD_FAILED",
                f"下载 Compose 二进制网络异常: {exc}",
                int(HTTPStatus.BAD_GATEWAY),
            ) from exc
        finally:
            try:
                conn.close()
            except OSError:
                pass
    raise SecurityBoundaryError(
        "COMPOSE_DOWNLOAD_FAILED",
        "Compose 下载未能完成",
        int(HTTPStatus.BAD_GATEWAY),
    )


def _probe_compose_download_source(
    url: str,
    deadline: float,
    stopped: threading.Event,
    mark_valid: Callable[[], None],
    dns_resolver: Callable[..., Any],
) -> None:
    def cancelled() -> bool:
        return stopped.is_set() or time.monotonic() >= deadline

    end = COMPOSE_PROBE_BYTES - 1
    with _open_compose_response(
        url, max(0.001, deadline - time.monotonic()), dns_resolver,
        byte_range=f"bytes=0-{end}", cancelled=cancelled,
    ) as (resp, _):
        if resp.status == 206:
            span = re.fullmatch(rf"bytes 0-{end}/([0-9]{{1,10}}|\*)", resp.getheader("Content-Range") or "", re.I)
            if not span or (span[1] != "*" and not COMPOSE_PROBE_BYTES <= int(span[1]) <= MAX_COMPOSE_DOWNLOAD_BYTES):
                raise SecurityBoundaryError("COMPOSE_DOWNLOAD_FAILED", "下载源返回了错误的文件范围", 502)
        header = bytearray()
        received = 0
        while received < COMPOSE_PROBE_BYTES:
            if cancelled():
                raise TimeoutError
            chunk = resp.read1(min(64 * 1024, COMPOSE_PROBE_BYTES - received))
            if not chunk:
                raise SecurityBoundaryError("COMPOSE_DOWNLOAD_FAILED", "下载源返回的 Compose 文件样本不完整", 502)
            received += len(chunk)
            if len(header) < 20:
                header.extend(chunk[:20 - len(header)])
                if len(header) == 20:
                    _verify_elf64_aarch64_header(header)
                    mark_valid()


def select_compose_download_sources(*, dns_resolver: Callable[..., Any] = socket.getaddrinfo) -> list[str]:
    """Race identical file prefixes; keep slow or untested candidates for full-download fallback."""
    deadline = time.monotonic() + COMPOSE_PROBE_TIMEOUT_SEC
    stopped = threading.Event()
    updates: queue.Queue[tuple[str, str, str]] = queue.Queue()

    def worker(url: str) -> None:
        try:
            _probe_compose_download_source(
                url, deadline, stopped, lambda: updates.put(("valid", url, "")), dns_resolver,
            )
            updates.put(("ready", url, ""))
        except TimeoutError:
            updates.put(("timeout", url, ""))
        except SecurityBoundaryError as exc:
            if isinstance(exc.__cause__, TimeoutError):
                updates.put(("timeout", url, ""))
            else:
                updates.put(("failed", url, exc.message))

    for url in COMPOSE_DOWNLOAD_SOURCES:
        threading.Thread(target=worker, args=(url,), daemon=True).start()
    valid: list[str] = []
    failures: dict[str, str] = {}
    pending = set(COMPOSE_DOWNLOAD_SOURCES)
    winner = None
    try:
        while pending:
            try:
                state, url, detail = updates.get(timeout=max(0, deadline - time.monotonic()))
            except queue.Empty:
                break
            if state == "valid":
                valid.append(url)
                continue
            pending.discard(url)
            if state == "ready":
                winner = url
                break
            if state == "failed":
                failures[url] = detail
    finally:
        stopped.set()

    order = ([winner] if winner else []) + valid + list(COMPOSE_DOWNLOAD_SOURCES)
    candidates = [url for url in dict.fromkeys(order) if url not in failures]
    if not candidates:
        reasons = "；".join(f"{COMPOSE_DOWNLOAD_SOURCES[url]}：{reason}" for url, reason in failures.items())
        raise SecurityBoundaryError("COMPOSE_DOWNLOAD_FAILED", f"所有 Compose 下载源探测失败：{reasons}", 502)
    return candidates


def download_compose_binary_to_file(
    url: str,
    dest_tmp: Path,
    max_bytes: int = MAX_COMPOSE_DOWNLOAD_BYTES,
    *,
    timeout_sec: float = 30.0,
    total_timeout_sec: float = 900.0,
    dns_resolver: Callable[..., Any] = socket.getaddrinfo,
    progress_cb: Callable[[int, int | None], None] | None = None,
) -> tuple[str, int, str]:
    deadline = time.monotonic() + total_timeout_sec
    with _open_compose_response(url, min(timeout_sec, total_timeout_sec), dns_resolver) as (resp, clean_url):
        raw_cl = (resp.getheader("Content-Length") or "").strip()
        expected_bytes: int | None = None
        if raw_cl:
            try:
                parsed_cl = int(raw_cl)
                if parsed_cl > max_bytes:
                    raise SecurityBoundaryError(
                        "COMPOSE_DOWNLOAD_TOO_LARGE",
                        f"Compose 二进制体积超过上限（最大允许 {max_bytes // (1024 * 1024)} MiB）",
                        int(HTTPStatus.REQUEST_ENTITY_TOO_LARGE),
                    )
                if parsed_cl >= 0:
                    expected_bytes = parsed_cl
            except ValueError:
                pass
        hasher = hashlib.sha256()
        total_bytes = 0
        last_cb_mono = 0.0
        open_flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        if hasattr(os, "O_NOFOLLOW"):
            open_flags |= os.O_NOFOLLOW
        if hasattr(os, "O_BINARY"):
            open_flags |= os.O_BINARY
        fd = os.open(dest_tmp, open_flags, 0o600)
        try:
            with os.fdopen(fd, "wb") as out_fp:
                while True:
                    if time.monotonic() >= deadline:
                        raise SecurityBoundaryError("COMPOSE_DOWNLOAD_TIMEOUT", "Compose 二进制下载总时限已到，请重试", int(HTTPStatus.GATEWAY_TIMEOUT))
                    # read1 permits a deadline check after each received block,
                    # rather than waiting for an entire requested buffer.
                    chunk = resp.read1(65536) if hasattr(resp, "read1") else resp.read(65536)
                    if time.monotonic() >= deadline:
                        raise SecurityBoundaryError("COMPOSE_DOWNLOAD_TIMEOUT", "Compose 二进制下载总时限已到，请重试", int(HTTPStatus.GATEWAY_TIMEOUT))
                    if not chunk:
                        break
                    total_bytes += len(chunk)
                    if total_bytes > max_bytes:
                        raise SecurityBoundaryError(
                            "COMPOSE_DOWNLOAD_TOO_LARGE",
                            f"Compose 二进制体积超过上限（最大允许 {max_bytes // (1024 * 1024)} MiB）",
                            int(HTTPStatus.REQUEST_ENTITY_TOO_LARGE),
                        )
                    hasher.update(chunk)
                    out_fp.write(chunk)
                    if progress_cb is not None:
                        now_mono = time.monotonic()
                        if now_mono - last_cb_mono >= 0.2:
                            last_cb_mono = now_mono
                            try:
                                progress_cb(total_bytes, expected_bytes)
                            except Exception:
                                pass
                if expected_bytes is not None and total_bytes != expected_bytes:
                    raise SecurityBoundaryError(
                        "COMPOSE_DOWNLOAD_FAILED", "Compose 文件下载不完整，请重试",
                        int(HTTPStatus.BAD_GATEWAY),
                    )
                if progress_cb is not None and total_bytes > 0:
                    try:
                        progress_cb(total_bytes, expected_bytes)
                    except Exception:
                        pass
                out_fp.flush()
                os.fsync(out_fp.fileno())
        except Exception:
            try:
                dest_tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        if total_bytes <= 0:
            try:
                dest_tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise SecurityBoundaryError(
                "COMPOSE_DOWNLOAD_FAILED",
                "下载的 Compose 文件内容为空",
                int(HTTPStatus.BAD_GATEWAY),
            )
        return hasher.hexdigest(), total_bytes, clean_url


def _parse_compose_version_output(stdout: str) -> str:
    for line in (stdout or "").splitlines():
        cleaned = line.strip()
        if not cleaned:
            continue
        match = COMPOSE_VERSION_TOKEN_RE.search(cleaned)
        if match:
            tok = match.group(0)
            return tok if tok.startswith("v") else f"v{tok}"
        return cleaned[:80]
    return ""

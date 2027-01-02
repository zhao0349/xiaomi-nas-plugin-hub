"""Pinned HTTPS transport, redirect validation, and official mirror URL builders."""

from __future__ import annotations

import functools
import http.client
import ipaddress
import socket
import string
import urllib.request
from collections.abc import Callable, Sequence
from contextlib import suppress
from typing import Any
from urllib.parse import quote, urljoin, urlsplit

from .manifest import (
    DEFAULT_GITHUB_MIRROR_PREFIXES,
    GITHUB_ALLOWED_HOSTS,
    _validate_public_hostname,
    is_allowed_cnb_host,
    normalize_github_mirror_prefix,
    validate_github_mirrors,
)
from .security import SecurityBoundaryError
from .version import HUB_VERSION

PROJECT_SLUG = "zhao0349/xiaomi-nas-plugin-hub"
GITHUB_REPOSITORY_URL = f"https://github.com/{PROJECT_SLUG}"
CNB_REPOSITORY_URL = f"https://cnb.cool/{PROJECT_SLUG}"
COMPAT_CATALOG_BRANCH = "catalog"
DECLARATIVE_CATALOG_BRANCH = "catalog-v2"
GITHUB_RAW_CATALOG = f"https://raw.githubusercontent.com/{PROJECT_SLUG}/{COMPAT_CATALOG_BRANCH}"
CNB_RAW_CATALOG = f"{CNB_REPOSITORY_URL}/-/git/raw/{COMPAT_CATALOG_BRANCH}"
GITHUB_RAW_CATALOG_V2 = f"https://raw.githubusercontent.com/{PROJECT_SLUG}/{DECLARATIVE_CATALOG_BRANCH}"
GITHUB_RAW_STABLE = f"https://raw.githubusercontent.com/{PROJECT_SLUG}/hub-stable"
CNB_RAW_STABLE = f"{CNB_REPOSITORY_URL}/-/git/raw/hub-stable"
MIRROR_LABELS = {
    CNB_REPOSITORY_URL: "CNB",
    GITHUB_REPOSITORY_URL: "GitHub",
}


def apply_github_mirror_prefix(prefix: str, github_url: str) -> str:
    """Prefix a GitHub release or raw URL with a validated HTTPS acceleration prefix."""
    norm = normalize_github_mirror_prefix(prefix)
    if not github_url.startswith(("https://github.com/", "https://raw.githubusercontent.com/")):
        raise ValueError(f"Only GitHub URLs may be prefixed: {github_url!r}")
    return f"{norm}/{github_url}"


def mirror_proxy_label(prefix: str) -> str:
    """Return a concise user-facing label for a GitHub acceleration prefix."""
    host = (urlsplit(prefix).hostname or prefix).lower()
    return f"加速源 ({host})"


def url_matches_proxy_prefix(url: str, prefixes: Sequence[str]) -> bool:
    """Return True if url begins with one of the approved acceleration prefixes + GitHub URL."""
    for item in prefixes:
        try:
            norm = normalize_github_mirror_prefix(item)
        except ValueError:
            continue
        if url.startswith(f"{norm}/https://github.com/") or url.startswith(f"{norm}/https://raw.githubusercontent.com/"):
            return True
    return False


def cnb_release_asset_url(tag: str, asset_name: str) -> str:
    """Build the public CNB Release asset download URL."""
    return f"{CNB_REPOSITORY_URL}/-/releases/download/{tag}/{asset_name}"


def github_release_asset_url(tag: str, asset_name: str) -> str:
    """Build the origin GitHub Release asset download URL."""
    return f"{GITHUB_REPOSITORY_URL}/releases/download/{tag}/{asset_name}"


def official_release_candidates(
    tag: str,
    asset_name: str,
    *,
    github_mirrors: Sequence[str] | None = None,
) -> list[tuple[str, str]]:
    """Return ordered official release asset candidates: CNB -> dynamic proxies -> GitHub."""
    mirrors = (
        list(DEFAULT_GITHUB_MIRROR_PREFIXES)
        if github_mirrors is None
        else validate_github_mirrors(github_mirrors)
    )
    github_url = github_release_asset_url(tag, asset_name)
    return [
        ("CNB", cnb_release_asset_url(tag, asset_name)),
        *((mirror_proxy_label(prefix), apply_github_mirror_prefix(prefix, github_url)) for prefix in mirrors),
        ("GitHub", github_url),
    ]


def official_raw_candidates(
    branch: str,
    rel_path: str,
    *,
    github_mirrors: Sequence[str] | None = None,
) -> list[tuple[str, str]]:
    """Return ordered official raw file candidates: CNB (when synced) -> dynamic proxies -> GitHub."""
    mirrors = (
        list(DEFAULT_GITHUB_MIRROR_PREFIXES)
        if github_mirrors is None
        else validate_github_mirrors(github_mirrors)
    )
    clean_rel = rel_path.lstrip("/")
    github_url = f"https://raw.githubusercontent.com/{PROJECT_SLUG}/{branch}/{clean_rel}"
    candidates: list[tuple[str, str]] = []
    # CNB currently mirrors the compat catalog/stable branches, not catalog-v2.
    if branch != DECLARATIVE_CATALOG_BRANCH:
        candidates.append(("CNB", f"{CNB_REPOSITORY_URL}/-/git/raw/{branch}/{clean_rel}"))
    candidates.extend(
        (mirror_proxy_label(prefix), apply_github_mirror_prefix(prefix, github_url)) for prefix in mirrors
    )
    candidates.append(("GitHub", github_url))
    return candidates


def _resolve_public_addresses(
    hostname: str,
    port: int = 443,
    *,
    error_factory: Callable[[str], Exception] | None = None,
) -> list[tuple[Any, ...]]:
    make_err = error_factory or (
        lambda message: SecurityBoundaryError("UPDATE_REDIRECT_DENIED", message, 502)
    )
    try:
        host = _validate_public_hostname(hostname)
    except ValueError as exc:
        raise make_err("下载加速源地址无效或不允许使用内网地址。") from exc
    addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not addresses:
        raise make_err("无法解析下载加速源的公网地址。")
    for info in addresses:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global or ip.is_multicast:
            raise make_err("下载加速源禁止解析或跳转到内网地址。")
    return addresses


def _assert_public_host(
    hostname: str,
    *,
    error_factory: Callable[[str], Exception] | None = None,
) -> None:
    _resolve_public_addresses(hostname, 443, error_factory=error_factory)


class _PublicHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS connection pinning DNS resolution to verified global public IP addresses."""

    def __init__(
        self,
        host: str,
        port: int | None = None,
        *,
        timeout: Any = socket._GLOBAL_DEFAULT_TIMEOUT,
        source_address: Any = None,
        context: Any = None,
        blocksize: int = 8192,
        error_factory: Callable[[str], Exception] | None = None,
    ) -> None:
        super().__init__(
            host,
            port=port,
            timeout=timeout,
            source_address=source_address,
            context=context,
            blocksize=blocksize,
        )
        self._error_factory = error_factory or (
            lambda message: SecurityBoundaryError("UPDATE_REDIRECT_DENIED", message, 502)
        )

    def connect(self) -> None:
        port = 443 if self.port is None else self.port
        if port != 443:
            raise self._error_factory("下载加速源仅允许标准 HTTPS 端口。")
        addresses = _resolve_public_addresses(self.host, port, error_factory=self._error_factory)
        last_exc: OSError | None = None
        sock: socket.socket | None = None
        for family, socktype, protocol, _, address in addresses:
            candidate = None
            try:
                candidate = socket.socket(family, socktype, protocol)
                if self.timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                    candidate.settimeout(self.timeout)
                if self.source_address:
                    candidate.bind(self.source_address)
                candidate.connect(address)
                sock = candidate
                break
            except OSError as exc:
                last_exc = exc
                if candidate is not None:
                    with suppress(OSError):
                        candidate.close()
        if sock is None:
            if last_exc is not None:
                raise last_exc
            raise OSError("无法连接下载加速源")
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except Exception:
            with suppress(OSError):
                sock.close()
            raise


class _PublicHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, *, error_factory: Callable[[str], Exception] | None = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._error_factory = error_factory

    def https_open(self, req):
        return self.do_open(
            functools.partial(_PublicHTTPSConnection, error_factory=self._error_factory),
            req,
            context=self._context,
        )


class ReleaseRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Restrict official release redirects to GitHub, CNB/COS, or public HTTPS acceleration targets."""

    def __init__(
        self,
        error_factory: Callable[[str], Exception] | None = None,
        *,
        allowed_proxy_prefixes: Sequence[str] = (),
        max_redirections: int = 5,
        check_public_ip: bool = True,
    ) -> None:
        super().__init__()
        self._error_factory = error_factory or (
            lambda message: SecurityBoundaryError("UPDATE_REDIRECT_DENIED", message, 502)
        )
        self._allowed_proxy_prefixes = tuple(allowed_proxy_prefixes)
        self.max_redirections = max_redirections
        self._check_public_ip = check_public_ip

    def http_error_302(self, req, fp, code, msg, headers):
        # Redirect bodies are not used by release downloads. urllib's default
        # reads the entire old body before opening the next URL.
        location = headers.get("Location") or headers.get("URI")
        if not location:
            return None
        newurl = urljoin(req.full_url, quote(location, safe=string.punctuation, encoding="iso-8859-1"))
        try:
            new = self.redirect_request(req, fp, code, msg, headers, newurl)
            if new is None:
                return None
            visited = getattr(req, "redirect_dict", {})
            if sum(visited.values()) >= self.max_redirections or visited.get(newurl, 0) >= self.max_repeats:
                raise self._error_factory("发行附件跳转次数过多。")
            visited[newurl] = visited.get(newurl, 0) + 1
            new.redirect_dict = visited
        except Exception:
            fp.close()
            raise
        fp.close()
        return self.parent.open(new, timeout=req.timeout)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        target_host = (target.hostname or "").lower().rstrip(".")
        if (
            target.scheme != "https"
            or not target_host
            or target.username is not None
            or target.password is not None
            or target.port is not None
        ):
            raise self._error_factory("发行附件跳转到了非项目下载服务。")

        src_host = (urlsplit(req.full_url).hostname or "").lower().rstrip(".")
        is_proxy_chain = bool(getattr(req, "_xmhub_proxy_request", False)) or (
            bool(self._allowed_proxy_prefixes) and url_matches_proxy_prefix(req.full_url, self._allowed_proxy_prefixes)
        )
        if is_proxy_chain:
            try:
                _validate_public_hostname(target_host)
            except ValueError as exc:
                raise self._error_factory("加速源跳转到了非法的目标地址。") from exc
            if self._check_public_ip:
                _assert_public_host(target_host, error_factory=self._error_factory)
            redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
            if redirected is not None:
                setattr(redirected, "_xmhub_proxy_request", True)
            return redirected

        if src_host in GITHUB_ALLOWED_HOSTS:
            if target_host not in GITHUB_ALLOWED_HOSTS:
                raise self._error_factory("发行附件跳转到了非项目下载服务。")
        elif is_allowed_cnb_host(src_host):
            if not is_allowed_cnb_host(target_host):
                raise self._error_factory("发行附件跳转到了非项目下载服务。")
        else:
            raise self._error_factory("发行附件跳转到了非项目下载服务。")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_release_url(
    url: str,
    *,
    timeout: float = 15,
    headers: dict[str, str] | None = None,
    redirect_handler: urllib.request.HTTPRedirectHandler | None = None,
    allowed_proxy_prefixes: Sequence[str] | None = None,
):
    """Open an official release/mirror URL with bounded redirect and SSRF validation."""
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    prefixes = tuple(allowed_proxy_prefixes or ())
    is_proxy = bool(prefixes) and url_matches_proxy_prefix(url, prefixes)
    error_factory = getattr(redirect_handler, "_error_factory", None) or (
        lambda message: SecurityBoundaryError("UPDATE_REDIRECT_DENIED", message, 502)
    )
    if (
        parsed.scheme != "https"
        or not host
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port is not None
        or (not is_proxy and host not in GITHUB_ALLOWED_HOSTS and not is_allowed_cnb_host(host))
    ):
        raise error_factory("仅允许访问项目官方或已签名的加速下载源。")

    req_headers = {"User-Agent": f"Xiaomi-NAS-Plugin-Hub/{HUB_VERSION}", **(headers or {})}
    request = urllib.request.Request(url, headers=req_headers)
    if is_proxy:
        setattr(request, "_xmhub_proxy_request", True)
        handler = redirect_handler if redirect_handler is not None else ReleaseRedirectHandler(
            allowed_proxy_prefixes=prefixes
        )
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _PublicHTTPSHandler(error_factory=error_factory),
            handler,
        ).open(request, timeout=timeout)
    handler = redirect_handler if redirect_handler is not None else ReleaseRedirectHandler()
    return urllib.request.build_opener(handler).open(request, timeout=timeout)


def is_official_mirror_url(url: str, *, allowed_proxy_prefixes: Sequence[str] = ()) -> bool:
    """Return True if url targets GitHub release/raw hosts, CNB mirror, or approved proxy prefixes."""
    hostname = (urlsplit(url).hostname or "").lower()
    if hostname in {"github.com", "raw.githubusercontent.com", "codeload.github.com"}:
        return True
    if url.startswith(CNB_REPOSITORY_URL + "/"):
        return True
    return bool(allowed_proxy_prefixes) and url_matches_proxy_prefix(url, allowed_proxy_prefixes)

"""Subscribed plugin catalogs. The subscription binds an HTTPS location to a P-256 publisher."""

from __future__ import annotations

import base64
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import http.client
import ipaddress
from pathlib import Path
import re
import socket
import ssl
import tempfile
import time
from urllib.parse import urlsplit

from .installer import HubError
from .manifest import load_verified_catalog
from .security import SecurityBoundaryError, atomic_write_private_json, ensure_private_dir, read_private_json
from .signing import SignatureError, public_key_der_sha256, require_p256_public_key

OFFICIAL = "official"
OFFICIAL_NAME = "内置第一方源"
RAW_CATALOG = "https://raw.githubusercontent.com/zhao0349/xiaomi-nas-plugin-hub/catalog"
CATALOG_LIMIT = 2 * 1024 * 1024
SOURCE_ERRORS = (OSError, http.client.HTTPException, ValueError, SignatureError, SecurityBoundaryError)


def subscription_url(value: str) -> str:
    parts = urlsplit(value)
    if (len(value) > 2048 or parts.scheme != "https" or not parts.hostname or parts.netloc != parts.hostname
            or parts.query or parts.fragment or not re.fullmatch(r"[a-z0-9.-]+", parts.hostname)
            or not re.fullmatch(r"/(?:[a-zA-Z0-9_.~-]+/)*catalog\.json", parts.path)
            or any(part in (".", "..") for part in parts.path.split("/"))):
        raise ValueError("请输入以 /catalog.json 结尾的 HTTPS 清单地址。")
    return parts.geturl()


@contextmanager
def open_static_url(url: str):
    """Connect to a checked public address and verify TLS against the subscribed host."""
    target = urlsplit(url)
    host = target.hostname
    addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(info[4][0]).is_global
                            or ipaddress.ip_address(info[4][0]).is_multicast for info in addresses):
        raise ValueError("静态软件源必须使用公网 HTTPS 地址。")
    sock = None
    for family, socktype, protocol, _, address in addresses:
        sock = socket.socket(family, socktype, protocol)
        sock.settimeout(15)
        try:
            sock.connect(address)
            break
        except OSError:
            sock.close()
    else:
        raise OSError("无法连接软件源")
    conn = http.client.HTTPSConnection(host, timeout=15)
    try:
        conn.sock = ssl.create_default_context().wrap_socket(sock, server_hostname=host)
        conn.request("GET", target.path, headers={"User-Agent": "Xiaomi-NAS-Plugin-Hub"})
        with conn.getresponse() as response:
            if response.status != 200:
                raise OSError(f"软件源返回 HTTP {response.status}")
            yield response
    finally:
        conn.close()
        sock.close()


@dataclass(frozen=True)
class Source:
    id: str
    name: str
    url: str
    fingerprint: str
    pem: str = ""
    enabled: bool = True

    @property
    def base(self) -> str:
        return self.url.rsplit("/", 1)[0]

    def asset_url(self, package: dict) -> str:
        parts = urlsplit(self.url)
        if parts.hostname == "raw.githubusercontent.com":
            owner, repo, _branch, *_ = parts.path.strip("/").split("/")
            return f"https://github.com/{owner}/{repo}/releases/download/{package['releaseTag']}/{package['assetName']}"
        return f"{self.base}/assets/{package['assetName']}"

    def public(self) -> dict:
        return {k: v for k, v in vars(self).items() if k != "pem"}


class MarketSources:
    def __init__(self, installer, read_asset):
        self.installer = installer
        self.read_asset = read_asset
        self.directory = installer.hub_root / "market-sources"
        self.settings = self.directory / "subscriptions.json"
        self.snapshots: dict[str, tuple[float, dict, str | None]] = {}

    def list(self) -> list[Source]:
        subscriptions = read_private_json(self.settings, default=[])
        official = Source(OFFICIAL, OFFICIAL_NAME, RAW_CATALOG + "/catalog.json",
                          self.installer._key_fingerprint(self.installer.public_key) or "")
        return [official, *(Source(**item) for item in subscriptions)]

    def save(self, sources: list[Source]) -> None:
        ensure_private_dir(self.directory)
        atomic_write_private_json(self.settings, [vars(s) for s in sources if s.id != OFFICIAL])

    def _verify(self, directory, source, payload, signature):
        (directory / "catalog.json").write_bytes(payload)
        (directory / "catalog.json.sig").write_bytes(signature)
        key = self.installer.public_key
        if source.id != OFFICIAL:
            key = directory / "source.pem"
            key.write_text(source.pem, encoding="ascii")
        try:
            catalog = load_verified_catalog(directory, key)
        except (TypeError, KeyError) as exc:
            raise ValueError("软件源清单字段无效。") from exc
        if source.id != OFFICIAL:
            for pkg in catalog["packages"]:
                if not all(isinstance(pkg.get(field), str) and pkg[field]
                           for field in ("id", "name", "category", "summary", "releaseTag", "assetName", "iconSha256")):
                    raise ValueError("软件源缺少插件描述或下载信息。")
        return catalog

    def _cache(self, source_id: str, payload: bytes, signature: bytes) -> None:
        atomic_write_private_json(self.directory / (source_id + ".json"),
                                  [base64.b64encode(b).decode("ascii") for b in (payload, signature)])

    def snapshot(self, source: Source, *, force: bool = False) -> tuple[dict, str | None]:
        previous = self.snapshots.get(source.id)
        if not force and previous and time.monotonic() < previous[0]:
            return previous[1], previous[2]
        ensure_private_dir(self.directory)
        cache_file = self.directory / (source.id + ".json")
        error = None
        with tempfile.TemporaryDirectory(dir=self.directory) as tmp:
            directory = Path(tmp)
            try:
                payload = self.read_asset(source.url, CATALOG_LIMIT)
                signature = self.read_asset(source.url + ".sig", 16384)
                catalog = self._verify(directory, source, payload, signature)
                self._cache(source.id, payload, signature)
            except SOURCE_ERRORS:
                error = "暂时无法获取或验证清单，显示上次已验证的清单或本机安装记录。"
                if previous:
                    catalog = previous[1]
                else:
                    catalog = {"schemaVersion": 1, "packages": []}
                    try:
                        data = read_private_json(cache_file, max_bytes=3 * 1024 * 1024)
                        if data is not None:
                            catalog = self._verify(directory, source, *(base64.b64decode(s, validate=True) for s in data))
                        elif source.id == OFFICIAL:
                            catalog = load_verified_catalog(self.installer.catalog_dir, self.installer.public_key)
                    except SOURCE_ERRORS:
                        pass
        self.snapshots[source.id] = (time.monotonic() + (30 if error else 120), catalog, error)
        return catalog, error

    def inspect(self, raw_url: str, confirmed_fingerprint: str | None = None) -> Source:
        try:
            url = subscription_url(raw_url.strip())
            if urlsplit(url).hostname == "raw.githubusercontent.com" and len(urlsplit(url).path.strip("/").split("/")) < 4:
                raise ValueError("GitHub 清单地址必须包含仓库和分支。")
            if any(s.url == url for s in self.list()):
                raise HubError("此软件源已添加。更换签名公钥请先移除旧源。", code="SOURCE_EXISTS", status_code=409)
            ensure_private_dir(self.directory)
            with tempfile.TemporaryDirectory(dir=self.directory) as tmp:
                directory = Path(tmp)
                key = directory / "source.pem"
                pem = self.read_asset(url.rsplit("/", 1)[0] + "/source-public.pem", 16384).decode("ascii")
                key.write_text(pem, encoding="ascii")
                require_p256_public_key(key)
                fingerprint = public_key_der_sha256(key)
                if confirmed_fingerprint is not None and confirmed_fingerprint != fingerprint:
                    raise HubError("软件源公钥已变化，请重新预览并核对指纹。", code="SOURCE_KEY_CHANGED", status_code=409)
                source_id = hashlib.sha256((url + "\n" + fingerprint).encode()).hexdigest()
                source = Source(source_id, "", url, fingerprint, pem)
                payload, signature = self.read_asset(url, CATALOG_LIMIT), self.read_asset(url + ".sig", 16384)
                doc = self._verify(directory, source, payload, signature)
                name = doc.get("name") or urlsplit(url).hostname
                if not isinstance(name, str) or not name.strip() or len(name) > 160:
                    raise ValueError("软件源名称无效。")
                if confirmed_fingerprint is not None:
                    self._cache(source_id, payload, signature)
                    self.snapshots[source_id] = (time.monotonic() + 120, doc, None)
                return Source(source_id, name.strip(), url, fingerprint, pem)
        except SOURCE_ERRORS as exc:
            raise HubError("无法验证该 HTTPS 软件源的地址、公钥或签名清单。", code="SOURCE_INVALID", status_code=400) from exc


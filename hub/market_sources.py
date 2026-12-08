"""Subscribed plugin catalogs. The subscription binds an HTTPS location to a P-256 publisher."""

from __future__ import annotations

import base64
from contextlib import contextmanager, suppress
from dataclasses import dataclass
import hashlib
import http.client
import io
import ipaddress
from pathlib import Path
import re
import socket
import ssl
import tempfile
import threading
import time
from urllib.parse import urlsplit
import zipfile
import zlib

from .developer_mode import DeveloperModeStore
from .installer import HubError
from .manifest import load_verified_catalog
from .mirror_transport import (
    GITEE_RAW_CATALOG,
    GITEE_REPOSITORY_URL,
    GITHUB_RAW_CATALOG,
    GITHUB_REPOSITORY_URL,
    race_verified_metadata,
)
from .security import SecurityBoundaryError, atomic_write_private_json, ensure_private_dir, read_private_json
from .signing import SignatureError, public_key_der_sha256, require_p256_public_key

OFFICIAL = "official"
OFFICIAL_NAME = "内置第一方源"
RAW_CATALOG = GITHUB_RAW_CATALOG
CATALOG_LIMIT = 2 * 1024 * 1024
GITHUB_CATALOG = re.compile(r"https://raw\.githubusercontent\.com/([a-zA-Z0-9-]+)/([a-zA-Z0-9_.-]+)/catalog/catalog\.json")
CATALOG_ARCHIVE_LIMIT = 4 * 1024 * 1024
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

    def asset_urls(self, package: dict) -> list[tuple[str, str]]:
        if self.id == OFFICIAL:
            path = f"releases/download/{package['releaseTag']}/{package['assetName']}"
            return [
                ("GitHub", f"{GITHUB_REPOSITORY_URL}/{path}"),
                ("Gitee", f"{GITEE_REPOSITORY_URL}/{path}"),
            ]
        return [(self.name or "软件源", self.asset_url(package))]

    def icon_urls(self, filename: str) -> list[tuple[str, str]]:
        if self.id == OFFICIAL:
            return [
                ("GitHub", f"{self.base}/icons/{filename}"),
                ("Gitee", f"{GITEE_RAW_CATALOG}/icons/{filename}"),
            ]
        return [(self.name or "软件源", f"{self.base}/icons/{filename}")]

    def public(self) -> dict:
        return {k: v for k, v in vars(self).items() if k != "pem"}


class MarketSources:
    def __init__(self, installer, read_asset, read_github_archive):
        self.installer = installer
        self.read_asset = read_asset
        self.read_github_archive = read_github_archive
        self.directory = installer.hub_root / "market-sources"
        self.settings = self.directory / "subscriptions.json"
        self.developer_mode = DeveloperModeStore(installer.security_state_dir)
        self.snapshots: dict[str, tuple[float, dict, str | None]] = {}
        self.state_lock = threading.RLock()

    def list(self) -> list[Source]:
        subscriptions = read_private_json(self.settings, default=[])
        official = Source(OFFICIAL, OFFICIAL_NAME, RAW_CATALOG + "/catalog.json",
                          self.installer._key_fingerprint(self.installer.public_key) or "")
        return [official, *(Source(**item) for item in subscriptions)]

    def save(self, sources: list[Source]) -> None:
        ensure_private_dir(self.directory)
        atomic_write_private_json(self.settings, [vars(s) for s in sources if s.id != OFFICIAL])

    def _github_catalog_files(self, url: str, *, include_key: bool = False) -> dict[str, bytes]:
        limits = {"source-public.pem": 16384} if include_key else {}
        limits.update({"catalog.json": CATALOG_LIMIT, "catalog.json.sig": 16384})
        match = GITHUB_CATALOG.fullmatch(url)
        if match:
            owner, repo = match.groups()
            archive_url = f"https://codeload.github.com/{owner}/{repo}/zip/refs/heads/catalog"
            try:
                data = self.read_github_archive(archive_url, CATALOG_ARCHIVE_LIMIT)
                with zipfile.ZipFile(io.BytesIO(data)) as archive:
                    files = {}
                    for name, limit in limits.items():
                        member = archive.getinfo(f"{repo}-catalog/{name}")
                        if not 0 < member.file_size <= limit:
                            raise ValueError("Catalog archive member exceeds size limit")
                        with archive.open(member) as stream:
                            files[name] = stream.read(limit + 1)
                    return files
            except (*SOURCE_ERRORS, KeyError, zipfile.BadZipFile, EOFError, RuntimeError, zlib.error):
                # A large or unavailable catalog branch can still serve its individual files.
                pass
        return {}

    def _catalog_and_signature(self, url: str, archive: dict[str, bytes]) -> tuple[bytes, bytes]:
        if archive:
            return archive["catalog.json"], archive["catalog.json.sig"]
        return self.read_asset(url, CATALOG_LIMIT), self.read_asset(url + ".sig", 16384)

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

    def needs_refresh(self, source: Source) -> bool:
        snapshot = self.snapshots.get(source.id)
        return snapshot is None or time.monotonic() >= snapshot[0]

    def cached_snapshot(self, source: Source) -> tuple[dict, str | None]:
        with self.state_lock:
            previous = self.snapshots.get(source.id)
            if previous:
                return previous[1], previous[2]
            if source.id != OFFICIAL and source not in self.list():
                return {"schemaVersion": 1, "packages": []}, None
            catalog = None
            with suppress(*SOURCE_ERRORS):
                data = read_private_json(self.directory / (source.id + ".json"), max_bytes=3 * 1024 * 1024)
                if data is not None:
                    with tempfile.TemporaryDirectory(dir=self.directory) as tmp:
                        catalog = self._verify(Path(tmp), source, *(base64.b64decode(s, validate=True) for s in data))
            if catalog is None and source.id == OFFICIAL:
                with suppress(*SOURCE_ERRORS):
                    catalog = load_verified_catalog(self.installer.catalog_dir, self.installer.public_key)
            if catalog is None:
                catalog = {"schemaVersion": 1, "packages": []}
            # Local signatures establish authenticity, not freshness.
            self.snapshots[source.id] = (0, catalog, None)
            return catalog, None

    def snapshot(self, source: Source, *, force: bool = False) -> tuple[dict, str | None]:
        if not force and not self.needs_refresh(source):
            return self.cached_snapshot(source)
        ensure_private_dir(self.directory)
        try:
            if source.id == OFFICIAL:
                def fetch_official_mirror(mirror_name: str, _target: str) -> tuple[bytes, bytes, dict]:
                    with tempfile.TemporaryDirectory(dir=self.directory) as tmp:
                        if mirror_name == "GitHub":
                            archive = self._github_catalog_files(source.url)
                            payload, signature = self._catalog_and_signature(source.url, archive)
                        else:
                            gitee_url = f"{GITEE_RAW_CATALOG}/catalog.json"
                            payload, signature = self._catalog_and_signature(gitee_url, {})
                        catalog = self._verify(Path(tmp), source, payload, signature)
                        return payload, signature, catalog

                _, winner, _ = race_verified_metadata(
                    [("GitHub", source.url), ("Gitee", f"{GITEE_RAW_CATALOG}/catalog.json")],
                    fetch_official_mirror,
                    freshness_key=lambda item: int(item[2].get("generatedAt", 0)),
                )
                if winner is None:
                    raise ValueError("无法从 GitHub 或 Gitee 获取并验证官方清单")
                payload, signature, catalog = winner
            else:
                with tempfile.TemporaryDirectory(dir=self.directory) as tmp:
                    archive = self._github_catalog_files(source.url)
                    payload, signature = self._catalog_and_signature(source.url, archive)
                    catalog = self._verify(Path(tmp), source, payload, signature)
            with self.state_lock:
                if source.id != OFFICIAL and source not in self.list():
                    return {"schemaVersion": 1, "packages": []}, None
                self._cache(source.id, payload, signature)
                self.snapshots[source.id] = (time.monotonic() + 120, catalog, None)
            return catalog, None
        except SOURCE_ERRORS:
            with self.state_lock:
                if source.id != OFFICIAL and source not in self.list():
                    return {"schemaVersion": 1, "packages": []}, None
                catalog, _ = self.cached_snapshot(source)
                error = "暂时无法获取或验证清单，显示上次已验证的清单或本机安装记录。"
                self.snapshots[source.id] = (time.monotonic() + 30, catalog, error)
                return catalog, error

    def inspect(self, raw_url: str, confirmed_fingerprint: str | None = None) -> Source:
        if confirmed_fingerprint is not None:
            self.developer_mode.require_source_permission()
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
                archive = self._github_catalog_files(url, include_key=True)
                key_bytes = (archive["source-public.pem"] if archive else
                             self.read_asset(url.rsplit("/", 1)[0] + "/source-public.pem", 16384))
                pem = key_bytes.decode("ascii")
                key.write_text(pem, encoding="ascii")
                require_p256_public_key(key)
                fingerprint = public_key_der_sha256(key)
                if confirmed_fingerprint is not None and confirmed_fingerprint != fingerprint:
                    raise HubError("软件源公钥已变化，请重新预览并核对指纹。", code="SOURCE_KEY_CHANGED", status_code=409)
                source_id = hashlib.sha256((url + "\n" + fingerprint).encode()).hexdigest()
                source = Source(source_id, "", url, fingerprint, pem)
                payload, signature = self._catalog_and_signature(url, archive)
                doc = self._verify(directory, source, payload, signature)
                name = doc.get("name") or urlsplit(url).hostname
                if not isinstance(name, str) or not name.strip() or len(name) > 160:
                    raise ValueError("软件源名称无效。")
                source = Source(source_id, name.strip(), url, fingerprint, pem)
                if confirmed_fingerprint is not None:
                    with self.state_lock, self.developer_mode.source_change():
                        subscriptions = self.list()
                        if any(s.url == url for s in subscriptions):
                            raise HubError("该软件源已添加。如需更换签名公钥，请先移除旧源。",
                                           code="SOURCE_EXISTS", status_code=409)
                        self._cache(source_id, payload, signature)
                        self.save([*subscriptions, source])
                        self.snapshots[source_id] = (time.monotonic() + 120, doc, None)
                return source
        except SOURCE_ERRORS as exc:
            raise HubError("无法验证该 HTTPS 软件源的地址、公钥或签名清单。", code="SOURCE_INVALID", status_code=400) from exc

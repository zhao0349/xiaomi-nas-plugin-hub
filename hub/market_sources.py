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
from collections.abc import Sequence
from urllib.parse import urlsplit
import zipfile
import zlib

from .developer_mode import DeveloperModeStore
from .installer import HubError
from .manifest import MANIFEST_FORMAT_DECLARATIVE, load_verified_catalog
from .mirror_transport import (
    CNB_RAW_CATALOG,
    CNB_REPOSITORY_URL,
    COMPAT_CATALOG_BRANCH,
    DECLARATIVE_CATALOG_BRANCH,
    DEFAULT_GITHUB_MIRROR_PREFIXES,
    GITHUB_RAW_CATALOG,
    GITHUB_REPOSITORY_URL,
    _accepts_kw,
    official_raw_candidates,
    official_release_candidates,
    race_verified_metadata,
    validate_github_mirrors,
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
            or parts.query or parts.fragment or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                                                          for label in parts.hostname.split("."))
            or not re.fullmatch(r"/(?:[a-zA-Z0-9_.~-]+/)*catalog\.json", parts.path)
            or any(part in (".", "..") for part in parts.path.split("/"))):
        raise ValueError("请输入以 /catalog.json 结尾的 HTTPS 清单地址。")
    return parts.geturl()


def _subscription_key(url: str) -> str:
    """Compare aliases without replacing existing source URLs, IDs or package bindings."""
    parts = urlsplit(url)
    if parts.hostname == "raw.githubusercontent.com":
        fields = parts.path.split("/")
        if len(fields) >= 5:
            fields[1:3] = [field.lower() for field in fields[1:3]]
            return parts._replace(path="/".join(fields)).geturl()
    return url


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
        tls_ctx = ssl.create_default_context()
        tls_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        conn.sock = tls_ctx.wrap_socket(sock, server_hostname=host)
        conn.request("GET", target.path, headers={"User-Agent": "Xiaomi-NAS-Plugin-Hub"})
        with conn.getresponse() as response:
            if response.status != 200:
                raise OSError(f"软件源返回 HTTP {response.status}")
            yield response
    finally:
        conn.close()
        sock.close()


def load_verified_official_github_mirrors(
    hub_root: Path,
    catalog_dir: Path,
    public_key: Path,
) -> list[str]:
    """Read signed official githubMirrors from local cache/catalog, falling back to defaults."""
    official_cache = hub_root / "market-sources" / f"{OFFICIAL}.json"
    with suppress(*SOURCE_ERRORS):
        data = read_private_json(official_cache, max_bytes=3 * 1024 * 1024)
        if isinstance(data, list) and len(data) == 2 and all(isinstance(item, str) for item in data):
            payload, signature = (base64.b64decode(item, validate=True) for item in data)
            with tempfile.TemporaryDirectory() as tmp:
                temp_dir = Path(tmp)
                (temp_dir / "catalog.json").write_bytes(payload)
                (temp_dir / "catalog.json.sig").write_bytes(signature)
                catalog = load_verified_catalog(temp_dir, public_key)
            if "githubMirrors" in catalog:
                return validate_github_mirrors(catalog["githubMirrors"])
            return list(DEFAULT_GITHUB_MIRROR_PREFIXES)
    with suppress(*SOURCE_ERRORS):
        if (catalog_dir / "catalog.json").is_file() and (catalog_dir / "catalog.json.sig").is_file():
            catalog = load_verified_catalog(catalog_dir, public_key)
            if "githubMirrors" in catalog:
                return validate_github_mirrors(catalog["githubMirrors"])
            return list(DEFAULT_GITHUB_MIRROR_PREFIXES)
    return list(DEFAULT_GITHUB_MIRROR_PREFIXES)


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

    def asset_urls(self, package: dict, *, github_mirrors: Sequence[str] | None = None) -> list[tuple[str, str]]:
        if self.id == OFFICIAL:
            return official_release_candidates(
                package["releaseTag"],
                package["assetName"],
                github_mirrors=github_mirrors,
            )
        return [(self.name or "软件源", self.asset_url(package))]

    def icon_urls(
        self,
        filename: str,
        *,
        github_mirrors: Sequence[str] | None = None,
        catalog_branch: str = COMPAT_CATALOG_BRANCH,
    ) -> list[tuple[str, str]]:
        if self.id == OFFICIAL:
            if catalog_branch == DECLARATIVE_CATALOG_BRANCH:
                return [
                    *((f"{label} (v2)", url) for label, url in official_raw_candidates(
                        DECLARATIVE_CATALOG_BRANCH,
                        f"icons/{filename}",
                        github_mirrors=github_mirrors,
                    )),
                    *official_raw_candidates(
                        COMPAT_CATALOG_BRANCH,
                        f"icons/{filename}",
                        github_mirrors=github_mirrors,
                    ),
                ]
            return official_raw_candidates(
                catalog_branch,
                f"icons/{filename}",
                github_mirrors=github_mirrors,
            )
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
        self.last_checked_at: dict[str, int] = {}
        self.state_lock = threading.RLock()
        self.mutation_lock = threading.RLock()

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

    def _read_with_mirrors(self, url: str, limit: int, allowed_proxy_prefixes: Sequence[str] = ()) -> bytes:
        if allowed_proxy_prefixes and _accepts_kw(self.read_asset, "allowed_proxy_prefixes"):
            return self.read_asset(url, limit, allowed_proxy_prefixes=allowed_proxy_prefixes)
        return self.read_asset(url, limit)

    def _catalog_and_signature(
        self,
        url: str,
        archive: dict[str, bytes],
        *,
        allowed_proxy_prefixes: Sequence[str] = (),
    ) -> tuple[bytes, bytes]:
        if archive:
            return archive["catalog.json"], archive["catalog.json.sig"]
        return (
            self._read_with_mirrors(url, CATALOG_LIMIT, allowed_proxy_prefixes),
            self._read_with_mirrors(url + ".sig", 16384, allowed_proxy_prefixes),
        )

    def official_github_mirrors(self, catalog: dict | None = None) -> list[str]:
        if catalog is None:
            official = next((s for s in self.list() if s.id == OFFICIAL), None)
            catalog = self.cached_snapshot(official)[0] if official is not None else {}
        if isinstance(catalog, dict) and "githubMirrors" in catalog:
            with suppress(ValueError):
                return validate_github_mirrors(catalog["githubMirrors"])
        return list(DEFAULT_GITHUB_MIRROR_PREFIXES)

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
                mirrors = self.official_github_mirrors()
                candidates = [
                    *((f"{label} (v2)", url) for label, url in official_raw_candidates(
                        DECLARATIVE_CATALOG_BRANCH, "catalog.json", github_mirrors=mirrors
                    )),
                    *official_raw_candidates(COMPAT_CATALOG_BRANCH, "catalog.json", github_mirrors=mirrors),
                ]

                def fetch_official_mirror(_mirror_name: str, target_url: str) -> tuple[bytes, bytes, dict]:
                    with tempfile.TemporaryDirectory(dir=self.directory) as tmp:
                        if target_url == source.url:
                            archive = self._github_catalog_files(source.url)
                            payload, signature = self._catalog_and_signature(source.url, archive)
                        else:
                            payload, signature = self._catalog_and_signature(
                                target_url, {}, allowed_proxy_prefixes=mirrors
                            )
                        catalog = self._verify(Path(tmp), source, payload, signature)
                        return payload, signature, catalog

                _, winner, _ = race_verified_metadata(
                    candidates,
                    fetch_official_mirror,
                    freshness_key=lambda item: (
                        1 if item[2].get("manifestFormat") == MANIFEST_FORMAT_DECLARATIVE else 0,
                        int(item[2].get("generatedAt", 0)),
                    ),
                )
                if winner is None:
                    raise ValueError("无法从 CNB、GitHub 加速源或 GitHub 获取并验证官方清单")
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
                self.last_checked_at[source.id] = int(time.time())
            return catalog, None
        except SOURCE_ERRORS:
            with self.state_lock:
                if source.id != OFFICIAL and source not in self.list():
                    return {"schemaVersion": 1, "packages": []}, None
                catalog, _ = self.cached_snapshot(source)
                error = "暂时无法获取或验证清单，显示上次已验证的清单或本机安装记录。"
                self.snapshots[source.id] = (time.monotonic() + 30, catalog, error)
                self.last_checked_at[source.id] = int(time.time())
                return catalog, error

    def inspect(self, raw_url: str, confirmed_fingerprint: str | None = None) -> Source:
        if confirmed_fingerprint is not None:
            self.developer_mode.require_source_permission()
        try:
            url = subscription_url(raw_url.strip())
            if urlsplit(url).hostname == "raw.githubusercontent.com" and len(urlsplit(url).path.strip("/").split("/")) < 4:
                raise ValueError("GitHub 清单地址必须包含仓库和分支。")
            key_url = _subscription_key(url)
            if any(_subscription_key(s.url) == key_url for s in self.list()):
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
                if (not isinstance(name, str) or not name.strip() or len(name) > 160
                        or not name.isprintable()):
                    raise ValueError("软件源名称无效。")
                source = Source(source_id, name.strip(), url, fingerprint, pem)
                if confirmed_fingerprint is not None:
                    with self.mutation_lock, self.state_lock, self.developer_mode.source_change():
                        subscriptions = self.list()
                        if any(_subscription_key(s.url) == key_url for s in subscriptions):
                            raise HubError("该软件源已添加。如需更换签名公钥，请先移除旧源。",
                                           code="SOURCE_EXISTS", status_code=409)
                        self._cache(source_id, payload, signature)
                        self.save([*subscriptions, source])
                        self.snapshots[source_id] = (time.monotonic() + 120, doc, None)
                return source
        except SOURCE_ERRORS as exc:
            raise HubError("无法验证该 HTTPS 软件源的地址、公钥或签名清单。", code="SOURCE_INVALID", status_code=400) from exc

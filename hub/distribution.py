"""First-party release distribution and short-lived manual installation previews."""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import secrets
import shutil
import socket
import tempfile
import threading
import time
import zipfile
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, Callable

from .installer import HubError, HubInstaller
from .manifest import MAX_PACKAGE_BYTES, PLUGIN_ID_RE, compare_semver, load_verified_catalog, validate_manifest
from .security import SecurityBoundaryError, ensure_private_dir
from .signing import SignatureError, verify_detached
from .updater import _asset_url, _open_url


RAW_CATALOG = "https://raw.githubusercontent.com/zhao0349/xiaomi-nas-plugin-hub/catalog"
CHUNK = 256 * 1024
PREVIEW_LIFETIME = 15 * 60
NETWORK_ERRORS = (OSError, http.client.HTTPException, SecurityBoundaryError)
CATALOG_ERRORS = NETWORK_ERRORS + (SignatureError, ValueError)


@dataclass
class Download:
    cancelled: threading.Event = field(default_factory=threading.Event)
    finished: threading.Event = field(default_factory=threading.Event)
    connection: socket.socket | None = None

    def check(self) -> None:
        if self.cancelled.is_set():
            raise HubError("已取消安装。", code="INSTALL_CANCELLED", status_code=409)

    def attach(self, response: http.client.HTTPResponse) -> None:
        # Retain a handle we can shut down even while urllib is blocked reading TLS.
        borrowed = socket.socket(fileno=response.fileno())
        try:
            self.connection = borrowed.dup()
        finally:
            borrowed.detach()


def _read_asset(url: str, limit: int) -> bytes:
    with _open_url(url) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Release metadata exceeds size limit")
    return data


def _unpack_envelope(path: Path, directory: Path) -> tuple[Path, Path]:
    bundle, signature = directory / "package.zip", directory / "package.sig"
    try:
        with zipfile.ZipFile(path) as envelope:
            if sorted(envelope.namelist()) != ["package.sig", "package.zip"]:
                raise ValueError("Invalid package contents")
            for dest, limit in ((bundle, MAX_PACKAGE_BYTES), (signature, 16384)):
                member = envelope.getinfo(dest.name)
                if not 0 < member.file_size <= limit:
                    raise ValueError("Invalid member size")
                with envelope.open(member) as source, dest.open("xb") as output:
                    shutil.copyfileobj(source, output, CHUNK)
    except (ValueError, RuntimeError, EOFError, zipfile.BadZipFile, NotImplementedError) as exc:
        raise HubError("插件包格式无效，请选择本市场发布的 .mihub 文件。",
                       code="INVALID_PLUGIN_PACKAGE", status_code=400) from exc
    path.unlink()
    return bundle, signature


class PluginDistribution:
    def __init__(self, installer: HubInstaller, *, server: bool = False) -> None:
        self.installer = installer
        self.work = installer.hub_root / ("market-transfers" if server else "cli-transfers")
        self._catalog_lock = threading.Lock()
        self._catalog: dict[str, Any] | None = None
        self._source_error: str | None = None
        self._next_check = 0.0
        self._icons: dict[str, tuple[str, bytes]] = {}
        self._lock = threading.Lock()
        self._previews: dict[str, tuple[str, Path, str, threading.Timer]] = {}
        self._downloads: dict[str, Download] = {}
        if server and self.work.exists():
            # Only the primary server owns this directory. Interrupted transfers cannot resume.
            ensure_private_dir(self.work)
            for directory in self.work.glob("transfer-*"):
                if directory.is_dir() and not directory.is_symlink():
                    shutil.rmtree(directory)

    def _temp(self) -> tempfile.TemporaryDirectory:
        ensure_private_dir(self.work)
        return tempfile.TemporaryDirectory(prefix="transfer-", dir=self.work)

    def catalog(self) -> tuple[dict[str, Any], str | None]:
        with self._catalog_lock:
            if time.monotonic() < self._next_check and self._catalog is not None:
                return self._catalog, self._source_error
            try:
                with self._temp() as tmp:
                    directory = Path(tmp)
                    for name, limit in (("catalog.json", 2 * 1024 * 1024), ("catalog.json.sig", 16384)):
                        (directory / name).write_bytes(_read_asset(f"{RAW_CATALOG}/{name}", limit))
                    self._catalog = load_verified_catalog(directory, self.installer.public_key)
                self._source_error = None
            except CATALOG_ERRORS:
                self._source_error = "暂时无法获取或验证在线插件清单，当前显示上次验证的清单或本机安装记录。"
                if self._catalog is None:
                    try:
                        self._catalog = load_verified_catalog(self.installer.catalog_dir, self.installer.public_key)
                    except (OSError, ValueError, SignatureError):
                        self._catalog = {"schemaVersion": 1, "packages": []}
            self._next_check = time.monotonic() + (30 if self._source_error else 120)
            return self._catalog, self._source_error

    def icon(self, filename: str) -> bytes | None:
        plugin_id = filename.removesuffix(".png")
        if filename != plugin_id + ".png" or not PLUGIN_ID_RE.fullmatch(plugin_id):
            return None
        catalog, _ = self.catalog()
        pkg = next((p for p in catalog["packages"] if p["id"] == plugin_id), {})
        digest = pkg.get("iconSha256")
        if not digest:
            return None
        cached = self._icons.get(plugin_id)
        if cached and cached[0] == digest:
            return cached[1]
        try:
            local = self.installer.catalog_dir / "icons" / filename
            data = local.read_bytes() if local.is_file() else b""
            if hashlib.sha256(data).hexdigest() != digest:
                data = _read_asset(f"{RAW_CATALOG}/icons/{filename}", 2 * 1024 * 1024)
            if hashlib.sha256(data).hexdigest() == digest:
                self._icons[plugin_id] = (digest, data)
                return data
        except CATALOG_ERRORS:
            pass
        return None

    def cancel(self, operation_id: str) -> None:
        with self._lock:
            transfer = self._downloads.get(operation_id)
            if transfer is None:
                raise HubError("当前操作已离开下载阶段，无法取消。", code="INSTALL_NOT_CANCELLABLE", status_code=409)
            transfer.cancelled.set()
            if transfer.connection is not None:
                with suppress(OSError):
                    transfer.connection.shutdown(socket.SHUT_RDWR)
        # The worker closes its files and removes the temporary directory before acknowledging.
        transfer.finished.wait()

    def install_online(self, package_id: str, *, clean_mode: str = "none", operation_id: str = "",
                       progress: Callable[..., None] | None = None) -> dict[str, Any]:
        transfer = Download()
        try:
            catalog, _ = self.catalog()
            pkg = next((p for p in catalog["packages"] if p["id"] == package_id), None)
            if not pkg:
                raise HubError("在线清单中没有此插件。", code="PLUGIN_NOT_FOUND", status_code=404)
            tag, name, size = pkg.get("releaseTag"), pkg.get("assetName"), pkg.get("assetSize")
            # load_verified_catalog already validates the Release tag and exact asset name.
            if not tag or not name or not size:
                raise HubError("此版本缺少可用的 Release 安装包。", code="PLUGIN_RELEASE_UNAVAILABLE", status_code=502)
            with self._temp() as tmp:
                directory = Path(tmp)
                path = directory / "release.mihub"
                with self._lock:
                    if operation_id:
                        self._downloads[operation_id] = transfer
                    if progress:
                        progress(operation_id, stage="downloading", progress_mode="determinate", percent=0,
                                 detail="正在从项目 Release 下载安装包")
                with _open_url(_asset_url(tag, name)) as source, path.open("xb") as output:
                    with self._lock:
                        transfer.check()
                        if operation_id:
                            transfer.attach(source)
                    downloaded = 0
                    while downloaded < size:
                        transfer.check()
                        chunk = source.read1(min(CHUNK, size - downloaded))
                        if not chunk:
                            break
                        output.write(chunk)
                        downloaded += len(chunk)
                        if progress:
                            progress(operation_id, percent=100 * downloaded / size)
                    transfer.check()
                    if downloaded != size or source.read(1):
                        raise HubError("安装包下载不完整或长度不符。", code="PLUGIN_DOWNLOAD_FAILED", status_code=502)
                # Cancellation and the handoff to the installer have one linearization point.
                with self._lock:
                    transfer.check()
                    self._downloads.pop(operation_id, None)
                    if progress:
                        progress(operation_id, stage="installing", progress_mode="indeterminate",
                                 detail="正在校验签名并安装插件")
                try:
                    bundle, signature = _unpack_envelope(path, directory)
                    return self.installer.install_artifact(
                        bundle, signature, package_id=package_id, clean_mode=clean_mode,
                        expected_sha256=pkg["sha256"], expected_version=pkg["version"],
                    )
                except OSError as exc:
                    raise HubError("无法展开或写入插件，请检查 NAS 存储空间和目录权限。",
                                   code="PLUGIN_INSTALL_FAILED", status_code=500) from exc
        except NETWORK_ERRORS as exc:
            transfer.check()
            raise HubError("无法下载插件包，请检查 NAS 网络后重试。", code="PLUGIN_DOWNLOAD_FAILED", status_code=502) from exc
        finally:
            with self._lock:
                self._downloads.pop(operation_id, None)
                if transfer.connection is not None:
                    transfer.connection.close()
                transfer.finished.set()

    def preview(self, stream: BinaryIO, length: int, owner: str) -> dict[str, Any]:
        if not 0 < length <= MAX_PACKAGE_BYTES:
            raise HubError("请选择 256 MiB 以内的插件包。", code="INVALID_PLUGIN_PACKAGE", status_code=413)
        ensure_private_dir(self.work)
        directory = Path(tempfile.mkdtemp(prefix="transfer-", dir=self.work))
        try:
            path = directory / "upload.mihub"
            with path.open("xb") as output:
                remaining = length
                while remaining:
                    chunk = stream.read(min(CHUNK, remaining))
                    if not chunk:
                        raise HubError("插件包上传不完整。", code="INVALID_PLUGIN_PACKAGE", status_code=400)
                    output.write(chunk)
                    remaining -= len(chunk)
            bundle, signature = _unpack_envelope(path, directory)
            try:
                verify_detached(bundle, signature, self.installer.public_key)
                with zipfile.ZipFile(bundle) as package:
                    manifest = validate_manifest(json.loads(package.read("manifest.json")))
                    icon = base64.b64encode(package.read("icon")).decode("ascii")
            except (KeyError, ValueError, zipfile.BadZipFile, SignatureError) as exc:
                raise HubError("验签或包内容校验失败。仅支持本市场签发的插件包。",
                               code="INVALID_PLUGIN_PACKAGE", status_code=400) from exc
            pid, version = manifest["id"], manifest["version"]
            installed = self.installer.installed().get(pid)
            if installed and compare_semver(version, installed) < 0:
                raise HubError(f"已安装 {installed}，请先卸载当前版本再安装 {version}。",
                               code="PLUGIN_DOWNGRADE", status_code=409)
            token = secrets.token_urlsafe(24)
            timer = threading.Timer(PREVIEW_LIFETIME, self.discard, args=(token, owner))
            timer.daemon = True
            with self._lock:
                self._previews[token] = (owner, directory, pid, timer)
                timer.start()
            return {"token": token, "id": pid, "name": manifest["name"], "version": version,
                    "installedVersion": installed, "iconUrl": "data:image/png;base64," + icon,
                    "description": manifest.get("summary") or manifest["registry"].get("frontend", {}).get("desc", "")}
        except OSError as exc:
            shutil.rmtree(directory)
            raise HubError("未能保存上传的插件包，请检查可用空间并重试。",
                           code="PLUGIN_UPLOAD_FAILED", status_code=400) from exc
        except BaseException:
            shutil.rmtree(directory)
            raise

    def _preview_record(self, token: str, owner: str, *, take: bool = False):
        with self._lock:
            record = self._previews.get(token)
            if not record or record[0] != owner:
                raise HubError("安装预览已过期，请重新选择插件包。", code="PREVIEW_EXPIRED", status_code=404)
            if take:
                del self._previews[token]
                record[3].cancel()
            return record

    def preview_id(self, token: str, owner: str) -> str:
        return self._preview_record(token, owner)[2]

    def discard(self, token: str, owner: str) -> None:
        try:
            _, directory, _, _ = self._preview_record(token, owner, take=True)
        except HubError:
            return
        shutil.rmtree(directory)

    def install_preview(self, token: str, owner: str) -> dict[str, Any]:
        _, directory, pid, _ = self._preview_record(token, owner, take=True)
        try:
            return self.installer.install_artifact(directory / "package.zip", directory / "package.sig", package_id=pid)
        finally:
            shutil.rmtree(directory)
